"""High-level compression orchestration."""

import logging
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

from docsgpt.api.answer.services.compression.service import CompressionService
from docsgpt.api.answer.services.compression.threshold_checker import (
    CompressionThresholdChecker,
    uses_responses_api,
)
from docsgpt.api.answer.services.compression.token_counter import TokenCounter
from docsgpt.api.answer.services.compression.types import (
    NO_SNAPSHOT,
    CompressionResult,
    failed_turn_ids,
    is_compression_summary_row,
    latest_usable_compression_point,
    without_failed_turns,
    without_other_snapshots,
    without_partial_summaries,
)
from docsgpt.core.model_utils import (
    get_api_key_for_provider,
    get_provider_from_model_id,
)
from docsgpt.core.settings import settings
from docsgpt.llm.llm_creator import LLMCreator

if TYPE_CHECKING:  # pragma: no cover - annotation only
    from docsgpt.api.answer.services.conversation_service import ConversationService

logger = logging.getLogger(__name__)


class CompressionOrchestrator:
    """
    Facade for compression operations.

    Coordinates between all compression components and provides
    a simple interface for callers.
    """

    def __init__(
        self,
        conversation_service: "ConversationService",
        threshold_checker: Optional[CompressionThresholdChecker] = None,
    ):
        """
        Initialize orchestrator.

        Args:
            conversation_service: Service for DB operations
            threshold_checker: Custom threshold checker (optional)
        """
        self.conversation_service = conversation_service
        self.threshold_checker = threshold_checker or CompressionThresholdChecker()

    def compress_if_needed(
        self,
        conversation_id: str,
        user_id: str,
        model_id: str,
        decoded_token: Dict[str, Any],
        current_query_tokens: int = 500,
        model_user_id: Optional[str] = None,
        context_window_limit: Optional[int] = None,
        history_token_limit: Optional[int] = None,
        skip_failed_turns: bool = False,
        snapshot: str = NO_SNAPSHOT,
        unrecorded_summaries: bool = True,
        before_compression: Optional[Callable[[List[Dict[str, Any]]], Any]] = None,
    ) -> CompressionResult:
        """
        Check if compression is needed and perform it if so.

        This is the main entry point for compression operations.

        Args:
            conversation_id: Conversation ID
            user_id: Caller's user id — used for conversation access checks
            model_id: Model being used for conversation
            decoded_token: User's decoded JWT token
            current_query_tokens: Estimated tokens for current query
            model_user_id: BYOM-resolution scope (model owner); defaults
                to ``user_id`` for built-in / caller-owned models.
            context_window_limit: The agent's context limit, which lowers
                the window the threshold is a share of.
            history_token_limit: The agent's history limit. Recent messages
                past it are summarized too, keeping the newest half of it
                word for word.
            skip_failed_turns: Leave failed turns out of the summary and of
                the recent queries. Otherwise a saved summary that left one
                out is not used.
            snapshot: The ``snapshot_id`` of what the turn's history opens
                with; a saved summary that holds another is not used.
            unrecorded_summaries: Use saved summaries that don't say which
                snapshot they hold (older ones).
            before_compression: Given the original turns of the range right
                before the summary's model call, when one is made. What it
                raises is logged and never stops the compression.

        Returns:
            CompressionResult with summary and recent queries
        """
        try:
            # Conversation row is owned by the caller, not the model owner.
            conversation = self.conversation_service.get_conversation(
                conversation_id, user_id
            )

            if not conversation:
                logger.warning(
                    f"Conversation {conversation_id} not found for user {user_id}"
                )
                return CompressionResult.failure("Conversation not found")
            conversation = without_other_snapshots(conversation, snapshot, unrecorded=unrecorded_summaries)
            excluded_failed: List[str] = []
            if skip_failed_turns:
                # What this very read left out: a turn that fails from here on
                # may still be running in it, its question in the summary.
                excluded_failed = failed_turn_ids(conversation)
                conversation = without_failed_turns(conversation)
            else:
                conversation = without_partial_summaries(conversation)

            # The turns summarized here are the conversation's own: a snapshot
            # gets into the new summary only with the one it builds on.
            built_on = latest_usable_compression_point(
                (conversation.get("compression_metadata") or {}).get("compression_points")
            )
            held = built_on.get("history_snapshot") if built_on else NO_SNAPSHOT

            def _of_this_read(result: CompressionResult) -> CompressionResult:
                result.excluded_failed = excluded_failed
                result.history_snapshot = held if result.compressed_summary else NO_SNAPSHOT
                return result

            # Use model-owner scope so per-user BYOM context windows
            # (e.g. 8k) compute the threshold against the right limit.
            registry_user_id = model_user_id or user_id
            window_full = self.threshold_checker.should_compress(
                conversation,
                model_id,
                current_query_tokens,
                user_id=registry_user_id,
                context_window_limit=context_window_limit,
            )
            history_full = (
                bool(history_token_limit)
                and not window_full
                and self.threshold_checker.history_over_limit(
                    conversation, model_id, history_token_limit, user_id=registry_user_id
                )
            )
            if not (window_full or history_full):
                compression_meta = conversation.get("compression_metadata") or {}
                points = compression_meta.get("compression_points") or []
                usable_point = latest_usable_compression_point(points)
                if compression_meta.get("is_compressed") and usable_point:
                    # A saved summary applies to every later turn, not only
                    # the turn that made it (measured in prod: the full raw
                    # history was replayed on the very next turn). A point
                    # whose summary is empty is not one: the raw history
                    # stays.
                    summary, recent = self._read_only_service(
                        model_id
                    ).get_compressed_context(conversation)
                    return _of_this_read(CompressionResult.success_from_existing(
                        summary,
                        recent,
                        last_compression_at=(
                            compression_meta.get("last_compression_at")
                            or usable_point.get("timestamp")
                        ),
                    ))
                # No compression needed, return full history
                queries = conversation.get("queries", [])
                return _of_this_read(CompressionResult.success_no_compression(queries))

            # Perform compression. A full window summarizes everything; the
            # history limit keeps the newest half of it word for word, so the
            # next turn still sees the latest exchange.
            return _of_this_read(self._perform_compression(
                conversation_id,
                conversation,
                model_id,
                decoded_token,
                user_id=user_id,
                model_user_id=model_user_id,
                keep_recent_tokens=history_token_limit // 2 if history_full else None,
                excluded_failed=excluded_failed,
                history_snapshot=held,
                before_compression=before_compression,
            ))

        except Exception as e:
            logger.error(
                f"Error in compress_if_needed: {str(e)}", exc_info=True
            )
            return CompressionResult.failure(str(e))

    def _read_only_service(self, model_id: str) -> CompressionService:
        """A service for applying saved compression points; no LLM is involved."""
        return CompressionService(
            llm=None, model_id=model_id, conversation_service=self.conversation_service
        )

    def _perform_compression(
        self,
        conversation_id: str,
        conversation: Dict[str, Any],
        model_id: str,
        decoded_token: Dict[str, Any],
        user_id: Optional[str] = None,
        model_user_id: Optional[str] = None,
        persist_query_index: Optional[int] = None,
        keep_recent_tokens: Optional[int] = None,
        turn_index: Optional[int] = None,
        turn_message_id: Optional[str] = None,
        persist_point: bool = True,
        excluded_failed: Optional[List[str]] = None,
        history_snapshot: Optional[str] = None,
        before_compression: Optional[Callable[[List[Dict[str, Any]]], Any]] = None,
    ) -> CompressionResult:
        """
        Perform the actual compression operation.

        Args:
            conversation_id: Conversation ID
            conversation: Conversation document
            model_id: Model ID for conversation
            decoded_token: User token
            user_id: Caller's id (for conversation reload after compression)
            model_user_id: BYOM-resolution scope (model owner)
            keep_recent_tokens: Leave the newest queries that fit in this many
                tokens out of the summary; None summarizes up to the latest.
            turn_index: The in-flight turn a mid-turn point summarizes the
                tool work of.
            turn_message_id: That turn's row id.
            persist_point: Store the point; False keeps it for the caller's
                turn only.
            excluded_failed: Row ids of the failed turns left out of the
                history; recorded on the point.
            history_snapshot: The share link's snapshot in what is
                summarized; recorded on the point.
            before_compression: See :meth:`compress_if_needed`.

        Returns:
            CompressionResult
        """
        try:
            # Determine which model to use for compression
            compression_model = (
                settings.COMPRESSION_MODEL_OVERRIDE
                if settings.COMPRESSION_MODEL_OVERRIDE
                else model_id
            )

            # Use model-owner scope so provider/api_key resolves to the
            # owner's BYOM record (shared-agent dispatch).
            caller_user_id = user_id
            if caller_user_id is None and isinstance(decoded_token, dict):
                caller_user_id = decoded_token.get("sub")
            registry_user_id = model_user_id or caller_user_id
            provider = get_provider_from_model_id(
                compression_model, user_id=registry_user_id
            )
            api_key = get_api_key_for_provider(provider)

            compression_llm = LLMCreator.create_llm(
                provider,
                api_key=api_key,
                user_api_key=None,
                decoded_token=decoded_token,
                model_id=compression_model,
                agent_id=conversation.get("agent_id"),
                model_user_id=registry_user_id,
                stateless=True,
            )
            # Side-channel LLM tag — distinguishes compression rows
            # from primary stream rows for cost-attribution dashboards.
            compression_llm._token_usage_source = "compression"

            # Create compression service with DB update capability
            compression_service = CompressionService(
                llm=compression_llm,
                model_id=compression_model,
                conversation_service=self.conversation_service,
            )

            # Compress everything since the last compression point up to the
            # latest query; the earlier queries are already in that point.
            queries_count = len(conversation.get("queries", []))
            compress_up_to = queries_count - 1

            if compress_up_to < 0:
                logger.warning("No queries to compress")
                return CompressionResult.success_no_compression([])

            points = (conversation.get("compression_metadata") or {}).get(
                "compression_points"
            ) or []
            # Build on the latest point that can stand in for the history it
            # covers; an empty saved summary does not move the start.
            usable_point = latest_usable_compression_point(points)
            start_index = 0
            if usable_point:
                try:
                    start_index = int(usable_point.get("query_index", -1)) + 1
                except (TypeError, ValueError):
                    start_index = 0
            start_index = max(start_index, 0)
            new_queries = [
                q
                for q in conversation.get("queries", [])[start_index:]
                if not is_compression_summary_row(q)
            ]
            if usable_point and (start_index > compress_up_to or not new_queries):
                logger.info(
                    f"No new queries since the last compression point for "
                    f"conversation {conversation_id}; reusing its summary"
                )
                summary, recent = compression_service.get_compressed_context(
                    conversation
                )
                return CompressionResult.success_from_existing(
                    summary, recent, last_compression_at=usable_point.get("timestamp")
                )

            if keep_recent_tokens:
                # Measured like the history trigger, reasoning included on
                # the Responses API, or the kept turns trip it again next turn.
                compress_up_to = self._last_query_to_summarize(
                    conversation.get("queries", []),
                    start_index,
                    keep_recent_tokens,
                    include_reasoning=uses_responses_api(model_id, registry_user_id),
                )

            if usable_point:
                covered = usable_point.get("query_index")
                on_top = (
                    " on top of the summary carried into this turn"
                    if isinstance(covered, int) and covered < 0
                    else f" on top of the summary at query {covered}"
                )
            else:
                on_top = ""
            logger.info(
                f"Initiating compression for conversation {conversation_id}: "
                f"compressing queries {start_index}-{compress_up_to} of "
                f"{queries_count}{on_top}"
            )

            if before_compression is not None:
                try:
                    before_compression(
                        [
                            q
                            for q in conversation.get("queries", [])[start_index : compress_up_to + 1]
                            if not is_compression_summary_row(q)
                        ]
                    )
                except Exception:
                    logger.exception("Keeping the original messages before compression failed; compressing anyway")

            if persist_point:
                metadata = compression_service.compress_and_save(
                    conversation_id,
                    conversation,
                    compress_up_to,
                    start_index=start_index,
                    persist_query_index=persist_query_index,
                    turn_index=turn_index,
                    turn_message_id=turn_message_id,
                    excluded_failed=excluded_failed,
                    history_snapshot=history_snapshot,
                )
            else:
                # For this turn only: nothing is stored.
                metadata = compression_service.compress_conversation(
                    conversation, compress_up_to, start_index=start_index
                )

            logger.info(
                f"Compression successful - ratio: {metadata.compression_ratio:.1f}x, "
                f"saved {metadata.original_token_count - metadata.compressed_token_count} tokens"
            )

            # The context this turn goes on with is the summary just made over
            # the conversation passed in, whether or not the point was stored
            # (an edit may have replaced the turn meanwhile and refused it).
            compressed_summary, recent_queries = compression_service.get_compressed_context(
                {
                    **conversation,
                    "compression_metadata": {
                        "is_compressed": True,
                        "compression_points": [
                            {
                                "query_index": compress_up_to,
                                "compressed_summary": getattr(metadata, "compressed_summary", None),
                                "compressed_token_count": getattr(metadata, "compressed_token_count", None),
                                "original_token_count": getattr(metadata, "original_token_count", None),
                            }
                        ],
                    },
                }
            )

            return CompressionResult.success_with_compression(
                compressed_summary, recent_queries, metadata
            )

        except Exception as e:
            logger.error(f"Error performing compression: {str(e)}", exc_info=True)
            return CompressionResult.failure(str(e))

    @staticmethod
    def _last_query_to_summarize(
        queries: list, start_index: int, keep_tokens: int, include_reasoning: bool = False
    ) -> int:
        """Index of the last query to summarize so the newest within ``keep_tokens`` stay word for word.

        Summary rows take no room: they are not replayed. When nothing would be
        left to summarize, everything is.

        Args:
            queries: The conversation's queries, summary rows included.
            start_index: First query after the previous compression point.
            keep_tokens: Room for the queries kept word for word.
            include_reasoning: Also count the Responses reasoning each kept
                query replays, as the history limit does.

        Returns:
            The index to pass to ``compress_and_save``.
        """
        last = len(queries) - 1
        boundary = last
        kept = 0
        for index in range(last, start_index - 1, -1):
            if is_compression_summary_row(queries[index]):
                continue
            kept += TokenCounter.count_query_tokens(
                [queries[index]], include_reasoning=include_reasoning
            )
            if kept > keep_tokens:
                break
            boundary = index - 1
        if not any(
            not is_compression_summary_row(q) for q in queries[start_index : boundary + 1]
        ):
            return last
        return boundary

    def compress_mid_execution(
        self,
        conversation_id: str,
        user_id: str,
        model_id: str,
        decoded_token: Dict[str, Any],
        current_conversation: Optional[Dict[str, Any]] = None,
        model_user_id: Optional[str] = None,
        persist_query_index: Optional[int] = None,
        turn_index: Optional[int] = None,
        turn_message_id: Optional[str] = None,
        persist_point: bool = True,
        excluded_failed: Optional[List[str]] = None,
        history_snapshot: Optional[str] = None,
    ) -> CompressionResult:
        """
        Perform compression during tool execution.

        Args:
            conversation_id: Conversation ID
            user_id: Caller's user id — used for conversation access checks
            model_id: Model ID
            decoded_token: User token
            current_conversation: Pre-loaded conversation (optional)
            model_user_id: BYOM-resolution scope (model owner). For
                shared-agent dispatch this is the agent owner; defaults
                to ``user_id`` so built-in / caller-owned models are
                unaffected.
            persist_query_index: Last settled row the point covers.
            turn_index: Position of the in-flight turn whose tool work the
                summary holds.
            turn_message_id: That turn's row id.
            persist_point: Store the point; False keeps it for the caller's
                turn only.
            excluded_failed: Row ids of the failed turns left out of the
                turn's history; recorded on the point.
            history_snapshot: The share link's snapshot in the turn's
                history or summary; recorded on the point.

        Returns:
            CompressionResult
        """
        try:
            # Load conversation if not provided
            if current_conversation:
                conversation = current_conversation
            else:
                conversation = self.conversation_service.get_conversation(
                    conversation_id, user_id
                )

            if not conversation:
                logger.warning(
                    f"Could not load conversation {conversation_id} for mid-execution compression"
                )
                return CompressionResult.failure("Conversation not found")

            # Perform compression
            return self._perform_compression(
                conversation_id,
                conversation,
                model_id,
                decoded_token,
                user_id=user_id,
                model_user_id=model_user_id,
                persist_query_index=persist_query_index,
                turn_index=turn_index,
                turn_message_id=turn_message_id,
                persist_point=persist_point,
                excluded_failed=excluded_failed,
                history_snapshot=history_snapshot,
            )

        except Exception as e:
            logger.error(
                f"Error in mid-execution compression: {str(e)}", exc_info=True
            )
            return CompressionResult.failure(str(e))

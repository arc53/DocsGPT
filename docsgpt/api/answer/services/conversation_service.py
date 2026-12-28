"""Conversation persistence service backed by Postgres.

Handles create / append / update / compression for conversations during
the answer-streaming path. Connections are opened per-operation rather
than held for the duration of a stream.
"""

import logging
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import text as sql_text

from docsgpt import tracing
from docsgpt.activity.flags import cancel_streams
from docsgpt.core.settings import settings
from docsgpt.events.publisher import publish_user_event
from docsgpt.memory.capture import announce, queue_turn
from docsgpt.memory.settings import MemoryScope
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.conversation_unread import ConversationUnreadRepository
from docsgpt.storage.db.repositories.conversations import (
    ConversationsRepository,
    HeartbeatState,
    MessageUpdateOutcome,
)
from docsgpt.storage.db.repositories.pending_tool_state import PendingToolStateRepository
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.utils import strip_null_bytes


logger = logging.getLogger(__name__)


# Shown to the user if the worker dies mid-stream and the response is never finalised.
TERMINATED_RESPONSE_PLACEHOLDER = (
    "Response was terminated prior to completion, try regenerating."
)

# A failed answer's codes for an end its user chose: a Stop, or leaving the
# stream (New Chat, a reload, a closed tab). Neither marks the chat failed.
_USER_ENDED_CODES = frozenset({"stopped", "client_disconnect"})


#: ``team_id`` left out of a create: take it from the chat's agent.
_FROM_AGENT: Any = object()


def agent_chat_team_id(
    conn: Any, *, agent_id: Optional[str], api_key: Optional[str], chatter: Optional[str]
) -> Optional[str]:
    """The team workspace a new chat with an agent lives in, for this chatter.

    A team agent's chat lives in its team when the chatter is a member or the
    team's own principal (an API-key, widget or ``/v1`` run). Anyone else
    reaching it (a public link) chats in their own Personal workspace, as with
    a personal agent.

    Args:
        conn: Open connection.
        agent_id: The agent's id, if known.
        api_key: The agent's key, when the chat came through it.
        chatter: Who the conversation is stored under (the token's ``sub``).

    Returns:
        Optional[str]: The team id, or None for Personal.
    """
    from docsgpt.workspaces.principal import team_of_principal
    from docsgpt.workspaces.roles import team_role_for

    agent = None
    if agent_id and looks_like_uuid(str(agent_id)):
        agent = AgentsRepository(conn).get_by_id(str(agent_id))
    if agent is None and api_key:
        agent = AgentsRepository(conn).find_by_key(api_key)
    owner = (agent or {}).get("user_id")
    team_id = team_of_principal(owner)
    if team_id is None or not chatter:
        return None
    if chatter == owner or team_role_for(conn, chatter, team_id):
        return team_id
    return None


def _create_team_id(team_id: Any, *, agent_id: Optional[str], api_key: Optional[str], chatter: str) -> Optional[str]:
    """The ``team_id`` a new conversation is created with: as given, else from its agent."""
    if team_id is not _FROM_AGENT:
        return str(team_id) if team_id else None
    if not agent_id and not api_key:
        return None
    with db_readonly() as conn:
        return agent_chat_team_id(conn, agent_id=agent_id, api_key=api_key, chatter=chatter)


def _final_finish_reason(llm: Any) -> Optional[str]:
    """Best-effort finish_reason of the round that actually produced the answer.

    Read from the responding provider — the fallback instance when a fallback
    served the stream, else the primary. Set by the Responses path, the
    non-streaming path, and (now) the chat-completions stream. ``None`` when
    unavailable (e.g. the stream was cut before any finish frame).
    """
    if llm is None:
        return None
    fallback = getattr(llm, "_fallback_llm", None)
    responding = getattr(llm, "_responding_provider", None)
    if fallback is not None and responding == getattr(fallback, "provider_name", None):
        fr = getattr(fallback, "_last_finish_reason", None)
        if fr is not None:
            return fr
    return getattr(llm, "_last_finish_reason", None)


class ConversationService:
    def get_conversation(
        self, conversation_id: str, user_id: str
    ) -> Optional[Dict[str, Any]]:
        """Retrieve a conversation with owner-or-shared access control.

        Returns a dict in the legacy Mongo shape — ``queries`` is a list
        of message dicts (prompt/response/...) — for compatibility with
        the streaming pipeline that consumes this shape.
        """
        if not conversation_id or not user_id:
            return None
        try:
            with db_readonly() as conn:
                repo = ConversationsRepository(conn)
                conv = repo.get_any(conversation_id, user_id)
                if conv is None:
                    logger.warning(
                        f"Conversation not found or unauthorized - ID: {conversation_id}, User: {user_id}"
                    )
                    return None
                messages = repo.get_messages(str(conv["id"]))
            conv["queries"] = messages
            conv["_id"] = str(conv["id"])
            return conv
        except Exception as e:
            logger.error(f"Error fetching conversation: {str(e)}", exc_info=True)
            return None

    def abandon_pending_approval(
        self, conversation_id: str, user_id: str, *, expires_at: datetime | None = None,
    ) -> Optional[Dict[str, Any]]:
        """Retire the turn still waiting on the user's approval, for the turn they started instead.

        See :meth:`ContinuationService.abandon_pending`.

        Args:
            conversation_id: The conversation the new turn is in.
            user_id: The user starting it.
            expires_at: Limit a confirmed skip to the round the user saw.

        Returns:
            The retired pause state, or None when none was waiting.
        """
        from docsgpt.api.answer.services.continuation_service import ContinuationService

        return ContinuationService().abandon_pending(conversation_id, user_id, expires_at=expires_at)

    def save_conversation(
        self,
        conversation_id: Optional[str],
        question: str,
        response: str,
        thought: str,
        sources: List[Dict[str, Any]],
        tool_calls: List[Dict[str, Any]],
        llm: Any,
        model_id: str,
        decoded_token: Dict[str, Any],
        index: Optional[int] = None,
        api_key: Optional[str] = None,
        agent_id: Optional[str] = None,
        is_shared_usage: bool = False,
        attachment_ids: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        visibility: str = "hidden",
        status: str = "complete",
        team_id: Any = _FROM_AGENT,
    ) -> str:
        """Save or update a conversation in Postgres.

        ``status`` lets a caller record a turn that failed without producing
        an answer. It defaults to ``complete``, matching the column default
        this path relied on before; passing ``failed`` is what stops a blank
        errored turn from rendering as an empty bubble with no retry.

        ``team_id`` is the workspace a new conversation lives in (None for
        Personal); left out, it comes from the agent
        (:func:`agent_chat_team_id`). An existing conversation keeps its own.

        Returns the string conversation id (PG UUID as string, or the
        caller-provided id if it was already a UUID).
        """
        if decoded_token is None:
            raise ValueError("Invalid or missing authentication token")
        user_id = decoded_token.get("sub")
        if not user_id:
            raise ValueError("User ID not found in token")
        current_time = datetime.now(timezone.utc)

        # Trim huge inline source text to a reasonable max before persist.
        for source in sources:
            if "text" in source and isinstance(source["text"], str):
                source["text"] = source["text"][:1000]

        message_payload = {
            "prompt": question,
            "response": response,
            "thought": thought,
            "sources": sources,
            "tool_calls": tool_calls,
            "attachments": attachment_ids,
            "model_id": model_id,
            "timestamp": current_time,
            "status": status,
        }
        if metadata:
            message_payload["metadata"] = metadata

        # Classify empty answers at the point of persistence. A tool-request
        # turn (finish_reason=tool_calls — the /v1 client-tool loop) and a
        # genuine dead-end (finish_reason=stop with no visible content) both
        # persist an empty ``response`` and are otherwise indistinguishable in
        # the stored row; log the discriminators so they can be told apart.
        if not (response or "").strip():
            logger.info(
                "empty_answer_persisted",
                extra={
                    "model": model_id,
                    "finish_reason": _final_finish_reason(llm),
                    "has_tool_calls": bool(tool_calls),
                    "tool_call_count": len(tool_calls or []),
                    "thought_len": len(thought or ""),
                    "responding_provider": getattr(llm, "_responding_provider", None),
                    "conversation_id": conversation_id,
                },
            )

        if conversation_id is not None and index is not None:
            with db_session() as conn:
                repo = ConversationsRepository(conn)
                conv = repo.get_any(conversation_id, user_id)
                if conv is None:
                    raise ValueError("Conversation not found or unauthorized")
                conv_pg_id = str(conv["id"])
                repo.update_message_at(conv_pg_id, index, message_payload)
                repo.truncate_after(conv_pg_id, index)
                # The row at ``index`` was rewritten: a point covering it is stale.
                repo.prune_compression_points(conv_pg_id, keep_up_to=index - 1)
            cancel_streams(repo.retired_message_ids)
            return conversation_id
        elif conversation_id:
            with db_session() as conn:
                repo = ConversationsRepository(conn)
                conv = repo.get_any(conversation_id, user_id)
                if conv is None:
                    raise ValueError("Conversation not found or unauthorized")
                conv_pg_id = str(conv["id"])
                # append_message expects 'metadata' key either way; normalise.
                append_payload = dict(message_payload)
                append_payload.setdefault("metadata", metadata or {})
                repo.append_message(conv_pg_id, append_payload)
            return conversation_id
        else:
            messages_summary = [
                {
                    "role": "system",
                    "content": "You are a helpful assistant that creates concise conversation titles. "
                    "Summarize conversations in 3 words or less using the same language as the user.",
                },
                {
                    "role": "user",
                    "content": "Summarise following conversation in no more than 3 words, "
                    "respond ONLY with the summary, use the same language as the "
                    "user query \n\nUser: " + question + "\n\n" + "AI: " + response,
                },
            ]

            # ``model_id`` here is the registry id (a UUID for BYOM
            # records). The LLM's own ``model_id`` is the upstream name
            # LLMCreator resolved at construction time — that's what
            # the provider's API expects. Built-ins are unaffected.
            completion = None
            if llm is not None:
                completion = llm.gen(
                    model=getattr(llm, "model_id", None) or model_id,
                    messages=messages_summary,
                    max_tokens=2000,
                )

            if not completion or not completion.strip():
                completion = question[:50] if question else "New Conversation"

            resolved_api_key: Optional[str] = None
            # A draft agent has no key, but the conversation is still its.
            resolved_agent_id: Optional[str] = agent_id or None
            if api_key:
                with db_readonly() as conn:
                    agent = AgentsRepository(conn).find_by_key(api_key)
                if agent:
                    resolved_api_key = agent.get("key")
            new_team_id = _create_team_id(
                team_id, agent_id=resolved_agent_id, api_key=resolved_api_key, chatter=user_id
            )

            with db_session() as conn:
                repo = ConversationsRepository(conn)
                conv = repo.create(
                    user_id,
                    completion,
                    agent_id=resolved_agent_id,
                    api_key=resolved_api_key,
                    is_shared_usage=bool(resolved_agent_id and is_shared_usage),
                    visibility=visibility,
                    team_id=new_team_id,
                )
                conv_pg_id = str(conv["id"])
                append_payload = dict(message_payload)
                append_payload.setdefault("metadata", metadata or {})
                repo.append_message(conv_pg_id, append_payload)
            return conv_pg_id

    def save_user_question(
        self,
        conversation_id: Optional[str],
        question: str,
        decoded_token: Dict[str, Any],
        *,
        attachment_ids: Optional[List[str]] = None,
        api_key: Optional[str] = None,
        agent_id: Optional[str] = None,
        is_shared_usage: bool = False,
        model_id: Optional[str] = None,
        request_id: Optional[str] = None,
        visibility: str = "hidden",
        status: str = "pending",
        index: Optional[int] = None,
        passthrough: Optional[Dict[str, Any]] = None,
        team_id: Any = _FROM_AGENT,
    ) -> Dict[str, Optional[str]]:
        """Reserve the placeholder message row before the LLM call.

        ``index`` triggers regenerate semantics: messages at
        ``position >= index`` are truncated so the new placeholder
        lands at ``position = index`` rather than appending.
        ``passthrough`` (already bounded) replaces the conversation's
        stored values; a turn without any clears them.
        ``team_id`` is the workspace a new conversation lives in (None for
        Personal); left out, it comes from the agent
        (:func:`agent_chat_team_id`). It never changes afterwards.

        Returns ``{"conversation_id", "message_id", "request_id", "timestamp"}``; ``timestamp`` is the
        reserved row's, the one the conversation API returns for the turn.
        """
        if decoded_token is None:
            raise ValueError("Invalid or missing authentication token")
        user_id = decoded_token.get("sub")
        if not user_id:
            raise ValueError("User ID not found in token")

        request_id = request_id or str(uuid.uuid4())

        resolved_api_key: Optional[str] = None
        # A draft agent has no key, but the conversation is still its.
        resolved_agent_id: Optional[str] = agent_id or None
        if api_key and not conversation_id:
            with db_readonly() as conn:
                agent = AgentsRepository(conn).find_by_key(api_key)
            if agent:
                resolved_api_key = agent.get("key")
        new_team_id = (
            None if conversation_id
            else _create_team_id(team_id, agent_id=resolved_agent_id, api_key=resolved_api_key, chatter=user_id)
        )

        with db_session() as conn:
            repo = ConversationsRepository(conn)
            if conversation_id:
                conv = repo.get_any(conversation_id, user_id)
                if conv is None:
                    raise ValueError("Conversation not found or unauthorized")
                conv_pg_id = str(conv["id"])
                # Regenerate / edit-prior-question: drop the message at
                # ``index`` and everything after it so the new
                # ``reserve_message`` lands at ``position=index`` rather
                # than appending at the end of the conversation.
                if isinstance(index, int) and index >= 0:
                    repo.truncate_after(conv_pg_id, keep_up_to=index - 1)
                # The latest turn's values: a turn without any clears them.
                repo.set_passthrough(conv_pg_id, passthrough or None)
            else:
                fallback_name = (question[:50] if question else "New Conversation")
                conv = repo.create(
                    user_id,
                    fallback_name,
                    agent_id=resolved_agent_id,
                    api_key=resolved_api_key,
                    is_shared_usage=bool(resolved_agent_id and is_shared_usage),
                    visibility=visibility,
                    passthrough=passthrough,
                    team_id=new_team_id,
                )
                conv_pg_id = str(conv["id"])

            row = repo.reserve_message(
                conv_pg_id,
                prompt=question,
                placeholder_response=TERMINATED_RESPONSE_PLACEHOLDER,
                request_id=request_id,
                status=status,
                attachments=attachment_ids,
                model_id=model_id,
                # Live from its first moment: the reconciler sweeps rows without a recent heartbeat.
                heartbeat=True,
            )
            message_id = str(row["id"])
            timestamp = row.get("timestamp")
        cancel_streams(repo.retired_message_ids)

        return {
            "conversation_id": conv_pg_id,
            "message_id": message_id,
            "request_id": request_id,
            "timestamp": timestamp,
        }

    def update_message_status(self, message_id: str, status: str) -> bool:
        """Cheap status-only transition (e.g. ``pending → streaming``)."""
        if not message_id:
            return False
        with db_session() as conn:
            return ConversationsRepository(conn).update_message_status(
                message_id, status,
            )

    def mark_streaming(self, message_id: str) -> bool:
        """``pending → streaming`` and a fresh heartbeat, in one transaction."""
        if not message_id:
            return False
        with db_session() as conn:
            repo = ConversationsRepository(conn)
            changed = repo.update_message_status(message_id, "streaming")
            repo.heartbeat_message(message_id)
            return changed

    def was_superseded(self, message_id: str) -> bool:
        """True when a retry/edit truncation deleted this message's row.

        Args:
            message_id: The reserved message id the stream was writing to.

        Returns:
            True if the row was deliberately superseded rather than lost.
        """
        if not message_id:
            return False
        with db_readonly() as conn:
            return ConversationsRepository(conn).was_superseded(message_id)

    def heartbeat_message(self, message_id: str) -> bool:
        """Bump ``message_metadata.last_heartbeat_at`` so the reconciler's
        staleness sweep counts the row as alive. No-ops on terminal rows.
        """
        if not message_id:
            return False
        with db_session() as conn:
            return ConversationsRepository(conn).heartbeat_message(message_id)

    def heartbeat_message_state(self, message_id: str) -> HeartbeatState:
        """Heartbeat, reporting whether the row is live, terminal, or gone.

        Args:
            message_id: UUID of the message row.

        Returns:
            HeartbeatState: What the row was at stamp time.
        """
        if not message_id:
            return HeartbeatState.MISSING
        with db_session() as conn:
            return ConversationsRepository(conn).heartbeat_message_state(
                message_id
            )

    def finalize_message(
        self,
        message_id: str,
        response: str,
        *,
        thought: str = "",
        sources: Optional[List[Dict[str, Any]]] = None,
        tool_calls: Optional[List[Dict[str, Any]]] = None,
        model_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        status: str = "complete",
        error: Optional[BaseException] = None,
        title_inputs: Optional[Dict[str, Any]] = None,
        async_title_generation: bool = False,
        mark_unread_when_away: bool = False,
        claim: Optional[tuple[str, str]] = None,
        memory_scope: Optional[MemoryScope] = None,
    ) -> MessageUpdateOutcome:
        """Commit the response and tool_call confirms in one transaction.

        The outcome propagates directly from ``update_message_by_id`` so
        callers (notably the SSE abort handler) can tell a fresh
        finalize from "the row was already terminal" — the latter must
        still be treated as success when the prior state was
        ``complete``.

        ``mark_unread_when_away``: the answer finished on its own (not a Stop
        or a dropped connection, which also save as ``complete``), so a listed
        chat is marked unread unless its owner is watching it, as a failure
        is. Only the caller knows how the stream ended.

        ``claim``: the claim on the paused turn this answer resumed. Nothing is
        saved once another request has it.

        ``memory_scope``: the turn ended by itself and its agent reviews
        finished turns for its memory (``docsgpt.memory``). The review is
        queued in this transaction and runs on the worker; it can neither
        delay nor undo the save.

        Raises:
            ContinuationNotPendingError: The claim is gone.
        """
        if not message_id:
            return MessageUpdateOutcome.INVALID
        sources = sources or []
        for source in sources:
            if "text" in source and isinstance(source["text"], str):
                source["text"] = source["text"][:1000]

        merged_metadata: Dict[str, Any] = dict(metadata or {})
        if status == "failed" and error is not None:
            merged_metadata.setdefault(
                "error", f"{type(error).__name__}: {str(error)}"
            )

        # Postgres rejects NUL in text and jsonb; a NUL-laden tool result
        # reaching this transaction would lose the whole conversation save.
        update_fields: Dict[str, Any] = strip_null_bytes(
            {
                "response": response,
                "status": status,
                "thought": thought,
                "sources": sources,
                "tool_calls": tool_calls or [],
                "metadata": merged_metadata,
            }
        )
        if model_id is not None:
            update_fields["model_id"] = model_id

        # Atomic message update + tool_call_attempts confirm; the
        # ``only_if_non_terminal`` guard prevents a late stream from
        # retracting a row the reconciler already escalated.
        #
        # Exception: a *successful* finalize is allowed to reclaim a row the
        # reconciler failed for staleness. A stream that reaches this point
        # with an answer was self-evidently not stuck, so refusing it throws
        # away real output and leaves the user staring at "Response was
        # terminated prior to completion". Only on success — a late failure
        # must never overwrite the reconciler's failure with a different one.
        reclaim = status == "complete"
        memory_update = None
        with db_session() as conn:
            if claim is not None and not PendingToolStateRepository(conn).holds_claim(*claim, message_id):
                from docsgpt.api.answer.services.continuation_service import (
                    NOT_PENDING_MESSAGE,
                    ContinuationNotPendingError,
                )

                raise ContinuationNotPendingError(NOT_PENDING_MESSAGE)
            repo = ConversationsRepository(conn)
            outcome = repo.update_message_by_id(
                message_id, update_fields,
                only_if_non_terminal=True,
                reclaim_reconciler_failed=reclaim,
            )
            if outcome is not MessageUpdateOutcome.UPDATED:
                logger.warning(
                    f"finalize_message: no row updated for message_id={message_id} "
                    f"(outcome={outcome.value} — possibly already terminal)"
                )
                return outcome
            repo.confirm_executed_tool_calls(message_id)
            if memory_scope is not None and status == "complete":
                memory_update = queue_turn(conn, memory_scope, message_id)
            # Activity marks a chat failed while it is unread; a Stop or a
            # dropped connection (New Chat, a reload) is the user's own doing.
            failed = status == "failed" and merged_metadata.get("error_code") not in _USER_ENDED_CODES
            finished = status == "complete" and mark_unread_when_away
            landed_chat = (
                ConversationUnreadRepository(conn).listed_chat_of_message(message_id)
                if failed or finished
                else None
            )
        if memory_update is not None:
            announce(memory_update)
        # Outside the txn: whether the owner is watching is a Redis read.
        if landed_chat is not None:
            from docsgpt.notifications.notify import mark_unread_unless_watching

            mark_unread_unless_watching(*landed_chat, begin=db_session)

        # Outside the txn — title-gen is a multi-second LLM round trip.
        # ``failed`` counts too: the conversation is still listed, and
        # ``_maybe_generate_title`` only regenerates while the name is still
        # the question-prefix fallback. Skipping it here would strand a
        # conversation whose first turn failed with the raw prompt as its
        # name forever, because by turn two the fallback no longer matches.
        if title_inputs and status in ("complete", "failed"):
            if async_title_generation:
                threading.Thread(
                    # The title is part of the run: its call bills the run's
                    # payer, kind and workspace, and meets its limits.
                    target=tracing.wrap(self._generate_title_safely),
                    args=(message_id, title_inputs),
                    name="docsgpt-title-generation",
                    daemon=True,
                ).start()
            else:
                self._generate_title_safely(message_id, title_inputs)
        return MessageUpdateOutcome.UPDATED

    def _generate_title_safely(
        self, message_id: str, title_inputs: Dict[str, Any]
    ) -> None:
        """Generate a title in its own DB transaction without surfacing errors.

        A listed chat's new name then goes to its owner's tabs as
        ``conversation.renamed``, after the commit, so the sidebar swaps the
        question-prefix fallback for it without refetching its list. The
        event names the fallback as ``previous``: a tab that shows another
        name by then (the user renamed it) keeps that one.
        """
        try:
            with db_session() as conn:
                renamed = self._maybe_generate_title(conn, message_id, title_inputs)
                listed = (
                    ConversationUnreadRepository(conn).listed_chat_of_message(message_id)
                    if renamed is not None
                    else None
                )
        except Exception as e:
            if getattr(e, "stops_run", False):
                # The run's limit is used up: the chat keeps its question as its name.
                logger.info("finalize_message title skipped: the run's limit is used up")
                return
            logger.error(
                f"finalize_message title generation failed: {e}",
                exc_info=True,
            )
            return
        if renamed is not None and listed is not None:
            name, previous = renamed
            conversation_id, user_id = listed
            publish_user_event(
                user_id,
                "conversation.renamed",
                {"conversation_id": conversation_id, "name": name, "previous": previous},
                scope={"kind": "conversation", "id": conversation_id},
            )

    def _maybe_generate_title(
        self,
        conn,
        message_id: str,
        title_inputs: Dict[str, Any],
    ) -> Optional[tuple[str, str]]:
        """Generate an LLM-summarised conversation name if one isn't set yet.

        Args:
            conn: The open transaction the rename is written in.
            message_id: The answered message; its conversation is renamed.
            title_inputs: ``llm``, ``question``, ``response``, ``model_id`` and
                ``fallback_name``.

        Returns:
            ``(name, previous)`` when the chat was renamed from ``previous``,
            else None.
        """
        llm = title_inputs.get("llm")
        question = title_inputs.get("question") or ""
        response = title_inputs.get("response") or ""
        fallback_name = title_inputs.get("fallback_name") or question[:50]
        if llm is None:
            return None

        row = conn.execute(
            sql_text(
                "SELECT c.id, c.name FROM conversation_messages m "
                "JOIN conversations c ON c.id = m.conversation_id "
                "WHERE m.id = CAST(:mid AS uuid)"
            ),
            {"mid": message_id},
        ).fetchone()
        if row is None:
            return None
        conv_id, current_name = str(row[0]), row[1]
        if current_name and current_name != fallback_name:
            return None

        messages_summary = [
            {
                "role": "system",
                "content": "You are a helpful assistant that creates concise conversation titles. "
                "Summarize conversations in 3 words or less using the same language as the user.",
            },
            {
                "role": "user",
                "content": "Summarise following conversation in no more than 3 words, "
                "respond ONLY with the summary, use the same language as the "
                "user query \n\nUser: " + question + "\n\n" + "AI: " + response,
            },
        ]
        completion = llm.gen(
            model=getattr(llm, "model_id", None) or title_inputs.get("model_id"),
            messages=messages_summary,
            # Reasoning-capable default models spend the whole budget inside
            # reasoning_content before emitting any title, so 500 came back empty
            # (finish_reason=length). Give room to finish and still produce the
            # 3-word title; non-reasoning models stop far short of this cap.
            max_tokens=2000,
        )
        if not completion or not completion.strip():
            completion = fallback_name or "New Conversation"
        name = completion.strip()
        # Only over the name read before the LLM call: a rename the user saved
        # during that call wins, and the chat is not announced as renamed.
        updated = conn.execute(
            sql_text(
                "UPDATE conversations SET name = :name, updated_at = now() "
                "WHERE id = CAST(:id AS uuid) AND name IS NOT DISTINCT FROM CAST(:current AS text)"
            ),
            {"id": conv_id, "name": name, "current": current_name},
        )
        if updated.rowcount == 0:
            return None
        return name, current_name or fallback_name

    def update_compression_metadata(
        self, conversation_id: str, compression_metadata: Dict[str, Any]
    ) -> None:
        """Persist compression flags and append a compression point.

        Mirrors the Mongo-era ``$set`` + ``$push $slice`` on
        ``compression_metadata`` but goes through the PG repo API.
        """
        try:
            with db_session() as conn:
                repo = ConversationsRepository(conn)
                # conversation_id here comes from the streaming pipeline
                # which has already resolved it; accept either UUID or
                # legacy id for safety.
                conv = repo.get_by_legacy_id(conversation_id)
                conv_pg_id = (
                    str(conv["id"]) if conv is not None else conversation_id
                )
                # A mid-turn point whose turn was replaced is refused; the
                # flags then stay as they are.
                if not repo.append_compression_point(
                    conv_pg_id,
                    compression_metadata,
                    max_points=settings.COMPRESSION_MAX_HISTORY_POINTS,
                ):
                    logger.info(
                        f"Compression point not stored for conversation {conversation_id}: its turn is gone"
                    )
                    return
                repo.set_compression_flags(
                    conv_pg_id,
                    is_compressed=True,
                    last_compression_at=compression_metadata.get("timestamp"),
                )
            logger.info(
                f"Updated compression metadata for conversation {conversation_id}"
            )
        except Exception as e:
            logger.error(
                f"Error updating compression metadata: {str(e)}", exc_info=True
            )
            raise

    def get_compression_metadata(
        self, conversation_id: str
    ) -> Optional[Dict[str, Any]]:
        """Fetch the stored compression metadata JSONB blob for a conversation."""
        try:
            with db_readonly() as conn:
                repo = ConversationsRepository(conn)
                conv = repo.get_by_legacy_id(conversation_id)
                if conv is None:
                    # Fallback to UUID lookup without user scoping — the
                    # caller already holds an authenticated conversation
                    # id from the streaming path. Gate on id shape so a
                    # non-UUID (legacy ObjectId that wasn't backfilled)
                    # doesn't reach CAST — the cast raises and spams the
                    # logs with a stack trace on every call.
                    if not looks_like_uuid(conversation_id):
                        return None
                    result = conn.execute(
                        sql_text(
                            "SELECT compression_metadata FROM conversations "
                            "WHERE id = CAST(:id AS uuid)"
                        ),
                        {"id": conversation_id},
                    )
                    row = result.fetchone()
                    return row[0] if row is not None else None
            return conv.get("compression_metadata") if conv else None
        except Exception as e:
            logger.error(
                f"Error getting compression metadata: {str(e)}", exc_info=True
            )
            return None

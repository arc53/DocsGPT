"""Service for saving and restoring tool-call continuation state.

When a stream pauses (tool needs approval or client-side execution),
the full execution state is persisted to Postgres so the client can
resume later by sending tool_actions.
"""

import logging
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional

from sqlalchemy import Connection

from docsgpt.agents.tools.ask_user import AWAITING_ANSWER, is_awaiting_answer, pending_call_card, question_payload
from docsgpt.agents.workflows.schemas import DEFAULT_WAIT, WAIT_SECONDS
from docsgpt.connectors.attribution import client_sources
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.conversations import (
    ConversationsRepository,
    MessageUpdateOutcome,
)
from docsgpt.storage.db.repositories.pending_tool_state import (
    PENDING_STATE_TTL_SECONDS,
    PendingToolStateRepository,
)
from docsgpt.storage.db.serialization import coerce_pg_native as _make_serializable
from docsgpt.storage.db.session import db_readonly, db_session

logger = logging.getLogger(__name__)

# Re-export so the existing tests at tests/api/answer/services/test_continuation_service_pg.py
# can keep importing ``_make_serializable`` from here.
__all__ = [
    "_make_serializable",
    "answered_call_ids",
    "checkpoints_decisions",
    "ContinuationNotPendingError",
    "ContinuationService",
    "InvalidToolActionsError",
    "NOT_PENDING_CODE",
    "NOT_PENDING_MESSAGE",
    "parse_pause_deadline",
    "PENDING_STATE_TTL_SECONDS",
    "RETIRED_EXPIRED",
    "RETIRED_MOVED_ON",
    "ResumeInProgressError",
    "ResumeModelUnavailableError",
    "ended_on_retired_pause",
    "question_action_problem",
    "retire_paused_message",
]


class ResumeInProgressError(ValueError):
    """Raised when another request already owns a continuation claim."""


# The single wording every route answers this condition with. Handlers render
# this constant rather than ``str(exc)`` so no exception text — and nothing an
# exception might later be constructed from — can reach a response body.
RESUME_IN_PROGRESS_MESSAGE = "Resume already in progress for this conversation."


class ResumeModelUnavailableError(ValueError):
    """The saved model cannot be used. Keep the pause and hide private model details."""

    code = "resume_model_unavailable"
    message = "The original model is unavailable. Try again later or start a new chat with another model."

    def __init__(self) -> None:
        super().__init__(self.message)


class ContinuationNotPendingError(ValueError):
    """Raised when tool actions answer a pause that is no longer waiting.

    It was decided, moved past by a new turn, or expired; or the actions name
    calls another pause is waiting on (a stale tab). Nothing was run.
    """


#: What every route answers a decision for a pause that is no longer waiting with.
NOT_PENDING_MESSAGE = "This request is no longer pending."

#: The error code that goes with :data:`NOT_PENDING_MESSAGE`.
NOT_PENDING_CODE = "tool_call_not_pending"


def parse_pause_deadline(value: str) -> datetime:
    """Parse the exact round identifier from a card, rejecting missing time zones."""
    try:
        deadline = datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ContinuationNotPendingError(NOT_PENDING_MESSAGE) from exc
    if deadline.tzinfo is None:
        raise ContinuationNotPendingError(NOT_PENDING_MESSAGE)
    return deadline


class InvalidToolActionsError(ValueError):
    """Raised when tool actions don't fit the calls their pause waits on. Nothing was run.

    A question call given a decision, say, or an approval given an answer
    (see :func:`question_action_problem`). The pause keeps waiting, so the
    client can send the actions again, corrected.

    Attributes:
        code: The error code every route answers this refusal with.
        message: The problem, worded for the client; routes send it as is.
    """

    code = "invalid_tool_actions"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


#: A pause retired because the user started a new turn instead of answering it.
RETIRED_MOVED_ON = "moved_on"

#: A pause retired because its TTL ran out before anyone answered it.
RETIRED_EXPIRED = "expired"

#: The message metadata key a retired pause's message carries: why it was retired.
PAUSE_RETIRED_KEY = "pause_retired"

#: What the model and the chat read for a call that never ran, by (waiting on the client, why).
_NOT_RUN_TEXT = {
    (False, RETIRED_MOVED_ON): "Not run: the conversation moved on before this call was approved.",
    (False, RETIRED_EXPIRED): "Not run: the approval request expired before anyone answered it.",
    (True, RETIRED_MOVED_ON): "Not run: the conversation moved on before the app ran this call.",
    (True, RETIRED_EXPIRED): "Not run: the request for the app to run this call expired.",
}

#: What the model and the chat read for questions (``ask_user``) nobody answered, by why.
_NOT_ANSWERED_TEXT = {
    RETIRED_MOVED_ON: "Not answered: the conversation moved on before the user answered these questions.",
    RETIRED_EXPIRED: "Not answered: the questions expired before the user answered them.",
}

#: Statuses of a call still waiting for the user or the client.
_WAITING = frozenset({"awaiting_approval", "requires_client_execution", AWAITING_ANSWER})

#: The decisions a call that waits for approval (or the client) takes.
_DECISIONS = frozenset({"approved", "denied"})

#: Fields of a pending call the chat keeps on a call it shows (device, service).
_SHOWN_PENDING_KEYS = ("device_id", "connector_key", "connector_name", "access", "sent_arguments")


def pause_ttl_seconds(calls: List[Dict], config: Mapping[str, Any]) -> int:
    """Choose one wait for the round, including a mix of approvals and questions.

    Outside clients answer their own calls. A Connect prompt also uses
    awaiting_approval, but signing in alone keeps the short client wait.
    """
    if not config.get("external_api_caller") and not config.get("is_v1"):
        for call in calls:
            if is_awaiting_answer(call) or (
                call.get("pause_type") == "awaiting_approval" and not call.get("connection_required")
            ):
                return WAIT_SECONDS[DEFAULT_WAIT]
    return PENDING_STATE_TTL_SECONDS


def checkpoints_decisions(state: Mapping[str, Any]) -> bool:
    """Whether this chat will record the human response before executing any calls."""
    config = state.get("agent_config") or {}
    return bool(
        config.get("reserved_message_id")
        and not config.get("external_api_caller")
        and any(
            isinstance(call, dict) and call.get("pause_type") in (AWAITING_ANSWER, "awaiting_approval")
            for call in state.get("pending_tool_calls") or []
        )
    )


def answered_call_ids(tool_actions: Any) -> List[str]:
    """The call ids a resume request answers, in order (an unusable entry as ``""``, which matches nothing).

    Args:
        tool_actions: The request's ``tool_actions``.

    Returns:
        One id per action.
    """
    return [
        str(action.get("call_id") or "") if isinstance(action, dict) else ""
        for action in tool_actions or []
    ]


def not_run_entry(pending: Mapping[str, Any], reason: str) -> Dict[str, Any]:
    """The message's record of a call its pause was waiting on, which never ran.

    Questions nobody answered are recorded the same way, worded as not
    answered, with their normalized questions as the arguments (as an
    answered call keeps them), so the chat can still show what was asked.

    Args:
        pending: The pending call as the pause saved it.
        reason: :data:`RETIRED_MOVED_ON` or :data:`RETIRED_EXPIRED`.

    Returns:
        A ``denied`` tool call carrying ``not_run`` (the reason) and, as its
        result, the sentence later turns replay to the model.
    """
    asks = is_awaiting_answer(pending)
    for_client = pending.get("pause_type") == "requires_client_execution"
    entry: Dict[str, Any] = {
        "tool_name": pending.get("tool_name") or "unknown",
        "call_id": pending.get("call_id"),
        "action_name": pending.get("llm_name") or pending.get("name") or pending.get("action_name"),
        "arguments": question_payload(pending) if asks else pending.get("arguments") or {},
        "result": _NOT_ANSWERED_TEXT[reason] if asks else _NOT_RUN_TEXT[(for_client, reason)],
        "status": "denied",
        "not_run": reason,
    }
    for key in _SHOWN_PENDING_KEYS:
        if pending.get(key):
            entry[key] = pending[key]
    return entry


def _known_decision(action: Mapping[str, Any]) -> bool:
    """Whether a resume action carries ``decision`` ``approved`` or ``denied``."""
    decision = action.get("decision")
    return isinstance(decision, str) and decision in _DECISIONS


def question_action_problem(
    pending_tool_calls: Any, tool_actions: Any, *, result_denies_approval: bool = False
) -> Optional[str]:
    """What is wrong with the resume actions for a pause's question, approval and other calls, if anything.

    A call waiting on questions (``awaiting_answer``) takes exactly one of a
    non-empty ``answer`` or ``skipped: true``, and never a ``decision`` or a
    ``result``; any other call never takes ``answer`` or ``skipped``. A call
    waiting for approval takes a ``decision`` of ``approved`` or ``denied``,
    never a ``result``: a reply can't stand in for the approval. Any other
    call takes a ``result`` or one of those decisions. So every call an
    action names gets an answer in the transcript. Actions naming calls the
    pause does not wait on are checked elsewhere (a call no action names is
    denied).

    Args:
        pending_tool_calls: The calls the pause waits on.
        tool_actions: The request's ``tool_actions``.
        result_denies_approval: Let a ``result`` through for an approval call,
            which the resumed turn then denies (``/v1``, whose clients can only
            send a tool message).

    Returns:
        The problem, addressed to the client, or None when the actions fit.
    """
    by_id = {
        str(call.get("call_id")): call
        for call in pending_tool_calls or []
        if isinstance(call, dict)
    }
    for action in tool_actions or []:
        if not isinstance(action, dict):
            continue
        pending = by_id.get(str(action.get("call_id") or ""))
        if pending is None:
            continue
        if is_awaiting_answer(pending):
            if "decision" in action or "result" in action:
                return "A question call takes an answer or skipped, not a decision or a result."
            answer = action.get("answer")
            answered = isinstance(answer, str) and bool(answer.strip())
            skipped = action.get("skipped") is True
            if answered == skipped:
                return "A question call takes either a non-empty answer or skipped: true."
        elif "answer" in action or "skipped" in action:
            return "Only a question call takes an answer or skipped."
        elif pending.get("pause_type") == "awaiting_approval":
            if "result" in action:
                if not result_denies_approval:
                    return "An approval call takes a decision, approved or denied, not a result."
            elif not _known_decision(action):
                return "An approval call takes a decision: approved or denied."
        elif "result" not in action and not _known_decision(action):
            return "A call takes a result, or a decision: approved or denied."
    return None


def ended_on_retired_pause(turn: Mapping[str, Any]) -> bool:
    """Whether a stored turn ended on a pause nobody answered (see :func:`retire_paused_message`).

    Its ``response`` is then the text written before its calls, not an answer
    written after their results. The message's ``pause_retired`` metadata marks
    it; a call carrying ``not_run`` (written in the same update) marks it too,
    for a turn whose metadata did not travel with it.

    Args:
        turn: A history entry or a message row (``metadata``, ``tool_calls``).

    Returns:
        True when the turn was retired.
    """
    metadata = turn.get("metadata")
    if isinstance(metadata, Mapping) and metadata.get(PAUSE_RETIRED_KEY):
        return True
    return any(isinstance(call, Mapping) and call.get("not_run") for call in turn.get("tool_calls") or [])


def _interrupted_calls(
    conn: Connection, state: Mapping[str, Any], pending: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Restore accepted answers and recorded results, never retry an uncertain side effect."""
    from docsgpt.agents.tool_executor import result_status, truncate_tool_result
    from docsgpt.agents.tools.ask_user import SKIPPED_TEXT
    from docsgpt.storage.db.repositories.tool_call_attempts import ToolCallAttemptsRepository

    config = state["agent_config"]
    accepted = config["accepted_calls"]
    client_results = accepted.get("client_results")
    results = ToolCallAttemptsRepository(conn).completed_results(
        config["reserved_message_id"], state["user_id"], state["resumed_at"]
    )
    cards = []
    for call in pending:
        call_id = call["call_id"]
        card = pending_call_card(call)
        client_call = call.get("pause_type") == "requires_client_execution"
        approved = call_id in accepted["approved"]
        client_result = client_results.get(call_id) if client_call and isinstance(client_results, dict) else None
        if is_awaiting_answer(call):
            answer = accepted["answers"].get(call_id)
            card.update(status="success" if answer else "skipped", result=truncate_tool_result(answer or SKIPPED_TEXT))
        elif (
            not approved
            and isinstance(client_result, dict)
            and client_result.get("status") in ("completed", "error")
            and isinstance(client_result.get("result"), str)
        ):
            card.update(status=client_result["status"], result=client_result["result"])
        elif not approved and (
            not client_call or (isinstance(client_results, dict) and call_id not in client_results)
        ):
            # Omitted calls are denied. Older checkpoints did not capture client
            # results at all, so their missing output remains uncertain.
            card.update(status="denied", result="Tool execution denied by user.")
        elif call_id in results:
            result, is_error = results[call_id]
            card.update(status="error" if is_error else result_status(result), result=truncate_tool_result(result))
        else:
            card.update(
                status="error", result="The turn was interrupted. Check whether this action ran before retrying."
            )
        cards.append(card)
    return cards


def paused_message_view(
    conn: Connection, state: Mapping[str, Any], reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Build the same turn for a reopened card and its final record.

    Args:
        conn: The connection reading the message.
        state: The pause for this message.
        reason: Why the pause ended, or None while it still waits.

    Returns:
        The public fields of the turn, even when journal retention is shorter
        than the wait. Older pauses may have only the journal.
    """
    from docsgpt.api.answer.segments import merge_tool_calls
    from docsgpt.monitors import secret_refs
    from docsgpt.storage.db.repositories.message_events import MessageEventsRepository
    from docsgpt.utils import strip_null_bytes

    agent_config = state.get("agent_config") or {}
    message_id = str(agent_config.get("reserved_message_id") or "")
    prior = agent_config.get("prior_turn")
    earlier = agent_config.get("prior_tool_calls")
    partial = prior if isinstance(prior, dict) else {}
    saved_sources = agent_config.get("retrieved_docs") or []
    resuming = state.get("status") == "resuming" and reason is None
    observed = state.get("observed_calls")
    if resuming or (reason == "interrupted" and observed is None):
        # The claim separates the saved prefix from this attempt, even when
        # old events expired or the same pause was released and retried.
        partial = MessageEventsRepository(conn).reconstruct_partial(
            message_id, since=state.get("resumed_at") if partial else None,
            prior={"sources": saved_sources, **partial},
        )
        observed = partial["tool_calls"]
    elif not partial or not isinstance(earlier, list):
        journal = MessageEventsRepository(conn).reconstruct_partial(message_id)
        if saved_sources:
            journal["sources"] = saved_sources
        partial = {**journal, **partial}
        if not isinstance(earlier, list):
            earlier = journal["tool_calls"]
    earlier = [call for call in earlier or [] if isinstance(call, dict) and call.get("status") not in _WAITING]
    pending = [call for call in state.get("pending_tool_calls") or [] if isinstance(call, dict)]
    if resuming:
        # Only the stream holding the claim can resolve these calls.
        cards = []
    elif agent_config.get("accepted_calls"):
        cards = _interrupted_calls(conn, state, pending)
    elif reason:
        cards = [not_run_entry(call, reason) for call in pending]
    else:
        cards = [{**pending_call_card(call), "expires_at": state["expires_at"]} for call in pending]
    tool_calls = merge_tool_calls(earlier, cards)
    if observed:
        unfinished = _WAITING if resuming else _WAITING | {"pending"}
        tool_calls = merge_tool_calls(tool_calls, [call for call in observed if call.get("status") not in unfinished])
    response, thought = partial.get("response", ""), partial.get("thought", "")
    # The journal was sealed when the paused stream ended; seal again so a
    # secret the owner showed the assistant can never reach the stored row.
    exposed = secret_refs.exposed_values(str(state.get("user_id") or ""))
    if exposed:
        response, thought, tool_calls = secret_refs.redact((response, thought, tool_calls), exposed)

    # A source event is a full replacement, including an empty search result.
    sources = client_sources([doc for doc in partial.get("sources", saved_sources) if isinstance(doc, dict)])
    for source in sources:
        if isinstance(source.get("text"), str):
            source["text"] = source["text"][:1000]

    return strip_null_bytes({
        "response": response,
        "thought": thought,
        "sources": sources,
        "tool_calls": tool_calls,
        "segments": partial.get("segments") or [],
    })


def retire_paused_message(conn: Connection, state: Mapping[str, Any], reason: str) -> Optional[str]:
    """Finalize an unanswered pause or recover a decision interrupted by a restart.

    The message keeps what the turn did: its text so far, every call from
    every approval round (the ones that ran, as they ran), and the calls the
    pause waited on as never run. It becomes ``complete``, the calls that ran
    are confirmed, and the stream order is saved so a reload shows the turn as
    it streamed. A message that is already terminal is left alone.

    Args:
        conn: The transaction to write in (the one that took the pause, when
            there is one, so the two land together).
        state: The ``pending_tool_state`` row that was taken.
        reason: Why the pause ended, including an interrupted accepted decision.

    Returns:
        The message id when the message was finalized, else None.
    """
    message_id = str((state.get("agent_config") or {}).get("reserved_message_id") or "")
    if not looks_like_uuid(message_id):
        return None

    fields = paused_message_view(conn, state, reason)
    metadata: Dict[str, Any] = {PAUSE_RETIRED_KEY: reason}
    segments = fields.pop("segments")
    if segments:
        metadata["segments"] = segments
    fields.update(metadata=metadata, status="complete")
    repo = ConversationsRepository(conn)
    outcome = repo.update_message_by_id(
        message_id, fields, only_if_non_terminal=True, reclaim_reconciler_failed=True
    )
    if outcome is not MessageUpdateOutcome.UPDATED:
        logger.info(
            "retired pause left message %s as it was (outcome=%s)", message_id, outcome.value,
        )
        return None
    repo.confirm_executed_tool_calls(message_id)
    return message_id


def publish_pause_retired(
    user: str, conversation_id: str, message_id: Optional[str], reason: str
) -> None:
    """Tell the user's tabs a pause is over, so its approval toast and card stop asking.

    Best-effort: a failure is logged.

    Args:
        user: The owner.
        conversation_id: The conversation.
        message_id: The paused message, when known (the toast is matched on it).
        reason: Why: ``decided``, :data:`RETIRED_MOVED_ON` or :data:`RETIRED_EXPIRED`.
    """
    try:
        from docsgpt.events.publisher import publish_user_event

        payload: Dict[str, Any] = {"conversation_id": conversation_id, "reason": reason}
        if message_id:
            payload["message_id"] = str(message_id)
        publish_user_event(
            user, "tool.approval.cleared", payload, scope={"kind": "conversation", "id": conversation_id}
        )
    except Exception:
        logger.exception("publishing tool.approval.cleared (%s) failed", reason)


class ContinuationService:
    """Manages pending tool-call state in Postgres."""

    def __init__(self):
        # No-op constructor retained for call-site compatibility. State
        # lives in Postgres now; each operation opens its own short-lived
        # session rather than holding a connection on the service.
        pass

    def save_state(
        self,
        conversation_id: str,
        user: str,
        messages: List[Dict],
        pending_tool_calls: List[Dict],
        tools_dict: Dict,
        tool_schemas: List[Dict],
        agent_config: Dict,
        client_tools: Optional[List[Dict]] = None,
        claim: Optional[tuple[str, str]] = None,
    ) -> str:
        """Save execution state for later continuation.

        ``conversation_id`` may be a Postgres UUID or the legacy Mongo
        ``ObjectId`` string — the latter is resolved via
        ``conversations.legacy_mongo_id`` to find the matching row.

        Args:
            conversation_id: The conversation this state belongs to.
            user: Owner user ID.
            messages: Full messages array at the pause point.
            pending_tool_calls: Tool calls awaiting client action.
            tools_dict: Serializable tools configuration dict.
            tool_schemas: LLM-formatted tool schemas (agent.tools).
            agent_config: Config needed to recreate the agent on resume.
            client_tools: Client-provided tool schemas for client-side execution.
            claim: The claim on the pause this turn resumed and pauses again: the state is saved only while
                it is held.

        Returns:
            The ISO 8601 deadline stored by Postgres, for the stream and chat cards.

        Raises:
            ContinuationNotPendingError: Another request has the claimed pause by now, or a later question of the
                conversation waits, which ends this turn: its message is saved with what it did.
        """
        with db_session() as conn:
            conv = ConversationsRepository(conn).get_by_legacy_id(conversation_id)
            if conv is not None:
                pg_conv_id = conv["id"]
            elif looks_like_uuid(conversation_id):
                pg_conv_id = conversation_id
            else:
                # Unresolvable legacy ObjectId — downstream ``CAST AS uuid``
                # would raise and poison the save. Surface the mismatch so
                # the caller can decide (the stream loop in routes/base.py
                # already wraps this in try/except).
                raise ValueError(
                    f"Cannot save continuation state: conversation_id "
                    f"{conversation_id!r} is neither a PG UUID nor a "
                    f"backfilled legacy Mongo id."
                )
            repo = PendingToolStateRepository(conn)
            later = None
            if claim is not None and not repo.holds_claim(*claim):
                if not repo.holds_claim(*claim, agent_config.get("reserved_message_id")):
                    raise ContinuationNotPendingError(NOT_PENDING_MESSAGE)
                later = repo.load_state_any(pg_conv_id, user)
            if later is not None:
                # A later question waits on the conversation's one row. The turn is over
                # then, with what it did, as when the question comes after its pause.
                retire_paused_message(conn, _make_serializable({
                    "user_id": user, "agent_config": agent_config, "pending_tool_calls": pending_tool_calls,
                }), RETIRED_MOVED_ON)
            else:
                saved = repo.save_state(
                    pg_conv_id,
                    user,
                    messages=_make_serializable(messages),
                    pending_tool_calls=_make_serializable(pending_tool_calls),
                    tools_dict=_make_serializable(tools_dict),
                    tool_schemas=_make_serializable(tool_schemas),
                    agent_config=_make_serializable(agent_config),
                    client_tools=_make_serializable(client_tools) if client_tools else None,
                    ttl_seconds=pause_ttl_seconds(pending_tool_calls, agent_config),
                )
        if later is not None:
            raise ContinuationNotPendingError(NOT_PENDING_MESSAGE)

        logger.info(
            f"Saved continuation state for conversation {conversation_id} "
            f"with {len(pending_tool_calls)} pending tool call(s)"
        )
        return saved["expires_at"]

    def load_state(
        self, conversation_id: str, user: str
    ) -> Optional[Dict[str, Any]]:
        """Load pending continuation state.

        Returns:
            The state dict, or None if no pending state exists.
        """
        with db_readonly() as conn:
            conv = ConversationsRepository(conn).get_by_legacy_id(conversation_id)
            if conv is not None:
                pg_conv_id = conv["id"]
            elif looks_like_uuid(conversation_id):
                pg_conv_id = conversation_id
            else:
                # Unresolvable legacy ObjectId → no state can exist for it.
                return None
            doc = PendingToolStateRepository(conn).load_state(pg_conv_id, user)
        if not doc:
            return None
        return doc

    def claim_state(
        self, conversation_id: str, user: str, call_ids: Optional[List[str]] = None,
        *, expires_at: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Atomically claim live state or classify an active duplicate.

        Args:
            conversation_id: The conversation.
            user: The owner.
            call_ids: The calls the request answers. When given, only a pause
                waiting on all of them is claimed.
            expires_at: The precise deadline the app received for the displayed
                round. Older clients may omit it.

        Returns:
            The claimed state, or None when no pause is waiting.

        Raises:
            ResumeInProgressError: Another request is resuming this pause.
            ContinuationNotPendingError: A pause is waiting, but not on these
                calls (they belong to one that is over).
        """
        with db_session() as conn:
            conv = ConversationsRepository(conn).get_by_legacy_id(conversation_id)
            if conv is not None:
                pg_conv_id = conv["id"]
            elif looks_like_uuid(conversation_id):
                pg_conv_id = conversation_id
            else:
                return None
            repo = PendingToolStateRepository(conn)
            deadline = parse_pause_deadline(expires_at) if expires_at is not None else None
            claimed = repo.claim_state(pg_conv_id, user, call_ids, expires_at=deadline)
            if not claimed:
                existing = repo.load_state_any(pg_conv_id, user)
                if existing and existing.get("status") == "resuming":
                    raise ResumeInProgressError(RESUME_IN_PROGRESS_MESSAGE)
                if call_ids is not None and repo.load_state(pg_conv_id, user) is not None:
                    raise ContinuationNotPendingError(NOT_PENDING_MESSAGE)
                return None
        # A failed setup can give this pause back. Keep the card in other tabs
        # until the decision commits. Older and client-only turns have no such step.
        if not checkpoints_decisions(claimed):
            _publish_decided(str(pg_conv_id), user, claimed)
        return claimed

    def accept_decisions(
        self, state_id: str, resumed_at: str, answers: Dict[str, str], approved: List[str],
        client_results: Optional[Dict[str, Dict[str, str]]] = None,
    ) -> tuple[str, str]:
        """Fence execution to the current claim and retain screened answers and client results.

        Raises:
            ContinuationNotPendingError: Recovery or another tab overtook this worker.
        """
        with db_session() as conn:
            accepted = PendingToolStateRepository(conn).accept_decisions(
                state_id, resumed_at, answers, approved, client_results
            )
            if not accepted:
                raise ContinuationNotPendingError(NOT_PENDING_MESSAGE)

        publish_pause_retired(accepted["user_id"], str(accepted["conversation_id"]), accepted["message_id"], "decided")
        return state_id, resumed_at

    def owns_claim(self, claim: tuple[str, str], message_id: Optional[str] = None) -> bool:
        """Whether the attempt that made ``claim`` still has the paused turn, and so may write to its message."""
        with db_session() as conn:
            return PendingToolStateRepository(conn).holds_claim(*claim, message_id)

    def finish_interrupted(
        self, claim: tuple[str, str], progress: Dict[str, Any], tool_calls: List[Dict[str, Any]],
    ) -> bool:
        """Recover an accepted decision when its stream aborts or fails.

        Keep the live stream's screened text and completed calls alongside
        answers it accepted but never emitted. If the transaction fails, the
        cleanup task can still recover the checkpoint and the journal.
        """
        from docsgpt.background.wake import schedule_pending

        with db_session() as conn:
            state = PendingToolStateRepository(conn).take_accepted(*claim)
            if state is None:
                return False
            config = state["agent_config"]
            config["prior_turn"] = progress
            state["observed_calls"] = tool_calls
            message_id = retire_paused_message(conn, state, "interrupted")
        conversation_id = str(state["conversation_id"])
        publish_pause_retired(str(state["user_id"]), conversation_id, message_id, "interrupted")
        schedule_pending(conversation_id)
        return True

    def delete_state(
        self, conversation_id: str, user: str, message_id: Optional[str] = None,
    ) -> bool:
        """Delete pending state after successful resumption.

        Args:
            conversation_id: The conversation.
            user: The owner.
            message_id: Delete only the pause of this message: a later turn
                may have paused while this one resumed.

        Returns:
            True if a row was deleted.
        """
        with db_session() as conn:
            conv = ConversationsRepository(conn).get_by_legacy_id(conversation_id)
            if conv is not None:
                pg_conv_id = conv["id"]
            elif looks_like_uuid(conversation_id):
                pg_conv_id = conversation_id
            else:
                # Unresolvable legacy ObjectId → nothing to delete.
                return False
            deleted = PendingToolStateRepository(conn).delete_state(pg_conv_id, user, message_id)
        if deleted:
            from docsgpt.background.wake import schedule_pending

            schedule_pending(str(pg_conv_id))
            logger.info(
                f"Deleted continuation state for conversation {conversation_id}"
            )
        return deleted

    def release_claim(self, conversation_id: str, user: str, claim: tuple[str, str]) -> bool:
        """Release a failed resume only if its pause ID and claim timestamp still match.

        Returns:
            True if a claim was released.
        """
        with db_session() as conn:
            conv = ConversationsRepository(conn).get_by_legacy_id(conversation_id)
            if conv is not None:
                pg_conv_id = conv["id"]
            elif looks_like_uuid(conversation_id):
                pg_conv_id = conversation_id
            else:
                return False
            released = PendingToolStateRepository(conn).release_claim(pg_conv_id, user, claim)
        if released:
            logger.info(
                f"Released resume claim for conversation {conversation_id}"
            )
        return released

    def abandon_pending(
        self, conversation_id: str, user: str, *, expires_at: datetime | None = None,
    ) -> Optional[Dict[str, Any]]:
        """Retire the pause a new turn moved past, before that turn reads its history.

        Takes the conversation's pause while it is still ``pending`` and, in
        the same transaction, finalizes its message (see
        :func:`retire_paused_message`), so the new turn's model sees the
        calls that never ran as not run. A decision that claimed the pause
        first keeps it: that approval runs, and nothing is abandoned. Then the
        user's other tabs are told, so the approval stops asking.

        Args:
            conversation_id: The conversation the new turn is in.
            user: The user starting it.
            expires_at: Limit a confirmed skip to the round the user saw.

        Returns:
            The retired state, or None when no pause was waiting.
        """
        if not conversation_id or not user:
            return None
        with db_session() as conn:
            conv = ConversationsRepository(conn).get_by_legacy_id(conversation_id)
            if conv is not None:
                pg_conv_id = str(conv["id"])
            elif looks_like_uuid(conversation_id):
                pg_conv_id = str(conversation_id)
            else:
                return None
            state = PendingToolStateRepository(conn).abandon(pg_conv_id, user, expires_at=expires_at)
            if state is None:
                return None
            reason = RETIRED_EXPIRED if state.get("expired") else RETIRED_MOVED_ON
            retire_paused_message(conn, state, reason)
        message_id = (state.get("agent_config") or {}).get("reserved_message_id")
        logger.info(
            "retired an unanswered pause in conversation %s (%s)", pg_conv_id, reason,
            extra={"message_id": message_id, "reason": reason},
        )
        publish_pause_retired(user, pg_conv_id, message_id, reason)
        return state

    def mark_resuming(self, conversation_id: str, user: str) -> bool:
        """Flip the pending row to ``resuming`` so a crashed resume can be retried."""
        with db_session() as conn:
            conv = ConversationsRepository(conn).get_by_legacy_id(conversation_id)
            if conv is not None:
                pg_conv_id = conv["id"]
            elif looks_like_uuid(conversation_id):
                pg_conv_id = conversation_id
            else:
                return False
            flipped = PendingToolStateRepository(conn).mark_resuming(
                pg_conv_id, user
            )
        if flipped:
            logger.info(
                f"Marked continuation state as resuming for conversation "
                f"{conversation_id}"
            )
        return flipped


def _publish_decided(conversation_id: str, user: str, state: Dict[str, Any]) -> None:
    """Tell the user's tabs the turn's approval was decided, so its toast stops asking.

    Best-effort: a failure is logged. The saved state remains authoritative.
    """
    message_id = (state.get("agent_config") or {}).get("reserved_message_id")
    publish_pause_retired(user, conversation_id, message_id, "decided")

import datetime
import functools
import inspect
import json
import logging
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Dict, Generator, List, Optional, Tuple

from flask import jsonify, make_response, Response
from flask_restx import Namespace

from docsgpt import tracing
from docsgpt.api.answer.segments import AnswerSegments, merge_tool_calls
from docsgpt.background.context import bind_turn as bind_background_turn
from docsgpt.background.fold import fold_turn as fold_background_turn
from docsgpt.api.answer.services.continuation_service import (
    NOT_PENDING_CODE,
    NOT_PENDING_MESSAGE,
    ContinuationNotPendingError,
    ContinuationService,
)
from docsgpt.agents.attachment_budget import AttachmentPlan, plan_listing
from docsgpt.api.answer.services.artifact_delivery import ArtifactDescriber
from docsgpt.api.answer.services.conversation_service import (
    ConversationService,
    TERMINATED_RESPONSE_PLACEHOLDER,
)
from docsgpt.connectors.attribution import client_sources
from docsgpt.core.model_utils import get_default_model_id
from docsgpt.core.settings import settings
from docsgpt.decisions import record as decision_record
from docsgpt.error import bounded_error_text, sanitize_api_error, user_facing_error
from docsgpt.llm.deadlines import interruptible
from docsgpt.llm.credential_scope import CredentialScopeError
from docsgpt.llm.llm_creator import LLMCreator, ModelNotAvailableError
from docsgpt.memory.settings import agent_memory_config, run_scope
from docsgpt.quotas.agent_limits import agent_limit_exceeded
from docsgpt.quotas.http import agent_limit_response, quota_exceeded_response
from docsgpt.quotas.payer import agent_payer_and_team, billed_to, published_access_payer
from docsgpt.quotas.run_limits import RunLimits, limits_stop
from docsgpt.quotas.service import NoPayerError, QuotaExceeded, QuotaService
from docsgpt.workspaces.principal import is_principal_id, team_of_principal
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.conversations import (
    HeartbeatState,
    MessageUpdateOutcome,
)
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.user_logs import UserLogsRepository
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.activity.flags import clear_stop, stop_requested
from docsgpt.events.publisher import publish_user_event
from docsgpt.notifications.paused_turn import notify_paused_turn
from docsgpt.streaming.event_replay import format_sse_event, sse_json
from docsgpt.storage.db.deferred import run_later
from docsgpt.streaming.message_journal import (
    BatchedJournalWriter,
    record_event,
)
from docsgpt.utils import check_required_fields

if TYPE_CHECKING:
    from docsgpt.llm.base import BaseLLM

logger = logging.getLogger(__name__)

# Seconds between liveness stamps on an in-flight message row. 30 s keeps
# three stamps inside the reconciler's 5-minute staleness window and inside
# the replay watchdog's 90 s producer-idle window, so a single missed tick is
# never enough to trip either.
STREAM_HEARTBEAT_INTERVAL = 30
# Ceiling on how long the ticker will keep a row alive. Above the realistic
# worst case for a 25-round tool loop, but finite, so a wedged-but-alive
# stream still gets swept eventually.
STREAM_HEARTBEAT_MAX_SECONDS = 3600

# How often the heartbeat thread checks for a Stop asked from another page
# (Activity › Now). Cheap: one Redis EXISTS per running answer.
STREAM_STOP_POLL_SECONDS = 2

# The ``tool_call`` statuses a turn pauses on: nothing more is answered until the call is.
_PAUSING_CALL_STATUSES = frozenset({"awaiting_approval", "awaiting_answer", "requires_client_execution"})


class ClientDisconnected(GeneratorExit):
    """Raised inside a stream whose client the route saw go away.

    Handled exactly as the generator being closed by a disconnect (the
    partial answer is saved, the row marked aborted), except that the
    stream then ends instead of re-raising: nobody closed it.
    """


class StreamStopped(ClientDisconnected):
    """Raised inside a stream its user stopped from another page (Activity › Now).

    Handled as a client abort, except that the client is still listening:
    the stream sends it the terminal event the journal gets, so an open
    chat tab ends cleanly instead of reconnecting to find it.
    """


class StreamSuperseded(Exception):
    """Raised to unwind a stream whose message row was deleted mid-flight.

    Not an error condition: the user replaced this turn (retry or edited
    question) and `truncate_after` removed the row. Carries the message id
    purely for logging.
    """


answer_ns = Namespace("answer", description="Answer related operations", path="/")


def _publisher_pays(external: bool, decoded_token: Any) -> bool:
    """Whether a turn is outside traffic that its agent's publisher pays for.

    Key, widget and ``/v1`` callers are, and so is a turn with no signed-in
    person behind it (no token, or a token that runs as a team principal). A
    signed-in visitor on a public link is not: they started the chat, so they
    pay for it from their own allowance, as anyone chatting does.

    Args:
        external: The turn came in by the agent's key (``external_api_caller``).
        decoded_token: The turn's identity.

    Returns:
        True when the agent's published-access payer pays.
    """
    sub = decoded_token.get("sub") if isinstance(decoded_token, dict) else None
    return bool(external) or not sub or is_principal_id(sub)


@dataclass
class UsageReads:
    """What a turn's usage check read, so the billing resolved after it reuses it instead of reading it again.

    Attributes:
        agent: The agent row the check read, or None when it found none.
        lookup: How the check looked the agent up, ``("key", key)`` or
            ``("id", agent_id)``; None when it looked nothing up.
        policies: The policy rows read, by payer (``quotas.service.policy_rows``).
    """

    agent: Optional[Dict[str, Any]] = None
    lookup: Optional[Tuple[str, str]] = None
    policies: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)

    def agent_row(self, agent_id: Any, api_key: Optional[str]) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """The agent row a lookup by id (else by key) finds, when the check already read that agent.

        The payer and the run limits look an agent up by its id, else its
        key; the check looked it up by its key, else its id. The row is
        reused only when both lookups name the same agent.

        Args:
            agent_id: The agent's id.
            api_key: The agent's key.

        Returns:
            ``(known, row)``: ``known`` is False when the row must be read;
            otherwise ``row`` is the agent, or None when there is none.
        """
        by_id = str(agent_id).lower() if agent_id and looks_like_uuid(str(agent_id)) else None
        if by_id is None and not api_key:
            # Nothing to look up.
            return True, None
        if self.lookup is None:
            return False, None
        kind, value = self.lookup
        if by_id is not None:
            if kind == "id" and str(value).lower() == by_id:
                return True, self.agent
            if self.agent is not None and str(self.agent.get("id") or "").lower() == by_id:
                return True, self.agent
            return False, None
        if kind == "key" and value == api_key:
            return True, self.agent
        return False, None


@dataclass(frozen=True)
class RunAdmission:
    """The billing a turn's setup resolved, carried on its agent to the stream it starts.

    Attributes:
        basis: What it was resolved from (:func:`_billing_basis`); a stream
            whose own inputs differ resolves its billing itself.
        payer: Who the turn bills.
        run_kind: ``chat`` or ``published``.
        team_id: The workspace its spend belongs to.
        limits: The limits each model call is checked against, or None.
    """

    basis: Tuple[Any, ...]
    payer: Optional[str]
    run_kind: str
    team_id: Optional[str]
    limits: Optional[RunLimits]

    def stream_limits(self) -> Optional[RunLimits]:
        """The stream's limits: the same budgets, with no stop the setup recorded (the stream checks again)."""
        return self.limits.fresh() if self.limits is not None else None


def _memory_review(agent: Any, *, failed: bool) -> Dict[str, Any]:
    """The ``finalize_message`` argument that queues a finished turn's memory review, or none.

    Args:
        agent: The agent that ran the turn.
        failed: The turn reported an error, so it is not reviewed even if part of its answer is kept.

    Returns:
        ``{"memory_scope": ...}`` when the agent reviews finished turns and this run may, else ``{}``.
    """
    if failed or not agent_memory_config(agent).update_after_conversation:
        return {}
    executor = getattr(agent, "tool_executor", None)
    scope = run_scope(
        user_id=getattr(executor, "user", None),
        agent_id=getattr(executor, "agent_id", None),
        external_caller=getattr(executor, "external_caller", False) is True,
        public_link_caller=getattr(executor, "public_link_caller", False) is True,
        headless=getattr(executor, "headless", False) is True,
    )
    return {"memory_scope": scope} if scope is not None else {}


def _billing_basis(
    *,
    outside: bool,
    decoded_token: Any,
    team_id: Any,
    agent_id: Any,
    user_api_key: Optional[str],
) -> Tuple[Any, ...]:
    """What :func:`_run_billing` and :func:`_stream_limits` resolve a turn's billing from, as one comparable value.

    Args:
        outside: Traffic its agent's publisher pays for.
        decoded_token: The turn's identity.
        team_id: The chat's workspace team.
        agent_id: The agent the turn runs.
        user_api_key: The agent key the turn runs with, if any.

    Returns:
        The basis.
    """
    sub = decoded_token.get("sub") if isinstance(decoded_token, dict) else None
    return bool(outside), sub, team_id or None, str(agent_id) if agent_id else None, user_api_key or None


def _stream_billing_inputs(arguments: Dict[str, Any]) -> Dict[str, Any]:
    """What a stream's billing is resolved from, read from ``complete_stream``'s bound arguments.

    Args:
        arguments: ``complete_stream``'s bound arguments.

    Returns:
        The keyword arguments of :func:`_run_billing`.
    """
    executor = getattr(arguments.get("agent"), "tool_executor", None)
    # A new chat names its workspace; a resumed one carries it on its executor.
    team_id = arguments.get("workspace_team_id") or getattr(executor, "workspace_team_id", None)
    return {
        "outside": _publisher_pays(getattr(executor, "external_caller", False) is True, arguments.get("decoded_token")),
        "decoded_token": arguments.get("decoded_token"),
        "team_id": team_id,
        "agent_id": arguments.get("agent_id"),
        "user_api_key": arguments.get("user_api_key"),
    }


def _run_billing(
    *,
    outside: bool,
    decoded_token: Any,
    team_id: Any,
    agent_id: Any,
    user_api_key: Optional[str],
    reads: Optional[UsageReads] = None,
) -> Tuple[Optional[str], str, Optional[str]]:
    """Who a turn bills, its run kind and its workspace, from what the turn is.

    A person chatting pays for their own chat, in the conversation's
    workspace; a signed-in visitor on a public link too, in their own
    Personal workspace. Key, widget and ``/v1`` callers run as the agent's
    owner (a team agent's owner is its principal), but the agent's
    published-access payer pays for that traffic, which is the agent's team's.

    Args:
        outside: Traffic its agent's publisher pays for (:func:`_publisher_pays`).
        decoded_token: The turn's identity; its ``sub`` pays for a chat.
        team_id: The chat's workspace team.
        agent_id: The agent the turn runs.
        user_api_key: The agent key the turn runs with, if any.
        reads: What the turn's usage check read; its agent row is reused.

    Returns:
        ``(payer, run_kind, team_id)``.
    """
    sub = decoded_token.get("sub") if isinstance(decoded_token, dict) else None
    if not outside and not is_principal_id(sub):
        return sub, "chat", team_id if isinstance(team_id, str) and team_id else None
    try:
        known, row = reads.agent_row(agent_id, user_api_key) if reads is not None else (False, None)
        if not known:
            payer, agent_team = agent_payer_and_team(agent_id, user_api_key)
        elif row is not None:
            payer, agent_team = published_access_payer(row), team_of_principal(row.get("user_id"))
        else:
            payer, agent_team = None, None
    except Exception:
        logger.exception("Could not read the agent's published-access payer")
        payer, agent_team = None, None
    return payer or sub, "published", agent_team or team_of_principal(sub)


class UsageRefused(Exception):
    """A turn refused by its limits once its caller and agent were known, before setup made any model call.

    Attributes:
        response: The refusal to send back.
    """

    def __init__(self, response: Response) -> None:
        super().__init__("usage refused")
        self.response = response


def _no_payer_response() -> Response:
    """The refusal for outside traffic on an agent nobody pays for (a team agent with no published-access payer)."""
    return make_response(jsonify(NoPayerError().to_payload()), 403)


def _outside_paused_response(exceeded: QuotaExceeded) -> Response:
    """The 429 an outside caller gets when the agent's payer is out of allowance: only that the agent is paused.

    No usage, limit or bucket, and the quota provider is not asked to
    decorate it: those are the payer's, and an outside caller never learns
    whose account it is or why.

    Args:
        exceeded: The payer's used-up budget; only its reset is used.

    Returns:
        The response, ``Retry-After`` set to the reset.
    """
    from docsgpt.api.owner_pause import PAUSED_CODE, PAUSED_MESSAGE

    body = {"success": False, "error_code": PAUSED_CODE, "code": PAUSED_CODE, "message": PAUSED_MESSAGE}
    response = make_response(jsonify(body), 429)
    response.headers["Retry-After"] = str(exceeded.retry_after_seconds)
    # The reset can be weeks away; the OpenAI SDKs would otherwise retry with backoff.
    response.headers["x-should-retry"] = "false"
    return response


def _stream_limits(
    arguments: Dict[str, Any], payer: Optional[str], run_kind: str, reads: Optional[UsageReads] = None
) -> Optional[RunLimits]:
    """The limits each model call of a stream is checked against: its payer's allowance and its agent's limit.

    Args:
        arguments: ``complete_stream``'s bound arguments.
        payer: The stream's payer (:func:`_run_billing`).
        run_kind: ``chat`` or ``published`` (outside traffic, told only that the agent is paused).
        reads: What the turn's usage check read; its agent row and policy rows are reused.

    Returns:
        The limits, or None with no payer.

    Raises:
        NoPayerError: The payer is a team principal.
    """
    agent_id = arguments.get("agent_id")
    agent_id = str(agent_id) if agent_id and looks_like_uuid(str(agent_id)) else None
    api_key = arguments.get("user_api_key") or None
    known, row = reads.agent_row(agent_id, api_key) if reads is not None else (False, None)
    return RunLimits.start(
        payer,
        # As ``check_usage``: traffic through an agent, by key or id, counts in the agent bucket.
        bucket="agent" if api_key or agent_id else "direct",
        # An empty row: the check looked for the agent and found none, so there is nothing to read.
        agent=(row or {}) if known else None,
        agent_id=agent_id,
        api_key=api_key,
        outside=run_kind == "published",
        policy_memo=reads.policies if reads is not None else None,
    )


def _traced_stream(
    method: Callable[..., Generator[str, None, None]],
) -> Callable[..., Generator[str, None, None]]:
    """Record ``complete_stream`` as the request's execution trace.

    The stream runs in the SSE pump thread, not the request thread, so the
    trace the route started is activated here for the whole stream and written
    exactly once when the stream ends -- normally, paused, failed or
    abandoned. The request id is resolved here too so the trace and the
    stream agree on it. The turn's decision record is activated with it: the
    one the processor handed the agent (holding any decisions made during
    setup, and a resumed turn's earlier rounds), or a new one. Every stream
    runs billed to its payer for its whole length, with its run kind and
    workspace (:func:`_run_billing`): the person chatting, or for outside
    traffic on an agent its published-access payer. Each model call of the
    stream is checked against that payer's allowance and the agent's limit
    (:func:`_stream_limits`); a stream whose payer would be a team principal
    never starts and answers ``no_payer``.
    """
    signature = inspect.signature(method)

    @functools.wraps(method)
    def wrapper(*args: Any, **kwargs: Any) -> Generator[str, None, None]:
        bound = signature.bind(*args, **kwargs)
        arguments = bound.arguments
        continuation = arguments.get("_continuation")
        request_id = (
            continuation.get("request_id") if continuation else None
        ) or arguments.get("request_id") or str(uuid.uuid4())
        arguments["request_id"] = request_id
        trace = arguments.get("trace")
        if not isinstance(trace, tracing.Trace):
            agent = arguments.get("agent")
            trace = tracing.start_trace(
                source=str(getattr(agent, "endpoint", None) or "stream"),
                capture_otel_context=False,
            )
        arguments["trace"] = trace
        if trace is not None:
            decoded_token = arguments.get("decoded_token")
            trace.bind(
                request_id=request_id,
                user_id=decoded_token.get("sub") if isinstance(decoded_token, dict) else None,
                agent_id=arguments.get("agent_id"),
            )
        decisions = getattr(arguments.get("agent"), "decision_record", None)
        if not isinstance(decisions, decision_record.DecisionRecord):
            decisions = decision_record.DecisionRecord()
        inputs = _stream_billing_inputs(arguments)
        admission = getattr(arguments.get("agent"), "run_admission", None)
        if isinstance(admission, RunAdmission) and admission.basis == _billing_basis(**inputs):
            # The setup gate resolved this turn's billing already: the same caller, agent and workspace.
            payer, run_kind, team_id = admission.payer, admission.run_kind, admission.team_id
            limits = admission.stream_limits()
        else:
            payer, run_kind, team_id = _run_billing(**inputs)
            try:
                limits = _stream_limits(arguments, payer, run_kind)
            except NoPayerError as refusal:
                # Fails closed before anything is spent; ``check_usage`` normally refused this already.
                tracing.discard(trace)
                yield f"data: {sse_json({'type': 'error', 'error': refusal.message, 'code': refusal.code})}\n\n"
                return
        billing = billed_to(payer, request_id, kind=run_kind, team_id=team_id, limits=limits)
        with tracing.activate(trace), decision_record.activate(decisions), billing:
            try:
                yield from method(*bound.args, **bound.kwargs)
            finally:
                # Written on a writer thread so the stream's connection closes
                # without waiting on the OTel replay and the INSERT.
                tracing.flush(trace, background=True)

    return wrapper




def _client_gone(agent: Any) -> bool:
    """Whether the route flagged the agent's client as disconnected."""
    event = getattr(agent, "client_disconnected", None)
    return isinstance(event, threading.Event) and event.is_set()

def _turn_tool_calls(agent: Any, reported: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The turn's tool calls, with those the agent made but had not reported yet.

    An agent reports its calls once, when its turn ends. A stream cut short by
    a Stop or a dropped connection never reads that line, so without this the
    message lost its calls, among them a handed-off call's job card and the
    file the job made.

    Args:
        agent: The turn's agent.
        reported: The calls the stream has read so far.

    Returns:
        ``reported`` merged with the agent's calls.
    """
    try:
        made = agent._get_truncated_tool_calls()
    except Exception:
        logger.debug("reading the agent's tool calls failed", exc_info=True)
        return reported
    if not isinstance(made, list) or not made:
        return reported
    return merge_tool_calls(reported, made)


def _stop_background_jobs(context: Any) -> None:
    """Cancel the jobs a stopped turn handed off, so none of them resumes the chat. Never raises."""
    if context is None or not getattr(context, "origin_message_id", None):
        return
    from docsgpt.background.service import stop_turn_jobs

    try:
        stop_turn_jobs(context.conversation_id, context.origin_message_id, context.user_id)
    except Exception:
        logger.exception("stopping the background jobs of message %s failed", context.origin_message_id)


def _show_finished_jobs(context: Any, tool_calls: List[Dict[str, Any]]) -> None:
    """Put the outcome of jobs that ended mid-stream on the saved entries. Never raises.

    Only a turn whose saved calls carry a job looks anything up.
    """
    if context is None or not getattr(context, "origin_message_id", None):
        return
    if not any(isinstance(call, dict) and call.get("job_id") for call in tool_calls or []):
        return
    from docsgpt.background.service import show_finished_jobs

    try:
        show_finished_jobs(context.conversation_id, context.origin_message_id, context.user_id)
    except Exception:
        logger.exception("showing the finished jobs of message %s failed", context.origin_message_id)


def _record_answered_by(agent: Any, query_metadata: Dict[str, Any]) -> None:
    """Keep the models that answered on the message, once a fallback answered.

    ``BaseLLM.answered_by`` lists every switch of answering model in the
    turn. A turn the configured model answered alone adds nothing (the
    message's ``model_id`` already says it); one a fallback answered any part
    of stores the list as ``metadata.answered_by``.

    Args:
        agent: The agent running the turn.
        query_metadata: The message metadata being collected; updated in place.
    """
    entries = getattr(getattr(agent, "llm", None), "answered_by", None)
    if not isinstance(entries, list):
        return
    entries = [dict(e) for e in entries if isinstance(e, dict)]
    if any(e.get("fallback") for e in entries):
        query_metadata["answered_by"] = entries


def _seal_exposed_text(agent: Any, decoded_token: Optional[Dict], *texts: str) -> tuple:
    """The answer's texts with any link secret the owner chose to show the assistant put back to its reference.

    Args:
        agent: The turn's agent (its executor caches the lookup).
        decoded_token: The caller's token (the owner).
        *texts: The texts to store.

    Returns:
        The texts, in order.
    """
    try:
        exposed = _exposed_for_turn(agent, decoded_token)
    except Exception:
        logger.exception("looking up exposed secrets for the stored answer failed")
        return texts
    if not exposed:
        return texts
    from docsgpt.monitors.secret_refs import redact

    return tuple(redact(text, exposed) if isinstance(text, str) else text for text in texts)


def _exposed_for_turn(agent: Any, decoded_token: Optional[Dict]) -> Dict[str, str]:
    """``{secret: reference}`` for the secrets the owner chose to show the assistant (via the turn's executor)."""
    executor = getattr(agent, "tool_executor", None)
    exposed_secrets = getattr(executor, "exposed_secrets", None)
    if callable(exposed_secrets):
        exposed = exposed_secrets()
    else:
        from docsgpt.monitors.secret_refs import exposed_values

        exposed = exposed_values((decoded_token or {}).get("sub") or "")
    return exposed if isinstance(exposed, dict) else {}


def _seal_exposed_journal(agent: Any, decoded_token: Optional[Dict], message_id: Optional[str]) -> None:
    """Rewrite a message's stream journal so it keeps references, not secrets the owner showed the assistant.

    Runs as the stream ends (any exit). A failure is logged, never raised.
    """
    if not message_id:
        return
    try:
        exposed = _exposed_for_turn(agent, decoded_token)
        if not exposed:
            return
        from docsgpt.storage.db.repositories.message_events import MessageEventsRepository

        with db_session() as conn:
            MessageEventsRepository(conn).redact_values(str(message_id), exposed)
    except Exception:
        logger.exception("sealing exposed secrets in the stream journal failed")


def _attachment_listing(agent: Any) -> List[Dict[str, Any]]:
    """The conversation's files as the turn's plan named them (``F`` ref, attachment id, status).

    A resumed turn has no plan of its own: it reports the paused turn's.

    Args:
        agent: The turn's agent; its ``attachment_plan`` is read.

    Returns:
        One entry per file, or an empty list when the turn planned none.
    """
    plan = getattr(agent, "attachment_plan", None)
    if not isinstance(plan, AttachmentPlan) or not plan.files:
        paused = getattr(agent, "paused_attachment_listing", None)
        return [dict(entry) for entry in paused if isinstance(entry, dict)] if isinstance(paused, list) else []
    try:
        return plan_listing(plan)
    except Exception:
        logger.exception("Could not list the turn's attachments")
        return []


def _paused_turn_state(agent: Any) -> Dict[str, Any]:
    """The agent's per-turn state a pause saves for its resume (see ``BaseAgent.paused_turn_state``).

    Args:
        agent: The paused turn's agent.

    Returns:
        The non-empty entries, or an empty dict for an agent without any.
    """
    export = getattr(agent, "paused_turn_state", None)
    try:
        state = export() if callable(export) else None
    except Exception:
        logger.exception("Could not read the paused turn's state")
        return {}
    if not isinstance(state, dict):
        return {}
    return {key: value for key, value in state.items() if value}


def _native_image_names(agent: Any) -> List[str]:
    """Files the turn sent to the model as images, for a provider's image refusal."""
    plan = getattr(agent, "attachment_plan", None)
    names: List[str] = []
    try:
        for planned in getattr(plan, "files", None) or []:
            if getattr(planned, "native", False) is True and str(getattr(planned, "mime_type", "")).startswith(
                "image/"
            ):
                names.append(str(planned.filename))
    except Exception:
        return []
    return names


def _title_llm(
    visibility: str,
    model_id: Optional[str],
    model_user_id: Optional[str],
    user_api_key: Optional[str],
    decoded_token: Dict[str, Any],
    agent_id: Optional[str],
) -> Optional["BaseLLM"]:
    """Build the optional title client without jeopardizing an answer or pause.

    A hidden chat keeps the question prefix. A listed chat uses the same
    fallback when its title model was disabled or removed, including while
    the answer was streaming. Never send the conversation to a substitute.
    """
    title_model_id = settings.TITLE_MODEL_ID or model_id
    if visibility != "listed" or not title_model_id:
        return None
    try:
        llm = LLMCreator.create_llm(
            None,
            api_key=None,
            user_api_key=user_api_key,
            decoded_token=decoded_token,
            model_id=title_model_id,
            agent_id=agent_id,
            model_user_id=model_user_id,
            stateless=True,
        )
    except (ModelNotAvailableError, CredentialScopeError):
        logger.warning("Skipping conversation title because its model is unavailable")
        return None
    llm._token_usage_source = "title"
    return llm


class BaseAnswerResource:
    """Shared base class for answer endpoints"""

    def __init__(self):
        self.default_model_id = get_default_model_id()
        self.conversation_service = ConversationService()

    def validate_request(
        self, data: Dict[str, Any], require_conversation_id: bool = False
    ) -> Optional[Response]:
        """Common request validation.

        Continuation requests (``tool_actions`` present) require
        ``conversation_id`` but not ``question``.
        """
        if data.get("tool_actions"):
            # Continuation mode — question is not required
            if missing := check_required_fields(data, ["conversation_id"]):
                return missing
            return None
        required_fields = ["question"]
        if require_conversation_id or "skip_pause_expires_at" in data:
            required_fields.append("conversation_id")
        if missing_fields := check_required_fields(data, required_fields):
            return missing_fields
        return None

    def _persist_turn_log(
        self,
        *,
        decoded_token: Dict[str, Any],
        user_api_key: Optional[str],
        agent_id: Optional[str],
        question: str,
        response: str,
        sources: List[Dict[str, Any]],
        tool_calls: Any,
        attachment_ids: Optional[List[str]],
        request_id: Optional[str],
        message_id: Optional[str],
        conversation_id: Optional[str] = None,
        passthrough: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Write the turn's ``user_logs`` row: its Logs entry, linked to its trace.

        Written for every finished turn, failed ones included (``level`` is
        ``error`` then), so a failed chat shows up as a chat entry. A failure
        to write is logged, never raised.

        Args:
            decoded_token: The caller's token.
            user_api_key: The agent API key the request used, if any.
            agent_id: The agent that answered.
            question: The question as stored (after input redaction).
            response: The answer, or what streamed before a failure.
            sources: Retrieved sources.
            tool_calls: The turn's tool calls, before log truncation.
            attachment_ids: Attached file ids.
            request_id: The turn's request id (links its trace).
            message_id: The reserved message id.
            conversation_id: The conversation the turn belongs to.
            passthrough: The request's stored passthrough values.
            error: What failed the turn, if it failed.
            extra: More fields for the row (structured-output details).
        """
        log_data: Dict[str, Any] = {
            "action": "stream_answer",
            "level": "error" if error else "info",
            "user": decoded_token.get("sub"),
            "api_key": user_api_key,
            "agent_id": agent_id,
            "question": question,
            "response": response,
            "sources": sources,
            "tool_calls": self._prepare_tool_calls_for_logging(tool_calls),
            "attachments": attachment_ids,
            "timestamp": datetime.datetime.now(datetime.timezone.utc),
            # Links the Logs row to this turn's execution trace.
            "request_id": request_id,
            "message_id": message_id,
            "conversation_id": str(conversation_id) if conversation_id else None,
        }
        if passthrough:
            log_data["passthrough"] = passthrough
        if error:
            log_data["error"] = error
        if extra:
            log_data.update(extra)
        # Clean up text fields to be no longer than 10000 characters.
        for key, value in log_data.items():
            if isinstance(value, str) and len(value) > 10000:
                log_data[key] = value[:10000]

        def write() -> None:
            try:
                with db_session() as conn:
                    UserLogsRepository(conn).insert(
                        user_id=log_data.get("user"),
                        endpoint="stream_answer",
                        data=log_data,
                    )
            except Exception as log_err:
                logger.error(
                    f"Failed to persist stream_answer user log: {log_err}",
                    exc_info=True,
                )

        if error or (extra or {}).get("stopped"):
            # Logs hides a failed turn's system error row in favour of this one,
            # and a stopped turn has no other entry: don't lose it with the process.
            write()
        else:
            # The row is built above; the client's ``end`` event does not wait for the insert.
            run_later(write)

    @staticmethod
    def _prepare_tool_calls_for_logging(
        tool_calls: Optional[List[Dict[str, Any]]], max_chars: int = 10000
    ) -> List[Dict[str, Any]]:
        if not tool_calls:
            return []

        prepared = []
        for tool_call in tool_calls:
            if not isinstance(tool_call, dict):
                prepared.append({"result": str(tool_call)[:max_chars]})
                continue

            item = dict(tool_call)
            for key in ("result", "result_full"):
                value = item.get(key)
                if isinstance(value, str) and len(value) > max_chars:
                    item[key] = value[:max_chars]
            ui = item.get("ui")
            if isinstance(ui, dict) and "result" in ui:
                # An MCP App view's result is the view's alone, never logged.
                item["ui"] = {key: value for key, value in ui.items() if key != "result"}
            prepared.append(item)
        return prepared

    def check_usage(
        self,
        agent_config: Dict,
        decoded_token: Optional[Dict] = None,
        agent_id: Optional[str] = None,
        *,
        reads: Optional[UsageReads] = None,
    ) -> Optional[Response]:
        """Refuse the request when a usage limit is exhausted.

        Traffic through an agent meets the agent's own 24h token and request
        limit first, then the payer's allowance; the first one used up is the
        one the refusal names. The payer is the person chatting (the token's
        ``sub``), a signed-in visitor on a public link included. Outside
        traffic (an API key or widget caller, no token, or a token that runs
        as a team principal) bills whoever pays for the agent's published
        access; with nobody, it is
        refused with ``no_payer`` before anything is spent. When that payer is
        out of allowance the caller is told only that the agent is paused
        (429 ``agent_paused``, no numbers, no provider decoration); the
        agent's own limit keeps its message, which is about the agent.

        Args:
            agent_config: The config dict of agent instance
            decoded_token: The request's resolved identity; its ``sub`` is the
                billable user.
            agent_id: The agent the request runs through. A draft agent has no
                key, but its usage rows carry the agent id, so it is agent traffic.
            reads: Filled with the agent row and policy rows the check read,
                for the turn's billing to reuse.

        Returns:
            None or Response if either of limits exceeded.

        """
        api_key = agent_config.get("user_api_key")
        agent = None
        if api_key or (agent_id and looks_like_uuid(str(agent_id))):
            with db_readonly() as conn:
                repo = AgentsRepository(conn)
                agent = repo.find_by_key(api_key) if api_key else repo.get_by_id(str(agent_id))
                hit = agent_limit_exceeded(conn, agent) if agent else None
            if reads is not None:
                reads.agent, reads.lookup = agent, ("key", api_key) if api_key else ("id", str(agent_id))
            if hit is not None:
                return agent_limit_response(hit)
        sub = (decoded_token or {}).get("sub")
        user_id = sub
        outside = _publisher_pays(bool(agent_config.get("external_api_caller")), decoded_token)
        if outside:
            user_id = published_access_payer(agent or agent_config)
            # An unknown key falls through to its 401 below; a known agent, or a
            # run as a team, with nobody to bill never starts.
            if user_id is None and (
                agent is not None or is_principal_id(sub) or is_principal_id(agent_config.get("user_id"))
            ):
                return _no_payer_response()
        try:
            exceeded = QuotaService.check(
                user_id,
                "agent" if api_key or agent_id else "direct",
                policy_memo=reads.policies if reads is not None else None,
            )
        except NoPayerError:
            return _no_payer_response()
        if exceeded is not None:
            if outside:
                # The publisher's allowance: the caller learns only that the agent is paused.
                return _outside_paused_response(exceeded)
            return quota_exceeded_response(exceeded)
        if api_key and not agent:
            return make_response(
                jsonify({"success": False, "message": "Invalid API key."}), 401
            )
        return None

    def setup_gate(self, processor: Any) -> Any:
        """Check a turn's limits once its caller and agent are known, and bill the rest of its setup.

        ``StreamProcessor.build_agent`` calls this before anything in setup
        reaches a model (history compression, the query rephrase, the source
        prescreen), so a refused turn spends nothing. What passes runs its
        setup billed like the stream it starts: the same payer, run kind,
        workspace and per-call limits. The check, the billing and the limits
        share one read of the agent and of the payer's policies, and what they
        resolve is kept on the processor (``run_admission``) for the agent to
        carry to its stream.

        Args:
            processor: The ``StreamProcessor`` whose agent was just resolved.

        Returns:
            The billing context the rest of the setup runs in.

        Raises:
            UsageRefused: A limit is used up, or nobody can pay.
        """
        agent_config = processor.agent_config
        reads = UsageReads()
        if error := self.check_usage(
            agent_config, processor.decoded_token, agent_id=processor.agent_id, reads=reads
        ):
            raise UsageRefused(error)
        run = {"agent_id": processor.agent_id, "user_api_key": agent_config.get("user_api_key")}
        inputs = {
            "outside": _publisher_pays(bool(agent_config.get("external_api_caller")), processor.decoded_token),
            "decoded_token": processor.decoded_token,
            "team_id": getattr(processor, "workspace_team_id", None),
            **run,
        }
        payer, run_kind, team_id = _run_billing(**inputs, reads=reads)
        try:
            limits = _stream_limits(run, payer, run_kind, reads=reads)
        except NoPayerError:
            raise UsageRefused(_no_payer_response())
        processor.run_admission = RunAdmission(_billing_basis(**inputs), payer, run_kind, team_id, limits)
        return billed_to(payer, processor.request_id, kind=run_kind, team_id=team_id, limits=limits)

    def check_usage_on_resume(self, processor: Any, conversation_id: Any) -> Optional[Response]:
        """Run ``check_usage`` for a tool continuation, releasing its claim on refusal.

        ``resume_from_tool_actions`` has already claimed the paused turn by the
        time the limits can be checked (the agent config comes from the claimed
        state). A refusal returns before ``complete_stream`` and its cleanup, so
        the claim is released here; otherwise retries get a 409 until the stale
        claim is reverted.

        Args:
            processor: The ``StreamProcessor`` that resumed the turn.
            conversation_id: The conversation whose pending state was claimed.

        Returns:
            None, or the refusal Response.
        """
        try:
            error = self.check_usage(
                processor.agent_config, processor.decoded_token, agent_id=processor.agent_id
            )
        except Exception:
            processor.release_resume_claim(conversation_id)
            raise
        if error is not None:
            processor.release_resume_claim(conversation_id)
        return error

    @_traced_stream
    def complete_stream(
        self,
        question: str,
        agent: Any,
        conversation_id: Optional[str],
        user_api_key: Optional[str],
        decoded_token: Dict[str, Any],
        index: Optional[int] = None,
        should_persist: bool = True,
        visibility: str = "hidden",
        attachment_ids: Optional[List[str]] = None,
        agent_id: Optional[str] = None,
        is_shared_usage: bool = False,
        model_id: Optional[str] = None,
        model_user_id: Optional[str] = None,
        _continuation: Optional[Dict] = None,
        finalize_tool_pause_as_complete: bool = False,
        request_id: Optional[str] = None,
        trace: Optional["tracing.Trace"] = None,
        passthrough: Optional[Dict[str, Any]] = None,
        workspace_team_id: Optional[str] = None,
    ) -> Generator[str, None, None]:
        """
        Generator function that streams the complete conversation response.

        Args:
            question: The user's question
            agent: The agent instance
            retriever: The retriever instance
            conversation_id: Existing conversation ID
            user_api_key: User's API key if any
            decoded_token: Decoded JWT token
            index: Index of message to update
            should_persist: Whether to persist the conversation
            visibility: ``listed`` (sidebar) or ``hidden`` for a new
                conversation; defaults to ``hidden`` so only callers that
                explicitly opt in (the first-party UI) list rows
            attachment_ids: List of attachment IDs
            agent_id: ID of agent used
            is_shared_usage: Flag for shared agent usage
            model_id: Model ID used for the request
            retrieved_docs: Pre-fetched documents for sources (optional)
            request_id: The request's id, minted by the route before the
                agent was built so pre-fetch retrieval shares it. A
                continuation's saved id takes precedence; absent both, a new
                one is minted.
            trace: The execution trace the route started (it already holds
                the pre-fetch retrieval); :func:`_traced_stream` activates it
                and writes it when the stream ends. A new one is started when
                omitted.
            passthrough: The request's passthrough values bounded for
                storage; kept on the conversation and the Logs row.
            workspace_team_id: The team workspace a new conversation lives
                in (``StreamProcessor.workspace_team_id``). None leaves it to
                the agent's workspace, else Personal.
            finalize_tool_pause_as_complete: Stateless-tool-round mode for
                the OpenAI-compatible ``/v1/chat/completions`` endpoint.
                OpenAI clients resume a tool call by re-POSTing the full
                message history (no slot for our ``reserved_message_id``),
                so the server cannot rely on a *native* resume to finalize
                a paused assistant turn. When ``True`` and the agent pauses
                for a client-executed tool, the reserved row is finalized
                as ``status="complete"`` (recording the emitted
                ``tool_calls``) and the stream ends, instead of
                early-returning a non-terminal row. This guarantees a ``/v1``
                tool round never strands a ``pending``/``streaming`` row for
                the reconciler to fail. The ``pending_tool_state`` is still
                saved (naming no row to finalize), so a client that sends
                back the conversation id resumes from it. Defaults to ``False``, which preserves
                the native ``/stream`` + ``/api/answer`` pause/resume UX
                byte-for-byte (still writes ``pending_tool_state``, leaves
                the row non-terminal, and resumes natively).

        Yields:
            Server-sent event strings
        """
        response_full, thought, source_log_docs, tool_calls = "", "", [], []
        sources_received = False
        # A resumed turn's calls from the rounds before its approval pauses: the
        # message keeps them with the calls this stream makes.
        prior_tool_calls: List[Dict] = list((_continuation or {}).get("prior_tool_calls") or [])
        if prior_tool_calls:
            tool_calls = list(prior_tool_calls)
        # The text, reasoning and order the turn streamed before its pause: the resumed answer adds to them,
        # so the row it finalizes reads as the whole turn after a reload or on a shared page. Only when it
        # finalizes the paused row; a resume that appends a new one (``/v1`` stateless rounds) starts clean.
        prior_turn = (_continuation or {}).get("prior_turn") if _continuation else None
        if isinstance(prior_turn, dict) and _continuation.get("reserved_message_id"):
            response_full = prior_turn.get("response") if isinstance(prior_turn.get("response"), str) else ""
            thought = prior_turn.get("thought") if isinstance(prior_turn.get("thought"), str) else ""
        else:
            prior_turn = None
        # Set when a workflow agent run emits its ``workflow_run`` event; persisted
        # onto the message metadata so the chat can render the run's produced
        # artifacts on reload.
        workflow_run_id: Optional[str] = None
        is_structured = False
        schema_info = None
        # The structured text held back to be sent whole at the end, while it is all the answer has.
        structured_chunks = []
        # Whether the client already has text of this answer (before a pause included). A client appends
        # what it is sent, so structured text beside other text goes out in order, as text.
        text_sent = bool(response_full)
        # Set once this stream gave up its claim on a resumed pause itself: that it finished the turn, or paused
        # it again, is saved. Until then the claim can be lost to another request.
        claim_settled = False
        # The claim, from a check that found it held until the stream goes on: what is written meanwhile is
        # written only while it still is, however long the stream stalls after the check.
        checked_claim: Optional[tuple[str, str]] = None
        query_metadata: Dict[str, Any] = {}
        # The order text, thought and tool calls arrived in, saved under
        # ``query_metadata["segments"]`` so a reload renders the turn as it streamed.
        segments = AnswerSegments(query_metadata)
        if prior_turn:
            segments.restore(prior_turn.get("segments"))
        # The decision model's entries for the turn, under ``query_metadata["decisions"]``.
        decision_record.attach(query_metadata)
        paused = False
        # Set when the agent *yields* a terminal ``error`` event instead of
        # raising. Workflow node failures take that route (the engine catches
        # the node exception and reports it as an event), so the generator
        # returns normally and the ``except`` handler below never runs. Without
        # this flag the turn was finalized ``complete`` with an empty response:
        # the live client showed an error bubble, but on reload history mapped
        # the row to a blank answer with no error text and no retry.
        stream_error: Optional[str] = None
        # A ``tool_calls_pending`` event is held back and only flushed after
        # continuation state is committed (or the stateless finalize path is
        # reached): the v1 translator turns it into ``finish_reason:"tool_calls"``,
        # and a client that resumes on that signal would otherwise race
        # ``save_state``, miss the pending state, and fall back to the
        # transcript-rebuild round. That fallback still persists the final
        # answer when a conversation is mapped, but only as an appended
        # empty-prompt turn — it cannot finalize the reserved WAL row, which
        # would be stranded non-terminal for the reconciler.
        pending_pause_event: Optional[dict] = None

        # One id shared across the WAL row, primary LLM (token_usage
        # attribution), the SSE event, resumed continuations and the trace.
        request_id = (
            _continuation.get("request_id") if _continuation else None
        ) or request_id or str(uuid.uuid4())

        # Reserve the placeholder row before the LLM call so a crash
        # mid-stream still leaves the question queryable. Continuations
        # reuse the original placeholder.
        reserved_message_id: Optional[str] = None
        # The reserved row's ``timestamp``, which the conversation API returns for the turn.
        reserved_timestamp: Optional[str] = None
        # Intentional: a continuation round reserves no new WAL row, so on the
        # stateless ``/v1`` path the intermediate tool rounds aren't persisted
        # (only the first turn + the final answer turn are). Accepted as-is.
        # Input controls have to run before the question is stored, not only
        # inside ``gen``: this frame is what writes ``conversation_messages``
        # and ``user_logs``, so a redaction that reached the model prompt alone
        # would still leave the raw text — the PII the control exists to keep
        # out of storage — in both. ``gen`` re-runs the stage against the
        # original question and hits the agent's stage cache, so the scan is
        # paid for once.
        raw_question = question
        guard_input = getattr(agent, "apply_input_guardrails", None)
        if callable(guard_input) and not _continuation:
            try:
                question, _ = guard_input(question)
            except Exception:
                logger.exception(
                    "Input guardrail scan failed; persisting the question unredacted"
                )

        # A conversation this turn creates has no background results to fold in.
        continues_conversation = bool(conversation_id)
        # The workspace a new conversation is created in; without it the agent's applies.
        team_kwargs: Dict[str, Any] = {"team_id": workspace_team_id} if workspace_team_id else {}
        wal_eligible = should_persist and not _continuation
        if wal_eligible:
            try:
                reservation = self.conversation_service.save_user_question(
                    **team_kwargs,
                    conversation_id=conversation_id,
                    question=question,
                    decoded_token=decoded_token,
                    attachment_ids=attachment_ids,
                    api_key=user_api_key,
                    agent_id=agent_id,
                    is_shared_usage=is_shared_usage,
                    visibility=visibility,
                    model_id=model_id or self.default_model_id,
                    request_id=request_id,
                    index=index,
                    passthrough=passthrough,
                )
                conversation_id = reservation["conversation_id"]
                reserved_message_id = reservation["message_id"]
                reserved_timestamp = reservation.get("timestamp")
            except Exception as e:
                logger.error(
                    f"Failed to reserve message row before stream: {e}",
                    exc_info=True,
                )
        elif _continuation and _continuation.get("reserved_message_id"):
            reserved_message_id = _continuation["reserved_message_id"]
            # A Stop that reached the paused turn after its stream ended is
            # still stored; the resume is the user carrying on, not stopping.
            clear_stop(reserved_message_id)

        if reserved_message_id:
            try:
                agent.started_by = reserved_message_id
            except Exception:
                logger.debug("Could not stamp started_by on the agent")

        # Bind the row now so an audit flush that happens before the ``finally``
        # below — an input block returns from ``gen`` immediately and flushes
        # there — still writes rows linked to their message instead of orphans.
        bind_message_id = getattr(agent, "bind_guardrail_message_id", None)
        if callable(bind_message_id):
            try:
                bind_message_id(reserved_message_id)
            except Exception:
                logger.exception("Could not bind guardrail audit to the message row")

        primary_llm = getattr(agent, "llm", None)
        if primary_llm is not None:
            primary_llm._request_id = request_id
        # Side-channel LLMs built later (guardrail judge, retrievers the agent
        # creates for its search tools) read the id off the agent.
        if getattr(agent, "request_id", None) is None:
            try:
                agent.request_id = request_id
            except Exception:
                logger.debug("Could not stamp request_id on the agent")
        tracing.bind(
            message_id=reserved_message_id,
            conversation_id=str(conversation_id) if conversation_id else None,
        )

        # Flipped to ``streaming`` on the first ``answer``/``sources`` chunk;
        # the reconciler reads ``status`` to tell "never started" from "in
        # flight". This is a *status* signal only — it is intentionally
        # decoupled from the heartbeat below, which is an "agent is alive /
        # producing output" signal (a reasoning model can stream ``thought``
        # chunks for minutes before its first answer token, never marking
        # ``streaming``, yet must still count as live).
        streaming_marked = False
        # Heartbeat goes into ``metadata.last_heartbeat_at`` (not
        # ``updated_at``, which reconciler-side writes share).
        # ``heartbeat_message`` only touches non-terminal rows, so stamping a
        # still-``pending`` row is safe and does NOT change its status.
        heartbeat_stop: Optional[threading.Event] = None
        # Set by the heartbeat ticker when it finds the row gone. Checked by
        # the emit loop, which is where the stream regains control.
        stream_cancelled = threading.Event()
        # Set by the ticker when the user pressed Stop on another page; the
        # emit loop then ends the stream as a client abort, keeping the text.
        stop_asked = threading.Event()
        # Whether ``message.started`` went out, so ``message.finished`` pairs it.
        started_published = False
        # Whether the turn's Logs entry is written: a Stop landing on the last
        # frame must not write a second one.
        turn_logged = False
        event_user_id = (decoded_token or {}).get("sub")

        def _mark_streaming_once() -> None:
            """Flip the reserved row ``pending → streaming`` exactly once.

            Status-only: called on the first ``answer``/``sources`` chunk so
            the reconciler can distinguish "never started" from "in flight".
            It also re-stamps the heartbeat here for good measure, but the
            heartbeat liveness no longer depends on this transition (see
            ``_heartbeat_streaming``), so a thought-only reasoning phase that
            never reaches this point still stays live.
            """
            nonlocal streaming_marked
            if streaming_marked or not reserved_message_id:
                return
            try:
                self.conversation_service.mark_streaming(reserved_message_id)
            except Exception:
                logger.exception(
                    "mark_streaming failed for %s",
                    reserved_message_id,
                )
            streaming_marked = True

        def _start_heartbeat_ticker() -> "Optional[threading.Event]":
            """Stamp the liveness heartbeat on a timer for the stream's life.

            This replaces a per-chunk pump that could only stamp when a chunk
            flowed, which made liveness a function of *output* rather than of
            the stream actually being alive. Four windows are routinely silent
            — a provider round that emits only tool-call deltas, the body of a
            tool call, a same-primary retry or cross-provider fallback, and
            mid-execution compression — and any of them longer than the
            reconciler's threshold got a healthy stream swept and its answer
            discarded. The old pump was also interval-gated against the *last
            stamp*, so bursty output could leave the row 60 s staler than the
            last chunk suggested.

            Liveness stays honest because the ticker is an in-process daemon
            thread: every real death mode we see in production (gunicorn
            SIGKILL, worker OOM, ``max_requests`` recycle, host freeze) takes
            the thread with it, so the row goes stale on schedule and the
            reconciler still does its job. ``STREAM_HEARTBEAT_MAX_SECONDS``
            bounds the other direction — a hung-but-alive stream cannot keep a
            row alive forever.

            Returns:
                The stop event for the ticker, or None when there is no
                reserved row to stamp (headless/``/v1`` continuation rounds).
            """
            if not reserved_message_id:
                return None
            stop = threading.Event()
            message_id = reserved_message_id
            service = self.conversation_service
            cancelled = stream_cancelled

            def _tick() -> None:
                deadline = time.monotonic() + STREAM_HEARTBEAT_MAX_SECONDS
                poll = min(STREAM_STOP_POLL_SECONDS, STREAM_HEARTBEAT_INTERVAL)
                next_beat = time.monotonic() + STREAM_HEARTBEAT_INTERVAL
                while not stop.wait(poll):
                    # Keep stamping after a Stop: a stream inside a long tool
                    # call only sees it when the call returns.
                    if not stop_asked.is_set() and stop_requested(message_id):
                        stop_asked.set()
                    if stop_asked.is_set() and next_beat == float("inf"):
                        return
                    if time.monotonic() < next_beat:
                        continue
                    next_beat = time.monotonic() + STREAM_HEARTBEAT_INTERVAL
                    if time.monotonic() > deadline:
                        # Past the ceiling the row is left to go stale, but
                        # this thread is also what reads a Stop: keep polling
                        # for one (a cheap Redis read) until the stream ends.
                        logger.warning(
                            "stream heartbeat ticker hit its %ss ceiling for "
                            "message_id=%s; no more heartbeats",
                            STREAM_HEARTBEAT_MAX_SECONDS,
                            message_id,
                        )
                        next_beat = float("inf")
                        continue
                    try:
                        state = service.heartbeat_message_state(message_id)
                    except Exception:
                        # Swallowed deliberately: a transient DB blip must not
                        # kill the stream, and must never be mistaken for the
                        # row being gone. The reconciler is the backstop.
                        logger.exception(
                            "stream heartbeat update failed for %s", message_id,
                        )
                        continue
                    if state is HeartbeatState.MISSING:
                        # The row was deleted mid-stream — a retry or an
                        # edited question truncated this position away. Nothing
                        # this stream produces can ever be read, so stop the
                        # work instead of burning tool calls and LLM rounds
                        # into a void. Production saw a superseded stream run
                        # 4 further minutes and 12 further rounds.
                        logger.info(
                            "stream superseded: message row %s was deleted "
                            "mid-stream; cancelling",
                            message_id,
                            extra={
                                "alert": "stream_superseded",
                                "message_id": message_id,
                            },
                        )
                        cancelled.set()
                        return
                    if state is HeartbeatState.TERMINAL:
                        # Row exists but is complete/failed — usually the
                        # reconciler having swept it. Deliberately NOT
                        # cancelled: if this stream finishes, finalize is
                        # allowed to reclaim the row and land the real answer.
                        return

            threading.Thread(
                target=_tick,
                daemon=True,
                name=f"stream-heartbeat-{message_id[:8]}",
            ).start()
            return stop

        # Correlates tool_call_attempts rows with this message.
        if reserved_message_id and getattr(agent, "tool_executor", None):
            try:
                agent.tool_executor.message_id = reserved_message_id
            except Exception:
                logger.debug(
                    "Could not set tool_executor.message_id; tool-call correlation will be missing for message_id=%s",
                    reserved_message_id,
                )
        # The reservation above may create the conversation row (first turn in
        # a new chat). Propagate that fresh id to the tool_executor so tools
        # that need a conversation home (e.g. ``scheduler`` in agentless chats)
        # see it on the very first call instead of waiting for the next turn.
        if conversation_id and getattr(agent, "tool_executor", None):
            try:
                agent.tool_executor.conversation_id = str(conversation_id)
            except Exception:
                logger.debug(
                    "Could not set tool_executor.conversation_id post-reserve",
                )
        # A compression during the turn loads the conversation by this id; left
        # unset in a new chat, it fell back to a point it could not index.
        if conversation_id and not getattr(agent, "conversation_id", None):
            agent.conversation_id = str(conversation_id)
        # A slow tool call in this turn may be handed off to a background job.
        # A resumed round with no row of its own (the first /v1 pause finalized
        # it) has nothing to report back to: its jobs are poll-only.
        background_turn = bind_background_turn(
            getattr(agent, "tool_executor", None),
            conversation_id=conversation_id,
            message_id=reserved_message_id,
            decoded_token=decoded_token,
            agent_id=agent_id,
            api_route=finalize_tool_pause_as_complete or bool(_continuation and not reserved_message_id),
        )

        # Per-stream monotonic SSE event id. Allocated by ``_emit`` and
        # threaded through both the wire format (``id: <seq>\\n``) and
        # the journal write so a reconnecting client can ``Last-Event-
        # ID`` past anything they already saw. Continuations resume
        # against the original ``reserved_message_id`` — seed the
        # allocator from the journal's high-water mark so we don't
        # collide on the duplicate-PK and silently lose every emit
        # past the resume point.
        sequence_no = -1
        if _continuation and reserved_message_id:
            try:
                from docsgpt.storage.db.repositories.message_events import (
                    MessageEventsRepository,
                )

                with db_readonly() as conn:
                    latest = MessageEventsRepository(conn).latest_sequence_no(
                        reserved_message_id
                    )
                if latest is not None:
                    sequence_no = latest
            except Exception:
                logger.exception(
                    "Continuation seq seed lookup failed for message_id=%s; "
                    "falling back to seq=-1 (duplicate-PK collisions will "
                    "be swallowed)",
                    reserved_message_id,
                )

        # One batched journal writer per stream.
        journal_writer: Optional[BatchedJournalWriter] = (
            # An interrupted resume is rebuilt from its journal, so a resumed
            # turn's events are committed before the client sees more.
            BatchedJournalWriter(reserved_message_id, background=not _continuation)
            if reserved_message_id
            else None
        )

        # Adds each artifact's type, size, checksum and download URL to the
        # tool call events a client sees, and lists the turn's artifacts on
        # its ``end`` event. The message row keeps the plain entries.
        artifact_describer = ArtifactDescriber((decoded_token or {}).get("sub"), conversation_id)
        if prior_tool_calls:
            artifact_describer.tool_calls(prior_tool_calls)

        def _unrecorded_error(payload: dict | None = None) -> str:
            """Report the failure to this client without ending replay for the shared message."""
            if journal_writer is not None:
                journal_writer.close()
            return format_sse_event(
                payload or {"type": "error", "error": NOT_PENDING_MESSAGE, "code": NOT_PENDING_CODE}, sequence_no
            )

        def _recover_decision() -> bool | None:
            """Return None before acceptance, otherwise whether recovery committed."""
            claim = getattr(agent, "accepted_pause", None)
            if not _continuation or not isinstance(claim, tuple):
                return None
            try:
                progress = {"response": response_full, "thought": thought, "segments": segments.items}
                if sources_received:
                    progress["sources"] = source_log_docs
                return ContinuationService().finish_interrupted(claim, progress, tool_calls)
            except Exception:
                # Never stamp the message terminally failed while the saved
                # checkpoint is the only copy of a person's answers.
                logger.exception("Deferring recovery of interrupted decision for %s", reserved_message_id)
                return False

        def _emit(payload: dict) -> str:
            """Format-and-journal one SSE event.

            With a reserved ``message_id``, buffers into the journal and
            emits ``id: <seq>``-tagged SSE frames; otherwise falls back to
            legacy ``data: ...\\n\\n`` framing. A terminal ``end`` event
            carries the turn's ``artifacts`` when it produced any, and the
            conversation's files with their refs as ``attachments``.
            """
            nonlocal sequence_no
            if isinstance(payload, dict) and payload.get("type") == "end":
                turn_artifacts = artifact_describer.summary()
                if turn_artifacts:
                    payload = {**payload, "artifacts": turn_artifacts}
                turn_files = _attachment_listing(agent)
                if turn_files:
                    payload = {**payload, "attachments": turn_files}
            if not reserved_message_id or journal_writer is None:
                return f"data: {sse_json(payload)}\n\n"
            sequence_no += 1
            seq = sequence_no
            event_type = (
                payload.get("type", "data")
                if isinstance(payload, dict)
                else "data"
            )
            normalised = payload if isinstance(payload, dict) else {"value": payload}
            journal_writer.record(seq, event_type, normalised)
            return format_sse_event(normalised, seq)

        def _owns_message() -> bool:
            """Whether this stream may still write to its message (always, for one that resumes no pause).

            Cleanup returns a pause whose stream looks dead, and another request can
            then resume it on the same message. The journal is keyed by the message
            alone, so a stream that lost its claim must stop writing. Until the stream
            goes on (:func:`_stream_on`), each write checks the claim again as it commits.

            Raises:
                Exception: The claim could not be read.
            """
            claim = (_continuation or {}).get("resume_claim")
            if not claim or reserved_message_id is None or claim_settled:
                return True
            # Fresh first: cleanup leaves a claim with a live stream alone, so
            # what is written after the check is still this stream's to write.
            self.conversation_service.heartbeat_message(reserved_message_id)
            if ContinuationService().owns_claim(claim, reserved_message_id):
                _check_writes_against(claim)
                return True
            if journal_writer is not None:
                journal_writer.discard()
            return False

        def _check_writes_against(claim: Optional[tuple[str, str]]) -> None:
            nonlocal checked_claim
            checked_claim = claim
            if journal_writer is not None:
                journal_writer.fence(claim)

        def _settle_claim(saved: bool) -> None:
            """Note whether this stream just gave up its claim itself; what it still writes is its own then."""
            nonlocal claim_settled
            claim_settled = saved
            if saved:
                _check_writes_against(None)

        def _commit_journal() -> None:
            """Write what is buffered; end the stream when another request turns out to have its message."""
            if journal_writer is None:
                return
            journal_writer.flush()
            if journal_writer.lost:
                raise ContinuationNotPendingError(NOT_PENDING_MESSAGE)

        def _stream_on() -> None:
            """Go back to writing without checks, once what the last check was for is written."""
            if checked_claim is not None:
                _commit_journal()
                _check_writes_against(None)

        def _require_message() -> None:
            """End the stream, writing nothing more, when another request has its message by now."""
            if not _owns_message():
                raise ContinuationNotPendingError(NOT_PENDING_MESSAGE)

        def _owned_at_exit() -> bool | None:
            """:func:`_owns_message` for an exit handler: None when the claim could not be read.

            The message may be another request's then, so what is still buffered
            for the journal is dropped, and the claim and the row are left to the
            cleanup of stale claims.
            """
            try:
                return _owns_message()
            except Exception:
                logger.exception("Checking the resume claim of %s failed; saving nothing", reserved_message_id)
                if journal_writer is not None:
                    journal_writer.discard()
                return None

        def _release_held() -> list[str]:
            """Take the held structured text out as an ordinary ``answer`` event.

            For whatever cuts the answer or joins other text to it: what follows is then
            sent as text too, and the answer is not labelled structured.

            A client can leave at any yield, so journal the event that follows before
            sending this one: ``yield from [*_release_held(), _emit(event)]``. Check
            first that the message is still this stream's (``_require_message``).

            Returns:
                The event to send, journaled already; empty when nothing was held.
            """
            nonlocal is_structured, schema_info, text_sent
            held = "".join(structured_chunks)
            structured_chunks.clear()
            is_structured, schema_info = False, None
            if not held:
                return []
            text_sent = True
            return [_emit({"type": "answer", "answer": held})]

        try:
            # Surface the placeholder id before any LLM tokens so a
            # mid-handshake disconnect still has a row to tail-poll.
            if reserved_message_id:
                yield _emit(
                    {
                        "type": "message_id",
                        "message_id": reserved_message_id,
                        "conversation_id": (
                            str(conversation_id) if conversation_id else None
                        ),
                        "request_id": request_id,
                        # A resumed turn reserves no row here; its client
                        # already has the timestamp from the first stream.
                        **({"timestamp": reserved_timestamp} if reserved_timestamp else {}),
                    }
                )

            if _continuation:
                gen_iter = agent.gen_continuation(
                    messages=_continuation["messages"],
                    tools_dict=_continuation["tools_dict"],
                    pending_tool_calls=_continuation["pending_tool_calls"],
                    tool_actions=_continuation["tool_actions"],
                    reasoning_content=_continuation.get("reasoning_content", ""),
                )
            else:
                # The original text: ``gen`` runs the input stage itself and
                # applies the redaction to what it sends the model. Handing it
                # the already-redacted question would make that a second scan
                # over different text, and a remote check would be paid twice.
                # Background results that finished unseen go in front of it.
                model_question = raw_question
                if wal_eligible and conversation_id and continues_conversation:
                    model_question, folded = fold_background_turn(
                        str(conversation_id), (decoded_token or {}).get("sub"), raw_question
                    )
                    if folded:
                        query_metadata["folded_background"] = folded
                gen_iter = agent.gen(query=model_question)

            if background_turn is not None and background_turn.auto_resume():
                from docsgpt.agents.workflow_agent import WorkflowAgent
                from docsgpt.core.run_budget import bounded_round

                # Workflow nodes can't defer mid-graph, so a workflow runs unbounded.
                if not isinstance(agent, WorkflowAgent):
                    gen_iter = bounded_round(gen_iter)

            # A Stop the ticker saw ends an in-flight provider read, not just the
            # next chunk. ``StreamStopped`` reaches the abort handler below from
            # any depth; a supersede still waits for the next chunk or boundary.
            gen_iter = interruptible(gen_iter, lambda: StreamStopped() if stop_asked.is_set() else None)

            # A liveness heartbeat from the moment generation starts, so a model
            # that takes a while to emit its first token (or only streams
            # ``thought`` chunks) is protected from the reconciler's staleness
            # sweep from t=0 — not only from the first interval tick on. A row
            # this turn reserved got it with its insert, moments ago; a
            # resumed turn's older row gets it here.
            if reserved_message_id and not wal_eligible:
                try:
                    self.conversation_service.heartbeat_message(
                        reserved_message_id,
                    )
                except Exception:
                    logger.exception(
                        "generation-start heartbeat seed failed for %s",
                        reserved_message_id,
                    )

            # The seed above covers t=0; the ticker takes over from the first
            # interval onwards, independently of whether anything is flowing.
            heartbeat_stop = _start_heartbeat_ticker()
            # The sidebar's working mark and Activity › Now follow these. Only
            # listed chats: API, /v1 and shared-agent answers run under the
            # agent owner, and Now shows them as one row per agent instead.
            if (
                heartbeat_stop is not None
                and event_user_id
                and conversation_id
                and visibility == "listed"
            ):
                publish_user_event(
                    event_user_id,
                    "message.started",
                    {"conversation_id": str(conversation_id), "message_id": reserved_message_id},
                    scope={"kind": "conversation", "id": str(conversation_id)},
                )
                started_published = True

            for line in gen_iter:
                _stream_on()
                # The emit loop is where the stream regains control between
                # rounds, so this is the cheapest place to honour a cancel.
                # Bound: a stream sitting inside one long tool call emits
                # nothing and is only cancelled when that call returns.
                if stream_cancelled.is_set():
                    raise StreamSuperseded(reserved_message_id or "")
                # Stop pressed on Activity › Now: end as a client abort would,
                # saving what the answer has so far.
                if stop_asked.is_set():
                    logger.info("stream stopped by its user: message_id=%s", reserved_message_id)
                    raise StreamStopped()
                # A client that cannot rejoin the stream went away (``/v1``):
                # stop the agent here and save what there is, as an abort.
                if _client_gone(agent):
                    raise ClientDisconnected()
                _record_answered_by(agent, query_metadata)
                if "metadata" in line:
                    query_metadata.update(line["metadata"])
                elif "answer" in line:
                    _mark_streaming_once()
                    chunk = str(line["answer"])
                    joins_held = bool(chunk and structured_chunks) and not line.get("structured")
                    if joins_held:
                        # Before the text counts as part of the answer: a check that fails ends the stream here.
                        _require_message()
                    if not line.get("structured"):
                        # Text after a tool call starts a new paragraph, live and stored alike.
                        chunk = segments.join(response_full, chunk)
                    response_full += chunk
                    segments.answer(chunk)
                    if line.get("structured") and not text_sent:
                        is_structured = True
                        schema_info = line.get("schema")
                        structured_chunks.append(chunk)
                    else:
                        # Other text joins what is held: the answer is no longer one structured document.
                        held_events = _release_held() if joins_held else []
                        text_sent = text_sent or bool(chunk)
                        yield from [*held_events, _emit({"type": "answer", "answer": chunk})]
                elif "sources" in line:
                    _mark_streaming_once()
                    truncated_sources = []
                    # Copies without the prompt-only keys: these go to the
                    # client and the stored turn; the agent keeps its own.
                    source_log_docs = client_sources(line["sources"])
                    sources_received = True
                    for source in source_log_docs:
                        truncated_source = source.copy()
                        if "text" in truncated_source:
                            truncated_source["text"] = (
                                truncated_source["text"][:100].strip() + "..."
                            )
                        truncated_sources.append(truncated_source)
                    # Emit even when empty. Suppressing it made "searched your
                    # sources and found nothing" indistinguishable from "no
                    # source was attached" — the client cannot tell a grounded
                    # answer from an ungrounded one, which is what hid a
                    # retrieval outage behind a confident, fabricated answer.
                    yield _emit({"type": "source", "source": truncated_sources})
                elif "tool_calls" in line:
                    tool_calls = merge_tool_calls(prior_tool_calls, line["tool_calls"])
                    yield _emit({"type": "tool_calls", "tool_calls": artifact_describer.tool_calls(tool_calls)})
                elif "thought" in line:
                    thought += line["thought"]
                    segments.thought(line["thought"])
                    yield _emit({"type": "thought", "thought": line["thought"]})
                elif "type" in line:
                    if line.get("type") == "tool_calls_pending":
                        # Hold the pause event; it is flushed in the ``paused``
                        # block below only once continuation state is durable,
                        # so a fast client's resume can never arrive before
                        # the state it needs to claim.
                        paused = True
                        pending_pause_event = line
                    elif line.get("type") == "error":
                        # An event flagged ``user_facing`` already carries a curated,
                        # actionable message (e.g. an artifact-quota notice). Passing it
                        # through sanitize_api_error would substring-match words like
                        # "quota" and rewrite it into a misleading rate-limit message, so
                        # emit it verbatim; sanitize only raw/technical errors.
                        error_text = line.get("error", "An error occurred")
                        error_extra: Dict[str, Any] = {}
                        stop = None if line.get("guardrail") else limits_stop()
                        if stop is not None:
                            # A workflow step reports a call the run's limits refused as its
                            # own error; say which limit, as a stop raised here would.
                            public_stop = user_facing_error(stop)
                            error_text = public_stop.message
                            error_extra["code"] = public_stop.code
                            query_metadata["error_code"] = public_stop.code
                            if public_stop.params:
                                error_extra["params"] = public_stop.params
                                query_metadata["error_params"] = public_stop.params
                        elif not line.get("user_facing"):
                            error_text = sanitize_api_error(error_text)
                        elif line.get("code"):
                            # A curated error's code and params travel with it, so
                            # the client can word it (context_length_exceeded).
                            error_extra["code"] = line["code"]
                            if line.get("params"):
                                error_extra["params"] = line["params"]
                            query_metadata["error_code"] = line["code"]
                            if line.get("params"):
                                query_metadata["error_params"] = line["params"]
                        _require_message()
                        stream_error = error_text
                        # A non-streaming consumer can close at the first error
                        # event, before the loop resumes to save the turn.
                        if trace is not None:
                            trace.outcome = tracing.STATUS_ERROR
                        guardrail_meta = line.get("guardrail")
                        if guardrail_meta:
                            # A guardrail tripped mid-stream. Tokens already on
                            # the wire cannot be recalled, but the persisted
                            # message must not keep them — otherwise reloading
                            # the page redisplays exactly what was just blocked.
                            # ``thought`` counts: a reasoning model states its
                            # intent before acting on it, so the trace is where
                            # the blocked material appears first. The client
                            # clears it live, so leaving it here would surface
                            # it only on reload.
                            response_full = error_text
                            thought = ""
                            segments.reset()
                            structured_chunks.clear()
                            is_structured = False
                            query_metadata["guardrail"] = guardrail_meta
                            first_events = [
                                _emit({"type": "guardrail", "guardrail": guardrail_meta, "retract": True})
                            ]
                        else:
                            # A client stops reading at the error.
                            first_events = _release_held()
                        last_events = [*first_events, _emit({"type": "error", "error": error_text, **error_extra})]
                        if guardrail_meta:
                            # Now, while the message is known to be this stream's: recovery
                            # rebuilds it from the journal, which has the text taken back.
                            _commit_journal()
                        yield from last_events
                    elif line.get("type") == "tool_call":
                        # The turn waits at such a call, so the text comes before its card.
                        waits = (line.get("data") or {}).get("status") in _PAUSING_CALL_STATUSES
                        if waits:
                            _require_message()
                        segments.tool_call(line.get("data"))
                        call_event = {**line, "data": artifact_describer.tool_call(line.get("data"))}
                        yield from [*(_release_held() if waits else []), _emit(call_event)]
                    elif line.get("type") == "notice":
                        # Non-fatal, non-terminal notice (e.g. some workflow input
                        # documents were dropped). Forwarded verbatim so the client can
                        # surface it without failing the turn; never sanitized as an error.
                        yield _emit({"type": "notice", "notice": line.get("notice", "")})
                    elif line.get("type") == "workflow_run":
                        # Stash the run id in the message metadata so every
                        # persistence path (finalize / save / abort / error) records
                        # it — the chat renders the run's produced artifacts from it
                        # on reload. Still forwarded so the live client captures it.
                        workflow_run_id = line.get("workflow_run_id")
                        if workflow_run_id:
                            query_metadata["workflow_run_id"] = workflow_run_id
                        yield _emit(line)
                    elif line.get("type") == "person_request":
                        # The workflow stopped at an Ask a Person step and was saved
                        # waiting; the turn ends here. The message keeps the request
                        # so the chat draws its card on reload; the rest of the run
                        # arrives later as a new message.
                        if isinstance(line.get("request"), dict):
                            query_metadata["person_request"] = line["request"]
                            if trace is not None and trace.outcome is None:
                                trace.outcome = tracing.STATUS_PAUSED
                        yield _emit(line)
                    else:
                        yield _emit(line)
            _stream_on()
            _record_answered_by(agent, query_metadata)
            if stream_error or paused:
                # The message, or the pause, is saved below.
                _require_message()
            if is_structured and (stream_error or paused):
                # Cut by an error, or going on after the pause: not a whole document yet.
                yield from _release_held()
            elif is_structured and structured_chunks:
                # Sent from here on: a failure or a close while saving must not send it again.
                structured_chunks.clear()
                yield _emit(
                    {
                        "type": "structured_answer",
                        "answer": response_full,
                        "structured": True,
                        "schema": schema_info,
                    }
                )

            # The row turns terminal below, and its events must be journaled by
            # then. Started here, the write overlaps the work in between.
            if journal_writer is not None:
                journal_writer.start_flush()

            # A team agent's key with its setting on ``ask``: the gated calls are asked about in
            # Activity (``person_requests.tool_pause``) and the turn ends like any other, waiting.
            # Nothing is saved under the team's principal, whom nobody can answer for.
            if paused and getattr(getattr(agent, "tool_executor", None), "asks_for_approval", False) is True:
                from docsgpt.person_requests.tool_pause import pause_key_turn

                paused = False
                pending_pause_event = None
                waiting_request = pause_key_turn(
                    agent,
                    getattr(agent, "_pending_continuation", None) or {},
                    conversation_id=str(conversation_id) if conversation_id else None,
                    query=question,
                    model_id=model_id,
                )
                if waiting_request is not None:
                    query_metadata["person_request"] = waiting_request
                    if trace is not None and trace.outcome is None:
                        trace.outcome = tracing.STATUS_PAUSED
                    yield _emit({"type": "person_request", "request": waiting_request})
                else:
                    from docsgpt.agents import unattended_approvals

                    # Other turns may have taken the agent's last places since the call was made.
                    full = unattended_approvals.tool_requests_full(getattr(agent, "agent_id", None))
                    stream_error = (
                        unattended_approvals.TOO_MANY_WAITING
                        if full
                        else "Nobody could be asked to approve this action, so it did not run."
                    )
                    if trace is not None:
                        trace.outcome = tracing.STATUS_ERROR
                    yield _emit({"type": "error", "error": stream_error})

            # Record a yielded error before any early return so the pause /
            # stateless-tool-round paths persist it too. No producer currently
            # emits a non-terminal error and then pauses, but leaving the only
            # write below the pause blocks would make that combination lose the
            # error silently — the exact shape of the bug being fixed here.
            if stream_error:
                query_metadata.setdefault("error", stream_error)

            # ---- Paused: save continuation state and end stream early ----
            if paused:
                _commit_journal()
                continuation = getattr(agent, "_pending_continuation", None)
                if trace is not None:
                    trace.outcome = tracing.STATUS_PAUSED

                # ---- Stateless-tool-round mode (OpenAI-compatible /v1) ----
                # OpenAI clients resume by re-POSTing the whole message
                # history with ``{role:"tool"}`` results — there is no slot
                # for our ``reserved_message_id``, so a *native* resume can't
                # finalize this paused turn. Finalize the reserved row as
                # ``complete`` here (recording the emitted tool_calls) and end
                # the stream, so the reconciler never sees a non-terminal row.
                # The client still gets ``finish_reason:"tool_calls"`` + the
                # calls from the ``tool_calls_pending`` event flushed below.
                if finalize_tool_pause_as_complete:
                    # A client that sends back the conversation id it is
                    # given resumes from saved state, like every later round:
                    # the same messages, server-side calls, reasoning, tools
                    # and files, so the provider's prompt cache still holds.
                    # A client that re-posts the transcript instead never
                    # claims it. The row is finalized as complete below, so
                    # the state names no message to finalize.
                    if should_persist and continuation and conversation_id:
                        _settle_claim(bool(self._save_pause_state(
                            claim=checked_claim,
                            agent=agent,
                            continuation=continuation,
                            conversation_id=str(conversation_id),
                            decoded_token=decoded_token,
                            model_id=model_id,
                            model_user_id=model_user_id,
                            user_api_key=user_api_key,
                            agent_id=agent_id,
                            paused_sources=[dict(doc) if isinstance(doc, dict) else doc for doc in source_log_docs],
                            reserved_message_id=None,
                            request_id=request_id,
                            tool_calls=tool_calls,
                            passthrough=passthrough,
                        )))
                        if not claim_settled:
                            # Not given up after all, so it can have been lost meanwhile.
                            _require_message()
                    # Flush the held pause event now (after the state is
                    # saved), in its original position ahead of the terminal
                    # id/end events.
                    if pending_pause_event is not None:
                        yield _emit(pending_pause_event)
                    yield from self._finalize_stateless_tool_pause(
                        continuation=continuation,
                        reserved_message_id=reserved_message_id,
                        conversation_id=conversation_id,
                        question=question,
                        response_full=response_full,
                        thought=thought,
                        source_log_docs=source_log_docs,
                        tool_calls=tool_calls,
                        query_metadata=query_metadata,
                        model_id=model_id,
                        should_persist=should_persist,
                        emit=_emit,
                        claim=checked_claim,
                    )
                    if journal_writer is not None:
                        journal_writer.close()
                    return

                if continuation:
                    # The sources the resumed turn starts from, copied before
                    # ``save_conversation`` below trims their text in place.
                    paused_sources = [
                        dict(doc) if isinstance(doc, dict) else doc
                        for doc in source_log_docs
                    ]
                    # First-turn pause needs a conversation row to attach to.
                    if not conversation_id and should_persist:
                        try:
                            llm = _title_llm(
                                visibility, model_id, model_user_id, user_api_key, decoded_token, agent_id,
                            )
                            conversation_id = (
                                self.conversation_service.save_conversation(
                                    None,
                                    question,
                                    response_full,
                                    thought,
                                    source_log_docs,
                                    tool_calls,
                                    llm,
                                    model_id or self.default_model_id,
                                    decoded_token,
                                    api_key=user_api_key,
                                    agent_id=agent_id,
                                    is_shared_usage=is_shared_usage,
                                    visibility=visibility,
                                    **team_kwargs,
                                )
                            )
                        except Exception as e:
                            logger.error(
                                f"Failed to create conversation for continuation: {e}",
                                exc_info=True,
                            )

                    response_full, thought = _seal_exposed_text(agent, decoded_token, response_full, thought)
                    # Commit the prefix before another request can claim the
                    # pause. Recovery replays events written since that claim.
                    _commit_journal()
                    expires_at = conversation_id and self._save_pause_state(
                        claim=checked_claim,
                        agent=agent,
                        continuation=continuation,
                        conversation_id=str(conversation_id),
                        decoded_token=decoded_token,
                        model_id=model_id,
                        model_user_id=model_user_id,
                        user_api_key=user_api_key,
                        agent_id=agent_id,
                        paused_sources=paused_sources,
                        reserved_message_id=reserved_message_id,
                        request_id=request_id,
                        tool_calls=tool_calls,
                        passthrough=passthrough,
                        prior_turn={"response": response_full, "thought": thought, "segments": segments.items},
                    )
                    _settle_claim(bool(expires_at))
                    if not claim_settled:
                        # Not given up after all, so it can have been lost meanwhile.
                        _require_message()

                    # Tell the person the turn waits on (an approval or the
                    # assistant's questions): the approval event, then a toast
                    # or a push and the unread mark unless they watch the chat.
                    # A ``requires_client_execution`` pause is the client's to
                    # resolve, so nobody is told. Gated on the save: a
                    # missing pending_tool_state row would 404 the resume.
                    if expires_at:
                        if pending_pause_event is not None:
                            data = pending_pause_event["data"]
                            data["pending_tool_calls"] = [
                                {**call, "expires_at": expires_at} for call in data["pending_tool_calls"]
                            ]
                        notify_paused_turn(
                            user_id=decoded_token.get("sub") if decoded_token else None,
                            conversation_id=str(conversation_id),
                            message_id=reserved_message_id,
                            pending_tool_calls=continuation.get("pending_tool_calls") or [],
                            # An API-key or widget client answers its own questions.
                            outside_caller=getattr(
                                getattr(agent, "tool_executor", None), "external_caller", False
                            ) is True,
                        )

                # Continuation state (and any first-turn conversation row) is
                # committed above; only now flush the held pause event so the
                # client's resume request can never beat the saved state.
                if pending_pause_event is not None:
                    yield _emit(pending_pause_event)
                yield _emit({"type": "id", "id": str(conversation_id)})
                yield _emit({"type": "end"})
                # Drain the terminal ``end`` so a reconnecting client
                # sees it on snapshot — same reason as the main exit.
                if journal_writer is not None:
                    journal_writer.close()
                return

            llm = _title_llm(
                visibility, model_id, model_user_id, user_api_key, decoded_token, agent_id,
            )

            # The error was recorded above so the failure stays greppable, but
            # it only *fails* the turn when nothing was produced. An error
            # arriving after partial output (e.g. a later workflow node) must
            # stay ``complete``, since the client only renders ``response`` for
            # complete rows — failing it would discard text the user already
            # saw. ``structured_chunks`` counts as output for the same reason:
            # a structured answer lives there, not in ``response_full``.
            errored_empty = (
                bool(stream_error)
                and not response_full.strip()
                and not structured_chunks
            )

            if should_persist:
                # A secret the owner chose to show the assistant is stored as its reference
                # if the model repeated it (the stream already carried it as written).
                response_full, thought = _seal_exposed_text(agent, decoded_token, response_full, thought)
                _commit_journal()
                if reserved_message_id is not None:
                    finalize_outcome = self.conversation_service.finalize_message(
                        reserved_message_id,
                        response_full,
                        thought=thought,
                        sources=source_log_docs,
                        tool_calls=tool_calls,
                        model_id=model_id or self.default_model_id,
                        metadata=query_metadata if query_metadata else None,
                        status="failed" if errored_empty else "complete",
                        title_inputs={
                            "llm": llm,
                            "question": question,
                            "response": response_full,
                            "model_id": model_id or self.default_model_id,
                            "fallback_name": (
                                question[:50] if question else "New Conversation"
                            ),
                        } if llm is not None else None,
                        async_title_generation=llm is not None,
                        # It ran to the end: unread unless the user watches it.
                        mark_unread_when_away=True,
                        **({"claim": checked_claim} if checked_claim else {}),
                        **_memory_review(agent, failed=bool(stream_error)),
                    )
                    if finalize_outcome is MessageUpdateOutcome.UPDATED:
                        # A Stop that landed after the last event still stops the turn's jobs.
                        if stop_requested(reserved_message_id):
                            _stop_background_jobs(background_turn)
                        else:
                            if query_metadata.get("budget_deferred") and background_turn is not None:
                                from docsgpt.background.continuation import defer_round

                                # Guarded: the answer is already saved, and a raise
                                # would reach the generic ``except`` below.
                                try:
                                    defer_round(
                                        {"id": conversation_id, "user_id": background_turn.user_id},
                                        reserved_message_id,
                                    )
                                except Exception:
                                    logger.exception("deferring the next round of %s failed", reserved_message_id)
                            _show_finished_jobs(background_turn, tool_calls)
                    elif trace is not None and finalize_outcome in (
                        MessageUpdateOutcome.ALREADY_FAILED, MessageUpdateOutcome.INVALID
                    ):
                        trace.outcome = tracing.STATUS_ERROR
                    # The outcome used to be discarded here, which is how a
                    # finished answer could vanish silently: if the row was
                    # deleted mid-stream (retry/edit truncation) the write
                    # lands nowhere and `activity_finished` still reports
                    # `ok`, because activity logging never observes the DB.
                    # Emit a distinct, countable signal instead.
                    if finalize_outcome is MessageUpdateOutcome.NOT_FOUND:
                        # The row can be gone for two very different reasons.
                        # A retry/edit deliberately replaced this turn — the
                        # user asked for the answer to be discarded, and the
                        # cancel flag could not reach us because the ticker
                        # that sets it lives in the superseding request's own
                        # process. That is routine and must not page anyone.
                        # Anything else is a genuinely orphaned answer.
                        # Guarded: this opens its own DB connection, and an
                        # unguarded raise here would escape to the generic
                        # ``except`` below — which yields a terminal ``error``
                        # frame, re-finalizes, and releases the resume claim,
                        # all for a row that is already gone. It would also
                        # swallow the very alert this branch exists to raise.
                        # A missing ``superseded_messages`` table (code
                        # deployed ahead of ``alembic upgrade head``) lands
                        # here too, so the fallback is the pre-tombstone
                        # behaviour rather than a user-visible failure.
                        try:
                            superseded = self.conversation_service.was_superseded(
                                reserved_message_id
                            )
                        except Exception:
                            logger.exception(
                                "was_superseded lookup failed for %s; "
                                "treating the row as orphaned",
                                reserved_message_id,
                            )
                            superseded = False
                        if trace is not None and trace.outcome in (None, tracing.STATUS_PAUSED):
                            trace.outcome = tracing.STATUS_CANCELLED if superseded else tracing.STATUS_ERROR
                        if superseded:
                            logger.info(
                                "stream superseded: message row %s was replaced "
                                "by a newer turn after %d chars; discarding "
                                "(conversation=%s)",
                                reserved_message_id,
                                len(response_full or ""),
                                conversation_id,
                                extra={
                                    "alert": "stream_superseded",
                                    "message_id": reserved_message_id,
                                    "conversation_id": (
                                        str(conversation_id) if conversation_id else None
                                    ),
                                    "answer_length": len(response_full or ""),
                                },
                            )
                        else:
                            logger.error(
                                "answer_persist_failed: message row %s no longer "
                                "exists; %d chars of answer were produced and "
                                "could not be saved (conversation=%s)",
                                reserved_message_id,
                                len(response_full or ""),
                                conversation_id,
                                extra={
                                    "alert": "answer_persist_failed",
                                    "message_id": reserved_message_id,
                                    "conversation_id": (
                                        str(conversation_id) if conversation_id else None
                                    ),
                                    "answer_length": len(response_full or ""),
                                },
                            )
                else:
                    conversation_id = self.conversation_service.save_conversation(
                        conversation_id,
                        question,
                        response_full,
                        thought,
                        source_log_docs,
                        tool_calls,
                        llm,
                        model_id or self.default_model_id,
                        decoded_token,
                        index=index,
                        api_key=user_api_key,
                        agent_id=agent_id,
                        is_shared_usage=is_shared_usage,
                        attachment_ids=attachment_ids,
                        metadata=query_metadata if query_metadata else None,
                        visibility=visibility,
                        status="failed" if errored_empty else "complete",
                        **team_kwargs,
                    )
            else:
                conversation_id = None
            # Resume finished cleanly; drop the continuation row.
            # Crash-paths leave it ``resuming`` for the janitor to revert.
            # Only this turn's: a later turn that paused meanwhile owns the
            # conversation's row now.
            if _continuation and conversation_id:
                try:
                    cont_service = ContinuationService()
                    cont_service.delete_state(
                        str(conversation_id),
                        decoded_token.get("sub", "local"),
                        message_id=reserved_message_id,
                    )
                    _settle_claim(True)
                except Exception as e:
                    logger.error(
                        f"Failed to delete continuation state on resume "
                        f"completion: {e}",
                        exc_info=True,
                    )
            yield _emit({"type": "id", "id": str(conversation_id)})

            extra: Dict[str, Any] = {}
            if is_structured:
                extra["structured_output"] = True
                if schema_info:
                    extra["schema"] = schema_info
            self._persist_turn_log(
                decoded_token=decoded_token,
                user_api_key=user_api_key,
                agent_id=agent_id,
                question=question,
                response=response_full,
                sources=source_log_docs,
                tool_calls=getattr(agent, "tool_calls", tool_calls) or tool_calls,
                attachment_ids=attachment_ids,
                request_id=request_id,
                message_id=reserved_message_id,
                conversation_id=conversation_id,
                passthrough=passthrough,
                # A yielded error (a failed workflow node) ends the turn
                # normally but still failed it.
                error=stream_error,
                extra=extra,
            )
            turn_logged = True

            # A recovered call can have failed outside the agent span. Only
            # the normal end of the turn can declare the request successful.
            if trace is not None and trace.outcome is None:
                trace.outcome = tracing.STATUS_OK
            yield _emit({"type": "end"})
            # Drain the journal buffer so the terminal ``end`` event is
            # visible to any reconnecting client. Without this the
            # client could snapshot up to the last flush boundary and
            # then live-tail waiting for an ``end`` that's still
            # sitting in memory.
            if journal_writer is not None:
                journal_writer.close()
        except GeneratorExit as stream_exit:
            if trace is not None and trace.outcome is None:
                trace.outcome = tracing.STATUS_CANCELLED
            logger.info(f"Stream aborted by client for question: {question[:50]}... ")
            if stream_error:
                # The error is in the journal already; the saved message keeps it too.
                query_metadata.setdefault("error", stream_error)
            # Drain any buffered events before the terminal one-shot
            # ``record_event`` below — keeps the journal's seq order
            # contiguous (buffered events ... terminal event). ``close``
            # is idempotent; pairing it with ``flush`` matches the
            # normal-exit and error branches so any future ``record()``
            # past this point would log instead of silently buffering.
            # Text still held is saved below, so the journal gets it too. Neither
            # is written once another request has the message, or may have it.
            owns_message = _owned_at_exit()
            held_events = _release_held() if owns_message else []
            if journal_writer is not None:
                journal_writer.flush()
                journal_writer.close()
                if journal_writer.lost:
                    owns_message, held_events = False, []
            response_full, thought = _seal_exposed_text(agent, decoded_token, response_full, thought)
            tool_calls = _turn_tool_calls(agent, tool_calls)
            # The chat's own Stop stores the request and then closes the
            # stream, so a close can arrive before the ticker has seen it.
            stopped_by_user = isinstance(stream_exit, StreamStopped) or (
                reserved_message_id is not None and stop_requested(reserved_message_id)
            )
            # Save partial response

            # Whether the DB row was flipped to ``complete`` during this
            # abort handler. Drives the choice of terminal journal event
            # below: journal ``end`` only when the row actually matches,
            # else journal ``error`` so a reconnecting client sees a
            # failed terminal state instead of a blank "success".
            recovered = _recover_decision() if owns_message else False
            finalized_complete = recovered is True
            if recovered is None and should_persist and response_full:
                try:
                    llm = _title_llm(
                        visibility, model_id, model_user_id, user_api_key, decoded_token, agent_id,
                    )
                    if reserved_message_id is not None:
                        outcome = self.conversation_service.finalize_message(
                            reserved_message_id,
                            response_full,
                            thought=thought,
                            sources=source_log_docs,
                            tool_calls=tool_calls,
                            model_id=model_id or self.default_model_id,
                            metadata=query_metadata if query_metadata else None,
                            status="complete",
                            title_inputs={
                                "llm": llm,
                                "question": question,
                                "response": response_full,
                                "model_id": model_id or self.default_model_id,
                                "fallback_name": (
                                    question[:50] if question else "New Conversation"
                                ),
                            } if llm is not None else None,
                            async_title_generation=llm is not None,
                            **({"claim": checked_claim} if checked_claim else {}),
                        )
                        # ``ALREADY_COMPLETE`` means the normal-path
                        # finalize at line 632 won the race: the DB row
                        # is already at ``complete`` and the reconnect
                        # journal should reflect that with ``end``,
                        # not a spurious ``error``.
                        finalized_complete = outcome in (
                            MessageUpdateOutcome.UPDATED,
                            MessageUpdateOutcome.ALREADY_COMPLETE,
                        )
                    else:
                        self.conversation_service.save_conversation(
                            conversation_id,
                            question,
                            response_full,
                            thought,
                            source_log_docs,
                            tool_calls,
                            llm,
                            model_id or self.default_model_id,
                            decoded_token,
                            index=index,
                            api_key=user_api_key,
                            agent_id=agent_id,
                            is_shared_usage=is_shared_usage,
                            attachment_ids=attachment_ids,
                            metadata=query_metadata if query_metadata else None,
                            visibility=visibility,
                            **team_kwargs,
                        )
                        # No journal row to gate, but flag the save as
                        # successful for symmetry with the WAL path.
                        finalized_complete = True
                except Exception as e:
                    logger.error(
                        f"Error saving partial response: {str(e)}", exc_info=True
                    )
            # Journal a terminal event so reconnecting clients stop tailing;
            # ``end`` only when the row is ``complete``, else ``error``.
            terminal: Optional[dict] = None
            # Recovering an accepted decision gave the claim up, and a message this stream finished is its own.
            settled = recovered is not None or finalized_complete
            still_claimed = {"claim": checked_claim} if checked_claim and not settled else {}
            if reserved_message_id is not None and recovered is not False:
                try:
                    sequence_no += 1
                    if finalized_complete:
                        # Match the wire shape ``_emit({"type": "end"})``
                        # uses on the normal path — the replay terminal
                        # check at ``event_replay._payload_is_terminal``
                        # reads ``payload.type``, and the frontend parses
                        # the same key off ``data:``.
                        terminal = {"type": "end"}
                        record_event(
                            reserved_message_id,
                            sequence_no,
                            "end",
                            terminal,
                            **still_claimed,
                        )
                    else:
                        # Nothing was persisted under the complete status
                        # — mark the row failed so the reconciler doesn't
                        # need to sweep it, and journal an ``error`` so a
                        # reconnecting client surfaces the same failure
                        # the UI would show on a live error. A Stop says
                        # so: its code keeps the chat out of the failed ones
                        # the sidebar marks.
                        stopped = stopped_by_user
                        failure_metadata = dict(query_metadata or {})
                        if stopped:
                            failure_metadata["error"] = "Stopped by its user before any response was produced."
                            failure_metadata["error_code"] = "stopped"
                        else:
                            # As the journaled event says, so a reload words
                            # it the same and the chat isn't marked failed.
                            failure_metadata["error_code"] = "client_disconnect"
                        try:
                            self.conversation_service.finalize_message(
                                reserved_message_id,
                                response_full or TERMINATED_RESPONSE_PLACEHOLDER,
                                thought=thought,
                                sources=source_log_docs,
                                tool_calls=tool_calls,
                                model_id=model_id or self.default_model_id,
                                metadata=failure_metadata or None,
                                status="failed",
                                error=None if stopped else ConnectionError(
                                    "client disconnected before response was persisted"
                                ),
                                **still_claimed,
                            )
                            # The message is over, by this stream's own word.
                            still_claimed = {}
                        except Exception as fin_err:
                            logger.error(
                                f"Failed to mark aborted message failed: {fin_err}",
                                exc_info=True,
                            )
                        terminal = (
                            {
                                "type": "error",
                                "error": "Stopped before any response was produced.",
                                "code": "stopped",
                            }
                            if stopped
                            else {
                                "type": "error",
                                "error": "Stream aborted before any response was produced.",
                                "code": "client_disconnect",
                            }
                        )
                        record_event(
                            reserved_message_id,
                            sequence_no,
                            "error",
                            terminal,
                            **still_claimed,
                        )
                except Exception as journal_err:
                    logger.error(
                        f"Failed to journal terminal event on abort: {journal_err}",
                        exc_info=True,
                    )
            if stopped_by_user:
                # After the message is saved, so a job that already ended
                # can show its outcome on the message's entry.
                _stop_background_jobs(background_turn)
            elif owns_message:
                _show_finished_jobs(background_turn, tool_calls)
            # A Stop is the user's own end of the turn: it keeps its Logs
            # entry, as a turn that runs out or fails does. A dropped
            # connection writes none.
            if not turn_logged and reserved_message_id is not None and stopped_by_user:
                self._persist_turn_log(
                    decoded_token=decoded_token,
                    user_api_key=user_api_key,
                    agent_id=agent_id,
                    question=question,
                    response=response_full,
                    sources=source_log_docs,
                    tool_calls=getattr(agent, "tool_calls", tool_calls) or tool_calls,
                    attachment_ids=attachment_ids,
                    request_id=request_id,
                    message_id=reserved_message_id,
                    conversation_id=conversation_id,
                    passthrough=passthrough,
                    extra={"stopped": True},
                )
            if isinstance(stream_exit, StreamStopped):
                # The client is still listening: send it the text still held
                # and the terminal event, numbered as journaled. Yielding is
                # only safe because this was raised here; after a real close()
                # it would fail.
                yield from held_events
                if terminal is not None:
                    yield format_sse_event(terminal, sequence_no)
                elif recovered is False:
                    # Nothing was saved, and the journal must not say how the turn ended.
                    yield _unrecorded_error({"type": "error", "error": "The answer was stopped.", "code": "stopped"})
            if isinstance(stream_exit, ClientDisconnected):
                # Raised here, not by a close(): the generator ends normally.
                return
            raise
        except ContinuationNotPendingError:
            if trace is not None:
                trace.outcome = tracing.STATUS_ERROR
            yield _unrecorded_error()
            return
        except StreamSuperseded as e:
            # Deliberately ahead of the generic handler below: this is not a
            # failure and must not be finalized as one. The row is gone, so
            # there is nothing to write and nothing to journal (the writer has
            # already latched on the same FK violation). The client that
            # replaced this turn is watching a different stream.
            logger.info(
                "stream superseded mid-flight for message_id=%s after "
                "%d chars; abandoning without persisting",
                str(e),
                len(response_full or ""),
                extra={
                    "alert": "stream_superseded",
                    "message_id": str(e),
                    "answer_length": len(response_full or ""),
                },
            )
            if journal_writer is not None:
                journal_writer.close()
            # The user replaced this turn; its trace describes nothing kept.
            tracing.discard(tracing.current_trace())
            return
        except Exception as e:
            # Bounded and without the exception attached: a provider error can
            # echo the request, base64 file parts included. The frames still
            # say where it failed.
            logger.error(
                "Error in stream: %s\n%s",
                bounded_error_text(e),
                "".join(traceback.format_tb(e.__traceback__)),
            )
            # What the user is told and what the failed row keeps: curated
            # text with a code, never the exception (a provider error can echo
            # the request, base64 file parts included).
            public_error = user_facing_error(
                e,
                surface="v1" if getattr(agent, "is_v1", False) is True else "chat",
                image_names=_native_image_names(agent),
            )
            error_event = {
                "type": "error",
                "error": public_error.message,
                "code": public_error.code,
                **({"params": public_error.params} if public_error.params else {}),
            }
            # Before the row turns ``failed``, as on the normal exit. The held
            # text is sent once the turn is saved: a client can leave at a yield.
            # Another request that has the message by now must not find it there.
            owns_message = _owned_at_exit()
            if owns_message is None:
                # Neither the claim nor the message is this stream's to settle, as far as it can tell.
                if trace is not None:
                    trace.outcome = tracing.STATUS_ERROR
                yield _unrecorded_error(error_event)
                return
            held_events = _release_held() if owns_message else []
            if journal_writer is not None:
                journal_writer.flush()
                if journal_writer.lost:
                    held_events = []
            response_full, thought = _seal_exposed_text(agent, decoded_token, response_full, thought)
            # A turn cut short (a limit's stop among them) never reports its
            # calls; the saved message keeps those that ran.
            tool_calls = _turn_tool_calls(agent, tool_calls)
            if trace is not None:
                trace.outcome = tracing.STATUS_ERROR
            recovered = _recover_decision()
            claim_released = False
            claim = (_continuation or {}).get("resume_claim")
            if recovered is None and claim and conversation_id:
                try:
                    claim_released = ContinuationService().release_claim(
                        str(conversation_id), decoded_token.get("sub", "local"), claim,
                    )
                except Exception:
                    logger.exception("Failed to release resume claim after a failed resume")
                    yield from [*held_events, _unrecorded_error(error_event)]
                    return
                if not claim_released:
                    # A successor may own the same message. Leave recovery to
                    # the current worker or the stale-claim cleanup.
                    yield from [*held_events, _unrecorded_error()]
                    return
            if recovered is None and reserved_message_id is not None:
                # The next retry reuses this message. Mark the failure so
                # claiming the pause can restore the message to streaming.
                failure_metadata = dict(query_metadata or {})
                failure_metadata["error"] = public_error.message
                failure_metadata["error_code"] = public_error.code
                if public_error.params:
                    failure_metadata["error_params"] = public_error.params
                if claim_released:
                    failure_metadata["resume_retryable"] = True
                try:
                    self.conversation_service.finalize_message(
                        reserved_message_id,
                        response_full or TERMINATED_RESPONSE_PLACEHOLDER,
                        thought=thought,
                        sources=source_log_docs,
                        tool_calls=tool_calls,
                        model_id=model_id or self.default_model_id,
                        metadata=failure_metadata or None,
                        status="failed",
                        error=e,
                    )
                except Exception as fin_err:
                    logger.error(
                        f"Failed to finalize errored message: {fin_err}",
                        exc_info=True,
                    )
            # A failed turn is still a chat turn: log it as one (level
            # ``error``), with its trace link, instead of leaving only the
            # agent's system error row.
            self._persist_turn_log(
                decoded_token=decoded_token,
                user_api_key=user_api_key,
                agent_id=agent_id,
                question=question,
                response=response_full,
                sources=source_log_docs,
                tool_calls=getattr(agent, "tool_calls", tool_calls) or tool_calls,
                attachment_ids=attachment_ids,
                request_id=request_id,
                message_id=reserved_message_id,
                conversation_id=conversation_id,
                passthrough=passthrough,
                error=bounded_error_text(e),
            )
            if recovered is not None or claim_released:
                # A retry can claim the pause even after the failure commits.
                # For retries and interrupted decisions, let the replay watchdog
                # read the current message status instead of ending replay here.
                yield from [*held_events, _unrecorded_error(error_event)]
                return
            # Drain the terminal ``error`` event before sending anything: a
            # client can leave at a yield, and one that reconnects must see it.
            last_events = [*held_events, _emit(error_event)]
            if journal_writer is not None:
                journal_writer.close()
            yield from last_events
            return
        finally:
            # Every exit path — normal, client abort, error — must stop the
            # ticker, or a leaked thread keeps stamping a row nobody owns.
            # Harmless if it ever does leak (``heartbeat_message`` no-ops on
            # terminal rows) but the thread would live until the worker
            # recycles.
            if heartbeat_stop is not None:
                heartbeat_stop.set()
            if reserved_message_id:
                clear_stop(reserved_message_id)
            if started_published:
                publish_user_event(
                    event_user_id,
                    "message.finished",
                    {"conversation_id": str(conversation_id), "message_id": reserved_message_id},
                    scope={"kind": "conversation", "id": str(conversation_id)},
                )
            # The audit trail must survive an aborted or failed turn — a
            # guardrail that fired on a stream the client dropped is exactly
            # the event an operator needs to see.
            flush_guardrails = getattr(agent, "flush_guardrail_audit", None)
            if callable(flush_guardrails):
                try:
                    flush_guardrails(reserved_message_id)
                except Exception:
                    logger.exception("Guardrail audit flush failed")
            # The journal kept the stream as written, and all of it must be there
            # by now (a client can leave at any frame); put back any secret the
            # owner showed the assistant.
            if journal_writer is not None:
                journal_writer.close()
            _seal_exposed_journal(agent, decoded_token, reserved_message_id)

    def _save_pause_state(
        self,
        *,
        agent: Any,
        continuation: Dict[str, Any],
        conversation_id: str,
        decoded_token: Dict[str, Any],
        model_id: Optional[str],
        model_user_id: Optional[str],
        user_api_key: Optional[str],
        agent_id: Optional[str],
        paused_sources: List[Dict[str, Any]],
        reserved_message_id: Optional[str],
        request_id: Optional[str],
        tool_calls: List[Dict[str, Any]],
        passthrough: Optional[Dict[str, Any]] = None,
        prior_turn: Optional[Dict[str, Any]] = None,
        claim: Optional[tuple[str, str]] = None,
    ) -> Optional[str]:
        """Save a paused turn's continuation state so a later request can resume it.

        Args:
            agent: The paused turn's agent.
            continuation: The agent's ``_pending_continuation``.
            conversation_id: The conversation the state belongs to.
            decoded_token: The caller's token; its ``sub`` owns the state.
            model_id: The turn's model.
            model_user_id: The BYOM scope the model was resolved under.
            user_api_key: The agent key the turn ran with, if any.
            agent_id: The agent the turn runs.
            paused_sources: The turn's sources so far, in full.
            reserved_message_id: The turn's message row the resume finalizes;
                None when there is none to finalize (the resume then appends
                its answer).
            request_id: The turn's request id.
            tool_calls: Every call of the turn so far.
            passthrough: The request's stored passthrough values; the resume
                logs the turn with them.
            prior_turn: The turn's ``response``, ``thought`` and ``segments``
                so far; the resume finalizes its row with them first.
            claim: The claim on the pause this turn resumed, which the new one replaces only while it is held.

        Returns:
            The stored deadline on success, otherwise None.

        Raises:
            ContinuationNotPendingError: Another request has the turn by now.
        """
        from docsgpt.agents import chat_pause

        tool_executor = getattr(agent, "tool_executor", None)
        try:
            saved_tools, pause_context = chat_pause.snapshot(tool_executor, continuation)
            return ContinuationService().save_state(
                conversation_id=str(conversation_id),
                user=(decoded_token or {}).get("sub", "local"),
                messages=continuation["messages"],
                pending_tool_calls=continuation["pending_tool_calls"],
                tools_dict=saved_tools,
                tool_schemas=getattr(agent, "tools", []),
                agent_config={
                    "model_id": model_id or self.default_model_id,
                    # BYOM scope; without it resume falls
                    # back to caller's layer.
                    "model_user_id": model_user_id,
                    "llm_name": getattr(agent, "llm_name", settings.LLM_PROVIDER),
                    "chat_pause": pause_context,
                    # An API-key caller stays one after a
                    # resume (owner-account write rules).
                    "external_api_caller": getattr(
                        tool_executor, "external_caller", False,
                    ),
                    "public_link_caller": getattr(
                        tool_executor, "public_link_caller", False,
                    ),
                    "api_write_allowlist": sorted(
                        getattr(tool_executor, "api_write_allowlist", set()),
                    ),
                    "agent_id": agent_id,
                    "agent_type": agent.__class__.__name__,
                    "is_v1": getattr(agent, "is_v1", False) is True,
                    # The sources so far, in full and in
                    # citation order: the resumed agent
                    # starts from them, so a hit after the
                    # resume continues their ``[n]`` numbers.
                    "retrieved_docs": paused_sources,
                    "prompt": getattr(agent, "prompt", ""),
                    "json_schema": getattr(agent, "json_schema", None),
                    # Kept with the schema: a resume that sends
                    # no response_format reuses both.
                    "json_schema_strict": getattr(agent, "json_schema_strict", True),
                    "retriever_config": chat_pause.without_credentials(getattr(agent, "retriever_config", None)),
                    # Guardrails must survive the pause: a
                    # resumed turn is still the same turn.
                    "guardrails": (
                        agent.guardrails_config.model_dump(mode="json")
                        if getattr(agent, "guardrails_config", None)
                        else None
                    ),
                    # Reused on resume so the same WAL row
                    # is finalised and request_id stays
                    # consistent across token_usage rows.
                    "reserved_message_id": reserved_message_id,
                    "request_id": request_id,
                    # Every round's calls so far, so the message
                    # the resumed turn finalizes keeps them all.
                    "prior_tool_calls": json.loads(json.dumps(tool_calls or [], default=str)),
                    # The text and reasoning streamed so far, and their order with
                    # the calls: the resumed turn's row starts from them.
                    "prior_turn": json.loads(json.dumps(prior_turn, default=str)) if prior_turn else None,
                    "passthrough": passthrough,
                    # The turn's files (so ``F`` refs still
                    # resolve), its compression point and
                    # backup models.
                    **_paused_turn_state(agent),
                    # Persisted in agent_config (rather than
                    # a new column) so resume rebuilds the
                    # paused assistant message with the
                    # reasoning DeepSeek thinking mode
                    # requires on the follow-up turn.
                    "reasoning_content": continuation.get(
                        "reasoning_content", ""
                    ),
                    # OpenAI Responses continuity. This contains
                    # only upstream ids and encrypted reasoning
                    # blobs, never plaintext chain-of-thought.
                    "responses_state": (
                        agent.llm.export_responses_state()
                        if callable(
                            getattr(
                                agent.llm,
                                "export_responses_state",
                                None,
                            )
                        )
                        else None
                    ),
                },
                client_tools=getattr(
                    tool_executor, "client_tools", None
                ),
                **({"claim": claim} if claim else {}),
            )
        except ContinuationNotPendingError:
            raise
        except Exception as e:
            logger.error(
                f"Failed to save continuation state: {str(e)}",
                exc_info=True,
            )
            return None

    def _finalize_stateless_tool_pause(
        self,
        *,
        continuation: Optional[Dict[str, Any]],
        reserved_message_id: Optional[str],
        conversation_id: Optional[str],
        question: str,
        response_full: str,
        thought: str,
        source_log_docs: List[Dict[str, Any]],
        tool_calls: List[Dict[str, Any]],
        query_metadata: Dict[str, Any],
        model_id: Optional[str],
        should_persist: bool,
        emit: Any,
        claim: Optional[tuple[str, str]] = None,
    ) -> Generator[str, None, None]:
        """Finalize a client-tool pause as ``complete`` for the ``/v1`` path.

        Used only when ``complete_stream`` runs with
        ``finalize_tool_pause_as_complete=True`` (the OpenAI-compatible
        ``/v1/chat/completions`` endpoint). Records the emitted/pending
        ``tool_calls`` on the reserved row and flips it to ``complete`` so the
        reconciler never sweeps it, then yields the terminal ``id``/``end``
        events. The caller has saved the turn's ``pending_tool_state`` (with
        no reserved row) for a client that resumes with the conversation id;
        an OpenAI client that re-POSTs the full history instead resumes
        statelessly.

        Args:
            continuation: The agent's ``_pending_continuation`` (may be None).
            reserved_message_id: WAL placeholder row id, if one was reserved.
            conversation_id: The conversation id to surface to the client.
            question: The user's question for this turn.
            response_full: Any assistant text produced before the pause.
            thought: Reasoning tokens produced before the pause.
            source_log_docs: Retrieval sources gathered before the pause.
            tool_calls: Tool-call events emitted during this turn.
            query_metadata: Accumulated stream metadata.
            model_id: Model id used for the request.
            should_persist: Whether persistence is enabled for this request.
            emit: The stream's ``_emit`` callable for SSE framing/journaling.
            claim: The claim on the pause this turn resumed, when it could not be given up: the row is
                finalized only while it is held.

        Yields:
            The terminal ``id`` and ``end`` SSE event strings.
        """
        # Prefer the structured pending tool calls (carry call_id / name /
        # arguments) so the persisted row is a coherent record of what the
        # client was asked to execute; fall back to whatever ``tool_calls``
        # events were emitted.
        pending_tool_calls = (
            continuation.get("pending_tool_calls") if continuation else None
        )
        tool_calls_to_persist = pending_tool_calls or tool_calls or []

        if should_persist and reserved_message_id is not None:
            try:
                self.conversation_service.finalize_message(
                    reserved_message_id,
                    response_full,
                    thought=thought,
                    sources=source_log_docs,
                    tool_calls=tool_calls_to_persist,
                    model_id=model_id or self.default_model_id,
                    metadata=query_metadata if query_metadata else None,
                    status="complete",
                    **({"claim": claim} if claim else {}),
                )
            except Exception as e:
                logger.error(
                    f"Failed to finalize stateless tool pause as complete "
                    f"for message_id={reserved_message_id}: {e}",
                    exc_info=True,
                )
        # When there is no reserved row (stateless OpenAI round with no
        # conversation_id — the translator sets persist=false), there is
        # nothing durable to finalize and nothing stranded: just end cleanly
        # without writing an empty-prompt orphan conversation.

        yield emit({"type": "id", "id": str(conversation_id)})
        yield emit({"type": "end"})

    def process_response_stream(self, stream) -> Dict[str, Any]:
        """Process the stream response for non-streaming endpoint.

        Returns:
            Dict with keys: conversation_id, answer, sources, tool_calls,
            thought, error, and optional extra, artifacts (the turn's
            artifacts) and attachments (the conversation's files and their
            refs), as the ``end`` event lists them.
        """
        conversation_id = ""
        response_full = ""
        source_log_docs = []
        tool_calls = []
        thought = ""
        stream_ended = False
        is_structured = False
        schema_info = None
        pending_tool_calls = None
        artifacts: List[Dict[str, Any]] = []
        attachments: List[Dict[str, Any]] = []
        # The request a workflow run stopped at, if it did.
        waiting: Optional[Dict[str, Any]] = None

        for line in stream:
            try:
                # Each chunk may carry an ``id: <seq>`` header before
                # the ``data:`` line. Pull just the ``data:`` body so
                # the JSON decode doesn't choke on the SSE framing.
                event_data = ""
                for raw in line.split("\n"):
                    if raw.startswith("data:"):
                        event_data = raw[len("data:") :].lstrip()
                        break
                if not event_data:
                    continue
                event = json.loads(event_data)
                # The ``message_id`` event is informational for the
                # streaming consumer and has no synchronous-API field;
                # skip it so the type-switch below doesn't KeyError.
                if event.get("type") == "message_id":
                    continue

                if event["type"] == "id":
                    conversation_id = event["id"]
                elif event["type"] == "answer":
                    response_full += event["answer"]
                elif event["type"] == "structured_answer":
                    response_full = event["answer"]
                    is_structured = True
                    schema_info = event.get("schema")
                elif event["type"] == "source":
                    source_log_docs = event["source"]
                elif event["type"] == "tool_calls":
                    tool_calls = event["tool_calls"]
                elif event["type"] == "tool_calls_pending":
                    pending_tool_calls = event.get("data", {}).get(
                        "pending_tool_calls", []
                    )
                elif event["type"] == "thought":
                    thought += event["thought"]
                elif event["type"] == "person_request":
                    from docsgpt.person_requests.chat import waiting_view

                    waiting = waiting_view(event.get("request"))
                elif event["type"] == "error":
                    logger.error(f"Error from stream: {event['error']}")
                    return {
                        "conversation_id": None,
                        "answer": None,
                        "sources": None,
                        "tool_calls": None,
                        "thought": None,
                        "error": event["error"],
                        "error_code": event.get("code"),
                        "error_params": event.get("params"),
                    }
                elif event["type"] == "end":
                    stream_ended = True
                    artifacts = event.get("artifacts") or []
                    attachments = event.get("attachments") or []
            except (json.JSONDecodeError, KeyError) as e:
                logger.warning(f"Error parsing stream event: {e}, line: {line}")
                continue
        if not stream_ended:
            logger.error("Stream ended unexpectedly without an 'end' event.")
            return {
                "conversation_id": None,
                "answer": None,
                "sources": None,
                "tool_calls": None,
                "thought": None,
                "error": "Stream ended unexpectedly",
            }

        result: Dict[str, Any] = {
            "conversation_id": conversation_id,
            "answer": response_full,
            "sources": source_log_docs,
            "tool_calls": tool_calls,
            "thought": thought,
            "error": None,
        }
        if artifacts:
            result["artifacts"] = artifacts
        if attachments:
            result["attachments"] = attachments

        if pending_tool_calls is not None:
            result["extra"] = {"pending_tool_calls": pending_tool_calls}

        if is_structured:
            result["extra"] = {"structured": True, "schema": schema_info}

        if waiting is not None:
            result["extra"] = {**(result.get("extra") or {}), "waiting": waiting}

        return result

    def error_stream_generate(self, err_response: str, code: Optional[str] = None):
        """One SSE ``error`` event, for a request refused before its stream began.

        Args:
            err_response: The message.
            code: A stable code the client can act on, when there is one.

        Yields:
            The event.
        """
        payload: Dict[str, Any] = {"type": "error", "error": err_response}
        if code:
            payload["code"] = code
        yield f"data: {sse_json(payload)}\n\n"

    def curated_error_stream_generate(self, error: BaseException):
        """One SSE ``error`` event with the curated message, code and params.

        Args:
            error: What failed the turn before its stream began.

        Yields:
            The event, worded as :func:`user_facing_error` words it.
        """
        public = user_facing_error(error)
        payload: Dict[str, Any] = {"type": "error", "error": public.message, "code": public.code}
        if public.params:
            payload["params"] = public.params
        yield f"data: {sse_json(payload)}\n\n"

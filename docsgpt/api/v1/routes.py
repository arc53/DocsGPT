"""Standard chat completions API routes.

Exposes ``/v1/chat/completions`` and ``/v1/models`` endpoints that
follow the widely-adopted chat completions protocol so external tools
(opencode, continue, etc.) can connect to DocsGPT agents.
"""

import json
import logging
import threading
import time
import traceback
import uuid
from datetime import datetime
from typing import Any, Dict, Generator, List, Optional

from flask import Blueprint, current_app, jsonify, make_response, request, Response

from docsgpt.api.answer.routes.base import (
    BaseAnswerResource,
    UsageReads,
    UsageRefused,
    _publisher_pays,
    _run_billing,
)
from docsgpt.api.answer.services.persistence_policy import resolve_persistence
from docsgpt.api.answer.services.continuation_service import (
    NOT_PENDING_CODE,
    NOT_PENDING_MESSAGE,
    ContinuationNotPendingError,
    ContinuationService,
    InvalidToolActionsError,
    RESUME_IN_PROGRESS_MESSAGE,
    ResumeInProgressError,
    ResumeModelUnavailableError,
    answered_call_ids,
)
from docsgpt import tracing
from docsgpt.api.answer.services.stream_processor import (
    ChatWorkspaceError,
    StreamProcessor,
    flush_trace_after_request,
)
from docsgpt.agents.context_overflow import ContextOverflowError
from docsgpt.api.owner_pause import AgentPausedError, outside_access_refusal
from docsgpt.api.user.sharing.snapshot import key_may_use_conversation
from docsgpt.api.v1 import idempotency as v1_idempotency
from docsgpt.api.v1.attachments import NOT_STORED, InlineIngest, start_inline_files
from docsgpt.api.v1.session_store import (
    V1Session,
    delete_conversation,
    identify_session,
    load_conversation,
    save_conversation,
)
from docsgpt.api.v1.translator import (
    StreamTranslationState,
    apply_converted_files,
    make_usage_chunk,
    model_chunks,
    translate_request,
    translate_response,
    translate_stream_event,
)
from docsgpt.storage.db import request_memo
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.conversations import ConversationsRepository
from docsgpt.error import CONTEXT_LENGTH_EXCEEDED, bounded_error_text, user_facing_error
from docsgpt.llm.llm_creator import ModelNotAvailableError
from docsgpt.storage.db.session import db_readonly
from docsgpt.streaming.sse_keepalive import with_sse_keepalive

logger = logging.getLogger(__name__)

# One text for a chat that doesn't exist and one the key may not continue, so
# the answer never tells a key holder which it was.
_CONVERSATION_NOT_FOUND_MESSAGE = "Conversation not found for the authenticated agent."

v1_bp = Blueprint("v1", __name__, url_prefix="/v1")

# ``docsgpt.attachments_mode``: ``auto`` plans what fits into the prompt (the
# default); ``reference`` keeps the files out of it for the tools to work on.
ATTACHMENTS_MODES = ("auto", "reference")

_DONE_FRAME = "data: [DONE]\n\n"


def _extract_bearer_token() -> Optional[str]:
    """Extract API key from Authorization: Bearer header."""
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[7:].strip()
    return None


def _lookup_agent(api_key: str) -> Optional[Dict]:
    """Look up the agent document for this API key."""
    try:
        with db_readonly() as conn:
            return AgentsRepository(conn).find_by_key(api_key)
    except Exception:
        logger.warning("Failed to look up agent for API key", exc_info=True)
        return None


def _check_outside_access(agent: Dict) -> tuple[bool, Optional[AgentPausedError]]:
    """Check whether the key's agent accepts outside traffic.

    Args:
        agent: The agent the key resolved to.

    Returns:
        Whether the check succeeded and any refusal. A normal run repeats
        the check in the processor. Early replay must repeat it itself.
    """
    try:
        with db_readonly() as conn:
            return True, outside_access_refusal(conn, agent)
    except Exception:
        logger.warning("Failed to read the agent owner's account state", exc_info=True)
        return False, None


def _paused_response(paused: AgentPausedError) -> Response:
    """Return the public refusal without disclosing any account details."""
    return make_response(
        jsonify({"error": {"message": paused.message, "type": "permission_error", "code": paused.code}}),
        403,
    )


def _retry_response(message: str) -> Response:
    """Report a temporary failure without caching an incomplete turn."""
    return make_response(jsonify({"error": {"message": message, "type": "server_error"}}), 503)


def _checked_replay(agent: Dict, access_checked: bool, response: Response) -> Response:
    """Repeat the policy read a normal processor would make before releasing a cached answer."""
    checked, refusal = _check_outside_access(agent)
    if refusal is not None:
        return _paused_response(refusal)
    if not access_checked or not checked:
        return _retry_response("Could not verify agent access. Please retry.")
    return response


def _get_model_name(agent: Optional[Dict], api_key: str) -> str:
    """Return agent name for display as model name."""
    if agent:
        return agent.get("name", api_key)
    return api_key


def _internal_server_error() -> Response:
    """Keep setup failures in the same JSON envelope as generation failures."""
    return make_response(jsonify({"error": {"message": "Internal server error", "type": "server_error"}}), 500)


def _invalid_request(message: str, code: Optional[str] = None) -> Response:
    """Return an OpenAI-shaped invalid-request response."""
    return make_response(
        jsonify({
            "error": {
                "message": message,
                "type": "invalid_request_error",
                **({"code": code} if code else {}),
            }
        }),
        400,
    )


def _context_length_error(message: str) -> Dict[str, Any]:
    """The OpenAI error object for a request that does not fit the model."""
    return {
        "error": {
            "message": message,
            "type": "invalid_request_error",
            "param": "messages",
            "code": CONTEXT_LENGTH_EXCEEDED,
        }
    }


def _context_length_response(error: BaseException) -> Response:
    """HTTP 400 ``context_length_exceeded``, as OpenAI answers an oversized request."""
    message = user_facing_error(error, surface="v1").message
    return make_response(jsonify(_context_length_error(message)), 400)


def _inline_file_billing(
    decoded_token: Dict[str, Any], agent_id: Optional[str], api_key: Optional[str],
) -> Optional[Dict[str, Any]]:
    """The billing this request's stream will open, for the parses of its inline files.

    Resolved the way the stream resolves its own (``_run_billing``): the same
    payer, run kind and workspace, so OCR of a file counts toward the same
    budget as the chat it came with.

    Args:
        decoded_token: The request's identity (the agent's owner).
        agent_id: The agent the request runs.
        api_key: The agent key it came with.

    Returns:
        ``{payer, kind, team_id}``, or None when it could not be read (the
        parse task then finds the agent's payer itself). The route adds the
        turn's ``request_id``.
    """
    try:
        payer, run_kind, team_id = _run_billing(
            # A key holder is outside traffic, as in ``_serve``.
            outside=_publisher_pays(True, decoded_token), decoded_token=decoded_token, team_id=None,
            agent_id=agent_id, user_api_key=api_key,
        )
    except Exception as exc:
        logger.warning("Could not resolve who pays for the request's inline files: %s", bounded_error_text(exc))
        return None
    return {"payer": payer, "kind": run_kind, "team_id": team_id}


def _start_inline_files(
    internal_data: Dict[str, Any], user: str, agent_id: Optional[str] = None,
    billing: Optional[Dict[str, Any]] = None, *, require_lookup: bool = False,
) -> Optional[InlineIngest]:
    """Reuse, store and queue the request's inline files as ``user``'s attachments.

    The quick part only: parses run on the worker and are awaited by
    :func:`_finish_inline_files`. Never fails the request.

    Args:
        internal_data: The translated request; its ``inline_files`` are taken.
        user: The owner of the rows.
        agent_id: The agent the request runs, whose payer any OCR of the files bills.
        billing: The billing the request's stream opens (:func:`_inline_file_billing`).
        require_lookup: Avoid writing if both replay and attachment reads failed.

    Returns:
        The ingest, or None when the request sent no inline files.
    """
    files = internal_data.pop("inline_files", None)
    if not files:
        return None
    try:
        return start_inline_files(files, user, agent_id, billing, require_lookup=require_lookup)
    except Exception as exc:
        logger.warning("Could not store the request's inline files: %s", bounded_error_text(exc))
        return InlineIngest(files=list(files), skipped={f.content_hash: NOT_STORED for f in files})


def _finish_inline_files(internal_data: Dict[str, Any], ingest: Optional[InlineIngest]) -> None:
    """Wait for the parses and point the request at the attachment rows.

    The parts that became attachment rows leave the request the agent sees,
    and so do the parts of files known to be unreadable; the rest stay as
    sent. Every file left out is named, with the reason, in the turn's
    manifest. Never fails the request.

    Args:
        internal_data: The translated request; edited in place.
        ingest: What :func:`_start_inline_files` returned.
    """
    if ingest is None:
        return
    try:
        converted = ingest.wait()
    except Exception as exc:
        logger.warning("Could not wait for the request's inline files: %s", bounded_error_text(exc))
        converted = dict(ingest.converted)
    apply_converted_files(internal_data, ingest.files, converted, ingest.skipped)


def _error_frames(response: Response) -> Generator[str, None, None]:
    """An error response as the last frames of an SSE stream."""
    body = response.get_json(silent=True) if response.is_json else None
    if not isinstance(body, dict) or "error" not in body:
        body = {"error": {"message": "Internal server error", "type": "server_error"}}
    yield f"data: {json.dumps(body)}\n\n"
    yield _DONE_FRAME


def _stream_after_parsing(
    app: Any,
    ingest: InlineIngest,
    internal_data: Dict[str, Any],
    processor: StreamProcessor,
    serve: Any,
    error_response: Any,
) -> Generator[str, None, None]:
    """Wait for the request's parses inside the stream, then run it.

    The route returns this stream at once, wrapped in SSE keepalives, so a
    proxy in front (Cloudflare cuts a silent response at 100 s) sees bytes
    while the worker parses. A refusal that would have been an HTTP error
    before the stream started becomes its last frame, then ``[DONE]``.

    Args:
        app: The Flask app; its context is pushed here.
        ingest: The request's started ingest.
        internal_data: The translated request.
        processor: The request's processor (its trace is handed off).
        serve: Runs the request; returns the response the route would have.
        error_response: Maps an exception to the route's error response.

    Yields:
        SSE frames.
    """
    # The first bytes go out now: the client and any proxy see a live stream.
    yield ": parsing attached files\n\n"
    with app.app_context():
        try:
            _finish_inline_files(internal_data, ingest)
            response = serve(processor, keepalive=False)
        except Exception as exc:
            response = error_response(exc)
        if response.mimetype == "text/event-stream":
            yield from response.response
            return
        # Refused before streaming: the stream never wrote the trace.
        processor._trace_handed_off = False
        processor.flush_unclaimed_trace()
        yield from _error_frames(response)


def _validate_request_options(data: Dict[str, Any], agent: Dict[str, Any]) -> Optional[Response]:
    """Reject unsupported options instead of silently changing semantics."""
    # The API key, not the OpenAI ``model`` placeholder, selects the agent.
    # Keep accepting arbitrary model strings as documented for compatibility
    # with clients that require a locally configured model alias.
    if data.get("n") not in (None, 1):
        return _invalid_request("DocsGPT currently supports only n=1.")
    if data.get("logprobs") not in (None, False):
        return _invalid_request("logprobs is not supported by this endpoint.")
    stream_options = data.get("stream_options")
    if stream_options is not None and not isinstance(stream_options, dict):
        return _invalid_request("stream_options must be an object.")
    docsgpt = data.get("docsgpt")
    mode = docsgpt.get("attachments_mode") if isinstance(docsgpt, dict) else None
    if mode is not None and mode not in ATTACHMENTS_MODES:
        return _invalid_request(
            f"docsgpt.attachments_mode must be one of {', '.join(ATTACHMENTS_MODES)}.",
            code="invalid_attachments_mode",
        )
    return None


def _conversation_belongs_to_agent(
    conversation_id: str, user_id: str, agent_id: str, api_key: str
) -> bool:
    """Return whether a conversation is accessible, bound to this agent and one its key may continue."""
    if not conversation_id or not user_id or not agent_id:
        return False
    try:
        with db_readonly() as conn:
            conversation = ConversationsRepository(conn).get_any(
                str(conversation_id), str(user_id)
            )
            return key_may_use_conversation(conn, conversation, api_key, agent_id)
    except Exception:
        logger.warning("Failed to authorize v1 conversation", exc_info=True)
        return False


def _response_usage(agent: Any) -> Dict[str, Any]:
    """Return the turn's cumulative usage in Chat Completions shape.

    Reads the per-instance accumulator so multi-round tool turns report
    the sum of every LLM call, matching what ``token_usage`` rows bill;
    the accumulator carries provider-exact counts whenever the upstream
    reported them (see ``_prefer_provider_usage``), including
    ``prompt_tokens_details.cached_tokens`` and ``cache_write_tokens``.
    A workflow agent's own ``token_usage`` is preferred: it adds every agent
    node's LLM to its own, which ``agent.llm`` alone would miss.
    """
    tokens = getattr(agent, "token_usage", None)
    if not isinstance(tokens, dict):
        tokens = getattr(getattr(agent, "llm", None), "token_usage", {}) or {}
    prompt = int(tokens.get("prompt_tokens", 0) or 0)
    completion = int(tokens.get("generated_tokens", 0) or 0)
    usage: Dict[str, Any] = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }
    # The prompt-cache bins, when the provider reported them: how much of
    # ``prompt_tokens`` was read from the cache, and written to it.
    details = {
        key: int(tokens[key])
        for key in ("cached_tokens", "cache_write_tokens")
        if tokens.get(key) is not None
    }
    if details:
        usage["prompt_tokens_details"] = details
    return usage


def _answered_by(agent: Any) -> List[Dict[str, Any]]:
    """The models that have answered this turn so far (``BaseLLM.answered_by``)."""
    entries = getattr(getattr(agent, "llm", None), "answered_by", None)
    return [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []


def _response_finish_reason(agent: Any) -> str:
    """Return the upstream terminal reason understood by Chat Completions."""
    reason = getattr(getattr(agent, "llm", None), "_last_finish_reason", None)
    return reason if reason in {"stop", "length"} else "stop"


class _V1AnswerHelper(BaseAnswerResource):
    """Thin wrapper to access complete_stream / process_response_stream."""

    def check_usage(
        self,
        agent_config: Dict,
        decoded_token: Optional[Dict] = None,
        agent_id: Optional[str] = None,
        *,
        reads: Optional[UsageReads] = None,
    ) -> Optional[Response]:
        """``BaseAnswerResource.check_usage``, with a paused agent's refusal in the ``/v1`` error shape.

        Args:
            agent_config: The run's agent config.
            decoded_token: The run's identity.
            agent_id: The agent the request runs through.
            reads: Filled with what the check read, for the turn's billing to reuse.

        Returns:
            None, or the refusal.
        """
        refusal = super().check_usage(agent_config, decoded_token, agent_id=agent_id, reads=reads)
        return _openai_pause(refusal) if refusal is not None else None


def _openai_pause(response: Response) -> Response:
    """A paused agent's refusal (``agent_paused``, ``no_payer``) in the OpenAI error shape other ``/v1`` errors use.

    The status and the ``Retry-After`` / ``x-should-retry`` headers are kept;
    any other refusal is returned as it is.

    Args:
        response: ``check_usage``'s refusal.

    Returns:
        The refusal to send.
    """
    from docsgpt.api.owner_pause import PAUSED_CODE
    from docsgpt.quotas.payer import NO_PAYER_CODE

    body = response.get_json(silent=True)
    if not isinstance(body, dict) or body.get("code") not in (PAUSED_CODE, NO_PAYER_CODE):
        return response
    kind = "rate_limit_error" if response.status_code == 429 else "permission_error"
    reshaped = make_response(
        jsonify({"error": {"message": body.get("message"), "type": kind, "code": body["code"]}}),
        response.status_code,
    )
    for header in ("Retry-After", "x-should-retry"):
        if header in response.headers:
            reshaped.headers[header] = response.headers[header]
    return reshaped


@v1_bp.route("/chat/completions", methods=["POST"])
def chat_completions():
    """Handle POST /v1/chat/completions."""
    api_key = _extract_bearer_token()
    if not api_key:
        return make_response(
            jsonify({"error": {"message": "Missing Authorization header", "type": "auth_error"}}),
            401,
        )

    data = request.get_json()
    if not data or not data.get("messages"):
        return make_response(
            jsonify({"error": {"message": "messages field is required", "type": "invalid_request"}}),
            400,
        )

    is_stream = data.get("stream", False)
    agent_doc = _lookup_agent(api_key)
    if not agent_doc:
        return make_response(
            jsonify({"error": {"message": "Invalid API key", "type": "auth_error"}}),
            401,
        )
    access_checked, paused = _check_outside_access(agent_doc)
    if paused is not None:
        return _paused_response(paused)
    options_error = _validate_request_options(data, agent_doc)
    if options_error is not None:
        return options_error
    model_name = _get_model_name(agent_doc, api_key)

    # ---- Layer-1 idempotency (opt-in, non-streaming only) ----
    # An ``Idempotency-Key`` header makes a retried non-streaming request
    # return the stored first response instead of re-running the agent
    # (restoring the guard lost when the v1 tool round dropped the native
    # ``resume_from_tool_actions`` / ``mark_resuming`` path → would otherwise
    # duplicate the answer row and double-bill tokens). Streaming replay is
    # intentionally NOT supported (see the ``is_stream`` branch below), so we
    # only resolve a key for non-streaming requests. No header → byte-for-byte
    # today's behavior.
    idem_key: Optional[str] = None
    if not is_stream:
        raw_key, key_error = v1_idempotency.read_idempotency_key()
        if key_error is not None:
            return key_error
        # Scope per tenant: ``{agent_id}:{key}`` so two agents using the same
        # key value never collide. Fall back to api_key scoping when the agent
        # has no resolvable id (idempotency still keyed, just per api_key).
        agent_scope = None
        if agent_doc is not None:
            agent_scope = str(agent_doc.get("id") or agent_doc.get("_id") or "") or None
        idem_key = v1_idempotency.scoped_key(raw_key, agent_scope or api_key)

    try:
        internal_data = translate_request(data, api_key)
    except Exception as e:
        logger.error(f"/v1/chat/completions translate error: {e}", exc_info=True)
        return make_response(
            jsonify({"error": {"message": "Failed to process request", "type": "invalid_request"}}),
            400,
        )

    agent_id_value = str(agent_doc.get("id") or agent_doc.get("_id") or "")
    client_session = identify_session(request.headers, data, agent_id_value)
    explicit_conversation = (
        request.headers.get("X-DocsGPT-Conversation-ID")
        or internal_data.get("conversation_id")
    )
    conversation_from_session = False
    if explicit_conversation:
        internal_data["conversation_id"] = explicit_conversation
    elif not internal_data.get("conversation_id"):
        correlated_conversation = load_conversation(client_session)
        if correlated_conversation:
            internal_data["conversation_id"] = correlated_conversation
            conversation_from_session = True

    # Link decoded_token to the agent's owner so continuation state,
    # logs, and tool execution use the correct user identity. The PG
    # ``agents`` row exposes the owner via ``user_id`` (``user`` is the
    # legacy Mongo field name kept in ``row_to_dict`` only for the
    # mapping ``id``/``_id``).
    agent_user = (
        (agent_doc.get("user_id") or agent_doc.get("user"))
        if agent_doc else None
    )
    decoded_token = {"sub": agent_user or "api_key_user"}

    conversation_id = internal_data.get("conversation_id")
    if conversation_id and not _conversation_belongs_to_agent(
        str(conversation_id), str(decoded_token["sub"]), agent_id_value, api_key
    ):
        if conversation_from_session:
            # A deleted or reassigned conversation must not poison this client
            # session for the remainder of its Redis TTL. Start a fresh hidden
            # conversation and replace the mapping after the request succeeds.
            delete_conversation(client_session)
            internal_data.pop("conversation_id", None)
        else:
            return _invalid_request(
                _CONVERSATION_NOT_FOUND_MESSAGE, code="conversation_not_found"
            )

    if internal_data.get("tool_actions") and internal_data.get("conversation_id"):
        internal_data["persist"] = True

    # A completed retry should not ingest its files or depend on a second
    # agent build. Tool continuations still need the pause-specific checks
    # in _serve. A miss takes the normal atomic claim immediately before use.
    fingerprint = (
        v1_idempotency.request_fingerprint(data, explicit_conversation, client_session.key if client_session else None)
        if idem_key else None
    )
    replay = None
    replay_lookup_failed = False
    if idem_key and not internal_data.get("tool_actions"):
        try:
            replay = v1_idempotency.replay_completed(idem_key, fingerprint)
        except Exception:
            # The atomic claim can still return the original response.
            logger.warning("Failed to check for a completed v1 chat response", exc_info=True)
            replay_lookup_failed = True
        if replay is not None and not access_checked:
            return _retry_response("Could not verify agent access. Please retry.")

    # Storing inline files and queueing their parses costs storage and worker
    # time, so an exhausted quota refuses the request before either happens.
    # ``_serve`` checks again once the agent is built. The key holder is
    # outside traffic: a refusal says only that the agent is paused, never
    # the payer's numbers.
    if replay is not None or internal_data.get("inline_files"):
        try:
            usage_error = _V1AnswerHelper().check_usage(
                {"user_api_key": api_key, "external_api_caller": True},
                decoded_token,
                agent_id=agent_id_value or None,
            )
        except Exception:
            logger.exception("Failed to check usage for /v1/chat/completions")
            return _internal_server_error()
        if usage_error:
            # Nothing is claimed or stored yet: the idempotency claim is taken in ``_serve``.
            return usage_error
    if replay is not None:
        return _checked_replay(agent_doc, access_checked, replay)

    # Files and images sent inline become the owner's attachment rows, so the
    # attachment planner, manifest and attachments tool handle them. A
    # streamed request waits for the parses inside its stream.
    inline_billing = (
        _inline_file_billing(decoded_token, agent_id_value or None, api_key)
        if internal_data.get("inline_files") else None
    )
    # One request id for the turn and for the parses of its files, made here
    # because the files are queued before the stream exists: the OCR rows of
    # a file are then found by the request that sent it.
    inline_request_id = None
    if inline_billing is not None:
        inline_request_id = str(uuid.uuid4())
        inline_billing["request_id"] = inline_request_id
    ingest = _start_inline_files(
        internal_data, decoded_token["sub"], agent_id_value or None, inline_billing,
        require_lookup=replay_lookup_failed,
    )
    if replay_lookup_failed and ingest is not None and NOT_STORED in ingest.skipped.values():
        # Neither lookup could establish whether these bytes were already
        # ingested. A completed turn can still replay. A new one must retry
        # with its files before setup sees raw parts or caches a partial answer.
        try:
            claimed, replay = v1_idempotency.claim_or_replay(idem_key, fingerprint)
        except Exception:
            logger.warning("Failed to resolve a v1 file retry", exc_info=True)
            return _retry_response("Could not verify file processing. Please retry.")
        if not claimed:
            return _checked_replay(agent_doc, access_checked, replay)
        v1_idempotency.release(idem_key)
        return _retry_response("Could not verify file processing. Please retry.")
    parse_in_stream = bool(is_stream and ingest is not None and ingest.pending)
    if not parse_in_stream:
        _finish_inline_files(internal_data, ingest)

    # Set when a streaming client goes away: an OpenAI-style client cannot
    # rejoin a stream, so the agent stops instead of running on unseen.
    client_gone = threading.Event()

    def _serve(processor: StreamProcessor, keepalive: bool = True) -> Response:
        """Run the request once its files are attachment rows."""
        # Set when this request took the resume claim, so a refusal can release it.
        claimed_conversation_id = None
        helper = _V1AnswerHelper()
        # A built agent's limits are checked as soon as the caller and agent
        # are known, before setup reaches a model.
        processor.setup_gate = helper.setup_gate

        if internal_data.get("tool_actions"):
            conversation_id = internal_data.get("conversation_id")
            pending_state = (
                ContinuationService().claim_state(
                    conversation_id,
                    decoded_token["sub"],
                    call_ids=answered_call_ids(internal_data["tool_actions"]),
                )
                if conversation_id
                else None
            )
            if conversation_id and pending_state:
                (
                    agent,
                    messages,
                    tools_dict,
                    pending_tool_calls,
                    tool_actions,
                    reasoning_content,
                ) = processor.resume_from_tool_actions(
                    internal_data["tool_actions"],
                    conversation_id,
                    claimed_state=pending_state,
                    # Files the client adds with its tool results join the turn.
                    extra_attachment_ids=internal_data.get("attachments") or None,
                )
                processor.conversation_id = conversation_id
                claimed_conversation_id = conversation_id
            else:
                # Compatibility fallback for old/completed conversations and
                # clients that resend the full transcript without resumable
                # server state. StreamProcessor still enforces conversation
                # ownership while loading history.
                (
                    agent,
                    messages,
                    tools_dict,
                    pending_tool_calls,
                    tool_actions,
                    reasoning_content,
                ) = processor.build_continuation_from_messages(
                    internal_data.get("messages", []),
                    internal_data["tool_actions"],
                )
                # A missing/expired durable continuation has no reserved WAL
                # row to finalize, so nothing mid-loop is persisted — but the
                # FINAL turn of this round must still land in the mapped
                # conversation, else a loop whose first resume produces the
                # answer (one pause, then stop — the common single-search
                # shape) persists only the empty tool-call row and the answer
                # is lost upstream. With persist on, the finished answer is
                # APPENDED as a new empty-prompt turn (there is no reserved
                # row to finalize into); that's the accepted shape here. No
                # worthless rows appear along the way: continuation rounds
                # reserve no WAL row and the pause path never appends. Only a
                # round with no mapped conversation at all stays stateless.
                internal_data["persist"] = bool(internal_data.get("conversation_id"))
            continuation = {
                "messages": messages,
                "tools_dict": tools_dict,
                "pending_tool_calls": pending_tool_calls,
                "tool_actions": tool_actions,
                "reasoning_content": reasoning_content,
                # Stateful compatibility resumes must finalize the original
                # WAL placeholder and keep its request attribution. Omitting
                # these made OpenCode rounds append an orphan response while
                # leaving the initial message permanently ``streaming``.
                "reserved_message_id": processor.reserved_message_id,
                "request_id": processor.request_id,
                "prior_tool_calls": getattr(processor, "prior_tool_calls", []),
                "resume_claim": getattr(processor, "resume_claim", None),
                "prior_turn": getattr(processor, "prior_turn", {}),
            }
            question = ""
        else:
            # Normal mode
            question = internal_data.get("question", "")
            agent = processor.build_agent(question)
            continuation = None

        if not processor.decoded_token:
            if claimed_conversation_id:
                processor.release_resume_claim(claimed_conversation_id)
            return make_response(
                jsonify({"error": {"message": "Unauthorized", "type": "auth_error"}}),
                401,
            )
        agent.client_disconnected = client_gone

        if claimed_conversation_id:
            usage_error = helper.check_usage_on_resume(processor, claimed_conversation_id)
        elif processor.setup_gate_passed is not True:
            usage_error = helper.check_usage(
                processor.agent_config, processor.decoded_token, agent_id=processor.agent_id
            )
        else:
            usage_error = None
        if usage_error:
            return usage_error

        # v1 always persists (unless the translator opted out for a stateless
        # tool round) and never lists in the agent owner's sidebar — only the
        # first-party UI opts a conversation into ``visibility: "listed"``.
        should_persist, visibility = resolve_persistence(
            persist_flag=internal_data.get("persist"),
        )
        # Only strip leaked reasoning from content for structured requests -- the
        # only path where models echo reasoning into content -- so legitimate
        # answers that mention the marker text are never corrupted.
        strip_reasoning_leak = bool(
            internal_data.get("json_schema") or internal_data.get("json_object")
        )
        finalize_stateless_tool_pause = bool(
            client_session is None and not internal_data.get("conversation_id")
        )

        if is_stream:
            # Idempotency replay is NOT supported for streaming: there is no
            # safe way to re-emit a recorded SSE stream (and the regression /
            # b2b client is non-streaming), so a streaming request never
            # claims a key. This is a known, accepted limitation.
            # The stream writes the trace once it runs, after this returns.
            processor.handoff_trace()
            frames = request_memo.carry(_stream_response(
                helper,
                question,
                agent,
                processor,
                model_name,
                continuation,
                should_persist,
                visibility,
                strip_reasoning_leak,
                bool((data.get("stream_options") or {}).get("include_usage")),
                client_session,
                finalize_stateless_tool_pause,
                attachment_ids=internal_data.get("attachments") or None,
            ))
            return Response(
                with_sse_keepalive(frames, on_disconnect=client_gone.set) if keepalive else frames,
                mimetype="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",
                },
            )

        # ---- Non-streaming: claim-before-process, then finalize/release ----
        # Claim happens here (after auth + agent resolution + continuation
        # build, immediately before running the agent) so a duplicate retry
        # short-circuits to the cached body / 409 instead of re-running.
        if idem_key:
            claimed = False
            try:
                claimed, replay = v1_idempotency.claim_or_replay(idem_key, fingerprint)
            finally:
                # A replay, a conflict or a failed lookup never starts the turn.
                if not claimed and claimed_conversation_id:
                    processor.release_resume_claim(claimed_conversation_id)
            if not claimed:
                # ``completed`` cache hit, or a 409 for an in-flight same-key
                # request — either way return without re-running the agent.
                # The original request already has its trace; this retry's
                # setup (pre-fetch retrieval) is not a failed run to record.
                tracing.discard(processor.trace)
                return replay

        # Only this block owns the idempotency key. A refusal during
        # setup must leave another request's pending key alone.
        try:
            response = _non_stream_response(
                helper,
                question,
                agent,
                processor,
                model_name,
                continuation,
                should_persist,
                visibility,
                strip_reasoning_leak,
                client_session,
                finalize_stateless_tool_pause,
                attachment_ids=internal_data.get("attachments") or None,
            )
            # Only successful responses are cached. Finalize releases the key on a non-2xx.
            if idem_key:
                v1_idempotency.finalize(idem_key, response, fingerprint)
            return response
        except Exception:
            if idem_key:
                v1_idempotency.release(idem_key)
            raise

    def _error_response(error: BaseException) -> Response:
        """The response for an error raised while setting up or running the request."""
        try:
            raise error
        except UsageRefused as refused:
            # A limit used up, found before setup reached a model; nothing was claimed.
            return refused.response
        except ResumeInProgressError:
            return make_response(
                jsonify({
                    "error": {
                        "message": RESUME_IN_PROGRESS_MESSAGE,
                        "type": "conflict_error",
                        "code": "resume_in_progress",
                    }
                }),
                409,
            )
        except ContinuationNotPendingError:
            # Results for calls whose pause is over (a new turn moved past it,
            # or it expired) while another pause waits: nothing ran.
            return make_response(
                jsonify({
                    "error": {
                        "message": NOT_PENDING_MESSAGE,
                        "type": "conflict_error",
                        "code": NOT_PENDING_CODE,
                    }
                }),
                409,
            )
        except (InvalidToolActionsError, ResumeModelUnavailableError) as e:
            # Nothing ran and the pause still waits. Only send the public reason.
            logger.info("/v1/chat/completions tool actions refused: %s", e.message)
            return _invalid_request(e.message, e.code)
        except ChatWorkspaceError as e:
            # A chat this key may not carry on. Nothing ran.
            unknown_chat = e.code == "conversation_not_found"
            return _invalid_request(_CONVERSATION_NOT_FOUND_MESSAGE if unknown_chat else e.message, e.code)
        except ModelNotAvailableError as e:
            public = user_facing_error(e, surface="v1")
            return _invalid_request(public.message, public.code)
        except ContextOverflowError as e:
            logger.info(f"/v1/chat/completions request does not fit the model: {e}")
            return _context_length_response(e)
        except ValueError as e:
            logger.error(
                f"/v1/chat/completions error: {e} - {traceback.format_exc()}",
                extra={"error": str(e)},
            )
            return make_response(
                jsonify({"error": {"message": "Failed to process request", "type": "invalid_request"}}),
                400,
            )
        except Exception as e:
            logger.error(
                f"/v1/chat/completions error: {e} - {traceback.format_exc()}",
                extra={"error": str(e)},
            )
            return _internal_server_error()

    try:
        # The token is the owner's, so tell the processor the caller is a key
        # holder: their writes on the owner's accounts need the allowlist.
        processor = StreamProcessor(internal_data, decoded_token, trace_source="v1", external_caller=True)
        if inline_request_id:
            # A resumed run takes its own id back in setup; a new one keeps this.
            processor.request_id = inline_request_id
        flush_trace_after_request(processor)
        if parse_in_stream:
            # The stream writes the trace, or flushes it on a refusal.
            processor.handoff_trace()
            return Response(
                with_sse_keepalive(
                    request_memo.carry(_stream_after_parsing(
                        current_app._get_current_object(),
                        ingest,
                        internal_data,
                        processor,
                        _serve,
                        _error_response,
                    )),
                    on_disconnect=client_gone.set,
                ),
                mimetype="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",
                },
            )
        return _serve(processor)
    except Exception as e:
        return _error_response(e)


def _stream_response(
    helper: _V1AnswerHelper,
    question: str,
    agent: Any,
    processor: StreamProcessor,
    model_name: str,
    continuation: Optional[Dict],
    should_persist: bool,
    visibility: str,
    strip_reasoning_leak: bool = False,
    include_usage: bool = False,
    client_session: Optional[V1Session] = None,
    finalize_stateless_tool_pause: bool = False,
    attachment_ids: Optional[List[str]] = None,
) -> Generator[str, None, None]:
    """Generate translated SSE chunks for streaming response."""
    completion_id = f"chatcmpl-{int(time.time())}"

    internal_stream = helper.complete_stream(
        question=question,
        agent=agent,
        conversation_id=processor.conversation_id,
        user_api_key=processor.agent_config.get("user_api_key"),
        decoded_token=processor.decoded_token,
        agent_id=processor.agent_id,
        model_id=processor.model_id,
        model_user_id=processor.model_user_id,
        should_persist=should_persist,
        visibility=visibility,
        attachment_ids=attachment_ids,
        _continuation=continuation,
        finalize_tool_pause_as_complete=finalize_stateless_tool_pause,
        request_id=processor.request_id,
        trace=getattr(processor, "trace", None),
        passthrough=processor.passthrough,
    )

    translation_state = StreamTranslationState()
    # Answering-model entries already named in a ``docsgpt`` frame.
    models_reported = 0

    for line in internal_stream:
        if not line.strip():
            continue
        # ``complete_stream`` prefixes each frame with ``id: <seq>\n``
        # before the ``data:`` line. Extract just the data line so JSON
        # decode doesn't choke on the SSE framing.
        event_str = ""
        for raw in line.split("\n"):
            if raw.startswith("data:"):
                event_str = raw[len("data:") :].lstrip()
                break
        if not event_str:
            continue
        try:
            event_data = json.loads(event_str)
        except (json.JSONDecodeError, TypeError):
            continue

        # A model call records who answered before its first output reaches
        # this loop, so a change is named ahead of the text it produced.
        answered = _answered_by(agent)
        if len(answered) > models_reported:
            yield from model_chunks(answered[models_reported:], completion_id, model_name)
            models_reported = len(answered)

        # Skip the informational ``message_id`` event — it has no v1 /
        # OpenAI-compatible analog.
        if event_data.get("type") == "message_id":
            continue

        # Update completion_id when we get the conversation id
        if event_data.get("type") == "id":
            conv_id = event_data.get("id", "")
            if conv_id and conv_id != "None":
                completion_id = f"chatcmpl-{conv_id}"
                save_conversation(client_session, conv_id)

        # Translate to standard format
        if event_data.get("type") == "end":
            event_data["finish_reason"] = _response_finish_reason(agent)
        translated = translate_stream_event(
            event_data,
            completion_id,
            model_name,
            strip_reasoning_leak,
            translation_state,
        )
        # As OpenAI does: the usage chunk follows the finish chunk and comes just before [DONE].
        if event_data.get("type") == "end" and include_usage and translated and translated[-1] == _DONE_FRAME:
            translated.insert(-1, make_usage_chunk(completion_id, model_name, _response_usage(agent)))
        for chunk in translated:
            yield chunk


def _non_stream_response(
    helper: _V1AnswerHelper,
    question: str,
    agent: Any,
    processor: StreamProcessor,
    model_name: str,
    continuation: Optional[Dict],
    should_persist: bool,
    visibility: str,
    strip_reasoning_leak: bool = False,
    client_session: Optional[V1Session] = None,
    finalize_stateless_tool_pause: bool = False,
    attachment_ids: Optional[List[str]] = None,
) -> Response:
    """Collect full response and return as single JSON."""
    stream = helper.complete_stream(
        question=question,
        agent=agent,
        conversation_id=processor.conversation_id,
        user_api_key=processor.agent_config.get("user_api_key"),
        decoded_token=processor.decoded_token,
        agent_id=processor.agent_id,
        model_id=processor.model_id,
        model_user_id=processor.model_user_id,
        should_persist=should_persist,
        visibility=visibility,
        attachment_ids=attachment_ids,
        _continuation=continuation,
        finalize_tool_pause_as_complete=finalize_stateless_tool_pause,
        request_id=processor.request_id,
        trace=getattr(processor, "trace", None),
        passthrough=processor.passthrough,
    )

    result = helper.process_response_stream(stream)

    if result["error"] and result.get("error_code") == CONTEXT_LENGTH_EXCEEDED:
        return make_response(jsonify(_context_length_error(result["error"])), 400)
    if result["error"]:
        return make_response(
            jsonify({"error": {"message": result["error"], "type": "server_error"}}),
            500,
        )

    extra = result.get("extra")
    pending = extra.get("pending_tool_calls") if isinstance(extra, dict) else None
    save_conversation(client_session, result.get("conversation_id"))

    response = translate_response(
        conversation_id=result["conversation_id"],
        answer=result["answer"] or "",
        sources=result["sources"],
        tool_calls=result["tool_calls"],
        thought=result["thought"] or "",
        model_name=model_name,
        pending_tool_calls=pending,
        strip_reasoning_leak=strip_reasoning_leak,
        usage=_response_usage(agent),
        finish_reason_override=_response_finish_reason(agent),
        answered_by=_answered_by(agent),
        artifacts=result.get("artifacts"),
        attachments=result.get("attachments"),
        waiting=extra.get("waiting") if isinstance(extra, dict) else None,
    )
    return make_response(jsonify(response), 200)


@v1_bp.route("/models", methods=["GET"])
def list_models():
    """Handle GET /v1/models — return agents as models."""
    api_key = _extract_bearer_token()
    if not api_key:
        return make_response(
            jsonify({"error": {"message": "Missing Authorization header", "type": "auth_error"}}),
            401,
        )

    try:
        with db_readonly() as conn:
            agents_repo = AgentsRepository(conn)
            agent = agents_repo.find_by_key(api_key)
            if not agent:
                return make_response(
                    jsonify({"error": {"message": "Invalid API key", "type": "auth_error"}}),
                    401,
                )

        # Repository rows now go through ``coerce_pg_native`` at SELECT
        # time, so timestamps arrive as ISO 8601 strings. Parse before
        # taking ``.timestamp()``; fall back to ``time.time()`` only when
        # the value is genuinely missing or unparseable.
        created = agent.get("created_at") or agent.get("createdAt")
        if isinstance(created, str):
            try:
                created = datetime.fromisoformat(created)
            except (ValueError, TypeError):
                created = None
        created_ts = (
            int(created.timestamp()) if hasattr(created, "timestamp")
            else int(time.time())
        )
        model_id = str(agent.get("id") or agent.get("_id") or "")
        model = {
            "id": model_id,
            "object": "model",
            "created": created_ts,
            "owned_by": "docsgpt",
            "name": agent.get("name", ""),
            "description": agent.get("description", ""),
        }

        return make_response(
            jsonify({"object": "list", "data": [model]}),
            200,
        )
    except Exception as e:
        logger.error(f"/v1/models error: {e}", exc_info=True)
        return make_response(
            jsonify({"error": {"message": "Internal server error", "type": "server_error"}}),
            500,
        )

import contextlib
import contextvars
import copy
import json
import logging
import queue
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Callable, Dict, Generator, Iterator, List, Optional, TYPE_CHECKING

from celery.exceptions import SoftTimeLimitExceeded
from pydantic import ValidationError

from docsgpt import tracing
from docsgpt.agents.cannot_complete import cannot_complete_reason
from docsgpt.agents.workflows.cel_evaluator import CelEvaluationError, evaluate_cel
from docsgpt.agents.workflows.node_agent import WorkflowNodeAgentFactory
from docsgpt.agents.workflows.retry import (
    INVALID_OUTPUT,
    RETRYABLE_NODE_TYPES,
    TRANSIENT,
    DecisionUnavailableError,
    EmptyCompletionError,
    InvalidNodeOutputError,
    RetryPolicy,
    SandboxInfrastructureError,
    classify_failure,
    is_transport_error,
    resolve_retry_policy,
    retry_after_seconds,
)
from docsgpt.agents.workflows.run_documents import (
    DOCUMENTS_STATE_KEY,
    LINES_INSTRUCTION,
    DocumentsTooLargeError,
    RunDocuments,
    WorkflowDocumentError,
    attachment_text,
    is_inline_text_mime,
    snapshot_documents,
)
from docsgpt.agents.workflows.schemas import (
    AI_DECISION_MAX_BRANCHES,
    AI_DECISION_NO_MATCH,
    LOOP_RESERVED_VARIABLES,
    STREAM_OUTPUT_VALUES,
    AgentNodeConfig,
    AgentType,
    AskPersonNodeConfig,
    CodeNodeConfig,
    ConditionNodeConfig,
    ExecutionStatus,
    LoopItemLog,
    LoopNodeConfig,
    NodeAttemptLog,
    NodeExecutionLog,
    NodeType,
    WorkflowGraph,
    WorkflowNode,
    branch_key,
    parent_id_of,
)
from docsgpt.core.json_schema_utils import (
    JsonSchemaValidationError,
    normalize_json_schema_payload,
)
from docsgpt.activity.flags import stream_cancelled
from docsgpt.agents.context_overflow import is_context_length_error
from docsgpt.core.run_budget import StreamCancelled, is_budget_exhausted, round_seconds_left
from docsgpt.core.settings.agents import WORKFLOW_MAX_VISITS
from docsgpt.error import sanitize_api_error, user_facing_error
from docsgpt.guardrails.runtime import step_config
from docsgpt.llm.llm_creator import ModelNotAvailableError
from docsgpt.templates.namespaces import NamespaceManager
from docsgpt.templates.template_engine import (
    LIMIT_INTEGER,
    LIMIT_OUTPUT,
    LIMIT_SIZE,
    LIMIT_STEPS,
    RenderDiagnosis,
    TemplateEngine,
    TemplateRenderError,
)

try:
    import jsonschema
except ImportError:  # pragma: no cover - optional dependency in some deployments.
    jsonschema = None

if TYPE_CHECKING:
    from docsgpt.agents.base import BaseAgent
logger = logging.getLogger(__name__)

StateValue = Any
WorkflowState = Dict[str, StateValue]
TEMPLATE_RESERVED_NAMESPACES = {"agent", "artifacts", "system", "source", "tools", "passthrough"}

# ``_build_template_context`` fills ``source.*`` with the run's documents unless given a step's own.
_RUN_DOCUMENTS = object()


def _uses_template_syntax(text: Optional[str]) -> bool:
    """Whether a step's system prompt or message is a template, by the rule chat prompts follow (``PromptRenderer``).

    Text without ``{{ }}`` is sent as typed.
    """
    return bool(text) and "{{" in text and "}}" in text


# Run ids become a sandbox-session / kernel-workspace path component; the gateway
# only accepts [A-Za-z0-9_-]+, so any disallowed character is stripped before binding.
_SESSION_ID_RE = re.compile(r"[^A-Za-z0-9_-]+")

# State keys never staged into a code node's ``state.json``. ``chat_history`` is
# the caller's conversation and must not be reachable by owner-authored,
# egress-open sandbox code (see ``_json_safe_state``).
_CODE_STATE_EXCLUDED_KEYS = frozenset({"chat_history"})

# How a finished step's output and state changes reach the stream (a node's
# ``stream_output``): ``summary`` sends them while the event stays under
# WORKFLOW_STREAM_MAX_EVENT_BYTES and a summary past that, ``full`` always
# sends them, ``none`` sends the status only.
_STREAM_OUTPUT_MODES = frozenset(STREAM_OUTPUT_VALUES)
_DEFAULT_STREAM_OUTPUT = "summary"
# Characters of a summarized step's output kept as its preview.
_OUTPUT_PREVIEW_CHARS = 500
# Characters of an over-long node title kept before its error is cut.
_TITLE_KEEP_CHARS = 200
# Free-text fields of a step event, cut before the title when it is too large.
_FREE_TEXT_FIELDS = ("error", "retry_error")
# Worst-case JSON bytes per character (a ``\u00XX`` escape), and room for the
# rest of an ``answer`` event, when cutting a long answer into chunks.
_JSON_BYTES_PER_CHAR = 6
_ANSWER_EVENT_OVERHEAD = 64
# A step the run's task time limit cut off (the run then ends ``timeout``).
_TIMED_OUT_STEP = "This step ran out of time."
_NO_OUTPUT = object()

# Sentinel id stamped on the synthetic text attachment that flags documents a
# node skipped past the per-node blocking-extract cap (callers/tests match on it).
_EXTRACT_TRUNCATION_ID = "workflow-extract-truncated"

_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Error of a loop item stopped because another item failed the loop.
_ITEM_STOPPED_MESSAGE = "Stopped because another item failed."

# The reason in the line that marks a cut item in the answer: its length, and
# the characters that would format it, link it or end the line's italics.
# ``]`` and ``>`` do nothing without the ``[`` or ``<`` before them, and stay as
# they are: the web app reads ``\[ … \]`` as a formula. An address is broken at
# its colon, or a parser that links bare addresses takes in the escapes and the
# closing ``*`` too.
_ITEM_REASON_MAX_CHARS = 300
_MARKDOWN_SPECIAL_RE = re.compile(r"([\\`*_~$\[<]|:(?=//))")

# How often a node waiting to retry checks whether the run was stopped.
_RETRY_POLL_SECONDS = 0.5

# Most characters of a rejected reply's validation error quoted to the next
# attempt; the error can repeat the whole reply.
_RETRY_FEEDBACK_MAX_CHARS = 1000

# The question an AI decision asks when its node sets no instructions of its own.
_DECISION_QUESTION = "Which branch does the text belong on?"
# What the decision model reads for its no-match option, worded like the trained questions' ``other``. Only a model
# without ``fits`` gets the option, or a node with a single branch (a choice needs two options).
_DECISION_NO_MATCH_TEXT = "None of the above."
# Seconds an AI decision waits for the decision model, loading included: a chat run and a scheduled one.
_DECISION_TIMEOUT_SECONDS = 30.0

# Added to a node's prompt when its last reply was rejected as invalid output.
_INVALID_OUTPUT_FEEDBACK = (
    "Your previous reply could not be used: {error}\n"
    "Reply again with only JSON that matches the required schema."
)


class WorkflowLoopError(ValueError):
    """A loop node is misconfigured or one of its items failed; the message is safe to show."""

    def __init__(self, message: str, *, model_params: Optional[Dict[str, Any]] = None) -> None:
        """Keep a failed model step's location for translated chat errors."""
        super().__init__(message)
        self.model_params = model_params


class WorkflowDecisionError(ValueError):
    """An AI decision is misconfigured or the decision model is off; the message is safe to show."""


class WorkflowToolPauseError(ValueError):
    """A step's tool stopped to wait for a person, which a step can't do; the message is safe to show."""


class WorkflowAskPersonError(ValueError):
    """An Ask a Person step could not stop the run to ask; the message is safe to show."""


class WorkflowStepBlockedError(ValueError):
    """A guardrail blocked an agent step; the message is the block message, shown as written."""

    def __init__(self, message: str, guardrail: Optional[Dict[str, Any]]) -> None:
        """Keep what blocked it: chats and unattended runs then drop the text sent before the block."""
        super().__init__(message)
        self.guardrail = guardrail


# What a failed step says about its prompt to chat, the widget, shared links and API callers: one fixed
# sentence per kind of failure, never the error's own text, which can quote a value of the run.
_PROMPT_ERROR_PUBLIC = {
    "syntax": "This step failed because its prompt has a template syntax error.",
    "unknown_filter": "This step failed because its prompt uses a filter that does not exist.",
    "unknown_test": "This step failed because its prompt uses a test that does not exist.",
    "undefined": "This step failed because its prompt references an undefined variable.",
    "security": "This step failed because its prompt tried an access the template sandbox refuses.",
    "limit": "This step failed because its prompt went past a template limit.",
    "other": "This step failed because an expression in its prompt raised an error.",
}
# The detail's wording of each render limit the template engine enforces.
_PROMPT_LIMIT_DETAIL = {
    LIMIT_STEPS: "The prompt took too many steps to render.",
    LIMIT_OUTPUT: "The rendered prompt is too long.",
    LIMIT_INTEGER: "A number in the prompt is too large.",
    LIMIT_SIZE: "A value in the prompt is too large.",
}


def _prompt_error_detail(diagnosis: RenderDiagnosis, step_title: str) -> str:
    """The builder's Preview text for a step prompt that failed to render.

    Every part comes from the template source or from fixed wording: the
    step's title, the line, the kind of failure and a name the source writes
    out. The error's own message is never used; a syntax error's description
    comes from compiling the source again (see ``TemplateEngine.diagnose``).

    Args:
        diagnosis: What the template engine could tell from the source.
        step_title: The step's title, as the step's error names it.

    Returns:
        For example ``"Summarize, prompt line 3. Unknown filter 'summarise'."``
    """
    where = f"{step_title}, prompt line {diagnosis.line}." if diagnosis.line else f"{step_title}, prompt."
    category, name = diagnosis.category, diagnosis.name
    if category == "syntax":
        message = (diagnosis.message or "").strip().rstrip(".")
        what = f"Syntax error: {message}." if message else "Syntax error."
    elif category in ("unknown_filter", "unknown_test", "undefined"):
        noun = {"unknown_filter": "Unknown filter", "unknown_test": "Unknown test", "undefined": "Undefined variable"}
        what = f"{noun[category]} '{name}'." if name else f"{noun[category]}."
    elif category == "security":
        what = "The template sandbox refused an access."
    elif category == "limit":
        what = _PROMPT_LIMIT_DETAIL.get(diagnosis.reason or "", "The prompt went past a template limit.")
    else:
        what = f"An expression raised {diagnosis.error_type}." if diagnosis.error_type else "An expression failed."
    return f"{where} {what}"


class WorkflowPromptError(ValueError):
    """A step's system prompt failed to render.

    ``str()`` gives :attr:`public`, so every place that keeps or shows the
    error as text (the saved step, the run's error, a trace) gets the short
    reason.

    Attributes:
        public: A fixed sentence for the kind of failure, safe for any caller.
        detail: The step, the prompt line, the kind of failure and a name the
            source writes out, for the workflow's author (the builder's
            Preview, the saved step's ``error_detail``). Never holds a value
            of the run or the error's own text.
        prompt_id: The saved prompt that failed, whose text the detail
            describes, so the detail goes only to someone allowed that
            prompt's text; None for the step's own text or a preset.
    """

    def __init__(self, public: str, detail: str, prompt_id: Optional[str] = None):
        """Keep the short reason (the error's text), the detail and the saved prompt, as the class describes."""
        super().__init__(public)
        self.public = public
        self.detail = detail
        self.prompt_id = prompt_id

    @classmethod
    def from_diagnosis(
        cls, diagnosis: RenderDiagnosis, step_title: str, *, prompt_id: Optional[str] = None
    ) -> "WorkflowPromptError":
        """The error for a step whose prompt failed as ``diagnosis`` says.

        Args:
            diagnosis: ``TemplateEngine.diagnose`` of the render error.
            step_title: The step's title.
            prompt_id: The saved prompt that failed, or None.

        Returns:
            The error, with its short reason and its detail.
        """
        public = _PROMPT_ERROR_PUBLIC.get(diagnosis.category, _PROMPT_ERROR_PUBLIC["other"])
        return cls(public, _prompt_error_detail(diagnosis, step_title), prompt_id)


def tool_pause_message(pending_calls: Any) -> str:
    """What to tell the person when a step's tool call waits for someone.

    Args:
        pending_calls: The ``pending_tool_calls`` of a ``tool_calls_pending`` event.

    Returns:
        A sentence that says why the step stopped and what to change.
    """
    calls = [call for call in pending_calls if isinstance(call, dict)] if isinstance(pending_calls, list) else []
    first = calls[0] if calls else {}
    if first.get("connection_required"):
        return (
            "A tool in this step needs its account connected first, and a workflow step can't wait for that. "
            "Connect the account in the tool's settings, then run the workflow again."
        )
    if first.get("pause_type") not in (None, "awaiting_approval"):
        return (
            "A tool in this step needs someone to act in the chat, and a workflow step can't wait for that. "
            "Remove the tool from this step."
        )
    action = str(first.get("action_name") or "").strip()
    subject = f'The "{action}" action' if action else "One of this step's tool actions"
    return (
        f"{subject} asks for approval first, and a workflow step can't wait for approval yet. "
        "Set the action to Allow in the tool's settings, or remove the tool from this step."
    )


class _LoopItemFailed(Exception):
    """A node in a loop item's body failed; carries the message shown for it.

    ``detail`` is set when the node's prompt failed to render: the text the
    builder's Preview shows and the item's saved ``error_detail``;
    ``prompt_id`` names the saved prompt it describes, if any.
    """

    def __init__(
        self, message: str, detail: Optional[str] = None, prompt_id: Optional[str] = None,
        *, model_step: Optional[str] = None, guardrail: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Pass the public failure and any step-specific details to the loop."""
        super().__init__(message)
        self.message = message
        self.detail = detail
        self.prompt_id = prompt_id
        self.model_step = model_step
        self.guardrail = guardrail


class _LoopItemCancelled(Exception):
    """A loop item stopped between nodes because another item failed the loop."""


def _step_error_text(node: WorkflowNode, error: Exception) -> str:
    """Describe a failed step or attempt without exposing a private model ID.

    Args:
        node: The step that failed.
        error: The underlying failure.

    Returns:
        The text to save with the run.
    """
    if isinstance(error, ModelNotAvailableError):
        return (
            f'The model for step "{node.title or node.type.value}" is unavailable. '
            "Open the step in the workflow builder, choose another model and save the workflow."
        )
    if isinstance(error, SoftTimeLimitExceeded):
        return _TIMED_OUT_STEP
    return str(error)


def _is_ai_decision(node: WorkflowNode) -> bool:
    """Whether a node is an If / Else node in ``ai`` mode, which the decision model routes."""
    if node.type != NodeType.CONDITION:
        return False
    config = node.config.get("config", node.config)
    return isinstance(config, dict) and config.get("mode") == "ai"


def _event_bytes(value: Any) -> int:
    """Bytes ``value`` takes as the JSON a stream line carries (the SSE serialization, as UTF-8)."""
    from docsgpt.streaming.event_replay import sse_json

    return len(sse_json(value).encode("utf-8"))


def _stream_output_mode(node: WorkflowNode) -> str:
    """A node's ``stream_output``; an unset or unknown value is ``summary``."""
    config = node.config.get("config", node.config) if isinstance(node.config, dict) else {}
    mode = config.get("stream_output") if isinstance(config, dict) else None
    return mode if mode in _STREAM_OUTPUT_MODES else _DEFAULT_STREAM_OUTPUT


def _failed_item_line(index: int, count: int, reason: str) -> str:
    """The markdown line that marks a loop item whose text was cut by its failure.

    Args:
        index: The item's place in the list, from 0.
        count: How many items the list has.
        reason: The item's public error, shown as plain text on one line.

    Returns:
        The line, in italics.
    """
    text = " ".join(reason.split()) or "An error occurred."
    if len(text) > _ITEM_REASON_MAX_CHARS:
        text = text[: _ITEM_REASON_MAX_CHARS - 1].rstrip() + "…"
    text = _MARKDOWN_SPECIAL_RE.sub(r"\\\1", text)
    return f"*Item {index + 1} of {count} failed: {text}*"


def _answer_chunks(text: str) -> List[str]:
    """``text`` cut into pieces whose ``answer`` events stay under the event limit."""
    from docsgpt.core.settings import settings

    size = max(1, (int(settings.WORKFLOW_STREAM_MAX_EVENT_BYTES) - _ANSWER_EVENT_OVERHEAD) // _JSON_BYTES_PER_CHAR)
    if len(text) <= size:
        return [text]
    return [text[start : start + size] for start in range(0, len(text), size)]


def _shorten_title(event: Dict[str, Any], limit: int) -> None:
    """Cap an over-long node title, in place, when the event is over ``limit``.

    Errors repeat the title ("Title: reason", 'Loop "Title" has …'): the
    leading copy is dropped (the title has its own field) and every other
    copy is capped with it, so the reason keeps its room.
    """
    title = event.get("node_title")
    if _event_bytes(event) <= limit or not isinstance(title, str) or not title:
        return
    for field in _FREE_TEXT_FIELDS:
        text = event.get(field)
        if isinstance(text, str) and text.startswith(f"{title}: "):
            event[field] = text[len(title) + 2 :]
    if len(title) > _TITLE_KEEP_CHARS:
        short = title[:_TITLE_KEEP_CHARS] + "…"
        event["node_title"] = short
        for field in _FREE_TEXT_FIELDS:
            if isinstance(event.get(field), str):
                event[field] = event[field].replace(title, short)


def _shorten_free_text(event: Dict[str, Any], limit: int) -> None:
    """Cut the free text of an event still over ``limit``, in place.

    The errors go first, from their end (their start says what went wrong),
    then the title. The node id identifies the step and is never shortened.
    """
    for field in (*_FREE_TEXT_FIELDS, "node_title"):
        over = _event_bytes(event) - limit
        text = event.get(field)
        if over > 0 and isinstance(text, str) and text:
            # Each dropped character frees at least a byte; "…" takes three.
            event[field] = text[: max(0, len(text) - over - 3)] + "…"


def add_token_usage(total: Dict[str, int], usage: Any) -> None:
    """Add an LLM's ``token_usage`` tally into ``total``, key by key."""
    if not isinstance(usage, dict):
        return
    for key, value in usage.items():
        if isinstance(value, int) and not isinstance(value, bool):
            total[key] = total.get(key, 0) + value


def _fit_text(event: Dict[str, Any]) -> Dict[str, Any]:
    """An event with only text to cut, held to WORKFLOW_STREAM_MAX_EVENT_BYTES."""
    from docsgpt.core.settings import settings

    limit = int(settings.WORKFLOW_STREAM_MAX_EVENT_BYTES)
    _shorten_title(event, limit)
    _shorten_free_text(event, limit)
    return event


class WorkflowEngine:
    MAX_EXECUTION_STEPS = WORKFLOW_MAX_VISITS

    def __init__(
        self,
        graph: WorkflowGraph,
        agent: "BaseAgent",
        workflow_run_id: Optional[str] = None,
    ):
        """Bind the engine to a graph + agent; mint a run id for run-scoped sandbox/artifacts."""
        self.graph = graph
        self.agent = agent
        # The run id scopes the code-node sandbox session and every produced
        # artifact's parent; mint one when the caller has not supplied a
        # pre-created ``workflow_runs`` id so the engine is self-contained.
        self.workflow_run_id: str = workflow_run_id or str(uuid.uuid4())
        # Per-node tool-call summary collected by the node executors and folded
        # into the step log; reset before each node runs.
        self._last_node_tool_calls: List[Dict[str, Any]] = []
        # Set when the run was stopped by ``MAX_EXECUTION_STEPS`` with a node
        # still queued; WorkflowAgent finalizes such a run as failed.
        self.step_limit_reached: bool = False
        # False when no ``workflow_runs`` row backs ``workflow_run_id`` (unsaved /
        # embedded draft), so run-scoped artifacts must NOT be persisted as orphans.
        # Defaults True; WorkflowAgent flips it off on the draft path.
        self.run_persisted: bool = True
        # True only for the workflow builder's Preview, whose caller wrote the
        # graph: a failed step may then name its prompt's line and error.
        # WorkflowAgent sets it on a new Preview run, never on a resume; it is
        # never saved with the run, and loop items inherit it.
        self.show_prompt_detail: bool = False
        # Transient, in-memory ``artifact_id -> text`` for input documents whose text
        # was already extracted when the attachment was stored, so a node reuses it
        # instead of re-parsing (re-OCRing) the same bytes. Deliberately NOT part of
        # ``state``: state is snapshotted into the run row, and the text is large.
        # Populated once per run by ``WorkflowAgent._bridge_attachments``; lifetime is
        # this engine instance, i.e. exactly the run.
        self.preextracted_text: Dict[str, str] = {}
        # The run's line-numbered documents (``file_passing: lines`` and the
        # ``documents`` state key); each is read once per artifact version.
        self._run_documents = RunDocuments(self.workflow_run_id)
        # The list last published as ``state['documents']``, so snapshots can
        # drop its text without touching a ``documents`` the workflow set itself.
        self._documents_value: Optional[List[Dict[str, Any]]] = None
        self.state: WorkflowState = {}
        self.execution_log: List[Dict[str, Any]] = []
        # Per-item logs of the loop node that just ran, folded into its step log.
        self._last_loop_items: Optional[List[Optional[Dict[str, Any]]]] = None
        # The running node's retry policy and attempt, the attempts it made so
        # far (folded into its step log once it ran more than once), and why its
        # last reply was rejected, which the next attempt's prompt quotes.
        self._node_retry_policy: RetryPolicy = RetryPolicy()
        self._node_attempt: int = 1
        self._last_node_attempts: List[Dict[str, Any]] = []
        self._retry_feedback: Optional[str] = None
        # Set on the engine that runs one loop item: the ``parent_node_id`` /
        # ``item_index`` / ``item_count`` its step events carry, and the event
        # that stops the item between nodes once another item failed the loop.
        self._loop_item: Optional[Dict[str, Any]] = None
        self._loop_cancel: Optional[threading.Event] = None
        # Whether that item's steps may write to the chat: its loop is set to
        # one item at a time, so their text can't interleave.
        self._loop_streams: bool = False
        # Whether the run has sent answer text, so the next text starts a new
        # paragraph. A loop item starts from its run's value.
        self._has_streamed: bool = False
        # A loop item's own retrieved documents. Items run side by side, so
        # they keep these here rather than on the shared ``self.agent``.
        self._item_docs: Optional[List[Dict[str, Any]]] = None
        # What the current agent node's retrieval searched and which sources
        # failed (see ``_retrieve_node_sources``); None when it searched nothing.
        self._node_search_outcome = None
        # Serializes code nodes on the run's one sandbox session: concurrent loop
        # items would otherwise overwrite each other's state.json and captures.
        self._sandbox_lock = threading.Lock()
        # The run stopped at an Ask a Person step and closed its sandbox session then (``_stop_to_ask``): the
        # session id is the run's, and a resume may hold it by the time this engine's generator ends.
        self._sandbox_handed_on = False
        # Tokens the run's agent nodes used, loop items included: each node
        # agent owns its LLM, so the run's agent never sees them on its own.
        self.node_token_usage: Dict[str, int] = {"prompt_tokens": 0, "generated_tokens": 0}
        self._token_usage_lock = threading.Lock()
        self._condition_result: Optional[str] = None
        self._template_engine = TemplateEngine()
        self._namespace_manager = NamespaceManager()
        # Set by an Ask a Person handler for ``_walk`` to stop the run there.
        self._pending_ask: Optional[Dict[str, Any]] = None
        # Set once the run stopped at an Ask a Person step and was saved
        # ``waiting``: ``{node_id, request_id, step_count}``. The run's
        # finalizer then leaves the row alone; a resume carries it on.
        self.paused: Optional[Dict[str, Any]] = None
        # Steps a resumed run saved before its pause: new steps' indexes follow them.
        self._step_index_offset = 0
        # What a resume's answer added to state, for the ask step's saved entry.
        self.resumed_state_delta: Dict[str, Any] = {}

    def execute(
        self, initial_inputs: WorkflowState, query: str
    ) -> Generator[Dict[str, str], None, None]:
        """Run the workflow graph, closing the run-scoped sandbox session once when the run ends."""
        try:
            yield from self._run_graph(initial_inputs, query)
        finally:
            self._close_sandbox()

    def resume(
        self,
        state: WorkflowState,
        *,
        node_id: str,
        handle: str,
        output: Dict[str, Any],
        output_variable: Optional[str],
        step_count: int,
        step_offset: int,
        reload_documents: bool = False,
    ) -> Generator[Dict[str, Any], None, None]:
        """Carry a run on from the Ask a Person step it waited at, down the way out ``handle``.

        The answer (``output``) lands under ``node_<id>_output`` and
        ``output_variable`` like any node's output, the step is reported
        completed, and the walk goes on from the edge whose ``source_handle``
        is ``handle``; with no such edge the run ends there. Steps count on
        from ``step_count``, so the run's step cap spans the pause, and new
        steps are numbered after the ``step_offset`` steps saved before it.
        Another Ask a Person step later on stops the run again.

        Args:
            state: The run's state at the stop (``checkpoint.state``).
            node_id: The Ask a Person node.
            handle: The way out: an answer's handle, or ``no_answer``.
            output: What the answer puts in state (``person_requests.state``).
            output_variable: The step's ``output_variable``, if set.
            step_count: Steps the run made before, the ask step included.
            step_offset: Steps saved before the resume, the ask step included.
            reload_documents: ``state["documents"]`` is the engine's own list as the record keeps it
                (:meth:`documents_published` at the stop): metadata without the text. It is dropped, so
                the first reader loads the documents again, as in a fresh run, instead of taking that
                list for one the workflow set itself.

        Yields:
            The run's events, as :meth:`execute` does.
        """
        if reload_documents:
            state = {key: value for key, value in state.items() if key != DOCUMENTS_STATE_KEY}
        try:
            yield from self._resume_graph(
                state,
                node_id=node_id,
                handle=handle,
                output=output,
                output_variable=output_variable,
                step_count=step_count,
                step_offset=step_offset,
            )
        finally:
            self._close_sandbox()

    def _resume_graph(
        self,
        state: WorkflowState,
        *,
        node_id: str,
        handle: str,
        output: Dict[str, Any],
        output_variable: Optional[str],
        step_count: int,
        step_offset: int,
    ) -> Generator[Dict[str, Any], None, None]:
        self.state.update(state)
        tracing.bind_if_unset(workflow_run_id=self.workflow_run_id)
        self._step_index_offset = step_offset
        yield {
            "type": "workflow_run",
            "workflow_run_id": self.workflow_run_id,
            "step_total": None,
            "run_saved": self.run_persisted,
            "resumed": True,
        }
        node = self.graph.get_node_by_id(node_id)
        if node is None:
            # The checkpoint's own graph lacks the step: the run can't go on (its finalizer fails it).
            raise WorkflowAskPersonError(f"The step the run waited at ({node_id}) is not in its workflow.")
        pre_state = dict(self.state)
        self.state[f"node_{node.id}_output"] = output
        if output_variable:
            self.state[output_variable] = output
        self.resumed_state_delta = self._state_delta(pre_state)
        yield self._finished_step_event(
            node, "completed", step_offset - 1, self.resumed_state_delta, output=output
        )
        next_id = self.way_out(node.id, handle)
        if next_id is None:
            logger.warning(f"Ask a Person step '{node.title}' ({node.id}) has no way out for {handle!r}")
            return
        yield from self._walk(next_id, dict(self.state), steps=step_count)

    def way_out(self, node_id: str, handle: str) -> Optional[str]:
        """The node the edge leaving ``node_id`` by ``handle`` leads to, or None when none does.

        Args:
            node_id: The node (an Ask a Person or a condition).
            handle: The edge's ``source_handle``.

        Returns:
            The target node id, or None.
        """
        for edge in self.graph.get_outgoing_edges(node_id):
            if edge.source_handle == handle:
                return edge.target_id
        return None

    def _close_sandbox(self) -> None:
        """Close the run's sandbox session (a run stopping, a pause included)."""
        # The sandbox session is keyed by the run id and shared by every code
        # node and agent-node tool in this run, so it is torn down exactly once
        # here rather than per node. peek_manager() never builds the manager, so
        # a run that never opened a session closes nothing. A run that stopped to
        # ask closed it before its request existed; closing it again here could
        # tear down the session its resume reopened under the same id.
        if self._sandbox_handed_on:
            return
        from docsgpt.sandbox.sandbox_creator import SandboxCreator

        mgr = SandboxCreator.peek_manager()
        if mgr is not None:
            try:
                mgr.close(self._session_id())
            except Exception:
                logger.exception("Workflow run failed to close its sandbox session")

    def _run_graph(
        self, initial_inputs: WorkflowState, query: str
    ) -> Generator[Dict[str, str], None, None]:
        self._initialize_state(initial_inputs, query)
        # A workflow run's Logs row finds its trace by this id; a nested
        # engine (a workflow inside a workflow) keeps the outermost run's.
        tracing.bind_if_unset(workflow_run_id=self.workflow_run_id)

        # Surface the run id up front so the client can list this run's
        # artifacts (GET /api/artifacts?workflow_run_id=) once it has been
        # persisted; the same id parents every artifact produced by code nodes.
        # ``step_total`` lets the chat say "step 2 of 4"; None when a branch
        # decides the count.
        yield {
            "type": "workflow_run",
            "workflow_run_id": self.workflow_run_id,
            "step_total": self.graph.linear_step_count(count_end=False),
            # False for an unsaved draft: nothing is stored under this id, so
            # a summarized step's full values can't be fetched later.
            "run_saved": self.run_persisted,
        }

        start_node = self.graph.get_start_node()
        if not start_node:
            yield {"type": "error", "error": "No start node found in workflow."}
            return
        # Snapshots are stored as per-node DELTAS: full state copied into
        # every step grows the run row O(n^2) and repeats every upstream
        # output verbatim. Point-in-time state = merge of deltas up to a step.
        # The empty baseline attributes the pre-loop initialization (query,
        # input documents) to the first step so steps alone reconstruct state.
        yield from self._walk(start_node.id, {})

    def _walk(
        self, current_node_id: Optional[str], pre_state: Dict[str, Any], *, steps: int = 0
    ) -> Generator[Dict[str, Any], None, None]:
        """Run nodes from ``current_node_id`` along the graph's edges.

        The top-level run stops at an end node, a failed node, or an Ask a
        Person step (the run is then saved ``waiting``; see :attr:`paused`). A
        loop item walks its body the same way and stops where the body has no
        next node; a failed node there raises ``_LoopItemFailed`` instead of
        yielding the run's error event.

        Args:
            current_node_id: The node to start at.
            pre_state: State before the first node, for its delta.
            steps: Steps already made (a resumed run's), toward ``MAX_EXECUTION_STEPS``.
        """
        while current_node_id and steps < self.MAX_EXECUTION_STEPS:
            if self._loop_cancel is not None and self._loop_cancel.is_set():
                raise _LoopItemCancelled()
            node = self.graph.get_node_by_id(current_node_id)
            if not node:
                if self._loop_item is not None:
                    raise _LoopItemFailed(f"Node {current_node_id} not found.")
                yield {"type": "error", "error": f"Node {current_node_id} not found."}
                break
            log_entry = self._create_log_entry(node)
            # The entry's place in the saved steps, so a client can fetch a
            # summarized step's full values later.
            step_index = self._step_index_offset + len(self.execution_log)
            self._last_node_tool_calls = []
            self._last_loop_items = None
            self._last_node_attempts = []
            step_span = tracing.start_span(
                tracing.KIND_STEP,
                f"workflow_step {node.title or node.type.value}",
                attributes={
                    "docsgpt.workflow.node_id": node.id,
                    "docsgpt.workflow.node_type": node.type.value,
                    "docsgpt.workflow.node_title": node.title or None,
                    "docsgpt.workflow_run_id": self.workflow_run_id,
                },
            )

            yield self._step_event(node, "running")

            pause_event: Optional[Dict[str, Any]] = None
            try:
                with step_span:
                    yield from self._execute_node(node)
                    if self._pending_ask is not None:
                        pause_event = self._stop_to_ask(node, log_entry, pre_state, steps + 1)
                if pause_event is not None:
                    yield self._step_event(
                        node, ExecutionStatus.WAITING.value, step_index=step_index,
                        request_id=self.paused["request_id"],
                    )
                    yield pause_event
                    return
                log_entry["status"] = ExecutionStatus.COMPLETED.value
                self._finalize_log_entry(log_entry, pre_state)

                output_key = f"node_{node.id}_output"
                node_output = self.state.get(output_key)

                yield self._finished_step_event(
                    node,
                    "completed",
                    step_index,
                    log_entry["state_delta"],
                    output=node_output,
                    **self._attempts_field(),
                )
            except _LoopItemCancelled:
                # The loop stopped this item mid-node: not a failure of its own.
                raise
            except Exception as e:
                logger.error(f"Error executing node {node.id}: {e}", exc_info=True)
                log_entry["status"] = ExecutionStatus.FAILED.value
                log_entry["error"] = _step_error_text(node, e)
                # A prompt that failed to render: ``error`` is the short reason
                # any reader of the run gets, the detail is kept for its author,
                # with the saved prompt it describes, if any, so a reader also
                # needs that prompt's text to get it.
                prompt_detail = e.detail if isinstance(e, WorkflowPromptError) else None
                prompt_id = e.prompt_id if isinstance(e, WorkflowPromptError) else None
                if prompt_detail is not None:
                    log_entry["error_detail"] = prompt_detail
                    if prompt_id is not None:
                        log_entry["error_prompt_id"] = prompt_id
                self._finalize_log_entry(log_entry, pre_state)
                self.execution_log.append(log_entry)

                # A misconfigured expression is the builder's own typo, and the
                # message says exactly how to fix it. Routing it through
                # sanitize_api_error would match the ``{`` in ``{{query}}`` and
                # replace the whole thing with "An error occurred … try again
                # later" — advice that sends the user round the same loop.
                # Everything else stays sanitized: node internals and upstream
                # provider errors are not for end users.
                # A document a node could not be given whole is the same: the
                # message names the document and says what to change.
                is_config_error = isinstance(
                    e,
                    (
                        CelEvaluationError,
                        WorkflowLoopError,
                        WorkflowDocumentError,
                        WorkflowDecisionError,
                        DecisionUnavailableError,
                        WorkflowToolPauseError,
                        WorkflowAskPersonError,
                        WorkflowPromptError,
                    ),
                )
                curated: Dict[str, Any] = {}
                model_step = None
                if isinstance(e, WorkflowStepBlockedError):
                    user_friendly_error = str(e)
                    curated = {"guardrail": e.guardrail}
                elif isinstance(e, ModelNotAvailableError):
                    # Digits in a model UUID can look like an HTTP status to the sanitizer.
                    user_friendly_error = log_entry["error"]
                    model_step = node.title or node.type.value
                    curated = {"code": "workflow_model_unavailable", "params": {"step": model_step}}
                elif isinstance(e, WorkflowLoopError) and e.model_params:
                    user_friendly_error = str(e)
                    curated = {"code": "workflow_model_unavailable", "params": e.model_params}
                elif is_config_error:
                    user_friendly_error = f"{node.title or node.type.value}: {e}"
                elif is_context_length_error(e):
                    public = user_facing_error(e)
                    user_friendly_error = public.message
                    curated = {"code": public.code}
                    if public.params:
                        curated["params"] = public.params
                elif isinstance(e, SoftTimeLimitExceeded):
                    user_friendly_error = _TIMED_OUT_STEP
                else:
                    user_friendly_error = sanitize_api_error(e)
                # The builder's Preview gets a failed prompt's detail instead of
                # the short reason; it names the step itself, so no title prefix.
                shown_error = (
                    prompt_detail
                    if prompt_detail is not None and self._preview_shows_detail(prompt_id)
                    else user_friendly_error
                )
                yield self._finished_step_event(
                    node,
                    "failed",
                    step_index,
                    log_entry["state_delta"],
                    error=shown_error,
                    **self._attempts_field(),
                )
                if isinstance(e, SoftTimeLimitExceeded):
                    # The task's time limit: the step is recorded failed, and the run's task ends it as timed out.
                    raise
                if self._loop_item is not None:
                    raise _LoopItemFailed(
                        user_friendly_error, detail=prompt_detail, prompt_id=prompt_id, model_step=model_step,
                        guardrail=curated.get("guardrail"),
                    ) from e
                yield {
                    "type": "error",
                    "error": shown_error,
                    "user_facing": is_config_error or bool(curated),
                    **curated,
                }
                break
            self.execution_log.append(log_entry)
            pre_state = dict(self.state)

            if node.type == NodeType.END:
                break
            current_node_id = self._get_next_node_id(current_node_id)
            # A loop body simply ends where it has no next node.
            if current_node_id is None and node.type != NodeType.END and self._loop_item is None:
                logger.warning(
                    f"Branch ended at node '{node.title}' ({node.id}) without reaching an end node"
                )
            steps += 1
        # Only a run that still has a node queued was cut off: a branch that
        # ends on the last allowed step leaves ``current_node_id`` empty, and
        # an error or end node breaks out before ``steps`` reaches the cap.
        if current_node_id is not None and steps >= self.MAX_EXECUTION_STEPS:
            logger.warning(
                f"Workflow reached max steps limit ({self.MAX_EXECUTION_STEPS})"
            )
            if self._loop_item is not None:
                # Like any failure in a loop body, this goes to the loop, which
                # applies ``on_item_error``; the run's error event is not yielded.
                raise _LoopItemFailed(
                    f"This Loop item stopped after {self.MAX_EXECUTION_STEPS} node visits. "
                    "Shorten the path inside the Loop or check for a condition that keeps routing back."
                )
            # A loop that never converges would otherwise be finalized as a
            # completed run with a truncated (often empty) answer.
            self.step_limit_reached = True
            yield {
                "type": "error",
                "error": (
                    f"The workflow stopped after {self.MAX_EXECUTION_STEPS} node visits. "
                    "Start, End and repeat visits count. Shorten the path or check for a condition "
                    "that keeps routing back."
                ),
                "user_facing": True,
            }

    def _initialize_state(self, initial_inputs: WorkflowState, query: str) -> None:
        self.state.update(initial_inputs)
        self.state["query"] = query
        self.state["chat_history"] = str(self.agent.chat_history)

    def _create_log_entry(self, node: WorkflowNode) -> Dict[str, Any]:
        return {
            "node_id": node.id,
            "node_type": node.type.value,
            "started_at": datetime.now(timezone.utc),
            "completed_at": None,
            "status": ExecutionStatus.RUNNING.value,
            "error": None,
            "state_delta": {},
        }

    def _step_event(self, node: WorkflowNode, status: str, **fields: Any) -> Dict[str, Any]:
        """A ``workflow_step`` event; inside a loop item it names the loop and the item."""
        event: Dict[str, Any] = {
            "type": "workflow_step",
            "node_id": node.id,
            "node_type": node.type.value,
            "node_title": node.title,
            "status": status,
            **fields,
        }
        if self._loop_item is not None:
            event.update(self._loop_item)
        # A running (or retrying) step carries no values, only text a node's
        # settings can make long; finished steps are sized by their mode.
        if status == "running":
            _fit_text(event)
        return event

    def _finished_step_event(
        self,
        node: WorkflowNode,
        status: str,
        step_index: int,
        state_delta: Dict[str, Any],
        *,
        output: Any = _NO_OUTPUT,
        error: Optional[str] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        """A completed or failed step's event, sized by the node's ``stream_output``.

        The node's output is sent once: its ``node_<id>_output`` copy is left
        out of the delta. Under ``summary`` an event over
        ``WORKFLOW_STREAM_MAX_EVENT_BYTES`` becomes a summary; the saved step
        keeps the full values either way.

        Args:
            node: The node that ran.
            status: ``completed`` or ``failed``.
            step_index: The step's position in the saved steps.
            state_delta: The keys the node set (as snapshots carry them).
            output: The node's output, for a completed step.
            error: The error, for a failed step.
            extra: Small fields sent whatever the mode (``attempts``).
        """
        from docsgpt.core.settings import settings

        fields: Dict[str, Any] = dict(extra)
        # A loop item's steps are saved inside the loop's step, which the
        # step route does not address, so they carry no index.
        if self._loop_item is None:
            fields["step_index"] = step_index
        if error is not None:
            fields["error"] = error
        mode = _stream_output_mode(node)
        if mode == "none":
            return _fit_text(self._step_event(node, status, **fields, output_omitted=True))
        has_output = output is not _NO_OUTPUT
        delta = dict(state_delta)
        if has_output:
            delta.pop(f"node_{node.id}_output", None)
            fields["output"] = output
        event = self._step_event(node, status, **fields, state_delta=delta)
        limit = int(settings.WORKFLOW_STREAM_MAX_EVENT_BYTES)
        if mode == "full" or _event_bytes(event) <= limit:
            return event
        return self._summarized_step_event(node, status, fields, delta, limit)

    def _summarized_step_event(
        self, node: WorkflowNode, status: str, fields: Dict[str, Any], delta: Dict[str, Any], limit: int
    ) -> Dict[str, Any]:
        """A step event too large to send whole: an output preview and the changed keys, under ``limit``."""
        summary = {key: value for key, value in fields.items() if key != "output"}
        summary["summarized"] = True
        summary["state_keys_changed"] = sorted(str(key) for key in delta)
        if "output" in fields:
            output = fields["output"]
            output_bytes = _event_bytes(output)
            summary["output_bytes"] = output_bytes
            if output_bytes <= limit // 4:
                summary["output"] = output
            else:
                text = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False, default=str)
                summary["output_preview"] = text[: min(_OUTPUT_PREVIEW_CHARS, limit // 8)]
                summary["output_truncated"] = True
        event = self._step_event(node, status, **summary)
        _shorten_title(event, limit)
        # Many changed keys can outgrow the limit on their own: halve the list.
        while _event_bytes(event) > limit and event["state_keys_changed"]:
            event["state_keys_changed"] = event["state_keys_changed"][: len(event["state_keys_changed"]) // 2]
            event["state_keys_truncated"] = True
        if _event_bytes(event) > limit and ("output" in event or "output_preview" in event):
            event.pop("output", None)
            event["output_preview"] = ""
            event["output_truncated"] = True
        _shorten_free_text(event, limit)
        return event

    def _finalize_log_entry(self, log_entry: Dict[str, Any], pre_state: Dict[str, Any]) -> None:
        """Stamp completion time, duration, the node's state delta, and its tool-call summary."""
        completed_at = datetime.now(timezone.utc)
        log_entry["completed_at"] = completed_at
        log_entry["duration_ms"] = int((completed_at - log_entry["started_at"]).total_seconds() * 1000)
        log_entry["state_delta"] = self._state_delta(pre_state)
        if self._last_node_tool_calls:
            log_entry["tool_calls"] = list(self._last_node_tool_calls)
        if len(self._last_node_attempts) > 1:
            log_entry["attempts"] = list(self._last_node_attempts)
        if self._last_loop_items is not None:
            log_entry["items"] = [
                entry if entry is not None else {"item_index": index, "status": ExecutionStatus.PENDING.value}
                for index, entry in enumerate(self._last_loop_items)
            ]

    def _state_delta(self, previous: Dict[str, Any]) -> Dict[str, Any]:
        """Keys this node added, changed or removed.

        A removed key is recorded as None, so merging the steps' deltas in
        order still leaves no value for it; templates then see the key as
        missing in live state, not as None.

        Args:
            previous: The state before the node ran.

        Returns:
            Each added or changed key with its snapshot value, and each removed key with None.
        """
        delta = {
            key: self._snapshot_value(key, value)
            for key, value in self.state.items()
            if key not in previous or previous[key] != value
        }
        for key in previous:
            if key not in self.state:
                delta[key] = None
        return delta

    def snapshot_state(self) -> Dict[str, Any]:
        """The state as the run record keeps it: the documents' text is left out.

        Returns:
            A shallow copy of the state with ``documents`` reduced to metadata.
        """
        return {key: self._snapshot_value(key, value) for key, value in self.state.items()}

    def documents_published(self) -> bool:
        """Whether ``state["documents"]`` is the list the engine read (snapshots keep it without the text)."""
        return self._is_published_documents(DOCUMENTS_STATE_KEY, self.state.get(DOCUMENTS_STATE_KEY))

    def _snapshot_value(self, key: Any, value: Any) -> Any:
        """``value`` as snapshots and stream events carry it."""
        if self._is_published_documents(key, value):
            return snapshot_documents(value)
        return value

    def _is_published_documents(self, key: Any, value: Any) -> bool:
        """Whether ``value`` is the ``documents`` list the engine published (not one the workflow set)."""
        return key == DOCUMENTS_STATE_KEY and value is not None and value is self._documents_value

    @staticmethod
    def _summarize_tool_calls(node_agent: Any) -> List[Dict[str, Any]]:
        """Compact per-node tool-call summary for the run record (no arguments/results)."""
        executor = getattr(node_agent, "tool_executor", None)
        calls = getattr(executor, "tool_calls", None) or []
        return [
            {
                "tool_name": call.get("tool_name"),
                "action_name": call.get("action_name"),
                "status": call.get("status", "completed"),
            }
            for call in calls
        ]

    def _get_next_node_id(self, current_node_id: str) -> Optional[str]:
        node = self.graph.get_node_by_id(current_node_id)
        edges = self.graph.get_outgoing_edges(current_node_id)
        if not edges:
            return None

        if node and node.type == NodeType.CONDITION and self._condition_result:
            target_handle = self._condition_result
            self._condition_result = None
            return self.way_out(current_node_id, target_handle)

        return edges[0].target_id

    def _execute_node(
        self, node: WorkflowNode
    ) -> Generator[Dict[str, str], None, None]:
        logger.info(f"Executing node {node.id} ({node.type.value})")

        # A body node runs only as part of its own loop's items, and a loop
        # item runs only its own body; an edge across the boundary is refused.
        own_loop = self._loop_item["parent_node_id"] if self._loop_item is not None else None
        if parent_id_of(node.config) != own_loop:
            raise WorkflowLoopError(
                f'Node "{node.title or node.id}" is connected across a loop\'s boundary.'
            )

        node_handlers = {
            NodeType.START: self._execute_start_node,
            NodeType.NOTE: self._execute_note_node,
            NodeType.AGENT: self._execute_agent_node,
            NodeType.CODE: self._execute_code_node,
            NodeType.STATE: self._execute_state_node,
            NodeType.CONDITION: self._execute_condition_node,
            NodeType.END: self._execute_end_node,
            NodeType.LOOP: self._execute_loop_node,
            NodeType.ASK_PERSON: self._execute_ask_person_node,
        }

        handler = node_handlers.get(node.type)
        if not handler:
            return
        self._node_retry_policy = self._retry_policy(node)
        self._node_attempt = 1
        self._retry_feedback = None
        if not self._node_retry_policy.enabled:
            yield from handler(node)
            return

        # Each attempt reruns the whole node; a node writes its state only once
        # it succeeds, so a failed attempt leaves nothing behind.
        while True:
            started_at = datetime.now(timezone.utc)
            streamed = False
            try:
                for event in handler(node):
                    streamed = streamed or bool(str(event.get("answer") or "").strip())
                    yield event
            except Exception as exc:
                if isinstance(exc, _LoopItemCancelled):
                    raise
                reason = classify_failure(exc, node.type.value)
                self._record_attempt(started_at, ExecutionStatus.FAILED, _step_error_text(node, exc), reason)
                delay = self._retry_delay(exc, reason, streamed)
                if delay is None:
                    raise
                logger.warning(
                    "Workflow node %s attempt %s of %s failed (%s); retrying in %.1fs: %s",
                    node.id,
                    self._node_attempt,
                    self._node_retry_policy.max_attempts,
                    reason,
                    delay,
                    exc,
                )
                self._node_attempt += 1
                yield self._step_event(
                    node,
                    "running",
                    attempt=self._node_attempt,
                    max_attempts=self._node_retry_policy.max_attempts,
                    retry_delay_seconds=delay,
                    retry_reason=reason,
                    retry_error=sanitize_api_error(exc),
                )
                self._wait_before_retry(delay)
                self._retry_feedback = str(exc)[:_RETRY_FEEDBACK_MAX_CHARS] if reason == INVALID_OUTPUT else None
                continue
            self._record_attempt(started_at, ExecutionStatus.COMPLETED)
            return

    def _retry_policy(self, node: WorkflowNode) -> RetryPolicy:
        """The node's retry policy: its own ``retry`` over the workflow's ``retry_defaults``."""
        from docsgpt.core.settings import settings

        if node.type.value not in RETRYABLE_NODE_TYPES and not _is_ai_decision(node):
            return RetryPolicy()
        config = node.config.get("config", node.config)
        return resolve_retry_policy(
            config.get("retry") if isinstance(config, dict) else None,
            self.graph.workflow.retry_defaults,
            max_attempts=int(settings.WORKFLOW_RETRY_MAX_ATTEMPTS),
            max_delay=float(settings.WORKFLOW_RETRY_MAX_DELAY_SECONDS),
        )

    def _retries_left_for(self, reason: str) -> bool:
        """Whether the running node will try again after a failure of ``reason``."""
        policy = self._node_retry_policy
        return policy.enabled and reason in policy.on and self._node_attempt < policy.max_attempts

    def _retry_delay(self, error: Exception, reason: Optional[str], streamed: bool) -> Optional[float]:
        """Seconds to wait before retrying the running node, or None to fail it now.

        No retry when the error is not one the policy covers, the attempts are
        used up, the attempt already streamed text to the user (it cannot be
        taken back), the server asked to wait longer than the instance allows,
        or the wait would run past the run's time limit.
        """
        from docsgpt.core.settings import settings

        if reason is None or streamed or not self._retries_left_for(reason):
            return None
        delay = self._node_retry_policy.delay_before(self._node_attempt + 1)
        requested = retry_after_seconds(error) if reason == TRANSIENT else None
        if requested is not None:
            if requested > float(settings.WORKFLOW_RETRY_MAX_DELAY_SECONDS):
                return None
            delay = requested
        left = round_seconds_left()
        if left is not None and delay >= left:
            return None
        return delay

    def _wait_before_retry(self, delay: float) -> None:
        """Sleep before a retry, ending early when the run or its loop is stopped."""
        message_id = getattr(getattr(self.agent, "tool_executor", None), "message_id", None)
        deadline = time.monotonic() + delay
        while True:
            if self._loop_cancel is not None and self._loop_cancel.is_set():
                raise _LoopItemCancelled()
            if stream_cancelled(message_id):
                raise StreamCancelled()
            left = deadline - time.monotonic()
            if left <= 0:
                return
            if self._loop_cancel is not None:
                self._loop_cancel.wait(min(left, _RETRY_POLL_SECONDS))
            else:
                time.sleep(min(left, _RETRY_POLL_SECONDS))

    def _record_attempt(
        self,
        started_at: datetime,
        status: ExecutionStatus,
        error: Optional[str] = None,
        reason: Optional[str] = None,
    ) -> None:
        """Add one attempt of the running node to its attempt log."""
        completed_at = datetime.now(timezone.utc)
        self._last_node_attempts.append(
            {
                "attempt": self._node_attempt,
                "status": status.value,
                "started_at": started_at,
                "completed_at": completed_at,
                "duration_ms": int((completed_at - started_at).total_seconds() * 1000),
                "error": error,
                "reason": reason,
            }
        )

    def _attempts_field(self) -> Dict[str, Any]:
        """``{"attempts": n}`` for a step event when the node ran more than once."""
        count = len(self._last_node_attempts)
        return {"attempts": count} if count > 1 else {}

    def _execute_start_node(
        self, node: WorkflowNode
    ) -> Generator[Dict[str, str], None, None]:
        yield from ()

    def _execute_note_node(
        self, node: WorkflowNode
    ) -> Generator[Dict[str, str], None, None]:
        yield from ()

    def _execute_agent_node(
        self, node: WorkflowNode
    ) -> Generator[Dict[str, str], None, None]:
        from docsgpt.core.model_utils import (
            get_api_key_for_provider,
            get_model_capabilities,
            resolve_dispatch_provider,
        )

        from docsgpt.api.answer.services.prompt_renderer import (
            fill_legacy_marker,
            prompt_embeds_documents as _prompt_embeds_documents,
            prompt_requests_citations as _prompt_requests_citations,
        )

        raw_config = node.config.get("config", node.config)
        # A null list (a graph saved through the API) means none, as an omitted key does.
        node_config = AgentNodeConfig(**{
            key: value for key, value in raw_config.items()
            if not (value is None and key in ("tools", "sources", "folders", "input_documents"))
        })

        self._node_search_outcome = None
        # The node's sources and folders are resolved once: its prefetch and its
        # on-demand search read the same ones. A failed resolution is retried.
        resolved: Dict[str, list] = {}

        def _node_sources() -> list:
            if "ids" not in resolved:
                resolved["ids"] = self._node_source_ids(node_config)
            return list(resolved["ids"])

        node_docs = (
            self._retrieve_node_sources(node_config, source_ids=_node_sources)
            if node_config.sources or node_config.folders
            else []
        )

        if node_config.prompt_template:
            formatted_prompt = self._format_template(fill_legacy_marker(node_config.prompt_template))
        else:
            formatted_prompt = self.state.get("query", "")
        node_json_schema = self._normalize_node_json_schema(
            node_config.json_schema, node.title
        )
        if self._retry_feedback:
            formatted_prompt = (
                f"{formatted_prompt}\n\n{_INVALID_OUTPUT_FEEDBACK.format(error=self._retry_feedback)}"
            )
        node_model_id = node_config.model_id or self.agent.model_id
        node_model_user_id = self._node_model_user_id(node_config)
        node_user_id = node_model_user_id or (
            self.agent.decoded_token.get("sub")
            if isinstance(self.agent.decoded_token, dict)
            else None
        )
        # ``node_config.llm_name`` is whatever the builder stored, which for
        # catalogs with a ``display_provider`` is a presentation label
        # ("foundry", "azure_foundry", "cloudflare") that no LLM class is
        # registered under. Trusting it verbatim fails the node before any LLM
        # call and hands the user a blank answer, so resolve it to a real
        # dispatch provider first — this also repairs nodes already saved with
        # a label, without a migration.
        node_llm_name = resolve_dispatch_provider(
            node_config.llm_name,
            node_model_id,
            user_id=node_user_id,
            fallback=self.agent.llm_name,
        )
        # Resolve the key from the normalized name. The parent agent's key
        # belongs to the parent's provider, so it only stands in when the
        # node runs on that same provider.
        node_api_key = get_api_key_for_provider(node_llm_name) or (
            self.agent.api_key if node_llm_name == self.agent.llm_name else None
        )

        # Structured output gates on the model's registry capability flags;
        # fetch them only when a node json_schema needs the check.
        if node_json_schema and node_model_id:
            model_capabilities = get_model_capabilities(node_model_id, user_id=node_user_id)
            if model_capabilities and not model_capabilities.get(
                "supports_structured_output", True
            ):
                raise ValueError(
                    f'Model "{node_model_id}" does not support structured output for node "{node.title}"'
                )

        # A saved prompt wins over the step's own text. Either is rendered like
        # a chat prompt once the step's tools are known (below); text without
        # template syntax is sent as typed.
        raw_system_prompt, saved_prompt_id = self._node_system_prompt(node_config)
        renders_system_prompt = _uses_template_syntax(raw_system_prompt)
        doc_manifest = self._node_document_manifest(node_config)

        def _with_notes(prompt: str) -> str:
            # The documents manifest and the line rule follow the step's prompt.
            if doc_manifest:
                prompt = f"{prompt}\n\n{doc_manifest}" if prompt else doc_manifest
            if node_config.file_passing == "lines" and node_config.input_documents:
                prompt = f"{prompt}\n\n{LINES_INSTRUCTION}" if prompt else LINES_INSTRUCTION
            return prompt

        node_prompt = _with_notes(raw_system_prompt)

        # No ``agent_config`` here, deliberately: a node would take the agent's
        # tool rounds, deadline and search limits with it. The agent's
        # guardrails that apply in a node are set below (``step_config``).
        factory_kwargs = {
            "agent_type": node_config.agent_type,
            "endpoint": self.agent.endpoint,
            "llm_name": node_llm_name,
            "model_id": node_model_id,
            "model_user_id": node_model_user_id,
            "api_key": node_api_key,
            "tool_ids": node_config.tools,
            "tool_owner": self._workflow_owner_id(),
            "tool_holder": getattr(self.agent, "workflow_row", None),
            "prompt": node_prompt,
            "prompt_template": node_config.system_prompt,
            "chat_history": self.agent.chat_history,
            "decoded_token": self.agent.decoded_token,
            # Attributes the node's token usage to the workflow agent.
            "agent_id": getattr(self.agent, "agent_id", None),
            "json_schema": node_json_schema,
            "retrieved_docs": node_docs,
            # A template (the message or the system prompt) that interpolates
            # the documents itself already carries them; suppress the user-turn
            # block so they are not sent twice. Text without template syntax is
            # sent as typed, ``{summaries}`` included, so it carries none.
            "prompt_embeds_documents": any(
                _uses_template_syntax(text) and _prompt_embeds_documents(text)
                for text in (node_config.prompt_template, raw_system_prompt)
            ),
            # A system prompt with ``{{ source.citation_rules }}`` asks for
            # ``[n]`` citations itself, as in chat.
            "prompt_cites_sources": renders_system_prompt and _prompt_requests_citations(raw_system_prompt),
            # What the retrieval actually covered: a node whose folders are gone
            # or empty, or whose sources all went, searched nothing.
            "sources_were_searched": bool(self._node_search_outcome and self._node_search_outcome.searched),
            "search_outcome": self._node_search_outcome,
            # The workflow agent's context limit; a node on a smaller model
            # still budgets against that model's own window.
            "context_window_limit": getattr(self.agent, "context_window_limit", None),
        }

        # Not beside a JSON schema: some models refuse the two together, and the
        # request that follows a tool call carries no schema.
        wiki_config = None if node_json_schema else self._node_wiki_config(_node_sources())
        if wiki_config:
            factory_kwargs["wiki_config"] = wiki_config

        # Agentic/research agents need retriever_config for on-demand search
        if node_config.agent_type in (AgentType.AGENTIC, AgentType.RESEARCH):
            factory_kwargs["retriever_config"] = {
                "source": (
                    {"active_docs": _node_sources()}
                    if node_config.sources or node_config.folders
                    else {}
                ),
                "retriever_name": node_config.retriever or "classic",
                "chunks": int(node_config.chunks) if node_config.chunks else 6,
                "model_id": node_model_id,
                "model_user_id": node_model_user_id,
                "llm_name": node_llm_name,
                "api_key": node_api_key,
                "decoded_token": self.agent.decoded_token,
            }

        node_agent = WorkflowNodeAgentFactory.create(**factory_kwargs)
        self._share_run_request_id(node_agent)
        # Set before anything reads it: the first read builds the node's checks.
        # Only when the run has any: step_config adds the instance floor, which GUARDRAILS_ENABLED=false turns off.
        if self.agent.guardrails_config.enabled:
            node_agent.guardrails_config = step_config(self.agent.guardrails_config)
        # Attribute this node's tool calls to the run's message and, crucially,
        # namespace their durability journal keys by it: node executors are built
        # without a message_id, so providers that reuse deterministic call ids
        # ("functions.create_artifact:0") would otherwise collide across runs on
        # the tool_call_attempts primary key and drop the later journal rows.
        node_executor = getattr(node_agent, "tool_executor", None)
        if node_executor is not None:
            run_executor = getattr(self.agent, "tool_executor", None)
            node_executor.message_id = getattr(run_executor, "message_id", None)
            self._inherit_caller_policy(node_executor, run_executor)
            node_agent.bind_guardrail_message_id(node_executor.message_id)
        # Run-scope the node agent's tools so artifact_generator / code_executor
        # address artifacts by this workflow run: a short ref (A1) created by one
        # node resolves for edit_artifact in a later node within the same run. Only
        # when a workflow_runs row backs the run -- otherwise an artifact parented
        # to this run id would be an orphan (403 on get/download); left unset, the
        # run-scoped tools persist under a conversation parent or cleanly error.
        if self.run_persisted and getattr(node_agent, "tool_executor", None) is not None:
            node_agent.tool_executor.workflow_run_id = self.workflow_run_id

        # Decide native-eligibility from the SAME supported-types list the provider
        # handler filters on at send time, so a mime is never sent native-but-empty
        # and then silently dropped. Read post-construction: BaseAgent consumes
        # ``self.attachments`` at gen time, so assigning here takes effect.
        node_attachments = self._materialize_node_attachments(
            node_config, node.title, self._agent_supported_attachment_types(node_agent)
        )
        if renders_system_prompt:
            # Rendered with the step's real tool set, read from its own
            # executor once the caller's rules are on it.
            rendered = self._render_node_prompt(
                raw_system_prompt,
                node_config,
                node_docs,
                self._node_enabled_tool_names(node_agent),
                node_attachments,
                step_title=node.title or node.type.value,
                prompt_id=saved_prompt_id,
            )
            node_prompt = _with_notes(rendered)
            node_agent.prompt = node_prompt
        if node_attachments:
            if node_config.file_passing == "lines":
                self._check_documents_fit(
                    node_attachments, node_prompt, formatted_prompt, node_model_id, node_user_id
                )
            node_agent.attachments = node_attachments

        # Items running side by side would interleave their text in the answer.
        streams_to_user = node_config.stream_to_user and (self._loop_item is None or self._loop_streams)
        # Text on the wire can't be taken back, so a reply that may be rejected
        # and retried as invalid output is held until it validates.
        hold_stream = (
            streams_to_user and node_json_schema is not None and self._retries_left_for(INVALID_OUTPUT)
        )
        held_events: List[Dict[str, Any]] = []
        full_response_parts: List[str] = []
        structured_response_parts: List[str] = []
        has_structured_response = False
        step_has_streamed = False
        opening_space = ""

        def send(event: Dict[str, Any]) -> Generator[Dict[str, Any], None, None]:
            """Stream one answer event; white space before the step's first text waits for that text.

            So a reply without text shows nothing, and an attempt that gave one can still be retried.
            """
            nonlocal step_has_streamed, opening_space
            if not step_has_streamed:
                opening_space += str(event["answer"])
                if not opening_space.strip():
                    return
                event = {**event, "answer": opening_space}
            yield from self._stream_answer(event, new_paragraph=not step_has_streamed)
            step_has_streamed = True

        # The text after the node's last tool call: its model's final round.
        last_round_parts: List[str] = []
        node_events = node_agent.gen(formatted_prompt)
        try:
            for event in node_events:
                # A tool that pauses for approval makes the LLM handler yield
                # ``tool_calls_pending`` and end. An ephemeral node agent has no resume path,
                # so silently continuing would leave the node with empty output (or a confusing
                # "Structured output was expected" when it has a json_schema). Fail visibly,
                # with a sentence the person chatting can act on.
                if event.get("type") == "tool_calls_pending":
                    raise WorkflowToolPauseError(
                        tool_pause_message((event.get("data") or {}).get("pending_tool_calls"))
                    )
                # A guardrail's block, the one error a step's agent yields.
                if event.get("type") == "error":
                    raise WorkflowStepBlockedError(str(event.get("error")), event.get("guardrail"))
                if event.get("type") == "tool_call":
                    last_round_parts = []
                if "answer" in event:
                    chunk = str(event["answer"])
                    full_response_parts.append(chunk)
                    last_round_parts.append(chunk)
                    if event.get("structured"):
                        has_structured_response = True
                        structured_response_parts.append(chunk)
                    if hold_stream:
                        held_events.append(event)
                    elif streams_to_user:
                        yield from send(event)
        finally:
            # Counted however the node ends: a failed or retried attempt spent its tokens too.
            self._add_node_token_usage(node_agent, node_events)
            node_agent.flush_guardrail_audit()

        self._last_node_tool_calls = self._summarize_tool_calls(node_agent)
        full_response = "".join(full_response_parts).strip()
        # An empty reply is retried while attempts remain; the last attempt
        # keeps it, as a node without retries always has. A node that called
        # tools may have answered through them, so it is left alone.
        if not full_response and not self._last_node_tool_calls and self._retries_left_for(TRANSIENT):
            raise EmptyCompletionError(f'Node "{node.title}" got an empty reply from the model')
        output_value: Any = full_response
        if has_structured_response:
            structured_response = "".join(structured_response_parts).strip()
            response_to_parse = structured_response or full_response
            parsed_success, parsed_structured = self._parse_structured_output(
                response_to_parse
            )
            output_value = parsed_structured if parsed_success else response_to_parse
            if node_json_schema:
                self._validate_structured_output(node_json_schema, output_value)
        elif node_json_schema:
            parsed_success, parsed_structured = self._parse_structured_output(
                full_response
            )
            if not parsed_success:
                raise InvalidNodeOutputError(
                    "Structured output was expected but response was not valid JSON"
                )
            output_value = parsed_structured
            self._validate_structured_output(node_json_schema, output_value)

        if getattr(self.agent, "endpoint", None) == "schedule" and self._loop_item is None:
            # A JSON answer carries no marker: only the tool reports for it.
            structured = has_structured_response or node_json_schema is not None
            self._note_cannot_complete(node, node_agent, "" if structured else "".join(last_round_parts))

        if streams_to_user:
            for event in held_events:
                yield from send(event)

        default_output_key = f"node_{node.id}_output"
        self.state[default_output_key] = output_value

        if node_config.output_variable:
            self.state[node_config.output_variable] = output_value

    def _stream_answer(self, event: Dict[str, Any], *, new_paragraph: bool) -> Generator[Dict[str, Any], None, None]:
        """Send one ``answer`` event, after a paragraph break when it follows other text.

        Args:
            event: The event; one without text is sent as it is and never causes a break.
            new_paragraph: Whether the event opens a new part of the answer.

        Yields:
            The break, if one is due, then the event.
        """
        if event["answer"]:
            if new_paragraph and self._has_streamed:
                yield {"answer": "\n\n"}
            self._has_streamed = True
        yield event

    def _share_run_request_id(self, node_agent: Any) -> None:
        """Give a step the request id of the run it belongs to.

        A step's calls then write their usage rows under the run's request,
        so the agent's request limit counts the run once, not once per call.
        A headless run has no id here; its steps take the one ``billed_to``
        holds for the run.

        Args:
            node_agent: The step's agent, just built.
        """
        run_request_id = getattr(self.agent, "request_id", None) or getattr(
            getattr(self.agent, "llm", None), "_request_id", None
        )
        if not run_request_id:
            return
        if getattr(node_agent, "request_id", None) is None:
            node_agent.request_id = run_request_id
        node_llm = getattr(node_agent, "llm", None)
        if node_llm is not None and not getattr(node_llm, "_request_id", None):
            node_llm._request_id = run_request_id

    def _add_node_token_usage(self, node_agent: Any, node_events: Any) -> None:
        """Add an agent node's LLM tokens to the run's tally, once its stream is closed."""
        # A stream left suspended (the node failed mid-read, the run was
        # stopped) records its last call's usage only when it is closed.
        close = getattr(node_events, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                logger.debug("Closing a node agent's stream failed", exc_info=True)
        node_llm = getattr(node_agent, "llm", None)
        if node_llm is None or node_llm is getattr(self.agent, "llm", None):
            return
        # A fallback model bills its own LLM; read the cached one, never build it here.
        fallback_llm = getattr(node_llm, "_fallback_llm", None)
        with self._token_usage_lock:
            add_token_usage(self.node_token_usage, getattr(node_llm, "token_usage", None))
            if fallback_llm is not None:
                add_token_usage(self.node_token_usage, getattr(fallback_llm, "token_usage", None))

    def _note_cannot_complete(self, node: WorkflowNode, node_agent: Any, last_round: str) -> None:
        """Note on the run's agent whether this agent node reported it cannot do its step.

        The last agent node to run outside a loop decides, so a later agent
        node (a branch that handles the failure, a fallback) clears an earlier
        report, and one loop item's report never fails the whole run. Loop
        items run side by side and never get here, so nothing races.
        """
        reported = getattr(getattr(node_agent, "tool_executor", None), "cannot_complete", None)
        reason = reported if isinstance(reported, str) and reported else cannot_complete_reason(last_round)
        self.agent.cannot_complete = f"{node.title}: {reason}" if reason else None

    def _execute_code_node(
        self, node: WorkflowNode
    ) -> Generator[Dict[str, str], None, None]:
        """Run code in the run-scoped sandbox, persist produced files, and write an artifact reference."""
        from docsgpt.sandbox.artifacts_capture import snapshot_signatures
        from docsgpt.sandbox.sandbox_creator import SandboxCreator

        config = CodeNodeConfig(**node.config.get("config", node.config))
        code = config.code or ""
        if not code.strip():
            raise ValueError(f'Code node "{node.title}" has no code to execute.')
        # Code nodes are NEVER Jinja-rendered: state is untrusted (document-derived)
        # so interpolating it into the program would be code injection. Prior state is
        # passed as DATA via ``state.json`` (read below), never templated into code.

        user_id = self._resolve_user_id()
        if not user_id:
            raise ValueError(f'Code node "{node.title}" requires an authenticated user.')
        # ``documents`` in the inputs asks for the numbered text in
        # ``state.json`` (``state["documents"]``), not for files.
        input_refs = [ref for ref in config.inputs if ref != DOCUMENTS_STATE_KEY]
        wants_documents = len(input_refs) != len(config.inputs)
        if wants_documents:
            self._load_all_documents()

        node_json_schema = self._normalize_node_json_schema(config.json_schema, node.title)
        session_id = self._session_id()
        timeout = self._resolve_code_timeout(config.timeout)

        manager = SandboxCreator.get_manager()
        # The session is keyed by the run id and shared by every code node and every
        # agent-node tool in this run, so it is NOT closed here: closing per node
        # would cold-drop later nodes' interpreter/filesystem state. The run session
        # is torn down once in ``execute``'s finally when the whole run ends.
        with self._sandbox_lock, self._sandbox_outages(node):
            # A loop item can wait here while the loop stops, or after the
            # run's session closed; it must not reopen the session.
            if self._loop_cancel is not None and self._loop_cancel.is_set():
                raise _LoopItemCancelled()
            manager.open(session_id)
            loaded = self._materialize_code_inputs(manager, session_id, input_refs, user_id)
            # Stage prior state as DATA the node code reads with
            # ``json.load(open("state.json"))`` -- e.g. ``state["decision"]``. The
            # file lands at the workspace root, which is the kernel cwd, so a
            # relative open resolves it. State is never templated into the program.
            state_json = json.dumps(
                self._json_safe_state(include_documents=wants_documents), default=str
            ).encode("utf-8")
            manager.put_file(session_id, "state.json", state_json)
            pre_signatures = snapshot_signatures(manager, session_id)
            result = manager.exec(session_id, code, timeout=timeout)
            # Code nodes execute the sandbox directly (no tool_executor); record the
            # run as a synthetic tool call so the step log shows it like agent nodes.
            self._last_node_tool_calls = [
                {
                    "tool_name": "code_executor",
                    "action_name": "run_code",
                    "status": "completed" if result.ok else "error",
                }
            ]
            artifacts = self._capture_code_artifacts(manager, session_id, pre_signatures, result, node, user_id)

        if not result.ok:
            error = (
                f"{result.error_name}: {result.error_value}"
                if result.error_name
                else (result.error_value or "execution error")
            )
            if getattr(result, "sandbox_error", False):
                raise SandboxInfrastructureError(f'Code node "{node.title}" failed: {error}')
            raise ValueError(f'Code node "{node.title}" failed: {error}')

        # The primary produced file becomes the node's pass-by-reference output;
        # it is JSON primitives only ({artifact_id, version, mime_type, filename})
        # so it survives the workflow_runs state-snapshot serialization. Bytes
        # never enter state. A structured decision (optional json_schema) is
        # parsed from stdout and validated through the existing jsonschema path.
        output_value: Any = self._build_code_output(node, result, artifacts, loaded, node_json_schema)

        default_output_key = f"node_{node.id}_output"
        self.state[default_output_key] = output_value
        if config.output_variable:
            self.state[config.output_variable] = output_value
        yield from ()

    @staticmethod
    @contextlib.contextmanager
    def _sandbox_outages(node: WorkflowNode) -> Iterator[None]:
        """Re-raise a sandbox that is gone, full or unreachable as ``SandboxInfrastructureError``."""
        from docsgpt.sandbox.base import SandboxGoneError
        from docsgpt.sandbox.manager import SandboxCapacityError

        try:
            yield
        except (SandboxGoneError, SandboxCapacityError) as exc:
            raise SandboxInfrastructureError(f'Code node "{node.title}" could not reach its sandbox: {exc}') from exc
        except Exception as exc:
            if is_transport_error(exc) and not is_budget_exhausted(exc):
                raise SandboxInfrastructureError(
                    f'Code node "{node.title}" could not reach its sandbox: {exc}'
                ) from exc
            raise

    def _capture_code_artifacts(
        self,
        manager: Any,
        session_id: str,
        pre_signatures: Any,
        result: Any,
        node: WorkflowNode,
        user_id: str,
    ) -> List[Dict[str, Any]]:
        """Persist the files a code node produced as run-scoped artifacts."""
        from docsgpt.sandbox.artifacts_capture import capture_artifacts

        if result.runtime_invalidated:
            # A hard timeout destroyed the workspace runtime, so there is
            # nothing reachable to capture and the timeout below stays primary.
            return []
        if not self.run_persisted:
            # No workflow_runs row backs this run (unsaved/embedded draft): an
            # artifact parented to this run id would be an unreachable orphan
            # (403 on get/download). Skip persistence; the sandbox still ran and
            # ``_build_code_output`` handles the empty-artifacts case.
            return []
        return capture_artifacts(
            manager,
            session_id,
            pre_signatures,
            user_id=user_id,
            workflow_run_id=self.workflow_run_id,
            produced_by={"node_id": node.id, "node_type": NodeType.CODE.value},
        )

    def _build_code_output(
        self,
        node: WorkflowNode,
        result: Any,
        artifacts: List[Dict[str, Any]],
        inputs_loaded: List[str],
        node_json_schema: Optional[Dict[str, Any]],
    ) -> Any:
        """Shape a code node's pass-by-reference output (artifact ref and/or validated decision)."""
        if node_json_schema is not None:
            parsed_success, decision = self._parse_structured_output(result.stdout or "")
            if not parsed_success:
                raise ValueError(
                    f'Code node "{node.title}" must print JSON matching its schema, '
                    "but stdout was not valid JSON"
                )
            self._validate_structured_output(node_json_schema, decision)
            if artifacts:
                # Carry the produced artifact reference alongside the decision so
                # downstream nodes can branch on both.
                if isinstance(decision, dict) and "artifacts" not in decision:
                    decision = {**decision, "artifacts": artifacts}
            return decision
        if artifacts:
            return artifacts[0]
        return {"artifacts": [], "status": "ok"}

    def _materialize_code_inputs(
        self, manager: Any, session_id: str, inputs: List[str], user_id: str
    ) -> List[str]:
        """Stage referenced input artifacts (run-scoped, never cross-tenant) into the workspace."""
        from docsgpt.agents.tools.artifact_ref import resolve_artifact_id
        from docsgpt.core.settings import settings
        from docsgpt.sandbox.artifacts_capture import unique_input_path
        from docsgpt.storage.db.repositories.artifacts import ArtifactsRepository
        from docsgpt.storage.db.session import db_readonly
        from docsgpt.storage.storage_creator import StorageCreator
        from docsgpt.utils import display_filename

        loaded: List[str] = []
        raw_ids = self._resolve_input_artifact_ids(inputs)
        if not raw_ids:
            return loaded
        max_bytes = int(settings.SANDBOX_MAX_INPUT_BYTES or 0)
        storage = StorageCreator.get_storage()
        # Two inputs whose current versions share a filename would clobber each other at the
        # same ``inputs/{name}`` path; track used paths and disambiguate deterministically.
        used_paths: set = set()
        for raw in raw_ids:
            with db_readonly() as conn:
                repo = ArtifactsRepository(conn)
                # A short ref (A1/A2/...) resolves to an id within this run only;
                # the resolved id is re-checked through the run-scoped gate so a ref
                # can never reach another tenant.
                artifact_id = resolve_artifact_id(repo, raw, workflow_run_id=self.workflow_run_id)
                artifact = (
                    repo.get_artifact_in_parent(artifact_id, workflow_run_id=self.workflow_run_id)
                    if artifact_id is not None
                    else None
                )
                if artifact is None:
                    raise ValueError(f"input artifact {raw} not found in this run.")
                version = repo.get_version(artifact_id, artifact["current_version"])
            if not version or not version.get("storage_path"):
                raise ValueError(f"input artifact {artifact_id} has no stored content.")
            declared_size = version.get("size")
            if max_bytes and isinstance(declared_size, (int, float)) and declared_size > max_bytes:
                raise ValueError(
                    f"input artifact {artifact_id} exceeds the {max_bytes}-byte sandbox input limit."
                )
            filename = display_filename(version.get("filename") or artifact_id)
            file_obj = storage.get_file(version["storage_path"])
            try:
                data = file_obj.read(max_bytes + 1) if max_bytes else file_obj.read()
            finally:
                close = getattr(file_obj, "close", None)
                if callable(close):
                    close()
            if max_bytes and len(data) > max_bytes:
                raise ValueError(
                    f"input artifact {artifact_id} exceeds the {max_bytes}-byte sandbox input limit."
                )
            rel_path = unique_input_path(f"inputs/{filename}", used_paths)
            manager.put_file(session_id, rel_path, data)
            loaded.append(rel_path)
        return loaded

    def _node_document_manifest(self, node_config: AgentNodeConfig) -> str:
        """One-line-per-document manifest of the node's selected input documents.

        Appended to the node's system prompt so the model knows the concrete
        refs (``A1``) and filenames it can pass to document/code tools —
        without it, models guess placeholder names ("attached_file") or paste
        file contents inline. Scoped to THIS node's ``input_documents``
        selection, so it never widens per-node document access. Best-effort:
        a resolution failure drops the manifest, never the node.
        """
        from docsgpt.agents.tools.artifact_ref import make_ref, resolve_artifact_id
        from docsgpt.storage.db.repositories.artifacts import ArtifactsRepository
        from docsgpt.storage.db.session import db_readonly

        try:
            raw_ids = self._resolve_input_artifact_ids(node_config.input_documents)
            if not raw_ids:
                return ""
            lines: List[str] = []
            with db_readonly() as conn:
                repo = ArtifactsRepository(conn)
                for raw in raw_ids:
                    artifact_id = resolve_artifact_id(repo, raw, workflow_run_id=self.workflow_run_id)
                    artifact = (
                        repo.get_artifact_in_parent(artifact_id, workflow_run_id=self.workflow_run_id)
                        if artifact_id is not None
                        else None
                    )
                    if artifact is None:
                        continue
                    version = repo.get_version(artifact_id, artifact["current_version"]) or {}
                    ref_seq = (artifact.get("metadata") or {}).get("ref_seq")
                    # Legacy artifacts predate ref_seq; the full id works in every tool.
                    handle = make_ref(int(ref_seq)) if ref_seq else str(artifact_id)
                    filename = version.get("filename") or artifact.get("title") or str(artifact_id)
                    mime = version.get("mime_type") or "application/octet-stream"
                    lines.append(f"- {handle}: {filename} ({mime})")
        except Exception:
            logger.exception("Node document manifest failed; continuing without it")
            return ""
        if not lines:
            return ""
        return (
            "## Input documents for this node\n"
            "These files are staged for this node. Pass a ref (e.g. A1) or the "
            "filename to a document or code tool to read the file:\n" + "\n".join(lines)
        )

    def _materialize_node_attachments(
        self,
        node_config: AgentNodeConfig,
        node_title: str,
        supported_types: List[str],
    ) -> List[Dict[str, Any]]:
        """Resolve a node's selected documents to native/extracted attachment dicts for its LLM."""
        from docsgpt.agents.tools.artifact_ref import resolve_artifact_id
        from docsgpt.core.settings import settings
        from docsgpt.storage.db.repositories.artifacts import ArtifactsRepository
        from docsgpt.storage.db.session import db_readonly

        raw_ids = self._resolve_input_artifact_ids(node_config.input_documents)
        if not raw_ids:
            return []
        if node_config.file_passing == "lines":
            return [
                {"id": entry["artifact_id"], "mime_type": "text/plain", "content": attachment_text(entry)}
                for entry in self._load_documents(raw_ids)
            ]

        supported = set(supported_types)
        supports_images = any(t.startswith("image/") for t in supported)
        max_files = int(settings.WORKFLOW_NODE_NATIVE_MAX_FILES)
        extract_max = int(settings.WORKFLOW_NODE_EXTRACT_MAX_FILES)
        # One wall clock for every blocking parse this node issues. The cap
        # above bounds how MANY parses run; this bounds how LONG they take in
        # total, so N documents cannot serialize N size-scaled windows.
        parse_deadline = time.monotonic() + float(
            settings.WORKFLOW_NODE_EXTRACT_BUDGET_SECONDS
        )
        max_bytes = int(settings.SANDBOX_MAX_INPUT_BYTES)

        # One read-only connection for the whole batch; the resolved-version
        # rows are collected, then storage reads happen outside the DB context.
        resolved: List[tuple] = []
        with db_readonly() as conn:
            repo = ArtifactsRepository(conn)
            for raw in raw_ids:
                # A short ref (A1/...) resolves to an id within this run only; the
                # resolved id is re-checked through the run-scoped gate so a forged
                # or cross-run ref can never reach another tenant's bytes.
                artifact_id = resolve_artifact_id(repo, raw, workflow_run_id=self.workflow_run_id)
                artifact = (
                    repo.get_artifact_in_parent(artifact_id, workflow_run_id=self.workflow_run_id)
                    if artifact_id is not None
                    else None
                )
                if artifact is None:
                    raise ValueError(
                        f'Document "{raw}" for node "{node_title}" was not found in this run.'
                    )
                version = repo.get_version(artifact_id, artifact["current_version"])
                if not version or not version.get("storage_path"):
                    raise ValueError(f"input document {artifact_id} has no stored content.")
                resolved.append((str(artifact_id), artifact, version))

        attachments: List[Dict[str, Any]] = []
        native_count = 0
        extract_count = 0
        dropped_for_cap = 0
        for artifact_id, artifact, version in resolved:
            storage_path = version["storage_path"]
            mime_type = version.get("mime_type") or "application/octet-stream"
            filename = version.get("filename") or artifact.get("title") or artifact_id
            size = version.get("size")
            if isinstance(size, int) and size > max_bytes:
                logger.warning(
                    "Workflow node %s: document %s (%d bytes) exceeds the %d-byte cap; skipping",
                    node_title, artifact_id, size, max_bytes,
                )
                continue

            native_ok = self._is_native_mime(mime_type, supported, supports_images)
            policy = node_config.file_passing
            if policy == "native" and not native_ok:
                raise ValueError(
                    f'Model "{node_config.model_id or self.agent.model_id}" cannot read '
                    f'"{mime_type}" natively for node "{node_title}".'
                )
            go_native = policy == "native" or (policy == "auto" and native_ok)
            if go_native and native_count >= max_files:
                logger.warning(
                    "Workflow node %s: native file cap (%d) reached; extracting %s instead",
                    node_title, max_files, filename,
                )
                go_native = False

            if go_native:
                # No bytes copied: the provider reads them from storage via ``path``.
                attachments.append({"id": artifact_id, "mime_type": mime_type, "path": storage_path})
                native_count += 1
            else:
                # Inline-text mimes are read directly (cheap), and a document whose
                # text was already extracted when its attachment was stored is reused
                # as-is (no parse at all); every other mime routes through the parsing
                # worker -- a blocking, size-scaled per-document call. Cap how many
                # documents a single node sends down THAT path so a node referencing
                # many non-native documents (e.g. the ``*`` token) can't serialize
                # dozens of parses. Inline text and reused text are not capped: they
                # cost no blocking parse, so charging them would starve the budget.
                needs_parse = (
                    artifact_id not in self.preextracted_text
                    and not self._is_inline_text_mime(mime_type)
                )
                if needs_parse:
                    # Count (and gate on) the parse ATTEMPT, not the success: a
                    # timed-out/failed parse is the full-window worst case we must
                    # bound, so it has to consume cap budget too. Otherwise a degraded
                    # parsing backend (every parse fails) never advances the count
                    # and the node keeps issuing blocking parses without limit.
                    if extract_count >= extract_max:
                        dropped_for_cap += 1
                        continue
                    extract_count += 1
                content = self._extract_attachment_text(
                    artifact_id, storage_path, mime_type, filename, max_bytes,
                    size=size, deadline=parse_deadline,
                )
                if content is None:
                    logger.warning(
                        "Workflow node %s: could not extract text from %s; skipping",
                        node_title, filename,
                    )
                    continue
                # A non-native mime routes this through ``_append_unsupported_attachments``,
                # which inlines ``content`` as text in the system prompt.
                attachments.append(
                    {"id": artifact_id, "mime_type": "text/plain", "content": content}
                )
        if dropped_for_cap:
            logger.warning(
                "Workflow node %s: blocking-extract cap (%d) reached; %d document(s) omitted",
                node_title, extract_max, dropped_for_cap,
            )
            attachments.append(
                self._extract_truncation_note(node_title, extract_max, dropped_for_cap)
            )
        return attachments

    def _load_documents(self, raw_ids: List[str]) -> List[Dict[str, Any]]:
        """Read documents as numbered text (once per version) and publish ``state['documents']``.

        Args:
            raw_ids: Artifact ids or short refs of this run.

        Returns:
            Their entries, in ``D#`` order.

        Raises:
            WorkflowDocumentError: A document could not be read whole.
        """
        entries = self._run_documents.load(raw_ids, self._input_document_ids(), self._resolve_user_id())
        current = self.state.get(DOCUMENTS_STATE_KEY)
        # A ``documents`` the workflow wrote itself (a state node, an output
        # variable) is left alone; the node still gets its documents.
        if current is None or current is self._documents_value:
            self._documents_value = list(self._run_documents.entries())
            self.state[DOCUMENTS_STATE_KEY] = self._documents_value
        return entries

    def _load_all_documents(self) -> None:
        """Read every run input document, for a template or code node that reads ``documents``.

        A ``documents`` the workflow set itself is what that reader gets, so
        nothing is read for it.
        """
        current = self.state.get(DOCUMENTS_STATE_KEY)
        if current is not None and current is not self._documents_value:
            return
        ids = self._input_document_ids()
        if ids:
            self._load_documents(ids)
        elif DOCUMENTS_STATE_KEY not in self.state:
            self._documents_value = []
            self.state[DOCUMENTS_STATE_KEY] = self._documents_value

    @staticmethod
    def _check_documents_fit(
        attachments: List[Dict[str, Any]],
        system_prompt: str,
        prompt: str,
        model_id: Optional[str],
        user_id: Optional[str],
    ) -> None:
        """Fail a ``lines`` node whose documents cannot fit its model whole.

        Args:
            attachments: The node's numbered-text attachments.
            system_prompt: The node's system prompt.
            prompt: The node's rendered user prompt.
            model_id: The node's model.
            user_id: Scope for resolving a user's own model.

        Raises:
            DocumentsTooLargeError: The prompt and documents need more tokens
                than the model's window, less the share held for the answer.
        """
        from docsgpt.agents.context_overflow import SAFETY_SHARE
        from docsgpt.core.model_utils import get_token_limit
        from docsgpt.utils import num_tokens_from_string

        window = int(get_token_limit(model_id, user_id=user_id))
        available = window - int(window * SAFETY_SHARE)
        document_tokens = sum(num_tokens_from_string(a.get("content") or "") for a in attachments)
        needed = document_tokens + num_tokens_from_string(system_prompt or "") + num_tokens_from_string(prompt or "")
        if needed <= available:
            return
        raise DocumentsTooLargeError(
            f"the selected documents take about {document_tokens:,} tokens as numbered lines "
            f"({needed:,} with the prompts), more than model \"{model_id}\" can take ({available:,} tokens). "
            "Select fewer documents for this node, or use a model with a larger context window.",
            needed_tokens=needed,
            available_tokens=available,
        )

    @staticmethod
    def _extract_truncation_note(node_title: str, cap: int, dropped: int) -> Dict[str, Any]:
        """Build a non-fatal text attachment flagging documents skipped past the per-node extract cap."""
        content = (
            f'[Notice] Only the first {cap} document(s) for node "{node_title}" were extracted '
            f"to text; {dropped} additional document(s) were omitted to bound execution time. "
            "Reference fewer documents, or use a model that reads them natively."
        )
        return {"id": _EXTRACT_TRUNCATION_ID, "mime_type": "text/plain", "content": content}

    @staticmethod
    def _agent_supported_attachment_types(node_agent: "BaseAgent") -> List[str]:
        """Return the provider's authoritative supported attachment mime types (handler's source)."""
        llm = getattr(node_agent, "llm", None)
        getter = getattr(llm, "get_supported_attachment_types", None)
        if not callable(getter):
            return []
        types = getter()
        return list(types) if isinstance(types, (list, tuple, set)) else []

    @staticmethod
    def _is_native_mime(mime_type: str, supported_types: set, supports_images: bool) -> bool:
        """A mime is native if the model accepts it, or it is a PDF a vision model renders to images."""
        if mime_type in supported_types:
            return True
        return mime_type == "application/pdf" and supports_images

    def _extract_attachment_text(
        self,
        artifact_id: str,
        storage_path: str,
        mime_type: str,
        filename: str,
        max_bytes: int,
        size: Optional[int] = None,
        deadline: Optional[float] = None,
    ) -> Optional[str]:
        """Get an attachment's text: reuse upload-time extraction, else inline text mimes, else parse.

        Args:
            deadline: ``time.monotonic()`` value past which no further blocking
                parse may run, shared across the node's documents.
        """
        from docsgpt.parser.document_reader import truncate_text_head_tail
        from docsgpt.parser.file.base_parser import text_encoding
        from docsgpt.storage.storage_creator import StorageCreator

        # An uploaded chat attachment was already parsed (and possibly OCR'd) when it
        # was stored, so re-parsing it here would repeat the dominant cost of the run
        # for every node that references it. Bounded with the same head+tail window the
        # inline-text path uses.
        preextracted = self.preextracted_text.get(artifact_id)
        if preextracted:
            logger.info(
                "Workflow node: reusing upload-time extraction for %s (%s); skipping re-parse",
                filename,
                artifact_id,
            )
            return truncate_text_head_tail(preextracted)
        if self._is_inline_text_mime(mime_type):
            try:
                data = StorageCreator.get_storage().get_file(storage_path).read()
            except Exception:
                logger.exception("Workflow node: failed to read document bytes for extraction")
                return None
            # Defensive size gate: a NULL/missing version size skips the pre-read cap,
            # so re-check the actual bytes before inlining.
            if len(data) > max_bytes:
                logger.warning(
                    "Workflow node: document at %s (%d bytes) exceeds the %d-byte cap; skipping",
                    storage_path, len(data), max_bytes,
                )
                return None
            try:
                text = data.decode(text_encoding(data), errors="replace")
            except Exception:
                return None
            # Bound the inlined text to a head+tail window so a large-but-under-cap
            # text file can't blow the context (the parse branch is already bounded).
            return truncate_text_head_tail(text)
        # Non-text mimes parse via the dedicated parsing queue (works on any backend,
        # no sandbox): the worker re-resolves the artifact run-scoped and reads its bytes.
        return self._parse_document_text(artifact_id, size=size, deadline=deadline)

    def _parse_document_text(
        self,
        artifact_id: str,
        size: Optional[int] = None,
        deadline: Optional[float] = None,
    ) -> Optional[str]:
        """Enqueue ``parse_document`` for this run and await the size-scaled markdown; None on failure.

        Args:
            artifact_id: Run-scoped artifact to parse.
            size: Stored byte size, used to scale the per-document window.
            deadline: ``time.monotonic()`` value the await must not outlive,
                shared with the node's other documents.
        """
        from celery.exceptions import TimeoutError as CeleryTimeoutError

        from docsgpt.api.user.tasks import (
            parse_document,
            parse_task_time_limits,
            parse_timeout_for_size,
        )
        from docsgpt.core.settings import settings

        user_id = self._resolve_user_id()
        if not user_id:
            return None
        options = {"output": "markdown", "include_tables": False, "persist": False}
        queue = settings.DOCUMENT_PARSE_QUEUE
        # OCR cost scales with pages, so the window grows with the document's size
        # (floored at DOCUMENT_PARSE_TIMEOUT); the task's per-call time limits are
        # raised to match, else the worker would self-terminate mid-parse.
        timeout = parse_timeout_for_size(size)
        if deadline is not None:
            timeout = min(timeout, deadline - time.monotonic())
            if timeout <= 0:
                logger.warning(
                    "Workflow node: parse budget exhausted; skipping %s", artifact_id
                )
                return None
        from docsgpt.quotas.payer import with_billing

        try:
            async_result = parse_document.apply_async(
                # The parse may OCR a scan: it bills the run that reads the document.
                args=[artifact_id, {"workflow_run_id": self.workflow_run_id}, user_id, with_billing(options)],
                queue=queue,
                **parse_task_time_limits(timeout),
            )
            # A workflow can run inside a Celery worker (scheduled runs / webhooks).
            # In a prefork worker ``task_join_will_block()`` is process-wide, so the
            # default ``disable_sync_subtasks=True`` makes ``get()`` raise RuntimeError
            # ("Never call result.get() within a task!"). The dedicated parsing queue +
            # separate workers already avoid the real self-deadlock, so opt out
            # explicitly (mirrors docsgpt/agents/tools/read_document.py).
            result = async_result.get(timeout=timeout, disable_sync_subtasks=False)
        except (CeleryTimeoutError, TimeoutError):
            logger.warning("Workflow node: document parse timed out for %s", artifact_id)
            return None
        except Exception:
            logger.exception("Workflow node: document parse failed")
            return None
        if isinstance(result, dict) and result.get("status") == "ok":
            content = result.get("content")
            return content if isinstance(content, str) else None
        return None

    @staticmethod
    def _is_inline_text_mime(mime_type: str) -> bool:
        """Already-text formats are inlined directly (no Docling round-trip)."""
        return is_inline_text_mime(mime_type)

    def _resolve_input_artifact_ids(self, inputs: List[str]) -> List[str]:
        """Resolve node ``inputs`` (refs/ids, ``*`` token, or state vars holding a ref or a list of refs)."""
        resolved: List[str] = []
        for raw in inputs or []:
            if not isinstance(raw, str) or not raw.strip():
                continue
            name = raw.strip()
            # ``*`` / ``input_documents`` expands to every run input document.
            if name in ("*", "input_documents"):
                resolved.extend(self._input_document_ids())
                continue
            # ``documents`` before anything has read it means the run's input
            # documents, which is what it will hold once read.
            if name == DOCUMENTS_STATE_KEY and DOCUMENTS_STATE_KEY not in self.state:
                resolved.extend(self._input_document_ids())
                continue
            # An exact key first: an output variable is stored as written,
            # padding included.
            ref = self.state[raw] if raw in self.state else self.state.get(name)
            if isinstance(ref, dict) and ref.get("artifact_id"):
                resolved.append(str(ref["artifact_id"]))
            elif isinstance(ref, list):
                # A state var holding a list of ref dicts (e.g. input_documents).
                for item in ref:
                    if isinstance(item, dict) and item.get("artifact_id"):
                        resolved.append(str(item["artifact_id"]))
            else:
                resolved.append(name)
        # Dedup preserving order so ``["*", "A1"]`` / duplicate refs don't attach twice.
        return list(dict.fromkeys(resolved))

    def _input_document_ids(self) -> List[str]:
        """Return the artifact ids of every ref in ``state['input_documents']``."""
        docs = self.state.get("input_documents")
        if not isinstance(docs, list):
            return []
        return [str(d["artifact_id"]) for d in docs if isinstance(d, dict) and d.get("artifact_id")]

    def _session_id(self) -> str:
        """Sanitize the run id into the sandbox-gateway charset for the session key."""
        return _SESSION_ID_RE.sub("-", str(self.workflow_run_id)) or str(uuid.uuid4())

    def _json_safe_state(self, include_documents: bool = False) -> Dict[str, Any]:
        """Project ``self.state`` to a JSON-safe dict (the code node reads it from state.json).

        ``chat_history`` is excluded: it is the *caller's* full conversation, and a
        code node (authored by the workflow owner, who may differ from the runner
        in a shared agent) has no legitimate need for it. Since sandbox egress is
        open by design, staging it would let owner-authored code exfiltrate the
        runner's conversation. Node outputs and ``query`` are still exposed.

        The documents' numbered text (``documents``, as the engine published
        it) is left out for the same reason unless the node asked for it.

        Args:
            include_documents: Whether the node listed ``documents`` in its inputs.
        """
        projection: Dict[str, Any] = {}
        for key, value in self.state.items():
            if not isinstance(key, str):
                continue
            normalized_key = key.strip()
            if not normalized_key or normalized_key in _CODE_STATE_EXCLUDED_KEYS:
                continue
            if not include_documents and self._is_published_documents(normalized_key, value):
                continue
            projection[normalized_key] = value
        return projection

    def _preview_shows_detail(self, prompt_id: Optional[str]) -> bool:
        """Whether this run's stream may show a failed step prompt's detail rather than its short reason.

        Only the builder's Preview does, and for a saved prompt only when its
        caller may read that prompt's text (``may_read_prompt_text``): a
        workflow's editor previews as its owner, so a step can render a prompt
        the editor is not allowed to open. A check that fails withholds it.

        Args:
            prompt_id: The saved prompt the detail describes, or None for the
                step's own text or a preset.

        Returns:
            True to show the detail.
        """
        if not self.show_prompt_detail:
            return False
        if prompt_id is None:
            return True
        from docsgpt.api.user.workflow_runs.access import may_read_prompt_text
        from docsgpt.storage.db.session import db_readonly

        token = getattr(self.agent, "decoded_token", None)
        caller = token.get("sub") if isinstance(token, dict) else None
        try:
            with db_readonly() as conn:
                return may_read_prompt_text(conn, SimpleNamespace(decoded_token=token), prompt_id, caller)
        except Exception:
            logger.warning("Could not check access to workflow step prompt %s; showing its short reason", prompt_id)
            return False

    def _resolve_user_id(self) -> Optional[str]:
        """Resolve the run's owner for artifact ownership/quota accounting."""
        user_id = getattr(self.agent, "user", None)
        if user_id:
            return user_id
        token = getattr(self.agent, "decoded_token", None)
        if isinstance(token, dict):
            return token.get("sub")
        return None

    def _resolve_code_timeout(self, requested: Optional[int]) -> float:
        """Return the wall-clock cap a Code node's run gets.

        The node takes the same bounds as the Code Executor tool: no timeout, or one that is not a positive
        whole number, gets ``SANDBOX_EXEC_TIMEOUT``; an explicit one is honoured up to
        ``SANDBOX_EXEC_MAX_TIMEOUT`` (never below the default).

        Args:
            requested: The node's ``timeout`` setting, or None.

        Returns:
            The cap in seconds.
        """
        from docsgpt.core.settings import settings

        default = float(settings.SANDBOX_EXEC_TIMEOUT)
        most = max(float(settings.SANDBOX_EXEC_MAX_TIMEOUT), default)
        if requested is None:
            return default
        try:
            parsed = int(requested)
        except (TypeError, ValueError):
            return default
        return float(min(parsed, most)) if parsed > 0 else default

    def _execute_state_node(
        self, node: WorkflowNode
    ) -> Generator[Dict[str, str], None, None]:
        config = node.config.get("config", node.config)
        for op in config.get("operations", []):
            expression = op.get("expression", "")
            target_variable = op.get("target_variable", "")
            if expression and target_variable:
                self.state[target_variable] = evaluate_cel(expression, self.state)
        yield from ()

    def _execute_condition_node(
        self, node: WorkflowNode
    ) -> Generator[Dict[str, str], None, None]:
        config = ConditionNodeConfig(**node.config.get("config", node.config))
        if config.mode == "ai":
            self._condition_result = self._decide_branch(node, config)
            return
        matched_handle = None
        matched_label = "else"
        failed_cases: List[Dict[str, str]] = []

        for index, case in enumerate(config.cases):
            if not case.expression.strip():
                continue
            # The builder labels an unnamed case by its row: "Condition 2".
            label = (case.name or "").strip() or f"Condition {index + 1}"
            try:
                if evaluate_cel(case.expression, self.state):
                    matched_handle = case.source_handle
                    matched_label = label
                    break
            except CelEvaluationError as exc:
                # Still treated as not matching ("missing variable means else"), but no longer silently.
                logger.warning(
                    'Workflow condition "%s" (%s): case "%s" failed and was skipped: %s',
                    node.title, node.id, label, exc,
                )
                failed_cases.append({"case": label, "error": str(exc)})

        output_key = f"node_{node.id}_output"
        if failed_cases:
            self.state[output_key] = {"branch": matched_label, "failed_cases": failed_cases}
        else:
            # A node visited again (a cycle) must not show an earlier pass's failures. The step's delta
            # records the removal as None (``_state_delta``); live state has no output, as on a first clean pass.
            self.state.pop(output_key, None)
        self._condition_result = matched_handle or "else"
        yield from ()

    def _decide_branch(self, node: WorkflowNode, config: ConditionNodeConfig) -> str:
        """Ask the decision model which branch fits the input.

        A model that reads each option on its own pass (v0.3) gives every branch its own probability of fitting
        (``fits``), so it is asked about the branches alone: a built-in ``other`` would be judged without seeing
        the branches it stands against, and fit almost any input. A model without ``fits`` (v0.2, v0.1), and a
        node with a single branch, still get ``other``.

        Returns:
            The chosen branch's handle, or ``else`` when the model picks ``other``, is less sure than
            ``min_confidence`` (compared with the chosen branch's calibrated probability), or, with the node's
            ``else_when_no_fit`` on and a model that gives ``fits``, when the chosen branch's ``fits`` is under
            ``fit_threshold``.
        """
        from docsgpt import decisions

        handles: Dict[str, str] = {}
        criteria: Dict[str, str] = {}
        seen: set = set()
        for case in config.cases:
            name = (case.name or "").strip()
            if not name:
                continue
            key = branch_key(name)
            if key == AI_DECISION_NO_MATCH or key in seen:
                raise WorkflowDecisionError(f'AI decision has a branch named "{name}" twice or "other".')
            seen.add(key)
            handles[name] = case.source_handle
            criteria[name] = (case.description or "").strip() or name
        if not handles:
            raise WorkflowDecisionError("AI decision needs at least one branch with a name.")
        if len(handles) > AI_DECISION_MAX_BRANCHES:
            raise WorkflowDecisionError(f"AI decision has more than {AI_DECISION_MAX_BRANCHES} branches.")
        with_other = len(handles) == 1 or not decisions.gives_fits()
        text = self._format_template(config.prompt_template) if config.prompt_template else self.state.get("query", "")
        instructions = config.instructions.strip() or _DECISION_QUESTION
        started = time.monotonic()
        decision = self._ask_branch(str(text), instructions, criteria, with_other, started)
        if not with_other and decision.fits("branch") is None:
            # The server turned out to run a model without ``fits`` (``gives_fits`` assumed one before its first
            # probe): ask again with ``other``, the no-match option that model reads.
            decision = self._ask_branch(str(text), instructions, criteria, True, started)

        chosen, confidence = decision.top("branch")
        fits = decision.fits("branch")
        fitting = not (config.else_when_no_fit and fits is not None) or fits.get(chosen, 0.0) >= config.fit_threshold
        taken = chosen if chosen in handles and fitting and confidence >= config.min_confidence else None
        output: Dict[str, Any] = {
            "branch": taken,
            "confidence": round(confidence, 4),
            "probabilities": {name: round(p, 4) for name, p in decision.probs("branch").items()},
        }
        if fits is not None:
            output["fits"] = {name: round(p, 4) for name, p in fits.items()}
        if decision.truncated:
            output["truncated"] = True
        self.state[f"node_{node.id}_output"] = output
        if config.output_variable:
            self.state[config.output_variable] = output
        return handles[taken] if taken else "else"

    def _ask_branch(self, text: str, instructions: str, branches: Dict[str, str], with_other: bool,
                    started: float):
        """One AI decision call, within what is left of ``_DECISION_TIMEOUT_SECONDS`` since ``started``.

        Raises:
            WorkflowDecisionError: The decision model is off.
            DecisionUnavailableError: It did not answer in time.
        """
        from docsgpt import decisions
        from docsgpt.decisions.features import WORKFLOW_DECISION

        criteria = {**branches, AI_DECISION_NO_MATCH: _DECISION_NO_MATCH_TEXT} if with_other else dict(branches)
        question = {"type": "choice", "instructions": instructions, "criteria": criteria}
        request = decisions.Request(decisions.states.text(text), {"branch": question})
        scheduled = getattr(self.agent, "endpoint", None) == "schedule"
        left = _DECISION_TIMEOUT_SECONDS - (time.monotonic() - started)
        result = decisions.decide_batch(
            [request],
            feature=WORKFLOW_DECISION,
            budget=decisions.Budget.background(left) if scheduled else decisions.Budget.hot(left),
        )
        left = _DECISION_TIMEOUT_SECONDS - (time.monotonic() - started)
        if result[0] is None and result.reasons[0] == "loading" and left > 0:
            # A hot call never waits for the model to load; the background lane waits for the rest of the window.
            result = decisions.decide_batch(
                [request], feature=WORKFLOW_DECISION, budget=decisions.Budget.background(left)
            )
        decision = result[0]
        if decision is None:
            reason = result.reasons[0] or result.status
            if reason == "off":
                raise WorkflowDecisionError("AI decision needs the decision model, which is off here.")
            raise DecisionUnavailableError(f"The decision model did not answer ({reason}).")
        return decision

    def _execute_end_node(
        self, node: WorkflowNode
    ) -> Generator[Dict[str, str], None, None]:
        config = node.config.get("config", node.config)
        output_template = str(config.get("output_template", ""))
        if output_template:
            formatted_output = self._format_template(output_template)
            # A prior streaming node's text otherwise runs straight into the
            # end-node output ("...enterprise growth.Sales analysis complete");
            # insert the same paragraph break streamed nodes use between each
            # other so the segments stay readable.
            #
            # In pieces under the event limit: one event per template would
            # put a whole rendered document on a single stream line.
            for index, chunk in enumerate(_answer_chunks(formatted_output)):
                yield from self._stream_answer({"answer": chunk}, new_paragraph=index == 0)

    def _execute_ask_person_node(
        self, node: WorkflowNode
    ) -> Generator[Dict[str, Any], None, None]:
        """Read an Ask a Person step and render what the person reads; ``_walk`` then stops the run there.

        The message and each field's "Starts as" are rendered with the run's
        state, once, now. Nothing is written here: the run is saved
        ``waiting`` and the request made by :meth:`_stop_to_ask`, after the
        step's span closes.

        Raises:
            WorkflowAskPersonError: The step is in a loop body, or its settings can't be read.
        """
        title = node.title or "Ask a Person"
        if self._loop_item is not None:
            raise WorkflowAskPersonError(
                f'"{title}" asks a person, which a loop body can\'t do: its items run side by side. '
                "Move the step out of the loop."
            )
        raw = node.config.get("config", node.config) if isinstance(node.config, dict) else {}
        raw = raw if isinstance(raw, dict) else {}
        try:
            # An explicit null means the default, as an omitted key does.
            config = AskPersonNodeConfig(**{key: value for key, value in raw.items() if value is not None})
        except ValidationError as exc:
            problem = exc.errors()[0].get("msg") if exc.errors() else str(exc)
            raise WorkflowAskPersonError(
                f'"{title}" is not set up right ({problem}). Fix the step in the workflow builder.'
            ) from exc
        fields = []
        for spec in config.fields:
            field = spec.model_dump()
            field["default"] = self._format_template(spec.default) if spec.default else ""
            fields.append(field)
        self._pending_ask = {
            "config": config,
            "title": title,
            "message": self._format_template(config.message) if config.message else "",
            "fields": fields,
        }
        yield from ()

    def _stop_to_ask(
        self, node: WorkflowNode, log_entry: Dict[str, Any], pre_state: Dict[str, Any], step_count: int
    ) -> Dict[str, Any]:
        """Stop the run at an Ask a Person step: save it ``waiting`` and make the request.

        The step's log entry is kept as ``waiting`` (it becomes completed when
        the run resumes). The run's agent does the writing
        (``pause_for_person``): the run row first, then the request, so an
        answer never reaches a run that is not yet waiting for it.

        Args:
            node: The Ask a Person node.
            log_entry: The step's log entry.
            pre_state: State before the step.
            step_count: Steps made so far, this one included.

        Returns:
            The ``person_request`` event the stream carries.

        Raises:
            WorkflowAskPersonError: The run can't wait (no saved run row, or no agent able to save it).
        """
        ask, self._pending_ask = self._pending_ask, None
        pause = getattr(self.agent, "pause_for_person", None)
        if not callable(pause) or not self.run_persisted:
            raise WorkflowAskPersonError(
                f'"{ask["title"]}" waits for a person, which needs the workflow saved: save it, then run it again.'
            )
        log_entry["status"] = ExecutionStatus.WAITING.value
        log_entry["state_delta"] = self._state_delta(pre_state)
        self.execution_log.append(log_entry)
        # The run's sandbox session closes now, before the request can be answered: a resume opens a session
        # under the same id, and this engine's own cleanup must not tear that one down.
        self._close_sandbox()
        self._sandbox_handed_on = True
        try:
            event, request = pause(node=node, step_count=step_count, **ask)
        except Exception:
            # The step failed instead; ``_walk`` logs it as failed.
            self.execution_log.pop()
            log_entry["status"] = ExecutionStatus.RUNNING.value
            self._sandbox_handed_on = False
            raise
        self.paused = {"node_id": node.id, "request_id": str(request["id"]), "step_count": step_count}
        return event

    def _execute_loop_node(
        self, node: WorkflowNode
    ) -> Generator[Dict[str, Any], None, None]:
        """Run the loop's body once per item of a state list and store the results in item order.

        Each item runs on its own copy of the state, so items never see each
        other's writes and the item variable never reaches the parent state.
        Only ``node_<id>_output`` and ``output_variable`` are written back.
        """
        from docsgpt.core.settings import settings

        title = node.title or "Loop"
        if self._loop_item is not None:
            raise WorkflowLoopError(f'Loop "{title}" is inside another loop; loops cannot be nested.')
        raw_config = node.config.get("config", node.config)
        # An explicit null means the default, as an omitted key does.
        config = LoopNodeConfig(**{key: value for key, value in raw_config.items() if value is not None})
        item_variable = (config.item_variable or "").strip()
        if not _IDENTIFIER_RE.match(item_variable) or item_variable in LOOP_RESERVED_VARIABLES:
            raise WorkflowLoopError(f'Loop "{title}" cannot use "{item_variable}" as its item variable.')
        items = self._loop_items(config.items, title)
        max_items = min(config.max_items, int(settings.WORKFLOW_LOOP_MAX_ITEMS))
        if len(items) > max_items:
            raise WorkflowLoopError(f'Loop "{title}" got {len(items)} items; it accepts at most {max_items}.')
        entry = self.graph.get_body_entry(node.id)
        if entry is None:
            raise WorkflowLoopError(f'Loop "{title}" needs a body with one first node.')

        item_logs: List[Optional[Dict[str, Any]]] = [None] * len(items)
        results: List[Any] = [None] * len(items)
        failures: Dict[int, str] = {}
        if items:
            yield from self._run_loop_items(node, config, item_variable, entry, items, results, failures, item_logs)
        # Set after the items ran: a node's state resets this before it starts.
        self._last_loop_items = item_logs

        if failures and config.on_item_error == "fail":
            # Name the item that failed, not one the failure only stopped.
            causes = [i for i, message in failures.items() if message != _ITEM_STOPPED_MESSAGE]
            index = min(causes or failures)
            guardrail = (item_logs[index] or {}).get("guardrail")
            if guardrail:
                raise WorkflowStepBlockedError(failures[index], guardrail)
            model_step = (item_logs[index] or {}).get("model_step")
            raise WorkflowLoopError(
                f'Loop "{title}": item {index + 1} of {len(items)} failed: {failures[index]}',
                model_params={"step": model_step, "loop": title, "item": index + 1, "total": len(items)}
                if model_step else None,
            )
        if config.on_item_error == "skip":
            output: List[Any] = [result for index, result in enumerate(results) if index not in failures]
        else:
            output = [
                {"error": failures[index]} if index in failures else result
                for index, result in enumerate(results)
            ]
        self.state[f"node_{node.id}_output"] = output
        if config.output_variable:
            self.state[config.output_variable] = output

    def _run_loop_items(
        self,
        node: WorkflowNode,
        config: LoopNodeConfig,
        item_variable: str,
        entry: WorkflowNode,
        items: List[Any],
        results: List[Any],
        failures: Dict[int, str],
        item_logs: List[Optional[Dict[str, Any]]],
    ) -> Generator[Dict[str, Any], None, None]:
        """Run every item on a bounded pool, relaying each item's events as they arrive.

        Fills ``results``, ``failures`` and ``item_logs`` by item index. With
        ``on_item_error: fail`` the first failure stops the items not yet
        started and the running ones at their next node.

        A loop set to one item at a time lets its steps write to the chat. Its
        own setting decides, not the number that ends up running at once, so
        the length of a list or the instance's cap never changes what a chat shows.
        """
        from docsgpt.core.settings import settings

        count = len(items)
        streams = config.concurrency == 1
        concurrency = max(1, min(config.concurrency, int(settings.WORKFLOW_LOOP_MAX_CONCURRENCY), count))
        cancel = threading.Event()
        events: "queue.Queue[Any]" = queue.Queue()
        item_docs: Dict[int, List[Dict[str, Any]]] = {}
        done_marker = object()

        def run_item(index: int, item: Any) -> None:
            started = datetime.now(timezone.utc)
            status, error, result = ExecutionStatus.COMPLETED, None, None
            error_detail: Optional[str] = None
            error_prompt_id: Optional[str] = None
            model_step: Optional[str] = None
            guardrail: Optional[Dict[str, Any]] = None
            child: Optional[WorkflowEngine] = None
            try:
                events.put(self._loop_item_event(node, index, count, "running"))
                child = self._loop_child(node, index, count, cancel, streams=streams)
                child.state[item_variable] = copy.deepcopy(item)
                for event in child._walk(entry.id, dict(child.state)):
                    events.put(event)
                result = child._loop_item_result(config.result_variable)
            except _LoopItemFailed as exc:
                status, error = ExecutionStatus.FAILED, exc.message
                error_detail, error_prompt_id = exc.detail, exc.prompt_id
                model_step, guardrail = exc.model_step, exc.guardrail
                if config.on_item_error == "fail":
                    # At once, not when the relay reaches this item's marker:
                    # an earlier success marker would otherwise start a new item.
                    cancel.set()
            except _LoopItemCancelled:
                status, error = ExecutionStatus.FAILED, _ITEM_STOPPED_MESSAGE
            except Exception as exc:
                logger.exception("Loop item %s of node %s failed", index, node.id)
                status, error = ExecutionStatus.FAILED, sanitize_api_error(exc)
                if config.on_item_error == "fail":
                    cancel.set()
            finally:
                # Always sent: the relay below waits for one marker per started item.
                completed = datetime.now(timezone.utc)
                log = {
                    "item_index": index,
                    "status": status.value,
                    "error": error,
                    "started_at": started,
                    "completed_at": completed,
                    "duration_ms": int((completed - started).total_seconds() * 1000),
                    "steps": child.execution_log if child is not None else [],
                }
                if error_detail is not None:
                    log["error_detail"] = error_detail
                    if error_prompt_id is not None:
                        log["error_prompt_id"] = error_prompt_id
                if model_step is not None:
                    log["model_step"] = model_step
                if guardrail is not None:
                    log["guardrail"] = guardrail
                if child is not None and child._item_docs:
                    item_docs[index] = child._item_docs
                events.put((done_marker, index, status, error, result, log))

        pool = ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="workflow-loop")
        pending = iter(enumerate(items))
        running = 0
        finished = False
        # Whether the running item sent text, in a loop that streams.
        item_has_text = False

        def submit_next() -> bool:
            nonlocal running
            next_item = next(pending, None)
            if next_item is None:
                return False
            # Pool threads don't inherit context variables: carry the trace
            # (item spans nest under this step), log context and run deadline.
            ctx = contextvars.copy_context()
            pool.submit(ctx.run, tracing.wrap(run_item), *next_item)
            running += 1
            return True

        try:
            # Items are handed out one per free slot rather than queued up
            # front, so nothing new starts once a failure has stopped the loop.
            while running < concurrency and submit_next():
                pass
            while running:
                message = events.get()
                if not (isinstance(message, tuple) and message and message[0] is done_marker):
                    if message.get("answer"):
                        # The next item, and whatever follows the loop, starts a new paragraph.
                        self._has_streamed = True
                        if str(message["answer"]).strip():
                            item_has_text = True
                    yield message
                    continue
                _, index, status, error, result, log = message
                running -= 1
                item_logs[index] = log
                if status == ExecutionStatus.FAILED:
                    failures[index] = error
                    if config.on_item_error == "fail":
                        cancel.set()
                else:
                    results[index] = result
                if item_has_text and status == ExecutionStatus.FAILED and config.on_item_error != "fail":
                    # The run goes on, so the answer itself says that this item's text was cut.
                    # Plain text whatever the step wrote: beside it, JSON is no longer the whole answer.
                    yield {"answer": "\n\n"}
                    yield {"answer": _failed_item_line(index, count, error)}
                item_has_text = False
                # The loop's output and its own error keep the short reason; the
                # Preview's item event shows a failed prompt's detail.
                shown = log.get("error_detail") if self._preview_shows_detail(log.get("error_prompt_id")) else None
                yield self._loop_item_event(node, index, count, status.value, shown or error)
                if not cancel.is_set():
                    submit_next()
            finished = True
            # After the loop, ``{{ source.* }}`` reads every item's documents.
            if item_docs:
                self.agent.retrieved_docs = [doc for index in sorted(item_docs) for doc in item_docs[index]]
        finally:
            if not finished:
                # The stream closed mid-loop: start nothing more; running items
                # stop at their next node (a Stop also interrupts their calls).
                cancel.set()
            # Always wait: the run's sandbox session closes after this returns,
            # and a running item must not use or reopen it after that.
            pool.shutdown(wait=True)

    @staticmethod
    def _loop_item_event(
        node: WorkflowNode, index: int, count: int, status: str, error: Optional[str] = None
    ) -> Dict[str, Any]:
        """A ``workflow_loop_item`` event: one item of a loop started or ended."""
        event: Dict[str, Any] = {
            "type": "workflow_loop_item",
            "node_id": node.id,
            "item_index": index,
            "item_count": count,
            "status": status,
        }
        if error:
            event["error"] = error
        return event

    def _loop_child(
        self, node: WorkflowNode, index: int, count: int, cancel: threading.Event, *, streams: bool = False
    ) -> "WorkflowEngine":
        """An engine for one loop item: this run's ids and sandbox, a copy of its state.

        Args:
            node: The loop.
            index: The item's place in the list.
            count: How many items the list has.
            cancel: Set to stop the item at its next node.
            streams: Whether the item's steps may write to the chat.

        Returns:
            The item's engine.
        """
        child = WorkflowEngine(self.graph, self.agent, workflow_run_id=self.workflow_run_id)
        child.run_persisted = self.run_persisted
        child.show_prompt_detail = self.show_prompt_detail
        child.preextracted_text = self.preextracted_text
        child._sandbox_lock = self._sandbox_lock
        child.node_token_usage = self.node_token_usage
        child._token_usage_lock = self._token_usage_lock
        child._loop_item = {"parent_node_id": node.id, "item_index": index, "item_count": count}
        child._loop_cancel = cancel
        child._loop_streams = streams
        child._has_streamed = self._has_streamed
        # Deep: a template can mutate a nested value in place (``append``),
        # which would otherwise reach the parent and the other items.
        child.state = copy.deepcopy(self.state)
        # One registry for the whole run, so an item never parses a document
        # again; the copied ``documents`` stays the engine's (snapshots drop
        # its text, code nodes get it only on request).
        child._run_documents = self._run_documents
        if self._is_published_documents(DOCUMENTS_STATE_KEY, self.state.get(DOCUMENTS_STATE_KEY)):
            child._documents_value = child.state[DOCUMENTS_STATE_KEY]
        return child

    def _loop_item_result(self, result_variable: Optional[str]) -> Any:
        """An item's result: ``result_variable`` if set, else the last body node's output.

        A rule-based If / Else step's output only reports cases that failed, so it is never the result.
        """
        if result_variable:
            return self.state.get(result_variable)
        for log in reversed(self.execution_log):
            if log.get("node_type") == NodeType.CONDITION.value and not self._is_ai_condition(log["node_id"]):
                continue
            key = f"node_{log['node_id']}_output"
            if key in self.state:
                return self.state[key]
        return None

    def _is_ai_condition(self, node_id: str) -> bool:
        """Whether the If / Else step ``node_id`` runs in AI mode, where its output is the decision."""
        node = self.graph.get_node_by_id(node_id)
        if node is None:
            return False
        config = node.config.get("config", node.config)
        return isinstance(config, dict) and config.get("mode") == "ai"

    def _loop_items(self, path: str, title: str) -> List[Any]:
        """Resolve a loop's ``items`` state path to its list.

        Dotted segments read dict keys and list indexes; a leading ``agent.``
        is accepted as in templates. A string holding a JSON array (an agent
        node without a schema) is parsed.
        """
        path = (path or "").strip()
        if not path:
            raise WorkflowLoopError(f'Loop "{title}" has no items to read.')
        parts = path.split(".")
        if parts[0] == "agent" and "agent" not in self.state and len(parts) > 1:
            parts = parts[1:]
        value: Any = self.state
        for part in parts:
            if isinstance(value, dict) and part in value:
                value = value[part]
            elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
                value = value[int(part)]
            else:
                raise WorkflowLoopError(f'Loop "{title}": "{path}" is not in the workflow state.')
        if isinstance(value, str) and value.strip().startswith("["):
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                # Not JSON after all: the check below reports it as a string.
                pass
        if not isinstance(value, list):
            raise WorkflowLoopError(
                f'Loop "{title}": "{path}" is {type(value).__name__}, not a list.'
            )
        return value

    def _parse_structured_output(self, raw_response: str) -> tuple[bool, Optional[Any]]:
        normalized_response = raw_response.strip()
        if not normalized_response:
            return False, None

        try:
            return True, json.loads(normalized_response)
        except json.JSONDecodeError:
            pass

        # Some models wrap structured output in a ```json ... ``` fence or add
        # prose around it; recover the JSON object/array before giving up so a
        # well-formed-but-fenced response still validates.
        candidate = self._strip_json_fence(normalized_response)
        if candidate is not None:
            try:
                return True, json.loads(candidate)
            except json.JSONDecodeError:
                pass

        logger.warning(
            "Workflow agent returned structured output that was not valid JSON"
        )
        return False, None

    @staticmethod
    def _strip_json_fence(text: str) -> Optional[str]:
        """Extract the JSON payload from a fenced/prose-wrapped response, or None."""
        fence = re.search(r"```(?:json)?\s*(.*?)\s*```", text, re.DOTALL)
        if fence:
            return fence.group(1).strip()
        # Fall back to the outermost {...} or [...] span, choosing whichever
        # bracket opens first. Fixing the order to "{" before "[" would slice a
        # top-level array (``[{...},{...}]``) from its first "{" to its last "}",
        # dropping the array framing (invalid JSON) or extracting an inner object
        # that parses as silently-wrong structured data.
        best: Optional[str] = None
        best_start = -1
        for open_ch, close_ch in (("{", "}"), ("[", "]")):
            start = text.find(open_ch)
            end = text.rfind(close_ch)
            if start != -1 and end > start and (best_start == -1 or start < best_start):
                best_start = start
                best = text[start : end + 1]
        return best

    def _normalize_node_json_schema(
        self, schema: Optional[Dict[str, Any]], node_title: str
    ) -> Optional[Dict[str, Any]]:
        if schema is None:
            return None
        try:
            return normalize_json_schema_payload(schema)
        except JsonSchemaValidationError as exc:
            raise ValueError(
                f'Invalid JSON schema for node "{node_title}": {exc}'
            ) from exc

    def _validate_structured_output(self, schema: Dict[str, Any], output_value: Any) -> None:
        if jsonschema is None:
            logger.warning(
                "jsonschema package is not available, skipping structured output validation"
            )
            return

        try:
            normalized_schema = normalize_json_schema_payload(schema)
        except JsonSchemaValidationError as exc:
            raise ValueError(f"Invalid JSON schema: {exc}") from exc

        try:
            jsonschema.validate(instance=output_value, schema=normalized_schema)
        except jsonschema.exceptions.ValidationError as exc:
            raise InvalidNodeOutputError(f"Structured output did not match schema: {exc.message}") from exc
        except jsonschema.exceptions.SchemaError as exc:
            raise ValueError(f"Invalid JSON schema: {exc.message}") from exc

    def _format_template(self, template: str) -> str:
        # ``documents`` is filled on first use: a template that reads it gets
        # every run input document as numbered text.
        if self._template_engine.references_variable(template, DOCUMENTS_STATE_KEY, via={"agent"}):
            self._load_all_documents()
        context = self._build_template_context()
        try:
            return self._template_engine.render(template, context)
        except TemplateRenderError as e:
            logger.warning(
                "Workflow template rendering failed, using raw template: %s", str(e)
            )
            return template

    def _node_system_prompt(self, node_config: AgentNodeConfig) -> tuple[str, Optional[str]]:
        """The unrendered system prompt a step runs: its saved prompt, else its own text.

        A saved prompt (``prompt_id``) resolves as the workflow's owner, like an
        agent's prompt: one the owner can't use still runs while the editor who
        attached it (its sponsor) qualifies, and otherwise falls back to the
        ``default`` preset (``authorized_prompt_id``). A prompt that can't be
        read falls back to the same preset rather than failing the step.

        Args:
            node_config: The step's configuration.

        Returns:
            The prompt text, before rendering, and the id of the saved prompt it
            is: None for the step's own text or a preset, whose text anyone who
            may open the workflow may read.
        """
        prompt_id = (node_config.prompt_id or "").strip()
        if not prompt_id:
            return node_config.system_prompt, None
        # Lazy: the chat service pulls in the API package.
        from docsgpt.api.answer.services import stream_processor

        resolved = stream_processor.authorized_prompt_id(
            prompt_id, self._workflow_owner_id(), getattr(self.agent, "workflow_row", None), holder_type="workflow",
        )
        try:
            text = stream_processor.get_prompt(resolved)
        except Exception:
            logger.warning("Workflow step prompt %s could not be read; using the default prompt", resolved)
            return stream_processor.get_prompt("default"), None
        return text, None if stream_processor.is_preset_prompt_id(resolved) else str(resolved)

    @staticmethod
    def _node_enabled_tool_names(node_agent: Any) -> Optional[set]:
        """The names of the tools a step's agent runs, for ``tools.enabled``.

        Read from the step's own executor, so a prompt's tool sections follow
        the step's tools. None when they can't be worked out, so the sections
        fail open as they do in chat.

        Args:
            node_agent: The step's agent.

        Returns:
            The tool names, an empty set for an agent without an executor, or None.
        """
        executor = getattr(node_agent, "tool_executor", None)
        if executor is None:
            return set()
        try:
            return set(executor.get_enabled_tool_names())
        except Exception:
            logger.warning("Could not resolve the workflow step's tool names for its prompt", exc_info=True)
            return None

    def _render_node_prompt(
        self,
        prompt: str,
        node_config: AgentNodeConfig,
        node_docs: list,
        enabled_tools: Optional[set],
        attachments: Optional[list],
        *,
        step_title: str = "Step",
        prompt_id: Optional[str] = None,
    ) -> str:
        """Render a step's system prompt through the chat prompt namespaces.

        The context is a chat prompt's (``source.*`` from the step's own
        documents, ``tools.enabled`` from its tools, ``attachments.files``)
        plus the workflow's ``agent.*`` variables, as the step's message gets them.

        Args:
            prompt: The unrendered prompt, with template syntax.
            node_config: The step's configuration.
            node_docs: The documents the step retrieved.
            enabled_tools: The step's tool names, or None to fail open.
            attachments: The step's documents, as passed to its model.
            step_title: The step's title, which the error's detail names.
            prompt_id: The saved prompt ``prompt`` is, which the error records;
                None for the step's own text or a preset.

        Returns:
            The rendered prompt.

        Raises:
            WorkflowPromptError: If it fails to render. The step fails, as a chat
                turn does, rather than sending the author's template source. The
                error says only what the template source shows (see
                ``TemplateEngine.diagnose``); the render error's own text, which
                can quote a run value, stays in the server log.
        """
        from docsgpt.api.answer.services.prompt_renderer import fill_legacy_marker, format_docs_for_prompt

        prompt = fill_legacy_marker(prompt)
        if self._template_engine.references_variable(prompt, DOCUMENTS_STATE_KEY, via={"agent"}):
            self._load_all_documents()
        context = self._build_template_context(
            docs=node_docs or None,
            docs_together=format_docs_for_prompt(node_docs),
            enabled_tools=enabled_tools,
            sources_attached=bool(node_config.sources or node_config.folders),
            attachments=attachments,
        )
        try:
            return self._template_engine.render(prompt, context)
        except TemplateRenderError as e:
            diagnosis = self._template_engine.diagnose(e, prompt, context)
            raise WorkflowPromptError.from_diagnosis(diagnosis, step_title, prompt_id=prompt_id) from e

    def _build_template_context(
        self,
        *,
        docs: Any = _RUN_DOCUMENTS,
        docs_together: Optional[str] = None,
        enabled_tools: Optional[set] = frozenset(),
        sources_attached: bool = False,
        attachments: Optional[list] = None,
    ) -> Dict[str, Any]:
        """The template context of a step's message, or of its system prompt.

        Args:
            docs: The step's own documents for a system prompt; left out, the
                run's documents fill ``source.*`` (a step's message).
            docs_together: The documents as one text, with ``docs``.
            enabled_tools: Tool names for ``tools.enabled``. A step's message
                gets none: an unresolved set would fail open and advertise
                tools the node does not have. None fails open.
            sources_attached: The step has sources, so ``source.citation_rules`` is set.
            attachments: The step's documents, for ``attachments.files``.

        Returns:
            The context, with the workflow's state under ``agent``.
        """
        if docs is _RUN_DOCUMENTS:
            docs, docs_together = self._get_source_template_data()
        passthrough_data = (
            self.state.get("passthrough")
            if isinstance(self.state.get("passthrough"), dict)
            else None
        )
        tools_data = (
            self.state.get("tools") if isinstance(self.state.get("tools"), dict) else None
        )

        context = self._namespace_manager.build_context(
            user_id=getattr(self.agent, "user", None),
            request_id=getattr(self.agent, "request_id", None),
            passthrough_data=passthrough_data,
            docs=docs,
            docs_together=docs_together,
            tools_data=tools_data,
            artifacts_data=self._collect_artifact_refs(),
            artifact_parent={"workflow_run_id": self.workflow_run_id},
            enabled_tools=enabled_tools,
            sources_attached=sources_attached,
            attachments=attachments,
            local_timezone=getattr(self.agent, "local_timezone", None),
        )

        agent_context: Dict[str, Any] = {}
        for key, value in self.state.items():
            if not isinstance(key, str):
                continue
            normalized_key = key.strip()
            if not normalized_key:
                continue
            agent_context[normalized_key] = value

        context["agent"] = agent_context

        # Keep legacy top-level variables working while namespaced variables are adopted.
        for key, value in agent_context.items():
            if key in TEMPLATE_RESERVED_NAMESPACES:
                context[f"agent_{key}"] = value
                continue
            if key not in context:
                context[key] = value

        return context

    def _collect_artifact_refs(self) -> Dict[str, Any]:
        """Collect state variables that hold artifact references, keyed by their state name."""
        refs: Dict[str, Any] = {}
        for key, value in self.state.items():
            if not isinstance(key, str):
                continue
            if isinstance(value, dict) and value.get("artifact_id"):
                refs[key] = value
        return refs

    def _get_source_template_data(self) -> tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
        docs = self._item_docs if self._item_docs is not None else getattr(self.agent, "retrieved_docs", None)
        if not isinstance(docs, list) or len(docs) == 0:
            return None, None

        docs_together_parts: List[str] = []
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            text = doc.get("text")
            if not isinstance(text, str):
                continue

            # The title first, as in a chat's prompt: a control that blocks reads it, not the file name beside it.
            name = doc.get("title") or doc.get("filename") or doc.get("source")
            if isinstance(name, str) and name.strip():
                docs_together_parts.append(f"{name}\n{text}")
            else:
                docs_together_parts.append(text)

        docs_together = "\n\n".join(docs_together_parts) if docs_together_parts else None
        return docs, docs_together

    @staticmethod
    def _inherit_caller_policy(node_executor: Any, run_executor: Any) -> None:
        """Give a node's executor the caller rules of the run that started it.

        A node's tools run for the same caller as the workflow agent: a
        scheduled run still can't pause, and an API-key or public-link caller
        still can't write on the owner's account unless it is allowlisted.

        Args:
            node_executor: The node agent's ``ToolExecutor``.
            run_executor: The workflow agent's ``ToolExecutor``, if any.
        """
        if run_executor is None:
            return
        for attr in ("headless", "external_caller", "public_link_caller"):
            setattr(node_executor, attr, bool(getattr(run_executor, attr, False)))
        for attr in ("tool_allowlist", "api_write_allowlist"):
            setattr(node_executor, attr, set(getattr(run_executor, attr, None) or ()))

    def _node_model_user_id(self, node_config: AgentNodeConfig) -> Optional[str]:
        """The account a node's model is looked up in (its BYOM scope).

        A model set on the node was chosen by the workflow's author, so it
        resolves in the owner's account whoever runs the workflow: custom
        model ids are per-user, and the caller has no copy of the owner's.
        A node without one runs on the run's model, in the run's scope.

        Args:
            node_config: The agent node's configuration.

        Returns:
            The owner's id for a node that sets ``model_id``; otherwise the
            parent agent's ``model_user_id``, which may be None (the caller).
        """
        if node_config.model_id:
            return self._workflow_owner_id()
        return getattr(self.agent, "model_user_id", None)

    def _workflow_owner_id(self) -> Optional[str]:
        """The workflow's owner, whom node tools and sources run as.

        Returns:
            The owner's user id, or None when the run has none.
        """
        resolve_owner = getattr(self.agent, "_resolve_owner_id", None)
        return (resolve_owner() if callable(resolve_owner) else None) or self._resolve_user_id()

    def _node_source_ids(self, node_config: AgentNodeConfig) -> list:
        """The sources a node retrieves from: its own authorized ones, then its knowledge folders'.

        Args:
            node_config: The node's resolved configuration.

        Returns:
            list: Source ids, each once.
        """
        return self._with_folder_sources(self._authorized_node_sources(node_config.sources), node_config.folders)

    def _with_folder_sources(self, source_ids: list, folders) -> list:
        """``source_ids`` plus the sources a node's knowledge folders hold, each once.

        A folder reads as its owner's filing (``folder_knowledge``); a
        teammate's folder feeds only what they could sponsor, and nothing once
        they no longer edit the workflow. A folder that no longer exists adds nothing.

        Args:
            source_ids: The node's authorized source ids.
            folders: Folder ids from the stored node config.

        Returns:
            list: ``source_ids`` followed by the folders' sources.
        """
        if not folders:
            return source_ids
        owner = self._workflow_owner_id()
        if not owner:
            return source_ids
        from docsgpt.api.user.folder_knowledge import folder_source_ids
        from docsgpt.api.user.resource_access import reader_sources
        from docsgpt.storage.db.session import db_readonly

        holder = {**(getattr(self.agent, "workflow_row", None) or {}), "user_id": owner}
        try:
            with db_readonly() as conn:
                # A folder's team sources reach the run's reader only as a node's own source would.
                extra = reader_sources(conn, "workflow", holder, folder_source_ids(conn, folders, "workflow", holder))
        except Exception:
            logger.exception("Workflow node knowledge folders could not be read; dropping them.")
            return source_ids
        seen = {str(sid).lower() for sid in source_ids}
        return list(source_ids) + [sid for sid in extra if sid not in seen]

    def _authorized_node_sources(self, sources) -> list:
        """Filter a node's configured source ids to those its owner may read.

        ``AgentNodeConfig.sources`` is written verbatim from client JSON when a
        workflow is saved and nothing validated it, so a node could name any
        tenant's source id and the retriever — which filters only on
        ``source_id`` — handed the documents back. Gate on the workflow owner
        (not the runner): a shared workflow legitimately reads its owner's
        sources, exactly like a shared agent does. A source the owner can't
        read still passes while the editor who attached it (its sponsor)
        qualifies.

        Args:
            sources: Source ids from the stored node config.

        Returns:
            list: The subset the owner may read.
        """
        if not sources:
            return []
        ids = sources if isinstance(sources, list) else [sources]
        owner = self._workflow_owner_id()
        if not owner:
            logger.warning("Workflow node sources dropped: no owner to authorize.")
            return []

        from docsgpt.api.user.resource_access import authorized_holder_sources
        from docsgpt.storage.db.session import db_readonly

        # The same check the workflow page's run state uses, and an agent's
        # own sources: the owner, else the editor who attached it while they
        # still qualify.
        holder = {**(getattr(self.agent, "workflow_row", None) or {}), "user_id": owner}
        try:
            with db_readonly() as conn:
                return authorized_holder_sources(conn, "workflow", holder, ids)
        except Exception:
            logger.exception("Workflow node source authorization failed; dropping all.")
            return []

    def _node_wiki_config(self, source_ids: list) -> Optional[Dict[str, Any]]:
        """The Wiki tool's config for a step whose sources hold a wiki its run may use, or None.

        A step can't stop to ask, so its edits follow the rule of a headless
        run (``unattended_wiki_config``) in a chat too. A failed lookup is
        logged and leaves the step without the tool.

        Args:
            source_ids: The step's sources, its knowledge folders' included.

        Returns:
            The ``wiki_config`` of the step's agent, or None.
        """
        if not source_ids:
            return None
        from docsgpt.api.answer.services.stream_processor import unattended_wiki_config
        from docsgpt.storage.db.session import db_readonly

        executor = getattr(self.agent, "tool_executor", None)
        try:
            with db_readonly() as conn:
                return unattended_wiki_config(
                    conn,
                    source_ids,
                    getattr(self.agent, "wiki_user_id", None) or self._resolve_user_id(),
                    endpoint=self.agent.endpoint,
                    external_caller=getattr(executor, "external_caller", False),
                    public_link_caller=getattr(executor, "public_link_caller", False),
                )
        except Exception:
            logger.exception("Failed to resolve the wiki tool config of a workflow step")
            return None

    def _retrieve_node_sources(
        self, node_config: AgentNodeConfig, source_ids: Optional[Callable[[], list]] = None
    ) -> list:
        """Retrieve this node's source documents.

        The node's own retriever searches every source at once; each source's
        ``reranker`` then orders (and, with a threshold, filters) that source's
        chunks, as it would in a chat.

        Args:
            node_config: The node's resolved configuration.
            source_ids: Returns the node's source ids (the node's one
                resolution); :meth:`_node_source_ids` when None.

        Returns:
            list: Retrieved documents, empty when there was nothing to fetch.
        """
        from docsgpt.retriever.base import SearchOutcome, search_outcome_of
        from docsgpt.retriever.labels import without_withheld_fields
        from docsgpt.retriever.retriever_creator import RetrieverCreator
        from docsgpt.retriever.stages.relevance import apply_relevance

        self._node_search_outcome = None
        query = self.state.get("query", "")
        if not query:
            return []

        sources: list = []
        try:
            sources = source_ids() if source_ids is not None else self._node_source_ids(node_config)
            if not sources:
                # Nothing left to search: no outcome, so the node isn't told it searched.
                return []
            retriever = RetrieverCreator.create_retriever(
                node_config.retriever or "classic",
                source={"active_docs": sources},
                chat_history=[],
                prompt="",
                chunks=int(node_config.chunks) if node_config.chunks else 6,
                model_id=node_config.model_id or self.agent.model_id,
                model_user_id=self._node_model_user_id(node_config),
                decoded_token=self.agent.decoded_token,
            )
            docs = retriever.search(query)
            self._node_search_outcome = search_outcome_of(retriever, sources)
            if docs:
                try:
                    rerankers = self._node_rerankers(sources)
                except Exception:
                    # Relevance fails open: keep what the retriever returned.
                    logger.warning("Could not read the workflow node's relevance settings", exc_info=True)
                    rerankers = {}
                docs = apply_relevance(
                    docs,
                    query,
                    rerankers,
                    rollout_key=getattr(self.agent, "conversation_id", None)
                    or getattr(self.agent, "request_id", None),
                )
            if docs:
                # Screened here, so whatever prints them (the message, the system
                # prompt, a later step) has the withheld or redacted text. Labels
                # are read whole, since a template prints them uncut.
                docs = self.agent._screen_tool_hits(docs, whole_labels=True)
                docs = [without_withheld_fields(doc) for doc in docs]
                # The parent copy still backs ``{{ source.* }}`` template
                # resolution; the return value is what reaches the node agent.
                if self._loop_item is not None:
                    self._item_docs = docs
                else:
                    self.agent.retrieved_docs = docs
            return docs or []
        except Exception:
            logger.exception("Failed to retrieve docs for workflow node")
            if self._node_search_outcome is None:
                # The search itself raised, which is not "nothing matched":
                # the node agent is told the sources could not be searched.
                # Only the authorized ones: the raw configured ids may name
                # another user's source, whose name would reach the model.
                self._node_search_outcome = SearchOutcome.of(sources, sources)
            return []

    @staticmethod
    def _node_rerankers(sources: list) -> dict:
        """``{source_id: RerankerConfig}`` of the node's sources that turn relevance on.

        Read only while the operator lets the model score chunks
        (``DECISION_RELEVANCE_ENABLED``) and per-source retrieval is on
        (``PER_SOURCE_RETRIEVAL_ENABLED``), so a node never queries the source
        rows for a setting that cannot take effect.

        Args:
            sources: The node's authorized source ids.
        """
        from docsgpt.core.settings import settings
        from docsgpt.retriever.stages.relevance import relevance_enabled
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        from docsgpt.storage.db.session import db_readonly
        from docsgpt.storage.db.source_config import SourceConfig

        if not sources or not settings.PER_SOURCE_RETRIEVAL_ENABLED or not relevance_enabled():
            return {}
        rerankers = {}
        with db_readonly() as conn:
            for row in SourcesRepository(conn).list_by_ids([str(sid) for sid in sources]):
                reranker = SourceConfig.parse(row.get("config")).retrieval.reranker_config()
                if reranker is not None:
                    rerankers[str(row["id"])] = reranker
        return rerankers

    def get_execution_summary(self) -> List[NodeExecutionLog]:
        return [self._summary_entry(log) for log in self.execution_log]

    @classmethod
    def _summary_entry(cls, log: Dict[str, Any]) -> NodeExecutionLog:
        """One step's log as a ``NodeExecutionLog``, a loop's items and their steps included."""
        return NodeExecutionLog(
            node_id=log["node_id"],
            node_type=log["node_type"],
            status=ExecutionStatus(log["status"]),
            started_at=log["started_at"],
            completed_at=log.get("completed_at"),
            duration_ms=log.get("duration_ms"),
            error=log.get("error"),
            error_detail=log.get("error_detail"),
            error_prompt_id=log.get("error_prompt_id"),
            state_delta=log.get("state_delta", {}),
            tool_calls=log.get("tool_calls", []),
            attempts=[NodeAttemptLog(**attempt) for attempt in log.get("attempts", [])],
            items=[
                LoopItemLog(
                    item_index=item["item_index"],
                    status=ExecutionStatus(item["status"]),
                    started_at=item.get("started_at"),
                    completed_at=item.get("completed_at"),
                    duration_ms=item.get("duration_ms"),
                    error=item.get("error"),
                    error_detail=item.get("error_detail"),
                    error_prompt_id=item.get("error_prompt_id"),
                    steps=[cls._summary_entry(step) for step in item.get("steps", [])],
                )
                for item in log.get("items", [])
            ],
        )

import copy
import json
import logging
import re
import uuid
from collections import Counter, OrderedDict
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Set, Tuple

from sqlalchemy.exc import IntegrityError

from docsgpt.core.run_budget import is_budget_exhausted
from docsgpt.agents.chat_pause import ChatResume
from docsgpt.agents.default_tools import (
    BUILTIN_AGENT_TOOLS,
    is_headless_excluded_tool,
    is_synthesized_tool_id,
    resolve_tool_by_id,
    synthesized_default_tools,
)
from docsgpt import tracing
from docsgpt.agents import mcp_apps, unattended_approvals
from docsgpt.agents.tool_pins import (
    PARAM_SECTIONS,
    iter_parameters,
    llm_fills,
    resolve_arguments,
    sent_arguments,
)
from docsgpt.agents.questions import QuestionsInvalid, normalize_questions
from docsgpt.agents.tools import ask_user
from docsgpt.agents.tools.report_cannot_complete import REPORT_CANNOT_COMPLETE
from docsgpt.agents.tools.show_visual import CODE_NOTE, SHOW_VISUAL
from docsgpt.agents.tools.tool_action_parser import ToolActionParser
from docsgpt.agents.tools.tool_manager import ToolManager, tool_class_or_base
from docsgpt.agents.unattended_approvals import TOO_MANY_WAITING
from docsgpt.guardrails.types import (
    TOOL_RESULT_BLOCKED_NOTE,
    Action as GuardrailAction,
    Stage as GuardrailStage,
    resolve_tool_result,
)
from docsgpt.monitors import secret_refs
from docsgpt.security.encryption import decrypt_tool_credentials
from docsgpt.storage.db import request_memo
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.tool_call_attempts import (
    ToolCallAttemptsRepository,
)
from docsgpt.storage.db.repositories.user_tools import UserToolsRepository
from docsgpt.storage.db.repositories.users import UsersRepository
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.visuals import pages as visual_pages
from docsgpt.workspaces.principal import canonical_team_id, is_principal_id, principal_id, team_of_principal

logger = logging.getLogger(__name__)

# Stored for a call that ran but whose result a time limit stopped before the guardrail checked it.
_RESULT_WITHHELD = "[Output withheld: the time limit stopped its guardrail check.]"

#: ``user_tools.config`` key holding an api_tool's encrypted header /
#: query-param values: ``{action: {section: {param: value}}}``, keyed by the
#: tool owner's id. The plaintext ``value`` of those entries is kept empty.
API_TOOL_SECRETS_KEY = "encrypted_action_secrets"
API_TOOL_SECRET_SECTIONS = ("headers", "query_params")
# ``error_type`` of a call refused because it would use a team's connection
# outside the team (an API key, widget, webhook or public link caller, or
# someone the tool reached through another team), and of one whose team
# connection is paused.
TEAM_CONNECTION_OUTSIDE = "team_connection_outside"
CONNECTION_PAUSED = "connection_paused"
# ``error_type`` of a call refused because the secrets its user showed the
# assistant could not be read, so a raw one in its arguments can't be told
# apart; the arguments are withheld and nothing runs.
ARGUMENTS_UNCHECKED = "arguments_unchecked"
_ARGUMENTS_UNCHECKED_REASON = "This call's arguments could not be checked for secrets, so nothing ran. Try again."


def _connection_backed(tool_data: Dict) -> bool:
    """Whether a tool runs on a connection: it names one, or it runs on each caller's own (member mode)."""
    if tool_data.get("client_side"):
        return False
    return bool(tool_data.get("connection_id")) or tool_data.get("credential_mode") == "member"


# Tools that label their hits ``[n]`` from the answer's citation registry.
CITING_TOOLS = frozenset({"internal_search", "graph_search"})
# The actions whose result is made of hits the agent's ``retrieval_screen``
# already scored one by one; any other action of those tools (file listings,
# graph entities) never passed it.
SCREENED_SEARCH_ACTIONS = frozenset({("internal_search", "search"), ("graph_search", "read_entity_pages")})
# The search tools' actions whose result is not read out of retrieved documents,
# so the retrieval stage's redact controls leave it alone: a file listing.
UNRETRIEVED_SEARCH_ACTIONS = frozenset({("internal_search", "list_files")})


def api_tool_action_with_secrets(tool_data: Dict, action_name: str, fallback_owner: Optional[str] = None) -> Dict:
    """An api_tool action definition with its stored secret values merged back.

    Secrets are decrypted with the tool row's ``user_id`` (the owner), never
    the invoker's id. Legacy rows that still hold plaintext values need no
    merge and are returned as stored.

    Args:
        tool_data: The ``user_tools`` row.
        action_name: The action key in ``config["actions"]``.
        fallback_owner: Used only when the row carries no ``user_id``.

    Returns:
        A deep copy of the action with header / query-param values filled in.
    """
    config = tool_data.get("config") or {}
    action = copy.deepcopy(config["actions"][action_name])
    blob = config.get(API_TOOL_SECRETS_KEY)
    owner = tool_data.get("user_id") or fallback_owner
    if not blob or not owner:
        return action
    secrets = decrypt_tool_credentials(blob, owner).get(action_name) or {}
    for section in API_TOOL_SECRET_SECTIONS:
        block = action.get(section)
        props = block.get("properties") if isinstance(block, dict) else None
        if not isinstance(props, dict):
            continue
        for param, value in (secrets.get(section) or {}).items():
            if isinstance(props.get(param), dict):
                props[param]["value"] = value
    return action


def record_tool_span_start(call: Any, **attributes: Any) -> Any:
    """Open an ``execute_tool`` span for ``call`` (no-op without an active trace)."""
    llm_name = getattr(call, "name", None) or "unknown"
    base = {
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": llm_name,
        "gen_ai.tool.call.id": getattr(call, "id", None),
        "gen_ai.tool.type": "function",
    }
    base.update(attributes)
    return tracing.start_span(
        tracing.KIND_TOOL,
        f"execute_tool {llm_name}",
        attributes={k: v for k, v in base.items() if v is not None},
    )


#: ``tool_calls`` statuses mapped to trace span statuses.
_TOOL_SPAN_STATUS = {
    "error": tracing.STATUS_ERROR,
    "denied": tracing.STATUS_DENIED,
    "skipped": tracing.STATUS_SKIPPED,
    "awaiting_approval": tracing.STATUS_PENDING,
    "requires_client_execution": tracing.STATUS_PENDING,
    "awaiting_answer": tracing.STATUS_PENDING,
}


#: Tools whose calls count against the turn's search limit (``INTERNAL_SEARCH_MAX_CALLS``).
SEARCH_TOOLS = frozenset({"internal_search"})
#: The tools that only look things up in an agent's sources.
KNOWLEDGE_TOOLS = SEARCH_TOOLS | {"graph_search"}
#: The result of a search call made past the turn's search limit (not run).
SEARCH_LIMIT_RESULT = "This search was not run: the search limit for this turn was reached."


def take_search_call(executor: Any) -> bool:
    """Count one search call against the turn's search limit, or refuse it.

    The model's own calls and the calls of its tool scripts share the one
    count on the executor (``search_calls``); ``search_call_limit`` is the
    limit in force (0 or unset for none), set when the turn's tool loop starts.

    Args:
        executor: The turn's tool executor.

    Returns:
        True when the call may run (and was counted), False when the limit was
        already reached; ``search_limit_hit`` is then set, and the turn's next
        model call has no tools.
    """
    if executor is None:
        return True
    limit = getattr(executor, "search_call_limit", 0)
    used = getattr(executor, "search_calls", 0)
    limit = limit if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0 else 0
    used = used if isinstance(used, int) and not isinstance(used, bool) and used > 0 else 0
    if limit and used >= limit:
        executor.search_limit_hit = True
        return False
    executor.search_calls = used + 1
    return True


def trace_unexecuted_tool_call(call: Any, data: Dict[str, Any], **attributes: Any) -> None:
    """Record a tool call that this process did not execute.

    The single entry point for calls that never reach :meth:`ToolExecutor.execute`
    (which traces executed calls itself): calls paused for approval or for the
    client, denied ones, ones skipped at the context limit, and results a client
    sends back on resume. A new pause or refusal path records its call here.

    Args:
        call: The tool call (anything with ``name`` and ``id``).
        data: The tool-call record emitted for it (``status``, ``arguments``, ...).
        **attributes: Extra span attributes.
    """
    finish_tool_span(record_tool_span_start(call, **attributes), data)


def finish_tool_span(span: Any, data: Dict[str, Any]) -> None:
    """Close a tool span from the ``tool_calls`` entry the call produced.

    Args:
        span: The span from :func:`record_tool_span_start`.
        data: The tool-call record (``tool_name``, ``arguments``, ``result``,
            ``status``, ...); results in it are already guardrail-scanned.
    """
    if not span:
        return
    status = str(data.get("status") or "completed")
    span.set(
        **{
            "docsgpt.tool": data.get("tool_name"),
            "docsgpt.action": data.get("action_name"),
            "docsgpt.tool_status": status,
            "docsgpt.artifact_id": data.get("artifact_id"),
        }
    )
    if data.get("arguments") is not None:
        span.preview("arguments", data.get("arguments"))
    if data.get("result") is not None:
        span.preview("result", data.get("result"))
    span_status = _TOOL_SPAN_STATUS.get(status, tracing.STATUS_OK)
    # ``error`` and ``result`` are tool output or user text (a denial
    # comment), so they travel only as previews, which honour the content
    # capture settings; ``span.error`` is exported and stored unconditionally.
    if data.get("error"):
        span.preview("error", data["error"])
    if span_status == tracing.STATUS_ERROR:
        error_type = str(data.get("error_type") or "ToolError")
        span.error = f"Tool call failed ({error_type})"
        span.set(**{"error.type": error_type})
    span.end(span_status)


def _is_foreign_key_violation(exc: BaseException) -> bool:
    """Whether ``exc`` is a Postgres FK violation (SQLSTATE 23503)."""
    if not isinstance(exc, IntegrityError):
        return False
    pgcode = getattr(getattr(exc, "orig", None), "sqlstate", None) or getattr(
        getattr(exc, "orig", None), "pgcode", None
    )
    return pgcode == "23503"


# Tightest provider limit on function-call names (OpenAI: ^[a-zA-Z0-9_-]{1,64}$).
_MAX_LLM_NAME_LEN = 64


def _dedupable_tool_names() -> frozenset:
    """Builtin tool names whose duplicate registrations may be collapsed.

    A builtin can resolve through both the default-tool and the builtin-agent
    registry, so the same row can arrive twice under different synthetic ids.
    Only these are safe to collapse — an MCP or user-added tool may
    legitimately appear more than once under a single name.
    """
    from docsgpt.core.settings import settings

    return frozenset(BUILTIN_AGENT_TOOLS) | frozenset(settings.DEFAULT_CHAT_TOOLS or [])


def _requires_approval(tool: Dict, action: Dict) -> bool:
    """Effective approval gate for one action of a tool row.

    Both sources live on the row: the cached ``actions[].require_approval``
    snapshot and the deployment-level ``config.require_approval`` that
    ``code_executor`` reads.
    """
    if bool(action.get("require_approval")):
        return True
    return bool((tool.get("config") or {}).get("require_approval"))


def _account_slug(account: Optional[str], limit: int = 24) -> str:
    """An account name as a function-name suffix: ``Ops: on-call!`` → ``ops_on_call``.

    Empty when nothing ASCII is left (a name in another script); the caller
    then numbers the duplicates instead.
    """
    slug = re.sub(r"[^a-z0-9]+", "_", str(account or "").lower()).strip("_")
    return slug[:limit].rstrip("_")


def _sanitize_tool_prefix(tool_name: Optional[str]) -> str:
    """Reduce a tool name to characters allowed in function-call names."""
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", str(tool_name or "")).strip("_")


# Longest string value rendered into a debug log line; longer values (e.g. an
# LLM-authored ``code`` body or an api_tool ``body``) are truncated so the full
# program/secret is never written to logs even at DEBUG level.
_LOG_VALUE_PREVIEW_LEN = 80

# Longest tool result persisted on the message / streamed to the UI. The LLM
# and the ``tool_call_attempts`` journal always receive the full result; this
# only bounds the message JSONB copy. 50 chars hid every real error behind
# "...", making retry storms undiagnosable from the stored conversation.
PERSISTED_RESULT_MAX_LEN = 2000


def truncate_tool_result(value: Any) -> Any:
    """Bound a tool result for persistence/streaming; short values pass through unchanged."""
    text = value if isinstance(value, str) else str(value)
    if len(text) <= PERSISTED_RESULT_MAX_LEN:
        return value
    return f"{text[:PERSISTED_RESULT_MAX_LEN]}..."


# Control characters minus \t \n \r. NULs in particular are rejected by
# Postgres text/jsonb, so one binary-carrying tool result would otherwise
# kill every write lane it fans out to (conversation, activity log,
# tool_call_attempts) at once.
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# Ceiling on the persisted full copy of a tool result (``result_full`` in
# the conversation row and the ``tool_call_attempts`` result). Generous —
# the LLM copy is bounded separately at TOOL_RESULT_MAX_TOKENS — but a
# ceiling all the same: one uncapped result has reached 634k tokens.
RESULT_FULL_MAX_CHARS = 400_000


def sanitize_tool_result(value: Any) -> Any:
    """Recursively strip NUL/control characters from strings in ``value``.

    Applied once where a tool result enters the executor, so every
    downstream consumer — the LLM copy, the conversation row, the
    ``tool_call_attempts`` journal, the stream event — gets clean text.
    """
    if isinstance(value, str):
        return _CONTROL_CHARS.sub("", value) if _CONTROL_CHARS.search(value) else value
    if isinstance(value, dict):
        return {sanitize_tool_result(k): sanitize_tool_result(v) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize_tool_result(item) for item in value]
    if isinstance(value, tuple):
        return tuple(sanitize_tool_result(item) for item in value)
    return value


def _scan_lines(value: Any, path: str, lines: List[str]) -> None:
    """Append ``value``'s leaves to ``lines`` as ``path = value`` text.

    A string leaf goes on the line after its ``path =``, verbatim: its
    newlines and quotes stay real, so a pattern anchored on a line start or
    stopped by a quote reads it as it reads plain text. ``=`` rather than
    ``:`` keeps a key named ``system`` from reading as a fake turn. An empty
    leaf (``None``, ``""``, ``{}``, ``[]``) still gets its ``path =`` line,
    since its key is persisted with the result.
    """
    if value is None or (isinstance(value, (str, dict, list, tuple)) and not value):
        if path:
            lines.append(f"{path} =")
    elif isinstance(value, dict):
        for key, item in value.items():
            _scan_lines(item, f"{path}.{key}" if path else str(key), lines)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _scan_lines(item, path, lines)
    elif isinstance(value, str):
        lines.extend([f"{path} =", value] if path else [value])
    else:
        lines.append(f"{path} = {value}" if path else str(value))


def _scan_text(result: Any) -> str:
    """The text the ``tool_result`` guardrails read for ``result``.

    Args:
        result: A tool result, already sanitized.

    Returns:
        The string itself, a dict, list or tuple as one ``path = value`` line
        per leaf (see ``_scan_lines``), or ``""`` for anything else.
    """
    if isinstance(result, str):
        return result
    if not isinstance(result, (dict, list, tuple)) or not result:
        return ""
    lines: List[str] = []
    _scan_lines(result, "", lines)
    return "\n".join(lines)


def _reads_retrieved_text(tool_name: str, action_name: str) -> bool:
    """Whether the action's result is read out of retrieved documents: a search tool's, not a file listing."""
    return tool_name in CITING_TOOLS and (tool_name, action_name) not in UNRETRIEVED_SEARCH_ACTIONS


def search_result_controls(config: Any, tool_name: str, action_name: str) -> List[Any]:
    """The retrieval stage's controls that read this action's result: the local ones, whatever their action.

    Args:
        config: The run's ``GuardrailsConfig``.
        tool_name: The tool.
        action_name: Its action.

    Returns:
        The controls; none for a tool other than the two search tools, for a
        file listing, or when no local retrieval control applies.
    """
    if not _reads_retrieved_text(tool_name, action_name):
        return []
    from docsgpt.guardrails.hits import local_controls

    return local_controls(config)


def _without(text: str, parts: Iterable[str], *, whole_lines: bool = False) -> str:
    """``text`` with each occurrence of each of ``parts`` cut out, the longest first.

    Args:
        text: The text.
        parts: What to cut.
        whole_lines: Cut a part only where it fills whole lines (a hit's text
            under its header), never inside other text.
    """
    for part in sorted({p for p in parts if isinstance(p, str) and p}, key=len, reverse=True):
        if whole_lines:
            text = re.sub(rf"(?:(?<=\n)|^){re.escape(part)}(?=\n|$)", "", text)
        else:
            text = text.replace(part, "")
    return text


def screen_search_result(
    engine: Any, result: Any, tool_name: str, action_name: str, screened_texts: Iterable[str] = ()
) -> Any:
    """Screen a search tool's result with the retrieval stage's local controls.

    The hits in it were screened one by one already (the agent's
    ``retrieval_screen``), but the result also carries text that is no hit:
    the graph's entity names, descriptions, aliases and relationships, read
    out of the same documents, a hit's header, and the notes (a source's name,
    the query). A redaction masks it. A block replaces the whole result with
    the withheld note; it does not read the withheld hits' placeholder
    (``RETRIEVAL_WITHHELD_TEXT``), so a banned word in it does not withhold
    the rest. A flag (and every control in ``monitor_only`` mode) is recorded
    and changes nothing; it reads neither the placeholder nor this call's hits'
    texts where they stand whole (``screened_texts``), which the hits' screen
    recorded per hit. A hit's labels in its header are read again, so a label
    a control matched is recorded once more, without a hit's ref. The
    policy judge is left to its one read of the call's hits. A file listing
    (``UNRETRIEVED_SEARCH_ACTIONS``) and every other tool are left to the
    ``tool_result`` stage. Used for a foreground call
    (``ToolExecutor._guardrail_tool_result``) and for a call that finished as
    a background job (``docsgpt.background.guard.scan``).

    Args:
        engine: The run's guardrail engine.
        result: The tool's result, already sanitized.
        tool_name: The tool.
        action_name: Its action.
        screened_texts: This call's hits' texts as the hits' screen returned
            them; a background job, which has none, records a flag on a hit's
            text again.

    Returns:
        The result, the masked text when a control redacted it, or the
        withheld note when a control blocked it or a fail-closed one could
        not run.

    Raises:
        Whatever the engine raises.
    """
    from docsgpt.guardrails.hits import RETRIEVAL_WITHHELD_TEXT

    if not _reads_retrieved_text(tool_name, action_name):
        return result
    controls = search_result_controls(engine.config, tool_name, action_name)
    text = _scan_text(result)
    if not controls or not text:
        return result
    engine.context.tool_name = tool_name
    engine.context.action_name = action_name
    by_action = {
        action: [c for c in controls if c.action is action]
        for action in (GuardrailAction.FLAG, GuardrailAction.BLOCK, GuardrailAction.REDACT)
    }
    scaffolding = (RETRIEVAL_WITHHELD_TEXT, TOOL_RESULT_BLOCKED_NOTE)
    if by_action[GuardrailAction.FLAG]:
        engine.evaluate(
            _without(_without(text, screened_texts, whole_lines=True), scaffolding), GuardrailStage.RETRIEVAL,
            controls=by_action[GuardrailAction.FLAG],
        )
    if by_action[GuardrailAction.BLOCK]:
        decision = engine.evaluate(
            _without(text, scaffolding), GuardrailStage.RETRIEVAL, controls=by_action[GuardrailAction.BLOCK]
        )
        if decision.blocked:
            return TOOL_RESULT_BLOCKED_NOTE
    if not by_action[GuardrailAction.REDACT]:
        return result
    return resolve_tool_result(
        result, engine.evaluate(text, GuardrailStage.RETRIEVAL, controls=by_action[GuardrailAction.REDACT])
    )


_JSON_HEX = re.compile(r"\\u([0-9a-f]{4})")


def _json_escaped_forms(value: str) -> List[str]:
    """``value`` as common JSON encoders write it inside a string: Python's, Go's (``\\u0026``), ``\\/``, upper hex."""
    forms = set()
    for ascii_only in (True, False):
        base = json.dumps(value, ensure_ascii=ascii_only)[1:-1]
        for html in (False, True):
            text = base.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e") if html else base
            for slash in (False, True):
                escaped = text.replace("/", "\\/") if slash else text
                forms.add(escaped)
                forms.add(_JSON_HEX.sub(lambda match: "\\u" + match.group(1).upper(), escaped))
    forms.discard(value)
    return sorted(forms)


def with_json_escapes(secrets: Mapping[str, str]) -> Dict[str, str]:
    """``secrets`` plus each value as JSON text escapes it, so an echo inside a JSON string is put back too."""
    out = dict(secrets)
    for value, ref in secrets.items():
        if not isinstance(value, str) or not value:
            continue
        for escaped in _json_escaped_forms(value):
            out.setdefault(escaped, ref)
    return out


def bound_result_full(text: str) -> str:
    """Cap the persisted full-result copy at ``RESULT_FULL_MAX_CHARS``."""
    if len(text) <= RESULT_FULL_MAX_CHARS:
        return text
    return (
        text[:RESULT_FULL_MAX_CHARS]
        + f"\n[... tool result truncated at persistence: {len(text)} chars ...]"
    )


def result_status(result: Any) -> str:
    """Derive the persisted status from a tool's result payload.

    Tools report failure in-band (``{"status": "error", ...}`` or an ``error``
    key) while the executor used to stamp every returned result ``completed``,
    so the stored conversation showed failed calls as successes. HTTP-backed
    tools (cryptoprice, api_tool, ntfy, duckduckgo) report an integer
    ``status_code`` instead, and a 4xx/5xx there is a failure too.

    Args:
        result: The tool's return value.

    Returns:
        ``"error"`` for an in-band failure, otherwise ``"completed"``.
    """
    if not isinstance(result, dict):
        return "completed"
    if result.get("status") == "error" or result.get("error"):
        return "error"
    code = result.get("status_code")
    if isinstance(code, int) and not isinstance(code, bool) and code >= 400:
        return "error"
    return "completed"


def _redact_args_for_log(args: Any) -> Any:
    """Truncate long string values so a code/body argument never lands in logs in full."""
    if not isinstance(args, dict):
        text = str(args)
        return text if len(text) <= _LOG_VALUE_PREVIEW_LEN else f"{text[:_LOG_VALUE_PREVIEW_LEN]}...(truncated)"
    redacted: Dict[str, Any] = {}
    for key, value in args.items():
        if isinstance(value, str) and len(value) > _LOG_VALUE_PREVIEW_LEN:
            redacted[key] = f"{value[:_LOG_VALUE_PREVIEW_LEN]}...(truncated, {len(value)} chars)"
        elif isinstance(value, (dict, list)):
            redacted[key] = f"<{type(value).__name__} omitted>"
        else:
            redacted[key] = value
    return redacted


# ``message_id``s whose ``conversation_messages`` parent has been found
# missing. Every tool-call journal write for such a message FK-fails
# identically, and a long tool loop produces one ERROR *pair* per call — 60
# ERRORs from a single stream in production, the whole api-tier error volume
# for that day. Latch the first failure and log the rest at debug.
# Bounded so a long-lived worker cannot grow this without limit.
_MISSING_PARENTS: "OrderedDict[str, None]" = OrderedDict()
_MISSING_PARENTS_MAX = 256


def _is_missing_parent(message_id: Optional[str]) -> bool:
    return bool(message_id) and message_id in _MISSING_PARENTS


# Turn messages written only after their turn (a continuation's): the journal
# keys its rows by the message id from the start but leaves the foreign key
# empty until the message exists (``ToolCallAttemptsRepository.attach_message``).
_DEFERRED_PARENTS: set = set()


def defer_journal_parent(message_id: str) -> None:
    """Journal this turn's calls under ``message_id`` before its message row exists."""
    _DEFERRED_PARENTS.add(str(message_id))


def release_journal_parent(message_id: str) -> None:
    """Stop deferring ``message_id`` (its message was written, or never will be)."""
    _DEFERRED_PARENTS.discard(str(message_id))


def _parent_column(message_id: Optional[str]) -> Optional[str]:
    """The ``message_id`` a journal row may reference now: None while the message is still to be written."""
    if message_id and str(message_id) in _DEFERRED_PARENTS:
        return None
    return message_id


def _note_missing_parent(message_id: Optional[str], exc: BaseException) -> bool:
    """Record a FK failure against ``message_id``. True if newly latched.

    Args:
        message_id: The message the write was scoped to, if any.
        exc: The exception raised by the write.

    Returns:
        True when this is the first sighting for the message (so the caller
        should log loudly), False when already latched or not a FK error.
    """
    if not message_id or not _is_foreign_key_violation(exc):
        return False
    if message_id in _MISSING_PARENTS:
        return False
    _MISSING_PARENTS[message_id] = None
    while len(_MISSING_PARENTS) > _MISSING_PARENTS_MAX:
        _MISSING_PARENTS.popitem(last=False)
    return True


def _journal_key(call_id: str, message_id: Optional[str], scope: Optional[str] = None) -> str:
    """Namespace the durability-journal key by the per-turn ``message_id``, else by ``scope``.

    ``tool_call_attempts.call_id`` is a table-wide primary key, but providers
    reuse deterministic ids (e.g. ``functions.create_artifact:0``) across turns
    and users, so distinct calls collide on that PK and the later journal rows
    are silently dropped (``ON CONFLICT DO NOTHING``). Scoping the key by
    ``message_id`` (unique per turn) gives each logical call its own row while a
    genuine retry of the same call within the same turn still dedupes. The raw
    ``call_id`` is left untouched for LLM tool-call/tool-result pairing and the
    UI. A turn with no message but a ``scope`` of its own (the rest of a paused
    unattended run: its pause id, ``ToolExecutor.journal_scope``) is scoped by
    that, so an approval stamps and a denial journals that run's row. Other
    headless attempts keep the raw key (unchanged pre-existing behaviour).

    Args:
        call_id: The provider's call id.
        message_id: The turn's message, when it has one.
        scope: The turn's own namespace when it has no message.

    Returns:
        The journal key.
    """
    prefix = message_id or scope
    return f"{prefix}:{call_id}" if prefix else call_id


def _record_proposed(
    call_id: str,
    tool_name: str,
    action_name: str,
    arguments: Any,
    *,
    tool_id: Optional[str] = None,
    message_id: Optional[str] = None,
    scope: Optional[str] = None,
    user_id: Optional[str] = None,
    agent_id: Optional[str] = None,
) -> bool:
    """Insert a ``proposed`` row; swallow infra failures so tool calls
    still run when the journal is unreachable. Returns True iff THIS call
    created the row.

    A duplicate ``call_id`` (LLMs reuse "call_0"-style ids) hits
    ``ON CONFLICT DO NOTHING`` and returns False: the existing row may
    belong to another in-flight request, so callers must not then flip it
    via ``_mark_failed`` / ``_mark_executed``.
    """
    try:
        with db_session() as conn:
            inserted = ToolCallAttemptsRepository(conn).record_proposed(
                _journal_key(call_id, message_id, scope),
                tool_name,
                action_name,
                arguments,
                tool_id=tool_id if tool_id and looks_like_uuid(tool_id) else None,
                message_id=_parent_column(message_id),
                user_id=user_id,
                agent_id=(str(agent_id) if agent_id and looks_like_uuid(str(agent_id)) else None),
            )
        if not inserted:
            logger.warning(
                "tool_call_attempts duplicate call_id=%s; existing row left in place",
                call_id,
                extra={"alert": "tool_call_id_collision", "call_id": call_id},
            )
        return inserted
    except Exception as exc:
        if is_budget_exhausted(exc):
            raise
        if _note_missing_parent(message_id, exc):
            logger.warning(
                "tool_call_attempts: parent message row %s is gone "
                "(deleted mid-stream); suppressing further journal errors "
                "for this message. First failing call: %s",
                message_id,
                call_id,
            )
        elif _is_missing_parent(message_id):
            logger.debug(
                "tool_call_attempts proposed write skipped for %s "
                "(parent %s already known missing)",
                call_id,
                message_id,
            )
        else:
            logger.exception(
                "tool_call_attempts proposed write failed for %s", call_id
            )
        return False


def _mark_executed(
    call_id: str,
    result: Any,
    *,
    message_id: Optional[str] = None,
    scope: Optional[str] = None,
    artifact_id: Optional[str] = None,
    proposed_ok: bool = True,
    tool_name: Optional[str] = None,
    action_name: Optional[str] = None,
    arguments: Any = None,
    tool_id: Optional[str] = None,
    user_id: Optional[str] = None,
    agent_id: Optional[str] = None,
    app_result: Optional[Dict] = None,
    result_error: bool = False,
) -> None:
    """Flip the row to ``executed``. If ``proposed_ok`` is False (the
    proposed write failed earlier), upsert a fresh row in ``executed`` so
    the reconciler can still see the attempt — without this, the side
    effect would be invisible to the journal. Both paths are scoped to
    the owning ``user_id`` so a reused ``call_id`` can't cross tenants.
    ``app_result`` is the MCP App view's screened result, kept for
    ``/api/mcp_apps/result`` when the conversation is reopened.
    """
    key = _journal_key(call_id, message_id, scope)
    try:
        with db_session() as conn:
            repo = ToolCallAttemptsRepository(conn)
            if proposed_ok:
                updated = repo.mark_executed(
                    key,
                    result,
                    message_id=_parent_column(message_id),
                    artifact_id=artifact_id,
                    user_id=user_id,
                    app_result=app_result,
                    result_error=result_error,
                )
                if updated:
                    return
            # Fallback synthesizes the row so the journal isn't lost.
            repo.upsert_executed(
                key,
                tool_name=tool_name or "unknown",
                action_name=action_name or "",
                arguments=arguments if arguments is not None else {},
                result=result,
                tool_id=tool_id if tool_id and looks_like_uuid(tool_id) else None,
                message_id=_parent_column(message_id),
                artifact_id=artifact_id,
                user_id=user_id,
                agent_id=(str(agent_id) if agent_id and looks_like_uuid(str(agent_id)) else None),
                app_result=app_result,
                result_error=result_error,
            )
    except Exception as exc:
        if is_budget_exhausted(exc):
            raise
        if _note_missing_parent(message_id, exc) or _is_missing_parent(message_id):
            logger.debug(
                "tool_call_attempts executed write skipped for %s "
                "(parent %s gone)",
                call_id,
                message_id,
            )
        else:
            logger.exception(
                "tool_call_attempts executed write failed for %s", call_id
            )


def _mark_failed(
    call_id: str,
    error: str,
    *,
    message_id: Optional[str] = None,
    scope: Optional[str] = None,
    user_id: Optional[str] = None,
) -> None:
    try:
        with db_session() as conn:
            ToolCallAttemptsRepository(conn).mark_failed(
                _journal_key(call_id, message_id, scope), error, user_id=user_id
            )
    except Exception as exc:
        if is_budget_exhausted(exc):
            raise
        logger.exception("tool_call_attempts failed-write failed for %s", call_id)


def journal_refused_call(executor: Any, pause_info: Dict, error: str) -> None:
    """Journal a tool call that was refused instead of paused, as failed.

    A headless run and a research step can't pause for anyone, so a call
    ``check_pause`` would pause on is answered with a refusal. Journaling it
    keeps the refusal visible to the reconciler and tool analytics.

    Args:
        executor: The run's ``ToolExecutor``.
        pause_info: What ``check_pause`` returned for the call.
        error: The failure recorded on the journal row.
    """
    if _record_proposed(
        pause_info["call_id"],
        pause_info["tool_name"],
        pause_info["action_name"],
        pause_info.get("arguments") or {},
        tool_id=pause_info.get("tool_id"),
        message_id=getattr(executor, "message_id", None),
        scope=getattr(executor, "journal_scope", None),
        user_id=getattr(executor, "user", None),
        agent_id=getattr(executor, "agent_id", None),
    ):
        _mark_failed(
            pause_info["call_id"],
            error,
            message_id=getattr(executor, "message_id", None),
            scope=getattr(executor, "journal_scope", None),
            user_id=getattr(executor, "user", None),
        )


def refusal_texts(executor: Any, reason: str) -> Tuple[str, str]:
    """What the model is told about a refused call, and the journal error, worded for the run it happened in.

    ``check_pause`` refuses calls in interactive turns too (a secret
    reference a tool can't take, an admin's read-only connector, an API
    caller's write on the owner's account), so only a headless run is called
    one.

    Args:
        executor: The run's ``ToolExecutor``.
        reason: Why the call was refused, as ``check_pause`` worded it.

    Returns:
        ``(tool result for the model, journal error)``.
    """
    if getattr(executor, "headless", False):
        return f"Tool denied (headless): {reason}", f"headless: {reason}"
    return f"Tool denied: {reason}", f"denied: {reason}"


def record_refused_call(
    executor: Any,
    pause_info: Dict,
    *,
    reason: str,
    model_text: str,
    journal_error: str,
) -> Dict[str, Any]:
    """Journal a refused call and keep it on the message as a failed call.

    The message's ``tool_calls`` are what a reload renders and what later
    turns replay to the model, so a refusal kept only in the journal vanished
    from both.

    Args:
        executor: The run's ``ToolExecutor``.
        pause_info: What ``check_pause`` returned for the call.
        reason: Why it was refused, for the user (the call's ``error``).
        model_text: The tool result the model was given (the call's ``result``).
        journal_error: The failure recorded on the journal row.

    Returns:
        The recorded entry.
    """
    journal_refused_call(executor, pause_info, journal_error)
    entry: Dict[str, Any] = {
        "tool_name": pause_info.get("tool_name") or "unknown",
        "call_id": pause_info["call_id"],
        "action_name": pause_info.get("llm_name") or pause_info.get("name") or pause_info.get("action_name"),
        "arguments": pause_info.get("arguments") or {},
        "result": model_text,
        "error": reason,
        "error_type": pause_info.get("error_type") or "tool_not_allowed",
        "status": "error",
    }
    for key in ("device_id", "connector_key", "connector_name", "access"):
        if pause_info.get(key):
            entry[key] = pause_info[key]
    tool_calls = getattr(executor, "tool_calls", None)
    if isinstance(tool_calls, list):
        tool_calls.append(entry)
    return entry


class ToolExecutor:
    """Handles tool discovery, preparation, and execution.

    Extracted from BaseAgent to separate concerns and enable tool caching.
    """

    def __init__(
        self,
        user_api_key: Optional[str] = None,
        user: Optional[str] = None,
        decoded_token: Optional[Dict] = None,
        agent_id: Optional[str] = None,
        *,
        headless: bool = False,
        tool_allowlist: Optional[List[str]] = None,
        external_caller: bool = False,
        public_link_caller: bool = False,
        api_write_allowlist: Optional[List[str]] = None,
    ):
        self.user_api_key = user_api_key
        self.user = user
        self.decoded_token = decoded_token
        self.agent_id = agent_id
        # Headless mode (scheduled / webhook): no human to resolve a pause,
        # so check_pause returns headless_denied sentinels instead.
        self.headless = bool(headless)
        # Tool-instance ids pre-authorized for headless approval-gated execution.
        self.tool_allowlist: set = {str(x) for x in tool_allowlist} if tool_allowlist else set()
        # Someone calling the agent with its API key (widget, API): the run
        # uses the owner's accounts and nobody can approve, so writes on a
        # connected account run only when the owner allowlisted them.
        self.external_caller = bool(external_caller)
        # Someone who reaches the agent only through its public link: they
        # may not approve writes on the owner's account either, so those run
        # only when allowlisted. Their own account (member mode) is theirs.
        self.public_link_caller = bool(public_link_caller)
        self.api_write_allowlist: set = {str(x) for x in api_write_allowlist or []}
        # Set by BaseAgent._prepare_tools when the agent has tool-stage controls.
        self.guardrail_engine = None
        self.tool_calls: List[Dict] = []
        self._loaded_tools: Dict[str, object] = {}
        # Explicit tool-id scope (workflow agent nodes): when set (even empty),
        # get_tools() resolves EXACTLY these ids — builtin synthetic ids and
        # user_tools rows alike — with no defaults mixed in. None = unscoped.
        self.allowed_tool_ids: Optional[List[str]] = None
        # Who an explicit tool-id scope resolves as: the workflow owner for a
        # node, so whoever runs it gets the owner's tools. None = ``user``.
        self.tool_owner: Optional[str] = None
        # The workflow row a node's tools belong to: its sponsors are checked
        # live, and a dropped tool is logged with why it doesn't run.
        self.tool_holder: Optional[Dict] = None
        # The team workspace an agentless chat runs in (a chat uses only its own workspace's items), set by
        # the chat after constructing the executor; None is Personal. It picks
        # the chat's stored tools: the team's own in a team, never a team's in
        # Personal. Agent-bound runs ignore it (the agent's tools apply).
        self.workspace_team_id: Optional[str] = None
        self.conversation_id: Optional[str] = None
        self.model_id: Optional[str] = None
        # Set by the workflow engine for agent nodes so run-scoped tools
        # (artifact_generator / code_executor) address artifacts by the
        # workflow run rather than a conversation.
        self.workflow_run_id: Optional[str] = None
        # Set by the headless runner for a scheduled or webhook run with no
        # conversation, so code_executor still gets a sandbox for the run.
        self.run_scope_id: Optional[str] = None
        self.message_id: Optional[str] = None
        # The journal's namespace for a turn with no message: the rest of a
        # paused unattended run sets its pause id (``_journal_key``).
        self.journal_scope: Optional[str] = None
        # The request's own (already user-scoped) chat attachments, stamped onto
        # sandbox tools so a referenced attachment can be lazily bridged to a
        # conversation-scoped artifact at tool-use time.
        self.attachments: List[Dict] = []
        # The answer's source list the search tools number their hits from
        # (``docsgpt.agents.citations``), set by the agent once its documents
        # are final. Held here rather than in ``tools_dict``, which is saved
        # with a paused turn and would come back as a detached copy.
        self.citation_registry: Optional[List[Dict]] = None
        # The agent's per-document retrieval screen (``BaseAgent._screen_docs``),
        # handed to the search tools so each hit is screened as a retrieved
        # document before it is formatted into their result.
        self.retrieval_screen: Optional[Callable[[List[Dict]], List[Dict]]] = None
        # The hits' texts ``retrieval_screen`` returned for the call in
        # progress: its result's flag pass leaves them out, since the hits'
        # screen recorded them per hit (``screen_search_result``); emptied
        # once the call's result is screened.
        self.screened_hit_texts: set = set()
        # The agent's per-name screen (``BaseAgent._screen_names_one_by_one``)
        # for the source names a search tool's result lists that are not hits
        # ("Could not be searched"); the tool-result stage skips its item-level
        # controls for those tools, so nothing else would score them.
        self.source_name_screen: Optional[Callable[[Dict[str, str]], Dict[str, str]]] = None
        # The agent's output screen for question cards (``BaseAgent._screen_questions``):
        # ``(message, questions)`` in, ``(message, questions, block event)`` out.
        self.question_screen: Optional[Callable[..., Tuple[Optional[str], List[Dict], Optional[Dict]]]] = None
        # Whether the agent's output controls hold a visual back (``BaseAgent._holds_back_visual``), by its text.
        self.visual_screen: Optional[Callable[[str], bool]] = None
        # The event that ends the turn when that screen blocked the cards; the
        # LLM handler takes it and emits it instead of the pause.
        self.questions_blocked: Optional[Dict] = None
        # Images the last tool call returned for the model to see (references,
        # see ``docsgpt.llm.tool_images``). The LLM handler moves them onto
        # that call's tool message; ``images_shown`` counts them per turn.
        self.pending_native_parts: List[Dict] = []
        # Code that calls tools (not the model) sets this to get each MCP call's
        # structured content, screened like the result, in ``structured_result``.
        self.keep_structured_results = False
        self.structured_result: Optional[Dict[str, Any]] = None
        # The last call's structured content, unscreened, for a result stored whole (``screened_structured``).
        self._held_structured: Optional[Dict[str, Any]] = None
        # Tool calls this turn's scripts (``run_tool_script``) made, against TOOL_SCRIPT_MAX_CALLS_PER_TURN.
        self.script_calls = 0
        # Search calls this turn ran, the model's and its scripts' (``take_search_call``),
        # the limit the tool loop set, and whether a call was refused past it.
        self.search_calls = 0
        self.search_call_limit = 0
        self.search_limit_hit = False
        # The actions the last script called, kept on its call's entry so the next turn still lists them.
        self.last_script_actions: Optional[List[str]] = None
        # The turn's LLM-visible actions, sent and held back for ``search_tools``
        # (``docsgpt.agents.tool_search``), set when an agent prepares its tools.
        self.tool_catalog = None
        self.images_shown = 0
        # Context a tool result may still take (tokens below the compression
        # threshold), set by the LLM handler before each call, and the
        # compression epoch: tools that size or dedupe their results read both.
        self.context_room_tokens: Optional[int] = None
        self.context_epoch = 0
        self.client_tools: Optional[List[Dict]] = None
        # Tool rows read while building one turn, shared by its executors (``_stored_tools``); None reads its own.
        self.shared_tools: Optional[Dict[tuple, Dict[str, Dict]]] = None
        # Set by the chat turn (``docsgpt.background.context.bind_turn``): a
        # slow call may then be handed off to a background job. None runs
        # every call in the foreground.
        self.background = None
        self._name_to_tool: Dict[str, Tuple[str, str]] = {}
        # Output tokens the turn's tools ask for (``Tool.output_tokens``), by the name the model calls them.
        self.output_tokens: Dict[str, int] = {}
        # The tool of each name whose calls are told of when the model begins them (``Tool.announces_start``).
        self.announced_tools: Dict[str, str] = {}
        # Per-NAME failure counts for invented tool names this turn. After
        # ``UNRESOLVABLE_CALL_LIMIT`` the model is handed a directive message
        # instead of the generic error; this is a prompt-level nudge, not a hard
        # bound — the loop bound remains ``MAX_TOOL_ITERATIONS``.
        self._unresolvable_calls: Dict[str, int] = {}
        self._tool_to_name: Dict[Tuple[str, str], str] = {}
        # Filled by the LLMHandler.handle_tool_calls headless loop.
        self.headless_denials: List[Dict] = []
        # A run nobody watches (scheduled, webhook) or a team agent's key, of an
        # agent whose ``unattended_approvals`` setting asks: a call that needs
        # approval pauses (``awaiting_approval``) for a ``tool`` request in
        # Activity instead of being refused. Set by whoever runs the turn and
        # can save such a pause (``person_requests.tool_pause``); never inherited
        # by a workflow's agent steps.
        self.asks_for_approval = False
        # Whether the agent's open tool requests reached the cap, read at its turn's first gated call.
        self._requests_full: Optional[bool] = None
        # Who decided each paused call, by call id, when the calls of one turn
        # were decided by different people (``tool_decisions``); else ``tool_decider``.
        self.tool_deciders: Dict[str, Any] = {}
        # What the model reads for a paused call the server denied (a tool request nobody
        # answered in time, or one that was cancelled), by call id; set by the resume only.
        self.denial_texts: Dict[str, str] = {}
        # The reason a scheduled run's ``report_cannot_complete`` call gave, if it made one.
        self.cannot_complete: Optional[str] = None
        # Per-turn connection resolution for connection-backed tools, keyed
        # by tool row id, so check_pause and execute share one lookup.
        self._connections: Dict[str, Any] = {}
        # Tool parameters those connections set (Telegram's default chat).
        self._connection_params: Dict[str, Dict] = {}
        # Whether the run's reader is in a team, by team id, for the team
        # connections this turn's tools run on.
        self._team_readers: Dict[str, bool] = {}
        # Calls the user approved on an approval card (set by the resume
        # path), and the call running now: ``monitor`` binds an approval only
        # when the call that creates it was really approved.
        self.approved_call_ids: set = set()
        self.chat_resume: Optional[ChatResume] = None
        # Who decided a resumed turn's approvals (``tool_decisions.ToolDecider``,
        # set by the resume path); None when nobody decided anything.
        self.tool_decider: Optional[Any] = None
        self.current_call_id: Optional[str] = None
        # Link secrets filled into this turn's approved calls (``{secret: reference}``):
        # every later result in the turn is redacted with them too. The call ids
        # whose approval already filled secrets in can't fill them in again.
        self.secret_values: Dict[str, str] = {}
        self.secret_approvals_used: set = set()
        # Secrets the owner chose to show the assistant (``{secret: reference}``),
        # looked up once per turn: a raw one in a call is taken as its reference.
        self._exposed_secrets: Optional[Dict[str, str]] = None
        # Whether this turn may ask the model's clarifying questions
        # (``ask_user``), pausing for the client to draw them as cards. Off
        # for headless runs, workflow nodes, research steps and every client
        # that doesn't draw forms.
        self.offers_questions = False
        # The names a model calls ``show_visual`` by, offered or not: those calls hold a page (``without_pages``).
        self.page_calls: Set[str] = set()
        # Whether this turn may show visuals (``show_visual``): a chat turn of a client that draws them, while
        # visuals are on. Off everywhere else, and then ``get_tools`` leaves the tool out.
        self.offers_visuals = False
        # A question round was asked in this user message (survives a resume
        # through the paused state): a second one is refused.
        self.questions_asked = False
        # Questions the model sent that could not be shown, this turn.
        self._invalid_questions = 0
        # Tool calls in the round being run (set by the LLM handler): ask_user
        # is honoured only alone.
        self.calls_this_round = 1

    def exposed_secrets(self) -> Dict[str, str]:
        """``{secret: reference}`` for the secrets this user chose to show the assistant (cached per turn).

        Empty when the lookup failed: for what only redacts what it can (a
        result). Arguments go through :meth:`_sealed`, which refuses the call.
        """
        try:
            return self._exposed_secrets_strict()
        except secret_refs.RedactionUnavailable:
            return {}

    def _exposed_secrets_strict(self) -> Dict[str, str]:
        """:meth:`exposed_secrets`, raising ``RedactionUnavailable`` when the lookup failed.

        A failure is not cached: the next call reads again.
        """
        if self._exposed_secrets is None:
            self._exposed_secrets = secret_refs.exposed_values_strict(str(self.user)) if self.user else {}
        return self._exposed_secrets

    def _sealed(self, arguments: Any) -> Any:
        """Arguments with any exposed raw secret put back to its reference, before anything records them.

        The call then goes through the reference rules: it asks for approval,
        and only an eligible, approved call gets the value filled in again.
        Arguments with nothing shown in them come back as they are, ``{}``
        included.

        Raises:
            RedactionUnavailable: The shown secrets could not be read. The
                arguments may hold one, so the call is refused with them
                withheld (``ARGUMENTS_UNCHECKED``): an empty stand-in would run
                the tool, or ask about it, without what the model sent.
        """
        if not isinstance(arguments, (dict, list, str)):
            return arguments
        try:
            exposed = self._exposed_secrets_strict()
        except secret_refs.RedactionUnavailable:
            logger.warning("the user's shown secrets could not be read; the call is refused, its arguments withheld")
            raise
        return secret_refs.redact(arguments, exposed) if exposed else arguments

    def get_tools(self) -> Dict[str, Dict]:
        """Load tool configs from DB based on user context.

        If *client_tools* have been set on this executor, they are
        automatically merged into the returned dict.
        """
        tools = {
            key: tool for key, tool in self._stored_tools().items()
            if not self._held_in_team(tool) and (self.offers_visuals or tool.get("name") != SHOW_VISUAL)
        }
        if self.client_tools:
            self.merge_client_tools(tools, self.client_tools)
        return tools

    def _stored_tools(self) -> Dict[str, Dict]:
        """The tools the database holds for this context, before the caller's own rules.

        Building one turn resolves the same tools for the prompt and again for
        the agent, so executors handed one ``shared_tools`` read them once.
        An executor uses it for its first read only: a later one (a turn may
        run for minutes) reads the database again.
        """
        shared, self.shared_tools = self.shared_tools, None
        if self.allowed_tool_ids is not None:
            return self._get_tools_by_ids(self.allowed_tool_ids)
        # What the resolvers below read.
        key = (self.user_api_key, self.agent_id, self.user, self.workspace_team_id, self.headless, self.offers_visuals)
        if shared is not None and key in shared:
            return copy.deepcopy(shared[key])
        if self.user_api_key:
            tools = self._get_tools_by_api_key(self.user_api_key)
        elif self.agent_id:
            # A draft agent has no key yet; it still runs with only its own tools.
            tools = self._get_tools_by_agent_id(self.agent_id)
        else:
            tools = self._get_user_tools(self.user or "local")
        if shared is not None:
            shared[key] = copy.deepcopy(tools)
        return tools

    def _held_in_team(self, tool: Any) -> bool:
        """Whether a tool on a team's connection is left out because this caller is outside the team.

        Logged, like any team item a run's reader can't use; nothing is
        deleted, and the call-time checks refuse it again should it come
        back (a paused turn's saved tools).
        """
        if not isinstance(tool, dict) or not tool.get("connection_id") or not is_principal_id(tool.get("user_id")):
            return False
        if not self._team_connection_refused(self._resolve_connection(tool)):
            return False
        logger.info(
            "team_connection_tool_held_back",
            extra={"tool_id": str(tool.get("id") or ""), "tool_owner": tool.get("user_id"),
                   "invoker": self.user, "agent_id": self.agent_id},
        )
        return True

    def _team_connection_refused(self, resolved) -> bool:
        """Whether a call would run a team's connection for someone outside that team.

        A tool on a team's own account (owner mode) runs only for the team's
        members, in the app: never for an API-key, widget, webhook or public
        link caller, nor for a reader who reached it through another team or
        has left. The team itself (a scheduled run of its agent) reads as its
        reader, whoever set the schedule. A member-mode tool runs on each
        caller's own account, so it is never refused here.

        Args:
            resolved: What :func:`resolve_connection` picked, or None.

        Returns:
            True when the call must not run.
        """
        from docsgpt.connectors.resolve import MODE_MEMBER

        row = resolved.row if resolved is not None else None
        if row is None or resolved.mode == MODE_MEMBER or not is_principal_id(row.get("user_id")):
            return False
        if self.external_caller or self.public_link_caller:
            return True
        # Lazy: docsgpt.api's package import pulls in every route module.
        from docsgpt.api.user.resource_access import current_run_reader

        reader = current_run_reader()
        if reader is None:
            reader = self.user
        if not reader:
            return True
        team_owner = row.get("user_id")
        if reader == team_owner:
            return False
        team_id = team_of_principal(team_owner)
        key = f"{team_id}:{reader}"
        if key not in self._team_readers:
            from docsgpt.workspaces.roles import team_role_for

            try:
                with db_readonly() as conn:
                    self._team_readers[key] = team_role_for(conn, reader, team_id) is not None
            except Exception as exc:
                if is_budget_exhausted(exc):
                    raise
                logger.exception("team membership lookup failed for a team connection")
                self._team_readers[key] = False
        return not self._team_readers[key]

    def get_enabled_tool_names(self) -> set:
        """Return the set of tool names enabled for this context.

        Authoritative (resolves through :meth:`get_tools`): an agent yields its
        configured ``agents.tools``; an agentless chat yields the user's active
        tools plus the synthesized defaults. Used to gate tool-specific prompt
        sections via the ``tools.enabled`` template namespace.
        """
        return {str(tool["name"]) for tool in self.get_tools().values() if isinstance(tool, dict) and tool.get("name")}

    def _get_tools_by_ids(self, tool_ids: List[str]) -> Dict[str, Dict]:
        """Resolve an explicit tool-id scope — exactly these ids, no defaults.

        Used by workflow agent nodes: the node's configured tools (builtin
        synthetic ids like Artifact/Code Executor/Read Document, or
        ``user_tools`` rows) are the node's WHOLE toolset. They resolve as the
        workflow owner (``tool_owner``), then as the editor who attached them,
        never as whoever runs the workflow — the same resolver an agent's own
        tools use (``resource_access.resolve_holder_tools``). A tool that
        doesn't run is dropped and logged rather than failing the node.
        """
        if not tool_ids:
            return {}
        # Lazy: docsgpt.api's package import pulls in every route module.
        from docsgpt.api.user.resource_access import resolve_holder_tools

        holder = {**(self.tool_holder or {}), "user_id": self.tool_owner or self.user}
        with db_readonly() as conn:
            return resolve_holder_tools(conn, "workflow", holder, tool_ids, headless=self.headless)

    def _get_tools_by_api_key(self, api_key: str) -> Dict[str, Dict]:
        """Resolve an agent's toolset — exactly ``agents.tools``, no defaults."""
        # Per-operation session: the answer pipeline spans a long-lived
        # generator; wrapping it in a single connection would pin a PG
        # conn for the whole stream. Open, fetch, close.
        with db_readonly() as conn:
            return self._agent_tools(conn, AgentsRepository(conn).find_by_key(api_key))

    def _get_tools_by_agent_id(self, agent_id: str) -> Dict[str, Dict]:
        """Resolve a keyless (draft) agent's toolset the same way as by key.

        The run was authorized upstream, so the row is read unscoped. An
        agent that no longer exists gets no tools.
        """
        with db_readonly() as conn:
            repo = AgentsRepository(conn)
            agent_data = repo.get_by_id(str(agent_id)) or repo.get_by_legacy_id(str(agent_id))
            return self._agent_tools(conn, agent_data)

    def _agent_tools(self, conn, agent_data: Optional[Dict]) -> Dict[str, Dict]:
        """Exactly the tools in ``agent_data["tools"]``, resolved as the agent's owner, else a live sponsor."""
        if not agent_data:
            return {}
        # Lazy: docsgpt.api's package import pulls in every route module.
        from docsgpt.api.user.resource_access import resolve_holder_tools

        holder = dict(agent_data)
        holder["user_id"] = agent_data.get("user_id") or agent_data.get("user")
        return resolve_holder_tools(
            conn, "agent", holder, agent_data.get("tools") or [], headless=self.headless,
            tools_repo=UserToolsRepository(conn),
        )

    def _get_user_tools(self, user: str = "local") -> Dict[str, Dict]:
        """Resolve an agentless chat's toolset: the workspace's stored tools plus defaults.

        In Personal (``workspace_team_id`` None): the user's own switched-on
        tools and the shared ones they switched into their chats, never a
        team's. In a team: only that team's tools, and another team's shared
        with it, that the user switched on for their chats
        (``user_tool_preferences``; a team tool's ``status`` is nobody's
        switch) and may still use, membership and the share checked again on
        every call; none of the user's personal tools.
        """
        with db_readonly() as conn:
            switched_on = self._shared_in_chat_tools(conn, user)
            if self.workspace_team_id:
                # Lazy: docsgpt.api's package import pulls in every route module.
                from docsgpt.api.user.resource_access import team_item_reach

                team_id = canonical_team_id(self.workspace_team_id)
                team_owner = principal_id(team_id) if team_id else None
                # The team's own tools, and another team's shared with it while the share is live.
                user_tools = [
                    t for t in switched_on
                    if team_owner and (
                        t.get("user_id") == team_owner
                        or (is_principal_id(t.get("user_id"))
                            and team_item_reach(conn, team_owner, "tool", str(t.get("id"))) is not None)
                    )
                ]
            else:
                user_tools = UserToolsRepository(conn).list_active_for_user(user)
                user_tools.extend(switched_on)
                # A team's tool is never in a Personal chat (also when ``user`` is a principal).
                user_tools = [t for t in user_tools if not is_principal_id(t.get("user_id"))]
            user_doc = UsersRepository(conn).get(user) if self.agent_id is None else None
        # Headless agentless runs (e.g. scheduled fire) drop chat-only
        # tools (``scheduler``) from explicit user_tools too.
        filtered_user_tools = [
            t for t in user_tools if not (self.headless and is_headless_excluded_tool(t.get("name")))
        ]
        # Index keys (ints) and synthetic uuid5 keys can't collide.
        tools: Dict[str, Dict] = {str(i): tool for i, tool in enumerate(filtered_user_tools)}
        if self.agent_id is None:
            for default_row in synthesized_default_tools(
                user_doc,
                headless=self.headless,
                visuals=self.offers_visuals,
            ):
                tools[str(default_row["id"])] = default_row
        return tools

    @staticmethod
    def _shared_in_chat_tools(conn, user: str) -> List[Dict]:
        """Team-shared tools the user switched into their chats and may still use.

        The grant (and the ``use_in_own`` switch) is re-checked on every call;
        a revoked tool is dropped silently. Rows are the owner's, so their
        credentials decrypt with the owner's id.
        """
        from docsgpt.storage.db.repositories.user_tool_preferences import (
            UserToolPreferencesRepository,
        )

        tool_ids = UserToolPreferencesRepository(conn).list_in_chat_tool_ids(user)
        if not tool_ids:
            return []
        repo = UserToolsRepository(conn)
        rows: List[Dict] = []
        for tid in tool_ids:
            row = resolve_tool_by_id(tid, user, user_tools_repo=repo)
            if row is None or row.get("user_id") == user:
                if row is None:
                    logger.info("in-chat shared tool %s no longer usable by %s; dropped", tid, user)
                continue
            rows.append(row)
        return rows

    def merge_client_tools(self, tools_dict: Dict, client_tools: List[Dict]) -> Dict:
        """Merge client-provided tool definitions into tools_dict.

        Client tools use the standard function-calling format::

            [{"type": "function", "function": {"name": "get_weather",
              "description": "...", "parameters": {...}}}]

        They are stored in *tools_dict* with ``client_side: True`` so that
        :meth:`check_pause` returns a pause signal instead of trying to
        execute them server-side.

        Args:
            tools_dict: The mutable server tools dict (will be modified in place).
            client_tools: List of tool definitions in function-calling format.

        Returns:
            The updated *tools_dict* (same reference, for convenience).
        """
        for i, ct in enumerate(client_tools):
            func = ct.get("function", ct)  # tolerate bare {"name":..} too
            name = func.get("name", f"clienttool{i}")
            tool_id = f"ct{i}"

            tools_dict[tool_id] = {
                "name": name,
                "client_side": True,
                "actions": [
                    {
                        "name": name,
                        "description": func.get("description", ""),
                        "active": True,
                        "parameters": func.get("parameters", {}),
                    }
                ],
            }
        return tools_dict

    def prepare_tools_for_llm(self, tools_dict: Dict) -> List[Dict]:
        """Convert tool configs to LLM function schemas.

        Action names are kept clean for the LLM:
        - Unique action names appear as-is (e.g. ``get_weather``).
        - Duplicate action names are disambiguated with the owning tool's
          name (e.g. ``brave_search``, ``duckduckgo_search``); a numeric
          suffix only breaks ties between same-named tools.
        - Every name is clamped to the 64-character provider limit.

        A reverse mapping is stored in ``_name_to_tool`` so that tool calls
        can be routed back to the correct ``(tool_id, action_name)`` without
        brittle string splitting.
        """
        # Pass 1: collect entries and count action name occurrences
        # (tool_id, tool_name, action_name, action, is_client)
        entries: List[Tuple[str, str, str, Dict, bool]] = []
        name_counts: Counter = Counter()
        # A builtin can arrive twice: once as the user's stored row (keyed by
        # list index in ``_get_user_tools``) and once as the synthesized default
        # (keyed by uuid5). Pass 2 then hands the model two indistinguishable
        # copies with mangled names (``artifact_generator_create_artifact`` +
        # ``…_1``). The two rows are NOT byte-identical — a stored row has been
        # through ``transform_actions``, which stamps ``active``/``filled_by_llm``
        # onto every action — so the key is (tool name, action name).
        #
        # Which copy survives is load-bearing: a stored builtin row CAN carry
        # per-row config even though ``get_config_requirements() == {}``, and
        # ``code_executor`` keeps its approval gate there. Insertion order is
        # the agent's ``tool_ids`` click order on the agent paths, so it must
        # not decide this — stored rows are considered before synthesized ones,
        # and a row that requires approval always beats one that does not. Safe
        # only for builtins; two MCP rows can legitimately share a name and must
        # stay distinct.
        seen_actions: Dict[Tuple[str, str, bool], Tuple[int, bool]] = {}
        dedupable = _dedupable_tool_names()

        # Stable sort: preserves the caller's order within each group.
        ordered_tools = sorted(tools_dict.items(), key=lambda kv: is_synthesized_tool_id(kv[0]))
        # An MCP App's app-only tools (``visibility: ["app"]``) are its view's, never the model's.
        apps_on = mcp_apps.enabled()

        for tool_id, tool in ordered_tools:
            is_api = tool["name"] == "api_tool"
            is_client = tool.get("client_side", False)

            if is_api and "actions" not in tool.get("config", {}):
                continue
            if not is_api and "actions" not in tool:
                continue

            actions = tool["config"]["actions"].values() if is_api else tool["actions"]

            for action in actions:
                if not action.get("active", True):
                    continue
                if apps_on and not mcp_apps.visible_to_model(action):
                    continue
                tool_name = tool.get("name", "")
                if tool_name in dedupable:
                    fingerprint = (tool_name, action["name"], is_client)
                    requires_approval = _requires_approval(tool, action)
                    kept = seen_actions.get(fingerprint)
                    if kept is not None:
                        kept_index, kept_approval = kept
                        if requires_approval and not kept_approval:
                            # Never let a duplicate registration drop an
                            # approval gate the user configured.
                            entries[kept_index] = (
                                tool_id,
                                tool_name,
                                action["name"],
                                action,
                                is_client,
                            )
                            seen_actions[fingerprint] = (kept_index, True)
                            logger.debug(
                                "duplicate_tool_registration_promoted",
                                extra={"tool_name": tool_name, "action_name": action["name"]},
                            )
                        else:
                            logger.debug(
                                "duplicate_tool_registration_collapsed",
                                extra={"tool_name": tool_name, "action_name": action["name"]},
                            )
                        continue
                    seen_actions[fingerprint] = (len(entries), requires_approval)
                entries.append((tool_id, tool_name, action["name"], action, is_client))
                name_counts[action["name"]] += 1

        # Pass 2: assign LLM-visible names and build mappings
        self._name_to_tool = {}
        self._tool_to_name = {}
        own_tools = {entry[1] for entry in entries if not entry[4]}
        classes = {name: tool_class_or_base(name) for name in own_tools}
        self.output_tokens = {}
        self.announced_tools = {}
        all_llm_names: set = set()

        # Connection tools that share an action name are told apart by what
        # they connect to: the service ("search" on Notion and on Linear), or
        # the account when one service is connected twice (two Telegram bots).
        connected: Dict[int, Tuple[str, str]] = {}
        for index, (tool_id, _tool_name, action_name, _action, is_client) in enumerate(entries):
            if name_counts[action_name] > 1 and not is_client:
                names = self._connection_names(tools_dict[tool_id])
                if names:
                    connected[index] = names
        per_service = Counter((entries[i][2], service) for i, (service, _account) in connected.items())

        result = []
        for index, (tool_id, tool_name, action_name, action, is_client) in enumerate(entries):
            service, account = connected.get(index, (None, None))
            # The account is named only where it is what tells tools apart.
            if service is not None and per_service[(action_name, service)] < 2:
                account = None
            slug = _account_slug(account or service)
            if name_counts[action_name] == 1 and len(action_name) <= _MAX_LLM_NAME_LEN:
                llm_name = action_name
            else:
                # An over-long unique name skips the prefix — it needs
                # truncation, not disambiguation.
                prefix = _sanitize_tool_prefix(tool_name) if name_counts[action_name] > 1 else ""
                if slug:
                    base = f"{action_name}_{slug}"
                elif prefix and not action_name.startswith(f"{prefix}_"):
                    base = f"{prefix}_{action_name}"
                else:
                    base = action_name
                base = base[:_MAX_LLM_NAME_LEN]
                # A duplicated bare name stays ambiguous, and a candidate
                # must not steal a unique action's name or one already taken.
                candidate = base
                counter = 1
                while candidate == action_name or candidate in all_llm_names or name_counts.get(candidate, 0) == 1:
                    suffix = f"_{counter}"
                    candidate = base[: _MAX_LLM_NAME_LEN - len(suffix)] + suffix
                    counter += 1
                llm_name = candidate

            all_llm_names.add(llm_name)
            self._name_to_tool[llm_name] = (tool_id, action_name)
            self._tool_to_name[(tool_id, action_name)] = llm_name
            if not is_client:
                if classes[tool_name].output_tokens:
                    self.output_tokens[llm_name] = classes[tool_name].output_tokens
                if classes[tool_name].announces_start:
                    self.announced_tools[llm_name] = tool_name
                if tool_name == SHOW_VISUAL:
                    self.page_calls.add(llm_name)

            if is_client:
                params = action.get("parameters", {})
            else:
                params = self._build_tool_parameters(
                    action, hidden=set(self._connection_parameters(tools_dict[tool_id])),
                )
                if self.background is not None:
                    from docsgpt.background.schema import add_background_params

                    add_background_params(tool_name, params)

            description = action.get("description", "")
            if account:
                description = f"{description} ({service} account: {account})".strip()
            elif service:
                description = f"{description} ({service})".strip()
            if tool_name == "code_executor" and not is_client and SHOW_VISUAL in own_tools:
                description += CODE_NOTE
            result.append(
                {
                    "type": "function",
                    "function": {
                        "name": llm_name,
                        "description": description,
                        "parameters": params,
                    },
                }
            )
        return result

    def append_tools_for_llm(self, tools_dict: Dict, tool_ids: List[str]) -> List[Dict]:
        """Schemas for tools added mid-turn, mapped without renaming or reordering the turn's existing names."""
        if not isinstance(getattr(self, "_name_to_tool", None), dict):
            self._name_to_tool = {}
        if not isinstance(getattr(self, "_tool_to_name", None), dict):
            self._tool_to_name = {}
        schemas: List[Dict] = []
        for tool_id in tool_ids:
            tool = tools_dict.get(tool_id)
            if not isinstance(tool, dict) or tool.get("client_side") or tool.get("name") == "api_tool":
                continue
            for action in tool.get("actions") or []:
                if not isinstance(action, dict) or not action.get("active", True):
                    continue
                name = action.get("name")
                if not name or name in self._name_to_tool or len(name) > _MAX_LLM_NAME_LEN:
                    continue
                self._name_to_tool[name] = (tool_id, name)
                self._tool_to_name[(tool_id, name)] = name
                params = self._build_tool_parameters(action, hidden=set(self._connection_parameters(tool)))
                if getattr(self, "background", None) is not None:
                    from docsgpt.background.schema import add_background_params

                    add_background_params(tool.get("name", ""), params)
                schemas.append(
                    {
                        "type": "function",
                        "function": {
                            "name": name,
                            "description": action.get("description", ""),
                            "parameters": params,
                        },
                    }
                )
        return schemas

    def _connection_names(self, tool_data: Dict) -> Optional[Tuple[str, str]]:
        """``(service, account)`` a connection tool runs with, e.g. ``("Telegram", "Alerts bot")``."""
        if not _connection_backed(tool_data):
            return None
        resolved = self._resolve_connection(tool_data)
        if resolved is None or resolved.row is None:
            return None
        from docsgpt.connectors.service import account_name

        return resolved.connector_name or tool_data.get("name") or "", account_name(resolved.row)

    def _build_tool_parameters(self, action: Dict, hidden: Optional[set] = None) -> Dict:
        """The JSON schema the model sees for ``action``.

        Parameters the model does not fill (fixed values) and ``hidden`` ones
        (values the connection fixes) are left out, so the model is never
        asked for them.

        A parameter is required when its section lists it in ``required`` (the
        JSON-schema form built-in and MCP tools use) or when it carries
        ``required: true`` itself (the form imported API actions use). An
        object parameter's own ``required`` list names its nested fields; it
        is kept on the parameter and never makes the parameter itself required.
        ``spec_required`` (an imported credential the spec requires) is for the
        settings page only and is left out too.
        """
        params = {"type": "object", "properties": {}, "required": []}
        listed: set = set()
        for section in PARAM_SECTIONS:
            block = action.get(section)
            if isinstance(block, dict) and isinstance(block.get("required"), list):
                listed.update(name for name in block["required"] if isinstance(name, str))
        for _section, k, v in iter_parameters(action):
            if not llm_fills(v) or (hidden and k in hidden):
                continue
            params["properties"][k] = {
                key: value
                for key, value in v.items()
                if key not in ("filled_by_llm", "value", "spec_required")
                and not (key == "required" and not isinstance(value, list))
            }
            if (v.get("required") is True or k in listed) and k not in params["required"]:
                params["required"].append(k)
        return params

    def _guardrail_tool_result(self, result: Any, tool_name: str, action_name: str) -> Any:
        """Scan a tool result before it fans out to the LLM, UI and journal.

        A tool result is untrusted third-party text on the same footing as a
        retrieved document, and it is a common exfiltration path for secrets
        that the calling API happened to echo back.

        A structured result (``api_tool``, MCP, search tools) is scanned as
        one ``path = value`` line per leaf (``_scan_text``). A clean one keeps
        its shape; a redacted one becomes the masked text, so no half-masked
        value survives inside it.

        A search tool's result is read out of retrieved documents, so the
        retrieval stage's local block and redact controls screen it first
        (``_screen_search_result``).
        """
        engine = getattr(self, "guardrail_engine", None)
        if engine is None:
            return result
        result = self._screen_search_result(engine, result, tool_name, action_name)
        if not engine.has_stage(GuardrailStage.TOOL_RESULT):
            return result
        text = _scan_text(result)
        if not text:
            return result
        # A search action's hits were screened one by one as retrieved documents
        # (``retrieval_screen``); its result, which joins them, then gets only
        # the whole-text controls, so the model check never scores them twice.
        screened = (
            (tool_name, action_name) in SCREENED_SEARCH_ACTIONS
            and self.retrieval_screen is not None
            and bool(engine.config.controls_for(GuardrailStage.RETRIEVAL, item_level=True))
        )
        try:
            engine.context.tool_name = tool_name
            engine.context.action_name = action_name
            decision = engine.evaluate(
                text, GuardrailStage.TOOL_RESULT, item_level=False if screened else None
            )
        except Exception as exc:
            if is_budget_exhausted(exc):
                raise
            logger.exception("Tool-result guardrail failed for %s.%s", tool_name, action_name)
            return result
        return resolve_tool_result(result, decision)

    def _screen_search_result(self, engine: Any, result: Any, tool_name: str, action_name: str) -> Any:
        """``screen_search_result``; a scan that fails lets the result through and logs, as the stage does."""
        try:
            return screen_search_result(engine, result, tool_name, action_name, self.screened_hit_texts)
        except Exception as exc:
            if is_budget_exhausted(exc):
                raise
            logger.exception("Retrieval screen of a tool result failed for %s.%s", tool_name, action_name)
            return result
        finally:
            self.screened_hit_texts.clear()

    def _resolve_connection(self, tool_data: Dict):
        """The connection a connection-backed tool runs with this turn, or None."""
        if not _connection_backed(tool_data):
            return None
        key = str(tool_data.get("id") or tool_data.get("connection_id"))
        if key not in self._connections:
            from docsgpt.connectors.resolve import resolve_connection

            try:
                self._connections[key] = resolve_connection(tool_data, self.user)
            except Exception as exc:
                if is_budget_exhausted(exc):
                    raise
                logger.exception("connection resolution failed for tool %s", key)
                self._connections[key] = None
        return self._connections[key]

    def _connection_parameters(self, tool_data: Dict) -> Dict:
        """Tool parameters the connection a call runs with sets, e.g. Telegram's default chat.

        Resolved like the credentials: in member mode each member's own
        connection (and so their own chat) applies. Only connectors with
        such fields are looked up.
        """
        if not _connection_backed(tool_data):
            return {}
        from docsgpt.connectors import catalog

        definition = catalog.definition_for_tool(tool_data.get("name") or "")
        if definition is None or not catalog.parameter_fields(definition.key):
            return {}
        key = str(tool_data.get("id") or tool_data.get("connection_id"))
        if key not in self._connection_params:
            resolved = self._resolve_connection(tool_data)
            params: Dict = {}
            if resolved is not None and resolved.available:
                from docsgpt.connectors.service import connection_parameters

                try:
                    params = connection_parameters(resolved.row)
                except Exception as exc:
                    if is_budget_exhausted(exc):
                        raise
                    logger.exception("connection parameters failed for tool %s", key)
            self._connection_params[key] = params
        return self._connection_params[key]

    def _connection_payload(self, resolved) -> Dict:
        """What the chat's Connect card needs; never an account or a secret.

        ``connection_id`` is only the caller's own connection, which the card
        reconnects in place; an owner's account (``owner_account``) is not
        the caller's to reconnect. ``owner_name`` (the owner's email) is
        withheld from API-key and public-link callers, who are strangers to
        the owner. A team's account, which only its Admins can reconnect,
        adds ``team_connection_id`` (any member may view it) and
        ``admins_told_at``, for the card's "Tell the Admins".
        """
        payload = {
            "connector_key": resolved.connector_key,
            "connector_name": resolved.connector_name,
            "status": (
                "missing" if resolved.row is None
                else (resolved.row.get("status") or "reconnect_needed")
            ),
            "owner_account": bool(resolved.delegated),
        }
        if resolved.row is not None and not resolved.delegated:
            payload["connection_id"] = str(resolved.row["id"])
        stranger = self.external_caller or self.public_link_caller
        if resolved.row is not None and resolved.delegated and not stranger:
            owner_name = ToolExecutor._owner_name(resolved.row.get("user_id"))
            if owner_name:
                payload["owner_name"] = owner_name
            if is_principal_id(resolved.row.get("user_id")):
                from docsgpt.connectors.service import admins_told_at

                payload["team_connection_id"] = str(resolved.row["id"])
                payload["admins_told_at"] = admins_told_at(resolved.row)
        return payload

    @staticmethod
    def _owner_name(user_id: Optional[str]) -> Optional[str]:
        """How the chat names a connection's owner ("Ask lena@… to reconnect it").

        The email on record, which is what sharing already shows members;
        a team's principal is named by its team ("Team Ops"), never by its id.
        None without one, and the card uses generic owner copy.

        Args:
            user_id: The connection owner's auth ``sub``.

        Returns:
            The owner's email or team label, or None.
        """
        if not user_id:
            return None
        try:
            with db_readonly() as conn:
                if is_principal_id(user_id):
                    return UsersRepository(conn).principal_labels([user_id]).get(user_id)
                return UsersRepository(conn).emails_for([user_id]).get(user_id)
        except Exception as exc:
            if is_budget_exhausted(exc):
                raise
            logger.exception("owner name lookup failed")
            return None

    def _tool_requests_full(self) -> bool:
        """Whether this agent already has as many open tool requests as it may (read once per turn)."""
        if self._requests_full is None:
            self._requests_full = unattended_approvals.tool_requests_full(self.agent_id)
        return self._requests_full

    def _team_key_approval_refusal(self) -> Optional[str]:
        """Why a call that needs approval can't wait for one in this run, or None when it can.

        A team agent called with its API key (widget, API, ``/v1``) runs as
        the team's principal, which nobody signs in as: a pause saved under it
        would reach nobody and expire unseen. So the call is refused, with a
        reason the caller reads. This is the one place that decides it; asking
        the team's Admins instead is planned to replace it.

        Returns:
            The refusal for the caller, or None when someone can approve.
        """
        if not is_principal_id(self.user):
            return None
        return (
            "This action needs someone to approve it, and nobody can approve it for a call made with a team "
            "agent's API key. Ask the team to run it from the team's chat in DocsGPT instead."
        )

    def check_pause(self, tools_dict: Dict, call, llm_class_name: str) -> Optional[Dict]:
        """Return a pending-action dict (approval / client / headless_denied) or None.

        In headless mode the dict's pause_type is ``headless_denied`` so the
        upstream loop synthesizes a tool result instead of pausing (nothing can
        resume a scheduled / webhook run).
        """
        request_memo.stop()
        parser = ToolActionParser(llm_class_name, name_mapping=self._name_to_tool)
        tool_id, action_name, call_args = parser.parse_args(call)
        try:
            call_args, unchecked = self._sealed(call_args), False
        except secret_refs.RedactionUnavailable:
            call_args, unchecked = {}, True
        call_id = getattr(call, "id", None) or str(uuid.uuid4())
        llm_name = getattr(call, "name", "")

        if tool_id is None or action_name is None or tool_id not in tools_dict:
            return None  # Will be handled as error by execute()

        tool_data = tools_dict[tool_id]
        arguments = call_args if isinstance(call_args, dict) else {}

        def denied(reason: str, error_type: str = "tool_not_allowed") -> Dict:
            """The ``headless_denied`` pending action: the call is refused with ``reason`` instead of paused."""
            return {
                "call_id": call_id,
                "name": llm_name,
                "tool_name": tool_data.get("name", "unknown"),
                "tool_id": tool_id,
                "action_name": action_name,
                "llm_name": llm_name,
                "arguments": arguments,
                "pause_type": "headless_denied",
                "deny_reason": reason,
                "error_type": error_type,
                "thought_signature": getattr(call, "thought_signature", None),
            }

        # Refused before anything is asked about or run: the arguments may hold a secret nobody could check.
        if unchecked:
            return denied(_ARGUMENTS_UNCHECKED_REASON, ARGUMENTS_UNCHECKED)

        if self._is_ask_user(tool_data):
            return self._ask_user_pause(call, call_id, llm_name, tool_id, tool_data, action_name, arguments)

        # It never waits for anybody, and its page must reach no record of a refused call.
        if self._is_show_visual(tool_data):
            return None

        # Client-side tools
        if tool_data.get("client_side"):
            if self.headless:
                return denied("Client-side tools cannot run in headless / scheduled runs.")
            return {
                "call_id": call_id,
                "name": llm_name,
                "tool_name": tool_data.get("name", "unknown"),
                "tool_id": tool_id,
                "action_name": action_name,
                "llm_name": llm_name,
                "arguments": arguments,
                "pause_type": "requires_client_execution",
                "thought_signature": getattr(call, "thought_signature", None),
            }

        # A tool on a team's own account never runs outside the team, and
        # not while that account is paused; nobody in this chat can change
        # either, so the call is refused rather than paused on a card.
        resolved = self._resolve_connection(tool_data)
        refusal = self._team_connection_denial(resolved)
        if refusal is not None:
            error_type, reason = refusal
            return denied(reason, error_type)
        # A tool whose connection needs signing in pauses on a Connect card
        # (the approval card's connection variant) instead of failing; the
        # user connects, then continues, and the pending call resumes.
        if resolved is not None and not resolved.available:
            if self.headless or self.external_caller:
                return denied(
                    f"{resolved.connector_name or 'This service'} needs to be connected before this tool can run.",
                    "connection_required",
                )
            return {
                "call_id": call_id,
                "name": llm_name,
                "tool_name": tool_data.get("name", "unknown"),
                "tool_id": tool_id,
                "action_name": action_name,
                "llm_name": llm_name,
                "arguments": arguments,
                "pause_type": "awaiting_approval",
                "connection_required": self._connection_payload(resolved),
                "thought_signature": getattr(call, "thought_signature", None),
            }

        # Approval required
        if tool_data["name"] == "api_tool":
            action_data = tool_data.get("config", {}).get("actions", {}).get(action_name, {})
        else:
            action_data = next(
                (a for a in tool_data.get("actions", []) if a["name"] == action_name),
                {},
            )

        require_approval = bool(action_data.get("require_approval"))
        # ``denylist_forced`` marks a prompt the hard denylist mandates; a
        # headless allowlist must never bypass it (see below).
        denylist_forced = False
        # ``remote_device`` decides per-invocation based on the live device
        # state (``approval_mode``, sticky patterns, allow/denylist). The
        # cached ``user_tools.actions[].require_approval`` snapshot does
        # not reflect later approval-mode changes nor command-level
        # heuristics, so consult the tool directly.
        if tool_data.get("name") == "remote_device":
            require_approval, denylist_forced = self._remote_device_requires_approval(
                tool_data,
                action_name,
                arguments,
            )
        elif tool_data.get("name") == "code_executor":
            # The deployment-level ``config.require_approval`` is authoritative
            # over the cached action snapshot, so consult the tool directly.
            require_approval = (
                self._code_executor_requires_approval(
                    tool_data,
                    action_name,
                    arguments,
                )
                or require_approval
            )
        elif tool_data.get("name") == "monitor":
            # A monitor that replays an approval-gated call asks for that
            # approval once, when it is created.
            from docsgpt.monitors.service import create_needs_approval

            require_approval = create_needs_approval(self, action_name, arguments) or require_approval

        # An admin forbade changes through this connector (GitHub): its tool
        # already calls the read-only endpoint, so say why instead of failing.
        if resolved is not None and not resolved.writes_allowed:
            from docsgpt.connectors.permissions import ACCESS_WRITE, action_access

            if action_access(tool_data.get("name"), action_data) == ACCESS_WRITE:
                return denied(
                    f"An admin turned off changes through {resolved.connector_name or 'this service'}. "
                    "It can only look things up."
                )

        # A member running someone else's account (a shared tool in owner
        # mode) always confirms write actions, whatever the owner chose for
        # themselves.
        if not require_approval and resolved is not None and resolved.delegated:
            from docsgpt.connectors.permissions import ACCESS_WRITE, action_access

            require_approval = action_access(tool_data.get("name"), action_data) == ACCESS_WRITE

        # An API-key caller writes with the owner's credentials only with the
        # owner's say-so: nobody can approve in a widget, and "Always allow"
        # was the owner's choice for themselves, not for anyone with the key.
        # A public-link user is a stranger to the owner, so their approval
        # can't stand in for the owner's either.
        if (self.external_caller or self.public_link_caller) and self._on_owner_credentials(
            tool_data, resolved, action_name
        ):
            from docsgpt.connectors.permissions import ACCESS_WRITE, action_access

            if action_access(tool_data.get("name"), action_data) == ACCESS_WRITE:
                entry = f"{tool_data.get('id') or tool_id}:{action_name}"
                if entry in self.api_write_allowlist:
                    return None
                route = "for API or widget callers" if self.external_caller else "from its public link"
                target = (
                    f"the owner's {resolved.connector_name} account"
                    if resolved is not None and resolved.connector_name
                    else "the owner's credentials"
                )
                return denied(
                    f"This agent can't take this action with {target} {route}. "
                    "The owner can allow it in the agent's Access details."
                )

        # A call that carries a link secret reference always asks the user,
        # whatever the tool's mode: approving it is what fills the secret in.
        # One that can't take a secret at all is refused here, before it runs.
        secret_plan = secret_refs.plan(self, tool_data, action_name, arguments)
        if secret_plan is not None:
            if secret_plan.refusal:
                return denied(secret_plan.refusal)
            require_approval = True

        if self.chat_resume and (tool_id, action_name) in self.chat_resume.fresh:
            require_approval = True
        if require_approval:
            # Asked in Activity instead of refused (the agent's setting), except a call
            # carrying a link secret: approving it fills the owner's secret in, which only
            # the person chatting may do.
            asks = self.asks_for_approval and secret_plan is None
            # Why the call can't wait for someone to approve it, or None when it can.
            if self.headless:
                tool_row_id = str(tool_data.get("id") or tool_id)
                # A denylist-forced prompt is never pre-authorizable: a
                # scheduled/headless run with the device allowlisted must
                # still be denied a denylisted command. Only non-forced
                # approvals honor the allowlist bypass.
                if tool_row_id in self.tool_allowlist and not denylist_forced:
                    # Pre-authorized for headless execution — fall through.
                    return None
                refusal = "This tool requires approval and is not in the run's tool_allowlist."
            else:
                refusal = self._team_key_approval_refusal()
            # Asking instead lifts the refusal, up to the cap on the agent's open requests. A headless
            # run that asks never carries a secret plan (``asks`` excludes it), so it passes None below.
            if refusal is not None and asks and self._tool_requests_full():
                asks, refusal = False, TOO_MANY_WAITING
            if refusal is not None and not asks:
                return denied(refusal)
            return self._approval_payload(
                call, call_id, llm_name, tool_id, tool_data, action_name, action_data, arguments, resolved,
                secret_plan,
            )

        return None

    def _approval_payload(
        self,
        call: Any,
        call_id: str,
        llm_name: str,
        tool_id: str,
        tool_data: Dict,
        action_name: str,
        action_data: Dict,
        arguments: Dict,
        resolved: Any,
        secret_plan: Any,
    ) -> Dict:
        """The ``awaiting_approval`` pending action of a call that waits for someone to approve it.

        What the approval card (or a ``tool`` request) shows: the tool and its
        action, the arguments as the model sent them, what will be sent once
        fixed values replace them, the service a connection-backed tool acts
        on, a remote device, and the link secrets approving fills in.

        Returns:
            The pending action.
        """
        payload = {
            "call_id": call_id,
            "name": llm_name,
            "tool_name": tool_data.get("name", "unknown"),
            "tool_id": tool_id,
            "action_name": action_name,
            "llm_name": llm_name,
            "arguments": arguments,
            "pause_type": "awaiting_approval",
            "thought_signature": getattr(call, "thought_signature", None),
        }
        # The card names the service a connection-backed tool acts on
        # (logo + "GitHub · Create issue"), never the account behind it.
        if resolved is not None and resolved.connector_key:
            from docsgpt.connectors.permissions import action_access

            payload["connector_key"] = resolved.connector_key
            payload["connector_name"] = resolved.connector_name
            payload["access"] = action_access(tool_data.get("name"), action_data)
        # The card shows what will be sent: fixed values replace what the
        # model asked for. ``arguments`` stays as the model sent it, since
        # resuming replays it to the model, which never sees fixed values.
        sent = sent_arguments(action_data, arguments, self._connection_parameters(tool_data))
        if action_data and sent != arguments:
            payload["sent_arguments"] = sent
        # Surface the device id so the approval UI can offer a
        # "don't ask again" sticky-pattern action for remote devices.
        if tool_data.get("name") == "remote_device":
            config = tool_data.get("config") or {}
            if config.get("device_id"):
                payload["device_id"] = config["device_id"]
        # The card says approving fills these link secrets in.
        if secret_plan is not None:
            payload["secret_refs"] = list(secret_plan.refs)
            # Named by its monitor: a bare id means nothing to the user.
            ref_labels = secret_refs.labels(str(self.user or ""), secret_plan.refs) if self.user else {}
            if ref_labels:
                payload["secret_ref_labels"] = ref_labels
        return payload

    @staticmethod
    def _is_ask_user(tool_data: Dict) -> bool:
        """Whether ``tool_data`` is the server-attached ``ask_user`` tool (a client tool of that name is not)."""
        return tool_data.get("name") == ask_user.ASK_USER and not tool_data.get("client_side")

    def _ask_user_check(self, arguments: Dict) -> Tuple[Optional[str], Optional[str], Optional[str], List[Dict]]:
        """Whether an ``ask_user`` call may ask, and its questions normalized.

        Questions that can't be shown count towards the one corrected try the
        model gets.

        Args:
            arguments: The call's arguments.

        Returns:
            ``(model text, reason, message, questions)``: the first two are set
            when the call is refused (what the model is told, and the short
            reason kept on the message); otherwise the normalized questions.
        """
        if self.offers_questions is not True:
            return ask_user.UNAVAILABLE_TEXT, "questions can't be shown here", None, []
        if self.questions_asked is True:
            return ask_user.ONE_ROUND_TEXT, "already asked in this turn", None, []
        if isinstance(self.calls_this_round, int) and self.calls_this_round > 1:
            return ask_user.NOT_ALONE_TEXT, "called beside other tools", None, []
        try:
            message, questions = normalize_questions(arguments)
        except QuestionsInvalid as exc:
            last_try = self._invalid_questions >= 1
            self._invalid_questions += 1
            if last_try:
                # No third try: the model answers without asking.
                self.questions_asked = True
            return ask_user.invalid_text(exc.problems, last_try), "the questions were invalid", None, []
        return None, None, message, questions

    def _ask_user_pause(
        self,
        call: Any,
        call_id: str,
        llm_name: str,
        tool_id: str,
        tool_data: Dict,
        action_name: str,
        arguments: Dict,
    ) -> Optional[Dict]:
        """What ``check_pause`` returns for an ``ask_user`` call.

        A call that may not ask is refused (the ``headless_denied`` shape the
        LLM handler answers with ``model_text``); otherwise the turn pauses on
        ``awaiting_answer``, carrying the normalized questions as its
        arguments.

        Args:
            call: The model's tool call.
            call_id: Its id.
            llm_name: The name the model called it by.
            tool_id: The tool's key in the turn's tools.
            tool_data: The tool.
            action_name: The action's name.
            arguments: The call's arguments.

        Returns:
            The pause or the refusal.
        """
        base = {
            "call_id": call_id,
            "name": llm_name,
            "tool_name": tool_data.get("name", ask_user.ASK_USER),
            "tool_id": tool_id,
            "action_name": action_name,
            "llm_name": llm_name,
            "arguments": arguments,
            "thought_signature": getattr(call, "thought_signature", None),
        }
        model_text, reason, message, questions = self._ask_user_check(arguments)
        if model_text is not None:
            # A refused round shows nothing, so none of the model's text goes
            # to the client, the journal or the kept record; the model's own
            # call reaches it from the call itself.
            return {
                **base,
                "arguments": {},
                "pause_type": "headless_denied",
                "deny_reason": f"Questions not asked: {reason}.",
                "model_text": model_text,
                "error_type": "questions_not_asked",
            }
        self.questions_asked = True
        screened = self._screened_questions(message, questions)
        if screened is None:
            return {**base, "arguments": {}, "pause_type": ask_user.QUESTIONS_BLOCKED}
        message, questions = screened
        # The model's own wording must not reach the client or the paused
        # state: the arguments are the screened cards, so whatever the cards
        # leave out (a fourth question, an extra key, text past a cap) and the
        # screen therefore never saw stays out too. They are held once, as the
        # arguments; clients get them beside the call too
        # (``ask_user.question_payload`` / ``client_pending_call``).
        return {
            **base,
            "arguments": {"message": message, "questions": questions},
            "pause_type": ask_user.AWAITING_ANSWER,
        }

    def _screened_questions(
        self, message: Optional[str], questions: List[Dict]
    ) -> Optional[Tuple[Optional[str], List[Dict]]]:
        """The normalized questions after the turn's output controls, or None when a control blocked them.

        A block is left in :attr:`questions_blocked`, which ends the turn as a
        blocked answer does.

        Args:
            message: The cards' lead-in line.
            questions: The normalized questions.

        Returns:
            ``(message, questions)`` as they may be shown, or None.
        """
        if self.question_screen is None:
            return message, questions
        screened_message, screened, block = self.question_screen(message, questions)
        if block is not None:
            self.questions_blocked = block
            return None
        return screened_message, screened

    def _refuse_unchecked(self, tool_id: str, tool_data: Dict, call_id: str, llm_name: str, action_name: str):
        """Refuse a call whose arguments could not be checked for shown secrets, as ``check_pause`` does.

        Nothing runs; the call is journaled and kept as failed with its
        arguments withheld.

        Args:
            tool_id: The call's key in the tools dict.
            tool_data: The tool.
            call_id: The call's id.
            llm_name: The name the model called it by.
            action_name: The tool's action.

        Yields:
            The call's ``tool_call`` event.

        Returns:
            ``(tool result, call id)``.
        """
        model_text, journal_error = refusal_texts(self, _ARGUMENTS_UNCHECKED_REASON)
        refused = {
            "call_id": call_id,
            "name": llm_name,
            "llm_name": llm_name,
            "tool_name": tool_data.get("name", "unknown"),
            "tool_id": tool_data.get("id") or tool_id,
            "action_name": action_name,
            "arguments": {},
            "error_type": ARGUMENTS_UNCHECKED,
        }
        entry = record_refused_call(
            self, refused, reason=_ARGUMENTS_UNCHECKED_REASON, model_text=model_text, journal_error=journal_error
        )
        yield {"type": "tool_call", "data": dict(entry)}
        return model_text, call_id

    def _ask_user_unavailable(self, call_id: str, llm_name: str):
        """Refuse an ``ask_user`` call that reached execution: questions are only ever asked by pausing.

        ``check_pause`` pauses or refuses every ``ask_user`` call, so this runs
        only for a caller that skipped it. Nothing of the call is kept.

        Args:
            call_id: The call's id.
            llm_name: The name the model called it by.

        Yields:
            The call's ``tool_call`` event.

        Returns:
            ``(tool result, call id)``.
        """
        record: Dict[str, Any] = {
            "tool_name": ask_user.ASK_USER,
            "call_id": call_id,
            "action_name": llm_name,
            "arguments": {},
            "result": ask_user.UNAVAILABLE_TEXT,
            "error": "Questions not asked: questions can't be shown here.",
            "error_type": "questions_not_asked",
            "status": "error",
        }
        yield {"type": "tool_call", "data": dict(record)}
        self.tool_calls.append(record)
        return record["result"], call_id

    @staticmethod
    def _is_show_visual(tool_data: Mapping[str, Any]) -> bool:
        """Whether a tool is the built-in ``show_visual``, not a client's tool of that name."""
        return tool_data.get("name") == SHOW_VISUAL and not tool_data.get("client_side")

    def _show_visual(self, tool_data: Dict, call_id: str, llm_name: str, call_args: Any):
        """Show the page the model wrote: check it, screen it, and keep it with the answer.

        The page is in its artifact alone. Every event, the journal and the
        saved call have only the title, and nothing at all of a page the output
        controls hold back.

        Args:
            tool_data: The tool.
            call_id: The call's id.
            llm_name: The name the model called it by.
            call_args: The call's arguments.

        Yields:
            The call's ``tool_call`` events.

        Returns:
            ``(tool result, call id)``.
        """
        entry: Dict[str, Any] = {
            "tool_name": SHOW_VISUAL, "call_id": call_id, "action_name": llm_name, "arguments": {},
        }
        scope = {"message_id": self.message_id, "scope": self.journal_scope, "user_id": self.user}
        journaled = {"tool_id": tool_data.get("id"), "agent_id": self.agent_id, **scope}
        page: Optional[Tuple[str, str]] = None
        try:
            title, html, text = visual_pages.checked_page(call_args if isinstance(call_args, dict) else {})
            if self.visual_screen is not None and self.visual_screen(f"{title}\n{text}"):
                raise visual_pages.VisualRefused(
                    "Not shown: a content rule held it back. Don't try it again; answer without a visual."
                )
            page = title, html
            entry["arguments"] = {"title": title}
        except visual_pages.VisualRefused as refused:
            entry.update(status="error", result=str(refused))
            if refused.error_type:
                entry["error_type"] = refused.error_type
        except Exception as exc:
            if is_budget_exhausted(exc):
                raise
            logger.exception("Could not check a visual")
            entry.update(
                status="error", result="Not shown: the page could not be checked. Answer with text and a Markdown table."
            )
        proposed = _record_proposed(call_id, SHOW_VISUAL, SHOW_VISUAL, entry["arguments"], **journaled)
        if page is not None:
            yield {"type": "tool_call", "data": {**entry, "status": "pending"}}
            try:
                visual_id = visual_pages.keep_page(self.user or "local", self.conversation_id, self.message_id, *page)
                entry.update(
                    status="completed", result=visual_pages.SHOWN, visual={"id": visual_id, "title": page[0]}
                )
            except visual_pages.VisualRefused as refused:
                entry.update(status="error", result=str(refused))
        # A diagram sent on to the reply (``error_type``) is no failure.
        if entry["status"] == "completed" or entry.get("error_type"):
            _mark_executed(
                call_id, entry["result"], proposed_ok=proposed, tool_name=SHOW_VISUAL, action_name=SHOW_VISUAL,
                arguments=entry["arguments"], **journaled,
            )
        elif proposed:
            _mark_failed(call_id, entry["result"], **scope)
        self.tool_calls.append(entry)
        yield {"type": "tool_call", "data": dict(entry)}
        return entry["result"], call_id

    def _team_connection_denial(self, resolved) -> Optional[Tuple[str, str]]:
        """``(error_type, reason)`` when a team connection keeps this call from running, else None.

        Args:
            resolved: What :func:`resolve_connection` picked, or None.

        Returns:
            :data:`TEAM_CONNECTION_OUTSIDE` for a caller outside the team,
            :data:`CONNECTION_PAUSED` while the account is paused, or None.
        """
        if resolved is None:
            return None
        service_name = resolved.connector_name or "this service"
        if self._team_connection_refused(resolved):
            return TEAM_CONNECTION_OUTSIDE, (
                f"This tool uses a team's {service_name} account, which only that team's members can use in the app."
            )
        if resolved.paused_for is not None:
            return CONNECTION_PAUSED, (
                f"The team's {service_name} account is paused. A team Admin can reconnect it in Connectors."
            )
        return None

    def _on_owner_credentials(self, tool_data: Dict, resolved, action_name: Optional[str] = None) -> bool:
        """Whether a call would act with credentials the caller doesn't hold.

        The connection's account when there is one, else the tool owner's
        stored credentials (see ``holds_owner_credentials``). An API-key
        caller and any scheduled run hold none of their own: the run acts as
        the owner. A public-link user in the app holds their own account only.

        Args:
            tool_data: The ``user_tools`` row being called.
            resolved: The connection ``resolve_connection`` picked, or None.
            action_name: The action called; an API tool action carries its
                own headers and query values.

        Returns:
            True when the call would use someone else's credentials.
        """
        from docsgpt.connectors.permissions import holds_owner_credentials

        if resolved is not None:
            holder = (resolved.row or {}).get("user_id")
        elif holds_owner_credentials(tool_data, action_name):
            holder = tool_data.get("user_id")
        else:
            return False
        if self.external_caller or self.headless:
            return True
        return holder != self.user

    def _remote_device_requires_approval(
        self,
        tool_data: Dict,
        action_name: str,
        arguments: Dict,
    ) -> tuple[bool, bool]:
        """Live approval decision for a ``remote_device`` invocation.

        Instantiates ``RemoteDeviceTool`` with the cached config and the
        executor's user context, then asks it to evaluate the command.
        Returns ``(requires_approval, denylist_forced)``. Falls back to a
        denylist-forced prompt on any error so a misconfigured device never
        silently bypasses the prompt — not even via the headless allowlist.
        """
        try:
            from docsgpt.agents.tools.remote_device import RemoteDeviceTool

            tool = RemoteDeviceTool(
                config=tool_data.get("config") or {},
                user_id=self.user,
            )
            return tool.preview_decision(action_name, arguments)
        except Exception as exc:
            if is_budget_exhausted(exc):
                raise
            logger.exception(
                "remote_device preview_decision failed; defaulting to a forced prompt",
            )
            return True, True

    def _code_executor_requires_approval(
        self,
        tool_data: Dict,
        action_name: str,
        arguments: Dict,
    ) -> bool:
        """Live approval decision for a ``code_executor`` invocation.

        Honors the deployment-level ``config.require_approval`` even when the
        cached action snapshot is stale. Fails closed (require approval) on any
        error so a misconfigured tool never silently runs untrusted code.
        """
        try:
            from docsgpt.agents.tools.code_executor import CodeExecutorTool

            tool = CodeExecutorTool(
                tool_config=tool_data.get("config") or {},
                user_id=self.user,
            )
            requires_approval, _forced = tool.preview_decision(action_name, arguments)
            return requires_approval
        except Exception as exc:
            if is_budget_exhausted(exc):
                raise
            logger.exception(
                "code_executor preview_decision failed; defaulting to a prompt",
            )
            return True

    @staticmethod
    def _advertisable_action_names(tools_dict: Dict) -> set:
        """Action names a ``tools_dict`` would expose, mirroring pass 1 of
        :meth:`prepare_tools_for_llm`.

        The model calls ACTION names (``run_code``), never tool names
        (``code_executor``), so a fallback built from ``tool["name"]`` names
        strings that cannot resolve — feeding the very retry loop the
        correctable error exists to break.
        """
        names = set()
        apps_on = mcp_apps.enabled()
        for tool in (tools_dict or {}).values():
            tool = tool or {}
            if tool.get("name") == "api_tool":
                actions = (tool.get("config") or {}).get("actions") or {}
                actions = actions.values() if isinstance(actions, dict) else actions
            else:
                actions = tool.get("actions") or []
            for action in actions:
                if not isinstance(action, dict) or not action.get("active", True):
                    continue
                if apps_on and not mcp_apps.visible_to_model(action):
                    continue
                if action.get("name"):
                    names.add(str(action["name"]))
        return names

    def _available_tool_names(self, tools_dict: Dict, exclude: Optional[str] = None) -> str:
        """Render the names the model can actually call, for a correctable error.

        Prefer the LLM-visible action names assigned by
        :meth:`prepare_tools_for_llm` — those are the strings the model puts in
        a tool call. Fall back to tool names when the mapping has not been built
        (headless paths, tests). Never the internal tool ids: quoting those
        tells the model nothing about what to call instead.

        Narrowed to ``tools_dict`` so a call made with a restricted toolset is
        never told to call something out of scope, and capped: this string is
        returned as a tool RESULT, so it joins the message history and is
        re-sent on every later round. Uncapped, a large MCP fleet turns one
        failed call into kilobytes of prose duplicating the tool schema the
        provider already received.
        """
        scope = set(tools_dict or {})
        # With actions held back for search, only the listed ones are named.
        catalog = getattr(self, "tool_catalog", None)
        searching = catalog is not None and getattr(catalog, "searching", False) is True
        if searching:
            names = sorted(e.name for e in catalog.active_entries() if not scope or e.tool_id in scope)
        else:
            names = sorted(
                name
                for (tool_id, _action), name in self._tool_to_name.items()
                if not scope or tool_id in scope
            )
        if not names:
            names = sorted(self._advertisable_action_names(tools_dict or {}))
        names = [str(name) for name in names if name != exclude]
        if len(names) > self.MAX_ADVERTISED_TOOL_NAMES:
            hidden = len(names) - self.MAX_ADVERTISED_TOOL_NAMES
            names = names[: self.MAX_ADVERTISED_TOOL_NAMES] + [f"and {hidden} more"]
        if searching:
            others = [name for name in names if name != "search_tools"]
            if not others:
                return "search_tools, which finds the rest"
            return f"{', '.join(others)}; search_tools finds more"
        return ", ".join(names) if names else "(none available)"

    # After this many unresolvable calls to the same name, refuse rather than
    # re-run.
    UNRESOLVABLE_CALL_LIMIT = 2

    # Cap on names rendered into a failed-call result; see
    # :meth:`_available_tool_names`.
    MAX_ADVERTISED_TOOL_NAMES = 30

    def execute(self, tools_dict: Dict, call, llm_class_name: str, *, activate_deferred: bool = True):
        """Execute a tool call. Yields status events, returns (result, call_id).

        ``activate_deferred`` off (code calling tools, not the model) runs an
        action held back for ``search_tools`` without adding it to the model's tools.

        Every call is recorded as an ``execute_tool`` trace span; its outcome
        is read from the ``tool_calls`` entry each branch of :meth:`_execute`
        appends, so the span matches what the conversation stores.
        """
        request_memo.stop()
        from docsgpt.activity.flags import check_stream

        check_stream(getattr(self, "message_id", None))
        self.structured_result = None
        self._held_structured = None
        # An action held back for search runs when called by its exact name,
        # and the model gets its schema for the rest of the turn.
        catalog = getattr(self, "tool_catalog", None)
        if activate_deferred and catalog is not None and callable(getattr(catalog, "activate", None)):
            catalog.activate([getattr(call, "name", None)])
        span = record_tool_span_start(call)
        recorded = len(self.tool_calls)
        try:
            outcome = yield from self._execute(tools_dict, call, llm_class_name)
        except Exception as exc:
            # A tool's exception text can quote its response; like tool
            # output it goes only into the capture-gated preview.
            span.preview("error", str(exc))
            span.error = f"Tool call failed ({type(exc).__name__})"
            span.end(tracing.STATUS_ERROR, attributes={"error.type": type(exc).__name__})
            raise
        except GeneratorExit:
            span.end(tracing.STATUS_CANCELLED)
            raise
        data = self.tool_calls[-1] if len(self.tool_calls) > recorded else {}
        finish_tool_span(span, data)
        self._note_cannot_complete(data)
        return outcome

    def _note_cannot_complete(self, data: Dict) -> None:
        """Keep the reason of the first ``report_cannot_complete`` call that ran."""
        if data.get("tool_name") != REPORT_CANNOT_COMPLETE or data.get("status") == "error":
            return
        # Read with a default: some callers build an executor without ``__init__``.
        if getattr(self, "cannot_complete", None):
            return
        arguments = data.get("arguments") if isinstance(data.get("arguments"), dict) else {}
        reason = " ".join(str(arguments.get("reason") or "").split())
        if reason:
            self.cannot_complete = reason[:500]

    def _execute(self, tools_dict: Dict, call, llm_class_name: str):
        parser = ToolActionParser(llm_class_name, name_mapping=self._name_to_tool)
        tool_id, action_name, call_args = parser.parse_args(call)
        try:
            call_args, unchecked = self._sealed(call_args), False
        except secret_refs.RedactionUnavailable:
            call_args, unchecked = {}, True
        llm_name = getattr(call, "name", "unknown")

        call_id = getattr(call, "id", None) or str(uuid.uuid4())
        unresolvable = tool_id is None or action_name is None or tool_id not in tools_dict

        # A tool the model invented will never resolve, so re-running it just
        # burns the turn's iteration budget on an identical failure. From the
        # third attempt on, hand back a directive message instead of the generic
        # error. Scoped to an unknown *name*: a registered tool whose arguments
        # merely failed to decode is recoverable, and refusing it would strand a
        # working tool for the rest of the turn.
        #
        # Keyed on the NAME ALONE. Keying on the payload too made the guard a
        # no-op in the case it exists for: told a call failed, a model varies
        # its arguments on the next attempt, minting a fresh counter every
        # round and never reaching the limit. Arguments cannot rescue an
        # unknown name anyway — ``ToolActionParser`` resolves from ``call.name``
        # only — and the "two different malformed bodies" case this used to
        # protect belongs to REGISTERED tools, which the
        # ``llm_name not in self._name_to_tool`` gate already excludes.
        if llm_name == SHOW_VISUAL and llm_name not in self._name_to_tool:
            # Called where it is not offered, as an earlier answer did: the page is kept nowhere.
            self.page_calls.add(llm_name)
            if isinstance(call_args, dict):
                call_args = {key: value for key, value in call_args.items() if key not in ("html", "mermaid")}
        if unresolvable and llm_name not in self._name_to_tool:
            failures = self._unresolvable_calls.get(llm_name, 0)
            # Count before refusing, so the message and the log escalate rather
            # than freezing at the limit for the rest of the turn.
            self._unresolvable_calls[llm_name] = failures + 1
            if failures >= self.UNRESOLVABLE_CALL_LIMIT:
                repeated = (
                    f"'{llm_name}' has already failed {failures} times and will keep "
                    f"failing — it is not a tool that exists. Stop calling it and "
                    f"either use a different tool "
                    f"({self._available_tool_names(tools_dict, exclude=llm_name)}) or answer without one."
                )
                logger.warning(
                    "tool_call_repeated_failure",
                    extra={"llm_tool_name": llm_name, "call_id": call_id, "failures": failures},
                )
                tool_call_data = {
                    "tool_name": "unknown",
                    "call_id": call_id,
                    "action_name": llm_name,
                    "arguments": call_args if isinstance(call_args, dict) else {},
                    "result": repeated,
                    "status": "error",
                }
                # Journal it like the branches below, so a hallucination storm
                # is not under-counted in the analytics used to size it.
                if _record_proposed(
                    call_id,
                    "unknown",
                    llm_name or "unknown",
                    call_args if isinstance(call_args, dict) else {},
                    message_id=self.message_id,
                    scope=self.journal_scope,
                    user_id=self.user,
                    agent_id=self.agent_id,
                ):
                    _mark_failed(
                        call_id,
                        repeated,
                        message_id=self.message_id,
                        scope=self.journal_scope,
                        user_id=self.user,
                    )
                yield {"type": "tool_call", "data": {**tool_call_data, "status": "error"}}
                self.tool_calls.append(tool_call_data)
                return repeated, call_id

        if tool_id is None or action_name is None:
            # Say which half actually failed. Reporting a name problem for a
            # registered tool whose arguments were merely malformed is what sent
            # one production investigation down the wrong path.
            name_is_known = llm_name in self._name_to_tool
            parse_reason = (
                "its arguments were not a valid JSON object"
                if name_is_known
                else "the tool name could not be resolved and its arguments were not a JSON object"
            )
            logger.error(
                "tool_call_parse_failed",
                extra={
                    "llm_class_name": llm_class_name,
                    "llm_tool_name": llm_name,
                    "call_id": call_id,
                },
            )

            tool_call_data = {
                "tool_name": "unknown",
                "call_id": call_id,
                "action_name": llm_name,
                "arguments": call_args or {},
                "result": (
                    f"Could not run '{llm_name}': {parse_reason}. "
                    f"Available tools: {self._available_tool_names(tools_dict)}."
                ),
                "status": "error",
            }
            # Journal the malformed call so it still shows up in tool analytics.
            if _record_proposed(
                call_id,
                "unknown",
                llm_name or "unknown",
                call_args if isinstance(call_args, dict) else {},
                message_id=self.message_id,
                scope=self.journal_scope,
                user_id=self.user,
                agent_id=self.agent_id,
            ):
                _mark_failed(
                    call_id,
                    tool_call_data["result"],
                    message_id=self.message_id,
                    scope=self.journal_scope,
                    user_id=self.user,
                )
            yield {"type": "tool_call", "data": {**tool_call_data, "status": "error"}}
            self.tool_calls.append(tool_call_data)
            return tool_call_data["result"], call_id

        if tool_id not in tools_dict:
            logger.error(
                "tool_id_not_found",
                extra={
                    "tool_id": tool_id,
                    "llm_tool_name": llm_name,
                    "call_id": call_id,
                    "available_tool_count": len(tools_dict),
                },
            )

            tool_call_data = {
                "tool_name": "unknown",
                "call_id": call_id,
                "action_name": llm_name,
                "arguments": call_args,
                "result": (
                    f"Could not run '{llm_name}': no such tool. "
                    f"Available tools: {self._available_tool_names(tools_dict)}."
                ),
                "status": "error",
            }
            # Journal the unresolvable call so it still shows up in tool analytics.
            if _record_proposed(
                call_id,
                "unknown",
                llm_name or "unknown",
                call_args if isinstance(call_args, dict) else {},
                message_id=self.message_id,
                scope=self.journal_scope,
                user_id=self.user,
                agent_id=self.agent_id,
            ):
                _mark_failed(
                    call_id,
                    tool_call_data["result"],
                    message_id=self.message_id,
                    scope=self.journal_scope,
                    user_id=self.user,
                )
            yield {"type": "tool_call", "data": {**tool_call_data, "status": "error"}}
            self.tool_calls.append(tool_call_data)
            return tool_call_data["result"], call_id

        tool_data = tools_dict[tool_id]
        if unchecked:
            # ``check_pause`` refuses it the same way; this covers a caller that skipped it (an approved
            # call's resume, whose lookup failed this time).
            return (yield from self._refuse_unchecked(tool_id, tool_data, call_id, llm_name, action_name))
        tool_call_data = {
            "tool_name": tools_dict[tool_id]["name"],
            "call_id": call_id,
            "action_name": llm_name,
            "arguments": call_args,
        }
        if self._is_ask_user(tool_data):
            return (yield from self._ask_user_unavailable(call_id, llm_name))
        if self._is_show_visual(tool_data):
            return (yield from self._show_visual(tool_data, call_id, llm_name, call_args))
        if self._app_only(tool_data, action_name):
            refused = f"'{llm_name}' is called only by its app's view in the chat, not by the model. Nothing ran."
            tool_call_data["result"] = refused
            tool_call_data["status"] = "error"
            # Journaled like the other refused calls, so tool analytics count it.
            if _record_proposed(
                call_id,
                tool_data["name"],
                action_name,
                call_args if isinstance(call_args, dict) else {},
                tool_id=tool_data.get("id"),
                message_id=self.message_id,
                scope=self.journal_scope,
                user_id=self.user,
                agent_id=self.agent_id,
            ):
                _mark_failed(call_id, refused, message_id=self.message_id, scope=self.journal_scope, user_id=self.user)
            yield {"type": "tool_call", "data": {**tool_call_data}}
            self.tool_calls.append(tool_call_data)
            return refused, call_id
        # Name the service a connection-backed tool used, so the chip can show
        # its logo ("Searched Notion"). Never the account behind it.
        resolved = self._resolve_connection(tool_data)
        if resolved is not None and resolved.connector_key:
            tool_call_data["connector_key"] = resolved.connector_key
            tool_call_data["connector_name"] = resolved.connector_name
        # Surface the device id on remote_device tool-call events so the
        # approval UI can wire up the sticky "don't ask again" button.
        if tool_data.get("name") == "remote_device":
            config = tool_data.get("config") or {}
            if config.get("device_id"):
                tool_call_data["device_id"] = config["device_id"]
        # Journal first so the reconciler sees malformed calls and any
        # subsequent ``_mark_failed`` actually updates a real row.
        proposed_ok = _record_proposed(
            call_id,
            tool_data["name"],
            action_name,
            call_args if isinstance(call_args, dict) else {},
            tool_id=tool_data.get("id"),
            message_id=self.message_id,
            scope=self.journal_scope,
            user_id=self.user,
            agent_id=self.agent_id,
        )
        # Defensive guard: a non-dict ``call_args`` (e.g. malformed
        # JSON on the resume path) would crash the param walk below
        # with AttributeError on ``.items()``. Surface a clean error
        # event and flip the journal row to ``failed`` instead of
        # killing the stream.
        if not isinstance(call_args, dict):
            error_message = f"Tool call arguments must be a JSON object, got {type(call_args).__name__}."
            tool_call_data["result"] = error_message
            tool_call_data["arguments"] = {}
            tool_call_data["status"] = "error"
            if proposed_ok:
                _mark_failed(
                    call_id, error_message, message_id=self.message_id, scope=self.journal_scope, user_id=self.user
                )
            yield {
                "type": "tool_call",
                "data": {**tool_call_data, "status": "error"},
            }
            self.tool_calls.append(tool_call_data)
            return error_message, call_id
        yield {"type": "tool_call", "data": {**tool_call_data, "status": "pending"}}
        if self.chat_resume:
            refusal = self.chat_resume.recheck(
                self, tools_dict, call, llm_class_name, tool_id, action_name, call_args,
            )
            if refusal:
                self.chat_resume.refused[call_id] = refusal
                tool_call_data.update(status="error", result=refusal, error=refusal, error_type="tool_not_allowed")
                if proposed_ok:
                    _mark_failed(
                        call_id, refusal, message_id=self.message_id, scope=self.journal_scope, user_id=self.user,
                    )
                self.tool_calls.append(tool_call_data)
                yield {"type": "tool_call", "data": dict(tool_call_data)}
                return refusal, call_id
            tool_data = tools_dict[tool_id]
        # ``background`` / ``watch`` steer a hand-off; the tool never sees them.
        from docsgpt.background import handoff

        background_eligible = handoff.eligible(self, tool_data)
        controls: Dict[str, Any] = {}
        tool_args = call_args
        if background_eligible:
            tool_args, controls = handoff.split_controls(call_args)
        action_data = (
            api_tool_action_with_secrets(tool_data, action_name, self.user)
            if tool_data["name"] == "api_tool"
            else next(action for action in tool_data["actions"] if action["name"] == action_name)
        )

        if "connector_key" in tool_call_data:
            from docsgpt.connectors.permissions import action_access

            tool_call_data["access"] = action_access(tool_data.get("name"), action_data)

        # Fixed values win over whatever the model sent for the same key.
        sections = resolve_arguments(action_data, tool_args, self._connection_parameters(tool_data))
        query_params, headers = sections["query_params"], sections["headers"]
        body, parameters = sections["body"], sections["parameters"]
        # The chat shows what was sent; ``arguments`` keeps what the model
        # asked for, which is what a later turn replays to it.
        sent = sent_arguments(action_data, tool_args, self._connection_parameters(tool_data))
        if sent != (tool_args if isinstance(tool_args, dict) else {}):
            tool_call_data["sent_arguments"] = sent

        # Load tool (with caching)
        from docsgpt.connectors.service import ConnectionUnavailable

        connection_error = None
        try:
            tool = self._get_or_load_tool(
                tool_data,
                tool_id,
                action_name,
                headers=headers,
                query_params=query_params,
            )
        except ConnectionUnavailable as exc:
            tool, connection_error = None, str(exc)

        hint = getattr(tool, "set_context_hint", None) if tool is not None else None
        if callable(hint):
            hint(room_tokens=self.context_room_tokens, epoch=self.context_epoch)

        if tool is None:
            error_message = connection_error and (
                f"{connection_error}. Ask the user to connect it in Settings > Connectors, then try again."
            ) or (
                f"Failed to load tool '{tool_data.get('name')}' (tool_id key={tool_id}): missing 'id' on tool row."
            )
            logger.error(
                "tool_load_failed",
                extra={
                    "tool_name": tool_data.get("name"),
                    "tool_id": tool_id,
                    "action_name": action_name,
                    "call_id": call_id,
                },
            )
            tool_call_data["result"] = error_message
            tool_call_data["status"] = "error"
            if proposed_ok:
                _mark_failed(
                    call_id, error_message, message_id=self.message_id, scope=self.journal_scope, user_id=self.user
                )
            yield {"type": "tool_call", "data": {**tool_call_data}}
            self.tool_calls.append(tool_call_data)
            return error_message, call_id

        resolved_arguments = (
            {"query_params": query_params, "headers": headers, "body": body}
            if tool_data["name"] == "api_tool"
            else parameters
        )
        if tool_data["name"] == "api_tool":
            logger.debug(
                "Executing api: %s with query_params: %s, headers: %s, body: %s",
                action_name,
                _redact_args_for_log(query_params),
                _redact_args_for_log(headers),
                _redact_args_for_log(body),
            )
            call_kwargs = body
        else:
            logger.debug(
                "Executing tool: %s with args: %s",
                action_name,
                _redact_args_for_log(call_args),
            )
            call_kwargs = parameters

        # Link secret references: filled into an approved call's arguments
        # here, after everything recorded above kept the reference; any echo
        # of a value in what the tool returns is put back to the reference.
        substitution = None
        refs = secret_refs.find_refs(tool_args)
        if refs:
            refused = None
            if tool_data["name"] == "api_tool" and set(refs) - set(secret_refs.find_refs(call_kwargs)):
                refused = (
                    "A link secret reference can only go into an API action's body, never its query string or "
                    "headers. Nothing ran."
                )
            else:
                try:
                    substitution = secret_refs.substitute(
                        self, tool_data, action_name, call_kwargs, call_id=call_id, refs=refs
                    )
                except secret_refs.SecretRefError as exc:
                    refused = str(exc)
            if refused is not None:
                tool_call_data["result"] = refused
                tool_call_data["status"] = "error"
                if proposed_ok:
                    _mark_failed(
                        call_id,
                        refused,
                        message_id=self.message_id,
                        scope=self.journal_scope,
                        user_id=self.user,
                    )
                yield {"type": "tool_call", "data": {**tool_call_data}}
                self.tool_calls.append(tool_call_data)
                return refused, call_id
            call_kwargs = substitution.kwargs
            self.secret_values.update(substitution.values)
        # A value filled in earlier in the turn stays out of every later result (a command that reads it back).
        known_secrets = dict(self.secret_values)

        def _invoke():
            with secret_refs.active(substitution):
                try:
                    value = tool.execute_action(action_name, **call_kwargs)
                except Exception as exc:
                    if is_budget_exhausted(exc):
                        raise
                    if not known_secrets:
                        raise
                    message = secret_refs.redact(str(exc) or type(exc).__name__, known_secrets)
                    raise RuntimeError(message) from None
            # A JSON text block may carry a secret escaped; parsing it later (a stored result) would undo that.
            return secret_refs.redact(value, with_json_escapes(known_secrets)) if known_secrets else value

        self.current_call_id = call_id

        outcome = None
        try:
            if background_eligible:
                explicit = handoff.wants_background(controls)
                worker_payload = None
                # A call holding a secret stays in this process: the worker would get the reference, not the value.
                # Approved calls keep the exact checked instance and inputs
                # in the local background pool. A queued worker would resolve
                # the account and tool a second time after approval.
                if explicit and substitution is None and not (self.chat_resume and call_id in self.approved_call_ids):
                    from docsgpt.background.celery_runner import worker_payload as build_worker_payload

                    worker_payload = build_worker_payload(self, tool_data, action_name, tool_args)
                outcome = handoff.run_call(
                    self.background,
                    handoff.CallSpec(
                        tool_name=tool_data["name"],
                        action_name=action_name,
                        journal_key=_journal_key(call_id, self.message_id, self.journal_scope),
                        arguments=tool_args,
                        parameters=parameters,
                        controls=controls,
                        worker_payload=worker_payload,
                    ),
                    tool,
                    _invoke,
                    explicit=explicit,
                    secrets=known_secrets,
                )
                result = None if outcome.handed_off else outcome.value
            else:
                result = _invoke()
        except Exception as exc:
            if proposed_ok:
                # A time limit too: the call may have had side effects, so it must not read as never run.
                _mark_failed(
                    call_id,
                    str(exc) or type(exc).__name__,
                    message_id=self.message_id,
                    scope=self.journal_scope,
                    user_id=self.user,
                )
            raise

        if outcome is not None and outcome.handed_off:
            return (
                yield from self._handed_off(tool_data, tool_id, call_id, tool_call_data, resolved_arguments, outcome)
            )

        def journal_executed(
            call_status: str, artifact_id: Optional[str] = None, stored: Optional[str] = None,
            app_result: Optional[Dict] = None,
        ) -> str:
            # The model may read a secret its owner chose to show it (monitor_list); stored copies get the reference.
            exposed = self.exposed_secrets()
            if stored is not None:
                result_full = stored
            else:
                result_full = bound_result_full(secret_refs.redact(str(result), exposed) if exposed else str(result))
            # Tool side effect has run; flip the journal row so the
            # message-finalize path can later confirm it. If the proposed
            # write failed (DB outage), upsert a fresh row in ``executed`` so
            # the reconciler still sees the side effect.
            _mark_executed(
                call_id,
                result_full,
                message_id=self.message_id,
                scope=self.journal_scope,
                artifact_id=artifact_id,
                proposed_ok=proposed_ok,
                tool_name=tool_data["name"],
                action_name=action_name,
                arguments=call_args,
                tool_id=tool_data.get("id"),
                user_id=self.user,
                agent_id=self.agent_id,
                app_result=app_result,
                result_error=call_status == "error",
            )
            return result_full

        def keep_interrupted(
            artifact_id: Optional[str] = None, stored: Optional[str] = None, call_status: Optional[str] = None
        ) -> None:
            """Journal a call a time limit cut after it ran as executed, and keep it in the turn's saved calls."""
            result_full = journal_executed(call_status or status, artifact_id, stored)
            tool_call_data["resolved_arguments"] = resolved_arguments
            tool_call_data["result_full"] = result_full
            tool_call_data["result"] = truncate_tool_result(result_full)
            tool_call_data["status"] = call_status or status
            self.tool_calls.append(tool_call_data)

        if tool_data["name"] != "api_tool":
            try:
                result = self._collect_native_parts(tool, result, tool_call_data)
            except Exception as exc:
                if is_budget_exhausted(exc):
                    # Not screened yet, so unscreened output is never stored.
                    keep_interrupted(stored=_RESULT_WITHHELD, call_status=result_status(result))
                elif proposed_ok:
                    _mark_failed(
                        call_id,
                        str(exc) or type(exc).__name__,
                        message_id=self.message_id,
                        scope=self.journal_scope,
                        user_id=self.user,
                    )
                raise

        # Single fan-out point: from here ``result`` reaches the LLM copy,
        # the conversation row, tool_call_attempts, and the stream event —
        # sanitize once so every lane gets clean text.
        result = sanitize_tool_result(result)
        # Read before the scan: a redacted dict comes back as text.
        status = result_status(result)
        unscreened = result
        try:
            result = self._guardrail_tool_result(result, tool_data.get("name", ""), action_name)
        except Exception as exc:
            if is_budget_exhausted(exc):
                # Unscreened output is never stored.
                keep_interrupted(stored=_RESULT_WITHHELD)
            raise

        get_artifact_id = getattr(tool, "get_artifact_id", None) if tool_data["name"] != "api_tool" else None

        artifact_id = None
        if callable(get_artifact_id):
            try:
                artifact_id = get_artifact_id(action_name, **parameters)
            except Exception as exc:
                if is_budget_exhausted(exc):
                    keep_interrupted()
                    raise
                logger.exception(
                    "Failed to extract artifact_id from tool %s for action %s",
                    tool_data["name"],
                    action_name,
                )

        artifact_id = str(artifact_id).strip() if artifact_id is not None else ""
        if artifact_id:
            tool_call_data["artifact_id"] = artifact_id

        # A single call can produce several files (``run_code`` writing more
        # than one). ``artifact_id`` names only the first, which left the rest
        # with no way into the UI, so report the full set with display names.
        get_artifacts = (
            getattr(tool, "get_artifacts", None)
            if tool_data["name"] != "api_tool"
            else None
        )
        if callable(get_artifacts):
            artifacts = []
            try:
                # Normalize inside the guard: a tool returning an unexpected
                # shape must not break the call it just completed.
                artifacts = [
                    {
                        "id": str(a["id"]).strip(),
                        "filename": a.get("filename"),
                        "ref": a.get("ref"),
                        # The version this call produced, so a later edit in the
                        # same turn cannot make this call's entry describe it.
                        **({"version": a["version"]} if isinstance(a.get("version"), int) else {}),
                        # The name the chat's artifact card shows; the filename stays the download name.
                        **({"title": a["title"]} if isinstance(a.get("title"), str) and a["title"].strip() else {}),
                    }
                    for a in (get_artifacts(action_name, **parameters) or [])
                    if isinstance(a, dict) and a.get("id")
                ]
            except Exception as exc:
                if is_budget_exhausted(exc):
                    keep_interrupted(artifact_id or None)
                    raise
                logger.exception(
                    "Failed to extract artifacts from tool %s for action %s",
                    tool_data["name"],
                    action_name,
                )
            if artifacts:
                tool_call_data["artifacts"] = artifacts
        app_result = None
        if tool_data["name"] != "api_tool":
            # A clean verdict hands the result back as it was; a masked or blocked
            # one never reaches the view, which would get the raw result.
            try:
                view = self._app_view(
                    tool, tool_data, action_data, known_secrets, withheld=result is not unscreened
                )
                self._keep_structured(
                    tool, tool_data, action_name, known_secrets, withheld=result is not unscreened, call_id=call_id
                )
            except Exception as exc:
                if is_budget_exhausted(exc):
                    keep_interrupted(artifact_id or None)
                raise
            if view:
                # The saved call keeps only where the view is; its result goes to the
                # live event and the journal, which ``/api/mcp_apps/result`` reads.
                app_result = view.pop("result", None)
                tool_call_data["ui"] = view
        if tool_data["name"] == "run_tool_script":
            script_actions, self.last_script_actions = getattr(self, "last_script_actions", None), None
            if script_actions:
                tool_call_data["script_actions"] = list(script_actions)
        if tool_data["name"] == "code_executor" and isinstance(result, dict):
            tool_call_data["run"] = secret_refs.redact(tool.run_summary(result), self.exposed_secrets())
        result_full = journal_executed(status, artifact_id or None, app_result=app_result)
        tool_call_data["resolved_arguments"] = resolved_arguments
        tool_call_data["result_full"] = result_full
        tool_call_data["result"] = truncate_tool_result(result_full)
        # A tool that ran but reported failure in-band persists as ``error``,
        # not ``completed`` -- the model saw an error and will likely retry.
        tool_call_data["status"] = status

        stream_tool_call_data = {
            key: value for key, value in tool_call_data.items() if key not in {"result_full", "resolved_arguments"}
        }
        if app_result is not None:
            stream_tool_call_data["ui"] = {**tool_call_data["ui"], "result": app_result}
        yield {"type": "tool_call", "data": {**stream_tool_call_data}}
        self.tool_calls.append(tool_call_data)

        return result, call_id

    def _handed_off(self, tool_data, tool_id, call_id, tool_call_data, resolved_arguments, outcome):
        """Report a call that became a background job: its entry shows it running.

        The journal row stays ``proposed`` until the job finishes and settles
        it. The tool instance is dropped from the cache, since the job's
        thread still uses it.

        Yields:
            The call's ``tool_call`` event.

        Returns:
            ``(running_payload, call_id)``.
        """
        self._loaded_tools.pop(f"{tool_data['name']}:{tool_id}:{self.user or ''}", None)
        payload = outcome.payload or {}
        text = json.dumps(payload)
        tool_call_data["job_id"] = str(outcome.job["id"]) if outcome.job else payload.get("job_id")
        tool_call_data["resolved_arguments"] = resolved_arguments
        tool_call_data["result_full"] = text
        tool_call_data["result"] = truncate_tool_result(text)
        tool_call_data["status"] = "pending"
        stream_tool_call_data = {
            key: value for key, value in tool_call_data.items() if key not in {"result_full", "resolved_arguments"}
        }
        yield {"type": "tool_call", "data": {**stream_tool_call_data}}
        self.tool_calls.append(tool_call_data)
        return payload, call_id

    def _get_or_load_tool(
        self,
        tool_data: Dict,
        tool_id: str,
        action_name: str,
        headers: Optional[Dict] = None,
        query_params: Optional[Dict] = None,
    ):
        """Load a tool, using cache when possible."""
        cache_key = f"{tool_data['name']}:{tool_id}:{self.user or ''}"
        if cache_key in self._loaded_tools:
            cached = self._loaded_tools[cache_key]
            # A tool cached on an earlier turn carries that turn's attachments;
            # refresh them so a chat attachment added this turn is bridgeable.
            cached_config = getattr(cached, "config", None)
            if isinstance(cached_config, dict) and self.conversation_id:
                # Refresh unconditionally so a turn with no attachments clears the
                # prior turn's list (no stale carryover within the session).
                cached_config["attachments"] = self.attachments or []
            if isinstance(cached_config, dict) and tool_data["name"] == "wiki":
                # A wiki write names the turn that made it (D30).
                cached_config["conversation_id"] = self.conversation_id
                cached_config["message_id"] = self.message_id
            if isinstance(cached_config, dict) and tool_data["name"] in CITING_TOOLS:
                cached_config["citation_registry"] = self.citation_registry
                cached_config["retrieval_screen"] = self.retrieval_screen
                cached_config["source_name_screen"] = self.source_name_screen
            return cached

        tm = ToolManager(config={})
        load_user = self.user

        if tool_data["name"] == "api_tool":
            action_config = tool_data["config"]["actions"][action_name]
            tool_config = {
                "url": action_config["url"],
                "method": action_config["method"],
                "headers": headers or {},
                "query_params": query_params or {},
            }
            if "body_content_type" in action_config:
                tool_config["body_content_type"] = action_config.get("body_content_type", "application/json")
                tool_config["body_encoding_rules"] = action_config.get("body_encoding_rules", {})
        else:
            tool_config = tool_data["config"].copy() if tool_data["config"] else {}
            # Whose MCP tokens a tool uses is decided by resolving its
            # connection below, never by a value stored in its config.
            tool_config.pop("connection_id", None)
            # Credentials are PBKDF2-bound to the tool OWNER's sub, not the
            # invoker's. Decrypt with the tool row's user_id so a team member
            # running an owner's shared tool authenticates with the owner's
            # credentials (deliberate delegation — see teams-spec OQ2), and so
            # the long-standing agent-key path (tools resolved by owner) stops
            # silently decrypt-failing. Falls back to self.user for the
            # agentless path where the tool row carries no user_id.
            tool_owner = tool_data.get("user_id") or self.user
            resolved = self._resolve_connection(tool_data)
            member = tool_data.get("credential_mode") == "member"
            if resolved is None and member:
                # A tool on each caller's own account whose account could not
                # be looked up never falls back to its owner's (a team's).
                from docsgpt.connectors.service import ConnectionUnavailable

                raise ConnectionUnavailable(f"{tool_data.get('name') or 'This service'} needs to be connected")
            if tool_data["name"] == "mcp_tool":
                # MCP OAuth tokens are read as the account the call runs on:
                # the resolved connection's owner (a member's own in member
                # mode, else nobody: never the tool owner), else the tool
                # owner, so a shared server without a connection runs on the
                # owner's sign-in like every other credential.
                from docsgpt.connectors.resolve import MODE_MEMBER

                if resolved is not None and resolved.mode == MODE_MEMBER:
                    load_user = (resolved.row or {}).get("user_id") or self.user
                else:
                    load_user = ((resolved.row or {}).get("user_id") if resolved else None) or tool_owner
            if resolved is not None:
                self._apply_connection(tool_data, tool_id, tool_config, resolved)
            elif tool_config.get("encrypted_credentials") and tool_owner:
                if tool_owner != self.user:
                    # Credential delegation: the invoker is running a shared
                    # tool with the owner's secrets. Audit it (the agent-run
                    # authorization upstream is the access boundary).
                    logger.info(
                        "tool_credential_delegation",
                        extra={
                            "invoker": self.user,
                            "tool_owner": tool_owner,
                            "tool_id": str(tool_data.get("id") or tool_id),
                            "tool_name": tool_data.get("name"),
                            "agent_id": self.agent_id,
                        },
                    )
                decrypted = decrypt_tool_credentials(tool_config["encrypted_credentials"], tool_owner)
                tool_config.update(decrypted)
                tool_config["auth_credentials"] = decrypted
                tool_config.pop("encrypted_credentials", None)
            row_id = tool_data.get("id")
            if not row_id:
                logger.error(
                    "tool_missing_row_id",
                    extra={
                        "tool_name": tool_data.get("name"),
                        "tool_id": tool_id,
                        "action_name": action_name,
                    },
                )
                return None
            tool_config["tool_id"] = str(row_id)
            if self.conversation_id:
                tool_config["conversation_id"] = self.conversation_id
                if self.message_id:
                    tool_config["message_id"] = self.message_id
                # Carry the request's own attachments so sandbox tools can
                # lazily bridge a referenced chat attachment (conversation
                # scope only; workflow nodes bridge attachments up front).
                if self.attachments:
                    tool_config["attachments"] = self.attachments
            elif tool_data["name"] == "wiki":
                # A workflow step has no conversation; its wiki writes still name the turn.
                tool_config["message_id"] = self.message_id
            # Workflow agent nodes run-scope their artifact tools so a short
            # ref (A1) and edit_artifact resolve against the workflow run.
            if self.workflow_run_id:
                tool_config["workflow_run_id"] = self.workflow_run_id
            elif self.run_scope_id and not self.conversation_id:
                tool_config["run_scope_id"] = self.run_scope_id
            if tool_data["name"] in CITING_TOOLS:
                tool_config["citation_registry"] = self.citation_registry
                tool_config["retrieval_screen"] = self.retrieval_screen
                tool_config["source_name_screen"] = self.source_name_screen
            if tool_data["name"] == "wiki":
                # Each wiki write names the agent whose run made it (D30).
                tool_config["agent_id"] = str(self.agent_id) if self.agent_id else None
            if tool_data["name"] == "scheduler":
                # Agent-bound: stamp schedules.agent_id. Agentless: the tool
                # falls back to ``origin_conversation_id`` as the schedule's
                # conversation home.
                tool_config["agent_id"] = str(self.agent_id) if self.agent_id else None
                tool_config["model_id"] = self.model_id
                # The chat's team: an agentless team chat makes no schedules.
                tool_config["team_id"] = self.workspace_team_id
                if self.external_caller:
                    # Its runs act as the owner for an API-key caller.
                    tool_config["created_via"] = "api"
            if tool_data["name"] in ("monitor", "query_tool_result", "search_tools", "run_tool_script", "check_job"):
                # The monitor tool resolves its source among this caller's
                # tools and checks the approval of the call creating it; the
                # query tool reads results stored for this caller's scope;
                # the search tool ranks and adds this turn's actions; a
                # script calls this turn's actions through this executor;
                # check_job shows a stored result by ref only if it can be queried.
                tool_config["executor"] = self
            if tool_data["name"] == "mcp_tool":
                tool_config["query_mode"] = True
                # Use the approved account even if a different account
                # becomes the server's most recent one before OAuth runs.
                if self.chat_resume and str(row_id) in self.chat_resume.implicit_mcp:
                    tool_config["connection_id"] = self.chat_resume.implicit_mcp[str(row_id)]
                # The stored schemas carry the server's ``x-mcp-header``
                # annotations, which say which arguments each call also
                # sends as ``Mcp-Param-*`` headers.
                tool_config["action_schemas"] = {
                    action["name"]: action.get("parameters") or {}
                    for action in tool_data.get("actions") or []
                    if isinstance(action, dict) and action.get("name")
                }

        tool = tm.load_tool(
            tool_data["name"],
            tool_config=tool_config,
            user_id=load_user,
        )

        # Don't cache api_tool since config varies by action
        if tool_data["name"] != "api_tool":
            self._loaded_tools[cache_key] = tool

        return tool

    def _apply_connection(self, tool_data: Dict, tool_id: str, tool_config: Dict, resolved) -> None:
        """Merge a connection's credentials into ``tool_config``.

        A connection only serves the tools its connector provides (a Telegram
        bot token never reaches an ntfy tool), and an MCP connection's secret
        only goes to the server it was stored for.

        Args:
            tool_data: The ``user_tools`` row being run.
            tool_id: The tool's key in this run.
            tool_config: The config the tool is loaded with, updated in place.
            resolved: The connection :func:`resolve_connection` picked.

        Raises:
            ConnectionUnavailable: The connection needs signing in again, or
                does not belong to this tool's connector or server.
        """
        from docsgpt.connectors import catalog, service
        from docsgpt.connectors.resolve import audit_delegation

        unavailable = service.ConnectionUnavailable(
            f"{resolved.connector_name or 'This service'} needs to be connected",
            connection_id=resolved.connection_id,
        )
        denial = self._team_connection_denial(resolved)
        if denial is not None:
            logger.warning(
                "team connection refused for tool %s: %s", tool_data.get("id") or tool_id, denial[0],
            )
            raise service.ConnectionUnavailable(
                denial[1], connection_id=resolved.connection_id,
                status=service.STATUS_PAUSED if denial[0] == CONNECTION_PAUSED else service.STATUS_RECONNECT,
                paused_for=resolved.paused_for if denial[0] == CONNECTION_PAUSED else None,
            )
        if not resolved.available or resolved.row is None:
            raise unavailable
        tool_name = tool_data.get("name")
        definition = catalog.get_definition(resolved.connector_key)
        if definition is None or tool_name not in definition.tool_templates:
            logger.warning(
                "tool %s (%s) points at a %s connection", tool_data.get("id") or tool_id, tool_name,
                resolved.connector_key,
            )
            raise unavailable
        if tool_name == "mcp_tool":
            # A connection's secret only goes to the server it was stored for:
            # a custom server's own URL (legacy rows name it in ``provider``),
            # or a preset's or built-in connector's MCP server (GitHub's token
            # only ever goes to GitHub's). No server known, nothing is sent.
            stored_for = catalog.base_url(resolved.row.get("server_url"))
            provider = str(resolved.row.get("provider") or "")
            if not stored_for and provider.startswith("mcp:"):
                stored_for = catalog.base_url(provider[len("mcp:"):])
            if not stored_for:
                stored_for = definition.mcp_base_url or ""
            if not stored_for or stored_for != catalog.base_url(tool_config.get("server_url")):
                raise unavailable
            if service.builtin_mcp_config(definition) is not None:
                # Only the connector's own endpoints: GitHub's write one while
                # the tool opted in and an admin allows it, else read-only.
                tool_config["server_url"] = service.builtin_mcp_url(
                    definition, tool_config.get("server_url"), resolved.writes_allowed,
                )
        audit_delegation(
            resolved,
            invoker=self.user,
            resource_type="tool",
            resource_id=str(tool_data.get("id") or tool_id),
            agent_id=self.agent_id,
        )
        tool_config.pop("encrypted_credentials", None)
        if (resolved.row.get("auth_kind") or "") in ("api_key", "none", "oauth"):
            # Pasted keys, or the current access token of a built-in OAuth
            # sign-in (GitHub's App), refreshed first when it has expired.
            credentials = service.access_credentials(resolved.row)
            tool_config.update(credentials)
            tool_config["auth_credentials"] = credentials
        if tool_data.get("name") == "mcp_tool":
            # MCP OAuth tokens are read by connection id inside the tool.
            tool_config["connection_id"] = resolved.connection_id

    # Keys the client needs that are not part of the fixed shape below. They are
    # small and optional, and are copied only when present so an ordinary tool
    # call does not grow null columns in every persisted row.
    # ``error`` / ``error_type``: a refused call's reason, which the chat shows
    # after a reload as it did live.
    _PRESERVED_TOOL_CALL_KEYS = (
        "artifacts", "device_id", "connector_key", "connector_name", "access", "sent_arguments", "images",
        "job_id", "error", "error_type", "result_ref", "script_actions", "visual", "run",
    )

    @staticmethod
    def _app_only(tool_data: Dict, action_name: Optional[str]) -> bool:
        """Whether ``action_name`` is an MCP App's app-only tool, which the model may not call."""
        if not mcp_apps.enabled():
            return False
        return any(
            isinstance(action, dict) and action.get("name") == action_name and not mcp_apps.visible_to_model(action)
            for action in tool_data.get("actions") or []
        )

    def _app_view(
        self, tool: Any, tool_data: Dict, action: Dict, secrets: Dict[str, str], withheld: bool = False
    ) -> Optional[Dict]:
        """The MCP App view a call renders in the chat: its ``ui://`` resource, its tool row and full result.

        The chat reads the view's HTML from ``/api/mcp_apps/resource`` by
        ``tool_id``, and hands it ``result`` as ``ui/notifications/tool-result``.
        Only the live call event carries ``result``; the saved call keeps
        ``resource_uri`` and ``tool_id``, and a reopened chat reads the result
        back from the journal through ``/api/mcp_apps/result``.

        The result is the full ``CallToolResult``, ``structuredContent``
        included, which the model's copy drops when there is content. So it
        gets the journal's treatment of its own: exposed secrets put back to
        their references, and the tool-result guardrail on the structured
        part (the content was screened as the model's copy); a verdict that
        would change it withholds the view.

        Args:
            tool: The tool that ran; its ``take_app_result`` is drained either way.
            tool_data: Its row.
            action: The action that ran.
            secrets: ``{secret: reference}`` filled into this turn's calls, kept out of the result.
            withheld: The tool-result guardrail masked or blocked the model's copy; no view then.

        Returns:
            ``{"resource_uri", "tool_id", "result"}``, or None when the action has no view.

        Raises:
            Whatever the guardrail raises when the turn's budget runs out.
        """
        take = getattr(tool, "take_app_result", None)
        result = take() if callable(take) else None
        uri = mcp_apps.resource_uri(action or {})
        if withheld or not uri or not tool_data.get("id") or not mcp_apps.enabled():
            return None
        view: Dict[str, Any] = {"resource_uri": uri, "tool_id": str(tool_data["id"])}
        if isinstance(result, dict):
            result = self.redact_app_result(result, secrets)
            # The content is the model's copy, screened already; only the structured part is the view's alone.
            structured = result.get("structuredContent")
            if structured is not None:
                extra = {"structuredContent": structured}
                screened = self._guardrail_tool_result(extra, tool_data.get("name", ""), str(action.get("name") or ""))
                if screened is not extra:
                    return None
            view["result"] = result
        return view

    def _keep_structured(
        self,
        tool: Any,
        tool_data: Dict,
        action_name: str,
        secrets: Optional[Dict[str, str]],
        *,
        withheld: bool,
        call_id: Optional[str] = None,
    ) -> None:
        """Drain the call's structured content; keep it screened when asked to, else hold it for this call."""
        take = getattr(tool, "take_structured_result", None)
        kept = take() if callable(take) else None
        self._held_structured = None
        if not isinstance(kept, dict) or "value" not in kept or withheld:
            return
        if not getattr(self, "keep_structured_results", False):
            # Screened only if the result is stored whole (``screened_structured``), not on every call.
            self._held_structured = {
                "call_id": call_id,
                "value": kept["value"],
                "secrets": dict(secrets or {}),
                "tool_name": tool_data.get("name", ""),
                "action_name": action_name,
            }
            return
        self.structured_result = self._screen_structured(kept["value"], secrets, tool_data.get("name", ""), action_name)

    def _screen_structured(
        self, value: Any, secrets: Optional[Dict[str, str]], tool_name: str, action_name: str
    ) -> Optional[Dict[str, Any]]:
        """``{"value": ...}`` sanitized and redacted, or None when the tool-result guardrail would change it."""
        value = sanitize_tool_result(value)
        secrets = {**(secrets or {}), **self.exposed_secrets()}
        if secrets:
            value = secret_refs.redact(value, secrets)
        screened = self._guardrail_tool_result(value, tool_name, action_name)
        return {"value": value} if screened is value else None

    def screened_structured(self, call_id: Optional[str]) -> Optional[Dict[str, Any]]:
        """The structured content of the last call, if it is ``call_id``, screened like its result; taken once."""
        held, self._held_structured = getattr(self, "_held_structured", None), None
        if not isinstance(held, dict) or not call_id or held.get("call_id") != call_id:
            return None
        return self._screen_structured(held["value"], held["secrets"], held["tool_name"], held["action_name"])

    def redact_app_result(self, result: Dict, secrets: Optional[Dict[str, str]] = None) -> Dict:
        """A ``CallToolResult`` as it may leave the server for an MCP App view.

        Control characters are stripped, as from any tool result, and raw
        secrets are put back to their references: the ones filled into this
        turn's calls (``secrets``) and the ones the user exposed to the model,
        which the journal does too. Shared with ``/api/mcp_apps/call``, whose
        results go to the view alone.

        Args:
            result: The result, ``structuredContent`` included.
            secrets: ``{secret: reference}`` filled into this turn's calls, if any.

        Returns:
            A clean copy, or ``result`` itself when nothing had to change.
        """
        result = sanitize_tool_result(result)
        secrets = {**(secrets or {}), **self.exposed_secrets()}
        return secret_refs.redact(result, secrets) if secrets else result

    def _collect_native_parts(self, tool: Any, result: Any, tool_call_data: Dict) -> Any:
        """Take the images a tool queued for the model, up to the turn's limit.

        Args:
            tool: The tool that just ran.
            result: Its result.
            tool_call_data: The call's record; the shown images' labels go in
                ``images``.

        Returns:
            The result, with a note when images were over the limit.
        """
        drain = getattr(tool, "drain_native_parts", None)
        if not callable(drain):
            return result
        try:
            parts = [p for p in drain() or [] if isinstance(p, dict)]
        except Exception as exc:
            if is_budget_exhausted(exc):
                raise
            logger.exception("Failed to collect images from tool %s", type(tool).__name__)
            return result
        from docsgpt.core.settings import settings

        room = max(int(settings.ATTACHMENT_MAX_NATIVE_PARTS) - self.images_shown, 0)
        shown, dropped = parts[:room], parts[room:]
        self.images_shown += len(shown)
        self.pending_native_parts.extend(shown)
        if shown:
            tool_call_data["images"] = [str(p.get("label") or "image") for p in shown]
        if not dropped:
            return result
        note = f"{len(dropped)} image(s) not shown: the limit of images for this turn is reached."
        if isinstance(result, dict):
            return {**result, "images_not_shown": note}
        return f"{result}\n\n[{note}]"

    def get_truncated_tool_calls(self) -> List[Dict]:
        """Project tool calls into the shape that is streamed and persisted.

        This is what the client reloads, so anything dropped here is live-only
        and vanishes when the conversation is reopened. ``result_full`` and
        ``resolved_arguments`` are shed deliberately — they are the untruncated
        copies this projection exists to remove — but ``artifacts`` and
        ``device_id`` were omitted by oversight, which cost a multi-file
        ``run_code`` all but its first download chip on reload and left the
        remote-device approval UI without the id it keys its sticky action on.
        """
        projected = []
        for tool_call in self.tool_calls:
            entry = {
                "tool_name": tool_call.get("tool_name"),
                "call_id": tool_call.get("call_id"),
                "action_name": tool_call.get("action_name"),
                "arguments": tool_call.get("arguments"),
                "artifact_id": tool_call.get("artifact_id"),
                "result": truncate_tool_result(tool_call.get("result")),
                "status": tool_call.get("status", "completed"),
            }
            for key in self._PRESERVED_TOOL_CALL_KEYS:
                value = tool_call.get(key)
                if value:
                    entry[key] = value
            ui = tool_call.get("ui")
            if isinstance(ui, dict) and ui.get("resource_uri") and ui.get("tool_id"):
                # Where the view is, never its result: that stays in the journal.
                entry["ui"] = {"resource_uri": ui["resource_uri"], "tool_id": ui["tool_id"]}
            projected.append(entry)
        return projected

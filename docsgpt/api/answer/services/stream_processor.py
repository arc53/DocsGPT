import datetime
import functools
import hmac
import json
import logging
import uuid
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Set, Tuple, TypeVar

from flask import after_this_request, has_request_context, request

from docsgpt import tracing
from docsgpt.agents.agent_creator import AgentCreator
from docsgpt.api.answer.services.compression import CompressionOrchestrator
from docsgpt.api.answer.services.compression.threshold_checker import uses_responses_api
from docsgpt.api.answer.services.compression.token_counter import TokenCounter
from docsgpt.api.answer.services.compression.types import (
    NO_SNAPSHOT,
    failed_turn_ids,
    has_unrecorded_summary,
    history_start,
    is_compression_summary_row,
    latest_usable_compression_point,
    snapshot_id,
    without_failed_turns,
    without_other_snapshots,
    without_partial_summaries,
    without_response_id,
    without_unlike_start,
)
from docsgpt.api.answer.services.conversation_service import ConversationService
from docsgpt.api.answer.services.passthrough import stored_passthrough
from docsgpt.decisions.record import DecisionRecord, activate as activate_decision_record
from docsgpt.error import bounded_error_text
from docsgpt.prompts.composer import compose_preset, is_composed_preset
from docsgpt.templates.namespaces import local_zone_name
from docsgpt.api.answer.services.prompt_renderer import (
    PromptRenderer,
    format_docs_for_prompt,
    prompt_embeds_documents,
    prompt_requests_citations,
    resolve_prompt_skeleton,
)
from docsgpt.agents.attachment_budget import (
    _attachment_id,
    compute_attachment_budget,
    manifest_estimate,
    plan_attachments,
)
from docsgpt.agents.context_overflow import ContextOverflowError, turn_message_budget
from docsgpt.agents.turn_capabilities import build_turn_capabilities
from docsgpt.core.model_utils import (
    cap_context_window,
    get_api_key_for_provider,
    get_default_model_id,
    get_model_capabilities,
    get_provider_from_model_id,
    get_token_limit,
    model_is_usable,
    resolve_dispatch_provider,
)
from docsgpt.agents.client_capabilities import FORMS, parse_capabilities
from docsgpt.agents.tools.ask_user import is_awaiting_answer, offered_questions
from docsgpt.agents.tools.wiki import apply_resume_caller_rules, outside_edits_allowed
from docsgpt.core.settings import settings
from docsgpt.guardrails.config import AgentConfig, context_window_limit_of, history_token_limit_of
from sqlalchemy import text as sql_text

from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.agents import AgentsRepository, agent_row_to_dict
from docsgpt.storage.db.repositories.attachments import AttachmentsRepository
from docsgpt.storage.db.repositories.prompts import PromptsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.api.user.resource_access import resolve, resource_owner, team_item_reach
from docsgpt.api.user.team_sharing import can_access
from docsgpt.api.owner_pause import AgentPausedError, refuse_if_owner_deactivated
from docsgpt.storage.db.repositories.users import UsersRepository
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.storage.db.source_config import SourceConfig
from docsgpt.storage.db.source_record import configured_retriever
from docsgpt.retriever.base import SearchOutcome, search_outcome_of
from docsgpt.retriever.dispatcher import build_dispatcher
from docsgpt.retriever.retriever_creator import RetrieverCreator
from docsgpt.utils import (
    calculate_doc_token_budget,
    limit_chat_history,
)
from docsgpt.workspaces.context import WORKSPACE_HEADER, WORKSPACE_PARAM, parse_workspace_ref
from docsgpt.workspaces.principal import canonical_team_id, is_principal_id, principal_id, team_of_principal
from docsgpt.workspaces.roles import team_role_for

logger = logging.getLogger(__name__)


class ChatWorkspaceError(Exception):
    """A chat refused for its workspace: an HTTP status, a stable code and a message.

    ``workspace_not_found`` (404): the request names a team the caller is not in.
    ``workspace_mismatch`` (409): the agent lives in another workspace than the chat.
    ``conversation_not_found`` (404): the chat it continues is one the caller
    can't read (a team chat they left with the team, or none at all), or one
    the request's API key may not carry on.
    ``share_link_not_found`` (404): the share link it names is gone, paused,
    read-only or another key's.
    ``custom_model_personal_only`` (400): a team chat asked for the caller's
    own custom model, which runs only in Personal.
    """

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


# The code and message of a chat refused its agent (see ``AgentUnavailableError``).
AGENT_UNAVAILABLE_CODE = "agent_unavailable"
AGENT_UNAVAILABLE_MESSAGE = (
    "This agent isn't available to you. Its link may have been turned off or replaced: "
    "ask its owner for the current link."
)


class AgentUnavailableError(Exception):
    """A chat refused its agent: the agent is gone, or the caller has no way in.

    The caller may have reached it through a link that has since been turned
    off or replaced. A missing agent and one the caller may not use answer
    alike, so the refusal doesn't tell anyone whether an agent id exists.
    """

    code = AGENT_UNAVAILABLE_CODE
    message = AGENT_UNAVAILABLE_MESSAGE

    def __init__(self) -> None:
        super().__init__(self.message)


def item_in_chat_workspace(
    owner: Optional[str],
    team_id: Optional[str],
    *,
    conn: Any = None,
    resource_type: Optional[str] = None,
    resource_id: Optional[str] = None,
) -> bool:
    """Whether an item owned by ``owner`` belongs to a chat in workspace ``team_id``.

    A team chat takes that team's items (owned by its principal) and, given
    the item's kind and id, another team's item shared with it while the
    share is live (not revoked, its team not locked). A Personal chat takes
    no team's items.

    Args:
        owner: The item's ``user_id``.
        team_id: The chat's team, or None for Personal.
        conn: Open connection, to read shares with the chat's team.
        resource_type: ``source``, ``tool`` or ``prompt``.
        resource_id: The item's id.

    Returns:
        bool: True when the item may be used in the chat.
    """
    if not team_id:
        return not is_principal_id(owner)
    if bool(owner) and owner == principal_id(team_id):
        return True
    if conn is None or not resource_type or not resource_id or not is_principal_id(owner):
        return False
    # The chat's team reaches it as its principal does: only through a share with that team.
    return team_item_reach(conn, principal_id(team_id), resource_type, str(resource_id)) is not None


def is_external_api_caller(data: Dict[str, Any], decoded_token: Optional[Dict], owner: Optional[str]) -> bool:
    """Whether a request calls an agent with its API key on someone else's behalf.

    Widget and API requests carry the agent's key and run as its owner. The
    owner previewing their own agent in the app sends the key too, but is
    signed in as that owner. In local mode without auth everyone is the same
    user, so there is no one else to tell apart.

    Args:
        data: The request body.
        decoded_token: The caller's token before the key's owner replaces it.
        owner: The agent owner's user id.
    """
    if not data.get("api_key"):
        return False
    caller = (decoded_token or {}).get("sub")
    return not caller or caller != owner


def multimodal_reaches_model(model_id: Optional[str], user_id: Optional[str]) -> bool:
    """Whether a request's multimodal content array is sent to the model as is.

    ``create_agent`` forwards it only to OpenAI-family providers; others get
    the text question, which message building can shorten.

    Args:
        model_id: The turn's model.
        user_id: The BYOM resolution scope.

    Returns:
        True when the array reaches the provider unshortened.
    """
    try:
        from docsgpt.llm.openai import OpenAILLM
        from docsgpt.llm.providers import PROVIDERS_BY_NAME

        provider = (
            get_provider_from_model_id(model_id, user_id=user_id) if model_id else None
        ) or settings.LLM_PROVIDER
        plugin = PROVIDERS_BY_NAME.get(str(provider).lower())
        llm_class = getattr(plugin, "llm_class", None)
        return isinstance(llm_class, type) and issubclass(llm_class, OpenAILLM)
    except Exception:
        return False


def _position(query: Dict[str, Any], fallback: int) -> int:
    """A conversation message's position, else its index in the loaded list."""
    position = query.get("position")
    return position if isinstance(position, int) and not isinstance(position, bool) else fallback


def _clamp_chunks(value: int, *, cap: int = 500) -> int:
    """Bound top-k to ``0..cap``, by default the range ``RetrievalConfig`` enforces.

    Both the request body and agent config took ``chunks`` unbounded, so a
    caller could ask for an arbitrary number of chunks. ``0`` is preserved
    because callers use it to suppress retrieval entirely
    (``classic_rag.py`` treats 0 as "skip"); negatives collapse to it.
    The search service passes its own, smaller ``cap``.

    Args:
        value: The requested top-k; anything ``int()`` reads.
        cap: The largest top-k allowed.

    Returns:
        int: ``value`` as an int, clamped to ``0..cap``.

    Raises:
        ValueError: ``value`` is not a number.
        TypeError: ``value`` is of a type ``int()`` refuses.
        OverflowError: ``value`` is an infinite float.
    """
    return max(0, min(int(value), cap))


def get_prompt(prompt_id: str, prompts_collection=None) -> str:
    """Get a prompt by preset name or Postgres ID (UUID or legacy ObjectId).

    The ``prompts_collection`` parameter is retained for backwards
    compatibility with call sites that still pass it positionally; it is
    ignored post-cutover.
    """
    del prompts_collection  # unused — retained for call-site compatibility
    # Callers may pass a ``uuid.UUID`` (from a PG ``prompt_id`` column) or a
    # plain string ("default"/"creative"/legacy ObjectId). Normalise to str
    # so both the preset lookup and the UUID-vs-legacy branching work.
    # ``None`` / empty means "use the default prompt" — agents that never
    # set a custom prompt land here (PG ``agents.prompt_id`` is NULL).
    if prompt_id is None or prompt_id == "":
        prompt_id = "default"
    elif not isinstance(prompt_id, str):
        prompt_id = str(prompt_id)
    # The chat presets are assembled from shared fragments (see
    # ``docsgpt/prompts/composer.py``); only ``reduce`` is still a
    # standalone file.
    if is_composed_preset(prompt_id):
        return compose_preset(prompt_id)

    if prompt_id == "reduce":
        file_path = Path(__file__).resolve().parents[3] / "prompts" / "chat_reduce_prompt.txt"
        try:
            return file_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise FileNotFoundError(f"Prompt file not found: {file_path}")
    try:
        with db_readonly() as conn:
            repo = PromptsRepository(conn)
            prompt_doc = None
            if looks_like_uuid(prompt_id):
                prompt_doc = repo.get_for_rendering(prompt_id)
            if prompt_doc is None:
                prompt_doc = repo.get_by_legacy_id(prompt_id)
        if not prompt_doc:
            raise ValueError(f"Prompt with ID {prompt_id} not found")
        return prompt_doc["content"]
    except ValueError:
        raise
    except Exception as e:
        raise ValueError(f"Invalid prompt ID: {prompt_id}") from e


_PROMPT_PRESETS_WITHOUT_ROW = ("reduce",)


def is_preset_prompt_id(prompt_id: Any) -> bool:
    """Whether ``prompt_id`` names a built-in prompt (a composed chat preset or ``reduce``), not a saved one.

    Args:
        prompt_id: A prompt id or preset name.

    Returns:
        True for a preset, whose text is the same for everyone.
    """
    pid = str(prompt_id)
    return is_composed_preset(pid) or pid in _PROMPT_PRESETS_WITHOUT_ROW

# Tools whose approval is decided per call from live state, not the stored
# ``require_approval`` flags (see ``ToolExecutor.check_pause``).
_LIVE_APPROVAL_TOOLS = frozenset({"remote_device", "code_executor"})


def authorized_prompt_id(
    prompt_id: Any, principal: Optional[str], agent: Optional[dict] = None, *, holder_type: str = "agent"
) -> Any:
    """``prompt_id`` if ``principal`` (or the holder's sponsor) may use it, else ``"default"``.

    Presets pass through. A custom prompt must be owned by ``principal`` or
    reach them through a team grant with ``use`` (checked live). On an agent
    run, a prompt the owner can't use still renders while the editor who
    attached it (its sponsor) qualifies; a workflow step's prompt is checked
    the same way against the workflow row. A revoked, deleted or foreign
    prompt falls back to the default prompt.

    Args:
        prompt_id: The configured prompt (preset name, UUID or legacy id).
        principal: The holder's owner for an agent or workflow run, else the caller.
        agent: The holder row (an agent, or a workflow for a step), for its ``resource_sponsors``.
        holder_type: ``agent`` or ``workflow``: what ``agent`` is.

    Returns:
        The prompt id to render.
    """
    if prompt_id is None or prompt_id == "":
        return prompt_id
    pid = str(prompt_id)
    if is_preset_prompt_id(pid):
        return prompt_id
    from docsgpt.api.user.resource_access import (
        REASON_OWNER_LOST_ACCESS,
        log_stopped,
        ref_access,
    )

    # The same check the agent page's run state uses: the principal, else a
    # live sponsor on the agent.
    holder = {**agent, "user_id": principal} if agent and agent.get("id") else {"user_id": principal}
    try:
        with db_readonly() as conn:
            access = ref_access(conn, holder_type, holder, "prompt", pid) if principal else None
    except Exception:
        logger.exception("Prompt access check failed for %s", pid)
        access = None
    if access is not None and access.principal:
        return prompt_id
    log_stopped(
        holder_type if agent else "chat", holder, "prompt", pid,
        access.reason if access is not None else REASON_OWNER_LOST_ACCESS,
    )
    return "default"


def authorized_agent_sources(conn: Any, agent: dict) -> Tuple[Optional[dict], List[dict]]:
    """The source rows an agent run retrieves from: primary first, then extras, then its folders'.

    Each is authorized by ``resource_access.authorized_holder_sources`` (the
    owner, else the editor who attached it while they still qualify), the
    check workflow nodes use too, and a source listed twice appears once.
    The agent's knowledge folders (``knowledge_folder_ids``) add the sources
    their owner filed in them and may use (``folder_knowledge``). Rows are
    read unscoped once authorized: an owner-scoped read misses a team-shared
    source.

    Args:
        conn: An open database connection.
        agent: The ``agents`` row.

    Returns:
        The primary source row (None when unset or not usable) and every
        usable row in run order.
    """
    from docsgpt.api.user.folder_knowledge import folder_source_ids
    from docsgpt.api.user.resource_access import authorized_holder_sources, reader_sources

    primary_id = agent.get("source_id")
    refs = [primary_id, *(agent.get("extra_source_ids") or [])]
    sources_repo = SourcesRepository(conn)
    primary: Optional[dict] = None
    rows: List[dict] = []
    seen: set = set()
    authorized = authorized_holder_sources(conn, "agent", agent, refs)
    # A folder's team sources reach a run's reader only as a direct ref would.
    authorized += reader_sources(
        conn, "agent", agent, folder_source_ids(conn, agent.get("knowledge_folder_ids"), "agent", agent)
    )
    for sid in authorized:
        source_doc = sources_repo.get_by_id(str(sid))
        if not source_doc or str(source_doc["id"]) in seen:
            continue
        if primary_id and primary is None and str(sid).lower() == str(primary_id).lower():
            primary = source_doc
        seen.add(str(source_doc["id"]))
        rows.append(source_doc)
    return primary, rows


#: Agent types whose model searches sources on demand instead of reading a
#: pre-fetched document block.
SEARCHING_AGENT_TYPES = ("agentic", "research")
#: Agent types that take a ``retriever_config`` and so can carry the ``internal_search`` tool
#: (``react`` runs as a classic agent).
SEARCH_TOOL_AGENT_TYPES = ("classic", "react") + SEARCHING_AGENT_TYPES


def agent_prompt_id(prompt_id: Any, agent_type: Optional[str]) -> Any:
    """The prompt a run of ``agent_type`` renders for ``prompt_id``.

    Agentic and research agents get the agentic variant of a preset (search
    tool guidance instead of a pre-fetched document block); custom prompt
    ids pass through. A missing id is the default preset.
    """
    prompt_id = prompt_id or "default"
    if agent_type in SEARCHING_AGENT_TYPES and prompt_id in ("default", "creative", "strict"):
        return f"agentic_{prompt_id}"
    return prompt_id


#: A source's exposure values (D11): pre-fetched into the prompt, searched
#: through the ``internal_search`` tool, or both.
PREFETCH = "prefetch"
AGENTIC_TOOL = "agentic_tool"
PREFETCH_AND_TOOL = "prefetch_and_tool"


def source_exposure(retrieval: Any) -> str:
    """A source's exposure, defaulting to ``prefetch`` (D11)."""
    value = getattr(retrieval, "exposure", None)
    if value is None and isinstance(retrieval, dict):
        value = retrieval.get("exposure")
    return value or PREFETCH


def exposure_includes(exposure: str, wanted: str) -> bool:
    """Whether a source at ``exposure`` belongs to the ``wanted`` subset.

    A ``prefetch_and_tool`` source is in both the ``prefetch`` and the
    ``agentic_tool`` subset: its top chunks are pre-fetched and the search
    tool covers it too.

    Args:
        exposure: The source's exposure (``source_exposure``).
        wanted: The subset asked for.

    Returns:
        True when the source belongs to the subset.
    """
    if exposure == wanted:
        return True
    return exposure == PREFETCH_AND_TOOL and wanted in (PREFETCH, AGENTIC_TOOL)


def per_source_list(all_sources: Optional[List[Dict[str, Any]]], exposure: Optional[str] = None) -> list:
    """Each usable source as ``{"id", "retrieval"}``, optionally one exposure only.

    Args:
        all_sources: Source entries carrying ``id`` and ``retrieval``.
        exposure: ``prefetch`` or ``agentic_tool`` to keep only the sources in
            that subset (``prefetch_and_tool`` ones are in both, see
            ``exposure_includes``); None keeps them all.
    """
    entries = []
    for entry in all_sources or []:
        sid = entry.get("id")
        if not sid or sid == "default":
            continue
        retrieval = entry.get("retrieval")
        if exposure is not None and not exposure_includes(source_exposure(retrieval), exposure):
            continue
        entries.append({"id": str(sid), "retrieval": retrieval})
    return entries


def source_for_docs(doc_ids: list) -> Dict[str, Any]:
    """A retriever ``source`` dict scoped to ``doc_ids``."""
    return {"active_docs": doc_ids} if doc_ids else {}


class SourceUse(NamedTuple):
    """How one run uses its agent's sources.

    Attributes:
        prefetch: Whether documents are pre-fetched into the prompt.
        exposure: The exposure pre-fetch is scoped to; None means every source.
        agentic_sources: The sources the ``internal_search`` tool is scoped
            to; None gives an agentic or research agent every source and a
            classic agent no search tool.
    """

    prefetch: bool
    exposure: Optional[str]
    agentic_sources: Optional[list]


def plan_source_use(agent_type: Optional[str], agentic_sources: list) -> SourceUse:
    """Decide pre-fetch and the search tool's scope from the tool-exposed sources (D11).

    With no source opted into the search tool (``agentic_tool`` or
    ``prefetch_and_tool``), agentic and research agents pre-fetch nothing and
    search every source on demand, while classic agents pre-fetch every
    source and get no search tool. Otherwise both pre-fetch the ``prefetch``
    subset and search the ``agentic_tool`` subset; a ``prefetch_and_tool``
    source is in both.

    Args:
        agent_type: The agent's type.
        agentic_sources: ``per_source_list(..., "agentic_tool")``.

    Returns:
        The run's ``SourceUse``.
    """
    if agentic_sources:
        return SourceUse(True, PREFETCH, agentic_sources)
    if agent_type in SEARCHING_AGENT_TYPES:
        return SourceUse(False, None, None)
    return SourceUse(True, None, None)


def internal_search_config(
    agent_type: Optional[str],
    agentic_sources: Optional[list],
    all_sources: Optional[List[Dict[str, Any]]],
    source: Dict[str, Any],
    **settings_: Any,
) -> Optional[Dict[str, Any]]:
    """The ``retriever_config`` that gives a run its ``internal_search`` tool, or None.

    Args:
        agent_type: The agent's type.
        agentic_sources: ``SourceUse.agentic_sources``.
        all_sources: Every source entry of the run.
        source: The run's retriever ``source`` dict, used when the tool
            covers every source.
        **settings_: Retriever, model and identity fields passed through to
            the tool (``retriever_name``, ``chunks``, ``agent_id``, ...).

    Returns:
        The config, or None for an agent type that takes no search tool (a
        workflow agent, whatever its sources' exposure) or a classic agent
        with no source exposed to the tool.
    """
    # Agent types are matched as ``AgentCreator`` matches them: trimmed and lowercased.
    agent_type = agent_type.strip().lower() if isinstance(agent_type, str) else agent_type
    if agent_type not in SEARCH_TOOL_AGENT_TYPES:
        return None
    if agent_type not in SEARCHING_AGENT_TYPES and not agentic_sources:
        return None
    if agentic_sources is not None:
        tool_sources = agentic_sources
        tool_source = source_for_docs([entry["id"] for entry in tool_sources])
    else:
        tool_sources = per_source_list(all_sources)
        tool_source = source
    return {"source": tool_source, "sources": tool_sources, **settings_}


def _wiki_write_owner(conn: Any, source_id: str, caller: str) -> Optional[str]:
    """The owner id to write a wiki source as, when ``caller`` may edit it."""
    from docsgpt.api.user.resource_access import resolve

    ra = resolve(conn, "source", source_id, caller)
    return ra.owner_id if ra is not None and ra.can("edit") else None


#: Agent types that build a tools_dict and so can carry the Wiki tool.
WIKI_AGENT_TYPES = ("classic", "agentic", "research")

#: Agent types whose chat turn can ask the user clarifying questions (``ask_user``).
#: A research agent's steps and a workflow's nodes can't stop for an answer.
QUESTION_AGENT_TYPES = ("classic", "react", "agentic")


def wiki_tool_config(
    conn: Any,
    source_ids: List[Any],
    decoded_token: Optional[Dict[str, Any]],
    *,
    outside_caller: bool = False,
    approval_required: bool = False,
    channel: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """The WikiTool config for the first wiki source the caller may edit, or None.

    A source qualifies when its ``kind`` is ``wiki`` and the token's user may
    ``edit`` it (owner or team editor; viewers get no tool), resolved live
    through ``resource_access``. One writable wiki per run: the scan stops at
    the first match.

    Args:
        conn: An open database connection.
        source_ids: The run's source ids, in run order.
        decoded_token: The principal the run acts as.
        outside_caller: The run is for someone other than that principal
            (API key, widget, webhook); it edits only when the wiki's owner
            allows outside edits, otherwise it gets only ``wiki_view``.
        approval_required: Every write waits for the caller's approval.
        channel: What the run's writes are labelled as (D30): ``widget`` or
            ``api_key`` for an outside caller, ``agent`` otherwise; ``None``
            picks ``api_key`` for an outside caller and ``agent`` for the rest.
    """
    caller = (decoded_token or {}).get("sub")
    if not caller:
        return None
    repo = SourcesRepository(conn)
    for sid in source_ids:
        if not sid or sid == "default":
            continue
        sid = str(sid)
        owner = _wiki_write_owner(conn, sid, caller)
        if not owner:
            continue
        source_doc = repo.get_any(sid, owner)
        if not source_doc or SourceConfig.parse(source_doc.get("config")).kind != "wiki":
            continue
        return {
            "source_id": str(source_doc["id"]),
            "source_owner_id": owner,
            "decoded_token": decoded_token,
            "user": caller,
            "outside_caller": outside_caller,
            "writes_allowed": not outside_caller or outside_edits_allowed(source_doc),
            "approval_required": approval_required,
            "channel": channel or ("api_key" if outside_caller else "agent"),
        }
    return None


T = TypeVar("T")


def _traced_setup(method: Callable[..., T]) -> Callable[..., T]:
    """Run a request-setup method inside the request's execution trace and decision record.

    Agent setup does real work worth seeing in the trace -- pre-fetch
    retrieval, history compression -- before ``complete_stream`` runs, so
    the trace is started here, in the request thread, and handed on. The
    decision record goes to the stream on the agent (``decision_record``).
    """

    @functools.wraps(method)
    def wrapper(self: "StreamProcessor", *args: Any, **kwargs: Any) -> T:
        trace = getattr(self, "trace", None)
        if trace is None:
            trace = tracing.start_trace(source=getattr(self, "trace_source", "stream"))
            self.trace = trace
        with tracing.activate(trace), activate_decision_record(self.decision_record):
            try:
                return method(self, *args, **kwargs)
            finally:
                if trace is not None:
                    decoded = getattr(self, "decoded_token", None)
                    trace.bind(
                        request_id=getattr(self, "request_id", None),
                        user_id=decoded.get("sub") if isinstance(decoded, dict) else None,
                        agent_id=getattr(self, "agent_id", None),
                    )

    return wrapper


def flush_trace_after_request(processor: "StreamProcessor") -> None:
    """Write ``processor``'s setup trace when the request ends, unless it was claimed.

    Registered on the current request with ``after_this_request``; the hook
    always hands the response back unchanged and never raises.

    Args:
        processor: The request's processor.
    """

    @after_this_request
    def _flush(response: Any) -> Any:
        try:
            processor.flush_unclaimed_trace()
        except Exception:
            logger.warning("Could not write an unclaimed request trace", exc_info=True)
        return response


class UnfinishedWorkflowError(Exception):
    """A chat named a draft workflow agent whose stored graph isn't finished.

    A draft's graph saves with its shape checked only, so the stored graph may
    lack a start or end node or break another graph rule. Its builder's
    Preview runs the graph it sends and stops on those rules; a chat with the
    draft runs the stored one, so it stops here instead.
    """

    code = "workflow_unfinished"
    message = "This workflow isn't finished yet, so it can't run. Finish it in the workflow builder first."

    def __init__(self) -> None:
        super().__init__(self.message)



def asks_team_for_approval(
    user: Optional[str],
    agent_type: Any,
    config: Any,
    *,
    client_tools: Any,
    offers_questions: bool,
) -> bool:
    """Whether a turn's gated calls ask the team in Activity instead of being refused.

    Only a team agent's key (the turn runs as the team's principal, whom
    nobody can answer for in the chat) of an agent whose
    ``unattended_approvals`` asks, and only a turn that can pause on nothing
    else: no client tools and no clarifying questions, which the caller
    itself answers in a chat pause.

    Args:
        user: Who the turn runs as.
        agent_type: The agent's type.
        config: The agent's ``config``.
        client_tools: The request's client tools.
        offers_questions: The turn may ask the caller clarifying questions.

    Returns:
        bool: True when the turn asks.
    """
    from docsgpt.agents.unattended_approvals import asking_setting

    if not is_principal_id(user) or client_tools or offers_questions:
        return False
    return asking_setting({"agent_type": agent_type, "config": config}) is not None

class StreamProcessor:
    #: The promptable share link a question came through, when it names one.
    share_link_id: Optional[str] = None
    #: That link's snapshot, read once the link is checked; it opens the turn's history.
    _link_snapshot: Optional[List[Dict[str, Any]]] = None
    # Whether saved summaries that don't say which snapshot they hold may be used
    # (``_uses_unrecorded_summaries``, asked once per turn).
    _unrecorded_summaries: bool = True
    #: The agent of the request's API key, set where the key's chat is checked.
    _key_agent_id: Optional[str] = None

    def __init__(
        self,
        request_data: Dict[str, Any],
        decoded_token: Optional[Dict[str, Any]],
        trace_source: str = "stream",
        *,
        external_caller: bool = False,
    ):
        """Bind a request to its processor.

        Args:
            request_data: The request body.
            decoded_token: The caller's token; ``/v1`` passes the agent owner's.
            trace_source: The entry point the trace is stored under.
            external_caller: Set by the server for requests authenticated by
                an agent's API key whose token is the owner's (``/v1``), so
                the run keeps the key holder's write limits. Never read from
                the request body.
        """
        # Legacy attribute retained as None for any external callers that
        # introspect the processor; all DB access uses per-op connections.
        self.prompts_collection = None
        self.data = request_data
        self.decoded_token = decoded_token
        self.external_caller = bool(external_caller)
        self.initial_user_id = (
            self.decoded_token.get("sub") if self.decoded_token is not None else None
        )
        self.conversation_id = self.data.get("conversation_id")
        self.share_link_id = self.data.get("share_link_id") or None
        # Kept on the conversation and the turn's Logs row; prompt rendering
        # reads the raw request field.
        self.passthrough = stored_passthrough(self.data.get("passthrough"))
        self.source = {}
        self.all_sources = []
        self.attachments = []
        # Rows of files attached on earlier turns (no text), in upload order.
        self.earlier_attachments: List[Dict[str, Any]] = []
        self.history = []
        # The last saved row this turn's history holds whole (a summary, or
        # replayed with its answer); a compression during the turn covers no
        # row past it. None when the history did not come from the database.
        self.history_bound: Optional[int] = None
        # Row ids of the failed turns this turn's history leaves out (a visit
        # to a share link); a compression during the turn records them.
        self.excluded_failed: List[str] = []
        # What the history starts with when that isn't the conversation's own
        # first turn (a share link's snapshot, or a later turn after a trim).
        self.history_start: Optional[str] = None
        # The share link's snapshot in this turn's history or summary; a
        # compression during the turn records it.
        self.history_snapshot: Optional[str] = NO_SNAPSHOT
        self.history_covered_index = -1
        self.retrieved_docs = []
        # Which sources the pre-fetch searched and which failed to (see
        # ``pre_fetch_docs``); None when no pre-fetch ran.
        self.search_outcome: Optional[SearchOutcome] = None
        self.agent_config = {}
        # The workflow builder's Preview of its canvas graph, decided once by
        # ``_is_builder_preview`` while the agent is configured.
        self.builder_preview = False
        self.retriever_config = {}
        self.is_shared_usage = False
        # Set by _get_agent_key: the caller reaches the agent only through its
        # public link (not its owner, no team grant).
        self.public_link_usage = False
        self.agent_id = self.data.get("agent_id")
        # Set by _get_agent_key once access checks pass; read for keyless runs.
        self._authorized_agent_row: Optional[Dict[str, Any]] = None
        # The team workspace the chat lives in (``conversations.team_id``),
        # None for Personal; set by _configure_agent.
        self.workspace_team_id: Optional[str] = None
        # Set by _get_agent_key: the team whose agent this is, when the caller
        # reaches it as a member or as the team's own principal.
        self._agent_team_id: Optional[str] = None
        self.agent_key = None
        self.model_id: Optional[str] = None
        # BYOM-resolution scope, set by _validate_and_set_model.
        self.model_user_id: Optional[str] = None
        # WAL placeholder id pulled from continuation state on resume.
        self.reserved_message_id: Optional[str] = None
        self.resume_claim: tuple[str, str] | None = None
        self.prior_tool_calls: List[Dict[str, Any]] = []
        # The paused turn's text, reasoning and their order, finalized ahead of the resumed answer.
        self.prior_turn: Dict[str, Any] = {}
        # Carried through resumes so multi-pause runs keep one request_id.
        self.request_id: Optional[str] = None
        # The request's execution trace, started by the first traced setup
        # step and handed to ``complete_stream``; ``trace_source`` names the
        # entry point it is stored under.
        self.trace: Optional[tracing.Trace] = None
        self.trace_source = trace_source
        self.conversation_service = ConversationService()
        self.compression_orchestrator = CompressionOrchestrator(
            self.conversation_service
        )
        self.prompt_renderer = PromptRenderer()
        self._prompt_content: Optional[str] = None
        self._persona: Optional[str] = None
        self._required_tool_actions: Optional[Dict[str, Set[Optional[str]]]] = None
        self.compressed_summary: Optional[str] = None
        self.compressed_summary_tokens: int = 0
        # When the conversation's history was last compressed (DB point or
        # one made this turn); the agent stamps it on the turn's metadata.
        self.last_compression_at: Optional[Any] = None
        self._agent_data: Optional[Dict[str, Any]] = None
        # Set by the route: checks the turn's limits once its caller and agent
        # are known and returns the billing the rest of the setup runs in.
        self.setup_gate: Optional[Callable[["StreamProcessor"], Any]] = None
        # True once that check passed, so the route doesn't repeat it.
        self.setup_gate_passed = False
        # The billing that check resolved; the agent carries it to its stream.
        self.run_admission: Any = None

    @functools.cached_property
    def decision_record(self) -> DecisionRecord:
        """The turn's decision record.

        Setup records into it, the agent carries it to ``complete_stream``
        (``agent.decision_record``), and a resume continues the paused turn's.
        """
        return DecisionRecord()

    @property
    def client_capabilities(self) -> frozenset:
        """What the requesting client says it can render (its ``capabilities``).

        Not enforced: a client that sends none (API agents, the widget, bots)
        gets the turn as before any capability existed. ``/v1`` maps none.
        """
        return parse_capabilities(self.data.get("capabilities"))

    def _client_draws_forms(self) -> bool:
        """Whether the client draws question forms; without them a turn has no ``ask_user``."""
        return FORMS in self.client_capabilities

    def initialize(self):
        """Initialize all required components for processing.

        The setup gate runs once the caller and agent are known, before
        anything that can call a model (history compression among them).
        """
        self._configure_agent()
        self._pass_setup_gate()
        self._validate_and_set_model()
        self._configure_source()
        self._configure_retriever()
        # Attachments first: the history load sizes the turn (fit check,
        # compression threshold) with them.
        self._process_attachments()
        self._load_conversation_history()

    def handoff_trace(self) -> Optional[tracing.Trace]:
        """Hand the setup trace to a streaming ``complete_stream``.

        The stream writes the trace when it ends, after the view has
        returned; marking the hand-off stops :meth:`flush_unclaimed_trace`
        from writing it first.

        Returns:
            The trace to pass as ``complete_stream(trace=...)``.
        """
        self._trace_handed_off = True
        return getattr(self, "trace", None)

    def flush_unclaimed_trace(self) -> None:
        """Write the setup trace of a request that ended before streaming.

        A request refused after setup started (unauthorized, over its usage
        limit, a resume conflict, a setup error) still records what ran,
        marked ``error``. A trace the request already wrote, or handed to a
        stream, is left alone. Routes arrange this with
        :func:`flush_trace_after_request`.
        """
        if not getattr(self, "_trace_handed_off", False):
            tracing.flush(getattr(self, "trace", None), tracing.STATUS_ERROR)

    @_traced_setup
    def build_agent(self, question: str):
        """One call to go from request data to a ready-to-run agent.

        Combines initialize(), pre_fetch_docs(), pre_fetch_tools(), and
        create_agent() into a single convenience method. The request id is
        minted first so pre-fetch retrieval and its side-channel LLM calls
        share it with the rest of the turn. It is always generated here, never
        taken from the request body: request quotas count distinct request
        ids, so a client-chosen id would let every call count as one.

        A request with neither a token nor an agent API key has nobody to run
        for: nothing is set up (no pre-fetch runs the agent's tools), None is
        returned and the route answers 401.

        Once the caller and agent are known, the route's ``setup_gate`` checks
        the turn's limits, before setup reaches any model (history
        compression, the query rephrase, the source prescreen), and the rest
        of the setup runs in the billing it returns, as the stream does.
        """
        if not self.decoded_token and not self.data.get("api_key"):
            return None
        if not getattr(self, "request_id", None):
            self.request_id = str(uuid.uuid4())
        from docsgpt.api.user.resource_access import run_reader

        # Who asked reads the answers: a team's item they can't use is left
        # out of the run. A run its agent's key authenticates reads as an
        # outside caller nobody signed in as (""), even when the token handed
        # in is the key owner's (``/v1``): anyone may hold the key.
        self._run_reader = "" if self.data.get("api_key") else (getattr(self, "initial_user_id", None) or "")
        with ExitStack() as scope:
            scope.enter_context(run_reader(self._run_reader))
            # The setup gate's billing is entered here, so it covers the rest of the build.
            self._setup_scope = scope
            try:
                self.initialize()
            finally:
                self._setup_scope = None

            agent_type = self.agent_config.get("agent_type", "classic")

            # Sources by exposure (D11), decided the same way for a headless run:
            # see ``plan_source_use``.
            _, agentic_sources = self._exposure_partition()
            use = plan_source_use(agent_type, agentic_sources)
            docs_together, docs_list = None, None
            if use.prefetch:
                docs_together, docs_list = self.pre_fetch_docs(question, exposure=use.exposure)
            tools_data = self.pre_fetch_tools()
            return self.create_agent(
                docs_together=docs_together,
                docs=docs_list,
                tools_data=tools_data,
                agentic_sources=use.agentic_sources,
            )

    def _pass_setup_gate(self) -> None:
        """Run the route's ``setup_gate`` and bill the rest of the build as it says.

        The billing is entered on the build's scope (:meth:`build_agent`), so
        it lasts until the agent is built. Nothing happens without a gate.

        Raises:
            Exception: Whatever the gate refuses the turn with.
        """
        if self.setup_gate is None:
            return
        billing = self.setup_gate(self)
        self.setup_gate_passed = True
        scope = getattr(self, "_setup_scope", None)
        if scope is not None and billing is not None:
            scope.enter_context(billing)

    @_traced_setup
    def build_continuation_from_messages(self, messages, tool_actions):
        """Rebuild a tool continuation from the request messages (STATELESS).

        OpenAI-compatible clients (opencode, etc.) resend the full conversation
        -- system, user, assistant(tool_calls), tool(results) -- but carry no
        conversation_id, so there is no server-side ``pending_tool_state`` to
        load. Reconstruct the agent + continuation context directly from the
        resent messages and return the same tuple as ``resume_from_tool_actions``:
        (agent, messages, tools_dict, pending_tool_calls, tool_actions,
        reasoning_content).
        """
        # Locate the last assistant message that issued tool calls.
        pending_idx = None
        for i in range(len(messages) - 1, -1, -1):
            m = messages[i]
            if m.get("role") == "assistant" and m.get("tool_calls"):
                pending_idx = i
                break
        if pending_idx is None:
            raise ValueError(
                "No assistant message with tool_calls found for continuation"
            )

        pending_tool_calls = []
        for tc in messages[pending_idx].get("tool_calls") or []:
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments")
            try:
                args = (
                    json.loads(raw_args)
                    if isinstance(raw_args, str)
                    else (raw_args or {})
                )
            except (json.JSONDecodeError, TypeError):
                args = {}
            name = fn.get("name", "")
            pending_tool_calls.append(
                {
                    "call_id": tc.get("id", ""),
                    "name": name,
                    "tool_name": name,
                    "action_name": name,
                    "llm_name": name,
                    "arguments": args,
                }
            )

        # The conversation up to (but not including) the assistant tool_calls;
        # gen_continuation re-appends the assistant message + tool results.
        prior_messages = [dict(m) for m in messages[:pending_idx]]

        # Build a normal agent (config / LLM / client tools), no new question.
        # This round answers a pause; it is not a new turn moving past one.
        self._answering_resent_round = True
        agent = self.build_agent("")
        tools_dict = agent.tool_executor.get_tools()
        # The resent files arrive as attachment rows (the route converted the
        # parts): plan them against the resent messages, with the attachments
        # tool in the round, instead of replaying them raw.
        prepare_resent = getattr(agent, "prepare_resent_attachments", None)
        if callable(prepare_resent):
            prepare_resent(tools_dict, prior_messages)
        self._mark_resent_gated_calls(agent, tools_dict, pending_tool_calls)

        return agent, prior_messages, tools_dict, pending_tool_calls, tool_actions, ""

    def _mark_resent_gated_calls(self, agent, tools_dict: Dict, pending_tool_calls: List[Dict]) -> None:
        """Mark the resent calls the server would not have left to the client as awaiting approval.

        With no saved pause, a client's tool message is taken as a call's
        result. For a call whose tool or action needs approval (or that the
        server refuses outright) it is not one: marked ``awaiting_approval``,
        the resumed turn denies it with the ``/v1`` message
        (``APPROVAL_NOT_GIVEN_ON_V1``) and records the denial as the key's, as
        the saved-pause path does. Only a client-side tool's call keeps the
        client's result. A check that fails marks the call too.

        Args:
            agent: The rebuilt agent.
            tools_dict: Its tools.
            pending_tool_calls: The calls rebuilt from the transcript; changed in place.
        """
        from types import SimpleNamespace

        from docsgpt.agents.tool_decisions import ToolDecider

        executor = getattr(agent, "tool_executor", None)
        if executor is None or not pending_tool_calls:
            return
        llm_class = getattr(getattr(agent, "llm", None), "__class__", type(None)).__name__
        try:
            executor.prepare_tools_for_llm(tools_dict)
        except Exception:
            logger.exception("mapping the resent calls to their tools failed; every call is held for approval")
        marked = False
        for call in pending_tool_calls:
            try:
                pause = executor.check_pause(
                    tools_dict,
                    SimpleNamespace(
                        id=call["call_id"], name=call["name"], arguments=json.dumps(call.get("arguments") or {}),
                        thought_signature=None,
                    ),
                    llm_class,
                )
            except Exception:
                logger.exception("checking resent call %s failed; it is held for approval", call.get("call_id"))
                pause = {"pause_type": "awaiting_approval"}
            if not isinstance(pause, dict) or pause.get("pause_type") == "requires_client_execution":
                continue
            call["pause_type"] = "awaiting_approval"
            for key in ("tool_id", "tool_name", "action_name"):
                if pause.get(key):
                    call[key] = pause[key]
            marked = True
        if marked and self._is_v1_request():
            executor.tool_decider = ToolDecider.for_resume(by_api_key=True, user_id=None)

    def _retire_unanswered_pause(self) -> None:
        """Finalize the turn the user left waiting on an approval, before this turn reads the history.

        The user started a new turn instead of answering it: its message gets
        what it did, with the calls it waited on as never run, so the model
        reads them as not run rather than missing. A ``/v1`` round rebuilt from
        the transcript is answering a pause, not moving past one, so it skips
        this. A confirmed skip must retire the displayed round before the
        send or edit can proceed. Unconditional sends remain best-effort.
        """
        if getattr(self, "_answering_resent_round", False):
            return
        if "skip_pause_expires_at" in self.data:
            from docsgpt.api.answer.services.continuation_service import (
                NOT_PENDING_MESSAGE,
                ContinuationNotPendingError,
                parse_pause_deadline,
            )

            retired = self.conversation_service.abandon_pending_approval(
                str(self.conversation_id), self.initial_user_id,
                expires_at=parse_pause_deadline(self.data["skip_pause_expires_at"]),
            )
            if retired is None:
                raise ContinuationNotPendingError(NOT_PENDING_MESSAGE)
            return
        try:
            self.conversation_service.abandon_pending_approval(
                str(self.conversation_id), self.initial_user_id
            )
        except Exception:
            logger.exception(
                "retiring the unanswered pause failed for conversation %s",
                self.conversation_id,
            )

    def _load_conversation_history(self):
        """Load conversation history either from DB or request"""
        if self.conversation_id and self.initial_user_id:
            self._retire_unanswered_pause()
            conversation = self.conversation_service.get_conversation(
                self.conversation_id, self.initial_user_id
            )
            if not conversation:
                raise ValueError("Conversation not found or unauthorized")
            self._unrecorded_summaries = self._uses_unrecorded_summaries(conversation)
            conversation = without_other_snapshots(
                conversation, snapshot_id(self.share_link_id, self._link_snapshot),
                unrecorded=self._unrecorded_summaries,
            )
            if self.share_link_id:
                self.excluded_failed = failed_turn_ids(conversation)
                conversation = without_failed_turns(conversation)
            else:
                conversation = without_partial_summaries(conversation)

            self.earlier_attachments = self._with_request_earlier_attachments(
                self._load_earlier_attachments(conversation)
            )
            # Decide fit before compressing: a turn that cannot fit even with
            # no history fails here, without a compression call.
            self._ensure_turn_fits()

            # Check if compression is enabled and needed
            if settings.ENABLE_CONVERSATION_COMPRESSION:
                self._handle_compression(conversation)
            else:
                # Original behavior - load all history (include metadata if present)
                self.history = [
                    {
                        "prompt": query["prompt"],
                        "response": query["response"],
                        # Carry the persisted thought so _build_messages
                        # re-attaches it as reasoning_content on replay —
                        # DeepSeek thinking mode rejects follow-up turns
                        # whose prior assistant message dropped it.
                        **(
                            {"thought": query["thought"]}
                            if query.get("thought")
                            else {}
                        ),
                        **(
                            {"metadata": query["metadata"]}
                            if "metadata" in query
                            else {}
                        ),
                        **(
                            {"tool_calls": query["tool_calls"]}
                            if query.get("tool_calls")
                            else {}
                        ),
                    }
                    for query in conversation.get("queries", [])
                    if not is_compression_summary_row(query)
                ]
            self.history_bound = self._history_bound(conversation)
            self._open_with_link_snapshot()
        elif self.share_link_id:
            # A visit's first question: the snapshot is all there is, whatever
            # history the request sends.
            self.history_bound = -1
            self.earlier_attachments = []
            self._ensure_turn_fits()
            self._open_with_link_snapshot()
        else:
            # A new conversation: no saved row is in this turn's history.
            self.history_bound = -1
            self.earlier_attachments = self._with_request_earlier_attachments([])
            self._ensure_turn_fits()
            sent = json.loads(self.data.get("history", "[]"))
            self.history = self._trimmed_history(sent)

    def _uses_unrecorded_summaries(self, conversation: Dict[str, Any]) -> bool:
        """Whether this turn may use saved summaries that don't say which share link's snapshot they hold.

        Not in a visit to a share link, where one may hold a snapshot that has
        changed since; anywhere else none can.
        """
        if self.share_link_id:
            return False
        if not has_unrecorded_summary(conversation):
            return True
        from docsgpt.api.user.sharing.snapshot import may_be_link_visit

        try:
            with db_readonly() as conn:
                return not may_be_link_visit(conn, conversation)
        except Exception:
            logger.exception("Could not tell whether conversation %s is a visit to a link", self.conversation_id)
            return False

    def _trimmed_history(self, turns: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """The newest of ``turns`` that fit the model's window and the agent's limits.

        Args:
            turns: History entries, oldest first.

        Returns:
            The kept turns, oldest first.
        """
        # model_user_id keeps history trim aligned with the BYOM's
        # actual context window instead of the default 128k.
        history = limit_chat_history(
            turns,
            max_token_limit=self._context_window_limit(),
            model_id=self.model_id,
            user_id=self.model_user_id,
        )
        # These turns have no summary to fold older ones into, so the
        # history limit drops them.
        history = self._within_history_limit(history)
        if history and len(history) < len(turns):
            # The provider's transcript behind the last response id still
            # holds the dropped turns: chaining onto it would undo the trim.
            history[-1] = without_response_id(history[-1])
        return history

    def _open_with_link_snapshot(self) -> None:
        """Put the share link's snapshot, if any, in front of the visit's stored turns, within the history limits.

        The stored turns are compressed on their own first; the oldest turns,
        the snapshot's, go first when both don't fit. The last answer's stored
        response is chained onto only when its history started the same way:
        the visit may have been continued without the link, or with another.
        """
        snapshot = self._link_snapshot
        if snapshot is not None:
            stored = len(self.history)
            self.history = self._trimmed_history([*snapshot, *self.history])
            kept = max(len(self.history) - stored, 0)
            dropped = max(stored - len(self.history), 0)
            if kept:
                self.history_snapshot = snapshot_id(self.share_link_id, snapshot)
            self.history_start = history_start(
                self.share_link_id, self.history[:kept], dropped, summarized=self.history_snapshot
            )
            if dropped:
                # A saved turn is missing too, so a summary made during this turn
                # doesn't cover it and must not be stored as if it did.
                self.history_bound = None
        self.history = without_unlike_start(self.history, self.history_start)

    def _history_bound(self, conversation: Dict[str, Any]) -> int:
        """The last saved row this turn's history holds whole: the summary's, or any settled one after it.

        A row still being answered is replayed without its answer, so the
        history stops before the first such row past the summary.
        """
        queries = conversation.get("queries") or []
        covered = getattr(self, "history_covered_index", -1)
        if not isinstance(covered, int) or isinstance(covered, bool):
            covered = -1
        for index in range(max(covered + 1, 0), len(queries)):
            query = queries[index]
            if isinstance(query, dict) and query.get("status") in ("pending", "streaming"):
                return index - 1
        return len(queries) - 1

    def _handle_compression(self, conversation: Dict[str, Any]):
        """Handle conversation compression logic using orchestrator."""
        try:
            # initial_user_id for conversation access; model_user_id
            # for BYOM context-window / provider lookups.
            result = self.compression_orchestrator.compress_if_needed(
                conversation_id=self.conversation_id,
                user_id=self.initial_user_id,
                model_user_id=self.model_user_id,
                model_id=self.model_id,
                decoded_token=self.decoded_token,
                # The turn's own size, its planned attachments included, so
                # an attach-heavy turn compresses the history rather than
                # overflowing next to it.
                current_query_tokens=self._turn_token_estimate(),
                context_window_limit=self._context_window_limit(),
                history_token_limit=self._history_token_limit(),
                skip_failed_turns=bool(self.share_link_id),
                snapshot=snapshot_id(self.share_link_id, self._link_snapshot),
                unrecorded_summaries=self._unrecorded_summaries,
            )

            if not result.success:
                logger.error(f"Compression failed: {result.error}, using full history")
                self.history = [
                    {
                        "prompt": query["prompt"],
                        "response": query["response"],
                        **(
                            {"thought": query["thought"]}
                            if query.get("thought")
                            else {}
                        ),
                        **({"metadata": query["metadata"]} if "metadata" in query else {}),
                        **(
                            {"tool_calls": query["tool_calls"]}
                            if query.get("tool_calls")
                            else {}
                        ),
                    }
                    for query in conversation.get("queries", [])
                    if not is_compression_summary_row(query)
                ]
                return

            if result.compressed_summary:
                self.compressed_summary = result.compressed_summary
                self.history_snapshot = result.history_snapshot
                self.compressed_summary_tokens = TokenCounter.count_message_tokens(
                    [{"content": result.compressed_summary}]
                )
                logger.info(
                    f"Using compressed summary ({self.compressed_summary_tokens} tokens) "
                    f"+ {len(result.recent_queries)} recent messages"
                    + ("" if result.compression_performed else " (saved compression point)")
                )
            self.last_compression_at = result.last_compression_at
            made = getattr(result.metadata, "query_index", None) if result.compression_performed else None
            if isinstance(made, int) and not isinstance(made, bool):
                self.history_covered_index = made
            elif result.compressed_summary:
                point = latest_usable_compression_point(
                    (conversation.get("compression_metadata") or {}).get("compression_points")
                )
                try:
                    self.history_covered_index = int(point.get("query_index")) if point else -1
                except (TypeError, ValueError):
                    self.history_covered_index = -1

            self.history = result.as_history()
            # Preserve metadata from recent queries (as_history only has prompt/response)
            recent = [
                q
                for q in (result.recent_queries or conversation.get("queries", []))
                if not is_compression_summary_row(q)
            ]
            for i, entry in enumerate(self.history):
                # Match by index from the end of recent queries
                offset = len(recent) - len(self.history)
                qi = offset + i
                if 0 <= qi < len(recent) and "metadata" in recent[qi]:
                    entry["metadata"] = recent[qi]["metadata"]
            # The history is the one the compression check read, just after
            # this turn's own read: a turn can fail between the two.
            self.excluded_failed = result.excluded_failed

        except Exception as e:
            logger.error(
                f"Error handling compression, falling back to standard history: {str(e)}",
                exc_info=True,
            )
            self.history = [
                {
                    "prompt": query["prompt"],
                    "response": query["response"],
                    **(
                        {"thought": query["thought"]}
                        if query.get("thought")
                        else {}
                    ),
                    **({"metadata": query["metadata"]} if "metadata" in query else {}),
                    **(
                        {"tool_calls": query["tool_calls"]}
                        if query.get("tool_calls")
                        else {}
                    ),
                }
                for query in conversation.get("queries", [])
                if not is_compression_summary_row(query)
            ]

    def _load_earlier_attachments(self, conversation: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Rows of the files attached on the conversation's earlier turns.

        On a retry or an edit (``index`` in the request), only the turns
        before the replaced one count.

        Args:
            conversation: The conversation, with its ``queries``.

        Returns:
            The caller's attachment rows (without their text), in upload
            order; an id seen twice is listed once.
        """
        ids: List[str] = []
        # A retry or an edit at ``index`` replaces that turn and drops every
        # later one: their files are not this conversation's earlier files.
        index = (getattr(self, "data", None) or {}).get("index")
        replaced_from = index if isinstance(index, int) and not isinstance(index, bool) and index >= 0 else None
        for position, query in enumerate(conversation.get("queries") or []):
            if not isinstance(query, dict) or is_compression_summary_row(query):
                continue
            if replaced_from is not None and _position(query, position) >= replaced_from:
                continue
            for attachment_id in query.get("attachments") or []:
                if attachment_id:
                    ids.append(str(attachment_id))
        if not ids:
            return []
        try:
            return self._fetch_attachment_rows(list(dict.fromkeys(ids)))
        except Exception as e:
            logger.error(f"Error loading earlier attachments: {e}", exc_info=True)
            return []

    def _is_v1_request(self) -> bool:
        return getattr(self, "trace_source", None) == "v1"

    def _with_request_earlier_attachments(self, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """``rows`` plus the files a stateless ``/v1`` client re-sent from earlier messages.

        The route marks the attachment ids of files that first appeared in
        a user message before the last one; the planner then lists them as
        earlier instead of inlining every re-sent file again each turn.

        Args:
            rows: The conversation's own earlier attachment rows.

        Returns:
            The rows, then the request's, each id once.
        """
        if not self._is_v1_request():
            return rows
        requested = [str(i) for i in (self.data or {}).get("earlier_attachments") or [] if i]
        known = {str(r.get("id")) for r in rows if isinstance(r, dict)}
        missing = [i for i in dict.fromkeys(requested) if i not in known]
        if not missing:
            return rows
        try:
            fetched = self._fetch_attachment_rows(missing)
        except Exception as e:
            logger.error("Error loading the request's earlier attachments: %s", bounded_error_text(e))
            return rows
        # A handle can name a row the conversation already lists by its PG id.
        return [*rows, *(r for r in fetched if str(r.get("id")) not in known)]

    def _request_skipped_files(self) -> List[Dict[str, Any]]:
        """Files the request named that are not attachment rows, with the reason.

        A ``/v1`` request lists the inline files it could not store; on any
        surface, an attachment id with no row yet is a file still being
        processed (named by the start of its id, the only name known).
        """
        skipped: List[Dict[str, Any]] = []
        if self._is_v1_request():
            skipped = [s for s in (self.data or {}).get("skipped_files") or [] if isinstance(s, dict)]
        for attachment_id in getattr(self, "missing_attachment_ids", None) or []:
            skipped.append(
                {
                    "filename": f"attachment {attachment_id[:8]}",
                    "mime_type": "application/octet-stream",
                    "reason": "processing",
                }
            )
        return skipped

    def _fetch_attachment_rows(self, ids: List[str]) -> List[Dict[str, Any]]:
        """The caller's attachment rows for ``ids``, metadata only.

        An id may be a PG id or an upload handle (``legacy_mongo_id``): a
        ``/v1`` file stored this request is named by its handle.
        """
        with db_readonly() as conn:
            repo = AttachmentsRepository(conn)
            resolved = repo.resolve_ids(ids)
            pg_ids = list(dict.fromkeys(resolved.get(str(i), str(i)) for i in ids))
            rows = repo.list_for_planning(pg_ids, self.initial_user_id)
            refused = self._files_refused_to_key(conn, rows)
            return [row for row in rows if str(row["id"]) not in refused] if refused else rows

    def _window(self) -> int:
        """The turn's model window: what decides whether the turn can fit at all."""
        try:
            return int(
                get_token_limit(
                    getattr(self, "model_id", None), user_id=getattr(self, "model_user_id", None)
                )
            )
        except Exception:
            return int(settings.DEFAULT_LLM_TOKEN_LIMIT)

    def _context_window_limit(self) -> Optional[int]:
        """The agent's ``config.context_window_limit``, or None."""
        return context_window_limit_of((getattr(self, "agent_config", None) or {}).get("config"))

    def _history_token_limit(self) -> Optional[int]:
        """The agent's ``config.history_token_limit``, or None."""
        return history_token_limit_of((getattr(self, "agent_config", None) or {}).get("config"))

    def _within_history_limit(self, history: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """The newest turns of a caller's own ``history`` that stay below the agent's history limit.

        Counted like the history limit on a stored conversation: thoughts, and
        the Responses reasoning on that API, are replayed, so they take room.

        Args:
            history: The caller's history, oldest first.

        Returns:
            The kept turns, oldest first; all of them without a history limit.
        """
        limit = self._history_token_limit()
        if not limit:
            return history
        include_reasoning = uses_responses_api(self.model_id, self.model_user_id)
        kept: List[Dict[str, Any]] = []
        total = 0
        for turn in reversed(history):
            total += TokenCounter.count_query_tokens([turn], include_reasoning=include_reasoning)
            if total >= limit:
                break
            kept.append(turn)
        kept.reverse()
        return kept

    def _budget_window(self) -> int:
        """The window the turn's budgets are shares of: the model's, lowered to the agent's context limit."""
        return cap_context_window(self._window(), self._context_window_limit())

    def _multimodal_tokens(self) -> int:
        """Tokens of a multimodal content array that reaches the model unshortened."""
        content = (getattr(self, "data", None) or {}).get("multimodal_content")
        if not isinstance(content, list) or not content:
            return 0
        if not multimodal_reaches_model(
            getattr(self, "model_id", None), getattr(self, "model_user_id", None)
        ):
            return 0
        return TokenCounter.count_message_tokens([{"content": content}])

    def _question_tokens(self) -> int:
        """Tokens of the turn's own message."""
        from docsgpt.utils import num_tokens_from_string

        multimodal = self._multimodal_tokens()
        if multimodal:
            return multimodal
        question = (getattr(self, "data", None) or {}).get("question")
        return num_tokens_from_string(question) if isinstance(question, str) else 0

    def _system_prompt_tokens(self) -> int:
        """Estimated tokens of the system prompt, before rendering."""
        from docsgpt.utils import num_tokens_from_string

        try:
            override = (getattr(self, "data", None) or {}).get("system_prompt_override")
            agent_config = getattr(self, "agent_config", None) or {}
            if agent_config.get("allow_system_prompt_override") and isinstance(override, str):
                return num_tokens_from_string(override)
            prompt = self._get_prompt_content()
            return num_tokens_from_string(prompt) if isinstance(prompt, str) else 0
        except Exception:
            return 0

    def attachments_mode(self) -> str:
        """How this turn's files reach the model: ``auto`` (default) or ``reference``.

        ``reference`` lists the files for the attachments tool and the code
        sandbox without putting their content in the prompt; any other value
        is ``auto``.
        """
        mode = (self.data or {}).get("attachments_mode")
        return "reference" if mode == "reference" else "auto"

    def _preliminary_attachment_reserve(self) -> int:
        """Tokens the turn's attachments are expected to take, before the agent plans.

        Uses the planner the agent runs, with what is known before the tools
        are resolved: the model's registry capabilities and the share of the
        window attachments may take. The agent re-plans against the real
        free space once the history is settled.

        Returns:
            The planned content plus manifest, in tokens.
        """
        current = getattr(self, "attachments", None) or []
        earlier = getattr(self, "earlier_attachments", None) or []
        if not current and not earlier:
            return 0
        try:
            window = self._budget_window()
            caps = get_model_capabilities(
                getattr(self, "model_id", None), user_id=getattr(self, "model_user_id", None)
            ) or {}
            capabilities = build_turn_capabilities(
                supported_attachment_types=caps.get("supported_attachment_types") or [],
                tool_calling=bool(caps.get("supports_tools")),
                server_tools={},
                window=window,
                is_v1=getattr(self, "trace_source", None) == "v1",
                sandbox_available=False,
            )
            plan = plan_attachments(
                current,
                capabilities,
                budget=compute_attachment_budget(
                    window=window, share=float(settings.ATTACHMENT_BUDGET_SHARE)
                ),
                earlier=earlier,
                max_native_parts=int(settings.ATTACHMENT_MAX_NATIVE_PARTS),
                reference=self.attachments_mode() == "reference",
            )
            return plan.reserved_tokens
        except Exception as e:
            logger.warning(f"Could not estimate the turn's attachments: {e}")
            return 0

    def _turn_token_estimate(self) -> int:
        """The turn's own size for the compression threshold: question plus attachments."""
        try:
            return self._question_tokens() + self._preliminary_attachment_reserve()
        except Exception as e:
            logger.warning(f"Could not size the turn for compression: {e}")
            return 500

    def _ensure_turn_fits(self) -> None:
        """Refuse a turn whose own content cannot fit, before any compression.

        Counts only the turn itself: the system prompt, the attachment
        manifest and the turn's message (a multimodal content array, or the
        plain question). History never counts, since it is compressed or
        pruned. The message gets the budget message building gives it, so a
        message that passes here is never cut later. Files that do not fit
        are planned partial or left out, so they cannot make a turn
        impossible.

        Raises:
            ContextOverflowError: Before any compression or provider call.
        """
        window = self._window()
        file_count = len(getattr(self, "attachments", None) or []) + len(
            getattr(self, "earlier_attachments", None) or []
        )
        fixed = self._system_prompt_tokens() + manifest_estimate(file_count)
        own = self._question_tokens()
        budget = max(turn_message_budget(window, fixed), 0)
        needed = fixed + own
        if needed >= window or own > budget:
            available = min(fixed + budget, window)
            raise ContextOverflowError(
                f"This message needs about {needed:,} tokens, more than the "
                f"model can take for one message ({available:,} of its "
                f"{window:,} tokens), even without any conversation history. "
                f"Shorten the message or send fewer or smaller files.",
                needed_tokens=needed,
                available_tokens=available,
                stage="pre_compression",
            )

    def _process_attachments(self):
        """Process any attachments in the request"""
        attachment_ids = self.data.get("attachments", [])
        self.attachments = self._get_attachments_content(
            attachment_ids, self.initial_user_id
        )
        refused = getattr(self, "_refused_attachment_ids", None)
        if refused:
            # The turn is saved with the ids left here: a refused file must not become the chat's own.
            self.data["attachments"] = [i for i in attachment_ids if str(i) not in refused]

    def _files_refused_to_key(self, conn: Any, rows: List[Dict[str, Any]]) -> Set[str]:
        """Ids of the rows this request's API key must not open (:func:`files_key_may_not_read`)."""
        key = (getattr(self, "data", None) or {}).get("api_key")
        if not key or not rows:
            return set()
        from docsgpt.api.user.sharing.snapshot import files_key_may_not_read

        return files_key_may_not_read(conn, rows, key, self._key_agent_id)

    def _get_attachments_content(self, attachment_ids, user_id):
        if not attachment_ids:
            return []
        attachments = []
        # An id with no row yet is a file the worker has not finished (an API
        # client that did not wait for its parse): the manifest names it. A
        # file the request's key must not open is answered the same way.
        self.missing_attachment_ids = []
        self._refused_attachment_ids: Set[str] = set()
        try:
            with db_readonly() as conn:
                repo = AttachmentsRepository(conn)
                found: List[Tuple[str, Dict[str, Any]]] = []
                for attachment_id in attachment_ids:
                    try:
                        attachment_doc = repo.get_any(str(attachment_id), user_id)
                        if attachment_doc:
                            found.append((str(attachment_id), attachment_doc))
                        else:
                            self.missing_attachment_ids.append(str(attachment_id))
                    except Exception as e:
                        logger.error(
                            f"Error retrieving attachment {attachment_id}: {e}",
                            exc_info=True,
                        )
                # A zip is followed by the files the worker unpacked from it.
                rows = repo.expand_archives([row for _, row in found], user_id)
                refused = self._files_refused_to_key(conn, rows)
                if refused:
                    self._refused_attachment_ids = {name for name, row in found if str(row["id"]) in refused}
                    self.missing_attachment_ids.extend(sorted(self._refused_attachment_ids))
                    rows = [row for row in rows if str(row["id"]) not in refused]
                # Set last, so a failed check opens nothing.
                attachments = rows
        except Exception as e:
            logger.error(f"Error opening attachments connection: {e}", exc_info=True)
        return attachments

    def _validate_and_set_model(self) -> None:
        """Resolve the selected model before any retrieval or history compression.

        The agent's choice takes precedence over the body. An omitted choice inherits the
        deployment default. A saved choice that has become unusable must be fixed explicitly.

        Raises:
            ChatWorkspaceError: The caller requested a personal model in a team chat.
            ModelNotAvailableError: The selected model or an inherited default is unavailable.
        """
        from docsgpt.llm.llm_creator import ModelNotAvailableError

        caller = self.initial_user_id
        agent_bound = self._agent_data is not None
        team_id = getattr(self, "workspace_team_id", None)
        if agent_bound:
            requested = self.agent_config.get("default_model_id")
            # Even an inherited default can have an agent owner's custom backups.
            owner = self.agent_config.get("user_id") or caller
        else:
            requested = self.data.get("model_id")
            owner = principal_id(team_id) if team_id else caller

        if requested and not model_is_usable(requested, user_id=owner):
            if not agent_bound and team_id and caller and model_is_usable(requested, user_id=caller):
                raise ChatWorkspaceError(
                    400,
                    "custom_model_personal_only",
                    "Your own custom models can't be used in a team chat. "
                    "Pick one of the team's models or a model the whole instance offers.",
                )
            raise ModelNotAvailableError(requested, "Invalid model_id. Choose an enabled model.")
        self.model_id = requested or get_default_model_id()
        if not self.model_id:
            raise ModelNotAvailableError(None, "Choose an enabled model or ask an administrator to set a default.")
        # The chosen model can be a shared default while backups and search
        # screening still resolve custom ids inside the selected workspace.
        self.model_user_id = owner if agent_bound or requested or team_id else None

    def _get_agent_key(self, agent_id: Optional[str], user_id: Optional[str], *, record_use: bool = True) -> tuple:
        """Get the live key after checking access, optionally recording a new use.

        Args:
            agent_id: The agent the request names, or None.
            user_id: The caller.
            record_use: Record the turn as the agent's latest use (its owner's or
                a team member's).

        Returns:
            ``(key, is_shared_usage)``: the agent's key (None for a draft) and
            whether the caller chats with someone else's agent. The agent's
            public link token is not returned: it belongs to the agent, and a
            chat never stores it.

        Raises:
            AgentPausedError: The caller reaches the agent only from outside
                and its owner is deactivated.
            AgentUnavailableError: The agent is missing or the caller may not use it.
        """
        if not agent_id:
            return None, False
        try:
            with db_readonly() as conn:
                # Lookup without user scoping — access control is done
                # against ``user_id`` / ``shared_with`` / ``shared`` flags
                # below, matching the legacy Mongo semantics.
                repo = AgentsRepository(conn)
                agent = None
                if looks_like_uuid(str(agent_id)):
                    result = conn.execute(
                        sql_text(
                            "SELECT * FROM agents WHERE id = CAST(:id AS uuid)"
                        ),
                        {"id": str(agent_id)},
                    )
                    agent = agent_row_to_dict(result.fetchone())
                if agent is None:
                    agent = repo.get_by_legacy_id(str(agent_id))
                if agent is None:
                    logger.info("Chat refused: agent %s not found", agent_id)
                    raise AgentUnavailableError()
                agent_owner = agent.get("user_id")
                is_owner = agent_owner == user_id

                # A team grant (a personal agent) or the caller's role in the
                # agent's team (a team agent) lets them chat with it: ``use``,
                # which a viewer has. Resolved live on the SAME connection so a
                # revoked grant or membership denies on the next call;
                # resolution failure fails closed. Checked on a public agent
                # too: a teammate there is not a link user.
                is_team_shared = False
                via_team_role = False
                receiving_team = None
                if not is_owner and user_id:
                    try:
                        ra = resolve(conn, "agent", str(agent["id"]), user_id)
                        is_team_shared = ra is not None and ra.can("use")
                        # A member of the agent's team, not someone it reaches
                        # through a share with their own team.
                        via_team_role = is_team_shared and ra.is_team_item and not ra.via_team_id
                        if is_team_shared and ra.via_team_id:
                            receiving_team = team_item_reach(
                                conn, user_id, "agent", str(agent["id"]),
                                prefer_team=self._receiving_team_preference(user_id),
                            ) or ra.via_team_id
                    except Exception:
                        logger.error(
                            "team access check failed for agent run", exc_info=True
                        )
                        is_team_shared = False
                        receiving_team = None
                # The team's chat: a member, or the team's own principal
                # (an API-key or /v1 run). Someone the agent is shared with
                # through another team chats in that receiving team, so the
                # chat and its usage are that team's. A link user's chat
                # stays theirs.
                self._agent_team_id = (
                    team_of_principal(agent_owner) if (is_owner or via_team_role) else receiving_team
                )

                # Anyone else needs the agent's link or its key: knowing the
                # id is not enough.
                is_outside = not (is_owner or is_team_shared)
                if is_outside and not (
                    self._holds_agent_key(agent) or self._holds_share_link(conn, agent, user_id)
                ):
                    logger.info("Chat refused: caller has no access to agent %s", agent_id)
                    raise AgentUnavailableError()
                # The link and the key pause while the owner is deactivated;
                # a team grant does not.
                if is_outside:
                    refuse_if_owner_deactivated(conn, agent)

            self.public_link_usage = is_outside
            # Authorized. Keep the row so _configure_agent can run a draft
            # agent, which has key = NULL, from it.
            self._authorized_agent_row = agent
            # The agent page's "last used": its owner's chats, and on a team
            # agent its members' (the team owns it).
            if record_use and (is_owner or via_team_role):
                now = datetime.datetime.now(datetime.timezone.utc)
                try:
                    with db_session() as conn:
                        AgentsRepository(conn).update(
                            str(agent["id"]), agent_owner,
                            {"last_used_at": now},
                        )
                except Exception:
                    logger.warning(
                        "Failed to update last_used_at for agent",
                        exc_info=True,
                    )
            return (
                str(agent["key"]) if agent.get("key") else None,
                not is_owner,
            )
        except (AgentPausedError, AgentUnavailableError):
            raise
        except Exception as e:
            logger.error(f"Error in get_agent_key: {str(e)}", exc_info=True)
            raise

    def _receiving_team_preference(self, caller: str) -> Optional[str]:
        """The team a shared agent's chat should live in when it reaches ``caller`` through several.

        The existing chat's team first, then the workspace the request names.
        A named workspace the caller isn't in prefers nothing here: the
        workspace check refuses it later with its own code.

        Args:
            caller: The signed-in person.

        Returns:
            Optional[str]: A team id, or None to take the oldest share.
        """
        existing = self._existing_conversation(caller)
        if existing is not None:
            return str(existing["team_id"]) if existing.get("team_id") else None
        try:
            _, team_id = self._named_workspace(caller)
        except ChatWorkspaceError:
            return None
        return team_id

    def _holds_agent_key(self, agent: Dict[str, Any]) -> bool:
        """Whether the request carries ``agent``'s own API key.

        Args:
            agent: The agent row.

        Returns:
            True when the request's ``api_key`` is the agent's key.
        """
        presented, key = self.data.get("api_key"), agent.get("key")
        return bool(presented and key) and hmac.compare_digest(str(presented), str(key))

    def _holds_share_link(self, conn: Any, agent: Dict[str, Any], user_id: Optional[str]) -> bool:
        """Whether the caller reaches ``agent`` through its live public link.

        The link counts while it is on, and only when the request presents its
        token (``shared_token``) or the caller opened it before: opening the
        shared-agent page as a signed-in user records the agent in their
        ``agent_preferences.shared_with_me`` (the record that also lists it
        under their shared agents and lets them pin it).

        Args:
            conn: Open database connection.
            agent: The agent row.
            user_id: The caller, or None.

        Returns:
            True when the caller holds the link.
        """
        token = agent.get("shared_token")
        if not agent.get("shared") or not token:
            return False
        presented = self.data.get("shared_token")
        if presented and hmac.compare_digest(str(presented), str(token)):
            return True
        return bool(user_id) and UsersRepository(conn).has_shared(user_id, str(agent["id"]))

    def _get_data_from_api_key(self, api_key: str, *, outside: bool = False) -> Dict[str, Any]:
        """Resolve agent metadata + the unioned source set for the given key.

        Args:
            api_key: The agent's key.
            outside: The key came with the request (an API or widget caller),
                not from an access check that already passed.

        Raises:
            AgentPausedError: ``outside`` and the owner is deactivated.
        """
        with db_readonly() as conn:
            agent = AgentsRepository(conn).find_by_key(api_key)
            if not agent:
                raise Exception("Invalid API Key, please generate a new key", 401)
            if outside:
                refuse_if_owner_deactivated(conn, agent)
            return self._agent_run_data(conn, agent)

    def _agent_run_data(self, conn: Any, agent: Dict[str, Any]) -> Dict[str, Any]:
        """An agent row as the run reads it: owner identity plus the unioned source set.

        Args:
            conn: An open database connection.
            agent: The authorized ``agents`` row, keyed or a keyless draft.
        """
        # The repo dict uses "user_id" — the streaming path expects
        # a "user" key (legacy Mongo shape) for identity propagation.
        data: Dict[str, Any] = dict(agent)
        data["user"] = agent.get("user_id")

        # Active sources = primary ∪ extras, primary first, deduplicated.
        # ``_configure_source`` ignores an empty ``data["sources"]``,
        # so the primary must appear in the union too — not only in
        # the legacy ``data["source"]`` slot.
        primary, source_docs = authorized_agent_sources(conn, agent)
        # The primary's own values win for the agent: the retriever its
        # config names (GraphRAG enable writes only that), else the agent's;
        # a row without ``chunks`` falls back to the agent's value
        # (``dict.get`` returns None even when the key exists with value None).
        data["source"] = str(primary["id"]) if primary else None
        if primary:
            data["retriever"] = configured_retriever(primary.get("config")) or data.get("retriever")
            if primary.get("chunks") is not None:
                data["chunks"] = primary["chunks"]
        sources_list: list = [
            {
                "id": str(source_doc["id"]),
                "retriever": SourceConfig.parse(source_doc.get("config")).retrieval.retriever,
                "chunks": (
                    source_doc["chunks"] if source_doc.get("chunks") is not None
                    else data.get("chunks", "6")
                ),
                # Per-source behaviour contract (lenient read).
                "retrieval": SourceConfig.parse(source_doc.get("config")).retrieval,
            }
            for source_doc in source_docs
        ]
        data["sources"] = sources_list
        # A PG row carries every column, so an unset one is None (or a
        # legacy Mongo ""), never missing: ``.get(k, default)`` alone
        # returns it. Unset means the default.
        data["agent_type"] = (agent.get("agent_type") or "").strip() or settings.AGENT_NAME
        data["prompt_id"] = agent.get("prompt_id") or "default"
        data["default_model_id"] = agent.get("default_model_id") or ""
        data["models"] = agent.get("models") or []
        return data

    def _configure_source(self):
        """Configure the source based on agent data.

        The literal string ``"default"`` is a legacy placeholder (older
        clients sent it for "no ingested source") and is normalized to an
        empty source so that no retrieval is attempted.
        """
        if self._agent_data:
            agent_data = self._agent_data

            if agent_data.get("sources") and len(agent_data["sources"]) > 0:
                source_ids = [
                    source["id"]
                    for source in agent_data["sources"]
                    if source.get("id") and source["id"] != "default"
                ]
                if source_ids:
                    self.source = {"active_docs": source_ids}
                else:
                    self.source = {}
                self.all_sources = [
                    s for s in agent_data["sources"] if s.get("id") != "default"
                ]
            elif agent_data.get("source") and agent_data["source"] != "default":
                self.source = {"active_docs": agent_data["source"]}
                # Carry the per-source retrieval contract (lenient read) so this
                # legacy single-source path matches the unioned-sources path and
                # the dispatcher still sees per-source overrides. A
                # missing/invalid id falls back to default config, never crashes.
                owner = agent_data.get("user_id")
                source_doc = None
                try:
                    with db_readonly() as conn:
                        source_doc = SourcesRepository(conn).get(
                            str(agent_data["source"]), owner
                        )
                except Exception:
                    source_doc = None
                self.all_sources = [
                    {
                        "id": agent_data["source"],
                        "retriever": agent_data.get("retriever", "classic"),
                        "retrieval": SourceConfig.parse(
                            (source_doc or {}).get("config")
                        ).retrieval,
                    }
                ]
            else:
                self.source = {}
                self.all_sources = []
            return
        active_docs = self.data.get("active_docs")
        has_docs = bool(active_docs) and active_docs != "default"
        # The retriever queries ``self.source["active_docs"]``, so it must
        # carry only the ids the caller may actually read — the authorized set
        # that _load_request_sources resolved, not the raw client input.
        entries = self._load_request_sources(active_docs) if has_docs else []
        folder_entries = self._load_request_folder_sources(self.data.get("active_folders"))
        seen = {str(entry["id"]).lower() for entry in entries}
        entries += [entry for entry in folder_entries if str(entry["id"]).lower() not in seen]
        self.all_sources = entries
        allowed = [entry["id"] for entry in entries]
        if not allowed:
            self.source = {}
        elif isinstance(active_docs, list) or folder_entries:
            self.source = {"active_docs": allowed}
        else:
            self.source = {"active_docs": allowed[0]}

    def _load_request_folder_sources(self, active_folders) -> list:
        """Per-source entries of an agentless request's ``active_folders``.

        Each folder must be one of the caller's own source folders; it adds
        the sources the caller filed anywhere in it that they may still use
        (``folder_knowledge``). Anything else adds nothing: a malformed value,
        someone else's folder, a failed read (fail closed).

        Args:
            active_folders: The request's ``active_folders`` (a list of folder ids).

        Returns:
            list: ``{"id", "retrieval"}`` entries, each source once.
        """
        from docsgpt.api.user.folder_knowledge import caller_folder_source_ids

        owner = self.initial_user_id
        if not owner or not active_folders:
            return []
        folders = active_folders if isinstance(active_folders, list) else [active_folders]
        # A team chat reads the team's own folders (its one tree); a Personal
        # chat the caller's, without any team's sources filed there.
        team_id = getattr(self, "workspace_team_id", None)
        folder_owner = principal_id(team_id) if team_id else owner
        try:
            with db_readonly() as conn:
                source_ids = caller_folder_source_ids(conn, folders, folder_owner)
                rows = SourcesRepository(conn).list_by_ids(source_ids) if source_ids else []
        except Exception:
            logger.warning("Could not read the request's knowledge folders; dropping them.", exc_info=True)
            return []
        kept = [row for row in rows if item_in_chat_workspace(row.get("user_id"), team_id)]
        if len(kept) < len(rows):
            logger.warning("Dropping %d folder source(s) from another workspace.", len(rows) - len(kept))
        configs = {str(row["id"]).lower(): row.get("config") for row in kept}
        return [
            {"id": sid, "retrieval": SourceConfig.parse(configs.get(sid)).retrieval}
            for sid in source_ids
            if sid in configs
        ]

    def _load_request_sources(self, active_docs) -> list:
        """Per-source list (with each source's retrieval config) for a non-agent
        request, so per-source overrides (exposure, chunks, ...) are honored on
        the default chat just like the agent path. Lenient read: a missing or
        inaccessible source falls back to default config and never raises.
        """
        owner = self.initial_user_id
        ids = active_docs if isinstance(active_docs, list) else [active_docs]
        sources = []
        for sid in ids:
            if not sid or sid == "default":
                continue
            # AUTHORIZATION. ``active_docs`` is client-supplied, and the
            # retriever queries ``WHERE source_id = <id>`` with no owner
            # predicate — so an unchecked id read another tenant's documents
            # straight into the answer. The config read below is owner-scoped
            # but was lenient on a miss, which let the id through anyway.
            # ``/api/sources/<id>/search`` and ``/api/get_chunks`` already gate
            # on this helper; the answer path must use the same gate.
            # No principal means no basis to authorize anything, so client-
            # supplied ids are dropped outright. Gating this behind ``if owner``
            # left a bypass: a signed token with no ``sub`` claim skipped the
            # check entirely and streamed the source text back.
            if not owner:
                logger.warning(
                    "Dropping source %s: request has no authenticated principal.",
                    sid,
                )
                continue
            try:
                with db_readonly() as conn:
                    permitted = can_access(conn, "source", str(sid), owner)
                    # The chat's workspace: a team chat searches only that
                    # team's sources and those shared with it, a Personal
                    # chat no team's.
                    if permitted and not item_in_chat_workspace(
                        resource_owner(conn, "source", str(sid)), getattr(self, "workspace_team_id", None),
                        conn=conn, resource_type="source", resource_id=str(sid),
                    ):
                        logger.warning("Dropping source %s from request: it is not in this chat's workspace.", sid)
                        continue
            except Exception:
                # Fail closed: a check we could not complete is not permission
                # to read someone's documents.
                logger.warning("Access check failed for source %s; dropping it.", sid)
                continue
            if not permitted:
                logger.warning(
                    "Dropping source %s from request: %s has no access.", sid, owner
                )
                continue

            # Config is best-effort: a blip here must not drop an authorized
            # source, it just falls back to the default retrieval config.
            # Read unscoped — ``can_access`` has already passed, and the
            # owner-scoped read misses for a team grantee, silently costing
            # them the source's configured chunks/exposure.
            source_doc = None
            try:
                with db_readonly() as conn:
                    source_doc = SourcesRepository(conn).get_by_id(str(sid))
            except Exception:
                source_doc = None
            sources.append(
                {
                    "id": sid,
                    "retrieval": SourceConfig.parse(
                        (source_doc or {}).get("config")
                    ).retrieval,
                }
            )
        return sources

    def _has_active_docs(self) -> bool:
        """Return True if a real document source is configured for retrieval."""
        active_docs = self.source.get("active_docs") if self.source else None
        if not active_docs:
            return False
        if active_docs == "default":
            return False
        return True

    def _resolve_agent_id(self) -> Optional[str]:
        """Resolve agent_id from request, then fall back to conversation context."""
        request_agent_id = self.data.get("agent_id")
        if request_agent_id:
            return str(request_agent_id)

        if not self.conversation_id or not self.initial_user_id:
            return None

        conversation = self._existing_conversation(self.initial_user_id)
        if not conversation:
            return None

        conversation_agent_id = conversation.get("agent_id")
        if conversation_agent_id:
            return str(conversation_agent_id)

        return None

    def _refuse_unreadable_conversation(self) -> None:
        """Refuse an in-app turn on a chat its caller can't read, before its agent is looked at.

        The history load would refuse it later anyway; here it gets a code the
        client can act on instead of an agent access error. Key traffic reads
        the chat as the agent's owner: :meth:`_refuse_other_key_conversation`.

        Raises:
            ChatWorkspaceError: 404 ``conversation_not_found``.
        """
        if not self.conversation_id or not self.initial_user_id or self.data.get("api_key"):
            return
        if self._existing_conversation(self.initial_user_id) is None:
            raise ChatWorkspaceError(
                404, "conversation_not_found", "This chat isn't there, or you no longer have access to it."
            )

    def _load_share_link(self) -> None:
        """Check the share link a question came through and read the snapshot it shows.

        The link has to be one that answers questions with this request's key:
        whatever else it is (revoked, read-only, another key's, paused with a
        locked team), it is answered as an unknown link.

        Raises:
            ChatWorkspaceError: 404 ``share_link_not_found``.
        """
        if not self.share_link_id:
            return
        from docsgpt.api.user.sharing.routes import chat_link_paused
        from docsgpt.api.user.sharing.snapshot import link_conversation, snapshot_history
        from docsgpt.storage.db.repositories.shared_conversations import SharedConversationsRepository

        key = self.data.get("api_key")
        with db_readonly() as conn:
            link = SharedConversationsRepository(conn).find_by_uuid(str(self.share_link_id))
            if link and link.get("is_promptable") and key and link.get("api_key") == key:
                conversation = link_conversation(conn, link)
                if conversation is not None and not chat_link_paused(conn, conversation):
                    self._link_snapshot = snapshot_history(conn, link)
                    return
        raise ChatWorkspaceError(
            404, "share_link_not_found", "This link might be broken, or the shared chat is no longer there."
        )

    def _refuse_other_key_conversation(self, owner: Optional[str], agent_id: Optional[str]) -> None:
        """Refuse a key request that names a chat its agent's key may not carry on.

        The rule is :func:`key_may_use_conversation`'s.

        Args:
            owner: The user the key runs as.
            agent_id: The key's agent.

        Raises:
            ChatWorkspaceError: 404 ``conversation_not_found``, as for a chat that doesn't exist.
        """
        key = self.data.get("api_key")
        if not key:
            return
        self._key_agent_id = str(agent_id) if agent_id else None
        if not self.conversation_id:
            return
        from docsgpt.api.user.sharing.snapshot import key_may_use_conversation

        conversation = self._existing_conversation(owner)
        if conversation is not None:
            with db_readonly() as conn:
                if key_may_use_conversation(conn, conversation, key, agent_id):
                    return
        raise ChatWorkspaceError(
            404, "conversation_not_found", "This chat isn't there, or you no longer have access to it."
        )

    def _existing_conversation(self, identity: Optional[str]) -> Optional[Dict[str, Any]]:
        """The request's conversation as ``identity`` may read it, or None (looked up once per identity)."""
        if not self.conversation_id or not identity:
            return None
        cache = self.__dict__.setdefault("_conversation_reads", {})
        if identity not in cache:
            try:
                cache[identity] = self.conversation_service.get_conversation(self.conversation_id, identity)
            except Exception:
                cache[identity] = None
        return cache[identity]

    def _named_workspace(self, caller: Optional[str]) -> Tuple[bool, Optional[str]]:
        """Whether the request names a workspace, and the team it names (checked against membership).

        The header ``X-DocsGPT-Workspace`` wins over the ``workspace`` query
        parameter; ``personal`` names Personal. A request outside Flask (a
        test, a worker) names none.

        Args:
            caller: The signed-in person.

        Returns:
            Tuple[bool, Optional[str]]: ``(named, team_id)``; ``team_id`` None for Personal.

        Raises:
            ChatWorkspaceError: 404 ``workspace_not_found`` for a team the caller is not in.
        """
        if not has_request_context():
            return False, None
        raw = request.headers.get(WORKSPACE_HEADER)
        if raw is None or not raw.strip():
            raw = request.args.get(WORKSPACE_PARAM)
        if raw is None or not raw.strip():
            return False, None
        ref = parse_workspace_ref(request)
        if ref is None:
            return True, None
        team_id = canonical_team_id(ref)
        role = None
        if team_id and caller and not is_principal_id(caller):
            with db_readonly() as conn:
                role = team_role_for(conn, caller, team_id)
        if role is None:
            raise ChatWorkspaceError(404, "workspace_not_found", "Workspace not found")
        return True, team_id

    def _chat_workspace(
        self, caller: Optional[str], *, has_agent: bool, agent_team: Optional[str] = None
    ) -> Optional[str]:
        """The team workspace this chat lives in, None for Personal.

        A conversation that exists keeps the workspace it was created in. A
        new one takes the agent's workspace when there is an agent (for a
        member, or a run as the team), else the workspace the request names.
        An agent from another workspace than the chat's is refused, as is a
        request naming a different workspace than a new chat's agent. API-key
        runs ignore what the request names.

        Args:
            caller: Who asked (before an API key swaps the identity).
            has_agent: The chat runs an agent.
            agent_team: That agent's team as this caller reaches it, else None.

        Returns:
            Optional[str]: The team id, or None.

        Raises:
            ChatWorkspaceError: 404 ``workspace_not_found``; 409 ``workspace_mismatch``.
        """
        mismatch = ChatWorkspaceError(
            409, "workspace_mismatch", "This agent belongs to another workspace than this chat"
        )
        by_key = bool(self.data.get("api_key"))
        identity = caller
        if by_key and self._agent_data:
            identity = self._agent_data.get("user") or caller
        existing = self._existing_conversation(identity)
        if existing is not None:
            existing_team = str(existing["team_id"]) if existing.get("team_id") else None
            if has_agent and existing_team != agent_team:
                raise mismatch
            return existing_team
        if has_agent:
            if not by_key:
                named, team_id = self._named_workspace(caller)
                if named and team_id != agent_team:
                    raise mismatch
            return agent_team
        _, team_id = self._named_workspace(caller)
        return team_id

    def _workspace_prompt_id(self, prompt_id: Any) -> Any:
        """An agentless request's ``prompt_id`` if it belongs to the chat's workspace, else ``"default"``.

        Presets pass through. A custom prompt must be the team's (or shared
        with the team) in a team chat and must not be a team's in a Personal
        one; access is then checked as before by :func:`authorized_prompt_id`.
        """
        if prompt_id is None or prompt_id == "":
            return prompt_id
        pid = str(prompt_id)
        if is_composed_preset(pid) or pid in _PROMPT_PRESETS_WITHOUT_ROW or not looks_like_uuid(pid):
            return prompt_id
        team_id = getattr(self, "workspace_team_id", None)
        try:
            with db_readonly() as conn:
                owner = resource_owner(conn, "prompt", pid)
                in_workspace = owner is None or item_in_chat_workspace(
                    owner, team_id, conn=conn, resource_type="prompt", resource_id=pid
                )
        except Exception:
            logger.warning("Could not read the owner of prompt %s; using the default prompt.", pid)
            return "default"
        if not in_workspace:
            logger.warning("Dropping prompt %s: it is not in this chat's workspace.", pid)
            return "default"
        return prompt_id

    def _resume_workspace(self, conversation_id: Optional[str]) -> Optional[str]:
        """The team of the conversation a resume carries on, refusing someone no longer in it.

        Args:
            conversation_id: The conversation being resumed.

        Returns:
            Optional[str]: Its team id, or None for a Personal (or unknown) chat.

        Raises:
            ValueError: A team chat the resuming identity may no longer read.
        """
        from docsgpt.storage.db.repositories.conversations import ConversationsRepository

        if not conversation_id:
            return None
        with db_readonly() as conn:
            repo = ConversationsRepository(conn)
            # Continuations also accept a backfilled Mongo id. The workspace
            # lookup needs its UUID even when the caller has left the team.
            pg_id = str(conversation_id)
            if not looks_like_uuid(pg_id):
                legacy = repo.get_by_legacy_id(pg_id)
                if legacy is None:
                    return None
                pg_id = str(legacy["id"])
            team_id = repo.team_id_of(pg_id)
            if team_id and (not self.initial_user_id or repo.get_any(pg_id, self.initial_user_id) is None):
                raise ValueError("Conversation not found or unauthorized")
        return team_id

    def _authorize_resume(self, conversation_id: str, config: dict) -> dict:
        """Recheck chat ownership, workspace and the saved agent under this request's credentials.

        Returns:
            The live agent row, or an empty dict for an agentless chat.

        Raises:
            ValueError: The workspace, agent or original access path is no longer available.
        """
        from docsgpt.storage.db.repositories.conversations import ConversationsRepository

        user = self.initial_user_id
        workspace = self.workspace_team_id
        context = config.get("chat_pause")
        if context is not None and context.get("workspace_team_id") != workspace:
            raise ValueError("Conversation not found or unauthorized")
        with db_readonly() as conn:
            chat = ConversationsRepository(conn).get_any(conversation_id, user)
            if not chat or chat["user_id"] != user or str(chat.get("team_id") or "") != (workspace or ""):
                raise ValueError("Conversation not found or unauthorized")
            agent_id = config.get("agent_id")
            if not agent_id:
                return {}
            refused = ValueError("This conversation can't be resumed with that agent")
            if self.data.get("api_key"):
                agent = AgentsRepository(conn).find_by_key(self.data["api_key"])
                if not agent or str(agent["id"]) != str(agent_id) or agent["user_id"] != user:
                    raise refused
                refuse_if_owner_deactivated(conn, agent)
                if team_of_principal(user) != workspace:
                    raise refused
                return agent

        # Even a request that omitted agent_id must have access now. Never
        # downgrade a team grant to a public link and keep the team's rights.
        self._get_agent_key(str(agent_id), user, record_use=False)
        if self._agent_team_id != workspace or (self.public_link_usage and not config.get("public_link_caller")):
            raise refused
        return self._authorized_agent_row

    def _configure_agent(self):
        """Configure the agent based on request data.

        Unified flow: resolve the effective API key, then extract config once.
        """
        self._load_share_link()
        self._refuse_unreadable_conversation()
        agent_id = self._resolve_agent_id()
        # Who asked, before an API key swaps the identity to the agent's owner.
        caller = self.initial_user_id

        self.agent_key, self.is_shared_usage = self._get_agent_key(
            agent_id, self.initial_user_id
        )
        self.agent_id = str(agent_id) if agent_id else None
        self.agent_config["public_link_caller"] = bool(
            self.agent_id and getattr(self, "public_link_usage", False)
        )

        # Determine the effective API key (explicit > agent-derived)
        effective_key = self.data.get("api_key") or self.agent_key
        # A draft agent has no key yet but is still that agent: its prompt,
        # model, type, sources and tools, read from the row _get_agent_key
        # already authorized.
        draft_row = None if effective_key else getattr(self, "_authorized_agent_row", None)

        if effective_key or draft_row:
            if effective_key:
                self._agent_data = self._get_data_from_api_key(
                    effective_key, outside=bool(self.data.get("api_key"))
                )
            else:
                with db_readonly() as conn:
                    if draft_row.get("agent_type") == "workflow":
                        from docsgpt.api.user.agents.graph_checks import run_graph_errors

                        if run_graph_errors(conn, draft_row):
                            raise UnfinishedWorkflowError()
                    self._agent_data = self._agent_run_data(conn, draft_row)
            if self._agent_data.get("_id"):
                self.agent_id = str(self._agent_data.get("_id"))
            self._refuse_other_key_conversation(self._agent_data.get("user"), self._agent_data.get("_id"))
            # An API key runs as the agent's owner, so its chat is the agent's
            # workspace whatever the request names.
            if self.data.get("api_key"):
                agent_team = team_of_principal(self._agent_data.get("user"))
            else:
                agent_team = getattr(self, "_agent_team_id", None)
            self.workspace_team_id = self._chat_workspace(caller, has_agent=True, agent_team=agent_team)

            self.agent_config.update(
                {
                    # The agent runs in its owner's context: its prompt must
                    # be one the owner may use (re-checked on every run).
                    "prompt_id": authorized_prompt_id(
                        self._agent_data.get("prompt_id") or "default",
                        self._agent_data.get("user"),
                        self._agent_data,
                    ),
                    "agent_type": (self._agent_data.get("agent_type") or "").strip() or settings.AGENT_NAME,
                    "user_api_key": effective_key,
                    "json_schema": self._agent_data.get("json_schema"),
                    "default_model_id": self._agent_data.get("default_model_id") or "",
                    "models": self._agent_data.get("models") or [],
                    "allow_system_prompt_override": self._agent_data.get(
                        "allow_system_prompt_override", False
                    ),
                    # Owner identity — _validate_and_set_model reads this to
                    # resolve owner-stored BYOM default_model_id against the
                    # owner's per-user model layer rather than the caller's.
                    "user_id": self._agent_data.get("user"),
                    # Per-agent behavior contract (guardrails). The floor is
                    # applied at agent construction, not here.
                    "config": self._agent_data.get("config") or {},
                }
            )

            # Set identity context
            owner = self._agent_data.get("user")
            self.agent_config["external_api_caller"] = getattr(self, "external_caller", False) or (
                is_external_api_caller(self.data, self.decoded_token, owner)
            )
            self.agent_config["api_write_allowlist"] = AgentConfig.parse(
                self._agent_data.get("config")
            ).api_write_allowlist
            if self.data.get("api_key"):
                # External API key: use the key owner's identity
                self.initial_user_id = self._agent_data.get("user")
                self.decoded_token = {"sub": self._agent_data.get("user")}
            elif self.is_shared_usage:
                # Shared agent: keep the caller's identity
                pass
            else:
                # Owner using their own agent
                self.decoded_token = {"sub": self._agent_data.get("user")}

            # PG row exposes the workflow as ``workflow_id`` (UUID column);
            # legacy Mongo shape used the key ``workflow``. Accept either so
            # API-key-invoked workflow agents bind correctly downstream.
            wf_ref = self._agent_data.get("workflow") or self._agent_data.get(
                "workflow_id"
            )
            if wf_ref:
                self.agent_config["workflow"] = str(wf_ref)
                self.agent_config["workflow_owner"] = self._agent_data.get("user")
        else:
            # No agent — default/workflow configuration.
            agent_type = settings.AGENT_NAME
            if self.data.get("workflow") and isinstance(
                self.data.get("workflow"), dict
            ):
                agent_type = "workflow"
                self.agent_config["workflow"] = self.data["workflow"]
                # A saved workflow id alongside the embedded graph (builder
                # Preview) lets the run persist a ``workflow_runs`` row so its
                # artifacts are listable + authz'd; ownership is re-checked on
                # save, so a forged id for another user's workflow never persists.
                preview_workflow_id = self.data.get("workflow_id")
                if preview_workflow_id:
                    self.agent_config["workflow_id"] = str(preview_workflow_id)
                if isinstance(self.decoded_token, dict):
                    self.agent_config["workflow_owner"] = self._preview_workflow_owner(
                        preview_workflow_id, self.decoded_token.get("sub")
                    )
                self.builder_preview = self._is_builder_preview()

            self.workspace_team_id = self._chat_workspace(caller, has_agent=False)
            caller = self.decoded_token.get("sub") if isinstance(self.decoded_token, dict) else None
            prompt_id = self._workspace_prompt_id(self.data.get("prompt_id", "default"))
            self.agent_config.update(
                {
                    "prompt_id": authorized_prompt_id(prompt_id, caller),
                    "agent_type": agent_type,
                    "user_api_key": None,
                    "json_schema": None,
                    "default_model_id": "",
                }
            )

        # Per-request structured output: a ``response_format`` / ``response_schema``
        # in the request (surfaced by the v1 translator as ``json_schema``) overrides
        # the agent's configured schema for this call. Invalid schemas are ignored
        # downstream by the agent (normalize_json_schema_payload).
        request_json_schema = self.data.get("json_schema")
        if request_json_schema is not None:
            self.agent_config["json_schema"] = request_json_schema
        if self.data.get("json_schema_strict") is not None:
            self.agent_config["json_schema_strict"] = self.data.get("json_schema_strict")
        if self.data.get("json_object"):
            self.agent_config["json_object"] = True
            # An explicit json_object request beats an agent-configured schema
            # (otherwise the configured json_schema would silently override it).
            self.agent_config["json_schema"] = None

    def _is_builder_preview(self) -> bool:
        """Whether this request is the workflow builder's Preview of its canvas graph.

        The one place that decides it. The Preview is an in-app ``/stream``
        turn with no agent that carries the graph itself (``workflow`` as a
        dict), from a signed-in caller: the graph's author. Agent runs (their
        own, shared or by link), API-key and widget calls, ``/v1``, ``/answer``
        and every resume are not, and neither is a request nobody signed in to.
        Nothing in the request body can claim it.

        Returns:
            True only for the builder's Preview.
        """
        if self.trace_source != "stream" or self.external_caller:
            return False
        if self.data.get("api_key") or self.data.get("tool_actions"):
            return False
        if self.agent_id or self.agent_key or self.is_shared_usage or self._agent_data is not None:
            return False
        if not isinstance(self.data.get("workflow"), dict):
            return False
        caller = self.decoded_token.get("sub") if isinstance(self.decoded_token, dict) else None
        return bool(caller) and caller == self.initial_user_id

    @staticmethod
    def _preview_workflow_owner(workflow_id: Any, caller: Optional[str]) -> Optional[str]:
        """Whom a builder Preview of a saved workflow runs as.

        A team's workflow is owned by the team, so a member's Preview has to run
        as the team for its run to save under the workflow and for its folders
        and sources to resolve. Only a caller who may edit the workflow gets
        that: they could save the same graph and run it anyway. Anyone else
        previews as themselves, which finds no row and so persists nothing.

        Args:
            workflow_id: The saved workflow's id from the request, if any.
            caller: The signed-in caller.

        Returns:
            The workflow's owner, or ``caller``.
        """
        if not workflow_id or not caller:
            return caller
        from docsgpt.api.user.resource_access import AccessDenied
        from docsgpt.api.user.workflows.routes import _workflow_access

        try:
            with db_readonly() as conn:
                workflow, _acting = _workflow_access(conn, str(workflow_id), caller, "edit")
        except AccessDenied:
            return caller
        except Exception:
            logger.exception("Preview workflow owner lookup failed; running as the caller.")
            return caller
        return workflow.get("user_id") or caller

    def _configured_source_chunks(self) -> Optional[int]:
        """Return the top-k a source explicitly configured, or None.

        Only an *explicit* ``retrieval.chunks`` counts. A source left at
        defaults returns None so the request body still applies — otherwise
        every unconfigured source would silently clamp callers to the schema
        default.
        """
        from docsgpt.storage.db.source_config import RetrievalConfig

        default_chunks = RetrievalConfig().chunks
        values = {
            _clamp_chunks(entry["retrieval"].chunks)
            for entry in (self.all_sources or [])
            if getattr(entry.get("retrieval"), "chunks", default_chunks) != default_chunks
        }
        if not values:
            return None
        # Several configured sources in one request: the largest wins so no
        # source is under-served by another's tighter setting.
        return max(values)

    def _configure_retriever(self):
        """Assemble retriever config; agent's values are authoritative when bound."""
        # BYOM scope: owner for shared-agent BYOM, caller for own BYOM,
        # None for built-ins. Without ``user_id`` here, the doc budget
        # falls back to settings.DEFAULT_LLM_TOKEN_LIMIT and overfills
        # the upstream context window for any small (e.g. 8k/32k) BYOM.
        doc_token_limit = calculate_doc_token_budget(
            model_id=self.model_id,
            user_id=self.model_user_id,
            context_window_limit=self._context_window_limit(),
        )

        retriever_name = "classic"
        chunks = 6

        if self._agent_data is not None:
            # Agent-bound: agent wins, body's retriever/chunks are dropped.
            if self._agent_data.get("retriever"):
                retriever_name = self._agent_data["retriever"]
            if self._agent_data.get("chunks") is not None:
                try:
                    chunks = _clamp_chunks(int(self._agent_data["chunks"]))
                except (ValueError, TypeError):
                    logger.warning(
                        f"Invalid agent chunks value: {self._agent_data['chunks']}, "
                        "using default value 6"
                    )
        else:
            if "retriever" in self.data:
                retriever_name = self.data["retriever"]
            if "chunks" in self.data:
                try:
                    chunks = _clamp_chunks(int(self.data["chunks"]))
                except (ValueError, TypeError):
                    logger.warning(
                        f"Invalid request chunks value: {self.data['chunks']}, "
                        "using default value 6"
                    )
            # A source that configured its own retrieval knobs outranks the
            # request body: the owner tuned top-k for that corpus, a client
            # should not be able to override it per call.
            source_chunks = self._configured_source_chunks()
            if source_chunks is not None:
                chunks = source_chunks

        self.retriever_config = {
            "retriever_name": retriever_name,
            "chunks": chunks,
            "doc_token_limit": doc_token_limit,
        }

        # isNoneDoc forces no retrieval on an agentless chat only; an agent,
        # keyed or draft, searches its own sources.
        agent_bound = bool(self.data.get("api_key") or self.agent_key or self._agent_data is not None)
        if not agent_bound and "isNoneDoc" in self.data and self.data["isNoneDoc"]:
            self.retriever_config["chunks"] = 0

    def _build_per_source_list(self, exposure: Optional[str] = None) -> list:
        """Canonical per-source list with each source's resolved retrieval cfg.

        Each entry is ``{"id": str, "retrieval": RetrievalConfig}``. Empty when
        no per-source detail is known (single-source / no-config requests), in
        which case the Dispatcher reduces to the legacy single classic group.

        Args:
            exposure: When set (``prefetch`` / ``agentic_tool``), include only
                sources in that subset (``exposure_includes``); a missing
                config defaults to ``prefetch``. When None, include all sources.
        """
        return per_source_list(self.all_sources, exposure)

    @staticmethod
    def _exposure_of(retrieval) -> str:
        """Resolve a source's exposure, defaulting to ``prefetch`` (D11)."""
        return source_exposure(retrieval)

    def _build_wiki_config(self) -> Optional[Dict[str, Any]]:
        """Resolve the WikiTool config for the first writable wiki source.

        See :func:`wiki_tool_config`. Returns None when no writable wiki
        source is present.

        An API-key or widget run (``outside_caller``) acts as the agent's
        owner, so it gets the edit actions only when the wiki's owner turned
        on ``wiki_outside_edits``; otherwise ``writes_allowed`` is False and
        the tool offers only ``wiki_view``. A public-link visitor runs as
        themselves, so they reach only wikis they may edit anyway; the switch
        doesn't apply to them, but each of their edits waits for their
        approval (``approval_required``), so the agent's prompt or sources
        can't steer the model into changing their wiki unasked.
        """
        if not (self.decoded_token or {}).get("sub"):
            return None
        # Processors built without __init__ (tests, resume helpers) lack these.
        run_config = getattr(self, "agent_config", None) or {}
        outside_caller = bool(
            run_config.get("external_api_caller") or getattr(self, "external_caller", False)
        )
        # The embeddable widget streams with the agent's key; ``/api/answer``
        # and ``/v1`` are API clients. The label only, never a permission.
        channel = None
        if outside_caller:
            channel = "widget" if getattr(self, "trace_source", None) == "stream" else "api_key"
        try:
            with db_readonly() as conn:
                return wiki_tool_config(
                    conn,
                    [entry.get("id") for entry in self.all_sources or []],
                    self.decoded_token,
                    outside_caller=outside_caller,
                    approval_required=bool(run_config.get("public_link_caller")),
                    channel=channel,
                )
        except Exception:
            logger.exception("Failed to resolve wiki tool config")
            return None

    def _source_for_docs(self, doc_ids: list) -> Dict[str, Any]:
        """Build a ClassicRAG-style source dict scoped to ``doc_ids``."""
        return source_for_docs(doc_ids)

    def _exposure_partition(self) -> tuple[list, list]:
        """Split the per-source list into (prefetch, agentic_tool) subsets.

        See ``plan_source_use`` (D11). When no source carries a config, every
        source defaults to ``prefetch`` so behavior is unchanged. A
        ``prefetch_and_tool`` source is in both subsets.
        """
        prefetch = self._build_per_source_list(exposure=PREFETCH)
        agentic = self._build_per_source_list(exposure=AGENTIC_TOOL)
        return prefetch, agentic

    def create_retriever(self, exposure: Optional[str] = None):
        """Build the (dispatching) retriever for pre-fetch.

        When ``exposure`` is given, only the matching subset of sources is
        retrieved and the dispatcher's source list is scoped to it; the global
        ``self.source`` (used as the fallback group) is also narrowed so a
        mixed agentic agent pre-fetches just the ``prefetch`` sources.
        """
        per_source = self._build_per_source_list(exposure=exposure)
        if exposure is not None:
            source = self._source_for_docs([e["id"] for e in per_source])
        else:
            source = self.source
        retriever_kwargs = dict(
            source=source,
            chat_history=self.history,
            prompt=get_prompt(self.agent_config["prompt_id"], self.prompts_collection),
            chunks=self.retriever_config["chunks"],
            doc_token_limit=self.retriever_config.get("doc_token_limit", 50000),
            model_id=self.model_id,
            model_user_id=self.model_user_id,
            user_api_key=self.agent_config["user_api_key"],
            agent_id=self.agent_id,
            decoded_token=self.decoded_token,
            request_id=self.request_id or self.data.get("request_id"),
        )

        def _legacy_classic():
            return RetrieverCreator.create_retriever(
                self.retriever_config["retriever_name"], **retriever_kwargs
            )

        # Dispatcher routes each source to its configured retriever and merges
        # under one shared budget; the kill-switch falls back to the single
        # legacy retriever (PER_SOURCE_RETRIEVAL_ENABLED=False).
        return build_dispatcher(
            _legacy_classic,
            sources=per_source,
            conversation_id=getattr(self, "conversation_id", None),
            **retriever_kwargs,
        )

    def pre_fetch_docs(
        self, question: str, exposure: Optional[str] = None
    ) -> tuple[Optional[str], Optional[list]]:
        """Pre-fetch documents for template rendering before agent creation.

        ``exposure`` scopes pre-fetch to the matching source subset (D11); when
        None all active docs are retrieved (classic agents, unchanged).
        """
        if self.data.get("isNoneDoc", False) and not self.agent_id:
            logger.info("Pre-fetch skipped: isNoneDoc=True")
            return None, None
        if not self._has_active_docs():
            logger.info("Pre-fetch skipped: no active docs configured")
            return None, None
        if exposure is not None and not self._build_per_source_list(
            exposure=exposure
        ):
            logger.info("Pre-fetch skipped: no %s sources", exposure)
            return None, None
        if exposure is not None:
            source_ids = [entry["id"] for entry in self._build_per_source_list(exposure=exposure)]
        else:
            active_docs = self.source.get("active_docs")
            source_ids = [active_docs] if isinstance(active_docs, str) else list(active_docs)
        # A retrieval that raises searched nothing; record every source failed
        # unless the search returned and recorded its own outcome.
        self.search_outcome = SearchOutcome.of(source_ids, source_ids)
        try:
            retriever = self.create_retriever(exposure=exposure)
            logger.info(
                f"Pre-fetching docs with chunks={retriever.chunks}, doc_token_limit={retriever.doc_token_limit}"
            )
            docs = retriever.search(question)
            self.search_outcome = search_outcome_of(retriever, source_ids)
            logger.info(f"Pre-fetch retrieved {len(docs) if docs else 0} documents")

            if not docs:
                logger.info("Pre-fetch: No documents returned from search")
                return None, None
            self.retrieved_docs = docs

            docs_together = format_docs_for_prompt(docs)

            logger.info(f"Pre-fetch docs_together size: {len(docs_together)} chars")

            return docs_together, docs
        except Exception as e:
            logger.error(f"Failed to pre-fetch docs: {str(e)}", exc_info=True)
            return None, None

    def pre_fetch_tools(self) -> Optional[Dict[str, Any]]:
        """Pre-fetch tool data for template rendering before agent creation.

        Runs the actions the prompt template names on the toolset the agent
        run gets, so a teammate or public-link user renders the owner's
        prompt with the owner's tools, never their own.

        Returns:
            Action results keyed by tool name and tool id, or None when
            nothing was fetched.
        """
        if not settings.ENABLE_TOOL_PREFETCH:
            logger.info(
                "Tool pre-fetching disabled globally via ENABLE_TOOL_PREFETCH setting"
            )
            return None

        if self.data.get("disable_tool_prefetch", False):
            logger.info("Tool pre-fetching disabled for this request")
            return None

        required_tool_actions = self._get_required_tool_actions()
        filtering_enabled = required_tool_actions is not None

        try:
            user_id = self.initial_user_id or "local"
            outside_caller = bool(
                self.agent_config.get("external_api_caller") or self.agent_config.get("public_link_caller")
            )
            # The same toolset the run gets: an agent's own tools (resolved as
            # its owner, or the editor who attached them), else the caller's
            # tools plus defaults. Explicit rows first, so they claim names.
            run_tools = [
                tool for tool in self._run_tool_executor().get_tools().values()
                if isinstance(tool, dict) and not tool.get("client_side")
            ]
            tool_docs = sorted(run_tools, key=lambda tool: bool(tool.get("default")))
            if not tool_docs:
                return None

            tools_data = {}

            for tool_doc in tool_docs:
                tool_name = tool_doc.get("name")
                tool_id = str(tool_doc.get("_id") or tool_doc.get("id"))
                is_default = bool(tool_doc.get("default"))

                if filtering_enabled:
                    required_actions_by_name = required_tool_actions.get(
                        tool_name, set()
                    )
                    required_actions_by_id = required_tool_actions.get(tool_id, set())

                    required_actions = required_actions_by_name | required_actions_by_id

                    if not required_actions:
                        continue
                else:
                    # No template names a default tool, so running its
                    # actions blind would only inject noise.
                    if is_default:
                        continue
                    required_actions = None

                owner = tool_doc.get("user_id")
                if owner and (owner != user_id or outside_caller):
                    # Someone else's tool (a widget or API run carries the
                    # owner's id but isn't the owner): pre-fetch asks nobody,
                    # so only what the run would do without asking.
                    required_actions = self._unasked_actions(tool_doc, required_actions)
                    if not required_actions:
                        continue

                tool_data = self._fetch_tool_data(tool_doc, required_actions)
                if tool_data:
                    # Explicit rows claim the name key; a default tool takes
                    # it only when no explicit row of the same name exists
                    # (explicit rows are processed first).
                    if not is_default:
                        tools_data[tool_name] = tool_data
                    else:
                        tools_data.setdefault(tool_name, tool_data)
                    tools_data[tool_id] = tool_data

            return tools_data if tools_data else None
        except Exception as e:
            logger.warning(f"Failed to pre-fetch tools: {type(e).__name__}")
            return None

    @staticmethod
    def _unasked_actions(
        tool_doc: Dict[str, Any], required_actions: Optional[Set[Optional[str]]]
    ) -> Set[Optional[str]]:
        """The required actions of someone else's tool that run without asking.

        A tool on someone else's connected account runs on their account or
        needs the caller's own connection, a tool that decides approval per
        call (a remote device, the code executor) can't be judged from its
        stored flags, an approval-gated action waits for a person, and a
        write with the owner's credentials needs the owner's say-so;
        pre-fetch has none of these, so all are left out.

        Args:
            tool_doc: The tool row, owned by someone other than the caller.
            required_actions: Action names the template needs; None, or a set
                holding None, means all of them.

        Returns:
            The action names to run, empty when there are none.
        """
        from docsgpt.connectors.permissions import owner_credential_writes, tool_actions

        if tool_doc.get("connection_id") or tool_doc.get("name") in _LIVE_APPROVAL_TOOLS:
            return set()
        owner_writes = set(owner_credential_writes(tool_doc))
        unasked = {
            action.get("name") for action in tool_actions(tool_doc)
            if action.get("name") and action.get("active", True) and not action.get("require_approval")
            and action.get("name") not in owner_writes
        }
        if required_actions is None or None in required_actions:
            return unasked
        return {name for name in required_actions if name in unasked}

    def _run_tool_executor(self):
        """A ``ToolExecutor`` resolving the toolset this turn's agent run gets.

        Returns:
            ToolExecutor: Built with the run's key, user and agent.
        """
        from docsgpt.agents.tool_executor import ToolExecutor

        user = self.decoded_token.get("sub") if self.decoded_token else None
        executor = ToolExecutor(
            user_api_key=self.agent_config.get("user_api_key"),
            user=user,
            decoded_token=self.decoded_token,
            agent_id=self.agent_id,
        )
        # In-chat tools come from the chat's workspace (read by ToolExecutor).
        executor.workspace_team_id = getattr(self, "workspace_team_id", None)
        return executor

    def _local_timezone(self) -> Optional[str]:
        """The time zone the request names (``timezone``), or None for UTC.

        The web app sends the browser's zone; it fills ``{{ system.local_date }}``,
        ``{{ system.local_time }}`` and ``{{ system.timezone }}``. A request with
        none, or with a name that is no known zone, gets UTC and still runs.

        Returns:
            The zone's IANA name, or None.
        """
        return local_zone_name((self.data or {}).get("timezone"))

    def _enabled_tool_names(self) -> Optional[set]:
        """Resolve the tool names enabled for this turn, for ``tools.enabled`` gating.

        Mirrors the executor the agent will use (same user/agent context), so an
        agent yields its configured tools and an agentless chat yields user tools
        plus defaults. Returns None on failure so the prompt gate fails open
        (keeps the section) rather than hiding guidance when resolution breaks.
        """
        try:
            tool_executor = self._run_tool_executor()
            client_tools = self.data.get("client_tools")
            if client_tools:
                tool_executor.client_tools = client_tools
            return tool_executor.get_enabled_tool_names()
        except Exception:
            logger.warning("Failed to resolve enabled tool names for prompt gating")
            return None

    def _fetch_tool_data(
        self,
        tool_doc: Dict[str, Any],
        required_actions: Optional[Set[Optional[str]]],
    ) -> Optional[Dict[str, Any]]:
        """Fetch and execute tool actions with saved parameters"""
        try:
            from docsgpt.agents.tools.tool_manager import ToolManager

            tool_name = tool_doc.get("name")
            tool_config = tool_doc.get("config", {}).copy()
            tool_config["tool_id"] = str(tool_doc["_id"])

            tool_manager = ToolManager(config={tool_name: tool_config})
            user_id = self.initial_user_id or "local"
            tool = tool_manager.load_tool(tool_name, tool_config, user_id=user_id)

            if not tool:
                logger.debug(f"Tool '{tool_name}' failed to load")
                return None

            tool_actions = tool.get_actions_metadata()
            if not tool_actions:
                logger.debug(f"Tool '{tool_name}' has no actions")
                return None

            saved_actions = tool_doc.get("actions", [])

            include_all_actions = required_actions is None or (
                required_actions and None in required_actions
            )
            allowed_actions: Set[str] = (
                {action for action in required_actions if isinstance(action, str)}
                if required_actions
                else set()
            )

            action_results = {}
            for action_meta in tool_actions:
                action_name = action_meta.get("name")
                if action_name is None:
                    continue
                if (
                    not include_all_actions
                    and allowed_actions
                    and action_name not in allowed_actions
                ):
                    continue

                try:
                    saved_action = None
                    for sa in saved_actions:
                        if sa.get("name") == action_name:
                            saved_action = sa
                            break

                    action_params = action_meta.get("parameters", {})
                    properties = action_params.get("properties", {})

                    kwargs = {}
                    for param_name, param_spec in properties.items():
                        if saved_action:
                            saved_props = saved_action.get("parameters", {}).get(
                                "properties", {}
                            )
                            if param_name in saved_props:
                                param_value = saved_props[param_name].get("value")
                                if param_value is not None:
                                    kwargs[param_name] = param_value
                                    continue

                        if param_name in tool_config:
                            kwargs[param_name] = tool_config[param_name]
                        elif "default" in param_spec:
                            kwargs[param_name] = param_spec["default"]

                    result = tool.execute_action(action_name, **kwargs)
                    action_results[action_name] = result
                except Exception as e:
                    logger.debug(
                        f"Action '{action_name}' execution failed: {type(e).__name__}"
                    )
                    continue

            return action_results if action_results else None

        except Exception as e:
            logger.debug(f"Tool pre-fetch failed for '{tool_name}': {type(e).__name__}")
            return None

    def _get_prompt_content(self) -> Optional[str]:
        """Retrieve and cache the raw prompt content for the current agent configuration."""
        if self._prompt_content is not None:
            return self._prompt_content
        if not isinstance(self.agent_config, dict):
            return None
        # PG ``agents.prompt_id`` is NULL for agents that never chose a
        # prompt; ``agent_prompt_id`` reads that as the default preset, with
        # the agentic swap applied.
        prompt_id = agent_prompt_id(self.agent_config.get("prompt_id"), self.agent_config.get("agent_type"))
        try:
            content = get_prompt(prompt_id, self.prompts_collection)
            self._prompt_content, self._persona = resolve_prompt_skeleton(
                content, prompt_id, self.agent_config.get("agent_type")
            )
        except ValueError as e:
            logger.debug(f"Invalid prompt ID '{prompt_id}': {str(e)}")
            self._prompt_content = None
        except Exception as e:
            logger.debug(f"Failed to fetch prompt '{prompt_id}': {type(e).__name__}")
            self._prompt_content = None
        return self._prompt_content

    def _get_required_tool_actions(self) -> Optional[Dict[str, Set[Optional[str]]]]:
        """Determine which tool actions are referenced in the prompt template"""
        if self._required_tool_actions is not None:
            return self._required_tool_actions

        prompt_content = self._get_prompt_content()
        if prompt_content is None:
            return None

        if "{{" not in prompt_content or "}}" not in prompt_content:
            self._required_tool_actions = {}
            return self._required_tool_actions

        try:
            from docsgpt.templates.template_engine import TemplateEngine

            template_engine = TemplateEngine()
            usages = template_engine.extract_tool_usages(prompt_content)
            self._required_tool_actions = usages
            return self._required_tool_actions
        except Exception as e:
            logger.debug(f"Failed to extract tool usages: {type(e).__name__}")
            self._required_tool_actions = {}
            return self._required_tool_actions

    def _resume_output_format(self, agent_config: Dict[str, Any]) -> Tuple[Optional[Dict], bool, bool]:
        """Pick the structured-output settings for a resumed turn.

        The resuming request decides when it says anything, as on a fresh
        turn: its ``json_schema`` (with its ``strict`` flag) replaces the
        paused schema, and ``json_object`` drops any schema. A request that
        sends no ``response_format`` keeps the paused schema and strictness,
        since that schema may be the agent's own configured one.

        Args:
            agent_config: The ``agent_config`` saved with the paused state.

        Returns:
            ``(json_schema, json_schema_strict, json_object)`` for the agent.
        """
        json_schema = agent_config.get("json_schema")
        json_schema_strict = agent_config.get("json_schema_strict")
        request_schema = self.data.get("json_schema")
        if request_schema is not None:
            json_schema = request_schema
            json_schema_strict = self.data.get("json_schema_strict")
        json_object = bool(self.data.get("json_object"))
        if json_object:
            json_schema = None
        strict = True if json_schema_strict is None else bool(json_schema_strict)
        return json_schema, strict, json_object

    @staticmethod
    def _resume_claim_for(state: dict | None) -> tuple[str, str] | None:
        """Identify the exact attempt that owns a paused turn."""
        if state and state.get("resumed_at"):
            return state["id"], state["resumed_at"]
        return None

    def release_resume_claim(self, conversation_id: str | None) -> None:
        """Return an unstarted turn for retry without masking the original failure."""
        from docsgpt.api.answer.services.continuation_service import ContinuationService

        if not self.resume_claim or not conversation_id:
            return
        try:
            user = self.initial_user_id or (self.decoded_token or {}).get("sub")
            ContinuationService().release_claim(str(conversation_id), user, self.resume_claim)
        except Exception:
            logger.warning("Failed to release a resume claim", exc_info=True)
        self.resume_claim = None

    def resume_from_tool_actions(
        self,
        tool_actions: list,
        conversation_id: str,
        claimed_state: Optional[Dict[str, Any]] = None,
        extra_attachment_ids: Optional[List[str]] = None,
    ) -> tuple:
        """Resume a paused agent from saved continuation state.

        Keep the claim on success for the stream to accept. On setup
        failure, return the same pause with its original deadline.

        Args:
            tool_actions: Client-provided actions (approvals / results).
            conversation_id: The conversation being resumed.
            claimed_state: The state the caller already claimed, if any.
            extra_attachment_ids: The resume request's attachment ids. Those
                the paused turn does not have join it after its own files,
                so their ``F`` refs follow the saved ones.

        Returns:
            Tuple of (agent, messages, tools_dict, pending_tool_calls,
            tool_actions, reasoning_content). ``reasoning_content`` is
            the reasoning text emitted before the pause; round-tripping
            it back to the model is required by DeepSeek's thinking
            mode and ignored elsewhere.
        """
        from docsgpt.api.answer.services.continuation_service import ResumeModelUnavailableError
        from docsgpt.llm.llm_creator import ModelNotAvailableError

        # /v1 can claim the pause before the caller and workspace checks.
        self.resume_claim = self._resume_claim_for(claimed_state)
        try:
            return self._prepare_resume(tool_actions, conversation_id, claimed_state, extra_attachment_ids)
        except Exception as exc:
            self.release_resume_claim(conversation_id)
            if isinstance(exc, ModelNotAvailableError):
                raise ResumeModelUnavailableError() from exc
            raise

    @_traced_setup
    def _prepare_resume(
        self,
        tool_actions: list,
        conversation_id: str,
        claimed_state: dict | None,
        extra_attachment_ids: list[str] | None,
    ) -> tuple:
        """Authorize the caller and rebuild the paused agent before the stream starts."""
        from docsgpt.api.answer.services.continuation_service import (
            NOT_PENDING_MESSAGE,
            ContinuationNotPendingError,
            ContinuationService,
            InvalidToolActionsError,
            answered_call_ids,
            checkpoints_decisions,
            question_action_problem,
        )
        from docsgpt.agents.agent_creator import AgentCreator
        from docsgpt.agents.tool_decisions import ToolDecider
        from docsgpt.agents.tool_executor import ToolExecutor
        from docsgpt.api.pat.tokens import is_pat
        from docsgpt.llm.handlers.handler_creator import LLMHandlerCreator
        from docsgpt.llm.llm_creator import LLMCreator

        # Who is resuming, classified from this request alone: the saved state
        # says who paused the turn, but anyone holding the agent's key (a
        # widget key is public) can send the tool actions that resume it.
        request_key = self.data.get("api_key")
        original_token = self.decoded_token
        key_agent = None
        if request_key:
            with db_readonly() as conn:
                key_agent = AgentsRepository(conn).find_by_key(request_key)
                # The key pauses while its owner is deactivated.
                refuse_if_owner_deactivated(conn, key_agent)
        key_owner = (
            (key_agent.get("user_id") or key_agent.get("user")) if key_agent else None
        )
        request_external = bool(getattr(self, "external_caller", False)) or (
            bool(request_key) and is_external_api_caller(self.data, original_token, key_owner)
        )
        request_public_link = False
        named_agent = self.data.get("agent_id")
        if named_agent and not request_key:
            try:
                self._get_agent_key(str(named_agent), self.initial_user_id)
            except AgentPausedError:
                raise
            except Exception as exc:
                raise ValueError("This conversation can't be resumed with that agent") from exc
            request_public_link = bool(getattr(self, "public_link_usage", False))

        # api_key-in-body auth carries no JWT, so initial_user_id is None — but
        # the state was saved under the agent owner. Resolve the owner so the
        # lookup / mark_resuming / delete_state key on the same id. (No-op for
        # v1, which already passes an owner-scoped decoded_token.)
        if self.initial_user_id is None and key_owner:
            self.initial_user_id = key_owner
            self.decoded_token = {"sub": key_owner}
        self._load_share_link()
        self._refuse_other_key_conversation(
            key_owner, (key_agent.get("id") or key_agent.get("_id")) if key_agent else None
        )

        # A team chat carries on only for someone still in its team; its
        # in-chat tools stay the team's.
        self.workspace_team_id = self._resume_workspace(conversation_id)

        cont_service = ContinuationService()
        deadlines = [a["expires_at"] for a in tool_actions if isinstance(a, dict) and "expires_at" in a]
        if deadlines and any(value != deadlines[0] for value in deadlines):
            raise ContinuationNotPendingError(NOT_PENDING_MESSAGE)
        state = claimed_state
        if not state:
            state = cont_service.claim_state(
                conversation_id, self.initial_user_id, call_ids=answered_call_ids(tool_actions),
                expires_at=deadlines[0] if deadlines else None,
            )
            self.resume_claim = self._resume_claim_for(state)
        if not state:
            # Decided already, moved past by a new turn, or expired.
            raise ContinuationNotPendingError(NOT_PENDING_MESSAGE)

        # The decisions were made when the pause was taken for them.
        decided_at = datetime.datetime.now(datetime.timezone.utc)

        # A request that names an agent (by key or id) resumes only that
        # agent's turn; the claim goes back so its rightful caller can resume.
        saved_agent = str((state.get("agent_config") or {}).get("agent_id") or "").lower()
        targets = []
        if request_key:
            targets.append(str((key_agent or {}).get("id") or (key_agent or {}).get("_id") or ""))
        if named_agent:
            targets.append(str(named_agent))
        if any(target.lower() != saved_agent or not target for target in targets):
            raise ValueError("This conversation belongs to a different agent")

        # A turn an outside caller (key or link) paused stays paused while the
        # agent's owner is deactivated; the claim goes back for later.
        saved_config = state.get("agent_config") or {}
        if saved_agent and (
            saved_config.get("public_link_caller") or saved_config.get("external_api_caller")
        ):
            with db_readonly() as conn:
                refuse_if_owner_deactivated(conn, AgentsRepository(conn).get_by_id(saved_agent))

        # The actions must answer the calls this pause waits on. A stale tab
        # deciding a call its pause no longer has would otherwise resolve the
        # pause that is waiting now, every call in it denied for want of an
        # answer; the claim goes back untouched instead.
        waiting = {
            str(call.get("call_id"))
            for call in state.get("pending_tool_calls") or []
            if isinstance(call, dict)
        }
        if any(call_id not in waiting for call_id in answered_call_ids(tool_actions)):
            raise ContinuationNotPendingError(NOT_PENDING_MESSAGE)
        # Questions take an answer (or skipping them), approvals a decision,
        # client calls a result; a mixed-up action is refused before anything runs.
        # A /v1 client can only answer with a tool message, so its result for an
        # approval call goes through and the resumed turn denies the call.
        problem = question_action_problem(
            state.get("pending_tool_calls"), tool_actions, result_denies_approval=self._is_v1_request()
        )
        if problem:
            raise InvalidToolActionsError(problem)

        messages = state["messages"]
        pending_tool_calls = state["pending_tool_calls"]
        tools_dict = state["tools_dict"]
        tool_schemas = state.get("tool_schemas", [])
        agent_config = state["agent_config"]

        model_id = agent_config.get("model_id")
        # BYOM scope captured at initial dispatch. None for built-ins or
        # caller-owned BYOM where decoded_token['sub'] is already the
        # right scope; non-None for shared-agent owner BYOM where the
        # caller's identity differs from the model owner's.
        model_user_id = agent_config.get("model_user_id")
        from docsgpt.agents.chat_pause import ChatResume, restore_tools
        from docsgpt.api.user.resource_access import run_reader

        def authorize() -> dict:
            return self._authorize_resume(conversation_id, agent_config)

        # A saved row (including one written before chat_pause) carries the
        # conversation id. Use the current agent key, never a serialized one.
        try:
            live = authorize() if state.get("conversation_id") or "chat_pause" in agent_config else {}
        except AgentPausedError:
            raise
        except Exception as exc:
            raise ValueError("Conversation not found or unauthorized") from exc
        user_api_key = live.get("key")
        agent_id = agent_config.get("agent_id")
        prompt = agent_config.get("prompt", "")
        json_schema, json_schema_strict, json_object = self._resume_output_format(agent_config)
        retriever_config = agent_config.get("retriever_config")

        # Use the authorized owner's account on older pauses that predate an explicit scope.
        # The saved provider is only a hint. Rebuild internal search with the same live model.
        model_user_id = model_user_id or live.get("user_id")
        if not model_user_id and self.workspace_team_id:
            model_user_id = principal_id(self.workspace_team_id)
        llm_name = resolve_dispatch_provider(
            agent_config.get("llm_name"), model_id, user_id=model_user_id or self.initial_user_id,
        )
        system_api_key = get_api_key_for_provider(llm_name)
        credentials = {
            "model_id": model_id, "model_user_id": model_user_id, "llm_name": llm_name,
            "api_key": system_api_key, "user_api_key": user_api_key, "decoded_token": self.decoded_token,
        }
        if retriever_config:
            retriever_config = {**retriever_config, **credentials}
        backup_models = [m for m in agent_config.get("backup_models") or [] if isinstance(m, str)]
        llm = LLMCreator.create_llm(
            llm_name,
            api_key=system_api_key,
            user_api_key=user_api_key,
            decoded_token=self.decoded_token,
            model_id=model_id,
            agent_id=agent_id,
            model_user_id=model_user_id,
            backup_models=backup_models or None,
        )
        importer = getattr(llm, "import_responses_state", None)
        if callable(importer):
            importer(agent_config.get("responses_state"))
        llm_handler = LLMHandlerCreator.create_handler(llm_name or "default")
        # Outside if either who paused the turn or who resumes it is.
        resume_external = bool(agent_config.get("external_api_caller")) or request_external
        resume_public_link = bool(agent_config.get("public_link_caller")) or request_public_link
        tool_executor = ToolExecutor(
            user_api_key=user_api_key,
            user=self.initial_user_id,
            decoded_token=self.decoded_token,
            agent_id=agent_id,
            external_caller=resume_external,
            public_link_caller=resume_public_link,
            api_write_allowlist=agent_config.get("api_write_allowlist"),
        )
        tool_executor.conversation_id = conversation_id
        # Who decided this pause's approvals: the person sending the request,
        # or the agent's key when it came from outside (a widget, API or /v1
        # client), never the owner it runs as.
        tool_executor.tool_decider = ToolDecider.for_resume(
            by_api_key=request_external,
            user_id=(original_token.get("sub") if isinstance(original_token, dict) else None)
            or self.initial_user_id,
            at=decided_at,
            # A personal access token decides as its person, and the audit says it was the token.
            token_id=original_token.get("pat_id") if is_pat(original_token) else None,
        )
        # In-chat tools come from the chat's workspace (read by ToolExecutor).
        tool_executor.workspace_team_id = getattr(self, "workspace_team_id", None)
        resumer = original_token.get("sub") if isinstance(original_token, dict) else None
        self._run_reader = "" if request_key else (resumer or "")
        tool_executor.chat_resume = ChatResume(state, authorize)
        if live:
            allowed = AgentConfig.parse(live.get("config")).api_write_allowlist
            tool_executor.api_write_allowlist.intersection_update(allowed)
        with run_reader(self._run_reader):
            tools_dict = restore_tools(tool_executor, tools_dict, credentials)
        apply_resume_caller_rules(
            tools_dict, outside_caller=resume_external, public_link_caller=resume_public_link,
        )
        # A turn that offered questions still does after its resume when the
        # resuming client draws forms too; one that asked already can't again.
        if offered_questions(agent_config.get("questions")):
            tool_executor.offers_questions = self._client_draws_forms()
        tool_executor.questions_asked = bool(agent_config.get("questions_asked")) or any(
            is_awaiting_answer(call) for call in pending_tool_calls or []
        )
        # The script calls the paused turn made still count against its allowance.
        saved_script_calls = agent_config.get("script_calls")
        if isinstance(saved_script_calls, int) and not isinstance(saved_script_calls, bool) and saved_script_calls > 0:
            tool_executor.script_calls = saved_script_calls
        # So do its searches, against the turn's search limit.
        saved_search_calls = agent_config.get("search_calls")
        if isinstance(saved_search_calls, int) and not isinstance(saved_search_calls, bool) and saved_search_calls > 0:
            tool_executor.search_calls = saved_search_calls
        # Restore client tools so they stay available for subsequent LLM calls
        saved_client_tools = state.get("client_tools")
        if saved_client_tools:
            tool_executor.client_tools = saved_client_tools
            # Re-merge into tools_dict (they may have been stripped during serialization)
            tool_executor.merge_client_tools(tools_dict, saved_client_tools)

        agent_type = agent_config.get("agent_type", "ClassicAgent")
        # Map class names back to agent creator keys
        type_map = {
            "ClassicAgent": "classic",
            "AgenticAgent": "agentic",
            "ResearchAgent": "research",
            "WorkflowAgent": "workflow",
        }
        agent_key = type_map.get(agent_type, "classic")

        agent_kwargs = {
            "endpoint": "stream",
            "llm_name": llm_name,
            "model_id": model_id,
            "model_user_id": model_user_id,
            "api_key": system_api_key,
            "agent_id": agent_id,
            "user_api_key": user_api_key,
            "prompt": prompt,
            "chat_history": [],
            "decoded_token": self.decoded_token,
            "json_schema": json_schema,
            "json_schema_strict": json_schema_strict,
            "json_object": json_object,
            # The resuming request's own sampling and tool-call controls
            # (``tool_choice``, ``max_tokens``, ...), never the paused ones:
            # each OpenAI-style request states its params in full, and a
            # client forces a final answer by resuming with
            # ``tool_choice: "none"``.
            "llm_params": self.data.get("llm_params") or {},
            "llm": llm,
            "llm_handler": llm_handler,
            "tool_executor": tool_executor,
            "is_v1": getattr(self, "trace_source", None) == "v1",
        }

        # Restore the search-tool config on resume. Classic agents carry one
        # only when they had ``agentic_tool`` sources; a default classic agent
        # serializes an empty config (falsy), so its behavior is unchanged.
        if retriever_config and agent_key in ("classic", "agentic", "research"):
            agent_kwargs["retriever_config"] = retriever_config

        # The paused turn's sources, so the resumed one lists them too and a
        # later search hit continues their ``[n]`` numbering.
        saved_docs = agent_config.get("retrieved_docs")
        if saved_docs:
            agent_kwargs["retrieved_docs"] = saved_docs

        # A resumed turn is still the same turn: rebuild it with the guardrails
        # config captured at pause, floor already applied.
        saved_guardrails = agent_config.get("guardrails")
        resumed_config: Dict[str, Any] = {}
        if saved_guardrails:
            resumed_config["guardrails"] = saved_guardrails
        # And with the agent's own tool script choice, so an agent that turned scripts off isn't offered them.
        if isinstance(agent_config.get("tool_script"), dict):
            resumed_config["tool_script"] = agent_config["tool_script"]
        # And with its own tool round cap, turn deadline and search limit (read leniently on the agent).
        saved_limits = agent_config.get("loop_limits")
        if isinstance(saved_limits, dict):
            for key in ("max_tool_rounds", "turn_deadline_seconds", "max_search_calls"):
                if key in saved_limits:
                    resumed_config[key] = saved_limits[key]
        if resumed_config:
            agent_kwargs["agent_config"] = resumed_config
        # And with the context limit it paused under.
        agent_kwargs["context_window_limit"] = agent_config.get("context_window_limit")
        agent_kwargs["request_id"] = agent_config.get("request_id")
        # The paused turn's files, so the resumed one can still hand them to
        # its tools (``run_code`` inputs by ``F`` ref) and list their refs.
        saved_files = agent_config.get("attachments")
        saved_listing = None
        file_kwargs: Optional[Dict[str, Any]] = None
        if isinstance(saved_files, dict):
            file_kwargs, saved_listing = self._resumed_attachment_kwargs(saved_files)
            agent_kwargs.update(file_kwargs)
        added_files = self._resume_added_attachments(saved_files, file_kwargs, extra_attachment_ids)
        if added_files and file_kwargs is None:
            # The paused turn had no files: the new ones are planned like a
            # chat turn's, in the mode the resume request asks for.
            agent_kwargs.update(
                {
                    "attachments": [],
                    "earlier_attachments": [],
                    "skipped_attachments": [],
                    "attachments_mode": self.attachments_mode(),
                    "attachment_planning": True,
                }
            )
        # Stamped on the turn's metadata, so the next turn may chain onto it.
        if agent_config.get("last_compression_at"):
            agent_kwargs["last_compression_at"] = agent_config["last_compression_at"]

        agent = AgentCreator.create_agent(agent_key, **agent_kwargs)
        agent.conversation_id = conversation_id
        agent.initial_user_id = self.initial_user_id
        agent.local_timezone = self._local_timezone()
        # The bound the turn began with; a state saved without one leaves the
        # handler to bound the point by the rows still being answered.
        agent.history_bound = agent_config.get("history_bound")
        agent.excluded_failed = agent_config.get("excluded_failed")
        agent.history_start = agent_config.get("history_start")
        agent.history_snapshot = agent_config.get("history_snapshot")
        agent.tools = tool_schemas
        agent = self._answers_read_by_caller(agent)
        if self.resume_claim and checkpoints_decisions(state):
            agent.accept_pause = functools.partial(cont_service.accept_decisions, *self.resume_claim)
        # The paused rounds' decisions, continued in the next round.
        self.decision_record.resume(agent_config.get("decisions"))
        agent.decision_record = self.decision_record
        if file_kwargs is not None or added_files:
            withheld = (saved_files.get("withheld") if file_kwargs is not None else None) or []
            added = {"added": added_files} if added_files else {}
            agent.resume_paused_attachments(saved_listing, withheld=withheld, **added)

        # Store config for the route layer
        self.model_id = model_id
        # Mirror ``model_user_id`` back onto the processor so the route
        # layer (StreamResource) reads the owner scope captured at
        # initial dispatch. Without this, ``processor.model_user_id``
        # stays at the __init__ default (None) and complete_stream
        # falls back to the caller's sub: the post-resume title-LLM
        # save misses the owner's BYOM layer, and any second tool
        # pause persists ``model_user_id=None`` — losing owner scope
        # for every subsequent resume of this conversation.
        self.model_user_id = model_user_id
        self.agent_id = agent_id
        self.agent_config["user_api_key"] = user_api_key
        self.conversation_id = conversation_id
        # Reused on resume so the same WAL row gets finalised and
        # request_id stays consistent across token_usage rows.
        self.reserved_message_id = agent_config.get("reserved_message_id")
        self.request_id = agent_config.get("request_id")
        # The turn's calls from its earlier approval rounds, kept on the message.
        self.prior_tool_calls = list(agent_config.get("prior_tool_calls") or [])
        prior_turn = agent_config.get("prior_turn")
        self.prior_turn = dict(prior_turn) if isinstance(prior_turn, dict) else {}
        # The paused turn's values: a resume request does not resend them.
        self.passthrough = stored_passthrough(agent_config.get("passthrough")) or stored_passthrough(
            self.data.get("passthrough")
        )

        reasoning_content = agent_config.get("reasoning_content", "")
        return (
            agent,
            messages,
            tools_dict,
            pending_tool_calls,
            tool_actions,
            reasoning_content,
        )

    def _resume_added_attachments(
        self,
        saved: Any,
        restored: Optional[Dict[str, Any]],
        request_ids: Any,
    ) -> List[Dict[str, Any]]:
        """The resume request's files that the paused turn does not have yet.

        Read as their owner, like the turn's own files, so an id the owner
        does not hold (or one deleted meanwhile) is skipped with a warning
        and never fails the resume. Ids the paused turn already has are left
        out, so resending them adds nothing.

        Args:
            saved: The ``attachments`` entry of the paused state (None when
                the turn had no files).
            restored: What ``_resumed_attachment_kwargs`` restored from it,
                or None.
            request_ids: The resume request's attachment ids.

        Returns:
            The new rows, in the request's order. None are added when the
            paused turn's own files could not be restored: ``F`` refs are
            positions, so a new file would take a ref the paused turn gave
            another one.
        """
        if not isinstance(request_ids, (list, tuple)):
            return []
        saved = saved if isinstance(saved, dict) else {}
        saved_ids = {str(i) for key in ("current", "earlier") for i in saved.get(key) or [] if i}
        new_ids = [i for i in dict.fromkeys(str(i) for i in request_ids if i) if i not in saved_ids]
        if not new_ids:
            return []
        if saved_ids and not (restored and (restored.get("attachments") or restored.get("earlier_attachments"))):
            logger.warning(
                "The paused turn's files could not be restored; resuming without the %d new attachment(s)",
                len(new_ids),
            )
            return []
        fetched = [row for row in self._get_attachments_content(new_ids, self.initial_user_id) if isinstance(row, dict)]
        # A row answers to its legacy id too, as ``get_any`` looks it up, so a
        # saved file resent by that id is found but not added again.
        found = {str(row[key]) for row in fetched for key in ("id", "_id", "legacy_mongo_id") if row.get(key)}
        rows = [row for row in fetched if _attachment_id(row) not in saved_ids]
        missing = [i for i in new_ids if i not in found]
        if missing:
            logger.warning(
                "Skipped %d of the resume's %d new attachment(s): not found for their owner",
                len(missing),
                len(new_ids),
            )
        return rows

    def _resumed_attachment_kwargs(self, saved: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[List[Dict]]]:
        """Agent kwargs for a paused turn's files, read again as their owner.

        Args:
            saved: The ``attachments`` entry of the paused state
                (``BaseAgent.paused_turn_state``).

        Returns:
            The agent kwargs (``attachments``, ``earlier_attachments``,
            ``skipped_attachments``, ``attachments_mode`` and
            ``attachment_planning``) and the paused turn's ``F`` ref listing.
            When the rows read back are not the saved ones (a file was
            deleted meanwhile), no files are restored: ``F`` refs are
            positions, and a gap would point a ref at another file. The
            resume itself never fails over it.
        """
        current_ids = [str(i) for i in saved.get("current") or [] if i]
        earlier_ids = [str(i) for i in saved.get("earlier") or [] if i]
        current = self._get_attachments_content(current_ids, self.initial_user_id) if current_ids else []
        earlier: List[Dict[str, Any]] = []
        if earlier_ids:
            try:
                earlier = self._fetch_attachment_rows(earlier_ids)
            except Exception as e:
                logger.error("Error loading the paused turn's earlier attachments: %s", bounded_error_text(e))
        restored_ids = [_attachment_id(row) for row in [*earlier, *current] if isinstance(row, dict)]
        if restored_ids != earlier_ids + current_ids:
            logger.warning(
                "The paused turn's files changed before its resume (%d of %d read back); resuming without them",
                len(restored_ids),
                len(earlier_ids) + len(current_ids),
            )
            current, earlier = [], []
            listing = None
        else:
            listing = saved.get("listing")
        mode = saved.get("mode")
        kwargs = {
            "attachments": current,
            "earlier_attachments": earlier,
            "skipped_attachments": [s for s in saved.get("skipped") or [] if isinstance(s, dict)],
            "attachments_mode": mode if isinstance(mode, str) else None,
            "attachment_planning": bool(saved.get("planning", True)),
        }
        return kwargs, listing if isinstance(listing, list) else None

    def create_agent(
        self,
        docs_together: Optional[str] = None,
        docs: Optional[list] = None,
        tools_data: Optional[Dict[str, Any]] = None,
        agentic_sources: Optional[list] = None,
    ):
        """Create and return the configured agent with rendered prompt.

        ``agentic_sources`` (D11) scopes the agentic search tool to the
        ``agentic_tool`` source subset; when None the tool exposes all of the
        agent's sources (today's behavior).
        """
        agent_type = self.agent_config["agent_type"]

        # _get_prompt_content handles the agentic preset swap and caching;
        # it returns None only when the prompt couldn't be fetched (unknown
        # or broken custom ids) — re-fetch strictly so the underlying error
        # surfaces to the caller.
        raw_prompt = self._get_prompt_content()
        if raw_prompt is None:
            raw_prompt = get_prompt(
                self.agent_config.get("prompt_id", "default"),
                self.prompts_collection,
            )
            self._prompt_content = raw_prompt

        # Allow API callers to override the system prompt when the agent
        # has opted in via allow_system_prompt_override.
        # An override replaces the rendered prompt wholesale, so it cannot have
        # interpolated documents no matter what the agent's own prompt says.
        override_used = bool(
            self.agent_config.get("allow_system_prompt_override", False)
            and self.data.get("system_prompt_override")
        )
        if override_used:
            rendered_prompt = self.data["system_prompt_override"]
        else:
            rendered_prompt = self.prompt_renderer.render_prompt(
                prompt_content=raw_prompt,
                user_id=self.initial_user_id,
                request_id=self.data.get("request_id"),
                passthrough_data=self.data.get("passthrough"),
                docs=docs,
                docs_together=docs_together,
                tools_data=tools_data,
                attachments=self.attachments,
                enabled_tools=self._enabled_tool_names(),
                persona=self._persona,
                artifact_parent={"conversation_id": self.conversation_id},
                sources_attached=self._has_active_docs(),
                local_timezone=self._local_timezone(),
            )

        # Use the user_id that resolved the model so owner-scoped BYOM
        # records dispatch correctly on shared-agent requests.
        model_user_id = getattr(self, "model_user_id", self.initial_user_id)
        provider = (
            get_provider_from_model_id(self.model_id, user_id=model_user_id)
            if self.model_id
            else settings.LLM_PROVIDER
        )
        system_api_key = get_api_key_for_provider(provider or settings.LLM_PROVIDER)

        # Create LLM and handler (dependency injection)
        from docsgpt.llm.llm_creator import LLMCreator
        from docsgpt.llm.handlers.handler_creator import LLMHandlerCreator
        from docsgpt.agents.tool_executor import ToolExecutor

        # Compute backup models: agent's configured models minus the active one.
        # PG agents may carry an explicit ``models: NULL`` (not absent), so
        # ``.get("models", [])`` isn't enough — coerce None → [].
        agent_models = self.agent_config.get("models") or []
        backup_models = [m for m in agent_models if m != self.model_id]

        llm = LLMCreator.create_llm(
            provider or settings.LLM_PROVIDER,
            api_key=system_api_key,
            user_api_key=self.agent_config["user_api_key"],
            decoded_token=self.decoded_token,
            model_id=self.model_id,
            agent_id=self.agent_id,
            backup_models=backup_models,
            # Owner-scope on shared-agent BYOM dispatch.
            model_user_id=model_user_id,
        )
        llm_handler = LLMHandlerCreator.create_handler(
            provider if provider else "default"
        )

        user = self.decoded_token.get("sub") if self.decoded_token else None
        tool_executor = ToolExecutor(
            user_api_key=self.agent_config["user_api_key"],
            user=user,
            decoded_token=self.decoded_token,
            agent_id=self.agent_id,
            external_caller=bool(self.agent_config.get("external_api_caller")),
            public_link_caller=bool(self.agent_config.get("public_link_caller")),
            api_write_allowlist=self.agent_config.get("api_write_allowlist"),
        )
        tool_executor.conversation_id = self.conversation_id
        # In-chat tools come from the chat's workspace (read by ToolExecutor).
        tool_executor.workspace_team_id = getattr(self, "workspace_team_id", None)
        # A chat agent can ask the user clarifying questions only when the
        # client draws them as forms (the web app); every other caller gets
        # the turn without ``ask_user``, as before questions existed.
        if str(agent_type or "").strip().lower() in QUESTION_AGENT_TYPES:
            tool_executor.offers_questions = self._client_draws_forms()
        # Pass client-side tools so they get merged in get_tools()
        client_tools = self.data.get("client_tools")
        if client_tools:
            tool_executor.client_tools = client_tools
        # A team agent's key, nobody to approve in the chat: with the agent's setting on ``ask`` a
        # gated call asks the team in Activity (the answer route saves it) instead of being refused.
        tool_executor.asks_for_approval = asks_team_for_approval(
            user,
            agent_type,
            self.agent_config.get("config"),
            client_tools=client_tools,
            offers_questions=tool_executor.offers_questions,
        )

        # OpenAI-style image_url content parts are only understood by the
        # OpenAI-family providers; drop multimodal content for others (Google,
        # Anthropic, ...) so a multimodal request degrades to text rather than
        # erroring upstream.
        from docsgpt.llm.openai import OpenAILLM

        request_multimodal = (
            self.data.get("multimodal_content")
            if isinstance(llm, OpenAILLM)
            else None
        )

        search_outcome = getattr(self, "search_outcome", None)
        agent_kwargs = {
            "endpoint": "stream",
            "llm_name": provider or settings.LLM_PROVIDER,
            "model_id": self.model_id,
            "model_user_id": self.model_user_id,
            "api_key": system_api_key,
            "agent_id": self.agent_id,
            "user_api_key": self.agent_config["user_api_key"],
            "prompt": rendered_prompt,
            # Tool search keeps the actions the agent's own template names listed.
            "prompt_template": None if override_used else raw_prompt,
            "chat_history": self.history,
            "retrieved_docs": self.retrieved_docs,
            "prompt_embeds_documents": (
                False if override_used else prompt_embeds_documents(raw_prompt)
            ),
            # An override is the caller's own text, so it never carries the
            # Citations section.
            "prompt_cites_sources": (
                False if override_used else prompt_requests_citations(raw_prompt)
            ),
            # Whether a pre-fetch searched a source, not whether sources are
            # attached: an agent that searches on demand had no search yet, and
            # "searched, nothing found" kept it from calling its search tool.
            "sources_were_searched": bool(search_outcome and search_outcome.searched),
            "search_outcome": search_outcome,
            "decoded_token": self.decoded_token,
            "attachments": self.attachments,
            "json_schema": self.agent_config.get("json_schema"),
            "json_schema_strict": self.agent_config.get("json_schema_strict", True),
            "json_object": self.agent_config.get("json_object", False),
            "llm_params": self.data.get("llm_params") or {},
            "multimodal_content": request_multimodal,
            "compressed_summary": self.compressed_summary,
            "last_compression_at": self.last_compression_at,
            "llm": llm,
            "llm_handler": llm_handler,
            "tool_executor": tool_executor,
            "agent_config": self.agent_config.get("config") or {},
            "request_id": self.request_id or self.data.get("request_id"),
            "is_v1": getattr(self, "trace_source", None) == "v1",
            # Chat turns budget their files against the window; earlier
            # turns' files are listed, never inlined again.
            "attachment_planning": True,
            "earlier_attachments": self.earlier_attachments,
            "skipped_attachments": self._request_skipped_files(),
            "attachments_mode": self.attachments_mode(),
        }

        # Wiki tool injection + authz: only for agent types that build a
        # tools_dict (classic/agentic/research), and only when a writable wiki
        # source is present for the principal (viewers get nothing).
        if agent_type in WIKI_AGENT_TYPES:
            wiki_config = self._build_wiki_config()
            if wiki_config:
                agent_kwargs["wiki_config"] = wiki_config

        # Type-specific kwargs
        # D11: agentic/research always carry a retriever_config; classic carries
        # one only when an ``agentic_tool`` subset is supplied, so a default
        # classic agent adds no internal_search tool.
        retriever_config = internal_search_config(
            agent_type,
            agentic_sources,
            self.all_sources,
            self.source,
            retriever_name=self.retriever_config.get("retriever_name", "classic"),
            chunks=self.retriever_config.get("chunks", 6),
            doc_token_limit=self.retriever_config.get("doc_token_limit", 50000),
            model_id=self.model_id,
            model_user_id=self.model_user_id,
            # Agent owner — internal_search resolves the agent's sources as
            # their owner so a team member running a shared agent can read
            # nested-source structure (the sources aren't theirs).
            source_owner_id=self.agent_config.get("user_id"),
            user_api_key=self.agent_config["user_api_key"],
            agent_id=self.agent_id,
            llm_name=provider or settings.LLM_PROVIDER,
            api_key=system_api_key,
            decoded_token=self.decoded_token,
            request_id=self.request_id or self.data.get("request_id"),
        )
        if retriever_config is not None:
            agent_kwargs["retriever_config"] = retriever_config

        elif agent_type == "workflow":
            workflow_config = self.agent_config.get("workflow")
            if isinstance(workflow_config, str):
                agent_kwargs["workflow_id"] = workflow_config
            elif isinstance(workflow_config, dict):
                agent_kwargs["workflow"] = workflow_config
                # Embedded-graph Preview run that names a saved workflow: run the
                # canvas graph but persist the run under the saved id so artifacts
                # parent to a real, ownership-checked ``workflow_runs`` row.
                saved_workflow_id = self.agent_config.get("workflow_id")
                if saved_workflow_id:
                    agent_kwargs["workflow_id"] = saved_workflow_id
            workflow_owner = self.agent_config.get("workflow_owner")
            if workflow_owner:
                agent_kwargs["workflow_owner"] = workflow_owner
            if getattr(self, "builder_preview", False) is True:
                agent_kwargs["show_prompt_detail"] = True
            # The bounded values: the run's state is stored with the run.
            if self.passthrough:
                agent_kwargs["passthrough"] = self.passthrough

        agent = AgentCreator.create_agent(agent_type, **agent_kwargs)

        agent.conversation_id = self.conversation_id
        agent.initial_user_id = self.initial_user_id
        # A workflow's steps render their prompts in the same zone.
        agent.local_timezone = self._local_timezone()
        agent.history_bound = getattr(self, "history_bound", None)
        agent.excluded_failed = getattr(self, "excluded_failed", None)
        agent.history_start = getattr(self, "history_start", None)
        agent.history_snapshot = getattr(self, "history_snapshot", None)
        agent.decision_record = self.decision_record
        # The stream reuses the payer and limits the setup gate resolved instead of resolving them again.
        agent.run_admission = getattr(self, "run_admission", None)

        return self._answers_read_by_caller(agent)

    def _answers_read_by_caller(self, agent: Any) -> Any:
        """Have ``agent`` answer with this request's caller as the run's reader.

        The run resolves its tools (and a workflow its nodes' refs) while the
        answer streams, after the request that built it returned, so each step
        of ``gen`` and ``gen_continuation`` runs as that reader
        (``resource_access.read_by``). Without a reader (the agent was not
        built through :meth:`build_agent` or a resume) nothing changes.

        Args:
            agent: The built agent.

        Returns:
            The same agent.
        """
        reader = getattr(self, "_run_reader", None)
        if reader is None:
            return agent
        from docsgpt.api.user.resource_access import read_by

        for name in ("gen", "gen_continuation"):
            method = getattr(agent, name, None)
            if callable(method):
                setattr(agent, name, functools.wraps(method)(
                    lambda *args, _method=method, **kwargs: read_by(reader, _method(*args, **kwargs))
                ))
        return agent

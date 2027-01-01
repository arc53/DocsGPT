"""Shared headless agent runner used by webhooks and scheduled runs."""

from __future__ import annotations

import logging
import uuid
from typing import Any, Callable, Dict, Iterable, List, Optional

from docsgpt import tracing
from docsgpt.agents.agent_creator import AgentCreator
from docsgpt.agents import unattended_approvals
from docsgpt.agents.unattended_approvals import asking_setting
from docsgpt.agents.cannot_complete import cannot_complete_reason, drop_cannot_complete_marker
from docsgpt.agents.prompt_tools import prompt_tool_values
from docsgpt.agents.search_scout import outcome_after, scout_documents, scouts
from docsgpt.agents.tool_executor import ToolExecutor
from docsgpt.api.answer.segments import merge_tool_calls, separated
from docsgpt.api.answer.services.prompt_renderer import (
    PromptRenderer,
    format_docs_for_prompt,
    prompt_embeds_documents,
    prompt_requests_citations,
    resolve_prompt_skeleton,
)
from docsgpt.api.answer.services.stream_processor import (
    AGENTIC_TOOL,
    WIKI_AGENT_TYPES,
    agent_prompt_id,
    authorized_agent_sources,
    authorized_prompt_id,
    get_prompt,
    internal_search_config,
    per_source_list,
    plan_source_use,
    source_for_docs,
    unattended_wiki_config,
)
from docsgpt.api.user.resource_access import run_reader
from docsgpt.connectors.attribution import client_sources
from docsgpt.core.run_budget import StreamCancelled, is_budget_exhausted
from docsgpt.decisions import record as decision_record
from docsgpt.llm.base import STREAM_INTERRUPTION_ERRORS
from docsgpt.llm.deadlines import interruptible
from docsgpt.guardrails.config import AgentConfig, context_window_limit_of, search_model_of
from docsgpt.quotas.agent_limits import AgentLimitExceededError, agent_limit_exceeded, has_agent_limit
from docsgpt.quotas.payer import billed_to, current_run_billing, published_access_payer
from docsgpt.quotas.run_limits import RunLimitReached, RunLimits, limits_stop
from docsgpt.quotas.service import NoPayerError, QuotaExceededError, QuotaService
from docsgpt.retriever.base import SearchOutcome, search_outcome_of
from docsgpt.retriever.dispatcher import build_dispatcher
from docsgpt.retriever.retriever_creator import RetrieverCreator
from docsgpt.storage.db.session import db_readonly
from docsgpt.storage.db.source_config import SourceConfig
from docsgpt.storage.db.source_record import configured_retriever
from docsgpt.templates.namespaces import local_zone_name
from docsgpt.tracing.schedule import finish_headless
from docsgpt.workspaces.principal import is_principal_id, principal_id, team_of_principal

logger = logging.getLogger(__name__)


def _resolve_owner(agent_config: Dict[str, Any]) -> Optional[str]:
    """The identity the run executes as: the agent's owner, whose sources, tools, prompt and model it uses.

    Not who pays for it: that is the run's ``payer`` (see ``run_agent_headless``).
    """
    return agent_config.get("user_id") or agent_config.get("user")


def _check_run_limits(agent_config: Dict[str, Any], payer: Optional[str], is_agent_run: bool) -> None:
    """Refuse a run that would start over a limit: the agent's own first, then the payer's allowance.

    Args:
        agent_config: The agent row (or an agentless config, which has no agent limit).
        payer: Who the run bills.
        is_agent_run: The run goes through an agent (the allowance's ``agent`` bucket).

    Raises:
        AgentLimitExceededError: The agent's 24-hour token or request limit is used up.
        QuotaExceededError: The payer's allowance is used up. On outside
            traffic (a webhook) it says only that the agent is paused.
    """
    if is_agent_run and has_agent_limit(agent_config):
        with db_readonly() as conn:
            hit = agent_limit_exceeded(conn, agent_config)
        if hit is not None:
            raise AgentLimitExceededError(hit)
    exceeded = QuotaService.check(payer, "agent" if is_agent_run else "direct")
    if exceeded is not None:
        billing = current_run_billing()
        raise QuotaExceededError(exceeded, outside=getattr(billing, "kind", None) == "published")


def _resolve_agent_id(agent_config: Dict[str, Any]) -> Optional[str]:
    raw = agent_config.get("id") or agent_config.get("_id")
    return str(raw) if raw else None


def _workflow_kwargs(agent_config: Dict[str, Any], owner: str) -> Dict[str, Any]:
    """Bind a workflow agent to its graph, mirroring ``StreamProcessor``.

    A ``WorkflowAgent`` built without one of these loads no graph and its
    entire run is a single "Failed to load workflow configuration." error, so
    a scheduled or webhook-fired workflow agent never does anything. The PG
    ``agents`` row stores a UUID under ``workflow_id``; the legacy Mongo shape
    used ``workflow``, which also carried an embedded graph.
    """
    kwargs: Dict[str, Any] = {"workflow_owner": owner}
    embedded = agent_config.get("workflow")
    if isinstance(embedded, dict):
        kwargs["workflow"] = embedded
        saved_id = agent_config.get("workflow_id")
        if saved_id:
            kwargs["workflow_id"] = str(saved_id)
        return kwargs
    wf_ref = agent_config.get("workflow_id") or embedded
    if wf_ref:
        kwargs["workflow_id"] = str(wf_ref)
    else:
        logger.warning(
            "Workflow agent %s has no workflow reference; the run will load no graph.",
            _resolve_agent_id(agent_config),
        )
    return kwargs


def _scheduled_cannot_complete(
    agent: Any, tool_executor: Any, agent_type: str, answer: str, last_round_start: int
) -> tuple[Optional[str], str]:
    """A scheduled run's report that it can't do its task, and its answer as stored.

    A ``report_cannot_complete`` call wins; a workflow's engine notes its
    nodes' reports on the agent. Only a model given no such tool is told to
    open its answer with the marker, so only its last round's text is read.
    """
    if agent_type == "workflow":
        noted = getattr(agent, "cannot_complete", None)
        return (noted if isinstance(noted, str) and noted else None), answer
    reported = getattr(tool_executor, "cannot_complete", None)
    if isinstance(reported, str) and reported:
        return reported, answer
    last_round = answer[last_round_start:]
    reason = cannot_complete_reason(last_round)
    if reason is None:
        return None, answer
    # Keep the paragraph break that set the last round off from the text before it.
    lead = last_round[: len(last_round) - len(last_round.lstrip())] if last_round_start else ""
    return reason, answer[:last_round_start] + lead + drop_cannot_complete_marker(last_round)


#: The run kind an ``endpoint`` records by default; any other endpoint names its own (``run_kind=``).
_ENDPOINT_RUN_KINDS = {"schedule": "schedule", "webhook": "published"}

#: ``team_id`` left out: the run's spend belongs to the agent's team (None for a personal agent).
_AGENT_TEAM: Any = object()


def run_agent_headless(
    agent_config: Dict[str, Any],
    query: str,
    *,
    retrieval_query: Optional[str] = None,
    tool_allowlist: Optional[Iterable[str]] = None,
    model_id_override: Optional[str] = None,
    endpoint: str = "headless",
    chat_history: Optional[List[Dict[str, Any]]] = None,
    compressed_summary: Optional[str] = None,
    excluded_failed: Optional[List[str]] = None,
    history_start: Optional[str] = None,
    conversation_id: Optional[str] = None,
    external_caller: bool = False,
    public_link_caller: bool = False,
    request_id: Optional[str] = None,
    trace_user_id: Optional[str] = None,
    message_id: Optional[str] = None,
    background: Any = None,
    on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    should_stop: Optional[Callable[[], bool]] = None,
    payer: Optional[str] = None,
    run_kind: Optional[str] = None,
    team_id: Any = _AGENT_TEAM,
    workflow_resume: Optional[Dict[str, Any]] = None,
    tool_resume: Optional[Dict[str, Any]] = None,
    run_scope_id: Optional[str] = None,
    local_timezone: Optional[str] = None,
) -> Dict[str, Any]:
    """Run an agent with no live client; returns a structured outcome dict.

    The run executes as the agent's owner (their sources, tools, prompt and
    model) and bills ``payer``, fixed here for the whole run: every model call
    in it (workflow steps, sub-agents, compression, guardrail and fallback
    calls) records the payer, and the run counts as one request. A schedule
    passes the person who set it, a continuation the person whose chat it
    carries on; None bills whoever pays for the agent's outside traffic
    (``published_access_payer``), as for a webhook. Before the run starts the
    agent's own limit is checked, then the payer's allowance; a refusal then
    raises. While it runs, each model call is checked against both again
    (``RunLimits``): once one is used up the run ends there and returns its
    partial answer and tool calls with ``error_type`` ``budget_exceeded``
    (the agent's limit) or ``payer_out_of_allowance`` (the payer's), and the
    message as ``error``, never as a time limit.

    ``query`` is the agent's input. Its sources are searched with
    ``retrieval_query`` when one is given -- a webhook passes its payload's
    human-written fields, as the whole payload makes a poor and costly search
    -- and with ``query`` otherwise.

    The run is recorded as one execution trace under ``endpoint`` as its
    source, and its decision-model entries go to ``metadata["decisions"]``.
    ``request_id`` links that trace to the caller's own record (the
    scheduler passes its run id, the webhook worker its task id); it is kept
    off the LLM's token-usage rows, whose request ids drive request counts.
    ``trace_user_id`` owns the trace when the run belongs to someone other
    than the agent's owner (a schedule a user set on a shared agent), so the
    trace is visible wherever that user sees the run; it defaults to the owner.
    The prompt of such a run prints no ``{{ tools... }}`` values: they would be
    the owner's. A continuation and the rest of a workflow run that waited in a
    chat edit a wiki as that user, any other run as the owner.
    ``external_caller`` (a schedule set through the API) and
    ``public_link_caller`` (a schedule a public-link user set) mark a run for
    someone who can't approve for the owner: writes on the owner's accounts
    and credentials then run only when the agent's API write allowlist has
    them, and wiki edits only when the wiki's owner allows outside edits (as
    for a webhook run).

    ``local_timezone`` is the IANA zone of the prompt's ``system.local_date``,
    ``system.local_time`` and ``system.timezone`` (a schedule passes its
    own); None, or a name that is no known zone, reads them in UTC.

    ``compressed_summary`` is the summary of a compressed conversation whose
    tail ``chat_history`` holds; it goes into the system prompt as in a chat turn.
    ``excluded_failed`` lists the turns of the conversation neither of them has;
    it is reported with the turn's stored response, which lacks them too.
    ``history_start`` says what ``chat_history`` starts with when that isn't the
    conversation's first turn (``compression.types.history_start``), reported likewise.

    A continuation turn passes ``message_id``, the id its message will be
    stored with (tool calls are journaled and files attached under it), and
    ``background``, its :class:`~docsgpt.background.context.BackgroundContext`:
    a slow call then becomes a background job and ``check_job`` is offered,
    as in a chat turn. Approval-gated tools stay denied either way.

    ``on_event`` sees each event the agent yields, as it yields it, so a
    continuation can stream the turn to the chat. ``should_stop`` is asked
    after each event; once it says yes the run ends, keeping what it has, and
    the outcome's ``stopped`` is True.

    A team principal is never a payer: a team agent's run with no person to
    bill (no ``payer`` given and no published-access payer) never starts.

    A workflow run that stops at an Ask a Person step is saved ``waiting``
    and ends here cleanly: the outcome's ``waiting`` holds the request it
    waits on (the ``person_request`` event's ``request``), None otherwise.
    ``workflow_resume`` (a workflow agent only) carries such a run on from
    its step instead of starting one (``person_requests.resume``). A builder
    preview keeps its original run model account. Explicit step models,
    tools and sources still belong to the workflow owner.

    A tool call that needs approval is refused (``tool_not_allowed``) unless
    its tool is on ``tool_allowlist``, or the agent's ``unattended_approvals``
    setting asks (a scheduled or webhook run of a classic or agentic agent,
    and the rest of such a run): the turn then stops at the call, the run is
    saved in ``agent_run_pauses`` and a ``tool`` request asks someone in
    Activity (``person_requests.tool_pause``). It ends here cleanly, as at an
    Ask a Person step: ``waiting`` holds the request. ``tool_resume`` carries
    such a run on once the request is settled (``person_requests.tool_resume``):
    ``{state, actions, deciders, denials}`` -- the saved pause, the decision
    for each paused call, who decided each, and the sentence the model reads
    for a call nobody approved in time. A run with no conversation scopes its
    tools' sandbox to the run (a new ``run_scope_id``); the pause keeps it and
    the rest passes it back as ``run_scope_id``, so the rest's code runs in
    the sandbox the run left.

    The run's usage rows record ``run_kind`` (by default ``schedule`` for the
    ``schedule`` endpoint and ``published`` for ``webhook``; a continuation
    passes its conversation's) and ``team_id``, the workspace the spend belongs
    to: the agent's team unless given (a continuation passes its
    conversation's; None is Personal).

    Raises:
        AgentLimitExceededError: If the agent's own 24-hour limit is used up.
        QuotaExceededError: If the payer's allowance is used up.
        NoPayerError: If nobody but a team principal could be billed.
        ModelNotAvailableError: The run's model or its original account is unavailable.
        TemplateRenderError: If the agent's prompt fails to render; the run
            then never starts, rather than sending the template's source. The
            rest of a paused turn (``tool_resume``) is not rendered, so never
            raises it.
    """
    payer = payer or published_access_payer(agent_config)
    if is_principal_id(payer) or (not payer and is_principal_id(_resolve_owner(agent_config))):
        raise NoPayerError(payer or _resolve_owner(agent_config))
    run_kind = run_kind or _ENDPOINT_RUN_KINDS.get(endpoint)
    if team_id is _AGENT_TEAM:
        team_id = team_of_principal(_resolve_owner(agent_config))
    # Each model call of the run is checked against these (an agent run counts in the agent bucket).
    limits = RunLimits.start(
        payer or _resolve_owner(agent_config),
        bucket="agent" if (agent_config.get("key") or _resolve_agent_id(agent_config)) else "direct",
        agent=agent_config,
        outside=run_kind == "published",
    )
    trace = tracing.start_trace(
        source=endpoint,
        request_id=request_id,
        user_id=trace_user_id or _resolve_owner(agent_config),
        agent_id=_resolve_agent_id(agent_config),
        conversation_id=conversation_id,
    )
    status = None
    billing = billed_to(payer, kind=run_kind, team_id=team_id, limits=limits)
    # Who reads the run: whoever set the schedule or carries on the chat (the payer); outside traffic is
    # read by nobody known. A team's item that reader can't use is left out of the run.
    reader = run_reader("" if run_kind == "published" else (payer or _resolve_owner(agent_config)))
    with tracing.activate(trace), decision_record.activate(decision_record.DecisionRecord()), billing, reader:
        try:
            outcome = _run_agent_headless(
                agent_config,
                query,
                retrieval_query=retrieval_query,
                tool_allowlist=tool_allowlist,
                model_id_override=model_id_override,
                endpoint=endpoint,
                chat_history=chat_history,
                compressed_summary=compressed_summary,
                excluded_failed=excluded_failed,
                history_start=history_start,
                conversation_id=conversation_id,
                external_caller=external_caller,
                public_link_caller=public_link_caller,
                message_id=message_id,
                background=background,
                request_id=request_id,
                on_event=on_event,
                should_stop=should_stop,
                payer=payer,
                workflow_resume=workflow_resume,
                tool_resume=tool_resume,
                run_kind=run_kind,
                team_id=team_id,
                trace_user_id=trace_user_id,
                run_scope_id=run_scope_id,
                local_timezone=local_timezone,
            )
            if outcome.get("error"):
                status = tracing.STATUS_ERROR
            elif outcome.get("waiting") is not None:
                # Stopped to wait for a person's answer: not over, so not ``ok`` (History reads it as waiting).
                status = tracing.STATUS_PAUSED
            elif outcome.get("stopped"):
                status = tracing.STATUS_CANCELLED
            elif outcome.get("cannot_complete"):
                # The scheduler treats this report as a failure even without an exception.
                status = tracing.STATUS_ERROR
            else:
                # A recovered attempt can still have an error span.
                status = tracing.STATUS_OK
            return outcome
        except BaseException:
            status = tracing.STATUS_ERROR
            raise
        finally:
            finish_headless(trace, status)


def _run_agent_headless(
    agent_config: Dict[str, Any],
    query: str,
    *,
    retrieval_query: Optional[str] = None,
    tool_allowlist: Optional[Iterable[str]] = None,
    model_id_override: Optional[str] = None,
    endpoint: str = "headless",
    chat_history: Optional[List[Dict[str, Any]]] = None,
    compressed_summary: Optional[str] = None,
    excluded_failed: Optional[List[str]] = None,
    history_start: Optional[str] = None,
    conversation_id: Optional[str] = None,
    external_caller: bool = False,
    public_link_caller: bool = False,
    message_id: Optional[str] = None,
    background: Any = None,
    request_id: Optional[str] = None,
    on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    should_stop: Optional[Callable[[], bool]] = None,
    payer: Optional[str] = None,
    workflow_resume: Optional[Dict[str, Any]] = None,
    tool_resume: Optional[Dict[str, Any]] = None,
    run_kind: Optional[str] = None,
    team_id: Optional[str] = None,
    trace_user_id: Optional[str] = None,
    run_scope_id: Optional[str] = None,
    local_timezone: Optional[str] = None,
) -> Dict[str, Any]:
    from docsgpt.core.model_utils import (
        get_api_key_for_provider,
        get_default_model_id,
        get_provider_from_model_id,
    )
    from docsgpt.llm.llm_creator import ModelNotAvailableError
    from docsgpt.utils import calculate_doc_token_budget

    # Read twice (the executor and a pause's run context), so a one-pass iterable is listed once.
    tool_allowlist = list(tool_allowlist or [])
    owner = _resolve_owner(agent_config)
    if not owner:
        raise ValueError("Agent config is missing user_id; cannot run headless.")
    # Runs as the owner; ``payer`` is billed (``billed_to`` around this run).
    decoded_token = {"sub": owner}
    # An agent run is agent traffic whether or not the agent has a key yet.
    is_agent_run = bool(agent_config.get("key") or _resolve_agent_id(agent_config))
    _check_run_limits(agent_config, payer or owner, is_agent_run)

    # A row's unset retriever is None, not missing: unset means classic.
    retriever_kind = agent_config.get("retriever") or "classic"
    # PG rows carry every column: an unset type is None, not missing.
    agent_type = (agent_config.get("agent_type") or "").strip() or "classic"
    # Every source a chat with this agent searches: the primary and the
    # extras, each owned or team-shared to the owner, else attached by an
    # editor who still qualifies, then its knowledge folders' sources.
    sources_row = dict(agent_config)
    sources_row["source_id"] = agent_config.get("source_id") or agent_config.get("source")
    primary, source_docs = None, []
    wiki_config: Optional[Dict[str, Any]] = None
    # A continuation and the rest of a workflow run that waited carry on what a person started, so
    # they edit a wiki only as that person may.
    carries_on = endpoint in ("continuation", "workflow_resume")
    wiki_user_id = (trace_user_id if carries_on else None) or owner
    if sources_row["source_id"] or sources_row.get("extra_source_ids") or sources_row.get("knowledge_folder_ids"):
        with db_readonly() as conn:
            primary, source_docs = authorized_agent_sources(conn, sources_row)
            if agent_type in WIKI_AGENT_TYPES and source_docs:
                try:
                    wiki_config = unattended_wiki_config(
                        conn,
                        [doc["id"] for doc in source_docs],
                        wiki_user_id,
                        endpoint=endpoint,
                        external_caller=external_caller,
                        public_link_caller=public_link_caller,
                    )
                except Exception:
                    logger.exception("Failed to resolve wiki tool config for a headless run")
    if primary:
        # The retriever the primary's config names (GraphRAG enable writes only that), else the agent's.
        retriever_kind = configured_retriever(primary.get("config")) or retriever_kind
    per_source = [
        {"id": str(doc["id"]), "retrieval": SourceConfig.parse(doc.get("config")).retrieval}
        for doc in source_docs
    ]
    source_active: Any = [entry["id"] for entry in per_source] or {}
    source = {"active_docs": source_active}
    # ``chunks=0`` switches retrieval off; only a missing value takes the default.
    raw_chunks = agent_config.get("chunks")
    chunks = 6 if raw_chunks in (None, "") else int(raw_chunks)
    # Runs as the owner: a prompt they can no longer use (revoked grant,
    # deleted) falls back to the default instead of rendering anyway.
    prompt_id = authorized_prompt_id(agent_config.get("prompt_id", "default"), owner, agent_config)
    user_api_key = agent_config.get("key")
    agent_id = _resolve_agent_id(agent_config)
    json_schema = agent_config.get("json_schema")
    # Agentic and research agents render the agentic preset, as in a chat.
    prompt_id = agent_prompt_id(prompt_id, agent_type)
    raw_prompt, persona = resolve_prompt_skeleton(
        get_prompt(prompt_id), prompt_id, agent_type
    )
    prompt = raw_prompt

    # A checkpoint's model and account are one selection. Don't substitute a new
    # agent or deployment default when rebuilding an incomplete selection.
    model_user_id = owner
    if (
        agent_type == "workflow"
        and workflow_resume is not None
        and workflow_resume["checkpoint"].get("model_user_id") is not None
    ):
        checkpoint = workflow_resume["checkpoint"]
        model_id = checkpoint.get("model_id")
        # Only an agentless Preview can select a model in the runner's workspace.
        # Check the saved account against the claimed run, never the graph or answer.
        if not is_agent_run and checkpoint.get("trigger") == "app":
            model_user_id = principal_id(team_id) if team_id else workflow_resume["run_user_id"]
        if checkpoint["model_user_id"] != model_user_id:
            raise ModelNotAvailableError(model_id, "The original model account is unavailable.")
    else:
        # Legacy checkpoints pass their original model as the override in the graph owner's account.
        model_id = model_id_override or agent_config.get("default_model_id") or get_default_model_id()
    provider = get_provider_from_model_id(model_id, user_id=model_user_id) if model_id else None
    if not provider:
        raise ModelNotAvailableError(model_id, "Select an enabled model for this run or configure a default.")
    system_api_key = get_api_key_for_provider(provider)
    doc_token_limit = calculate_doc_token_budget(
        model_id=model_id,
        user_id=model_user_id,
        context_window_limit=context_window_limit_of(agent_config.get("config")),
    )

    # Sources are used as in a chat turn of this agent type: agentic and
    # research agents search on demand through internal_search, classic
    # agents pre-fetch, and ``agentic_tool`` sources are searched either way
    # (``prefetch_and_tool`` ones are pre-fetched and searched).
    # With a search model every source is searched up front, and the passages it chose are given.
    search_model = search_model_of(agent_config.get("config"))
    use = plan_source_use(agent_type, per_source_list(per_source, AGENTIC_TOOL), search_model)
    retrieved_docs: List[Dict[str, Any]] = []
    search_outcome: Optional[SearchOutcome] = None
    documents_scouted = False
    prefetch_sources = per_source_list(per_source, use.exposure)
    resumed_state: Optional[Dict[str, Any]] = (tool_resume or {}).get("state") if tool_resume else None
    if resumed_state is not None:
        # A paused turn goes on from its saved messages: its sources were found before the pause.
        retrieved_docs = [d for d in resumed_state.get("retrieved_docs") or [] if isinstance(d, dict)]
    # A pre-fetch scoped to an exposure with no source in it searches nothing.
    elif use.prefetch and (use.exposure is None or prefetch_sources):
        retriever_kwargs: Dict[str, Any] = dict(
            source=source if use.exposure is None else source_for_docs([e["id"] for e in prefetch_sources]),
            chat_history=chat_history or [],
            prompt=prompt,
            chunks=chunks,
            doc_token_limit=doc_token_limit,
            model_id=model_id,
            model_user_id=model_user_id,
            user_api_key=user_api_key,
            agent_id=agent_id,
            decoded_token=decoded_token,
        )
        # Routed per source like a chat's pre-fetch, so each source keeps its
        # own retriever and retrieval settings (and its turns their rerank arm).
        retriever = build_dispatcher(
            lambda: RetrieverCreator.create_retriever(retriever_kind, **retriever_kwargs),
            sources=prefetch_sources,
            conversation_id=conversation_id,
            **retriever_kwargs,
        )
        source_ids = retriever_kwargs["source"].get("active_docs") or []
        source_ids = [source_ids] if isinstance(source_ids, str) else list(source_ids)
        try:
            docs = retriever.search(retrieval_query or query)
            search_outcome = search_outcome_of(retriever, source_ids)
            if scouts(agent_type, search_model) and (docs or search_outcome.answered):
                report = scout_documents(
                    retrieval_query or query,
                    docs,
                    search_model=search_model,
                    search_config={
                        **{key: retriever_kwargs[key] for key in (
                            "source", "chunks", "doc_token_limit", "model_id", "model_user_id", "user_api_key",
                            "agent_id", "decoded_token",
                        )},
                        "sources": prefetch_sources,
                        "retriever_name": retriever_kind,
                        "source_owner_id": owner,
                    },
                    chat_history=chat_history,
                )
                if report is not None:
                    docs, documents_scouted = report.documents, report.finished
                    search_outcome = outcome_after(search_outcome, report)
            if docs:
                retrieved_docs = docs
        except Exception as exc:
            if is_budget_exhausted(exc):
                raise
            logger.warning("Headless retrieve failed: %s", exc)
            # Nothing was searched; the agent says so instead of "nothing found".
            search_outcome = SearchOutcome.of(source_ids, source_ids)

    tool_executor = ToolExecutor(
        user_api_key=user_api_key,
        user=owner,
        decoded_token=decoded_token,
        agent_id=agent_id,
        headless=True,
        tool_allowlist=tool_allowlist,
        external_caller=external_caller,
        public_link_caller=public_link_caller,
        api_write_allowlist=AgentConfig.parse(agent_config.get("config")).api_write_allowlist,
    )
    # The trigger a gated call asks for (the agent's setting): a scheduled or webhook run, and the rest
    # of a paused one. Any other headless run (a continuation turn) refuses it, as before.
    ask_trigger = (resumed_state or {}).get("trigger") if resumed_state is not None else (
        endpoint if endpoint in ("schedule", "webhook") else None
    )
    approval_setting = asking_setting(agent_config) if ask_trigger else None
    tool_executor.asks_for_approval = approval_setting is not None
    if conversation_id:
        tool_executor.conversation_id = str(conversation_id)
    else:
        # A paused run's rest keeps the scope it ran in (its sandbox); a new run gets its own.
        tool_executor.run_scope_id = run_scope_id or f"agent-run-{uuid.uuid4().hex}"
    if message_id:
        tool_executor.message_id = str(message_id)
    if background is not None:
        # A silent continuation can discard its message before a job finishes.
        background.model_id = model_id
        tool_executor.background = background

    # Render the prompt (Jinja namespaces / legacy {summaries}) so retrieved
    # docs actually reach the model — mirroring StreamProcessor.create_agent.
    # ``enabled_tools`` gates the tool-specific sections; without it they fail
    # open and a scheduled run is told about tools it does not have.
    # A prompt that fails to render fails the run (``TemplateRenderError``), as
    # it fails a chat turn: sent as is, the model would read the template's
    # source (for a plain-text prompt, the preset skeleton without the persona).
    # The rest of a paused turn is not rendered: it goes on from its saved
    # messages, which hold the system prompt it started with, so a prompt
    # broken since then does not stop an approved call from carrying on.
    if resumed_state is None:
        prompt = PromptRenderer().render_prompt(
            prompt_content=raw_prompt,
            user_id=owner,
            docs=retrieved_docs or None,
            docs_together=format_docs_for_prompt(retrieved_docs),
            # The tools act as the owner, whose memory is not printed into a teammate's run.
            tools_data=(
                prompt_tool_values(tool_executor, raw_prompt, owner) if trace_user_id in (None, owner) else None
            ),
            artifact_parent={"conversation_id": conversation_id},
            enabled_tools=tool_executor.get_enabled_tool_names(),
            persona=persona,
            sources_attached=bool(source_active),
            local_timezone=local_timezone,
        )

    agent_kwargs: Dict[str, Any] = {
        "endpoint": endpoint,
        "llm_name": provider,
        "model_id": model_id,
        "model_user_id": model_user_id,
        "backup_models": [m for m in agent_config.get("models") or [] if m != model_id],
        "api_key": system_api_key,
        "agent_id": agent_id,
        "user_api_key": user_api_key,
        "prompt": prompt,
        "chat_history": chat_history or [],
        "retrieved_docs": retrieved_docs,
        "prompt_template": raw_prompt,
        "prompt_embeds_documents": prompt_embeds_documents(raw_prompt),
        "prompt_cites_sources": prompt_requests_citations(raw_prompt),
        # Whether the pre-fetch searched a source, not whether sources are
        # attached: an agent that searches on demand had no search yet.
        "sources_were_searched": bool(search_outcome and search_outcome.searched),
        "search_outcome": search_outcome,
        "documents_scouted": documents_scouted,
        "decoded_token": decoded_token,
        "attachments": [],
        "json_schema": json_schema,
        "tool_executor": tool_executor,
        # ``agent_config`` here is the agent row; ``config`` is its per-agent
        # behavior contract. A scheduled or webhook run is still a run of this
        # agent, so it carries the same guardrails an interactive turn would.
        "agent_config": agent_config.get("config") or {},
    }
    if compressed_summary:
        # ``chat_history`` is then the tail after a saved compression point;
        # the summary of what it replaced rides in the system prompt.
        agent_kwargs["compressed_summary"] = compressed_summary
    if wiki_config:
        agent_kwargs["wiki_config"] = wiki_config
    if agent_type == "workflow":
        agent_kwargs.update(_workflow_kwargs(agent_config, owner))
        if workflow_resume is not None:
            agent_kwargs["resume"] = workflow_resume
    else:
        retriever_config = internal_search_config(
            agent_type,
            use.agentic_sources,
            per_source,
            source,
            retriever_name=retriever_kind,
            chunks=chunks,
            doc_token_limit=doc_token_limit,
            model_id=model_id,
            model_user_id=owner,
            source_owner_id=owner,
            user_api_key=user_api_key,
            agent_id=agent_id,
            llm_name=provider,
            api_key=system_api_key,
            decoded_token=decoded_token,
        )
        if retriever_config is not None:
            agent_kwargs["retriever_config"] = retriever_config
    agent = AgentCreator.create_agent(agent_type, **agent_kwargs)
    # A workflow's steps render their prompts in the run's zone too, and use a wiki as the same person.
    agent.local_timezone = local_zone_name(local_timezone)
    agent.wiki_user_id = wiki_user_id
    if conversation_id:
        agent.conversation_id = str(conversation_id)
    if excluded_failed:
        agent.excluded_failed = list(excluded_failed)
    if history_start:
        agent.history_start = history_start
    # Not ``agent.request_id``: that one reaches the token-usage rows.
    if message_id or request_id:
        agent.started_by = str(message_id or request_id)
    agent.bind_guardrail_message_id(message_id)

    answer_full = ""
    thought = ""
    sources_log: List[Dict[str, Any]] = []
    tool_calls: List[Dict[str, Any]] = []
    stream_error: Optional[str] = None
    buffered_tool_input = False
    # The last error event was a guardrail's block, which no ended reason of the agent's replaces.
    guardrail_blocked = False
    # Responses continuity (response id, reasoning state, usage) the agent
    # reports for the turn; a continuation stores it like a chat turn does.
    message_metadata: Dict[str, Any] = {}
    # The decision model's entries for the run, under ``decisions``.
    decision_record.attach(message_metadata)
    steps_completed = 0
    # Text after a tool call starts a new paragraph, as in a chat turn's stored answer.
    tool_since_text = False
    # Where the text of the model's last round starts: after its last tool call.
    last_round_start = 0
    # The request a workflow run stopped at to wait for a person, if it did.
    waiting: Optional[Dict[str, Any]] = None
    stopped = False
    # The turn stopped at calls waiting for approval (an asking run only).
    paused_for_approval = False
    # Nobody could be asked about such a call: the run ends there, with this error type.
    pause_failed: Optional[str] = None
    pause_failed_type = "tool_not_allowed"
    if resumed_state is not None:
        events = _resume_paused_turn(agent, tool_executor, tool_resume)
    else:
        events = agent.gen(query=query)
    if should_stop is not None:
        events = interruptible(events, lambda: StreamCancelled() if should_stop() else None)
    budget_error = False
    # A limit that refused one of the run's model calls: the run ends there, keeping what it did.
    limit_stop: Optional[RunLimitReached] = None
    try:
        for event in events:
            if not isinstance(event, dict):
                continue
            if "sources" in event:
                # The observer streams them and the outcome is stored, so both
                # get copies without the keys only the prompt may carry.
                event = {**event, "sources": client_sources(event["sources"])}
            # ``Agent.gen`` reports a failed stream with an error event rather than
            # by raising. Dropping it here (as this loop used to) makes a broken run
            # indistinguishable from one that simply had nothing to say, and the
            # caller records it as a success. Mirrors the sentinel in
            # ``docsgpt/logging.py`` so an error carrying no message is still
            # truthy instead of reading as "ok".
            if event.get("type") == "error":
                stream_error = str(event.get("error") or "")[:500] or "unspecified"
                guardrail_blocked = bool(event.get("guardrail"))
                if guardrail_blocked:
                    # Same rule as the streaming route: a blocked turn must not
                    # record what was blocked. A scheduled run has no client to
                    # retract from, so the stored result is all there is.
                    answer_full = ""
                    thought = ""
                elif endpoint == "continuation":
                    tool_calls = merge_tool_calls(tool_calls, tool_executor.get_truncated_tool_calls())
            # A workflow's work is its nodes: its tool calls stay in the engine's
            # execution log, so ``tool_calls`` never sees them, and a node that
            # only calls tools may stream nothing. Counting completed steps is
            # the evidence a quiet workflow ran at all.
            elif event.get("type") == "workflow_step":
                if event.get("status") == "completed":
                    steps_completed += 1
            elif event.get("type") == "person_request":
                waiting = event.get("request") if isinstance(event.get("request"), dict) else {}
            elif event.get("type") == "tool_calls_pending":
                paused_for_approval = True
            elif event.get("type") == "tool_call":
                tool_since_text = True
            elif "answer" in event:
                if tool_since_text:
                    last_round_start = len(answer_full)
                chunk = separated(answer_full, str(event["answer"]), after_tool=tool_since_text)
                if chunk.strip():
                    tool_since_text = False
                answer_full += chunk
            elif "sources" in event:
                sources_log.extend(event["sources"])
            elif "tool_calls" in event:
                tool_calls.extend(event["tool_calls"])
            elif "thought" in event:
                thought += str(event["thought"])
            elif isinstance(event.get("metadata"), dict):
                message_metadata.update(event["metadata"])
            # Keep the yielded event even if its journal observer times out.
            if on_event is not None:
                try:
                    on_event(event)
                except Exception as exc:
                    if is_budget_exhausted(exc):
                        # Unwind a generator paused at its yield, so its activity
                        # and tracing handlers see the time limit as well.
                        throw = getattr(events, "throw", None)
                        if callable(throw):
                            try:
                                throw(exc)
                            except Exception as interrupted:
                                if not is_budget_exhausted(interrupted):
                                    logger.debug("Agent cleanup after observer timeout failed", exc_info=True)
                        close = getattr(events, "close", None)
                        if callable(close):
                            try:
                                close()
                            except Exception:
                                logger.debug("Agent close after observer timeout failed", exc_info=True)
                        raise
                    logger.exception("Headless run for agent %s: its event observer failed", agent_id)
            # After every event, a tool call's included: the next one may start another LLM round.
            if should_stop is not None and should_stop():
                stopped = True
                break
        else:
            # A Stop can also end the agent mid-read, which it reports by returning.
            stopped = should_stop is not None and should_stop()
    except RunLimitReached as exc:
        # Checked before the time limit, which it would otherwise read as.
        limit_stop = exc
        tool_calls = merge_tool_calls(tool_calls, tool_executor.get_truncated_tool_calls())
    except Exception as exc:
        if endpoint != "continuation":
            # Scheduled/webhook runs retain their existing outer handlers.
            raise
        if is_budget_exhausted(exc):
            budget_error = True
            stream_error = "Stopped: time limit."
            tool_calls = merge_tool_calls(tool_calls, tool_executor.get_truncated_tool_calls())
        elif isinstance(exc, STREAM_INTERRUPTION_ERRORS) and not guardrail_blocked:
            # A provider can fail before the agent emits its final tool log.
            # A buffered proposal is recoverable but has not run a tool.
            buffered_tool_input = bool(getattr(exc, "buffered_tool_input", False))
            tool_calls = merge_tool_calls(tool_calls, tool_executor.get_truncated_tool_calls())
            if not (answer_full.strip() or tool_calls or steps_completed or buffered_tool_input):
                raise
            stream_error = "The response was interrupted."
        else:
            raise
    except StreamCancelled:
        stopped = True
    if stopped:
        close = getattr(events, "close", None)
        if callable(close):
            close()
        # The agent reports its calls when its turn ends, which a stopped run never reaches.
        tool_calls = merge_tool_calls(tool_calls, tool_executor.get_truncated_tool_calls())

    if paused_for_approval and not stopped and limit_stop is None and not budget_error:
        continuation = getattr(agent, "_pending_continuation", None)
        request_view = None
        if approval_setting is not None and isinstance(continuation, dict):
            from docsgpt.person_requests.tool_pause import pause_for_approval, run_context

            if resumed_state is not None:
                from docsgpt.person_requests.tool_resume import request_endings

                fixed = {
                    **resumed_state,
                    "setting": approval_setting.model_dump(mode="json"),
                    "run_scope_id": getattr(tool_executor, "run_scope_id", None),
                    # The next pause has decisions of its own: what this one's requests stopped is carried on.
                    "request_endings": request_endings(resumed_state),
                }
            else:
                fixed = run_context(
                    agent_config,
                    trigger=str(ask_trigger),
                    endpoint=endpoint,
                    setting=approval_setting,
                    payer=payer,
                    run_kind=run_kind,
                    team_id=team_id,
                    query=query,
                    model_id=model_id,
                    request_id=request_id,
                    conversation_id=conversation_id,
                    trace_user_id=trace_user_id,
                    external_caller=external_caller,
                    public_link_caller=public_link_caller,
                    tool_allowlist=tool_allowlist,
                    run_scope_id=getattr(tool_executor, "run_scope_id", None),
                )
            from docsgpt.person_requests.service import RequestOwnerMoved

            try:
                request_view = pause_for_approval(fixed, agent=agent, continuation=continuation)
            except RequestOwnerMoved:
                # Moved to another workspace since the run started: it ends as a move ends a waiting run.
                from docsgpt.person_requests.resume import AGENT_MOVED_BEFORE_ASKING, REQUEST_CANCELLED

                pause_failed, pause_failed_type = AGENT_MOVED_BEFORE_ASKING, REQUEST_CANCELLED
        if request_view is not None:
            waiting = request_view
            if on_event is not None:
                try:
                    on_event({"type": "person_request", "request": request_view})
                except Exception:
                    logger.exception("Headless run for agent %s: its event observer failed", agent_id)
        elif pause_failed:
            pass  # The agent moved: said above.
        elif approval_setting is not None and unattended_approvals.tool_requests_full(agent_id):
            # Other runs took the agent's last places between the call and the request.
            pause_failed = unattended_approvals.TOO_MANY_WAITING
        else:
            pending = (continuation or {}).get("pending_tool_calls") if isinstance(continuation, dict) else None
            names = ", ".join(
                str(c.get("action_name") or c.get("tool_name") or "?") for c in pending or [] if isinstance(c, dict)
            )
            pause_failed = f"Nobody could be asked to approve {names or 'a tool call'}, so the run stopped there."

    denied = list(getattr(tool_executor, "headless_denials", []))
    cannot_complete: Optional[str] = None
    # How the tool requests that stopped a call of this run ended (the rest of a paused run only), first the
    # one that names it.
    request_ending: Optional[str] = None
    stopped_by_request = False
    if endpoint == "schedule":
        cannot_complete, answer_full = _scheduled_cannot_complete(
            agent, tool_executor, agent_type, answer_full, last_round_start
        )
        if resumed_state is not None:
            from docsgpt.person_requests.tool_resume import request_endings

            request_ending = next(iter(request_endings(resumed_state)), None)
    if limit_stop is None and stream_error:
        # A workflow step reports a refused call as its own error event; the run's limits remember the stop.
        limit_stop = limits_stop()
    error: Optional[str] = None
    if limit_stop is not None:
        # ``payer_out_of_allowance`` or ``budget_exceeded``; the partial answer and calls are kept.
        error_type = limit_stop.error_type
        error = str(limit_stop)[:500]
    elif budget_error:
        error_type = "TimeLimit"
        error = stream_error
    elif pause_failed:
        error_type = pause_failed_type
        error = pause_failed[:500]
    elif waiting is not None:
        # Stopped to wait for an answer: not over, so neither failed nor unable to do its task yet.
        error_type = None
    # A refused tool is the exact cause of a run that then says it couldn't
    # do its task, so the refusal, which names the tool, is what's recorded.
    elif denied and (not answer_full.strip() or cannot_complete):
        error_type = "tool_not_allowed"
        blocked = ", ".join(
            str(d.get("tool_name") or d.get("action_name") or "?") for d in denied
        )
        error = f"headless allowlist blocked required tool: {blocked}"[:500]
    # Likewise a person's tool request that stopped a call (denied it, let it expire, cancelled it): the run ends
    # as that request did, not as its agent's failure. The model's own sentence says what it lacked, and is kept
    # as its report so a one-time task's chat still hears why.
    elif request_ending and (not answer_full.strip() or cannot_complete):
        from docsgpt.person_requests.tool_resume import REQUEST_ENDING_SENTENCES

        error_type, stopped_by_request = request_ending, True
        cannot_complete = cannot_complete or REQUEST_ENDING_SENTENCES[request_ending]
        error = cannot_complete[:500]
    elif stream_error:
        # A workflow whose agent moved workspace before its Ask a Person step could ask ends as a move ends a
        # waiting run (``request_cancelled``, not a failure): its agent says so in ``_ended_reason``.
        ended = None if guardrail_blocked else getattr(agent, "_ended_reason", None)
        if isinstance(ended, dict) and ended.get("failed_reason"):
            error_type = str(ended["failed_reason"])
            error = str(ended.get("error") or stream_error)[:500]
        else:
            error_type = "stream_error"
            error = stream_error
    else:
        error_type = None
    if (error_type and not stopped_by_request) or waiting is not None:
        cannot_complete = None
    if stream_error:
        logger.warning(
            "Headless run for agent %s failed mid-stream: %s", agent_id, stream_error
        )

    # A guardrail that fired on an unattended run is exactly the event an
    # operator needs to find later, so the journal is written here too.
    try:
        agent.flush_guardrail_audit()
    except Exception:
        logger.exception("Guardrail audit flush failed for headless agent %s", agent_id)

    # Use the LLM accumulator (gen_token_usage / stream_token_usage decorators);
    # current_token_count is a context-size sentinel, not a usage tally. A
    # workflow's node agents own their LLMs, so its agent sums them all.
    usage_holder = agent if agent_type == "workflow" else getattr(agent, "llm", None)
    llm_usage = getattr(usage_holder, "token_usage", None) or {}
    prompt_tokens = int(llm_usage.get("prompt_tokens", 0) or 0)
    generated_tokens = int(llm_usage.get("generated_tokens", 0) or 0)

    return {
        "answer": answer_full,
        **({"buffered_tool_input": True} if buffered_tool_input else {}),
        **({"guardrail_blocked": True} if guardrail_blocked else {}),
        "thought": thought,
        "sources": sources_log,
        "tool_calls": tool_calls,
        "prompt_tokens": prompt_tokens,
        "generated_tokens": generated_tokens,
        "denied": denied,
        "error_type": error_type,
        "error": error,
        "steps_completed": steps_completed,
        "cannot_complete": cannot_complete,
        "model_id": model_id,
        "metadata": message_metadata,
        "stopped": stopped,
        "budget_deferred": bool(message_metadata.get("budget_deferred")),
        "waiting": waiting,
    }


def _resume_paused_turn(agent: Any, tool_executor: Any, tool_resume: Dict[str, Any]) -> Any:
    """Carry a paused unattended turn on from its saved state with the decisions its requests got.

    The same path a chat approval takes (``BaseAgent.gen_continuation``): an
    approved call runs once the tool's switch and the action's permission
    are read again (``approval_recheck``), any other call is denied, each is
    recorded as decided by the person who answered its request, and the model
    goes on.

    Args:
        agent: The rebuilt agent.
        tool_executor: Its executor.
        tool_resume: ``{state, pause_id, actions, deciders, denials}``.

    Returns:
        The turn's events.
    """
    from docsgpt.agents.tools.wiki import apply_resume_caller_rules

    state = tool_resume["state"]
    tools_dict = state.get("tools_dict") or {}
    caller = state.get("caller") or {}
    apply_resume_caller_rules(
        tools_dict,
        outside_caller=bool(caller.get("external_caller")),
        public_link_caller=bool(caller.get("public_link_caller")),
    )
    importer = getattr(getattr(agent, "llm", None), "import_responses_state", None)
    if callable(importer) and state.get("responses_state"):
        importer(state["responses_state"])
    tool_executor.tool_deciders = dict(tool_resume.get("deciders") or {})
    tool_executor.denial_texts = dict(tool_resume.get("denials") or {})
    # No message to key the journal by: the pause does, so a provider's reused call id
    # never takes an older run's row (the approval's stamp and a denial's row included).
    if tool_resume.get("pause_id") and not getattr(tool_executor, "message_id", None):
        tool_executor.journal_scope = str(tool_resume["pause_id"])
    # The run's workspace, which each decision's audit event is recorded in (``record_tool_decision``).
    tool_executor.workspace_team_id = state.get("team_id") or getattr(tool_executor, "workspace_team_id", None)
    return agent.gen_continuation(
        list(state.get("messages") or []),
        tools_dict,
        list(state.get("pending_tool_calls") or []),
        list(tool_resume.get("actions") or []),
        state.get("reasoning_content") or "",
    )

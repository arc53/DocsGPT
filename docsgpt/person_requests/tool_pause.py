"""A run with nobody in the chat stops at a tool call that needs approval and asks someone in Activity.

With the agent's ``unattended_approvals`` setting on ``ask``
(``agents.unattended_approvals``), a scheduled or webhook run, or a team
agent's key, does not refuse a gated call: its turn ends with the call
pending (``ToolExecutor.asks_for_approval``), and :func:`pause_for_approval`

1. saves the paused turn in ``agent_run_pauses`` (``waiting``): the messages,
   the tools, the pending calls and their reasoning, the Responses
   continuity, the sources so far, plus what the run needs to go on with no
   chat open (the agent, trigger, payer, run kind, workspace, schedule run or
   webhook task, conversation, caller rules, model, query, the setting);
2. then makes a ``tool`` request about the first pending call
   (:func:`ask_about_call`, ``create_request``), so an answer can never reach
   a pause that is not saved yet;
3. then records the request on the pause.

Several gated calls in one model turn are asked about one at a time, in the
order the model made them: the resume (``person_requests.tool_resume``)
records each answer and asks about the next before the turn goes on.

Why a table of its own and not ``pending_tool_state``: that row is keyed by
conversation (a webhook or a recurring schedule has none), lives 30 minutes,
is resumed by the chat's own request with the chat's stream, and is read by
the chat (Activity's approvals, a new turn retiring it, the continuation
turn's "busy" check). A paused unattended run has no chat to belong to and
waits up to 30 days, so it gets its own row and a Celery resume.
"""

from __future__ import annotations

import copy
import logging
from typing import Any, Callable, Dict, List, Mapping, Optional

from sqlalchemy import Connection

from docsgpt.agents.workflows.schemas import DEFAULT_WAIT
from docsgpt.storage.db.repositories.agent_run_pauses import AgentRunPausesRepository
from docsgpt.storage.db.session import db_session
from docsgpt.workspaces.principal import is_principal_id, team_of_principal

logger = logging.getLogger(__name__)

#: The answers of a tool request; the first is the positive one.
APPROVE = "approve"
DENY = "deny"
TOOL_ANSWERS = ({"label": "Approve", "sourceHandle": APPROVE}, {"label": "Deny", "sourceHandle": DENY})

#: ``state["version"]``.
STATE_VERSION = 1

#: The state keys fixed when the run started; a resumed run that pauses again keeps them. ``request_endings``
#: is the one that grows: how the requests that stopped a call of the run's earlier pauses ended
#: (``tool_resume.request_endings``), so a scheduled run that can't finish later still names them.
FIXED_KEYS = (
    "agent_id",
    "owner_id",
    "agent_name",
    "trigger",
    "endpoint",
    "starter_id",
    "payer",
    "run_kind",
    "team_id",
    "schedule_id",
    "schedule_run_id",
    "webhook_task_id",
    "conversation_id",
    "trace_user_id",
    "query",
    "model_id",
    "caller",
    "setting",
    "run_scope_id",
    "request_endings",
)

#: How a trigger is named in the request's message.
_RUN_NAMES = {"schedule": "a scheduled run", "webhook": "a webhook run", "api": "a call through its API key"}

#: The longest argument value a request shows, in characters.
_ARGUMENT_CHARS = 2000

#: The most items a list argument shows; the rest are counted in a last "… +N" item.
_ARGUMENT_ITEMS = 100


def run_context(
    agent: Mapping[str, Any],
    *,
    trigger: str,
    endpoint: str,
    setting: Any,
    payer: Optional[str],
    run_kind: Optional[str],
    team_id: Optional[str],
    query: str,
    model_id: Optional[str],
    request_id: Optional[str] = None,
    conversation_id: Optional[str] = None,
    trace_user_id: Optional[str] = None,
    external_caller: bool = False,
    public_link_caller: bool = False,
    tool_allowlist: Any = None,
    run_scope_id: Optional[str] = None,
) -> Dict[str, Any]:
    """What a paused run keeps of how it started (the state's :data:`FIXED_KEYS`).

    The starter is whoever set the schedule; a webhook or a key has none. In
    Personal the owner approves the owner's tools, so a schedule someone else
    set on a shared Personal agent has no starter and asks the owner.

    Args:
        agent: The agent row.
        trigger: ``schedule``, ``webhook`` or ``api``.
        endpoint: The endpoint the run records (the resume records it again).
        setting: The agent's ``UnattendedApprovals``.
        payer: Who the run bills.
        run_kind: The usage rows' run kind.
        team_id: The workspace the spend belongs to.
        query: The run's input.
        model_id: The model it ran on.
        request_id: The schedule run's id (``schedule``) or the webhook's task id (``webhook``).
        conversation_id: The run's conversation, if it has one.
        trace_user_id: Who owns the run's trace.
        external_caller: An API-key caller's rules apply.
        public_link_caller: A public-link caller's rules apply.
        tool_allowlist: The schedule's tools that run unasked.
        run_scope_id: The sandbox scope of a run with no conversation; the rest runs in the same sandbox.

    Returns:
        dict: The fixed keys.
    """
    owner = str(agent.get("user_id") or agent.get("user") or "")
    starter = payer if trigger == "schedule" and payer and not is_principal_id(payer) else None
    if starter and team_of_principal(owner) is None and starter != owner:
        starter = None
    schedule_run_id = str(request_id) if trigger == "schedule" and request_id else None
    return {
        "agent_id": str(agent.get("id") or agent.get("_id") or "") or None,
        "owner_id": owner,
        "agent_name": agent.get("name") or "",
        "trigger": trigger,
        "endpoint": endpoint,
        "starter_id": starter,
        "payer": payer,
        "run_kind": run_kind,
        "team_id": str(team_id) if team_id else None,
        "schedule_id": _schedule_of(schedule_run_id),
        "schedule_run_id": schedule_run_id,
        "webhook_task_id": str(request_id) if trigger == "webhook" and request_id else None,
        "conversation_id": str(conversation_id) if conversation_id else None,
        "trace_user_id": trace_user_id,
        "query": query,
        "model_id": model_id,
        "caller": {
            "external_caller": bool(external_caller),
            "public_link_caller": bool(public_link_caller),
            "tool_allowlist": sorted(str(t) for t in tool_allowlist or ()),
        },
        "setting": setting.model_dump(mode="json") if hasattr(setting, "model_dump") else dict(setting or {}),
        "run_scope_id": run_scope_id,
    }


def _schedule_of(schedule_run_id: Optional[str]) -> Optional[str]:
    """The schedule a ``schedule_runs`` row belongs to, or None."""
    if not schedule_run_id:
        return None
    from docsgpt.agents.workflow_agent import WorkflowAgent

    return WorkflowAgent._schedule_of(schedule_run_id)


def paused_state(fixed: Mapping[str, Any], *, agent: Any, continuation: Mapping[str, Any]) -> Dict[str, Any]:
    """The pause's ``state``: the run's fixed keys and the turn as it stopped.

    Args:
        fixed: :func:`run_context` (or a resumed run's fixed keys).
        agent: The paused turn's agent.
        continuation: Its ``_pending_continuation``.

    Returns:
        dict: The state, JSON-ready.
    """
    from docsgpt.connectors.attribution import client_sources
    from docsgpt.storage.db.serialization import coerce_pg_native

    llm = getattr(agent, "llm", None)
    exporter = getattr(llm, "export_responses_state", None)
    docs = [d for d in getattr(agent, "retrieved_docs", None) or [] if isinstance(d, dict)]
    state = {key: copy.deepcopy(fixed.get(key)) for key in FIXED_KEYS}
    state.update(
        {
            "version": STATE_VERSION,
            "messages": continuation.get("messages") or [],
            "tools_dict": continuation.get("tools_dict") or {},
            "pending_tool_calls": list(continuation.get("pending_tool_calls") or []),
            "reasoning_content": continuation.get("reasoning_content") or "",
            "responses_state": exporter() if callable(exporter) else None,
            "retrieved_docs": client_sources(docs),
            "decisions": {},
        }
    )
    return coerce_pg_native(state)


def pause_for_approval(fixed: Mapping[str, Any], *, agent: Any, continuation: Mapping[str, Any]) -> Optional[dict]:
    """Save a paused unattended run and ask about its first gated call.

    Called once the agent's turn ended with calls pending (all of them
    ``awaiting_approval``: an unattended run refuses every other kind of
    pause). The pause is saved first, then the request made, so an answer
    always finds it.

    Args:
        fixed: The run's fixed keys (:func:`run_context`, or a resumed run's).
        agent: The paused turn's agent.
        continuation: Its ``_pending_continuation``.

    Returns:
        The ``person_request`` event's ``request`` (the minimal view outside callers get), or None when
        the run could not be paused: nothing was saved and the run should end.

    Raises:
        RequestOwnerMoved: The agent moved to another workspace since the run started; nothing was saved,
            and the run ends as a move ends a waiting run.
    """
    from docsgpt.person_requests.chat import request_view

    pending = [c for c in continuation.get("pending_tool_calls") or [] if isinstance(c, dict)]
    if not pending or any(c.get("pause_type") != "awaiting_approval" for c in pending):
        logger.warning("an unattended run paused on a call that is not an approval; it can't wait for it")
        return None
    try:
        state = paused_state(fixed, agent=agent, continuation=continuation)
        with db_session() as conn:
            pause = AgentRunPausesRepository(conn).create(
                trigger=str(fixed.get("trigger")), current_call_id=str(pending[0]["call_id"]), state=state
            )
    except Exception:
        logger.exception("saving the paused run of agent %s failed", fixed.get("agent_id"))
        return None
    from docsgpt.agents.unattended_approvals import OPEN_TOOL_REQUESTS_CAP
    from docsgpt.person_requests.service import RequestOwnerMoved, ToolRequestsFull

    try:
        # The executor read the cap at the call; it is read again where the request is made.
        request = ask_about_call(state, str(pause["id"]), pending[0], cap=OPEN_TOOL_REQUESTS_CAP)
    except RequestOwnerMoved:
        logger.info("agent %s moved workspace while its run went on; the run asks nobody", fixed.get("agent_id"))
        _forget(str(pause["id"]))
        raise
    except ToolRequestsFull:
        logger.info("agent %s has too many tool requests waiting; the run does not wait", fixed.get("agent_id"))
        _forget(str(pause["id"]))
        return None
    except Exception:
        logger.exception("asking about a tool call of agent %s failed", fixed.get("agent_id"))
        _forget(str(pause["id"]))
        return None
    link(str(pause["id"]), str(request["id"]), str(pending[0]["call_id"]))
    return request_view(request, trigger=str(fixed.get("trigger")), starter_id=fixed.get("starter_id"))


def _forget(pause_id: str) -> None:
    try:
        with db_session() as conn:
            AgentRunPausesRepository(conn).delete(pause_id)
    except Exception:
        logger.exception("deleting pause %s failed (the sweep takes it)", pause_id)


def link(pause_id: str, request_id: str, call_id: str) -> None:
    """Point the pause at the request just made about ``call_id``, unless it already waits on a later call."""
    try:
        with db_session() as conn:
            AgentRunPausesRepository(conn).set_request(pause_id, request_id, call_id)
    except Exception:
        # The resume finds the pause from the request's details; this is the record the reconcile reads.
        logger.exception("recording request %s on pause %s failed", request_id, pause_id)


def ask_about_call(
    state: Mapping[str, Any],
    pause_id: str,
    call: Mapping[str, Any],
    *,
    cap: Optional[int] = None,
    under_lock: Optional[Callable[[Connection], None]] = None,
) -> dict:
    """Make the ``tool`` request about one paused call of a saved run.

    Who is asked and for how long come from the agent's setting as the run
    started (``state["setting"]``); the title reads "Approve {tool} ·
    {action}"; ``details`` hold what the person sees (tool, action, arguments,
    the service) and what finds the paused call (``pause_id``, ``call_id``).

    Args:
        state: The pause's state.
        pause_id: The pause.
        call: The pending call to ask about.
        cap: The most of the agent's ``tool`` requests open at once, counted under the agent's lock; None
            counts nothing. The next call of a run already waiting is counted too: its settled request kept
            its place (``count_open_tool_for_agent``), which ``under_lock`` frees in the same transaction.
        under_lock: Run in the insert's transaction under the agent's lock, before the count
            (``create_request``): the waiting run puts its pause back on this call there.

    Returns:
        dict: The request row.

    Raises:
        ToolRequestsFull: ``cap`` is reached (``service.ToolRequestsFull``).
        Exception: The request could not be made (``create_request``).
    """
    from docsgpt.person_requests.service import create_request

    setting = state.get("setting") or {}
    trigger = str(state.get("trigger") or "schedule")
    tool = tool_label(call, state.get("tools_dict") or {})
    action = str(call.get("action_name") or call.get("llm_name") or call.get("name") or "")
    agent_name = str(state.get("agent_name") or "The agent")
    return create_request(
        kind="tool",
        owner_id=str(state["owner_id"]),
        title=f"Approve {tool} · {action}" if action else f"Approve {tool}",
        message=(
            f"{agent_name} wants to run {action or 'an action'} on {tool} in {_RUN_NAMES.get(trigger, 'a run')}. "
            "Approve it to let it run, or deny it; either way the run goes on."
        ),
        answers=list(TOOL_ANSWERS),
        ask=setting.get("ask") or {"mode": "starter"},
        wait=setting.get("wait") or DEFAULT_WAIT,
        trigger=trigger,
        starter_id=state.get("starter_id"),
        details=request_details(call, tool=tool, action=action, pause_id=pause_id, owner=str(state["owner_id"])),
        agent_id=state.get("agent_id"),
        open_tool_cap=cap,
        under_lock=under_lock,
    )


def tool_label(call: Mapping[str, Any], tools_dict: Mapping[str, Any]) -> str:
    """The tool's name as people know it: the service it acts on, its own name, else its catalog name."""
    if call.get("connector_name"):
        return str(call["connector_name"])
    entry = tools_dict.get(str(call.get("tool_id") or "")) if isinstance(tools_dict, Mapping) else None
    entry = entry if isinstance(entry, Mapping) else {}
    for key in ("custom_name", "display_name"):
        if isinstance(entry.get(key), str) and entry[key].strip():
            return entry[key].strip()
    from docsgpt.activity.labels import catalog_name

    return catalog_name(str(call.get("tool_name") or entry.get("name") or "tool"))


def request_details(
    call: Mapping[str, Any], *, tool: str, action: str, pause_id: str, owner: str
) -> Dict[str, Any]:
    """A tool request's ``details``: what the person asked sees, and what finds the paused call.

    The arguments are the ones the approval card in the chat shows: what will
    be sent, a fixed value of the tool's own settings masked
    (``sent_arguments``), else the model's; a secret the owner chose to show
    the assistant is put back to its reference; long values are cut. When
    those secrets could not be read, no arguments are kept and
    ``arguments_withheld`` says so: they may hold one.

    Returns:
        ``{tool, action, arguments, call_id, pause_id, tool_name, arguments_withheld?, connector_key?, access?,
        device_id?}``.
    """
    shown = call.get("sent_arguments") if isinstance(call.get("sent_arguments"), dict) else call.get("arguments")
    arguments = _shown(shown if isinstance(shown, dict) else {}, owner)
    details: Dict[str, Any] = {
        "tool": tool,
        "action": action,
        "arguments": arguments if arguments is not None else {},
        "tool_name": call.get("tool_name"),
        "call_id": str(call.get("call_id")),
        "pause_id": str(pause_id),
    }
    if arguments is None:
        details["arguments_withheld"] = True
    for key in ("connector_key", "access", "device_id"):
        if call.get(key):
            details[key] = call[key]
    return details


def _shown(arguments: Dict[str, Any], owner: str) -> Optional[Dict[str, Any]]:
    """The arguments as the request shows them, or None when they must be withheld.

    Args:
        arguments: The call's arguments.
        owner: Whose shown secrets are put back to their references.

    Returns:
        The redacted, cut copy; None when the owner's shown secrets could not
        be read, as the arguments may hold one.
    """
    from docsgpt.monitors import secret_refs

    try:
        exposed = secret_refs.exposed_values_strict(owner) if owner and not is_principal_id(owner) else {}
    except secret_refs.RedactionUnavailable:
        logger.warning("reading the owner's shown secrets failed; the request withholds the call's arguments")
        return None
    sealed = secret_refs.redact(arguments, exposed) if exposed else arguments
    return _cut(copy.deepcopy(sealed))


def _cut(value: Any) -> Any:
    """Shorten a shown argument value, visibly: a cut string ends in "…", a cut list in a "… +N" item.

    Approving runs the full saved arguments, so what is left out must show.
    The markers carry no words, so they read the same in every language.

    Args:
        value: The argument value.

    Returns:
        The value as the request shows it.
    """
    if isinstance(value, str):
        return value if len(value) <= _ARGUMENT_CHARS else value[:_ARGUMENT_CHARS] + "…"
    if isinstance(value, dict):
        return {k: _cut(v) for k, v in value.items()}
    if isinstance(value, list):
        shown = [_cut(v) for v in value[:_ARGUMENT_ITEMS]]
        if len(value) > _ARGUMENT_ITEMS:
            shown.append(f"… +{len(value) - _ARGUMENT_ITEMS}")
        return shown
    return value


def undecided(state: Mapping[str, Any]) -> List[dict]:
    """The paused calls nobody has decided yet, in the order the model made them."""
    decided = state.get("decisions") or {}
    return [
        c for c in state.get("pending_tool_calls") or [] if isinstance(c, dict) and str(c.get("call_id")) not in decided
    ]


def pause_key_turn(
    agent: Any,
    continuation: Mapping[str, Any],
    *,
    conversation_id: Optional[str],
    query: str,
    model_id: Optional[str],
) -> Optional[dict]:
    """Pause a team agent's key turn at its gated calls and ask the team, instead of refusing them.

    The turn ran as the team's principal, which nobody signs in as, so no
    chat pause can be answered (``ToolExecutor._team_key_approval_refusal``).
    With the agent's setting on ``ask`` the turn is saved here like an
    unattended run (trigger ``api``: outside traffic, so the team's Admins or
    the named people are asked) and its rest is billed as the key's traffic is
    (the published-access payer). An agent moved to another workspace while
    the turn ran asks nobody, as a move ends a waiting run: its new workspace
    would be asked, and billed, about a call made under the old one.

    Args:
        agent: The paused turn's agent (its ``agent_id``, ``user`` (who the turn ran as) and executor are read).
        continuation: Its ``_pending_continuation``.
        conversation_id: The key's conversation, where the rest is added as a new message; None for none.
        query: The turn's question.
        model_id: The turn's model.

    Returns:
        The request's view for the caller, or None when nothing could be saved, nobody asked, or the agent
        moved workspace.
    """
    from docsgpt.agents.unattended_approvals import asking_setting
    from docsgpt.quotas.payer import published_access_payer
    from docsgpt.storage.db.base_repository import looks_like_uuid
    from docsgpt.storage.db.repositories.agents import AgentsRepository
    from docsgpt.storage.db.session import db_readonly

    agent_id = str(getattr(agent, "agent_id", None) or "")
    if not looks_like_uuid(agent_id):
        return None
    try:
        with db_readonly() as conn:
            found = AgentsRepository(conn).get_by_id(agent_id)
        agent_row = dict(found) if found is not None else None
        setting = asking_setting(agent_row)
        if agent_row is None or setting is None:
            return None
        # The row is read after the turn; the turn ran as the owner it had then. ``create_request``
        # checks the same owner again under its lock, for a move after this read.
        if str(agent_row.get("user_id") or "") != str(getattr(agent, "user", None) or ""):
            logger.info("agent %s moved workspace during its key turn; the turn asks nobody", agent_id)
            return None
        executor = getattr(agent, "tool_executor", None)
        fixed = run_context(
            agent_row,
            trigger="api",
            endpoint="api",
            setting=setting,
            payer=published_access_payer(agent_row),
            run_kind="published",
            team_id=team_of_principal(str(agent_row.get("user_id") or "")),
            query=query,
            model_id=model_id,
            conversation_id=conversation_id,
            external_caller=bool(getattr(executor, "external_caller", True)),
            public_link_caller=bool(getattr(executor, "public_link_caller", False)),
        )
    except Exception:
        logger.exception("reading agent %s to pause its key turn failed", agent_id)
        return None
    from docsgpt.person_requests.service import RequestOwnerMoved

    try:
        return pause_for_approval(fixed, agent=agent, continuation=continuation)
    except RequestOwnerMoved:
        return None

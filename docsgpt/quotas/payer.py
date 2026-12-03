"""Who pays for a run.

The payer of a run is always a person, fixed when the run starts, and every
model call that belongs to the run bills them (``token_usage.user_id``): its
title, compression, guardrail and fallback calls, its workflow steps and
sub-agents, and the continuation that carries it on.

Every run opens :func:`billed_to` for its whole length, chats included,
naming its payer, its kind (:data:`RUN_KINDS`) and the team workspace it runs
in. A run that executes as someone else (a schedule or a continuation runs as
the agent's owner, with the owner's sources, tools and model) still bills its
payer: the usage decorators record the payer instead of the identity the run
executes as, and stamp each row with the run's kind and workspace.

A team principal (the owner of a team's items) is never a payer: a team agent
runs as it, but its outside traffic bills the agent's published-access payer
(``agents.access_payer_id``), and with none that traffic is refused
(:data:`NO_PAYER_CODE`).
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any, Iterator, Mapping, Optional, Tuple

from sqlalchemy import text

from docsgpt import tracing
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.session import db_readonly
from docsgpt.workspaces.principal import is_principal_id, team_of_principal

#: The code an outside request (key, widget, webhook, public link, ``/v1``) is refused with when the agent names
#: nobody to pay for it: a team agent whose published access has no payer.
NO_PAYER_CODE = "no_payer"
NO_PAYER_MESSAGE = "This agent has nobody to pay for its use right now, so it can't answer."

#: What a run is, as its usage rows record it (``token_usage.run_kind``): a person's chat (drafts count with
#: chats in reports), a schedule, outside traffic on a published agent (key, widget, link, ``/v1``, MCP,
#: webhook), building a source's knowledge, a monitor's judge, or the drafter.
RUN_KINDS = ("chat", "schedule", "published", "knowledge", "monitor", "drafter")


@dataclass(frozen=True)
class RunBilling:
    """The billing of the run in progress.

    Attributes:
        payer: The person the run's model calls bill, or None to bill the
            identity each call's LLM was built with.
        request_id: The request id its calls record when their LLM carries
            none, so the whole run counts as one request toward an agent's
            request limit.
        kind: What the run is (one of :data:`RUN_KINDS`), or None when unknown.
        team_id: The team workspace the run's spend belongs to; None is Personal.
        limits: The payer's limits, resolved when the run starts, that each
            model call is checked against; None checks nothing during the run.
    """

    payer: Optional[str]
    request_id: str
    kind: Optional[str] = None
    team_id: Optional[str] = None
    limits: Optional[Any] = None


# Carried into the threads a run hands work to (guardrail checks, workflow loop items).
_current: ContextVar[Optional[RunBilling]] = tracing.carry(ContextVar("docsgpt_run_billing", default=None))


def current_run_billing() -> Optional[RunBilling]:
    """Return the billing of the run in progress, or None outside a run that set one."""
    return _current.get()


@contextmanager
def billed_to(
    payer: Optional[str],
    request_id: Optional[str] = None,
    *,
    kind: Optional[str] = None,
    team_id: Optional[str] = None,
    limits: Optional[Any] = None,
) -> Iterator[RunBilling]:
    """Bill every model call made inside the block to ``payer``, as one request.

    A block that names no ``kind`` inside a run with the same payer is part of
    that run (a guardrail judge, a background job re-stating its payer): it
    keeps the run's kind, workspace and limits unless it names its own.

    Args:
        payer: The run's payer, fixed when it starts.
        request_id: The request id for calls that have none; a new one by default.
        kind: What the run is, one of :data:`RUN_KINDS`.
        team_id: The team workspace the run belongs to; None is Personal.
        limits: The payer's limits each model call of the run is checked against.

    Yields:
        The run's :class:`RunBilling`.

    Raises:
        ValueError: ``kind`` is not one of :data:`RUN_KINDS`.
    """
    if kind is not None and kind not in RUN_KINDS:
        raise ValueError(f"unknown run kind: {kind!r}")
    payer = payer or None
    team_id = str(team_id) if team_id else None
    outer = _current.get()
    if kind is None and outer is not None and outer.payer == payer:
        kind = outer.kind
        team_id = team_id or outer.team_id
        limits = limits if limits is not None else outer.limits
    billing = RunBilling(
        payer=payer, request_id=request_id or str(uuid.uuid4()), kind=kind, team_id=team_id, limits=limits
    )
    token = _current.set(billing)
    try:
        yield billing
    finally:
        _current.reset(token)


def billing_to_carry() -> Optional[dict]:
    """The billing of the run in progress as plain values, for a task it queues on another process.

    A task that does paid work for the run (``parse_document``: the OCR of a
    document the run reads) restores it with :func:`carried_billing`, so the
    work bills the run's payer, as the run's kind, in its workspace, and
    counts as the same request. The limits are not carried: they are objects
    of this process, and the task resolves the payer's own again, and the
    agent's token limit from the agent's id (:func:`carried_agent_id`), so the
    work is refused once the run's own model calls would be.

    Returns:
        ``{payer, kind, team_id, request_id}``, with ``agent_id`` when the
        run is held to an agent's token limit, or None outside any run.
    """
    run = _current.get()
    if run is None:
        return None
    carried = {"payer": run.payer, "kind": run.kind, "team_id": run.team_id, "request_id": run.request_id}
    # Only the id: an agent known by its key alone carries nothing, the key being a secret.
    agent_id = getattr(run.limits, "agent_id", None)
    if isinstance(agent_id, str) and looks_like_uuid(agent_id):
        carried["agent_id"] = agent_id
    return carried


def carried_agent_id(carried: Any) -> Optional[str]:
    """The agent whose token limit a queued task's work is held to, from what :func:`billing_to_carry` produced.

    Args:
        carried: The task argument.

    Returns:
        The agent's id, or None when none was carried or it is not an id.
    """
    agent_id = carried.get("agent_id") if isinstance(carried, Mapping) else None
    return agent_id if isinstance(agent_id, str) and looks_like_uuid(agent_id) else None


def with_billing(options: Mapping[str, Any]) -> dict:
    """A queued task's options with the billing of the run in progress added (``options["billing"]``).

    Args:
        options: The task's options.

    Returns:
        A copy with ``billing`` (:func:`billing_to_carry`); unchanged outside any run.
    """
    billing = billing_to_carry()
    return {**options, "billing": billing} if billing is not None else dict(options)


def carried_billing(carried: Any) -> Optional[RunBilling]:
    """Read what :func:`billing_to_carry` produced, as it arrives in a task's arguments.

    Nothing here is trusted to name a payer that could not be one: a team's
    principal is dropped (the run then has nobody to bill, which refuses paid
    work rather than billing the principal), and an unknown kind is dropped.

    Args:
        carried: The task argument.

    Returns:
        The billing (without limits), or None when nothing usable was carried.
    """
    if not isinstance(carried, Mapping) or "payer" not in carried:
        return None
    payer = carried.get("payer")
    payer = str(payer) if isinstance(payer, str) and payer and not is_principal_id(payer) else None
    kind = carried.get("kind") if carried.get("kind") in RUN_KINDS else None
    team_id = carried.get("team_id")
    request_id = carried.get("request_id")
    return RunBilling(
        payer=payer,
        request_id=str(request_id) if isinstance(request_id, str) and request_id else str(uuid.uuid4()),
        kind=kind,
        team_id=str(team_id) if isinstance(team_id, str) and team_id else None,
    )


@contextmanager
def counted_without_limits() -> Iterator[None]:
    """Count the block's model calls to the run in progress, but never refuse them at its limits.

    For a check that guards the run's own output, the guardrail judge:
    refused at the limit, it would let the answer that crossed it out
    unjudged, or block a paid answer with the guardrail's message instead of
    the limit's stop. Its usage still bills the run's payer, kind and
    workspace, as one request with the run.
    """
    outer = _current.get()
    if outer is None or outer.limits is None:
        yield
        return
    token = _current.set(replace(outer, limits=None))
    try:
        yield
    finally:
        _current.reset(token)


def published_access_payer(agent: Mapping[str, Any]) -> Optional[str]:
    """Who pays for outside traffic on this agent: its API key, widget, webhook and public link.

    The one place that answers it: the agent's published-access payer
    (``access_payer_id``, set when a team Admin turns outside access on or by a
    move), else the owner when the owner is a person. A team principal is
    never returned: a team agent with no published-access payer has none, and
    its outside traffic is refused.

    Args:
        agent: The agent row (``user_id``, ``access_payer_id``) or the legacy shape (``user``).

    Returns:
        The payer's user id, or None when nobody pays.
    """
    explicit = agent.get("access_payer_id")
    if explicit and not is_principal_id(explicit):
        return str(explicit)
    owner = agent.get("user_id") or agent.get("user") or None
    if owner and not is_principal_id(owner):
        return str(owner)
    return None


def agent_payer_and_team(
    agent_id: Optional[str] = None, api_key: Optional[str] = None
) -> Tuple[Optional[str], Optional[str]]:
    """Who pays for the outside traffic of the agent with this id (or key), and the team that owns it.

    Args:
        agent_id: The agent's id.
        api_key: The agent's key, used when no id is given.

    Returns:
        ``(payer, team_id)``: :func:`published_access_payer` of the agent and
        its team (None for a personal agent); both None when no such agent exists.
    """
    if agent_id and looks_like_uuid(str(agent_id)):
        clause, params = "id = CAST(:v AS uuid)", {"v": str(agent_id)}
    elif api_key:
        clause, params = "key = :v", {"v": str(api_key)}
    else:
        return None, None
    with db_readonly() as conn:
        row = conn.execute(
            text(f"SELECT user_id, access_payer_id FROM agents WHERE {clause}"), params
        ).fetchone()
    if row is None:
        return None, None
    agent = dict(row._mapping)
    return published_access_payer(agent), team_of_principal(agent.get("user_id"))


def agent_access_payer(agent_id: Optional[str] = None, api_key: Optional[str] = None) -> Optional[str]:
    """:func:`published_access_payer` of the agent with this id (or key), read from the database.

    Args:
        agent_id: The agent's id.
        api_key: The agent's key, used when no id is given.

    Returns:
        The payer, or None when nobody pays or no such agent exists.
    """
    return agent_payer_and_team(agent_id, api_key)[0]


def payer_for(identity: Optional[str], agent_id: Optional[str] = None) -> Optional[str]:
    """Who pays for work that runs as ``identity`` outside any run that set a payer.

    A person pays for their own work. Work that runs as a team principal (a
    team agent reached by its key, or a conversation that traffic left) bills
    the agent's published-access payer.

    Args:
        identity: The user id the work runs as.
        agent_id: The agent it runs through, if any.

    Returns:
        A person's id, or None when nobody can be billed.
    """
    if not identity:
        return None
    if not is_principal_id(identity):
        return str(identity)
    return agent_access_payer(agent_id)


def connection_payer(conn: Any, row: Mapping[str, Any], *, checks: Optional[Any] = None) -> Optional[str]:
    """Who pays for a scheduled sync of a connection's sources, read at run time.

    A team's connection bills the person who connected it, unless its account
    is paused (:data:`~docsgpt.quotas.pause.ACCOUNT_PAUSES`): then nobody does
    and nothing runs. Their allowance is not checked here (a run checks it as
    it bills). A personal connection bills its owner.

    Args:
        conn: Open connection.
        row: The ``connector_sessions`` row (``user_id``, ``connected_by``).
        checks: The request's :class:`~docsgpt.quotas.pause.PayerChecks`; a fresh one when None.

    Returns:
        A person's id, or None when nobody can be billed.
    """
    # Imported here: the pause module reads the published-access payer from this one.
    from docsgpt.quotas.pause import connection_pause

    owner = row.get("user_id")
    if not is_principal_id(owner):
        return str(owner) if owner else None
    if connection_pause(conn, row, checks=checks) is not None:
        return None
    return str(row["connected_by"])

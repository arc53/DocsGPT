"""Who a request asks, worked out when it is made, and whether someone may still answer it.

The node's ``ask`` names a rule (``starter``, ``roles`` with ``admin`` or
``editor``, or named ``people``); :func:`resolve_asked` turns it into user
ids, in the workspace the workflow or agent lives in:

* **Personal** asks one person: whoever started the run, or, for a run nobody
  started in the app (webhook, agent key, widget, public link), the owner.
  Roles and people mean nothing there and read as ``starter``.
* **A team**, ``starter``: the person who started the run (a schedule's: who
  set it) while they are in the team; outside access, or a starter who left,
  asks the team's Admins (and owner).
* **A team**, ``roles``: the owner and the members holding the role or a
  stronger one. The starter is among them when they hold it.
* **A team**, ``people``: the named people still in the team (owner or a
  member of any role).

When a rule finds nobody (everyone named has left) the team's Admins are
asked, so a request never waits on nobody. The rule as applied is stored on
the request (``ask``) and re-checked at answer time (:func:`may_answer`):
still in the team, and for ``roles`` still holding the role; in Personal, a
starter the agent was shared with must still be able to use it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

from sqlalchemy import Connection, text

from docsgpt.agents.workflows.schemas import ASK_ROLES
from docsgpt.storage.db.repositories.teams import TeamsRepository
from docsgpt.storage.db.session import db_readonly
from docsgpt.workspaces.principal import is_principal_id
from docsgpt.workspaces.roles import role_at_least, team_role_for

#: Triggers where nobody started the run in the app: the team's Admins (Personal: the owner) are asked.
OUTSIDE_TRIGGERS = frozenset({"webhook", "api"})


@dataclass(frozen=True)
class Asked:
    """The people a request asks, and the rule that picked them.

    Attributes:
        user_ids: The person ids, sorted; never empty.
        ask: The rule as applied: ``{mode, role?, people?, configured_mode}``. ``mode`` may differ from the
            node's (``configured_mode``) when the node's rule could not apply, e.g. ``starter`` on a webhook
            run of a team asks Admins and is stored as ``roles`` / ``admin``.
    """

    user_ids: list[str]
    ask: dict = field(default_factory=dict)


def _setting(ask: Any, key: str, default: Any = None) -> Any:
    if isinstance(ask, dict):
        return ask.get(key, default)
    return getattr(ask, key, default)


def _people(value: Any) -> list[str]:
    return [p for p in value or [] if isinstance(p, str) and p and not is_principal_id(p)]


def resolve_asked(
    conn: Connection,
    ask: Any,
    *,
    team_id: Optional[str],
    owner_id: str,
    starter_id: Optional[str],
    trigger: str,
) -> Asked:
    """Turn a node's ``ask`` into the people asked.

    Args:
        conn: Open connection.
        ask: The node's ``ask`` (a dict or ``AskPersonAsk``): ``mode``, ``role``, ``people``.
        team_id: The workspace's team, or None for Personal.
        owner_id: The workflow's (or agent's) owner: the Personal owner, or the team's principal.
        starter_id: The person who started the run; for a schedule, who set it. None for outside access.
        trigger: ``app``, ``schedule``, ``webhook`` or ``api``.

    Returns:
        Asked: The people and the rule as applied.
    """
    configured = _setting(ask, "mode", "starter") or "starter"
    starter = starter_id if starter_id and not is_principal_id(starter_id) else None
    if trigger in OUTSIDE_TRIGGERS:
        starter = None

    if not team_id:
        person = starter or (owner_id if not is_principal_id(owner_id) else None)
        return Asked([person] if person else [], {"mode": "starter", "configured_mode": configured})

    teams = TeamsRepository(conn)
    if configured == "roles":
        role = _setting(ask, "role", "admin") if _setting(ask, "role", "admin") in ASK_ROLES else "admin"
        user_ids = teams.ids_at_least(str(team_id), role)
        if user_ids:
            return Asked(user_ids, {"mode": "roles", "role": role, "configured_mode": configured})
    elif configured == "people":
        in_team = set(teams.ids_at_least(str(team_id), "viewer"))
        user_ids = sorted({p for p in _people(_setting(ask, "people")) if p in in_team})
        if user_ids:
            return Asked(user_ids, {"mode": "people", "people": user_ids, "configured_mode": configured})
    elif starter and team_role_for(conn, starter, team_id) is not None:
        return Asked([starter], {"mode": "starter", "configured_mode": configured})
    return Asked(teams.admin_ids(str(team_id)), {"mode": "roles", "role": "admin", "configured_mode": configured})


def people_outside_team(team_id: str, people: Iterable[str], conn: Optional[Connection] = None) -> Optional[list[str]]:
    """Which of ``people`` are not in the team (its owner, or a member of any role).

    The check both Ask a Person steps (``ask_person_scope_errors``) and tool approvals
    (``unattended_approvals.scope_errors``) run on save; each words its own refusal.

    Args:
        team_id: The team.
        people: The person ids to check.
        conn: An open connection to read the team with; a read-only one is opened when not given.

    Returns:
        The ids outside the team, sorted and once each; None when the team could not be read (the caller then
        refuses the newly named people).
    """
    try:
        if conn is not None:
            in_team = set(TeamsRepository(conn).ids_at_least(str(team_id), "viewer"))
        else:
            with db_readonly() as read_conn:
                in_team = set(TeamsRepository(read_conn).ids_at_least(str(team_id), "viewer"))
    except Exception:
        logging.getLogger(__name__).warning("Could not read team %s to check the people named", team_id, exc_info=True)
        return None
    return sorted({p for p in people if p not in in_team})


def forget_ask_people(ask: Any, personal: bool = False) -> bool:
    """Make an ``ask`` forget the people it names, in place: they are users of the workspace it leaves.

    Used when a workflow's Ask a Person step or an agent's tool approvals setting changes hands (export, a
    move, a template adopted). In a team ``people`` becomes ``roles`` with Admins: whom a run asks when none
    of the people named is left, and a setting a later save accepts (specific people naming nobody is
    refused). In Personal (``personal``) ``roles`` and ``people`` become ``starter``: nobody else is there to
    ask, and the builder can't change them.

    Args:
        ask: The ``ask`` mapping (anything else is left alone).
        personal: It lands in Personal.

    Returns:
        Whether anything changed.
    """
    if not isinstance(ask, dict):
        return False
    changed = False
    if ask.get("people"):
        ask["people"] = []
        changed = True
    if personal and ask.get("mode") in ("roles", "people"):
        ask["mode"] = "starter"
        changed = True
    elif not personal and ask.get("mode") == "people":
        ask["mode"], ask["role"] = "roles", "admin"
        changed = True
    return changed


def may_answer(conn: Connection, request: dict, user_id: Optional[str]) -> bool:
    """Whether a person may answer a request now: asked, and still allowed.

    Asked means in ``asked_user_ids``. Still allowed: in Personal, any
    request, except that one asking its starter, who is not the owner (an
    agent shared with them), needs them to still be able to use its agent
    (:func:`starter_still_uses_agent`); in a team, still in it (its owner, or
    a member), and for a ``roles`` request still holding that role or a
    stronger one. Whether the request is still open is the claim's business
    (``PersonRequestsRepository.claim_answer``). The same rule as
    ``person_requests.may_answer_sql``.

    Args:
        conn: Open connection.
        request: The ``person_requests`` row.
        user_id: The person.

    Returns:
        bool: True when they may answer.
    """
    if not user_id or is_principal_id(user_id) or user_id not in (request.get("asked_user_ids") or []):
        return False
    team_id = request.get("team_id")
    if not team_id:
        return starter_still_uses_agent(conn, request, user_id)
    role = team_role_for(conn, user_id, team_id)
    if role is None:
        return False
    ask = request.get("ask") or {}
    if ask.get("mode") == "roles":
        return role_at_least(role, ask.get("role") or "admin")
    return True


def lock_answer_rights(conn: Connection, request: dict, user_id: str) -> None:
    """Hold the rows :func:`may_answer` reads for this person until the transaction ends.

    Taken before :func:`may_answer` in the transaction that records the
    answer, so a demotion, removal or unshare either committed first (and
    the check sees it) or waits until the answer has committed: never an
    answer recorded on a right already taken away. ``FOR SHARE`` blocks
    their ``UPDATE`` and ``DELETE`` only; answers do not wait on each other.

    A team request: the person's ``team_members`` rows in that team. A
    Personal request :func:`starter_still_uses_agent` checks: the agent's
    row (a move or a delete), its grants and team shares (an unshare), and
    the person's ``team_members`` rows (leaving the team it reaches them
    through). Nothing for any other Personal request.

    Args:
        conn: The answer's open transaction.
        request: The ``person_requests`` row.
        user_id: Who answers.
    """
    team_id = request.get("team_id")
    if team_id:
        conn.execute(
            text("SELECT 1 FROM team_members WHERE team_id = CAST(:t AS uuid) AND user_id = :u FOR SHARE"),
            {"t": str(team_id), "u": user_id},
        )
        return
    if not _starter_access_applies(request, user_id):
        return
    params = {"a": str(request["agent_id"]), "u": user_id}
    for statement in (
        "SELECT 1 FROM agents WHERE id = CAST(:a AS uuid) FOR SHARE",
        "SELECT 1 FROM team_resource_grants WHERE resource_type = 'agent' AND resource_id = CAST(:a AS uuid) "
        "FOR SHARE",
        "SELECT 1 FROM team_item_shares WHERE resource_type = 'agent' AND resource_id = CAST(:a AS uuid) FOR SHARE",
        "SELECT 1 FROM team_members WHERE user_id = :u FOR SHARE",
    ):
        conn.execute(text(statement), params)


def _starter_access_applies(request: dict, user_id: str) -> bool:
    """Whether :func:`starter_still_uses_agent` checks this person: the starter, not the owner, of an agent's run."""
    agent_id = request.get("agent_id")
    return bool(agent_id) and user_id == request.get("starter_id") and user_id != request.get("owner_id")


def starter_still_uses_agent(conn: Connection, request: dict, user_id: str) -> bool:
    """Whether a Personal request's starter may still use its agent, when that is who answers.

    In Personal a request asks whoever started the run, so someone chatting
    with an agent another person shared with them answers its steps. They may
    only while the agent still reaches them (``resource_access.resolve``
    gives them ``use``): unsharing it, or their leaving the team it is shared
    with, stops them. Anyone else answering, the owner, and a request with no
    agent (the builder's Preview, or an agent since deleted) are not checked
    here. The same rule as ``person_requests.starter_uses_agent_sql``.

    Args:
        conn: Open connection.
        request: The ``person_requests`` row.
        user_id: Who answers.

    Returns:
        bool: False only when ``user_id`` is the starter and can no longer use the agent.
    """
    if not _starter_access_applies(request, user_id):
        return True
    from docsgpt.api.user.resource_access import resolve

    access = resolve(conn, "agent", str(request["agent_id"]), user_id)
    return access is not None and access.can("use")


def may_view(conn: Connection, request: dict, user_id: Optional[str]) -> bool:
    """Whether a person may read a request: asked or its starter, and still in its workspace.

    Someone asked who has since lost the role may still read what they were asked (and see who answered);
    only answering needs :func:`may_answer`.

    Args:
        conn: Open connection.
        request: The ``person_requests`` row.
        user_id: The person.

    Returns:
        bool: True when they may read it.
    """
    if not user_id or is_principal_id(user_id):
        return False
    if user_id not in (request.get("asked_user_ids") or []) and user_id != request.get("starter_id"):
        return False
    team_id = request.get("team_id")
    return not team_id or team_role_for(conn, user_id, team_id) is not None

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
still in the team, and for ``roles`` still holding the role.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from sqlalchemy import Connection

from docsgpt.storage.db.repositories.teams import TeamsRepository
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
        role = _setting(ask, "role", "admin") if _setting(ask, "role", "admin") in ("admin", "editor") else "admin"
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


def may_answer(conn: Connection, request: dict, user_id: Optional[str]) -> bool:
    """Whether a person may answer a request now: asked, and still allowed.

    Asked means in ``asked_user_ids``. Still allowed: any request in Personal;
    in a team, still in it (its owner, or a member), and for a ``roles``
    request still holding that role or a stronger one. Whether the request is
    still open is the claim's business (``PersonRequestsRepository.claim_answer``).
    The same rule as ``person_requests.may_answer_sql``.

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
        return True
    role = team_role_for(conn, user_id, team_id)
    if role is None:
        return False
    ask = request.get("ask") or {}
    if ask.get("mode") == "roles":
        return role_at_least(role, ask.get("role") or "admin")
    return True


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

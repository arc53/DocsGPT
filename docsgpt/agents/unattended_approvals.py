"""The agent setting for a tool call that needs approval when nobody is in the chat.

A scheduled, webhook or API run has nobody to approve a gated action in the
chat. Stored on the agent in ``agents.config.unattended_approvals``
(``guardrails.config.UnattendedApprovals``)::

    {"mode": "deny" | "ask",
     "ask": {"mode": "starter" | "roles" | "people", "role": "admin", "people": [<user id>]},
     "wait": "1h" | "1d" | "3d" | "7d" | "30d"}

``deny`` (the default; a missing or unreadable setting reads as ``deny``)
keeps today's behaviour: the call is refused and the run goes on. ``ask``
makes a ``tool`` request in Activity instead and the run waits
(``person_requests.tool_pause``). ``ask`` takes the Ask a Person step's shape:
``starter`` is whoever set the schedule, else the team's Admins (a webhook or
API run, or a setter who left); ``roles`` the team's Admins; ``people`` the
named people still in the team. In Personal the owner is always asked.

Only an agent whose turn can stop and carry on later asks (classic and
agentic). A research agent's steps and a workflow's agent steps keep
denying (see ``ASKING_AGENT_TYPES``).
"""

from __future__ import annotations

import copy
import logging
from typing import Any, List, Mapping, Optional

from docsgpt.guardrails.config import UnattendedApprovals, unattended_approvals_of
from docsgpt.workspaces.principal import team_of_principal

logger = logging.getLogger(__name__)

#: The config key the setting lives under.
SETTING_KEY = "unattended_approvals"

#: Agent types whose turn can pause at a tool call and carry on from a saved state (``BaseAgent.gen_continuation``).
#: An unset type is classic.
ASKING_AGENT_TYPES = frozenset({"classic", "agentic"})


def _agent_type(agent: Mapping[str, Any]) -> str:
    return (str(agent.get("agent_type") or "").strip().lower()) or "classic"


def asking_setting(agent: Optional[Mapping[str, Any]]) -> Optional[UnattendedApprovals]:
    """The agent's setting when its unattended runs ask for approval, else None (they deny).

    Args:
        agent: The agent row (``config`` and ``agent_type`` are read).

    Returns:
        The setting when it is ``ask`` and the agent's turn can pause; None otherwise.
    """
    if not isinstance(agent, Mapping) or _agent_type(agent) not in ASKING_AGENT_TYPES:
        return None
    setting = unattended_approvals_of(agent.get("config") if isinstance(agent.get("config"), dict) else None)
    if setting is None or setting.mode != "ask":
        return None
    return setting


def forget_named_people(config: Any) -> Any:
    """``config`` without the people the setting names: they are this workspace's users.

    Used when the agent leaves its workspace (export, a move to another
    workspace), as an Ask a Person step forgets its ``ask.people``. The mode
    is kept; until someone names people again the run asks the team's Admins.

    Args:
        config: A stored ``agents.config`` (or None).

    Returns:
        A copy with ``ask.people`` emptied, or ``config`` itself when it names nobody.
    """
    if not isinstance(config, dict):
        return config
    setting = config.get(SETTING_KEY)
    ask = setting.get("ask") if isinstance(setting, dict) else None
    if not isinstance(ask, dict) or not ask.get("people"):
        return config
    out = copy.deepcopy(config)
    out[SETTING_KEY]["ask"]["people"] = []
    return out


def _people(setting: Any) -> List[str]:
    ask = setting.get("ask") if isinstance(setting, dict) else None
    people = ask.get("people") if isinstance(ask, dict) else None
    return [p for p in people or [] if isinstance(p, str) and p]


def scope_errors(config: Any, owner_id: Optional[str], conn: Any = None, *, stored: Any = None) -> List[str]:
    """Whom the setting may ask, given the agent's owner (the rule an Ask a Person step follows).

    In Personal only the owner is asked, so ``roles`` and ``people`` are
    refused. In a team, ``people`` must name someone, and everyone newly named
    must be in the team (its owner or a member of any role); someone named
    before who has since left does not block an unrelated save (the run then
    skips them). A ``deny`` setting is never checked.

    Args:
        config: The normalized ``agents.config`` being saved.
        owner_id: The agent's owner: a person (Personal) or a team's principal.
        conn: An open connection to read the team with; one is opened when needed and not given.
        stored: The agent's stored config on an update (its named people are not checked again).

    Returns:
        One message per problem.
    """
    setting = config.get(SETTING_KEY) if isinstance(config, dict) else None
    if not isinstance(setting, dict) or setting.get("mode") != "ask" or not owner_id:
        return []
    ask = setting.get("ask") if isinstance(setting.get("ask"), dict) else {}
    mode = ask.get("mode") or "starter"
    team_id = team_of_principal(owner_id)
    if team_id is None:
        if mode in ("roles", "people"):
            return [
                "In Personal the agent's owner is asked to approve its tool calls. "
                "Move the agent to a team to ask other people."
            ]
        return []
    if mode != "people":
        return []
    people = _people(setting)
    if not people:
        return ["Tool approvals ask specific people but name nobody"]
    known = set(_people(stored.get(SETTING_KEY)) if isinstance(stored, dict) else [])
    new = [p for p in people if p not in known]
    if not new:
        return []
    from docsgpt.storage.db.repositories.teams import TeamsRepository

    try:
        if conn is not None:
            in_team = set(TeamsRepository(conn).ids_at_least(team_id, "viewer"))
        else:
            from docsgpt.storage.db.session import db_readonly

            with db_readonly() as read_conn:
                in_team = set(TeamsRepository(read_conn).ids_at_least(team_id, "viewer"))
    except Exception:
        logger.warning("Could not read team %s to check who approves tool calls", team_id, exc_info=True)
        return []
    outside = sorted(p for p in new if p not in in_team)
    if outside:
        return [f"Tool approvals name people who are not in the team: {', '.join(outside)}"]
    return []

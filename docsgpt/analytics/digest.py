"""The weekly Insights summary: what is new, what is changing and where the docs fall short, per agent.

A beat task once a week (``analytics_gap_digest``) for each agent whose analytics is on and whose summary is not
turned off (``analytics.digest``, on unless saved off). One notification per agent and recipient, kind
``insights_digest``, titled with the agent's name; the app adds the heading in the reader's language. The body is
owner text and numbers behind language-free marks, so it reads in any language:

* ``✦ SSO setup 41``: a discovered topic first seen this week, with its questions;
* ``↑ API rate limits +140%`` / ``↓ Webhooks -60%``: a topic (the owner's or a discovered one) rising or falling
  against earlier weeks (``docsgpt.analytics.trends``). A rise from zero shows this week's count (``↑ Billing 12``).
* ``⚠ install 1.6``: the topics with the most expected docs gaps, or the agent's total without topics.

Open goes to the agent's Insights page, at its discovered topics when the summary names one, else at its docs gaps
when it names them.
A week with nothing to say sends nothing. Recipients are everyone who may edit the agent: its owner, every team
editor its owner shared it with, or, for a team's agent, the team's editors, admins and owner; each is checked
with ``resource_access.resolve`` as the page itself would be.
"""

from __future__ import annotations

import datetime
import logging
from dataclasses import dataclass
from typing import Any, List, Optional

from sqlalchemy import Connection, text

from docsgpt.analytics import emerging, schema, trends
from docsgpt.core.settings import settings
from docsgpt.storage.db.repositories.conversation_labels import ConversationLabelsRepository
from docsgpt.storage.db.session import db_readonly

logger = logging.getLogger(__name__)

KIND = "insights_digest"
DAYS = 7
#: Names per line of the summary.
NEW_SHOWN = 2
CHANGES_SHOWN = 2
FALLING_SHOWN = 1
GAPS_SHOWN = 3
NEW_MARK, RISING_MARK, FALLING_MARK, GAP_MARK = "✦", "↑", "↓", "⚠"


def _count(value: float) -> str:
    return f"{value:.1f}" if value < 10 else f"{value:.0f}"


def _percent(change: float) -> str:
    value = max(-100, min(999, round(change * 100)))
    return f"+{value}%" if value >= 0 else f"{value}%"


def editor_ids(conn: Connection, agent: dict) -> List[str]:
    """Everyone who may edit ``agent`` right now, sorted.

    Candidates are its owner and the editors of the teams it is shared with as ``editor`` (or, for a team's agent,
    the team's editors and up), less deactivated accounts; each is kept only if
    :func:`docsgpt.api.user.resource_access.resolve` lets them edit it, which leaves out a grant that stopped
    counting.
    """
    from docsgpt.api.user.resource_access import resolve
    from docsgpt.storage.db.repositories.team_scope import live_grant_sql
    from docsgpt.storage.db.repositories.teams import TeamsRepository
    from docsgpt.workspaces.principal import is_principal_id, team_of_principal

    owner = str(agent.get("user_id") or "")
    agent_id = str(agent["id"])
    if is_principal_id(owner):
        team_id = team_of_principal(owner)
        candidates = set(TeamsRepository(conn).ids_at_least(team_id, "editor")) if team_id else set()
    else:
        rows = conn.execute(
            text(
                f"""
                SELECT DISTINCT m.user_id FROM team_resource_grants g
                JOIN team_members m ON m.team_id = g.team_id
                WHERE g.resource_type = 'agent' AND g.resource_id = CAST(:id AS uuid) AND g.access_level = 'editor'
                  AND (g.target_user_id IS NULL OR g.target_user_id = m.user_id) AND {live_grant_sql('agent')}
                """
            ),
            {"id": agent_id},
        ).fetchall()
        candidates = {owner} | {str(row[0]) for row in rows}
    from docsgpt.storage.db.repositories.users import UsersRepository

    # A deactivated account keeps its team role, which ``resolve`` reads, and its push subscriptions.
    candidates = {c for c in candidates if c}
    candidates -= UsersRepository(conn).deactivated_among(candidates)
    out = []
    for user_id in sorted(candidates):
        try:
            access = resolve(conn, "agent", agent_id, user_id)
        except Exception:  # noqa: BLE001 - one unreadable account is left out, not the whole summary
            logger.warning("Insights summary: could not check access of a recipient", exc_info=True)
            continue
        if access is not None and access.can("edit"):
            out.append(user_id)
    return out


@dataclass(frozen=True)
class _Change:
    """A topic trend and its source, used to link the summary to the topics actually shown."""

    trend: str
    name: str
    change: Optional[float]
    questions: float
    discovered: bool

    def order(self) -> tuple[bool, float, str]:
        """Keep the largest percentage changes first, then rank rises from zero by question count."""
        if self.change is None:
            return True, -self.questions, self.name
        return False, -abs(self.change), self.name

    def item(self) -> str:
        """Show the current count when a zero baseline makes the percentage undefined."""
        mark = RISING_MARK if self.trend == trends.RISING else FALLING_MARK
        amount = _percent(self.change) if self.change is not None else _count(self.questions).removesuffix(".0")
        return f"{mark} {self.name} {amount}"


def summary(conn: Connection, agent: dict, now: datetime.datetime) -> Optional[tuple[str, str]]:
    """Build one agent's weekly summary and link to the section it mentions.

    Args:
        conn: Database connection for the agent's topics and docs gaps.
        agent: Agent record with its current analytics settings.
        now: End of the seven-day reporting window.

    Returns:
        The notification body and URL, or None for a quiet week.
    """
    agent_id = str(agent["id"])
    found = emerging.discovered(conn, agent, now)
    named = [t for t in found["topics"] if t["name"] and not t["promoted_topic_id"]]
    new = [t for t in named if t["status"] == emerging.NEW][:NEW_SHOWN]
    changes = [_Change(t["status"], t["name"], t["change"], t["questions"], discovered=True) for t in named]
    changes += [_Change(f["trend"], name, f["change"], f["questions"], discovered=False)
                for name, f in emerging.owner_topic_trends(conn, agent, now).items()]
    rising = sorted((c for c in changes if c.trend == trends.RISING), key=_Change.order)[:CHANGES_SHOWN]
    falling = sorted((c for c in changes if c.trend == trends.FALLING and c.change is not None),
                     key=_Change.order)[:FALLING_SHOWN]
    shown = rising + falling
    gaps = ConversationLabelsRepository(conn).docs_gaps(agent_id, schema.SCHEMA_HASH,
                                                        now - datetime.timedelta(days=DAYS), now)
    top = sorted(gaps["topics"].items(), key=lambda kv: (-kv[1], kv[0]))
    top = [(name, value) for name, value in top if name != schema.NONE_OPTION and value >= 0.5][:GAPS_SHOWN]
    parts = [f"{NEW_MARK} {t['name']} {t['questions']}" for t in new]
    parts += [c.item() for c in shown]
    if top:
        parts += [f"{GAP_MARK} {name} {_count(value)}" for name, value in top]
    elif gaps["expected"] >= 0.5:
        parts.append(f"{GAP_MARK} {_count(gaps['expected'])}")
    if not parts:
        return None
    discovered_named = bool(new) or any(c.discovered for c in shown)
    anchor = "#discovered-topics" if discovered_named else ("#docs-gaps" if gaps["expected"] >= 0.5 else "")
    return " · ".join(parts), f"/agents/manage/insights/{agent_id}{anchor}"


def send(now: Optional[datetime.datetime] = None) -> dict:
    """Send every due agent's summary; see the module docstring.

    Returns:
        ``{"sent": notifications, "agents": agents with a summary}``, or ``{"skipped": reason}``.
    """
    from docsgpt.analytics.tasks import enabled
    from docsgpt.notifications.notify import notify_user
    from docsgpt.storage.db.repositories.agents import AgentsRepository

    if not enabled():
        return {"skipped": "disabled"}
    if not settings.POSTGRES_URI:
        return {"skipped": "POSTGRES_URI not set"}
    now = now or datetime.datetime.now(datetime.timezone.utc)
    reports: List[tuple[dict, str, str, List[str]]] = []
    with db_readonly() as conn:
        for row in ConversationLabelsRepository(conn).digest_agents():
            try:
                agent = AgentsRepository(conn).get_by_id(row["id"])
                found: Any = summary(conn, agent, now) if agent else None
                if found:
                    reports.append((agent, *found, editor_ids(conn, agent)))
            except Exception:  # noqa: BLE001 - one agent's failure must not cost the others their summary
                logger.exception("Insights summary failed for agent %s", row.get("id"))
    sent = 0
    for agent, body, url, recipients in reports:
        for user_id in recipients:
            notify_user(user_id=user_id, conversation_id=None, kind=KIND, title=agent["name"], body=body, url=url,
                        subject=str(agent["id"]))
            sent += 1
    return {"sent": sent, "agents": len(reports)}

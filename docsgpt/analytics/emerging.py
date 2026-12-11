"""What is new and what is changing in an agent's traffic: the figures Insights' discovered topics and topic trends
show, and the weekly summary names.

Both kinds of topic get a trend (``docsgpt.analytics.trends``) from weekly counts: the 7 days up to now against
the ``ANALYTICS_TREND_WEEKS`` weeks before them, cut to the weeks the agent has data for, so a new agent's first
busy week is never a rise. The owner's topics count expected questions (sums of ``topic_effective``
probabilities); discovered topics count the questions put in them. A discovered topic first seen in the last 7
days is ``new``. Discovered topics show only once they span ``ANALYTICS_DISCOVERY_MIN_CONVERSATIONS``
conversations, the floor that keeps rare questions, which could point at one person, out of the list.
"""

from __future__ import annotations

import datetime
from typing import Any, Dict, List, Optional

from sqlalchemy import Connection

from docsgpt.analytics import schema, trends
from docsgpt.analytics.insights import MIN_SAMPLE
from docsgpt.core.settings import settings
from docsgpt.storage.db.repositories.conversation_labels import ConversationLabelsRepository
from docsgpt.storage.db.repositories.discovered_topics import DiscoveredTopicsRepository

NEW = "new"
#: Example questions shown per discovered topic.
EXAMPLES = 3
WEEK = datetime.timedelta(days=7)


def history_weeks(oldest: Optional[datetime.datetime], now: datetime.datetime, weeks: int) -> int:
    """How many whole weeks before the current one have data, at most ``weeks``.

    Args:
        oldest: The time of the oldest row, or None when there is none.
        now: The end of the current week.
        weeks: The most weeks a trend reads.
    """
    if oldest is None:
        return 0
    return max(0, min(weeks, int((now - WEEK - oldest) / WEEK)))


def _trend(counts: List[float], available: int) -> Dict[str, Any]:
    history = counts[1:1 + available]
    return {
        "questions": counts[0],
        "history": history,
        "change": trends.change(counts[0], history),
        "trend": trends.classify(counts[0], history, settings.ANALYTICS_TREND_MIN_QUESTIONS),
    }


def owner_topic_trends(conn: Connection, agent_id: str, now: datetime.datetime) -> Dict[str, Dict[str, Any]]:
    """Each of the agent's topics (and folders) its questions were sorted into: this week, history and trend.

    Returns:
        ``{name: {"questions", "history", "change", "trend"}}``; "none of these" is left out.
    """
    weeks = settings.ANALYTICS_TREND_WEEKS
    data = ConversationLabelsRepository(conn).topic_weeks(agent_id, schema.SCHEMA_HASH, now, weeks)
    available = history_weeks(data["oldest"], now, weeks)
    return {name: _trend(counts, available) for name, counts in data["topics"].items()
            if name != schema.NONE_OPTION}


def unavailable_reason(conn: Connection, agent: Optional[dict]) -> Optional[str]:
    """Why an agent has no discovered topics to show, or None when discovery runs for it.

    Returns:
        ``disabled`` (the operator's switch, or analytics off for the instance), ``no_pgvector`` (migration 0075
        found no pgvector), ``agent_off`` (the agent's own analytics switch), or None.
    """
    from docsgpt.analytics.discover import enabled

    if not enabled():
        return "disabled"
    if not DiscoveredTopicsRepository(conn).available():
        return "no_pgvector"
    analytics = ((agent or {}).get("config") or {}).get("analytics") or {}
    if analytics.get("enabled") is False:
        return "agent_off"
    return None


def discovered(conn: Connection, agent: dict, now: datetime.datetime) -> Dict[str, Any]:
    """An agent's discovered topics as Insights shows them; see the module docstring.

    Returns:
        ``reason`` (see :func:`unavailable_reason`; the rest is empty when set), ``grouped_at`` (the last
        grouping, None before the first), ``weeks`` (of history a trend reads), ``week`` (this week's
        ``questions`` and ``unassigned``) and ``topics``: per topic its ``id``, ``name`` (None until named),
        ``description``, ``examples``, ``status`` (``new``, ``rising``, ``falling`` or ``steady``), ``questions``
        this week, ``history``, ``change``, ``not_answered`` (the rate over the window, None under
        ``MIN_SAMPLE`` labelled answers), ``first_seen`` and ``promoted_topic_id``.
    """
    reason = unavailable_reason(conn, agent)
    out: Dict[str, Any] = {"reason": reason, "grouped_at": None, "weeks": 0,
                           "week": {"questions": 0, "unassigned": 0}, "topics": []}
    if reason:
        return out
    agent_id = str(agent["id"])
    model = settings.ANALYTICS_DISCOVERY_MODEL
    repo = DiscoveredTopicsRepository(conn)
    weeks = settings.ANALYTICS_TREND_WEEKS
    counts = repo.weekly_counts(agent_id, model, now, weeks)
    available = history_weeks(counts["oldest"], now, weeks)
    out["weeks"] = available
    out["week"] = {"questions": counts["total"][0], "unassigned": counts["unassigned"][0]}
    out["grouped_at"] = repo.grouped_at(agent_id, model)
    # The floor reads the conversations each topic still has questions from: deleting conversations takes a topic
    # under it, whatever its last grouping counted.
    live = repo.live_conversations(agent_id, model)
    rows = [t for t in repo.topics(agent_id, model)
            if live.get(t["id"], 0) >= settings.ANALYTICS_DISCOVERY_MIN_CONVERSATIONS
            and any(counts["topics"].get(t["id"], []))]
    if not rows:
        return out
    since = now - datetime.timedelta(days=settings.ANALYTICS_DISCOVERY_WINDOW_DAYS)
    answered = repo.not_answered(agent_id, model, since, schema.SCHEMA_HASH)
    examples = repo.examples([t["id"] for t in rows], EXAMPLES)
    topics = []
    for t in rows:
        figures = _trend([float(c) for c in counts["topics"][t["id"]]], available)
        labelled = answered.get(t["id"], {"expected": 0.0, "labelled": 0})
        new = t["first_seen"] is not None and t["first_seen"] >= now - WEEK
        topics.append({
            "id": t["id"],
            "name": t["name"],
            "description": t["description"] or "",
            "examples": examples.get(t["id"], []),
            "status": NEW if new else figures["trend"],
            "questions": int(figures["questions"]),
            "history": [int(c) for c in figures["history"]],
            "change": figures["change"],
            "not_answered": (labelled["expected"] / labelled["labelled"]
                             if labelled["labelled"] >= MIN_SAMPLE else None),
            "first_seen": t["first_seen"],
            "promoted_topic_id": t["promoted_topic_id"],
        })
    order = {NEW: 0, trends.RISING: 1, trends.STEADY: 2, trends.FALLING: 3}
    topics.sort(key=lambda t: (order[t["status"]], -t["questions"], (t["name"] or "").lower()))
    out["topics"] = topics
    return out

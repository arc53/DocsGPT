"""Knowledge syncs for Activity: when each of a user's sources syncs next.

Each source syncs at its own slot of its period (a day, a week, 30 days),
fixed by a hash of its id (``docsgpt/parser/sync_schedule.py``), and the
scheduler queues it at the first tick after that. So the times here are read
from the sources themselves, with the same rule the scheduler uses: nothing
is read from beat.

Sources of one frequency that sync close together are shown as one batch:
"Daily sync · 3 sources". Close together is the same hour, or the same day
in a window longer than :data:`HOURLY_WINDOW` (a month view).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import text
from sqlalchemy.engine import Connection

from docsgpt.parser import sync_schedule
from docsgpt.storage.db.base_repository import row_to_dict

logger = logging.getLogger(__name__)

#: Sync frequencies a source can be scheduled at.
FREQUENCIES = tuple(sync_schedule.PERIODS)

#: Sync events one frequency may add to a calendar window.
MAX_SLOTS_PER_FREQUENCY = 200

#: How late a next time may be and still count as about to run: the scheduler
#: runs every five minutes and queues a few sources at a time. Later than
#: this, the source is taken as overdue (beat behind or stopped).
LATE_GRACE = timedelta(minutes=15)

#: The longest calendar window whose syncs are batched by the hour; a longer one batches them by the day.
HOURLY_WINDOW = timedelta(days=8)

#: Remote loaders that can only read with a connection; mirrors
#: ``docsgpt.worker._CONNECTION_ONLY_LOADERS`` (a test keeps them equal).
CONNECTION_ONLY_LOADERS = frozenset({"linear"})


def next_sync_at(row: Dict[str, Any]) -> Optional[datetime]:
    """When a source's next scheduled sync is due (``sync_schedule.next_due``).

    Args:
        row: A source row with ``id``, ``sync_frequency``, ``metadata`` and ``date``.

    Returns:
        The time, in the past for a source the scheduler has not come to
        yet; None for a source that is not scheduled.
    """
    return sync_schedule.next_due(
        row.get("id"), row.get("sync_frequency"),
        scheduled_at=sync_schedule.scheduled_at(row.get("metadata")),
        synced_at=sync_schedule.parse_time(row.get("date")),
    )


def _bucket(at: datetime, size: timedelta) -> datetime:
    """The start of the hour, or of the UTC day, ``at`` falls in."""
    at = at.astimezone(timezone.utc)
    if size >= timedelta(days=1):
        return at.replace(hour=0, minute=0, second=0, microsecond=0)
    return at.replace(minute=0, second=0, microsecond=0)


def _blocked(row: Dict[str, Any], at: Optional[datetime] = None) -> bool:
    """Whether the sync worker would skip this source at its slot ``at`` (it needs a reconnect, or is paused).

    Mirrors ``sync_worker``: a source whose sync paused itself after failing
    (``docsgpt/parser/sync_health.py``), a connector source with no
    connection, a source whose connection needs signing in again, a
    connection-only loader whose connection was removed.

    A pause for repeated failures ends by itself: the worker tries the source
    again at its first slot once the wait is over (``retry_after``). At a
    slot from then on it is not blocked.

    Args:
        row: The source row.
        at: The slot asked about; left out, a pause counts whatever its wait.
    """
    from docsgpt.parser.sync_health import PAUSED_KEY, REPEATED_FAILURES, is_failure_pause

    source_type = row.get("type") or ""
    has_connection = bool(row.get("connection_id"))
    metadata = row.get("metadata")
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            metadata = {}
    pause = metadata.get(PAUSED_KEY) if isinstance(metadata, dict) else None
    if is_failure_pause(pause):
        retry_after = (
            sync_schedule.parse_time(pause.get("retry_after")) if pause.get("reason") == REPEATED_FAILURES else None
        )
        if at is None or retry_after is None or at < retry_after:
            return True
    if source_type.startswith("connector"):
        return not has_connection
    if has_connection and isinstance(metadata, dict) and metadata.get("sync_state") == "paused_reconnect":
        return True
    return source_type in CONNECTION_ONLY_LOADERS and not has_connection


def _members(conn: Connection, user_id: str, frequencies: List[str]) -> List[Dict[str, Any]]:
    """The user's sources that sync at any of ``frequencies``, by name."""
    return [
        row_to_dict(r)
        for r in conn.execute(
            text(
                """
                SELECT id, name, type, connection_id, metadata, sync_frequency, date
                FROM sources
                WHERE user_id = :user_id AND sync_frequency = ANY(:frequencies)
                ORDER BY name ASC
                """
            ),
            {"user_id": user_id, "frequencies": frequencies},
        ).fetchall()
    ]


def due_batches(
    conn: Connection,
    user_id: str,
    start: datetime,
    end: datetime,
) -> List[Dict[str, Any]]:
    """The user's sources whose next sync is due before ``end``, batched by frequency and hour.

    Args:
        conn: A read-only connection.
        user_id: Whose sources.
        start: The window start; an earlier time is overdue and still listed.
        end: The window end (exclusive).

    Returns:
        Items for Up next, soonest first: ``{kind: "sync", id, frequency,
        next_run_at, sources, blocked}``, where ``sources`` names the sources
        that sync and ``blocked`` the ones that need a reconnect first.
        ``next_run_at`` is the first of the batch's times.
    """
    batches: Dict[Tuple[str, datetime], List[Tuple[datetime, Dict[str, Any]]]] = {}
    for row in _members(conn, user_id, list(FREQUENCIES)):
        at = next_sync_at(row)
        if at is None or at >= end:
            continue
        if at.year < 2000:
            # No time to count from at all: due now.
            at = start
        batches.setdefault((row["sync_frequency"], _bucket(at, timedelta(hours=1))), []).append((at, row))
    items = []
    for (frequency, hour), members in batches.items():
        first = min(at for at, _ in members)
        items.append(
            {
                "kind": "sync",
                "id": f"sync:{frequency}:{hour.isoformat()}",
                "frequency": frequency,
                "next_run_at": first.isoformat(),
                "sources": [row.get("name") for at, row in members if not _blocked(row, at)],
                "blocked": [row.get("name") for at, row in members if _blocked(row, at)],
            }
        )
    items.sort(key=lambda item: (item["next_run_at"], item["id"]))
    return items


def calendar_slots(
    conn: Connection,
    user_id: str,
    start: datetime,
    end: datetime,
    *,
    now: datetime,
) -> List[Dict[str, Any]]:
    """The user's syncs as calendar events: each time a batch of sources syncs in the window.

    Only future times: a sync's outcome isn't recorded per run. A source
    whose next time is past by more than ``LATE_GRACE`` (beat behind or
    stopped) is planned from its next slot on; one less late is about to be
    queued and keeps its time.

    Args:
        conn: A read-only connection.
        user_id: Whose sources.
        start: Window start.
        end: Window end (exclusive).
        now: The current time.

    Returns:
        Events shaped like the calendar's schedule slots (``kind: "sync"``,
        ``schedule_id: "sync:<frequency>:<n>"`` as the series key of the
        sources that sync in the same hour (or day) of their period,
        ``state: "planned"``) plus ``frequency`` and ``sources``: ``{id, name,
        type, blocked, last_synced_at}`` per source. ``at`` is the first of
        the batch's times.
    """
    size = timedelta(hours=1) if end - start <= HOURLY_WINDOW else timedelta(days=1)
    batches: Dict[Tuple[str, datetime], List[Tuple[datetime, Dict[str, Any]]]] = {}
    for row in _members(conn, user_id, list(FREQUENCIES)):
        frequency = row["sync_frequency"]
        every = sync_schedule.period_of(frequency)
        at = next_sync_at(row)
        if at is None or every is None:
            continue
        if at < now - LATE_GRACE:
            # Overdue: the scheduler takes it when it gets to it, and its next slot is the next time known.
            at = sync_schedule.slot_at_or_after(row["id"], frequency, now)
        if at < start:
            at += every * -(-(start - at) // every)
        while at < end:
            batches.setdefault((frequency, _bucket(at, size)), []).append((at, row))
            at += every
    events = []
    counts: Dict[str, int] = {}
    for (frequency, bucket), members in sorted(batches.items(), key=lambda item: (item[0][1], item[0][0])):
        if counts.get(frequency, 0) >= MAX_SLOTS_PER_FREQUENCY:
            continue
        counts[frequency] = counts.get(frequency, 0) + 1
        every = sync_schedule.PERIODS[frequency]
        series = int(bucket.timestamp() // size.total_seconds()) % max(1, int(every / size))
        events.append(
            {
                "kind": "sync",
                "schedule_id": f"sync:{frequency}:{series}",
                "name": None,
                "agent_id": None,
                "agent_name": None,
                "frequent": False,
                "at": min(at for at, _ in members).isoformat(),
                "state": "planned",
                "frequency": frequency,
                "sources": [
                    {
                        "id": str(row["id"]),
                        "name": row.get("name"),
                        "type": row.get("type"),
                        "blocked": _blocked(row, at),
                        "last_synced_at": row.get("date"),
                    }
                    for at, row in sorted(members, key=lambda member: (member[0], str(member[1].get("name"))))
                ],
            }
        )
    return events

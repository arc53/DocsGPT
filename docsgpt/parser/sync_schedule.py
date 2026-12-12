"""When each scheduled source syncs: its own slot in every period, spread by a stable hash of its id.

One beat entry (``schedule-due-syncs``, every :data:`TICK_SECONDS`) queues
the sources whose sync is due, instead of one entry per frequency queuing
every source of that frequency at the same moment.

A source's slots are one period apart (a day, a week, 30 days), at an offset
into the period fixed by a hash of its id: the daily sources are spread over
the day and the weekly ones over the week, and a source keeps its time of
day from one sync to the next, however long a sync takes.

A source is due at the first of its slots that is a full period after the
last one the scheduler handled (``metadata.sync_scheduled_at``, written when
it queues the source's sync or passes it over). One the scheduler has never
handled counts from its last sync instead (``sources.date``): a new source
waits a full period and then takes its slot, and at the first deploy the
sources the old shared tick synced together come due spread over the period
that follows, not all at once.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

#: How often each sync frequency syncs a source.
PERIODS: Dict[str, timedelta] = {
    "daily": timedelta(days=1),
    "weekly": timedelta(weeks=1),
    "monthly": timedelta(days=30),
}

#: ``sources.metadata`` key: the slot of the source the scheduler last
#: handled (queued its sync, or passed it over as paused or unpayable), as an
#: ISO time.
SCHEDULED_KEY = "sync_scheduled_at"

#: Seconds between two runs of the beat entry that queues the due sources.
TICK_SECONDS = 300

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
#: The due time of a source with no time to count from: due at once.
_ALWAYS_DUE = datetime.min.replace(tzinfo=timezone.utc)


def period_of(frequency: Any) -> Optional[timedelta]:
    """How often ``frequency`` syncs a source; None for ``never`` or an unknown one."""
    return PERIODS.get(frequency) if isinstance(frequency, str) else None


def _utc(when: datetime) -> datetime:
    return when.replace(tzinfo=timezone.utc) if when.tzinfo is None else when.astimezone(timezone.utc)


def parse_time(value: Any) -> Optional[datetime]:
    """A stored time (a ``datetime`` or its ISO string) as an aware UTC time; None when it is neither."""
    if isinstance(value, datetime):
        return _utc(value)
    if not isinstance(value, str) or not value:
        return None
    try:
        return _utc(datetime.fromisoformat(value))
    except ValueError:
        return None


def scheduled_at(metadata: Any) -> Optional[datetime]:
    """The slot the scheduler last handled, from a source's ``metadata`` (:data:`SCHEDULED_KEY`)."""
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            return None
    return parse_time(metadata.get(SCHEDULED_KEY)) if isinstance(metadata, dict) else None


def offset_seconds(source_id: Any, frequency: str) -> int:
    """How far into each period a source's slot is, in seconds.

    From SHA-256 of the id, not Python's ``hash``: that one is salted per
    process, and every worker and the API must agree on a source's slot.

    Args:
        source_id: The source's id.
        frequency: ``daily``, ``weekly`` or ``monthly``.

    Returns:
        Seconds in ``[0, period)``; 0 for a frequency that is not scheduled.
    """
    period = period_of(frequency)
    if period is None:
        return 0
    digest = hashlib.sha256(str(source_id).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % int(period.total_seconds())


def _slot(source_id: Any, frequency: str, when: datetime, *, after: bool) -> datetime:
    period = int(PERIODS[frequency].total_seconds())
    offset = offset_seconds(source_id, frequency)
    since_epoch = _utc(when) - _EPOCH
    # Whole seconds: a time between two is before the next and after the last.
    seconds = since_epoch.days * 86400 + since_epoch.seconds
    if after and since_epoch.microseconds:
        seconds += 1
    periods = -((offset - seconds) // period) if after else (seconds - offset) // period
    return _EPOCH + timedelta(seconds=offset + periods * period)


def slot_at_or_after(source_id: Any, frequency: str, when: datetime) -> datetime:
    """The first slot of a source at or after ``when``."""
    return _slot(source_id, frequency, when, after=True)


def slot_at_or_before(source_id: Any, frequency: str, when: datetime) -> datetime:
    """The last slot of a source at or before ``when``."""
    return _slot(source_id, frequency, when, after=False)


def next_due(
    source_id: Any,
    frequency: Any,
    *,
    scheduled_at: Optional[datetime],
    synced_at: Optional[datetime],
) -> Optional[datetime]:
    """When a source's next scheduled sync is due.

    Args:
        source_id: The source's id.
        frequency: Its ``sync_frequency``.
        scheduled_at: The slot the scheduler last handled (:func:`scheduled_at`), if any.
        synced_at: When it was last synced (``sources.date``), counted from
            while the scheduler has never handled it.

    Returns:
        The first of its slots at least a period after the time counted
        from; a time long past for a source with neither time (due at
        once); None for a frequency that is not scheduled.
    """
    period = period_of(frequency)
    if period is None:
        return None
    last = scheduled_at or synced_at
    if last is None:
        return _ALWAYS_DUE
    return slot_at_or_after(source_id, frequency, _utc(last) + period)

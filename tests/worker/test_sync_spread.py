"""Scheduled syncs are spread out: one tick queues the sources that are due, each at its own slot of its period.

Before, one beat entry per frequency queued every source of that frequency
at the same moment, and every seventh daily tick fell on the weekly one.
"""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Tuple
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text

from docsgpt import worker
from docsgpt.core.settings import settings
from docsgpt.parser import sync_schedule
from docsgpt.storage.db.repositories.sources import SourcesRepository

USER = "sam"
START = datetime(2026, 11, 30, 13, 2, tzinfo=timezone.utc)  # A Monday, when the old ticks all fired.
TICK = timedelta(seconds=sync_schedule.TICK_SECONDS)
DAY = timedelta(days=1)
WEEK = timedelta(weeks=1)


@pytest.fixture
def queued(monkeypatch) -> MagicMock:
    """Every ``sync_source`` the scheduler queues, instead of the sync itself."""
    apply_async = MagicMock(name="sync_source.apply_async")
    monkeypatch.setattr("docsgpt.api.user.tasks.sync_source.apply_async", apply_async)
    return apply_async


def _seed(pg_conn, name: str, frequency: str = "daily", *, synced: datetime = START, handled: bool = False, **fields):
    """A remote source last synced at ``synced``; ``handled`` puts it in step with the scheduler already.

    Its id follows from its name, so its slot is the same in every run of a test.
    """
    fields.setdefault("type", "url")
    fields.setdefault("remote_data", {"url": f"https://example.com/{name}"})
    src = SourcesRepository(pg_conn).create(
        name, user_id=USER, sync_frequency=frequency, date=synced,
        source_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"sync-spread:{name}")), **fields,
    )
    source_id = str(src["id"])
    if handled:
        slot = sync_schedule.slot_at_or_before(source_id, frequency, synced)
        assert SourcesRepository(pg_conn).move_sync_slot(source_id, slot.isoformat(), None)
    return source_id


def _scheduled(pg_conn, source_id: str):
    return pg_conn.execute(
        text("SELECT metadata->>'sync_scheduled_at' FROM sources WHERE id = CAST(:id AS uuid)"), {"id": source_id},
    ).scalar()


def _run(task_self, queued, start: datetime, ticks: int) -> Tuple[Dict[str, List[datetime]], List[int]]:
    """Run ``ticks`` five-minute ticks from ``start``.

    Returns:
        When each source was queued, and how many sources each tick queued.
    """
    times: Dict[str, List[datetime]] = defaultdict(list)
    per_tick: List[int] = []
    for index in range(ticks):
        now = start + index * TICK
        before = queued.call_count
        counts = worker.sync_worker(task_self, now=now)
        for call in queued.call_args_list[before:]:
            times[call.kwargs["kwargs"]["doc_id"]].append(now)
        per_tick.append(queued.call_count - before)
        assert counts["sync_dispatched"] == per_tick[-1] and counts["sync_failure"] == 0
    return times, per_tick


@pytest.mark.unit
class TestAWeekOfTicks:
    DAILY, WEEKLY = 96, 84

    def test_seven_days_of_five_minute_ticks(self, pg_conn, patch_worker_db, task_self, queued):
        """Daily and weekly sources over a simulated week: once per period each, spread out, a few per tick."""
        daily = [_seed(pg_conn, f"daily-{n}", handled=True) for n in range(self.DAILY)]
        weekly = [_seed(pg_conn, f"weekly-{n}", "weekly", handled=True) for n in range(self.WEEKLY)]

        # From the start to seven days later, both ends included.
        times, per_tick = _run(task_self, queued, START, ticks=7 * 288 + 1)

        # Each source exactly once per period.
        assert all(len(times[source_id]) == 7 for source_id in daily)
        assert all(len(times[source_id]) == 1 for source_id in weekly)
        assert sum(per_tick) == self.DAILY * 7 + self.WEEKLY
        # A day apart to the second: a source keeps its time of day.
        for source_id in daily:
            runs = times[source_id]
            assert {later - earlier for earlier, later in zip(runs, runs[1:])} == {DAY}
        # Each by the first tick after its slot.
        for source_id, frequency in [(s, "daily") for s in daily] + [(s, "weekly") for s in weekly]:
            for at in times[source_id]:
                assert timedelta(0) <= at - sync_schedule.slot_at_or_before(source_id, frequency, at) < TICK

        # Spread over the day (96 sources, four an hour on average) and over the week.
        first_day = Counter(times[source_id][0].hour for source_id in daily)
        assert len(first_day) >= 20 and max(first_day.values()) <= 12
        weekdays = Counter(times[source_id][0].weekday() for source_id in weekly)
        assert len(weekdays) == 7 and max(weekdays.values()) <= 24
        # No tick takes the 180 sources the old shared ticks queued together
        # (2026-11-27: the seventh daily tick landing on the weekly one), nor reaches the cap.
        assert max(per_tick) <= 5 < settings.SYNC_MAX_PER_TICK


@pytest.mark.unit
class TestTheFirstDeploy:
    """No source has been handled by the new scheduler: each counts from its last sync, by the old shared tick."""

    def test_sources_the_old_tick_synced_together_come_due_spread_over_the_next_period(
        self, pg_conn, patch_worker_db, task_self, queued,
    ):
        sources = [_seed(pg_conn, f"daily-{n}") for n in range(120)]

        # Deployed three hours after the old daily tick: nothing is queued until a day after it.
        times, per_tick = _run(task_self, queued, START + timedelta(hours=3), ticks=21 * 12)
        assert sum(per_tick) == 0

        times, per_tick = _run(task_self, queued, START + DAY, ticks=288 + 1)
        assert all(len(times[source_id]) == 1 for source_id in sources)
        assert max(per_tick) <= 5 and len({at.hour for runs in times.values() for at in runs}) >= 20

        # From then on, each at its own slot every day.
        again, _ = _run(task_self, queued, START + 2 * DAY + TICK, ticks=288)
        assert all(again[source_id] == [times[source_id][0] + DAY] for source_id in sources)

    def test_a_new_source_waits_a_full_period_then_takes_its_slot(self, pg_conn, patch_worker_db, task_self, queued):
        source_id = _seed(pg_conn, "new")
        times, _ = _run(task_self, queued, START, ticks=2 * 288 + 1)
        (first,) = times[source_id]
        assert START + DAY <= first < START + 2 * DAY + TICK


@pytest.mark.unit
class TestTheCapPerTick:
    def _overdue(self, pg_conn, count: int) -> List[str]:
        # Beat was down for three days: every source is due at once.
        return [_seed(pg_conn, f"s-{n}", synced=START - 4 * DAY, handled=True) for n in range(count)]

    def test_one_tick_queues_no_more_than_the_cap_and_the_rest_wait(
        self, pg_conn, patch_worker_db, task_self, queued, monkeypatch,
    ):
        monkeypatch.setattr(settings, "SYNC_MAX_PER_TICK", 20)
        self._overdue(pg_conn, 50)

        counts = [worker.sync_worker(task_self, now=START + n * TICK) for n in range(3)]

        assert [c["sync_dispatched"] for c in counts] == [20, 20, 10]
        assert [c["sync_deferred"] for c in counts] == [30, 10, 0]
        assert [c["total_sync_count"] for c in counts] == [50, 30, 10]
        queued_ids = [call.kwargs["kwargs"]["doc_id"] for call in queued.call_args_list]
        assert len(queued_ids) == len(set(queued_ids)) == 50

    def test_the_longest_overdue_go_first(self, pg_conn, patch_worker_db, task_self, queued, monkeypatch):
        monkeypatch.setattr(settings, "SYNC_MAX_PER_TICK", 5)
        sources = self._overdue(pg_conn, 12)
        due = {
            source_id: sync_schedule.next_due(
                source_id, "daily",
                scheduled_at=sync_schedule.parse_time(_scheduled(pg_conn, source_id)), synced_at=None,
            )
            for source_id in sources
        }

        worker.sync_worker(task_self, now=START)

        first = [call.kwargs["kwargs"]["doc_id"] for call in queued.call_args_list]
        assert first == sorted(sources, key=lambda source_id: (due[source_id], source_id))[:5]

    def test_a_source_passed_over_does_not_use_the_cap(self, pg_conn, patch_worker_db, task_self, queued, monkeypatch):
        monkeypatch.setattr(settings, "SYNC_MAX_PER_TICK", 3)
        for n in range(4):
            # Longer overdue than the others, so the tick comes to them first.
            _seed(pg_conn, f"wiki-{n}", synced=START - 10 * DAY, config={"kind": "wiki"})
        self._overdue(pg_conn, 3)

        counts = worker.sync_worker(task_self, now=START)

        assert (counts["sync_dispatched"], counts["sync_skipped"], counts["sync_deferred"]) == (3, 4, 0)

    def test_zero_is_no_cap(self, pg_conn, patch_worker_db, task_self, queued, monkeypatch):
        monkeypatch.setattr(settings, "SYNC_MAX_PER_TICK", 0)
        self._overdue(pg_conn, 30)
        assert worker.sync_worker(task_self, now=START)["sync_dispatched"] == 30

    def test_after_catching_up_a_source_is_back_on_its_slot(self, pg_conn, patch_worker_db, task_self, queued):
        (source_id,) = self._overdue(pg_conn, 1)
        times, _ = _run(task_self, queued, START, ticks=288 + 1)
        # Once now, for the days it missed, and once at its next slot: not once per missed day.
        caught_up, at_its_slot = times[source_id]
        assert caught_up == START
        assert at_its_slot - sync_schedule.slot_at_or_after(source_id, "daily", START) < TICK


@pytest.mark.unit
class TestSourcesPassedOver:
    def test_a_source_that_does_not_sync_is_never_looked_at(self, pg_conn, patch_worker_db, task_self, queued):
        never = _seed(pg_conn, "static", "never", synced=START - 90 * DAY)
        # Nor one with a frequency this release does not know, or with none.
        _seed(pg_conn, "odd", "hourly", synced=START - 90 * DAY)
        unset = _seed(pg_conn, "unset", "never", synced=START - 90 * DAY)
        pg_conn.execute(text("UPDATE sources SET sync_frequency = NULL WHERE id = CAST(:id AS uuid)"), {"id": unset})
        counts = worker.sync_worker(task_self, now=START)
        assert counts["total_sync_count"] == 0 and queued.call_count == 0
        assert _scheduled(pg_conn, never) is None

    def test_a_paused_source_is_looked_at_once_per_period_not_every_tick(
        self, pg_conn, patch_worker_db, task_self, queued, monkeypatch,
    ):
        paused = _seed(
            pg_conn, "too big", synced=START - 4 * DAY,
            metadata={"sync_paused": {"reason": "too_many_files", "since": START.isoformat(), "limit": 10}},
        )
        monkeypatch.setattr(settings, "INGEST_MAX_FILES", 10)
        asked: List[str] = []
        holds = worker._sync_pause_holds

        def _holds(row, metadata):
            asked.append(str(row["id"]))
            return holds(row, metadata)

        monkeypatch.setattr(worker, "_sync_pause_holds", _holds)

        times, per_tick = _run(task_self, queued, START, ticks=288)

        assert sum(per_tick) == 0 and paused not in times
        # At the first tick, and at its slot within the day: not 288 times.
        assert asked == [paused, paused]

    def test_a_pause_that_no_longer_holds_is_lifted_at_the_sources_slot(
        self, pg_conn, patch_worker_db, task_self, queued, monkeypatch,
    ):
        paused = _seed(
            pg_conn, "too big", synced=START - 4 * DAY,
            metadata={"sync_paused": {"reason": "too_many_files", "since": START.isoformat(), "limit": 10}},
        )
        monkeypatch.setattr(settings, "INGEST_MAX_FILES", 10)
        assert worker.sync_worker(task_self, now=START)["sync_skipped"] == 1
        # The cap goes up: its next slot queues it.
        monkeypatch.setattr(settings, "INGEST_MAX_FILES", 100)
        times, _ = _run(task_self, queued, START + TICK, ticks=288)
        assert len(times[paused]) == 1

    def test_a_schedule_changed_since_it_was_found_due_is_left_to_the_next_tick(
        self, pg_conn, patch_worker_db, task_self, queued, monkeypatch,
    ):
        source_id = _seed(pg_conn, "s", synced=START - 4 * DAY)
        found = worker._due_syncs

        def _then_switched_off(now):
            due = found(now)
            pg_conn.execute(text("UPDATE sources SET sync_frequency = 'never' WHERE id = CAST(:id AS uuid)"),
                            {"id": source_id})
            return due

        monkeypatch.setattr(worker, "_due_syncs", _then_switched_off)
        counts = worker.sync_worker(task_self, now=START)
        assert counts["sync_dispatched"] == 0 and queued.call_count == 0 and _scheduled(pg_conn, source_id) is None


@pytest.mark.unit
class TestOneSyncPerSlot:
    def test_a_tick_run_again_queues_nothing_more(self, pg_conn, patch_worker_db, task_self, queued):
        source_id = _seed(pg_conn, "s", synced=START - 4 * DAY)

        first = worker.sync_worker(task_self, now=START)
        again = worker.sync_worker(task_self, now=START)

        assert (first["sync_dispatched"], again["sync_dispatched"], again["total_sync_count"]) == (1, 0, 0)
        assert queued.call_count == 1
        slot = sync_schedule.slot_at_or_before(source_id, "daily", START)
        assert sync_schedule.parse_time(_scheduled(pg_conn, source_id)) == slot

    def test_two_ticks_at_once_cannot_both_take_a_source(self, pg_conn):
        source_id = _seed(pg_conn, "s")
        repo = SourcesRepository(pg_conn)
        slot = sync_schedule.slot_at_or_before(source_id, "daily", START).isoformat()

        # Both read "never handled"; one moves it, the other is told it did not.
        assert repo.move_sync_slot(source_id, slot, None) is True
        assert repo.move_sync_slot(source_id, slot, None) is False
        later = sync_schedule.slot_at_or_after(source_id, "daily", START + DAY).isoformat()
        assert repo.move_sync_slot(source_id, later, slot) is True
        assert repo.move_sync_slot(source_id, later, slot) is False
        # Giving a claim back restores what was there, the absence of one included.
        assert repo.move_sync_slot(source_id, None, later) is True and _scheduled(pg_conn, source_id) is None
        # The other keys of its metadata are kept.
        repo.set_metadata_key(source_id, USER, "ocr", {"pages": 3})
        assert repo.move_sync_slot(source_id, slot, None) is True
        assert repo.get_any(source_id, USER)["metadata"] == {"ocr": {"pages": 3}, "sync_scheduled_at": slot}

    def test_a_source_another_tick_took_is_not_queued(self, pg_conn, patch_worker_db, task_self, queued, monkeypatch):
        source_id = _seed(pg_conn, "s", synced=START - 4 * DAY)
        found = worker._due_syncs

        def _then_taken(now):
            due = found(now)
            slot = sync_schedule.slot_at_or_before(source_id, "daily", now).isoformat()
            SourcesRepository(pg_conn).move_sync_slot(source_id, slot, None)
            return due

        monkeypatch.setattr(worker, "_due_syncs", _then_taken)
        counts = worker.sync_worker(task_self, now=START)
        assert (counts["sync_dispatched"], counts["sync_skipped"]) == (0, 1) and queued.call_count == 0

    def test_a_source_the_broker_refused_is_queued_by_the_next_tick(
        self, pg_conn, patch_worker_db, task_self, queued,
    ):
        refused = _seed(pg_conn, "a", synced=START - 4 * DAY)
        fine = _seed(pg_conn, "b", synced=START - 4 * DAY)

        def _broker_down_for_one(**kwargs):
            if kwargs["kwargs"]["doc_id"] == refused:
                raise ConnectionError("broker down")

        queued.side_effect = _broker_down_for_one
        counts = worker.sync_worker(task_self, now=START)

        assert (counts["sync_failure"], counts["sync_dispatched"]) == (1, 1)
        assert _scheduled(pg_conn, refused) is None and _scheduled(pg_conn, fine) is not None

        queued.side_effect = None
        queued.reset_mock()
        assert worker.sync_worker(task_self, now=START + TICK)["sync_dispatched"] == 1
        assert [call.kwargs["kwargs"]["doc_id"] for call in queued.call_args_list] == [refused]

    def test_the_key_of_a_queued_sync_is_its_slot(self, pg_conn, patch_worker_db, task_self, queued):
        source_id = _seed(pg_conn, "s", synced=START - 4 * DAY)
        worker.sync_worker(task_self, now=START)
        slot = sync_schedule.slot_at_or_before(source_id, "daily", START)
        (call,) = queued.call_args_list
        assert call.kwargs["kwargs"]["idempotency_key"] == f"scheduled-sync:{source_id}:{int(slot.timestamp())}"
        assert call.kwargs["kwargs"]["sync_frequency"] == "daily"

    def test_a_connector_source_the_broker_refused_gives_its_slot_back(
        self, pg_conn, patch_worker_db, task_self, monkeypatch,
    ):
        cid = pg_conn.execute(text(
            "INSERT INTO connector_sessions (user_id, provider, connector_key, auth_kind, status) "
            "VALUES (:u, 'google_drive', 'google_drive', 'oauth', 'connected') RETURNING id"
        ), {"u": USER}).scalar()
        source_id = _seed(pg_conn, "drive", synced=START - 4 * DAY, type="connector:file",
                          remote_data={"provider": "google_drive", "file_ids": ["f1"]})
        pg_conn.execute(text("UPDATE sources SET connection_id = :c WHERE id = CAST(:id AS uuid)"),
                        {"c": cid, "id": source_id})
        delay = MagicMock(side_effect=ConnectionError("broker down"))
        monkeypatch.setattr("docsgpt.api.user.tasks.sync_connector_source.delay", delay)

        assert worker.sync_worker(task_self, now=START)["sync_failure"] == 1
        assert _scheduled(pg_conn, source_id) is None

        delay.side_effect = None
        assert worker.sync_worker(task_self, now=START + TICK)["sync_dispatched"] == 1
        assert delay.call_args_list[-1].args == (source_id,)

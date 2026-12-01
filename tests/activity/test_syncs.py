"""Tests for knowledge syncs in Activity: when each of a user's sources syncs next,
and how the ones that sync close together are batched."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from docsgpt.activity import now as activity_now
from docsgpt.activity import syncs
from docsgpt.parser import sync_schedule
from docsgpt.storage.db.repositories.sources import SourcesRepository

NOW = datetime(2026, 10, 14, 12, 0, tzinfo=timezone.utc)  # A Wednesday.
DAY = timedelta(days=1)
PERIOD = {"daily": DAY, "weekly": timedelta(weeks=1), "monthly": timedelta(days=30)}


def _id(name: str) -> str:
    """A source id that follows from its name, so its slot is the same in every run."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"activity-syncs:{name}"))


def _source(conn, name: str, frequency: str = "daily", user_id: str = "u1", *, handled=NOW, **extra) -> str:
    """A source the scheduler last handled at its slot at or before ``handled`` (``None``: never, synced at ``NOW``)."""
    source_id = _id(name)
    SourcesRepository(conn).create(
        name, user_id=user_id, sync_frequency=frequency, source_id=source_id, date=NOW, **extra,
    )
    if handled is not None and frequency in PERIOD:
        slot = sync_schedule.slot_at_or_before(source_id, frequency, handled)
        SourcesRepository(conn).move_sync_slot(source_id, slot.isoformat(), None)
    return source_id


def _next(name: str, frequency: str = "daily", after: datetime = NOW) -> datetime:
    """The first slot of the source named ``name`` after ``after``."""
    return sync_schedule.slot_at_or_before(_id(name), frequency, after) + PERIOD[frequency]


def _connect(conn, source_id: str, *, paused: bool = False) -> None:
    connection = conn.execute(
        text(
            "INSERT INTO connector_sessions (user_id, provider, status, account_label) "
            "VALUES ('u1', 'google_drive', 'active', :label) RETURNING id"
        ),
        {"label": source_id},
    ).scalar()
    conn.execute(
        text(
            "UPDATE sources SET connection_id = :c, metadata = metadata || CAST(:m AS jsonb) "
            "WHERE id = CAST(:id AS uuid)"
        ),
        {"c": connection, "id": source_id, "m": '{"sync_state": "paused_reconnect"}' if paused else "{}"},
    )


def _all(batches, key: str = "sources") -> list:
    return sorted(name for batch in batches for name in batch[key])


class TestNextSyncAt:
    def test_a_source_the_scheduler_handled_syncs_at_its_next_slot(self, pg_conn):
        _source(pg_conn, "Carrier portal")
        _source(pg_conn, "Customs handbook", "weekly")
        rows = {row["name"]: row for row in syncs._members(pg_conn, "u1", list(syncs.FREQUENCIES))}
        assert syncs.next_sync_at(rows["Carrier portal"]) == _next("Carrier portal")
        assert NOW < _next("Carrier portal") <= NOW + DAY
        assert syncs.next_sync_at(rows["Customs handbook"]) == _next("Customs handbook", "weekly")

    def test_a_new_source_waits_a_full_period_from_its_last_sync(self, pg_conn):
        _source(pg_conn, "Carrier portal", handled=None)
        (row,) = syncs._members(pg_conn, "u1", list(syncs.FREQUENCIES))
        assert NOW + DAY <= syncs.next_sync_at(row) < NOW + 2 * DAY

    def test_it_is_the_time_the_scheduler_queues_it(self, pg_conn):
        """Activity and the worker read one rule: what is shown as next is what the tick finds due."""
        from docsgpt import worker

        source_id = _source(pg_conn, "Carrier portal")
        (row,) = syncs._members(pg_conn, "u1", list(syncs.FREQUENCIES))
        due = syncs.next_sync_at(row)

        class _Readonly:
            def __enter__(self):
                return pg_conn

            def __exit__(self, *exc):
                return False

        worker_db = worker.db_readonly
        worker.db_readonly = _Readonly
        try:
            assert worker._due_syncs(due - timedelta(seconds=1)) == []
            assert [item.source_id for item in worker._due_syncs(due)] == [source_id]
        finally:
            worker.db_readonly = worker_db

    def test_a_source_that_is_not_scheduled_has_no_time(self):
        assert syncs.next_sync_at({"id": _id("x"), "sync_frequency": "never", "date": NOW}) is None


class TestDueBatches:
    def test_the_sources_due_in_the_window_each_at_its_own_time(self, pg_conn):
        _source(pg_conn, "Carrier portal")
        _source(pg_conn, "Rate cards")
        _source(pg_conn, "Customs handbook", "weekly")
        assert _next("Customs handbook", "weekly") > NOW + 5 * DAY
        _source(pg_conn, "Never synced", "never")
        _source(pg_conn, "Someone else's", user_id="u2")

        batches = syncs.due_batches(pg_conn, "u1", NOW, NOW + timedelta(hours=24))

        # The weekly source is not due for days; the daily ones are, at their own times.
        assert [batch["frequency"] for batch in batches] == ["daily", "daily"]
        by_source = {batch["sources"][0]: batch for batch in batches}
        assert set(by_source) == {"Carrier portal", "Rate cards"}
        for name, batch in by_source.items():
            assert batch["kind"] == "sync" and batch["blocked"] == []
            assert batch["next_run_at"] == _next(name).isoformat()
            hour = _next(name).replace(minute=0, second=0, microsecond=0)
            assert batch["id"] == f"sync:daily:{hour.isoformat()}"
        assert [batch["next_run_at"] for batch in batches] == sorted(batch["next_run_at"] for batch in batches)

    def test_sources_of_a_frequency_due_in_the_same_hour_are_one_batch(self, pg_conn):
        names = [f"Source {n}" for n in range(60)]
        for name in names:
            _source(pg_conn, name)

        batches = syncs.due_batches(pg_conn, "u1", NOW, NOW + timedelta(hours=24))

        # Sixty daily sources: at most one row per hour, not sixty.
        assert len(batches) <= 24 and _all(batches) == sorted(names)
        assert len({batch["id"] for batch in batches}) == len(batches)
        shared = next(batch for batch in batches if len(batch["sources"]) > 1)
        times = [_next(name) for name in shared["sources"]]
        assert shared["next_run_at"] == min(times).isoformat()
        assert len({at.replace(minute=0, second=0, microsecond=0) for at in times}) == 1

    def test_sources_that_would_be_skipped_are_blocked(self, pg_conn):
        _source(pg_conn, "Carrier portal")
        paused = _source(pg_conn, "Shared drive", type="s3")
        _connect(pg_conn, paused, paused=True)
        _source(pg_conn, "Old drive folder", type="connector:google_drive")
        _source(pg_conn, "Roadmap", type="linear")
        connected = _source(pg_conn, "Team drive", type="connector:google_drive")
        _connect(pg_conn, connected)
        batches = syncs.due_batches(pg_conn, "u1", NOW, NOW + timedelta(hours=24))
        assert _all(batches) == ["Carrier portal", "Team drive"]
        assert _all(batches, "blocked") == ["Old drive folder", "Roadmap", "Shared drive"]

    def test_a_source_whose_sync_paused_itself_is_blocked(self, pg_conn):
        """Paused after failing the same way (``sync_health``): the worker skips it, so it is not "due"."""
        _source(pg_conn, "Carrier portal")
        too_big = _source(pg_conn, "Whole drive", type="connector:google_drive")
        _connect(pg_conn, too_big)
        flaky = _source(pg_conn, "Old wiki")
        no_payer = _source(pg_conn, "Team crawl")
        for source_id, reason in ((too_big, "too_big_estimated"), (flaky, "repeated_failures"),
                                  (no_payer, "sync_no_payer")):
            pg_conn.execute(
                text(
                    "UPDATE sources SET metadata = metadata || jsonb_build_object('sync_paused', "
                    "jsonb_build_object('reason', CAST(:reason AS text))) WHERE id = CAST(:id AS uuid)"
                ),
                {"id": source_id, "reason": reason},
            )
        batches = syncs.due_batches(pg_conn, "u1", NOW, NOW + timedelta(hours=24))
        # A pause for want of a payer is the scheduler's to decide at the tick, as before.
        assert _all(batches) == ["Carrier portal", "Team crawl"]
        assert _all(batches, "blocked") == ["Old wiki", "Whole drive"]

    def test_a_source_paused_for_repeated_failures_is_blocked_only_until_its_retry(self, pg_conn):
        """The worker tries it again at its first slot after the wait: from then on it syncs, as Activity says."""
        name = "Old wiki"
        slot = _next(name)

        def _paused_until(retry_after: datetime) -> list:
            pg_conn.execute(text("DELETE FROM sources WHERE name = :n"), {"n": name})
            source_id = _source(pg_conn, name)
            pg_conn.execute(
                text(
                    "UPDATE sources SET metadata = metadata || jsonb_build_object('sync_paused', jsonb_build_object("
                    "'reason', 'repeated_failures', 'retry_after', CAST(:after AS text))) WHERE id = CAST(:id AS uuid)"
                ),
                {"id": source_id, "after": retry_after.isoformat()},
            )
            return syncs.due_batches(pg_conn, "u1", NOW, NOW + timedelta(hours=24))

        waiting = _paused_until(slot + timedelta(hours=1))
        assert _all(waiting) == [] and _all(waiting, "blocked") == [name]
        retried = _paused_until(slot - timedelta(hours=1))
        assert _all(retried) == [name] and _all(retried, "blocked") == []

    def test_an_overdue_source_is_listed(self, pg_conn):
        _source(pg_conn, "Carrier portal", handled=NOW - 3 * DAY)
        (batch,) = syncs.due_batches(pg_conn, "u1", NOW, NOW + timedelta(hours=24))
        assert batch["frequency"] == "daily" and batch["sources"] == ["Carrier portal"]
        assert datetime.fromisoformat(batch["next_run_at"]) < NOW - DAY

    def test_nothing_due_in_the_window_no_batch(self, pg_conn):
        _source(pg_conn, "Customs handbook", "weekly")
        due = _next("Customs handbook", "weekly")
        assert syncs.due_batches(pg_conn, "u1", NOW, due) == []
        assert len(syncs.due_batches(pg_conn, "u1", NOW, due + timedelta(seconds=1))) == 1

    def test_mirrors_the_workers_connection_only_loaders(self):
        from docsgpt.worker import _CONNECTION_ONLY_LOADERS

        assert syncs.CONNECTION_ONLY_LOADERS == _CONNECTION_ONLY_LOADERS


class TestUpNext:
    @pytest.fixture(autouse=True)
    def _quiet(self, monkeypatch):
        monkeypatch.setattr(activity_now, "list_runs", lambda user_id: [])

    def test_syncs_and_schedules_share_up_next(self, pg_conn):
        _source(pg_conn, "Carrier portal")
        snap = activity_now.build_now(pg_conn, "u1", now=NOW)
        assert [item["kind"] for item in snap["up_next"]] == ["sync"]
        assert snap["up_next"][0]["sources"] == ["Carrier portal"]
        assert snap["stats"]["next_24h"] == 1

    def test_a_long_overdue_sync_is_listed_but_not_counted(self, pg_conn):
        # Beat stopped two days ago: Up next says so, but, as on the
        # calendar, nothing is planned for the next 24 hours.
        _source(pg_conn, "Carrier portal", handled=NOW - 3 * DAY)
        snap = activity_now.build_now(pg_conn, "u1", now=NOW)
        assert [item["kind"] for item in snap["up_next"]] == ["sync"]
        assert snap["up_next"][0]["runs_in_window"] == 0
        assert snap["stats"]["next_24h"] == 0

    def test_a_batch_whose_only_source_is_blocked_is_listed_but_not_counted(self, pg_conn):
        source_id = _source(pg_conn, "Whole drive")
        pg_conn.execute(
            text(
                "UPDATE sources SET metadata = metadata || jsonb_build_object('sync_paused', "
                "jsonb_build_object('reason', 'too_many_files')) WHERE id = CAST(:id AS uuid)"
            ),
            {"id": source_id},
        )
        snap = activity_now.build_now(pg_conn, "u1", now=NOW)
        (batch,) = snap["up_next"]
        assert batch["sources"] == [] and batch["blocked"] == ["Whole drive"]
        assert batch["runs_in_window"] == 0 and snap["stats"]["next_24h"] == 0

    def test_a_sync_just_late_still_counts(self, pg_conn):
        # Its slot was five minutes ago: the tick that queues it is about to run.
        _source(pg_conn, "Carrier portal")
        current = _next("Carrier portal") + timedelta(minutes=5)
        snap = activity_now.build_now(pg_conn, "u1", now=current)
        assert snap["stats"]["next_24h"] == 1


class TestCalendarSlots:
    WEEK = (NOW, NOW + timedelta(days=7))  # Wed 12:00 to the next Wed 12:00

    def test_one_event_per_time_a_source_syncs(self, pg_conn):
        _source(pg_conn, "Carrier portal")
        paused = _source(pg_conn, "Shared drive", "weekly", type="s3")
        _connect(pg_conn, paused, paused=True)

        events = syncs.calendar_slots(pg_conn, "u1", *self.WEEK, now=NOW)

        daily = [e for e in events if e["frequency"] == "daily"]
        weekly = [e for e in events if e["frequency"] == "weekly"]
        first = _next("Carrier portal")
        assert [e["at"] for e in daily] == [(first + n * DAY).isoformat() for n in range(7)]
        assert [e["at"] for e in weekly] == [_next("Shared drive", "weekly").isoformat()]
        event = daily[0]
        assert event["kind"] == "sync" and event["state"] == "planned" and event["frequent"] is False
        # The same series every day: the hour of the day its sources sync in.
        assert len({e["schedule_id"] for e in daily}) == 1
        assert event["schedule_id"] == f"sync:daily:{first.hour}"
        (source,) = event["sources"]
        assert (source["name"], source["blocked"]) == ("Carrier portal", False) and source["last_synced_at"]
        assert weekly[0]["sources"][0]["blocked"] is True
        assert [e["at"] for e in events] == sorted(e["at"] for e in events)

    def test_sources_that_sync_in_the_same_hour_share_an_event(self, pg_conn):
        names = [f"Source {n}" for n in range(60)]
        for name in names:
            _source(pg_conn, name)

        events = syncs.calendar_slots(pg_conn, "u1", NOW, NOW + DAY, now=NOW)

        assert len(events) <= 24 and sorted(s["name"] for e in events for s in e["sources"]) == sorted(names)
        assert len({(e["schedule_id"], e["at"]) for e in events}) == len(events)

    def test_a_month_of_syncs_is_one_event_a_day(self, pg_conn):
        """A window longer than a week batches by the day: 60 daily sources are not 1,440 events."""
        for n in range(60):
            _source(pg_conn, f"Source {n}")

        events = syncs.calendar_slots(pg_conn, "u1", NOW, NOW + timedelta(days=30), now=NOW)

        assert 30 <= len(events) <= 31
        assert all(len(e["sources"]) == 60 for e in events[1:-1])
        assert len({e["schedule_id"] for e in events}) == 1

    def test_a_new_source_is_planned_from_its_first_sync_on(self, pg_conn):
        _source(pg_conn, "Carrier portal", handled=None)
        events = syncs.calendar_slots(pg_conn, "u1", *self.WEEK, now=NOW)
        # Its first sync is a full period after it was added, at its own slot: five or six times this week.
        assert NOW + DAY <= datetime.fromisoformat(events[0]["at"]) < NOW + 2 * DAY
        assert len(events) in (5, 6)

    def test_an_overdue_source_is_planned_from_its_next_slot(self, pg_conn):
        # Beat is behind: the time it was due has passed, so that one is not planned.
        _source(pg_conn, "Carrier portal", handled=NOW - 3 * DAY)
        events = syncs.calendar_slots(pg_conn, "u1", *self.WEEK, now=NOW)
        assert [e["at"] for e in events] == [(_next("Carrier portal") + n * DAY).isoformat() for n in range(7)]

    def test_a_source_a_tick_is_about_to_queue_keeps_its_time(self, pg_conn):
        # The scheduler queues a source a little after its slot and only then moves on;
        # a calendar loaded in between must still show it.
        _source(pg_conn, "Carrier portal")
        slot = _next("Carrier portal")
        current = slot + timedelta(minutes=1)
        window = (current - DAY, current + 6 * DAY)
        events = syncs.calendar_slots(pg_conn, "u1", *window, now=current)
        assert [e["at"] for e in events] == [(slot + n * DAY).isoformat() for n in range(7)]

    def test_a_user_with_no_scheduled_sources_has_no_slots(self, pg_conn):
        _source(pg_conn, "Static PDF", "never")
        _source(pg_conn, "Someone else's", user_id="u2")
        assert syncs.calendar_slots(pg_conn, "u1", *self.WEEK, now=NOW) == []

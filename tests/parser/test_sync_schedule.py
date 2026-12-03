"""When a scheduled source syncs: its own slot in every period, set by a stable hash of its id."""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone

import pytest

from docsgpt.parser import sync_schedule

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)
WEEK = timedelta(weeks=1)


def _ids(count: int) -> list:
    return [str(uuid.UUID(int=index + 1)) for index in range(count)]


@pytest.mark.unit
class TestOffset:
    def test_a_source_keeps_its_offset_in_every_process_and_release(self):
        """Pinned: Python's own ``hash`` of a string is salted per process, and two workers would disagree.

        A change of the hash would also move every source to another slot at once.
        """
        source_id = "0b1f6c0e-3a56-4f0e-9a43-0f6c8f1d2e11"
        assert sync_schedule.offset_seconds(source_id, "daily") == 4891
        assert sync_schedule.offset_seconds(source_id, "weekly") == 264091
        assert sync_schedule.offset_seconds(source_id, "monthly") == 177691

    def test_it_is_within_the_period(self):
        for source_id in _ids(200):
            assert 0 <= sync_schedule.offset_seconds(source_id, "daily") < 86400
            assert 0 <= sync_schedule.offset_seconds(source_id, "weekly") < 7 * 86400
            assert 0 <= sync_schedule.offset_seconds(source_id, "monthly") < 30 * 86400

    def test_sources_are_spread_over_the_period(self):
        hours = Counter(sync_schedule.offset_seconds(source_id, "daily") // 3600 for source_id in _ids(2400))
        # 100 an hour on average: every hour of the day has its share.
        assert len(hours) == 24 and max(hours.values()) < 150 and min(hours.values()) > 50
        days = Counter(sync_schedule.offset_seconds(source_id, "weekly") // 86400 for source_id in _ids(700))
        assert len(days) == 7 and max(days.values()) < 140

    def test_a_uuid_and_its_string_are_the_same_source(self):
        source_id = uuid.UUID(int=7)
        assert sync_schedule.offset_seconds(source_id, "daily") == sync_schedule.offset_seconds(str(source_id), "daily")

    def test_a_frequency_that_is_not_scheduled_has_no_slots(self):
        assert sync_schedule.period_of("never") is None and sync_schedule.period_of(None) is None
        assert sync_schedule.next_due("s", "never", scheduled_at=None, synced_at=NOW) is None


@pytest.mark.unit
class TestSlots:
    def test_the_slots_of_a_source_are_one_period_apart(self):
        first = sync_schedule.slot_at_or_after("s-1", "daily", NOW)
        assert NOW <= first < NOW + DAY
        assert sync_schedule.slot_at_or_after("s-1", "daily", first) == first
        assert sync_schedule.slot_at_or_after("s-1", "daily", first + timedelta(seconds=1)) == first + DAY
        assert sync_schedule.slot_at_or_before("s-1", "daily", first) == first
        assert sync_schedule.slot_at_or_before("s-1", "daily", first - timedelta(seconds=1)) == first - DAY
        assert sync_schedule.slot_at_or_before("s-1", "daily", first + timedelta(hours=23)) == first

    def test_a_naive_time_is_utc(self):
        naive = NOW.replace(tzinfo=None)
        assert sync_schedule.slot_at_or_after("s-1", "weekly", naive) == sync_schedule.slot_at_or_after(
            "s-1", "weekly", NOW,
        )


@pytest.mark.unit
class TestNextDue:
    def test_a_source_the_scheduler_handled_is_due_one_period_later(self):
        slot = sync_schedule.slot_at_or_before("s-1", "daily", NOW)
        assert sync_schedule.next_due("s-1", "daily", scheduled_at=slot, synced_at=NOW) == slot + DAY
        # However late its sync finished, or whoever synced it by hand since.
        assert sync_schedule.next_due("s-1", "daily", scheduled_at=slot, synced_at=slot + timedelta(hours=9)) == (
            slot + DAY
        )

    def test_a_source_never_handled_waits_a_full_period_from_its_last_sync_then_takes_its_slot(self):
        """A new source, and every source at the first deploy: between one and two periods after its last sync."""
        for source_id in _ids(50):
            due = sync_schedule.next_due(source_id, "weekly", scheduled_at=None, synced_at=NOW)
            assert NOW + WEEK <= due < NOW + 2 * WEEK
            assert due == sync_schedule.slot_at_or_after(source_id, "weekly", due)

    def test_sources_last_synced_together_do_not_come_due_together(self):
        """The first deploy: every daily source was synced by the same tick."""
        due = [sync_schedule.next_due(source_id, "daily", scheduled_at=None, synced_at=NOW) for source_id in _ids(480)]
        per_hour = Counter(int((at - NOW - DAY).total_seconds() // 3600) for at in due)
        assert len(per_hour) == 24 and max(per_hour.values()) < 40

    def test_a_source_with_no_time_at_all_is_due(self):
        assert sync_schedule.next_due("s-1", "daily", scheduled_at=None, synced_at=None) == datetime.min.replace(
            tzinfo=timezone.utc,
        )

    def test_a_changed_frequency_counts_from_the_slot_last_handled(self):
        weekly_slot = sync_schedule.slot_at_or_before("s-1", "weekly", NOW)
        due = sync_schedule.next_due("s-1", "daily", scheduled_at=weekly_slot, synced_at=None)
        assert weekly_slot + DAY <= due < weekly_slot + 2 * DAY

    def test_the_stored_time_is_read_back(self):
        slot = sync_schedule.slot_at_or_before("s-1", "daily", NOW)
        assert sync_schedule.parse_time(slot.isoformat()) == slot
        assert sync_schedule.parse_time(slot) == slot
        assert sync_schedule.parse_time(slot.replace(tzinfo=None)) == slot
        assert sync_schedule.parse_time("yesterday") is None and sync_schedule.parse_time(None) is None
        assert sync_schedule.scheduled_at({sync_schedule.SCHEDULED_KEY: slot.isoformat()}) == slot
        assert sync_schedule.scheduled_at({}) is None and sync_schedule.scheduled_at("{}") is None

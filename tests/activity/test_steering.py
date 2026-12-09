"""Steering queue lifecycle against a real Redis Lua interpreter."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from docsgpt.activity import steering


@pytest.fixture
def steering_redis(redis_server, monkeypatch):
    """Point the steering module at the isolated real Redis server."""
    redis_server.flushdb()
    monkeypatch.setattr(steering, "_steering_redis", lambda: redis_server)
    return redis_server


def test_acceptance_and_fifo_drain_are_atomic(steering_redis):
    """Lua accepts each entry once and drains them oldest first."""
    message_id = "running-answer"
    assert steering.open_steering(message_id)
    assert steering.request_steering(message_id, "first", "id-1") == steering.STEERING_QUEUED
    assert steering.request_steering(message_id, "second", "id-2") == steering.STEERING_QUEUED
    assert steering.open_steering(message_id)  # Reopening preserves accepted work.
    assert steering.take_steering_instructions(message_id) == [
        steering.SteeringEntry("first", "id-1"), steering.SteeringEntry("second", "id-2"),
    ]
    assert steering.take_steering_instructions(message_id) == []
    assert steering.request_steering(message_id, "third") == steering.STEERING_QUEUED
    assert steering.close_steering(message_id) == steering.SteeringClose(
        confirmed=True, instructions=[steering.SteeringEntry("third")]
    )
    assert steering.request_steering(message_id, "late") == steering.STEERING_CLOSED


def test_capacity_rejects_without_dropping_accepted_work(steering_redis, monkeypatch):
    """The Lua capacity check and append are one transaction."""
    monkeypatch.setattr(steering, "MAX_PENDING_INSTRUCTIONS", 2)
    assert steering.open_steering("answer")
    assert steering.request_steering("answer", "one") == steering.STEERING_QUEUED
    assert steering.request_steering("answer", "two") == steering.STEERING_QUEUED
    assert steering.request_steering("answer", "three") == steering.STEERING_FULL
    assert [entry.instruction for entry in steering.take_steering_instructions("answer")] == ["one", "two"]
    assert steering.request_steering("answer", "three") == steering.STEERING_QUEUED


def test_concurrent_acceptance_never_exceeds_capacity(steering_redis, monkeypatch):
    """Concurrent Lua enqueues admit exactly the available number of entries."""
    monkeypatch.setattr(steering, "MAX_PENDING_INSTRUCTIONS", 3)
    assert steering.open_steering("answer")
    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(lambda number: steering.request_steering("answer", str(number)), range(30)))
    assert outcomes.count(steering.STEERING_QUEUED) == 3
    assert outcomes.count(steering.STEERING_FULL) == 27
    drained = steering.take_steering_instructions("answer")
    assert len(drained) == 3
    assert len({entry.instruction for entry in drained}) == 3


def test_absent_and_discarded_queues_reject_acceptance(steering_redis):
    """No Lua append can succeed before open or after discard."""
    assert steering.request_steering("answer", "early") == steering.STEERING_CLOSED
    assert steering.open_steering("answer")
    steering.discard_steering("answer")
    assert steering.request_steering("answer", "late") == steering.STEERING_CLOSED
    assert steering.take_steering_instructions("answer") == []


def test_close_returns_pending_entries_and_rejects_later_acceptance(steering_redis):
    """The final drain and close are one Lua operation."""
    assert steering.open_steering("answer")
    assert steering.request_steering("answer", "one") == steering.STEERING_QUEUED
    assert steering.request_steering("answer", "two") == steering.STEERING_QUEUED
    assert [entry.instruction for entry in steering.close_steering("answer").instructions] == ["one", "two"]
    assert steering.request_steering("answer", "three") == steering.STEERING_CLOSED
    assert not steering_redis.exists(steering._key("answer"))

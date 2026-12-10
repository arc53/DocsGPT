"""Steering queue lifecycle against a real Redis Lua interpreter."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from docsgpt.activity import steering


@pytest.fixture
def steering_redis(redis_server):
    """Use Redis under this test's isolated steering namespace."""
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


@pytest.mark.parametrize("closing", [False, True])
def test_lost_checkpoint_reply_recovers_once(steering_redis, monkeypatch, closing):
    """Redis can execute each read before its reply disappears."""
    from redis import TimeoutError

    message_id = "lost-reply"
    assert steering.open_steering(message_id)
    assert steering.request_steering(message_id, "first", "s1") == steering.STEERING_QUEUED
    evaluate = steering_redis.eval
    failures = 2

    def lose_reads(script, *args):
        nonlocal failures
        result = evaluate(script, *args)
        if script == steering._READ_LUA and failures:
            failures -= 1
            raise TimeoutError("reply lost")
        return result

    monkeypatch.setattr(steering_redis, "eval", lose_reads)
    if closing:
        assert not steering.close_steering(message_id).confirmed
        assert steering.request_steering(message_id, "late") == steering.STEERING_CLOSED
        assert steering.close_steering(message_id).instructions == [steering.SteeringEntry("first", "s1")]
        assert steering.close_steering(message_id).instructions == []
    else:
        assert steering.take_steering_instructions(message_id) == []
        assert steering.take_steering_instructions(message_id) == [steering.SteeringEntry("first", "s1")]
        assert steering.take_steering_instructions(message_id) == []


def test_unconfirmed_acknowledgement_does_not_reapply(steering_redis, monkeypatch):
    """The same execution can retry an acknowledgement before reading again."""
    from redis import TimeoutError

    message_id = "lost-ack"
    assert steering.open_steering(message_id)
    assert steering.request_steering(message_id, "first", "s1") == steering.STEERING_QUEUED
    evaluate = steering_redis.eval
    reader = steering.SteeringReader()

    def lose_ack(script, *args):
        if script == steering._ACK_LUA:
            raise TimeoutError("ack unavailable")
        return evaluate(script, *args)

    with monkeypatch.context() as failure:
        failure.setattr(steering_redis, "eval", lose_ack)
        assert steering.take_steering_instructions(message_id, reader=reader) == [steering.SteeringEntry("first", "s1")]
    assert steering.close_steering(message_id, reader=reader).instructions == []
    assert not reader.seen


def test_workflow_continuation_moves_pending_instructions(steering_redis):
    """A waiting workflow keeps its pending instructions across message rows."""
    assert steering.open_steering("paused")
    assert steering.request_steering("paused", "first", "s1") == steering.STEERING_QUEUED
    assert steering.resume_steering("paused", "resumed")
    assert steering.resume_steering("paused", "resumed")
    assert steering.request_steering("paused", "late") == steering.STEERING_CLOSED
    assert steering.take_steering_instructions("resumed") == [steering.SteeringEntry("first", "s1")]


def test_parallel_workflow_nodes_do_not_deliver_the_same_instruction(steering_redis):
    """Concurrent workflow branches share one run's checkpoint reader."""
    message_id = "parallel-workflow"
    reader = steering.SteeringReader()
    assert steering.open_steering(message_id)
    assert steering.request_steering(message_id, "first", "s1") == steering.STEERING_QUEUED

    def drain(_):
        return steering.take_steering_instructions(message_id, reader=reader)

    with ThreadPoolExecutor(max_workers=8) as pool:
        entries = [entry for batch in pool.map(drain, range(8)) for entry in batch]
    assert entries == [steering.SteeringEntry("first", "s1")]


def test_steering_arriving_during_a_workflow_node_uses_the_draft(steering_redis):
    """The workflow keeps accepting work across consecutive model nodes."""
    from tests.llm.handlers.test_finalize_message_role import _FakeLLM, _ScriptHandler, _drain, _stop_response
    from tests.llm.handlers.test_steering_delivery import _agent, _messages

    message_id = "workflow"
    assert steering.open_steering(message_id)
    reader = steering.SteeringReader()
    first = _agent(_FakeLLM())
    first.tool_executor.message_id = message_id
    first.tool_executor.workflow_steering = True
    first.tool_executor.steering_reader = reader
    events, _ = _drain(_ScriptHandler().handle_streaming(first, iter(["one"]), {}, _messages()))
    assert events == ["one"]

    second = _agent(_FakeLLM(next_stream=["updated", _stop_response()]))
    second.tool_executor.message_id = message_id
    second.tool_executor.workflow_steering = True
    second.tool_executor.steering_reader = reader

    def provider_stream():
        yield "original "
        assert steering.request_steering(message_id, "use blue", "s1") == steering.STEERING_QUEUED
        yield "draft"
        yield _stop_response()

    events, _ = _drain(_ScriptHandler().handle_streaming(second, provider_stream(), {}, _messages()))
    assert [item for item in events if isinstance(item, str)] == ["updated"]
    assert second.llm.gen_stream_messages_seen[0][-2] == {"role": "assistant", "content": "original draft"}
    assert steering.close_steering(message_id, reader=reader).instructions == []
    assert steering.request_steering(message_id, "late") == steering.STEERING_CLOSED

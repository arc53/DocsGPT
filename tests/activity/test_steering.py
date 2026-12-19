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


@pytest.mark.parametrize('closing,pending', [(False, False), (False, True), (True, False), (True, True)])
def test_checkpoint_ack_calls(steering_redis, monkeypatch, closing, pending):
    """Empty ordinary reads avoid ACK; final reads always clean up the marker."""
    from unittest.mock import Mock

    assert steering.open_steering('ack-calls')
    if pending:
        assert steering.request_steering('ack-calls', 'instruction', 's1') == steering.STEERING_QUEUED
    evaluate = Mock(wraps=steering_redis.eval)
    monkeypatch.setattr(steering_redis, 'eval', evaluate)
    result = steering._read_checkpoint('ack-calls', closing=closing)
    assert result.confirmed
    assert len(result.instructions) == int(pending)
    acknowledgements = [call for call in evaluate.call_args_list if call.args[0] == steering._ACK_LUA]
    assert len(acknowledgements) == int(closing or pending)
    assert bool(steering_redis.exists(steering._key('ack-calls'))) is not closing


def test_redis_fixture_disconnects_after_delete_failure(monkeypatch):
    """Namespace deletion failure must still disconnect both Redis clients."""
    from unittest.mock import Mock

    from docsgpt import cache
    from docsgpt.activity import flags
    from tests.activity.conftest import redis_server

    client = Mock()
    cached = Mock()
    client.delete.side_effect = RuntimeError('cleanup failed')
    monkeypatch.setenv('CACHE_REDIS_URL', 'redis://localhost:6379/0')
    monkeypatch.setattr(flags, '_stop_redis', lambda: client)
    monkeypatch.setattr(cache, '_redis_instance', cached)
    fixture = redis_server.__wrapped__(monkeypatch)
    assert next(fixture) is client
    steering._key('tracked')
    with pytest.raises(RuntimeError, match='cleanup failed'):
        next(fixture)
    client.close.assert_called_once()
    client.connection_pool.disconnect.assert_called_once()
    cached.close.assert_called_once()
    cached.connection_pool.disconnect.assert_called_once()


def test_redis_fixture_disconnects_after_ping_failure(monkeypatch):
    """A setup failure still releases both clients and reports the outage."""
    from unittest.mock import Mock

    from redis import ConnectionError

    from docsgpt import cache
    from docsgpt.activity import flags
    from tests.activity.conftest import redis_server

    client, cached = Mock(), Mock()
    client.ping.side_effect = ConnectionError('offline')
    monkeypatch.setenv('CACHE_REDIS_URL', 'redis://localhost:6379/2')
    monkeypatch.setattr(flags, '_stop_redis', lambda: client)
    monkeypatch.setattr(cache, '_redis_instance', cached)
    with pytest.raises(pytest.fail.Exception, match='Configured Redis is unavailable'):
        next(redis_server.__wrapped__(monkeypatch))
    client.connection_pool.disconnect.assert_called_once()
    cached.connection_pool.disconnect.assert_called_once()


def test_enqueue_retry_after_lost_reply_is_idempotent(steering_redis, monkeypatch):
    """Retries use the same ID before and after a checkpoint."""
    from redis import TimeoutError

    assert steering.open_steering('original')
    evaluate = steering_redis.eval

    def lost_reply(script, *args):
        result = evaluate(script, *args)
        if script == steering._ACCEPT_LUA:
            raise TimeoutError('reply lost')
        return result

    with monkeypatch.context() as failure:
        failure.setattr(steering_redis, 'eval', lost_reply)
        assert steering.request_steering('original', 'first', 's1') == steering.STEERING_UNAVAILABLE
    for _ in range(3):
        assert steering.request_steering('original', 'first', 's1') == steering.STEERING_QUEUED
    assert steering.take_steering_instructions('original') == [steering.SteeringEntry('first', 's1')]
    accepted = steering._key('original') + ':accepted'
    assert not steering_redis.exists(accepted)
    assert steering.request_steering('original', 'first', 's1') == steering.STEERING_QUEUED
    assert steering.close_steering('original').instructions == []
    assert not steering_redis.exists(steering._key('original') + ':acknowledged')
    assert steering.request_steering('original', 'first', 's1') == steering.STEERING_CLOSED


def test_discard_clears_accepted_ids(steering_redis):
    """Discard removes the queue and the IDs it accepted."""
    message_id = "discarded"
    assert steering.open_steering(message_id)
    assert steering.request_steering(message_id, "first", "s1") == steering.STEERING_QUEUED
    accepted = steering._key(message_id) + ":accepted"
    assert steering_redis.hexists(accepted, "s1")
    steering.discard_steering(message_id)
    assert not steering_redis.exists(accepted)
    assert steering.request_steering(message_id, "first", "s1") == steering.STEERING_CLOSED


@pytest.mark.parametrize('result,expected', [(1, True), (0, False), ('timeout', None)])
def test_open_distinguishes_rejection_from_ambiguous_failure(monkeypatch, result, expected):
    """Only a definite rejection disables checkpoints on a reserved queue."""
    from unittest.mock import Mock

    from redis import TimeoutError

    client = Mock()
    if result == 'timeout':
        client.eval.side_effect = TimeoutError('reply lost')
    else:
        client.eval.return_value = result
    monkeypatch.setattr(steering, '_steering_redis', lambda: client)
    assert steering.open_steering('answer') is expected


class _Executor:
    """The steering flags ``ensure_steering_open`` reads and updates."""

    def __init__(self, enabled=False, pending=False, close_confirmed=None, message_id='answer'):
        self.steering_enabled = enabled
        self.steering_pending = pending
        self.steering_close_confirmed = close_confirmed
        self.message_id = message_id


def test_an_unconfirmed_open_stays_pending_for_the_next_checkpoint(monkeypatch):
    """A None open is ambiguous, not a rejection: retry rather than disable."""
    from unittest.mock import Mock

    from redis import TimeoutError

    client = Mock()
    client.eval.side_effect = [TimeoutError('reply lost'), 1]
    monkeypatch.setattr(steering, '_steering_redis', lambda: client)
    executor = _Executor(pending=True)
    assert steering.ensure_steering_open(executor) is False
    assert executor.steering_enabled is False
    assert executor.steering_pending is True
    assert steering.ensure_steering_open(executor) is True
    assert executor.steering_enabled is True
    assert executor.steering_pending is False
    assert client.eval.call_count == 2


def test_a_definite_rejection_ends_the_pending_retries(monkeypatch):
    """Only a confirmed rejection turns pending off, so later checkpoints stop."""
    from unittest.mock import Mock

    client = Mock()
    client.eval.return_value = 0
    monkeypatch.setattr(steering, '_steering_redis', lambda: client)
    executor = _Executor(pending=True)
    assert steering.ensure_steering_open(executor) is False
    assert executor.steering_pending is False
    assert steering.ensure_steering_open(executor) is False
    assert client.eval.call_count == 1


def test_a_confirmed_close_is_never_reopened(monkeypatch):
    """A pending flag left behind by a closed queue cannot revive delivery."""
    from unittest.mock import Mock

    client = Mock()
    monkeypatch.setattr(steering, '_steering_redis', lambda: client)
    executor = _Executor(pending=True, close_confirmed=True)
    assert steering.ensure_steering_open(executor) is False
    client.eval.assert_not_called()


def test_ensure_does_nothing_for_a_disabled_or_unreserved_executor():
    """Instances without a pending open and runs without a message id stay off."""
    assert steering.ensure_steering_open(None) is False
    assert steering.ensure_steering_open(_Executor()) is False
    assert steering.ensure_steering_open(_Executor(pending=True, message_id=None)) is False

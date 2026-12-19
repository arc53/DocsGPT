"""Regression: a command dispatched in one process reaches a session in another.

This reproduces the scheduled-run failure. The agent runs inside a Celery
worker (``worker_broker``) while the device's SSE session lives in the web
process (``web_broker``). With the old in-process broker these two never
shared state, so every scheduled invocation timed out. Backed by one Redis
(here a shared ``FakeRedis``), dispatch and drain cross the process line.
"""

from __future__ import annotations

import time

from docsgpt.devices.broker import DeviceBroker


def test_dispatch_in_worker_reaches_session_in_web(monkeypatch, fake_redis):
    monkeypatch.setattr(
        "docsgpt.devices.broker.get_redis_instance", lambda: fake_redis
    )
    worker_broker = DeviceBroker()  # e.g. Celery scheduled run
    web_broker = DeviceBroker()  # e.g. gunicorn web tier holding the SSE socket

    # 1) Agent (worker process) dispatches a command.
    envelope = {
        "invocation_id": "inv_xproc",
        "action": "run_command",
        "params": {"command": "echo hi"},
    }
    worker_broker.dispatch_invocation("dev_1", "user_1", envelope)

    # 2) Device polls/upgrades on the web process and receives the command.
    assert web_broker.claim_ticket("dev_1", 30) is not None
    sess = web_broker.register_session("dev_1", "user_1")
    delivered = web_broker.next_command(sess, timeout=0.1)
    assert delivered is not None
    assert delivered["invocation_id"] == "inv_xproc"
    assert delivered["params"]["command"] == "echo hi"

    # 3) Device streams output back through the web process.
    web_broker.submit_output_chunk("inv_xproc", {"stream": "stdout", "chunk": "hi\n"})
    web_broker.submit_output_chunk(
        "inv_xproc",
        {"stream": "control", "exit_code": 0, "duration_ms": 7},
    )

    # 4) The worker's drain (what the tool does) sees the full result.
    deadline = time.time() + 2.0
    chunks = list(
        worker_broker.drain_output("inv_xproc", timeout=0.05, deadline=deadline)
    )
    stdout = "".join(c.get("chunk", "") for c in chunks if c.get("stream") == "stdout")
    control = [c for c in chunks if c.get("stream") == "control"]
    assert stdout == "hi\n"
    assert control and control[0]["exit_code"] == 0

    # And the metadata snapshot reflects completion across instances.
    final = worker_broker.get_invocation("inv_xproc")
    assert final is not None
    assert final.completed is True
    assert final.exit_code == 0
    assert final.stdout_bytes == len("hi\n")


def test_denied_ack_unblocks_drain(monkeypatch, fake_redis):
    # A denial on the web side must promptly stop a worker-side drain.
    monkeypatch.setattr(
        "docsgpt.devices.broker.get_redis_instance", lambda: fake_redis
    )
    worker_broker = DeviceBroker()
    web_broker = DeviceBroker()

    worker_broker.dispatch_invocation(
        "dev_2", "user_2", {"invocation_id": "inv_deny", "action": "run_command"}
    )
    web_broker.submit_ack("inv_deny", "denied", reason="user rejected")

    deadline = time.time() + 2.0
    chunks = list(
        worker_broker.drain_output("inv_deny", timeout=0.05, deadline=deadline)
    )
    assert chunks and chunks[-1]["stream"] == "control"
    assert chunks[-1]["error"] == "denied"


def test_a_denial_after_an_accept_does_not_end_the_invocation(monkeypatch, fake_redis):
    # The first answer stands, as in the audit row: a later denial must not end the run.
    monkeypatch.setattr(
        "docsgpt.devices.broker.get_redis_instance", lambda: fake_redis
    )
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    broker = DeviceBroker()
    broker.dispatch_invocation(
        "dev_3", "user_3", {"invocation_id": "inv_twice", "action": "run_command"}
    )

    assert broker.submit_ack("inv_twice", "accepted") == "accepted"
    assert broker.submit_ack("inv_twice", "denied", reason="changed my mind") == "accepted"

    inv = broker.get_invocation("inv_twice")
    assert inv is not None
    assert inv.decision == "accepted"
    assert inv.completed is False
    chunks = list(broker.drain_output("inv_twice", timeout=0.05, deadline=time.time()))
    assert not [c for c in chunks if c.get("error") == "denied"]


def test_a_repeated_denial_finishes_an_invocation_a_failed_write_left_open(monkeypatch, fake_redis):
    # The device retries an ack the server answered with a 503: the same answer re-applies its writes.
    monkeypatch.setattr(
        "docsgpt.devices.broker.get_redis_instance", lambda: fake_redis
    )
    broker = DeviceBroker()
    broker.dispatch_invocation(
        "dev_4", "user_4", {"invocation_id": "inv_retry", "action": "run_command"}
    )
    real_xadd = fake_redis.xadd
    calls = {"n": 0}

    def flaky_xadd(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("redis went away")
        return real_xadd(*args, **kwargs)

    monkeypatch.setattr(fake_redis, "xadd", flaky_xadd)

    assert broker.submit_ack("inv_retry", "denied") is None
    assert broker.submit_ack("inv_retry", "denied") == "denied"

    inv = broker.get_invocation("inv_retry")
    assert inv is not None
    assert inv.decision == "denied"
    assert inv.completed is True
    chunks = list(broker.drain_output("inv_retry", timeout=0.05, deadline=time.time() + 1.0))
    assert chunks and chunks[-1]["stream"] == "control"
    assert chunks[-1]["error"] == "denied"


def test_an_ack_without_redis_or_for_an_unknown_invocation_stands_for_nothing(monkeypatch, fake_redis):
    # None tells the route the broker couldn't store the answer (a 503 the device retries).
    monkeypatch.setattr("docsgpt.devices.broker.get_redis_instance", lambda: None)
    assert DeviceBroker().submit_ack("inv_any", "accepted") is None
    monkeypatch.setattr("docsgpt.devices.broker.get_redis_instance", lambda: fake_redis)
    assert DeviceBroker().submit_ack("inv_unknown", "accepted") is None

"""``run_command``'s audit row: written before the command is queued, so the device's answer can land on it."""

from __future__ import annotations

import pytest

from docsgpt.agents.tools import remote_device
from docsgpt.agents.tools.remote_device import RemoteDeviceTool

DEVICE = {"id": "dev_1", "user_id": "u1", "name": "laptop", "status": "active", "approval_mode": "full"}


class _Ctx:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False


class _Audit:
    """An in-memory ``device_audit_log``: an update only lands on a row that exists."""

    rows: dict = {}

    def __init__(self, _conn):
        pass

    def record_dispatch(self, **kwargs):
        _Audit.rows[kwargs["invocation_id"]] = dict(kwargs)

    def record_decision(self, invocation_id, decision):
        row = _Audit.rows.get(invocation_id)
        if row is None:
            return False
        row["decision"] = decision
        return True

    def record_result(self, invocation_id, **kwargs):
        row = _Audit.rows.get(invocation_id)
        if row is None:
            return False
        row.update({k: v for k, v in kwargs.items() if v is not None})
        return True


class _Patterns:
    def __init__(self, _conn):
        pass

    def has_pattern(self, *args):
        return False


@pytest.fixture()
def tool(broker_env, monkeypatch):
    broker, fake = broker_env
    _Audit.rows = {}
    monkeypatch.setattr(remote_device, "get_broker", lambda: broker)
    monkeypatch.setattr(remote_device, "db_session", _Ctx)
    monkeypatch.setattr(remote_device, "db_readonly", _Ctx)
    monkeypatch.setattr(remote_device, "DeviceAuditLogRepository", _Audit)
    monkeypatch.setattr(remote_device, "DeviceAutoApprovePatternsRepository", _Patterns)
    monkeypatch.setattr(RemoteDeviceTool, "_load_device", lambda self: dict(DEVICE))
    monkeypatch.setattr(RemoteDeviceTool, "_background_call", staticmethod(lambda: None))
    return RemoteDeviceTool(config={"device_id": "dev_1"}, user_id="u1"), broker


def test_an_answer_that_arrives_as_the_command_is_queued_lands_on_the_row(tool, monkeypatch):
    instance, broker = tool
    queue = broker.dispatch_invocation

    def dispatch_then_answer(device_id, user_id, envelope, **kwargs):
        # The row must already exist when the command reaches the queue.
        assert envelope["invocation_id"] in _Audit.rows
        inv = queue(device_id, user_id, envelope, **kwargs)
        # The device answers and finishes before the tool's next line runs.
        _Audit(None).record_decision(inv.invocation_id, "accepted")
        broker.submit_ack(inv.invocation_id, "accepted")
        broker.submit_output_chunk(inv.invocation_id, {"stream": "control", "exit_code": 0, "duration_ms": 1})
        return inv

    monkeypatch.setattr(broker, "dispatch_invocation", dispatch_then_answer)
    result = instance.execute_action("run_command", command="echo hi")
    assert result["exit_code"] == 0
    (row,) = _Audit.rows.values()
    assert row["decision"] == "accepted"
    assert row["decision_reason"] == "full_access_passthrough"


def test_a_failed_dispatch_keeps_its_row_and_records_the_error(tool, monkeypatch):
    instance, _broker = tool
    monkeypatch.setattr("docsgpt.devices.broker.get_redis_instance", lambda: None)
    result = instance.execute_action("run_command", command="ls")
    assert result["error"] == "device broker unavailable"
    (row,) = _Audit.rows.values()
    assert row["decision"] == "dispatched"
    assert row["error"] == "device broker unavailable"
    assert row["finished_at"] is not None


def test_an_audit_write_that_fails_still_runs_the_command(tool, monkeypatch):
    instance, broker = tool

    def broken(self, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(_Audit, "record_dispatch", broken)
    queued = []
    queue = broker.dispatch_invocation

    def dispatch(device_id, user_id, envelope, **kwargs):
        inv = queue(device_id, user_id, envelope, **kwargs)
        queued.append(inv.invocation_id)
        broker.submit_output_chunk(inv.invocation_id, {"stream": "control", "exit_code": 0})
        return inv

    monkeypatch.setattr(broker, "dispatch_invocation", dispatch)
    assert instance.execute_action("run_command", command="ls")["exit_code"] == 0
    assert len(queued) == 1

"""Tests for ``DeviceAuditLogRepository`` (paging, the device's answer) against real Postgres."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import Connection, text

from docsgpt.storage.db.repositories.device_audit_log import DeviceAuditLogRepository


@pytest.fixture()
def seeded(pg_conn):
    """Five audit rows for ``dev-1`` (two share a created_at) plus one foreign row."""
    pg_conn.execute(
        text(
            "INSERT INTO devices "
            "(id, user_id, name, machine_pubkey_fingerprint, token_hash, status) VALUES "
            "('dev-1', 'u-dev', 'laptop', 'fp-1', 'hash-1', 'active'), "
            "('dev-2', 'u-dev', 'desktop', 'fp-2', 'hash-2', 'active')"
        )
    )
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    stamps = [base, base + timedelta(minutes=1), base + timedelta(minutes=2),
              base + timedelta(minutes=2), base + timedelta(minutes=3)]
    for i, ts in enumerate(stamps):
        pg_conn.execute(
            text(
                "INSERT INTO device_audit_log "
                "(device_id, user_id, invocation_id, action, command, "
                " approval_mode, decision, issued_at, created_at) VALUES "
                "('dev-1', 'u-dev', :inv, 'run_command', 'ls', 'ask', 'dispatched', :ts, :ts)"
            ),
            {"inv": f"inv-{i}", "ts": ts},
        )
    pg_conn.execute(
        text(
            "INSERT INTO device_audit_log "
            "(device_id, user_id, invocation_id, action, command, "
            " approval_mode, decision, issued_at, created_at) VALUES "
            "('dev-2', 'u-dev', 'other', 'run_command', 'ls', 'ask', 'dispatched', :ts, :ts)"
        ),
        {"ts": base},
    )
    return DeviceAuditLogRepository(pg_conn)


def test_default_is_newest_first_with_id_tie_breaker(seeded):
    rows = seeded.list_for_device("dev-1", "u-dev")
    # inv-3 and inv-2 share created_at; the higher id (inv-3) comes first.
    assert [r["invocation_id"] for r in rows] == ["inv-4", "inv-3", "inv-2", "inv-1", "inv-0"]


def test_limit_and_offset_page_each_row_once(seeded):
    seen = []
    for offset in (0, 2, 4):
        seen += [r["invocation_id"] for r in seeded.list_for_device("dev-1", "u-dev", limit=2, offset=offset)]
    assert seen == ["inv-4", "inv-3", "inv-2", "inv-1", "inv-0"]
    assert seeded.list_for_device("dev-1", "u-dev", limit=2, offset=6) == []


def test_scoped_to_device_and_user(seeded):
    assert seeded.list_for_device("dev-1", "someone-else") == []
    assert [r["invocation_id"] for r in seeded.list_for_device("dev-2", "u-dev")] == ["other"]


@pytest.mark.parametrize(
    ("approval_mode", "answer", "stored"),
    [
        ("ask", "accepted", "accepted"),
        ("full", "accepted", "auto_approved"),
        ("ask", "auto_approved", "auto_approved"),
        ("ask", "denied", "denied"),
        ("full", "denied", "denied"),
    ],
)
def test_record_decision_writes_the_device_answer(seeded, approval_mode, answer, stored):
    row = seeded.record_dispatch(
        device_id="dev-1", user_id="u-dev", invocation_id="inv-ack", command="ls",
        approval_mode=approval_mode, decision="dispatched", decision_reason="full_access_passthrough",
        issued_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
    )
    assert row["decision"] == "dispatched"
    assert seeded.record_decision("inv-ack", answer) is True
    after = next(r for r in seeded.list_for_device("dev-1", "u-dev") if r["invocation_id"] == "inv-ack")
    assert after["decision"] == stored
    # The server's own reason for asking (or not) is kept.
    assert after["decision_reason"] == "full_access_passthrough"


@pytest.mark.parametrize(
    ("approval_mode", "first", "second", "stored"),
    [
        ("ask", "denied", "accepted", "denied"),
        ("ask", "accepted", "denied", "accepted"),
        ("full", "accepted", "denied", "auto_approved"),
        ("full", "denied", "accepted", "denied"),
    ],
)
def test_record_decision_keeps_the_first_answer(seeded, approval_mode, first, second, stored):
    seeded.record_dispatch(
        device_id="dev-1", user_id="u-dev", invocation_id="inv-twice", command="ls",
        approval_mode=approval_mode, decision="dispatched", decision_reason=None,
        issued_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
    )
    assert seeded.record_decision("inv-twice", first) is True
    # A second answer (a buggy or compromised device) changes nothing.
    assert seeded.record_decision("inv-twice", second) is False
    after = next(r for r in seeded.list_for_device("dev-1", "u-dev") if r["invocation_id"] == "inv-twice")
    assert after["decision"] == stored


def test_record_decision_for_an_unknown_invocation_updates_nothing(seeded):
    assert seeded.record_decision("inv-missing", "accepted") is False


@pytest.mark.parametrize("field", ["stdout_sha256", "stderr_sha256"])
def test_result_does_not_accept_output_hashes(seeded: DeviceAuditLogRepository, field: str) -> None:
    """Result writers can report output sizes, but cannot set legacy hashes."""
    with pytest.raises(TypeError, match=field):
        seeded.record_result("inv-0", **{field: "a" * 64})


@pytest.mark.parametrize("legacy_hash", [None, "a" * 64])
def test_result_keeps_both_audit_feeds_compatible(
    seeded: DeviceAuditLogRepository, pg_conn: Connection, legacy_hash: str | None
) -> None:
    """Partial updates keep the device decision, timestamps and legacy fields in both feeds."""
    if legacy_hash:
        pg_conn.execute(
            text("UPDATE device_audit_log SET stdout_sha256 = :hash WHERE invocation_id = 'inv-0'"),
            {"hash": legacy_hash},
        )
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    finish = start + timedelta(milliseconds=250)
    assert seeded.record_decision("inv-0", "accepted")
    assert seeded.record_result("inv-0", started_at=start, stdout_bytes=0)
    assert seeded.record_result(
        "inv-0", finished_at=finish, duration_ms=250, exit_code=1, stderr_bytes=13, error="command failed"
    )

    for feed in (seeded.list_for_device("dev-1", "u-dev"), seeded.list_global(decision="accepted")):
        row = next(entry for entry in feed if entry["invocation_id"] == "inv-0")
        assert row["stdout_sha256"] == legacy_hash
        assert row["stderr_sha256"] is None
        assert row["decision"] == "accepted"
        assert datetime.fromisoformat(row["issued_at"]) == start
        assert datetime.fromisoformat(row["started_at"]) == start
        assert datetime.fromisoformat(row["finished_at"]) == finish
        assert row["duration_ms"] == 250
        assert row["exit_code"] == 1
        assert row["stdout_bytes"] == 0
        assert row["stderr_bytes"] == 13
        assert row["error"] == "command failed"

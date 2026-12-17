"""Round-trip monitor pause codes against legacy rows."""

from datetime import datetime, timedelta, timezone
from importlib import import_module
from unittest.mock import patch

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text

from docsgpt.storage.db.repositories.conversations import ConversationsRepository
from docsgpt.storage.db.repositories.monitors import MonitorsRepository


def test_monitor_pause_codes(pg_conn: Connection) -> None:
    """Only recognized pauses on monitor schedules get codes. Every raw reason survives."""
    migration = import_module("docsgpt.alembic.versions.0076_monitor_paused_kind")
    conversation_id = str(ConversationsRepository(pg_conn).create("owner", "chat")["id"])
    monitors = MonitorsRepository(pg_conn)
    cases = [
        ("paused", "paused by the user", "user"),
        ("paused", "repeated errors", "errors"),
        ("paused", "unreachable since 2026-01-01T02:34:56.123456Z", "unreachable"),
        ("paused", "unreachable since yesterday", None),
        ("paused", "woke too often", "breaker"),
        ("paused", "judge budget used up", "budget"),
        ("paused", "source no longer allowed", "revoked"),
        ("paused", "unknown", None),
        ("paused", None, None),
        ("active", "repeated errors", None),
        ("completed", "woke too often", None),
        ("cancelled", "cancelled by the user", None),
        ("other-trigger", "repeated errors", None),
    ]
    expected = {}
    with patch.object(migration, "op", Operations(MigrationContext.configure(pg_conn))):
        migration.downgrade()
        migration.downgrade()
        for status, reason, kind in cases:
            monitor = monitors.create(
                user_id="owner",
                agent_id=None,
                conversation_id=conversation_id,
                description="Monitor",
                source_type="webpage",
                spec={},
                on_match="Notify me",
                end_at=datetime.now(timezone.utc) + timedelta(days=1),
                next_run_at=None,
                max_wakes=1,
            )
            mid = monitor["id"]
            assert "paused_kind" not in monitor
            if status == "other-trigger":
                pg_conn.execute(
                    text(
                        "UPDATE schedules SET status = 'paused', trigger_type = 'once', run_at = now() WHERE id = :id"
                    ),
                    {"id": mid},
                )
            else:
                monitors.set_schedule(mid, status=status)
            monitors.update(mid, {"paused_reason": reason})
            expected[mid] = (kind, reason)

        for _ in range(2):
            migration.upgrade()
            migration.upgrade()
            for mid, (kind, reason) in expected.items():
                row = monitors.get_internal(mid)
                assert row["paused_kind"] == kind
                assert row["paused_reason"] == reason
            migration.downgrade()
            for mid, (_, reason) in expected.items():
                row = monitors.get_internal(mid)
                assert "paused_kind" not in row
                assert row["paused_reason"] == reason

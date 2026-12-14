"""Tests for the reconciler beat task.

Seeds stuck rows of each kind (Q1 messages, Q2 proposed tool calls, Q3
executed tool calls) and verifies that ``run_reconciliation`` either
retries (Q1 within 3 attempts) or escalates them to terminal status
with both a structured logger error and a stack_logs row.
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import text


# ---------------------------------------------------------------------------
# Helpers — seed rows in shapes that mirror the live writers (T3 reserve_message
# for stuck messages, T8 record_proposed for tool_call_attempts).
# ---------------------------------------------------------------------------


def _create_conv(conn, user_id: str = "u-1") -> dict:
    from docsgpt.storage.db.repositories.conversations import (
        ConversationsRepository,
    )

    return ConversationsRepository(conn).create(user_id, "rec test")


def _seed_pending_message(
    conn,
    *,
    user_id: str = "u-1",
    age_minutes: int = 6,
    status: str = "pending",
) -> dict:
    """Insert a conversation_messages row in ``status`` with stale ``timestamp``."""
    conv = _create_conv(conn, user_id=user_id)
    row = conn.execute(
        text(
            """
            INSERT INTO conversation_messages (
                conversation_id, position, prompt, response, status,
                user_id, timestamp
            )
            VALUES (
                CAST(:conv_id AS uuid), 0, :prompt, :resp, :status,
                :user_id,
                clock_timestamp() - make_interval(mins => :age)
            )
            RETURNING id
            """
        ),
        {
            "conv_id": conv["id"],
            "prompt": "hello",
            "resp": "",
            "status": status,
            "user_id": user_id,
            "age": age_minutes,
        },
    ).fetchone()
    return {"id": str(row[0]), "conversation_id": conv["id"], "user_id": user_id}


def _seed_resuming_state(conn, msg: dict, *, secs_ago: int) -> None:
    """Insert ``msg``'s pending_tool_state row in ``resuming`` with ``resumed_at`` backdated."""
    conn.execute(
        text(
            """
            INSERT INTO pending_tool_state (
                conversation_id, user_id, messages, pending_tool_calls,
                tools_dict, tool_schemas, agent_config,
                created_at, expires_at, status, resumed_at
            )
            VALUES (
                CAST(:conv_id AS uuid), :user_id,
                '[]'::jsonb, '[]'::jsonb, '{}'::jsonb, '[]'::jsonb, CAST(:cfg AS json),
                clock_timestamp(),
                clock_timestamp() + interval '30 minutes',
                'resuming',
                clock_timestamp() - make_interval(secs => :secs_ago)
            )
            """
        ),
        {
            "conv_id": msg["conversation_id"], "user_id": msg["user_id"],
            "cfg": json.dumps({"reserved_message_id": msg["id"]}), "secs_ago": secs_ago,
        },
    )


def _seed_pending_state(conn, msg: dict, *, expires_in_minutes: int = 30) -> None:
    """Insert ``msg``'s paused ``pending_tool_state`` row (status='pending').

    A negative ``expires_in_minutes`` simulates a TTL-expired row that
    the cleanup janitor hasn't yet reaped.
    """
    conn.execute(
        text(
            """
            INSERT INTO pending_tool_state (
                conversation_id, user_id, messages, pending_tool_calls,
                tools_dict, tool_schemas, agent_config,
                created_at, expires_at, status, resumed_at
            )
            VALUES (
                CAST(:conv_id AS uuid), :user_id,
                '[]'::jsonb, '[]'::jsonb, '{}'::jsonb, '[]'::jsonb, CAST(:cfg AS json),
                clock_timestamp(),
                clock_timestamp() + make_interval(mins => :exp),
                'pending',
                NULL
            )
            """
        ),
        {
            "conv_id": msg["conversation_id"], "user_id": msg["user_id"],
            "cfg": json.dumps({"reserved_message_id": msg["id"]}), "exp": expires_in_minutes,
        },
    )


def _seed_tool_call(
    conn,
    *,
    call_id: str,
    status: str,
    tool_name: str = "notes",
    age_minutes: int = 16,
    tool_id: str | None = None,
    arguments: dict | None = None,
    action_name: str = "view",
) -> None:
    """Insert a tool_call_attempts row, then backdate ``attempted_at``/``updated_at``."""
    conn.execute(
        text(
            """
            INSERT INTO tool_call_attempts (
                call_id, tool_id, tool_name, action_name, arguments, status
            )
            VALUES (
                :call_id, CAST(:tool_id AS uuid), :tool_name, :action_name,
                CAST(:arguments AS jsonb), :status
            )
            """
        ),
        {
            "call_id": call_id,
            "tool_id": tool_id,
            "tool_name": tool_name,
            "action_name": action_name,
            "arguments": json.dumps(arguments or {}),
            "status": status,
        },
    )
    # The set_updated_at BEFORE-UPDATE trigger would clobber updated_at;
    # disable it briefly so the backdate lands.
    conn.execute(text("ALTER TABLE tool_call_attempts DISABLE TRIGGER USER"))
    try:
        conn.execute(
            text(
                """
                UPDATE tool_call_attempts
                SET attempted_at = clock_timestamp() - make_interval(mins => :age),
                    updated_at = clock_timestamp() - make_interval(mins => :age)
                WHERE call_id = :call_id
                """
            ),
            {"call_id": call_id, "age": age_minutes},
        )
    finally:
        conn.execute(text("ALTER TABLE tool_call_attempts ENABLE TRIGGER USER"))


def _stack_logs_count(conn, query: str | None = None) -> int:
    if query is None:
        result = conn.execute(text("SELECT count(*) FROM stack_logs"))
    else:
        result = conn.execute(
            text("SELECT count(*) FROM stack_logs WHERE query = :q"),
            {"q": query},
        )
    return int(result.scalar() or 0)


@contextmanager
def _route_engine_to(pg_conn):
    """Patch ``get_engine`` so the run_reconciliation reuses the test conn."""

    @contextmanager
    def _fake_begin():
        # The repository writes happen on this connection; rolling back
        # at the end of the test cleans them up.
        yield pg_conn

    fake_engine = MagicMock()
    fake_engine.begin = _fake_begin

    with patch(
        "docsgpt.api.user.reconciliation.get_engine",
        return_value=fake_engine,
    ):
        yield


# ---------------------------------------------------------------------------
# Q1 — stuck messages
# ---------------------------------------------------------------------------


class TestStuckMessages:
    @pytest.mark.unit
    def test_first_two_attempts_increment_only(self, pg_conn):
        from docsgpt.api.user.reconciliation import run_reconciliation

        msg = _seed_pending_message(pg_conn)

        with _route_engine_to(pg_conn):
            r1 = run_reconciliation()
            r2 = run_reconciliation()

        assert r1["messages_failed"] == 0
        assert r2["messages_failed"] == 0

        row = pg_conn.execute(
            text(
                "SELECT status, message_metadata "
                "FROM conversation_messages WHERE id = CAST(:id AS uuid)"
            ),
            {"id": msg["id"]},
        ).fetchone()
        assert row[0] == "pending"
        assert row[1]["reconcile_attempts"] == 2

    @pytest.mark.unit
    def test_third_attempt_marks_failed_and_emits_alert(self, pg_conn, caplog):
        from docsgpt.api.user.reconciliation import run_reconciliation

        msg = _seed_pending_message(pg_conn)
        before_logs = _stack_logs_count(pg_conn, "reconciler_message_failed")

        with _route_engine_to(pg_conn), caplog.at_level(
            logging.ERROR, logger="docsgpt.api.user.reconciliation",
        ):
            run_reconciliation()
            run_reconciliation()
            r3 = run_reconciliation()

        assert r3["messages_failed"] == 1

        row = pg_conn.execute(
            text(
                "SELECT status, message_metadata "
                "FROM conversation_messages WHERE id = CAST(:id AS uuid)"
            ),
            {"id": msg["id"]},
        ).fetchone()
        assert row[0] == "failed"
        assert row[1]["reconcile_attempts"] == 3
        assert "reconciler:" in (row[1].get("error") or "")

        # Structured alert + stack_logs row both surface the failure.
        assert any(
            "reconciler alert" in rec.getMessage()
            and rec.levelname == "ERROR"
            and getattr(rec, "alert", None) == "reconciler_message_failed"
            for rec in caplog.records
        )
        assert (
            _stack_logs_count(pg_conn, "reconciler_message_failed")
            == before_logs + 1
        )

    @pytest.mark.unit
    def test_a_failed_stream_marks_its_chat_unread(self, pg_conn):
        # Activity shows a failed chat only while it is unread.
        from docsgpt.api.user.reconciliation import run_reconciliation

        msg = _seed_pending_message(pg_conn, status="streaming")
        with _route_engine_to(pg_conn), patch(
            "docsgpt.notifications.presence.is_watching", return_value=False,
        ):
            for _ in range(3):
                run_reconciliation()

        unread_at = pg_conn.execute(
            text("SELECT unread_at FROM conversations WHERE id = CAST(:id AS uuid)"),
            {"id": msg["conversation_id"]},
        ).scalar()
        assert unread_at is not None

    @pytest.mark.unit
    def test_streaming_status_also_eligible(self, pg_conn):
        from docsgpt.api.user.reconciliation import run_reconciliation

        msg = _seed_pending_message(pg_conn, status="streaming")
        with _route_engine_to(pg_conn):
            run_reconciliation()
            run_reconciliation()
            run_reconciliation()

        row = pg_conn.execute(
            text(
                "SELECT status FROM conversation_messages "
                "WHERE id = CAST(:id AS uuid)"
            ),
            {"id": msg["id"]},
        ).fetchone()
        assert row[0] == "failed"

    @pytest.mark.unit
    def test_skipped_when_active_resuming_state(self, pg_conn):
        from docsgpt.api.user.reconciliation import run_reconciliation

        msg = _seed_pending_message(pg_conn)
        # Active resume started 60 seconds ago — within 10-min grace.
        _seed_resuming_state(pg_conn, msg, secs_ago=60)

        with _route_engine_to(pg_conn):
            r = run_reconciliation()

        assert r["messages_failed"] == 0
        row = pg_conn.execute(
            text(
                "SELECT status, message_metadata "
                "FROM conversation_messages WHERE id = CAST(:id AS uuid)"
            ),
            {"id": msg["id"]},
        ).fetchone()
        assert row[0] == "pending"
        # No attempts recorded: row was skipped, not just not-yet-failed.
        assert "reconcile_attempts" not in row[1]

    @pytest.mark.unit
    def test_stale_resuming_does_not_skip(self, pg_conn):
        from docsgpt.api.user.reconciliation import run_reconciliation

        msg = _seed_pending_message(pg_conn)
        # 11 minutes ago — past the 10-minute grace window.
        _seed_resuming_state(pg_conn, msg, secs_ago=11 * 60)

        with _route_engine_to(pg_conn):
            run_reconciliation()

        row = pg_conn.execute(
            text(
                "SELECT message_metadata FROM conversation_messages "
                "WHERE id = CAST(:id AS uuid)"
            ),
            {"id": msg["id"]},
        ).fetchone()
        # Stale resuming shouldn't shield: attempt counter must have moved.
        assert row[0].get("reconcile_attempts") == 1

    @pytest.mark.unit
    def test_fresh_message_left_alone(self, pg_conn):
        from docsgpt.api.user.reconciliation import run_reconciliation

        # 1 minute old — well under the 5-minute threshold.
        msg = _seed_pending_message(pg_conn, age_minutes=1)

        with _route_engine_to(pg_conn):
            r = run_reconciliation()

        assert r["messages_failed"] == 0
        row = pg_conn.execute(
            text(
                "SELECT status, message_metadata FROM conversation_messages "
                "WHERE id = CAST(:id AS uuid)"
            ),
            {"id": msg["id"]},
        ).fetchone()
        assert row[0] == "pending"
        assert "reconcile_attempts" not in row[1]

    @pytest.mark.unit
    def test_skipped_when_paused_pending_state_active(self, pg_conn):
        """A paused conversation (PT.status='pending') must not get failed
        while the user is still considering tool approval. The PT row's
        own ``expires_at`` TTL is the abandonment signal.
        """
        from docsgpt.api.user.reconciliation import run_reconciliation

        msg = _seed_pending_message(pg_conn)
        _seed_pending_state(pg_conn, msg, expires_in_minutes=30)

        with _route_engine_to(pg_conn):
            r1 = run_reconciliation()
            r2 = run_reconciliation()
            r3 = run_reconciliation()

        assert r1["messages_failed"] == 0
        assert r2["messages_failed"] == 0
        assert r3["messages_failed"] == 0
        row = pg_conn.execute(
            text(
                "SELECT status, message_metadata FROM conversation_messages "
                "WHERE id = CAST(:id AS uuid)"
            ),
            {"id": msg["id"]},
        ).fetchone()
        assert row[0] == "pending"
        # No attempts recorded: the row was excluded from the sweep, not
        # just held under the 3-attempt threshold.
        assert "reconcile_attempts" not in row[1]

    @pytest.mark.unit
    def test_expired_pending_state_does_not_skip(self, pg_conn):
        """When the PT row's TTL has expired but the cleanup janitor
        hasn't reaped it yet, the message becomes eligible immediately
        — we don't wait an extra ~60s for janitor cadence to align.
        """
        from docsgpt.api.user.reconciliation import run_reconciliation

        msg = _seed_pending_message(pg_conn)
        _seed_pending_state(pg_conn, msg, expires_in_minutes=-1)

        with _route_engine_to(pg_conn):
            run_reconciliation()

        row = pg_conn.execute(
            text(
                "SELECT message_metadata FROM conversation_messages "
                "WHERE id = CAST(:id AS uuid)"
            ),
            {"id": msg["id"]},
        ).fetchone()
        assert row[0].get("reconcile_attempts") == 1


# ---------------------------------------------------------------------------
# Q2 — proposed tool calls (side effect unknown)
# ---------------------------------------------------------------------------


class TestStuckProposedToolCalls:
    @pytest.mark.unit
    def test_marks_proposed_failed_with_alert(self, pg_conn, caplog):
        from docsgpt.api.user.reconciliation import run_reconciliation

        _seed_tool_call(pg_conn, call_id="cp-1", status="proposed", age_minutes=6)
        before = _stack_logs_count(pg_conn, "reconciler_tool_call_failed_proposed")

        with _route_engine_to(pg_conn), caplog.at_level(
            logging.ERROR, logger="docsgpt.api.user.reconciliation",
        ):
            r = run_reconciliation()

        assert r["tool_calls_failed"] == 1
        row = pg_conn.execute(
            text("SELECT status, error FROM tool_call_attempts WHERE call_id = :id"),
            {"id": "cp-1"},
        ).fetchone()
        assert row[0] == "failed"
        # The row is written immediately before the tool runs, so an abandoned
        # stream leaves no side effect at all — the message must not imply one.
        assert "never advanced past 'proposed'" in (row[1] or "")
        assert "no side effect was committed" in (row[1] or "")

        assert any(
            getattr(rec, "alert", None) == "reconciler_tool_call_failed_proposed"
            for rec in caplog.records
        )
        assert (
            _stack_logs_count(pg_conn, "reconciler_tool_call_failed_proposed")
            == before + 1
        )

    @pytest.mark.unit
    def test_fresh_proposed_left_alone(self, pg_conn):
        from docsgpt.api.user.reconciliation import run_reconciliation

        _seed_tool_call(pg_conn, call_id="cp-2", status="proposed", age_minutes=2)

        with _route_engine_to(pg_conn):
            r = run_reconciliation()

        assert r["tool_calls_failed"] == 0
        row = pg_conn.execute(
            text("SELECT status FROM tool_call_attempts WHERE call_id = :id"),
            {"id": "cp-2"},
        ).fetchone()
        assert row[0] == "proposed"


# ---------------------------------------------------------------------------
# Q3 — executed tool calls (escalate to failed; manual cleanup expected)
# ---------------------------------------------------------------------------


class TestStuckExecutedToolCalls:
    @pytest.mark.unit
    def test_executed_past_ttl_marked_failed_with_alert(self, pg_conn, caplog):
        from docsgpt.api.user.reconciliation import run_reconciliation

        _seed_tool_call(
            pg_conn, call_id="ce-1", status="executed",
            tool_name="notes", age_minutes=16,
        )
        before = _stack_logs_count(pg_conn, "reconciler_tool_call_failed_executed")

        with _route_engine_to(pg_conn), caplog.at_level(
            logging.ERROR, logger="docsgpt.api.user.reconciliation",
        ):
            r = run_reconciliation()

        assert r["tool_calls_failed"] == 1
        row = pg_conn.execute(
            text("SELECT status, error FROM tool_call_attempts WHERE call_id = :id"),
            {"id": "ce-1"},
        ).fetchone()
        assert row[0] == "failed"
        # The tool SUCCEEDED here; confirmation only lands when the whole turn
        # finalizes, so a healthy long turn reaches this state and the message
        # must not assert that cleanup is required.
        assert "executed but not confirmed" in (row[1] or "")
        assert "The tool SUCCEEDED" in (row[1] or "")
        assert any(
            getattr(rec, "alert", None) == "reconciler_tool_call_failed_executed"
            for rec in caplog.records
        )
        assert (
            _stack_logs_count(pg_conn, "reconciler_tool_call_failed_executed")
            == before + 1
        )

    @pytest.mark.unit
    def test_fresh_executed_left_alone(self, pg_conn):
        from docsgpt.api.user.reconciliation import run_reconciliation

        _seed_tool_call(
            pg_conn, call_id="ce-2", status="executed",
            tool_name="notes", age_minutes=5,  # under 15-min threshold
        )

        with _route_engine_to(pg_conn):
            r = run_reconciliation()

        assert r["tool_calls_failed"] == 0
        row = pg_conn.execute(
            text("SELECT status FROM tool_call_attempts WHERE call_id = :id"),
            {"id": "ce-2"},
        ).fetchone()
        assert row[0] == "executed"


# ---------------------------------------------------------------------------
# Q4 — stalled ingest checkpoints (escalate to terminal 'stalled' + alert)
# ---------------------------------------------------------------------------


def _seed_ingest_progress(
    conn,
    *,
    source_id: str,
    embedded: int,
    total: int,
    age_minutes: int = 31,
    status: str = "active",
) -> str:
    """Insert an ingest_chunk_progress row with a backdated last_updated."""
    conn.execute(
        text(
            """
            INSERT INTO ingest_chunk_progress (
                source_id, total_chunks, embedded_chunks, last_index,
                last_updated, status
            )
            VALUES (
                CAST(:sid AS uuid), :total, :embedded, :embedded - 1,
                clock_timestamp() - make_interval(mins => :age),
                :status
            )
            """
        ),
        {
            "sid": source_id,
            "total": total,
            "embedded": embedded,
            "age": age_minutes,
            "status": status,
        },
    )
    return source_id


def _ingest_status(conn, source_id: str) -> str | None:
    """Return the ``status`` of an ingest_chunk_progress row, or None."""
    row = conn.execute(
        text(
            "SELECT status FROM ingest_chunk_progress "
            "WHERE source_id = CAST(:sid AS uuid)"
        ),
        {"sid": source_id},
    ).fetchone()
    return row[0] if row is not None else None


def _seed_source(
    conn, *, source_id: str, user_id: str = "u-1", name: str = "My Doc.pdf",
) -> str:
    """Insert a minimal ``sources`` row so the ingest sweep can resolve its owner."""
    conn.execute(
        text(
            "INSERT INTO sources (id, user_id, name, type) "
            "VALUES (CAST(:id AS uuid), :user_id, :name, 'file')"
        ),
        {"id": source_id, "user_id": user_id, "name": name},
    )
    return source_id


def _capture_published(pg_conn):
    """Patch ``publish_user_event`` and collect ``(user, type, payload, scope)``.

    Returns a ``(context_manager, captured_list)`` pair. The reconciler
    imports the publisher lazily inside ``_publish_events``, so patching the
    function on its home module is what intercepts the call.
    """
    captured: list = []

    def _fake(user_id, event_type, payload, *, scope=None):
        captured.append((user_id, event_type, payload, scope))
        return "1-0"

    return patch(
        "docsgpt.events.publisher.publish_user_event", _fake,
    ), captured


class TestStalledIngests:
    @pytest.mark.unit
    def test_stalled_ingest_escalated_with_alert(self, pg_conn, caplog):
        from docsgpt.api.user.reconciliation import run_reconciliation

        sid = "1a000000-0000-0000-0000-0000000000a1"
        _seed_ingest_progress(pg_conn, source_id=sid, embedded=9, total=907)
        before = _stack_logs_count(pg_conn, "reconciler_ingest_stalled")

        with _route_engine_to(pg_conn), caplog.at_level(
            logging.ERROR, logger="docsgpt.api.user.reconciliation",
        ):
            r = run_reconciliation()

        assert r["ingests_stalled"] == 1
        # Escalated to a terminal status so the next tick skips it.
        assert _ingest_status(pg_conn, sid) == "stalled"
        # Structured alert + stack_logs row both surface the failure.
        assert any(
            getattr(rec, "alert", None) == "reconciler_ingest_stalled"
            and rec.levelname == "ERROR"
            for rec in caplog.records
        )
        assert (
            _stack_logs_count(pg_conn, "reconciler_ingest_stalled")
            == before + 1
        )

    @pytest.mark.unit
    def test_stalled_ingest_alerts_once_not_every_tick(self, pg_conn):
        """The escalate-to-'stalled' write ends the re-alert loop: a
        second tick neither re-counts nor re-logs the same dead ingest.
        """
        from docsgpt.api.user.reconciliation import run_reconciliation

        sid = "1a000000-0000-0000-0000-0000000000a2"
        _seed_ingest_progress(pg_conn, source_id=sid, embedded=1, total=95)
        before = _stack_logs_count(pg_conn, "reconciler_ingest_stalled")

        with _route_engine_to(pg_conn):
            r1 = run_reconciliation()
            r2 = run_reconciliation()

        assert r1["ingests_stalled"] == 1
        assert r2["ingests_stalled"] == 0
        # Only the first tick wrote an alert row.
        assert (
            _stack_logs_count(pg_conn, "reconciler_ingest_stalled")
            == before + 1
        )

    @pytest.mark.unit
    def test_fresh_ingest_left_alone(self, pg_conn):
        from docsgpt.api.user.reconciliation import run_reconciliation

        sid = "1a000000-0000-0000-0000-0000000000a3"
        # 2 minutes old — well under the 30-minute staleness threshold.
        _seed_ingest_progress(
            pg_conn, source_id=sid, embedded=3, total=20, age_minutes=2,
        )

        with _route_engine_to(pg_conn):
            r = run_reconciliation()

        assert r["ingests_stalled"] == 0
        assert _ingest_status(pg_conn, sid) == "active"

    @pytest.mark.unit
    def test_completed_ingest_left_alone(self, pg_conn):
        """A stale checkpoint that finished embedding (embedded == total)
        is not a stall and must not be flagged.
        """
        from docsgpt.api.user.reconciliation import run_reconciliation

        sid = "1a000000-0000-0000-0000-0000000000a4"
        _seed_ingest_progress(pg_conn, source_id=sid, embedded=50, total=50)

        with _route_engine_to(pg_conn):
            r = run_reconciliation()

        assert r["ingests_stalled"] == 0
        assert _ingest_status(pg_conn, sid) == "active"


_INGEST_TASK = "docsgpt.api.user.tasks.ingest"


def _seed_resumable_ingest(
    conn,
    *,
    source_id: str,
    key: str,
    resume_attempts: int = 0,
    user: str = "u-up",
    embedded: int = 4,
    total: int = 40,
) -> dict:
    """A stale unfinished checkpoint whose upload ingest stored its dispatch."""
    _seed_ingest_progress(conn, source_id=source_id, embedded=embedded, total=total)
    dispatch = {
        "task": _INGEST_TASK,
        "kwargs": {
            "directory": "inputs", "formats": [".md"], "job_name": "notes", "user": user,
            "file_path": f"inputs/{user}/notes", "filename": "notes.md", "idempotency_key": key,
            "source_id": source_id,
        },
    }
    conn.execute(
        text(
            "UPDATE ingest_chunk_progress SET dispatch = CAST(:d AS jsonb), attempt_id = :att, "
            "resume_attempts = :n, chunk_fingerprint = 'fp' WHERE source_id = CAST(:sid AS uuid)"
        ),
        {"d": json.dumps(dispatch), "att": f"task-{source_id[-2:]}", "n": resume_attempts, "sid": source_id},
    )
    return dispatch


def _seed_dedup(conn, *, key: str, status: str = "pending", lease_secs: int = -120, attempts: int = 2) -> None:
    """A ``task_dedup`` row; a positive ``lease_secs`` is a live lease."""
    conn.execute(
        text(
            """
            INSERT INTO task_dedup (
                idempotency_key, task_name, task_id, status, attempt_count, lease_owner_id, lease_expires_at
            ) VALUES (
                :key, 'ingest', 'task-old', :status, :attempts, 'owner-1',
                clock_timestamp() + make_interval(secs => :secs)
            )
            """
        ),
        {"key": key, "status": status, "attempts": attempts, "secs": lease_secs},
    )


def _progress(conn, source_id: str) -> dict:
    row = conn.execute(
        text("SELECT * FROM ingest_chunk_progress WHERE source_id = CAST(:sid AS uuid)"),
        {"sid": source_id},
    ).fetchone()
    return dict(row._mapping)


@contextmanager
def _resume_spies(*, inputs: bool = True):
    """Capture ``requeue`` calls and stub the storage check."""
    calls: list = []
    with patch(
        "docsgpt.parser.ingest_resume.requeue", side_effect=lambda d, tid: calls.append((d, tid)),
    ), patch("docsgpt.parser.ingest_resume.inputs_available", return_value=inputs):
        yield calls


class TestResumeStalledIngests:
    @pytest.mark.unit
    def test_a_retriable_ingest_is_requeued_once_per_sweep(self, pg_conn, monkeypatch):
        from docsgpt.api.user.reconciliation import run_reconciliation
        from docsgpt.core.settings import settings

        # A store that keeps a partial index; FAISS restarts from chunk 0.
        monkeypatch.setattr(settings, "VECTOR_STORE", "pgvector", raising=False)

        sid = "1a000000-0000-0000-0000-0000000000c1"
        dispatch = _seed_resumable_ingest(pg_conn, source_id=sid, key="k-c1")

        with _route_engine_to(pg_conn), _resume_spies() as calls:
            first = run_reconciliation()
            second = run_reconciliation()

        assert calls == [(dispatch, "task-c1")]
        assert first["ingests_resumed"] == 1
        assert first["ingests_stalled"] == 0
        assert second["ingests_resumed"] == 0
        row = _progress(pg_conn, sid)
        assert row["status"] == "active"
        assert row["resume_attempts"] == 1
        # Kept for the resumed task, which picks up after chunk 3.
        assert row["last_index"] == 3

    @pytest.mark.unit
    def test_gives_up_after_the_cap_with_a_reason(self, pg_conn, monkeypatch):
        from docsgpt.api.user import reconciliation as recon
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "INGEST_RESUME_MAX_ATTEMPTS", 2, raising=False)
        sid = "1a000000-0000-0000-0000-0000000000c2"
        _seed_resumable_ingest(pg_conn, source_id=sid, key="k-c2", resume_attempts=2)

        ctx, published = _capture_published(pg_conn)
        with _route_engine_to(pg_conn), _resume_spies() as calls, ctx:
            r = recon.run_reconciliation()

        assert calls == []
        assert r["ingests_stalled"] == 1
        row = _progress(pg_conn, sid)
        assert row["status"] == "stalled"
        assert row["dispatch"] is None
        failed = [p for p in published if p[1] == "source.ingest.failed"]
        # No sources row yet (an upload): the stored dispatch names the user.
        assert len(failed) == 1
        assert failed[0][0] == "u-up"
        assert "2 restarts" in failed[0][2]["error"]
        assert failed[0][2]["filename"] == "notes.md"

    @pytest.mark.unit
    def test_a_running_task_is_left_alone(self, pg_conn):
        from docsgpt.api.user.reconciliation import run_reconciliation

        sid = "1a000000-0000-0000-0000-0000000000c3"
        _seed_resumable_ingest(pg_conn, source_id=sid, key="k-c3")
        # Still reading its files: the lease is live, the checkpoint is old.
        _seed_dedup(pg_conn, key="k-c3", lease_secs=60)

        with _route_engine_to(pg_conn), _resume_spies() as calls:
            r = run_reconciliation()

        assert calls == []
        assert r["ingests_stalled"] == 0
        assert r["ingests_resumed"] == 0
        row = _progress(pg_conn, sid)
        assert row["status"] == "active"
        assert row["resume_attempts"] == 0

    @pytest.mark.unit
    def test_missing_inputs_end_the_ingest(self, pg_conn):
        from docsgpt.api.user.reconciliation import run_reconciliation

        sid = "1a000000-0000-0000-0000-0000000000c4"
        _seed_resumable_ingest(pg_conn, source_id=sid, key="k-c4")

        with _route_engine_to(pg_conn), _resume_spies(inputs=False) as calls:
            r = run_reconciliation()

        assert calls == []
        assert r["ingests_stalled"] == 1
        assert _ingest_status(pg_conn, sid) == "stalled"

    @pytest.mark.unit
    def test_the_resume_gets_a_fresh_attempt_budget(self, pg_conn):
        from docsgpt.api.user.reconciliation import run_reconciliation

        sid = "1a000000-0000-0000-0000-0000000000c5"
        _seed_resumable_ingest(pg_conn, source_id=sid, key="k-c5")
        _seed_dedup(pg_conn, key="k-c5", attempts=3)
        # Claimed long ago: the ingest ran past the 24 h window before it died.
        pg_conn.execute(
            text("UPDATE task_dedup SET created_at = now() - interval '30 hours' WHERE idempotency_key = 'k-c5'")
        )

        with _route_engine_to(pg_conn), _resume_spies() as calls:
            run_reconciliation()

        assert len(calls) == 1
        row = pg_conn.execute(
            text(
                "SELECT attempt_count, task_id, lease_expires_at, created_at > now() - interval '1 minute' AS fresh "
                "FROM task_dedup WHERE idempotency_key = 'k-c5'"
            )
        ).fetchone()
        assert row.attempt_count == 0
        # A fresh TTL window, so cleanup and same-key claims keep the row until the resume takes the lease.
        assert row.fresh is True
        assert row.task_id == "task-c5"
        assert row.lease_expires_at is None

    @pytest.mark.unit
    @pytest.mark.parametrize("status", ["failed", "completed"])
    def test_a_finished_task_is_not_resumed(self, pg_conn, status):
        from docsgpt.api.user.reconciliation import run_reconciliation

        sid = "1a000000-0000-0000-0000-0000000000c6"
        _seed_resumable_ingest(pg_conn, source_id=sid, key="k-c6")
        _seed_dedup(pg_conn, key="k-c6", status=status)

        with _route_engine_to(pg_conn), _resume_spies() as calls:
            r = run_reconciliation()

        assert calls == []
        assert r["ingests_stalled"] == 1

    @pytest.mark.unit
    def test_faiss_restarts_the_resume_from_zero(self, pg_conn, monkeypatch):
        from docsgpt.api.user.reconciliation import run_reconciliation
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "VECTOR_STORE", "faiss", raising=False)
        sid = "1a000000-0000-0000-0000-0000000000c7"
        _seed_resumable_ingest(pg_conn, source_id=sid, key="k-c7")

        with _route_engine_to(pg_conn), _resume_spies() as calls:
            run_reconciliation()

        assert len(calls) == 1
        row = _progress(pg_conn, sid)
        # The partial FAISS index died with the task's temp dir.
        assert row["last_index"] == -1
        assert row["embedded_chunks"] == 0

    @pytest.mark.unit
    def test_a_lease_taken_between_the_check_and_the_reset_stops_the_resume(self, pg_conn):
        """A worker claimed the lease after the live-lease check: no resume is counted or queued."""
        from docsgpt.api.user.reconciliation import run_reconciliation

        sid = "1a000000-0000-0000-0000-0000000000c9"
        _seed_resumable_ingest(pg_conn, source_id=sid, key="k-c9")
        _seed_dedup(pg_conn, key="k-c9", lease_secs=60)

        with _route_engine_to(pg_conn), _resume_spies() as calls, patch(
            "docsgpt.storage.db.repositories.idempotency.IdempotencyRepository.live_lease_keys",
            return_value=set(),
        ):
            r = run_reconciliation()

        assert calls == []
        assert r["ingests_resumed"] == 0
        assert r["ingests_stalled"] == 0
        row = _progress(pg_conn, sid)
        assert (row["status"], row["resume_attempts"]) == ("active", 0)

    @pytest.mark.unit
    def test_a_failed_queue_send_still_counts(self, pg_conn):
        """The broker refused: the row waits for the next stale window, counted, not lost."""
        from docsgpt.api.user.reconciliation import run_reconciliation

        sid = "1a000000-0000-0000-0000-0000000000c8"
        _seed_resumable_ingest(pg_conn, source_id=sid, key="k-c8")

        with _route_engine_to(pg_conn), patch(
            "docsgpt.parser.ingest_resume.requeue", side_effect=RuntimeError("broker down"),
        ), patch("docsgpt.parser.ingest_resume.inputs_available", return_value=True):
            r = run_reconciliation()

        assert r["ingests_resumed"] == 1
        row = _progress(pg_conn, sid)
        assert row["status"] == "active"
        assert row["resume_attempts"] == 1


# ---------------------------------------------------------------------------
# Q5 — stuck idempotency pending rows (lease expired + attempts exhausted)
# ---------------------------------------------------------------------------


def _seed_stuck_idempotency_row(
    conn,
    *,
    key: str,
    attempt_count: int,
    lease_secs_ago: int,
) -> None:
    conn.execute(
        text(
            """
            INSERT INTO task_dedup (
                idempotency_key, task_name, task_id, status,
                attempt_count, lease_owner_id, lease_expires_at,
                created_at
            ) VALUES (
                :key, 'ingest', :tid, 'pending', :attempts,
                :owner,
                clock_timestamp() - make_interval(secs => :secs),
                clock_timestamp() - make_interval(mins => 5)
            )
            """
        ),
        {
            "key": key,
            "tid": f"task-{key}",
            "attempts": int(attempt_count),
            "owner": f"owner-{key}",
            "secs": int(lease_secs_ago),
        },
    )


class TestStuckIdempotencyPending:
    @pytest.mark.unit
    def test_promotes_to_failed_with_alert(self, pg_conn, caplog):
        """A pending row whose lease expired and whose attempt counter
        already hit the poison-loop threshold gets escalated to failed
        so a same-key retry can re-claim instead of waiting 24 h.
        """
        from docsgpt.api.user.reconciliation import run_reconciliation

        _seed_stuck_idempotency_row(
            pg_conn, key="abandoned", attempt_count=5, lease_secs_ago=120,
        )
        before = _stack_logs_count(
            pg_conn, "reconciler_idempotency_pending_failed",
        )

        with _route_engine_to(pg_conn), caplog.at_level(
            logging.ERROR, logger="docsgpt.api.user.reconciliation",
        ):
            r = run_reconciliation()

        assert r["idempotency_pending_failed"] == 1
        row = pg_conn.execute(
            text(
                "SELECT status, result_json FROM task_dedup "
                "WHERE idempotency_key = :k"
            ),
            {"k": "abandoned"},
        ).fetchone()
        assert row[0] == "failed"
        assert row[1]["reconciled"] is True
        assert "lease expired" in row[1]["error"]

        assert any(
            getattr(rec, "alert", None) == "reconciler_idempotency_pending_failed"
            for rec in caplog.records
        )
        assert (
            _stack_logs_count(
                pg_conn, "reconciler_idempotency_pending_failed",
            )
            == before + 1
        )

    @pytest.mark.unit
    def test_skips_under_attempt_threshold(self, pg_conn):
        """Attempt count below the threshold means the wrapper might
        still re-claim cleanly — leave the row alone.
        """
        from docsgpt.api.user.reconciliation import run_reconciliation

        _seed_stuck_idempotency_row(
            pg_conn, key="recoverable", attempt_count=2, lease_secs_ago=120,
        )

        with _route_engine_to(pg_conn):
            r = run_reconciliation()

        assert r["idempotency_pending_failed"] == 0
        row = pg_conn.execute(
            text("SELECT status FROM task_dedup WHERE idempotency_key = :k"),
            {"k": "recoverable"},
        ).fetchone()
        assert row[0] == "pending"

    @pytest.mark.unit
    def test_skips_within_lease_grace(self, pg_conn):
        """A lease that just expired (10 s ago) might be in the
        heartbeat-tick window; the 60 s grace keeps the sweep quiet.
        """
        from docsgpt.api.user.reconciliation import run_reconciliation

        _seed_stuck_idempotency_row(
            pg_conn, key="just-expired", attempt_count=5, lease_secs_ago=10,
        )

        with _route_engine_to(pg_conn):
            r = run_reconciliation()

        assert r["idempotency_pending_failed"] == 0


# ---------------------------------------------------------------------------
# Clearing / terminal user-facing events (revoke stale UI surfaces)
# ---------------------------------------------------------------------------


class TestApprovalClearedEvents:
    @pytest.mark.unit
    def test_message_failed_clears_pending_approval(self, pg_conn):
        """A reconciled-to-failed message deletes its resumable state and
        publishes ``tool.approval.cleared`` so the approval toast doesn't
        linger after reconnect.
        """
        from docsgpt.api.user import reconciliation as recon

        msg = _seed_pending_message(pg_conn)
        # Expired PT row: doesn't shield the message (past TTL) but is the
        # resumable state the failure path must delete + revoke.
        _seed_pending_state(pg_conn, msg, expires_in_minutes=-1)

        ctx, published = _capture_published(pg_conn)
        with _route_engine_to(pg_conn), ctx:
            recon.run_reconciliation()
            recon.run_reconciliation()
            recon.run_reconciliation()

        status = pg_conn.execute(
            text(
                "SELECT status FROM conversation_messages "
                "WHERE id = CAST(:id AS uuid)"
            ),
            {"id": msg["id"]},
        ).scalar()
        assert status == "failed"

        # Resumable state is gone.
        pt_count = pg_conn.execute(
            text(
                "SELECT count(*) FROM pending_tool_state "
                "WHERE conversation_id = CAST(:c AS uuid)"
            ),
            {"c": msg["conversation_id"]},
        ).scalar()
        assert pt_count == 0

        cleared = [p for p in published if p[1] == "tool.approval.cleared"]
        assert len(cleared) == 1
        user_id, _, payload, scope = cleared[0]
        assert user_id == msg["user_id"]
        assert payload["conversation_id"] == msg["conversation_id"]
        assert payload["message_id"] == msg["id"]
        assert payload["reason"] == "failed"
        assert scope == {"kind": "conversation", "id": msg["conversation_id"]}

    @pytest.mark.unit
    def test_failing_an_old_message_spares_a_later_turns_pause(self, pg_conn):
        """The pause row is per conversation: failing a stuck earlier turn must not
        delete the pause a later turn of the same conversation is waiting on."""
        from docsgpt.api.user import reconciliation as recon

        msg = _seed_pending_message(pg_conn)
        later = pg_conn.execute(
            text(
                "INSERT INTO conversation_messages (conversation_id, position, prompt, response, status, user_id) "
                "VALUES (CAST(:c AS uuid), 1, 'later', '', 'streaming', :u) RETURNING id"
            ),
            {"c": msg["conversation_id"], "u": msg["user_id"]},
        ).scalar()
        _seed_pending_state(pg_conn, {**msg, "id": str(later)})

        ctx, published = _capture_published(pg_conn)
        with _route_engine_to(pg_conn), ctx:
            recon.run_reconciliation()
            recon.run_reconciliation()
            recon.run_reconciliation()

        status = pg_conn.execute(
            text("SELECT status FROM conversation_messages WHERE id = CAST(:id AS uuid)"),
            {"id": msg["id"]},
        ).scalar()
        assert status == "failed"
        pt_count = pg_conn.execute(
            text("SELECT count(*) FROM pending_tool_state WHERE conversation_id = CAST(:c AS uuid)"),
            {"c": msg["conversation_id"]},
        ).scalar()
        assert pt_count == 1
        assert not any(p[1] == "tool.approval.cleared" for p in published)

    @pytest.mark.unit
    def test_message_failed_without_approval_emits_no_clear(self, pg_conn):
        """A plain stuck message (no resumable state) must not emit a
        spurious clearing event.
        """
        from docsgpt.api.user import reconciliation as recon

        _seed_pending_message(pg_conn)

        ctx, published = _capture_published(pg_conn)
        with _route_engine_to(pg_conn), ctx:
            recon.run_reconciliation()
            recon.run_reconciliation()
            recon.run_reconciliation()

        assert not any(p[1] == "tool.approval.cleared" for p in published)


class TestStalledIngestEvent:
    @pytest.mark.unit
    def test_stalled_ingest_emits_source_failed_event(self, pg_conn):
        from docsgpt.api.user import reconciliation as recon

        sid = "1a000000-0000-0000-0000-0000000000b1"
        _seed_source(pg_conn, source_id=sid, user_id="u-ingest", name="report.pdf")
        _seed_ingest_progress(pg_conn, source_id=sid, embedded=2, total=50)

        ctx, published = _capture_published(pg_conn)
        with _route_engine_to(pg_conn), ctx:
            r = recon.run_reconciliation()

        assert r["ingests_stalled"] == 1
        failed = [p for p in published if p[1] == "source.ingest.failed"]
        assert len(failed) == 1
        user_id, _, payload, scope = failed[0]
        assert user_id == "u-ingest"
        assert payload["source_id"] == sid
        assert payload["filename"] == "report.pdf"
        assert scope == {"kind": "source", "id": sid}

    @pytest.mark.unit
    def test_orphan_source_stalls_without_event(self, pg_conn):
        """An ingest row with no matching ``sources`` row (deleted source)
        still escalates to 'stalled' but emits no user event.
        """
        from docsgpt.api.user import reconciliation as recon

        sid = "1a000000-0000-0000-0000-0000000000b2"
        _seed_ingest_progress(pg_conn, source_id=sid, embedded=1, total=20)

        ctx, published = _capture_published(pg_conn)
        with _route_engine_to(pg_conn), ctx:
            r = recon.run_reconciliation()

        assert r["ingests_stalled"] == 1
        assert _ingest_status(pg_conn, sid) == "stalled"
        assert not any(p[1] == "source.ingest.failed" for p in published)


# ---------------------------------------------------------------------------
# Skip path
# ---------------------------------------------------------------------------


class TestPostgresUriMissing:
    @pytest.mark.unit
    def test_returns_skip_dict(self, monkeypatch):
        from docsgpt.api.user.reconciliation import (
            run_reconciliation,
            zero_summary,
        )
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "POSTGRES_URI", None, raising=False)

        result = run_reconciliation()
        # Same counters as any other tick, all zero, plus the reason. Pinning
        # a hand-written literal here is what let the shapes drift apart: this
        # path reported 3 of the 5 keys and the task's error fallback invented
        # a sixth that no sweep produces.
        assert result == {**zero_summary(), "skipped": "POSTGRES_URI not set"}


# ---------------------------------------------------------------------------
# Publish-after-commit durability — a sweep that raises must not swallow the
# events whose DB writes already landed.
# ---------------------------------------------------------------------------


class TestEventsSurviveAFailedSweep:
    """Regression: 2026-08-21, an Azure DNS blip took Postgres unreachable
    mid-tick. ``run_reconciliation`` commits each sweep in its own transaction
    but fans out queued user-facing events once, at the end — so an exception
    in a later sweep used to discard events for rows that were already
    terminal. The loss is permanent, because each sweep filters out the rows it
    just escalated, so no later tick re-finds them.
    """

    def test_queued_events_are_published_when_a_later_sweep_raises(self, pg_conn):
        from docsgpt.api.user.reconciliation import run_reconciliation

        # A stalled ingest: escalated (and its event queued) by the sweep that
        # runs before the one we blow up.
        source_id = "1a000000-0000-0000-0000-0000000000e1"
        _seed_source(pg_conn, source_id=source_id, user_id="u-blip")
        _seed_ingest_progress(pg_conn, source_id=source_id, embedded=2, total=50)

        published: list = []

        def _capture(user_id, event_type, payload, *, scope=None):
            published.append((user_id, event_type, payload, scope))
            return "1-0"

        calls = {"n": 0}

        @contextmanager
        def _fake_begin():
            calls["n"] += 1
            # Fail a sweep AFTER the ingest sweep has committed its row.
            if calls["n"] == 6:
                raise RuntimeError("connection is bad: Network is unreachable")
            yield pg_conn

        fake_engine = MagicMock()
        fake_engine.begin = _fake_begin

        with patch(
            "docsgpt.api.user.reconciliation.get_engine",
            return_value=fake_engine,
        ), patch(
            "docsgpt.events.publisher.publish_user_event", _capture
        ):
            with pytest.raises(RuntimeError):
                run_reconciliation()

        # The DB write landed...
        status = pg_conn.execute(
            text(
                "SELECT status FROM ingest_chunk_progress "
                "WHERE source_id = CAST(:sid AS uuid)"
            ),
            {"sid": source_id},
        ).fetchone()[0]
        assert status == "stalled"

        # ...and so did its event. Without the ``finally`` the user's upload
        # toast would spin on "Training..." forever.
        assert [p[1] for p in published] == ["source.ingest.failed"]


# ---------------------------------------------------------------------------
# Publish-after-commit — a sweep that raises must not fan out its own events
# ---------------------------------------------------------------------------


@pytest.mark.fresh_db
class TestPublishAfterCommit:
    """``run_reconciliation`` fans events out in a ``finally``; staging keeps
    that from publishing events whose writes Postgres rolled back.

    These use the real ``pg_engine`` rather than the ``_route_engine_to`` fake,
    because the whole point is that ``engine.begin()`` is a genuine transaction
    that genuinely rolls back.
    """

    @pytest.mark.unit
    def test_rolled_back_sweep_publishes_nothing(self, pg_engine, monkeypatch):
        """A sweep raising mid-loop must not emit events for reverted rows.

        Without staging, rows 1 and 2 are marked stalled, queue a terminal
        ``source.ingest.failed`` each, and then row 3 raises. The marks roll
        back — the sources are still ``active`` and their workers may still be
        embedding — but the queued events would still be fanned out, flipping
        the user's upload toast to a terminal failure and leaving the next tick
        to re-find the same rows and emit a duplicate.
        """
        from docsgpt.api.user import reconciliation as rec

        # ``get_engine`` caches a process-wide global, so pin it to this
        # test's ephemeral DB rather than whichever one was created first.
        monkeypatch.setattr(rec, "get_engine", lambda: pg_engine)

        source_ids = [
            f"6ba7b81{n}-9dad-11d1-80b4-00c04fd430c8" for n in range(3)
        ]
        with pg_engine.begin() as conn:
            for n, sid in enumerate(source_ids):
                _seed_source(conn, source_id=sid, user_id=f"u-{n}", name=f"doc{n}.pdf")
                _seed_ingest_progress(conn, source_id=sid, embedded=1, total=10)

        # Blow up on the third row, after the first two have been marked and
        # have queued their events.
        real_mark = rec.ReconciliationRepository.mark_ingest_stalled
        calls = {"n": 0}

        def _boom(self, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 3:
                raise RuntimeError("connection is bad: Network is unreachable")
            return real_mark(self, *args, **kwargs)

        publish_patch, captured = _capture_published(None)
        with publish_patch, patch.object(
            rec.ReconciliationRepository, "mark_ingest_stalled", _boom
        ):
            with pytest.raises(RuntimeError, match="Network is unreachable"):
                rec.run_reconciliation()

        ingest_events = [e for e in captured if e[1] == "source.ingest.failed"]
        assert ingest_events == [], (
            "events were published for a sweep whose writes rolled back: "
            f"{ingest_events}"
        )

        # ...and the rows really did roll back, so a later tick can re-find them.
        with pg_engine.connect() as conn:
            statuses = [_ingest_status(conn, sid) for sid in source_ids]
        assert statuses == ["active", "active", "active"]

    @pytest.mark.unit
    def test_committed_sweep_survives_a_later_failure(self, pg_engine, monkeypatch):
        """The property the ``finally`` buys: an earlier sweep's events still
        publish when a LATER sweep raises, because that sweep already committed.
        """
        from docsgpt.api.user import reconciliation as rec

        # ``get_engine`` caches a process-wide global, so pin it to this
        # test's ephemeral DB rather than whichever one was created first.
        monkeypatch.setattr(rec, "get_engine", lambda: pg_engine)

        sid = "6ba7b820-9dad-11d1-80b4-00c04fd430c8"
        with pg_engine.begin() as conn:
            _seed_source(conn, source_id=sid, user_id="u-late", name="late.pdf")
            _seed_ingest_progress(conn, source_id=sid, embedded=1, total=10)

        # Fail the idempotency sweep, which runs strictly after the ingest
        # sweep has committed.
        def _boom(self, *args, **kwargs):
            raise RuntimeError("connection is bad: Network is unreachable")

        publish_patch, captured = _capture_published(None)
        with publish_patch, patch.object(
            rec.ReconciliationRepository, "find_stuck_idempotency_pending", _boom
        ):
            with pytest.raises(RuntimeError, match="Network is unreachable"):
                rec.run_reconciliation()

        assert [e[1] for e in captured] == ["source.ingest.failed"]
        with pg_engine.connect() as conn:
            assert _ingest_status(conn, sid) == "stalled"


# ---------------------------------------------------------------------------
# Wiki pages left pending: their re-embed was never queued, or was lost
# ---------------------------------------------------------------------------


class _FakeRedis:
    """``SET NX EX`` and ``DELETE`` over a dict; expiry is left to the test."""

    def __init__(self):
        self.keys: dict = {}

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.keys:
            return None
        self.keys[key] = value
        return True

    def delete(self, *keys):
        return sum(1 for key in keys if self.keys.pop(key, None) is not None)


@pytest.fixture
def fake_redis(monkeypatch):
    redis = _FakeRedis()
    monkeypatch.setattr("docsgpt.cache._redis_instance", redis)
    monkeypatch.setattr("docsgpt.cache._redis_creation_failed", False)
    return redis


def _wiki_page(conn, *, path: str = "/guide.md", age_minutes: int = 16, status: str = "pending") -> dict:
    """A wiki owned by ``u-wiki`` with one page, last written ``age_minutes`` ago, its embed ``status`` set."""
    from docsgpt.storage.db.repositories.sources import SourcesRepository
    from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

    source = SourcesRepository(conn).create("Handbook", user_id="u-wiki", type="wiki")
    page = WikiPagesRepository(conn).upsert(str(source["id"]), path, "Install the agent.")
    # The set_updated_at trigger would clobber the backdate.
    conn.execute(text("ALTER TABLE wiki_pages DISABLE TRIGGER USER"))
    try:
        conn.execute(
            text(
                "UPDATE wiki_pages SET embed_status = :status, "
                "updated_at = clock_timestamp() - make_interval(mins => :age) WHERE id = CAST(:id AS uuid)"
            ),
            {"status": status, "age": age_minutes, "id": str(page["id"])},
        )
    finally:
        conn.execute(text("ALTER TABLE wiki_pages ENABLE TRIGGER USER"))
    return {**page, "source_id": str(source["id"])}


def _embed_status(conn, page: dict) -> str:
    return conn.execute(
        text("SELECT embed_status FROM wiki_pages WHERE id = CAST(:id AS uuid)"), {"id": str(page["id"])},
    ).scalar()


@contextmanager
def _reembed_calls(side_effect=None):
    """The re-embed sends, as ``delay`` calls; ``task_ids`` holds the id each ``apply_async`` send carried."""
    delay = MagicMock(side_effect=side_effect)
    delay.task_ids = []

    def apply_async(args=(), kwargs=None, task_id=None, **_options):
        delay.task_ids.append(task_id)
        return delay(*args, **(kwargs or {}))

    with patch("docsgpt.api.user.tasks.reembed_wiki_page.delay", new=delay), \
            patch("docsgpt.api.user.tasks.reembed_wiki_page.apply_async", side_effect=apply_async):
        yield delay


class TestPendingWikiPages:
    @pytest.mark.unit
    def test_a_page_pending_for_15_minutes_is_queued_again_once(self, pg_conn, fake_redis):
        from docsgpt.api.user.reconciliation import run_reconciliation
        from docsgpt.storage.db.repositories.wiki_pages import wiki_reembed_key

        page = _wiki_page(pg_conn)

        with _route_engine_to(pg_conn), _reembed_calls() as delay:
            first = run_reconciliation()
            # The next window: the chain just sent waits in the queue, and holds the page.
            _next_window(fake_redis)
            second = run_reconciliation()

        # No row: the page's own key, which a first message still queued shares.
        key = wiki_reembed_key(page)
        delay.assert_called_once_with(
            page["source_id"], "/guide.md", page["content_hash"], user="u-wiki", idempotency_key=key,
        )
        assert (first["wiki_pages_requeued"], second["wiki_pages_requeued"]) == (1, 0)
        assert _claim(pg_conn, key)["task_id"] == delay.task_ids[-1]
        assert _embed_status(pg_conn, page) == "pending"

    @pytest.mark.unit
    def test_the_sweep_runs_once_in_its_window_not_every_tick(self, pg_conn, fake_redis):
        from docsgpt.api.user.reconciliation import run_reconciliation

        _wiki_page(pg_conn, path="/a.md")
        with _route_engine_to(pg_conn), _reembed_calls() as delay:
            run_reconciliation()
            # A page stuck since: the next tick within the window does not look.
            _wiki_page(pg_conn, path="/b.md")
            run_reconciliation()

        assert [c.args[1] for c in delay.call_args_list] == ["/a.md"]

    @pytest.mark.unit
    @pytest.mark.parametrize("age, status", [(5, "pending"), (60, "embedded"), (60, "failed")])
    def test_a_fresh_pending_page_and_a_settled_one_are_left_alone(self, pg_conn, fake_redis, age, status):
        from docsgpt.api.user.reconciliation import run_reconciliation

        _wiki_page(pg_conn, age_minutes=age, status=status)
        with _route_engine_to(pg_conn), _reembed_calls() as delay:
            r = run_reconciliation()

        delay.assert_not_called()
        assert r["wiki_pages_requeued"] == 0

    @pytest.mark.unit
    @pytest.mark.parametrize("attempts, lease", [(1, 60), (2, None)], ids=["running", "waiting_a_retry"])
    def test_a_page_whose_re_embed_may_still_run_is_left_alone(self, pg_conn, fake_redis, attempts, lease):
        """A live lease, or a lease released between runs: the task's own retries settle the page."""
        from docsgpt.api.user.reconciliation import run_reconciliation
        from docsgpt.storage.db.repositories.wiki_pages import wiki_reembed_key

        page = _wiki_page(pg_conn, age_minutes=180)
        _purge_claim(pg_conn, "", "", key=wiki_reembed_key(page), age_minutes=180, attempts=attempts,
                     lease_secs=lease)

        with _route_engine_to(pg_conn), _reembed_calls() as delay:
            run_reconciliation()

        delay.assert_not_called()
        assert _embed_status(pg_conn, page) == "pending"

    @pytest.mark.unit
    @pytest.mark.parametrize("attempts, lease, status", [
        (4, None, "pending"), (1, -120 * 60, "pending"), (6, None, "failed"),
    ], ids=["out_of_runs", "worker_died", "failed"])
    def test_a_page_whose_re_embed_chain_is_over_is_sent_in_a_chain_of_its_own(
        self, pg_conn, fake_redis, attempts, lease, status,
    ):
        """An error raised outside the re-embed's own handling, a lost retry, a poisoned row: nothing marked the page."""
        from docsgpt.api.user.reconciliation import run_reconciliation
        from docsgpt.storage.db.repositories.wiki_pages import wiki_reembed_key

        page = _wiki_page(pg_conn, age_minutes=180)
        _purge_claim(pg_conn, "", "", key=wiki_reembed_key(page), age_minutes=180, attempts=attempts,
                     lease_secs=lease, status=status)

        with _route_engine_to(pg_conn), _reembed_calls() as delay:
            assert run_reconciliation()["wiki_pages_requeued"] == 1

        assert delay.call_args.kwargs["idempotency_key"] == f"{wiki_reembed_key(page)}:requeue:1"

    @pytest.mark.unit
    @pytest.mark.parametrize("attempts", [0, 2], ids=["queued_message_lost", "retry_message_lost"])
    def test_a_page_whose_chain_has_been_idle_too_long_is_sent_in_a_chain_of_its_own(
        self, pg_conn, fake_redis, attempts,
    ):
        """The broker lost its message: sent, no lease, and nothing has run it for hours."""
        from docsgpt.api.user.reconciliation import WIKI_CHAIN_IDLE_HOURS, run_reconciliation
        from docsgpt.storage.db.repositories.wiki_pages import wiki_reembed_key

        page = _wiki_page(pg_conn, age_minutes=WIKI_CHAIN_IDLE_HOURS * 60 + 60)
        _purge_claim(pg_conn, "", "", key=wiki_reembed_key(page), age_minutes=WIKI_CHAIN_IDLE_HOURS * 60 + 5,
                     attempts=attempts)

        with _route_engine_to(pg_conn), _reembed_calls() as delay:
            assert run_reconciliation()["wiki_pages_requeued"] == 1

        assert delay.call_args.kwargs["idempotency_key"] == f"{wiki_reembed_key(page)}:requeue:1"

    @pytest.mark.unit
    def test_a_page_is_marked_failed_after_its_last_chain(self, pg_conn, fake_redis):
        from docsgpt.api.user.reconciliation import WIKI_REQUEUE_GENERATIONS, run_reconciliation
        from docsgpt.storage.db.repositories.wiki_pages import wiki_reembed_requeue_key

        page = _wiki_page(pg_conn, age_minutes=180)
        _purge_claim(pg_conn, "", "", key=wiki_reembed_requeue_key(page, WIKI_REQUEUE_GENERATIONS), attempts=4)

        with _route_engine_to(pg_conn), _reembed_calls() as delay:
            assert run_reconciliation()["wiki_pages_requeued"] == 0

        delay.assert_not_called()
        assert _embed_status(pg_conn, page) == "failed"

    @pytest.mark.unit
    def test_a_failed_queue_send_is_sent_again_under_its_own_key(self, pg_conn, fake_redis):
        from docsgpt.api.user.reconciliation import run_reconciliation

        first = _wiki_page(pg_conn, path="/a.md", age_minutes=20)
        _wiki_page(pg_conn, path="/b.md")
        with _route_engine_to(pg_conn), _reembed_calls(side_effect=[RuntimeError("broker down"), None, None]) as delay:
            r = run_reconciliation()
            # The claim reads unsent; once it is old enough the next window sends it again.
            pg_conn.execute(text("UPDATE task_dedup SET created_at = created_at - interval '16 minutes'"))
            _next_window(fake_redis)
            again = run_reconciliation()

        assert [c.args[1] for c in delay.call_args_list] == ["/a.md", "/b.md", "/a.md"]
        assert delay.call_args_list[0].kwargs == delay.call_args_list[2].kwargs
        assert (r["wiki_pages_requeued"], again["wiki_pages_requeued"]) == (1, 1)
        assert _embed_status(pg_conn, first) == "pending"

    @pytest.mark.unit
    def test_a_claim_whose_send_failed_is_sent_once_by_two_overlapping_runs(self, pg_conn, fake_redis):
        """The send is written to the claim before it is made: a run that starts meanwhile reads it as sent."""
        from docsgpt.api.user import reconciliation
        from docsgpt.storage.db.repositories.wiki_pages import wiki_reembed_requeue_key

        page = _wiki_page(pg_conn, age_minutes=180)
        _purge_claim(pg_conn, "", "", key=wiki_reembed_requeue_key(page, 1), task_id="unsent")
        sent = []

        def send_while_another_run_starts(*args, **kwargs):
            sent.append(kwargs["idempotency_key"])
            if len(sent) == 1:
                reconciliation._requeue_pending_wiki_pages(
                    reconciliation.get_engine(), [], reconciliation.zero_summary(),
                )

        with _route_engine_to(pg_conn), _reembed_calls(side_effect=send_while_another_run_starts):
            reconciliation.run_reconciliation()

        assert sent == [wiki_reembed_requeue_key(page, 1)]

    @pytest.mark.unit
    def test_pages_whose_chain_may_still_run_hold_no_place_in_the_sweep(self, pg_conn, fake_redis, monkeypatch):
        from docsgpt.api.user import reconciliation

        monkeypatch.setattr(reconciliation, "WIKI_REQUEUE_LIMIT", 2)
        for n in range(4):
            _wiki_page(pg_conn, path=f"/p{n}.md", age_minutes=30 - n)

        with _route_engine_to(pg_conn), _reembed_calls() as delay:
            reconciliation.run_reconciliation()
            _next_window(fake_redis)
            reconciliation.run_reconciliation()

        assert [c.args[1] for c in delay.call_args_list] == ["/p0.md", "/p1.md", "/p2.md", "/p3.md"]

    @pytest.mark.unit
    def test_only_the_oldest_pending_pages_are_read(self, pg_conn, fake_redis, monkeypatch):
        """A page behind a window of pages still queued waits until the queue has run that far."""
        from docsgpt.api.user import reconciliation
        from docsgpt.storage.db.repositories.wiki_pages import wiki_reembed_key

        monkeypatch.setattr(reconciliation, "WIKI_PENDING_WINDOW", 2)
        queued = [_wiki_page(pg_conn, path=f"/q{n}.md", age_minutes=60 - n) for n in range(2)]
        for page in queued:
            _purge_claim(pg_conn, "", "", key=wiki_reembed_key(page), age_minutes=30)
        _wiki_page(pg_conn, path="/lost.md", age_minutes=20)

        with _route_engine_to(pg_conn), _reembed_calls() as delay:
            reconciliation.run_reconciliation()
            # The cost of a sweep is bounded by the window, not by how many pages wait.
            assert delay.call_count == 0
            pg_conn.execute(
                text("UPDATE wiki_pages SET embed_status = 'embedded' WHERE id = CAST(:id AS uuid)"),
                {"id": str(queued[0]["id"])},
            )
            _next_window(fake_redis)
            reconciliation.run_reconciliation()

        assert [c.args[1] for c in delay.call_args_list] == ["/lost.md"]

    @pytest.mark.unit
    def test_a_chain_done_while_its_page_is_still_pending_counts_as_over(self, pg_conn, fake_redis):
        """It marked nothing: sent again, so a page done but pending never holds a place for good."""
        from docsgpt.api.user.reconciliation import run_reconciliation
        from docsgpt.storage.db.repositories.wiki_pages import wiki_reembed_key

        page = _wiki_page(pg_conn, age_minutes=60)
        _purge_claim(pg_conn, "", "", key=wiki_reembed_key(page), age_minutes=60, status="completed")

        with _route_engine_to(pg_conn), _reembed_calls() as delay:
            assert run_reconciliation()["wiki_pages_requeued"] == 1

        assert delay.call_args.kwargs["idempotency_key"] == f"{wiki_reembed_key(page)}:requeue:1"

    @pytest.mark.unit
    def test_without_redis_the_sweep_does_not_run(self, pg_conn):
        """No window: the sweep would read the whole page table every tick."""
        from docsgpt.api.user.reconciliation import run_reconciliation

        _wiki_page(pg_conn)
        with _route_engine_to(pg_conn), _reembed_calls() as delay:
            r = run_reconciliation()

        delay.assert_not_called()
        assert r["wiki_pages_requeued"] == 0


def _purge_claim(conn, source_id: str, path: str, *, age_minutes: int = 16, attempts: int = 0,
                 lease_secs: int | None = None, task_id: str = "sent-task", status: str = "pending",
                 key: str | None = None) -> str:
    """A wiki page purge's ``task_dedup`` claim as the tool and the worker leave it.

    ``lease_secs`` is when its lease ends from now (negative: lapsed), ``None`` for no lease; ``task_id``
    ``unsent`` for a claim whose send was never recorded.
    """
    from docsgpt.storage.db.repositories.wiki_pages import wiki_purge_key

    key = key or wiki_purge_key(source_id, path)
    conn.execute(
        text(
            """
            INSERT INTO task_dedup (idempotency_key, task_name, task_id, status, attempt_count,
                                    lease_owner_id, lease_expires_at, created_at)
            VALUES (:key, 'reembed_wiki_page', :task_id, :status, :attempts,
                    CASE WHEN CAST(:lease AS int) IS NULL THEN NULL ELSE 'owner' END,
                    clock_timestamp() + make_interval(secs => CAST(:lease AS int)),
                    clock_timestamp() - make_interval(mins => :age))
            """
        ),
        {"key": key, "task_id": task_id, "status": status, "attempts": attempts, "lease": lease_secs,
         "age": age_minutes},
    )
    return key


def _claim(conn, key: str) -> dict:
    row = conn.execute(
        text("SELECT status, attempt_count, task_id, result_json FROM task_dedup WHERE idempotency_key = :k"),
        {"k": key},
    ).fetchone()
    return dict(row._mapping) if row is not None else {}


def _next_window(fake_redis) -> None:
    fake_redis.keys.pop("docsgpt:reconciler:wiki_pending_sweep", None)


class TestLostWikiPurges:
    """A purge is sent again only when its chain is over, and then in a chain of its own."""

    @pytest.mark.unit
    @pytest.mark.parametrize("attempts, lease, status", [(4, None, "pending"), (1, -20 * 60, "pending"),
                                                         (7, None, "failed")],
                             ids=["out_of_runs", "worker_died", "failed"])
    def test_a_purge_whose_chain_is_over_is_sent_in_a_chain_of_its_own(
        self, pg_conn, fake_redis, attempts, lease, status,
    ):
        from docsgpt.api.user.reconciliation import run_reconciliation

        page = _wiki_page(pg_conn, status="embedded")
        key = _purge_claim(pg_conn, page["source_id"], "/old:notes.md", attempts=attempts, lease_secs=lease,
                           status=status)

        with _route_engine_to(pg_conn), _reembed_calls() as delay:
            first = run_reconciliation()
            _next_window(fake_redis)
            # The new chain's message waits in the queue: it is not sent again.
            second = run_reconciliation()

        delay.assert_called_once_with(
            page["source_id"], "/old:notes.md", "", user="u-wiki", idempotency_key=f"{key}.1",
        )
        assert (first["wiki_purges_requeued"], second["wiki_purges_requeued"]) == (1, 0)
        # A late copy of the old chain's message finds its row done, so it never spends the new chain's budget.
        assert (_claim(pg_conn, key)["status"], _claim(pg_conn, key)["result_json"]) == (
            "completed", {"superseded_by": f"{key}.1"},
        )
        new = _claim(pg_conn, f"{key}.1")
        assert (new["status"], new["attempt_count"]) == ("pending", 0)
        assert new["task_id"] == delay.task_ids[-1]

    @pytest.mark.unit
    @pytest.mark.parametrize("attempts", [0, 1], ids=["queued_message_lost", "retry_message_lost"])
    def test_a_purge_whose_chain_has_been_idle_too_long_is_sent_in_a_chain_of_its_own(
        self, pg_conn, fake_redis, attempts,
    ):
        from docsgpt.api.user.reconciliation import WIKI_CHAIN_IDLE_HOURS, run_reconciliation

        page = _wiki_page(pg_conn, status="embedded")
        key = _purge_claim(pg_conn, page["source_id"], "/old.md", age_minutes=WIKI_CHAIN_IDLE_HOURS * 60 + 5,
                           attempts=attempts)

        with _route_engine_to(pg_conn), _reembed_calls() as delay:
            assert run_reconciliation()["wiki_purges_requeued"] == 1

        assert delay.call_args.kwargs["idempotency_key"] == f"{key}.1"
        assert _claim(pg_conn, key)["status"] == "completed"

    @pytest.mark.unit
    def test_a_purge_never_sent_is_sent_under_its_own_key(self, pg_conn, fake_redis):
        from docsgpt.api.user.reconciliation import run_reconciliation

        page = _wiki_page(pg_conn, status="embedded")
        key = _purge_claim(pg_conn, page["source_id"], "/old.md", task_id="unsent")

        with _route_engine_to(pg_conn), _reembed_calls() as delay:
            assert run_reconciliation()["wiki_purges_requeued"] == 1

        assert delay.call_args.kwargs["idempotency_key"] == key
        assert _claim(pg_conn, key)["task_id"] == delay.task_ids[-1]

    @pytest.mark.unit
    @pytest.mark.parametrize("age, attempts, lease, task_id", [
        (5, 0, None, "unsent"), (16, 1, 60, "sent-task"), (120, 0, None, "sent-task"), (120, 2, None, "sent-task"),
    ], ids=["claimed_lately", "running", "waiting_in_a_long_queue", "waiting_a_retry"])
    def test_a_purge_whose_chain_may_still_run_is_left_alone(
        self, pg_conn, fake_redis, age, attempts, lease, task_id,
    ):
        from docsgpt.api.user.reconciliation import run_reconciliation

        page = _wiki_page(pg_conn, status="embedded")
        key = _purge_claim(pg_conn, page["source_id"], "/old.md", age_minutes=age, attempts=attempts,
                           lease_secs=lease, task_id=task_id)

        with _route_engine_to(pg_conn), _reembed_calls() as delay:
            assert run_reconciliation()["wiki_purges_requeued"] == 0

        delay.assert_not_called()
        assert (_claim(pg_conn, key)["status"], _claim(pg_conn, key)["attempt_count"]) == ("pending", attempts)

    @pytest.mark.unit
    def test_a_purge_is_given_up_after_its_last_chain(self, pg_conn, fake_redis, caplog):
        from docsgpt.api.user.reconciliation import WIKI_REQUEUE_GENERATIONS, run_reconciliation
        from docsgpt.storage.db.repositories.wiki_pages import wiki_purge_key

        page = _wiki_page(pg_conn, status="embedded")
        key = f"{wiki_purge_key(page['source_id'], '/old.md')}.{WIKI_REQUEUE_GENERATIONS}"
        _purge_claim(pg_conn, page["source_id"], "/old.md", attempts=4, key=key)

        with _route_engine_to(pg_conn), _reembed_calls() as delay, caplog.at_level(logging.ERROR):
            run_reconciliation()
            _next_window(fake_redis)
            run_reconciliation()

        delay.assert_not_called()
        row = _claim(pg_conn, key)
        assert (row["status"], row["result_json"]["abandoned"]) == ("failed", True)
        assert sum("gave up the purge of wiki page /old.md" in r.getMessage() for r in caplog.records) == 1

    @pytest.mark.unit
    def test_the_purge_of_a_deleted_wiki_is_given_up(self, pg_conn, fake_redis):
        from docsgpt.api.user.reconciliation import run_reconciliation

        key = _purge_claim(pg_conn, "1a000000-0000-0000-0000-0000000000d1", "/old.md", attempts=4)

        with _route_engine_to(pg_conn), _reembed_calls() as delay:
            run_reconciliation()

        delay.assert_not_called()
        row = _claim(pg_conn, key)
        assert (row["status"], row["result_json"]["abandoned"]) == ("failed", True)

    @pytest.mark.unit
    def test_purges_already_sent_again_hold_no_place_in_the_sweep(self, pg_conn, fake_redis, monkeypatch):
        """Only chains that are over are read: the ones sent in a window never keep newer ones out of the next."""
        from docsgpt.api.user import reconciliation

        monkeypatch.setattr(reconciliation, "WIKI_REQUEUE_LIMIT", 2)
        page = _wiki_page(pg_conn, status="embedded")
        keys = [_purge_claim(pg_conn, page["source_id"], f"/p{n}.md", age_minutes=30 - n, attempts=4)
                for n in range(4)]

        with _route_engine_to(pg_conn), _reembed_calls() as delay:
            reconciliation.run_reconciliation()
            _next_window(fake_redis)
            reconciliation.run_reconciliation()

        assert [c.kwargs["idempotency_key"] for c in delay.call_args_list] == [f"{key}.1" for key in keys]


@pytest.mark.unit
@pytest.mark.parametrize("key, target", [
    ("purge-wiki:src-1:/a.md:0f3c", ("src-1", "/a.md")),
    ("purge-wiki:src-1:/notes:2026/a.md:0f3c", ("src-1", "/notes:2026/a.md")),
    ("purge-wiki:src-1:/a.md:0f3c.2", ("src-1", "/a.md")),
    ("reembed-wiki:page-1:3:/a.md", None),
    ("purge-wiki:src-1:0f3c", None),
])
def test_a_purge_key_names_its_wiki_and_page(key, target):
    from docsgpt.storage.db.repositories.wiki_pages import wiki_purge_target

    assert wiki_purge_target(key) == target


@pytest.mark.unit
def test_each_chain_of_a_purge_has_a_key_of_its_own():
    from docsgpt.storage.db.repositories.wiki_pages import wiki_purge_generation, wiki_purge_next_key

    key = "purge-wiki:src-1:/v1.2/a.md:0f3c"
    keys = [key]
    for _ in range(2):
        keys.append(wiki_purge_next_key(keys[-1]))
    assert keys[1:] == ["purge-wiki:src-1:/v1.2/a.md:0f3c.1", "purge-wiki:src-1:/v1.2/a.md:0f3c.2"]
    assert [wiki_purge_generation(k) for k in keys] == [0, 1, 2]

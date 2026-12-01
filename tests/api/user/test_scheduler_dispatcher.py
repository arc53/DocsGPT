"""Tests for the scheduler dispatcher (engine-level, no Celery worker)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from docsgpt.api.user.scheduler_dispatcher import dispatch_due_runs
from docsgpt.storage.db.repositories.schedule_runs import (
    ScheduleRunsRepository,
)
from docsgpt.storage.db.repositories.schedules import SchedulesRepository


pytestmark = pytest.mark.fresh_db


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _make_agent(conn, user_id: str = "u1") -> str:
    row = conn.execute(
        text(
            "INSERT INTO agents (user_id, name, status) "
            "VALUES (:u, 'a', 'draft') RETURNING id"
        ),
        {"u": user_id},
    ).fetchone()
    return str(row[0])


@pytest.fixture
def patched_engine(pg_engine, monkeypatch):
    monkeypatch.setattr(
        "docsgpt.api.user.scheduler_dispatcher.get_engine",
        lambda: pg_engine,
    )
    yield pg_engine


@pytest.fixture
def stub_enqueue(monkeypatch):
    """Capture every execute_scheduled_run.apply_async."""
    enqueued: list[str] = []

    class _Task:
        @staticmethod
        def apply_async(args=None, **kwargs):
            if args:
                enqueued.append(args[0])

    monkeypatch.setattr(
        "docsgpt.api.user.tasks.execute_scheduled_run", _Task
    )
    return enqueued


def _create_schedule(engine, **kwargs):
    with engine.begin() as conn:
        return SchedulesRepository(conn).create(**kwargs)


def _set_postgres_uri(monkeypatch, pg_engine):
    monkeypatch.setattr(
        "docsgpt.api.user.scheduler_dispatcher.settings",
        type("S", (), {
            "POSTGRES_URI": str(pg_engine.url),
            "SCHEDULE_MISFIRE_GRACE": 60,
        })(),
    )


class TestDispatcherBasic:
    def test_due_recurring_enqueues_once_and_advances(
        self, pg_engine, patched_engine, stub_enqueue, monkeypatch,
    ):
        _set_postgres_uri(monkeypatch, pg_engine)
        with pg_engine.begin() as conn:
            agent_id = _make_agent(conn)
        schedule = _create_schedule(
            pg_engine,
            user_id="u1", agent_id=agent_id, trigger_type="recurring",
            instruction="i", cron="* * * * *",
            next_run_at=_now() - timedelta(seconds=5),
        )
        counts = dispatch_due_runs()
        assert counts["enqueued"] == 1
        assert len(stub_enqueue) == 1
        with pg_engine.connect() as conn:
            row = SchedulesRepository(conn).get_internal(str(schedule["id"]))
        assert row["next_run_at"] is not None

    def test_once_dispatch_nulls_next_run_at_keeps_active(
        self, pg_engine, patched_engine, stub_enqueue, monkeypatch,
    ):
        """Once: dispatcher nulls next_run_at but leaves status='active' for the worker."""
        _set_postgres_uri(monkeypatch, pg_engine)
        with pg_engine.begin() as conn:
            agent_id = _make_agent(conn)
        schedule = _create_schedule(
            pg_engine,
            user_id="u1", agent_id=agent_id, trigger_type="once",
            instruction="i", run_at=_now() + timedelta(seconds=1),
            next_run_at=_now() - timedelta(seconds=5),
        )
        counts = dispatch_due_runs()
        assert counts["enqueued"] == 1
        with pg_engine.connect() as conn:
            row = SchedulesRepository(conn).get_internal(str(schedule["id"]))
        assert row["status"] == "active"
        assert row["next_run_at"] is None


class TestDedupConstraint:
    def test_double_dispatch_only_one_run(
        self, pg_engine, patched_engine, stub_enqueue, monkeypatch,
    ):
        _set_postgres_uri(monkeypatch, pg_engine)
        with pg_engine.begin() as conn:
            agent_id = _make_agent(conn)
        schedule = _create_schedule(
            pg_engine,
            user_id="u1", agent_id=agent_id, trigger_type="recurring",
            instruction="i", cron="*/5 * * * *",
            next_run_at=_now() - timedelta(seconds=2),
        )
        # Pre-claim simulates a racing dispatcher tick.
        with pg_engine.begin() as conn:
            row = SchedulesRepository(conn).get_internal(str(schedule["id"]))
            ScheduleRunsRepository(conn).record_pending(
                str(schedule["id"]),
                "u1",
                str(row["agent_id"]),
                row["next_run_at"],
            )
        counts = dispatch_due_runs()
        assert counts["enqueued"] == 0
        assert stub_enqueue == []


class TestMisfireGrace:
    def test_stale_tick_recorded_skipped(
        self, pg_engine, patched_engine, stub_enqueue, monkeypatch,
    ):
        _set_postgres_uri(monkeypatch, pg_engine)
        monkeypatch.setattr(
            "docsgpt.api.user.scheduler_dispatcher.settings",
            type("S", (), {
                "POSTGRES_URI": str(pg_engine.url),
                "SCHEDULE_MISFIRE_GRACE": 30,
            })(),
        )
        with pg_engine.begin() as conn:
            agent_id = _make_agent(conn)
        schedule = _create_schedule(
            pg_engine,
            user_id="u1", agent_id=agent_id, trigger_type="recurring",
            instruction="i", cron="*/5 * * * *",
            next_run_at=_now() - timedelta(hours=2),
        )
        counts = dispatch_due_runs()
        assert counts["enqueued"] == 0
        assert counts["skipped"] >= 1
        with pg_engine.connect() as conn:
            runs = ScheduleRunsRepository(conn).list_runs(
                str(schedule["id"]), "u1",
            )
        assert any(r["error_type"] == "missed" for r in runs)


class TestOverlap:
    def test_active_run_blocks_dispatch(
        self, pg_engine, patched_engine, stub_enqueue, monkeypatch,
    ):
        _set_postgres_uri(monkeypatch, pg_engine)
        with pg_engine.begin() as conn:
            agent_id = _make_agent(conn)
        schedule = _create_schedule(
            pg_engine,
            user_id="u1", agent_id=agent_id, trigger_type="recurring",
            instruction="i", cron="*/5 * * * *",
            next_run_at=_now() - timedelta(seconds=2),
        )
        # Pre-create a running run with a different scheduled_for so overlap fires.
        with pg_engine.begin() as conn:
            row = ScheduleRunsRepository(conn).record_pending(
                str(schedule["id"]),
                "u1",
                str(agent_id),
                _now() - timedelta(minutes=10),
            )
            ScheduleRunsRepository(conn).mark_running(row["id"], "t1")
        counts = dispatch_due_runs()
        assert counts["enqueued"] == 0

    def test_once_overlap_clears_next_run_at(
        self, pg_engine, patched_engine, stub_enqueue, monkeypatch,
    ):
        """Once + overlap nulls next_run_at so the dispatcher stops re-picking."""
        _set_postgres_uri(monkeypatch, pg_engine)
        with pg_engine.begin() as conn:
            agent_id = _make_agent(conn)
        schedule = _create_schedule(
            pg_engine,
            user_id="u1", agent_id=agent_id, trigger_type="once",
            instruction="i", run_at=_now() + timedelta(seconds=30),
            next_run_at=_now() - timedelta(seconds=5),
        )
        with pg_engine.begin() as conn:
            existing = ScheduleRunsRepository(conn).record_pending(
                str(schedule["id"]),
                "u1",
                str(agent_id),
                _now() - timedelta(minutes=10),
            )
            ScheduleRunsRepository(conn).mark_running(existing["id"], "t-prev")
        dispatch_due_runs()
        with pg_engine.connect() as conn:
            row = SchedulesRepository(conn).get_internal(str(schedule["id"]))
        assert row["status"] == "active"
        assert row["next_run_at"] is None


class TestWaitingRunOverlap:
    """A recurring schedule whose earlier run waits for someone's answer skips its fires as an overlap."""

    def _schedule(self, pg_engine):
        with pg_engine.begin() as conn:
            agent_id = _make_agent(conn)
        return _create_schedule(
            pg_engine,
            user_id="u1", agent_id=agent_id, trigger_type="recurring",
            instruction="i", cron="*/5 * * * *", next_run_at=_now() - timedelta(seconds=2),
        )

    def _workflow_run(self, conn, schedule_id: str, status: str = "waiting") -> str:
        import json

        from docsgpt.storage.db.repositories.workflow_runs import WorkflowRunsRepository
        from docsgpt.storage.db.repositories.workflows import WorkflowsRepository

        workflow_id = str(WorkflowsRepository(conn).create("u1", "Refunds")["id"])
        run = WorkflowRunsRepository(conn).create(workflow_id, "u1", status)
        conn.execute(
            text("UPDATE workflow_runs SET checkpoint = CAST(:c AS jsonb) WHERE id = CAST(:id AS uuid)"),
            {"c": json.dumps({"trigger": "schedule", "schedule_id": schedule_id}), "id": str(run["id"])},
        )
        return str(run["id"])

    def _pause(self, conn, schedule_id: str) -> None:
        import json

        conn.execute(
            text(
                "INSERT INTO agent_run_pauses (current_call_id, trigger, state) "
                "VALUES ('call-1', 'schedule', CAST(:s AS json))"
            ),
            {"s": json.dumps({"trigger": "schedule", "schedule_id": schedule_id})},
        )

    def _runs(self, pg_engine, schedule):
        with pg_engine.connect() as conn:
            return ScheduleRunsRepository(conn).list_runs(str(schedule["id"]), "u1")

    @pytest.mark.parametrize("waits_on", ["step", "tool"])
    def test_a_fire_is_skipped_while_a_run_waits(
        self, pg_engine, patched_engine, stub_enqueue, monkeypatch, waits_on,
    ):
        _set_postgres_uri(monkeypatch, pg_engine)
        schedule = self._schedule(pg_engine)
        with pg_engine.begin() as conn:
            if waits_on == "step":
                self._workflow_run(conn, str(schedule["id"]))
            else:
                self._pause(conn, str(schedule["id"]))

        counts = dispatch_due_runs()

        assert counts["enqueued"] == 0 and counts["skipped"] == 1
        assert stub_enqueue == []
        (skipped,) = self._runs(pg_engine, schedule)
        assert (skipped["status"], skipped["error_type"]) == ("skipped", "overlap")
        with pg_engine.connect() as conn:
            stored = SchedulesRepository(conn).get_internal(str(schedule["id"]))
        assert stored["next_run_at"] > schedule["next_run_at"], "the schedule moves on to its next fire"

    def test_an_overlap_skip_of_the_last_fire_completes_the_schedule(
        self, pg_engine, patched_engine, stub_enqueue, monkeypatch,
    ):
        _set_postgres_uri(monkeypatch, pg_engine)
        with pg_engine.begin() as conn:
            agent_id = _make_agent(conn)
        due = _now() - timedelta(seconds=2)
        # Ending at the due fire leaves no fire after it, wherever the clock sits against the cron.
        schedule = _create_schedule(
            pg_engine,
            user_id="u1", agent_id=agent_id, trigger_type="recurring",
            instruction="i", cron="*/5 * * * *", next_run_at=due, end_at=due,
        )
        with pg_engine.begin() as conn:
            self._workflow_run(conn, str(schedule["id"]))

        counts = dispatch_due_runs()

        assert counts["skipped"] == 1 and stub_enqueue == []
        with pg_engine.connect() as conn:
            stored = SchedulesRepository(conn).get_internal(str(schedule["id"]))
        assert stored["status"] == "completed"
        assert stored["next_run_at"] is None and stored["last_run_at"] is not None

    def test_a_run_carrying_on_after_its_answer_still_blocks_a_fire(
        self, pg_engine, patched_engine, stub_enqueue, monkeypatch,
    ):
        _set_postgres_uri(monkeypatch, pg_engine)
        schedule = self._schedule(pg_engine)
        with pg_engine.begin() as conn:
            self._workflow_run(conn, str(schedule["id"]), status="running")
        assert dispatch_due_runs()["enqueued"] == 0

    @pytest.mark.parametrize("status", ["completed", "failed"])
    def test_a_finished_run_or_another_schedules_wait_does_not_block(
        self, pg_engine, patched_engine, stub_enqueue, monkeypatch, status,
    ):
        _set_postgres_uri(monkeypatch, pg_engine)
        schedule = self._schedule(pg_engine)
        other = self._schedule(pg_engine)
        with pg_engine.begin() as conn:
            self._workflow_run(conn, str(schedule["id"]), status=status)
            self._workflow_run(conn, str(other["id"]))
            conn.execute(
                text("UPDATE schedules SET next_run_at = NULL WHERE id = CAST(:id AS uuid)"), {"id": str(other["id"])}
            )
        assert dispatch_due_runs()["enqueued"] == 1
        assert [r["status"] for r in self._runs(pg_engine, schedule)] == ["pending"]

    def test_a_paused_run_whose_end_is_recorded_does_not_block(
        self, pg_engine, patched_engine, stub_enqueue, monkeypatch,
    ):
        # Its resume delivered it but could not delete the pause (``done``): the sweep deletes it later.
        import json

        _set_postgres_uri(monkeypatch, pg_engine)
        schedule = self._schedule(pg_engine)
        with pg_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO agent_run_pauses (current_call_id, trigger, status, state) "
                    "VALUES ('call-1', 'schedule', 'resuming', CAST(:s AS json))"
                ),
                {"s": json.dumps({"trigger": "schedule", "schedule_id": str(schedule["id"]), "done": True})},
            )
        assert dispatch_due_runs()["enqueued"] == 1


class TestOneTimeTaskDueDuringManualRun:
    """A one-time task that comes due while a Run now of it is going waits for it instead of being skipped."""

    @pytest.mark.parametrize("running", [False, True])
    def test_it_runs_once_the_manual_run_ends(
        self, pg_engine, patched_engine, stub_enqueue, monkeypatch, running,
    ):
        _set_postgres_uri(monkeypatch, pg_engine)
        with pg_engine.begin() as conn:
            agent_id = _make_agent(conn)
        due = _now() - timedelta(seconds=5)
        schedule = _create_schedule(
            pg_engine,
            user_id="u1", agent_id=agent_id, trigger_type="once",
            instruction="check the deploy", run_at=due, next_run_at=due,
        )
        with pg_engine.begin() as conn:
            manual = ScheduleRunsRepository(conn).record_pending(
                str(schedule["id"]), "u1", agent_id, _now() - timedelta(minutes=1),
                trigger_source="manual",
            )
            if running:
                ScheduleRunsRepository(conn).mark_running(manual["id"], "t-manual")

        dispatch_due_runs()

        with pg_engine.connect() as conn:
            runs = ScheduleRunsRepository(conn).list_runs(str(schedule["id"]), "u1")
            stored = SchedulesRepository(conn).get_internal(str(schedule["id"]))
        assert [r["trigger_source"] for r in runs] == ["manual"]
        assert stored["status"] == "active"
        assert stored["next_run_at"] == schedule["next_run_at"]
        assert stub_enqueue == []

        with pg_engine.begin() as conn:
            ScheduleRunsRepository(conn).update(str(manual["id"]), {"status": "success"})
        dispatch_due_runs()

        with pg_engine.connect() as conn:
            runs = ScheduleRunsRepository(conn).list_runs(str(schedule["id"]), "u1")
        cron = [r for r in runs if r["trigger_source"] == "cron"]
        assert [r["status"] for r in cron] == ["pending"]
        assert stub_enqueue == [str(cron[0]["id"])]

    def test_a_recurring_schedule_still_skips_the_tick(
        self, pg_engine, patched_engine, stub_enqueue, monkeypatch,
    ):
        _set_postgres_uri(monkeypatch, pg_engine)
        with pg_engine.begin() as conn:
            agent_id = _make_agent(conn)
        schedule = _create_schedule(
            pg_engine,
            user_id="u1", agent_id=agent_id, trigger_type="recurring",
            instruction="i", cron="*/5 * * * *", next_run_at=_now() - timedelta(seconds=2),
        )
        with pg_engine.begin() as conn:
            ScheduleRunsRepository(conn).record_pending(
                str(schedule["id"]), "u1", agent_id, _now() - timedelta(minutes=1),
                trigger_source="manual",
            )

        dispatch_due_runs()

        with pg_engine.connect() as conn:
            runs = ScheduleRunsRepository(conn).list_runs(str(schedule["id"]), "u1")
        assert sorted((r["trigger_source"], r["status"]) for r in runs) == [
            ("cron", "skipped"), ("manual", "pending"),
        ]
        assert stub_enqueue == []


class TestAgentlessSchedules:
    def test_dispatcher_claims_and_enqueues_agentless_once(
        self, pg_engine, patched_engine, stub_enqueue, monkeypatch,
    ):
        """``agent_id IS NULL`` rows are claimed like any other once-schedule."""
        _set_postgres_uri(monkeypatch, pg_engine)
        schedule = _create_schedule(
            pg_engine,
            user_id="u-agentless", agent_id=None, trigger_type="once",
            instruction="agentless ping",
            run_at=_now() + timedelta(seconds=30),
            next_run_at=_now() - timedelta(seconds=5),
            origin_conversation_id=None,
            created_via="chat",
        )
        counts = dispatch_due_runs()
        assert counts["enqueued"] == 1
        assert len(stub_enqueue) == 1
        with pg_engine.connect() as conn:
            sched = SchedulesRepository(conn).get_internal(str(schedule["id"]))
            run_row = conn.execute(
                text(
                    "SELECT * FROM schedule_runs "
                    "WHERE schedule_id = CAST(:s AS uuid)"
                ),
                {"s": str(schedule["id"])},
            ).fetchone()
        # Once: dispatcher nulled next_run_at, schedule still active.
        assert sched["status"] == "active"
        assert sched["next_run_at"] is None
        # The pending run carries NULL agent_id (matches the parent).
        assert run_row._mapping["agent_id"] is None
        assert run_row._mapping["user_id"] == "u-agentless"


class TestAgentlessRoundTrip:
    """Agentless chat → tool → dispatcher → headless run → message appended."""

    def test_agentless_dispatch_executes_and_appends_message(
        self, pg_engine, patched_engine, stub_enqueue, monkeypatch,
    ):
        from unittest.mock import patch

        from docsgpt.api.user.scheduler_worker import (
            execute_scheduled_run_body,
        )

        _set_postgres_uri(monkeypatch, pg_engine)
        monkeypatch.setattr(
            "docsgpt.api.user.scheduler_worker.get_engine",
            lambda: pg_engine,
        )
        monkeypatch.setattr(
            "docsgpt.api.user.scheduler_worker.settings",
            type("S", (), {
                "POSTGRES_URI": str(pg_engine.url),
                "SCHEDULE_AUTOPAUSE_FAILURES": 3,
                "SCHEDULE_NOTIFY_RECURRING_FAILURES": False,
            })(),
        )
        monkeypatch.setattr(
            "docsgpt.api.user.scheduler_worker.publish_user_event",
            lambda *a, **k: "1-0",
        )

        with pg_engine.begin() as conn:
            conv_id = conn.execute(
                text(
                    "INSERT INTO conversations (user_id, name) "
                    "VALUES ('u-e2e', 'agentless-chat') RETURNING id"
                )
            ).fetchone()[0]
        schedule = _create_schedule(
            pg_engine,
            user_id="u-e2e", agent_id=None, trigger_type="once",
            instruction="ping later",
            run_at=_now() + timedelta(seconds=30),
            next_run_at=_now() - timedelta(seconds=5),
            origin_conversation_id=str(conv_id),
            created_via="chat",
        )

        counts = dispatch_due_runs()
        assert counts["enqueued"] == 1
        run_id = stub_enqueue[0]

        with patch(
            "docsgpt.api.user.scheduler_worker.run_agent_headless",
            return_value={
                "answer": "agentless e2e done",
                "tool_calls": [], "sources": [], "thought": "",
                "prompt_tokens": 1, "generated_tokens": 1,
                "denied": [], "error_type": None, "model_id": "fake",
            },
        ):
            result = execute_scheduled_run_body(run_id, "celery-e2e")
        assert result["status"] == "success"

        with pg_engine.connect() as conn:
            run = ScheduleRunsRepository(conn).get_internal(run_id)
            sched = SchedulesRepository(conn).get_internal(str(schedule["id"]))
            messages = conn.execute(
                text(
                    "SELECT * FROM conversation_messages "
                    "WHERE conversation_id = CAST(:c AS uuid)"
                ),
                {"c": str(conv_id)},
            ).fetchall()
        assert run["status"] == "success"
        assert run["agent_id"] is None
        assert sched["status"] == "completed"
        assert sched["agent_id"] is None
        assert len(messages) == 1
        meta = messages[0]._mapping["message_metadata"]
        assert meta.get("scheduled") is True


class TestOnceRoundTrip:
    """End-to-end: chat-driven once-schedule executes and the schedule completes."""

    def test_once_dispatch_executes_and_completes_schedule(
        self, pg_engine, patched_engine, stub_enqueue, monkeypatch,
    ):
        from unittest.mock import patch

        from docsgpt.api.user.scheduler_worker import (
            execute_scheduled_run_body,
        )

        _set_postgres_uri(monkeypatch, pg_engine)
        monkeypatch.setattr(
            "docsgpt.api.user.scheduler_worker.get_engine",
            lambda: pg_engine,
        )
        monkeypatch.setattr(
            "docsgpt.api.user.scheduler_worker.settings",
            type("S", (), {
                "POSTGRES_URI": str(pg_engine.url),
                "SCHEDULE_AUTOPAUSE_FAILURES": 3,
                "SCHEDULE_NOTIFY_RECURRING_FAILURES": False,
            })(),
        )
        monkeypatch.setattr(
            "docsgpt.api.user.scheduler_worker.publish_user_event",
            lambda *a, **k: "1-0",
        )
        with pg_engine.begin() as conn:
            agent_id = _make_agent(conn)
        schedule = _create_schedule(
            pg_engine,
            user_id="u1", agent_id=agent_id, trigger_type="once",
            instruction="follow up", run_at=_now() + timedelta(seconds=1),
            next_run_at=_now() - timedelta(seconds=5),
        )
        counts = dispatch_due_runs()
        assert counts["enqueued"] == 1
        assert len(stub_enqueue) == 1
        run_id = stub_enqueue[0]
        with pg_engine.connect() as conn:
            sched = SchedulesRepository(conn).get_internal(str(schedule["id"]))
        assert sched["status"] == "active"
        assert sched["next_run_at"] is None
        with patch(
            "docsgpt.api.user.scheduler_worker.run_agent_headless",
            return_value={
                "answer": "done",
                "tool_calls": [], "sources": [], "thought": "",
                "prompt_tokens": 1, "generated_tokens": 1,
                "denied": [], "error_type": None, "model_id": "fake",
            },
        ):
            result = execute_scheduled_run_body(run_id, "celery-c1")
        assert result["status"] == "success"
        with pg_engine.connect() as conn:
            run = ScheduleRunsRepository(conn).get_internal(run_id)
            sched = SchedulesRepository(conn).get_internal(str(schedule["id"]))
        assert run["status"] == "success"
        assert run["output"] == "done"
        assert sched["status"] == "completed"
        assert sched["next_run_at"] is None

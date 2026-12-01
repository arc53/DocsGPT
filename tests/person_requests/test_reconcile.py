"""A settled request whose resume was never enqueued (the broker was down) is enqueued again by the sweep."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import text

from docsgpt.person_requests import service
from docsgpt.storage.db.repositories.person_requests import PersonRequestsRepository
from tests.person_requests.flow import OWNER, graph, make_agent, routed, run, saved_workflow


def _waiting_run(conn) -> tuple[str, dict]:
    workflow_id = saved_workflow(conn)
    agent = make_agent(graph(), workflow_id)
    with routed(conn):
        run(agent)
    run_id = agent._engine.workflow_run_id
    return run_id, PersonRequestsRepository(conn).open_for_run(run_id)


def _answer(conn, request: dict, at: datetime) -> dict:
    claim = PersonRequestsRepository(conn).claim_answer(
        str(request["id"]), OWNER, answer="approve", field_values={"note": "x"}, now=at
    )
    assert claim.won
    return claim.request


def _reconcile(conn, now: datetime) -> list:
    enqueued: list = []
    with routed(conn), patch(
        "docsgpt.person_requests.service.db_readonly", _ctx(conn)
    ), patch("docsgpt.api.user.tasks.resume_workflow_run.apply_async", lambda args, **kw: enqueued.append(tuple(args))):
        service.reenqueue_missed_resumes(now=now)
    return enqueued


def _ctx(conn):
    from contextlib import contextmanager

    @contextmanager
    def _conn():
        yield conn

    return _conn


class TestReenqueueMissedResumes:
    def test_a_run_still_waiting_behind_a_settled_request_is_enqueued_again(self, pg_conn):
        run_id, request = _waiting_run(pg_conn)
        answered_at = datetime.now(timezone.utc) - timedelta(minutes=10)
        _answer(pg_conn, request, answered_at)

        enqueued = _reconcile(pg_conn, datetime.now(timezone.utc))

        assert enqueued == [(run_id, str(request["id"]))]

    def test_a_request_settled_moments_ago_is_left_to_its_own_enqueue(self, pg_conn):
        _run_id, request = _waiting_run(pg_conn)
        now = datetime.now(timezone.utc)
        _answer(pg_conn, request, now - timedelta(seconds=20))

        assert _reconcile(pg_conn, now) == []

    def test_an_open_request_or_a_run_that_went_on_is_left_alone(self, pg_conn):
        run_id, request = _waiting_run(pg_conn)
        now = datetime.now(timezone.utc)
        assert _reconcile(pg_conn, now + timedelta(minutes=10)) == []

        _answer(pg_conn, request, now - timedelta(minutes=10))
        pg_conn.execute(
            text("UPDATE workflow_runs SET status = 'running' WHERE id = CAST(:id AS uuid)"), {"id": run_id}
        )
        assert _reconcile(pg_conn, now) == []

    def test_a_resume_missed_through_a_long_outage_is_still_enqueued(self, pg_conn):
        run_id, request = _waiting_run(pg_conn)
        now = datetime.now(timezone.utc)
        _answer(pg_conn, request, now - timedelta(hours=2))

        assert _reconcile(pg_conn, now + timedelta(days=40)) == [(run_id, str(request["id"]))]


_SERVICE = "docsgpt.person_requests.service"
_REAP = "docsgpt.person_requests.tool_resume.reap_pauses"
_ORPHANS = "docsgpt.person_requests.resume.end_runs_without_request"
_PURGE = f"{_SERVICE}.purge_closed_requests"


@pytest.mark.unit
def test_the_minute_sweep_also_reenqueues_missed_resumes_reaps_pauses_and_ends_runs_without_a_request():
    from docsgpt.api.user.tasks import expire_person_requests

    with patch(f"{_SERVICE}.expire_overdue_requests", return_value=[]), patch(_REAP, return_value=[{"id": "p"}]), patch(
        f"{_SERVICE}.reenqueue_missed_resumes", return_value=[{"id": "r"}]
    ) as reconcile, patch(_ORPHANS, return_value=["run"]), patch(_PURGE, return_value=0):
        assert expire_person_requests.run() == {
            "expired": 0, "reenqueued": 1, "reaped_pauses": 1, "ended_without_request": 1,
        }
    reconcile.assert_called_once_with()


@pytest.mark.unit
def test_a_failing_reconcile_never_crashes_the_beat():
    from docsgpt.api.user.tasks import expire_person_requests

    with patch(f"{_SERVICE}.expire_overdue_requests", return_value=[{"id": "a"}]), patch(_REAP, return_value=[]), patch(
        f"{_SERVICE}.reenqueue_missed_resumes", side_effect=RuntimeError("db down")
    ), patch(_ORPHANS, return_value=[]), patch(_PURGE, return_value=3):
        assert expire_person_requests.run() == {"expired": 1, "reenqueued": 0, "error": True, "purged": 3}


class TestRetention:
    """Closed requests go once ``PERSON_REQUESTS_RETENTION_DAYS`` old, unless a waiting run still needs them."""

    def _closed(self, conn, days_ago: float, *, run_waits: bool = False) -> dict:
        run_id, request = _waiting_run(conn)
        PersonRequestsRepository(conn).cancel(str(request["id"]), OWNER)
        conn.execute(
            text("UPDATE person_requests SET closed_at = now() - make_interval(secs => :s) WHERE id = CAST(:id AS uuid)"),
            {"s": days_ago * 86400, "id": str(request["id"])},
        )
        if not run_waits:
            conn.execute(
                text("UPDATE workflow_runs SET status = 'failed' WHERE id = CAST(:id AS uuid)"), {"id": run_id}
            )
        return request

    def _pause_on(self, conn, request: dict) -> str:
        from docsgpt.storage.db.repositories.agent_run_pauses import AgentRunPausesRepository

        pauses = AgentRunPausesRepository(conn)
        pause = pauses.create(trigger="schedule", current_call_id="call-1", state={})
        assert pauses.set_request(str(pause["id"]), str(request["id"]), "call-1")
        return str(pause["id"])

    def _ids(self, conn, table: str) -> set:
        return {str(r[0]) for r in conn.execute(text(f"SELECT id FROM {table}")).fetchall()}

    def _purge(self, conn, **kw) -> int:
        with patch(f"{_SERVICE}.db_session", _ctx(conn)):
            return service.purge_closed_requests(**kw)

    def test_closed_requests_past_the_window_go(self, pg_conn):
        self._closed(pg_conn, 91)
        recent = self._closed(pg_conn, 89)
        _run_id, still_open = _waiting_run(pg_conn)
        pg_conn.execute(
            text("UPDATE person_requests SET created_at = now() - interval '200 days' WHERE id = CAST(:id AS uuid)"),
            {"id": str(still_open["id"])},
        )

        assert self._purge(pg_conn) == 1

        assert self._ids(pg_conn, "person_requests") == {str(recent["id"]), str(still_open["id"])}

    def test_a_request_the_waiting_run_still_names_is_kept(self, pg_conn):
        """A resume missed through an outage longer than the window still finds its request."""
        kept = self._closed(pg_conn, 91, run_waits=True)

        assert self._purge(pg_conn) == 0
        assert str(kept["id"]) in self._ids(pg_conn, "person_requests")

    @pytest.mark.parametrize("status", ["waiting", "resuming"])
    def test_a_request_a_paused_run_still_holds_is_kept_with_its_pause(self, pg_conn, status):
        kept = self._closed(pg_conn, 91)
        pause_id = self._pause_on(pg_conn, kept)
        pg_conn.execute(
            text("UPDATE agent_run_pauses SET status = :s WHERE id = CAST(:id AS uuid)"), {"s": status, "id": pause_id}
        )

        assert self._purge(pg_conn) == 0
        assert str(kept["id"]) in self._ids(pg_conn, "person_requests")
        assert pause_id in self._ids(pg_conn, "agent_run_pauses")

    def test_a_tool_request_its_pause_waits_on_is_kept_though_the_pause_never_recorded_it(self, pg_conn):
        """Recording ``request_id`` on the pause may have failed; the request's ``pause_id`` and call still tie them."""
        from docsgpt.storage.db.repositories.agent_run_pauses import AgentRunPausesRepository

        kept = self._closed(pg_conn, 91)
        pauses = AgentRunPausesRepository(pg_conn)
        pause = pauses.create(trigger="schedule", current_call_id="call-1", state={})
        pg_conn.execute(
            text("UPDATE person_requests SET kind = 'tool', details = CAST(:d AS jsonb) WHERE id = CAST(:id AS uuid)"),
            {"d": json.dumps({"pause_id": str(pause["id"]), "call_id": "call-1"}), "id": str(kept["id"])},
        )

        assert self._purge(pg_conn) == 0
        assert str(kept["id"]) in self._ids(pg_conn, "person_requests")

        pauses.delete(str(pause["id"]))
        assert self._purge(pg_conn) == 1

    def test_the_window_is_the_setting(self, pg_conn):
        request = self._closed(pg_conn, 31)
        with patch.object(service.settings, "PERSON_REQUESTS_RETENTION_DAYS", 30):
            assert self._purge(pg_conn) == 1
        assert str(request["id"]) not in self._ids(pg_conn, "person_requests")

    def test_one_sweep_purges_at_most_its_batch_oldest_first(self, pg_conn):
        oldest = self._closed(pg_conn, 120)
        newer = self._closed(pg_conn, 100)
        assert self._purge(pg_conn, limit=1) == 1
        assert str(oldest["id"]) not in self._ids(pg_conn, "person_requests")
        assert str(newer["id"]) in self._ids(pg_conn, "person_requests")


@pytest.mark.unit
def test_the_minute_sweep_purges_closed_requests_past_retention():
    from docsgpt.api.user.tasks import expire_person_requests

    with patch(f"{_SERVICE}.expire_overdue_requests", return_value=[]), patch(_REAP, return_value=[]), patch(
        f"{_SERVICE}.reenqueue_missed_resumes", return_value=[]
    ), patch(_ORPHANS, return_value=[]), patch(_PURGE, return_value=3):
        assert expire_person_requests.run() == {"expired": 0, "reenqueued": 0, "purged": 3}


@pytest.mark.unit
def test_a_failing_purge_never_crashes_the_beat():
    from docsgpt.api.user.tasks import expire_person_requests

    with patch(f"{_SERVICE}.expire_overdue_requests", return_value=[]), patch(_REAP, return_value=[]), patch(
        f"{_SERVICE}.reenqueue_missed_resumes", return_value=[]
    ), patch(_ORPHANS, return_value=[]), patch(_PURGE, side_effect=RuntimeError("db down")):
        assert expire_person_requests.run() == {"expired": 0, "reenqueued": 0, "error": True}

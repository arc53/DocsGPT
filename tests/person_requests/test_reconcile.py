"""A settled request whose resume was never enqueued (the broker was down) is enqueued again by the sweep."""

from __future__ import annotations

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


@pytest.mark.unit
def test_the_minute_sweep_also_reenqueues_missed_resumes_reaps_pauses_and_ends_runs_without_a_request():
    from docsgpt.api.user.tasks import expire_person_requests

    with patch(f"{_SERVICE}.expire_overdue_requests", return_value=[]), patch(_REAP, return_value=[{"id": "p"}]), patch(
        f"{_SERVICE}.reenqueue_missed_resumes", return_value=[{"id": "r"}]
    ) as reconcile, patch(_ORPHANS, return_value=["run"]):
        assert expire_person_requests.run() == {
            "expired": 0, "reenqueued": 1, "reaped_pauses": 1, "ended_without_request": 1,
        }
    reconcile.assert_called_once_with()


@pytest.mark.unit
def test_a_failing_reconcile_never_crashes_the_beat():
    from docsgpt.api.user.tasks import expire_person_requests

    with patch(f"{_SERVICE}.expire_overdue_requests", return_value=[{"id": "a"}]), patch(_REAP, return_value=[]), patch(
        f"{_SERVICE}.reenqueue_missed_resumes", side_effect=RuntimeError("db down")
    ), patch(_ORPHANS, return_value=[]):
        assert expire_person_requests.run() == {"expired": 1, "reenqueued": 0, "error": True}

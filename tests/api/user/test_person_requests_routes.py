"""Person request routes: read, answer and cancel, through the app's test client (auth and PAT table in front)."""

from __future__ import annotations

import json
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import text

from docsgpt.api.pat.tokens import expand_scopes
from docsgpt.person_requests import notices, service
from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
from docsgpt.storage.db.repositories.teams import TeamsRepository
from docsgpt.storage.db.repositories.workflow_runs import WorkflowRunsRepository
from docsgpt.storage.db.repositories.workflows import WorkflowsRepository

ANSWERS = [{"label": "Approve", "sourceHandle": "approve"}, {"label": "Reject", "sourceHandle": "reject"}]


@pytest.fixture(scope="module")
def flask_app():
    from docsgpt.app import app

    app.config["TESTING"] = True
    return app


@pytest.fixture
def client(flask_app):
    return flask_app.test_client()


@pytest.fixture
def db(pg_conn, monkeypatch):
    @contextmanager
    def _use_conn():
        yield pg_conn

    enqueued: list = []
    monkeypatch.setattr("docsgpt.api.user.person_requests.routes.db_readonly", _use_conn)
    monkeypatch.setattr(service, "db_session", _use_conn)
    monkeypatch.setattr(service, "db_readonly", _use_conn)
    monkeypatch.setattr(notices, "db_readonly", _use_conn)
    monkeypatch.setattr(notices, "publish_user_event", lambda *a, **k: None)
    monkeypatch.setattr(notices, "notify_user", lambda **kw: None)
    with patch(
        "docsgpt.api.user.tasks.resume_workflow_run.apply_async", lambda args, **kw: enqueued.append(tuple(args))
    ):
        yield {"conn": pg_conn, "enqueued": enqueued}


@pytest.fixture
def request_row(db) -> dict:
    conn = db["conn"]
    team = TeamsRepository(conn).create(name="Refunds", slug=f"r-{uuid.uuid4().hex[:6]}", owner_id="olga")
    for user, role in (("olga", "team_admin"), ("ann", "team_admin"), ("julia", "team_editor")):
        TeamMembersRepository(conn).add_member(team["id"], user, role=role)
    owner = f"__team__{team['id']}"
    workflow = WorkflowsRepository(conn).create(owner, "Refund flow", created_by="julia")
    run = WorkflowRunsRepository(conn).create(str(workflow["id"]), "julia", "running")
    return service.create_request(
        kind="step", owner_id=owner, title="Approve refund", message="Refund 600 to Ada.", answers=ANSWERS,
        fields=[{"key": "amount", "label": "Amount", "type": "number", "default": "600"}],
        ask={"mode": "roles", "role": "admin"}, wait="1d", trigger="app", starter_id="julia",
        workflow_run_id=str(run["id"]), node_id="ask",
    )


def _as(user):
    return patch("docsgpt.app.handle_auth", return_value={"sub": user} if user else None)


def _body(response):
    return json.loads(response.data)


class TestRead:
    def test_someone_asked_reads_it(self, client, request_row):
        with _as("ann"):
            response = client.get(f"/api/person_requests/{request_row['id']}")
        assert response.status_code == 200
        body = _body(response)
        assert body["id"] == request_row["id"] and body["message"] == "Refund 600 to Ada."
        assert body["you"]["can_answer"] is True
        assert "workflow_run_id" not in body

    def test_the_starter_reads_it_with_the_run(self, client, request_row):
        with _as("julia"):
            body = _body(client.get(f"/api/person_requests/{request_row['id']}"))
        assert body["you"]["can_cancel"] is True and body["workflow_run_id"] == request_row["workflow_run_id"]

    @pytest.mark.parametrize("path", ["{id}", "0b5e2c1a-1111-4222-8333-944455556666", "not-a-uuid"])
    def test_anyone_else_gets_not_found(self, client, request_row, path):
        with _as("zed"):
            response = client.get(f"/api/person_requests/{path.format(id=request_row['id'])}")
        assert response.status_code == 404
        assert _body(response) == {"success": False, "error": "not_found", "message": "Request not found."}

    def test_no_session_is_unauthorized(self, client, request_row):
        with _as(None):
            response = client.get(f"/api/person_requests/{request_row['id']}")
        assert response.status_code == 401
        assert _body(response)["error"] == "unauthorized"

    def test_a_personal_access_token_is_refused(self, client, request_row):
        claims = {"sub": "ann", "auth_method": "pat", "pat_id": "t1", "pat_name": "ci",
                  "scopes": sorted(expand_scopes(["runs:read", "conversations:write"])), "resource_filter": {}}
        with patch("docsgpt.app.handle_auth", return_value=claims):
            for method, suffix in (("get", ""), ("post", "/answer"), ("post", "/cancel")):
                response = getattr(client, method)(f"/api/person_requests/{request_row['id']}{suffix}",
                                                   json={"answer": "approve"})
                assert response.status_code == 403, suffix


class TestAnswer:
    def test_the_first_answer_wins_and_the_second_sees_who(self, client, db, request_row):
        url = f"/api/person_requests/{request_row['id']}/answer"
        with _as("ann"):
            response = client.post(url, json={"answer": "approve", "comment": "ok", "field_values": {"amount": 550}})
        assert response.status_code == 200
        body = _body(response)
        assert body["success"] is True
        assert body["request"]["status"] == "answered" and body["request"]["field_values"] == {"amount": 550}
        assert db["enqueued"] == [(request_row["workflow_run_id"], request_row["id"])]

        with _as("olga"):
            response = client.post(url, json={"answer": "reject"})
        assert response.status_code == 409
        body = _body(response)
        assert body["error"] == "already_answered"
        assert body["request"]["answered_by"]["user_id"] == "ann"

    @pytest.mark.parametrize(
        "payload, code, status",
        [
            ({"answer": "maybe"}, "bad_answer", 400),
            ({"answer": "approve", "field_values": {"amount": "lots"}}, "bad_field_values", 400),
            ({"answer": "approve", "comment": "x" * 4001}, "comment_too_long", 400),
            ({"answer": "approve", "comment": ["x"]}, "bad_request", 400),
        ],
    )
    def test_what_was_sent_is_checked(self, client, request_row, payload, code, status):
        with _as("ann"):
            response = client.post(f"/api/person_requests/{request_row['id']}/answer", json=payload)
        assert response.status_code == status
        body = _body(response)
        assert body["error"] == code and body["message"]
        if code == "bad_field_values":
            assert body["errors"] == ["Amount must be a number"]

    def test_a_body_that_is_not_an_object(self, client, request_row):
        with _as("ann"):
            response = client.post(f"/api/person_requests/{request_row['id']}/answer", data="nope",
                                   content_type="application/json")
        assert response.status_code == 400 and _body(response)["error"] == "bad_request"

    def test_the_starter_who_is_not_asked_is_forbidden(self, client, request_row):
        with _as("julia"):
            response = client.post(f"/api/person_requests/{request_row['id']}/answer", json={"answer": "approve"})
        assert response.status_code == 403 and _body(response)["error"] == "not_allowed"

    def test_after_the_deadline(self, client, db, request_row):
        db["conn"].execute(
            text("UPDATE person_requests SET created_at = :c, deadline = :d WHERE id = CAST(:id AS uuid)"),
            {"c": datetime.now(timezone.utc) - timedelta(days=2), "d": datetime.now(timezone.utc) - timedelta(days=1),
             "id": request_row["id"]},
        )
        with _as("ann"):
            response = client.post(f"/api/person_requests/{request_row['id']}/answer", json={"answer": "approve"})
        assert response.status_code == 409 and _body(response)["error"] == "expired"


class TestCancel:
    def test_the_starter_cancels(self, client, db, request_row):
        with _as("julia"):
            response = client.post(f"/api/person_requests/{request_row['id']}/cancel")
        assert response.status_code == 200
        assert _body(response)["request"]["status"] == "cancelled"
        assert db["enqueued"] == [(request_row["workflow_run_id"], request_row["id"])]
        with _as("julia"):
            response = client.post(f"/api/person_requests/{request_row['id']}/cancel")
        assert response.status_code == 409 and _body(response)["error"] == "cancelled"

    def test_someone_asked_may_not_cancel(self, client, request_row):
        with _as("ann"):
            response = client.post(f"/api/person_requests/{request_row['id']}/cancel")
        assert response.status_code == 403 and _body(response)["error"] == "not_starter"

    def test_an_outsider_gets_not_found(self, client, request_row):
        with _as("zed"):
            response = client.post(f"/api/person_requests/{request_row['id']}/cancel")
        assert response.status_code == 404

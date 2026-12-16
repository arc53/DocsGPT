"""Tests for the Activity REST routes."""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import patch

import pytest
from flask import Flask
from sqlalchemy import text

from docsgpt.storage.db.repositories.conversations import ConversationsRepository
from docsgpt.storage.db.repositories.pending_tool_state import PendingToolStateRepository


@pytest.fixture
def app():
    return Flask(__name__)


@contextmanager
def _patch_db(conn):
    @contextmanager
    def _yield():
        yield conn

    with patch("docsgpt.api.user.activity.routes.db_readonly", _yield), patch(
        "docsgpt.api.user.activity.routes.db_session", _yield,
    ):
        yield


def _message(conn, status: str, user_id: str = "u1", metadata: dict | None = None) -> str:
    repo = ConversationsRepository(conn)
    conv = repo.create(user_id, "chat")
    row = repo.reserve_message(
        str(conv["id"]), prompt="q", placeholder_response="", status=status, metadata=metadata,
    )
    return str(row["id"])


def _call(app, path, method, view, *args, user="u1", payload=None):
    with app.test_request_context(path, method=method, json=payload):
        from flask import request

        request.decoded_token = {"sub": user} if user else None
        return view(*args)


class TestNow:
    def test_unauthorized(self, app):
        from docsgpt.api.user.activity.routes import ActivityNow

        assert _call(app, "/api/activity/now", "GET", ActivityNow().get, user=None).status_code == 401

    def test_returns_the_snapshot(self, app, pg_conn):
        from docsgpt.api.user.activity.routes import ActivityNow

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.activity.routes.build_now", return_value={"running": [], "stats": {}}
        ) as build:
            resp = _call(app, "/api/activity/now", "GET", ActivityNow().get)
        assert resp.status_code == 200
        assert resp.get_json() == {"running": [], "stats": {}}
        # No workspace header: Personal.
        build.assert_called_once()
        assert build.call_args.args == (pg_conn, "u1")
        assert build.call_args.kwargs["workspace"].is_personal


class TestWaitingForYou:
    def test_unauthorized(self, app):
        from docsgpt.api.user.activity.routes import ActivityWaitingForYou

        resp = _call(app, "/api/activity/waiting_for_you", "GET", ActivityWaitingForYou().get, user=None)
        assert resp.status_code == 401

    def test_lists_every_workspace_whatever_the_header(self, app, pg_conn):
        from docsgpt.api.user.activity.routes import ActivityWaitingForYou

        conv = str(ConversationsRepository(pg_conn).create("u1", "Q4 carrier rates")["id"])
        PendingToolStateRepository(pg_conn).save_state(
            conv, "u1", messages=[], tools_dict={}, tool_schemas=[], agent_config={},
            pending_tool_calls=[{"call_id": "c", "tool_name": "gmail", "pause_type": "awaiting_approval"}],
        )
        with _patch_db(pg_conn), app.test_request_context(
            "/api/activity/waiting_for_you", headers={"X-DocsGPT-Workspace": "not-a-team"}
        ):
            from flask import request

            request.decoded_token = {"sub": "u1"}
            resp = ActivityWaitingForYou().get()
        assert resp.status_code == 200
        [item] = resp.get_json()["items"]
        assert item["id"] == f"approval:{conv}"
        assert item["conversation_name"] == "Q4 carrier rates"
        assert item["workspace"] == {"id": None, "name": "Personal"}
        # The workspace switcher's counts come in the same answer.
        assert resp.get_json()["counts"] == {
            "workspaces": {"personal": {"requests": 0, "turns": 1, "total": 1}},
            "total": 1,
        }

    def test_a_failure_answers_500(self, app, pg_conn):
        from docsgpt.api.user.activity.routes import ActivityWaitingForYou

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.activity.routes.waiting_for_you", side_effect=RuntimeError("boom")
        ):
            resp = _call(app, "/api/activity/waiting_for_you", "GET", ActivityWaitingForYou().get)
        assert resp.status_code == 500


class TestPlanned:
    def test_unauthorized(self, app):
        from docsgpt.api.user.activity.routes import ActivityPlanned

        assert _call(app, "/api/activity/planned", "GET", ActivityPlanned().get, user=None).status_code == 401

    def test_rejects_a_bad_window(self, app):
        from docsgpt.api.user.activity.routes import ActivityPlanned

        resp = _call(app, "/api/activity/planned?from=2030-03-11&to=2030-03-04", "GET", ActivityPlanned().get)
        assert resp.status_code == 400

    def test_returns_the_window(self, app, pg_conn):
        from docsgpt.api.user.activity.routes import ActivityPlanned

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.activity.routes.build_planned", return_value={"events": []}
        ) as build:
            resp = _call(
                app, "/api/activity/planned?from=2030-03-04T00:00:00Z&to=2030-03-11T00:00:00Z",
                "GET", ActivityPlanned().get,
            )
        assert resp.status_code == 200
        assert build.call_args.args[1] == "u1"

    def test_passes_the_viewers_time_zone(self, app, pg_conn):
        from docsgpt.api.user.activity.routes import ActivityPlanned

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.activity.routes.build_planned", return_value={"events": []}
        ) as build:
            _call(
                app, "/api/activity/planned?from=2030-03-04T00:00:00Z&to=2030-03-11T00:00:00Z&tz=Europe/Warsaw",
                "GET", ActivityPlanned().get,
            )
        assert build.call_args.kwargs["tz"] == "Europe/Warsaw"

    def test_rejects_an_unknown_time_zone(self, app, pg_conn):
        from docsgpt.api.user.activity.routes import ActivityPlanned

        with _patch_db(pg_conn):
            resp = _call(
                app, "/api/activity/planned?from=2030-03-04T00:00:00Z&to=2030-03-11T00:00:00Z&tz=Mars/Olympus",
                "GET", ActivityPlanned().get,
            )
        assert resp.status_code == 400


class TestHistory:
    def test_unauthorized(self, app):
        from docsgpt.api.user.activity.routes import ActivityHistory

        assert _call(app, "/api/activity/history", "GET", ActivityHistory().get, user=None).status_code == 401

    def test_rejects_an_unknown_kind(self, app, pg_conn):
        from docsgpt.api.user.activity.routes import ActivityHistory

        with _patch_db(pg_conn):
            resp = _call(app, "/api/activity/history?kind=chat", "GET", ActivityHistory().get)
        assert resp.status_code == 400

    def test_passes_the_filters(self, app, pg_conn):
        from docsgpt.api.user.activity.routes import ActivityHistory

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.activity.routes.list_history", return_value={"runs": [], "has_more": False}
        ) as listing:
            resp = _call(
                app, "/api/activity/history?kind=webhook&status=failed&q=desk&limit=20&offset=40",
                "GET", ActivityHistory().get,
            )
        assert resp.status_code == 200
        kwargs = listing.call_args.kwargs
        assert (kwargs["kind"], kwargs["status"], kwargs["query"]) == ("webhook", "failed", "desk")
        assert (kwargs["limit"], kwargs["offset"]) == (20, 40)


class TestCancel:
    def test_unauthorized(self, app):
        from docsgpt.api.user.activity.routes import MessageCancel

        assert _call(app, "/api/messages/x/cancel", "POST", MessageCancel().post, "x", user=None).status_code == 401

    def test_stops_a_running_answer(self, app, pg_conn):
        from docsgpt.api.user.activity.routes import MessageCancel

        message_id = _message(pg_conn, "streaming")
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.activity.routes.request_stop", return_value=True
        ) as stop:
            resp = _call(app, f"/api/messages/{message_id}/cancel", "POST", MessageCancel().post, message_id)
        assert resp.status_code == 202
        stop.assert_called_once_with(message_id)

    def test_someone_elses_answer_is_not_found(self, app, pg_conn):
        from docsgpt.api.user.activity.routes import MessageCancel

        message_id = _message(pg_conn, "streaming", user_id="u2")
        with _patch_db(pg_conn), patch("docsgpt.api.user.activity.routes.request_stop") as stop:
            resp = _call(app, f"/api/messages/{message_id}/cancel", "POST", MessageCancel().post, message_id)
        assert resp.status_code == 404
        stop.assert_not_called()

    def test_a_finished_answer_conflicts(self, app, pg_conn):
        from docsgpt.api.user.activity.routes import MessageCancel

        message_id = _message(pg_conn, "complete")
        with _patch_db(pg_conn), patch("docsgpt.api.user.activity.routes.request_stop") as stop:
            resp = _call(app, f"/api/messages/{message_id}/cancel", "POST", MessageCancel().post, message_id)
        assert resp.status_code == 409
        stop.assert_not_called()

    def _pause(self, conn, message_id: str) -> str:
        conv = str(conn.execute(
            text("SELECT conversation_id FROM conversation_messages WHERE id = CAST(:id AS uuid)"),
            {"id": message_id},
        ).scalar())
        repo = PendingToolStateRepository(conn)
        repo.save_state(
            conv, "u1",
            messages=[], tools_dict={}, tool_schemas=[], agent_config={"reserved_message_id": message_id},
            pending_tool_calls=[{"call_id": "c1", "tool_name": "send_email", "pause_type": "awaiting_approval"}],
        )
        return conv

    def test_an_answer_paused_for_approval_conflicts(self, app, pg_conn):
        # Its stream has ended: nothing would clear the flag, and the resumed
        # answer (same message id) would stop on it after the user approves.
        from docsgpt.api.user.activity.routes import MessageCancel

        message_id = _message(pg_conn, "streaming")
        self._pause(pg_conn, message_id)
        with _patch_db(pg_conn), patch("docsgpt.api.user.activity.routes.request_stop") as stop:
            resp = _call(app, f"/api/messages/{message_id}/cancel", "POST", MessageCancel().post, message_id)
        assert resp.status_code == 409
        stop.assert_not_called()

    def test_a_resuming_answer_can_be_stopped(self, app, pg_conn):
        from docsgpt.api.user.activity.routes import MessageCancel

        message_id = _message(pg_conn, "streaming")
        conv = self._pause(pg_conn, message_id)
        PendingToolStateRepository(pg_conn).mark_resuming(conv, "u1")
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.activity.routes.request_stop", return_value=True
        ) as stop:
            resp = _call(app, f"/api/messages/{message_id}/cancel", "POST", MessageCancel().post, message_id)
        assert resp.status_code == 202
        stop.assert_called_once_with(message_id)

    def test_without_redis_it_is_unavailable(self, app, pg_conn):
        from docsgpt.api.user.activity.routes import MessageCancel

        message_id = _message(pg_conn, "pending")
        with _patch_db(pg_conn), patch("docsgpt.api.user.activity.routes.request_stop", return_value=False):
            resp = _call(app, f"/api/messages/{message_id}/cancel", "POST", MessageCancel().post, message_id)
        assert resp.status_code == 503

    def test_rejects_a_bad_id(self, app):
        from docsgpt.api.user.activity.routes import MessageCancel

        assert _call(app, "/api/messages/nope/cancel", "POST", MessageCancel().post, "nope").status_code == 404


class TestSteer:
    """The steer route accepts only an owned, running answer."""

    def test_registered_on_flask_app(self):
        """The namespace is mounted at the public URL, with POST enabled."""
        from docsgpt.app import app as flask_app

        adapter = flask_app.url_map.bind("localhost")
        assert adapter.match("/api/messages/answer-id/steer", method="POST") == (
            "activity_message_steer",
            {"message_id": "answer-id"},
        )
        # No-auth development mode assigns the local user automatically.
        with patch("docsgpt.auth.settings.AUTH_TYPE", "simple_jwt"):
            response = flask_app.test_client().post(
                "/api/messages/answer-id/steer", json={"instruction": "Use new figures"},
            )
        assert response.status_code == 401

    @staticmethod
    def _send(app, message_id, *, user="u1", payload=None):
        from docsgpt.api.user.activity.routes import MessageSteer

        return _call(
            app, f"/api/messages/{message_id}/steer", "POST", MessageSteer().post,
            message_id, user=user, payload=payload or {"instruction": "Use the new figures", "steering_id": "s1"},
        )

    def test_requires_authentication(self, app):
        assert self._send(app, "anything", user=None).status_code == 401

    def test_unknown_message_is_not_found(self, app, pg_conn):
        from uuid import uuid4

        with _patch_db(pg_conn):
            response = self._send(app, str(uuid4()))
        assert response.status_code == 404

    @pytest.mark.parametrize("payload", [
        {"instruction": " "},
        {"instruction": "Use new figures", "steering_id": " "},
        {"instruction": "Use new figures", "steering_id": "x" * 129},
        {"instruction": "Use new figures", "steering_id": "bad\nline"},
    ])
    def test_rejects_invalid_instruction_or_id(self, app, payload):
        assert self._send(app, "anything", payload=payload).status_code == 400

    def test_another_users_message_is_not_found(self, app, pg_conn):
        message_id = _message(pg_conn, "streaming", user_id="u2")
        with _patch_db(pg_conn), patch("docsgpt.api.user.activity.routes.SteeringRepository.accept") as enqueue:
            response = self._send(app, message_id)
        assert response.status_code == 404
        enqueue.assert_not_called()

    def test_accepts_an_owned_running_answer(self, app, pg_conn):
        message_id = _message(pg_conn, "streaming", metadata={"steering_supported": True})
        with _patch_db(pg_conn):
            response = self._send(app, message_id)
        assert response.status_code == 202
        assert response.get_json() == {"success": True}
        from docsgpt.storage.db.repositories.steering import SteeringRepository

        assert SteeringRepository(pg_conn).claim(message_id)[0].instruction == "Use the new figures"

    @pytest.mark.parametrize("outcome,status", [("closed", 409), ("full", 429), ("unavailable", 503)])
    def test_queue_outcomes(self, app, pg_conn, outcome, status):
        message_id = _message(pg_conn, "pending", metadata={"steering_supported": True})
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.activity.routes.SteeringRepository.accept", return_value=outcome
        ):
            response = self._send(app, message_id)
        assert response.status_code == status

    @pytest.mark.parametrize("outcome,code", [
        ("closed", "steering_closed"),
        ("full", "steering_queue_full"),
        ("unavailable", "steering_unavailable"),
    ])
    def test_refusals_carry_a_stable_code_for_the_client_to_translate(
        self, app, pg_conn, outcome, code,
    ):
        """The composer translates refusal codes, not the server's prose."""
        message_id = _message(pg_conn, "pending", metadata={"steering_supported": True})
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.activity.routes.SteeringRepository.accept", return_value=outcome
        ):
            response = self._send(app, message_id)
        assert response.get_json()["code"] == code

    def test_a_finished_answer_carries_the_not_running_code(self, app, pg_conn):
        message_id = _message(pg_conn, "complete")
        with _patch_db(pg_conn):
            response = self._send(app, message_id)
        assert response.get_json()["code"] == "answer_not_running"

    def test_an_invalid_instruction_carries_its_code(self, app):
        response = self._send(app, "anything", payload={"instruction": " "})
        assert response.get_json()["code"] == "instruction_required"

    def test_finished_answer_is_closed_before_enqueuing(self, app, pg_conn):
        message_id = _message(pg_conn, "complete")
        with _patch_db(pg_conn), patch("docsgpt.api.user.activity.routes.SteeringRepository.accept") as enqueue:
            response = self._send(app, message_id)
        assert response.status_code == 409
        enqueue.assert_not_called()

    def test_paused_answer_is_closed_before_enqueuing(self, app, pg_conn):
        message_id = _message(pg_conn, "streaming", metadata={"steering_supported": True})
        TestCancel()._pause(pg_conn, message_id)
        with _patch_db(pg_conn), patch("docsgpt.api.user.activity.routes.SteeringRepository.accept") as enqueue:
            response = self._send(app, message_id)
        assert response.status_code == 409
        enqueue.assert_not_called()

    def test_uppercase_message_id_uses_the_canonical_queue(self, app, pg_conn):
        """Both UUID spellings use the same durable queue and idempotency key."""
        message_id = _message(pg_conn, "streaming", metadata={"steering_supported": True})
        from docsgpt.storage.db.repositories.steering import SteeringRepository

        with _patch_db(pg_conn):
            assert self._send(app, message_id.upper()).status_code == 202
            assert self._send(app, message_id).status_code == 202
            assert [entry.steering_id for entry in SteeringRepository(pg_conn).claim(message_id)] == ["s1"]
            assert self._send(app, message_id).status_code == 202
            assert SteeringRepository(pg_conn).claim(message_id) == []
            SteeringRepository(pg_conn).close(message_id)
            assert self._send(app, message_id).status_code == 409

    def test_accepted_instruction_reaches_the_durable_queue_without_redis(self, pg_conn):
        from docsgpt.app import app as flask_app
        from docsgpt.storage.db.repositories.steering import SteeringRepository

        # In no-auth development mode the real middleware assigns the local user.
        message_id = _message(pg_conn, "streaming", user_id="local", metadata={"steering_supported": True})
        with _patch_db(pg_conn), patch("docsgpt.auth.settings.AUTH_TYPE", ""):
            response = flask_app.test_client().post(
                f"/api/messages/{message_id}/steer",
                json={"instruction": "Use the new figures", "steering_id": "s1"},
            )
        assert response.status_code == 202
        assert [entry.instruction for entry in SteeringRepository(pg_conn).claim(message_id)] == ["Use the new figures"]

    @pytest.mark.fresh_db
    def test_retry_after_lost_commit_response_is_accepted_once(self, app, pg_engine, monkeypatch):
        from docsgpt.storage.db.repositories.steering import SteeringRepository

        with pg_engine.begin() as conn:
            message_id = _message(conn, "streaming", metadata={"steering_supported": True})
        lose_reply = True

        @contextmanager
        def session():
            nonlocal lose_reply
            with pg_engine.begin() as conn:
                yield conn
            if lose_reply:
                lose_reply = False
                raise OSError("connection lost after commit")

        monkeypatch.setattr("docsgpt.api.user.activity.routes.db_session", session)
        assert self._send(app, message_id).status_code == 503
        assert self._send(app, message_id).status_code == 202
        with pg_engine.begin() as conn:
            assert [entry.steering_id for entry in SteeringRepository(conn).claim(message_id)] == ["s1"]


    @pytest.mark.parametrize("run_type", ["research", "workflow", "headless", "resumed", "v1", "api_key", "synchronous"])
    def test_unsupported_running_turn_returns_conflict(self, app, pg_conn, run_type):
        """Unsupported active turns are rejected before writing the queue."""
        metadata = {"steering_supported": True} if run_type == "resumed" else None
        message_id = _message(pg_conn, "streaming", metadata=metadata)
        if run_type == "resumed":
            conv = TestCancel()._pause(pg_conn, message_id)
            PendingToolStateRepository(pg_conn).mark_resuming(conv, "u1")
        with _patch_db(pg_conn), patch("docsgpt.api.user.activity.routes.SteeringRepository.accept") as enqueue:
            response = self._send(app, message_id)
        assert response.status_code == 409
        assert response.get_json()["code"] == "steering_not_supported"
        assert "not supported" in response.get_json()["message"]
        enqueue.assert_not_called()

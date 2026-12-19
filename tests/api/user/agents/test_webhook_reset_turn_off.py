"""Resetting and turning off an agent's webhook URL.

``POST /api/agent_webhook/regenerate?id=`` swaps the token in the URL for a new one; ``DELETE /api/agent_webhook?id=``
clears it, so the agent reads as having no webhook. Either way the old URL stops working at once. Both are access
details: the owner, or on a team agent an Admin (an editor only while editors manage access details). Rotating keeps who
pays, as a key reset does; each change is audited. Uses real repositories on ``pg_conn``.
"""

from __future__ import annotations

import threading
import time
import uuid
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

import pytest
from flask import Flask
from sqlalchemy import text

from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
from docsgpt.storage.db.repositories.teams import TeamsRepository
from docsgpt.workspaces.principal import principal_id

OWNER, ADMIN, EDITOR, STRANGER = "wh-alice", "wh-adam", "wh-eddie", "wh-stan"

_DB_MODULES = ("docsgpt.api.user.agents.webhooks", "docsgpt.api.user.base")


@pytest.fixture
def app():
    return Flask(__name__)


@contextmanager
def _patch_db(conn):
    @contextmanager
    def _yield():
        yield conn

    with ExitStack() as stack:
        for module in _DB_MODULES:
            for attr in ("db_session", "db_readonly"):
                stack.enter_context(patch(f"{module}.{attr}", _yield))
        yield


def _call(app, conn, method, path, user, agent_id):
    from docsgpt.api.user.agents.webhooks import AgentWebhook, RegenerateAgentWebhook

    resource = RegenerateAgentWebhook if path.endswith("/regenerate") else AgentWebhook
    with _patch_db(conn), app.test_request_context(path, method=method.upper(), query_string={"id": agent_id}):
        from flask import request

        request.decoded_token = {"sub": user}
        resp = getattr(resource(), method.lower())()
    status = resp[1] if isinstance(resp, tuple) else resp.status_code
    body = resp[0] if isinstance(resp, tuple) else resp.get_json()
    return status, body


def _reset(app, conn, user, agent_id):
    return _call(app, conn, "post", "/api/agent_webhook/regenerate", user, agent_id)


def _turn_off(app, conn, user, agent_id):
    return _call(app, conn, "delete", "/api/agent_webhook", user, agent_id)


def _agent(conn, owner, *, webhook=True, **extra) -> tuple[str, str | None]:
    token = f"wh-{uuid.uuid4().hex}" if webhook else None
    row = AgentsRepository(conn).create(
        owner, "Desk", "published", agent_type="classic", chunks=2, description="d",
        incoming_webhook_token=token, **extra,
    )
    return str(row["id"]), token


def _row(conn, agent_id):
    return AgentsRepository(conn).get_by_id(agent_id)


def _team(conn) -> str:
    team = TeamsRepository(conn).create("Ops", f"ops-{uuid.uuid4().hex[:6]}", OWNER)
    tid = str(team["id"])
    repo = TeamMembersRepository(conn)
    repo.add_member(tid, OWNER, role="team_admin")
    repo.add_member(tid, ADMIN, role="team_admin")
    repo.add_member(tid, EDITOR, role="team_editor")
    return principal_id(tid)


def _events(conn, event):
    return conn.execute(
        text("SELECT actor_id, metadata FROM auth_events WHERE event = :e ORDER BY created_at"), {"e": event}
    ).fetchall()


def _webhook_answers(app, conn, token) -> int:
    """What the webhook listener's token check answers for ``token``: 200 when it would run the agent."""
    from docsgpt.api.user.base import require_agent

    @require_agent
    def _hook(webhook_token=None, agent=None, agent_id_str=None):
        return {"ran": agent_id_str}

    with _patch_db(conn), app.app_context():
        result = _hook(webhook_token=token)
    return 200 if isinstance(result, dict) else result.status_code


class TestResetWebhookUrl:
    def test_the_owner_gets_a_new_url_and_the_old_one_stops_working(self, app, pg_conn):
        agent_id, old = _agent(pg_conn, OWNER)
        assert _webhook_answers(app, pg_conn, old) == 200
        status, body = _reset(app, pg_conn, OWNER, agent_id)
        assert status == 200, body
        new = _row(pg_conn, agent_id)["incoming_webhook_token"]
        assert new and new != old
        assert body["webhook_url"].endswith(f"/api/webhooks/agents/{new}")
        assert _webhook_answers(app, pg_conn, old) == 404
        assert _webhook_answers(app, pg_conn, new) == 200

    def test_it_is_audited(self, app, pg_conn):
        agent_id, _old = _agent(pg_conn, OWNER)
        assert _reset(app, pg_conn, OWNER, agent_id)[0] == 200
        rows = _events(pg_conn, "agent.webhook_regenerated")
        assert len(rows) == 1
        assert rows[0].actor_id == OWNER
        assert rows[0].metadata["agent_id"] == agent_id
        assert rows[0].metadata["name"] == "Desk"
        # The token is the credential: never in the trail.
        assert _row(pg_conn, agent_id)["incoming_webhook_token"] not in str(rows[0].metadata)

    def test_another_user_is_refused_and_nothing_changes(self, app, pg_conn):
        agent_id, old = _agent(pg_conn, OWNER)
        status, _body = _reset(app, pg_conn, STRANGER, agent_id)
        assert status == 404
        assert _row(pg_conn, agent_id)["incoming_webhook_token"] == old
        assert not _events(pg_conn, "agent.webhook_regenerated")

    def test_a_webhook_that_is_off_is_not_turned_on(self, app, pg_conn):
        agent_id, _none = _agent(pg_conn, OWNER, webhook=False)
        status, body = _reset(app, pg_conn, OWNER, agent_id)
        assert status == 400
        assert body["success"] is False
        assert _row(pg_conn, agent_id)["incoming_webhook_token"] is None

    def test_an_editor_of_a_team_agent_is_refused(self, app, pg_conn):
        principal = _team(pg_conn)
        agent_id, old = _agent(pg_conn, principal, access_payer_id=ADMIN)
        assert _reset(app, pg_conn, EDITOR, agent_id)[0] == 403
        assert _row(pg_conn, agent_id)["incoming_webhook_token"] == old

    def test_an_admin_resets_a_team_agents_url_and_the_payer_stays(self, app, pg_conn):
        principal = _team(pg_conn)
        agent_id, old = _agent(pg_conn, principal, access_payer_id=ADMIN)
        assert _reset(app, pg_conn, OWNER, agent_id)[0] == 200
        row = _row(pg_conn, agent_id)
        assert row["incoming_webhook_token"] != old
        assert row["access_payer_id"] == ADMIN

    def test_a_team_agent_with_no_payer_gets_the_admin_resetting_it(self, app, pg_conn):
        principal = _team(pg_conn)
        agent_id, _old = _agent(pg_conn, principal)
        assert _reset(app, pg_conn, ADMIN, agent_id)[0] == 200
        assert _row(pg_conn, agent_id)["access_payer_id"] == ADMIN


class TestTurnOffWebhook:
    def test_the_owner_turns_it_off_and_the_url_stops_working(self, app, pg_conn):
        from docsgpt.api.user.agents.sharing import outside_access_kinds

        agent_id, old = _agent(pg_conn, OWNER)
        status, body = _turn_off(app, pg_conn, OWNER, agent_id)
        assert status == 200, body
        row = _row(pg_conn, agent_id)
        assert row["incoming_webhook_token"] is None
        # The agent reads as having no webhook (the outside_access block and the payer checks read this).
        assert "webhook" not in outside_access_kinds(row)
        assert _webhook_answers(app, pg_conn, old) == 404

    def test_it_is_audited_once(self, app, pg_conn):
        agent_id, _old = _agent(pg_conn, OWNER)
        assert _turn_off(app, pg_conn, OWNER, agent_id)[0] == 200
        # Already off: nothing to do, nothing recorded.
        assert _turn_off(app, pg_conn, OWNER, agent_id)[0] == 200
        rows = _events(pg_conn, "agent.webhook_turned_off")
        assert len(rows) == 1
        assert rows[0].actor_id == OWNER
        assert rows[0].metadata["agent_id"] == agent_id

    def test_another_user_is_refused_and_it_stays_on(self, app, pg_conn):
        agent_id, old = _agent(pg_conn, OWNER)
        assert _turn_off(app, pg_conn, STRANGER, agent_id)[0] == 404
        assert _row(pg_conn, agent_id)["incoming_webhook_token"] == old
        assert not _events(pg_conn, "agent.webhook_turned_off")

    def test_an_editor_of_a_team_agent_is_refused(self, app, pg_conn):
        principal = _team(pg_conn)
        agent_id, old = _agent(pg_conn, principal, access_payer_id=ADMIN)
        assert _turn_off(app, pg_conn, EDITOR, agent_id)[0] == 403
        assert _row(pg_conn, agent_id)["incoming_webhook_token"] == old

    def test_an_admin_turns_a_team_agents_webhook_off(self, app, pg_conn):
        principal = _team(pg_conn)
        agent_id, _old = _agent(pg_conn, principal, access_payer_id=ADMIN)
        assert _turn_off(app, pg_conn, OWNER, agent_id)[0] == 200
        assert _row(pg_conn, agent_id)["incoming_webhook_token"] is None

    def test_turning_it_on_again_makes_a_new_url(self, app, pg_conn):
        agent_id, old = _agent(pg_conn, OWNER)
        assert _turn_off(app, pg_conn, OWNER, agent_id)[0] == 200
        status, body = _call(app, pg_conn, "get", "/api/agent_webhook", OWNER, agent_id)
        assert status == 200, body
        assert not body["webhook_url"].endswith(old)


def test_both_need_the_agent_keys_scope_and_name_the_agent():
    from docsgpt.api.pat import rules

    for key in (("/api/agent_webhook/regenerate", "POST"), ("/api/agent_webhook", "DELETE")):
        rule = rules.RULES[key]
        assert rule.scopes == ("agents:keys",)
        assert rule.ids == ((rules.QUERY, "id"),)


def test_an_agent_with_the_scope_can_reset_it_and_turn_it_off_once_switched_on():
    from docsgpt.api.pat.agent_tool import build_actions

    actions = build_actions("http://localhost:7091", "t", ["agents:keys"], {})
    assert actions["reset_agent_webhook"]["active"] is True
    assert actions["turn_off_agent_webhook"]["active"] is False
    assert not {"reset_agent_webhook", "turn_off_agent_webhook"} & set(
        build_actions("http://localhost:7091", "t", ["agents:write"], {})
    )


class TestReadOnlyOnOpen:
    """Access details reads the URL on open with ``existing_only``: it must never turn a webhook on."""

    def _read(self, app, conn, user, agent_id):
        from docsgpt.api.user.agents.webhooks import AgentWebhook

        path = "/api/agent_webhook"
        with _patch_db(conn), app.test_request_context(
            path, method="GET", query_string={"id": agent_id, "existing_only": "true"}
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            resp = AgentWebhook().get()
        return resp.status_code, resp.get_json()

    def test_it_returns_the_url_a_webhook_has(self, app, pg_conn):
        agent_id, token = _agent(pg_conn, OWNER)
        status, body = self._read(app, pg_conn, OWNER, agent_id)
        assert status == 200
        assert body["webhook_url"].endswith(f"/api/webhooks/agents/{token}")
        assert _row(pg_conn, agent_id)["incoming_webhook_token"] == token

    def test_it_makes_none_for_a_webhook_that_is_off(self, app, pg_conn):
        principal = _team(pg_conn)
        agent_id, _none = _agent(pg_conn, principal, webhook=False)
        status, body = self._read(app, pg_conn, ADMIN, agent_id)
        assert status == 200
        assert body == {"success": True, "webhook_url": None}
        row = _row(pg_conn, agent_id)
        assert row["incoming_webhook_token"] is None
        assert row["access_payer_id"] is None

    def test_it_keeps_the_access_rule(self, app, pg_conn):
        agent_id, _token = _agent(pg_conn, OWNER)
        assert self._read(app, pg_conn, STRANGER, agent_id)[0] == 404


class TestNothingWritten:
    """An update that writes no row (the agent moved to another owner meanwhile) is an error, never a success."""

    def test_a_reset_that_writes_nothing_returns_no_url_and_is_not_audited(self, app, pg_conn):
        agent_id, old = _agent(pg_conn, OWNER)
        with patch.object(AgentsRepository, "update", return_value=False):
            status, body = _reset(app, pg_conn, OWNER, agent_id)
        assert status == 500
        assert body["success"] is False
        assert "webhook_url" not in body
        assert not _events(pg_conn, "agent.webhook_regenerated")
        assert _row(pg_conn, agent_id)["incoming_webhook_token"] == old

    def test_a_turn_off_that_writes_nothing_is_an_error_and_is_not_audited(self, app, pg_conn):
        agent_id, old = _agent(pg_conn, OWNER)
        with patch.object(AgentsRepository, "update", return_value=False):
            status, body = _turn_off(app, pg_conn, OWNER, agent_id)
        assert status == 500
        assert body["success"] is False
        assert not _events(pg_conn, "agent.webhook_turned_off")
        assert _row(pg_conn, agent_id)["incoming_webhook_token"] == old


def _call_raw(app, conn, method, path, *, token, query):
    """Call a webhook route with any decoded token and query string, for the refusals before the access check."""
    from docsgpt.api.user.agents.webhooks import AgentWebhook, RegenerateAgentWebhook

    resource = RegenerateAgentWebhook if path.endswith("/regenerate") else AgentWebhook
    with _patch_db(conn), app.test_request_context(path, method=method.upper(), query_string=query):
        from flask import request

        request.decoded_token = token
        resp = getattr(resource(), method.lower())()
    return resp.status_code, resp.get_json()


_ROUTES = [
    pytest.param("post", "/api/agent_webhook/regenerate", "agent.webhook_regenerated", id="reset"),
    pytest.param("delete", "/api/agent_webhook", "agent.webhook_turned_off", id="turn_off"),
]


class TestRefusals:
    """The answers before and around the write: no caller, no id, the agent gone, the database failing."""

    @pytest.mark.parametrize("method,path,_event", _ROUTES)
    def test_a_request_with_no_caller_is_refused(self, app, pg_conn, method, path, _event):
        agent_id, old = _agent(pg_conn, OWNER)
        status, body = _call_raw(app, pg_conn, method, path, token=None, query={"id": agent_id})
        assert status == 401
        assert body["success"] is False
        assert _row(pg_conn, agent_id)["incoming_webhook_token"] == old

    @pytest.mark.parametrize("method,path,_event", _ROUTES)
    def test_a_request_without_an_id_is_refused(self, app, pg_conn, method, path, _event):
        status, body = _call_raw(app, pg_conn, method, path, token={"sub": OWNER}, query={})
        assert status == 400
        assert body == {"success": False, "message": "ID is required"}

    @pytest.mark.parametrize("method,path,event", _ROUTES)
    def test_an_agent_deleted_after_the_access_check_is_not_found_and_not_audited(
        self, app, pg_conn, method, path, event
    ):
        """The row lock finds no row when a delete commits between the access check and the lock."""
        agent_id, _old = _agent(pg_conn, OWNER)
        with patch.object(AgentsRepository, "get_for_update", return_value=None), \
                patch.object(AgentsRepository, "update") as update:
            status, body = _call(app, pg_conn, method, path, OWNER, agent_id)
        assert status == 404
        assert body == {"success": False, "message": "Agent not found"}
        update.assert_not_called()
        assert not _events(pg_conn, event)

    @pytest.mark.parametrize("method,path,event", _ROUTES)
    def test_a_database_error_is_a_500_that_names_nothing_internal(self, app, pg_conn, method, path, event):
        agent_id, old = _agent(pg_conn, OWNER)
        boom = RuntimeError("lock timeout on relation agents")
        with patch.object(AgentsRepository, "get_for_update", side_effect=boom):
            status, body = _call(app, pg_conn, method, path, OWNER, agent_id)
        assert status == 500
        assert body["success"] is False
        assert "webhook_url" not in body
        assert "lock timeout" not in body["message"]
        assert not _events(pg_conn, event)
        assert _row(pg_conn, agent_id)["incoming_webhook_token"] == old


def _waiting_on_a_row_lock(engine) -> bool:
    with engine.connect() as conn:
        return bool(conn.execute(text(
            "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
            "AND datname = current_database()"
        )).scalar())


@pytest.mark.fresh_db
class TestResetAgainstATurnOff:
    """Two admins at once: a Turn off that commits while a Reset runs is never undone by the Reset."""

    def test_a_reset_started_during_a_turn_off_does_not_turn_the_webhook_back_on(self, app, pg_engine):
        with pg_engine.begin() as conn:
            agent_id, _old = _agent(conn, OWNER)

        @contextmanager
        def _own_transaction():
            with pg_engine.begin() as conn:
                yield conn

        out: dict = {}

        def reset() -> None:
            from flask import request

            from docsgpt.api.user.agents.webhooks import RegenerateAgentWebhook

            with ExitStack() as stack:
                for module in _DB_MODULES:
                    for attr in ("db_session", "db_readonly"):
                        stack.enter_context(patch(f"{module}.{attr}", _own_transaction))
                stack.enter_context(app.test_request_context(
                    "/api/agent_webhook/regenerate", method="POST", query_string={"id": agent_id},
                ))
                request.decoded_token = {"sub": OWNER}
                resp = RegenerateAgentWebhook().post()
                out["status"], out["body"] = resp.status_code, resp.get_json()

        # The Turn off holds its write open while the Reset starts, then commits.
        with pg_engine.begin() as conn:
            assert AgentsRepository(conn).update(agent_id, OWNER, {"incoming_webhook_token": None})
            thread = threading.Thread(target=reset)
            thread.start()
            deadline = time.monotonic() + 10
            while thread.is_alive() and not _waiting_on_a_row_lock(pg_engine) and time.monotonic() < deadline:
                time.sleep(0.02)
        thread.join(10)
        assert not thread.is_alive()

        with pg_engine.connect() as conn:
            token = AgentsRepository(conn).get_by_id(agent_id)["incoming_webhook_token"]
            regenerated = conn.execute(
                text("SELECT count(*) FROM auth_events WHERE event = 'agent.webhook_regenerated'")
            ).scalar()
        assert token is None, "the Reset turned the webhook back on after it was turned off"
        assert out["status"] == 400, out
        assert "webhook_url" not in out["body"]
        assert regenerated == 0

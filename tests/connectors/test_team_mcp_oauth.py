"""Signing in to an MCP server for a team, and a team's tool for a custom server on each person's account.

A team's MCP sign-in is owned by the team's principal and names the Admin who signed in. The sign-in runs
on the team's behalf but reports to that Admin alone: its events go to their stream, only they cancel it
or read how it went, and only they save a tool from it. The sign-in writes the team's connection only once
the server hands over tokens, by its id, and never creates a team row without the person who signed in.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask, Response
from sqlalchemy import Connection, text

from docsgpt.connectors import service
from docsgpt.security.encryption import decrypt_json, encrypt_json
from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository
from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
from docsgpt.storage.db.repositories.teams import TeamsRepository
from docsgpt.storage.db.repositories.user_tool_preferences import UserToolPreferencesRepository
from docsgpt.storage.db.repositories.user_tools import UserToolsRepository
from docsgpt.workspaces.context import WORKSPACE_HEADER
from docsgpt.workspaces.principal import principal_id

SERVER = "https://mcp.example.com"
URL = f"{SERVER}/mcp"
PROVIDER = f"mcp:{SERVER}"


@pytest.fixture
def app():
    return Flask(__name__)


@pytest.fixture
def team(pg_conn):
    """Team Ops: alice owns it; adam and ana are Admins, eddie an Editor, vi a Viewer. Returns (team_id, principal)."""
    row = TeamsRepository(pg_conn).create("Ops", f"ops-{uuid.uuid4().hex[:6]}", "alice")
    tid = str(row["id"])
    members = TeamMembersRepository(pg_conn)
    for user, role in (("alice", "team_admin"), ("adam", "team_admin"), ("ana", "team_admin"),
                       ("eddie", "team_editor"), ("vi", "team_viewer")):
        members.add_member(tid, user, role=role)
    return tid, principal_id(tid)


@pytest.fixture(autouse=True)
def _mcp_servers_allowed():
    """The admin switch and DNS are not what these tests are about; a server name resolves to a public address."""
    with patch("docsgpt.api.user.tools.mcp._mcp_policy_error", return_value=None), \
            patch("docsgpt.core.url_validation.resolve_hostname", return_value="104.18.0.1"):
        yield


@contextmanager
def _db(conn):
    @contextmanager
    def _yield():
        yield conn

    with patch.multiple("docsgpt.connectors.service", db_session=_yield, db_readonly=_yield), \
            patch.multiple("docsgpt.connectors.resolve", db_readonly=_yield), \
            patch.multiple("docsgpt.api.user.tools.mcp", db_session=_yield, db_readonly=_yield), \
            patch.multiple("docsgpt.api.user.tools.routes", db_session=_yield, db_readonly=_yield), \
            patch("docsgpt.workspaces.context.db_readonly", _yield):
        yield


def _call(app, conn, resource_cls, user, body, team_id=None, method="post", path="/api/x"):
    headers = {WORKSPACE_HEADER: team_id} if team_id else {}
    with _db(conn), app.test_request_context(path, method=method.upper(), json=body, headers=headers):
        from flask import request

        request.decoded_token = {"sub": user}
        return getattr(resource_cls(), method)()


def _config(**extra):
    return {"server_url": URL, "auth_type": "oauth", "transport_type": "http", "timeout": 30, **extra}


def _mcp_row(conn, owner, *, connected_by=None, server=SERVER, tokens=True, status="connected"):
    secrets = {"tokens": {"access_token": f"{owner}-at", "token_type": "Bearer"}} if tokens else {}
    row = ConnectorSessionsRepository(conn).create(
        owner, f"mcp:{server}", connector_key="custom_mcp", auth_kind="mcp_oauth", server_url=server,
        status=status, connected_by=connected_by,
        encrypted_credentials=encrypt_json(secrets, owner) if secrets else None,
    )
    return str(row["id"])


def _rows(conn, owner):
    return conn.execute(
        text("SELECT * FROM connector_sessions WHERE user_id = :u AND provider = :p"), {"u": owner, "p": PROVIDER},
    ).mappings().all()


def _audit_events(conn, event):
    return conn.execute(
        text("SELECT user_id, metadata FROM auth_events WHERE event = :e ORDER BY created_at"), {"e": event},
    ).fetchall()


def _test_route(app, conn, user, body, team_id):
    from docsgpt.api.user.tools.mcp import TestMCPServerConfig

    task = MagicMock(id="task-1")
    manager = MagicMock()
    with patch("docsgpt.api.user.tools.mcp.mcp_oauth_task") as oauth_task, \
            patch("docsgpt.api.user.tools.mcp.MCPOAuthManager", return_value=manager), \
            patch("docsgpt.api.user.tools.mcp.MCPTool") as tool_cls:
        oauth_task.delay.return_value = task
        resp = _call(app, conn, TestMCPServerConfig, user, body, team_id)
    return resp, oauth_task, manager, tool_cls


# ---------------------------------------------------------------------------
# Starting a team's sign-in
# ---------------------------------------------------------------------------


class TestStartTeamSignIn:
    def test_an_admin_starts_a_sign_in_the_team_owns_and_they_follow(self, app, pg_conn, team):
        tid, principal = team
        resp, oauth_task, manager, tool_cls = _test_route(
            app, pg_conn, "adam", {"config": _config(), "owner": "team"}, tid,
        )
        assert resp.status_code == 200, resp.json
        assert resp.json == {"success": False, "requires_oauth": True, "task_id": "task-1"}
        config, owner, actor = oauth_task.delay.call_args.args
        # The tokens are the team's; the events, the cancel and the status are the Admin's.
        assert owner == principal
        assert actor == "adam"
        assert "connection_id" not in config
        manager.register_task.assert_called_once_with("task-1", "adam")
        # A team's sign-in always starts fresh: no stored sign-in answers it.
        tool_cls.assert_not_called()
        # Nothing is written until the server hands over tokens.
        assert _rows(pg_conn, principal) == []

    def test_a_client_cannot_name_who_signed_in(self, app, pg_conn, team):
        tid, _ = team
        body = {"config": _config(oauth_connected_by="ana", connection_id="x"), "owner": "team"}
        resp, oauth_task, _m, _t = _test_route(app, pg_conn, "adam", body, tid)
        assert resp.status_code == 200
        config, _owner, actor = oauth_task.delay.call_args.args
        assert actor == "adam"
        assert "oauth_connected_by" not in config and "connection_id" not in config

    @pytest.mark.parametrize("user,status,code", [
        ("eddie", 403, "workspace_role_required"),
        ("vi", 403, "workspace_role_required"),
        ("mallory", 404, None),
    ])
    def test_below_admin_or_outside_the_team_is_refused(self, app, pg_conn, team, user, status, code):
        tid, _ = team
        resp, oauth_task, _m, _t = _test_route(app, pg_conn, user, {"config": _config(), "owner": "team"}, tid)
        assert resp.status_code == status
        if code:
            assert resp.json["error"] == code
        oauth_task.delay.assert_not_called()

    def test_personal_has_no_team_to_connect_for(self, app, pg_conn):
        resp, oauth_task, _m, _t = _test_route(app, pg_conn, "adam", {"config": _config(), "owner": "team"}, None)
        assert resp.status_code == 400
        assert resp.json["error"] == "team_workspace_required"
        oauth_task.delay.assert_not_called()

    def test_without_owner_team_a_team_still_cant_sign_in(self, app, pg_conn, team):
        tid, _ = team
        resp, oauth_task, _m, _t = _test_route(app, pg_conn, "adam", {"config": _config()}, tid)
        assert resp.status_code == 403
        assert resp.json["error"] == "oauth_personal_only"
        oauth_task.delay.assert_not_called()

    def test_a_server_the_team_is_signed_in_to_is_reconnected_not_added_again(self, app, pg_conn, team):
        tid, principal = team
        existing = _mcp_row(pg_conn, principal, connected_by="ana")
        resp, oauth_task, _m, _t = _test_route(app, pg_conn, "adam", {"config": _config(), "owner": "team"}, tid)
        assert resp.status_code == 409
        assert resp.json["error"] == "account_already_connected"
        assert resp.json["connection_id"] == existing
        oauth_task.delay.assert_not_called()

    def test_a_signed_out_row_of_the_team_is_signed_in_again(self, app, pg_conn, team):
        tid, principal = team
        _mcp_row(pg_conn, principal, connected_by="ana", tokens=False, status="disconnected")
        resp, oauth_task, _m, _t = _test_route(app, pg_conn, "adam", {"config": _config(), "owner": "team"}, tid)
        assert resp.status_code == 200
        oauth_task.delay.assert_called_once()

    def test_a_reconnect_signs_in_to_that_connection(self, app, pg_conn, team):
        tid, principal = team
        existing = _mcp_row(pg_conn, principal, connected_by="ana")
        body = {"config": _config(), "owner": "team", "connection_id": existing}
        resp, oauth_task, _m, _t = _test_route(app, pg_conn, "adam", body, tid)
        assert resp.status_code == 200, resp.json
        config, owner, actor = oauth_task.delay.call_args.args
        assert config["connection_id"] == existing
        assert (owner, actor) == (principal, "adam")

    def test_a_reconnect_keeps_the_teams_transport_when_omitted(self, app, pg_conn, team):
        tid, principal = team
        existing = _mcp_row(pg_conn, principal, connected_by="ana")
        UserToolsRepository(pg_conn).create(
            principal, "mcp_tool", config=_config(transport_type="sse", headers={"X-Workspace": "alpha"}),
            connection_id=existing, created_by="ana",
        )
        config = _config()
        config.pop("transport_type")
        body = {"config": config, "owner": "team", "connection_id": existing}
        response, task, _, _ = _test_route(app, pg_conn, "adam", body, tid)
        assert response.status_code == 200, response.json
        assert task.delay.call_args.args[0]["transport_type"] == "sse"
        config["transport_type"] = "auto"
        response, task, _, _ = _test_route(app, pg_conn, "adam", body, tid)
        assert response.status_code == 200, response.json
        assert task.delay.call_args.args[0]["transport_type"] == "auto"
        assert task.delay.call_args.args[0].get("headers") == {"X-Workspace": "alpha"}

    def test_a_reconnect_by_an_editor_is_refused(self, app, pg_conn, team):
        tid, principal = team
        existing = _mcp_row(pg_conn, principal, connected_by="ana")
        body = {"config": _config(), "owner": "team", "connection_id": existing}
        resp, oauth_task, _m, _t = _test_route(app, pg_conn, "eddie", body, tid)
        assert resp.status_code == 403
        oauth_task.delay.assert_not_called()

    @pytest.mark.parametrize("whose", ["personal", "other_team"])
    def test_a_reconnect_names_only_this_teams_connection(self, app, pg_conn, team, whose):
        tid, _ = team
        if whose == "personal":
            other = _mcp_row(pg_conn, "adam")
        else:
            other_team = TeamsRepository(pg_conn).create("Other", f"o-{uuid.uuid4().hex[:6]}", "adam")
            TeamMembersRepository(pg_conn).add_member(str(other_team["id"]), "adam", role="team_admin")
            other = _mcp_row(pg_conn, principal_id(str(other_team["id"])), connected_by="adam")
        body = {"config": _config(), "owner": "team", "connection_id": other}
        resp, oauth_task, _m, _t = _test_route(app, pg_conn, "adam", body, tid)
        assert resp.status_code == 404
        assert resp.json["error"] == "connection_not_found"
        oauth_task.delay.assert_not_called()

    def test_a_reconnect_keeps_its_own_server(self, app, pg_conn, team):
        tid, principal = team
        elsewhere = _mcp_row(pg_conn, principal, connected_by="ana", server="https://other.example.com")
        body = {"config": _config(), "owner": "team", "connection_id": elsewhere}
        resp, oauth_task, _m, _t = _test_route(app, pg_conn, "adam", body, tid)
        assert resp.status_code == 400
        oauth_task.delay.assert_not_called()


# ---------------------------------------------------------------------------
# Saving a team's server from the sign-in
# ---------------------------------------------------------------------------


class _Manager:
    """Sign-in statuses by (task, person): each person reads only their own stream."""

    def __init__(self, statuses):
        self.statuses = statuses
        self.asked = []

    def get_oauth_status(self, task_id, user_id):
        self.asked.append((task_id, user_id))
        return self.statuses.get((task_id, user_id), {"status": "not_found"})


def _save(app, conn, user, body, team_id, statuses):
    from docsgpt.api.user.tools.mcp import MCPServerSave

    manager = _Manager(statuses)
    with patch("docsgpt.api.user.tools.mcp.MCPOAuthManager", return_value=manager):
        resp = _call(app, conn, MCPServerSave, user, body, team_id)
    return resp, manager


def _completed(connection_id, tools=({"name": "search", "description": "Search"},), **extra):
    return {"status": "completed", "tools": list(tools), "tools_count": len(tools), "connection_id": connection_id,
            **extra}


def _save_attempt(app: Flask, conn: Connection, redis: _Redis, body: dict, status: dict) -> Response:
    """Supply only the event, exercising the real Redis handoff for a synthetic sign-in."""
    from docsgpt.agents.tools.mcp_tool import MCPOAuthManager
    from docsgpt.api.user.tools.mcp import MCPServerSave

    with patch("docsgpt.api.user.tools.mcp.get_redis_instance", return_value=redis), \
            patch.object(MCPOAuthManager, "get_oauth_status", return_value=status):
        return _call(app, conn, MCPServerSave, "zoe", body)


class TestPersonalServerChoices:
    """A duplicate address never borrows a different personal server's sign-in."""

    def test_cancellation_between_the_check_and_staging_leaves_no_account(self) -> None:
        """A worker finishing after Cancel cannot put the staged credentials back."""
        from docsgpt.agents.tools.mcp_tool import MCPOAuthManager

        redis = _Redis()
        manager = MCPOAuthManager(redis)
        manager.register_task("late", "zoe")
        read = redis.get

        def cancel_after_read(key: str) -> bytes | None:
            """Let Cancel finish immediately after staging has read the old flag."""
            value = read(key)
            if key == "mcp_oauth:cancel:late" and not value:
                manager.cancel("late", "zoe")
            return value

        with patch.object(redis, "get", side_effect=cancel_after_read), pytest.raises(ValueError, match="cancelled"):
            manager.stage_account("late", "zoe", URL, {"tokens": {"access_token": "synthetic"}})
        assert redis.get("mcp_oauth:account:late") is None

    def test_staging_requires_redis(self) -> None:
        """No pending account can be left behind when the cache is unavailable."""
        from docsgpt.agents.tools.mcp_tool import MCPOAuthManager

        with pytest.raises(ValueError, match="expired"):
            MCPOAuthManager(None).stage_account("late", "zoe", URL, {})

    def test_staggered_first_sign_ins_cannot_change_the_winner_on_late_completion_or_cancel(
        self, app: Flask, pg_conn: Connection
    ) -> None:
        """Two initial tests finish in different tabs. Only the first account is saved."""
        from docsgpt import worker
        from docsgpt.agents.tools.mcp_tool import MCPOAuthManager, MCPTool
        from docsgpt.api.user.tools.mcp import MCPServerSave, TestMCPServerConfig

        redis = _Redis()
        manager = MCPOAuthManager(redis)
        attempts: dict[str, dict] = {}
        capture = _Capture()

        async def discover(tool: MCPTool, name: str) -> list:
            """Finish OAuth locally, with a unique synthetic token for each tab."""
            assert name == "list_tools"
            storage = tool._oauth_provider.token_storage
            await storage.set_client_info(_client_info())
            await storage.set_tokens(_token().model_copy(update={"access_token": f"for-{tool.oauth_task_id}"}))
            return []

        def complete(task_id: str) -> dict:
            """Run the actual worker and read the completion payload without a network connection."""
            task = MagicMock()
            task.request.id = task_id
            result = worker.mcp_oauth(task, attempts[task_id], "zoe")
            assert result["success"] is True, result
            assert capture.calls[-1][1] == "mcp.oauth.completed"
            return {"status": "completed", **capture.calls[-1][2]}

        def save(task_id: str, status: dict) -> Response:
            """Save one of the tested servers using that tab's task."""
            body = {"displayName": task_id, "config": _config(oauth_task_id=task_id)}
            with patch.object(manager, "get_oauth_status", return_value=status):
                return _call(app, pg_conn, MCPServerSave, "zoe", body)

        with _db(pg_conn), patch("docsgpt.agents.tools.mcp_tool.validate_user_base_url"), \
                patch("docsgpt.agents.tools.mcp_tool.get_redis_instance", return_value=redis), \
                patch("docsgpt.api.user.tools.mcp.get_redis_instance", return_value=redis), \
                patch("docsgpt.api.user.tools.mcp.MCPOAuthManager", return_value=manager), \
                patch("docsgpt.agents.tools.mcp_tool.mcp_oauth_task.delay") as queue, \
                patch.object(worker, "publish_user_event", capture), \
                patch.object(MCPTool, "_execute_with_client", discover), \
                patch.object(MCPTool, "get_actions_metadata", return_value=[]):
            for task_id in ("first", "late"):
                queue.return_value.id = task_id
                response = _call(app, pg_conn, TestMCPServerConfig, "zoe", {"config": _config()})
                assert response.json["task_id"] == task_id
                attempts[task_id] = queue.call_args.args[0]
            winner = save("first", complete("first"))
            assert winner.status_code == 200, winner.json
            [original] = _rows(pg_conn, "zoe")
            assert service.read_secrets(original)["tokens"]["access_token"] == "for-first"
            delayed = complete("late")
            assert _rows(pg_conn, "zoe") == [original]
            assert save("late", delayed).status_code == 409
            assert redis.get("mcp_oauth:account:late")
            assert "for-late" not in repr(redis.data) + repr(capture.calls)
            assert manager.cancel("late", "zoe") is True
            assert redis.get("mcp_oauth:account:late") is None
            assert _rows(pg_conn, "zoe") == [original]
            assert len(UserToolsRepository(pg_conn).list_for_user("zoe")) == 1

    def test_choice_comes_before_sign_in_and_update_uses_the_selected_connection(
        self, app: Flask, pg_conn: Connection
    ) -> None:
        """Cancelling at the prompt never starts discovery, refreshes tokens or queues a task."""
        from docsgpt.api.user.tools.mcp import TestMCPServerConfig

        original = _mcp_row(pg_conn, "zoe")
        tool = UserToolsRepository(pg_conn).create(
            "zoe", "mcp_tool", config=_config(), display_name="Saved", connection_id=original,
        )
        body = {"config": _config(connection_id="ignored", oauth_separate_account=True)}
        before = _rows(pg_conn, "zoe")
        response, task, manager, client = _test_route(app, pg_conn, "zoe", body, None)
        assert response.status_code == 409
        assert response.json["matches"] == [{"id": str(tool["id"]), "display_name": "Saved", "server_url": URL}]
        client.assert_not_called()
        task.delay.assert_not_called()
        manager.register_task.assert_not_called()
        assert _rows(pg_conn, "zoe") == before

        selected = {**body, "on_duplicate": "update", "id": str(tool["id"])}
        with patch("docsgpt.api.user.tools.mcp.MCPTool") as client:
            client.return_value.test_connection.return_value = {"success": True}
            response = _call(app, pg_conn, TestMCPServerConfig, "zoe", selected)
        assert response.json["success"] is True
        tested = client.call_args.kwargs["config"]
        assert tested["connection_id"] == original
        assert "oauth_separate_account" not in tested
        with patch("docsgpt.api.user.tools.mcp.MCPTool") as client:
            client.return_value.get_actions_metadata.return_value = []
            response, _ = _save(app, pg_conn, "zoe", {**selected, "displayName": "Saved"}, None, {})
        assert response.json["connection_id"] == original
        assert client.call_args.kwargs["config"]["connection_id"] == original

    def test_another_project_can_test_a_stored_account_but_signs_in_separately_if_it_fails(
        self, app: Flask, pg_conn: Connection
    ) -> None:
        """A first add at a different path keeps the existing non-interactive sign-in check."""
        from docsgpt.agents.tools.mcp_tool import MCPTool
        from docsgpt.api.user.tools.mcp import TestMCPServerConfig

        original = _mcp_row(pg_conn, "zoe")
        UserToolsRepository(pg_conn).create("zoe", "mcp_tool", config=_config(), connection_id=original)
        before = _rows(pg_conn, "zoe")
        body = {"config": _config(server_url=f"{URL}?project=other")}
        with patch("docsgpt.agents.tools.mcp_tool.validate_user_base_url"), \
                patch("docsgpt.agents.tools.mcp_tool.get_redis_instance", return_value=_Redis()), \
                patch("docsgpt.api.user.tools.mcp.get_redis_instance", return_value=_Redis()), \
                patch("docsgpt.agents.tools.mcp_tool.mcp_oauth_task.delay") as queue, \
                patch.object(MCPTool, "discover_tools", autospec=True, side_effect=[[], ValueError("expired")]) as test:
            response = _call(app, pg_conn, TestMCPServerConfig, "zoe", body)
            assert response.json["success"] is True
            assert test.call_args.args[0].connection_id == original
            queue.assert_not_called()
            queue.return_value.id = "new-task"
            response = _call(app, pg_conn, TestMCPServerConfig, "zoe", body)
            assert response.json["task_id"] == "new-task"
            config, _ = queue.call_args.args
            assert config["oauth_separate_account"] is True
            assert "connection_id" not in config
        assert _rows(pg_conn, "zoe") == before

    def test_an_update_without_a_connection_starts_a_fresh_sign_in(self, app: Flask, pg_conn: Connection) -> None:
        """A selected tool without an account cannot borrow another saved server's sign-in."""
        _mcp_row(pg_conn, "zoe")
        tool = UserToolsRepository(pg_conn).create("zoe", "mcp_tool", config=_config(), display_name="Lost")
        body = {"config": _config(), "on_duplicate": "update", "id": str(tool["id"])}
        response, task, _, client = _test_route(app, pg_conn, "zoe", body, None)
        assert response.json["requires_oauth"] is True
        client.assert_not_called()
        assert task.delay.call_args.args[0]["oauth_separate_account"] is True

    def test_separate_accounts_require_a_new_personal_sign_in(
        self, team: tuple[str, str], pg_conn: Connection
    ) -> None:
        """Server-side account creation requires personal ownership and a completed sign-in."""
        _, principal = team
        with pytest.raises(ValueError, match="personal"):
            service.create_mcp_account(pg_conn, principal, URL, {"tokens": {"access_token": "token"}})
        with pytest.raises(ValueError, match="personal"):
            service.create_mcp_account(pg_conn, "zoe", URL, {})

    def test_separate_sign_in_waits_for_tokens_and_save_uses_that_exact_account(
        self, app: Flask, pg_conn: Connection
    ) -> None:
        """A new registration and tokens stay independent of any earlier sign-in at this address."""
        from docsgpt.agents.tools.mcp_tool import MCPOAuthManager, MCPTool

        original = _mcp_row(pg_conn, "zoe")
        repo = UserToolsRepository(pg_conn)
        repo.create("zoe", "mcp_tool", config=_config(), display_name="Old", connection_id=original)
        old_account = ConnectorSessionsRepository(pg_conn).get(original)
        add = {"config": _config(), "on_duplicate": "create"}
        response, task, manager, client = _test_route(app, pg_conn, "zoe", add, None)
        assert response.json == {"success": False, "requires_oauth": True, "task_id": "task-1"}
        client.assert_not_called()
        manager.register_task.assert_called_once_with("task-1", "zoe")
        config, owner = task.delay.call_args.args
        assert owner == "zoe" and config["oauth_separate_account"] is True
        redis = _Redis()
        MCPOAuthManager(redis).register_task("task-1", owner)
        with _db(pg_conn), patch("docsgpt.agents.tools.mcp_tool.get_redis_instance", return_value=redis), \
                patch("docsgpt.agents.tools.mcp_tool.validate_user_base_url"):
            tool = MCPTool({**config, "oauth_task_id": "task-1"}, owner)
            tool._setup_client()
            storage = tool._oauth_provider.token_storage
            assert asyncio.run(storage.get_tokens()) is None
            asyncio.run(storage.set_client_info(_client_info()))
            assert len(_rows(pg_conn, owner)) == 1
            asyncio.run(storage.set_tokens(_token()))
            asyncio.run(storage.set_tokens(_token()))
        assert storage.connection_id is None
        assert len(_rows(pg_conn, owner)) == 1
        assert "new-at" not in repr(redis.data)
        save = {**add, "displayName": "New", "config": _config(oauth_task_id="task-1")}
        done = _completed(None, separate_account=True)
        saved = _save_attempt(app, pg_conn, redis, save, done)
        assert saved.status_code == 200, saved.json
        fresh = saved.json["connection_id"]
        assert fresh and fresh != original
        assert len(_rows(pg_conn, owner)) == 2
        assert ConnectorSessionsRepository(pg_conn).get(original) == old_account
        account = ConnectorSessionsRepository(pg_conn).get(fresh)
        assert service.read_secrets(account)["tokens"]["access_token"] == "new-at"
        assert repo.get(saved.json["id"], owner)["connection_id"] == fresh
        replayed = _save_attempt(app, pg_conn, redis, save, done)
        assert replayed.status_code == 400
        redirected = {**save, "on_duplicate": "update", "id": saved.json["id"]}
        response = _save_attempt(app, pg_conn, redis, redirected, done)
        assert response.status_code == 400
        assert len(repo.list_for_user(owner)) == 2

    @pytest.mark.parametrize("case", ["expired", "wrong-owner", "other-project", "ordinary", "cancelled", "other-task"])
    def test_create_new_requires_its_own_completed_sign_in(
        self, app: Flask, pg_conn: Connection, case: str
    ) -> None:
        """Only an exact, current, single-use sign-in for this person and project can back the new tool."""
        from docsgpt.agents.tools.mcp_tool import MCPOAuthManager

        redis = _Redis()
        manager = MCPOAuthManager(redis)
        owner = "other" if case == "wrong-owner" else "zoe"
        manager.register_task("task", owner)
        address = f"{URL}?project=two" if case == "other-project" else URL
        manager.stage_account("task", owner, address, {"tokens": {"access_token": "synthetic"}})
        if case == "expired":
            redis.delete("mcp_oauth:account:task")
        if case == "cancelled":
            assert manager.cancel("task", owner)
            with pytest.raises(ValueError, match="cancelled"):
                manager.stage_account("task", owner, address, {"tokens": {"access_token": "late"}})
        if case == "other-task":
            manager.stage_account("second", owner, address, {"tokens": {"access_token": "other"}})
            redis.data["mcp_oauth:account:task"] = redis.get("mcp_oauth:account:second")
        save = {"displayName": "New", "on_duplicate": "create", "config": _config(oauth_task_id="task")}
        done = _completed(None, separate_account=case != "ordinary")
        response = _save_attempt(app, pg_conn, redis, save, done)
        assert response.status_code == 400
        assert UserToolsRepository(pg_conn).list_for_user("zoe") == []
        assert _rows(pg_conn, "zoe") == []

    def test_a_sign_in_can_only_be_claimed_once_for_its_own_address(self) -> None:
        """Reject a second save and a late token refresh during and after the first save."""
        from docsgpt.agents.tools.mcp_tool import MCPOAuthManager

        manager = MCPOAuthManager(_Redis())
        manager.register_task("pending", "zoe")
        tokens = {"tokens": {"access_token": "synthetic"}}
        manager.stage_account("pending", "zoe", URL, tokens)
        with manager.reserve_account("pending", "zoe", f"{URL}/different") as mismatch:
            assert mismatch is None
        with manager.reserve_account("pending", "zoe", URL) as claimed:
            assert claimed == tokens
            with manager.reserve_account("pending", "zoe", URL) as concurrent:
                assert concurrent is None
            with pytest.raises(ValueError):
                manager.stage_account("pending", "zoe", URL, tokens)
        with pytest.raises(ValueError):
            manager.stage_account("pending", "zoe", URL, tokens)
        with manager.reserve_account("pending", "zoe", URL) as replay:
            assert replay is None

    @pytest.mark.parametrize("interruption", ["rollback", "cancel", "expire"])
    def test_a_rolled_back_save_can_retry_only_a_still_active_sign_in(
        self, app: Flask, pg_conn: Connection, interruption: str
    ) -> None:
        """Repeated commit failures preserve a sign-in until success, cancellation or expiry."""
        from flask import request

        from docsgpt.agents.tools.mcp_tool import MCPOAuthManager
        from docsgpt.api.user.tools.mcp import MCPServerSave

        redis = _Redis()
        manager = MCPOAuthManager(redis)
        manager.register_task("pending", "zoe")
        manager.stage_account("pending", "zoe", URL, {"tokens": {"access_token": "synthetic"}})
        account_key = "mcp_oauth:account:pending"
        original = redis.get(account_key)
        body = {"displayName": "New", "on_duplicate": "create", "config": _config(oauth_task_id="pending")}
        done = _completed(None, separate_account=True)

        @contextmanager
        def fail_commit() -> Iterator[Connection]:
            """Exercise a failure on transaction exit, after both writes succeeded."""
            with pg_conn.begin_nested():
                yield pg_conn
                if interruption == "cancel":
                    manager.cancel("pending", "zoe")
                elif interruption == "expire":
                    redis.delete(account_key)
                raise RuntimeError("Commit failed")

        for _ in range(2 if interruption == "rollback" else 1):
            with _db(pg_conn), app.test_request_context("/api/x", method="POST", json=body), \
                    patch("docsgpt.api.user.tools.mcp.db_session", fail_commit), \
                    patch("docsgpt.api.user.tools.mcp.get_redis_instance", return_value=redis), \
                    patch.object(MCPOAuthManager, "get_oauth_status", return_value=done):
                request.decoded_token = {"sub": "zoe"}
                failed = MCPServerSave().post()
            assert failed.status_code == 500
            assert _rows(pg_conn, "zoe") == []
            assert UserToolsRepository(pg_conn).list_for_user("zoe") == []
            assert redis.get(account_key) == (original if interruption == "rollback" else None)

        retry = _save_attempt(app, pg_conn, redis, body, done)
        assert retry.status_code == (200 if interruption == "rollback" else 400)
        replay = _save_attempt(app, pg_conn, redis, body, done)
        assert replay.status_code == 400
        assert len(_rows(pg_conn, "zoe")) == (1 if interruption == "rollback" else 0)

    def test_no_task_never_falls_back_to_an_earlier_sign_in(self, app: Flask, pg_conn: Connection) -> None:
        """A direct create request cannot silently use a stored account."""
        _mcp_row(pg_conn, "zoe")
        save = {"displayName": "New", "on_duplicate": "create", "config": _config()}
        with patch("docsgpt.api.user.tools.mcp.MCPTool") as client:
            response, _ = _save(app, pg_conn, "zoe", save, None, {})
        assert response.status_code == 400
        client.assert_not_called()


class TestSaveTeamServer:
    def test_an_admin_saves_the_teams_server_from_their_sign_in(self, app, pg_conn, team):
        tid, principal = team
        row = _mcp_row(pg_conn, principal, connected_by="adam")
        body = {"displayName": "Example", "config": _config(oauth_task_id="task-1"), "owner": "team", "status": True}
        resp, manager = _save(app, pg_conn, "adam", body, tid, {("task-1", "adam"): _completed(row)})
        assert resp.status_code == 200, resp.json
        # The status is read from the Admin's own stream, never the team's.
        assert manager.asked == [("task-1", "adam")]
        assert resp.json["connection_id"] == row
        tool = UserToolsRepository(pg_conn).get(resp.json["id"], principal)
        assert tool["connection_id"] == row
        assert tool["created_by"] == "adam"
        assert tool["credential_mode"] != "member"
        assert tool["status"] is False
        assert resp.json["id"] in UserToolPreferencesRepository(pg_conn).list_in_chat_tool_ids("adam")
        [(actor, meta)] = _audit_events(pg_conn, "team.connection_added")
        assert actor == "adam" and meta["connection_id"] == row

    def test_another_admin_cannot_save_from_someone_elses_sign_in(self, app, pg_conn, team):
        tid, principal = team
        row = _mcp_row(pg_conn, principal, connected_by="adam")
        body = {"displayName": "Example", "config": _config(oauth_task_id="task-1"), "owner": "team"}
        resp, manager = _save(app, pg_conn, "ana", body, tid, {("task-1", "adam"): _completed(row)})
        assert resp.status_code == 400
        assert manager.asked == [("task-1", "ana")]
        assert UserToolsRepository(pg_conn).list_for_user(principal) == []

    def test_a_sign_in_naming_someone_elses_connection_is_refused(self, app, pg_conn, team):
        """The completed sign-in must name this team's connection, signed in by the caller."""
        tid, principal = team
        personal = _mcp_row(pg_conn, "adam")
        other_admins = _mcp_row(pg_conn, principal, connected_by="ana", server="https://other.example.com")
        for named in (personal, other_admins, None):
            body = {"displayName": "Example", "config": _config(oauth_task_id="task-1"), "owner": "team"}
            resp, _ = _save(app, pg_conn, "adam", body, tid, {("task-1", "adam"): _completed(named)})
            assert resp.status_code == 400, named
        assert UserToolsRepository(pg_conn).list_for_user(principal) == []

    def test_a_sign_in_someone_else_now_holds_is_refused(self, app, pg_conn, team):
        tid, principal = team
        row = _mcp_row(pg_conn, principal, connected_by="ana")
        body = {"displayName": "Example", "config": _config(oauth_task_id="task-1"), "owner": "team"}
        resp, _ = _save(app, pg_conn, "adam", body, tid, {("task-1", "adam"): _completed(row)})
        assert resp.status_code == 400
        assert UserToolsRepository(pg_conn).list_for_user(principal) == []

    def test_an_editor_cannot_save_a_teams_sign_in_server(self, app, pg_conn, team):
        tid, principal = team
        row = _mcp_row(pg_conn, principal, connected_by="adam")
        body = {"displayName": "Example", "config": _config(oauth_task_id="task-1"), "owner": "team"}
        resp, manager = _save(app, pg_conn, "eddie", body, tid, {("task-1", "eddie"): _completed(row)})
        assert resp.status_code == 403
        assert manager.asked == []

    def test_a_team_save_needs_a_finished_sign_in(self, app, pg_conn, team):
        tid, principal = team
        body = {"displayName": "Example", "config": _config(), "owner": "team"}
        resp, _ = _save(app, pg_conn, "adam", body, tid, {})
        assert resp.status_code == 400
        assert UserToolsRepository(pg_conn).list_for_user(principal) == []

    @pytest.mark.parametrize("repeat_id", [False, True])
    def test_a_reconnect_cannot_recreate_a_deleted_tool(self, app, pg_conn, team, repeat_id):
        """The connection can outlive a tool that another Admin removed during sign-in."""
        tid, principal = team
        row = _mcp_row(pg_conn, principal, connected_by="ana")
        storage = _storage(principal, connected_by="adam", connection_id=row)
        with _db(pg_conn):
            asyncio.run(storage.set_tokens(_token()))
            asyncio.run(storage.set_client_info(_client_info()))
        [(actor, meta)] = _audit_events(pg_conn, "team.connection_reconnected")
        assert actor == "adam" and meta["previous_connected_by"] == "ana" and meta["replaced"]
        body = {"displayName": "Example", "config": _config(oauth_task_id="task-2"), "owner": "team"}
        if repeat_id:
            body["connection_id"] = row
        assert storage.reconnect_audited
        completed = _completed(row, reconnected=True, previous_connected_by="ana", reconnect_audited=True,
                               tool_revision="deleted/1")
        resp, _ = _save(app, pg_conn, "adam", body, tid, {("task-2", "adam"): completed})
        assert resp.status_code == 409
        assert UserToolsRepository(pg_conn).list_for_user(principal) == []
        assert len(_audit_events(pg_conn, "team.connection_reconnected")) == 1

    def test_reconnect_can_finish_an_interrupted_first_setup(self, app, pg_conn, team):
        tid, principal = team
        row = _mcp_row(pg_conn, principal, connected_by="adam")
        body = {"displayName": "Example", "config": _config(oauth_task_id="task-2"), "owner": "team",
                "connection_id": row}
        completed = _completed(row, reconnected=True, tool_revision=None, previous_connected_by="adam")
        resp, _ = _save(app, pg_conn, "adam", body, tid, {("task-2", "adam"): completed})
        assert resp.status_code == 200
        assert len(UserToolsRepository(pg_conn).list_for_user(principal)) == 1

    def test_reconnect_keeps_a_concurrent_team_edit(self, app, pg_conn, team):
        tid, principal = team
        row = _mcp_row(pg_conn, principal, connected_by="adam")
        repo = UserToolsRepository(pg_conn)
        config = _config(timeout=90)
        tool = repo.create(principal, "mcp_tool", config=config, display_name="Example", connection_id=row,
                           actions=[{"name": "submit", "active": True, "access": "write", "require_approval": False}])
        completed = _completed(row, reconnected=True, tool_revision="older/1", reconnect_audited=True)
        body = {"displayName": "Example", "config": _config(oauth_task_id="task-2"), "owner": "team"}
        resp, _ = _save(app, pg_conn, "adam", body, tid, {("task-2", "adam"): completed})
        assert resp.status_code == 409
        saved = repo.get(str(tool["id"]), principal)
        assert saved["config"] == config
        assert saved["actions"][0]["require_approval"] is True

    def test_a_reconnect_updates_the_teams_tool_on_that_connection(self, app, pg_conn, team):
        tid, principal = team
        row = _mcp_row(pg_conn, principal, connected_by="adam")
        tool = UserToolsRepository(pg_conn).create(
            principal, "mcp_tool", config=_config(headers={"X-Workspace": "alpha"}), display_name="Example", custom_name="Example",
            actions=[{"name": "submit", "access": "write", "active": True, "require_approval": False}],
            connection_id=row, created_by="ana",
        )
        body = {"displayName": "Example", "config": _config(oauth_task_id="task-2"), "owner": "team",
                "connection_id": row}
        body["config"].pop("transport_type")
        statuses = {("task-2", "adam"): _completed(
            row, tools=[{"name": "submit", "access": "write"}], previous_connected_by="ana",
        )}
        resp, _ = _save(app, pg_conn, "adam", body, tid, statuses)
        assert resp.status_code == 200, resp.json
        assert resp.json["id"] == str(tool["id"])
        tools = [t for t in UserToolsRepository(pg_conn).list_for_user(principal) if t["name"] == "mcp_tool"]
        assert len(tools) == 1
        assert tools[0]["config"]["transport_type"] == "http"
        assert tools[0]["config"].get("headers") == {"X-Workspace": "alpha"}
        assert [a["name"] for a in tools[0]["actions"]] == ["submit"]
        assert tools[0]["actions"][0]["require_approval"] is True
        [(actor, meta)] = _audit_events(pg_conn, "team.connection_reconnected")
        assert actor == "adam"
        assert meta["replaced"] is True and meta["previous_connected_by"] == "ana"

    def test_an_editors_new_server_never_overwrites_the_teams_tool_at_that_address(self, app, pg_conn, team):
        """A save with no id in a team adds a server: it never takes over the team's tool by its address."""
        tid, principal = team
        row = _mcp_row(pg_conn, principal, connected_by="adam")
        tool = UserToolsRepository(pg_conn).create(
            principal, "mcp_tool", config=_config(), display_name="Example", custom_name="Example",
            actions=[], connection_id=row, created_by="adam",
        )
        body = {"displayName": "Mine", "config": {**_config(auth_type="bearer"), "bearer_token": "eddie-token"}}
        discovered = MagicMock()
        discovered.get_actions_metadata.return_value = [{"name": "search", "description": "Search"}]
        with patch("docsgpt.api.user.tools.mcp.MCPTool", return_value=discovered):
            resp, _ = _save(app, pg_conn, "eddie", body, tid, {})

        assert resp.status_code == 200, resp.json
        assert resp.json["id"] != str(tool["id"])
        kept = UserToolsRepository(pg_conn).get(str(tool["id"]), principal)
        assert str(kept["connection_id"]) == row
        assert "encrypted_credentials" not in (kept["config"] or {})
        assert kept["display_name"] == "Example"


# ---------------------------------------------------------------------------
# The sign-in task
# ---------------------------------------------------------------------------


class _Capture:
    def __init__(self):
        self.calls = []

    def __call__(self, user_id, event_type, payload, scope=None):
        self.calls.append((user_id, event_type, payload, scope))


def _fake_tool_class(seen, connection_id="conn-1"):
    class _FakeMCPTool:
        def __init__(self, tool_config, user_id=None):
            seen.append((dict(tool_config), user_id))
            self._client = None
            self.oauth_connection_id = connection_id
            self.oauth_reconnect_audited = False

        def _setup_client(self):
            self._client = object()

        async def _execute_with_client(self, name):
            return None

        def get_actions_metadata(self):
            return [{"name": "search"}]

    return _FakeMCPTool


def _run_task(monkeypatch, config, user_id, actor_id=None, connection_id="conn-1"):
    import sys
    import types

    from docsgpt import worker

    seen: list = []
    stub = types.ModuleType("docsgpt.agents.tools.mcp_tool")
    stub.MCPTool = _fake_tool_class(seen, connection_id)
    monkeypatch.setitem(sys.modules, "docsgpt.agents.tools.mcp_tool", stub)
    capture = _Capture()
    monkeypatch.setattr(worker, "publish_user_event", capture)
    task = MagicMock()
    task.request.id = "task-1"
    result = worker.mcp_oauth(task, config, user_id, actor_id)
    return result, capture, seen


class TestSignInTask:
    def test_a_fresh_personal_sign_in_reports_a_pending_account(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Only the task marker is needed until the locked save."""
        result, capture, _ = _run_task(monkeypatch, _config(oauth_separate_account=True), "zoe")
        assert result["success"] is True
        assert "connection_id" not in capture.calls[-1][2]
        assert capture.calls[-1][2]["separate_account"] is True

    def test_a_team_sign_in_reports_to_the_admin_and_names_them(self, monkeypatch, team):
        _, principal = team
        result, capture, seen = _run_task(monkeypatch, _config(), principal, "adam")
        assert result["success"] is True
        assert capture.calls and {call[0] for call in capture.calls} == {"adam"}
        [(tool_config, owner)] = seen
        assert owner == principal
        assert tool_config["oauth_connected_by"] == "adam"
        completed = capture.calls[-1]
        assert completed[1] == "mcp.oauth.completed"
        assert completed[2]["connection_id"] == "conn-1"
        assert completed[2]["reconnected"] is False

    def test_team_reconnect_is_marked_even_without_a_previous_actor(self, monkeypatch, team):
        _, principal = team
        cfg = _config(connection_id="conn-1", oauth_previous_connected_by=None)
        result, capture, _ = _run_task(monkeypatch, cfg, principal, "adam")
        assert result["success"] is True
        assert capture.calls[-1][2]["reconnected"] is True
        assert capture.calls[-1][2]["reconnect_audited"] is False
        assert capture.calls[-1][2]["tool_revision"] is None

    def test_a_team_sign_in_without_a_person_never_runs(self, monkeypatch, team):
        _, principal = team
        result, capture, seen = _run_task(monkeypatch, _config(), principal, None)
        assert result["success"] is False
        assert capture.calls == []
        assert seen == []

    def test_a_personal_sign_in_cannot_be_given_a_person(self, monkeypatch):
        result, capture, seen = _run_task(monkeypatch, _config(oauth_connected_by="ana"), "zoe")
        assert result["success"] is True
        assert {call[0] for call in capture.calls} == {"zoe"}
        [(tool_config, owner)] = seen
        assert owner == "zoe" and "oauth_connected_by" not in tool_config
        assert "connection_id" not in capture.calls[-1][2]


class _Redis:
    def __init__(self):
        self.data = {}

    def transaction(self, callback: Callable, *watched: str, value_from_callable: bool = False) -> object:
        """Run reads immediately, retry on a watched change, then apply queued writes."""
        while True:
            before = {key: self.data.get(key) for key in watched}
            pipe = MagicMock()
            pipe.get.side_effect = self.get
            result = callback(pipe)
            if all(self.data.get(key) == value for key, value in before.items()):
                for call in pipe.setex.call_args_list:
                    self.setex(*call.args)
                for call in pipe.set.call_args_list:
                    self.set(*call.args, **call.kwargs)
                return result if value_from_callable else None

    def setex(self, key, _ttl, value):
        self.data[key] = value.encode() if isinstance(value, str) else value

    def get(self, key):
        return self.data.get(key)

    def set(self, key: str, value: str | bytes, *, keepttl: bool, xx: bool = False) -> None:
        """Keep an existing expiry and enforce the rollback's conditional write."""
        assert keepttl
        if not xx or key in self.data:
            self.data[key] = value.encode() if isinstance(value, str) else value

    def delete(self, key: str) -> None:
        """Discard a pending sign-in."""
        self.data.pop(key, None)


class TestOnlyTheAdminFollowsTheirSignIn:
    def test_another_admin_cannot_cancel_it(self):
        from docsgpt.agents.tools.mcp_tool import MCPOAuthManager

        manager = MCPOAuthManager(_Redis())
        manager.register_task("task-1", "adam")
        assert manager.cancel("task-1", "ana") is False
        assert manager.cancel("task-1", "adam") is True

    def test_the_cancel_route_answers_404_for_someone_elses_sign_in(self, app, pg_conn, team):
        from docsgpt.agents.tools.mcp_tool import MCPOAuthManager
        from docsgpt.api.user.tools.mcp import MCPOAuthCancel

        redis = _Redis()
        MCPOAuthManager(redis).register_task("task-1", "adam")
        with patch("docsgpt.api.user.tools.mcp.get_redis_instance", return_value=redis):
            resp = _call(app, pg_conn, MCPOAuthCancel, "ana", {"task_id": "task-1"}, team[0])
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Where a team's sign-in writes
# ---------------------------------------------------------------------------


def _storage(principal, connected_by=None, connection_id=None):
    from docsgpt.agents.tools.mcp_tool import DBTokenStorage

    return DBTokenStorage(server_url=URL, user_id=principal, connection_id=connection_id, connected_by=connected_by)


def _token():
    from mcp.shared.auth import OAuthToken

    return OAuthToken(access_token="new-at", token_type="Bearer", refresh_token="new-rt", expires_in=3600)


def _client_info():
    from mcp.shared.auth import OAuthClientInformationFull

    return OAuthClientInformationFull(client_id="cid", redirect_uris=["https://app.example/api/mcp_server/callback"])


class TestTeamTokenStorage:
    def test_the_team_row_is_written_once_tokens_arrive_and_names_the_admin(self, pg_conn, team):
        _, principal = team
        storage = _storage(principal, connected_by="adam")
        with _db(pg_conn):
            asyncio.run(storage.set_client_info(_client_info()))
            # An abandoned sign-in leaves nothing behind.
            assert _rows(pg_conn, principal) == []
            asyncio.run(storage.set_tokens(_token()))
        [row] = _rows(pg_conn, principal)
        assert row["connected_by"] == "adam"
        assert row["status"] == "connected"
        assert row["auth_kind"] == "mcp_oauth"
        assert storage.connection_id == str(row["id"])
        secrets = decrypt_json(row["encrypted_credentials"], principal)
        assert secrets["tokens"]["access_token"] == "new-at"
        assert secrets["client_info"]["client_id"] == "cid"

    def test_a_team_sign_in_never_reads_the_stored_one(self, pg_conn, team):
        _, principal = team
        existing = _mcp_row(pg_conn, principal, connected_by="ana")
        storage = _storage(principal, connected_by="adam", connection_id=existing)
        with _db(pg_conn):
            assert asyncio.run(storage.get_tokens()) is None
            assert asyncio.run(storage.get_client_info()) is None

    def test_another_admins_sign_in_takes_a_paused_connection_over_in_place(self, pg_conn, team):
        tid, principal = team
        existing = _mcp_row(pg_conn, principal, connected_by="ana")
        pg_conn.execute(
            text("DELETE FROM team_members WHERE team_id = CAST(:t AS uuid) AND user_id = 'ana'"), {"t": tid},
        )
        storage = _storage(principal, connected_by="adam", connection_id=existing)
        with _db(pg_conn):
            asyncio.run(storage.set_tokens(_token()))
        [row] = _rows(pg_conn, principal)
        assert str(row["id"]) == existing
        assert row["connected_by"] == "adam"
        assert decrypt_json(row["encrypted_credentials"], principal)["tokens"]["access_token"] == "new-at"

    def test_a_sign_in_by_someone_below_admin_is_not_kept(self, pg_conn, team):
        _, principal = team
        existing = _mcp_row(pg_conn, principal, connected_by="ana")
        storage = _storage(principal, connected_by="eddie", connection_id=existing)
        with _db(pg_conn), pytest.raises(service.ConnectionUnavailable):
            asyncio.run(storage.set_tokens(_token()))
        [row] = _rows(pg_conn, principal)
        assert row["connected_by"] == "ana"
        assert decrypt_json(row["encrypted_credentials"], principal)["tokens"]["access_token"] == f"{principal}-at"


class TestUpdateMcpSecrets:
    def test_a_team_row_is_never_made_without_who_signed_in(self, pg_conn, team):
        _, principal = team
        with _db(pg_conn), pytest.raises(service.ConnectionUnavailable):
            service.update_mcp_secrets(principal, SERVER, {"tokens": {"access_token": "x"}})
        assert _rows(pg_conn, principal) == []

    def test_a_person_names_only_a_teams_row(self, pg_conn):
        with _db(pg_conn), pytest.raises(ValueError):
            service.update_mcp_secrets("zoe", SERVER, {"tokens": {"access_token": "x"}}, connected_by="ana")
        assert _rows(pg_conn, "zoe") == []

    def test_a_named_connection_must_be_the_teams_own(self, pg_conn, team):
        _, principal = team
        personal = _mcp_row(pg_conn, "adam")
        with _db(pg_conn), pytest.raises(service.ConnectionUnavailable):
            service.update_mcp_secrets(
                principal, SERVER, {"tokens": {"access_token": "x"}}, connection_id=personal, connected_by="adam",
            )
        assert ConnectorSessionsRepository(pg_conn).get(personal)["connected_by"] is None


# ---------------------------------------------------------------------------
# A team's tool for a custom sign-in server, on each person's own account
# ---------------------------------------------------------------------------


def _post_member(app, conn, user, body, team_id):
    from docsgpt.api.user.tools.routes import CreateMemberTool

    return _call(app, conn, CreateMemberTool, user, body, team_id)


class TestCustomServerMemberTool:
    def test_an_editor_adds_a_custom_server_read_with_their_own_sign_in(self, app, pg_conn, team):
        tid, principal = team
        _mcp_row(pg_conn, principal, connected_by="adam")
        mine = _mcp_row(pg_conn, "eddie")
        actions = [{"name": "search", "description": "Search", "parameters": {}}]
        with patch("docsgpt.connectors.mcp.discover_server_actions", return_value=actions) as discover:
            resp = _post_member(app, pg_conn, "eddie", {"connector_key": "custom_mcp", "server_url": URL}, tid)
        assert resp.status_code == 200, resp.json
        assert discover.call_args.args[0] == "eddie"
        assert str(discover.call_args.args[1]["id"]) == mine
        row = UserToolsRepository(pg_conn).get(resp.json["id"], principal)
        assert row["name"] == "mcp_tool"
        assert row["credential_mode"] == "member"
        assert row["connector_key"] == "custom_mcp"
        assert row["connection_id"] is None
        assert row["config"]["server_url"] == URL and row["config"]["auth_type"] == "oauth"
        assert "access_token" not in str(row["config"])
        assert row["created_by"] == "eddie"

    @pytest.mark.parametrize("hint", ["try_sse_transport", None])
    def test_a_server_that_cannot_connect_passes_its_hint_on(self, app, pg_conn, team, hint):
        from docsgpt.agents.tools.mcp_tool import MCPDiscoveryError

        tid, _ = team
        _mcp_row(pg_conn, "eddie")
        failure = MCPDiscoveryError("secret", hint)
        with patch("docsgpt.connectors.mcp.discover_server_actions", side_effect=failure):
            resp = _post_member(app, pg_conn, "eddie", {"connector_key": "custom_mcp", "server_url": URL}, tid)
        assert resp.status_code == 502
        assert resp.json == {
            "success": False, "message": "Could not read the service's actions", **({"hint": hint} if hint else {}),
        }

    def test_the_teams_sign_in_does_not_count(self, app, pg_conn, team):
        tid, principal = team
        _mcp_row(pg_conn, principal, connected_by="adam")
        with patch("docsgpt.connectors.mcp.discover_server_actions") as discover:
            resp = _post_member(app, pg_conn, "eddie", {"connector_key": "custom_mcp", "server_url": URL}, tid)
        assert resp.status_code == 409
        assert resp.json["error"] == "connect_personal_first"
        assert resp.json["connector_key"] == "custom_mcp"
        discover.assert_not_called()

    def test_a_custom_server_needs_its_address(self, app, pg_conn, team):
        tid, _ = team
        resp = _post_member(app, pg_conn, "eddie", {"connector_key": "custom_mcp"}, tid)
        assert resp.status_code == 400

    def test_a_blocked_address_is_refused(self, app, pg_conn, team):
        tid, _ = team
        resp = _post_member(
            app, pg_conn, "eddie", {"connector_key": "custom_mcp", "server_url": "http://127.0.0.1/mcp"}, tid,
        )
        assert resp.status_code == 400

    def test_a_viewer_cannot_add_one(self, app, pg_conn, team):
        tid, _ = team
        _mcp_row(pg_conn, "vi")
        resp = _post_member(app, pg_conn, "vi", {"connector_key": "custom_mcp", "server_url": URL}, tid)
        assert resp.status_code == 403


class TestMemberToolSignInStatus:
    def test_each_person_sees_their_own_sign_in_for_a_member_tool(self, app, pg_conn, team):
        from docsgpt.api.user.tools.mcp import MCPAuthStatus

        tid, principal = team
        _mcp_row(pg_conn, principal, connected_by="adam")
        _mcp_row(pg_conn, "eddie")
        tool = UserToolsRepository(pg_conn).create(
            principal, "mcp_tool", config=_config(), display_name="Example", actions=[],
            credential_mode="member", connector_key="custom_mcp", created_by="eddie",
        )
        tool_id = str(tool["id"])
        eddie = _call(app, pg_conn, MCPAuthStatus, "eddie", None, tid, method="get")
        vi = _call(app, pg_conn, MCPAuthStatus, "vi", None, tid, method="get")
        assert eddie.json["statuses"][tool_id] == "connected"
        # The team's sign-in is not the Viewer's.
        assert vi.json["statuses"][tool_id] == "needs_auth"

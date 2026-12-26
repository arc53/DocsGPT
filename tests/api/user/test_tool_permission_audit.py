"""Every change of a tool action's permission leaves an audit event.

Anyone with ``edit`` on a tool may switch an action from "Needs approval" to
"Always allow"; the trail says who did it, on which tool and action, from what
to what, and in which workspace. Each route that can write the value is pinned
here: the tool update routes, the connection's permissions map and an MCP
server's re-save.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask
from sqlalchemy import Connection, text

from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
from docsgpt.storage.db.repositories.team_resource_grants import TeamResourceGrantsRepository
from docsgpt.storage.db.repositories.teams import TeamsRepository
from docsgpt.storage.db.repositories.user_tools import UserToolsRepository
from docsgpt.workspaces.context import WORKSPACE_HEADER
from docsgpt.workspaces.principal import principal_id

EVENT = "tool.action_permission_changed"
OWNER = "alice"


@pytest.fixture
def app():
    return Flask(__name__)


@contextmanager
def _patch_db(conn):
    @contextmanager
    def _yield():
        yield conn

    with patch("docsgpt.api.user.tools.routes.db_session", _yield), patch(
        "docsgpt.api.user.tools.routes.db_readonly", _yield
    ), patch("docsgpt.api.user.tools.mcp.db_session", _yield), patch(
        "docsgpt.api.user.tools.mcp.db_readonly", _yield
    ), patch("docsgpt.api.connector.connections.db_session", _yield), patch(
        "docsgpt.api.connector.connections.db_readonly", _yield
    ), patch("docsgpt.workspaces.context.db_readonly", _yield), patch(
        "docsgpt.api.user.tools.routes.validate_url"
    ), patch("docsgpt.api.user.tools.mcp.validate_url"):
        yield


def _call(app, conn, resource_cls, user, *, team=None, method="post", json=None, args=()):
    headers = {WORKSPACE_HEADER: team} if team else {}
    with _patch_db(conn), app.test_request_context("/api/x", method=method.upper(), json=json, headers=headers):
        from flask import request

        request.decoded_token = {"sub": user}
        return getattr(resource_cls(), method)(*args)


def _tool(conn, owner=OWNER, name="read_webpage", actions=None, config=None, connection_id=None):
    return UserToolsRepository(conn).create(
        owner, name, config=config or {}, display_name="Vendor lookup", description="",
        actions=actions if actions is not None else [{"name": "act", "active": True, "require_approval": True}],
        status=True, connection_id=connection_id,
    )


def _share(conn, tool_id, member, level):
    team = TeamsRepository(conn).create("Acme", f"t-{uuid.uuid4().hex[:8]}", OWNER)
    TeamMembersRepository(conn).add_member(str(team["id"]), member)
    TeamResourceGrantsRepository(conn).grant(str(team["id"]), "tool", str(tool_id), OWNER, OWNER, access_level=level)


def _team(conn):
    team = TeamsRepository(conn).create("Ops", f"ops-{uuid.uuid4().hex[:6]}", OWNER)
    tid = str(team["id"])
    members = TeamMembersRepository(conn)
    members.add_member(tid, OWNER, role="team_admin")
    members.add_member(tid, "eddie", role="team_editor")
    return tid, principal_id(tid)


def _events(conn):
    rows = conn.execute(
        text("SELECT actor_id, metadata FROM auth_events WHERE event = :event ORDER BY id"), {"event": EVENT},
    ).fetchall()
    return [(row[0], row[1]) for row in rows]


class TestUpdateToolActions:
    def test_an_editor_switching_approval_off_is_recorded(self, app, pg_conn):
        from docsgpt.api.user.tools.routes import UpdateToolActions

        tool = _tool(pg_conn)
        _share(pg_conn, tool["id"], "ed", "editor")
        body = {"id": str(tool["id"]), "actions": [{"name": "act", "active": True, "require_approval": False}]}
        assert _call(app, pg_conn, UpdateToolActions, "ed", json=body).status_code == 200
        [(actor, detail)] = _events(pg_conn)
        assert actor == "ed"
        assert detail == {
            "tool_id": str(tool["id"]), "tool_type": "read_webpage", "tool_name": "Vendor lookup",
            "action": "act", "from": "ask", "to": "always", "owner_id": OWNER,
        }

    def test_a_save_that_keeps_the_permission_records_nothing(self, app, pg_conn):
        from docsgpt.api.user.tools.routes import UpdateToolActions

        tool = _tool(pg_conn)
        body = {"id": str(tool["id"]), "actions": [{"name": "act", "require_approval": True, "description": "x"}]}
        assert _call(app, pg_conn, UpdateToolActions, OWNER, json=body).status_code == 200
        assert _events(pg_conn) == []

    def test_switching_an_action_off_is_a_permission_change(self, app, pg_conn):
        from docsgpt.api.user.tools.routes import UpdateToolActions

        tool = _tool(pg_conn)
        body = {"id": str(tool["id"]), "actions": [{"name": "act", "active": False}]}
        assert _call(app, pg_conn, UpdateToolActions, OWNER, json=body).status_code == 200
        [(_actor, detail)] = _events(pg_conn)
        assert (detail["from"], detail["to"]) == ("ask", "off")


class TestUpdateTool:
    def test_a_team_editor_switching_approval_off_names_the_team(self, app, pg_conn):
        from docsgpt.api.user.tools.routes import UpdateTool

        tid, principal = _team(pg_conn)
        tool = _tool(pg_conn, owner=principal)
        body = {"id": str(tool["id"]), "actions": [{"name": "act", "require_approval": False}]}
        assert _call(app, pg_conn, UpdateTool, "eddie", team=tid, json=body).status_code == 200
        [(actor, detail)] = _events(pg_conn)
        assert actor == "eddie"
        assert detail["team_id"] == tid
        assert detail["owner_id"] == principal
        assert (detail["action"], detail["from"], detail["to"]) == ("act", "ask", "always")

    def test_an_api_tool_action_changed_in_its_config_is_recorded(self, app, pg_conn):
        from docsgpt.api.user.tools.routes import UpdateTool

        action = {"name": "get_users", "description": "Get users", "url": "https://api.example.com/users",
                  "method": "GET", "active": True, "require_approval": True,
                  "headers": {"type": "object", "properties": {}},
                  "query_params": {"type": "object", "properties": {}},
                  "body": {"type": "object", "properties": {}}}
        tool = _tool(pg_conn, name="api_tool", actions=[], config={"actions": {"get_users": action}})
        config = {"actions": {"get_users": {**action, "require_approval": False}}}
        assert _call(app, pg_conn, UpdateTool, OWNER, json={"id": str(tool["id"]), "config": config}).status_code == 200
        [(_actor, detail)] = _events(pg_conn)
        assert (detail["tool_type"], detail["action"], detail["from"], detail["to"]) == (
            "api_tool", "get_users", "ask", "always",
        )


class TestUpdateToolConfig:
    def test_the_tools_own_approval_switch_is_recorded(self, app, pg_conn):
        from docsgpt.api.user.tools.routes import UpdateToolConfig

        tool = _tool(pg_conn, config={"require_approval": True})
        body = {"id": str(tool["id"]), "config": {"require_approval": False}}
        assert _call(app, pg_conn, UpdateToolConfig, OWNER, json=body).status_code == 200
        [(_actor, detail)] = _events(pg_conn)
        # The switch covers every action of the tool, so no one action is named.
        assert "action" not in detail
        assert (detail["scope"], detail["from"], detail["to"]) == ("tool", "ask", "always")


class TestConnectionPermissions:
    def test_the_permissions_map_records_each_changed_action(self, app, pg_conn):
        from docsgpt.api.connector.connections import ConnectionToolPermissions

        cid = str(pg_conn.execute(text(
            "INSERT INTO connector_sessions (user_id, provider, connector_key, auth_kind, status, account_label) "
            "VALUES (:u, 'telegram', 'telegram', 'api_key', 'connected', :u) RETURNING id"
        ), {"u": OWNER}).scalar())
        tool = _tool(pg_conn, connection_id=cid, actions=[
            {"name": "create_issue", "active": True, "require_approval": True},
            {"name": "list_issues", "active": True, "require_approval": False},
        ])
        body = {"permissions": {"create_issue": "always", "list_issues": "always"}}
        resp = _call(app, pg_conn, ConnectionToolPermissions, OWNER, method="put", json=body,
                     args=(cid, str(tool["id"])))
        assert resp.status_code == 200, resp.json
        [(actor, detail)] = _events(pg_conn)
        assert actor == OWNER
        assert (detail["action"], detail["from"], detail["to"]) == ("create_issue", "ask", "always")


class TestMCPSave:
    def test_completed_sign_in_with_concurrent_edit_resets_writes_only(self, pg_conn: Connection) -> None:
        """A conflict must keep both the concurrent edit and the replacement account's approval barrier."""
        from docsgpt.api.user.tools.mcp import _lock_mcp_for_save
        from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository

        server = "https://mcp.example.com/mcp"
        cid = str(ConnectorSessionsRepository(pg_conn).create(
            OWNER, f"mcp:{server}", connector_key="custom_mcp", auth_kind="mcp_oauth", server_url=server,
            status="connected", encrypted_credentials=None,
        )["id"])
        config = {"server_url": "https://mcp.example.com/mcp", "auth_type": "oauth"}
        tool = _tool(pg_conn, name="mcp_tool", config=config, connection_id=cid, actions=[
            {"name": "submit", "active": True, "access": "write", "require_approval": False},
            {"name": "search", "active": False, "access": "read"},
        ])
        repo = UserToolsRepository(pg_conn)
        tool_id = str(tool["id"])
        previous = repo.get(tool_id, OWNER)
        edited = {**config, "headers": {"X-Workspace": "new"}}
        repo.update(tool_id, OWNER, {"config": edited})
        assert _lock_mcp_for_save(repo, previous, OWNER, conn=pg_conn, actor=OWNER, signed_in=cid) is None
        current = repo.get(tool_id, OWNER)
        assert current["config"] == edited
        assert current["actions"][0]["require_approval"] is True
        assert current["actions"][1]["active"] is False
        assert [(actor, meta["action"]) for actor, meta in _events(pg_conn)] == [(OWNER, "submit")]

    @pytest.mark.parametrize("duplicate_update", [True, False])
    def test_resave_uses_the_permission_set_during_discovery(
        self, app: Flask, pg_conn: Connection, duplicate_update: bool,
    ) -> None:
        """A permission edit while discovery runs must survive both update paths without a spurious audit event."""
        from docsgpt.api.user.tools.mcp import MCPServerSave

        config = {"server_url": "https://mcp.example.com/mcp", "auth_type": "none", "transport_type": "http"}
        action = {"name": "submit", "active": True, "access": "write", "require_approval": False}
        tool = _tool(pg_conn, name="mcp_tool", config=config, actions=[action])
        tool_id = str(tool["id"])
        repo = UserToolsRepository(pg_conn)
        fake = MagicMock()
        fake.discover_tools.side_effect = lambda: repo.update(
            tool_id, OWNER, {"actions": [{**action, "require_approval": True}]},
        )
        fake.get_actions_metadata.return_value = [{"name": "submit"}]
        body = {"displayName": "Tracker", "config": config}
        body["id"] = tool_id
        if duplicate_update:
            body["on_duplicate"] = "update"
        with patch("docsgpt.api.user.tools.mcp.MCPTool", return_value=fake):
            resp = _call(app, pg_conn, MCPServerSave, OWNER, json=body)
        assert resp.status_code == 200, resp.json
        assert resp.json["id"] == tool_id
        assert repo.get(tool_id, OWNER)["actions"][0]["require_approval"] is True
        assert not _events(pg_conn)

    def test_duplicate_update_rechecks_selected_configuration(self, app: Flask, pg_conn: Connection) -> None:
        """A concurrent configuration edit must survive an explicit duplicate update."""
        from docsgpt.api.user.tools.mcp import MCPServerSave

        config = {"server_url": "https://mcp.example.com/mcp", "auth_type": "none", "transport_type": "http"}
        _tool(pg_conn, name="mcp_tool", config={**config, "server_url": "https://other.example.com/mcp"})
        tool = _tool(pg_conn, name="mcp_tool", config=config)
        repo = UserToolsRepository(pg_conn)
        edited = {**config, "timeout": 90}
        fake = MagicMock()
        fake.discover_tools.side_effect = lambda: repo.update(str(tool["id"]), OWNER, {"config": edited})
        fake.get_actions_metadata.return_value = [{"name": "search"}]
        with patch("docsgpt.api.user.tools.mcp.MCPTool", return_value=fake):
            resp = _call(app, pg_conn, MCPServerSave, OWNER, json={
                "id": str(tool["id"]), "on_duplicate": "update", "displayName": "Tracker", "config": config,
            })
        assert resp.status_code == 409
        assert repo.get(str(tool["id"]), OWNER)["config"] == edited
        assert len([t for t in repo.list_for_user(OWNER) if t["name"] == "mcp_tool"]) == 2

    def test_resave_only_records_actual_changes(self, app: Flask, pg_conn: Connection) -> None:
        """A retained prompt is silent while an action becoming a write gets an audit event."""
        from docsgpt.api.user.tools.mcp import MCPServerSave
        from docsgpt.security.encryption import encrypt_credentials

        config = {"server_url": "https://mcp.example.com/mcp", "auth_type": "bearer", "transport_type": "http",
                  "encrypted_credentials": encrypt_credentials({"bearer_token": "tok"}, OWNER)}
        # A read the owner chose to approve; discovery's default for it is "Always allow".
        tool = _tool(pg_conn, name="mcp_tool", config=config,
                     actions=[
                         {"name": "get_issue", "active": True, "require_approval": True},
                         {"name": "list_items", "active": True, "access": "read"},
                     ])
        fake = MagicMock()
        fake.get_actions_metadata.return_value = [
            {"name": "get_issue"}, {"name": "list_items", "annotations": {"readOnlyHint": False}},
        ]
        body = {"id": str(tool["id"]), "displayName": "Tracker",
                "config": {"server_url": "https://mcp.example.com/mcp", "auth_type": "bearer",
                           "transport_type": "http"}}
        with patch("docsgpt.api.user.tools.mcp.MCPTool", return_value=fake):
            resp = _call(app, pg_conn, MCPServerSave, OWNER, json=body)
        assert resp.status_code == 200, resp.json
        [(actor, detail)] = _events(pg_conn)
        assert actor == OWNER
        assert (detail["action"], detail["from"], detail["to"]) == ("list_items", "always", "ask")


def test_the_event_is_filed_under_safety():
    from docsgpt.audit_events import category_for

    assert category_for(EVENT) == "safety"

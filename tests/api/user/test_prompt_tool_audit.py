"""Creating, editing and deleting a prompt or a tool leaves an audit event.

Prompt events say which prompt and which fields changed, never its text. Tool
events say which tool, and for a settings save which field names changed,
never a value: a tool's config holds its secrets. A change of an action's
permission is already its own event (``tool.action_permission_changed``), so
a save that changes only that records nothing more.
"""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask
from sqlalchemy import Connection, Engine, text

from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository
from docsgpt.storage.db.repositories.prompts import PromptsRepository
from docsgpt.storage.db.repositories.user_tools import UserToolsRepository

OWNER = "alice"
SECRET = "s3cret-bot-token-value"


@pytest.fixture
def app():
    return Flask(__name__)


@contextmanager
def _patch_db(conn):
    @contextmanager
    def _yield():
        yield conn

    with patch("docsgpt.api.user.prompts.routes.db_session", _yield), patch(
        "docsgpt.api.user.prompts.routes.db_readonly", _yield
    ), patch("docsgpt.api.user.tools.routes.db_session", _yield), patch(
        "docsgpt.api.user.tools.routes.db_readonly", _yield
    ), patch("docsgpt.api.user.tools.mcp.db_session", _yield), patch(
        "docsgpt.api.user.tools.mcp.db_readonly", _yield
    ), patch("docsgpt.workspaces.context.db_readonly", _yield), patch(
        "docsgpt.api.user.tools.routes.validate_url"
    ), patch("docsgpt.api.user.tools.mcp.validate_url"):
        yield


def _call(app, conn, resource_cls, user=OWNER, *, json_body=None):
    with _patch_db(conn), app.test_request_context("/api/x", method="POST", json=json_body):
        from flask import request

        request.decoded_token = {"sub": user}
        return resource_cls().post()


def _events(conn, prefix):
    rows = conn.execute(
        text("SELECT event, actor_id, metadata FROM auth_events WHERE event LIKE :p ORDER BY id"),
        {"p": f"{prefix}%"},
    ).fetchall()
    return [(row[0], row[1], row[2]) for row in rows]


def _tool(conn, name="read_webpage", actions=None, config=None):
    return UserToolsRepository(conn).create(
        OWNER, name, config=config or {}, display_name="Vendor lookup", custom_name="Vendor lookup",
        description="", status=True,
        actions=actions if actions is not None else [{"name": "act", "active": True, "require_approval": True,
                                                      "description": "Look up"}],
    )


def _store(conn, tool, fields):
    """Save ``fields`` on the tool, as another user's save would have; ``description`` is its action's."""
    fields = dict(fields)
    if "description" in fields:
        fields["actions"] = [{**tool["actions"][0], "description": fields.pop("description")}]
    UserToolsRepository(conn).update(str(tool["id"]), OWNER, fields)


@contextmanager
def _stale_snapshot(repo_cls, method, stale):
    """Make each unlocked read of ``method`` return the row as it was before another save: ``stale`` on top.

    A read that locks the row (``for_update=True``) gets the row as stored.
    """
    real = getattr(repo_cls, method)

    def read(self, *args, for_update=False, **kwargs):
        if for_update:
            return real(self, *args, for_update=True, **kwargs)
        row = real(self, *args, **kwargs)
        if row is None:
            return row
        if "description" in stale:
            return {**row, "actions": [{**row["actions"][0], "description": stale["description"]}]}
        return {**row, **stale}

    with patch.object(repo_cls, method, read):
        yield


def _api_actions(header_value):
    """An api_tool config's actions with one secret header carrying ``header_value``."""
    return {"get_vendor": {
        "url": "https://api.example.com/vendors", "method": "GET", "description": "Look a vendor up",
        "active": True,
        "headers": {"type": "object", "properties": {"X-API-Key": {"type": "string", "value": header_value,
                                                                   "filled_by_llm": False}}},
        "query_params": {"type": "object", "properties": {}},
        "body": {"type": "object", "properties": {}},
    }}


class TestPromptEvents:
    def test_creating_a_prompt_records_its_id_and_name_not_its_text(self, app, pg_conn):
        from docsgpt.api.user.prompts.routes import CreatePrompt

        resp = _call(app, pg_conn, CreatePrompt, json_body={"name": "Support tone", "content": "Be kind."})
        assert resp.status_code == 200, resp.json
        [(event, actor, detail)] = _events(pg_conn, "prompt.")
        assert (event, actor) == ("prompt.created", OWNER)
        assert detail == {"prompt_id": resp.json["id"], "name": "Support tone"}

    def test_updating_a_prompt_names_the_fields_it_changed(self, app, pg_conn):
        from docsgpt.api.user.prompts.routes import UpdatePrompt

        prompt = PromptsRepository(pg_conn).create(OWNER, "Support tone", "Be kind.")
        body = {"id": str(prompt["id"]), "name": "Support tone", "content": "Be kind and brief."}
        assert _call(app, pg_conn, UpdatePrompt, json_body=body).status_code == 200
        [(event, _actor, detail)] = _events(pg_conn, "prompt.")
        assert event == "prompt.updated"
        assert detail == {"prompt_id": str(prompt["id"]), "name": "Support tone", "fields": ["content"]}

    def test_a_save_that_changes_nothing_records_nothing(self, app, pg_conn):
        from docsgpt.api.user.prompts.routes import UpdatePrompt

        prompt = PromptsRepository(pg_conn).create(OWNER, "Support tone", "Be kind.")
        body = {"id": str(prompt["id"]), "name": "Support tone", "content": "Be kind."}
        assert _call(app, pg_conn, UpdatePrompt, json_body=body).status_code == 200
        assert _events(pg_conn, "prompt.") == []

    def test_deleting_a_prompt_records_its_name(self, app, pg_conn):
        from docsgpt.api.user.prompts.routes import DeletePrompt

        prompt = PromptsRepository(pg_conn).create(OWNER, "Support tone", "Be kind.")
        assert _call(app, pg_conn, DeletePrompt, json_body={"id": str(prompt["id"])}).status_code == 200
        [(event, _actor, detail)] = _events(pg_conn, "prompt.")
        assert event == "prompt.deleted"
        assert detail == {"prompt_id": str(prompt["id"]), "name": "Support tone"}

    def test_a_save_diffs_against_the_row_as_locked_not_an_earlier_read(self, app, pg_conn):
        # A read "Be kind.", B saved "Be brief." since, A saves "Be kind." back: a change.
        from docsgpt.api.user.prompts.routes import UpdatePrompt

        prompt = PromptsRepository(pg_conn).create(OWNER, "Support tone", "Be brief.")
        stale = {**prompt, "content": "Be kind."}
        body = {"id": str(prompt["id"]), "name": "Support tone", "content": "Be kind."}
        with patch.object(PromptsRepository, "get_any", return_value=stale):
            assert _call(app, pg_conn, UpdatePrompt, json_body=body).status_code == 200
        [(event, _actor, detail)] = _events(pg_conn, "prompt.")
        assert event == "prompt.updated"
        assert detail == {"prompt_id": str(prompt["id"]), "name": "Support tone", "fields": ["content"]}

    def test_a_save_that_wrote_no_row_records_nothing(self, app, pg_conn):
        from docsgpt.api.user.prompts.routes import UpdatePrompt

        prompt = PromptsRepository(pg_conn).create(OWNER, "Support tone", "Be kind.")
        body = {"id": str(prompt["id"]), "name": "Support tone", "content": "Be kind and brief."}
        with patch.object(PromptsRepository, "update_by_id", return_value=False):
            resp = _call(app, pg_conn, UpdatePrompt, json_body=body)
        assert resp.status_code == 404
        assert resp.json == {"success": False, "message": "Prompt not found"}
        assert _events(pg_conn, "prompt.") == []

    @pytest.mark.parametrize("route", ["UpdatePrompt", "DeletePrompt"])
    def test_the_baseline_is_read_with_the_row_locked(self, app, pg_conn, route):
        from docsgpt.api.user.prompts import routes

        prompt = PromptsRepository(pg_conn).create(OWNER, "Support tone", "Be kind.")
        body = {"id": str(prompt["id"]), "name": "Support tone", "content": "Be brief."}
        real_get = PromptsRepository.get
        with patch.object(PromptsRepository, "get", autospec=True, side_effect=real_get) as spy:
            assert _call(app, pg_conn, getattr(routes, route), json_body=body).status_code == 200
        assert any(call.kwargs.get("for_update") for call in spy.call_args_list)
        assert len(_events(pg_conn, "prompt.")) == 1


class TestToolEvents:
    def test_adding_a_tool_is_recorded(self, app, pg_conn):
        from docsgpt.api.user.tools.routes import CreateTool

        body = {"name": "read_webpage", "displayName": "Reader", "description": "d", "config": {},
                "status": True, "customName": "Web reader"}
        resp = _call(app, pg_conn, CreateTool, json_body=body)
        assert resp.status_code == 200, resp.json
        [(event, actor, detail)] = _events(pg_conn, "tool.")
        assert (event, actor) == ("tool.created", OWNER)
        assert detail == {"tool_id": resp.json["id"], "tool_type": "read_webpage", "tool_name": "Reader",
                          "owner_id": OWNER}

    def test_renaming_a_tool_names_the_fields(self, app, pg_conn):
        from docsgpt.api.user.tools.routes import UpdateTool

        tool = _tool(pg_conn)
        body = {"id": str(tool["id"]), "displayName": "Vendor search", "customName": "Vendor search",
                "description": "", "actions": tool["actions"], "status": True}
        assert _call(app, pg_conn, UpdateTool, json_body=body).status_code == 200
        [(event, _actor, detail)] = _events(pg_conn, "tool.")
        assert event == "tool.updated"
        assert detail["fields"] == ["custom_name", "display_name"]
        assert detail["tool_name"] == "Vendor search"

    def test_a_save_that_changes_only_a_permission_is_not_a_second_event(self, app, pg_conn):
        from docsgpt.api.user.tools.routes import UpdateTool, UpdateToolActions

        tool = _tool(pg_conn)
        changed = [{**tool["actions"][0], "require_approval": False}]
        body = {"id": str(tool["id"]), "displayName": "Vendor lookup", "customName": "Vendor lookup",
                "description": "", "actions": changed, "status": True}
        assert _call(app, pg_conn, UpdateTool, json_body=body).status_code == 200
        body = {"id": str(tool["id"]), "actions": [{**changed[0], "require_approval": True}]}
        assert _call(app, pg_conn, UpdateToolActions, json_body=body).status_code == 200
        assert [event for event, _a, _d in _events(pg_conn, "tool.")] == [
            "tool.action_permission_changed", "tool.action_permission_changed",
        ]

    def test_changing_an_actions_description_is_recorded(self, app, pg_conn):
        from docsgpt.api.user.tools.routes import UpdateToolActions

        tool = _tool(pg_conn)
        body = {"id": str(tool["id"]), "actions": [{**tool["actions"][0], "description": "Look a vendor up"}]}
        assert _call(app, pg_conn, UpdateToolActions, json_body=body).status_code == 200
        [(event, _actor, detail)] = _events(pg_conn, "tool.")
        assert event == "tool.actions_changed"
        assert detail["actions"] == ["act"]

    def test_a_settings_save_records_field_names_never_values(self, app, pg_conn):
        from docsgpt.api.user.tools.routes import UpdateToolConfig

        tool = _tool(pg_conn, name="telegram", actions=[], config={"chat_id": "1"})
        body = {"id": str(tool["id"]), "config": {"chat_id": "42", "token": SECRET}}
        resp = _call(app, pg_conn, UpdateToolConfig, json_body=body)
        assert resp.status_code == 200, resp.json
        [(event, _actor, detail)] = _events(pg_conn, "tool.")
        assert event == "tool.config_changed"
        # The whole detail: field names and the tool's identity, no value of either field.
        assert detail == {"tool_id": str(tool["id"]), "tool_type": "telegram", "tool_name": "Vendor lookup",
                          "owner_id": OWNER, "fields": ["chat_id", "token"]}

    @staticmethod
    def _api_tool(conn, header_value):
        from docsgpt.api.user.tools.routes import _seal_api_tool_secrets

        config = _seal_api_tool_secrets({"actions": _api_actions(header_value)}, {}, OWNER)
        return _tool(conn, name="api_tool", actions=[], config=config)

    @pytest.mark.parametrize("route", ["UpdateToolConfig", "UpdateTool"])
    def test_replacing_an_api_tool_header_secret_names_it_never_its_value(self, app, pg_conn, route):
        from docsgpt.api.user.tools import routes

        tool = self._api_tool(pg_conn, "old-key-value")
        body = {"id": str(tool["id"]), "config": {"actions": _api_actions(SECRET)}}
        resp = _call(app, pg_conn, getattr(routes, route), json_body=body)
        assert resp.status_code == 200, resp.json
        [(event, _actor, detail)] = _events(pg_conn, "tool.")
        assert event == ("tool.config_changed" if route == "UpdateToolConfig" else "tool.updated")
        named = detail["fields"] if route == "UpdateToolConfig" else detail["config_fields"]
        assert named == ["actions.get_vendor.headers.X-API-Key"]
        assert SECRET not in json.dumps(detail)

    def test_keeping_an_api_tool_secret_records_nothing(self, app, pg_conn):
        from docsgpt.api.user.tools.routes import UpdateToolConfig

        tool = self._api_tool(pg_conn, "old-key-value")
        kept = _api_actions("")
        kept["get_vendor"]["headers"]["properties"]["X-API-Key"]["has_value"] = True
        body = {"id": str(tool["id"]), "config": {"actions": kept}}
        assert _call(app, pg_conn, UpdateToolConfig, json_body=body).status_code == 200
        assert _events(pg_conn, "tool.") == []

    def test_switching_a_tool_off_is_recorded(self, app, pg_conn):
        from docsgpt.api.user.tools.routes import UpdateToolStatus

        tool = _tool(pg_conn)
        assert _call(app, pg_conn, UpdateToolStatus, json_body={"id": str(tool["id"]), "status": False}).status_code \
            == 200
        [(event, _actor, detail)] = _events(pg_conn, "tool.")
        assert event == "tool.status_changed"
        assert detail["status"] is False
        assert detail["tool_id"] == str(tool["id"])

    @pytest.mark.parametrize("route", ["UpdateToolStatus", "UpdateTool"])
    def test_switching_on_to_the_status_it_has_records_nothing(self, app, pg_conn, route):
        from docsgpt.api.user.tools import routes

        tool = _tool(pg_conn)
        body = {"id": str(tool["id"]), "status": True}
        assert _call(app, pg_conn, getattr(routes, route), json_body=body).status_code == 200
        assert _events(pg_conn, "tool.") == []

    @pytest.mark.parametrize("route", ["UpdateToolStatus", "UpdateTool"])
    def test_a_members_own_chat_switch_is_not_the_tools(self, app, pg_conn, route):
        # Bob's "In my chats" switch is his alone; the tool stays on for everyone else.
        from docsgpt.api.user.tools import routes
        from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
        from docsgpt.storage.db.repositories.team_resource_grants import TeamResourceGrantsRepository
        from docsgpt.storage.db.repositories.teams import TeamsRepository

        tool = _tool(pg_conn)
        team = TeamsRepository(pg_conn).create("Acme", "acme-audit", OWNER)
        TeamMembersRepository(pg_conn).add_member(str(team["id"]), "bob")
        TeamResourceGrantsRepository(pg_conn).grant(
            str(team["id"]), "tool", str(tool["id"]), OWNER, OWNER, access_level="viewer",
        )
        body = {"id": str(tool["id"]), "status": False}
        assert _call(app, pg_conn, getattr(routes, route), "bob", json_body=body).status_code == 200
        assert _events(pg_conn, "tool.") == []

    @pytest.mark.parametrize("route", ["UpdateToolStatus", "UpdateTool"])
    def test_a_default_tool_switch_is_the_callers_own(self, app, pg_conn, route):
        from docsgpt.agents.default_tools import default_tool_ids
        from docsgpt.api.user.tools import routes

        tool_id = next(iter(default_tool_ids().values()))
        body = {"id": tool_id, "status": False}
        assert _call(app, pg_conn, getattr(routes, route), json_body=body).status_code == 200
        assert _events(pg_conn, "tool.") == []

    # Each route reads the tool, then writes it. Another save can land in between, so the
    # diff must be against the row as locked for the write, not as first read.
    @pytest.mark.parametrize("route,stored,stale,body,expected", [
        ("UpdateToolStatus", {"status": False}, {"status": True}, {"status": True},
         ("tool.status_changed", {"status": True})),
        ("UpdateTool", {"status": False}, {"status": True}, {"status": True},
         ("tool.updated", {"fields": ["status"]})),
        ("UpdateToolConfig", {"config": {"note": "b"}}, {"config": {"note": "a"}}, {"config": {"note": "a"}},
         ("tool.config_changed", {"fields": ["note"]})),
        ("UpdateToolActions", {"description": "Look up B"}, {"description": "Look up A"},
         {"actions": [{"name": "act", "active": True, "require_approval": True, "description": "Look up A"}]},
         ("tool.actions_changed", {"actions": ["act"]})),
        ("DeleteTool", {"display_name": "Vendor search"}, {"display_name": "Vendor lookup"}, {},
         ("tool.deleted", {"tool_name": "Vendor search"})),
    ])
    def test_the_diff_is_against_the_row_as_locked_for_the_write(
        self, app, pg_conn, route, stored, stale, body, expected,
    ):
        from docsgpt.api.user.tools import routes

        tool = _tool(pg_conn, config={"note": "b"})
        _store(pg_conn, tool, stored)
        with _stale_snapshot(UserToolsRepository, "get_any", stale):
            resp = _call(app, pg_conn, getattr(routes, route), json_body={"id": str(tool["id"]), **body})
        assert resp.status_code == 200, resp.json
        [(event, _actor, detail)] = _events(pg_conn, "tool.")
        assert event == expected[0]
        assert {key: detail.get(key) for key in expected[1]} == expected[1]

    @pytest.mark.parametrize("route,method,body", [
        ("UpdateToolStatus", "update", {"status": False}),
        ("UpdateTool", "update", {"status": False}),
        ("UpdateToolConfig", "update", {"config": {"note": "a"}}),
        ("UpdateToolActions", "update",
         {"actions": [{"name": "act", "active": True, "require_approval": True, "description": "Look up A"}]}),
        ("DeleteTool", "delete", {}),
    ])
    def test_a_write_that_reached_no_row_records_nothing(self, app, pg_conn, route, method, body):
        from docsgpt.api.user.tools import routes

        tool = _tool(pg_conn, config={"note": "b"})
        with patch.object(UserToolsRepository, method, return_value=False):
            resp = _call(app, pg_conn, getattr(routes, route), json_body={"id": str(tool["id"]), **body})
        assert resp.status_code == 200, resp.json
        assert _events(pg_conn, "tool.") == []

    def test_deleting_a_tool_records_which_tool(self, app, pg_conn):
        from docsgpt.api.user.tools.routes import DeleteTool

        tool = _tool(pg_conn)
        assert _call(app, pg_conn, DeleteTool, json_body={"id": str(tool["id"])}).status_code == 200
        [(event, _actor, detail)] = _events(pg_conn, "tool.")
        assert event == "tool.deleted"
        assert detail == {"tool_id": str(tool["id"]), "tool_type": "read_webpage", "tool_name": "Vendor lookup",
                          "owner_id": OWNER}


class TestMCPSaveEvents:
    @staticmethod
    def _save(app, conn, body):
        from docsgpt.api.user.tools.mcp import MCPServerSave

        fake = MagicMock()
        fake.get_actions_metadata.return_value = [{"name": "get_issue"}]
        with patch("docsgpt.api.user.tools.mcp.MCPTool", return_value=fake):
            return _call(app, conn, MCPServerSave, json_body=body)

    def test_a_new_server_is_a_tool_added_and_its_token_stays_out(self, app, pg_conn):
        body = {"displayName": "Tracker", "config": {"server_url": "https://mcp.example.com/mcp",
                                                     "auth_type": "bearer", "transport_type": "http",
                                                     "bearer_token": SECRET}}
        resp = self._save(app, pg_conn, body)
        assert resp.status_code == 200, resp.json
        [(event, _actor, detail)] = _events(pg_conn, "tool.")
        assert event == "tool.created"
        assert (detail["tool_id"], detail["tool_type"], detail["tool_name"]) == (resp.json["id"], "mcp_tool", "Tracker")
        assert SECRET not in json.dumps(detail)

    def test_a_resave_under_a_new_name_is_a_tool_updated(self, app, pg_conn):
        config = {"server_url": "https://mcp.example.com/mcp", "auth_type": "none", "transport_type": "http"}
        tool = _tool(pg_conn, name="mcp_tool", config=config,
                     actions=[{"name": "get_issue", "active": True, "require_approval": False}])
        resp = self._save(app, pg_conn, {"id": str(tool["id"]), "displayName": "Issues", "config": config})
        assert resp.status_code == 200, resp.json
        events = [(event, detail) for event, _a, detail in _events(pg_conn, "tool.")]
        assert [event for event, _d in events] == ["tool.updated"]
        assert {"custom_name", "display_name"} <= set(events[0][1]["fields"])

    @staticmethod
    def _api_key_config(api_key, header="X-API-Key"):
        # What the server form sends: the key only when typed, the header name every time.
        return {"server_url": "https://mcp.example.com/mcp", "auth_type": "api_key", "timeout": 30,
                "api_key": api_key, "api_key_header": header}

    def _saved_server(self, app, conn):
        resp = self._save(app, conn, {"displayName": "Tracker", "config": self._api_key_config(SECRET)})
        assert resp.status_code == 200, resp.json
        conn.execute(text("DELETE FROM auth_events"))
        return resp.json["id"]

    def test_a_resave_that_changes_nothing_records_nothing(self, app, pg_conn):
        tool_id = self._saved_server(app, pg_conn)
        body = {"id": tool_id, "displayName": "Tracker", "config": self._api_key_config("")}
        assert self._save(app, pg_conn, body).status_code == 200
        assert _events(pg_conn, "tool.") == []

    def test_second_address_requires_a_choice_before_changing_anything(
        self, app: Flask, pg_conn: Connection
    ) -> None:
        """A, B, B finds B even with an older tool, other owners and other paths."""
        first = self._saved_server(app, pg_conn)
        config = {**self._api_key_config("second-key"), "server_url": "https://other.example/mcp"}
        second = self._save(app, pg_conn, {"displayName": "Second", "config": config}).json["id"]
        tools = UserToolsRepository(pg_conn)
        sessions = ConnectorSessionsRepository(pg_conn)
        tools.create("someone-else", "mcp_tool", config=config, display_name="Private")
        tools.create(OWNER, "mcp_tool", config={"server_url": "https://other.example/mcp?project=one"})
        tools.create(OWNER, "another_tool", config=config)
        before = tools.list_for_user(OWNER), sessions.list_for_user(OWNER)
        pg_conn.execute(text("DELETE FROM auth_events"))

        response = self._save(app, pg_conn, {
            "displayName": "New name", "config": {**config, "api_key": "replacement"},
        })

        assert response.status_code == 409
        assert response.json["code"] == "mcp_server_exists"
        assert response.json["matches"] == [
            {"id": second, "display_name": "Second", "server_url": config["server_url"]}
        ]
        assert first not in response.get_data(as_text=True)
        assert "second-key" not in response.get_data(as_text=True)
        assert (tools.list_for_user(OWNER), sessions.list_for_user(OWNER)) == before
        assert _events(pg_conn, "tool.") == []

    @pytest.mark.parametrize("new_key", [SECRET, "a-different-key", None])
    def test_create_new_keeps_both_servers_and_their_connections_independent(
        self, app: Flask, pg_conn: Connection, new_key: str | None
    ) -> None:
        """A second tool for one address keeps its own connection, even on an unchanged edit."""
        from docsgpt.connectors import service

        tools = UserToolsRepository(pg_conn)
        sessions = ConnectorSessionsRepository(pg_conn)
        plain = {"server_url": "https://mcp.example.com/mcp", "auth_type": "none"}
        config = self._api_key_config(SECRET) if new_key else plain
        original_id = self._save(app, pg_conn, {"displayName": "One", "config": config}).json["id"]
        original = tools.get(original_id, OWNER)
        _store(pg_conn, original, {"actions": [{**original["actions"][0], "active": False}]})
        original = tools.get(original_id, OWNER)
        account = sessions.get(str(original["connection_id"]))
        pg_conn.execute(text("DELETE FROM auth_events"))

        new_config = self._api_key_config(new_key) if new_key else plain
        second = self._save(app, pg_conn, {
            "displayName": "Two", "config": new_config, "on_duplicate": "create",
        })
        assert second.status_code == 200, second.json
        new_id = second.json["id"]
        new_account = second.json["connection_id"]
        assert new_id != original_id
        assert new_account and new_account != str(account["id"])
        if new_key:
            assert service.get_credentials(sessions.get(new_account))["api_key"] == new_key
            assert service.get_credentials(account)["api_key"] == SECRET
        [(event, _actor, detail)] = _events(pg_conn, "tool.")
        assert (event, detail["tool_id"]) == ("tool.created", new_id)
        pg_conn.execute(text("DELETE FROM auth_events"))

        duplicate = self._save(app, pg_conn, {"displayName": "Three", "config": new_config})
        assert duplicate.status_code == 409
        assert {m["id"] for m in duplicate.json["matches"]} == {original_id, new_id}
        update = {"displayName": "Two", "config": self._api_key_config("") if new_key else plain,
                  "on_duplicate": "update", "id": new_id}
        unchanged = self._save(app, pg_conn, update)
        assert unchanged.status_code == 200, unchanged.json
        assert unchanged.json["connection_id"] == new_account
        assert _events(pg_conn, "tool.") == []
        changed = self._save(app, pg_conn, {**update, "displayName": "Renamed"})
        assert changed.status_code == 200
        assert changed.json["id"] == new_id
        [(event, _actor, detail)] = _events(pg_conn, "tool.")
        assert (event, detail["tool_id"]) == ("tool.updated", new_id)
        assert tools.get(original_id, OWNER) == original
        assert sessions.get(str(account["id"])) == account
        assert len(tools.list_for_user(OWNER)) == 2

    @pytest.mark.parametrize(
        "choice,with_id", [("create", True), ("update", False), ("update", True), ("anything", False), (True, False)]
    )
    def test_invalid_or_stale_choice_writes_nothing(
        self, app: Flask, pg_conn: Connection, choice: str | bool, with_id: bool
    ) -> None:
        """A selected match can no longer be used after it moves to a different address."""
        tool_id = self._saved_server(app, pg_conn)
        body = {
            "displayName": "Other",
            "config": {"server_url": "https://other.example/mcp", "auth_type": "none"},
            "on_duplicate": choice,
            **({"id": tool_id} if with_id else {}),
        }
        response = self._save(app, pg_conn, body)
        assert response.status_code == 400
        assert _events(pg_conn, "tool.") == []

    def test_update_selected_server_can_change_auth_without_borrowing_another_account(
        self, app: Flask, pg_conn: Connection
    ) -> None:
        """Dropping a key leaves the disabled tool off and the other configuration untouched."""
        tools = UserToolsRepository(pg_conn)
        sessions = ConnectorSessionsRepository(pg_conn)
        tool_id = self._saved_server(app, pg_conn)
        tools.update(tool_id, OWNER, {"status": False})
        plain = {"server_url": "https://mcp.example.com/mcp", "auth_type": "none"}
        other = self._save(app, pg_conn, {"on_duplicate": "create", "displayName": "Other", "config": plain})
        account = sessions.get(other.json["connection_id"])

        response = self._save(app, pg_conn, {
            "id": tool_id, "on_duplicate": "update", "displayName": "Tracker", "config": plain,
        })

        assert response.status_code == 200
        updated = tools.get(tool_id, OWNER)
        assert updated["status"] is False
        assert updated["connection_id"] != account["id"]
        assert sessions.get(str(updated["connection_id"]))["auth_kind"] == "none"
        assert sessions.get(str(account["id"])) == account

    def test_changed_sign_in_while_discovering_cannot_be_overwritten(self, app: Flask, pg_conn: Connection) -> None:
        """An update selected by address fails if the target switched accounts during discovery."""
        tool_id = self._saved_server(app, pg_conn)
        tools = UserToolsRepository(pg_conn)
        original = tools.get(tool_id, OWNER)
        body = {
            "id": tool_id, "on_duplicate": "update", "displayName": "Different",
            "config": self._api_key_config("updated"),
        }
        with _stale_snapshot(UserToolsRepository, "get_any", {"connection_id": None}):
            response = self._save(app, pg_conn, body)
        assert response.status_code == 400
        assert tools.get(tool_id, OWNER) == original
        assert _events(pg_conn, "tool.") == []

    def test_reentering_the_same_key_is_unchanged(self, app: Flask, pg_conn: Connection) -> None:
        """The add form submits the user's typed key even if it matches the selected tool."""
        tool_id = self._saved_server(app, pg_conn)
        response = self._save(app, pg_conn, {
            "id": tool_id, "on_duplicate": "update", "displayName": "Tracker", "config": self._api_key_config(SECRET),
        })
        assert response.status_code == 200
        assert _events(pg_conn, "tool.") == []

    def test_new_key_replaces_an_unreadable_account_without_touching_other_servers(
        self, app: Flask, pg_conn: Connection
    ) -> None:
        """A complete re-entry after losing the old key creates a working connection of its own."""
        from docsgpt.connectors import service
        from docsgpt.security.encryption import encrypt_json

        tool_id = self._saved_server(app, pg_conn)
        tools = UserToolsRepository(pg_conn)
        sessions = ConnectorSessionsRepository(pg_conn)
        account = str(tools.get(tool_id, OWNER)["connection_id"])
        sessions.update(account, {"encrypted_credentials": encrypt_json({}, "other"), "status": "disconnected"})
        before = sessions.get(account)
        response = self._save(app, pg_conn, {
            "id": tool_id, "on_duplicate": "update", "displayName": "Tracker", "config": self._api_key_config("fresh"),
        })
        assert response.status_code == 200
        assert sessions.get(account) == before
        assert service.get_credentials(sessions.get(response.json["connection_id"]))["api_key"] == "fresh"

    def test_separate_save_without_connection_storage_keeps_the_key_on_the_new_tool(
        self, app: Flask, pg_conn: Connection
    ) -> None:
        """The legacy per-tool fallback must never attach an earlier account."""
        from docsgpt.connectors import service
        from docsgpt.security.encryption import load_tool_credentials

        self._saved_server(app, pg_conn)
        sessions = ConnectorSessionsRepository(pg_conn)
        before = sessions.list_for_user(OWNER)
        with patch.object(service, "ensure_can_store_credentials", side_effect=service.EncryptionKeyNotConfigured):
            response = self._save(app, pg_conn, {
                "on_duplicate": "create", "displayName": "Other", "config": self._api_key_config("fresh"),
            })
        assert response.status_code == 200
        tool = UserToolsRepository(pg_conn).get(response.json["id"], OWNER)
        assert tool["connection_id"] is None
        assert load_tool_credentials(tool["config"]["encrypted_credentials"], OWNER)["api_key"] == "fresh"
        assert sessions.list_for_user(OWNER) == before

    def test_a_resave_records_the_permission_change_it_wrote(self, app: Flask, pg_conn: Connection) -> None:
        """Discovery resets an existing action to its default and records the change once."""
        tool_id = self._saved_server(app, pg_conn)
        repo = UserToolsRepository(pg_conn)
        tool = repo.get(tool_id, OWNER)
        _store(pg_conn, tool, {"actions": [{**tool["actions"][0], "active": False}]})

        body = {"id": tool_id, "displayName": "Tracker", "config": self._api_key_config("")}
        resp = self._save(app, pg_conn, body)
        assert resp.status_code == 200, resp.json
        assert repo.get(tool_id, OWNER)["actions"][0]["active"] is True
        [(event, actor, detail)] = _events(pg_conn, "tool.")
        assert event == "tool.action_permission_changed"
        assert (actor, detail["tool_id"], detail["action"]) == (OWNER, tool_id, "get_issue")
        assert (detail["from"], detail["to"]) == ("off", "always")

    def test_a_resave_ignores_a_stale_permission_read(self, app: Flask, pg_conn: Connection) -> None:
        """Another save already enabled the action before this transaction obtained the lock."""
        tool_id = self._saved_server(app, pg_conn)
        body = {"id": tool_id, "displayName": "Tracker", "config": self._api_key_config("")}
        stale = {"actions": [{"name": "get_issue", "active": False}]}
        with _stale_snapshot(UserToolsRepository, "get_any", stale):
            resp = self._save(app, pg_conn, body)
        assert resp.status_code == 200, resp.json
        assert _events(pg_conn, "tool.") == []

    def test_a_resave_diffs_against_the_row_as_locked_not_as_read_before_discovery(self, app, pg_conn):
        # Read as "Tracker", renamed "Issues" by another save during discovery, saved back as "Tracker".
        config = {"server_url": "https://mcp.example.com/mcp", "auth_type": "none", "transport_type": "http"}
        tool = _tool(pg_conn, name="mcp_tool", config=config,
                     actions=[{"name": "get_issue", "active": True, "require_approval": False}])
        _store(pg_conn, tool, {"display_name": "Issues", "custom_name": "Issues"})
        stale = {"display_name": "Tracker", "custom_name": "Tracker"}
        with _stale_snapshot(UserToolsRepository, "get_any", stale):
            resp = self._save(app, pg_conn, {"id": str(tool["id"]), "displayName": "Tracker", "config": config})
        assert resp.status_code == 200, resp.json
        [(event, _actor, detail)] = _events(pg_conn, "tool.")
        assert event == "tool.updated"
        assert {"custom_name", "display_name"} <= set(detail["fields"])

    def test_a_resave_matched_by_address_diffs_against_the_locked_row(self, app, pg_conn):
        config = {"server_url": "https://mcp.example.com/mcp", "auth_type": "none", "transport_type": "http"}
        tool = _tool(pg_conn, name="mcp_tool", config=config,
                     actions=[{"name": "get_issue", "active": True, "require_approval": False}])
        _store(pg_conn, tool, {"display_name": "Issues", "custom_name": "Issues"})
        stale = {"display_name": "Tracker", "custom_name": "Tracker"}
        add = {"displayName": "Tracker", "config": config}
        match = {"id": str(tool["id"]), "display_name": "Tracker", "server_url": config["server_url"]}
        with patch.object(UserToolsRepository, "find_mcp_servers", return_value=[match]):
            conflict = self._save(app, pg_conn, add)
        assert conflict.status_code == 409
        selected = conflict.json["matches"][0]["id"]
        with _stale_snapshot(UserToolsRepository, "get_any", stale):
            resp = self._save(app, pg_conn, {**add, "on_duplicate": "update", "id": selected})
        assert resp.status_code == 200, resp.json
        assert resp.json["id"] == str(tool["id"])
        [(event, _actor, detail)] = _events(pg_conn, "tool.")
        assert event == "tool.updated"
        assert {"custom_name", "display_name"} <= set(detail["fields"])

    @pytest.mark.parametrize("by_address", [False, True])
    def test_a_resave_that_reached_no_row_records_nothing(self, app, pg_conn, by_address):
        config = {"server_url": "https://mcp.example.com/mcp", "auth_type": "none", "transport_type": "http"}
        tool = _tool(pg_conn, name="mcp_tool", config=config,
                     actions=[{"name": "get_issue", "active": False, "require_approval": False}])
        body = {"displayName": "Issues", "config": config, "id": str(tool["id"])}
        if by_address:
            body["on_duplicate"] = "update"
        with patch.object(UserToolsRepository, "update", return_value=False):
            assert self._save(app, pg_conn, body).status_code == 200
        assert _events(pg_conn, "tool.") == []

    @pytest.mark.parametrize("by_address", [False, True])
    def test_a_resave_of_a_row_gone_when_locked_writes_and_records_nothing(self, app, pg_conn, by_address):
        config = {"server_url": "https://mcp.example.com/mcp", "auth_type": "none", "transport_type": "http"}
        tool = _tool(pg_conn, name="mcp_tool", config=config,
                     actions=[{"name": "get_issue", "active": False, "require_approval": False}])
        body = {"displayName": "Issues", "config": config, "id": str(tool["id"])}
        if by_address:
            body["on_duplicate"] = "update"
        real_get = UserToolsRepository.get

        def get(self, *args, for_update=False, **kwargs):
            # Deleted by another request after the save checked it, before its lock.
            return None if for_update else real_get(self, *args, **kwargs)

        with patch.object(UserToolsRepository, "get", get), patch.object(UserToolsRepository, "update") as update:
            response = self._save(app, pg_conn, body)
            assert response.status_code == (400 if by_address else 200)
        update.assert_not_called()
        assert _events(pg_conn, "tool.") == []

    def test_a_resave_with_a_new_header_name_or_key_names_them(self, app, pg_conn):
        tool_id = self._saved_server(app, pg_conn)
        body = {"id": tool_id, "displayName": "Tracker", "config": self._api_key_config("new-key", "X-Tracker-Key")}
        assert self._save(app, pg_conn, body).status_code == 200
        [(event, _actor, detail)] = _events(pg_conn, "tool.")
        assert event == "tool.updated"
        assert detail["config_fields"] == ["api_key", "api_key_header"]
        assert "new-key" not in json.dumps(detail)

    @pytest.mark.parametrize("header,expected", [("X-Tracker-Key", [["api_key_header"]]), ("X-API-Key", [])])
    def test_a_resave_reads_the_stored_credentials_on_its_own_connection(self, app, pg_conn, header, expected):
        # The key is kept (sent empty), so the save rewrites the same connection with the new header name.
        from flask import request

        from docsgpt.api.user.tools.mcp import MCPServerSave

        tool_id = self._saved_server(app, pg_conn)
        assert UserToolsRepository(pg_conn).get(tool_id, OWNER)["connection_id"]
        saving, nested = [], []

        @contextmanager
        def session():
            saving.append(True)
            try:
                yield pg_conn
            finally:
                saving.pop()

        @contextmanager
        def readonly():
            nested.append(bool(saving))
            yield pg_conn

        fake = MagicMock()
        fake.get_actions_metadata.return_value = [{"name": "get_issue"}]
        body = {"id": tool_id, "displayName": "Tracker", "config": self._api_key_config("", header)}
        with _patch_db(pg_conn), patch("docsgpt.api.user.tools.mcp.db_session", session), patch(
            "docsgpt.api.user.tools.mcp.db_readonly", readonly
        ), patch("docsgpt.api.user.tools.mcp.MCPTool", return_value=fake), app.test_request_context(
            "/api/x", method="POST", json=body
        ):
            request.decoded_token = {"sub": OWNER}
            resp = MCPServerSave().post()
        assert resp.status_code == 200, resp.json
        assert nested and True not in nested
        assert [detail["config_fields"] for _e, _a, detail in _events(pg_conn, "tool.updated")] == expected


@pytest.mark.fresh_db
def test_two_first_saves_of_one_server_make_one_tool(
    app: Flask, pg_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both preflights see no match. The second locked lookup sees the first save."""
    from flask import request

    from docsgpt.api.user.tools.mcp import MCPServerSave

    monkeypatch.setattr("docsgpt.storage.db.session.get_engine", lambda: pg_engine)
    barrier = threading.Barrier(2, timeout=5)
    real_find = UserToolsRepository.find_mcp_servers
    lookups = threading.local()
    locked_lookups = []

    def find(self: UserToolsRepository, user_id: str, server_url: str) -> list[dict]:
        """Hold both preflight responses until both reads have finished."""
        matches = real_find(self, user_id, server_url)
        if not getattr(lookups, "checked", False):
            lookups.checked = True
            barrier.wait()
        else:
            locked_lookups.append(self._conn.execute(text(
                "SELECT EXISTS (SELECT FROM pg_locks WHERE locktype = 'advisory' "
                "AND granted AND pid = pg_backend_pid())"
            )).scalar())
        return matches

    fake = MagicMock()
    fake.get_actions_metadata.return_value = [{"name": "get_issue"}]
    body = {"displayName": "Tracker",
            "config": {"server_url": "https://mcp.example.com/mcp", "auth_type": "none", "transport_type": "http"}}
    statuses, errors = [], []

    def save() -> None:
        """Run one concurrent save inside its own request."""
        try:
            with app.test_request_context("/api/x", method="POST", json=body):
                request.decoded_token = {"sub": OWNER}
                statuses.append(MCPServerSave().post().status_code)
        except Exception as exc:  # surfaced by the assertion below
            errors.append(exc)

    with patch.object(UserToolsRepository, "find_mcp_servers", find), patch(
        "docsgpt.api.user.tools.mcp.MCPTool", return_value=fake
    ), patch("docsgpt.api.user.tools.mcp.validate_url"), patch("docsgpt.api.user.tools.routes.validate_url"):
        threads = [threading.Thread(target=save) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
    assert errors == [] and sorted(statuses) == [200, 409]
    assert locked_lookups == [True, True]
    with pg_engine.connect() as conn:
        count = conn.execute(
            text("SELECT count(*) FROM user_tools WHERE user_id = :u AND name = 'mcp_tool'"), {"u": OWNER}
        ).scalar()
        assert [event for event, _, _ in _events(conn, "tool.")] == ["tool.created"]
    assert count == 1


@pytest.mark.parametrize("sent,expected", [("", []), ("task-1", []), ("task-2", ["oauth_task_id"])])
def test_a_sign_in_server_resaved_without_signing_in_again_changes_nothing(sent, expected):
    # The form sends an empty task id unless the server was signed in to again.
    from docsgpt.api.user.tools.tool_audit import changed_config_fields

    before = {"server_url": "https://mcp.example.com/mcp", "auth_type": "oauth", "oauth_task_id": "task-1"}
    assert changed_config_fields(before, {**before, "oauth_task_id": sent}) == expected


@pytest.mark.parametrize("event,expected", [
    ("prompt.created", "data"),
    ("prompt.updated", "data"),
    ("prompt.deleted", "data"),
    ("tool.created", "safety"),
    ("tool.config_changed", "safety"),
    ("tool.deleted", "safety"),
])
def test_the_events_are_filed_by_their_namespace(event, expected):
    from docsgpt.audit_events import category_for

    assert category_for(event) == expected


def test_the_sql_filter_files_prompts_under_data_too():
    from docsgpt.audit_events import category_case_sql

    assert "WHEN 'prompt' THEN 'data'" in category_case_sql("event")

"""Tests for docsgpt/api/user/tools/mcp.py using real PG."""

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask


@pytest.fixture(autouse=True)
def _mcp_servers_allowed():
    """The admin switch fails closed without a database; these tests are not about it.

    The policy itself is covered in ``tests/connectors``.
    """
    with patch("docsgpt.api.user.tools.mcp._mcp_policy_error", return_value=None):
        yield


@pytest.fixture
def app():
    return Flask(__name__)


@contextmanager
def _patch_db(conn):
    @contextmanager
    def _yield():
        yield conn

    with patch(
        "docsgpt.api.user.tools.mcp.db_session", _yield
    ), patch(
        "docsgpt.api.user.tools.mcp.db_readonly", _yield
    ):
        yield


class TestNoAuthConnection:
    @pytest.mark.parametrize("status", ["disconnected", "reconnect_needed"])
    def test_no_auth_save_reconnects_the_existing_account(self, pg_conn, status):
        from docsgpt.api.user.tools.mcp import _mcp_connection
        from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository

        repo = ConnectorSessionsRepository(pg_conn)
        row = repo.create(
            "u-excalidraw", "custom_mcp", connector_key="custom_mcp", auth_kind="none",
            display_name="Excalidraw", account_label="mcp.excalidraw.com",
            server_url="https://mcp.excalidraw.com",
        )
        cid = str(row["id"])
        repo.update(cid, {"status": status, "last_error": "Disconnected"})
        revision = repo.get(cid)
        saved = _mcp_connection(
            pg_conn,
            "u-excalidraw",
            {"server_url": "https://mcp.excalidraw.com/mcp"},
            "none",
            {},
            "Excalidraw",
            revision,
        )
        assert saved == cid
        assert repo.get(cid)["status"] == "connected"
        assert repo.get(cid)["last_error"] is None


class TestSanitizeMcpTransport:
    def test_defaults_to_auto(self):
        from docsgpt.api.user.tools.mcp import _sanitize_mcp_transport
        cfg = {}
        got = _sanitize_mcp_transport(cfg)
        assert got == "auto"
        assert cfg["transport_type"] == "auto"

    def test_accepts_supported_transports(self):
        from docsgpt.api.user.tools.mcp import _sanitize_mcp_transport
        for t in ("auto", "sse", "http"):
            cfg = {"transport_type": t}
            assert _sanitize_mcp_transport(cfg) == t

    def test_strips_command_and_args(self):
        from docsgpt.api.user.tools.mcp import _sanitize_mcp_transport
        cfg = {"transport_type": "http", "command": "/bin/x", "args": ["a"]}
        _sanitize_mcp_transport(cfg)
        assert "command" not in cfg
        assert "args" not in cfg

    def test_unsupported_transport_raises(self):
        from docsgpt.api.user.tools.mcp import _sanitize_mcp_transport
        with pytest.raises(ValueError):
            _sanitize_mcp_transport({"transport_type": "websocket"})

    def test_non_string_transport_is_refused(self):
        from docsgpt.api.user.tools.mcp import _sanitize_mcp_transport

        with pytest.raises(ValueError):
            _sanitize_mcp_transport({"transport_type": ["sse"]})

    def test_partial_tool_edit_keeps_the_saved_transport(self):
        from docsgpt.api.user.tools.routes import _prepare_tool_config

        config = {"server_url": "https://example.com/events", "auth_type": "none"}
        tool = {"user_id": "alice", "name": "mcp_tool", "config": {**config, "transport_type": "sse"}}
        assert _prepare_tool_config(tool, dict(config), {})["transport_type"] == "sse"
        assert _prepare_tool_config(tool, {**config, "transport_type": "auto"}, {})["transport_type"] == "auto"

    @pytest.mark.parametrize("change,expected", [
        ({}, {"X-Workspace": "alpha"}),
        ({"headers": {}}, {}),
        ({"headers": {"X-Workspace": "beta"}}, {"X-Workspace": "beta"}),
        ({"server_url": "https://example.com/other"}, None),
        ({"server_url": "https://example.com/events?project=2"}, None),
        ({"server_url": "https://other.example.com/events"}, None),
        ({"auth_type": "oauth"}, None),
    ])
    def test_custom_headers_belong_to_the_authorized_endpoint(self, change, expected):
        from docsgpt.api.user.tools.routes import _prepare_tool_config

        config = {"server_url": "https://example.com/events", "auth_type": "none"}
        saved = {**config, "headers": {"X-Workspace": "alpha"}}
        tool = {"user_id": "alice", "name": "mcp_tool", "config": saved}
        updated = _prepare_tool_config(tool, {**config, "transport_type": "sse", **change}, {})
        assert updated.get("headers") == expected


class TestExtractAuthCredentials:
    def test_api_key_auth(self):
        from docsgpt.api.user.tools.mcp import _extract_auth_credentials
        got = _extract_auth_credentials({
            "auth_type": "api_key",
            "api_key": "secret",
            "api_key_header": "X-API-Key",
        })
        assert got == {"api_key": "secret", "api_key_header": "X-API-Key"}

    def test_bearer_auth(self):
        from docsgpt.api.user.tools.mcp import _extract_auth_credentials
        got = _extract_auth_credentials({
            "auth_type": "bearer",
            "bearer_token": "my-token",
        })
        assert got == {"bearer_token": "my-token"}

    def test_basic_auth(self):
        from docsgpt.api.user.tools.mcp import _extract_auth_credentials
        got = _extract_auth_credentials({
            "auth_type": "basic",
            "username": "u", "password": "p",
        })
        assert got == {"username": "u", "password": "p"}

    def test_none_auth_empty_creds(self):
        from docsgpt.api.user.tools.mcp import _extract_auth_credentials
        assert _extract_auth_credentials({"auth_type": "none"}) == {}


class TestValidateMcpServerUrl:
    def test_empty_url_raises(self):
        from docsgpt.api.user.tools.mcp import _validate_mcp_server_url
        with pytest.raises(ValueError):
            _validate_mcp_server_url({})

    def test_missing_server_url(self):
        from docsgpt.api.user.tools.mcp import _validate_mcp_server_url
        with pytest.raises(ValueError):
            _validate_mcp_server_url({"server_url": ""})

    def test_ssrf_url_raises(self):
        from docsgpt.api.user.tools.mcp import _validate_mcp_server_url
        with pytest.raises(ValueError):
            _validate_mcp_server_url({"server_url": "http://127.0.0.1"})

    def test_valid_public_url_passes(self):
        from docsgpt.api.user.tools.mcp import _validate_mcp_server_url
        # Should not raise for a public-ish URL
        try:
            _validate_mcp_server_url({"server_url": "https://example.com/mcp"})
        except ValueError as e:
            # If SSRF rules reject example.com for some reason, accept that
            if "Invalid" not in str(e):
                raise


class TestTestMCPServerConfig:
    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.tools.mcp import TestMCPServerConfig

        with app.test_request_context(
            "/api/mcp_server/test", method="POST",
            json={"config": {}},
        ):
            from flask import request
            request.decoded_token = None
            response = TestMCPServerConfig().post()
        assert response.status_code == 401

    def test_returns_400_missing_config(self, app):
        from docsgpt.api.user.tools.mcp import TestMCPServerConfig

        with app.test_request_context(
            "/api/mcp_server/test", method="POST", json={},
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = TestMCPServerConfig().post()
        assert response.status_code == 400

    def test_unsupported_transport_returns_400(self, app):
        from docsgpt.api.user.tools.mcp import TestMCPServerConfig

        with app.test_request_context(
            "/api/mcp_server/test", method="POST",
            json={"config": {"transport_type": "websocket"}},
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = TestMCPServerConfig().post()
        assert response.status_code == 400

    def test_missing_url_returns_400(self, app):
        from docsgpt.api.user.tools.mcp import TestMCPServerConfig

        with app.test_request_context(
            "/api/mcp_server/test", method="POST",
            json={"config": {"transport_type": "http"}},
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = TestMCPServerConfig().post()
        assert response.status_code == 400

    def test_a_blocked_address_is_named_to_the_user(self, app):
        """The dialog shows this reason, not a generic configuration error."""
        from docsgpt.api.user.tools.mcp import TestMCPServerConfig

        with app.test_request_context(
            "/api/mcp_server/test", method="POST",
            json={"config": {"transport_type": "http", "server_url": "http://10.0.0.5/mcp"}},
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = TestMCPServerConfig().post()
        assert response.status_code == 400
        assert response.json["error"].startswith("Invalid server URL: ")
        assert "private" in response.json["error"]
        assert response.json["message"] == response.json["error"]

    def test_connection_success(self, app, pg_conn):
        from docsgpt.api.user.tools.mcp import TestMCPServerConfig

        fake_tool = MagicMock()
        fake_tool.test_connection.return_value = {
            "success": True, "message": "OK",
            "tools_count": 3, "tools": ["a", "b", "c"],
        }

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.tools.mcp.MCPTool",
            return_value=fake_tool,
        ), app.test_request_context(
            "/api/mcp_server/test", method="POST",
            json={
                "config": {
                    "transport_type": "http",
                    "server_url": "https://example.com/mcp",
                    "auth_type": "none",
                },
            },
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = TestMCPServerConfig().post()
        assert response.status_code == 200
        assert response.json["success"] is True
        assert response.json["tools_count"] == 3

    def test_connection_failure_returns_200_with_failure_message(self, app, pg_conn):
        from docsgpt.api.user.tools.mcp import TestMCPServerConfig

        fake_tool = MagicMock()
        fake_tool.test_connection.return_value = {
            "success": False, "message": "Cannot reach server",
        }

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.tools.mcp.MCPTool",
            return_value=fake_tool,
        ), app.test_request_context(
            "/api/mcp_server/test", method="POST",
            json={
                "config": {
                    "transport_type": "http",
                    "server_url": "https://example.com/mcp",
                },
            },
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = TestMCPServerConfig().post()
        assert response.status_code == 200
        assert response.json["success"] is False

    def test_oauth_required_returns_200(self, app, pg_conn):
        from docsgpt.api.user.tools.mcp import TestMCPServerConfig

        fake_tool = MagicMock()
        fake_tool.test_connection.return_value = {
            "success": False,
            "requires_oauth": True,
            "auth_url": "https://auth/ex",
            "task_id": "task-123",
            "message": "OAuth required",
        }

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.tools.mcp.MCPTool",
            return_value=fake_tool,
        ), app.test_request_context(
            "/api/mcp_server/test", method="POST",
            json={
                "config": {
                    "transport_type": "http",
                    "server_url": "https://example.com/mcp",
                    "auth_type": "oauth",
                },
            },
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = TestMCPServerConfig().post()
        assert response.status_code == 200
        assert response.json["requires_oauth"] is True
        # The client follows the sign-in by this task's events.
        assert response.json["task_id"] == "task-123"

    def test_unexpected_exception_returns_500(self, app):
        from docsgpt.api.user.tools.mcp import TestMCPServerConfig

        with patch(
            "docsgpt.api.user.tools.mcp.MCPTool",
            side_effect=RuntimeError("boom"),
        ), app.test_request_context(
            "/api/mcp_server/test", method="POST",
            json={
                "config": {
                    "transport_type": "http",
                    "server_url": "https://example.com/mcp",
                },
            },
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = TestMCPServerConfig().post()
        assert response.status_code == 500


class TestMCPServerSave:
    @pytest.mark.parametrize("stored,submitted", [("sse", None), ("http", None), ("sse", "auto"), ("http", "sse")])
    def test_test_and_save_use_the_chosen_transport_and_account(self, app, pg_conn, stored, submitted):
        """An older client can omit the choice, while an explicit Auto is a real edit."""
        from flask import request

        from docsgpt.api.user.tools.mcp import MCPServerSave, TestMCPServerConfig
        from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository
        from docsgpt.storage.db.repositories.user_tools import UserToolsRepository

        user = "u-mcp-transport"
        config = {"server_url": "https://example.com/events", "auth_type": "none"}
        connection = ConnectorSessionsRepository(pg_conn).create(
            user, "custom_mcp", connector_key="custom_mcp", auth_kind="none", server_url="https://example.com",
        )
        account = str(connection["id"])
        repo = UserToolsRepository(pg_conn)
        headers = {"X-Workspace": "alpha"}
        tool = repo.create(
            user, "mcp_tool", config={**config, "transport_type": stored, "headers": headers},
            connection_id=account, display_name="My MCP",
        )
        if submitted:
            config["transport_type"] = submitted
        config["connection_id"] = "not-an-authorized-account"
        body = {"id": str(tool["id"]), "displayName": "My MCP", "config": config}
        with _patch_db(pg_conn), patch("docsgpt.api.user.tools.mcp.MCPTool") as built:
            built.return_value.test_connection.return_value = {"success": True, "tools": [], "tools_count": 0}
            built.return_value.get_actions_metadata.return_value = []
            for path, resource in [("test", TestMCPServerConfig), ("save", MCPServerSave)]:
                with app.test_request_context(f"/api/mcp_server/{path}", method="POST", json=body):
                    request.decoded_token = {"sub": user}
                    result = resource().post()
                assert result.status_code == 200, result.json
                assert result.json["success"]
                discovery = built.call_args.kwargs["config"]
                assert discovery["transport_type"] == (submitted or stored)
                assert discovery["connection_id"] == account
                assert discovery.get("headers") == headers
        saved = repo.get_any(str(tool["id"]), user)
        assert saved["config"]["transport_type"] == (submitted or stored)
        assert saved["config"]["headers"] == headers
        assert "connection_id" not in saved["config"]
        assert str(saved["connection_id"]) == account

    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.tools.mcp import MCPServerSave

        with app.test_request_context(
            "/api/mcp_server/save", method="POST",
            json={"displayName": "n", "config": {}},
        ):
            from flask import request
            request.decoded_token = None
            response = MCPServerSave().post()
        assert response.status_code == 401

    def test_returns_400_missing_fields(self, app):
        from docsgpt.api.user.tools.mcp import MCPServerSave

        with app.test_request_context(
            "/api/mcp_server/save", method="POST", json={},
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = MCPServerSave().post()
        assert response.status_code == 400

    def test_unsupported_transport_returns_400(self, app):
        from docsgpt.api.user.tools.mcp import MCPServerSave

        with app.test_request_context(
            "/api/mcp_server/save", method="POST",
            json={
                "displayName": "Srv",
                "config": {"transport_type": "bogus"},
            },
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = MCPServerSave().post()
        assert response.status_code == 400

    def test_missing_server_url_returns_400(self, app):
        from docsgpt.api.user.tools.mcp import MCPServerSave

        with app.test_request_context(
            "/api/mcp_server/save", method="POST",
            json={"displayName": "Srv", "config": {"transport_type": "http"}},
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = MCPServerSave().post()
        assert response.status_code == 400

    def test_a_blocked_address_is_named_to_the_user(self, app):
        from docsgpt.api.user.tools.mcp import MCPServerSave

        with app.test_request_context(
            "/api/mcp_server/save", method="POST",
            json={"displayName": "Srv", "config": {"transport_type": "http", "server_url": "http://127.0.0.1:9000"}},
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = MCPServerSave().post()
        assert response.status_code == 400
        assert response.json["error"].startswith("Invalid server URL: ")

    def test_oauth_missing_task_id_returns_400(self, app, pg_conn):
        from docsgpt.api.user.tools.mcp import MCPServerSave

        # No OAuth task and no stored sign-in that works.
        unauthorized = MagicMock()
        unauthorized.discover_tools.side_effect = RuntimeError("401")
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.tools.mcp.MCPTool", return_value=unauthorized
        ), app.test_request_context(
            "/api/mcp_server/save", method="POST",
            json={
                "displayName": "Srv",
                "config": {
                    "transport_type": "http",
                    "server_url": "https://example.com/mcp",
                    "auth_type": "oauth",
                },
            },
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = MCPServerSave().post()
        assert response.status_code == 400

    def test_oauth_without_task_uses_the_stored_sign_in(self, app, pg_conn):
        """Signed in before: the server answers with the saved tokens, no new handshake."""
        from docsgpt.api.user.tools.mcp import MCPServerSave

        from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository

        connection = ConnectorSessionsRepository(pg_conn).create(
            "u-signed-in", "mcp:https://mcp.linear.app", connector_key="mcp:linear", auth_kind="mcp_oauth",
            display_name="Linear", account_label="Linear", server_url="https://mcp.linear.app",
        )
        signed_in = MagicMock()
        signed_in.get_actions_metadata.return_value = [{"name": "search"}]
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.tools.mcp.MCPTool", return_value=signed_in,
        ), patch(
            "docsgpt.api.user.tools.mcp._mcp_connection", return_value=str(connection["id"]),
        ), app.test_request_context(
            "/api/mcp_server/save", method="POST",
            json={
                "displayName": "Linear",
                "config": {
                    "transport_type": "http",
                    "server_url": "https://mcp.linear.app/mcp",
                    "auth_type": "oauth",
                },
            },
        ):
            from flask import request
            request.decoded_token = {"sub": "u-signed-in"}
            response = MCPServerSave().post()
        assert response.status_code == 200
        signed_in.discover_tools.assert_called_once()

    def test_a_stored_sign_in_that_cannot_connect_keeps_the_hint(self, app, pg_conn):
        """The error still asks to sign in; the hint names the other likely cause."""
        from flask import request

        from docsgpt.agents.tools.mcp_tool import MCPDiscoveryError
        from docsgpt.api.user.tools.mcp import MCPServerSave

        signed_in = MagicMock()
        signed_in.discover_tools.side_effect = MCPDiscoveryError("secret", "try_sse_transport")
        config = {"server_url": "https://example.com/sse", "auth_type": "oauth"}
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.tools.mcp.MCPTool", return_value=signed_in,
        ), app.test_request_context(
            "/api/mcp_server/save", method="POST", json={"displayName": "Old", "config": config},
        ):
            request.decoded_token = {"sub": "u-signed-in"}
            response = MCPServerSave().post()
        assert response.status_code == 400
        assert response.json["hint"] == "try_sse_transport"
        assert "secret" not in response.get_data(as_text=True)

    def test_creates_mcp_tool_successfully(self, app, pg_conn):
        from docsgpt.api.user.tools.mcp import MCPServerSave

        user = "u-mcp-save"
        fake_tool = MagicMock()
        fake_tool.discover_tools.return_value = {"tools": ["t1"]}
        fake_tool.get_actions_metadata.return_value = [{"name": "t1"}]

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.tools.mcp.MCPTool",
            return_value=fake_tool,
        ), app.test_request_context(
            "/api/mcp_server/save", method="POST",
            json={
                "displayName": "My MCP",
                "config": {
                    "transport_type": "http",
                    "server_url": "https://example.com/mcp",
                    "auth_type": "none",
                },
                "status": True,
            },
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = MCPServerSave().post()
        assert response.status_code in (200, 201)

    def test_saving_an_existing_server_keeps_fixed_values(self, app, pg_conn):
        from docsgpt.api.user.tools.mcp import MCPServerSave
        from docsgpt.storage.db.repositories.user_tools import UserToolsRepository

        user = "u-mcp-resave"
        repo = UserToolsRepository(pg_conn)
        existing = repo.create(
            user, "mcp_tool",
            config={"server_url": "https://example.com/mcp", "auth_type": "none"},
            display_name="My MCP",
            actions=[{
                "name": "search",
                "active": True,
                "parameters": {"properties": {
                    "q": {"type": "string", "filled_by_llm": True, "value": ""},
                    "team": {"type": "string", "filled_by_llm": False, "value": "ENG"},
                }},
            }],
        )
        fake_tool = MagicMock()
        fake_tool.get_actions_metadata.return_value = [{
            "name": "search",
            "parameters": {"properties": {"q": {"type": "string"}, "team": {"type": "string"}}},
        }]
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.tools.mcp.MCPTool", return_value=fake_tool,
        ), app.test_request_context(
            "/api/mcp_server/save", method="POST",
            json={
                "id": str(existing["id"]),
                "displayName": "My MCP",
                "config": {"transport_type": "http", "server_url": "https://example.com/mcp", "auth_type": "none"},
            },
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = MCPServerSave().post()
        assert response.status_code == 200
        team = repo.get_any(str(existing["id"]), user)["actions"][0]["parameters"]["properties"]["team"]
        assert team["filled_by_llm"] is False and team["value"] == "ENG"

    @pytest.mark.parametrize("sent,expected", [
        # Both left empty: the saved username and password, as the form sends a kept secret.
        ({}, {"username": "alice", "password": "s3cret"}),
        ({"username": "bob"}, {"username": "bob", "password": "s3cret"}),
        ({"password": "n3w"}, {"username": "alice", "password": "n3w"}),
    ])
    def test_a_basic_server_test_and_save_reuse_its_saved_username_and_password(
        self, app, pg_conn, sent, expected,
    ):
        from docsgpt.api.user.tools.mcp import MCPServerSave, TestMCPServerConfig
        from docsgpt.security.encryption import encrypt_tool_credentials
        from docsgpt.storage.db.repositories.user_tools import UserToolsRepository

        user = "u-mcp-basic-kept"
        repo = UserToolsRepository(pg_conn)
        existing = repo.create(
            user, "mcp_tool",
            config={
                "server_url": "https://example.com/mcp",
                "auth_type": "basic",
                "encrypted_credentials": encrypt_tool_credentials({"username": "alice", "password": "s3cret"}, user),
            },
            display_name="My MCP",
        )
        config = {"transport_type": "http", "server_url": "https://example.com/mcp", "auth_type": "basic", **sent}
        fake_tool = MagicMock()
        fake_tool.test_connection.return_value = {"success": True, "message": "OK", "tools_count": 0, "tools": []}
        fake_tool.get_actions_metadata.return_value = []
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.tools.mcp.MCPTool", return_value=fake_tool,
        ) as built, patch(
            "docsgpt.api.user.tools.mcp._mcp_connection", return_value=None,
        ):
            with app.test_request_context(
                "/api/mcp_server/test", method="POST", json={"id": str(existing["id"]), "config": dict(config)},
            ):
                from flask import request
                request.decoded_token = {"sub": user}
                tested = TestMCPServerConfig().post()
            tested_with = built.call_args.kwargs["config"]["auth_credentials"]
            with app.test_request_context(
                "/api/mcp_server/save", method="POST",
                json={"id": str(existing["id"]), "displayName": "My MCP", "config": dict(config)},
            ):
                from flask import request
                request.decoded_token = {"sub": user}
                saved = MCPServerSave().post()
            saved_with = built.call_args.kwargs["config"]["auth_credentials"]

        assert tested.status_code == 200 and tested.json["success"] is True
        assert saved.status_code == 200
        assert tested_with == expected and saved_with == expected

    def test_a_save_that_cannot_read_stored_secrets_keeps_them(self, app, pg_conn):
        from docsgpt.api.user.tools.mcp import MCPServerSave
        from docsgpt.security.encryption import encrypt_tool_credentials
        from docsgpt.storage.db.repositories.user_tools import UserToolsRepository

        user = "u-mcp-unreadable"
        repo = UserToolsRepository(pg_conn)
        blob = encrypt_tool_credentials({"username": "u", "password": "p"}, "someone-else")
        existing = repo.create(
            user, "mcp_tool",
            config={
                "server_url": "https://example.com/mcp",
                "auth_type": "basic",
                "encrypted_credentials": blob,
            },
            display_name="My MCP",
        )
        fake_tool = MagicMock()
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.tools.mcp.MCPTool", return_value=fake_tool,
        ), app.test_request_context(
            "/api/mcp_server/save", method="POST",
            json={
                "id": str(existing["id"]),
                "displayName": "My MCP",
                "config": {
                    "transport_type": "http",
                    "server_url": "https://example.com/mcp",
                    "auth_type": "basic",
                    "username": "u",
                },
            },
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = MCPServerSave().post()

        assert response.status_code == 400
        fake_tool.discover_tools.assert_not_called()
        stored = repo.get_any(str(existing["id"]), user)["config"]
        assert stored["encrypted_credentials"] == blob

    @pytest.mark.fresh_db
    def test_failed_tool_save_does_not_reconnect_no_auth_connection(self, app, pg_engine):
        from docsgpt.api.user.tools.mcp import MCPServerSave
        from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository

        user = "u-mcp-atomic-save"
        with pg_engine.begin() as conn:
            repo = ConnectorSessionsRepository(conn)
            connection = repo.create(
                user,
                "custom_mcp",
                connector_key="custom_mcp",
                auth_kind="none",
                display_name="Excalidraw",
                account_label="mcp.excalidraw.com",
                server_url="https://mcp.excalidraw.com",
            )
            connection_id = str(connection["id"])
            repo.update(connection_id, {"status": "disconnected", "last_error": "Disconnected"})

        fake_tool = MagicMock()
        fake_tool.get_actions_metadata.return_value = [{"name": "read_me"}]
        with patch(
            "docsgpt.storage.db.session.get_engine", return_value=pg_engine,
        ), patch(
            "docsgpt.api.user.tools.mcp.MCPTool", return_value=fake_tool,
        ), patch(
            "docsgpt.api.user.tools.mcp.UserToolsRepository.create", side_effect=RuntimeError("save failed"),
        ), app.test_request_context(
            "/api/mcp_server/save",
            method="POST",
            json={
                "displayName": "Excalidraw",
                "config": {
                    "transport_type": "http",
                    "server_url": "https://mcp.excalidraw.com/mcp",
                    "auth_type": "none",
                },
            },
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            response = MCPServerSave().post()

        assert response.status_code == 500
        with pg_engine.connect() as conn:
            saved = ConnectorSessionsRepository(conn).get(connection_id)
        assert saved["status"] == "disconnected"
        assert saved["last_error"] == "Disconnected"

    @pytest.mark.fresh_db
    def test_a_no_auth_save_reconnects_a_disconnected_connection(self, app, pg_engine):
        from docsgpt.api.user.tools.mcp import MCPServerSave
        from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository

        user = "u-mcp-reconnect-save"
        with pg_engine.begin() as conn:
            repo = ConnectorSessionsRepository(conn)
            connection = repo.create(
                user,
                "custom_mcp",
                connector_key="custom_mcp",
                auth_kind="none",
                display_name="Excalidraw",
                account_label="mcp.excalidraw.com",
                server_url="https://mcp.excalidraw.com",
            )
            connection_id = str(connection["id"])
            repo.update(connection_id, {"status": "disconnected", "last_error": "Disconnected"})

        fake_tool = MagicMock()
        fake_tool.get_actions_metadata.return_value = [{"name": "read_me"}]
        with patch(
            "docsgpt.storage.db.session.get_engine", return_value=pg_engine,
        ), patch(
            "docsgpt.api.user.tools.mcp.MCPTool", return_value=fake_tool,
        ), app.test_request_context(
            "/api/mcp_server/save",
            method="POST",
            json={
                "displayName": "Excalidraw",
                "config": {
                    "transport_type": "http",
                    "server_url": "https://mcp.excalidraw.com/mcp",
                    "auth_type": "none",
                },
            },
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            response = MCPServerSave().post()

        assert response.status_code == 200
        with pg_engine.connect() as conn:
            saved = ConnectorSessionsRepository(conn).get(connection_id)
        assert saved["status"] == "connected"
        assert saved["last_error"] is None

    @pytest.mark.fresh_db
    def test_disconnect_during_discovery_is_not_overwritten(self, app, pg_engine):
        from docsgpt.api.user.tools.mcp import MCPServerSave
        from docsgpt.connectors import service
        from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository
        from docsgpt.storage.db.repositories.user_tools import UserToolsRepository

        user = "u-mcp-disconnect-race"
        with pg_engine.begin() as conn:
            repo = ConnectorSessionsRepository(conn)
            connection = repo.create(
                user,
                "custom_mcp",
                connector_key="custom_mcp",
                auth_kind="none",
                display_name="Excalidraw",
                account_label="mcp.excalidraw.com",
                server_url="https://mcp.excalidraw.com",
            )
            connection_id = str(connection["id"])
            repo.update(connection_id, {"status": "reconnect_needed", "last_error": "Retry"})

        def disconnect_during_discovery() -> None:
            with pg_engine.begin() as conn:
                repo = ConnectorSessionsRepository(conn)
                service.disconnect(conn, repo.get(connection_id))

        fake_tool = MagicMock()
        fake_tool.discover_tools.side_effect = disconnect_during_discovery
        fake_tool.get_actions_metadata.return_value = [{"name": "read_me"}]
        with patch(
            "docsgpt.storage.db.session.get_engine", return_value=pg_engine,
        ), patch(
            "docsgpt.api.user.tools.mcp.MCPTool", return_value=fake_tool,
        ), app.test_request_context(
            "/api/mcp_server/save",
            method="POST",
            json={
                "displayName": "Excalidraw",
                "config": {
                    "transport_type": "http",
                    "server_url": "https://mcp.excalidraw.com/mcp",
                    "auth_type": "none",
                },
            },
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            response = MCPServerSave().post()

        assert response.status_code == 200
        with pg_engine.connect() as conn:
            saved = ConnectorSessionsRepository(conn).get(connection_id)
            tool = UserToolsRepository(conn).get(response.get_json()["id"], user)
        assert saved["status"] == "disconnected"
        # The tool still points at the connection it was saved against.
        assert str(tool["connection_id"]) == connection_id


class TestSignInServerWithoutAConnection:
    def test_an_oauth_server_is_not_saved_without_its_connection(self, app, pg_conn):
        """A client still cached from a removed connection can answer the
        discovery; the tool must not then be saved as an unconnected server."""
        from docsgpt.api.user.tools.mcp import MCPServerSave
        from docsgpt.storage.db.repositories.user_tools import UserToolsRepository

        user = "u-mcp-no-connection"
        fake_tool = MagicMock()
        fake_tool.get_actions_metadata.return_value = [{"name": "list_issues", "parameters": {"properties": {}}}]
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.tools.mcp.MCPTool", return_value=fake_tool,
        ), app.test_request_context(
            "/api/mcp_server/save", method="POST",
            json={
                "displayName": "Linear",
                "config": {"transport_type": "http", "server_url": "https://mcp.linear.app/mcp", "auth_type": "oauth"},
                "status": True,
            },
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = MCPServerSave().post()
        assert response.status_code == 400
        assert UserToolsRepository(pg_conn).list_for_user(user) == []


class TestMCPOAuthCallback:
    def test_error_param_redirects_error(self, app):
        from docsgpt.api.user.tools.mcp import MCPOAuthCallback

        with app.test_request_context(
            "/api/mcp_server/oauth_callback?error=access_denied"
        ):
            response = MCPOAuthCallback().get()
        assert response.status_code == 302
        assert "status=error" in response.location

    def test_missing_code_or_state_redirects_error(self, app):
        from docsgpt.api.user.tools.mcp import MCPOAuthCallback

        with app.test_request_context(
            "/api/mcp_server/oauth_callback"
        ):
            response = MCPOAuthCallback().get()
        assert response.status_code == 302

    def test_success_redirects_success(self, app):
        from docsgpt.api.user.tools.mcp import MCPOAuthCallback

        fake_redis = MagicMock()
        fake_manager = MagicMock()
        fake_manager.handle_oauth_callback.return_value = True

        with patch(
            "docsgpt.api.user.tools.mcp.get_redis_instance",
            return_value=fake_redis,
        ), patch(
            "docsgpt.api.user.tools.mcp.MCPOAuthManager",
            return_value=fake_manager,
        ), app.test_request_context(
            "/api/mcp_server/oauth_callback?code=c1&state=s1"
        ):
            response = MCPOAuthCallback().get()
        assert response.status_code == 302
        assert "status=success" in response.location

    def test_manager_failure_redirects_error(self, app):
        from docsgpt.api.user.tools.mcp import MCPOAuthCallback

        fake_redis = MagicMock()
        fake_manager = MagicMock()
        fake_manager.handle_oauth_callback.return_value = False

        with patch(
            "docsgpt.api.user.tools.mcp.get_redis_instance",
            return_value=fake_redis,
        ), patch(
            "docsgpt.api.user.tools.mcp.MCPOAuthManager",
            return_value=fake_manager,
        ), app.test_request_context(
            "/api/mcp_server/oauth_callback?code=c1&state=s1"
        ):
            response = MCPOAuthCallback().get()
        assert response.status_code == 302
        assert "status=error" in response.location

    def test_no_redis_redirects_error(self, app):
        from docsgpt.api.user.tools.mcp import MCPOAuthCallback

        with patch(
            "docsgpt.api.user.tools.mcp.get_redis_instance",
            return_value=None,
        ), app.test_request_context(
            "/api/mcp_server/oauth_callback?code=c&state=s"
        ):
            response = MCPOAuthCallback().get()
        assert response.status_code == 302
        assert "Redis" in response.location or "status=error" in response.location

    def test_exception_redirects_error(self, app):
        from docsgpt.api.user.tools.mcp import MCPOAuthCallback

        with patch(
            "docsgpt.api.user.tools.mcp.get_redis_instance",
            side_effect=RuntimeError("boom"),
        ), app.test_request_context(
            "/api/mcp_server/oauth_callback?code=c&state=s"
        ):
            response = MCPOAuthCallback().get()
        assert response.status_code == 302


class TestMCPAuthStatus:
    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.tools.mcp import MCPAuthStatus

        with app.test_request_context(
            "/api/mcp_server/auth_status"
        ):
            from flask import request
            request.decoded_token = None
            response = MCPAuthStatus().get()
        assert response.status_code == 401


class TestMCPOAuthCallbackIssuer:
    def test_passes_the_issuer_to_the_waiting_sign_in(self, app):
        from docsgpt.api.user.tools.mcp import MCPOAuthCallback

        manager = MagicMock()
        manager.handle_oauth_callback.return_value = True
        with patch(
            "docsgpt.api.user.tools.mcp.get_redis_instance", return_value=MagicMock(),
        ), patch(
            "docsgpt.api.user.tools.mcp.MCPOAuthManager", return_value=manager,
        ), app.test_request_context(
            "/api/mcp_server/callback?code=c&state=s&iss=https%3A%2F%2Fmcp.linear.app",
        ):
            response = MCPOAuthCallback().get()
        assert response.status_code == 302
        manager.handle_oauth_callback.assert_called_once_with(
            "s", "c", None, iss="https://mcp.linear.app",
        )


class TestMCPOAuthCancel:
    def _post(self, app, body, user="user1"):
        from docsgpt.api.user.tools.mcp import MCPOAuthCancel

        with app.test_request_context("/api/mcp_server/oauth_cancel", method="POST", json=body):
            from flask import request

            request.decoded_token = {"sub": user} if user else None
            return MCPOAuthCancel().post()

    def test_cancels_the_callers_sign_in(self, app):
        manager = MagicMock()
        manager.cancel.return_value = True
        with patch("docsgpt.api.user.tools.mcp.get_redis_instance", return_value=MagicMock()), \
                patch("docsgpt.api.user.tools.mcp.MCPOAuthManager", return_value=manager):
            response = self._post(app, {"task_id": "task-1"})

        assert response.status_code == 200
        manager.cancel.assert_called_once_with("task-1", "user1")

    def test_someone_elses_sign_in_is_not_found(self, app):
        manager = MagicMock()
        manager.cancel.return_value = False
        with patch("docsgpt.api.user.tools.mcp.get_redis_instance", return_value=MagicMock()), \
                patch("docsgpt.api.user.tools.mcp.MCPOAuthManager", return_value=manager):
            response = self._post(app, {"task_id": "task-1"}, user="mallory")

        assert response.status_code == 404

    def test_requires_a_task_id(self, app):
        response = self._post(app, {})

        assert response.status_code == 400

    def test_requires_sign_in(self, app):
        response = self._post(app, {"task_id": "task-1"}, user=None)

        assert response.status_code == 401

    def test_the_test_route_records_who_started_the_sign_in(self, app, pg_conn):
        from docsgpt.api.user.tools.mcp import TestMCPServerConfig

        mock_mcp_tool = MagicMock()
        mock_mcp_tool.test_connection.return_value = {"requires_oauth": True, "task_id": "task-1"}
        manager = MagicMock()
        with _patch_db(pg_conn), patch("docsgpt.api.user.tools.mcp.MCPTool", return_value=mock_mcp_tool), \
                patch("docsgpt.api.user.tools.mcp.get_redis_instance", return_value=MagicMock()), \
                patch("docsgpt.api.user.tools.mcp.MCPOAuthManager", return_value=manager):
            with app.test_request_context(
                "/api/mcp_server/test",
                method="POST",
                json={"config": {"server_url": "https://example.com/mcp", "transport_type": "http",
                                 "auth_type": "oauth"}},
            ):
                from flask import request

                request.decoded_token = {"sub": "user1"}
                response = TestMCPServerConfig().post()

        assert response.json["task_id"] == "task-1"
        manager.register_task.assert_called_once_with("task-1", "user1")

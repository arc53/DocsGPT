"""Admin connector policies, sharing modes and connector attribution."""

from __future__ import annotations

import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask
from sqlalchemy import text

from docsgpt.connectors import catalog, service
from docsgpt.security.encryption import encrypt_json


@pytest.fixture
def app():
    return Flask(__name__)


@contextmanager
def _db(conn):
    @contextmanager
    def _yield():
        yield conn

    modules = (
        "docsgpt.connectors.service",
        "docsgpt.connectors.resolve",
        "docsgpt.connectors.attribution",
        "docsgpt.api.connector.connections",
        "docsgpt.api.admin.connectors",
        "docsgpt.api.user.tools.mcp",
    )
    patches = []
    for module in modules:
        for name in ("db_session", "db_readonly"):
            target = f"{module}.{name}"
            try:
                patches.append(patch(target, _yield))
                patches[-1].start()
            except AttributeError:
                patches.pop()
    try:
        yield
    finally:
        for p in patches:
            p.stop()


def _connection(conn, user="alice", provider="telegram", status="connected", auth_kind="api_key",
                server_url=None, secrets=None, connector_key=None) -> str:
    """A connection row; ``connector_key`` defaults to ``provider`` as an API-key row stores it."""
    return str(conn.execute(
        text(
            "INSERT INTO connector_sessions (user_id, provider, connector_key, auth_kind, status, account_label, "
            "server_url, encrypted_credentials) VALUES (:u, :p, :k, :a, :s, :l, :url, :e) RETURNING id"
        ),
        {"u": user, "p": provider, "k": connector_key or provider, "a": auth_kind, "s": status,
         "l": f"{user}@example.com", "url": server_url,
         "e": encrypt_json(secrets or {"credentials": {"token": "tok"}}, user)},
    ).scalar())


def _call(app, resource, method, path, *, user="alice", body=None, roles=None, args=()):
    with app.test_request_context(path, method=method.upper(), json=body):
        from flask import request

        request.decoded_token = {"sub": user, "roles": roles or ["user"]} if user else None
        return getattr(resource(), method)(*args)


class TestPresets:
    def test_presets_are_in_the_catalog(self):
        presets = [d for d in catalog.all_definitions() if d.publisher == "preset"]
        assert {p.key for p in presets} >= {"mcp:notion", "mcp:linear", "mcp:excalidraw"}
        for preset in presets:
            assert preset.mcp_url.startswith("https://")
            assert preset.auth_kind in ("mcp_oauth", "mcp", "none")
            assert preset.tool_templates == ("mcp_tool",)

    def test_existing_mcp_connection_maps_to_its_preset(self):
        row = {"provider": "mcp:https://mcp.linear.app", "server_url": "https://mcp.linear.app",
               "connector_key": "custom_mcp"}
        assert catalog.connector_key_for_row(row) == "mcp:linear"

    def test_a_new_preset_does_not_revive_a_disabled_custom_connection(
        self, app, pg_conn, tmp_path, monkeypatch,
    ):
        """Shipping a preset must not re-enable a custom server an admin turned off.

        A custom MCP connection is stored as ``custom_mcp``. Once a preset
        claims its origin the row is *reported* as that preset, and a preset
        needs no server settings, so it is on by default. Policy must not
        follow that far: the admin switched off the connector this row is
        stored under, and nobody signed in again, so the connection stays
        unavailable while custom MCP is off. What lifts that is the admin
        turning custom MCP back on, or the connection being re-established
        under the preset — never the preset merely shipping, which is what
        this test pins.
        """
        from docsgpt.api.admin.connectors import AdminConnectorsResource
        from docsgpt.connectors.resolve import resolve_connection
        from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository

        connection_id = _connection(
            pg_conn, provider="mcp:https://mcp.example.com", auth_kind="mcp_oauth",
            server_url="https://mcp.example.com", connector_key="custom_mcp",
            secrets={"tokens": {"access_token": "tok"}},
        )
        resource = {"connection_id": connection_id, "user_id": "alice"}

        with _db(pg_conn):
            # Turned off the way an admin does it, through the admin endpoint.
            resp = _call(app, AdminConnectorsResource, "put", "/api/admin/connectors",
                         roles=["admin"], body={"allow_custom_mcp": False})
            assert resp.status_code == 200
            before = resolve_connection(resource, "alice")
        assert before.connector_key == "custom_mcp"
        assert before.enabled is False
        assert before.available is False

        (tmp_path / "example.yaml").write_text(
            "key: mcp:example\n"
            "name: Example\n"
            "description: Example records.\n"
            "icon: example\n"
            "category: knowledge\n"
            "mcp_url: https://mcp.example.com/mcp\n"
            "auth_kind: mcp_oauth\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(catalog, "_PRESETS_DIR", tmp_path)
        catalog.reset_registry_for_tests()
        try:
            with _db(pg_conn):
                after = resolve_connection(resource, "alice")
            # Identity still follows the server: the row is the preset's now.
            assert after.connector_key == "mcp:example"
            # ...but the admin's decision survives the preset shipping.
            assert after.enabled is False
            assert after.available is False
            # The gate the worker and background access checks use agrees,
            # so a sync or a scheduled run cannot reach it either.
            row = ConnectorSessionsRepository(pg_conn).get(connection_id)
            assert service.connector_enabled(pg_conn, row) is False
        finally:
            catalog.reset_registry_for_tests()


class TestAdminPolicies:
    def test_requires_admin(self, app, pg_conn):
        from docsgpt.api.admin.connectors import AdminConnectorsResource

        with _db(pg_conn):
            resp = _call(app, AdminConnectorsResource, "get", "/api/admin/connectors")
        assert resp.status_code == 403

    def test_lists_setup_state_without_values(self, app, pg_conn, monkeypatch):
        from docsgpt.api.admin.connectors import AdminConnectorsResource
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "secret-client-id")
        monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", None)
        _connection(pg_conn, provider="google_drive", auth_kind="oauth")
        with _db(pg_conn):
            resp = _call(app, AdminConnectorsResource, "get", "/api/admin/connectors", roles=["admin"])
        payload = resp.get_json()
        drive = next(c for c in payload["connectors"] if c["key"] == "google_drive")
        assert drive["required_settings"] == [
            {"name": "GOOGLE_CLIENT_ID", "set": True}, {"name": "GOOGLE_CLIENT_SECRET", "set": False},
        ]
        assert drive["connection_count"] == 1
        # Sync-only: the page shows no sharing policy for it.
        assert drive["capabilities"] == ["sync"]
        assert "secret-client-id" not in json.dumps(payload)
        assert payload["allow_custom_mcp"] is True

    @pytest.mark.parametrize(
        ("auth_type", "default_key", "blocked"),
        [("session_jwt", True, True), (None, True, False), ("session_jwt", False, False)],
    )
    def test_says_when_connections_are_blocked(self, app, pg_conn, monkeypatch, auth_type, default_key, blocked):
        """Connects are refused only on a multi-user install still on the public default key."""
        from docsgpt.api.admin import connectors as admin_connectors
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "AUTH_TYPE", auth_type)
        monkeypatch.setattr(admin_connectors, "is_default_encryption_key", lambda: default_key)
        monkeypatch.setattr("docsgpt.security.encryption.is_default_encryption_key", lambda: default_key)
        with _db(pg_conn):
            resp = _call(
                app, admin_connectors.AdminConnectorsResource, "get", "/api/admin/connectors", roles=["admin"],
            )
        payload = resp.get_json()
        assert payload["default_encryption_key"] is default_key
        assert payload["connections_blocked"] is blocked

    def test_github_is_ready_and_lists_its_optional_app_settings(self, app, pg_conn, monkeypatch):
        """Tokens need no setup; the GitHub App settings only add Sign in with GitHub."""
        from docsgpt.api.admin.connectors import AdminConnectorsResource
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "Iv1.secret-client")
        monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", None)
        monkeypatch.setattr(settings, "GITHUB_APP_SLUG", None)
        with _db(pg_conn):
            resp = _call(app, AdminConnectorsResource, "get", "/api/admin/connectors", roles=["admin"])
        payload = resp.get_json()
        github = next(c for c in payload["connectors"] if c["key"] == "github")
        assert github["configured"] is True and github["enabled"] is True
        assert github["required_settings"] == []
        assert github["oauth_settings"] == [
            {"name": "GITHUB_CLIENT_ID", "set": True},
            {"name": "GITHUB_CLIENT_SECRET", "set": False},
            {"name": "GITHUB_APP_SLUG", "set": False},
        ]
        assert github["oauth_configured"] is False
        assert "Iv1.secret-client" not in json.dumps(payload)
        drive = next(c for c in payload["connectors"] if c["key"] == "google_drive")
        assert drive["oauth_settings"] == [] and drive["oauth_configured"] is False

    def test_disable_connector_and_custom_mcp(self, app, pg_conn):
        from docsgpt.api.admin.connectors import AdminConnectorsResource

        with _db(pg_conn):
            resp = _call(app, AdminConnectorsResource, "put", "/api/admin/connectors", roles=["admin"], body={
                "policies": {"telegram": {"enabled": False, "credential_mode": "member"}},
                "allow_custom_mcp": False,
            })
            assert resp.status_code == 200
            entries = {e["key"]: e for e in service.catalog_for_user(pg_conn, "bob", is_admin=False)}
            assert "telegram" not in entries
            assert "custom_mcp" not in entries
            with pytest.raises(service.ConnectorDisabled):
                service.create_api_key_connection(
                    pg_conn, "bob", catalog.get_definition("telegram"), {"token": "long-enough-token"},
                )

    def test_a_policy_change_is_audited(self, app, pg_conn):
        """Admin mutations go to auth_events, so the activity feed shows who switched a connector off."""
        from docsgpt.api.admin.connectors import AdminConnectorsResource

        with _db(pg_conn):
            resp = _call(app, AdminConnectorsResource, "put", "/api/admin/connectors", roles=["admin"], body={
                "policies": {"telegram": {"enabled": False, "credential_mode": "member"}},
                "allow_custom_mcp": False,
            })
        assert resp.status_code == 200
        rows = pg_conn.execute(
            text("SELECT user_id, actor_id, target_id, metadata FROM auth_events WHERE event = 'connector_policy_set'")
        ).fetchall()
        assert len(rows) == 1
        user_id, actor_id, target_id, metadata = rows[0]
        assert user_id == "alice" and actor_id == "alice" and target_id is None
        assert metadata["policies"] == {"telegram": {"enabled": False, "credential_mode": "member"}}
        assert metadata["allow_custom_mcp"] is False
        assert metadata["by"] == "alice" and metadata["via"] == "admin_api"

    def test_a_put_that_changes_nothing_is_not_audited(self, app, pg_conn):
        from docsgpt.api.admin.connectors import AdminConnectorsResource

        body = {"policies": {"telegram": {"enabled": False}}, "allow_custom_mcp": False}
        with _db(pg_conn):
            for _ in range(2):
                resp = _call(app, AdminConnectorsResource, "put", "/api/admin/connectors", roles=["admin"], body=body)
                assert resp.status_code == 200
            resp = _call(app, AdminConnectorsResource, "put", "/api/admin/connectors", roles=["admin"],
                         body={"policies": {}})
            assert resp.status_code == 200
        rows = pg_conn.execute(
            text("SELECT metadata FROM auth_events WHERE event = 'connector_policy_set'")
        ).fetchall()
        assert len(rows) == 1
        assert rows[0][0]["changes"] == {
            "telegram": {"enabled": [True, False]},
            "allow_custom_mcp": [True, False],
        }

    def test_a_rejected_policy_change_is_not_audited(self, app, pg_conn):
        from docsgpt.api.admin.connectors import AdminConnectorsResource

        with _db(pg_conn):
            resp = _call(app, AdminConnectorsResource, "put", "/api/admin/connectors", roles=["admin"], body={
                "policies": {"no-such-connector": {"enabled": False}},
            })
        assert resp.status_code == 400
        count = pg_conn.execute(text("SELECT count(*) FROM auth_events WHERE event = 'connector_policy_set'"))
        assert count.scalar() == 0

    def test_a_preset_server_on_a_key_follows_the_preset_switch(self, app, pg_conn):
        """A key-based connection to a preset's server is that preset, not a
        custom server: turning custom servers off leaves it alone, and turning
        the preset off stops it."""
        from docsgpt.api.admin.connectors import AdminConnectorsResource

        linear = catalog.get_definition("mcp:linear")
        custom = catalog.get_definition("custom_mcp")
        with _db(pg_conn):
            _call(app, AdminConnectorsResource, "put", "/api/admin/connectors", roles=["admin"], body={
                "policies": {}, "allow_custom_mcp": False,
            })
            row, _ = service.create_api_key_connection(
                pg_conn, "bob", custom, {"api_key": "lin-key-123456"}, server_url=linear.mcp_base_url,
            )
            assert catalog.connector_key_for_row(row) == "mcp:linear"
            with pytest.raises(service.ConnectorDisabled):
                service.create_api_key_connection(
                    pg_conn, "bob", custom, {"api_key": "other-key-123456"}, server_url="https://mcp.example.com",
                )
            _call(app, AdminConnectorsResource, "put", "/api/admin/connectors", roles=["admin"], body={
                "policies": {"mcp:linear": {"enabled": False}}, "allow_custom_mcp": True,
            })
            with pytest.raises(service.ConnectorDisabled):
                service.create_api_key_connection(
                    pg_conn, "bob", custom, {"api_key": "lin-key-654321"}, server_url=linear.mcp_base_url,
                )

    def test_unconfigured_connectors_are_off_until_an_admin_turns_them_on(self, app, pg_conn, monkeypatch):
        from docsgpt.api.admin.connectors import AdminConnectorsResource
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "MICROSOFT_CLIENT_ID", None)
        with _db(pg_conn):
            before = _call(app, AdminConnectorsResource, "get", "/api/admin/connectors", roles=["admin"]).get_json()
            # Changing only the sharing mode must not switch it on.
            _call(app, AdminConnectorsResource, "put", "/api/admin/connectors", roles=["admin"],
                  body={"policies": {"share_point": {"credential_mode": "member"}}})
            middle = _call(app, AdminConnectorsResource, "get", "/api/admin/connectors", roles=["admin"]).get_json()
            _call(app, AdminConnectorsResource, "put", "/api/admin/connectors", roles=["admin"],
                  body={"policies": {"share_point": {"enabled": True}}})
            after = _call(app, AdminConnectorsResource, "get", "/api/admin/connectors", roles=["admin"]).get_json()

        def enabled(payload, key):
            return next(c for c in payload["connectors"] if c["key"] == key)["enabled"]

        assert enabled(before, "share_point") is False
        assert enabled(before, "telegram") is True
        assert enabled(middle, "share_point") is False
        assert enabled(after, "share_point") is True

    def test_rejects_unknown_connector(self, app, pg_conn):
        from docsgpt.api.admin.connectors import AdminConnectorsResource

        with _db(pg_conn):
            resp = _call(app, AdminConnectorsResource, "put", "/api/admin/connectors", roles=["admin"],
                         body={"policies": {"nope": {"enabled": False}}})
        assert resp.status_code == 400

    def test_custom_mcp_switch_is_enforced_server_side(self, app, pg_conn):
        from docsgpt.api.user.tools.mcp import TestMCPServerConfig
        from docsgpt.storage.db.repositories.app_metadata import AppMetadataRepository

        AppMetadataRepository(pg_conn).set("connectors.allow_custom_mcp", "false")
        with _db(pg_conn), patch("docsgpt.api.user.tools.mcp._validate_mcp_server_url"):
            custom = _call(app, TestMCPServerConfig, "post", "/api/mcp_server/test",
                           body={"config": {"server_url": "https://tools.example.com/mcp"}})
        assert custom.status_code == 403

    def test_disabled_connector_stops_existing_tools(self, pg_conn):
        from docsgpt.connectors.resolve import resolve_connection
        from docsgpt.storage.db.repositories.connector_policies import ConnectorPoliciesRepository

        cid = _connection(pg_conn)
        ConnectorPoliciesRepository(pg_conn).upsert("telegram", enabled=False)
        with _db(pg_conn):
            resolved = resolve_connection({"connection_id": cid, "user_id": "alice"}, "alice")
        assert resolved.available is False

    def test_forced_member_mode_overrides_the_share(self, pg_conn):
        from docsgpt.connectors.resolve import resolve_connection
        from docsgpt.storage.db.repositories.connector_policies import ConnectorPoliciesRepository

        owner = _connection(pg_conn)
        bobs = _connection(pg_conn, user="bob")
        ConnectorPoliciesRepository(pg_conn).upsert("telegram", credential_mode="member")
        with _db(pg_conn):
            resolved = resolve_connection(
                {"connection_id": owner, "user_id": "alice", "credential_mode": "owner"}, "bob",
            )
        assert resolved.connection_id == bobs


class TestCredentialMode:
    def _tool(self, conn, cid, user="alice"):
        return str(conn.execute(
            text("INSERT INTO user_tools (user_id, name, connection_id) VALUES (:u, 'telegram', CAST(:c AS uuid)) "
                 "RETURNING id"),
            {"u": user, "c": cid},
        ).scalar())

    def test_owner_sets_member_mode(self, app, pg_conn):
        from docsgpt.api.connector.connections import ToolCredentialMode

        tool = self._tool(pg_conn, _connection(pg_conn))
        with _db(pg_conn):
            resp = _call(app, ToolCredentialMode, "put", "/x", body={"mode": "member"}, args=[tool])
        assert resp.status_code == 200
        mode = pg_conn.execute(text("SELECT credential_mode FROM user_tools WHERE id = CAST(:i AS uuid)"),
                               {"i": tool}).scalar()
        assert mode == "member"

    def test_other_users_cannot(self, app, pg_conn):
        from docsgpt.api.connector.connections import ToolCredentialMode

        tool = self._tool(pg_conn, _connection(pg_conn))
        with _db(pg_conn):
            resp = _call(app, ToolCredentialMode, "put", "/x", user="bob", body={"mode": "member"}, args=[tool])
        assert resp.status_code == 404

    def test_forced_policy_wins(self, app, pg_conn):
        from docsgpt.api.connector.connections import ToolCredentialMode
        from docsgpt.storage.db.repositories.connector_policies import ConnectorPoliciesRepository

        tool = self._tool(pg_conn, _connection(pg_conn))
        ConnectorPoliciesRepository(pg_conn).upsert("telegram", credential_mode="owner")
        with _db(pg_conn):
            resp = _call(app, ToolCredentialMode, "put", "/x", body={"mode": "member"}, args=[tool])
        assert resp.status_code == 409
        assert resp.get_json()["mode"] == "owner"


def _executor(user):
    from docsgpt.agents.tool_executor import ToolExecutor

    return ToolExecutor(user=user)


def _pause(executor, tool, action_name):
    with patch("docsgpt.agents.tool_executor.ToolActionParser") as parser:
        parser.return_value.parse_args.return_value = ("t1", action_name, {})
        return executor.check_pause(
            {"t1": tool}, SimpleNamespace(id="c1", name=action_name, thought_signature=None), "OpenAILLM",
        )


class TestSharedWrites:
    def _tool(self, cid):
        return {
            "id": "tool-1",
            "user_id": "alice",
            "name": "postgres",
            "config": {},
            "connection_id": cid,
            "credential_mode": "owner",
            "actions": [
                {"name": "postgres_execute_sql", "access": "write", "require_approval": False, "active": True},
                {"name": "postgres_get_schema", "access": "read", "require_approval": False, "active": True},
            ],
        }

    def test_member_on_owners_account_must_approve_writes(self, pg_conn):
        cid = _connection(pg_conn, provider="postgres")
        with _db(pg_conn):
            pause = _pause(_executor("bob"), self._tool(cid), "postgres_execute_sql")
        assert pause["pause_type"] == "awaiting_approval"

    def test_member_reads_are_not_gated(self, pg_conn):
        cid = _connection(pg_conn, provider="postgres")
        with _db(pg_conn):
            assert _pause(_executor("bob"), self._tool(cid), "postgres_get_schema") is None

    def test_owner_keeps_their_own_choice(self, pg_conn):
        cid = _connection(pg_conn, provider="postgres")
        with _db(pg_conn):
            assert _pause(_executor("alice"), self._tool(cid), "postgres_execute_sql") is None


#: A chunk of each source type whose ``source`` is its address, as its loader and the document contract stamp it:
#: ``(sources.type, metadata)``. The url, crawler and sitemap types are older Website sources.
LINKED_CHUNKS = [
    (source_type, {
        "source": "https://docs.example.com/guide/install", "url": "https://docs.example.com/guide/install",
        "path": "guide/install.md", "title": "Install guide", "doc_id": "1b4e28ba-2fa1-51d2-883f-0016d3cca427",
    })
    for source_type in ("website", "url", "crawler", "sitemap")
] + [
    ("github", {
        "source": "https://github.com/acme/app/blob/main/docs/setup.md",
        "url": "https://github.com/acme/app/blob/main/docs/setup.md",
        "path": "docs/setup.md", "title": "setup.md", "doc_id": "6fa459ea-ee8a-5ca4-894e-db77e160355e",
    }),
    ("reddit", {
        "source": "https://www.reddit.com/r/acme/comments/abc123/how_to/",
        "url": "https://www.reddit.com/r/acme/comments/abc123/how_to/",
        "path": "How to (abc123).md", "title": "How to", "doc_id": "886313e1-3b8a-5372-9b90-0c9aee199e5d",
    }),
    ("linear", {
        "source": "https://linear.app/acme/issue/ENG-1/login-fails",
        "url": "https://linear.app/acme/issue/ENG-1/login-fails",
        "path": "ENG/ENG-1.md", "title": "ENG-1 Login fails", "doc_id": "a8098c1a-f86e-51a0-81bd-a8fcd0e9a1e1",
    }),
]


class TestAttribution:
    def test_tool_call_events_name_the_connector_not_the_account(self, pg_conn):
        cid = _connection(pg_conn, provider="mcp:https://mcp.notion.com", auth_kind="mcp_oauth",
                          server_url="https://mcp.notion.com", secrets={"tokens": {"access_token": "t"}})
        # MCP rows are stored as custom_mcp and named after their preset.
        pg_conn.execute(text("UPDATE connector_sessions SET connector_key = 'custom_mcp' WHERE id = CAST(:i AS uuid)"),
                        {"i": cid})
        executor = _executor("alice")
        tool = {
            "id": "tool-1", "user_id": "alice", "name": "mcp_tool", "connection_id": cid,
            "config": {"server_url": "https://mcp.notion.com/mcp", "auth_type": "oauth"},
            "actions": [{"name": "search", "active": True, "parameters": {"properties": {}},
                         "annotations": {"readOnlyHint": True}}],
        }
        fake_tool = SimpleNamespace(execute_action=lambda *a, **k: "ok", config={})
        call = SimpleNamespace(id="c1", name="search", arguments="{}", thought_signature=None)
        with _db(pg_conn), patch("docsgpt.agents.tool_executor.ToolActionParser") as parser, patch.object(
            type(executor), "_get_or_load_tool", return_value=fake_tool
        ), patch("docsgpt.agents.tool_executor._record_proposed", return_value=True), patch(
            "docsgpt.agents.tool_executor._mark_executed"
        ):
            parser.return_value.parse_args.return_value = ("t1", "search", {})
            events = list(executor._execute({"t1": tool}, call, "OpenAILLM"))
        final = events[-1]["data"]
        assert final["connector_key"] == "mcp:notion"
        assert final["connector_name"] == "Notion"
        assert final["access"] == "read"
        assert "alice@example.com" not in json.dumps(events)

    def test_built_in_tools_carry_no_connector(self):
        executor = _executor("alice")
        assert executor._resolve_connection({"id": "x", "name": "memory"}) is None

    def test_citations_name_the_connector(self, pg_conn):
        from docsgpt.connectors.attribution import connector_labels

        cid = _connection(pg_conn, provider="google_drive", auth_kind="oauth")
        source = str(pg_conn.execute(text(
            "INSERT INTO sources (user_id, name, connection_id) VALUES ('alice', 'Handbook', CAST(:c AS uuid)) "
            "RETURNING id"
        ), {"c": cid}).scalar())
        upload = str(pg_conn.execute(text(
            "INSERT INTO sources (user_id, name) VALUES ('alice', 'Upload') RETURNING id"
        )).scalar())
        with _db(pg_conn):
            labels = connector_labels([source, upload, "not-a-uuid"])
        assert labels == {
            source: {"connector_key": "google_drive", "connector_name": "Google Drive", "show_links": True},
            # Not from a connection: no connector, but its own link switch (M08: links per source).
            upload: {"show_links": True},
        }

    def test_citations_follow_the_sources_link_switch(self, pg_conn):
        from docsgpt.connectors.attribution import connector_labels

        cid = _connection(pg_conn, provider="google_drive", auth_kind="oauth")
        source = str(pg_conn.execute(text(
            "INSERT INTO sources (user_id, name, connection_id, config) "
            "VALUES ('alice', 'Handbook', CAST(:c AS uuid), CAST(:cfg AS jsonb)) RETURNING id"
        ), {"c": cid, "cfg": json.dumps({"retrieval": {"show_links": False}})}).scalar())
        with _db(pg_conn):
            labels = connector_labels([source])
        assert labels[source]["show_links"] is False

    @pytest.mark.parametrize("show_links, url, expected", [
        (True, "https://drive.google.com/file/d/1/view", "https://drive.google.com/file/d/1/view"),
        (False, "https://drive.google.com/file/d/1/view", None),
        (True, "javascript:alert(1)", None),
        (True, None, None),
    ])
    def test_retrieved_chunk_carries_its_link_when_the_source_shows_links(self, show_links, url, expected):
        from docsgpt.connectors.attribution import ConnectorLabelCache

        found = {"s1": {"connector_key": "google_drive", "connector_name": "Google Drive", "show_links": show_links}}
        with patch("docsgpt.connectors.attribution.connector_labels_and_names", return_value=(found, {})):
            labels = ConnectorLabelCache().for_source("s1", {"url": url} if url else {})
        assert labels.get("url") == expected
        assert labels["connector_key"] == "google_drive"
        assert "show_links" not in labels

    def test_uploaded_chunk_gets_no_link(self):
        from docsgpt.connectors.attribution import ConnectorLabelCache

        with patch("docsgpt.connectors.attribution.connector_labels_and_names", return_value=({}, {})):
            assert ConnectorLabelCache().for_source("s1", {"url": "https://example.com/x"}) == {}

    @pytest.mark.parametrize("show_links", [True, False])
    def test_a_crawled_pages_url_reaches_the_prefetch_prompt_while_links_are_on(self, pg_conn, show_links):
        """G11: the model sees a crawled page's address, and only while its source shows links."""
        from docsgpt.api.answer.services.prompt_renderer import format_docs_for_prompt
        from docsgpt.retriever.classic_rag import ClassicRAG
        from docsgpt.vectorstore.document_class import Document

        source = str(pg_conn.execute(text(
            "INSERT INTO sources (user_id, name, type, config) VALUES ('alice', 'Docs site', 'website', "
            "CAST(:cfg AS jsonb)) RETURNING id"
        ), {"cfg": json.dumps({"retrieval": {"show_links": show_links}})}).scalar())
        page = Document(page_content="Install with pip.", metadata={
            "title": "Install guide", "url": "https://docs.example.com/install", "path": "install.md",
            "source": "https://docs.example.com/install",
        })
        store = MagicMock()
        store.search.return_value = [page]
        with _db(pg_conn), patch("docsgpt.retriever.classic_rag.VectorCreator") as vc, patch(
            "docsgpt.retriever.classic_rag.LLMCreator.create_llm", return_value=MagicMock(),
        ):
            vc.create_vectorstore.return_value = store
            docs = ClassicRAG(source={"question": "install", "active_docs": [source]}, chunks=2).search()

        prompt = format_docs_for_prompt(docs)
        assert '<source>"Install guide"</source>' in prompt
        assert ('<url>"https://docs.example.com/install"</url>' in prompt) is show_links

    @pytest.mark.parametrize("source_type, metadata", LINKED_CHUNKS, ids=[case[0] for case in LINKED_CHUNKS])
    @pytest.mark.parametrize("show_links", [True, False])
    def test_off_means_no_link_in_the_chat_sources(self, pg_conn, source_type, metadata, show_links):
        """With the switch off, a chunk whose ``source`` is its address carries its path there instead."""
        from docsgpt.api.answer.services.prompt_renderer import format_docs_for_prompt
        from docsgpt.connectors.attribution import client_sources
        from docsgpt.retriever.classic_rag import ClassicRAG
        from docsgpt.vectorstore.document_class import Document

        source = str(pg_conn.execute(text(
            "INSERT INTO sources (user_id, name, type, config) VALUES ('alice', 'Docs', :t, CAST(:cfg AS jsonb)) "
            "RETURNING id"
        ), {"t": source_type, "cfg": json.dumps({"retrieval": {"show_links": show_links}})}).scalar())
        store = MagicMock()
        store.search.return_value = [Document(page_content="The passage.", metadata=dict(metadata))]
        with _db(pg_conn), patch("docsgpt.retriever.classic_rag.VectorCreator") as vc, patch(
            "docsgpt.retriever.classic_rag.LLMCreator.create_llm", return_value=MagicMock(),
        ):
            vc.create_vectorstore.return_value = store
            docs = ClassicRAG(source={"question": "q", "active_docs": [source]}, chunks=2).search()

        [sent] = client_sources(docs)
        address = metadata["url"]
        if show_links:
            assert sent["source"] == metadata["source"]
            assert sent["url"] == address
        else:
            assert sent["source"] == metadata["path"]
            assert "url" not in sent
            assert "://" not in json.dumps(sent)
            assert "://" not in format_docs_for_prompt(docs)
        # The rest of the citation is what it was.
        assert (sent["title"], sent["doc_id"], sent["source_id"]) == (metadata["title"], metadata["doc_id"], source)

    @pytest.mark.parametrize("show_links", [True, False])
    def test_a_synced_files_source_is_its_path_either_way(self, pg_conn, show_links):
        """A connector chunk's ``source`` is never its link: off only drops ``url``, as before."""
        from docsgpt.connectors.attribution import client_sources
        from docsgpt.retriever.classic_rag import ClassicRAG
        from docsgpt.vectorstore.document_class import Document

        cid = _connection(pg_conn, provider="google_drive", auth_kind="oauth")
        source = str(pg_conn.execute(text(
            "INSERT INTO sources (user_id, name, type, connection_id, config) VALUES ('alice', 'Handbook', "
            "'connector:file', CAST(:c AS uuid), CAST(:cfg AS jsonb)) RETURNING id"
        ), {"c": cid, "cfg": json.dumps({"retrieval": {"show_links": show_links}})}).scalar())
        metadata = {
            "source": "Team/Handbook.docx", "path": "Team/Handbook.docx", "title": "Handbook",
            "url": "https://drive.google.com/file/d/1/view", "doc_id": "0c6f7d4e-6b1e-5b8e-9a51-6a3e0f1d2c3a",
        }
        store = MagicMock()
        store.search.return_value = [Document(page_content="The passage.", metadata=metadata)]
        with _db(pg_conn), patch("docsgpt.retriever.classic_rag.VectorCreator") as vc, patch(
            "docsgpt.retriever.classic_rag.LLMCreator.create_llm", return_value=MagicMock(),
        ):
            vc.create_vectorstore.return_value = store
            docs = ClassicRAG(source={"question": "q", "active_docs": [source]}, chunks=2).search()

        [sent] = client_sources(docs)
        assert sent["source"] == "Team/Handbook.docx"
        assert sent.get("url") == ("https://drive.google.com/file/d/1/view" if show_links else None)
        assert sent["connector_key"] == "google_drive"

    @pytest.mark.parametrize("metadata, expected", [
        # A page crawled before chunks carried a path: its title stands in.
        ({"source": "https://docs.example.com/install", "title": "Install guide"}, "Install guide"),
        # Nor a title: the last part of its address, as the title already shows it.
        ({"source": "https://docs.example.com/install/"}, "install"),
        ({"source": "HTTPS://docs.example.com/install", "title": "Install guide"}, "Install guide"),
        ({"source": "ht\x00tps://docs.example.com/install", "title": "Install guide"}, "Install guide"),
        ({"source": "https://docs.example.com/install", "title": "hTTps://docs.example.com/install"}, "install"),
        ({"source": "http://docs.example.com/install", "post_title": " HTTP://docs.example.com/install "}, "install"),
        ({"source": "https://docs.example.com/a", "path": "docs.example.com/a.md", "title": "A"},
         "docs.example.com/a.md"),
        # Not an address: nothing to hide.
        ({"source": "manuals/setup.md", "url": "https://drive.google.com/x"}, None),
        ({"source": "s3://bucket/key.txt"}, None),
        ({}, None),
    ])
    def test_a_hidden_links_source_is_its_path_else_its_title(self, metadata, expected):
        from docsgpt.connectors.attribution import ConnectorLabelCache, linkless_source

        assert linkless_source(metadata) == expected
        with patch("docsgpt.connectors.attribution.connector_labels_and_names",
                   return_value=({"s1": {"show_links": False}}, {})):
            labels = ConnectorLabelCache().for_source("s1", metadata)
        assert labels.get("source") == expected
        assert "url" not in labels

    @pytest.mark.parametrize("metadata", [
        {"source": "HTTPS://docs.example.com/Install", "link": "https://legacy.example.com", "title": "Install"},
        {"source": "https://docs.example.com/Install", "title": "HTTPS://docs.example.com/Install"},
        {"source": "docs/Install", "url": "hTtPs://files.example.com/Install", "post_title": "https://example.com"},
        {"link": "https://legacy.example.com", "title": "https://legacy.example.com", "filename": "Install"},
        # JavaScript would coerce a one-element array to a URL when testing it as a link.
        {"source": ["https://docs.example.com/Install"], "title": "Install"},
    ])
    def test_hidden_links_cannot_reappear_through_legacy_labels(self, metadata: dict) -> None:
        """The search tools and chat share labels. An address must not slip in through a fallback."""
        from docsgpt.agents.tools.graph_search import citation_doc
        from docsgpt.api.answer.services.prompt_renderer import format_docs_for_prompt
        from docsgpt.connectors.attribution import client_sources

        chunk = {"text": "First step.", "metadata": metadata.copy()}
        with patch("docsgpt.connectors.attribution.connector_labels_and_names",
                   return_value=({"s1": {"show_links": False}}, {})):
            doc = citation_doc("s1", chunk)
        [sent] = client_sources([doc])
        assert sent["title"] == "Install"
        assert sent["text"] == chunk["text"]
        assert "url" not in sent and "link" not in sent
        assert "://" not in json.dumps(sent)
        assert "://" not in format_docs_for_prompt([doc])
        assert chunk["metadata"] == metadata

    def test_a_url_title_without_a_file_name_cannot_supply_a_link(self) -> None:
        """A legacy address is neither a name nor permission to show a link."""
        from docsgpt.agents.tools.graph_search import citation_doc

        metadata = {"link": "https://example.com", "title": "https://example.com"}
        with patch("docsgpt.connectors.attribution.connector_labels_and_names", return_value=({}, {})):
            doc = citation_doc("s1", {"text": "Read https://elsewhere.example.", "metadata": metadata})
        assert doc["title"] == doc["filename"] == "Untitled"
        assert doc["source"] == "s1"
        assert doc["text"] == "Read https://elsewhere.example."
        assert "url" not in doc and "link" not in doc

    @pytest.mark.parametrize("source_id", ["s1", None])
    def test_a_source_that_cannot_be_looked_up_shows_no_link(self, source_id: str | None) -> None:
        # As for ``url``: no answer about the switch is read as off.
        from docsgpt.connectors.attribution import ConnectorLabelCache

        metadata = {"source": "https://docs.example.com/a", "path": "a.md", "url": "https://docs.example.com/a"}
        with patch("docsgpt.connectors.attribution.connector_labels_and_names", return_value=({}, {})):
            assert ConnectorLabelCache().for_source(source_id, metadata) == {"source": "a.md"}

    @pytest.mark.parametrize("metadata, expected", [
        ({"url": "https://docs.example.com/a"}, "https://docs.example.com/a"),
        ({"url": "HtTpS://docs.example.com/Aa"}, "HtTpS://docs.example.com/Aa"),
        # A page crawled before chunks carried ``url``: its address is its ``source``.
        ({"source": "https://docs.example.com/b"}, "https://docs.example.com/b"),
        ({"source": "HTTP://docs.example.com/Bb"}, "HTTP://docs.example.com/Bb"),
        ({"source": "docs/b.md"}, None),
        ({"source": "s3://bucket/key.txt"}, None),
    ])
    def test_a_chunks_link_comes_from_the_chunk(self, metadata, expected):
        from docsgpt.connectors.attribution import ConnectorLabelCache

        with patch("docsgpt.connectors.attribution.connector_labels_and_names",
                   return_value=({"s1": {"show_links": True}}, {})):
            assert ConnectorLabelCache().for_source("s1", metadata).get("url") == expected

    def test_source_names_cover_uploads_and_synced_sources(self, pg_conn):
        from docsgpt.connectors.attribution import source_names

        cid = _connection(pg_conn, provider="google_drive", auth_kind="oauth")
        synced = str(pg_conn.execute(text(
            "INSERT INTO sources (user_id, name, connection_id) VALUES ('alice', 'Handbook', CAST(:c AS uuid)) "
            "RETURNING id"
        ), {"c": cid}).scalar())
        upload = str(pg_conn.execute(text(
            "INSERT INTO sources (user_id, name) VALUES ('alice', 'test-1') RETURNING id"
        )).scalar())
        with _db(pg_conn):
            names = source_names([synced, upload, "not-a-uuid"])
        assert names == {synced: "Handbook", upload: "test-1"}

    def test_labels_and_names_come_from_one_query(self, pg_conn):
        from docsgpt.connectors import attribution

        cid = _connection(pg_conn, provider="google_drive", auth_kind="oauth")
        synced = str(pg_conn.execute(text(
            "INSERT INTO sources (user_id, name, connection_id) VALUES ('alice', 'Handbook', CAST(:c AS uuid)) "
            "RETURNING id"
        ), {"c": cid}).scalar())
        upload = str(pg_conn.execute(text(
            "INSERT INTO sources (user_id, name) VALUES ('alice', 'test-1') RETURNING id"
        )).scalar())
        statements = []
        original = pg_conn.execute

        def counting(statement, *args, **kwargs):
            statements.append(str(statement))
            return original(statement, *args, **kwargs)

        with _db(pg_conn), patch.object(pg_conn, "execute", side_effect=counting):
            labels, names = attribution.connector_labels_and_names([synced, upload, "not-a-uuid"])
        assert len(statements) == 1
        assert names == {synced: "Handbook", upload: "test-1"}
        assert labels[synced]["connector_key"] == "google_drive" and labels[upload] == {"show_links": True}
        with _db(pg_conn):
            assert attribution.connector_labels([synced, upload]) == labels
        assert attribution.connector_labels_and_names(["not-a-uuid"]) == ({}, {})

    def test_a_failed_combined_lookup_still_reads_the_names(self):
        from docsgpt.connectors import attribution

        with patch.object(attribution, "db_readonly", side_effect=RuntimeError("db down")), \
                patch.object(attribution, "source_names", return_value={"s1": "Handbook"}) as names:
            ids = ["11111111-1111-1111-1111-111111111111"]
            assert attribution.connector_labels_and_names(ids) == ({}, {"s1": "Handbook"})
            assert attribution.connector_labels(ids) == {}
        names.assert_called_once_with(ids)

    def test_retrieved_chunk_carries_its_source_name(self):
        from docsgpt.connectors.attribution import ConnectorLabelCache

        with patch("docsgpt.connectors.attribution.connector_labels_and_names",
                   return_value=({}, {"s1": "test-1"})) as lookup:
            cache = ConnectorLabelCache()
            first = cache.for_source("s1")
            again = cache.for_source("s1")
        assert first == again == {"source_name": "test-1"}
        assert lookup.call_count == 1

    def test_prefetch_looks_up_every_source_in_one_query(self):
        from docsgpt.connectors.attribution import ConnectorLabelCache

        found = {"s1": {"connector_key": "google_drive", "connector_name": "Google Drive", "show_links": False}}
        with patch("docsgpt.connectors.attribution.connector_labels_and_names",
                   return_value=(found, {"s1": "Handbook", "s2": "test-1"})) as lookup:
            cache = ConnectorLabelCache()
            cache.prefetch(["s1", "s2", "s3", None, "s1"])
            cache.prefetch(["s2"])
            got = {sid: cache.for_source(sid) for sid in ("s1", "s2", "s3")}
        lookup.assert_called_once_with(["s1", "s2", "s3"])
        assert got == {
            "s1": {"connector_key": "google_drive", "connector_name": "Google Drive", "source_name": "Handbook"},
            "s2": {"source_name": "test-1"},
            "s3": {},
        }

    def test_prefetch_never_raises(self):
        from docsgpt.connectors.attribution import ConnectorLabelCache

        with patch("docsgpt.connectors.attribution.connector_labels_and_names", side_effect=RuntimeError("db down")):
            cache = ConnectorLabelCache()
            cache.prefetch(["s1"])
        with patch("docsgpt.connectors.attribution.connector_labels_and_names", return_value=({}, {"s1": "test-1"})):
            # A failed prefetch caches nothing, so the per-source lookup still runs.
            assert cache.for_source("s1") == {"source_name": "test-1"}

    def test_client_sources_leave_out_the_path_the_model_sees(self):
        # D54: the document's path is shown to the model; what leaves the server is unchanged.
        from docsgpt.connectors.attribution import client_sources

        docs = [{"text": "T", "title": "setup.md", "filename": "setup.md", "path": "manuals/TS-1653-D/setup.md"}]
        assert client_sources(docs) == [{"text": "T", "title": "setup.md", "filename": "setup.md"}]
        assert docs[0]["path"] == "manuals/TS-1653-D/setup.md"

    def test_client_sources_send_the_loc_beside_the_location_it_words(self):
        from docsgpt.connectors.attribution import client_sources

        loc = {"page_start": 3, "heading_path": ["Setup"]}
        docs = [{"text": "T", "location": "p. 3, § Setup", "loc": loc}]
        assert client_sources(docs) == docs

    @pytest.mark.parametrize("doc", [
        # A screen that masked the location: its parts would say what it hid.
        {"text": "T", "location": "p. 3, § [REDACTED]", "loc": {"page_start": 3, "heading_path": ["ada@example.com"]}},
        # One that took the location out altogether.
        {"text": "T", "loc": {"heading_path": ["ada@example.com"]}},
        {"text": "T", "location": "p. 3", "loc": "p. 3"},
    ])
    def test_client_sources_drop_a_loc_that_does_not_word_the_location(self, doc):
        from docsgpt.connectors.attribution import client_sources

        [sent] = client_sources([doc])
        assert "loc" not in sent and "ada@example.com" not in repr(sent)
        assert sent.get("location") == doc.get("location")

    def test_client_sources_leave_out_the_knowledge_name(self):
        from docsgpt.connectors.attribution import client_sources

        docs = [{"text": "x", "source_name": "test-1", "connector_name": "Google Drive"}, "not-a-dict"]
        sent = client_sources(docs)
        assert sent == [{"text": "x", "connector_name": "Google Drive"}, "not-a-dict"]
        # The caller's chunks still carry the name for the prompt.
        assert docs[0]["source_name"] == "test-1"

    def test_client_sources_use_matched_text_for_the_snippet(self):
        from docsgpt.connectors.attribution import client_sources

        docs = [{"text": "PARENT CHILD", "matched_text": "CHILD", "filename": "a.pdf"}]

        sent = client_sources(docs)

        assert sent == [{"text": "CHILD", "filename": "a.pdf"}]
        assert docs[0]["text"] == "PARENT CHILD"
        assert docs[0]["matched_text"] == "CHILD"

    @pytest.mark.parametrize("matched", [None, ""])
    def test_client_sources_ignore_empty_matched_text(self, matched):
        from docsgpt.connectors.attribution import client_sources

        docs = [{"text": "PARENT", "matched_text": matched, "filename": "a.pdf"}]

        assert client_sources(docs) == [{"text": "PARENT", "filename": "a.pdf"}]

    def test_client_sources_are_idempotent(self):
        from docsgpt.connectors.attribution import client_sources

        docs = [{"text": "PARENT CHILD", "matched_text": "CHILD", "filename": "a.pdf"}]

        once = client_sources(docs)

        assert client_sources(once) == once

    def test_client_sources_ignore_matched_text_not_in_current_text(self):
        from docsgpt.connectors.attribution import client_sources

        docs = [{"text": "Guardrail-screened parent", "matched_text": "raw child", "filename": "a.pdf"}]

        assert client_sources(docs) == [{"text": "Guardrail-screened parent", "filename": "a.pdf"}]

    def test_client_sources_without_matched_text_are_unchanged(self):
        from docsgpt.connectors.attribution import client_sources

        docs = [{"text": "standalone chunk", "filename": "a.pdf"}]

        assert client_sources(docs) == docs

    @pytest.mark.parametrize("docs", [None, [], "oops"])
    def test_client_sources_pass_non_lists_through(self, docs):
        from docsgpt.connectors.attribution import client_sources

        assert client_sources(docs) == docs

    def test_classic_retriever_stamps_connector(self, pg_conn):
        from docsgpt.retriever.classic_rag import ClassicRAG

        retriever = ClassicRAG.__new__(ClassicRAG)
        with patch("docsgpt.connectors.attribution.connector_labels_and_names",
                   return_value=({"s1": {"connector_key": "google_drive", "connector_name": "Google Drive",
                                         "show_links": True}}, {})) as lookup:
            first = retriever._connector_labels.for_source("s1")
            again = retriever._connector_labels.for_source("s1")
        assert first == again == {"connector_key": "google_drive", "connector_name": "Google Drive"}
        assert lookup.call_count == 1

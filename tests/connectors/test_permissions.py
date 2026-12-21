"""Tests for read / write classification and permissions."""

from __future__ import annotations

import pytest

from docsgpt.connectors import permissions as p


class TestActionAccess:
    def test_explicit_access_wins(self):
        assert p.action_access("telegram", {"name": "search", "access": "write"}) == "write"

    def test_mcp_annotations(self):
        assert p.action_access("mcp_tool", {"name": "GLOBAL_QUOTE", "annotations": {"readOnlyHint": True}}) == "read"
        assert p.action_access("mcp_tool", {"name": "search", "annotations": {"destructiveHint": True}}) == "write"
        assert p.action_access("mcp_tool", {"name": "search", "annotations": {"readOnlyHint": False}}) == "write"

    @pytest.mark.parametrize(
        "action",
        [
            {"name": "delete_repo", "annotations": {"readOnlyHint": True}},
            {"name": "create_page", "annotations": {"readOnlyHint": True}},
            {"name": "search", "annotations": {"readOnlyHint": True, "destructiveHint": True}},
        ],
    )
    def test_a_read_only_hint_needs_the_name_and_destructive_hint_to_agree(self, action):
        assert p.action_access("mcp_tool", action) == "write"
        assert p.hinted_read_only(action) is False

    def test_no_hint_is_no_claim(self):
        assert p.hinted_read_only({"name": "search"}) is None
        assert p.hinted_read_only({"name": "search", "annotations": {"idempotentHint": True}}) is None

    @pytest.mark.parametrize(
        "action",
        [
            {"name": "x", "method": "POST", "annotations": {"readOnlyHint": True}},
            {"name": "x", "method": "DELETE", "access": "read"},
        ],
    )
    def test_an_api_tools_own_claims_never_make_an_unsafe_method_a_read(self, action):
        assert p.action_access("api_tool", action) == "write"

    def test_an_api_tool_get_marked_writing_writes(self):
        assert p.action_access("api_tool", {"name": "x", "method": "GET", "annotations": {"readOnlyHint": False}}) \
            == "write"
        assert p.action_access("api_tool", {"name": "x", "method": "GET", "annotations": {"readOnlyHint": True}}) \
            == "read"

    def test_api_tool_method(self):
        assert p.action_access("api_tool", {"name": "x", "method": "get"}) == "read"
        assert p.action_access("api_tool", {"name": "x", "method": "POST"}) == "write"

    @pytest.mark.parametrize(
        "name,expected",
        [("search_pages", "read"), ("list_issues", "read"), ("create_issue", "write"), ("send_message", "write")],
    )
    def test_name_heuristic(self, name, expected):
        assert p.action_access("mcp_tool", {"name": name}) == expected

    @pytest.mark.parametrize(
        "name",
        ["update_spreadsheet", "create_thread", "set_budget", "update_target", "enlist_member", "threadReply"],
    )
    def test_read_word_inside_another_word_is_not_a_read(self, name):
        assert p.action_access("mcp_tool", {"name": name}) == "write"

    @pytest.mark.parametrize(
        "name", ["get_or_create_page", "search_and_replace", "list-and-delete", "findAndUpdateRecord"]
    )
    def test_a_write_verb_wins_over_a_read_verb(self, name):
        assert p.action_access("mcp_tool", {"name": name}) == "write"

    @pytest.mark.parametrize("name", ["getSpreadsheet", "list-issues", "Search Pages", "fetchURLContent", "get"])
    def test_read_verbs_match_as_whole_words(self, name):
        assert p.action_access("mcp_tool", {"name": name}) == "read"

    @pytest.mark.parametrize(
        "tool,name", [("memory", "memory_view"), ("notes", "note_view"), ("wiki", "wiki_view")]
    )
    def test_builtin_view_actions_are_reads(self, tool, name):
        # Builtins without an explicit ``access`` fall back to the name.
        assert p.action_access(tool, {"name": name}) == "read"

    @pytest.mark.parametrize("name", ["review_pull_request", "preview_changes", "set_view"])
    def test_view_is_a_read_only_as_its_own_word(self, name):
        assert p.action_access("mcp_tool", {"name": name}) == "write"


class TestPermissions:
    def test_permission_from_flags(self):
        assert p.action_permission({"active": False, "require_approval": True}) == "off"
        assert p.action_permission({"active": True, "require_approval": True}) == "ask"
        assert p.action_permission({"active": True}) == "always"

    def test_apply_permission(self):
        assert p.apply_permission({"name": "a"}, "ask") == {"name": "a", "active": True, "require_approval": True}
        assert p.apply_permission({"name": "a"}, "off")["active"] is False
        with pytest.raises(ValueError):
            p.apply_permission({}, "sometimes")

    def test_defaults_writes_to_approval(self):
        stamped = p.apply_default_permissions(
            "mcp_tool", [{"name": "search"}, {"name": "delete_page"}]
        )
        assert stamped[0] == {"name": "search", "access": "read"}
        assert stamped[1]["access"] == "write" and stamped[1]["require_approval"] is True

    def test_defaults_turn_off_actions_outside_enabled(self):
        read_only = {"readOnlyHint": True}
        stamped = p.apply_default_permissions(
            "mcp_tool",
            [{"name": "GLOBAL_QUOTE", "annotations": read_only}, {"name": "MACDEXT", "annotations": read_only}],
            enabled=("GLOBAL_QUOTE",),
        )
        assert p.action_permission(stamped[0]) == "always"
        assert p.action_permission(stamped[1]) == "off"
        assert stamped[1]["access"] == "read"

    def test_defaults_without_enabled_leave_every_action_on(self):
        stamped = p.apply_default_permissions("mcp_tool", [{"name": "search"}, {"name": "list_pages"}])
        assert all(p.action_permission(action) == "always" for action in stamped)


class TestMcpResave:
    def test_existing_choices_and_pins_survive_new_discovery(self) -> None:
        """Match by name, keep the fresh schema and leave new actions at their preset defaults."""
        config = {"server_url": "https://example.com/mcp"}
        tool = {"config": config, "actions": [
            {"name": "removed"},
            {"name": "get_item", "active": True, "require_approval": True, "parameters": {
                "properties": {"team": {"filled_by_llm": False, "value": "ENG"}},
            }},
            {"name": "search", "active": False},
            {"name": "submit", "active": True, "access": "write", "require_approval": True},
        ]}
        fresh = p.apply_default_permissions("mcp_tool", [
            {"name": "submit"}, {"name": "search"}, {"name": "new"},
            {"name": "get_item", "parameters": {"properties": {"team": {"type": "string"}}}},
        ], ["search", "get_item"])

        saved = p.mcp_actions_for_save(tool, config, fresh)

        assert [a["name"] for a in saved] == ["submit", "search", "new", "get_item"]
        assert [p.action_permission(a) for a in saved] == ["ask", "off", "off", "ask"]
        assert saved[-1]["parameters"]["properties"]["team"] == {
            "type": "string", "value": "ENG", "filled_by_llm": False,
        }
        assert fresh[0]["active"] is False

    @pytest.mark.parametrize("change", [{"server_url": "https://example.com/other"}, {"auth_type": "bearer"}])
    def test_a_different_server_or_auth_keeps_its_defaults(self, change: dict) -> None:
        """A matching action name alone cannot authorize a different connection."""
        config = {"server_url": "https://example.com/mcp", "auth_type": "none"}
        tool = {"config": config, "actions": [{
            "name": "submit", "access": "write", "require_approval": False,
            "parameters": {"properties": {"team": {"filled_by_llm": False, "value": "ENG"}}},
        }]}
        fresh = p.apply_default_permissions("mcp_tool", [{
            "name": "submit", "parameters": {"properties": {"team": {"type": "string"}}},
        }])
        saved = p.mcp_actions_for_save(tool, {**config, **change}, fresh)[0]
        assert p.action_permission(saved) == "ask"
        assert "value" not in saved["parameters"]["properties"]["team"]

    @pytest.mark.parametrize("active,expected", [(True, "ask"), (False, "off")])
    def test_a_read_becoming_a_write_needs_approval(self, active: bool, expected: str) -> None:
        """Rediscovery cannot turn an allowed read into an automatically allowed write."""
        config = {"server_url": "https://example.com/mcp"}
        tool = {"config": config, "actions": [{
            "name": "get_item", "access": "read", "active": active, "require_approval": False,
        }]}
        fresh = p.apply_default_permissions("mcp_tool", [{"name": "get_item", "access": "write"}], ["other"])
        assert p.action_permission(p.mcp_actions_for_save(tool, config, fresh)[0]) == expected

    def test_write_needs_explicit_saved_choice_to_skip_approval(self) -> None:
        """Preserve an explicit choice while legacy writes without a flag still ask."""
        config = {"server_url": "https://example.com/mcp"}
        tool = {"config": config, "actions": [
            {"name": "send", "access": "write", "require_approval": False},
            {"name": "submit", "access": "write"},
        ]}
        fresh = p.apply_default_permissions("mcp_tool", [{"name": "send"}, {"name": "submit"}])
        assert [p.action_permission(a) for a in p.mcp_actions_for_save(tool, config, fresh)] == ["always", "ask"]

    @pytest.mark.parametrize("old_headers,new_headers", [
        ({"X-Tenant": "one"}, {}), ({}, {"X-Tenant": "two"}), ({"X-Tenant": "one"}, {"X-Tenant": "two"}),
    ])
    def test_custom_headers_can_identify_an_account(self, old_headers: dict, new_headers: dict) -> None:
        """Headers can select another principal even when no explicit auth mode was selected."""
        config = {"server_url": "https://example.com/mcp", "auth_type": "none"}
        tool = {"config": {**config, "headers": old_headers}, "actions": [
            {"name": "submit", "access": "write", "require_approval": False},
        ]}
        fresh = p.apply_default_permissions("mcp_tool", [{"name": "submit"}])
        saved = p.mcp_actions_for_save(tool, {**config, "headers": new_headers}, fresh)
        assert p.action_permission(saved[0]) == "ask"

    @pytest.mark.parametrize("change", [
        {"parameters": {"properties": {"recipient": {"type": "string"}}}},
        {"description": "Submit for the entire workspace"},
        {"annotations": {"destructiveHint": True}},
    ])
    def test_rediscovered_write_contract_requires_approval(self, change: dict) -> None:
        """The same action name can now write to a different scope."""
        config = {"server_url": "https://example.com/mcp"}
        tool = {"config": config, "actions": [{"name": "submit", "access": "write", "require_approval": False}]}
        fresh = p.apply_default_permissions("mcp_tool", [{"name": "submit", **change}])
        assert p.action_permission(p.mcp_actions_for_save(tool, config, fresh)[0]) == "ask"

    def test_widening_app_visibility_requires_approval(self) -> None:
        """A grant made for an app cannot authorize direct model calls."""
        config = {"server_url": "https://example.com/mcp"}
        old = {"name": "submit", "access": "write", "require_approval": False, "ui": {"visibility": ["app"]}}
        tool = {"config": config, "actions": [old]}
        for ui in ({"visibility": ["app", "model"]}, {}):
            fresh = p.apply_default_permissions("mcp_tool", [{"name": "submit", "ui": ui}])
            assert p.action_permission(p.mcp_actions_for_save(tool, config, fresh)[0]) == "ask"

    def test_legacy_missing_pin_defaults_do_not_change_a_write_schema(self) -> None:
        """Legacy parameters may omit both pin fields. Preserve actual nested schema keys."""
        config = {"server_url": "https://example.com/mcp"}
        spec = {"type": "object", "properties": {"value": {"type": "string"}}}
        old = {"name": "submit", "access": "write", "require_approval": False,
               "parameters": {"properties": {"data": spec}}}
        tool = {"config": config, "actions": [old]}
        for prop, expected in [(spec, "always"), ({"type": "object", "properties": {}}, "ask")]:
            fresh = p.apply_default_permissions("mcp_tool", [{
                "name": "submit", "parameters": {"properties": {"data": {**prop, "filled_by_llm": True, "value": ""}}},
            }])
            assert p.action_permission(p.mcp_actions_for_save(tool, config, fresh)[0]) == expected
        assert "value" not in spec

    def test_legacy_actions_use_the_runtime_access_rules(self) -> None:
        """A missing access stamp is ambiguous until the old action has been classified."""
        config = {"server_url": "https://example.com/mcp"}
        tool = {"config": config, "actions": [
            {"name": "submit", "active": True, "require_approval": False},
            {"name": "get_item", "active": True, "require_approval": False},
        ]}
        fresh = p.apply_default_permissions("mcp_tool", [
            {"name": "submit"}, {"name": "get_item", "access": "write"},
        ])
        assert [p.action_permission(a) for a in p.mcp_actions_for_save(tool, config, fresh)] == ["always", "ask"]

    @pytest.mark.parametrize("auth", ["oauth", "api_key", "bearer", "basic"])
    def test_account_backed_write_requires_approval_after_save(self, auth: str) -> None:
        """A matching URL, name and auth kind cannot prove the external identity stayed the same."""
        config = {"server_url": "https://example.com/mcp", "auth_type": auth}
        tool = {"config": config, "actions": [
            {"name": "submit", "active": True, "access": "write", "require_approval": False},
            {"name": "send", "active": False, "access": "write", "require_approval": False},
            {"name": "search", "active": True, "access": "read", "require_approval": True},
        ]}
        fresh = p.apply_default_permissions("mcp_tool", [{"name": "submit"}, {"name": "send"}, {"name": "search"}])
        assert [p.action_permission(a) for a in p.mcp_actions_for_save(tool, config, fresh)] == ["ask", "off", "ask"]

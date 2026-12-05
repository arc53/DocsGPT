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

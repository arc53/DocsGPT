"""Action return schemas and read-only marks: the built-in tools' own, their resolution, and the helpers."""

from __future__ import annotations

import importlib
import inspect
import json
import pkgutil
from typing import Any, Dict
from unittest.mock import patch

import jsonschema
import pytest

from docsgpt.agents.tools.action_contracts import (
    ActionContract,
    action_contract,
    bounded_schema,
    contract,
    is_read_only,
    returns_schema,
    schema_descriptions,
    structured_value,
    unwrap_result,
    unwrap_result_schema,
    with_contracts,
)

_CONFIG_DEFINED = frozenset({"mcp_tool", "api_tool"})

#: Every code-defined action that only reads; the rest must say they write.
READ_ONLY = {
    "attachments.attachments_list",
    "attachments.attachments_read",
    "attachments.attachments_search",
    "brave.brave_web_search",
    "brave.brave_image_search",
    "cryptoprice.cryptoprice_get",
    "duckduckgo.ddg_web_search",
    "duckduckgo.ddg_image_search",
    "duckduckgo.ddg_news_search",
    "graph_search.search_entities",
    "graph_search.get_relationships",
    "graph_search.read_entity_pages",
    "internal_search.search",
    "internal_search.list_files",
    "memory.memory_view",
    "monitor.monitor_list",
    "notes.note_view",
    "postgres.postgres_get_schema",
    "query_tool_result.query_tool_result",
    "read_webpage.read_webpage",
    "scheduler.list_scheduled_tasks",
    "think.reason",
    "todo_list.todo_list",
    "todo_list.todo_get",
    "view_image.view_image",
    "wiki.wiki_view",
}


def builtin_actions() -> Dict[str, Dict[str, Any]]:
    """``{"<module>.<action>": metadata}`` for every action of every code-defined tool."""
    import docsgpt.agents.tool_executor  # noqa: F401
    import docsgpt.agents.tools as tools_pkg
    from docsgpt.agents.tools.base import Tool

    out: Dict[str, Dict[str, Any]] = {}
    for _finder, name, _ispkg in pkgutil.iter_modules(tools_pkg.__path__):
        if name == "base" or name.startswith("_") or name in _CONFIG_DEFINED:
            continue
        module = importlib.import_module(f"docsgpt.agents.tools.{name}")
        for _member, cls in inspect.getmembers(module, inspect.isclass):
            if not issubclass(cls, Tool) or cls is Tool or cls.__module__ != module.__name__:
                continue
            try:
                tool = cls({"has_directory_structure": True}, "contracts-test-user")
            except TypeError:
                tool = cls({"has_directory_structure": True})
            for action in tool.get_actions_metadata():
                out[f"{name}.{action['name']}"] = action
    return out


@pytest.mark.unit
class TestBuiltinContracts:
    def test_every_action_says_whether_it_only_reads(self):
        actions = builtin_actions()
        marks = {key: action.get("annotations", {}).get("readOnlyHint") for key, action in actions.items()}
        assert all(isinstance(mark, bool) for mark in marks.values()), marks
        assert {key for key, mark in marks.items() if mark} == READ_ONLY

    def test_every_returns_is_a_valid_json_schema(self):
        for key, action in builtin_actions().items():
            if "returns" not in action:
                continue
            schema = action["returns"]
            assert isinstance(schema, dict) and schema, key
            jsonschema.Draft202012Validator.check_schema(schema)

    def test_only_ask_user_has_no_return_schema(self):
        missing = {key for key, action in builtin_actions().items() if "returns" not in action}
        assert missing == {"ask_user.ask_user"}

    def test_every_contract_names_a_real_action(self):
        from docsgpt.agents.tools.base import Tool

        actions = builtin_actions()
        for module_name in {key.split(".")[0] for key in actions}:
            module = importlib.import_module(f"docsgpt.agents.tools.{module_name}")
            for _member, cls in inspect.getmembers(module, inspect.isclass):
                if issubclass(cls, Tool) and cls.__module__ == module.__name__:
                    for name in cls.action_contracts:
                        assert f"{module_name}.{name}" in actions

    def test_the_synthetic_search_entry_carries_the_contracts(self):
        from docsgpt.agents.tools.internal_search import build_internal_tool_entry

        entry = build_internal_tool_entry(has_directory_structure=True)
        by_name = {a["name"]: a for a in entry["actions"]}
        assert by_name["search"]["annotations"] == {"readOnlyHint": True}
        assert by_name["list_files"]["returns"]["type"] == "string"

    def test_returns_never_reach_the_model(self):
        from docsgpt.agents.tool_executor import ToolExecutor
        from docsgpt.agents.tools.notes import NotesTool

        actions = [{**a, "active": True} for a in NotesTool({}, "u1").get_actions_metadata()]
        tools = ToolExecutor().prepare_tools_for_llm(
            {"t1": {"id": "t1", "name": "notes", "config": {}, "actions": actions}}
        )
        assert len(tools) == len(actions)
        for tool in tools:
            assert "returns" not in tool["function"] and "annotations" not in tool["function"]
        assert "readOnlyHint" not in json.dumps(tools)


@pytest.mark.unit
class TestReturnsMatchTheValues:
    def test_duckduckgo_results(self):
        from docsgpt.agents.tools.duckduckgo import DuckDuckGoSearchTool

        tool = DuckDuckGoSearchTool({})
        ok = tool._execute_with_retry(lambda: [{"title": "t", "href": "https://x", "body": "b"}], "Web search")
        schema = DuckDuckGoSearchTool.action_contracts["ddg_web_search"]["returns"]
        jsonschema.validate(ok, schema)

        def boom():
            raise RuntimeError("down")

        jsonschema.validate(tool._execute_with_retry(boom, "Web search"), schema)

    def test_scheduler_list_parses_to_its_schema(self):
        from docsgpt.agents.tools.scheduler import SchedulerTool

        text = json.dumps({"tasks": [{
            "task_id": "1", "instruction": "x", "name": "x", "resolved_run_at": "2026-01-01T00:00:00Z",
            "timezone": "UTC", "status": "active",
        }]})
        schema = SchedulerTool.action_contracts["list_scheduled_tasks"]["returns"]
        value = structured_value("scheduler", text, returns=schema)
        jsonschema.validate(value, schema)
        assert value["tasks"][0]["task_id"] == "1"

    def test_a_scheduler_refusal_stays_text(self):
        from docsgpt.agents.tools.scheduler import SchedulerTool

        schema = SchedulerTool.action_contracts["list_scheduled_tasks"]["returns"]
        assert structured_value("scheduler", "Error: nope.", returns=schema) == "Error: nope."

    def test_postgres_schema_result(self):
        from docsgpt.agents.tools.postgres import PostgresTool

        value = {
            "status_code": 200,
            "message": "ok",
            "schema": {"users": [{"column_name": "id", "data_type": "uuid", "column_default": None,
                                  "is_nullable": "NO"}]},
        }
        jsonschema.validate(value, PostgresTool.action_contracts["postgres_get_schema"]["returns"])

    def test_monitor_list_is_json_text_for_its_schema(self):
        from docsgpt.agents.tools.monitor import MonitorTool

        tool = MonitorTool({}, "u1")
        with patch("docsgpt.agents.tools.monitor.service.list_for_conversation", return_value=[]):
            text = tool.execute_action("monitor_list")
        schema = MonitorTool.action_contracts["monitor_list"]["returns"]
        value = structured_value("monitor", text, returns=schema)
        assert value == {"monitors": []}
        jsonschema.validate(value, schema)


@pytest.mark.unit
class TestResolution:
    def test_a_row_stored_without_contracts_gets_the_class_ones(self):
        stored = {"name": "note_view", "description": "old", "parameters": {}}
        assert is_read_only("notes", stored) is True
        assert returns_schema("notes", stored)["type"] == "string"
        assert is_read_only("notes", {"name": "note_delete"}) is False

    def test_the_class_wins_over_a_stale_stored_copy(self):
        stale = {"name": "note_delete", "annotations": {"readOnlyHint": True}, "returns": {"type": "integer"}}
        assert is_read_only("notes", stale) is False
        assert returns_schema("notes", stale)["type"] == "string"

    def test_a_renamed_action_falls_back_to_its_own_keys(self):
        # The attachments tool prefixes its names when a client tool already uses them.
        renamed = {"name": "docsgpt_attachments_read", "annotations": {"readOnlyHint": True},
                   "returns": {"type": "string"}}
        assert is_read_only("attachments", renamed) is True
        assert returns_schema("attachments", renamed) == {"type": "string"}

    def test_a_legacy_unprefixed_name_is_not_read_only(self):
        assert is_read_only("memory", {"name": "view"}) is False

    def test_unknown_tools_and_actions_write(self):
        assert is_read_only("no_such_tool", {"name": "x"}) is False
        assert is_read_only("../etc", {"name": "x"}) is False
        assert returns_schema("no_such_tool", {"name": "x"}) is None

    def test_mcp_actions_use_their_own_annotations(self):
        assert is_read_only("mcp_tool", {"name": "search", "annotations": {"readOnlyHint": True}}) is True
        assert is_read_only("mcp_tool", {"name": "search"}) is False
        assert is_read_only("mcp_tool", {"name": "s", "annotations": {"readOnlyHint": "yes"}}) is False
        assert returns_schema("mcp_tool", {"name": "s", "returns": {"type": "object"}}) == {"type": "object"}

    def test_api_actions_read_on_get_and_head_unless_configured(self):
        assert is_read_only("api_tool", {"name": "a", "method": "GET"}) is True
        assert is_read_only("api_tool", {"name": "a", "method": "head"}) is True
        assert is_read_only("api_tool", {"name": "a", "method": "POST"}) is False
        assert is_read_only("api_tool", {"name": "a", "method": "GET", "annotations": {"readOnlyHint": False}}) is False
        assert is_read_only("api_tool", {"name": "a", "method": "POST", "annotations": {"readOnlyHint": True}}) is True

    def test_action_contract_reads_an_api_tools_config(self):
        tool = {
            "name": "api_tool",
            "config": {"actions": {"list_pets": {"method": "GET", "returns": {"type": "array"}},
                                   "add_pet": {"method": "POST"}}},
        }
        assert action_contract(tool, "list_pets") == ActionContract(returns={"type": "array"}, read_only=True)
        assert action_contract(tool, "add_pet") == ActionContract(returns=None, read_only=False)
        assert action_contract(tool, "missing") == ActionContract(returns=None, read_only=False)

    def test_a_client_tool_never_borrows_a_builtin_contract(self):
        tool = {"name": "notes", "client_side": True, "actions": [{"name": "note_view", "active": True}]}
        assert action_contract(tool, "note_view") == ActionContract(returns=None, read_only=False)

    def test_action_contract_reads_a_builtin_entry(self):
        tool = {"name": "todo_list", "actions": [{"name": "todo_get", "active": True}]}
        found = action_contract(tool, "todo_get")
        assert found.read_only is True and found.returns["type"] == "string"


@pytest.mark.unit
class TestWithContracts:
    def test_fills_in_without_overwriting(self):
        contracts = {"a": contract({"type": "string"}, read_only=True)}
        actions = [{"name": "a", "annotations": {"readOnlyHint": False}}, {"name": "b"}]
        out = with_contracts(actions, contracts)
        assert out[0] == {"name": "a", "annotations": {"readOnlyHint": False}, "returns": {"type": "string"}}
        assert out[1] == {"name": "b"}
        assert "returns" not in actions[0]

    def test_contracts_are_copies(self):
        contracts = {"a": contract({"type": "object", "properties": {}}, read_only=True)}
        out = with_contracts([{"name": "a"}], contracts)
        out[0]["returns"]["properties"]["x"] = {}
        assert contracts["a"]["returns"]["properties"] == {}


@pytest.mark.unit
class TestBoundedSchema:
    def test_local_refs_are_inlined(self):
        schema = {
            "type": "object",
            "properties": {"pet": {"$ref": "#/$defs/Pet"}},
            "$defs": {"Pet": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},
        }
        out = bounded_schema(schema)
        assert out["properties"]["pet"] == {
            "type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"],
        }
        assert "$defs" not in out

    def test_refs_resolve_against_a_given_root(self):
        root = {"components": {"schemas": {"Id": {"type": "integer", "description": "The id."}}}}
        assert bounded_schema({"$ref": "#/components/schemas/Id"}, root=root) == {
            "type": "integer", "description": "The id.",
        }

    def test_a_recursive_schema_stops(self):
        root = {"definitions": {"Node": {"type": "object", "properties": {
            "children": {"type": "array", "items": {"$ref": "#/definitions/Node"}},
        }}}}
        out = bounded_schema({"$ref": "#/definitions/Node"}, root=root)
        inner = out["properties"]["children"]["items"]
        assert inner["type"] == "object" and "Recursive" in inner["description"]

    def test_unknown_keywords_and_external_refs_are_dropped(self):
        schema = {"type": "object", "x-internal": True, "example": {"a": 1},
                  "properties": {"a": {"$ref": "https://evil.test/schema.json"}, "b": {"type": "string"}}}
        out = bounded_schema(schema)
        assert out == {"type": "object", "properties": {"a": {}, "b": {"type": "string"}}}

    def test_depth_is_capped(self):
        schema: Dict[str, Any] = {"type": "string"}
        for _ in range(20):
            schema = {"type": "object", "properties": {"n": schema}}
        out = bounded_schema(schema, max_depth=3)
        depth = 0
        node = out
        while "properties" in node:
            node = node["properties"]["n"]
            depth += 1
        assert depth == 3 and node == {"type": "object"}

    def test_size_is_capped_by_cutting_shallower(self):
        wide = {"type": "object", "properties": {
            f"p{i}": {"type": "object", "properties": {f"q{j}": {"type": "string", "description": "x" * 150}
                                                         for j in range(50)}}
            for i in range(50)
        }}
        out = bounded_schema(wide, max_bytes=8_000)
        assert out is not None and len(json.dumps(out)) <= 8_000
        assert out["type"] == "object"

    def test_descriptions_are_trimmed_and_titles_used(self):
        out = bounded_schema({"type": "string", "title": "  Name\n of   it ", "description": ""})
        assert out == {"type": "string", "description": "Name of it"}
        long = bounded_schema({"type": "string", "description": "y" * 500})
        assert len(long["description"]) == 200

    def test_a_shared_ref_fanout_stays_bounded(self):
        leaf = {"type": "object", "properties": {f"k{i}": {"$ref": "#/$defs/L2"} for i in range(60)}}
        schema = {
            "type": "object",
            "properties": {f"p{i}": {"$ref": "#/$defs/L1"} for i in range(60)},
            "$defs": {"L1": leaf, "L2": {"type": "object", "properties": {
                f"m{i}": {"type": "string"} for i in range(60)}}},
        }
        out = bounded_schema(schema)
        assert out is None or len(json.dumps(out)) <= 8_000

    def test_nothing_to_describe(self):
        assert bounded_schema(None) is None
        assert bounded_schema({}) is None
        assert bounded_schema({"$ref": "#/missing"}) is None


@pytest.mark.unit
class TestStructuredValue:
    def test_kept_structured_content_wins(self):
        result = {"content": [{"type": "text", "text": "3 issues"}], "isError": False}
        assert structured_value("mcp_tool", result, {"value": {"count": 3}}) == {"count": 3}
        assert structured_value("mcp_tool", result, {"value": None}) is None

    def test_mcp_json_text_is_parsed_and_unwrapped(self):
        result = {"content": [{"type": "text", "text": '{"result": [1, 2]}'}], "isError": False}
        assert structured_value("mcp_tool", result) == [1, 2]
        plain = {"content": [{"type": "text", "text": "hello"}], "isError": False}
        assert structured_value("mcp_tool", plain) == "hello"

    def test_mcp_errors_and_mixed_content_stay_as_they_are(self):
        failed = {"content": [{"type": "text", "text": "{}"}], "isError": True}
        assert structured_value("mcp_tool", failed) is failed
        mixed = {"content": [{"type": "text", "text": "a"}, {"type": "image", "note": "shown"}], "isError": False}
        assert structured_value("mcp_tool", mixed) is mixed

    def test_api_tools_give_the_body_on_success(self):
        ok = {"status_code": 200, "data": {"id": 1}, "message": "API call successful."}
        assert structured_value("api_tool", ok) == {"id": 1}
        failed = {"status_code": 404, "data": {"error": "nope"}, "message": "HTTP Error 404"}
        assert structured_value("api_tool", failed) is failed

    def test_builtins_pass_through(self):
        value = {"status_code": 200, "results": []}
        assert structured_value("duckduckgo", value, returns={"type": "object"}) is value
        assert structured_value("notes", "42", returns={"type": "string"}) == "42"
        assert structured_value("notes", "42") == "42"

    def test_unwrap(self):
        assert unwrap_result({"result": 5}) == 5
        assert unwrap_result({"result": 5, "other": 1}) == {"result": 5, "other": 1}
        schema = {"type": "object", "properties": {"result": {"type": "integer"}}}
        assert unwrap_result_schema(schema) == {"type": "integer"}
        assert unwrap_result_schema({"type": "object", "properties": {"a": {}}})["properties"] == {"a": {}}


@pytest.mark.unit
def test_schema_descriptions_walks_nested_schemas():
    schema = {"description": "top", "properties": {"a": {"description": "a", "items": {"description": "item"}}},
              "anyOf": [{"description": "alt"}]}
    assert schema_descriptions(schema) == ["top", "a", "alt", "item"]

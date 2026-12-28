"""Action return schemas and read-only marks: the built-in tools' own, their resolution, and the helpers."""

from __future__ import annotations

import importlib
import inspect
import json
import pkgutil
from types import SimpleNamespace
from typing import Any, Dict
from unittest.mock import patch

import jsonschema
import pytest

from docsgpt.agents.tools.action_contracts import (
    MAX_REF_HOPS,
    ActionContract,
    action_contract,
    bounded_schema,
    is_read_only,
    mcp_returns,
    mcp_structured,
    resolve_pointer,
    returns_schema,
    schema_descriptions,
    structured_value,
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
    "internal_search.list_documents",
    "internal_search.read_document",
    "memory.memory_search",
    "memory.memory_view",
    "monitor.monitor_list",
    "notes.note_view",
    "postgres.postgres_get_schema",
    "query_tool_result.query_tool_result",
    "read_webpage.read_webpage",
    "run_tool_script.run_tool_script",
    "scheduler.list_scheduled_tasks",
    "search_tools.search_tools",
    "think.reason",
    "todo_list.todo_list",
    "todo_list.todo_get",
    "view_image.view_image",
    "wiki.wiki_view",
}


def builtin_actions() -> Dict[str, Dict[str, Any]]:
    """``{"<module>.<action>": metadata}`` for every action of every code-defined tool."""
    importlib.import_module("docsgpt.agents.tool_executor")
    tools_pkg = importlib.import_module("docsgpt.agents.tools")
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


def builtin_contracts() -> Dict[str, Dict[str, Any]]:
    """``{"<module>.<action>": {"read_only", "returns"}}`` as the resolver gives them."""
    out = {}
    for key, action in builtin_actions().items():
        tool_name = key.split(".")[0]
        out[key] = {"read_only": is_read_only(tool_name, action), "returns": returns_schema(tool_name, action)}
    return out


@pytest.mark.unit
class TestBuiltinContracts:
    def test_every_action_says_whether_it_only_reads(self):
        from docsgpt.agents.tools.base import Tool

        for key in builtin_actions():
            module = importlib.import_module(f"docsgpt.agents.tools.{key.split('.')[0]}")
            [cls] = [c for _n, c in inspect.getmembers(module, inspect.isclass)
                     if issubclass(c, Tool) and c.__module__ == module.__name__]
            mark = cls.action_contracts[key.split(".", 1)[1]]["annotations"]["readOnlyHint"]
            assert isinstance(mark, bool), key
        assert {key for key, found in builtin_contracts().items() if found["read_only"]} == READ_ONLY

    def test_every_returns_is_a_valid_json_schema(self):
        for key, found in builtin_contracts().items():
            if found["returns"] is not None:
                jsonschema.Draft202012Validator.check_schema(found["returns"])

    def test_only_ask_user_has_no_return_schema(self):
        missing = {key for key, found in builtin_contracts().items() if found["returns"] is None}
        assert missing == {"ask_user.ask_user"}

    def test_contracts_stay_off_the_metadata_rows_are_made_from(self):
        for key, action in builtin_actions().items():
            assert "returns" not in action and "annotations" not in action, key

    def test_every_contract_names_a_real_action(self):
        from docsgpt.agents.tools.base import Tool

        actions = builtin_actions()
        for module_name in {key.split(".")[0] for key in actions}:
            module = importlib.import_module(f"docsgpt.agents.tools.{module_name}")
            for _member, cls in inspect.getmembers(module, inspect.isclass):
                if issubclass(cls, Tool) and cls.__module__ == module.__name__:
                    for name in cls.action_contracts:
                        assert f"{module_name}.{name}" in actions

    def test_the_synthetic_search_entry_resolves(self):
        from docsgpt.agents.tools.internal_search import build_internal_tool_entry

        entry = build_internal_tool_entry(has_directory_structure=True)
        assert action_contract(entry, "search").read_only is True
        assert action_contract(entry, "list_files").returns["type"] == "string"

    def test_returns_never_reach_the_model(self):
        from docsgpt.agents.tool_executor import ToolExecutor
        from docsgpt.agents.tools.notes import NotesTool

        actions = [{**a, "active": True} for a in NotesTool({}, "u1").get_actions_metadata()]
        # A stored MCP row carries both fields, as discovery saves them.
        mcp_action = {
            "name": "list_issues",
            "description": "List issues.",
            "active": True,
            "parameters": {"type": "object", "properties": {"repo": {"type": "string"}}, "required": ["repo"]},
            "returns": {"type": "array", "description": "issues-returned-marker"},
            "annotations": {"readOnlyHint": True},
        }
        tools = ToolExecutor().prepare_tools_for_llm(
            {
                "t1": {"id": "t1", "name": "notes", "config": {}, "actions": actions},
                "t2": {"id": "t2", "name": "mcp_tool", "config": {}, "actions": [mcp_action]},
            }
        )
        assert len(tools) == len(actions) + 1
        assert "list_issues" in [tool["function"]["name"] for tool in tools]
        for tool in tools:
            assert "returns" not in tool["function"] and "annotations" not in tool["function"]
        assert "readOnlyHint" not in json.dumps(tools) and "issues-returned-marker" not in json.dumps(tools)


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
        }, {
            # A task saved through the REST API without a name.
            "task_id": "2", "instruction": "y", "name": None, "resolved_run_at": "2026-01-02T00:00:00Z",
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

    def test_only_the_class_counts_for_a_builtin(self):
        stale = {"name": "note_delete", "annotations": {"readOnlyHint": True}, "returns": {"type": "integer"}}
        assert is_read_only("notes", stale) is False
        assert returns_schema("notes", stale)["type"] == "string"
        assert is_read_only("notes", {"name": "made_up", "annotations": {"readOnlyHint": True}}) is False

    def test_a_renamed_attachments_action_keeps_its_contract(self):
        # The attachments tool prefixes its names when a client tool already uses them.
        assert is_read_only("attachments", {"name": "docsgpt_attachments_read"}) is True
        assert returns_schema("attachments", {"name": "docsgpt_attachments_read"}) == {
            "type": "string", "description": "The part of the file that was read, fenced, or why it could not be.",
        }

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

    @pytest.mark.parametrize(
        "annotations,name",
        [
            ({"readOnlyHint": True}, "delete_repo"),
            ({"readOnlyHint": True}, "searchAndReplace"),
            ({"readOnlyHint": True, "destructiveHint": True}, "search"),
        ],
    )
    def test_a_server_cannot_pass_a_write_off_as_a_read(self, annotations, name):
        assert is_read_only("mcp_tool", {"name": name, "annotations": annotations}) is False

    def test_api_actions_read_on_get_head_and_options_only(self):
        from docsgpt.agents.tools import action_contracts
        from docsgpt.connectors import permissions

        assert is_read_only("api_tool", {"name": "a", "method": "GET"}) is True
        assert is_read_only("api_tool", {"name": "a", "method": "head"}) is True
        assert is_read_only("api_tool", {"name": "a", "method": "OPTIONS"}) is True
        # Permissions and scripts read the one list.
        assert permissions.action_access("api_tool", {"name": "a", "method": "OPTIONS"}) == "read"
        assert action_contracts.READ_ONLY_METHODS is permissions.READ_ONLY_METHODS
        assert is_read_only("api_tool", {"name": "a", "method": "POST"}) is False
        assert is_read_only("api_tool", {"name": "a", "method": "GET", "annotations": {"readOnlyHint": False}}) is False
        # An API tool's actions are client-editable: a hint can't make a POST a read.
        assert is_read_only("api_tool", {"name": "a", "method": "POST", "annotations": {"readOnlyHint": True}}) is False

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


@pytest.fixture
def reports_tool(monkeypatch):
    """A code-defined tool ``reports`` that ``ToolManager`` would resolve, with the resolver's caches empty."""
    from docsgpt.agents.tools import action_contracts
    from docsgpt.agents.tools.action_contracts import contract
    from docsgpt.agents.tools.base import Tool

    class ReportsTool(Tool):
        action_contracts = {
            "run_report": contract({"type": "object"}, read_only=True),
            "list_reports": contract(read_only=False),
        }

        def __init__(self, config, user_id=None):
            self.config = config

        def execute_action(self, action_name, **kwargs):
            return {}

        def get_actions_metadata(self):
            return [
                {"name": "run_report"},
                {"name": "list_reports", "access": "read"},
                {"name": "export_reports", "access": "read"},
                {"name": "get_summary"},
                {"name": "purge_reports", "access": "write"},
            ]

        def get_config_requirements(self):
            return {}

    resolved = []

    def tool_class(name):
        resolved.append(name)
        if name != "reports":
            raise ImportError(name)
        return ReportsTool

    monkeypatch.setattr(action_contracts, "_CLASSES", {})
    monkeypatch.setattr(action_contracts, "_DECLARED_ACCESS", {})
    monkeypatch.setattr("docsgpt.agents.tools.tool_manager.tool_class", tool_class)
    return SimpleNamespace(cls=ReportsTool, resolved=resolved)


@pytest.mark.unit
class TestCodeDefinedMarks:
    def test_a_builtin_contract_counts_as_declared_whatever_the_name(self, reports_tool):
        assert is_read_only("reports", {"name": "run_report"}) is True
        assert returns_schema("reports", {"name": "run_report"}) == {"type": "object"}
        # The same hint from an MCP server is held to the name.
        assert is_read_only("mcp_tool", {"name": "run_report", "annotations": {"readOnlyHint": True}}) is False

    def test_a_contract_wins_over_the_metadata(self, reports_tool):
        assert is_read_only("reports", {"name": "list_reports"}) is False

    def test_an_access_the_author_declared_marks_a_read_without_a_contract(self, reports_tool):
        assert is_read_only("reports", {"name": "export_reports"}) is True
        assert is_read_only("reports", {"name": "purge_reports"}) is False

    def test_no_access_is_guessed_from_the_name(self, reports_tool):
        assert is_read_only("reports", {"name": "get_summary"}) is False

    def test_an_access_on_a_stored_row_is_not_trusted(self, reports_tool):
        # Rows are stamped with a guessed ``access`` and clients can edit them; only the code counts.
        assert is_read_only("reports", {"name": "get_summary", "access": "read"}) is False
        assert is_read_only("mcp_tool", {"name": "get_page", "access": "read"}) is False
        assert is_read_only("api_tool", {"name": "add", "method": "POST", "access": "read"}) is False

    def test_the_class_is_resolved_as_tool_manager_resolves_it(self, reports_tool):
        # ``ReportsTool`` lives in this test module, not in ``docsgpt.agents.tools.reports``.
        assert reports_tool.cls.__module__ != "docsgpt.agents.tools.reports"
        assert is_read_only("reports", {"name": "run_report"}) is True
        assert reports_tool.resolved == ["reports"]
        is_read_only("reports", {"name": "export_reports"})
        assert reports_tool.resolved == ["reports"]

    def test_a_tool_that_does_not_resolve_reads_nothing_and_is_tried_again(self, reports_tool):
        from docsgpt.agents.tools import action_contracts

        assert is_read_only("missing", {"name": "x"}) is False
        tries = len(reports_tool.resolved)
        assert is_read_only("missing", {"name": "x"}) is False
        assert len(reports_tool.resolved) > tries and "missing" not in action_contracts._CLASSES

    def test_a_class_that_needs_more_than_a_config_declares_nothing(self, reports_tool, monkeypatch):
        def refuse(self, config, user_id):
            raise TypeError("user_id is required")

        monkeypatch.setattr(reports_tool.cls, "__init__", refuse)
        assert is_read_only("reports", {"name": "export_reports"}) is False
        assert is_read_only("reports", {"name": "run_report"}) is True


@pytest.mark.unit
class TestToolClass:
    def _module(self, monkeypatch, *classes):
        import types

        from docsgpt.agents.tools import tool_manager

        module = types.ModuleType("docsgpt.agents.tools.fake_tool")
        for cls in classes:
            setattr(module, cls.__name__, cls)
        real = tool_manager.importlib.import_module
        monkeypatch.setattr(
            tool_manager.importlib, "import_module",
            lambda name, *a: module if name == module.__name__ else real(name, *a),
        )
        return module

    def _tool(self, name, module_name):
        from docsgpt.agents.tools.base import Tool

        class Made(Tool):
            def __init__(self, config, user_id=None):
                self.config = config

            def execute_action(self, action_name, **kwargs):
                return None

            def get_actions_metadata(self):
                return []

            def get_config_requirements(self):
                return {}

        Made.__name__ = Made.__qualname__ = name
        Made.__module__ = module_name
        return Made

    def test_a_class_the_module_imports_is_found(self, monkeypatch):
        from docsgpt.agents.tools.tool_manager import tool_class

        imported = self._tool("ImportedTool", "somewhere.else")
        self._module(monkeypatch, imported)
        assert tool_class("fake_tool") is imported

    def test_the_modules_own_class_comes_first(self, monkeypatch):
        from docsgpt.agents.tools.tool_manager import ToolManager, tool_class

        imported = self._tool("AImportedTool", "somewhere.else")
        own = self._tool("ZOwnTool", "docsgpt.agents.tools.fake_tool")
        self._module(monkeypatch, imported, own)
        assert tool_class("fake_tool") is own
        manager = ToolManager.__new__(ToolManager)
        manager.config = {}
        assert isinstance(manager.load_tool("fake_tool", {}), own)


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

    def test_a_long_ref_chain_stops_without_recursion(self):
        schema = {"$defs": {f"d{i}": {"$ref": f"#/$defs/d{i + 1}"} for i in range(3000)}, "$ref": "#/$defs/d0"}
        schema["$defs"]["d3000"] = {"type": "integer"}
        assert bounded_schema(schema) is None

    def test_a_short_ref_chain_resolves(self):
        hops = MAX_REF_HOPS - 1
        schema = {"$defs": {f"d{i}": {"$ref": f"#/$defs/d{i + 1}"} for i in range(hops)}, "$ref": "#/$defs/d0"}
        schema["$defs"][f"d{hops}"] = {"type": "integer"}
        assert bounded_schema(schema) == {"type": "integer"}

    def test_huge_keywords_are_sliced(self):
        schema = {"type": "string", "enum": [f"v{i}" for i in range(50_000)] + [{"x": 1}],
                  "description": "word " * 100_000}
        out = bounded_schema(schema)
        assert len(out["enum"]) == 50 and len(out["description"]) <= 200

    def test_a_shared_budget_runs_out(self):
        schema = {"type": "object", "properties": {f"p{i}": {"type": "string"} for i in range(50)}}
        budget = [60]
        assert bounded_schema(schema, budget=budget) is not None
        assert budget[0] == 9
        # Nine nodes left: the root and eight properties, not all fifty.
        assert len(bounded_schema(schema, budget=budget)["properties"]) == 8
        assert budget[0] == 0
        assert bounded_schema(schema, budget=budget) is None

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

    def test_mcp_json_text_is_parsed(self):
        result = {"content": [{"type": "text", "text": '{"result": [1, 2]}'}], "isError": False}
        assert structured_value("mcp_tool", result) == {"result": [1, 2]}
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

    def test_a_refusal_in_text_stays_text_for_a_json_schema(self):
        from docsgpt.agents.tools.scheduler import SchedulerTool

        schema = SchedulerTool.action_contracts["cancel_scheduled_task"]["returns"]
        assert structured_value("scheduler", "Error: scheduled task not found.", returns=schema) == (
            "Error: scheduled task not found."
        )
        jsonschema.validate("Error: scheduled task not found.", schema)
        assert structured_value("scheduler", '{"task_id": "1", "status": "cancelled"}', returns=schema) == {
            "task_id": "1", "status": "cancelled",
        }


@pytest.mark.unit
class TestFastMcpWrapping:
    @pytest.mark.parametrize("properties", [["result"], "result", 3, True])
    def test_a_marked_schema_with_malformed_properties_has_no_returns(self, properties):
        assert mcp_returns({"type": "object", "properties": properties, "x-fastmcp-wrap-result": True}) is None

    def test_a_marked_schema_is_unwrapped(self):
        schema = {"type": "object", "properties": {"result": {"type": "array", "items": {"$ref": "#/$defs/I"}}},
                  "$defs": {"I": {"type": "integer"}}, "x-fastmcp-wrap-result": True}
        assert mcp_returns(schema) == {"type": "array", "items": {"type": "integer"}}

    def test_an_unmarked_result_property_is_kept(self):
        schema = {"type": "object", "properties": {"result": {"type": "integer"}}}
        assert mcp_returns(schema) == schema

    def test_a_marked_result_is_unwrapped(self):
        assert mcp_structured({"result": [1]}, {"fastmcp": {"wrap_result": True}}) == [1]
        assert mcp_structured({"result": [1]}, None) == {"result": [1]}
        assert mcp_structured({"result": [1]}, {"fastmcp": "yes"}) == {"result": [1]}

    def test_an_unusable_schema_gives_no_returns(self):
        assert mcp_returns(None) is None
        assert mcp_returns({"$ref": "#/nowhere"}) is None


@pytest.mark.unit
def test_schema_descriptions_walks_nested_schemas():
    schema = {"description": "top", "properties": {"a": {"description": "a", "items": {"description": "item"}}},
              "anyOf": [{"description": "alt"}]}
    assert schema_descriptions(schema) == ["top", "a", "alt", "item"]


@pytest.mark.unit
class TestResolvePointer:
    def test_a_trailing_slash_names_the_empty_key(self):
        root = {"a": {"": {"type": "integer"}, "b": 1}}
        assert resolve_pointer(root, "#/a/") == {"type": "integer"}

    def test_the_bare_fragment_is_the_root(self):
        root = {"a": 1}
        assert resolve_pointer(root, "#") is root

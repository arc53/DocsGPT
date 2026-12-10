"""Tool scripts: stubs, which actions a script may call, the bridge into the executor, limits and errors."""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

import docsgpt.api.user.tools.mcp  # noqa: F401  (loads the tool modules in the app's order)
from docsgpt.agents import tool_scripts, tool_search
from docsgpt.agents import tool_executor as te_mod
from docsgpt.agents.tool_executor import ToolExecutor
from docsgpt.agents.tool_scripts import (
    RUN_TOOL_SCRIPT,
    RUN_TOOL_SCRIPT_TOOL_ID,
    ScriptFunction,
    ScriptParam,
    checker_stubs,
    eligible_functions,
    from_script,
    render_stubs,
    to_script,
)
from docsgpt.agents.tools.run_tool_script import RunToolScriptTool
from docsgpt.llm.handlers.base import ToolCall

pytestmark = pytest.mark.skipif(not tool_scripts.available(), reason="the Monty worker binary is not installed")

PRICE_ID = "00000000-0000-0000-0000-0000000000b1"
SEARCH_ID = "00000000-0000-0000-0000-0000000000b2"
NOTES_ID = "00000000-0000-0000-0000-0000000000b3"
MCP_ID = "00000000-0000-0000-0000-0000000000b4"


def _action(name: str, params: Dict[str, Any], required: List[str], **extra: Any) -> Dict[str, Any]:
    return {
        "name": name,
        "description": f"Do {name}. More detail the stub leaves out.",
        "active": True,
        "parameters": {"type": "object", "properties": params, "required": required},
        **extra,
    }


def _tools() -> Dict[str, Dict[str, Any]]:
    return {
        PRICE_ID: {
            "id": PRICE_ID, "name": "cryptoprice", "config": {},
            "actions": [_action("cryptoprice_get", {"symbol": {"type": "string"}, "currency": {"type": "string"}},
                                ["symbol"])],
        },
        SEARCH_ID: {
            "id": SEARCH_ID, "name": "duckduckgo", "config": {},
            "actions": [
                _action("ddg_web_search", {"query": {"type": "string"}, "max_results": {"type": "integer"}},
                        ["query"]),
                _action("ddg_news_search", {"query": {"type": "string"}}, ["query"], require_approval=True),
            ],
        },
        NOTES_ID: {
            "id": NOTES_ID, "name": "notes", "config": {},
            "actions": [
                _action("note_view", {}, []),
                _action("note_overwrite", {"text": {"type": "string"}}, ["text"]),
            ],
        },
    }


class FakePrice:
    """Stands in for the cryptoprice tool."""

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    def execute_action(self, action_name: str, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if kwargs.get("symbol") == "BAD":
            return {"status_code": 404, "message": "unknown symbol"}
        return {"status_code": 200, "message": "ok", "price": {"BTC": 100.0, "ETH": 10.0}.get(kwargs["symbol"], 1.0)}


class FakeSearch:
    """Stands in for the duckduckgo tool: JSON text, as the real one answers."""

    def execute_action(self, action_name: str, **kwargs: Any) -> Any:
        rows = [{"title": f"hit {i}", "href": f"https://example.com/{i}", "body": "b"} for i in range(3)]
        return json.dumps({"status_code": 200, "results": rows, "message": "ok"})


@pytest.fixture
def turn(monkeypatch):
    """A prepared turn: an executor, its tools, the agent around them, and the fake tools it runs."""
    monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_SEARCH_ENABLED", False, raising=False)
    monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_SCRIPT_ENABLED", True, raising=False)
    monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_SCRIPT_MIN_ACTIONS", 2, raising=False)
    monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_SCRIPT_MAX_CALLS", 50, raising=False)
    monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_SCRIPT_TIMEOUT_SECONDS", 30.0, raising=False)
    monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_SCRIPT_MAX_MEMORY_MB", 256, raising=False)
    journal: List[tuple] = []

    def record(call_id, tool_name, action_name, arguments, **kwargs):
        journal.append((call_id, tool_name, action_name, arguments))
        return False

    # Journal writes need a database.
    monkeypatch.setattr(te_mod, "_record_proposed", record)
    monkeypatch.setattr(te_mod, "_mark_executed", lambda *a, **kw: None)
    monkeypatch.setattr(te_mod, "_mark_failed", lambda *a, **kw: None)
    executor = ToolExecutor(user="u1", decoded_token={"sub": "u1"})
    executor._exposed_secrets = {}
    tools_dict = _tools()
    agent = SimpleNamespace(
        tool_executor=executor, chat_history=[], tool_search_config=None, tool_script_config=None,
        _llm_supports_tools=lambda: True,
    )
    agent.tools = tool_search.prepare(agent, tools_dict, executor.prepare_tools_for_llm(tools_dict))
    price, search = FakePrice(), FakeSearch()
    real_load = executor._get_or_load_tool

    def load(tool_data, tool_id, action_name, **kwargs):
        fakes = {"cryptoprice": price, "duckduckgo": search}
        if tool_data["name"] in fakes:
            return fakes[tool_data["name"]]
        return real_load(tool_data, tool_id, action_name, **kwargs)

    monkeypatch.setattr(executor, "_get_or_load_tool", load)
    return SimpleNamespace(
        agent=agent, executor=executor, tools_dict=tools_dict, price=price, journal=journal,
    )


def _run(turn, code: str):
    """Run ``code`` as the model's ``run_tool_script`` call through the executor; ``(result, events)``."""
    assert tool_scripts.offer(turn.agent, turn.tools_dict)
    call = ToolCall(id="call_1", name=RUN_TOOL_SCRIPT, arguments={"code": code})
    generator = turn.executor.execute(turn.tools_dict, call, "OpenAILLM")
    events = []
    while True:
        try:
            events.append(next(generator))
        except StopIteration as stop:
            return stop.value[0], events


def _function(name="list_issues", params=None, returns=None, active=True, llm_name=None):
    return ScriptFunction(
        name=name,
        llm_name=llm_name or name,
        tool_id="t",
        action_name=name,
        tool_name="mcp_tool",
        description="List issues.",
        params=params if params is not None else [
            ScriptParam("repo", {"type": "string"}, True),
            ScriptParam("state", {"type": "string", "enum": ["open", "closed"]}, False),
        ],
        kwargs_only=False,
        returns=returns,
        active=active,
    )


@pytest.mark.unit
class TestArguments:
    @staticmethod
    def _bridge():
        from docsgpt.agents.tool_scripts import ScriptRun

        return ScriptRun(
            executor=None, tools_dict={}, functions={}, parent_call_id="c", max_calls=1, max_turn_calls=1,
            memory_bytes=1,
        )

    def test_a_nullable_argument_keeps_an_explicit_none(self):
        function = _function(
            params=[
                ScriptParam("filter", {"type": ["string", "null"]}, True),
                ScriptParam("label", {"anyOf": [{"type": "string"}, {"type": "null"}]}, False),
                ScriptParam("state", {"type": "string"}, False),
            ]
        )
        arguments, problem = self._bridge()._arguments(function, (), {"filter": None, "label": None, "state": None})
        assert problem is None
        # ``state`` takes no null, so its None means it was not given.
        assert arguments == {"filter": None, "label": None}

    def test_a_required_argument_still_has_to_be_given(self):
        nullable = _function(params=[ScriptParam("filter", {"type": ["string", "null"]}, True)])
        assert "missing required arguments: filter" in self._bridge()._arguments(nullable, (), {})[1]
        # A None for a required argument that takes no null is no value.
        assert "missing required arguments: repo" in self._bridge()._arguments(_function(), (), {"repo": None})[1]

    @pytest.mark.parametrize(
        "schema",
        [
            {"enum": ["active", None]},
            {"const": None},
            {"anyOf": [{}, {"type": "null"}]},
            {
                "anyOf": [
                    {"type": "string"},
                    {"type": "integer"},
                    {"type": "boolean"},
                    {"type": "number"},
                    {"type": "object"},
                    {"type": "null"},
                ]
            },
            {
                "allOf": [
                    {"type": ["string", "null"]},
                    {"enum": ["active", None]},
                ]
            },
        ],
        ids=[
            "nullable-enum",
            "null-constant",
            "unrestricted-union",
            "sixth-union-variant",
            "nullable-allof",
        ],
    )
    @pytest.mark.parametrize("required", [True, False])
    def test_explicit_null_is_preserved(self, schema, required):
        function = _function(
            params=[ScriptParam("filter", schema, required)]
        )

        arguments, problem = self._bridge()._arguments(
            function, (), {"filter": None}
        )

        assert problem is None
        assert arguments == {"filter": None}

    @pytest.mark.parametrize(
        "schema",
        [
            {
                "type": ["object", "null"],
                "properties": {
                    "$schema": {"type": "string"},
                },
            },
            {
                "$ref": "#/$defs/$schema",
                "$defs": {
                    "$schema": {"type": "null"},
                },
            },
            {
                "enum": [None, {"$schema": "literal"}],
            },
            {
                "type": ["object", "null"],
                "default": {"$schema": "literal"},
            },
            {
                "type": ["object", "null"],
                "examples": [{"$schema": "literal"}],
            },
        ],
        ids=[
            "schema-property-name",
            "schema-definition-name",
            "schema-enum-data",
            "schema-default-data",
            "schema-example-data",
        ],
    )
    @pytest.mark.parametrize("required", [True, False])
    def test_literal_schema_keys_preserve_explicit_null(
        self, schema, required
    ):
        function = _function(
            params=[ScriptParam("filter", schema, required)]
        )

        arguments, problem = self._bridge()._arguments(
            function, (), {"filter": None}
        )

        assert problem is None
        assert arguments == {"filter": None}

    @pytest.mark.parametrize(
        "schema",
        [
            {"type": "string"},
            {"enum": ["active", "closed"]},
            {"const": "active"},
            {
                "type": "array",
                "items": {"type": ["string", "null"]},
            },
            {
                "type": "object",
                "properties": {
                    "value": {"type": ["string", "null"]}
                },
            },
            {
                "allOf": [
                    {"type": ["string", "null"]},
                    {"type": "string"},
                ]
            },
            {
                "oneOf": [
                    {"type": "null"},
                    {"enum": [None]},
                ]
            },
            {
                "type": ["string", "null"],
                "enum": ["active", "closed"],
            },
            {
                "type": ["string", "null"],
                "not": {"type": "null"},
            },
        ],
        ids=[
            "non-nullable-string",
            "non-nullable-enum",
            "non-null-constant",
            "nullable-array-elements",
            "nullable-object-property",
            "non-nullable-allof",
            "ambiguous-oneof",
            "conflicting-enum",
            "negated-null",
        ],
    )
    def test_non_nullable_argument_omits_none(self, schema):
        function = _function(
            params=[ScriptParam("filter", schema, False)]
        )

        arguments, problem = self._bridge()._arguments(
            function, (), {"filter": None}
        )

        assert problem is None
        assert arguments == {}

    @pytest.mark.parametrize(
        "schema",
        [
            {},
            {"description": "An optional filter"},
            {"$ref": "#/$defs/missing"},
            {"$ref": "https://example.invalid/schema.json"},
            {"$ref": "#"},
        ],
        ids=[
            "empty-schema",
            "description-only",
            "unresolved-local-reference",
            "external-reference",
            "recursive-reference",
        ],
    )
    def test_unknown_nullability_preserves_omission(self, schema):
        function = _function(
            params=[ScriptParam("filter", schema, False)]
        )

        arguments, problem = self._bridge()._arguments(
            function, (), {"filter": None}
        )

        assert problem is None
        assert arguments == {}

    def test_nullable_local_reference_preserves_none(self):
        schema = {
            "$ref": "#/$defs/filter",
            "$defs": {
                "filter": {"type": ["string", "null"]}
            },
        }

        function = _function(
            params=[ScriptParam("filter", schema, True)]
        )

        arguments, problem = self._bridge()._arguments(
            function, (), {"filter": None}
        )

        assert problem is None
        assert arguments == {"filter": None}

    def test_omitted_nullable_argument_stays_omitted(self):
        function = _function(
            params=[
                ScriptParam(
                    "filter",
                    {"enum": ["active", None]},
                    False,
                )
            ]
        )

        arguments, problem = self._bridge()._arguments(
            function, (), {}
        )

        assert problem is None
        assert arguments == {}

    def test_nullability_is_only_checked_for_none_arguments(self, monkeypatch):
        checked = []

        def takes_none(schema):
            checked.append(schema)
            return True

        monkeypatch.setattr(tool_scripts, "_takes_none", takes_none)

        nullable_schema = {"type": ["string", "null"]}

        function = _function(
            params=[
                ScriptParam("repo", {"type": "string"}, True),
                ScriptParam("filter", nullable_schema, False),
                ScriptParam("state", {"type": "string"}, False),
            ]
        )

        arguments, problem = self._bridge()._arguments(
            function, (), {"repo": "docs", "filter": None}
        )

        assert problem is None
        assert arguments == {"repo": "docs", "filter": None}
        assert checked == [nullable_schema]

    @pytest.mark.parametrize(
        "schema",
        [
            {"type": "invalid"},
            {"enum": None},
            {"enum": 123},
            {"anyOf": None},
            {"oneOf": 123},
            {"allOf": "invalid"},
            {"not": 123},
            {"$ref": 123},
        ],
        ids=[
            "invalid-type",
            "null-enum",
            "invalid-enum",
            "invalid-anyof",
            "invalid-oneof",
            "invalid-allof",
            "invalid-not",
            "invalid-reference",
        ],
    )
    def test_malformed_schema_does_not_crash(self, schema):
        function = _function(
            params=[ScriptParam("filter", schema, False)]
        )
        arguments, problem = self._bridge()._arguments(
            function, (), {"filter": None}
        )
        assert problem is None
        assert arguments == {}

    def test_expensive_reference_expansion_preserves_omission(self):
        definitions = {"level0": {"type": "null"}}

        for i in range(1, 13):
            ref = {"$ref": f"#/$defs/level{i-1}"}
            definitions[f"level{i}"] = {
                "allOf": [ref.copy(), ref.copy()]
            }

        schema = {
            "$defs": definitions,
            "$ref": "#/$defs/level12",
        }

        function = _function(
            params=[ScriptParam("filter", schema, False)]
        )

        arguments, problem = self._bridge()._arguments(
            function, (), {"filter": None}
        )

        assert problem is None
        assert arguments == {}

    def test_nested_schema_dialect_preserves_omission(self):
        schema = {
            "allOf": [
                {
                    "$schema": "https://json-schema.org/draft/2020-12/schema",
                    "type": "null",
                }
            ]
        }

        function = _function(
            params=[ScriptParam("filter", schema, False)]
        )

        arguments, problem = self._bridge()._arguments(
            function, (), {"filter": None}
        )

        assert problem is None
        assert arguments == {}

    def test_oversized_schema_preserves_omission(self):
        schema = {
            "type": ["object", "null"],
            "examples": list(
                range(tool_scripts._MAX_NULLABILITY_STEPS + 1)
            ),
        }

        function = _function(
            params=[ScriptParam("filter", schema, False)]
        )

        arguments, problem = self._bridge()._arguments(
            function, (), {"filter": None}
        )

        assert problem is None
        assert arguments == {}

    def test_non_dictionary_schema_rejects_nullability(self):
        assert tool_scripts._takes_none(None) is False

    def test_reference_to_literal_dialect_preserves_omission(self):
        schema = {
            "$ref": "#/default",
            "default": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "null",
            },
        }

        assert tool_scripts._takes_none(schema) is False

    def test_property_schema_dialect_preserves_omission(self):
        schema = {
            "type": ["object", "null"],
            "properties": {
                "value": {
                    "$schema": "https://json-schema.org/draft/2020-12/schema",
                    "type": "string",
                },
            },
        }

        assert tool_scripts._takes_none(schema) is False

    @pytest.mark.parametrize(
        "target, expected",
        [
            ([], False),
            ([1], False),
            ("x", False),
            (None, False),
            (0, False),
            ({"type": "invalid"}, False),
            ({"anyOf": [1]}, False),
            ({"not": []}, False),
            ({"$ref": 123}, False),
            ({"$dynamicRef": 123}, False),
            ({"required": None}, False),
            ({"type": ["null", "invalid"]}, False),
            ({"type": "null", "properties": []}, False),
            ({"$id": 123}, False),
            ({"enum": None}, False),
            ({"allOf": None}, False),
            ({"oneOf": []}, False),
            ({"enum": []}, False),
            ({"type": "null"}, True),
            ({"const": None}, True),
            (True, True),
            (False, False),
            ({}, True),
            ({"allOf": [True, {"type": "null"}]}, True),
            (
                {"if": True, "then": {"type": "string"}},
                False,
            ),
        ],
    )
    def test_reference_to_literal_target(self, target, expected):
        schema = {
            "$ref": "#/default",
            "default": target,
        }

        assert tool_scripts._takes_none(schema) is expected

    @pytest.mark.parametrize("depth", [10, 30, 60])
    def test_nested_schemas_are_not_revalidated(
        self, monkeypatch, depth
    ):
        validator = tool_scripts.Draft202012Validator
        original = validator.check_schema
        checked = []

        def check_schema(schema, *args, **kwargs):
            checked.append(schema)
            return original(schema, *args, **kwargs)

        monkeypatch.setattr(
            validator, "check_schema", check_schema
        )

        schema = {"type": "null"}

        for _ in range(depth):
            schema = {"allOf": [schema]}

        assert tool_scripts._takes_none(schema) is True
        assert len(checked) == 1

    def test_unchecked_reference_target_is_validated_once(
        self, monkeypatch
    ):
        validator = tool_scripts.Draft202012Validator
        original = validator.check_schema
        checked = []

        def check_schema(schema, *args, **kwargs):
            checked.append(schema)
            return original(schema, *args, **kwargs)

        monkeypatch.setattr(
            validator, "check_schema", check_schema
        )

        target = {"type": "null"}

        schema = {
            "allOf": [
                {"$ref": "#/default"},
                {"$ref": "#/default"},
            ],
            "default": target,
        }

        assert tool_scripts._takes_none(schema) is True
        assert len(checked) == 2
        assert checked[0] is schema
        assert checked[1] is target


@pytest.mark.unit
class TestStubs:
    def test_a_typed_return_becomes_typed_dicts(self):
        returns = {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"number": {"type": "integer"}, "title": {"type": "string"}},
                "required": ["number", "title"],
            },
        }
        stubs = render_stubs([_function(returns=returns)])
        assert "class ListIssuesResultItem(TypedDict):\n    number: int\n    title: str" in stubs
        assert (
            'async def list_issues(repo: str, state: Literal["open", "closed"] | None = None) '
            "-> list[ListIssuesResultItem]:" in stubs
        )
        assert '"""List issues."""' in stubs

    def test_an_unknown_return_is_any_and_compact_stubs_drop_the_shapes(self):
        assert "-> Any:" in render_stubs([_function()])
        returns = {"type": "object", "properties": {"id": {"type": "string"}}}
        compact = render_stubs([_function(returns=returns)], detailed=False, docs=False)
        assert "TypedDict" not in compact and "-> dict[str, Any]: ..." in compact

    def test_keys_that_are_not_identifiers_use_the_functional_form(self):
        returns = {"type": "object", "properties": {"content-type": {"type": "string"}}}
        stubs = render_stubs([_function(returns=returns)])
        assert 'ListIssuesResult = TypedDict("ListIssuesResult", {"content-type": str}, total=False)' in stubs

    def test_the_checker_gets_plain_types_and_any_returns(self):
        returns = {"type": "object", "properties": {"id": {"type": "string"}}}
        stubs = checker_stubs([_function(returns=returns)])
        assert "async def list_issues(repo: str, state: str | None = None) -> Any: ..." in stubs
        assert "Literal" not in stubs and "TypedDict" not in stubs

    def test_a_parameter_that_cannot_be_a_keyword_makes_a_kwargs_stub(self):
        params, kwargs_only = tool_scripts._params(
            {"type": "object", "properties": {"from": {"type": "string"}}, "required": ["from"]}
        )
        assert kwargs_only is True
        function = _function(params=params)
        function.kwargs_only = True
        assert "async def list_issues(**kwargs: Any) -> Any:" in render_stubs([function])
        assert "Keyword arguments: from." in render_stubs([function])

    def test_names_become_identifiers_that_shadow_nothing(self):
        assert tool_scripts._identifier("notion-search") == "notion_search"
        assert tool_scripts._identifier("list") == "list_tool"
        assert tool_scripts._identifier("json") == "json_tool"
        assert tool_scripts._identifier("2fa") == "_2fa"

    def test_the_description_lists_active_functions_and_says_search_finds_more(self):
        listed = _function()
        held = _function(name="get_issue", active=False)
        text = tool_scripts.describe([listed, held], searching=True)
        assert "async def list_issues" in text and "get_issue" not in text
        assert "search_tools finds more tools" in text

    def test_a_large_catalog_falls_back_to_names_within_the_budget(self):
        many = [_function(name=f"action_{i:03d}") for i in range(400)]
        text = tool_scripts.describe(many, searching=True)
        assert len(text) <= tool_scripts._DESCRIPTION_BUDGET
        assert "Also callable with the same parameters" in text
        assert re.search(r", and \d+ more$", text)
        assert "async def action_000(" in text

    def test_stubs_shrink_before_they_pass_the_budget(self):
        returns = {
            "type": "array",
            "items": {"type": "object", "properties": {k: {"type": "string"} for k in ("id", "title", "url")}},
        }
        for count in (1, 5, 10, 20, 40):
            functions = [_function(name=f"list_things_{i}", returns=returns) for i in range(count)]
            text = tool_scripts.describe(functions, searching=True)
            assert len(text) <= tool_scripts._DESCRIPTION_BUDGET, count
        assert "TypedDict" in tool_scripts.describe([_function(returns=returns)], searching=False)


@pytest.mark.unit
class TestEligibility:
    def test_only_read_only_actions_that_need_no_approval(self, turn):
        names = {f.llm_name for f in eligible_functions(turn.executor, turn.tools_dict)}
        # Writes (note_overwrite) and approval-gated reads (ddg_news_search) are left out.
        assert names == {"cryptoprice_get", "ddg_web_search", "note_view"}

    def test_excluded_tools_and_actions(self, turn):
        turn.tools_dict["mon"] = {
            "id": "mon", "name": "monitor", "config": {},
            "actions": [_action("monitor_list", {}, [])],
        }
        turn.tools_dict["think"] = {
            "id": "think", "name": "think", "config": {}, "actions": [_action("reason", {}, [])],
        }
        turn.tools_dict["client"] = {
            "id": "client", "name": "cryptoprice", "client_side": True, "config": {},
            "actions": [_action("client_price", {}, [])],
        }
        schemas = turn.executor.prepare_tools_for_llm(turn.tools_dict)
        turn.agent.tools = tool_search.prepare(turn.agent, turn.tools_dict, schemas)
        names = {f.llm_name for f in eligible_functions(turn.executor, turn.tools_dict)}
        assert {"monitor_list", "reason", "client_price"}.isdisjoint(names)

    def test_mcp_actions_need_a_trusted_read_only_hint(self, turn):
        turn.tools_dict[MCP_ID] = {
            "id": MCP_ID, "name": "mcp_tool", "config": {},
            "actions": [
                _action("list-pages", {"q": {"type": "string"}}, [], annotations={"readOnlyHint": True}),
                _action("create_page", {}, [], annotations={"readOnlyHint": True}),
                _action("get_page", {}, []),
            ],
        }
        schemas = turn.executor.prepare_tools_for_llm(turn.tools_dict)
        turn.agent.tools = tool_search.prepare(turn.agent, turn.tools_dict, schemas)
        functions = {f.llm_name: f for f in eligible_functions(turn.executor, turn.tools_dict)}
        assert "list-pages" in functions and functions["list-pages"].name == "list_pages"
        assert "create_page" not in functions and "get_page" not in functions

    def test_held_back_actions_are_callable_but_not_listed(self, turn):
        catalog = tool_search.catalog_of(turn.executor)
        catalog._active.discard("ddg_web_search")
        functions = {f.llm_name: f for f in eligible_functions(turn.executor, turn.tools_dict)}
        assert functions["ddg_web_search"].active is False
        assert "async def ddg_web_search" in checker_stubs(list(functions.values()))


@pytest.mark.unit
class TestOffer:
    def test_offered_past_the_minimum_with_stubs_for_listed_actions(self, turn):
        assert tool_scripts.offer(turn.agent, turn.tools_dict) is True
        schema = turn.agent.tools[-1]["function"]
        assert schema["name"] == RUN_TOOL_SCRIPT
        assert "async def cryptoprice_get(symbol: str, currency: str | None = None)" in schema["description"]
        assert "note_overwrite" not in schema["description"]
        assert schema["parameters"]["required"] == ["code"]
        assert tool_search.catalog_of(turn.executor).is_active(RUN_TOOL_SCRIPT)
        # Prepared again (a resumed turn), it keeps the entry it has.
        assert tool_scripts.offer(turn.agent, turn.tools_dict) is True
        assert [s["function"]["name"] for s in turn.agent.tools].count(RUN_TOOL_SCRIPT) == 1

    def test_not_offered_under_the_minimum(self, turn, monkeypatch):
        monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_SCRIPT_MIN_ACTIONS", 4, raising=False)
        assert tool_scripts.offer(turn.agent, turn.tools_dict) is False
        assert RUN_TOOL_SCRIPT_TOOL_ID not in turn.tools_dict

    def test_the_setting_and_the_agents_config(self, turn, monkeypatch):
        from docsgpt.guardrails.config import ToolScriptConfig

        turn.agent.tool_script_config = ToolScriptConfig(enabled=False)
        assert tool_scripts.offer(turn.agent, turn.tools_dict) is False
        monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_SCRIPT_ENABLED", False, raising=False)
        turn.agent.tool_script_config = ToolScriptConfig(enabled=True)
        assert tool_scripts.offer(turn.agent, turn.tools_dict) is True

    def test_implicit_default_chat_tools_do_not_count(self, turn):
        for key in (PRICE_ID, SEARCH_ID, NOTES_ID):
            turn.tools_dict[key]["default"] = True
        assert tool_scripts.offer(turn.agent, turn.tools_dict) is False
        # In an agent (or a workflow node) the same tools were picked, so they count.
        turn.executor.agent_id = "00000000-0000-0000-0000-0000000000c1"
        assert tool_scripts.offer(turn.agent, turn.tools_dict) is True
        assert all(f.counts for f in eligible_functions(turn.executor, turn.tools_dict))

    def test_not_offered_without_tool_calling_or_when_the_name_is_taken(self, turn):
        turn.agent._llm_supports_tools = lambda: False
        assert tool_scripts.offer(turn.agent, turn.tools_dict) is False
        turn.agent._llm_supports_tools = lambda: True
        turn.executor._name_to_tool[RUN_TOOL_SCRIPT] = (PRICE_ID, RUN_TOOL_SCRIPT)
        assert tool_scripts.offer(turn.agent, turn.tools_dict) is False

    def test_agent_config_is_validated_and_read_leniently(self):
        from docsgpt.guardrails.config import AgentConfig, tool_script_of

        assert AgentConfig.model_validate({"tool_script": {"enabled": False}}).tool_script.enabled is False
        with pytest.raises(Exception):
            AgentConfig.model_validate({"tool_script": {"enabled": "no"}})
        assert tool_script_of({"tool_script": {"bogus": 1}}) is None
        assert AgentConfig.parse({"tool_script": {"enabled": True}, "bogus": 1}).tool_script.enabled is True


@pytest.mark.unit
class TestBridge:
    def test_a_script_aggregates_structured_results(self, turn):
        code = (
            "import asyncio\n"
            "symbols = ['BTC', 'ETH', 'DOGE']\n"
            "prices = await asyncio.gather(*[cryptoprice_get(symbol=s) for s in symbols])\n"
            "{s: p['price'] for s, p in zip(symbols, prices)}"
        )
        result, events = _run(turn, code)
        assert result == {"BTC": 100.0, "ETH": 10.0, "DOGE": 1.0}
        # Calls ran one at a time, in the order the script made them.
        assert [c["symbol"] for c in turn.price.calls] == ["BTC", "ETH", "DOGE"]
        # The UI and the conversation get the script's call alone.
        assert [(e["data"]["action_name"], e["data"]["status"]) for e in events] == [
            (RUN_TOOL_SCRIPT, "pending"), (RUN_TOOL_SCRIPT, "completed"),
        ]
        assert [c["action_name"] for c in turn.executor.tool_calls] == [RUN_TOOL_SCRIPT]
        # Every nested call is journaled under a key that names the script's call and this run of it.
        ids = [row[0] for row in turn.journal]
        assert ids[0] == "call_1"
        assert all(re.fullmatch(rf"call_1:script:[0-9a-f]{{8}}:{n}", key) for n, key in enumerate(ids[1:], 1))
        assert len(ids) == 4 and len({key.split(":")[2] for key in ids[1:]}) == 1

    def test_the_scripts_entry_keeps_the_actions_it_called_for_the_next_turn(self, turn):
        code = (
            "await cryptoprice_get(symbol='BTC')\n"
            "await cryptoprice_get(symbol='ETH')\n"
            "len((await ddg_web_search(query='x'))['results'])"
        )
        _run(turn, code)
        [entry] = turn.executor.tool_calls
        assert entry["script_actions"] == ["cryptoprice_get", "ddg_web_search"]
        assert turn.executor.last_script_actions is None
        [saved] = turn.executor.get_truncated_tool_calls()
        assert saved["script_actions"] == ["cryptoprice_get", "ddg_web_search"]
        assert tool_search.called_in_history([{"tool_calls": [saved]}]) == {
            RUN_TOOL_SCRIPT, "cryptoprice_get", "ddg_web_search",
        }

    def test_json_text_results_arrive_parsed_and_prints_come_back(self, turn):
        code = (
            "found = await ddg_web_search('docsgpt')\n"
            "print(len(found['results']))\n"
            "[r['title'] for r in found['results']]"
        )
        result, _events = _run(turn, code)
        assert result == {"result": ["hit 0", "hit 1", "hit 2"], "printed": "3"}

    def test_a_held_back_action_runs_without_joining_the_models_tools(self, turn):
        catalog = tool_search.catalog_of(turn.executor)
        catalog._active.discard("ddg_web_search")
        result, _events = _run(turn, "len((await ddg_web_search(query='x'))['results'])")
        assert result == "3"
        assert catalog.is_deferred("ddg_web_search")

    def test_a_call_that_needs_approval_raises_in_the_script(self, turn, monkeypatch):
        real = ToolExecutor.check_pause

        def pause(self, tools_dict, call, llm_class_name):
            if call.name == "cryptoprice_get":
                return {"pause_type": "awaiting_approval", "call_id": call.id}
            return real(self, tools_dict, call, llm_class_name)

        monkeypatch.setattr(ToolExecutor, "check_pause", pause)
        code = "try:\n    await cryptoprice_get(symbol='BTC')\nexcept PermissionError as e:\n    out = str(e)\nout"
        result, _events = _run(turn, code)
        assert "needs approval" in result and "call it directly" in result
        assert turn.price.calls == []

    def test_a_headless_refusal_raises_with_its_reason(self, turn, monkeypatch):
        real = ToolExecutor.check_pause

        def refuse(self, tools_dict, call, llm_class_name):
            if call.name == "cryptoprice_get":
                return {"pause_type": "headless_denied", "deny_reason": "not in the run's tool_allowlist"}
            return real(self, tools_dict, call, llm_class_name)

        monkeypatch.setattr(ToolExecutor, "check_pause", refuse)
        result, _events = _run(turn, "await cryptoprice_get(symbol='BTC')")
        assert result.startswith("Error: the script did not finish.")
        assert "PermissionError" in result and "not in the run's tool_allowlist" in result

    def test_a_headless_refusal_is_journaled_and_reported(self, turn, monkeypatch):
        real = ToolExecutor.check_pause

        def refuse(self, tools_dict, call, llm_class_name):
            if call.name == "cryptoprice_get":
                return {"pause_type": "headless_denied", "deny_reason": "not in the run's tool_allowlist"}
            return real(self, tools_dict, call, llm_class_name)

        monkeypatch.setattr(ToolExecutor, "check_pause", refuse)
        turn.executor.headless = True
        _run(turn, "try:\n    await cryptoprice_get(symbol='BTC')\nexcept PermissionError:\n    pass\n1")
        [denial] = turn.executor.headless_denials
        assert denial["action_name"] == "cryptoprice_get" and ":script:" in denial["call_id"]
        assert denial["deny_reason"] == "not in the run's tool_allowlist"
        assert (denial["call_id"], "cryptoprice", "cryptoprice_get", {"symbol": "BTC"}) in turn.journal

    def test_a_round_out_of_time_stops_the_script_before_the_next_call(self, turn, monkeypatch):
        from docsgpt.core.run_budget import RoundDeferred

        checks = {"count": 0}

        def check_stream(message_id):
            checks["count"] += 1
            # The script's own call, then its first nested call; the second finds the round over.
            if checks["count"] == 3:
                raise RoundDeferred()

        monkeypatch.setattr("docsgpt.activity.flags.check_stream", check_stream)
        result, events = _run(turn, "await cryptoprice_get(symbol='BTC')\nawait cryptoprice_get(symbol='ETH')")
        assert "ran out of time" in result and "after 1 tool call(s) ran" in result
        assert [c["symbol"] for c in turn.price.calls] == ["BTC"]
        assert events[-1]["data"]["status"] == "completed"

    def test_a_failed_call_raises_and_is_listed(self, turn):
        result, _events = _run(turn, "await cryptoprice_get(symbol='ETH')\nawait cryptoprice_get(symbol='BAD')")
        assert "RuntimeError: cryptoprice_get failed:" in result and "unknown symbol" in result
        assert "Tool calls it made (2):" in result
        assert '- cryptoprice_get({"symbol": "ETH"}): ok' in result

    def test_the_turns_executor_state_is_restored(self, turn):
        turn.executor.background = sentinel = object()
        turn.executor.pending_native_parts = [{"kind": "image"}]
        turn.executor.images_shown = 2
        _run(turn, "await cryptoprice_get(symbol='BTC')")
        assert turn.executor.background is sentinel
        assert turn.executor.images_shown == 2
        assert turn.executor.keep_structured_results is False
        assert turn.executor.pending_native_parts == [{"kind": "image"}]

    def test_the_tool_needs_its_executor(self):
        assert RunToolScriptTool({}).execute_action(RUN_TOOL_SCRIPT, code="1").startswith("Error")

    def test_script_preserves_explicit_null_but_not_omitted_argument(self, turn):
        entry = turn.executor.tool_catalog.entries["cryptoprice_get"]
        entry.schema["function"]["parameters"]["properties"]["currency"] = {
            "enum": ["USD", "EUR", None],
        }

        code = (
            "await cryptoprice_get(symbol='BTC', currency=None)\n"
            "await cryptoprice_get(symbol='ETH')"
        )

        _run(turn, code)

        assert turn.price.calls == [
            {"symbol": "BTC", "currency": None},
            {"symbol": "ETH"},
        ]


@pytest.mark.unit
class TestLimitsAndErrors:
    def test_the_call_limit_stops_the_script(self, turn, monkeypatch):
        monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_SCRIPT_MAX_CALLS", 3, raising=False)
        result, _events = _run(turn, "for i in range(10):\n    await cryptoprice_get(symbol='BTC')")
        assert "more than 3 tool calls" in result
        assert len(turn.price.calls) == 3

    def test_the_turns_scripts_share_a_call_limit(self, turn, monkeypatch):
        monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_SCRIPT_MAX_CALLS_PER_TURN", 3, raising=False)
        code = "await cryptoprice_get(symbol='BTC')\nawait cryptoprice_get(symbol='ETH')\n'done'"
        assert _run(turn, code)[0] == "done"
        result, _events = _run(turn, code)
        assert "already made 3 tool calls" in result and "(3)" in result
        assert len(turn.price.calls) == 3

    def test_shared_references_in_the_value_are_bounded(self, turn):
        result, _events = _run(turn, "v = 1\nfor i in range(40):\n    v = [v, v]\nv")
        assert result.startswith("Error:") and "The script's value would be more than" in result

    def test_shared_references_in_arguments_never_reach_the_tool(self, turn):
        code = (
            "from typing import Any, cast\n"
            "v = ['x' * 1000]\n"
            "for i in range(20):\n"
            "    v = [v, v]\n"
            "try:\n"
            "    await cryptoprice_get(symbol=cast(Any, v))\n"
            "except ValueError as e:\n"
            "    out = str(e)\n"
            "out"
        )
        result, _events = _run(turn, code)
        assert result.startswith("The arguments of cryptoprice_get() would be more than")
        assert turn.price.calls == [] and len(turn.journal) == 1

    def test_a_result_over_the_budget_is_a_catchable_failure(self, turn, monkeypatch):
        real = tool_scripts.Budget

        class TightResults(real):
            """A tool result's budget of a few bytes; the arguments' stays as it is."""

            def __init__(self, max_bytes: int, max_nodes: int, what: str) -> None:
                super().__init__(16 if what.startswith("The result of") else max_bytes, max_nodes, what)

        monkeypatch.setattr(tool_scripts, "Budget", TightResults)
        code = (
            "try:\n"
            "    await ddg_web_search(query='x')\n"
            "    out = 'kept'\n"
            "except ValueError as e:\n"
            "    out = str(e)\n"
            "out"
        )
        result, _events = _run(turn, code)
        assert result.startswith("The result of ddg_web_search would be more than")
        assert "a filter, a page or fewer items" in result
        # Uncaught, the script's failure report lists the call as failed, not ok.
        failed, _events = _run(turn, "await ddg_web_search(query='x')")
        assert "ddg_web_search" in failed and ": ok" not in failed and "failed" in failed

    def test_arguments_over_the_cap_are_refused(self, turn):
        code = "try:\n    await cryptoprice_get(symbol='x' * 200_000)\nexcept ValueError as e:\n    out = str(e)\nout"
        result, _events = _run(turn, code)
        assert "a call from a script may send at most 131,072" in result or "would be more than 131,072" in result
        assert turn.price.calls == []

    def test_what_it_printed_counts_toward_the_size_limit(self, turn, monkeypatch):
        monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_RESULT_REF_MAX_BYTES", 1000, raising=False)
        result, _events = _run(turn, "print('x' * 600)\n'y' * 600")
        assert result.startswith("Error:") and "more than the 1,000 a script may return" in result

    def test_the_compute_limit(self, turn, monkeypatch):
        monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_SCRIPT_TIMEOUT_SECONDS", 0.2, raising=False)
        result, _events = _run(turn, "while True:\n    pass")
        assert "TimeoutError" in result and "more than 0.2 s" in result

    def test_the_memory_limit(self, turn, monkeypatch):
        monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_SCRIPT_MAX_MEMORY_MB", 16, raising=False)
        result, _events = _run(turn, "x = 'a' * (64 * 1024 * 1024)\nlen(x)")
        assert "MemoryError" in result and "16 MB" in result

    def test_type_errors_come_back_before_anything_runs(self, turn):
        result, _events = _run(turn, "await cryptoprice_get(sym='BTC')")
        assert "did not pass type checking" in result and "unknown-argument" in result
        assert "No tool calls ran." in result and turn.price.calls == []

    def test_a_missing_await_is_caught(self, turn):
        result, _events = _run(turn, "p = cryptoprice_get(symbol='BTC')\np['price']")
        assert "not-subscriptable" in result

    def test_a_write_action_is_named_as_such(self, turn):
        result, _events = _run(turn, "await note_overwrite(text='x')")
        assert "note_overwrite can't be called from a script" in result

    def test_runtime_errors_keep_their_traceback(self, turn):
        result, _events = _run(turn, "rows = await ddg_web_search(query='x')\nrows['nope']")
        assert "Traceback" in result and "KeyError" in result
        assert '- ddg_web_search({"query": "x"}): ok' in result

    def test_no_files_and_an_empty_script(self, turn):
        assert "PermissionError" in _run(turn, "open('/etc/hosts').read()")[0]
        assert _run(turn, "   ")[0].startswith("Error: code is required")
        assert "without a value" in _run(turn, "x = 1")[0]


@pytest.mark.unit
class TestValues:
    def test_only_json_like_values_enter(self):
        import datetime

        value = {"a": (1, 2), 3: {"b"}, "c": datetime.date(2024, 1, 2), "d": b"xy", "e": float("nan"), "f": object}
        out = to_script(value)
        assert out["a"] == [1, 2] and out["3"] == ["b"] and out["c"] == "2024-01-02" and out["d"] == "xy"
        assert out["e"] == "nan" and isinstance(out["f"], str)

    def test_shared_references_are_charged_every_time(self):
        value: Any = [1]
        for _ in range(40):
            value = [value, value]
        with pytest.raises(tool_scripts.ScriptStopped):
            from_script(value)
        with pytest.raises(tool_scripts.ScriptStopped):
            to_script(value)

    def test_the_depth_cap_does_not_render_the_subtree(self):
        value: Any = "leaf"
        for _ in range(100):
            value = [value]
        out = to_script(value)
        for _ in range(64):
            out = out[0]
        assert out == "…"

    def test_values_leave_as_json(self):
        import datetime

        value = {"t": (1, 2), "s": {3, 1}, 4: None, "dt": datetime.datetime(2024, 1, 1), "big": 2 ** 20000}
        out = from_script(value)
        assert out == {"t": [1, 2], "s": [1, 3], "4": None, "dt": "2024-01-01T00:00:00", "big": out["big"]}
        assert out["big"].startswith("<integer of")
        json.dumps(out)


@pytest.fixture
def scripts_on(monkeypatch):
    monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_SEARCH_ENABLED", False, raising=False)
    monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_SCRIPT_ENABLED", True, raising=False)
    monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_SCRIPT_MIN_ACTIONS", 2, raising=False)


@pytest.mark.unit
class TestAgentWiring:
    def test_preparing_tools_offers_it_and_a_resume_keeps_one(
        self, agent_base_params, mock_llm_creator, mock_llm_handler_creator, scripts_on
    ):
        from docsgpt.agents.classic_agent import ClassicAgent

        agent = ClassicAgent(**agent_base_params)
        agent._llm_supports_tools = lambda: True
        tools_dict = _tools()
        agent._prepare_tools(tools_dict)
        names = [schema["function"]["name"] for schema in agent.tools]
        assert names.count(RUN_TOOL_SCRIPT) == 1
        assert agent.tools is agent.tool_executor.tool_catalog.sent
        # A paused turn saves its tools as JSON; the resume prepares them again.
        saved = json.loads(json.dumps(tools_dict))
        resumed = ClassicAgent(**agent_base_params)
        resumed._llm_supports_tools = lambda: True
        resumed._prepare_tools(saved)
        assert [schema["function"]["name"] for schema in resumed.tools].count(RUN_TOOL_SCRIPT) == 1

    def test_an_agent_can_turn_it_off(self, agent_base_params, mock_llm_creator, mock_llm_handler_creator, scripts_on):
        from docsgpt.agents.classic_agent import ClassicAgent

        agent = ClassicAgent(**{**agent_base_params, "agent_config": {"tool_script": {"enabled": False}}})
        agent._llm_supports_tools = lambda: True
        tools_dict = _tools()
        agent._prepare_tools(tools_dict)
        assert RUN_TOOL_SCRIPT not in [schema["function"]["name"] for schema in agent.tools]
        assert RUN_TOOL_SCRIPT_TOOL_ID not in tools_dict

    def test_a_resume_keeps_an_agent_that_turned_it_off(
        self, agent_base_params, mock_llm_creator, mock_llm_handler_creator, scripts_on
    ):
        from docsgpt.agents.classic_agent import ClassicAgent

        agent = ClassicAgent(**{**agent_base_params, "agent_config": {"tool_script": {"enabled": False}}})
        agent._llm_supports_tools = lambda: True
        tools_dict = _tools()
        agent._prepare_tools(tools_dict)
        state = json.loads(json.dumps(agent.paused_turn_state()))
        assert state["tool_script"] == {"enabled": False}
        # The resume builds the agent from the saved state alone, as ``StreamProcessor`` passes it on.
        resumed = ClassicAgent(**{**agent_base_params, "agent_config": {"tool_script": state["tool_script"]}})
        resumed._llm_supports_tools = lambda: True
        saved = json.loads(json.dumps(tools_dict))
        resumed._prepare_tools(saved)
        assert RUN_TOOL_SCRIPT not in [schema["function"]["name"] for schema in resumed.tools]
        assert RUN_TOOL_SCRIPT_TOOL_ID not in saved

    def test_an_agent_without_its_own_choice_saves_none(
        self, agent_base_params, mock_llm_creator, mock_llm_handler_creator
    ):
        from docsgpt.agents.classic_agent import ClassicAgent

        assert ClassicAgent(**agent_base_params).paused_turn_state()["tool_script"] is None

    def test_a_pause_saves_the_script_calls_the_turn_made(
        self, agent_base_params, mock_llm_creator, mock_llm_handler_creator
    ):
        from docsgpt.agents.classic_agent import ClassicAgent

        agent = ClassicAgent(**agent_base_params)
        assert agent.paused_turn_state()["script_calls"] == 0
        agent.tool_executor.script_calls = 7
        assert agent.paused_turn_state()["script_calls"] == 7

    def test_the_resume_passes_the_saved_choice_to_the_agent(self, monkeypatch, pg_conn):
        from contextlib import nullcontext
        from unittest.mock import MagicMock

        from docsgpt.agents import agent_creator as ac_mod
        from docsgpt.api.answer.services import continuation_service as cont_mod
        from docsgpt.api.answer.services import stream_processor as sp_mod
        from docsgpt.api.answer.services.stream_processor import StreamProcessor
        from docsgpt.llm import llm_creator as llm_creator_mod
        from docsgpt.llm.handlers import handler_creator as handler_mod

        # The resume looks up the chat's team; the throwaway database has no such chat, so it is Personal.
        monkeypatch.setattr(sp_mod, "db_readonly", lambda: nullcontext(pg_conn))
        cont_service = MagicMock()
        cont_service.claim_state.return_value = {
            "messages": [], "pending_tool_calls": [], "tools_dict": {}, "tool_schemas": [], "client_tools": None,
            "agent_config": {
                "model_id": "m1", "llm_name": "openai", "api_key": "k", "agent_type": "ClassicAgent",
                "guardrails": {"mode": "detect"}, "tool_script": {"enabled": False}, "script_calls": 7,
            },
        }
        monkeypatch.setattr(cont_mod, "ContinuationService", lambda: cont_service)
        monkeypatch.setattr(llm_creator_mod.LLMCreator, "create_llm", lambda *a, **kw: MagicMock())
        monkeypatch.setattr(handler_mod.LLMHandlerCreator, "create_handler", lambda *a, **kw: MagicMock())
        executor = MagicMock(client_tools=None, script_calls=0)
        monkeypatch.setattr(te_mod, "ToolExecutor", lambda **kw: executor)
        created: Dict[str, Any] = {}
        monkeypatch.setattr(
            ac_mod.AgentCreator, "create_agent", lambda *a, **kw: created.update(kw) or MagicMock(),
        )
        sp = StreamProcessor.__new__(StreamProcessor)
        sp.data = {}
        sp.decoded_token = {"sub": "u"}
        sp.initial_user_id = "u"
        sp.model_id = "m"
        sp.model_user_id = None
        sp.agent_key = None
        sp._agent_data = None
        sp.attachments = []
        sp.earlier_attachments = []
        sp.agent_config = {}
        sp.conversation_id = "00000000-0000-0000-0000-000000000001"

        sp.resume_from_tool_actions(tool_actions=[], conversation_id="00000000-0000-0000-0000-000000000001")

        assert created["agent_config"] == {"guardrails": {"mode": "detect"}, "tool_script": {"enabled": False}}
        # The turn's scripts keep one call allowance across the pause.
        assert executor.script_calls == 7


@pytest.mark.unit
class TestLimits:
    def test_unset_limits_fall_back_to_the_settings_defaults(self, monkeypatch):
        from docsgpt.core.settings import settings

        fields = type(settings).model_fields
        for name in ("TOOL_SCRIPT_MAX_MEMORY_MB", "TOOL_SCRIPT_MAX_CALLS", "TOOL_SCRIPT_MIN_ACTIONS"):
            monkeypatch.setattr(settings, name, None, raising=False)
        bounds = tool_scripts.limits()
        assert bounds.memory_bytes == fields["TOOL_SCRIPT_MAX_MEMORY_MB"].default * 1024 * 1024
        assert bounds.max_calls == fields["TOOL_SCRIPT_MAX_CALLS"].default
        assert tool_scripts.min_actions() == fields["TOOL_SCRIPT_MIN_ACTIONS"].default


def _search(turn, query: str) -> str:
    """Run the model's ``search_tools`` call through the executor; its result."""
    call = ToolCall(id=f"search_{query}", name=tool_search.SEARCH_TOOLS, arguments={"query": query})
    generator = turn.executor.execute(turn.tools_dict, call, "OpenAILLM")
    while True:
        try:
            next(generator)
        except StopIteration as stop:
            return stop.value[0]


def _names(schemas) -> List[str]:
    return [schema["function"]["name"] for schema in schemas]


@pytest.fixture
def held_back(turn, monkeypatch):
    """The same turn prepared again with tool search on, so every action of the agent waits for a search."""
    monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_SEARCH_ENABLED", True, raising=False)
    monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_SEARCH_THRESHOLD", 2, raising=False)
    turn.agent._tool_search_tools = None
    turn.agent.tools = tool_search.prepare(
        turn.agent, turn.tools_dict, turn.executor.prepare_tools_for_llm(turn.tools_dict)
    )
    assert _names(turn.agent.tools) == [tool_search.SEARCH_TOOLS]
    return turn


@pytest.mark.unit
class TestOfferAfterSearch:
    def test_not_offered_while_no_read_only_action_is_listed(self, held_back):
        assert tool_scripts.offer(held_back.agent, held_back.tools_dict) is False
        assert RUN_TOOL_SCRIPT_TOOL_ID not in held_back.tools_dict
        assert _names(held_back.agent.tools) == [tool_search.SEARCH_TOOLS]
        # The search tool says what a script could do with what it finds.
        search = held_back.tools_dict[tool_search.SEARCH_TOOLS_TOOL_ID]["actions"][0]["description"]
        assert "run_tool_script" in search

    def test_the_search_tool_says_nothing_of_scripts_when_they_are_off(self, turn, monkeypatch):
        monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_SCRIPT_ENABLED", False, raising=False)
        monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_SEARCH_ENABLED", True, raising=False)
        monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_SEARCH_THRESHOLD", 2, raising=False)
        turn.agent._tool_search_tools = None
        tool_search.prepare(turn.agent, turn.tools_dict, turn.executor.prepare_tools_for_llm(turn.tools_dict))
        search = turn.tools_dict[tool_search.SEARCH_TOOLS_TOOL_ID]["actions"][0]["description"]
        assert "run_tool_script" not in search

    def test_a_search_that_lists_only_a_write_does_not_offer_it(self, held_back):
        tool_scripts.offer(held_back.agent, held_back.tools_dict)
        result = _search(held_back, "note_overwrite")
        assert "note_overwrite" in result and RUN_TOOL_SCRIPT not in result
        assert RUN_TOOL_SCRIPT_TOOL_ID not in held_back.tools_dict
        assert _names(held_back.agent.tools) == [tool_search.SEARCH_TOOLS, "note_overwrite"]

    def test_a_search_that_lists_a_read_only_action_appends_it(self, held_back):
        tool_scripts.offer(held_back.agent, held_back.tools_dict)
        result = _search(held_back, "cryptoprice_get")
        assert f"{RUN_TOOL_SCRIPT} is now available" in result
        assert _names(held_back.agent.tools) == [tool_search.SEARCH_TOOLS, "cryptoprice_get", RUN_TOOL_SCRIPT]
        catalog = tool_search.catalog_of(held_back.executor)
        assert catalog.is_active(RUN_TOOL_SCRIPT) and catalog.entries[RUN_TOOL_SCRIPT].core
        description = held_back.agent.tools[-1]["function"]["description"]
        # Stubs for what is listed; the held-back reads stay callable by name.
        assert "async def cryptoprice_get(" in description and "ddg_web_search" not in description
        assert "search_tools finds more tools" in description
        # Marked read-only, the tool itself is still never one a script calls.
        names = {f.llm_name for f in eligible_functions(held_back.executor, held_back.tools_dict)}
        assert RUN_TOOL_SCRIPT not in names and "cryptoprice_get" in names
        # A later search adds nothing more.
        assert RUN_TOOL_SCRIPT not in _search(held_back, "ddg_web_search")
        assert _names(held_back.agent.tools).count(RUN_TOOL_SCRIPT) == 1

    def test_a_script_run_earlier_in_the_conversation_offers_it_at_once(self, held_back):
        held_back.agent.chat_history = [
            {"prompt": "p", "tool_calls": [{"tool_name": RUN_TOOL_SCRIPT, "action_name": RUN_TOOL_SCRIPT}]}
        ]
        assert tool_scripts.offer(held_back.agent, held_back.tools_dict) is True
        assert _names(held_back.agent.tools) == [tool_search.SEARCH_TOOLS, RUN_TOOL_SCRIPT]
        description = held_back.agent.tools[-1]["function"]["description"]
        assert "No listed tool can be called from a script yet" in description

    def test_calling_it_by_name_before_it_is_offered_offers_and_runs_it(self, held_back):
        assert tool_scripts.offer(held_back.agent, held_back.tools_dict) is False
        call = ToolCall(id="call_9", name=RUN_TOOL_SCRIPT, arguments={"code": "await cryptoprice_get(symbol='ETH')"})
        tool_search.activate_called(held_back.executor, call.name)
        generator = held_back.executor.execute(held_back.tools_dict, call, "OpenAILLM")
        while True:
            try:
                next(generator)
            except StopIteration as stop:
                result = stop.value[0]
                break
        assert "10.0" in json.dumps(result)
        assert RUN_TOOL_SCRIPT in _names(held_back.agent.tools)
        assert held_back.executor.tool_calls[-1]["status"] == "completed"

    def test_calling_it_by_name_offers_nothing_when_scripts_are_off(self, held_back, monkeypatch):
        monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_SCRIPT_MIN_ACTIONS", 9, raising=False)
        assert tool_scripts.offer(held_back.agent, held_back.tools_dict) is False
        tool_search.activate_called(held_back.executor, RUN_TOOL_SCRIPT)
        assert RUN_TOOL_SCRIPT_TOOL_ID not in held_back.tools_dict

    def test_a_call_by_name_offers_it_too(self, held_back):
        tool_scripts.offer(held_back.agent, held_back.tools_dict)
        tool_search.activate_called(held_back.executor, "note_view")
        assert RUN_TOOL_SCRIPT in _names(held_back.agent.tools)

    def test_a_resumed_turn_keeps_what_the_search_added(self, held_back):
        tool_scripts.offer(held_back.agent, held_back.tools_dict)
        _search(held_back, "cryptoprice_get")
        # A paused turn saves its tools as JSON; the resume prepares them again.
        saved = json.loads(json.dumps(held_back.tools_dict))
        executor = ToolExecutor(user="u1", decoded_token={"sub": "u1"})
        resumed = SimpleNamespace(
            tool_executor=executor, chat_history=[], tool_search_config=None, tool_script_config=None,
            _llm_supports_tools=lambda: True,
        )
        tool_search.keep_decision(resumed, saved)
        resumed.tools = tool_search.prepare(resumed, saved, executor.prepare_tools_for_llm(saved))
        assert tool_scripts.offer(resumed, saved) is True
        tool_search.settle_order(resumed)
        names = _names(resumed.tools)
        # The same list, in the same order, as before the pause.
        assert names == _names(held_back.agent.tools) == [tool_search.SEARCH_TOOLS, "cryptoprice_get", RUN_TOOL_SCRIPT]
        assert tool_search.catalog_of(executor).is_deferred("ddg_web_search")

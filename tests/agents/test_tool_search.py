"""Tool search: past the threshold a turn sends its core actions and finds the rest with search_tools."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from docsgpt.agents import tool_search
from docsgpt.agents.tool_executor import ToolExecutor
from docsgpt.agents.tool_search import (
    ACTIVATED,
    SEARCH_TOOLS,
    SEARCH_TOOLS_TOOL_ID,
    ToolCatalog,
    called_in_history,
    called_in_messages,
    parameter_summary,
    returns_summary,
    tokenize,
)
from docsgpt.agents.tools.search_tools import SearchToolsTool
from docsgpt.agents.tools.tool_action_parser import ToolActionParser

GITHUB_ID = "00000000-0000-0000-0000-0000000000a1"
NOTION_ID = "00000000-0000-0000-0000-0000000000a2"


def _action(name, description, params, required=None):
    return {
        "name": name,
        "description": description,
        "active": True,
        "parameters": {
            "type": "object",
            "properties": {p: {"type": "string", "filled_by_llm": True} for p in params},
            "required": list(required if required is not None else params[:1]),
        },
    }


def _github(count=20):
    verbs = ["list", "create", "update", "delete", "close"]
    nouns = ["issue", "pull_request", "branch", "label", "milestone"]
    actions = [
        _action(f"{verb}_{noun}", f"{verb.title()} a {noun.replace('_', ' ')} in a GitHub repository.", ["repository"])
        for verb in verbs
        for noun in nouns
    ][:count]
    return {"id": GITHUB_ID, "name": "mcp_tool", "display_name": "GitHub", "config": {}, "actions": actions}


def _notion(count=12):
    verbs = ["get", "create", "update"]
    nouns = ["page", "database", "block", "comment"]
    actions = [
        _action(f"notion_{verb}_{noun}", f"{verb.title()} a Notion {noun}.", ["page_id"])
        for verb in verbs
        for noun in nouns
    ][:count]
    return {"id": NOTION_ID, "name": "mcp_tool", "display_name": "Notion", "config": {}, "actions": actions}


def _tools(github=20, notion=12):
    return {GITHUB_ID: _github(github), NOTION_ID: _notion(notion)}


def _add_internal(tools_dict, *_args):
    from docsgpt.agents.tools.internal_search import INTERNAL_TOOL_ID, build_internal_tool_entry

    entry = build_internal_tool_entry(has_directory_structure=False)
    tools_dict[INTERNAL_TOOL_ID] = {**entry, "id": INTERNAL_TOOL_ID, "config": {}}


def _agent(history=None, override=None, supports=True):
    executor = ToolExecutor(user="u1")
    return SimpleNamespace(
        tool_executor=executor,
        chat_history=history or [],
        tool_search_config=override,
        _llm_supports_tools=lambda: supports,
    )


def _prepare(agent, tools_dict, called=None):
    schemas = agent.tool_executor.prepare_tools_for_llm(tools_dict)
    agent.tools = tool_search.prepare(agent, tools_dict, schemas, called=called)
    return agent.tools


def _names(schemas):
    return [schema["function"]["name"] for schema in schemas]


@pytest.fixture
def threshold(monkeypatch):
    monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_SEARCH_ENABLED", True, raising=False)
    monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_SEARCH_THRESHOLD", 30, raising=False)


@pytest.mark.unit
class TestTokenize:
    def test_splits_snake_and_camel_case_and_stems_plurals(self):
        assert tokenize("list_pullRequests") == ["list", "pull", "request"]
        assert tokenize("getHTTPResponse") == ["get", "http", "response"]
        assert tokenize("Find the issues for my repo") == ["find", "issue", "repo"]
        assert tokenize("entries") == ["entry"]
        assert tokenize("news status address analysis tags") == ["news", "status", "address", "analysis", "tag"]
        assert tokenize("views reviews apis menus") == ["view", "review", "api", "menu"]


@pytest.mark.unit
class TestThreshold:
    def test_under_the_threshold_every_action_is_sent(self, threshold):
        agent = _agent()
        tools_dict = _tools(github=10, notion=10)
        sent = _prepare(agent, tools_dict)
        assert len(sent) == 20
        assert SEARCH_TOOLS_TOOL_ID not in tools_dict
        catalog = agent.tool_executor.tool_catalog
        assert catalog.searching is False
        assert len(catalog.active_entries()) == 20 and not catalog.deferred_entries()

    def test_over_the_threshold_only_the_core_and_search_tools_are_sent(self, threshold):
        agent = _agent()
        tools_dict = _tools()
        sent = _prepare(agent, tools_dict)
        assert _names(sent) == [SEARCH_TOOLS]
        catalog = agent.tool_executor.tool_catalog
        assert catalog.searching is True
        assert len(catalog.deferred_entries()) == 32
        # Held-back actions keep their names and routing.
        assert agent.tool_executor._name_to_tool["create_issue"] == (GITHUB_ID, "create_issue")
        description = sent[0]["function"]["description"]
        assert "GitHub (20)" in description and "Notion (12)" in description

    def test_the_agents_config_overrides_the_instance_setting(self, threshold):
        from docsgpt.guardrails.config import ToolSearchConfig

        off = _agent(override=ToolSearchConfig(enabled=False))
        assert len(_prepare(off, _tools())) == 32
        lower = _agent(override=ToolSearchConfig(threshold=5))
        assert _names(_prepare(lower, _tools(github=4, notion=2))) == [SEARCH_TOOLS]

    def test_off_by_setting(self, threshold, monkeypatch):
        monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_SEARCH_ENABLED", False, raising=False)
        agent = _agent()
        assert len(_prepare(agent, _tools())) == 32

    def test_not_for_a_model_without_tools_or_when_the_name_is_taken(self, threshold):
        assert len(_prepare(_agent(supports=False), _tools())) == 32
        tools_dict = _tools()
        tools_dict[GITHUB_ID]["actions"].append(_action(SEARCH_TOOLS, "Search tools.", ["q"]))
        agent = _agent()
        assert len(_prepare(agent, tools_dict)) == 33
        assert tools_dict[GITHUB_ID]["actions"][-1]["name"] == SEARCH_TOOLS

    def test_the_tools_a_turn_adds_itself_neither_count_nor_wait(self, threshold):
        from docsgpt.agents.tools.query_tool_result import add_query_tool_result_tool

        tools_dict = _tools(github=20, notion=10)
        _add_internal(tools_dict)
        add_query_tool_result_tool(tools_dict)
        # 30 own actions: at the threshold, nothing waits.
        assert SEARCH_TOOLS not in _names(_prepare(_agent(), tools_dict))
        tools_dict = _tools()
        _add_internal(tools_dict)
        add_query_tool_result_tool(tools_dict)
        sent = _names(_prepare(_agent(), tools_dict))
        assert "search" in sent and "query_tool_result" in sent and SEARCH_TOOLS in sent
        assert "create_issue" not in sent

    def test_client_tools_and_actions_called_earlier_are_sent(self, threshold):
        tools_dict = _tools()
        tools_dict["client"] = {
            "id": "client",
            "name": "client_tools",
            "client_side": True,
            "actions": [_action("get_location", "Where the user is.", [])],
            "config": {},
        }
        history = [
            {"prompt": "p", "tool_calls": [{"tool_name": "mcp_tool", "action_name": "notion_get_page"}]},
            {"prompt": "q", "tool_calls": [{"tool_name": "unknown", "action_name": "invented"}]},
        ]
        sent = _names(_prepare(_agent(history=history), tools_dict))
        assert sent == [SEARCH_TOOLS, "notion_get_page", "get_location"]

    def test_actions_a_script_called_earlier_are_sent(self, threshold):
        history = [{"tool_calls": [{
            "tool_name": "run_tool_script", "action_name": "run_tool_script",
            "script_actions": ["list_issue", "notion_get_page"],
        }]}]
        sent = _names(_prepare(_agent(history=history), _tools()))
        assert sent == [SEARCH_TOOLS, "list_issue", "notion_get_page"]

    def test_decided_once_per_turn(self, threshold):
        agent = _agent()
        tools_dict = _tools(github=10, notion=10)
        _prepare(agent, tools_dict)
        tools_dict[GITHUB_ID]["actions"].extend(_github(20)["actions"][10:])
        tools_dict[NOTION_ID]["actions"].extend(_notion(12)["actions"][10:])
        # A re-prepare in the same turn keeps the first decision.
        assert SEARCH_TOOLS not in _names(_prepare(agent, tools_dict))
        # A new turn decides again.
        assert _names(_prepare(agent, json.loads(json.dumps(tools_dict)))) == [SEARCH_TOOLS]


@pytest.mark.unit
class TestRanking:
    @pytest.fixture
    def catalog(self, threshold):
        agent = _agent()
        tools_dict = _tools()
        _prepare(agent, tools_dict)
        return agent.tool_executor.tool_catalog

    def test_the_best_match_comes_first(self, catalog):
        assert catalog.search("create an issue", 3)[0].name == "create_issue"
        assert catalog.search("notion comment", 1)[0].name.endswith("_comment")
        assert {e.name for e in catalog.search("pull requests", 5)} == {
            "list_pull_request", "create_pull_request", "update_pull_request", "delete_pull_request",
        }

    def test_an_exact_name_wins_and_a_prefix_matches(self, catalog):
        assert catalog.search("notion_update_block", 3)[0].name == "notion_update_block"
        assert catalog.search("milest", 5)[0].name.endswith("_milestone")
        assert catalog.search("repo", 1)

    def test_no_match_names_the_searchable_tools(self, catalog):
        assert catalog.search("xylophone", 5) == []
        text = catalog.run_search("xylophone")
        assert "No tools match" in text and "GitHub (20)" in text

    def test_weak_hits_are_not_returned_or_made_callable(self, threshold):
        tools_dict = _tools()
        tools_dict["news"] = {
            "id": "news", "name": "news_feed", "display_name": "Headlines", "config": {},
            "actions": [_action("fetch_headlines", "Latest news from the wires.", ["topic"])],
        }
        for action in tools_dict[GITHUB_ID]["actions"]:
            action["description"] += " Opens a new one when needed."
        agent = _agent()
        _prepare(agent, tools_dict)
        catalog = agent.tool_executor.tool_catalog
        assert [e.name for e in catalog.search("news", 5)] == ["fetch_headlines"]
        catalog.run_search("news")
        assert _names(agent.tools) == [SEARCH_TOOLS, "fetch_headlines"]

    def test_non_english_text_is_searchable(self, threshold):
        tools_dict = _tools()
        tools_dict["ru"] = {
            "id": "ru", "name": "mcp_tool", "display_name": "Погода", "config": {},
            "actions": [_action("weather_now", "Текущая погода в городе.", ["город"])],
        }
        agent = _agent()
        _prepare(agent, tools_dict)
        assert tokenize("Текущая погода") == ["текущая", "погода"]
        assert agent.tool_executor.tool_catalog.search("погода", 3)[0].name == "weather_now"

    def test_the_tools_a_turn_adds_itself_are_not_ranked(self, catalog):
        assert all(e.tool_id != SEARCH_TOOLS_TOOL_ID for e in catalog.search("search tools", 10))


@pytest.mark.unit
class TestActivation:
    def test_found_actions_become_callable_in_a_stable_order(self, threshold):
        agent = _agent()
        tools_dict = _tools()
        sent = _prepare(agent, tools_dict)
        catalog = agent.tool_executor.tool_catalog

        text = catalog.run_search("create issue", 2)

        assert agent.tools is sent is catalog.sent
        assert _names(agent.tools)[0] == SEARCH_TOOLS
        found = _names(agent.tools)[1:]
        assert found[0] == "create_issue" and len(found) == 2
        assert "create_issue (GitHub)" in text and "repository: string" in text
        assert tools_dict[SEARCH_TOOLS_TOOL_ID]["config"][ACTIVATED][0] == [GITHUB_ID, "create_issue"]
        # Searching again adds nothing twice and says what is already there.
        again = catalog.run_search("create issue", 2)
        assert _names(agent.tools)[1:] == found
        assert "(already available)" in again

    def test_the_search_tool_runs_on_the_executors_catalog(self, threshold):
        agent = _agent()
        tools_dict = _tools()
        _prepare(agent, tools_dict)
        tool = SearchToolsTool({"executor": agent.tool_executor})
        assert "delete_branch" in tool.execute_action(SEARCH_TOOLS, query="delete branch", limit=1)
        assert "delete_branch" in _names(agent.tools)
        assert tool.execute_action(SEARCH_TOOLS, query="").startswith("Error: query is required")
        assert SearchToolsTool({}).execute_action(SEARCH_TOOLS, query="x").startswith("Error")

    def test_a_resumed_turn_sends_what_it_had_made_callable(self, threshold):
        agent = _agent()
        tools_dict = _tools()
        _prepare(agent, tools_dict)
        agent.tool_executor.tool_catalog.run_search("delete milestone", 1)
        agent.tool_executor.tool_catalog.activate(["notion_get_block"])
        # The paused call was declared when the model made it.
        tool_search.activate_called(agent.tool_executor, "list_label")
        before = _names(agent.tools)
        assert before == [SEARCH_TOOLS, "delete_milestone", "notion_get_block", "list_label"]

        saved = json.loads(json.dumps(tools_dict))
        resumed = _agent()
        after = _names(_prepare(resumed, saved, called=called_in_messages([], [{"llm_name": "list_label"}])))

        assert after == before
        assert resumed.tool_executor.tool_catalog.is_deferred("create_issue")

    def test_the_order_holds_across_a_resume_however_the_tools_joined(self, threshold):
        from docsgpt.agents.tools.check_job import add_check_job_tool
        from docsgpt.llm.handlers.base import activate_query_tool

        agent = _agent()
        tools_dict = _tools()
        add_check_job_tool(tools_dict)
        _prepare(agent, tools_dict)
        # The tools a turn adds itself lead, whatever order the dict has them in.
        assert _names(agent.tools) == ["check_job", SEARCH_TOOLS]
        catalog = agent.tool_executor.tool_catalog
        catalog.activate(["delete_label"])
        activate_query_tool(agent, tools_dict, agent.tool_executor)
        catalog.activate(["list_issue"])
        before = _names(agent.tools)
        assert before == ["check_job", SEARCH_TOOLS, "delete_label", "query_tool_result", "list_issue"]

        # The resume adds check_job again (last in the dict) and lists the paused call as called.
        saved = json.loads(json.dumps(tools_dict))
        add_check_job_tool(saved)
        resumed = _agent()
        tool_search.keep_decision(resumed, saved)
        called = called_in_messages([{"tool_calls": [{"function": {"name": "delete_label"}}]}])
        _prepare(resumed, saved, called=called)
        tool_search.settle_order(resumed)

        assert _names(resumed.tools) == before

    def test_without_search_the_agents_own_tools_lead_and_a_late_tool_stays_last(self, threshold):
        from docsgpt.agents.tools.check_job import add_check_job_tool
        from docsgpt.llm.handlers.base import activate_query_tool

        agent = _agent()
        tools_dict = {}
        add_check_job_tool(tools_dict)
        tools_dict.update(_tools(github=3, notion=2))
        _prepare(agent, tools_dict)
        own = [a["name"] for a in _github(3)["actions"]] + [a["name"] for a in _notion(2)["actions"]]
        assert _names(agent.tools) == own + ["check_job"]
        activate_query_tool(agent, tools_dict, agent.tool_executor)
        before = _names(agent.tools)

        saved = json.loads(json.dumps(tools_dict))
        add_check_job_tool(saved)
        resumed = _agent()
        tool_search.keep_decision(resumed, saved)
        _prepare(resumed, saved)
        tool_search.settle_order(resumed)

        assert _names(resumed.tools) == before == own + ["check_job", "query_tool_result"]

    def test_a_saved_turn_that_sent_everything_still_does(self, threshold):
        tools_dict = json.loads(json.dumps(_tools()))
        resumed = _agent()
        tool_search.keep_decision(resumed, tools_dict)
        assert len(_prepare(resumed, tools_dict)) == 32
        assert resumed.tool_executor.tool_catalog.searching is False

    def test_the_query_tool_joining_mid_turn_is_in_the_catalog(self, threshold):
        from docsgpt.llm.handlers.base import activate_query_tool

        agent = _agent()
        tools_dict = _tools()
        _prepare(agent, tools_dict)
        activate_query_tool(agent, tools_dict, agent.tool_executor)
        catalog = agent.tool_executor.tool_catalog
        assert [e.name for e in catalog.active_entries()] == [SEARCH_TOOLS, "query_tool_result"]
        assert catalog.entries["query_tool_result"].core is True
        assert "query_tool_result" in agent.tool_executor._available_tool_names(tools_dict)

    def test_activate_ignores_unknown_and_active_names(self, threshold):
        agent = _agent()
        _prepare(agent, _tools())
        catalog = agent.tool_executor.tool_catalog
        assert catalog.activate(["nope", SEARCH_TOOLS, None]) == []
        assert catalog.activate(["list_issue"]) == ["list_issue"]
        assert catalog.activate(["list_issue"]) == []

    def test_the_query_tool_joining_mid_turn_keeps_the_catalogs_list(self, threshold):
        from docsgpt.llm.handlers.base import activate_query_tool

        agent = _agent()
        tools_dict = _tools()
        _prepare(agent, tools_dict)
        assert activate_query_tool(agent, tools_dict, agent.tool_executor) is True
        assert agent.tools is agent.tool_executor.tool_catalog.sent
        agent.tool_executor.tool_catalog.activate(["create_label"])
        assert _names(agent.tools) == [SEARCH_TOOLS, "query_tool_result", "create_label"]


@pytest.mark.unit
class TestDirectCall:
    @pytest.fixture(autouse=True)
    def _no_exposed_secrets(self, monkeypatch):
        monkeypatch.setattr("docsgpt.monitors.secret_refs.exposed_values_strict", lambda user: {})

    def test_a_held_back_name_resolves(self, threshold):
        agent = _agent()
        _prepare(agent, _tools())
        call = SimpleNamespace(id="c1", name="delete_label", arguments="{}")
        parsed = ToolActionParser("OpenAILLM", name_mapping=agent.tool_executor._name_to_tool).parse_args(call)
        assert parsed[:2] == (GITHUB_ID, "delete_label")

    def test_calling_it_runs_it_and_makes_it_callable(self, threshold, mock_tool_manager):
        mock_tool_manager.load_tool.return_value.execute_action = Mock(return_value="deleted")
        agent = _agent()
        tools_dict = _tools()
        _prepare(agent, tools_dict)
        executor = agent.tool_executor
        call = SimpleNamespace(id="c1", name="delete_label", arguments=json.dumps({"repository": "a/b"}))

        gen = executor.execute(tools_dict, call, "OpenAILLM")
        while True:
            try:
                next(gen)
            except StopIteration as stop:
                result, call_id = stop.value
                break

        assert result == "deleted" and call_id == "c1"
        assert executor._unresolvable_calls == {}
        assert "delete_label" in _names(agent.tools)
        assert executor.tool_catalog.is_active("delete_label")
        assert [GITHUB_ID, "delete_label"] in tools_dict[SEARCH_TOOLS_TOOL_ID]["config"][ACTIVATED]

    def test_an_unknown_name_is_told_about_search(self, threshold):
        agent = _agent()
        tools_dict = _tools()
        _prepare(agent, tools_dict)
        assert agent.tool_executor._available_tool_names(tools_dict) == "search_tools, which finds the rest"
        agent.tool_executor.tool_catalog.activate(["list_issue"])
        assert agent.tool_executor._available_tool_names(tools_dict) == "list_issue; search_tools finds more"

    def test_code_can_run_a_held_back_action_without_declaring_it(self, threshold, mock_tool_manager):
        mock_tool_manager.load_tool.return_value.execute_action = Mock(return_value="ok")
        agent = _agent()
        tools_dict = _tools()
        _prepare(agent, tools_dict)
        call = SimpleNamespace(id="c2", name="list_branch", arguments=json.dumps({"repository": "a/b"}))

        gen = agent.tool_executor.execute(tools_dict, call, "OpenAILLM", activate_deferred=False)
        while True:
            try:
                next(gen)
            except StopIteration as stop:
                result, _call_id = stop.value
                break

        assert result == "ok"
        assert _names(agent.tools) == [SEARCH_TOOLS]
        assert agent.tool_executor.tool_catalog.is_deferred("list_branch")

    def test_a_refused_call_still_declares_the_action(self, threshold, monkeypatch):
        from docsgpt.llm.handlers.base import LLMHandler, ToolCall

        class _Handler(LLMHandler):
            def parse_response(self, response):
                return None

            def create_tool_message(self, tool_call, result):
                return {"role": "tool", "tool_call_id": tool_call.id, "content": str(result)}

            def _iterate_stream(self, response):
                yield from response

        monkeypatch.setattr(
            "docsgpt.agents.tool_executor.record_refused_call", lambda *a, **k: {"call_id": "c3", "status": "denied"}
        )
        monkeypatch.setattr("docsgpt.agents.tool_executor.refusal_texts", lambda *a: ("Not here.", "Not here."))
        tools_dict = _tools()
        holder = _agent()
        _prepare(holder, tools_dict)
        executor = holder.tool_executor
        executor.check_pause = Mock(return_value={
            "call_id": "c3", "name": "delete_branch", "llm_name": "delete_branch", "tool_name": "mcp_tool",
            "tool_id": GITHUB_ID, "action_name": "delete_branch", "arguments": {},
            "pause_type": "headless_denied", "deny_reason": "Not here.",
        })
        agent = Mock()
        agent.tool_executor = executor
        agent.tools = holder.tools
        agent._check_context_limit = Mock(return_value=False)

        gen = _Handler().handle_tool_calls(
            agent, [ToolCall(id="c3", name="delete_branch", arguments="{}")], tools_dict, []
        )
        while True:
            try:
                next(gen)
            except StopIteration:
                break

        agent._execute_tool_action.assert_not_called()
        assert "delete_branch" in _names(agent.tools)


@pytest.mark.unit
class TestHelpers:
    def test_prompt_named_takes_one_word_names_only_as_code(self):
        from docsgpt.agents.tool_search import prompt_named

        names = ["delete", "query", "view", "memory_view", "getPage", "list-issues"]
        template = (
            "Delete nothing and query nobody; view the page. Use memory_view, getPage and list-issues. "
            "Call `query` for lookups, or view( ... )."
        )
        assert prompt_named(template, names) == {"query", "view", "memory_view", "getPage", "list-issues"}
        assert prompt_named("delete the old rows", names) == set()
        assert prompt_named(None, names) == set()

    def test_called_in_history_and_messages(self):
        history = [{"tool_calls": [{"tool_name": "brave", "action_name": "brave_web_search"}, {"tool_name": None}]}]
        assert called_in_history(history) == {"brave_web_search"}
        script = {"tool_name": "run_tool_script", "action_name": "run_tool_script", "script_actions": ["a", 3, ""]}
        assert called_in_history([{"tool_calls": [script]}]) == {"run_tool_script", "a"}
        messages = [
            {"role": "assistant", "tool_calls": [{"id": "1", "function": {"name": "create_issue"}}]},
            {"role": "tool", "content": "ok"},
        ]
        assert called_in_messages(messages, [{"name": "list_issue"}]) == {"create_issue", "list_issue"}

    def test_parameter_and_returns_summaries(self):
        params = {
            "type": "object",
            "properties": {
                "state": {"type": "string", "enum": ["open", "closed"]},
                "labels": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["state"],
        }
        assert parameter_summary(params) == 'state: "open"|"closed", labels?: array of string'
        assert parameter_summary({"type": "object", "properties": {}}) == "none"
        returns = {"type": "array", "items": {"type": "object", "properties": {"id": {}, "title": {}}}}
        assert returns_summary(returns) == "array of object {id, title}"
        assert returns_summary({"type": "string"}) == "string"

    def test_the_returns_summary_comes_from_the_action_contract(self, threshold):
        tools_dict = _tools()
        tools_dict[GITHUB_ID]["actions"][0]["returns"] = {
            "type": "array", "items": {"type": "object", "properties": {"number": {}, "title": {}}},
        }
        agent = _agent()
        _prepare(agent, tools_dict)
        text = agent.tool_executor.tool_catalog.run_search("list_issue", 1)
        assert "Returns: array of object {number, title}." in text

    def test_catalog_of(self, threshold):
        agent = _agent()
        _prepare(agent, _tools())
        assert isinstance(tool_search.catalog_of(agent.tool_executor), ToolCatalog)
        assert tool_search.catalog_of(SimpleNamespace()) is None


@pytest.mark.unit
class TestAgents:
    def test_a_classic_agent_holds_back_past_the_threshold(
        self, agent_base_params, mock_llm_creator, mock_llm_handler_creator, threshold
    ):
        from docsgpt.agents.classic_agent import ClassicAgent

        agent = ClassicAgent(**agent_base_params)
        agent._llm_supports_tools = lambda: True
        tools_dict = _tools()
        agent._prepare_tools(tools_dict)
        assert _names(agent.tools) == [SEARCH_TOOLS]
        assert agent.tools is agent.tool_executor.tool_catalog.sent

    def test_an_agent_can_turn_it_off(self, agent_base_params, mock_llm_creator, mock_llm_handler_creator, threshold):
        from docsgpt.agents.classic_agent import ClassicAgent

        agent = ClassicAgent(**{**agent_base_params, "agent_config": {"tool_search": {"enabled": False}}})
        agent._llm_supports_tools = lambda: True
        agent._prepare_tools(_tools())
        assert len(agent.tools) == 32

    def test_a_research_agent_keeps_its_search_and_think_tools(
        self, agent_base_params, mock_llm_creator, mock_llm_handler_creator, threshold, monkeypatch
    ):
        from docsgpt.agents.research_agent import ResearchAgent

        monkeypatch.setattr("docsgpt.agents.research_agent.add_internal_search_tool", _add_internal)
        agent = ResearchAgent(**agent_base_params, retriever_config={"source": {}, "retriever_name": "classic"})
        agent._llm_supports_tools = lambda: True
        agent.tool_executor.get_tools = Mock(return_value=_tools())
        agent._setup_tools()
        sent = _names(agent.tools)
        assert "search" in sent and "reason" in sent and SEARCH_TOOLS in sent
        assert "create_issue" not in sent

    def test_actions_the_prompt_template_names_stay_listed(
        self, agent_base_params, mock_llm_creator, mock_llm_handler_creator, threshold
    ):
        from docsgpt.agents.classic_agent import ClassicAgent

        rendered = "Check open work with list_issue. <documents>call create_issue to file it</documents>"
        params = {**agent_base_params, "prompt": rendered, "prompt_template": "Check open work with list_issue."}
        agent = ClassicAgent(**params)
        agent._llm_supports_tools = lambda: True
        tools_dict = _tools()
        agent._prepare_tools(tools_dict)
        assert _names(agent.tools) == [SEARCH_TOOLS, "list_issue"]
        assert tools_dict[SEARCH_TOOLS_TOOL_ID]["config"][tool_search.NAMED] == ["list_issue"]

        # A resume is built without the template; the turn's entry still names it.
        resumed = ClassicAgent(**agent_base_params)
        resumed._llm_supports_tools = lambda: True
        resumed._prepare_tools(json.loads(json.dumps(tools_dict)))
        assert _names(resumed.tools) == [SEARCH_TOOLS, "list_issue"]

    def test_a_prompt_names_actions_the_executor_renamed(self, threshold):
        def turn(prompt):
            tools_dict = _tools()
            for tool_id, label in (("wiki-a", "Confluence"), ("wiki-b", "Notion Wiki")):
                tools_dict[tool_id] = {
                    "id": tool_id, "name": "mcp_tool", "display_name": label, "config": {},
                    "actions": [_action("search_pages", f"Search {label} pages.", ["query"])],
                }
            agent = _agent()
            schemas = agent.tool_executor.prepare_tools_for_llm(tools_dict)
            names = {agent.tool_executor._tool_to_name[(tool_id, "search_pages")] for tool_id in ("wiki-a", "wiki-b")}
            return names, set(_names(tool_search.prepare(agent, tools_dict, schemas, prompt=prompt)))

        renamed, sent = turn("Look things up with `search_pages`.")
        assert "search_pages" not in renamed and len(renamed) == 2
        assert renamed <= sent and SEARCH_TOOLS in sent

        # A renamed name the prompt spells out keeps only that one.
        one = sorted(renamed)[0]
        _renamed, sent = turn(f"Use {one} first.")
        assert one in sent and not (renamed - {one}) & sent

    def test_the_code_action_is_declared_only_when_the_manifest_names_it(
        self, agent_base_params, mock_llm_creator, mock_llm_handler_creator, threshold, monkeypatch
    ):
        from docsgpt.agents.classic_agent import ClassicAgent

        monkeypatch.setattr("docsgpt.agents.base.sandbox_configured", lambda: True)
        tools_dict = _tools()
        tools_dict["sandbox"] = {
            "id": "sandbox", "name": "code_executor", "display_name": "Code", "config": {},
            "actions": [_action("run_code", "Run Python in a sandbox.", ["code"])],
        }
        agent = ClassicAgent(**agent_base_params)
        agent._llm_supports_tools = lambda: True
        agent._prepare_tools(tools_dict)
        assert agent.turn_capabilities.sandbox_action == "run_code"
        # A turn with no files never names it.
        assert _names(agent.tools) == [SEARCH_TOOLS]

        agent.attachment_plan = SimpleNamespace(capabilities=agent.turn_capabilities)
        block = {"text": "<attached_files>F1 report.csv</attached_files>"}
        monkeypatch.setattr(
            "docsgpt.agents.attachment_context.render_manifest", lambda plan: block["text"]
        )
        agent._declare_manifest_actions()
        assert _names(agent.tools) == [SEARCH_TOOLS]
        block["text"] += '\nA file can be loaded into run_code by passing its ref in "inputs".'
        agent._declare_manifest_actions()
        assert _names(agent.tools) == [SEARCH_TOOLS, "run_code"]

    def test_a_resumed_turn_keeps_its_paused_call_listed(
        self, agent_base_params, mock_llm_creator, mock_llm_handler_creator, threshold
    ):
        from docsgpt.agents.classic_agent import ClassicAgent

        agent = ClassicAgent(**agent_base_params)
        agent._llm_supports_tools = lambda: True
        tools_dict = _tools()
        agent._turn_called_names = called_in_messages([], [{"llm_name": "delete_branch", "name": "delete_branch"}])
        agent._prepare_tools(tools_dict)
        assert _names(agent.tools) == [SEARCH_TOOLS, "delete_branch"]


@pytest.mark.unit
class TestAgentConfig:
    def test_tool_search_is_validated_on_write_and_read_leniently(self):
        from docsgpt.guardrails.config import AgentConfig, tool_search_of

        config = AgentConfig.model_validate({"tool_search": {"enabled": True, "threshold": 12}})
        assert config.tool_search.threshold == 12
        with pytest.raises(Exception):
            AgentConfig.model_validate({"tool_search": {"threshold": 0}})
        with pytest.raises(Exception):
            AgentConfig.model_validate({"tool_search": {"enabled": "yes"}})
        assert tool_search_of({"tool_search": {"threshold": -1}}) is None
        assert AgentConfig.parse({"tool_search": {"enabled": False}, "bogus": 1}).tool_search.enabled is False

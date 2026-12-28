"""``show_visual``: who gets the tool."""

from __future__ import annotations

import re
from contextlib import nullcontext
from unittest.mock import MagicMock, patch

import pytest

from docsgpt.agents import default_tools
from docsgpt.agents.default_tools import default_tool_id
from docsgpt.agents.tool_executor import ToolExecutor
from docsgpt.agents.tools.code_executor import CodeExecutorTool
from docsgpt.agents.tools.show_visual import CODE_NOTE, DESCRIPTION, SHOW_VISUAL, ShowVisualTool
from docsgpt.agents.tools.tool_action_parser import ToolActionParser
from docsgpt.core.settings import settings
from docsgpt.llm.handlers.base import ToolCall, merge_tool_call
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.users import UsersRepository

TOOL_ID = default_tool_id(SHOW_VISUAL)


@pytest.fixture
def visuals_on(monkeypatch):
    monkeypatch.setattr(settings, "INLINE_VISUALS", "on")


@pytest.fixture
def db(pg_conn, monkeypatch):
    for module in ("docsgpt.agents.tool_executor", "docsgpt.agents.default_tools"):
        monkeypatch.setattr(f"{module}.db_readonly", lambda: nullcontext(pg_conn), raising=False)
    return pg_conn


def _names(executor: ToolExecutor, offers_visuals: bool = True) -> set:
    executor.offers_visuals = offers_visuals
    return executor.get_enabled_tool_names()


@pytest.mark.unit
class TestTool:
    def test_the_title_comes_first_and_a_diagram_has_a_place_of_its_own(self):
        [action] = ShowVisualTool().get_actions_metadata()
        assert action["name"] == SHOW_VISUAL
        assert list(action["parameters"]["properties"]) == ["title", "html", "mermaid"]
        assert action["parameters"]["required"] == ["title"]

    def test_it_says_when_to_draw_a_diagram(self):
        """The prompt leaves its own rule for Mermaid out beside this tool."""
        [rule] = [line for line in DESCRIPTION.splitlines() if "`mermaid`" in line]
        assert "only when the user asks for one or it is clearly the best way to answer" in rule
        assert "valid" in rule

    def test_the_example_calculator_names_what_its_script_reads_and_changes(self):
        """Models copy it; without ids they guessed where the value is, and the sliders did nothing."""
        example = DESCRIPTION.split("A calculator", 1)[1].split("Steps in time", 1)[0]
        parts = re.findall(r"<(?:output|input|b)\b[^>]*>", example)
        assert len(parts) == 3 and all(" id=" in part for part in parts)

    def test_it_asks_for_room_for_a_whole_page(self):
        executor = ToolExecutor(user="alice")
        executor.prepare_tools_for_llm({TOOL_ID: default_tools.synthesize_tool_by_name(SHOW_VISUAL)})
        assert executor.output_tokens == {SHOW_VISUAL: 16_000}

    def _code_description(self, *others: dict) -> str:
        """What the model reads about ``run_code`` next to these tools."""
        code = {"name": "code_executor", "actions": CodeExecutorTool({}).get_actions_metadata()}
        schemas = ToolExecutor(user="alice").prepare_tools_for_llm({"code": code, **dict(enumerate(others))})
        return next(s["function"]["description"] for s in schemas if s["function"]["name"] == "run_code")

    def test_only_beside_it_code_is_told_to_leave_the_drawing_to_it(self):
        [action] = CodeExecutorTool({}).get_actions_metadata()
        visual = default_tools.synthesize_tool_by_name(SHOW_VISUAL)
        assert self._code_description() == action["description"]
        assert self._code_description(visual) == action["description"] + CODE_NOTE

    def test_a_clients_own_tool_of_that_name_does_not_change_what_code_is_told(self):
        [action] = CodeExecutorTool({}).get_actions_metadata()
        clients = {"name": SHOW_VISUAL, "client_side": True, "actions": [{"name": SHOW_VISUAL, "description": "x"}]}
        assert self._code_description(clients) == action["description"]

    def test_a_broken_page_reaches_no_log_when_a_client_has_a_tool_of_that_name(self, caplog):
        clients = {"name": SHOW_VISUAL, "client_side": True, "actions": [{"name": SHOW_VISUAL, "description": "x"}]}
        executor = ToolExecutor(user="alice")
        executor.prepare_tools_for_llm({TOOL_ID: default_tools.synthesize_tool_by_name(SHOW_VISUAL), "1": clients})
        [name] = executor.page_calls
        assert name != SHOW_VISUAL
        call = ToolCall(id="c1", name=name, arguments='{"html": "<p>zq7page', index=0)
        ToolActionParser("OpenAILLM", name_mapping=executor._name_to_tool).parse_args(call)
        merge_tool_call({0: call}, ToolCall(id="c2", name="search", arguments="{}", index=0))
        assert len(caplog.records) == 2 and "zq7page" not in str([record.__dict__ for record in caplog.records])


@pytest.mark.unit
class TestDefaultTool:
    def test_a_chat_that_shows_visuals_gets_it(self, db, visuals_on):
        assert SHOW_VISUAL in _names(ToolExecutor(user="alice"))

    def test_any_other_chat_does_not(self, db, visuals_on):
        assert SHOW_VISUAL not in _names(ToolExecutor(user="alice"), offers_visuals=False)

    def test_an_own_default_list_does_not_leave_it_out(self, db, visuals_on, monkeypatch):
        monkeypatch.setattr(settings, "DEFAULT_CHAT_TOOLS", ["memory"])
        assert _names(ToolExecutor(user="alice")) == {"memory", SHOW_VISUAL}

    def test_an_empty_default_list_leaves_it_out(self, db, visuals_on, monkeypatch):
        monkeypatch.setattr(settings, "DEFAULT_CHAT_TOOLS", [])
        assert _names(ToolExecutor(user="alice")) == set()
        assert SHOW_VISUAL not in {row["name"] for row in default_tools.default_tools_for_management(None)}

    def test_a_person_can_switch_it_off(self, db, visuals_on):
        assert default_tools.is_default_tool_id(TOOL_ID)
        UsersRepository(db).set_default_tool_enabled("alice", SHOW_VISUAL, False)
        assert SHOW_VISUAL not in _names(ToolExecutor(user="alice"))

    def test_a_headless_run_never_gets_it(self, db, visuals_on):
        assert SHOW_VISUAL not in _names(ToolExecutor(user="alice", headless=True))

    @pytest.mark.parametrize("mode, listed", [("on", True), ("no_scripts", True), ("off", False)])
    def test_it_is_on_the_tools_page_and_in_the_agent_picker_unless_visuals_are_off(self, monkeypatch, mode, listed):
        monkeypatch.setattr(settings, "INLINE_VISUALS", mode)
        page = default_tools.default_tools_for_management(None)
        picker = default_tools.builtin_agent_tools_for_management()
        assert (SHOW_VISUAL in {row["name"] for row in page}) is listed
        assert (SHOW_VISUAL in {row["name"] for row in picker}) is listed


@pytest.mark.unit
class TestAgents:
    def _agent(self, db, tools: list) -> ToolExecutor:
        AgentsRepository(db).create(user_id="alice", name="a", status="active", key="key-1", tools=tools)
        return ToolExecutor(user_api_key="key-1", user="alice")

    def test_an_agent_has_it_only_when_its_owner_ticked_it(self, db, visuals_on):
        assert _names(self._agent(db, [])) == set()

    def test_a_ticked_agent_shows_visuals_where_the_client_does(self, db, visuals_on):
        executor = self._agent(db, [TOOL_ID])
        assert _names(executor) == {SHOW_VISUAL}
        assert _names(executor, offers_visuals=False) == set()

    def test_a_workflow_step_never_gets_it(self, db, visuals_on):
        executor = ToolExecutor(user="alice")
        executor.allowed_tool_ids = [TOOL_ID]
        assert executor.get_enabled_tool_names() == set()


@pytest.mark.unit
def test_tool_search_never_hides_or_counts_it():
    from docsgpt.agents.tool_search import CORE_TOOL_IDS

    assert TOOL_ID in CORE_TOOL_IDS


def _processor(data: dict, **agent_config):
    from docsgpt.api.answer.services.stream_processor import StreamProcessor

    processor = StreamProcessor(data, {"sub": "alice"})
    processor.agent_config = {"agent_type": "classic", "prompt_id": "custom", "user_api_key": None, **agent_config}
    return processor


def _agents_executor(processor) -> ToolExecutor:
    """The executor of the agent ``processor`` creates."""
    module = "docsgpt.api.answer.services.stream_processor"
    processor._get_prompt_content = MagicMock(return_value="prompt")
    processor.model_id = "m1"
    processor.prompt_renderer = MagicMock()
    create = MagicMock(return_value=MagicMock())
    with (
        patch(f"{module}.get_provider_from_model_id", return_value="openai"),
        patch(f"{module}.get_api_key_for_provider", return_value="key"),
        patch("docsgpt.llm.llm_creator.LLMCreator.create_llm", return_value=MagicMock()),
        patch("docsgpt.llm.handlers.handler_creator.LLMHandlerCreator.create_handler", return_value=MagicMock()),
        patch("docsgpt.agents.agent_creator.AgentCreator.create_agent", create),
        patch(f"{module}.StreamProcessor._enabled_tool_names", return_value=set()),
    ):
        processor.create_agent()
    return create.call_args.kwargs["tool_executor"]


@pytest.mark.unit
class TestTurn:
    CLIENT = {"capabilities": ["forms", "visuals"]}

    @pytest.mark.parametrize("data, agent_config, offered", [
        (CLIENT, {}, True),
        (CLIENT, {"agent_type": "agentic"}, True),
        ({"capabilities": ["forms"]}, {}, False),
        ({}, {}, False),
        (CLIENT, {"agent_type": "research"}, False),
        (CLIENT, {"agent_type": "workflow"}, False),
        (CLIENT, {"json_schema": {"type": "object"}}, False),
        (CLIENT, {"json_object": True}, False),
        ({**CLIENT, "share_link_id": "11111111-1111-1111-1111-111111111111"}, {}, False),
    ])
    def test_the_agent_and_its_prompts_tool_list_agree(self, visuals_on, data, agent_config, offered):
        processor = _processor(data, **agent_config)
        assert _agents_executor(processor).offers_visuals is offered
        assert processor._run_tool_executor().offers_visuals is offered

    def test_off_is_off_for_every_client(self, monkeypatch):
        monkeypatch.setattr(settings, "INLINE_VISUALS", "off")
        assert _agents_executor(_processor(self.CLIENT)).offers_visuals is False

    def test_a_client_without_visuals_does_not_make_the_server_look(self, monkeypatch):
        monkeypatch.setattr("docsgpt.visuals.mode.current", MagicMock(side_effect=AssertionError("read")))
        assert _agents_executor(_processor({"capabilities": ["forms"]})).offers_visuals is False

"""``Tool.output_tokens``: a tool with long arguments gets a longer answer from the model it is offered to."""

import sys
import types
from unittest.mock import MagicMock

import pytest

from docsgpt.agents.classic_agent import ClassicAgent
from docsgpt.agents.tools.base import Tool
from docsgpt.core.model_settings import ModelCapabilities
from docsgpt.llm.anthropic import DEFAULT_MAX_TOKENS, AnthropicLLM
from docsgpt.llm.google_ai import GoogleLLM
from docsgpt.llm.openai import OpenAILLM

from tests.llm.handlers.test_cut_off_tool_calls import _anthropic_events, _openai_chat_events, _script
from tests.llm.handlers.test_finalize_message_role import _drain

WANTED = 16000
WRITE = ("c1", "write_page", '{"page": "<p/>"}')


class PageWriter(Tool):
    """A tool whose one argument is a whole page."""

    output_tokens = WANTED

    def execute_action(self, action_name, **kwargs):
        return "written"

    def get_actions_metadata(self):
        return []

    def get_config_requirements(self):
        return {}


def _tool(name, action):
    parameters = {"type": "object", "properties": {}}
    return {"id": name, "name": name, "actions": [{"name": action, "active": True, "parameters": parameters}]}


PAGE_WRITER = {"t1": _tool("page_writer", "write_page")}
CLOCK = {"t2": _tool("think", "reason")}


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    module = types.ModuleType("docsgpt.agents.tools.page_writer")
    PageWriter.__module__ = module.__name__
    module.PageWriter = PageWriter
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr("docsgpt.core.settings.settings.LLM_CACHE_ENABLED", False)
    monkeypatch.setattr("docsgpt.core.model_utils.get_token_limit", lambda *a, **k: 200_000)


def _run(agent_base_params, llm, tools_dict, **params):
    """One turn: the model calls ``write_page``, then answers."""
    agent = ClassicAgent(**{**agent_base_params, "llm_name": llm.provider_name, **params}, llm=llm)
    agent.tool_executor.check_pause = lambda *a: None

    def execute(tools, call):
        yield from ()
        return "written", call.id

    agent._execute_tool_action = execute
    agent._prepare_tools(tools_dict)
    messages = [{"role": "user", "content": "Write it"}]
    first = agent._llm_gen(messages)
    _drain(agent.llm_handler.handle_streaming(agent, first, tools_dict, messages))


def _claude(sent, cap=None):
    capabilities = ModelCapabilities(supports_tools=True, max_output_tokens=cap)
    llm = AnthropicLLM(api_key="key", model_id="m", capabilities=capabilities)
    llm.anthropic = MagicMock()
    rounds = [("", [WRITE], "tool_calls"), ("Done.", [], "stop")]
    llm.anthropic.messages.create = _script(rounds, _anthropic_events, sent)
    return llm


@pytest.mark.unit
class TestClaude:
    def _limits(self, agent_base_params, tools_dict, cap=None, **params):
        sent = []
        _run(agent_base_params, _claude(sent, cap), tools_dict, **params)
        assert len(sent) == 2
        return [request["max_tokens"] for request in sent]

    def test_every_round_that_offers_the_tool_has_the_room(self, agent_base_params):
        assert self._limits(agent_base_params, {**PAGE_WRITER, **CLOCK}) == [WANTED, WANTED]

    def test_other_tools_keep_the_default(self, agent_base_params):
        assert self._limits(agent_base_params, dict(CLOCK)) == [DEFAULT_MAX_TOKENS] * 2

    def test_the_models_own_limit_bounds_it(self, agent_base_params):
        assert self._limits(agent_base_params, dict(PAGE_WRITER), cap=6000) == [6000, 6000]

    @pytest.mark.parametrize("name", ["max_tokens", "max_completion_tokens"])
    def test_a_limit_the_caller_set_is_not_raised(self, agent_base_params, name):
        limits = self._limits(agent_base_params, dict(PAGE_WRITER), llm_params={name: 500})
        assert limits == [500, DEFAULT_MAX_TOKENS]

    def test_an_answer_without_tools_keeps_the_default(self, agent_base_params, monkeypatch):
        monkeypatch.setattr("docsgpt.core.settings.settings.MAX_TOOL_ITERATIONS", 1)
        assert self._limits(agent_base_params, dict(PAGE_WRITER)) == [WANTED, DEFAULT_MAX_TOKENS]

    def test_a_model_without_tool_calling_keeps_the_default(self, agent_base_params):
        sent = []
        llm = _claude(sent)
        llm.capabilities = ModelCapabilities(supports_tools=False)
        _run(agent_base_params, llm, dict(PAGE_WRITER))
        assert sent[0]["max_tokens"] == DEFAULT_MAX_TOKENS


@pytest.mark.unit
def test_a_claude_fallback_gets_the_room_too(agent_base_params):
    sent = []
    primary = OpenAILLM(api_key="sk-test", model_id="m")
    primary.client = MagicMock()
    primary.client.chat.completions.create = MagicMock(side_effect=RuntimeError("provider down"))
    primary._fallback_llm = _claude(sent)

    _run(agent_base_params, primary, dict(PAGE_WRITER))

    assert [request["max_tokens"] for request in sent] == [WANTED, WANTED]


@pytest.mark.unit
def test_openai_is_sent_no_limit_as_before(agent_base_params):
    """It applies no default limit, so the model's own maximum already holds."""
    sent = []
    llm = OpenAILLM(api_key="sk-test", model_id="m")
    llm.client = MagicMock()
    rounds = [("", [WRITE], "tool_calls"), ("Done.", [], "stop")]
    llm.client.chat.completions.create = _script(rounds, _openai_chat_events, sent)

    _run(agent_base_params, llm, dict(PAGE_WRITER))

    assert len(sent) == 2
    assert not any(key.startswith(("max_", "_output")) for request in sent for key in request)


@pytest.mark.unit
@pytest.mark.parametrize("cap", [None, 8000])
def test_google_is_sent_only_the_models_cap(agent_base_params, cap):
    capabilities = ModelCapabilities(supports_tools=True, max_output_tokens=cap)
    llm = GoogleLLM(api_key="key", model_id="m", capabilities=capabilities)
    llm.client = MagicMock()
    llm.client.models.generate_content_stream = MagicMock(return_value=iter([]))

    _run(agent_base_params, llm, dict(PAGE_WRITER))

    config = llm.client.models.generate_content_stream.call_args.kwargs["config"]
    assert config.max_output_tokens == cap


@pytest.mark.unit
def test_a_client_tool_that_shares_a_tools_name_asks_for_nothing(agent_base_params):
    client_tool = {**PAGE_WRITER["t1"], "client_side": True}
    sent = []
    _run(agent_base_params, _claude(sent), {"t1": client_tool})
    assert sent[0]["max_tokens"] == DEFAULT_MAX_TOKENS

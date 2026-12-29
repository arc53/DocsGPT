"""The client hears of a call with long arguments when the model begins it, not when it is written."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx2
import pytest

from docsgpt.core.model_settings import ModelCapabilities
from docsgpt.llm.handlers.base import LLMResponse, ToolCall
from docsgpt.llm.handlers.handler_creator import LLMHandlerCreator

from tests.llm.handlers.test_agent_loop_limits import _agent
from tests.llm.handlers.test_cut_off_tool_calls import (
    PROVIDERS,
    SEARCH,
    TOOLS,
    TOOLS_DICT,
    _anthropic,
    _anthropic_events,
    _openai,
)
from tests.llm.handlers.test_finalize_message_role import _drain, _ScriptHandler

DRAW = ("c2", "draw", '{"page": "<svg/>"}')
STARTED = {"type": "tool_call_started", "data": {"tool_name": "draw_tool", "action_name": "draw"}}


@pytest.fixture(autouse=True)
def _no_cache(monkeypatch):
    monkeypatch.setattr("docsgpt.core.settings.settings.LLM_CACHE_ENABLED", False)


def _stream(llm, announced):
    """The handler's events for one question to ``llm``, whose agent announces the calls in ``announced``."""
    agent, _ = _agent(llm, tools_dict=TOOLS_DICT)
    agent.tools = TOOLS
    agent.tool_executor.announced_tools = llm._announced_tools = announced
    messages = [{"role": "user", "content": "Show the fees"}]
    first = llm.gen_stream(model="m", messages=messages, tools=TOOLS)
    return LLMHandlerCreator.create_handler(llm.provider_name).handle_streaming(agent, first, TOOLS_DICT, messages)


def _started(events):
    return [event for event in events if isinstance(event, dict) and event.get("type") == "tool_call_started"]


@pytest.mark.unit
@pytest.mark.parametrize("build", PROVIDERS)
class TestEveryProvider:
    def test_each_announced_call_starts_once(self, build):
        rounds = [("Look. ", [SEARCH, DRAW, ("c3", *DRAW[1:])], "tool_calls"), ("Done.", [], "stop")]
        events, _ = _drain(_stream(build(rounds, []), {"draw": "draw_tool"}))
        assert _started(events) == [STARTED, STARTED]

    def test_nothing_is_sent_for_other_tools(self, build):
        rounds = [("Look. ", [SEARCH, DRAW], "tool_calls"), ("Done.", [], "stop")]
        events, _ = _drain(_stream(build(rounds, []), {}))
        assert _started(events) == []


def _chunks_of(kind):
    """An LLM and the live chunks of one round with a ``draw`` call, noting when its arguments are read."""
    read = []

    def noted(events, arguments):
        for event in events:
            if arguments(event):
                read.append(event)
            yield event

    llm = kind([], [])
    if kind is _anthropic:
        events = noted(_anthropic_events("", [DRAW], "tool_calls"), lambda e: e.type == "content_block_delta")
        llm.anthropic.messages.create = lambda **_: events
    else:
        from tests.llm.handlers.test_cut_off_tool_calls import _openai_chat_events, _responses_events

        if llm.capabilities.api_flavor == "responses":
            events = noted(_responses_events("", [DRAW], "tool_calls"), lambda e: "arguments" in e.type)
            llm.client.responses.create = lambda **_: events
        else:
            events = noted(
                _openai_chat_events("", [DRAW], "tool_calls"),
                lambda e: any(call.function.arguments for call in e.choices[0].delta.tool_calls or []),
            )
            llm.client.chat.completions.create = lambda **_: events
    return llm, read


@pytest.mark.unit
@pytest.mark.parametrize(
    "build", [_openai(), _openai(flavor="responses"), _anthropic], ids=["openai-chat", "openai-responses", "anthropic"]
)
def test_it_comes_before_the_arguments(build):
    llm, read = _chunks_of(build)
    assert next(_stream(llm, {"draw": "draw_tool"})) == STARTED
    assert read == []


@pytest.mark.unit
def test_a_provider_that_sends_calls_whole_starts_them_too():
    class _Whole(_ScriptHandler):
        def parse_response(self, response):
            call = ToolCall(id="c2", name="draw", arguments={"page": "<svg/>"})
            return LLMResponse(content="", tool_calls=[call], finish_reason="tool_calls", raw_response=None)

    llm = MagicMock(provider_name="google", _last_finish_reason=None)
    llm.gen_stream.return_value = iter(["Done."])
    agent, _ = _agent(llm, tools_dict=TOOLS_DICT)
    agent.tool_executor.announced_tools = {"draw": "draw_tool"}
    events, _ = _drain(_Whole().handle_streaming(agent, iter([SimpleNamespace()]), TOOLS_DICT, []))
    assert _started(events) == [STARTED]


@pytest.mark.unit
class TestAConnectionLostAfterIt:
    def _lost(self):
        yield from list(_anthropic_events("", [DRAW], "tool_calls"))[:1]
        raise httpx2.RemoteProtocolError("reset")

    def test_the_request_is_sent_again_and_the_call_starts_once(self):
        rounds = [("", [DRAW], "tool_calls"), ("Done.", [], "stop")]
        llm = _anthropic(rounds, [])
        again = llm.anthropic.messages.create
        llm.anthropic.messages.create = lambda **kwargs: (
            setattr(llm.anthropic.messages, "create", again) or self._lost()
        )
        events, _ = _drain(_stream(llm, {"draw": "draw_tool"}))
        assert _started(events) == [STARTED] and events[-1] == "Done."

    def test_the_fallback_tells_of_its_calls_too(self, monkeypatch):
        primary = _anthropic([], [])
        primary.anthropic.messages.create = MagicMock(side_effect=ValueError("down"))
        fallback = _anthropic([("", [SEARCH, DRAW], "tool_calls")], [])
        fallback.capabilities = ModelCapabilities(supports_tools=True)
        primary._fallback_llm = fallback
        events = _stream(primary, {"draw": "draw_tool"})
        assert next(events) == STARTED


def test_the_executor_names_the_tools_that_want_it():
    from docsgpt.agents.default_tools import default_tool_id, resolve_tool_by_id
    from docsgpt.agents.tool_executor import ToolExecutor

    executor = ToolExecutor(user="u")
    ids = [default_tool_id("show_visual"), default_tool_id("read_webpage")]
    executor.prepare_tools_for_llm({tool_id: resolve_tool_by_id(tool_id, "u") for tool_id in ids})
    assert executor.announced_tools == {"show_visual": "show_visual"}

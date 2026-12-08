"""Tool-call loop detection and the configurable tool iteration limit (#3397)."""

import logging

import pytest

from pydantic import ValidationError

from docsgpt.core.settings import settings
from docsgpt.core.settings.agents import AgentSettings
from docsgpt.llm.handlers.base import (
    _FINALIZE_INSTRUCTION,
    _LOOP_STOP_INSTRUCTION,
    _LOOP_WARNING,
    MAX_TOOL_ITERATIONS,
    LLMResponse,
    ToolCall,
)

from tests.llm.handlers.test_finalize_message_role import (
    _drain,
    _fake_agent,
    _FakeLLM,
    _ScriptHandler,
    _stop_response,
)

LOOP_WARNING = _LOOP_WARNING


def _call(name="search", args=None, call_id="c1"):
    return LLMResponse(
        content="",
        tool_calls=[ToolCall(id=call_id, name=name, arguments=args if args is not None else {"q": "x"}, index=None)],
        finish_reason="tool_calls",
        raw_response=None,
    )


_DONE = LLMResponse(content="done", tool_calls=[], finish_reason="stop", raw_response=None)


class _ScriptedLLM(_FakeLLM):
    """Each call with tools returns the next scripted round; a call without tools, or past the script, answers."""

    def __init__(self, rounds):
        super().__init__()
        self._rounds = list(rounds)

    def gen_stream(self, model, messages, tools=None, **kwargs):
        self.gen_stream_tools_seen.append(tools)
        self.gen_stream_messages_seen.append(list(messages))
        if tools is not None and self._rounds:
            return iter([self._rounds.pop(0)])
        return iter(["final answer", _stop_response()])

    def gen(self, model, messages, tools=None, **kwargs):
        self.gen_tools_seen.append(tools)
        self.gen_messages_seen.append(list(messages))
        if tools is not None and self._rounds:
            return self._rounds.pop(0)
        return _DONE


class _CountingHandler(_ScriptHandler):
    """Notes the rounds whose tools ran and the events of rounds skipped as a loop."""

    def __init__(self):
        super().__init__()
        self.rounds_run = 0
        self.skipped = []

    def handle_tool_calls(self, *args, **kwargs):
        self.rounds_run += 1
        return (yield from super().handle_tool_calls(*args, **kwargs))

    def _skip_looping_calls(self, *args, **kwargs):
        events, result = _drain(super()._skip_looping_calls(*args, **kwargs))
        self.skipped.extend(events)
        yield from events
        return result


def _run(rounds, streaming=True, handler=None):
    """Drive one turn whose model makes ``rounds`` of tool calls while tools are offered."""
    llm = _ScriptedLLM(rounds[1:])
    agent = _fake_agent(llm)
    agent.tools = [{"type": "function"}]
    messages = [{"role": "system", "content": "p"}, {"role": "user", "content": "q"}]
    handler = handler or _ScriptHandler()
    if not streaming:
        _, answer = _drain(handler.handle_non_streaming(agent, rounds[0], {}, messages))
        return llm, llm.gen_tools_seen, llm.gen_messages_seen, answer
    events, _ = _drain(handler.handle_streaming(agent, iter([rounds[0]]), {}, messages))
    answer = "".join(e for e in events if isinstance(e, str))
    return llm, llm.gen_stream_tools_seen, llm.gen_stream_messages_seen, answer


def _warned(sent):
    return [m for m in sent if m.get("role") == "user" and LOOP_WARNING in str(m.get("content"))]


STREAMING = [pytest.param(True, id="streaming"), pytest.param(False, id="non-streaming")]


@pytest.mark.parametrize("streaming", STREAMING)
class TestToolLoopDetection:
    def test_identical_calls_warn_then_end_tool_phase(self, streaming, caplog):
        """The same call with the same arguments: warned once with tools still on, then wrapped up without tools."""
        with caplog.at_level(logging.WARNING):
            _, tools_seen, messages_seen, answer = _run([_call()] * 12, streaming)

        assert answer in ("final answer", "done")
        # Round 3 repeats -> warning sent with tools; round 4 repeats -> finalize without tools.
        assert len(tools_seen) == 4
        assert tools_seen[-1] is None
        assert all(t is not None for t in tools_seen[:-1])
        assert [bool(_warned(m)) for m in messages_seen] == [False, False, True, True]
        assert messages_seen[-1][-1] == {"role": "user", "content": _LOOP_STOP_INSTRUCTION}
        assert not any(_FINALIZE_INSTRUCTION in str(m.get("content")) for m in messages_seen[-1])
        loop_logs = [r.getMessage() for r in caplog.records if "loop detected" in r.getMessage()]
        assert len(loop_logs) == 2
        assert "search" in loop_logs[0]

    def test_loop_stop_round_is_skipped_not_run(self, streaming):
        """The repeated calls of the round that ends the loop are answered as skipped, not run a fourth time."""
        handler = _CountingHandler()
        _run([_call()] * 12, streaming, handler)
        assert handler.rounds_run == 3
        assert [e["data"]["status"] for e in handler.skipped] == ["skipped"]
        assert handler.skipped[0]["data"]["action_name"] == "search"

    def test_nameless_call_next_to_named_one(self, streaming):
        """A round with a call missing its name does not break the detector."""
        nameless = LLMResponse(
            content="",
            tool_calls=[
                ToolCall(id="c1", name="search", arguments={"q": "x"}, index=None),
                ToolCall(id="c2", name=None, arguments={}, index=None),
            ],
            finish_reason="tool_calls",
            raw_response=None,
        )
        _, tools_seen, _, answer = _run([nameless] * 12, streaming)
        assert answer in ("final answer", "done")
        assert tools_seen[-1] is None

    def test_model_that_changes_course_after_warning_keeps_tools(self, streaming):
        """A model that heeds the warning carries on with tools and is not cut off."""
        rounds = [_call()] * 3 + [_call(args={"q": str(i)}) for i in range(4)]
        _, tools_seen, messages_seen, _ = _run(rounds, streaming)
        assert len(tools_seen) == 7
        assert all(t is not None for t in tools_seen[:-1])
        assert tools_seen[-1] is not None
        assert not any(_FINALIZE_INSTRUCTION in str(m) for m in messages_seen[-1])

    def test_different_arguments_are_not_a_loop(self, streaming):
        """The same tool with new arguments each round is never flagged."""
        rounds = [_call(args={"q": str(i)}) for i in range(8)]
        _, tools_seen, messages_seen, _ = _run(rounds, streaming)
        assert not any(_warned(m) for m in messages_seen)
        assert len(tools_seen) == 8
        assert all(t is not None for t in tools_seen)

    def test_argument_key_order_does_not_hide_a_loop(self, streaming):
        """Arguments equal as JSON (keys reordered, or sent as a string) count as the same call."""
        rounds = [
            _call(args={"q": "x", "n": 1}),
            _call(args={"n": 1, "q": "x"}),
            _call(args='{"q": "x", "n": 1}'),
            _call(args={"q": "x", "n": 1}),
        ]
        _, tools_seen, _, _ = _run(rounds, streaming)
        assert tools_seen[-1] is None
        assert len(tools_seen) == 4

    def test_short_cycle_is_detected(self, streaming):
        """A, B, A, B, ...: warned after three cycles, wrapped up on the next round."""
        a, b = _call(args={"q": "a"}), _call(args={"q": "b"})
        _, tools_seen, messages_seen, _ = _run([a, b] * 8, streaming)
        assert len(tools_seen) == 7
        assert tools_seen[-1] is None
        assert [bool(_warned(m)) for m in messages_seen].index(True) == 5


class TestConfigurableLimit:
    def test_setting_default_is_25(self):
        """The default keeps today's cap."""
        assert AgentSettings.model_fields["MAX_TOOL_ITERATIONS"].default == MAX_TOOL_ITERATIONS == 25

    @pytest.mark.parametrize("value", [0, 201])
    def test_setting_is_bounded(self, value):
        """The streaming loop recurses once per round, so the cap stays well below the recursion limit."""
        with pytest.raises(ValidationError):
            AgentSettings(MAX_TOOL_ITERATIONS=value)

    @pytest.mark.parametrize("streaming", STREAMING)
    @pytest.mark.parametrize("limit", [pytest.param(3, id="lower"), pytest.param(30, id="higher")])
    def test_limit_from_settings_ends_tool_phase(self, monkeypatch, streaming, limit):
        """The configured cap, lower or higher than the default, decides when tools are closed."""
        monkeypatch.setattr(settings, "MAX_TOOL_ITERATIONS", limit)
        rounds = [_call(args={"q": str(i)}) for i in range(40)]
        _, tools_seen, _, _ = _run(rounds, streaming)
        assert len(tools_seen) == limit
        assert tools_seen[-1] is None
        assert all(t is not None for t in tools_seen[:-1])

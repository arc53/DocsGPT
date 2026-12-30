"""The agent tool loop's limits: per-agent round cap, turn deadline, repeated calls and content refusals."""

from collections.abc import Iterator
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from docsgpt.agents.tool_executor import SEARCH_LIMIT_RESULT, take_search_call
from docsgpt.core.settings import settings
from docsgpt.core.settings.agents import AgentSettings
from docsgpt.guardrails.config import (
    AgentConfig,
    max_search_calls_of,
    max_tool_rounds_of,
    search_model_of,
    turn_deadline_seconds_of,
)
from docsgpt.llm.handlers import base as handler_base
from docsgpt.llm.handlers.base import (
    _CONTENT_FILTER_NOTE,
    _CONTEXT_LIMIT_NOTE,
    _DEADLINE_NOTE,
    _DUPLICATE_CALL_NOTE,
    _FINALIZE_INSTRUCTION,
    _LOOP_STOP_INSTRUCTION,
    _LOOP_WARNING,
    _SEARCH_LIMIT_NOTE,
    _SEARCH_LIMIT_RESULT,
    _WITHHELD_RESULT,
    LLMResponse,
    ToolCall,
)

from tests.llm.handlers.test_finalize_message_role import _drain, _ScriptHandler, _stop_response

STREAMING = [pytest.param(True, id="streaming"), pytest.param(False, id="non-streaming")]


class _Refused(Exception):
    """A provider's content refusal, as the OpenAI SDK raises it (``code: content_filter``)."""

    code = "content_filter"


def _round(*calls) -> LLMResponse:
    """One model response calling ``calls``: ``(name, args)`` or ``(name, args, id)``."""
    return LLMResponse(
        content="",
        tool_calls=[
            ToolCall(id=c[2] if len(c) > 2 else f"c{i}", name=c[0], arguments=c[1], index=None)
            for i, c in enumerate(calls)
        ],
        finish_reason="tool_calls",
        raw_response=None,
    )


def _answer(text="final answer") -> LLMResponse:
    return LLMResponse(content=text, tool_calls=[], finish_reason="stop", raw_response=None)


def _raising(exc):
    """A provider stream that fails on its first chunk."""
    raise exc
    yield  # pragma: no cover - makes this a generator


def _calls_tools(step) -> bool:
    chunks = step if isinstance(step, list) else [step]
    return any(isinstance(c, LLMResponse) and c.tool_calls for c in chunks)


class _SeqLLM:
    """Answers each call with the next scripted step; past the script, a plain answer.

    A step is a list of stream chunks (streaming) or an ``LLMResponse``
    (non-streaming); an exception instance is raised by that call.
    """

    def __init__(self, steps):
        self.model_id = "test-model"
        self._responding_provider = None
        self._fallback_llm = None
        self._stream_reached_finish = False
        self.steps = list(steps)
        self.tools_seen = []
        self.messages_seen = []

    def _next(self, messages, tools):
        self.tools_seen.append(tools)
        self.messages_seen.append([dict(m) for m in messages])
        if not self.steps or (tools is None and _calls_tools(self.steps[0])):
            # A call without tools cannot get tool calls back.
            return None
        return self.steps.pop(0)

    def gen_stream(self, model, messages, tools=None, **kwargs):
        step = self._next(messages, tools)
        if step is None:
            return iter(["final answer", _stop_response()])
        if isinstance(step, Exception):
            return _raising(step)
        return iter(step)

    def gen(self, model, messages, tools=None, **kwargs):
        step = self._next(messages, tools)
        if step is None:
            return _answer()
        if isinstance(step, Exception):
            raise step
        return step


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _agent(llm, *, tools_dict=None, on_call=None, status="completed", result_of=None, **attrs):
    """A fake agent whose tools return ``ran <name> <args>`` and record the call like the executor does."""
    executed = []
    executor = SimpleNamespace(
        check_pause=lambda tools_dict, call, llm_class: None,
        tool_calls=[],
        _name_to_tool={name: (tool_id, name) for tool_id, entry in (tools_dict or {}).items()
                       for name in entry.get("actions", [])},
    )

    def _execute_tool_action(tools_dict, call):
        if False:  # pragma: no cover - makes this a generator
            yield None
        executed.append((call.name, call.arguments))
        if on_call:
            on_call(call)
        result = result_of(call) if result_of else f"ran {call.name} {call.arguments}"
        tool_id = executor._name_to_tool.get(call.name, ("?",))[0]
        executor.tool_calls.append(
            {
                "call_id": call.id,
                "tool_name": (tools_dict or {}).get(tool_id, {}).get("name", "unknown"),
                "action_name": call.name,
                "result": result,
                "status": status,
            }
        )
        return result, call.id

    agent = SimpleNamespace(
        llm=llm,
        model_id="test-model",
        tools=[{"type": "function"}],
        tool_executor=executor,
        _execute_tool_action=_execute_tool_action,
        **attrs,
    )
    return agent, executed


def _run(llm, agent, first, streaming, tools_dict=None, handler=None):
    """Drive one turn from the model's first response ``first``; returns (events, answer)."""
    messages = [{"role": "system", "content": "p"}, {"role": "user", "content": "q"}]
    handler = handler or _ScriptHandler()
    if streaming:
        events, _ = _drain(handler.handle_streaming(agent, iter([first]), tools_dict or {}, messages))
        return events, "".join(e for e in events if isinstance(e, str))
    events, answer = _drain(handler.handle_non_streaming(agent, first, tools_dict or {}, messages))
    return events, answer


def _rounds(n, name="search"):
    """``n`` rounds of one call each, with new arguments every round (never a loop)."""
    return [_round((name, {"q": str(i)})) for i in range(n)]


def _script(rounds, streaming):
    return [[r] for r in rounds] if streaming else list(rounds)


INTERNAL = {"internal": {"name": "internal_search", "actions": ["search", "read_document"]}}
MEMORY = {"memory": {"name": "memory", "actions": ["view"]}}


@pytest.mark.unit
class TestConfig:
    def test_defaults_are_unset(self):
        config = AgentConfig()
        assert config.max_tool_rounds is None
        assert config.turn_deadline_seconds is None

    def test_values_round_trip(self):
        config = AgentConfig.model_validate({"max_tool_rounds": 4, "turn_deadline_seconds": 0})
        assert config.max_tool_rounds == 4
        assert config.turn_deadline_seconds == 0

    @pytest.mark.parametrize(
        "raw",
        [
            {"max_tool_rounds": 0},
            {"max_tool_rounds": 201},
            {"max_tool_rounds": "4"},
            {"max_tool_rounds": True},
            {"turn_deadline_seconds": -1},
            {"turn_deadline_seconds": 86_401},
            {"turn_deadline_seconds": 1.5},
            {"max_search_calls": -1},
            {"max_search_calls": 1001},
        ],
    )
    def test_out_of_bounds_is_refused_on_write(self, raw):
        with pytest.raises(ValidationError):
            AgentConfig.model_validate(raw)

    def test_lenient_readers(self):
        assert max_tool_rounds_of({"max_tool_rounds": 7}) == 7
        assert max_tool_rounds_of({"max_tool_rounds": 0}) is None
        assert max_tool_rounds_of({"max_tool_rounds": "x"}) is None
        assert max_tool_rounds_of(None) is None
        assert turn_deadline_seconds_of({"turn_deadline_seconds": 90}) == 90
        assert turn_deadline_seconds_of({"turn_deadline_seconds": 0}) == 0
        assert turn_deadline_seconds_of({"turn_deadline_seconds": -5}) is None
        assert turn_deadline_seconds_of({}) is None
        assert max_search_calls_of({"max_search_calls": 0}) == 0
        assert max_search_calls_of({"max_search_calls": 8}) == 8
        assert max_search_calls_of({"max_search_calls": "8"}) is None

    def test_parse_salvages_them_next_to_a_bad_block(self):
        parsed = AgentConfig.parse({"max_tool_rounds": 5, "turn_deadline_seconds": 60, "bogus": 1})
        assert parsed.max_tool_rounds == 5
        assert parsed.turn_deadline_seconds == 60

    def test_the_agent_api_accepts_them(self):
        from docsgpt.api.user.agents.routes import normalize_agent_config

        normalized = normalize_agent_config({"max_tool_rounds": 6, "turn_deadline_seconds": 120})
        assert normalized["max_tool_rounds"] == 6
        assert normalized["turn_deadline_seconds"] == 120
        with pytest.raises(ValueError, match="max_tool_rounds"):
            normalize_agent_config({"max_tool_rounds": 500})

    def test_the_agent_reads_them(self, agent_base_params, mock_llm_creator, mock_llm_handler_creator):
        from docsgpt.agents.classic_agent import ClassicAgent

        agent = ClassicAgent(
            **agent_base_params,
            agent_config={"max_tool_rounds": 3, "turn_deadline_seconds": 30, "max_search_calls": 5},
        )
        assert agent.max_tool_rounds == 3
        assert agent.turn_deadline_seconds == 30
        assert agent.max_search_calls == 5
        bare = ClassicAgent(**agent_base_params)
        assert bare.max_tool_rounds is None
        assert bare.turn_deadline_seconds is None
        assert bare.max_search_calls is None

    def test_the_search_model(self):
        assert AgentConfig().search_model is None
        assert AgentConfig.model_validate({"search_model": " fast "}).search_model == "fast"
        assert AgentConfig.model_validate({"search_model": " "}).search_model is None
        for bad in ("x" * 201, 5):
            with pytest.raises(ValidationError):
                AgentConfig.model_validate({"search_model": bad})
            assert search_model_of({"search_model": bad}) is None
        assert search_model_of({"search_model": "fast", "bogus": 1}) == "fast"
        assert search_model_of(None) is None
        assert AgentConfig.parse({"search_model": "fast", "bogus": 1}).search_model == "fast"

    def test_settings_defaults(self):
        fields = AgentSettings.model_fields
        assert fields["SEARCH_MODEL_TIMEOUT_SECONDS"].default == 15
        assert fields["AGENT_TURN_DEADLINE_SECONDS"].default == 0
        assert fields["INTERNAL_SEARCH_TIMEOUT_SECONDS"].default == 60
        assert fields["INTERNAL_SEARCH_MAX_CALLS"].default == 20
        with pytest.raises(ValidationError):
            AgentSettings(AGENT_TURN_DEADLINE_SECONDS=-1)
        with pytest.raises(ValidationError):
            AgentSettings(INTERNAL_SEARCH_TIMEOUT_SECONDS=-1)


@pytest.mark.unit
@pytest.mark.parametrize("streaming", STREAMING)
class TestRoundCap:
    def test_agent_cap_wins_over_the_setting(self, monkeypatch, streaming):
        monkeypatch.setattr(settings, "MAX_TOOL_ITERATIONS", 25)
        rounds = _rounds(40)
        llm = _SeqLLM(_script(rounds[1:], streaming))
        agent, executed = _agent(llm, max_tool_rounds=3)

        _, answer = _run(llm, agent, rounds[0], streaming)

        assert answer == "final answer"
        assert len(executed) == 3
        assert len(llm.tools_seen) == 3
        assert llm.tools_seen[-1] is None
        assert all(t is not None for t in llm.tools_seen[:-1])
        assert llm.messages_seen[-1][-1] == {"role": "user", "content": _FINALIZE_INSTRUCTION}

    @pytest.mark.parametrize("attrs, calls", [
        ({"documents_scouted": True, "only_searches": True}, 1),
        ({"documents_scouted": True, "only_searches": True, "max_tool_rounds": 3}, 3),
        ({"documents_scouted": True, "only_searches": False}, 4),
        ({"documents_scouted": False, "only_searches": True}, 4),
    ])
    def test_one_round_of_searching_after_the_search_model(self, monkeypatch, streaming, attrs, calls):
        monkeypatch.setattr(settings, "MAX_TOOL_ITERATIONS", 4)
        rounds = _rounds(40)
        llm = _SeqLLM(_script(rounds[1:], streaming))
        agent, executed = _agent(llm, **attrs)

        _, answer = _run(llm, agent, rounds[0], streaming)

        assert answer == "final answer"
        assert len(executed) == calls and llm.tools_seen[-1] is None

    def test_setting_applies_without_an_agent_cap(self, monkeypatch, streaming):
        monkeypatch.setattr(settings, "MAX_TOOL_ITERATIONS", 4)
        rounds = _rounds(40)
        llm = _SeqLLM(_script(rounds[1:], streaming))
        agent, _ = _agent(llm)

        _run(llm, agent, rounds[0], streaming)

        assert len(llm.tools_seen) == 4
        assert llm.tools_seen[-1] is None


@pytest.mark.unit
@pytest.mark.parametrize("streaming", STREAMING)
class TestTurnDeadline:
    def _turn(self, monkeypatch, streaming, step_seconds=6, **attrs):
        clock = _Clock()
        monkeypatch.setattr(handler_base, "_now", clock)

        def advance(_call):
            clock.now += step_seconds

        rounds = _rounds(10)
        llm = _SeqLLM(_script(rounds[1:], streaming))
        agent, executed = _agent(llm, on_call=advance, **attrs)
        _, answer = _run(llm, agent, rounds[0], streaming)
        return llm, executed, answer

    def test_agent_deadline_forces_the_answer(self, monkeypatch, streaming):
        monkeypatch.setattr(settings, "AGENT_TURN_DEADLINE_SECONDS", 0)
        llm, executed, answer = self._turn(monkeypatch, streaming, turn_deadline_seconds=10)

        # Round 1 ends at 6 s, round 2 at 12 s: past the deadline, the next call has no tools.
        assert answer == "final answer"
        assert len(executed) == 2
        assert llm.tools_seen == [[{"type": "function"}], None]
        assert llm.messages_seen[-1][-1] == {"role": "user", "content": _DEADLINE_NOTE}

    def test_setting_applies_without_an_agent_deadline(self, monkeypatch, streaming):
        monkeypatch.setattr(settings, "AGENT_TURN_DEADLINE_SECONDS", 10)
        llm, executed, _ = self._turn(monkeypatch, streaming)
        assert len(executed) == 2
        assert llm.tools_seen[-1] is None

    def test_agent_zero_turns_the_setting_off(self, monkeypatch, streaming):
        monkeypatch.setattr(settings, "AGENT_TURN_DEADLINE_SECONDS", 10)
        llm, executed, _ = self._turn(monkeypatch, streaming, turn_deadline_seconds=0)
        assert len(executed) == 10
        assert not any(_DEADLINE_NOTE in str(m) for m in llm.messages_seen[-1])

    def test_no_deadline_by_default(self, monkeypatch, streaming):
        monkeypatch.setattr(settings, "AGENT_TURN_DEADLINE_SECONDS", 0)
        llm, executed, _ = self._turn(monkeypatch, streaming, step_seconds=10_000)
        assert len(executed) == 10
        assert all(t is not None for t in llm.tools_seen)


@pytest.mark.unit
@pytest.mark.parametrize("wait, rounds_run", [(0, 3), (11, 1)])
def test_turn_deadline_counts_the_wait_for_the_first_stream_chunk(
    monkeypatch: pytest.MonkeyPatch, wait: int, rounds_run: int
) -> None:
    """Waiting for the model counts, but even an overrun lets the current tool round finish."""
    clock = _Clock()
    monkeypatch.setattr(handler_base, "_now", clock)
    rounds = _rounds(3)
    llm = _SeqLLM(_script(rounds[1:], streaming=True))
    agent, executed = _agent(llm, turn_deadline_seconds=10)

    def first_response() -> Iterator[LLMResponse]:
        """Advance the clock only when the handler starts reading the stream."""
        clock.now += wait
        yield rounds[0]

    messages = [{"role": "user", "content": "q"}]
    events, _ = _drain(_ScriptHandler().handle_streaming(agent, first_response(), {}, messages))
    assert len(executed) == rounds_run
    assert "final answer" in events
    if wait:
        assert llm.tools_seen == [None]
        assert llm.messages_seen[-1][-1] == {"role": "user", "content": _DEADLINE_NOTE}


@pytest.mark.unit
def test_recovery_after_the_deadline_offers_no_tools(monkeypatch):
    """A reasoning-only answer after a forced finish is re-sent once, still without tools."""
    monkeypatch.setattr(settings, "AGENT_TURN_DEADLINE_SECONDS", 0)
    clock = _Clock()
    monkeypatch.setattr(handler_base, "_now", clock)

    def advance(_call):
        clock.now += 100

    llm = _SeqLLM([[{"type": "thought", "thought": "thinking"}, _stop_response()]])
    agent, _ = _agent(llm, on_call=advance, turn_deadline_seconds=10)
    _, answer = _run(llm, agent, _round(("search", {"q": "a"})), True)

    assert answer == "final answer"
    assert llm.tools_seen == [None, None]


@pytest.mark.unit
@pytest.mark.parametrize("streaming", STREAMING)
class TestRepeatedCalls:
    def test_repeat_returns_the_earlier_result_without_running(self, streaming):
        rounds = [
            _round(("search", {"q": "x", "n": 1}, "a1")),
            _round(("search", '{"n": 1, "q": "x"}', "a2")),
        ]
        llm = _SeqLLM(_script(rounds[1:], streaming))
        agent, executed = _agent(llm, tools_dict=INTERNAL)

        events, _ = _run(llm, agent, rounds[0], streaming, tools_dict=INTERNAL)

        assert executed == [("search", {"q": "x", "n": 1})]
        sent = llm.messages_seen[-1]
        repeat = next(m for m in sent if m.get("role") == "tool" and m["tool_call_id"] == "a2")
        assert repeat["content"].startswith(_DUPLICATE_CALL_NOTE)
        assert "ran search {'q': 'x', 'n': 1}" in repeat["content"]
        declared = [c["id"] for m in sent if m.get("role") == "assistant" for c in m.get("tool_calls") or []]
        assert declared == ["a1", "a2"]
        repeated_events = [e for e in events if isinstance(e, dict) and e.get("data", {}).get("call_id") == "a2"]
        assert len(repeated_events) == 1
        assert repeated_events[0]["type"] == "tool_call"
        assert repeated_events[0]["data"]["status"] == "completed"
        assert repeated_events[0]["data"]["tool_name"] == "internal_search"

    def test_repeat_within_one_round(self, streaming):
        first = _round(("read_document", {"doc": "d"}, "b1"), ("read_document", {"doc": "d"}, "b2"))
        llm = _SeqLLM([])
        agent, executed = _agent(llm, tools_dict=INTERNAL)

        _run(llm, agent, first, streaming, tools_dict=INTERNAL)

        assert executed == [("read_document", {"doc": "d"})]
        tool_messages = [m for m in llm.messages_seen[-1] if m.get("role") == "tool"]
        assert [m["tool_call_id"] for m in tool_messages] == ["b1", "b2"]
        assert tool_messages[1]["content"].startswith(_DUPLICATE_CALL_NOTE)

    def test_other_tools_run_again(self, streaming):
        rounds = [_round(("view", {"path": "/"}, "m1")), _round(("view", {"path": "/"}, "m2"))]
        llm = _SeqLLM(_script(rounds[1:], streaming))
        agent, executed = _agent(llm, tools_dict=MEMORY)

        _run(llm, agent, rounds[0], streaming, tools_dict=MEMORY)

        assert executed == [("view", {"path": "/"})] * 2

    def test_different_arguments_run(self, streaming):
        rounds = [_round(("search", {"q": "x"}, "a1")), _round(("search", {"q": "y"}, "a2"))]
        llm = _SeqLLM(_script(rounds[1:], streaming))
        agent, executed = _agent(llm, tools_dict=INTERNAL)

        _run(llm, agent, rounds[0], streaming, tools_dict=INTERNAL)

        assert len(executed) == 2

    def test_a_failed_call_runs_again(self, streaming):
        rounds = [_round(("search", {"q": "x"}, "a1")), _round(("search", {"q": "x"}, "a2"))]
        llm = _SeqLLM(_script(rounds[1:], streaming))
        agent, executed = _agent(llm, tools_dict=INTERNAL, status="error")

        _run(llm, agent, rounds[0], streaming, tools_dict=INTERNAL)

        assert len(executed) == 2

    def test_a_new_turn_runs_the_call_again(self, streaming):
        handler = _ScriptHandler()
        for _ in range(2):
            llm = _SeqLLM([])
            agent, executed = _agent(llm, tools_dict=INTERNAL)
            _run(llm, agent, _round(("search", {"q": "x"}, "a1")), streaming, tools_dict=INTERNAL, handler=handler)
            assert len(executed) == 1

    def test_loop_detection_still_ends_a_repeating_turn(self, streaming):
        rounds = [_round(("search", {"q": "x"}, f"a{i}")) for i in range(12)]
        llm = _SeqLLM(_script(rounds[1:], streaming))
        agent, executed = _agent(llm, tools_dict=INTERNAL)

        _, answer = _run(llm, agent, rounds[0], streaming, tools_dict=INTERNAL)

        assert answer == "final answer"
        assert len(executed) == 1
        assert llm.tools_seen[-1] is None
        assert llm.messages_seen[-1][-1] == {"role": "user", "content": _LOOP_STOP_INSTRUCTION}


@pytest.mark.unit
@pytest.mark.parametrize("streaming", STREAMING)
class TestSearchLimit:
    def _refused(self, events):
        return [e["data"] for e in events if isinstance(e, dict) and e.get("data", {}).get("status") == "skipped"]

    def test_search_past_the_limit_is_not_run_and_tools_close(self, monkeypatch, streaming):
        monkeypatch.setattr(settings, "INTERNAL_SEARCH_MAX_CALLS", 3)
        rounds = _rounds(10)
        llm = _SeqLLM(_script(rounds[1:], streaming))
        agent, executed = _agent(llm, tools_dict=INTERNAL)

        events, answer = _run(llm, agent, rounds[0], streaming, tools_dict=INTERNAL)

        assert answer == "final answer"
        assert len(executed) == 3
        assert llm.tools_seen[-1] is None
        assert all(t is not None for t in llm.tools_seen[:-1])
        sent = llm.messages_seen[-1]
        assert sent[-1] == {"role": "user", "content": _SEARCH_LIMIT_NOTE}
        assert sent[-2]["role"] == "tool" and sent[-2]["content"] == _SEARCH_LIMIT_RESULT
        assert [d["result"] for d in self._refused(events)] == [_SEARCH_LIMIT_RESULT]

    def test_parallel_searches_past_the_limit(self, monkeypatch, streaming):
        monkeypatch.setattr(settings, "INTERNAL_SEARCH_MAX_CALLS", 2)
        first = _round(("search", {"q": "a"}, "s1"), ("search", {"q": "b"}, "s2"), ("search", {"q": "c"}, "s3"))
        llm = _SeqLLM([])
        agent, executed = _agent(llm, tools_dict=INTERNAL)

        _run(llm, agent, first, streaming, tools_dict=INTERNAL)

        assert len(executed) == 2
        assert llm.tools_seen == [None]
        tool_messages = [m for m in llm.messages_seen[-1] if m.get("role") == "tool"]
        assert [m["tool_call_id"] for m in tool_messages] == ["s1", "s2", "s3"]
        assert tool_messages[2]["content"] == _SEARCH_LIMIT_RESULT

    def test_repeats_do_not_count(self, monkeypatch, streaming):
        monkeypatch.setattr(settings, "INTERNAL_SEARCH_MAX_CALLS", 1)
        rounds = [
            _round(("search", {"q": "x"}, "a1")),
            _round(("search", {"q": "x"}, "a2")),
            _round(("search", {"q": "y"}, "a3")),
        ]
        llm = _SeqLLM(_script(rounds[1:], streaming))
        agent, executed = _agent(llm, tools_dict=INTERNAL)

        _run(llm, agent, rounds[0], streaming, tools_dict=INTERNAL)

        assert len(executed) == 1
        tool_messages = {m["tool_call_id"]: m["content"] for m in llm.messages_seen[-1] if m.get("role") == "tool"}
        assert tool_messages["a2"].startswith(_DUPLICATE_CALL_NOTE)
        assert tool_messages["a3"] == _SEARCH_LIMIT_RESULT
        assert llm.tools_seen == [[{"type": "function"}], [{"type": "function"}], None]

    def test_other_tools_do_not_count(self, monkeypatch, streaming):
        monkeypatch.setattr(settings, "INTERNAL_SEARCH_MAX_CALLS", 1)
        rounds = [_round(("view", {"path": str(i)})) for i in range(3)]
        llm = _SeqLLM(_script(rounds[1:], streaming))
        agent, executed = _agent(llm, tools_dict=MEMORY)

        _run(llm, agent, rounds[0], streaming, tools_dict=MEMORY)

        assert len(executed) == 3

    def test_agent_zero_lifts_the_limit(self, monkeypatch, streaming):
        monkeypatch.setattr(settings, "INTERNAL_SEARCH_MAX_CALLS", 1)
        rounds = _rounds(4)
        llm = _SeqLLM(_script(rounds[1:], streaming))
        agent, executed = _agent(llm, tools_dict=INTERNAL, max_search_calls=0)

        _run(llm, agent, rounds[0], streaming, tools_dict=INTERNAL)

        assert len(executed) == 4


@pytest.mark.unit
@pytest.mark.parametrize("streaming", STREAMING)
class TestContentRefusal:
    def test_refused_round_is_withheld_and_answered_without_tools(self, streaming, caplog):
        llm = _SeqLLM([_Refused("blocked")])
        agent, _ = _agent(llm)

        _, answer = _run(llm, agent, _round(("search", {"q": "x"}, "r1")), streaming)

        assert answer == "final answer"
        assert llm.tools_seen == [[{"type": "function"}], None]
        sent = llm.messages_seen[-1]
        tool_message = next(m for m in sent if m.get("role") == "tool")
        assert tool_message == {"role": "tool", "tool_call_id": "r1", "content": _WITHHELD_RESULT}
        assert any(c["id"] == "r1" for m in sent if m.get("role") == "assistant" for c in m["tool_calls"])
        assert sent[-1] == {"role": "user", "content": _CONTENT_FILTER_NOTE}
        assert any("content filter refused" in r.getMessage() for r in caplog.records)

    def test_a_trailing_note_is_replaced(self, monkeypatch, streaming):
        monkeypatch.setattr(settings, "MAX_TOOL_ITERATIONS", 1)
        llm = _SeqLLM([_Refused("blocked")])
        agent, _ = _agent(llm)

        _, answer = _run(llm, agent, _round(("search", {"q": "x"}, "r1")), streaming)

        assert answer == "final answer"
        sent = llm.messages_seen[-1]
        assert sent[-1] == {"role": "user", "content": _CONTENT_FILTER_NOTE}
        assert not any(m.get("content") == _FINALIZE_INSTRUCTION for m in sent)

    def test_only_once_per_turn(self, streaming):
        llm = _SeqLLM([_Refused("blocked"), _Refused("blocked again")])
        agent, _ = _agent(llm)

        with pytest.raises(_Refused, match="blocked again"):
            _run(llm, agent, _round(("search", {"q": "x"}, "r1")), streaming)

    def test_other_errors_still_fail(self, streaming):
        llm = _SeqLLM([RuntimeError("boom")])
        agent, _ = _agent(llm)

        with pytest.raises(RuntimeError, match="boom"):
            _run(llm, agent, _round(("search", {"q": "x"}, "r1")), streaming)

    def test_a_refusal_chained_under_a_fallback_error(self, streaming):
        try:
            try:
                raise _Refused("primary blocked")
            except _Refused:
                raise RuntimeError("fallback failed")
        except RuntimeError as exc:
            chained = exc
        llm = _SeqLLM([chained])
        agent, _ = _agent(llm)

        _, answer = _run(llm, agent, _round(("search", {"q": "x"}, "r1")), streaming)

        assert answer == "final answer"


@pytest.mark.unit
def test_refusal_without_a_tool_round_fails_as_before():
    llm = _SeqLLM([])
    agent, _ = _agent(llm)
    handler = _ScriptHandler()
    messages = [{"role": "user", "content": "q"}]

    with pytest.raises(_Refused):
        _drain(handler.handle_streaming(agent, _raising(_Refused("blocked")), {}, messages))


@pytest.mark.unit
def test_refusal_after_shown_output_fails_as_before():
    """Once the round showed something, answering it again would repeat it."""

    def shown_then_refused():
        yield "partial"
        raise _Refused("blocked")

    class _LLM(_SeqLLM):
        def gen_stream(self, model, messages, tools=None, **kwargs):
            self._next(messages, tools)
            return shown_then_refused()

    llm = _LLM([])
    agent, _ = _agent(llm)

    with pytest.raises(_Refused):
        _run(llm, agent, _round(("search", {"q": "x"}, "r1")), True)


@pytest.mark.unit
def test_trailing_failure_of_a_fallback_used_after_a_refusal_keeps_the_answer():
    """The fallback's error is chained to the primary's refusal, but is not one."""
    error = ConnectionError("trailing frame")
    error.__context__ = _Refused("primary blocked")
    llm = _SeqLLM([])
    llm._fallback_llm = SimpleNamespace(_stream_reached_finish=True)
    agent, _ = _agent(llm)

    def finished_then_failed():
        yield "whole answer"
        raise error

    events, _ = _drain(
        _ScriptHandler().handle_streaming(agent, finished_then_failed(), {}, [{"role": "user", "content": "q"}])
    )

    assert events == ["whole answer"]


@pytest.mark.unit
@pytest.mark.parametrize(
    "note",
    [
        _FINALIZE_INSTRUCTION,
        _DEADLINE_NOTE,
        _CONTEXT_LIMIT_NOTE,
        _LOOP_WARNING,
        _LOOP_STOP_INSTRUCTION,
        _DUPLICATE_CALL_NOTE,
        _WITHHELD_RESULT,
        _CONTENT_FILTER_NOTE,
        _SEARCH_LIMIT_NOTE,
        _SEARCH_LIMIT_RESULT,
    ],
)
def test_loop_notes_are_statements(note):
    """An imperative note next to quoted document text has been refused as a jailbreak attempt."""
    lowered = note.lower()
    for word in ("you ", "you'", "your", "must", "do not", "don't", "please", "warning", "never"):
        assert word not in lowered


class TestLoopHelpers:
    def test_a_refusal_deep_in_the_chain_is_not_followed_forever(self):
        error = RuntimeError("top")
        current = error
        for n in range(6):
            nxt = RuntimeError(f"cause {n}")
            current.__cause__ = nxt
            current = nxt
        current.__cause__ = _Refused("refused")
        assert handler_base._is_content_refusal(error) is False
        assert handler_base._is_content_refusal(RuntimeError("plain")) is False

    @pytest.mark.parametrize("arguments, expected", [
        ("", {}), ("  ", {}), ('{"q": 1}', {"q": 1}), ("{not json", None), (None, {}), ({"a": 1}, {"a": 1}),
    ])
    def test_arguments_are_parsed_leniently(self, arguments, expected):
        assert handler_base._parsed_arguments(arguments) == expected

    def test_unreadable_arguments_have_no_repeat_key(self, monkeypatch):
        monkeypatch.setattr(_ScriptHandler, "_tool_name_of", staticmethod(lambda agent, tools, call: "internal_search"))
        call = ToolCall(id="c", name="internal_search_search", arguments="{broken", index=None)
        assert _ScriptHandler._stable_result_key(None, {}, call) is None
        circular = []
        circular.append(circular)
        call = ToolCall(id="c", name="internal_search_search", arguments={"q": circular}, index=None)
        assert _ScriptHandler._stable_result_key(None, {}, call) is None

    def test_a_refusal_of_a_round_without_tool_results_is_not_handled_here(self):
        handler = _ScriptHandler()
        handler._round_tool_call_ids = frozenset({"gone"})
        assert handler._withhold_refused_round(_Refused("refused"), [{"role": "user", "content": "q"}]) is None


@pytest.mark.unit
@pytest.mark.parametrize("streaming", STREAMING)
class TestRepeatedCallReview:
    @pytest.mark.parametrize(
        "failure",
        [
            "Search failed: an internal error occurred.",
            "Reading failed: an internal error occurred.",
            "Listing failed: an internal error occurred.",
            "The search did not finish within 60 seconds, so it returned nothing.",
            "No documents found matching your query, but not every source could be searched.",
            "[1] Doc\ntext\n\n---\n\nSome sources could not be searched; these results come only from the others.",
        ],
    )
    def test_a_failure_reported_in_the_text_runs_again(self, streaming, failure):
        rounds = [_round(("search", {"q": "x"}, "a1")), _round(("search", {"q": "x"}, "a2"))]
        llm = _SeqLLM(_script(rounds[1:], streaming))
        agent, executed = _agent(llm, tools_dict=INTERNAL, result_of=lambda call: failure)

        _run(llm, agent, rounds[0], streaming, tools_dict=INTERNAL)

        assert len(executed) == 2

    def _offloading(self, monkeypatch):
        """Results over the cap become a ref on a round with tools after it, and are cut on a final one."""
        monkeypatch.setattr(settings, "TOOL_RESULT_MAX_TOKENS", 50)

        def bound(agent, tools_dict, call_id, response, *, final=False, **kwargs):
            return handler_base._bound_tool_response_for_llm(response) if final else "REF:stored-result"

        monkeypatch.setattr(handler_base, "bound_tool_result_for_llm", bound)
        return lambda call: "word " * 2000

    @pytest.mark.parametrize("closes_during_round", [False, True])
    def test_replayed_api_action_keeps_its_original_budget(
        self, monkeypatch, streaming, closes_during_round
    ):
        result_of = self._offloading(monkeypatch)
        # Exercise the shared replay logic for an explicitly stable API action
        # without changing which production tools can be replayed.
        monkeypatch.setattr(handler_base, "_STABLE_RESULT_TOOLS", frozenset({"api_tool"}))
        monkeypatch.setattr(settings, "MAX_TOOL_ITERATIONS", 25 if closes_during_round else 2)
        monkeypatch.setattr(settings, "INTERNAL_SEARCH_MAX_CALLS", 1)
        tools_dict = {
            **INTERNAL,
            "api": {
                "name": "api_tool", "actions": ["list_items"],
                "config": {"actions": {"list_items": {"max_result_tokens": 150}}},
            },
        }
        duplicate = ("list_items", {}, "a2")
        if closes_during_round:
            # The search budget can close tools only after a call is refused.
            # Arm it after the duplicate has been inserted into the replay list.
            first = _round(("list_items", {}, "a1"))
            second = _round(duplicate, ("search", {"q": "one"}, "b1"), ("search", {"q": "two"}, "b2"))
        else:
            first = _round(("list_items", {}, "a1"))
            second = _round(duplicate)
        llm = _SeqLLM(_script([second], streaming))
        agent, executed = _agent(llm, tools_dict=tools_dict, result_of=result_of)
        _run(llm, agent, first, streaming, tools_dict=tools_dict)

        assert sum(name == "list_items" for name, _ in executed) == 1
        assert llm.tools_seen[-1] is None
        repeated = next(m["content"] for m in llm.messages_seen[-1] if m.get("tool_call_id") == "a2")
        assert "REF:" not in repeated
        assert "150-token per-result limit" in repeated

    def test_an_offloaded_result_is_cut_on_a_final_round(self, monkeypatch, streaming):
        result_of = self._offloading(monkeypatch)
        monkeypatch.setattr(settings, "MAX_TOOL_ITERATIONS", 2)
        rounds = [_round(("search", {"q": "x"}, "a1")), _round(("search", {"q": "x"}, "a2"))]
        llm = _SeqLLM(_script(rounds[1:], streaming))
        agent, executed = _agent(llm, tools_dict=INTERNAL, result_of=result_of)

        _run(llm, agent, rounds[0], streaming, tools_dict=INTERNAL)

        assert len(executed) == 1
        assert llm.tools_seen[-1] is None
        contents = {m["tool_call_id"]: m["content"] for m in llm.messages_seen[-1] if m.get("role") == "tool"}
        assert contents["a1"] == "REF:stored-result"
        assert contents["a2"].startswith(_DUPLICATE_CALL_NOTE)
        assert "REF:" not in contents["a2"]
        assert "tool result truncated" in contents["a2"]

    def test_an_offloaded_result_is_cut_once_no_search_can_follow(self, monkeypatch, streaming):
        result_of = self._offloading(monkeypatch)
        monkeypatch.setattr(settings, "MAX_TOOL_ITERATIONS", 25)
        monkeypatch.setattr(settings, "INTERNAL_SEARCH_MAX_CALLS", 1)
        rounds = [_round(("search", {"q": "x"}, "a1")), _round(("search", {"q": "x"}, "a2"))]
        llm = _SeqLLM(_script(rounds[1:], streaming))
        agent, _ = _agent(llm, tools_dict=INTERNAL, result_of=result_of)

        _run(llm, agent, rounds[0], streaming, tools_dict=INTERNAL)

        contents = {m["tool_call_id"]: m["content"] for m in llm.messages_seen[-1] if m.get("role") == "tool"}
        assert contents["a2"].startswith(_DUPLICATE_CALL_NOTE) and "REF:" not in contents["a2"]

    def test_a_ref_replayed_before_a_later_call_closes_the_tools_is_cut(self, monkeypatch, streaming):
        result_of = self._offloading(monkeypatch)
        monkeypatch.setattr(settings, "MAX_TOOL_ITERATIONS", 25)
        monkeypatch.setattr(settings, "INTERNAL_SEARCH_MAX_CALLS", 2)
        rounds = [
            _round(("search", {"q": "x"}, "a1")),
            _round(("search", {"q": "x"}, "a2"), ("search", {"q": "y"}, "b"), ("search", {"q": "z"}, "c")),
        ]
        llm = _SeqLLM(_script(rounds[1:], streaming))
        agent, executed = _agent(llm, tools_dict=INTERNAL, result_of=result_of)

        _run(llm, agent, rounds[0], streaming, tools_dict=INTERNAL)

        assert len(executed) == 2
        assert llm.tools_seen[-1] is None
        contents = {m["tool_call_id"]: m["content"] for m in llm.messages_seen[-1] if m.get("role") == "tool"}
        assert contents["a2"].startswith(_DUPLICATE_CALL_NOTE) and "REF:" not in contents["a2"]
        assert "tool result truncated" in contents["a2"]

    def test_only_the_replayed_message_is_cut_when_call_ids_repeat(self, monkeypatch, streaming):
        monkeypatch.setattr(settings, "TOOL_RESULT_MAX_TOKENS", 50)

        def bound(agent, tools_dict, call_id, response, *, final=False, **kwargs):
            return handler_base._bound_tool_response_for_llm(response) if final else f"REF:{response.split()[0]}"

        monkeypatch.setattr(handler_base, "bound_tool_result_for_llm", bound)
        monkeypatch.setattr(settings, "MAX_TOOL_ITERATIONS", 25)
        monkeypatch.setattr(settings, "INTERNAL_SEARCH_MAX_CALLS", 3)
        rounds = [
            _round(("search", {"q": "alpha"}, "x")),
            _round(("search", {"q": "beta"}, "x")),
            _round(("search", {"q": "alpha"}, "x"), ("search", {"q": "gamma"}, "c"), ("search", {"q": "delta"}, "d")),
        ]
        llm = _SeqLLM(_script(rounds[1:], streaming))
        args = lambda call: call.arguments if isinstance(call.arguments, dict) else json.loads(call.arguments)  # noqa
        agent, _ = _agent(llm, tools_dict=INTERNAL, result_of=lambda call: f"{args(call)['q']} " * 2000)

        _run(llm, agent, rounds[0], streaming, tools_dict=INTERNAL)

        tool_messages = [m for m in llm.messages_seen[-1] if m.get("role") == "tool"]
        assert tool_messages[0]["content"] == "REF:alpha" and tool_messages[1]["content"] == "REF:beta"
        replay = tool_messages[2]["content"]
        assert replay.startswith(_DUPLICATE_CALL_NOTE) and "REF:" not in replay and "alpha" in replay

    def test_an_offloaded_result_is_replayed_while_tools_remain(self, monkeypatch, streaming):
        result_of = self._offloading(monkeypatch)
        monkeypatch.setattr(settings, "MAX_TOOL_ITERATIONS", 25)
        rounds = [_round(("search", {"q": "x"}, "a1")), _round(("search", {"q": "x"}, "a2"))]
        llm = _SeqLLM(_script(rounds[1:], streaming))
        agent, _ = _agent(llm, tools_dict=INTERNAL, result_of=result_of)

        _run(llm, agent, rounds[0], streaming, tools_dict=INTERNAL)

        contents = {m["tool_call_id"]: m["content"] for m in llm.messages_seen[-1] if m.get("role") == "tool"}
        assert contents["a2"] == f"{_DUPLICATE_CALL_NOTE}\n\nREF:stored-result"


@pytest.mark.unit
class TestSharedSearchBudget:
    def test_take_search_call_counts_and_refuses(self):
        executor = SimpleNamespace(search_calls=0, search_call_limit=2, search_limit_hit=False)
        assert take_search_call(executor) and take_search_call(executor)
        assert take_search_call(executor) is False
        assert executor.search_calls == 2
        assert executor.search_limit_hit is True

    def test_no_limit_counts_without_refusing(self):
        executor = SimpleNamespace(search_calls=0, search_call_limit=0)
        assert all(take_search_call(executor) for _ in range(50))
        assert executor.search_calls == 50
        assert take_search_call(None) is True

    def _script_run(self, executor, tool_name="internal_search"):
        from docsgpt.agents.tool_scripts import ScriptFunction, ScriptParam, ScriptRun

        function = ScriptFunction(
            name="search",
            llm_name="search",
            tool_id="internal",
            action_name="search",
            tool_name=tool_name,
            description="Search.",
            params=[ScriptParam("query", {"type": "string"}, True)],
            kwargs_only=False,
            returns=None,
            active=True,
        )
        return ScriptRun(
            executor=executor,
            tools_dict={},
            functions={"search": function},
            parent_call_id="script",
            max_calls=50,
            max_turn_calls=200,
            memory_bytes=1_000_000,
        )

    def _executor(self, limit, used=0):
        ran = []

        def execute(tools_dict, call, llm_class, activate_deferred=True):
            if False:  # pragma: no cover - makes this a generator
                yield None
            ran.append(call.arguments)
            executor.tool_calls.append({"call_id": call.id, "status": "completed"})
            return "found", call.id

        executor = SimpleNamespace(
            check_pause=lambda tools_dict, call, llm_class: None,
            execute=execute,
            tool_calls=[],
            pending_native_parts=[],
            structured_result=None,
            script_calls=0,
            search_calls=used,
            search_call_limit=limit,
            search_limit_hit=False,
        )
        return executor, ran

    def test_script_searches_share_the_turn_budget(self):
        executor, ran = self._executor(limit=3, used=2)
        script = self._script_run(executor)

        assert script.call("search", ("a",), {}) == {"return_value": "found"}
        refused = script.call("search", ("b",), {})

        assert ran == [{"query": "a"}]
        assert SEARCH_LIMIT_RESULT in str(refused)
        assert executor.search_calls == 3
        assert executor.search_limit_hit is True
        assert script.calls[-1].outcome.startswith("not run")

    def test_script_calls_to_other_tools_do_not_count(self):
        executor, ran = self._executor(limit=1, used=1)
        script = self._script_run(executor, tool_name="mcp_tool")

        script.call("search", ("a",), {})

        assert ran == [{"query": "a"}]
        assert executor.search_calls == 1

    @pytest.mark.parametrize("streaming", STREAMING)
    def test_a_turn_sets_the_limit_and_keeps_a_resumed_count(self, monkeypatch, streaming):
        monkeypatch.setattr(settings, "INTERNAL_SEARCH_MAX_CALLS", 3)
        rounds = _rounds(5)
        llm = _SeqLLM(_script(rounds[1:], streaming))
        agent, executed = _agent(llm, tools_dict=INTERNAL)
        # Searches the turn ran before a pause.
        agent.tool_executor.search_calls = 2

        _run(llm, agent, rounds[0], streaming, tools_dict=INTERNAL)

        assert agent.tool_executor.search_call_limit == 3
        assert len(executed) == 1
        assert llm.tools_seen[-1] is None


@pytest.mark.unit
class TestResumeCarriesLimits:
    def test_paused_turn_state_saves_the_limits_and_search_count(
        self, agent_base_params, mock_llm_creator, mock_llm_handler_creator
    ):
        from docsgpt.agents.classic_agent import ClassicAgent

        agent = ClassicAgent(
            **agent_base_params,
            agent_config={"max_tool_rounds": 3, "turn_deadline_seconds": 0, "max_search_calls": 5},
        )
        agent.tool_executor.search_calls = 4
        state = agent.paused_turn_state()

        assert state["loop_limits"] == {"max_tool_rounds": 3, "turn_deadline_seconds": 0, "max_search_calls": 5}
        assert state["search_calls"] == 4
        assert ClassicAgent(**agent_base_params).paused_turn_state()["loop_limits"] is None

    def test_the_resume_passes_them_back(self, monkeypatch, pg_conn):
        from contextlib import nullcontext
        from unittest.mock import MagicMock

        from docsgpt.agents import agent_creator as ac_mod
        from docsgpt.agents import tool_executor as te_mod
        from docsgpt.api.answer.services import continuation_service as cont_mod
        from docsgpt.api.answer.services import stream_processor as sp_mod
        from docsgpt.api.answer.services.stream_processor import StreamProcessor
        from docsgpt.llm import llm_creator as llm_creator_mod
        from docsgpt.llm.handlers import handler_creator as handler_mod

        monkeypatch.setattr(sp_mod, "db_readonly", lambda: nullcontext(pg_conn))
        cont_service = MagicMock()
        cont_service.claim_state.return_value = {
            "messages": [], "pending_tool_calls": [], "tools_dict": {}, "tool_schemas": [], "client_tools": None,
            "agent_config": {
                "model_id": "m1", "llm_name": "openai", "api_key": "k", "agent_type": "ClassicAgent",
                "loop_limits": {"max_tool_rounds": 3, "turn_deadline_seconds": 0, "max_search_calls": 5},
                "search_calls": 4,
            },
        }
        monkeypatch.setattr(cont_mod, "ContinuationService", lambda: cont_service)
        monkeypatch.setattr(llm_creator_mod.LLMCreator, "create_llm", lambda *a, **kw: MagicMock())
        monkeypatch.setattr(handler_mod.LLMHandlerCreator, "create_handler", lambda *a, **kw: MagicMock())
        executor = MagicMock(client_tools=None, script_calls=0, search_calls=0)
        monkeypatch.setattr(te_mod, "ToolExecutor", lambda **kw: executor)
        created = {}
        monkeypatch.setattr(ac_mod.AgentCreator, "create_agent", lambda *a, **kw: created.update(kw) or MagicMock())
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

        assert created["agent_config"] == {"max_tool_rounds": 3, "turn_deadline_seconds": 0, "max_search_calls": 5}
        assert executor.search_calls == 4

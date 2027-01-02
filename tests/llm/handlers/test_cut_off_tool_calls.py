"""A tool call the output limit cut off is reported to the model, tried once more, and never lost."""

import types
from itertools import chain
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from docsgpt.background.schema import add_background_params
from docsgpt.core.model_settings import ModelCapabilities
from docsgpt.llm.handlers.base import _CUT_OFF_AGAIN_RESULT, _CUT_OFF_REASON, CUT_OFF_RESULT, LLMResponse
from docsgpt.llm.handlers.handler_creator import LLMHandlerCreator

from tests.llm.handlers.test_agent_loop_limits import _agent, _SeqLLM
from tests.llm.handlers.test_finalize_message_role import _drain, _ScriptHandler
from tests.llm.test_anthropic import (
    ev_block_start,
    ev_block_stop,
    ev_json_delta,
    ev_message_delta,
    ev_text_delta,
)

TOOLS = [
    {"type": "function", "function": {"name": name, "description": name, "parameters": {"type": "object"}}}
    for name in ("search", "draw")
]
NOTHING = {"type": "object", "properties": {}}
TOOLS.append({"type": "function", "function": {"name": "list", "description": "list", "parameters": NOTHING}})
IN_BACKGROUND = {"type": "object", "properties": {}}
add_background_params("api_tool", IN_BACKGROUND)
TOOLS.append({"type": "function", "function": {"name": "sync", "description": "sync", "parameters": IN_BACKGROUND}})
TOOLS_DICT = {"t1": {"name": "search_tool", "actions": ["search"]}, "t2": {"name": "draw_tool", "actions": ["draw"]}}
SEARCH = ("c1", "search", '{"q": "fees"}')
CUT_DRAW = ("c2", "draw", '{"page": "<svg><rect wid')


def _ns(**fields):
    return types.SimpleNamespace(**fields)


@pytest.fixture(autouse=True)
def journal(monkeypatch):
    """The failed calls the handler journals, kept here instead of in Postgres."""
    rows = []
    monkeypatch.setattr("docsgpt.agents.tool_executor._record_proposed", lambda *a, **k: True)
    monkeypatch.setattr(
        "docsgpt.agents.tool_executor._mark_failed", lambda call_id, error, **k: rows.append((call_id, error))
    )
    monkeypatch.setattr("docsgpt.core.settings.settings.LLM_CACHE_ENABLED", False)
    return rows


# ── each provider's stream of the same round ────────────────────────────────


def _openai_chat_events(text, calls, finish):
    def line(finish_reason=None, **delta):
        delta = {"content": None, "tool_calls": None, **delta}
        return _ns(choices=[_ns(delta=_ns(**delta), finish_reason=finish_reason)], usage=None)

    if text:
        yield line(content=text)
    for index, (call_id, name, arguments) in enumerate(calls):
        half = len(arguments) // 2
        yield line(tool_calls=[_ns(index=index, id=call_id, function=_ns(name=name, arguments=""))])
        for part in (arguments[:half], arguments[half:]):
            yield line(tool_calls=[_ns(index=index, id=None, function=_ns(name=None, arguments=part))])
    yield line(finish_reason=finish)


def _responses_events(text, calls, finish):
    if text:
        yield _ns(type="response.output_text.delta", delta=text)
    for index, (call_id, name, arguments) in enumerate(calls):
        item = _ns(type="function_call", call_id=call_id, name=name, id=f"fc_{call_id}")
        yield _ns(type="response.output_item.added", output_index=index, item=item)
        yield _ns(type="response.function_call_arguments.delta", output_index=index, delta=arguments)
    output = [_ns(type="function_call", call_id=call_id) for call_id, _name, _args in calls]
    if finish == "length":
        details = _ns(reason="max_output_tokens")
        yield _ns(
            type="response.incomplete",
            response=_ns(id="resp_cut", status="incomplete", incomplete_details=details, output=output),
        )
    else:
        yield _ns(type="response.completed", response=_ns(id="resp_ok", output=output))


def _anthropic_events(text, calls, finish):
    if text:
        yield ev_text_delta(0, text)
    for index, (call_id, name, arguments) in enumerate(calls, start=1):
        yield ev_block_start(index, _ns(type="tool_use", id=call_id, name=name, input={}))
        if arguments:
            yield ev_json_delta(index, arguments)
        yield ev_block_stop(index)
    yield ev_message_delta({"length": "max_tokens", "tool_calls": "tool_use", "stop": "end_turn"}[finish])


def _script(rounds, events, sent):
    """The provider's ``create``: one scripted round a request, every request kept in ``sent``."""

    def create(**kwargs):
        sent.append(kwargs)
        return events(*rounds.pop(0))

    return create


def _openai(cls_path="docsgpt.llm.openai.OpenAILLM", flavor=None):
    def build(rounds, sent):
        module, name = cls_path.rsplit(".", 1)
        cls = getattr(__import__(module, fromlist=[name]), name)
        llm = cls(api_key="sk-test", model_id="m")
        llm.capabilities = ModelCapabilities(supports_tools=True, api_flavor=flavor)
        llm.client = MagicMock()
        if flavor == "responses":
            llm.client.responses.create = _script(rounds, _responses_events, sent)
        else:
            llm.client.chat.completions.create = _script(rounds, _openai_chat_events, sent)
        return llm

    return build


def _anthropic(rounds, sent):
    from docsgpt.llm.anthropic import AnthropicLLM

    llm = AnthropicLLM(api_key="key", model_id="m")
    llm.anthropic = MagicMock()
    llm.anthropic.messages.create = _script(rounds, _anthropic_events, sent)
    return llm


PROVIDERS = [
    pytest.param(_openai(), id="openai-chat"),
    pytest.param(_openai(flavor="responses"), id="openai-responses"),
    pytest.param(_openai("docsgpt.llm.docsgpt_provider.DocsGPTAPILLM"), id="docsgpt"),
    pytest.param(_openai("docsgpt.llm.groq.GroqLLM"), id="groq"),
    pytest.param(_openai("docsgpt.llm.novita.NovitaLLM"), id="novita"),
    pytest.param(_openai("docsgpt.llm.open_router.OpenRouterLLM"), id="openrouter"),
    pytest.param(_anthropic, id="anthropic"),
]


def _turn(build, *rounds, llm_params=None, thoughts=()):
    """Run one turn against a provider scripted with ``rounds``; returns (text, events, runs, sent, agent)."""
    sent = []
    llm = build(list(rounds), sent)
    agent, executed = _agent(llm, tools_dict=TOOLS_DICT)
    agent.llm_params = llm_params or {}
    agent.tools = TOOLS
    messages = [{"role": "user", "content": "Show the fees"}]
    first = chain(thoughts, llm.gen_stream(model="m", messages=messages, tools=TOOLS))
    handler = LLMHandlerCreator.create_handler(llm.provider_name)
    events, _ = _drain(handler.handle_streaming(agent, first, TOOLS_DICT, messages))
    text = "".join(e for e in events if isinstance(e, str))
    return text, [e["data"] for e in events if isinstance(e, dict) and "data" in e], executed, sent, agent


@pytest.mark.unit
@pytest.mark.parametrize("build", PROVIDERS)
class TestEveryProvider:
    def test_the_model_hears_of_the_cut_and_tries_again(self, build, journal):
        retry = ("c3", "draw", '{"page": "<svg/>"}')
        text, events, executed, sent, agent = _turn(
            build,
            ("Here is the chart. ", [CUT_DRAW], "length"),
            ("", [retry], "tool_calls"),
            ("Done.", [], "stop"),
        )

        assert text == "Here is the chart. Done."
        assert [name for name, _ in executed] == ["draw"]
        assert len(sent) == 3
        assert CUT_OFF_RESULT in str(sent[1])
        assert all(request.get("tools") for request in sent[:3])
        # The half call goes nowhere: not back to the model, not to the reader, not into the journal.
        assert "<rect wid" not in str(sent[1]) + str(events)
        (failed,) = events
        assert (failed["call_id"], failed["status"], failed["error"]) == ("c2", "error", _CUT_OFF_REASON)
        assert (failed["tool_name"], failed["action_name"], failed["arguments"]) == ("draw_tool", "draw", {})
        assert [call_id for call_id, _ in journal] == ["c2"]
        # Kept on the message, so a reload shows it.
        assert [c["call_id"] for c in agent.tool_executor.tool_calls] == ["c2", "c3"]

    def test_only_the_last_of_several_calls_is_cut(self, build):
        text, events, executed, sent, _ = _turn(
            build, ("", [SEARCH, CUT_DRAW], "length"), ("Fees rose.", [], "stop")
        )

        assert text == "Fees rose."
        assert [name for name, _ in executed] == ["search"]
        assert [e["call_id"] for e in events] == ["c2"]
        assert "ran search" in str(sent[1]) and CUT_OFF_RESULT in str(sent[1])

    def test_a_second_cut_closes_the_tools_and_the_answer_is_text(self, build):
        text, events, executed, sent, _ = _turn(
            build,
            ("", [CUT_DRAW], "length"),
            ("", [("c3", *CUT_DRAW[1:])], "length"),
            ("The fees as a table.", [], "stop"),
        )

        assert text == "The fees as a table."
        assert executed == []
        assert [e["call_id"] for e in events] == ["c2", "c3"]
        assert len(sent) == 3
        assert sent[1].get("tools") and not sent[2].get("tools")
        assert _CUT_OFF_AGAIN_RESULT in str(sent[2])

    @pytest.mark.parametrize("arguments", ["", " \n"])
    def test_a_call_cut_before_its_first_argument_is_not_run_empty(self, build, arguments):
        _, events, executed, _, _ = _turn(build, ("", [("c2", "draw", arguments)], "length"), ("Text.", [], "stop"))

        assert executed == []
        assert [e["status"] for e in events] == ["error"]

    def test_calls_complete_when_the_limit_was_reached_still_run(self, build):
        text, events, executed, _, _ = _turn(build, ("", [SEARCH], "length"), ("Fees rose.", [], "stop"))

        assert text == "Fees rose."
        assert [name for name, _ in executed] == ["search"]
        assert events == []

    @pytest.mark.parametrize("arguments", ["", " ", "{}"])
    @pytest.mark.parametrize("tool", ["list", "sync"])  # sync may run in the background, a parameter of ours
    def test_a_call_of_a_tool_without_parameters_is_complete(self, build, tool, arguments):
        text, events, executed, _, _ = _turn(build, ("", [("c2", tool, arguments)], "length"), ("Two.", [], "stop"))

        assert (text, events) == ("Two.", [])
        assert [name for name, _ in executed] == [tool]

    @pytest.mark.parametrize("limit", ["max_tokens", "max_completion_tokens"])
    def test_a_limit_of_the_caller_ends_the_answer(self, build, limit):
        text, events, executed, sent, agent = _turn(
            build, ("Here it is. ", [SEARCH, CUT_DRAW], "length"), llm_params={limit: 20}
        )

        assert (text, events, executed, len(sent)) == ("Here it is. ", [], [], 1)
        assert agent.llm._last_finish_reason == "length"

    def test_a_limit_of_the_caller_ends_an_answer_that_only_thought(self, build):
        thought = {"type": "thought", "thought": "Hm."}
        text, _, _, sent, agent = _turn(
            build, ("", [CUT_DRAW], "length"), ("More.", [], "stop"), llm_params={"max_tokens": 20}, thoughts=[thought]
        )

        assert (text, len(sent)) == ("", 1)
        assert agent.llm._last_finish_reason == "length"

    def test_text_cut_without_a_call_stays_the_answer(self, build):
        text, events, _, sent, _ = _turn(build, ("Half an ans", [], "length"))

        assert (text, events, len(sent)) == ("Half an ans", [], 1)


@pytest.mark.unit
class TestAStreamThatBreaksOffWithoutAReason:
    """Some OpenAI-compatible servers end a stream with no finish reason at all."""

    def test_a_half_call_is_reported(self):
        text, events, executed, sent, _ = _turn(
            _openai(), ("", [SEARCH, CUT_DRAW], None), ("Fees rose.", [], "stop")
        )

        assert text == "Fees rose."
        assert [name for name, _ in executed] == ["search"]
        assert [e["call_id"] for e in events] == ["c2"]
        assert CUT_OFF_RESULT in str(sent[1])

    @pytest.mark.parametrize("call", [SEARCH, ("c1", "search", "{}"), ("c1", "list", "{}"), ("c1", "list", "")])
    def test_a_whole_call_runs(self, call):
        text, events, executed, _, _ = _turn(_openai(), ("", [call], None), ("Fees rose.", [], "stop"))

        assert (text, events) == ("Fees rose.", [])
        assert [name for name, _ in executed] == [call[1]]


@pytest.mark.unit
@pytest.mark.parametrize("finish", ["stop", "content_filter"])
def test_a_half_call_of_a_failed_model_does_not_reopen_the_fallbacks_answer(finish):
    """The primary broke off inside a call; the fallback's complete answer stands."""
    sent, backup_sent = [], []
    primary = _openai()([], sent)

    def broken(**kwargs):
        yield from list(_openai_chat_events("", [CUT_DRAW], None))[:-1]
        raise RuntimeError("connection lost")

    primary.client.chat.completions.create = broken
    primary._fallback_llm = _openai()([("The fees as text.", [], finish)], backup_sent)

    text, events, executed, _, _ = _turn(lambda _rounds, _sent: primary)

    assert (text, events, executed) == ("The fees as text.", [], [])
    assert len(backup_sent) == 1


@pytest.mark.unit
@pytest.mark.parametrize("args", [{"q": "fees"}, None], ids=["arguments", "no-arguments"])
def test_google_runs_the_whole_calls_of_a_round_the_limit_ended(args):
    """Gemini sends a call whole or not at all, so the calls that arrived are complete."""
    from google.genai import types as genai_types

    from docsgpt.llm.google_ai import GoogleLLM

    call = genai_types.Part(function_call=genai_types.FunctionCall(name="search", args=args))
    answer = genai_types.Part(text="Fees rose.")
    rounds = [(call, "MAX_TOKENS"), (answer, "STOP")]

    def stream(**kwargs):
        part, finish = rounds.pop(0)
        content = genai_types.Content(role="model", parts=[part])
        yield genai_types.GenerateContentResponse(
            candidates=[genai_types.Candidate(content=content, finish_reason=finish)]
        )

    def build(_rounds, _sent):
        llm = GoogleLLM(api_key="key", model_id="m")
        llm.client = MagicMock()
        llm.client.models.generate_content_stream = stream
        return llm

    text, events, executed, _, _ = _turn(build)

    assert text == "Fees rose."
    assert executed == [("search", args or {})]
    assert events == []


@pytest.mark.unit
def test_the_fallback_models_cut_call_is_reported_too():
    """The finish reason is read from the model that answered, not from the primary."""
    backup_sent, sent = [], []
    primary = _openai()([], sent)
    primary.client.chat.completions.create = MagicMock(side_effect=RuntimeError("provider down"))
    primary._fallback_llm = _anthropic([("", [CUT_DRAW], "length"), ("Text.", [], "stop")], backup_sent)

    text, events, executed, _, _ = _turn(lambda _rounds, _sent: primary)

    assert (text, executed) == ("Text.", [])
    assert [e["call_id"] for e in events] == ["c2"]
    assert CUT_OFF_RESULT in str(backup_sent[1])


@pytest.mark.unit
def test_a_cut_responses_call_is_not_chained_onto(monkeypatch):
    """The stored response holds half a call, so the next request sends the whole history instead."""
    monkeypatch.setattr("docsgpt.core.settings.settings.OPENAI_RESPONSES_STORE", True)

    *_, sent, _ = _turn(_openai(flavor="responses"), ("", [CUT_DRAW], "length"), ("Text.", [], "stop"))

    assert not sent[1].get("previous_response_id")
    outputs = [item for item in sent[1]["input"] if item.get("type") == "function_call_output"]
    assert [item["output"] for item in outputs] == [CUT_OFF_RESULT]


@pytest.mark.unit
@pytest.mark.parametrize("limited", [False, True])
@pytest.mark.parametrize("flavor", [None, "responses"])
def test_a_non_streamed_cut_call_reaches_the_loop(flavor, limited):
    """The non-streaming loop reports the cut call and then answers; a limit of the caller ends the answer."""
    call_id, name, arguments = CUT_DRAW
    llm = _openai(flavor=flavor)([], [])
    llm.provider_name = "openai"
    call = _ns(type="function_call", id=call_id, call_id=call_id, name=name, arguments=arguments)
    message = _ns(content=None, tool_calls=[_ns(id=call_id, function=call)])
    answer = _ns(content="Text.", tool_calls=None)
    llm.client.chat.completions.create = MagicMock(
        side_effect=[
            _ns(choices=[_ns(message=message, finish_reason="length")], usage=None),
            _ns(choices=[_ns(message=answer, finish_reason="stop")], usage=None),
        ]
    )
    output = [_ns(type="message", content=[_ns(type="output_text", text="Text.")])]
    llm.client.responses.create = MagicMock(
        side_effect=[
            _ns(id="r1", status="incomplete", incomplete_details=_ns(reason="max_output_tokens"), output=[call]),
            _ns(id="r2", status="completed", output=output),
        ]
    )
    agent, executed = _agent(llm, tools_dict=TOOLS_DICT)
    agent.tools = TOOLS
    agent.llm_params = {"max_tokens": 20} if limited else {}
    messages = [{"role": "user", "content": "q"}]
    handler = LLMHandlerCreator.create_handler("openai")

    first = llm.gen(model="m", messages=messages, tools=TOOLS)
    events, answer = _drain(handler.handle_non_streaming(agent, first, TOOLS_DICT, messages))

    assert (answer, executed) == (None if limited else "Text.", [])
    assert [e["data"]["error"] for e in events] == ([] if limited else [_CUT_OFF_REASON])


@pytest.mark.unit
def test_a_later_turn_may_try_again():
    """The one more try is counted per turn."""
    handler = _ScriptHandler()
    cut = LLMResponse(
        content="",
        tool_calls=[SimpleNamespace(id="c2", name="draw", arguments="{", thought_signature=None, index=None)],
        finish_reason="length",
        raw_response=None,
    )
    for _ in range(2):
        llm = _SeqLLM([])
        llm._last_finish_reason = "length"
        agent, _ = _agent(llm, tools_dict=TOOLS_DICT)
        cut.tool_calls[0].arguments = "{"
        _drain(handler.handle_streaming(agent, iter([cut]), TOOLS_DICT, [{"role": "user", "content": "q"}]))
        assert llm.tools_seen[0] is not None

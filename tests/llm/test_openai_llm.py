import types
from unittest.mock import patch

import pytest
from docsgpt.llm.handlers.openai import OpenAILLMHandler
from docsgpt.llm.openai import OpenAILLM


class FakeChatCompletions:
    def __init__(self):
        self.last_kwargs = None

    class _Msg:
        def __init__(self, content=None, tool_calls=None):
            self.content = content
            self.tool_calls = tool_calls

    class _Delta:
        def __init__(self, content=None, reasoning_content=None, tool_calls=None):
            self.content = content
            self.reasoning_content = reasoning_content
            self.tool_calls = tool_calls

    class _Choice:
        def __init__(
            self,
            content=None,
            delta=None,
            reasoning_content=None,
            tool_calls=None,
            finish_reason="stop",
        ):
            self.message = FakeChatCompletions._Msg(content=content)
            self.delta = FakeChatCompletions._Delta(
                content=delta,
                reasoning_content=reasoning_content,
                tool_calls=tool_calls,
            )
            self.finish_reason = finish_reason

    class _StreamLine:
        def __init__(self, deltas):
            choices = []
            for delta in deltas:
                if isinstance(delta, dict):
                    choices.append(
                        FakeChatCompletions._Choice(
                            delta=delta.get("content"),
                            reasoning_content=delta.get("reasoning_content"),
                            tool_calls=delta.get("tool_calls"),
                            finish_reason=delta.get("finish_reason", "stop"),
                        )
                    )
                else:
                    choices.append(FakeChatCompletions._Choice(delta=delta))
            self.choices = choices

    class _Response:
        def __init__(self, choices=None, lines=None):
            self._choices = choices or []
            self._lines = lines or []

        @property
        def choices(self):
            return self._choices

        def __iter__(self):
            for line in self._lines:
                yield line

    def create(self, **kwargs):
        self.last_kwargs = kwargs
        if not kwargs.get("stream"):
            return FakeChatCompletions._Response(
                choices=[FakeChatCompletions._Choice(content="hello world")]
            )
        return FakeChatCompletions._Response(
            lines=[
                FakeChatCompletions._StreamLine(["part1"]),
                FakeChatCompletions._StreamLine(["part2"]),
            ]
        )


class FakeClient:
    def __init__(self):
        self.chat = types.SimpleNamespace(completions=FakeChatCompletions())


@pytest.fixture
def openai_llm(monkeypatch):
    llm = OpenAILLM(api_key="sk-test", user_api_key=None)
    llm.storage = types.SimpleNamespace(
        get_file=lambda path: types.SimpleNamespace(read=lambda: b"img"),
        file_exists=lambda path: True,
        process_file=lambda path, processor_func, **kwargs: "file_id_123",
    )
    llm.client = FakeClient()
    return llm


@pytest.mark.unit
def test_clean_messages_openai_variants(openai_llm):
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "model", "content": "asst"},
        {
            "role": "user",
            "content": [
                {"text": "hello"},
                {"function_call": {"call_id": "c1", "name": "fn", "args": {"a": 1}}},
                {
                    "function_response": {
                        "call_id": "c1",
                        "name": "fn",
                        "response": {"result": 42},
                    }
                },
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64,AAA"},
                },
            ],
        },
    ]

    cleaned = openai_llm._clean_messages_openai(messages)

    roles = [m["role"] for m in cleaned]
    assert roles.count("assistant") >= 1
    assert any(m["role"] == "tool" for m in cleaned)

    assert any(
        isinstance(m["content"], list)
        and any(
            part.get("type") == "image_url"
            for part in m["content"]
            if isinstance(part, dict)
        )
        for m in cleaned
        if m["role"] == "user"
    )


@pytest.mark.unit
def test_raw_gen_calls_openai_client_and_returns_content(openai_llm):
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hello"},
    ]
    content = openai_llm._raw_gen(
        openai_llm, model="gpt-4o", messages=msgs, stream=False
    )
    assert content == "hello world"

    passed = openai_llm.client.chat.completions.last_kwargs
    assert passed["model"] == "gpt-4o"
    assert isinstance(passed["messages"], list)
    assert passed["stream"] is False


@pytest.mark.unit
@pytest.mark.parametrize(
    "response",
    [
        types.SimpleNamespace(choices=[], usage=None),
        types.SimpleNamespace(
            choices=[types.SimpleNamespace(message=None)], usage=None
        ),
    ],
    ids=["no choices", "null message"],
)
def test_raw_gen_rejects_an_empty_or_filtered_response(openai_llm, response):
    # A provider can answer 200 with no choices, or with a null message when it
    # filters the content. Reading .message.content then raised AttributeError,
    # which the fallback handler read as the model failing.
    with patch.object(
        openai_llm, "_create_with_tool_fallback", return_value=response
    ):
        with pytest.raises(ValueError, match="empty or filtered"):
            openai_llm._raw_gen(
                openai_llm, model="gpt-4o", messages=[{"role": "user", "content": "x"}], stream=False
            )


@pytest.mark.unit
def test_raw_gen_stream_yields_chunks(openai_llm):
    msgs = [
        {"role": "user", "content": "hi"},
    ]
    gen = openai_llm._raw_gen_stream(
        openai_llm, model="gpt", messages=msgs, stream=True
    )
    chunks = list(gen)
    assert "part1" in "".join(chunks)
    assert "part2" in "".join(chunks)


@pytest.mark.unit
def test_raw_gen_stream_emits_thought_events(openai_llm):
    msgs = [{"role": "user", "content": "think first"}]

    openai_llm.client.chat.completions.create = lambda **kwargs: FakeChatCompletions._Response(
        lines=[
            FakeChatCompletions._StreamLine(
                [{"reasoning_content": "internal thought"}]
            ),
            FakeChatCompletions._StreamLine([{"content": "final answer"}]),
            FakeChatCompletions._StreamLine([{"finish_reason": "stop"}]),
        ]
    )

    chunks = list(openai_llm._raw_gen_stream(openai_llm, model="gpt", messages=msgs))

    assert {"type": "thought", "thought": "internal thought"} in chunks
    assert "final answer" in chunks


@pytest.mark.unit
def test_raw_gen_stream_keeps_prefix_like_text_as_answer(openai_llm):
    msgs = [{"role": "user", "content": "return literal marker"}]
    prefixed_answer = "[[DOCSGPT_OPENAI_REASONING]]this is answer text"

    openai_llm.client.chat.completions.create = lambda **kwargs: FakeChatCompletions._Response(
        lines=[
            FakeChatCompletions._StreamLine([{"content": prefixed_answer}]),
            FakeChatCompletions._StreamLine([{"finish_reason": "stop"}]),
        ]
    )

    chunks = list(openai_llm._raw_gen_stream(openai_llm, model="gpt", messages=msgs))

    assert prefixed_answer in chunks
    assert not any(isinstance(chunk, dict) and chunk.get("type") == "thought" for chunk in chunks)


@pytest.mark.unit
def test_prepare_structured_output_format_enforces_required_and_strict(openai_llm):
    schema = {
        "type": "object",
        "properties": {
            "a": {"type": "string"},
            "b": {"type": "number"},
        },
    }
    result = openai_llm.prepare_structured_output_format(schema)
    assert result["type"] == "json_schema"
    js = result["json_schema"]
    assert js["strict"] is True
    assert set(js["schema"]["required"]) == {"a", "b"}
    assert js["schema"]["additionalProperties"] is False


@pytest.mark.unit
def test_prepare_messages_with_attachments_image_and_pdf(openai_llm, monkeypatch):
    monkeypatch.setattr(openai_llm, "_get_base64_image", lambda att: "AAA=")
    monkeypatch.setattr(openai_llm, "_upload_file_to_openai", lambda att: "file_xyz")

    messages = [{"role": "user", "content": "Hi"}]
    attachments = [
        {"path": "/tmp/img.png", "mime_type": "image/png"},
        {"path": "/tmp/doc.pdf", "mime_type": "application/pdf"},
    ]
    out = openai_llm.prepare_messages_with_attachments(messages, attachments)

    user_msg = next(m for m in out if m["role"] == "user")
    assert isinstance(user_msg["content"], list)
    types_in_content = [
        p.get("type") for p in user_msg["content"] if isinstance(p, dict)
    ]
    assert "image_url" in types_in_content or any(
        isinstance(p, dict) and p.get("image_url") for p in user_msg["content"]
    )
    assert any(
        isinstance(p, dict) and p.get("file", {}).get("file_id") == "file_xyz"
        for p in user_msg["content"]
    )


# ── Mistral reasoning models on the chat-completions wire ────────────────
# Chunk shapes are verbatim from a probe of mistral-large-4-latest on Azure
# AI Foundry (2026-11-20); Mistral's own API uses the same message schema.


def _mistral_chunk(delta, finish_reason=None):
    """A ``ChatCompletionChunk`` built the way the OpenAI SDK parses one off the wire."""
    from openai._models import construct_type
    from openai.types.chat import ChatCompletionChunk

    return construct_type(
        type_=ChatCompletionChunk,
        value={
            "id": "chunk",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "mistral-large-4-latest",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        },
    )


def _thinking(text, closed=True):
    part = {"type": "thinking", "thinking": [{"type": "text", "text": text}]}
    if closed:
        part["closed"] = True
    return part


@pytest.mark.unit
def test_raw_gen_stream_reads_typed_content_parts(openai_llm):
    # Thinking arrives as typed parts in delta.content, and the chunk that
    # closes it can also hold the answer's first words: both must come out,
    # the thought first.
    openai_llm.client.chat.completions.create = lambda **kwargs: iter([
        _mistral_chunk({"content": [_thinking("The user is asking")]}),
        _mistral_chunk({"content": [_thinking(" for", closed=False)]}),
        _mistral_chunk({"content": [_thinking(" three words."), {"type": "text", "text": "Hi there"}]}),
        _mistral_chunk({"content": " friend."}),
        _mistral_chunk({"content": ""}, finish_reason="stop"),
    ])

    chunks = list(openai_llm._raw_gen_stream(openai_llm, model="mistral", messages=[{"role": "user", "content": "hi"}]))

    assert chunks == [
        {"type": "thought", "thought": "The user is asking"},
        {"type": "thought", "thought": " for"},
        {"type": "thought", "thought": " three words."},
        "Hi there",
        " friend.",
    ]
    assert openai_llm._stream_reached_finish is True


@pytest.mark.unit
def test_raw_gen_stream_reads_parts_given_as_objects(openai_llm):
    # A client that types the parts hands objects rather than dicts; parts of
    # a kind that is neither thinking nor text are not answer text.
    parts = [
        types.SimpleNamespace(type="thinking", thinking=[types.SimpleNamespace(type="text", text="hmm")]),
        types.SimpleNamespace(type="image_url", image_url={"url": "data:image/png;base64,AAA"}),
        types.SimpleNamespace(type="text", text="answer"),
    ]
    openai_llm.client.chat.completions.create = lambda **kwargs: FakeChatCompletions._Response(
        lines=[FakeChatCompletions._StreamLine([{"content": parts, "finish_reason": None}])]
    )

    chunks = list(openai_llm._raw_gen_stream(openai_llm, model="mistral", messages=[{"role": "user", "content": "hi"}]))

    assert chunks == [{"type": "thought", "thought": "hmm"}, "answer"]


@pytest.mark.unit
def test_raw_gen_stream_hands_on_a_tool_call_chunk_without_its_parts(openai_llm):
    # The handler reads a yielded choice's content as answer text, so the
    # parts already surfaced must not reach it a second time (as a list).
    call = {"index": 0, "id": "call_1", "type": "function", "function": {"name": "search", "arguments": "{}"}}
    openai_llm.client.chat.completions.create = lambda **kwargs: iter([
        _mistral_chunk({"content": [_thinking("look it up")], "tool_calls": [call]}),
        _mistral_chunk({"content": ""}, finish_reason="tool_calls"),
    ])

    chunks = list(openai_llm._raw_gen_stream(openai_llm, model="mistral", messages=[{"role": "user", "content": "hi"}]))

    assert chunks[0] == {"type": "thought", "thought": "look it up"}
    choice = chunks[1]
    assert choice.delta.tool_calls[0].function.name == "search"
    assert choice.delta.content is None
    assert chunks[2].finish_reason == "tool_calls"


@pytest.mark.unit
def test_raw_gen_stream_keeps_the_tool_calls_and_finish_of_a_chunk_with_answer_parts(openai_llm):
    # Answer text in typed parts must not cost the chunk its tool calls or its
    # finish reason.
    call = {"index": 0, "id": "call_1", "type": "function", "function": {"name": "search", "arguments": "{}"}}
    openai_llm.client.chat.completions.create = lambda **kwargs: iter([
        _mistral_chunk(
            {"content": [_thinking("look it up"), {"type": "text", "text": "Checking."}], "tool_calls": [call]},
            finish_reason="tool_calls",
        ),
    ])

    chunks = list(openai_llm._raw_gen_stream(openai_llm, model="mistral", messages=[{"role": "user", "content": "hi"}]))

    assert chunks[:2] == [{"type": "thought", "thought": "look it up"}, "Checking."]
    assert len(chunks) == 3
    assert chunks[2].delta.tool_calls[0].function.name == "search"
    assert chunks[2].delta.content is None
    assert openai_llm._stream_reached_finish is True
    assert openai_llm._last_finish_reason == "tool_calls"


@pytest.mark.unit
def test_raw_gen_stream_keeps_the_finish_of_a_chunk_with_answer_text(openai_llm):
    # vLLM and Gemini's OpenAI-compatible endpoint send the last text delta
    # and ``finish_reason`` in the same chunk; a truncated answer must still
    # report ``length`` instead of falling back to ``stop``.
    openai_llm.client.chat.completions.create = lambda **kwargs: iter([
        _mistral_chunk({"content": "Partial "}),
        _mistral_chunk({"content": "answer"}, finish_reason="length"),
    ])

    chunks = list(openai_llm._raw_gen_stream(openai_llm, model="gpt", messages=[{"role": "user", "content": "hi"}]))

    assert chunks == ["Partial ", "answer"]
    assert openai_llm._stream_reached_finish is True
    assert openai_llm._last_finish_reason == "length"


@pytest.mark.unit
def test_raw_gen_stream_keeps_the_tool_calls_of_a_chunk_with_answer_text(openai_llm):
    call = {"index": 0, "id": "call_1", "type": "function", "function": {"name": "search", "arguments": "{}"}}
    openai_llm.client.chat.completions.create = lambda **kwargs: iter([
        _mistral_chunk({"content": "Checking.", "tool_calls": [call]}, finish_reason="tool_calls"),
    ])

    chunks = list(openai_llm._raw_gen_stream(openai_llm, model="gpt", messages=[{"role": "user", "content": "hi"}]))

    assert chunks[0] == "Checking."
    assert len(chunks) == 2
    assert chunks[1].delta.tool_calls[0].function.name == "search"
    assert chunks[1].delta.content is None
    assert openai_llm._last_finish_reason == "tool_calls"


@pytest.mark.unit
def test_raw_gen_stream_drops_reasoning_already_sent_with_text_and_a_tool_call(openai_llm):
    # Reasoning, answer text and a tool call can share one chunk. The
    # reasoning is yielded as a thought, then the choice is forwarded for
    # the tool call. Leaving ``reasoning_content`` on that delta makes the
    # handler append it again ("thinkthink") for DeepSeek-style providers.
    call = {"index": 0, "id": "call_1", "type": "function", "function": {"name": "search", "arguments": "{}"}}
    openai_llm.client.chat.completions.create = lambda **kwargs: iter([
        _mistral_chunk(
            {"content": "Checking.", "reasoning_content": "think", "tool_calls": [call]},
            finish_reason="tool_calls",
        ),
    ])

    chunks = list(openai_llm._raw_gen_stream(openai_llm, model="gpt", messages=[{"role": "user", "content": "hi"}]))

    assert chunks[0] == {"type": "thought", "thought": "think"}
    assert chunks[1] == "Checking."
    assert len(chunks) == 3
    assert chunks[2].delta.tool_calls[0].function.name == "search"
    assert chunks[2].delta.content is None
    assert OpenAILLM._extract_reasoning_text(chunks[2].delta) == ""
    assert openai_llm._last_finish_reason == "tool_calls"


@pytest.mark.unit
def test_raw_gen_stream_keeps_the_finish_reason_of_a_text_chunk(openai_llm):
    # The last frame can hold both the answer's final words and why it ended;
    # the cache and the fallback read that reason, so the text must not cost it.
    openai_llm.client.chat.completions.create = lambda **kwargs: iter([
        _mistral_chunk({"content": "half an "}),
        _mistral_chunk({"content": "answer"}, finish_reason="length"),
    ])

    chunks = list(openai_llm._raw_gen_stream(openai_llm, model="mistral", messages=[{"role": "user", "content": "hi"}]))

    assert chunks == ["half an ", "answer"]
    assert openai_llm._last_finish_reason == "length"
    assert openai_llm._stream_reached_finish is True


def _history_with_thoughts():
    return [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a1", "reasoning_content": "thought 1"},
        {"role": "user", "content": "q2"},
        {
            "role": "assistant",
            "content": None,
            "reasoning_content": "thought 2",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "result"},
        {"role": "assistant", "content": [{"type": "text", "text": "a2"}], "reasoning_content": "thought 3"},
        {"role": "user", "content": "q3"},
    ]


@pytest.mark.unit
@pytest.mark.parametrize("capabilities", ["none", "default"])
def test_clean_messages_keeps_reasoning_content_by_default(openai_llm, capabilities):
    # DeepSeek thinking mode refuses a tool-call turn without its reasoning.
    from docsgpt.core.model_settings import ModelCapabilities

    openai_llm.capabilities = None if capabilities == "none" else ModelCapabilities()

    cleaned = openai_llm._clean_messages_openai(_history_with_thoughts())

    sent = [m.get("reasoning_content") for m in cleaned if m["role"] == "assistant"]
    assert sent == ["thought 1", "thought 2", "thought 3"]


@pytest.mark.unit
def test_clean_messages_drops_reasoning_content_for_a_model_that_refuses_it(openai_llm):
    # Mistral answers an assistant message carrying reasoning_content with a
    # 422 ("Extra inputs are not permitted").
    from docsgpt.core.model_settings import ModelCapabilities

    openai_llm.capabilities = ModelCapabilities(send_reasoning_content=False)

    cleaned = openai_llm._clean_messages_openai(_history_with_thoughts())

    assistants = [m for m in cleaned if m["role"] == "assistant"]
    assert len(assistants) == 3
    assert not any("reasoning_content" in m for m in assistants)
    assert [m["content"] for m in assistants] == ["a1", None, [{"type": "text", "text": "a2"}]]


@pytest.mark.unit
def test_raw_gen_stream_sends_no_reasoning_content_to_a_model_that_refuses_it(openai_llm):
    from docsgpt.core.model_settings import ModelCapabilities

    openai_llm.capabilities = ModelCapabilities(send_reasoning_content=False)
    sent = {}

    def create(**kwargs):
        sent.update(kwargs)
        return iter([_mistral_chunk({"content": "ok"}, finish_reason="stop")])

    openai_llm.client.chat.completions.create = create

    assert list(openai_llm._raw_gen_stream(openai_llm, model="mistral", messages=_history_with_thoughts())) == ["ok"]
    assert not any("reasoning_content" in m for m in sent["messages"])


def _refusal_message(refusal="I can't help with that."):
    return types.SimpleNamespace(content=None, refusal=refusal, tool_calls=None)


@pytest.mark.unit
def test_raw_gen_returns_the_refusal_text(openai_llm):
    choice = types.SimpleNamespace(message=_refusal_message(), finish_reason="stop")
    openai_llm.client.chat.completions.create = lambda **_: types.SimpleNamespace(
        choices=[choice]
    )

    result = openai_llm._raw_gen(openai_llm, model="gpt", messages=[{"role": "user", "content": "hi"}])

    assert result == "I can't help with that."


@pytest.mark.unit
def test_parse_response_reads_a_refusal_as_the_answer():
    choice = types.SimpleNamespace(message=_refusal_message(), finish_reason="stop")

    parsed = OpenAILLMHandler().parse_response(choice)

    assert parsed.content == "I can't help with that."


@pytest.mark.unit
def test_raw_gen_stream_yields_refusal_deltas(openai_llm):
    def _line(refusal, finish_reason=None):
        delta = types.SimpleNamespace(content=None, refusal=refusal, tool_calls=None)
        return types.SimpleNamespace(
            choices=[types.SimpleNamespace(delta=delta, finish_reason=finish_reason)]
        )

    openai_llm.client.chat.completions.create = lambda **_: iter(
        [_line("I can't "), _line("help."), _line(None, "stop")]
    )

    chunks = list(
        openai_llm._raw_gen_stream(openai_llm, model="gpt", messages=[{"role": "user", "content": "hi"}])
    )

    assert chunks == ["I can't ", "help."]


def _stream_one_delta(llm, finish_reason="stop", **fields):
    """Stream a single delta and return everything the generator yields."""
    delta = types.SimpleNamespace(**{"tool_calls": None, **fields})
    line = types.SimpleNamespace(
        choices=[types.SimpleNamespace(delta=delta, finish_reason=finish_reason)]
    )
    llm.client.chat.completions.create = lambda **_: iter([line])
    return list(
        llm._raw_gen_stream(llm, model="gpt", messages=[{"role": "user", "content": "hi"}])
    )


@pytest.mark.unit
@pytest.mark.parametrize("content", ["Answer", [{"type": "text", "text": "Answer"}]])
def test_raw_gen_stream_prefers_content_over_a_refusal(openai_llm, content):
    assert _stream_one_delta(openai_llm, content=content, refusal="No") == ["Answer"]


@pytest.mark.unit
@pytest.mark.parametrize("content, text", [("Answer", "Answer"), (None, "No")])
def test_forwarded_tool_call_choice_does_not_repeat_the_refusal(openai_llm, content, text):
    call = types.SimpleNamespace(
        id="call_1",
        index=0,
        function=types.SimpleNamespace(name="search", arguments='{"q": "x"}'),
    )

    answer, choice = _stream_one_delta(
        openai_llm, finish_reason="tool_calls", content=content, refusal="No", tool_calls=[call]
    )
    parsed = OpenAILLMHandler().parse_response(choice)

    assert answer == text
    assert not parsed.content
    assert parsed.finish_reason == "tool_calls"
    [tool_call] = parsed.tool_calls
    assert (tool_call.id, tool_call.name, tool_call.arguments, tool_call.index) == (
        "call_1",
        "search",
        '{"q": "x"}',
        0,
    )

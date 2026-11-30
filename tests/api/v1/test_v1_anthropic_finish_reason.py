"""Expose Anthropic context-window truncation in Chat Completions responses."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from flask import Flask

from docsgpt.api.v1.routes import _V1AnswerHelper, _non_stream_response, _stream_response
from docsgpt.llm.anthropic import AnthropicLLM

pytestmark = pytest.mark.unit


@pytest.fixture
def truncated_completion(monkeypatch):
    monkeypatch.setattr("docsgpt.llm.anthropic.Anthropic", MagicMock())
    monkeypatch.setattr("docsgpt.llm.anthropic.StorageCreator.get_storage", MagicMock())
    llm = AnthropicLLM(api_key="test-key")
    llm.anthropic.messages.create.return_value = iter(
        [
            SimpleNamespace(
                type="content_block_delta",
                delta=SimpleNamespace(type="text_delta", text="Partial answer"),
            ),
            SimpleNamespace(
                type="message_delta",
                delta=SimpleNamespace(stop_reason="model_context_window_exceeded"),
            ),
        ]
    )

    def complete_stream(**kwargs):
        for text in kwargs["agent"].llm._raw_gen_stream(
            llm, model="claude-test", messages=[{"role": "user", "content": "q"}]
        ):
            yield f"data: {json.dumps({'type': 'answer', 'answer': text})}\n\n"
        yield 'data: {"type": "end"}\n\n'

    helper = _V1AnswerHelper()
    monkeypatch.setattr(helper, "complete_stream", complete_stream)
    processor = MagicMock(conversation_id=None, agent_config={})
    return helper, "q", SimpleNamespace(llm=llm), processor, "my-agent", None, False, "hidden"


def test_context_window_stop_is_length_in_json(truncated_completion):
    with Flask(__name__).test_request_context():
        response = _non_stream_response(*truncated_completion)

    assert response.status_code == 200
    (choice,) = response.get_json()["choices"]
    assert choice["message"]["content"] == "Partial answer"
    assert choice["finish_reason"] == "length"


def test_context_window_stop_is_length_in_sse(truncated_completion):
    frames = list(_stream_response(*truncated_completion))
    assert frames[-1] == "data: [DONE]\n\n"
    chunks = [json.loads(frame.removeprefix("data: ")) for frame in frames[:-1]]
    choices = [choice for chunk in chunks for choice in chunk["choices"]]

    assert "".join(choice["delta"].get("content", "") for choice in choices) == "Partial answer"
    assert [choice["finish_reason"] for choice in choices if choice["finish_reason"]] == ["length"]

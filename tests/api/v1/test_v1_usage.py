"""``/v1`` reports a turn's usage last, and counts every node of a workflow agent."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from flask import Flask

from docsgpt.agents.workflow_agent import WorkflowAgent
from docsgpt.api.v1.routes import _V1AnswerHelper, _non_stream_response, _response_usage, _stream_response

pytestmark = pytest.mark.unit


def _workflow_agent() -> WorkflowAgent:
    """A workflow agent whose own LLM made one call and whose nodes made more."""
    agent = WorkflowAgent.__new__(WorkflowAgent)
    agent.llm = SimpleNamespace(
        token_usage={"prompt_tokens": 10, "generated_tokens": 2},
        answered_by=[],
        _last_finish_reason="stop",
    )
    agent._engine = SimpleNamespace(node_token_usage={"prompt_tokens": 300, "generated_tokens": 40})
    return agent


def _helper(script):
    def complete_stream(**_kwargs):
        for event in script:
            yield f"data: {json.dumps(event)}\n\n"

    helper = _V1AnswerHelper()
    helper.complete_stream = complete_stream
    return helper


def _processor():
    return MagicMock(conversation_id=None, agent_config={})


def _stream_frames(agent, script):
    raw = _stream_response(
        _helper(script), "q", agent, _processor(), "my-agent", None, False, "hidden", include_usage=True
    )
    frames = []
    for chunk in raw:
        body = chunk[len("data: "):].strip()
        frames.append("[DONE]" if body == "[DONE]" else json.loads(body))
    return frames


def test_stream_sends_finish_then_usage_then_done():
    agent = SimpleNamespace(
        llm=SimpleNamespace(
            token_usage={"prompt_tokens": 7, "generated_tokens": 3}, answered_by=[], _last_finish_reason="stop"
        )
    )
    frames = _stream_frames(agent, [{"type": "answer", "answer": "Hi"}, {"type": "end"}])

    assert frames[-1] == "[DONE]"
    usage, finish = frames[-2], frames[-3]
    assert usage["choices"] == []
    assert usage["usage"] == {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}
    assert finish["choices"][0]["finish_reason"] == "stop"
    assert sum(1 for frame in frames if isinstance(frame, dict) and "usage" in frame) == 1


def test_response_usage_counts_a_workflow_agents_nodes():
    assert _response_usage(_workflow_agent()) == {
        "prompt_tokens": 310,
        "completion_tokens": 42,
        "total_tokens": 352,
    }


def test_stream_usage_counts_a_workflow_agents_nodes():
    frames = _stream_frames(_workflow_agent(), [{"type": "answer", "answer": "Done"}, {"type": "end"}])

    assert frames[-2]["usage"]["total_tokens"] == 352


def test_non_stream_usage_counts_a_workflow_agents_nodes():
    helper = _helper([{"type": "answer", "answer": "Done"}, {"type": "end"}])
    with Flask(__name__).test_request_context():
        response = _non_stream_response(helper, "q", _workflow_agent(), _processor(), "my-agent", None, False, "hidden")

    assert response.get_json()["usage"]["total_tokens"] == 352

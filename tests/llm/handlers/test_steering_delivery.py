"""Steering delivery at handler checkpoints and finalization."""

from unittest.mock import patch

import pytest

from docsgpt.activity.steering import SteeringClose, SteeringEntry
from docsgpt.llm.handlers.base import LLMResponse

from tests.llm.handlers.test_finalize_message_role import (
    _drain,
    _fake_agent,
    _FakeLLM,
    _ScriptHandler,
    _stop_response,
    _tool_call_response,
)


def _agent(llm):
    """Give the scripted agent a reserved message and one available tool."""
    agent = _fake_agent(llm)
    agent.tool_executor.message_id = "message-1"
    agent.tools = [{"type": "function"}]
    return agent


def _messages():
    """Return the model's initial conversation history."""
    return [{"role": "system", "content": "base"}, {"role": "user", "content": "question"}]


@pytest.mark.parametrize("streaming", [True, False], ids=["streaming", "non_streaming"])
def test_steering_after_tools_reaches_the_next_model_decision(streaming):
    """A checkpoint delivers one accepted instruction before the next decision."""
    final = LLMResponse(content="done", tool_calls=[], finish_reason="stop", raw_response=None)
    llm = _FakeLLM(next_stream=["done", _stop_response()], gen_responses=[final])
    agent = _agent(llm)
    handler = _ScriptHandler()
    messages = _messages()
    with patch(
        "docsgpt.activity.steering.take_steering_instructions", return_value=[SteeringEntry("use blue", "s1")]
    ) as take, patch(
        "docsgpt.activity.steering.close_steering", return_value=SteeringClose(confirmed=True)
    ) as close:
        if streaming:
            events, _ = _drain(handler.handle_streaming(agent, iter([_tool_call_response()]), {}, messages))
            sent = llm.gen_stream_messages_seen[0]
            assert "done" in events
        else:
            events, answer = _drain(handler.handle_non_streaming(agent, _tool_call_response(), {}, messages))
            sent = llm.gen_messages_seen[0]
            assert answer == "done"
    assert {"type": "steering", "instruction": "use blue", "steering_id": "s1"} in events
    assert any(message["role"] == "user" and "use blue" in message["content"] for message in sent)
    take.assert_called_once_with("message-1")
    close.assert_called_once_with("message-1")


@pytest.mark.parametrize("streaming", [True, False], ids=["streaming", "non_streaming"])
def test_final_close_delivers_pending_steering_without_tools(streaming):
    """Finalization drains a late instruction and makes one tool-less decision."""
    revised = LLMResponse(content="revised", tool_calls=[], finish_reason="stop", raw_response=None)
    llm = _FakeLLM(next_stream=["revised", _stop_response()], gen_responses=[revised])
    agent = _agent(llm)
    handler = _ScriptHandler()
    messages = _messages()
    close_results = [
        SteeringClose(confirmed=True, instructions=[SteeringEntry("add a table", "s2")]),
        SteeringClose(confirmed=True),
    ]
    with patch("docsgpt.activity.steering.close_steering", side_effect=close_results) as close:
        if streaming:
            events, _ = _drain(handler.handle_streaming(agent, iter(["draft", _stop_response()]), {}, messages))
            sent = llm.gen_stream_messages_seen[0]
            assert "revised" in events
            assert llm.gen_stream_tools_seen == [None]
            assert close.call_count == 2  # The recursive final response also closes its queue.
        else:
            initial = LLMResponse(content="draft", tool_calls=[], finish_reason="stop", raw_response=None)
            events, answer = _drain(handler.handle_non_streaming(agent, initial, {}, messages))
            sent = llm.gen_messages_seen[0]
            assert answer == "revised"
            assert llm.gen_tools_seen == [None]
            close.assert_called_once_with("message-1")
    assert {"type": "steering", "instruction": "add a table", "steering_id": "s2"} in events
    assert any(message["role"] == "user" and "add a table" in message["content"] for message in sent)


def test_blocked_question_reports_accepted_steering_without_claiming_delivery():
    """A blocked terminal turn must not report a discarded model result as applied."""
    llm = _FakeLLM(gen_responses=[])
    agent = _agent(llm)
    handler = _ScriptHandler()
    messages = _messages()
    close_result = SteeringClose(confirmed=True, instructions=[SteeringEntry("use blue", "s3")])

    with patch("docsgpt.activity.steering.close_steering", return_value=close_result):
        events = list(handler._incorporate_steering_on_block(agent, messages))

    assert events == [{
        "type": "steering",
        "instruction": "use blue",
        "steering_id": "s3",
        "status": "not_applied",
    }]
    assert llm.gen_messages_seen == []
    assert messages == _messages()

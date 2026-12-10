"""Steering delivery at handler checkpoints and finalization."""

import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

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
    """Enable steering for the scripted agent's reserved message."""
    agent = _fake_agent(llm)
    agent.tool_executor.message_id = "message-1"
    agent.tool_executor.steering_enabled = True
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
    close_result = SteeringClose(confirmed=True, instructions=[SteeringEntry("add a table", "s2")])
    with patch("docsgpt.activity.steering.close_steering", return_value=close_result) as close:
        if streaming:
            events, _ = _drain(handler.handle_streaming(agent, iter(["draft", _stop_response()]), {}, messages))
            sent = llm.gen_stream_messages_seen[0]
            assert [event for event in events if isinstance(event, str)] == ["revised"]
            assert llm.gen_stream_tools_seen == [None]
            close.assert_called_once_with("message-1")
        else:
            initial = LLMResponse(content="draft", tool_calls=[], finish_reason="stop", raw_response=None)
            events, answer = _drain(handler.handle_non_streaming(agent, initial, {}, messages))
            sent = llm.gen_messages_seen[0]
            assert answer == "revised"
            assert llm.gen_tools_seen == [None]
            close.assert_called_once_with("message-1")
    assert {"type": "steering", "instruction": "add a table", "steering_id": "s2"} in events
    assert sent[-2] == {"role": "assistant", "content": "draft"}
    assert sent[-1]["role"] == "user" and "add a table" in sent[-1]["content"]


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
        "instruction": "",
        "steering_id": "s3",
        "status": "not_applied",
    }]
    assert llm.gen_messages_seen == []
    assert messages == _messages()


@pytest.mark.parametrize("streaming", [True, False])
def test_late_steering_preserves_single_structured_document(streaming):
    """The revision sees the full draft and retains the provider response format."""
    draft = '{"color":"red"}'
    revised = '{"color":"blue"}'
    options = {"response_format": {"type": "json_object"}}
    llm = _FakeLLM()
    llm.gen_stream = Mock(return_value=iter([revised[:8], revised[8:], _stop_response()]))
    llm.gen = Mock(return_value=LLMResponse(revised, [], "stop", None))
    agent = _agent(llm)
    agent.json_object = True
    agent._structured_output_options = lambda: options
    handler = _ScriptHandler()
    with patch("docsgpt.activity.steering.close_steering", return_value=SteeringClose(
        confirmed=True, instructions=[SteeringEntry("use blue", "s1")]
    )):
        if streaming:
            events, _ = _drain(handler.handle_streaming(agent, iter([draft, _stop_response()]), {}, _messages()))
            answer = "".join(event for event in events if isinstance(event, str))
            provider = llm.gen_stream
        else:
            _, answer = _drain(
                handler.handle_non_streaming(agent, LLMResponse(draft, [], "stop", None), {}, _messages())
            )
            provider = llm.gen
    assert json.loads(answer) == {"color": "blue"}
    assert provider.call_args.kwargs["messages"][-2] == {"role": "assistant", "content": draft}
    assert provider.call_args.kwargs["response_format"] == options["response_format"]


@pytest.mark.parametrize("case", ["allowed", "redacted", "blocked", "error"])
def test_steering_uses_the_agent_input_guard(case):
    """Guard a late instruction exactly once before either delivery or rejection."""
    llm = _FakeLLM(next_stream=["revised", _stop_response()])
    agent = _agent(llm)
    instruction = "sensitive instruction"
    agent.apply_input_guardrails = Mock(return_value=(
        "[redacted]" if case == "redacted" else instruction,
        SimpleNamespace(blocked=case == "blocked"),
    ))
    if case == "error":
        agent.apply_input_guardrails.side_effect = RuntimeError("guard down")
    result = SteeringClose(confirmed=True, instructions=[SteeringEntry(instruction, "s1")])
    with patch("docsgpt.activity.steering.close_steering", return_value=result):
        events, _ = _drain(
            _ScriptHandler().handle_streaming(agent, iter(["draft", _stop_response()]), {}, _messages())
        )
    agent.apply_input_guardrails.assert_called_once_with(instruction)
    status = next(event for event in events if isinstance(event, dict) and event.get("type") == "steering")
    assert status["steering_id"] == "s1"
    if case in ("blocked", "error"):
        assert status["status"] == "not_applied"
        assert status["instruction"] == ""
        assert not llm.gen_stream_messages_seen
        assert "draft" in events
    else:
        expected = "[redacted]" if case == "redacted" else instruction
        assert expected in llm.gen_stream_messages_seen[0][-1]["content"]
        assert status["instruction"] == expected
        assert "status" not in status


@pytest.mark.parametrize("enabled", [True, False])
def test_redis_outage_does_not_invalidate_the_answer(enabled):
    """Both the tool checkpoint and the final close tolerate unavailable Redis."""
    from redis import ConnectionError

    llm = _FakeLLM(next_stream=["done", _stop_response()])
    agent = _agent(llm)
    agent.tool_executor.steering_enabled = enabled
    client = Mock()
    client.eval.side_effect = ConnectionError("redis offline")
    with patch("docsgpt.activity.steering._steering_redis", return_value=client):
        events, _ = _drain(
            _ScriptHandler().handle_streaming(agent, iter([_tool_call_response()]), {}, _messages())
        )
    assert "done" in events
    assert not any(isinstance(event, dict) and event.get("type") == "steering" for event in events)
    assert client.eval.call_count == (4 if enabled else 0)


def test_pre_dispatch_context_rejection_reports_steering_not_applied():
    """No applied event precedes context enforcement."""
    agent = _agent(_FakeLLM())
    agent._enforce_context_window = Mock(side_effect=ValueError("context limit"))
    with patch("docsgpt.activity.steering.close_steering", return_value=SteeringClose(
        confirmed=True, instructions=[SteeringEntry("extra", "s1")]
    )):
        stream = _ScriptHandler().handle_streaming(agent, iter(["draft", _stop_response()]), {}, _messages())
        assert next(stream)["status"] == "not_applied"
        with pytest.raises(ValueError, match="context limit"):
            next(stream)
    assert not agent.llm.gen_stream_messages_seen


def test_workflow_nodes_read_without_closing_the_run_queue():
    """A second node can incorporate an instruction accepted after the first."""
    agent = _agent(_FakeLLM(next_stream=["revised", _stop_response()]))
    agent.tool_executor.workflow_steering = True
    with patch(
        "docsgpt.activity.steering.take_steering_instructions",
        side_effect=[[], [SteeringEntry("second node", "s1")]],
    ), patch("docsgpt.activity.steering.close_steering") as close:
        first, _ = _drain(_ScriptHandler().handle_streaming(agent, iter(["first"]), {}, _messages()))
        second, _ = _drain(_ScriptHandler().handle_streaming(agent, iter(["second"]), {}, _messages()))
    assert "first" in first
    assert "revised" in second
    assert "second node" in agent.llm.gen_stream_messages_seen[0][-1]["content"]
    close.assert_not_called()


@pytest.mark.parametrize("outcome", ["waiting", "complete", "failure"])
def test_workflow_owns_steering_lifecycle(outcome):
    """Run-level completion and failure clean up, while a pause retains work."""
    from docsgpt.activity.steering import SteeringReader
    from docsgpt.agents.workflow_agent import WorkflowAgent

    workflow = object.__new__(WorkflowAgent)
    workflow.tool_executor = SimpleNamespace(
        message_id="workflow", steering_enabled=True, steering_reader=SteeringReader()
    )
    workflow.bind_guardrail_log_context = Mock()

    def workflow_events(query, log_context):
        workflow._engine = SimpleNamespace(paused={} if outcome == "waiting" else None)
        yield {"type": "workflow_run"}
        if outcome == "failure":
            raise RuntimeError("node failed")

    workflow._gen_workflow = workflow_events
    with patch("docsgpt.activity.steering.close_steering") as close, patch(
        "docsgpt.activity.steering.discard_steering"
    ) as discard:
        close.return_value = SteeringClose(
            confirmed=True, instructions=[SteeringEntry("too late", "s1")]
        )
        stream = WorkflowAgent.gen.__wrapped__(workflow, "question")
        assert next(stream) == {"type": "workflow_run"}
        close.assert_not_called()
        discard.assert_not_called()

        if outcome == "failure":
            with pytest.raises(RuntimeError, match="node failed"):
                next(stream)
            discard.assert_called_once_with("workflow")
            close.assert_not_called()
        elif outcome == "waiting":
            assert list(stream) == []
            close.assert_not_called()
            discard.assert_not_called()
        else:
            events = list(stream)
            close.assert_called_once_with("workflow", reader=workflow.tool_executor.steering_reader)
            discard.assert_not_called()
            assert events == [{"type": "steering", "steering_id": "s1", "instruction": "", "status": "not_applied"}]


def test_reasoning_only_revision_recovers_without_tools():
    """Recovery after a late steering revision cannot restart the tool loop."""
    llm = _FakeLLM()
    llm.gen_stream = Mock(side_effect=[
        iter([{"type": "thought", "thought": "Thinking"}, _stop_response()]),
        iter(["revised", _stop_response()]),
    ])
    result = SteeringClose(confirmed=True, instructions=[SteeringEntry("extra", "s1")])
    with patch("docsgpt.activity.steering.close_steering", return_value=result):
        events, _ = _drain(
            _ScriptHandler().handle_streaming(_agent(llm), iter(["draft", _stop_response()]), {}, _messages())
        )
    assert [event for event in events if isinstance(event, str)] == ["revised"]
    assert [call.kwargs["tools"] for call in llm.gen_stream.call_args_list] == [None, None]

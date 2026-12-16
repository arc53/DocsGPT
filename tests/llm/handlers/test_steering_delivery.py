"""Steering delivery at handler checkpoints and finalization."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from docsgpt.activity.steering import SteeringClose, SteeringEntry
from docsgpt.core.run_budget import RoundDeferred, StreamCancelled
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


@pytest.mark.fresh_db
def test_durable_checkpoint_delivers_and_journals_once(flask_app, pg_engine, monkeypatch):
    """A committed steer reaches the real streaming handler's next tool round."""
    from flask import request

    from docsgpt.activity.steering import SteeringReader
    from docsgpt.api.user.activity.routes import MessageSteer
    from docsgpt.storage.db.repositories.conversations import ConversationsRepository
    from docsgpt.storage.db.repositories.message_events import MessageEventsRepository
    from docsgpt.storage.db.repositories.steering import SteeringRepository
    from docsgpt.streaming.message_journal import BatchedJournalWriter

    monkeypatch.setattr("docsgpt.storage.db.session.get_engine", lambda: pg_engine)
    with pg_engine.begin() as conn:
        repo = ConversationsRepository(conn)
        conversation = repo.create("u", "chat")
        message = repo.reserve_message(
            str(conversation["id"]), prompt="question", placeholder_response="",
            metadata={"steering_supported": True},
        )
    message_id = str(message["id"])
    with flask_app.test_request_context(
        method="POST", json={"instruction": "use blue", "steering_id": "s1"},
    ):
        request.decoded_token = {"sub": "u"}
        assert MessageSteer().post(message_id).status_code == 202
        assert MessageSteer().post(message_id).status_code == 202

    model = _FakeLLM(next_stream=["done", _stop_response()])
    agent = _agent(model)
    agent.tool_executor.message_id = message_id
    reader = agent.tool_executor.steering_reader = SteeringReader(durable=True)
    writer = BatchedJournalWriter(message_id, require_ordered_commit=True)
    streamed = _ScriptHandler().handle_streaming(agent, iter([_tool_call_response()]), {}, _messages())
    outcomes = []
    for seq, event in enumerate(streamed):
        if isinstance(event, dict) and event.get("type") == "steering":
            writer.record(seq, "steering", event)
            assert writer.flush()
            reader.unreported.pop(0)
            outcomes.append(event)

    assert outcomes == [{"type": "steering", "steering_id": "s1", "instruction": "use blue"}]
    assert sum(
        message["role"] == "user" and "use blue" in (message.get("content") or "")
        for message in model.gen_stream_messages_seen[0]
    ) == 1
    with pg_engine.begin() as conn:
        assert MessageEventsRepository(conn).steering_outcomes(message_id) == outcomes
        assert SteeringRepository(conn).close(message_id) == []


def _watching_stream(events, on_more):
    """Yield ``events``, calling ``on_more`` when the model produces past the first.

    The handler consumes the provider stream to exhaustion, so the test proves
    progressive delivery by pulling the *handler's* output lazily: the second
    provider chunk cannot be produced until the consumer has seen the first
    handler output, which is only true if the first chunk was yielded early.
    """
    seen_first = {"value": False}

    def stream():
        for index, event in enumerate(events):
            if index == 1:
                on_more(seen_first["value"])
            yield event

    def record_first_output():
        seen_first["value"] = True

    return stream(), record_first_output


def test_answer_streams_progressively_before_the_model_finishes():
    """An ordinary steering-enabled chat delivers text as it is produced.

    This is the regression for the late-steering design: holding the answer
    until finalization made a plain chat arrive in one burst (and left a Stop
    with nothing to save). The provider marks the moment it produces its
    second chunk; by then the consumer must already hold the first, which is
    only possible if the first chunk was streamed instead of buffered.
    """
    first, second = "First half. ", "Second half."
    observed: list = []
    stream, mark_consumed = _watching_stream(
        [first, second, _stop_response()], on_more=observed.append
    )
    agent = _agent(_FakeLLM())
    events: list = []
    with patch("docsgpt.activity.steering.close_steering", return_value=SteeringClose(confirmed=True)):
        # Pull the handler lazily, consumer-style: mark each string as it
        # arrives, which is what a real client does as tokens reach it.
        for event in _ScriptHandler().handle_streaming(agent, stream, {}, _messages()):
            events.append(event)
            if isinstance(event, str):
                mark_consumed()
    # The provider reached its second chunk only after the consumer saw the
    # first, i.e. the first was yielded before the model finished.
    assert observed == [True]
    assert [event for event in events if isinstance(event, str)] == [first, second]


def test_handler_close_keeps_instruction_text_without_claiming_delivery():
    """The final checkpoint can report an instruction without dispatching it."""
    llm = _FakeLLM(gen_responses=[])
    agent = _agent(llm)
    handler = _ScriptHandler()
    close_result = SteeringClose(confirmed=True, instructions=[SteeringEntry("use blue", "s3")])

    with patch("docsgpt.activity.steering.close_steering", return_value=close_result):
        events = list(handler._finish_steering(agent))

    assert events == [{
        "type": "steering",
        "instruction": "use blue",
        "steering_id": "s3",
        "status": "not_applied",
    }]
    assert llm.gen_messages_seen == []


@pytest.mark.parametrize("case", ["allowed", "redacted", "blocked", "error"])
def test_steering_uses_the_agent_input_guard(case):
    """Guard an instruction before sending the next tool-round request."""
    llm = _FakeLLM(next_stream=["done", _stop_response()])
    agent = _agent(llm)
    instruction = "sensitive instruction"
    agent.apply_input_guardrails = Mock(return_value=(
        "[redacted]" if case == "redacted" else instruction,
        SimpleNamespace(blocked=case == "blocked"),
    ))
    if case == "error":
        agent.apply_input_guardrails.side_effect = RuntimeError("guard down")
    with patch(
        "docsgpt.activity.steering.take_steering_instructions", return_value=[SteeringEntry(instruction, "s1")]
    ), patch(
        "docsgpt.activity.steering.close_steering", return_value=SteeringClose(confirmed=True)
    ):
        events, _ = _drain(
            _ScriptHandler().handle_streaming(agent, iter([_tool_call_response()]), {}, _messages())
        )
    agent.apply_input_guardrails.assert_called_once_with(instruction)
    status = next(event for event in events if isinstance(event, dict) and event.get("type") == "steering")
    assert status["steering_id"] == "s1"
    if case in ("blocked", "error"):
        assert status["status"] == "not_applied"
        assert status["instruction"] == ""
        assert all(instruction not in str(message) for message in llm.gen_stream_messages_seen[0])
        assert "done" in events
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
    """No applied event precedes context enforcement, and the streamed draft stands."""
    agent = _agent(_FakeLLM())
    agent._enforce_context_window = Mock(side_effect=ValueError("context limit"))
    with patch("docsgpt.activity.steering.close_steering", return_value=SteeringClose(
        confirmed=True, instructions=[SteeringEntry("extra", "s1")]
    )):
        events = list(
            _ScriptHandler().handle_streaming(agent, iter(["draft", _stop_response()]), {}, _messages())
        )
    outcomes = [item for item in events if isinstance(item, dict) and item.get("type") == "steering"]
    assert [item["status"] for item in outcomes] == ["not_applied"]
    assert [item for item in events if isinstance(item, str)] == ["draft"]
    assert not agent.llm.gen_stream_messages_seen


@pytest.mark.parametrize('recovery', ['success', 'provider_error', 'context_error'])
def test_content_filter_retry_settles_pending_steering(recovery):
    """Pending steering follows recovery and settles exactly once."""
    llm = _FakeLLM(next_stream=['recovered', _stop_response()])
    agent = _agent(llm)
    agent.tool_executor.steering_enabled = False
    handler = _ScriptHandler()
    handler._withhold_refused_round = Mock(return_value=_messages())
    if recovery == 'provider_error':
        llm.gen_stream = Mock(side_effect=RuntimeError('recovery failed'))
    elif recovery == 'context_error':
        agent._enforce_context_window = Mock(side_effect=ValueError('context limit'))

    def refused():
        raise RuntimeError('content filter')
        yield

    event = {'type': 'steering', 'steering_id': 's1', 'instruction': 'use blue'}
    stream = handler.handle_streaming(agent, refused(), {}, _messages(), _steering_events=[event])
    events = []
    if recovery == 'success':
        events = list(stream)
    else:
        with pytest.raises((RuntimeError, ValueError)):
            events.extend(stream)
    outcomes = [item for item in events if isinstance(item, dict) and item.get('type') == 'steering']
    assert outcomes == [event if recovery == 'success' else {**event, 'status': 'not_applied'}]


@pytest.mark.parametrize(
    'opened',
    [True, False, None],
    ids=['confirmed', 'rejected', 'unconfirmed'],
)
def test_a_pending_queue_retries_its_open_at_a_checkpoint(opened):
    """A reservation whose open was unconfirmed retries instead of disabling.

    A confirmed open delivers normally; a definite rejection stops retrying;
    an ambiguous one leaves the answer intact, and because the queue may not
    exist the best-effort read delivers nothing.
    """
    llm = _FakeLLM(next_stream=['done', _stop_response()])
    agent = _agent(llm)
    agent.tool_executor.steering_enabled = False
    agent.tool_executor.steering_pending = True
    agent.tool_executor.steering_close_confirmed = None
    with patch(
        'docsgpt.activity.steering.open_steering', return_value=opened,
    ) as reopen, patch(
        'docsgpt.activity.steering.take_steering_instructions',
        return_value=[SteeringEntry('use blue', 's1')] if opened is True else [],
    ) as take, patch(
        'docsgpt.activity.steering.close_steering',
        return_value=SteeringClose(confirmed=opened is True),
    ) as close:
        events, _ = _drain(
            _ScriptHandler().handle_streaming(agent, iter([_tool_call_response()]), {}, _messages())
        )
    assert 'done' in events
    reopened = [event for event in events if isinstance(event, dict) and event.get('type') == 'steering']
    if opened is True:
        assert [event['steering_id'] for event in reopened] == ['s1']
        assert agent.tool_executor.steering_close_confirmed is True
        take.assert_called_once_with('message-1')
        close.assert_called_once_with('message-1')
    elif opened is False:
        assert reopened == []
        assert agent.tool_executor.steering_enabled is False
        take.assert_not_called()
        close.assert_not_called()
    else:
        assert reopened == []
        assert agent.tool_executor.steering_enabled is False
        # Retried, not disabled: the next checkpoint may still confirm the open.
        assert reopen.call_count >= 2
        take.assert_called_with('message-1')
    assert agent.tool_executor.steering_pending is False


@pytest.mark.parametrize("streaming", [True, False], ids=["streaming", "non_streaming"])
def test_instruction_arriving_after_the_last_checkpoint_is_not_applied(streaming):
    """Finishing the last response settles later instructions without another model request."""
    final = LLMResponse(content="done", tool_calls=[], finish_reason="stop", raw_response=None)
    llm = _FakeLLM(next_stream=["done", _stop_response()], gen_responses=[final])
    agent = _agent(llm)
    handler = _ScriptHandler()
    with patch(
        "docsgpt.activity.steering.take_steering_instructions", return_value=[]
    ) as take, patch(
        "docsgpt.activity.steering.close_steering",
        return_value=SteeringClose(confirmed=True, instructions=[SteeringEntry("use blue", "late")]),
    ) as close:
        if streaming:
            events, _ = _drain(handler.handle_streaming(agent, iter([_tool_call_response()]), {}, _messages()))
            assert [event for event in events if isinstance(event, str)] == ["done"]
            assert len(llm.gen_stream_messages_seen) == 1
        else:
            events, answer = _drain(handler.handle_non_streaming(agent, _tool_call_response(), {}, _messages()))
            assert answer == "done"
            assert len(llm.gen_messages_seen) == 1
    take.assert_called_once_with("message-1")
    close.assert_called_once_with("message-1")
    assert {"type": "steering", "steering_id": "late", "instruction": "use blue", "status": "not_applied"} in events


@pytest.mark.parametrize("error", [RoundDeferred, StreamCancelled])
@pytest.mark.parametrize("stage", ["non_streaming", "dispatch", "read"])
def test_checkpoint_reports_not_applied_before_propagating_control_flow(error, stage):
    """A checkpoint that pulled an instruction settles it before cancellation or deferral."""
    agent = _agent(_FakeLLM())

    def interrupted():
        raise error()
        yield

    if stage == "read":
        agent.llm.gen_stream = Mock(return_value=interrupted())
    else:
        agent.llm.gen_stream = Mock(side_effect=error)
        agent.llm.gen = Mock(side_effect=error)
    handler = _ScriptHandler()
    with patch(
        "docsgpt.activity.steering.take_steering_instructions", return_value=[SteeringEntry("use blue", "s1")]
    ):
        if stage == "non_streaming":
            events = handler.handle_non_streaming(agent, _tool_call_response(), {}, _messages())
        else:
            events = handler.handle_streaming(agent, iter([_tool_call_response()]), {}, _messages())
        emitted = []
        with pytest.raises(error):
            for event in events:
                emitted.append(event)
    assert {"type": "steering", "steering_id": "s1", "instruction": "use blue", "status": "not_applied"} in emitted

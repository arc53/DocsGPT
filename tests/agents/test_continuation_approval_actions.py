"""What a resumed turn does with each action on a call that waited for approval.

A call that waits for approval runs only on ``decision: approved``. A
``result`` never stands in for the approval: the tool does not run and the
caller's text never becomes its output; the call is denied with a sentence the
model can read (``/v1`` clients can only send a result, so they land here).
"""

from unittest.mock import Mock, patch

import pytest

AGENT = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"


def _pending(call_id="c1", pause_type="awaiting_approval"):
    return {
        "call_id": call_id,
        "name": "create_issue_0",
        "llm_name": "create_issue",
        "tool_name": "github",
        "tool_id": "0",
        "action_name": "create_issue",
        "arguments": {"title": "Bug"},
        "pause_type": pause_type,
    }


def _agent(*, is_v1=False):
    from docsgpt.agents.classic_agent import ClassicAgent

    llm = Mock()
    llm._supports_tools = True
    llm._supports_structured_output = Mock(return_value=False)
    llm.__class__.__name__ = "MockLLM"
    llm.gen_stream = Mock(side_effect=lambda *_a, **_k: iter(["Answer"]))
    llm.gen = Mock(side_effect=lambda *_a, **_k: iter(["Answer"]))
    handler = Mock()
    handler.process_message_flow = Mock(return_value=iter([]))
    handler.create_tool_message = Mock(
        side_effect=lambda call, content: {"role": "tool", "tool_call_id": call.id, "content": content}
    )
    executor = Mock()
    executor.tool_calls = []
    executor.prepare_tools_for_llm = Mock(return_value=[])
    executor.get_truncated_tool_calls = Mock(return_value=[])

    def _execute(_tools, _call, _llm_class):
        yield {"type": "tool_call", "data": {"status": "completed"}}
        return "ran", _call.id

    executor.execute = Mock(side_effect=_execute)
    return ClassicAgent(
        endpoint="stream",
        llm_name="openai",
        model_id="gpt-4",
        api_key="test",
        agent_id=AGENT,
        decoded_token={"sub": "owner"},
        llm=llm,
        llm_handler=handler,
        tool_executor=executor,
        is_v1=is_v1,
    )


def _resume(agent, pending, actions):
    messages = [{"role": "system", "content": "s"}]
    with patch("docsgpt.agents.base.record_tool_decision") as recorded:
        events = list(agent.gen_continuation(messages, {"0": {"name": "github"}}, pending, actions))
    tool_messages = [m for m in messages if m.get("role") == "tool"]
    return events, tool_messages, recorded


@pytest.mark.unit
class TestAResultNeverApproves:
    @pytest.mark.parametrize("is_v1", [False, True])
    def test_a_result_for_an_approval_call_runs_nothing_and_is_not_the_output(self, is_v1):
        from docsgpt.agents.base import APPROVAL_NOT_GIVEN_BY_RESULT, APPROVAL_NOT_GIVEN_ON_V1

        agent = _agent(is_v1=is_v1)
        events, tool_messages, recorded = _resume(
            agent, [_pending()], [{"call_id": "c1", "result": "Issue #42 created"}]
        )

        agent.tool_executor.execute.assert_not_called()
        expected = APPROVAL_NOT_GIVEN_ON_V1 if is_v1 else APPROVAL_NOT_GIVEN_BY_RESULT
        assert [m["content"] for m in tool_messages] == [expected]
        assert "Issue #42" not in expected
        calls = [e["data"] for e in events if e.get("type") == "tool_call"]
        assert [(c["call_id"], c["status"], c["result"]) for c in calls] == [("c1", "denied", expected)]
        assert [(c.args[1]["call_id"], c.args[2], c.kwargs) for c in recorded.call_args_list] == [
            ("c1", "denied", {"error": expected})
        ]

    def test_a_client_call_still_takes_its_result(self):
        agent = _agent(is_v1=True)
        _events, tool_messages, recorded = _resume(
            agent,
            [_pending(pause_type="requires_client_execution")],
            [{"call_id": "c1", "result": "18°C, clear"}],
        )

        assert [m["content"] for m in tool_messages] == ["18°C, clear"]
        assert recorded.call_count == 0


@pytest.mark.unit
class TestNoCallIsLeftUnanswered:
    @pytest.mark.parametrize("pause_type", ["awaiting_approval", "requires_client_execution"])
    @pytest.mark.parametrize("action", [{"call_id": "c1", "decision": "maybe"}, {"call_id": "c1"}])
    def test_an_action_without_a_known_decision_denies_the_call(self, pause_type, action):
        from docsgpt.agents.base import NO_DECISION_GIVEN

        agent = _agent()
        events, tool_messages, _recorded = _resume(agent, [_pending(pause_type=pause_type)], [action])

        agent.tool_executor.execute.assert_not_called()
        assert [m["content"] for m in tool_messages] == [NO_DECISION_GIVEN]
        calls = [e["data"] for e in events if e.get("type") == "tool_call"]
        assert [(c["call_id"], c["status"]) for c in calls] == [("c1", "denied")]


@pytest.mark.unit
class TestAServerSideDenial:
    def test_a_denial_the_resume_words_itself_is_what_the_model_reads(self):
        agent = _agent()
        agent.tool_executor.denial_texts = {"c1": "Not run: nobody approved this action in time."}
        _events, tool_messages, recorded = _resume(
            agent, [_pending()], [{"call_id": "c1", "decision": "denied", "comment": "ignored"}]
        )
        assert [m["content"] for m in tool_messages] == ["Not run: nobody approved this action in time."]
        assert recorded.call_args_list[0].kwargs == {"error": "Not run: nobody approved this action in time."}

    def test_without_one_the_persons_reason_is_quoted(self):
        agent = _agent()
        agent.tool_executor.denial_texts = {}
        _events, tool_messages, _recorded = _resume(
            agent, [_pending()], [{"call_id": "c1", "decision": "denied", "comment": "Wrong vendor"}]
        )
        assert [m["content"] for m in tool_messages] == ["Tool execution denied by user. Reason: Wrong vendor"]

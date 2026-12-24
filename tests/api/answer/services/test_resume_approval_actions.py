"""Resuming a turn paused on an approval: the action each call takes, refused before anything runs."""

from __future__ import annotations

from contextlib import nullcontext
from unittest.mock import MagicMock

import pytest

CONV_ID = "00000000-0000-0000-0000-000000000001"
CLAIM = ("00000000-0000-0000-0000-000000000002", "2026-12-21T12:00:00+00:00")


def _state(pause_type: str = "awaiting_approval"):
    return {
        "id": CLAIM[0],
        "resumed_at": CLAIM[1],
        "messages": [],
        "pending_tool_calls": [{"call_id": "c1", "name": "act", "arguments": {}, "pause_type": pause_type}],
        "tools_dict": {},
        "tool_schemas": [],
        "agent_config": {
            "model_id": "m1",
            "llm_name": "openai",
            "api_key": "k",
            "agent_type": "ClassicAgent",
            "reserved_message_id": "22222222-2222-2222-2222-222222222222",
        },
        "client_tools": None,
    }


@pytest.fixture()
def resume(monkeypatch, pg_conn):
    """A processor whose resume runs against a mocked continuation service."""
    from docsgpt.agents import agent_creator as ac_mod
    from docsgpt.agents import tool_executor as te_mod
    from docsgpt.api.answer.services import continuation_service as cont_mod
    from docsgpt.api.answer.services import stream_processor as sp_mod
    from docsgpt.llm import llm_creator as llm_creator_mod
    from docsgpt.llm.handlers import handler_creator as handler_mod

    monkeypatch.setattr(sp_mod, "db_readonly", lambda: nullcontext(pg_conn))
    service = MagicMock()
    monkeypatch.setattr(cont_mod, "ContinuationService", lambda: service)
    monkeypatch.setattr(llm_creator_mod.LLMCreator, "create_llm", lambda *a, **kw: MagicMock())
    monkeypatch.setattr(handler_mod.LLMHandlerCreator, "create_handler", lambda *a, **kw: MagicMock())
    monkeypatch.setattr(
        te_mod, "ToolExecutor", lambda **kw: MagicMock(client_tools=None, offers_questions=False, questions_asked=False)
    )
    monkeypatch.setattr(ac_mod.AgentCreator, "create_agent", lambda *a, **kw: MagicMock())

    sp = sp_mod.StreamProcessor.__new__(sp_mod.StreamProcessor)
    sp.data = {}
    sp.decoded_token = {"sub": "alice"}
    sp.initial_user_id = "alice"
    sp.conversation_id = CONV_ID
    sp.agent_config = {}
    sp.reserved_message_id = None
    return sp, service


class TestApprovalActions:
    def test_a_result_for_an_approval_is_refused_and_the_claim_returned(self, resume):
        from docsgpt.api.answer.services.continuation_service import InvalidToolActionsError

        sp, service = resume
        service.claim_state.return_value = _state()

        with pytest.raises(InvalidToolActionsError) as raised:
            sp.resume_from_tool_actions([{"call_id": "c1", "result": "Issue #42 created"}], CONV_ID)

        assert raised.value.message == "An approval call takes a decision, approved or denied, not a result."
        assert raised.value.code == "invalid_tool_actions"
        service.release_claim.assert_called_once_with(CONV_ID, "alice", CLAIM)

    def test_a_v1_tool_message_for_an_approval_goes_through_to_be_denied(self, resume):
        # /v1 can only send a result; the agent denies it (see tests/agents/test_continuation_approval_actions.py).
        sp, service = resume
        sp.trace_source = "v1"
        service.claim_state.return_value = _state()

        result = sp.resume_from_tool_actions([{"call_id": "c1", "result": "Issue #42 created"}], CONV_ID)

        assert result[4] == [{"call_id": "c1", "result": "Issue #42 created"}]
        service.release_claim.assert_not_called()

    def test_a_decision_resumes(self, resume):
        sp, service = resume
        service.claim_state.return_value = _state()

        result = sp.resume_from_tool_actions([{"call_id": "c1", "decision": "approved"}], CONV_ID)

        assert result[4] == [{"call_id": "c1", "decision": "approved"}]

    def test_a_client_call_takes_a_result(self, resume):
        sp, service = resume
        service.claim_state.return_value = _state("requires_client_execution")

        result = sp.resume_from_tool_actions([{"call_id": "c1", "result": "18°C"}], CONV_ID)

        assert result[4] == [{"call_id": "c1", "result": "18°C"}]
        service.release_claim.assert_not_called()


class TestUnknownDecisions:
    @pytest.mark.parametrize(
        "action",
        [
            {"call_id": "c1", "decision": "maybe"},
            {"call_id": "c1", "decision": "Approved"},
            {"call_id": "c1", "decision": None},
            {"call_id": "c1"},
            {"call_id": "c1", "comment": "hmm"},
        ],
    )
    def test_an_approval_without_a_known_decision_is_refused(self, resume, action):
        from docsgpt.api.answer.services.continuation_service import InvalidToolActionsError

        sp, service = resume
        service.claim_state.return_value = _state()

        with pytest.raises(InvalidToolActionsError) as raised:
            sp.resume_from_tool_actions([action], CONV_ID)

        assert raised.value.message == "An approval call takes a decision: approved or denied."
        service.release_claim.assert_called_once_with(CONV_ID, "alice", CLAIM)

    @pytest.mark.parametrize("action", [{"call_id": "c1", "decision": "maybe"}, {"call_id": "c1"}])
    def test_a_client_call_without_a_result_or_a_known_decision_is_refused(self, resume, action):
        from docsgpt.api.answer.services.continuation_service import InvalidToolActionsError

        sp, service = resume
        service.claim_state.return_value = _state("requires_client_execution")

        with pytest.raises(InvalidToolActionsError) as raised:
            sp.resume_from_tool_actions([action], CONV_ID)

        assert raised.value.message == "A call takes a result, or a decision: approved or denied."

    def test_a_client_call_may_still_be_denied(self, resume):
        sp, service = resume
        service.claim_state.return_value = _state("requires_client_execution")

        result = sp.resume_from_tool_actions([{"call_id": "c1", "decision": "denied"}], CONV_ID)

        assert result[4] == [{"call_id": "c1", "decision": "denied"}]

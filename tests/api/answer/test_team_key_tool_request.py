"""A team agent called with its key, whose setting asks: a gated call becomes a request to the team, not a refusal."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from tests.api.answer.test_person_request_waiting import _agent as _workflow_agent
from tests.api.answer.test_person_request_waiting import _resource, _sse

PENDING = {"call_id": "c1", "name": "send_t1", "tool_name": "gmail", "tool_id": "t1", "action_name": "send_message",
           "arguments": {}, "pause_type": "awaiting_approval"}
TURN = [
    {"answer": "Drafting."},
    {"type": "tool_call", "data": {**PENDING, "status": "awaiting_approval"}},
    {"type": "tool_calls_pending", "data": {"pending_tool_calls": [PENDING]}},
    {"tool_calls": []},
]
VIEW = {"id": "req-1", "status": "open", "title": "Approve Gmail · send_message", "deadline": "2026-12-02T10:00:00Z"}
PRINCIPAL = "__team__3f1d2c4b-5a69-4e7f-8a1b-2c3d4e5f6a7b"


def _agent(asks: bool):
    agent = _workflow_agent()
    agent.gen.side_effect = lambda *a, **k: iter(list(TURN))
    agent.tool_executor.asks_for_approval = asks
    agent._pending_continuation = {"messages": [], "pending_tool_calls": [PENDING], "tools_dict": {}}
    return agent


def _stream(resource, agent, flask_app):
    # Billed as the key's traffic: the team's published-access payer (resolved by the route from the agent row).
    with flask_app.app_context(), patch(
        "docsgpt.api.answer.routes.base._run_billing", return_value=("admin-payer", "published", None)
    ), patch("docsgpt.api.answer.routes.base._stream_limits", return_value=None):
        return _sse(
            resource.complete_stream(
                question="send the digest", agent=agent, conversation_id=None, user_api_key="key",
                decoded_token={"sub": PRINCIPAL}, should_persist=True, model_id="gpt-4",
            )
        )


@pytest.mark.unit
class TestATeamKeysGatedCall:
    def test_it_asks_the_team_and_the_turn_ends_waiting(self, flask_app, mock_mongo_db):
        resource = _resource()
        with patch("docsgpt.person_requests.tool_pause.pause_key_turn", return_value=VIEW) as paused, patch(
            "docsgpt.api.answer.routes.base.ContinuationService"
        ) as continuation:
            events = _stream(resource, _agent(True), flask_app)
        assert {"type": "person_request", "request": VIEW} in events
        assert not any(e.get("type") == "tool_calls_pending" for e in events)
        continuation.return_value.save_state.assert_not_called()
        finalize = resource.conversation_service.finalize_message.call_args
        assert finalize.kwargs["status"] == "complete"
        assert finalize.kwargs["metadata"]["person_request"] == VIEW
        assert paused.call_args.kwargs["query"] == "send the digest"

    def test_nobody_to_ask_ends_the_turn_with_an_error_and_saves_no_pause(self, flask_app, mock_mongo_db):
        resource = _resource()
        with patch("docsgpt.person_requests.tool_pause.pause_key_turn", return_value=None), patch(
            "docsgpt.api.answer.routes.base.ContinuationService"
        ) as continuation, patch("docsgpt.agents.unattended_approvals.tool_requests_full", return_value=False):
            events = _stream(resource, _agent(True), flask_app)
        assert any(e.get("type") == "error" and "Nobody could be asked" in e["error"] for e in events)
        assert not any(e.get("type") == "tool_calls_pending" for e in events)
        continuation.return_value.save_state.assert_not_called()

    def test_a_turn_that_lost_the_last_place_says_too_many_are_waiting(self, flask_app, mock_mongo_db):
        # Other turns took the agent's last places between the call and the request.
        from docsgpt.agents.unattended_approvals import TOO_MANY_WAITING

        resource = _resource()
        with patch("docsgpt.person_requests.tool_pause.pause_key_turn", return_value=None), patch(
            "docsgpt.api.answer.routes.base.ContinuationService"
        ), patch("docsgpt.agents.unattended_approvals.tool_requests_full", return_value=True):
            events = _stream(resource, _agent(True), flask_app)
        assert {"type": "error", "error": TOO_MANY_WAITING} in events

    def test_with_the_setting_off_the_turn_pauses_as_before(self, flask_app, mock_mongo_db):
        resource = _resource()
        with patch("docsgpt.person_requests.tool_pause.pause_key_turn") as paused, patch.object(
            type(resource), "_save_pause_state", return_value=True
        ):
            events = _stream(resource, _agent(False), flask_app)
        paused.assert_not_called()
        assert any(e.get("type") == "tool_calls_pending" for e in events)


@pytest.mark.unit
def test_the_stream_processor_lets_a_team_key_ask_only_when_nothing_else_can_pause():
    from docsgpt.api.answer.services.stream_processor import asks_team_for_approval

    ask = {"unattended_approvals": {"mode": "ask"}}
    assert asks_team_for_approval(PRINCIPAL, "classic", ask, client_tools=None, offers_questions=False)
    assert not asks_team_for_approval("alice", "classic", ask, client_tools=None, offers_questions=False)
    assert not asks_team_for_approval(PRINCIPAL, "classic", {}, client_tools=None, offers_questions=False)
    assert not asks_team_for_approval(PRINCIPAL, "research", ask, client_tools=None, offers_questions=False)
    assert not asks_team_for_approval(PRINCIPAL, "classic", ask, client_tools=[{"name": "x"}], offers_questions=False)
    assert not asks_team_for_approval(PRINCIPAL, "classic", ask, client_tools=None, offers_questions=True)
    assert json.dumps(ask)
    assert MagicMock

"""A headless run of an agent whose setting asks: a gated call stops the run to ask, and its rest goes on later."""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

ASK = {"unattended_approvals": {"mode": "ask", "ask": {"mode": "roles", "role": "admin"}, "wait": "7d"}}

PENDING = {
    "call_id": "call-1",
    "name": "send_t1",
    "tool_name": "gmail",
    "tool_id": "t1",
    "action_name": "send_message",
    "arguments": {"to": "x"},
    "pause_type": "awaiting_approval",
}

PAUSED_TURN = [
    {"answer": "Drafted the digest."},
    {"type": "tool_call", "data": {**PENDING, "status": "awaiting_approval"}},
    {"type": "tool_calls_pending", "data": {"pending_tool_calls": [PENDING]}},
    {"sources": []},
    {"tool_calls": []},
]


def _run(pg_conn, monkeypatch, *, config=None, agent_type="classic", endpoint="schedule", events=None,
         pause_view=None, owner="owner-1", **extra):
    from docsgpt.agents import headless_runner as hr
    from docsgpt.storage.db.repositories.agents import AgentsRepository

    row = AgentsRepository(pg_conn).create(
        user_id=owner, name="Vendor desk", status="published", tools=[], default_model_id="m",
        agent_type=agent_type, config=ASK if config is None else config,
    )

    @contextmanager
    def _use_pg_conn():
        yield pg_conn

    agent = MagicMock(name="agent")
    agent.gen.return_value = iter(PAUSED_TURN if events is None else events)
    agent.gen_continuation.return_value = iter([{"answer": "Sent."}, {"tool_calls": []}])
    agent.llm.token_usage = {"prompt_tokens": 1, "generated_tokens": 1}
    agent._pending_continuation = {"messages": [], "pending_tool_calls": [PENDING], "tools_dict": {}}
    built: dict = {"pauses": [], "events": []}

    def _create_agent(cls, *args, **kwargs):
        built.update(kwargs)
        return agent

    def _pause(fixed, *, agent, continuation):
        built["pauses"].append(fixed)
        if isinstance(pause_view, Exception):
            raise pause_view
        return pause_view

    monkeypatch.setattr("docsgpt.agents.tool_executor.db_readonly", _use_pg_conn)
    monkeypatch.setattr(hr, "get_prompt", lambda _pid: "system prompt")
    monkeypatch.setattr(hr.AgentCreator, "create_agent", classmethod(_create_agent))
    monkeypatch.setattr(hr.PromptRenderer, "render_prompt", lambda self, **kw: "prompt")
    with patch("docsgpt.core.model_utils.validate_model_id", return_value=True), \
         patch("docsgpt.core.model_utils.get_provider_from_model_id", return_value="openai"), \
         patch("docsgpt.core.model_utils.get_api_key_for_provider", return_value="k"), \
         patch("docsgpt.utils.calculate_doc_token_budget", return_value=1000), \
         patch("docsgpt.agents.headless_runner.QuotaService.check", return_value=None), \
         patch("docsgpt.person_requests.tool_pause.pause_for_approval", _pause), \
         patch("docsgpt.person_requests.tool_pause._schedule_of", return_value="sched-1"):
        built["outcome"] = hr.run_agent_headless(
            row, "Check filings", endpoint=endpoint, on_event=built["events"].append, payer="setter-1", **extra
        )
    built["agent"] = agent
    return built


VIEW = {"id": "req-1", "status": "open", "title": "Approve Gmail · send_message", "deadline": "2026-12-06"}


@pytest.mark.unit
class TestTheRunStopsToAsk:
    def test_a_scheduled_run_waits_on_the_request_and_ends_cleanly(self, pg_conn, monkeypatch):
        built = _run(pg_conn, monkeypatch, pause_view=VIEW, request_id="run-9", run_kind="schedule")
        outcome = built["outcome"]
        assert built["tool_executor"].asks_for_approval is True
        assert outcome["waiting"] == VIEW
        assert outcome["error"] is None and outcome["error_type"] is None
        assert outcome["answer"] == "Drafted the digest."
        assert {"type": "person_request", "request": VIEW} in built["events"]
        [fixed] = built["pauses"]
        assert fixed["trigger"] == "schedule" and fixed["schedule_run_id"] == "run-9"
        assert fixed["schedule_id"] == "sched-1" and fixed["payer"] == "setter-1"
        assert fixed["setting"]["wait"] == "7d" and fixed["query"] == "Check filings"
        assert fixed["run_kind"] == "schedule"

    def test_the_pause_keeps_the_runs_sandbox_scope(self, pg_conn, monkeypatch):
        built = _run(pg_conn, monkeypatch, pause_view=VIEW, request_id="run-9", run_kind="schedule")
        scope = built["tool_executor"].run_scope_id
        assert scope and scope.startswith("agent-run-")
        assert built["pauses"][0]["run_scope_id"] == scope

    def test_the_pause_keeps_an_allowlist_given_as_a_one_pass_iterable(self, pg_conn, monkeypatch):
        allowlist = (tool for tool in ["t9"])
        built = _run(pg_conn, monkeypatch, pause_view=VIEW, request_id="run-9", tool_allowlist=allowlist)
        assert built["tool_executor"].tool_allowlist == {"t9"}
        assert built["pauses"][0]["caller"]["tool_allowlist"] == ["t9"]

    def test_a_webhook_run_asks_too(self, pg_conn, monkeypatch):
        built = _run(pg_conn, monkeypatch, endpoint="webhook", pause_view=VIEW, request_id="task-1")
        assert built["tool_executor"].asks_for_approval is True
        assert built["pauses"][0]["webhook_task_id"] == "task-1" and built["pauses"][0]["starter_id"] is None

    def test_nobody_could_be_asked_ends_the_run_with_a_refusal(self, pg_conn, monkeypatch):
        outcome = _run(pg_conn, monkeypatch, pause_view=None)["outcome"]
        assert outcome["waiting"] is None
        assert outcome["error_type"] == "tool_not_allowed"
        assert "send_message" in outcome["error"]

    def test_a_run_whose_agent_moved_meanwhile_ends_as_a_move_ends_a_waiting_run(self, pg_conn, monkeypatch):
        from docsgpt.person_requests.resume import AGENT_MOVED_BEFORE_ASKING
        from docsgpt.person_requests.service import RequestOwnerMoved

        outcome = _run(pg_conn, monkeypatch, pause_view=RequestOwnerMoved("a1"))["outcome"]
        assert outcome["waiting"] is None
        assert outcome["error_type"] == "request_cancelled"
        assert outcome["error"] == AGENT_MOVED_BEFORE_ASKING

    def test_a_run_that_lost_the_last_place_says_too_many_are_waiting(self, pg_conn, monkeypatch):
        # Another run took the last of the agent's places between the call and the request.
        from docsgpt.agents.unattended_approvals import TOO_MANY_WAITING

        monkeypatch.setattr("docsgpt.agents.unattended_approvals.tool_requests_full", lambda agent_id: True)
        outcome = _run(pg_conn, monkeypatch, pause_view=None)["outcome"]
        assert outcome["waiting"] is None
        assert outcome["error_type"] == "tool_not_allowed"
        assert outcome["error"] == TOO_MANY_WAITING[:500]


@pytest.mark.unit
class TestOnlyAnAskingRunAsks:
    @pytest.mark.parametrize(
        "case",
        [
            {"config": {}},
            {"config": {"unattended_approvals": {"mode": "deny"}}},
            {"agent_type": "research"},
            {"endpoint": "continuation"},
            {"endpoint": "headless"},
        ],
    )
    def test_everything_else_keeps_refusing(self, pg_conn, monkeypatch, case):
        built = _run(pg_conn, monkeypatch, events=[{"answer": "ok"}], **case)
        assert built["tool_executor"].asks_for_approval is False
        assert built["pauses"] == []
        assert built["outcome"]["waiting"] is None


@pytest.mark.unit
class TestTheRestOfARun:
    def test_the_paused_turn_goes_on_with_the_decisions(self, pg_conn, monkeypatch):
        state = {
            "trigger": "schedule",
            "messages": [{"role": "user", "content": "Check filings"}],
            "tools_dict": {"t1": {"name": "gmail"}},
            "pending_tool_calls": [PENDING],
            "reasoning_content": "thinking",
            "retrieved_docs": [{"title": "Filing", "text": "t"}],
            "caller": {},
        }
        decider = object()
        resume = {
            "state": state,
            "actions": [{"call_id": "call-1", "decision": "approved"}],
            "deciders": {"call-1": decider},
            "denials": {},
        }
        with patch("docsgpt.agents.headless_runner.build_dispatcher") as dispatcher:
            built = _run(pg_conn, monkeypatch, tool_resume=resume)
        dispatcher.assert_not_called()
        agent = built["agent"]
        agent.gen.assert_not_called()
        args = agent.gen_continuation.call_args.args
        assert args == (state["messages"], state["tools_dict"], [PENDING],
                        [{"call_id": "call-1", "decision": "approved"}], "thinking")
        assert built["tool_executor"].tool_deciders == {"call-1": decider}
        assert built["retrieved_docs"] == [{"title": "Filing", "text": "t"}]
        assert built["outcome"]["answer"] == "Sent."
        # A later gated call of the rest asks again, as the run did.
        assert built["tool_executor"].asks_for_approval is True

    def test_the_rest_runs_in_the_runs_own_sandbox_scope(self, pg_conn, monkeypatch):
        state = {"trigger": "schedule", "messages": [], "tools_dict": {}, "pending_tool_calls": [PENDING],
                 "caller": {}, "run_scope_id": "agent-run-first"}
        resume = {"state": state, "actions": [{"call_id": "call-1", "decision": "approved"}],
                  "deciders": {}, "denials": {}}
        built = _run(pg_conn, monkeypatch, tool_resume=resume, run_scope_id="agent-run-first")
        assert built["tool_executor"].run_scope_id == "agent-run-first"

    def test_a_given_run_scope_is_used(self, pg_conn, monkeypatch):
        built = _run(pg_conn, monkeypatch, events=[{"answer": "ok"}], run_scope_id="agent-run-given")
        assert built["tool_executor"].run_scope_id == "agent-run-given"

    def test_the_rests_calls_are_journaled_under_the_pause(self, pg_conn, monkeypatch):
        # No message to namespace the journal by: the pause does, so a reused provider call id
        # never takes another run's row (``record_tool_decision`` stamps and denies under it too).
        pause_id = "abababab-abab-abab-abab-abababababab"
        state = {"trigger": "schedule", "messages": [], "tools_dict": {}, "pending_tool_calls": [PENDING],
                 "caller": {}}
        resume = {"state": state, "pause_id": pause_id, "actions": [{"call_id": "call-1", "decision": "denied"}],
                  "deciders": {}, "denials": {}}
        built = _run(pg_conn, monkeypatch, tool_resume=resume)
        assert built["tool_executor"].journal_scope == pause_id
        assert built["tool_executor"].message_id is None

    def test_a_run_that_never_paused_keeps_the_raw_key(self, pg_conn, monkeypatch):
        built = _run(pg_conn, monkeypatch, events=[{"answer": "ok"}])
        assert built["tool_executor"].journal_scope is None


    def test_a_team_agents_decision_is_audited_in_its_team(self, pg_conn, monkeypatch):
        import uuid
        from datetime import datetime, timezone

        from sqlalchemy import text

        from docsgpt.agents.tool_decisions import APPROVED, ToolDecider, record_tool_decision
        from docsgpt.storage.db.repositories.teams import TeamsRepository
        from docsgpt.workspaces.principal import principal_id

        team_id = str(TeamsRepository(pg_conn).create("Ops", f"ops-{uuid.uuid4().hex[:6]}", "adam")["id"])
        state = {
            "trigger": "schedule",
            "team_id": team_id,
            "messages": [],
            "tools_dict": {"t1": {"name": "gmail"}},
            "pending_tool_calls": [PENDING],
            "caller": {},
        }
        decider = ToolDecider.for_resume(by_api_key=False, user_id="adam", at=datetime.now(timezone.utc))
        resume = {"state": state, "actions": [{"call_id": "call-1", "decision": "approved"}],
                  "deciders": {"call-1": decider}, "denials": {}}

        @contextmanager
        def _use_pg_conn():
            yield pg_conn

        monkeypatch.setattr("docsgpt.agents.tool_decisions.db_session", _use_pg_conn)
        built = _run(pg_conn, monkeypatch, tool_resume=resume, owner=principal_id(team_id))
        # What the resumed turn records for its approved call (``BaseAgent`` calls this once it ran).
        record_tool_decision(built["tool_executor"], PENDING, APPROVED)

        metadata = pg_conn.execute(
            text("SELECT metadata FROM auth_events WHERE event = 'tool_call.approved'")
        ).scalar()
        assert metadata["team_id"] == team_id


@pytest.mark.unit
def test_a_waiting_run_is_not_failed_by_what_it_said_so_far(pg_conn, monkeypatch):
    turn = [
        {"answer": "CANNOT_COMPLETE: I can't send it without approval."},
        {"type": "tool_call", "data": {**PENDING, "status": "awaiting_approval"}},
        {"type": "tool_calls_pending", "data": {"pending_tool_calls": [PENDING]}},
        {"tool_calls": []},
    ]

    def refused(*_a, **_k):
        return "I can't send it."

    monkeypatch.setattr("docsgpt.agents.headless_runner.cannot_complete_reason", refused)
    built = _run(pg_conn, monkeypatch, events=turn, pause_view=VIEW, run_kind="schedule")
    outcome = built["outcome"]
    assert outcome["waiting"] == VIEW
    assert outcome["error_type"] is None and outcome["cannot_complete"] is None

"""A workflow run that reaches an Ask a Person step stops there: saved ``waiting``, the request made, the turn over."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from docsgpt.agents.workflows.schemas import NodeType, Workflow, WorkflowGraph, WorkflowNode
from docsgpt.agents.workflows.workflow_engine import WorkflowAskPersonError, WorkflowEngine
from docsgpt.storage.db.repositories.person_requests import PersonRequestsRepository
from docsgpt.storage.db.repositories.workflow_runs import WorkflowRunsRepository
from tests.person_requests.flow import (
    OWNER,
    answers,
    graph,
    make_agent,
    of_type,
    routed,
    run,
    saved_workflow,
)


def _paused(pg_conn, **agent_kwargs):
    workflow_id = saved_workflow(pg_conn)
    agent = make_agent(graph(), workflow_id, **agent_kwargs)
    with routed(pg_conn) as sent:
        events = run(agent)
    run_id = agent._engine.workflow_run_id
    return agent, events, sent, run_id


class TestPause:
    def test_the_run_stops_at_the_step_and_waits(self, pg_conn):
        agent, events, _sent, run_id = _paused(pg_conn)

        steps = of_type(events, "workflow_step")
        assert [(s["node_id"], s["status"]) for s in steps][-1] == ("ask", "waiting")
        assert not answers(events), "nothing after the step ran"
        row = WorkflowRunsRepository(pg_conn).get(run_id)
        assert row["status"] == "waiting"
        assert row["ended_at"] is None
        assert [(s["node_id"], s["status"]) for s in row["steps"]] == [
            ("start", "completed"),
            ("set", "completed"),
            ("ask", "waiting"),
        ]
        assert row["progress"]["current"]["node_id"] == "ask"
        assert row["progress"]["current"]["waiting"] is True
        assert row["result"]["amount"] == 640

    def test_the_checkpoint_holds_what_a_resume_needs(self, pg_conn):
        _agent, events, _sent, run_id = _paused(pg_conn)
        checkpoint = WorkflowRunsRepository(pg_conn).get(run_id)["checkpoint"]
        request_id = of_type(events, "person_request")[0]["request"]["id"]

        assert checkpoint["version"] == 1
        assert checkpoint["node_id"] == "ask"
        assert checkpoint["request_id"] == request_id
        assert checkpoint["step_count"] == 3
        assert checkpoint["state"]["amount"] == 640
        assert checkpoint["trigger"] == "app"
        assert checkpoint["starter_id"] == OWNER
        assert checkpoint["run_user_id"] == OWNER
        assert checkpoint["workflow_owner_id"] == OWNER
        assert checkpoint["query"] == "refund please"
        assert [n["id"] for n in checkpoint["graph"]["nodes"]][:3] == ["start", "set", "ask"]
        assert checkpoint["paused_at"]

    def test_the_request_is_made_with_the_rendered_message_and_defaults(self, pg_conn):
        _agent, events, sent, run_id = _paused(pg_conn)
        request = PersonRequestsRepository(pg_conn).open_for_run(run_id)

        assert request["title"] == "Approve refund"
        assert request["message"] == "Refund 640 to Halvorsen."
        assert request["fields"][0]["default"] == "Amount 640"
        assert request["asked_user_ids"] == [OWNER]
        assert request["trigger"] == "app"
        assert request["starter_id"] == OWNER
        assert any(kind == "request.created" for _u, kind, _p in sent["events"])

    def test_the_stream_carries_the_card_for_the_person_chatting(self, pg_conn):
        _agent, events, _sent, run_id = _paused(pg_conn)
        (event,) = of_type(events, "person_request")
        card = event["request"]

        assert card["status"] == "open"
        assert card["you_are_asked"] is True
        assert card["message"] == "Refund 640 to Halvorsen."
        assert [a["sourceHandle"] for a in card["answers"]] == ["approve", "reject"]
        assert card["asked"] == [{"user_id": OWNER, "label": OWNER}]
        assert card["workspace"] == {"id": None, "name": "Personal"}
        assert card["workflow_run_id"] == run_id
        waiting_step = of_type(events, "workflow_step")[-1]
        assert waiting_step["request_id"] == card["id"]
        assert waiting_step["step_index"] == 2

    def test_a_client_leaving_after_the_pause_fails_nothing(self, pg_conn):
        workflow_id = saved_workflow(pg_conn)
        agent = make_agent(graph(), workflow_id)
        with routed(pg_conn):
            run(agent, stop_after="person_request")
        assert WorkflowRunsRepository(pg_conn).get(agent._engine.workflow_run_id)["status"] == "waiting"

    def test_outside_callers_get_only_the_request_and_its_deadline(self, pg_conn):
        workflow_id = saved_workflow(pg_conn)
        agent = make_agent(graph(), workflow_id)
        agent.tool_executor.external_caller = True
        with routed(pg_conn):
            events = run(agent)
        (event,) = of_type(events, "person_request")
        assert set(event["request"]) == {"id", "status", "title", "deadline"}
        request = PersonRequestsRepository(pg_conn).get(event["request"]["id"])
        assert request["trigger"] == "api"
        assert request["starter_id"] is None

    def test_an_unsaved_run_fails_the_step_with_a_sentence(self, pg_conn):
        agent = make_agent(graph(), "not-a-saved-workflow")
        with routed(pg_conn):
            events = run(agent)
        errors = of_type(events, "error")
        assert errors and "needs the workflow saved" in errors[-1]["error"]
        assert errors[-1]["user_facing"] is True

    def test_a_request_that_cannot_be_made_puts_the_run_back_and_fails_it(self, pg_conn, monkeypatch):
        from docsgpt.person_requests import service

        def _boom(**_kw):
            raise ValueError("nobody to ask")

        monkeypatch.setattr(service, "create_request", _boom)
        workflow_id = saved_workflow(pg_conn)
        agent = make_agent(graph(), workflow_id)
        with routed(pg_conn):
            events = run(agent)
        assert "could not ask anyone" in of_type(events, "error")[-1]["error"]
        row = WorkflowRunsRepository(pg_conn).get(agent._engine.workflow_run_id)
        assert row["status"] == "failed"
        assert row["checkpoint"] is None
        assert row["steps"][-1]["node_id"] == "ask" and row["steps"][-1]["status"] == "failed"


class TestEngineRules:
    def _engine(self) -> WorkflowEngine:
        graph_ = WorkflowGraph(workflow=Workflow(name="t"), nodes=[], edges=[])
        agent = SimpleNamespace(endpoint="stream", chat_history=[], decoded_token={"sub": "u"})
        return WorkflowEngine(graph_, agent)

    def _ask(self) -> WorkflowNode:
        return WorkflowNode(id="ask", workflow_id="w", type=NodeType.ASK_PERSON, title="Approve", config={})

    def test_a_loop_body_can_not_ask(self):
        engine = self._engine()
        engine._loop_item = {"parent_node_id": "loop", "item_index": 0, "item_count": 2}
        with pytest.raises(WorkflowAskPersonError, match="loop"):
            list(engine._execute_ask_person_node(self._ask()))

    def test_an_agent_that_can_not_save_a_wait_fails_the_step(self):
        engine = self._engine()
        list(engine._execute_ask_person_node(self._ask()))
        with pytest.raises(WorkflowAskPersonError, match="saved"):
            engine._stop_to_ask(self._ask(), {"status": "running", "started_at": None}, {}, 1)
        assert engine.execution_log == []

    def test_a_bad_setting_is_a_sentence(self):
        engine = self._engine()
        node = WorkflowNode(
            id="ask", workflow_id="w", type=NodeType.ASK_PERSON, title="Approve", config={"wait": "2y"}
        )
        with pytest.raises(WorkflowAskPersonError, match="not set up right"):
            list(engine._execute_ask_person_node(node))

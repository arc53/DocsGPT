"""The builder's Preview flag on a workflow run (``show_prompt_detail``).

The stream processor decides a run is the Preview; ``WorkflowAgent`` hands
that to its engine, and every loop item's engine inherits it. A resumed run
never shows it, whatever the agent was built with.
"""

from __future__ import annotations

import threading
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from docsgpt.agents.workflows.schemas import NodeType, Workflow, WorkflowGraph, WorkflowNode
from docsgpt.agents.workflows.workflow_engine import WorkflowEngine

_EMBEDDED_GRAPH = {
    "name": "Draft",
    "nodes": [
        {"id": "n1", "type": "start", "title": "Start"},
        {"id": "n2", "type": "end", "title": "End", "data": {}},
    ],
    "edges": [{"id": "e1", "source": "n1", "target": "n2"}],
}


class _RecordingEngine(WorkflowEngine):
    """An engine that records itself and runs nothing."""

    instances: list = []

    def __init__(self, graph, agent, workflow_run_id=None):
        super().__init__(graph, agent, workflow_run_id=workflow_run_id)
        _RecordingEngine.instances.append(self)

    def execute(self, initial_inputs, query):
        return iter(())

    def resume(self, state, **kwargs):
        return iter(())


@pytest.fixture
def recording_engine(monkeypatch):
    _RecordingEngine.instances = []
    monkeypatch.setattr("docsgpt.agents.workflow_agent.WorkflowEngine", _RecordingEngine)
    monkeypatch.setattr("docsgpt.agents.workflow_agent.db_readonly", nullcontext)
    return _RecordingEngine


def _agent(**overrides):
    kwargs = {
        "endpoint": "stream",
        "llm_name": "openai",
        "model_id": "gpt-4",
        "llm": SimpleNamespace(model_id="gpt-4"),
        "api_key": "test_key",
        "user_api_key": None,
        "prompt": "",
        "chat_history": [],
        "decoded_token": {"sub": "user1"},
        "attachments": [],
        "json_schema": None,
        "workflow": _EMBEDDED_GRAPH,
        "workflow_owner": "user1",
    }
    kwargs.update(overrides)
    with patch("docsgpt.agents.workflow_agent.log_activity", lambda **kw: lambda f: f):
        from docsgpt.agents.workflow_agent import WorkflowAgent

        return WorkflowAgent(**kwargs)


def _graph() -> WorkflowGraph:
    start = WorkflowNode(id="start", workflow_id="wf", type=NodeType.START, title="Start")
    return WorkflowGraph(workflow=Workflow(name="Flag"), nodes=[start], edges=[])


@pytest.mark.unit
class TestShowPromptDetail:
    def test_the_engine_hides_it_by_default(self):
        assert WorkflowEngine(_graph(), SimpleNamespace()).show_prompt_detail is False

    def test_the_preview_reaches_the_engine(self, recording_engine):
        list(_agent(show_prompt_detail=True)._gen_inner("q", log_context=None))
        assert recording_engine.instances[-1].show_prompt_detail is True

    def test_a_run_built_without_it_hides_it(self, recording_engine):
        list(_agent()._gen_inner("q", log_context=None))
        assert recording_engine.instances[-1].show_prompt_detail is False

    def test_a_resume_never_shows_it(self, recording_engine):
        agent = _agent(
            show_prompt_detail=True,
            resume={
                "run_id": "33333333-3333-3333-3333-333333333333",
                "run_user_id": "user1",
                "pg_workflow_id": None,
                "checkpoint": {"node_id": "n1", "state": {}, "step_count": 1},
                "prior_steps": [],
                "handle": None,
                "output": None,
            },
        )
        agent._resolve_owned_workflow_pg_id = lambda conn, owner: None
        assert agent.show_prompt_detail is False
        list(agent._gen_resumed("q"))
        assert recording_engine.instances[-1].show_prompt_detail is False

    @pytest.mark.parametrize("shown", [True, False])
    def test_a_loop_item_inherits_it(self, shown):
        engine = WorkflowEngine(_graph(), SimpleNamespace())
        engine.show_prompt_detail = shown
        loop = WorkflowNode(id="loop", workflow_id="wf", type=NodeType.LOOP, title="Loop")
        assert engine._loop_child(loop, 0, 1, threading.Event()).show_prompt_detail is shown

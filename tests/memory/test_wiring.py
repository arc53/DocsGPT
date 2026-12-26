"""What ties the memory updates to a paused turn, to Celery and to the user's task model."""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from docsgpt.api.user import tasks
from docsgpt.memory import processor

SWITCHES = {"update_after_conversation": True, "save_before_compression": True, "search": False}
CONVERSATION = "00000000-0000-0000-0000-000000000001"


def test_a_paused_turn_saves_the_agents_switches(agent_base_params, mock_llm_creator, mock_llm_handler_creator):
    from docsgpt.agents.classic_agent import ClassicAgent

    agent = ClassicAgent(**agent_base_params, agent_config={"memory": SWITCHES})

    assert agent.paused_turn_state()["memory"] == SWITCHES


def test_the_resumed_turn_gets_them_back(monkeypatch, pg_conn):
    from docsgpt.agents import agent_creator, tool_executor
    from docsgpt.api.answer.services import continuation_service, stream_processor
    from docsgpt.llm import llm_creator
    from docsgpt.llm.handlers import handler_creator

    service = MagicMock()
    service.claim_state.return_value = {
        "messages": [], "pending_tool_calls": [], "tools_dict": {}, "tool_schemas": [], "client_tools": None,
        "agent_config": {
            "model_id": "m1", "llm_name": "openai", "api_key": "k", "agent_type": "ClassicAgent", "memory": SWITCHES,
        },
    }
    created = {}
    monkeypatch.setattr(stream_processor, "db_readonly", lambda: nullcontext(pg_conn))
    monkeypatch.setattr(continuation_service, "ContinuationService", lambda: service)
    monkeypatch.setattr(llm_creator.LLMCreator, "create_llm", lambda *a, **kw: MagicMock())
    monkeypatch.setattr(handler_creator.LLMHandlerCreator, "create_handler", lambda *a, **kw: MagicMock())
    monkeypatch.setattr(
        tool_executor, "ToolExecutor", lambda **kw: MagicMock(client_tools=None, script_calls=0, search_calls=0)
    )
    monkeypatch.setattr(
        agent_creator.AgentCreator, "create_agent", lambda *a, **kw: created.update(kw) or MagicMock()
    )
    sp = stream_processor.StreamProcessor.__new__(stream_processor.StreamProcessor)
    sp.__dict__.update(
        data={}, decoded_token={"sub": "u"}, initial_user_id="u", model_id="m", model_user_id=None, agent_key=None,
        _agent_data=None, attachments=[], earlier_attachments=[], agent_config={}, conversation_id=CONVERSATION,
    )

    sp.resume_from_tool_actions(tool_actions=[], conversation_id=CONVERSATION)

    assert created["agent_config"]["memory"] == SWITCHES


def test_the_tasks_run_the_processor(monkeypatch):
    monkeypatch.setattr(processor, "process", lambda update_id: {"state": "completed", "id": update_id})
    monkeypatch.setattr(processor, "sweep", lambda: {"queued": 2})
    monkeypatch.setattr(processor, "cleanup", lambda: {"deleted": 3})
    monkeypatch.setattr("docsgpt.core.settings.settings.POSTGRES_URI", "postgresql://db")

    assert tasks.update_memory.run("u1") == {"state": "completed", "id": "u1"}
    assert tasks.sweep_memory_updates.run() == {"queued": 2}
    assert tasks.cleanup_memory_updates.run() == {"deleted": 3}
    # A worker that dies mid-update gives its message back.
    assert tasks.update_memory.acks_late is True
    # Queueing one that keeps a result waits a minute for the result store when Redis is down.
    assert tasks.update_memory.ignore_result is True


def test_the_work_runs_on_the_owners_task_model(monkeypatch):
    asked = {}
    llm = SimpleNamespace(agent_id=None)

    def create(model_id, user_id, **kwargs):
        asked.update(kwargs, model_id=model_id, user_id=user_id)
        return llm, "openai"

    monkeypatch.setattr("docsgpt.core.model_utils.get_task_model_id", lambda user_id: "small")
    monkeypatch.setattr("docsgpt.llm.llm_creator.create_stateless_llm", create)

    assert processor._build_llm({"id": "x", "user_id": "u1", "agent_id": "a1"}) == (llm, "small")
    assert asked == {"model_id": "small", "user_id": "u1", "source": "memory", "request_id": "memory:x"}
    assert llm.agent_id == "a1"

    monkeypatch.setattr("docsgpt.core.model_utils.get_task_model_id", lambda user_id: None)
    with pytest.raises(processor._NoModel):
        processor._build_llm({"id": "x", "user_id": "u1", "agent_id": "a1"})

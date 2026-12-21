"""A resumed turn's tools run under the conversation's own row id, as a normal turn's do.

Results a tool stores whole are kept under that id, and the tool step's download looks
them up by the row id, so a resume sent with an uppercase UUID or a legacy id must not
store them under the id as the request spelled it.
"""

from __future__ import annotations

from contextlib import nullcontext
from typing import Optional
from unittest.mock import MagicMock

import pytest

ROW_ID = "0a1b2c3d-0000-4000-8000-00000000abcd"
AGENT_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
ACTIONS = [{"call_id": "call-5", "decision": "approved"}]


def _state(conversation_id: Optional[str]) -> dict:
    state = {
        "messages": [],
        "pending_tool_calls": [
            {"call_id": "call-5", "name": "act", "arguments": {}, "pause_type": "awaiting_approval"}
        ],
        "tools_dict": {},
        "tool_schemas": [],
        "agent_config": {
            "model_id": "m1",
            "llm_name": "openai",
            "api_key": "k",
            "agent_type": "ClassicAgent",
            "agent_id": AGENT_ID,
            "reserved_message_id": "22222222-2222-2222-2222-222222222222",
        },
        "client_tools": None,
    }
    if conversation_id is not None:
        state["conversation_id"] = conversation_id
    return state


@pytest.fixture()
def resume_with(monkeypatch):
    """Resumes a turn against a mocked continuation service; returns the executor's conversation id."""
    from docsgpt.agents import agent_creator as ac_mod
    from docsgpt.agents import tool_executor as te_mod
    from docsgpt.api.answer.services import continuation_service as cont_mod
    from docsgpt.api.answer.services import stream_processor as sp_mod
    from docsgpt.llm import llm_creator as llm_creator_mod
    from docsgpt.llm.handlers import handler_creator as handler_mod

    monkeypatch.setattr(sp_mod, "db_readonly", lambda: nullcontext(MagicMock()))
    agents = MagicMock()
    agents.find_by_key.return_value = {"id": AGENT_ID, "user_id": "alice"}
    monkeypatch.setattr(sp_mod, "AgentsRepository", lambda conn: agents)
    monkeypatch.setattr(sp_mod, "refuse_if_owner_deactivated", lambda conn, agent: None)
    service = MagicMock()
    monkeypatch.setattr(cont_mod, "ContinuationService", lambda: service)
    monkeypatch.setattr(llm_creator_mod.LLMCreator, "create_llm", lambda *a, **kw: MagicMock())
    monkeypatch.setattr(handler_mod.LLMHandlerCreator, "create_handler", lambda *a, **kw: MagicMock())
    built = {}

    def _executor(**kwargs):
        built["executor"] = MagicMock(client_tools=None)
        return built["executor"]

    monkeypatch.setattr(te_mod, "ToolExecutor", _executor)
    monkeypatch.setattr(ac_mod.AgentCreator, "create_agent", lambda *a, **kw: MagicMock())

    def _run(request_id: str, state_row_id: Optional[str]) -> str:
        service.claim_state.return_value = _state(state_row_id)
        sp = sp_mod.StreamProcessor.__new__(sp_mod.StreamProcessor)
        sp.data = {}
        sp.decoded_token = {"sub": "alice"}
        sp.initial_user_id = "alice"
        sp.external_caller = False
        sp.conversation_id = request_id
        sp.agent_config = {}
        sp.reserved_message_id = None
        sp.resume_from_tool_actions(ACTIONS, request_id)
        return built["executor"].conversation_id

    return _run


class TestResumedToolsUseTheRowId:
    def test_an_uppercase_uuid_runs_under_the_lowercase_row_id(self, resume_with):
        assert resume_with(ROW_ID.upper(), ROW_ID) == ROW_ID

    def test_a_legacy_id_runs_under_the_row_it_resolved_to(self, resume_with):
        assert resume_with("65a1b2c3d4e5f60718293a4b", ROW_ID) == ROW_ID

    def test_without_the_row_id_an_uppercase_uuid_is_still_canonical(self, resume_with):
        assert resume_with(ROW_ID.upper(), None) == ROW_ID

"""A resumed turn knows who decided its approvals: the person resuming it, or the agent's API key (never its owner)."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from docsgpt.agents.tool_decisions import ToolDecider
from docsgpt.storage.db.repositories.tool_call_attempts import DECIDED_BY_API_KEY, DECIDED_BY_USER

CONV_ID = "00000000-0000-0000-0000-000000000001"
AGENT_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
ACTIONS = [{"call_id": "call-5", "decision": "approved"}]


def _state():
    return {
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


@pytest.fixture()
def resume(monkeypatch, pg_conn):
    """A processor whose resume runs against a mocked continuation service; yields it and the executor built."""
    from docsgpt.agents import agent_creator as ac_mod
    from docsgpt.agents import tool_executor as te_mod
    from docsgpt.api.answer.services import continuation_service as cont_mod
    from docsgpt.api.answer.services import stream_processor as sp_mod
    from docsgpt.llm import llm_creator as llm_creator_mod
    from docsgpt.llm.handlers import handler_creator as handler_mod

    monkeypatch.setattr(sp_mod, "db_readonly", lambda: nullcontext(pg_conn))
    agents = MagicMock()
    agents.find_by_key.return_value = {"id": AGENT_ID, "user_id": "owner"}
    monkeypatch.setattr(sp_mod, "AgentsRepository", lambda conn: agents)
    monkeypatch.setattr(sp_mod, "refuse_if_owner_deactivated", lambda conn, agent: None)

    service = MagicMock()
    service.claim_state.return_value = _state()
    monkeypatch.setattr(cont_mod, "ContinuationService", lambda: service)
    monkeypatch.setattr(llm_creator_mod.LLMCreator, "create_llm", lambda *a, **kw: MagicMock())
    monkeypatch.setattr(handler_mod.LLMHandlerCreator, "create_handler", lambda *a, **kw: MagicMock())
    built = {}

    def _executor(**kwargs):
        built["executor"] = MagicMock(client_tools=None)
        return built["executor"]

    monkeypatch.setattr(te_mod, "ToolExecutor", _executor)
    monkeypatch.setattr(ac_mod.AgentCreator, "create_agent", lambda *a, **kw: MagicMock())

    def _processor(*, data=None, token=None, external=False):
        sp = sp_mod.StreamProcessor.__new__(sp_mod.StreamProcessor)
        sp.data = data or {}
        sp.decoded_token = token
        sp.initial_user_id = (token or {}).get("sub")
        sp.external_caller = external
        sp.conversation_id = CONV_ID
        # A chat of the key's agent, as its owner reads it.
        sp._conversation_reads = {"owner": {"agent_id": AGENT_ID, "visibility": "hidden"}}
        sp.agent_config = {}
        sp.reserved_message_id = None
        return sp

    def _decider(sp) -> ToolDecider:
        before = datetime.now(timezone.utc)
        sp.resume_from_tool_actions(ACTIONS, CONV_ID)
        decider = built["executor"].tool_decider
        assert isinstance(decider, ToolDecider)
        assert before <= decider.at <= datetime.now(timezone.utc)
        return decider

    return _processor, _decider


class TestResumeKnowsWhoDecided:
    def test_a_signed_in_person_decides_as_themselves(self, resume):
        processor, decider_of = resume
        decider = decider_of(processor(token={"sub": "alice"}))
        assert (decider.kind, decider.user_id) == (DECIDED_BY_USER, "alice")

    def test_a_widget_or_api_key_decides_as_the_key_not_the_owner(self, resume):
        processor, decider_of = resume
        decider = decider_of(processor(data={"api_key": "agent-key"}))
        assert (decider.kind, decider.user_id) == (DECIDED_BY_API_KEY, None)

    def test_a_v1_client_decides_as_the_key_though_it_runs_as_the_owner(self, resume):
        processor, decider_of = resume
        decider = decider_of(processor(data={"api_key": "agent-key"}, token={"sub": "owner"}, external=True))
        assert (decider.kind, decider.user_id) == (DECIDED_BY_API_KEY, None)

    def test_the_owner_previewing_with_the_key_decides_as_themselves(self, resume):
        processor, decider_of = resume
        decider = decider_of(processor(data={"api_key": "agent-key"}, token={"sub": "owner"}))
        assert (decider.kind, decider.user_id) == (DECIDED_BY_USER, "owner")

    def test_a_personal_access_token_decides_as_its_person_through_the_token(self, resume):
        processor, decider_of = resume
        token = {"sub": "alice", "auth_method": "pat", "pat_id": "tok-1", "scopes": ["chat:run"]}
        decider = decider_of(processor(token=token))
        assert (decider.kind, decider.user_id, decider.token_id) == (DECIDED_BY_USER, "alice", "tok-1")

    def test_a_session_decides_with_no_token(self, resume):
        processor, decider_of = resume
        assert decider_of(processor(token={"sub": "alice"})).token_id is None

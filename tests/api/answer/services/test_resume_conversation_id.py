"""A resumed turn's tools run under the conversation's own row id, as a normal turn's do.

Results a tool stores whole are kept under that id, and the tool step's download looks
them up by the row id, so a resume sent with an uppercase UUID or a legacy id must not
store them under the id as the request spelled it.
"""

from __future__ import annotations

import json
from contextlib import contextmanager, nullcontext
from typing import Optional
from unittest.mock import MagicMock, patch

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
    # A Personal chat: no team workspace to recheck.
    monkeypatch.setattr(sp_mod.StreamProcessor, "_resume_workspace", lambda self, conversation_id: None)
    # The owner resuming their own chat with its agent: authorized.
    monkeypatch.setattr(
        sp_mod.StreamProcessor,
        "_authorize_resume",
        lambda self, conversation_id, config: {"id": AGENT_ID, "user_id": "alice"},
    )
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

    def _run(request_id: str, state_row_id: Optional[str], *, processor: bool = False):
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
        if processor:
            return sp, built["executor"]
        return built["executor"].conversation_id

    return _run


class TestResumedToolsUseTheRowId:
    def test_an_uppercase_uuid_runs_under_the_lowercase_row_id(self, resume_with):
        assert resume_with(ROW_ID.upper(), ROW_ID) == ROW_ID

    def test_a_legacy_id_runs_under_the_row_it_resolved_to(self, resume_with):
        assert resume_with("65a1b2c3d4e5f60718293a4b", ROW_ID) == ROW_ID

    def test_without_the_row_id_an_uppercase_uuid_is_still_canonical(self, resume_with):
        assert resume_with(ROW_ID.upper(), None) == ROW_ID

    @pytest.mark.parametrize("request_id", [ROW_ID.upper(), "65a1b2c3d4e5f60718293a4b"])
    def test_the_stream_is_handed_the_row_id(self, resume_with, request_id):
        sp, _ = resume_with(request_id, ROW_ID, processor=True)
        assert sp.conversation_id == ROW_ID


@pytest.fixture
def result_storage(tmp_path, monkeypatch):
    """Stored tool results go to a temporary local store."""
    from docsgpt.agents import tool_result_refs as refs
    from docsgpt.storage.local import LocalStorage

    store = LocalStorage(base_dir=str(tmp_path))
    monkeypatch.setattr(refs, "_storage", lambda: store)
    monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_RESULT_REFS_ENABLED", True, raising=False)
    return store


class TestTheOwnerDownloadsAResumedTurnsResult:
    """Resume, run the continuation through ``complete_stream``, then download what a tool stored."""

    LEGACY_ID = "65a1b2c3d4e5f60718293a4b"

    def _resumed_turn_stores(self, flask_app, resume_with, request_id: str, row_id: str) -> str:
        """Runs the resumed turn as the stream route does; returns the ref its tool stored."""
        from docsgpt.agents import tool_result_refs as refs
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        sp, executor = resume_with(request_id, row_id, processor=True)
        executor.user = "alice"
        stored = {}

        def continuation(**kwargs):
            # A tool's result too large for the model, stored as the turn runs.
            stored["ref"] = refs.store_result([{"id": i} for i in range(50)], executor=executor, tool="list").ref
            yield {"answer": "Done."}

        agent = MagicMock(tool_calls=[], tool_executor=executor, compression_metadata=None, compression_saved=False)
        agent.gen_continuation.side_effect = continuation
        resource = BaseAnswerResource()
        resource.conversation_service = MagicMock()
        # The turn's user_logs row commits in a session of its own, outside ``pg_conn``.
        resource._persist_turn_log = MagicMock()
        with flask_app.app_context():
            list(
                resource.complete_stream(
                    question="", agent=agent, conversation_id=sp.conversation_id, user_api_key=None,
                    decoded_token={"sub": "alice"}, should_persist=False, model_id="gpt-4",
                    _continuation={"messages": [], "tools_dict": {}, "pending_tool_calls": [], "tool_actions": []},
                )
            )
        return stored["ref"]

    def _download(self, flask_app, pg_conn, conversation_id: str, ref: str, user: str = "alice"):
        from docsgpt.api.user.conversations.routes import ConversationToolResult

        @contextmanager
        def _conn():
            yield pg_conn

        with patch("docsgpt.api.user.conversations.routes.db_readonly", _conn), flask_app.test_request_context(
            f"/api/conversation_tool_result?conversation_id={conversation_id}&ref={ref}"
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            return ConversationToolResult().get()

    @pytest.mark.parametrize("spelling", ["uppercase", "legacy"])
    def test_a_resume_by_another_spelling_of_the_id_keeps_the_result_downloadable(
        self, flask_app, pg_conn, resume_with, result_storage, spelling
    ):
        from docsgpt.storage.db.repositories.conversations import ConversationsRepository

        row = ConversationsRepository(pg_conn).create("alice", name="Items", legacy_mongo_id=self.LEGACY_ID)
        row_id = str(row["id"])
        request_id = row_id.upper() if spelling == "uppercase" else self.LEGACY_ID

        ref = self._resumed_turn_stores(flask_app, resume_with, request_id, row_id)

        # The tool step asks with the id the chat was loaded under: the row's.
        response = self._download(flask_app, pg_conn, row_id, ref)
        assert response.status_code == 200
        assert json.loads(response.get_data()) == [{"id": i} for i in range(50)]
        assert self._download(flask_app, pg_conn, row_id, ref, user="mallory").status_code == 404

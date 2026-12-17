"""Chats on an agent that has a public link.

The link token (``agents.shared_token``) belongs to the agent. A chat never
stores it: ``conversations.shared_token`` is unique, so a copy would let only
one chat per agent save. Everyone who is not the agent's owner chats as
shared usage (a team agent's members, admins included, people a personal
agent reaches through a team share, link users), and each of them must be
able to start any number of chats. The chats are driven the way the stream
route drives them: the processor resolves the caller and the agent, then the
conversation service reserves the turn and saves the answer.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from unittest.mock import MagicMock, Mock

import pytest
from flask import Flask, request
from sqlalchemy import text

from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
from docsgpt.storage.db.repositories.team_resource_grants import TeamResourceGrantsRepository
from docsgpt.storage.db.repositories.teams import TeamsRepository
from docsgpt.storage.db.repositories.users import UsersRepository
from docsgpt.workspaces.context import WORKSPACE_HEADER
from docsgpt.workspaces.principal import principal_id


@pytest.fixture
def use_conn(monkeypatch, pg_conn):
    @contextmanager
    def _yield():
        yield pg_conn

    for module in (
        "docsgpt.api.answer.services.stream_processor",
        "docsgpt.api.answer.services.conversation_service",
    ):
        monkeypatch.setattr(f"{module}.db_readonly", _yield)
        monkeypatch.setattr(f"{module}.db_session", _yield)
    return pg_conn


def _team(conn, owner="alice", members=(("adam", "team_admin"), ("eddie", "team_editor"), ("vera", "team_viewer"))):
    team = TeamsRepository(conn).create("Ops", f"ops-{uuid.uuid4().hex[:6]}", owner)
    tid = str(team["id"])
    repo = TeamMembersRepository(conn)
    repo.add_member(tid, owner, role="team_admin")
    for user, role in members:
        repo.add_member(tid, user, role=role)
    return tid, principal_id(tid)


def _published(conn, owner, token="link-token") -> str:
    agent = AgentsRepository(conn).create(
        owner, "Bot", "published", key=f"key-{uuid.uuid4().hex[:8]}", shared=True, shared_token=token,
        access_payer_id="alice",
    )
    return str(agent["id"])


def _turn(caller, agent_id, *, workspace=None, reserve=True, extra=None):
    """One turn of a new chat as the stream route runs it; returns the new conversation's id."""
    from docsgpt.api.answer.services.conversation_service import ConversationService
    from docsgpt.api.answer.services.stream_processor import StreamProcessor

    headers = {WORKSPACE_HEADER: workspace} if workspace else {}
    with Flask(__name__).test_request_context("/stream", method="POST", headers=headers):
        request.decoded_token = {"sub": caller}
        proc = StreamProcessor({"question": "q", "agent_id": agent_id, **(extra or {})}, {"sub": caller})
        proc._configure_agent()
    common = {
        "agent_id": proc.agent_id,
        "is_shared_usage": proc.is_shared_usage,
        "api_key": proc.agent_config.get("user_api_key"),
        **({"team_id": proc.workspace_team_id} if proc.workspace_team_id else {}),
    }
    service = ConversationService()
    conversation_id = None
    if reserve:
        conversation_id = service.save_user_question(
            None, "q", proc.decoded_token, visibility="listed", **common
        )["conversation_id"]
    llm = Mock()
    llm.gen.return_value = "A title"
    return service.save_conversation(
        conversation_id, "q", "an answer", "", [], [], llm, "gpt-4", proc.decoded_token,
        index=0 if reserve else None, visibility="listed", **common,
    )


def _rows(conn, agent_id):
    return [
        dict(r._mapping)
        for r in conn.execute(
            text(
                "SELECT c.id::text AS id, c.user_id, c.is_shared_usage, c.shared_token, "
                "c.team_id::text AS team_id, count(m.id) AS messages "
                "FROM conversations c LEFT JOIN conversation_messages m ON m.conversation_id = c.id "
                "WHERE c.agent_id = CAST(:a AS uuid) GROUP BY c.id"
            ),
            {"a": agent_id},
        ).fetchall()
    ]


class TestEveryoneStartsSeveralChats:
    def test_a_team_admin_starts_several_chats_on_a_published_team_agent(self, use_conn):
        tid, principal = _team(use_conn)
        aid = _published(use_conn, principal)
        ids = [_turn("adam", aid) for _ in range(3)]
        rows = _rows(use_conn, aid)
        assert {r["id"] for r in rows} == set(ids)
        for row in rows:
            assert row["user_id"] == "adam"
            assert row["is_shared_usage"] is True
            assert row["shared_token"] is None
            assert row["team_id"] == tid
            assert row["messages"] == 1

    def test_every_team_role_starts_chats_on_the_same_agent(self, use_conn):
        _, principal = _team(use_conn)
        aid = _published(use_conn, principal)
        callers = ["alice", "adam", "eddie", "vera"] * 2
        ids = [_turn(caller, aid) for caller in callers]
        rows = _rows(use_conn, aid)
        assert len(rows) == len(ids) == len(set(ids))
        assert all(r["shared_token"] is None and r["messages"] == 1 for r in rows)
        assert sorted(r["user_id"] for r in rows) == sorted(callers)

    def test_the_save_without_a_reserved_turn_creates_each_chat_too(self, use_conn):
        _, principal = _team(use_conn)
        aid = _published(use_conn, principal)
        ids = [_turn(caller, aid, reserve=False) for caller in ("adam", "vera", "adam")]
        rows = _rows(use_conn, aid)
        assert {r["id"] for r in rows} == set(ids)
        assert all(r["shared_token"] is None for r in rows)

    def test_link_users_and_the_owner_start_several_chats_on_a_personal_agent(self, use_conn):
        aid = _published(use_conn, "alice")
        users = UsersRepository(use_conn)
        for visitor in ("eve", "mallory"):
            users.upsert(visitor)
            users.add_shared(visitor, aid)
        callers = ["eve", "mallory", "alice", "eve", "mallory", "alice"]
        for caller in callers:
            _turn(caller, aid)
        rows = _rows(use_conn, aid)
        assert len(rows) == len(callers)
        for row in rows:
            assert row["shared_token"] is None
            assert row["is_shared_usage"] is (row["user_id"] != "alice")
            assert row["team_id"] is None

    def test_a_link_user_who_presents_the_token_starts_several_chats(self, use_conn):
        aid = _published(use_conn, "alice", token="tok-present")
        for _ in range(2):
            _turn("eve", aid, extra={"shared_token": "tok-present"})
        rows = _rows(use_conn, aid)
        assert len(rows) == 2
        assert all(r["is_shared_usage"] and r["shared_token"] is None for r in rows)

    def test_members_of_a_team_a_personal_agent_is_shared_with_start_several_chats(self, use_conn):
        tid, _ = _team(use_conn)
        aid = _published(use_conn, "alice")
        TeamResourceGrantsRepository(use_conn).grant(tid, "agent", aid, "alice", "alice", access_level="viewer")
        for caller in ("vera", "eddie", "vera", "eddie"):
            _turn(caller, aid)
        rows = _rows(use_conn, aid)
        assert len(rows) == 4
        assert all(r["is_shared_usage"] and r["shared_token"] is None for r in rows)


class TestTheAgentKeyCarriesNoLink:
    def test_get_agent_key_returns_the_key_and_the_shared_flag_only(self, use_conn):
        from docsgpt.api.answer.services.stream_processor import StreamProcessor

        _, principal = _team(use_conn)
        aid = _published(use_conn, principal, token="tok-team")
        result = StreamProcessor({}, {"sub": "adam"})._get_agent_key(aid, "adam")
        assert len(result) == 2
        assert result[1] is True
        assert "tok-team" not in result


def _post_stream(conn, caller, agent_id, workspace=None):
    """POST ``/stream`` through the real route, processor and save path; only the model is stubbed.

    Returns the SSE frames the client receives.
    """
    import json

    from docsgpt.api.answer.routes.base import BaseAnswerResource
    from docsgpt.api.answer.routes.stream import StreamResource
    from docsgpt.api.answer.services.stream_processor import StreamProcessor

    @contextmanager
    def _yield():
        yield conn

    agent = MagicMock()
    agent.gen.return_value = iter([{"answer": "an answer"}])
    agent.tool_calls = []
    # No input guardrails on this agent.
    agent.apply_input_guardrails = None
    title_llm = Mock()
    title_llm.gen.return_value = "A title"

    def _build(self, question):
        self.request_id = str(uuid.uuid4())
        self._configure_agent()
        self.model_id, self.model_user_id = "gpt-4", None
        return agent

    targets = (
        "docsgpt.api.answer.routes.base.db_readonly",
        "docsgpt.api.answer.routes.base.db_session",
        "docsgpt.streaming.message_journal.db_session",
    )
    headers = {WORKSPACE_HEADER: workspace} if workspace else {}
    body = {"question": "q", "agent_id": agent_id, "save_conversation": True, "visibility": "listed"}
    app = Flask(__name__)
    with pytest.MonkeyPatch.context() as mp:
        for target in targets:
            mp.setattr(target, _yield)
        mp.setattr(StreamProcessor, "build_agent", _build)
        mp.setattr(BaseAnswerResource, "check_usage", lambda *a, **kw: None)
        mp.setattr("docsgpt.api.answer.routes.base.LLMCreator.create_llm", lambda *a, **kw: title_llm)
        with app.test_request_context("/stream", method="POST", json=body, headers=headers):
            request.decoded_token = {"sub": caller}
            response = StreamResource().post()
            raw = b"".join(
                chunk if isinstance(chunk, bytes) else chunk.encode() for chunk in response.response
            ).decode()
    return [
        json.loads(line[len("data:"):])
        for line in raw.splitlines()
        if line.startswith("data:") and line[len("data:"):].strip().startswith("{")
    ]


class TestTheStreamRouteSavesEveryChat:
    """The route as the client calls it: a copied link would fail every chat after the first."""

    def test_a_team_admin_and_a_viewer_each_start_several_chats(self, use_conn):
        tid, principal = _team(use_conn)
        aid = _published(use_conn, principal)
        ids = []
        for caller in ("adam", "vera", "adam", "vera"):
            frames = _post_stream(use_conn, caller, aid, workspace=tid)
            assert [f for f in frames if f.get("type") == "error"] == []
            ids.append(next(f["id"] for f in frames if f.get("type") == "id"))
        rows = _rows(use_conn, aid)
        assert {r["id"] for r in rows} == set(ids) and len(ids) == 4
        assert all(r["shared_token"] is None and r["messages"] == 1 for r in rows)

    def test_link_users_each_start_several_chats(self, use_conn):
        aid = _published(use_conn, "alice")
        users = UsersRepository(use_conn)
        for visitor in ("eve", "mallory"):
            users.upsert(visitor)
            users.add_shared(visitor, aid)
        for caller in ("eve", "mallory", "eve"):
            frames = _post_stream(use_conn, caller, aid)
            assert [f for f in frames if f.get("type") == "error"] == []
        rows = _rows(use_conn, aid)
        assert len(rows) == 3
        assert all(r["shared_token"] is None for r in rows)


class TestPresentingTheLinkRecordsIt:
    """A caller who came in with the link's token keeps it, as opening the link page records them."""

    def test_a_signed_in_caller_presenting_the_token_is_recorded_and_carries_on_without_it(self, use_conn):
        from docsgpt.api.user.conversations.agent_links import agent_link_tokens
        from docsgpt.storage.db.repositories.conversations import ConversationsRepository

        aid = _published(use_conn, "alice", token="tok-present")
        cid = _turn("eve", aid, extra={"shared_token": "tok-present"})
        assert UsersRepository(use_conn).has_shared("eve", aid)
        # The chat's next turn carries only the agent, as the web app sends it.
        follow_up = _turn("eve", aid)
        assert follow_up
        chat = ConversationsRepository(use_conn).get_any(cid, "eve")
        assert agent_link_tokens(use_conn, "eve", [chat]) == {cid: "tok-present"}

    def test_a_team_member_presenting_the_token_is_not_recorded(self, use_conn):
        _, principal = _team(use_conn)
        aid = _published(use_conn, principal, token="tok-team")
        _turn("vera", aid, extra={"shared_token": "tok-team"})
        assert not UsersRepository(use_conn).has_shared("vera", aid)

    def test_the_owner_presenting_the_token_is_not_recorded(self, use_conn):
        aid = _published(use_conn, "alice", token="tok-own")
        _turn("alice", aid, extra={"shared_token": "tok-own"})
        assert not UsersRepository(use_conn).has_shared("alice", aid)

    def test_a_wrong_token_records_nothing_and_is_refused(self, use_conn):
        aid = _published(use_conn, "alice", token="tok-real")
        with pytest.raises(Exception, match="Unauthorized"):
            _turn("eve", aid, extra={"shared_token": "tok-guess"})
        assert not UsersRepository(use_conn).has_shared("eve", aid)

    def test_a_failed_record_does_not_refuse_the_turn(self, use_conn, monkeypatch):
        from docsgpt.api.answer.services import stream_processor

        aid = _published(use_conn, "alice", token="tok-present")

        @contextmanager
        def _broken():
            raise RuntimeError("database unavailable")
            yield  # pragma: no cover

        real_session = stream_processor.db_session
        calls = {"n": 0}

        @contextmanager
        def _first_write_fails():
            calls["n"] += 1
            if calls["n"] == 1:
                with _broken() as conn:
                    yield conn
            else:
                with real_session() as conn:
                    yield conn

        monkeypatch.setattr(stream_processor, "db_session", _first_write_fails)
        assert _turn("eve", aid, extra={"shared_token": "tok-present"})
        assert not UsersRepository(use_conn).has_shared("eve", aid)

    def test_a_failed_lookup_of_the_record_does_not_refuse_the_turn(self, use_conn, monkeypatch):
        aid = _published(use_conn, "alice", token="tok-present")

        def _lookup_fails(self, user_id, agent_id):
            raise RuntimeError("database unavailable")

        monkeypatch.setattr(UsersRepository, "has_shared", _lookup_fails)
        assert _turn("eve", aid, extra={"shared_token": "tok-present"})

    def test_a_caller_already_recorded_is_not_written_again(self, use_conn, monkeypatch):
        aid = _published(use_conn, "alice", token="tok-present")
        users = UsersRepository(use_conn)
        users.upsert("eve")
        users.add_shared("eve", aid)
        writes = []
        monkeypatch.setattr(UsersRepository, "add_shared", lambda self, u, a: writes.append((u, a)))
        _turn("eve", aid, extra={"shared_token": "tok-present"})
        assert writes == []

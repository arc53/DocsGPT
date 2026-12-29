"""The agent link the conversation API shows for a chat.

A chat with someone else's agent opens on that agent's public page, so the
conversation endpoints return the agent's link token. It is read from the
agent, never from the chat, and only for someone who opened the link or may
manage the agent's access details.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from flask import Flask, request

from docsgpt.api.user.conversations.agent_links import agent_link_tokens
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.conversations import ConversationsRepository
from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
from docsgpt.storage.db.repositories.team_resource_grants import TeamResourceGrantsRepository
from docsgpt.storage.db.repositories.teams import TeamsRepository
from docsgpt.storage.db.repositories.users import UsersRepository
from docsgpt.workspaces.context import WORKSPACE_HEADER
from docsgpt.workspaces.principal import principal_id


def _team(conn):
    team = TeamsRepository(conn).create("Ops", f"ops-{uuid.uuid4().hex[:6]}", "alice")
    tid = str(team["id"])
    members = TeamMembersRepository(conn)
    members.add_member(tid, "alice", role="team_admin")
    members.add_member(tid, "adam", role="team_admin")
    members.add_member(tid, "vera", role="team_viewer")
    return tid, principal_id(tid)


def _agent(conn, owner, *, shared=True, token="link-token") -> str:
    return str(
        AgentsRepository(conn).create(owner, "Bot", "published", shared=shared, shared_token=token)["id"]
    )


def _chat(conn, user, agent_id, *, shared_usage=True, team_id=None, stored=None) -> dict:
    return ConversationsRepository(conn).create(
        user, "Chat", agent_id=agent_id, is_shared_usage=shared_usage, team_id=team_id, shared_token=stored,
        visibility="listed",
    )


def _opened(conn, user, agent_id):
    users = UsersRepository(conn)
    users.upsert(user)
    users.add_shared(user, agent_id)


class TestAgentLinkTokens:
    def test_a_link_user_who_opened_the_link_sees_it(self, pg_conn):
        aid = _agent(pg_conn, "alice")
        _opened(pg_conn, "eve", aid)
        chat = _chat(pg_conn, "eve", aid)
        assert agent_link_tokens(pg_conn, "eve", [chat]) == {str(chat["id"]): "link-token"}

    def test_a_team_admin_who_manages_the_link_sees_it(self, pg_conn):
        tid, principal = _team(pg_conn)
        aid = _agent(pg_conn, principal)
        chat = _chat(pg_conn, "adam", aid, team_id=tid)
        assert agent_link_tokens(pg_conn, "adam", [chat]) == {str(chat["id"]): "link-token"}

    def test_a_team_viewer_does_not_see_it(self, pg_conn):
        tid, principal = _team(pg_conn)
        aid = _agent(pg_conn, principal)
        chat = _chat(pg_conn, "vera", aid, team_id=tid)
        assert agent_link_tokens(pg_conn, "vera", [chat]) == {}

    def test_someone_who_never_opened_the_link_does_not_see_it(self, pg_conn):
        aid = _agent(pg_conn, "alice")
        chat = _chat(pg_conn, "eve", aid)
        assert agent_link_tokens(pg_conn, "eve", [chat]) == {}

    def test_the_owners_own_chat_shows_none(self, pg_conn):
        aid = _agent(pg_conn, "alice")
        chat = _chat(pg_conn, "alice", aid, shared_usage=False)
        assert agent_link_tokens(pg_conn, "alice", [chat]) == {}

    def test_a_link_turned_off_shows_none(self, pg_conn):
        aid = _agent(pg_conn, "alice")
        _opened(pg_conn, "eve", aid)
        chat = _chat(pg_conn, "eve", aid)
        AgentsRepository(pg_conn).update(aid, "alice", {"shared": False, "shared_token": None})
        assert agent_link_tokens(pg_conn, "eve", [chat]) == {}

    def test_an_empty_token_shows_none(self, pg_conn):
        aid = _agent(pg_conn, "alice", token="")
        _opened(pg_conn, "eve", aid)
        assert agent_link_tokens(pg_conn, "eve", [_chat(pg_conn, "eve", aid)]) == {}

    def test_a_replaced_link_shows_its_new_token(self, pg_conn):
        aid = _agent(pg_conn, "alice", token="old-token")
        _opened(pg_conn, "eve", aid)
        chat = _chat(pg_conn, "eve", aid)
        AgentsRepository(pg_conn).update(aid, "alice", {"shared_token": "new-token"})
        assert agent_link_tokens(pg_conn, "eve", [chat]) == {str(chat["id"]): "new-token"}

    def test_a_copy_stored_on_the_chat_is_never_shown(self, pg_conn):
        tid, principal = _team(pg_conn)
        aid = _agent(pg_conn, principal, token="team-token")
        chat = _chat(pg_conn, "vera", aid, team_id=tid, stored="team-token")
        assert agent_link_tokens(pg_conn, "vera", [chat]) == {}

    def test_a_link_users_older_chat_reopens_on_the_copy_that_is_still_current(self, pg_conn):
        aid = _agent(pg_conn, "alice")
        older = _chat(pg_conn, "eve", aid, stored="link-token")
        newer = _chat(pg_conn, "eve", aid)
        assert agent_link_tokens(pg_conn, "eve", [older, newer]) == {str(older["id"]): "link-token"}

    def test_a_copy_of_a_replaced_link_is_not_shown(self, pg_conn):
        aid = _agent(pg_conn, "alice", token="old-token")
        chat = _chat(pg_conn, "eve", aid, stored="old-token")
        AgentsRepository(pg_conn).update(aid, "alice", {"shared_token": "new-token"})
        assert agent_link_tokens(pg_conn, "eve", [chat]) == {}

    def test_a_copy_of_a_link_turned_off_is_not_shown(self, pg_conn):
        aid = _agent(pg_conn, "alice")
        chat = _chat(pg_conn, "eve", aid, stored="link-token")
        AgentsRepository(pg_conn).update(aid, "alice", {"shared": False})
        assert agent_link_tokens(pg_conn, "eve", [chat]) == {}

    def test_a_copy_on_someone_elses_chat_is_not_shown(self, pg_conn):
        aid = _agent(pg_conn, "alice")
        chat = _chat(pg_conn, "eve", aid, stored="link-token")
        assert agent_link_tokens(pg_conn, "mallory", [chat]) == {}

    def test_a_copy_on_a_team_chat_is_not_shown_to_someone_who_left_the_team(self, pg_conn):
        tid, principal = _team(pg_conn)
        aid = _agent(pg_conn, principal, token="team-token")
        chat = _chat(pg_conn, "vera", aid, team_id=tid, stored="team-token")
        TeamMembersRepository(pg_conn).remove_member(tid, "vera")
        assert agent_link_tokens(pg_conn, "vera", [chat]) == {}

    def test_a_copy_is_not_shown_to_someone_the_agent_is_shared_with(self, pg_conn):
        tid, _ = _team(pg_conn)
        aid = _agent(pg_conn, "alice", token="alice-token")
        TeamResourceGrantsRepository(pg_conn).grant(tid, "agent", aid, "alice", "alice", access_level="viewer")
        chat = _chat(pg_conn, "vera", aid, stored="alice-token")
        assert agent_link_tokens(pg_conn, "vera", [chat]) == {}

    def test_every_chat_on_the_agent_gets_the_link_and_agentless_chats_are_skipped(self, pg_conn):
        aid = _agent(pg_conn, "alice")
        _opened(pg_conn, "eve", aid)
        chats = [_chat(pg_conn, "eve", aid), _chat(pg_conn, "eve", aid), _chat(pg_conn, "eve", None)]
        assert agent_link_tokens(pg_conn, "eve", chats) == {
            str(chats[0]["id"]): "link-token",
            str(chats[1]["id"]): "link-token",
        }

    def test_chats_on_several_agents_are_resolved_each_for_the_reader(self, pg_conn):
        tid, principal = _team(pg_conn)
        team_agent = _agent(pg_conn, principal, token="team-token")
        public_agent = _agent(pg_conn, "bob", token="public-token")
        _opened(pg_conn, "vera", public_agent)
        on_team = _chat(pg_conn, "vera", team_agent, team_id=tid)
        on_public = _chat(pg_conn, "vera", public_agent)
        assert agent_link_tokens(pg_conn, "vera", [on_team, on_public]) == {str(on_public["id"]): "public-token"}

    def test_the_readers_opened_links_are_read_once_for_every_agent(self, pg_conn):
        agents = [_agent(pg_conn, "alice", token=f"token-{n}") for n in range(3)]
        for aid in agents:
            _opened(pg_conn, "eve", aid)
        chats = [_chat(pg_conn, "eve", aid) for aid in agents]
        with patch.object(UsersRepository, "get", autospec=True, side_effect=UsersRepository.get) as get, patch(
            "docsgpt.api.user.conversations.agent_links.resolve"
        ) as access:
            tokens = agent_link_tokens(pg_conn, "eve", chats)
        assert tokens == {str(c["id"]): f"token-{n}" for n, c in enumerate(chats)}
        assert get.call_count == 1
        access.assert_not_called()

    def test_a_reader_who_may_not_read_agents_sees_no_link(self, pg_conn):
        aid = _agent(pg_conn, "alice")
        _opened(pg_conn, "eve", aid)
        chat = _chat(pg_conn, "eve", aid)
        assert agent_link_tokens(pg_conn, "eve", [chat], readable_agents=set()) == {}

    def test_only_the_agents_a_reader_may_read_show_their_link(self, pg_conn):
        shown, hidden = _agent(pg_conn, "alice", token="shown"), _agent(pg_conn, "alice", token="hidden")
        chats = []
        for aid in (shown, hidden):
            _opened(pg_conn, "eve", aid)
            chats.append(_chat(pg_conn, "eve", aid))
        assert agent_link_tokens(pg_conn, "eve", chats, readable_agents={shown.upper()}) == {
            str(chats[0]["id"]): "shown"
        }

    def test_no_reader_sees_nothing(self, pg_conn):
        aid = _agent(pg_conn, "alice")
        assert agent_link_tokens(pg_conn, None, [_chat(pg_conn, "eve", aid)]) == {}

    def test_a_failed_access_check_shows_nothing(self, pg_conn):
        tid, principal = _team(pg_conn)
        aid = _agent(pg_conn, principal)
        chat = _chat(pg_conn, "adam", aid, team_id=tid)
        with patch(
            "docsgpt.api.user.conversations.agent_links.resolve", side_effect=RuntimeError("boom")
        ):
            assert agent_link_tokens(pg_conn, "adam", [chat]) == {}

    def test_no_shared_usage_chats_reads_no_agents(self, pg_conn):
        aid = _agent(pg_conn, "alice")
        chat = _chat(pg_conn, "alice", aid, shared_usage=False)
        with patch.object(pg_conn, "execute", wraps=pg_conn.execute) as spy:
            assert agent_link_tokens(pg_conn, "alice", [chat]) == {}
        spy.assert_not_called()


@contextmanager
def _routes_db(conn):
    @contextmanager
    def _yield():
        yield conn

    with patch("docsgpt.api.user.conversations.routes.db_readonly", _yield), patch(
        "docsgpt.api.user.conversations.routes.db_session", _yield
    ):
        yield


def _call(conn, resource, path, user, workspace=None, claims=None):
    headers = {WORKSPACE_HEADER: workspace} if workspace else {}
    with _routes_db(conn), Flask(__name__).test_request_context(path, headers=headers):
        request.decoded_token = {"sub": user, **(claims or {})}
        return resource().get()


def _pat(*scopes, agents=None):
    """The claims of a personal access token with ``scopes``, limited to ``agents`` when given."""
    return {
        "auth_method": "pat",
        "scopes": sorted(scopes),
        "resource_filter": {"agents": agents} if agents is not None else {},
    }


@pytest.fixture
def team_chats(pg_conn):
    """A published team agent; the admin's and the viewer's chats on it, each holding a stored copy."""
    tid, principal = _team(pg_conn)
    aid = _agent(pg_conn, principal, token="team-token")
    admin_chat = _chat(pg_conn, "adam", aid, team_id=tid, stored=None)
    viewer_chat = _chat(pg_conn, "vera", aid, team_id=tid, stored="team-token")
    for chat, text in ((admin_chat, "zebra admin"), (viewer_chat, "zebra viewer")):
        ConversationsRepository(pg_conn).append_message(str(chat["id"]), {"prompt": text, "response": "ok"})
    return tid, str(admin_chat["id"]), str(viewer_chat["id"])


class TestConversationEndpoints:
    def test_single_conversation(self, pg_conn, team_chats):
        from docsgpt.api.user.conversations.routes import GetSingleConversation

        tid, admin_chat, viewer_chat = team_chats
        admin = _call(pg_conn, GetSingleConversation, f"/api/get_single_conversation?id={admin_chat}", "adam")
        viewer = _call(pg_conn, GetSingleConversation, f"/api/get_single_conversation?id={viewer_chat}", "vera")
        assert admin.status_code == 200 and admin.json["shared_token"] == "team-token"
        assert viewer.status_code == 200 and viewer.json["shared_token"] is None
        assert viewer.json["is_shared_usage"] is True

    def test_conversation_list(self, pg_conn, team_chats):
        from docsgpt.api.user.conversations.routes import GetConversations

        tid, admin_chat, viewer_chat = team_chats
        admin = _call(pg_conn, GetConversations, "/api/get_conversations", "adam", workspace=tid)
        viewer = _call(pg_conn, GetConversations, "/api/get_conversations", "vera", workspace=tid)
        assert [(c["id"], c["shared_token"]) for c in admin.json] == [(admin_chat, "team-token")]
        assert [(c["id"], c["shared_token"]) for c in viewer.json] == [(viewer_chat, None)]

    def test_conversation_search(self, pg_conn, team_chats):
        from docsgpt.api.user.conversations.routes import SearchConversations

        tid, admin_chat, viewer_chat = team_chats
        admin = _call(pg_conn, SearchConversations, "/api/search_conversations?q=zebra", "adam", workspace=tid)
        viewer = _call(pg_conn, SearchConversations, "/api/search_conversations?q=zebra", "vera", workspace=tid)
        assert [(c["id"], c["shared_token"]) for c in admin.json] == [(admin_chat, "team-token")]
        assert [(c["id"], c["shared_token"]) for c in viewer.json] == [(viewer_chat, None)]

    def test_a_token_that_only_reads_conversations_gets_no_link(self, pg_conn, team_chats):
        from docsgpt.api.user.conversations.routes import (
            GetConversations,
            GetSingleConversation,
            SearchConversations,
        )

        tid, admin_chat, _ = team_chats
        claims = _pat("conversations:read")
        single = _call(pg_conn, GetSingleConversation, f"/api/get_single_conversation?id={admin_chat}", "adam",
                       claims=claims)
        listed = _call(pg_conn, GetConversations, "/api/get_conversations", "adam", workspace=tid, claims=claims)
        found = _call(pg_conn, SearchConversations, "/api/search_conversations?q=zebra", "adam", workspace=tid,
                      claims=claims)
        assert single.status_code == 200 and single.json["shared_token"] is None
        assert [c["shared_token"] for c in listed.json] == [None]
        assert [c["shared_token"] for c in found.json] == [None]

    def test_a_token_that_reads_the_agent_gets_its_link(self, pg_conn, team_chats):
        from docsgpt.api.user.conversations.routes import GetSingleConversation

        tid, admin_chat, _ = team_chats
        path = f"/api/get_single_conversation?id={admin_chat}"
        agent_id = _call(pg_conn, GetSingleConversation, path, "adam").json["agent_id"]
        readers = {
            "agents:read": _pat("conversations:read", "agents:read"),
            "agents:read, this agent allowed": _pat("conversations:read", "agents:read", agents=[agent_id]),
            "agents:read, another agent allowed": _pat("conversations:read", "agents:read", agents=[str(uuid.uuid4())]),
        }
        seen = {name: _call(pg_conn, GetSingleConversation, path, "adam", claims=claims).json["shared_token"]
                for name, claims in readers.items()}
        assert seen == {
            "agents:read": "team-token",
            "agents:read, this agent allowed": "team-token",
            "agents:read, another agent allowed": None,
        }

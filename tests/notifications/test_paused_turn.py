"""A paused chat turn tells the person it waits on, wherever they are.

An approval keeps its ``tool.approval.required`` event (the approval toast and
Activity read it) and also goes through ``notify_user``, so a person with no
tab gets a push and the chat is marked unread. A question goes through
``notify_user`` alone; the app shows it as a toast.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager

import pytest
from docsgpt.notifications import paused_turn
from docsgpt.storage.db.repositories.conversations import ConversationsRepository
from docsgpt.storage.db.repositories.teams import TeamsRepository

APPROVAL = {
    "call_id": "a1",
    "name": "send_email",
    "tool_name": "gmail",
    "action_name": "send_email",
    "arguments": {"to": "x@example.com"},
    "pause_type": "awaiting_approval",
}
QUESTION = {
    "call_id": "q1",
    "name": "ask_user",
    "tool_name": "ask_user",
    "action_name": "ask_user",
    "arguments": {"message": None, "questions": [{"text": "Which **carrier** should I use?", "options": []}]},
    "pause_type": "awaiting_answer",
}
CLIENT = {"call_id": "c1", "name": "create_file", "tool_name": "create_file", "pause_type": "requires_client_execution"}


@pytest.fixture
def sent(monkeypatch):
    """Record events and notifications instead of sending them; the chat is unnamed."""
    record: dict = {"events": [], "notices": []}
    monkeypatch.setattr(
        paused_turn, "publish_user_event", lambda *args, **kwargs: record["events"].append((args, kwargs)) or "1-0"
    )
    monkeypatch.setattr(paused_turn, "notify_user", lambda **kwargs: record["notices"].append(kwargs))
    monkeypatch.setattr(paused_turn, "_chat_of", lambda conversation_id: {})
    return record


class TestApproval:
    def test_publishes_the_approval_event_and_notifies(self, sent):
        paused_turn.notify_paused_turn(
            user_id="u1", conversation_id="conv-1", message_id="m1", pending_tool_calls=[APPROVAL, CLIENT]
        )
        [(args, kwargs)] = sent["events"]
        assert args[0] == "u1"
        assert args[1] == "tool.approval.required"
        assert args[2]["conversation_id"] == "conv-1"
        assert args[2]["message_id"] == "m1"
        # Only the approval call, trimmed to what names it.
        assert args[2]["pending_tool_calls"] == [
            {"call_id": "a1", "tool_name": "gmail", "action_name": "send_email", "name": "send_email"}
        ]
        assert kwargs["scope"] == {"kind": "conversation", "id": "conv-1"}
        [notice] = sent["notices"]
        assert notice["user_id"] == "u1"
        assert notice["conversation_id"] == "conv-1"
        assert notice["kind"] == paused_turn.TOOL_APPROVAL == "tool_approval"
        assert notice["url"] == "/c/conv-1"
        assert "send_email" in notice["body"]

    def test_a_turn_paused_on_an_approval_and_a_question_notifies_once(self, sent):
        paused_turn.notify_paused_turn(
            user_id="u1", conversation_id="conv-1", message_id="m1", pending_tool_calls=[APPROVAL, QUESTION]
        )
        assert [notice["kind"] for notice in sent["notices"]] == ["tool_approval"]
        assert len(sent["events"]) == 1


class TestQuestion:
    def test_a_connect_card_does_not_hide_a_question(self, sent):
        """Activity and the single notification agree about what waits on the user."""
        connect = {**APPROVAL, "connection_required": {"connector_name": "Gmail"}}
        paused_turn.notify_paused_turn(
            user_id="u1", conversation_id="conv-1", message_id="m1", pending_tool_calls=[connect, QUESTION]
        )
        assert sent["events"] == []
        assert [notice["kind"] for notice in sent["notices"]] == ["question"]

    def test_a_question_is_notified_without_an_approval_event(self, sent):
        paused_turn.notify_paused_turn(
            user_id="u1", conversation_id="conv-1", message_id="m1", pending_tool_calls=[QUESTION]
        )
        assert sent["events"] == []
        [notice] = sent["notices"]
        assert notice["kind"] == paused_turn.QUESTION == "question"
        assert notice["user_id"] == "u1"
        assert notice["url"] == "/c/conv-1"
        # The question as plain text.
        assert notice["body"] == "Which carrier should I use?"

    def test_the_lead_in_line_is_the_body_when_there_is_one(self, sent):
        call = {**QUESTION, "arguments": {**QUESTION["arguments"], "message": "Two things first."}}
        paused_turn.notify_paused_turn(
            user_id="u1", conversation_id="conv-1", message_id="m1", pending_tool_calls=[call]
        )
        assert sent["notices"][0]["body"] == "Two things first."

    def test_an_outside_callers_question_is_theirs_to_answer(self, sent):
        """A key or widget client that draws forms answers its own questions; the owner is not told."""
        paused_turn.notify_paused_turn(
            user_id="owner", conversation_id="conv-1", message_id="m1", pending_tool_calls=[QUESTION],
            outside_caller=True,
        )
        assert sent["notices"] == [] and sent["events"] == []


class TestNothingToTell:
    def test_a_client_tool_pause_tells_nobody(self, sent):
        paused_turn.notify_paused_turn(
            user_id="u1", conversation_id="conv-1", message_id="m1", pending_tool_calls=[CLIENT]
        )
        assert sent["events"] == [] and sent["notices"] == []

    def test_no_user_or_chat_tells_nobody(self, sent):
        paused_turn.notify_paused_turn(
            user_id=None, conversation_id="conv-1", message_id="m1", pending_tool_calls=[APPROVAL]
        )
        paused_turn.notify_paused_turn(
            user_id="u1", conversation_id=None, message_id="m1", pending_tool_calls=[APPROVAL]
        )
        assert sent["events"] == [] and sent["notices"] == []

    def test_an_unreadable_chat_still_notifies_unnamed(self, sent, monkeypatch):
        monkeypatch.setattr(paused_turn, "_chat_of", lambda conversation_id: 1 / 0)
        paused_turn.notify_paused_turn(
            user_id="u1", conversation_id="conv-1", message_id="m1", pending_tool_calls=[APPROVAL]
        )
        [(args, _)] = sent["events"]
        assert args[2]["conversation_name"] is None
        assert sent["notices"][0]["title"] == ""

    def test_never_raises(self, monkeypatch):
        monkeypatch.setattr(paused_turn, "_chat_of", lambda conversation_id: {})
        monkeypatch.setattr(paused_turn, "publish_user_event", lambda *a, **k: 1 / 0)
        paused_turn.notify_paused_turn(
            user_id="u1", conversation_id="conv-1", message_id="m1", pending_tool_calls=[APPROVAL]
        )


class TestChatName:
    @pytest.fixture
    def db(self, pg_conn, monkeypatch):
        @contextmanager
        def _yield():
            yield pg_conn

        monkeypatch.setattr("docsgpt.storage.db.session.db_readonly", _yield)
        return pg_conn

    def _chat(self, conn, name: str, team_id: str | None = None) -> str:
        return str(ConversationsRepository(conn).create("u1", name, team_id=team_id)["id"])

    def test_the_notice_is_titled_with_the_chat_name(self, db, monkeypatch):
        notices: list = []
        monkeypatch.setattr(paused_turn, "publish_user_event", lambda *a, **k: "1-0")
        monkeypatch.setattr(paused_turn, "notify_user", lambda **kwargs: notices.append(kwargs))
        conv = self._chat(db, "Carrier onboarding")
        paused_turn.notify_paused_turn(
            user_id="u1", conversation_id=conv, message_id="m1", pending_tool_calls=[QUESTION]
        )
        assert notices[0]["title"] == "Carrier onboarding"

    def test_an_unknown_chat_has_no_name(self, db):
        assert paused_turn._chat_of(str(uuid.uuid4())) == {}
        assert paused_turn._chat_of("not-a-uuid") == {}

    def test_the_approval_event_names_the_chat_and_its_team(self, db, monkeypatch):
        """The toast names the chat from the event, whichever workspace is open."""
        events: list = []
        monkeypatch.setattr(paused_turn, "publish_user_event", lambda *args, **kwargs: events.append(args))
        monkeypatch.setattr(paused_turn, "notify_user", lambda **kwargs: None)
        team = TeamsRepository(db).create("Customer Support", f"cs-{uuid.uuid4().hex[:6]}", "u1")
        conv = self._chat(db, "Refund for Halvorsen", team_id=str(team["id"]))
        paused_turn.notify_paused_turn(
            user_id="u1", conversation_id=conv, message_id="m1", pending_tool_calls=[APPROVAL]
        )
        payload = events[0][2]
        assert payload["conversation_name"] == "Refund for Halvorsen"
        assert payload["workspace"] == {"id": str(team["id"]), "name": "Customer Support"}

    def test_a_personal_chat_names_no_team(self, db, monkeypatch):
        events: list = []
        monkeypatch.setattr(paused_turn, "publish_user_event", lambda *args, **kwargs: events.append(args))
        monkeypatch.setattr(paused_turn, "notify_user", lambda **kwargs: None)
        conv = self._chat(db, "Carrier onboarding")
        paused_turn.notify_paused_turn(
            user_id="u1", conversation_id=conv, message_id="m1", pending_tool_calls=[APPROVAL]
        )
        payload = events[0][2]
        assert payload["conversation_name"] == "Carrier onboarding"
        assert payload["workspace"] == {"id": None, "name": None}

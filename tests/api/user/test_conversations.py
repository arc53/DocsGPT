import uuid
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from flask import Flask
from sqlalchemy import Connection


@pytest.fixture
def app():
    app = Flask(__name__)
    return app


@contextmanager
def _patch_conversations_db(conn):
    @contextmanager
    def _yield_conn():
        yield conn

    with patch(
        "docsgpt.api.user.conversations.routes.db_session", _yield_conn
    ), patch(
        "docsgpt.api.user.conversations.routes.db_readonly", _yield_conn
    ):
        yield


def _seed_conversation(pg_conn, user_id, name="Test Conv"):
    """Create a conversation and return its PG uuid id as str."""
    from docsgpt.storage.db.repositories.conversations import (
        ConversationsRepository,
    )
    repo = ConversationsRepository(pg_conn)
    conv = repo.create(user_id, name=name)
    return str(conv["id"])


#: A request card as the starter's chat stores it once answered (CONTRACT §11.4).
_SETTLED_CARD = {
    "id": "r1",
    "status": "answered",
    "title": "Approve refund",
    "deadline": "2026-12-02T13:02:00+00:00",
    "kind": "step",
    "message": "Refund €700 to Halvorsen?",
    "asked": [{"user_id": "ann", "label": "ann@meridian.example"}],
    "ask": {"mode": "people", "people": ["ann"]},
    "you_are_asked": False,
    "answer": {"id": "approve", "label": "Approve"},
    "answered_by": {"user_id": "ann", "label": "ann@meridian.example"},
    "comment": "Checked the invoice",
}


def _seed_answered_request_turns(pg_conn, owner, shared_user):
    """A chat shared with ``shared_user``: a turn that stopped to ask, and the rest of the run after the answer."""
    from docsgpt.storage.db.repositories.conversations import (
        ConversationsRepository,
    )

    conv_id = _seed_conversation(pg_conn, owner, name="refunds")
    repo = ConversationsRepository(pg_conn)
    repo.append_message(
        conv_id,
        {
            "prompt": "Refund Halvorsen",
            "response": "",
            "metadata": {"person_request": dict(_SETTLED_CARD), "workflow_run_id": "run-1"},
        },
    )
    repo.append_message(
        conv_id,
        {
            "prompt": '"Approve refund" was answered: Approve. Comment: "Checked the invoice"',
            "response": "Refund sent.",
            "metadata": {
                "continuation": True,
                "wake": {
                    "source": "person_request",
                    "ref_id": "r1",
                    "label": "Approve refund",
                    "status": "answered",
                    "detail": "Approve · ann@meridian.example",
                },
                "workflow_run_id": "run-1",
                "resumed_from": {
                    "request_id": "r1",
                    "status": "answered",
                    "answer": {"id": "approve", "label": "Approve"},
                    "answered_by": {"user_id": "ann", "label": "ann@meridian.example"},
                    "comment": "Checked the invoice",
                },
            },
        },
    )
    repo.add_shared_user(conv_id, shared_user)
    return conv_id


@pytest.mark.unit
class TestDeleteConversation:
    pass

    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.conversations.routes import DeleteConversation

        with app.test_request_context("/api/delete_conversation?id=abc"):
            from flask import request

            request.decoded_token = None
            response = DeleteConversation().post()

        assert response.status_code == 401

    def test_returns_400_missing_id(self, app):
        from docsgpt.api.user.conversations.routes import DeleteConversation

        with app.test_request_context("/api/delete_conversation"):
            from flask import request

            request.decoded_token = {"sub": "user1"}
            response = DeleteConversation().post()

        assert response.status_code == 400


@pytest.mark.unit
class TestDeleteAllConversations:
    pass

    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.conversations.routes import DeleteAllConversations

        with app.test_request_context("/api/delete_all_conversations", method="DELETE"):
            from flask import request

            request.decoded_token = None
            response = DeleteAllConversations().delete()

        assert response.status_code == 401


@pytest.mark.unit
class TestGetConversations:
    pass

    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.conversations.routes import GetConversations

        with app.test_request_context("/api/get_conversations"):
            from flask import request

            request.decoded_token = None
            response = GetConversations().get()

        assert response.status_code == 401


@pytest.mark.unit
class TestGetSingleConversation:
    pass

    def test_returns_400_missing_id(self, app):
        from docsgpt.api.user.conversations.routes import GetSingleConversation

        with app.test_request_context("/api/get_single_conversation"):
            from flask import request

            request.decoded_token = {"sub": "user1"}
            response = GetSingleConversation().get()

        assert response.status_code == 400



@pytest.mark.unit
class TestUpdateConversationName:
    pass

    def test_returns_400_missing_fields(self, app):
        from docsgpt.api.user.conversations.routes import UpdateConversationName

        with app.test_request_context(
            "/api/update_conversation_name",
            method="POST",
            json={"id": str(uuid.uuid4().hex[:24])},
        ):
            from flask import request

            request.decoded_token = {"sub": "user1"}
            response = UpdateConversationName().post()

        assert response.status_code == 400


@pytest.mark.unit
class TestSubmitFeedback:
    pass

    def test_returns_400_missing_fields(self, app):
        from docsgpt.api.user.conversations.routes import SubmitFeedback

        with app.test_request_context(
            "/api/feedback",
            method="POST",
            json={"feedback": "LIKE"},
        ):
            from flask import request

            request.decoded_token = {"sub": "user1"}
            response = SubmitFeedback().post()

        assert response.status_code == 400


# ---------------------------------------------------------------------------
# Happy-path tests exercising real PG via the ephemeral pg_conn fixture.
# ---------------------------------------------------------------------------


class TestDeleteConversationHappy:
    def test_deletes_existing_conversation(self, app, pg_conn):
        from docsgpt.api.user.conversations.routes import DeleteConversation
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        user = "user-del"
        conv_id = _seed_conversation(pg_conn, user)

        with _patch_conversations_db(pg_conn), app.test_request_context(
            f"/api/delete_conversation?id={conv_id}"
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            response = DeleteConversation().post()

        assert response.status_code == 200
        assert response.json["success"] is True
        # Gone
        assert ConversationsRepository(pg_conn).get_any(conv_id, user) is None

    def test_delete_nonexistent_still_returns_200(self, app, pg_conn):
        """get_any returns None, so delete is a no-op but endpoint succeeds."""
        from docsgpt.api.user.conversations.routes import DeleteConversation

        with _patch_conversations_db(pg_conn), app.test_request_context(
            f"/api/delete_conversation?id={uuid.uuid4()}"
        ):
            from flask import request

            request.decoded_token = {"sub": "u"}
            response = DeleteConversation().post()

        assert response.status_code == 200

    def test_db_error_returns_400(self, app):
        from docsgpt.api.user.conversations.routes import DeleteConversation

        @contextmanager
        def _broken():
            raise RuntimeError("boom")
            yield

        with patch(
            "docsgpt.api.user.conversations.routes.db_session", _broken
        ), app.test_request_context("/api/delete_conversation?id=abc"):
            from flask import request

            request.decoded_token = {"sub": "u"}
            response = DeleteConversation().post()

        assert response.status_code == 400


class TestDeleteAllConversationsHappy:
    def test_deletes_all_conversations(self, app, pg_conn):
        from docsgpt.api.user.conversations.routes import (
            DeleteAllConversations,
        )
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        user = "user-delall"
        _seed_conversation(pg_conn, user, name="a")
        _seed_conversation(pg_conn, user, name="b")

        with _patch_conversations_db(pg_conn), app.test_request_context(
            "/api/delete_all_conversations", method="DELETE"
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            response = DeleteAllConversations().delete()

        assert response.status_code == 200
        assert ConversationsRepository(pg_conn).list_for_user(user) == []

    def test_db_error_returns_400(self, app):
        from docsgpt.api.user.conversations.routes import (
            DeleteAllConversations,
        )

        @contextmanager
        def _broken():
            raise RuntimeError("boom")
            yield

        with patch(
            "docsgpt.api.user.conversations.routes.db_session", _broken
        ), app.test_request_context("/api/delete_all_conversations", method="DELETE"):
            from flask import request

            request.decoded_token = {"sub": "u"}
            response = DeleteAllConversations().delete()

        assert response.status_code == 400


class TestGetConversationsHappy:
    def test_returns_list_of_conversations(self, app, pg_conn):
        from docsgpt.api.user.conversations.routes import GetConversations

        user = "user-list"
        c1 = _seed_conversation(pg_conn, user, name="one")
        c2 = _seed_conversation(pg_conn, user, name="two")

        with _patch_conversations_db(pg_conn), app.test_request_context(
            "/api/get_conversations"
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            response = GetConversations().get()

        assert response.status_code == 200
        ids = {c["id"] for c in response.json}
        assert c1 in ids and c2 in ids
        # agent_id, is_shared_usage, shared_token keys present
        for c in response.json:
            assert "agent_id" in c
            assert "is_shared_usage" in c
            assert "shared_token" in c

    def test_db_error_returns_400(self, app):
        from docsgpt.api.user.conversations.routes import GetConversations

        @contextmanager
        def _broken():
            raise RuntimeError("boom")
            yield

        with patch(
            "docsgpt.api.user.conversations.routes.db_readonly", _broken
        ), app.test_request_context("/api/get_conversations"):
            from flask import request

            request.decoded_token = {"sub": "u"}
            response = GetConversations().get()

        assert response.status_code == 400


class TestGetSingleConversationHappy:
    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.conversations.routes import (
            GetSingleConversation,
        )

        with app.test_request_context("/api/get_single_conversation?id=x"):
            from flask import request

            request.decoded_token = None
            response = GetSingleConversation().get()

        assert response.status_code == 401

    def test_returns_404_not_found(self, app, pg_conn):
        from docsgpt.api.user.conversations.routes import (
            GetSingleConversation,
        )

        with _patch_conversations_db(pg_conn), app.test_request_context(
            f"/api/get_single_conversation?id={uuid.uuid4()}"
        ):
            from flask import request

            request.decoded_token = {"sub": "u"}
            response = GetSingleConversation().get()

        assert response.status_code == 404

    def test_returns_conversation_with_messages(self, app, pg_conn):
        from docsgpt.api.user.conversations.routes import (
            GetSingleConversation,
        )
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        user = "user-get"
        conv_id = _seed_conversation(pg_conn, user, name="chat")
        # Append a message
        ConversationsRepository(pg_conn).append_message(
            conv_id,
            {
                "prompt": "hi",
                "response": "hello",
                "thought": None,
                "sources": [],
                "tool_calls": [],
                "timestamp": None,
                "model_id": None,
            },
        )

        with _patch_conversations_db(pg_conn), app.test_request_context(
            f"/api/get_single_conversation?id={conv_id}"
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            response = GetSingleConversation().get()

        assert response.status_code == 200
        data = response.json
        assert isinstance(data["queries"], list)
        assert data["queries"][0]["prompt"] == "hi"
        assert data["queries"][0]["response"] == "hello"

    @pytest.mark.parametrize("viewer, expected_status", [("owner", "streaming"), ("reader", "failed")])
    def test_reload_shows_only_the_owners_matching_retryable_failure_as_streaming(
        self, app: Flask, pg_conn: Connection, viewer: str, expected_status: str,
    ) -> None:
        """Reloading a chat should only start polling the owner's still-paused message."""
        from flask import request

        from docsgpt.api.user.conversations.routes import GetSingleConversation
        from docsgpt.storage.db.repositories.conversations import ConversationsRepository
        from docsgpt.storage.db.repositories.pending_tool_state import PendingToolStateRepository

        conv = _seed_conversation(pg_conn, "owner")
        repo = ConversationsRepository(pg_conn)
        repo.add_shared_user(conv, "reader")
        failure = {"status": "failed", "metadata": {"resume_retryable": True}}
        repo.append_message(conv, {"prompt": "First request", **failure})
        current = repo.append_message(conv, {"prompt": "Second request", **failure})
        PendingToolStateRepository(pg_conn).save_state(
            conv, "owner", messages=[], tools_dict={}, tool_schemas=[],
            pending_tool_calls=[{"call_id": "c1", "pause_type": "awaiting_approval"}],
            agent_config={"reserved_message_id": str(current["id"])},
        )

        with _patch_conversations_db(pg_conn), app.test_request_context(f"/api/get_single_conversation?id={conv}"):
            request.decoded_token = {"sub": viewer}
            response = GetSingleConversation().get()

        assert response.status_code == 200
        assert [query["status"] for query in response.json["queries"]] == ["failed", expected_status]

    def test_returns_the_conversation_name(self, app, pg_conn):
        """A chat opened outside the sidebar's loaded page still gets its title."""
        from docsgpt.api.user.conversations.routes import (
            GetSingleConversation,
        )

        user = "user-get-name"
        conv_id = _seed_conversation(pg_conn, user, name="Quarterly freight review")

        with _patch_conversations_db(pg_conn), app.test_request_context(
            f"/api/get_single_conversation?id={conv_id}"
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            response = GetSingleConversation().get()

        assert response.status_code == 200
        assert response.json["name"] == "Quarterly freight review"

    def test_the_owner_reads_the_whole_request_record(self, app, pg_conn):
        from docsgpt.api.user.conversations.routes import (
            GetSingleConversation,
        )

        conv_id = _seed_answered_request_turns(pg_conn, "user-req-owner", "user-req-shared")

        with _patch_conversations_db(pg_conn), app.test_request_context(
            f"/api/get_single_conversation?id={conv_id}"
        ):
            from flask import request

            request.decoded_token = {"sub": "user-req-owner"}
            response = GetSingleConversation().get()

        queries = response.json["queries"]
        assert queries[0]["metadata"]["person_request"] == _SETTLED_CARD
        assert queries[1]["prompt"].endswith('Comment: "Checked the invoice"')
        assert queries[1]["metadata"]["wake"]["detail"] == "Approve · ann@meridian.example"
        assert queries[1]["metadata"]["resumed_from"]["comment"] == "Checked the invoice"

    def test_someone_the_chat_is_shared_with_never_learns_who_was_asked_or_the_comment(self, app, pg_conn):
        """Q5: anyone but the owner gets the request's status, title and deadline, as a share's reader does."""
        from docsgpt.api.user.conversations.routes import (
            GetSingleConversation,
        )

        conv_id = _seed_answered_request_turns(pg_conn, "user-req-owner", "user-req-shared")

        with _patch_conversations_db(pg_conn), app.test_request_context(
            f"/api/get_single_conversation?id={conv_id}"
        ):
            from flask import request

            request.decoded_token = {"sub": "user-req-shared"}
            response = GetSingleConversation().get()

        assert response.status_code == 200
        first, rest = response.json["queries"]
        assert first["prompt"] == "Refund Halvorsen"
        assert first["metadata"]["person_request"] == {
            "status": "answered",
            "title": "Approve refund",
            "deadline": "2026-12-02T13:02:00+00:00",
        }
        assert first["workflow_run_id"] == "run-1"
        # The rest of the run: its prompt names the answer and the comment, its event who gave it.
        assert rest["prompt"] == ""
        assert rest["response"] == "Refund sent."
        assert rest["metadata"]["wake"] == {
            "source": "person_request",
            "ref_id": "r1",
            "label": "Approve refund",
            "status": "answered",
        }
        assert "resumed_from" not in rest["metadata"]
        assert "ann@" not in str(response.json)
        assert "Checked the invoice" not in str(response.json)

    def test_returns_the_saved_segment_order(self, app, pg_conn):
        from docsgpt.api.user.conversations.routes import (
            GetSingleConversation,
        )
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        user = "user-seg"
        conv_id = _seed_conversation(pg_conn, user, name="seg")
        order = [
            {"kind": "text", "length": 3},
            {"kind": "tool", "call_id": "c1"},
            {"kind": "text", "length": 2},
        ]
        repo = ConversationsRepository(pg_conn)
        repo.append_message(conv_id, {"prompt": "p", "response": "abcde", "metadata": {"segments": order}})
        repo.append_message(conv_id, {"prompt": "p2", "response": "r"})

        with _patch_conversations_db(pg_conn), app.test_request_context(
            f"/api/get_single_conversation?id={conv_id}"
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            response = GetSingleConversation().get()

        queries = response.json["queries"]
        assert queries[0]["segments"] == order
        assert queries[1]["segments"] is None

    def test_returns_message_with_dict_feedback(self, app, pg_conn):
        from docsgpt.api.user.conversations.routes import (
            GetSingleConversation,
        )
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        user = "user-fb"
        conv_id = _seed_conversation(pg_conn, user, name="fb")
        repo = ConversationsRepository(pg_conn)
        repo.append_message(conv_id, {"prompt": "p", "response": "r"})
        repo.set_feedback(
            conv_id, 0, {"text": "like", "timestamp": "2024-01-01T00:00:00Z"}
        )

        with _patch_conversations_db(pg_conn), app.test_request_context(
            f"/api/get_single_conversation?id={conv_id}"
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            response = GetSingleConversation().get()

        assert response.status_code == 200
        q = response.json["queries"][0]
        assert q["feedback"] == "like"
        assert q["feedback_timestamp"] == "2024-01-01T00:00:00Z"

    def test_db_error_returns_400(self, app):
        from docsgpt.api.user.conversations.routes import (
            GetSingleConversation,
        )

        @contextmanager
        def _broken():
            raise RuntimeError("boom")
            yield

        with patch(
            "docsgpt.api.user.conversations.routes.db_readonly", _broken
        ), app.test_request_context("/api/get_single_conversation?id=abc"):
            from flask import request

            request.decoded_token = {"sub": "u"}
            response = GetSingleConversation().get()

        assert response.status_code == 400


@pytest.mark.unit
class TestGetSingleConversationCompressionSummary:
    def test_flags_stored_summary_rows_and_keeps_their_positions(self, app, pg_conn):
        from docsgpt.api.user.conversations.routes import GetSingleConversation
        from docsgpt.storage.db.repositories.conversations import ConversationsRepository

        user = "u-summary-flag"
        conv_id = _seed_conversation(pg_conn, user)
        repo = ConversationsRepository(pg_conn)
        repo.append_message(conv_id, {"prompt": "q0", "response": "a0"})
        repo.append_message(
            conv_id,
            {"prompt": "[Context Compression Summary]", "response": "s",
             "metadata": {"compression_summary": True}},
        )
        repo.append_message(conv_id, {"prompt": "[Context Compression Summary]", "response": "legacy"})
        repo.append_message(conv_id, {"prompt": "q1", "response": "a1"})

        with _patch_conversations_db(pg_conn), app.test_request_context(
            f"/api/get_single_conversation?id={conv_id}"
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            queries = GetSingleConversation().get().json["queries"]

        assert [q["prompt"] for q in queries][-4:] == [
            "q0", "[Context Compression Summary]", "[Context Compression Summary]", "q1",
        ]
        assert [bool(q.get("compression_summary")) for q in queries][-4:] == [False, True, True, False]


@pytest.mark.unit
class TestGetMessageTail:
    """Tail-poll endpoint (``GET /api/messages/<id>/tail``) used by the
    frontend to recover a placeholder/streaming row after a refresh.
    """

    def _seed_in_flight_message(self, pg_conn, owner_user_id):
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        conv_id = _seed_conversation(pg_conn, owner_user_id, name="streaming chat")
        repo = ConversationsRepository(pg_conn)
        msg = repo.reserve_message(
            conv_id,
            prompt="what's happening?",
            placeholder_response=(
                "Response was terminated prior to completion, try regenerating."
            ),
            request_id=str(uuid.uuid4()),
            status="streaming",
        )
        return conv_id, str(msg["id"])

    def test_owner_can_tail(self, app, pg_conn):
        from docsgpt.api.user.conversations.routes import GetMessageTail

        owner = "user-owner"
        _, msg_id = self._seed_in_flight_message(pg_conn, owner)

        with _patch_conversations_db(pg_conn), app.test_request_context(
            f"/api/messages/{msg_id}/tail"
        ):
            from flask import request

            request.decoded_token = {"sub": owner}
            response = GetMessageTail().get(msg_id)

        assert response.status_code == 200
        assert response.json["status"] == "streaming"
        assert response.json["message_id"] == msg_id

    def test_a_paused_turn_tails_its_order_and_its_waiting_call(self, app, pg_conn):
        from docsgpt.api.user.conversations.routes import GetMessageTail
        from docsgpt.storage.db.repositories.message_events import MessageEventsRepository

        owner = "user-owner-paused"
        _, msg_id = self._seed_in_flight_message(pg_conn, owner)
        events = MessageEventsRepository(pg_conn)
        events.record(msg_id, 0, "answer", {"type": "answer", "answer": "Checking."})
        events.record(
            msg_id, 1, "tool_call",
            {"type": "tool_call", "data": {"call_id": "c1", "status": "awaiting_approval"}},
        )

        with _patch_conversations_db(pg_conn), app.test_request_context(
            f"/api/messages/{msg_id}/tail"
        ):
            from flask import request

            request.decoded_token = {"sub": owner}
            response = GetMessageTail().get(msg_id)

        assert response.json["response"] == "Checking."
        assert response.json["tool_calls"][0]["status"] == "awaiting_approval"
        assert response.json["segments"] == [
            {"kind": "text", "length": 9},
            {"kind": "tool", "call_id": "c1"},
        ]

    @pytest.mark.parametrize("kind", ["awaiting_answer", "awaiting_approval"])
    @pytest.mark.parametrize("expired", [False, True])
    def test_tail_uses_saved_turn_even_without_stream_journal(self, app, pg_conn, kind, expired):
        """A new session sees the stored deadline, or the outcome before the next cleanup tick."""
        from flask import request

        from docsgpt.api.user.conversations.routes import GetMessageTail
        from docsgpt.storage.db.repositories.pending_tool_state import PendingToolStateRepository

        owner = "owner"
        conv, mid = self._seed_in_flight_message(pg_conn, owner)
        call = {
            "call_id": "c1", "tool_name": "ask_user" if kind == "awaiting_answer" else "mail",
            "name": "action", "pause_type": kind, "arguments": {"questions": [{"label": "Where?"}]},
            "thought_signature": "private",
        }
        saved = PendingToolStateRepository(pg_conn).save_state(
            conv, owner, messages=[], tools_dict={}, tool_schemas=[], pending_tool_calls=[call],
            agent_config={"reserved_message_id": mid, "prior_turn": {"response": "Checking."},
                          "prior_tool_calls": [{"call_id": "first", "status": "completed"}]},
            ttl_seconds=0 if expired else 1800,
        )
        with _patch_conversations_db(pg_conn), app.test_request_context(f"/api/messages/{mid}/tail"), patch(
            "docsgpt.monitors.secret_refs.exposed_values", return_value={}
        ):
            request.decoded_token = {"sub": owner}
            data = GetMessageTail().get(mid).json
        assert data["response"] == "Checking."
        first, card = data["tool_calls"]
        assert first["status"] == "completed"
        assert "thought_signature" not in card
        if expired:
            assert data["status"] == "complete"
            assert card["not_run"] == "expired"
        else:
            assert card["status"] == kind
            assert card["expires_at"] == saved["expires_at"]
            if kind == "awaiting_answer":
                assert card["questions"] == call["arguments"]["questions"]

    def test_a_second_tab_stops_offering_a_claimed_card(self, app, pg_conn):
        """An old waiting event in the journal cannot resurrect an approval while the first tab resumes."""
        from flask import request

        from docsgpt.api.user.conversations.routes import GetMessageTail
        from docsgpt.storage.db.repositories.message_events import MessageEventsRepository
        from docsgpt.storage.db.repositories.pending_tool_state import PendingToolStateRepository

        owner = "owner"
        conv, mid = self._seed_in_flight_message(pg_conn, owner)
        MessageEventsRepository(pg_conn).record(
            mid, 0, "tool_call", {"data": {"call_id": "c1", "status": "awaiting_approval"}},
        )
        repo = PendingToolStateRepository(pg_conn)
        repo.save_state(
            conv, owner, messages=[], tools_dict={}, tool_schemas=[],
            pending_tool_calls=[{"call_id": "c1", "pause_type": "awaiting_approval"}],
            agent_config={
                "reserved_message_id": mid, "prior_turn": {"response": "Checking."},
                "prior_tool_calls": [{"call_id": "earlier", "status": "completed"}],
            },
        )
        assert repo.claim_state(conv, owner, ["c1"])
        with _patch_conversations_db(pg_conn), app.test_request_context(f"/api/messages/{mid}/tail"):
            request.decoded_token = {"sub": owner}
            data = GetMessageTail().get(mid).json
        assert data["status"] == "streaming"
        assert data["response"] == "Checking."
        assert data["tool_calls"] == [{"call_id": "earlier", "status": "completed"}]

    @pytest.mark.parametrize("clear_sources", [True, False])
    def test_tail_appends_resumed_text_after_the_first_round_aged_out(
        self, app: Flask, pg_conn: Connection, clear_sources: bool,
    ) -> None:
        """A resumed stream may start numbering events from zero again."""
        from flask import request
        from sqlalchemy import text

        from docsgpt.api.user.conversations.routes import GetMessageTail
        from docsgpt.storage.db.repositories.message_events import MessageEventsRepository
        from docsgpt.storage.db.repositories.pending_tool_state import PendingToolStateRepository

        owner = "owner"
        conv, mid = self._seed_in_flight_message(pg_conn, owner)
        repo = PendingToolStateRepository(pg_conn)
        segments = [{"kind": "text", "length": 6}, {"kind": "tool", "call_id": "c1"}]
        repo.save_state(
            conv, owner, messages=[], tools_dict={}, tool_schemas=[],
            pending_tool_calls=[{"call_id": "c1", "pause_type": "awaiting_approval"}],
            agent_config={
                "reserved_message_id": mid, "prior_tool_calls": [],
                "retrieved_docs": [{"title": "Original"}],
                "prior_turn": {"response": "First.", "thought": "Plan.", "segments": segments},
            },
        )
        assert repo.claim_state(conv, owner, ["c1"])
        # The journal uses the transaction timestamp, shared by this test's writes.
        pg_conn.execute(
            text("UPDATE pending_tool_state SET resumed_at = now() WHERE conversation_id = :c"), {"c": conv}
        )
        events = MessageEventsRepository(pg_conn)
        events.bulk_record(mid, [
            (0, "tool_call", {"data": {"call_id": "c1", "status": "completed"}}),
            (1, "answer", {"answer": "\n\nDone."}),
        ])
        if clear_sources:
            events.record(mid, 2, "source", {"source": []})
        with _patch_conversations_db(pg_conn), app.test_request_context(f"/api/messages/{mid}/tail"):
            request.decoded_token = {"sub": owner}
            data = GetMessageTail().get(mid).json
        assert data["status"] == "streaming"
        assert data["response"] == "First.\n\nDone."
        assert data["thought"] == "Plan."
        assert data["sources"] == ([] if clear_sources else [{"title": "Original"}])
        assert data["segments"] == segments + [{"kind": "text", "length": 7}]
        assert data["tool_calls"] == [{"call_id": "c1", "status": "completed"}]

    @pytest.mark.parametrize("status", ["failed", "streaming"])
    def test_tail_without_a_pause_preserves_the_failure_or_saved_answer(
        self, app: Flask, pg_conn: Connection, status: str,
    ) -> None:
        """A stale journal must not bring back an approval after its pause is gone."""
        from flask import request

        from docsgpt.api.answer.services.conversation_service import TERMINATED_RESPONSE_PLACEHOLDER
        from docsgpt.api.user.conversations.routes import GetMessageTail
        from docsgpt.storage.db.repositories.conversations import ConversationsRepository
        from docsgpt.storage.db.repositories.message_events import MessageEventsRepository

        owner = "owner"
        _, mid = self._seed_in_flight_message(pg_conn, owner)
        saved = TERMINATED_RESPONSE_PLACEHOLDER if status == "failed" else "Saved answer."
        ConversationsRepository(pg_conn).update_message_by_id(mid, {
            "status": status,
            "response": saved,
            "metadata": {"resume_retryable": True} if status == "failed" else {},
        })
        MessageEventsRepository(pg_conn).bulk_record(mid, [
            (0, "answer", {"answer": "Checking."}),
            (1, "tool_call", {"data": {"call_id": "c1", "status": "awaiting_approval"}}),
        ])

        with _patch_conversations_db(pg_conn), app.test_request_context(f"/api/messages/{mid}/tail"):
            request.decoded_token = {"sub": owner}
            response = GetMessageTail().get(mid)

        assert response.status_code == 200
        assert response.json["status"] == status
        assert response.json["response"] == saved
        assert response.json["tool_calls"] == []

    def test_failed_tail_carries_the_error_code(self, app, pg_conn):
        from docsgpt.api.user.conversations.routes import GetMessageTail
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        owner = "user-owner-failed"
        _, msg_id = self._seed_in_flight_message(pg_conn, owner)
        ConversationsRepository(pg_conn).update_message_by_id(
            msg_id,
            {
                "status": "failed",
                "metadata": {
                    "error": "This message is too large for the model.",
                    "error_code": "context_length_exceeded",
                    "error_params": {"needed_tokens": 300000, "available_tokens": 200000},
                },
            },
        )

        with _patch_conversations_db(pg_conn), app.test_request_context(
            f"/api/messages/{msg_id}/tail"
        ):
            from flask import request

            request.decoded_token = {"sub": owner}
            response = GetMessageTail().get(msg_id)

        assert response.status_code == 200
        assert response.json["status"] == "failed"
        assert response.json["error"] == "This message is too large for the model."
        assert response.json["error_code"] == "context_length_exceeded"
        assert response.json["error_params"] == {"needed_tokens": 300000, "available_tokens": 200000}

    def test_finished_tail_carries_the_request_it_stopped_at(self, app, pg_conn):
        """A turn (or the rest of a run) that stopped at an Ask a Person step tails its request card."""
        from docsgpt.api.user.conversations.routes import GetMessageTail
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        owner = "user-owner-request"
        _, msg_id = self._seed_in_flight_message(pg_conn, owner)
        card = {"id": "r1", "status": "open", "title": "Approve refund", "deadline": "2026-12-02T13:02:00+00:00"}
        ConversationsRepository(pg_conn).update_message_by_id(
            msg_id,
            {"status": "complete", "response": "", "metadata": {"person_request": card, "workflow_run_id": "run-1"}},
        )

        with _patch_conversations_db(pg_conn), app.test_request_context(
            f"/api/messages/{msg_id}/tail"
        ):
            from flask import request

            request.decoded_token = {"sub": owner}
            response = GetMessageTail().get(msg_id)

        assert response.json["person_request"] == card
        assert response.json["workflow_run_id"] == "run-1"

    def test_tail_without_a_request_says_none(self, app, pg_conn):
        from docsgpt.api.user.conversations.routes import GetMessageTail

        owner = "user-owner-no-request"
        _, msg_id = self._seed_in_flight_message(pg_conn, owner)

        with _patch_conversations_db(pg_conn), app.test_request_context(
            f"/api/messages/{msg_id}/tail"
        ):
            from flask import request

            request.decoded_token = {"sub": owner}
            response = GetMessageTail().get(msg_id)

        assert response.json["person_request"] is None
        assert response.json["workflow_run_id"] is None

    def test_shared_user_can_tail(self, app, pg_conn):
        """A user in ``conversations.shared_with`` must be able to tail
        an in-flight placeholder. Without the shared-with predicate
        here, ``get_single_conversation`` lets them load the row but
        the tail-poll silently 404s and the in-flight bubble never
        resolves on the shared user's side.
        """
        from docsgpt.api.user.conversations.routes import GetMessageTail
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        owner = "user-owner-shared"
        shared_user = "user-shared"
        conv_id, msg_id = self._seed_in_flight_message(pg_conn, owner)
        ConversationsRepository(pg_conn).add_shared_user(conv_id, shared_user)

        with _patch_conversations_db(pg_conn), app.test_request_context(
            f"/api/messages/{msg_id}/tail"
        ):
            from flask import request

            request.decoded_token = {"sub": shared_user}
            response = GetMessageTail().get(msg_id)

        assert response.status_code == 200
        assert response.json["message_id"] == msg_id

    def test_someone_the_chat_is_shared_with_tails_only_the_requests_status_title_and_deadline(self, app, pg_conn):
        """Q5: never who was asked, the answer, who gave it or the comment (the owner's card keeps them)."""
        from docsgpt.api.user.conversations.routes import GetMessageTail
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        owner, shared_user = "user-owner-card", "user-shared-card"
        conv_id, msg_id = self._seed_in_flight_message(pg_conn, owner)
        repo = ConversationsRepository(pg_conn)
        repo.update_message_by_id(
            msg_id,
            {
                "status": "complete",
                "response": "",
                "metadata": {"person_request": _SETTLED_CARD, "workflow_run_id": "run-1"},
            },
        )
        repo.add_shared_user(conv_id, shared_user)

        def tail(user):
            with _patch_conversations_db(pg_conn), app.test_request_context(f"/api/messages/{msg_id}/tail"):
                from flask import request

                request.decoded_token = {"sub": user}
                return GetMessageTail().get(msg_id)

        assert tail(owner).json["person_request"] == _SETTLED_CARD
        shared = tail(shared_user).json
        assert shared["person_request"] == {
            "status": "answered",
            "title": "Approve refund",
            "deadline": "2026-12-02T13:02:00+00:00",
        }
        assert shared["workflow_run_id"] == "run-1"

    def test_non_member_gets_404(self, app, pg_conn):
        from docsgpt.api.user.conversations.routes import GetMessageTail

        owner = "user-owner-private"
        intruder = "user-intruder"
        _, msg_id = self._seed_in_flight_message(pg_conn, owner)

        with _patch_conversations_db(pg_conn), app.test_request_context(
            f"/api/messages/{msg_id}/tail"
        ):
            from flask import request

            request.decoded_token = {"sub": intruder}
            response = GetMessageTail().get(msg_id)

        assert response.status_code == 404

    def test_streaming_row_returns_partial_from_journal(self, app, pg_conn):
        """Mid-stream rows must rebuild from message_events, not return the placeholder."""
        from docsgpt.api.user.conversations.routes import GetMessageTail
        from docsgpt.storage.db.repositories.message_events import (
            MessageEventsRepository,
        )

        owner = "user-tail-partial"
        _, msg_id = self._seed_in_flight_message(pg_conn, owner)
        events_repo = MessageEventsRepository(pg_conn)
        events_repo.record(msg_id, 0, "message_id", {"type": "message_id"})
        events_repo.record(msg_id, 1, "answer", {"type": "answer", "answer": "Hello"})
        events_repo.record(msg_id, 2, "answer", {"type": "answer", "answer": ", world"})
        events_repo.record(
            msg_id, 3, "source", {"type": "source", "source": [{"id": "s1"}]}
        )

        with _patch_conversations_db(pg_conn), app.test_request_context(
            f"/api/messages/{msg_id}/tail"
        ):
            from flask import request

            request.decoded_token = {"sub": owner}
            response = GetMessageTail().get(msg_id)

        assert response.status_code == 200
        assert response.json["status"] == "streaming"
        assert response.json["response"] == "Hello, world"
        assert response.json["sources"] == [{"id": "s1"}]
        assert "terminated prior to completion" not in (
            response.json["response"] or ""
        )

    def test_streaming_row_with_empty_journal_returns_empty_response(
        self, app, pg_conn
    ):
        """Empty journal returns empty response, not the placeholder."""
        from docsgpt.api.user.conversations.routes import GetMessageTail

        owner = "user-tail-empty"
        _, msg_id = self._seed_in_flight_message(pg_conn, owner)

        with _patch_conversations_db(pg_conn), app.test_request_context(
            f"/api/messages/{msg_id}/tail"
        ):
            from flask import request

            request.decoded_token = {"sub": owner}
            response = GetMessageTail().get(msg_id)

        assert response.status_code == 200
        assert response.json["status"] == "streaming"
        assert response.json["response"] == ""


class TestUpdateConversationNameHappy:
    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.conversations.routes import (
            UpdateConversationName,
        )

        with app.test_request_context(
            "/api/update_conversation_name",
            method="POST",
            json={"id": "x", "name": "n"},
        ):
            from flask import request

            request.decoded_token = None
            response = UpdateConversationName().post()

        assert response.status_code == 401

    def test_renames_conversation(self, app, pg_conn):
        from docsgpt.api.user.conversations.routes import (
            UpdateConversationName,
        )
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        user = "user-rename"
        conv_id = _seed_conversation(pg_conn, user, name="old")

        with _patch_conversations_db(pg_conn), app.test_request_context(
            "/api/update_conversation_name",
            method="POST",
            json={"id": conv_id, "name": "new"},
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            response = UpdateConversationName().post()

        assert response.status_code == 200
        got = ConversationsRepository(pg_conn).get_any(conv_id, user)
        assert got["name"] == "new"

    def test_rename_nonexistent_still_returns_200(self, app, pg_conn):
        from docsgpt.api.user.conversations.routes import (
            UpdateConversationName,
        )

        with _patch_conversations_db(pg_conn), app.test_request_context(
            "/api/update_conversation_name",
            method="POST",
            json={"id": str(uuid.uuid4()), "name": "n"},
        ):
            from flask import request

            request.decoded_token = {"sub": "u"}
            response = UpdateConversationName().post()

        assert response.status_code == 200

    def test_db_error_returns_400(self, app):
        from docsgpt.api.user.conversations.routes import (
            UpdateConversationName,
        )

        @contextmanager
        def _broken():
            raise RuntimeError("boom")
            yield

        with patch(
            "docsgpt.api.user.conversations.routes.db_session", _broken
        ), app.test_request_context(
            "/api/update_conversation_name",
            method="POST",
            json={"id": "x", "name": "n"},
        ):
            from flask import request

            request.decoded_token = {"sub": "u"}
            response = UpdateConversationName().post()

        assert response.status_code == 400


class TestSubmitFeedbackHappy:
    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.conversations.routes import SubmitFeedback

        with app.test_request_context(
            "/api/feedback",
            method="POST",
            json={
                "feedback": "like",
                "question_index": 0,
                "conversation_id": "x",
            },
        ):
            from flask import request

            request.decoded_token = None
            response = SubmitFeedback().post()

        assert response.status_code == 401

    def test_submits_feedback(self, app, pg_conn):
        from docsgpt.api.user.conversations.routes import SubmitFeedback
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        user = "user-fb1"
        conv_id = _seed_conversation(pg_conn, user, name="fb")
        ConversationsRepository(pg_conn).append_message(
            conv_id, {"prompt": "p", "response": "r"}
        )

        with _patch_conversations_db(pg_conn), app.test_request_context(
            "/api/feedback",
            method="POST",
            json={
                "feedback": "LIKE",  # uppercase normalized to lowercase
                "question_index": 0,
                "conversation_id": conv_id,
            },
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            response = SubmitFeedback().post()

        assert response.status_code == 200
        msgs = ConversationsRepository(pg_conn).get_messages(conv_id)
        fb = msgs[0].get("feedback")
        assert fb and fb.get("text") == "like"

    def test_none_feedback_allowed(self, app, pg_conn):
        from docsgpt.api.user.conversations.routes import SubmitFeedback
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        user = "user-fb-none"
        conv_id = _seed_conversation(pg_conn, user)
        ConversationsRepository(pg_conn).append_message(
            conv_id, {"prompt": "p", "response": "r"}
        )

        with _patch_conversations_db(pg_conn), app.test_request_context(
            "/api/feedback",
            method="POST",
            json={
                "feedback": None,
                "question_index": 0,
                "conversation_id": conv_id,
            },
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            response = SubmitFeedback().post()

        assert response.status_code == 200

    def test_returns_404_for_missing_conversation(self, app, pg_conn):
        from docsgpt.api.user.conversations.routes import SubmitFeedback

        with _patch_conversations_db(pg_conn), app.test_request_context(
            "/api/feedback",
            method="POST",
            json={
                "feedback": "like",
                "question_index": 0,
                "conversation_id": str(uuid.uuid4()),
            },
        ):
            from flask import request

            request.decoded_token = {"sub": "u"}
            response = SubmitFeedback().post()

        assert response.status_code == 404

    def test_db_error_returns_400(self, app):
        from docsgpt.api.user.conversations.routes import SubmitFeedback

        @contextmanager
        def _broken():
            raise RuntimeError("boom")
            yield

        with patch(
            "docsgpt.api.user.conversations.routes.db_session", _broken
        ), app.test_request_context(
            "/api/feedback",
            method="POST",
            json={
                "feedback": "like",
                "question_index": 0,
                "conversation_id": "x",
            },
        ):
            from flask import request

            request.decoded_token = {"sub": "u"}
            response = SubmitFeedback().post()

        assert response.status_code == 400


@pytest.mark.unit
class TestSubmitFeedbackWithApiKey:
    """api_key callers carry no JWT."""

    def _seed_agent_with_key(self, pg_conn, owner, key):
        from docsgpt.storage.db.repositories.agents import AgentsRepository

        return AgentsRepository(pg_conn).create(owner, "widget", "published", key=key)

    def _post(self, app, pg_conn, payload):
        from docsgpt.api.user.conversations.routes import SubmitFeedback

        with _patch_conversations_db(pg_conn), app.test_request_context("/api/feedback", method="POST", json=payload):
            from flask import request

            request.decoded_token = None
            return SubmitFeedback().post()

    @pytest.mark.parametrize("sent", ["agent-key-ok", "AGENT-KEY-OK"])
    def test_valid_key_rates_its_own_conversation(self, app, pg_conn, sent):
        """In any letter case, as the routes that answer take a key."""
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        owner, key = "owner-fb-key", "agent-key-ok"
        self._seed_agent_with_key(pg_conn, owner, key)
        repo = ConversationsRepository(pg_conn)
        conv_id = str(repo.create(owner, name="via widget", api_key=key)["id"])
        repo.append_message(conv_id, {"prompt": "p", "response": "r"})

        response = self._post(
            app,
            pg_conn,
            {
                "feedback": "LIKE",
                "question_index": 0,
                "conversation_id": conv_id,
                "api_key": sent,
            },
        )

        assert response.status_code == 200
        fb = repo.get_messages(conv_id)[0].get("feedback")
        assert fb and fb.get("text") == "like"

    def test_key_cannot_rate_owner_conversation_it_did_not_create(self, app, pg_conn):
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        owner, key = "owner-fb-scope", "agent-key-scope"
        self._seed_agent_with_key(pg_conn, owner, key)
        # Owner's conversation, not created with the key.
        conv_id = _seed_conversation(pg_conn, owner, name="owner private")
        ConversationsRepository(pg_conn).append_message(conv_id, {"prompt": "p", "response": "r"})

        response = self._post(
            app,
            pg_conn,
            {
                "feedback": "LIKE",
                "question_index": 0,
                "conversation_id": conv_id,
                "api_key": key,
            },
        )

        assert response.status_code == 404

    def test_unknown_key_is_unauthorized(self, app, pg_conn):
        conv_id = _seed_conversation(pg_conn, "owner-fb-bad")

        response = self._post(
            app,
            pg_conn,
            {
                "feedback": "LIKE",
                "question_index": 0,
                "conversation_id": conv_id,
                "api_key": "no-such-key",
            },
        )

        assert response.status_code == 401


def _call_get_conversations(app, pg_conn, user, query=""):
    from docsgpt.api.user.conversations.routes import GetConversations

    with _patch_conversations_db(pg_conn), app.test_request_context(
        f"/api/get_conversations{query}"
    ):
        from flask import request

        request.decoded_token = {"sub": user}
        response = GetConversations().get()
    assert response.status_code == 200
    assert isinstance(response.json, list)
    return response.json


def _seed_dated(pg_conn, user, count, dates):
    """Seed ``count`` conversations, the i-th dated ``dates(i)``."""
    from sqlalchemy import text

    ids = []
    for i in range(count):
        cid = _seed_conversation(pg_conn, user, name=f"c{i}")
        pg_conn.execute(
            text("UPDATE conversations SET date = :d WHERE id = CAST(:id AS uuid)"),
            {"d": dates(i), "id": cid},
        )
        ids.append(cid)
    return ids


def _expected_order(pg_conn, user):
    from sqlalchemy import text

    rows = pg_conn.execute(
        text(
            "SELECT id::text FROM conversations WHERE user_id = :u "
            "AND visibility = 'listed' ORDER BY date DESC, id DESC"
        ),
        {"u": user},
    ).fetchall()
    return [r[0] for r in rows]


class TestGetConversationsPaging:
    def test_default_returns_30_newest_with_date(self, app, pg_conn):
        import datetime as dt

        user = "user-page-default"
        base = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
        _seed_dated(pg_conn, user, 35, lambda i: base + dt.timedelta(minutes=i))

        items = _call_get_conversations(app, pg_conn, user)

        assert [c["id"] for c in items] == _expected_order(pg_conn, user)[:30]
        assert set(items[0]) == {
            "id", "name", "agent_id", "is_shared_usage", "shared_token", "date", "unread", "workspace",
        }
        assert items[0]["workspace"] == {"kind": "personal", "team_id": None}
        # No continuation landed unseen.
        assert items[0]["unread"] is False
        parsed = dt.datetime.fromisoformat(items[0]["date"])
        assert parsed == base + dt.timedelta(minutes=34)

    def test_limit_is_clamped(self, app, pg_conn):
        import datetime as dt

        user = "user-page-clamp"
        base = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
        _seed_dated(pg_conn, user, 105, lambda i: base + dt.timedelta(seconds=i))

        assert len(_call_get_conversations(app, pg_conn, user, "?limit=5")) == 5
        assert len(_call_get_conversations(app, pg_conn, user, "?limit=0")) == 1
        assert len(_call_get_conversations(app, pg_conn, user, "?limit=-3")) == 1
        assert len(_call_get_conversations(app, pg_conn, user, "?limit=500")) == 100

    def test_pages_through_all_exactly_once_with_equal_timestamps(self, app, pg_conn):
        import datetime as dt
        from urllib.parse import urlencode

        user = "user-page-walk"
        base = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
        # 70 rows, many sharing a timestamp (groups of 7) so page
        # boundaries land inside a tie group.
        _seed_dated(pg_conn, user, 70, lambda i: base + dt.timedelta(minutes=i // 7))
        hidden = _seed_conversation(pg_conn, user, name="hidden")
        from sqlalchemy import text

        pg_conn.execute(
            text("UPDATE conversations SET visibility = 'hidden' WHERE id = CAST(:id AS uuid)"),
            {"id": hidden},
        )

        seen = []
        page = _call_get_conversations(app, pg_conn, user)
        assert len(page) == 30
        while page:
            seen.extend(c["id"] for c in page)
            last = page[-1]
            query = "?" + urlencode(
                {"limit": 30, "before": last["date"], "before_id": last["id"]}
            )
            page = _call_get_conversations(app, pg_conn, user, query)

        assert seen == _expected_order(pg_conn, user)
        assert len(seen) == len(set(seen)) == 70
        assert hidden not in seen

    def test_accepts_z_suffix_cursor(self, app, pg_conn):
        import datetime as dt

        user = "user-page-z"
        base = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
        ids = _seed_dated(pg_conn, user, 3, lambda i: base + dt.timedelta(minutes=i))

        items = _call_get_conversations(
            app, pg_conn, user,
            f"?before=2026-01-01T00:02:00Z&before_id={ids[2]}",
        )
        assert [c["id"] for c in items] == [ids[1], ids[0]]

    @pytest.mark.parametrize(
        "query",
        [
            "?limit=abc",
            "?before=not-a-date&before_id=00000000-0000-0000-0000-000000000000",
            "?before=2026-01-01T00:00:00Z&before_id=not-a-uuid",
            "?before=2026-01-01T00:00:00Z",
            "?before_id=00000000-0000-0000-0000-000000000000",
            "?before=&before_id=",
            "?limit=&before=99999-99-99",
        ],
    )
    def test_bad_params_are_ignored(self, app, pg_conn, query):
        import datetime as dt

        user = "user-page-bad"
        base = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
        _seed_dated(pg_conn, user, 32, lambda i: base + dt.timedelta(minutes=i))

        items = _call_get_conversations(app, pg_conn, user, query)
        assert [c["id"] for c in items] == _expected_order(pg_conn, user)[:30]


class TestConversationToolResult:
    """``GET /api/conversation_tool_result``: the whole result a tool step stored behind a ref."""

    REF = "res-20261220-0123456789ab"

    def _get(self, app, pg_conn, query, user="u"):
        from docsgpt.api.user.conversations.routes import ConversationToolResult

        with _patch_conversations_db(pg_conn), app.test_request_context(f"/api/conversation_tool_result?{query}"):
            from flask import request

            request.decoded_token = {"sub": user} if user else None
            return ConversationToolResult().get()

    def test_returns_401_unauthenticated(self, app, pg_conn):
        response = self._get(app, pg_conn, f"conversation_id=x&ref={self.REF}", user=None)
        assert response.status_code == 401

    @pytest.mark.parametrize("query", ["ref=res-20261220-0123456789ab", "conversation_id=x&ref=../../etc/passwd"])
    def test_returns_400_without_a_conversation_or_a_valid_ref(self, app, pg_conn, query):
        assert self._get(app, pg_conn, query).status_code == 400

    def test_returns_404_for_another_users_conversation(self, app, pg_conn):
        conv_id = _seed_conversation(pg_conn, "owner")
        with patch("docsgpt.agents.tool_result_refs.conversation_result_file") as load:
            response = self._get(app, pg_conn, f"conversation_id={conv_id}&ref={self.REF}", user="mallory")
        assert response.status_code == 404
        load.assert_not_called()

    def test_returns_404_when_the_result_is_gone(self, app, pg_conn):
        conv_id = _seed_conversation(pg_conn, "u")
        with patch("docsgpt.agents.tool_result_refs.conversation_result_file", return_value=None):
            response = self._get(app, pg_conn, f"conversation_id={conv_id}&ref={self.REF}")
        assert response.status_code == 404

    def test_serves_the_stored_result_as_an_attachment(self, app, pg_conn):
        conv_id = _seed_conversation(pg_conn, "u")
        stored = (b'[{"id": 1}]', "application/json", f"list_items-{self.REF}.json")
        with patch("docsgpt.agents.tool_result_refs.conversation_result_file", return_value=stored) as load:
            response = self._get(app, pg_conn, f"conversation_id={conv_id}&ref={self.REF}")
        assert response.status_code == 200
        assert response.get_data() == b'[{"id": 1}]'
        assert response.headers["Content-Type"] == "application/json"
        assert response.headers["Content-Disposition"] == f'attachment; filename="list_items-{self.REF}.json"'
        load.assert_called_once_with(self.REF, user="u", conversation_id=conv_id)

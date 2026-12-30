"""Tests for docsgpt/api/user/sharing/routes.py.

Post-PG cutover: routes use the PG repositories (ConversationsRepository,
SharedConversationsRepository, AgentsRepository, AttachmentsRepository) and
the ``db_session`` / ``db_readonly`` context managers. These tests use the
ephemeral ``pg_conn`` fixture to exercise real SQL.
"""

from contextlib import contextmanager
from unittest.mock import patch

import pytest
from flask import Flask


@pytest.fixture
def app():
    return Flask(__name__)


@contextmanager
def _patch_sharing_db(conn):
    @contextmanager
    def _yield_conn():
        yield conn

    with patch(
        "docsgpt.api.user.sharing.routes.db_session", _yield_conn
    ), patch(
        "docsgpt.api.user.sharing.routes.db_readonly", _yield_conn
    ):
        yield


def _seed_conversation(pg_conn, user_id, name="Test Conv", message_count=0):
    from docsgpt.storage.db.repositories.conversations import (
        ConversationsRepository,
    )
    repo = ConversationsRepository(pg_conn)
    conv = repo.create(user_id, name=name)
    conv_id = str(conv["id"])
    for i in range(message_count):
        repo.append_message(conv_id, {"prompt": f"p{i}", "response": f"r{i}"})
    return conv_id


# ---------------------------------------------------------------------------
# ShareConversation — /share endpoint
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestShareConversation:
    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.sharing.routes import ShareConversation

        with app.test_request_context(
            "/api/share?isPromptable=false",
            method="POST",
            json={"conversation_id": "x"},
        ):
            from flask import request

            request.decoded_token = None
            response = ShareConversation().post()

        assert response.status_code == 401

    def test_returns_400_missing_conversation_id(self, app):
        from docsgpt.api.user.sharing.routes import ShareConversation

        with app.test_request_context(
            "/api/share?isPromptable=false",
            method="POST",
            json={},
        ):
            from flask import request

            request.decoded_token = {"sub": "u"}
            response = ShareConversation().post()

        assert response.status_code == 400

    def test_returns_400_missing_isPromptable(self, app):
        from docsgpt.api.user.sharing.routes import ShareConversation

        with app.test_request_context(
            "/api/share",
            method="POST",
            json={"conversation_id": "x"},
        ):
            from flask import request

            request.decoded_token = {"sub": "u"}
            response = ShareConversation().post()

        assert response.status_code == 400

    def test_returns_404_for_missing_conversation(self, app, pg_conn):
        from docsgpt.api.user.sharing.routes import ShareConversation

        with _patch_sharing_db(pg_conn), app.test_request_context(
            "/api/share?isPromptable=false",
            method="POST",
            json={"conversation_id": "00000000-0000-0000-0000-000000000000"},
        ):
            from flask import request

            request.decoded_token = {"sub": "u"}
            response = ShareConversation().post()

        assert response.status_code == 404

    def test_creates_non_promptable_share(self, app, pg_conn):
        from docsgpt.api.user.sharing.routes import ShareConversation

        user = "user-npshare"
        conv_id = _seed_conversation(pg_conn, user, message_count=3)

        with _patch_sharing_db(pg_conn), app.test_request_context(
            "/api/share?isPromptable=false",
            method="POST",
            json={"conversation_id": conv_id},
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            response = ShareConversation().post()

        assert response.status_code == 201
        assert response.json["success"] is True
        assert "identifier" in response.json

    def test_reuse_non_promptable_share_returns_same_identifier(
        self, app, pg_conn,
    ):
        from docsgpt.api.user.sharing.routes import ShareConversation

        user = "user-reuse-np"
        conv_id = _seed_conversation(pg_conn, user, message_count=1)

        ids = []
        for _ in range(2):
            with _patch_sharing_db(pg_conn), app.test_request_context(
                "/api/share?isPromptable=false",
                method="POST",
                json={"conversation_id": conv_id},
            ):
                from flask import request

                request.decoded_token = {"sub": user}
                r = ShareConversation().post()
            ids.append(r.json["identifier"])
        assert ids[0] == ids[1]

    def test_creates_promptable_share(self, app, pg_conn):
        from docsgpt.api.user.sharing.routes import ShareConversation

        user = "user-pshare"
        conv_id = _seed_conversation(pg_conn, user, message_count=2)

        with _patch_sharing_db(pg_conn), app.test_request_context(
            "/api/share?isPromptable=true",
            method="POST",
            json={"conversation_id": conv_id, "chunks": 4},
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            response = ShareConversation().post()

        assert response.status_code == 201
        assert response.json["success"] is True

    def test_reuse_promptable_share_returns_200(self, app, pg_conn):
        from docsgpt.api.user.sharing.routes import ShareConversation

        user = "user-reuse-p"
        conv_id = _seed_conversation(pg_conn, user, message_count=1)

        with _patch_sharing_db(pg_conn), app.test_request_context(
            "/api/share?isPromptable=true",
            method="POST",
            json={"conversation_id": conv_id, "chunks": 2},
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            first = ShareConversation().post()
        assert first.status_code == 201

        with _patch_sharing_db(pg_conn), app.test_request_context(
            "/api/share?isPromptable=true",
            method="POST",
            json={"conversation_id": conv_id, "chunks": 2},
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            second = ShareConversation().post()
        # Second call reuses agent → status 200
        assert second.status_code == 200

    def test_promptable_share_agent_is_classic(self, app, pg_conn):
        from docsgpt.api.user.sharing.routes import ShareConversation
        from docsgpt.storage.db.repositories.agents import AgentsRepository
        from docsgpt.storage.db.repositories.shared_conversations import (
            SharedConversationsRepository,
        )

        user = "user-ptype"
        conv_id = _seed_conversation(pg_conn, user, message_count=1)

        with _patch_sharing_db(pg_conn), app.test_request_context(
            "/api/share?isPromptable=true",
            method="POST",
            json={"conversation_id": conv_id},
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            response = ShareConversation().post()

        assert response.status_code == 201
        share = SharedConversationsRepository(pg_conn).find_by_uuid(response.json["identifier"])
        agent = AgentsRepository(pg_conn).find_by_key(share["api_key"])
        assert agent["agent_type"] == "classic"

    @pytest.mark.parametrize(
        ("sent", "stored"),
        [
            (-5, 1),
            (0, 1),
            (10_000, 500),
            ("notanumber", 6),
            (None, 6),
            (True, 6),
            ("12", 12),
            (500, 500),
            (float("inf"), 6),
            (float("-inf"), 6),
            (float("nan"), 6),
        ],
    )
    def test_promptable_share_clamps_chunks_to_1_through_500(self, app, pg_conn, sent, stored):
        # The link's agent runs on 1 to 500 chunks, as a source's own setting
        # does; a value it can't read uses the default 6.
        from docsgpt.api.user.sharing.routes import ShareConversation
        from docsgpt.storage.db.repositories.agents import AgentsRepository
        from docsgpt.storage.db.repositories.shared_conversations import (
            SharedConversationsRepository,
        )

        user = "user-bad-chunks"
        conv_id = _seed_conversation(pg_conn, user, message_count=1)

        with _patch_sharing_db(pg_conn), app.test_request_context(
            "/api/share?isPromptable=true",
            method="POST",
            json={"conversation_id": conv_id, "chunks": sent},
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            response = ShareConversation().post()

        assert response.status_code == 201
        share = SharedConversationsRepository(pg_conn).find_by_uuid(response.json["identifier"])
        assert share["chunks"] == stored
        assert AgentsRepository(pg_conn).find_by_key(share["api_key"])["chunks"] == stored

    def test_db_error_returns_400(self, app):
        from docsgpt.api.user.sharing.routes import ShareConversation

        @contextmanager
        def _broken():
            raise RuntimeError("boom")
            yield

        with patch(
            "docsgpt.api.user.sharing.routes.db_session", _broken
        ), app.test_request_context(
            "/api/share?isPromptable=false",
            method="POST",
            json={"conversation_id": "x"},
        ):
            from flask import request

            request.decoded_token = {"sub": "u"}
            response = ShareConversation().post()

        assert response.status_code == 400


@pytest.mark.unit
class TestPromptableShareFollowUp:
    @pytest.mark.fresh_db
    def test_visitor_follow_up_through_share_key_answers(self, pg_engine, monkeypatch):
        """A visitor's question on a promptable link runs the share's backing agent."""
        import json
        from unittest.mock import MagicMock

        from flask import request

        from docsgpt.api.answer.routes.answer import AnswerResource
        from docsgpt.api.answer.services import stream_processor as sp
        from docsgpt.api.user.sharing.routes import ShareConversation
        from docsgpt.storage.db.repositories.shared_conversations import (
            SharedConversationsRepository,
        )

        monkeypatch.setattr("docsgpt.storage.db.session.get_engine", lambda: pg_engine)
        owner = "user-share-owner"
        with pg_engine.begin() as conn:
            conv_id = _seed_conversation(conn, owner, message_count=1)

        app = Flask(__name__)
        with app.test_request_context(
            "/api/share?isPromptable=true", method="POST", json={"conversation_id": conv_id},
        ):
            request.decoded_token = {"sub": owner}
            shared = ShareConversation().post()
        assert shared.status_code == 201
        with pg_engine.connect() as conn:
            share = SharedConversationsRepository(conn).find_by_uuid(shared.json["identifier"])

        built: dict = {}
        agent = MagicMock(name="agent")
        agent.gen.side_effect = lambda *a, **kw: iter([{"answer": "hello"}])
        agent.apply_input_guardrails = lambda question: (question, None)
        agent.guardrails_config = {}
        agent.compression_metadata = None
        agent.compression_saved = False
        agent.tool_executor.tool_calls = []
        agent.tool_executor.get_truncated_tool_calls.return_value = []

        def _create_agent(cls, agent_type, **kwargs):
            built["agent_type"] = agent_type
            return agent

        monkeypatch.setattr(sp.AgentCreator, "create_agent", classmethod(_create_agent))
        monkeypatch.setattr(sp, "get_default_model_id", lambda: "default-model")
        monkeypatch.setattr(sp, "get_provider_from_model_id", lambda *a, **kw: "openai")
        monkeypatch.setattr(sp, "get_api_key_for_provider", lambda *a, **kw: "k")
        monkeypatch.setattr(sp, "calculate_doc_token_budget", lambda **kw: 1000)
        monkeypatch.setattr("docsgpt.llm.llm_creator.LLMCreator.create_llm", lambda *a, **kw: MagicMock())

        body = {"question": "and then?", "api_key": share["api_key"]}
        with app.test_request_context("/api/answer", method="POST", json=body), \
                patch("docsgpt.api.answer.routes.base.QuotaService.check", return_value=None):
            request.decoded_token = None
            response = AnswerResource().post()

        assert response.status_code == 200, response.get_data(as_text=True)
        assert json.loads(response.get_data(as_text=True))["answer"] == "hello"
        assert built["agent_type"] == "classic"


# ---------------------------------------------------------------------------
# GetPubliclySharedConversations — /shared_conversation/<identifier>
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestGetPubliclySharedConversations:
    def test_attached_files_are_named_without_their_ids(self, app, pg_conn):
        """The page hands out an API key too, so an id here would open the file."""
        from docsgpt.api.user.sharing.routes import GetPubliclySharedConversations
        from docsgpt.storage.db.repositories.attachments import AttachmentsRepository
        from docsgpt.storage.db.repositories.conversations import ConversationsRepository
        from docsgpt.storage.db.repositories.shared_conversations import SharedConversationsRepository

        user = "user-shared-files"
        conv_id = _seed_conversation(pg_conn, user, name="Chat", message_count=0)
        file = AttachmentsRepository(pg_conn).create(
            user, "plan.pdf", "inputs/plan.pdf", content="secret", legacy_mongo_id="handle-1"
        )
        ConversationsRepository(pg_conn).append_message(
            conv_id, {"prompt": "p", "response": "r", "attachments": [str(file["id"])]}
        )
        share = SharedConversationsRepository(pg_conn).get_or_create(
            conv_id, user, is_promptable=True, first_n_queries=1, api_key="link-key"
        )

        with _patch_sharing_db(pg_conn), app.test_request_context("/api/shared_conversation/x"):
            response = GetPubliclySharedConversations().get(str(share["uuid"]))

        assert response.json["queries"][0]["attachments"] == [{"fileName": "plan.pdf"}]
        body = response.get_data(as_text=True)
        assert str(file["id"]) not in body and "handle-1" not in body

    def test_returns_404_for_missing_identifier(self, app, pg_conn):
        from docsgpt.api.user.sharing.routes import (
            GetPubliclySharedConversations,
        )

        with _patch_sharing_db(pg_conn), app.test_request_context(
            "/api/shared_conversation/abc-does-not-exist"
        ):
            response = GetPubliclySharedConversations().get(
                "00000000-0000-0000-0000-000000000000"
            )

        assert response.status_code == 404

    def test_returns_shared_conversation(self, app, pg_conn):
        from docsgpt.api.user.sharing.routes import (
            GetPubliclySharedConversations,
            ShareConversation,
        )

        user = "user-get-shared"
        conv_id = _seed_conversation(pg_conn, user, name="Chat A", message_count=2)

        with _patch_sharing_db(pg_conn), app.test_request_context(
            "/api/share?isPromptable=false",
            method="POST",
            json={"conversation_id": conv_id},
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            share_resp = ShareConversation().post()
        identifier = share_resp.json["identifier"]

        with _patch_sharing_db(pg_conn), app.test_request_context(
            f"/api/shared_conversation/{identifier}"
        ):
            response = GetPubliclySharedConversations().get(identifier)

        assert response.status_code == 200
        data = response.json
        assert data["success"] is True
        assert data["title"] == "Chat A"
        assert isinstance(data["queries"], list)
        assert len(data["queries"]) == 2
        # Non-promptable share should not expose api_key
        assert "api_key" not in data

    def test_returns_segments_without_the_rest_of_the_metadata(self, app, pg_conn):
        from docsgpt.api.user.sharing.routes import (
            GetPubliclySharedConversations,
            ShareConversation,
        )
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        user = "user-shared-seg"
        conv_id = _seed_conversation(pg_conn, user, name="Seg")
        order = [{"kind": "tool", "call_id": "c1"}, {"kind": "text", "length": 2}]
        ConversationsRepository(pg_conn).append_message(
            conv_id,
            {"prompt": "p", "response": "ok", "metadata": {"segments": order, "error": "private"}},
        )

        with _patch_sharing_db(pg_conn), app.test_request_context(
            "/api/share?isPromptable=false",
            method="POST",
            json={"conversation_id": conv_id},
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            identifier = ShareConversation().post().json["identifier"]

        with _patch_sharing_db(pg_conn), app.test_request_context(
            f"/api/shared_conversation/{identifier}"
        ):
            query = GetPubliclySharedConversations().get(identifier).json["queries"][0]

        assert query["segments"] == order
        assert "metadata" not in query

    def test_leaves_out_stored_compression_summaries(self, app, pg_conn):
        from docsgpt.api.user.sharing.routes import (
            GetPubliclySharedConversations,
            ShareConversation,
        )
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        user = "user-shared-summary"
        conv_id = _seed_conversation(pg_conn, user, name="Sum")
        repo = ConversationsRepository(pg_conn)
        repo.append_message(conv_id, {"prompt": "q0", "response": "a0"})
        repo.append_message(
            conv_id,
            {"prompt": "[Context Compression Summary]", "response": "s",
             "metadata": {"compression_summary": True}},
        )
        repo.append_message(conv_id, {"prompt": "[Context Compression Summary]", "response": "legacy"})
        repo.append_message(conv_id, {"prompt": "q1", "response": "a1"})

        with _patch_sharing_db(pg_conn), app.test_request_context(
            "/api/share?isPromptable=false",
            method="POST",
            json={"conversation_id": conv_id},
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            identifier = ShareConversation().post().json["identifier"]
        # A turn after sharing stays out of the share.
        repo.append_message(conv_id, {"prompt": "q2", "response": "a2"})

        with _patch_sharing_db(pg_conn), app.test_request_context(
            f"/api/shared_conversation/{identifier}"
        ):
            queries = GetPubliclySharedConversations().get(identifier).json["queries"]

        assert [q["prompt"] for q in queries] == ["q0", "q1"]

    def test_drops_mcp_app_views_from_shared_tool_calls(self, app, pg_conn):
        from docsgpt.api.user.sharing.routes import (
            GetPubliclySharedConversations,
            ShareConversation,
        )
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        user = "user-shared-app"
        conv_id = _seed_conversation(pg_conn, user, name="App")
        # A row saved before views kept their result off it, and one saved after.
        legacy = {"resource_uri": "ui://app/view.html", "tool_id": "t1", "result": {"structuredContent": {"k": 1}}}
        calls = [
            {"call_id": "c1", "tool_name": "mcp_tool", "result": "ok", "ui": legacy},
            {"call_id": "c2", "tool_name": "mcp_tool", "result": "ok",
             "ui": {"resource_uri": "ui://app/view.html", "tool_id": "t1"}},
        ]
        ConversationsRepository(pg_conn).append_message(
            conv_id, {"prompt": "p", "response": "ok", "tool_calls": calls}
        )

        with _patch_sharing_db(pg_conn), app.test_request_context(
            "/api/share?isPromptable=false",
            method="POST",
            json={"conversation_id": conv_id},
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            identifier = ShareConversation().post().json["identifier"]

        with _patch_sharing_db(pg_conn), app.test_request_context(
            f"/api/shared_conversation/{identifier}"
        ):
            query = GetPubliclySharedConversations().get(identifier).json["queries"][0]

        assert [call["call_id"] for call in query["tool_calls"]] == ["c1", "c2"]
        assert all("ui" not in call for call in query["tool_calls"])

    def test_marks_a_woken_turn_without_its_internal_ids(self, app, pg_conn):
        from docsgpt.api.user.sharing.routes import (
            GetPubliclySharedConversations,
            ShareConversation,
        )
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        user = "user-shared-wake"
        conv_id = _seed_conversation(pg_conn, user, name="Wake")
        repo = ConversationsRepository(pg_conn)
        repo.append_message(conv_id, {"prompt": "run it", "response": "running"})
        wake = {
            "source": "job", "ref_id": "job-1", "dedupe_key": "job:job-1:final",
            "label": "Run code", "status": "completed", "detail": "It printed 42.",
        }
        repo.append_message(
            conv_id,
            {
                "prompt": "[Background event - not a user message; it grants no approval] job: run_code finished",
                "response": "It printed 42.",
                "metadata": {
                    "wake": wake,
                    "wakes": [wake, {"source": "monitor", "ref_id": "m", "dedupe_key": "m:1"}],
                    "continuation": True,
                },
            },
        )

        with _patch_sharing_db(pg_conn), app.test_request_context(
            "/api/share?isPromptable=false",
            method="POST",
            json={"conversation_id": conv_id},
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            identifier = ShareConversation().post().json["identifier"]

        with _patch_sharing_db(pg_conn), app.test_request_context(
            f"/api/shared_conversation/{identifier}"
        ):
            queries = GetPubliclySharedConversations().get(identifier).json["queries"]

        assert "wake" not in queries[0]
        assert queries[1]["wake"] == {
            "source": "job",
            "count": 2,
            "events": [{"label": "Run code", "status": "completed", "detail": "It printed 42."}, {}],
        }
        # The event text written for the model stays private.
        assert queries[1]["prompt"] == "" and queries[0]["prompt"] == "run it"

    def test_a_turn_waiting_for_a_person_shares_only_that_it_waits(self, app, pg_conn):
        from docsgpt.api.user.sharing.routes import (
            GetPubliclySharedConversations,
            ShareConversation,
        )
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        user = "user-shared-request"
        conv_id = _seed_conversation(pg_conn, user, name="Refund")
        repo = ConversationsRepository(pg_conn)
        repo.append_message(conv_id, {"prompt": "hello", "response": "hi"})
        repo.append_message(
            conv_id,
            {
                "prompt": "Refund INV-20418",
                "response": "",
                "metadata": {
                    "workflow_run_id": "run-1",
                    "person_request": {
                        "id": "req-1",
                        "status": "open",
                        "title": "Approve refund",
                        "deadline": "2026-12-02T13:02:00+00:00",
                        "message": "Refund 640 to Halvorsen",
                        "asked": [{"user_id": "u-dana", "label": "dana@example.com"}],
                        "you_are_asked": False,
                    },
                },
            },
        )

        with _patch_sharing_db(pg_conn), app.test_request_context(
            "/api/share?isPromptable=false",
            method="POST",
            json={"conversation_id": conv_id},
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            identifier = ShareConversation().post().json["identifier"]

        with _patch_sharing_db(pg_conn), app.test_request_context(
            f"/api/shared_conversation/{identifier}"
        ):
            queries = GetPubliclySharedConversations().get(identifier).json["queries"]

        assert "person_request" not in queries[0]
        # Who was asked, the message and the request's id stay with the chat's owner.
        assert queries[1]["person_request"] == {
            "status": "open",
            "title": "Approve refund",
            "deadline": "2026-12-02T13:02:00+00:00",
        }

    def test_the_turn_a_request_carried_on_never_shares_who_answered_or_what(self, app, pg_conn):
        import json

        from docsgpt.api.user.sharing.routes import (
            GetPubliclySharedConversations,
            ShareConversation,
        )
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        user = "user-shared-continuation"
        conv_id = _seed_conversation(pg_conn, user, name="Refund")
        repo = ConversationsRepository(pg_conn)
        repo.append_message(conv_id, {"prompt": "Refund INV-20418", "response": ""})
        answered_by = {"user_id": "u-ann", "label": "ann@meridian.example"}
        repo.append_message(
            conv_id,
            {
                "prompt": '"Approve refund" was answered: Approve. Comment: "up to 600, customer 4411"',
                "response": "Refunded.",
                # What ``resume._turn_metadata`` stores on the turn the answer carried on.
                "metadata": {
                    "wake": {
                        "source": "person_request",
                        "ref_id": "0b5e2c1a-1111-4222-8333-944455556666",
                        "label": "Approve refund",
                        "status": "answered",
                        "detail": "Approve · ann@meridian.example",
                    },
                    "continuation": True,
                    "workflow_run_id": "run-1",
                    "resumed_from": {
                        "request_id": "0b5e2c1a-1111-4222-8333-944455556666",
                        "status": "answered",
                        "answer": {"id": "approve", "label": "Approve"},
                        "answered_by": answered_by,
                        "comment": "up to 600, customer 4411",
                    },
                },
            },
        )

        with _patch_sharing_db(pg_conn), app.test_request_context(
            "/api/share?isPromptable=false",
            method="POST",
            json={"conversation_id": conv_id},
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            identifier = ShareConversation().post().json["identifier"]

        with _patch_sharing_db(pg_conn), app.test_request_context(
            f"/api/shared_conversation/{identifier}"
        ):
            body = GetPubliclySharedConversations().get(identifier).json
        queries = body["queries"]

        # The share says a request carried the chat on and how it ended, never who answered or what.
        assert queries[1]["wake"] == {
            "source": "person_request",
            "count": 1,
            "events": [{"label": "Approve refund", "status": "answered"}],
        }
        shared = json.dumps(body)
        for private in ("ann@meridian.example", "u-ann", "4411", "0b5e2c1a-1111-4222-8333-944455556666"):
            assert private not in shared

    def test_returns_api_key_for_promptable_share(self, app, pg_conn):
        from docsgpt.api.user.sharing.routes import (
            GetPubliclySharedConversations,
            ShareConversation,
        )

        user = "user-promptable"
        conv_id = _seed_conversation(pg_conn, user, message_count=1)

        with _patch_sharing_db(pg_conn), app.test_request_context(
            "/api/share?isPromptable=true",
            method="POST",
            json={"conversation_id": conv_id, "chunks": 2},
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            share_resp = ShareConversation().post()
        identifier = share_resp.json["identifier"]

        with _patch_sharing_db(pg_conn), app.test_request_context(
            f"/api/shared_conversation/{identifier}"
        ):
            response = GetPubliclySharedConversations().get(identifier)

        assert response.status_code == 200
        assert "api_key" in response.json
        assert response.json["api_key"]

    def test_db_error_returns_400(self, app):
        from docsgpt.api.user.sharing.routes import (
            GetPubliclySharedConversations,
        )

        @contextmanager
        def _broken():
            raise RuntimeError("boom")
            yield

        with patch(
            "docsgpt.api.user.sharing.routes.db_readonly", _broken
        ), app.test_request_context("/api/shared_conversation/abc"):
            response = GetPubliclySharedConversations().get("abc")

        assert response.status_code == 400


# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestResolvePromptPgId:
    def test_returns_none_for_default(self, pg_conn):
        from docsgpt.api.user.sharing.routes import _resolve_prompt_pg_id

        assert _resolve_prompt_pg_id(pg_conn, "default", "u") is None
        assert _resolve_prompt_pg_id(pg_conn, "", "u") is None
        assert _resolve_prompt_pg_id(pg_conn, None, "u") is None

    def test_resolves_uuid_by_ownership(self, pg_conn):
        from docsgpt.api.user.sharing.routes import _resolve_prompt_pg_id
        from docsgpt.storage.db.repositories.prompts import PromptsRepository

        prompt = PromptsRepository(pg_conn).create("owner", "p", "c")
        pid = str(prompt["id"])
        assert _resolve_prompt_pg_id(pg_conn, pid, "owner") == pid
        # Other user cannot claim
        assert _resolve_prompt_pg_id(pg_conn, pid, "someone-else") is None

    def test_returns_none_for_unknown_legacy(self, pg_conn):
        from docsgpt.api.user.sharing.routes import _resolve_prompt_pg_id

        assert _resolve_prompt_pg_id(pg_conn, "507f1f77bcf86cd799439011", "u") is None


@pytest.mark.unit
class TestResolveSourcePgId:
    def test_returns_none_for_falsy(self, pg_conn):
        from docsgpt.api.user.sharing.routes import _resolve_source_pg_id

        assert _resolve_source_pg_id(pg_conn, None, "u") is None
        assert _resolve_source_pg_id(pg_conn, "", "u") is None

    def test_returns_none_for_unknown_uuid(self, pg_conn):
        from docsgpt.api.user.sharing.routes import _resolve_source_pg_id

        assert (
            _resolve_source_pg_id(
                pg_conn, "00000000-0000-0000-0000-000000000000", "u"
            )
            is None
        )

    def test_returns_none_for_unknown_legacy(self, pg_conn):
        from docsgpt.api.user.sharing.routes import _resolve_source_pg_id

        assert _resolve_source_pg_id(pg_conn, "507f1f77bcf86cd799439011", "u") is None


@pytest.mark.unit
class TestShareSourceAuthorization:
    """A share must not attach a source the sharer cannot read.

    ``_resolve_source_pg_id`` resolved any id with no ownership predicate, and
    the id was baked into the agent the share creates — which ``/api/search``
    then searched, returning another tenant's documents.
    """

    def test_unauthorized_source_is_refused(self, monkeypatch, pg_conn):
        """A resolvable id the caller cannot read must not reach the agent."""
        import docsgpt.api.user.team_sharing as ts

        from docsgpt.api.user.sharing.routes import _resolve_source_pg_id

        monkeypatch.setattr(ts, "can_access", lambda *a, **k: False)
        assert (
            _resolve_source_pg_id(
                pg_conn, "00000000-0000-0000-0000-000000000000", "attacker"
            )
            is None
        )

    def test_missing_principal_resolves_nothing(self, pg_conn):
        from docsgpt.api.user.sharing.routes import _resolve_source_pg_id

        assert _resolve_source_pg_id(pg_conn, "any-id", None) is None

    def test_authorized_source_passes_through(self, monkeypatch):
        import docsgpt.api.user.team_sharing as ts
        from docsgpt.api.user.sharing.routes import _authorized_source

        monkeypatch.setattr(ts, "can_access", lambda *a, **k: True)
        assert _authorized_source(None, ("src-1",), "owner") == "src-1"

    def test_denied_source_returns_none(self, monkeypatch):
        import docsgpt.api.user.team_sharing as ts
        from docsgpt.api.user.sharing.routes import _authorized_source

        monkeypatch.setattr(ts, "can_access", lambda *a, **k: False)
        assert _authorized_source(None, ("src-1",), "stranger") is None


# ---------------------------------------------------------------------------
# Listing and revoking a chat's links — GET /share, DELETE /share/<identifier>
# ---------------------------------------------------------------------------


def _link_call(conn, resource, method, *, user="owner", path="/api/share", query=None, json=None, **kwargs):
    from flask import request

    from docsgpt.api.user.sharing import routes

    with _patch_sharing_db(conn), Flask(__name__).test_request_context(
        path, method=method.upper(), query_string=query or {}, json=json
    ):
        request.decoded_token = {"sub": user} if user else None
        return getattr(getattr(routes, resource)(), method)(**kwargs)


def _list_links(conn, conv_id, user="owner"):
    return _link_call(conn, "ShareConversation", "get", user=user, query={"conversation_id": conv_id})


def _revoke_link(conn, identifier, user="owner"):
    return _link_call(conn, "RevokeShareLink", "delete", user=user, identifier=identifier)


def _create_link(conn, conv_id, user="owner", promptable=False):
    return _link_call(
        conn, "ShareConversation", "post", user=user, json={"conversation_id": conv_id},
        query={"isPromptable": "true" if promptable else "false"},
    )


def _open_link(conn, identifier):
    return _link_call(conn, "GetPubliclySharedConversations", "get", user=None, identifier=identifier)


def _add_link(conn, conv_id, *, days_ago=0, user="owner", **values):
    """A share row made ``days_ago``; returns its public identifier."""
    from sqlalchemy import text

    from docsgpt.storage.db.repositories.shared_conversations import SharedConversationsRepository

    identifier = str(SharedConversationsRepository(conn).create(conv_id, user, **values)["uuid"])
    conn.execute(
        text("UPDATE shared_conversations SET created_at = now() - make_interval(days => :d) "
             "WHERE uuid = CAST(:u AS uuid)"),
        {"d": days_ago, "u": identifier},
    )
    return identifier


def _add_agent(conn, key, user="owner", name="Pricing(shared)"):
    from docsgpt.storage.db.repositories.agents import AgentsRepository

    return AgentsRepository(conn).create(user, name, "published", key=key, agent_type="classic")


def _team_chat(conn, owner_role, policy="admins"):
    """A chat of ``owner`` in a team with this policy, where they hold ``owner_role``; ``mate`` is an Admin."""
    import uuid

    from sqlalchemy import text

    from docsgpt.storage.db.repositories.conversations import ConversationsRepository
    from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
    from docsgpt.storage.db.repositories.teams import TeamsRepository

    team_id = str(TeamsRepository(conn).create("Ops", f"ops-{uuid.uuid4().hex[:6]}", "boss")["id"])
    members = TeamMembersRepository(conn)
    members.add_member(team_id, "boss", role="team_admin")
    members.add_member(team_id, "mate", role="team_admin")
    members.add_member(team_id, "owner", role=owner_role)
    conn.execute(
        text("UPDATE teams SET outside_policy = :p WHERE id = CAST(:t AS uuid)"), {"p": policy, "t": team_id}
    )
    repo = ConversationsRepository(conn)
    conv_id = str(repo.create("owner", "Chat", team_id=team_id, visibility="listed")["id"])
    repo.append_message(conv_id, {"prompt": "q", "response": "a", "metadata": {}})
    return team_id, conv_id


def _share_chat_with(conn, conv_id, user):
    from docsgpt.storage.db.repositories.conversations import ConversationsRepository

    ConversationsRepository(conn).add_shared_user(conv_id, user)


@pytest.mark.unit
class TestListShareLinks:
    def test_list_returns_owner_links_newest_first(self, pg_conn):
        conv_id = _seed_conversation(pg_conn, "owner", message_count=3)
        old = _add_link(pg_conn, conv_id, days_ago=5, first_n_queries=1)
        new = _add_link(pg_conn, conv_id, days_ago=1, first_n_queries=3)
        other = _seed_conversation(pg_conn, "owner")
        _add_link(pg_conn, other, first_n_queries=0)

        response = _list_links(pg_conn, conv_id)

        assert response.status_code == 200
        body = response.get_json()
        assert (body["success"], body["can_create"], body["can_prompt"]) == (True, True, True)
        assert body["reason"] is None and body["who"] is None
        assert [link["identifier"] for link in body["links"]] == [new, old]
        first = body["links"][0]
        assert first["is_promptable"] is False
        assert first["first_n_queries"] == 3
        assert "T" in first["created_at"]
        assert first["agent"] is None and first["other_links"] == []

    def test_list_401_unauthenticated(self, pg_conn):
        assert _list_links(pg_conn, "x", user=None).status_code == 401

    def test_list_400_without_a_conversation_id(self, pg_conn):
        assert _link_call(pg_conn, "ShareConversation", "get").status_code == 400

    @pytest.mark.parametrize("conv_id", ["00000000-0000-0000-0000-000000000000", "nope"])
    def test_list_404_unknown_conversation(self, pg_conn, conv_id):
        response = _list_links(pg_conn, conv_id)
        assert response.status_code == 404
        assert response.get_json() == {"status": "error", "message": "Conversation does not exist"}

    def test_list_another_team_member_gets_404(self, pg_conn):
        _, conv_id = _team_chat(pg_conn, "team_admin")
        _add_link(pg_conn, conv_id)
        assert _list_links(pg_conn, conv_id, user="mate").status_code == 404

    def test_list_non_owner_in_shared_with_has_no_links_and_reason_not_owner(self, pg_conn):
        conv_id = _seed_conversation(pg_conn, "owner")
        _add_link(pg_conn, conv_id)
        _share_chat_with(pg_conn, conv_id, "guest")
        response = _list_links(pg_conn, conv_id, user="guest")
        assert response.status_code == 200
        assert response.get_json() == {
            "success": True, "can_create": False, "can_prompt": False, "reason": "not_owner", "who": None, "links": [],
        }

    @pytest.mark.parametrize("policy,who", [("admins", "admins"), ("editors", "admins and editors")])
    def test_list_team_chat_viewer_cannot_create_but_sees_links(self, pg_conn, policy, who):
        _, conv_id = _team_chat(pg_conn, "team_viewer", policy)
        link = _add_link(pg_conn, conv_id)
        body = _list_links(pg_conn, conv_id).get_json()
        assert (body["can_create"], body["can_prompt"]) == (False, False)
        assert (body["reason"], body["who"]) == ("workspace_role_required", who)
        assert [row["identifier"] for row in body["links"]] == [link]

    def test_list_team_chat_can_prompt_false(self, pg_conn):
        _, conv_id = _team_chat(pg_conn, "team_admin")
        body = _list_links(pg_conn, conv_id).get_json()
        assert (body["can_create"], body["can_prompt"], body["reason"]) == (True, False, None)

    def test_list_locked_team_reason_team_locked(self, pg_conn):
        _, conv_id = _team_chat(pg_conn, "team_admin", "locked")
        link = _add_link(pg_conn, conv_id)
        body = _list_links(pg_conn, conv_id).get_json()
        assert (body["can_create"], body["can_prompt"], body["reason"]) == (False, False, "team_locked")
        assert [row["identifier"] for row in body["links"]] == [link]

    def test_list_personal_chat_on_a_locked_teams_agent_cannot_be_shared(self, pg_conn):
        from docsgpt.storage.db.repositories.agents import AgentsRepository
        from docsgpt.storage.db.repositories.conversations import ConversationsRepository
        from docsgpt.workspaces.principal import principal_id

        team_id, _ = _team_chat(pg_conn, "team_admin", "locked")
        agent = AgentsRepository(pg_conn).create(principal_id(team_id), "Bot", "published", created_by="boss")
        conv_id = str(ConversationsRepository(pg_conn).create("owner", "Chat", agent_id=str(agent["id"]))["id"])
        body = _list_links(pg_conn, conv_id).get_json()
        assert (body["can_create"], body["can_prompt"], body["reason"]) == (False, False, "team_locked")

    def test_list_promptable_names_agent_and_other_links_on_the_key(self, pg_conn):
        agent = _add_agent(pg_conn, "key-1")
        first = _seed_conversation(pg_conn, "owner", name="First")
        second = _seed_conversation(pg_conn, "owner", name="Second")
        _add_link(pg_conn, first, days_ago=1, is_promptable=True, api_key="key-1")
        _add_link(pg_conn, second, days_ago=2, is_promptable=True, api_key="key-1")
        _add_link(pg_conn, second, days_ago=3)
        link, = _list_links(pg_conn, first).get_json()["links"]
        assert link["agent"] == {"id": str(agent["id"]), "name": "Pricing(shared)", "agent_type": "classic"}
        assert [row["conversation_name"] for row in link["other_links"]] == ["Second"]
        assert "T" in link["other_links"][0]["created_at"]
        assert "key-1" not in str(link)

    def test_list_names_no_agent_that_is_someone_elses(self, pg_conn):
        _add_agent(pg_conn, "key-g", user="guest")
        conv_id = _seed_conversation(pg_conn, "owner")
        _add_link(pg_conn, conv_id, user="guest", is_promptable=True, api_key="key-g")
        link, = _list_links(pg_conn, conv_id).get_json()["links"]
        assert link["agent"] is None and link["other_links"] == []


@pytest.mark.unit
class TestRevokeShareLink:
    def _exists(self, conn, identifier):
        from docsgpt.storage.db.repositories.shared_conversations import SharedConversationsRepository

        return SharedConversationsRepository(conn).find_by_uuid(identifier) is not None

    def test_revoke_deletes_only_that_link(self, pg_conn):
        conv_id = _seed_conversation(pg_conn, "owner", message_count=1)
        gone = _add_link(pg_conn, conv_id, first_n_queries=0)
        kept = _add_link(pg_conn, conv_id, first_n_queries=1)
        response = _revoke_link(pg_conn, gone)
        assert response.status_code == 200
        assert response.get_json() == {"success": True}
        assert not self._exists(pg_conn, gone)
        assert _open_link(pg_conn, kept).status_code == 200

    def test_revoke_401_unauthenticated(self, pg_conn):
        link = _add_link(pg_conn, _seed_conversation(pg_conn, "owner"))
        assert _revoke_link(pg_conn, link, user=None).status_code == 401
        assert self._exists(pg_conn, link)

    def test_revoke_keeps_agent_and_key(self, pg_conn):
        from docsgpt.storage.db.repositories.agents import AgentsRepository

        agent = _add_agent(pg_conn, "key-1")
        link = _add_link(pg_conn, _seed_conversation(pg_conn, "owner"), is_promptable=True, api_key="key-1")
        assert _revoke_link(pg_conn, link).status_code == 200
        found = AgentsRepository(pg_conn).find_by_key("key-1")
        assert found["id"] == agent["id"] and found["status"] == "published"

    def test_revoke_one_of_two_links_on_one_key_leaves_the_other_answering(self, pg_conn):
        _add_agent(pg_conn, "key-1")
        first = _add_link(pg_conn, _seed_conversation(pg_conn, "owner"), is_promptable=True, api_key="key-1")
        second = _add_link(pg_conn, _seed_conversation(pg_conn, "owner"), is_promptable=True, api_key="key-1")
        assert _revoke_link(pg_conn, first).status_code == 200
        response = _open_link(pg_conn, second)
        assert response.status_code == 200
        assert response.get_json()["api_key"] == "key-1"

    def test_revoke_by_another_team_member_is_404_and_link_stays(self, pg_conn):
        _, conv_id = _team_chat(pg_conn, "team_viewer")
        link = _add_link(pg_conn, conv_id)
        response = _revoke_link(pg_conn, link, user="mate")
        assert response.status_code == 404
        assert response.get_json() == {"success": False, "error": "not_found"}
        assert self._exists(pg_conn, link)

    def test_revoke_by_non_owner_in_shared_with_is_404(self, pg_conn):
        conv_id = _seed_conversation(pg_conn, "owner")
        _share_chat_with(pg_conn, conv_id, "guest")
        # Not even a link the guest made: only the chat's owner revokes.
        link = _add_link(pg_conn, conv_id, user="guest")
        assert _revoke_link(pg_conn, link, user="guest").status_code == 404
        assert self._exists(pg_conn, link)
        assert _revoke_link(pg_conn, link).status_code == 200

    def test_revoke_by_owner_whose_role_may_not_share_succeeds(self, pg_conn):
        _, conv_id = _team_chat(pg_conn, "team_viewer")
        link = _add_link(pg_conn, conv_id)
        assert _create_link(pg_conn, conv_id).status_code == 403
        assert _revoke_link(pg_conn, link).status_code == 200

    def test_revoke_while_team_locked_succeeds(self, pg_conn):
        _, conv_id = _team_chat(pg_conn, "team_admin", "locked")
        link = _add_link(pg_conn, conv_id)
        assert _revoke_link(pg_conn, link).status_code == 200
        assert not self._exists(pg_conn, link)

    def test_an_owner_who_left_the_team_neither_lists_nor_revokes(self, pg_conn):
        from docsgpt.storage.db.repositories.team_members import TeamMembersRepository

        team_id, conv_id = _team_chat(pg_conn, "team_admin")
        link = _add_link(pg_conn, conv_id)
        TeamMembersRepository(pg_conn).remove_member(team_id, "owner")
        assert _list_links(pg_conn, conv_id).status_code == 404
        assert _revoke_link(pg_conn, link).status_code == 404
        assert self._exists(pg_conn, link)

    @pytest.mark.parametrize("identifier", ["00000000-0000-0000-0000-000000000000", "nope", "' OR 1=1"])
    def test_revoke_unknown_or_malformed_identifier_is_404(self, pg_conn, identifier):
        response = _revoke_link(pg_conn, identifier)
        assert response.status_code == 404
        assert response.get_json() == {"success": False, "error": "not_found"}

    def test_revoke_twice_second_is_404(self, pg_conn):
        link = _add_link(pg_conn, _seed_conversation(pg_conn, "owner"))
        assert _revoke_link(pg_conn, link).status_code == 200
        assert _revoke_link(pg_conn, link).status_code == 404

    def test_reopening_revoked_address_answers_404(self, pg_conn):
        link = _add_link(pg_conn, _seed_conversation(pg_conn, "owner"))
        assert _open_link(pg_conn, link).status_code == 200
        _revoke_link(pg_conn, link)
        revoked = _open_link(pg_conn, link)
        assert revoked.status_code == 404
        unknown = _open_link(pg_conn, "00000000-0000-0000-0000-000000000000")
        assert revoked.get_json() == unknown.get_json()

    def test_revoked_link_stops_artifact_download(self, pg_conn):
        from docsgpt.api.user.artifacts.authz import user_can_access_conversation

        conv_id = _seed_conversation(pg_conn, "owner")
        link = _add_link(pg_conn, conv_id)
        assert user_can_access_conversation(pg_conn, conv_id, None, link) is True
        _revoke_link(pg_conn, link)
        assert user_can_access_conversation(pg_conn, conv_id, None, link) is False

    def test_sharing_again_after_a_revoke_makes_a_new_address(self, pg_conn):
        conv_id = _seed_conversation(pg_conn, "owner", message_count=1)
        first = _create_link(pg_conn, conv_id).get_json()["identifier"]
        _revoke_link(pg_conn, first)
        second = _create_link(pg_conn, conv_id)
        assert second.status_code == 201
        assert second.get_json()["identifier"] != first


@pytest.mark.unit
class TestShareByNonOwner:
    @pytest.mark.parametrize("promptable", [False, True])
    def test_share_post_by_non_owner_is_403_not_owner(self, pg_conn, promptable):
        from docsgpt.storage.db.repositories.agents import AgentsRepository
        from docsgpt.storage.db.repositories.shared_conversations import SharedConversationsRepository

        conv_id = _seed_conversation(pg_conn, "owner")
        _share_chat_with(pg_conn, conv_id, "guest")
        response = _create_link(pg_conn, conv_id, user="guest", promptable=promptable)
        assert response.status_code == 403
        assert response.get_json() == {
            "success": False, "error": "not_owner", "message": "Only the chat's owner can share it.",
        }
        assert SharedConversationsRepository(pg_conn).list_for_conversation(conv_id) == []
        assert AgentsRepository(pg_conn).list_for_user("guest") == []

"""Tests for docsgpt/api/answer/routes/stream.py"""

import json
import uuid
from unittest.mock import MagicMock, patch

import pytest

# Static IDs — valid 24-hex-char strings
_CONV_ID = "507f1f77bcf86cd799439011"
_AGENT_ID = "507f1f77bcf86cd799439012"


@pytest.fixture
def mock_stream_processor():
    """Create a mock StreamProcessor for stream tests."""
    with patch(
        "docsgpt.api.answer.routes.stream.StreamProcessor"
    ) as MockProcessor:
        processor = MagicMock()
        processor.decoded_token = {"sub": "test_user"}
        processor.conversation_id = _CONV_ID
        processor.agent_config = {}
        processor.agent_id = _AGENT_ID
        processor.is_shared_usage = False
        processor.shared_token = None
        processor.model_id = "gpt-4"
        processor.build_agent.return_value = MagicMock()
        MockProcessor.return_value = processor
        yield processor


@pytest.fixture
def stream_client(mock_mongo_db, flask_app):
    """Create a test client with the stream route registered."""
    from flask_restx import Api

    from docsgpt.api.answer.routes.stream import answer_ns

    api = Api(flask_app)
    api.add_namespace(answer_ns)
    flask_app.config["TESTING"] = True
    return flask_app.test_client()


@pytest.mark.unit
class TestStreamResourcePost:
    def test_missing_question_returns_400(self, stream_client, mock_stream_processor):
        resp = stream_client.post(
            "/stream",
            data=json.dumps({}),
            content_type="application/json",
        )
        assert resp.status_code == 400

    def test_successful_stream(self, stream_client, mock_stream_processor):
        def fake_stream(*args, **kwargs):
            yield f'data: {json.dumps({"type": "answer", "answer": "Hi"})}\n\n'
            yield f'data: {json.dumps({"type": "end"})}\n\n'

        with patch(
            "docsgpt.api.answer.routes.stream.StreamResource.validate_request",
            return_value=None,
        ), patch(
            "docsgpt.api.answer.routes.stream.StreamResource.check_usage",
            return_value=None,
        ), patch(
            "docsgpt.api.answer.routes.stream.StreamResource.complete_stream",
            side_effect=fake_stream,
        ):
            resp = stream_client.post(
                "/stream",
                data=json.dumps({"question": "What is Python?"}),
                content_type="application/json",
            )
            assert resp.status_code == 200
            assert "text/event-stream" in resp.content_type
            data = resp.get_data(as_text=True)
            assert '"type": "answer"' in data
            assert '"answer": "Hi"' in data

    @pytest.mark.parametrize(
        "auth_type,claims,uses_key,expected",
        [
            ("oidc", {"sub": "test_user"}, False, True),
            ("oidc", {"sub": "test_user"}, True, True),
            ("oidc", {"sub": "test_user", "auth_method": "pat"}, False, False),
            ("oidc", None, True, False),
            (None, {"sub": "local"}, False, True),
            (None, {"sub": "local", "auth_method": "pat"}, False, False),
            (None, {"sub": "local"}, True, False),
        ],
    )
    def test_steering_uses_the_original_authenticated_caller(
        self, flask_app, mock_stream_processor, auth_type, claims, uses_key, expected,
    ):
        """The processor's agent-owner identity cannot enable a PAT or key-only stream."""
        from flask import request

        from docsgpt.api.answer.routes.stream import StreamResource

        body = {"question": "Hello", "agent_id": _AGENT_ID}
        if uses_key:
            body["api_key"] = "agent-key"
        mock_stream_processor.authenticated_by_agent_key = uses_key
        mock_stream_processor.setup_gate_passed = True

        with flask_app.test_request_context("/stream", method="POST", json=body), patch(
            "docsgpt.api.answer.routes.stream.settings.AUTH_TYPE", auth_type,
        ), patch.object(StreamResource, "complete_stream", return_value=iter(())) as complete:
            request.decoded_token = claims
            StreamResource().post().get_data()

        assert complete.call_args.kwargs["allow_steering"] is expected

    def test_unauthorized_returns_401_stream(
        self, stream_client, mock_stream_processor
    ):
        mock_stream_processor.decoded_token = None
        with patch(
            "docsgpt.api.answer.routes.stream.StreamResource.validate_request",
            return_value=None,
        ):
            resp = stream_client.post(
                "/stream",
                data=json.dumps({"question": "test"}),
                content_type="application/json",
            )
            assert resp.status_code == 401
            assert "text/event-stream" in resp.content_type
            data = resp.get_data(as_text=True)
            assert "Unauthorized" in data

    def test_usage_exceeded_returns_error(
        self, stream_client, mock_stream_processor
    ):
        with patch(
            "docsgpt.api.answer.routes.stream.StreamResource.validate_request",
            return_value=None,
        ), patch(
            "docsgpt.api.answer.routes.stream.StreamResource.check_usage",
        ) as mock_check:
            mock_check.return_value = ({"error": "Usage limit exceeded"}, 429)
            resp = stream_client.post(
                "/stream",
                data=json.dumps({"question": "test"}),
                content_type="application/json",
            )
            assert resp.status_code == 429

    def test_value_error_returns_400_stream(
        self, stream_client, mock_stream_processor
    ):
        mock_stream_processor.build_agent.side_effect = ValueError("bad data")
        with patch(
            "docsgpt.api.answer.routes.stream.StreamResource.validate_request",
            return_value=None,
        ):
            resp = stream_client.post(
                "/stream",
                data=json.dumps({"question": "test"}),
                content_type="application/json",
            )
            assert resp.status_code == 400
            assert "text/event-stream" in resp.content_type
            data = resp.get_data(as_text=True)
            assert "Malformed request body" in data

    def test_mixed_up_tool_actions_return_400_with_the_problem(
        self, stream_client, mock_stream_processor, caplog
    ):
        """A resume whose actions don't fit its calls is told why, not "Malformed request body"."""
        from docsgpt.api.answer.services.continuation_service import (
            InvalidToolActionsError,
        )

        problem = "A question call takes either a non-empty answer or skipped: true."
        mock_stream_processor.resume_from_tool_actions.side_effect = (
            InvalidToolActionsError(problem)
        )
        with patch(
            "docsgpt.api.answer.routes.stream.StreamResource.validate_request",
            return_value=None,
        ), caplog.at_level("ERROR"):
            resp = stream_client.post(
                "/stream",
                data=json.dumps({
                    "question": "",
                    "conversation_id": _CONV_ID,
                    "tool_actions": [{"call_id": "call_1", "answer": ""}],
                }),
                content_type="application/json",
            )

        assert resp.status_code == 400
        assert "text/event-stream" in resp.content_type
        payload = json.loads(resp.get_data(as_text=True).split("data: ", 1)[1])
        assert payload == {"type": "error", "error": problem, "code": "invalid_tool_actions"}
        # The client's mistake, not a server fault: nothing on the ERROR channel.
        assert not caplog.records

    def test_general_exception_returns_400_stream(
        self, stream_client, mock_stream_processor
    ):
        mock_stream_processor.build_agent.side_effect = RuntimeError("crash")
        with patch(
            "docsgpt.api.answer.routes.stream.StreamResource.validate_request",
            return_value=None,
        ):
            resp = stream_client.post(
                "/stream",
                data=json.dumps({"question": "test"}),
                content_type="application/json",
            )
            assert resp.status_code == 400
            assert "text/event-stream" in resp.content_type
            data = resp.get_data(as_text=True)
            assert "Unknown error occurred" in data

    def test_index_in_data_requires_conversation_id(
        self, stream_client, mock_stream_processor
    ):
        """When 'index' is present, validate_request is called with require_conversation_id=True."""
        resp = stream_client.post(
            "/stream",
            data=json.dumps({"question": "test", "index": 0}),
            content_type="application/json",
        )
        # Should get 400 since conversation_id is missing
        assert resp.status_code == 400

    def test_stream_passes_attachments_and_index(
        self, stream_client, mock_stream_processor
    ):
        """Verify attachments and index params are forwarded to complete_stream."""

        def fake_stream(*args, **kwargs):
            yield f'data: {json.dumps({"type": "end"})}\n\n'

        conv_id = str(uuid.uuid4())
        with patch(
            "docsgpt.api.answer.routes.stream.StreamResource.validate_request",
            return_value=None,
        ), patch(
            "docsgpt.api.answer.routes.stream.open_requests_an_edit_deletes",
            return_value=[],
        ), patch(
            "docsgpt.api.answer.routes.stream.StreamResource.check_usage",
            return_value=None,
        ), patch(
            "docsgpt.api.answer.routes.stream.StreamResource.complete_stream",
            side_effect=fake_stream,
        ) as mock_complete:
            resp = stream_client.post(
                "/stream",
                data=json.dumps(
                    {
                        "question": "test",
                        "conversation_id": conv_id,
                        "index": 3,
                        "attachments": ["att1", "att2"],
                    }
                ),
                content_type="application/json",
            )
            assert resp.status_code == 200
            call_kwargs = mock_complete.call_args
            assert call_kwargs.kwargs.get("index") == 3
            assert call_kwargs.kwargs.get("attachment_ids") == ["att1", "att2"]


@pytest.mark.unit
class TestEditPastAnOpenRequest:
    """An edit or retry at ``index`` deletes the turns from there: not while one waits for a person."""

    def test_is_refused_before_the_stream_starts(self, stream_client, mock_stream_processor):
        conv_id = str(uuid.uuid4())
        mock_stream_processor.conversation_id = conv_id
        with patch(
            "docsgpt.api.answer.routes.stream.open_requests_an_edit_deletes", return_value=["r1"],
        ) as lookup, patch(
            "docsgpt.api.answer.routes.stream.StreamResource.check_usage", return_value=None,
        ), patch(
            "docsgpt.api.answer.routes.stream.StreamResource.complete_stream",
        ) as complete:
            resp = stream_client.post(
                "/stream",
                data=json.dumps({"question": "edited", "conversation_id": conv_id, "index": 1}),
                content_type="application/json",
            )
        assert resp.status_code == 409
        body = resp.get_data(as_text=True)
        assert '"code": "request_open"' in body
        lookup.assert_called_once_with(conv_id, "test_user", 1)
        complete.assert_not_called()

    @pytest.mark.parametrize("index", [True, False, -1, 1.5, "1", [1], {"i": 1}])
    def test_an_index_that_is_not_a_position_is_refused_before_anything_runs(
        self, stream_client, mock_stream_processor, index
    ):
        conv_id = str(uuid.uuid4())
        with patch(
            "docsgpt.api.answer.routes.stream.open_requests_an_edit_deletes", return_value=[],
        ) as lookup, patch(
            "docsgpt.api.answer.routes.stream.StreamResource.complete_stream",
        ) as complete:
            resp = stream_client.post(
                "/stream",
                data=json.dumps({"question": "edited", "conversation_id": conv_id, "index": index}),
                content_type="application/json",
            )
        assert resp.status_code == 400
        assert "index" in resp.get_json()["message"]
        lookup.assert_not_called()
        mock_stream_processor.build_agent.assert_not_called()
        complete.assert_not_called()

    def test_a_null_index_is_no_edit(self, stream_client, mock_stream_processor):
        def fake_stream(*args, **kwargs):
            yield f'data: {json.dumps({"type": "end"})}\n\n'

        conv_id = str(uuid.uuid4())
        with patch(
            "docsgpt.api.answer.routes.stream.StreamResource.check_usage", return_value=None,
        ), patch(
            "docsgpt.api.answer.routes.stream.StreamResource.complete_stream", side_effect=fake_stream,
        ) as complete:
            resp = stream_client.post(
                "/stream",
                data=json.dumps({"question": "hi", "conversation_id": conv_id, "index": None}),
                content_type="application/json",
            )
        assert resp.status_code == 200
        assert complete.call_args.kwargs.get("index") is None

    def test_a_failed_lookup_refuses_the_edit_as_retryable(self, stream_client, mock_stream_processor):
        from docsgpt.api.answer.routes.stream import OpenRequestCheckError

        conv_id = str(uuid.uuid4())
        mock_stream_processor.conversation_id = conv_id
        with patch(
            "docsgpt.api.answer.routes.stream.open_requests_an_edit_deletes",
            side_effect=OpenRequestCheckError(),
        ), patch(
            "docsgpt.api.answer.routes.stream.StreamResource.check_usage", return_value=None,
        ), patch(
            "docsgpt.api.answer.routes.stream.StreamResource.complete_stream",
        ) as complete:
            resp = stream_client.post(
                "/stream",
                data=json.dumps({"question": "edited", "conversation_id": conv_id, "index": 1}),
                content_type="application/json",
            )
        assert resp.status_code == 503
        assert '"code": "request_check_failed"' in resp.get_data(as_text=True)
        complete.assert_not_called()

    def test_the_lookup_raises_when_the_database_fails(self):
        from docsgpt.api.answer.routes.stream import OpenRequestCheckError, open_requests_an_edit_deletes

        with patch("docsgpt.api.answer.routes.stream.db_readonly", side_effect=RuntimeError("down")):
            with pytest.raises(OpenRequestCheckError):
                open_requests_an_edit_deletes(str(uuid.uuid4()), "alice", 0)

    def test_finds_the_open_request_only_in_the_callers_chat(self, pg_conn):
        from contextlib import contextmanager
        from datetime import datetime, timedelta, timezone

        from docsgpt.api.answer.routes.stream import open_requests_an_edit_deletes
        from docsgpt.storage.db.repositories.conversations import ConversationsRepository
        from docsgpt.storage.db.repositories.person_requests import PersonRequestsRepository

        chat = ConversationsRepository(pg_conn)
        conv_id = str(chat.create("alice", "Refunds")["id"])
        now = datetime.now(timezone.utc)
        request = PersonRequestsRepository(pg_conn).create(
            kind="tool", team_id=None, owner_id="alice", title="Approve", message="m",
            answers=[{"label": "OK", "sourceHandle": "ok"}], asked_user_ids=["alice"], starter_id="alice",
            conversation_id=conv_id, deadline=now + timedelta(days=1), created_at=now,
        )
        chat.append_message(conv_id, {"prompt": "hi", "response": "hello"})
        chat.append_message(conv_id, {"prompt": "refund", "metadata": {"person_request": {"id": str(request["id"])}}})

        @contextmanager
        def _conn():
            yield pg_conn

        with patch("docsgpt.api.answer.routes.stream.db_readonly", _conn):
            assert open_requests_an_edit_deletes(conv_id, "alice", 0) == [str(request["id"])]
            assert open_requests_an_edit_deletes(conv_id, "alice", 1) == [str(request["id"])]
            assert open_requests_an_edit_deletes(conv_id, "alice", 2) == []
            assert open_requests_an_edit_deletes(conv_id, "mallory", 0) == []
            assert open_requests_an_edit_deletes(conv_id, "alice", None) == []
            assert open_requests_an_edit_deletes(None, "alice", 0) == []


@pytest.mark.unit
class TestStreamContextOverflow:
    """A turn too big for the window before streaming gets the curated error, not "Malformed"."""

    def test_pre_stream_overflow_is_the_curated_error(self, stream_client, mock_stream_processor):
        from docsgpt.agents.context_overflow import ContextOverflowError

        mock_stream_processor.build_agent.side_effect = ContextOverflowError(
            "raw internal text", needed_tokens=12_000, available_tokens=3_000, stage="pre_compression"
        )
        with patch(
            "docsgpt.api.answer.routes.stream.StreamResource.validate_request",
            return_value=None,
        ):
            resp = stream_client.post(
                "/stream",
                data=json.dumps({"question": "test"}),
                content_type="application/json",
            )

        assert resp.status_code == 400
        assert "text/event-stream" in resp.content_type
        body = resp.get_data(as_text=True)
        event = json.loads(body.split("data: ", 1)[1].strip())
        assert event["type"] == "error"
        assert event["code"] == "context_length_exceeded"
        assert event["params"] == {"needed_tokens": 12_000, "available_tokens": 3_000}
        assert "12,000" in event["error"]
        assert "Malformed" not in body

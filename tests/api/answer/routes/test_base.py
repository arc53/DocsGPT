import json
import uuid
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest


@pytest.mark.unit
class TestBaseAnswerValidation:
    pass

    def test_validate_request_passes_with_required_fields(
        self, mock_mongo_db, flask_app
    ):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            data = {"question": "What is Python?"}

            result = resource.validate_request(data)

            assert result is None

    def test_validate_request_fails_without_question(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            data = {}

            result = resource.validate_request(data)

            assert result is not None
            assert result.status_code == 400
            assert "question" in result.json["message"].lower()

    def test_validate_with_conversation_id_required(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            data = {"question": "Test"}

            result = resource.validate_request(data, require_conversation_id=True)

            assert result is not None
            assert result.status_code == 400
            assert "conversation_id" in result.json["message"].lower()

    def test_validate_passes_with_all_required_fields(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            data = {"question": "Test", "conversation_id": str(uuid.uuid4())}

            result = resource.validate_request(data, require_conversation_id=True)

            assert result is None


@pytest.mark.unit
class TestUsageChecking:
    pass

    def test_returns_none_when_no_api_key(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            agent_config = {}

            result = resource.check_usage(agent_config)

            assert result is None









@pytest.mark.unit
class TestGPTModelRetrieval:
    pass

    def test_initializes_gpt_model(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()

            assert hasattr(resource, "default_model_id")
            assert resource.default_model_id is not None


@pytest.mark.unit
class TestConversationServiceIntegration:
    pass

    def test_initializes_conversation_service(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()

            assert hasattr(resource, "conversation_service")
            assert resource.conversation_service is not None



@pytest.mark.unit
class TestCompleteStreamMethod:
    pass

    def test_streams_answer_chunks(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()

            mock_agent = MagicMock()
            mock_agent.gen.return_value = iter(
                [
                    {"answer": "Hello "},
                    {"answer": "world!"},
                ]
            )

            decoded_token = {"sub": "user123"}

            stream = list(
                resource.complete_stream(
                    question="Test question",
                    agent=mock_agent,
                    conversation_id=None,
                    user_api_key=None,
                    decoded_token=decoded_token,
                    should_persist=False,
                )
            )

            answer_chunks = [s for s in stream if '"type": "answer"' in s]
            assert len(answer_chunks) == 2
            assert '"answer": "Hello "' in answer_chunks[0]
            assert '"answer": "world!"' in answer_chunks[1]

    def test_streams_sources(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()

            mock_agent = MagicMock()
            mock_agent.gen.return_value = iter(
                [
                    {"answer": "Test answer"},
                    {"sources": [{"title": "doc1.txt", "text": "x" * 200}]},
                ]
            )

            decoded_token = {"sub": "user123"}

            stream = list(
                resource.complete_stream(
                    question="Test?",
                    agent=mock_agent,
                    conversation_id=None,
                    user_api_key=None,
                    decoded_token=decoded_token,
                    should_persist=False,
                )
            )

            source_chunks = [s for s in stream if '"type": "source"' in s]
            assert len(source_chunks) == 1
            assert '"title": "doc1.txt"' in source_chunks[0]

    def test_handles_error_during_streaming(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()

            mock_agent = MagicMock()
            mock_agent.gen.side_effect = Exception("Test error")

            decoded_token = {"sub": "user123"}

            stream = list(
                resource.complete_stream(
                    question="Test?",
                    agent=mock_agent,
                    conversation_id=None,
                    user_api_key=None,
                    decoded_token=decoded_token,
                    should_persist=False,
                )
            )

            assert any('"type": "error"' in s for s in stream)

    def test_user_facing_error_is_not_sanitized(self, mock_mongo_db, flask_app):
        """A user_facing error (e.g. an artifact-quota notice) streams verbatim.

        Without the flag, sanitize_api_error substring-matches "quota" and rewrites the
        message into a misleading rate-limit notice.
        """
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()

            mock_agent = MagicMock()
            mock_agent.gen.return_value = iter(
                [
                    {
                        "type": "error",
                        "user_facing": True,
                        "error": "This run's input documents exceed your artifact storage quota.",
                    }
                ]
            )

            stream = list(
                resource.complete_stream(
                    question="Test?",
                    agent=mock_agent,
                    conversation_id=None,
                    user_api_key=None,
                    decoded_token={"sub": "user123"},
                    should_persist=False,
                )
            )

            error_chunks = [s for s in stream if '"type": "error"' in s]
            assert error_chunks
            assert "artifact storage quota" in error_chunks[0]
            assert "Rate limit exceeded" not in error_chunks[0]

    def test_notice_is_forwarded_verbatim_and_not_an_error(self, mock_mongo_db, flask_app):
        """A non-fatal ``notice`` streams through as a notice, never as an error.

        A ``notice`` (e.g. some workflow input documents were dropped) must not be
        emitted as ``type: error`` -- the client treats an error event as terminal and
        disables reconnect -- and its text must not be run through sanitize_api_error.
        """
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()

            mock_agent = MagicMock()
            mock_agent.gen.return_value = iter(
                [{"type": "notice", "notice": "big.txt exceeds the per-file size limit"}]
            )

            stream = list(
                resource.complete_stream(
                    question="Test?",
                    agent=mock_agent,
                    conversation_id=None,
                    user_api_key=None,
                    decoded_token={"sub": "user123"},
                    should_persist=False,
                )
            )

            notice_chunks = [s for s in stream if '"type": "notice"' in s]
            assert notice_chunks
            assert "big.txt exceeds the per-file size limit" in notice_chunks[0]
            # Crucially, it is not surfaced as an error event.
            assert not [s for s in stream if '"type": "error"' in s]

    def test_non_user_facing_error_is_sanitized(self, mock_mongo_db, flask_app):
        """A raw error without the flag is still routed through sanitize_api_error."""
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()

            mock_agent = MagicMock()
            mock_agent.gen.return_value = iter(
                [{"type": "error", "error": "OpenAI 429: quota exceeded for this key"}]
            )

            stream = list(
                resource.complete_stream(
                    question="Test?",
                    agent=mock_agent,
                    conversation_id=None,
                    user_api_key=None,
                    decoded_token={"sub": "user123"},
                    should_persist=False,
                )
            )

            error_chunks = [s for s in stream if '"type": "error"' in s]
            assert error_chunks
            assert "Rate limit exceeded" in error_chunks[0]

    def test_saves_conversation_when_enabled(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()

            mock_agent = MagicMock()
            mock_agent.gen.return_value = iter(
                [
                    {"answer": "Test answer"},
                ]
            )

            decoded_token = {"sub": "user123"}

            # The fresh-question path now reserves a row before agent.gen()
            # and calls finalize_message at end of stream — assert both fire.
            with patch.object(
                resource.conversation_service, "save_user_question"
            ) as mock_reserve, patch.object(
                resource.conversation_service, "finalize_message"
            ) as mock_finalize:
                mock_reserve.return_value = {
                    "conversation_id": str(uuid.uuid4()),
                    "message_id": str(uuid.uuid4()),
                    "request_id": "req-1",
                }
                mock_finalize.return_value = True

                list(
                    resource.complete_stream(
                        question="Test?",
                        agent=mock_agent,
                        conversation_id=None,
                        user_api_key=None,
                        decoded_token=decoded_token,
                        should_persist=True,
                    )
                )

                mock_reserve.assert_called_once()
                mock_finalize.assert_called_once()

    def test_tool_executor_conversation_id_set_after_reserve(
        self, mock_mongo_db, flask_app,
    ):
        """Regression: ``save_user_question`` may mint a fresh
        ``conversation_id`` (first turn). The propagation MUST land on
        ``agent.tool_executor.conversation_id`` BEFORE ``agent.gen`` runs,
        so tools needing a conversation home (``scheduler`` in an agentless
        chat) see it on the very first call.
        """
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()

            fresh_conv_id = str(uuid.uuid4())
            seen_conv_id_on_gen: dict = {}

            mock_agent = MagicMock()
            tool_executor = MagicMock()
            # Start with no conversation_id — the propagation must set it.
            tool_executor.conversation_id = None
            mock_agent.tool_executor = tool_executor

            def _gen(**_kwargs):
                # Capture the executor's id at the exact moment gen runs;
                # this is what tools see when called from the agent loop.
                seen_conv_id_on_gen["value"] = (
                    mock_agent.tool_executor.conversation_id
                )
                yield {"answer": "ok"}

            mock_agent.gen.side_effect = _gen
            mock_agent.gen.return_value = None  # use side_effect instead

            with patch.object(
                resource.conversation_service, "save_user_question"
            ) as mock_reserve, patch.object(
                resource.conversation_service, "finalize_message",
                return_value=True,
            ):
                mock_reserve.return_value = {
                    "conversation_id": fresh_conv_id,
                    "message_id": str(uuid.uuid4()),
                    "request_id": "req-prop",
                }

                list(
                    resource.complete_stream(
                        question="schedule something",
                        agent=mock_agent,
                        conversation_id=None,  # caller had no conv yet
                        user_api_key=None,
                        decoded_token={"sub": "user-prop"},
                        should_persist=True,
                    )
                )

            # The fresh id reserved by save_user_question must reach the
            # tool_executor before agent.gen consumes it.
            assert seen_conv_id_on_gen["value"] == fresh_conv_id
            assert tool_executor.conversation_id == fresh_conv_id

    @pytest.mark.parametrize(
        "agent_type,native_stream,executor_flags",
        [
            ("workflow", True, {}),
            ("research", True, {}),
            ("classic", False, {}),
            ("classic", True, {"headless": True}),
            ("classic", True, {"external_caller": True}),
            ("classic", True, {"public_link_caller": True}),
        ],
    )
    @pytest.mark.fresh_db
    def test_unsupported_turn_reserves_a_message_without_opening_steering(
        self, pg_conn, flask_app, agent_type, native_stream, executor_flags
    ):
        """The run sees its reserved ID even when the entry point cannot steer it."""
        from docsgpt.agents.agent_creator import AgentCreator
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            message_id = str(uuid.uuid4())
            seen: dict = {}
            mock_agent = MagicMock(spec=AgentCreator.agents[agent_type])
            flags = dict(headless=False, external_caller=False, public_link_caller=False)
            mock_agent.tool_executor = MagicMock(**{**flags, **executor_flags})
            mock_agent.started_by = None

            def _gen(**_kwargs):
                seen["started_by"] = mock_agent.started_by
                seen["steering_open"] = mock_agent.tool_executor.steering_enabled is True
                yield {"answer": "ok"}

            mock_agent.gen.side_effect = _gen
            with patch.object(
                resource.conversation_service, "save_user_question",
                return_value={"conversation_id": str(uuid.uuid4()), "message_id": message_id},
            ) as reserve, patch.object(
                resource.conversation_service, "finalize_message", return_value=True,
            ) as finalize:
                frames = list(
                    resource.complete_stream(
                        question="run the flow",
                        agent=mock_agent,
                        conversation_id=None,
                        user_api_key=None,
                        decoded_token={"sub": "user-flow"},
                        should_persist=True,
                        allow_steering=native_stream,
                    )
                )
            assert reserve.call_args.kwargs["steering_supported"] is False
            message = next(
                event for frame in frames
                if (event := json.loads(frame.split("data: ", 1)[1]))["type"] == "message_id"
            )
            assert message.get("steering_supported") is (False if native_stream else None)
            assert seen["started_by"] == message_id
            assert seen["steering_open"] is False
            finalize.assert_called_once()

    @pytest.mark.parametrize("exit_kind", ["provider", "guardrail", "stop", "disconnect", "queue_down"])
    def test_stream_settles_unread_steering_before_cleanup(self, flask_app, exit_kind):
        """Early exits report still-owned instructions before the terminal event."""
        from docsgpt.activity.steering import SteeringClose, SteeringEntry, SteeringReader
        from docsgpt.agents.classic_agent import ClassicAgent
        from docsgpt.api.answer.routes import base

        resource = base.BaseAnswerResource()
        message_id = str(uuid.uuid4())
        resource.conversation_service = MagicMock()
        resource.conversation_service.was_superseded.return_value = False
        resource.conversation_service.save_user_question.return_value = {
            "conversation_id": str(uuid.uuid4()), "message_id": message_id,
        }
        resource.conversation_service.finalize_message.return_value = base.MessageUpdateOutcome.UPDATED
        agent = MagicMock(spec=ClassicAgent)
        agent.apply_input_guardrails.return_value = ("test", None)
        reader = SteeringReader()
        agent.tool_executor = MagicMock(
            headless=False, external_caller=False, public_link_caller=False,
            steering_reader=reader, steering_close_confirmed=None,
        )
        unread = SteeringEntry("use blue", "s1")
        drained = SteeringEntry("compare both options", "s2")

        def gen(**_kwargs):
            if exit_kind in ("provider", "queue_down"):
                raise RuntimeError("provider failed before its first checkpoint")
            if exit_kind == "stop":
                reader.unreported.append(drained.not_applied_event())
                raise base.StreamStopped()
            yield {"type": "error", "error": "Blocked", "guardrail": {"stage": "input"}}

        agent.gen.side_effect = gen
        journal = MagicMock()
        journal.flush.return_value = True
        frames = []
        close_result = SteeringClose(confirmed=False) if exit_kind == "queue_down" else SteeringClose(
            confirmed=True, instructions=[unread],
        )
        with flask_app.app_context(), patch.object(base.time, "sleep"), patch.object(
            base, "close_steering", return_value=close_result,
        ) as close, patch.object(
            base, "BatchedJournalWriter", return_value=journal,
        ), patch.object(base, "record_event", journal.record), patch.object(
            base, "fold_background_turn", return_value=("test", []),
        ), patch.object(
            resource, "_persist_turn_log",
        ):
            stream = resource.complete_stream(
                question="test", agent=agent, conversation_id=None, user_api_key=None,
                decoded_token={"sub": "user123"}, allow_steering=True,
            )
            frames.append(next(stream))
            if exit_kind == "disconnect":
                stream.close()
            else:
                frames.extend(stream)

        recorded = [(call.args[-3], call.args[-1]) for call in journal.record.call_args_list]
        events = [event for _, event in recorded if event["type"] == "steering"]
        if exit_kind == "queue_down":
            assert close.call_count == 3
            assert all(event["type"] != "error" for _, event in recorded)
            assert events == []
            return
        close.assert_called_once_with(message_id, reader=reader, acknowledge=False)
        expected = [unread.not_applied_event()]
        if exit_kind == "stop":
            expected.insert(0, drained.not_applied_event())
        assert events == expected
        last_steering_seq = max(seq for seq, event in recorded if event["type"] == "steering")
        terminal_seq, terminal = next((seq, event) for seq, event in recorded if event["type"] == "error")
        assert last_steering_seq < terminal_seq
        calls = journal.mock_calls
        steering_call = next(i for i, call in enumerate(calls) if call[0] == "record" and call.args[-1] == expected[-1])
        terminal_call = next(i for i, call in enumerate(calls) if call[0] == "record" and call.args[-1] == terminal)
        assert any(call[0] == "flush" for call in calls[steering_call + 1:terminal_call])
        wire = [json.loads(frame.split("data: ", 1)[1]) for frame in frames]
        assert [event for event in wire if event["type"] == "steering"] == (
            [] if exit_kind == "disconnect" else expected
        )

    @pytest.mark.fresh_db
    @pytest.mark.parametrize("exit_kind", ["provider", "output_guardrail"])
    @pytest.mark.parametrize("transient_failure", [False, True])
    def test_terminal_record_waits_for_committed_steering(
        self, flask_app, pg_engine, monkeypatch, exit_kind, transient_failure,
    ):
        """Read through a separate transaction when the route records its error."""
        from docsgpt.activity.steering import SteeringEntry, SteeringReader
        from docsgpt.agents.classic_agent import ClassicAgent
        from docsgpt.api.answer.routes import base
        from docsgpt.guardrails.config import GuardrailsConfig
        from docsgpt.guardrails.engine import GuardrailEngine
        from docsgpt.storage.db.repositories.message_events import MessageEventsRepository

        monkeypatch.setattr("docsgpt.storage.db.session.get_engine", lambda: pg_engine)
        writer = base.BatchedJournalWriter
        unread = SteeringEntry("use blue", "s1").not_applied_event()
        first_commit = True
        bulk_record = MessageEventsRepository.bulk_record

        def commit(repo, message_id, events):
            nonlocal first_commit
            if transient_failure and first_commit:
                first_commit = False
                raise OSError("journal temporarily unavailable")
            return bulk_record(repo, message_id, events)

        monkeypatch.setattr(MessageEventsRepository, "bulk_record", commit)

        class ObservedWriter(writer):
            def __init__(self, message_id, **kwargs):
                super().__init__(message_id, batch_size=1000, batch_interval_ms=600_000, **kwargs)
                self.message_id = message_id

            def record(self, sequence_no, event_type, payload=None):
                if event_type == "error":
                    with pg_engine.connect() as conn:
                        durable = MessageEventsRepository(conn).read_after(self.message_id)
                    assert [(row["sequence_no"], row["payload"]) for row in durable if row["event_type"] == "steering"] == [
                        (sequence_no - (2 if exit_kind == "output_guardrail" else 1), unread),
                    ]
                return super().record(sequence_no, event_type, payload)

        agent = MagicMock(spec=ClassicAgent)
        agent.apply_input_guardrails.return_value = ("test", None)
        agent.tool_executor = MagicMock(
            headless=False, external_caller=False, public_link_caller=False,
            steering_reader=SteeringReader(), steering_close_confirmed=None,
        )
        agent.json_schema = None
        agent.guardrails = None
        agent.attachments = []
        agent._guardrail_block_event = ClassicAgent._guardrail_block_event
        agent._llm_handler = lambda response, *_: response
        if exit_kind == "output_guardrail":
            agent.guardrails = GuardrailEngine(GuardrailsConfig.model_validate({
                "enabled": True,
                "mode": "scan_all",
                "controls": [{
                    "check": "denylist", "stage": "output", "action": "block",
                    "settings": {"terms": ["classified"]},
                }],
            }))

        provider_started = []

        def provider():
            provider_started.append(True)
            if exit_kind != "output_guardrail":
                raise RuntimeError("provider iteration failed")
            yield "classified " + "padding " * 40

        agent.gen.side_effect = lambda **_: ClassicAgent._handle_response(agent, provider(), {}, [], None)
        resource = base.BaseAnswerResource()
        with flask_app.app_context(), patch.object(base, "BatchedJournalWriter", ObservedWriter), patch.object(
            base.time, "sleep",
        ), patch.object(base, "fold_background_turn", return_value=("test", [])), patch.object(resource, "_persist_turn_log"):
            stream = resource.complete_stream(
                "test", agent, None, None, {"sub": "u"}, visibility="hidden", allow_steering=True,
            )
            message_id = json.loads(next(stream).split("data: ", 1)[1])["message_id"]
            self._accept_steering(flask_app, message_id, "use blue", "s1")
            wire = [json.loads(frame.split("data: ", 1)[1]) for frame in stream]
        assert provider_started == [True]
        with pg_engine.connect() as conn:
            events = MessageEventsRepository(conn).read_after(message_id)
        assert [row["payload"] for row in events if row["event_type"] == "steering"] == [unread]
        errors = [row for row in events if row["event_type"] == "error"]
        assert len(errors) == 1
        assert next(row["sequence_no"] for row in events if row["event_type"] == "steering") < errors[0]["sequence_no"]
        if exit_kind == "output_guardrail":
            assert next(event for event in wire if event["type"] == "guardrail")["guardrail"]["stage"] == "output"

    @staticmethod
    def _accept_steering(app, message_id, instruction, steering_id):
        from flask import request

        from docsgpt.api.user.activity.routes import MessageSteer

        with app.test_request_context(
            f"/api/messages/{message_id}/steer", method="POST",
            json={"instruction": instruction, "steering_id": steering_id},
        ):
            request.decoded_token = {"sub": "u"}
            assert MessageSteer().post(message_id).status_code == 202

    @pytest.mark.fresh_db
    @pytest.mark.parametrize("exit_kind", ["superseded", "crash"])
    def test_recovery_does_not_need_the_retiring_producer(self, flask_app, pg_engine, monkeypatch, exit_kind):
        """Recover committed, claimed and unread instructions before the old producer runs again."""
        from flask import request

        from docsgpt.activity.steering import SteeringEntry, SteeringReader, take_steering_instructions
        from docsgpt.agents.classic_agent import ClassicAgent
        from docsgpt.api.answer.routes import base
        from docsgpt.api.user.conversations.routes import GetMessageTail, GetSingleConversation
        from docsgpt.storage.db.repositories.message_events import MessageEventsRepository
        from docsgpt.storage.db.repositories.reconciliation import ReconciliationRepository

        monkeypatch.setattr("docsgpt.storage.db.session.get_engine", lambda: pg_engine)
        resource = base.BaseAnswerResource()
        agent = MagicMock(spec=ClassicAgent)
        agent.apply_input_guardrails.return_value = ("test", None)
        agent.tool_executor = MagicMock(
            headless=False, external_caller=False, public_link_caller=False,
            steering_reader=SteeringReader(), steering_close_confirmed=None,
        )
        unread = SteeringEntry("use blue", "unread")
        claimed = SteeringEntry("compare options", "claimed")
        applied = {"type": "steering", "steering_id": "applied", "instruction": "use red"}
        agent.gen.return_value = iter([applied])

        def tail(message_id, user):
            with flask_app.test_request_context():
                request.decoded_token = {"sub": user}
                return GetMessageTail().get(message_id)

        with flask_app.app_context(), patch.object(
            base, "fold_background_turn", return_value=("test", []),
        ), patch.object(resource, "_persist_turn_log"):
            old = resource.complete_stream(
                "test", agent, None, None, {"sub": "u"}, visibility="hidden", allow_steering=True,
            )
            handshake = json.loads(next(old).split("data: ", 1)[1])
            old_id = handshake["message_id"]
            self._accept_steering(flask_app, old_id, "use red", "applied")
            self._accept_steering(flask_app, old_id, claimed.instruction, claimed.steering_id)
            assert take_steering_instructions(old_id, reader=agent.tool_executor.steering_reader) == [
                SteeringEntry("use red", "applied"), claimed,
            ]
            self._accept_steering(flask_app, old_id, unread.instruction, unread.steering_id)
            assert json.loads(next(old).split("data: ", 1)[1]) == applied
            if exit_kind == "superseded":
                replacement = resource.conversation_service.save_user_question(
                    conversation_id=handshake["conversation_id"], question="replacement",
                    decoded_token={"sub": "u"}, index=0,
                )
                assert replacement["retired_steering_ids"] == [old_id]
            else:
                with pg_engine.begin() as conn:
                    ReconciliationRepository(conn).mark_message_failed(old_id, error="lost producer")
            restored = tail(old_id, "u").json
            assert restored["status"] == ("superseded" if exit_kind == "superseded" else "failed")
            assert not restored.get("steering_pending")
            assert restored["steering_outcomes"] == [applied, claimed.not_applied_event(), unread.not_applied_event()]
            assert tail(old_id, "someone-else").status_code == 404
            with flask_app.test_request_context(
                "/api/get_single_conversation", query_string={"id": handshake["conversation_id"]},
            ):
                request.decoded_token = {"sub": "u"}
                reopened = GetSingleConversation().get().json
            assert [item["outcome"] for item in reopened["unapplied_steering"]] == [
                claimed.not_applied_event(), unread.not_applied_event(),
            ]
            if exit_kind == "superseded":
                with pg_engine.connect() as conn:
                    assert MessageEventsRepository(conn).read_after(old_id) == []
            old.close()

    def _run_paused(self, resource, pending_calls):
        """Drive complete_stream into its paused branch with the given pending
        tool calls, mocking out the WAL row and continuation save."""
        agent = MagicMock()
        agent.gen.return_value = iter(
            [{"type": "tool_calls_pending", "data": {"pending_tool_calls": pending_calls}}]
        )
        agent._pending_continuation = {
            "messages": [],
            "pending_tool_calls": pending_calls,
            "tools_dict": {},
        }
        # Make the WAL reservation no-op so we stay off the journal/DB.
        resource.conversation_service = MagicMock()
        resource.conversation_service.save_user_question.side_effect = Exception("skip")
        list(
            resource.complete_stream(
                question="Do the test",
                agent=agent,
                conversation_id="conv-1",
                user_api_key=None,
                decoded_token={"sub": "user123"},
                should_persist=True,
            )
        )

    def test_paused_turn_notifies_through_notify_paused_turn(
        self, mock_mongo_db, flask_app
    ):
        """A saved pause hands its calls to ``notify_paused_turn``, which
        tells the person (approval event, toast or push, unread mark); a
        client tool pause is filtered there."""
        from docsgpt.api.answer.routes import base as base_mod

        calls = [
            {
                "call_id": "a1",
                "name": "delete_thing",
                "tool_name": "api_tool",
                "action_name": "delete_thing",
                "pause_type": "awaiting_approval",
            },
            {
                "call_id": "q1",
                "name": "ask_user",
                "tool_name": "ask_user",
                "action_name": "ask_user",
                "pause_type": "awaiting_answer",
            },
        ]
        with flask_app.app_context(), patch.object(
            base_mod, "notify_paused_turn"
        ) as notified, patch.object(
            base_mod, "publish_user_event"
        ) as published, patch.object(
            base_mod, "ContinuationService", MagicMock
        ):
            self._run_paused(base_mod.BaseAnswerResource(), calls)
        notified.assert_called_once()
        kwargs = notified.call_args.kwargs
        assert kwargs["user_id"] == "user123"
        assert kwargs["conversation_id"] == "conv-1"
        assert kwargs["pending_tool_calls"] == calls
        assert kwargs["outside_caller"] is False
        # The approval event goes out from notify_paused_turn, not from here.
        published.assert_not_called()

    def test_paused_turn_is_not_notified_when_the_state_was_not_saved(
        self, mock_mongo_db, flask_app
    ):
        from docsgpt.api.answer.routes import base as base_mod

        failing = MagicMock()
        failing.return_value.save_state.side_effect = RuntimeError("PG outage")
        with flask_app.app_context(), patch.object(
            base_mod, "notify_paused_turn"
        ) as notified, patch.object(base_mod, "ContinuationService", failing):
            self._run_paused(
                base_mod.BaseAnswerResource(),
                [{"call_id": "a1", "name": "x", "tool_name": "t", "pause_type": "awaiting_approval"}],
            )
        notified.assert_not_called()


@pytest.mark.unit
class TestProcessResponseStream:
    pass

    def test_processes_complete_stream(self, mock_mongo_db, flask_app):
        import json

        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()

            conv_id = str(uuid.uuid4())
            stream = [
                f'data: {json.dumps({"type": "answer", "answer": "Hello "})}\n\n',
                f'data: {json.dumps({"type": "answer", "answer": "world"})}\n\n',
                f'data: {json.dumps({"type": "source", "source": [{"title": "doc1"}]})}\n\n',
                f'data: {json.dumps({"type": "id", "id": conv_id})}\n\n',
                f'data: {json.dumps({"type": "end"})}\n\n',
            ]

            result = resource.process_response_stream(iter(stream))

            assert result["conversation_id"] == conv_id
            assert result["answer"] == "Hello world"
            assert result["sources"] == [{"title": "doc1"}]
            assert result["error"] is None

    def test_handles_stream_error(self, mock_mongo_db, flask_app):
        import json

        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()

            stream = [
                f'data: {json.dumps({"type": "error", "error": "Test error"})}\n\n',
            ]

            result = resource.process_response_stream(iter(stream))

            assert result["conversation_id"] is None
            assert result["error"] == "Test error"

    def test_handles_malformed_stream_data(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()

            stream = [
                "data: invalid json\n\n",
                'data: {"type": "end"}\n\n',
            ]

            result = resource.process_response_stream(iter(stream))

            assert result is not None


@pytest.mark.unit
class TestErrorStreamGenerate:
    pass

    def test_generates_error_stream(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()

            error_stream = list(resource.error_stream_generate("Test error message"))

            assert len(error_stream) == 1
            assert '"type": "error"' in error_stream[0]
            assert '"error": "Test error message"' in error_stream[0]


# ---------------------------------------------------------------------------
# Real-PG tests for check_usage against seeded agents + token usage
# ---------------------------------------------------------------------------


@contextmanager
def _patch_base_db(conn):
    @contextmanager
    def _yield():
        yield conn

    with patch(
        "docsgpt.api.answer.routes.base.db_readonly", _yield
    ), patch(
        "docsgpt.api.answer.routes.base.db_session", _yield
    ):
        yield


@pytest.mark.unit
class TestCheckUsagePgConn:
    def test_invalid_api_key_returns_401(self, pg_conn, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with _patch_base_db(pg_conn), flask_app.app_context():
            resource = BaseAnswerResource()
            result = resource.check_usage({"user_api_key": "does-not-exist"})
        assert result is not None
        assert result.status_code == 401

    def test_no_limits_returns_none(self, pg_conn, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource
        from docsgpt.storage.db.repositories.agents import AgentsRepository

        AgentsRepository(pg_conn).create(
            "owner", "a", "published", key="k1",
            limited_token_mode=False, limited_request_mode=False,
        )
        with _patch_base_db(pg_conn), flask_app.app_context():
            resource = BaseAnswerResource()
            result = resource.check_usage({"user_api_key": "k1"})
        assert result is None

    def test_within_limit_returns_none(self, pg_conn, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource
        from docsgpt.storage.db.repositories.agents import AgentsRepository

        AgentsRepository(pg_conn).create(
            "owner", "a", "published", key="k2",
            limited_token_mode=True, token_limit=10000,
        )
        with _patch_base_db(pg_conn), flask_app.app_context():
            resource = BaseAnswerResource()
            result = resource.check_usage({"user_api_key": "k2"})
        assert result is None

    def test_token_limit_exceeded_returns_429(self, pg_conn, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource
        from docsgpt.storage.db.repositories.agents import AgentsRepository
        from docsgpt.storage.db.repositories.token_usage import (
            TokenUsageRepository,
        )

        AgentsRepository(pg_conn).create(
            "owner", "a", "published", key="k3",
            limited_token_mode=True, token_limit=100,
        )
        # Seed token usage exceeding the limit
        TokenUsageRepository(pg_conn).insert(
            api_key="k3", prompt_tokens=500, generated_tokens=0,
        )

        with _patch_base_db(pg_conn), flask_app.app_context():
            resource = BaseAnswerResource()
            result = resource.check_usage({"user_api_key": "k3"})
        assert result is not None
        assert result.status_code == 429

    def test_request_limit_exceeded_returns_429(self, pg_conn, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource
        from docsgpt.storage.db.repositories.agents import AgentsRepository
        from docsgpt.storage.db.repositories.token_usage import (
            TokenUsageRepository,
        )

        AgentsRepository(pg_conn).create(
            "owner", "a", "published", key="k4",
            limited_request_mode=True, request_limit=1,
        )
        # Two request entries exceed limit=1
        TokenUsageRepository(pg_conn).insert(api_key="k4", prompt_tokens=10, generated_tokens=10)
        TokenUsageRepository(pg_conn).insert(api_key="k4", prompt_tokens=10, generated_tokens=10)

        with _patch_base_db(pg_conn), flask_app.app_context():
            resource = BaseAnswerResource()
            result = resource.check_usage({"user_api_key": "k4"})
        assert result is not None
        assert result.status_code == 429

    def test_string_True_limited_token_mode_parsed(self, pg_conn, flask_app):
        """Legacy Mongo sometimes stored ``limited_token_mode`` as the
        string 'True'; verify the parse branch."""
        from docsgpt.api.answer.routes.base import BaseAnswerResource
        from docsgpt.storage.db.repositories.agents import AgentsRepository

        # Store bool=False in DB (limited_token_mode default). Test uses
        # string 'True' by mutating the row directly.
        from sqlalchemy import text
        AgentsRepository(pg_conn).create(
            "owner", "a", "published", key="k5",
        )
        pg_conn.execute(
            text(
                "UPDATE agents SET limited_token_mode = :v WHERE key = :k"
            ),
            {"v": True, "k": "k5"},
        )
        with _patch_base_db(pg_conn), flask_app.app_context():
            resource = BaseAnswerResource()
            result = resource.check_usage({"user_api_key": "k5"})
        # With default limit and no token usage, should pass
        assert result is None


@pytest.mark.unit
class TestHonestStreamErrors:
    """A failed turn tells the user what happened, and stores only that."""

    def _run(self, flask_app, error, persist=False):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            resource.conversation_service = MagicMock()
            resource.conversation_service.save_user_question.return_value = {
                "conversation_id": "c1",
                "message_id": "m1",
            }
            agent = MagicMock()
            agent.gen.side_effect = error
            stream = list(
                resource.complete_stream(
                    question="Test?",
                    agent=agent,
                    conversation_id=None,
                    user_api_key=None,
                    decoded_token={"sub": "user123"},
                    should_persist=persist,
                )
            )
        errors = [json.loads(s.split("data: ", 1)[1]) for s in stream if '"type": "error"' in s]
        return resource, errors

    def test_an_overflow_streams_a_coded_curated_error(self, mock_mongo_db, flask_app):
        from docsgpt.agents.context_overflow import ContextOverflowError

        error = ContextOverflowError("raw", needed_tokens=300_000, available_tokens=200_000, stage="dispatch")
        _, errors = self._run(flask_app, error)

        assert errors[-1]["code"] == "context_length_exceeded"
        assert "300,000" in errors[-1]["error"]
        assert "Please try again later" not in errors[-1]["error"]
        assert errors[-1]["params"] == {"needed_tokens": 300_000, "available_tokens": 200_000}

    def test_the_failed_row_stores_the_curated_text(self, mock_mongo_db, flask_app):
        from docsgpt.agents.context_overflow import ContextOverflowError

        error = ContextOverflowError("raw", needed_tokens=300_000, available_tokens=200_000, stage="dispatch")
        resource, errors = self._run(flask_app, error, persist=True)

        kwargs = resource.conversation_service.finalize_message.call_args.kwargs
        assert kwargs["status"] == "failed"
        assert kwargs["metadata"]["error"] == errors[-1]["error"]
        assert kwargs["metadata"]["error_code"] == "context_length_exceeded"
        assert kwargs["metadata"]["error_params"] == {"needed_tokens": 300_000, "available_tokens": 200_000}

    def test_a_raw_provider_error_never_reaches_the_row(self, mock_mongo_db, flask_app):
        payload = "data:application/pdf;base64," + "QUJD" * 50_000
        resource, errors = self._run(flask_app, RuntimeError(f"422 Input should be a valid string {payload}"), True)

        kwargs = resource.conversation_service.finalize_message.call_args.kwargs
        assert "QUJDQUJD" not in kwargs["metadata"]["error"]
        assert kwargs["metadata"]["error_code"] == "server_error"
        assert errors[-1]["code"] == "server_error"

    def test_a_raw_provider_error_never_reaches_the_logs(self, mock_mongo_db, flask_app, caplog):
        import logging

        payload = "data:application/pdf;base64," + "QUJD" * 50_000
        with caplog.at_level(logging.DEBUG, logger="docsgpt.api.answer.routes.base"):
            self._run(flask_app, RuntimeError(f"422 Input should be a valid string {payload}"), True)

        records = [r for r in caplog.records if r.name == "docsgpt.api.answer.routes.base"]
        assert records
        for record in records:
            assert "QUJDQUJD" not in record.getMessage()
            assert record.exc_info is None or "QUJDQUJD" not in str(record.exc_info[1])

    def test_a_rejected_image_names_the_turns_native_images(self, mock_mongo_db, flask_app):
        from types import SimpleNamespace

        from docsgpt.agents.attachment_budget import AttachmentPlan
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        def _planned(name, mime, native):
            return SimpleNamespace(filename=name, mime_type=mime, native=native)

        with flask_app.app_context():
            resource = BaseAnswerResource()
            agent = MagicMock()
            agent.is_v1 = False
            agent.attachment_plan = MagicMock(spec=AttachmentPlan)
            agent.attachment_plan.files = [
                _planned("good.png", "image/png", True),
                _planned("notes.txt", "text/plain", False),
                _planned("odd.jpg", "image/jpeg", True),
                _planned("later.png", "image/png", False),
            ]
            agent.gen.side_effect = RuntimeError(
                "Error code: 400 - {'error': {'code': 'image_parse_error', 'message': 'You uploaded an unsupported image.'}}"
            )
            stream = list(
                resource.complete_stream(
                    question="Test?",
                    agent=agent,
                    conversation_id=None,
                    user_api_key=None,
                    decoded_token={"sub": "user123"},
                    should_persist=False,
                )
            )
        error = [json.loads(s.split("data: ", 1)[1]) for s in stream if '"type": "error"' in s][-1]
        assert error["code"] == "image_unreadable"
        assert error["params"] == {"files": ["good.png", "odd.jpg"]}

    def test_a_v1_turn_gets_the_api_wording(self, mock_mongo_db, flask_app):
        from docsgpt.agents.context_overflow import ContextOverflowError
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            agent = MagicMock()
            agent.is_v1 = True
            agent.gen.side_effect = ContextOverflowError(
                "raw", needed_tokens=300_000, available_tokens=200_000, stage="dispatch"
            )
            stream = list(
                resource.complete_stream(
                    question="Test?",
                    agent=agent,
                    conversation_id=None,
                    user_api_key=None,
                    decoded_token={"sub": "user123"},
                    should_persist=False,
                )
            )
        error = [json.loads(s.split("data: ", 1)[1]) for s in stream if '"type": "error"' in s][-1]
        assert error["code"] == "context_length_exceeded"
        assert "Add to Knowledge" not in error["error"]


@pytest.mark.unit
class TestCuratedStreamErrorCode:
    def test_a_user_facing_error_keeps_its_code_and_params(self, mock_mongo_db, flask_app):
        import json as _json

        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            mock_agent = MagicMock()
            mock_agent.gen.return_value = iter(
                [
                    {
                        "type": "error",
                        "user_facing": True,
                        "error": "Too big for the model.",
                        "code": "context_length_exceeded",
                        "params": {"needed_tokens": 2, "available_tokens": 1},
                    }
                ]
            )
            stream = list(
                resource.complete_stream(
                    question="Test?",
                    agent=mock_agent,
                    conversation_id=None,
                    user_api_key=None,
                    decoded_token={"sub": "user123"},
                    should_persist=False,
                )
            )

        chunk = [s for s in stream if '"type": "error"' in s][0]
        event = _json.loads(chunk.split("data: ", 1)[1].strip())
        assert event["code"] == "context_length_exceeded"
        assert event["params"] == {"needed_tokens": 2, "available_tokens": 1}


@pytest.mark.unit
class TestClientDisconnect:
    def test_the_agent_loop_stops_once_the_client_is_gone(self, mock_mongo_db, flask_app):
        import threading

        from docsgpt.api.answer.routes.base import BaseAnswerResource

        gone = threading.Event()
        produced = []

        def _gen(*args, **kwargs):
            for i in range(50):
                produced.append(i)
                if i == 3:
                    gone.set()
                yield {"answer": f"chunk{i} "}

        with flask_app.app_context():
            resource = BaseAnswerResource()
            agent = MagicMock()
            agent.client_disconnected = gone
            agent.gen.side_effect = _gen
            list(
                resource.complete_stream(
                    question="Test?",
                    agent=agent,
                    conversation_id=None,
                    user_api_key=None,
                    decoded_token={"sub": "user123"},
                    should_persist=False,
                )
            )
        assert len(produced) < 10


@pytest.mark.unit
class TestAnsweredByMetadata:
    """A turn a fallback model answered records which models answered it."""

    PRIMARY = {"model": "gpt-6.1-sol", "provider": "azure_openai", "fallback": False}
    FALLBACK = {"model": "kimi-k3", "provider": "openai_compatible", "fallback": True, "reason": "InternalServerError/500"}

    def _run(self, flask_app, answered):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        agent = MagicMock()
        agent.llm.answered_by = []

        def _gen(*_args, **_kwargs):
            for entry in answered:
                agent.llm.answered_by.append(entry)
                yield {"answer": f"from {entry['model']} "}

        agent.gen.side_effect = _gen
        with flask_app.app_context():
            resource = BaseAnswerResource()
            resource.conversation_service = MagicMock()
            resource.conversation_service.save_user_question.return_value = {
                "conversation_id": "c1",
                "message_id": "m1",
            }
            list(
                resource.complete_stream(
                    question="Test?",
                    agent=agent,
                    conversation_id=None,
                    user_api_key=None,
                    decoded_token={"sub": "user123"},
                    should_persist=True,
                )
            )
        return resource.conversation_service.finalize_message.call_args.kwargs

    def test_a_fallback_answer_is_recorded_on_the_message(self, mock_mongo_db, flask_app):
        kwargs = self._run(flask_app, [self.PRIMARY, self.FALLBACK])

        assert kwargs["metadata"]["answered_by"] == [self.PRIMARY, self.FALLBACK]

    def test_a_primary_only_answer_adds_nothing(self, mock_mongo_db, flask_app):
        kwargs = self._run(flask_app, [self.PRIMARY])

        assert "answered_by" not in (kwargs.get("metadata") or {})

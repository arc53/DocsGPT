"""Unit tests for docsgpt/api/answer/routes/base.py — BaseAnswerResource.

Additional coverage beyond tests/api/answer/routes/test_base.py:
  - _prepare_tool_calls_for_logging: truncation, non-dict items
  - complete_stream: tool_calls, thoughts, structured output, metadata,
    saved sources, GeneratorExit handling, compression metadata
  - process_response_stream: structured answer, incomplete stream
  - error_stream_generate: format
  - check_usage: string boolean parsing ("True" strings)
"""

import json
import uuid
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

from docsgpt.error import GENERIC_ERROR_MESSAGE


@pytest.mark.unit
class TestPrepareToolCallsForLogging:
    pass

    def test_empty_list(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            assert resource._prepare_tool_calls_for_logging([]) == []

    def test_none_returns_empty(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            assert resource._prepare_tool_calls_for_logging(None) == []

    def test_truncates_long_result(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            tool_calls = [{"result": "x" * 20000}]
            prepared = resource._prepare_tool_calls_for_logging(tool_calls, max_chars=100)
            assert len(prepared[0]["result"]) == 100

    def test_truncates_result_full(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            tool_calls = [{"result_full": "y" * 20000}]
            prepared = resource._prepare_tool_calls_for_logging(tool_calls, max_chars=50)
            assert len(prepared[0]["result_full"]) == 50

    def test_non_dict_items_wrapped(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            tool_calls = ["string_item", 42]
            prepared = resource._prepare_tool_calls_for_logging(tool_calls)
            assert prepared[0] == {"result": "string_item"}
            assert prepared[1] == {"result": "42"}

    def test_preserves_short_results(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            tool_calls = [{"tool_name": "search", "result": "short text"}]
            prepared = resource._prepare_tool_calls_for_logging(tool_calls)
            assert prepared[0]["result"] == "short text"
            assert prepared[0]["tool_name"] == "search"

    def test_never_logs_an_mcp_app_views_result(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            ui = {"resource_uri": "ui://app/view.html", "tool_id": "t1", "result": {"structuredContent": {"k": 1}}}
            tool_calls = [{"tool_name": "mcp_tool", "ui": ui}]
            prepared = BaseAnswerResource()._prepare_tool_calls_for_logging(tool_calls)
            assert prepared[0]["ui"] == {"resource_uri": "ui://app/view.html", "tool_id": "t1"}
            assert "result" in tool_calls[0]["ui"]


@pytest.mark.unit
class TestCompleteStreamToolCalls:
    pass

    def test_streams_tool_calls(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            mock_agent = MagicMock()
            mock_agent.gen.return_value = iter(
                [
                    {"answer": "Using tool..."},
                    {"tool_calls": [{"name": "search", "result": "found"}]},
                ]
            )

            stream = list(
                resource.complete_stream(
                    question="Search for X",
                    agent=mock_agent,
                    conversation_id=None,
                    user_api_key=None,
                    decoded_token={"sub": "u"},
                    should_persist=False,
                )
            )
            tool_chunks = [s for s in stream if '"type": "tool_calls"' in s]
            assert len(tool_chunks) == 1

    def test_streams_thought_events(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            mock_agent = MagicMock()
            mock_agent.gen.return_value = iter(
                [
                    {"thought": "Let me think..."},
                    {"answer": "Here is the answer"},
                ]
            )

            stream = list(
                resource.complete_stream(
                    question="Q",
                    agent=mock_agent,
                    conversation_id=None,
                    user_api_key=None,
                    decoded_token={"sub": "u"},
                    should_persist=False,
                )
            )
            thought_chunks = [s for s in stream if '"type": "thought"' in s]
            assert len(thought_chunks) == 1
            assert "Let me think" in thought_chunks[0]


@pytest.mark.unit
class TestCompleteStreamStructuredOutput:
    pass

    def test_streams_structured_answer(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            mock_agent = MagicMock()
            mock_agent.gen.return_value = iter(
                [
                    {
                        "answer": '{"key": "value"}',
                        "structured": True,
                        "schema": {"type": "object"},
                    },
                ]
            )

            stream = list(
                resource.complete_stream(
                    question="Q",
                    agent=mock_agent,
                    conversation_id=None,
                    user_api_key=None,
                    decoded_token={"sub": "u"},
                    should_persist=False,
                )
            )
            structured_chunks = [
                s for s in stream if '"type": "structured_answer"' in s
            ]
            assert len(structured_chunks) == 1

    @staticmethod
    def _stream(flask_app, events, prior=None):
        """Run ``events`` through the stream: what it sent, and what the non-streaming API makes of it."""
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            agent = MagicMock()
            agent.gen.return_value = iter(events)
            agent.gen_continuation.return_value = iter(events)
            continuation = {
                "messages": [], "tools_dict": {}, "pending_tool_calls": [], "tool_actions": [],
                "reserved_message_id": "msg1", "prior_turn": {"response": prior},
            } if prior is not None else None
            with patch.object(resource, "_persist_turn_log") as saved:
                stream = list(
                    resource.complete_stream(
                        question="Q", agent=agent, conversation_id=None, user_api_key=None,
                        decoded_token={"sub": "u"}, should_persist=False, _continuation=continuation,
                    )
                )
            sent = [
                json.loads(line[len("data: "):]) for chunk in stream for line in chunk.splitlines()
                if line.startswith("data: ")
            ]
            return sent, resource.process_response_stream(iter(stream)), saved.call_args.kwargs if saved.call_args else {}

    @pytest.mark.parametrize(
        "parts",
        [
            [("Intro", False), ("\n\n", False), ("{", True), ("}", True)],
            [("{", True), ("}", True), ("\n\n", False), ("Outro", False)],
            [("{}", True), ("\n\n", False), ("[]", True)],
            [("Intro", False), ("", True), ("{}", True), ("\n\n", False), ("Outro", False), ("[]", True)],
        ],
    )
    def test_structured_text_among_other_text_is_sent_once(self, mock_mongo_db, flask_app, parts):
        """A client appends every event's text, so the whole answer must not follow what it already has."""
        whole = "".join(text for text, _ in parts)
        events = [
            {"answer": text, **({"structured": True, "schema": {"type": "object"}} if marked else {})}
            for text, marked in parts
        ]

        sent, result, saved = self._stream(flask_app, events)

        assert not [e for e in sent if e["type"] == "error"]
        assert "".join(e["answer"] for e in sent if e["type"] in ("answer", "structured_answer")) == whole
        assert result["answer"] == saved["response"] == whole
        # Mixed with other text, the answer is no JSON that follows the schema.
        assert "extra" not in result and not saved.get("extra")

    @pytest.mark.parametrize("events_before", [[], [{"answer": ""}]])
    def test_a_structured_answer_alone_still_arrives_whole(self, mock_mongo_db, flask_app, events_before):
        schema = {"type": "object"}
        events = [{"answer": part, "structured": True, "schema": schema} for part in ("{", "}")]

        sent, result, _saved = self._stream(flask_app, [*events_before, *events])

        assert [e for e in sent if e["type"] == "structured_answer"] == [
            {"type": "structured_answer", "answer": "{}", "structured": True, "schema": schema}
        ]
        assert result["answer"] == "{}" and result["extra"] == {"structured": True, "schema": schema}

    @pytest.mark.parametrize(
        "ending",
        [
            {"type": "error", "error": "node broke", "user_facing": True},
            {"type": "tool_calls_pending", "data": {"pending_tool_calls": [{"call_id": "c1"}]}},
        ],
    )
    def test_structured_text_cut_by_an_error_or_a_pause_is_sent_as_text(self, mock_mongo_db, flask_app, ending):
        """Only a complete answer is a document that follows the schema."""
        sent, result, saved = self._stream(
            flask_app, [{"answer": '{"a":', "structured": True, "schema": {"type": "object"}}, ending]
        )

        assert [e for e in sent if "answer" in e] == [{"type": "answer", "answer": '{"a":'}]
        assert "structured" not in (result.get("extra") or {})
        if ending["type"] == "error":
            assert result["error"] == "node broke"
            assert saved["response"] == '{"a":' and not saved["extra"]
        else:
            assert result["answer"] == '{"a":'
            assert result["extra"]["pending_tool_calls"] == [{"call_id": "c1"}]

    def _saved_stream(self, flask_app, events, *, close_at=None, close_after=None):
        """Run ``events`` as a stored turn: its frames, its journal and the text it saved.

        ``events`` may hold an exception, raised there. ``close_at`` closes the stream at that event's frame,
        ``close_after`` at the frame with that number.
        """
        from docsgpt.api.answer.routes import base as base_mod

        journal, sent = [], []

        def _gen(**_kwargs):
            for event in events:
                if isinstance(event, BaseException):
                    raise event
                yield event

        writer = MagicMock(lost=False)
        writer.record.side_effect = lambda _seq, _kind, payload: journal.append(payload)
        with flask_app.app_context(), patch.object(
            base_mod, "BatchedJournalWriter", return_value=writer
        ), patch.object(
            base_mod, "record_event", side_effect=lambda _id, _seq, _kind, payload: journal.append(payload)
        ), patch.object(base_mod, "stop_requested", return_value=False):
            resource = base_mod.BaseAnswerResource()
            service = resource.conversation_service = MagicMock()
            service.save_user_question.return_value = {"conversation_id": "conv1", "message_id": "msg1"}
            service.finalize_message.return_value = base_mod.MessageUpdateOutcome.UPDATED
            agent = MagicMock(tool_calls=[], _pending_continuation=None)
            agent.gen.side_effect = _gen
            stream = resource.complete_stream(
                question="Q", agent=agent, conversation_id="conv1", user_api_key=None,
                decoded_token={"sub": "u"}, should_persist=True, request_id="r1",
            )
            for frame in stream:
                sent += [json.loads(line[6:]) for line in frame.splitlines() if line.startswith("data: ")]
                if (close_at and sent[-1]["type"] == close_at) or len(sent) == close_after:
                    stream.close()
                    break
        saves = service.finalize_message.call_args_list
        self.saved_metadata = saves[-1].kwargs.get("metadata") if saves else None
        return sent, journal, saves[-1].args[1] if saves else None

    @staticmethod
    def _text_before(events, *kinds):
        """The answer text a reader has when the first event of ``kinds`` arrives (it must arrive)."""
        stop = next(i for i, event in enumerate(events) if event["type"] in kinds)
        return "".join(e["answer"] for e in events[:stop] if e["type"] in ("answer", "structured_answer"))

    @pytest.mark.parametrize(
        "failure",
        [{"type": "error", "error": "node broke", "user_facing": True}, RuntimeError("provider down")],
        ids=["yielded", "raised"],
    )
    def test_held_structured_text_comes_before_the_error(self, mock_mongo_db, flask_app, failure):
        """A client, live or reconnected, stops reading at the first error."""
        parts = [{"answer": part, "structured": True, "schema": {"type": "object"}} for part in ('{"a":', " 1")]

        sent, journal, saved = self._saved_stream(flask_app, [*parts, failure])

        assert self._text_before(sent, "error") == self._text_before(journal, "error") == saved == '{"a": 1'
        assert [e["type"] for e in sent if "answer" in e] == ["answer"]
        assert journal == sent

    def test_text_after_an_error_is_not_held(self, mock_mongo_db, flask_app):
        event = {"answer": "{}", "structured": True, "schema": None}
        error = {"type": "error", "error": "node broke", "user_facing": True}

        sent, _journal, saved = self._saved_stream(flask_app, [event, error, event, {"thought": "x"}])

        assert [e["type"] for e in sent[1:5]] == ["answer", "error", "answer", "thought"]
        assert saved == "{}{}"

    def test_a_guardrail_does_not_send_the_held_text(self, mock_mongo_db, flask_app):
        sent, journal, saved = self._saved_stream(flask_app, [
            {"answer": "SECRET", "structured": True, "schema": None},
            {"type": "error", "error": "Blocked.", "user_facing": True, "guardrail": {"rule": "r"}},
        ])

        assert "SECRET" not in json.dumps([sent, journal, saved])
        assert [e["type"] for e in sent if e["type"] in ("answer", "guardrail", "error")] == ["guardrail", "error"]

    def test_a_stop_sends_and_journals_the_held_text_before_the_end(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import StreamStopped

        sent, journal, saved = self._saved_stream(
            flask_app, [{"answer": '{"a":', "structured": True, "schema": None}, StreamStopped()]
        )

        assert self._text_before(sent, "end") == self._text_before(journal, "end") == saved == '{"a":'
        assert journal == sent

    def test_a_client_that_leaves_finds_the_held_text_in_the_journal(self, mock_mongo_db, flask_app):
        sent, journal, saved = self._saved_stream(
            flask_app,
            [{"answer": '{"a":', "structured": True, "schema": None}, {"thought": "x"}, {"thought": "y"}],
            close_at="thought",
        )

        assert not [e for e in sent if "answer" in e]
        assert self._text_before(journal, "end") == saved == '{"a":'

    @pytest.mark.parametrize("close_at", ["structured_answer", "end"])
    def test_a_client_that_leaves_after_the_whole_answer_gets_it_once(self, mock_mongo_db, flask_app, close_at):
        _sent, journal, saved = self._saved_stream(
            flask_app, [{"answer": "{}", "structured": True, "schema": None}], close_at=close_at
        )

        assert self._text_before(journal, "end") == saved == "{}"
        assert [e["type"] for e in journal if "answer" in e] == ["structured_answer"]

    @pytest.mark.parametrize("cut_by", [
        [{"answer": " plain"}, {"answer": " text"}],
        [{"type": "error", "error": "node broke", "user_facing": True}],
        [RuntimeError("provider down")],
        [{"type": "tool_call", "data": {"call_id": "c1", "status": "awaiting_approval"}},
         {"type": "tool_calls_pending", "data": {"pending_tool_calls": [{"call_id": "c1"}]}}],
        [{"type": "tool_calls_pending", "data": {"pending_tool_calls": [{"call_id": "c1"}]}}],
        [],
    ], ids=["text", "yielded_error", "raised_error", "approval", "pause", "whole"])
    def test_wherever_a_client_leaves_the_journal_has_the_saved_answer(self, mock_mongo_db, flask_app, cut_by):
        """A reconnect replays the journal, a reload shows the saved message: neither may have more than the other."""
        events = [{"answer": '{"a":', "structured": True, "schema": None}, *cut_by]
        whole, _journal, _saved = self._saved_stream(flask_app, events)
        first = next(i for i, event in enumerate(whole, 1) if "answer" in event)

        for close_after in range(first, len(whole) + 1):
            sent, journal, saved = self._saved_stream(flask_app, events, close_after=close_after)

            assert sent == whole[:close_after] == journal[:close_after]
            assert journal[-1]["type"] in ("end", "error")
            assert "".join(e["answer"] for e in journal if "answer" in e) == saved
            # What the held text was released for is in the journal with it.
            assert "error" not in [e["type"] for e in whole] or "error" in [e["type"] for e in journal]

    def test_a_client_that_leaves_at_the_error_leaves_it_on_the_message(self, mock_mongo_db, flask_app):
        """A turn read as failed later (a share link's visit) is told by the saved error."""
        for close_at in ("answer", "error"):
            self._saved_stream(flask_app, [
                {"answer": "{", "structured": True, "schema": None},
                {"type": "error", "error": "node broke", "user_facing": True},
            ], close_at=close_at)
            assert self.saved_metadata["error"] == "node broke"

    def test_a_client_that_leaves_at_a_guardrail_finds_its_error_in_the_journal(self, mock_mongo_db, flask_app):
        _sent, journal, saved = self._saved_stream(flask_app, [
            {"answer": "SECRET", "structured": True, "schema": None},
            {"type": "error", "error": "Blocked.", "user_facing": True, "guardrail": {"rule": "r"}},
        ], close_at="guardrail")

        assert [e["type"] for e in journal[1:]] == ["guardrail", "error", "end"]
        assert saved == "Blocked." and "SECRET" not in json.dumps(journal)

    @pytest.mark.parametrize("status", ["awaiting_approval", "awaiting_answer", "requires_client_execution"])
    def test_held_text_comes_before_the_call_the_turn_waits_on(self, mock_mongo_db, flask_app, status):
        sent, journal, _saved = self._saved_stream(flask_app, [
            {"answer": '{"a":', "structured": True, "schema": None},
            {"type": "tool_call", "data": {"call_id": "c1", "status": status}},
            {"type": "tool_calls_pending", "data": {"pending_tool_calls": [{"call_id": "c1"}]}},
        ])

        assert self._text_before(sent, "tool_call") == self._text_before(journal, "tool_call") == '{"a":'
        assert self._text_before(sent, "tool_calls_pending") == '{"a":'

    def test_a_structured_answer_after_a_pause_does_not_repeat_the_text_before_it(self, mock_mongo_db, flask_app):
        sent, _result, saved = self._stream(
            flask_app, [{"answer": "{}", "structured": True, "schema": None}], prior="Checking. "
        )

        assert "".join(e["answer"] for e in sent if e["type"] in ("answer", "structured_answer")) == "{}"
        assert saved["response"] == "Checking. {}"


@pytest.mark.unit
class TestCompleteStreamMetadata:
    pass

    def test_metadata_collected(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            mock_agent = MagicMock()
            mock_agent.gen.return_value = iter(
                [
                    {"metadata": {"search_query": "test"}},
                    {"answer": "result"},
                ]
            )

            stream = list(
                resource.complete_stream(
                    question="Q",
                    agent=mock_agent,
                    conversation_id=None,
                    user_api_key=None,
                    decoded_token={"sub": "u"},
                    should_persist=False,
                )
            )
            # Should not crash, metadata handled silently
            answer_chunks = [s for s in stream if '"type": "answer"' in s]
            assert len(answer_chunks) == 1


@pytest.mark.unit
class TestCompleteStreamSavedSources:
    """The stored turn keeps the sources the stream sent (an ``isNoneDoc`` request once stored them as ``"None"``)."""

    @staticmethod
    def _resource():
        from docsgpt.api.answer.routes.base import BaseAnswerResource
        from docsgpt.storage.db.repositories.conversations import MessageUpdateOutcome

        resource = BaseAnswerResource()
        resource.conversation_service = MagicMock()
        resource.conversation_service.finalize_message.return_value = MessageUpdateOutcome.UPDATED
        resource.conversation_service.save_user_question.return_value = {
            "conversation_id": "conv1",
            "message_id": "msg1",
            "request_id": "req1",
        }
        return resource

    @staticmethod
    def _agent():
        agent = MagicMock()
        agent.gen.return_value = iter(
            [
                {"answer": "answer"},
                {"sources": [{"text": "doc", "source": "docs/guide.md", "url": "https://example.com/guide"}]},
            ]
        )
        agent.compression_metadata = None
        agent.compression_saved = False
        agent.tool_calls = []
        return agent

    def test_a_finished_turn_saves_each_sources_own_source(self, mock_mongo_db, flask_app):
        with flask_app.app_context():
            resource = self._resource()
            stream = list(
                resource.complete_stream(
                    question="Q",
                    agent=self._agent(),
                    conversation_id="conv1",
                    user_api_key=None,
                    decoded_token={"sub": "u"},
                    should_persist=True,
                    model_id="gpt-4",
                )
            )
        assert any('"type": "end"' in chunk for chunk in stream)
        [call] = resource.conversation_service.finalize_message.call_args_list
        assert call.kwargs["sources"] == [
            {"text": "doc", "source": "docs/guide.md", "url": "https://example.com/guide"}
        ]

    def test_a_stopped_turn_saves_each_sources_own_source(self, mock_mongo_db, flask_app):
        with flask_app.app_context():
            resource = self._resource()
            gen = resource.complete_stream(
                question="Q",
                agent=self._agent(),
                conversation_id="conv1",
                user_api_key=None,
                decoded_token={"sub": "u"},
                should_persist=True,
                model_id="gpt-4",
            )
            next(gen)  # message_id frame
            next(gen)  # answer frame
            next(gen)  # source frame
            gen.close()
        [call] = resource.conversation_service.finalize_message.call_args_list
        assert call.kwargs["sources"] == [
            {"text": "doc", "source": "docs/guide.md", "url": "https://example.com/guide"}
        ]


@pytest.mark.unit
class TestCompleteStreamErrorType:
    pass

    def test_error_type_event_sanitized(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            mock_agent = MagicMock()
            mock_agent.gen.return_value = iter(
                [
                    {"type": "error", "error": "API key invalid: sk-xxx"},
                ]
            )

            stream = list(
                resource.complete_stream(
                    question="Q",
                    agent=mock_agent,
                    conversation_id=None,
                    user_api_key=None,
                    decoded_token={"sub": "u"},
                    should_persist=False,
                )
            )
            error_chunks = [s for s in stream if '"type": "error"' in s]
            assert len(error_chunks) == 1

    def test_non_error_type_event_passed_through(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            mock_agent = MagicMock()
            mock_agent.gen.return_value = iter(
                [
                    {"type": "custom_event", "data": "value"},
                ]
            )

            stream = list(
                resource.complete_stream(
                    question="Q",
                    agent=mock_agent,
                    conversation_id=None,
                    user_api_key=None,
                    decoded_token={"sub": "u"},
                    should_persist=False,
                )
            )
            custom_chunks = [s for s in stream if '"type": "custom_event"' in s]
            assert len(custom_chunks) == 1


@pytest.mark.unit
class TestProcessResponseStreamExtended:
    pass

    def test_handles_structured_answer(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            stream = [
                f'data: {json.dumps({"type": "structured_answer", "answer": "{}", "structured": True, "schema": None})}\n\n',
                f'data: {json.dumps({"type": "id", "id": str(uuid.uuid4())})}\n\n',
                f'data: {json.dumps({"type": "end"})}\n\n',
            ]
            result = resource.process_response_stream(iter(stream))
            assert result["answer"] == "{}"
            assert result.get("extra", {}).get("structured") is True

    def test_handles_tool_calls_event(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            stream = [
                f'data: {json.dumps({"type": "answer", "answer": "result"})}\n\n',
                f'data: {json.dumps({"type": "tool_calls", "tool_calls": [{"name": "t1"}]})}\n\n',
                f'data: {json.dumps({"type": "id", "id": "conv1"})}\n\n',
                f'data: {json.dumps({"type": "end"})}\n\n',
            ]
            result = resource.process_response_stream(iter(stream))
            assert result["tool_calls"] == [{"name": "t1"}]

    def test_incomplete_stream(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            stream = [
                f'data: {json.dumps({"type": "answer", "answer": "partial"})}\n\n',
            ]
            result = resource.process_response_stream(iter(stream))
            assert result["error"] == "Stream ended unexpectedly"

    def test_handles_thought_event(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            stream = [
                f'data: {json.dumps({"type": "thought", "thought": "thinking..."})}\n\n',
                f'data: {json.dumps({"type": "end"})}\n\n',
            ]
            result = resource.process_response_stream(iter(stream))
            assert result["thought"] == "thinking..."

    def test_handles_id_prefixed_chunks(self, mock_mongo_db, flask_app):
        """``complete_stream`` emits ``id: <seq>\\n`` before each
        ``data:`` line so reconnects can resume. The non-streaming
        ``/api/answer`` consumer must skip the ``id:`` header (and the
        informational ``message_id`` event) without breaking JSON
        decoding.
        """
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            stream = [
                'id: 0\n'
                f'data: {json.dumps({"type": "message_id", "message_id": "abc"})}\n\n',
                'id: 1\n'
                f'data: {json.dumps({"type": "answer", "answer": "Hello "})}\n\n',
                'id: 2\n'
                f'data: {json.dumps({"type": "answer", "answer": "world"})}\n\n',
                'id: 3\n'
                f'data: {json.dumps({"type": "id", "id": "conv-1"})}\n\n',
                'id: 4\n'
                f'data: {json.dumps({"type": "end"})}\n\n',
            ]
            result = resource.process_response_stream(iter(stream))
            assert result["error"] is None
            assert result["answer"] == "Hello world"
            assert result["conversation_id"] == "conv-1"

    def test_skips_keepalive_comment_lines(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            stream = [
                ': keepalive\n\n',
                'id: 0\n'
                f'data: {json.dumps({"type": "answer", "answer": "ok"})}\n\n',
                'id: 1\n'
                f'data: {json.dumps({"type": "end"})}\n\n',
            ]
            result = resource.process_response_stream(iter(stream))
            assert result["answer"] == "ok"
            assert result["error"] is None


@pytest.mark.unit
class TestCheckUsageStringBooleans:
    pass

@pytest.mark.unit
class TestCompleteStreamCompression:
    def test_a_new_chat_hands_its_conversation_to_the_agent_and_stores_no_point(
        self, mock_mongo_db, flask_app
    ):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            mock_agent = MagicMock()
            mock_agent.gen.return_value = iter([{"answer": "compressed answer"}])
            # A new chat: the agent has no conversation until the reservation.
            mock_agent.conversation_id = None
            # Left by an in-memory compression: indexed against a synthetic
            # conversation, so the route must not store it.
            mock_agent.compression_metadata = {"query_index": 0}
            mock_agent.tool_calls = []

            resource.conversation_service = MagicMock()
            resource.conversation_service.save_conversation.return_value = "conv123"
            resource.conversation_service.save_user_question.return_value = {
                "conversation_id": "conv123",
                "message_id": "msg123",
                "request_id": "req123",
            }

            stream = list(
                resource.complete_stream(
                    question="Q",
                    agent=mock_agent,
                    conversation_id=None,
                    user_api_key=None,
                    decoded_token={"sub": "u"},
                    should_persist=True,
                    model_id="gpt-4",
                )
            )

            # A compression during the turn can load the conversation it is in.
            assert mock_agent.conversation_id == "conv123"
            assert not resource.conversation_service.update_compression_metadata.called
            assert not resource.conversation_service.append_compression_message.called
            end_chunks = [s for s in stream if '"type": "end"' in s]
            assert len(end_chunks) == 1


@pytest.mark.unit
class TestCompleteStreamLogTruncation:
    """Cover line 354: log data truncation for long values."""

    def test_long_response_truncated_in_log(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            mock_agent = MagicMock()
            long_answer = "x" * 20000
            mock_agent.gen.return_value = iter([{"answer": long_answer}])
            mock_agent.tool_calls = []

            stream = list(
                resource.complete_stream(
                    question="Q",
                    agent=mock_agent,
                    conversation_id=None,
                    user_api_key=None,
                    decoded_token={"sub": "u"},
                    should_persist=False,
                )
            )

            end_chunks = [s for s in stream if '"type": "end"' in s]
            assert len(end_chunks) == 1


@pytest.mark.unit
class TestCompleteStreamGeneratorExit:
    """Cover lines 360-416 (GeneratorExit handling in complete_stream)."""

    def test_generator_exit_saves_partial_response(self, mock_mongo_db, flask_app):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            mock_agent = MagicMock()

            def gen_with_answers():
                yield {"answer": "partial"}
                yield {"answer": " answer"}
                # Simulating a long stream that gets interrupted
                yield {"answer": " more"}

            mock_agent.gen.return_value = gen_with_answers()
            mock_agent.compression_metadata = None
            mock_agent.compression_saved = False
            mock_agent.tool_calls = []

            resource.conversation_service = MagicMock()
            resource.conversation_service.save_conversation.return_value = "conv1"
            resource.conversation_service.save_user_question.return_value = {
                "conversation_id": "conv1",
                "message_id": "msg1",
                "request_id": "req1",
            }

            gen = resource.complete_stream(
                question="Q",
                agent=mock_agent,
                conversation_id="conv1",
                user_api_key=None,
                decoded_token={"sub": "u"},
                should_persist=True,
                model_id="gpt-4",
            )

            # Drain the early ``message_id`` event before reading the
            # ``partial`` chunk that this test is asserting on.
            next(gen)
            chunk = next(gen)
            assert "partial" in chunk
            gen.close()  # This triggers GeneratorExit

    def test_generator_exit_with_compression_metadata(self, mock_mongo_db, flask_app):
        """Cover lines 393-411: GeneratorExit with compression metadata."""
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            mock_agent = MagicMock()

            def gen_answers():
                yield {"answer": "partial answer"}

            mock_agent.gen.return_value = gen_answers()
            mock_agent.compression_metadata = {"ratio": 3.0}
            mock_agent.compression_saved = False
            mock_agent.tool_calls = []

            resource.conversation_service = MagicMock()
            resource.conversation_service.save_conversation.return_value = "conv1"
            resource.conversation_service.save_user_question.return_value = {
                "conversation_id": "conv1",
                "message_id": "msg1",
                "request_id": "req1",
            }

            gen = resource.complete_stream(
                question="Q",
                agent=mock_agent,
                conversation_id="conv1",
                user_api_key=None,
                decoded_token={"sub": "u"},
                should_persist=True,
                model_id="gpt-4",
            )

            # Skip past the early ``message_id`` event.
            next(gen)
            next(gen)
            gen.close()

    def test_generator_exit_save_error_handled(self, mock_mongo_db, flask_app):
        """Cover lines 412-415: exception during partial save."""
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            mock_agent = MagicMock()

            def gen_answers():
                yield {"answer": "partial"}

            mock_agent.gen.return_value = gen_answers()
            mock_agent.compression_metadata = None
            mock_agent.compression_saved = False
            mock_agent.tool_calls = []

            resource.conversation_service = MagicMock()
            resource.conversation_service.save_conversation.side_effect = Exception(
                "save error"
            )
            resource.conversation_service.save_user_question.return_value = {
                "conversation_id": "conv1",
                "message_id": "msg1",
                "request_id": "req1",
            }

            gen = resource.complete_stream(
                question="Q",
                agent=mock_agent,
                conversation_id="conv1",
                user_api_key=None,
                decoded_token={"sub": "u"},
                should_persist=True,
                model_id="gpt-4",
            )

            # Skip past the early ``message_id`` event.
            next(gen)
            next(gen)
            gen.close()  # Should not crash even with save error

    def test_generator_exit_before_any_response_journals_error_not_end(
        self, mock_mongo_db, flask_app,
    ):
        """A client disconnect right after the early ``message_id`` frame
        leaves ``response_full`` empty, so finalize never runs. The abort
        handler must journal ``error`` (not ``end``) and flip the row to
        ``failed`` — otherwise a reconnecting client sees a terminal
        ``end`` for a row whose DB status is still non-terminal and the
        UI parks on a blank successful answer.
        """
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            mock_agent = MagicMock()

            # An agent that's primed but never yields anything before the
            # client disconnects — keeps ``response_full`` empty.
            def gen_never_yields():
                if False:
                    yield  # pragma: no cover
                return

            mock_agent.gen.return_value = gen_never_yields()
            mock_agent.compression_metadata = None
            mock_agent.compression_saved = False
            mock_agent.tool_calls = []

            resource.conversation_service = MagicMock()
            resource.conversation_service.save_user_question.return_value = {
                "conversation_id": "conv1",
                "message_id": "msg1",
                "request_id": "req1",
            }

            journaled: list[tuple] = []

            def _capture_record(message_id, sequence_no, event_type, payload):
                journaled.append((message_id, sequence_no, event_type, payload))
                return True

            with patch(
                "docsgpt.api.answer.routes.base.record_event",
                side_effect=_capture_record,
            ):
                gen = resource.complete_stream(
                    question="Q",
                    agent=mock_agent,
                    conversation_id="conv1",
                    user_api_key=None,
                    decoded_token={"sub": "u"},
                    should_persist=True,
                    model_id="gpt-4",
                )
                # Drain the early ``message_id`` event, then close before
                # the agent yields anything.
                next(gen)
                gen.close()

            # The early message_id frame got journaled (seq 0); the abort
            # handler must follow with an ``error`` event (NOT ``end``).
            terminal_events = [
                (et, pl) for (_, _, et, pl) in journaled if et in ("end", "error")
            ]
            assert len(terminal_events) == 1, (
                f"expected exactly one terminal journal write, got {terminal_events}"
            )
            assert terminal_events[0][0] == "error", (
                f"expected ``error`` terminal but got ``end``: {terminal_events}"
            )
            payload = terminal_events[0][1]
            assert payload.get("type") == "error"
            assert payload.get("code") == "client_disconnect"

            # And the DB row should have been flipped to ``failed`` via
            # finalize_message. The mocked service records the call.
            finalize_calls = (
                resource.conversation_service.finalize_message.call_args_list
            )
            assert len(finalize_calls) == 1
            assert finalize_calls[0].kwargs.get("status") == "failed"

    def test_generator_exit_after_response_still_journals_end(
        self, mock_mongo_db, flask_app,
    ):
        """Regression guard: a disconnect AFTER partial response was
        produced and ``finalize_message`` succeeded must still journal
        ``end`` (the row matches ``complete``). Only the empty-response
        branch flips to ``error``.
        """
        from docsgpt.api.answer.routes.base import BaseAnswerResource
        from docsgpt.storage.db.repositories.conversations import (
            MessageUpdateOutcome,
        )

        with flask_app.app_context():
            resource = BaseAnswerResource()
            mock_agent = MagicMock()

            def gen_answers():
                yield {"answer": "partial"}

            mock_agent.gen.return_value = gen_answers()
            mock_agent.compression_metadata = None
            mock_agent.compression_saved = False
            mock_agent.tool_calls = []

            resource.conversation_service = MagicMock()
            resource.conversation_service.finalize_message.return_value = (
                MessageUpdateOutcome.UPDATED
            )
            resource.conversation_service.save_user_question.return_value = {
                "conversation_id": "conv1",
                "message_id": "msg1",
                "request_id": "req1",
            }

            journaled: list[tuple] = []

            def _capture_record(message_id, sequence_no, event_type, payload):
                journaled.append((message_id, sequence_no, event_type, payload))
                return True

            with patch(
                "docsgpt.api.answer.routes.base.record_event",
                side_effect=_capture_record,
            ):
                gen = resource.complete_stream(
                    question="Q",
                    agent=mock_agent,
                    conversation_id="conv1",
                    user_api_key=None,
                    decoded_token={"sub": "u"},
                    should_persist=True,
                    model_id="gpt-4",
                )
                next(gen)  # message_id frame
                next(gen)  # answer frame (consumes ``partial``)
                gen.close()

            terminal_events = [
                (et, pl) for (_, _, et, pl) in journaled if et in ("end", "error")
            ]
            assert terminal_events and terminal_events[0][0] == "end", (
                f"finalize succeeded but abort journaled {terminal_events}"
            )

    def test_generator_exit_after_normal_finalize_already_complete_journals_end(
        self, mock_mongo_db, flask_app,
    ):
        """Regression for the race where the normal-path finalize wins
        against a client disconnect.

        Trace: agent finishes, ``complete_stream`` runs the normal-path
        ``finalize_message`` at base.py:632 and flips the row to
        ``complete``. The client TCP-resets before the ``end`` frame can
        be journaled. The GeneratorExit handler calls ``finalize_message``
        again — and the repository, gated by ``only_if_non_terminal``,
        reports ``ALREADY_COMPLETE`` because the row is already at the
        target state. The abort handler must journal ``end``, not
        ``error``: the DB says ``complete``, the reconnecting client
        must see the same.

        Without the fix the abort handler treated ``ALREADY_COMPLETE``
        as a failure and journaled ``error`` — a reconnect would then
        replay a successful completion as a failed answer.
        """
        from docsgpt.api.answer.routes.base import BaseAnswerResource
        from docsgpt.storage.db.repositories.conversations import (
            MessageUpdateOutcome,
        )

        with flask_app.app_context():
            resource = BaseAnswerResource()
            mock_agent = MagicMock()

            def gen_answers():
                yield {"answer": "partial"}

            mock_agent.gen.return_value = gen_answers()
            mock_agent.compression_metadata = None
            mock_agent.compression_saved = False
            mock_agent.tool_calls = []

            resource.conversation_service = MagicMock()
            # Normal-path call returns UPDATED; abort-handler call sees
            # the row already terminal and returns ALREADY_COMPLETE.
            resource.conversation_service.finalize_message.side_effect = [
                MessageUpdateOutcome.UPDATED,
                MessageUpdateOutcome.ALREADY_COMPLETE,
            ]
            resource.conversation_service.save_user_question.return_value = {
                "conversation_id": "conv1",
                "message_id": "msg1",
                "request_id": "req1",
            }

            journaled: list[tuple] = []

            def _capture_record(message_id, sequence_no, event_type, payload):
                journaled.append((message_id, sequence_no, event_type, payload))
                return True

            with patch(
                "docsgpt.api.answer.routes.base.record_event",
                side_effect=_capture_record,
            ):
                gen = resource.complete_stream(
                    question="Q",
                    agent=mock_agent,
                    conversation_id="conv1",
                    user_api_key=None,
                    decoded_token={"sub": "u"},
                    should_persist=True,
                    model_id="gpt-4",
                )
                next(gen)  # message_id frame
                next(gen)  # answer frame
                # Pull the ``id`` frame so the normal-path finalize at
                # line 632 actually runs (it sits between the answer
                # frame yield and the id frame yield).
                next(gen)  # id frame — runs normal-path finalize first
                gen.close()  # GeneratorExit at the id frame yield

            terminal_events = [
                (et, pl) for (_, _, et, pl) in journaled if et in ("end", "error")
            ]
            assert len(terminal_events) == 1, (
                f"expected exactly one terminal journal write, got "
                f"{terminal_events}"
            )
            assert terminal_events[0][0] == "end", (
                f"row was already ``complete`` but abort journaled "
                f"{terminal_events[0]} — reconnect would surface a "
                f"successful answer as failed"
            )

            # Both finalize_message calls were made: the normal-path
            # one and the abort-handler one. Asserting on side_effect
            # consumption ensures the test really exercised both
            # branches.
            assert (
                resource.conversation_service.finalize_message.call_count == 2
            )


@contextmanager
def _patch_db_session(conn):
    @contextmanager
    def _yield():
        yield conn

    with patch(
        "docsgpt.api.answer.services.conversation_service.db_session",
        _yield,
    ), patch(
        "docsgpt.api.answer.services.conversation_service.db_readonly",
        _yield,
    ), patch(
        # ``record_event`` opens its own short-lived ``db_session`` for
        # cross-connection visibility. In tests we route it back to the
        # same ``pg_conn`` so the journal write can see the message row
        # the conversation_service just wrote in this transaction.
        "docsgpt.streaming.message_journal.db_session",
        _yield,
    ), patch(
        # ``complete_stream`` reads ``latest_sequence_no`` via
        # ``db_readonly`` to seed continuation runs. Same patch reason
        # as the journal — keep the read on the same pg_conn so it sees
        # uncommitted writes from this transaction.
        "docsgpt.api.answer.routes.base.db_readonly",
        _yield,
    ), patch(
        # The terminal ``stream_answer`` user_logs write opens its own
        # ``db_session``. Left unpatched it is a *second* connection that
        # blocks on the uncommitted ``users`` row this transaction just
        # inserted (via the ``ensure_user_exists`` trigger) until the
        # statement timeout fires — ~30s per test, swallowed by the
        # caller's except, so it only ever showed up as slowness.
        "docsgpt.api.answer.routes.base.db_session",
        _yield,
    ):
        yield


def _extract_sse_data(chunk: str) -> str:
    """Pull the ``data:`` payload from an SSE record, ignoring any
    ``id:`` header introduced by the journal wiring.
    """
    for line in chunk.split("\n"):
        if line.startswith("data:"):
            return line[len("data:") :].lstrip()
    return ""


@pytest.mark.unit
class TestCompleteStreamWalAcceptance:
    """Acceptance for the WAL pre-persist behaviour: when the LLM raises
    immediately, the user question is still queryable from PG with
    status='failed' and a meaningful error in metadata."""

    def test_failed_llm_persists_question_with_failed_status(
        self, pg_conn, flask_app,
    ):
        from docsgpt.api.answer.routes.base import BaseAnswerResource
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )
        from docsgpt.storage.db.repositories.message_events import MessageEventsRepository

        with flask_app.app_context():
            resource = BaseAnswerResource()

            mock_agent = MagicMock()
            mock_agent.gen.side_effect = RuntimeError("LLM upstream failed")

            with _patch_db_session(pg_conn):
                stream = list(
                    resource.complete_stream(
                        question="why does the WAL matter?",
                        agent=mock_agent,
                        conversation_id=None,
                        user_api_key=None,
                        decoded_token={"sub": "u-acceptance"},
                        should_persist=True,
                        model_id="gpt-4",
                    )
                )
            error_chunks = [s for s in stream if '"type": "error"' in s]
            assert len(error_chunks) == 1

            from sqlalchemy import text as sql_text
            convs = pg_conn.execute(
                sql_text("SELECT id FROM conversations WHERE user_id = :u"),
                {"u": "u-acceptance"},
            ).fetchall()
            assert len(convs) == 1
            conv_id = str(convs[0][0])
            msgs = ConversationsRepository(pg_conn).get_messages(conv_id)
            assert len(msgs) == 1
            assert msgs[0]["prompt"] == "why does the WAL matter?"
            assert msgs[0]["status"] == "failed"
            # The row keeps the curated text the user saw, never the raw
            # exception (provider errors can echo the request payload).
            assert msgs[0]["metadata"]["error"] == GENERIC_ERROR_MESSAGE
            assert msgs[0]["metadata"]["error_code"] == "server_error"
            assert "LLM upstream failed" not in msgs[0]["metadata"]["error"]
            journal = MessageEventsRepository(pg_conn).read_after(str(msgs[0]["id"]))
            assert journal[-1]["event_type"] == "error"

    def test_workflow_node_error_persists_as_failed_not_blank_complete(
        self, pg_conn, flask_app,
    ):
        """A workflow node failure must not land as a blank ``complete`` row.

        The engine reports node failures by *yielding* ``{"type": "error"}``
        rather than raising, so the generator returns normally and the turn
        used to be finalized ``complete`` with an empty response. Live, the
        client shows an error bubble; on reload the row mapped to an empty
        answer with no error and no retry affordance — the user saw a blank
        message and re-sent the prompt. Reproduces the 2026-08-01 report.
        """
        from docsgpt.api.answer.routes.base import BaseAnswerResource
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        with flask_app.app_context():
            resource = BaseAnswerResource()

            mock_agent = MagicMock()
            mock_agent.gen.return_value = iter(
                [{"type": "error", "error": "No LLM class found for type foundry"}]
            )

            with _patch_db_session(pg_conn):
                stream = list(
                    resource.complete_stream(
                        question="hello",
                        agent=mock_agent,
                        conversation_id=None,
                        user_api_key=None,
                        decoded_token={"sub": "u-wf-error"},
                        should_persist=True,
                        model_id="gpt-4",
                    )
                )
            assert len([s for s in stream if '"type": "error"' in s]) == 1

            from sqlalchemy import text as sql_text
            convs = pg_conn.execute(
                sql_text("SELECT id FROM conversations WHERE user_id = :u"),
                {"u": "u-wf-error"},
            ).fetchall()
            assert len(convs) == 1
            msgs = ConversationsRepository(pg_conn).get_messages(str(convs[0][0]))
            assert len(msgs) == 1
            assert msgs[0]["prompt"] == "hello"
            assert msgs[0]["status"] == "failed", (
                "a turn that produced no answer and emitted an error must be "
                "failed, so history renders the error and a retry button"
            )
            assert "foundry" in msgs[0]["metadata"]["error"]

    def test_error_after_partial_answer_keeps_the_answer(
        self, pg_conn, flask_app,
    ):
        """A late error must not discard text the user already received.

        Only the *blank* turn is a failure. If a workflow produced output and
        then a downstream node failed, the row stays ``complete`` so the
        partial answer still renders; the error was already surfaced live.
        """
        from docsgpt.api.answer.routes.base import BaseAnswerResource
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        with flask_app.app_context():
            resource = BaseAnswerResource()

            mock_agent = MagicMock()
            mock_agent.gen.return_value = iter(
                [
                    {"answer": "partial result"},
                    {"type": "error", "error": "node 2 blew up"},
                ]
            )

            with _patch_db_session(pg_conn):
                list(
                    resource.complete_stream(
                        question="run the workflow",
                        agent=mock_agent,
                        conversation_id=None,
                        user_api_key=None,
                        decoded_token={"sub": "u-wf-partial"},
                        should_persist=True,
                        model_id="gpt-4",
                    )
                )

            from sqlalchemy import text as sql_text
            convs = pg_conn.execute(
                sql_text("SELECT id FROM conversations WHERE user_id = :u"),
                {"u": "u-wf-partial"},
            ).fetchall()
            msgs = ConversationsRepository(pg_conn).get_messages(str(convs[0][0]))
            assert msgs[0]["status"] == "complete"
            assert msgs[0]["response"] == "partial result"
            # Still recorded, so the failure is greppable in review queries.
            assert "node 2 blew up" in msgs[0]["metadata"]["error"]

    def test_workflow_error_fails_the_row_on_the_non_wal_path_too(
        self, pg_conn, flask_app,
    ):
        """The same guarantee when no placeholder row was reserved.

        ``save_conversation`` has its own insert path (used when the WAL
        reservation failed, or on a continuation carrying no
        ``reserved_message_id``). It took no status, so the row landed on the
        column default ``complete`` — leaving exactly the blank bubble this
        changeset removes on the other branch.
        """
        from docsgpt.api.answer.routes.base import BaseAnswerResource
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        with flask_app.app_context():
            resource = BaseAnswerResource()

            mock_agent = MagicMock()
            mock_agent.gen.return_value = iter(
                [{"type": "error", "error": "CEL error in node 'Build reply'"}]
            )

            with _patch_db_session(pg_conn), patch.object(
                resource.conversation_service,
                "save_user_question",
                side_effect=RuntimeError("WAL reservation unavailable"),
            ):
                list(
                    resource.complete_stream(
                        question="hello",
                        agent=mock_agent,
                        conversation_id=None,
                        user_api_key=None,
                        decoded_token={"sub": "u-wf-nonwal"},
                        should_persist=True,
                        model_id="gpt-4",
                    )
                )

            from sqlalchemy import text as sql_text
            convs = pg_conn.execute(
                sql_text("SELECT id FROM conversations WHERE user_id = :u"),
                {"u": "u-wf-nonwal"},
            ).fetchall()
            assert len(convs) == 1
            msgs = ConversationsRepository(pg_conn).get_messages(str(convs[0][0]))
            assert len(msgs) == 1
            assert msgs[0]["status"] == "failed"
            assert "CEL error" in msgs[0]["metadata"]["error"]

    def test_tool_approval_event_only_fires_when_state_saved(
        self, pg_conn, flask_app,
    ):
        """A `tool.approval.required` notification with no resumable
        ``pending_tool_state`` row would deep-link the user to a 404.
        Gate the publish on save_state actually committing.
        """
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            mock_agent = MagicMock()
            # Drive the agent into the paused branch with a single
            # ``tool_calls_pending`` event.
            mock_agent.gen.return_value = iter(
                [
                    {
                        "type": "tool_calls_pending",
                        "data": {"pending_tool_calls": [{"call_id": "c1"}]},
                    }
                ]
            )
            mock_agent._pending_continuation = {
                "messages": [],
                "tools_dict": {},
                "pending_tool_calls": [{"call_id": "c1"}],
            }
            mock_agent.tool_calls = []
            mock_agent.compression_metadata = None
            mock_agent.compression_saved = False

            published: list = []

            def _capture(*args, **kwargs):
                published.append(args)

            with _patch_db_session(pg_conn), patch(
                "docsgpt.api.answer.routes.base.publish_user_event",
                side_effect=_capture,
            ), patch(
                "docsgpt.api.answer.services.continuation_service."
                "ContinuationService.save_state",
                side_effect=RuntimeError("PG outage"),
            ):
                list(
                    resource.complete_stream(
                        question="run my tool",
                        agent=mock_agent,
                        conversation_id=None,
                        user_api_key=None,
                        decoded_token={"sub": "u-tap"},
                        should_persist=True,
                        model_id="gpt-4",
                    )
                )

            # No tool.approval.required publish when save_state failed.
            event_types = [a[1] for a in published if len(a) >= 2]
            assert "tool.approval.required" not in event_types

    def test_images_queued_before_the_pause_are_saved_with_it(
        self, pg_conn, flask_app,
    ):
        """An attachments read that returned images in the same round as a
        client tool call: the images ride on its tool message in the saved
        messages (by reference), so the resumed turn still shows them."""
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        image = {"label": "F2 plan.png", "path": "inputs/plan.png", "mime_type": "image/png"}
        read = {"role": "tool", "tool_call_id": "c0", "content": "shown", "images": [image]}
        with flask_app.app_context():
            resource = BaseAnswerResource()
            mock_agent = MagicMock()
            mock_agent.gen.return_value = iter(
                [{"type": "tool_calls_pending", "data": {"pending_tool_calls": [{"call_id": "c1"}]}}]
            )
            mock_agent._pending_continuation = {
                "messages": [read],
                "tools_dict": {},
                "pending_tool_calls": [{"call_id": "c1"}],
            }
            mock_agent.tool_calls = []
            mock_agent.compression_metadata = None
            mock_agent.compression_saved = False

            with _patch_db_session(pg_conn), patch(
                "docsgpt.api.answer.services.continuation_service.ContinuationService.save_state",
            ) as save_state:
                list(
                    resource.complete_stream(
                        question="run my tool",
                        agent=mock_agent,
                        conversation_id=None,
                        user_api_key=None,
                        decoded_token={"sub": "u-tap"},
                        should_persist=True,
                        model_id="gpt-4",
                    )
                )

            assert save_state.call_args.kwargs["messages"] == [read]

    def test_sources_found_before_the_pause_are_saved_with_it(
        self, pg_conn, flask_app, mock_llm_creator,
    ):
        """The resumed turn continues the paused one's ``[n]`` numbering, so
        it needs the sources in full: the stream's 100-character excerpts
        would never dedupe against a later hit on the same chunk. When the
        WAL reservation failed, the pause creates the conversation row, which
        trims each source's text to 1000 characters in place, so the saved
        state must not share those dicts."""
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        doc = {"title": "a.pdf", "source": "a.pdf", "text": "x" * 1500, "chunk_key": "k"}
        expected = dict(doc)
        # The pause creates the conversation and names it with the title model.
        mock_llm_creator.gen.return_value = "Run my tool"
        with flask_app.app_context():
            resource = BaseAnswerResource()
            mock_agent = MagicMock()
            mock_agent.gen.return_value = iter(
                [
                    {"type": "tool_calls_pending", "data": {"pending_tool_calls": [{"call_id": "c1"}]}},
                    {"sources": [doc]},
                ]
            )
            mock_agent._pending_continuation = {
                "messages": [],
                "tools_dict": {},
                "pending_tool_calls": [{"call_id": "c1"}],
            }
            mock_agent.tool_calls = []
            mock_agent.compression_metadata = None
            mock_agent.compression_saved = False

            with _patch_db_session(pg_conn), patch(
                "docsgpt.api.answer.services.continuation_service.ContinuationService.save_state",
            ) as save_state, patch.object(
                resource.conversation_service,
                "save_user_question",
                side_effect=RuntimeError("wal down"),
            ):
                list(
                    resource.complete_stream(
                        question="run my tool",
                        agent=mock_agent,
                        conversation_id=None,
                        user_api_key=None,
                        decoded_token={"sub": "u-tap"},
                        should_persist=True,
                        model_id="gpt-4",
                    )
                )

            assert save_state.call_args.kwargs["agent_config"]["retrieved_docs"] == [expected]

    def test_continuation_seeds_sequence_no_from_journal_high_water_mark(
        self, pg_conn, flask_app,
    ):
        """A resumed (tool-actions) stream must continue numbering past
        the original run's max ``sequence_no``. Otherwise the second
        invocation collides on the duplicate-PK and silently drops
        every journal write past the resume point.

        We pre-seed the journal with synthetic rows simulating an
        original run, then invoke ``complete_stream`` with
        ``_continuation`` set and assert seq numbering picks up past
        the high-water mark.
        """
        import uuid as _uuid

        from sqlalchemy import text as sql_text

        from docsgpt.api.answer.routes.base import BaseAnswerResource
        from docsgpt.storage.db.repositories.message_events import (
            MessageEventsRepository,
        )

        # Pre-seed: insert a parent conversation + message + a few
        # journal rows so latest_sequence_no returns 7.
        user_id = "u-resume"
        conv_id = _uuid.uuid4()
        message_id = _uuid.uuid4()
        pg_conn.execute(
            sql_text("INSERT INTO users (user_id) VALUES (:u)"),
            {"u": user_id},
        )
        pg_conn.execute(
            sql_text(
                "INSERT INTO conversations (id, user_id, name) "
                "VALUES (:id, :u, 'pre-seed')"
            ),
            {"id": conv_id, "u": user_id},
        )
        pg_conn.execute(
            sql_text(
                "INSERT INTO conversation_messages "
                "(id, conversation_id, user_id, position, prompt) "
                "VALUES (:id, :c, :u, 0, 'q')"
            ),
            {"id": message_id, "c": conv_id, "u": user_id},
        )
        repo = MessageEventsRepository(pg_conn)
        for seq in range(8):  # rows 0..7
            repo.record(str(message_id), seq, "answer", {"chunk": str(seq)})
        original_max = repo.latest_sequence_no(str(message_id))
        assert original_max == 7

        with flask_app.app_context():
            resource = BaseAnswerResource()
            cont_agent = MagicMock()
            cont_agent.gen_continuation.return_value = iter(
                [{"answer": "d"}, {"answer": "e"}]
            )
            cont_agent.tool_calls = []
            cont_agent.compression_metadata = None
            cont_agent.compression_saved = False
            cont_agent.tool_executor = None

            with _patch_db_session(pg_conn):
                list(
                    resource.complete_stream(
                        question="",
                        agent=cont_agent,
                        conversation_id=str(conv_id),
                        user_api_key=None,
                        decoded_token={"sub": user_id},
                        should_persist=True,
                        model_id="gpt-4",
                        _continuation={
                            "messages": [],
                            "tools_dict": {},
                            "pending_tool_calls": [],
                            "tool_actions": [],
                            "reserved_message_id": str(message_id),
                            "request_id": "req-resume",
                        },
                    )
                )

        new_max = MessageEventsRepository(pg_conn).latest_sequence_no(
            str(message_id)
        )
        # Continuation extended the journal — the new high-water mark
        # is strictly greater than the seeded ``original_max=7``,
        # confirming the allocator picked up past the resume point.
        assert new_max is not None and new_max > original_max

    def test_request_id_consistent_across_sse_event_and_wal_row(
        self, pg_conn, flask_app,
    ):
        """The early ``message_id`` SSE event reports the same
        ``request_id`` that ``save_user_question`` writes onto the WAL
        row, so client-side correlation, ``token_usage`` joins, and
        ``count_in_range``'s DISTINCT all line up.
        """
        from docsgpt.api.answer.routes.base import BaseAnswerResource
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        with flask_app.app_context():
            resource = BaseAnswerResource()
            mock_agent = MagicMock()
            mock_agent.gen.return_value = iter([{"answer": "ok"}])
            mock_agent.tool_calls = []
            mock_agent.compression_metadata = None
            mock_agent.compression_saved = False

            with _patch_db_session(pg_conn):
                stream = list(
                    resource.complete_stream(
                        question="hello",
                        agent=mock_agent,
                        conversation_id=None,
                        user_api_key=None,
                        decoded_token={"sub": "u-request-id"},
                        should_persist=True,
                        model_id="gpt-4",
                    )
                )

            sse_events = [
                json.loads(_extract_sse_data(s))
                for s in stream
                if "data:" in s
            ]
            early_events = [e for e in sse_events if e.get("type") == "message_id"]
            assert len(early_events) == 1
            sse_request_id = early_events[0]["request_id"]
            assert sse_request_id

            from sqlalchemy import text as sql_text
            convs = pg_conn.execute(
                sql_text("SELECT id FROM conversations WHERE user_id = :u"),
                {"u": "u-request-id"},
            ).fetchall()
            assert len(convs) == 1
            msgs = ConversationsRepository(pg_conn).get_messages(str(convs[0][0]))
            assert len(msgs) == 1
            assert msgs[0]["request_id"] == sse_request_id

    def test_early_message_id_event_carries_the_saved_timestamp(
        self, pg_conn, flask_app,
    ):
        """The early ``message_id`` event names the reserved row's
        ``timestamp``, the one the conversation API returns on reload, so a
        live answer's citations compare index times against the same moment.
        """
        from docsgpt.api.answer.routes.base import BaseAnswerResource
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        with flask_app.app_context():
            resource = BaseAnswerResource()
            mock_agent = MagicMock()
            mock_agent.gen.return_value = iter([{"answer": "ok"}])
            mock_agent.tool_calls = []
            mock_agent.compression_metadata = None
            mock_agent.compression_saved = False

            with _patch_db_session(pg_conn):
                stream = list(
                    resource.complete_stream(
                        question="hello",
                        agent=mock_agent,
                        conversation_id=None,
                        user_api_key=None,
                        decoded_token={"sub": "u-timestamp"},
                        should_persist=True,
                        model_id="gpt-4",
                    )
                )

            sse_events = [
                json.loads(_extract_sse_data(s))
                for s in stream
                if "data:" in s
            ]
            early = [e for e in sse_events if e.get("type") == "message_id"]
            assert len(early) == 1

            from sqlalchemy import text as sql_text
            conv = pg_conn.execute(
                sql_text("SELECT id FROM conversations WHERE user_id = :u"),
                {"u": "u-timestamp"},
            ).fetchone()
            msgs = ConversationsRepository(pg_conn).get_messages(str(conv[0]))
            assert msgs[0]["timestamp"]
            assert early[0]["timestamp"] == msgs[0]["timestamp"]


@pytest.mark.unit
class TestStreamingHeartbeatSeed:
    """Regression guard: the reserved row must carry a fresh
    ``last_heartbeat_at`` from generation start so the reconciler doesn't fall
    back to ``timestamp`` (creation time) on slow LLM cold-starts or while a
    reasoning model streams only ``thought`` chunks. The heartbeat is stamped
    with the reservation and again when the row flips to ``streaming``; the ``pending → streaming`` status transition itself still
    fires exactly once on the first ``answer``/``sources`` chunk.
    """

    def test_first_chunk_marks_the_row_streaming_once(
        self, mock_mongo_db, flask_app,
    ):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            mock_agent = MagicMock()
            mock_agent.gen.return_value = iter(
                [{"answer": "a"}, {"answer": "b"}]
            )
            mock_agent.compression_metadata = None
            mock_agent.compression_saved = False
            mock_agent.tool_calls = []
            mock_agent.tool_executor = None

            resource.conversation_service = MagicMock()
            resource.conversation_service.save_conversation.return_value = "conv1"
            resource.conversation_service.save_user_question.return_value = {
                "conversation_id": "conv1",
                "message_id": "msg1",
                "request_id": "req1",
            }

            list(
                resource.complete_stream(
                    question="Q",
                    agent=mock_agent,
                    conversation_id="conv1",
                    user_api_key=None,
                    decoded_token={"sub": "u"},
                    should_persist=True,
                    model_id="gpt-4",
                )
            )

            # The row was reserved with a heartbeat, so nothing stamps it again
            # before the first chunk; that chunk flips it to ``streaming`` and
            # re-stamps it, once, in one call.
            service = resource.conversation_service
            service.mark_streaming.assert_called_once_with("msg1")
            service.heartbeat_message.assert_not_called()

    def test_heartbeat_seed_skipped_without_reserved_message_id(
        self, mock_mongo_db, flask_app,
    ):
        """No DB-backed message row → no heartbeat call (and no error)."""
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            mock_agent = MagicMock()
            mock_agent.gen.return_value = iter([{"answer": "a"}])
            mock_agent.compression_metadata = None
            mock_agent.compression_saved = False
            mock_agent.tool_calls = []
            mock_agent.tool_executor = None

            resource.conversation_service = MagicMock()
            resource.conversation_service.save_conversation.return_value = "conv1"
            # save_user_question returns no message_id → reservation absent
            resource.conversation_service.save_user_question.return_value = {
                "conversation_id": "conv1",
                "message_id": None,
                "request_id": "req1",
            }

            list(
                resource.complete_stream(
                    question="Q",
                    agent=mock_agent,
                    conversation_id="conv1",
                    user_api_key=None,
                    decoded_token={"sub": "u"},
                    should_persist=True,
                    model_id="gpt-4",
                )
            )

            resource.conversation_service.heartbeat_message.assert_not_called()


class TestCompleteStreamSupersededLookupIsGuarded:
    """A DB failure in the supersede lookup must not error a finished turn.

    The ``NOT_FOUND`` branch used to only log. It now consults
    ``was_superseded`` to tell a replaced turn from an orphaned answer — over
    its own connection, inside the streaming ``try``. Unguarded, a blip there
    (or a deploy where the app runs ahead of migration 0030 and the
    ``superseded_messages`` table does not exist yet) escapes to the generic
    handler: the client gets a terminal ``error`` after the whole answer, the
    row is finalized a second time, a continuation's resume claim is released,
    and the ``answer_persist_failed`` alert this branch exists to raise is
    swallowed.
    """

    def test_lookup_failure_falls_back_instead_of_erroring_the_stream(
        self, pg_conn, flask_app, caplog,
    ):
        import logging

        from docsgpt.api.answer.routes.base import BaseAnswerResource
        from docsgpt.api.answer.services.conversation_service import (
            ConversationService,
        )
        from docsgpt.storage.db.repositories.conversations import (
            MessageUpdateOutcome,
        )

        with flask_app.app_context():
            resource = BaseAnswerResource()
            mock_agent = MagicMock()
            mock_agent.gen.return_value = iter(
                [{"type": "answer", "answer": "the answer"}]
            )

            with _patch_db_session(pg_conn), patch.object(
                ConversationService,
                "finalize_message",
                return_value=MessageUpdateOutcome.NOT_FOUND,
            ), patch.object(
                ConversationService,
                "was_superseded",
                side_effect=RuntimeError("server closed the connection"),
            ), caplog.at_level(logging.ERROR):
                stream = list(
                    resource.complete_stream(
                        question="does the guard hold?",
                        agent=mock_agent,
                        conversation_id=None,
                        user_api_key=None,
                        decoded_token={"sub": "u-superseded-guard"},
                        should_persist=True,
                        model_id="gpt-4",
                    )
                )

        # The answer was already streamed; the row is gone either way. What
        # must not happen is retracting it with a terminal error frame.
        assert [s for s in stream if '"type": "error"' in s] == []
        # And the alert must still fire, on the orphaned-answer path.
        assert any(
            "answer_persist_failed" in r.getMessage() for r in caplog.records
        )


class TestToolCallsAcrossApprovalRounds:
    """A turn that pauses for approval more than once keeps every round's calls on its message."""

    def test_merge_keeps_order_and_takes_each_calls_latest_state(self):
        from docsgpt.api.answer.segments import merge_tool_calls

        earlier = [
            {"call_id": "a", "status": "completed"},
            {"call_id": "b", "status": "awaiting_approval"},
            {"tool_name": "no-id"},
        ]
        latest = [{"call_id": "b", "status": "completed", "result": "ok"}, {"call_id": "c", "status": "completed"}]
        assert merge_tool_calls(earlier, latest) == [
            {"call_id": "a", "status": "completed"},
            {"call_id": "b", "status": "completed", "result": "ok"},
            {"tool_name": "no-id"},
            {"call_id": "c", "status": "completed"},
        ]
        assert merge_tool_calls([], []) == [] and merge_tool_calls(None, ["junk"]) == []

    def test_a_pause_saves_this_rounds_calls_with_the_earlier_ones(self, pg_conn, flask_app, mock_llm_creator):
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        # The pause creates the conversation and names it with the title model.
        mock_llm_creator.gen.return_value = "Tool approval"
        with flask_app.app_context():
            resource = BaseAnswerResource()
            agent = MagicMock()
            agent.gen_continuation.return_value = iter(
                [
                    {"type": "tool_call", "data": {"call_id": "r2", "status": "awaiting_approval"}},
                    {"type": "tool_calls_pending", "data": {"pending_tool_calls": [{"call_id": "r2"}]}},
                    {"tool_calls": [{"call_id": "r1b", "action_name": "monitor_list", "status": "completed"}]},
                ]
            )
            agent._pending_continuation = {"messages": [], "tools_dict": {}, "pending_tool_calls": [{"call_id": "r2"}]}
            agent.tool_calls = []
            agent.compression_metadata = None
            agent.compression_saved = False
            with _patch_db_session(pg_conn), patch(
                "docsgpt.api.answer.services.continuation_service.ContinuationService.save_state",
            ) as save_state:
                list(
                    resource.complete_stream(
                        question="",
                        agent=agent,
                        conversation_id=None,
                        user_api_key=None,
                        decoded_token={"sub": "u-rounds"},
                        should_persist=True,
                        model_id="gpt-4",
                        _continuation={
                            "messages": [],
                            "tools_dict": {},
                            "pending_tool_calls": [],
                            "tool_actions": [],
                            "prior_tool_calls": [
                                {"call_id": "r1a", "action_name": "monitor_create", "status": "completed"}
                            ],
                        },
                    )
                )
        prior = save_state.call_args.kwargs["agent_config"]["prior_tool_calls"]
        assert [call["call_id"] for call in prior] == ["r1a", "r1b"]

    def test_the_resumed_turn_finalizes_every_rounds_calls(self, pg_conn, flask_app):
        import uuid as _uuid

        from sqlalchemy import text as sql_text

        from docsgpt.api.answer.routes.base import BaseAnswerResource

        user_id = "u-rounds2"
        conv_id = _uuid.uuid4()
        message_id = _uuid.uuid4()
        pg_conn.execute(sql_text("INSERT INTO users (user_id) VALUES (:u)"), {"u": user_id})
        pg_conn.execute(
            sql_text("INSERT INTO conversations (id, user_id, name) VALUES (:id, :u, 'c')"),
            {"id": conv_id, "u": user_id},
        )
        pg_conn.execute(
            sql_text(
                "INSERT INTO conversation_messages (id, conversation_id, user_id, position, prompt, status) "
                "VALUES (:id, :c, :u, 0, 'q', 'streaming')"
            ),
            {"id": message_id, "c": conv_id, "u": user_id},
        )
        prior = [
            {"call_id": "r1", "action_name": "monitor_create", "status": "completed",
             "arguments": {"source": {"type": "webhook"}}},
            {"call_id": "r2", "action_name": "run_command", "status": "awaiting_approval",
             "arguments": {"command": "echo {{link_secret:ABCDEF}}"}},
        ]
        with flask_app.app_context():
            resource = BaseAnswerResource()
            agent = MagicMock()
            agent.gen_continuation.return_value = iter(
                [
                    {"answer": "done"},
                    {"tool_calls": [
                        {"call_id": "r2", "action_name": "run_command", "status": "completed",
                         "arguments": {"command": "echo {{link_secret:ABCDEF}}"}, "result": "ok"},
                        {"call_id": "r3", "action_name": "memory_create", "status": "completed"},
                    ]},
                ]
            )
            agent.tool_calls = []
            agent.compression_metadata = None
            agent.compression_saved = False
            agent.tool_executor = None
            with _patch_db_session(pg_conn):
                list(
                    resource.complete_stream(
                        question="",
                        agent=agent,
                        conversation_id=str(conv_id),
                        user_api_key=None,
                        decoded_token={"sub": user_id},
                        should_persist=True,
                        model_id="gpt-4",
                        _continuation={
                            "messages": [],
                            "tools_dict": {},
                            "pending_tool_calls": [],
                            "tool_actions": [],
                            "reserved_message_id": str(message_id),
                            "request_id": "req-rounds",
                            "prior_tool_calls": prior,
                        },
                    )
                )
        stored = pg_conn.execute(
            sql_text("SELECT tool_calls FROM conversation_messages WHERE id = :id"), {"id": message_id}
        ).scalar()
        assert [(call["call_id"], call["status"]) for call in stored] == [
            ("r1", "completed"), ("r2", "completed"), ("r3", "completed"),
        ]
        # The reference stays as the model wrote it; nothing resolved it on the way.
        assert stored[1]["arguments"]["command"] == "echo {{link_secret:ABCDEF}}"

    def test_a_pause_saves_the_text_and_reasoning_written_before_it(self, pg_conn, flask_app, mock_llm_creator):
        """A resumed turn shows what it wrote before the pause after a reload, not only what came after."""
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        mock_llm_creator.gen.return_value = "Questions"
        with flask_app.app_context():
            resource = BaseAnswerResource()
            agent = MagicMock()
            agent.gen_continuation.return_value = iter(
                [
                    {"thought": "Need the dates."},
                    {"answer": "A few details first."},
                    {"type": "tool_call", "data": {"call_id": "q1", "status": "awaiting_answer"}},
                    {"type": "tool_calls_pending", "data": {"pending_tool_calls": [{"call_id": "q1"}]}},
                ]
            )
            agent._pending_continuation = {"messages": [], "tools_dict": {}, "pending_tool_calls": [{"call_id": "q1"}]}
            agent.tool_calls = []
            agent.compression_metadata = None
            agent.compression_saved = False
            # The reserved message has no row, which the journal's insert would trip over
            # in the transaction this test shares; in production it has one of its own.
            with _patch_db_session(pg_conn), patch(
                "docsgpt.streaming.message_journal.MessageEventsRepository"
            ), patch(
                "docsgpt.api.answer.services.continuation_service.ContinuationService.save_state",
            ) as save_state:
                list(
                    resource.complete_stream(
                        question="",
                        agent=agent,
                        conversation_id=None,
                        user_api_key=None,
                        decoded_token={"sub": "u-prior"},
                        should_persist=True,
                        model_id="gpt-4",
                        _continuation={
                            "messages": [],
                            "tools_dict": {},
                            "pending_tool_calls": [],
                            "tool_actions": [],
                            "reserved_message_id": "11111111-1111-1111-1111-111111111111",
                            "prior_turn": {"response": "Earlier.", "thought": "",
                                           "segments": [{"kind": "text", "length": 8}]},
                        },
                    )
                )
        prior = save_state.call_args.kwargs["agent_config"]["prior_turn"]
        assert prior["response"] == "Earlier.A few details first."
        assert prior["thought"] == "Need the dates."
        assert prior["segments"] == [
            {"kind": "text", "length": 8}, {"kind": "thought", "length": 15},
            {"kind": "text", "length": 20}, {"kind": "tool", "call_id": "q1"},
        ]

    def test_the_resumed_turn_keeps_the_text_written_before_the_pause(self, pg_conn, flask_app):
        import uuid as _uuid

        from sqlalchemy import text as sql_text

        from docsgpt.api.answer.routes.base import BaseAnswerResource

        user_id = "u-prior2"
        conv_id = _uuid.uuid4()
        message_id = _uuid.uuid4()
        pg_conn.execute(sql_text("INSERT INTO users (user_id) VALUES (:u)"), {"u": user_id})
        pg_conn.execute(
            sql_text("INSERT INTO conversations (id, user_id, name) VALUES (:id, :u, 'c')"),
            {"id": conv_id, "u": user_id},
        )
        pg_conn.execute(
            sql_text(
                "INSERT INTO conversation_messages (id, conversation_id, user_id, position, prompt, status) "
                "VALUES (:id, :c, :u, 0, 'q', 'streaming')"
            ),
            {"id": message_id, "c": conv_id, "u": user_id},
        )
        prior_turn = {
            "response": "A few details first.",
            "thought": "Need the dates.",
            "segments": [{"kind": "thought", "length": 15}, {"kind": "text", "length": 20},
                         {"kind": "tool", "call_id": "q1"}],
        }
        with flask_app.app_context():
            resource = BaseAnswerResource()
            agent = MagicMock()
            agent.gen_continuation.return_value = iter([
                {"type": "tool_call", "data": {"call_id": "q1", "status": "completed"}},
                {"answer": "Here is the plan."},
                {"tool_calls": [{"call_id": "q1", "action_name": "ask_user", "status": "completed"}]},
            ])
            agent.tool_calls = []
            agent.compression_metadata = None
            agent.compression_saved = False
            agent.tool_executor = None
            with _patch_db_session(pg_conn):
                list(
                    resource.complete_stream(
                        question="",
                        agent=agent,
                        conversation_id=str(conv_id),
                        user_api_key=None,
                        decoded_token={"sub": user_id},
                        should_persist=True,
                        model_id="gpt-4",
                        _continuation={
                            "messages": [],
                            "tools_dict": {},
                            "pending_tool_calls": [],
                            "tool_actions": [],
                            "reserved_message_id": str(message_id),
                            "request_id": "req-prior",
                            "prior_tool_calls": [{"call_id": "q1", "action_name": "ask_user",
                                                  "status": "awaiting_answer"}],
                            "prior_turn": prior_turn,
                        },
                    )
                )
        row = pg_conn.execute(
            sql_text("SELECT response, thought, message_metadata FROM conversation_messages WHERE id = :id"),
            {"id": message_id},
        ).one()
        assert row.response == "A few details first.\n\nHere is the plan."
        assert row.thought == "Need the dates."
        assert row.message_metadata["segments"] == prior_turn["segments"] + [{"kind": "text", "length": 19}]

    def test_a_resume_with_no_row_to_finalize_does_not_repeat_the_earlier_text(self, flask_app):
        """The /v1 stateless round finalized the paused row already; its resume appends a new answer."""
        from docsgpt.api.answer.routes.base import BaseAnswerResource

        with flask_app.app_context():
            resource = BaseAnswerResource()
            agent = MagicMock()
            agent.gen_continuation.return_value = iter([{"answer": "After."}])
            agent.tool_calls = []
            agent.compression_metadata = None
            agent.compression_saved = False
            agent.tool_executor = None
            frames = list(
                resource.complete_stream(
                    question="",
                    agent=agent,
                    conversation_id=None,
                    user_api_key=None,
                    decoded_token={"sub": "u-prior3"},
                    should_persist=False,
                    model_id="gpt-4",
                    _continuation={
                        "messages": [], "tools_dict": {}, "pending_tool_calls": [], "tool_actions": [],
                        "prior_turn": {"response": "Before.", "thought": "", "segments": []},
                    },
                )
            )
        answers = [json.loads(f[len("data: "):]) for f in frames if f.startswith("data: ")]
        assert [a["answer"] for a in answers if a.get("type") == "answer"] == ["After."]

    def test_a_finished_resume_drops_only_its_own_pause(self, pg_conn, flask_app):
        """A later turn may have paused while this one resumed: its pause must survive."""
        import uuid as _uuid

        from sqlalchemy import text as sql_text

        from docsgpt.api.answer.routes.base import BaseAnswerResource

        user_id = "u-rounds3"
        conv_id = _uuid.uuid4()
        message_id = _uuid.uuid4()
        pg_conn.execute(sql_text("INSERT INTO users (user_id) VALUES (:u)"), {"u": user_id})
        pg_conn.execute(
            sql_text("INSERT INTO conversations (id, user_id, name) VALUES (:id, :u, 'c')"),
            {"id": conv_id, "u": user_id},
        )
        pg_conn.execute(
            sql_text(
                "INSERT INTO conversation_messages (id, conversation_id, user_id, position, prompt, status) "
                "VALUES (:id, :c, :u, 0, 'q', 'streaming')"
            ),
            {"id": message_id, "c": conv_id, "u": user_id},
        )
        with flask_app.app_context():
            resource = BaseAnswerResource()
            agent = MagicMock()
            agent.gen_continuation.return_value = iter([{"answer": "done"}, {"tool_calls": []}])
            agent.tool_calls = []
            agent.compression_metadata = None
            agent.compression_saved = False
            agent.tool_executor = None
            with _patch_db_session(pg_conn), patch(
                "docsgpt.api.answer.services.continuation_service.ContinuationService.delete_state",
            ) as delete_state:
                list(
                    resource.complete_stream(
                        question="",
                        agent=agent,
                        conversation_id=str(conv_id),
                        user_api_key=None,
                        decoded_token={"sub": user_id},
                        should_persist=True,
                        model_id="gpt-4",
                        _continuation={
                            "messages": [],
                            "tools_dict": {},
                            "pending_tool_calls": [],
                            "tool_actions": [],
                            "reserved_message_id": str(message_id),
                            "request_id": "req-own",
                            "prior_tool_calls": [],
                        },
                    )
                )
        delete_state.assert_called_once_with(str(conv_id), user_id, message_id=str(message_id))


def test_stream_shows_saved_deadline_on_each_card(pg_conn, flask_app, mock_llm_creator):
    """A single deadline reaches all calls in the pending event after the save."""
    from docsgpt.api.answer.routes.base import BaseAnswerResource

    calls = [{"call_id": "q", "pause_type": "awaiting_answer"}, {"call_id": "a", "pause_type": "awaiting_approval"}]
    deadline = "2026-12-24T20:30:00+00:00"
    agent = MagicMock()
    agent.gen.return_value = iter([{"type": "tool_calls_pending", "data": {"pending_tool_calls": calls}}])
    agent._pending_continuation = {"messages": [], "tools_dict": {}, "pending_tool_calls": calls}
    agent.tool_calls = []
    agent.compression_metadata = None
    agent.compression_saved = False
    mock_llm_creator.gen.return_value = "Approvals"
    with flask_app.app_context(), _patch_db_session(pg_conn), patch(
        "docsgpt.api.answer.routes.base.ContinuationService.save_state", return_value=deadline
    ), patch("docsgpt.api.answer.routes.base.notify_paused_turn"):
        stream = BaseAnswerResource().complete_stream(
            question="Book a flight", agent=agent, conversation_id=None, user_api_key=None,
            decoded_token={"sub": "user-approval"}, should_persist=True, model_id="gpt-4",
        )
        events = [json.loads(_extract_sse_data(chunk)) for chunk in stream if _extract_sse_data(chunk)]
    (pending,) = [event["data"] for event in events if event["type"] == "tool_calls_pending"]
    assert [card["expires_at"] for card in pending["pending_tool_calls"]] == [deadline, deadline]

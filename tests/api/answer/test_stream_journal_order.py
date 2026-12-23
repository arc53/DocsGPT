"""The journal is complete when a turn's row turns terminal and when its secrets are sealed."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.unit

_BASE = "docsgpt.api.answer.routes.base"
_JOURNAL = "docsgpt.streaming.message_journal"


@pytest.fixture()
def turn(flask_app, monkeypatch):
    """Runs a turn; ``written`` is what the journal holds, ``seen`` what it held at each checkpoint."""
    from docsgpt.api.answer.routes.base import BaseAnswerResource

    written: list[str] = []
    seen: dict[str, list[str]] = {}

    def bulk_record(message_id, pending):
        written.extend(event_type for _, event_type, _ in pending)

    monkeypatch.setattr(f"{_JOURNAL}.db_session", MagicMock())
    monkeypatch.setattr(f"{_JOURNAL}.MessageEventsRepository", lambda conn: MagicMock(bulk_record=bulk_record))
    # Nothing is written on a size or time trigger, so what is there was flushed.
    monkeypatch.setattr(f"{_JOURNAL}.BatchedJournalWriter._should_flush", lambda self: False)
    monkeypatch.setattr(
        f"{_BASE}._seal_exposed_journal", lambda *args: seen.setdefault("sealed", list(written))
    )

    def start(events, **kwargs):
        agent = MagicMock(tool_calls=[], tool_executor=None, compression_metadata=None, compression_saved=False)
        agent.gen.side_effect = lambda query: events()
        resource = BaseAnswerResource()
        service = resource.conversation_service = MagicMock()
        service.save_user_question.return_value = {
            "conversation_id": "conv1", "message_id": "msg1", "request_id": "req1",
        }
        service.finalize_message.side_effect = lambda *args, **kw: seen.setdefault("finalized", list(written))
        return resource.complete_stream(
            question="Q", agent=agent, conversation_id="conv1", user_api_key=None,
            decoded_token={"sub": "u"}, should_persist=True, model_id="gpt-4", **kwargs,
        )

    with flask_app.app_context():
        yield start, written, seen


def _failing():
    yield {"answer": "partial"}
    raise RuntimeError("provider down")


def test_answer_is_journaled_before_the_row_is_complete(turn):
    start, written, seen = turn
    list(start(lambda: iter([{"answer": "a"}, {"answer": "b"}])))
    assert seen["finalized"] == ["message_id", "answer", "answer"]
    assert seen["sealed"] == written
    assert written[-1] == "end"


def test_partial_answer_is_journaled_before_the_row_is_failed(turn):
    start, written, seen = turn
    list(start(_failing))
    assert seen["finalized"] == ["message_id", "answer"]
    assert seen["sealed"] == written
    assert written[-1] == "error"


def test_a_client_that_leaves_at_the_error_frame_leaves_nothing_to_write_after_sealing(turn):
    start, written, seen = turn
    stream = start(_failing)
    for frame in stream:
        data = json.loads(frame.split("data: ", 1)[1])
        if data["type"] == "error":
            break
    stream.close()
    assert written[-1] == "error"
    assert seen["sealed"] == written


@pytest.mark.parametrize("continuation", [None, {"reserved_message_id": "msg1"}])
def test_only_a_resumed_turn_waits_for_each_write(turn, continuation):
    """An interrupted resume is rebuilt from the journal."""
    start, _, _ = turn
    with patch(f"{_BASE}.BatchedJournalWriter", side_effect=RuntimeError("stop here")) as writer:
        with pytest.raises(RuntimeError, match="stop here"):
            list(start(lambda: iter([]), _continuation=continuation))
    writer.assert_called_once_with("msg1", background=continuation is None)


@pytest.mark.parametrize("outcome, deferred", [
    ({}, True),
    ({"extra": {"structured_output": True}}, True),
    ({"error": "provider down"}, False),
    ({"extra": {"stopped": True}}, False),
])
def test_only_a_successful_turns_log_row_is_deferred(turn, outcome, deferred):
    """Logs hides a failure's system error row in favour of the turn's own row."""
    from docsgpt.api.answer.routes.base import BaseAnswerResource

    with patch(f"{_BASE}.run_later") as run_later, patch(f"{_BASE}.db_session"), patch(
        f"{_BASE}.UserLogsRepository"
    ) as repository:
        BaseAnswerResource()._persist_turn_log(
            decoded_token={"sub": "u"}, user_api_key=None, agent_id=None, question="Q", response="",
            sources=[], tool_calls=[], attachment_ids=None, request_id="r", message_id="m", **outcome,
        )
    assert run_later.called is deferred
    assert repository.return_value.insert.called is not deferred

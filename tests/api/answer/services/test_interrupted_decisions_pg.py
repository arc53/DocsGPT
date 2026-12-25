"""A worker exit must not turn a decided approval into a second invitation to run it."""

from __future__ import annotations

import json
from collections.abc import Container, Iterator
from contextlib import nullcontext
from functools import partial
from itertools import count
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask
from sqlalchemy import Connection, text

from docsgpt.api.answer.services.continuation_service import ContinuationService, ContinuationNotPendingError
from docsgpt.storage.db.repositories.conversations import ConversationsRepository
from docsgpt.storage.db.repositories.pending_tool_state import PendingToolStateRepository
from docsgpt.storage.db.repositories.reconciliation import ReconciliationRepository
from docsgpt.storage.db.repositories.tool_call_attempts import ToolCallAttemptsRepository
from tests.agents.test_continuation_approval_actions import _agent
from tests.api.answer.services.test_abandoned_pause_pg import PENDING, USER, _message, _patch_db, _paused_turn

CLIENT = {
    "call_id": "client",
    "name": "weather",
    "tool_name": "weather",
    "arguments": {"city": "Dubai"},
    "pause_type": "requires_client_execution",
}


def test_interruption_in_first_approval_keeps_later_client_results(pg_conn: Connection) -> None:
    """The checkpoint alone recovers screened client output, including in-band errors and denials."""
    from docsgpt.api.answer.services.continuation_service import retire_paused_message

    pending = [
        PENDING,
        CLIENT,
        {**CLIENT, "call_id": "failed"},
        {**CLIENT, "call_id": "missing"},
        {**CLIENT, "call_id": "denied"},
        {**PENDING, "call_id": "approval"},
    ]
    actions = [
        {"call_id": "call-5", "decision": "approved"},
        {"call_id": "client", "result": "private"},
        {"call_id": "failed", "result": {"error": "unavailable"}},
        {"call_id": "denied", "decision": "denied", "result": "ignored"},
        {"call_id": "approval", "result": "not an approval"},
    ]
    turn = _paused_turn(pg_conn, pending=pending)
    repo = PendingToolStateRepository(pg_conn)
    claimed = repo.claim_state(turn["conversation_id"], USER)
    agent = _agent()
    agent.accept_pause = partial(ContinuationService().accept_decisions, claimed["id"], claimed["resumed_at"])
    agent.tool_executor.execute.side_effect = GeneratorExit
    with _patch_db(pg_conn), patch.object(
        agent, "_guard_tool_result_text", side_effect=lambda text: text.replace("private", "[redacted]")
    ) as screen, pytest.raises(GeneratorExit):
        list(agent.gen_continuation([], {}, pending, actions))

    state = repo.take_accepted(*agent.accepted_pause)
    with patch("docsgpt.monitors.secret_refs.exposed_values", return_value={}):
        retire_paused_message(pg_conn, state, "interrupted")
    calls = _message(pg_conn, turn["message_id"])["tool_calls"][-len(pending):]
    assert "interrupted" in calls[0]["result"]
    assert [(c["status"], c["result"]) for c in calls[1:3]] == [
        ("completed", "[redacted]"), ("error", '{"error": "unavailable"}'),
    ]
    assert [c["status"] for c in calls[3:]] == ["denied"] * 3
    assert [call.args[0] for call in screen.call_args_list] == ["private", '{"error": "unavailable"}']
    assert "private" not in str(state["agent_config"]["accepted_calls"])
    agent.tool_executor.execute.assert_called_once()


def test_live_resume_reuses_screened_client_result_and_only_checkpoints_the_card(pg_conn: Connection) -> None:
    """Keep full text and images for the model, without ever writing them to the checkpoint."""
    from docsgpt.agents.tool_executor import PERSISTED_RESULT_MAX_LEN
    from tests.llm.test_tool_images import PNG_B64

    pending = [PENDING, CLIENT]
    turn = _paused_turn(pg_conn, pending=pending)
    repo = PendingToolStateRepository(pg_conn)
    claimed = repo.claim_state(turn["conversation_id"], USER)
    agent = _agent()
    agent.accept_pause = partial(ContinuationService().accept_decisions, claimed["id"], claimed["resumed_at"])
    result = [
        {"type": "text", "text": "pri\x00vate"},
        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{PNG_B64}"}},
    ]
    actions = [{"call_id": "call-5", "decision": "approved"}, {"call_id": "client", "result": result}]
    messages = []
    screened = "x" * PERSISTED_RESULT_MAX_LEN + "more"
    with _patch_db(pg_conn), patch.object(agent, "_guard_tool_result_text", return_value=screened) as screen:
        list(agent.gen_continuation(messages, {}, pending, actions))

    screen.assert_called_once_with("private")
    agent.tool_executor.execute.assert_called_once()
    assert messages[-1]["content"] == screened
    assert messages[-1]["images"][0]["label"] == "weather image 1"
    card = agent.tool_calls[-1]
    assert card["result"] == "x" * PERSISTED_RESULT_MAX_LEN + "..."
    state = repo.take_accepted(*agent.accepted_pause)
    assert state["agent_config"]["accepted_calls"]["client_results"] == {
        "client": {"status": "completed", "result": card["result"]}
    }


@pytest.mark.parametrize("client_results", [None, {"client": {"status": "completed"}}])
def test_old_or_invalid_client_checkpoint_remains_uncertain(pg_conn: Connection, client_results: dict | None) -> None:
    """An unrecorded or unreadable client outcome cannot safely be reported as completed or denied."""
    from docsgpt.api.answer.services.continuation_service import paused_message_view

    turn = _paused_turn(pg_conn, pending=[PENDING, CLIENT])
    repo = PendingToolStateRepository(pg_conn)
    claimed = repo.claim_state(turn["conversation_id"], USER)
    assert repo.accept_decisions(claimed["id"], claimed["resumed_at"], {}, ["call-5"], client_results)
    state = repo.take_accepted(claimed["id"], claimed["resumed_at"])
    with patch("docsgpt.monitors.secret_refs.exposed_values", return_value={}):
        client = paused_message_view(pg_conn, state, "interrupted")["tool_calls"][-1]
    assert client["status"] == "error"
    assert "interrupted" in client["result"]


@pytest.mark.parametrize("executed", [True, False])
def test_interrupted_mixed_decision_is_recovered_once(pg_conn, executed):
    """Recover a screened answer and the journal's result even if the stream never emitted it."""
    from docsgpt.api.user.tasks import cleanup_pending_tool_state

    question = {"call_id": "q", "name": "ask_user", "pause_type": "awaiting_answer", "arguments": {"questions": []}}
    turn = _paused_turn(pg_conn, pending=[PENDING, question])
    conv, mid = turn["conversation_id"], turn["message_id"]
    repo = PendingToolStateRepository(pg_conn)
    claimed = repo.claim_state(conv, USER)
    service = ContinuationService()
    with _patch_db(pg_conn):
        service.accept_decisions(claimed["id"], claimed["resumed_at"], {"q": "Dubai"}, ["call-5"])
        assert not service.release_claim(conv, USER, (claimed["id"], claimed["resumed_at"]))
    if executed:
        ToolCallAttemptsRepository(pg_conn).upsert_executed(
            f"{mid}:call-5", "remote_device", "run_command", PENDING["arguments"],
            "ran once", message_id=mid, user_id=USER,
        )
    pg_conn.execute(text("""
        UPDATE pending_tool_state SET resumed_at = clock_timestamp() - interval '11 minutes',
            expires_at = clock_timestamp() - interval '1 minute' WHERE conversation_id = :id
    """), {"id": conv})
    pg_conn.execute(text("UPDATE conversation_messages SET timestamp = now() - interval '1 day' WHERE id = :id"),
                    {"id": mid})
    pg_conn.execute(text("UPDATE tool_call_attempts SET updated_at = now() - interval '1 day' WHERE message_id = :id"),
                    {"id": mid})
    assert not ReconciliationRepository(pg_conn).find_and_lock_stuck_messages()
    assert not ReconciliationRepository(pg_conn).find_and_lock_executed_tool_calls()
    assert repo.revert_stale_resuming() == 0
    engine = MagicMock()
    engine.begin.side_effect = lambda: nullcontext(pg_conn)
    with patch("docsgpt.storage.db.engine.get_engine", return_value=engine), patch(
        "docsgpt.monitors.secret_refs.exposed_values", return_value={}
    ), patch("docsgpt.events.publisher.publish_user_event"):
        cleanup_pending_tool_state.run()
        cleanup_pending_tool_state.run()
    assert repo.load_state_any(conv, USER) is None
    assert repo.claim_state(conv, USER) is None
    message = _message(pg_conn, mid)
    assert message["status"] == "complete"
    action, answer = message["tool_calls"][-2:]
    assert answer["result"] == "Dubai"
    assert answer["status"] == "success"
    if executed:
        assert action["result"] == "ran once"
        assert action["status"] == "completed"
    else:
        assert action["status"] == "error"
        assert "interrupted" in action["result"]


def test_only_current_claim_can_accept_decisions(pg_conn):
    """A suspended worker waking after another tab took the claim cannot run a tool."""
    turn = _paused_turn(pg_conn)
    conv = turn["conversation_id"]
    repo = PendingToolStateRepository(pg_conn)
    old = repo.claim_state(conv, USER)
    repo.release_claim(conv, USER, (old["id"], old["resumed_at"]))
    current = repo.claim_state(conv, USER)
    with _patch_db(pg_conn):
        service = ContinuationService()
        with pytest.raises(ContinuationNotPendingError):
            service.accept_decisions(old["id"], old["resumed_at"], {}, ["call-5"])
        service.accept_decisions(current["id"], current["resumed_at"], {}, [])
        with pytest.raises(ContinuationNotPendingError):
            service.accept_decisions(current["id"], current["resumed_at"], {}, ["call-5"])
        assert not service.finish_interrupted((old["id"], old["resumed_at"]), {}, [])
        assert repo.load_state_any(conv, USER)["resumed_at"] == current["resumed_at"]


@pytest.mark.parametrize("deadline", ["not-a-date", "2026-12-21T10:00:00"])
def test_invalid_or_naive_deadline_cannot_claim_a_pause(pg_conn: Connection, deadline: str) -> None:
    """A malformed deadline must never be treated as an omitted legacy deadline."""
    conv = _paused_turn(pg_conn)["conversation_id"]
    with _patch_db(pg_conn), pytest.raises(ContinuationNotPendingError):
        ContinuationService().claim_state(conv, USER, ["call-5"], expires_at=deadline)
    assert PendingToolStateRepository(pg_conn).load_state(conv, USER) is not None


@pytest.mark.parametrize("outcome", ["released", "reclaimed", "retried", "unavailable"])
def test_stream_error_before_acceptance_releases_only_its_own_claim(
    pg_conn: Connection, flask_app: Flask, outcome: str,
) -> None:
    """A late error cannot finalize the message or journal after another worker takes over."""
    from docsgpt.api.answer.routes.base import BaseAnswerResource
    from docsgpt.api.answer.services.continuation_service import NOT_PENDING_CODE
    from docsgpt.storage.db.repositories.message_events import MessageEventsRepository
    from docsgpt.streaming.event_replay import _check_producer_liveness, read_snapshot_lines
    from tests.api.answer.test_base_routes import _patch_db_session
    from tests.api.answer.test_snapshot_tail_integration import _patch_journal_session

    turn = _paused_turn(pg_conn)
    conv, mid = turn["conversation_id"], turn["message_id"]
    prior_sequence = MessageEventsRepository(pg_conn).latest_sequence_no(mid)
    repo = PendingToolStateRepository(pg_conn)
    claim = repo.claim_state(conv, USER)
    active_claim = claim
    if outcome == "reclaimed":
        assert repo.revert_stale_resuming(grace_seconds=0) == 1
        active_claim = repo.claim_state(conv, USER)
        assert active_claim is not None

    def release_then_retry(conversation_id: str, user: str, original: tuple[str, str]) -> bool:
        """A second request claims the pause before the first worker finalizes its failure."""
        nonlocal active_claim
        if not repo.release_claim(conversation_id, user, original):
            return False
        active_claim = repo.claim_state(conversation_id, user)
        return True

    release = nullcontext()
    if outcome == "unavailable":
        release = patch.object(ContinuationService, "release_claim", side_effect=RuntimeError("database unavailable"))
    elif outcome == "retried":
        release = patch.object(ContinuationService, "release_claim", side_effect=release_then_retry)
    agent = MagicMock(tool_calls=[], tool_executor=None, compression_metadata=None, compression_saved=False)
    agent.gen_continuation.side_effect = RuntimeError("interrupted before dispatch")
    with flask_app.app_context(), _patch_db_session(pg_conn), _patch_db(pg_conn), release:
        events = list(BaseAnswerResource().complete_stream(
            question="", agent=agent, conversation_id=conv, user_api_key=None, decoded_token={"sub": USER},
            model_id="gpt-4", should_persist=True,
            _continuation={
                "messages": [], "tools_dict": {}, "pending_tool_calls": [PENDING], "tool_actions": [],
                "reserved_message_id": mid, "request_id": "req-1", "resume_claim": (claim["id"], claim["resumed_at"]),
            },
        ))
    message = _message(pg_conn, mid)
    if outcome == "released":
        assert repo.load_state(conv, USER)["status"] == "pending"
        assert message["message_metadata"]["resume_retryable"] is True
        assert "server_error" in events[-1]
        with _patch_journal_session(pg_conn):
            # Without a retry the replay watchdog still closes the failed stream.
            failure = _check_producer_liveness(mid, USER, 90)
            assert failure["type"] == "error"
            assert failure["code"] == "producer_failed"
            assert failure["error"] == message["message_metadata"]["error"]

            # A retry after finalization must leave a reconnect free to tail it.
            assert repo.claim_state(conv, USER) is not None
            lines, last_sequence, terminal = read_snapshot_lines(mid, prior_sequence, USER)
            assert not terminal
            assert last_sequence == prior_sequence + 1
            assert '"type": "message_id"' in lines[0]
            assert _check_producer_liveness(mid, USER, 90) is None
        return
    if outcome == "retried":
        assert active_claim is not None
        assert active_claim["resumed_at"] != claim["resumed_at"]
    assert repo.load_state_any(conv, USER) == active_claim
    assert message["status"] == "streaming"
    expected_code = NOT_PENDING_CODE if outcome == "reclaimed" else "server_error"
    assert expected_code in events[-1]
    assert all(event["event_type"] != "error" for event in MessageEventsRepository(pg_conn).read_after(mid))


@pytest.mark.parametrize("lost_claim", [True, False])
def test_stream_failure_leaves_the_active_claim_for_recovery(
    pg_conn: Connection, flask_app: Flask, lost_claim: bool,
) -> None:
    """Neither a losing tab nor a failed recovery write may finalize the winning stream's message."""
    from docsgpt.api.answer.routes.base import BaseAnswerResource
    from docsgpt.api.answer.services.continuation_service import NOT_PENDING_CODE
    from docsgpt.storage.db.repositories.message_events import MessageEventsRepository
    from tests.api.answer.test_base_routes import _patch_db_session

    turn = _paused_turn(pg_conn)
    conv, mid = turn["conversation_id"], turn["message_id"]
    repo = PendingToolStateRepository(pg_conn)
    claim = repo.claim_state(conv, USER)
    assert repo.accept_decisions(claim["id"], claim["resumed_at"], {}, ["call-5"])
    agent = MagicMock(tool_calls=[], tool_executor=None, compression_metadata=None, compression_saved=False)
    if lost_claim:
        agent.gen_continuation.side_effect = ContinuationNotPendingError()
    else:
        agent.accepted_pause = (claim["id"], claim["resumed_at"])
        agent.gen_continuation.side_effect = RuntimeError("interrupted")

    with flask_app.app_context(), _patch_db_session(pg_conn), _patch_db(pg_conn), patch.object(
        PendingToolStateRepository, "take_accepted", side_effect=RuntimeError("database unavailable"),
    ) as take:
        events = list(BaseAnswerResource().complete_stream(
            question="", agent=agent, conversation_id=conv, user_api_key=None, decoded_token={"sub": USER},
            model_id="gpt-4", should_persist=True,
            _continuation={
                "messages": [], "tools_dict": {}, "pending_tool_calls": [PENDING], "tool_actions": [],
                "reserved_message_id": mid, "request_id": "req-1",
            },
        ))
    if lost_claim:
        take.assert_not_called()
        assert NOT_PENDING_CODE in events[-1]
    else:
        take.assert_called_once_with(claim["id"], claim["resumed_at"])
        assert "server_error" in events[-1]
    journal = MessageEventsRepository(pg_conn).read_after(mid)
    assert journal[-1]["event_type"] == "message_id"
    assert all(event["event_type"] not in {"end", "error"} for event in journal)
    assert _message(pg_conn, mid)["status"] == "streaming"
    assert repo.load_state_any(conv, USER)["agent_config"]["accepted_calls"]["approved"] == ["call-5"]


HELD = {"answer": '{"stale": 1', "structured": True, "schema": None}
WAITING = {"call_id": "call-9", "tool_name": "t", "action_name": "a", "arguments": {}}
CUTS = {
    "raised": [RuntimeError("provider down")],
    "reported": [{"type": "error", "error": "node broke", "user_facing": True}],
    "retracted": [{"type": "error", "error": "Blocked.", "user_facing": True, "guardrail": {"rule": "r"}}],
    "approval": [
        {"type": "tool_call", "data": {**WAITING, "status": "awaiting_approval"}},
        {"type": "tool_calls_pending", "data": {"pending_tool_calls": [WAITING]}},
    ],
    "pause": [{"type": "tool_calls_pending", "data": {"pending_tool_calls": [WAITING]}}],
    "text": [{"answer": " and text"}],
    "stopped": ["stop"],
    "client_gone": ["gone"],
}
# What the turn ends on without being cut.
ENDS = {**CUTS, "finished": []}


def _pause_later_turn(pg_conn: Connection, conv: str, *, over: bool) -> None:
    """Another question of the chat pauses and takes the conversation's one row; ``over`` deletes it, answered."""
    repo = PendingToolStateRepository(pg_conn)
    later = ConversationsRepository(pg_conn).reserve_message(
        conv, prompt="second question", placeholder_response="", status="streaming",
    )
    repo.save_state(
        conv, USER, messages=[], pending_tool_calls=[WAITING], tools_dict={}, tool_schemas=[],
        agent_config={"reserved_message_id": str(later["id"])},
    )
    if over:
        assert repo.claim_state(conv, USER)
        assert repo.delete_state(conv, USER, str(later["id"]))


def _cut_resume(
    pg_conn: Connection, flask_app: Flask, cut: str, *, owner: str, accepted: bool = False, held: bool = True,
    close_after: int | None = None, failing_checks: Container[int] = (), broken_write: str | None = None,
    lost_after: str | None = None, **stream_options: object,
) -> dict:
    """A resumed turn that holds structured text when ``cut`` ends it, ``owner`` having the message by then.

    ``owner`` is ``self`` (this attempt), ``successor`` (cleanup returned the pause and another request claimed
    it), ``waiting`` (returned, nobody claimed it) or ``retired`` (its message was finalized without it).
    ``later_turn`` leaves it the message: another question paused and took the row, which ``later_over`` then deleted.
    ``failing_checks`` numbers the claim checks (from 1) that the database gives no answer to.
    ``broken_write`` names the ``ContinuationService`` write that fails, ``owner`` taking over just before it
    rather than before the cut. ``lost_after`` says ``owner`` takes over right after a claim check that found the
    claim held (``check``), or right after the journal was written (``flush``).
    """
    from docsgpt.api.answer.routes.base import BaseAnswerResource, ClientDisconnected, StreamStopped
    from docsgpt.storage.db.repositories.message_events import MessageEventsRepository
    from docsgpt.streaming.message_journal import BatchedJournalWriter
    from tests.api.answer.test_base_routes import _patch_db_session

    turn = _paused_turn(pg_conn)
    conv, mid = turn["conversation_id"], turn["message_id"]
    repo = PendingToolStateRepository(pg_conn)
    claim = repo.claim_state(conv, USER)
    before = MessageEventsRepository(pg_conn).latest_sequence_no(mid)
    agent = MagicMock(tool_calls=[], compression_metadata=None, compression_saved=False)
    agent.tool_executor.asks_for_approval = False
    agent.accepted_pause = None
    agent._pending_continuation = {"pending_tool_calls": [WAITING], "messages": [], "tools_dict": {}}
    agent._get_truncated_tool_calls.return_value = []
    seen = {}

    def _look() -> None:
        seen["state"] = repo.load_state_any(conv, USER)
        seen["message"] = _message(pg_conn, mid)
        seen["journal"] = MessageEventsRepository(pg_conn).read_after(mid)

    def _take_over() -> None:
        if owner == "self":
            return
        if owner in ("later_turn", "later_over"):
            _pause_later_turn(pg_conn, conv, over=owner == "later_over")
            return
        if owner == "retired":
            pg_conn.execute(text("DELETE FROM pending_tool_state WHERE conversation_id = :c"), {"c": conv})
            pg_conn.execute(
                text("UPDATE conversation_messages SET status = 'complete', response = 'kept' WHERE id = :id"),
                {"id": mid},
            )
            return
        pg_conn.execute(text(
            "UPDATE pending_tool_state SET status = 'pending', resumed_at = NULL WHERE conversation_id = :c"
        ), {"c": conv})
        if owner == "successor":
            assert repo.claim_state(conv, USER)

    def _resume(**_kwargs: object) -> Iterator[dict]:
        if accepted:
            agent.accepted_pause = (claim["id"], claim["resumed_at"])
            assert repo.accept_decisions(claim["id"], claim["resumed_at"], {}, ["call-5"])
        if held:
            yield HELD
        if broken_write is None and lost_after is None:
            _take_over()
        _look()
        for event in ENDS[cut]:
            if event == "stop":
                raise StreamStopped()
            if event == "gone":
                raise ClientDisconnected()
            if isinstance(event, Exception):
                raise event
            yield event

    agent.gen_continuation.side_effect = _resume
    sent = []
    checks = count(1)
    owns_claim = ContinuationService.owns_claim

    def _check(service: ContinuationService, claim: tuple[str, str], *message: str) -> bool:
        if next(checks) in failing_checks:
            raise RuntimeError("database unavailable")
        owned = owns_claim(service, claim, *message)
        if lost_after == "check" and not seen.get("taken"):
            _lose_now()
        return owned

    def _lose_now() -> None:
        seen["taken"] = True
        _take_over()
        _look()

    flush = BatchedJournalWriter.flush

    def _flush(writer: BatchedJournalWriter) -> None:
        flush(writer)
        if lost_after == "flush" and writer._claim and not seen.get("taken"):
            _lose_now()

    def _broken(*_args: object, **_kwargs: object) -> None:
        _take_over()
        _look()
        raise RuntimeError("database unavailable")

    with flask_app.app_context(), _patch_db_session(pg_conn), _patch_db(pg_conn), patch(
        "docsgpt.monitors.secret_refs.exposed_values", return_value={}
    ), patch("docsgpt.events.publisher.publish_user_event"), patch("docsgpt.background.wake.schedule_pending"), patch(
        "docsgpt.api.answer.routes.base.stop_requested", return_value=False
    ), patch("docsgpt.api.answer.routes.base._title_llm", return_value=None), patch(
        "docsgpt.api.answer.routes.base.notify_paused_turn"
    ), patch.object(ContinuationService, "owns_claim", _check), patch.object(
        BatchedJournalWriter, "flush", _flush
    ), (
        patch.object(ContinuationService, broken_write, _broken) if broken_write else nullcontext()
    ):
        stream = BaseAnswerResource().complete_stream(
            question="", agent=agent, conversation_id=conv, user_api_key=None, decoded_token={"sub": USER},
            model_id="gpt-4", should_persist=True,
            _continuation={
                "messages": [], "tools_dict": {}, "pending_tool_calls": [PENDING], "tool_actions": [],
                "reserved_message_id": mid, "request_id": "req-1", "resume_claim": (claim["id"], claim["resumed_at"]),
            },
            **stream_options,
        )
        for frame in stream:
            sent.append(json.loads(next(ln[6:] for ln in frame.splitlines() if ln.startswith("data: "))))
            if len(sent) == close_after:
                stream.close()
                break
    return {
        "sent": sent, "seen": seen, "state": repo.load_state_any(conv, USER), "message": _message(pg_conn, mid),
        "journal": MessageEventsRepository(pg_conn).read_after(mid, before),
        "whole_journal": MessageEventsRepository(pg_conn).read_after(mid),
    }


@pytest.mark.parametrize("held", [True, False])
@pytest.mark.parametrize("accepted", [False, True])
@pytest.mark.parametrize("owner", ["successor", "waiting", "retired"])
@pytest.mark.parametrize("cut", list(CUTS))
def test_a_resume_that_lost_the_message_writes_nothing_more_to_it(
    pg_conn: Connection, flask_app: Flask, cut: str, owner: str, accepted: bool, held: bool,
) -> None:
    """Whatever ends the attempt, the journal, the answer and the pause stay as whoever took over has them."""
    if cut == "text" and not held:
        pytest.skip("plain text with nothing held is streamed as it comes, and ends no attempt")
    result = _cut_resume(pg_conn, flask_app, cut, owner=owner, accepted=accepted, held=held)

    assert result["whole_journal"] == result["seen"]["journal"]
    assert "stale" not in json.dumps([result["whole_journal"], result["message"]["response"], result["sent"]])
    for kept in ("status", "response", "tool_calls"):
        assert result["message"][kept] == result["seen"]["message"][kept]
    assert result["state"] == result["seen"]["state"]


@pytest.mark.parametrize("options", [{}, {"finalize_tool_pause_as_complete": True}])
@pytest.mark.parametrize("held", [True, False])
@pytest.mark.parametrize("accepted", [False, True])
@pytest.mark.parametrize("owner", ["successor", "waiting", "retired"])
@pytest.mark.parametrize("lost_after", ["check", "flush"])
@pytest.mark.parametrize("cut", list(CUTS))
def test_a_resume_that_loses_the_message_between_its_check_and_its_write_writes_nothing(
    pg_conn: Connection, flask_app: Flask, cut: str, lost_after: str, owner: str, accepted: bool, held: bool,
    options: dict,
) -> None:
    """An attempt can stall after a check for longer than cleanup waits, so the write checks the claim itself."""
    if cut == "text" and (not held or lost_after == "flush"):
        pytest.skip("the answer goes on, and one that ends normally is saved as it is")
    if options and cut not in ("pause", "approval"):
        pytest.skip("only a pause ends another way there")
    result = _cut_resume(
        pg_conn, flask_app, cut, owner=owner, accepted=accepted, held=held, lost_after=lost_after, **options
    )

    assert result["seen"]["taken"]
    assert result["whole_journal"] == result["seen"]["journal"]
    for kept in ("status", "response", "tool_calls"):
        assert result["message"][kept] == result["seen"]["message"][kept]
    assert result["state"] == result["seen"]["state"]
    assert "tool_calls_pending" not in [event["type"] for event in result["sent"]]


@pytest.mark.parametrize("owner", ["later_turn", "later_over"])
@pytest.mark.parametrize("cut", ["reported", "stopped", "client_gone"])
def test_a_later_questions_pause_takes_the_row_and_not_the_message(
    pg_conn: Connection, flask_app: Flask, cut: str, owner: str,
) -> None:
    """A conversation has one pause row; a question asked meanwhile can take it while this answer still runs."""
    result = _cut_resume(pg_conn, flask_app, cut, owner=owner)

    assert (result["message"]["status"], result["message"]["response"]) == ("complete", HELD["answer"])
    assert result["journal"][-1]["event_type"] == "end"


@pytest.mark.parametrize("cut", ["pause", "approval"])
def test_a_resumed_turn_that_pauses_after_a_later_question_did_leaves_it_the_row(
    pg_conn: Connection, flask_app: Flask, cut: str,
) -> None:
    """The later question waits on its pause; the older turn is over, as when the question comes after its pause."""
    result = _cut_resume(pg_conn, flask_app, cut, owner="later_turn")

    assert result["state"] == result["seen"]["state"]
    assert (result["message"]["status"], result["message"]["response"]) == ("complete", HELD["answer"])
    assert result["message"]["tool_calls"][-1]["call_id"] == WAITING["call_id"]
    assert "the conversation moved on" in str(result["message"]["tool_calls"][-1])
    assert "tool_calls_pending" not in [event["type"] for event in result["sent"]]


def test_a_resumed_turn_pauses_again_once_a_later_questions_pause_is_over(pg_conn: Connection) -> None:
    turn = _paused_turn(pg_conn)
    conv, repo = turn["conversation_id"], PendingToolStateRepository(pg_conn)
    claim = repo.claim_state(conv, USER)
    _pause_later_turn(pg_conn, conv, over=True)

    with _patch_db(pg_conn):
        ContinuationService().save_state(
            conv, USER, messages=[], pending_tool_calls=[WAITING], tools_dict={}, tool_schemas=[],
            agent_config={"reserved_message_id": turn["message_id"]}, claim=(claim["id"], claim["resumed_at"]),
        )

    assert repo.load_state_any(conv, USER)["agent_config"]["reserved_message_id"] == turn["message_id"]


def test_an_answer_that_goes_on_after_a_check_is_journaled_whatever_happens_to_the_claim(
    pg_conn: Connection, flask_app: Flask,
) -> None:
    """Once the answer streams on, its pause is deleted and its message completed elsewhere: it journals to its end."""
    result = _cut_resume(pg_conn, flask_app, "text", owner="retired", lost_after="flush")

    assert "".join(event["payload"].get("answer", "") for event in result["journal"]) == HELD["answer"] + " and text"
    assert result["journal"][-1]["event_type"] == "end"


@pytest.mark.parametrize("cut", list(CUTS))
def test_the_owners_journal_has_the_saved_answer_wherever_its_client_leaves(
    pg_conn: Connection, flask_app: Flask, cut: str,
) -> None:
    """The claim check changes nothing for the attempt that has the message."""
    whole = _cut_resume(pg_conn, flask_app, cut, owner="self")
    for close_after in range(2, len(whole["sent"]) + 1):
        result = _cut_resume(pg_conn, flask_app, cut, owner="self", close_after=close_after)
        answer = "".join(event["payload"].get("answer", "") for event in result["journal"])
        if cut == "retracted":
            assert (answer, result["message"]["response"]) == ("", "Blocked.")
            continue
        assert answer == HELD["answer"] + (" and text" if cut == "text" else "")
        # A paused turn's message is written by the request that resumes it.
        if result["message"]["status"] != "streaming":
            assert result["message"]["response"] == answer


@pytest.mark.parametrize("held", [True, False])
@pytest.mark.parametrize("accepted", [False, True])
@pytest.mark.parametrize("cut", list(CUTS))
def test_a_check_that_fails_writes_nothing_and_says_what_went_wrong(
    pg_conn: Connection, flask_app: Flask, cut: str, accepted: bool, held: bool,
) -> None:
    """Without an answer from the database the attempt can't show that the message is its own, even if it still is."""
    if cut == "text" and not held:
        pytest.skip("plain text with nothing held is streamed as it comes, and ends no attempt")
    result = _cut_resume(
        pg_conn, flask_app, cut, owner="self", accepted=accepted, held=held, failing_checks=range(1, 100)
    )

    assert result["whole_journal"] == result["seen"]["journal"]
    for kept in ("status", "response", "tool_calls"):
        assert result["message"][kept] == result["seen"]["message"][kept]
    # The claim is recovery's to give back, and an accepted decision its to finish.
    assert result["state"] == result["seen"]["state"]
    assert "stale" not in json.dumps(result["sent"])
    if cut == "client_gone":
        assert [event["type"] for event in result["sent"]] == ["message_id"]
    else:
        assert result["sent"][-1]["type"] == "error"
        assert result["sent"][-1]["code"] == ("stopped" if cut == "stopped" else "server_error")


@pytest.mark.parametrize("failing", [1, 2, 3])
@pytest.mark.parametrize("cut", list(CUTS))
def test_one_failed_check_keeps_the_saved_answer_and_the_journal_alike(
    pg_conn: Connection, flask_app: Flask, cut: str, failing: int,
) -> None:
    """The next check can succeed, and the attempt then saves exactly what it journaled."""
    result = _cut_resume(pg_conn, flask_app, cut, owner="self", failing_checks=[failing])

    if result["message"]["status"] == "streaming":
        return
    if cut == "retracted" and result["message"]["response"] == "Blocked.":
        return
    answer = "".join(event["payload"].get("answer", "") for event in result["journal"])
    assert result["message"]["response"] == answer


@pytest.mark.parametrize("accepted", [False, True])
@pytest.mark.parametrize("owner", ["successor", "waiting"])
@pytest.mark.parametrize(("cut", "broken_write", "options"), [
    ("pause", "save_state", {}),
    ("approval", "save_state", {}),
    ("pause", "save_state", {"finalize_tool_pause_as_complete": True}),
    ("finished", "delete_state", {}),
])
def test_a_claim_counts_as_settled_only_once_that_is_saved(
    pg_conn: Connection, flask_app: Flask, cut: str, broken_write: str, options: dict, owner: str, accepted: bool,
) -> None:
    """The write that would have settled the pause fails, another request having it by then, and the client leaves."""
    from docsgpt.api.answer.services.continuation_service import NOT_PENDING_CODE

    def _run(**kwargs: object) -> dict:
        return _cut_resume(pg_conn, flask_app, cut, accepted=accepted, broken_write=broken_write, **options, **kwargs)

    whole = _run(owner="self")
    # The first event after that write.
    leaves_at = next(
        i for i, event in enumerate(whole["sent"], start=1) if event["type"] in ("tool_calls_pending", "id")
    )
    # Still this attempt's: its turn ends as it would have.
    assert whole["sent"][-1]["type"] == "end"
    result = _run(owner=owner, close_after=leaves_at)

    if cut == "finished":
        assert result["sent"][-1]["type"] == "id"
    else:
        # Nobody is shown a card that answers another request's pause.
        assert result["sent"][-1]["code"] == NOT_PENDING_CODE
    assert result["state"] == result["seen"]["state"]
    for kept in ("status", "response", "tool_calls"):
        assert result["message"][kept] == result["seen"]["message"][kept]
    added = result["whole_journal"][len(result["seen"]["journal"]):]
    assert not {"end", "error"} & {event["event_type"] for event in added}


def test_a_retraction_is_journaled_before_the_next_check(pg_conn: Connection, flask_app: Flask) -> None:
    """Recovery rebuilds the message from the journal, which must not show the text a guardrail took back."""
    result = _cut_resume(pg_conn, flask_app, "retracted", owner="self", failing_checks=range(2, 100))

    assert result["message"]["status"] == "streaming"
    assert "guardrail" in [event["event_type"] for event in result["journal"]]


def test_old_tab_cannot_approve_a_reused_provider_call_id(pg_conn):
    """The same provider ID on a different pause is a different decision."""
    turn = _paused_turn(pg_conn)
    conv = turn["conversation_id"]
    old = PendingToolStateRepository(pg_conn).load_state(conv, USER)
    with _patch_db(pg_conn), patch("docsgpt.events.publisher.publish_user_event"):
        service = ContinuationService()
        new = service.save_state(conv, USER, [], [{**PENDING, "arguments": {"command": "different"}}], {}, [], {})
        assert old["expires_at"] != new
        with pytest.raises(ContinuationNotPendingError):
            service.claim_state(conv, USER, ["call-5"], expires_at=old["expires_at"])
        assert service.claim_state(conv, USER, ["call-5"], expires_at=new)


def test_live_retry_survives_cleanup_and_saves_its_final_answer(pg_conn: Connection, flask_app: Flask) -> None:
    """A long retry can pass the stale-claim cutoff before its last token arrives."""
    from docsgpt.api.answer.routes.base import BaseAnswerResource
    from docsgpt.api.user.tasks import cleanup_pending_tool_state
    from docsgpt.streaming.event_replay import _check_producer_liveness
    from tests.api.answer.test_base_routes import _patch_db_session
    from tests.api.answer.test_snapshot_tail_integration import _patch_journal_session

    turn = _paused_turn(pg_conn)
    conv, mid = turn["conversation_id"], turn["message_id"]
    pg_conn.execute(text("""
        UPDATE conversation_messages SET status = 'failed',
        message_metadata = '{"resume_retryable": true, "error": "retry", "error_code": "server_error"}'
        WHERE id = :mid
    """), {"mid": mid})
    repo = PendingToolStateRepository(pg_conn)
    claim = repo.claim_state(conv, USER)
    agent = MagicMock(tool_calls=[], tool_executor=None, compression_metadata=None, compression_saved=False)

    def resume(**_kwargs: object) -> Iterator[dict]:
        """Accept the decision and keep producing text across the cleanup sweep."""
        agent.accepted_pause = ContinuationService().accept_decisions(claim["id"], claim["resumed_at"], {}, ["call-5"])
        yield {"answer": "Recovered"}
        yield {"answer": " answer."}

    agent.gen_continuation.side_effect = resume
    engine = MagicMock()
    engine.begin.side_effect = lambda: nullcontext(pg_conn)
    with (
        flask_app.app_context(),
        _patch_db_session(pg_conn),
        _patch_db(pg_conn),
        _patch_journal_session(pg_conn),
        patch("docsgpt.events.publisher.publish_user_event"),
        patch("docsgpt.background.wake.schedule_pending"),
        patch("docsgpt.monitors.secret_refs.exposed_values", return_value={}),
    ):
        stream = BaseAnswerResource().complete_stream(
            question="", agent=agent, conversation_id=conv, user_api_key=None, decoded_token={"sub": USER},
            model_id="gpt-4", should_persist=True,
            _continuation={
                "messages": [], "tools_dict": {}, "pending_tool_calls": [PENDING], "tool_actions": [],
                "reserved_message_id": mid, "request_id": "req-1", "resume_claim": (claim["id"], claim["resumed_at"]),
            },
        )
        assert "message_id" in next(stream)
        assert "Recovered" in next(stream)
        pg_conn.execute(text("""
            UPDATE pending_tool_state SET resumed_at = clock_timestamp() - interval '11 minutes'
            WHERE conversation_id = :id
        """), {"id": conv})
        with patch("docsgpt.storage.db.engine.get_engine", return_value=engine):
            cleanup = cleanup_pending_tool_state.run()
        liveness = _check_producer_liveness(mid, USER, 90)
        list(stream)

    message = _message(pg_conn, mid)
    assert message["response"] == "Recovered answer."
    assert message["status"] == "complete"
    assert cleanup["deleted"] == 0
    assert liveness is None
    assert repo.load_state_any(conv, USER) is None


def test_retiring_a_released_retryable_claim_keeps_the_partial_answer(pg_conn):
    """A retryable failure is not the turn's final outcome if it is later retired."""
    turn = _paused_turn(pg_conn)
    pg_conn.execute(text("""
        UPDATE conversation_messages SET status = 'failed',
        message_metadata = '{"resume_retryable": true, "error":"retry"}' WHERE id = :mid
    """), {"mid": turn["message_id"]})
    with _patch_db(pg_conn), patch("docsgpt.events.publisher.publish_user_event"), patch(
        "docsgpt.monitors.secret_refs.exposed_values", return_value={}
    ):
        ContinuationService().abandon_pending(turn["conversation_id"], USER)
    message = _message(pg_conn, turn["message_id"])
    assert message["status"] == "complete"
    assert message["tool_calls"][-1]["not_run"] == "moved_on"
    assert "resume_retryable" not in message["message_metadata"]


def test_generic_reconciliation_leaves_an_expired_turn_for_atomic_retirement(pg_conn):
    """An expired pause must keep its partial answer and journal until the pause sweep commits."""
    turn = _paused_turn(pg_conn)
    pg_conn.execute(text("UPDATE pending_tool_state SET expires_at = now() WHERE conversation_id = :id"),
                    {"id": turn["conversation_id"]})
    pg_conn.execute(text("UPDATE conversation_messages SET timestamp = now() - interval '1 day' WHERE id = :id"),
                    {"id": turn["message_id"]})
    pg_conn.execute(text("UPDATE tool_call_attempts SET updated_at = now() - interval '1 day' WHERE message_id = :id"),
                    {"id": turn["message_id"]})
    assert not ReconciliationRepository(pg_conn).find_and_lock_stuck_messages()
    assert not ReconciliationRepository(pg_conn).find_and_lock_executed_tool_calls()


@pytest.mark.parametrize(("exception", "sources"), [
    (RuntimeError, [{"title": "New", "text": "x" * 300}]),
    (GeneratorExit, []),
    (RuntimeError, None),
])
def test_stream_interrupted_after_acceptance_keeps_the_answer(
    pg_conn: Connection, flask_app: Flask, exception: type[BaseException], sources: list[dict] | None,
) -> None:
    """A disconnect or failure keeps the accepted answer and the latest source snapshot."""
    from docsgpt.api.answer.routes.base import BaseAnswerResource
    from docsgpt.streaming.event_replay import _check_producer_liveness, read_snapshot_lines
    from tests.api.answer.test_base_routes import _patch_db_session
    from tests.api.answer.test_snapshot_tail_integration import _patch_journal_session

    question = {"call_id": "q", "name": "ask_user", "pause_type": "awaiting_answer", "arguments": {"questions": []}}
    turn = _paused_turn(pg_conn, pending=[PENDING, question])
    conv, mid = turn["conversation_id"], turn["message_id"]
    pg_conn.execute(text("""
        UPDATE pending_tool_state
        SET agent_config = jsonb_set(agent_config::jsonb, '{retrieved_docs}', '[{"title":"Original"}]')::json
        WHERE conversation_id = :conv
    """), {"conv": conv})
    repo = PendingToolStateRepository(pg_conn)
    claimed = repo.claim_state(conv, USER)
    agent = MagicMock(tool_calls=[], tool_executor=None, compression_metadata=None, compression_saved=False)
    agent._get_truncated_tool_calls.return_value = [{"call_id": "call-5", "status": "completed", "result": "ok"}]

    def run(**kwargs):
        agent.accepted_pause = ContinuationService().accept_decisions(
            claimed["id"], claimed["resumed_at"], {"q": "Dubai"}, ["call-5"]
        )
        if sources is not None:
            yield {"sources": sources}
        yield {"answer": "So far."}
        raise exception()

    agent.gen_continuation.side_effect = run
    with flask_app.app_context(), _patch_db_session(pg_conn), _patch_db(pg_conn), patch(
        "docsgpt.monitors.secret_refs.exposed_values", return_value={}
    ), patch("docsgpt.events.publisher.publish_user_event"), patch("docsgpt.background.wake.schedule_pending") as wake:
        stream = BaseAnswerResource().complete_stream(
            question="", agent=agent, conversation_id=conv, user_api_key=None, decoded_token={"sub": USER},
            model_id="gpt-4", should_persist=True,
            _continuation={
                "messages": [], "tools_dict": {}, "pending_tool_calls": [PENDING, question], "tool_actions": [],
                "reserved_message_id": mid, "request_id": "req-1", "prior_turn": {"response": "Before. "},
            },
        )
        if exception is GeneratorExit:
            with pytest.raises(GeneratorExit):
                list(stream)
        else:
            assert "server_error" in list(stream)[-1]
        assert repo.load_state_any(conv, USER) is None
        wake.assert_called_once_with(conv)

    message = _message(pg_conn, mid)
    assert message["response"] == "Before. So far."
    assert message["sources"] == (sources if sources is not None else [{"title": "Original"}])
    assert message["status"] == "complete"
    assert [c["result"] for c in message["tool_calls"][-2:]] == ["ok", "Dubai"]
    # The live client saw the interruption. A reconnect should see the
    # recovered message finish, either in the journal or via the watchdog.
    with _patch_journal_session(pg_conn):
        lines, _, terminal = read_snapshot_lines(mid, None, USER)
        assert any("So far." in line for line in lines)
        if terminal:
            assert '"type": "end"' in lines[-1]
        else:
            assert _check_producer_liveness(mid, USER, 90) == {"type": "end"}


def test_recovery_preserves_tool_errors_after_stringification(pg_conn):
    """A failed tool result is recorded as executed but still renders as an error."""
    from docsgpt.agents.tool_executor import _mark_executed
    from docsgpt.api.answer.services.continuation_service import paused_message_view

    turn = _paused_turn(pg_conn)
    conv, mid = turn["conversation_id"], turn["message_id"]
    repo = PendingToolStateRepository(pg_conn)
    claimed = repo.claim_state(conv, USER)
    assert repo.accept_decisions(claimed["id"], claimed["resumed_at"], {}, ["call-5"])
    # The fixture uses one transaction. Match the journal's transaction timestamp.
    pg_conn.execute(text("UPDATE pending_tool_state SET resumed_at = now() WHERE conversation_id = :c"), {"c": conv})
    with patch("docsgpt.agents.tool_executor.db_session", side_effect=lambda: nullcontext(pg_conn)):
        _mark_executed(
            "call-5", "{'error': 'unavailable'}", message_id=mid, user_id=USER, result_error=True, proposed_ok=False
        )
    with patch("docsgpt.monitors.secret_refs.exposed_values", return_value={}):
        fields = paused_message_view(pg_conn, repo.load_state_any(conv, USER), "interrupted")
    assert fields["tool_calls"][-1]["status"] == "error"
    assert "unavailable" in fields["tool_calls"][-1]["result"]
    # A provider might reuse this call ID on a subsequent approval round.
    pg_conn.execute(text("UPDATE pending_tool_state SET resumed_at = clock_timestamp() WHERE conversation_id = :c"),
                    {"c": conv})
    with patch("docsgpt.monitors.secret_refs.exposed_values", return_value={}):
        later = paused_message_view(pg_conn, repo.load_state_any(conv, USER), "interrupted")
    assert "interrupted" in later["tool_calls"][-1]["result"]


@pytest.mark.fresh_db
@pytest.mark.parametrize("question", [True, False])
def test_two_tabs_race_for_the_last_minute(pg_engine, monkeypatch, question: bool) -> None:
    """Two sessions reading the same Activity deadline cannot both submit a decision."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from docsgpt.activity.now import build_now
    from docsgpt.api.answer.services.continuation_service import ResumeInProgressError
    from docsgpt.storage.db.repositories.conversations import ConversationsRepository

    monkeypatch.setattr("docsgpt.storage.db.engine._engine", pg_engine)
    monkeypatch.setattr("docsgpt.events.publisher.publish_user_event", MagicMock())
    with pg_engine.begin() as conn:
        conv = str(ConversationsRepository(conn).create(USER, "Two tabs")["id"])
    call = {"call_id": "c", "name": "ask_user", "pause_type": "awaiting_answer"} if question else PENDING
    ContinuationService().save_state(conv, USER, [], [call], {}, [], {})
    with pg_engine.begin() as conn:
        conn.execute(text("""
            UPDATE pending_tool_state SET created_at = now() - interval '71 hours 59 minutes',
                expires_at = now() - interval '71 hours 59 minutes' + (expires_at - created_at)
            WHERE conversation_id = :c
        """), {"c": conv})

    tabs = Barrier(2, timeout=15)

    def respond(tab: str) -> bool:
        """Read the row independently, then race the claim on separate connections."""
        with pg_engine.connect() as conn:
            (row,) = build_now(conn, USER)["needs_you"]
        tabs.wait()
        service = ContinuationService()
        try:
            state = service.claim_state(conv, USER, [call["call_id"]], expires_at=row["expires_at"])
        except ResumeInProgressError:
            return False
        service.accept_decisions(
            state["id"], state["resumed_at"], {"c": tab} if question else {}, [] if question else ["call-5"]
        )
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(respond, ("one", "two"))) == 1
    with pg_engine.connect() as conn:
        assert not build_now(conn, USER)["needs_you"]
        state = PendingToolStateRepository(conn).load_state_any(conv, USER)
        assert state["agent_config"]["accepted_calls"]

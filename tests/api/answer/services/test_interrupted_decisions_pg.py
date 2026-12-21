"""A worker exit must not turn a decided approval into a second invitation to run it."""

from __future__ import annotations

from contextlib import nullcontext
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import text

from docsgpt.api.answer.services.continuation_service import ContinuationService, ContinuationNotPendingError
from docsgpt.storage.db.repositories.pending_tool_state import PendingToolStateRepository
from docsgpt.storage.db.repositories.reconciliation import ReconciliationRepository
from docsgpt.storage.db.repositories.tool_call_attempts import ToolCallAttemptsRepository
from tests.api.answer.services.test_abandoned_pause_pg import PENDING, USER, _message, _patch_db, _paused_turn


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
        assert not service.release_claim(conv, USER)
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
    repo.release_claim(conv, USER)
    current = repo.claim_state(conv, USER)
    with _patch_db(pg_conn):
        service = ContinuationService()
        with pytest.raises(ContinuationNotPendingError):
            service.accept_decisions(old["id"], old["resumed_at"], {}, ["call-5"])
        service.accept_decisions(current["id"], current["resumed_at"], {}, [])
        with pytest.raises(ContinuationNotPendingError):
            service.accept_decisions(current["id"], current["resumed_at"], {}, ["call-5"])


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

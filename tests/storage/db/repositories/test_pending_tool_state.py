"""Tests for PendingToolStateRepository against a real Postgres instance."""

from __future__ import annotations

from contextlib import nullcontext
from unittest.mock import patch

import pytest
from sqlalchemy import Connection, text

from docsgpt.storage.db.repositories.conversations import (
    ConversationsRepository,
    HeartbeatState,
    MessageUpdateOutcome,
)
from docsgpt.storage.db.repositories.pending_tool_state import PendingToolStateRepository


def _conv(conn) -> dict:
    return ConversationsRepository(conn).create("user-1", "test conv")


def _repo(conn) -> PendingToolStateRepository:
    return PendingToolStateRepository(conn)


def _sample_state() -> dict:
    return {
        "messages": [{"role": "user", "content": "hello"}],
        "pending_tool_calls": [{"id": "tc-1", "name": "search"}],
        "tools_dict": {"search": {"type": "function"}},
        "tool_schemas": [{"name": "search"}],
        "agent_config": {"model_id": "gpt-4", "llm_name": "openai"},
    }


class TestSaveState:
    def test_creates_state(self, pg_conn):
        conv = _conv(pg_conn)
        repo = _repo(pg_conn)
        state = _sample_state()
        doc = repo.save_state(conv["id"], "user-1", **state)
        assert doc["user_id"] == "user-1"
        assert doc["messages"] == state["messages"]
        assert doc["pending_tool_calls"] == state["pending_tool_calls"]
        assert doc["expires_at"] is not None

    def test_upsert_replaces_existing(self, pg_conn):
        conv = _conv(pg_conn)
        repo = _repo(pg_conn)
        state = _sample_state()
        repo.save_state(conv["id"], "user-1", **state)
        state["messages"] = [{"role": "user", "content": "updated"}]
        doc2 = repo.save_state(conv["id"], "user-1", **state)
        # Same row, updated content
        assert doc2["messages"] == [{"role": "user", "content": "updated"}]

    def test_save_with_client_tools(self, pg_conn):
        conv = _conv(pg_conn)
        repo = _repo(pg_conn)
        state = _sample_state()
        state["client_tools"] = [{"name": "browser"}]
        doc = repo.save_state(conv["id"], "user-1", **state)
        assert doc["client_tools"] == [{"name": "browser"}]


class TestLoadState:
    def test_loads_existing(self, pg_conn):
        conv = _conv(pg_conn)
        repo = _repo(pg_conn)
        repo.save_state(conv["id"], "user-1", **_sample_state())
        loaded = repo.load_state(conv["id"], "user-1")
        assert loaded is not None
        assert loaded["agent_config"]["model_id"] == "gpt-4"

    def test_load_nonexistent(self, pg_conn):
        repo = _repo(pg_conn)
        assert repo.load_state("00000000-0000-0000-0000-000000000000", "u") is None


class TestDeleteState:
    def test_deletes(self, pg_conn):
        conv = _conv(pg_conn)
        repo = _repo(pg_conn)
        repo.save_state(conv["id"], "user-1", **_sample_state())
        assert repo.delete_state(conv["id"], "user-1") is True
        assert repo.load_state(conv["id"], "user-1") is None

    def test_delete_nonexistent(self, pg_conn):
        repo = _repo(pg_conn)
        assert repo.delete_state("00000000-0000-0000-0000-000000000000", "u") is False


class TestCleanupExpired:
    def test_retirement_locks_expired(self, pg_conn):
        conv = _conv(pg_conn)
        repo = _repo(pg_conn)
        # Create a state with TTL of 0 seconds (already expired)
        repo.save_state(conv["id"], "user-1", **_sample_state(), ttl_seconds=0)
        expired = repo.lock_for_retirement()
        assert len(expired) >= 1
        # Locked rows carry the keys needed to revoke a stale approval toast.
        assert any(
            str(row["conversation_id"]) == conv["id"]
            and row["user_id"] == "user-1"
            for row in expired
        )
        assert repo.load_state(conv["id"], "user-1") is None


class TestMarkResuming:
    def test_flips_pending_to_resuming(self, pg_conn):
        conv = _conv(pg_conn)
        repo = _repo(pg_conn)
        repo.save_state(conv["id"], "user-1", **_sample_state())

        flipped = repo.mark_resuming(conv["id"], "user-1")
        assert flipped is True

        loaded = repo.load_state_any(conv["id"], "user-1")
        assert loaded["status"] == "resuming"
        assert loaded["resumed_at"] is not None

    def test_noop_when_already_resuming(self, pg_conn):
        conv = _conv(pg_conn)
        repo = _repo(pg_conn)
        repo.save_state(conv["id"], "user-1", **_sample_state())
        assert repo.mark_resuming(conv["id"], "user-1") is True
        # Second call should not flip again — row is no longer 'pending'.
        assert repo.mark_resuming(conv["id"], "user-1") is False

    def test_noop_when_no_row(self, pg_conn):
        repo = _repo(pg_conn)
        assert repo.mark_resuming(
            "00000000-0000-0000-0000-000000000000", "u"
        ) is False

    def test_save_state_resets_resuming_back_to_pending(self, pg_conn):
        # A second tool pause re-saves the row; status must drop back to
        # 'pending' so a future mark_resuming can claim it.
        conv = _conv(pg_conn)
        repo = _repo(pg_conn)
        repo.save_state(conv["id"], "user-1", **_sample_state())
        repo.mark_resuming(conv["id"], "user-1")

        repo.save_state(conv["id"], "user-1", **_sample_state())
        loaded = repo.load_state(conv["id"], "user-1")
        assert loaded["status"] == "pending"
        assert loaded["resumed_at"] is None


class TestRevertStaleResuming:
    @staticmethod
    def _backdate_resumed(conn, conv_id: str, user_id: str, secs_ago: int) -> None:
        conn.execute(
            text(
                "UPDATE pending_tool_state "
                "SET resumed_at = clock_timestamp() "
                "             - make_interval(secs => :secs) "
                "WHERE conversation_id = CAST(:conv_id AS uuid) "
                "AND user_id = :user_id"
            ),
            {"secs": secs_ago, "conv_id": conv_id, "user_id": user_id},
        )

    def test_reverts_stale_rows(self, pg_conn):
        conv = _conv(pg_conn)
        repo = _repo(pg_conn)
        repo.save_state(conv["id"], "user-1", **_sample_state())
        repo.mark_resuming(conv["id"], "user-1")
        # 11 minutes ago — past 10 minute grace.
        self._backdate_resumed(pg_conn, conv["id"], "user-1", 660)

        reverted = repo.revert_stale_resuming(grace_seconds=600)
        assert reverted == 1

        loaded = repo.load_state(conv["id"], "user-1")
        assert loaded["status"] == "pending"
        assert loaded["resumed_at"] is None

    def test_leaves_fresh_resuming_alone(self, pg_conn):
        conv = _conv(pg_conn)
        repo = _repo(pg_conn)
        repo.save_state(conv["id"], "user-1", **_sample_state())
        repo.mark_resuming(conv["id"], "user-1")
        # Within grace.
        self._backdate_resumed(pg_conn, conv["id"], "user-1", 30)

        reverted = repo.revert_stale_resuming(grace_seconds=600)
        assert reverted == 0

        loaded = repo.load_state_any(conv["id"], "user-1")
        assert loaded["status"] == "resuming"

    def test_leaves_pending_alone(self, pg_conn):
        conv = _conv(pg_conn)
        repo = _repo(pg_conn)
        repo.save_state(conv["id"], "user-1", **_sample_state())
        # Never marked resuming — should not be touched.
        reverted = repo.revert_stale_resuming(grace_seconds=600)
        assert reverted == 0

        loaded = repo.load_state(conv["id"], "user-1")
        assert loaded["status"] == "pending"

    def test_restart_at_hour_24_preserves_the_original_deadline(self, pg_conn):
        """A stale claim gets back exactly the remaining 48 hours."""
        conv = _conv(pg_conn)
        repo = _repo(pg_conn)
        repo.save_state(conv["id"], "user-1", **_sample_state(), ttl_seconds=72 * 3600)
        repo.mark_resuming(conv["id"], "user-1")
        before = pg_conn.execute(text("""
            UPDATE pending_tool_state SET created_at = created_at - interval '24 hours',
                expires_at = expires_at - interval '24 hours', resumed_at = resumed_at - interval '11 minutes'
            WHERE conversation_id = :id RETURNING expires_at
        """), {"id": conv["id"]}).scalar_one()
        assert repo.revert_stale_resuming() == 1
        assert repo.load_state(conv["id"], "user-1")["expires_at"] == before.isoformat()


    @pytest.mark.parametrize("heartbeat_secs_ago, stale", [(30, False), (660, True)])
    def test_a_live_resumed_stream_keeps_its_claim_past_the_deadline(self, pg_conn, heartbeat_secs_ago, stale):
        """A resume without accepted decisions (widget, API key, client tools) can stream past the grace.

        While its message's heartbeat is fresh the claim stands: it is neither reverted nor retired as
        expired. A stale heartbeat reverts it as before, and the expired pause is then retired.
        """
        conv = _conv(pg_conn)
        repo = _repo(pg_conn)
        message_id = pg_conn.execute(
            text("""
                INSERT INTO conversation_messages (conversation_id, position, prompt, response, status, user_id,
                    timestamp, message_metadata)
                VALUES (CAST(:cid AS uuid), 0, 'p', '', 'streaming', 'user-1', clock_timestamp() - interval '1 hour',
                    jsonb_build_object('last_heartbeat_at',
                        to_jsonb(clock_timestamp() - make_interval(secs => :secs))))
                RETURNING id
            """),
            {"cid": conv["id"], "secs": heartbeat_secs_ago},
        ).scalar_one()
        state = _sample_state()
        state["agent_config"] = {**state["agent_config"], "reserved_message_id": str(message_id)}
        repo.save_state(conv["id"], "user-1", **state)
        repo.mark_resuming(conv["id"], "user-1")
        pg_conn.execute(
            text("""
                UPDATE pending_tool_state SET resumed_at = clock_timestamp() - interval '11 minutes',
                    expires_at = clock_timestamp() - interval '1 second'
                WHERE conversation_id = CAST(:id AS uuid)
            """),
            {"id": conv["id"]},
        )

        assert repo.revert_stale_resuming(grace_seconds=600) == (1 if stale else 0)
        locked = [str(row["conversation_id"]) for row in repo.lock_for_retirement()]
        assert (conv["id"] in locked) is stale
        if not stale:
            assert repo.load_state_any(conv["id"], "user-1")["status"] == "resuming"


class TestResumeRetry:
    """A retry writes the same message as the stream that gave the pause back."""

    @staticmethod
    def _released_pause(pg_conn: Connection) -> tuple[str, str]:
        """Release a claim as the failing stream does before finalizing the message."""
        conv = _conv(pg_conn)["id"]
        messages = ConversationsRepository(pg_conn)
        mid = messages.reserve_message(conv, prompt="p", placeholder_response="", status="streaming")["id"]
        repo = _repo(pg_conn)
        state = _sample_state()
        state["agent_config"]["reserved_message_id"] = mid
        state["pending_tool_calls"] = [{"call_id": "tc", "name": "search", "pause_type": "awaiting_approval"}]
        repo.save_state(conv, "user-1", **state)
        first = repo.claim_state(conv, "user-1")
        assert repo.release_claim(conv, "user-1", (first["id"], first["resumed_at"]))
        return conv, mid

    def test_delayed_failure_after_release_cannot_stop_the_next_retry(self, pg_conn: Connection) -> None:
        """Release and failure use separate transactions. A new claim can win between them."""
        conv, mid = self._released_pause(pg_conn)
        messages = ConversationsRepository(pg_conn)
        assert _repo(pg_conn).claim_state(conv, "user-1")
        messages.update_message_by_id(
            mid, {"status": "failed", "metadata": {"resume_retryable": True}}, only_if_non_terminal=True,
        )
        assert messages.heartbeat_message_state(mid) is HeartbeatState.STAMPED
        assert "resume_retryable" not in messages.get_messages(conv)[0]["metadata"]

    @pytest.mark.parametrize("crashed", [False, True])
    def test_retry_survives_cleanup_only_while_heartbeating(self, pg_conn: Connection, crashed: bool) -> None:
        """Protect both sides of acceptance, then finish normally or recover after a crash."""
        from docsgpt.api.user.tasks import cleanup_pending_tool_state

        conv, mid = self._released_pause(pg_conn)
        messages = ConversationsRepository(pg_conn)
        repo = _repo(pg_conn)
        failure = {
            "resume_retryable": True, "error": "oops", "error_code": "server_error", "error_params": {"n": 1},
            "keep": "yes",
        }
        assert messages.update_message_by_id(
            mid, {"status": "failed", "metadata": failure}, only_if_non_terminal=True,
        ) is MessageUpdateOutcome.UPDATED
        assert messages.heartbeat_message_state(mid) is HeartbeatState.TERMINAL
        assert repo.claim_state(conv, "user-1", ["wrong-call"]) is None
        assert messages.heartbeat_message_state(mid) is HeartbeatState.TERMINAL

        retry = repo.claim_state(conv, "user-1", ["tc"])
        # The ticker starts before screening the decision. A terminal result would stop it for good.
        assert messages.heartbeat_message_state(mid) is HeartbeatState.STAMPED
        current = messages.get_messages(conv)[0]
        assert current["status"] == "streaming"  # Activity and Stop use the stored status.
        assert current["metadata"].keys() == {"keep", "last_heartbeat_at"}
        assert repo.accept_decisions(retry["id"], retry["resumed_at"], {}, ["tc"])
        pg_conn.execute(text("""
            UPDATE pending_tool_state SET resumed_at = clock_timestamp() - interval '11 minutes',
                expires_at = clock_timestamp() - interval '1 second' WHERE conversation_id = :id
        """), {"id": conv})
        pg_conn.execute(text("""
            UPDATE conversation_messages SET message_metadata = jsonb_set(message_metadata,
                '{last_heartbeat_at}', to_jsonb(clock_timestamp() - interval '11 minutes')) WHERE id = :mid
        """), {"mid": mid})
        if not crashed:
            assert messages.heartbeat_message_state(mid) is HeartbeatState.STAMPED
        with patch("docsgpt.storage.db.engine.get_engine") as engine, patch(
            "docsgpt.events.publisher.publish_user_event"
        ), patch("docsgpt.background.wake.schedule_pending"), patch(
            "docsgpt.monitors.secret_refs.exposed_values", return_value={}
        ):
            engine.return_value.begin.return_value = nullcontext(pg_conn)
            assert cleanup_pending_tool_state.run() == {"reverted": 0, "deleted": int(crashed)}
        if crashed:
            assert repo.load_state_any(conv, "user-1") is None
            assert messages.get_messages(conv)[0]["metadata"]["pause_retired"] == "interrupted"
        else:
            assert repo.load_state_any(conv, "user-1")["status"] == "resuming"
            assert messages.update_message_by_id(
                mid, {"status": "complete", "response": "answer"},
                only_if_non_terminal=True, reclaim_reconciler_failed=True,
            ) is MessageUpdateOutcome.UPDATED
            assert messages.get_messages(conv)[0]["response"] == "answer"
        assert messages.heartbeat_message_state(mid) is HeartbeatState.TERMINAL

    @pytest.mark.parametrize("case", ["failed", "complete", "other_user", "other_conversation", "other_message"])
    def test_claim_leaves_unrelated_terminal_messages_alone(self, pg_conn: Connection, case: str) -> None:
        """Only a retryable failure reserved by this exact pause can become live again."""
        conv = _conv(pg_conn)["id"]
        messages = ConversationsRepository(pg_conn)
        status = "complete" if case == "complete" else "failed"
        metadata = {} if case == "failed" else {"resume_retryable": True}
        mid = messages.append_message(conv, {"status": status, "metadata": metadata})["id"]
        target = messages.append_message(conv, {})["id"] if case == "other_message" else mid
        user = "someone-else" if case == "other_user" else "user-1"
        cid = _conv(pg_conn)["id"] if case == "other_conversation" else conv
        state = _sample_state()
        state["agent_config"]["reserved_message_id"] = target
        repo = _repo(pg_conn)
        repo.save_state(cid, user, **state)
        assert repo.claim_state(cid, user)
        assert messages.heartbeat_message_state(mid) is HeartbeatState.TERMINAL
        assert messages.get_messages(conv)[0]["metadata"] == metadata


class TestReleaseClaim:
    def test_returns_a_claimed_row_to_pending(self, pg_conn):
        """A failed resume must hand the claim back immediately.

        Without this the only way back is ``revert_stale_resuming``'s 600 s
        grace, and ``load_state`` ignores ``resuming`` rows — so the paused
        turn stays resumable but invisible and the user is locked out of their
        own conversation for ten minutes.
        """
        conv = _conv(pg_conn)
        repo = _repo(pg_conn)
        repo.save_state(conv["id"], "user-1", **_sample_state())
        claim = repo.claim_state(conv["id"], "user-1")
        assert claim is not None
        assert repo.load_state(conv["id"], "user-1") is None

        assert repo.release_claim(conv["id"], "user-1", (claim["id"], claim["resumed_at"])) is True

        reclaimed = repo.load_state(conv["id"], "user-1")
        assert reclaimed is not None
        assert reclaimed["status"] == "pending"
        assert reclaimed["resumed_at"] is None
        # ...and the next resume attempt can take it straight away.
        assert repo.claim_state(conv["id"], "user-1") is not None

    def test_recovery_after_expiry_never_reopens_a_pause(self, pg_conn):
        """Neither a failed resume nor a stale claim grants a new response window."""
        repo = _repo(pg_conn)
        for stale in (False, True):
            conv_id = _conv(pg_conn)["id"]
            repo.save_state(conv_id, "user-1", **_sample_state())
            claim = repo.claim_state(conv_id, "user-1")
            assert claim is not None
            pg_conn.execute(text("""
                UPDATE pending_tool_state SET expires_at = clock_timestamp(),
                    resumed_at = CASE WHEN :stale THEN clock_timestamp() - interval '11 minutes' ELSE resumed_at END
                WHERE conversation_id = :id
            """), {"id": conv_id, "stale": stale})
            if stale:
                assert repo.revert_stale_resuming() == 1
            else:
                assert repo.release_claim(conv_id, "user-1", (claim["id"], claim["resumed_at"]))
            assert repo.claim_state(conv_id, "user-1") is None
            assert len(repo.lock_for_retirement()) == 1
            assert repo.delete_state(conv_id, "user-1")

    def test_does_not_shorten_a_healthy_ttl(self, pg_conn):
        """A failed resume must never cut short a row with time left."""
        conv = _conv(pg_conn)
        repo = _repo(pg_conn)
        repo.save_state(conv["id"], "user-1", **_sample_state())
        claim = repo.claim_state(conv["id"], "user-1")
        before = repo.load_state_any(conv["id"], "user-1")["expires_at"]

        assert repo.release_claim(conv["id"], "user-1", (claim["id"], claim["resumed_at"]))

        after = repo.load_state_any(conv["id"], "user-1")["expires_at"]
        assert after == before

    def test_noop_on_a_pending_row(self, pg_conn):
        """Only a claim can be released; a live pending row is left alone."""
        conv = _conv(pg_conn)
        repo = _repo(pg_conn)
        repo.save_state(conv["id"], "user-1", **_sample_state())
        claim = repo.claim_state(conv["id"], "user-1")
        assert repo.release_claim(conv["id"], "user-1", (claim["id"], claim["resumed_at"])) is True
        assert repo.release_claim(conv["id"], "user-1", (claim["id"], claim["resumed_at"])) is False
        assert repo.load_state(conv["id"], "user-1")["status"] == "pending"

    def test_noop_when_the_row_is_gone(self, pg_conn):
        """Must not resurrect a row another request deleted."""
        conv = _conv(pg_conn)
        repo = _repo(pg_conn)
        repo.save_state(conv["id"], "user-1", **_sample_state())
        claim = repo.claim_state(conv["id"], "user-1")
        repo.delete_state(conv["id"], "user-1")

        assert repo.release_claim(conv["id"], "user-1", (claim["id"], claim["resumed_at"])) is False
        assert repo.load_state_any(conv["id"], "user-1") is None

    def test_scoped_to_the_owning_user(self, pg_conn):
        conv = _conv(pg_conn)
        repo = _repo(pg_conn)
        repo.save_state(conv["id"], "user-1", **_sample_state())
        claim = repo.claim_state(conv["id"], "user-1")

        assert repo.release_claim(conv["id"], "someone-else", (claim["id"], claim["resumed_at"])) is False
        assert repo.load_state_any(conv["id"], "user-1")["status"] == "resuming"

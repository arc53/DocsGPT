"""Round-trip tests for ``MessageEventsRepository`` against a real
ephemeral Postgres (via the project's ``pg_engine`` fixture).

Coverage: insert ordering, read_after cursor semantics, the composite
PK rejecting duplicate (message_id, sequence_no), cascade on parent
delete.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from docsgpt.storage.db.repositories.message_events import (
    MessageEventsRepository,
)


def _seed_message(conn) -> str:
    """Create a parent conversation + message and return the message_id."""
    user_id = f"user-{uuid.uuid4().hex[:8]}"
    conv_id = uuid.uuid4()
    msg_id = uuid.uuid4()
    conn.execute(
        text("INSERT INTO users (user_id) VALUES (:u)"),
        {"u": user_id},
    )
    conn.execute(
        text(
            "INSERT INTO conversations (id, user_id, name) "
            "VALUES (:id, :u, 'test')"
        ),
        {"id": conv_id, "u": user_id},
    )
    conn.execute(
        text(
            "INSERT INTO conversation_messages (id, conversation_id, user_id, position) "
            "VALUES (:id, :c, :u, 0)"
        ),
        {"id": msg_id, "c": conv_id, "u": user_id},
    )
    return str(msg_id)


@pytest.mark.integration
class TestMessageEventsRepository:
    def test_record_and_read_after_in_order(self, pg_conn):
        message_id = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)

        repo.record(message_id, 0, "answer", {"chunk": "Hello"})
        repo.record(message_id, 1, "answer", {"chunk": " world"})
        repo.record(message_id, 2, "end", {})

        rows = list(repo.read_after(message_id))
        assert [r["sequence_no"] for r in rows] == [0, 1, 2]
        assert rows[0]["event_type"] == "answer"
        assert rows[0]["payload"] == {"chunk": "Hello"}
        assert rows[2]["event_type"] == "end"

    def test_read_after_filters_by_cursor(self, pg_conn):
        message_id = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)

        for n in range(5):
            repo.record(message_id, n, "answer", {"chunk": f"#{n}"})

        # Cursor at 1 returns sequence_no in [2, 3, 4].
        rows = list(repo.read_after(message_id, last_sequence_no=1))
        assert [r["sequence_no"] for r in rows] == [2, 3, 4]

        # Cursor None replays the whole backlog.
        rows = list(repo.read_after(message_id, last_sequence_no=None))
        assert [r["sequence_no"] for r in rows] == [0, 1, 2, 3, 4]

        # Cursor past the end returns empty.
        rows = list(repo.read_after(message_id, last_sequence_no=99))
        assert rows == []

    def test_duplicate_sequence_no_raises(self, pg_conn):
        message_id = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)

        repo.record(message_id, 0, "answer", {"chunk": "first"})
        with pytest.raises(IntegrityError):
            repo.record(message_id, 0, "answer", {"chunk": "second"})

    def test_latest_sequence_no(self, pg_conn):
        message_id = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)
        # Empty journal returns None.
        assert repo.latest_sequence_no(message_id) is None
        repo.record(message_id, 0, "answer", {"chunk": "a"})
        repo.record(message_id, 7, "answer", {"chunk": "b"})
        assert repo.latest_sequence_no(message_id) == 7

    def test_reconstruct_partial_concats_answer_and_thought(self, pg_conn):
        message_id = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)
        repo.record(message_id, 0, "message_id", {"type": "message_id"})
        repo.record(message_id, 1, "answer", {"type": "answer", "answer": "Hello"})
        repo.record(message_id, 2, "thought", {"type": "thought", "thought": "Hmm "})
        repo.record(message_id, 3, "answer", {"type": "answer", "answer": ", world"})
        repo.record(message_id, 4, "thought", {"type": "thought", "thought": "OK."})

        partial = repo.reconstruct_partial(message_id)
        assert partial["response"] == "Hello, world"
        assert partial["thought"] == "Hmm OK."
        assert partial["sources"] == []
        assert partial["tool_calls"] == []

    def test_reconstruct_partial_reads_a_structured_answer(self, pg_conn):
        """It is the turn's whole text, sent just before the row is finalized."""
        message_id = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)
        repo.record(message_id, 0, "structured_answer", {"type": "structured_answer", "answer": "{}"})

        partial = repo.reconstruct_partial(message_id)

        assert partial["response"] == "{}"
        assert partial["segments"] == [{"kind": "text", "length": 2}]

    def test_reconstruct_partial_last_wins_for_source_and_tool_calls(self, pg_conn):
        message_id = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)
        repo.record(message_id, 0, "source", {"type": "source", "source": [{"id": "a"}]})
        repo.record(message_id, 1, "tool_calls", {"type": "tool_calls", "tool_calls": [{"name": "x"}]})
        repo.record(message_id, 2, "source", {"type": "source", "source": [{"id": "a"}, {"id": "b"}]})
        repo.record(message_id, 3, "tool_calls", {"type": "tool_calls", "tool_calls": []})

        partial = repo.reconstruct_partial(message_id)
        assert partial["sources"] == [{"id": "a"}, {"id": "b"}]
        assert partial["tool_calls"] == []

    def test_reconstruct_partial_empty_journal(self, pg_conn):
        message_id = _seed_message(pg_conn)
        partial = MessageEventsRepository(pg_conn).reconstruct_partial(message_id)
        assert partial == {
            "response": "",
            "thought": "",
            "sources": [],
            "tool_calls": [],
            "segments": [],
        }

    def test_reconstruct_partial_keeps_the_order_the_parts_streamed_in(self, pg_conn):
        """A paused turn reloaded mid-way renders its tool card between its paragraphs, as it streamed."""
        message_id = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)
        repo.record(message_id, 0, "thought", {"type": "thought", "thought": "plan"})
        repo.record(message_id, 1, "answer", {"type": "answer", "answer": "I'll check. "})
        repo.record(message_id, 2, "tool_call", {"type": "tool_call", "data": {"call_id": "c1", "status": "pending"}})
        repo.record(
            message_id, 3, "tool_call", {"type": "tool_call", "data": {"call_id": "c1", "status": "completed"}}
        )
        repo.record(message_id, 4, "answer", {"type": "answer", "answer": "\n\nDone. Now 😀"})
        repo.record(
            message_id, 5, "tool_call",
            {"type": "tool_call", "data": {"call_id": "c2", "status": "awaiting_approval"}},
        )
        partial = repo.reconstruct_partial(message_id)
        assert partial["segments"] == [
            {"kind": "thought", "length": 4},
            {"kind": "text", "length": 12},
            {"kind": "tool", "call_id": "c1"},
            {"kind": "text", "length": 14},  # the emoji is two UTF-16 units
            {"kind": "tool", "call_id": "c2"},
        ]
        assert [call["status"] for call in partial["tool_calls"]] == ["completed", "awaiting_approval"]

    def test_a_retracted_stream_forgets_its_order(self, pg_conn):
        message_id = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)
        repo.record(message_id, 0, "answer", {"type": "answer", "answer": "blocked text"})
        repo.record(message_id, 1, "guardrail", {"type": "guardrail", "retract": True})
        partial = repo.reconstruct_partial(message_id, prior={"response": "before", "thought": "blocked"})
        assert partial["segments"] == []
        assert partial["response"] == partial["thought"] == ""

    def test_reconstruct_partial_includes_paused_tool_call(self, pg_conn):
        """A paused (awaiting_approval) ``tool_call`` event must surface
        in ``tool_calls`` so a conversation refresh re-renders the
        approval bar."""
        message_id = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)
        repo.record(
            message_id, 0, "tool_call",
            {
                "type": "tool_call",
                "data": {
                    "tool_name": "remote_device",
                    "call_id": "c1",
                    "action_name": "run_command",
                    "arguments": {"command": "ls"},
                    "status": "awaiting_approval",
                    "device_id": "dev_abc",
                },
            },
        )
        partial = repo.reconstruct_partial(message_id)
        assert len(partial["tool_calls"]) == 1
        tc = partial["tool_calls"][0]
        assert tc["call_id"] == "c1"
        assert tc["status"] == "awaiting_approval"
        assert tc["device_id"] == "dev_abc"

    def test_reconstruct_partial_tool_call_completed_replaces_pause(self, pg_conn):
        """Later events for the same ``call_id`` overlay earlier ones,
        so ``completed`` displaces ``awaiting_approval`` on refresh."""
        message_id = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)
        repo.record(
            message_id, 0, "tool_call",
            {
                "type": "tool_call",
                "data": {
                    "tool_name": "remote_device",
                    "call_id": "c1",
                    "status": "awaiting_approval",
                },
            },
        )
        repo.record(
            message_id, 1, "tool_call",
            {
                "type": "tool_call",
                "data": {
                    "tool_name": "remote_device",
                    "call_id": "c1",
                    "status": "completed",
                    "result": "ok",
                },
            },
        )
        partial = repo.reconstruct_partial(message_id)
        assert len(partial["tool_calls"]) == 1
        assert partial["tool_calls"][0]["status"] == "completed"
        assert partial["tool_calls"][0]["result"] == "ok"

    def test_reconstruct_partial_multiple_tool_calls_preserve_order(self, pg_conn):
        """First-seen order is preserved when multiple calls interleave."""
        message_id = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)
        repo.record(
            message_id, 0, "tool_call",
            {"type": "tool_call", "data": {"call_id": "c1", "status": "pending"}},
        )
        repo.record(
            message_id, 1, "tool_call",
            {"type": "tool_call", "data": {"call_id": "c2", "status": "pending"}},
        )
        repo.record(
            message_id, 2, "tool_call",
            {"type": "tool_call", "data": {"call_id": "c1", "status": "completed"}},
        )
        partial = repo.reconstruct_partial(message_id)
        assert [tc["call_id"] for tc in partial["tool_calls"]] == ["c1", "c2"]
        assert partial["tool_calls"][0]["status"] == "completed"
        assert partial["tool_calls"][1]["status"] == "pending"

    def test_reconstruct_partial_tool_call_overlays_bulk_tool_calls(self, pg_conn):
        """Per-call ``tool_call`` events overlay an earlier bulk
        ``tool_calls`` emit by ``call_id``."""
        message_id = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)
        repo.record(
            message_id, 0, "tool_calls",
            {
                "type": "tool_calls",
                "tool_calls": [
                    {"call_id": "c1", "status": "pending"},
                    {"call_id": "c2", "status": "pending"},
                ],
            },
        )
        repo.record(
            message_id, 1, "tool_call",
            {"type": "tool_call", "data": {"call_id": "c1", "status": "completed"}},
        )
        partial = repo.reconstruct_partial(message_id)
        assert len(partial["tool_calls"]) == 2
        by_id = {tc["call_id"]: tc for tc in partial["tool_calls"]}
        assert by_id["c1"]["status"] == "completed"
        assert by_id["c2"]["status"] == "pending"

    def test_reconstruct_partial_tool_call_skips_missing_call_id(self, pg_conn):
        """Malformed per-call events without ``call_id`` are dropped, not crashing."""
        message_id = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)
        repo.record(
            message_id, 0, "tool_call",
            {"type": "tool_call", "data": {"status": "pending"}},
        )
        repo.record(
            message_id, 1, "tool_call",
            {"type": "tool_call", "data": {"call_id": "c1", "status": "completed"}},
        )
        partial = repo.reconstruct_partial(message_id)
        assert len(partial["tool_calls"]) == 1
        assert partial["tool_calls"][0]["call_id"] == "c1"

    def test_reconstruct_partial_paused_then_empty_bulk_preserves_overlay(
        self, pg_conn
    ):
        """Realistic pause sequence: per-call ``awaiting_approval`` followed
        by an empty bulk ``tool_calls: []`` from the classic-agent
        end-of-turn yield. The empty bulk must not wipe the per-call entry.
        """
        message_id = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)
        repo.record(
            message_id, 0, "tool_call",
            {
                "type": "tool_call",
                "data": {
                    "tool_name": "remote_device",
                    "call_id": "c1",
                    "status": "awaiting_approval",
                    "device_id": "dev_abc",
                },
            },
        )
        repo.record(
            message_id, 1, "tool_calls",
            {"type": "tool_calls", "tool_calls": []},
        )
        partial = repo.reconstruct_partial(message_id)
        assert len(partial["tool_calls"]) == 1
        assert partial["tool_calls"][0]["status"] == "awaiting_approval"
        assert partial["tool_calls"][0]["device_id"] == "dev_abc"

    def test_reconstruct_partial_paused_then_bulk_other_call_preserves_overlay(
        self, pg_conn
    ):
        """A bulk emit for a different ``call_id`` must merge alongside the
        per-call awaiting_approval entry rather than wipe it.
        """
        message_id = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)
        repo.record(
            message_id, 0, "tool_call",
            {
                "type": "tool_call",
                "data": {
                    "tool_name": "remote_device",
                    "call_id": "c1",
                    "status": "awaiting_approval",
                },
            },
        )
        repo.record(
            message_id, 1, "tool_calls",
            {
                "type": "tool_calls",
                "tool_calls": [
                    {"call_id": "c2", "status": "completed"},
                ],
            },
        )
        partial = repo.reconstruct_partial(message_id)
        by_id = {tc["call_id"]: tc for tc in partial["tool_calls"]}
        assert set(by_id) == {"c1", "c2"}
        assert by_id["c1"]["status"] == "awaiting_approval"
        assert by_id["c2"]["status"] == "completed"

    def test_reconstruct_partial_completed_then_empty_bulk_preserves_overlay(
        self, pg_conn
    ):
        """A completed per-call entry survives a subsequent empty bulk emit."""
        message_id = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)
        repo.record(
            message_id, 0, "tool_call",
            {
                "type": "tool_call",
                "data": {
                    "tool_name": "remote_device",
                    "call_id": "c1",
                    "status": "completed",
                    "result": "ok",
                },
            },
        )
        repo.record(
            message_id, 1, "tool_calls",
            {"type": "tool_calls", "tool_calls": []},
        )
        partial = repo.reconstruct_partial(message_id)
        assert len(partial["tool_calls"]) == 1
        assert partial["tool_calls"][0]["status"] == "completed"
        assert partial["tool_calls"][0]["result"] == "ok"

    def test_reconstruct_partial_skips_malformed_payload(self, pg_conn):
        message_id = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)
        repo.record(message_id, 0, "answer", {"type": "answer", "answer": "good"})
        # Non-string answer field — must be ignored, not crash.
        repo.record(message_id, 1, "answer", {"type": "answer", "answer": 123})
        repo.record(message_id, 2, "answer", {"type": "answer", "answer": " more"})

        partial = repo.reconstruct_partial(message_id)
        assert partial["response"] == "good more"

    def test_cascade_on_message_delete(self, pg_conn):
        message_id = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)

        repo.record(message_id, 0, "answer", {"chunk": "x"})
        pg_conn.execute(
            text("DELETE FROM conversation_messages WHERE id = CAST(:id AS uuid)"),
            {"id": message_id},
        )
        assert list(repo.read_after(message_id)) == []

    def test_payload_default_empty_jsonb(self, pg_conn):
        message_id = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)
        repo.record(message_id, 0, "end")  # no payload
        rows = list(repo.read_after(message_id))
        assert rows[0]["payload"] == {}

    def test_record_with_list_payload_preserves_shape(self, pg_conn):
        message_id = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)
        repo.record(message_id, 0, "sources", [{"url": "a"}, {"url": "b"}])
        rows = repo.read_after(message_id)
        assert rows[0]["payload"] == [{"url": "a"}, {"url": "b"}]

    def test_record_empty_event_type_raises(self, pg_conn):
        message_id = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)
        with pytest.raises(ValueError):
            repo.record(message_id, 0, "")

    def test_record_failure_isolated_via_savepoint(self, pg_conn):
        """The shared-connection caller must use ``begin_nested`` so a
        single integrity error doesn't poison the whole transaction.
        """
        message_id = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)

        repo.record(message_id, 0, "answer", {"chunk": "first"})
        # Duplicate sequence_no — must not abort the outer transaction
        # when wrapped in a SAVEPOINT.
        try:
            with pg_conn.begin_nested():
                repo.record(message_id, 0, "answer", {"chunk": "duplicate"})
        except IntegrityError:
            pass
        # Subsequent record on the same outer transaction still works.
        repo.record(message_id, 1, "answer", {"chunk": "after"})
        rows = repo.read_after(message_id)
        assert [r["sequence_no"] for r in rows] == [0, 1]

    def test_cleanup_older_than_deletes_only_aged_rows(self, pg_conn):
        message_id = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)

        repo.record(message_id, 0, "answer", {"chunk": "stale"})
        repo.record(message_id, 1, "answer", {"chunk": "fresh"})
        # Backdate row 0 past the retention window so the janitor catches
        # it; row 1 stays at "now" and must survive.
        pg_conn.execute(
            text(
                "UPDATE message_events SET created_at = now() - interval '20 days' "
                "WHERE message_id = CAST(:id AS uuid) AND sequence_no = 0"
            ),
            {"id": message_id},
        )

        deleted = repo.cleanup_older_than(ttl_days=14)
        assert deleted == 1
        rows = list(repo.read_after(message_id))
        assert [r["sequence_no"] for r in rows] == [1]

    def test_cleanup_older_than_rejects_non_positive(self, pg_conn):
        repo = MessageEventsRepository(pg_conn)
        with pytest.raises(ValueError):
            repo.cleanup_older_than(ttl_days=0)
        with pytest.raises(ValueError):
            repo.cleanup_older_than(ttl_days=-1)

    def test_message_id_isolation(self, pg_conn):
        m1 = _seed_message(pg_conn)
        m2 = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)

        repo.record(m1, 0, "answer", {"chunk": "msg1"})
        repo.record(m2, 0, "answer", {"chunk": "msg2"})

        rows1 = list(repo.read_after(m1))
        rows2 = list(repo.read_after(m2))
        assert len(rows1) == 1 and rows1[0]["payload"] == {"chunk": "msg1"}
        assert len(rows2) == 1 and rows2[0]["payload"] == {"chunk": "msg2"}

    def test_bulk_record_inserts_all_rows_in_order(self, pg_conn):
        """``bulk_record`` is the hot-path INSERT used by
        ``BatchedJournalWriter``. All rows for one ``message_id`` land
        in one statement; ``read_after`` returns them in seq order.
        """
        msg = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)

        events = [
            (0, "answer", {"chunk": "first"}),
            (1, "answer", {"chunk": "second"}),
            (2, "answer", {"chunk": "third"}),
            (3, "end", {"type": "end"}),
        ]
        repo.bulk_record(msg, events)

        rows = list(repo.read_after(msg))
        assert [r["sequence_no"] for r in rows] == [0, 1, 2, 3]
        assert [r["event_type"] for r in rows] == ["answer", "answer", "answer", "end"]
        assert rows[0]["payload"] == {"chunk": "first"}
        assert rows[3]["payload"] == {"type": "end"}

    def test_values_json_has_no_type_for_are_stored_as_text(self, pg_conn):
        """A live frame sends such a value as its text; the journal stores the same."""
        from datetime import datetime

        msg = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)
        at = datetime(2026, 10, 29, 12, 0)

        repo.bulk_record(msg, [(0, "workflow_step", {"state_delta": {"at": at}})])
        repo.record(msg, 1, "workflow_step", {"state_delta": {"at": at}})

        rows = list(repo.read_after(msg))
        assert [r["payload"]["state_delta"]["at"] for r in rows] == [str(at), str(at)]

    def test_values_jsonb_rejects_are_stored_as_text(self, pg_conn):
        """NaN, infinities, lone surrogates and NUL would fail the jsonb cast and drop the batch."""
        msg = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)
        payload = {
            "nan": float("nan"),
            "inf": float("inf"),
            "neg": [float("-inf")],
            "text": "a\ud800b\x00c",
            "key\udfff": 1,
        }

        repo.bulk_record(msg, [(0, "workflow_step", payload)])
        repo.record(msg, 1, "workflow_step", payload)

        for row in repo.read_after(msg):
            stored = row["payload"]
            assert stored["nan"] == "NaN" and stored["inf"] == "Infinity" and stored["neg"] == ["-Infinity"]
            assert stored["text"] == "a\ufffdbc"
            assert stored["key\ufffd"] == 1

    def test_bulk_record_empty_list_is_no_op(self, pg_conn):
        msg = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)
        repo.bulk_record(msg, [])
        assert list(repo.read_after(msg)) == []

    def test_bulk_record_collision_aborts_entire_batch(self, pg_conn):
        """All-or-nothing contract: if any row in the batch collides
        on the composite PK, Postgres aborts the whole INSERT. Caller
        (``BatchedJournalWriter``) handles this by opening its own
        short-lived ``db_session`` per flush, so the surrounding
        transaction is isolated from the abort. Mirror that here by
        wrapping the failing call in ``begin_nested`` (savepoint) so
        the outer test transaction can keep running.
        """
        from sqlalchemy.exc import IntegrityError

        msg = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)
        # Seed a row at seq=1 so the bulk batch will collide on it.
        repo.record(msg, 1, "answer", {"prev": True})

        events = [
            (0, "answer", {"chunk": "a"}),
            (1, "answer", {"chunk": "b"}),  # collides with seeded row
            (2, "answer", {"chunk": "c"}),
        ]
        try:
            with pg_conn.begin_nested():
                repo.bulk_record(msg, events)
        except IntegrityError:
            pass
        else:
            pytest.fail("expected IntegrityError on duplicate seq")

        # The bulk INSERT aborted — none of the three rows landed.
        # Only the original seed row remains.
        rows = list(repo.read_after(msg))
        assert [r["sequence_no"] for r in rows] == [1]
        assert rows[0]["payload"] == {"prev": True}


@pytest.mark.integration
class TestRedactValues:
    SECRET = "whsec_0123456789abcdef"
    REF = "{{link_secret:K7QX2M}}"

    def test_a_secret_split_across_chunks_becomes_its_reference(self, pg_conn):
        message_id = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)
        chunks = ["Your secret is whsec_01", "23456789", "abcdef, and again ", "whsec_0123456789abcdef", "."]
        for seq, chunk in enumerate(chunks):
            repo.record(message_id, seq, "answer", {"type": "answer", "answer": chunk})
        repo.record(message_id, 5, "thought", {"type": "thought", "thought": "whsec_0123"})
        repo.record(message_id, 6, "thought", {"type": "thought", "thought": "456789abcdef"})
        repo.record(
            message_id, 7, "tool_call",
            {"type": "tool_call", "data": {"call_id": "c1", "result": f"secret={self.SECRET}"}},
        )
        repo.record(message_id, 8, "end", {"type": "end"})

        assert repo.redact_values(message_id, {self.SECRET: self.REF}) == 7

        partial = repo.reconstruct_partial(message_id)
        assert partial["response"] == f"Your secret is {self.REF}, and again {self.REF}."
        assert partial["thought"] == self.REF
        assert partial["tool_calls"][0]["result"] == f"secret={self.REF}"
        stored = pg_conn.execute(
            text("SELECT string_agg(payload::text, '') FROM message_events WHERE message_id = CAST(:m AS uuid)"),
            {"m": message_id},
        ).scalar()
        assert "whsec_" not in stored and "0123456789" not in stored
        rows = list(repo.read_after(message_id))
        assert rows[0]["payload"] == {"type": "answer", "answer": f"Your secret is {self.REF}"}
        assert rows[-1]["payload"] == {"type": "end"}

    def test_nothing_to_redact_changes_nothing(self, pg_conn):
        message_id = _seed_message(pg_conn)
        repo = MessageEventsRepository(pg_conn)
        repo.record(message_id, 0, "answer", {"type": "answer", "answer": "whsec_ but not the secret"})
        assert repo.redact_values(message_id, {self.SECRET: self.REF}) == 0
        assert repo.redact_values(message_id, {}) == 0
        assert list(repo.read_after(message_id))[0]["payload"]["answer"] == "whsec_ but not the secret"

"""Unit tests for ``docsgpt/streaming/message_journal.py``.

The journal hook is best-effort by contract — its failure modes are
the most important thing to lock down so a streaming hiccup never
crashes ``complete_stream``.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy.exc import IntegrityError

from docsgpt.streaming.message_journal import (
    BatchedJournalWriter,
    record_event,
)


def _integrity_error(sqlstate: str):
    """Build an ``IntegrityError`` whose ``.orig`` reports ``sqlstate``.

    Mirrors how psycopg3 surfaces a Postgres error code on the DBAPI
    exception that SQLAlchemy wraps: ``23503`` = foreign-key violation
    (the ``conversation_messages`` parent row is missing), ``23505`` =
    unique/PK collision (a duplicate ``sequence_no``).
    """
    from sqlalchemy.exc import IntegrityError

    orig = Exception("pg error")
    orig.sqlstate = sqlstate
    return IntegrityError("stmt", {}, orig)


@pytest.mark.unit
class TestRecordEvent:
    def test_invalid_args_return_false(self):
        assert record_event("", 0, "answer") is False
        assert record_event("msg-1", 0, "") is False

    def test_happy_path_writes_and_publishes(self):
        with patch(
            "docsgpt.streaming.message_journal.db_session"
        ) as mock_session, patch(
            "docsgpt.streaming.message_journal.MessageEventsRepository"
        ) as mock_repo_cls, patch(
            "docsgpt.streaming.message_journal.Topic"
        ) as mock_topic_cls:
            mock_session.return_value.__enter__.return_value = MagicMock()
            mock_repo = MagicMock()
            mock_repo_cls.return_value = mock_repo
            mock_topic = MagicMock()
            mock_topic_cls.return_value = mock_topic

            result = record_event(
                "msg-1", 5, "answer", {"type": "answer", "answer": "ok"}
            )

            assert result is True
            mock_repo.record.assert_called_once_with(
                "msg-1", 5, "answer", {"type": "answer", "answer": "ok"}
            )
            mock_topic_cls.assert_called_once_with("channel:msg-1")
            mock_topic.publish.assert_called_once()
            wire = mock_topic.publish.call_args[0][0]
            envelope = json.loads(wire)
            assert envelope["sequence_no"] == 5
            assert envelope["event_type"] == "answer"
            assert envelope["payload"] == {"type": "answer", "answer": "ok"}

    def test_publish_attempted_even_when_journal_fails(self):
        """A DB hiccup must not stop the live tail — currently-attached
        subscribers should still receive the live event so their UI is
        live even if a future reconnect's snapshot is missing this row.
        """
        with patch(
            "docsgpt.streaming.message_journal.db_session"
        ) as mock_session, patch(
            "docsgpt.streaming.message_journal.MessageEventsRepository"
        ), patch(
            "docsgpt.streaming.message_journal.Topic"
        ) as mock_topic_cls:
            mock_session.return_value.__enter__.side_effect = RuntimeError("pg down")
            mock_topic = MagicMock()
            mock_topic_cls.return_value = mock_topic

            result = record_event(
                "msg-1", 1, "answer", {"type": "answer", "answer": "x"}
            )

            assert result is False
            mock_topic.publish.assert_called_once()

    def test_publish_failure_does_not_raise(self):
        with patch(
            "docsgpt.streaming.message_journal.db_session"
        ) as mock_session, patch(
            "docsgpt.streaming.message_journal.MessageEventsRepository"
        ) as mock_repo_cls, patch(
            "docsgpt.streaming.message_journal.Topic"
        ) as mock_topic_cls:
            mock_session.return_value.__enter__.return_value = MagicMock()
            mock_repo_cls.return_value.record = MagicMock()
            mock_topic = MagicMock()
            mock_topic.publish.side_effect = RuntimeError("redis down")
            mock_topic_cls.return_value = mock_topic

            # Must not raise.
            result = record_event("msg-1", 0, "answer", {"answer": "y"})
            assert result is True  # Journal still committed.

    def test_payload_none_treated_as_empty_dict(self):
        with patch(
            "docsgpt.streaming.message_journal.db_session"
        ) as mock_session, patch(
            "docsgpt.streaming.message_journal.MessageEventsRepository"
        ) as mock_repo_cls, patch(
            "docsgpt.streaming.message_journal.Topic"
        ) as mock_topic_cls:
            mock_session.return_value.__enter__.return_value = MagicMock()
            mock_repo = MagicMock()
            mock_repo_cls.return_value = mock_repo
            mock_topic_cls.return_value = MagicMock()

            record_event("msg-1", 0, "end", None)
            mock_repo.record.assert_called_once_with("msg-1", 0, "end", {})

    def test_payload_non_dict_rejected_at_gate(self):
        """Contract: payload must be a dict (or None). Lists, strings,
        ints, and other shapes are rejected without writing or
        publishing.

        Background: the live path (``base.py::_emit``) and the replay
        path (``event_replay``) previously reconstructed non-dicts
        differently — ``{"value": payload}`` live vs.
        ``{"type": event_type}`` on replay — so a reconnecting client
        would receive a different envelope than the one originally
        streamed. Rejecting at this gate keeps the two paths
        byte-identical.
        """
        with patch(
            "docsgpt.streaming.message_journal.db_session"
        ) as mock_session, patch(
            "docsgpt.streaming.message_journal.MessageEventsRepository"
        ) as mock_repo_cls, patch(
            "docsgpt.streaming.message_journal.Topic"
        ) as mock_topic_cls:
            mock_session.return_value.__enter__.return_value = MagicMock()
            mock_repo = MagicMock()
            mock_repo_cls.return_value = mock_repo
            mock_topic = MagicMock()
            mock_topic_cls.return_value = mock_topic

            result = record_event("msg-1", 0, "end", ["unexpected", "list"])

            assert result is False
            mock_repo.record.assert_not_called()
            mock_topic.publish.assert_not_called()

    def test_integrity_error_retries_with_seq_plus_one(self):
        """Composite-PK collision on (message_id, sequence_no) is
        recovered by one retry against ``latest_sequence_no + 1`` —
        the most likely cause is a stale seq seed on a continuation
        retry, where the route read MAX(seq) from a separate
        connection before another writer committed past it.

        On success the live pubsub publish uses the retried seq so
        the journal row and the live frame agree, even though the
        caller's original POST stream still carries the pre-retry id.
        """
        from sqlalchemy.exc import IntegrityError

        # Two repo instances: one per ``with db_session()`` block.
        # repo_first.record raises IntegrityError; the readonly
        # session returns latest=7; repo_retry.record succeeds at 8.
        repo_first = MagicMock(name="repo_first")
        repo_first.record.side_effect = IntegrityError("stmt", {}, Exception())
        repo_readonly = MagicMock(name="repo_readonly")
        repo_readonly.latest_sequence_no.return_value = 7
        repo_retry = MagicMock(name="repo_retry")

        repo_instances = iter([repo_first, repo_readonly, repo_retry])

        with patch(
            "docsgpt.streaming.message_journal.db_session"
        ) as mock_session, patch(
            "docsgpt.streaming.message_journal.db_readonly"
        ) as mock_readonly, patch(
            "docsgpt.streaming.message_journal.MessageEventsRepository",
            side_effect=lambda conn: next(repo_instances),
        ), patch(
            "docsgpt.streaming.message_journal.Topic"
        ) as mock_topic_cls:
            mock_session.return_value.__enter__.return_value = MagicMock()
            mock_readonly.return_value.__enter__.return_value = MagicMock()
            mock_topic = MagicMock()
            mock_topic_cls.return_value = mock_topic

            result = record_event("msg-1", 3, "answer", {"text": "hi"})

            assert result is True
            # First INSERT attempted at the caller's seq=3.
            repo_first.record.assert_called_once_with(
                "msg-1", 3, "answer", {"text": "hi"}
            )
            # Latest probed for the retry seed.
            repo_readonly.latest_sequence_no.assert_called_once_with("msg-1")
            # Retry INSERT at latest+1 = 8.
            repo_retry.record.assert_called_once_with(
                "msg-1", 8, "answer", {"text": "hi"}
            )
            # Live publish uses the materialised seq so the wire and
            # the journal row stay in lockstep on the retry path.
            mock_topic.publish.assert_called_once()
            wire = json.loads(mock_topic.publish.call_args[0][0])
            assert wire["sequence_no"] == 8

    def test_integrity_error_retry_failure_drops_silently(self):
        """If the retry collides again (truly concurrent writers in
        lockstep) the journal write is dropped but the function still
        returns ``False`` without raising — the streaming loop must
        not be killed by a journal hiccup.
        """
        from sqlalchemy.exc import IntegrityError

        repo_first = MagicMock(name="repo_first")
        repo_first.record.side_effect = IntegrityError("stmt", {}, Exception())
        repo_readonly = MagicMock(name="repo_readonly")
        repo_readonly.latest_sequence_no.return_value = 3
        repo_retry = MagicMock(name="repo_retry")
        repo_retry.record.side_effect = IntegrityError("stmt", {}, Exception())

        repo_instances = iter([repo_first, repo_readonly, repo_retry])

        with patch(
            "docsgpt.streaming.message_journal.db_session"
        ) as mock_session, patch(
            "docsgpt.streaming.message_journal.db_readonly"
        ) as mock_readonly, patch(
            "docsgpt.streaming.message_journal.MessageEventsRepository",
            side_effect=lambda conn: next(repo_instances),
        ), patch(
            "docsgpt.streaming.message_journal.Topic"
        ) as mock_topic_cls:
            mock_session.return_value.__enter__.return_value = MagicMock()
            mock_readonly.return_value.__enter__.return_value = MagicMock()
            mock_topic = MagicMock()
            mock_topic_cls.return_value = mock_topic

            result = record_event("msg-1", 0, "answer", {"text": "hi"})

            assert result is False
            # Both INSERT attempts fired; the second raised too.
            assert repo_first.record.call_count == 1
            assert repo_retry.record.call_count == 1
            # Live publish still fires on the materialised seq path —
            # subscribers downgrade to keepalives if they were waiting
            # on this event, which is correct since the journal can't
            # serve it on a future reconnect anyway.
            mock_topic.publish.assert_called_once()

    def test_foreign_key_violation_drops_without_seq_retry(self):
        """A 23503 (foreign-key violation) means the
        ``conversation_messages`` parent row was never committed — a
        ``sequence_no`` retry can never land the row, so the write is
        dropped immediately without probing ``latest_sequence_no`` or
        re-attempting. The live publish still fires (best-effort tail).
        """
        repo_first = MagicMock(name="repo_first")
        repo_first.record.side_effect = _integrity_error("23503")
        repo_readonly = MagicMock(name="repo_readonly")
        repo_retry = MagicMock(name="repo_retry")

        repo_instances = iter([repo_first, repo_readonly, repo_retry])

        with patch(
            "docsgpt.streaming.message_journal.db_session"
        ) as mock_session, patch(
            "docsgpt.streaming.message_journal.db_readonly"
        ) as mock_readonly, patch(
            "docsgpt.streaming.message_journal.MessageEventsRepository",
            side_effect=lambda conn: next(repo_instances),
        ), patch(
            "docsgpt.streaming.message_journal.Topic"
        ) as mock_topic_cls:
            mock_session.return_value.__enter__.return_value = MagicMock()
            mock_readonly.return_value.__enter__.return_value = MagicMock()
            mock_topic = MagicMock()
            mock_topic_cls.return_value = mock_topic

            result = record_event("msg-1", 3, "answer", {"text": "hi"})

            assert result is False
            repo_first.record.assert_called_once_with(
                "msg-1", 3, "answer", {"text": "hi"}
            )
            # No seq+1 retry: the readonly probe and retry insert never run.
            mock_readonly.assert_not_called()
            repo_readonly.latest_sequence_no.assert_not_called()
            repo_retry.record.assert_not_called()
            # Live tail still gets the frame at the original seq.
            mock_topic.publish.assert_called_once()
            wire = json.loads(mock_topic.publish.call_args[0][0])
            assert wire["sequence_no"] == 3

    def test_pk_collision_still_retries_with_seq_plus_one(self):
        """An explicit 23505 (unique/PK collision) keeps the existing
        recover-by-retry behavior: probe ``latest_sequence_no`` and
        rewrite at latest+1. Regression guard pinning the FK-vs-PK split.
        """
        repo_first = MagicMock(name="repo_first")
        repo_first.record.side_effect = _integrity_error("23505")
        repo_readonly = MagicMock(name="repo_readonly")
        repo_readonly.latest_sequence_no.return_value = 7
        repo_retry = MagicMock(name="repo_retry")

        repo_instances = iter([repo_first, repo_readonly, repo_retry])

        with patch(
            "docsgpt.streaming.message_journal.db_session"
        ) as mock_session, patch(
            "docsgpt.streaming.message_journal.db_readonly"
        ) as mock_readonly, patch(
            "docsgpt.streaming.message_journal.MessageEventsRepository",
            side_effect=lambda conn: next(repo_instances),
        ), patch(
            "docsgpt.streaming.message_journal.Topic"
        ) as mock_topic_cls:
            mock_session.return_value.__enter__.return_value = MagicMock()
            mock_readonly.return_value.__enter__.return_value = MagicMock()
            mock_topic_cls.return_value = MagicMock()

            result = record_event("msg-1", 3, "answer", {"text": "hi"})

            assert result is True
            repo_readonly.latest_sequence_no.assert_called_once_with("msg-1")
            repo_retry.record.assert_called_once_with(
                "msg-1", 8, "answer", {"text": "hi"}
            )

    def test_payload_with_null_byte_stripped_before_insert(self):
        """``\\x00`` in a string value would crash JSONB INSERT — strip
        at the journal boundary so the row lands and reconnecting
        clients see the chunk.
        """
        with patch(
            "docsgpt.streaming.message_journal.db_session"
        ) as mock_session, patch(
            "docsgpt.streaming.message_journal.MessageEventsRepository"
        ) as mock_repo_cls, patch(
            "docsgpt.streaming.message_journal.Topic"
        ) as mock_topic_cls:
            mock_session.return_value.__enter__.return_value = MagicMock()
            mock_repo = MagicMock()
            mock_repo_cls.return_value = mock_repo
            mock_topic_cls.return_value = MagicMock()

            record_event(
                "msg-1", 0, "answer", {"answer": "hel\x00lo", "type": "answer"}
            )

            mock_repo.record.assert_called_once_with(
                "msg-1", 0, "answer", {"answer": "hello", "type": "answer"}
            )

    def test_payload_with_nested_null_bytes_stripped_recursively(self):
        """Strip walks nested dicts and lists — and string keys, to be
        safe against an LLM emitting structured data with NULs.
        """
        with patch(
            "docsgpt.streaming.message_journal.db_session"
        ) as mock_session, patch(
            "docsgpt.streaming.message_journal.MessageEventsRepository"
        ) as mock_repo_cls, patch(
            "docsgpt.streaming.message_journal.Topic"
        ) as mock_topic_cls:
            mock_session.return_value.__enter__.return_value = MagicMock()
            mock_repo = MagicMock()
            mock_repo_cls.return_value = mock_repo
            mock_topic_cls.return_value = MagicMock()

            record_event(
                "msg-1",
                0,
                "answer",
                {
                    "outer": {"inner\x00key": "a\x00b"},
                    "items": ["x\x00y", {"k": "v\x00"}],
                    "clean": "ok",
                },
            )

            mock_repo.record.assert_called_once_with(
                "msg-1",
                0,
                "answer",
                {
                    "outer": {"innerkey": "ab"},
                    "items": ["xy", {"k": "v"}],
                    "clean": "ok",
                },
            )

    def test_payload_without_null_bytes_unchanged(self):
        """Common-case: no NUL, no allocation churn — payload passed
        through identically.
        """
        with patch(
            "docsgpt.streaming.message_journal.db_session"
        ) as mock_session, patch(
            "docsgpt.streaming.message_journal.MessageEventsRepository"
        ) as mock_repo_cls, patch(
            "docsgpt.streaming.message_journal.Topic"
        ) as mock_topic_cls:
            mock_session.return_value.__enter__.return_value = MagicMock()
            mock_repo = MagicMock()
            mock_repo_cls.return_value = mock_repo
            mock_topic_cls.return_value = MagicMock()

            payload = {"a": "1", "nested": {"b": [1, 2, "three"]}}
            record_event("msg-1", 0, "answer", payload)

            mock_repo.record.assert_called_once_with(
                "msg-1", 0, "answer", payload
            )


@pytest.mark.unit
class TestBatchedJournalWriter:
    """``BatchedJournalWriter`` amortizes per-emit PG commits.

    Tests cover the four flush triggers (size, time, lifecycle,
    explicit), the bulk→per-row IntegrityError fallback, and the
    live-publish-stays-synchronous invariant.
    """

    def _patch_io(self):
        """Standard patch set: stub PG sessions and Redis pubsub.

        Returns a tuple ``(session_cm, readonly_cm, repo_factory, topic)``.
        The repo_factory is a list — each ``MessageEventsRepository(...)``
        call inside the writer pops one element off the front. Tests
        push fakes onto it before triggering the path that needs them.
        """
        from unittest.mock import patch as _patch

        session_cm = _patch("docsgpt.streaming.message_journal.db_session")
        readonly_cm = _patch(
            "docsgpt.streaming.message_journal.db_readonly"
        )
        repo_cls = _patch(
            "docsgpt.streaming.message_journal.MessageEventsRepository"
        )
        topic_cls = _patch("docsgpt.streaming.message_journal.Topic")
        return session_cm, readonly_cm, repo_cls, topic_cls

    def test_size_trigger_flushes_at_batch_size(self):
        """Buffer reaches ``batch_size`` → one bulk_record call covers
        all rows; publishes fire after the bulk commit, one per row.
        """
        session_cm, readonly_cm, repo_cls_p, topic_cls_p = self._patch_io()
        with session_cm as mock_session, readonly_cm, repo_cls_p as mock_repo_cls, topic_cls_p as mock_topic_cls:
            mock_session.return_value.__enter__.return_value = MagicMock()
            mock_repo = MagicMock()
            mock_repo_cls.return_value = mock_repo
            mock_topic = MagicMock()
            mock_topic_cls.return_value = mock_topic

            writer = BatchedJournalWriter(
                "msg-1", batch_size=3, batch_interval_ms=10_000
            )
            # First two records: buffered, no bulk_record yet, no publish.
            writer.record(0, "answer", {"text": "a"})
            writer.record(1, "answer", {"text": "b"})
            mock_repo.bulk_record.assert_not_called()
            mock_topic.publish_all.assert_not_called()
            # Third record: triggers a size-based flush.
            writer.record(2, "answer", {"text": "c"})
            mock_repo.bulk_record.assert_called_once()
            args = mock_repo.bulk_record.call_args
            assert args.args[0] == "msg-1"
            buffered = args.args[1]
            assert len(buffered) == 3
            assert [seq for seq, _, _ in buffered] == [0, 1, 2]
            # Publishes fire after the bulk commit, one per row in order.
            mock_topic.publish_all.assert_called_once()
            published_seqs = [
                json.loads(wire)["sequence_no"]
                for wire in mock_topic.publish_all.call_args.args[0]
            ]
            assert published_seqs == [0, 1, 2]

    def test_time_trigger_flushes_after_interval(self):
        """When the elapsed time since the last flush exceeds
        ``batch_interval_ms``, the next ``record()`` flushes — even if
        the buffer is well below ``batch_size``. Drives reconnect
        visibility for slow producers.
        """
        session_cm, readonly_cm, repo_cls_p, topic_cls_p = self._patch_io()
        with session_cm as mock_session, readonly_cm, repo_cls_p as mock_repo_cls, topic_cls_p as mock_topic_cls, patch(
            "docsgpt.streaming.message_journal.time.monotonic"
        ) as mock_mono:
            mock_session.return_value.__enter__.return_value = MagicMock()
            mock_repo = MagicMock()
            mock_repo_cls.return_value = mock_repo
            mock_topic_cls.return_value = MagicMock()

            # First call from __init__ at t=0; subsequent calls drive
            # the time-trigger check inside ``_should_flush``.
            #   t=0.000  → __init__ snapshots last_flush
            #   t=0.001  → record(0) — 1ms elapsed → no flush
            #   t=0.001  → after record, last_flush snapshot when flush called (n/a)
            #   t=0.200  → record(1) — 200ms elapsed → flush
            #   t=0.200  → flush updates last_flush
            mock_mono.side_effect = iter([0.000, 0.001, 0.200, 0.200])

            writer = BatchedJournalWriter(
                "msg-1", batch_size=100, batch_interval_ms=100
            )
            writer.record(0, "answer", {"text": "a"})
            mock_repo.bulk_record.assert_not_called()
            writer.record(1, "answer", {"text": "b"})
            mock_repo.bulk_record.assert_called_once()

    def test_close_drains_remaining_buffer(self):
        """``close()`` is the lifecycle flush — at end of stream every
        buffered event must commit before the writer goes silent.
        Idempotent so it's safe in multiple finally clauses.
        """
        session_cm, readonly_cm, repo_cls_p, topic_cls_p = self._patch_io()
        with session_cm as mock_session, readonly_cm, repo_cls_p as mock_repo_cls, topic_cls_p as mock_topic_cls:
            mock_session.return_value.__enter__.return_value = MagicMock()
            mock_repo = MagicMock()
            mock_repo_cls.return_value = mock_repo
            mock_topic_cls.return_value = MagicMock()

            writer = BatchedJournalWriter(
                "msg-1", batch_size=100, batch_interval_ms=100_000
            )
            writer.record(0, "answer", {"text": "a"})
            writer.record(1, "end", {"type": "end"})
            mock_repo.bulk_record.assert_not_called()

            writer.close()
            mock_repo.bulk_record.assert_called_once()
            assert len(mock_repo.bulk_record.call_args.args[1]) == 2

            # Second close is a no-op.
            writer.close()
            assert mock_repo.bulk_record.call_count == 1

    def test_discard_writes_nothing_buffered_or_later(self):
        """Another stream has the message by then, and the journal is keyed by the message alone."""
        session_cm, readonly_cm, repo_cls_p, topic_cls_p = self._patch_io()
        with session_cm, readonly_cm, repo_cls_p as mock_repo_cls, topic_cls_p:
            writer = BatchedJournalWriter("msg-1", batch_size=100, batch_interval_ms=100_000)
            writer.record(0, "answer", {"text": "stale"})
            writer.discard()
            assert writer.record(1, "error", {"type": "error"}) is False
            writer.flush()
            writer.close()
            mock_repo_cls.return_value.bulk_record.assert_not_called()

    @pytest.mark.parametrize("held_for", [0, 1, 2])
    def test_every_write_checks_the_claim_first(self, held_for):
        """The batch, its rows one by one, and a renumbered row: whichever finds the claim gone writes nothing."""
        session_cm, readonly_cm, repo_cls_p, topic_cls_p = self._patch_io()
        collision = IntegrityError("insert", {}, Exception("duplicate key"))
        checks = iter([True] * held_for + [False] * 5)
        with session_cm, readonly_cm, repo_cls_p as repo_cls, topic_cls_p as topic, patch(
            "docsgpt.streaming.message_journal.PendingToolStateRepository"
        ) as claims:
            claims.return_value.holds_claim.side_effect = lambda *_claim: next(checks)
            repo = repo_cls.return_value
            repo.bulk_record.side_effect = repo.record.side_effect = collision
            repo.latest_sequence_no.return_value = 4
            writer = BatchedJournalWriter("msg-1", batch_size=100, batch_interval_ms=100_000)
            writer.fence(("pause-1", "2026-01-01"))
            writer.record(0, "answer", {"text": "stale"})
            writer.record(1, "answer", {"text": "stale"})
            writer.flush()

            assert writer.lost
            assert repo.bulk_record.call_count + repo.record.call_count == held_for
            assert writer.record(2, "end", {"type": "end"}) is False
            writer.close()
            assert repo.bulk_record.call_count + repo.record.call_count == held_for
            topic.return_value.publish.assert_not_called()
            topic.return_value.publish_all.assert_not_called()

    def test_a_lifted_fence_is_not_checked(self):
        session_cm, readonly_cm, repo_cls_p, topic_cls_p = self._patch_io()
        with session_cm, readonly_cm, repo_cls_p as repo_cls, topic_cls_p, patch(
            "docsgpt.streaming.message_journal.PendingToolStateRepository"
        ) as claims:
            writer = BatchedJournalWriter("msg-1", batch_size=100, batch_interval_ms=100_000)
            writer.fence(("pause-1", "2026-01-01"))
            writer.fence(None)
            writer.record(0, "answer", {"text": "mine"})
            writer.flush()
            claims.return_value.holds_claim.assert_not_called()
            repo_cls.return_value.bulk_record.assert_called_once()

    @pytest.mark.parametrize("held_for", [0, 1])
    def test_a_single_event_checks_the_claim_too(self, held_for):
        session_cm, readonly_cm, repo_cls_p, topic_cls_p = self._patch_io()
        checks = iter([True] * held_for + [False])
        with session_cm, readonly_cm, repo_cls_p as repo_cls, topic_cls_p as topic, patch(
            "docsgpt.streaming.message_journal.PendingToolStateRepository"
        ) as claims:
            claims.return_value.holds_claim.side_effect = lambda *_claim: next(checks)
            repo = repo_cls.return_value
            repo.record.side_effect = IntegrityError("insert", {}, Exception("duplicate key"))
            repo.latest_sequence_no.return_value = 4
            assert record_event("msg-1", 0, "end", {"type": "end"}, claim=("pause-1", "2026-01-01")) is False
            assert repo.record.call_count == held_for
            topic.return_value.publish.assert_not_called()

    def test_record_after_close_returns_false(self):
        """Writing past ``close()`` must not silently land in a stale
        buffer — return False so the caller's flow surfaces the bug.
        """
        session_cm, readonly_cm, repo_cls_p, topic_cls_p = self._patch_io()
        with session_cm as mock_session, readonly_cm, repo_cls_p as mock_repo_cls, topic_cls_p as mock_topic_cls:
            mock_session.return_value.__enter__.return_value = MagicMock()
            mock_repo_cls.return_value = MagicMock()
            mock_topic_cls.return_value = MagicMock()

            writer = BatchedJournalWriter("msg-1", batch_size=100)
            writer.close()
            assert writer.record(0, "answer", {"text": "a"}) is False

    def test_record_rejects_non_dict_payload(self):
        """Same contract as ``record_event``: non-dict payloads are
        rejected to keep live and replay paths byte-identical.
        """
        session_cm, readonly_cm, repo_cls_p, topic_cls_p = self._patch_io()
        with session_cm as mock_session, readonly_cm, repo_cls_p as mock_repo_cls, topic_cls_p as mock_topic_cls:
            mock_session.return_value.__enter__.return_value = MagicMock()
            mock_repo_cls.return_value = MagicMock()
            mock_topic = MagicMock()
            mock_topic_cls.return_value = mock_topic

            writer = BatchedJournalWriter("msg-1")
            assert writer.record(0, "answer", ["bad", "list"]) is False
            # Nothing publishes either — the gate fires before the wire.
            mock_topic.publish_all.assert_not_called()

    def test_bulk_collision_falls_back_to_per_row(self):
        """Bulk INSERT fails with IntegrityError → writer retries each
        row individually via the legacy ``record_event`` retry path,
        so a single colliding seq doesn't drop the whole batch.
        """
        from sqlalchemy.exc import IntegrityError

        session_cm, readonly_cm, repo_cls_p, topic_cls_p = self._patch_io()
        with session_cm as mock_session, readonly_cm as mock_readonly, repo_cls_p as mock_repo_cls, topic_cls_p as mock_topic_cls:
            mock_session.return_value.__enter__.return_value = MagicMock()
            mock_readonly.return_value.__enter__.return_value = MagicMock()

            # First call: bulk_record raises. Subsequent calls: per-row
            # record succeeds. Use a single fake whose first
            # ``bulk_record`` call raises and whose ``record`` succeeds.
            bulk_repo = MagicMock(name="bulk_repo")
            bulk_repo.bulk_record.side_effect = IntegrityError(
                "stmt", {}, Exception()
            )
            per_row_repo = MagicMock(name="per_row_repo")
            # MessageEventsRepository(conn) is called once per session
            # opened. Bulk path = 1; per-row fallback = 2 rows × 1 each.
            mock_repo_cls.side_effect = [bulk_repo, per_row_repo, per_row_repo]

            mock_topic_cls.return_value = MagicMock()

            writer = BatchedJournalWriter("msg-1", batch_size=2)
            writer.record(0, "answer", {"text": "a"})
            writer.record(1, "answer", {"text": "b"})

            bulk_repo.bulk_record.assert_called_once()
            # Per-row fallback wrote each row in its own session.
            assert per_row_repo.record.call_count == 2
            assert per_row_repo.record.call_args_list[0].args[1] == 0
            assert per_row_repo.record.call_args_list[1].args[1] == 1

    def test_bulk_foreign_key_violation_drops_batch_without_per_row(self):
        """A 23503 (foreign-key violation) on the bulk INSERT means the
        whole batch references a ``conversation_messages`` parent that
        doesn't exist — every per-row retry would FK-fail too. The
        batch is dropped once without the per-row fallback (no latest
        probe, no re-attempts, no publish), and the buffer is cleared.
        """
        session_cm, readonly_cm, repo_cls_p, topic_cls_p = self._patch_io()
        with session_cm as mock_session, readonly_cm as mock_readonly, repo_cls_p as mock_repo_cls, topic_cls_p as mock_topic_cls:
            mock_session.return_value.__enter__.return_value = MagicMock()
            mock_readonly.return_value.__enter__.return_value = MagicMock()

            bulk_repo = MagicMock(name="bulk_repo")
            bulk_repo.bulk_record.side_effect = _integrity_error("23503")
            per_row_repo = MagicMock(name="per_row_repo")
            mock_repo_cls.side_effect = [bulk_repo, per_row_repo]

            mock_topic = MagicMock()
            mock_topic_cls.return_value = mock_topic

            writer = BatchedJournalWriter("msg-1", batch_size=2)
            writer.record(0, "answer", {"text": "a"})
            writer.record(1, "answer", {"text": "b"})

            bulk_repo.bulk_record.assert_called_once()
            # No per-row fallback: the parent is missing for the whole batch.
            mock_readonly.assert_not_called()
            per_row_repo.record.assert_not_called()
            mock_topic.publish_all.assert_not_called()
            # Buffer cleared so close() is a no-op and memory stays bounded.
            assert writer._buffer == []

    def test_missing_parent_is_latched_after_the_first_failure(self, caplog):
        """One WARN per stream, not one per flush.

        A parent row deleted mid-stream (retry/edit truncation) never comes
        back, so every later flush FK-fails identically. Un-latched, a single
        3.5-minute research stream logged 342 identical WARNs in production
        and was that day's entire WARN volume.
        """
        import logging

        session_cm, readonly_cm, repo_cls_p, topic_cls_p = self._patch_io()
        with session_cm as mock_session, readonly_cm, repo_cls_p as mock_repo_cls, topic_cls_p as mock_topic_cls:
            mock_session.return_value.__enter__.return_value = MagicMock()
            repo = MagicMock(name="repo")
            repo.bulk_record.side_effect = _integrity_error("23503")
            mock_repo_cls.return_value = repo
            mock_topic_cls.return_value = MagicMock()

            writer = BatchedJournalWriter("msg-1", batch_size=1)
            with caplog.at_level(
                logging.WARNING, logger="docsgpt.streaming.message_journal"
            ):
                for seq in range(25):
                    writer.record(seq, "answer", {"text": "x"})

        warnings = [
            r for r in caplog.records
            if "no conversation_messages row" in r.getMessage()
        ]
        assert len(warnings) == 1, (
            f"expected a single latched warning, got {len(warnings)}"
        )
        # And it stopped hitting the DB after the first failure.
        assert repo.bulk_record.call_count == 1

    def test_record_returns_false_once_parent_is_known_missing(self):
        session_cm, readonly_cm, repo_cls_p, topic_cls_p = self._patch_io()
        with session_cm as mock_session, readonly_cm, repo_cls_p as mock_repo_cls, topic_cls_p as mock_topic_cls:
            mock_session.return_value.__enter__.return_value = MagicMock()
            repo = MagicMock(name="repo")
            repo.bulk_record.side_effect = _integrity_error("23503")
            mock_repo_cls.return_value = repo
            mock_topic_cls.return_value = MagicMock()

            writer = BatchedJournalWriter("msg-1", batch_size=1)

            assert writer.record(0, "answer", {"text": "a"}) is True
            assert writer.record(1, "answer", {"text": "b"}) is False

    def test_bulk_collision_23505_still_falls_back_to_per_row(self):
        """An explicit 23505 (unique/PK collision) keeps the per-row
        fallback — the parent exists, only a ``sequence_no`` collided.
        Regression guard for the FK-vs-PK split at the bulk boundary.
        """
        session_cm, readonly_cm, repo_cls_p, topic_cls_p = self._patch_io()
        with session_cm as mock_session, readonly_cm as mock_readonly, repo_cls_p as mock_repo_cls, topic_cls_p as mock_topic_cls:
            mock_session.return_value.__enter__.return_value = MagicMock()
            mock_readonly.return_value.__enter__.return_value = MagicMock()

            bulk_repo = MagicMock(name="bulk_repo")
            bulk_repo.bulk_record.side_effect = _integrity_error("23505")
            per_row_repo = MagicMock(name="per_row_repo")
            mock_repo_cls.side_effect = [bulk_repo, per_row_repo, per_row_repo]

            mock_topic_cls.return_value = MagicMock()

            writer = BatchedJournalWriter("msg-1", batch_size=2)
            writer.record(0, "answer", {"text": "a"})
            writer.record(1, "answer", {"text": "b"})

            bulk_repo.bulk_record.assert_called_once()
            assert per_row_repo.record.call_count == 2

    def test_flush_clears_buffer_even_on_total_failure(self):
        """A flush that fails with a non-IntegrityError exception must
        still clear the buffer — leaving rows would grow memory
        unbounded across the remainder of the stream. Degraded UX
        (missing snapshot rows) beats runaway memory.
        """
        session_cm, readonly_cm, repo_cls_p, topic_cls_p = self._patch_io()
        with session_cm as mock_session, readonly_cm, repo_cls_p as mock_repo_cls, topic_cls_p as mock_topic_cls:
            mock_session.return_value.__enter__.return_value = MagicMock()
            mock_repo = MagicMock()
            mock_repo.bulk_record.side_effect = RuntimeError("PG gone")
            mock_repo_cls.return_value = mock_repo
            mock_topic_cls.return_value = MagicMock()

            writer = BatchedJournalWriter("msg-1", batch_size=2)
            writer.record(0, "answer", {"text": "a"})
            writer.record(1, "answer", {"text": "b"})
            # Bulk failed, but the buffer is cleared so a subsequent
            # close() is a no-op and memory stays bounded.
            assert writer._buffer == []
            writer.close()
            # Only the one flush we forced — no double-attempt on
            # close after the buffer was already drained.
            assert mock_repo.bulk_record.call_count == 1

    def test_record_does_not_publish_synchronously(self):
        """Regression guard: ``record()`` must not publish before the
        journal INSERT commits. Buffering an event with no flush yet
        means zero pubsub frames on the wire — otherwise a reconnect
        snapshot could miss a row that subscribers already received.
        """
        session_cm, readonly_cm, repo_cls_p, topic_cls_p = self._patch_io()
        with session_cm as mock_session, readonly_cm, repo_cls_p as mock_repo_cls, topic_cls_p as mock_topic_cls:
            mock_session.return_value.__enter__.return_value = MagicMock()
            mock_repo_cls.return_value = MagicMock()
            mock_topic = MagicMock()
            mock_topic_cls.return_value = mock_topic

            writer = BatchedJournalWriter("msg-1", batch_size=100)
            for i in range(5):
                writer.record(i, "answer", {"text": str(i)})
            mock_topic.publish_all.assert_not_called()

    def test_flush_publishes_each_buffered_event_after_bulk_insert_in_order(
        self,
    ):
        """Happy path: flush issues one bulk INSERT, then publishes each
        buffered frame in the order it was recorded.
        """
        session_cm, readonly_cm, repo_cls_p, topic_cls_p = self._patch_io()
        with session_cm as mock_session, readonly_cm, repo_cls_p as mock_repo_cls, topic_cls_p as mock_topic_cls:
            mock_session.return_value.__enter__.return_value = MagicMock()
            mock_repo = MagicMock()
            mock_repo_cls.return_value = mock_repo
            mock_topic = MagicMock()
            mock_topic_cls.return_value = mock_topic

            writer = BatchedJournalWriter(
                "msg-1", batch_size=100, batch_interval_ms=100_000
            )
            for i in range(4):
                writer.record(i, "answer", {"text": str(i)})
            mock_topic.publish_all.assert_not_called()

            writer.flush()
            mock_repo.bulk_record.assert_called_once()
            mock_topic.publish_all.assert_called_once()
            published_seqs = [
                json.loads(wire)["sequence_no"]
                for wire in mock_topic.publish_all.call_args.args[0]
            ]
            assert published_seqs == [0, 1, 2, 3]

    def test_flush_bulk_exception_drops_both_row_and_publish(self):
        """Non-IntegrityError from bulk_record → both the journal row
        and the live publish are dropped together. Matches the
        publish_user_event "drop live publish when durable write fails"
        contract.
        """
        session_cm, readonly_cm, repo_cls_p, topic_cls_p = self._patch_io()
        with session_cm as mock_session, readonly_cm, repo_cls_p as mock_repo_cls, topic_cls_p as mock_topic_cls:
            mock_session.return_value.__enter__.return_value = MagicMock()
            mock_repo = MagicMock()
            mock_repo.bulk_record.side_effect = RuntimeError("PG gone")
            mock_repo_cls.return_value = mock_repo
            mock_topic = MagicMock()
            mock_topic_cls.return_value = mock_topic

            writer = BatchedJournalWriter("msg-1", batch_size=2)
            writer.record(0, "answer", {"text": "a"})
            writer.record(1, "answer", {"text": "b"})

            mock_repo.bulk_record.assert_called_once()
            mock_topic.publish_all.assert_not_called()

    def test_flush_per_row_publishes_on_commit_skips_on_persistent_drop(self):
        """IntegrityError-after-retry path: per-row fallback publishes
        each row that lands in PG (including those rewritten at
        latest+1), and skips publish for any row dropped after the
        retry collision.
        """
        from sqlalchemy.exc import IntegrityError

        session_cm, readonly_cm, repo_cls_p, topic_cls_p = self._patch_io()
        with session_cm as mock_session, readonly_cm as mock_readonly, repo_cls_p as mock_repo_cls, topic_cls_p as mock_topic_cls:
            mock_session.return_value.__enter__.return_value = MagicMock()
            mock_readonly.return_value.__enter__.return_value = MagicMock()

            # Bulk attempt collides. Per-row: row 0 commits at its seq;
            # row 1 collides, readonly probe returns latest=9, retry at
            # 10 collides too → dropped without publish.
            bulk_repo = MagicMock(name="bulk_repo")
            bulk_repo.bulk_record.side_effect = IntegrityError(
                "stmt", {}, Exception()
            )
            row0_repo = MagicMock(name="row0_repo")
            row1_first_repo = MagicMock(name="row1_first_repo")
            row1_first_repo.record.side_effect = IntegrityError(
                "stmt", {}, Exception()
            )
            row1_readonly_repo = MagicMock(name="row1_readonly_repo")
            row1_readonly_repo.latest_sequence_no.return_value = 9
            row1_retry_repo = MagicMock(name="row1_retry_repo")
            row1_retry_repo.record.side_effect = IntegrityError(
                "stmt", {}, Exception()
            )
            mock_repo_cls.side_effect = [
                bulk_repo,
                row0_repo,
                row1_first_repo,
                row1_readonly_repo,
                row1_retry_repo,
            ]

            mock_topic = MagicMock()
            mock_topic_cls.return_value = mock_topic

            writer = BatchedJournalWriter("msg-1", batch_size=2)
            writer.record(0, "answer", {"text": "a"})
            writer.record(1, "answer", {"text": "b"})

            # Only row 0 publishes — row 1 was dropped after the retry
            # collision, so no live frame reaches the wire for it.
            assert mock_topic.publish.call_count == 1
            wire = json.loads(mock_topic.publish.call_args[0][0])
            assert wire["sequence_no"] == 0
            assert wire["payload"] == {"text": "a"}

    def test_record_strips_null_bytes_before_buffer(self):
        """Null-byte sanitization applies at the writer boundary too —
        otherwise a NUL-bearing chunk would land in the buffer, the
        bulk INSERT would fail with ``DataError``, and the per-row
        fallback would re-attempt the same broken row. Strip at the
        gate so the buffered tuple is JSONB-safe.
        """
        session_cm, readonly_cm, repo_cls_p, topic_cls_p = self._patch_io()
        with session_cm as mock_session, readonly_cm, repo_cls_p as mock_repo_cls, topic_cls_p as mock_topic_cls:
            mock_session.return_value.__enter__.return_value = MagicMock()
            mock_repo = MagicMock()
            mock_repo_cls.return_value = mock_repo
            mock_topic_cls.return_value = MagicMock()

            writer = BatchedJournalWriter("msg-1", batch_size=2)
            writer.record(0, "answer", {"answer": "hel\x00lo"})
            writer.record(
                1, "answer", {"nested": {"k\x00": ["a\x00b", "ok"]}}
            )

            mock_repo.bulk_record.assert_called_once()
            buffered = mock_repo.bulk_record.call_args.args[1]
            assert buffered[0][2] == {"answer": "hello"}
            assert buffered[1][2] == {"nested": {"k": ["ab", "ok"]}}


@pytest.mark.unit
class TestBackgroundWrites:
    """The stream's thread hands batches to the writer's thread and never waits for them itself."""

    @pytest.fixture()
    def journal(self, monkeypatch):
        """The journal on a real thread, over a database whose writes wait for ``release``."""
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from types import SimpleNamespace

        state = SimpleNamespace(
            batches=[], published=[], threads=set(), started=threading.Event(), release=threading.Event()
        )

        def bulk_record(message_id, pending):
            state.threads.add(threading.current_thread())
            state.started.set()
            assert state.release.wait(5)
            state.batches.append([seq for seq, _, _ in pending])

        module = "docsgpt.streaming.message_journal"
        monkeypatch.setattr(f"{module}.ThreadPoolExecutor", ThreadPoolExecutor)
        monkeypatch.setattr(f"{module}.db_session", MagicMock())
        monkeypatch.setattr(f"{module}.MessageEventsRepository", lambda conn: MagicMock(bulk_record=bulk_record))
        monkeypatch.setattr(
            f"{module}.Topic",
            lambda name: MagicMock(
                publish_all=lambda wires: state.published.extend(json.loads(w)["sequence_no"] for w in wires)
            ),
        )
        yield state
        state.release.set()

    def test_record_returns_while_the_database_is_still_writing(self, journal):
        import threading

        writer = BatchedJournalWriter("msg-1", batch_size=2, batch_interval_ms=60_000)
        for seq in range(5):
            assert writer.record(seq, "answer", {"answer": str(seq)})
        assert journal.started.wait(5)
        assert journal.batches == []

        journal.release.set()
        writer.close()

        assert [seq for batch in journal.batches for seq in batch] == [0, 1, 2, 3, 4]
        assert journal.published == [0, 1, 2, 3, 4]
        assert threading.current_thread() not in journal.threads

    def test_an_event_that_arrives_during_a_write_is_written_without_another_event(self, journal):
        """The last event before a long tool call must not wait for the call to end."""
        import time

        writer = BatchedJournalWriter("msg-1", batch_size=2, batch_interval_ms=60_000)
        writer.record(0, "answer", {})
        writer.record(1, "answer", {})
        assert journal.started.wait(5)
        writer.record(2, "tool_call", {})
        journal.release.set()

        deadline = time.monotonic() + 5
        while journal.published != [0, 1, 2] and time.monotonic() < deadline:
            time.sleep(0.005)
        assert journal.published == [0, 1, 2]
        writer.close()

    def test_a_full_buffer_makes_the_stream_wait(self, journal, monkeypatch):
        import threading

        monkeypatch.setattr("docsgpt.streaming.message_journal.MAX_BUFFERED_EVENTS", 3)
        writer = BatchedJournalWriter("msg-1", batch_size=1, batch_interval_ms=60_000)
        writer.record(0, "answer", {})
        assert journal.started.wait(5)

        def fill():
            for seq in range(1, 4):
                writer.record(seq, "answer", {})

        stream = threading.Thread(target=fill)
        stream.start()
        stream.join(0.1)
        assert stream.is_alive()

        journal.release.set()
        stream.join(5)
        assert not stream.is_alive()
        writer.close()
        assert journal.published == [0, 1, 2, 3]

    def test_start_flush_writes_without_waiting(self, journal):
        writer = BatchedJournalWriter("msg-1", batch_size=100, batch_interval_ms=60_000)
        writer.start_flush()  # nothing buffered
        writer.record(0, "answer", {})
        writer.start_flush()
        assert journal.started.wait(5)
        assert journal.batches == []
        journal.release.set()
        writer.flush()
        assert journal.batches == [[0]]

    def test_without_a_background_the_event_is_written_when_record_returns(self, journal):
        import threading

        journal.release.set()
        writer = BatchedJournalWriter("msg-1", batch_size=1, background=False)
        writer.record(0, "answer", {})
        assert journal.batches == [[0]]
        assert journal.threads == {threading.current_thread()}

    def test_writes_itself_when_no_thread_can_be_started(self, journal, monkeypatch):
        journal.release.set()
        executor = MagicMock()
        executor.submit.side_effect = RuntimeError("cannot schedule new futures after shutdown")
        monkeypatch.setattr("docsgpt.streaming.message_journal.ThreadPoolExecutor", lambda **kwargs: executor)
        writer = BatchedJournalWriter("msg-1", batch_size=1)
        writer.record(0, "answer", {})
        writer.record(1, "answer", {})
        assert journal.batches == [[0], [1]]

    def test_an_unexpected_error_on_the_thread_does_not_stop_later_writes(self, journal, monkeypatch, caplog):
        journal.release.set()
        writer = BatchedJournalWriter("msg-1", batch_size=1)
        real = writer._write
        monkeypatch.setattr(writer, "_write", MagicMock(side_effect=ValueError("boom")))
        writer.record(0, "answer", {})
        writer.flush()
        assert "write failed" in caplog.text
        monkeypatch.setattr(writer, "_write", real)
        writer.record(1, "answer", {})
        writer.close()
        assert journal.batches == [[1]]


@pytest.mark.unit
class TestPublishBatch:
    def _write(self, topic, **encode):
        module = "docsgpt.streaming.message_journal"
        with patch(f"{module}.db_session"), patch(f"{module}.MessageEventsRepository"), patch(
            f"{module}.Topic", return_value=topic
        ):
            writer = BatchedJournalWriter("msg-1", batch_size=10)
            for seq in range(3):
                writer.record(seq, "answer", {})
            if not encode:
                writer.close()
                return
            with patch(f"{module}.encode_pubsub_message", **encode):
                writer.close()

    def test_a_frame_that_cannot_be_encoded_does_not_drop_the_others(self):
        topic = MagicMock()
        self._write(topic, side_effect=["a", TypeError("not serialisable"), "c"])
        topic.publish_all.assert_called_once_with(["a", "c"])

    def test_a_failed_publish_does_not_raise(self, caplog):
        self._write(MagicMock(publish_all=MagicMock(side_effect=RuntimeError("redis down"))))
        assert "publish failed" in caplog.text


@pytest.mark.unit
class TestSoftTimeLimit:
    """Celery raises the limit once, wherever the task's thread is; a write must not swallow it."""

    @pytest.fixture()
    def journal(self, monkeypatch):
        """An in-memory journal; ``interrupt`` names the step that raises the limit, once."""
        from types import SimpleNamespace

        module = "docsgpt.streaming.message_journal"
        state = SimpleNamespace(rows={}, published=[], interrupt=None, read_error=None)

        def limit(step):
            if state.interrupt == step:
                state.interrupt = None
                raise SoftTimeLimitExceeded()

        def insert(events):
            numbers = [seq for seq, _, _ in events]
            if len(set(numbers)) < len(numbers) or state.rows.keys() & set(numbers):
                raise IntegrityError("", {}, Exception())
            state.rows.update({seq: (kind, json.loads(json.dumps(payload))) for seq, kind, payload in events})

        def bulk_record(message_id, events):
            limit("bulk insert")
            insert(events)
            limit("bulk commit")

        def record(message_id, seq, kind, payload):
            limit(f"insert {seq}")
            insert([(seq, kind, payload)])
            limit(f"commit {seq}")

        def read_after(message_id, last):
            if state.read_error:
                raise state.read_error
            return [
                {"sequence_no": seq, "event_type": kind, "payload": payload}
                for seq, (kind, payload) in sorted(state.rows.items()) if seq > last
            ]

        def encode(message_id, seq, kind, payload):
            limit(f"encode {seq}")
            return (seq, payload)

        def publish_all(wires):
            limit("publish")
            state.published.extend(wires)

        def publish(wire):
            limit(f"publish {wire[0]}")
            state.published.append(wire)

        repository = SimpleNamespace(
            bulk_record=bulk_record, record=record, read_after=read_after,
            latest_sequence_no=lambda message_id: max(state.rows, default=None),
        )
        for session in ("db_session", "db_readonly"):
            manager = MagicMock()
            manager.return_value.__exit__.return_value = False
            monkeypatch.setattr(f"{module}.{session}", manager)
        monkeypatch.setattr(f"{module}.MessageEventsRepository", lambda conn: repository)
        monkeypatch.setattr(f"{module}.encode_pubsub_message", encode)
        monkeypatch.setattr(
            f"{module}.Topic", lambda name: SimpleNamespace(publish=publish, publish_all=publish_all)
        )
        return state

    def _interrupted_write(self, journal, step):
        journal.interrupt = step
        writer = BatchedJournalWriter("msg-1", background=False)
        for seq, text in enumerate(("a", "b")):
            # A tuple is stored as a list, and still is the same event.
            writer.record(seq, "answer", {"answer": text, "parts": (seq,)})
        with pytest.raises(SoftTimeLimitExceeded):
            writer.flush()
        assert not writer._writing
        return writer

    @pytest.mark.parametrize("step", ["bulk insert", "bulk commit", "encode 1", "publish"])
    def test_the_batch_is_written_and_published_once_more(self, journal, step):
        writer = self._interrupted_write(journal, step)
        writer.close()
        assert [payload["answer"] for _, payload in journal.rows.values()] == ["a", "b"]
        assert [seq for seq, _ in journal.published] == [0, 1]

    @pytest.mark.parametrize("step", [
        "insert 0", "insert 1", "commit 1", "insert 2", "commit 2", "encode 1", "publish 1",
    ])
    def test_a_renumbered_batch_goes_on_where_it_stopped(self, journal, step):
        """Another run's event holds number 0, so the batch is written row by row from 1."""
        journal.rows[0] = ("answer", {"answer": "earlier"})
        writer = self._interrupted_write(journal, step)
        writer.close()
        assert [payload["answer"] for _, payload in journal.rows.values()] == ["earlier", "a", "b"]
        assert {payload["answer"] for _, payload in journal.published} == {"a", "b"}

    def test_a_batch_that_cannot_be_checked_is_dropped_not_repeated(self, journal):
        writer = self._interrupted_write(journal, "bulk commit")
        journal.read_error = RuntimeError("database down")
        writer.close()
        assert sorted(journal.rows) == [0, 1]

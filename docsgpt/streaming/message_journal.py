"""Per-yield journal write for the chat-stream snapshot+tail pattern.

``record_event`` inserts into ``message_events`` and publishes to
``channel:{message_id}``. Both are best-effort; the INSERT commits
before the publish so a fast reconnect sees the row. See
``docs/content/Deploying/Troubleshooting/sse-notifications.mdx``.
"""

from __future__ import annotations

import contextvars
import json
import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Optional

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import Connection
from sqlalchemy.exc import IntegrityError

from docsgpt.storage.db.repositories.message_events import (
    MessageEventsRepository,
)
from docsgpt.storage.db.repositories.pending_tool_state import PendingToolStateRepository
from docsgpt.storage.db.serialization import wire_safe
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.streaming.broadcast_channel import Topic
from docsgpt.streaming.event_replay import encode_pubsub_message
from docsgpt.streaming.keys import message_topic_name
from docsgpt.utils import strip_null_bytes as _strip_null_bytes

logger = logging.getLogger(__name__)


# Tunables for ``BatchedJournalWriter``. A streaming answer emits ~100s
# of ``answer`` chunks per response; without batching, that's one PG
# transaction per yield in the WSGI thread. With these defaults, ~10x
# fewer commits at the cost of a ≤100ms reconnect-visibility lag for
# any event still sitting in the buffer.
DEFAULT_BATCH_SIZE = 16
DEFAULT_BATCH_INTERVAL_MS = 100
# Events that may wait behind a write before the stream waits for it too, so a
# slow database can't grow the buffer without bound.
MAX_BUFFERED_EVENTS = 512


# NUL stripping lives in ``docsgpt.utils.strip_null_bytes`` (shared
# with the conversation-finalize, activity-log, tool_call_attempts, and
# attachments write lanes); imported above as ``_strip_null_bytes``.


# Postgres SQLSTATE for a foreign-key violation. ``message_events`` has
# an FK to ``conversation_messages(id)``, so a 23503 means that parent
# row was never committed — the event can't be journaled and a
# ``sequence_no`` retry is pointless churn. A 23505 (PK collision), by
# contrast, is recoverable by rewriting at a fresh seq.
_FK_VIOLATION_SQLSTATE = "23503"


def _is_foreign_key_violation(exc: IntegrityError) -> bool:
    """Return ``True`` when ``exc`` wraps a Postgres FK violation (23503).

    ``IntegrityError.orig`` is the underlying driver error, which carries
    the SQLSTATE on ``.sqlstate`` (psycopg3) or ``.pgcode`` (psycopg2).
    When neither is present (an error we can't classify) this returns
    ``False`` so the caller keeps its existing seq-retry behavior.
    """
    orig = getattr(exc, "orig", None)
    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    return sqlstate == _FK_VIOLATION_SQLSTATE


def _holds(conn: Connection, claim: Optional[tuple[str, str]], message_id: str) -> bool:
    """Whether what this transaction writes is still the claiming attempt's to write (always, without a claim).

    The claimed row stays locked until the transaction ends, so nobody can
    take the claim between this answer and the write.
    """
    return claim is None or PendingToolStateRepository(conn).holds_claim(*claim, message_id)


def record_event(
    message_id: str,
    sequence_no: int,
    event_type: str,
    payload: Optional[dict[str, Any]] = None,
    *,
    claim: Optional[tuple[str, str]] = None,
) -> bool:
    """Journal one SSE event and publish it live. Best-effort.

    ``payload`` must be a ``dict`` or ``None`` (non-dicts are dropped so
    live and replay envelopes stay byte-identical). With ``claim``, the event
    of a resumed turn is neither written nor published once another request
    has its message (see :meth:`BatchedJournalWriter.fence`). Returns ``True``
    when the journal INSERT committed. Never raises.
    """
    if not message_id or not event_type:
        logger.warning(
            "record_event called without message_id/event_type "
            "(message_id=%r, event_type=%r)",
            message_id,
            event_type,
        )
        return False

    if payload is None:
        materialised_payload: dict[str, Any] = {}
    elif isinstance(payload, dict):
        materialised_payload = _strip_null_bytes(payload)
    else:
        logger.warning(
            "record_event called with non-dict payload "
            "(message_id=%s seq=%s type=%s payload_type=%s) — dropping",
            message_id,
            sequence_no,
            event_type,
            type(payload).__name__,
        )
        return False

    journal_committed = False
    # The seq we actually managed to write. Diverges from
    # ``sequence_no`` only on the IntegrityError-retry path below.
    materialised_seq = sequence_no
    try:
        # Short-lived per-event transaction. Critical for visibility:
        # the reconnect endpoint reads the journal from a separate
        # connection and only sees committed rows.
        with db_session() as conn:
            if not _holds(conn, claim, message_id):
                return False
            MessageEventsRepository(conn).record(
                message_id, sequence_no, event_type, materialised_payload
            )
        journal_committed = True
    except IntegrityError as exc:
        if _is_foreign_key_violation(exc):
            # No ``conversation_messages`` parent row — the event
            # references a message that was never committed. A
            # ``sequence_no`` retry can't fix that, so log the real
            # cause and drop instead of churning the readonly probe +
            # retry (which would just FK-fail again).
            logger.warning(
                "record_event: no conversation_messages row for "
                "message_id=%s (foreign-key violation); dropping "
                "(seq=%s type=%s). The parent message row must be "
                "committed before its events are journaled.",
                message_id,
                sequence_no,
                event_type,
            )
        else:
            # Composite-PK collision on (message_id, sequence_no). Most
            # likely cause is a stale ``latest_sequence_no`` seed on a
            # continuation retry — the route read MAX(seq) from a
            # separate connection before another writer committed past
            # it. Look up the live latest and retry once with latest+1
            # so the event is not silently lost. Bounded to a single
            # retry — if two writers keep racing in lockstep the
            # route-level retry will converge them across attempts.
            try:
                with db_readonly() as conn:
                    latest = MessageEventsRepository(conn).latest_sequence_no(
                        message_id
                    )
                materialised_seq = (latest if latest is not None else -1) + 1
                with db_session() as conn:
                    if not _holds(conn, claim, message_id):
                        return False
                    MessageEventsRepository(conn).record(
                        message_id,
                        materialised_seq,
                        event_type,
                        materialised_payload,
                    )
                journal_committed = True
                logger.info(
                    "record_event: collision at seq=%s recovered → wrote at "
                    "seq=%s message_id=%s type=%s",
                    sequence_no,
                    materialised_seq,
                    message_id,
                    event_type,
                )
            except IntegrityError:
                # Second collision under the same retry — give up and
                # log. The route's nonlocal counter will continue at
                # ``sequence_no+1`` on the next emit; the next call may
                # land cleanly past the contended window.
                logger.warning(
                    "record_event: IntegrityError persists after seq+1 "
                    "retry; dropping. message_id=%s original_seq=%s "
                    "retry_seq=%s type=%s",
                    message_id,
                    sequence_no,
                    materialised_seq,
                    event_type,
                )
            except Exception:
                logger.exception(
                    "record_event: retry path failed unexpectedly "
                    "(message_id=%s seq=%s type=%s)",
                    message_id,
                    sequence_no,
                    event_type,
                )
    except Exception:
        logger.exception(
            "message_events INSERT failed: message_id=%s seq=%s type=%s",
            message_id,
            sequence_no,
            event_type,
        )

    try:
        # Publish using ``materialised_seq`` so the live pubsub frame
        # matches the journal row that other clients will snapshot on
        # reconnect. The original POST stream's SSE ``id:`` still
        # carries the caller's ``sequence_no`` — a reconnect from that
        # client will receive the same event at ``materialised_seq``
        # on the snapshot, which is a benign duplicate (the slice's
        # ``max_replayed_seq`` advances past it). No-collision case:
        # ``materialised_seq == sequence_no`` and this is identical to
        # the prior behaviour.
        wire = encode_pubsub_message(
            message_id, materialised_seq, event_type, materialised_payload
        )
        Topic(message_topic_name(message_id)).publish(wire)
    except Exception:
        logger.exception(
            "channel:%s publish failed: seq=%s type=%s",
            message_id,
            materialised_seq,
            event_type,
        )

    return journal_committed


class BatchedJournalWriter:
    """Per-stream journal writer that batches PG INSERTs.

    One writer per ``message_id``; ``record()`` buffers events and starts a
    write on size/time triggers. The write runs on the writer's own thread, so
    the stream sends its next chunk without waiting for Postgres and Redis.
    Writes never overlap: events that arrive during one go out right after it,
    in order. ``flush()`` and ``close()`` return once everything is written;
    a turn must be flushed before its row turns terminal, or a client that
    reconnects then is told the turn ended without its last events.

    With ``background=False`` the stream waits for each write, so what the
    client has seen can be rebuilt from the journal if the process dies.

    Pubsub publishes fire only after the INSERT commits. On
    ``IntegrityError`` falls back to per-row writes.
    """

    def __init__(
        self,
        message_id: str,
        *,
        batch_size: int = DEFAULT_BATCH_SIZE,
        batch_interval_ms: int = DEFAULT_BATCH_INTERVAL_MS,
        background: bool = True,
    ) -> None:
        self._message_id = message_id
        self._batch_size = batch_size
        self._batch_interval_ms = batch_interval_ms
        self._buffer: list[tuple[int, str, dict[str, Any]]] = []
        self._last_flush_mono_ms = time.monotonic() * 1000.0
        self._background = background
        self._closed = False
        self._executor: Optional[ThreadPoolExecutor] = None
        self._writer: Optional[Future] = None
        # Guards the buffer and ``_writing``, which the stream and the writer
        # thread share.
        self._lock = threading.Lock()
        self._writing = False
        # The buffer starts with a batch whose write was cut short.
        self._interrupted = False
        # Latched once the parent row is found to be gone. A deleted parent
        # never returns, so every subsequent write would FK-fail identically.
        self._parent_missing = False
        # The resume claim a write needs, and whether one found it gone.
        self._claim: Optional[tuple[str, str]] = None
        self.lost = False

    def fence(self, claim: Optional[tuple[str, str]]) -> None:
        """Write only while ``claim`` is held, from here on; None lifts that.

        A stream that resumes a pause can stall for so long that cleanup takes
        it for dead and another request resumes the same message. Each write
        checks the claim in its own transaction, so a stall before it can't put
        this stream's events among the other's. A write that finds the claim
        gone drops everything and sets ``lost``.

        Args:
            claim: The pause's row id and ``resumed_at``, as claimed.
        """
        self._claim = claim

    def _lose(self) -> None:
        logger.info("BatchedJournalWriter: another request has message_id=%s; dropping its events", self._message_id)
        self.lost = True
        self.discard()

    def record(
        self,
        sequence_no: int,
        event_type: str,
        payload: Optional[dict[str, Any]] = None,
    ) -> bool:
        """Buffer one event; maybe start a write. Publish happens after journal commit."""
        if self.lost:
            return False
        if self._closed:
            logger.warning(
                "BatchedJournalWriter.record after close: "
                "message_id=%s seq=%s type=%s",
                self._message_id,
                sequence_no,
                event_type,
            )
            return False
        if self._parent_missing:
            # Parent row deleted mid-stream; nothing can be replayed and no
            # future write can succeed. Already logged once by ``flush``.
            return False
        if not event_type:
            logger.warning(
                "BatchedJournalWriter.record without event_type: "
                "message_id=%s seq=%s",
                self._message_id,
                sequence_no,
            )
            return False
        if payload is None:
            materialised: dict[str, Any] = {}
        elif isinstance(payload, dict):
            materialised = _strip_null_bytes(payload)
        else:
            # Same contract as ``record_event`` — non-dict payloads
            # are rejected so the live and replay paths can't diverge
            # on envelope reconstruction.
            logger.warning(
                "BatchedJournalWriter.record with non-dict payload: "
                "message_id=%s seq=%s type=%s payload_type=%s — dropping",
                self._message_id,
                sequence_no,
                event_type,
                type(payload).__name__,
            )
            return False

        with self._lock:
            self._buffer.append((sequence_no, event_type, materialised))
            start = not self._writing and self._should_flush()
            if start:
                self._writing = True
            full = len(self._buffer) >= MAX_BUFFERED_EVENTS
        if start:
            self._start_writer()
        elif full:
            self.flush()
        return True

    def _start_writer(self) -> None:
        """Write what is buffered, on the writer's thread if there is to be one."""
        if not self._background:
            self._write_buffered()
            return
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="journal")
        try:
            self._writer = self._executor.submit(contextvars.copy_context().run, self._write_buffered)
        except RuntimeError:  # shutting down, or out of threads
            self._write_buffered()

    def _write_buffered(self) -> None:
        """Write batches until the buffer is empty.

        Until empty, not just once: an event that arrived during a write may be
        the last before a long tool call, and a reconnecting client must see it.
        """
        try:
            while pending := self._take_buffer():
                try:
                    self._write(pending)
                except SoftTimeLimitExceeded:
                    # What of it was committed is found out when it is written again.
                    with self._lock:
                        self._buffer[:0] = pending
                        self._interrupted = True
                    raise
        except BaseException:
            with self._lock:
                self._writing = False
            raise

    def _not_journaled(
        self, repository: MessageEventsRepository, pending: list[tuple[int, str, dict[str, Any]]]
    ) -> list[tuple[int, str, dict[str, Any]]]:
        """The events of an interrupted batch that its write did not commit."""
        rows = repository.read_after(self._message_id, min(seq for seq, _, _ in pending) - 1)
        journaled = {row["sequence_no"]: (row["event_type"], row["payload"]) for row in rows}
        return [
            (seq, event_type, payload)
            for seq, event_type, payload in pending
            # As stored: a payload read back from JSON has lists for tuples and string keys.
            if journaled.get(seq) != (event_type, json.loads(json.dumps(wire_safe(payload))))
        ]

    def _take_buffer(self) -> list[tuple[int, str, dict[str, Any]]]:
        """Empty the buffer and restart the batch interval; an empty one ends the writer's run."""
        with self._lock:
            pending, self._buffer = self._buffer, []
            self._last_flush_mono_ms = time.monotonic() * 1000.0
            if not pending or self._parent_missing:
                self._writing = False
                return []
            return pending

    def _should_flush(self) -> bool:
        if len(self._buffer) >= self._batch_size:
            return True
        elapsed_ms = (time.monotonic() * 1000.0) - self._last_flush_mono_ms
        return elapsed_ms >= self._batch_interval_ms and len(self._buffer) > 0

    def start_flush(self) -> None:
        """Start writing what is buffered, without waiting: a ``flush()`` that follows waits less."""
        with self._lock:
            start = bool(self._buffer) and not self._writing
            if start:
                self._writing = True
        if start:
            self._start_writer()

    def flush(self) -> None:
        """Wait for the writer thread, then commit what is still buffered. Best-effort."""
        writer, self._writer = self._writer, None
        if writer is not None:
            try:
                writer.result()
            except Exception:
                logger.exception("BatchedJournalWriter: write failed for message_id=%s", self._message_id)
        self._write_buffered()

    def _write(self, pending: list[tuple[int, str, dict[str, Any]]]) -> None:
        """Commit ``pending`` to PG and publish it.

        Tries one bulk INSERT first; on ``IntegrityError`` (composite
        PK collision — typically a stale continuation seed) falls back
        to per-row ``record_event`` so one bad seq doesn't drop the
        rest of the batch. A batch that fails is dropped, never put back —
        a journaled event missing from a snapshot is degraded UX, but a
        runaway buffer is corruption. Celery's soft time limit is not a failed
        write: it is raised once, for the task to end on, so it goes through.
        """
        missing = pending
        try:
            with db_session() as conn:
                if not _holds(conn, self._claim, self._message_id):
                    self._lose()
                    return
                repository = MessageEventsRepository(conn)
                if self._interrupted and pending:
                    missing = self._not_journaled(repository, pending)
                    self._interrupted = False
                repository.bulk_record(self._message_id, missing)
        except IntegrityError as exc:
            if _is_foreign_key_violation(exc):
                # The parent ``conversation_messages`` row is gone. In
                # production this means the row was DELETED out from under a
                # still-running stream — ``truncate_after`` on a retry or an
                # edited question removes the row a live (or paused) stream
                # still owns, and ``message_events`` cascades with it.
                #
                # It never comes back, so latch: one WARN for the stream, then
                # stop re-attempting and stop re-logging. Un-latched, a single
                # 3.5-minute research stream produced 342 identical WARNs and
                # was the entire WARN volume for the day.
                self._parent_missing = True
                logger.warning(
                    "BatchedJournalWriter: no conversation_messages row "
                    "for message_id=%s (foreign-key violation); dropping "
                    "%d event(s) and all further events for this stream. "
                    "The parent row was deleted while the stream was still "
                    "running (retry/edit truncation) or never committed.",
                    self._message_id,
                    len(pending),
                )
                return
            logger.info(
                "BatchedJournalWriter: bulk INSERT collided for "
                "message_id=%s n=%d; falling back to per-row writes",
                self._message_id,
                len(pending),
            )
            # Committed before an interruption, but not published then.
            for event in [event for event in pending if event not in missing]:
                self._publish(*event)
            pending[:] = missing
            self._flush_per_row(pending)
            return
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            logger.exception(
                "BatchedJournalWriter: bulk INSERT failed for "
                "message_id=%s n=%d; events dropped from journal",
                self._message_id,
                len(pending),
            )
            return

        # Bulk INSERT committed — publish the frames in order. Best-effort:
        # one frame that can't be encoded must not poison the rest.
        wires = []
        for seq, event_type, payload in pending:
            try:
                wires.append(encode_pubsub_message(self._message_id, seq, event_type, payload))
            except SoftTimeLimitExceeded:
                raise
            except Exception:
                logger.exception("channel:%s encode failed: seq=%s type=%s", self._message_id, seq, event_type)
        try:
            Topic(message_topic_name(self._message_id)).publish_all(wires)
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            logger.exception("channel:%s publish failed: n=%d", self._message_id, len(wires))

    def _flush_per_row(
        self, pending: list[tuple[int, str, dict[str, Any]]]
    ) -> None:
        """Per-row fallback after a bulk collision. Publishes after each commit.

        Takes each event off ``pending`` once it is done with, and keeps the
        number it is written under there, so an interrupted batch can go on.
        """
        while pending:
            seq, event_type, payload = pending[0]
            committed_seq: Optional[int] = None
            try:
                with db_session() as conn:
                    if not _holds(conn, self._claim, self._message_id):
                        self._lose()
                        return
                    MessageEventsRepository(conn).record(
                        self._message_id, seq, event_type, payload
                    )
                committed_seq = seq
            except IntegrityError:
                try:
                    with db_readonly() as conn:
                        latest = MessageEventsRepository(
                            conn
                        ).latest_sequence_no(self._message_id)
                    retry_seq = (latest if latest is not None else -1) + 1
                    pending[0] = (retry_seq, event_type, payload)
                    with db_session() as conn:
                        if not _holds(conn, self._claim, self._message_id):
                            self._lose()
                            return
                        MessageEventsRepository(conn).record(
                            self._message_id, retry_seq, event_type, payload
                        )
                    committed_seq = retry_seq
                except IntegrityError:
                    logger.warning(
                        "BatchedJournalWriter: IntegrityError persists "
                        "after seq+1 retry; dropping. message_id=%s "
                        "original_seq=%s type=%s",
                        self._message_id,
                        seq,
                        event_type,
                    )
                except SoftTimeLimitExceeded:
                    raise
                except Exception:
                    logger.exception(
                        "BatchedJournalWriter: per-row retry failed "
                        "(message_id=%s seq=%s type=%s)",
                        self._message_id,
                        seq,
                        event_type,
                    )
            except SoftTimeLimitExceeded:
                raise
            except Exception:
                logger.exception(
                    "BatchedJournalWriter: per-row INSERT failed "
                    "(message_id=%s seq=%s type=%s)",
                    self._message_id,
                    seq,
                    event_type,
                )

            if committed_seq is not None:
                self._publish(committed_seq, event_type, payload)
            del pending[0]

    def _publish(
        self, sequence_no: int, event_type: str, payload: dict[str, Any]
    ) -> None:
        """Publish one frame to the per-message pubsub channel. Best-effort."""
        try:
            wire = encode_pubsub_message(
                self._message_id, sequence_no, event_type, payload
            )
            Topic(message_topic_name(self._message_id)).publish(wire)
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            logger.exception(
                "channel:%s publish failed: seq=%s type=%s",
                self._message_id,
                sequence_no,
                event_type,
            )

    def discard(self) -> None:
        """Drop what is still buffered and stop: the message is another stream's now."""
        with self._lock:
            self._buffer = []
        self._closed = True
        if self._executor is not None:
            self._executor.shutdown(wait=False)

    def close(self) -> None:
        """Final flush. Idempotent — safe to call from multiple
        finally clauses.
        """
        if self._closed:
            return
        self.flush()
        self._closed = True
        if self._executor is not None:
            self._executor.shutdown(wait=False)

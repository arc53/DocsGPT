"""Repository for ``message_events`` — the chat-stream snapshot journal.

``record`` / ``bulk_record`` write per-yield events; ``read_after``
replays rows past a cursor for reconnect snapshots. Composite PK
``(message_id, sequence_no)`` raises ``IntegrityError`` on duplicates.
Callers must use short-lived per-call transactions — long-lived
transactions hide writes from reconnecting clients on a separate
connection and turn one bad row into ``InFailedSqlTransaction``.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Iterator, Mapping, Optional

from sqlalchemy import Connection, text

from docsgpt.storage.db.base_repository import row_to_dict
from docsgpt.storage.db.serialization import wire_safe
from docsgpt.storage.db.repositories.steering import SteeringRepository

logger = logging.getLogger(__name__)

_STEERING_PAYLOAD = (
    "CASE WHEN e.payload->>'instruction' = '' AND s.entry ? 'text' "
    "THEN jsonb_set(e.payload, '{instruction}', s.entry->'text') ELSE e.payload END"
)
_STEERING_JOIN = (
    "LEFT JOIN LATERAL jsonb_array_elements(m.steering_state->'entries') AS s(entry) "
    "ON s.entry->>'id' = e.payload->>'steering_id' "
)


def _payload_json(payload: Any) -> str:
    """Serialize a journal payload for the ``CAST(... AS jsonb)`` in its write."""
    return json.dumps(wire_safe(payload))



class MessageEventsRepository:
    """Read/write helpers for ``message_events``."""

    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def record(
        self,
        message_id: str,
        sequence_no: int,
        event_type: str,
        payload: Optional[Any] = None,
    ) -> None:
        """Append a single event to the journal.

        At this raw repo layer ``payload`` is preserved as-is when not
        ``None`` (lists, scalars, and dicts all round-trip via JSONB);
        ``None`` substitutes an empty object so the column's NOT NULL
        invariant holds. The streaming-route wrapper
        ``docsgpt/streaming/message_journal.py::record_event``
        tightens this contract to dicts only — the live and replay
        paths reconstruct non-dict payloads differently, so the wrapper
        rejects them at the gate. Direct callers of this repo method
        (cleanup tasks, tests, future ad-hoc consumers) keep the wider
        JSONB-compatible surface.

        Raises ``sqlalchemy.exc.IntegrityError`` on duplicate
        ``(message_id, sequence_no)`` and ``DataError`` on a malformed
        ``message_id`` UUID. Both abort the surrounding transaction —
        callers must run inside a short-lived per-event session
        (see module docstring).
        """
        if not event_type:
            raise ValueError("event_type must be a non-empty string")
        materialised_payload = payload if payload is not None else {}
        self._conn.execute(
            text(
                """
                INSERT INTO message_events (
                    message_id, sequence_no, event_type, payload
                ) VALUES (
                    CAST(:message_id AS uuid), :sequence_no, :event_type,
                    CAST(:payload AS jsonb)
                )
                """
            ),
            {
                "message_id": str(message_id),
                "sequence_no": int(sequence_no),
                "event_type": event_type,
                "payload": _payload_json(materialised_payload),
            },
        )

    def bulk_record(
        self,
        message_id: str,
        events: list[tuple[int, str, dict]],
    ) -> None:
        """Append multiple events for ``message_id`` in one INSERT.

        ``events`` is a list of ``(sequence_no, event_type, payload)``
        tuples. SQLAlchemy ``executemany`` issues one bulk INSERT;
        Postgres treats the whole batch as one statement, so an
        IntegrityError on any row aborts the entire batch.

        Caller contract: on IntegrityError, do NOT retry this method
        with the same batch — fall back to per-row ``record()`` calls
        (each in its own short-lived session) so a single colliding
        seq doesn't drop the rest of the batch. ``BatchedJournalWriter``
        in ``docsgpt/streaming/message_journal.py`` is the canonical
        consumer.
        """
        if not events:
            return
        outcomes = [payload for _, event_type, payload in events if event_type == "steering"]
        if outcomes:
            SteeringRepository(self._conn).settle(message_id, outcomes)
        params = [
            {
                "message_id": str(message_id),
                "sequence_no": int(seq),
                "event_type": event_type,
                "payload": _payload_json(payload if payload is not None else {}),
            }
            for seq, event_type, payload in events
        ]
        self._conn.execute(
            text(
                """
                INSERT INTO message_events (
                    message_id, sequence_no, event_type, payload
                ) VALUES (
                    CAST(:message_id AS uuid), :sequence_no, :event_type,
                    CAST(:payload AS jsonb)
                )
                """
            ),
            params,
        )

    def read_after(
        self,
        message_id: str,
        last_sequence_no: Optional[int] = None,
        user_id: Optional[str] = None,
    ) -> list[dict]:
        """Return events with ``sequence_no > last_sequence_no``.

        ``last_sequence_no=None`` returns the full backlog. Rows are
        returned in ascending ``sequence_no`` order. The composite PK
        is the snapshot read index for this scan — Postgres typically
        picks an in-order index range scan, though for highly mixed
        data the planner may pick a bitmap+sort. Either way the result
        is sorted on ``sequence_no``.

        When ``user_id`` is given the scan joins ``conversation_messages``
        and filters on ``cm.user_id`` — a non-owner gets an empty result.
        This lets the reconnect reader re-assert ownership at the data
        layer rather than trusting only the route gate.

        Returns a ``list`` (not a generator) so the underlying
        ``Result`` is fully drained before the caller can issue
        another query on the same connection.
        """
        cursor = -1 if last_sequence_no is None else int(last_sequence_no)
        params = {"message_id": str(message_id), "cursor": cursor}
        if user_id is None:
            sql = """
                SELECT message_id, sequence_no, event_type, payload, created_at
                FROM message_events
                WHERE message_id = CAST(:message_id AS uuid)
                  AND sequence_no > :cursor
                ORDER BY sequence_no ASC
                """
        else:
            params["u"] = user_id
            sql = """
                SELECT me.message_id, me.sequence_no, me.event_type,
                       me.payload, me.created_at
                FROM message_events me
                JOIN conversation_messages cm ON cm.id = me.message_id
                WHERE me.message_id = CAST(:message_id AS uuid)
                  AND cm.user_id = :u
                  AND me.sequence_no > :cursor
                ORDER BY me.sequence_no ASC
                """
        rows = self._conn.execute(text(sql), params).fetchall()
        return [row_to_dict(row) for row in rows]

    def steering_outcomes(self, message_id: str) -> list[dict]:
        """Read the message's durable steering events in journal order."""
        return list(self._conn.execute(
            text(
                f"SELECT {_STEERING_PAYLOAD} "
                "FROM message_events e JOIN conversation_messages m ON m.id = e.message_id "
                f"{_STEERING_JOIN}"
                "WHERE e.message_id = CAST(:mid AS uuid) AND e.event_type = 'steering' "
                "ORDER BY e.sequence_no"
            ),
            {"mid": message_id},
        ).scalars())

    def unapplied_steering(self, conversation_id: str, user_id: str) -> list[dict]:
        """Recover the conversation's owner-scoped outcomes after navigation."""
        rows = self._conn.execute(
            text(
                f"SELECT m.id AS message_id, {_STEERING_PAYLOAD} AS outcome, e.created_at AS recorded_at, "
                "e.sequence_no AS position "
                "FROM conversation_messages m JOIN message_events e ON e.message_id = m.id "
                f"{_STEERING_JOIN}"
                "WHERE m.conversation_id = CAST(:cid AS uuid) AND m.user_id = :uid "
                "AND m.steering_state IS NOT NULL "
                "AND e.event_type = 'steering' AND e.payload->>'status' = 'not_applied' "
                "UNION ALL "
                "SELECT r.message_id, s.entry, r.superseded_at, s.pos FROM superseded_messages r "
                "CROSS JOIN LATERAL jsonb_array_elements(r.steering_outcomes) WITH ORDINALITY AS s(entry, pos) "
                "WHERE r.conversation_id = CAST(:cid AS uuid) AND r.steering_user_id = :uid "
                "AND s.entry->>'status' = 'not_applied' "
                "ORDER BY recorded_at, message_id, position"
            ),
            {"cid": conversation_id, "uid": user_id},
        )
        return [{"message_id": str(row.message_id), "outcome": row.outcome} for row in rows]

    def cleanup_older_than(self, ttl_days: int) -> int:
        """Delete journal rows older than ``ttl_days``. Returns row count.

        Reconnect-replay is meaningful only for streams the client
        could plausibly still be waiting on, so old rows are dead
        weight. The ``message_events_created_at_idx`` btree makes the
        range delete a cheap index scan even on large tables.
        """
        if ttl_days <= 0:
            raise ValueError("ttl_days must be positive")
        result = self._conn.execute(
            text(
                """
                DELETE FROM message_events
                WHERE created_at < now() - make_interval(days => :ttl_days)
                """
            ),
            {"ttl_days": int(ttl_days)},
        )
        return int(result.rowcount or 0)

    def reconstruct_partial(self, message_id: str) -> dict:
        """Rebuild partial response/thought/sources/tool_calls from journal events.

        ``answer``/``thought`` chunks concat in seq order; ``source``
        carries the full list at emit time (last-wins). ``tool_calls``
        and per-call ``tool_call`` events are merged by ``call_id`` —
        the most recent event for each call wins, and first-seen order
        is preserved. An empty bulk ``tool_calls: []`` is a no-op (the
        classic agent yields one at end-of-turn even when paused, and
        wiping the overlay there would erase the live awaiting-approval
        entry).
        """
        rows = self._conn.execute(
            text(
                """
                SELECT sequence_no, event_type, payload
                FROM message_events
                WHERE message_id = CAST(:message_id AS uuid)
                ORDER BY sequence_no ASC
                """
            ),
            {"message_id": str(message_id)},
        ).fetchall()

        response_parts: list[str] = []
        thought_parts: list[str] = []
        sources: list = []
        tool_calls: list = []
        # Per-call overlay: maps call_id -> index into ``tool_calls`` so a
        # later event for the same call replaces the earlier one in place
        # and preserves first-seen ordering. Bulk ``tool_calls`` emits
        # merge into the same overlay rather than reseeding so they can't
        # erase a per-call entry that arrived earlier in the stream.
        tool_call_index: dict[str, int] = {}

        def _overlay(entry: dict) -> None:
            call_id = entry.get("call_id")
            if not call_id:
                return
            existing = tool_call_index.get(call_id)
            if existing is None:
                tool_call_index[call_id] = len(tool_calls)
                tool_calls.append(entry)
            else:
                tool_calls[existing] = entry

        from docsgpt.api.answer.segments import AnswerSegments

        # The order the parts streamed in, as the stream records it, so a
        # reload of an unfinished turn (one paused for approval) renders it
        # in that order, not with every tool card above the text.
        segment_holder: dict = {}
        segments = AnswerSegments(segment_holder)

        for row in rows:
            payload = row.payload
            if not isinstance(payload, dict):
                continue
            etype = row.event_type
            if etype == "answer":
                chunk = payload.get("answer")
                if isinstance(chunk, str):
                    response_parts.append(chunk)
                    segments.answer(chunk)
            elif etype == "thought":
                chunk = payload.get("thought")
                if isinstance(chunk, str):
                    thought_parts.append(chunk)
                    segments.thought(chunk)
            elif etype == "guardrail" and payload.get("retract"):
                segments.reset()
                response_parts.clear()
                thought_parts.clear()
            elif etype == "source":
                src = payload.get("source")
                if isinstance(src, list):
                    sources = src
            elif etype == "tool_calls":
                tcs = payload.get("tool_calls")
                if not isinstance(tcs, list) or not tcs:
                    # Empty bulk is a no-op: the classic-agent end-of-turn
                    # yield emits one even on a paused turn where
                    # ``self.tool_calls`` is empty, and the per-call
                    # overlay carries the awaiting-approval entry.
                    continue
                for tc in tcs:
                    if isinstance(tc, dict):
                        _overlay(tc)
            elif etype == "tool_call":
                data = payload.get("data")
                if isinstance(data, dict):
                    _overlay(data)
                    segments.tool_call(data)

        return {
            "response": "".join(response_parts),
            "thought": "".join(thought_parts),
            "sources": sources,
            "tool_calls": tool_calls,
            "segments": list(segments.items),
        }

    def redact_values(self, message_id: str, values: Mapping[str, str]) -> int:
        """Put each secret in ``values`` back to its reference across one message's journal.

        ``answer`` and ``thought`` text is streamed in small chunks, so a
        secret usually spans several rows: those are matched on the joined
        text, the chunk where an occurrence starts gets the reference, and
        the rest of it is cut from the chunks after. Any other payload is
        redacted value by value.

        Args:
            message_id: The message whose journal to rewrite.
            values: ``{secret: reference}``.

        Returns:
            How many rows changed.
        """
        if not values:
            return 0
        rows = self._conn.execute(
            text(
                "SELECT sequence_no, event_type, payload FROM message_events "
                "WHERE message_id = CAST(:message_id AS uuid) ORDER BY sequence_no ASC"
            ),
            {"message_id": str(message_id)},
        ).fetchall()
        changed: dict[int, Any] = {}
        streams: dict[str, list[tuple[int, dict, str]]] = {"answer": [], "thought": []}
        for row in rows:
            payload = row.payload
            key = row.event_type if row.event_type in streams else None
            if key and isinstance(payload, dict) and isinstance(payload.get(key), str):
                streams[key].append((row.sequence_no, payload, payload[key]))
                continue
            redacted = _redact_tree(payload, values)
            if redacted != payload:
                changed[row.sequence_no] = redacted
        for key, chunks in streams.items():
            for seq, payload, chunk in _redact_chunks(chunks, values):
                changed[seq] = {**payload, key: chunk}
        for seq, payload in changed.items():
            self._conn.execute(
                text(
                    "UPDATE message_events SET payload = CAST(:payload AS jsonb) "
                    "WHERE message_id = CAST(:message_id AS uuid) AND sequence_no = :seq"
                ),
                {"message_id": str(message_id), "seq": seq, "payload": _payload_json(payload)},
            )
        return len(changed)

    def latest_sequence_no(self, message_id: str) -> Optional[int]:
        """Largest ``sequence_no`` recorded for ``message_id``, or ``None``.

        Used by the route to seed the per-stream allocator on retry /
        process restart so a re-run continues numbering instead of
        trampling earlier entries with duplicate sequence_no.
        """
        # ``MAX`` always returns one row — NULL when the journal is
        # empty — so we test the value, not the row presence.
        row = self._conn.execute(
            text(
                """
                SELECT MAX(sequence_no) AS s
                FROM message_events
                WHERE message_id = CAST(:message_id AS uuid)
                """
            ),
            {"message_id": str(message_id)},
        ).first()
        value = row[0] if row is not None else None
        return int(value) if value is not None else None


def _redact_tree(node: Any, values: Mapping[str, str]) -> Any:
    """``node`` with every secret in a string (nested in dicts and lists) replaced by its reference."""
    if isinstance(node, str):
        for secret, ref in sorted(values.items(), key=lambda item: len(item[0]), reverse=True):
            if secret and secret in node:
                node = node.replace(secret, ref)
        return node
    if isinstance(node, dict):
        return {key: _redact_tree(child, values) for key, child in node.items()}
    if isinstance(node, list):
        return [_redact_tree(child, values) for child in node]
    return node


def _redact_chunks(
    chunks: list[tuple[int, dict, str]], values: Mapping[str, str]
) -> Iterator[tuple[int, dict, str]]:
    """The chunks of one text stream that change when its secrets are cut out of the joined text.

    Yields ``(sequence_no, payload, new_text)`` for each changed chunk.
    """
    joined = "".join(chunk for _seq, _payload, chunk in chunks)
    spans: list[tuple[int, int, str]] = []
    for secret, ref in sorted(values.items(), key=lambda item: len(item[0]), reverse=True):
        start = joined.find(secret) if secret else -1
        while start >= 0:
            end = start + len(secret)
            if not any(s < end and start < e for s, e, _r in spans):
                spans.append((start, end, ref))
            start = joined.find(secret, end)
    if not spans:
        return
    offset = 0
    for seq, payload, chunk in chunks:
        lo, hi = offset, offset + len(chunk)
        offset = hi
        pieces: list[str] = []
        cursor = lo
        for start, end, ref in sorted(spans):
            if end <= lo or start >= hi:
                continue
            pieces.append(joined[cursor:max(start, lo)])
            if start >= lo:  # the occurrence starts in this chunk (the check above rules out start >= hi)
                pieces.append(ref)
            cursor = min(end, hi)
        if cursor == lo and not pieces:
            continue
        pieces.append(joined[cursor:hi])
        yield seq, payload, "".join(pieces)

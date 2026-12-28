"""Repository for ``memory_updates``: the queue and the record of the background memory writers.

A row is claimed under a lease, and everything a worker writes for it is
conditional on still holding that lease: a worker that stalled past it can
neither save memories nor finish the row another worker took over.
"""

from __future__ import annotations

import json
from typing import Any, Iterable, List, Optional

from sqlalchemy import Connection, text

from docsgpt.storage.db.base_repository import looks_like_uuid, row_to_dict
from docsgpt.storage.db.serialization import PGNativeJSONEncoder
from docsgpt.utils import strip_null_bytes

#: Seconds a claim lasts; renewed before each model call.
LEASE_SECONDS = 900
#: Times one part of an update is tried before the update fails.
MAX_ATTEMPTS = 3

#: A row a worker may take now: due, or left behind by a worker whose lease ran out.
_RUNNABLE = (
    "((status = 'pending' AND run_after <= now()) OR (status = 'processing' AND lease_until <= now()))"
)


def _dump(value: Any) -> str:
    """Serialize ``value`` for a jsonb CAST, stripping NULs Postgres rejects."""
    return json.dumps(strip_null_bytes(value), cls=PGNativeJSONEncoder)


class MemoryUpdatesRepository:
    """Queue, claim and settle automatic memory updates."""

    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def _one(self, sql: str, params: dict) -> Optional[dict]:
        row = self._conn.execute(text(sql), params).fetchone()
        return row_to_dict(row) if row is not None else None

    def enqueue(
        self,
        *,
        user_id: str,
        agent_id: str,
        tool_id: str,
        trigger: str,
        dedupe_key: str,
        source: List[Any],
        conversation_id: Optional[str] = None,
        message_ids: Iterable[str] = (),
        payer_id: Optional[str] = None,
        run_kind: Optional[str] = None,
        team_id: Optional[str] = None,
    ) -> Optional[dict]:
        """Store the text of an update and queue it, once per ``dedupe_key``.

        Text captured again after its update failed gets another try; any
        other repeat changes nothing.

        Args:
            user_id: Whose memories it writes.
            agent_id: The agent whose settings asked for it.
            tool_id: The agent's Memory tool.
            trigger: ``turn`` or ``compression``.
            dedupe_key: Names the text.
            source: The text, in parts.
            conversation_id: Its conversation; dropped when that is not saved.
            message_ids: The messages it holds.
            payer_id: Who the model calls bill.
            run_kind: The kind of the run it came from.
            team_id: The team workspace of that run.

        Returns:
            The queued row, or None for a repeat.
        """
        return self._one(
            """
            INSERT INTO memory_updates (
                user_id, agent_id, tool_id, conversation_id, message_ids, trigger, dedupe_key, source,
                payer_id, run_kind, team_id
            ) VALUES (
                :user_id, CAST(:agent_id AS uuid), CAST(:tool_id AS uuid),
                (SELECT id FROM conversations WHERE id = CAST(:conversation_id AS uuid)),
                CAST(:message_ids AS text[]), :trigger, :dedupe_key, CAST(:source AS jsonb),
                :payer_id, :run_kind, CAST(:team_id AS uuid)
            )
            ON CONFLICT ON CONSTRAINT memory_updates_dedupe_uidx DO UPDATE
            SET source = EXCLUDED.source, status = 'pending', attempts = 0, next_part = 0, error = NULL,
                run_after = now(), started_at = NULL, finished_at = NULL, created_at = now()
            WHERE memory_updates.status = 'failed'
            RETURNING *
            """,
            {
                "user_id": user_id,
                "agent_id": str(agent_id),
                "tool_id": str(tool_id),
                "conversation_id": str(conversation_id) if looks_like_uuid(conversation_id) else None,
                "message_ids": [str(m) for m in message_ids],
                "trigger": trigger,
                "dedupe_key": dedupe_key,
                "source": _dump(source),
                "payer_id": payer_id,
                "run_kind": run_kind,
                "team_id": str(team_id) if looks_like_uuid(team_id) else None,
            },
        )

    def covered_messages(self, user_id: str, tool_id: str, message_ids: Iterable[str]) -> set[str]:
        """The messages an update of this memory already holds, one that failed aside."""
        ids = [str(m) for m in message_ids]
        if not ids:
            return set()
        rows = self._conn.execute(
            text(
                "SELECT DISTINCT unnest(message_ids) FROM memory_updates WHERE user_id = :user_id "
                "AND tool_id = CAST(:tool_id AS uuid) AND status <> 'failed' "
                "AND message_ids && CAST(:ids AS text[])"
            ),
            {"user_id": user_id, "tool_id": str(tool_id), "ids": ids},
        ).fetchall()
        return {r[0] for r in rows} & set(ids)

    def get(self, update_id: str) -> Optional[dict]:
        """Fetch one update."""
        if not looks_like_uuid(update_id):
            return None
        return self._one("SELECT * FROM memory_updates WHERE id = CAST(:id AS uuid)", {"id": str(update_id)})

    def claim_next(self, user_id: str, tool_id: str) -> Optional[dict]:
        """Claim the oldest open update of one memory, unless it must wait or another is being processed.

        One at a time and strictly oldest first, so each update reads what
        the one before it saved. One that waits for its next try holds the
        later ones back: tried after them, it would write what a newer
        message has corrected since. Its few attempts bound the wait.

        Args:
            user_id: The memory's owner.
            tool_id: The Memory tool.

        Returns:
            The row with its new ``lease_token`` and ``attempts``, or None.
        """
        params = {"user_id": user_id, "tool_id": str(tool_id), "lease": LEASE_SECONDS}
        # Two workers must not both find the memory free.
        self._conn.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended('memory_updates:' || :user_id || ':' || :tool_id, 0))"),
            params,
        )
        return self._one(
            f"""
            UPDATE memory_updates
            SET status = 'processing', attempts = attempts + 1, lease_token = gen_random_uuid(),
                lease_until = now() + make_interval(secs => :lease), started_at = COALESCE(started_at, now())
            WHERE id = (
                SELECT id FROM memory_updates
                WHERE user_id = :user_id AND tool_id = CAST(:tool_id AS uuid) AND status IN ('pending', 'processing')
                ORDER BY created_at, id
                LIMIT 1
                FOR UPDATE
            )
            AND {_RUNNABLE}
            AND NOT EXISTS (
                SELECT 1 FROM memory_updates
                WHERE user_id = :user_id AND tool_id = CAST(:tool_id AS uuid)
                  AND status = 'processing' AND lease_until > now()
            )
            RETURNING *
            """,
            params,
        )

    def hold(self, update_id: str, lease_token: str) -> Optional[dict]:
        """Renew the lease and lock the row until the transaction ends; None once the lease is lost."""
        return self._one(
            """
            UPDATE memory_updates SET lease_until = now() + make_interval(secs => :lease)
            WHERE id = CAST(:id AS uuid) AND lease_token = CAST(:token AS uuid) AND status = 'processing'
            RETURNING *
            """,
            {"id": str(update_id), "token": str(lease_token), "lease": LEASE_SECONDS},
        )

    def advance(self, update_id: str, *, next_part: int, changes: List[dict]) -> None:
        """Record that a part was saved from, with every change so far. The next part starts its own attempts.

        For the transaction that holds the row (:meth:`hold`) and writes the memories.
        """
        self._conn.execute(
            text(
                "UPDATE memory_updates SET next_part = :next_part, changes = CAST(:changes AS jsonb), attempts = 1 "
                "WHERE id = CAST(:id AS uuid)"
            ),
            {"id": str(update_id), "next_part": int(next_part), "changes": _dump(changes)},
        )

    def release(
        self, update_id: str, lease_token: str, *, delay_seconds: int = 0, error: Optional[str] = None,
    ) -> Optional[dict]:
        """Hand a claimed update back to run after ``delay_seconds``.

        Without an ``error`` nothing went wrong (its worker made room for
        other work), so the claim does not count as an attempt.
        """
        return self._one(
            """
            UPDATE memory_updates
            SET status = 'pending', lease_token = NULL, lease_until = NULL, error = :error,
                run_after = now() + make_interval(secs => :delay),
                attempts = CASE WHEN CAST(:error AS text) IS NULL THEN 0 ELSE attempts END
            WHERE id = CAST(:id AS uuid) AND lease_token = CAST(:token AS uuid) AND status = 'processing'
            RETURNING *
            """,
            {"id": str(update_id), "token": str(lease_token), "delay": int(delay_seconds), "error": error},
        )

    def finish(self, update_id: str, lease_token: str, *, error: Optional[str] = None) -> Optional[dict]:
        """End a claimed update, ``completed`` or with an ``error`` code ``failed``, and drop the text it held."""
        return self._one(
            """
            UPDATE memory_updates
            SET status = CASE WHEN CAST(:error AS text) IS NULL THEN 'completed' ELSE 'failed' END,
                error = :error, source = '[]'::jsonb, lease_token = NULL, lease_until = NULL, finished_at = now()
            WHERE id = CAST(:id AS uuid) AND lease_token = CAST(:token AS uuid) AND status = 'processing'
            RETURNING *
            """,
            {"id": str(update_id), "token": str(lease_token), "error": error},
        )

    def discard(self, update_id: str, lease_token: str) -> bool:
        """Delete a claimed update nobody wants any more (its switch went off, its tool is gone)."""
        result = self._conn.execute(
            text(
                "DELETE FROM memory_updates WHERE id = CAST(:id AS uuid) "
                "AND lease_token = CAST(:token AS uuid) AND status = 'processing'"
            ),
            {"id": str(update_id), "token": str(lease_token)},
        )
        return result.rowcount > 0

    def withdraw(self, conversation_id: str, message_ids: Iterable[str]) -> int:
        """Stop the open updates that hold any of these messages, which their user edited or asked again.

        A worker reading one loses it before it can save. One that saved
        something already stays as its record, without its messages. A
        compression's other messages need no copy: the summary goes with the
        edited one, so they are captured again before the next.

        Args:
            conversation_id: Their conversation.
            message_ids: The deleted messages.

        Returns:
            How many updates were stopped.
        """
        ids = [str(m) for m in message_ids]
        if not ids:
            return 0
        params = {"conversation_id": str(conversation_id), "ids": ids}
        held = (
            "conversation_id = CAST(:conversation_id AS uuid) AND status IN ('pending', 'processing') "
            "AND message_ids && CAST(:ids AS text[])"
        )
        kept = self._conn.execute(
            text(
                "UPDATE memory_updates SET status = 'completed', source = '[]'::jsonb, message_ids = '{}', "
                "error = NULL, lease_token = NULL, lease_until = NULL, finished_at = now() "
                f"WHERE {held} AND changes <> '[]'::jsonb"
            ),
            params,
        )
        gone = self._conn.execute(text(f"DELETE FROM memory_updates WHERE {held}"), params)
        return kept.rowcount + gone.rowcount

    def runnable(self, *, limit: int = 100) -> List[str]:
        """The updates a worker may claim now, at most one per memory, for the sweep to queue again."""
        rows = self._conn.execute(
            text(
                f"""
                SELECT id::text FROM (
                    SELECT DISTINCT ON (user_id, tool_id) id, created_at, status, run_after, lease_until
                    FROM memory_updates
                    WHERE status IN ('pending', 'processing')
                    ORDER BY user_id, tool_id, created_at, id
                ) oldest
                WHERE {_RUNNABLE}
                ORDER BY created_at
                LIMIT :limit
                """
            ),
            {"limit": int(limit)},
        ).fetchall()
        return [r[0] for r in rows]

    def next_runnable(self, user_id: str, tool_id: str) -> Optional[str]:
        """The id of the update of one memory a worker may claim now (see :meth:`claim_next`), or None."""
        return self._conn.execute(
            text(
                "SELECT id::text FROM (SELECT * FROM memory_updates WHERE user_id = :user_id "
                "AND tool_id = CAST(:tool_id AS uuid) AND status IN ('pending', 'processing') "
                f"ORDER BY created_at, id LIMIT 1) oldest WHERE {_RUNNABLE}"
            ),
            {"user_id": user_id, "tool_id": str(tool_id)},
        ).scalar()

    def delete_finished(self, *, older_than_days: int) -> int:
        """Delete finished updates past their retention. The memories they saved stay."""
        result = self._conn.execute(
            text(
                "DELETE FROM memory_updates WHERE status IN ('completed', 'failed') "
                "AND finished_at < now() - make_interval(days => :days)"
            ),
            {"days": int(older_than_days)},
        )
        return result.rowcount

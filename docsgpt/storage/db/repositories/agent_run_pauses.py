"""Repository for ``agent_run_pauses``: agent runs with nobody in the chat, paused at a tool call that needs approval.

One row per paused run. ``state`` is the paused turn and what the run needs to
go on (``person_requests.tool_pause``); ``current_call_id`` the call the open
``tool`` request asks about; ``request_id`` that request. Lifecycle:

- :meth:`create` (``waiting``, no request yet) → :meth:`set_request`;
- :meth:`claim` (``waiting`` → ``resuming``, once: a double enqueue resumes once);
- then either :meth:`rearm` (back to ``waiting`` for the next call of the
  same turn, request cleared until the next one is made) or, once the rest
  ran or the run ended without going on, :meth:`keep_outcome` (the outcome
  saved on the row until it is delivered), :meth:`mark_recorded` (in the
  transaction that writes a scheduled run's row, so a retry adds nothing
  twice) and :meth:`release` (delivered; the row goes);
- :meth:`mark_done` flags a row whose run's end is already recorded but
  whose delete failed, so no sweep records it again;
- :meth:`undelivered` hands a sweep the outcomes whose delivery failed, to
  try again; :meth:`reap` ends the rows a dead resume or a broken pause left
  behind (their end kept as their outcome, for the sweep to deliver).
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import Connection, text

from docsgpt.storage.db.base_repository import looks_like_uuid, row_to_dict
from docsgpt.storage.db.serialization import PGNativeJSONEncoder, coerce_pg_native


def _json(state: Any) -> str:
    return json.dumps(coerce_pg_native(state), cls=PGNativeJSONEncoder)


class AgentRunPausesRepository:
    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def create(self, *, trigger: str, current_call_id: str, state: dict) -> dict:
        """Save a paused run, waiting, before its request is made.

        Args:
            trigger: ``schedule``, ``webhook`` or ``api``.
            current_call_id: The call the first request will ask about.
            state: The paused turn and the run's context (kept as ``json``, in key order).

        Returns:
            The new row.
        """
        row = self._conn.execute(
            text(
                """
                INSERT INTO agent_run_pauses (trigger, current_call_id, state)
                VALUES (:trigger, :call_id, CAST(:state AS json))
                RETURNING *
                """
            ),
            {"trigger": trigger, "call_id": str(current_call_id), "state": _json(state)},
        ).fetchone()
        return row_to_dict(row)

    def get(self, pause_id: str) -> Optional[dict]:
        """The pause, or None (a malformed id included)."""
        if not looks_like_uuid(str(pause_id or "")):
            return None
        row = self._conn.execute(
            text("SELECT * FROM agent_run_pauses WHERE id = CAST(:id AS uuid)"), {"id": str(pause_id)}
        ).fetchone()
        return row_to_dict(row) if row is not None else None

    def set_request(self, pause_id: str, request_id: str, call_id: str) -> bool:
        """Record the request the pause now waits on, while the pause still waits on the call it asks about.

        The request can be answered and the pause rearmed on its turn's next
        call before this write lands; a late write then matches nothing, so
        the pause never points back at a settled request.

        Args:
            pause_id: The pause.
            request_id: The request just made.
            call_id: The call that request asks about.

        Returns:
            True when the pointer was written.
        """
        result = self._conn.execute(
            text(
                "UPDATE agent_run_pauses SET request_id = CAST(:r AS uuid), updated_at = clock_timestamp() "
                "WHERE id = CAST(:id AS uuid) AND current_call_id = :call"
            ),
            {"id": str(pause_id), "r": str(request_id), "call": str(call_id)},
        )
        return result.rowcount > 0

    def claim(self, pause_id: str, call_id: str) -> Optional[dict]:
        """Take a waiting pause to carry it on, if it still waits on ``call_id``.

        One conditional update: a second claim (a double enqueue, a redelivered
        task, a stale request about an earlier call) gets None.

        Returns:
            The claimed row (``resuming``), or None.
        """
        if not looks_like_uuid(str(pause_id or "")):
            return None
        row = self._conn.execute(
            text(
                """
                UPDATE agent_run_pauses SET status = 'resuming', updated_at = clock_timestamp()
                WHERE id = CAST(:id AS uuid) AND status = 'waiting' AND current_call_id = :call
                RETURNING *
                """
            ),
            {"id": str(pause_id), "call": str(call_id)},
        ).fetchone()
        return row_to_dict(row) if row is not None else None

    def rearm(self, pause_id: str, *, current_call_id: str, state: dict) -> bool:
        """Put a claimed pause back to waiting on the next call of its turn; its request is made next.

        Returns:
            True when the claimed row was put back.
        """
        result = self._conn.execute(
            text(
                """
                UPDATE agent_run_pauses
                SET status = 'waiting', current_call_id = :call, state = CAST(:state AS json),
                    request_id = NULL, updated_at = clock_timestamp()
                WHERE id = CAST(:id AS uuid) AND status = 'resuming' AND (state ->> 'outcome') IS NULL
                """
            ),
            {"id": str(pause_id), "call": str(current_call_id), "state": _json(state)},
        )
        return result.rowcount > 0

    def drop_waiting(self, pause_id: str, call_id: str) -> bool:
        """Delete a pause still waiting on ``call_id`` (its run may not go on); False when a resume took it."""
        if not looks_like_uuid(str(pause_id or "")):
            return False
        result = self._conn.execute(
            text(
                "DELETE FROM agent_run_pauses WHERE id = CAST(:id AS uuid) AND status = 'waiting' "
                "AND current_call_id = :call"
            ),
            {"id": str(pause_id), "call": str(call_id)},
        )
        return result.rowcount > 0

    def release(self, pause_id: str) -> bool:
        """Delete a pause this resume claimed, if it still holds it: False when the sweep took it meanwhile.

        The resume that finishes is the one that records the run's end; a pause the sweep reaped
        (``reap``) was already ended by it.
        """
        result = self._conn.execute(
            text("DELETE FROM agent_run_pauses WHERE id = CAST(:id AS uuid) AND status = 'resuming'"),
            {"id": str(pause_id)},
        )
        return result.rowcount > 0

    def keep_outcome(self, pause_id: str, state: dict) -> bool:
        """Save the claimed pause's state with its ``outcome`` in it, before the outcome is delivered.

        Args:
            pause_id: The pause this resume claimed.
            state: Its state, ``outcome`` (and ``outcome_at``) included.

        Returns:
            True when this resume still held the pause; False when the sweep took it meanwhile (it deleted the
            row, or kept the run's end on it as its outcome).
        """
        result = self._conn.execute(
            text(
                "UPDATE agent_run_pauses SET state = CAST(:state AS json), updated_at = clock_timestamp() "
                "WHERE id = CAST(:id AS uuid) AND status = 'resuming' AND (state ->> 'outcome') IS NULL"
            ),
            {"id": str(pause_id), "state": _json(state)},
        )
        return result.rowcount > 0

    def mark_recorded(self, pause_id: str, *, chat: bool) -> bool:
        """Flag a claimed pause whose outcome has been recorded (``state.recorded``).

        Written in the transaction that records the scheduled run's row or
        appends the API conversation's continuation message. A delivery tried
        again finds it and adds nothing twice, only a scheduled chat turn
        still due.

        Args:
            pause_id: The pause.
            chat: A one-time task's chat turn is due with it.

        Returns:
            True when the row was flagged; False when it is gone or already flagged (delivered meanwhile).
        """
        result = self._conn.execute(
            text(
                "UPDATE agent_run_pauses SET state = CAST(CAST(state AS jsonb) "
                "|| jsonb_build_object('recorded', jsonb_build_object('chat', CAST(:chat AS boolean))) AS json), "
                "updated_at = clock_timestamp() "
                "WHERE id = CAST(:id AS uuid) AND status = 'resuming' AND (state ->> 'recorded') IS NULL"
            ),
            {"id": str(pause_id), "chat": bool(chat)},
        )
        return result.rowcount > 0

    def mark_done(self, pause_id: str) -> bool:
        """Flag a claimed pause whose run's end is already recorded (``state.done``): a sweep only deletes it.

        Returns:
            True when the row was flagged.
        """
        result = self._conn.execute(
            text(
                "UPDATE agent_run_pauses "
                "SET state = CAST(CAST(state AS jsonb) || jsonb_build_object('done', true) AS json), "
                "updated_at = clock_timestamp() WHERE id = CAST(:id AS uuid) AND status = 'resuming'"
            ),
            {"id": str(pause_id)},
        )
        return result.rowcount > 0

    def undelivered(self, *, before: datetime, limit: int = 100) -> list[dict]:
        """Take the pauses whose rest ran but whose outcome was not delivered, untouched since ``before``.

        Each is touched (``updated_at``), so another sweep leaves it alone while this one delivers it.

        Returns:
            The rows, ``state.outcome`` included.
        """
        rows = self._conn.execute(
            text(
                """
                WITH due AS MATERIALIZED (
                    SELECT id FROM agent_run_pauses
                    WHERE status = 'resuming' AND updated_at < :before
                      AND (state ->> 'outcome') IS NOT NULL AND (state ->> 'done') IS NULL
                    ORDER BY updated_at ASC
                    LIMIT :limit
                    FOR UPDATE SKIP LOCKED
                )
                UPDATE agent_run_pauses p SET updated_at = clock_timestamp() FROM due WHERE p.id = due.id
                RETURNING p.*
                """
            ),
            {"before": before, "limit": max(1, int(limit))},
        ).fetchall()
        return [row_to_dict(r) for r in rows]

    def delete(self, pause_id: str) -> bool:
        """Delete the pause (its run went on)."""
        result = self._conn.execute(
            text("DELETE FROM agent_run_pauses WHERE id = CAST(:id AS uuid)"), {"id": str(pause_id)}
        )
        return result.rowcount > 0

    def reap(
        self, *, resuming_before: datetime, orphaned_before: datetime, ended: dict, limit: int = 100
    ) -> list[dict]:
        """Take the pauses nothing will carry on, and return them.

        A ``resuming`` row last touched before ``resuming_before`` belongs to a
        resume whose worker died: what it did is not repeated (at most once). A
        ``waiting`` row last touched before ``orphaned_before`` that no request
        about its current call points at (``details.pause_id`` / ``call_id``,
        whatever ``request_id`` says: recording it on the pause may have failed)
        is a pause whose request was never made. One whose request is open
        waits for its answer; one whose request was settled is the reconcile's.
        A ``resuming`` row holding an outcome not yet delivered is
        :meth:`undelivered`'s, never taken here.

        A row whose run's end is already recorded (``done``) is deleted. Every
        other is kept ``resuming`` with ``ended`` as its outcome, so the run's
        end is delivered and the row released by the sweep, and tried again
        (:meth:`undelivered`) when that fails.

        Args:
            resuming_before: A resume untouched since then is dead.
            orphaned_before: A waiting row with no request since then was never asked about.
            ended: The outcome that ends a taken row's run.
            limit: Most rows taken.

        Returns:
            The rows taken (``state`` included, ``outcome`` in it unless deleted).
        """
        rows = self._conn.execute(
            text(
                """
                WITH taken AS MATERIALIZED (
                    SELECT id, (state ->> 'done') IS NOT NULL AS done FROM agent_run_pauses
                    WHERE (status = 'resuming' AND updated_at < :resuming_before
                           AND ((state ->> 'outcome') IS NULL OR (state ->> 'done') IS NOT NULL))
                       OR (status = 'waiting' AND updated_at < :orphaned_before AND NOT EXISTS (
                           SELECT 1 FROM person_requests pr
                           WHERE pr.kind = 'tool' AND pr.details ->> 'pause_id' = CAST(agent_run_pauses.id AS text)
                             AND pr.details ->> 'call_id' = agent_run_pauses.current_call_id
                       ))
                    ORDER BY updated_at ASC
                    LIMIT :limit
                    FOR UPDATE SKIP LOCKED
                ),
                gone AS (
                    DELETE FROM agent_run_pauses p USING taken WHERE p.id = taken.id AND taken.done RETURNING p.*
                ),
                ending AS (
                    UPDATE agent_run_pauses p
                    SET status = 'resuming', updated_at = clock_timestamp(),
                        state = CAST(CAST(p.state AS jsonb) || CAST(:ended AS jsonb) AS json)
                    FROM taken WHERE p.id = taken.id AND NOT taken.done
                    RETURNING p.*
                )
                SELECT * FROM gone UNION ALL SELECT * FROM ending
                """
            ),
            {
                "resuming_before": resuming_before,
                "orphaned_before": orphaned_before,
                "ended": _json(ended),
                "limit": max(1, int(limit)),
            },
        ).fetchall()
        return [row_to_dict(r) for r in rows]

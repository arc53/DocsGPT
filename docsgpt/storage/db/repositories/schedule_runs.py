"""Repository for ``schedule_runs`` (record_pending is the dedup primitive)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable, Optional

from sqlalchemy import Connection, text

from docsgpt.storage.db.base_repository import row_to_dict


_ALLOWED_UPDATES = frozenset(
    {
        "status", "started_at", "finished_at", "output", "output_truncated",
        "error", "error_type", "prompt_tokens", "generated_tokens",
        "conversation_id", "message_id", "celery_task_id",
    }
)


class ScheduleRunsRepository:
    """CRUD + dedup insert + reconciliation sweep for ``schedule_runs``."""

    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def record_pending(
        self,
        schedule_id: str,
        user_id: str,
        agent_id: Optional[str],
        scheduled_for: datetime,
        *,
        trigger_source: str = "cron",
    ) -> Optional[dict]:
        """Insert a ``pending`` row; ``None`` on conflict (already claimed)."""
        row = self._conn.execute(
            text(
                """
                INSERT INTO schedule_runs (
                    schedule_id, user_id, agent_id, scheduled_for,
                    trigger_source, status
                ) VALUES (
                    CAST(:schedule_id AS uuid),
                    :user_id,
                    CAST(:agent_id AS uuid),
                    :scheduled_for,
                    :trigger_source,
                    'pending'
                )
                ON CONFLICT (schedule_id, scheduled_for) DO NOTHING
                RETURNING *
                """
            ),
            {
                "schedule_id": str(schedule_id),
                "user_id": user_id,
                "agent_id": str(agent_id) if agent_id else None,
                "scheduled_for": scheduled_for,
                "trigger_source": trigger_source,
            },
        ).fetchone()
        return row_to_dict(row) if row is not None else None

    def record_skipped(
        self,
        schedule_id: str,
        user_id: str,
        agent_id: Optional[str],
        scheduled_for: datetime,
        *,
        error_type: str,
        error: Optional[str] = None,
    ) -> Optional[dict]:
        """Write a terminal ``skipped`` row; returns ``None`` on conflict."""
        row = self._conn.execute(
            text(
                """
                INSERT INTO schedule_runs (
                    schedule_id, user_id, agent_id, scheduled_for,
                    trigger_source, status, started_at, finished_at,
                    error, error_type
                ) VALUES (
                    CAST(:schedule_id AS uuid),
                    :user_id,
                    CAST(:agent_id AS uuid),
                    :scheduled_for,
                    'cron',
                    'skipped',
                    now(),
                    now(),
                    :error,
                    :error_type
                )
                ON CONFLICT (schedule_id, scheduled_for) DO NOTHING
                RETURNING *
                """
            ),
            {
                "schedule_id": str(schedule_id),
                "user_id": user_id,
                "agent_id": str(agent_id) if agent_id else None,
                "scheduled_for": scheduled_for,
                "error": error,
                "error_type": error_type,
            },
        ).fetchone()
        return row_to_dict(row) if row is not None else None

    def get(self, run_id: str, user_id: Optional[str]) -> Optional[dict]:
        """Fetch an owned run row; ``user_id`` None fetches it whoever it billed (a team agent's schedule)."""
        row = self._conn.execute(
            text(
                "SELECT * FROM schedule_runs "
                "WHERE id = CAST(:id AS uuid) "
                "AND (CAST(:user_id AS text) IS NULL OR user_id = :user_id)"
            ),
            {"id": str(run_id), "user_id": user_id},
        ).fetchone()
        return row_to_dict(row) if row is not None else None

    def latest_finished(self, schedule_ids: Iterable[str]) -> dict[str, dict]:
        """Each schedule's newest run that is over (neither ``pending`` nor ``running``).

        A run of a paused schedule is stored once per paused streak, so when
        this is a ``skipped`` run its ``scheduled_for`` is when the streak
        began.

        Args:
            schedule_ids: Schedule UUIDs.

        Returns:
            ``{schedule_id: run row}``; a schedule with no finished run is absent.
        """
        ids = [str(schedule_id) for schedule_id in schedule_ids]
        if not ids:
            return {}
        rows = self._conn.execute(
            text(
                """
                SELECT DISTINCT ON (schedule_id) *
                FROM schedule_runs
                WHERE schedule_id = ANY(CAST(:ids AS uuid[]))
                  AND status NOT IN ('pending', 'running')
                ORDER BY schedule_id, scheduled_for DESC
                """
            ),
            {"ids": ids},
        ).fetchall()
        runs = [row_to_dict(r) for r in rows]
        return {str(run["schedule_id"]): run for run in runs}

    def delete_pending(self, run_id: str) -> bool:
        """Delete a run that hasn't started (still ``pending``); True when one was deleted."""
        result = self._conn.execute(
            text("DELETE FROM schedule_runs WHERE id = CAST(:id AS uuid) AND status = 'pending'"),
            {"id": str(run_id)},
        )
        return (result.rowcount or 0) > 0

    def reassign_pending(self, schedule_id: str, user_id: str) -> int:
        """Move a schedule's runs that haven't started to a new payer; a running one keeps its own.

        Args:
            schedule_id: Schedule UUID.
            user_id: The schedule's new payer.

        Returns:
            How many runs moved.
        """
        result = self._conn.execute(
            text(
                "UPDATE schedule_runs SET user_id = :user_id "
                "WHERE schedule_id = CAST(:id AS uuid) AND status = 'pending'"
            ),
            {"id": str(schedule_id), "user_id": user_id},
        )
        return int(result.rowcount or 0)

    def get_internal(self, run_id: str) -> Optional[dict]:
        """Fetch a run row with no ownership scoping (worker-only)."""
        row = self._conn.execute(
            text("SELECT * FROM schedule_runs WHERE id = CAST(:id AS uuid)"),
            {"id": str(run_id)},
        ).fetchone()
        return row_to_dict(row) if row is not None else None

    def has_active_run(self, schedule_id: str, *, trigger_source: Optional[str] = None) -> bool:
        """True iff a ``pending``/``running`` run (of ``trigger_source``, when given) exists for the schedule."""
        scalar = self._conn.execute(
            text(
                "SELECT 1 FROM schedule_runs "
                "WHERE schedule_id = CAST(:id AS uuid) "
                "AND status IN ('pending', 'running') "
                "AND (CAST(:source AS text) IS NULL OR trigger_source = :source) "
                "LIMIT 1"
            ),
            {"id": str(schedule_id), "source": trigger_source},
        ).first()
        return scalar is not None

    def has_waiting_run(self, schedule_id: str) -> bool:
        """True iff a run the schedule started waits for someone's answer, or is carrying on after one.

        Such a run's ``schedule_runs`` row has already ended (``success`` with
        what it said so far), so :meth:`has_active_run` does not see it. The
        link is the schedule id the wait keeps: a workflow run's
        ``checkpoint`` (``waiting``, or ``running`` once a resume claimed it;
        a finished run's checkpoint is cleared), or a paused agent run's
        ``state`` in ``agent_run_pauses`` (a tool call waiting for approval),
        unless its end is already recorded and only its delete failed (``done``).

        Args:
            schedule_id: The schedule.

        Returns:
            True when one waits.
        """
        scalar = self._conn.execute(
            text(
                """
                SELECT 1 FROM workflow_runs
                WHERE status IN ('waiting', 'running') AND checkpoint ->> 'schedule_id' = :id
                UNION ALL
                SELECT 1 FROM agent_run_pauses WHERE state ->> 'schedule_id' = :id AND (state ->> 'done') IS NULL
                LIMIT 1
                """
            ),
            {"id": str(schedule_id)},
        ).first()
        return scalar is not None

    def list_runs(
        self,
        schedule_id: str,
        user_id: Optional[str],
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict]:
        """Paginated newest-first run log for an owned schedule.

        ``user_id`` None lists every run whoever it billed: a team agent's
        schedule changes payer when someone takes it over, and its log keeps
        the runs from before.
        """
        rows = self._conn.execute(
            text(
                """
                SELECT * FROM schedule_runs
                WHERE schedule_id = CAST(:id AS uuid)
                  AND (CAST(:user_id AS text) IS NULL OR user_id = :user_id)
                ORDER BY scheduled_for DESC
                LIMIT :limit OFFSET :offset
                """
            ),
            {
                "id": str(schedule_id),
                "user_id": user_id,
                "limit": int(limit),
                "offset": int(offset),
            },
        ).fetchall()
        return [row_to_dict(r) for r in rows]

    def stats_for_agent(
        self, agent_id: str, user_id: Optional[str], *, days: int = 30,
    ) -> dict:
        """Aggregate run stats for an agent's schedules over a window.

        Only runs of schedules on ``agent_id`` set by ``user_id`` (every
        setter's when None) whose ``scheduled_for`` falls within the last
        ``days`` days are counted; runs scheduled in the future are not.

        Args:
            agent_id: Agent UUID the schedules belong to.
            user_id: Owner of the schedules (and runs), or None for every
                schedule on the agent (a team's agent, whose schedules are
                stored under the members who set them).
            days: Window length in days, counted back from now.

        Returns:
            Dict with ``runs``, ``failed`` (``failed``/``timeout``),
            ``tokens`` (prompt + generated) and ``latest_failure`` — the
            most recent failed run's ``scheduled_for``/``status``/
            ``error_type``, or ``None`` when there is none.
        """
        row = self._conn.execute(
            text(
                """
                WITH window_runs AS (
                    SELECT r.scheduled_for, r.status, r.error_type,
                           r.prompt_tokens, r.generated_tokens
                    FROM schedule_runs r
                    JOIN schedules s ON s.id = r.schedule_id
                    WHERE s.agent_id = CAST(:agent_id AS uuid)
                      AND (CAST(:user_id AS text) IS NULL
                           OR (s.user_id = :user_id AND r.user_id = :user_id))
                      AND r.scheduled_for >= now() - make_interval(days => :days)
                      AND r.scheduled_for <= now()
                ),
                latest_failure AS (
                    SELECT scheduled_for, status, error_type
                    FROM window_runs
                    WHERE status IN ('failed', 'timeout')
                    ORDER BY scheduled_for DESC
                    LIMIT 1
                )
                SELECT agg.runs, agg.failed, agg.tokens,
                       lf.scheduled_for AS latest_failure_scheduled_for,
                       lf.status AS latest_failure_status,
                       lf.error_type AS latest_failure_error_type
                FROM (
                    SELECT count(*) AS runs,
                           count(*) FILTER (
                               WHERE status IN ('failed', 'timeout')
                           ) AS failed,
                           COALESCE(
                               SUM(prompt_tokens + generated_tokens), 0
                           ) AS tokens
                    FROM window_runs
                ) agg
                LEFT JOIN latest_failure lf ON true
                """
            ),
            {"agent_id": str(agent_id), "user_id": user_id, "days": int(days)},
        ).fetchone()
        data = row_to_dict(row)
        latest_failure = None
        if data.get("latest_failure_scheduled_for") is not None:
            latest_failure = {
                "scheduled_for": data["latest_failure_scheduled_for"],
                "status": data["latest_failure_status"],
                "error_type": data["latest_failure_error_type"],
            }
        return {
            "runs": int(data.get("runs") or 0),
            "failed": int(data.get("failed") or 0),
            "tokens": int(data.get("tokens") or 0),
            "latest_failure": latest_failure,
        }

    def update(self, run_id: str, fields: dict, *, only_status: Optional[str] = None) -> Optional[dict]:
        """Apply a whitelisted partial update to a run row.

        Args:
            run_id: The run.
            fields: The columns to set (others are ignored).
            only_status: Write only while the row has this status; None when it has another.

        Returns:
            The updated row, or None when there is none to update.
        """
        filtered = {k: v for k, v in fields.items() if k in _ALLOWED_UPDATES}
        if not filtered:
            return self.get_internal(run_id)
        set_parts: list[str] = []
        params: dict[str, Any] = {"id": str(run_id)}
        for key, val in filtered.items():
            if key in ("conversation_id", "message_id"):
                set_parts.append(f"{key} = CAST(:{key} AS uuid)")
                params[key] = str(val) if val else None
            else:
                set_parts.append(f"{key} = :{key}")
                params[key] = val
        where = "id = CAST(:id AS uuid)"
        if only_status is not None:
            where += " AND status = :only_status"
            params["only_status"] = only_status
        sql = "UPDATE schedule_runs SET " + ", ".join(set_parts) + " WHERE " + where + " RETURNING *"
        row = self._conn.execute(text(sql), params).fetchone()
        return row_to_dict(row) if row is not None else None

    def add_earlier_segment(
        self, run_id: str, *, output: str, prompt_tokens: int, generated_tokens: int, cap: int
    ) -> Optional[dict]:
        """Put a run's first segment in front of a row its resumed rest already finished.

        The rest of a run that stopped to wait can finish before the first
        segment's own write lands: the rest then merged nothing from before.
        This adds that segment's tokens and puts what it said first, keeping
        the row's status, error and end.

        Args:
            run_id: The run.
            output: What the first segment said (may be empty).
            prompt_tokens: Its prompt tokens.
            generated_tokens: Its generated tokens.
            cap: The longest output kept, in characters.

        Returns:
            The updated row, or None when the row is gone or still unfinished.
        """
        row = self._conn.execute(
            text(
                """
                UPDATE schedule_runs SET
                    prompt_tokens = COALESCE(prompt_tokens, 0) + :prompt,
                    generated_tokens = COALESCE(generated_tokens, 0) + :generated,
                    output = CASE
                        WHEN :output = '' THEN output
                        WHEN COALESCE(output, '') = '' THEN left(:output, :cap)
                        ELSE left(:output || E'\\n\\n' || output, :cap)
                    END,
                    output_truncated = COALESCE(output_truncated, false)
                        OR length(:output || E'\\n\\n' || COALESCE(output, '')) > :cap
                WHERE id = CAST(:id AS uuid) AND status NOT IN ('pending', 'running')
                RETURNING *
                """
            ),
            {
                "id": str(run_id),
                "output": output or "",
                "prompt": int(prompt_tokens),
                "generated": int(generated_tokens),
                "cap": int(cap),
            },
        ).fetchone()
        return row_to_dict(row) if row is not None else None

    def mark_running(self, run_id: str, celery_task_id: Optional[str]) -> bool:
        """Flip ``pending`` → ``running`` and stamp ``started_at``."""
        result = self._conn.execute(
            text(
                """
                UPDATE schedule_runs
                SET status = 'running',
                    started_at = now(),
                    celery_task_id = :celery_task_id
                WHERE id = CAST(:id AS uuid)
                  AND status = 'pending'
                """
            ),
            {"id": str(run_id), "celery_task_id": celery_task_id},
        )
        return (result.rowcount or 0) > 0

    def list_stuck_running(
        self, *, age_minutes: int = 15, limit: int = 50,
    ) -> list[dict]:
        """Lock ``running`` rows past the soft-time-limit envelope."""
        rows = self._conn.execute(
            text(
                """
                SELECT * FROM schedule_runs
                WHERE status = 'running'
                  AND started_at IS NOT NULL
                  AND started_at < now() - make_interval(mins => :age)
                ORDER BY started_at ASC
                LIMIT :limit
                FOR UPDATE SKIP LOCKED
                """
            ),
            {"age": int(age_minutes), "limit": int(limit)},
        ).fetchall()
        return [row_to_dict(r) for r in rows]

    def list_stuck_pending(
        self, *, age_minutes: int = 15, limit: int = 50,
    ) -> list[dict]:
        """Lock 'pending' rows whose worker never picked them up (created_at-based)."""
        rows = self._conn.execute(
            text(
                """
                SELECT * FROM schedule_runs
                WHERE status = 'pending'
                  AND started_at IS NULL
                  AND created_at < now() - make_interval(mins => :age)
                ORDER BY created_at ASC
                LIMIT :limit
                FOR UPDATE SKIP LOCKED
                """
            ),
            {"age": int(age_minutes), "limit": int(limit)},
        ).fetchall()
        return [row_to_dict(r) for r in rows]

    def cleanup_older_than(
        self,
        ttl_days: int,
        *,
        keep_recent_per_schedule: int = 50,
    ) -> int:
        """Trim run rows older than ``ttl_days``, keeping the recent log slice."""
        if ttl_days <= 0:
            raise ValueError("ttl_days must be positive")
        result = self._conn.execute(
            text(
                """
                DELETE FROM schedule_runs
                WHERE id IN (
                    SELECT id FROM (
                        SELECT id,
                               ROW_NUMBER() OVER (
                                   PARTITION BY schedule_id
                                   ORDER BY scheduled_for DESC
                               ) AS rn,
                               created_at
                        FROM schedule_runs
                    ) ranked
                    WHERE ranked.rn > :keep
                      AND ranked.created_at < now() - make_interval(days => :ttl)
                )
                """
            ),
            {"keep": int(keep_recent_per_schedule), "ttl": int(ttl_days)},
        )
        return int(result.rowcount or 0)

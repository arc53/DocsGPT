"""Append-only audit log for remote-device tool invocations."""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import Connection, text

from docsgpt.storage.db.base_repository import row_to_dict


class DeviceAuditLogRepository:
    """Server-side canonical record of every remote-device invocation."""

    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def record_dispatch(
        self,
        *,
        device_id: str,
        user_id: str,
        invocation_id: str,
        command: str,
        approval_mode: str,
        decision: str,
        decision_reason: Optional[str],
        issued_at: datetime,
        action: str = "run_command",
        working_dir: Optional[str] = None,
        agent_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
    ) -> dict:
        row = self._conn.execute(
            text(
                """
                INSERT INTO device_audit_log (
                    device_id, user_id, agent_id, conversation_id,
                    invocation_id, action, command, working_dir,
                    approval_mode, decision, decision_reason, issued_at
                ) VALUES (
                    :device_id, :user_id, :agent_id, :conversation_id,
                    :invocation_id, :action, :command, :working_dir,
                    :approval_mode, :decision, :decision_reason, :issued_at
                ) RETURNING *
                """
            ),
            {
                "device_id": device_id,
                "user_id": user_id,
                "agent_id": agent_id,
                "conversation_id": conversation_id,
                "invocation_id": invocation_id,
                "action": action,
                "command": command,
                "working_dir": working_dir,
                "approval_mode": approval_mode,
                "decision": decision,
                "decision_reason": decision_reason,
                "issued_at": issued_at,
            },
        ).fetchone()
        return row_to_dict(row)

    def record_decision(self, invocation_id: str, decision: str) -> bool:
        """Replace ``dispatched`` with the device's answer to the command.

        The answer is stored as the device sends it (``accepted``, ``denied``
        or ``auto_approved``), with one exception: the device accepts every
        command it doesn't block, so an ``accepted`` command the server ran
        without asking anyone (``approval_mode = 'full'``: full access or a
        "don't ask again" pattern) is stored as ``auto_approved``.
        ``decision_reason`` keeps the server's own reason.

        The first answer wins: the row changes only while it still reads
        ``dispatched``, so a second answer for the same invocation (a buggy or
        compromised device sending ``denied`` and then ``accepted``) changes
        nothing.

        Args:
            invocation_id: The invocation the device answered.
            decision: The device's answer.

        Returns:
            Whether a row was updated: False for an unknown invocation or one
            that was already answered.
        """
        result = self._conn.execute(
            text(
                """
                UPDATE device_audit_log
                SET decision = CASE
                    WHEN :decision = 'accepted' AND approval_mode = 'full' THEN 'auto_approved'
                    ELSE :decision
                END
                WHERE invocation_id = :invocation_id AND decision = 'dispatched'
                """
            ),
            {"invocation_id": invocation_id, "decision": decision},
        )
        return result.rowcount > 0

    def record_result(
        self,
        invocation_id: str,
        *,
        started_at: Optional[datetime] = None,
        finished_at: Optional[datetime] = None,
        exit_code: Optional[int] = None,
        duration_ms: Optional[int] = None,
        stdout_bytes: Optional[int] = None,
        stderr_bytes: Optional[int] = None,
        error: Optional[str] = None,
    ) -> bool:
        """Record the reported outcome, leaving earlier fields intact on partial updates.

        Args:
            invocation_id: Command invocation to update.
            started_at: When execution started.
            finished_at: When execution ended.
            exit_code: Process exit status.
            duration_ms: Elapsed time in milliseconds.
            stdout_bytes: Number of bytes of standard output.
            stderr_bytes: Number of bytes of standard error.
            error: Dispatch or execution error.

        Returns:
            Whether an audit row matched the invocation.
        """
        result = self._conn.execute(
            text(
                """
                UPDATE device_audit_log
                SET started_at    = COALESCE(:started_at, started_at),
                    finished_at   = COALESCE(:finished_at, finished_at),
                    exit_code     = COALESCE(:exit_code, exit_code),
                    duration_ms   = COALESCE(:duration_ms, duration_ms),
                    stdout_bytes  = COALESCE(:stdout_bytes, stdout_bytes),
                    stderr_bytes  = COALESCE(:stderr_bytes, stderr_bytes),
                    error         = COALESCE(:error, error)
                WHERE invocation_id = :invocation_id
                """
            ),
            {
                "invocation_id": invocation_id,
                "started_at": started_at,
                "finished_at": finished_at,
                "exit_code": exit_code,
                "duration_ms": duration_ms,
                "stdout_bytes": stdout_bytes,
                "stderr_bytes": stderr_bytes,
                "error": error,
            },
        )
        return result.rowcount > 0

    @staticmethod
    def _global_filters(decision, user_id, device_id, since) -> tuple[str, dict]:
        clauses: list[str] = []
        params: dict = {}
        if decision:
            clauses.append("decision = :decision")
            params["decision"] = decision
        if user_id:
            clauses.append("user_id = :user_id")
            params["user_id"] = user_id
        if device_id:
            clauses.append("device_id = CAST(:device_id AS uuid)")
            params["device_id"] = device_id
        if since is not None:
            clauses.append("created_at >= :since")
            params["since"] = since
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        return where, params

    def list_global(
        self,
        *,
        decision: Optional[str] = None,
        user_id: Optional[str] = None,
        device_id: Optional[str] = None,
        since=None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict]:
        """Cross-device admin feed of remote-command invocations, newest first."""
        where, params = self._global_filters(decision, user_id, device_id, since)
        params.update({"limit": int(limit), "offset": int(offset)})
        result = self._conn.execute(
            text(
                f"SELECT * FROM device_audit_log {where} "
                "ORDER BY created_at DESC LIMIT :limit OFFSET :offset"
            ),
            params,
        )
        return [row_to_dict(r) for r in result.fetchall()]

    def count_global(
        self,
        *,
        decision: Optional[str] = None,
        user_id: Optional[str] = None,
        device_id: Optional[str] = None,
        since=None,
    ) -> int:
        where, params = self._global_filters(decision, user_id, device_id, since)
        return int(
            self._conn.execute(
                text(f"SELECT count(*) FROM device_audit_log {where}"), params
            ).scalar()
            or 0
        )

    def list_for_device(
        self, device_id: str, user_id: str, *, limit: int = 100, offset: int = 0
    ) -> list[dict]:
        """One device's audit rows, newest first (``id`` breaks ``created_at`` ties).

        Args:
            device_id: The device id.
            user_id: The owning user; rows of other users are never returned.
            limit: Maximum rows to return.
            offset: Rows to skip.

        Returns:
            The audit rows as dicts.
        """
        result = self._conn.execute(
            text(
                """
                SELECT * FROM device_audit_log
                WHERE device_id = :device_id AND user_id = :user_id
                ORDER BY created_at DESC, id DESC
                LIMIT :limit OFFSET :offset
                """
            ),
            {
                "device_id": device_id,
                "user_id": user_id,
                "limit": int(limit),
                "offset": max(0, int(offset)),
            },
        )
        return [row_to_dict(r) for r in result.fetchall()]

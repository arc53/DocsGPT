"""Repository for the ``user_logs`` table (writes and the retention purge).

The single production write site is the per-stream log entry in
answer/routes/base.py. Reads go through the unified timeline query in
api/user/analytics/routes.py (GetUserLogs).
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Optional

from sqlalchemy import Connection, text

from docsgpt.storage.db.serialization import PGNativeJSONEncoder


class UserLogsRepository:
    """Postgres-backed replacement for Mongo ``user_logs_collection``."""

    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def insert(
        self,
        *,
        user_id: Optional[str] = None,
        endpoint: Optional[str] = None,
        data: Optional[dict] = None,
        timestamp: Optional[datetime] = None,
    ) -> None:
        self._conn.execute(
            text(
                """
                INSERT INTO user_logs (user_id, endpoint, data, timestamp)
                VALUES (:user_id, :endpoint, CAST(:data AS jsonb), COALESCE(:timestamp, now()))
                """
            ),
            {
                "user_id": user_id,
                "endpoint": endpoint,
                "data": json.dumps(data, cls=PGNativeJSONEncoder) if data is not None else None,
                "timestamp": timestamp,
            },
        )

    def purge_older_than(self, days: int) -> int:
        """Delete rows older than ``days`` (``REQUEST_LOGS_RETENTION_DAYS``).

        Args:
            days: The retention window in days; at least 1.

        Returns:
            The number of rows deleted.
        """
        result = self._conn.execute(
            text("DELETE FROM user_logs WHERE timestamp < now() - make_interval(days => :days)"),
            {"days": max(1, int(days))},
        )
        return int(result.rowcount or 0)

    # NOTE: reads live in the unified timeline query in
    # api/user/analytics/routes.py (GetUserLogs) — extend that rather
    # than re-adding per-table readers here.

"""How many things wait for a person in each of their workspaces, for the workspace switcher's marks.

Now and its sidebar badge read one workspace. The switcher marks every
workspace with something waiting, so this counts across all of them in one
query: open requests the person may answer (the Needs you rule,
``may_answer_sql``, before their deadline) and their chat turns paused on a
tool approval or on clarifying questions (one per turn, as Now lists them).

Left out: schedules paused after failures (a failure to look at, not a
question for the person), and team connections to reconnect, which only the
frontend knows, and only for the active team.
"""

from __future__ import annotations

from typing import Any, Dict

from sqlalchemy import text
from sqlalchemy.engine import Connection

from docsgpt.storage.db.repositories.person_requests import may_answer_sql
from docsgpt.workspaces.context import PERSONAL

_COUNTS_SQL = f"""
    SELECT ws, SUM(requests)::int AS requests, SUM(turns)::int AS turns FROM (
        SELECT pr.team_id::text AS ws, COUNT(*) AS requests, 0 AS turns
        FROM person_requests pr
        WHERE pr.status = 'open' AND pr.deadline > now() AND {may_answer_sql("pr", ":user_id")}
        GROUP BY pr.team_id
        UNION ALL
        SELECT c.team_id::text AS ws, 0 AS requests, COUNT(DISTINCT p.conversation_id) AS turns
        FROM pending_tool_state p
        JOIN conversations c ON c.id = p.conversation_id
        WHERE p.user_id = :user_id
          AND p.status = 'pending'
          AND p.expires_at > now()
          AND EXISTS (
              SELECT 1 FROM json_array_elements(p.pending_tool_calls) e
              WHERE e ->> 'pause_type' IN ('awaiting_approval', 'awaiting_answer')
          )
          -- A team's chat counts while the person is still in the team.
          AND (c.team_id IS NULL
               OR EXISTS (SELECT 1 FROM teams t WHERE t.id = c.team_id AND t.owner_id = :user_id)
               OR EXISTS (SELECT 1 FROM team_members m WHERE m.team_id = c.team_id AND m.user_id = :user_id))
        GROUP BY c.team_id
    ) waiting
    GROUP BY ws
"""


def needs_you_counts(conn: Connection, user_id: str) -> Dict[str, Any]:
    """What waits for a person in each workspace they belong to, in one query.

    Args:
        conn: A read-only connection.
        user_id: The person.

    Returns:
        ``{workspaces: {<"personal" | team id>: {requests, turns, total}}, total}``; a workspace with
        nothing waiting is absent. The ids are those of ``GET /api/workspaces``.
    """
    workspaces: Dict[str, Dict[str, int]] = {}
    for ws, requests, turns in conn.execute(text(_COUNTS_SQL), {"user_id": user_id}).fetchall():
        total = int(requests or 0) + int(turns or 0)
        if total:
            workspaces[ws or PERSONAL] = {"requests": int(requests or 0), "turns": int(turns or 0), "total": total}
    return {"workspaces": workspaces, "total": sum(entry["total"] for entry in workspaces.values())}

"""What waits for a person in each of their workspaces: the workspace switcher's marks and the toast's rows.

Now and its sidebar badge read one workspace. The switcher marks every
workspace with something waiting, and the "Waiting for you" toast lists it
whichever workspace is open, so these read across all of them:
open requests the person may answer (the Needs you rule, ``may_answer_sql``,
before their deadline) and their chat turns paused on a tool approval or on
clarifying questions (one per turn, as Now lists them). A question an outside
caller's turn asks (an agent key, the widget) is that caller's to answer, not
the owner's the turn is saved under, so it is left out, as its notice is.
:func:`waiting_for_you` lists them with the names a row shows, and counts
them per workspace (:func:`needs_you_counts`, one query, exact where the
rows stop at :data:`WAITING_LIMIT` of each kind).

Left out: schedules paused after failures (a failure to look at, not a
question for the person), and team connections to reconnect, which only the
frontend knows, and only for the active team.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

from docsgpt.activity.common import call_waits_for_user_sql, query_rows, request_source
from docsgpt.person_requests.notices import PERSONAL_NAME
from docsgpt.storage.db.repositories.person_requests import may_answer_sql
from docsgpt.workspaces.context import PERSONAL

#: Rows of each kind the toast's first load reads; nobody has more waiting at once.
WAITING_LIMIT = 50

# A team's chat counts while the person is still in the team (``c`` is the chat).
_CHAT_IN_A_WORKSPACE_OF_THEIRS = """
    (c.team_id IS NULL
     OR EXISTS (SELECT 1 FROM teams t WHERE t.id = c.team_id AND t.owner_id = :user_id)
     OR EXISTS (SELECT 1 FROM team_members m WHERE m.team_id = c.team_id AND m.user_id = :user_id))
"""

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
              WHERE {call_waits_for_user_sql("p", "e")}
          )
          AND {_CHAT_IN_A_WORKSPACE_OF_THEIRS}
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
        nothing waiting is absent. The ids are those of ``GET /api/workspaces``. :func:`waiting_for_you`
        returns it as ``counts``.
    """
    workspaces: Dict[str, Dict[str, int]] = {}
    for ws, requests, turns in conn.execute(text(_COUNTS_SQL), {"user_id": user_id}).fetchall():
        total = int(requests or 0) + int(turns or 0)
        if total:
            workspaces[ws or PERSONAL] = {"requests": int(requests or 0), "turns": int(turns or 0), "total": total}
    return {"workspaces": workspaces, "total": sum(entry["total"] for entry in workspaces.values())}


_OPEN_REQUESTS_SQL = f"""
    SELECT pr.id, pr.kind, pr.title, pr.trigger, pr.deadline, pr.created_at, pr.team_id, t.name AS team_name,
           pr.agent_id, a.name AS agent_name, w.id AS workflow_id, w.name AS workflow_name,
           CASE WHEN pr.starter_id = :user_id THEN pr.conversation_id END AS conversation_id
    FROM person_requests pr
    LEFT JOIN teams t ON t.id = pr.team_id
    LEFT JOIN agents a ON a.id = pr.agent_id
    LEFT JOIN workflow_runs r ON r.id = pr.workflow_run_id
    LEFT JOIN workflows w ON w.id = r.workflow_id
    WHERE pr.status = 'open' AND pr.deadline > now() AND {may_answer_sql("pr", ":user_id")}
    ORDER BY pr.created_at DESC, pr.id DESC
    LIMIT :limit
"""

_PAUSED_TURNS_SQL = f"""
    SELECT p.conversation_id, p.created_at, p.expires_at, p.pending_tool_calls,
           c.name AS conversation_name, c.team_id, t.name AS team_name, c.agent_id, a.name AS agent_name
    FROM pending_tool_state p
    JOIN conversations c ON c.id = p.conversation_id
    LEFT JOIN teams t ON t.id = c.team_id
    LEFT JOIN agents a ON a.id = c.agent_id
    WHERE p.user_id = :user_id
      AND p.status = 'pending'
      AND p.expires_at > now()
      AND EXISTS (
          SELECT 1 FROM json_array_elements(p.pending_tool_calls) e
          WHERE {call_waits_for_user_sql("p", "e")}
      )
      AND {_CHAT_IN_A_WORKSPACE_OF_THEIRS}
    ORDER BY p.created_at DESC
    LIMIT :limit
"""


def _text(value: Any) -> Optional[str]:
    return str(value) if value is not None else None


def _iso(value: Any) -> Optional[str]:
    return value.isoformat() if hasattr(value, "isoformat") else _text(value)


def _workspace(row: Dict[str, Any]) -> Dict[str, Any]:
    """``{id, name}`` of a row's workspace, as the ``request.*`` events name it: ``{None, "Personal"}`` for Personal."""
    team_id = row.get("team_id")
    if not team_id:
        return {"id": None, "name": PERSONAL_NAME}
    return {"id": str(team_id), "name": row.get("team_name") or ""}


def _turn(row: Dict[str, Any]) -> Dict[str, Any]:
    """A paused chat turn as a row: its approval (with the tools waiting) when it has one, else its questions."""
    calls = row.get("pending_tool_calls")
    calls = [call for call in calls if isinstance(call, dict)] if isinstance(calls, list) else []
    tools: List[str] = []
    for call in calls:
        if call.get("pause_type") == "awaiting_approval":
            name = call.get("tool_name") or call.get("name")
            if name and name not in tools:
                tools.append(name)
    approval = any(call.get("pause_type") == "awaiting_approval" for call in calls)
    kind = "approval" if approval else "question"
    item: Dict[str, Any] = {
        "kind": kind,
        "id": f"{kind}:{row['conversation_id']}",
        "conversation_id": _text(row["conversation_id"]),
        "conversation_name": row.get("conversation_name") or None,
        "agent_id": _text(row.get("agent_id")),
        "agent_name": row.get("agent_name"),
        "workspace": _workspace(row),
        "created_at": _iso(row.get("created_at")),
        "expires_at": _iso(row.get("expires_at")),
    }
    if approval:
        item["tools"] = tools
    return item


def waiting_for_you(conn: Connection, user_id: str, *, limit: int = WAITING_LIMIT) -> Dict[str, Any]:
    """What waits for a person in every workspace they belong to, as the "Waiting for you" toast lists it.

    The same rule as :func:`needs_you_counts`: open requests the person may answer before their deadline, and
    their chat turns paused on a tool approval or on questions, one row per turn (a turn paused on both is its
    approval). Each row names its workspace, so the toast can say where it is and Review can switch there.
    ``counts`` (:func:`needs_you_counts`) are what the workspace switcher marks: exact, where the rows stop
    at ``limit`` of each kind.

    Args:
        conn: A read-only connection.
        user_id: The person.
        limit: Rows of each kind, newest first.

    Returns:
        ``{items: [...], counts: {workspaces: {<"personal" | team id>: {requests, turns, total}}, total}}``.
        ``items``: requests first, each newest first. A ``request`` row: ``{kind, id ("request:<id>"),
        request_id, request_kind, title, trigger, workspace {id, name}, source {kind, name, agent_id,
        workflow_id}, conversation_id (only when the person started the run), created_at, deadline}``. An
        ``approval`` or ``question`` row: ``{kind, id ("<kind>:<conversation id>"), conversation_id,
        conversation_name, agent_id, agent_name, workspace, created_at, expires_at}``, and an approval's
        ``tools``. Personal reads ``{"id": None, "name": "Personal"}``.
    """
    params = {"user_id": user_id, "limit": max(1, int(limit))}
    requests = [
        {
            "kind": "request",
            "id": f"request:{row['id']}",
            "request_id": _text(row["id"]),
            "request_kind": row.get("kind"),
            "title": row.get("title"),
            "trigger": row.get("trigger"),
            "workspace": _workspace(row),
            "source": request_source(row),
            "conversation_id": _text(row.get("conversation_id")),
            "created_at": _iso(row.get("created_at")),
            "deadline": _iso(row.get("deadline")),
        }
        for row in query_rows(conn, _OPEN_REQUESTS_SQL, params)
    ]
    turns: Dict[str, Dict[str, Any]] = {}
    for row in query_rows(conn, _PAUSED_TURNS_SQL, params):
        turns.setdefault(str(row["conversation_id"]), _turn(row))
    return {"items": requests + list(turns.values()), "counts": needs_you_counts(conn, user_id)}

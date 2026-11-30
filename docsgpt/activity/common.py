"""Helpers the Activity modules share: running a query, reading its timestamps, scoping it to a workspace."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

from docsgpt.storage.db.base_repository import row_to_dict
from docsgpt.workspaces.principal import PRINCIPAL_PREFIX

#: The bound parameter holding the workspace's team id as text (NULL for Personal).
WS_PARAM = "ws_team"


def owner_team_sql(column: str) -> str:
    """SQL for the team (as text) whose principal ``column`` names; NULL for a person or NULL.

    Args:
        column: An owner column, e.g. ``a.user_id``.

    Returns:
        str: A parenthesized SQL text expression.
    """
    return (
        f"(CASE WHEN left({column}, {len(PRINCIPAL_PREFIX)}) = '{PRINCIPAL_PREFIX}' "
        f"THEN substr({column}, {len(PRINCIPAL_PREFIX) + 1}) END)"
    )


def schedule_team_sql(schedule: str = "s", agent: str = "a") -> str:
    """SQL for a schedule's workspace team (as text): its agent's team, else its origin chat's.

    Args:
        schedule: The ``schedules`` alias.
        agent: The alias of ``agents`` joined on the schedule's agent.

    Returns:
        str: A parenthesized SQL text expression; NULL for Personal.
    """
    return (
        f"(CASE WHEN {schedule}.agent_id IS NOT NULL THEN {owner_team_sql(agent + '.user_id')} "
        f"ELSE (SELECT ws_oc.team_id::text FROM conversations ws_oc WHERE ws_oc.id = {schedule}.origin_conversation_id)"
        " END)"
    )


def workflow_run_team_sql(run: str = "r", workflow: str = "w") -> str:
    """SQL for a workflow run's workspace team (as text): where it was started.

    A run started from a chat or API answer names that message
    (``inputs.started_by``) and belongs to its conversation's workspace: a
    team's workflow agent shared into another team runs in that team's chats.
    Any other run (a builder preview, a scheduled or webhook run, one from
    before ``started_by``) belongs to its workflow's team, NULL for a person's.

    Args:
        run: The ``workflow_runs`` alias.
        workflow: The alias of ``workflows`` joined on the run's workflow.

    Returns:
        str: A parenthesized SQL text expression; NULL for Personal.
    """
    # '' stands for a Personal chat until the end, so it isn't taken for "no chat" and replaced by the workflow's
    # team. The CASE keeps a starter that isn't a uuid from failing the cast.
    return (
        "(NULLIF(COALESCE((SELECT COALESCE(ws_rc.team_id::text, '') FROM conversation_messages ws_rm"
        " JOIN conversations ws_rc ON ws_rc.id = ws_rm.conversation_id"
        f" WHERE ws_rm.id = CASE WHEN {run}.inputs ->> 'started_by'"
        " ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'"
        f" THEN CAST({run}.inputs ->> 'started_by' AS uuid) END), {owner_team_sql(workflow + '.user_id')}), ''))"
    )


def in_workspace_sql(team_expr: str) -> str:
    """SQL that holds when ``team_expr`` (a team id as text, NULL for Personal) is the request's workspace.

    The workspace comes in as the :data:`WS_PARAM` bound parameter
    (:func:`workspace_params`).

    Args:
        team_expr: A SQL text expression.

    Returns:
        str: A parenthesized boolean SQL expression.
    """
    return f"(({team_expr}) IS NOT DISTINCT FROM CAST(:{WS_PARAM} AS text))"


def workspace_params(team_id: Optional[str]) -> Dict[str, Any]:
    """The bound parameter :func:`in_workspace_sql` reads.

    Args:
        team_id: The workspace's team id, or None for Personal.

    Returns:
        dict: ``{WS_PARAM: team id or None}``.
    """
    return {WS_PARAM: str(team_id) if team_id else None}


def call_waits_for_user_sql(pause: str = "p", call: str = "e") -> str:
    """SQL true when a paused turn's call waits for the turn's user (``pending_tool_state.user_id``).

    A tool approval always does. A question does unless an outside caller (an
    agent key or the widget) asked the turn: the turn is saved under the
    agent's owner, but the caller answers its own questions, so the owner is
    not told (``notify_paused_turn``'s ``outside_caller``).

    Args:
        pause: The ``pending_tool_state`` alias.
        call: The alias of one of its ``pending_tool_calls`` elements.

    Returns:
        str: A parenthesized SQL boolean expression.
    """
    return (
        f"({call} ->> 'pause_type' = 'awaiting_approval'"
        f" OR ({call} ->> 'pause_type' = 'awaiting_answer'"
        f" AND COALESCE({pause}.agent_config ->> 'external_api_caller', 'false') <> 'true'))"
    )


def approval_tools(calls: Any) -> List[str]:
    """The tools a paused turn waits to have approved, each once, in call order.

    Args:
        calls: The turn's ``pending_tool_calls`` (anything not a list of dicts reads as none).

    Returns:
        The tool names of its ``awaiting_approval`` calls.
    """
    tools: List[str] = []
    for call in calls if isinstance(calls, list) else []:
        if isinstance(call, dict) and call.get("pause_type") == "awaiting_approval":
            name = call.get("tool_name") or call.get("name")
            if name and name not in tools:
                tools.append(name)
    return tools


def request_source(row: Dict[str, Any]) -> Dict[str, Any]:
    """``{kind, name, agent_id, workflow_id}`` of a request row read with its agent's and workflow's names.

    The same shape as ``person_requests.notices.source_ref``, without a query per row: ``kind`` is
    ``workflow`` for a step, ``agent`` for a tool call; the name is the agent's, else the workflow's.

    Args:
        row: A row with ``kind``, ``agent_id``, ``agent_name``, ``workflow_id`` and ``workflow_name``.

    Returns:
        The source.
    """
    agent_id, workflow_id = row.get("agent_id"), row.get("workflow_id")
    return {
        "kind": "workflow" if row.get("kind") == "step" else "agent",
        "name": row.get("agent_name") or row.get("workflow_name") or "",
        "agent_id": str(agent_id) if agent_id else None,
        "workflow_id": str(workflow_id) if workflow_id else None,
    }


def starter_conversation_sql(request: str = "pr", user_param: str = ":user_id") -> str:
    """SQL for a request's chat, read only by its starter: someone only asked never gets the run or the chat.

    Args:
        request: The ``person_requests`` alias.
        user_param: The bound parameter naming the reader, with its colon.

    Returns:
        str: A SQL column, ``conversation_id``.
    """
    return f"CASE WHEN {request}.starter_id = {user_param} THEN {request}.conversation_id END AS conversation_id"


def request_item(row: Dict[str, Any]) -> Dict[str, Any]:
    """The fields a request row of Now's Needs you and of the "Waiting for you" toast share.

    Args:
        row: A request row with ``id``, ``kind``, ``title``, ``trigger``, ``conversation_id``
            (:func:`starter_conversation_sql`), ``created_at``, ``deadline`` and what :func:`request_source` reads.

    Returns:
        ``{kind "request", id ("request:<id>"), request_id, request_kind, title, trigger, source,
        conversation_id, created_at, deadline}``.
    """

    def _text(value: Any) -> Optional[str]:
        return value.isoformat() if isinstance(value, datetime) else (str(value) if value is not None else None)

    return {
        "kind": "request",
        "id": f"request:{row['id']}",
        "request_id": _text(row["id"]),
        "request_kind": row.get("kind"),
        "title": row.get("title"),
        "trigger": row.get("trigger"),
        "source": request_source(row),
        "conversation_id": _text(row.get("conversation_id")),
        "created_at": _text(row.get("created_at")),
        "deadline": _text(row.get("deadline")),
    }


def query_rows(conn: Connection, sql: str, params: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Run ``sql`` and return its rows as dicts.

    Args:
        conn: A connection.
        sql: The query.
        params: Its bound parameters.

    Returns:
        The rows, through ``row_to_dict`` (timestamps come back as ISO text).
    """
    return [row_to_dict(r) for r in conn.execute(text(sql), params).fetchall()]


def parse_time(value: Any) -> datetime:
    """``value`` (a datetime or ISO text) as an aware datetime; naive means UTC.

    Args:
        value: The timestamp.

    Returns:
        The aware datetime.

    Raises:
        ValueError: When the text is not ISO 8601.
        TypeError: When ``value`` can't be read as one.
    """
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def as_datetime(value: Any) -> Optional[datetime]:
    """Like ``parse_time``, but ``None`` for an empty or unreadable value.

    Args:
        value: The timestamp (a row value from ``query_rows``, say).

    Returns:
        The aware datetime, or ``None``.
    """
    if value in (None, ""):
        return None
    try:
        return parse_time(value)
    except (TypeError, ValueError):
        return None

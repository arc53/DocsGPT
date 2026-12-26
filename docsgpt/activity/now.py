"""The Activity › Now snapshot: what runs for a user right now, what waits for
them, and what runs in the next day.

Each kind of work keeps its state in its own table; this module only reads
them, one bounded query per kind, and folds them into one payload. Live
updates come from the events each kind already publishes; the client refetches
this snapshot on them.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

from docsgpt.activity.common import (
    approval_tools,
    as_datetime,
    in_workspace_sql,
    owner_team_sql,
    query_rows,
    request_item,
    schedule_team_sql,
    starter_conversation_sql,
    waiting_call_sql,
    workflow_run_team_sql,
    workspace_params,
)
from docsgpt.activity.flags import list_runs
from docsgpt.activity.labels import tool_labels
from docsgpt.activity.syncs import LATE_GRACE, due_batches
from docsgpt.agents.scheduler_utils import ScheduleValidationError, autopause_threshold, cron_runs
from docsgpt.background.service import job_summary
from docsgpt.person_requests.notices import person_labels, person_ref
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.person_requests import answerable_sql, may_answer_sql
from docsgpt.storage.db.repositories.workflow_runs import run_reach_sql
from docsgpt.workspaces.context import Workspace
from docsgpt.workspaces.principal import canonical_team_id, team_of_principal
from docsgpt.workspaces.roles import role_at_least

logger = logging.getLogger(__name__)

#: A chat answer whose heartbeat is older than this is not running any more
#: (the stream ticker stamps it every 30 s; the reconciler sweeps it later).
CHAT_FRESH_SECONDS = 90

#: How far ahead "Up next" looks.
UP_NEXT_WINDOW = timedelta(hours=24)

#: Rows per kind; a user with more than this running at once is an outlier.
PER_KIND_LIMIT = 50

#: Occurrences counted per recurring schedule inside the window.
MAX_OCCURRENCES = 500

#: People named on a waiting run's row; ``count`` says how many were asked in all.
ASKED_SHOWN = 5

#: Whether the caller may open a run's open request (``pr``): asked, or its starter (``asked.may_view``).
_MAY_VIEW_REQUEST = "(pr.asked_user_ids @> ARRAY[CAST(:user_id AS text)] OR pr.starter_id = :user_id)"

#: A background job's workspace team (as text): its chat's, else its agent's
#: (``c`` and ``a`` joined on the job's conversation and agent).
_JOB_TEAM = f"(CASE WHEN c.id IS NOT NULL THEN c.team_id::text ELSE {owner_team_sql('a.user_id')} END)"


def _iso(value: Any) -> Optional[str]:
    """A timestamp as ISO text; any other value as text, ``None`` kept."""
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value) if value is not None else None


def _str(value: Any) -> Optional[str]:
    """``value`` as text (a UUID, say), ``None`` kept."""
    return str(value) if value is not None else None


def _running_chats(conn: Connection, user_id: str, team_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Answers being written in the user's listed chats of one workspace (``team_id``, None for Personal).

    A row counts while its heartbeat (or, before the first one, its start) is
    fresh, so an answer whose stream died without ending drops off. An answer
    paused for a tool approval is left out: it waits under ``needs_you``.
    """
    rows = query_rows(
        conn,
        """
        SELECT m.id AS message_id, m.conversation_id, m.status, m.timestamp,
               c.name AS conversation_name, c.agent_id, a.name AS agent_name
        FROM conversation_messages m
        JOIN conversations c ON c.id = m.conversation_id
        LEFT JOIN agents a ON a.id = c.agent_id
        WHERE m.user_id = :user_id
          AND m.status IN ('pending', 'streaming')
          AND c.visibility = 'listed'
          AND {chat_in_workspace}
          AND NOT EXISTS (
              SELECT 1 FROM pending_tool_state p
              WHERE p.conversation_id = m.conversation_id AND p.user_id = m.user_id
                AND p.status = 'pending'
                AND p.agent_config ->> 'reserved_message_id' = m.id::text
          )
          AND COALESCE(
                (m.message_metadata ->> 'last_heartbeat_at')::timestamptz,
                m.timestamp
              ) > now() - make_interval(secs => :fresh)
        ORDER BY m.timestamp ASC
        LIMIT :limit
        """.format(chat_in_workspace=in_workspace_sql("c.team_id::text")),
        {"user_id": user_id, "fresh": CHAT_FRESH_SECONDS, "limit": PER_KIND_LIMIT, **workspace_params(team_id)},
    )
    return [
        {
            "kind": "chat",
            "id": _str(r["message_id"]),
            "message_id": _str(r["message_id"]),
            "conversation_id": _str(r["conversation_id"]),
            "title": r.get("conversation_name") or None,
            "agent_id": _str(r.get("agent_id")),
            "agent_name": r.get("agent_name"),
            "status": r.get("status"),
            "started_at": _iso(r.get("timestamp")),
            "workflow": False,
        }
        for r in rows
    ]


def _running_api(conn: Connection, user_id: str) -> List[Dict[str, Any]]:
    """Answers being written through the API on the user's agents, one row per agent.

    ``user_id`` is the agents' owner: the caller in Personal, the team's
    principal in a team workspace.

    API, OpenAI-compatible and shared-agent calls write hidden conversations,
    some under the caller's user id; a busy agent would flood the list, so
    each agent is one row whose ``count`` is its requests. The agent's Logs
    list them one by one. An answer paused for a tool approval is left out,
    as in ``_running_chats``: it waits under ``needs_you``.
    """
    rows = query_rows(
        conn,
        """
        SELECT c.agent_id, a.name AS agent_name, COUNT(*) AS count,
               MIN(m.timestamp) AS started_at, array_agg(m.id::text) AS message_ids
        FROM conversation_messages m
        JOIN conversations c ON c.id = m.conversation_id
        JOIN agents a ON a.id = c.agent_id
        WHERE a.user_id = :user_id
          AND c.visibility <> 'listed'
          AND m.status IN ('pending', 'streaming')
          AND NOT EXISTS (
              SELECT 1 FROM pending_tool_state p
              WHERE p.conversation_id = m.conversation_id AND p.user_id = m.user_id
                AND p.status = 'pending'
                AND p.agent_config ->> 'reserved_message_id' = m.id::text
          )
          AND COALESCE(
                (m.message_metadata ->> 'last_heartbeat_at')::timestamptz,
                m.timestamp
              ) > now() - make_interval(secs => :fresh)
        GROUP BY c.agent_id, a.name
        ORDER BY MIN(m.timestamp) ASC
        LIMIT :limit
        """,
        {"user_id": user_id, "fresh": CHAT_FRESH_SECONDS, "limit": PER_KIND_LIMIT},
    )
    return [
        {
            "kind": "api",
            "id": f"api:{r['agent_id']}",
            "title": r.get("agent_name"),
            "agent_id": _str(r["agent_id"]),
            "agent_name": r.get("agent_name"),
            "count": int(r.get("count") or 0),
            "started_at": _iso(r.get("started_at")),
            "workflow": False,
            # For ``_fold_workflows`` only; it drops them.
            "message_ids": list(r.get("message_ids") or []),
        }
        for r in rows
    ]


def _job_fraction(progress: Any) -> Optional[float]:
    """A job's ``{"last", "percent"}`` progress as the 0-1 fraction every Now row carries.

    Args:
        progress: The job's stored progress (see ``background/watch.py``).

    Returns:
        ``percent / 100`` clamped to 0-1, or ``None`` when the job prints none.
    """
    percent = progress.get("percent") if isinstance(progress, dict) else None
    if not isinstance(percent, (int, float)) or isinstance(percent, bool):
        return None
    return min(max(percent / 100, 0.0), 1.0)


def _running_jobs(conn: Connection, user_id: str, team_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Background jobs still working in one workspace, with their tool's label and the job's progress.

    A job belongs to its chat's workspace, or with no chat to its agent's.
    """
    rows = query_rows(
        conn,
        """
        SELECT j.*, c.name AS conversation_name, a.name AS agent_name
        FROM background_jobs j
        LEFT JOIN conversations c ON c.id = j.conversation_id
        LEFT JOIN agents a ON a.id = j.agent_id
        WHERE j.user_id = :user_id AND j.status = 'working'
          AND {job_in_workspace}
        ORDER BY j.created_at ASC
        LIMIT :limit
        """.format(job_in_workspace=in_workspace_sql(_JOB_TEAM)),
        {"user_id": user_id, "limit": PER_KIND_LIMIT, **workspace_params(team_id)},
    )
    labels = tool_labels(conn, user_id, [r.get("tool_name") for r in rows])
    out = []
    for r in rows:
        summary = job_summary(r)
        out.append(
            {
                "kind": "job",
                "id": summary["job_id"],
                "job_id": summary["job_id"],
                "conversation_id": summary.get("conversation_id"),
                "conversation_name": r.get("conversation_name"),
                "title": r.get("conversation_name") or None,
                "agent_id": _str(r.get("agent_id")),
                "agent_name": r.get("agent_name"),
                "tool_name": summary.get("tool_name"),
                "tool_label": labels.get(summary.get("tool_name") or ""),
                "action_name": summary.get("action_name"),
                "job_kind": r.get("kind"),
                "status_message": summary.get("status_message"),
                "progress": _job_fraction(summary.get("progress")),
                "output_tail": summary.get("output_tail"),
                "cancel_requested": summary.get("cancel_requested"),
                "started_at": summary.get("started_at") or _iso(r.get("created_at")),
            }
        )
    return out


def _running_memory_updates(conn: Connection, user_id: str, team_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Automatic memory updates (``docsgpt/memory``) queued or being worked on in one workspace.

    ``status`` is ``pending`` or ``processing``; ``retrying`` marks one whose last try failed.
    """
    rows = query_rows(
        conn,
        """
        SELECT j.*, c.name AS conversation_name, a.name AS agent_name
        FROM memory_updates j
        LEFT JOIN conversations c ON c.id = j.conversation_id
        LEFT JOIN agents a ON a.id = j.agent_id
        WHERE j.user_id = :user_id AND j.status IN ('pending', 'processing')
          AND {update_in_workspace}
        ORDER BY j.created_at ASC
        LIMIT :limit
        """.format(update_in_workspace=in_workspace_sql(_JOB_TEAM)),
        {"user_id": user_id, "limit": PER_KIND_LIMIT, **workspace_params(team_id)},
    )
    return [
        {
            "kind": "memory",
            "id": str(r["id"]),
            "conversation_id": _str(r.get("conversation_id")),
            "conversation_name": r.get("conversation_name"),
            "title": r.get("conversation_name") or None,
            "agent_id": _str(r.get("agent_id")),
            "agent_name": r.get("agent_name"),
            "status": r.get("status"),
            "retrying": bool(r.get("error")),
            "started_at": _iso(r.get("created_at")),
        }
        for r in rows
    ]


def _running_schedule_runs(conn: Connection, user_id: str, team_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Scheduled runs pending or running in one workspace, oldest slot first."""
    rows = query_rows(
        conn,
        """
        SELECT sr.id, sr.schedule_id, sr.status, sr.started_at, sr.scheduled_for,
               sr.trigger_source, s.name, s.instruction, s.agent_id,
               a.name AS agent_name
        FROM schedule_runs sr
        JOIN schedules s ON s.id = sr.schedule_id
        LEFT JOIN agents a ON a.id = s.agent_id
        WHERE sr.user_id = :user_id AND sr.status IN ('pending', 'running')
          AND {schedule_in_workspace}
        ORDER BY sr.scheduled_for ASC
        LIMIT :limit
        """.format(schedule_in_workspace=in_workspace_sql(schedule_team_sql())),
        {"user_id": user_id, "limit": PER_KIND_LIMIT, **workspace_params(team_id)},
    )
    return [
        {
            "kind": "schedule",
            "id": _str(r["id"]),
            "run_id": _str(r["id"]),
            "schedule_id": _str(r["schedule_id"]),
            "title": r.get("name") or (r.get("instruction") or "")[:80] or None,
            "agent_id": _str(r.get("agent_id")),
            "agent_name": r.get("agent_name"),
            "status": r.get("status"),
            "trigger_source": r.get("trigger_source"),
            "scheduled_for": _iso(r.get("scheduled_for")),
            "started_at": _iso(r.get("started_at") or r.get("scheduled_for")),
            "workflow": False,
        }
        for r in rows
    ]


def _running_workflows(
    conn: Connection, user_id: str, team_id: Optional[str] = None, webhook_runs_owner: Optional[str] = None
) -> List[Dict[str, Any]]:
    """Workflow runs still going in one workspace (the one each was started in), with the step they are on.

    A run waiting for a person's answer is still going: it lists with ``status`` ``waiting``, after
    the runs going on, so runs that wait (up to days) never push a running one out of the list.
    Most are folded into the chat, scheduled run or webhook that started them
    (``_fold_workflows``); the agent is the one that ran it (several can share
    a workflow).

    A webhook run of a team's agent is the team principal's and nobody
    started it, so while it waits it is nobody's own: ``webhook_runs_owner``
    (the team's principal, for its Admins) lists those too, in the same order
    and limit. While such a run goes on, its webhook marker stands for it.

    Args:
        conn: A read-only connection.
        user_id: The caller.
        team_id: The workspace's team, None for Personal.
        webhook_runs_owner: The team's principal when the caller is one of its Admins, else None.

    Returns:
        ``workflow`` rows, running first.
    """
    rows = query_rows(
        conn,
        """
        SELECT r.id, r.status, r.started_at, r.workflow_id, r.progress, w.name AS workflow_name,
               r.inputs ->> 'started_by' AS started_by, a.id AS agent_id, a.name AS agent_name,
               pr.id AS request_id, pr.kind AS request_kind, pr.title AS request_title, pr.ask AS request_ask,
               pr.asked_user_ids, pr.deadline AS request_deadline,
               COALESCE({may_answer}, FALSE) AS you_can_answer,
               COALESCE({may_view}, FALSE) AS you_can_view
        FROM workflow_runs r
        JOIN workflows w ON w.id = r.workflow_id
        LEFT JOIN LATERAL (
            -- The agent that ran it; a run from before that was recorded
            -- falls back to the runner's own oldest, never another user's.
            SELECT id, name FROM agents
            WHERE workflow_id = r.workflow_id
              AND CASE WHEN r.inputs ? 'agent_id' THEN id::text = r.inputs ->> 'agent_id'
                       ELSE user_id = r.user_id END
            ORDER BY created_at ASC LIMIT 1
        ) a ON TRUE
        -- What a waiting run waits on: its one open request (a unique partial index).
        LEFT JOIN person_requests pr
          ON r.status = 'waiting' AND pr.workflow_run_id = r.id AND pr.status = 'open'
        WHERE r.status IN ('running', 'waiting')
          AND (r.user_id = :user_id
               OR (r.user_id = :webhook_runs_owner AND r.status = 'waiting'
                   AND r.checkpoint ->> 'trigger' = 'webhook'))
          AND {workflow_in_workspace}
          AND {in_reach}
        ORDER BY r.status = 'waiting', r.started_at ASC
        LIMIT :limit
        """.format(
            workflow_in_workspace=in_workspace_sql(workflow_run_team_sql("r", "w")),
            # Only while the runner may still read it (the run-access rule).
            in_reach=run_reach_sql("r", "w", ":user_id"),
            may_answer=may_answer_sql("pr", ":user_id"),
            may_view=_MAY_VIEW_REQUEST,
        ),
        {
            "user_id": user_id,
            "webhook_runs_owner": webhook_runs_owner,
            "limit": PER_KIND_LIMIT,
            **workspace_params(team_id),
        },
    )
    labels = person_labels(conn, [u for r in rows for u in (r.get("asked_user_ids") or [])[:ASKED_SHOWN]])
    return [
        {
            "kind": "workflow",
            "id": _str(r["id"]),
            "run_id": _str(r["id"]),
            "status": r.get("status"),
            "workflow_id": _str(r["workflow_id"]),
            "title": r.get("agent_name") or r.get("workflow_name"),
            "agent_id": _str(r.get("agent_id")),
            "agent_name": r.get("agent_name"),
            "started_at": _iso(r.get("started_at")),
            "workflow_progress": r.get("progress"),
            "waiting_for": _waiting_for(r, labels),
            # For ``_fold_workflows`` only; it drops it.
            "started_by": r.get("started_by"),
        }
        for r in rows
    ]


def _waiting_tool_runs(conn: Connection, user_id: str, team_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Agent runs the caller set that stopped at a tool call waiting for approval (a ``tool`` request).

    A scheduled run of an agent whose ``unattended_approvals`` asks is saved
    in ``agent_run_pauses`` and its ``schedule_runs`` row already ended, so
    nothing else lists it: it shows here as a ``schedule`` row ``waiting``,
    with the request it waits on as ``waiting_for`` (the shape of a waiting
    workflow run's). Only the request's starter (who set the schedule), in
    the request's workspace, while still in it.
    """
    from docsgpt.storage.db.repositories.person_requests import team_member_sql

    rows = query_rows(
        conn,
        """
        SELECT pr.id AS request_id, pr.kind AS request_kind, pr.title AS request_title, pr.ask AS request_ask,
               pr.asked_user_ids, pr.deadline AS request_deadline, pr.created_at, pr.agent_id,
               a.name AS agent_name,
               p.state ->> 'schedule_run_id' AS schedule_run_id, p.state ->> 'schedule_id' AS schedule_id,
               COALESCE({may_answer}, FALSE) AS you_can_answer, TRUE AS you_can_view
        FROM person_requests pr
        JOIN agent_run_pauses p ON p.id::text = pr.details ->> 'pause_id'
        LEFT JOIN agents a ON a.id = pr.agent_id
        WHERE pr.kind = 'tool' AND pr.status = 'open' AND pr.starter_id = :user_id
          AND pr.team_id IS NOT DISTINCT FROM CAST(:tool_team_id AS uuid)
          AND {in_team}
        ORDER BY pr.created_at ASC
        LIMIT :limit
        """.format(may_answer=may_answer_sql("pr", ":user_id"), in_team=team_member_sql("pr", ":user_id")),
        {"user_id": user_id, "tool_team_id": team_id, "limit": PER_KIND_LIMIT},
    )
    labels = person_labels(conn, [u for r in rows for u in (r.get("asked_user_ids") or [])[:ASKED_SHOWN]])
    return [
        {
            "kind": "schedule",
            "id": r.get("schedule_run_id") or _str(r["request_id"]),
            "run_id": r.get("schedule_run_id"),
            "schedule_id": r.get("schedule_id"),
            "title": r.get("agent_name") or r.get("request_title"),
            "agent_id": _str(r.get("agent_id")),
            "agent_name": r.get("agent_name"),
            "status": "waiting",
            "started_at": _iso(r.get("created_at")),
            "workflow": False,
            "waiting_for": _waiting_for(r, labels),
        }
        for r in rows
    ]


def _waiting_for(row: Dict[str, Any], labels: Dict[str, str]) -> Optional[Dict[str, Any]]:
    """Who a waiting run waits for, from its open request, for the Running row's "Waiting for {name}".

    The frontend words the line: one person by name, a role by its wording,
    and says so when the caller is among those who may answer (the request is
    then in their Needs you too).

    Args:
        row: A ``_running_workflows`` row with its open request's columns.
        labels: ``{user_id: label}`` of the people asked.

    Returns:
        ``{request_id, request_kind, title, mode, role, asked, count, deadline,
        you_can_answer, you_can_view}``, or None for a run that waits on nothing
        (running). ``you_can_view``: the caller may open the request (asked or
        its starter); a team's Admin sees a webhook run's row either way.
    """
    if not row.get("request_id"):
        return None
    ask = row.get("request_ask") if isinstance(row.get("request_ask"), dict) else {}
    asked = list(row.get("asked_user_ids") or [])
    return {
        "request_id": _str(row["request_id"]),
        "request_kind": row.get("request_kind"),
        "title": row.get("request_title"),
        "mode": ask.get("mode"),
        "role": ask.get("role") if ask.get("mode") == "roles" else None,
        "asked": [person_ref(u, labels) for u in asked[:ASKED_SHOWN]],
        "count": len(asked),
        "deadline": _iso(row.get("request_deadline")),
        "you_can_answer": bool(row.get("you_can_answer")),
        "you_can_view": bool(row.get("you_can_view")),
    }


def _marker_started(marker: Dict[str, Any]) -> Optional[str]:
    """When a Redis run marker was set, as ISO text, or ``None`` when it has no start."""
    started = marker.get("started_at")
    if started is None:
        return None
    return datetime.fromtimestamp(float(started), tz=timezone.utc).isoformat()


def _running_ingests(conn: Connection, user_id: str, markers: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Knowledge being indexed: each source's marker and its chunk progress.

    ``user_id`` owns the sources (the caller, or a team's principal);
    ``markers`` are already the workspace's (``_workspace_markers``).

    The marker (set when the ingest is queued) gives the start, the name and
    what kind of ingest it is; it is the only trace of a new upload, which has
    no source row until it ends, while its files are being read. The progress
    row, once chunks are embedding, gives how far along it is. A source with
    progress but no marker (Redis lost it) still shows, without a start.
    """
    by_source = {
        str(marker["source_id"]): marker
        for marker in markers
        if marker.get("kind") == "ingest" and marker.get("source_id")
    }
    # Two lookups an index can serve, rather than one OR that scans every
    # source's row: the marked sources by key, whatever their status (a
    # re-index of a stalled source needs its row), and the user's unfinished
    # ingests that are still active (stalled ones would fill the limit).
    rows = query_rows(
        conn,
        """
        SELECT * FROM (
            SELECT p.source_id, s.name, p.status, p.total_chunks, p.embedded_chunks, p.last_updated
            FROM ingest_chunk_progress p
            LEFT JOIN sources s ON s.id = p.source_id
            WHERE p.source_id = ANY(CAST(:marked AS uuid[]))
            UNION
            SELECT p.source_id, s.name, p.status, p.total_chunks, p.embedded_chunks, p.last_updated
            FROM sources s
            JOIN ingest_chunk_progress p ON p.source_id = s.id
            WHERE s.user_id = :user_id
              AND p.status = 'active'
              AND p.embedded_chunks < p.total_chunks
        ) progress
        ORDER BY last_updated ASC
        LIMIT :limit
        """,
        {
            "user_id": user_id,
            "marked": [sid for sid in by_source if looks_like_uuid(sid)],
            "limit": PER_KIND_LIMIT,
        },
    )
    progress = {str(r["source_id"]): r for r in rows}
    out = []
    for source_id in list(by_source) + [sid for sid in progress if sid not in by_source]:
        marker = by_source.get(source_id) or {}
        row = progress.get(source_id)
        name = (row or {}).get("name")
        started = as_datetime(_marker_started(marker))
        updated = as_datetime((row or {}).get("last_updated"))
        if row is not None and started is not None and updated is not None and updated < started:
            # A re-index or sync: the row is the last run's until this one
            # starts embedding.
            row = None
        if row is not None and row.get("status") == "stalled":
            continue
        total = int(row.get("total_chunks") or 0) if row else 0
        done = int(row.get("embedded_chunks") or 0) if row else 0
        out.append(
            {
                "kind": "ingest",
                "id": source_id,
                "source_id": source_id,
                "title": marker.get("name") or name,
                "operation": marker.get("operation"),
                "stage": "embedding" if total else "reading",
                "progress": (done / total) if total else None,
                "embedded_chunks": done,
                "total_chunks": total,
                "started_at": _marker_started(marker),
            }
        )
    return out


def _workspace_markers(
    conn: Connection, user_id: str, team_id: Optional[str], agents_owner: Optional[str] = None
) -> List[Dict[str, Any]]:
    """The Redis run markers that belong in one workspace's Now.

    The caller's own markers, plus (``agents_owner``) the webhook runs of a
    team's agents, whose markers sit under the team's principal. A marker
    whose source or agent is known and lives in another workspace is left
    out. An ingest with no row yet (a new upload still being read) is placed
    by the ``team_id`` its marker carries, Personal when it has none.

    Args:
        conn: A read-only connection.
        user_id: The caller.
        team_id: The workspace's team, None for Personal.
        agents_owner: The team's principal when the caller may see its agents' traffic.

    Returns:
        Marker dicts, oldest first, each once.
    """
    markers = list_runs(user_id)
    if agents_owner:
        markers += [m for m in list_runs(agents_owner) if m.get("kind", "webhook") == "webhook"]
    refs: Dict[str, str] = {}
    for marker in markers:
        ref = marker.get("source_id") if marker.get("kind") == "ingest" else marker.get("agent_id")
        if ref and looks_like_uuid(str(ref)):
            refs[str(id(marker))] = str(ref).lower()
    owners: Dict[str, Any] = {}
    if refs:
        ids = sorted(set(refs.values()))
        for row in conn.execute(
            text(
                "SELECT id::text, user_id FROM sources WHERE id = ANY(CAST(:ids AS uuid[])) "
                "UNION ALL SELECT id::text, user_id FROM agents WHERE id = ANY(CAST(:ids AS uuid[]))"
            ),
            {"ids": ids},
        ).fetchall():
            owners[str(row[0]).lower()] = row[1]
    out: List[Dict[str, Any]] = []
    seen: set = set()
    team_id = canonical_team_id(team_id)
    for marker in sorted(markers, key=lambda item: item.get("started_at") or 0):
        ref = refs.get(str(id(marker)))
        if ref in owners:
            if team_of_principal(owners[ref]) != team_id:
                continue
        elif marker.get("kind") == "ingest" and canonical_team_id(marker.get("team_id")) != team_id:
            # A new upload, no row yet: its marker names the workspace it runs
            # in (one set before the field existed has none: Personal).
            continue
        key = (marker.get("kind"), marker.get("id"))
        if key in seen:
            continue
        seen.add(key)
        out.append(marker)
    return out


def _running_webhooks(markers: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Agent webhook runs in flight, from their Redis markers (they write no row until they end)."""
    out = []
    for marker in markers:
        if marker.get("kind", "webhook") != "webhook":
            continue
        out.append(
            {
                "kind": "webhook",
                "id": _str(marker.get("id")),
                "title": marker.get("agent_name"),
                "agent_id": _str(marker.get("agent_id")),
                "agent_name": marker.get("agent_name"),
                "started_at": _marker_started(marker),
            }
        )
    return out


def _absorb(host: Dict[str, Any], flow: Dict[str, Any]) -> None:
    """Fold one workflow run into the row that started it: its step and, while it waits, who it waits for."""
    host["workflow"] = True
    host["workflow_progress"] = flow.get("workflow_progress")
    if flow.get("waiting_for"):
        host["waiting_for"] = flow["waiting_for"]


def _fold_workflows(running: List[Dict[str, Any]], workflows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Fold each workflow run into the chat, scheduled run or webhook run that started it.

    A workflow agent's chat, scheduled run or webhook run also writes a
    ``workflow_runs`` row; listing both would show one piece of work twice.
    A run names what started it (``started_by``: the chat or API answer's
    message id, the scheduled run's id or the webhook's task id), and goes
    there; the host takes the run's step (``workflow_progress``). A run that
    names nothing (one from before ``started_by``) is matched by agent,
    oldest run to oldest host left, one run per host. Runs of API answers go
    into the agent's API row, which stands for many requests, as do unnamed
    runs left over; a run with nothing to fold into (a builder preview) is
    listed on its own.
    """
    by_id: Dict[str, Dict[str, Any]] = {}
    api_by_message: Dict[str, Dict[str, Any]] = {}
    for item in running:
        if item["kind"] == "chat" and item.get("message_id"):
            by_id[item["message_id"]] = item
        elif item["kind"] in ("schedule", "webhook") and item.get("id"):
            by_id[item["id"]] = item
        elif item["kind"] == "api":
            for message_id in item.pop("message_ids", None) or []:
                api_by_message[message_id] = item
    api_rows = {item["agent_id"]: item for item in running if item["kind"] == "api"}
    claimed = set()
    unnamed = []
    standalone = []
    # Rows left on their own keep the query's order (running before waiting).
    order = {id(flow): index for index, flow in enumerate(workflows)}
    for flow in workflows:
        started_by = flow.pop("started_by", None)
        if not started_by:
            unnamed.append(flow)
        elif started_by in by_id and id(by_id[started_by]) not in claimed:
            host = by_id[started_by]
            claimed.add(id(host))
            _absorb(host, flow)
        elif started_by in api_by_message:
            api_by_message[started_by]["workflow"] = True
        else:
            standalone.append(flow)
    hosts: Dict[str, List[Dict[str, Any]]] = {}
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    for item in sorted(running, key=lambda entry: as_datetime(entry.get("started_at")) or oldest):
        if item["kind"] in ("chat", "schedule", "webhook") and item.get("agent_id") and id(item) not in claimed:
            hosts.setdefault(item["agent_id"], []).append(item)
    for flow in unnamed:
        waiting = hosts.get(flow.get("agent_id")) if flow.get("agent_id") else None
        if waiting:
            host = waiting.pop(0)
            _absorb(host, flow)
        elif flow.get("agent_id") in api_rows:
            api_rows[flow["agent_id"]]["workflow"] = True
        else:
            standalone.append(flow)
    return sorted(standalone, key=lambda flow: order[id(flow)])


# The pause each kind of "needs you" item waits on.
_PAUSE_TYPES = {"approval": "awaiting_approval", "question": "awaiting_answer"}


def _paused_turns(conn: Connection, user_id: str, kind: str, team_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Paused turns waiting on the user, soonest to expire first.

    An ``approval`` waits for the user to approve a tool call and lists the
    ``tools`` waiting; a ``question`` waits for answers to the assistant's
    questions and has no ``tools``. Select one action per turn before applying
    the per-kind limit, so mixed turns do not crowd other questions out.

    Args:
        conn: A read-only connection.
        user_id: Whose turns.
        kind: ``approval`` or ``question``.
        team_id: The workspace (its chats only); None for Personal.

    Returns:
        ``kind`` items, ``id`` ``<kind>:<conversation_id>``.
    """
    pause_type = _PAUSE_TYPES[kind]
    rows = query_rows(
        conn,
        """
        SELECT p.conversation_id, p.created_at, p.expires_at, p.pending_tool_calls,
               c.name AS conversation_name, c.agent_id, a.name AS agent_name
        FROM pending_tool_state p
        JOIN conversations c ON c.id = p.conversation_id
        LEFT JOIN agents a ON a.id = c.agent_id
        WHERE p.user_id = :user_id
          AND p.status = 'pending'
          AND p.expires_at > now()
          AND {chat_in_workspace}
          AND ({waiting_call}) = :pause_type
        ORDER BY p.expires_at ASC
        LIMIT :limit
        """.format(
            chat_in_workspace=in_workspace_sql("c.team_id::text"),
            waiting_call=waiting_call_sql(),
        ),
        {"user_id": user_id, "pause_type": pause_type, "limit": PER_KIND_LIMIT, **workspace_params(team_id)},
    )
    out = []
    for r in rows:
        item: Dict[str, Any] = {
            "kind": kind,
            "id": f"{kind}:{r['conversation_id']}",
            "conversation_id": _str(r["conversation_id"]),
            "title": r.get("conversation_name") or None,
            "agent_id": _str(r.get("agent_id")),
            "agent_name": r.get("agent_name"),
            "created_at": _iso(r.get("created_at")),
            "expires_at": _iso(r.get("expires_at")),
        }
        if kind == "approval":
            item["tools"] = approval_tools(r.get("pending_tool_calls"))
        out.append(item)
    return out


def _open_requests(conn: Connection, user_id: str, team_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Open requests the user may answer in one workspace, soonest deadline first (Needs you).

    The rule is ``may_answer_sql``: asked, still in the team and, for a role,
    still holding it. A request past its deadline that the sweep has not
    expired yet is left out: nobody can answer it any more. Someone only asked
    never gets the run or the chat; the starter (asked too) gets the chat the
    run started from, whose card they can answer in.

    Args:
        conn: A read-only connection.
        user_id: The person.
        team_id: The workspace; None for Personal.

    Returns:
        ``request`` items, ``id`` ``request:<request id>``.
    """
    rows = query_rows(
        conn,
        """
        SELECT pr.id, pr.kind, pr.title, pr.trigger, pr.starter_id, pr.deadline, pr.created_at,
               pr.agent_id, a.name AS agent_name, w.id AS workflow_id, w.name AS workflow_name,
               {conversation}
        FROM person_requests pr
        LEFT JOIN agents a ON a.id = pr.agent_id
        LEFT JOIN workflow_runs r ON r.id = pr.workflow_run_id
        LEFT JOIN workflows w ON w.id = r.workflow_id
        WHERE {answerable}
          AND {request_in_workspace}
        ORDER BY pr.deadline ASC, pr.id ASC
        LIMIT :limit
        """.format(
            conversation=starter_conversation_sql("pr", ":user_id"),
            answerable=answerable_sql("pr", ":user_id"),
            request_in_workspace=in_workspace_sql("pr.team_id::text"),
        ),
        {"user_id": user_id, "limit": PER_KIND_LIMIT, **workspace_params(team_id)},
    )
    labels = person_labels(conn, [r.get("starter_id") for r in rows])
    return [
        {
            **request_item(r),
            "starter": person_ref(r.get("starter_id"), labels),
            "agent_id": _str(r.get("agent_id")),
            "agent_name": r.get("agent_name"),
        }
        for r in rows
    ]


def _soonest_deadline(items: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The Needs you item that runs out first, of any kind, for the stat card's sub-line.

    Args:
        items: Needs you items; a request's time is its ``deadline``, a paused turn's its ``expires_at``.

    Returns:
        ``{kind, id, at}``, or None when nothing waiting has a deadline.
    """
    best: Optional[tuple] = None
    for item in items:
        at = item.get("deadline") if item.get("kind") == "request" else item.get("expires_at")
        moment = as_datetime(at)
        if moment is not None and (best is None or moment < best[0]):
            best = (moment, item, at)
    if best is None:
        return None
    return {"kind": best[1]["kind"], "id": best[1]["id"], "at": best[2]}


def _autopaused_schedules(conn: Connection, user_id: str, team_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Schedules the scheduler paused after repeated failures, with their last error.

    Only a paused schedule at or past ``SCHEDULE_AUTOPAUSE_FAILURES``
    consecutive failures counts, so a healthy one paused by hand stays out:
    the SQL form of ``scheduler_utils.is_autopaused``. With auto-pause off
    (threshold below 1) none counts, so this returns ``[]`` without a query:
    a threshold of 0 in the filter would match every paused schedule.

    Args:
        conn: Open database connection.
        user_id: Owner of the schedules.
        team_id: Workspace team, or None for the personal workspace.

    Returns:
        One ``schedule_paused`` item per autopaused schedule, newest first.
    """
    threshold = autopause_threshold()
    if threshold < 1:
        return []
    rows = query_rows(
        conn,
        """
        SELECT s.id, s.name, s.instruction, s.agent_id, s.consecutive_failure_count,
               s.updated_at, a.name AS agent_name,
               last.error_type AS last_error_type, last.error AS last_error,
               last.finished_at AS last_failed_at
        FROM schedules s
        LEFT JOIN agents a ON a.id = s.agent_id
        LEFT JOIN LATERAL (
            SELECT error_type, error, finished_at FROM schedule_runs
            WHERE schedule_id = s.id AND status IN ('failed', 'timeout')
            ORDER BY scheduled_for DESC LIMIT 1
        ) last ON TRUE
        WHERE s.user_id = :user_id
          AND s.status = 'paused'
          AND s.trigger_type <> 'monitor'
          AND s.consecutive_failure_count >= :threshold
          AND {schedule_in_workspace}
        ORDER BY s.updated_at DESC
        LIMIT :limit
        """.format(schedule_in_workspace=in_workspace_sql(schedule_team_sql())),
        {"user_id": user_id, "threshold": threshold, "limit": PER_KIND_LIMIT, **workspace_params(team_id)},
    )
    return [
        {
            "kind": "schedule_paused",
            "id": f"schedule:{r['id']}",
            "schedule_id": _str(r["id"]),
            "title": r.get("name") or (r.get("instruction") or "")[:80] or None,
            "agent_id": _str(r.get("agent_id")),
            "agent_name": r.get("agent_name"),
            "failures": int(r.get("consecutive_failure_count") or 0),
            "last_error_type": r.get("last_error_type"),
            "last_error": (r.get("last_error") or "")[:300] or None,
            "last_failed_at": _iso(r.get("last_failed_at")),
        }
        for r in rows
    ]


def _occurrences(row: Dict[str, Any], start: datetime, end: datetime) -> int:
    """How many times a schedule fires in ``[start, end)``.

    An overdue run (``next_run_at`` already past, the scheduler behind) is not
    counted: it is due now, not planned.
    """
    first = as_datetime(row.get("next_run_at"))
    if first is None or first >= end:
        return 0
    if row.get("trigger_type") != "recurring" or not row.get("cron"):
        return 1 if first >= start else 0
    stop = end
    end_at = as_datetime(row.get("end_at"))
    if end_at is not None:
        # The dispatcher still runs a slot at end_at itself; the window's
        # own end stays exclusive.
        stop = min(stop, end_at + timedelta(microseconds=1))
    try:
        if first >= start:
            # The stored next run counts itself, then the cron from there.
            if first >= stop:
                return 0
            rest = cron_runs(row["cron"], row.get("timezone"), after=first, until=stop, limit=MAX_OCCURRENCES - 1)
            return 1 + len(rest)
        return len(
            cron_runs(
                row["cron"], row.get("timezone"),
                after=start - timedelta(seconds=1), until=stop, limit=MAX_OCCURRENCES,
            )
        )
    except ScheduleValidationError:
        return 1


def _up_next(conn: Connection, user_id: str, now: datetime, team_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Active schedules of one workspace due in the next ``UP_NEXT_WINDOW``, with how often each fires in it."""
    end = now + UP_NEXT_WINDOW
    rows = query_rows(
        conn,
        """
        SELECT s.id, s.name, s.instruction, s.agent_id, s.trigger_type, s.cron,
               s.timezone, s.next_run_at, s.end_at, s.origin_conversation_id,
               a.name AS agent_name, c.name AS origin_conversation_name
        FROM schedules s
        LEFT JOIN agents a ON a.id = s.agent_id
        LEFT JOIN conversations c ON c.id = s.origin_conversation_id
        WHERE s.user_id = :user_id
          AND s.status = 'active'
          AND s.trigger_type <> 'monitor'
          AND s.next_run_at IS NOT NULL
          AND s.next_run_at < :end
          AND {schedule_in_workspace}
        ORDER BY s.next_run_at ASC
        LIMIT :limit
        """.format(schedule_in_workspace=in_workspace_sql(schedule_team_sql())),
        {"user_id": user_id, "end": end, "limit": PER_KIND_LIMIT, **workspace_params(team_id)},
    )
    out = []
    for r in rows:
        out.append(
            {
                "kind": "schedule",
                "id": f"schedule:{r['id']}",
                "schedule_id": _str(r["id"]),
                "name": r.get("name") or (r.get("instruction") or "")[:80] or None,
                "agent_id": _str(r.get("agent_id")),
                "agent_name": r.get("agent_name"),
                "trigger_type": r.get("trigger_type"),
                "cron": r.get("cron"),
                "timezone": r.get("timezone"),
                "next_run_at": _iso(r.get("next_run_at")),
                "origin_conversation_id": _str(r.get("origin_conversation_id")),
                "origin_conversation_name": r.get("origin_conversation_name"),
                "runs_in_window": _occurrences(r, now, end),
            }
        )
    return out


def _failed_last_day(conn: Connection, user_id: str, team_id: Optional[str] = None) -> int:
    """How many scheduled runs, background jobs and memory updates of one workspace failed in the last 24 hours.

    A scheduled run that ended at an Ask a Person step because its request
    expired or was cancelled is not counted: History shows it as such, not as
    failed. Nor is one that could not finish after a person's tool request
    stopped one of its calls (denied it, let it expire, cancelled it).
    """
    scalar = conn.execute(
        text(
            """
            SELECT
              (SELECT COUNT(*) FROM schedule_runs sr
               JOIN schedules s ON s.id = sr.schedule_id
               LEFT JOIN agents a ON a.id = s.agent_id
               WHERE sr.user_id = :user_id AND sr.status IN ('failed', 'timeout')
                 -- Ended because nobody answered its request in time, it was cancelled, or a person denied
                 -- a tool call it needed: no failure.
                 AND COALESCE(sr.error_type, '') NOT IN ('request_expired', 'request_cancelled', 'request_denied')
                 AND COALESCE(sr.finished_at, sr.scheduled_for) > now() - interval '24 hours'
                 AND {schedule_in_workspace})
            + (SELECT COUNT(*) FROM background_jobs j
               LEFT JOIN conversations c ON c.id = j.conversation_id
               LEFT JOIN agents a ON a.id = j.agent_id
               WHERE j.user_id = :user_id AND j.status IN ('failed', 'lost')
                 AND COALESCE(j.finished_at, j.last_updated_at) > now() - interval '24 hours'
                 AND {job_in_workspace})
            + (SELECT COUNT(*) FROM memory_updates j
               LEFT JOIN conversations c ON c.id = j.conversation_id
               LEFT JOIN agents a ON a.id = j.agent_id
               WHERE j.user_id = :user_id AND j.status = 'failed' AND j.finished_at > now() - interval '24 hours'
                 AND {job_in_workspace})
            """.format(
                schedule_in_workspace=in_workspace_sql(schedule_team_sql()),
                job_in_workspace=in_workspace_sql(_JOB_TEAM),
            )
        ),
        {"user_id": user_id, **workspace_params(team_id)},
    ).scalar()
    return int(scalar or 0)


def _failed_conversations(conn: Connection, user_id: str, team_id: Optional[str] = None) -> List[str]:
    """Unread chats whose latest answer, or latest background job, failed.

    An answer its user ended before it wrote anything (stopped it, or left
    for another chat or reloaded) is failed too, but not counted: the same
    codes ``finalize_message`` leaves unmarked (``_USER_ENDED_CODES``). A job counts only if it ended after the user last read the
    chat (``read_at``, or never read): one that failed before was seen, and
    a later reply must not bring it back. Cleared the way the unread mark
    is: by opening the chat.
    """
    rows = conn.execute(
        text(
            """
            SELECT c.id FROM conversations c
            WHERE c.user_id = :user_id
              AND c.unread_at IS NOT NULL
              AND {chat_in_workspace}
              AND (
                (SELECT CASE
                            WHEN c.read_at IS NULL
                              OR COALESCE(j.finished_at, j.last_updated_at) > c.read_at
                            THEN j.status
                        END
                 FROM background_jobs j
                 WHERE j.conversation_id = c.id
                 ORDER BY j.created_at DESC LIMIT 1) IN ('failed', 'lost')
                OR (SELECT CASE
                               WHEN m.message_metadata ->> 'error_code' IN ('stopped', 'client_disconnect')
                               THEN 'stopped'
                               ELSE m.status
                           END
                    FROM conversation_messages m
                    WHERE m.conversation_id = c.id
                    ORDER BY m.position DESC LIMIT 1) = 'failed'
              )
            LIMIT :limit
            """.format(chat_in_workspace=in_workspace_sql("c.team_id::text"))
        ),
        {"user_id": user_id, "limit": PER_KIND_LIMIT, **workspace_params(team_id)},
    ).fetchall()
    return [str(r[0]) for r in rows]


def build_now(
    conn: Connection, user_id: str, *, now: Optional[datetime] = None, workspace: Optional[Workspace] = None
) -> Dict[str, Any]:
    """Collect what runs now, what waits for the user, and what runs next, in one workspace.

    In a team workspace the caller sees their own chats, jobs and schedule
    runs there, the team's ingests and knowledge syncs, and (Editors and up,
    who may read the agents' logs) the API and webhook traffic on the team's
    agents. Personal shows nothing of any team.

    Args:
        conn: A read-only connection.
        user_id: Whose activity.
        now: The current time (tests).
        workspace: From ``current_workspace``; None means Personal.

    Returns:
        ``{running, needs_you, up_next, approval_conversations,
        failed_conversations, stats}``. ``needs_you`` starts with the
        open requests the caller may answer (``request``), then the paused
        turns and schedules. A waiting workflow run under ``running`` carries
        ``waiting_for``; a team's Admins also get its webhook runs that wait. ``approval_conversations`` lists the
        chats paused on an approval or on clarifying questions. ``running`` and ``needs_you`` items
        carry a ``kind``; ``stats`` holds ``next_24h``, ``failed_24h``,
        ``soonest_deadline`` and ``waiting_runs``.
        The running and needs-you counts are the client's: it adds what it
        alone knows (answers started since, connections to sign in to).
    """
    current = now or datetime.now(timezone.utc)
    team_id = workspace.team_id if workspace is not None and workspace.is_team else None
    # Whose agents and sources: the caller's in Personal, the team's in a team.
    owner = workspace.owner_id if team_id else user_id
    sees_agent_traffic = team_id is None or role_at_least(workspace.role, "editor")
    running: List[Dict[str, Any]] = []
    running += _running_chats(conn, user_id, team_id)
    if sees_agent_traffic:
        running += _running_api(conn, owner)
    running += _running_jobs(conn, user_id, team_id)
    running += _running_memory_updates(conn, user_id, team_id)
    running += _running_schedule_runs(conn, user_id, team_id)
    running += _waiting_tool_runs(conn, user_id, team_id)
    if team_id is None:
        markers = _workspace_markers(conn, user_id, None)
    else:
        markers = _workspace_markers(conn, user_id, team_id, owner if sees_agent_traffic else None)
    running += _running_webhooks(markers)
    # A team's webhook runs that wait are nobody's own: its Admins see them.
    webhook_runs_owner = owner if team_id and role_at_least(workspace.role, "admin") else None
    running += _fold_workflows(running, _running_workflows(conn, user_id, team_id, webhook_runs_owner))
    running += _running_ingests(conn, owner, markers)

    approvals = _paused_turns(conn, user_id, "approval", team_id)
    # A chat may have paused again between the two queries. Keep only one row per chat.
    approval_chats = {item["conversation_id"] for item in approvals}
    questions = [
        item for item in _paused_turns(conn, user_id, "question", team_id)
        if item["conversation_id"] not in approval_chats
    ]
    # Requests first, soonest deadline first, as H3 draws them; then the chat turns.
    requests = _open_requests(conn, user_id, team_id)
    needs_you = requests + approvals + questions + _autopaused_schedules(conn, user_id, team_id)
    up_next = _up_next(conn, user_id, current, team_id)
    # Knowledge syncs join the schedules: the sources due today, batched by frequency and hour.
    syncs = due_batches(conn, owner, current, current + UP_NEXT_WINDOW)
    for batch in syncs:
        # As on the calendar: a time more than LATE_GRACE late (beat behind or
        # stopped) plans nothing. It is still listed, as overdue.
        at = as_datetime(batch["next_run_at"])
        late = at is not None and at < current - LATE_GRACE
        # A batch whose every source is blocked is listed too, and runs nothing.
        batch["runs_in_window"] = 0 if late or not batch["sources"] else 1
    up_next = sorted(up_next + syncs, key=lambda item: as_datetime(item["next_run_at"]) or current)
    return {
        "running": running,
        "needs_you": needs_you,
        "up_next": up_next,
        # The sidebar's "waiting for you" mark: a turn paused on an approval
        # or on clarifying questions both wait for the user, as does a request
        # of the user's own chat run that asks them (its card is in the chat).
        # One turn, one row and one mark.
        "approval_conversations": list(
            dict.fromkeys(
                item["conversation_id"] for item in approvals + questions + requests if item.get("conversation_id")
            )
        ),
        "failed_conversations": _failed_conversations(conn, user_id, team_id),
        "stats": {
            "next_24h": sum(item["runs_in_window"] for item in up_next),
            "failed_24h": _failed_last_day(conn, user_id, team_id),
            # The Needs you card's sub-line: what runs out first, of any kind.
            "soonest_deadline": _soonest_deadline(requests + approvals + questions),
            # Rows under Running that wait for someone's answer: listed, but not work going on.
            "waiting_runs": sum(1 for item in running if item.get("waiting_for") or item.get("status") == "waiting"),
        },
    }

"""The Activity › History list: finished runs of every kind, newest first.

Seven sources are folded into one row shape with one status vocabulary
(``success``, ``failed``, ``timeout``, ``skipped``, ``cancelled``; a request
has ``answered``, ``expired`` or ``cancelled``; a webhook run still waiting
for an answer is ``waiting``):

- **schedule**: ``schedule_runs`` that ended.
- **webhook**: webhook runs, from their ``request_traces`` rows (a webhook run
  has no table of its own), one row per delivery: a run that waited for an
  answer and its resume are one row, ``waiting`` until it ends.
- **workflow**: ``workflow_runs`` that ended, except those a webhook or
  scheduled run already lists (its trace names the workflow run, and a
  scheduled one is also named by the run's ``started_by``). A run lists in
  the workspace it was started in (``workflow_run_team_sql``) while its
  runner may still read it.
- **job**: ``background_jobs`` that ended.
- **monitor**: ``conversation_wakes`` a monitor, trigger link or approval
  link delivered to its conversation.
- **request**: ``person_requests`` that closed (answered, expired or
  cancelled), for each person asked and for the starter, while they are in
  its workspace. Its run and chat are named only to the starter.
- **memory**: ``memory_updates`` (what an agent saved to its memory by itself)
  that changed a file or failed. One that found nothing worth saving is not listed.

A workflow run that waited for answers says for how long in all
(``waited_ms``); one that ended because its request expired or was
cancelled names that reason (``error_type``) and is ``expired`` or
``cancelled``, so it reads, and filters, apart from a failure. So does a
scheduled run that could not finish after a person's tool request stopped one
of its calls; one a person denied (``request_denied``) is ``denied``.

Settings › Logs stays the raw, technical log; this is the readable "what did
my automations do" view.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

from docsgpt.activity.common import (
    WS_PARAM,
    owner_team_sql,
    schedule_team_sql,
    workflow_run_team_sql,
    workspace_params,
)
from docsgpt.activity.labels import tool_labels
from docsgpt.person_requests.notices import person_labels, person_ref, request_source
from docsgpt.person_requests.state import answer_ref
from docsgpt.storage.db.base_repository import like_escape, row_to_dict
from docsgpt.storage.db.repositories.person_requests import answerable_sql, team_member_sql
from docsgpt.storage.db.repositories.workflow_runs import run_reach_sql

KINDS = ("schedule", "webhook", "workflow", "job", "monitor", "request", "memory")
STATUSES = ("success", "failed", "timeout", "skipped", "cancelled", "answered", "expired", "denied")

#: Kinds whose row is one workflow run, which may have waited for answers.
_WAITING_KINDS = ("workflow", "webhook")

#: Default and widest look-back, in days (traces are kept 30 days by default,
#: scheduled runs 90, background jobs 7).
DEFAULT_DAYS = 30
MAX_DAYS = 90

#: Rows per page.
DEFAULT_LIMIT = 50
MAX_LIMIT = 200

#: The furthest a page may start; any page past the runs is empty anyway,
#: and Postgres rejects an OFFSET past int8.
MAX_OFFSET = 1_000_000

# Each part names the workspace its run belongs to (``ws_team``: a team id as
# text, NULL for Personal); the page keeps one workspace's runs.

_SCHEDULE = f"""
    SELECT 'schedule' AS kind, sr.id::text AS id,
           COALESCE(s.name, LEFT(s.instruction, 80)) AS title,
           s.agent_id::text AS agent_id, a.name AS agent_name,
           sr.conversation_id::text AS conversation_id, NULL::text AS conversation_name,
           sr.trigger_source AS trigger,
           -- A scheduled workflow run that ended at its Ask a Person step names why, as a workflow run does;
           -- so does a run that could not finish after a person's tool request stopped one of its calls.
           CASE WHEN sr.status = 'failed' AND sr.error_type = 'request_expired' THEN 'expired'
                WHEN sr.status = 'failed' AND sr.error_type = 'request_cancelled' THEN 'cancelled'
                WHEN sr.status = 'failed' AND sr.error_type = 'request_denied' THEN 'denied'
                ELSE sr.status END AS status,
           COALESCE(sr.finished_at, sr.scheduled_for) AS at,
           (EXTRACT(EPOCH FROM (sr.finished_at - sr.started_at)) * 1000)::bigint AS duration_ms,
           (sr.prompt_tokens + sr.generated_tokens)::bigint AS tokens,
           sr.schedule_id::text AS schedule_id, NULL::text AS trace_id,
           NULL::text AS workflow_run_id,
           sr.error_type AS error_type, LEFT(sr.error, 300) AS error,
           {schedule_team_sql()} AS ws_team
    FROM schedule_runs sr
    JOIN schedules s ON s.id = sr.schedule_id
    LEFT JOIN agents a ON a.id = s.agent_id
    WHERE sr.user_id = :user_id
      AND sr.status IN ('success', 'failed', 'skipped', 'timeout')
      AND COALESCE(sr.finished_at, sr.scheduled_for) > now() - make_interval(days => :days)
"""

# One row per webhook delivery. A run that stopped to ask a person flushed a
# ``paused`` trace, and its resume another under the same task id
# (``request_id``), so a delivery's traces fold into one row: the first trace
# names the row, the latest is the one it opens, and their time and tokens add
# up (the wait is ``waited_ms``). Its status is the run's own: a workflow
# run's from its row (``request_expired`` reads ``expired``,
# ``request_cancelled`` ``cancelled``), else the latest trace's, ``waiting``
# while paused. A paused agent run whose pause is gone with no later trace
# ended without going on (its payer stopped it, or its resume broke).
_WEBHOOK = f"""
    SELECT 'webhook' AS kind, d.first_id::text AS id,
           COALESCE(a.name, d.name) AS title,
           d.agent_id::text AS agent_id, a.name AS agent_name,
           d.conversation_id::text AS conversation_id, NULL::text AS conversation_name,
           'webhook' AS trigger,
           CASE WHEN r.status = 'completed' THEN 'success'
                WHEN r.status = 'failed' THEN
                    CASE r.result ->> 'failed_reason'
                        WHEN 'request_cancelled' THEN 'cancelled'
                        WHEN 'request_expired' THEN 'expired'
                        ELSE 'failed' END
                WHEN d.last_status = 'ok' THEN 'success'
                WHEN d.last_status = 'cancelled' THEN 'cancelled'
                WHEN d.last_status = 'paused' AND (r.id IS NOT NULL OR EXISTS (
                    SELECT 1 FROM agent_run_pauses p WHERE p.state ->> 'webhook_task_id' = d.delivery
                )) THEN 'waiting'
                ELSE 'failed' END AS status,
           d.ended AS at,
           d.duration_ms, d.tokens,
           NULL::text AS schedule_id, d.last_id::text AS trace_id,
           d.workflow_run_id::text AS workflow_run_id,
           CASE WHEN r.status = 'failed' THEN r.result ->> 'failed_reason' END AS error_type,
           NULL::text AS error,
           {owner_team_sql("a.user_id")} AS ws_team
    FROM (
        SELECT COALESCE(t.request_id, t.id::text) AS delivery,
               (ARRAY_AGG(t.id ORDER BY t.started_at, t.id))[1] AS first_id,
               (ARRAY_AGG(t.id ORDER BY t.started_at DESC, t.id DESC))[1] AS last_id,
               (ARRAY_AGG(t.status ORDER BY t.started_at DESC, t.id DESC))[1] AS last_status,
               (ARRAY_AGG(t.name ORDER BY t.started_at, t.id))[1] AS name,
               (ARRAY_AGG(t.agent_id ORDER BY t.started_at, t.id))[1] AS agent_id,
               (ARRAY_AGG(t.conversation_id ORDER BY t.started_at, t.id)
                   FILTER (WHERE t.conversation_id IS NOT NULL))[1] AS conversation_id,
               (ARRAY_AGG(t.workflow_run_id ORDER BY t.started_at, t.id)
                   FILTER (WHERE t.workflow_run_id IS NOT NULL))[1] AS workflow_run_id,
               MAX(t.started_at + make_interval(secs => COALESCE(t.duration_ms, 0) / 1000.0)) AS ended,
               SUM(t.duration_ms)::bigint AS duration_ms,
               SUM(COALESCE((t.summary ->> 'input_tokens')::bigint, 0)
                   + COALESCE((t.summary ->> 'output_tokens')::bigint, 0))::bigint AS tokens
        FROM request_traces t
        WHERE t.user_id = :user_id
          AND t.source = 'webhook'
          AND t.status IN ('ok', 'error', 'cancelled', 'paused')
          -- A delivery with any trace in the window counts whole: a pause from
          -- before it still names the row and adds its time and tokens.
          AND (t.started_at > now() - make_interval(days => :days)
               OR t.request_id IN (
                   SELECT w.request_id FROM request_traces w
                   WHERE w.user_id = :user_id
                     AND w.source = 'webhook'
                     AND w.status IN ('ok', 'error', 'cancelled', 'paused')
                     AND w.request_id IS NOT NULL
                     AND w.started_at > now() - make_interval(days => :days)))
        GROUP BY COALESCE(t.request_id, t.id::text)
    ) d
    LEFT JOIN agents a ON a.id = d.agent_id
    LEFT JOIN workflow_runs r ON r.id = d.workflow_run_id
"""

_WORKFLOW = f"""
    SELECT 'workflow' AS kind, r.id::text AS id,
           COALESCE(ag.name, w.name) AS title,
           ag.id::text AS agent_id, ag.name AS agent_name,
           NULL::text AS conversation_id, NULL::text AS conversation_name,
           NULL::text AS trigger,
           -- A run whose request was cancelled was cancelled, and one nobody answered in time expired:
           -- neither failed.
           CASE WHEN r.status = 'completed' THEN 'success'
                WHEN r.result ->> 'failed_reason' = 'request_cancelled' THEN 'cancelled'
                WHEN r.result ->> 'failed_reason' = 'request_expired' THEN 'expired'
                ELSE 'failed' END AS status,
           COALESCE(r.ended_at, r.started_at) AS at,
           (EXTRACT(EPOCH FROM (r.ended_at - r.started_at)) * 1000)::bigint AS duration_ms,
           NULL::bigint AS tokens,
           NULL::text AS schedule_id, NULL::text AS trace_id,
           r.id::text AS workflow_run_id,
           -- Why it ended without going on: request_expired, request_cancelled, payer_left, ...
           CASE WHEN r.status = 'failed' THEN r.result ->> 'failed_reason' END AS error_type,
           NULL::text AS error,
           {workflow_run_team_sql("r", "w")} AS ws_team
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
    ) ag ON TRUE
    WHERE r.user_id = :user_id
      AND r.status IN ('completed', 'failed')
      AND COALESCE(r.ended_at, r.started_at) > now() - make_interval(days => :days)
      -- Only while the runner may still read it (the run-access rule).
      AND {run_reach_sql("r", "w", ":user_id")}
      AND NOT EXISTS (
          SELECT 1 FROM request_traces t
          WHERE t.workflow_run_id = r.id AND t.source IN ('webhook', 'schedule')
      )
      -- A scheduled run's workflow names it (started_by), which outlasts
      -- its trace: traces are purged sooner, or not recorded at all. The
      -- CASE keeps a starter that isn't a uuid from failing the cast.
      AND NOT EXISTS (
          SELECT 1 FROM schedule_runs sr
          WHERE sr.user_id = r.user_id
            AND sr.id = CASE
                WHEN r.inputs ->> 'started_by'
                     ~* '^[0-9a-f]{{8}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{12}}$'
                THEN CAST(r.inputs ->> 'started_by' AS uuid)
            END
      )
"""

_JOB = f"""
    SELECT 'job' AS kind, j.id::text AS id,
           COALESCE(j.tool_name, 'job') AS title,
           j.agent_id::text AS agent_id, a.name AS agent_name,
           j.conversation_id::text AS conversation_id, c.name AS conversation_name,
           'chat' AS trigger,
           CASE j.status WHEN 'completed' THEN 'success' WHEN 'cancelled' THEN 'cancelled' ELSE 'failed' END AS status,
           COALESCE(j.finished_at, j.last_updated_at) AS at,
           (EXTRACT(EPOCH FROM (j.finished_at - COALESCE(j.started_at, j.created_at))) * 1000)::bigint AS duration_ms,
           NULL::bigint AS tokens,
           NULL::text AS schedule_id, NULL::text AS trace_id,
           j.workflow_run_id::text AS workflow_run_id,
           NULL::text AS error_type, LEFT(j.error::text, 300) AS error,
           (CASE WHEN c.id IS NOT NULL THEN c.team_id::text ELSE {owner_team_sql("a.user_id")} END) AS ws_team
    FROM background_jobs j
    LEFT JOIN agents a ON a.id = j.agent_id
    LEFT JOIN conversations c ON c.id = j.conversation_id
    WHERE j.user_id = :user_id
      AND j.status IN ('completed', 'failed', 'cancelled', 'lost')
      AND COALESCE(j.finished_at, j.last_updated_at) > now() - make_interval(days => :days)
"""

_MONITOR = """
    SELECT 'monitor' AS kind, wk.id::text AS id,
           COALESCE(NULLIF(wk.title, ''), c.name) AS title,
           c.agent_id::text AS agent_id, a.name AS agent_name,
           wk.conversation_id::text AS conversation_id, c.name AS conversation_name,
           wk.source AS trigger,
           CASE wk.status WHEN 'failed' THEN 'failed' ELSE 'success' END AS status,
           COALESCE(wk.delivered_at, wk.created_at) AS at,
           NULL::bigint AS duration_ms, NULL::bigint AS tokens,
           NULL::text AS schedule_id, NULL::text AS trace_id,
           NULL::text AS workflow_run_id,
           NULL::text AS error_type, LEFT(wk.error, 300) AS error,
           c.team_id::text AS ws_team
    FROM conversation_wakes wk
    JOIN conversations c ON c.id = wk.conversation_id
    LEFT JOIN agents a ON a.id = c.agent_id
    WHERE wk.user_id = :user_id
      AND wk.source IN ('monitor', 'trigger', 'approval', 'monitor_paused', 'monitor_expired')
      AND wk.status IN ('delivered', 'folded', 'failed')
      AND COALESCE(wk.delivered_at, wk.created_at) > now() - make_interval(days => :days)
"""

# A request lists for each person asked and for its starter (the GIN index on
# asked_user_ids and the starter index serve the OR), while they are in its
# workspace; someone asked who lost the role since still reads it. The run and
# the chat are the starter's alone. ``trigger`` is what asked: a workflow
# ``step`` or a ``tool`` call; ``duration_ms`` the time it took to close.
_REQUEST = f"""
    SELECT 'request' AS kind, pr.id::text AS id,
           pr.title AS title,
           pr.agent_id::text AS agent_id, a.name AS agent_name,
           CASE WHEN pr.starter_id = :user_id THEN pr.conversation_id::text END AS conversation_id,
           CASE WHEN pr.starter_id = :user_id THEN c.name END AS conversation_name,
           pr.kind AS trigger, pr.status AS status,
           pr.closed_at AS at,
           (EXTRACT(EPOCH FROM (pr.closed_at - pr.created_at)) * 1000)::bigint AS duration_ms,
           NULL::bigint AS tokens,
           NULL::text AS schedule_id, NULL::text AS trace_id,
           CASE WHEN pr.starter_id = :user_id THEN pr.workflow_run_id::text END AS workflow_run_id,
           NULL::text AS error_type, NULL::text AS error,
           pr.team_id::text AS ws_team
    FROM person_requests pr
    LEFT JOIN agents a ON a.id = pr.agent_id
    LEFT JOIN conversations c ON c.id = pr.conversation_id
    WHERE pr.status IN ('answered', 'expired', 'cancelled')
      AND pr.closed_at > now() - make_interval(days => :days)
      AND (pr.asked_user_ids @> ARRAY[CAST(:user_id AS text)] OR pr.starter_id = :user_id)
      AND {team_member_sql("pr", ":user_id")}
"""

_MEMORY = f"""
    SELECT 'memory' AS kind, m.id::text AS id, NULL::text AS title,
           m.agent_id::text AS agent_id, a.name AS agent_name,
           m.conversation_id::text AS conversation_id, c.name AS conversation_name,
           m.trigger AS trigger,
           CASE m.status WHEN 'completed' THEN 'success' ELSE 'failed' END AS status,
           m.finished_at AS at,
           (EXTRACT(EPOCH FROM (m.finished_at - COALESCE(m.started_at, m.created_at))) * 1000)::bigint AS duration_ms,
           NULL::bigint AS tokens,
           NULL::text AS schedule_id, NULL::text AS trace_id, NULL::text AS workflow_run_id,
           m.error AS error_type, NULL::text AS error,
           (CASE WHEN c.id IS NOT NULL THEN c.team_id::text ELSE {owner_team_sql("a.user_id")} END) AS ws_team
    FROM memory_updates m
    LEFT JOIN agents a ON a.id = m.agent_id
    LEFT JOIN conversations c ON c.id = m.conversation_id
    WHERE m.user_id = :user_id
      AND (m.status = 'failed' OR (m.status = 'completed' AND m.changes <> '[]'::jsonb))
      AND m.finished_at > now() - make_interval(days => :days)
"""

_PARTS = {
    "schedule": _SCHEDULE,
    "webhook": _WEBHOOK,
    "workflow": _WORKFLOW,
    "job": _JOB,
    "monitor": _MONITOR,
    "request": _REQUEST,
    "memory": _MEMORY,
}


def _memory_changes(conn: Connection, user_id: str, ids: List[str]) -> Dict[str, List[Dict[str, Any]]]:
    """What the memory updates on one page saved.

    Args:
        conn: A read-only connection.
        user_id: The reader, whose updates and memories these are.
        ids: The page's update ids.

    Returns:
        ``{update id: [{path, action, text}]}``. ``text`` is None once the file no longer says it: a memory
        the user corrected or deleted is not shown again here.
    """
    if not ids:
        return {}
    rows = conn.execute(
        text(
            """
            SELECT m.id::text, change ->> 'path', change ->> 'action',
                   CASE WHEN position(change ->> 'text' IN f.content) > 0 THEN change ->> 'text' END
            FROM memory_updates m
            CROSS JOIN LATERAL jsonb_array_elements(m.changes) WITH ORDINALITY AS e(change, position)
            LEFT JOIN memories f ON f.user_id = m.user_id AND f.tool_id = m.tool_id AND f.path = change ->> 'path'
            WHERE m.id = ANY(CAST(:ids AS uuid[])) AND m.user_id = :user_id
            ORDER BY m.id, e.position
            """
        ),
        {"ids": ids, "user_id": user_id},
    ).fetchall()
    out: Dict[str, List[Dict[str, Any]]] = {update_id: [] for update_id in ids}
    for update_id, path, action, saved in rows:
        out[update_id].append({"path": path, "action": action, "text": saved})
    return out


def _request_details(conn: Connection, user_id: str, ids: List[str]) -> Dict[str, Dict[str, Any]]:
    """What a request row shows beyond the common columns, for the requests on one page.

    Every viewer who gets the row is asked or its starter (``_REQUEST``), so
    each may read who answered and their comment.

    Args:
        conn: A read-only connection.
        user_id: The viewer.
        ids: The page's request ids.

    Returns:
        ``{request id: {id, kind, trigger, answer, answered_by, comment, source, starter, deadline,
        created_at, you}}``.
    """
    if not ids:
        return {}
    rows = [
        row_to_dict(r)
        for r in conn.execute(
            text(
                """
                SELECT pr.id, pr.kind, pr.trigger, pr.answer, pr.answers, pr.answered_by, pr.comment,
                       pr.starter_id, pr.asked_user_ids, pr.deadline, pr.created_at,
                       pr.agent_id, a.name AS agent_name, w.id AS workflow_id, w.name AS workflow_name
                FROM person_requests pr
                LEFT JOIN agents a ON a.id = pr.agent_id
                LEFT JOIN workflow_runs r ON r.id = pr.workflow_run_id
                LEFT JOIN workflows w ON w.id = r.workflow_id
                WHERE pr.id = ANY(CAST(:ids AS uuid[]))
                """
            ),
            {"ids": ids},
        ).fetchall()
    ]
    labels = person_labels(conn, [p for r in rows for p in (r.get("starter_id"), r.get("answered_by"))])
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        answer = r.get("answer")
        out[str(r["id"])] = {
            "id": str(r["id"]),
            "kind": r.get("kind"),
            "trigger": r.get("trigger"),
            "answer": answer_ref(r, answer),
            "answered_by": person_ref(r.get("answered_by"), labels),
            "comment": r.get("comment"),
            "source": request_source(r),
            "starter": person_ref(r.get("starter_id"), labels),
            "deadline": r.get("deadline"),
            "created_at": r.get("created_at"),
            "you": {
                "asked": user_id in (r.get("asked_user_ids") or []),
                "is_starter": r.get("starter_id") == user_id,
            },
        }
    return out


def _answerable_webhooks(conn: Connection, user_id: str, page: List[Dict[str, Any]]) -> set[str]:
    """Find the waiting webhook rows whose open request the reader can answer.

    Args:
        conn: A read-only connection.
        user_id: The reader, subject to the same grants and deadline as Needs you.
        page: Only the rows already visible to this reader.

    Returns:
        Workflow run IDs for step requests and trace IDs for paused tool calls.
    """
    waiting = [r for r in page if r["kind"] == "webhook" and r["status"] == "waiting"]
    if not waiting:
        return set()
    rows = conn.execute(
        text(
            f"""
            SELECT pr.workflow_run_id::text
            FROM person_requests pr
            WHERE pr.workflow_run_id = ANY(CAST(:runs AS uuid[])) AND {answerable_sql("pr", ":user_id")}
            UNION ALL
            SELECT t.id::text
            FROM request_traces t
            JOIN agent_run_pauses p ON p.state ->> 'webhook_task_id' = COALESCE(t.request_id, t.id::text)
            JOIN person_requests pr ON pr.details ->> 'pause_id' = p.id::text
            WHERE t.id = ANY(CAST(:traces AS uuid[])) AND pr.kind = 'tool' AND {answerable_sql("pr", ":user_id")}
            """
        ),
        {
            "user_id": user_id,
            "runs": [r["workflow_run_id"] for r in waiting if r["workflow_run_id"]],
            "traces": [r["trace_id"] for r in waiting if not r["workflow_run_id"]],
        },
    )
    return {str(row[0]) for row in rows}


def _waited(conn: Connection, run_ids: List[str]) -> Dict[str, int]:
    """How long each run waited for answers in all, in ms: its step requests' open time, summed.

    Args:
        conn: A read-only connection.
        run_ids: Workflow run ids (the ``(workflow_run_id, created_at)`` index serves the lookup).

    Returns:
        ``{run id: ms}`` for the runs that asked anyone.
    """
    if not run_ids:
        return {}
    rows = conn.execute(
        text(
            """
            SELECT workflow_run_id::text,
                   (SUM(EXTRACT(EPOCH FROM (COALESCE(closed_at, now()) - created_at))) * 1000)::bigint
            FROM person_requests
            WHERE workflow_run_id = ANY(CAST(:ids AS uuid[])) AND kind = 'step'
            GROUP BY workflow_run_id
            """
        ),
        {"ids": run_ids},
    ).fetchall()
    return {str(run_id): int(ms) for run_id, ms in rows if ms is not None}


def _tools_labelled(conn: Connection, user_id: str, query: str) -> List[str]:
    """The tool ids of the user's jobs whose readable label contains ``query``.

    Args:
        conn: A read-only connection.
        user_id: Whose jobs.
        query: The search text, matched case-insensitively and literally.

    Returns:
        Tool ids, as a job row's title holds them.
    """
    names = [
        r[0]
        for r in conn.execute(
            text("SELECT DISTINCT COALESCE(tool_name, 'job') FROM background_jobs WHERE user_id = :user_id"),
            {"user_id": user_id},
        ).fetchall()
    ]
    needle = query.casefold()
    return [name for name, label in tool_labels(conn, user_id, names).items() if needle in label.casefold()]


def list_history(
    conn: Connection,
    user_id: str,
    *,
    kind: Optional[str] = None,
    status: Optional[str] = None,
    query: Optional[str] = None,
    days: int = DEFAULT_DAYS,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
    team_id: Optional[str] = None,
) -> Dict[str, Any]:
    """One page of the user's finished runs in one workspace, newest first.

    Args:
        conn: A read-only connection.
        user_id: Whose runs.
        kind: One of ``KINDS``, or None for every kind.
        status: ``failed`` (failed or timed out), another of ``STATUSES``
            (``answered`` is a request's; ``expired`` a request's or a run's
            that ended because its request expired; ``denied`` a scheduled
            run's that could not finish after a person denied one of its tool
            calls), or None for all.
        query: Case-insensitive text matched against the run's title (a
            job's as shown), agent and conversation names.
        days: How far back to look (clamped to ``1..MAX_DAYS``).
        limit: Rows per page (clamped to ``1..MAX_LIMIT``).
        offset: Rows to skip (clamped to ``0..MAX_OFFSET``).
        team_id: The workspace: a team's runs (the user's own there), or
            None for Personal, which shows no team's.

    Returns:
        ``{runs, has_more}``. ``duration_ms`` and ``tokens`` are None when the
        source doesn't record them. Every row also carries ``waited_ms`` (a
        workflow or webhook run's total wait for answers, else None),
        ``request`` (a request row's details, see ``_request_details``, else
        None) and ``memory_changes`` (what a memory row saved, see
        ``_memory_changes``, else None).

    Raises:
        ValueError: For an unknown ``kind`` or ``status``.
    """
    if kind and kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    if status and status not in STATUSES:
        raise ValueError(f"status must be one of {', '.join(STATUSES)}")
    parts = [_PARTS[kind]] if kind else list(_PARTS.values())
    days = max(1, min(int(days), MAX_DAYS))
    limit = max(1, min(int(limit), MAX_LIMIT))
    offset = max(0, min(int(offset), MAX_OFFSET))

    where: List[str] = [f"ws_team IS NOT DISTINCT FROM CAST(:{WS_PARAM} AS text)"]
    params: Dict[str, Any] = {
        "user_id": user_id, "days": days, "limit": limit + 1, "offset": offset, **workspace_params(team_id),
    }
    if status == "failed":
        where.append("status IN ('failed', 'timeout')")
    elif status:
        where.append("status = :status")
        params["status"] = status
    if query and query.strip():
        # A job is shown by its tool's label, not the id it is stored under,
        # so it matches by the tools whose label holds the text.
        where.append(
            "(CASE WHEN kind = 'job' THEN title = ANY(:job_tools) ELSE title ILIKE :q ESCAPE '\\' END "
            "OR agent_name ILIKE :q ESCAPE '\\' OR conversation_name ILIKE :q ESCAPE '\\')"
        )
        params["q"] = f"%{like_escape(query.strip())}%"
        params["job_tools"] = _tools_labelled(conn, user_id, query.strip())
    sql = (
        "SELECT * FROM (" + " UNION ALL ".join(parts) + ") runs"
        + " WHERE " + " AND ".join(where)
        + " ORDER BY at DESC, id DESC LIMIT :limit OFFSET :offset"
    )
    rows = [row_to_dict(r) for r in conn.execute(text(sql), params).fetchall()]
    # A job's title is its tool's id; show the name the user knows it by.
    page = rows[:limit]
    labels = tool_labels(conn, user_id, [r["title"] for r in page if r.get("kind") == "job"])
    requests = _request_details(conn, user_id, [r["id"] for r in page if r.get("kind") == "request"])
    memory = _memory_changes(conn, user_id, [r["id"] for r in page if r.get("kind") == "memory"])
    waited = _waited(
        conn, [r["workflow_run_id"] for r in page if r.get("kind") in _WAITING_KINDS and r.get("workflow_run_id")]
    )
    answerable = _answerable_webhooks(conn, user_id, page)
    for row in page:
        if row["status"] == "waiting":
            row["you_can_answer"] = (row.get("workflow_run_id") or row.get("trace_id")) in answerable
        row.pop("_id", None)
        row.pop("ws_team", None)
        if row.get("kind") == "job" and row.get("title") in labels:
            row["title"] = labels[row["title"]]
        row["memory_changes"] = memory.get(row["id"]) if row.get("kind") == "memory" else None
        row["request"] = requests.get(row["id"]) if row.get("kind") == "request" else None
        row["waited_ms"] = (
            waited.get(row.get("workflow_run_id") or "") if row.get("kind") in _WAITING_KINDS else None
        )
    return {"runs": page, "has_more": len(rows) > limit}

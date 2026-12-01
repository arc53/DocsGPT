"""Repository for the ``workflow_runs`` table.

In Mongo, workflow_runs_collection only has ``insert_one`` — runs are
written once after workflow execution completes and never updated.
"""

from __future__ import annotations

from datetime import datetime
from typing import Iterable, Optional

from sqlalchemy import Connection, DateTime, cast, func, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from docsgpt.storage.db.base_repository import looks_like_uuid, row_to_dict
from docsgpt.storage.db.models import workflow_runs_table
from docsgpt.workspaces.outside import POLICIES, POLICY_LOCKED

# Outside policies under which a team's shares are live (a lock pauses them).
_OPEN_POLICIES = tuple(p for p in POLICIES if p != POLICY_LOCKED)


def shared_run_sql(run: str, workflow: str, user_param: str) -> str:
    """SQL that holds while the workflow's agent a run went through is shared into a team the user is in.

    The same live share that lets them use that agent: the agent is the workflow's own, the share
    names its owning team, that team isn't locked, and the user is in the receiving team (a member,
    or its owner). The policies are written in as constants, so the clause needs no extra parameter.

    Args:
        run: The SQL alias of the ``workflow_runs`` row.
        workflow: The SQL alias of its ``workflows`` row.
        user_param: The bound parameter naming the user, with its colon (``:user_id``).

    Returns:
        str: A parenthesized ``EXISTS`` expression.
    """
    policies = ", ".join(f"'{p}'" for p in _OPEN_POLICIES)
    return (
        "(EXISTS (SELECT 1 FROM agents wrs_a"
        f" JOIN teams wrs_o ON '__team__' || wrs_o.id::text = wrs_a.user_id AND wrs_o.outside_policy IN ({policies})"
        " JOIN team_item_shares wrs_s ON wrs_s.resource_type = 'agent' AND wrs_s.resource_id = wrs_a.id"
        " AND wrs_s.owner_team_id = wrs_o.id"
        " JOIN teams wrs_r ON wrs_r.id = wrs_s.team_id"
        f" WHERE wrs_a.id::text = lower({run}.inputs ->> 'agent_id') AND wrs_a.workflow_id = {workflow}.id"
        f" AND (wrs_r.owner_id = {user_param} OR EXISTS (SELECT 1 FROM team_members wrs_m"
        f" WHERE wrs_m.team_id = wrs_r.id AND wrs_m.user_id = {user_param}))))"
    )


def run_reach_sql(run: str, workflow: str, user_param: str) -> str:
    """SQL that holds while the user may still reach the workflow a run ran (the run-access rule).

    A person's workflow always; a team's while the user is in that team (its
    owner, or a member), or while the workflow's agent the run went through
    is shared into a team they are in (:func:`shared_run_sql`). Whose run it
    is stays the caller's own check.

    Args:
        run: The SQL alias of the ``workflow_runs`` row.
        workflow: The SQL alias of its ``workflows`` row.
        user_param: The bound parameter naming the user, with its colon (``:user_id``).

    Returns:
        str: A parenthesized boolean SQL expression.
    """
    return (
        f"(left({workflow}.user_id, 8) <> '__team__'"
        f" OR EXISTS (SELECT 1 FROM teams wrr_t WHERE '__team__' || wrr_t.id::text = {workflow}.user_id"
        f" AND (wrr_t.owner_id = {user_param} OR EXISTS (SELECT 1 FROM team_members wrr_m"
        f" WHERE wrr_m.team_id = wrr_t.id AND wrr_m.user_id = {user_param})))"
        f" OR {shared_run_sql(run, workflow, user_param)})"
    )


class WorkflowRunsRepository:
    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def create(
        self,
        workflow_id: str,
        user_id: str,
        status: str,
        *,
        run_id: str | None = None,
        inputs: dict | None = None,
        result: dict | None = None,
        steps: list | None = None,
        started_at=None,
        ended_at=None,
        legacy_mongo_id: str | None = None,
    ) -> dict:
        values: dict = {
            "workflow_id": workflow_id,
            "user_id": user_id,
            "status": status,
        }
        # An explicit id lets the engine bind run-scoped artifacts to this row
        # before the run is persisted, so artifact authz can resolve the parent.
        if run_id is not None:
            values["id"] = run_id
        if inputs is not None:
            values["inputs"] = inputs
        if result is not None:
            values["result"] = result
        if steps is not None:
            values["steps"] = steps
        if started_at is not None:
            values["started_at"] = started_at
        if ended_at is not None:
            values["ended_at"] = ended_at
        if legacy_mongo_id is not None:
            values["legacy_mongo_id"] = legacy_mongo_id

        stmt = pg_insert(workflow_runs_table).values(**values).returning(workflow_runs_table)
        res = self._conn.execute(stmt)
        return row_to_dict(res.fetchone())

    def finalize(
        self,
        run_id: str,
        user_id: str,
        status: str,
        *,
        result: dict | None = None,
        steps: list | None = None,
        ended_at: Optional[datetime] = None,
        only_running: bool = False,
    ) -> bool:
        """Update a pre-created run row with its terminal status/result; owner-scoped.

        A finished run (``completed`` / ``failed``) drops its ``checkpoint``:
        the state it held is the run's ``result`` now. ``only_running`` writes
        only while the run is still ``running``: a resumed run that a sweep
        already ended (``stale_reaper``) keeps that verdict.
        """
        values: dict = {"status": status}
        if status in ("completed", "failed"):
            values["checkpoint"] = None
        if result is not None:
            values["result"] = result
        if steps is not None:
            values["steps"] = steps
        if ended_at is not None:
            values["ended_at"] = ended_at
        stmt = (
            workflow_runs_table.update()
            .where(workflow_runs_table.c.id == run_id)
            .where(workflow_runs_table.c.user_id == user_id)
            .values(**values)
        )
        if only_running:
            stmt = stmt.where(workflow_runs_table.c.status == "running")
        res = self._conn.execute(stmt)
        return res.rowcount > 0

    def set_progress(self, run_id: str, user_id: str, progress: dict) -> bool:
        """Record the step a running run is on; owner-scoped.

        Args:
            run_id: The run.
            user_id: The run's owner (the person who started it).
            progress: ``{done, total, current: {node_id, title, type, started_at}}``.

        Returns:
            True when a running run was updated. A finished run keeps its
            last progress.
        """
        stmt = (
            workflow_runs_table.update()
            .where(workflow_runs_table.c.id == run_id)
            .where(workflow_runs_table.c.user_id == user_id)
            .where(workflow_runs_table.c.status == "running")
            .values(progress=progress)
        )
        return self._conn.execute(stmt).rowcount > 0

    def mark_waiting(
        self,
        run_id: str,
        user_id: str,
        *,
        steps: list,
        result: dict,
        progress: Optional[dict],
        checkpoint: dict,
    ) -> bool:
        """Save a running run as ``waiting`` at an Ask a Person step; owner-scoped.

        Written before the request is made, so an answer can never reach a run
        that is not yet waiting for it. The checkpoint already names that
        request (``request_id``, decided beforehand): nothing writes the row
        again until a resume claims it.

        Args:
            run_id: The run.
            user_id: The run's owner (the person who started it).
            steps: The steps so far, the ask step's entry ``waiting``.
            result: The state at the stop, as a finished run keeps it.
            progress: ``{done, total, current}`` with the ask step as ``current``; None keeps the stored one.
            checkpoint: What the resume needs (``schemas.RunCheckpoint``).

        Returns:
            True when a running run was saved; False for any other status (a run
            stopped meanwhile) or another user's run.
        """
        values: dict = {"status": "waiting", "steps": steps, "result": result, "checkpoint": checkpoint}
        if progress is not None:
            values["progress"] = progress
        stmt = (
            workflow_runs_table.update()
            .where(workflow_runs_table.c.id == run_id)
            .where(workflow_runs_table.c.user_id == user_id)
            .where(workflow_runs_table.c.status == "running")
            .values(**values)
        )
        return self._conn.execute(stmt).rowcount > 0

    def release_waiting(self, run_id: str) -> bool:
        """Put a run saved ``waiting`` back to ``running``: its request could not be made.

        Args:
            run_id: The run.

        Returns:
            True when a waiting run was released.
        """
        res = self._conn.execute(
            text(
                "UPDATE workflow_runs SET status = 'running', checkpoint = NULL "
                "WHERE id = CAST(:id AS uuid) AND status = 'waiting'"
            ),
            {"id": str(run_id)},
        )
        return res.rowcount > 0

    def claim_resume(self, run_id: str, request_id: Optional[str] = None) -> Optional[dict]:
        """Take a waiting run to carry it on: ``waiting`` becomes ``running``, once.

        One conditional update, so a request answered twice over (a double
        enqueue, a redelivered task) resumes the run once; the loser gets None.
        With ``request_id`` it takes only while the run waits on that request
        (``checkpoint.request_id``): a late task for a request the run already
        went past claims nothing. ``checkpoint.resumed_at`` is stamped: the
        stale sweep times a resumed run from it, not from the run's start.

        Args:
            run_id: The run.
            request_id: The settled request the claim is for; None takes the run whatever it waits on.

        Returns:
            The run row as claimed (its ``checkpoint`` kept), or None when the run
            is not waiting on it (already claimed, finished, gone, another request, or a malformed id).
        """
        if not looks_like_uuid(str(run_id)):
            return None
        on_request = ""
        params = {"id": str(run_id)}
        if request_id is not None:
            # A checkpoint saved before it named its request (none does now) is taken as before.
            on_request = (
                " AND (checkpoint ->> 'request_id' IS NULL OR checkpoint ->> 'request_id' = CAST(:request_id AS text))"
            )
            params["request_id"] = str(request_id)
        row = self._conn.execute(
            text(
                "UPDATE workflow_runs SET status = 'running', "
                "checkpoint = COALESCE(checkpoint, '{}'::jsonb) "
                "|| jsonb_build_object('resumed_at', to_char(now() AT TIME ZONE 'UTC', "
                "'YYYY-MM-DD\"T\"HH24:MI:SS.US\"+00:00\"')) "
                f"WHERE id = CAST(:id AS uuid) AND status = 'waiting'{on_request} RETURNING *"
            ),
            params,
        ).fetchone()
        return row_to_dict(row) if row is not None else None

    def waiting_without_request(self, *, paused_before: datetime, limit: int = 50) -> list[dict]:
        """Runs saved ``waiting`` whose request was never made, paused before ``paused_before``.

        The run is saved waiting with its request's id before the request is
        made (``pause_for_person``); a worker that died between the two leaves
        a run waiting on nothing. Such a run has no open request and none under
        the id its checkpoint names. A run whose request was settled is the
        reconcile's (``PersonRequestsRepository.settled_behind_waiting``), not this.

        Args:
            paused_before: Only runs that stopped before this (now minus a grace for the request on its way).
            limit: Most rows.

        Returns:
            The run rows, oldest stop first.
        """
        rows = self._conn.execute(
            text(
                """
                SELECT r.* FROM workflow_runs r
                WHERE r.status = 'waiting'
                  AND COALESCE(CAST(r.checkpoint ->> 'paused_at' AS timestamptz), r.started_at) < :before
                  AND NOT EXISTS (
                      SELECT 1 FROM person_requests pr
                      WHERE pr.workflow_run_id = r.id
                        AND (pr.status = 'open' OR CAST(pr.id AS text) = r.checkpoint ->> 'request_id')
                  )
                ORDER BY r.started_at ASC, r.id ASC
                LIMIT :limit
                """
            ),
            {"before": paused_before, "limit": max(1, int(limit))},
        ).fetchall()
        return [row_to_dict(r) for r in rows]

    def mark_stale_running_failed(self, older_than: datetime) -> int:
        """Fail runs left in ``running`` (no ``ended_at``) since before ``older_than``.

        The run row is pre-created as ``running`` and finalized when its generator
        finishes; a client disconnect or a worker crash can strand it in ``running``
        forever, since nothing else finalizes it. This closes those rows out so they
        don't linger. Returns the number of rows updated.
        """
        # A resumed run is timed from its resume (``checkpoint.resumed_at``): its start may be days old.
        since = func.coalesce(
            cast(workflow_runs_table.c.checkpoint["resumed_at"].astext, DateTime(timezone=True)),
            workflow_runs_table.c.started_at,
        )
        stmt = (
            workflow_runs_table.update()
            .where(workflow_runs_table.c.status == "running")
            .where(workflow_runs_table.c.ended_at.is_(None))
            .where(since < older_than)
            .values(
                checkpoint=None,
                status="failed",
                ended_at=func.now(),
                # failed_reason marks the reap so readers know ended_at is the
                # reap time, not when the run actually died (duration is bogus).
                result={
                    "error": "Run did not complete (timed out or the client disconnected).",
                    "failed_reason": "stale_reaper",
                },
            )
        )
        res = self._conn.execute(stmt)
        return res.rowcount

    def get(self, run_id: str) -> Optional[dict]:
        res = self._conn.execute(
            text("SELECT * FROM workflow_runs WHERE id = CAST(:id AS uuid)"),
            {"id": run_id},
        )
        row = res.fetchone()
        return row_to_dict(row) if row is not None else None

    def get_by_legacy_id(self, legacy_mongo_id: str) -> Optional[dict]:
        """Fetch a workflow run by the original Mongo ObjectId string."""
        legacy_mongo_id = str(legacy_mongo_id) if legacy_mongo_id is not None else None
        res = self._conn.execute(
            text("SELECT * FROM workflow_runs WHERE legacy_mongo_id = :legacy_id"),
            {"legacy_id": legacy_mongo_id},
        )
        row = res.fetchone()
        return row_to_dict(row) if row is not None else None

    def list_for_workflow(self, workflow_id: str) -> list[dict]:
        res = self._conn.execute(
            text(
                "SELECT * FROM workflow_runs "
                "WHERE workflow_id = CAST(:wf_id AS uuid) "
                "ORDER BY started_at DESC"
            ),
            {"wf_id": workflow_id},
        )
        return [row_to_dict(r) for r in res.fetchall()]

    def list_for_user(
        self,
        user_id: str,
        *,
        agent_id: Optional[str] = None,
        agent_ids: Optional[Iterable[str]] = None,
        since: Optional[datetime] = None,
        status: Optional[str] = None,
        limit: int = 20,
    ) -> list[dict]:
        """The runs a user started, newest first, without their state and steps.

        A run belongs to the agent that ran it, recorded as
        ``inputs.agent_id``; a run started from the builder preview has none.

        Args:
            user_id: The person who started the runs.
            agent_id: Only runs of this agent.
            agent_ids: An allowlist of agents; runs of other agents, and runs
                without an agent, are left out. ``None`` means no allowlist.
            since: Only runs started at or after this moment.
            status: Only runs in this status.
            limit: Most rows to return.

        A run of a team's workflow lists only while the user is still in
        that team (its owner, or a member), as their chats there do, or
        while the workflow's agent the run went through is shared into a
        team they are in and the owning team isn't locked.

        Returns:
            Run rows with ``step_count`` in place of ``steps`` and no ``result``.
        """
        clauses = [
            "user_id = :user_id",
            "EXISTS (SELECT 1 FROM workflows w WHERE w.id = workflow_runs.workflow_id"
            f" AND {run_reach_sql('workflow_runs', 'w', ':user_id')})",
        ]
        params: dict = {"user_id": user_id, "limit": int(limit)}
        if agent_ids is not None:
            allowed = sorted({str(a).lower() for a in agent_ids})
            if not allowed:
                return []
            clauses.append("lower(inputs ->> 'agent_id') = ANY(:agent_ids)")
            params["agent_ids"] = allowed
        if agent_id is not None:
            clauses.append("lower(inputs ->> 'agent_id') = :agent_id")
            params["agent_id"] = str(agent_id).lower()
        if since is not None:
            clauses.append("started_at >= :since")
            params["since"] = since
        if status is not None:
            clauses.append("status = :status")
            params["status"] = status
        res = self._conn.execute(
            text(
                "SELECT id, workflow_id, user_id, status, inputs, started_at, ended_at, progress, "
                "jsonb_array_length(steps) AS step_count "
                f"FROM workflow_runs WHERE {' AND '.join(clauses)} "
                "ORDER BY started_at DESC, id DESC LIMIT :limit"
            ),
            params,
        )
        return [row_to_dict(r) for r in res.fetchall()]

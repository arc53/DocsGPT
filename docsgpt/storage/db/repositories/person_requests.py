"""Repository for ``person_requests``: what a run asks people, and their answers (migration 0069).

A request is made ``open`` and leaves that state once, through one of three
conditional updates: :meth:`PersonRequestsRepository.claim_answer` (first
answer wins), :meth:`~PersonRequestsRepository.cancel` (the starter, or the
system) and :meth:`~PersonRequestsRepository.expire_overdue` (the sweep).
Each is a single ``UPDATE … WHERE status = 'open' … RETURNING``, so two of
them racing settle on the row lock and the loser matches nothing.

Who may still answer is re-checked in SQL on every list (:func:`may_answer_sql`):
a person removed from the team, or no longer holding the role asked, drops
out of "Needs you" without the row changing. The answer endpoint re-checks
it in Python too (``docsgpt.person_requests.asked.may_answer``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from sqlalchemy import Connection, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from docsgpt.storage.db.base_repository import looks_like_uuid, row_to_dict
from docsgpt.storage.db.models import person_requests_table
from docsgpt.storage.db.repositories.team_scope import live_grant_sql

#: Request kinds: a workflow's Ask a Person step, a tool call waiting for approval.
KINDS = ("step", "tool")

#: Request statuses; only ``open`` changes.
STATUSES = ("open", "answered", "expired", "cancelled")

#: What started the run: a person in the app, a schedule, a webhook, or an agent key / widget / public link.
TRIGGERS = ("app", "schedule", "webhook", "api")

_DEFAULT_LIMIT = 50
_MAX_LIMIT = 200


def team_member_sql(alias: str, user_param: str) -> str:
    """SQL that holds while a person is in the request's workspace: any request in Personal; in a team, its
    owner or a member of any role.

    Args:
        alias: The SQL alias of the ``person_requests`` row.
        user_param: The bound parameter naming the person, with its colon (``:user_id``).

    Returns:
        str: A parenthesized boolean SQL expression.
    """
    return (
        f"({alias}.team_id IS NULL"
        f" OR EXISTS (SELECT 1 FROM teams prm_t WHERE prm_t.id = {alias}.team_id AND prm_t.owner_id = {user_param})"
        f" OR EXISTS (SELECT 1 FROM team_members prm_m WHERE prm_m.team_id = {alias}.team_id"
        f" AND prm_m.user_id = {user_param}))"
    )


def may_answer_sql(alias: str, user_param: str) -> str:
    """SQL that holds while a person may answer a request: asked, and still allowed.

    Asked: in ``asked_user_ids`` (the GIN index serves the ``@>``). Still
    allowed: in Personal, any request, except that a starter who is not the
    owner must still be able to use its agent (:func:`starter_uses_agent_sql`);
    in a team, its owner, or a member who
    still holds the role the request asked for (``ask.mode = 'roles'``:
    ``team_admin``, or for ``ask.role = 'editor'`` also ``team_editor``) or
    any role for the other modes. The same rule as
    ``docsgpt.person_requests.asked.may_answer``; this one is for lists and counts.

    Args:
        alias: The SQL alias of the ``person_requests`` row.
        user_param: The bound parameter naming the person, with its colon (``:user_id``).

    Returns:
        str: A parenthesized boolean SQL expression.
    """
    return (
        f"({alias}.asked_user_ids @> ARRAY[CAST({user_param} AS text)]"
        f" AND (({alias}.team_id IS NULL AND {starter_uses_agent_sql(alias, user_param)})"
        f" OR EXISTS (SELECT 1 FROM teams pra_t WHERE pra_t.id = {alias}.team_id AND pra_t.owner_id = {user_param})"
        f" OR EXISTS (SELECT 1 FROM team_members pra_m WHERE pra_m.team_id = {alias}.team_id"
        f" AND pra_m.user_id = {user_param}"
        f" AND ({alias}.ask ->> 'mode' IS DISTINCT FROM 'roles' OR pra_m.role = 'team_admin'"
        f" OR ({alias}.ask ->> 'role' = 'editor' AND pra_m.role = 'team_editor')))))"
    )


def starter_uses_agent_sql(alias: str, user_param: str) -> str:
    """SQL that holds unless the person is a Personal request's starter who can no longer use its agent.

    Checked only when the person is the starter, not the owner, and the
    request has an agent. They may use it while they own it, a live grant
    reaches them (``team_scope.live_grant_sql``, as ``effective_access``
    reads it), or, for an agent since moved to a team, while they are in
    that team. The same rule as
    ``docsgpt.person_requests.asked.starter_still_uses_agent``, which asks
    ``resource_access.resolve``; a share of a moved agent into another team
    is not followed here.

    Args:
        alias: The SQL alias of the ``person_requests`` row.
        user_param: The bound parameter naming the person, with its colon (``:user_id``).

    Returns:
        str: A parenthesized boolean SQL expression.
    """
    return (
        f"({alias}.agent_id IS NULL OR {alias}.starter_id IS DISTINCT FROM {user_param}"
        f" OR {alias}.owner_id = {user_param}"
        f" OR EXISTS (SELECT 1 FROM agents pru_a WHERE pru_a.id = {alias}.agent_id AND (pru_a.user_id = {user_param}"
        " OR EXISTS (SELECT 1 FROM team_resource_grants pru_g"
        " JOIN team_members pru_gm ON pru_gm.team_id = pru_g.team_id"
        f" WHERE pru_gm.user_id = {user_param} AND pru_g.resource_type = 'agent'"
        f" AND pru_g.resource_id = pru_a.id"
        f" AND (pru_g.target_user_id IS NULL OR pru_g.target_user_id = {user_param})"
        f" AND {live_grant_sql('agent', 'pru_g')})"
        " OR EXISTS (SELECT 1 FROM teams pru_t WHERE pru_a.user_id = '__team__' || pru_t.id::text"
        f" AND (pru_t.owner_id = {user_param} OR EXISTS (SELECT 1 FROM team_members pru_tm"
        f" WHERE pru_tm.team_id = pru_t.id AND pru_tm.user_id = {user_param}))))))"
    )


def _workspace_sql(alias: str) -> str:
    """SQL matching the ``:team_id`` workspace (NULL for Personal)."""
    return f"({alias}.team_id IS NOT DISTINCT FROM CAST(:team_id AS uuid))"


def _limit(limit: Optional[int]) -> int:
    return max(1, min(int(limit or _DEFAULT_LIMIT), _MAX_LIMIT))


def _now(now: Optional[datetime]) -> datetime:
    return now or datetime.now(timezone.utc)


@dataclass(frozen=True)
class Claim:
    """The outcome of :meth:`PersonRequestsRepository.claim_answer`.

    Attributes:
        won: True when this answer was recorded.
        request: The row after the attempt: answered by this person when ``won``; else as it stands (answered
            by someone else first, expired, cancelled, or still open when the answer was refused), or None for
            an unknown id.
    """

    won: bool
    request: Optional[dict]


class PersonRequestsRepository:
    """Reads and writes of ``person_requests``."""

    #: :meth:`settled_behind_waiting`'s query. It starts from what still waits (``waiting`` runs and pauses, both
    #: indexed on their status), so its cost follows how much waits, not how many requests were ever settled.
    SETTLED_BEHIND_WAITING_SQL = """
        WITH behind AS (
            SELECT pr.* FROM workflow_runs r
            JOIN person_requests pr ON pr.workflow_run_id = r.id
            WHERE r.status = 'waiting' AND pr.kind = 'step' AND pr.status <> 'open' AND pr.closed_at < :before
              AND pr.node_id = r.checkpoint ->> 'node_id'
              AND (r.checkpoint ->> 'request_id' IS NULL OR r.checkpoint ->> 'request_id' = CAST(pr.id AS text))
              AND NOT EXISTS (
                  SELECT 1 FROM person_requests later
                  WHERE later.workflow_run_id = r.id AND later.created_at > pr.created_at
              )
            UNION ALL
            SELECT pr.* FROM agent_run_pauses p
            JOIN person_requests pr
              ON pr.kind = 'tool' AND pr.details ->> 'pause_id' = CAST(p.id AS text)
             AND pr.details ->> 'call_id' = p.current_call_id
            WHERE p.status = 'waiting' AND pr.status <> 'open' AND pr.closed_at < :before
        )
        SELECT * FROM behind ORDER BY closed_at ASC, id ASC LIMIT :limit
    """

    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def create(
        self,
        *,
        kind: str,
        team_id: Optional[str],
        owner_id: str,
        title: str,
        asked_user_ids: Iterable[str],
        deadline: datetime,
        message: str = "",
        answers: Optional[list] = None,
        fields: Optional[list] = None,
        details: Optional[dict] = None,
        ask: Optional[dict] = None,
        starter_id: Optional[str] = None,
        trigger: str = "app",
        workflow_run_id: Optional[str] = None,
        node_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        created_at: Optional[datetime] = None,
        request_id: Optional[str] = None,
    ) -> dict:
        """Insert an open request.

        Args:
            kind: ``step`` or ``tool``.
            team_id: The workspace's team, or None for Personal.
            owner_id: The Personal owner, or the team's principal.
            title: What the request is called (the step's title).
            asked_user_ids: The people who may answer; deduplicated and sorted, never empty.
            deadline: When it expires.
            message: The rendered message.
            answers: ``[{label, sourceHandle}]``.
            fields: ``[{key, label, type, default, options}]``, defaults rendered.
            details: What a tool request shows (``{tool, action, arguments, …}``); empty for a step.
            ask: The rule as applied (``{mode, role?, people?, configured_mode?}``).
            starter_id: The person who started the run, if any.
            trigger: ``app``, ``schedule``, ``webhook`` or ``api``.
            workflow_run_id: The run that waits (required for a step).
            node_id: The step's node id (required for a step).
            conversation_id: The chat it came from, if any.
            agent_id: The agent it came from, if any.
            created_at: Override of the creation time (tests); the database's ``now()`` otherwise.
            request_id: The new row's id, when the caller decided it beforehand (a waiting run names its
                request in its checkpoint before the request is made); a fresh one otherwise.

        Returns:
            dict: The new row.

        Raises:
            ValueError: Nobody is asked, or an unknown kind or trigger.
        """
        asked = sorted({str(u) for u in asked_user_ids if u})
        if not asked:
            raise ValueError("a request needs at least one person to ask")
        if kind not in KINDS:
            raise ValueError(f"unknown request kind: {kind!r}")
        if trigger not in TRIGGERS:
            raise ValueError(f"unknown request trigger: {trigger!r}")
        values: dict[str, Any] = {
            "kind": kind,
            "team_id": str(team_id) if team_id else None,
            "owner_id": owner_id,
            "title": title,
            "message": message or "",
            "answers": list(answers or []),
            "fields": list(fields or []),
            "details": dict(details or {}),
            "ask": dict(ask or {}),
            "asked_user_ids": asked,
            "deadline": deadline,
            "starter_id": starter_id,
            "trigger": trigger,
            "workflow_run_id": str(workflow_run_id) if workflow_run_id else None,
            "node_id": node_id,
            "conversation_id": str(conversation_id) if conversation_id else None,
            "agent_id": str(agent_id) if agent_id else None,
        }
        if created_at is not None:
            values["created_at"] = created_at
        if request_id is not None:
            values["id"] = str(request_id)
        stmt = pg_insert(person_requests_table).values(**values).returning(person_requests_table)
        return row_to_dict(self._conn.execute(stmt).fetchone())

    def get(self, request_id: str) -> Optional[dict]:
        """One request by id, or None (a malformed id included)."""
        if not looks_like_uuid(request_id):
            return None
        row = self._conn.execute(
            text("SELECT * FROM person_requests WHERE id = CAST(:id AS uuid)"), {"id": str(request_id)}
        ).fetchone()
        return row_to_dict(row) if row is not None else None

    def list_open_for_person(self, user_id: str, team_id: Optional[str], *, limit: int = _DEFAULT_LIMIT) -> list[dict]:
        """Open requests a person may answer in one workspace, soonest deadline first ("Needs you").

        Args:
            user_id: The person.
            team_id: The workspace's team, or None for Personal.
            limit: Most rows (capped at 200).

        Returns:
            The rows.
        """
        rows = self._conn.execute(
            text(
                "SELECT pr.* FROM person_requests pr "
                f"WHERE pr.status = 'open' AND {_workspace_sql('pr')} AND {may_answer_sql('pr', ':user_id')} "
                "ORDER BY pr.deadline ASC, pr.id ASC LIMIT :limit"
            ),
            {"user_id": user_id, "team_id": str(team_id) if team_id else None, "limit": _limit(limit)},
        ).fetchall()
        return [row_to_dict(r) for r in rows]

    def open_counts_for_person(self, user_id: str) -> dict[Optional[str], int]:
        """How many open requests wait for a person in each workspace, in one query (the workspace switcher).

        Args:
            user_id: The person.

        Returns:
            ``{team_id or None (Personal): count}``; workspaces with none are absent.
        """
        rows = self._conn.execute(
            text(
                "SELECT pr.team_id, count(*) FROM person_requests pr "
                f"WHERE pr.status = 'open' AND {may_answer_sql('pr', ':user_id')} GROUP BY pr.team_id"
            ),
            {"user_id": user_id},
        ).fetchall()
        return {(str(team) if team else None): int(count) for team, count in rows}

    def count_open_tool_for_agent(self, agent_id: str, *, limit: int) -> int:
        """How many ``tool`` requests of an agent are open, counted up to ``limit`` (the cap on asking).

        One query on ``person_requests_agent_idx``; the count stops at
        ``limit``, so an agent with many waiting costs no more than one at the cap.

        Args:
            agent_id: The agent; a malformed id counts none.
            limit: The most to count.

        Returns:
            The count, at most ``limit``.
        """
        if not looks_like_uuid(agent_id):
            return 0
        return int(
            self._conn.execute(
                text(
                    "SELECT count(*) FROM (SELECT 1 FROM person_requests "
                    "WHERE agent_id = CAST(:agent_id AS uuid) AND status = 'open' AND kind = 'tool' "
                    "LIMIT :limit) AS waiting"
                ),
                {"agent_id": str(agent_id), "limit": max(int(limit), 0)},
            ).scalar()
            or 0
        )

    def open_ids_for_agents(
        self, agent_ids: Iterable[str], *, workflow_ids: Iterable[str] = (), kind: Optional[str] = None
    ) -> list[str]:
        """The ids of the open requests of these agents, and of the runs of these workflows.

        Read before an agent is deleted (its id is then nulled, and its
        workflow's runs go with the workflow) or moved. A step request of a
        run with no agent recorded (the builder's Preview) is found through its
        run's workflow.

        Args:
            agent_ids: The agents; malformed ids have none.
            workflow_ids: Their workflows, whose runs' ``step`` requests count too.
            kind: Only ``step`` or only ``tool`` requests; both when None.

        Returns:
            The request ids, oldest first.
        """
        agents = [str(a) for a in agent_ids if looks_like_uuid(str(a))]
        workflows = [str(w) for w in workflow_ids if looks_like_uuid(str(w))]
        if not agents and not workflows:
            return []
        rows = self._conn.execute(
            text(
                "SELECT id FROM person_requests WHERE status = 'open' "
                "AND (CAST(:kind AS text) IS NULL OR kind = :kind) "
                "AND (agent_id = ANY(CAST(:agents AS uuid[])) OR (kind = 'step' AND workflow_run_id IN "
                "(SELECT id FROM workflow_runs WHERE workflow_id = ANY(CAST(:workflows AS uuid[]))))) "
                "ORDER BY created_at"
            ),
            {"agents": agents, "workflows": workflows, "kind": kind},
        ).fetchall()
        return [str(r[0]) for r in rows]

    def purge_closed_before(self, cutoff: datetime, *, limit: int) -> tuple[int, int]:
        """Delete up to ``limit`` requests closed before ``cutoff``, oldest first, and the pauses still on them.

        Children first: the ``agent_run_pauses`` rows whose ``request_id`` is
        one of them, then the requests. Open requests (no ``closed_at``) are
        never touched. Two sweeps racing delete each row once.

        Args:
            cutoff: Requests closed before this go.
            limit: Most requests in one call; the next sweep takes the rest.

        Returns:
            ``(requests, pauses)`` deleted.
        """
        ids = [
            str(r[0])
            for r in self._conn.execute(
                text(
                    "SELECT id FROM person_requests WHERE closed_at < :cutoff "
                    "ORDER BY closed_at LIMIT :limit FOR UPDATE SKIP LOCKED"
                ),
                {"cutoff": cutoff, "limit": max(int(limit), 0)},
            ).fetchall()
        ]
        if not ids:
            return 0, 0
        pauses = self._conn.execute(
            text("DELETE FROM agent_run_pauses WHERE request_id = ANY(CAST(:ids AS uuid[]))"), {"ids": ids}
        ).rowcount
        requests = self._conn.execute(
            text("DELETE FROM person_requests WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": ids}
        ).rowcount
        return int(requests or 0), int(pauses or 0)

    def lock_tool_requests_of(self, agent_id: str) -> None:
        """Hold the agent's tool-request lock until this transaction ends.

        Taken before counting the open ``tool`` requests and inserting one, so
        two runs asking at once cannot both read a count under the cap.

        Args:
            agent_id: The agent.
        """
        self._conn.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": f"person_requests:tool:{str(agent_id).lower()}"},
        )

    def list_open_started_by(
        self, starter_id: str, team_id: Optional[str], *, limit: int = _DEFAULT_LIMIT
    ) -> list[dict]:
        """Open requests a person's runs wait on in one workspace, oldest first ("Waiting for {name}").

        Args:
            starter_id: The person who started the runs.
            team_id: The workspace's team, or None for Personal.
            limit: Most rows (capped at 200).

        Returns:
            The rows, while the starter is still in the workspace.
        """
        rows = self._conn.execute(
            text(
                "SELECT pr.* FROM person_requests pr "
                f"WHERE pr.status = 'open' AND pr.starter_id = :user_id AND {_workspace_sql('pr')} "
                f"AND {team_member_sql('pr', ':user_id')} "
                "ORDER BY pr.created_at ASC, pr.id ASC LIMIT :limit"
            ),
            {"user_id": starter_id, "team_id": str(team_id) if team_id else None, "limit": _limit(limit)},
        ).fetchall()
        return [row_to_dict(r) for r in rows]

    def list_history(
        self,
        user_id: str,
        team_id: Optional[str],
        *,
        since: Optional[datetime] = None,
        statuses: Optional[Iterable[str]] = None,
        limit: int = _DEFAULT_LIMIT,
    ) -> list[dict]:
        """Closed requests a person was asked or started in one workspace, newest closed first (History).

        Args:
            user_id: The person.
            team_id: The workspace's team, or None for Personal.
            since: Only requests closed at or after this moment.
            statuses: Only these of ``answered``, ``expired``, ``cancelled``; all three by default.
            limit: Most rows (capped at 200).

        Returns:
            The rows, while the person is still in the workspace.
        """
        closed = [s for s in (statuses or STATUSES) if s != "open" and s in STATUSES]
        if not closed:
            return []
        clauses = [
            "pr.status = ANY(:statuses)",
            _workspace_sql("pr"),
            "(pr.asked_user_ids @> ARRAY[CAST(:user_id AS text)] OR pr.starter_id = :user_id)",
            team_member_sql("pr", ":user_id"),
        ]
        params: dict[str, Any] = {
            "user_id": user_id,
            "team_id": str(team_id) if team_id else None,
            "statuses": closed,
            "limit": _limit(limit),
        }
        if since is not None:
            clauses.append("pr.closed_at >= :since")
            params["since"] = since
        rows = self._conn.execute(
            text(
                f"SELECT pr.* FROM person_requests pr WHERE {' AND '.join(clauses)} "
                "ORDER BY pr.closed_at DESC, pr.id DESC LIMIT :limit"
            ),
            params,
        ).fetchall()
        return [row_to_dict(r) for r in rows]

    def claim_answer(
        self,
        request_id: str,
        user_id: str,
        *,
        answer: str,
        comment: Optional[str] = None,
        field_values: Optional[dict] = None,
        now: Optional[datetime] = None,
    ) -> Claim:
        """Record an answer if it is the first: one conditional update, first answer wins.

        It takes only while the request is open, before its deadline, from someone in ``asked_user_ids``,
        with an answer id among ``answers[].sourceHandle``. Whether the person still holds the role asked is
        the caller's check (``may_answer``), as is the validation of ``field_values``.

        Args:
            request_id: The request.
            user_id: Who answers.
            answer: The chosen answer's handle.
            comment: Their comment, if any.
            field_values: ``{field key: value}``, already validated.
            now: The answer's time (tests); now otherwise.

        Returns:
            Claim: ``won`` and the row as it stands.
        """
        if not looks_like_uuid(request_id):
            return Claim(False, None)
        moment = _now(now)
        stmt = (
            person_requests_table.update()
            .where(person_requests_table.c.id == str(request_id))
            .where(person_requests_table.c.status == "open")
            .where(person_requests_table.c.deadline > moment)
            .where(person_requests_table.c.asked_user_ids.contains([str(user_id)]))
            .where(
                text(
                    "EXISTS (SELECT 1 FROM jsonb_array_elements(person_requests.answers) pr_a "
                    "WHERE pr_a ->> 'sourceHandle' = :claimed_answer)"
                ).bindparams(claimed_answer=str(answer))
            )
            .values(
                status="answered",
                answer=str(answer),
                answered_by=str(user_id),
                answered_at=moment,
                closed_at=moment,
                comment=comment if comment else None,
                field_values=field_values if field_values else None,
            )
            .returning(person_requests_table)
        )
        row = self._conn.execute(stmt).fetchone()
        if row is not None:
            return Claim(True, row_to_dict(row))
        return Claim(False, self.get(request_id))

    def cancel(self, request_id: str, starter_id: Optional[str], *, now: Optional[datetime] = None) -> Optional[dict]:
        """Cancel an open request.

        Args:
            request_id: The request.
            starter_id: The person cancelling, who must be its starter; None for the system (a run deleted or
                ended another way), which skips that check.
            now: The time (tests); now otherwise.

        Returns:
            The cancelled row, or None when it was not open, not theirs, or unknown.
        """
        if not looks_like_uuid(request_id):
            return None
        stmt = (
            person_requests_table.update()
            .where(person_requests_table.c.id == str(request_id))
            .where(person_requests_table.c.status == "open")
        )
        if starter_id is not None:
            stmt = stmt.where(person_requests_table.c.starter_id == str(starter_id))
        row = self._conn.execute(
            stmt.values(status="cancelled", closed_at=_now(now)).returning(person_requests_table)
        ).fetchone()
        return row_to_dict(row) if row is not None else None

    def expire_overdue(self, *, now: Optional[datetime] = None, limit: int = 100) -> list[dict]:
        """Expire open requests past their deadline and return them (the expiry sweep).

        Rows another sweep (or an answer) holds are skipped, and the update re-checks ``open``, so two sweeps
        racing never expire one request twice; each row comes back from exactly one of them.

        Args:
            now: The sweep's time (tests); now otherwise.
            limit: Most rows in one call; the next sweep takes the rest.

        Returns:
            The rows it expired, soonest deadline first.
        """
        moment = _now(now)
        rows = self._conn.execute(
            text(
                """
                -- Materialized: a subquery in FROM may be scanned again per row, and LIMIT with
                -- SKIP LOCKED would then pick further rows each time.
                WITH due AS MATERIALIZED (
                    SELECT id FROM person_requests
                    WHERE status = 'open' AND deadline <= :now
                    ORDER BY deadline ASC, id ASC
                    LIMIT :limit
                    FOR UPDATE SKIP LOCKED
                )
                UPDATE person_requests pr SET status = 'expired', closed_at = :now
                FROM due
                WHERE pr.id = due.id AND pr.status = 'open'
                RETURNING pr.*
                """
            ),
            {"now": moment, "limit": max(1, int(limit))},
        ).fetchall()
        expired = [row_to_dict(r) for r in rows]
        expired.sort(key=lambda r: (str(r.get("deadline")), str(r.get("id"))))
        return expired

    def settled_behind_waiting(self, *, before: datetime, limit: int = 50) -> list[dict]:
        """Settled requests whose run still waits on them: a resume that was never enqueued (the reconcile).

        A ``step`` request counts when its run is still ``waiting`` on it (its step, the request its
        checkpoint names) and this is the run's latest request; a ``tool`` request when its paused agent
        run (``agent_run_pauses``) still waits on the request's call. Only requests settled before
        ``before``: the grace leaves an enqueue that is on its way alone. There is no oldest: a run
        that waits through a long broker outage is still found; each match is one the resume carries on.

        Args:
            before: Settled before this (now minus the grace).
            limit: Most rows in one call.

        Returns:
            The request rows, oldest settled first.
        """
        rows = self._conn.execute(
            text(self.SETTLED_BEHIND_WAITING_SQL),
            {"before": before, "limit": _limit(limit)},
        ).fetchall()
        return [row_to_dict(r) for r in rows]

    def list_for_run(self, run_id: str) -> list[dict]:
        """Every request of a run, oldest first."""
        if not looks_like_uuid(run_id):
            return []
        rows = self._conn.execute(
            text(
                "SELECT * FROM person_requests WHERE workflow_run_id = CAST(:id AS uuid) "
                "ORDER BY created_at ASC, id ASC"
            ),
            {"id": str(run_id)},
        ).fetchall()
        return [row_to_dict(r) for r in rows]

    def open_for_run(self, run_id: str) -> Optional[dict]:
        """The request a run waits on, or None (a run waits on one at a time)."""
        if not looks_like_uuid(run_id):
            return None
        row = self._conn.execute(
            text("SELECT * FROM person_requests WHERE workflow_run_id = CAST(:id AS uuid) AND status = 'open'"),
            {"id": str(run_id)},
        ).fetchone()
        return row_to_dict(row) if row is not None else None

    def list_for_conversation(self, conversation_id: str, *, open_only: bool = False) -> list[dict]:
        """The requests made from a chat, oldest first.

        Args:
            conversation_id: The chat.
            open_only: Only the open ones.

        Returns:
            The rows.
        """
        if not looks_like_uuid(conversation_id):
            return []
        status = " AND status = 'open'" if open_only else ""
        rows = self._conn.execute(
            text(
                f"SELECT * FROM person_requests WHERE conversation_id = CAST(:id AS uuid){status} "
                "ORDER BY created_at ASC, id ASC"
            ),
            {"id": str(conversation_id)},
        ).fetchall()
        return [row_to_dict(r) for r in rows]

    def open_in_conversation_from(self, conversation_id: str, position: int) -> list[str]:
        """The open requests that a chat's turns at ``position`` or later wait on.

        A turn waits on the request its message keeps (``message_metadata.person_request``). An edit or a
        retry at ``position`` deletes those turns, so it must not go ahead while one of them is open.

        Args:
            conversation_id: The chat.
            position: The first message position counted.

        Returns:
            The open requests' ids, in message order.
        """
        if not looks_like_uuid(conversation_id):
            return []
        rows = self._conn.execute(
            text(
                "SELECT pr.id FROM conversation_messages m "
                "JOIN person_requests pr ON pr.id::text = m.message_metadata->'person_request'->>'id' "
                "WHERE m.conversation_id = CAST(:id AS uuid) AND m.position >= :position "
                "AND pr.status = 'open' ORDER BY m.position"
            ),
            {"id": str(conversation_id), "position": int(position)},
        ).fetchall()
        return [str(r[0]) for r in rows]

    def open_ids_for_schedule(self, schedule_id: str) -> list[str]:
        """The open requests that runs a schedule started wait on.

        The link is the schedule id the wait keeps: a step request's run
        ``checkpoint``, or a tool request's pause ``state``. Read when the
        schedule is deleted, so those runs end with it.

        Args:
            schedule_id: The schedule; a malformed id has none.

        Returns:
            The request ids, oldest first.
        """
        if not looks_like_uuid(schedule_id):
            return []
        rows = self._conn.execute(
            text(
                """
                SELECT pr.id FROM person_requests pr
                LEFT JOIN workflow_runs r ON pr.kind = 'step' AND r.id = pr.workflow_run_id
                LEFT JOIN agent_run_pauses p ON pr.kind = 'tool' AND p.id::text = pr.details ->> 'pause_id'
                WHERE pr.status = 'open'
                  AND (r.checkpoint ->> 'schedule_id' = :id OR p.state ->> 'schedule_id' = :id)
                ORDER BY pr.created_at
                """
            ),
            {"id": str(schedule_id)},
        ).fetchall()
        return [str(r[0]) for r in rows]

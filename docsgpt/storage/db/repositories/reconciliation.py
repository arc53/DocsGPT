"""Repository for reconciliation sweeps over stuck durability rows."""

from __future__ import annotations

from typing import Any, Dict, Iterable

from sqlalchemy import Connection, text

from docsgpt.storage.db.base_repository import looks_like_uuid, row_to_dict


# A wiki task chain (``task_dedup`` row ``{d}``) that is over without its work
# done: failed; or pending with a lease that lapsed :age minutes ago (the
# worker died and nothing ran it again); or pending, its lease released, after
# its last run (:runs); or its send failed (unsent :age minutes after the
# claim); or idle: no lease :idle hours after its claim, its message (queued,
# or a retry) presumed lost by the broker, as no backlog runs that long. A row
# sent and not yet started, or waiting out a retry, is not over before that.
# The table keeps no time of a row's last run: the claim's is the clock, and
# the reconciler's resend of an unsent claim restarts it (``take_unsent_task``).
# Never NULL.
WIKI_CHAIN_OVER = """(
    {d}.status = 'failed'
    OR ({d}.status = 'pending' AND (
        COALESCE({d}.lease_expires_at < now() - make_interval(mins => :age), false)
        OR ({d}.lease_expires_at IS NULL AND {d}.attempt_count >= :runs)
        OR ({d}.lease_expires_at IS NULL AND {d}.attempt_count = 0 AND {d}.task_id = :unsent
            AND {d}.created_at < now() - make_interval(mins => :age))
        OR ({d}.lease_expires_at IS NULL AND {d}.created_at < now() - make_interval(hours => :idle))
    ))
)"""


class ReconciliationRepository:
    """Sweeps and terminal writes for the reconciler beat task."""

    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def find_and_lock_stuck_messages(
        self, *, age_minutes: int = 5, tool_grace_minutes: int = 15,
        limit: int = 100,
    ) -> list[dict]:
        """Lock stuck pending/streaming messages skipping live resumes.

        Staleness rides on the **later of** ``cm.timestamp`` (creation)
        and ``message_metadata.last_heartbeat_at`` (route heartbeat). An
        in-flight stream that re-stamps the heartbeat each minute stays
        out of the sweep; reconciler-side writes deliberately don't
        touch either column so the per-row attempts counter advances
        across ticks. Liveness exemption covers both ``pending`` (paused
        waiting for resume) and ``resuming`` (actively executing)
        ``pending_tool_state`` rows so a paused message survives until
        the PT row's own TTL retires it. The PT row must name this message
        as its ``agent_config.reserved_message_id``: the row is keyed per
        conversation, so a later turn sent while an earlier one waits on
        approval would otherwise borrow that pause.

        A second exemption covers **server-executed** tools.
        ``pending_tool_state`` is only written on the pause path (client-side
        tools, approval gates), so an agent grinding through
        ``google_search``/``read_webpage``/``code_executor`` rounds has no PT
        row and was swept as "stuck" while perfectly healthy. A message with a
        ``proposed``/``executed`` ``tool_call_attempts`` row that transitioned
        within ``tool_grace_minutes`` is therefore also exempt. This is
        deliberately redundant with the stream's timed heartbeat: that write
        shares the app's connection pool, so pool pressure is exactly the
        moment liveness should not depend on it, whereas these rows were
        committed earlier by a different code path.

        Note the coupling — the ``proposed`` (5 min) and ``executed`` (15 min)
        sweeps below both flip rows to ``failed``, which drops them out of this
        exemption. That is intentional (a genuinely dead stream's exemption
        expires rather than lasting forever), but it means shortening either
        sweep silently shortens this grace too.

        Args:
            age_minutes: Staleness threshold for the message row.
            tool_grace_minutes: How recently a tool call must have transitioned
                for its message to count as live.
            limit: Maximum rows to lock per tick.

        Returns:
            The locked rows as dicts.
        """
        result = self._conn.execute(
            text(
                """
                SELECT cm.id, cm.conversation_id, cm.user_id, cm.timestamp,
                       cm.message_metadata
                FROM conversation_messages cm
                WHERE cm.status IN ('pending', 'streaming')
                  AND cm.timestamp < now() - make_interval(mins => :age)
                  AND COALESCE(
                      (cm.message_metadata->>'last_heartbeat_at')::timestamptz,
                      cm.timestamp
                  ) < now() - make_interval(mins => :age)
                  AND NOT EXISTS (
                      SELECT 1
                      FROM pending_tool_state pts
                      WHERE pts.conversation_id = cm.conversation_id
                        AND pts.user_id = cm.user_id
                        AND pts.agent_config->>'reserved_message_id' = cm.id::text
                        AND (
                            (pts.status = 'pending'
                             AND pts.expires_at > now())
                            OR
                            (pts.status = 'resuming'
                             AND pts.resumed_at
                                 > now() - interval '10 minutes')
                        )
                  )
                  AND NOT EXISTS (
                      SELECT 1
                      FROM tool_call_attempts tca
                      WHERE tca.message_id = cm.id
                        AND tca.status IN ('proposed', 'executed')
                        AND tca.updated_at
                            > now() - make_interval(mins => :tool_grace)
                  )
                ORDER BY cm.timestamp ASC
                LIMIT :limit
                FOR UPDATE OF cm SKIP LOCKED
                """
            ),
            {
                "age": age_minutes,
                "tool_grace": tool_grace_minutes,
                "limit": limit,
            },
        )
        return [row_to_dict(r) for r in result.fetchall()]

    def find_and_lock_proposed_tool_calls(
        self, *, age_minutes: int = 5, limit: int = 100,
    ) -> list[dict]:
        """Lock tool_call_attempts that never advanced past ``proposed``.

        A call whose message is still in flight and heartbeating is left alone:
        the row is written just before the tool starts and flips to
        ``executed`` only when it returns, so a long call (a ``run_code`` may
        run up to ``SANDBOX_EXEC_MAX_TIMEOUT``) is ``proposed`` the whole time.
        The stream stamps ``last_heartbeat_at`` every 30 s from an in-process
        thread, so a heartbeat fresher than ``age_minutes`` on a non-terminal
        message means the owning stream is alive. A call handed off to a
        running background job is alive too: the job settles the row when it
        finishes, and the background sweep reports a lost one. Calls without a
        message, or whose stream died, are swept as before.

        Args:
            age_minutes: Staleness threshold for the row and for the heartbeat.
            limit: Maximum rows to lock per tick.

        Returns:
            The locked rows as dicts.
        """
        result = self._conn.execute(
            text(
                """
                SELECT call_id, message_id, tool_id, tool_name, action_name,
                       arguments, attempted_at, updated_at
                FROM tool_call_attempts tca
                WHERE tca.status = 'proposed'
                  AND tca.attempted_at < now() - make_interval(mins => :age)
                  AND NOT EXISTS (
                      SELECT 1
                      FROM conversation_messages cm
                      WHERE cm.id = tca.message_id
                        AND cm.status NOT IN ('complete', 'failed')
                        AND (cm.message_metadata->>'last_heartbeat_at')::timestamptz
                            > now() - make_interval(mins => :age)
                  )
                  AND NOT EXISTS (
                      SELECT 1
                      FROM background_jobs bj
                      WHERE bj.tool_call_id = tca.call_id
                        AND bj.status = 'working'
                  )
                ORDER BY tca.attempted_at ASC
                LIMIT :limit
                FOR UPDATE OF tca SKIP LOCKED
                """
            ),
            {"age": age_minutes, "limit": limit},
        )
        return [row_to_dict(r) for r in result.fetchall()]

    def find_and_lock_executed_tool_calls(
        self, *, age_minutes: int = 15, limit: int = 100,
    ) -> list[dict]:
        """Lock tool_call_attempts stuck in ``executed`` past confirm window.

        A call whose turn is paused on ``pending_tool_state`` is left alone:
        the row is confirmed when the turn finalizes, and a paused turn only
        finalizes after the user answers the approval (or the pause expires and
        ``cleanup_pending_tool_state`` fails the message, which confirms it
        too). The pause outlives this window — its TTL is 30 minutes — so
        without the exemption a call that ran before the pause, or was approved
        on one resume before the turn paused again, was failed while the side
        effect it reports had committed. The predicate matches
        :meth:`find_and_lock_stuck_messages`.

        Args:
            age_minutes: How long a row may sit in ``executed``.
            limit: Maximum rows to lock per tick.

        Returns:
            The locked rows as dicts.
        """
        result = self._conn.execute(
            text(
                """
                SELECT tca.call_id, tca.message_id, tca.tool_id, tca.tool_name,
                       tca.action_name, tca.arguments, tca.result,
                       tca.attempted_at, tca.updated_at
                FROM tool_call_attempts tca
                WHERE tca.status = 'executed'
                  AND NOT EXISTS (
                      SELECT 1 FROM conversation_messages cm
                      WHERE cm.id = tca.message_id
                        AND cm.status IN ('pending', 'streaming')
                        AND (cm.message_metadata->>'last_heartbeat_at')::timestamptz
                            > now() - interval '2 minutes'
                  )
                  AND tca.updated_at < now() - make_interval(mins => :age)
                  AND NOT EXISTS (
                      SELECT 1
                      FROM conversation_messages cm
                      JOIN pending_tool_state pts
                        ON pts.conversation_id = cm.conversation_id
                       AND pts.user_id = cm.user_id
                       AND pts.agent_config->>'reserved_message_id' = cm.id::text
                      WHERE cm.id = tca.message_id
                        AND cm.status IN ('pending', 'streaming')
                        AND (
                            (pts.status = 'pending'
                             AND pts.expires_at > now())
                            OR
                            (pts.status = 'resuming'
                             AND pts.resumed_at
                                 > now() - interval '10 minutes')
                        )
                  )
                ORDER BY tca.updated_at ASC
                LIMIT :limit
                FOR UPDATE OF tca SKIP LOCKED
                """
            ),
            {"age": age_minutes, "limit": limit},
        )
        return [row_to_dict(r) for r in result.fetchall()]

    def find_and_lock_stalled_ingests(
        self, *, age_minutes: int = 30, limit: int = 100,
    ) -> list[dict]:
        """Lock still-active ingest checkpoints with a silent heartbeat.

        The ``status = 'active'`` filter skips rows already escalated to
        ``'stalled'``, so a dead ingest is alerted once, not every tick.
        """
        result = self._conn.execute(
            text(
                """
                SELECT icp.source_id, icp.total_chunks, icp.embedded_chunks,
                       icp.last_index, icp.last_updated, icp.attempt_id,
                       icp.dispatch, icp.resume_attempts,
                       s.user_id, s.name AS source_name
                FROM ingest_chunk_progress icp
                LEFT JOIN sources s ON s.id = icp.source_id
                WHERE icp.last_updated < now() - make_interval(mins => :age)
                  AND icp.embedded_chunks < icp.total_chunks
                  AND icp.status = 'active'
                ORDER BY icp.last_updated ASC
                LIMIT :limit
                FOR UPDATE OF icp SKIP LOCKED
                """
            ),
            {"age": age_minutes, "limit": limit},
        )
        return [row_to_dict(r) for r in result.fetchall()]

    def find_stale_pending_wiki_pages(
        self, *, age_minutes: int, idle_hours: int, runs: int, generations: int, window: int, limit: int,
    ) -> list[dict]:
        """Wiki pages left ``pending`` ``age_minutes`` after their last write whose re-embed chains are all over.

        A write or a rename marks a page pending and queues its re-embed,
        which marks it ``embedded`` or ``failed``. The page's chains are its
        re-embed key and the keys the reconciler sent it again under
        (``wiki_reembed_requeue_key``, built here in SQL); a page is read only
        when none of them is pending and may still run
        (:data:`WIKI_CHAIN_OVER`). A chain done while its page is still
        pending marked nothing, so it counts as over too. One with no row at
        all was never started: its send failed, or it is still queued by a
        sender that claims nothing.

        Only the ``window`` oldest pending pages are looked at: their chains
        are read per page, and ``wiki_pages`` has no index on
        ``embed_status``, so the rest of the table is only scanned and
        sorted. A page holds a place there while a chain of it may still run,
        that is while its message waits in the queue (at most
        ``idle_hours``): a page behind them is looked at once the queue has
        run that far, which its own resend would have waited for too.

        Args:
            age_minutes: How long since the page's last write, and how long a
                lapsed lease or an unsent claim waits before its chain is over.
            idle_hours: How long after its claim a chain with no lease counts as over.
            runs: How many runs a chain has (the task's first run and its retries).
            generations: How many times a page is sent again at most.
            window: How many of the oldest pending pages are looked at.
            limit: At most this many pages.

        Returns:
            ``{id, source_id, path, version, content_hash, user_id, top_generation, top_unsent}`` rows, oldest
            write first: ``top_generation`` is the last chain's (``None`` without any), ``top_unsent`` whether
            that chain's send failed.
        """
        from docsgpt.storage.db.repositories.idempotency import UNSENT_TASK_ID

        result = self._conn.execute(
            text(
                f"""
                WITH oldest AS (
                    SELECT p.id, p.source_id, p.path, p.version, p.content_hash, p.updated_at
                    FROM wiki_pages p
                    WHERE p.embed_status = 'pending'
                      AND p.updated_at < now() - make_interval(mins => :age)
                    ORDER BY p.updated_at ASC
                    LIMIT :window
                )
                SELECT o.id, o.source_id, o.path, o.version, o.content_hash, s.user_id,
                       c.top_generation, c.top_unsent
                FROM oldest o
                JOIN sources s ON s.id = o.source_id
                LEFT JOIN LATERAL (
                    SELECT max(g.n) AS top_generation,
                           bool_or(d.status = 'pending' AND NOT {WIKI_CHAIN_OVER.format(d="d")}) AS any_live,
                           (array_agg(d.status = 'pending' AND d.task_id = :unsent AND d.attempt_count = 0
                                      AND d.lease_expires_at IS NULL ORDER BY g.n DESC))[1] AS top_unsent
                    FROM generate_series(0, :generations) AS g(n)
                    -- wiki_reembed_requeue_key
                    JOIN task_dedup d ON d.idempotency_key = 'reembed-wiki:' || o.id || ':' || o.version || ':'
                        || o.path || CASE WHEN g.n = 0 THEN '' ELSE ':requeue:' || g.n END
                ) c ON true
                WHERE NOT COALESCE(c.any_live, false)
                ORDER BY o.updated_at ASC
                LIMIT :limit
                """
            ),
            {
                "age": int(age_minutes), "idle": int(idle_hours), "runs": int(runs), "generations": int(generations),
                "unsent": UNSENT_TASK_ID, "window": int(window), "limit": int(limit),
            },
        )
        return [row_to_dict(r) for r in result.fetchall()]

    def find_lost_wiki_purges(self, *, age_minutes: int, idle_hours: int, runs: int, limit: int) -> list[dict]:
        """Lock the claims of wiki page purges whose chain is over without the purge done, oldest first.

        The wiki tool claims a purge's ``task_dedup`` row with the delete or
        rename (``wiki_purge_key``); a chain is over by :data:`WIKI_CHAIN_OVER`.
        A purge sent and still waiting in the queue is not: sending it again
        would give it a second chain on the same row, and the two would spend
        one attempt budget. A claim abandoned (``abandoned`` in its result),
        or past the dedup window, is left alone.

        Args:
            age_minutes: How long a lease lapsed, or a claim stayed unsent, before the chain counts as over.
            idle_hours: How long after its claim a chain with no lease counts as over.
            runs: How many runs a chain has (the task's first run and its retries).
            limit: At most this many claims.

        Returns:
            ``{idempotency_key, status, attempt_count, task_id}`` rows.
        """
        from docsgpt.storage.db.repositories.idempotency import DEDUP_TTL_INTERVAL, UNSENT_TASK_ID

        result = self._conn.execute(
            text(
                f"""
                SELECT d.idempotency_key, d.status, d.attempt_count, d.task_id
                FROM task_dedup d
                WHERE d.task_name = 'reembed_wiki_page'
                  AND d.idempotency_key LIKE 'purge-wiki:%'
                  AND {WIKI_CHAIN_OVER.format(d="d")}
                  AND COALESCE(d.result_json ->> 'abandoned', '') <> 'true'
                  AND d.created_at > now() - CAST(:ttl AS interval)
                ORDER BY d.created_at ASC
                LIMIT :limit
                FOR UPDATE SKIP LOCKED
                """
            ),
            {
                "age": int(age_minutes), "idle": int(idle_hours), "runs": int(runs), "unsent": UNSENT_TASK_ID,
                "limit": int(limit),
                "ttl": DEDUP_TTL_INTERVAL,
            },
        )
        return [row_to_dict(r) for r in result.fetchall()]

    def settle_wiki_chain(self, key: str, status: str, result: Dict[str, Any]) -> bool:
        """End a wiki task's chain the reconciler replaced (``completed``) or gave up (``failed``).

        A copy of its message that runs later finds a ``completed`` row done,
        so it never spends the budget of the chain sent in its place.

        Args:
            key: The chain's idempotency key.
            status: ``completed`` or ``failed``.
            result: What the row records.

        Returns:
            ``True`` when the row was there.
        """
        import json

        result_set = self._conn.execute(
            text(
                "UPDATE task_dedup SET status = :status, result_json = CAST(:result AS jsonb), "
                "lease_owner_id = NULL, lease_expires_at = NULL WHERE idempotency_key = :key"
            ),
            {"key": key, "status": status, "result": json.dumps(result)},
        )
        return result_set.rowcount > 0

    def source_owners(self, source_ids: Iterable[str]) -> Dict[str, str]:
        """The owner (``user_id``) of each of ``source_ids`` that still exists; an id that is no UUID matches none."""
        ids = [str(source_id) for source_id in source_ids if looks_like_uuid(source_id)]
        if not ids:
            return {}
        result = self._conn.execute(
            text("SELECT id, user_id FROM sources WHERE id = ANY(CAST(:ids AS uuid[]))"),
            {"ids": ids},
        )
        return {str(row[0]): row[1] for row in result.fetchall()}

    def mark_ingest_stalled(self, source_id: str) -> bool:
        """Escalate a stalled checkpoint to terminal ``status='stalled'``.

        Drops the row out of the sweep so the reconciler alerts once;
        ``init_progress`` flips it back to ``'active'`` on reingest. The
        stored ``dispatch`` goes too: the ingest is not queued again.
        """
        result = self._conn.execute(
            text(
                "UPDATE ingest_chunk_progress SET status = 'stalled', dispatch = NULL "
                "WHERE source_id = CAST(:sid AS uuid)"
            ),
            {"sid": str(source_id)},
        )
        return result.rowcount > 0

    def mark_ingest_resumed(self, source_id: str, *, restart: bool = False) -> bool:
        """Count a resume of a stalled ingest and restart its stale window.

        Bumping ``last_updated`` keeps the sweep off the row until the queued
        task has had the full window to start embedding.

        Args:
            source_id: The ingest's source.
            restart: Also reset the checkpoint, for a store whose partial
                index died with the task (FAISS).

        Returns:
            ``True`` when the row was updated.
        """
        reset = ", last_index = -1, embedded_chunks = 0" if restart else ""
        result = self._conn.execute(
            text(
                "UPDATE ingest_chunk_progress "
                f"SET resume_attempts = resume_attempts + 1, last_updated = now(){reset} "
                "WHERE source_id = CAST(:sid AS uuid)"
            ),
            {"sid": str(source_id)},
        )
        return result.rowcount > 0

    def increment_message_reconcile_attempts(self, message_id: str) -> int:
        """Bump ``reconcile_attempts``, resetting it if the row proved alive.

        The counter means *consecutive* stale ticks, not a lifetime total. It
        used to be a pure accumulator, so a long tool loop that stalled, then
        recovered, then stalled again died on its second stall — with a
        counter whose name lied about what it counted. Each tick records the
        ``last_heartbeat_at`` it observed; if the heartbeat has advanced since
        the previous tick, the stream demonstrably produced life in between
        and the count restarts at 1.

        This also absorbs a race the timed heartbeat introduces: the
        reconciler can lock a row microseconds before the ticker's stamp
        commits, and without the reset that phantom attempt would be
        permanent.

        Safe against masking a dead stream: ``last_heartbeat_at`` is only ever
        written by ``heartbeat_message``, which runs in the process producing
        the stream. A dead producer cannot advance it, so the reset condition
        can never be met and escalation proceeds unchanged.

        Args:
            message_id: The message row to bump.

        Returns:
            The new consecutive-stale-tick count.
        """
        result = self._conn.execute(
            text(
                """
                UPDATE conversation_messages
                SET message_metadata =
                    jsonb_set(
                        jsonb_set(
                            COALESCE(message_metadata, '{}'::jsonb),
                            '{reconcile_attempts}',
                            to_jsonb(
                                CASE
                                    WHEN message_metadata->>'last_heartbeat_at'
                                         IS DISTINCT FROM
                                         message_metadata->>'last_reconcile_seen_heartbeat'
                                    THEN 1
                                    ELSE COALESCE(
                                        (message_metadata->>'reconcile_attempts')::int,
                                        0
                                    ) + 1
                                END
                            )
                        ),
                        '{last_reconcile_seen_heartbeat}',
                        COALESCE(
                            message_metadata->'last_heartbeat_at',
                            'null'::jsonb
                        )
                    )
                WHERE id = CAST(:message_id AS uuid)
                RETURNING (message_metadata->>'reconcile_attempts')::int
                         AS new_count
                """
            ),
            {"message_id": message_id},
        )
        row = result.fetchone()
        return int(row[0]) if row is not None else 0

    def mark_message_failed(self, message_id: str, *, error: str) -> bool:
        """Flip a message to ``status='failed'`` and stash ``error`` in metadata."""
        from docsgpt.storage.db.repositories.message_events import MessageEventsRepository
        from docsgpt.storage.db.repositories.steering import SteeringRepository

        unresolved = SteeringRepository(self._conn).close(message_id)
        if unresolved:
            journal = MessageEventsRepository(self._conn)
            last = journal.latest_sequence_no(message_id)
            first = 0 if last is None else last + 1
            journal.bulk_record(message_id, [
                (seq, "steering", entry.not_applied_event())
                for seq, entry in enumerate(unresolved, first)
            ])
        result = self._conn.execute(
            text(
                """
                UPDATE conversation_messages
                SET status = 'failed',
                    message_metadata = jsonb_set(
                        COALESCE(message_metadata, '{}'::jsonb),
                        '{error}',
                        to_jsonb(CAST(:error AS text))
                    )
                WHERE id = CAST(:message_id AS uuid)
                """
            ),
            {"message_id": message_id, "error": error},
        )
        return result.rowcount > 0

    def mark_message_approval_cleared(self, message_id: str) -> bool:
        """Record that this sweep also revoked an awaiting-approval prompt.

        Read by ``finalize_message``'s reclaim path, which refuses to revive a
        row whose ``pending_tool_state`` the reconciler already deleted and
        whose ``tool.approval.cleared`` event has already been published.

        Args:
            message_id: The message row to stamp.

        Returns:
            True when the row was stamped.
        """
        result = self._conn.execute(
            text(
                """
                UPDATE conversation_messages
                SET message_metadata = jsonb_set(
                    COALESCE(message_metadata, '{}'::jsonb),
                    '{reconciler_cleared_approval}',
                    'true'::jsonb
                )
                WHERE id = CAST(:message_id AS uuid)
                """
            ),
            {"message_id": message_id},
        )
        return result.rowcount > 0

    def mark_tool_call_failed(self, call_id: str, *, error: str) -> bool:
        """Flip a tool_call_attempts row to ``failed`` with ``error``."""
        result = self._conn.execute(
            text(
                "UPDATE tool_call_attempts SET status = 'failed', "
                "error = :error WHERE call_id = :call_id"
            ),
            {"call_id": call_id, "error": error},
        )
        return result.rowcount > 0

    def find_stuck_idempotency_pending(
        self,
        *,
        max_attempts: int,
        lease_grace_seconds: int = 60,
        limit: int = 100,
    ) -> list[dict]:
        """Lock ``task_dedup`` rows abandoned past the lease + retry budget.

        A row is "stuck" when:

        - ``status='pending'`` (lease was claimed but never finalised)
        - ``lease_expires_at`` is past by at least ``lease_grace_seconds``
          (the heartbeat thread is gone — the lease isn't going to come
          back)
        - ``attempt_count >= max_attempts`` (the poison-loop guard
          should already have escalated this; if it hasn't, the wrapper
          died before getting there)

        These rows would otherwise sit in ``pending`` until the 24 h
        TTL aged them out, blocking same-key retries via
        ``_lookup_completed`` returning None for the whole window.
        """
        result = self._conn.execute(
            text(
                """
                SELECT idempotency_key, task_name, task_id, attempt_count,
                       lease_owner_id, lease_expires_at, created_at
                FROM task_dedup
                WHERE status = 'pending'
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at
                      < now() - make_interval(secs => :grace)
                  AND attempt_count >= :max_attempts
                ORDER BY created_at ASC
                LIMIT :limit
                FOR UPDATE SKIP LOCKED
                """
            ),
            {
                "max_attempts": int(max_attempts),
                "grace": int(lease_grace_seconds),
                "limit": int(limit),
            },
        )
        return [row_to_dict(r) for r in result.fetchall()]

    def mark_idempotency_pending_failed(
        self, key: str, *, error: str,
    ) -> bool:
        """Promote a stuck pending ``task_dedup`` row to ``failed``."""
        from docsgpt.storage.db.serialization import PGNativeJSONEncoder
        import json

        result = self._conn.execute(
            text(
                """
                UPDATE task_dedup
                SET status = 'failed',
                    result_json = CAST(:result AS jsonb),
                    lease_owner_id = NULL,
                    lease_expires_at = NULL
                WHERE idempotency_key = :key
                  AND status = 'pending'
                """
            ),
            {
                "key": key,
                "result": json.dumps(
                    {
                        "success": False,
                        "error": error,
                        "reconciled": True,
                    },
                    cls=PGNativeJSONEncoder,
                ),
            },
        )
        return result.rowcount > 0

"""Repository for the ``pending_tool_state`` table.

Provides the continuation lifecycle operations for ``pending_tool_state``:

- save_state  → upsert (INSERT ... ON CONFLICT DO UPDATE)
- load_state  → fetch live pending state by (conversation_id, user_id)
- claim_state → atomically transition live pending state to ``resuming``
- delete_state → delete_one by (conversation_id, user_id), optionally one message's
- abandon     → delete a still-pending pause a new turn moved past

Retains ``mark_resuming`` for compatibility; new resume paths use the atomic
claim. A separate ``revert_stale_resuming`` flips abandoned
``resuming`` rows back to ``pending`` so a crashed worker doesn't
strand the user.

Plus a cleanup method for the Celery beat task that replaces Mongo's
TTL index.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Optional, Sequence

from sqlalchemy import Connection, text

from docsgpt.storage.db.base_repository import looks_like_uuid, row_to_dict
from docsgpt.storage.db.serialization import PGNativeJSONEncoder

PENDING_STATE_TTL_SECONDS = 30 * 60  # 1800 seconds


class PendingToolStateRepository:
    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def save_state(
        self,
        conversation_id: str,
        user_id: str,
        *,
        messages: list,
        pending_tool_calls: list,
        tools_dict: dict,
        tool_schemas: list,
        agent_config: dict,
        client_tools: list | None = None,
        ttl_seconds: int = PENDING_STATE_TTL_SECONDS,
    ) -> dict:
        """Upsert pending tool state.

        Mirrors Mongo's ``replace_one(..., upsert=True)``. The payloads are
        written as ``json``, which keeps their key order: a resumed turn
        replays them to the model, and a re-sorted tools block or tool call
        misses the provider prompt cache.
        """
        result = self._conn.execute(
            text(
                """
                INSERT INTO pending_tool_state
                    (conversation_id, user_id, messages, pending_tool_calls,
                     tools_dict, tool_schemas, agent_config, client_tools,
                     created_at, expires_at)
                VALUES
                    (CAST(:conv_id AS uuid), :user_id,
                     CAST(:messages AS json), CAST(:pending AS json),
                     CAST(:tools_dict AS json), CAST(:schemas AS json),
                     CAST(:agent_config AS json), CAST(:client_tools AS json),
                     statement_timestamp(), statement_timestamp() + make_interval(secs => :ttl))
                ON CONFLICT (conversation_id, user_id) DO UPDATE SET
                    messages = EXCLUDED.messages,
                    pending_tool_calls = EXCLUDED.pending_tool_calls,
                    tools_dict = EXCLUDED.tools_dict,
                    tool_schemas = EXCLUDED.tool_schemas,
                    agent_config = EXCLUDED.agent_config,
                    client_tools = EXCLUDED.client_tools,
                    created_at = EXCLUDED.created_at,
                    expires_at = EXCLUDED.expires_at,
                    status = 'pending',
                    resumed_at = NULL
                RETURNING *
                """
            ),
            {
                "conv_id": conversation_id,
                "user_id": user_id,
                "messages": json.dumps(messages, cls=PGNativeJSONEncoder),
                "pending": json.dumps(pending_tool_calls, cls=PGNativeJSONEncoder),
                "tools_dict": json.dumps(tools_dict, cls=PGNativeJSONEncoder),
                "schemas": json.dumps(tool_schemas, cls=PGNativeJSONEncoder),
                "agent_config": json.dumps(agent_config, cls=PGNativeJSONEncoder),
                "client_tools": (
                    json.dumps(client_tools, cls=PGNativeJSONEncoder)
                    if client_tools is not None else None
                ),
                "ttl": ttl_seconds,
            },
        )
        return row_to_dict(result.fetchone())

    def load_state(self, conversation_id: str, user_id: str) -> Optional[dict]:
        """Load live pending state without exposing expired/resuming rows."""
        result = self._conn.execute(
            text(
                "SELECT * FROM pending_tool_state "
                "WHERE conversation_id = CAST(:conv_id AS uuid) "
                "AND user_id = :user_id "
                "AND status = 'pending' "
                "AND expires_at > clock_timestamp()"
            ),
            {"conv_id": conversation_id, "user_id": user_id},
        )
        row = result.fetchone()
        return row_to_dict(row) if row is not None else None

    def message_pause(self, conversation_id: str, user_id: str, message_id: str) -> Optional[dict]:
        """Read the owner's pause for this message, even between the deadline and cleanup.

        This is a display snapshot only. Claiming it always checks the clock
        again, and a later round or another message cannot borrow its cards.
        """
        row = self._conn.execute(
            text("""
                SELECT user_id, status, agent_config, pending_tool_calls, expires_at, resumed_at,
                       expires_at <= clock_timestamp() AS expired
                FROM pending_tool_state
                WHERE conversation_id = CAST(:conv_id AS uuid) AND user_id = :user_id
                  AND agent_config->>'reserved_message_id' = :message_id
            """),
            {"conv_id": conversation_id, "user_id": user_id, "message_id": message_id},
        ).fetchone()
        return row_to_dict(row) if row is not None else None

    def load_state_any(self, conversation_id: str, user_id: str) -> Optional[dict]:
        """Load state regardless of lifecycle for conflict classification."""
        result = self._conn.execute(
            text(
                "SELECT * FROM pending_tool_state "
                "WHERE conversation_id = CAST(:conv_id AS uuid) "
                "AND user_id = :user_id"
            ),
            {"conv_id": conversation_id, "user_id": user_id},
        )
        row = result.fetchone()
        return row_to_dict(row) if row is not None else None

    def claim_state(
        self, conversation_id: str, user_id: str, call_ids: Optional[Sequence[str]] = None,
        *, expires_at: Optional[datetime] = None,
    ) -> Optional[dict]:
        """Atomically claim one live pending continuation and return it.

        A retry reuses the failed stream's message. Restore it before the
        first heartbeat, which can run before the decision is accepted.

        Args:
            conversation_id: The conversation.
            user_id: The owner of the state.
            call_ids: When given, claim only a pause that waits on every one
                of these calls, so a decision meant for an earlier pause can
                never take (and resolve) the one waiting now.
            expires_at: Match this round even when the provider reused call IDs.

        Returns:
            The claimed row, or None.
        """
        call_filter = ""
        params: dict = {"conv_id": conversation_id, "user_id": user_id}
        if call_ids is not None:
            call_filter = """
                  AND NOT EXISTS (
                      SELECT 1
                      FROM unnest(CAST(:call_ids AS text[])) AS wanted(call_id)
                      WHERE NOT EXISTS (
                          SELECT 1
                          FROM json_array_elements(pending_tool_calls) AS waiting
                          WHERE waiting->>'call_id' = wanted.call_id
                      )
                  )"""
            params["call_ids"] = [str(call_id) for call_id in call_ids]
        if expires_at is not None:
            call_filter += " AND expires_at = :expires_at"
            params["expires_at"] = expires_at
        result = self._conn.execute(
            text(
                f"""
                UPDATE pending_tool_state
                SET status = 'resuming', resumed_at = clock_timestamp()
                WHERE conversation_id = CAST(:conv_id AS uuid)
                  AND user_id = :user_id
                  AND status = 'pending'
                  AND expires_at > clock_timestamp(){call_filter}
                RETURNING *
                """
            ),
            params,
        )
        row = result.fetchone()
        if row is None:
            return None
        claimed = row_to_dict(row)
        message_id = claimed["agent_config"].get("reserved_message_id")
        if looks_like_uuid(message_id):
            # Hold the pause lock through the message update, as retirement
            # does. A separate statement sees a failure committed while the
            # claim waited on that lock.
            self._conn.execute(
                text("""
                    UPDATE conversation_messages
                    SET status = 'streaming',
                        message_metadata = message_metadata
                            - 'resume_retryable' - 'error' - 'error_code' - 'error_params'
                    WHERE id = CAST(:mid AS uuid) AND conversation_id = CAST(:conv AS uuid)
                      AND user_id = :user AND status = 'failed'
                      AND message_metadata->'resume_retryable' = 'true'::jsonb
                """),
                {"mid": message_id, "conv": conversation_id, "user": user_id},
            )
        return claimed

    def delete_state(
        self, conversation_id: str, user_id: str, message_id: Optional[str] = None,
    ) -> bool:
        """Delete the conversation's pause state.

        The row is keyed per conversation, so a later turn that paused while
        an earlier one was resuming owns it now. ``message_id`` limits the
        delete to the pause of that message (its ``reserved_message_id``).

        Args:
            conversation_id: The conversation.
            user_id: The owner of the state.
            message_id: Delete only the pause of this message.

        Returns:
            True if a row was deleted.
        """
        sql = (
            "DELETE FROM pending_tool_state "
            "WHERE conversation_id = CAST(:conv_id AS uuid) "
            "AND user_id = :user_id"
        )
        params = {"conv_id": conversation_id, "user_id": user_id}
        if message_id:
            sql += " AND agent_config->>'reserved_message_id' = :message_id"
            params["message_id"] = str(message_id)
        result = self._conn.execute(text(sql), params)
        return result.rowcount > 0

    def abandon(
        self, conversation_id: str, user_id: str, *, expires_at: datetime | None = None,
    ) -> Optional[dict]:
        """Take a pause nobody answered off the conversation, for a new turn.

        Deletes the row only while it is ``pending``: a decision that already
        claimed it (``resuming``) wins, and the new turn leaves it alone. The
        delete and :meth:`claim_state` lock the same row, so exactly one of
        them gets it. An expired row not yet reaped is taken too.

        Args:
            conversation_id: The conversation the new turn is in.
            user_id: The owner of the state.
            expires_at: Only delete the round with this exact deadline.

        Returns:
            The deleted row with ``expired`` (whether its TTL had run out), or
            None when no pause was waiting.
        """
        result = self._conn.execute(
            text(
                """
                DELETE FROM pending_tool_state
                WHERE conversation_id = CAST(:conv_id AS uuid)
                  AND user_id = :user_id
                  AND status = 'pending'
                  AND (CAST(:deadline AS timestamptz) IS NULL OR expires_at = :deadline)
                RETURNING *, (expires_at <= clock_timestamp()) AS expired
                """
            ),
            {"conv_id": conversation_id, "user_id": user_id, "deadline": expires_at},
        )
        row = result.fetchone()
        return row_to_dict(row) if row is not None else None

    def mark_resuming(self, conversation_id: str, user_id: str) -> bool:
        """Flip a pending row to ``resuming`` and stamp ``resumed_at``."""
        result = self._conn.execute(
            text(
                """
                UPDATE pending_tool_state
                SET status = 'resuming', resumed_at = clock_timestamp()
                WHERE conversation_id = CAST(:conv_id AS uuid)
                  AND user_id = :user_id
                  AND status = 'pending'
                  AND expires_at > clock_timestamp()
                """
            ),
            {"conv_id": conversation_id, "user_id": user_id},
        )
        return result.rowcount > 0

    def accept_decisions(
        self, state_id: str, resumed_at: str, answers: dict, approved: list[str],
        client_results: dict[str, dict[str, str]] | None = None,
    ) -> dict | None:
        """Commit a screened decision before dispatch, only for this exact claim.

        A claimed row can be given back until this point. From here on, a
        failure recovers the outcome and never reopens the calls. Only this
        terminal snapshot is updated, leaving ordered model inputs untouched.

        Returns:
            The recipient and message to notify after commit, or None if the claim was lost.
        """
        accepted = {"answers": answers, "approved": approved}
        if client_results is not None:
            accepted["client_results"] = client_results
        result = self._conn.execute(
            text("""
                UPDATE pending_tool_state
                SET agent_config = jsonb_set(agent_config::jsonb, '{accepted_calls}', CAST(:accepted AS jsonb))::json
                WHERE id = CAST(:id AS uuid) AND status = 'resuming'
                  AND resumed_at = CAST(:claimed AS timestamptz)
                  AND agent_config->'accepted_calls' IS NULL
                RETURNING user_id, conversation_id, agent_config->>'reserved_message_id' AS message_id
            """),
            {"id": state_id, "claimed": resumed_at, "accepted": json.dumps(accepted)},
        )
        row = result.fetchone()
        return row_to_dict(row) if row is not None else None

    def take_accepted(self, state_id: str, resumed_at: str) -> Optional[dict]:
        """Take only the exiting stream's accepted claim for immediate recovery."""
        row = self._conn.execute(
            text("""
                DELETE FROM pending_tool_state
                WHERE id = CAST(:id AS uuid) AND resumed_at = CAST(:resumed AS timestamptz)
                  AND status = 'resuming' AND agent_config->'accepted_calls' IS NOT NULL
                RETURNING conversation_id, user_id, agent_config, pending_tool_calls, resumed_at
            """),
            {"id": state_id, "resumed": resumed_at},
        ).fetchone()
        return row_to_dict(row) if row is not None else None

    def release_claim(
        self,
        conversation_id: str,
        user_id: str,
        claim: tuple[str, str],
    ) -> bool:
        """Return this worker's unaccepted claim to pending at its original deadline.

        Cleanup can revert a claim while the worker is still restoring tools.
        A retry then owns the same row with a different claim timestamp.

        Args:
            conversation_id: The conversation containing the pause.
            user_id: The owner of the pause.
            claim: The row ID and resumed_at returned by claim_state.

        Returns:
            True if this worker still owned the claim and released it.
        """
        result = self._conn.execute(
            text(
                """
                UPDATE pending_tool_state
                SET status = 'pending', resumed_at = NULL
                WHERE conversation_id = CAST(:conv_id AS uuid)
                  AND user_id = :user_id
                  AND id = CAST(:id AS uuid) AND resumed_at = CAST(:resumed_at AS timestamptz)
                  AND status = 'resuming' AND agent_config->'accepted_calls' IS NULL
                """
            ),
            {
                "conv_id": conversation_id,
                "user_id": user_id,
                "id": claim[0],
                "resumed_at": claim[1],
            },
        )
        return result.rowcount > 0

    def holds_claim(self, state_id: str, resumed_at: str, message_id: Optional[str] = None) -> bool:
        """Whether the pause is still resumed by the attempt with this claim, its decision accepted or not.

        Waits for a cleanup or a release that is taking the row right now.

        Args:
            state_id: The claimed row's id.
            resumed_at: The ``resumed_at`` the claim returned.
            message_id: The message the attempt answers, to ask about that message instead: a conversation
                has one row, so a later turn's pause can take it while nobody else has the message.

        Returns:
            False once the pause was returned, claimed again, or finished without that attempt.
        """
        row = self._conn.execute(
            text("""
                SELECT resumed_at = CAST(:resumed AS timestamptz) AND status = 'resuming' AS held,
                       agent_config->>'reserved_message_id' AS message_id
                FROM pending_tool_state WHERE id = CAST(:id AS uuid) FOR UPDATE
            """),
            {"id": state_id, "resumed": resumed_at},
        ).fetchone()
        if row is not None and row.held:
            return True
        if not looks_like_uuid(message_id) or (row is not None and row.message_id == message_id):
            return False
        # The row is a later turn's, or went with it, or with whoever finished this message.
        return self._conn.execute(
            text(
                "SELECT 1 FROM conversation_messages "
                "WHERE id = CAST(:id AS uuid) AND status IN ('pending', 'streaming')"
            ),
            {"id": message_id},
        ).fetchone() is not None

    def revert_stale_resuming(
        self,
        grace_seconds: int = 600,
    ) -> int:
        """Return stale claims to pending without moving the original deadline.

        A claim is stale once it is older than the grace and its stream's
        heartbeat is too, the rule :meth:`lock_for_retirement` applies to an
        accepted decision. A resume that accepts none (a widget, API-key or
        client-tool resume) can stream longer; reverted, an expired pause would
        be retired under it and its answer dropped. A claim with no reserved
        message, or one never stamped, reverts on the claim age alone.

        Args:
            grace_seconds: How old the claim and the heartbeat must both be.

        Returns:
            How many claims were returned to pending.
        """
        result = self._conn.execute(
            text(
                """
                UPDATE pending_tool_state p
                SET status = 'pending', resumed_at = NULL
                WHERE status = 'resuming' AND agent_config->'accepted_calls' IS NULL
                  AND resumed_at
                      < clock_timestamp() - make_interval(secs => :grace)
                  AND NOT EXISTS (
                      SELECT 1 FROM conversation_messages m
                      WHERE m.conversation_id = p.conversation_id
                        AND m.id::text = p.agent_config->>'reserved_message_id'
                        AND (m.message_metadata->>'last_heartbeat_at')::timestamptz
                            > clock_timestamp() - make_interval(secs => :grace)
                  )
                """
            ),
            {"grace": grace_seconds},
        )
        return result.rowcount

    def lock_for_retirement(self, grace_seconds: int = 600) -> list[dict]:
        """Lock expired pauses and interrupted decisions for the cleanup task.

        A worker with an accepted decision may keep executing past the
        deadline. Only recover its result after both the claim and stream
        heartbeat are stale. The caller must retire the message and delete
        its state in the same transaction.
        """
        rows = self._conn.execute(
            text("""
                SELECT conversation_id, user_id, agent_config, pending_tool_calls, status, resumed_at
                FROM pending_tool_state p
                WHERE (status = 'pending' AND expires_at <= clock_timestamp())
                   OR (status = 'resuming' AND agent_config->'accepted_calls' IS NOT NULL
                       AND resumed_at < clock_timestamp() - make_interval(secs => :grace)
                       AND NOT EXISTS (
                           SELECT 1 FROM conversation_messages m
                           WHERE m.conversation_id = p.conversation_id
                             AND m.id::text = p.agent_config->>'reserved_message_id'
                             AND (m.message_metadata->>'last_heartbeat_at')::timestamptz
                                 > clock_timestamp() - make_interval(secs => :grace)
                       ))
                FOR UPDATE SKIP LOCKED
            """),
            {"grace": grace_seconds},
        )
        return [row_to_dict(row) for row in rows]

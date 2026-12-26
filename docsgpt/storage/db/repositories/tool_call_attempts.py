"""Repository for ``tool_call_attempts``; executor's proposed/executed/failed writes."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import Connection, text

from docsgpt.storage.db.serialization import PGNativeJSONEncoder
from docsgpt.utils import strip_null_bytes

#: ``decided_by_kind`` of a decision a person made; ``decided_by`` holds their user id.
DECIDED_BY_USER = "user"

#: ``decided_by_kind`` of a decision a request carrying the agent's key made; ``decided_by`` is NULL.
DECIDED_BY_API_KEY = "api_key"


def _dump_jsonb(value: Any) -> str:
    """Serialize for a jsonb CAST, stripping NULs Postgres would reject."""
    return json.dumps(strip_null_bytes(value), cls=PGNativeJSONEncoder)


def _result_payload(
    result: Any, artifact_id: Optional[str], app_result: Optional[dict], result_error: bool,
) -> dict:
    """The ``result`` JSONB of an executed row."""
    payload: dict = {"result": result}
    if result_error:
        payload["is_error"] = True
    if artifact_id:
        payload["artifact_id"] = artifact_id
    if app_result is not None:
        payload["app_result"] = app_result
    return payload


class ToolCallAttemptsRepository:
    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def record_proposed(
        self,
        call_id: str,
        tool_name: str,
        action_name: str,
        arguments: Any,
        *,
        tool_id: Optional[str] = None,
        message_id: Optional[str] = None,
        user_id: Optional[str] = None,
        agent_id: Optional[str] = None,
    ) -> bool:
        """Insert a ``proposed`` row before the tool executes.

        Returns True if a new row was created. ``ON CONFLICT DO NOTHING``
        guards against the LLM emitting a duplicate ``call_id``: the
        existing row stays put rather than a re-insert raising
        ``IntegrityError``.

        ``message_id`` / ``user_id`` / ``agent_id`` attribute the attempt
        from the start — headless runs and parse-failure rows never reach
        ``mark_executed``, and headless runs have no message at all.
        """
        result = self._conn.execute(
            text(
                """
                INSERT INTO tool_call_attempts
                    (call_id, tool_id, tool_name, action_name, arguments,
                     message_id, user_id, agent_id, status)
                VALUES
                    (:call_id, CAST(:tool_id AS uuid), :tool_name,
                     :action_name, CAST(:arguments AS jsonb),
                     CAST(:message_id AS uuid), :user_id,
                     CAST(:agent_id AS uuid), 'proposed')
                ON CONFLICT (call_id) DO NOTHING
                """
            ),
            {
                "call_id": call_id,
                "tool_id": tool_id,
                "tool_name": tool_name,
                "action_name": action_name,
                "arguments": _dump_jsonb(arguments if arguments is not None else {}),
                "message_id": message_id,
                "user_id": user_id,
                "agent_id": agent_id,
            },
        )
        return result.rowcount > 0

    def upsert_executed(
        self,
        call_id: str,
        tool_name: str,
        action_name: str,
        arguments: Any,
        result: Any,
        *,
        tool_id: Optional[str] = None,
        message_id: Optional[str] = None,
        artifact_id: Optional[str] = None,
        user_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        app_result: Optional[dict] = None,
        result_error: bool = False,
    ) -> None:
        """Insert OR upgrade a row to ``executed`` — or ``confirmed`` when
        there is no ``message_id``, as in ``mark_executed``.

        Used as a fallback when ``record_proposed`` failed (DB outage)
        and the tool ran anyway — preserves the journal so the
        reconciler can still see the attempt. ``user_id`` / ``agent_id``
        attribute the synthesized row so it stays visible to per-user /
        per-agent analytics.

        The ``ON CONFLICT`` upgrade is guarded to a still-``proposed`` row
        owned by the same ``user_id``: ``call_id`` is the table-wide PK
        and LLMs reuse ids, so without it a colliding write could upgrade
        another request's (possibly another tenant's) row.
        """
        result_payload = _result_payload(result, artifact_id, app_result, result_error)
        status = "executed" if message_id is not None else "confirmed"
        self._conn.execute(
            text(
                """
                INSERT INTO tool_call_attempts
                    (call_id, tool_id, tool_name, action_name, arguments,
                     result, message_id, user_id, agent_id, status)
                VALUES
                    (:call_id, CAST(:tool_id AS uuid), :tool_name,
                     :action_name, CAST(:arguments AS jsonb),
                     CAST(:result AS jsonb), CAST(:message_id AS uuid),
                     :user_id, CAST(:agent_id AS uuid), :status)
                ON CONFLICT (call_id) DO UPDATE
                   SET status     = :status,
                       result     = EXCLUDED.result,
                       message_id = COALESCE(EXCLUDED.message_id, tool_call_attempts.message_id)
                 WHERE tool_call_attempts.status = 'proposed'
                   AND tool_call_attempts.user_id IS NOT DISTINCT FROM EXCLUDED.user_id
                """
            ),
            {
                "call_id": call_id,
                "tool_id": tool_id,
                "tool_name": tool_name,
                "action_name": action_name,
                "arguments": _dump_jsonb(arguments if arguments is not None else {}),
                "result": _dump_jsonb(result_payload),
                "message_id": message_id,
                "user_id": user_id,
                "agent_id": agent_id,
                "status": status,
            },
        )

    def mark_executed(
        self,
        call_id: str,
        result: Any,
        *,
        message_id: Optional[str] = None,
        artifact_id: Optional[str] = None,
        user_id: Optional[str] = None,
        app_result: Optional[dict] = None,
        result_error: bool = False,
    ) -> bool:
        """Flip ``proposed`` → ``executed``, or straight to ``confirmed``
        when there is no ``message_id`` (a ``save_conversation=False``
        request reserves no message, so no finalize will confirm it).

        ``artifact_id`` (when present) is stored alongside ``result`` in
        the JSONB as audit data — the reconciler reads it for diagnostic
        alerts when escalating stuck rows to ``failed``. ``app_result``
        (an MCP App view's result) goes there too, for ``get_app_result``.

        Guarded to a still-``proposed`` row (and, when ``user_id`` is
        given, to one owned by that user): ``call_id`` is the table-wide
        PK and LLMs reuse ids, so an unguarded update could flip another
        request's already-terminal — or another tenant's — row.
        """
        result_payload = _result_payload(result, artifact_id, app_result, result_error)
        status = "executed" if message_id is not None else "confirmed"
        sql = (
            "UPDATE tool_call_attempts SET "
            "status = :status, result = CAST(:result AS jsonb)"
        )
        params: dict[str, Any] = {
            "call_id": call_id,
            "status": status,
            "result": _dump_jsonb(result_payload),
        }
        if message_id is not None:
            sql += ", message_id = CAST(:message_id AS uuid)"
            params["message_id"] = message_id
        sql += " WHERE call_id = :call_id AND status = 'proposed'"
        if user_id is not None:
            sql += " AND user_id IS NOT DISTINCT FROM :user_id"
            params["user_id"] = user_id
        result_proxy = self._conn.execute(text(sql), params)
        return result_proxy.rowcount > 0

    def stamp_decision(
        self,
        call_id: str,
        decision: str,
        *,
        decided_by: Optional[str],
        decided_by_kind: str,
        decided_at: datetime,
        user_id: Optional[str] = None,
    ) -> bool:
        """Record who decided the approval of a call the executor journaled, and when.

        Guarded to a row with no decision yet (and, when ``user_id`` is
        given, to one owned by that user), so a reused ``call_id`` never
        rewrites another call's decision.

        Args:
            call_id: The row's journal key.
            decision: ``approved`` or ``denied``.
            decided_by: The person's user id; None when an API key decided.
            decided_by_kind: :data:`DECIDED_BY_USER` or :data:`DECIDED_BY_API_KEY`.
            decided_at: When the decision was made.
            user_id: The row's owner, when known.

        Returns:
            True when a row was stamped.
        """
        sql = (
            "UPDATE tool_call_attempts SET decision = :decision, decided_by = :decided_by, "
            "decided_by_kind = :kind, decided_at = :decided_at, updated_at = now() "
            "WHERE call_id = :call_id AND decided_at IS NULL"
        )
        params: dict[str, Any] = {
            "call_id": call_id,
            "decision": decision,
            "decided_by": decided_by,
            "kind": decided_by_kind,
            "decided_at": decided_at,
        }
        if user_id is not None:
            sql += " AND user_id IS NOT DISTINCT FROM :user_id"
            params["user_id"] = user_id
        return self._conn.execute(text(sql), params).rowcount > 0

    def record_denied(
        self,
        call_id: str,
        tool_name: str,
        action_name: str,
        arguments: Any,
        error: str,
        *,
        decided_by: Optional[str],
        decided_by_kind: str,
        decided_at: datetime,
        tool_id: Optional[str] = None,
        message_id: Optional[str] = None,
        user_id: Optional[str] = None,
        agent_id: Optional[str] = None,
    ) -> bool:
        """Journal a call its approval denied: it never ran, so it is ``failed`` with the denial as its error.

        ``ON CONFLICT DO NOTHING`` leaves a row already under the key alone
        (an id the model reused), as :meth:`record_proposed` does.

        Args:
            call_id: The journal key.
            tool_name: The tool's name.
            action_name: The action's name.
            arguments: The arguments the model sent.
            error: What the model was told instead of a result.
            decided_by: The person's user id; None when an API key decided.
            decided_by_kind: :data:`DECIDED_BY_USER` or :data:`DECIDED_BY_API_KEY`.
            decided_at: When the decision was made.
            tool_id: The tool row's id (a UUID), when known.
            message_id: The turn's message, when it may be referenced.
            user_id: The turn's owner.
            agent_id: The turn's agent (a UUID), when known.

        Returns:
            True when the row was written.
        """
        result = self._conn.execute(
            text(
                """
                INSERT INTO tool_call_attempts
                    (call_id, tool_id, tool_name, action_name, arguments, error,
                     message_id, user_id, agent_id, status,
                     decision, decided_by, decided_by_kind, decided_at)
                VALUES
                    (:call_id, CAST(:tool_id AS uuid), :tool_name, :action_name,
                     CAST(:arguments AS jsonb), :error, CAST(:message_id AS uuid),
                     :user_id, CAST(:agent_id AS uuid), 'failed',
                     'denied', :decided_by, :kind, :decided_at)
                ON CONFLICT (call_id) DO NOTHING
                """
            ),
            {
                "call_id": call_id,
                "tool_id": tool_id,
                "tool_name": tool_name,
                "action_name": action_name,
                "arguments": _dump_jsonb(arguments if arguments is not None else {}),
                "error": strip_null_bytes(error),
                "message_id": message_id,
                "user_id": user_id,
                "agent_id": agent_id,
                "decided_by": decided_by,
                "kind": decided_by_kind,
                "decided_at": decided_at,
            },
        )
        return result.rowcount > 0

    def completed_results(self, message_id: str, user_id: str, resumed_at: str) -> dict[str, tuple[Any, bool]]:
        """Return only this user's executed results for a crashed approval round.

        The executor namespaces each journal key by message. Exclude application
        payloads and credentials when projecting the result back into chat.
        """
        rows = self._conn.execute(
            text("""
                SELECT call_id, result->'result' AS result, result->'is_error' AS is_error FROM tool_call_attempts
                WHERE message_id = CAST(:mid AS uuid) AND user_id = :uid AND status IN ('executed', 'confirmed')
                  AND attempted_at >= CAST(:resumed AS timestamptz)
            """),
            {"mid": message_id, "uid": user_id, "resumed": resumed_at},
        )
        prefix = f"{message_id}:"
        return {
            row.call_id[len(prefix):]: (row.result, bool(row.is_error))
            for row in rows if row.call_id.startswith(prefix)
        }

    def get_app_result(self, message_id: str, call_id: str) -> Optional[dict]:
        """The MCP App view result journaled for a call of a message, or None.

        Args:
            message_id: The message the call belongs to.
            call_id: The call's id as the chat knows it (not the journal key).

        Returns:
            The ``CallToolResult`` the view was handed live.
        """
        row = self._conn.execute(
            text(
                "SELECT result -> 'app_result' AS app_result FROM tool_call_attempts "
                "WHERE call_id = :key AND message_id = CAST(:mid AS uuid)"
            ),
            {"key": f"{message_id}:{call_id}", "mid": message_id},
        ).fetchone()
        value = row._mapping["app_result"] if row is not None else None
        return value if isinstance(value, dict) else None

    def attach_message(self, call_ids: list[str], message_id: str) -> int:
        """Point journal rows written before their turn's message existed at that message.

        A continuation turn journals its calls keyed by the id its message
        will get, with ``message_id`` empty (the foreign key can't name a row
        that doesn't exist yet); once the message is written, they are linked.

        Args:
            call_ids: The rows' journal keys (``<message_id>:<call_id>``).
            message_id: The message, now written.

        Returns:
            Rows linked.
        """
        if not call_ids:
            return 0
        result = self._conn.execute(
            text(
                "UPDATE tool_call_attempts SET message_id = CAST(:mid AS uuid), updated_at = now() "
                "WHERE call_id = ANY(:keys) AND message_id IS NULL"
            ),
            {"mid": message_id, "keys": list(call_ids)},
        )
        return result.rowcount or 0

    def move_to_message(self, call_ids: list[str], from_message_id: str, to_message_id: str) -> int:
        """Re-key a turn's journal rows from the message they were written under to the one that replaced it.

        A resumed run's live message whose save failed is taken out and its
        answer appended under a new id; its calls, already run, are moved to
        that message (``<to>:<call_id>``, ``message_id`` = ``to``), not run again.

        Args:
            call_ids: The calls' ids as the chat knows them (not the journal keys).
            from_message_id: The message they were journaled under.
            to_message_id: The message that now holds the turn (written).

        Returns:
            Rows moved.
        """
        if not call_ids:
            return 0
        result = self._conn.execute(
            text(
                "UPDATE tool_call_attempts SET call_id = :to_mid || ':' || substr(call_id, length(:from_mid) + 2), "
                "message_id = CAST(:to_mid AS uuid), updated_at = now() WHERE call_id = ANY(:keys)"
            ),
            {
                "to_mid": to_message_id,
                "from_mid": from_message_id,
                "keys": [f"{from_message_id}:{call_id}" for call_id in call_ids],
            },
        )
        return result.rowcount or 0

    def mark_failed(
        self, call_id: str, error: str, *, user_id: Optional[str] = None
    ) -> bool:
        """Flip ``proposed`` → ``failed`` with the exception text.

        The status guard matters: ``call_id`` is the table-wide PK and
        LLMs have been observed reusing ids ("call_0"-style). Without it,
        a duplicate id hitting an error path would flip an already
        ``executed``/``confirmed`` row — possibly another request's —
        to ``failed``, and nothing ever repairs that. When ``user_id`` is
        given the update is additionally scoped to that owner, so a
        colliding id from another tenant can't fail this row.
        """
        sql = (
            "UPDATE tool_call_attempts SET status = 'failed', error = :error "
            "WHERE call_id = :call_id AND status = 'proposed'"
        )
        params: dict[str, Any] = {
            "call_id": call_id,
            "error": strip_null_bytes(error),
        }
        if user_id is not None:
            sql += " AND user_id IS NOT DISTINCT FROM :user_id"
            params["user_id"] = user_id
        result = self._conn.execute(text(sql), params)
        return result.rowcount > 0

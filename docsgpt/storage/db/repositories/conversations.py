"""Repository for the ``conversations`` and ``conversation_messages`` tables.

Covers every operation the legacy Mongo code performs on
``conversations_collection``:

- create / get / list / delete conversations
- append message (transactional position allocation)
- update message at index (overwrite + optional truncation)
- set / unset feedback on a message
- rename conversation
- update compression metadata
- shared_with access checks
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from enum import Enum
from typing import Iterable, Optional

from sqlalchemy import Connection, cast, func, text
from sqlalchemy.dialects.postgresql import JSONB, insert as pg_insert

from docsgpt.storage.db.base_repository import like_escape, looks_like_uuid, row_to_dict
from docsgpt.storage.db.models import conversations_table, conversation_messages_table
from docsgpt.storage.db.serialization import PGNativeJSONEncoder

logger = logging.getLogger(__name__)

# A compression summary row an earlier version stored (alias ``m``): marked in
# its metadata, or, written before the marker, the bare label with nothing
# else on the row. Mirrors ``compression.types.is_compression_summary_row``.
_COMPRESSION_SUMMARY_ROW_SQL = (
    "(COALESCE(m.message_metadata->>'compression_summary', '') = 'true' "
    "OR (m.prompt IS NOT DISTINCT FROM '[Context Compression Summary]' "
    "AND COALESCE(m.tool_calls, '[]'::jsonb) = '[]'::jsonb "
    "AND COALESCE(m.message_metadata, '{}'::jsonb) = '{}'::jsonb))"
)


class MessageUpdateOutcome(str, Enum):
    """Discriminated result of ``update_message_by_id``.

    Distinguishes the row-actually-updated case from the row-already-at-
    the-requested-terminal-state case so an abort handler can journal
    ``end`` instead of ``error`` when the normal-path finalize already
    flipped the row to ``complete``.
    """

    UPDATED = "updated"
    ALREADY_COMPLETE = "already_complete"
    ALREADY_FAILED = "already_failed"
    NOT_FOUND = "not_found"
    INVALID = "invalid"


class HeartbeatState(str, Enum):
    """What a liveness heartbeat found when it tried to stamp a row.

    ``TERMINAL`` and ``MISSING`` both mean "not stamped", but they want
    opposite handling: a terminal row may still be reclaimed by a finishing
    stream, whereas a missing one can never be written again.
    """

    STAMPED = "stamped"
    TERMINAL = "terminal"
    MISSING = "missing"


def team_visible_sql(alias: str = "", user_param: str = "user_id") -> str:
    """SQL that holds when a conversation's workspace is still the user's to see.

    A Personal chat (``team_id`` NULL) always passes. A team chat passes for a
    current member or owner of that team, and for the team's own principal (an
    API-key or widget chat runs as it). Someone who left the team stops
    seeing their chats there, and sees them again if re-added.

    Args:
        alias: The ``conversations`` table alias in the query, or "" when unaliased.
        user_param: The name of the bound parameter holding the user id.

    Returns:
        str: A parenthesized boolean SQL expression.
    """
    # Always qualify the column: a bare ``team_id`` inside the
    # ``team_members`` subquery would bind to ``ws_m.team_id`` and turn the
    # check into "member of any team".
    col = f"{alias or 'conversations'}."
    user = f":{user_param}"
    return (
        f"({col}team_id IS NULL"
        f" OR {user} = '__team__' || {col}team_id::text"
        f" OR EXISTS (SELECT 1 FROM teams ws_t WHERE ws_t.id = {col}team_id AND ws_t.owner_id = {user})"
        f" OR EXISTS (SELECT 1 FROM team_members ws_m WHERE ws_m.team_id = {col}team_id AND ws_m.user_id = {user}))"
    )


def conversation_workspace(row: Optional[dict]) -> dict:
    """The ``workspace`` field of a conversation payload: ``{kind, team_id}``.

    Args:
        row: A ``conversations`` row.

    Returns:
        dict: ``{"kind": "team", "team_id": ...}`` for a team chat, else Personal.
    """
    team_id = (row or {}).get("team_id")
    if team_id:
        return {"kind": "team", "team_id": str(team_id)}
    return {"kind": "personal", "team_id": None}


def _message_row_to_dict(row) -> dict:
    """Like ``row_to_dict`` but renames the DB column ``message_metadata``
    back to the public API key ``metadata`` so callers keep the Mongo-era
    shape. See migration 0001_initial for the column rename rationale."""
    out = row_to_dict(row)
    if "message_metadata" in out:
        out["metadata"] = out.pop("message_metadata")
    return out


class ConversationsRepository:
    def __init__(self, conn: Connection) -> None:
        self._conn = conn
        self.retired_message_ids: list[str] = []

    # ------------------------------------------------------------------
    # Reference translation helpers
    # ------------------------------------------------------------------
    #
    # During the Mongo→Postgres dual-write window, callers routinely
    # hand us Mongo ObjectId strings (24-char hex) for fields that are
    # UUID FKs in Postgres (``agent_id``, ``attachments`` entries, ...).
    # Casting those straight to ``uuid`` raises and the outer dual-write
    # shim swallows the exception, so the write silently drops. These
    # helpers translate via the ``legacy_mongo_id`` columns we added
    # precisely for this purpose.

    def _resolve_agent_ref(self, agent_id_raw: str | None) -> str | None:
        """Translate ``agent_id_raw`` to a Postgres UUID string.

        - ``None``/empty → ``None`` (no agent).
        - Already-UUID-shaped → returned as-is.
        - Otherwise treated as a Mongo ObjectId and looked up via
          ``agents.legacy_mongo_id``. Returns ``None`` if no PG row
          exists yet (e.g. the agent was created before the backfill
          ran).
        """
        if not agent_id_raw:
            return None
        value = str(agent_id_raw)
        if looks_like_uuid(value):
            return value
        result = self._conn.execute(
            text("SELECT id FROM agents WHERE legacy_mongo_id = :lid LIMIT 1"),
            {"lid": value},
        )
        row = result.fetchone()
        return str(row[0]) if row is not None else None

    def _resolve_attachment_refs(
        self, ids: list[str] | None,
    ) -> list[str]:
        """Translate a list of attachment ids to canonical PG
        ``attachments.id`` UUIDs.

        Inputs may be:

        - A Mongo ObjectId string (24-hex), legacy dual-write era —
          must be looked up via ``attachments.legacy_mongo_id``.
        - A UUID string that is a real ``attachments.id`` PK.
        - A UUID string that is *only* present as
          ``attachments.legacy_mongo_id`` — this is the post-cutover
          shape: ``/store_attachment`` mints a UUID, hands it to the
          worker, and the worker stashes it in ``legacy_mongo_id``
          while the row gets a freshly-generated PK. Trusting the
          input UUID as a PK here orphans the array entry: the column
          is ``uuid[]`` (no FK), so PG accepts the bad value and all
          downstream reads via ``AttachmentsRepository.get_any`` miss.

        Resolution therefore tries ``legacy_mongo_id`` first for every
        id (UUID-shaped or not), then falls back to the direct PK
        match. Unknown ids are dropped — they'd have failed the
        ``uuid[]`` cast otherwise and the whole row would have vanished
        via dual-write's exception swallow.
        """
        if not ids:
            return []
        # Defer to AttachmentsRepository for the batched lookup so the
        # legacy-first semantics live in one place.
        from docsgpt.storage.db.repositories.attachments import (
            AttachmentsRepository,
        )

        clean: list[str] = [str(raw) for raw in ids if raw is not None]
        if not clean:
            return []
        repo = AttachmentsRepository(self._conn)
        mapping = repo.resolve_ids(clean)
        out: list[str] = []
        for value in clean:
            mapped = mapping.get(value)
            if mapped is not None:
                out.append(mapped)
        return out

    # ------------------------------------------------------------------
    # Conversation CRUD
    # ------------------------------------------------------------------

    def create(
        self,
        user_id: str,
        name: str | None = None,
        *,
        agent_id: str | None = None,
        api_key: str | None = None,
        is_shared_usage: bool = False,
        shared_token: str | None = None,
        visibility: str = "listed",
        legacy_mongo_id: str | None = None,
        passthrough: dict | None = None,
        team_id: str | None = None,
    ) -> dict:
        """Create a new conversation.

        ``legacy_mongo_id`` is used by the dual-write shim so that a
        Postgres row inserted *after* a successful Mongo insert carries
        the Mongo ``_id`` as a lookup key. Subsequent appends/updates
        can then resolve the PG row by that id via
        :meth:`get_by_legacy_id`.

        ``team_id`` is the team workspace the chat lives in (None for
        Personal). It is set here and never changes afterwards.
        """
        values: dict = {
            "user_id": user_id,
            "name": name,
            "visibility": visibility,
        }
        # ``agent_id`` may arrive as a Mongo ObjectId during the dual-write
        # window; resolve to a UUID (or drop silently if not yet backfilled).
        resolved_agent_id = self._resolve_agent_ref(agent_id)
        if resolved_agent_id:
            values["agent_id"] = resolved_agent_id
        if api_key:
            values["api_key"] = api_key
        if is_shared_usage:
            values["is_shared_usage"] = True
        if shared_token:
            values["shared_token"] = shared_token
        if legacy_mongo_id:
            values["legacy_mongo_id"] = legacy_mongo_id
        if passthrough:
            values["passthrough"] = passthrough
        if team_id:
            values["team_id"] = str(team_id)

        stmt = pg_insert(conversations_table).values(**values).returning(conversations_table)
        result = self._conn.execute(stmt)
        return row_to_dict(result.fetchone())

    def get_by_legacy_id(
        self, legacy_mongo_id: str, user_id: str | None = None,
    ) -> Optional[dict]:
        """Look up a conversation by the original Mongo ObjectId string.

        Used by the dual-write helpers to translate a Mongo ``_id`` into
        the Postgres UUID for follow-up writes. When ``user_id`` is
        provided, the lookup is scoped to rows owned by that user so
        callers can't accidentally resolve another user's conversation.
        """
        legacy_mongo_id = str(legacy_mongo_id) if legacy_mongo_id is not None else None
        if user_id is not None:
            result = self._conn.execute(
                text(
                    "SELECT * FROM conversations "
                    "WHERE legacy_mongo_id = :legacy_id AND user_id = :user_id "
                    f"AND {team_visible_sql()}"
                ),
                {"legacy_id": legacy_mongo_id, "user_id": user_id},
            )
        else:
            result = self._conn.execute(
                text(
                    "SELECT * FROM conversations WHERE legacy_mongo_id = :legacy_id"
                ),
                {"legacy_id": legacy_mongo_id},
            )
        row = result.fetchone()
        return row_to_dict(row) if row is not None else None

    def get(self, conversation_id: str, user_id: str) -> Optional[dict]:
        """Fetch a conversation the user owns or has shared access to.

        A team chat also needs the user's current membership in its team
        (:func:`team_visible_sql`): an ex-member gets None.
        """
        result = self._conn.execute(
            text(
                "SELECT * FROM conversations "
                "WHERE id = CAST(:id AS uuid) "
                "AND (user_id = :user_id OR :user_id = ANY(shared_with)) "
                f"AND {team_visible_sql()}"
            ),
            {"id": conversation_id, "user_id": user_id},
        )
        row = result.fetchone()
        return row_to_dict(row) if row is not None else None

    def get_any(self, conversation_id: str, user_id: str) -> Optional[dict]:
        """Resolve a conversation by either PG UUID or legacy Mongo ObjectId string.

        Returns a conversation the user owns or has shared access to.
        """
        if looks_like_uuid(conversation_id):
            row = self.get(conversation_id, user_id)
            if row is not None:
                return row
        return self.get_by_legacy_id(conversation_id, user_id)

    def get_owned(self, conversation_id: str, user_id: str) -> Optional[dict]:
        """Fetch a conversation owned by the user (no shared access), while its workspace is still theirs."""
        result = self._conn.execute(
            text(
                "SELECT * FROM conversations "
                "WHERE id = CAST(:id AS uuid) AND user_id = :user_id "
                f"AND {team_visible_sql()}"
            ),
            {"id": conversation_id, "user_id": user_id},
        )
        row = result.fetchone()
        return row_to_dict(row) if row is not None else None

    def team_id_of(self, conversation_id: str) -> Optional[str]:
        """The team workspace a conversation lives in, whoever asks.

        Args:
            conversation_id: The conversation's UUID.

        Returns:
            Optional[str]: The team id; None for a Personal chat, a missing row or a non-UUID id.
        """
        if not conversation_id or not looks_like_uuid(str(conversation_id)):
            return None
        team_id = self._conn.execute(
            text("SELECT team_id FROM conversations WHERE id = CAST(:id AS uuid)"),
            {"id": str(conversation_id)},
        ).scalar()
        return str(team_id) if team_id else None

    _AGENT_CHATS_WHERE = (
        "agent_id = ANY(CAST(:agents AS uuid[])) AND team_id IS NOT DISTINCT FROM CAST(:from_team AS uuid) "
        "AND user_id = ANY(:users)"
    )

    def count_agent_chats(self, agent_ids: list[str], *, team_id: Optional[str], user_ids: list[str]) -> int:
        """How many of these people's chats with these agents live in one workspace.

        Args:
            agent_ids: Agent UUIDs.
            team_id: The workspace (None for Personal).
            user_ids: The chats' owners to count.

        Returns:
            int: The number of conversations.
        """
        if not agent_ids or not user_ids:
            return 0
        return int(self._conn.execute(
            text(f"SELECT count(*) FROM conversations WHERE {self._AGENT_CHATS_WHERE}"),
            {"agents": list(agent_ids), "from_team": team_id, "users": list(user_ids)},
        ).scalar() or 0)

    def move_agent_chats(
        self, agent_ids: list[str], *, from_team_id: Optional[str], to_team_id: Optional[str], user_ids: list[str]
    ) -> int:
        """Move these people's chats with these agents to another workspace (an agent moved there).

        This is the one change of ``team_id`` after creation.

        Args:
            agent_ids: The moved agents.
            from_team_id: The workspace the chats are in now (None for Personal).
            to_team_id: The workspace they go to (None for Personal).
            user_ids: Whose chats move: the people who can reach the agent where it went.

        Returns:
            int: The number of conversations moved.
        """
        if not agent_ids or not user_ids:
            return 0
        return self._conn.execute(
            text(
                f"UPDATE conversations SET team_id = CAST(:to_team AS uuid) WHERE {self._AGENT_CHATS_WHERE}"
            ),
            {"agents": list(agent_ids), "from_team": from_team_id, "to_team": to_team_id, "users": list(user_ids)},
        ).rowcount

    def list_for_user(
        self,
        user_id: str,
        limit: int = 30,
        *,
        before: Optional[datetime] = None,
        before_id: Optional[str] = None,
        team_id: Optional[str] = None,
    ) -> list[dict]:
        """List a user's sidebar conversations in one workspace, most recent first.

        Only ``visibility = 'listed'`` rows surface; agent/API/OpenAI-compat
        traffic persists as ``'hidden'`` and is excluded. Rows are ordered
        ``date DESC, id DESC`` so the order is total and a keyset cursor
        never skips or repeats rows that share a timestamp.

        Args:
            user_id: Owner of the conversations.
            limit: Maximum number of rows to return.
            before: Keyset cursor ``date``; only applied together with
                ``before_id``.
            before_id: Keyset cursor ``id`` (a UUID string). With ``before``,
                only rows where ``(date, id) < (before, before_id)`` are
                returned.
            team_id: The team workspace to list; None lists Personal chats.
                A team's chats list only while the user is still in it.

        Returns:
            The matching conversation rows as dicts.
        """
        params: dict = {"user_id": user_id, "limit": limit, "team_id": str(team_id) if team_id else None}
        cursor_sql = ""
        if before is not None and before_id is not None and looks_like_uuid(before_id):
            cursor_sql = "AND (date, id) < (:before, CAST(:before_id AS uuid)) "
            params["before"] = before
            params["before_id"] = before_id
        result = self._conn.execute(
            text(
                "SELECT * FROM conversations "
                "WHERE user_id = :user_id "
                "AND visibility = 'listed' "
                "AND team_id IS NOT DISTINCT FROM CAST(:team_id AS uuid) "
                f"AND {team_visible_sql()} "
                f"{cursor_sql}"
                "ORDER BY date DESC, id DESC LIMIT :limit"
            ),
            params,
        )
        return [row_to_dict(r) for r in result.fetchall()]

    def search_for_user(
        self, user_id: str, query: str, limit: int = 30, *, team_id: Optional[str] = None,
    ) -> list[dict]:
        """Search a user's conversations in one workspace by name or message content.

        Same visibility and workspace filter as :meth:`list_for_user`.
        Matches against
        ``conversations.name`` or any of the conversation's messages'
        ``prompt`` / ``response`` columns (case-insensitive substring).

        Each returned row includes ``match_field`` (one of ``name``,
        ``prompt``, ``response``) and ``match_text`` (the full text of the
        first matching field, ``name`` taking precedence over messages,
        ``prompt`` over ``response``) so callers can render a snippet.
        """
        if not query:
            return []
        result = self._conn.execute(
            text(
                "SELECT c.*, mt.match_field, mt.match_text "
                "FROM conversations c "
                "JOIN LATERAL ( "
                "  SELECT field AS match_field, txt AS match_text "
                "  FROM ( "
                "    SELECT 'name'::text AS field, c.name AS txt, 0 AS prio "
                "    WHERE c.name ILIKE :pattern ESCAPE '\\' "
                "    UNION ALL "
                "    SELECT 'prompt'::text, m.prompt, 1 "
                "    FROM conversation_messages m "
                "    WHERE m.conversation_id = c.id "
                "      AND m.prompt ILIKE :pattern ESCAPE '\\' "
                f"      AND NOT {_COMPRESSION_SUMMARY_ROW_SQL} "
                "    UNION ALL "
                "    SELECT 'response'::text, m.response, 2 "
                "    FROM conversation_messages m "
                "    WHERE m.conversation_id = c.id "
                "      AND m.response ILIKE :pattern ESCAPE '\\' "
                f"      AND NOT {_COMPRESSION_SUMMARY_ROW_SQL} "
                "  ) s "
                "  ORDER BY prio "
                "  LIMIT 1 "
                ") mt ON TRUE "
                "WHERE c.user_id = :user_id "
                "AND c.visibility = 'listed' "
                "AND c.team_id IS NOT DISTINCT FROM CAST(:team_id AS uuid) "
                f"AND {team_visible_sql('c')} "
                "ORDER BY c.date DESC LIMIT :limit"
            ),
            {
                "user_id": user_id,
                "pattern": f"%{like_escape(query)}%",
                "limit": limit,
                "team_id": str(team_id) if team_id else None,
            },
        )
        return [row_to_dict(r) for r in result.fetchall()]

    def rename(self, conversation_id: str, user_id: str, name: str) -> bool:
        # Shape-gate so a non-UUID id (legacy Mongo ObjectId still floating
        # around in client-side state during the cutover) never reaches the
        # ``CAST(:id AS uuid)`` — that cast raises on the server and poisons
        # the enclosing transaction, making every subsequent query on the
        # same connection fail.
        if not looks_like_uuid(conversation_id):
            return False
        result = self._conn.execute(
            text(
                "UPDATE conversations SET name = :name, updated_at = now() "
                f"WHERE id = CAST(:id AS uuid) AND user_id = :user_id AND {team_visible_sql()}"
            ),
            {"id": conversation_id, "user_id": user_id, "name": name},
        )
        return result.rowcount > 0

    def add_shared_user(self, conversation_id: str, user_to_add: str) -> bool:
        """Idempotently append ``user_to_add`` to ``shared_with``.

        Accepts either a PG UUID or a legacy Mongo ObjectId as the
        conversation id. Mirrors Mongo ``$addToSet`` semantics via the
        ``NOT (:user = ANY(shared_with))`` guard.
        """
        if not user_to_add:
            return False
        if looks_like_uuid(conversation_id):
            sql = (
                "UPDATE conversations "
                "SET shared_with = array_append(shared_with, :user), "
                "    updated_at = now() "
                "WHERE id = CAST(:id AS uuid) "
                "AND NOT (:user = ANY(shared_with))"
            )
        else:
            sql = (
                "UPDATE conversations "
                "SET shared_with = array_append(shared_with, :user), "
                "    updated_at = now() "
                "WHERE legacy_mongo_id = :id "
                "AND NOT (:user = ANY(shared_with))"
            )
        result = self._conn.execute(
            text(sql), {"id": conversation_id, "user": user_to_add},
        )
        return result.rowcount > 0

    def remove_shared_user(self, conversation_id: str, user_to_remove: str) -> bool:
        """Remove ``user_to_remove`` from ``shared_with``. Mirror of Mongo ``$pull``."""
        if not user_to_remove:
            return False
        if looks_like_uuid(conversation_id):
            sql = (
                "UPDATE conversations "
                "SET shared_with = array_remove(shared_with, :user), "
                "    updated_at = now() "
                "WHERE id = CAST(:id AS uuid) "
                "AND :user = ANY(shared_with)"
            )
        else:
            sql = (
                "UPDATE conversations "
                "SET shared_with = array_remove(shared_with, :user), "
                "    updated_at = now() "
                "WHERE legacy_mongo_id = :id "
                "AND :user = ANY(shared_with)"
            )
        result = self._conn.execute(
            text(sql), {"id": conversation_id, "user": user_to_remove},
        )
        return result.rowcount > 0

    def set_shared_token(self, conversation_id: str, user_id: str, token: str) -> bool:
        # Shape-gate: see ``rename`` — prevents transaction poisoning when
        # a non-UUID id reaches this code path.
        if not looks_like_uuid(conversation_id):
            return False
        result = self._conn.execute(
            text(
                "UPDATE conversations SET shared_token = :token, updated_at = now() "
                "WHERE id = CAST(:id AS uuid) AND user_id = :user_id"
            ),
            {"id": conversation_id, "user_id": user_id, "token": token},
        )
        return result.rowcount > 0

    def update_compression_metadata(
        self, conversation_id: str, user_id: str, metadata: dict,
    ) -> bool:
        """Replace the entire ``compression_metadata`` JSONB blob.

        Prefer :meth:`append_compression_point` + :meth:`set_compression_flags`
        to match the Mongo service semantics exactly (those two mirror
        ``$set`` + ``$push $slice``). This method is retained for callers
        that already compute the full merged blob client-side.
        """
        # Shape-gate: see ``rename`` — prevents transaction poisoning when
        # a non-UUID id reaches this code path.
        if not looks_like_uuid(conversation_id):
            return False
        result = self._conn.execute(
            text(
                "UPDATE conversations "
                "SET compression_metadata = CAST(:meta AS jsonb), updated_at = now() "
                "WHERE id = CAST(:id AS uuid) AND user_id = :user_id"
            ),
            {"id": conversation_id, "user_id": user_id, "meta": json.dumps(metadata)},
        )
        return result.rowcount > 0

    def prune_compression_points(
        self, conversation_id: str, keep_up_to: int, retired_message_ids: Iterable[str] = ()
    ) -> int:
        """Drop compression points that cover a message past position ``keep_up_to``.

        A point covers the rows up to its ``query_index`` and, for a mid-turn
        point, the tool work of the turn at ``turn_index``; both count rows in
        order, not stored positions, which a deleted row leaves gaps in. Once
        those rows are deleted or rewritten, its summary describes messages
        that are gone. A mid-turn point whose turn's row was deleted goes too.

        Args:
            conversation_id: Conversation whose points are checked.
            keep_up_to: Highest position whose messages are still current.
            retired_message_ids: Ids of messages just deleted.

        Returns:
            Number of points removed.
        """
        if not looks_like_uuid(conversation_id):
            return 0
        kept_rows = self._conn.execute(
            text(
                "SELECT count(*) FROM conversation_messages "
                "WHERE conversation_id = CAST(:id AS uuid) AND position <= :pos"
            ),
            {"id": conversation_id, "pos": keep_up_to},
        ).scalar() or 0
        keep_index = kept_rows - 1
        retired = {str(m) for m in retired_message_ids}

        def _past(value) -> bool:
            return isinstance(value, (int, float)) and not isinstance(value, bool) and value > keep_index

        return self._drop_compression_points(
            conversation_id,
            lambda p: _past(p.get("query_index"))
            or _past(p.get("turn_index"))
            or str(p.get("turn_message_id") or "") in retired,
        )

    def _drop_compression_points(self, conversation_id: str, stale) -> int:
        """Remove the compression points ``stale`` matches; clear ``is_compressed`` when none remain."""
        if not looks_like_uuid(conversation_id):
            return 0
        row = self._conn.execute(
            text(
                "SELECT compression_metadata FROM conversations "
                "WHERE id = CAST(:id AS uuid) FOR UPDATE"
            ),
            {"id": conversation_id},
        ).fetchone()
        metadata = row[0] if row is not None else None
        points = metadata.get("compression_points") if isinstance(metadata, dict) else None
        if not isinstance(points, list) or not points:
            return 0
        kept = [p for p in points if not (isinstance(p, dict) and stale(p))]
        removed = len(points) - len(kept)
        if not removed:
            return 0
        updated = {**metadata, "compression_points": kept, "is_compressed": bool(kept)}
        self._conn.execute(
            text(
                "UPDATE conversations SET compression_metadata = CAST(:meta AS jsonb), "
                "updated_at = now() WHERE id = CAST(:id AS uuid)"
            ),
            {"id": conversation_id, "meta": json.dumps(updated, cls=PGNativeJSONEncoder)},
        )
        return removed

    def set_compression_flags(
        self,
        conversation_id: str,
        *,
        is_compressed: bool,
        last_compression_at,
    ) -> bool:
        """Update ``compression_metadata.is_compressed`` and
        ``compression_metadata.last_compression_at`` without touching
        ``compression_points``.

        Mirrors the Mongo ``$set`` on those two subfields in
        ``ConversationService.update_compression_metadata``. Initialises
        the surrounding object when the row has no ``compression_metadata``
        yet.
        """
        # Shape-gate: the streaming pipeline may pass through a legacy id
        # that ``get_by_legacy_id`` couldn't resolve; in that case the id
        # remains a non-UUID string and the CAST would poison the txn.
        if not looks_like_uuid(conversation_id):
            return False
        result = self._conn.execute(
            text(
                """
                UPDATE conversations SET
                    compression_metadata = jsonb_set(
                        jsonb_set(
                            COALESCE(compression_metadata, '{}'::jsonb),
                            '{is_compressed}',
                            to_jsonb(CAST(:is_compressed AS boolean)), true
                        ),
                        '{last_compression_at}',
                        to_jsonb(CAST(:last_compression_at AS text)), true
                    ),
                    updated_at = now()
                WHERE id = CAST(:id AS uuid)
                """
            ),
            {
                "id": conversation_id,
                "is_compressed": bool(is_compressed),
                "last_compression_at": (
                    str(last_compression_at) if last_compression_at is not None else None
                ),
            },
        )
        return result.rowcount > 0

    def append_compression_point(
        self,
        conversation_id: str,
        point: dict,
        *,
        max_points: int,
    ) -> bool:
        """Append one compression point, keeping at most ``max_points``.

        Mirrors Mongo's ``$push {"$each": [point], "$slice": -max_points}``
        on ``compression_metadata.compression_points``. Preserves the
        other top-level keys in ``compression_metadata``.
        """
        # Shape-gate: see ``set_compression_flags``.
        if not looks_like_uuid(conversation_id):
            return False
        # Idempotent on the same point: two persist paths (the mid-execution
        # handler and the route's end-of-stream save) used to both append it.
        # The duplicate check lives inside the UPDATE so it runs under the
        # row lock — a separate SELECT would let two sessions both pass it.
        # A point without ``query_index``/``compressed_summary`` never matches
        # (NULL comparisons are false), so it is always appended.
        dup_index = point.get("query_index")
        dup_summary = point.get("compressed_summary")
        # The same words over a history that left out other failed turns, or
        # opened with another snapshot, are another point: the saved one may
        # be ignored where this one is used.
        excluded_failed = point.get("excluded_failed")
        history_snapshot = point.get("history_snapshot")
        # A mid-turn point is stored only while its turn is still being
        # answered: once an edit or retry deleted or rewrote the row, the
        # summary holds a turn that was replaced.
        turn_message_id = point.get("turn_message_id")
        if turn_message_id is not None and not looks_like_uuid(str(turn_message_id)):
            turn_message_id = None
        turn_message_id = None if turn_message_id is None else str(turn_message_id)
        if turn_message_id is not None:
            # Lock the conversation first, so the check below reads a snapshot
            # taken after any truncation holding the lock has committed.
            self._conn.execute(
                text("SELECT 1 FROM conversations WHERE id = CAST(:id AS uuid) FOR UPDATE"),
                {"id": conversation_id},
            )
        result = self._conn.execute(
            text(
                """
                UPDATE conversations SET
                    compression_metadata = CASE
                        WHEN (compression_metadata -> 'compression_points' -> -1
                              ->> 'query_index') = CAST(:dup_index AS text)
                         AND (compression_metadata -> 'compression_points' -> -1
                              ->> 'compressed_summary') = CAST(:dup_summary AS text)
                         AND (compression_metadata -> 'compression_points' -> -1
                              -> 'excluded_failed') IS NOT DISTINCT FROM CAST(:dup_excluded AS jsonb)
                         AND (compression_metadata -> 'compression_points' -> -1
                              ->> 'history_snapshot') IS NOT DISTINCT FROM CAST(:dup_snapshot AS text)
                        THEN compression_metadata
                        ELSE jsonb_set(
                            COALESCE(compression_metadata, '{}'::jsonb),
                            '{compression_points}',
                            COALESCE(
                                (
                                    SELECT jsonb_agg(elem ORDER BY rn)
                                    FROM (
                                        SELECT
                                            elem,
                                            row_number() OVER () AS rn,
                                            count(*) OVER () AS cnt
                                        FROM jsonb_array_elements(
                                            COALESCE(
                                                compression_metadata -> 'compression_points',
                                                '[]'::jsonb
                                            ) || jsonb_build_array(CAST(:point AS jsonb))
                                        ) AS elem
                                    ) ranked
                                    WHERE rn > cnt - :max_points
                                ),
                                '[]'::jsonb
                            ),
                            true
                        )
                    END,
                    updated_at = now()
                WHERE id = CAST(:id AS uuid)
                  AND (
                      CAST(:turn_message_id AS text) IS NULL
                      OR EXISTS (
                          SELECT 1 FROM conversation_messages
                          WHERE id = CAST(:turn_message_id AS uuid)
                            AND conversation_id = CAST(:id AS uuid)
                            AND status IN ('pending', 'streaming')
                      )
                  )
                """
            ),
            {
                "id": conversation_id,
                "point": json.dumps(point, cls=PGNativeJSONEncoder),
                "max_points": int(max_points),
                "dup_index": None if dup_index is None else str(dup_index),
                "dup_summary": None if dup_summary is None else str(dup_summary),
                "dup_excluded": None if excluded_failed is None else json.dumps(excluded_failed),
                "dup_snapshot": None if history_snapshot is None else str(history_snapshot),
                "turn_message_id": turn_message_id,
            },
        )
        return result.rowcount > 0

    def delete(self, conversation_id: str, user_id: str) -> bool:
        # Shape-gate: see ``rename`` — prevents transaction poisoning when
        # a non-UUID id reaches this code path.
        if not looks_like_uuid(conversation_id):
            return False
        # Artifacts are parent-derived: deleting a conversation must take its
        # artifacts with it (rows + bytes + the quota they consume). conversation_id
        # is a bare uuid (no FK cascade), so delete the rows explicitly and reap the
        # stored bytes best-effort.
        from docsgpt.storage.db.repositories.artifacts import ArtifactsRepository

        artifacts = ArtifactsRepository(self._conn)
        paths = artifacts.storage_paths_for_conversation(conversation_id)
        # Traces linked to a message go with it (ON DELETE CASCADE). This
        # takes the rest -- scheduled runs, stateless /v1 rounds, turns whose
        # message was never reserved -- whose tool results and chunk previews
        # the user expects gone with the conversation.
        self._conn.execute(
            text(
                "DELETE FROM request_traces WHERE conversation_id = CAST(:id AS uuid) "
                "AND EXISTS (SELECT 1 FROM conversations "
                "WHERE id = CAST(:id AS uuid) AND user_id = :user_id)"
            ),
            {"id": conversation_id, "user_id": user_id},
        )
        result = self._conn.execute(
            text(
                "DELETE FROM conversations "
                "WHERE id = CAST(:id AS uuid) AND user_id = :user_id"
            ),
            {"id": conversation_id, "user_id": user_id},
        )
        deleted = result.rowcount > 0
        if deleted:
            artifacts.delete_for_conversation(conversation_id)
            self._reap_artifact_storage(paths)
        return deleted

    def delete_all_for_user(self, user_id: str, team_id: Optional[str] = None) -> int:
        """Delete every listed conversation the user has in one workspace, with its artifacts and traces.

        Only ``visibility = 'listed'`` rows go: the chat list the person sees. An agent's API key, widget
        and share-link chats are stored under its owner's id but unlisted, and stay with their traces and
        artifacts (the agent's Logs).

        Args:
            user_id: Whose conversations.
            team_id: The team workspace; None deletes the Personal ones
                (``team_id`` NULL). Other workspaces' chats are kept.

        Returns:
            The number of conversations deleted.
        """
        from docsgpt.storage.db.repositories.artifacts import ArtifactsRepository

        team_id = str(team_id) if team_id else None
        params = {"user_id": user_id, "team_id": team_id}
        # An answer that is still running can't add a visual between the two deletes below.
        self._conn.execute(
            text(
                "SELECT 1 FROM conversations WHERE user_id = :user_id AND visibility = 'listed' "
                "AND team_id IS NOT DISTINCT FROM CAST(:team_id AS uuid) FOR UPDATE"
            ),
            params,
        )
        # Reap artifacts BEFORE the conversations: delete_for_user_conversations
        # resolves them via a subquery over the still-present conversation rows.
        artifacts = ArtifactsRepository(self._conn)
        paths = artifacts.storage_paths_for_user_conversations(user_id, team_id)
        artifacts.delete_for_user_conversations(user_id, team_id)
        # See ``delete``: traces not linked to a message are removed explicitly.
        self._conn.execute(
            text(
                "DELETE FROM request_traces WHERE conversation_id IN "
                "(SELECT id FROM conversations WHERE user_id = :user_id AND visibility = 'listed' "
                "AND team_id IS NOT DISTINCT FROM CAST(:team_id AS uuid))"
            ),
            params,
        )
        result = self._conn.execute(
            text(
                "DELETE FROM conversations WHERE user_id = :user_id AND visibility = 'listed' "
                "AND team_id IS NOT DISTINCT FROM CAST(:team_id AS uuid)"
            ),
            params,
        )
        self._reap_artifact_storage(paths)
        return result.rowcount

    def reassign_api_key(self, *, old_key: str, new_key: str) -> int:
        """Re-point conversation rows from ``old_key`` to ``new_key``.

        Called when an agent's key is rotated. Per-agent analytics match
        ``c.api_key = :api_key OR c.agent_id = :agent_pg_id``, but a
        conversation created from api-key traffic may have ``api_key`` set and
        ``agent_id`` NULL (``conversation_service`` only sets ``agent_id`` when
        the caller passes one). Rewriting ``api_key`` keeps those rows attached
        to the agent after rotation instead of orphaning them.

        Matched by ``api_key`` only — ``agents.key`` is globally unique so a key
        maps to exactly one agent. Returns the number of rows updated.
        """
        if not old_key or not new_key:
            return 0
        result = self._conn.execute(
            text("UPDATE conversations SET api_key = :new_key WHERE api_key = :old_key"),
            {"old_key": old_key, "new_key": new_key},
        )
        return result.rowcount

    @staticmethod
    def _reap_artifact_storage(paths: list) -> None:
        """Best-effort delete artifact bytes whose rows were cascade-removed; never raises."""
        if not paths:
            return
        try:
            from docsgpt.storage.storage_creator import StorageCreator

            storage = StorageCreator.get_storage()
        except Exception:
            logger.warning("conversation delete: storage unavailable for artifact cleanup", exc_info=True)
            return
        for path in paths:
            try:
                storage.delete_file(path)
            except Exception:
                logger.warning("conversation delete: failed to delete artifact bytes %s", path, exc_info=True)

    # ------------------------------------------------------------------
    # Messages
    # ------------------------------------------------------------------

    def get_messages(self, conversation_id: str) -> list[dict]:
        result = self._conn.execute(
            text(
                "SELECT * FROM conversation_messages "
                "WHERE conversation_id = CAST(:conv_id AS uuid) "
                "ORDER BY position ASC"
            ),
            {"conv_id": conversation_id},
        )
        return [_message_row_to_dict(r) for r in result.fetchall()]

    def first_n_message_ids(self, conversation_id: str, first_n: int) -> set[str]:
        """Return the ids of the first ``first_n`` messages (by position) of the conversation.

        Same ordering a share snapshot uses (``get_messages``' ``position ASC``
        then ``[:first_n]``); empty set for ``first_n <= 0`` or a non-UUID id.
        """
        if first_n <= 0 or not looks_like_uuid(conversation_id):
            return set()
        result = self._conn.execute(
            text(
                "SELECT id FROM conversation_messages "
                "WHERE conversation_id = CAST(:cid AS uuid) "
                "ORDER BY position ASC LIMIT :n"
            ),
            {"cid": conversation_id, "n": int(first_n)},
        )
        return {str(r[0]) for r in result.fetchall()}

    def message_in_first_n(self, conversation_id: str, message_id: str, first_n: int) -> bool:
        """True if message_id is among the first ``first_n`` messages (by position) of the conversation."""
        if not message_id or first_n <= 0:
            return False
        # Shape-gate both ids: a non-UUID reaching CAST(... AS uuid) would raise
        # and poison the enclosing transaction (see ``rename``).
        if not looks_like_uuid(conversation_id) or not looks_like_uuid(message_id):
            return False
        row = self._conn.execute(
            text(
                "SELECT 1 FROM ( "
                "  SELECT id FROM conversation_messages "
                "  WHERE conversation_id = CAST(:cid AS uuid) "
                "  ORDER BY position ASC LIMIT :n "
                ") t WHERE t.id = CAST(:mid AS uuid)"
            ),
            {"cid": conversation_id, "mid": message_id, "n": int(first_n)},
        ).fetchone()
        return row is not None

    def get_message_at(self, conversation_id: str, position: int) -> Optional[dict]:
        # Shape-gate: see ``rename``. Callers today always pass a resolved
        # UUID (via ``get_any`` first), but the guard costs nothing and
        # keeps future callers safe from txn-poisoning.
        if not looks_like_uuid(conversation_id):
            return None
        result = self._conn.execute(
            text(
                "SELECT * FROM conversation_messages "
                "WHERE conversation_id = CAST(:conv_id AS uuid) "
                "AND position = :pos"
            ),
            {"conv_id": conversation_id, "pos": position},
        )
        row = result.fetchone()
        return _message_row_to_dict(row) if row is not None else None

    def append_message(self, conversation_id: str, message: dict) -> dict:
        """Append a message to a conversation.

        Uses ``SELECT ... FOR UPDATE`` to allocate the next position
        atomically. The caller must be inside a transaction.

        Mirrors Mongo's ``$push`` on the ``queries`` array. ``message["id"]``,
        when given, is the new row's id (a turn that reserved its id while it
        ran, such as a continuation).
        """
        # Lock the parent conversation row to serialize concurrent appends.
        self._conn.execute(
            text(
                "SELECT id FROM conversations "
                "WHERE id = CAST(:conv_id AS uuid) FOR UPDATE"
            ),
            {"conv_id": conversation_id},
        )
        next_pos_result = self._conn.execute(
            text(
                "SELECT COALESCE(MAX(position), -1) + 1 AS next_pos "
                "FROM conversation_messages "
                "WHERE conversation_id = CAST(:conv_id AS uuid)"
            ),
            {"conv_id": conversation_id},
        )
        next_pos = next_pos_result.scalar()

        values = {
            "conversation_id": conversation_id,
            "position": next_pos,
            "prompt": message.get("prompt"),
            "response": message.get("response"),
            "thought": message.get("thought"),
            "sources": message.get("sources") or [],
            "tool_calls": message.get("tool_calls") or [],
            "model_id": message.get("model_id"),
            "message_metadata": message.get("metadata") or {},
        }
        if message.get("id"):
            values["id"] = str(message["id"])
        # Callers that know the turn failed (e.g. an agent that yielded a
        # terminal error) must be able to say so; without this the column
        # default silently made every appended row "complete".
        if message.get("status") is not None:
            values["status"] = message["status"]
        if message.get("timestamp") is not None:
            values["timestamp"] = message["timestamp"]

        attachments = message.get("attachments")
        if attachments:
            # Attachment ids may arrive as Mongo ObjectIds during the
            # dual-write window — resolve each to a PG UUID or drop it.
            resolved = self._resolve_attachment_refs(
                [str(a) for a in attachments],
            )
            if resolved:
                values["attachments"] = resolved

        stmt = (
            pg_insert(conversation_messages_table)
            .values(**values)
            .returning(conversation_messages_table)
        )
        result = self._conn.execute(stmt)
        # Touch the parent conversation's updated_at.
        self._conn.execute(
            text(
                "UPDATE conversations SET updated_at = now() "
                "WHERE id = CAST(:id AS uuid)"
            ),
            {"id": conversation_id},
        )
        return _message_row_to_dict(result.fetchone())

    def _lock_chat(self, conversation_id: str) -> None:
        """Lock a chat before its messages, the order in which an answer that saves a visual locks them."""
        self._conn.execute(
            text("SELECT 1 FROM conversations WHERE id = CAST(:id AS uuid) FOR UPDATE"),
            {"id": conversation_id},
        )

    def update_message_at(
        self, conversation_id: str, position: int, fields: dict,
    ) -> bool:
        """Update specific fields on a message at a given position.

        Mirrors Mongo's ``$set`` on ``queries.{index}.*``.
        """
        allowed = {
            "prompt", "response", "thought", "sources", "tool_calls",
            "attachments", "model_id", "metadata", "timestamp", "status",
            # Feedback can be re-set in rare continuation flows; without
            # it in the whitelist an upstream re-append that happens to
            # carry feedback would silently lose it. Mirrors
            # ``set_feedback`` — column is JSONB.
            "feedback", "feedback_timestamp",
        }
        filtered = {k: v for k, v in fields.items() if k in allowed}
        if not filtered:
            return False

        # Map public API key ``metadata`` → DB column ``message_metadata``.
        api_to_col = {"metadata": "message_metadata"}

        set_parts = []
        params: dict = {"conv_id": conversation_id, "pos": position}
        for key, val in filtered.items():
            col = api_to_col.get(key, key)
            if key in ("sources", "tool_calls", "metadata", "feedback"):
                set_parts.append(f"{col} = CAST(:{col} AS jsonb)")
                if val is None:
                    params[col] = None
                else:
                    params[col] = (
                        json.dumps(val) if not isinstance(val, str) else val
                    )
            elif key == "attachments":
                # Attachment ids may be Mongo ObjectIds during the
                # dual-write window; translate via attachments.legacy_mongo_id.
                set_parts.append(f"{col} = CAST(:{col} AS uuid[])")
                params[col] = self._resolve_attachment_refs(
                    [str(a) for a in val] if val else [],
                )
            else:
                set_parts.append(f"{col} = :{col}")
                params[col] = val

        if "timestamp" not in filtered:
            set_parts.append("timestamp = now()")
        sql = (
            f"UPDATE conversation_messages SET {', '.join(set_parts)} "
            "WHERE conversation_id = CAST(:conv_id AS uuid) AND position = :pos"
        )
        self._lock_chat(conversation_id)
        result = self._conn.execute(text(sql), params)
        return result.rowcount > 0

    def reserve_message(
        self,
        conversation_id: str,
        *,
        prompt: str,
        placeholder_response: str,
        request_id: str | None = None,
        status: str = "pending",
        attachments: list[str] | None = None,
        model_id: str | None = None,
        metadata: dict | None = None,
        heartbeat: bool = False,
    ) -> dict:
        """Pre-persist a placeholder assistant message before the LLM call.

        ``heartbeat`` also stamps ``last_heartbeat_at``, as :meth:`heartbeat_message` would.
        """
        self._conn.execute(
            text(
                "SELECT id FROM conversations "
                "WHERE id = CAST(:conv_id AS uuid) FOR UPDATE"
            ),
            {"conv_id": conversation_id},
        )
        next_pos = self._conn.execute(
            text(
                "SELECT COALESCE(MAX(position), -1) + 1 AS next_pos "
                "FROM conversation_messages "
                "WHERE conversation_id = CAST(:conv_id AS uuid)"
            ),
            {"conv_id": conversation_id},
        ).scalar()

        values = {
            "conversation_id": conversation_id,
            "position": next_pos,
            "prompt": prompt,
            "response": placeholder_response,
            "status": status,
            "request_id": request_id,
            "model_id": model_id,
            "message_metadata": metadata or {},
        }
        if heartbeat:
            values["message_metadata"] = cast(metadata or {}, JSONB).op("||")(
                func.jsonb_build_object("last_heartbeat_at", func.clock_timestamp())
            )
        if attachments:
            resolved = self._resolve_attachment_refs(
                [str(a) for a in attachments],
            )
            if resolved:
                values["attachments"] = resolved

        stmt = (
            pg_insert(conversation_messages_table)
            .values(**values)
            .returning(conversation_messages_table)
        )
        result = self._conn.execute(stmt)
        self._conn.execute(
            text(
                "UPDATE conversations SET updated_at = now() "
                "WHERE id = CAST(:id AS uuid)"
            ),
            {"id": conversation_id},
        )
        return _message_row_to_dict(result.fetchone())

    def delete_in_flight_message(self, message_id: str) -> bool:
        """Delete a message that is still being written; a finished one is left alone.

        A continuation reserves its row before it runs and takes it back out
        when it ends silent or fails; its journal goes with it (cascade).

        Args:
            message_id: The message.

        Returns:
            True when a row was deleted.
        """
        if not looks_like_uuid(message_id):
            return False
        # The chat first, then its message, as in ``truncate_after``.
        self._conn.execute(
            text(
                "SELECT 1 FROM conversations WHERE id = "
                "(SELECT conversation_id FROM conversation_messages WHERE id = CAST(:id AS uuid)) FOR UPDATE"
            ),
            {"id": message_id},
        )
        deleted = self._conn.execute(
            text(
                "DELETE FROM conversation_messages WHERE id = CAST(:id AS uuid) "
                "AND status IN ('pending', 'streaming') "
                "RETURNING conversation_id, position"
            ),
            {"id": message_id},
        ).fetchone()
        if deleted is None:
            return False
        # Points count rows in order, so every row after this one moved down:
        # a point reaching this row now covers one it never summarized, and a
        # point made while this turn ran holds its tool work.
        conversation_id, position = str(deleted[0]), deleted[1]
        row_index = self._conn.execute(
            text(
                "SELECT count(*) FROM conversation_messages "
                "WHERE conversation_id = CAST(:id AS uuid) AND position < :pos"
            ),
            {"id": conversation_id, "pos": position},
        ).scalar() or 0

        def _reaches(value) -> bool:
            return isinstance(value, (int, float)) and not isinstance(value, bool) and value >= row_index

        self._drop_compression_points(
            conversation_id,
            lambda p: str(p.get("turn_message_id") or "") == message_id
            or _reaches(p.get("query_index"))
            or _reaches(p.get("turn_index")),
        )
        return True

    def update_message_by_id(
        self, message_id: str, fields: dict,
        *, only_if_non_terminal: bool = False,
        reclaim_reconciler_failed: bool = False,
    ) -> MessageUpdateOutcome:
        """Update specific fields on a message identified by its UUID.

        ``metadata`` is merged into the existing JSONB rather than
        overwritten, so a reconciler-set ``reconcile_attempts`` survives
        a successful late finalize. When ``only_if_non_terminal`` is
        True, the update is gated so a late finalize cannot retract a
        reconciler-set ``failed`` (or a prior ``complete``).

        ``reclaim_reconciler_failed`` punches two narrow holes in that gate,
        both for rows whose ``failed`` stamp a later successful answer
        disproves:

        1. A row the **reconciler** failed for staleness. Such a stream
           demonstrably was not dead — production showed a 20-minute tool loop
           swept at minute 6 and then completing normally at minute 20, its
           answer refused and replaced by "Response was terminated prior to
           completion". Matched on the reconciler's own error string, and
           skipping rows whose awaiting-approval prompt it already revoked.
        2. A row marked ``resume_retryable`` after releasing a continuation
           claim. A retry normally restores it to ``streaming`` on claim,
           but expiry or abandonment can finalize it without another claim.

        Everything else stays terminal: genuine failures (client disconnect,
        provider errors, the pending-tool cleanup task) are unaffected.

        Reclaiming also strips the reconciler's bookkeeping keys, which
        otherwise survive the metadata merge and leave a ``complete`` row
        carrying a stale ``error``.

        The return value discriminates "I updated the row" from "the
        row was already at a terminal state" so the abort handler can
        journal ``end`` when the normal-path finalize already ran. A reclaim
        returns plain ``UPDATED``: callers that branch on the outcome should
        treat it as an ordinary successful finalize.

        Args:
            message_id: UUID of the message row.
            fields: Field/value pairs to write.
            only_if_non_terminal: Gate the write on a non-terminal status.
            reclaim_reconciler_failed: Also allow rows the reconciler failed
                for staleness, and rows a failed resume marked retryable.

        Returns:
            MessageUpdateOutcome: What happened to the row.
        """
        if not looks_like_uuid(message_id):
            return MessageUpdateOutcome.INVALID
        allowed = {
            "prompt", "response", "thought", "sources", "tool_calls",
            "attachments", "model_id", "metadata", "timestamp", "status",
            "request_id", "feedback", "feedback_timestamp",
        }
        filtered = {k: v for k, v in fields.items() if k in allowed}
        if not filtered:
            return MessageUpdateOutcome.INVALID

        api_to_col = {"metadata": "message_metadata"}

        # On reclaim the reconciler's bookkeeping must not survive into the
        # finished row: ``error`` would show a stale failure in the API
        # response, and leaving the counters behind corrupts any "how often
        # does this fire" query.
        reclaim_strip = (
            " - 'error' - 'reconcile_attempts' - 'last_reconcile_seen_heartbeat'"
            " - 'resume_retryable' - 'error_code' - 'error_params'"
            if reclaim_reconciler_failed
            else ""
        )

        set_parts = []
        params: dict = {"id": message_id}
        for key, val in filtered.items():
            col = api_to_col.get(key, key)
            if key == "metadata":
                if val is None:
                    set_parts.append(f"{col} = NULL")
                else:
                    set_parts.append(
                        f"{col} = (COALESCE({col}, '{{}}'::jsonb){reclaim_strip}) "
                        f"|| CAST(:{col} AS jsonb)"
                    )
                    params[col] = (
                        json.dumps(val) if not isinstance(val, str) else val
                    )
            elif key in ("sources", "tool_calls", "feedback"):
                set_parts.append(f"{col} = CAST(:{col} AS jsonb)")
                if val is None:
                    params[col] = None
                else:
                    params[col] = (
                        json.dumps(val) if not isinstance(val, str) else val
                    )
            elif key == "attachments":
                set_parts.append(f"{col} = CAST(:{col} AS uuid[])")
                params[col] = self._resolve_attachment_refs(
                    [str(a) for a in val] if val else [],
                )
            else:
                set_parts.append(f"{col} = :{col}")
                params[col] = val

        set_parts.append("updated_at = now()")
        # Metadata may not be among the written fields (a finalize with no
        # query metadata passes none), but the strip must still happen.
        if reclaim_reconciler_failed and "metadata" not in filtered:
            set_parts.append(
                f"message_metadata = COALESCE(message_metadata, '{{}}'::jsonb)"
                f"{reclaim_strip}"
            )
        update_where = ["id = CAST(:id AS uuid)"]
        if only_if_non_terminal:
            metadata = filtered.get("metadata")
            if filtered.get("status") == "failed" and isinstance(metadata, dict) and metadata.get("resume_retryable"):
                # Release and failure are separate transactions. Lock the
                # released pause before writing its message, or a retry
                # that claimed it in between could lose its heartbeat.
                update_where.append("""
                    EXISTS (
                        SELECT 1 FROM pending_tool_state p
                        WHERE p.conversation_id = conversation_messages.conversation_id
                          AND p.user_id = conversation_messages.user_id
                          AND p.agent_config->>'reserved_message_id' = conversation_messages.id::text
                          AND p.status = 'pending'
                        FOR UPDATE
                    )
                """)
            terminal_gate = "status NOT IN ('complete', 'failed')"
            if reclaim_reconciler_failed:
                terminal_gate = (
                    "(" + terminal_gate + " OR ("
                    "status = 'failed' "
                    "AND message_metadata->>'error' LIKE "
                    "'reconciler: stuck in pending/streaming%' "
                    "AND COALESCE("
                    "(message_metadata->>'reconciler_cleared_approval')::boolean,"
                    " false) = false"
                    ") OR ("
                    # A released pause may be retired without a retry.
                    "status = 'failed' "
                    "AND COALESCE("
                    "(message_metadata->>'resume_retryable')::boolean,"
                    " false) = true"
                    "))"
                )
            update_where.append(terminal_gate)
        # Single-statement attempt + prior-status probe. Both CTEs see
        # the same MVCC snapshot, so ``prior.status`` reflects the row
        # state before the UPDATE — exactly what we need to tell
        # ``ALREADY_COMPLETE`` apart from ``ALREADY_FAILED`` apart from
        # ``NOT_FOUND`` without a follow-up SELECT.
        sql = (
            "WITH attempted AS ("
            f"  UPDATE conversation_messages SET {', '.join(set_parts)} "
            f"  WHERE {' AND '.join(update_where)} "
            "  RETURNING 1 AS updated"
            "), "
            "prior AS ("
            "  SELECT status FROM conversation_messages "
            "  WHERE id = CAST(:id AS uuid)"
            ") "
            "SELECT (SELECT updated FROM attempted) AS updated, "
            "       (SELECT status FROM prior) AS prior_status"
        )
        row = self._conn.execute(text(sql), params).fetchone()
        if row is None:
            return MessageUpdateOutcome.NOT_FOUND
        updated, prior_status = row[0], row[1]
        if updated:
            if reclaim_reconciler_failed and prior_status == "failed":
                # Distinct, greppable signal: each of these is one user-visible
                # answer that would previously have been discarded. Should
                # trend to zero once false sweeps stop.
                logger.info(
                    "finalize_message: reclaimed reconciler-failed row "
                    "message_id=%s",
                    message_id,
                )
            return MessageUpdateOutcome.UPDATED
        if prior_status is None:
            return MessageUpdateOutcome.NOT_FOUND
        if prior_status == "complete":
            return MessageUpdateOutcome.ALREADY_COMPLETE
        if prior_status == "failed":
            return MessageUpdateOutcome.ALREADY_FAILED
        # A late retryable failure found no matching pending pause.
        return MessageUpdateOutcome.NOT_FOUND

    def update_message_status(
        self, message_id: str, status: str,
    ) -> bool:
        """Cheap status-only transition (e.g. pending → streaming).

        Only flips non-terminal rows: a reconciler-set ``failed`` row
        stays put so the late streaming chunk doesn't silently retract
        the alert.
        """
        if not looks_like_uuid(message_id):
            return False
        result = self._conn.execute(
            text(
                "UPDATE conversation_messages SET status = :status, "
                "updated_at = now() "
                "WHERE id = CAST(:id AS uuid) "
                "AND status NOT IN ('complete', 'failed')"
            ),
            {"id": message_id, "status": status},
        )
        return result.rowcount > 0

    def heartbeat_message_state(self, message_id: str) -> HeartbeatState:
        """Stamp the liveness heartbeat and report what the row looks like.

        One round trip, three outcomes. The distinction matters because the
        two "not stamped" cases want opposite handling:

        - ``MISSING`` — the row was deleted mid-stream (``truncate_after`` on
          a retry/edit). Nothing this stream produces can ever be read, so the
          caller should stop working.
        - ``TERMINAL`` — the row exists but is ``complete``/``failed``,
          typically because the reconciler swept it. The stream must NOT be
          cancelled: if it finishes, ``finalize_message`` is allowed to reclaim
          a reconciler-failed row and land the real answer.
        - ``STAMPED`` — normal in-flight row, freshness extended.

        The stamp deliberately avoids ``timestamp`` (creation time, used for
        history sort) and ``status`` (the WAL marker), and skips terminal rows
        so a late heartbeat can't retract a reconciler-set ``failed``.

        Args:
            message_id: UUID of the message row.

        Returns:
            HeartbeatState: What the row was at stamp time.
        """
        if not looks_like_uuid(message_id):
            return HeartbeatState.MISSING
        # Both CTEs read the same MVCC snapshot, so ``present`` describes the
        # row as it was when the UPDATE ran — no follow-up SELECT needed.
        row = self._conn.execute(
            text(
                """
                WITH stamped AS (
                    UPDATE conversation_messages
                    SET message_metadata = jsonb_set(
                        COALESCE(message_metadata, '{}'::jsonb),
                        '{last_heartbeat_at}',
                        to_jsonb(clock_timestamp())
                    )
                    WHERE id = CAST(:id AS uuid)
                      AND status NOT IN ('complete', 'failed')
                    RETURNING 1 AS ok
                )
                SELECT (SELECT ok FROM stamped) AS stamped,
                       EXISTS(
                           SELECT 1 FROM conversation_messages
                           WHERE id = CAST(:id AS uuid)
                       ) AS present
                """
            ),
            {"id": message_id},
        ).fetchone()
        if row is not None and row[0]:
            return HeartbeatState.STAMPED
        if row is not None and row[1]:
            return HeartbeatState.TERMINAL
        return HeartbeatState.MISSING

    def heartbeat_message(self, message_id: str) -> bool:
        """Stamp the heartbeat; True when an in-flight row was updated."""
        return self.heartbeat_message_state(message_id) is HeartbeatState.STAMPED

    def patch_tool_call(self, message_id: str, job_id: str, patch: dict) -> bool:
        """Merge ``patch`` into the message's tool-call entry for a background job.

        A turn that handed a call off persisted its entry as running; when the
        job finishes the entry takes the outcome, so a reload shows it. The
        entry is matched by ``job_id``, which is unique, never by the call id,
        which providers reuse.

        Args:
            message_id: The turn's message.
            job_id: The job the entry carries.
            patch: Keys to set on the entry.

        Returns:
            True when an entry was updated.
        """
        if not looks_like_uuid(message_id):
            return False
        result = self._conn.execute(
            text(
                """
                UPDATE conversation_messages SET tool_calls = (
                    SELECT jsonb_agg(
                        CASE WHEN elem->>'job_id' = :job_id THEN elem || CAST(:patch AS jsonb) ELSE elem END
                        ORDER BY ord
                    )
                    FROM jsonb_array_elements(tool_calls) WITH ORDINALITY AS t(elem, ord)
                )
                WHERE id = CAST(:mid AS uuid)
                  AND jsonb_typeof(tool_calls) = 'array'
                  AND EXISTS (
                      SELECT 1 FROM jsonb_array_elements(tool_calls) AS e(elem)
                      WHERE e.elem->>'job_id' = :job_id
                  )
                """
            ),
            {"mid": message_id, "job_id": str(job_id), "patch": json.dumps(patch, cls=PGNativeJSONEncoder)},
        )
        return (result.rowcount or 0) > 0

    def confirm_executed_tool_calls(self, message_id: str) -> int:
        """Flip ``tool_call_attempts.status='executed' → 'confirmed'`` for the message."""
        if not looks_like_uuid(message_id):
            return 0
        result = self._conn.execute(
            text(
                "UPDATE tool_call_attempts SET status = 'confirmed', "
                "updated_at = now() "
                "WHERE message_id = CAST(:mid AS uuid) AND status = 'executed'"
            ),
            {"mid": message_id},
        )
        return result.rowcount or 0

    def truncate_after(self, conversation_id: str, keep_up_to: int) -> int:
        """Delete messages with position > keep_up_to.

        Mirrors Mongo's ``$push`` + ``$slice`` that trims queries after an
        index-based update.

        Rows being deleted may still be **owned by a running stream**: this
        runs on the retry/edit path, and a stream survives client disconnect
        (the SSE keepalive pump drains the generator in a daemon thread), while
        a stream paused on a client-side tool can resume many minutes later.
        Deleting such a row cascades its ``message_events`` away and makes
        every subsequent journal and ``tool_call_attempts`` write FK-fail — in
        production one paused stream, deleted 9 minutes before it resumed,
        produced 342 WARNs plus 60 ERRORs and finalized into nothing.

        Deleting is still correct — the user explicitly asked to replace these
        turns — so the rows go, but any non-terminal one is first stamped
        terminal, which leaves an audit trail of what was superseded.

        That stamp does NOT survive: the UPDATE's predicate is a subset of the
        DELETE's (it also filters ``status NOT IN ('complete','failed')``), and
        both run in one transaction, so every stamped row is removed
        microseconds later and the owning stream's late ``finalize_message``
        correctly reports ``NOT_FOUND``, not ``ALREADY_FAILED``. Do not rely on
        the stamp for anything but the ``RETURNING id`` log line.

        The ``superseded_messages`` tombstone survives the delete. The deleted
        ids are left in ``retired_message_ids`` for the caller to pass to
        ``cancel_streams`` once the transaction commits, so the owning process
        stops at its next round or tool boundary. The tombstone distinguishes
        late finalization from a genuinely orphaned answer while a provider
        call is still returning.

        Args:
            conversation_id: Conversation whose tail is being trimmed.
            keep_up_to: Highest position to keep.

        Returns:
            Number of rows deleted.
        """
        # Shape-gate: see ``rename`` — prevents transaction poisoning when
        # a non-UUID id reaches this code path.
        if not looks_like_uuid(conversation_id):
            return 0
        self._lock_chat(conversation_id)
        superseded = self._conn.execute(
            text(
                """
                UPDATE conversation_messages
                SET status = 'failed',
                    message_metadata = jsonb_set(
                        COALESCE(message_metadata, '{}'::jsonb),
                        '{error}',
                        to_jsonb(
                            CAST('superseded by a newer turn at this position'
                                 AS text)
                        )
                    )
                WHERE conversation_id = CAST(:conv_id AS uuid)
                  AND position > :pos
                  AND status NOT IN ('complete', 'failed')
                RETURNING id
                """
            ),
            {"conv_id": conversation_id, "pos": keep_up_to},
        ).fetchall()
        if superseded:
            logger.info(
                "truncate_after: superseding %d in-flight message(s) in "
                "conversation %s: %s",
                len(superseded),
                conversation_id,
                ", ".join(str(r[0]) for r in superseded),
            )
        # Tombstone before the delete, in the same transaction: the late
        # finalize usually runs in a different worker process, so the signal
        # has to be durable. No FK, or the CASCADE below would remove it.
        retired = self._conn.execute(
            text(
                """
                INSERT INTO superseded_messages (message_id, conversation_id)
                SELECT id, conversation_id
                  FROM conversation_messages
                 WHERE conversation_id = CAST(:conv_id AS uuid)
                   AND position > :pos
                ON CONFLICT (message_id) DO NOTHING
                RETURNING message_id
                """
            ),
            {"conv_id": conversation_id, "pos": keep_up_to},
        )
        # Include terminal rows: the reconciler may already have failed a
        # still-running stream. Every deleted producer must see cancellation.
        self.retired_message_ids = [str(row[0]) for row in retired]
        result = self._conn.execute(
            text(
                "DELETE FROM conversation_messages "
                "WHERE conversation_id = CAST(:conv_id AS uuid) "
                "AND position > :pos"
            ),
            {"conv_id": conversation_id, "pos": keep_up_to},
        )
        if self.retired_message_ids:
            from docsgpt.storage.db.repositories.artifacts import ArtifactsRepository

            ArtifactsRepository(self._conn).delete_visuals_of_messages(conversation_id, self.retired_message_ids)
        self.prune_compression_points(conversation_id, keep_up_to, self.retired_message_ids)
        return result.rowcount

    def was_superseded(self, message_id: str) -> bool:
        """True when ``message_id`` was deleted by a retry/edit truncation.

        Lets a stream that outlived its own row tell an expected supersede from
        a genuinely orphaned answer. See :meth:`truncate_after`.

        Args:
            message_id: The reserved message id the stream was writing to.

        Returns:
            True if a tombstone exists for that message.
        """
        if not looks_like_uuid(message_id):
            return False
        row = self._conn.execute(
            text(
                "SELECT 1 FROM superseded_messages "
                "WHERE message_id = CAST(:mid AS uuid)"
            ),
            {"mid": message_id},
        ).fetchone()
        return row is not None

    def cleanup_superseded_older_than(self, days: int) -> int:
        """Delete ``superseded_messages`` tombstones older than ``days``.

        The tombstone only has to outlive the stream that was superseded, which
        is bounded by the request timeout — days of retention is already
        generous, and the table has no other reader.

        Args:
            days: Retention window in days.

        Returns:
            Number of rows deleted.
        """
        result = self._conn.execute(
            text(
                "DELETE FROM superseded_messages "
                "WHERE superseded_at < clock_timestamp() "
                "- make_interval(days => :days)"
            ),
            {"days": days},
        )
        return result.rowcount or 0

    def set_passthrough(self, conversation_id: str, passthrough: dict | None) -> bool:
        """Store the latest turn's ``passthrough`` values on a conversation; ``None`` clears them."""
        if not looks_like_uuid(conversation_id):
            return False
        result = self._conn.execute(
            text(
                "UPDATE conversations SET passthrough = CAST(:passthrough AS jsonb) "
                "WHERE id = CAST(:conv_id AS uuid)"
            ),
            {"conv_id": conversation_id, "passthrough": json.dumps(passthrough) if passthrough else None},
        )
        return result.rowcount > 0

    def set_feedback(
        self, conversation_id: str, position: int, feedback: dict | None,
    ) -> bool:
        """Set or unset feedback on a message.

        ``feedback`` is a JSONB value, e.g. ``{"text": "thumbs_up",
        "timestamp": "..."}`` or ``None`` to unset.
        """
        # Shape-gate: see ``rename`` — prevents transaction poisoning when
        # a non-UUID id reaches this code path.
        if not looks_like_uuid(conversation_id):
            return False
        fb_json = json.dumps(feedback) if feedback is not None else None
        result = self._conn.execute(
            text(
                "UPDATE conversation_messages "
                "SET feedback = CAST(:fb AS jsonb) "
                "WHERE conversation_id = CAST(:conv_id AS uuid) AND position = :pos"
            ),
            {"conv_id": conversation_id, "pos": position, "fb": fb_json},
        )
        return result.rowcount > 0

    def message_count(self, conversation_id: str) -> int:
        result = self._conn.execute(
            text(
                "SELECT COUNT(*) FROM conversation_messages "
                "WHERE conversation_id = CAST(:conv_id AS uuid)"
            ),
            {"conv_id": conversation_id},
        )
        return result.scalar() or 0

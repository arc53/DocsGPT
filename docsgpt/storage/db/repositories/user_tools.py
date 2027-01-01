"""Repository for the ``user_tools`` table.

Covers every operation the legacy Mongo code performs on
``user_tools_collection``:

1. ``find`` by user in tools/routes.py and base.py (list all / active)
2. ``find_one`` by id in tools/routes.py and sharing.py (get single)
3. ``insert_one`` in tools/routes.py and mcp.py (create)
4. ``update_one`` in tools/routes.py and mcp.py (update fields)
5. ``delete_one`` in tools/routes.py (delete)
6. ``find`` by user+status in stream_processor.py and tool_executor.py (active tools)
7. Look up personal MCP tools by owner and full server address.
"""

from __future__ import annotations

import json
from typing import Any, Optional

from sqlalchemy import Connection, text

from docsgpt.storage.db.base_repository import looks_like_uuid, row_to_dict


_JSONB_COLUMNS = {"config", "config_requirements", "actions"}
_SCALAR_COLUMNS = {"name", "custom_name", "display_name", "description", "status", "credential_mode"}
# Set by server code only (tool creation, connection setup); route handlers
# must not pass client input here.
_UUID_COLUMNS = {"connection_id"}
_ALLOWED_COLUMNS = _SCALAR_COLUMNS | _JSONB_COLUMNS | _UUID_COLUMNS


def _encode_jsonb(value: Any) -> Any:
    """Serialize a Python value for a JSONB bind parameter.

    Accepts ``None``, already-encoded strings, or Python dict/list. Returns a
    JSON string suitable for ``CAST(:x AS jsonb)``.
    """
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value)


class UserToolsRepository:
    """Postgres-backed replacement for Mongo ``user_tools_collection``."""

    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def create(
        self,
        user_id: str,
        name: str,
        *,
        config: Optional[dict] = None,
        custom_name: Optional[str] = None,
        display_name: Optional[str] = None,
        description: Optional[str] = None,
        config_requirements: Optional[dict] = None,
        actions: Optional[list] = None,
        status: bool = True,
        extra: Optional[dict] = None,
        legacy_mongo_id: Optional[str] = None,
        connection_id: Optional[str] = None,
        credential_mode: str = "owner",
        created_by: Optional[str] = None,
        connector_key: Optional[str] = None,
    ) -> dict:
        """Insert a new tool row. ``extra`` is merged into the config JSONB.

        ``created_by`` is the person who added it. Leave it None for a personal
        tool (the ``fill_created_by`` trigger takes the owner); a team's tool
        (owned by its principal) must pass it, since the trigger leaves it empty
        for a principal owner.

        ``connector_key`` names the service of a member-mode tool that has no
        connection of its own (each person signs in with their own account).
        Server code sets it; never pass it from a request body.
        """
        cfg = config or {}
        if extra:
            cfg.update(extra)
        result = self._conn.execute(
            text(
                """
                INSERT INTO user_tools (
                    user_id, name, custom_name, display_name, description,
                    config, config_requirements, actions, status, legacy_mongo_id,
                    connection_id, credential_mode, created_by, connector_key
                )
                VALUES (
                    :user_id, :name, :custom_name, :display_name, :description,
                    CAST(:config AS jsonb),
                    CAST(:config_requirements AS jsonb),
                    CAST(:actions AS jsonb),
                    :status, :legacy_mongo_id,
                    CAST(:connection_id AS uuid), :credential_mode, :created_by, :connector_key
                )
                RETURNING *
                """
            ),
            {
                "user_id": user_id,
                "name": name,
                "custom_name": custom_name,
                "display_name": display_name,
                "description": description,
                "config": json.dumps(cfg),
                "config_requirements": _encode_jsonb(config_requirements or {}),
                "actions": _encode_jsonb(actions or []),
                "status": status,
                "legacy_mongo_id": legacy_mongo_id,
                "connection_id": str(connection_id) if connection_id else None,
                "credential_mode": credential_mode,
                "created_by": created_by,
                "connector_key": connector_key,
            },
        )
        return row_to_dict(result.fetchone())

    def get(self, tool_id: str, user_id: str, *, for_update: bool = False) -> Optional[dict]:
        """Fetch a user's tool; ``for_update`` row-locks it until the transaction ends.

        Args:
            tool_id: The tool's id.
            user_id: Its owner.
            for_update: Lock the row, so no other save changes it before this transaction's write.

        Returns:
            The row, or None when the user has no such tool.
        """
        sql = "SELECT * FROM user_tools WHERE id = CAST(:id AS uuid) AND user_id = :user_id"
        result = self._conn.execute(
            text(sql + (" FOR UPDATE" if for_update else "")),
            {"id": tool_id, "user_id": user_id},
        )
        row = result.fetchone()
        return row_to_dict(row) if row is not None else None

    def get_by_legacy_id(
        self, legacy_mongo_id: str, user_id: Optional[str] = None, *, for_update: bool = False,
    ) -> Optional[dict]:
        """Fetch a user_tool by the original Mongo ObjectId string; ``for_update`` row-locks it."""
        legacy_mongo_id = str(legacy_mongo_id) if legacy_mongo_id is not None else None
        sql = "SELECT * FROM user_tools WHERE legacy_mongo_id = :legacy_id"
        params: dict = {"legacy_id": legacy_mongo_id}
        if user_id is not None:
            sql += " AND user_id = :user_id"
            params["user_id"] = user_id
        if for_update:
            sql += " FOR UPDATE"
        result = self._conn.execute(text(sql), params)
        row = result.fetchone()
        return row_to_dict(row) if row is not None else None

    def get_any(self, tool_id: str, user_id: str, *, for_update: bool = False) -> Optional[dict]:
        """Resolve a user_tool by PG UUID or legacy Mongo ObjectId string.

        Cutover helper: route handlers may receive either shape from
        older clients. Always returns a row scoped to ``user_id``.
        ``for_update`` row-locks it until the transaction ends.
        """
        if looks_like_uuid(tool_id):
            row = self.get(tool_id, user_id, for_update=for_update)
            if row is not None:
                return row
        return self.get_by_legacy_id(tool_id, user_id, for_update=for_update)

    def get_by_id(self, tool_id: str) -> Optional[dict]:
        """Fetch a user_tool by id with NO ownership scoping.

        Used ONLY after a team-grant authorization check (team sharing). Callers
        MUST strip ``encrypted_credentials`` before returning a non-owner's tool.
        """
        if not looks_like_uuid(tool_id):
            return None
        result = self._conn.execute(
            text("SELECT * FROM user_tools WHERE id = CAST(:id AS uuid)"),
            {"id": tool_id},
        )
        row = result.fetchone()
        return row_to_dict(row) if row is not None else None

    def list_by_ids(self, tool_ids) -> list[dict]:
        """Fetch user_tools whose id is in ``tool_ids`` (team-shared listing path)."""
        ids = [str(t) for t in tool_ids if looks_like_uuid(str(t))]
        if not ids:
            return []
        result = self._conn.execute(
            text("SELECT * FROM user_tools WHERE id = ANY(CAST(:ids AS uuid[])) ORDER BY created_at"),
            {"ids": ids},
        )
        return [row_to_dict(r) for r in result.fetchall()]

    def list_for_user(self, user_id: str) -> list[dict]:
        result = self._conn.execute(
            text("SELECT * FROM user_tools WHERE user_id = :user_id ORDER BY created_at"),
            {"user_id": user_id},
        )
        return [row_to_dict(r) for r in result.fetchall()]

    def list_ids_for_user(self, user_id: str, *, extra_ids: Optional[list] = None) -> list[dict]:
        """The user's tools and the ``extra_ids`` ones, as ``{id, user_id, name}`` only, newest first.

        For a caller that filters and caps the rows itself and then reads
        the few it keeps (:meth:`list_brief`), without loading any tool's
        JSONB columns. ``name`` is the tool's type (``api_tool``, ``mcp_tool``).

        Args:
            user_id: The owner whose rows are listed.
            extra_ids: Ids of other users' tools (team-shared) to list too; ids that are not uuids are skipped.

        Returns:
            ``{"id", "user_id", "name"}`` dicts with string ids.
        """
        extra = [str(t) for t in extra_ids or [] if looks_like_uuid(str(t))]
        result = self._conn.execute(
            text(
                "SELECT id, user_id, name FROM user_tools "
                "WHERE user_id = :user_id OR id = ANY(CAST(:extra AS uuid[])) "
                "ORDER BY created_at DESC, id DESC"
            ),
            {"user_id": user_id, "extra": extra},
        )
        return [{"id": str(row.id), "user_id": row.user_id, "name": row.name} for row in result]

    def list_brief(self, ids: list) -> list[dict]:
        """The names and descriptions of the tools ``ids`` names, never a config or an action, newest first.

        The caller decides which ids it may read (:meth:`list_ids_for_user`); ids that are not uuids are skipped.

        Args:
            ids: Tool ids.

        Returns:
            ``{"id", "user_id", "name", "custom_name", "display_name", "description"}`` dicts with string ids.
        """
        uuids = [str(t) for t in ids if looks_like_uuid(str(t))]
        if not uuids:
            return []
        result = self._conn.execute(
            text(
                "SELECT id, user_id, name, custom_name, display_name, description FROM user_tools "
                "WHERE id = ANY(CAST(:ids AS uuid[])) ORDER BY created_at DESC, id DESC"
            ),
            {"ids": uuids},
        )
        return [
            {"id": str(row.id), "user_id": row.user_id, "name": row.name, "custom_name": row.custom_name,
             "display_name": row.display_name, "description": row.description}
            for row in result
        ]

    def list_active_for_user(self, user_id: str) -> list[dict]:
        """Return only tools with ``status = true`` — matches the legacy
        ``find({"user": user, "status": True})`` used by the answer pipeline."""
        result = self._conn.execute(
            text(
                "SELECT * FROM user_tools "
                "WHERE user_id = :user_id AND status = true "
                "ORDER BY created_at"
            ),
            {"user_id": user_id},
        )
        return [row_to_dict(r) for r in result.fetchall()]

    def mcp_by_connection(self, user_id: str, connection_id: str, *, for_update: bool = False) -> Optional[dict]:
        """Read the team's MCP tool and its PostgreSQL row version for the duration of a sign-in.

        Args:
            user_id: Team principal that owns the tool.
            connection_id: Verified team connection.
            for_update: Lock the row through the subsequent save and audit.

        Returns:
            The first matching tool in creation order, or None for a new sign-in.
        """
        sql = (
            "SELECT *, id::text || '/' || xmin::text AS tool_revision FROM user_tools "
            "WHERE user_id = :user_id AND name = 'mcp_tool' AND connection_id = CAST(:connection_id AS uuid) "
            "ORDER BY created_at, id LIMIT 1"
        )
        if for_update:
            sql += " FOR UPDATE"
        result = self._conn.execute(text(sql), {"user_id": user_id, "connection_id": connection_id})
        row = result.fetchone()
        return row_to_dict(row) if row is not None else None

    def lock_server_save(self, user_id: str, server_url: Optional[str]) -> None:
        """Hold one owner's saves of one MCP server address one after the other until the transaction ends.

        A save of a server with no tool id looks the tool up by its address and
        adds one when none is found; two overlapping saves would each find none
        and add a tool each. Taken before that lookup, this lock makes the second
        save wait, so its lookup sees the tool the first one committed.

        Args:
            user_id: The tool's owner.
            server_url: The server address the save looks the tool up by.
        """
        self._conn.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"user_tools:mcp_server:{user_id}:{server_url or ''}"},
        )

    def find_mcp_servers(self, user_id: str, server_url: str) -> list[dict]:
        """List the owner's matching MCP tools for the add-server choice.

        Args:
            user_id: Personal owner, excluding tools shared with them.
            server_url: Full address. Paths and query parameters can select different projects.

        Returns:
            Matching names, addresses and IDs in stable order, without stored credentials.
        """
        result = self._conn.execute(
            text(
                "SELECT id, custom_name, display_name FROM user_tools "
                "WHERE user_id = :user_id AND name = 'mcp_tool' "
                "AND btrim(config->>'server_url') = :server_url ORDER BY created_at, id"
            ),
            {"user_id": user_id, "server_url": server_url},
        )
        return [
            {
                "id": str(row.id),
                "display_name": row.custom_name or row.display_name or server_url,
                "server_url": server_url,
            }
            for row in result
        ]

    def find_by_user_and_name(self, user_id: str, name: str) -> Optional[dict]:
        """Return a tool of this type, for example when seeding built-in tools."""
        result = self._conn.execute(
            text(
                "SELECT * FROM user_tools "
                "WHERE user_id = :user_id AND name = :name "
                "LIMIT 1"
            ),
            {"user_id": user_id, "name": name},
        )
        row = result.fetchone()
        return row_to_dict(row) if row is not None else None

    def update(self, tool_id: str, user_id: str, fields: dict) -> bool:
        """Update arbitrary fields on a tool row.

        ``fields`` maps column names to new values. Only columns in
        ``_ALLOWED_COLUMNS`` are honored; unknown keys are silently dropped
        to keep route handlers from accidentally leaking DB shape. JSONB
        values are accepted as dicts/lists and serialized here.

        Returns ``True`` if the row was updated, ``False`` if the id/user
        didn't match anything.
        """
        filtered = {k: v for k, v in fields.items() if k in _ALLOWED_COLUMNS}
        if not filtered:
            return False

        set_clauses: list[str] = []
        params: dict = {"id": tool_id, "user_id": user_id}
        for col, val in filtered.items():
            if col not in _ALLOWED_COLUMNS:
                raise ValueError(f"disallowed column: {col!r}")
            if col in _JSONB_COLUMNS:
                set_clauses.append(f"{col} = CAST(:{col} AS jsonb)")
                params[col] = _encode_jsonb(val)
            elif col in _UUID_COLUMNS:
                set_clauses.append(f"{col} = CAST(:{col} AS uuid)")
                params[col] = str(val) if val else None
            else:
                set_clauses.append(f"{col} = :{col}")
                params[col] = val
        set_clauses.append("updated_at = now()")

        result = self._conn.execute(
            text(
                f"""
                UPDATE user_tools
                SET {", ".join(set_clauses)}
                WHERE id = CAST(:id AS uuid) AND user_id = :user_id
                """
            ),
            params,
        )
        return result.rowcount > 0

    def delete(self, tool_id: str, user_id: str) -> bool:
        result = self._conn.execute(
            text("DELETE FROM user_tools WHERE id = CAST(:id AS uuid) AND user_id = :user_id"),
            {"id": tool_id, "user_id": user_id},
        )
        return result.rowcount > 0

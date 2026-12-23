"""Repository for the ``agents`` table.

Covers every write operation the legacy Mongo code performs on ``agents_collection``:

- create, update, delete
- find by key (API key lookup)
- find by webhook token
- list for user, list templates

Folder filing is per user and lives in ``folder_items`` (``repositories/folders.py``).

The ``creative`` and ``strict`` prompt presets have no ``prompts`` row, so
``prompt_id`` (a foreign key) can't hold them: they are stored in
``prompt_preset``. Callers never see that column. Writes take the preset name
as ``prompt_id``, and every read returns it as ``prompt_id``; a raw ``SELECT``
elsewhere goes through :func:`agent_row_to_dict` to read it the same way.
"""

from __future__ import annotations

from typing import Any, Optional

from sqlalchemy import Connection, cast, func, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from docsgpt.storage.db import request_memo
from docsgpt.storage.db.base_repository import looks_like_uuid, row_to_dict
from docsgpt.storage.db.models import agents_table
from docsgpt.workspaces.principal import PRINCIPAL_PREFIX

#: The prompt presets an agent stores in ``prompt_preset``. ``default`` is
#: stored as NULL in both prompt columns.
STORED_PROMPT_PRESETS = ("creative", "strict")

#: Columns a write may change without moving ``updated_at``. The builders send
#: ``updated_at`` back as their stale-write token, so it tracks content only:
#: an owner's chat (``last_used_at``), a regenerated key, the webhook token,
#: the share link and the slug an export assigns don't make a builder's open
#: copy stale. The ``agents_set_updated_at`` trigger (migrations 0060, 0064)
#: skips the same columns. Folder filing is not on the agent row at all.
BOOKKEEPING_COLUMNS = frozenset({
    "last_used_at", "key", "incoming_webhook_token", "shared", "shared_token", "shared_metadata",
    "slug", "access_payer_id",
})


def split_prompt_ref(value: Any) -> tuple[Optional[str], Optional[str]]:
    """The ``(prompt_id, prompt_preset)`` columns for an agent's prompt.

    Args:
        value: A preset name, a prompt's id, or None/``""``/``default``.

    Returns:
        tuple: ``(None, None)`` for the default, ``(None, name)`` for a stored
        preset, else ``(id, None)``.
    """
    if value is None or value == "" or value == "default":
        return None, None
    ref = str(value)
    if ref in STORED_PROMPT_PRESETS:
        return None, ref
    return ref, None


def is_agent_prompt_ref(value: Any) -> bool:
    """Whether an agent can store ``value`` as its prompt.

    Args:
        value: The requested ``prompt_id``.

    Returns:
        bool: True for the default (None, ``""``, ``default``), a stored
        preset, or a UUID.
    """
    if value is None or value == "" or value == "default":
        return True
    return str(value) in STORED_PROMPT_PRESETS or looks_like_uuid(str(value))


def expose_prompt_preset(agent: dict) -> dict:
    """Fold ``prompt_preset`` into ``prompt_id`` on an agent dict, in place.

    Args:
        agent: An ``agents`` row as a dict.

    Returns:
        dict: The same dict, without ``prompt_preset``.
    """
    preset = agent.pop("prompt_preset", None)
    if preset and not agent.get("prompt_id"):
        agent["prompt_id"] = preset
    return agent


def agent_row_to_dict(row: Any) -> Optional[dict]:
    """An ``agents`` row from a raw ``SELECT`` as the repository returns it.

    Args:
        row: A SQLAlchemy row of the ``agents`` table, or None.

    Returns:
        dict | None: The row with its preset read as ``prompt_id``, or None.
    """
    if row is None:
        return None
    return expose_prompt_preset(row_to_dict(row))


class AgentsRepository:
    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    @staticmethod
    def _normalize_unique_text(col: str, val):
        """Coerce blank strings for nullable unique text columns to NULL."""
        if col in ("key", "slug") and val == "":
            return None
        return val

    @request_memo.writes("agents")
    def create(self, user_id: str, name: str, status: str, **kwargs) -> dict:
        values: dict = {"user_id": user_id, "name": name, "status": status}

        _ALLOWED = {
            "description", "agent_type", "key", "slug", "retriever",
            "default_model_id", "incoming_webhook_token",
            "source_id", "prompt_id", "workflow_id",
            "extra_source_ids", "knowledge_folder_ids", "image",
            "chunks", "token_limit", "request_limit",
            "limited_token_mode", "limited_request_mode",
            "allow_system_prompt_override",
            "shared", "shared_token", "shared_metadata",
            "tools", "json_schema", "models", "config", "resource_sponsors", "starters", "legacy_mongo_id",
            "created_at", "updated_at", "last_used_at", "created_by", "access_payer_id",
        }

        for col, val in kwargs.items():
            if col not in _ALLOWED or val is None:
                continue
            if col == "prompt_id":
                prompt_id, prompt_preset = split_prompt_ref(val)
                if prompt_id is not None:
                    values["prompt_id"] = prompt_id
                if prompt_preset is not None:
                    values["prompt_preset"] = prompt_preset
                continue
            if col in ("tools", "json_schema", "models", "shared_metadata", "config", "resource_sponsors", "starters"):
                # JSONB columns: pass the Python object directly. SQLAlchemy
                # Core's JSONB type processor json.dumps it once during
                # bind; pre-serialising would double-encode and the value
                # would round-trip as a JSON string instead of the dict.
                values[col] = val
            elif col in ("chunks", "token_limit", "request_limit"):
                values[col] = int(val)
            elif col in (
                "limited_token_mode", "limited_request_mode",
                "shared", "allow_system_prompt_override",
            ):
                values[col] = bool(val)
            elif col in ("source_id", "workflow_id"):
                values[col] = str(val)
            elif col in ("extra_source_ids", "knowledge_folder_ids"):
                # ARRAY(UUID) — pass list of strings; psycopg adapts it.
                values[col] = [str(x) for x in val] if val else []
            else:
                values[col] = self._normalize_unique_text(col, val)

        stmt = pg_insert(agents_table).values(**values).returning(agents_table)
        result = self._conn.execute(stmt)
        return agent_row_to_dict(result.fetchone())

    def get(self, agent_id: str, user_id: str) -> Optional[dict]:
        result = self._conn.execute(
            text("SELECT * FROM agents WHERE id = CAST(:id AS uuid) AND user_id = :user_id"),
            {"id": agent_id, "user_id": user_id},
        )
        row = result.fetchone()
        return agent_row_to_dict(row)

    def get_any(self, agent_id: str, user_id: str) -> Optional[dict]:
        """Resolve an agent by either PG UUID or legacy Mongo ObjectId string.

        Cutover helper: URLs / bookmarks / old client state may still hold
        Mongo ObjectId-strings. Try the UUID path first (the post-cutover
        shape) and fall back to ``legacy_mongo_id`` — both are scoped by
        ``user_id`` so cross-user access is impossible.
        """
        if looks_like_uuid(agent_id):
            row = self.get(agent_id, user_id)
            if row is not None:
                return row
        return self.get_by_legacy_id(agent_id, user_id)

    def get_by_legacy_id(self, legacy_mongo_id: str, user_id: str | None = None) -> Optional[dict]:
        """Fetch an agent by the original Mongo ObjectId string."""
        legacy_mongo_id = str(legacy_mongo_id) if legacy_mongo_id is not None else None
        sql = "SELECT * FROM agents WHERE legacy_mongo_id = :legacy_id"
        params: dict[str, str] = {"legacy_id": legacy_mongo_id}
        if user_id is not None:
            sql += " AND user_id = :user_id"
            params["user_id"] = user_id
        result = self._conn.execute(text(sql), params)
        row = result.fetchone()
        return agent_row_to_dict(row)

    def find_by_key(self, key: str) -> Optional[dict]:
        def load() -> Optional[dict]:
            result = self._conn.execute(
                text("SELECT * FROM agents WHERE key = :key"),
                {"key": key},
            )
            return agent_row_to_dict(result.fetchone())

        return request_memo.memoized("agents", f"key:{key}", load, also=lambda row: [f"id:{row['id']}"])

    def find_by_shared_token(self, token: str) -> Optional[dict]:
        """Resolve a publicly-shared agent by its rotating share token.

        Only returns rows with ``shared = true`` so revoking a share
        (setting ``shared = false``) immediately stops token access even
        if the token value itself is still in the row.
        """
        result = self._conn.execute(
            text(
                "SELECT * FROM agents "
                "WHERE shared_token = :token AND shared = true"
            ),
            {"token": token},
        )
        row = result.fetchone()
        return agent_row_to_dict(row)

    def find_by_webhook_token(self, token: str) -> Optional[dict]:
        result = self._conn.execute(
            text("SELECT * FROM agents WHERE incoming_webhook_token = :token"),
            {"token": token},
        )
        row = result.fetchone()
        return agent_row_to_dict(row)

    def find_by_slug(self, user_id: str, slug: str) -> Optional[dict]:
        """Resolve one of a user's agents by its stable export/import slug."""
        if not slug:
            return None
        result = self._conn.execute(
            text("SELECT * FROM agents WHERE user_id = :user_id AND slug = :slug"),
            {"user_id": user_id, "slug": slug},
        )
        row = result.fetchone()
        return agent_row_to_dict(row)

    def list_for_user(self, user_id: str) -> list[dict]:
        result = self._conn.execute(
            text("SELECT * FROM agents WHERE user_id = :user_id ORDER BY created_at DESC"),
            {"user_id": user_id},
        )
        return [agent_row_to_dict(r) for r in result.fetchall()]

    def count_by_workflow(self, workflow_id: str, user_id: str) -> int:
        """Number of this user's agents linked to ``workflow_id``."""
        if not looks_like_uuid(workflow_id):
            return 0
        result = self._conn.execute(
            text(
                "SELECT COUNT(*) FROM agents "
                "WHERE workflow_id = CAST(:wf AS uuid) AND user_id = :user_id"
            ),
            {"wf": workflow_id, "user_id": user_id},
        )
        return int(result.scalar() or 0)

    def count_by_prompt(self, prompt_id: str, *, exclude_agent_id: Optional[str] = None) -> int:
        """Number of agents, anyone's, that use the stored prompt ``prompt_id``, leaving out ``exclude_agent_id``."""
        if not looks_like_uuid(prompt_id):
            return 0
        result = self._conn.execute(
            text(
                "SELECT COUNT(*) FROM agents WHERE prompt_id = CAST(:prompt AS uuid) "
                "AND (CAST(:exclude AS uuid) IS NULL OR id <> CAST(:exclude AS uuid))"
            ),
            {"prompt": prompt_id, "exclude": exclude_agent_id},
        )
        return int(result.scalar() or 0)

    @request_memo.writes("agents")
    def touch_for_workflow(self, workflow_id: str) -> None:
        """Move ``updated_at`` on every agent linked to ``workflow_id``.

        A graph saved through PUT /api/workflows/<id> is part of its agents'
        content: an agent builder holding the old stamp must get a stale write.

        Args:
            workflow_id: The workflow whose graph was saved.
        """
        if not looks_like_uuid(workflow_id):
            return
        self._conn.execute(
            text("UPDATE agents SET updated_at = now() WHERE workflow_id = CAST(:wf AS uuid)"),
            {"wf": workflow_id},
        )

    def ids_using_source(self, user_id: str, source_id: str) -> list[str]:
        """The ids of one owner's agents that use ``source_id``, as primary or extra source.

        Args:
            user_id: The agents' owner (a team's principal for team agents).
            source_id: The source.

        Returns:
            The agent ids.
        """
        if not looks_like_uuid(source_id):
            return []
        rows = self._conn.execute(
            text(
                "SELECT id FROM agents WHERE user_id = :user_id "
                "AND (source_id = CAST(:sid AS uuid) OR CAST(:sid AS uuid) = ANY(extra_source_ids))"
            ),
            {"user_id": user_id, "sid": str(source_id)},
        ).fetchall()
        return [str(row[0]) for row in rows]

    @request_memo.writes("agents")
    def move_source(
        self, user_id: str, old_source_id: str, new_source_id: str, agent_ids: Optional[list[str]] = None,
    ) -> int:
        """Point one owner's agents at ``new_source_id`` wherever they use ``old_source_id``.

        Both the primary ``source_id`` and ``extra_source_ids`` move. Only the
        owner's own agents change: another person's agent reaching the source
        through a share keeps it.

        Args:
            user_id: The agents' owner (a team's principal for team agents).
            old_source_id: The source the agents use now.
            new_source_id: The source they use instead.
            agent_ids: Move only these of the owner's agents; None for all of them.

        Returns:
            How many agents changed.
        """
        if not (looks_like_uuid(old_source_id) and looks_like_uuid(new_source_id)):
            return 0
        only = ""
        params = {"user_id": user_id, "old": str(old_source_id), "new": str(new_source_id)}
        if agent_ids is not None:
            ids = [str(i) for i in agent_ids if looks_like_uuid(str(i))]
            if not ids:
                return 0
            only = "AND id = ANY(CAST(:ids AS uuid[]))"
            params["ids"] = ids
        result = self._conn.execute(
            text(
                f"""
                UPDATE agents SET
                    source_id = CASE WHEN source_id = CAST(:old AS uuid)
                                     THEN CAST(:new AS uuid) ELSE source_id END,
                    extra_source_ids = array_replace(extra_source_ids, CAST(:old AS uuid), CAST(:new AS uuid)),
                    updated_at = now()
                WHERE user_id = :user_id
                  AND (source_id = CAST(:old AS uuid) OR CAST(:old AS uuid) = ANY(extra_source_ids))
                  {only}
                """
            ),
            params,
        )
        return int(result.rowcount or 0)

    def get_by_id(self, agent_id: str) -> Optional[dict]:
        """Fetch an agent by id with NO ownership scoping.

        Used ONLY after a team-grant authorization check has already confirmed
        the caller may see this agent (see team sharing). Never call this on a
        raw user-supplied id without that check — it bypasses the dual-key guard.
        """
        def load() -> Optional[dict]:
            if not looks_like_uuid(agent_id):
                return None
            result = self._conn.execute(
                text("SELECT * FROM agents WHERE id = CAST(:id AS uuid)"),
                {"id": agent_id},
            )
            row = result.fetchone()
            return agent_row_to_dict(row)

        return request_memo.memoized("agents", f"id:{agent_id}", load)

    def get_for_update(self, agent_id: str) -> Optional[dict]:
        """Fetch an agent by id and lock its row until the transaction ends, with NO ownership scoping.

        A read-check-write of one column (resetting a webhook URL while another
        admin turns it off) reads through this, so the two run one after the
        other and the second sees what the first committed. ``FOR NO KEY
        UPDATE``, the lock an ``UPDATE`` of the row takes anyway, so rows that
        only reference the agent don't wait. The same caller rule as
        :meth:`get_by_id`: only after an access check.

        Args:
            agent_id: The agent's id.

        Returns:
            Optional[dict]: The agent, or None when there is none.
        """
        if not looks_like_uuid(agent_id):
            return None
        row = self._conn.execute(
            text("SELECT * FROM agents WHERE id = CAST(:id AS uuid) FOR NO KEY UPDATE"),
            {"id": agent_id},
        ).fetchone()
        return agent_row_to_dict(row)

    def find_image_record(self, agent_id: str) -> Optional[dict]:
        """Fetch only the fields needed to verify a public image capability.

        This lookup is intentionally not owner-scoped because the resulting
        row is not authorization: callers must verify its HMAC capability
        before reading or returning any storage bytes.
        """
        if not looks_like_uuid(agent_id):
            return None
        result = self._conn.execute(
            text(
                "SELECT id, user_id, image FROM agents "
                "WHERE id = CAST(:id AS uuid)"
            ),
            {"id": agent_id},
        )
        row = result.fetchone()
        return agent_row_to_dict(row)

    def list_by_ids(self, agent_ids, *, personal_only: bool = False) -> list[dict]:
        """Fetch agents whose id is in ``agent_ids`` (team-shared listing path).

        Args:
            agent_ids: Agent ids; non-UUIDs are skipped.
            personal_only: Leave out agents a team workspace owns. A Personal
                list asks for this, so a stale or forced grant row can never
                bring a team's agent into it.

        Returns:
            list[dict]: The rows, newest first.
        """
        ids = [str(a) for a in agent_ids if looks_like_uuid(str(a))]
        if not ids:
            return []
        sql = "SELECT * FROM agents WHERE id = ANY(CAST(:ids AS uuid[]))"
        if personal_only:
            sql += " AND left(user_id, 8) <> :prefix"
        result = self._conn.execute(
            text(sql + " ORDER BY created_at DESC"),
            {"ids": ids, "prefix": PRINCIPAL_PREFIX},
        )
        return [agent_row_to_dict(r) for r in result.fetchall()]

    @request_memo.writes("agents")
    def update_by_id(
        self, agent_id: str, fields: dict, expected_updated_at=None
    ) -> Optional[bool]:
        """Update an agent by id WITHOUT user scoping (team ``editor`` write path).

        The caller MUST have verified the principal holds an ``editor`` grant
        before calling. When ``expected_updated_at`` is given, the update is
        applied only if the row's ``updated_at`` still matches (optimistic lock);
        returns None on a version mismatch so the route can answer 409.
        """
        # Reuse the owner-path column allowlist + coercion by delegating, but
        # against the id-only predicate. We rebuild the same filtered values.
        allowed = {
            "name", "description", "agent_type", "status", "key", "slug", "source_id",
            "chunks", "retriever", "prompt_id", "tools", "json_schema", "models",
            "config", "resource_sponsors", "starters",
            "default_model_id", "workflow_id",
            "extra_source_ids", "knowledge_folder_ids", "image",
            "limited_token_mode", "token_limit",
            "limited_request_mode", "request_limit",
            "allow_system_prompt_override",
            "shared", "shared_token", "shared_metadata",
            "incoming_webhook_token", "last_used_at", "access_payer_id",
        }
        filtered = {k: v for k, v in fields.items() if k in allowed}
        if not filtered:
            return False
        values: dict = {}
        for col, val in filtered.items():
            if col in ("tools", "json_schema", "models", "shared_metadata", "config", "resource_sponsors", "starters"):
                values[col] = val
            elif col == "prompt_id":
                values["prompt_id"], values["prompt_preset"] = split_prompt_ref(val)
            elif col in ("source_id", "workflow_id"):
                values[col] = str(val) if val else None
            elif col in ("extra_source_ids", "knowledge_folder_ids"):
                values[col] = [str(x) for x in val] if val else []
            elif col in (
                "limited_token_mode", "limited_request_mode",
                "shared", "allow_system_prompt_override",
            ):
                values[col] = bool(val)
            else:
                values[col] = self._normalize_unique_text(col, val)
        if not filtered.keys() <= BOOKKEEPING_COLUMNS:
            values["updated_at"] = func.now()

        t = agents_table
        stmt = t.update().where(t.c.id == agent_id)
        if expected_updated_at is not None:
            # Cast the (string/datetime) bind to timestamptz so PG compares the
            # optimistic-lock token against the column type, not text.
            stmt = stmt.where(t.c.updated_at == cast(expected_updated_at, t.c.updated_at.type))
        stmt = stmt.values(**values)
        result = self._conn.execute(stmt)
        if result.rowcount > 0:
            return True
        # Distinguish a stale optimistic-lock write (row exists) from a missing row.
        if expected_updated_at is not None and self.get_by_id(str(agent_id)) is not None:
            return None
        return False

    def list_templates(self) -> list[dict]:
        # Template/system agents are seeded under ``__system__`` (migration
        # 0001 + the seeder); the legacy ``'system'`` value is kept in the
        # match so older rows still surface.
        result = self._conn.execute(
            text(
                "SELECT * FROM agents WHERE user_id IN ('system', '__system__') "
                "ORDER BY name"
            ),
        )
        return [agent_row_to_dict(r) for r in result.fetchall()]

    @request_memo.writes("agents")
    def update(
        self, agent_id: str, user_id: str, fields: dict, expected_updated_at=None
    ) -> Optional[bool]:
        """Update the owner's agent (the owner write path).

        Args:
            agent_id: The agent's id.
            user_id: Its owner.
            fields: Columns to write; unknown keys are ignored.
            expected_updated_at: When given, the update is applied only if the
                row's ``updated_at`` still matches (optimistic lock).

        Returns:
            True when written, None on a version mismatch (the route answers
            409), False when nothing was written.
        """
        allowed = {
            "name", "description", "agent_type", "status", "key", "slug", "source_id",
            "chunks", "retriever", "prompt_id", "tools", "json_schema", "models",
            "config", "resource_sponsors", "starters",
            "default_model_id", "workflow_id",
            "extra_source_ids", "knowledge_folder_ids", "image",
            "limited_token_mode", "token_limit",
            "limited_request_mode", "request_limit",
            "allow_system_prompt_override",
            "shared", "shared_token", "shared_metadata",
            "incoming_webhook_token", "last_used_at", "access_payer_id",
        }
        filtered = {k: v for k, v in fields.items() if k in allowed}
        if not filtered:
            return False

        values: dict = {}
        for col, val in filtered.items():
            if col in ("tools", "json_schema", "models", "shared_metadata", "config", "resource_sponsors", "starters"):
                # See note in create(): JSONB columns receive Python
                # objects, the type processor handles serialisation.
                values[col] = val
            elif col == "prompt_id":
                values["prompt_id"], values["prompt_preset"] = split_prompt_ref(val)
            elif col in ("source_id", "workflow_id"):
                values[col] = str(val) if val else None
            elif col in ("extra_source_ids", "knowledge_folder_ids"):
                values[col] = [str(x) for x in val] if val else []
            elif col in (
                "limited_token_mode", "limited_request_mode",
                "shared", "allow_system_prompt_override",
            ):
                values[col] = bool(val)
            else:
                values[col] = self._normalize_unique_text(col, val)
        if not filtered.keys() <= BOOKKEEPING_COLUMNS:
            values["updated_at"] = func.now()

        t = agents_table
        stmt = t.update().where(t.c.id == agent_id).where(t.c.user_id == user_id)
        if expected_updated_at is not None:
            stmt = stmt.where(t.c.updated_at == cast(expected_updated_at, t.c.updated_at.type))
        result = self._conn.execute(stmt.values(**values))
        if result.rowcount > 0:
            return True
        if expected_updated_at is not None and self.get(str(agent_id), user_id) is not None:
            return None
        return False

    @request_memo.writes("agents")
    def update_by_legacy_id(self, legacy_mongo_id: str, user_id: str, fields: dict) -> bool:
        """Update an agent addressed by the Mongo ObjectId string."""
        legacy_mongo_id = str(legacy_mongo_id) if legacy_mongo_id is not None else None
        agent = self.get_by_legacy_id(legacy_mongo_id, user_id)
        if agent is None:
            return False
        return self.update(agent["id"], user_id, fields)

    @request_memo.writes("agents")
    def delete(self, agent_id: str, user_id: str) -> bool:
        result = self._conn.execute(
            text("DELETE FROM agents WHERE id = CAST(:id AS uuid) AND user_id = :user_id"),
            {"id": agent_id, "user_id": user_id},
        )
        return result.rowcount > 0

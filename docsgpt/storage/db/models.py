"""SQLAlchemy Core metadata for the user-data Postgres database.

Tables are added here one at a time as repositories are built during the
MongoDB→Postgres migration. The baseline schema in the Alembic migration
(``docsgpt/alembic/versions/0001_initial.py``) is the source of truth
for DDL; the ``Table`` definitions below must match it column-for-column.
If the two drift, migrations win — update this file to match.

Cross-table invariant not expressed in the Core ``Table`` definitions
below: every ``user_id`` column is FK-enforced against
``users(user_id)`` with ``ON DELETE RESTRICT``, and a
``BEFORE INSERT OR UPDATE OF user_id`` trigger on each child table
auto-creates the ``users`` row if it does not yet exist. See migration
``0015_user_id_fk``. The FKs are intentionally omitted from the Core
declarations to keep this file readable; the DB is the authority.
"""

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CHAR,
    CheckConstraint,
    Column,
    Computed,
    Date,
    DateTime,
    ForeignKey,
    Float,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    Numeric,
    PrimaryKeyConstraint,
    UniqueConstraint,
    Table,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, CITEXT, JSONB, UUID

metadata = MetaData()


# --- Users, prompts, tools, logs --------------------------------------------

users_table = Table(
    "users",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("user_id", Text, nullable=False, unique=True),
    # Populated from the OIDC email claim at login (migration 0023); used to add
    # a team member by email instead of raw sub. Nullable / backfilled on login.
    Column("email", Text),
    Column(
        "agent_preferences",
        JSONB,
        nullable=False,
        server_default='{"pinned": [], "shared_with_me": []}',
    ),
    Column("tool_preferences", JSONB, nullable=False, server_default="{}"),
    Column("active", Boolean, nullable=False, server_default="true"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # ``user`` (a person), ``team`` (a team's principal, ``'__team__' || team_id``,
    # which owns the team's items) or ``system`` (``__system__``). Migration 0065.
    Column("kind", Text, nullable=False, server_default="user"),
    Column("team_id", UUID(as_uuid=True), ForeignKey("teams.id", ondelete="RESTRICT")),
    CheckConstraint("kind IN ('user', 'team', 'system')", name="users_kind_chk"),
    CheckConstraint(
        "((kind = 'team') = (team_id IS NOT NULL)) "
        "AND (kind <> 'team' OR user_id = '__team__' || team_id::text) "
        "AND (kind = 'team' OR left(user_id, 8) <> '__team__')",
        name="users_team_principal_chk",
    ),
)

Index(
    "users_team_id_uidx",
    users_table.c.team_id,
    unique=True,
    postgresql_where=users_table.c.team_id.isnot(None),
)

auth_events_table = Table(
    "auth_events",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("user_id", Text, nullable=False),
    # Who performed the action, and (when the action is about a user) whom it
    # was performed on. ``user_id`` predates both and is kept as the per-user
    # feed key; see migration 0034.
    Column("actor_id", Text, nullable=False),
    Column("target_id", Text),
    Column("event", Text, nullable=False),
    Column("ip", Text),
    Column("user_agent", Text),
    Column("metadata", JSONB, nullable=False, server_default="{}"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

# Elevated RBAC role grants. The ``user`` role is implicit (no row); only
# admin grants are stored. ``(user_id, role, source)`` is the key so manual and
# oidc_group grants coexist and revoke independently. ``user_id`` is the auth
# ``sub`` (no FK/trigger, mirroring ``auth_events``). See migration 0020.
user_roles_table = Table(
    "user_roles",
    metadata,
    Column("user_id", Text, nullable=False),
    Column("role", Text, nullable=False),
    Column("source", Text, nullable=False, server_default="manual"),
    Column("granted_by", Text),
    Column("granted_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint("user_id", "role", "source"),
    CheckConstraint("role IN ('admin')", name="user_roles_role_check"),
    CheckConstraint("source IN ('manual', 'oidc_group')", name="user_roles_source_check"),
)

# --- Teams: multi-team membership, team-scoped roles, resource sharing -------
# See migration 0021. Three additive tables; no existing table is altered.

# A team. ``owner_id`` is the creator's auth ``sub`` and the deletion anchor —
# intentionally no FK/trigger (like ``user_roles``) so user deletion isn't
# blocked by an ON DELETE RESTRICT.
teams_table = Table(
    "teams",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("name", Text, nullable=False),
    Column("slug", CITEXT, nullable=False, unique=True),
    Column("description", Text),
    Column("owner_id", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # Who may take the team's items outside the team (migration 0065, ``docsgpt/workspaces/outside.py``).
    Column("outside_policy", Text, nullable=False, server_default="admins"),
    CheckConstraint("outside_policy IN ('admins', 'editors', 'locked')", name="teams_outside_policy_chk"),
)

Index("teams_owner_idx", teams_table.c.owner_id)

# Membership + team-scoped role grant, field-for-field on ``user_roles``.
# ``(team_id, user_id, role, source)`` so manual and IdP-derived grants coexist
# and revoke independently. ``user_id`` is the auth ``sub`` (no FK/trigger).
team_members_table = Table(
    "team_members",
    metadata,
    Column("team_id", UUID(as_uuid=True), nullable=False),
    Column("user_id", Text, nullable=False),
    Column("role", Text, nullable=False),
    Column("source", Text, nullable=False, server_default="manual"),
    Column("granted_by", Text),
    Column("granted_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint("team_id", "user_id", "role", "source"),
    # The owner is ``teams.owner_id`` (with an admin row); migration 0065.
    CheckConstraint(
        "role IN ('team_admin', 'team_editor', 'team_viewer')", name="team_members_role_check"
    ),
    CheckConstraint(
        "source IN ('manual', 'oidc_group', 'scim')", name="team_members_source_check"
    ),
    # A team principal is never a member.
    CheckConstraint("left(user_id, 8) <> '__team__'", name="team_members_person_chk"),
)

Index("team_members_user_idx", team_members_table.c.user_id)

# One polymorphic share table for all four shareable resource types. Sharing is
# additive visibility, never ownership transfer. ``owner_id`` is denormalised
# owner-at-share-time so visibility queries skip the resource-table join.
# ``resource_id`` has no cross-table FK (polymorphic); dangling rows are scrubbed
# by AFTER DELETE triggers on each resource table (see migration 0021).
team_resource_grants_table = Table(
    "team_resource_grants",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("team_id", UUID(as_uuid=True), nullable=False),
    Column("resource_type", Text, nullable=False),
    Column("resource_id", UUID(as_uuid=True), nullable=False),
    Column("owner_id", Text, nullable=False),
    Column("access_level", Text, nullable=False, server_default="viewer"),
    # NULL = shared with the whole team; a sub = shared with that one member
    # (who must also be a team member). See migration 0022.
    Column("target_user_id", Text),
    Column("granted_by", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint(
        "resource_type IN ('agent', 'source', 'prompt', 'tool')",
        name="team_resource_grants_type_check",
    ),
    CheckConstraint(
        "access_level IN ('viewer', 'editor')", name="team_resource_grants_access_check"
    ),
    # A team's own items are reached by team role, never by grant (migration 0065).
    CheckConstraint(
        "left(owner_id, 8) <> '__team__'", name="team_resource_grants_personal_owner_chk"
    ),
)

# Functional unique dedup: a whole-team grant (target NULL → '') and each
# per-member grant are distinct. Mirrors migration 0022.
Index(
    "team_resource_grants_dedup_uidx",
    team_resource_grants_table.c.team_id,
    team_resource_grants_table.c.resource_type,
    team_resource_grants_table.c.resource_id,
    func.coalesce(team_resource_grants_table.c.target_user_id, ""),
    unique=True,
)
Index(
    "team_resource_grants_team_type_idx",
    team_resource_grants_table.c.team_id,
    team_resource_grants_table.c.resource_type,
)
Index(
    "team_resource_grants_resource_idx",
    team_resource_grants_table.c.resource_type,
    team_resource_grants_table.c.resource_id,
)

# A team's agent, source, tool or prompt shared with a whole other team (migration 0065). Separate from
# ``team_resource_grants``, whose readers assume a person's item: a team's share outlives its sharer.
# ``resource_id`` has no FK (polymorphic); triggers drop the rows when the item is deleted or re-owned.
team_item_shares_table = Table(
    "team_item_shares",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("owner_team_id", UUID(as_uuid=True), ForeignKey("teams.id", ondelete="CASCADE"), nullable=False),
    Column("team_id", UUID(as_uuid=True), ForeignKey("teams.id", ondelete="CASCADE"), nullable=False),
    Column("resource_type", Text, nullable=False),
    Column("resource_id", UUID(as_uuid=True), nullable=False),
    Column("shared_by", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint("resource_type IN ('agent', 'source', 'tool', 'prompt')", name="team_item_shares_type_chk"),
    CheckConstraint("owner_team_id <> team_id", name="team_item_shares_other_team_chk"),
    CheckConstraint("left(shared_by, 8) <> '__team__'", name="team_item_shares_person_chk"),
)

Index(
    "team_item_shares_team_resource_uidx",
    team_item_shares_table.c.team_id,
    team_item_shares_table.c.resource_type,
    team_item_shares_table.c.resource_id,
    unique=True,
)
Index(
    "team_item_shares_resource_idx",
    team_item_shares_table.c.resource_type,
    team_item_shares_table.c.resource_id,
)
Index("team_item_shares_owner_team_idx", team_item_shares_table.c.owner_team_id)

# Per-asset sharing switches set by the owner (migration 0038). A missing row
# means every switch is at its default; keys are validated in
# ``docsgpt/api/user/resource_access.py``.
resource_share_settings_table = Table(
    "resource_share_settings",
    metadata,
    Column("resource_type", Text, primary_key=True),
    Column("resource_id", UUID(as_uuid=True), primary_key=True),
    Column("settings", JSONB, nullable=False, server_default="{}"),
    Column("updated_by", Text),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint(
        "resource_type IN ('agent', 'source', 'prompt', 'tool')",
        name="resource_share_settings_type_check",
    ),
)


prompts_table = Table(
    "prompts",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("user_id", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("content", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("legacy_mongo_id", Text),
    # The person who created it (migration 0065).
    Column("created_by", Text),
)

user_tools_table = Table(
    "user_tools",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("user_id", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("custom_name", Text),
    Column("display_name", Text),
    Column("description", Text),
    Column("config", JSONB, nullable=False, server_default="{}"),
    Column("config_requirements", JSONB, nullable=False, server_default="{}"),
    Column("actions", JSONB, nullable=False, server_default="[]"),
    Column("status", Boolean, nullable=False, server_default="true"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("legacy_mongo_id", Text),
    Column(
        "connection_id", UUID(as_uuid=True), ForeignKey("connector_sessions.id", ondelete="SET NULL"),
    ),
    # Whose account a shared resource runs with: the owner's, or each member's.
    Column("credential_mode", Text, nullable=False, server_default="owner"),
    # The person who created it (migration 0065).
    Column("created_by", Text),
    # The service of a member-mode tool that names no connection; written by the server only (migration 0065).
    Column("connector_key", Text),
)

# A grantee's personal "In my chats" switch for a tool shared with them
# (migration 0038). The owner's own switch stays ``user_tools.status``.
user_tool_preferences_table = Table(
    "user_tool_preferences",
    metadata,
    Column("user_id", Text, primary_key=True),
    Column(
        "tool_id",
        UUID(as_uuid=True),
        ForeignKey("user_tools.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("in_chat", Boolean, nullable=False, server_default="false"),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

token_usage_table = Table(
    "token_usage",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("user_id", Text),
    Column("api_key", Text),
    Column("agent_id", UUID(as_uuid=True)),
    Column("prompt_tokens", Integer, nullable=False, server_default="0"),
    Column("generated_tokens", Integer, nullable=False, server_default="0"),
    Column("timestamp", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # Added in ``0004_durability_foundation``. Distinguishes
    # ``agent_stream`` (primary completion) from side-channel inserts
    # (``title`` / ``compression`` / ``rag_condense`` / ``fallback``)
    # so cost attribution dashboards can group by call source.
    Column("source", Text, nullable=False, server_default="agent_stream"),
    # Added in ``0005_token_usage_request_id``. Stream-scoped UUID stamped
    # on the agent's primary LLM so multi-call agent runs (which produce
    # N rows) count as a single request via DISTINCT in the repository
    # query. NULL on side-channel sources by design.
    Column("request_id", Text),
    # Added in ``0015_token_usage_model_id``. Canonical model id (catalog
    # name for built-ins, UUID for BYOM); NULL on un-backfilled rows.
    Column("model_id", Text),
    # Added in ``0031_token_usage_cache_tokens``. Prompt-cache breakdowns of
    # ``prompt_tokens`` as reported by the provider (reads; and writes on
    # newer OpenAI-family models). NULL = not reported, distinct from 0 = no
    # cache activity, so hit-rate queries stay honest across providers.
    Column("cached_tokens", Integer),
    Column("cache_write_tokens", Integer),
    # Added in ``0033_quotas``. USD cost of the call at write time; 0 for
    # unpriced and bring-your-own models.
    Column("cost", Numeric(12, 8), nullable=False, server_default="0"),
    # Added in ``0035_token_usage_latency``. Time spent waiting on the
    # provider (a stream excludes consumer backpressure; see ``usage.py``),
    # and time to the first streamed chunk. ``ttft_ms`` is NULL for
    # non-streaming calls and for streams that failed before yielding --
    # "no first token", not 0.
    Column("duration_ms", Integer),
    Column("ttft_ms", Integer),
    # Added in ``0065_workspaces``. The workspace the call was made in (NULL =
    # Personal; no FK, like ``agent_id``, so a deleted team's rows keep their
    # id) and what kind of run it was part of. NULL on rows written before.
    Column("team_id", UUID(as_uuid=True)),
    Column("run_kind", Text),
    # Added in ``0070_ocr_usage``. On a ``source = 'ocr'`` row (one request to
    # a remote OCR engine), the pages it was billed for; NULL on model calls.
    Column("billed_pages", Integer),
    CheckConstraint(
        "run_kind IS NULL OR run_kind IN ('chat', 'schedule', 'published', 'knowledge', 'monitor', 'drafter')",
        name="token_usage_run_kind_chk",
    ),
)

# A team's usage report: its rows in a window (0065).
Index(
    "token_usage_team_ts_idx",
    token_usage_table.c.team_id,
    token_usage_table.c.timestamp.desc(),
    postgresql_where=token_usage_table.c.team_id.isnot(None),
)

user_logs_table = Table(
    "user_logs",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("user_id", Text),
    Column("endpoint", Text),
    Column("timestamp", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("data", JSONB),
)

stack_logs_table = Table(
    "stack_logs",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("activity_id", Text, nullable=False),
    Column("endpoint", Text),
    Column("level", Text),
    Column("user_id", Text),
    Column("api_key", Text),
    # Stable per-agent attribution. ``api_key`` is mutable (agents can rotate
    # their key), so analytics join on this UUID first and fall back to the
    # key string. No FK (mirrors ``token_usage.agent_id``) so a stray/legacy
    # id can never block an activity-log write. Added in ``0026``.
    Column("agent_id", UUID(as_uuid=True)),
    Column("query", Text),
    Column("stacks", JSONB, nullable=False, server_default="[]"),
    Column("timestamp", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

# Singleton key/value table for instance-wide state (e.g. anonymous
# instance UUID, one-shot notice flags). Added in migration
# ``0002_app_metadata``. Keys compare bytes (``0072_source_record``): the libc
# check reads its marker through the primary key before rebuilding any index.
app_metadata_table = Table(
    "app_metadata",
    metadata,
    Column("key", Text(collation="C"), primary_key=True),
    Column("value", Text, nullable=False),
)


# --- Agents, sources, attachments, artifacts --------------------------------

folders_table = Table(
    "folders",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("user_id", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("description", Text),
    Column("parent_id", UUID(as_uuid=True), ForeignKey("folders.id", ondelete="SET NULL")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("legacy_mongo_id", Text),
    # The person who created it (migration 0065).
    Column("created_by", Text),
    # The target of the ``folder_items`` FK: a filing sits in a folder of its own user.
    UniqueConstraint("id", "user_id", name="folders_id_user_uniq"),
)

# One tree per owner (migration 0064; ``agent_folders`` before it): a folder holds
# every kind, and sibling names are unique ignoring case.
Index(
    "folders_sibling_name_uidx",
    folders_table.c.user_id,
    func.coalesce(folders_table.c.parent_id, text("'00000000-0000-0000-0000-000000000000'::uuid")),
    func.lower(folders_table.c.name),
    unique=True,
)

# Filing: each user files an item into one of their own folders, once (migration 0064).
folder_items_table = Table(
    "folder_items",
    metadata,
    Column("user_id", Text, nullable=False),
    Column("resource_type", Text, nullable=False),
    Column("resource_id", UUID(as_uuid=True), nullable=False),
    Column("folder_id", UUID(as_uuid=True), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint("user_id", "resource_type", "resource_id"),
    CheckConstraint(
        "resource_type IN ('agent', 'source', 'tool', 'prompt')", name="folder_items_resource_type_chk"
    ),
    ForeignKeyConstraint(
        ["folder_id", "user_id"],
        ["folders.id", "folders.user_id"],
        name="folder_items_folder_fk",
        ondelete="CASCADE",
        onupdate="CASCADE",
    ),
)

Index("folder_items_folder_idx", folder_items_table.c.folder_id)
Index("folder_items_resource_idx", folder_items_table.c.resource_type, folder_items_table.c.resource_id)

sources_table = Table(
    "sources",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("user_id", Text, nullable=False),
    Column("name", Text, nullable=False),
    # The owner's note about the source (migration 0072).
    Column("description", Text),
    # Kept for a detected language later; nothing writes it (migration 0072 cleared the names it held).
    Column("language", Text),
    # When the index was last built or synced (``last_synced_at`` in the API).
    Column("date", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # The embedding model that built the index.
    Column("model", Text),
    Column("type", Text),
    # Operational state, not display or provenance (``SourceOperationalState``
    # in source_record.py): sync slots and failures, OCR usage, ingest limits,
    # the crawl report, the injection allowlist.
    Column("metadata", JSONB, nullable=False, server_default="{}"),
    # Per-source behavior contract (SourceConfig), the retriever included.
    # Empty ``{}`` parses to classic defaults.
    Column("config", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("sync_frequency", Text),
    # The index's size: cl100k tokens, chunks and UTF-8 bytes of chunk text;
    # NULL until counted (migration 0072).
    Column("tokens", BigInteger),
    Column("chunk_count", Integer),
    Column("byte_size", BigInteger),
    Column("file_path", Text),
    Column("remote_data", JSONB),
    Column("directory_structure", JSONB),
    Column("file_name_map", JSONB),
    # What a file sync stored: client path -> stored path and content hash,
    # plus the generation the index was last built from (see
    # ``docsgpt/api/user/sources/sync_manifest.py``). NULL until a sync runs.
    Column("sync_manifest", JSONB),
    Column("remote_files", JSONB),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("legacy_mongo_id", Text),
    Column(
        "connection_id", UUID(as_uuid=True), ForeignKey("connector_sessions.id", ondelete="SET NULL"),
    ),
    # A wiki's owner lets API-key and widget runs edit it (off: read only).
    Column("wiki_outside_edits", Boolean, nullable=False, server_default="false"),
    # The person who created it (migration 0065).
    Column("created_by", Text),
)

agents_table = Table(
    "agents",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("user_id", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("description", Text),
    Column("agent_type", Text, nullable=False, server_default="classic"),
    Column("status", Text, nullable=False),
    Column("key", CITEXT, unique=True),
    # Stable per-user human identifier used to match an agent across
    # YAML export/import (idempotent re-import / GitOps). Uniqueness is
    # enforced by a partial unique index in migration 0019, not here, so
    # multiple agents may carry NULL.
    Column("slug", CITEXT),
    Column("image", Text),
    Column("source_id", UUID(as_uuid=True), ForeignKey("sources.id", ondelete="SET NULL")),
    Column("extra_source_ids", ARRAY(UUID(as_uuid=True)), nullable=False, server_default="{}"),
    Column("chunks", Integer),
    Column("retriever", Text),
    Column("prompt_id", UUID(as_uuid=True), ForeignKey("prompts.id", ondelete="SET NULL")),
    # A built-in preset with no ``prompts`` row (migration 0060). NULL with a
    # NULL ``prompt_id`` is the default preset; AgentsRepository reads it back
    # as ``prompt_id``.
    Column("prompt_preset", Text),
    Column("tools", JSONB, nullable=False, server_default="[]"),
    Column("json_schema", JSONB),
    Column("models", JSONB),
    # Per-agent behavior contract (AgentConfig — guardrails today). Empty
    # ``{}`` parses to guardrails-disabled.
    Column("config", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    # ``"<type>:<id>" -> user_id`` of the editor vouching for a referenced
    # resource the owner can't use (migration 0039, see resource_access.py).
    Column("resource_sponsors", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    # Up to four questions a new chat with the agent offers (migration 0061).
    Column("starters", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("default_model_id", Text),
    # Source folders the agent reads live (migration 0064); a deleted folder drops out.
    Column("knowledge_folder_ids", ARRAY(UUID(as_uuid=True)), nullable=False, server_default="{}"),
    Column("workflow_id", UUID(as_uuid=True), ForeignKey("workflows.id", ondelete="SET NULL")),
    Column("limited_token_mode", Boolean, nullable=False, server_default="false"),
    Column("token_limit", Integer),
    Column("limited_request_mode", Boolean, nullable=False, server_default="false"),
    Column("request_limit", Integer),
    Column("allow_system_prompt_override", Boolean, nullable=False, server_default="false"),
    Column("shared", Boolean, nullable=False, server_default="false"),
    Column("shared_token", CITEXT, unique=True),
    Column("shared_metadata", JSONB),
    Column("incoming_webhook_token", CITEXT, unique=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("last_used_at", DateTime(timezone=True)),
    Column("legacy_mongo_id", Text),
    # The person who created it (migration 0065).
    Column("created_by", Text),
    # Who pays for outside traffic (key, link, webhook) on a team agent; a person,
    # NULL meaning the owner when the owner is a person (migration 0065).
    Column("access_payer_id", Text),
    CheckConstraint("prompt_preset IN ('creative', 'strict')", name="agents_prompt_preset_chk"),
    CheckConstraint("prompt_id IS NULL OR prompt_preset IS NULL", name="agents_prompt_preset_exclusive_chk"),
    CheckConstraint(
        "access_payer_id IS NULL OR left(access_payer_id, 8) <> '__team__'",
        name="agents_access_payer_person_chk",
    ),
)

# Per-user uniqueness of the export/import slug. Mirrors the partial unique
# index created in migration 0019 so a schema built from this metadata
# (e.g. create_all) matches an Alembic-built one.
Index(
    "ix_agents_user_slug",
    agents_table.c.user_id,
    agents_table.c.slug,
    unique=True,
    postgresql_where=agents_table.c.slug.isnot(None),
)

# The Workspace ``used_by`` lookups (``tools ?| ids``, ``extra_source_ids && ids``).
# Mirrors migration 0060.
Index("agents_tools_gin_idx", agents_table.c.tools, postgresql_using="gin")
Index("agents_extra_source_ids_gin_idx", agents_table.c.extra_source_ids, postgresql_using="gin")
Index("agents_knowledge_folder_ids_gin_idx", agents_table.c.knowledge_folder_ids, postgresql_using="gin")

user_custom_models_table = Table(
    "user_custom_models",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("user_id", Text, nullable=False),
    Column("upstream_model_id", Text, nullable=False),
    Column("display_name", Text, nullable=False),
    Column("description", Text, nullable=False, server_default=""),
    Column("base_url", Text, nullable=False),
    # v2 envelope (AES-GCM, see docsgpt.security.encryption.encrypt_tool_credentials);
    # legacy v1 AES-CBC blobs remain readable via decrypt_tool_credentials.
    Column("api_key_encrypted", Text, nullable=False),
    Column("capabilities", JSONB, nullable=False, server_default="{}"),
    Column("enabled", Boolean, nullable=False, server_default="true"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # The person who added it; on a team's model, the Admin who did (migration 0065).
    Column("created_by", Text),
)

attachments_table = Table(
    "attachments",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("user_id", Text, nullable=False),
    Column("filename", Text, nullable=False),
    Column("upload_path", Text, nullable=False),
    Column("mime_type", Text),
    Column("size", BigInteger),
    Column("content", Text),
    Column("token_count", Integer),
    Column("openai_file_id", Text),
    Column("google_file_uri", Text),
    Column("metadata", JSONB),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("legacy_mongo_id", Text),
    # sha256 of the original bytes; indexed with user_id so an identical
    # re-upload reuses the parsed text (0044).
    Column("content_hash", Text),
)
# Mirrors the partial index created in migration 0044.
Index(
    "attachments_user_content_hash_idx",
    attachments_table.c.user_id,
    attachments_table.c.content_hash,
    postgresql_where=attachments_table.c.content_hash.isnot(None),
)
# Mirrors the partial index created in migration 0045: zips whose members
# are still parsing, for the reconciler's stuck-member sweep.
Index(
    "attachments_archive_processing_idx",
    attachments_table.c.created_at,
    postgresql_where=text("(metadata->'archive'->>'status') = 'processing'"),
)

# Text parsed from a source file, reused when the same user ingests the same
# bytes with the same parser settings again (migration 0067). ``content`` is
# the parser's output (a string or a list of strings), NULL when a large one
# lives in the storage backend at ``storage_path``.
parsed_files_table = Table(
    "parsed_files",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("user_id", Text, nullable=False),
    Column("content_sha256", Text, nullable=False),
    Column("parser_key", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("last_used_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("page_count", Integer),
    Column("billed_pages", Integer),
    Column("content", JSONB),
    Column("parser_metadata", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("storage_path", Text),
    UniqueConstraint("user_id", "content_sha256", "parser_key", name="parsed_files_user_content_parser_key"),
)
Index("parsed_files_last_used_idx", parsed_files_table.c.last_used_at)

# The original documents a source holds, current revision only (migration
# 0073). ``id`` is derived from ``source_id`` + ``doc_key``
# (``document_identity.document_id``), never generated by the database.
source_documents_table = Table(
    "source_documents",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("source_id", UUID(as_uuid=True), ForeignKey("sources.id", ondelete="CASCADE"), nullable=False),
    # The origin's identity key, unique per source.
    Column("doc_key", Text, nullable=False),
    Column("upstream_id", Text),
    # As the user or upstream knows it, not the hashed storage name.
    Column("path", Text),
    Column("filename", Text),
    Column("title", Text),
    Column("url", Text),
    Column("media_type", Text),
    Column("content_hash", Text),
    # Upstream's version (commit sha, ETag, cTag) when it has one.
    Column("version", Text),
    Column("origin_created_at", DateTime(timezone=True)),
    Column("origin_modified_at", DateTime(timezone=True)),
    Column("author", Text),
    Column("fetched_at", DateTime(timezone=True)),
    Column("indexed_at", DateTime(timezone=True)),
    # The parse record.
    Column("parse", JSONB),
    # Reserved namespaced object; nothing writes it yet.
    Column("custom", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    # Syncs in a row that could not fetch the document, the last error and since when.
    Column("fetch_failures", Integer, nullable=False, server_default="0"),
    Column("last_fetch_error", Text),
    Column("fetch_failing_since", DateTime(timezone=True)),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint("doc_key <> ''", name="source_documents_key_chk"),
    CheckConstraint("jsonb_typeof(custom) = 'object'", name="source_documents_custom_chk"),
    CheckConstraint("fetch_failures >= 0", name="source_documents_failures_chk"),
)
# One row per document of a source, over a hash of the key: a key can pass a btree entry's size.
Index(
    "source_documents_source_key_idx",
    source_documents_table.c.source_id,
    func.md5(source_documents_table.c.doc_key),
    unique=True,
)
# Migration 0074 also adds source_documents_name_trgm_idx, a pg_trgm GIN index over the name text that the
# name search matches (docsgpt.retriever.filters.name_text_sql). It is left out here: it exists only where
# the database has pg_trgm.

# Identity row, one per logical artifact. The stable ``id`` is the handle passed
# around (chat/workflow state/message bodies carry only this reference, never
# bytes). Authz is parent-derived: whoever can reach ``conversation_id`` (chat)
# or ``workflow_run_id`` (run) can reach its artifacts, so a CHECK requires at
# least one parent. ``user_id`` is ownership/quota only; ``team_id`` is a
# nullable forward-compat hook for Teams (no FK, matching ``teams`` itself).
artifacts_table = Table(
    "artifacts",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("user_id", Text, nullable=False),
    Column("conversation_id", UUID(as_uuid=True)),
    Column("workflow_run_id", UUID(as_uuid=True)),
    Column("team_id", UUID(as_uuid=True)),
    Column("message_id", UUID(as_uuid=True)),
    Column("kind", Text, nullable=False),
    Column("title", Text),
    Column("metadata", JSONB),
    Column("current_version", Integer, nullable=False, server_default="1"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint(
        "conversation_id IS NOT NULL OR workflow_run_id IS NOT NULL",
        name="artifacts_parent_present_check",
    ),
)

Index(
    "artifacts_conversation_idx",
    artifacts_table.c.conversation_id,
    postgresql_where=artifacts_table.c.conversation_id.isnot(None),
)
Index(
    "artifacts_workflow_run_idx",
    artifacts_table.c.workflow_run_id,
    postgresql_where=artifacts_table.c.workflow_run_id.isnot(None),
)
Index("artifacts_user_idx", artifacts_table.c.user_id)

# Append-only version history; never mutated. Each edit appends a row and bumps
# ``artifacts.current_version``. ``UNIQUE(artifact_id, version)`` keeps versions
# monotonic. ``storage_path`` is the ``BaseStorage`` key (NULL when spec-only);
# bytes live in storage, only metadata + the key live here (pass-by-reference).
artifact_versions_table = Table(
    "artifact_versions",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column(
        "artifact_id",
        UUID(as_uuid=True),
        ForeignKey("artifacts.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("version", Integer, nullable=False),
    Column("mime_type", Text),
    Column("filename", Text),
    Column("storage_path", Text),
    Column("size", BigInteger),
    Column("sha256", Text),
    Column("spec", JSONB),
    Column("preview_text", Text),
    Column("produced_by", JSONB),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("artifact_id", "version", name="artifact_versions_artifact_version_uidx"),
)

Index("artifact_versions_artifact_idx", artifact_versions_table.c.artifact_id)

memories_table = Table(
    "memories",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("user_id", Text, nullable=False),
    # No FK since 0009 — delete-cascade preserved by trigger.
    Column("tool_id", UUID(as_uuid=True)),
    Column("path", Text, nullable=False),
    Column("content", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("user_id", "tool_id", "path", name="memories_user_tool_path_uidx"),
)

# --- Automatic memory updates (migration 0078) -------------------------------
# The queue and the record of the background memory writers (``docsgpt/memory``):
# the original text to read (``source``, emptied once finished), the lease and
# retries, and the memory files each update created or changed.
memory_updates_table = Table(
    "memory_updates",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("user_id", Text, nullable=False),
    Column("agent_id", UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False),
    # As ``memories.tool_id``: no FK, a default tool's id has no row.
    Column("tool_id", UUID(as_uuid=True), nullable=False),
    Column("conversation_id", UUID(as_uuid=True), ForeignKey("conversations.id", ondelete="CASCADE")),
    Column("message_ids", ARRAY(Text), nullable=False, server_default="{}"),
    Column("trigger", Text, nullable=False),
    Column("dedupe_key", Text, nullable=False),
    Column("source", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("next_part", Integer, nullable=False, server_default="0"),
    Column("status", Text, nullable=False, server_default="pending"),
    Column("attempts", Integer, nullable=False, server_default="0"),
    Column("run_after", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("lease_token", UUID(as_uuid=True)),
    Column("lease_until", DateTime(timezone=True)),
    Column("changes", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("error", Text),
    Column("payer_id", Text),
    Column("run_kind", Text),
    Column("team_id", UUID(as_uuid=True)),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("started_at", DateTime(timezone=True)),
    Column("finished_at", DateTime(timezone=True)),
    CheckConstraint("trigger IN ('turn', 'compression')", name="memory_updates_trigger_chk"),
    CheckConstraint(
        "status IN ('pending', 'processing', 'completed', 'failed')", name="memory_updates_status_chk"
    ),
    UniqueConstraint("dedupe_key", name="memory_updates_dedupe_uidx"),
)

Index(
    "memory_updates_open_idx",
    memory_updates_table.c.run_after,
    postgresql_where=text("status IN ('pending', 'processing')"),
)
Index(
    "memory_updates_scope_idx",
    memory_updates_table.c.user_id,
    memory_updates_table.c.tool_id,
    memory_updates_table.c.created_at,
)
Index("memory_updates_conversation_idx", memory_updates_table.c.conversation_id)
Index("memory_updates_agent_idx", memory_updates_table.c.agent_id)

# Authoritative storage for an LLM-editable wiki source (config.kind="wiki").
# Source-scoped (team-shareable) unlike per-user ``memories``; the vector store
# is a derived index re-embedded per page (``embed_status`` tracks freshness).
wiki_pages_table = Table(
    "wiki_pages",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("source_id", UUID(as_uuid=True), ForeignKey("sources.id", ondelete="CASCADE"), nullable=False),
    Column("path", Text, nullable=False),
    Column("title", Text),
    Column("content", Text, nullable=False),
    Column("token_count", Integer),
    Column("version", Integer, nullable=False, server_default="1"),
    Column("content_hash", Text),
    Column("embed_status", Text, nullable=False, server_default="pending"),
    Column("updated_by", Text),
    # The channel of the last write: human, agent, api_key, widget or conversion.
    Column("updated_via", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("created_by", Text),
    # A converted page's original documents: [{source_id, doc_id, doc_key, path, title, url, upstream_id}].
    Column("origin_documents", JSONB),
    UniqueConstraint("source_id", "path", name="wiki_pages_source_path_uidx"),
    CheckConstraint(
        "updated_via IS NULL OR updated_via IN ('human', 'agent', 'api_key', 'widget', 'conversion')",
        name="wiki_pages_updated_via_chk",
    ),
    CheckConstraint(
        "origin_documents IS NULL OR jsonb_typeof(origin_documents) = 'array'",
        name="wiki_pages_origin_documents_chk",
    ),
)

# A wiki page's history: the last 50 revisions per page, full content. A
# delete writes a tombstone (the page's last content), so revisions outlive
# their page row and go with the source.
wiki_page_revisions_table = Table(
    "wiki_page_revisions",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("page_id", UUID(as_uuid=True), nullable=False),
    Column("source_id", UUID(as_uuid=True), ForeignKey("sources.id", ondelete="CASCADE"), nullable=False),
    Column("path", Text, nullable=False),
    Column("version", Integer, nullable=False),
    # create, edit, rename, delete (the tombstone) or restore.
    Column("action", Text, nullable=False),
    Column("title", Text),
    Column("content", Text),
    Column("content_hash", Text),
    # The person who wrote it; NULL for an API-key or widget run.
    Column("actor", Text),
    Column("channel", Text),
    Column("agent_id", UUID(as_uuid=True), ForeignKey("agents.id", ondelete="SET NULL")),
    Column("conversation_id", UUID(as_uuid=True)),
    Column("message_id", UUID(as_uuid=True)),
    # The revision a restore copied.
    Column("restored_from", UUID(as_uuid=True)),
    # The page's creator and original documents at this revision, so restoring a deleted page keeps them.
    Column("page_created_by", Text),
    Column("origin_documents", JSONB),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("page_id", "version", name="wiki_page_revisions_page_version_key"),
    CheckConstraint(
        "action IN ('create', 'edit', 'rename', 'delete', 'restore')", name="wiki_page_revisions_action_chk",
    ),
    CheckConstraint(
        "channel IS NULL OR channel IN ('human', 'agent', 'api_key', 'widget', 'conversion')",
        name="wiki_page_revisions_channel_chk",
    ),
)

Index("wiki_page_revisions_source_path_idx", wiki_page_revisions_table.c.source_id, wiki_page_revisions_table.c.path)
Index(
    "wiki_page_revisions_agent_idx",
    wiki_page_revisions_table.c.agent_id,
    postgresql_where=wiki_page_revisions_table.c.agent_id.isnot(None),
)

Index(
    "wiki_pages_source_path_prefix_idx",
    wiki_pages_table.c.source_id,
    wiki_pages_table.c.path,
    postgresql_ops={"path": "text_pattern_ops"},
)

todos_table = Table(
    "todos",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("user_id", Text, nullable=False),
    Column("tool_id", UUID(as_uuid=True), ForeignKey("user_tools.id", ondelete="CASCADE")),
    Column("todo_id", Integer),
    Column("title", Text, nullable=False),
    Column("completed", Boolean, nullable=False, server_default="false"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("legacy_mongo_id", Text),
)

notes_table = Table(
    "notes",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("user_id", Text, nullable=False),
    Column("tool_id", UUID(as_uuid=True), ForeignKey("user_tools.id", ondelete="CASCADE")),
    Column("title", Text, nullable=False),
    Column("content", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("user_id", "tool_id", name="notes_user_tool_uidx"),
)

connector_sessions_table = Table(
    "connector_sessions",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("user_id", Text, nullable=False),
    Column("provider", Text, nullable=False),
    Column("server_url", Text),
    Column("session_token", Text, unique=True),
    Column("user_email", Text),
    Column("status", Text),
    Column("token_info", JSONB),
    Column("session_data", JSONB, nullable=False, server_default="{}"),
    Column("expires_at", DateTime(timezone=True)),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("legacy_mongo_id", Text),
    # Added in ``0040_connections``: each row is a connection (one signed-in
    # account, one MCP server or one set of API credentials).
    Column("connector_key", Text),
    Column("display_name", Text),
    Column("account_label", Text),
    Column("auth_kind", Text),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # Every secret of the connection, as one owner-bound v2 envelope.
    Column("encrypted_credentials", Text),
    Column("has_refresh_token", Boolean, nullable=False, server_default="false"),
    Column("scopes", JSONB, nullable=False, server_default="[]"),
    Column("last_error", Text),
    Column("last_used_at", DateTime(timezone=True)),
    # Added in ``0041_connection_account_name``: what the user calls the
    # account; ``account_label`` stays its identity.
    Column("account_name", Text),
    # The person who connected a team's account (the row is owned by the team's principal);
    # NULL on anyone else's connection (migration 0065).
    Column("connected_by", Text),
    CheckConstraint(
        "(left(user_id, 8) = '__team__') = (connected_by IS NOT NULL) "
        "AND (connected_by IS NULL OR left(connected_by, 8) <> '__team__')",
        name="connector_sessions_connected_by_chk",
    ),
)


connector_policies_table = Table(
    "connector_policies",
    metadata,
    Column("connector_key", Text, primary_key=True),
    # NULL: on when the connector has its server settings (see connectors.service).
    Column("enabled", Boolean),
    Column("credential_mode", Text, nullable=False, server_default="choose"),
    Column("updated_by", Text),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

# A connector OAuth sign-in in progress, bound to the user who started it
# (migration 0052). The app's callback page uses up ``state_hash`` with the
# starter's login; the API callback forwards to ``return_origin``.
connector_oauth_flows_table = Table(
    "connector_oauth_flows",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("user_id", Text, nullable=False),
    Column("provider", Text, nullable=False),
    Column(
        "connection_id", UUID(as_uuid=True), ForeignKey("connector_sessions.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("state_hash", Text, nullable=False, unique=True),
    Column("return_origin", Text, nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # The team principal a sign-in connects for, NULL for the person's own; ``user_id`` must finish it
    # (migration 0065).
    Column("owner_id", Text),
    # The sign-in replaces the account of an existing team connection in place (migration 0065).
    Column("replace_account", Boolean, nullable=False, server_default="false"),
)

Index("connector_oauth_flows_expires_idx", connector_oauth_flows_table.c.expires_at)


# --- Conversations, messages, workflows -------------------------------------

conversations_table = Table(
    "conversations",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("user_id", Text, nullable=False),
    Column("agent_id", UUID(as_uuid=True), ForeignKey("agents.id", ondelete="SET NULL")),
    Column("name", Text),
    Column("api_key", Text),
    Column("is_shared_usage", Boolean, nullable=False, server_default="false"),
    Column("shared_token", Text),
    Column("shared_with", ARRAY(Text), nullable=False, server_default="{}"),
    # "listed" shows in the owner's sidebar; "hidden" persists silently
    # (agent/API/OpenAI-compat traffic). See migration 0016.
    Column("visibility", Text, nullable=False, server_default="listed"),
    Column("compression_metadata", JSONB),
    Column("date", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("legacy_mongo_id", Text),
    # Set when a message arrived the owner has not seen; opening the chat clears it. See migration 0049.
    Column("unread_at", DateTime(timezone=True)),
    Column("read_at", DateTime(timezone=True)),
    # The latest turn's request ``passthrough`` values. See migration 0056.
    Column("passthrough", JSONB),
    # The team workspace it was started in; NULL is Personal. See migration 0065.
    Column("team_id", UUID(as_uuid=True), ForeignKey("teams.id", ondelete="CASCADE")),
)

# The sidebar query: one person's listed chats in one workspace, newest first (0065).
Index(
    "conversations_user_ws_listed_idx",
    conversations_table.c.user_id,
    conversations_table.c.team_id,
    conversations_table.c.date.desc(),
    postgresql_where=conversations_table.c.visibility == "listed",
)

# A team's chats by team: its chat export and the cascade when the team goes (0065).
Index(
    "conversations_team_idx",
    conversations_table.c.team_id,
    conversations_table.c.id,
    postgresql_where=conversations_table.c.team_id.isnot(None),
)

conversation_messages_table = Table(
    "conversation_messages",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("conversation_id", UUID(as_uuid=True), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False),
    # Denormalised from conversations.user_id. Auto-filled on insert by a
    # BEFORE INSERT trigger when the caller omits it. See migration 0020.
    Column("user_id", Text, nullable=False),
    Column("position", Integer, nullable=False),
    Column("prompt", Text),
    Column("response", Text),
    Column("thought", Text),
    Column("sources", JSONB, nullable=False, server_default="[]"),
    Column("tool_calls", JSONB, nullable=False, server_default="[]"),
    # Postgres cannot FK-enforce array elements, so the referential
    # invariant is kept by an AFTER DELETE trigger on ``attachments``
    # that array_removes the id from every row that references it.
    # See migration 0017_cleanup_dangling_refs.
    Column("attachments", ARRAY(UUID(as_uuid=True)), nullable=False, server_default="{}"),
    Column("model_id", Text),
    # Renamed from ``metadata`` in migration 0016 to avoid SQLAlchemy's
    # reserved attribute collision on declarative models. The repository
    # translates this ↔ API dict key ``metadata`` so external callers
    # still see ``metadata``.
    Column("message_metadata", JSONB, nullable=False, server_default="{}"),
    Column("feedback", JSONB),
    Column("timestamp", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # Added in 0004_durability_foundation. ``status`` is the WAL state
    # machine (pending|streaming|complete|failed); ``request_id`` ties a
    # row to a specific HTTP request for log correlation.
    Column("status", Text, nullable=False, server_default="complete"),
    Column("request_id", Text),
    UniqueConstraint("conversation_id", "position", name="conversation_messages_conv_pos_uidx"),
)
# The messages that carry attachments, by them (0073): an attachment's first conversation.
Index(
    "conversation_messages_attachments_idx",
    conversation_messages_table.c.attachments,
    postgresql_using="gin",
    postgresql_where=text("attachments <> '{}'"),
)

# Per-yield journal of chat-stream events, used by the snapshot+tail
# reconnect: the route's GET reconnect endpoint reads
# ``WHERE message_id = ? AND sequence_no > ?`` from this table before
# tailing the live ``channel:{message_id}`` pub/sub. See
# ``docsgpt/streaming/event_replay.py`` and migration 0007.
message_events_table = Table(
    "message_events",
    metadata,
    # PK is the composite ``(message_id, sequence_no)`` — it doubles as
    # the snapshot read index (covering range scan on
    # ``WHERE message_id = ? AND sequence_no > ?``).
    Column(
        "message_id",
        UUID(as_uuid=True),
        ForeignKey("conversation_messages.id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    ),
    # Strictly monotonic per ``message_id``. Allocated by the route as it
    # yields, so the writer is single-threaded for the lifetime of one
    # stream — no contention, no SERIAL needed.
    Column("sequence_no", Integer, primary_key=True, nullable=False),
    Column("event_type", Text, nullable=False),
    Column("payload", JSONB, nullable=False, server_default="{}"),
    Column(
        "created_at", DateTime(timezone=True), nullable=False, server_default=func.now()
    ),
)



# One row per message deleted by ``truncate_after``. A stream that outlives its
# own row — the SSE pump drains a disconnected generator to completion — reads
# this to tell "the user replaced this turn" (expected) from "an answer was
# genuinely orphaned" (an incident). Deliberately no FK to
# ``conversation_messages``: the row it describes is deleted in the same
# transaction, and a CASCADE would take the tombstone with it.
superseded_messages_table = Table(
    "superseded_messages",
    metadata,
    Column("message_id", UUID(as_uuid=True), primary_key=True, nullable=False),
    Column("conversation_id", UUID(as_uuid=True), nullable=False),
    Column(
        "superseded_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.clock_timestamp(),
        index=True,
    ),
)


shared_conversations_table = Table(
    "shared_conversations",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("uuid", UUID(as_uuid=True), nullable=False, unique=True),
    Column("conversation_id", UUID(as_uuid=True), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False),
    Column("user_id", Text, nullable=False),
    Column("prompt_id", UUID(as_uuid=True), ForeignKey("prompts.id", ondelete="SET NULL")),
    Column("chunks", Integer),
    Column("is_promptable", Boolean, nullable=False, server_default="false"),
    Column("first_n_queries", Integer, nullable=False, server_default="0"),
    Column("api_key", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

pending_tool_state_table = Table(
    "pending_tool_state",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("conversation_id", UUID(as_uuid=True), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False),
    Column("user_id", Text, nullable=False),
    # ``json``, not ``jsonb`` (``0046_pending_tool_state_json``): these are
    # replayed to the model on resume, and ``jsonb`` re-sorts object keys,
    # which changed the tools block and broke the provider prompt cache.
    Column("messages", JSON, nullable=False),
    Column("pending_tool_calls", JSON, nullable=False),
    Column("tools_dict", JSON, nullable=False),
    Column("tool_schemas", JSON, nullable=False),
    Column("agent_config", JSON, nullable=False),
    Column("client_tools", JSON),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    # Added in ``0004_durability_foundation``. ``status`` is the
    # ``pending|resuming`` claim flag for the resumed-run path;
    # ``resumed_at`` stamps when ``mark_resuming`` flipped the row so
    # the cleanup janitor can revert stale claims after the grace
    # window.
    Column("status", Text, nullable=False, server_default="pending"),
    Column("resumed_at", DateTime(timezone=True)),
    UniqueConstraint("conversation_id", "user_id", name="pending_tool_state_conv_user_uidx"),
)


# --- Durability foundation (idempotency / journals, migration 0004) ---------
# CHECK constraints (status enums) and partial indexes are intentionally
# omitted from these declarations — the DB is the authority. Repositories
# use raw ``text(...)`` SQL against these tables, not the Core objects.

task_dedup_table = Table(
    "task_dedup",
    metadata,
    Column("idempotency_key", Text, primary_key=True),
    Column("task_name", Text, nullable=False),
    Column("task_id", Text, nullable=False),
    Column("result_json", JSONB),
    # CHECK (status IN ('pending', 'completed', 'failed')) lives in 0004.
    Column("status", Text, nullable=False),
    # Bumped each time the per-Celery-task wrapper re-enters; the
    # poison-loop guard (``MAX_TASK_ATTEMPTS=5``) refuses to run fn once
    # this exceeds the threshold.
    Column("attempt_count", Integer, nullable=False, server_default="0"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # Added in ``0006_idempotency_lease``. Per-invocation random id
    # written by the wrapper at lease claim; refreshed every 30 s by a
    # heartbeat thread. Other workers seeing a fresh lease (NOT NULL
    # AND ``lease_expires_at > now()``) refuse to run the task body.
    Column("lease_owner_id", Text),
    Column("lease_expires_at", DateTime(timezone=True)),
)

webhook_dedup_table = Table(
    "webhook_dedup",
    metadata,
    Column("idempotency_key", Text, primary_key=True),
    Column("agent_id", UUID(as_uuid=True), nullable=False),
    Column("task_id", Text, nullable=False),
    Column("response_json", JSONB),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

# Three-phase tool-call journal: ``proposed → executed → confirmed``
# (terminal: ``failed``; ``compensated`` is grandfathered in the CHECK
# from migration 0004 but no code writes it). The reconciler sweeps
# stuck rows via the partial ``tool_call_attempts_pending_ts_idx``.
# Guardrail decision journal. Polymorphic on ``detector_type`` so a new check
# records into it without a migration; ``message_id`` is ON DELETE SET NULL so
# the trail outlives the conversation, same as ``tool_call_attempts``.
guardrail_events_table = Table(
    "guardrail_events",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("user_id", Text),
    Column("api_key", Text),
    Column("agent_id", UUID(as_uuid=True)),
    Column(
        "message_id",
        UUID(as_uuid=True),
        ForeignKey("conversation_messages.id", ondelete="SET NULL"),
    ),
    Column("request_id", Text),
    Column("stage", Text, nullable=False),
    Column("check_name", Text, nullable=False),
    Column("detector_type", Text, nullable=False),
    Column("action", Text, nullable=False),
    # triggered | not_evaluated
    Column("outcome", Text, nullable=False),
    Column("category", Text),
    Column("score", Float),
    Column("match_count", Integer, nullable=False, server_default="0"),
    # Only populated when GUARDRAILS_STORE_SCANNED_TEXT is on.
    Column("matched_value", Text),
    Column("detail", Text),
    Column("policy_snapshot", JSONB),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

Index(
    "ix_guardrail_events_agent_created",
    guardrail_events_table.c.agent_id,
    guardrail_events_table.c.created_at,
)
Index(
    "ix_guardrail_events_user_created",
    guardrail_events_table.c.user_id,
    guardrail_events_table.c.created_at,
)
Index("ix_guardrail_events_message", guardrail_events_table.c.message_id)
Index("ix_guardrail_events_created", guardrail_events_table.c.created_at)

# What the decision model said about stored conversations: one row per
# conversation, message (NULL: the conversation itself) and label, written by
# the analytics sweep. Reaction rows sit on the answer reacted to and name the
# reply they read; both sides cascade. No user text. Migration 0057.
conversation_labels_table = Table(
    "conversation_labels",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column(
        "conversation_id", UUID(as_uuid=True), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False,
    ),
    Column("message_id", UUID(as_uuid=True), ForeignKey("conversation_messages.id", ondelete="CASCADE")),
    Column("reply_message_id", UUID(as_uuid=True), ForeignKey("conversation_messages.id", ondelete="CASCADE")),
    Column("user_id", Text, nullable=False),
    Column("agent_id", UUID(as_uuid=True)),
    # turn | reaction | message | conversation
    Column("level", Text, nullable=False),
    # a question key (answer_status, ..., tag:<id>), a derived label or _error
    Column("label", Text, nullable=False),
    Column("top", Text),
    Column("p_top", Float),
    Column("probabilities", JSONB, nullable=False),
    Column("derived", Boolean, nullable=False, server_default="false"),
    Column("lang", Text),
    Column("options_hash", Text),
    Column("schema_hash", Text, nullable=False),
    Column("model_version", Text, nullable=False),
    Column("occurred_at", DateTime(timezone=True), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # what the row's state was built from, as the sweep read it: the message's (or the conversation's latest)
    # updated_at and a hash of its content; NULL on derived rows
    Column("source_updated_at", DateTime(timezone=True)),
    Column("source_hash", Text),
    # a resolution still pending (generated): what the sweep's pending pass looks for
    Column(
        "pending",
        Boolean,
        Computed(
            "CASE WHEN label = 'resolution' THEN COALESCE((probabilities->>'pending')::float8, 0) > 0"
            " ELSE false END",
            persisted=True,
        ),
        nullable=False,
    ),
)

Index(
    "conversation_labels_target_uidx",
    conversation_labels_table.c.conversation_id,
    func.coalesce(conversation_labels_table.c.message_id, text("'00000000-0000-0000-0000-000000000000'::uuid")),
    conversation_labels_table.c.label,
    unique=True,
)
Index(
    "conversation_labels_agent_time_idx",
    conversation_labels_table.c.agent_id,
    conversation_labels_table.c.occurred_at,
)
Index(
    "conversation_labels_user_time_idx",
    conversation_labels_table.c.user_id,
    conversation_labels_table.c.occurred_at,
)
Index("conversation_labels_message_idx", conversation_labels_table.c.message_id)
Index("conversation_labels_reply_idx", conversation_labels_table.c.reply_message_id)
Index(
    "conversation_labels_resolution_idx",
    conversation_labels_table.c.occurred_at,
    postgresql_where=text("pending"),
)

# Calls to the decision model per day, feature, mode, model version and status:
# counters only, the denominators of the guardrail journal. Each process
# upserts increments once a minute. Migration 0053.
decision_usage_table = Table(
    "decision_usage",
    metadata,
    Column("day", Date, nullable=False),
    Column("feature", Text, nullable=False),
    Column("mode", Text, nullable=False),
    Column("model_version", Text, nullable=False, server_default=""),
    Column("status", Text, nullable=False),
    Column("calls", BigInteger, nullable=False, server_default="0"),
    Column("states", BigInteger, nullable=False, server_default="0"),
    Column("answered", BigInteger, nullable=False, server_default="0"),
    Column("ms_total", Float, nullable=False, server_default="0"),
    Column("queue_ms_total", Float, nullable=False, server_default="0"),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint("day", "feature", "mode", "model_version", "status", name="decision_usage_pkey"),
)

# One execution trace per request (chat turn, continuation, scheduled or
# webhook run, search, graph extraction): the span tree as a JSONB array,
# rendered as a waterfall in the Logs UI. ``message_id`` cascades; deleting a
# conversation also deletes its traces by ``conversation_id``. Migration 0037.
request_traces_table = Table(
    "request_traces",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("request_id", Text),
    Column(
        "message_id",
        UUID(as_uuid=True),
        ForeignKey("conversation_messages.id", ondelete="CASCADE"),
    ),
    Column("conversation_id", UUID(as_uuid=True)),
    Column("activity_id", Text),
    Column("workflow_run_id", UUID(as_uuid=True)),
    Column("user_id", Text),
    Column("agent_id", UUID(as_uuid=True)),
    Column("source", Text, nullable=False),
    Column("name", Text),
    # ok | error | paused | cancelled
    Column("status", Text, nullable=False),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("duration_ms", Integer, nullable=False, server_default="0"),
    Column("span_count", Integer, nullable=False, server_default="0"),
    Column("dropped_spans", Integer, nullable=False, server_default="0"),
    Column("summary", JSONB, nullable=False, server_default="{}"),
    Column("spans", JSONB, nullable=False, server_default="[]"),
    Column("otel_trace_id", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

Index(
    "request_traces_user_source_started_idx",
    request_traces_table.c.user_id,
    request_traces_table.c.source,
    request_traces_table.c.started_at,
)
Index("request_traces_created_idx", request_traces_table.c.created_at)

tool_call_attempts_table = Table(
    "tool_call_attempts",
    metadata,
    Column("call_id", Text, primary_key=True),
    # ON DELETE SET NULL preserves the journal even after the parent
    # message is deleted — useful for cost-attribution / compliance.
    Column(
        "message_id",
        UUID(as_uuid=True),
        ForeignKey("conversation_messages.id", ondelete="SET NULL"),
    ),
    Column("tool_id", UUID(as_uuid=True)),
    # Direct attribution (0018): headless runs (scheduled / webhook) and
    # parse-failure rows never get a message_id, so user/agent are stamped
    # at propose time instead of derived through the parent message.
    Column("user_id", Text),
    Column("agent_id", UUID(as_uuid=True)),
    Column("tool_name", Text, nullable=False),
    Column("action_name", Text, nullable=False),
    Column("arguments", JSONB, nullable=False),
    Column("result", JSONB),
    Column("error", Text),
    # CHECK (status IN ('proposed', 'executed', 'confirmed',
    # 'compensated', 'failed')) lives in 0004.
    Column("status", Text, nullable=False),
    Column("attempted_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # Who approved or denied a call that waited for approval, and when (0069).
    # ``decision`` is approved | denied; ``decided_by_kind`` is user (a person,
    # ``decided_by`` their id) or api_key (a request carrying the agent's key,
    # ``decided_by`` NULL). All four NULL for a call nobody was asked about;
    # ``tool_call_attempts_decision_chk`` keeps them consistent.
    Column("decision", Text),
    Column("decided_by", Text),
    Column("decided_by_kind", Text),
    Column("decided_at", DateTime(timezone=True)),
)

# Per-source ingest checkpoint. Heartbeat thread bumps ``last_updated``
# every 30s while a worker embeds; the reconciler escalates when it
# stops ticking.
ingest_chunk_progress_table = Table(
    "ingest_chunk_progress",
    metadata,
    Column("source_id", UUID(as_uuid=True), primary_key=True),
    Column("total_chunks", Integer, nullable=False),
    Column("embedded_chunks", Integer, nullable=False, server_default="0"),
    Column("last_index", Integer, nullable=False, server_default="-1"),
    Column("last_updated", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # Added in ``0005_ingest_attempt_id``. Stamped from
    # ``self.request.id`` (Celery's stable task id) so a retry of the
    # same task resumes from the checkpoint, but a separate invocation
    # (manual reingest, scheduled sync) resets to a clean re-index.
    Column("attempt_id", Text),
    # Added in ``0008_ingest_progress_status``. The reconciler flips
    # this to 'stalled'; ``init_progress`` resets it to 'active'.
    Column("status", Text, nullable=False, server_default="active"),
    # Added in ``0062_ingest_resume``: the chunk set's hash, the task to
    # queue again after a restart, and how often the reconciler has.
    Column("chunk_fingerprint", Text),
    Column("dispatch", JSONB),
    Column("resume_attempts", Integer, nullable=False, server_default="0"),
)


workflows_table = Table(
    "workflows",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("user_id", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("description", Text),
    Column("current_graph_version", Integer, nullable=False, server_default="1"),
    # Same shape as ``agents.resource_sponsors``, for node tools and sources.
    Column("resource_sponsors", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    # The retry policy nodes inherit unless they set their own; NULL means none.
    Column("retry_defaults", JSONB),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("legacy_mongo_id", Text),
    # The person who created it (migration 0065).
    Column("created_by", Text),
)

workflow_nodes_table = Table(
    "workflow_nodes",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("workflow_id", UUID(as_uuid=True), ForeignKey("workflows.id", ondelete="CASCADE"), nullable=False),
    Column("graph_version", Integer, nullable=False),
    Column("node_id", Text, nullable=False),
    Column("node_type", Text, nullable=False),
    Column("title", Text),
    Column("description", Text),
    Column("position", JSONB, nullable=False, server_default='{"x": 0, "y": 0}'),
    Column("config", JSONB, nullable=False, server_default="{}"),
    Column("legacy_mongo_id", Text),
    # Composite UNIQUE so workflow_edges can use a composite FK that
    # enforces endpoint nodes belong to the same (workflow, version) as
    # the edge itself. See migration 0008.
    UniqueConstraint(
        "id", "workflow_id", "graph_version",
        name="workflow_nodes_id_wf_ver_key",
    ),
)

# The Workspace ``used_by`` lookups of workflow agents, over the lower-case ids
# the SQL function ``workflow_node_refs`` reads from an agent node's config.
# Mirrors migration 0060.
Index(
    "workflow_nodes_tool_refs_gin_idx",
    func.workflow_node_refs(workflow_nodes_table.c.config, text("'tools'")),
    postgresql_using="gin",
    postgresql_where=text("node_type = 'agent'"),
)
Index(
    "workflow_nodes_source_refs_gin_idx",
    func.workflow_node_refs(workflow_nodes_table.c.config, text("'sources'")),
    postgresql_using="gin",
    postgresql_where=text("node_type = 'agent'"),
)

workflow_edges_table = Table(
    "workflow_edges",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("workflow_id", UUID(as_uuid=True), ForeignKey("workflows.id", ondelete="CASCADE"), nullable=False),
    Column("graph_version", Integer, nullable=False),
    Column("edge_id", Text, nullable=False),
    Column("from_node_id", UUID(as_uuid=True), nullable=False),
    Column("to_node_id", UUID(as_uuid=True), nullable=False),
    Column("source_handle", Text),
    Column("target_handle", Text),
    Column("config", JSONB, nullable=False, server_default="{}"),
    # Composite FKs: endpoints must belong to the same (workflow, version)
    # as the edge. Prevents cross-workflow / cross-version edges that the
    # single-column FKs couldn't catch. See migration 0008.
    ForeignKeyConstraint(
        ["from_node_id", "workflow_id", "graph_version"],
        ["workflow_nodes.id", "workflow_nodes.workflow_id", "workflow_nodes.graph_version"],
        ondelete="CASCADE",
        name="workflow_edges_from_node_fk",
    ),
    ForeignKeyConstraint(
        ["to_node_id", "workflow_id", "graph_version"],
        ["workflow_nodes.id", "workflow_nodes.workflow_id", "workflow_nodes.graph_version"],
        ondelete="CASCADE",
        name="workflow_edges_to_node_fk",
    ),
)

workflow_runs_table = Table(
    "workflow_runs",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("workflow_id", UUID(as_uuid=True), ForeignKey("workflows.id", ondelete="CASCADE"), nullable=False),
    Column("user_id", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("inputs", JSONB),
    Column("result", JSONB),
    Column("steps", JSONB, nullable=False, server_default="[]"),
    Column("started_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("ended_at", DateTime(timezone=True)),
    Column("legacy_mongo_id", Text),
    # The step a running run is on (0053); kept after the run ends.
    Column("progress", JSONB),
    # What a ``waiting`` run resumes from (0069); NULL for every other run. Its
    # keys: ``docsgpt.agents.workflows.schemas.RunCheckpoint``.
    Column("checkpoint", JSONB),
)


# --- Person requests (migration 0069) -----------------------------------------
# One row per question a run puts to people: a workflow's Ask a Person step
# (``step``) or a tool call waiting for approval with nobody in the chat
# (``tool``). The CHECKs (kind, status, trigger, workspace, a whole answer,
# ``closed_at`` exactly when not open) live in the migration.
person_requests_table = Table(
    "person_requests",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    # The workspace, as on the item it comes from: NULL is Personal.
    Column("team_id", UUID(as_uuid=True), ForeignKey("teams.id", ondelete="CASCADE")),
    # The Personal owner, or the team's principal.
    Column("owner_id", Text, nullable=False),
    Column("kind", Text, nullable=False),
    Column("status", Text, nullable=False, server_default="open"),
    Column("workflow_run_id", UUID(as_uuid=True), ForeignKey("workflow_runs.id", ondelete="CASCADE")),
    Column("node_id", Text),
    # Deleting the chat leaves the request: the run still waits on it.
    Column("conversation_id", UUID(as_uuid=True), ForeignKey("conversations.id", ondelete="SET NULL")),
    Column("agent_id", UUID(as_uuid=True), ForeignKey("agents.id", ondelete="SET NULL")),
    # The person who started the run (a schedule's: who set it); NULL for outside access.
    Column("starter_id", Text),
    # ``app``, ``schedule``, ``webhook`` or ``api`` (an agent key, the widget, a public link).
    Column("trigger", Text, nullable=False, server_default="app"),
    Column("title", Text, nullable=False),
    # Rendered once, when the request is made.
    Column("message", Text, nullable=False, server_default=""),
    Column("answers", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("fields", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("details", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    # The rule as applied (``mode``, ``role``, ``people``), re-checked at answer time.
    Column("ask", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("asked_user_ids", ARRAY(Text), nullable=False),
    Column("deadline", DateTime(timezone=True), nullable=False),
    # The answer's handle (``answers[].sourceHandle``).
    Column("answer", Text),
    Column("answered_by", Text),
    Column("answered_at", DateTime(timezone=True)),
    Column("comment", Text),
    Column("field_values", JSONB),
    Column("closed_at", DateTime(timezone=True)),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

Index("person_requests_asked_gin", person_requests_table.c.asked_user_ids, postgresql_using="gin")
Index(
    "person_requests_open_deadline_idx",
    person_requests_table.c.deadline,
    postgresql_where=person_requests_table.c.status == "open",
)
Index(
    "person_requests_open_run_uidx",
    person_requests_table.c.workflow_run_id,
    unique=True,
    postgresql_where=text("status = 'open' AND workflow_run_id IS NOT NULL"),
)
Index(
    "person_requests_run_idx",
    person_requests_table.c.workflow_run_id,
    person_requests_table.c.created_at,
    postgresql_where=person_requests_table.c.workflow_run_id.isnot(None),
)
Index(
    "person_requests_conversation_idx",
    person_requests_table.c.conversation_id,
    person_requests_table.c.created_at,
    postgresql_where=person_requests_table.c.conversation_id.isnot(None),
)
Index(
    "person_requests_starter_idx",
    person_requests_table.c.starter_id,
    person_requests_table.c.created_at.desc(),
    postgresql_where=person_requests_table.c.starter_id.isnot(None),
)
Index(
    "person_requests_closed_idx",
    person_requests_table.c.closed_at.desc(),
    postgresql_where=person_requests_table.c.closed_at.isnot(None),
)
Index(
    "person_requests_team_idx",
    person_requests_table.c.team_id,
    postgresql_where=person_requests_table.c.team_id.isnot(None),
)
Index(
    "person_requests_agent_idx",
    person_requests_table.c.agent_id,
    postgresql_where=person_requests_table.c.agent_id.isnot(None),
)
# The cap on an agent's open tool requests.
Index(
    "person_requests_open_tool_agent_idx",
    person_requests_table.c.agent_id,
    postgresql_where=text("status = 'open' AND kind = 'tool'"),
)
# The tool requests about a paused run (the reconcile and the pause sweep start from the pause).
Index(
    "person_requests_pause_idx",
    person_requests_table.c.details["pause_id"].astext,
    postgresql_where=person_requests_table.c.kind == "tool",
)



# --- Agent run pauses (migration 0069) ------------------------------------------
# An agent run with nobody in the chat (scheduled, webhook, API) stopped at a
# tool call that needs approval, while a ``tool`` request asks someone. The
# CHECKs (status, trigger, a call id) live in the migration.
agent_run_pauses_table = Table(
    "agent_run_pauses",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    # The open request it waits on; NULL only between two calls of one turn.
    Column("request_id", UUID(as_uuid=True), ForeignKey("person_requests.id", ondelete="CASCADE")),
    # The call that request is about.
    Column("current_call_id", Text, nullable=False),
    # ``waiting``, or ``resuming`` once a resume claimed it.
    Column("status", Text, nullable=False, server_default="waiting"),
    # ``schedule``, ``webhook`` or ``api``.
    Column("trigger", Text, nullable=False),
    # The paused turn and what the run needs to go on (``person_requests.tool_pause``); ``json`` keeps key order.
    Column("state", JSON, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

Index(
    "agent_run_pauses_request_uidx",
    agent_run_pauses_table.c.request_id,
    unique=True,
    postgresql_where=agent_run_pauses_table.c.request_id.isnot(None),
)
Index("agent_run_pauses_status_idx", agent_run_pauses_table.c.status, agent_run_pauses_table.c.updated_at)

# --- Scheduler (migration 0010) ---------------------------------------------

schedules_table = Table(
    "schedules",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("user_id", Text, nullable=False),
    # Nullable as of 0011: agentless chats create one-time schedules whose
    # run is built ephemerally at fire time from system defaults.
    Column(
        "agent_id",
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="CASCADE"),
    ),
    Column("trigger_type", Text, nullable=False),
    Column("name", Text),
    Column("instruction", Text, nullable=False),
    Column("status", Text, nullable=False, server_default="active"),
    Column("cron", Text),
    Column("run_at", DateTime(timezone=True)),
    Column("timezone", Text, nullable=False, server_default="UTC"),
    Column("next_run_at", DateTime(timezone=True)),
    Column("last_run_at", DateTime(timezone=True)),
    Column("end_at", DateTime(timezone=True)),
    Column("tool_allowlist", JSONB, nullable=False, server_default="[]"),
    Column("model_id", Text),
    Column("token_budget", Integer),
    Column(
        "origin_conversation_id",
        UUID(as_uuid=True),
        ForeignKey("conversations.id", ondelete="SET NULL"),
    ),
    Column("created_via", Text, nullable=False, server_default="ui"),
    Column("consecutive_failure_count", Integer, nullable=False, server_default="0"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # Set on create, a timing edit and a resume; never by the dispatcher (0053).
    Column("plan_changed_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

schedule_runs_table = Table(
    "schedule_runs",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column(
        "schedule_id",
        UUID(as_uuid=True),
        ForeignKey("schedules.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("user_id", Text, nullable=False),
    # Nullable as of 0011 (mirrors ``schedules.agent_id``); FK CASCADE
    # established in 0010 to match the direct ``agents`` reference.
    Column(
        "agent_id",
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="CASCADE"),
    ),
    Column("status", Text, nullable=False, server_default="pending"),
    Column("scheduled_for", DateTime(timezone=True), nullable=False),
    Column("trigger_source", Text, nullable=False, server_default="cron"),
    Column("started_at", DateTime(timezone=True)),
    Column("finished_at", DateTime(timezone=True)),
    Column("output", Text),
    Column("output_truncated", Boolean, nullable=False, server_default="false"),
    Column("error", Text),
    Column("error_type", Text),
    Column("prompt_tokens", Integer, nullable=False, server_default="0"),
    Column("generated_tokens", Integer, nullable=False, server_default="0"),
    Column("conversation_id", UUID(as_uuid=True)),
    Column("message_id", UUID(as_uuid=True)),
    Column("celery_task_id", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("schedule_id", "scheduled_for", name="schedule_runs_dedup_uidx"),
)


# --- Remote devices (migration 0012) ----------------------------------------

devices_table = Table(
    "devices",
    metadata,
    Column("id", Text, primary_key=True),
    Column("user_id", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("hostname", Text),
    Column("os", Text),
    Column("arch", Text),
    Column("cli_version", Text),
    Column("machine_pubkey_fingerprint", Text, nullable=False),
    Column("token_hash", Text, nullable=False),
    # CHECK (approval_mode IN ('ask', 'full')) lives in 0013.
    Column("approval_mode", Text, nullable=False, server_default="ask"),
    Column("description", Text),
    Column("status", Text, nullable=False, server_default="active"),
    Column("paired_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("last_seen_at", DateTime(timezone=True)),
    Column("revoked_at", DateTime(timezone=True)),
    Column("capabilities", Text),
    Column("revoke_reason", Text),
    Column("settings_revision", BigInteger, nullable=False, server_default="0"),
    UniqueConstraint("user_id", "name", name="devices_user_name_uidx"),
)

device_audit_log_table = Table(
    "device_audit_log",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("device_id", Text, ForeignKey("devices.id", ondelete="CASCADE"), nullable=False),
    Column("user_id", Text, nullable=False),
    Column("agent_id", Text),
    Column("conversation_id", Text),
    Column("invocation_id", Text, nullable=False),
    Column("action", Text, nullable=False),
    Column("command", Text, nullable=False),
    Column("working_dir", Text),
    Column("approval_mode", Text, nullable=False),
    Column("decision", Text, nullable=False),
    Column("decision_reason", Text),
    Column("issued_at", DateTime(timezone=True), nullable=False),
    Column("started_at", DateTime(timezone=True)),
    Column("finished_at", DateTime(timezone=True)),
    Column("exit_code", Integer),
    Column("duration_ms", Integer),
    Column("stdout_sha256", CHAR(64)),
    Column("stderr_sha256", CHAR(64)),
    Column("stdout_bytes", Integer),
    Column("stderr_bytes", Integer),
    Column("error", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

device_auto_approve_patterns_table = Table(
    "device_auto_approve_patterns",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("device_id", Text, ForeignKey("devices.id", ondelete="CASCADE"), nullable=False),
    Column("user_id", Text, nullable=False),
    Column("pattern", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("device_id", "user_id", "pattern", name="device_auto_approve_uidx"),
)

# --- Personal access tokens (migration 0032) --------------------------------
# Scoped user-level API credentials. Only the SHA-256 of the secret is stored.

personal_access_tokens_table = Table(
    "personal_access_tokens",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("user_id", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("token_hash", Text, nullable=False),
    Column("token_prefix", Text, nullable=False),
    Column("scopes", ARRAY(Text), nullable=False, server_default="{}"),
    Column("resource_filter", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("status", Text, nullable=False, server_default="active"),
    Column("expires_at", DateTime(timezone=True)),
    Column("last_used_at", DateTime(timezone=True)),
    Column("last_used_ip", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("regenerated_at", DateTime(timezone=True)),
    Column("revoked_at", DateTime(timezone=True)),
    Column("revoke_reason", Text),
    CheckConstraint("status IN ('active', 'revoked')", name="personal_access_tokens_status_check"),
)

Index(
    "personal_access_tokens_hash_uidx",
    personal_access_tokens_table.c.token_hash,
    unique=True,
)
Index(
    "personal_access_tokens_user_name_uidx",
    personal_access_tokens_table.c.user_id,
    personal_access_tokens_table.c.name,
    unique=True,
    postgresql_where=personal_access_tokens_table.c.status == "active",
)
Index(
    "personal_access_tokens_user_idx",
    personal_access_tokens_table.c.user_id,
    personal_access_tokens_table.c.created_at.desc(),
)

# --- Usage quotas (migration 0033) ------------------------------------------
# Admin-set limits at three layers: instance (``subject_id`` NULL), team
# per-member allowance (``teams.id``) and user override (auth ``sub``). Per
# budget a row sets a limit, marks it unlimited, or defers to the next layer.

quota_policies_table = Table(
    "quota_policies",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("scope", Text, nullable=False),
    Column("subject_id", Text),
    Column("bucket", Text, nullable=False, server_default="all"),
    Column("token_limit", BigInteger),
    Column("token_unlimited", Boolean, nullable=False, server_default="false"),
    # Widened from (12, 4) in ``0071_cost_limit_precision``: the scale of ``token_usage.cost``.
    Column("cost_limit_usd", Numeric(16, 8)),
    Column("cost_unlimited", Boolean, nullable=False, server_default="false"),
    Column("enabled", Boolean, nullable=False, server_default="true"),
    Column("note", Text),
    Column("created_by", Text),
    Column("updated_by", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint("scope IN ('instance', 'team', 'user')", name="quota_policies_scope_check"),
    CheckConstraint("bucket IN ('all', 'direct', 'agent')", name="quota_policies_bucket_check"),
    CheckConstraint("token_limit >= 0", name="quota_policies_token_limit_check"),
    CheckConstraint("cost_limit_usd >= 0", name="quota_policies_cost_limit_check"),
    CheckConstraint("(scope = 'instance') = (subject_id IS NULL)", name="quota_policies_subject_chk"),
    CheckConstraint("NOT (token_unlimited AND token_limit IS NOT NULL)", name="quota_policies_token_chk"),
    CheckConstraint("NOT (cost_unlimited AND cost_limit_usd IS NOT NULL)", name="quota_policies_cost_chk"),
)

Index(
    "quota_policies_subject_uidx",
    quota_policies_table.c.scope,
    func.coalesce(quota_policies_table.c.subject_id, ""),
    quota_policies_table.c.bucket,
    unique=True,
)


# --- Background jobs and conversation wakes (migration 0047) ----------------
# A tool call a turn handed off, and the queue of events that resume a
# conversation (a finished job, later monitors, trigger and approval links).

background_jobs_table = Table(
    "background_jobs",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("user_id", Text, nullable=False),
    Column("conversation_id", UUID(as_uuid=True), ForeignKey("conversations.id", ondelete="CASCADE")),
    Column("workflow_run_id", UUID(as_uuid=True)),
    Column("origin_message_id", UUID(as_uuid=True)),
    # The turn-scoped call key (``<message_id>:<call_id>``), as in tool_call_attempts.
    Column("tool_call_id", Text),
    Column("agent_id", UUID(as_uuid=True)),
    Column("tool_name", Text, nullable=False),
    Column("action_name", Text, nullable=False),
    Column("kind", Text, nullable=False, server_default="tool_call"),
    Column("args", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("status", Text, nullable=False, server_default="working"),
    Column("status_message", Text),
    Column("progress", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("output_tail", Text),
    Column("result", JSONB),
    Column("error", JSONB),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("started_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("last_updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("finished_at", DateTime(timezone=True)),
    Column("deadline_at", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True)),
    Column("runner", Text, nullable=False, server_default="inprocess"),
    Column("lease_owner", Text),
    Column("heartbeat_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("attempts", Integer, nullable=False, server_default="0"),
    Column("cancel_requested_at", DateTime(timezone=True)),
    Column("auto_resume", Boolean, nullable=False, server_default="true"),
    Column("delivery_state", Text, nullable=False, server_default="pending"),
    Column("delivered_at", DateTime(timezone=True)),
    Column("followup_message_id", UUID(as_uuid=True)),
    Column("watch", JSONB),
    Column("external", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    CheckConstraint(
        "kind IN ('tool_call', 'code_exec', 'mcp_task', 'monitor_tick')", name="background_jobs_kind_chk"
    ),
    CheckConstraint(
        "status IN ('working', 'completed', 'failed', 'cancelled', 'lost')", name="background_jobs_status_chk"
    ),
    CheckConstraint(
        "runner IN ('inprocess', 'celery', 'sandbox', 'mcp', 'device')", name="background_jobs_runner_chk"
    ),
    CheckConstraint(
        "delivery_state IN ('pending', 'claimed_by_poll', 'resumed', 'folded', 'suppressed', 'failed')",
        name="background_jobs_delivery_state_chk",
    ),
    UniqueConstraint("conversation_id", "tool_call_id", name="background_jobs_conversation_call_uidx"),
)

Index("background_jobs_user_status_idx", background_jobs_table.c.user_id, background_jobs_table.c.status)
Index("background_jobs_conversation_idx", background_jobs_table.c.conversation_id)
Index("background_jobs_status_heartbeat_idx", background_jobs_table.c.status, background_jobs_table.c.heartbeat_at)

conversation_wakes_table = Table(
    "conversation_wakes",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("user_id", Text, nullable=False),
    Column(
        "conversation_id",
        UUID(as_uuid=True),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("source", Text, nullable=False),
    Column("ref_id", Text),
    Column("title", Text, nullable=False, server_default=""),
    Column("body", Text, nullable=False, server_default=""),
    Column("payload", JSONB),
    Column("dedupe_key", Text, nullable=False),
    Column("status", Text, nullable=False, server_default="pending"),
    Column("attempts", Integer, nullable=False, server_default="0"),
    Column("error", Text),
    Column("message_id", UUID(as_uuid=True)),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("claimed_at", DateTime(timezone=True)),
    Column("delivered_at", DateTime(timezone=True)),
    CheckConstraint(
        "source IN ('job', 'monitor', 'monitor_paused', 'monitor_expired', 'trigger', 'approval', 'lost', "
        "'continuation')",
        name="conversation_wakes_source_chk",
    ),
    CheckConstraint(
        "status IN ('pending', 'claimed', 'delivered', 'folded', 'suppressed', 'superseded', 'failed')",
        name="conversation_wakes_status_chk",
    ),
    UniqueConstraint("dedupe_key", name="conversation_wakes_dedupe_uidx"),
)

Index(
    "conversation_wakes_conversation_status_idx",
    conversation_wakes_table.c.conversation_id,
    conversation_wakes_table.c.status,
)
Index("conversation_wakes_status_created_idx", conversation_wakes_table.c.status, conversation_wakes_table.c.created_at)


# --- Monitors, trigger links and their hits (migration 0048) ----------------
# A monitor is a ``schedules`` row (trigger_type 'monitor'); this side table
# holds what only a monitor needs. Trigger links are the public webhook and
# approval links that feed a monitor; only the token's sha256 is stored.

monitors_table = Table(
    "monitors",
    metadata,
    Column(
        "schedule_id",
        UUID(as_uuid=True),
        ForeignKey("schedules.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("user_id", Text, nullable=False),
    Column(
        "conversation_id",
        UUID(as_uuid=True),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("agent_id", UUID(as_uuid=True)),
    Column("description", Text, nullable=False),
    Column("source_type", Text, nullable=False),
    Column("monitor_spec", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("monitor_state", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("approval", JSONB),
    Column("interval_seconds", Integer),
    Column("check_count", Integer, nullable=False, server_default="0"),
    Column("wake_count", Integer, nullable=False, server_default="0"),
    Column("max_wakes", Integer, nullable=False, server_default="1"),
    Column("judge_tokens", Integer, nullable=False, server_default="0"),
    Column("last_checked_at", DateTime(timezone=True)),
    Column("last_changed_at", DateTime(timezone=True)),
    Column("last_woken_at", DateTime(timezone=True)),
    Column("last_error", Text),
    Column("unreachable_since", DateTime(timezone=True)),
    Column("paused_reason", Text),
    Column("paused_kind", Text),
    Column("tick_started_at", DateTime(timezone=True)),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint(
        "source_type IN ('webpage', 'tool', 'ingest', 'webhook', 'approval')", name="monitors_source_type_chk"
    ),
)

Index("monitors_user_idx", monitors_table.c.user_id, monitors_table.c.source_type)
Index("monitors_conversation_idx", monitors_table.c.conversation_id)

trigger_links_table = Table(
    "trigger_links",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("monitor_id", UUID(as_uuid=True), ForeignKey("schedules.id", ondelete="CASCADE"), nullable=False),
    Column("user_id", Text, nullable=False),
    Column(
        "conversation_id",
        UUID(as_uuid=True),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("token_hash", Text, nullable=False),
    Column("kind", Text, nullable=False),
    Column("secret_encrypted", Text),
    Column("signature_scheme", Text, nullable=False, server_default="none"),
    Column("approval_spec", JSONB),
    Column("decision", JSONB),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("max_hits", Integer, nullable=False, server_default="1"),
    Column("hit_count", Integer, nullable=False, server_default="0"),
    Column("last_hit_at", DateTime(timezone=True)),
    Column("revoked_at", DateTime(timezone=True)),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("ref", Text),
    Column("expose_secret", Boolean, nullable=False, server_default=text("false")),
    Column("allow_get", Boolean, nullable=False, server_default=text("false")),
    Column("signature_header", Text),
    CheckConstraint("kind IN ('webhook', 'approval')", name="trigger_links_kind_chk"),
    CheckConstraint(
        "signature_scheme IN ('none', 'standard_webhooks', 'github', 'hmac_sha256', 'stripe', 'slack', "
        "'header_token', 'bearer')",
        name="trigger_links_signature_scheme_chk",
    ),
    UniqueConstraint("token_hash", name="trigger_links_token_hash_uidx"),
)

Index("trigger_links_monitor_idx", trigger_links_table.c.monitor_id)
Index(
    "trigger_links_exposed_idx",
    trigger_links_table.c.user_id,
    postgresql_where=trigger_links_table.c.expose_secret,
)
Index(
    "trigger_links_user_ref_uidx",
    trigger_links_table.c.user_id,
    trigger_links_table.c.ref,
    unique=True,
    postgresql_where=trigger_links_table.c.ref.isnot(None),
)

trigger_hits_table = Table(
    "trigger_hits",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("link_id", UUID(as_uuid=True), ForeignKey("trigger_links.id", ondelete="CASCADE"), nullable=False),
    Column("dedupe_key", Text, nullable=False),
    Column("payload", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("status", Text, nullable=False, server_default="pending"),
    Column("error", Text),
    Column("received_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("processed_at", DateTime(timezone=True)),
    CheckConstraint(
        "status IN ('pending', 'processed', 'ignored', 'failed')", name="trigger_hits_status_chk"
    ),
    UniqueConstraint("link_id", "dedupe_key", name="trigger_hits_link_dedupe_uidx"),
)

Index("trigger_hits_received_idx", trigger_hits_table.c.received_at)

# --- Monitor events (migration 0050) -----------------------------------------
# An ingest event a monitor watches, stored before its task is queued so a lost
# task can be queued again; settled like a trigger hit.
monitor_events_table = Table(
    "monitor_events",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("monitor_id", UUID(as_uuid=True), ForeignKey("schedules.id", ondelete="CASCADE"), nullable=False),
    Column("dedupe_key", Text, nullable=False),
    Column("payload", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("status", Text, nullable=False, server_default="pending"),
    Column("attempts", Integer, nullable=False, server_default="0"),
    Column("error", Text),
    Column("received_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("processed_at", DateTime(timezone=True)),
    CheckConstraint(
        "status IN ('pending', 'processed', 'ignored', 'failed')", name="monitor_events_status_chk"
    ),
    UniqueConstraint("monitor_id", "dedupe_key", name="monitor_events_monitor_dedupe_uidx"),
)

Index("monitor_events_status_received_idx", monitor_events_table.c.status, monitor_events_table.c.received_at)

# --- Web Push subscriptions (migration 0049) ---------------------------------
# One browser's push subscription: the push service endpoint and the keys the
# payload is encrypted with. The endpoint is unique; re-registering it moves it.

push_subscriptions_table = Table(
    "push_subscriptions",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()),
    Column("user_id", Text, nullable=False),
    Column("endpoint", Text, nullable=False),
    Column("p256dh", Text, nullable=False),
    Column("auth", Text, nullable=False),
    Column("user_agent", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("last_success_at", DateTime(timezone=True)),
    Column("last_failure_at", DateTime(timezone=True)),
    Column("failure_count", Integer, nullable=False, server_default="0"),
    UniqueConstraint("endpoint", name="push_subscriptions_endpoint_uidx"),
)

Index("push_subscriptions_user_idx", push_subscriptions_table.c.user_id)

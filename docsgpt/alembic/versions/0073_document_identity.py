"""0073 document identity — a catalog of the original documents each source holds.

* ``source_documents``: one row per document of a source, its current
  revision only. ``id`` is derived from the source and the document's key
  (``docsgpt.storage.db.document_identity.document_id``: UUIDv5 of
  ``"<source id>:<doc_key>"``), so a sync, a rebuild or a re-ingest writes
  the same id and no writer has to look it up. ``doc_key`` is the origin's
  identity key (an upload's original relative path, a page's normalised URL,
  ``owner/repo:path``, ``s3://bucket/key``, a provider item id…), unique per
  source. ``path``, ``filename``, ``title`` and ``url`` are four separate
  things. ``media_type``, ``upstream_id``, ``version``, ``origin_*`` and
  ``author`` are upstream facts, NULL when unknown; ``fetched_at`` and
  ``indexed_at`` are ours. ``parse`` holds the parse record; ``custom`` is
  a reserved namespaced object that nothing writes yet.
  ``fetch_failures``, ``last_fetch_error`` and ``fetch_failing_since`` count
  the syncs in a row that could not fetch the document and keep the last
  error, so a document kept after failed fetches can be shown as such; a
  write of the row (its content stored again) clears them.
  Rows go with their source (``ON DELETE CASCADE``). Existing sources get no
  rows here: their documents are catalogued as they are re-indexed, or by
  the stamp pass.

* Graph evidence, where the knowledge graph shares this database (the
  default: ``PGVECTOR_CONNECTION_STRING`` unset). The graph tables are created
  at boot by ``GraphStore.create_schema`` in the pgvector database, so this
  only acts on graph tables that already exist here: it creates
  ``graph_assertions`` (one row per chunk contribution to an entity or a
  relationship; see ``docsgpt/graphrag/schema.py``) and gives every graph table
  a ``source_id`` FK to ``sources`` with ``ON DELETE CASCADE``, deleting the
  rows of sources that no longer exist first. A graph created later, or kept in
  another cluster, gets the same at boot (the FK only where it shares this
  database).

* Wiki revisions: ``wiki_page_revisions`` keeps each page's history (full
  content, the last 50 per page; the writer keeps the cap and collapses one
  agent run's consecutive edits). A delete writes a tombstone revision holding
  the page's last content, so the history has no FK to ``wiki_pages`` and goes
  with the source instead. Each revision names who wrote it (``actor``), the
  channel (``human``, ``agent``, ``api_key``, ``widget``, ``conversion``) and,
  for an agent's write, its agent, conversation and message. Every existing
  page gets its current state as its first revision. ``wiki_pages`` gains
  ``created_by`` and ``origin_documents`` (the documents a converted page was
  made from), and ``updated_via`` is held to the five channels.

The one migration of the document-identity work: later tables of that work
are added to this revision rather than to a new one.

Idempotent both ways; downgrade drops the catalog with the stamp pass's
mark on each source, ``graph_assertions``, the graph FKs (the graph tables
themselves stay), the wiki history and the pages' new columns.

Revision ID: 0073_document_identity
Revises: 0072_source_record
"""

from alembic import op

revision = "0073_document_identity"
down_revision = "0072_source_record"
branch_labels = None
depends_on = None


def _add_constraint(table: str, name: str, definition: str) -> None:
    """Add a named constraint unless the table already has it."""
    op.execute(
        f"""
        DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = '{name}') THEN
                ALTER TABLE {table} ADD CONSTRAINT {name} {definition};
            END IF;
        END $$;
        """
    )


# The stamp pass's mark (``sources.metadata.documents_stamped``) vouches for the catalog's rows: it goes
# with them, so a catalog made again reads as unfinished until the pass has visited each source.
_CLEAR_STAMP_MARK = (
    "UPDATE sources SET metadata = metadata - 'documents_stamped' "
    "WHERE jsonb_typeof(metadata) = 'object' AND metadata ? 'documents_stamped'"
)


def _upgrade_source_documents() -> None:
    """Create ``source_documents`` with its checks, its source FK and the ``updated_at`` trigger."""
    # A mark left by a downgrade that predates clearing it (see ``downgrade``).
    op.execute(
        f"DO $$ BEGIN IF to_regclass('source_documents') IS NULL THEN {_CLEAR_STAMP_MARK}; END IF; END $$"
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS source_documents (
            id                   uuid PRIMARY KEY,
            source_id            uuid NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
            doc_key              text NOT NULL,
            upstream_id          text,
            path                 text,
            filename             text,
            title                text,
            url                  text,
            media_type           text,
            content_hash         text,
            version              text,
            origin_created_at    timestamptz,
            origin_modified_at   timestamptz,
            author               text,
            fetched_at           timestamptz,
            indexed_at           timestamptz,
            parse                jsonb,
            custom               jsonb NOT NULL DEFAULT '{}'::jsonb,
            fetch_failures       integer NOT NULL DEFAULT 0,
            last_fetch_error     text,
            fetch_failing_since  timestamptz,
            created_at           timestamptz NOT NULL DEFAULT now(),
            updated_at           timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    checks = {
        "source_documents_key_chk": "CHECK (doc_key <> '')",
        "source_documents_custom_chk": "CHECK (jsonb_typeof(custom) = 'object')",
        "source_documents_failures_chk": "CHECK (fetch_failures >= 0)",
    }
    for name, definition in checks.items():
        _add_constraint("source_documents", name, definition)
    # One row per document of a source; also the index of a source's rows. Over a hash of the key: a key
    # itself can pass a btree entry's 2,704 bytes (a long upload path), and one such key would fail the
    # whole write. A database migrated before kept the plain UNIQUE (source_id, doc_key); it is replaced.
    op.execute("ALTER TABLE source_documents DROP CONSTRAINT IF EXISTS source_documents_source_key")
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS source_documents_source_key_idx "
        "ON source_documents (source_id, md5(doc_key))"
    )
    op.execute("DROP TRIGGER IF EXISTS source_documents_set_updated_at ON source_documents")
    op.execute(
        "CREATE TRIGGER source_documents_set_updated_at BEFORE UPDATE ON source_documents "
        "FOR EACH ROW WHEN (OLD.* IS DISTINCT FROM NEW.*) EXECUTE FUNCTION set_updated_at()"
    )


def _graph_tables_here() -> bool:
    """Whether the knowledge graph's tables live in this database."""
    bind = op.get_bind()
    return bool(bind.exec_driver_sql(
        "SELECT to_regclass('graph_nodes') IS NOT NULL AND to_regclass('graph_edges') IS NOT NULL"
    ).scalar())


def _upgrade_graph_evidence() -> None:
    """Create ``graph_assertions`` and link every graph table to its source, when the graph is here."""
    if not _graph_tables_here():
        return
    from docsgpt.graphrag.schema import ASSERTIONS_DDL, SOURCE_LINKED_TABLES, link_sources_statement

    for statement in ASSERTIONS_DDL:
        op.execute(statement)
    for table in SOURCE_LINKED_TABLES:
        op.execute(link_sources_statement(table))


def _downgrade_graph_evidence() -> None:
    """Drop the graph FKs and ``graph_assertions``; the graph tables stay as boot made them."""
    from docsgpt.graphrag.schema import SOURCE_LINKED_TABLES, unlink_sources_statement

    for table in SOURCE_LINKED_TABLES:
        op.execute(unlink_sources_statement(table))
    op.execute("DROP TABLE IF EXISTS graph_assertions")


#: The channels a wiki write comes through (decision D30; ``conversion`` is D31).
WIKI_CHANNELS = ("human", "agent", "api_key", "widget", "conversion")
#: What a wiki revision records.
WIKI_ACTIONS = ("create", "edit", "rename", "delete", "restore")


def _sql_list(values: tuple) -> str:
    return ", ".join(f"'{value}'" for value in values)


def _upgrade_wiki_revisions() -> None:
    """Create ``wiki_page_revisions``, add the pages' new columns and checks, and seed each page's first revision."""
    op.execute("ALTER TABLE wiki_pages ADD COLUMN IF NOT EXISTS created_by text")
    op.execute("ALTER TABLE wiki_pages ADD COLUMN IF NOT EXISTS origin_documents jsonb")
    # NOT VALID: a row an older release wrote is left as it is; every write from now on is checked.
    _add_constraint(
        "wiki_pages", "wiki_pages_updated_via_chk",
        f"CHECK (updated_via IS NULL OR updated_via IN ({_sql_list(WIKI_CHANNELS)})) NOT VALID",
    )
    _add_constraint(
        "wiki_pages", "wiki_pages_origin_documents_chk",
        "CHECK (origin_documents IS NULL OR jsonb_typeof(origin_documents) = 'array')",
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS wiki_page_revisions (
            id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            page_id          uuid NOT NULL,
            source_id        uuid NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
            path             text NOT NULL,
            version          integer NOT NULL,
            action           text NOT NULL,
            title            text,
            content          text,
            content_hash     text,
            actor            text,
            channel          text,
            agent_id         uuid REFERENCES agents(id) ON DELETE SET NULL,
            conversation_id  uuid,
            message_id       uuid,
            restored_from    uuid,
            page_created_by  text,
            origin_documents jsonb,
            created_at       timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    # What a restore of a deleted page puts back besides its text: who made the page and what it came from.
    op.execute("ALTER TABLE wiki_page_revisions ADD COLUMN IF NOT EXISTS page_created_by text")
    op.execute("ALTER TABLE wiki_page_revisions ADD COLUMN IF NOT EXISTS origin_documents jsonb")
    checks = {
        # A page's history in order; also its index.
        "wiki_page_revisions_page_version_key": "UNIQUE (page_id, version)",
        "wiki_page_revisions_action_chk": f"CHECK (action IN ({_sql_list(WIKI_ACTIONS)}))",
        "wiki_page_revisions_channel_chk": f"CHECK (channel IS NULL OR channel IN ({_sql_list(WIKI_CHANNELS)}))",
    }
    for name, definition in checks.items():
        _add_constraint("wiki_page_revisions", name, definition)
    op.execute(
        "CREATE INDEX IF NOT EXISTS wiki_page_revisions_source_path_idx ON wiki_page_revisions (source_id, path)"
    )
    # An agent delete sets its revisions' agent_id to NULL, found through this instead of a scan.
    op.execute(
        "CREATE INDEX IF NOT EXISTS wiki_page_revisions_agent_idx ON wiki_page_revisions (agent_id) "
        "WHERE agent_id IS NOT NULL"
    )
    # Each page's state now is its first revision, so the first edit after this can be undone.
    op.execute(
        f"""
        INSERT INTO wiki_page_revisions
            (page_id, source_id, path, version, action, title, content, content_hash, actor, channel, created_at,
             page_created_by, origin_documents)
        SELECT id, source_id, path, version, CASE WHEN version = 1 THEN 'create' ELSE 'edit' END,
               title, content, content_hash, updated_by,
               CASE WHEN updated_via IN ({_sql_list(WIKI_CHANNELS)}) THEN updated_via END, updated_at,
               created_by, origin_documents
        FROM wiki_pages
        ON CONFLICT (page_id, version) DO NOTHING
        """
    )


def _downgrade_wiki_revisions() -> None:
    """Drop the wiki history and the pages' new columns and checks."""
    op.execute("DROP TABLE IF EXISTS wiki_page_revisions")
    op.execute("ALTER TABLE wiki_pages DROP CONSTRAINT IF EXISTS wiki_pages_updated_via_chk")
    op.execute("ALTER TABLE wiki_pages DROP CONSTRAINT IF EXISTS wiki_pages_origin_documents_chk")
    op.execute("ALTER TABLE wiki_pages DROP COLUMN IF EXISTS origin_documents")
    op.execute("ALTER TABLE wiki_pages DROP COLUMN IF EXISTS created_by")


def _upgrade_message_attachments_index() -> None:
    """Index the messages that carry attachments by them, for an attachment's first conversation (M04)."""
    op.execute(
        "CREATE INDEX IF NOT EXISTS conversation_messages_attachments_idx ON conversation_messages "
        "USING gin (attachments) WHERE attachments <> '{}'"
    )


def upgrade() -> None:
    """Create the document catalog, then the graph's evidence and source FKs, then the wiki history."""
    _upgrade_source_documents()
    _upgrade_graph_evidence()
    _upgrade_wiki_revisions()
    _upgrade_message_attachments_index()


def downgrade() -> None:
    """Undo the wiki history and the graph evidence, then drop the document catalog and its trigger."""
    op.execute("DROP INDEX IF EXISTS conversation_messages_attachments_idx")
    _downgrade_wiki_revisions()
    _downgrade_graph_evidence()
    op.execute("DROP TABLE IF EXISTS source_documents")
    op.execute(_CLEAR_STAMP_MARK)

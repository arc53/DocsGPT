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

The one migration of the document-identity work: later tables of that work
(wiki revisions) are added to this revision rather than to a new one.

Idempotent both ways; downgrade drops the catalog, ``graph_assertions`` and the
graph FKs (the graph tables themselves stay).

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


def _upgrade_source_documents() -> None:
    """Create ``source_documents`` with its checks, its source FK and the ``updated_at`` trigger."""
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
        # One row per document of a source; also the index of a source's rows.
        "source_documents_source_key": "UNIQUE (source_id, doc_key)",
        "source_documents_key_chk": "CHECK (doc_key <> '')",
        "source_documents_custom_chk": "CHECK (jsonb_typeof(custom) = 'object')",
        "source_documents_failures_chk": "CHECK (fetch_failures >= 0)",
    }
    for name, definition in checks.items():
        _add_constraint("source_documents", name, definition)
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


def upgrade() -> None:
    """Create the document catalog, then the graph's evidence and source FKs."""
    _upgrade_source_documents()
    _upgrade_graph_evidence()


def downgrade() -> None:
    """Undo the graph evidence, then drop the document catalog (its constraints and trigger go with it)."""
    _downgrade_graph_evidence()
    op.execute("DROP TABLE IF EXISTS source_documents")

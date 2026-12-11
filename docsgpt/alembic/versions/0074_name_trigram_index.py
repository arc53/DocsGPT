"""0074 name trigram index — find a document by its name without reading the whole catalog.

A name filter (``name_contains``) and the automatic name lookup match a word
anywhere in a document's title, file name and path (D41 of the search-by-name
plan): ``LIKE '%word%'`` over the three fields joined by a line break,
lowercased, with the separators space, ``-``, ``_``, ``.``, ``/`` and ``\\``
removed. Without an index that reads every catalog row of the source, about
165 ms per word on a source of 100,000 documents. A GIN ``gin_trgm_ops``
index over that expression answers it in about a millisecond; it is about
5.5 MB per 100,000 documents.

* Creates the ``pg_trgm`` extension unless it is there (since PostgreSQL 13
  it is a trusted extension: a role with CREATE on the database may create
  it, as the first migration needed for pgcrypto and citext).
* Builds ``source_documents_name_trgm_idx`` over :data:`NAME_TEXT`. The
  expression is written out here, as migrations are frozen; the search's
  clause (``docsgpt.retriever.filters.name_text_sql``) must be the same text,
  which a test checks, or the planner does not use the index.

When the extension cannot be created (the server lacks contrib, or the role
may not create it), the upgrade goes on without the index and logs a warning
with the two statements a superuser runs to add it: the search gives the
same answers without it, only slower on a large source. Running this upgrade
again also adds it (``alembic downgrade 0073_document_identity`` then
``upgrade head``; the downgrade only drops this index).

Built ``CONCURRENTLY`` in an autocommit block (following 0045), so the build
never blocks writes to ``source_documents``; an INVALID leftover of a
cancelled build is dropped first. An extension kept in another schema (a
managed service's ``extensions``) is used where it is.

Idempotent both ways; downgrade drops the index and leaves the extension,
which other things may use.

Revision ID: 0074_name_trigram_index
Revises: 0073_document_identity
"""

import logging

from alembic import op

revision = "0074_name_trigram_index"
down_revision = "0073_document_identity"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

EXTENSION = "pg_trgm"
INDEX = "source_documents_name_trgm_idx"

#: The catalog's name text: title, file name and path joined by a line break, lowercased, the separators
#: removed. The same text as ``docsgpt.retriever.filters.name_text_sql()``; every function in it is immutable.
NAME_TEXT = (
    "translate(lower(coalesce(title, '') || chr(10) || coalesce(filename, '') || chr(10) || "
    "coalesce(path, '')), E' -_./\\\\', '')"
)


def _index_sql(opclass: str) -> str:
    """The statement that builds the index with ``opclass`` (``gin_trgm_ops``, schema-qualified where needed)."""
    return f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {INDEX} ON source_documents USING gin (({NAME_TEXT}) {opclass})"


def _scalar(sql: str, **params):
    """One value of ``sql``."""
    from sqlalchemy import text

    return op.get_bind().execute(text(sql), params).scalar()


def _extension_schema():
    """The schema the extension is installed in; None when it is not installed in this database."""
    return _scalar(
        "SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace WHERE e.extname = :name",
        name=EXTENSION,
    )


def _skip(reason: str) -> None:
    """Warn that the index is left out, and say how to add it."""
    logger.warning(
        "Not creating the index %s: %s. Finding a document by its name still works, but reads every "
        "catalog row of a source, which is slow on a source of many thousand documents. To add the index, "
        "connect to this database as a superuser and run: CREATE EXTENSION IF NOT EXISTS %s; then: %s;",
        INDEX, reason, EXTENSION, _index_sql("gin_trgm_ops"),
    )


def _drop_if_invalid() -> None:
    """Drop the index when a previous concurrent build left it INVALID."""
    if _scalar("SELECT NOT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)", name=INDEX):
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX}")


def upgrade() -> None:
    # CONCURRENTLY can't run inside a transaction.
    with op.get_context().autocommit_block():
        schema = _extension_schema()
        if schema is None:
            available = _scalar("SELECT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = :name)",
                                name=EXTENSION)
            if not available:
                _skip(f"the {EXTENSION} extension is not installed on the PostgreSQL server (it is in the "
                      "server's contrib package)")
                return
            # A failure here (no CREATE on the database, an extension a managed service does not allow)
            # must not stop the upgrade: the block catches it, and the check after it decides.
            op.execute(
                f"""
                DO $$ BEGIN
                    CREATE EXTENSION IF NOT EXISTS {EXTENSION};
                EXCEPTION WHEN OTHERS THEN
                    RAISE WARNING 'could not create the {EXTENSION} extension: %', SQLERRM;
                END $$
                """
            )
            schema = _extension_schema()
            if schema is None:
                _skip(f"this role may not create the {EXTENSION} extension")
                return
        opclass = _scalar("SELECT quote_ident(:schema) || '.gin_trgm_ops'", schema=schema)
        _drop_if_invalid()
        op.execute(_index_sql(opclass))


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX}")

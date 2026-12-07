"""Graph-evidence DDL shared by the graph store's boot schema and migration 0073.

The graph tables live in the pgvector database, which ``GraphStore.create_schema``
sets up at boot; that database may be another cluster than the app database
holding ``sources``. Two pieces of the evidence work are therefore written once
here and run from both places:

* ``graph_assertions``: one row per contribution a chunk made to the graph (an
  entity it named, a relationship it stated), with the description and quote
  it gave and what produced it. Node and edge text, weights and chunk lists are
  derived from these rows (``GraphStore._derive_from_assertions``).
* the ``source_id`` foreign key with ``ON DELETE CASCADE`` on every graph
  table, added only where the graph shares the app database. Rows no source
  owns are deleted first, or the constraint could not be validated.

Every statement takes no parameters, so it runs unchanged on a psycopg cursor
and through ``alembic.op.execute``.
"""

from __future__ import annotations

from typing import Tuple

ASSERTIONS_TABLE = "graph_assertions"

#: Every graph table holding a source's rows, in the order the source FK is added.
SOURCE_LINKED_TABLES: Tuple[str, ...] = (
    "graph_nodes",
    "graph_edges",
    "graph_node_chunks",
    "graph_ingest_progress",
    "graph_pending_chunk_remaps",
    ASSERTIONS_TABLE,
)

ASSERTIONS_DDL: Tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS graph_assertions (
        id              UUID PRIMARY KEY,
        source_id       UUID NOT NULL,
        chunk_id        TEXT NOT NULL,
        doc_id          UUID,
        node_id         UUID REFERENCES graph_nodes(id) ON DELETE CASCADE,
        edge_id         UUID REFERENCES graph_edges(id) ON DELETE CASCADE,
        name            TEXT,
        type            TEXT,
        description     TEXT,
        evidence        TEXT,
        weight          REAL,
        model           TEXT,
        provider        TEXT,
        prompt_version  TEXT,
        run_id          TEXT,
        created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT graph_assertions_one_target_chk CHECK ((node_id IS NULL) <> (edge_id IS NULL))
    )
    """,
    "CREATE INDEX IF NOT EXISTS graph_assertions_source_chunk_idx ON graph_assertions (source_id, chunk_id)",
    "CREATE INDEX IF NOT EXISTS graph_assertions_node_idx ON graph_assertions (node_id) WHERE node_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS graph_assertions_edge_idx ON graph_assertions (edge_id) WHERE edge_id IS NOT NULL",
)


def source_fk_name(table: str) -> str:
    """The name of ``table``'s foreign key to ``sources``.

    Args:
        table: One of :data:`SOURCE_LINKED_TABLES`.

    Returns:
        str: ``<table>_source_fk``.

    Raises:
        ValueError: ``table`` is not a graph table.
    """
    if table not in SOURCE_LINKED_TABLES:
        raise ValueError(f"Not a graph table: {table!r}")
    return f"{table}_source_fk"


def source_lock_key(source_id: str) -> str:
    """The advisory-lock key a source's graph writes take turns on.

    Taken as ``pg_advisory_xact_lock(hashtext(key))`` by every graph write of
    the source and by the source's delete, whose cascade must not meet a graph
    write half done. Advisory locks are per database, so where the graph lives
    in another database the delete's lock meets no writer and costs nothing.

    Args:
        source_id: The source.

    Returns:
        str: ``graphrag:source:<source_id>``.
    """
    return f"graphrag:source:{source_id}"


def link_sources_statement(table: str) -> str:
    """Add ``table``'s cascading source FK, deleting the rows no source owns first.

    A no-op when the table or ``sources`` is missing, or the key is already
    there. Both tables are locked against writes first, so neither a build
    writing an orphan nor a source delete can slip in between the sweep and
    the constraint's validation.

    Args:
        table: One of :data:`SOURCE_LINKED_TABLES`.

    Returns:
        str: A ``DO`` block.
    """
    name = source_fk_name(table)
    return f"""
    DO $$ BEGIN
        IF to_regclass('sources') IS NOT NULL AND to_regclass('{table}') IS NOT NULL THEN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = '{name}' AND conrelid = to_regclass('{table}')
            ) THEN
                LOCK TABLE sources, {table} IN SHARE ROW EXCLUSIVE MODE;
                DELETE FROM {table} g WHERE NOT EXISTS (SELECT 1 FROM sources s WHERE s.id = g.source_id);
                ALTER TABLE {table} ADD CONSTRAINT {name}
                    FOREIGN KEY (source_id) REFERENCES sources(id) ON DELETE CASCADE;
            END IF;
        END IF;
    END $$;
    """


def unlink_sources_statement(table: str) -> str:
    """Drop ``table``'s source FK; a no-op when the table or the key is missing.

    Args:
        table: One of :data:`SOURCE_LINKED_TABLES`.

    Returns:
        str: A ``DO`` block.
    """
    name = source_fk_name(table)
    return f"""
    DO $$ BEGIN
        IF to_regclass('{table}') IS NOT NULL THEN
            ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name};
        END IF;
    END $$;
    """


def sources_linked_query() -> str:
    """A query answering whether every graph table carries its source FK.

    Each key must sit on the graph table this connection resolves and be a
    cascading foreign key to the ``sources`` it resolves: constraint names are
    unique only per table, so a key of the same name elsewhere (another
    schema's graph) says nothing about these tables.

    Returns:
        str: ``SELECT <bool>``.
    """
    checks = " AND ".join(
        f"EXISTS (SELECT 1 FROM pg_constraint WHERE conname = '{source_fk_name(table)}' "
        f"AND conrelid = to_regclass('{table}') AND contype = 'f' "
        "AND confrelid = to_regclass('sources') AND confdeltype = 'c')"
        for table in SOURCE_LINKED_TABLES
    )
    return f"SELECT {checks}"

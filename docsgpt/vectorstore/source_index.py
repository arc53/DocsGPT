"""Per-source HNSW indexes on the pgvector table: one partial index for each large source.

Without a vector index, a source's dense search reads every one of its rows,
which for a source of tens of thousands of chunks costs seconds once its pages
are out of memory. One index over every source does not help a small source:
the source filter runs after the index has picked its candidates. So each
source of at least ``PGVECTOR_SOURCE_INDEX_MIN_ROWS`` chunks (off by default)
gets a partial HNSW index of its own (``WHERE source_id = '<id>'``), which its
search uses (the search runs unprepared, so its plan can match the predicate).
Search through it is approximate nearest-neighbour search: faster on a large
source, no longer exact.

:func:`reconcile_source_indexes`, a phase of the ``index-lexical`` sweep,
builds the missing ones, the biggest source first and one a call, with
``CREATE INDEX CONCURRENTLY``, and drops the ones it made for sources deleted
or shrunk below half the threshold. An index is recognised by its predicate,
whatever its name, so one made by hand counts as there (and is never
dropped). Nothing is done while the table has an index over every source, and
nothing is built while the database's HNSW search settings would make the index
return fewer rows than a search asks for, or return them out of order.
"""

from __future__ import annotations

import logging
import math
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from docsgpt.core.settings import settings

logger = logging.getLogger(__name__)

#: The graph's links per node and its build-time candidate list (pgvector's ``m`` and ``ef_construction``).
SOURCE_INDEX_M = 16
SOURCE_INDEX_EF_CONSTRUCTION = 128

#: A source's index is dropped below this share of ``PGVECTOR_SOURCE_INDEX_MIN_ROWS``, so a source near
#: the threshold is not built and dropped by turns.
DROP_RATIO = 0.5

#: Rows a hybrid search asks the dense search for (``lexical_rank.CANDIDATES``). Below it, without
#: iterative scan, an HNSW index returns fewer rows than asked and the search runs again exactly, so an
#: index would only make that source slower: none is built until the settings allow it
#: (:func:`search_settings_problem`).
SEARCH_ROWS = 80

#: A source id that may appear in an index predicate: it is written into the statement as a literal.
_SAFE_SOURCE_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")

#: The predicate of a one-source index as ``pg_get_expr`` prints it.
_PREDICATE = re.compile(r"^\(?source_id = '((?:[^']|'')*)'(?:::text)?\)?$")

#: Bytes per row an HNSW build holds in memory besides the vector: the node's neighbour lists and overhead.
#: Measured: 768-dimension rows outgrow 68 MB at about 18,800 rows, about 3.6 KB a row.
_BUILD_BYTES_PER_ROW = 16 * SOURCE_INDEX_M + 256


def source_index_name(source_id: str, table_name: str = "documents") -> str:
    """The name this sweep gives a source's index: ``{table}_embedding_hnsw_src_{md5(source_id)[:12]}``."""
    import hashlib

    digest = hashlib.md5(str(source_id).encode(), usedforsecurity=False).hexdigest()[:12]
    return f"{table_name}_embedding_hnsw_src_{digest}"


def predicate_source(predicate: Optional[str]) -> Optional[str]:
    """The source a partial index's predicate selects alone, or None for any other predicate.

    Args:
        predicate: ``pg_get_expr(indpred, indrelid)``, e.g. ``(source_id = 'abc'::text)``.

    Returns:
        str | None: The source id.
    """
    found = _PREDICATE.match((predicate or "").strip())
    return found.group(1).replace("''", "'") if found else None


def build_memory_mb(rows: int, dimension: int, ceiling_mb: int, current_mb: float) -> Optional[int]:
    """The ``maintenance_work_mem`` to build a source's index with, in MB; None to leave the server's.

    What the graph of ``rows`` vectors of ``dimension`` takes in memory, plus a
    fifth, at most ``ceiling_mb``. A build whose graph outgrows the setting
    goes on much slower, on disk.

    Args:
        rows: The source's rows.
        dimension: The vector width.
        ceiling_mb: ``PGVECTOR_SOURCE_INDEX_BUILD_MEMORY_MB``; 0 leaves the server's setting.
        current_mb: The server's setting.

    Returns:
        int | None: The setting to use, or None when the server's is enough (or the ceiling is 0).
    """
    if ceiling_mb <= 0:
        return None
    needed = math.ceil(rows * (4 * max(1, dimension) + _BUILD_BYTES_PER_ROW) * 1.2 / (1024 * 1024))
    wanted = min(needed, ceiling_mb)
    return wanted if wanted > current_mb else None


def _vector_indexes(cursor: Any, table_name: str, vector_column: str) -> List[Tuple[str, str, Optional[str], bool]]:
    """Every HNSW or IVFFlat index on the table's vector column: ``(name, method, predicate, valid)``."""
    cursor.execute(
        "SELECT c.relname, am.amname, pg_get_expr(i.indpred, i.indrelid), i.indisvalid "
        "FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_am am ON am.oid = c.relam "
        "WHERE i.indrelid = to_regclass(%s) AND am.amname IN ('hnsw', 'ivfflat') "
        "AND EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid = i.indrelid AND a.attname = %s "
        "AND a.attnum = ANY(i.indkey));",
        (table_name, vector_column),
    )
    return [(str(name), str(method), predicate, bool(valid)) for name, method, predicate, valid in cursor.fetchall()]


def search_settings_problem(ef_search: Any, iterative_scan: Any) -> Optional[str]:
    """Why HNSW search with these settings would not return a search's k rows in exact order, or None.

    With ``hnsw.iterative_scan = strict_order`` the index keeps scanning, in
    order, until it has the rows asked for. Without iterative scan it returns
    at most ``hnsw.ef_search`` rows, so fewer than a hybrid search's
    :data:`SEARCH_ROWS` makes the search run again without the index, slowly.
    ``relaxed_order`` may return rows out of distance order, which the search
    relies on.

    Args:
        ef_search: ``hnsw.ef_search`` as the database sets it (None: pgvector's default, 40).
        iterative_scan: ``hnsw.iterative_scan`` (None: off, or a pgvector before 0.8).

    Returns:
        str | None: The problem, worded for a log or a report.
    """
    try:
        ef = int(ef_search)
    except (TypeError, ValueError):
        ef = 40
    iterative = (str(iterative_scan or "off")).strip() or "off"
    if iterative == "strict_order":
        return None
    if iterative == "relaxed_order":
        return "hnsw.iterative_scan is relaxed_order, which may return rows out of order; use strict_order"
    if ef < SEARCH_ROWS:
        return f"hnsw.ef_search is {ef}, below the {SEARCH_ROWS} rows a hybrid search asks for, and " \
               "hnsw.iterative_scan is off"
    return None


def _search_settings_problem(cursor: Any) -> Optional[str]:
    """:func:`search_settings_problem` of the database's settings, as a new session reads them."""
    cursor.execute("SELECT current_setting('hnsw.ef_search', true), current_setting('hnsw.iterative_scan', true);")
    ef_search, iterative = cursor.fetchone() or (None, None)
    return search_settings_problem(ef_search, iterative)


def _building_elsewhere(cursor: Any, table_name: str) -> bool:
    """Whether another backend is building an index on the table (its invalid index is then not a failure)."""
    cursor.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_stat_progress_create_index "
        "WHERE relid = to_regclass(%s) AND pid <> pg_backend_pid());",
        (table_name,),
    )
    row = cursor.fetchone()
    return bool(row and row[0])


def reconcile_source_indexes(
    *,
    min_rows: Optional[int] = None,
    chunk_counts: Optional[Dict[str, int]] = None,
    connection_string: Optional[str] = None,
    table_name: str = "documents",
    vector_column: str = "embedding",
) -> Optional[Dict[str, Any]]:
    """Build or drop per-source HNSW indexes so each source of ``min_rows`` vectors or more has one.

    An index already on a source, found by its predicate whatever its name,
    counts as that source's. Only an index this sweep made (its name is
    :func:`source_index_name`) is ever dropped: when its source is gone or
    below ``min_rows * DROP_RATIO``, or when it is the invalid leftover of a
    failed build. Then the missing index of the biggest source is built, one
    per call, concurrently, while the database's search settings keep HNSW
    search exact in order (:func:`search_settings_problem`). The whole of it,
    from reading the indexes to the build, runs under one Redis lock per
    table, so two sweeps never act on each other's half-made index.

    Args:
        min_rows: The threshold; ``PGVECTOR_SOURCE_INDEX_MIN_ROWS`` when None, 0 or less does nothing.
        chunk_counts: ``{source_id: chunks with a vector}`` when the sweep has counted them already.
        connection_string: The vectors database; defaults like ``PGVectorStore``.
        table_name: The vectors table.
        vector_column: Its vector column.

    Returns:
        dict | None: ``built``, ``dropped`` and ``skipped`` (with the reason);
        None when it is turned off.
    """
    if min_rows is None:
        min_rows = settings.PGVECTOR_SOURCE_INDEX_MIN_ROWS
    if not isinstance(min_rows, int) or min_rows <= 0:
        return None
    import psycopg
    from psycopg import sql

    from docsgpt.vectorstore.index_lock import SourceBusy, source_vector_index_lock
    from docsgpt.vectorstore.pgvector import _vectors_dsn

    dsn = _vectors_dsn(connection_string, "index pgvector sources")
    report: Dict[str, Any] = {"built": [], "dropped": [], "skipped": []}
    with psycopg.connect(dsn, autocommit=True) as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT to_regclass(%s) IS NOT NULL, EXISTS (SELECT 1 FROM pg_am WHERE amname = 'hnsw');",
                           (table_name,))
            has_table, has_hnsw = cursor.fetchone()
            if not has_table or not has_hnsw:
                report["skipped"].append("no vectors table" if not has_table else "pgvector has no HNSW")
                return report
            # Held from the catalog read through every drop and the build: another sweep's build can't
            # finish between this one's read of an index as invalid and its drop of it.
            try:
                with source_vector_index_lock(table_name):
                    indexes = _vector_indexes(cursor, table_name, vector_column)
                    if any(predicate is None for _, _, predicate, _ in indexes):
                        report["skipped"].append("the table has an index over every source")
                        return report
                    actual: Dict[str, Tuple[str, str, bool]] = {}
                    for name, method, predicate, valid in indexes:
                        source_id = predicate_source(predicate)
                        if source_id is not None:
                            actual.setdefault(source_id, (name, method, valid))
                    # Rows with a vector: a source whose rows have none would get an empty index.
                    if chunk_counts is None:
                        cursor.execute(
                            sql.SQL("SELECT source_id, count({}) FROM {} GROUP BY source_id;").format(
                                sql.Identifier(vector_column), sql.Identifier(table_name),
                            )
                        )
                        counts = {str(source_id): int(count) for source_id, count in cursor.fetchall()}
                    else:
                        counts = dict(chunk_counts)

                    building = None
                    for source_id, (name, method, valid) in sorted(actual.items()):
                        # One this sweep did not make (by hand, another name) is never dropped here.
                        if name != source_index_name(source_id, table_name):
                            continue
                        if counts.get(source_id, 0) >= min_rows * DROP_RATIO and valid:
                            continue
                        if not valid:
                            building = _building_elsewhere(cursor, table_name) if building is None else building
                            if building:
                                continue
                        cursor.execute(sql.SQL("DROP INDEX CONCURRENTLY IF EXISTS {};").format(sql.Identifier(name)))
                        report["dropped"].append(name)
                        actual.pop(source_id)
                        logger.info("%s dropped (source %s has %d rows)", name, source_id, counts.get(source_id, 0))

                    missing = sorted(
                        (source_id for source_id, count in counts.items() if count >= min_rows and source_id not in actual),
                        key=lambda source_id: (-counts[source_id], source_id),
                    )
                    unsafe = [source_id for source_id in missing if not _SAFE_SOURCE_ID.match(source_id)]
                    if unsafe:
                        report["skipped"].append(f"{len(unsafe)} source ids that can't be written into a predicate")
                    missing = [source_id for source_id in missing if _SAFE_SOURCE_ID.match(source_id)]
                    if not missing:
                        return report
                    problem = _search_settings_problem(cursor)
                    if problem:
                        report["skipped"].append(f"{problem}; no index is built (see docsgpt doctor)")
                        return report
                    if _building_elsewhere(cursor, table_name):
                        report["skipped"].append("another index of the table is being built")
                        return report
                    source_id = missing[0]
                    report["built"].append(
                        _build(dsn, cursor, conn, table_name, vector_column, source_id, counts[source_id])
                    )
            except SourceBusy:
                report["skipped"].append("another process is building one")
    return report


def _build_connection(dsn: str, memory_mb: int) -> Any:
    """A connection of its own whose session starts with ``maintenance_work_mem`` raised, or None.

    The setting is a startup option of that connection, never a ``SET``: a
    ``SET`` through a transaction pooler stays on whichever server connection
    took it, for other clients to inherit, and its ``RESET`` may reach another.
    A pooler that refuses the option (PgBouncer without it in
    ``ignore_startup_parameters``) gives None, and the build runs with the
    server's own setting; one that drops it does the same without saying.

    Args:
        dsn: The vectors database.
        memory_mb: The setting, in MB.

    Returns:
        psycopg.Connection | None: An autocommit connection, which the caller closes.
    """
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    try:
        existing = str(conninfo_to_dict(dsn).get("options") or "")
        options = f"{existing} -c maintenance_work_mem={int(memory_mb)}MB".strip()
        return psycopg.connect(make_conninfo(dsn, options=options), autocommit=True)
    except Exception:
        logger.info("could not raise maintenance_work_mem for the build (a pooler?); building with the server's")
        return None


def _build(dsn: str, cursor: Any, conn: Any, table_name: str, vector_column: str, source_id: str, rows: int) -> str:
    """Build one source's index concurrently, with more build memory when it needs it; returns its name."""
    from psycopg import sql

    from docsgpt.vectorstore.pgvector import PGVectorStore

    name = source_index_name(source_id, table_name)
    dimension = PGVectorStore.table_dimension(conn, table_name, vector_column) or 0
    cursor.execute("SELECT pg_size_bytes(current_setting('maintenance_work_mem')) / (1024.0 * 1024.0);")
    current_mb = float(cursor.fetchone()[0] or 0)
    memory = build_memory_mb(rows, dimension, int(settings.PGVECTOR_SOURCE_INDEX_BUILD_MEMORY_MB or 0), current_mb)
    builder = _build_connection(dsn, memory) if memory is not None else None
    statement = sql.SQL(
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS {} ON {} USING hnsw ({} vector_cosine_ops) "
        "WITH (m = {}, ef_construction = {}) WHERE source_id = {};"
    ).format(
        sql.Identifier(name), sql.Identifier(table_name), sql.Identifier(vector_column),
        sql.Literal(SOURCE_INDEX_M), sql.Literal(SOURCE_INDEX_EF_CONSTRUCTION), sql.Literal(source_id),
    )
    logger.info("%s: building it concurrently for source %s (%d rows)", name, source_id, rows)
    started = time.monotonic()
    try:
        if builder is not None:
            builder.execute(statement)
        else:
            cursor.execute(statement)
    finally:
        if builder is not None:
            builder.close()
    logger.info("%s: built in %.1f s", name, time.monotonic() - started)
    return name

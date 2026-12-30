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
dropped). Nothing is done while the table has a valid index over every source, and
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

#: How long a source whose index build failed is left out, by how many builds of it in a row have failed (the
#: last for every one after): a build that fails for want of memory fails again at once.
FAILED_BUILD_BACKOFF_SECONDS = (3600, 6 * 3600, 24 * 3600)
#: How long the count of a source's failed builds is kept: past it, the next failure counts as the first.
FAILED_BUILD_MEMORY_SECONDS = 7 * 24 * 3600
_FAILED_BUILD_KEY = "docsgpt:source_index:failed:"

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


#: The database-side lock of a table's per-source index work (``pg_try_advisory_xact_lock`` of its hash).
_DB_LOCK_KEY = "docsgpt:source_index:"


def _database_lock(dsn: str, table_name: str) -> Any:
    """A connection holding the table's per-source index lock in an open transaction, or None when another holds it.

    A transaction-level advisory lock on a connection of its own, held until
    the caller closes it: it serialises the sweeps' catalog reads, drops and
    builds in the database whether Redis is there or not (and through a
    transaction pooler, which keeps a transaction on one server connection).
    In ``READ COMMITTED`` (whatever the default) and sent without parameters
    (the simple query protocol): so the transaction,
    idle while it holds the lock, keeps no snapshot (``backend_xmin``), which
    the concurrent build would otherwise wait for to the end. The server's
    ``idle_in_transaction_session_timeout`` (and ``transaction_timeout``,
    PostgreSQL 17) is turned off for this transaction alone, so a long build
    doesn't lose the lock; a pooler's own idle-transaction timeout can still
    end it, and the drop of an invalid index is checked again right before it.
    It takes a second server connection for the sweep's own statements: a
    pooler that gives the vectors database only one makes the sweep wait
    until the pooler gives up, and the sweep's phase then reports the error.

    Args:
        dsn: The vectors database.
        table_name: The vectors table.

    Returns:
        psycopg.Connection | None: The holding connection, which the caller closes; None when not granted.
    """
    import psycopg
    from psycopg import sql

    holder = psycopg.connect(dsn)
    # READ COMMITTED whatever the database's or role's default: under REPEATABLE READ the transaction would keep
    # its first statement's snapshot, which the concurrent build would wait for while this holds the lock.
    holder.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
    try:
        # ``set_config(..., true)``: for this transaction only (nothing left on a pooled server connection), and
        # only the settings this server has.
        holder.execute(
            "SELECT set_config(name, '0', true) FROM pg_settings "
            "WHERE name IN ('idle_in_transaction_session_timeout', 'transaction_timeout');"
        )
        row = holder.execute(
            sql.SQL("SELECT pg_try_advisory_xact_lock(hashtext({}));").format(sql.Literal(_DB_LOCK_KEY + table_name))
        ).fetchone()
    except Exception:
        holder.close()
        raise
    if not row or row[0] is not True:
        holder.close()
        return None
    return holder


def _still_invalid(cursor: Any, name: str) -> bool:
    """Whether the index is still there and invalid: read again right before it is dropped as a failed build."""
    cursor.execute("SELECT NOT indisvalid FROM pg_index WHERE indexrelid = to_regclass(%s);", (name,))
    row = cursor.fetchone()
    return bool(row and row[0])


def _vectors_now(cursor: Any, table_name: str, vector_column: str, source_id: str) -> int:
    """The source's rows with a vector now (the sweep's count may be from before a purge)."""
    from psycopg import sql

    cursor.execute(
        sql.SQL("SELECT count({}) FROM {} WHERE source_id = %s;").format(
            sql.Identifier(vector_column), sql.Identifier(table_name),
        ),
        (source_id,),
    )
    row = cursor.fetchone()
    return int(row[0] or 0) if row else 0


def _redis() -> Any:
    """The app's Redis client, or None: without it a failed build is tried again at the next tick."""
    try:
        from docsgpt.cache import get_redis_instance

        return get_redis_instance()
    except Exception:
        return None


def _build_settings(min_rows: int) -> str:
    """What a failed build was tried with: a backoff holds only while these are the same."""
    return f"{min_rows}:{SOURCE_INDEX_M}:{SOURCE_INDEX_EF_CONSTRUCTION}:{settings.PGVECTOR_SOURCE_INDEX_BUILD_MEMORY_MB}"


def _failed_key(table_name: str, source_id: str) -> str:
    return f"{_FAILED_BUILD_KEY}{table_name}:{source_id}"


def _backed_off(table_name: str, source_ids: List[str], min_rows: int) -> set:
    """Of ``source_ids``, those whose last build failed within its backoff, under the same settings."""
    client = _redis()
    if client is None or not source_ids:
        return set()
    try:
        values = client.mget([_failed_key(table_name, source_id) for source_id in source_ids])
    except Exception:
        return set()
    now, current = time.time(), _build_settings(min_rows)
    waiting = set()
    for source_id, value in zip(source_ids, values):
        try:
            _, until, tried_with = (value.decode() if isinstance(value, bytes) else str(value)).split("|", 2)
            if tried_with == current and now < float(until):
                waiting.add(source_id)
        except (AttributeError, ValueError):
            continue  # nothing recorded, or a value of another shape: not waiting
    return waiting


def _mark_build_failed(table_name: str, source_id: str, min_rows: int) -> int:
    """Count a failed build of a source and set its backoff; returns how many in a row have failed."""
    client = _redis()
    if client is None:
        return 1
    key, current = _failed_key(table_name, source_id), _build_settings(min_rows)
    try:
        value = client.get(key)
        try:
            count, until, tried_with = (value.decode() if isinstance(value, bytes) else str(value or "0||")).split(
                "|", 2,
            )
            float(until)  # a deadline that does not parse (which _backed_off ignores) makes the record unreadable
            before = max(0, int(count)) if tried_with == current else 0
        except (AttributeError, ValueError):
            before = 0  # a record that does not parse: replaced, counted from this failure
        failures = before + 1
        wait = FAILED_BUILD_BACKOFF_SECONDS[min(failures, len(FAILED_BUILD_BACKOFF_SECONDS)) - 1]
        client.set(key, f"{failures}|{time.time() + wait}|{current}", ex=FAILED_BUILD_MEMORY_SECONDS)
        return failures
    except Exception:
        logger.debug("could not record the failed index build of %s", source_id, exc_info=True)
        return 1


def _clear_build_failed(table_name: str, source_id: str) -> None:
    client = _redis()
    if client is None:
        return
    try:
        client.delete(_failed_key(table_name, source_id))
    except Exception:
        logger.debug("could not clear the failed index build of %s", source_id, exc_info=True)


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
    from reading the indexes to the build, runs under one lock per table in
    the database (:func:`_database_lock`, so without Redis too) and one in
    Redis, so two sweeps never act on each other's half-made index. An
    invalid index counts as its source's only while it is this sweep's own
    (a build under way, or dropped); one made by hand, or an invalid index
    over every source, covers nothing. A build is reported only once the
    catalog holds this source's valid index under its name, and the vectors
    are counted again before a drop or a build.

    Args:
        min_rows: The threshold; ``PGVECTOR_SOURCE_INDEX_MIN_ROWS`` when None, 0 or less does nothing.
        chunk_counts: ``{source_id: chunks with a vector}`` when the sweep has counted them already.
        connection_string: The vectors database; defaults like ``PGVectorStore``.
        table_name: The vectors table.
        vector_column: Its vector column.

    A source whose build failed is left out for a while, longer each time
    it fails again (:data:`FAILED_BUILD_BACKOFF_SECONDS`), as long as the
    threshold and build settings are the ones it failed under; a build that
    succeeds clears it. Kept in Redis (without it, tried again every tick).

    Returns:
        dict | None: ``built``, ``dropped`` and ``skipped`` (with the reason),
        and ``failed`` when a build failed; None when it is turned off.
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
            # finish between this one's read of an index as invalid and its drop of it. In the database (so
            # without Redis too) and in Redis; neither waits.
            holder = _database_lock(dsn, table_name)
            if holder is None:
                report["skipped"].append("another process is building one")
                return report
            try:
                with source_vector_index_lock(table_name):
                    indexes = _vector_indexes(cursor, table_name, vector_column)
                    # Only a valid one: an invalid index over every source (a failed build) covers nothing.
                    if any(predicate is None and valid for _, _, predicate, valid in indexes):
                        report["skipped"].append("the table has an index over every source")
                        return report
                    actual: Dict[str, Tuple[str, str, bool]] = {}
                    # Every index this sweep made, whichever index covers its source: each is checked for a drop.
                    owned: List[Tuple[str, str, bool]] = []
                    # A valid index first: it is the source's, whichever else there is.
                    for name, method, predicate, valid in sorted(indexes, key=lambda index: (not index[3], index[0])):
                        source_id = predicate_source(predicate)
                        if source_id is None:
                            continue
                        mine = name == source_index_name(source_id, table_name)
                        if mine:
                            owned.append((source_id, name, valid))
                        if not valid and not mine:
                            # Another's failed build: no search can use it, and it is not this sweep's to drop.
                            continue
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
                    # One this sweep did not make (by hand, another name) is never dropped here.
                    for source_id, name, valid in sorted(owned):
                        if counts.get(source_id, 0) >= min_rows * DROP_RATIO and valid:
                            continue
                        if valid:
                            # Shrunk or gone by the sweep's count: dropped only if it still is.
                            counts[source_id] = _vectors_now(cursor, table_name, vector_column, source_id)
                            if counts[source_id] >= min_rows * DROP_RATIO:
                                continue
                        if not valid:
                            building = _building_elsewhere(cursor, table_name) if building is None else building
                            # Read again after that check: a build that had just finished left it valid.
                            if building or not _still_invalid(cursor, name):
                                continue
                        cursor.execute(sql.SQL("DROP INDEX CONCURRENTLY IF EXISTS {};").format(sql.Identifier(name)))
                        report["dropped"].append(name)
                        if actual.get(source_id, ("",))[0] == name:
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
                    # A source whose build failed waits out its backoff (1 h, 6 h, then a day), under the same
                    # settings: tried again at every tick, a build that fails for want of memory fails each time.
                    waiting = _backed_off(table_name, missing, min_rows)
                    if waiting:
                        report["skipped"].append(f"{len(waiting)} sources waiting after a failed build")
                    missing = [source_id for source_id in missing if source_id not in waiting]
                    if not missing:
                        return report
                    problem = _search_settings_problem(cursor)
                    if problem:
                        report["skipped"].append(f"{problem}; no index is built (see docsgpt doctor)")
                        return report
                    if _building_elsewhere(cursor, table_name):
                        report["skipped"].append("another index of the table is being built")
                        return report
                    # The biggest that still has the rows (the sweep's count may be from before a purge).
                    source_id = None
                    for candidate in missing:
                        counts[candidate] = _vectors_now(cursor, table_name, vector_column, candidate)
                        if counts[candidate] >= min_rows:
                            source_id = candidate
                            break
                    if source_id is None:
                        return report
                    try:
                        report["built"].append(
                            _build(dsn, cursor, conn, table_name, vector_column, source_id, counts[source_id])
                        )
                    except Exception as exc:
                        # Logged once a failure: the backoff keeps the next ticks from trying (and logging) again.
                        failures = _mark_build_failed(table_name, source_id, min_rows)
                        logger.warning(
                            "%s: the build failed (%s, %d in a row); left out for %d s",
                            source_index_name(source_id, table_name), type(exc).__name__, failures,
                            FAILED_BUILD_BACKOFF_SECONDS[min(failures, len(FAILED_BUILD_BACKOFF_SECONDS)) - 1],
                            exc_info=True,
                        )
                        report["failed"] = [source_index_name(source_id, table_name)]
                        return report
                    _clear_build_failed(table_name, source_id)
            except SourceBusy:
                report["skipped"].append("another process is building one")
            finally:
                holder.close()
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
    # ``IF NOT EXISTS`` does nothing when another relation has the name: only this source's valid index is built.
    found = [
        (method, predicate_source(predicate), valid)
        for index_name, method, predicate, valid in _vector_indexes(cursor, table_name, vector_column)
        if index_name == name
    ]
    if found != [("hnsw", source_id, True)]:
        raise RuntimeError(f"{name} is not this source's valid HNSW index after its build (the name is taken?)")
    logger.info("%s: built in %.1f s", name, time.monotonic() - started)
    return name

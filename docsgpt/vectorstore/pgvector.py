import contextlib
import hashlib
import json
import logging
import math
import re
import time
import uuid
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from psycopg.types.json import Jsonb

from docsgpt.core.settings import settings
from docsgpt.storage.db.document_identity import CHUNK_ORIGIN_FIELD, MANUAL_ORIGIN
from docsgpt.utils import strip_null_bytes
from docsgpt.vectorstore import pgconn
from docsgpt.vectorstore.base import CAPABILITIES, BaseVectorStore, StagedIndexIncomplete, document_field_of
from docsgpt.vectorstore.document_class import Document, LeanDocument
from docsgpt.vectorstore.lexical import (
    LEXICAL_VERSION,
    LexicalStatus,
    document_key,
    lexical_table_name,
    term_rows,
    tsquery_literal,
)

# table name -> IVFFlat ``lists`` (None when the table has no such index)
_IVFFLAT_LISTS_CACHE: Dict[str, Optional[int]] = {}

DEFAULT_EMBEDDING_DIM = 768
# Advisory-lock key shared with the boot hook so concurrent workers serialize DDL.
SCHEMA_LOCK_KEY = "docsgpt:vectors:ddl"

# The connection pools moved to ``docsgpt.vectorstore.pgconn`` so the graph
# store can share them without importing this module. Only the names something
# actually reaches through *this* module stay bound here — same objects, not
# copies: callers and tests read ``pgvector._POOLS``, patch
# ``pgvector._pool_for``, and assert on ``pgvector.DEFAULT_POOL_MAX_SIZE``.
# Anything else belongs to ``pgconn`` alone; re-exporting it here would just be
# a second name to keep in sync.
DEFAULT_POOL_MAX_SIZE = pgconn.DEFAULT_POOL_MAX_SIZE
_POOLS = pgconn._POOLS
_pool_for = pgconn.pool_for

#: How long a source's index status (``lexical_status``) and a term's document
#: frequency (``lexical_df``) are cached in Redis, in seconds. Both are keyed by
#: the source's index generation, which every committed index write moves on
#: (``_bump_generation``), so a write is never hidden behind a cached value.
LEXICAL_STATUS_TTL = 600
LEXICAL_DF_TTL = 6 * 3600
_CACHE_PREFIX = "docsgpt:lexical:"

#: The cosine-distance band the half-precision read of ``lexical_dense`` measures
#: again in full precision. Half precision rounds each component by a relative
#: u = 2**-11; a component below its normal range (2**-14) by at most 2**-25. A
#: copy is kept only when the vector's norm is at least 2**-14 * sqrt(dims)
#: (:func:`dense_copy_sql`), so the error on the vector is at most 2u of its norm,
#: on its unit vector at most 4u, and on the cosine of two such vectors (the row's
#: and the query's) at most 8u = 2**-8, about 3.9e-3. Every row of the exact top k
#: is within twice that of the k-th half-precision distance: 7.8e-3, under this
#: band. (Observed: at most 6.4e-5 over a 64k-chunk source and 67 questions.)
DENSE_BAND = 1e-2

#: Largest finite half-precision value, and the norm per sqrt(dims) below which a
#: vector gets no half-precision copy (see :data:`DENSE_BAND`).
HALF_MAX = 65504.0
HALF_MIN_NORMAL = 2.0 ** -14

#: Widest vector given a half-precision copy (pgvector's ``halfvec`` limit for an index).
DENSE_MAX_DIMENSION = 4000

#: Chunks one slice of the sweep's pass through a source covers (:meth:`PGVectorStore.backfill_side_rows`).
SIDE_SCAN_WINDOW = 10_000

#: How long the sweep's backfill waits for a write that holds a row it is to write: then it stops there, and goes
#: through that slice again at its next tick.
SIDE_LOCK_TIMEOUT = "2s"


class _SideRowsBusy(Exception):
    """A row the backfill is to write was held by a write longer than :data:`SIDE_LOCK_TIMEOUT`."""

#: Seconds a process keeps whether the side tables are there for it to read (made, readable by its role)
#: before it looks again. Only a shortcut: whether a source reads through them is asked in each read itself
#: (:func:`side_ready_sql`), and a table gone since makes the read fail and fall back.
SIDE_TABLE_RECHECK_SECONDS = 300

#: BM25's saturation and length normalisation.
BM25_K1 = 1.2
BM25_B = 0.75


def layout_table_name(table_name: str, version: Optional[int] = None) -> str:
    """The side table of each chunk's document and position: ``documents`` → ``documents_layout_v1``.

    Versioned (:data:`SIDE_SCHEMA_VERSION`, or ``version``; ``0`` gives the
    unversioned name of the builds before versioning).
    """
    return f"{table_name}_layout{_version_suffix(version)}"


def dense_table_name(table_name: str, version: Optional[int] = None) -> str:
    """The side table of each indexed chunk's half-precision vector: ``documents`` → ``documents_dense_v1``."""
    return f"{table_name}_dense{_version_suffix(version)}"


def layout_index_name(table_name: str) -> str:
    """The covering index the layout reads use (document, position, then the offsets)."""
    return f"{layout_table_name(table_name)}_order_idx"


def dense_index_name(table_name: str) -> str:
    """The index the half-precision reads use: ``(source_id, doc_hash)``."""
    return f"{dense_table_name(table_name)}_doc_idx"


def layout_exprs(metadata: str) -> Tuple[str, str, str]:
    """SQL of a chunk's ``ordinal``, ``char_start`` and ``char_end`` from the JSONB ``metadata``.

    The one definition of the layout columns: the writers and the backfill both
    use it, so a row written either way is the same. ``ordinal`` is the
    numeric document order ``chunks_of_documents`` sorts by; the offsets are
    kept only when they are JSON integers, as the excerpt code reads them.

    Args:
        metadata: A JSONB SQL expression.

    Returns:
        tuple: The three SQL expressions.
    """

    def integer(field: str) -> str:
        """The field when it is a JSON integer (of any size, as Python reads it), else NULL."""
        return (
            f"CASE WHEN jsonb_typeof({metadata}->'{field}') = 'number' "
            f"AND {metadata}->>'{field}' ~ '^-?[0-9]+$' THEN ({metadata}->>'{field}')::numeric END"
        )

    ordinal = f"CASE WHEN jsonb_typeof({metadata}->'ordinal') = 'number' THEN ({metadata}->>'ordinal')::numeric END"
    return ordinal, integer("char_start"), integer("char_end")


#: The version of the side schema, in the name of every side table, function and trigger
#: (``documents_layout_v1``, ``documents_side_rows_v1``...). A build that changes a function's body, what a trigger
#: fires on, or a side table's shape bumps it: its upkeep makes its own version's objects, and drops those of the
#: versions before it (:data:`SIDE_OLD_VERSIONS`) where they are, so a name is never reused for another shape. An
#: older process still running in a rolling deploy then reads and writes only its own version's tables, and
#: replaces (``CREATE OR REPLACE``) only functions no trigger of this version calls; it makes its own objects again
#: only at its boot, and the next sweep's upkeep drops them.
SIDE_SCHEMA_VERSION = 1

#: The earlier versions upkeep drops the objects of: ``0`` for the unversioned names of the builds before
#: versioning (never deployed; dropped where a test or sandbox database still has them).
SIDE_OLD_VERSIONS = (0,)


def dense_copy_function(table_name: str, version: Optional[int] = None) -> str:
    """The SQL function giving a vector's half-precision copy, NULL when it has none: ``documents_dense_copy_v1``."""
    return f"{table_name}_dense_copy{_version_suffix(version)}"


def _version_suffix(version: Optional[int]) -> str:
    """``_v<version>``, of :data:`SIDE_SCHEMA_VERSION` when ``version`` is None; ``""`` for ``0`` (unversioned)."""
    version = SIDE_SCHEMA_VERSION if version is None else version
    return f"_v{version}" if version else ""


def dense_copy_sql(dimension: int, vector_schema: Optional[str] = None) -> str:
    """The body of :func:`dense_copy_function`: ``v::halfvec`` when it is exact enough, else NULL.

    A vector whose norm is above :data:`HALF_MAX` could overflow; one below
    ``HALF_MIN_NORMAL * sqrt(dims)`` loses too much to rounding (all of it once
    every component underflows to zero). Either gets NULL, which the reads
    always measure in full precision, so a chunk write never fails on its copy.

    Args:
        dimension: The table's vector width; a vector of another width gets NULL.
        vector_schema: pgvector's schema, which every pgvector name is qualified
            with: the function runs inside the side-row triggers, as their owner,
            so no other schema's function may stand in for one of these.

    Returns:
        str: A SQL expression over ``v``.
    """
    floor = HALF_MIN_NORMAL * math.sqrt(max(1, int(dimension)))
    ext = _qualifier(vector_schema)
    return (
        f"CASE WHEN {ext}vector_dims(v) = {int(dimension)} AND {ext}vector_norm(v) <= {HALF_MAX!r} "
        f"AND {ext}vector_norm(v) >= {floor!r} THEN v::{ext}halfvec END"
    )


def query_has_dense_copy(vector: Sequence[float]) -> bool:
    """Whether a query vector is exact enough in half precision (as :func:`dense_copy_sql` decides for rows)."""
    try:
        norm = math.sqrt(sum(float(x) * float(x) for x in vector))
    except (TypeError, ValueError):
        return False
    return HALF_MIN_NORMAL * math.sqrt(max(1, len(vector))) <= norm <= HALF_MAX


def side_trigger_names(table_name: str, version: Optional[int] = None) -> Tuple[str, str]:
    """The triggers (and their functions) keeping the side tables: on the index table, and on the vectors table."""
    suffix = _version_suffix(version)
    return f"{lexical_table_name(table_name)}_side_rows{suffix}", f"{table_name}_side_rows{suffix}"


def side_ready_table_name(table_name: str, version: Optional[int] = None) -> str:
    """The table of the sources whose side rows were checked complete: ``documents`` → ``documents_side_ready_v1``."""
    return f"{table_name}_side_ready{_version_suffix(version)}"


#: The vectors database's own small key-value table: what the sweep has done once (the side indexes' rebuild).
META_TABLE = "docsgpt_vector_meta"

#: A table a statement names must exist when it is parsed, whatever its WHERE says: looked up first.
_META_EXISTS_SQL = f"SELECT to_regclass('{META_TABLE}') IS NOT NULL;"


def _python_whitespace_class() -> str:
    """Every character Python's ``str.isspace`` takes for whitespace, as regex escapes (``\\u0009-\\u000d``...)."""
    spaces = [code for code in range(0x10000) if chr(code).isspace()]
    ranges: List[Tuple[int, int]] = []
    for code in spaces:
        if ranges and code == ranges[-1][1] + 1:
            ranges[-1] = (ranges[-1][0], code)
        else:
            ranges.append((code, code))
    return "".join(
        f"\\u{low:04x}" if low == high else f"\\u{low:04x}-\\u{high:04x}" for low, high in ranges
    )


#: A regex matching a string that holds something besides whitespace, as Python's ``str.strip`` sees it.
_NOT_BLANK = "[^" + _python_whitespace_class() + "]"


def document_key_exact_sql(metadata: str) -> str:
    """SQL of a chunk's document key exactly as ``lexical.document_key`` gives it.

    Its ``doc_id`` when that is text with something besides whitespace (all of
    Python's whitespace, not only spaces), else its ``source`` on the same
    terms, else ``''``. Unlike :func:`document_key_sql` it is no index's
    expression, so it can follow Python to the letter.

    Args:
        metadata: A JSONB SQL expression.

    Returns:
        str: The SQL expression.
    """
    pattern = "E'" + _NOT_BLANK.replace("\\", "\\\\") + "'"
    return (
        f"CASE WHEN jsonb_typeof({metadata}->'doc_id') = 'string' AND {metadata}->>'doc_id' ~ {pattern} "
        f"THEN {metadata}->>'doc_id' WHEN jsonb_typeof({metadata}->'source') = 'string' "
        f"AND {metadata}->>'source' ~ {pattern} THEN {metadata}->>'source' ELSE '' END"
    )


def without_parent_text(metadata: str) -> str:
    """SQL of a chunk's metadata without ``parent_text``; metadata that is no JSON object is kept as it is."""
    return f"CASE WHEN jsonb_typeof({metadata}) = 'object' THEN {metadata} - 'parent_text' ELSE {metadata} END"


def _ident(name: str) -> str:
    """A SQL identifier, quoted."""
    return '"' + str(name).replace('"', '""') + '"'


def _qualifier(schema: Optional[str]) -> str:
    """``"schema".`` to put before a name, or nothing without a schema."""
    return f"{_ident(schema)}." if schema else ""


#: The ``search_path`` the side-row trigger functions run with. Every name they use outside
#: ``pg_catalog`` is schema-qualified (:func:`side_trigger_bodies`), so no schema a less trusted
#: role may write to (``public``, often pgvector's own) is on it: nothing can be put in front of
#: what they call while they run as their owner.
SIDE_TRIGGER_SEARCH_PATH = ("pg_catalog", "pg_temp")


#: A layout row's columns after its id, in the order :func:`layout_values` gives them.
LAYOUT_COLUMNS = ("source_id", "doc_hash", "key_hash", "ordinal", "char_start", "char_end")


def layout_values(metadata: str) -> Tuple[str, str, str, str, str]:
    """SQL of a chunk's layout row from its JSONB ``metadata``: ``doc_hash``, ``key_hash``, ``ordinal``, offsets.

    The one definition of the layout columns, which the chunk trigger, the
    sweep's refill and its check all use; the layout follows the chunk's
    current metadata, never an index row. ``doc_hash`` is the ``md5`` of the
    document key by the SQL rule the reads match on
    (:func:`document_key_sql`, which counts toward their limit), ``key_hash``
    that of the key by Python's rule (:func:`document_key_exact_sql`), which
    the reads then keep a row by: a read through the layout picks the rows
    the read by metadata picks, in its order.

    Args:
        metadata: A JSONB SQL expression.

    Returns:
        tuple: The five SQL expressions.
    """
    return (
        f"md5(coalesce({document_key_sql(metadata)}, ''))::uuid",
        f"md5({document_key_exact_sql(metadata)})::uuid",
        *layout_exprs(metadata),
    )


def layout_differs_sql(row: str, values: Sequence[str]) -> str:
    """SQL of a layout row ``row`` that is not ``values`` (``source_id`` and :func:`layout_values`).

    The ordinal is compared as text: ``3.0`` and ``3`` are equal numbers, but
    not the same ordinal to the excerpt code (only a JSON integer places a
    chunk), so a rewrite from one to the other is written.
    """
    source_id, doc_hash, key_hash, ordinal, char_start, char_end = values
    return (
        f"({row}.source_id, {row}.doc_hash, {row}.key_hash, {row}.ordinal::text, {row}.char_start, {row}.char_end) "
        f"IS DISTINCT FROM ({source_id}, {doc_hash}, {key_hash}, ({ordinal})::text, {char_start}, {char_end})"
    )


def side_trigger_bodies(
    table_name: str, metadata_column: str, vector_column: str, dense: bool,
    schema: Optional[str] = None, vector_schema: Optional[str] = None,
) -> Tuple[str, str]:
    """The bodies of the two trigger functions that keep a vectors table's side rows (see :func:`side_trigger_sql`).

    Args:
        table_name: The vectors table.
        metadata_column: Its JSONB metadata column.
        vector_column: Its vector column.
        dense: Whether the half-precision table exists.
        schema: The tables' schema, which every table and function name is qualified with.
        vector_schema: pgvector's schema, which its types and operators are qualified with.

    Returns:
        tuple: The index-row trigger's body, then the chunk trigger's.
    """
    own, ext = _qualifier(schema), _qualifier(vector_schema)
    layout, chunks = f"{own}{layout_table_name(table_name)}", f"{own}{table_name}"
    lexical = f"{own}{lexical_table_name(table_name)}"
    dense_table, copy = f"{own}{dense_table_name(table_name)}", f"{own}{dense_copy_function(table_name)}"

    def there(name: str) -> str:
        # Asked once a row, in the function: a side table dropped (to change the vector width, say) leaves the
        # writes alone until boot makes it again, with no subtransaction a row to catch the error instead.
        return "to_regclass('" + name.replace("'", "''") + "') IS NOT NULL"

    vector_eq = f"OPERATOR({_ident(vector_schema)}.=)" if vector_schema else "="
    values = layout_values("m")
    excluded = ["EXCLUDED." + column for column in LAYOUT_COLUMNS]
    if dense:
        # An index row's half-precision row: its source and document are the index row's (the full-vector read
        # matches on them), its vector the chunk's, read under a share lock so a vector rewritten at the same time
        # is waited for and read as it ends. Written only where it differs; the vector by the chunk trigger.
        on_lexical = f"""
DECLARE
  v {ext}halfvec;
BEGIN
  IF NOT {there(dense_table)} THEN
    RETURN NULL;
  END IF;
  IF TG_OP = 'UPDATE' AND NEW.source_id IS NOT DISTINCT FROM OLD.source_id
     AND NEW.doc_key IS NOT DISTINCT FROM OLD.doc_key
     AND EXISTS (SELECT 1 FROM {dense_table} WHERE id = NEW.id) THEN
    RETURN NULL;
  END IF;
  SELECT {copy}(d.{vector_column}) INTO v FROM {chunks} d WHERE d.id = NEW.id FOR SHARE;
  IF NOT FOUND THEN
    RETURN NULL;
  END IF;
  -- The vector too, read just now: a row the chunk trigger could not keep (written while it was off) is put right.
  INSERT INTO {dense_table} AS x (id, source_id, doc_hash, embedding)
  VALUES (NEW.id, NEW.source_id, md5(NEW.doc_key)::uuid, v)
  ON CONFLICT (id) DO UPDATE SET source_id = EXCLUDED.source_id, doc_hash = EXCLUDED.doc_hash,
    embedding = EXCLUDED.embedding;
  RETURN NULL;
END
"""
        # pgvector's own ``=``, named: an operator of the same name elsewhere can't stand in for it.
        dense_vector = f"""IF TG_OP = 'UPDATE' AND ((NEW.{vector_column} IS NULL) <> (OLD.{vector_column} IS NULL)
     OR NOT (NEW.{vector_column} {vector_eq} OLD.{vector_column})) AND {there(dense_table)} THEN
    INSERT INTO {dense_table} AS x (id, source_id, doc_hash, embedding)
    SELECT l.id, l.source_id, md5(l.doc_key)::uuid, {copy}(NEW.{vector_column}) FROM {lexical} l WHERE l.id = NEW.id
    ON CONFLICT (id) DO UPDATE SET source_id = EXCLUDED.source_id, doc_hash = EXCLUDED.doc_hash,
      embedding = EXCLUDED.embedding;
  END IF;"""
    else:
        on_lexical = "\nBEGIN\n  RETURN NULL;\nEND\n"
        dense_vector = ""
    # A chunk's layout row: its documents (by both key rules) and position, from its current metadata. Written in
    # the chunk's own statement, only where it differs (a rewrite of the same metadata writes nothing); a chunk
    # written before the trigger existed gets its row at its next write.
    on_vectors = f"""
DECLARE
  m jsonb;
BEGIN
  -- The metadata compared as text: jsonb's own ``=`` takes ``3`` and ``3.0`` for one value, which the layout
  -- (and the excerpt code, and a key of ``17.0``) does not.
  IF (TG_OP = 'INSERT' OR NEW.source_id IS DISTINCT FROM OLD.source_id
      OR NEW.{metadata_column}::text IS DISTINCT FROM OLD.{metadata_column}::text) AND {there(layout)} THEN
    m := jsonb_path_query_first(NEW.{metadata_column}, '$');
    INSERT INTO {layout} AS y (id, {", ".join(LAYOUT_COLUMNS)})
    VALUES (NEW.id, NEW.source_id, {", ".join(values)})
    ON CONFLICT (id) DO UPDATE SET {", ".join(f"{column} = EXCLUDED.{column}" for column in LAYOUT_COLUMNS)}
    WHERE {layout_differs_sql("y", excluded)};
  END IF;
  {dense_vector}
  RETURN NULL;
END
"""
    return on_lexical, on_vectors


def side_trigger_sql(
    table_name: str, metadata_column: str, vector_column: str, dense: bool, schema: str = "public",
    vector_schema: Optional[str] = None,
) -> List[Tuple[str, str, str]]:
    """The functions that keep a vectors table's side rows, in every write's own transaction.

    In the database rather than in the app, so every writer keeps them: this
    version, an older one during a rolling deploy or after a downgrade, the
    re-embed script, raw SQL.

    - A chunk inserted, or its source or metadata rewritten, gets its layout
      row (its document and position, from its metadata); its vector
      rewritten, its half-precision copy (:func:`dense_copy_sql`).
    - An index row inserted, or its source or document key rewritten, gets
      its half-precision row.
    - A deleted chunk or index row takes its side rows with it (``ON DELETE
      CASCADE``).

    Each writes only what differs, and none reads more than the row's own
    primary keys. The copy is NULL where it would be out of range, so a
    vector never fails a write; a side table that is not there (dropped to
    change the vector width) is skipped, so neither does that. Otherwise,
    like a foreign key, a side-row write that fails (a lock not granted in
    time, a disk full) fails the chunk write it belongs to, which the writer
    sees and can retry: the side rows are never left behind silently. They
    take only row locks on their own rows and a share lock on the chunk the
    index-row trigger reads, which nothing holds for long (the sweep's refill
    locks a batch of chunks for one short transaction; ``REINDEX
    CONCURRENTLY`` blocks no writes). Catching the error in the function
    instead would cost a subtransaction for every row written.

    The triggers are ordinary (``ENABLE``, origin mode); upkeep makes one
    found disabled, replica-only or ``ALWAYS`` ordinary again. A logical-replication
    subscriber's apply worker runs in replica mode and fires none of them: it
    gets the publisher's side rows (and their deletes) through replication
    itself, when the side tables are published with the chunks. Its reads
    then go the old way: the flags it receives are of the publisher's
    generation, never its own. A writer that sets ``session_replication_role
    = replica`` outside logical replication skips these triggers and every
    foreign key's cascade, as it skips any trigger: the side rows are not
    kept for it, and that is not supported.

    The functions run as their owner (``SECURITY DEFINER``), so a role that
    may write chunks keeps the side rows without privileges on the side
    tables; ``EXECUTE`` is revoked from ``PUBLIC``, and a trigger function
    can't be called but as a trigger. Every name in them outside
    ``pg_catalog`` is schema-qualified and their ``search_path`` is
    :data:`SIDE_TRIGGER_SEARCH_PATH`, so a role that may create objects in
    ``public`` (or in pgvector's schema) can't shadow what they call.

    For an operator: the triggers make ``ALTER TABLE documents ALTER COLUMN
    embedding TYPE ...`` fail ("used in a trigger definition") and ``TRUNCATE
    documents_lexical`` need ``CASCADE``. To change the vector width, drop the
    trigger ``documents_side_rows_v1`` and the table ``documents_dense_v1`` first; the
    next boot (or ``index-lexical`` sweep) makes them again at the new width.
    Any of that (a side table made again or emptied, a trigger dropped,
    disabled, made again or its function replaced) makes every source read
    the old way until the sweep has checked its side rows again
    (:func:`side_generation_sql`), and rewritten those left behind meanwhile.
    Write the side tables only through the triggers and the sweep.

    Upgrading from an earlier side-schema version (:data:`SIDE_SCHEMA_VERSION`):
    upkeep drops that version's triggers once, each with a moment's ``ACCESS
    EXCLUSIVE`` lock on its table under :data:`SIDE_SCHEMA_LOCK_TIMEOUT` (a
    write that holds the table longer makes it give up until the next boot
    or sweep), then its functions and side tables; the sweep fills this
    version's tables, and sources read the old way until then.

    Args:
        table_name: The vectors table.
        metadata_column: Its JSONB metadata column.
        vector_column: Its vector column.
        dense: Whether the half-precision table exists.
        schema: The tables' schema, where the functions are made.
        vector_schema: pgvector's schema.

    Returns:
        list: ``(qualified function, body, CREATE statement)`` for each function.
    """
    path = ", ".join(SIDE_TRIGGER_SEARCH_PATH)
    out = []
    for name, body in zip(side_trigger_names(table_name), side_trigger_bodies(
        table_name, metadata_column, vector_column, dense, schema, vector_schema,
    )):
        qualified = f"{_ident(schema)}.{_ident(name)}"
        out.append((qualified, body, (
            f"CREATE OR REPLACE FUNCTION {qualified}() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER "
            f"SET search_path = {path} AS $fn${body}$fn$;"
        )))
    return out


#: How long the side tables' DDL waits for a lock. A new foreign key or trigger locks its table against
#: writes while it waits; rather than queue every chunk write (and every booting process) behind a long
#: transaction, it gives up, and the feature stays off until the sweep or the next boot makes it.
SIDE_SCHEMA_LOCK_TIMEOUT = "3s"
_SIDE_SCHEMA_WARNED: Dict[str, bool] = {}


def _in_savepoint(cursor: Any, name: str, work: Callable[[], Any], what: str) -> bool:
    """Run ``work`` under a savepoint and :data:`SIDE_SCHEMA_LOCK_TIMEOUT`; on any error, return to it.

    The timeout is set with ``SET LOCAL`` inside the savepoint and the
    caller's own put back after ``work``; a return to the savepoint undoes
    the ``SET LOCAL`` with the rest. An error is logged once per process.

    Returns:
        bool: Whether ``work`` succeeded.
    """
    cursor.execute(f"SAVEPOINT {name};")
    try:
        cursor.execute("SELECT current_setting('lock_timeout');")
        previous = cursor.fetchone()[0]
        cursor.execute(f"SET LOCAL lock_timeout = '{SIDE_SCHEMA_LOCK_TIMEOUT}';")
        work()
        cursor.execute("SELECT set_config('lock_timeout', %s, true);", (previous,))
    except Exception as exc:
        log = logging.debug if _SIDE_SCHEMA_WARNED.get(what) else logging.warning
        _SIDE_SCHEMA_WARNED[what] = True
        log("%s skipped on this connection (%s: %s); searches read without it", what, type(exc).__name__, exc)
        cursor.execute(f"ROLLBACK TO SAVEPOINT {name};")
        cursor.execute(f"RELEASE SAVEPOINT {name};")
        return False
    cursor.execute(f"RELEASE SAVEPOINT {name};")
    return True


def ensure_side_schema(
    cursor: Any, table_name: str = "documents", metadata_column: str = "metadata", vector_column: str = "embedding",
) -> bool:
    """Make whatever is missing of the side tables, their indexes, functions and triggers, in the caller's transaction.

    Everything is read first and only what is missing, or a function or
    trigger that differs, is written; so on a schema made by another
    (owning) role, this role writes nothing. The widths come from the
    tables' own columns, never from a caller. Run under a savepoint with
    :data:`SIDE_SCHEMA_LOCK_TIMEOUT`: a lock not granted in time, a privilege
    missing or any other error leaves the caller's transaction as it was,
    and the side tables unused until the ``index-lexical`` sweep or the next
    boot makes them. Nothing made here is read before the sweep has checked
    it (:func:`side_generation_sql`).

    For an operator: the role that boots first (or the one that owns the
    vectors tables) makes the side tables, functions and triggers and owns
    them. A role that only writes chunks needs no grant on them (the
    triggers run as their owner); a role that reads through them needs
    ``SELECT`` on ``documents_layout_v1``, ``documents_dense_v1`` and
    ``documents_side_ready_v1``. Without those grants it reads as before. See
    :func:`side_trigger_sql` for ``ALTER ... TYPE`` and ``TRUNCATE``.

    Args:
        cursor: A cursor in the caller's transaction.
        table_name: The vectors table.
        metadata_column: Its JSONB metadata column.
        vector_column: Its vector column.

    Returns:
        bool: Whether the side schema is complete.
    """
    def work() -> None:
        _side_schema(cursor, table_name, metadata_column, vector_column)

    return _in_savepoint(cursor, "docsgpt_side_schema", work, "The side tables' upkeep")


def _vector_width(cursor: Any, table_name: str, column: str, kind: str) -> Optional[int]:
    """The declared width of a ``vector``/``halfvec`` column, or None."""
    cursor.execute(
        "SELECT format_type(a.atttypid, a.atttypmod) FROM pg_attribute a WHERE a.attrelid = to_regclass(%s) "
        "AND a.attname = %s AND NOT a.attisdropped;",
        (table_name, column),
    )
    row = cursor.fetchone()
    found = re.search(rf"{kind}\((\d+)\)", str(row[0])) if row and row[0] else None
    return int(found.group(1)) if found else None


def _ensure_function(
    cursor: Any, signature: str, body: str, create: str, definer: bool = False, config: Optional[List[str]] = None,
) -> None:
    """``create`` the function ``signature`` unless it is there as ``create`` makes it, then revoke it from PUBLIC.

    As ``create`` makes it: the same body, ``SECURITY DEFINER`` or not, and the
    same settings (``proconfig``: its ``search_path``).

    Args:
        cursor: A cursor in the caller's transaction.
        signature: The function's qualified signature.
        body: The body ``create`` gives it.
        create: The ``CREATE OR REPLACE FUNCTION`` statement.
        definer: Whether ``create`` makes it ``SECURITY DEFINER``.
        config: The ``proconfig`` ``create`` gives it (``["search_path=..."]``), or None.
    """
    cursor.execute(
        "SELECT prosrc, prosecdef, proconfig FROM pg_proc WHERE oid = to_regprocedure(%s);", (signature,),
    )
    row = cursor.fetchone()
    if row and row[0] == body and row[1] is definer and list(row[2] or []) == list(config or []):
        return
    cursor.execute(create)
    cursor.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC;")


def _side_schema(cursor: Any, table_name: str, metadata_column: str, vector_column: str) -> None:
    """:func:`ensure_side_schema`'s work, without its savepoint.

    Every side object is made in the vectors table's own schema, whatever
    schema this role would create in first (its ``$user`` schema, say), and
    every name the triggers use is qualified with it.
    """
    cursor.execute(
        "SELECT (SELECT n.nspname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE c.oid = to_regclass(%s)), "
        "(SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace "
        "WHERE e.extname = 'vector'), "
        "(SELECT to_regtype(quote_ident(n.nspname) || '.halfvec') IS NOT NULL FROM pg_extension e "
        "JOIN pg_namespace n ON n.oid = e.extnamespace WHERE e.extname = 'vector');",
        (table_name,),
    )
    schema, vector_schema, has_halfvec = cursor.fetchone()
    if not schema:
        return
    own, ext = _qualifier(schema), _qualifier(vector_schema)
    lexical = f"{own}{_ident(lexical_table_name(table_name))}"
    layout = f"{own}{_ident(layout_table_name(table_name))}"
    dense = f"{own}{_ident(dense_table_name(table_name))}"
    ready = f"{own}{_ident(side_ready_table_name(table_name))}"
    meta = f"{own}{_ident(META_TABLE)}"
    table = f"{own}{_ident(table_name)}"
    cursor.execute(
        "SELECT to_regclass(%s) IS NOT NULL, to_regclass(%s) IS NOT NULL, to_regclass(%s) IS NOT NULL, "
        "to_regclass(%s) IS NOT NULL, to_regclass(%s) IS NOT NULL;",
        (lexical, layout, dense, ready, meta),
    )
    has_lexical, has_layout, has_dense, has_ready, has_meta = cursor.fetchone()
    if has_lexical is not True:
        return
    if has_ready is not True:
        # The sources whose side rows the sweep found complete and right, and the side tables' generation
        # then (:func:`side_generation_sql`): the reads check it in their own statement. And the sweep's pass
        # through a source under way: the chunk id it goes on after, and the generation and mode it began under.
        cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS {ready} (
            source_id TEXT PRIMARY KEY,
            layout BOOLEAN NOT NULL DEFAULT FALSE,
            dense BOOLEAN NOT NULL DEFAULT FALSE,
            generation TEXT NOT NULL DEFAULT '',
            checked_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            scan_generation TEXT,
            scan_next BIGINT
        );
        """)
    if has_meta is not True:
        cursor.execute(f"CREATE TABLE IF NOT EXISTS {meta} (key TEXT PRIMARY KEY, value TEXT NOT NULL);")
    if has_layout is not True:
        # The layout: each chunk's document (``md5`` of its key) and position, so a document's chunks are
        # found by an index-only scan instead of by reading every chunk's metadata.
        cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS {layout} (
            id INTEGER PRIMARY KEY REFERENCES {table}(id) ON DELETE CASCADE,
            source_id TEXT NOT NULL,
            doc_hash UUID NOT NULL,
            key_hash UUID NOT NULL,
            ordinal NUMERIC,
            char_start NUMERIC,
            char_end NUMERIC
        );
        """)
    dimension = _vector_width(cursor, table, vector_column, "vector")
    if has_dense is not True and has_halfvec is True and dimension and dimension <= DENSE_MAX_DIMENSION:
        # The half-precision copy of each indexed chunk's vector, kept in the row (MAIN, not EXTENDED:
        # about five rows a page, out of line only if a row could not fit) and by document.
        cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS {dense} (
            id INTEGER PRIMARY KEY REFERENCES {lexical}(id) ON DELETE CASCADE,
            source_id TEXT NOT NULL,
            doc_hash UUID NOT NULL,
            embedding {ext}halfvec({int(dimension)})
        );
        """)
        cursor.execute(f"ALTER TABLE {dense} ALTER COLUMN embedding SET STORAGE MAIN;")
        has_dense = True
    has_dense = has_dense is True
    indexes = {
        # Covers the layout reads, so they are index-only scans.
        f"{own}{layout_index_name(table_name)}": f"CREATE INDEX IF NOT EXISTS {layout_index_name(table_name)} "
        f"ON {layout} (source_id, doc_hash, ordinal, id) INCLUDE (key_hash, char_start, char_end);",
    }
    if has_dense:
        indexes[f"{own}{dense_index_name(table_name)}"] = (
            f"CREATE INDEX IF NOT EXISTS {dense_index_name(table_name)} ON {dense} (source_id, doc_hash);"
        )
    cursor.execute("SELECT name FROM unnest(%s::text[]) AS name WHERE to_regclass(name) IS NULL;", (list(indexes),))
    for (name,) in cursor.fetchall():
        if name in indexes:
            cursor.execute(indexes[name])
    if has_dense:
        width = _vector_width(cursor, dense, "embedding", "halfvec") or 0
        copy = f"{own}{_ident(dense_copy_function(table_name))}"
        body = f" SELECT {dense_copy_sql(width, vector_schema)} "
        _ensure_function(
            cursor, f"{copy}({ext}vector)", body,
            f"CREATE OR REPLACE FUNCTION {copy}(v {ext}vector) RETURNS {ext}halfvec LANGUAGE sql IMMUTABLE "
            f"PARALLEL SAFE AS $fn${body}$fn$;",
        )
    functions = side_trigger_sql(table_name, metadata_column, vector_column, has_dense, schema, vector_schema)
    config = ["search_path=" + ", ".join(SIDE_TRIGGER_SEARCH_PATH)]
    for qualified, body, create in functions:
        _ensure_function(cursor, f"{qualified}()", body, create, definer=True, config=config)
    _ensure_triggers(cursor, table_name, metadata_column, vector_column, lexical, table, functions)
    _drop_old_versions(cursor, table_name, schema, vector_schema, lexical, table)


def _drop_old_versions(
    cursor: Any, table_name: str, schema: str, vector_schema: Optional[str], lexical: str, table: str,
) -> None:
    """Drop the triggers, functions and side tables of the side schema's earlier versions, where they are.

    Looked up first, so a database without them takes no lock. Their
    triggers go first (each locks its table, ``ACCESS EXCLUSIVE``, for the
    moment of the drop, under :data:`SIDE_SCHEMA_LOCK_TIMEOUT`: a write
    holding it makes upkeep give up until the next boot or sweep), then the
    functions they called, then their side tables (derived data; dropping one
    also locks the table its foreign key references).
    """
    own, ext = _qualifier(schema), _qualifier(vector_schema)
    for version in SIDE_OLD_VERSIONS:
        on_lexical, on_vectors = side_trigger_names(table_name, version)
        cursor.execute(
            "SELECT t.tgname FROM pg_trigger t WHERE NOT t.tgisinternal AND ((t.tgname = %s AND t.tgrelid = "
            "to_regclass(%s)) OR (t.tgname = %s AND t.tgrelid = to_regclass(%s)));",
            (on_lexical, lexical, on_vectors, table),
        )
        for (name,) in cursor.fetchall():
            cursor.execute(f"DROP TRIGGER {_ident(name)} ON {lexical if name == on_lexical else table};")
        signatures = [f"{own}{_ident(on_lexical)}()", f"{own}{_ident(on_vectors)}()",
                      f"{own}{_ident(dense_copy_function(table_name, version))}({ext}vector)"]
        cursor.execute(
            "SELECT s FROM unnest(%s::text[]) AS s WHERE to_regprocedure(s) IS NOT NULL;", (signatures,),
        )
        for (signature,) in cursor.fetchall():
            cursor.execute(f"DROP FUNCTION {signature};")
        tables = [f"{own}{_ident(name(table_name, version))}"
                  for name in (dense_table_name, layout_table_name, side_ready_table_name)]
        cursor.execute("SELECT t FROM unnest(%s::text[]) AS t WHERE to_regclass(t) IS NOT NULL;", (tables,))
        for (old_table,) in cursor.fetchall():
            cursor.execute(f"DROP TABLE {old_table};")


#: ``pg_trigger.tgtype`` of an ``AFTER INSERT OR UPDATE ... FOR EACH ROW`` trigger (ROW 1 | INSERT 4 | UPDATE 16).
_TRIGGER_TYPE = 1 | 4 | 16


def _ensure_triggers(
    cursor: Any, table_name: str, metadata_column: str, vector_column: str, lexical: str, table: str,
    functions: List[Tuple[str, str, str]],
) -> None:
    """Make each side-row trigger that is missing, and make again one an earlier build made otherwise.

    A trigger takes its table's ``SHARE ROW EXCLUSIVE`` lock, so one already
    right is left alone; one with a ``WHEN`` condition (which could skip
    writes) is made again without it. One disabled, set to fire in replica mode only, or
    set to ``ALWAYS`` (which a logical-replication subscriber's apply worker
    would fire too), is made an ordinary trigger again (origin mode); since
    that moves its catalog row, every source is checked again before it
    reads through the side tables (:func:`side_generation_sql`).
    """
    on_lexical, on_vectors = side_trigger_names(table_name)
    wanted = {
        on_lexical: (lexical, f"{functions[0][0]}()", [], f"AFTER INSERT OR UPDATE ON {lexical}"),
        on_vectors: (
            table, f"{functions[1][0]}()", sorted(["source_id", metadata_column, vector_column]),
            f"AFTER INSERT OR UPDATE OF source_id, {metadata_column}, {vector_column} ON {table}",
        ),
    }
    cursor.execute(
        "SELECT t.tgname, t.tgtype, t.tgfoid = to_regprocedure(CASE t.tgname WHEN %s THEN %s ELSE %s END) "
        "AND t.tgqual IS NULL, t.tgenabled, "
        "coalesce((SELECT array_agg(a.attname::text ORDER BY a.attname) FROM pg_attribute a "
        "WHERE a.attrelid = t.tgrelid AND a.attnum = ANY(t.tgattr::int2[])), '{}') "
        "FROM pg_trigger t WHERE NOT t.tgisinternal AND ((t.tgname = %s AND t.tgrelid = to_regclass(%s)) "
        "OR (t.tgname = %s AND t.tgrelid = to_regclass(%s)));",
        (on_lexical, wanted[on_lexical][1], wanted[on_vectors][1], on_lexical, lexical, on_vectors, table),
    )
    found = {
        name: (tgtype == _TRIGGER_TYPE and same_function is True and sorted(columns or []) == wanted[name][2], enabled)
        for name, tgtype, same_function, enabled, columns in cursor.fetchall()
        if name in wanted
    }
    for name, (relation, function, _, events) in wanted.items():
        right, enabled = found.get(name, (None, None))
        if right is not True:
            if name in found:
                cursor.execute(f"DROP TRIGGER {_ident(name)} ON {relation};")
            cursor.execute(f"CREATE TRIGGER {_ident(name)} {events} FOR EACH ROW EXECUTE FUNCTION {function};")
            enabled = "O"
        if enabled not in (None, "O"):
            cursor.execute(f"ALTER TABLE {relation} ENABLE TRIGGER {_ident(name)};")


def _lean_metadata(key: str, ordinal: Any, char_start: Any, char_end: Any) -> Dict[str, Any]:
    """A chunk's metadata as far as the excerpt code reads it, from its layout row.

    Typed as ``json.loads`` gives the stored values: an integral ordinal as an
    int (a fractional one, a float there, is left out, as the excerpt code
    ignores it), the offsets as ints.

    Args:
        key: The chunk's document key.
        ordinal: The ``numeric`` ordinal, or None.
        char_start: The start offset, or None.
        char_end: The end offset, or None.

    Returns:
        dict: ``{"doc_id": key}`` and whichever of the three are set.
    """
    metadata: Dict[str, Any] = {"doc_id": key}
    if ordinal is not None:
        exponent = ordinal.as_tuple().exponent if hasattr(ordinal, "as_tuple") else 0
        if isinstance(exponent, int) and exponent >= 0:
            metadata["ordinal"] = int(ordinal)
    if char_start is not None:
        metadata["char_start"] = int(char_start)
    if char_end is not None:
        metadata["char_end"] = int(char_end)
    return metadata


def probe(conn: Any, sql: str, params: Sequence[Any] = ()) -> Any:
    """One row read without touching the caller's transaction: alone when idle, else under a savepoint.

    A read that fails (a privilege missing, a table not there) inside a
    transaction would abort it, and the caller's COMMIT would then roll back
    its writes; under a savepoint the transaction is as it was.

    Args:
        conn: A psycopg connection.
        sql: The query.
        params: Its parameters.

    Returns:
        The first row.

    Raises:
        Exception: The query failed (the caller's transaction is as it was).
    """
    try:
        in_transaction = conn.info.transaction_status.name in ("INTRANS", "INERROR", "ACTIVE")
    except Exception:
        in_transaction = False
    if not in_transaction:
        with PGVectorStore._autocommit_read(conn):
            return conn.execute(sql, params).fetchone()
    with conn.cursor() as cursor:
        cursor.execute("SAVEPOINT docsgpt_probe;")
        try:
            cursor.execute(sql, params)
            row = cursor.fetchone()
        except Exception:
            cursor.execute("ROLLBACK TO SAVEPOINT docsgpt_probe;")
            raise
        cursor.execute("RELEASE SAVEPOINT docsgpt_probe;")
        return row



def side_generation_sql(table_name: str = "documents") -> str:
    """SQL (no parameters) of the side tables' generation now: what a source's ready flag was checked under.

    The file nodes of the side tables; for each side-row trigger, while it is
    enabled for ordinary writers (origin mode or ``ALWAYS``, not replica mode
    only) and unconditional (no ``WHEN``, which could skip a write), its OID
    and the transaction that last wrote its catalog
    row and its function's; and that transaction for the copy function. A
    side table made again or emptied (``TRUNCATE``, also by ``CASCADE``) gets
    a new file node; a trigger dropped, disabled or set to fire only in
    replica mode has none; one made again, disabled then enabled
    again, or whose function or the copy function was replaced (``CREATE OR
    REPLACE``, by an older build at its boot say), has another. Each makes
    every ready flag checked before stale, so no source reads through side
    rows that may have been left behind until the sweep has checked them
    again. (``VACUUM FULL`` or ``CLUSTER`` of a side table does too,
    harmlessly.) Names resolve by the ``search_path``, as the reads' own do.

    Args:
        table_name: The vectors table.

    Returns:
        str: A text SQL expression.
    """
    def literal(value: str) -> str:
        return "'" + value.replace("'", "''") + "'"

    on_lexical, on_vectors = side_trigger_names(table_name)
    node = "coalesce(pg_relation_filenode(to_regclass({}))::text, '-')"
    trigger = (
        "coalesce((SELECT t.oid::text || ':' || t.xmin::text || ':' || p.xmin::text FROM pg_trigger t "
        "JOIN pg_proc p ON p.oid = t.tgfoid WHERE t.tgrelid = to_regclass({}) AND t.tgname = {} "
        "AND t.tgenabled IN ('O', 'A') AND t.tgqual IS NULL), '-')"
    )
    copy = (
        "coalesce((SELECT string_agg(p.oid::text || ':' || p.xmin::text, ',' ORDER BY p.oid) FROM pg_proc p "
        "WHERE p.proname = {} AND p.pronamespace = (SELECT relnamespace FROM pg_class "
        "WHERE oid = to_regclass({}))), '-')"
    )
    return "concat_ws('.', " + ", ".join([
        node.format(literal(layout_table_name(table_name))),
        node.format(literal(dense_table_name(table_name))),
        trigger.format(literal(lexical_table_name(table_name)), literal(on_lexical)),
        trigger.format(literal(table_name), literal(on_vectors)),
        copy.format(literal(dense_copy_function(table_name)), literal(dense_table_name(table_name))),
    ]) + ")"


def side_ready_sql(table_name: str, kind: str) -> str:
    """SQL of whether a source (the one parameter) reads through a side table: its flag, under today's generation.

    Args:
        table_name: The vectors table.
        kind: ``layout`` or ``dense``.

    Returns:
        str: A boolean SQL expression; false for a source never checked.
    """
    column = {"layout": "layout", "dense": "dense"}[kind]
    return (
        f"coalesce((SELECT r.{column} AND r.generation = {side_generation_sql(table_name)} "  # nosec B608
        f"FROM {side_ready_table_name(table_name)} r WHERE r.source_id = %s), false)"
    )


# (DSN, table) -> (when checked, (layout readable here, dense readable here)).
_SIDE_TABLES: Dict[Tuple[str, str], Tuple[float, Tuple[bool, bool]]] = {}


def _redis():
    """The app's Redis client, or None; the lexical caches are an optimisation, never required."""
    try:
        from docsgpt.cache import get_redis_instance

        return get_redis_instance()
    except Exception:
        return None


def _cache_get(keys: Sequence[str]) -> List[Optional[str]]:
    """The cached values of ``keys``, None for each one missing or unreadable."""
    client = _redis()
    if client is None or not keys:
        return [None] * len(keys)
    try:
        values = client.mget(list(keys))
    except Exception:
        return [None] * len(keys)
    return [value.decode() if isinstance(value, bytes) else value for value in values]


def _cache_set(items: Dict[str, str], ttl: int) -> None:
    """Cache ``items`` for ``ttl`` seconds; a Redis failure is ignored."""
    client = _redis()
    if client is None or not items:
        return
    try:
        pipe = client.pipeline()
        for key, value in items.items():
            pipe.set(key, value, ex=ttl)
        pipe.execute()
    except Exception:
        logging.debug("lexical cache write failed", exc_info=True)


def _cache_incr(key: str) -> None:
    """Move a counter on; a Redis failure is ignored."""
    client = _redis()
    if client is None:
        return
    try:
        client.incr(key)
    except Exception:
        logging.debug("lexical cache increment failed", exc_info=True)


def _md5(key: str) -> str:
    """``md5`` hex of a document key, as ``md5(doc_key)`` gives it in SQL."""
    return hashlib.md5(str(key).encode(), usedforsecurity=False).hexdigest()


def _md5_keys(doc_keys: Iterable[str]) -> List[str]:
    """``md5`` of each document key, as the index's ``(source_id, md5(doc_key))`` index stores it."""
    return sorted({_md5(key) for key in doc_keys if key})


def document_key_sql(metadata_column: str = "metadata") -> str:
    """The SQL of a chunk's document key, by the rule of ``lexical.document_key``.

    The ``doc_id`` when it is non-blank text, else the ``source``. The one
    expression both :meth:`PGVectorStore.chunks_of_documents` and its index
    (:func:`document_key_index_sql`) are written with, so the planner matches them.

    Args:
        metadata_column: The JSONB metadata column.

    Returns:
        str: The SQL expression.
    """
    meta = metadata_column
    # Kept as it is: it is the expression of the existing ``documents_source_doc_key_idx``, which any
    # change would stop matching. ``btrim`` strips spaces alone, so a ``doc_id`` of other whitespace
    # (a tab, a newline, U+3000) counts here as a key where ``lexical.document_key`` falls back to the
    # ``source``; the reads match rows by this key (it counts toward their limit) and keep them by
    # Python's. The layout keeps both (:func:`layout_values`), so its reads pick the same rows.
    return (
        f"CASE WHEN jsonb_typeof({meta}->'doc_id') = 'string' AND btrim({meta}->>'doc_id') <> '' "
        f"THEN {meta}->>'doc_id' ELSE {meta}->>'source' END"
    )


def doc_id_is_its_key(doc_id: str) -> bool:
    """Whether every chunk whose ``metadata->>'doc_id'`` is ``doc_id`` has ``doc_id`` as its document key.

    The key (:func:`document_key_sql`) is the ``doc_id`` only when that is a
    JSON string ``btrim`` leaves something of; otherwise it is the ``source``.
    So a chunk matching ``doc_id`` by ``->>`` has another key when ``doc_id`` is
    blank to ``btrim`` (spaces alone, or empty), or when it is the text of a
    non-string JSON value (``->>`` reads ``123`` as ``'123'``, ``true`` as
    ``'true'``). Text that parses as such a value is taken for one, whatever
    the stored type: a JSON string ``"123"`` is then found the slower way,
    never missed. Numbers are parsed by shape alone, so one of any length is
    told apart (Python's ``int`` refuses past 4300 digits).

    Args:
        doc_id: A document id, as a search's filter holds it.

    Returns:
        bool: True when the document-key index finds all of its chunks.
    """
    if not doc_id.strip(" "):
        return False
    try:
        value = json.loads(doc_id, parse_int=lambda _: 0, parse_float=lambda _: 0.0, parse_constant=lambda _: 0.0)
    except RecursionError:  # nested too deep to parse: an array or object, not a string
        return False
    except ValueError:
        return True
    return isinstance(value, str)


def source_order_index_name(table_name: str = "documents") -> str:
    """The name of the vectors table's ``(source_id, id)`` index: a source's chunks in id order."""
    return f"{table_name}_source_order_idx"


def source_order_index_sql(table_name: str = "documents", concurrently: bool = False) -> str:
    """``CREATE INDEX`` of the index the side tables' sweep goes through a source's chunks by, a slice at a time.

    Args:
        table_name: The vectors table.
        concurrently: Build it with ``CREATE INDEX CONCURRENTLY`` (outside a transaction).

    Returns:
        str: The statement.
    """
    return (
        f"CREATE INDEX {'CONCURRENTLY ' if concurrently else ''}IF NOT EXISTS {source_order_index_name(table_name)} "
        f"ON {table_name} (source_id, id);"
    )


def document_key_index_name(table_name: str = "documents") -> str:
    """The name of the vectors table's ``(source_id, md5(document key))`` index."""
    return f"{table_name}_source_doc_key_idx"


def document_key_index_sql(
    table_name: str = "documents", metadata_column: str = "metadata", concurrently: bool = False,
) -> str:
    """``CREATE INDEX`` of the index that reads a source's documents by key (``chunks_of_documents``).

    A key can be a long path or URL, so its ``md5`` is indexed, as the keyword index table does.

    Args:
        table_name: The vectors table.
        metadata_column: Its JSONB metadata column.
        concurrently: Build it with ``CREATE INDEX CONCURRENTLY`` (outside a transaction).

    Returns:
        str: The statement.
    """
    return (
        f"CREATE INDEX {'CONCURRENTLY ' if concurrently else ''}IF NOT EXISTS {document_key_index_name(table_name)} "
        f"ON {table_name} (source_id, md5({document_key_sql(metadata_column)}));"
    )


class PGVectorStore(BaseVectorStore):
    # The reference store: every capability (M00).
    tier = "full"
    _capabilities = CAPABILITIES
    creates_schema_at_boot = True

    @classmethod
    def chunk_counts_by_source(cls) -> Optional[Dict[str, int]]:
        """Every source id in the vectors table with its chunk count (:func:`chunk_counts_by_source`)."""
        return chunk_counts_by_source()

    def __init__(
        self,
        source_id: str = "",
        embeddings_key: Optional[str] = None,
        table_name: str = "documents",
        decoded_token: Optional[str] = None,
        vector_column: str = "embedding",
        text_column: str = "text",
        metadata_column: str = "metadata",
        connection_string: str = None,
    ):
        super().__init__()
        # Store the source_id for use in add_chunk
        self._source_id = str(source_id).replace("docsgpt/indexes/", "").rstrip("/")
        self._embeddings_key = embeddings_key
        self._table_name = table_name
        self._vector_column = vector_column
        self._text_column = text_column
        self._metadata_column = metadata_column
        self._embedding = self._get_embeddings(settings.EMBEDDINGS_NAME, embeddings_key)
        
        # Use provided connection string or fall back to settings.
        # If PGVECTOR_CONNECTION_STRING is not set but POSTGRES_URI is,
        # reuse the same cluster — normalize from SQLAlchemy dialect to libpq form.
        self._connection_string = connection_string or settings.PGVECTOR_CONNECTION_STRING

        if not self._connection_string and settings.POSTGRES_URI:
            from docsgpt.core.db_uri import normalize_pgvector_connection_string
            self._connection_string = normalize_pgvector_connection_string(settings.POSTGRES_URI)

        if not self._connection_string:
            raise ValueError(
                "PostgreSQL connection string is required. "
                "Set PGVECTOR_CONNECTION_STRING or POSTGRES_URI in settings, "
                "or pass connection_string parameter."
            )

        try:
            import psycopg
            from pgvector.psycopg import register_vector
        except ImportError:
            raise ImportError(
                "Could not import required packages. "
                "Please install with `pip install 'psycopg[binary,pool]' pgvector`."
            )

        self._psycopg = psycopg
        self._register_vector = register_vector
        self._connection = None
        self._pooled = False
        self._pool_max_size = self._resolve_pool_max_size()
        # No DDL here. The retriever builds one store per source per request, so
        # construction must stay free: schema is owned at boot by
        # ``ensure_vector_schema``, and the write path below re-checks it once as
        # a safety net for processes that never ran the boot hook.
        self._schema_ensured = False

    # Shared with ``GraphStore`` via pgconn so the two can never disagree.
    _resolve_pool_max_size = staticmethod(pgconn.resolve_pool_max_size)

    def _get_connection(self):
        """Get or create this store's connection, pooled unless pooling is off."""
        if self._connection is not None and self._connection.closed:
            # Hand the dead connection back before replacing it: psycopg_pool
            # never reclaims a checkout that is not returned, so dropping it
            # costs the pool a slot for the life of the process.
            self.close()
        if self._connection is None:
            if getattr(self, "_helper", False):
                # A helper never takes a connection of the main pool: its search holds one already, and
                # waiting for another could wait for a connection only a finished search frees.
                raise RuntimeError("the helper connection of this read is gone")
            if self._pool_max_size > 0:
                self._connection = _pool_for(
                    self._connection_string, self._pool_max_size
                ).getconn()
                self._pooled = True
            else:
                self._connection = self._psycopg.connect(self._connection_string)
                # Register pgvector types
                self._register_pgvector_types(self._connection)
                self._pooled = False
            self._apply_probes_once(self._connection)
        return self._connection

    def _register_pgvector_types(self, conn) -> None:
        """Register pgvector's adapters, tolerating a not-yet-created extension.

        Kept as a method rather than calling :func:`pgconn.configure_pooled_connection`
        directly because ``self._register_vector`` is the seam the tests patch.
        """
        try:
            self._register_vector(conn)
        except Exception as e:
            logging.debug("pgvector types not registered yet: %s", e)

    def _apply_probes_once(self, conn) -> None:
        """Set ``ivfflat.probes`` once per physical connection and table.

        A pooled connection outlives the store that checked it out, and the
        ``SET`` is session-level, so the probe lookup must not repeat on every
        checkout. The marker lives on the connection object itself because that
        is what the pool recycles.
        """
        if getattr(conn, "_docsgpt_probes_table", None) == self._table_name:
            return
        self._apply_ivfflat_probes(conn)
        try:
            # ``SET`` (not SET LOCAL) is undone by a rollback, so make it stick
            # before any query runs on this connection.
            conn.commit()
            conn._docsgpt_probes_table = self._table_name
        except Exception as e:  # never let session tuning break a query
            logging.debug("Could not persist ivfflat.probes: %s", e)

    def _ivfflat_lists(self, conn) -> Optional[int]:
        """Return the ``lists`` value of this table's IVFFlat index, if any.

        Cached per table because it only changes when the index is rebuilt.
        """
        if self._table_name in _IVFFLAT_LISTS_CACHE:
            return _IVFFLAT_LISTS_CACHE[self._table_name]
        lists = None
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT indexdef FROM pg_indexes "
                    "WHERE tablename = %s AND indexdef ILIKE %s",
                    (self._table_name, "%ivfflat%"),
                )
                row = cursor.fetchone()
            if row:
                match = re.search(r"lists\s*=\s*'?(\d+)", row[0])
                if match:
                    lists = int(match.group(1))
        except Exception as e:  # index introspection must never break search
            logging.debug("Could not read IVFFlat lists for %s: %s", self._table_name, e)
        # Only cache a hit: an index may be created after this process booted,
        # and caching None would keep probes unset for the process's lifetime.
        if lists:
            _IVFFLAT_LISTS_CACHE[self._table_name] = lists
        return lists

    def _apply_ivfflat_probes(self, conn) -> None:
        """Raise ``ivfflat.probes`` so a filtered search cannot come back empty.

        An IVFFlat index partitions vectors into ``lists`` clusters and the
        default ``probes = 1`` scans exactly one of them. Our searches filter by
        ``source_id`` *after* the index picks candidates, so with one probe the
        candidates frequently all belong to other sources and the query returns
        nothing — retrieval reports zero documents and the model answers with no
        source material, silently. ``sqrt(lists)`` is pgvector's own recall
        guidance and costs a proportional amount of scan.
        """
        probes = settings.PGVECTOR_IVFFLAT_PROBES
        if probes is None:
            lists = self._ivfflat_lists(conn)
            if not lists:
                return
            probes = max(1, math.isqrt(lists))
        try:
            with conn.cursor() as cursor:
                cursor.execute(f"SET ivfflat.probes = {int(probes)};")
        except Exception as e:  # older pgvector / no index — search still works
            logging.debug("Could not set ivfflat.probes: %s", e)

    @staticmethod
    def create_schema(
        conn,
        *,
        table_name: str = "documents",
        vector_column: str = "embedding",
        text_column: str = "text",
        metadata_column: str = "metadata",
        dimension: int = DEFAULT_EMBEDDING_DIM,
    ) -> None:
        """Create the extension, table and indexes on ``conn`` without committing.

        Shared by the boot hook (``ensure_vector_schema``) and the store's own
        write-path safety net; the caller owns the transaction.

        Args:
            conn: Open psycopg connection.
            table_name: Documents table to create.
            vector_column: Embedding column name.
            text_column: Chunk-text column name.
            metadata_column: JSONB metadata column name.
            dimension: Width of the embedding vectors.
        """
        cursor = conn.cursor()

        try:
            # Enable pgvector extension
            cursor.execute("CREATE EXTENSION IF NOT EXISTS vector;")

            # Create table with vector column
            create_table_query = f"""
            CREATE TABLE IF NOT EXISTS {table_name} (
                id SERIAL PRIMARY KEY,
                {text_column} TEXT NOT NULL,
                {vector_column} vector({dimension}),
                {metadata_column} JSONB,
                source_id TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """
            cursor.execute(create_table_query)

            # NO vector index is created here, deliberately.
            #
            # This runs when the table is first created, i.e. on an EMPTY
            # table. IVFFlat computes its cluster centroids at build time, so
            # an index built on no rows gets random centroids and never
            # recovers — measured recall 0.06 once 5k rows are added. Combined
            # with our ``WHERE source_id = ...`` post-filter, that returned
            # ZERO rows for sources with hundreds of chunks: retrieval reported
            # no documents and the model answered from nothing, silently.
            # pgvector only warns when sampled_rows < lists, so the common bad
            # case is silent.
            #
            # Exact search is correct and fast well past the sizes most
            # deployments ever reach. Add an index deliberately, sized to real
            # data, once a corpus is large enough to need one.

            # The word-rarity index beside the vectors (``docsgpt.vectorstore.lexical``):
            # one row per chunk, written with it and deleted with it. Created
            # empty, so its GIN index builds instantly; existing chunks are
            # indexed by the ``index-lexical`` sweep.
            lexical = lexical_table_name(table_name)
            cursor.execute(f"""
            CREATE TABLE IF NOT EXISTS {lexical} (
                id INTEGER PRIMARY KEY REFERENCES {table_name}(id) ON DELETE CASCADE,
                source_id TEXT NOT NULL,
                doc_key TEXT NOT NULL,
                terms TSVECTOR NOT NULL,
                length INTEGER NOT NULL,
                version SMALLINT NOT NULL
            );
            """)

            indexes = {
                # source_id filtering.
                f"{table_name}_source_id_idx": f"CREATE INDEX IF NOT EXISTS {table_name}_source_id_idx "
                f"ON {table_name} (source_id);",
                # Functional GIN index backing keyword_search full-text queries.
                f"{table_name}_text_fts_idx": f"CREATE INDEX IF NOT EXISTS {table_name}_text_fts_idx "
                f"ON {table_name} USING gin(to_tsvector('english', {text_column}));",
                f"{lexical}_terms_idx": f"CREATE INDEX IF NOT EXISTS {lexical}_terms_idx ON {lexical} USING gin(terms);",
                # A document key can be a long path or URL, so its hash is indexed, as the catalog does.
                f"{lexical}_source_doc_idx": f"CREATE INDEX IF NOT EXISTS {lexical}_source_doc_idx "
                f"ON {lexical} (source_id, md5(doc_key));",
            }
            # Only the missing ones: ``CREATE INDEX IF NOT EXISTS`` takes its table's
            # SHARE lock before it looks for the index, so on an existing schema it
            # would wait out a concurrent build (``ensure_document_key_index``), and
            # hold every chunk write queued behind it meanwhile.
            cursor.execute(
                "SELECT name FROM unnest(%s::text[]) AS name WHERE to_regclass(name) IS NULL;",
                ([*indexes, document_key_index_name(table_name), source_order_index_name(table_name)],),
            )
            missing = {row[0] for row in cursor.fetchall()}
            for name, statement in indexes.items():
                if name in missing:
                    cursor.execute(statement)
            # The index that reads a document's chunks by key. Built here only on an empty
            # table, where it is instant: on a filled one a plain build would hold chunk
            # writes for its whole length, so ``ensure_document_key_index`` builds it
            # concurrently from the ``index-lexical`` sweep or ``docsgpt lexical-index``.
            # So is the one the side tables' sweep goes through a source's chunks by (``ensure_source_order_index``).
            built_on_empty = [
                (name, statement) for name, statement in (
                    (document_key_index_name(table_name), document_key_index_sql(table_name, metadata_column)),
                    (source_order_index_name(table_name), source_order_index_sql(table_name)),
                ) if name in missing
            ]
            if built_on_empty:
                cursor.execute(f"SELECT NOT EXISTS (SELECT 1 FROM {table_name});")  # nosec B608
                row = cursor.fetchone()
                if row and row[0] is True:
                    for _, statement in built_on_empty:
                        cursor.execute(statement)
            # The side tables with what keeps them, under a savepoint: unable to fail the caller (a role that
            # does not own them, a lock not granted in time).
            ensure_side_schema(cursor, table_name, metadata_column, vector_column)
        finally:
            cursor.close()

    @staticmethod
    def table_dimension(
        conn, table_name: str = "documents", vector_column: str = "embedding"
    ) -> Optional[int]:
        """Width declared by the table's vector column, or ``None`` if unknown.

        ``None`` means the table is absent or the column is not a ``vector``.
        """
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT to_regclass(%s);", (table_name,))
            row = cursor.fetchone()
            if not row or row[0] is None:
                return None
            cursor.execute(
                "SELECT format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
                "WHERE a.attrelid = %s::regclass AND a.attname = %s "
                "AND NOT a.attisdropped",
                (table_name, vector_column),
            )
            row = cursor.fetchone()
            if not row or not row[0]:
                return None
            match = re.search(r"vector\((\d+)\)", str(row[0]))
            return int(match.group(1)) if match else None
        finally:
            cursor.close()

    def _ensure_table_exists(self) -> None:
        """Create this store's schema under an advisory lock, then commit."""
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            try:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s));", (SCHEMA_LOCK_KEY,)
                )
            finally:
                cursor.close()
            self.create_schema(
                conn,
                table_name=self._table_name,
                vector_column=self._vector_column,
                text_column=self._text_column,
                metadata_column=self._metadata_column,
                dimension=getattr(self._embedding, "dimension", DEFAULT_EMBEDDING_DIM),
            )
            conn.commit()
            # The extension may have just been created; pick up its adapters so
            # the insert that follows can bind a vector.
            self._register_pgvector_types(conn)
        except Exception as e:
            conn.rollback()
            logging.error(f"Error creating table: {e}")
            raise

    def _ensure_schema_once(self) -> None:
        """Create the schema on this instance's first write, at most once.

        Readers never create schema — boot owns it. This is the safety net for a
        process that never ran the boot hook (scripts, tests, the first ingest on
        a brand-new deployment); a read against a missing table surfaces
        psycopg's own error, like every other store.
        """
        if self._schema_ensured:
            return
        self._ensure_table_exists()
        self._schema_ensured = True

    score_kind = "cosine_similarity"

    def search(
        self,
        question: str,
        k: int = 2,
        *args,
        score_threshold: float = None,
        query_vector: Optional[List[float]] = None,
        **kwargs,
    ) -> List[Document]:
        """Search for similar documents using vector similarity.

        Args:
            question: The query string.
            k: Maximum number of results.
            score_threshold: Optional cosine-similarity floor in ``[0, 1]``.
                Cosine distance = ``1 - similarity``; rows with similarity below
                the threshold (distance above ``1 - threshold``) are dropped.
            query_vector: Precomputed embedding of ``question``. Supplied by a
                caller searching several sources with one query, so the query is
                embedded once instead of once per store.
        """
        return [
            doc
            for doc, _ in self.search_with_scores(
                question,
                k,
                *args,
                score_threshold=score_threshold,
                query_vector=query_vector,
                **kwargs,
            )
        ]

    def _scope_sql(self, doc_ids: Optional[List[str]]) -> Tuple[str, tuple]:
        """The WHERE clause scoping a keyword search to this source (and to ``doc_ids``' chunks), with its values."""
        if doc_ids is None:
            return "WHERE source_id = %s ", (self._source_id,)
        return (
            f"WHERE source_id = %s AND {self._metadata_column}->>'doc_id' = ANY(%s) ",
            (self._source_id, doc_ids),
        )

    def _nearest_sql(self, lean: bool = False) -> str:
        """Build the nearest-neighbour SELECT over this source, the one a vector index may answer.

        Identifiers (table/column names) come from this instance's
        construction, never from a request, so they cannot be interpolated by a
        caller; the query *values* are always bound parameters. ``lean`` reads
        no text and the metadata without ``parent_text``. A search filtered to
        documents never runs it (:meth:`_exact_sql`).

        No tie-break column follows the distance in ``ORDER BY``: one would stop
        an HNSW index from returning rows in its own order.
        """
        columns = (
            f"'' AS {self._text_column}, {without_parent_text(self._metadata_column)}" if lean
            else f"{self._text_column}, {self._metadata_column}"
        )
        return (
            f"SELECT id, {columns}, "
            f"({self._vector_column} <=> %s::vector) AS distance "
            f"FROM {self._table_name} "
            "WHERE source_id = %s "
            f"ORDER BY {self._vector_column} <=> %s::vector "
            "LIMIT %s;"
        )

    def _nearest_params(self, query_vector, k: int) -> tuple:
        """The values of :meth:`_nearest_sql`, in placeholder order."""
        return (query_vector, self._source_id, query_vector, k)

    def _scope_arms(self, doc_ids: Optional[Sequence[str]] = None) -> List[Tuple[str, tuple]]:
        """WHERE conditions that together pick this source's chunks (only ``doc_ids``' when given), with their values.

        Without ``doc_ids``, one: the source, through its ``source_id`` index.
        With them, the ids that are their chunks' document key
        (:func:`doc_id_is_its_key`) are found through the document-key index
        (``{table}_source_doc_key_idx``, the ``md5`` of :func:`document_key_sql`
        as the index is defined) with the ``doc_id`` checked again on each row,
        so only those documents' chunks are read. Any other id (blank, or the
        text of a non-string JSON value) has chunks keyed by their ``source``;
        those are found among the source's chunks, never the whole table's.
        Without the index (a table filled before it, until the ``index-lexical``
        sweep builds it) the first arm reads through the ``source_id`` index
        too: slower, the same rows. A row has one ``doc_id``, so no row is in
        two arms.

        Args:
            doc_ids: The documents' ids, or None for the whole source.

        Returns:
            list: ``(condition, values)`` pairs, at least one.
        """
        if doc_ids is None:
            return [("source_id = %s", (self._source_id,))]
        meta = self._metadata_column
        wanted = {str(doc_id) for doc_id in doc_ids}
        keyed = sorted(doc_id for doc_id in wanted if doc_id_is_its_key(doc_id))
        other = sorted(wanted.difference(keyed))
        arms: List[Tuple[str, tuple]] = []
        if keyed:
            arms.append((
                f"source_id = %s AND md5({document_key_sql(meta)}) = ANY(%s) AND {meta}->>'doc_id' = ANY(%s)",
                (self._source_id, _md5_keys(keyed), keyed),
            ))
        if other or not arms:
            arms.append((f"source_id = %s AND {meta}->>'doc_id' = ANY(%s)", (self._source_id, other)))
        return arms

    def _exact_sql(
        self, query_vector, k: int, doc_ids: Optional[Sequence[str]] = None, lean: bool = False,
    ) -> Tuple[str, tuple]:
        """The exact top ``k`` of this source's chunks (only ``doc_ids``' when given), with its values.

        The chunks are picked by :meth:`_scope_arms` and measured in a
        materialized CTE, which no vector index can answer: a source's partial
        HNSW index is never used, and nothing outside the source is read. The
        top ``k`` are ordered by distance, ties by row id, chunks with no
        vector (a NULL distance) last, as an exact ``ORDER BY ... LIMIT`` puts
        them; only those ``k`` rows' text and metadata are read, each by its
        primary key (a lateral read, ``OFFSET 0``: joined, the planner could
        walk the whole table for them).

        Args:
            query_vector: The embedded query.
            k: Most rows returned.
            doc_ids: The documents the search is scoped to, if any.
            lean: Read no text and the metadata without ``parent_text``, as :meth:`_nearest_sql` does.

        Returns:
            tuple: The statement and its values; rows are ``(id, text, metadata, distance)``.
        """
        arms = self._scope_arms(doc_ids)
        picked = " UNION ALL ".join(
            f"SELECT id, {self._vector_column} <=> %s::vector AS distance "  # nosec B608
            f"FROM {self._table_name} WHERE {where}"
            for where, _ in arms
        )
        columns = (
            f"'' AS t, {without_parent_text('d.' + self._metadata_column)} AS m" if lean
            else f"d.{self._text_column} AS t, d.{self._metadata_column} AS m"
        )
        values = [value for _, arm in arms for value in (query_vector, *arm)]
        return (
            f"WITH scoped AS MATERIALIZED ({picked}), "  # nosec B608
            "nearest AS (SELECT id, distance FROM scoped ORDER BY distance, id LIMIT %s) "
            f"SELECT n.id, x.t, x.m, n.distance FROM nearest n CROSS JOIN LATERAL (SELECT {columns} "
            f"FROM {self._table_name} d WHERE d.id = n.id OFFSET 0) x "
            "ORDER BY n.distance, n.id;",
            (*values, int(k)),
        )

    def _exact_search(
        self, cursor, query_vector, k: int, ann_results: list, doc_ids: Optional[List[str]] = None,
        lean: bool = False,
    ) -> list:
        """Redo a short indexed search exactly, when the source (or its filtered documents) has more rows.

        Rows are counted only up to ``k``: whether the search came back short
        is all the count decides, so a large source is not counted whole. The
        count and the exact read pick rows as :meth:`_exact_sql` does, so
        neither reads past the source (or the documents): no planner setting
        is changed, and no plan scans the whole table.

        Args:
            cursor: Open cursor on the search connection.
            query_vector: The embedded query.
            k: Requested top-k.
            ann_results: What the indexed search returned.
            doc_ids: The documents the search is scoped to, if any.
            lean: Read the rows as :meth:`_nearest_sql` does with ``lean``.

        Returns:
            list: Exact rows when the indexed search under-returned, otherwise
            ``ann_results`` unchanged.
        """
        try:
            arms = self._scope_arms(doc_ids)
            picked = " UNION ALL ".join(f"SELECT 1 FROM {self._table_name} WHERE {where}" for where, _ in arms)
            cursor.execute(
                f"SELECT count(*) FROM ({picked} LIMIT %s) available;",  # nosec B608
                (*(value for _, arm in arms for value in arm), int(k)),
            )
            available = cursor.fetchone()[0]
            if len(ann_results) >= min(k, available):
                return ann_results

            cursor.execute(*self._exact_sql(query_vector, k, doc_ids, lean), prepare=False)
            exact = cursor.fetchall()
            if len(exact) > len(ann_results):
                logging.info(
                    "Vector index under-returned for source %s (%d of %d); "
                    "used exact search instead.",
                    self._source_id, len(ann_results), min(k, available),
                )
                return exact
            return ann_results
        except Exception as e:
            # Never let the safety net take down the search it is protecting —
            # but roll back, or the aborted transaction poisons the connection
            # and every later search on this store returns nothing.
            logging.warning("Exact-search fallback failed: %s", e)
            try:
                cursor.connection.rollback()
            except Exception:
                # Connection already gone; nothing left to roll back.
                pass
            return ann_results

    def search_with_scores(
        self,
        question: str,
        k: int = 2,
        *args,
        score_threshold: float = None,
        query_vector: Optional[List[float]] = None,
        **kwargs,
    ) -> List[tuple]:
        """Same search as :meth:`search`, pairing each hit (carrying its row id) with its similarity.

        The score is the cosine similarity (``1 - cosine_distance``) — the exact
        quantity ``score_threshold`` is compared against, so a caller can read a
        result's score and pick a threshold from it directly.

        Args:
            query_vector: Precomputed embedding of ``question``; when given the
                store skips embedding the query itself.
            doc_ids: Search only these documents' chunks (``filtered_search``,
                D28), in the query: exactly, never through a vector index
                (:meth:`_exact_sql`).
            lean: Return :class:`LeanDocument` hits, without text or
                ``parent_text`` (:meth:`chunks_by_ids` reads them in full).
        """
        doc_ids = kwargs.pop("doc_ids", None)
        lean = bool(kwargs.pop("lean", False))
        if doc_ids is not None:
            doc_ids = sorted(str(doc_id) for doc_id in doc_ids)
            if not doc_ids:
                return []
        if query_vector is None:
            query_vector = self._embedding.embed_query(question)

        conn = self._get_connection()
        cursor = conn.cursor()

        try:
            # One statement alone, so in autocommit: no BEGIN and COMMIT around it. Never
            # prepared: a prepared statement can run a generic plan, which a source's
            # partial index (``WHERE source_id = '<id>'``) can never match.
            with self._autocommit_read(conn):
                if doc_ids is None:
                    cursor.execute(self._nearest_sql(lean), self._nearest_params(query_vector, k), prepare=False)
                else:
                    # A few documents' chunks are read exactly, found through the document-key index: a vector
                    # index walks the whole source for them, and with a bounded scan comes back short.
                    cursor.execute(*self._exact_sql(query_vector, k, doc_ids, lean), prepare=False)
                results = cursor.fetchall()

            # An ANN index filters ``source_id`` *after* choosing candidates, so
            # a source holding a small share of the table can come back short —
            # or empty — no matter how the index is tuned. Raising probes /
            # ef_search only moves that threshold. When the result looks short,
            # redo the query exactly: correctness is worth one extra scan, and a
            # silent empty result reaches the model as "no documents exist".
            if doc_ids is None and len(results) < k:
                results = self._exact_search(cursor, query_vector, k, results, lean=lean)

            max_distance = None
            if score_threshold is not None:
                max_distance = 1.0 - float(score_threshold)

            documents = []
            for row_id, text, metadata, distance in results:
                if max_distance is not None and distance is not None and distance > max_distance:
                    continue
                metadata = metadata or {}
                score = None if distance is None else 1.0 - float(distance)
                hit = (LeanDocument if lean else Document)(page_content=text, metadata=metadata, doc_id=str(row_id))
                documents.append((hit, score))

            # End the read transaction. On a persistent (pooled) connection an
            # uncommitted SELECT leaves the backend "idle in transaction",
            # pinning a snapshot and blocking VACUUM for as long as the store
            # lives.
            conn.commit()
            return documents

        except Exception as e:
            if getattr(self, "_helper", False):
                # A read beside the search: its caller runs it again on the search's own connection.
                raise
            logging.error(f"Error searching documents: {e}", exc_info=True)
            try:
                conn.rollback()
            except Exception:
                # Connection already gone; nothing left to roll back.
                pass
            return []
        finally:
            cursor.close()

    def keyword_search(
        self, question: str, k: int = 10, doc_ids: Optional[Iterable[str]] = None,
    ) -> List[Document]:
        """Full-text keyword search using Postgres ``websearch_to_tsquery``.

        Returns the same ``Document`` shape as :meth:`search`. The question is
        bound as a query parameter (never interpolated) to prevent injection.

        Args:
            question: The search text.
            k: How many hits at most.
            doc_ids: Search only these documents' chunks, before the ``LIMIT``
                (D28); an empty set finds nothing.

        Returns:
            The hits, best first.
        """
        if doc_ids is not None:
            doc_ids = sorted(str(doc_id) for doc_id in doc_ids)
            if not doc_ids:
                return []
        conn = self._get_connection()
        cursor = conn.cursor()

        try:
            scope, scope_values = self._scope_sql(doc_ids)
            keyword_query = f"""
            SELECT {self._text_column}, {self._metadata_column},
                   ts_rank(
                       to_tsvector('english', {self._text_column}),
                       websearch_to_tsquery('english', %s)
                   ) AS rank
            FROM {self._table_name}
            {scope}
              AND to_tsvector('english', {self._text_column})
                  @@ websearch_to_tsquery('english', %s)
            ORDER BY rank DESC
            LIMIT %s;
            """

            cursor.execute(
                keyword_query, (question, *scope_values, question, k)
            )
            results = cursor.fetchall()

            documents = []
            for text, metadata, _rank in results:
                metadata = metadata or {}
                documents.append(Document(page_content=text, metadata=metadata))

            conn.commit()
            return documents

        except Exception as e:
            logging.error(f"Error in keyword search: {e}", exc_info=True)
            try:
                conn.rollback()
            except Exception:
                # Connection already gone; nothing left to roll back.
                pass
            return []
        finally:
            cursor.close()

    # ---- Word-rarity index (``lexical_index``) ----

    @property
    def _lexical_table(self) -> str:
        """This store's index table (``documents_lexical``)."""
        return lexical_table_name(self._table_name)

    def _generation_key(self) -> str:
        return f"{_CACHE_PREFIX}gen:{self._table_name}:{self._source_id}"

    def _generation(self) -> str:
        """The source's index generation in Redis (``"0"`` before its first write, or without Redis)."""
        value = _cache_get([self._generation_key()])[0]
        return str(value) if value is not None else "0"

    def _status_cache_key(self, generation: Optional[str] = None) -> str:
        generation = self._generation() if generation is None else generation
        return f"{_CACHE_PREFIX}status:{self._table_name}:{self._source_id}:{generation}"

    def _index_changed(self) -> None:
        """After a committed delete (its index rows go with it), move the source's generation on."""
        self._lexical_written = True
        self._bump_generation()

    def _bump_generation(self) -> None:
        """After a commit that wrote index rows, move the source's generation on so no cached value outlives it.

        Called after the commit, not before: a status read between an index
        write and its commit is cached under the old generation and never read
        again.
        """
        if self.__dict__.pop("_lexical_written", False):
            _cache_incr(self._generation_key())

    def _lexical_statement(self, cursor, sql: str, params: Any, many: bool = False) -> bool:
        """Run one index statement inside the caller's transaction, under a savepoint.

        The index is derived data: a statement that fails once its savepoint
        is open (a table an older boot never created, a malformed row) does
        not fail the chunk write it rides on. It is logged, rolled back to the
        savepoint, and the chunks are left for the ``index-lexical`` sweep;
        until then the source counts as not indexed and searches without the
        index. A savepoint that can't be opened, or returned to, leaves the
        transaction aborted, and its commit would drop the chunk write too:
        that error is raised, and the chunk write fails.

        Args:
            cursor: The open cursor of the chunk write.
            sql: The statement; only internal names are interpolated.
            params: Its parameters, or a sequence of them with ``many``.
            many: Run it once per parameter set.

        Returns:
            bool: Whether it ran.

        Raises:
            Exception: The savepoint could not be opened or rolled back to.
        """
        # A savepoint that can't be opened leaves the transaction aborted: its COMMIT would roll the chunk
        # write back, so the error is raised and the write fails.
        cursor.execute("SAVEPOINT docsgpt_lexical;")
        self._lexical_written = True
        try:
            if many:
                cursor.executemany(sql, params)
            else:
                cursor.execute(sql, params)
            cursor.execute("RELEASE SAVEPOINT docsgpt_lexical;")
            return True
        except Exception:
            logging.warning(
                "Writing the lexical index of %s failed; the sweep indexes it later", self._source_id, exc_info=True,
            )
            # A transaction that can't return to its savepoint is aborted: its
            # COMMIT would roll the chunk write back, so the write must fail.
            cursor.execute("ROLLBACK TO SAVEPOINT docsgpt_lexical;")
            return False

    def _side_tables(self) -> Tuple[bool, bool]:
        """Whether this table's layout and half-precision side tables are there for this role to read.

        There: made, in the vectors table's own schema (where the triggers
        write, so a read that resolves names by ``search_path`` reads the
        table they keep), with the ready table beside them, and this role
        allowed to read both (a role that may not reads the old way). Only
        whether to try: whether a source reads through them is asked in each
        read itself (:func:`side_ready_sql`). Asked once per process and table
        every :data:`SIDE_TABLE_RECHECK_SECONDS`, on the store's connection, as
        a read of its own when it is idle, else under a savepoint, so a failure
        never aborts the caller's transaction.

        Returns:
            tuple: ``(layout, dense)``.
        """
        key = (self._connection_string, self._table_name)
        found = _SIDE_TABLES.get(key)
        if found is not None and time.monotonic() - found[0] < SIDE_TABLE_RECHECK_SECONDS:
            return found[1]
        there = (
            "coalesce(has_table_privilege(to_regclass(%s), 'SELECT'), false) "
            "AND coalesce((SELECT relnamespace FROM pg_class WHERE oid = to_regclass(%s)) "
            "= (SELECT relnamespace FROM pg_class WHERE oid = to_regclass(%s)), false)"
        )
        ready, table = side_ready_table_name(self._table_name), self._table_name
        layout, dense = layout_table_name(table), dense_table_name(table)
        try:
            conn = self._get_connection()
            row = self._probe(
                conn, f"SELECT {there} AND {there}, {there} AND {there};",
                (ready, ready, table, layout, layout, table, ready, ready, table, dense, dense, table),
            )
            state = (row[0] is True, row[1] is True)
        except Exception:
            logging.debug("could not look up the side tables of %s", self._table_name, exc_info=True)
            return False, False
        _SIDE_TABLES[key] = (time.monotonic(), state)
        return state

    def _probe(self, conn, sql: str, params: tuple) -> Any:
        """One catalog row, read without touching the caller's transaction (:func:`probe`)."""
        return probe(conn, sql, params)

    def _write_lexical(self, cursor, rows: Iterable[Tuple[Any, str, Dict[str, Any]]]) -> bool:
        """Write the index rows of ``(id, text, metadata)`` chunks in the caller's transaction.

        Their half-precision rows follow from the database's triggers
        (:func:`side_trigger_sql`), in the same statement.

        Args:
            cursor: The open cursor of the chunk write.
            rows: The chunks just written.

        Returns:
            bool: Whether the rows were written.
        """
        entries = term_rows(rows)
        if not entries:
            return True
        statement = (
            f"INSERT INTO {self._lexical_table} (id, source_id, doc_key, terms, length, version) "  # nosec B608
            "VALUES (%s, %s, %s, %s::tsvector, %s, %s) "
            "ON CONFLICT (id) DO UPDATE SET source_id = EXCLUDED.source_id, doc_key = EXCLUDED.doc_key, "
            "terms = EXCLUDED.terms, length = EXCLUDED.length, version = EXCLUDED.version;"
        )
        params = [
            (row_id, self._source_id, key, literal, length, LEXICAL_VERSION) for row_id, key, literal, length in entries
        ]
        if self._lexical_statement(cursor, statement, params, many=True):
            return True
        # An edited chunk's old row would still read as current: drop it, so the chunk counts as not indexed
        # (the source searches without the index) until the sweep writes it.
        self._lexical_statement(
            cursor,
            f"DELETE FROM {self._lexical_table} WHERE id = ANY(%s);",  # nosec B608
            ([row_id for row_id, _, _, _ in entries],),
        )
        return False

    def _reindex_lexical(self, cursor, chunk_ids: Sequence[int]) -> None:
        """Write the index rows of this source's chunks ``chunk_ids`` again, from their stored text and metadata."""
        ids = sorted({int(chunk_id) for chunk_id in chunk_ids})
        if not ids:
            return
        cursor.execute(
            f"SELECT id, {self._text_column}, {self._metadata_column} FROM {self._table_name} "  # nosec B608
            "WHERE id = ANY(%s) AND source_id = %s;",
            (ids, self._source_id),
        )
        self._write_lexical(cursor, cursor.fetchall())

    def lexical_status(self) -> LexicalStatus:
        """How far this source's index is written: its chunks, its rows of the current version, their mean length.

        Cached in Redis for ``LEXICAL_STATUS_TTL`` seconds under the source's
        index generation, which a committed index write moves on.

        Returns:
            LexicalStatus: The status; ``ready`` when every chunk has a row.

        Raises:
            Exception: The database could not be read.
        """
        key = self._status_cache_key(self._generation())
        cached = _cache_get([key])[0]
        if cached:
            try:
                data = json.loads(cached)
                return LexicalStatus(int(data["chunks"]), int(data["indexed"]), float(data["avg_length"]))
            except (ValueError, KeyError, TypeError):
                pass
        rows = self._run_statement(
            f"SELECT (SELECT count(*) FROM {self._table_name} WHERE source_id = %s), "  # nosec B608
            f"count(*), COALESCE(avg(length), 0) FROM {self._lexical_table} WHERE source_id = %s AND version = %s;",
            (self._source_id, self._source_id, LEXICAL_VERSION),
            fetch=True,
        )
        chunks, indexed, avg_length = rows[0]
        status = LexicalStatus(int(chunks or 0), int(indexed or 0), float(avg_length or 0.0))
        _cache_set(
            {key: json.dumps({"chunks": status.chunks, "indexed": status.indexed, "avg_length": status.avg_length})},
            LEXICAL_STATUS_TTL,
        )
        return status

    def lexical_df(self, terms: Sequence[str], chunks: int) -> Dict[str, int]:
        """How many of this source's chunks hold each term (its document frequency).

        Each term is counted once and cached in Redis for ``LEXICAL_DF_TTL``
        seconds, under the source's index generation and chunk count, so an
        index write (a new chunk, an edit, a rename) has the counts read again.

        Args:
            terms: Terms of ``lexical.tokenize``.
            chunks: The source's chunk count (``lexical_status().chunks``).

        Returns:
            dict: ``{term: chunks holding it}`` for every term.
        """
        terms = [term for term in dict.fromkeys(terms) if tsquery_literal([term])]
        if not terms:
            return {}
        prefix = f"{_CACHE_PREFIX}df:{self._table_name}:{self._source_id}:{self._generation()}:{chunks}:"
        keys = [prefix + term for term in terms]
        found: Dict[str, int] = {}
        missing = []
        for term, value in zip(terms, _cache_get(keys)):
            if value is not None and str(value).isdigit():
                found[term] = int(value)
            else:
                missing.append(term)
        if missing:
            counts = ", ".join(
                f"(SELECT count(*) FROM {self._lexical_table} "  # nosec B608
                "WHERE source_id = %s AND version = %s AND terms @@ %s::tsquery)"
                for _ in missing
            )
            params: List[Any] = []
            for term in missing:
                params += [self._source_id, LEXICAL_VERSION, tsquery_literal([term])]
            row = self._run_statement(f"SELECT {counts};", tuple(params), fetch=True)[0]
            fresh = {term: int(count or 0) for term, count in zip(missing, row)}
            found.update(fresh)
            _cache_set({prefix + term: str(count) for term, count in fresh.items()}, LEXICAL_DF_TTL)
        return found

    def _lexical_scope(self, doc_keys: Optional[Sequence[str]], doc_ids: Optional[Sequence[str]]) -> Tuple[str, list]:
        """Extra WHERE conditions narrowing an index query to documents, with their values."""
        clauses, values = [], []
        if doc_keys is not None:
            clauses.append("AND md5(l.doc_key) = ANY(%s) ")
            values.append(_md5_keys(doc_keys))
        if doc_ids is not None:
            clauses.append(f"AND d.{self._metadata_column}->>'doc_id' = ANY(%s) ")
            values.append(sorted(str(doc_id) for doc_id in doc_ids))
        return "".join(clauses), values

    def lexical_rank(
        self,
        weights: Dict[str, float],
        select: Sequence[str],
        k: int,
        avg_length: float,
        doc_keys: Optional[Sequence[str]] = None,
        doc_ids: Optional[Sequence[str]] = None,
        lean: Optional[str] = None,
    ) -> List[Tuple[Document, float]]:
        """This source's chunks holding any of ``select``, ranked by BM25 over ``weights``.

        Every term in ``weights`` scores (its weight is its IDF); only the
        ``select`` terms pick rows, so a term common enough to match half the
        source adds to a score without reading half the source. A term's
        frequency in a chunk is read through ``ts_rank`` of that term alone,
        which grows with the term's occurrences and saturates (capped at
        ``lexical.MAX_POSITIONS``); BM25's ``k1``/``b`` apply to it as to a count.

        Args:
            weights: ``{term: idf}``.
            select: The terms a row must hold one of.
            k: Most rows returned.
            avg_length: The source's mean row length, for BM25's length normalisation.
            doc_keys: Only these documents (``lexical.document_key``).
            doc_ids: Only chunks of these catalog documents (``doc_id``, a document filter).
            lean: Return :class:`LeanDocument` hits, ranked on the index table
                alone with the chunks read for the top ``k`` only: ``"meta"``
                with their metadata without ``parent_text`` (no text), ``"key"``
                with their document key alone (the top ``k`` chunks' key now,
                as the full read's metadata gives it; the index rows' key only
                picks the candidates).

        Returns:
            list: ``(Document, score)``, best first; the Document's ``doc_id`` is the chunk's row id.
        """
        terms = [term for term, weight in weights.items() if weight > 0 and tsquery_literal([term])]
        match = tsquery_literal([term for term in select if term in terms])
        if not terms or not match or k <= 0:
            return []
        if (doc_keys is not None and not doc_keys) or (doc_ids is not None and not doc_ids):
            return []
        ranks = ", ".join(
            f"ts_rank('{{1,1,1,1}}'::float4[], l.terms, %s::tsquery, 0) AS s{index}" for index in range(len(terms))
        )
        norm = f"({BM25_K1} * ({1 - BM25_B} + {BM25_B} * l.length / %s::float8))"
        score = " + ".join(
            f"%s::float8 * r.s{index} * {BM25_K1 + 1} / (r.s{index} + {norm})" for index in range(len(terms))
        )
        scope, scope_values = self._lexical_scope(doc_keys, doc_ids)
        # A lean hit's document is its chunk's key now, by Python's rule (as the full read's metadata gives it);
        # the index row's key, written at indexing, only picks the candidates.
        key_now = f"jsonb_build_object('doc_id', {document_key_exact_sql('d.' + self._metadata_column)})"
        if lean and doc_ids is None:
            # Ranked on the index rows alone; the chunks are read for the top k only.
            outer = (
                f"SELECT ranked.id, '' AS text, {key_now}, ranked.score "
                if lean == "key" else
                f"SELECT ranked.id, '' AS text, {without_parent_text('d.' + self._metadata_column)}, ranked.score "
            ) + f"FROM ranked JOIN {self._table_name} d ON d.id = ranked.id "
            sql = (
                f"WITH ranked AS (SELECT l.id, {score} AS score "  # nosec B608
                f"FROM {self._lexical_table} l CROSS JOIN LATERAL (SELECT {ranks}) r "
                "WHERE l.source_id = %s AND l.version = %s AND l.terms @@ %s::tsquery "
                f"{scope}"
                "ORDER BY score DESC, l.id LIMIT %s) "
                f"{outer}"
                "ORDER BY ranked.score DESC, ranked.id;"
            )
        else:
            if lean == "key":
                columns = f"d.id, '' AS text, {key_now}"
            elif lean:
                columns = f"d.id, '' AS text, {without_parent_text('d.' + self._metadata_column)}"
            else:
                columns = f"d.id, d.{self._text_column}, d.{self._metadata_column}"
            sql = (
                f"SELECT {columns}, {score} AS score "  # nosec B608
                f"FROM {self._lexical_table} l JOIN {self._table_name} d ON d.id = l.id "
                f"CROSS JOIN LATERAL (SELECT {ranks}) r "
                "WHERE l.source_id = %s AND l.version = %s AND l.terms @@ %s::tsquery "
                f"{scope}"
                "ORDER BY score DESC, d.id LIMIT %s;"
            )
        avg = max(float(avg_length or 0.0), 1.0)
        params: List[Any] = []
        for term in terms:
            params += [float(weights[term]), avg]
        params += [tsquery_literal([term]) for term in terms]
        params += [self._source_id, LEXICAL_VERSION, match, *scope_values, int(k)]
        rows = self._run_statement(sql, tuple(params), fetch=True)
        kind = LeanDocument if lean else Document
        return [
            (kind(page_content=text, metadata=metadata or {}, doc_id=str(row_id)), float(row_score or 0.0))
            for row_id, text, metadata, row_score in rows
        ]

    def lexical_dense(
        self,
        query_vector: List[float],
        k: int,
        doc_keys: Sequence[str],
        doc_ids: Optional[Sequence[str]] = None,
        lean: bool = False,
    ) -> List[Tuple[Document, float]]:
        """The nearest chunks of some documents by the vector, for ranking inside them.

        Exact, nearest first, ties by row id. With ``lean`` on a source whose
        half-precision rows the sweep has checked complete, read through them
        (:meth:`_lexical_dense_half`): the same rows and scores.

        Args:
            query_vector: The embedded query.
            k: Most rows returned.
            doc_keys: The documents (``lexical.document_key``); none gives no rows.
            doc_ids: Only chunks of these catalog documents too (a document filter).
            lean: Return :class:`LeanDocument` hits holding only the row id and document key.

        Returns:
            list: ``(Document, cosine similarity)``, nearest first.
        """
        if not doc_keys or k <= 0 or (doc_ids is not None and not doc_ids):
            return []
        if lean and doc_ids is None and getattr(settings, "PGVECTOR_DENSE_SIDE_TABLE", True) is not False \
                and query_has_dense_copy(query_vector):
            half = self._lexical_dense_half(query_vector, k, doc_keys)
            if half is not None:
                return half
        scope, scope_values = self._lexical_scope(doc_keys, doc_ids)
        columns = (
            # The chunk's key now, as the full read's metadata gives it; the index row's only picks the candidates.
            f"d.id, '' AS text, jsonb_build_object('doc_id', {document_key_exact_sql('d.' + self._metadata_column)})"
            if lean else f"d.id, d.{self._text_column}, d.{self._metadata_column}"
        )
        rows = self._run_statement(
            f"SELECT {columns}, "  # nosec B608
            f"(d.{self._vector_column} <=> %s::vector) AS distance "
            f"FROM {self._lexical_table} l JOIN {self._table_name} d ON d.id = l.id "
            f"WHERE l.source_id = %s {scope}"
            # The row id breaks exact ties, so equal vectors come back in one order every time.
            f"ORDER BY d.{self._vector_column} <=> %s::vector, d.id LIMIT %s;",
            (query_vector, self._source_id, *scope_values, query_vector, int(k)),
            fetch=True,
        )
        kind = LeanDocument if lean else Document
        return [
            (
                kind(page_content=text, metadata=metadata or {}, doc_id=str(row_id)),
                0.0 if distance is None else 1.0 - float(distance),
            )
            for row_id, text, metadata, distance in rows
        ]

    def _lexical_dense_half(
        self, query_vector: List[float], k: int, doc_keys: Sequence[str],
    ) -> Optional[List[Tuple[Document, float]]]:
        """:meth:`lexical_dense`'s lean result, read through the half-precision side table; None to read the full.

        None when the source's half-precision rows are not checked complete
        under the side tables' generation now: the statement asks that itself
        (:func:`side_ready_sql`) and then reads nothing, so no cached answer can
        send it to rows left behind. None too when the read fails (a side table
        dropped since this process looked). The band's k-th distance is taken
        over the half-precision rows as they are: each has its index row (the
        foreign key's cascade), except after a delete by a writer in replica
        mode, which skips cascades and is not supported (:func:`side_trigger_sql`).

        The documents' half-precision rows are scanned (narrow, kept by
        document); every row whose half-precision distance is within
        :data:`DENSE_BAND` of the k-th such distance, and every row with no
        copy (NULL: out of half precision's range, or no vector) or no
        distance (NaN), is then measured with the full-precision expression of
        the plain query, one primary-key read per row, and the top k of those
        are returned. The band holds every row of the exact top k, so rows and
        scores are the plain query's. The caller checks that the query vector
        itself is in range (:func:`query_has_dense_copy`).

        Args:
            query_vector: The embedded query.
            k: Most rows returned.
            doc_keys: The documents.

        Returns:
            list | None: ``(LeanDocument, cosine similarity)``, nearest first, ties by row id.
        """
        by_hash = {_md5(key): str(key) for key in doc_keys if key}
        rows = self._side_read(
            "dense",
            f"WITH ok AS MATERIALIZED (SELECT {side_ready_sql(self._table_name, 'dense')} AS ok), "  # nosec B608
            "c AS MATERIALIZED (SELECT id, doc_hash, embedding <=> %s::vector::halfvec AS d16 "
            f"FROM {dense_table_name(self._table_name)} WHERE (SELECT ok FROM ok) AND source_id = %s "
            "AND doc_hash = ANY(%s::uuid[])), "
            "t AS (SELECT d16 FROM c ORDER BY d16 OFFSET %s LIMIT 1), "
            "b AS MATERIALIZED (SELECT id, doc_hash FROM c "
            "WHERE d16 IS NULL OR d16 = 'NaN'::float8 "
            "OR d16 <= COALESCE((SELECT d16 FROM t), 'Infinity'::float8) + %s) "
            # OFFSET 0 keeps each band row a primary-key read: joined, the planner may walk the whole table instead.
            # The index row of each band row is the source's, as the full read's join has it: a guard, which the
            # sweep's check keeps from ever dropping a row.
            # Each hit's document is its chunk's key now (as the full read's), read with its vector.
            f"SELECT ok.ok, b.id, b.doc_hash, x.distance, x.doc_key FROM ok LEFT JOIN (b CROSS JOIN LATERAL (SELECT "
            f"(d.{self._vector_column} <=> %s::vector) AS distance, "
            f"{document_key_exact_sql('d.' + self._metadata_column)} AS doc_key FROM {self._table_name} d "
            f"JOIN {self._lexical_table} l ON l.id = d.id WHERE d.id = b.id AND l.source_id = %s OFFSET 0) x) "
            "ON ok.ok ORDER BY x.distance, b.id LIMIT %s;",
            (self._source_id, query_vector, self._source_id, sorted(by_hash), int(k) - 1, DENSE_BAND, query_vector,
             self._source_id, int(k)),
        )
        if rows is None:
            return None
        hits = []
        for row_id, doc_hash, distance, doc_key in rows:
            if by_hash.get(getattr(doc_hash, "hex", str(doc_hash).replace("-", ""))) is None:
                continue
            hits.append((
                LeanDocument(page_content="", metadata={"doc_id": doc_key or ""}, doc_id=str(row_id)),
                0.0 if distance is None else 1.0 - float(distance),
            ))
        return hits

    def _layout_candidates(self) -> str:
        """``WITH ok, c``: whether the source reads through its layout, and the layout rows ``chunks_of_documents``
        reads, in its order and limit, by index-only scan (none unless ``ok``).

        The rows of the documents by the SQL key rule (``doc_hash``), as the read
        by metadata matches them, so the limit counts the same rows; each read
        keeps them as that read then does (``key_hash``, Python's rule). The
        chunks joined to them are checked to be the source's, a guard the
        sweep's check keeps from ever dropping a row.

        Parameters: the source id (twice), the documents' md5 keys, the limit.
        """
        return (
            f"WITH ok AS MATERIALIZED (SELECT {side_ready_sql(self._table_name, 'layout')} AS ok), "  # nosec B608
            "c AS MATERIALIZED (SELECT y.id, y.doc_hash, y.key_hash, y.ordinal, y.char_start, y.char_end "
            f"FROM {layout_table_name(self._table_name)} y WHERE (SELECT ok FROM ok) AND y.source_id = %s "
            "AND y.doc_hash = ANY(%s::uuid[]) ORDER BY y.ordinal NULLS LAST, y.id LIMIT %s) "
        )

    def _side_read(self, kind: str, sql: str, params: tuple) -> Optional[List[tuple]]:
        """Run a read through a side table whose first column says whether the source may read through it.

        The statement answers ``ok`` on every row and at least one row (a
        ``LEFT JOIN`` of its rows to ``ok``), so "not ready" is told from "no
        rows". The flag is the sweep's, under the side tables' generation now
        (:func:`side_ready_sql`): nothing outside the statement is trusted.

        Args:
            kind: ``layout`` or ``dense``.
            sql: The statement.
            params: Its parameters.

        Returns:
            list | None: The rows without ``ok`` and the empty one; None when
            the source is not ready, the tables aren't there for this role, or
            the read failed: the caller then reads the old way.
        """
        if not self._side_tables()[0 if kind == "layout" else 1]:
            return None
        try:
            rows = self._run_statement(sql, params, fetch=True)
        except Exception:
            logging.debug("the %s read of %s failed; reading the old way", kind, self._source_id, exc_info=True)
            return None
        if not rows or rows[0][0] is not True:
            return None
        return [tuple(row[1:]) for row in rows if row[1] is not None]

    def _metadata_candidates(self, extra: str) -> str:
        """``WITH c``: the chunks ``chunks_of_documents`` reads, with each chunk's metadata read once.

        For a source not read through the layout table. ``x.m`` is the
        metadata read from storage once per row (an unflattened lateral; the
        whole value, whatever its JSON type), so the key, the order and the
        output don't each read it again; the
        ``md5`` condition stays on the column, where the document-key index
        matches it.

        Args:
            extra: More columns of ``c``, over ``d`` and ``x.m``.

        Returns:
            str: The CTE; parameters: the source id, the md5 keys, the keys, the limit.
        """
        meta = self._metadata_column
        key = document_key_sql("x.m")
        ordinal = layout_exprs("x.m")[0]
        return (
            f"WITH c AS MATERIALIZED (SELECT d.id, {key} AS k, {ordinal} AS o{extra} "  # nosec B608
            f"FROM {self._table_name} d CROSS JOIN LATERAL (SELECT jsonb_path_query_first(d.{meta}, '$') AS m "
            "OFFSET 0) x "
            f"WHERE d.source_id = %s AND md5({document_key_sql('d.' + meta)}) = ANY(%s) AND {key} = ANY(%s) "
            "ORDER BY o NULLS LAST, d.id LIMIT %s) "
        )

    def chunks_of_documents(self, doc_keys: Iterable[str], limit: int = 5000) -> List[Dict[str, Any]]:
        """The chunks of several documents in document order (ordinal, else id), read in one query.

        A chunk's document is its ``doc_id`` when that is non-blank text, else
        its ``source`` (``lexical.document_key``). A source whose layout rows
        the sweep has checked (:meth:`_side_read`) finds its chunks through them
        by an index-only scan and reads only those chunks. Any other one matches
        the key in SQL by the same rule (:func:`document_key_sql`), so a
        document is read whole whether or not the keyword index holds it yet:
        its ``md5`` through ``{table}_source_doc_key_idx`` when it exists, else
        through the ``source_id`` index, slower. Either way the key is checked
        again on each chunk's metadata.

        Args:
            doc_keys: The documents' keys (``lexical.document_key``).
            limit: Most chunks returned.

        Returns:
            list[dict]: ``{"doc_id", "text", "metadata"}`` rows.
        """
        keys = sorted({str(key) for key in doc_keys if key})
        if not keys:
            return []
        text, meta = self._text_column, self._metadata_column
        rows = self._side_read(
            "layout",
            self._layout_candidates()
            + f"SELECT ok.ok, d.id, d.{text}, d.{meta} FROM ok LEFT JOIN (c JOIN {self._table_name} d "  # nosec B608
            "ON d.id = c.id AND d.source_id = %s) ON ok.ok ORDER BY c.ordinal NULLS LAST, c.id;",
            (self._source_id, self._source_id, _md5_keys(keys), int(limit), self._source_id),
        )
        if rows is None:
            rows = self._run_statement(
                self._metadata_candidates(f", d.{text} AS t, x.m AS mm")
                + "SELECT c.id, c.t, c.mm FROM c ORDER BY c.o NULLS LAST, c.id;",
                (self._source_id, _md5_keys(keys), keys, int(limit)),
                fetch=True,
            )
        wanted = set(keys)
        return [
            {"doc_id": str(row_id), "text": text, "metadata": metadata or {}}
            for row_id, text, metadata in rows
            if document_key(metadata or {}) in wanted
        ]

    def excerpt_chunks(
        self, doc_keys: Sequence[str], keep: Sequence[str], limit: int = 5000,
    ) -> List[Dict[str, Any]]:
        """Of the chunks ``chunks_of_documents(doc_keys)`` returns, those of the documents ``keep``.

        The limit applies over all of ``doc_keys`` in the same order, so the
        rows kept are exactly those the full read returns for ``keep``. Through
        the layout table (:meth:`_side_read`) a row carries its text and its
        position only: metadata ``{"doc_id", "ordinal"?, "char_start"?,
        "char_end"?}`` and ``"_lean": True`` (:meth:`metadata_by_ids` reads the
        rest for the few chunks that need it). Otherwise its metadata comes
        without ``parent_text``.

        Args:
            doc_keys: The documents the full read would cover.
            keep: The documents wanted.
            limit: The full read's limit.

        Returns:
            list[dict]: ``{"doc_id", "text", "metadata"}`` rows in document order.
        """
        keys = sorted({str(key) for key in doc_keys if key})
        wanted = sorted({str(key) for key in keep if key})
        if not keys or not wanted:
            return []
        rows = self._side_read(
            "layout",
            self._layout_candidates()
            # Of the full read's rows, those its Python check puts in the documents kept.
            + f"SELECT ok.ok, c.id, d.{self._text_column}, c.key_hash, c.ordinal, c.char_start, c.char_end "
            f"FROM ok LEFT JOIN (c JOIN {self._table_name} d ON d.id = c.id AND d.source_id = %s) "  # nosec B608
            "ON ok.ok AND c.key_hash = ANY(%s::uuid[]) ORDER BY c.ordinal NULLS LAST, c.id;",
            (self._source_id, self._source_id, _md5_keys(keys), int(limit), self._source_id, _md5_keys(wanted)),
        )
        if rows is not None:
            by_hash = {_md5(key): key for key in wanted}
            out = []
            for row_id, text, key_hash, ordinal, char_start, char_end in rows:
                key = by_hash.get(getattr(key_hash, "hex", str(key_hash).replace("-", "")))
                if key is not None:
                    out.append({"doc_id": str(row_id), "text": text, "_lean": True,
                                "metadata": _lean_metadata(key, ordinal, char_start, char_end)})
            return out
        # Of the full read's rows (by the SQL key, within its limit), those whose key by Python's rule is kept.
        rows = self._run_statement(
            self._metadata_candidates(f", d.{self._text_column} AS t, {without_parent_text('x.m')} AS mm")
            + f"SELECT c.id, c.t, c.mm FROM c WHERE {document_key_exact_sql('c.mm')} = ANY(%s) "
            "ORDER BY c.o NULLS LAST, c.id;",
            (self._source_id, _md5_keys(keys), keys, int(limit), wanted),
            fetch=True,
        )
        chosen = set(wanted)
        return [
            {"doc_id": str(row_id), "text": text, "metadata": metadata or {}}
            for row_id, text, metadata in rows
            if document_key(metadata or {}) in chosen
        ]

    def document_first_chunks(self, doc_keys: Sequence[str], limit: int = 5000) -> Dict[str, Dict[str, Any]]:
        """Each document's first chunk of ``chunks_of_documents(doc_keys)``, its metadata without ``parent_text``.

        Args:
            doc_keys: The documents.
            limit: The full read's limit.

        Returns:
            dict: ``{key: {"metadata": ...}}`` for each document with a chunk within the limit.
        """
        keys = sorted({str(key) for key in doc_keys if key})
        if not keys:
            return {}
        meta = self._metadata_column
        rows = self._side_read(
            "layout",
            self._layout_candidates()
            # Each document's first row of the full read's: by Python's key rule, which the full read keeps by.
            + ", f AS (SELECT DISTINCT ON (key_hash) id, key_hash FROM c WHERE key_hash = ANY(%s::uuid[]) "
            "ORDER BY key_hash, ordinal NULLS LAST, id) "
            f"SELECT ok.ok, f.key_hash, {without_parent_text('d.' + meta)} FROM ok "  # nosec B608
            f"LEFT JOIN (f JOIN {self._table_name} d ON d.id = f.id AND d.source_id = %s) ON ok.ok;",
            (self._source_id, self._source_id, _md5_keys(keys), int(limit), _md5_keys(keys), self._source_id),
        )
        if rows is not None:
            by_hash = {_md5(key): key for key in keys}
            found = {}
            for doc_hash, metadata in rows:
                key = by_hash.get(getattr(doc_hash, "hex", str(doc_hash).replace("-", "")))
                if key is not None and document_key(metadata or {}) == key:
                    found[key] = {"metadata": metadata or {}}
            return found
        # Each document's first row of the full read's (by the SQL key, within its limit), by the key the full
        # read keeps a row by (Python's rule): a row whose ``source`` is the number 17 is ``'17'``'s in SQL, never
        # in the full read; one whose ``doc_id`` is a newline is its ``source``'s in the full read.
        exact = document_key_exact_sql("c.mm")
        rows = self._run_statement(
            self._metadata_candidates(f", {without_parent_text('x.m')} AS mm")
            + f"SELECT DISTINCT ON ({exact}) {exact}, c.mm FROM c WHERE {exact} = ANY(%s) "
            f"ORDER BY {exact}, c.o NULLS LAST, c.id;",
            (self._source_id, _md5_keys(keys), keys, int(limit), keys),
            fetch=True,
        )
        return {key: {"metadata": metadata or {}} for key, metadata in rows}

    def metadata_by_ids(self, ids: Iterable[Any]) -> Dict[str, Dict[str, Any]]:
        """Some chunks' metadata without ``parent_text``, by row id, in one read.

        Args:
            ids: Row ids of this source's chunks.

        Returns:
            dict: ``{row id: metadata}`` for each chunk found.
        """
        wanted = sorted({int(chunk_id) for chunk_id in ids})
        if not wanted:
            return {}
        rows = self._run_statement(
            f"SELECT id, {without_parent_text(self._metadata_column)} FROM {self._table_name} "  # nosec B608
            "WHERE source_id = %s AND id = ANY(%s);",
            (self._source_id, wanted),
            fetch=True,
        )
        return {str(row_id): metadata or {} for row_id, metadata in rows}

    def chunks_by_ids(self, ids: Iterable[Any]) -> Dict[str, Document]:
        """Chunks read in full (text and metadata), by row id, in one read: the hits a ranking kept.

        Args:
            ids: Row ids of this source's chunks.

        Returns:
            dict: ``{row id: Document}`` for each chunk found.
        """
        wanted = sorted({int(chunk_id) for chunk_id in ids})
        if not wanted:
            return {}
        rows = self._run_statement(
            f"SELECT id, {self._text_column}, {self._metadata_column} FROM {self._table_name} "  # nosec B608
            "WHERE source_id = %s AND id = ANY(%s);",
            (self._source_id, wanted),
            fetch=True,
        )
        return {
            str(row_id): Document(page_content=text, metadata=metadata or {}, doc_id=str(row_id))
            for row_id, text, metadata in rows
        }

    def try_sibling(self) -> Optional["PGVectorStore"]:
        """Another store of this source with a connection of its own from the helper pool, or None.

        For a read that runs beside this store's own
        (``docsgpt.retriever.lexical_rank``). Never waits: None when the
        helper pool is off (``PGVECTOR_HELPER_POOL_MAX_SIZE`` 0), has no
        connection free, or this store pools nothing. The sibling uses that
        connection only, never one of the main pool; :meth:`close` hands it
        back.

        Returns:
            PGVectorStore | None: The sibling.
        """
        if self._pool_max_size <= 0:
            return None
        try:
            pool = pgconn.helper_pool_for(self._connection_string)
            if pool is None:
                return None
            conn = pool.getconn(timeout=pgconn.HELPER_CHECKOUT_TIMEOUT)
        except Exception:
            return None
        sibling = type(self).__new__(type(self))
        BaseVectorStore.__init__(sibling)
        for name in (
            "_source_id", "_embeddings_key", "_table_name", "_vector_column", "_text_column", "_metadata_column",
            "_embedding", "_connection_string", "_psycopg", "_register_vector", "_pool_max_size", "_schema_ensured",
        ):
            setattr(sibling, name, getattr(self, name))
        sibling._connection = conn
        sibling._pooled = True
        sibling._helper = True
        try:
            sibling._apply_probes_once(conn)
        except Exception:
            sibling.close()
            return None
        return sibling

    def helper_executor(self) -> Any:
        """The threads a sibling's reads run on, as many as the helper pool has connections."""
        return pgconn.helper_executor(self._connection_string)

    def _layout_wrong_sql(self) -> Tuple[str, str]:
        """``FROM`` of this table's chunks ``d`` (metadata read once as ``x.m``) with their layout row ``y``, and
        the condition of a row missing or not what the chunk trigger writes now (:func:`layout_values`).
        """
        source = (
            f"{self._table_name} d CROSS JOIN LATERAL (SELECT jsonb_path_query_first(d.{self._metadata_column}, '$') "
            f"AS m OFFSET 0) x LEFT JOIN {layout_table_name(self._table_name)} y ON y.id = d.id"
        )
        wrong = f"(y.id IS NULL OR {layout_differs_sql('y', ['d.source_id', *layout_values('x.m')])})"
        return source, wrong

    def _dense_wrong_sql(self) -> Tuple[str, str]:
        """``FROM`` of this table's index rows ``l`` and chunks ``d`` with their half-precision row ``x``, and the
        condition of a row missing or not what the triggers write now.
        """
        source = (
            f"{self._lexical_table} l JOIN {self._table_name} d ON d.id = l.id "
            f"LEFT JOIN {dense_table_name(self._table_name)} x ON x.id = l.id"
        )
        wrong = (
            "(x.id IS NULL OR (x.source_id, x.doc_hash) IS DISTINCT FROM (l.source_id, md5(l.doc_key)::uuid) "
            f"OR x.embedding IS DISTINCT FROM {dense_copy_function(self._table_name)}(d.{self._vector_column}))"
        )
        return source, wrong

    def _strays_sql(self, kind: str) -> str:
        """SQL of the side rows tagged with this source whose chunk (layout) or index row (dense) is another's.

        Left by a source moved while a trigger was missing: the other source's
        check rewrites them, and until it has, this source is not ready. Found
        through the side table's own index (source first). Parameter: the
        source id (twice).
        """
        if kind == "layout":
            return (
                f"SELECT y.id FROM {layout_table_name(self._table_name)} y JOIN {self._table_name} d "  # nosec B608
                "ON d.id = y.id WHERE y.source_id = %s AND d.source_id <> %s"
            )
        return (
            f"SELECT x.id FROM {dense_table_name(self._table_name)} x JOIN {self._lexical_table} l "  # nosec B608
            "ON l.id = x.id WHERE x.source_id = %s AND l.source_id <> %s"
        )

    def backfill_side_rows(
        self, limit: int = 10_000, batch_size: int = 1000, budget: Optional[int] = None, dense: bool = True,
        deadline: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Check this source's side rows and write those missing or wrong, a slice of its chunks at a time.

        For chunks and index rows written before the side tables existed, or
        while a trigger was missing or off; every write since keeps them
        (:func:`side_trigger_sql`). A row is wrong when it differs from what
        the triggers write now. The pass goes through the source's own chunks
        in id order (``{table}_source_order_idx``), :data:`SIDE_SCAN_WINDOW` at
        a time, each read once for their layout rows and once for their index
        rows' half-precision rows, so it costs the source's own rows wherever
        in the table they are. It stops when ``limit`` rows were written,
        ``budget`` chunks gone through, ``deadline`` passed (after a slice), or
        a row to write is held by a write
        longer than :data:`SIDE_LOCK_TIMEOUT` (that slice is gone through again
        next time, never left behind); it goes on from there at the next call
        while the side tables' generation, and whether it keeps the
        half-precision rows, are those it began with (recorded in the ready
        table). At its end, the side rows tagged with this source whose chunk
        or index row is another's (and the half-precision rows of this source's
        index rows whose chunk is another's) are checked through the side
        tables' own indexes and rewritten, and the source is marked ready
        under that generation, if it still holds: every row was checked or
        written in its slice, and the triggers, the same all along, kept every
        one written since.

        Each batch is a transaction of its own that first locks its chunks
        (and index rows), waiting for a write that holds one at most
        :data:`SIDE_LOCK_TIMEOUT`, and writes only rows that differ.

        Args:
            limit: Most rows written, layout and half-precision together.
            batch_size: Rows per transaction.
            budget: Most chunks gone through (unbounded when None).
            dense: Whether to keep the half-precision rows too (this role may).
            deadline: A ``time.monotonic()`` after which no further slice is begun (None: no time limit).

        Returns:
            dict: ``{"layout": rows written, "dense": rows written, "scanned":
            chunks gone through, "ready": marked ready}``, with ``"busy": True``
            when a write held a row, ``"out_of_time": True`` when ``deadline`` ended it, the rows of the batches committed before a
            batch failed included, and ``error`` (the exception's name) when one
            did.
        """
        # Asked afresh: a side table made again since this process last looked is kept from the first tick on.
        _SIDE_TABLES.pop((self._connection_string, self._table_name), None)
        layout_ok, dense_ok = self._side_tables()
        dense_ok = dense_ok and dense
        done: Dict[str, Any] = {"layout": 0, "dense": 0, "scanned": 0, "ready": False}
        if not layout_ok:
            return done
        try:
            done["ready"] = self._side_pass(dense_ok, max(0, int(limit)), batch_size, budget, done, deadline)
        except _SideRowsBusy:
            done["busy"] = True
        except Exception as exc:
            logging.warning("Writing the side rows of %s failed", self._source_id, exc_info=True)
            done["error"] = type(exc).__name__
        return done

    def _side_pass(
        self, dense: bool, limit: int, batch_size: int, budget: Optional[int], done: Dict[str, Any],
        deadline: Optional[float] = None,
    ) -> bool:
        """:meth:`backfill_side_rows`' pass; whether it ended with the source marked ready."""
        ready = side_ready_table_name(self._table_name)
        generation = self._run_statement(f"SELECT {side_generation_sql(self._table_name)};", (), fetch=True)[0][0]
        # What the pass began under: the generation, and whether it keeps the half-precision rows.
        begun = f"{generation}|{'dense' if dense else 'layout'}"
        state = self._run_statement(
            f"SELECT scan_generation, scan_next FROM {ready} WHERE source_id = %s;",  # nosec B608
            (self._source_id,), fetch=True,
        )
        # Where the pass goes on: after the chunk id ``scan_next``, or from the source's first chunk while it is
        # NULL (any id, a negative one too, as the plain reads see every chunk).
        scan_generation, after = state[0] if state else (None, None)
        if scan_generation != begun:
            after = None
            self._run_statement(
                f"INSERT INTO {ready} AS r (source_id, scan_generation, scan_next) VALUES (%s, %s, NULL) "  # nosec
                "ON CONFLICT (source_id) DO UPDATE SET scan_generation = EXCLUDED.scan_generation, "
                "scan_next = NULL;",
                (self._source_id, begun),
            )
        left_budget = None if budget is None else max(0, int(budget))
        finished = False
        while done["layout"] + done["dense"] < limit and (left_budget is None or left_budget > 0):
            # Out of time: stopped before a slice, so the next call goes on after the last one gone through.
            if deadline is not None and time.monotonic() >= deadline:
                done["out_of_time"] = True
                break
            if after is None:
                rows = self._run_statement(
                    f"SELECT id FROM {self._table_name} WHERE source_id = %s ORDER BY id LIMIT %s;",  # nosec B608
                    (self._source_id, SIDE_SCAN_WINDOW), fetch=True,
                )
            else:
                rows = self._run_statement(
                    f"SELECT id FROM {self._table_name} WHERE source_id = %s AND id > %s "  # nosec B608
                    "ORDER BY id LIMIT %s;",
                    (self._source_id, after, SIDE_SCAN_WINDOW), fetch=True,
                )
            ids = [row[0] for row in rows]
            if not ids:
                finished = True
                break
            self._write_side_rows(dense, batch_size, done, ids, ids)
            done["scanned"] += len(ids)
            if left_budget is not None:
                left_budget -= len(ids)
            after = ids[-1]
            self._run_statement(
                f"UPDATE {ready} SET scan_next = %s WHERE source_id = %s AND scan_generation = %s;",  # nosec B608
                (after, self._source_id, begun),
            )
            if len(ids) < SIDE_SCAN_WINDOW:
                finished = True
                break
        if not finished:
            return False
        # Through the side tables' own indexes: rows tagged with this source that are another's, and the
        # half-precision rows of this source's index rows whose chunk is another's (not among its chunks).
        layout_strays = [row[0] for row in self._run_statement(
            f"{self._strays_sql('layout')};", (self._source_id, self._source_id), fetch=True,
        )]
        dense_ids: List[int] = []
        if dense:
            dense_ids = [row[0] for row in self._run_statement(
                f"{self._strays_sql('dense')} UNION SELECT l.id FROM {self._lexical_table} l "  # nosec B608
                f"JOIN {self._table_name} d ON d.id = l.id WHERE l.source_id = %s AND d.source_id <> %s;",
                (self._source_id, self._source_id, self._source_id, self._source_id), fetch=True,
            )]
        if layout_strays or dense_ids:
            self._write_side_rows(dense, batch_size, done, layout_strays, dense_ids)
        # Marked ready only under the generation the pass began under, still current, triggers on.
        marked = self._run_statement(
            f"UPDATE {ready} SET layout = true, dense = %s, generation = split_part(scan_generation, '|', 1), "
            "checked_at = now(), scan_generation = NULL, scan_next = NULL "
            f"WHERE source_id = %s AND scan_generation = %s "  # nosec B608
            f"AND split_part(scan_generation, '|', 1) = {side_generation_sql(self._table_name)} "
            "AND split_part(split_part(scan_generation, '|', 1), '.', 3) <> '-' "
            "AND split_part(split_part(scan_generation, '|', 1), '.', 4) <> '-' RETURNING layout;",
            (dense, self._source_id, begun), fetch=True,
        )
        return bool(marked)

    def _write_side_rows(
        self, dense: bool, batch_size: int, done: Dict[str, Any], chunk_ids: Sequence[int], index_ids: Sequence[int],
    ) -> None:
        """Rewrite the wrong layout rows of the chunks ``chunk_ids`` and half-precision rows of the index rows
        ``index_ids`` (any source's: a row tagged otherwise than its chunk is wrong), in document order.
        """
        layout_source, layout_wrong = self._layout_wrong_sql()
        doc_hash, key_hash, ordinal, char_start, char_end = layout_values("x.m")
        layout_ids = [row[0] for row in self._run_statement(
            f"SELECT d.id FROM {layout_source} WHERE d.id = ANY(%s) AND {layout_wrong} "  # nosec B608
            f"ORDER BY {doc_hash}, {ordinal} NULLS LAST, d.id;",
            (list(chunk_ids),), fetch=True,
        )] if chunk_ids else []
        self._backfill_batches(
            f"SELECT d.id FROM {self._table_name} d WHERE d.id = ANY(%s) ORDER BY d.id FOR SHARE;",  # nosec B608
            f"INSERT INTO {layout_table_name(self._table_name)} AS y (id, {', '.join(LAYOUT_COLUMNS)}) "  # nosec B608
            f"SELECT d.id, d.source_id, {doc_hash}, {key_hash}, {ordinal}, {char_start}, {char_end} "
            f"FROM {self._table_name} d CROSS JOIN LATERAL (SELECT jsonb_path_query_first(d.{self._metadata_column}, "
            "'$') AS m OFFSET 0) x WHERE d.id = ANY(%s) ORDER BY 3, 5 NULLS LAST, 1 "
            f"ON CONFLICT (id) DO UPDATE SET {', '.join(f'{column} = EXCLUDED.{column}' for column in LAYOUT_COLUMNS)} "
            f"WHERE {layout_differs_sql('y', ['EXCLUDED.' + column for column in LAYOUT_COLUMNS])};",
            layout_ids, batch_size, done, "layout",
        )
        if not dense or not index_ids:
            return
        dense_source, dense_wrong = self._dense_wrong_sql()
        # In document order (the layout's, just written), so a document's rows sit together.
        order_join = f" LEFT JOIN {layout_table_name(self._table_name)} y ON y.id = l.id"
        order = "md5(l.doc_key), y.ordinal NULLS LAST, l.id"
        dense_ids = [row[0] for row in self._run_statement(
            f"SELECT l.id FROM {dense_source}{order_join} WHERE l.id = ANY(%s) AND {dense_wrong} "  # nosec B608
            f"ORDER BY {order};",
            (list(index_ids),), fetch=True,
        )]
        # The chunks first, then their index rows: the order a chunk write takes them in.
        self._backfill_batches(
            [f"SELECT d.id FROM {self._table_name} d WHERE d.id = ANY(%s) ORDER BY d.id FOR SHARE;",  # nosec B608
             f"SELECT l.id FROM {self._lexical_table} l WHERE l.id = ANY(%s) ORDER BY l.id FOR SHARE;"],  # nosec
            f"INSERT INTO {dense_table_name(self._table_name)} AS x (id, source_id, doc_hash, embedding) "  # nosec
            f"SELECT l.id, l.source_id, md5(l.doc_key)::uuid, "
            f"{dense_copy_function(self._table_name)}(d.{self._vector_column}) "
            f"FROM {self._lexical_table} l JOIN {self._table_name} d ON d.id = l.id{order_join} "
            f"WHERE l.id = ANY(%s) ORDER BY {order} "
            "ON CONFLICT (id) DO UPDATE SET source_id = EXCLUDED.source_id, doc_hash = EXCLUDED.doc_hash, "
            "embedding = EXCLUDED.embedding;",
            dense_ids, batch_size, done, "dense",
        )

    def mark_side_ready(self, dense: bool = True) -> bool:
        """Check this whole source's side rows and record the outcome, under the side tables' generation now.

        One statement: a side table is ready for the source when none of its
        chunks' (index rows') side rows is missing or wrong (what the backfill
        writes) and no side row tagged with it belongs to another source's,
        and only while both triggers are there and on, so every write after it
        keeps the rows (:func:`side_trigger_sql`). The reads trust it only
        under that same generation (:func:`side_ready_sql`). The sweep goes
        through a large source in windows instead (:meth:`backfill_side_rows`).

        Args:
            dense: Whether to check the half-precision table (there for this role).

        Returns:
            bool: Whether the source now reads through its layout (and its
            half-precision rows, when ``dense``).
        """
        layout_source, layout_wrong = self._layout_wrong_sql()
        dense_check = "false"
        params: List[Any] = [self._source_id, self._source_id, self._source_id, self._source_id]
        if dense:
            dense_source, dense_wrong = self._dense_wrong_sql()
            dense_check = (
                f"NOT EXISTS (SELECT 1 FROM {dense_source} WHERE l.source_id = %s AND {dense_wrong}) "
                f"AND NOT EXISTS ({self._strays_sql('dense')})"
            )
            params += [self._source_id, self._source_id, self._source_id]
        rows = self._run_statement(
            f"WITH g AS (SELECT {side_generation_sql(self._table_name)} AS g) "  # nosec B608
            f"INSERT INTO {side_ready_table_name(self._table_name)} AS r "
            "(source_id, layout, dense, generation, checked_at) "
            f"SELECT %s, NOT EXISTS (SELECT 1 FROM {layout_source} WHERE d.source_id = %s AND {layout_wrong}) "
            f"AND NOT EXISTS ({self._strays_sql('layout')}), {dense_check}, g.g, now() FROM g "
            "WHERE split_part(g.g, '.', 3) <> '-' AND split_part(g.g, '.', 4) <> '-' "
            "ON CONFLICT (source_id) DO UPDATE SET layout = EXCLUDED.layout, dense = EXCLUDED.dense, "
            "generation = EXCLUDED.generation, checked_at = EXCLUDED.checked_at, scan_generation = NULL, "
            "scan_next = NULL RETURNING r.layout, r.dense;",
            tuple(params),
            fetch=True,
        )
        if not rows:
            return False
        layout_ready, dense_ready = rows[0]
        return layout_ready is True and (dense_ready is True or not dense)

    def _backfill_batches(
        self, lock: Any, statement: str, ids: Sequence[int], batch_size: int,
        done: Optional[Dict[str, Any]] = None, kind: str = "",
    ) -> int:
        """Run a backfill ``statement`` (one ``ANY(%s)`` of ids) over ``ids``, a transaction a batch.

        Each batch first runs ``lock`` (``FOR SHARE`` of its rows), waiting for
        a write that holds one at most :data:`SIDE_LOCK_TIMEOUT`; then writes
        them from what they hold now, and no write can change them before the
        commit. A row not locked in time ends the call (:class:`_SideRowsBusy`):
        the caller goes through those rows again later, never past them.

        Args:
            lock: The locking read (one ``ANY(%s)`` of ids), returning the ids it locked; or several, run in
                order (the chunks before their index rows, as a chunk write takes them), the last one's ids kept.
            statement: The batch's statement.
            ids: The ids.
            batch_size: Rows per transaction.
            done: Counts to add each committed batch's rows to, under ``kind``,
                so a later batch that fails leaves them counted.
            kind: The key in ``done``.

        Returns:
            int: Rows written.

        Raises:
            _SideRowsBusy: A row was held longer than the lock timeout.
        """
        import psycopg

        written = 0
        size = max(1, int(batch_size))
        for start in range(0, len(ids), size):
            conn = self._get_connection()
            cursor = conn.cursor()
            try:
                cursor.execute(f"SET LOCAL lock_timeout = '{SIDE_LOCK_TIMEOUT}';")
                try:
                    for statement_lock in ([lock] if isinstance(lock, str) else list(lock)):
                        cursor.execute(statement_lock, (list(ids[start:start + size]),))
                except psycopg.errors.LockNotAvailable as exc:
                    raise _SideRowsBusy(str(exc)) from exc
                locked = [row[0] for row in cursor.fetchall()]
                rows = 0
                if locked:
                    cursor.execute(statement, (locked,))
                    rows = max(0, cursor.rowcount or 0)
                conn.commit()
                written += rows
                if done is not None:
                    done[kind] = done.get(kind, 0) + rows
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    # Connection already gone; nothing left to roll back.
                    pass
                raise
            finally:
                cursor.close()
        return written

    def index_lexical_batch(self, after_id: int = 0, limit: int = 1000) -> Tuple[int, Optional[int]]:
        """Index the next ``limit`` chunks of this source that have no current row, from ``after_id`` on.

        A chunk needs a row when it has none, one of an older tokenizer
        version, or one left under another source id (a staged rebuild whose
        swap could not move it).

        Args:
            after_id: Resume after this chunk id.
            limit: Most chunks indexed.

        Returns:
            tuple: ``(indexed, last_id)``; ``last_id`` is None when no chunk is left.

        Raises:
            Exception: The database failed; nothing of the batch is kept.
        """
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                f"SELECT d.id, d.{self._text_column}, d.{self._metadata_column} "  # nosec B608
                f"FROM {self._table_name} d LEFT JOIN {self._lexical_table} l ON l.id = d.id "
                "WHERE d.source_id = %s AND d.id > %s "
                "AND (l.id IS NULL OR l.version <> %s OR l.source_id <> d.source_id) "
                # Held until the rows are written: an edit of one of these chunks waits, then writes its own row
                # after this batch, so the batch never overwrites a newer row with the text it read.
                "ORDER BY d.id LIMIT %s FOR UPDATE OF d SKIP LOCKED;",
                (self._source_id, int(after_id), LEXICAL_VERSION, max(1, int(limit))),
            )
            rows = cursor.fetchall()
            if rows and not self._write_lexical(cursor, rows):
                raise RuntimeError(f"could not write the lexical index of {self._source_id}")
            remaining = True
            if len(rows) < max(1, int(limit)):
                # Fewer than asked: either none is left, or the rest are locked by an edit in progress.
                cursor.execute(
                    f"SELECT EXISTS (SELECT 1 FROM {self._table_name} d "  # nosec B608
                    f"LEFT JOIN {self._lexical_table} l ON l.id = d.id WHERE d.source_id = %s "
                    "AND (l.id IS NULL OR l.version <> %s OR l.source_id <> d.source_id));",
                    (self._source_id, LEXICAL_VERSION),
                )
                remaining = bool(cursor.fetchone()[0])
            conn.commit()
            self._bump_generation()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                # Connection already gone; nothing left to roll back.
                pass
            raise
        finally:
            cursor.close()
        if not remaining:
            return len(rows), None
        return len(rows), int(rows[-1][0]) if rows else int(after_id)

    def add_texts(
        self,
        texts: List[str],
        metadatas: Optional[List[Dict[str, Any]]] = None,
        *args,
        **kwargs,
    ) -> List[str]:
        """Add texts with their embeddings to the vector store.

        NUL bytes are dropped from the texts and metadata first: Postgres
        refuses them in text and jsonb, and one would fail the whole batch.
        """
        if not texts:
            return []

        texts = [strip_null_bytes(text) for text in texts]
        embeddings = self._embedding.embed_documents(texts)
        if len(embeddings) != len(texts):
            # A short answer from the embeddings service: write nothing, rather
            # than commit fewer rows than the caller believes it added.
            raise ValueError(f"Got {len(embeddings)} embeddings for {len(texts)} texts")
        metadatas = [strip_null_bytes(metadata or {}) for metadata in (metadatas or [{}] * len(texts))]

        self._ensure_schema_once()
        conn = self._get_connection()
        cursor = conn.cursor()
        
        try:
            insert_query = f"""
            INSERT INTO {self._table_name} ({self._text_column}, {self._vector_column}, {self._metadata_column}, source_id)
            VALUES (%s, %s, %s, %s)
            RETURNING id;
            """
            
            inserted_ids = []
            written = []
            for text, embedding, metadata in zip(texts, embeddings, metadatas):
                cursor.execute(
                    insert_query,
                    (text, embedding, Jsonb(metadata), self._source_id)
                )
                inserted_id = cursor.fetchone()[0]
                inserted_ids.append(str(inserted_id))
                written.append((inserted_id, text, metadata))
            self._write_lexical(cursor, written)

            conn.commit()
            self._bump_generation()
            return inserted_ids
            
        except Exception as e:
            conn.rollback()
            logging.error(f"Error adding texts: {e}")
            raise
        finally:
            cursor.close()

    def delete_index(self, *args, **kwargs):
        """Delete all documents for this source_id"""
        conn = self._get_connection()
        cursor = conn.cursor()
        
        try:
            delete_query = f"DELETE FROM {self._table_name} WHERE source_id = %s;"
            cursor.execute(delete_query, (self._source_id,))
            conn.commit()
            self._index_changed()
            
        except Exception as e:
            conn.rollback()
            logging.error(f"Error deleting index: {e}")
            raise
        finally:
            cursor.close()

    def purge_index(self, batch_size: int = 1000) -> int:
        """Delete every chunk of this source, one short transaction per ``batch_size`` rows.

        Args:
            batch_size: Rows per delete.

        Returns:
            The number of chunks deleted.
        """
        size = max(1, int(batch_size))
        total = 0
        while True:
            deleted = self._run_statement(
                f"DELETE FROM {self._table_name} WHERE id IN "
                f"(SELECT id FROM {self._table_name} WHERE source_id = %s LIMIT %s);",
                (self._source_id, size),
            )
            if deleted:
                self._index_changed()
            total += deleted
            if deleted < size:
                return total

    def shares_catalog_transaction(self) -> bool:
        """Whether this store's database is the app's, which holds the document catalog.

        Compared as connection strings: the store's (``PGVECTOR_CONNECTION_STRING``,
        or ``POSTGRES_URI`` when unset) and ``POSTGRES_URI``. Two spellings of
        one database read as two, which costs only the single transaction.
        """
        from docsgpt.core.db_uri import normalize_pgvector_connection_string

        app = normalize_pgvector_connection_string(settings.POSTGRES_URI) if settings.POSTGRES_URI else None
        return bool(app) and app == self._connection_string

    def promote_staged(
        self, staging_id: str, expected: Optional[int] = None, in_swap: Optional[Callable[[Any], None]] = None,
    ) -> int:
        """Replace this source's chunks with the ones embedded under ``staging_id``, in one transaction.

        The staged rows keep their ids, text, vectors and metadata (written
        with this source's id already); only their ``source_id`` column moves.
        A reader sees the old chunks or the new ones, never neither.

        Args:
            staging_id: The id the rebuild embedded under.
            expected: How many chunks the rebuild embedded; a staging id
                holding another number changes nothing.
            in_swap: Run with this transaction's cursor once the chunks have
                moved, before the commit: the rebuild's document rows
                (``source_documents.replace_statements``), so they become
                current with the index. Its failure rolls the swap back.

        Returns:
            The number of chunks moved in.

        Raises:
            StagedIndexIncomplete: The staging id holds another number of chunks than ``expected``.
            ValueError: ``staging_id`` is this source's own id.
        """
        staging_id = str(staging_id)
        if staging_id == self._source_id:
            raise ValueError("A staged index needs an id of its own")
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            if expected is not None:
                cursor.execute(
                    f"SELECT count(*) FROM {self._table_name} WHERE source_id = %s;", (staging_id,),
                )
                staged = int(cursor.fetchone()[0])
                if staged != int(expected):
                    raise StagedIndexIncomplete(
                        f"staged index {staging_id} holds {staged} of {expected} chunks; the live one is kept"
                    )
            cursor.execute(f"DELETE FROM {self._table_name} WHERE source_id = %s;", (self._source_id,))
            cursor.execute(
                f"UPDATE {self._table_name} SET source_id = %s WHERE source_id = %s;",
                (self._source_id, staging_id),
            )
            moved = cursor.rowcount
            # The old chunks' index rows went with them (``ON DELETE CASCADE``); the staged ones move too,
            # and their side rows with them (``side_trigger_sql``).
            self._lexical_statement(
                cursor,
                f"UPDATE {self._lexical_table} SET source_id = %s WHERE source_id = %s;",
                (self._source_id, staging_id),
            )
            if in_swap is not None:
                in_swap(cursor)
            conn.commit()
            self._bump_generation()
            return moved
        except Exception:
            try:
                conn.rollback()
            except Exception:
                # Connection already gone; nothing left to roll back.
                pass
            raise
        finally:
            cursor.close()

    def save_local(self, *args, **kwargs):
        """No-op for PostgreSQL - data is already persisted"""
        pass

    def get_chunks(self) -> List[Dict[str, Any]]:
        """Every chunk of this source, or ``[]`` (logged) when the database errors.

        Lenient for display callers; a lookup that acts on the answer uses
        :meth:`_scan_chunks`, which raises.
        """
        try:
            return self._scan_chunks()
        except Exception as e:
            logging.error(f"Error getting chunks: {e}")
            return []

    def _scan_chunks(self) -> List[Dict[str, Any]]:
        """Every chunk of this source, lowest id first; a database error is raised.

        Returns:
            ``{"doc_id", "text", "metadata"}`` per chunk.
        """
        rows = self._run_statement(
            f"SELECT id, {self._text_column}, {self._metadata_column} "
            f"FROM {self._table_name} WHERE source_id = %s ORDER BY id;",
            (self._source_id,),
            fetch=True,
        )
        return [
            {"doc_id": str(doc_id), "text": text, "metadata": metadata or {}}
            for doc_id, text, metadata in rows
        ]

    def count_chunks(self) -> int:
        """Count a live or staged index without fetching the chunk text."""
        rows = self._run_statement(
            f"SELECT COUNT(*) FROM {self._table_name} WHERE source_id = %s;", (self._source_id,), fetch=True,
        )
        return int(rows[0][0])

    def index_totals(self) -> Tuple[int, int]:
        """This source's chunk count and text bytes, counted in the database; a database error is raised.

        Returns:
            ``(chunk_count, byte_size)``.
        """
        rows = self._run_statement(
            f"SELECT COUNT(*), COALESCE(SUM(octet_length({self._text_column})), 0) "
            f"FROM {self._table_name} WHERE source_id = %s;",
            (self._source_id,),
            fetch=True,
        )
        count, size = rows[0]
        return int(count), int(size)

    def get_chunk_by_key(
        self, key: str, excerpt: Optional[str] = None, doc_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Find this source's chunk by its text's MD5 in one query, document ``doc_id``'s copy first.

        The source_id index narrows the scan to one source and Postgres's own
        ``md5()`` does the hashing, so no column or index is added. A chunk of
        the citation's document (D26) sorts first; without one (an old
        citation) the lowest id with the text wins. When the cited document
        has no copy of the key and there is an ``excerpt`` (a re-chunked
        source), a second query looks for it, the cited document's chunk where
        it sits earliest first: the cited document's own text outranks the key
        in another document, as in the base class. Errors are raised, not read
        as "no chunk": a citation that is merely unreachable must not tell the
        reader the passage is gone.

        Args:
            key: The chunk key, 32 lowercase hex characters.
            excerpt: Text to fall back on, matched case-insensitively.
            doc_id: The citation's document id, when it has one.

        Returns:
            dict | None: ``{"doc_id", "text", "metadata"}``.
        """
        row = self._first_chunk_where(f"md5({self._text_column}) = %s", key, prefer_doc=doc_id)
        needle = (excerpt or "").strip().lower()
        if needle and (row is None or (doc_id and (row[2] or {}).get("doc_id") != str(doc_id))):
            hit = self._first_chunk_where(
                f"strpos(lower({self._text_column}), %s) > 0", needle, prefer_doc=doc_id, earliest=True,
            )
            if hit is not None and (row is None or (hit[2] or {}).get("doc_id") == str(doc_id)):
                row = hit
        if not row:
            return None
        chunk_id, text, metadata = row
        return {"doc_id": str(chunk_id), "text": text, "metadata": metadata or {}}

    def _document_chunks(self, chunk: Dict[str, Any]) -> List[Dict[str, Any]]:
        """The chunks of ``chunk``'s document, by its ``doc_id`` (else ``source``), read in one filtered query."""
        field, value = document_field_of(chunk)
        if not field:
            return [chunk]
        rows = self._run_statement(
            f"SELECT id, {self._text_column}, {self._metadata_column} "
            f"FROM {self._table_name} WHERE source_id = %s AND {self._metadata_column}->>%s = %s ORDER BY id;",
            (self._source_id, field, value),
            fetch=True,
        )
        return [
            {"doc_id": str(doc_id), "text": text, "metadata": metadata or {}}
            for doc_id, text, metadata in rows
        ]

    def _first_chunk_where(
        self, condition: str, value: str, prefer_doc: Optional[str] = None, earliest: bool = False,
    ) -> Optional[tuple]:
        """The lowest-id ``(id, text, metadata)`` row of this source matching ``condition``.

        Args:
            condition: A SQL predicate with one ``%s`` placeholder.
            value: The placeholder's value.
            prefer_doc: A document id whose rows sort before the others.
            earliest: Among those, sort first the row where ``value`` starts
                earliest in the lowercased text (an excerpt search).

        Returns:
            tuple | None: The row, or ``None``.
        """
        order = "id"
        params: tuple = (self._source_id, value)
        if earliest:
            order = f"strpos(lower({self._text_column}), %s), id"
            params = (self._source_id, value, value)
        if prefer_doc:
            order = f"({self._metadata_column}->>'doc_id' = %s) DESC NULLS LAST, {order}"
            params = (*params[:2], str(prefer_doc), *params[2:])
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                f"SELECT id, {self._text_column}, {self._metadata_column} "
                f"FROM {self._table_name} "
                f"WHERE source_id = %s AND {condition} ORDER BY {order} LIMIT 1;",
                params,
            )
            row = cursor.fetchone()
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                # Connection already gone; nothing left to roll back.
                pass
            raise
        finally:
            cursor.close()
        return row

    def add_chunk(self, text: str, metadata: Optional[Dict[str, Any]] = None) -> str:
        """Add a single chunk to the vector store, NUL bytes dropped as :meth:`add_texts` does."""
        text = strip_null_bytes(text)
        final_metadata = strip_null_bytes(dict(metadata or {}))
        final_metadata["source_id"] = self._source_id

        embeddings = self._embedding.embed_documents([text])

        if not embeddings:
            raise ValueError("Could not generate embedding for chunk")

        self._ensure_schema_once()
        conn = self._get_connection()
        cursor = conn.cursor()
        
        try:
            insert_query = f"""
            INSERT INTO {self._table_name} ({self._text_column}, {self._vector_column}, {self._metadata_column}, source_id)
            VALUES (%s, %s, %s, %s)
            RETURNING id;
            """
            
            cursor.execute(
                insert_query,
                (text, embeddings[0], Jsonb(final_metadata), self._source_id)
            )
            inserted_id = cursor.fetchone()[0]
            self._write_lexical(cursor, [(inserted_id, text, final_metadata)])
            conn.commit()
            self._bump_generation()
            
            return str(inserted_id)
            
        except Exception as e:
            conn.rollback()
            logging.error(f"Error adding chunk: {e}")
            raise
        finally:
            cursor.close()

    def update_chunk(self, chunk_id: str, text: str, metadata: Dict[str, Any]) -> str:
        """Rewrite a chunk's row in place, keeping its id.

        One ``UPDATE`` scoped to this source. The embedding is computed first,
        so a failed embed writes nothing. ``get_chunks`` orders by id, so the
        chunk also keeps its place in the list. NUL bytes are dropped from the
        text and metadata as :meth:`add_texts` does.

        Args:
            chunk_id: Id of the chunk to replace.
            text: The chunk's new text.
            metadata: The chunk's complete new metadata; ``source_id`` is
                stamped on it as :meth:`add_chunk` does.

        Returns:
            ``chunk_id``, unchanged.

        Raises:
            KeyError: If this source has no chunk with that id.
            ValueError: If no embedding could be generated.
        """
        text = strip_null_bytes(text)
        final_metadata = strip_null_bytes(dict(metadata or {}))
        final_metadata["source_id"] = self._source_id

        embeddings = self._embedding.embed_documents([text])
        if not embeddings:
            raise ValueError("Could not generate embedding for chunk")

        conn = self._get_connection()
        cursor = conn.cursor()

        try:
            update_query = f"""
            UPDATE {self._table_name}
            SET {self._text_column} = %s, {self._vector_column} = %s, {self._metadata_column} = %s
            WHERE id = %s AND source_id = %s;
            """
            cursor.execute(
                update_query,
                (text, embeddings[0], Jsonb(final_metadata), int(chunk_id), self._source_id),
            )
            if cursor.rowcount == 0:
                raise KeyError(f"Chunk {chunk_id} not found for source {self._source_id}")
            self._write_lexical(cursor, [(int(chunk_id), text, final_metadata)])
            conn.commit()
            self._bump_generation()
            return str(chunk_id)

        except Exception as e:
            conn.rollback()
            logging.error(f"Error updating chunk: {e}")
            raise
        finally:
            cursor.close()

    def clear_parent_text(self, chunk_ids: Iterable[str]) -> List[Tuple[str, str]]:
        """Clear parent metadata for this source's chunk IDs in one SQL update."""
        ids = list(dict.fromkeys(int(chunk_id) for chunk_id in chunk_ids))
        if not ids:
            return []
        self._run_statement(
            f"UPDATE {self._table_name} "
            f"SET {self._metadata_column} = {self._metadata_column} - 'parent_text' "
            f"WHERE id = ANY(%s) AND source_id = %s;",
            (ids, self._source_id),
        )
        return [(str(chunk_id), str(chunk_id)) for chunk_id in ids]

    def update_chunks_metadata(self, updates: Dict[str, Dict[str, Any]]) -> int:
        """Replace several chunks' metadata in one transaction, without embedding their text again.

        Args:
            updates: ``{chunk id: complete new metadata}``; ``source_id`` is
                stamped on each as :meth:`add_chunk` does.

        Returns:
            How many rows of this source were updated.
        """
        rows = [
            (Jsonb({**strip_null_bytes(dict(metadata or {})), "source_id": self._source_id}), int(chunk_id))
            for chunk_id, metadata in updates.items()
            if str(chunk_id).isdigit()
        ]
        if not rows:
            return 0
        conn = self._get_connection()
        cursor = conn.cursor()
        # Only internal names are interpolated; every value is a bound parameter.
        statement = (
            f"UPDATE {self._table_name} SET {self._metadata_column} = %s "  # nosec B608
            "WHERE id = %s AND source_id = %s;"
        )
        try:
            cursor.executemany(statement, [(metadata, chunk_id, self._source_id) for metadata, chunk_id in rows])
            updated = max(0, cursor.rowcount or 0)
            # A chunk's names and document key live in its metadata, so its index row is written again.
            self._reindex_lexical(cursor, [chunk_id for _, chunk_id in rows])
            conn.commit()
            self._bump_generation()
            return updated
        except Exception:
            conn.rollback()
            raise
        finally:
            cursor.close()

    def delete_chunk(self, chunk_id: str) -> bool:
        """Delete a specific chunk by its ID"""
        conn = self._get_connection()
        cursor = conn.cursor()
        
        try:
            delete_query = f"DELETE FROM {self._table_name} WHERE id = %s AND source_id = %s;"
            cursor.execute(delete_query, (int(chunk_id), self._source_id))
            deleted_count = cursor.rowcount
            conn.commit()
            if deleted_count:
                self._index_changed()
            
            return deleted_count > 0
            
        except Exception as e:
            conn.rollback()
            logging.error(f"Error deleting chunk: {e}")
            return False
        finally:
            cursor.close()

    def delete_chunks_by_source_path(self, path: str) -> int:
        """Delete this source's chunks whose ``metadata.source`` equals ``path``, in one statement.

        The path is a bound parameter; only internal names are interpolated.

        Returns:
            The number of rows deleted.

        Raises:
            Exception: Whatever the statement raised, after a rollback.
        """
        deleted = self._run_statement(
            f"DELETE FROM {self._table_name} WHERE source_id = %s AND {self._metadata_column}->>'source' = %s;",
            (self._source_id, path),
        )
        if deleted:
            self._index_changed()
        return deleted

    def _ids_where(self, sql_expr: str, paths: Iterable[str], manual: bool = True) -> List[str]:
        """Ids of this source's chunks whose ``sql_expr`` is one of ``paths``, lowest first.

        One targeted ``SELECT``; unlike :meth:`get_chunks`, an error is raised
        rather than read as "no chunks" (a page removal reads "no chunks" as
        safe to drop the page's tree entry).

        Args:
            sql_expr: The SQL expression over the metadata column to match.
            paths: The values to match; none runs no query.
            manual: False leaves out the chunks added by hand (D23).

        Returns:
            The ids.
        """
        wanted = list(dict.fromkeys(paths))
        if not wanted:
            return []
        params: Tuple[Any, ...] = (self._source_id, wanted)
        not_manual = ""
        if not manual:
            not_manual = f" AND COALESCE({self._metadata_column}->>'{CHUNK_ORIGIN_FIELD}', '') <> %s"
            params += (MANUAL_ORIGIN,)
        rows = self._run_statement(
            f"SELECT id FROM {self._table_name} WHERE source_id = %s AND {sql_expr} = ANY(%s){not_manual} ORDER BY id;",
            params,
            fetch=True,
        )
        return [str(row[0]) for row in rows]

    def chunk_ids_by_source_paths(self, paths: Iterable[str], manual: bool = True) -> List[str]:
        """Ids of this source's chunks whose ``metadata.source`` is one of ``paths``.

        Args:
            paths: The ``source`` values to match.
            manual: False leaves out the chunks added by hand (D23).
        """
        return self._ids_where(f"{self._metadata_column}->>'source'", paths, manual=manual)

    def chunk_ids_by_file_paths(self, paths: Iterable[str], manual: bool = True) -> List[str]:
        """Ids of this source's chunks whose ``metadata.file_path`` (else ``key``, else ``title``) is in ``paths``.

        The fallback is :func:`~docsgpt.vectorstore.base.legacy_path_key`'s, for chunks with no ``file_path``.

        Args:
            paths: The tree paths to match.
            manual: False leaves out the chunks added by hand (D23).
        """
        meta = self._metadata_column
        return self._ids_where(
            f"COALESCE(NULLIF({meta}->>'file_path', ''), NULLIF({meta}->>'key', ''), NULLIF({meta}->>'title', ''))",
            paths,
            manual=manual,
        )

    def delete_chunks(self, chunk_ids: Iterable[str]) -> int:
        """Delete several of this source's chunks in one statement, raising on error.

        Args:
            chunk_ids: Ids to delete.

        Returns:
            The number of rows deleted.
        """
        ids = [int(chunk_id) for chunk_id in dict.fromkeys(chunk_ids)]
        if not ids:
            return 0
        deleted = self._run_statement(
            f"DELETE FROM {self._table_name} WHERE id = ANY(%s) AND source_id = %s;",
            (ids, self._source_id),
        )
        if deleted:
            self._index_changed()
        return deleted

    @staticmethod
    @contextlib.contextmanager
    def _autocommit_read(conn) -> Iterator[None]:
        """Run the block's one read in autocommit when ``conn`` is idle, and set autocommit back after it.

        A read alone needs no transaction, and on a pooled connection each
        ``BEGIN`` and ``COMMIT`` costs a round trip. Autocommit is set back
        whatever the block raised, so the connection's next transaction is an
        ordinary one; a connection already in a transaction is left as it is.

        Args:
            conn: The store's connection.

        Yields:
            Nothing.
        """
        try:
            switch = conn.autocommit is False and conn.info.transaction_status.name == "IDLE"
        except Exception:
            switch = False
        if switch:
            conn.autocommit = True
        try:
            yield
        finally:
            if switch:
                try:
                    conn.autocommit = False
                except Exception:
                    # Broken connection: the pool discards it on release.
                    logging.debug("could not set autocommit back", exc_info=True)

    def _run_statement(self, sql: str, params: tuple, fetch: bool = False) -> Any:
        """Run one statement and commit, rolling back and raising on error.

        A read (``fetch``) runs in autocommit (:meth:`_autocommit_read`), so
        it costs one round trip.

        Args:
            sql: The statement; only internal names are interpolated into it.
            params: Its bound parameters.
            fetch: Return the fetched rows instead of the row count.

        Returns:
            The rows when ``fetch``, else the affected row count.
        """
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            if fetch:
                with self._autocommit_read(conn):
                    cursor.execute(sql, params)
                    result = cursor.fetchall()
            else:
                cursor.execute(sql, params)
                result = cursor.rowcount
            conn.commit()
            return result
        except Exception:
            try:
                conn.rollback()
            except Exception:
                # Connection already gone; nothing left to roll back.
                pass
            raise
        finally:
            cursor.close()

    def close(self) -> None:
        """Release this store's connection: back to the pool, or closed outright.

        A pooled connection is rolled back first when it is still in a
        transaction, so the next borrower gets a clean session.
        """
        conn = getattr(self, "_connection", None)
        if conn is None:
            return
        self._connection = None
        pgconn.release(
            self._connection_string, conn, getattr(self, "_pooled", False), helper=getattr(self, "_helper", False),
        )

    def __del__(self):
        """Release the connection when the object is destroyed. Never raises."""
        try:
            self.close()
        except Exception:
            # Interpreter teardown can null out module globals; never raise here.
            pass


def _vectors_dsn(connection_string: Optional[str], purpose: str) -> str:
    """The vectors database's DSN: ``connection_string``, else ``PGVECTOR_CONNECTION_STRING``, else ``POSTGRES_URI``.

    Args:
        connection_string: An explicit DSN, if any.
        purpose: What it is for, said in the error when none is set.

    Raises:
        ValueError: No DSN is set.
    """
    dsn = connection_string or settings.PGVECTOR_CONNECTION_STRING
    if not dsn and settings.POSTGRES_URI:
        from docsgpt.core.db_uri import normalize_pgvector_connection_string

        dsn = normalize_pgvector_connection_string(settings.POSTGRES_URI)
    if not dsn:
        raise ValueError(f"Set PGVECTOR_CONNECTION_STRING or POSTGRES_URI to {purpose}.")
    return dsn


def chunk_counts_by_source(*, connection_string: Optional[str] = None) -> Dict[str, int]:
    """Count the chunks of every source in the vectors table, without building a store.

    One ``GROUP BY`` over the whole ``documents`` table (the store's default,
    the only one ``VectorCreator`` builds): meant for an operator's report,
    not a request path.

    Args:
        connection_string: The vectors database; defaults like ``PGVectorStore``.

    Returns:
        ``{source_id: chunk count}``.
    """
    dsn = _vectors_dsn(connection_string, "count pgvector chunks")
    import psycopg

    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT source_id, count(*) FROM documents GROUP BY source_id;")
            return {str(source_id): int(count) for source_id, count in cursor.fetchall()}


def chunk_and_vector_counts(*, connection_string: Optional[str] = None) -> Dict[str, Tuple[int, int]]:
    """Every source's chunks, and how many of them have a vector, in one ``GROUP BY`` over the vectors table.

    For the ``index-lexical`` sweep: its keyword phase needs the chunks, its
    per-source vector index phase the vectors.

    Args:
        connection_string: The vectors database; defaults like ``PGVectorStore``.

    Returns:
        dict: ``{source_id: (chunks, chunks with a vector)}``.
    """
    dsn = _vectors_dsn(connection_string, "count pgvector chunks")
    import psycopg

    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT source_id, count(*), count(embedding) FROM documents GROUP BY source_id;")
            return {str(source_id): (int(chunks), int(vectors)) for source_id, chunks, vectors in cursor.fetchall()}


def lexical_pending_sources(
    *, connection_string: Optional[str] = None, chunk_counts: Optional[Dict[str, int]] = None,
) -> Dict[str, int]:
    """Every source whose chunks are not all in the word-rarity index, with how many are missing.

    Two ``GROUP BY`` counts, one over the vectors table and one over its index
    rows of the current version; meant for the ``index-lexical`` sweep, not a
    request path.

    Args:
        connection_string: The vectors database; defaults like ``PGVectorStore``.
        chunk_counts: The vectors table's counts (:func:`chunk_counts_by_source`),
            when the sweep has read them already.

    Returns:
        ``{source_id: chunks without a current row}``, only the sources with some.

    Raises:
        RuntimeError: The index table does not exist (the schema was not created at startup).
    """
    dsn = _vectors_dsn(connection_string, "index pgvector chunks")
    import psycopg

    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT to_regclass(%s);", (lexical_table_name("documents"),))
            if cursor.fetchone()[0] is None:
                raise RuntimeError(
                    f"The keyword index table {lexical_table_name('documents')} does not exist yet. The app creates "
                    "it at startup while AUTO_VECTOR_SCHEMA is on; with it off, start the app once with "
                    "AUTO_VECTOR_SCHEMA=true as a role that may create tables, before indexing."
                )
            if chunk_counts is None:
                cursor.execute("SELECT source_id, count(*) FROM documents GROUP BY source_id;")
                chunks = {str(source_id): int(count) for source_id, count in cursor.fetchall()}
            else:
                chunks = dict(chunk_counts)
            cursor.execute(
                f"SELECT source_id, count(*) FROM {lexical_table_name('documents')} "  # nosec B608
                "WHERE version = %s GROUP BY source_id;",
                (LEXICAL_VERSION,),
            )
            indexed = {str(source_id): int(count) for source_id, count in cursor.fetchall()}
    return {
        source_id: count - indexed.get(source_id, 0)
        for source_id, count in chunks.items()
        if count > indexed.get(source_id, 0)
    }


def _side_complete_sql(dense: bool) -> str:
    """SQL of a ready-table row ``r`` that is complete under the side tables' generation now."""
    return (
        f"coalesce(r.layout{' AND r.dense' if dense else ''} "
        f"AND r.generation = {side_generation_sql('documents')}, false)"
    )


def side_sources_pending(
    source_ids: Sequence[str], *, dense: bool = True, connection_string: Optional[str] = None,
) -> Optional[List[str]]:
    """Of ``source_ids``, those not marked ready (:meth:`PGVectorStore.mark_side_ready`) under today's generation.

    One read of the ready table, for the ``index-lexical`` sweep. Flags of
    sources not in ``source_ids`` (gone since) are deleted with it, by a role
    that may.

    Args:
        source_ids: Every source with chunks (the sweep's counts).
        dense: Whether the half-precision rows count (this role keeps them);
            without, a source ready through its layout is not looked at again.
        connection_string: The vectors database; defaults like ``PGVectorStore``.

    Returns:
        list | None: The sources to check, in the order given; None without
        the side tables (nothing to do).
    """
    dsn = _vectors_dsn(connection_string, "keep the pgvector side tables")
    import psycopg

    ready = side_ready_table_name("documents")
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT to_regclass(%s) IS NOT NULL AND to_regclass(%s) IS NOT NULL, to_regclass(%s) IS NOT NULL, "
                "coalesce(has_table_privilege(to_regclass(%s), 'DELETE'), false);",
                (ready, layout_table_name("documents"), dense_table_name("documents"), ready),
            )
            there, has_dense, may_delete = cursor.fetchone() or (False, False, False)
            if there is not True:
                return None
            ids = [str(source_id) for source_id in source_ids]
            cursor.execute(
                f"SELECT s.id FROM unnest(%s::text[]) WITH ORDINALITY AS s(id, n) LEFT JOIN {ready} r "  # nosec B608
                f"ON r.source_id = s.id WHERE NOT {_side_complete_sql(has_dense is True and dense)} ORDER BY s.n;",
                (ids,),
            )
            pending = [row[0] for row in cursor.fetchall()]
            if may_delete is True:
                cursor.execute(f"DELETE FROM {ready} WHERE source_id <> ALL(%s::text[]);", (ids,))  # nosec B608
        conn.commit()
    return pending


def repair_side_schema(*, connection_string: Optional[str] = None) -> bool:
    """Make whatever is missing of the side tables and what keeps them (:func:`ensure_side_schema`), from the sweep.

    For a boot that could not: its DDL gave up waiting for a lock, or ran as
    a role that may not make them. In a transaction of its own, under the
    schema lock boot takes, skipped while another process holds it. Rows a
    missing trigger left behind need no emptying: the trigger made again
    changes the side tables' generation, so no source reads through them
    until the sweep has checked and rewritten them.

    Args:
        connection_string: The vectors database; defaults like ``PGVectorStore``.

    Returns:
        bool: Whether the side schema is complete (False also when skipped).
    """
    dsn = _vectors_dsn(connection_string, "keep the pgvector side tables")
    import psycopg

    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_xact_lock(hashtext(%s));", (SCHEMA_LOCK_KEY,))
            if (cursor.fetchone() or (False,))[0] is not True:
                return False
            complete = ensure_side_schema(cursor)
        conn.commit()
    return complete


_SWEEP_SKIP_LOGGED: Dict[str, bool] = {}


def _log_skip_once(what: str, message: str, *args: Any) -> None:
    """Log why a sweep chore is skipped: once per process at INFO, then at DEBUG."""
    log = logging.debug if _SWEEP_SKIP_LOGGED.get(what) else logging.info
    _SWEEP_SKIP_LOGGED[what] = True
    log(message, *args)


def side_backfill_allowed(*, connection_string: Optional[str] = None) -> Tuple[bool, bool]:
    """Whether this role may write the layout rows, and the half-precision rows, the sweep backfills.

    The layout backfill inserts and updates the layout and ready tables'
    rows, and locks the chunks it reads (``FOR SHARE``, which needs
    ``UPDATE``); the half-precision one inserts and updates that table's rows,
    calls the copy function, and locks the index rows too. Without the
    layout's, the backfill is skipped; without the half-precision one's, it
    keeps the layout alone, and the sources read through their layout only.
    Either is said once per process, not at every tick.

    Args:
        connection_string: The vectors database; defaults like ``PGVectorStore``.

    Returns:
        tuple: ``(layout, dense)``; ``dense`` is False too without the table.
    """
    dsn = _vectors_dsn(connection_string, "keep the pgvector side tables")
    import psycopg

    layout, dense = layout_table_name("documents"), dense_table_name("documents")
    ready, lexical = side_ready_table_name("documents"), lexical_table_name("documents")
    # Both: ``has_table_privilege`` of a list of privileges is true when any of them is held.
    writes = (
        "coalesce(has_table_privilege(to_regclass(%s), 'INSERT') AND has_table_privilege(to_regclass(%s), 'UPDATE'), "
        "false)"
    )
    with psycopg.connect(dsn, autocommit=True) as conn:
        row = conn.execute(
            f"SELECT {writes}, {writes}, coalesce(has_any_column_privilege(to_regclass(%s), 'UPDATE'), false), "
            f"to_regclass(%s) IS NOT NULL, {writes}, "
            "coalesce((SELECT has_function_privilege(p.oid, 'EXECUTE') FROM pg_proc p "
            "WHERE p.proname = %s AND p.pronamespace = (SELECT relnamespace FROM pg_class "
            "WHERE oid = to_regclass(%s)) LIMIT 1), false), "
            "coalesce(has_any_column_privilege(to_regclass(%s), 'UPDATE'), false);",
            (layout, layout, ready, ready, "documents", dense, dense, dense, dense_copy_function("documents"), dense,
             lexical),
        ).fetchone()
    layout_names = ("INSERT, UPDATE on " + layout, "INSERT, UPDATE on " + ready, "UPDATE on documents")
    dense_names = ("INSERT, UPDATE on " + dense, "EXECUTE on " + dense_copy_function("documents"),
                   "UPDATE on " + lexical)
    granted = list(row or (False,) * 7)
    layout_missing = [name for name, ok in zip(layout_names, granted[:3]) if ok is not True]
    dense_there = granted[3] is True
    dense_missing = [name for name, ok in zip(dense_names, granted[4:]) if ok is not True] if dense_there else []
    if layout_missing:
        _log_skip_once(
            "side_backfill", "index-lexical: the side rows' backfill is skipped; this role lacks %s",
            ", ".join(layout_missing + dense_missing),
        )
    elif dense_missing:
        _log_skip_once(
            "side_backfill_dense", "index-lexical: the half-precision rows' backfill is skipped (the layout's runs); "
            "this role lacks %s", ", ".join(dense_missing),
        )
    return not layout_missing, not layout_missing and dense_there and not dense_missing


#: The meta key prefix of the one rebuild of the side tables' indexes, followed by the side tables' generation
#: (:func:`side_generation_sql`): ``done:<time>``, or ``claimed:<time>|<token>`` while a process rebuilds them
#: (a claim older than :data:`COMPACT_LEASE_SECONDS` is taken over). Side tables made again or emptied are of
#: another generation, so their indexes are rebuilt once more after their refill; a rebuild of an index leaves
#: the generation as it was.
SIDE_INDEXES_COMPACTED = "side_indexes_compacted"
COMPACT_LEASE_SECONDS = 3600
#: DSN -> the meta key this process saw done.
_COMPACTED: Dict[str, str] = {}


def compact_side_indexes(
    source_ids: Sequence[str], *, dense: bool = True, connection_string: Optional[str] = None,
) -> Optional[str]:
    """Rebuild the side tables' indexes once, after their backfill is over, so their pages are full.

    The backfill inserts into the middle of the indexes, source by source,
    and leaves their pages about two thirds full; rebuilt, they hold the same
    rows in fewer pages, which is what a cold read pays for. Runs once per
    database and side-table generation (made again or emptied, they are
    rebuilt once more after their refill), with ``REINDEX INDEX
    CONCURRENTLY`` (writes go on):

    - Only by a role that owns the side tables (or a superuser); another
      role skips it, with one log line per process.
    - Only while every side index there is valid; nothing is claimed before.
    - Claimed only when every one of ``source_ids`` is marked ready under the
      generation the claim is for, in the claim's own statement: a refill
      still to come (tables emptied since the sweep looked) claims nothing.
    - The process that claims it in :data:`META_TABLE` holds the claim, with
      a token of its own, for :data:`COMPACT_LEASE_SECONDS`; one that died
      holding it (killed mid-way) is taken over after that, and settles
      nothing then.
    - The invalid leftovers of a rebuild that failed (``<index>_ccnew``,
      ``_ccold``...) are dropped first, concurrently.
    - A failed rebuild gives the claim back for the next sweep.
    - PostgreSQL before 12 can't rebuild concurrently: there it is marked
      done and nothing is rebuilt.

    Args:
        source_ids: Every source with chunks (the sweep's counts).
        dense: Whether the half-precision rows count toward ready (as in :func:`side_sources_pending`).
        connection_string: The vectors database; defaults like ``PGVectorStore``.

    Returns:
        str | None: ``"rebuilt"``, ``"error"`` or ``"skipped"`` (an old
        server); None when done, claimed by another process, or not due.
    """
    dsn = _vectors_dsn(connection_string, "rebuild the pgvector side indexes")
    import psycopg

    tables = (layout_table_name("documents"), dense_table_name("documents"))
    indexes = (layout_index_name("documents"), dense_index_name("documents"))
    ready = side_ready_table_name("documents")
    with psycopg.connect(dsn, autocommit=True) as conn:
        layout_there, has_dense, has_meta, has_ready = conn.execute(
            "SELECT to_regclass(%s) IS NOT NULL, to_regclass(%s) IS NOT NULL, to_regclass(%s) IS NOT NULL, "
            "to_regclass(%s) IS NOT NULL;",
            (tables[0], tables[1], META_TABLE, ready),
        ).fetchone()
        if not (layout_there and has_meta and has_ready):
            return None
        generation = conn.execute(f"SELECT {side_generation_sql('documents')};").fetchone()[0]
        meta_key = f"{SIDE_INDEXES_COMPACTED}:{generation}"
        if _COMPACTED.get(dsn) == meta_key:
            return None
        state = conn.execute(
            f"SELECT value FROM {META_TABLE} WHERE key = %s;", (meta_key,),  # nosec B608
        ).fetchone()
        if state and str(state[0]).startswith("done:"):
            _COMPACTED[dsn] = meta_key
            return None
        # Rebuilding (and dropping a failed rebuild's leftovers) takes the tables' owner: another role
        # leaves it to the owner's sweep rather than fail at every idle tick.
        owner = conn.execute(
            "SELECT coalesce(bool_and(pg_has_role(c.relowner, 'USAGE')), true) FROM pg_class c "
            "WHERE c.oid IN (SELECT to_regclass(t) FROM unnest(%s::text[]) t);",
            (list(tables),),
        ).fetchone()
        if not owner or owner[0] is not True:
            _log_skip_once("compact", "index-lexical: the side indexes' rebuild is left to the tables' owner")
            return None
        # Each side table there needs its index, valid, before the rebuild is claimed.
        for table, index in zip(tables, indexes):
            present, valid = conn.execute(
                "SELECT to_regclass(%s) IS NOT NULL, "
                "coalesce((SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(%s)), false);",
                (table, index),
            ).fetchone()
            if present is True and valid is not True:
                return None
        # The claim carries a token of its own, so a process whose lease another took over settles nothing;
        # and it is made only while the generation is still the one of its key and every source is marked
        # ready under it (the tables' backfill over), checked in the same statement.
        token = uuid.uuid4().hex
        claimed = conn.execute(
            f"INSERT INTO {META_TABLE} AS meta (key, value) "  # nosec B608
            "SELECT %s, 'claimed:' || now()::text || '|' || %s "
            f"WHERE %s = {side_generation_sql('documents')} AND NOT EXISTS (SELECT 1 FROM unnest(%s::text[]) s(id) "
            f"LEFT JOIN {ready} r ON r.source_id = s.id WHERE NOT {_side_complete_sql(has_dense is True and dense)}) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value WHERE meta.value LIKE 'claimed:%%' "
            "AND split_part(substr(meta.value, 9), '|', 1)::timestamptz < now() - make_interval(secs => %s) "
            "RETURNING value;",
            (meta_key, token, generation, [str(source_id) for source_id in source_ids], COMPACT_LEASE_SECONDS),
        ).fetchone()
        if not claimed:
            return None
        claim = claimed[0]
        outcome = "rebuilt"
        try:
            if int(conn.execute("SHOW server_version_num;").fetchone()[0]) < 120000:
                outcome = "skipped"
            else:
                for (leftover,) in conn.execute(
                    "SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                    "WHERE i.indrelid IN (SELECT to_regclass(t) FROM unnest(%s::text[]) t) AND NOT i.indisvalid "
                    "AND c.relname ~ '_cc(new|old)[0-9]*$';",
                    (list(tables),),
                ).fetchall():
                    conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_ident(leftover)};")
                    logging.info("%s: a failed rebuild's leftover, dropped", leftover)
                for index in indexes:
                    if conn.execute("SELECT to_regclass(%s) IS NOT NULL;", (index,)).fetchone()[0] is True:
                        started = time.monotonic()
                        conn.execute(f"REINDEX INDEX CONCURRENTLY {index};")
                        logging.info("%s: rebuilt in %.1f s, its backfill over", index, time.monotonic() - started)
        except Exception:
            logging.warning("Rebuilding the side tables' indexes failed; the next sweep tries again", exc_info=True)
            conn.execute(
                f"DELETE FROM {META_TABLE} WHERE key = %s AND value = %s;", (meta_key, claim),  # nosec B608
            )
            return "error"
        settled = conn.execute(
            f"UPDATE {META_TABLE} SET value = 'done:' || now()::text WHERE key = %s AND value = %s;",  # nosec B608
            (meta_key, claim),
        )
        if not settled.rowcount:
            # Its lease ran out and another process took the claim over: that one settles it.
            return None
        _COMPACTED[dsn] = meta_key
    return outcome


def vacuum_side_tables(*, connection_string: Optional[str] = None) -> None:
    """``VACUUM (ANALYZE)`` the side tables after a backfill, so their pages read by index-only scan.

    An index-only scan reads a page's rows from the index alone once the page
    is marked all-visible, which a vacuum does; rows the backfill just wrote
    are not, until autovacuum gets to them. A failure is logged, never raised.

    Args:
        connection_string: The vectors database; defaults like ``PGVectorStore``.
    """
    dsn = _vectors_dsn(connection_string, "vacuum the pgvector side tables")
    import psycopg

    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            for table in (layout_table_name("documents"), dense_table_name("documents")):
                found = conn.execute("SELECT to_regclass(%s) IS NOT NULL;", (table,)).fetchone()
                if found and found[0] is True:
                    conn.execute(f"VACUUM (ANALYZE) {table};")
    except Exception:
        logging.warning("Vacuuming the side tables of the vectors table failed", exc_info=True)


def _document_key_index_state(cursor: Any, table_name: str, name: str) -> str:
    """Where the document-key index of a vectors table stands, one statement at a time.

    A concurrent build's index is invalid until the build ends, so an invalid
    index is taken for a failed build only while no other backend is building
    an index on the table, read again once no build is seen (``pg_stat_progress_create_index``, which shows a
    build's table to its own role and to ``pg_read_all_stats``). Dropping it
    then would throw away a build in progress; and a build started then would
    only wait behind the other.

    Args:
        cursor: A cursor on an autocommit connection.
        table_name: The vectors table.
        name: Its document-key index.

    Returns:
        str: ``"no_table"``, ``"present"`` (valid), ``"building"`` (another
        backend is building an index on the table, or its invalid index
        appeared between the reads), ``"invalid"`` (a failed build) or
        ``"missing"``.
    """
    cursor.execute("SELECT to_regclass(%s);", (table_name,))
    if cursor.fetchone()[0] is None:
        return "no_table"
    validity = "SELECT indexrelid, indisvalid FROM pg_index WHERE indexrelid = to_regclass(%s);"
    cursor.execute(validity, (name,))
    first = cursor.fetchone()
    if first is not None and first[1]:
        return "present"
    cursor.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_stat_progress_create_index "
        "WHERE relid = to_regclass(%s) AND pid <> pg_backend_pid());",
        (table_name,),
    )
    if cursor.fetchone()[0]:
        return "building"
    # Read again: a build that ended between the two reads above is valid now (a
    # build's progress row goes only after it has committed the index valid), and
    # an invalid index that was not there before, or is another one, is a build
    # begun since.
    cursor.execute(validity, (name,))
    row = cursor.fetchone()
    if row is None:
        return "missing"
    if row[1]:
        return "present"
    return "invalid" if first is not None and first[0] == row[0] else "building"


def ensure_document_key_index(
    *, connection_string: Optional[str] = None, table_name: str = "documents", metadata_column: str = "metadata",
) -> str:
    """Build the vectors table's document-key index concurrently, when it is missing or invalid.

    ``create_schema`` creates the index only on an empty table: a plain build
    on a filled one would hold every chunk write for its whole length. This
    builds it with ``CREATE INDEX CONCURRENTLY`` on an autocommit connection,
    so writes go on. One process builds it at a time, under a Redis lock
    (``index_lock.document_key_index_lock``) rather than a Postgres session
    lock, which a transaction-mode pooler would take and release on different
    server connections. Every statement stands alone, so it runs the same
    through a pooler as on a direct connection. Without Redis it builds
    unlocked; a build already running on the table is still left alone. An
    invalid index (a concurrent build that failed) is dropped concurrently and
    built again. Reads never depend on the index: without it
    ``chunks_of_documents`` reads through the ``source_id`` index, slower.

    Args:
        connection_string: The vectors database; defaults like ``PGVectorStore``.
        table_name: The vectors table.
        metadata_column: Its JSONB metadata column.

    Returns:
        str: ``"present"`` (valid already), ``"built"``, ``"rebuilt"`` (an
        invalid one replaced), ``"locked"`` (another process is building it)
        or ``"no_table"``.
    """
    dsn = _vectors_dsn(connection_string, "index pgvector chunks")
    return _ensure_index_concurrently(
        dsn, table_name, document_key_index_name(table_name),
        document_key_index_sql(table_name, metadata_column, concurrently=True),
    )


def ensure_source_order_index(*, connection_string: Optional[str] = None, table_name: str = "documents") -> str:
    """Build the vectors table's ``(source_id, id)`` index concurrently, when it is missing or invalid.

    The side tables' sweep goes through a source's chunks by it, a slice of
    ids at a time, so a pass costs the source's own rows, wherever in the
    table they are. Built as :func:`ensure_document_key_index` builds its own
    (and under the same lock: one concurrent build on the table at a time).

    Args:
        connection_string: The vectors database; defaults like ``PGVectorStore``.
        table_name: The vectors table.

    Returns:
        str: As :func:`ensure_document_key_index`.
    """
    dsn = _vectors_dsn(connection_string, "index pgvector chunks")
    return _ensure_index_concurrently(
        dsn, table_name, source_order_index_name(table_name), source_order_index_sql(table_name, concurrently=True),
    )


def _ensure_index_concurrently(dsn: str, table_name: str, name: str, create: str) -> str:
    """:func:`ensure_document_key_index`'s work for the index ``name``, made by ``create`` (a concurrent build)."""
    import psycopg

    from docsgpt.vectorstore.index_lock import SourceBusy, document_key_index_lock

    with psycopg.connect(dsn, autocommit=True) as conn:
        with conn.cursor() as cursor:
            state = _document_key_index_state(cursor, table_name, name)
            if state in ("missing", "invalid"):
                try:
                    with document_key_index_lock(table_name):
                        # Again under the lock: another build may have ended or begun since.
                        state = _document_key_index_state(cursor, table_name, name)
                        if state in ("missing", "invalid"):
                            return _build_index(cursor, table_name, name, create, state)
                except SourceBusy:
                    state = "building"
            if state == "building":
                logging.info("%s: another process is building it; skipped", name)
                return "locked"
            return state


def _build_index(cursor: Any, table_name: str, name: str, create: str, state: str) -> str:
    """Build an index concurrently (``create``), dropping a failed build's invalid index first.

    Args:
        cursor: A cursor on an autocommit connection.
        table_name: The vectors table.
        name: The index.
        create: Its ``CREATE INDEX CONCURRENTLY``.
        state: ``"missing"`` or ``"invalid"`` (:func:`_document_key_index_state`).

    Returns:
        str: ``"built"``, or ``"rebuilt"`` when an invalid index was replaced.
    """
    outcome = "built"
    if state == "invalid":
        logging.warning("%s is invalid (a failed concurrent build); dropping it to build it again", name)
        cursor.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name};")
        outcome = "rebuilt"
    logging.info("%s: building it concurrently on %s", name, table_name)
    started = time.monotonic()
    cursor.execute(create)
    logging.info("%s: built in %.1f s", name, time.monotonic() - started)
    return outcome

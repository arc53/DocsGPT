import json
import logging
import math
import re
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from psycopg.types.json import Jsonb

from docsgpt.core.settings import settings
from docsgpt.storage.db.document_identity import CHUNK_ORIGIN_FIELD, MANUAL_ORIGIN
from docsgpt.utils import strip_null_bytes
from docsgpt.vectorstore import pgconn
from docsgpt.vectorstore.base import CAPABILITIES, BaseVectorStore, StagedIndexIncomplete, document_field_of
from docsgpt.vectorstore.document_class import Document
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

#: BM25's saturation and length normalisation.
BM25_K1 = 1.2
BM25_B = 0.75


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


def _md5_keys(doc_keys: Iterable[str]) -> List[str]:
    """``md5`` of each document key, as the index's ``(source_id, md5(doc_key))`` index stores it."""
    import hashlib

    return sorted({hashlib.md5(str(key).encode(), usedforsecurity=False).hexdigest() for key in doc_keys if key})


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
    return (
        f"CASE WHEN jsonb_typeof({meta}->'doc_id') = 'string' AND btrim({meta}->>'doc_id') <> '' "
        f"THEN {meta}->>'doc_id' ELSE {meta}->>'source' END"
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
                ([*indexes, document_key_index_name(table_name)],),
            )
            missing = {row[0] for row in cursor.fetchall()}
            for name, statement in indexes.items():
                if name in missing:
                    cursor.execute(statement)
            # The index that reads a document's chunks by key. Built here only on an empty
            # table, where it is instant: on a filled one a plain build would hold chunk
            # writes for its whole length, so ``ensure_document_key_index`` builds it
            # concurrently from the ``index-lexical`` sweep or ``docsgpt lexical-index``.
            if document_key_index_name(table_name) in missing:
                cursor.execute(f"SELECT NOT EXISTS (SELECT 1 FROM {table_name});")  # nosec B608
                row = cursor.fetchone()
                if row and row[0] is True:
                    cursor.execute(document_key_index_sql(table_name, metadata_column))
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
        """The WHERE clause scoping a search to this source (and to ``doc_ids``' chunks), with its values."""
        if doc_ids is None:
            return "WHERE source_id = %s ", (self._source_id,)
        return (
            f"WHERE source_id = %s AND {self._metadata_column}->>'doc_id' = ANY(%s) ",
            (self._source_id, doc_ids),
        )

    def _nearest_sql(self, doc_ids: Optional[List[str]] = None) -> str:
        """Build the nearest-neighbour SELECT for this store's table.

        Identifiers (table/column names) come from this instance's
        construction, never from a request, so they cannot be interpolated by a
        caller; the query *values* are always bound parameters. With
        ``doc_ids`` the rows are those documents' chunks only (D28).
        """
        scope, _ = self._scope_sql(doc_ids)
        return (
            f"SELECT id, {self._text_column}, {self._metadata_column}, "
            f"({self._vector_column} <=> %s::vector) AS distance "
            f"FROM {self._table_name} "
            f"{scope}"
            f"ORDER BY {self._vector_column} <=> %s::vector "
            "LIMIT %s;"
        )

    def _nearest_params(self, query_vector, k: int, doc_ids: Optional[List[str]] = None) -> tuple:
        """The values of :meth:`_nearest_sql`, in placeholder order."""
        _, scope = self._scope_sql(doc_ids)
        return (query_vector, *scope, query_vector, k)

    def _exact_search(self, cursor, query_vector, k: int, ann_results: list, doc_ids: Optional[List[str]] = None) -> list:
        """Redo a short indexed search exactly, when the source (or its filtered documents) has more rows.

        Args:
            cursor: Open cursor on the search connection.
            query_vector: The embedded query.
            k: Requested top-k.
            ann_results: What the indexed search returned.
            doc_ids: The documents the search is scoped to, if any.

        Returns:
            list: Exact rows when the indexed search under-returned, otherwise
            ``ann_results`` unchanged.
        """
        try:
            scope, values = self._scope_sql(doc_ids)
            cursor.execute(f"SELECT count(*) FROM {self._table_name} {scope}", values)
            available = cursor.fetchone()[0]
            if len(ann_results) >= min(k, available):
                return ann_results

            cursor.execute("SET LOCAL enable_indexscan = off;")
            cursor.execute("SET LOCAL enable_bitmapscan = off;")
            cursor.execute(
                self._nearest_sql(doc_ids),
                self._nearest_params(query_vector, k, doc_ids),
            )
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
        finally:
            try:
                # RESET, not "= on": a deployment may disable these globally.
                cursor.execute("RESET enable_indexscan;")
                cursor.execute("RESET enable_bitmapscan;")
            except Exception:
                # Cursor/transaction already unusable; the settings die with it.
                pass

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
                D28), in the query.
        """
        doc_ids = kwargs.pop("doc_ids", None)
        if doc_ids is not None:
            doc_ids = sorted(str(doc_id) for doc_id in doc_ids)
            if not doc_ids:
                return []
        if query_vector is None:
            query_vector = self._embedding.embed_query(question)

        conn = self._get_connection()
        cursor = conn.cursor()

        try:
            # Use cosine distance for similarity search with proper vector formatting
            cursor.execute(self._nearest_sql(doc_ids), self._nearest_params(query_vector, k, doc_ids))
            results = cursor.fetchall()

            # An ANN index filters ``source_id`` *after* choosing candidates, so
            # a source holding a small share of the table can come back short —
            # or empty — no matter how the index is tuned. Raising probes /
            # ef_search only moves that threshold. When the result looks short,
            # redo the query exactly: correctness is worth one extra scan, and a
            # silent empty result reaches the model as "no documents exist".
            if len(results) < k:
                results = self._exact_search(cursor, query_vector, k, results, doc_ids)

            max_distance = None
            if score_threshold is not None:
                max_distance = 1.0 - float(score_threshold)

            documents = []
            for row_id, text, metadata, distance in results:
                if max_distance is not None and distance is not None and distance > max_distance:
                    continue
                metadata = metadata or {}
                score = None if distance is None else 1.0 - float(distance)
                documents.append(
                    (Document(page_content=text, metadata=metadata, doc_id=str(row_id)), score)
                )

            # End the read transaction. On a persistent (pooled) connection an
            # uncommitted SELECT leaves the backend "idle in transaction",
            # pinning a snapshot and blocking VACUUM for as long as the store
            # lives.
            conn.commit()
            return documents

        except Exception as e:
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

    def _write_lexical(self, cursor, rows: Iterable[Tuple[Any, str, Dict[str, Any]]]) -> bool:
        """Write the index rows of ``(id, text, metadata)`` chunks in the caller's transaction.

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
        sql = (
            f"SELECT d.id, d.{self._text_column}, d.{self._metadata_column}, {score} AS score "  # nosec B608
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
        return [
            (Document(page_content=text, metadata=metadata or {}, doc_id=str(row_id)), float(row_score or 0.0))
            for row_id, text, metadata, row_score in rows
        ]

    def lexical_dense(
        self,
        query_vector: List[float],
        k: int,
        doc_keys: Sequence[str],
        doc_ids: Optional[Sequence[str]] = None,
    ) -> List[Tuple[Document, float]]:
        """The nearest chunks of some documents by the vector, for ranking inside them.

        Args:
            query_vector: The embedded query.
            k: Most rows returned.
            doc_keys: The documents (``lexical.document_key``); none gives no rows.
            doc_ids: Only chunks of these catalog documents too (a document filter).

        Returns:
            list: ``(Document, cosine similarity)``, nearest first.
        """
        if not doc_keys or k <= 0 or (doc_ids is not None and not doc_ids):
            return []
        scope, scope_values = self._lexical_scope(doc_keys, doc_ids)
        rows = self._run_statement(
            f"SELECT d.id, d.{self._text_column}, d.{self._metadata_column}, "  # nosec B608
            f"(d.{self._vector_column} <=> %s::vector) AS distance "
            f"FROM {self._lexical_table} l JOIN {self._table_name} d ON d.id = l.id "
            f"WHERE l.source_id = %s {scope}"
            f"ORDER BY d.{self._vector_column} <=> %s::vector LIMIT %s;",
            (query_vector, self._source_id, *scope_values, query_vector, int(k)),
            fetch=True,
        )
        return [
            (
                Document(page_content=text, metadata=metadata or {}, doc_id=str(row_id)),
                0.0 if distance is None else 1.0 - float(distance),
            )
            for row_id, text, metadata, distance in rows
        ]

    def chunks_of_documents(self, doc_keys: Iterable[str], limit: int = 5000) -> List[Dict[str, Any]]:
        """The chunks of several documents in document order (ordinal, else id), read in one query by their metadata.

        A chunk's document is its ``doc_id`` when that is non-blank text, else
        its ``source`` (``lexical.document_key``), matched in SQL by the same
        rule (:func:`document_key_sql`), so a document is read whole whether or
        not the keyword index holds it yet. The ``md5`` of that key is read
        through ``{table}_source_doc_key_idx`` when it exists, else through the
        ``source_id`` index, slower.

        Args:
            doc_keys: The documents' keys (``lexical.document_key``).
            limit: Most chunks returned.

        Returns:
            list[dict]: ``{"doc_id", "text", "metadata"}`` rows.
        """
        keys = sorted({str(key) for key in doc_keys if key})
        if not keys:
            return []
        meta = self._metadata_column
        document = document_key_sql(meta)
        rows = self._run_statement(
            f"SELECT id, {self._text_column}, {meta} FROM {self._table_name} "  # nosec B608
            # The key's md5 is what ``{table}_source_doc_key_idx`` holds; the key itself is the exact check.
            f"WHERE source_id = %s AND md5({document}) = ANY(%s) AND {document} = ANY(%s) "
            # Document order: the chunk's ordinal where it has one, else insertion order.
            f"ORDER BY CASE WHEN jsonb_typeof({meta}->'ordinal') = 'number' THEN ({meta}->>'ordinal')::numeric END "
            "NULLS LAST, id LIMIT %s;",
            (self._source_id, _md5_keys(keys), keys, int(limit)),
            fetch=True,
        )
        wanted = set(keys)
        return [
            {"doc_id": str(row_id), "text": text, "metadata": metadata or {}}
            for row_id, text, metadata in rows
            if document_key(metadata or {}) in wanted
        ]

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
            # The old chunks' index rows went with them (``ON DELETE CASCADE``); the staged ones move too.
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

    def _run_statement(self, sql: str, params: tuple, fetch: bool = False) -> Any:
        """Run one statement and commit, rolling back and raising on error.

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
            cursor.execute(sql, params)
            result = cursor.fetchall() if fetch else cursor.rowcount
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
        pgconn.release(self._connection_string, conn, getattr(self, "_pooled", False))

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


def lexical_pending_sources(*, connection_string: Optional[str] = None) -> Dict[str, int]:
    """Every source whose chunks are not all in the word-rarity index, with how many are missing.

    Two ``GROUP BY`` counts, one over the vectors table and one over its index
    rows of the current version; meant for the ``index-lexical`` sweep, not a
    request path.

    Args:
        connection_string: The vectors database; defaults like ``PGVectorStore``.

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
            cursor.execute("SELECT source_id, count(*) FROM documents GROUP BY source_id;")
            chunks = {str(source_id): int(count) for source_id, count in cursor.fetchall()}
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
    import psycopg

    from docsgpt.vectorstore.index_lock import SourceBusy, document_key_index_lock

    name = document_key_index_name(table_name)
    with psycopg.connect(dsn, autocommit=True) as conn:
        with conn.cursor() as cursor:
            state = _document_key_index_state(cursor, table_name, name)
            if state in ("missing", "invalid"):
                try:
                    with document_key_index_lock(table_name):
                        # Again under the lock: another build may have ended or begun since.
                        state = _document_key_index_state(cursor, table_name, name)
                        if state in ("missing", "invalid"):
                            return _build_document_key_index(cursor, table_name, metadata_column, name, state)
                except SourceBusy:
                    state = "building"
            if state == "building":
                logging.info("%s: another process is building it; skipped", name)
                return "locked"
            return state


def _build_document_key_index(cursor: Any, table_name: str, metadata_column: str, name: str, state: str) -> str:
    """Build the document-key index concurrently, dropping a failed build's invalid index first.

    Args:
        cursor: A cursor on an autocommit connection.
        table_name: The vectors table.
        metadata_column: Its JSONB metadata column.
        name: The index.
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
    cursor.execute(document_key_index_sql(table_name, metadata_column, concurrently=True))
    logging.info("%s: built in %.1f s", name, time.monotonic() - started)
    return outcome

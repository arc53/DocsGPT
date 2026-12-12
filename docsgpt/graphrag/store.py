"""Per-source knowledge-graph store co-located with the pgvector ``documents`` table.

GraphRAG is pgvector-only: the graph tables live in the same DB as the pgvector
store and are created at boot by ``ensure_vector_schema`` (``CREATE TABLE IF NOT
EXISTS`` + ``CREATE EXTENSION IF NOT EXISTS vector``), mirroring
``PGVectorStore.create_schema`` rather than going through app-DB Alembic.
Constructing a store runs no DDL and opens no connection; the write methods
re-check the schema once per instance as a safety net for a process that never
ran the boot hook. That DB may be a separate cluster (e.g. Neon) from the app DB
where ``sources`` lives, so ``source_id`` is a plain indexed UUID column with no
cross-DB FK and all ids are generated in Python.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, Dict, List, Optional, Tuple

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from docsgpt.core.settings import settings
from docsgpt.graphrag.schema import (
    ASSERTIONS_DDL,
    SOURCE_LINKED_TABLES,
    link_sources_statement,
    source_lock_key,
    sources_linked_query,
)
from docsgpt.storage.db.base_repository import like_escape
from docsgpt.vectorstore import pgconn

DEFAULT_NAME_EMBEDDING_DIM = 768

# Bound here (same objects, not copies) from the shared pool module, which both
# stores already import. Reaching through ``pgvector`` instead would drag the
# embeddings stack in at import time; ``pgconn`` imports nothing heavier than
# ``logging`` and ``threading``. 0 disables pooling.
DEFAULT_POOL_MAX_SIZE = pgconn.DEFAULT_POOL_MAX_SIZE
_resolve_pool_max_size = pgconn.resolve_pool_max_size

MAX_SUBGRAPH_NODES = 500
MAX_SUBGRAPH_EDGES = 2000

GRAPH_OVERVIEW_DEFAULT_LIMIT = 100
GRAPH_OVERVIEW_MAX_LIMIT = 250

GRAPH_NODE_LIST_DEFAULT_LIMIT = 25
GRAPH_NODE_LIST_MAX_LIMIT = 100
# Highest 1-based page the node-list route accepts. Keeps ``OFFSET`` (at most
# ~1e8 rows at the max page size) far inside Postgres' bigint range, so a huge
# ``page`` query arg yields an empty page with the real total, not an error.
GRAPH_NODE_LIST_MAX_PAGE = 1_000_000

MAX_NODE_RELATIONSHIPS = 300
# Chunks cited behind each relationship in a node's detail (the panel's evidence).
EDGE_CITATIONS = 3

# A node's derived description joins its most supported distinct descriptions,
# at most this many, so a hub named in every chunk stays readable.
MAX_NODE_DESCRIPTIONS = 10

# Most nodes (and, separately, edges) re-embedded in one embedding call when a
# build refreshes the vectors its derived text left behind.
REFRESH_EMBEDDINGS_BATCH = 256

# The unique key nodes merge on (D34): the name's merge key and the type's.
NODE_KEY_INDEX = "graph_nodes_source_name_type_idx"
# The key before D34, on the name alone; dropped once the new one exists.
_LEGACY_NODE_KEY = "graph_nodes_source_id_normalized_name_key"

PGVECTOR_SOURCE_COLUMN = "source_id"

# Every table holding a source's graph rows.
_GRAPH_TABLES = (
    "graph_assertions",
    "graph_node_chunks",
    "graph_edges",
    "graph_nodes",
    "graph_pending_chunk_remaps",
    "graph_ingest_progress",
)


def graph_type_key(type_value: Optional[str]) -> str:
    """Return the grouping key for a node type.

    ``"Person"``, ``"PERSON"`` and ``"per son"`` all fold to ``"person"``, so
    the extractor's inconsistent spellings land in one facet. Computed in
    Python on purpose, never in SQL: ``lower()`` and ``[:alnum:]`` follow the
    database's ``LC_CTYPE``, and on a ``C``-locale database (common on managed
    Postgres) they fold every Cyrillic or CJK type to ``""``. Must agree with
    the frontend, which filters and colours by this key with
    ``/[^\\p{L}\\p{N}]/gu`` and ``toLowerCase``.

    Args:
        type_value: The raw node type, possibly ``None`` or empty.

    Returns:
        str: The lower-cased type with non-alphanumerics removed; ``""`` for a
        missing type.
    """
    return "".join(ch for ch in (type_value or "").lower() if ch.isalnum())


def entity_embedding_key(normalized_name: str, type_value: Optional[str]) -> Tuple[str, str]:
    """The key an entity's seed vector is passed to ``apply_chunk`` under.

    Its node's merge key (D34): one name with two types is two nodes, each
    with its own vector.

    Args:
        normalized_name: The entity's name key.
        type_value: The entity's type as extracted.

    Returns:
        ``(normalized_name, graph_type_key(type_value))``.
    """
    return normalized_name, graph_type_key(type_value)


def entity_vector_and_seed(
    entity: Dict[str, Any], name_embeddings: Dict[Any, List[float]], seed_by_key: Dict[Any, str]
) -> Tuple[Optional[List[float]], Optional[str]]:
    """The vector ``apply_chunk`` gives an entity's node, and the text that vector was embedded from.

    The vector is the one under the entity's ``entity_embedding_key``, else under its name key. The text is that
    key's seed, which is the first entity's of that key, not necessarily this entity's own.

    Args:
        entity: An entity of the chunk.
        name_embeddings: The vectors by key (``_embed_names``).
        seed_by_key: The text each key's vector was embedded from (``_seed_texts_by_key``).

    Returns:
        ``(vector, seed text)``; ``(None, None)`` when no vector is given for the entity. A key without a recorded
        seed falls back to the entity's own.
    """
    from docsgpt.graphrag.extraction import _seed_text

    normalized_name = entity["normalized_name"]
    typed_key = entity_embedding_key(normalized_name, entity.get("type"))
    key = typed_key if typed_key in name_embeddings else normalized_name
    vector = name_embeddings.get(key)
    if vector is None:
        return None, None
    return vector, seed_by_key.get(key) or _seed_text(entity)


def chunk_labels(metadata: Any) -> Dict[str, Optional[str]]:
    """What the graph view names a chunk by: its document's title, where in it the chunk sits, its document id.

    The labels the retrievers give a citation (``retriever.labels``), so a
    chunk card, a relationship's citation and a chat citation read alike;
    the route may replace the title with the document's catalog title.

    Args:
        metadata: The chunk's metadata.

    Returns:
        ``{document_title, location, loc, doc_id}``; each is ``None`` when the
        chunk does not know it. ``loc`` holds the parts the English
        ``location`` is worded from (``retriever.labels.locator_of``), which
        the UI words in its language. A chunk with neither a title nor a file
        name gets no title (not the retrievers' English ``"Untitled"``), so the
        UI shows its own word.
    """
    from docsgpt.retriever.labels import display_title, document_id_of, file_label, location_text, locator_of

    metadata = metadata if isinstance(metadata, dict) else {}
    named = file_label(metadata) or any(
        isinstance(value, (str, int, float)) and not isinstance(value, bool) and str(value).strip()
        for value in (metadata.get("title"), metadata.get("post_title"))
    )
    locator = locator_of(metadata)
    return {
        "document_title": display_title(metadata) if named else None,
        "location": location_text(locator),
        "loc": locator,
        "doc_id": document_id_of(metadata),
    }


def _safe_identifier(name: str) -> str:
    """Return ``name`` if it is a bare SQL identifier, else raise.

    Guards the interpolated table/column names against injection; pgvector uses
    plain identifiers, so anything outside ``[A-Za-z_][A-Za-z0-9_]*`` is rejected.
    """
    if not isinstance(name, str) or not name.isidentifier():
        raise ValueError(f"Unsafe SQL identifier: {name!r}")
    return name


def _identifier(name: str) -> sql.Identifier:
    """``name`` as a quoted identifier, folded the way Postgres folds it unquoted.

    Composing identifiers through psycopg keeps every query a fixed statement
    with bound values: nothing is formatted into the SQL string. The fold
    matters because ``PGVectorStore`` writes these names unquoted, which
    Postgres lower-cases, while a quoted identifier keeps its case; folding
    first keeps both stores addressing the same table.
    """
    return sql.Identifier(_safe_identifier(name).lower())


def _pgvector_identifiers() -> tuple[str, str, str, str]:
    """Resolve ``(table, text_col, metadata_col, source_col)`` from ``PGVectorStore``.

    Reads the table and column defaults from ``PGVectorStore.__init__`` so the
    graph store queries the same names a customized deployment configured.
    """
    import inspect

    from docsgpt.vectorstore.pgvector import PGVectorStore

    params = inspect.signature(PGVectorStore.__init__).parameters
    table = params["table_name"].default
    text_col = params["text_column"].default
    metadata_col = params["metadata_column"].default
    return (
        _safe_identifier(table),
        _safe_identifier(text_col),
        _safe_identifier(metadata_col),
        _safe_identifier(PGVECTOR_SOURCE_COLUMN),
    )


def _pgvector_vector_column() -> str:
    """Resolve the embedding column name from the same ``PGVectorStore`` defaults."""
    import inspect

    from docsgpt.vectorstore.pgvector import PGVectorStore

    params = inspect.signature(PGVectorStore.__init__).parameters
    return _safe_identifier(params["vector_column"].default)


def _is_connection_lost(exc: BaseException) -> bool:
    """True when ``exc`` says the server connection went away, not that the SQL was bad.

    psycopg raises ``OperationalError`` ("the connection is lost") when the
    socket dies under a statement and ``InterfaceError`` when the connection
    object is already closed. Everything else — a bad statement, a constraint
    violation — is a real failure that a retry would only repeat.
    """
    return isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError))


def _lock_source(cursor, source_id: str) -> None:
    """Serialize graph writes for one source until this transaction ends.

    Writes within one build are already serial, but two builds of the same
    source can overlap: a rebuild dispatched while the last one is still
    running gets a new idempotency key, so its lease does not stop it. Without
    this, both could pass a chunk's "done" check before either commits and
    apply it twice. A transaction-scoped advisory lock keyed by the source
    makes them take turns chunk by chunk; the lock is released on commit or
    rollback, and a hash collision only makes two sources take turns. The
    source's delete takes it too (``SourcesRepository.delete``).
    """
    cursor.execute(
        "SELECT pg_advisory_xact_lock(hashtext(%s));", (source_lock_key(source_id),)
    )


def _add_missing_columns(cursor, table: str, columns: Dict[str, str]) -> None:
    """Add the columns ``table`` lacks; an existing one costs no lock.

    ``ADD COLUMN IF NOT EXISTS`` takes the table's exclusive lock even when the
    column is there, and the schema check runs on a store's first write: it
    would queue behind a build's open transaction on the table while holding
    the lock on another table that build is about to write — a deadlock.
    """
    cursor.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = %s;",
        (table,),
    )
    present = {row[0] for row in cursor.fetchall()}
    for name, column_type in columns.items():
        if name not in present:
            cursor.execute(
                sql.SQL("ALTER TABLE {} ADD COLUMN IF NOT EXISTS {} " + column_type + ";").format(
                    sql.Identifier(table), sql.Identifier(name)
                )
            )


def _safe_rollback(conn) -> None:
    """Roll back, tolerating a connection too broken to roll back."""
    try:
        conn.rollback()
    except Exception as exc:
        logging.debug("Rollback on a broken connection failed: %s", exc)


class GraphStore:
    """Stores and queries a per-source knowledge graph in the pgvector DB."""

    def __init__(self, connection_string: Optional[str] = None):
        self._connection_string = connection_string or settings.PGVECTOR_CONNECTION_STRING

        if not self._connection_string and settings.POSTGRES_URI:
            from docsgpt.core.db_uri import normalize_pgvector_connection_string

            self._connection_string = normalize_pgvector_connection_string(
                settings.POSTGRES_URI
            )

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
        self._pool_max_size = _resolve_pool_max_size()
        # No DDL here: the graph tables are created at boot alongside the
        # pgvector table, and every write re-checks once (see _ensure_tables_once).
        self._tables_ensured = False

    def _get_connection(self):
        """Get or create this store's connection, pooled unless pooling is off.

        Shares :mod:`docsgpt.vectorstore.pgconn`'s per-DSN pool with
        ``PGVectorStore``, so a retrieval that touches both pays one checkout
        each instead of two fresh connect handshakes.
        """
        if self._connection is not None and self._connection.closed:
            # Hand the dead connection back before replacing it; an unreturned
            # checkout is a pool slot lost for the life of the process.
            self.close()
        if self._connection is None:
            if self._pool_max_size > 0:
                self._connection = pgconn.pool_for(
                    self._connection_string, self._pool_max_size
                ).getconn()
                self._pooled = True
                # No _register_pgvector_types here: the pool's ``configure``
                # hook already ran it on this physical connection, and repeating
                # it would cost a catalog lookup on every checkout. The DDL path
                # (_ensure_tables) still re-registers after CREATE EXTENSION.
            else:
                self._connection = self._psycopg.connect(self._connection_string)
                self._register_pgvector_types(self._connection)
                self._pooled = False
        return self._connection

    def _write_with_reconnect(self, operation):
        """Run ``operation(conn)``, once more on a fresh connection if it was dead.

        A graph build holds one checked-out connection for the length of the
        whole extraction and spends minutes per chunk waiting on the model, so
        the connection idles long enough for the server (or a pooler) to drop
        it. The pool only validates a connection when it is handed out, and
        this one was handed out at the start of the build, so the next write
        raises and its chunk is lost from the graph. Every statement here is an
        idempotent upsert, so replaying one on a new connection cannot
        double-write.

        Args:
            operation: Callable taking the connection and doing one write.

        Returns:
            Whatever ``operation`` returns.

        Raises:
            Exception: Anything ``operation`` raises that is not connection
                loss, and anything the single retry raises.
        """
        try:
            return operation(self._get_connection())
        except Exception as exc:
            if not _is_connection_lost(exc):
                raise
            logging.warning(
                "Graph write lost its connection (%s); reconnecting and retrying once.",
                exc,
            )
            self.close()
        # Second and final attempt, on a connection freshly checked out by
        # ``_get_connection``. A failure here belongs to the caller.
        return operation(self._get_connection())

    def _register_pgvector_types(self, conn) -> None:
        """Register pgvector's adapters, tolerating a not-yet-created extension.

        ``register_vector`` looks the ``vector`` type up in the catalog and
        raises when it is absent — which is exactly the state of a brand-new
        database, before ``CREATE EXTENSION`` has run. Swallow that so the
        schema bootstrap can proceed; it re-registers once the type exists.
        """
        try:
            self._register_vector(conn)
        except Exception as e:
            logging.debug("pgvector types not registered yet: %s", e)

    def _embedding_dim(self) -> int:
        """Dimension of the configured embeddings model, matching ``PGVectorStore``.

        Falls back to ``DEFAULT_NAME_EMBEDDING_DIM`` so the graph table and the
        pgvector ``documents`` table always agree on the configured model. A
        model outside the registry reports ``None`` rather than no attribute,
        so the fallback cannot be left to ``getattr``.
        """
        from docsgpt.vectorstore.base import get_embeddings

        embedding = get_embeddings()
        return getattr(embedding, "dimension", None) or DEFAULT_NAME_EMBEDDING_DIM

    @staticmethod
    def create_schema(
        conn, *, dimension: int = DEFAULT_NAME_EMBEDDING_DIM, link_sources: bool = False
    ) -> None:
        """Create the graph tables and indexes on ``conn`` without committing.

        Shared by the boot hook (``ensure_vector_schema``) and the store's own
        write-path safety net; the caller owns the transaction. Nodes merge on
        name and type (``_migrate_node_key`` moves a graph built on the name
        alone), and each chunk's contributions are kept as assertions
        (``docsgpt/graphrag/schema.py``).

        Args:
            conn: Open psycopg connection to the pgvector database.
            dimension: Width of the node name-embedding vectors.
            link_sources: The database is the app's, holding ``sources``: every
                graph table gets its cascading source FK, its orphan rows
                deleted first. Never set for a graph in another cluster.
        """
        cursor = conn.cursor()
        try:
            cursor.execute("CREATE EXTENSION IF NOT EXISTS vector;")

            cursor.execute(
                f"""
                CREATE TABLE IF NOT EXISTS graph_nodes (
                    id UUID PRIMARY KEY,
                    source_id UUID NOT NULL,
                    name TEXT,
                    normalized_name TEXT,
                    type TEXT,
                    description TEXT,
                    degree INT DEFAULT 0,
                    doc_freq INT DEFAULT 0,
                    name_embedding vector({dimension}),
                    type_key TEXT NOT NULL DEFAULT ''
                );
                """
            )

            cursor.execute(
                f"""
                CREATE TABLE IF NOT EXISTS graph_edges (
                    id UUID PRIMARY KEY,
                    source_id UUID NOT NULL,
                    src_node_id UUID,
                    dst_node_id UUID,
                    type TEXT,
                    description TEXT,
                    weight REAL DEFAULT 1.0,
                    source_chunk_ids JSONB,
                    fact_embedding vector({dimension})
                );
                """
            )
            # ``CREATE TABLE IF NOT EXISTS`` is a no-op on a database that
            # already has the table, so a column added after the fact needs its
            # own statement or every existing deployment silently lacks it.
            _add_missing_columns(cursor, "graph_edges", {"fact_embedding": f"vector({dimension})"})

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS graph_node_chunks (
                    source_id UUID NOT NULL,
                    node_id UUID NOT NULL,
                    chunk_id TEXT NOT NULL,
                    PRIMARY KEY (source_id, node_id, chunk_id)
                );
                """
            )

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS graph_ingest_progress (
                    source_id UUID NOT NULL,
                    chunk_id TEXT NOT NULL,
                    status TEXT,
                    PRIMARY KEY (source_id, chunk_id)
                );
                """
            )
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS graph_pending_chunk_remaps (
                    source_id UUID NOT NULL,
                    old_chunk_id TEXT NOT NULL,
                    new_chunk_id TEXT NOT NULL,
                    PRIMARY KEY (source_id, old_chunk_id)
                );
                """
            )
            # What a ``done`` chunk was extracted from and with: a sync re-embeds
            # every chunk under a new id and carries the graph over by content
            # (``sync_graph_to_chunks``). Rows written before these existed
            # stay NULL, and such a graph is rebuilt once on its next sync.
            # ``deleted_at``: when a chunk became a ``deleted`` tombstone, so the
            # orphan sweep can prune old ones (``prune_tombstones``).
            _add_missing_columns(
                cursor,
                "graph_ingest_progress",
                {"content_hash": "TEXT", "extraction_key": "TEXT", "deleted_at": "TIMESTAMPTZ"},
            )

            GraphStore._migrate_node_key(cursor)
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS graph_nodes_source_id_idx "
                "ON graph_nodes (source_id);"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS graph_edges_source_id_idx "
                "ON graph_edges (source_id);"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS graph_edges_src_node_id_idx "
                "ON graph_edges (src_node_id);"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS graph_edges_dst_node_id_idx "
                "ON graph_edges (dst_node_id);"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS graph_node_chunks_node_id_idx "
                "ON graph_node_chunks (node_id);"
            )
            for statement in ASSERTIONS_DDL:
                cursor.execute(statement)
            if link_sources:
                for table in SOURCE_LINKED_TABLES:
                    cursor.execute(link_sources_statement(table))
            # No vector index here, deliberately: this runs at table-creation
            # time, so an IVFFlat index would be built on an EMPTY table and get
            # random centroids. Combined with the ``WHERE source_id = ...``
            # post-filter in search_nodes_by_embedding that silently returns
            # zero nodes, and graph_rag does not fall back when the source has
            # nodes. Add an index deliberately once a graph is large enough.
        finally:
            cursor.close()

    @staticmethod
    def _migrate_node_key(cursor) -> None:
        """Move ``graph_nodes`` to the name + type merge key (D34), once.

        A graph built before it has one node per name. Each node's
        ``type_key`` is its type folded in Python (``graph_type_key``, never
        SQL, which depends on the database locale), so the existing nodes keep
        their identity under the new key and stay unique. The old name-only
        key is dropped after the new one exists. Each step looks before it
        locks, so a database already moved costs a few catalog reads.

        The backfill is one pass over the table however many types it holds
        (they are free-form model output): each distinct type's key is folded
        here and the whole map goes in as one parameter, which every row looks
        its type up in. It runs at boot, under the table's exclusive lock, and
        only while the column still takes NULL: a moved table is not scanned.
        """
        _add_missing_columns(cursor, "graph_nodes", {"type_key": "TEXT"})
        cursor.execute(
            "SELECT is_nullable FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'graph_nodes' AND column_name = 'type_key';"
        )
        row = cursor.fetchone()
        if row is not None and row[0] == "YES":
            cursor.execute("SELECT DISTINCT type FROM graph_nodes WHERE type_key IS NULL;")
            # NULL and "" both fold to "", so a NULL type looks itself up as "".
            keys = {raw_type or "": graph_type_key(raw_type) for (raw_type,) in cursor.fetchall() or []}
            if keys:
                cursor.execute(
                    "UPDATE graph_nodes SET type_key = COALESCE(%s::jsonb ->> COALESCE(type, ''), '') "
                    "WHERE type_key IS NULL;",
                    (Jsonb(keys),),
                )
            cursor.execute("ALTER TABLE graph_nodes ALTER COLUMN type_key SET DEFAULT '';")
            cursor.execute("ALTER TABLE graph_nodes ALTER COLUMN type_key SET NOT NULL;")
        cursor.execute(
            sql.SQL(
                "CREATE UNIQUE INDEX IF NOT EXISTS {} ON graph_nodes (source_id, normalized_name, type_key);"
            ).format(sql.Identifier(NODE_KEY_INDEX))
        )
        cursor.execute(
            "SELECT 1 FROM pg_constraint WHERE conname = %s AND conrelid = to_regclass('graph_nodes');",
            (_LEGACY_NODE_KEY,),
        )
        if cursor.fetchone() is not None:
            cursor.execute(
                sql.SQL("ALTER TABLE graph_nodes DROP CONSTRAINT IF EXISTS {};").format(
                    sql.Identifier(_LEGACY_NODE_KEY)
                )
            )

    def shares_app_database(self) -> bool:
        """Whether the graph lives in the app database, beside ``sources``.

        Compared as connection strings, as ``PGVectorStore.shares_catalog_transaction``
        does: two spellings of one database read as two, which only costs the
        source FK (the orphan sweep then keeps the graph clean).
        """
        from docsgpt.core.db_uri import normalize_pgvector_connection_string

        app = normalize_pgvector_connection_string(settings.POSTGRES_URI) if settings.POSTGRES_URI else None
        return bool(app) and app == self._connection_string

    def sources_linked(self) -> bool:
        """Whether every graph table carries its cascading source FK.

        Then a source delete takes its graph with it and the orphan sweep has
        nothing to find. ``False`` when the check itself fails.
        """
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(sources_linked_query())
            row = cursor.fetchone()
            return bool(row and row[0])
        except Exception as e:
            logging.error(f"Error checking the graph's source keys: {e}")
            return False
        finally:
            cursor.close()
            conn.rollback()

    def _ensure_tables(self):
        """Create the graph schema under an advisory lock, then commit."""
        # Same key as the pgvector store and the boot hook: one lock guards all
        # DDL in this database, so concurrent workers never race each other.
        from docsgpt.vectorstore.pgvector import SCHEMA_LOCK_KEY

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
                conn, dimension=self._embedding_dim(), link_sources=self.shares_app_database()
            )
            conn.commit()
            # The extension may have just been created; pick up its adapters.
            self._register_pgvector_types(conn)
        except Exception as e:
            conn.rollback()
            logging.error(f"Error creating graph tables: {e}")
            raise

    def _ensure_tables_once(self) -> None:
        """Create the graph schema on this instance's first write, at most once.

        Readers never create tables — boot owns the schema. This is the safety
        net for a process that never ran the boot hook (scripts, tests, the
        first extraction on a brand-new deployment).
        """
        if getattr(self, "_tables_ensured", False):
            return
        self._ensure_tables()
        self._tables_ensured = True

    def _upsert_node(
        self,
        cursor,
        source_id: str,
        name: str,
        normalized_name: str,
        type: Optional[str] = None,
        description: Optional[str] = None,
        name_embedding: Optional[List[float]] = None,
    ) -> str:
        """Upsert a node on an open cursor (no commit). Returns the node id.

        Nodes merge on the name's key and the type's (``graph_type_key``,
        D34): one name with two types is two nodes. On conflict the
        description is concatenated (de-duped), the type's spelling is
        refreshed if previously empty, and the embedding is refreshed when
        provided. A node whose contributions all have assertions then has its
        text derived from them (``_derive_from_assertions``). ``doc_freq`` is
        not touched here: it is the node's linked chunk count, recounted where
        links change (``_recount_doc_freq``).

        A typed upsert takes over the source's untyped node of that name (one
        a relationship named before any chunk extracted it, D34) when no node
        of its type exists yet, so the edges already on it stay with the
        entity. Only an untyped node is taken over, and only by the first type:
        two typed entities of one name stay two nodes.
        """
        type_key = graph_type_key(type)
        if type_key:
            cursor.execute(
                """
                UPDATE graph_nodes SET type = %(type)s, type_key = %(key)s
                WHERE source_id = %(source)s AND normalized_name = %(name)s AND type_key = ''
                  AND NOT EXISTS (
                      SELECT 1 FROM graph_nodes t
                      WHERE t.source_id = %(source)s AND t.normalized_name = %(name)s AND t.type_key = %(key)s
                  );
                """,
                {"type": type, "key": type_key, "source": source_id, "name": normalized_name},
            )
        node_id = str(uuid.uuid4())
        cursor.execute(
            """
            INSERT INTO graph_nodes
                (id, source_id, name, normalized_name, type, description,
                 doc_freq, name_embedding, type_key)
            VALUES (%s, %s, %s, %s, %s, %s, 0, %s, %s)
            ON CONFLICT (source_id, normalized_name, type_key) DO UPDATE SET
                description = CASE
                    WHEN EXCLUDED.description IS NULL
                         OR EXCLUDED.description = '' THEN graph_nodes.description
                    WHEN graph_nodes.description IS NULL
                         OR graph_nodes.description = '' THEN EXCLUDED.description
                    WHEN position(EXCLUDED.description IN graph_nodes.description) > 0
                        THEN graph_nodes.description
                    ELSE graph_nodes.description || ' ' || EXCLUDED.description
                END,
                type = CASE
                    WHEN graph_nodes.type IS NULL
                         OR graph_nodes.type = '' THEN EXCLUDED.type
                    ELSE graph_nodes.type
                END,
                name = COALESCE(graph_nodes.name, EXCLUDED.name),
                name_embedding = COALESCE(
                    EXCLUDED.name_embedding, graph_nodes.name_embedding
                )
            RETURNING id;
            """,
            (
                node_id,
                source_id,
                name,
                normalized_name,
                type,
                description,
                name_embedding,
                type_key,
            ),
        )
        return str(cursor.fetchone()[0])

    def upsert_node(
        self,
        source_id: str,
        name: str,
        normalized_name: str,
        type: Optional[str] = None,
        description: Optional[str] = None,
        name_embedding: Optional[List[float]] = None,
    ) -> str:
        """Insert a node or merge into the existing one for its source, name key and type key.

        On conflict the description is concatenated (de-duped), the type is
        refreshed if previously empty, and the embedding is refreshed when
        provided. Returns the node id either way. ``doc_freq`` follows the
        node's chunk links (``link_node_chunk``), not its upserts.
        """
        self._ensure_tables_once()
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            returned_id = self._upsert_node(
                cursor, source_id, name, normalized_name, type, description,
                name_embedding,
            )
            conn.commit()
            return returned_id
        except Exception as e:
            conn.rollback()
            logging.error(f"Error upserting node: {e}")
            raise
        finally:
            cursor.close()

    def _add_edge(
        self,
        cursor,
        source_id: str,
        src_node_id: str,
        dst_node_id: str,
        type: Optional[str] = None,
        description: Optional[str] = None,
        weight: float = 1.0,
        source_chunk_ids: Optional[List[str]] = None,
        fact_embedding: Optional[List[float]] = None,
    ) -> tuple[Optional[str], bool]:
        """Write an edge on an open cursor (no commit, no degree bump).

        Returns ``(edge_id, created)``. Two shapes of noise are rejected here
        rather than at read time, because once written neither is visible:

        * A self-loop feeds a node's PageRank mass straight back to itself. It
          is dropped, reported as ``(None, False)``.
        * A pair already related by the same type is *merged* rather than
          inserted again. ``graph_edges`` carries no uniqueness constraint, so
          re-extracting one relationship across many chunks otherwise writes a
          row per chunk — a fifth of a real corpus's edges — inflating that
          pair's traversal weight and spending the bounded subgraph fetch on
          duplicates. The surviving row keeps the strongest weight seen and
          every contributing chunk id.

        Callers that batch many edges run ``set_node_degrees`` once afterwards
        instead of bumping degree per edge.
        """
        if str(src_node_id) == str(dst_node_id):
            return None, False

        cursor.execute(
            """
            SELECT id
            FROM graph_edges
            WHERE source_id = %s AND src_node_id = %s AND dst_node_id = %s
              AND type IS NOT DISTINCT FROM %s
            LIMIT 1;
            """,
            (source_id, src_node_id, dst_node_id, type),
        )
        existing = cursor.fetchone()
        if existing:
            edge_id = existing[0]
            # The chunk ids are merged in SQL, against the row's own current
            # value, rather than read here and written back: a read-modify-write
            # would drop whatever a concurrent writer appended in between.
            cursor.execute(
                """
                UPDATE graph_edges
                SET weight = GREATEST(COALESCE(weight, 0), %s),
                    description = COALESCE(description, %s),
                    -- Backfills the fact embedding for an edge first written
                    -- before fact embeddings were switched on.
                    fact_embedding = COALESCE(fact_embedding, %s::vector),
                    source_chunk_ids = COALESCE(source_chunk_ids, '[]'::jsonb) || (
                        SELECT COALESCE(jsonb_agg(candidate), '[]'::jsonb)
                        FROM jsonb_array_elements(%s::jsonb) AS candidate
                        WHERE NOT COALESCE(source_chunk_ids, '[]'::jsonb)
                              @> jsonb_build_array(candidate)
                    )
                WHERE id = %s;
                """,
                (
                    weight,
                    description,
                    fact_embedding,
                    Jsonb(list(source_chunk_ids or [])),
                    edge_id,
                ),
            )
            return str(edge_id), False

        edge_id = str(uuid.uuid4())
        cursor.execute(
            """
            INSERT INTO graph_edges
                (id, source_id, src_node_id, dst_node_id, type, description,
                 weight, source_chunk_ids, fact_embedding)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s);
            """,
            (
                edge_id,
                source_id,
                src_node_id,
                dst_node_id,
                type,
                description,
                weight,
                Jsonb(source_chunk_ids or []),
                fact_embedding,
            ),
        )
        return edge_id, True

    def add_edge(
        self,
        source_id: str,
        src_node_id: str,
        dst_node_id: str,
        type: Optional[str] = None,
        description: Optional[str] = None,
        weight: float = 1.0,
        source_chunk_ids: Optional[List[str]] = None,
        fact_embedding: Optional[List[float]] = None,
    ) -> Optional[str]:
        """Write an edge and bump the degree of both endpoints. Returns its id.

        Returns ``None`` for a self-loop, which is not written. A repeat of an
        existing pair merges into that row and returns its id, leaving degree
        alone — the endpoints gained no new neighbour.
        """
        self._ensure_tables_once()
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            edge_id, created = self._add_edge(
                cursor, source_id, src_node_id, dst_node_id, type, description,
                weight, source_chunk_ids, fact_embedding,
            )
            if created:
                cursor.execute(
                    "UPDATE graph_nodes SET degree = degree + 1 "
                    "WHERE source_id = %s AND id IN (%s, %s);",
                    (source_id, src_node_id, dst_node_id),
                )
            conn.commit()
            return edge_id
        except Exception as e:
            conn.rollback()
            logging.error(f"Error adding edge: {e}")
            raise
        finally:
            cursor.close()

    def _link_node_chunk(self, cursor, source_id: str, node_id: str, chunk_id: str):
        """Link a node to a chunk on an open cursor (no commit)."""
        cursor.execute(
            """
            INSERT INTO graph_node_chunks (source_id, node_id, chunk_id)
            VALUES (%s, %s, %s)
            ON CONFLICT (source_id, node_id, chunk_id) DO NOTHING;
            """,
            (source_id, node_id, str(chunk_id)),
        )

    @staticmethod
    def _insert_assertion(
        cursor,
        source_id: str,
        stamp: Dict[str, Any],
        *,
        node_id: Optional[str] = None,
        edge_id: Optional[str] = None,
        name: Optional[str] = None,
        type: Optional[str] = None,
        description: Optional[str] = None,
        evidence: Optional[str] = None,
        weight: Optional[float] = None,
    ) -> None:
        """Record one contribution of a chunk to a node or an edge, on an open cursor (no commit).

        Args:
            cursor: Open cursor; the caller owns the transaction.
            source_id: The source.
            stamp: What every assertion of the chunk shares: ``chunk_id``,
                ``doc_id`` and the provenance keys ``model``, ``provider``,
                ``prompt_version``, ``run_id`` (any may be missing).
            node_id: The node an entity contributed to; or
            edge_id: the edge a relationship contributed to.
            name: The entity's name as the chunk wrote it (an alias when it
                is not the node's name).
            type: The entity's type or the relationship's.
            description: What the chunk said about it.
            evidence: The quote from the chunk that says it, when the
                extraction gave one that is in the chunk.
            weight: The relationship's strength.
        """
        cursor.execute(
            """
            INSERT INTO graph_assertions
                (id, source_id, chunk_id, doc_id, node_id, edge_id, name, type, description, evidence, weight,
                 model, provider, prompt_version, run_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
            """,
            (
                str(uuid.uuid4()), source_id, stamp["chunk_id"], stamp.get("doc_id"), node_id, edge_id,
                name, type, description, evidence, weight,
                stamp.get("model"), stamp.get("provider"), stamp.get("prompt_version"), stamp.get("run_id"),
            ),
        )

    @staticmethod
    def _derive_from_assertions(
        cursor, source_id: str, node_ids: List[str], edge_ids: List[str]
    ) -> tuple[List[str], List[str]]:
        """Re-derive nodes' and edges' text from their surviving assertions, on an open cursor (no commit).

        Only a node or edge whose every chunk has an assertion for it is
        derived; one still backed by a chunk extracted before assertions
        existed keeps its text as it is (D40). Deterministic (D32):

        * a node's name and type are its most asserted spellings, and its
          description joins its distinct descriptions, most asserted first
          (at most ``MAX_NODE_DESCRIPTIONS``);
        * an edge's description is its most asserted one, its weight the
          strongest asserted, and its chunk list the chunks asserting it.

        Ties go to the earliest asserted, then the text. ``doc_freq`` is
        recounted from chunk links by the caller.

        Args:
            cursor: Open cursor; the caller owns the transaction.
            source_id: The source.
            node_ids: Nodes to derive.
            edge_ids: Edges to derive.

        Returns:
            ``(node_ids, edge_ids)`` whose embedded text changed: a node's
            name, type or description, an edge's description.
        """
        nodes = sorted({str(node_id) for node_id in node_ids if node_id})
        edges = sorted({str(edge_id) for edge_id in edge_ids if edge_id})
        changed_nodes: List[str] = []
        changed_edges: List[str] = []
        if nodes:
            cursor.execute(
                """
                WITH support AS (
                    SELECT node_id, chunk_id, name, type, description, created_at
                    FROM graph_assertions
                    WHERE source_id = %(source)s AND node_id = ANY(%(ids)s::uuid[])
                ),
                evidenced AS (
                    SELECT n.id, n.name, n.type, n.description FROM graph_nodes n
                    WHERE n.source_id = %(source)s AND n.id = ANY(%(ids)s::uuid[])
                      AND EXISTS (SELECT 1 FROM support s WHERE s.node_id = n.id)
                      AND NOT EXISTS (
                          SELECT 1 FROM graph_node_chunks c
                          WHERE c.source_id = n.source_id AND c.node_id = n.id
                            AND NOT EXISTS (
                                SELECT 1 FROM support s WHERE s.node_id = n.id AND s.chunk_id = c.chunk_id
                            )
                      )
                ),
                names AS (
                    SELECT DISTINCT ON (node_id) node_id, name FROM (
                        SELECT node_id, name, count(*) AS hits, min(created_at) AS first_at
                        FROM support WHERE COALESCE(name, '') <> '' GROUP BY node_id, name
                    ) ranked ORDER BY node_id, hits DESC, first_at, name
                ),
                types AS (
                    SELECT DISTINCT ON (node_id) node_id, type FROM (
                        SELECT node_id, type, count(*) AS hits, min(created_at) AS first_at
                        FROM support WHERE COALESCE(type, '') <> '' GROUP BY node_id, type
                    ) ranked ORDER BY node_id, hits DESC, first_at, type
                ),
                descriptions AS (
                    SELECT node_id, string_agg(description, ' ' ORDER BY hits DESC, first_at, description)
                           AS description
                    FROM (
                        SELECT node_id, description, hits, first_at,
                               row_number() OVER (
                                   PARTITION BY node_id ORDER BY hits DESC, first_at, description
                               ) AS place
                        FROM (
                            SELECT node_id, description, count(*) AS hits, min(created_at) AS first_at
                            FROM support WHERE COALESCE(description, '') <> '' GROUP BY node_id, description
                        ) counted
                    ) ranked
                    WHERE place <= %(cap)s
                    GROUP BY node_id
                ),
                derived AS (
                    SELECT e.id, COALESCE(names.name, e.name) AS name, COALESCE(types.type, e.type) AS type,
                           descriptions.description, e.name AS old_name, e.type AS old_type,
                           e.description AS old_description
                    FROM evidenced e
                    LEFT JOIN names ON names.node_id = e.id
                    LEFT JOIN types ON types.node_id = e.id
                    LEFT JOIN descriptions ON descriptions.node_id = e.id
                )
                UPDATE graph_nodes n
                SET name = d.name, type = d.type, description = d.description
                FROM derived d
                WHERE n.id = d.id
                  AND (d.name IS DISTINCT FROM d.old_name OR d.type IS DISTINCT FROM d.old_type
                       OR d.description IS DISTINCT FROM d.old_description)
                RETURNING n.id;
                """,
                {"source": source_id, "ids": nodes, "cap": MAX_NODE_DESCRIPTIONS},
            )
            changed_nodes = [str(row[0]) for row in cursor.fetchall()]
        if edges:
            cursor.execute(
                """
                WITH support AS (
                    SELECT edge_id, chunk_id, description, weight, created_at
                    FROM graph_assertions
                    WHERE source_id = %(source)s AND edge_id = ANY(%(ids)s::uuid[])
                ),
                evidenced AS (
                    SELECT e.id, e.description, e.weight, e.source_chunk_ids FROM graph_edges e
                    WHERE e.source_id = %(source)s AND e.id = ANY(%(ids)s::uuid[])
                      AND EXISTS (SELECT 1 FROM support s WHERE s.edge_id = e.id)
                      AND NOT EXISTS (
                          SELECT 1 FROM jsonb_array_elements_text(
                              CASE WHEN jsonb_typeof(e.source_chunk_ids) = 'array'
                                   THEN e.source_chunk_ids ELSE '[]'::jsonb END
                          ) AS c(chunk_id)
                          WHERE NOT EXISTS (
                              SELECT 1 FROM support s WHERE s.edge_id = e.id AND s.chunk_id = c.chunk_id
                          )
                      )
                ),
                best AS (
                    SELECT DISTINCT ON (edge_id) edge_id, description FROM (
                        SELECT edge_id, description, count(*) AS hits, min(created_at) AS first_at
                        FROM support WHERE COALESCE(description, '') <> '' GROUP BY edge_id, description
                    ) ranked ORDER BY edge_id, hits DESC, first_at, description
                ),
                chunks AS (
                    SELECT edge_id, max(weight) AS weight,
                           jsonb_agg(chunk_id ORDER BY first_at, chunk_id) AS chunk_ids
                    FROM (
                        SELECT edge_id, chunk_id, max(weight) AS weight, min(created_at) AS first_at
                        FROM support GROUP BY edge_id, chunk_id
                    ) per_chunk
                    GROUP BY edge_id
                ),
                derived AS (
                    SELECT v.id, best.description, COALESCE(chunks.weight, v.weight) AS weight, chunks.chunk_ids,
                           v.description AS old_description, v.weight AS old_weight,
                           v.source_chunk_ids AS old_chunk_ids
                    FROM evidenced v
                    LEFT JOIN best ON best.edge_id = v.id
                    JOIN chunks ON chunks.edge_id = v.id
                )
                UPDATE graph_edges e
                SET description = d.description, weight = d.weight, source_chunk_ids = d.chunk_ids
                FROM derived d
                WHERE e.id = d.id
                  AND (d.description IS DISTINCT FROM d.old_description OR d.weight IS DISTINCT FROM d.old_weight
                       OR d.chunk_ids IS DISTINCT FROM d.old_chunk_ids)
                RETURNING e.id, d.description IS DISTINCT FROM d.old_description;
                """,
                {"source": source_id, "ids": edges},
            )
            changed_edges = [str(row[0]) for row in cursor.fetchall() if row[1]]
        return changed_nodes, changed_edges

    @staticmethod
    def _recount_doc_freq(cursor, source_id: str, node_ids: Optional[List[str]] = None) -> None:
        """Set ``doc_freq`` to each node's linked chunk count, on an open cursor (no commit).

        ``doc_freq`` is how many chunks name the entity: it feeds the
        retriever's IDF and the "mentions" count. Counting the links rather
        than bumping a counter keeps it true however often a node is upserted
        (as a relationship endpoint, twice in one chunk, in a replay).

        Args:
            cursor: Open cursor; the caller owns the transaction.
            source_id: The source.
            node_ids: The nodes to recount; ``None`` for every node of the source.
        """
        recount = """
            UPDATE graph_nodes n
            SET doc_freq = (
                SELECT count(*) FROM graph_node_chunks c
                WHERE c.source_id = n.source_id AND c.node_id = n.id
            )
            WHERE n.source_id = %s
        """
        if node_ids is None:
            cursor.execute(recount + ";", (source_id,))
            return
        ids = [str(node_id) for node_id in node_ids if node_id]
        if ids:
            cursor.execute(recount + " AND n.id = ANY(%s::uuid[]);", (source_id, ids))

    def recount_doc_freq(self, source_id: str) -> None:
        """Set every node's ``doc_freq`` of a source to its linked chunk count.

        Run at the end of each build, so a graph written while ``doc_freq``
        was a counter (it only grew) is corrected by its next build.
        """
        self._ensure_tables_once()
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            # Its row locks would otherwise meet a source delete's cascade in the other order.
            _lock_source(cursor, source_id)
            self._recount_doc_freq(cursor, source_id)
            conn.commit()
        except Exception as e:
            conn.rollback()
            logging.error(f"Error recounting doc_freq: {e}")
            raise
        finally:
            cursor.close()

    def link_node_chunk(self, source_id: str, node_id: str, chunk_id: str):
        """Link a node to a chunk and recount the node's ``doc_freq``."""
        self._ensure_tables_once()
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            self._link_node_chunk(cursor, source_id, node_id, chunk_id)
            self._recount_doc_freq(cursor, source_id, [node_id])
            conn.commit()
        except Exception as e:
            conn.rollback()
            logging.error(f"Error linking node chunk: {e}")
            raise
        finally:
            cursor.close()

    def apply_chunk(
        self,
        source_id: str,
        chunk_id: str,
        entities: List[Dict[str, Any]],
        relationships: List[Dict[str, Any]],
        name_embeddings: Dict[Any, List[float]],
        content_hash: Optional[str] = None,
        extraction_key: Optional[str] = None,
        doc_id: Optional[str] = None,
        provenance: Optional[Dict[str, Optional[str]]] = None,
        stale: Optional[Dict[str, set]] = None,
    ) -> tuple[int, int]:
        """Write one chunk's extracted entities and relationships in one transaction.

        ``entities`` are ``{name, normalized_name, type, description,
        evidence}`` dicts; each is upserted (merged on name and type) and
        linked to ``chunk_id``. ``relationships`` are ``{source, target, type,
        description, weight, evidence}`` dicts keyed by entity name; an
        endpoint is the chunk's entity of that name, else the source's node of
        that name, else upserted untyped edge-only (not linked to the chunk).

        Each entity and relationship is also written as an assertion
        (``graph_assertions``) carrying ``doc_id`` (the chunk's document, when
        it has one), its ``evidence`` quote and ``provenance`` (``model``,
        ``provider``, ``prompt_version``, ``run_id``). The nodes and edges it
        touched then have their text, weight and chunk list derived from their
        assertions (``_derive_from_assertions``).
        ``name_embeddings`` maps an entity's ``entity_embedding_key`` (name
        and type) to its embedding, and a ``normalized_name`` to the one a
        relationship endpoint of that name gets (an entity missing its typed
        key falls back to it). Degrees
        are not bumped here — the caller runs ``set_node_degrees`` once at the
        end. Reconnects and retries once if the connection died while the
        extraction was waiting on the model.

        The chunk's ``graph_ingest_progress`` row is written in this same
        transaction, so the checkpoint and the rows it describes commit
        together and a replay of an already-applied chunk returns ``(0, 0)``
        without touching the graph. So does a chunk ``delete_chunks`` has
        deleted (its tombstone), checked under the same source lock. The row
        records ``content_hash`` and ``extraction_key``, which a sync matches
        the re-embedded chunks against.

        A vector is embedded from the text of one chunk, while the node or
        edge ends up with text derived from every chunk: a node whose seed
        text is no longer the one its vector came from, and an edge whose
        description the derivation changed, are added to ``stale`` (``nodes``
        and ``edges`` sets) once the write commits, for the caller to
        re-embed once per build (``refresh_embeddings``).
        Returns ``(nodes_upserted, edges_added)``.
        """
        from docsgpt.graphrag.extraction import _seed_text, _seed_texts_by_key

        self._ensure_tables_once()
        seed_by_key = _seed_texts_by_key(entities)

        def _write(conn):
            cursor = conn.cursor()
            node_ids: Dict[str, str] = {}
            exact_ids: Dict[str, str] = {}
            # The text each node's vector was just embedded from (the last
            # upsert that carried one wins, as in ``_upsert_node``): the seed
            # of the key the vector came from, not the entity's own.
            embedded_text: Dict[str, str] = {}
            edges_added = 0
            try:
                # ``commit()`` can report connection loss *after* the server
                # committed, and the retry then replays this write: the
                # description would be merged twice and a second logical edge inserted
                # (graph_edges has no uniqueness constraint). The progress row
                # below is written in this transaction, so a replay sees it —
                # and so does an overlapping build, once the source lock makes
                # it wait for this one to commit.
                _lock_source(cursor, source_id)
                cursor.execute(
                    "SELECT status FROM graph_ingest_progress "
                    "WHERE source_id = %s AND chunk_id = %s;",
                    (source_id, str(chunk_id)),
                )
                applied = cursor.fetchone()
                # ``deleted`` is the tombstone ``delete_chunks`` leaves: a build
                # that listed the chunk before a page change deleted it must not
                # bring its entities and relationships back.
                if applied is not None and applied[0] in ("done", "deleted"):
                    conn.rollback()
                    return 0, 0

                stamp = {"chunk_id": str(chunk_id), "doc_id": doc_id, **(provenance or {})}
                asserted: set = set()
                linked: List[str] = []
                for entity in entities:
                    normalized_name = entity["normalized_name"]
                    vector, seed = entity_vector_and_seed(entity, name_embeddings, seed_by_key)
                    node_id = self._upsert_node(
                        cursor,
                        source_id,
                        entity["name"],
                        normalized_name,
                        entity.get("type"),
                        entity.get("description"),
                        vector,
                    )
                    if vector is not None:
                        embedded_text[node_id] = seed
                    # A relationship names its endpoint without a type: the
                    # chunk's first entity spelled that way is the one it
                    # means, else its first entity of that name's key.
                    exact_ids.setdefault(str(entity["name"]).strip(), node_id)
                    node_ids.setdefault(normalized_name, node_id)
                    linked.append(node_id)
                    self._link_node_chunk(cursor, source_id, node_id, chunk_id)
                    claim = (node_id, entity["name"], entity.get("type"), entity.get("description"))
                    if claim not in asserted:
                        asserted.add(claim)
                        self._insert_assertion(
                            cursor, source_id, stamp, node_id=node_id, name=entity["name"],
                            type=entity.get("type"), description=entity.get("description"),
                            evidence=entity.get("evidence"),
                        )

                edge_ids: List[str] = []
                for rel in relationships:
                    src_id = self._resolve_endpoint(
                        cursor, source_id, rel.get("source"), node_ids, name_embeddings, exact_ids
                    )
                    dst_id = self._resolve_endpoint(
                        cursor, source_id, rel.get("target"), node_ids, name_embeddings, exact_ids
                    )
                    if src_id is None or dst_id is None:
                        continue
                    # Only a missing weight defaults: 0 is a real one, and
                    # the ranker drops non-positive edges.
                    weight = 1.0 if rel.get("weight") is None else float(rel["weight"])
                    edge_id, created = self._add_edge(
                        cursor,
                        source_id,
                        src_id,
                        dst_id,
                        type=rel.get("type"),
                        description=rel.get("description"),
                        weight=weight,
                        source_chunk_ids=[chunk_id],
                        fact_embedding=rel.get("fact_embedding"),
                    )
                    if created:
                        edges_added += 1
                    claim = (edge_id, rel.get("type"), rel.get("description"), weight)
                    if edge_id is not None and claim not in asserted:
                        asserted.add(claim)
                        edge_ids.append(edge_id)
                        self._insert_assertion(
                            cursor, source_id, stamp, edge_id=edge_id, type=rel.get("type"),
                            description=rel.get("description"), evidence=rel.get("evidence"), weight=weight,
                        )

                _, changed_edges = self._derive_from_assertions(cursor, source_id, linked, edge_ids)
                stale_nodes: List[str] = []
                if embedded_text:
                    cursor.execute(
                        "SELECT id, name, type, description FROM graph_nodes "
                        "WHERE source_id = %s AND id = ANY(%s::uuid[]);",
                        (source_id, list(embedded_text)),
                    )
                    stale_nodes = [
                        str(row[0]) for row in cursor.fetchall()
                        if _seed_text({"name": row[1], "type": row[2], "description": row[3]})
                        != embedded_text[str(row[0])]
                    ]
                self._recount_doc_freq(cursor, source_id, linked)
                cursor.execute(
                    """
                    INSERT INTO graph_ingest_progress (source_id, chunk_id, status, content_hash, extraction_key)
                    VALUES (%s, %s, 'done', %s, %s)
                    ON CONFLICT (source_id, chunk_id)
                    DO UPDATE SET status = EXCLUDED.status, content_hash = EXCLUDED.content_hash,
                                  extraction_key = EXCLUDED.extraction_key;
                    """,
                    (source_id, str(chunk_id), content_hash, extraction_key),
                )
                conn.commit()
                if stale is not None:
                    stale.setdefault("nodes", set()).update(stale_nodes)
                    stale.setdefault("edges", set()).update(changed_edges)
                return len(entities), edges_added
            except Exception:
                _safe_rollback(conn)
                raise
            finally:
                cursor.close()

        return self._write_with_reconnect(_write)

    def _resolve_endpoint(
        self,
        cursor,
        source_id: str,
        name: Any,
        node_ids: Dict[str, str],
        name_embeddings: Dict[str, List[float]],
        exact_ids: Optional[Dict[str, str]] = None,
    ) -> Optional[str]:
        """Resolve a relationship endpoint to a node id.

        The chunk's own entity spelled exactly so first (one name can be two
        entities of different types, D34), then its entity of that name's
        key, then the source's node of that name (the most mentioned, when
        several types share it), else a new untyped node.

        Args:
            cursor: Open cursor; the caller owns the transaction.
            source_id: The source.
            name: The endpoint as the relationship names it.
            node_ids: The chunk's nodes by name key, filled with what is resolved here.
            name_embeddings: Name embeddings by name key, for a new node.
            exact_ids: The chunk's entities by their stripped spelling.

        Returns:
            The node id, or ``None`` for an empty name.
        """
        if name is None:
            return None
        clean = str(name).strip()
        if not clean:
            return None
        if exact_ids and clean in exact_ids:
            return exact_ids[clean]
        from docsgpt.graphrag.naming import normalize_entity_name

        normalized_name = normalize_entity_name(clean)
        if not normalized_name:
            return None
        if normalized_name in node_ids:
            return node_ids[normalized_name]
        cursor.execute(
            """
            SELECT id FROM graph_nodes
            WHERE source_id = %s AND normalized_name = %s
            ORDER BY doc_freq DESC, degree DESC, id
            LIMIT 1;
            """,
            (source_id, normalized_name),
        )
        existing = cursor.fetchone()
        if existing is not None:
            node_ids[normalized_name] = str(existing[0])
            return node_ids[normalized_name]
        node_id = self._upsert_node(
            cursor,
            source_id,
            clean,
            normalized_name,
            name_embedding=name_embeddings.get(normalized_name),
        )
        node_ids[normalized_name] = node_id
        return node_id

    def get_node_by_normalized(
        self, source_id: str, normalized_name: str, type: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """A source's node by its name key, and by its type when given.

        Without ``type`` the most mentioned node of that name is returned: one
        name can hold several nodes of different types (D34).
        """
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                SELECT id, name, normalized_name, type, description, degree, doc_freq
                FROM graph_nodes
                WHERE source_id = %s AND normalized_name = %s AND (%s::text IS NULL OR type_key = %s)
                ORDER BY doc_freq DESC, degree DESC, id
                LIMIT 1;
                """,
                (source_id, normalized_name, type, None if type is None else graph_type_key(type)),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            return {
                "id": str(row[0]),
                "name": row[1],
                "normalized_name": row[2],
                "type": row[3],
                "description": row[4],
                "degree": row[5],
                "doc_freq": row[6],
            }
        except Exception as e:
            logging.error(f"Error getting node by normalized name: {e}")
            return None
        finally:
            cursor.close()
            conn.rollback()

    def count_nodes(self, source_id: str, strict: bool = False) -> int:
        """Number of nodes for a source. Zero drives the ClassicRAG fallback.

        Args:
            source_id: Source whose nodes to count.
            strict: Re-raise a query failure instead of reporting ``0``.
                Retrieval wants the swallow — a broken count there just routes
                the source to ClassicRAG — but a caller reporting how big a
                graph is must not read a failed query as "the graph is empty".

        Returns:
            int: The node count, or ``0`` when a query failure is swallowed.

        Raises:
            Exception: The underlying query failure, when ``strict`` is set.
        """
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                "SELECT count(*) FROM graph_nodes WHERE source_id = %s;",
                (source_id,),
            )
            return int(cursor.fetchone()[0])
        except Exception as e:
            logging.error(f"Error counting nodes: {e}")
            if strict:
                raise
            return 0
        finally:
            cursor.close()
            conn.rollback()

    def count_unextracted_chunks(self, source_id: str) -> int:
        """How many of a source's chunks are not in its graph.

        A chunk counts until its checkpoint is ``done``: one past the
        source's extraction cap (``max_chunks``), one whose extraction failed,
        and one still waiting in a running build. The chunks are read from the
        co-located pgvector table, as :meth:`get_chunk_texts` reads them.

        Args:
            source_id: The source.

        Returns:
            int: The count; 0 when the read fails.
        """
        table, _text_col, _metadata_col, source_col = _pgvector_identifiers()
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                sql.SQL(
                    """
                    SELECT count(*) FROM {table} d
                    WHERE d.{source} = %s
                      AND NOT EXISTS (
                          SELECT 1 FROM graph_ingest_progress p
                          WHERE p.source_id = %s AND p.chunk_id = d.id::text AND p.status = 'done'
                      );
                    """
                ).format(table=_identifier(table), source=_identifier(source_col)),
                (source_id, source_id),
            )
            row = cursor.fetchone()
            return int(row[0]) if row else 0
        except Exception as e:
            logging.error(f"Error counting unextracted chunks: {e}")
            return 0
        finally:
            cursor.close()
            conn.rollback()

    def count_edges(self, source_id: str) -> int:
        """Number of edges for a source.

        Args:
            source_id: Source whose edges to count.

        Returns:
            int: The edge count, or ``0`` when the query fails.
        """
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                "SELECT count(*) FROM graph_edges WHERE source_id = %s;",
                (source_id,),
            )
            return int(cursor.fetchone()[0])
        except Exception as e:
            logging.error(f"Error counting edges: {e}")
            return 0
        finally:
            cursor.close()
            conn.rollback()

    def list_nodes(
        self,
        source_id: str,
        query: Optional[str] = None,
        type_key: Optional[str] = None,
        offset: int = 0,
        limit: int = GRAPH_NODE_LIST_DEFAULT_LIMIT,
    ) -> Dict[str, Any]:
        """One page of a source's nodes, highest degree first, with the match count.

        Args:
            source_id: Source whose nodes to list.
            query: Case-insensitive substring of the node name; ``%``, ``_``
                and ``\\`` match literally. Blank means no name filter.
            type_key: Only nodes whose :func:`graph_type_key` equals this;
                ``""`` selects untyped nodes and ``None`` applies no filter.
            offset: Rows to skip (floored at 0).
            limit: Page size, clamped to ``1..GRAPH_NODE_LIST_MAX_LIMIT``.

        Returns:
            dict: ``{"nodes": [{id, name, type, degree, doc_freq}], "total": int}``
            where ``total`` counts every match, not just this page. A source
            with no graph yields ``{"nodes": [], "total": 0}``.

        Raises:
            Exception: Any query failure, so a caller never mistakes a broken
                query for an empty graph.
        """
        limit = max(1, min(int(limit), GRAPH_NODE_LIST_MAX_LIMIT))
        offset = max(0, int(offset))
        clauses = ["source_id = %s"]
        params: List[Any] = [source_id]
        clean = (query or "").strip()
        if clean:
            clauses.append("name ILIKE %s ESCAPE '\\'")
            params.append(f"%{like_escape(clean)}%")
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            if type_key is not None:
                # The key is folded in Python (see ``graph_type_key``), so the
                # filter matches the raw spellings whose key equals it.
                cursor.execute(
                    "SELECT DISTINCT type FROM graph_nodes WHERE source_id = %s;",
                    (source_id,),
                )
                raw_types = sorted(
                    row[0]
                    for row in cursor.fetchall()
                    if row[0] is not None and graph_type_key(row[0]) == type_key
                )
                if type_key == "":
                    clauses.append("(type IS NULL OR type = ANY(%s))")
                elif not raw_types:
                    return {"nodes": [], "total": 0}
                else:
                    clauses.append("type = ANY(%s)")
                params.append(raw_types)
            where = " AND ".join(clauses)
            cursor.execute(
                f"SELECT count(*) FROM graph_nodes WHERE {where};", tuple(params)
            )
            total = int(cursor.fetchone()[0])
            cursor.execute(
                f"""
                SELECT id, name, type, degree, doc_freq
                FROM graph_nodes
                WHERE {where}
                ORDER BY degree DESC, id
                LIMIT %s OFFSET %s;
                """,
                (*params, limit, offset),
            )
            nodes = [
                {
                    "id": str(row[0]),
                    "name": row[1],
                    "type": row[2],
                    "degree": row[3],
                    "doc_freq": row[4],
                }
                for row in cursor.fetchall()
            ]
            return {"nodes": nodes, "total": total}
        finally:
            cursor.close()
            conn.rollback()

    def node_type_facets(self, source_id: str) -> List[Dict[str, Any]]:
        """Node counts per type key over every node of a source.

        Spellings that share a :func:`graph_type_key` are folded into one
        facet labelled with the most frequent spelling (ties go to the
        alphabetically first). Untyped nodes form the ``""`` facet with a
        ``None`` label.

        Args:
            source_id: Source whose node types to count.

        Returns:
            list: ``[{"key", "label", "count"}]`` sorted by count descending,
            then label. Empty for a source with no graph.

        Raises:
            Exception: Any query failure, so a caller never mistakes a broken
                query for an empty graph.
        """
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            # Group by the raw spelling only; the key is folded in Python so it
            # does not depend on the database locale (see ``graph_type_key``).
            cursor.execute(
                """
                SELECT type, count(*)
                FROM graph_nodes
                WHERE source_id = %s
                GROUP BY type;
                """,
                (source_id,),
            )
            rows = cursor.fetchall()
        finally:
            cursor.close()
            conn.rollback()
        spellings: Dict[str, List[tuple]] = {}
        for raw_type, n in rows:
            spellings.setdefault(graph_type_key(raw_type), []).append(
                (int(n), raw_type)
            )
        facets = []
        for key, variants in spellings.items():
            label = None
            if key:
                # Most frequent spelling; a tie goes to the alphabetically first.
                label = min(variants, key=lambda v: (-v[0], v[1]))[1]
            facets.append(
                {"key": key, "label": label, "count": sum(v[0] for v in variants)}
            )
        facets.sort(
            key=lambda f: (-f["count"], f["label"] is None, f["label"] or "")
        )
        return facets

    def count_nodes_many(self, source_ids: List[str]) -> Dict[str, int]:
        """Node counts for several sources in one round trip.

        Replaces the retriever's per-source ``count_nodes`` fan-out: N sources
        used to cost N queries (each on its own fresh connection). Ids with no
        rows are filled in with 0 in Python, so the caller always gets an entry
        for every id it asked about.

        Args:
            source_ids: Source ids to count; empty/falsy entries are ignored.

        Returns:
            dict: ``{source_id: node_count}``, zero-filled. All zeros when the
            query fails, which drives the ClassicRAG fallback exactly as a
            failing ``count_nodes`` does.
        """
        ids = [str(s) for s in source_ids if s]
        if not ids:
            return {}
        counts: Dict[str, int] = {source_id: 0 for source_id in ids}
        # ``source_id`` is a UUID column, so Postgres hands back the canonical
        # lowercase text. Map it to the exact string the caller passed, or a
        # differently-cased id would land under a second key and read as 0.
        by_canonical = {source_id.lower(): source_id for source_id in ids}
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                SELECT source_id, count(*)
                FROM graph_nodes
                WHERE source_id = ANY(%s)
                GROUP BY source_id;
                """,
                (ids,),
            )
            for row in cursor.fetchall():
                returned = str(row[0])
                counts[by_canonical.get(returned.lower(), returned)] = int(row[1])
            return counts
        except Exception as e:
            logging.error(f"Error counting nodes: {e}")
            return counts
        finally:
            cursor.close()
            conn.rollback()

    def search_nodes_by_embedding(
        self, source_id: str, query_embedding: List[float], k: int = 10
    ) -> List[Dict[str, Any]]:
        """Cosine NN over ``graph_nodes.name_embedding`` scoped to a source.

        Returns:
            ``[{id, name, type, description, distance}]``, nearest first.
        """
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                SELECT id, name, description,
                       (name_embedding <=> %s::vector) AS distance, type
                FROM graph_nodes
                WHERE source_id = %s AND name_embedding IS NOT NULL
                ORDER BY name_embedding <=> %s::vector
                LIMIT %s;
                """,
                (query_embedding, source_id, query_embedding, k),
            )
            rows = cursor.fetchall()
            return [
                {
                    "id": str(row[0]),
                    "name": row[1],
                    "type": row[4],
                    "description": row[2],
                    "distance": row[3],
                }
                for row in rows
            ]
        except Exception as e:
            logging.error(f"Error searching nodes by embedding: {e}")
            return []
        finally:
            cursor.close()
            conn.rollback()

    def get_subgraph(
        self, source_id: str, node_ids: List[str], hops: int = 1
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Bounded 1-2-hop neighborhood of ``node_ids`` via indexed joins.

        Expands the seed set one hop at a time over edges (no recursive PageRank
        in SQL), capping node and edge counts so a hub never explodes the fetch.
        """
        if not node_ids:
            return {"nodes": [], "edges": []}

        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            frontier = set(str(n) for n in node_ids)
            visited = set(frontier)
            for _ in range(max(1, hops)):
                if not frontier or len(visited) >= MAX_SUBGRAPH_NODES:
                    break
                cursor.execute(
                    """
                    SELECT src_node_id, dst_node_id
                    FROM graph_edges
                    WHERE source_id = %s
                      AND (src_node_id = ANY(%s) OR dst_node_id = ANY(%s))
                    ORDER BY weight DESC NULLS LAST
                    LIMIT %s;
                    """,
                    (
                        source_id,
                        list(frontier),
                        list(frontier),
                        MAX_SUBGRAPH_EDGES,
                    ),
                )
                next_frontier = set()
                for src, dst in cursor.fetchall():
                    for neighbor in (str(src), str(dst)):
                        if neighbor not in visited:
                            next_frontier.add(neighbor)
                if len(visited) + len(next_frontier) > MAX_SUBGRAPH_NODES:
                    allowed = MAX_SUBGRAPH_NODES - len(visited)
                    next_frontier = set(sorted(next_frontier)[:allowed])
                visited |= next_frontier
                frontier = next_frontier

            node_id_list = list(visited)
            cursor.execute(
                """
                SELECT id, name, type, description, degree, doc_freq
                FROM graph_nodes
                WHERE source_id = %s AND id = ANY(%s);
                """,
                (source_id, node_id_list),
            )
            nodes = [
                {
                    "id": str(row[0]),
                    "name": row[1],
                    "type": row[2],
                    "description": row[3],
                    "degree": row[4],
                    "doc_freq": row[5],
                }
                for row in cursor.fetchall()
            ]

            cursor.execute(
                """
                SELECT id, src_node_id, dst_node_id, type, weight
                FROM graph_edges
                WHERE source_id = %s
                  AND src_node_id = ANY(%s) AND dst_node_id = ANY(%s)
                ORDER BY weight DESC NULLS LAST
                LIMIT %s;
                """,
                (source_id, node_id_list, node_id_list, MAX_SUBGRAPH_EDGES),
            )
            edges = [
                {
                    "id": str(row[0]),
                    "src_node_id": str(row[1]),
                    "dst_node_id": str(row[2]),
                    "type": row[3],
                    "weight": row[4],
                }
                for row in cursor.fetchall()
            ]
            return {"nodes": nodes, "edges": edges}
        except Exception as e:
            logging.error(f"Error getting subgraph: {e}")
            return {"nodes": [], "edges": []}
        finally:
            cursor.close()
            conn.rollback()

    def get_graph_overview(
        self, source_id: str, limit: int = GRAPH_OVERVIEW_DEFAULT_LIMIT
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Top-``limit`` nodes by degree and the edges among them.

        Bounds the visualization: the top nodes by degree are selected, then only
        edges whose endpoints are both in that set are returned (edge ids
        reference node ids). ``limit`` is clamped to ``GRAPH_OVERVIEW_MAX_LIMIT``.
        """
        limit = max(1, min(int(limit), GRAPH_OVERVIEW_MAX_LIMIT))
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                SELECT id, name, type, description, degree
                FROM graph_nodes
                WHERE source_id = %s
                ORDER BY degree DESC, id
                LIMIT %s;
                """,
                (source_id, limit),
            )
            nodes = [
                {
                    "id": str(row[0]),
                    "name": row[1],
                    "type": row[2],
                    "description": row[3],
                    "degree": row[4],
                }
                for row in cursor.fetchall()
            ]
            if not nodes:
                return {"nodes": [], "edges": []}

            node_ids = [n["id"] for n in nodes]
            cursor.execute(
                """
                SELECT src_node_id, dst_node_id, type, weight
                FROM graph_edges
                WHERE source_id = %s
                  AND src_node_id = ANY(%s) AND dst_node_id = ANY(%s)
                LIMIT %s;
                """,
                (source_id, node_ids, node_ids, MAX_SUBGRAPH_EDGES),
            )
            edges = [
                {
                    "source": str(row[0]),
                    "target": str(row[1]),
                    "type": row[2],
                    "weight": row[3],
                }
                for row in cursor.fetchall()
            ]
            return {"nodes": nodes, "edges": edges}
        except Exception as e:
            logging.error(f"Error getting graph overview: {e}")
            return {"nodes": [], "edges": []}
        finally:
            cursor.close()
            conn.rollback()

    def get_chunk_ids_for_nodes(
        self, source_id: str, node_ids: List[str]
    ) -> Dict[str, List[str]]:
        if not node_ids:
            return {}
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            # Chunk ids are pgvector's serial ids as text: ordering by length
            # first puts them in numeric (ingest) order, so a capped read is
            # always the same, earliest chunks.
            cursor.execute(
                """
                SELECT node_id, chunk_id
                FROM graph_node_chunks
                WHERE source_id = %s AND node_id = ANY(%s)
                ORDER BY node_id, length(chunk_id), chunk_id;
                """,
                (source_id, [str(n) for n in node_ids]),
            )
            result: Dict[str, List[str]] = {}
            for node_id, chunk_id in cursor.fetchall():
                result.setdefault(str(node_id), []).append(chunk_id)
            return result
        except Exception as e:
            logging.error(f"Error getting chunk ids for nodes: {e}")
            return {}
        finally:
            cursor.close()
            conn.rollback()

    def seed_nodes_from_facts(
        self,
        source_id: str,
        query_embedding: List[float],
        fact_limit: int = 5,
        limit: int = 10,
    ) -> List[Dict[str, Any]]:
        """Seed nodes drawn from the *relationships* nearest the question.

        Name matching asks "which entity is this question about", which a
        multi-document question cannot answer: the entity holding the answer is
        named in another document, not in the question. A fact string carries
        the relation — "Alder streams_to Quill: ..." — so a question about what
        a service writes to can match the edge itself and seed the walk on both
        of its endpoints, including the one nothing in the question names.

        Endpoints are weighted by fact score divided by the entity's
        ``doc_freq``: an entity appearing in every chunk is a poor seed even
        when it sits on a well-matched fact, and dividing by how widely it
        occurs prefers the specific endpoint over the hub.

        Rows match :meth:`search_nodes_by_embedding`'s shape, so the caller's
        seed weighting is unchanged. Returns nothing when the source has no
        fact embeddings, which is the signal to fall back to name matching.
        """
        if not query_embedding:
            return []
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                WITH top_facts AS (
                    SELECT src_node_id, dst_node_id,
                           1 - (fact_embedding <=> %s::vector) AS score
                    FROM graph_edges
                    WHERE source_id = %s AND fact_embedding IS NOT NULL
                    ORDER BY fact_embedding <=> %s::vector
                    LIMIT %s
                )
                SELECT n.id::text, n.name, n.description,
                       MAX(f.score / GREATEST(COALESCE(n.doc_freq, 1), 1)) AS weight
                FROM top_facts f
                JOIN graph_nodes n
                  ON n.id = f.src_node_id OR n.id = f.dst_node_id
                WHERE n.source_id = %s
                GROUP BY n.id, n.name, n.description
                ORDER BY weight DESC
                LIMIT %s;
                """,
                (
                    query_embedding,
                    source_id,
                    query_embedding,
                    max(1, int(fact_limit)),
                    source_id,
                    max(1, int(limit)),
                ),
            )
            return [
                {
                    "id": row[0],
                    "name": row[1],
                    "description": row[2],
                    # The caller reads weight back as ``1 - distance``.
                    "distance": 1.0 - float(row[3] or 0.0),
                }
                for row in cursor.fetchall()
            ]
        except Exception as e:
            logging.error(f"Error seeding nodes from facts: {e}")
            return []
        finally:
            cursor.close()
            conn.rollback()

    def entity_relationships(
        self, source_id: str, name: str, limit: int = 25
    ) -> List[Dict[str, Any]]:
        """The relationships an entity takes part in, strongest first.

        This is the one thing a caller cannot get from vector search: which
        *named* thing an entity is connected to. Matching is on the name rather
        than a node id because the caller is an LLM holding a name it read in
        the text, not an id.

        Returns:
            ``[{id, source, type, target, description, source_node_id,
            target_node_id}]``: ``id`` is the edge's.
        """
        clean = (name or "").strip()
        if not clean:
            return []
        # The name comes from an LLM: "_" and "%" in it match literally.
        pattern = like_escape(clean)
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                SELECT s.name, e.type, d.name, e.description, e.id, s.id, d.id
                FROM graph_edges e
                JOIN graph_nodes s ON s.id = e.src_node_id
                JOIN graph_nodes d ON d.id = e.dst_node_id
                WHERE e.source_id = %s
                  AND (s.name ILIKE %s ESCAPE '\\' OR d.name ILIKE %s ESCAPE '\\')
                ORDER BY e.weight DESC NULLS LAST
                LIMIT %s;
                """,
                (source_id, f"%{pattern}%", f"%{pattern}%", max(1, int(limit))),
            )
            return [
                {
                    "id": str(row[4]), "source": row[0], "type": row[1], "target": row[2],
                    "description": row[3], "source_node_id": str(row[5]), "target_node_id": str(row[6]),
                }
                for row in cursor.fetchall()
            ]
        except Exception as e:
            logging.error(f"Error reading relationships for {name!r}: {e}")
            return []
        finally:
            cursor.close()
            conn.rollback()

    def evidence_for(
        self,
        source_id: str,
        node_ids: Optional[List[str]] = None,
        edge_ids: Optional[List[str]] = None,
        per_item: int = 2,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """The chunks behind each node and edge, with the quote each one gave (D38).

        From the assertions, earliest first; a node or edge with none (a graph
        built before them, D40) falls back to the chunks the graph links it to,
        with no quote.

        Args:
            source_id: The source.
            node_ids: Nodes to read.
            edge_ids: Edges to read.
            per_item: Most chunks per node or edge.

        Returns:
            ``{node or edge id: [{chunk_id, evidence, doc_id}]}`` (``evidence``
            and ``doc_id`` are ``None`` for a chunk with no assertion); an id
            with nothing behind it is left out. Empty when the read fails.
            What extracted a fact (model, run) is not read: these rows reach
            every reader of the graph.
        """
        nodes = [str(n) for n in node_ids or [] if n]
        edges = [str(e) for e in edge_ids or [] if e]
        if not nodes and not edges:
            return {}
        limit = max(1, int(per_item))
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                WITH asserted AS (
                    SELECT COALESCE(node_id, edge_id)::text AS item, chunk_id,
                           max(evidence) AS evidence, max(doc_id::text) AS doc_id, min(created_at) AS first_at
                    FROM graph_assertions
                    WHERE source_id = %(source)s
                      AND (node_id = ANY(%(nodes)s::uuid[]) OR edge_id = ANY(%(edges)s::uuid[]))
                    GROUP BY 1, 2
                ),
                linked AS (
                    SELECT c.node_id::text AS item, c.chunk_id, NULL::text AS evidence, NULL::text AS doc_id,
                           NULL::timestamptz AS first_at
                    FROM graph_node_chunks c
                    WHERE c.source_id = %(source)s AND c.node_id = ANY(%(nodes)s::uuid[])
                      AND NOT EXISTS (SELECT 1 FROM asserted a WHERE a.item = c.node_id::text)
                    UNION ALL
                    SELECT e.id::text, ids.chunk_id, NULL, NULL, NULL
                    FROM graph_edges e
                    CROSS JOIN LATERAL jsonb_array_elements_text(
                        CASE WHEN jsonb_typeof(e.source_chunk_ids) = 'array' THEN e.source_chunk_ids
                             ELSE '[]'::jsonb END
                    ) AS ids(chunk_id)
                    WHERE e.source_id = %(source)s AND e.id = ANY(%(edges)s::uuid[])
                      AND NOT EXISTS (SELECT 1 FROM asserted a WHERE a.item = e.id::text)
                ),
                ranked AS (
                    SELECT item, chunk_id, evidence, doc_id,
                           row_number() OVER (
                               PARTITION BY item ORDER BY first_at NULLS LAST, length(chunk_id), chunk_id
                           ) AS place
                    FROM (SELECT * FROM asserted UNION ALL SELECT * FROM linked) every_item
                )
                SELECT item, chunk_id, evidence, doc_id FROM ranked
                WHERE place <= %(limit)s
                ORDER BY item, place;
                """,
                {"source": source_id, "nodes": nodes, "edges": edges, "limit": limit},
            )
            result: Dict[str, List[Dict[str, Any]]] = {}
            for item, chunk_id, evidence, doc_id in cursor.fetchall():
                result.setdefault(str(item), []).append(
                    {"chunk_id": str(chunk_id), "evidence": evidence, "doc_id": doc_id}
                )
            return result
        except Exception as e:
            logging.error(f"Error reading graph evidence: {e}")
            return {}
        finally:
            cursor.close()
            conn.rollback()

    def node_aliases(self, source_id: str, node_ids: List[str]) -> Dict[str, List[str]]:
        """The other names chunks gave each node, most asserted first (D34).

        Args:
            source_id: The source.
            node_ids: The nodes.

        Returns:
            ``{node id: [alias]}``; a node with no other name is left out.
            Empty when the read fails.
        """
        ids = [str(n) for n in node_ids or [] if n]
        if not ids:
            return {}
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                SELECT a.node_id::text, a.name
                FROM graph_assertions a
                JOIN graph_nodes n ON n.id = a.node_id
                WHERE a.source_id = %s AND a.node_id = ANY(%s::uuid[])
                  AND COALESCE(a.name, '') <> '' AND a.name IS DISTINCT FROM n.name
                GROUP BY a.node_id, a.name
                ORDER BY a.node_id, count(*) DESC, min(a.created_at), a.name;
                """,
                (source_id, ids),
            )
            aliases: Dict[str, List[str]] = {}
            for node_id, alias in cursor.fetchall():
                aliases.setdefault(str(node_id), []).append(alias)
            return aliases
        except Exception as e:
            logging.error(f"Error reading node aliases: {e}")
            return {}
        finally:
            cursor.close()
            conn.rollback()

    def relations_for_chunks(
        self, source_id: str, chunk_ids: List[str], per_chunk: int = 3, strict: bool = False
    ) -> Dict[str, List[Dict[str, Any]]]:
        """The strongest relationships each chunk supports, for showing beside it.

        Read from the edges' chunk lists, which a graph built before
        assertions has too. Each relationship carries what that chunk asserted
        about it (its description and weight, the strongest of the chunk's
        assertions), and is ranked by it; an edge the chunk has no assertion
        for (a graph built before assertions) shows its own.

        Args:
            source_id: The source.
            chunk_ids: The chunks.
            per_chunk: Most relationships per chunk.
            strict: Raise when the read fails instead of returning empty, for a
                caller that shows the facts and must not read a failed query as
                "this chunk supports none".

        Returns:
            ``{chunk id: [{id, source, type, target, description, weight,
            source_node_id, target_node_id}]}``, strongest first; a chunk with
            none is left out. Empty when the read fails and not ``strict``.

        Raises:
            Exception: The underlying query failure, when ``strict`` is set.
        """
        ids = list(dict.fromkeys(str(c) for c in chunk_ids or [] if c))
        if not ids:
            return {}
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                SELECT c.chunk_id, e.id, s.name, e.type, d.name, e.description, e.weight, s.id, d.id
                FROM unnest(%(ids)s::text[]) AS c(chunk_id)
                CROSS JOIN LATERAL (
                    SELECT g.id, g.src_node_id, g.dst_node_id, g.type,
                           CASE WHEN own.edge_id IS NULL THEN g.description ELSE own.description END AS description,
                           COALESCE(own.weight, g.weight) AS weight
                    FROM graph_edges g
                    LEFT JOIN LATERAL (
                        SELECT a.edge_id, a.description, a.weight FROM graph_assertions a
                        WHERE a.source_id = g.source_id AND a.edge_id = g.id AND a.chunk_id = c.chunk_id
                        ORDER BY a.weight DESC NULLS LAST, a.created_at, a.description
                        LIMIT 1
                    ) own ON true
                    WHERE g.source_id = %(source)s AND jsonb_typeof(g.source_chunk_ids) = 'array'
                      AND g.source_chunk_ids @> jsonb_build_array(c.chunk_id)
                    ORDER BY COALESCE(own.weight, g.weight) DESC NULLS LAST, g.id
                    LIMIT %(limit)s
                ) e
                JOIN graph_nodes s ON s.id = e.src_node_id
                JOIN graph_nodes d ON d.id = e.dst_node_id
                ORDER BY c.chunk_id, e.weight DESC NULLS LAST, e.id;
                """,
                {"ids": ids, "source": source_id, "limit": max(1, int(per_chunk))},
            )
            relations: Dict[str, List[Dict[str, Any]]] = {}
            for chunk_id, edge_id, src, rel_type, dst, description, weight, src_id, dst_id in cursor.fetchall():
                relations.setdefault(str(chunk_id), []).append(
                    {"id": str(edge_id), "source": src, "type": rel_type, "target": dst,
                     "description": description, "weight": weight,
                     "source_node_id": str(src_id), "target_node_id": str(dst_id)}
                )
            return relations
        except Exception as e:
            logging.error(f"Error reading the relationships behind chunks: {e}")
            if strict:
                raise
            return {}
        finally:
            cursor.close()
            conn.rollback()

    def lacks_evidence(self, source_id: str) -> bool:
        """Whether some fact of the source's graph has no assertion behind it (D40).

        True for a graph built before assertions existed, or partly so (a sync
        extracted only its new chunks): an edge with a chunk that asserted
        nothing for it, or a node linked to such a chunk. Its owner can
        rebuild to get evidence for each fact. ``False`` for no graph, and
        when the read fails.

        Args:
            source_id: The source.

        Returns:
            bool: Whether a rebuild would add evidence.
        """
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                SELECT EXISTS (
                    SELECT 1 FROM graph_node_chunks c
                    WHERE c.source_id = %(source)s AND NOT EXISTS (
                        SELECT 1 FROM graph_assertions a
                        WHERE a.source_id = c.source_id AND a.chunk_id = c.chunk_id AND a.node_id = c.node_id
                    )
                ) OR EXISTS (
                    SELECT 1 FROM graph_edges e
                    CROSS JOIN LATERAL jsonb_array_elements_text(
                        CASE WHEN jsonb_typeof(e.source_chunk_ids) = 'array' THEN e.source_chunk_ids
                             ELSE '[]'::jsonb END
                    ) AS ids(chunk_id)
                    WHERE e.source_id = %(source)s AND NOT EXISTS (
                        SELECT 1 FROM graph_assertions a WHERE a.edge_id = e.id AND a.chunk_id = ids.chunk_id
                    )
                );
                """,
                {"source": source_id},
            )
            row = cursor.fetchone()
            return bool(row and row[0])
        except Exception as e:
            logging.error(f"Error checking the graph's evidence: {e}")
            return False
        finally:
            cursor.close()
            conn.rollback()

    def entity_pages(
        self, source_id: str, name: str, limit: int = 4
    ) -> List[Dict[str, Any]]:
        """Chunks an entity appears in, with the chunk it is *about* first.

        A plain substring match answers "Halvard" with pages that merely mention
        Halvard, and an unordered ``LIMIT`` then decides which of those the
        caller sees. Nodes whose name is the entity (or the entity plus a
        qualifier the extractor appended, "Quill" -> "Quill Store") are
        preferred, and among those the chunk whose text opens with the name
        comes first; a substring match is the fallback so an unusual name still
        resolves.
        """
        clean = (name or "").strip()
        if not clean:
            return []
        # The name comes from an LLM: "_" and "%" in it match literally.
        pattern = like_escape(clean)
        table, text_col, metadata_col, source_col = _pgvector_identifiers()
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                sql.SQL(
                    """
                    SELECT d.{metadata}, d.{text},
                           bool_or(lower(n.name) = %s OR lower(n.name) LIKE %s ESCAPE '\\') AS is_subject
                    FROM graph_node_chunks gc
                    JOIN graph_nodes n ON n.id = gc.node_id
                    JOIN {table} d ON d.id::text = gc.chunk_id
                    WHERE gc.source_id = %s AND d.{source} = %s
                      AND (lower(n.name) = %s OR lower(n.name) LIKE %s ESCAPE '\\'
                           OR n.name ILIKE %s ESCAPE '\\')
                    -- One page per chunk. Grouping on the subject flag as well
                    -- split a chunk two entities link -- one naming it, one
                    -- merely mentioned -- into two identical pages, spending
                    -- the caller's page budget twice on the same text.
                    GROUP BY d.{metadata}, d.{text}
                    ORDER BY is_subject DESC, (d.{text} ILIKE %s ESCAPE '\\') DESC
                    LIMIT %s;
                    """
                ).format(
                    metadata=_identifier(metadata_col),
                    text=_identifier(text_col),
                    table=_identifier(table),
                    source=_identifier(source_col),
                ),
                (
                    clean.lower(), f"{pattern.lower()} %",
                    source_id, source_id,
                    clean.lower(), f"{pattern.lower()} %", f"%{pattern}%",
                    f"{pattern}%",
                    max(1, int(limit)),
                ),
            )
            return [
                {"metadata": row[0] or {}, "text": row[1] or ""}
                for row in cursor.fetchall()
            ]
        except Exception as e:
            logging.error(f"Error reading pages for {name!r}: {e}")
            return []
        finally:
            cursor.close()
            conn.rollback()

    def chunk_similarities(
        self, source_id: str, chunk_ids: List[str], query_embedding: List[float]
    ) -> Dict[str, float]:
        """Cosine similarity between the query and specific chunks of a source.

        Passage nodes need their own relevance to claim a share of the walk's
        restart mass, and that number lives in the co-located pgvector table —
        the same one :meth:`get_chunk_texts` reads. Restricted to the chunk ids
        the subgraph actually reached, so this never scans the whole source.
        """
        if not chunk_ids or not query_embedding:
            return {}
        table, _text_col, _metadata_col, source_col = _pgvector_identifiers()
        vector_col = _pgvector_vector_column()
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                sql.SQL(
                    """
                    SELECT id::text, 1 - ({vector} <=> %s::vector)
                    FROM {table}
                    WHERE {source} = %s AND id::text = ANY(%s);
                    """
                ).format(
                    vector=_identifier(vector_col),
                    table=_identifier(table),
                    source=_identifier(source_col),
                ),
                (query_embedding, source_id, [str(c) for c in chunk_ids]),
            )
            return {row[0]: float(row[1]) for row in cursor.fetchall()}
        except Exception as e:
            logging.error(f"Error scoring chunks against the query: {e}")
            return {}
        finally:
            cursor.close()
            conn.rollback()

    def get_chunk_texts(
        self,
        source_id: str,
        chunk_ids: List[str],
        strict: bool = False,
    ) -> Dict[str, Dict[str, Any]]:
        """Map chunk ids to ``{"text": ..., "metadata": {...}}`` from the pgvector table.

        Reads the co-located documents table, deriving its name and the text,
        metadata and source-id column names from the same defaults
        ``PGVectorStore`` uses so a customized deployment still resolves. Chunk
        ids are pgvector document ids (SERIAL) cast to text to match the
        JSONB-sourced string ids without per-id round trips.

        A failed read is empty, as if no chunk were found, unless ``strict``:
        then it raises, so a caller can tell a failing store from a chunk
        that is gone.
        """
        return self._read_chunks(source_id, chunk_ids, with_text=True, strict=strict)

    def get_chunk_metadata(self, source_id: str, chunk_ids: List[str]) -> Dict[str, Dict[str, Any]]:
        """Map chunk ids to their metadata, without reading their text.

        Args:
            source_id: The source the chunks must belong to.
            chunk_ids: The chunks.

        Returns:
            ``{chunk id: metadata}``; a chunk not found is left out. Empty
            when the read fails.
        """
        return {
            chunk_id: chunk["metadata"]
            for chunk_id, chunk in self._read_chunks(source_id, chunk_ids, with_text=False).items()
        }

    def _read_chunks(
        self, source_id: str, chunk_ids: List[str], with_text: bool, strict: bool = False
    ) -> Dict[str, Dict[str, Any]]:
        """Read chunks of the source from the pgvector table (see :meth:`get_chunk_texts`).

        Args:
            source_id: The source the chunks must belong to.
            chunk_ids: The chunks.
            with_text: Whether to read the text too (``None`` when not).
            strict: Raise when the read fails instead of returning empty.

        Returns:
            ``{chunk id: {"text", "metadata"}}``; empty when the read fails
            and not ``strict``.
        """
        if not chunk_ids:
            return {}
        table, text_col, metadata_col, source_col = _pgvector_identifiers()
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                sql.SQL(
                    """
                    SELECT id, {text}, {metadata} FROM {table}
                    WHERE {source} = %s AND id::text = ANY(%s);
                    """
                ).format(
                    text=_identifier(text_col) if with_text else sql.SQL("NULL"),
                    metadata=_identifier(metadata_col),
                    table=_identifier(table),
                    source=_identifier(source_col),
                ),
                (source_id, [str(c) for c in chunk_ids]),
            )
            return {
                str(row[0]): {"text": row[1], "metadata": row[2] or {}}
                for row in cursor.fetchall()
            }
        except Exception as e:
            logging.error(f"Error getting chunk texts: {e}")
            if strict:
                raise
            return {}
        finally:
            cursor.close()
            conn.rollback()

    def count_chunk_documents(self, source_id: str, chunk_ids: List[str]) -> Optional[int]:
        """How many documents the chunks come from.

        A chunk counts by its document id; one stamped before documents had
        ids counts by the file it names, and one naming neither by itself.

        Args:
            source_id: The source the chunks must belong to.
            chunk_ids: The chunks.

        Returns:
            int | None: The count; ``None`` when the read fails.
        """
        if not chunk_ids:
            return 0
        table, _text_col, metadata_col, source_col = _pgvector_identifiers()
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                sql.SQL(
                    """
                    SELECT count(DISTINCT COALESCE(
                        'doc:' || NULLIF({metadata} ->> 'doc_id', ''),
                        'file:' || NULLIF({metadata} ->> 'source', ''),
                        'chunk:' || id::text
                    ))
                    FROM {table}
                    WHERE {source} = %s AND id::text = ANY(%s);
                    """
                ).format(
                    metadata=_identifier(metadata_col),
                    table=_identifier(table),
                    source=_identifier(source_col),
                ),
                (source_id, [str(c) for c in chunk_ids]),
            )
            row = cursor.fetchone()
            return int(row[0]) if row else 0
        except Exception as e:
            logging.error(f"Error counting the documents behind chunks: {e}")
            return None
        finally:
            cursor.close()
            conn.rollback()

    def get_node_detail(
        self, source_id: str, node_id: str, max_chunks: int = 20
    ) -> Optional[Dict[str, Any]]:
        """A node's full record, its relationships and a bounded list of its chunks.

        Chunk texts are read from the co-located pgvector table; at most
        ``max_chunks`` are returned, earliest first, so a hub node never
        streams an unbounded payload, and ``chunks_total`` says how many there
        are. ``relationships`` holds every edge touching the node in either
        direction (self-loops skipped), joined to the other endpoint, with the
        edge's description, weight and the chunks it came from, strongest
        neighbour first and capped at ``MAX_NODE_RELATIONSHIPS``;
        ``relationships_total`` is how many such edges there are, so a capped
        list can say what it leaves out.

        Args:
            source_id: Source the node must belong to.
            node_id: The node's id.
            max_chunks: Most linked chunks to return.

        Each relationship cites up to ``EDGE_CITATIONS`` chunks behind its
        edge (``citations``), with the quote and document of its assertion
        (not the model or run that extracted it: every reader of the graph
        gets these); an edge from a graph built before assertions cites the
        chunks it came from, with no quote (D40). Chunks and citations are
        named by their document (:func:`chunk_labels`), and
        ``documents_total`` counts the documents behind every linked chunk,
        past the cap (``None`` when the count fails).

        Returns:
            dict | None: ``{id, name, type, description, degree, doc_freq,
            relationships: [{id, name, type, degree, edge_type, direction,
            edge_description, edge_weight, edge_chunk_ids, edge_id,
            citations: [{chunk_id, quote, doc_id, document_title,
            location, loc}]}], relationships_total, chunks: [{chunk_id, text,
            metadata, document_title, location, loc, doc_id}], chunks_total,
            documents_total, aliases}`` (``aliases``: the other names chunks
            gave it); ``None`` when the node does not belong to the source or
            the read fails.
        """
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            try:
                cursor.execute(
                    """
                    SELECT id, name, type, description, degree, doc_freq
                    FROM graph_nodes
                    WHERE source_id = %s AND id = %s;
                    """,
                    (source_id, node_id),
                )
                row = cursor.fetchone()
            finally:
                cursor.close()
            if row is None:
                return None
            node = {
                "id": str(row[0]),
                "name": row[1],
                "type": row[2],
                "description": row[3],
                "degree": row[4],
                "doc_freq": row[5],
            }
            relationships = self._node_relationships(conn, source_id, node_id)
            node["relationships"] = relationships
            node["relationships_total"] = (
                self._node_relationships_total(
                    conn, source_id, node_id, len(relationships)
                )
                if len(relationships) >= MAX_NODE_RELATIONSHIPS
                else len(relationships)
            )

            all_chunk_ids = self.get_chunk_ids_for_nodes(source_id, [node_id]).get(
                str(node_id), []
            )
            node["chunks_total"] = len(all_chunk_ids)
            chunk_ids = all_chunk_ids[: max(0, int(max_chunks))]
            texts = (
                self.get_chunk_texts(source_id, chunk_ids) if chunk_ids else {}
            )
            node["chunks"] = [
                {
                    "chunk_id": cid,
                    "text": texts.get(cid, {}).get("text", ""),
                    "metadata": texts.get(cid, {}).get("metadata", {}),
                    **chunk_labels(texts.get(cid, {}).get("metadata")),
                }
                for cid in chunk_ids
            ]
            node["documents_total"] = self.count_chunk_documents(source_id, all_chunk_ids)
            self._cite_relationships(source_id, relationships)
            node["aliases"] = self.node_aliases(source_id, [node_id]).get(str(node_id), [])
            return node
        except Exception as e:
            logging.error(f"Error getting node detail: {e}")
            return None
        finally:
            conn.rollback()

    def _cite_relationships(self, source_id: str, relationships: List[Dict[str, Any]]) -> None:
        """Add each relationship's ``citations``: the chunks behind its edge, named by their document.

        A chunk the vector index no longer holds is left out.

        Args:
            source_id: The source.
            relationships: Rows of :meth:`_node_relationships`, changed in place.
        """
        edge_ids = [rel["edge_id"] for rel in relationships if rel.get("edge_id")]
        evidence = self.evidence_for(source_id, edge_ids=edge_ids, per_item=EDGE_CITATIONS) if edge_ids else {}
        cited = list(dict.fromkeys(row["chunk_id"] for rows in evidence.values() for row in rows))
        metadata = self.get_chunk_metadata(source_id, cited) if cited else {}
        for rel in relationships:
            citations = []
            for row in evidence.get(rel.get("edge_id"), []):
                # A chunk the index no longer holds can't be opened: no citation.
                if row["chunk_id"] not in metadata:
                    continue
                labels = chunk_labels(metadata[row["chunk_id"]])
                citations.append({
                    "chunk_id": row["chunk_id"],
                    "quote": row.get("evidence") or None,
                    "doc_id": row.get("doc_id") or labels["doc_id"],
                    "document_title": labels["document_title"],
                    "location": labels["location"],
                    "loc": labels["loc"],
                })
            rel["citations"] = citations

    def _node_relationships(
        self, conn, source_id: str, node_id: str
    ) -> List[Dict[str, Any]]:
        """Edges touching ``node_id``, joined to the neighbour at the other end.

        Args:
            conn: Open connection; the caller owns the transaction.
            source_id: Source the edges and neighbours must belong to.
            node_id: The node whose relationships to read.

        Returns:
            list: ``[{id, name, type, degree, edge_type, direction,
            edge_description, edge_weight, edge_chunk_ids, edge_id}]`` where
            ``id`` is the neighbour's, ``edge_id`` the edge's,
            ``direction`` is ``"out"`` when the node is the edge's source and
            ``edge_chunk_ids`` are the chunks the edge was extracted from,
            ordered by neighbour degree descending, neighbour id, edge type.
            Empty when the read fails (the transaction is rolled back).
        """
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                SELECT o.id, o.name, o.type, o.degree, e.type,
                       CASE WHEN e.src_node_id = %s THEN 'out' ELSE 'in' END AS direction,
                       e.description, e.weight, e.source_chunk_ids, e.id
                FROM graph_edges e
                JOIN graph_nodes o
                  ON o.id = CASE WHEN e.src_node_id = %s
                                 THEN e.dst_node_id ELSE e.src_node_id END
                WHERE e.source_id = %s
                  AND (e.src_node_id = %s OR e.dst_node_id = %s)
                  AND e.src_node_id <> e.dst_node_id
                  AND o.source_id = %s
                ORDER BY o.degree DESC, o.id, e.type
                LIMIT %s;
                """,
                (
                    node_id, node_id, source_id, node_id, node_id, source_id,
                    MAX_NODE_RELATIONSHIPS,
                ),
            )
            return [
                {
                    "id": str(row[0]),
                    "name": row[1],
                    "type": row[2],
                    "degree": row[3],
                    "edge_type": row[4],
                    "direction": row[5],
                    "edge_description": row[6],
                    "edge_weight": row[7],
                    "edge_chunk_ids": [str(c) for c in row[8]] if isinstance(row[8], list) else [],
                    "edge_id": str(row[9]),
                }
                for row in cursor.fetchall()
            ]
        except Exception as e:
            # Degrade to no relationships rather than failing the whole node
            # detail; roll back so the caller's chunk read can reuse ``conn``.
            logging.error(f"Error reading node relationships: {e}")
            conn.rollback()
            return []
        finally:
            cursor.close()

    def _node_relationships_total(
        self, conn, source_id: str, node_id: str, fallback: int
    ) -> int:
        """How many edges ``_node_relationships`` would return without its cap.

        Same filters as the list: either direction, self-loops skipped, the
        neighbour in the same source.

        Args:
            conn: Open connection; the caller owns the transaction.
            source_id: Source the edges and neighbours must belong to.
            node_id: The node whose relationships to count.
            fallback: What to return when the count fails (the list's length).

        Returns:
            int: The edge count, or ``fallback`` when the read fails (the
            transaction is rolled back).
        """
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                SELECT COUNT(*)
                FROM graph_edges e
                JOIN graph_nodes o
                  ON o.id = CASE WHEN e.src_node_id = %s
                                 THEN e.dst_node_id ELSE e.src_node_id END
                WHERE e.source_id = %s
                  AND (e.src_node_id = %s OR e.dst_node_id = %s)
                  AND e.src_node_id <> e.dst_node_id
                  AND o.source_id = %s;
                """,
                (node_id, source_id, node_id, node_id, source_id),
            )
            row = cursor.fetchone()
            return int(row[0]) if row else fallback
        except Exception as e:
            logging.error(f"Error counting node relationships: {e}")
            conn.rollback()
            return fallback
        finally:
            cursor.close()

    def set_node_degrees(self, source_id: str):
        """Recompute every node's degree from its incident edges for a source.

        A self-loop counts once, matching ``add_edge``'s incremental update
        (``WHERE id IN (src, dst)`` bumps the endpoint a single time when
        ``src == dst``). ``UNION`` deduplicates the two endpoints of each edge.
        """
        self._ensure_tables_once()
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            # Its row locks would otherwise meet a source delete's cascade in the other order.
            _lock_source(cursor, source_id)
            cursor.execute(
                """
                UPDATE graph_nodes n
                SET degree = COALESCE(d.deg, 0)
                FROM (
                    SELECT node_id, count(*) AS deg
                    FROM (
                        SELECT id, src_node_id AS node_id FROM graph_edges
                        WHERE source_id = %s
                        UNION
                        SELECT id, dst_node_id AS node_id FROM graph_edges
                        WHERE source_id = %s
                    ) incident
                    GROUP BY node_id
                ) d
                WHERE n.source_id = %s AND n.id = d.node_id;
                """,
                (source_id, source_id, source_id),
            )
            conn.commit()
        except Exception as e:
            conn.rollback()
            logging.error(f"Error setting node degrees: {e}")
            raise
        finally:
            cursor.close()

    def mark_chunk(
        self,
        source_id: str,
        chunk_id: str,
        status: str,
        content_hash: Optional[str] = None,
        extraction_key: Optional[str] = None,
    ):
        """Record a chunk's extraction status, reconnecting once if the connection died.

        A chunk's ``deleted`` tombstone is kept: a build marking a chunk that
        was deleted meanwhile would otherwise clear it. A ``done`` chunk
        records what it was extracted from and with (see ``apply_chunk``).
        """
        self._ensure_tables_once()

        def _write(conn):
            cursor = conn.cursor()
            try:
                cursor.execute(
                    """
                    INSERT INTO graph_ingest_progress (source_id, chunk_id, status, content_hash, extraction_key)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (source_id, chunk_id) DO UPDATE SET status = EXCLUDED.status,
                        content_hash = EXCLUDED.content_hash, extraction_key = EXCLUDED.extraction_key
                    WHERE graph_ingest_progress.status IS DISTINCT FROM 'deleted';
                    """,
                    (source_id, str(chunk_id), status, content_hash, extraction_key),
                )
                conn.commit()
            except Exception as e:
                _safe_rollback(conn)
                logging.error(f"Error marking chunk: {e}")
                raise
            finally:
                cursor.close()

        return self._write_with_reconnect(_write)

    def remap_chunk(self, source_id: str, old_chunk_id: str, new_chunk_id: str) -> None:
        """Point every graph reference to a chunk at its replacement id.

        A chunk edit re-adds the chunk under a new id and deletes the old row,
        so without this the node links, edge provenance and extraction
        checkpoint would all name a chunk that no longer exists. The graph
        itself is not re-extracted from the edited text.

        Args:
            source_id: Source the chunk belongs to.
            old_chunk_id: The id the graph currently references.
            new_chunk_id: The id of the chunk that replaced it.

        Raises:
            Exception: The underlying write failure, after a rollback.
        """
        self.remap_chunks(source_id, {old_chunk_id: new_chunk_id})

    def record_pending_chunk_remaps(self, source_id: str, mapping: Dict[str, str]) -> None:
        """Persist vector ID changes so a failed graph remap can be retried.

        The journal is committed before graph links are changed. Applying a
        journal entry and clearing it are separate transactions; remapping is
        idempotent, so a failure between those transactions is safe to retry.
        """
        pairs = [(str(old), str(new)) for old, new in mapping.items() if str(old) != str(new)]
        if not pairs:
            return
        self._ensure_tables_once()

        def _write(conn):
            cursor = conn.cursor()
            try:
                _lock_source(cursor, source_id)
                cursor.executemany(
                    """
                    INSERT INTO graph_pending_chunk_remaps (source_id, old_chunk_id, new_chunk_id)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (source_id, old_chunk_id) DO UPDATE
                    SET new_chunk_id = EXCLUDED.new_chunk_id;
                    """,
                    [(source_id, old, new) for old, new in pairs],
                )
                conn.commit()
            except Exception:
                _safe_rollback(conn)
                raise
            finally:
                cursor.close()

        self._write_with_reconnect(_write)

    def apply_pending_chunk_remaps(self, source_id: str) -> Dict[str, str]:
        """Apply and clear the source's durable chunk ID remap journal.

        Returns:
            The completed old-to-new IDs, useful for resolving a retried API
            request that still carries the old chunk ID.
        """
        self._ensure_tables_once()

        def _write(conn):
            cursor = conn.cursor()
            try:
                _lock_source(cursor, source_id)
                cursor.execute(
                    """
                    SELECT old_chunk_id, new_chunk_id FROM graph_pending_chunk_remaps
                    WHERE source_id = %s FOR UPDATE;
                    """,
                    (source_id,),
                )
                mapping = {str(old): str(new) for old, new in cursor.fetchall()}
                if mapping:
                    self._remap_chunks_with_cursor(cursor, source_id, mapping)
                    cursor.execute(
                        "DELETE FROM graph_pending_chunk_remaps WHERE source_id = %s;",
                        (source_id,),
                    )
                conn.commit()
                return mapping
            except Exception:
                _safe_rollback(conn)
                raise
            finally:
                cursor.close()

        return self._write_with_reconnect(_write)

    def remap_chunks(
        self, source_id: str, mapping: Dict[str, str], doc_ids: Optional[Dict[str, Optional[str]]] = None
    ) -> None:
        """Point every graph reference to each old chunk id at its new id, in one transaction.

        Node links, edge provenance and the extraction checkpoint all move,
        each in one statement however many chunks a re-embed renamed. A
        checkpoint row the new id already has that is not ``done`` (a failed
        attempt) gives way to the old chunk's.

        Args:
            source_id: Source the chunks belong to.
            mapping: Old chunk id to the id of the chunk that replaced it.
            doc_ids: The document of each new chunk id (``None``: none), for a
                remap that pairs chunks by text, where the replacement can
                belong to another document; its assertions then cite that one.
                A new id left out keeps the old chunk's document.

        Raises:
            Exception: The underlying write failure, after a rollback.
        """
        pairs = [(str(old), str(new)) for old, new in mapping.items() if str(old) != str(new)]
        if not pairs:
            return
        self._ensure_tables_once()

        def _write(conn):
            cursor = conn.cursor()
            try:
                _lock_source(cursor, source_id)
                self._remap_chunks_with_cursor(cursor, source_id, dict(pairs), doc_ids)
                conn.commit()
            except Exception as e:
                _safe_rollback(conn)
                logging.error(f"Error remapping graph chunks: {e}")
                raise
            finally:
                cursor.close()

        return self._write_with_reconnect(_write)

    @staticmethod
    def _remap_chunks_with_cursor(
        cursor, source_id: str, mapping: Dict[str, str], doc_ids: Optional[Dict[str, Optional[str]]] = None
    ) -> None:
        """Move graph node, edge, assertion and checkpoint references using an open transaction.

        ``doc_ids`` (new chunk id to its document) re-points the moved
        assertions' document too; see :meth:`remap_chunks`.
        """
        pairs = [(old, new) for old, new in mapping.items() if old != new]
        if not pairs:
            return
        old_ids = [old for old, _new in pairs]
        new_ids = [new for _old, new in pairs]
        doc_ids = doc_ids or {}
        known = [new in doc_ids for new in new_ids]
        new_docs = [str(doc_ids[new]) if doc_ids.get(new) else None for new in new_ids]
        cursor.execute(
            """
            UPDATE graph_assertions a
            SET chunk_id = m.new_id, doc_id = CASE WHEN m.known THEN m.doc_id::uuid ELSE a.doc_id END
            FROM unnest(%s::text[], %s::text[], %s::boolean[], %s::text[]) AS m(old_id, new_id, known, doc_id)
            WHERE a.source_id = %s AND a.chunk_id = m.old_id;
            """,
            (old_ids, new_ids, known, new_docs, source_id),
        )
        cursor.execute(
            """
            UPDATE graph_node_chunks c SET chunk_id = m.new_id
            FROM unnest(%s::text[], %s::text[]) AS m(old_id, new_id)
            WHERE c.source_id = %s AND c.chunk_id = m.old_id;
            """,
            (old_ids, new_ids, source_id),
        )
        cursor.execute(
            """
            UPDATE graph_edges e
            SET source_chunk_ids = (
                SELECT jsonb_agg(COALESCE(to_jsonb(m.new_id), t.v) ORDER BY t.ord)
                FROM jsonb_array_elements(e.source_chunk_ids) WITH ORDINALITY AS t(v, ord)
                LEFT JOIN unnest(%s::text[], %s::text[]) AS m(old_id, new_id)
                  ON m.old_id = t.v #>> '{}'
            )
            WHERE e.source_id = %s
              AND jsonb_typeof(e.source_chunk_ids) = 'array'
              AND EXISTS (
                  SELECT 1 FROM jsonb_array_elements(e.source_chunk_ids) AS s(v)
                  WHERE s.v #>> '{}' = ANY(%s)
              );
            """,
            (old_ids, new_ids, source_id, old_ids),
        )
        cursor.execute(
            """
            DELETE FROM graph_ingest_progress
            WHERE source_id = %s AND chunk_id = ANY(%s)
              AND status IS DISTINCT FROM 'done';
            """,
            (source_id, new_ids),
        )
        cursor.execute(
            """
            UPDATE graph_ingest_progress p SET chunk_id = m.new_id
            FROM unnest(%s::text[], %s::text[]) AS m(old_id, new_id)
            WHERE p.source_id = %s AND p.chunk_id = m.old_id;
            """,
            (old_ids, new_ids, source_id),
        )

    @staticmethod
    def _take_out_chunks(
        cursor, source_id: str, ids: List[str], changed: Optional[Dict[str, List[str]]] = None
    ) -> Dict[str, int]:
        """Remove chunks' contributions from a source's graph on an open cursor (no commit).

        The chunks' assertions and node links go (``doc_freq`` is recounted
        from the links left), the chunk ids leave every edge (an edge left
        with none goes), a touched node with no link and no edge left goes,
        the surviving nodes and edges are derived again from the assertions
        left (D32; a graph without assertions keeps its text), a node that
        had assertions and is kept only by another chunk's edge loses its
        description, and degrees are recounted. The caller holds the source lock and decides what
        becomes of the chunks' checkpoint rows.

        Args:
            cursor: Open cursor; the caller owns the transaction.
            source_id: The source.
            ids: The chunk ids.
            changed: Filled with the ``nodes`` and ``edges`` whose embedded
                text the derivation changed, for the caller to re-embed.

        Returns:
            ``{"nodes": n, "edges": n}``: how many nodes and edges were deleted.
        """
        cursor.execute(
            """
            DELETE FROM graph_assertions
            WHERE source_id = %s AND chunk_id = ANY(%s)
            RETURNING node_id, edge_id;
            """,
            (source_id, ids),
        )
        asserted_nodes, asserted_edges = set(), set()
        for node_id, edge_id in cursor.fetchall():
            if node_id is not None:
                asserted_nodes.add(str(node_id))
            if edge_id is not None:
                asserted_edges.add(str(edge_id))
        cursor.execute(
            """
            DELETE FROM graph_node_chunks
            WHERE source_id = %s AND chunk_id = ANY(%s)
            RETURNING node_id;
            """,
            (source_id, ids),
        )
        touched = {str(row[0]) for row in cursor.fetchall()}
        GraphStore._recount_doc_freq(cursor, source_id, list(touched))
        cursor.execute(
            """
            UPDATE graph_edges
            SET source_chunk_ids = (
                SELECT COALESCE(jsonb_agg(t.v ORDER BY t.ord), '[]'::jsonb)
                FROM jsonb_array_elements(source_chunk_ids)
                     WITH ORDINALITY AS t(v, ord)
                WHERE NOT (t.v #>> '{}' = ANY(%s))
            )
            WHERE source_id = %s
              AND jsonb_typeof(source_chunk_ids) = 'array'
              AND EXISTS (
                  SELECT 1 FROM jsonb_array_elements(source_chunk_ids) AS s(v)
                  WHERE s.v #>> '{}' = ANY(%s)
              )
            RETURNING id;
            """,
            (ids, source_id, ids),
        )
        stripped = [str(row[0]) for row in cursor.fetchall()]
        cursor.execute(
            """
            DELETE FROM graph_edges
            WHERE source_id = %s AND id = ANY(%s::uuid[])
              AND source_chunk_ids = '[]'::jsonb
            RETURNING src_node_id, dst_node_id;
            """,
            (source_id, stripped),
        )
        deleted_edges = cursor.fetchall()
        endpoints = {str(node) for row in deleted_edges for node in row if node is not None}
        candidates = list(touched | endpoints)
        cursor.execute(
            """
            DELETE FROM graph_nodes n
            WHERE n.source_id = %s AND n.id = ANY(%s::uuid[])
              AND NOT EXISTS (
                  SELECT 1 FROM graph_node_chunks c
                  WHERE c.source_id = n.source_id AND c.node_id = n.id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM graph_edges e
                  WHERE e.source_id = n.source_id
                    AND (e.src_node_id = n.id OR e.dst_node_id = n.id)
              )
            RETURNING n.id;
            """,
            (source_id, candidates),
        )
        nodes_deleted = len(cursor.fetchall())
        changed_nodes, changed_edges = GraphStore._derive_from_assertions(
            cursor, source_id, list(touched | asserted_nodes), list(set(stripped) | asserted_edges)
        )
        # A node only another chunk's relationship keeps (an endpoint that
        # chunk did not name as an entity) has nothing left to derive from:
        # what the deleted chunks said about it goes. A node with no assertion
        # ever (a graph built before them) is never in ``asserted_nodes``.
        if asserted_nodes:
            cursor.execute(
                """
                UPDATE graph_nodes n SET description = NULL
                WHERE n.source_id = %s AND n.id = ANY(%s::uuid[])
                  AND COALESCE(n.description, '') <> ''
                  AND NOT EXISTS (SELECT 1 FROM graph_assertions a WHERE a.source_id = n.source_id AND a.node_id = n.id)
                  AND NOT EXISTS (
                      SELECT 1 FROM graph_node_chunks c WHERE c.source_id = n.source_id AND c.node_id = n.id
                  )
                RETURNING n.id;
                """,
                (source_id, sorted(asserted_nodes)),
            )
            changed_nodes = list(dict.fromkeys(changed_nodes + [str(row[0]) for row in cursor.fetchall()]))
        if changed is not None:
            changed["nodes"] = changed_nodes
            changed["edges"] = changed_edges
        cursor.execute(
            """
            UPDATE graph_nodes n
            SET degree = (
                SELECT count(*) FROM graph_edges e
                WHERE e.source_id = n.source_id
                  AND (e.src_node_id = n.id OR e.dst_node_id = n.id)
            )
            WHERE n.source_id = %s AND n.id = ANY(%s::uuid[]);
            """,
            (source_id, list(endpoints)),
        )
        return {"nodes": nodes_deleted, "edges": len(deleted_edges)}

    def delete_chunks(self, source_id: str, chunk_ids: List[str]) -> Dict[str, int]:
        """Take deleted chunks' contributions out of a source's graph, with no LLM call.

        For a page removed or replaced on its own, so the rest of the graph
        stays and only new chunks need extracting. In one transaction the
        chunks' node links go (``doc_freq`` follows them), the chunk ids leave
        every edge (an edge left with none goes), a touched node with no link
        and no edge left goes, the nodes and edges left are derived again from
        their assertions (D32) and re-embedded, and degrees are recounted. A
        node or edge extracted before assertions existed keeps the deleted
        chunks' text; only a rebuild clears it (D40).

        Each chunk's ``graph_ingest_progress`` row becomes a ``deleted``
        tombstone, so a build that listed the chunk before it was deleted
        skips it (``apply_chunk``). Chunk ids are never reused (pgvector's
        serial ids, FAISS/Qdrant uuids, Mongo ObjectIds), and a full reset
        (``delete_by_source``) keeps the tombstones, since a build may outlive it.

        Args:
            source_id: The source.
            chunk_ids: Ids of the deleted chunks; unknown ones are ignored.

        Returns:
            ``{"nodes": n, "edges": n}``: how many nodes and edges were deleted.

        Raises:
            Exception: The underlying write failure, after a rollback.
        """
        ids = list(dict.fromkeys(str(chunk_id) for chunk_id in chunk_ids or []))
        if not ids:
            return {"nodes": 0, "edges": 0}
        self._ensure_tables_once()

        changed: Dict[str, List[str]] = {}

        def _write(conn):
            cursor = conn.cursor()
            try:
                # Not in the middle of a build's chunk, nor of another delete.
                _lock_source(cursor, source_id)
                result = self._take_out_chunks(cursor, source_id, ids, changed)
                # A tombstone per chunk rather than no row: a build that listed
                # the chunks before they were deleted skips them in apply_chunk.
                cursor.execute(
                    """
                    INSERT INTO graph_ingest_progress (source_id, chunk_id, status, deleted_at)
                    SELECT CAST(%s AS uuid), chunk_id, 'deleted', now() FROM unnest(%s::text[]) AS t(chunk_id)
                    ON CONFLICT (source_id, chunk_id) DO UPDATE SET status = 'deleted', deleted_at = now();
                    """,
                    (source_id, ids),
                )
                conn.commit()
                return result
            except Exception as e:
                _safe_rollback(conn)
                logging.error(f"Error deleting graph chunks: {e}")
                raise
            finally:
                cursor.close()

        result = self._write_with_reconnect(_write)
        self.refresh_embeddings(source_id, changed.get("nodes", []), changed.get("edges", []))
        return result

    def reset_chunks(self, source_id: str, chunk_ids: List[str]) -> Dict[str, int]:
        """Take changed chunks' contributions out of the graph and make them pending again.

        For a chunk whose text was edited in place: its entities and
        relationships come out as ``delete_chunks`` takes them out, but its
        checkpoint row is cleared rather than tombstoned, so the next
        extraction of the chunk (``extract_graph_for_source(chunk_ids=)``)
        writes it again from the new text. A ``deleted`` tombstone is kept.

        Args:
            source_id: The source.
            chunk_ids: Ids of the changed chunks.

        Returns:
            ``{"nodes": n, "edges": n}``: how many nodes and edges were deleted.

        Raises:
            Exception: The underlying write failure, after a rollback.
        """
        ids = list(dict.fromkeys(str(chunk_id) for chunk_id in chunk_ids or []))
        if not ids:
            return {"nodes": 0, "edges": 0}
        self._ensure_tables_once()

        changed: Dict[str, List[str]] = {}

        def _write(conn):
            cursor = conn.cursor()
            try:
                _lock_source(cursor, source_id)
                result = self._take_out_chunks(cursor, source_id, ids, changed)
                cursor.execute(
                    """
                    DELETE FROM graph_ingest_progress
                    WHERE source_id = %s AND chunk_id = ANY(%s)
                      AND status IS DISTINCT FROM 'deleted';
                    """,
                    (source_id, ids),
                )
                conn.commit()
                return result
            except Exception as e:
                _safe_rollback(conn)
                logging.error(f"Error resetting graph chunks: {e}")
                raise
            finally:
                cursor.close()

        result = self._write_with_reconnect(_write)
        self.refresh_embeddings(source_id, changed.get("nodes", []), changed.get("edges", []))
        return result

    def refresh_embeddings(
        self, source_id: str, node_ids: List[str], edge_ids: List[str], embedding=None
    ) -> None:
        """Re-embed nodes and edges from the text they hold now, in batches, best effort.

        For a build's ``apply_chunk`` ``stale`` ids: one pass at the end of
        the build rather than one per chunk, so an entity many chunks
        describe is embedded again once. Also for what ``delete_chunks`` and
        ``reset_chunks`` changed, which on a large page is more than one
        embedding request may carry.

        Args:
            source_id: The source.
            node_ids: Nodes to re-embed.
            edge_ids: Edges to re-embed.
            embedding: The embeddings model; the configured one when omitted.
        """
        nodes, edges = sorted(set(node_ids or [])), sorted(set(edge_ids or []))
        size = REFRESH_EMBEDDINGS_BATCH
        for start in range(0, max(len(nodes), len(edges)), size):
            self._refresh_embeddings(
                source_id, nodes[start:start + size], edges[start:start + size], embedding=embedding
            )

    def _refresh_embeddings(
        self, source_id: str, node_ids: List[str], edge_ids: List[str], embedding=None
    ) -> None:
        """Re-embed nodes and edges whose derived text changed, best effort.

        A node's vector is taken from ``name (type): description`` and an
        edge's from the sentence it asserts (extraction's ``_seed_text`` and
        ``_fact_text``), so text a deletion took out of them must leave their
        vectors too, or retrieval keeps matching the deleted claim. One batched
        embedding call, after the graph change committed; a failure is logged
        and leaves the old vectors.

        No lock is held while the model embeds, so each vector is written only
        if its row still holds the text it was computed from: a row another
        writer changed meanwhile (an extraction, a later deletion) keeps the
        vector that writer gives it.

        Args:
            source_id: The source.
            node_ids: Nodes to re-embed.
            edge_ids: Edges to re-embed.
            embedding: The embeddings model; the configured one when omitted.
        """
        if not node_ids and not edge_ids:
            return
        try:
            from docsgpt.graphrag.extraction import _fact_text, _seed_text
            from docsgpt.vectorstore.base import get_embeddings

            conn = self._get_connection()
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT id, name, type, description FROM graph_nodes "
                    "WHERE source_id = %s AND id = ANY(%s::uuid[]);",
                    (source_id, list(node_ids)),
                )
                nodes = [
                    (str(row[0]), _seed_text({"name": row[1], "type": row[2], "description": row[3]}), row[1:])
                    for row in cursor.fetchall()
                ]
                cursor.execute(
                    "SELECT e.id, s.name, d.name, e.type, e.description FROM graph_edges e "
                    "JOIN graph_nodes s ON s.id = e.src_node_id JOIN graph_nodes d ON d.id = e.dst_node_id "
                    "WHERE e.source_id = %s AND e.id = ANY(%s::uuid[]);",
                    (source_id, list(edge_ids)),
                )
                edges = [
                    (str(row[0]), _fact_text({"source": row[1], "target": row[2], "type": row[3],
                                              "description": row[4]}), row[1:])
                    for row in cursor.fetchall()
                ]
            conn.rollback()
            nodes = [row for row in nodes if row[1]]
            edges = [row for row in edges if row[1]]
            if not nodes and not edges:
                return
            vectors = (embedding or get_embeddings()).embed_documents([text for _, text, _ in nodes + edges])

            # Each write names the columns its text was built from, as read.
            node_write = (
                "UPDATE graph_nodes SET name_embedding = %s::vector WHERE source_id = %s AND id = %s "
                "AND name IS NOT DISTINCT FROM %s AND type IS NOT DISTINCT FROM %s "
                "AND description IS NOT DISTINCT FROM %s;"
            )
            edge_write = (
                "UPDATE graph_edges e SET fact_embedding = %s::vector FROM graph_nodes s, graph_nodes d "
                "WHERE e.source_id = %s AND e.id = %s AND s.id = e.src_node_id AND d.id = e.dst_node_id "
                "AND s.name IS NOT DISTINCT FROM %s AND d.name IS NOT DISTINCT FROM %s "
                "AND e.type IS NOT DISTINCT FROM %s AND e.description IS NOT DISTINCT FROM %s;"
            )
            updates = (
                (node_write, nodes, vectors[: len(nodes)]),
                (edge_write, edges, vectors[len(nodes):]),
            )

            def _write(conn):
                with conn.cursor() as cursor:
                    # Its row locks would otherwise meet a source delete's cascade in the other order.
                    _lock_source(cursor, source_id)
                    for statement, rows, row_vectors in updates:
                        if not rows:
                            continue
                        cursor.executemany(
                            statement,
                            [(vector, source_id, row_id, *read)
                             for (row_id, _, read), vector in zip(rows, row_vectors)],
                        )
                conn.commit()

            self._write_with_reconnect(_write)
        except Exception as exc:  # noqa: BLE001 - the graph change stands; only the vectors lag
            logging.warning("Could not re-embed the graph of source %s after a change: %s", source_id, exc)
            if self._connection is not None:
                _safe_rollback(self._connection)

    def pending_chunks(self, source_id: str, all_chunk_ids: List[str]) -> List[str]:
        """Chunk ids from ``all_chunk_ids`` not yet marked ``done`` (nor deleted) for the source."""
        if not all_chunk_ids:
            return []
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                SELECT chunk_id FROM graph_ingest_progress
                WHERE source_id = %s AND status IN ('done', 'deleted');
                """,
                (source_id,),
            )
            done = {row[0] for row in cursor.fetchall()}
            return [str(c) for c in all_chunk_ids if str(c) not in done]
        except Exception as e:
            logging.error(f"Error getting pending chunks: {e}")
            return [str(c) for c in all_chunk_ids]
        finally:
            cursor.close()
            conn.rollback()

    def get_progress(self, source_id: str) -> Dict[str, str]:
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                "SELECT chunk_id, status FROM graph_ingest_progress "
                "WHERE source_id = %s;",
                (source_id,),
            )
            return {row[0]: row[1] for row in cursor.fetchall()}
        except Exception as e:
            logging.error(f"Error getting progress: {e}")
            return {}
        finally:
            cursor.close()
            conn.rollback()

    def checkpoint(self, source_id: str) -> List[Dict[str, Any]]:
        """Every extraction checkpoint row of a source, with what each chunk was extracted from.

        Unlike ``get_progress`` a failed read raises: a sync deciding what to
        keep must not mistake an unreadable checkpoint for an empty graph.

        Returns:
            ``{chunk_id, status, content_hash, extraction_key}`` dicts.
        """
        self._ensure_tables_once()
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                "SELECT chunk_id, status, content_hash, extraction_key FROM graph_ingest_progress "
                "WHERE source_id = %s;",
                (source_id,),
            )
            return [
                {"chunk_id": row[0], "status": row[1], "content_hash": row[2], "extraction_key": row[3]}
                for row in cursor.fetchall()
            ]
        finally:
            cursor.close()
            conn.rollback()

    def delete_by_source(self, source_id: str, keep_tombstones: bool = True):
        """Remove every graph row for a source (no FK cascade across clusters).

        By default the ``deleted`` tombstones stay: an extraction that listed
        a chunk before a page change deleted it may still be running past the
        reset, and must not write the chunk back. Chunk ids are never reused,
        so a tombstone never hides a chunk of the rebuilt index.

        Args:
            source_id: The source.
            keep_tombstones: False when the source itself is gone: its
                tombstones go too. Whatever a build still running writes
                afterwards is an orphan the sweep removes.
        """
        self._ensure_tables_once()
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            # A reset while a build is still writing must not land in the
            # middle of one of its chunks.
            _lock_source(cursor, source_id)
            every_row = "DELETE FROM {} WHERE source_id = %s;"
            for table, statement in (
                ("graph_assertions", every_row),
                ("graph_node_chunks", every_row),
                ("graph_edges", every_row),
                ("graph_nodes", every_row),
                ("graph_pending_chunk_remaps", every_row),
                (
                    "graph_ingest_progress",
                    every_row if not keep_tombstones
                    else "DELETE FROM {} WHERE source_id = %s AND status IS DISTINCT FROM 'deleted';",
                ),
            ):
                cursor.execute(
                    sql.SQL(statement).format(sql.Identifier(table)),
                    (source_id,),
                )
            conn.commit()
        except Exception as e:
            conn.rollback()
            logging.error(f"Error deleting graph by source: {e}")
            raise
        finally:
            cursor.close()

    def source_ids(self) -> List[str]:
        """Every source id that has a row in any graph table, tombstones included.

        Returns:
            The ids, as strings.
        """
        self._ensure_tables_once()
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                sql.SQL(" UNION ").join(
                    sql.SQL("SELECT DISTINCT source_id FROM {}").format(sql.Identifier(table))
                    for table in _GRAPH_TABLES
                )
            )
            return [str(row[0]) for row in cursor.fetchall()]
        finally:
            cursor.close()
            conn.rollback()

    def prune_tombstones(self, older_than_days: int) -> int:
        """Delete ``deleted`` tombstones older than ``older_than_days``.

        A tombstone only has to outlive a build that listed its chunk before
        the chunk was deleted. One written before ``deleted_at`` was recorded
        has no age: it is stamped now and pruned once it is old enough.

        Args:
            older_than_days: How old a tombstone must be to go.

        Returns:
            How many were deleted.
        """
        self._ensure_tables_once()

        def _write(conn):
            cursor = conn.cursor()
            try:
                cursor.execute(
                    "UPDATE graph_ingest_progress SET deleted_at = now() "
                    "WHERE status = 'deleted' AND deleted_at IS NULL;"
                )
                cursor.execute(
                    "DELETE FROM graph_ingest_progress "
                    "WHERE status = 'deleted' AND deleted_at < now() - make_interval(days => %s);",
                    (int(older_than_days),),
                )
                deleted = cursor.rowcount
                conn.commit()
                return deleted
            except Exception:
                _safe_rollback(conn)
                raise
            finally:
                cursor.close()

        return self._write_with_reconnect(_write)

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
            getattr(self, "_connection_string", ""),
            conn,
            getattr(self, "_pooled", False),
        )

    def __del__(self):
        """Release the connection when the object is destroyed. Never raises."""
        try:
            self.close()
        except Exception:
            # Interpreter teardown can null out module globals; never raise here.
            pass

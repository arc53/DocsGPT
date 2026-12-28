"""OceanBase vector and full-text search using pyobvector and the MySQL protocol."""

from __future__ import annotations

import os
import re
from collections.abc import Collection, Iterable, Sequence
from functools import cached_property, lru_cache
from typing import Any
from urllib.parse import unquote
from uuid import uuid4

from sqlalchemy import (
    JSON,
    Column,
    MetaData,
    String,
    Table,
    Text,
    bindparam,
    create_engine,
    func,
    select,
    text,
)
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import ArgumentError, OperationalError

from docsgpt.core.optional_deps import require
from docsgpt.core.settings import settings
from docsgpt.vectorstore.base import BaseVectorStore
from docsgpt.vectorstore.document_class import Document


@lru_cache(maxsize=4)
def _engine(uri: str, pid: int) -> Engine:
    """Share a pool between sources in one process. Forked workers open their own pool."""
    hint = "OCEANBASE_URI requires mysql://user:password@host:port/database"
    try:
        url = make_url(uri)
    except (ArgumentError, ValueError):
        raise ValueError(hint) from None
    database = unquote(url.database or "")
    if (
        url.drivername not in {"mysql", "mysql+pymysql"}
        or not all((url.username, url.host, url.port, database))
        or not 0 < url.port <= 65535
        or "/" in database
    ):
        raise ValueError(hint)
    return create_engine(
        url.set(drivername="mysql+pymysql", database=database), pool_pre_ping=True, hide_parameters=True
    )


class OceanBaseStore(BaseVectorStore):
    """Keep source-scoped chunks in a shared OceanBase MySQL-mode table."""

    _switch_table = "set OCEANBASE_TABLE_NAME on the API and worker to an unused table name and restart both"
    _rebuild_sources = (
        "Add uploaded files as new sources, restore saved chunk edits and attach the new "
        "sources to their agents. For website, connector and wiki rebuilds, see "
        "https://docs.docsgpt.cloud/Deploying/Vector-Stores#rebuild-sources-after-a-model-change"
    )
    reingest_hint = (
        "Save any manual chunk edits first. For the same width, keep the current table. "
        f"If the width changes, {_switch_table}. {_rebuild_sources}"
    )
    score_kind = "cosine_similarity"
    _capabilities = frozenset(
        {"score_threshold", "keyword_search", "stable_chunk_ids", "filtered_search", "metadata_rewrite"}
    )

    def __init__(
        self,
        source_id: str,
        embeddings_key: str | None = None,
        connection_string: str | None = None,
    ) -> None:
        """Open a source using the configured database. The first write creates the table."""
        super().__init__()
        self._source = str(source_id or "").removeprefix("docsgpt/indexes/").rstrip("/")
        if not self._source:
            raise ValueError("OceanBase requires a source id")
        uri = connection_string or settings.OCEANBASE_URI
        if not uri:
            raise ValueError("Set OCEANBASE_URI when using VECTOR_STORE=oceanbase")
        table_name = settings.OCEANBASE_TABLE_NAME.strip()
        if not table_name:
            raise ValueError("Set OCEANBASE_TABLE_NAME to a non-empty table name")
        self._sdk = require("pyobvector", "VECTOR_STORE=oceanbase")
        self._db = _engine(uri, os.getpid())
        self._embeddings_key = embeddings_key
        self._stored_dimension: int | None = None
        self._table = Table(
            table_name,
            MetaData(),
            Column("source_id", String),
            Column("id", String),
            Column("content", Text),
            Column("metadata", JSON),
            Column("embedding", self._sdk.VECTOR()),
            quote=True,
        )

    @cached_property
    def _embeddings(self) -> Any:
        """Resolve embeddings only for an operation that needs them."""
        return self._get_embeddings(settings.EMBEDDINGS_NAME, self._embeddings_key)

    def _table_dimension(self) -> int | None:
        """Read the declared vector width, caching it only once the shared table exists."""
        if self._stored_dimension is None:
            with self._db.connect() as conn:
                column_type = conn.execute(
                    text(
                        "SELECT COLUMN_TYPE FROM information_schema.COLUMNS "
                        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :name AND COLUMN_NAME = 'embedding'"
                    ),
                    {"name": self._table.name},
                ).scalar_one_or_none()
            if column_type is not None:
                match = re.fullmatch(r"vector\((\d+)\)", column_type, re.IGNORECASE)
                if not match:
                    raise ValueError(f"Expected VECTOR(n) for {self._table.name}.embedding, found {column_type}")
                self._stored_dimension = int(match[1])
        return self._stored_dimension

    def _check_dimension(self, dimension: int) -> None:
        """Reject an incompatible vector before issuing a search or modifying any rows."""
        stored = self._table_dimension()
        if stored is None:
            raise RuntimeError(f"OceanBase table {self._table.name} has no embedding column")
        if stored != dimension:
            raise ValueError(
                f"OceanBase table {self._table.name} expects {stored}-dimensional vectors, "
                f"but the supplied vector has {dimension} dimensions. Save any manual chunk edits first, "
                f"then {self._switch_table}. {self._rebuild_sources}"
            )

    def _ensure_table(self, dimension: int) -> None:
        """Atomically create the table and both indexes at the width of the first batch."""
        if self._table_dimension() is not None:
            return
        with self._db.begin() as conn:
            table_name = conn.dialect.identifier_preparer.format_table(self._table)
            conn.exec_driver_sql(f"""
                CREATE TABLE IF NOT EXISTS {table_name} (
                    source_id VARCHAR(255) COLLATE utf8mb4_bin NOT NULL,
                    id VARCHAR(255) COLLATE utf8mb4_bin NOT NULL,
                    content LONGTEXT NOT NULL, metadata JSON NOT NULL, embedding VECTOR({dimension}) NOT NULL,
                    PRIMARY KEY (source_id, id),
                    VECTOR INDEX embedding_idx (embedding) WITH (distance=cosine, type=hnsw),
                    FULLTEXT INDEX content_idx (content) WITH PARSER beng
                ) DEFAULT CHARSET=utf8mb4
            """)

    def _scope(self, doc_ids: Collection[str] | None = None) -> Any:
        """Restrict an operation to this source and optionally its named documents."""
        scope = self._table.c.source_id == self._source
        if doc_ids is not None:
            scope &= self._table.c.metadata["doc_id"].as_string().in_(doc_ids)
        return scope

    def add_texts(
        self,
        texts: Iterable[str],
        metadatas: Sequence[dict] | None = None,
        *,
        ids: Sequence[str] | None = None,
        **kwargs: Any,
    ) -> list[str]:
        """Embed and insert one atomic batch, preserving caller IDs and metadata."""
        chunks = list(texts)
        metadata = metadatas if metadatas is not None else [{} for _ in chunks]
        keys = [str(key) for key in ids] if ids is not None else [str(uuid4()) for _ in chunks]
        if len(metadata) != len(chunks) or len(keys) != len(chunks):
            raise ValueError("texts, metadatas and ids must have the same length")
        if not chunks:
            return []
        vectors = self._embeddings.embed_documents(chunks)
        rows = [
            dict(
                id=key,
                source_id=self._source,
                content=chunk,
                embedding=vector,
                metadata={**(meta or {}), "source_id": self._source},
            )
            for key, chunk, meta, vector in zip(keys, chunks, metadata, vectors, strict=True)
        ]
        self._ensure_table(len(rows[0]["embedding"]))
        # Another source may have won CREATE TABLE IF NOT EXISTS at a different width.
        for row in rows:
            self._check_dimension(len(row["embedding"]))
        with self._db.begin() as conn:
            conn.execute(self._table.insert(), rows)
        return keys

    def add_chunk(self, text: str, metadata: dict | None = None) -> str:
        """Store one chunk and return its ID."""
        return self.add_texts([text], [metadata or {}])[0]

    def add_chunks(self, texts: list[str], metadatas: list[dict] | None = None) -> list[str]:
        """Insert the whole batch in the same transaction."""
        return self.add_texts(texts, metadatas)

    def search_with_scores(
        self,
        question: str,
        k: int = 2,
        *,
        query_vector: Sequence[float] | None = None,
        score_threshold: float | None = None,
        doc_ids: Collection[str] | None = None,
        **kwargs: Any,
    ) -> list[tuple[Document, float]]:
        """Return the closest chunks in this source with higher-is-better cosine scores."""
        if k <= 0 or (doc_ids is not None and not doc_ids) or self._table_dimension() is None:
            return []
        vector = self._embeddings.embed_query(question) if query_vector is None else query_vector
        self._check_dimension(len(vector))
        c = self._table.c
        distance = func.cosine_distance(c.embedding, bindparam("query_vector", type_=c.embedding.type))
        stmt = select(c.id, c.content, c.metadata, distance).where(self._scope(doc_ids)).order_by(distance)
        # Resolve document-scoped top-k exactly, even when a document has few chunks.
        stmt = stmt.limit(k) if doc_ids is not None else stmt.suffix_with(text("APPROXIMATE LIMIT :k"))
        with self._db.connect() as conn:
            rows = conn.execute(stmt, {"query_vector": vector, "k": k})
            return [
                (Document(body, meta, key), 1.0 - dist)
                for key, body, meta, dist in rows
                if dist is not None and (score_threshold is None or 1.0 - dist >= score_threshold)
            ]

    def keyword_search(self, question: str, k: int = 10, doc_ids: Collection[str] | None = None) -> list[Document]:
        """Rank the source's matching chunks using the OceanBase full-text index."""
        if k <= 0 or not question.strip() or (doc_ids is not None and not doc_ids) or self._table_dimension() is None:
            return []
        c = self._table.c
        rank = self._sdk.MatchAgainst(question, c.content)
        stmt = select(c.id, c.content, c.metadata).where(self._scope(doc_ids), rank > 0).order_by(rank.desc()).limit(k)
        with self._db.connect() as conn:
            return [Document(body, meta, key) for key, body, meta in conn.execute(stmt)]

    def count_chunks(self) -> int:
        """Count this source's rows for ingest checks without loading chunk contents."""
        if self._table_dimension() is None:
            return 0
        stmt = select(func.count()).select_from(self._table).where(self._scope())
        with self._db.connect() as conn:
            return conn.execute(stmt).scalar_one()

    def _scan_chunks(self) -> list[dict]:
        """List chunk IDs, texts and metadata in this source, propagating database errors."""
        if self._table_dimension() is None:
            return []
        c = self._table.c
        stmt = select(c.id.label("doc_id"), c.content.label("text"), c.metadata).where(self._scope()).order_by(c.id)
        with self._db.connect() as conn:
            return [dict(row) for row in conn.execute(stmt).mappings()]

    def update_chunk(self, chunk_id: str, text: str, metadata: dict) -> str:
        """Replace a chunk in place, failing if the source does not own it."""
        [vector] = self._embeddings.embed_documents([text])
        self._check_dimension(len(vector))
        stmt = (
            self._table.update()
            .where(self._scope(), self._table.c.id == chunk_id)
            .values(
                content=text,
                embedding=vector,
                metadata={**metadata, "source_id": self._source},
            )
        )
        with self._db.begin() as conn:
            if not conn.execute(stmt).rowcount:
                raise RuntimeError("OceanBase chunk does not exist in this source")
        return chunk_id

    def update_chunks_metadata(self, updates: dict[str, dict]) -> int:
        """Replace metadata on existing rows without embedding the chunks again."""
        if not updates or self._table_dimension() is None:
            return 0
        stmt = (
            self._table.update()
            .where(self._scope(), self._table.c.id == bindparam("chunk_id"))
            .values(
                metadata=bindparam("new_metadata", type_=JSON),
            )
        )
        rows = [{"chunk_id": key, "new_metadata": {**meta, "source_id": self._source}} for key, meta in updates.items()]
        with self._db.begin() as conn:
            return conn.execute(stmt, rows).rowcount

    def clear_parent_text(self, chunk_ids: Iterable[str]) -> list[tuple[str, str]]:
        """Remove parent windows without changing chunk IDs or embedding again."""
        ids = list(chunk_ids)
        if ids and self._table_dimension() is not None:
            stmt = (
                self._table.update()
                .where(self._scope(), self._table.c.id.in_(ids))
                .values(
                    metadata=func.json_remove(self._table.c.metadata, "$.parent_text"),
                )
            )
            with self._db.begin() as conn:
                conn.execute(stmt)
        return []

    def _delete(self, *conditions: Any) -> int:
        """Delete matching rows within the source and report the affected row count."""
        if self._table_dimension() is None:
            return 0
        with self._db.begin() as conn:
            return conn.execute(self._table.delete().where(self._scope(), *conditions)).rowcount

    def delete_chunks(self, chunk_ids: Iterable[str]) -> int:
        """Delete only the supplied IDs belonging to this source."""
        ids = list(chunk_ids)
        return self._delete(self._table.c.id.in_(ids)) if ids else 0

    def delete_chunks_by_source_path(self, path: str) -> int:
        """Delete this source's chunks whose metadata names the exact path."""
        return self._delete(self._table.c.metadata["source"].as_string() == path)

    def delete_index(self) -> None:
        """Clear this source while retaining other sources and the shared indexes."""
        self.purge_index(batch_size=5_000)

    def purge_index(self, batch_size: int = 1000) -> int:
        """Delete this source in short transactions to avoid OceanBase's statement timeout.

        Args:
            batch_size: Maximum number of chunks to delete in one transaction.

        Returns:
            The number of chunks deleted by this call.
        """
        if self._table_dimension() is None:
            return 0
        size = max(1, int(batch_size))
        stmt = self._table.delete().where(self._scope())
        total = 0
        while True:
            with self._db.begin() as conn:
                try:
                    deleted = conn.execute(stmt.with_dialect_options(mysql_limit=size)).rowcount
                except OperationalError as exc:
                    # A full-text index can make even 5,000 rows exceed ob_query_timeout.
                    if size == 1 or exc.orig.args[:1] != (4012,):
                        raise
                    conn.rollback()
                    size //= 2
                    continue
            total += deleted
            if deleted < size:
                return total

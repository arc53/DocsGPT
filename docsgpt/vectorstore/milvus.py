import logging
import os
import uuid
from contextlib import contextmanager
from typing import Any, Dict, Iterable, List, Optional, Tuple

from docsgpt.core.optional_deps import require
from docsgpt.core.settings import settings
from docsgpt.vectorstore.base import BaseVectorStore
from docsgpt.vectorstore.document_class import Document


@contextmanager
def _without_milvus_uri_env():
    """Hide ``MILVUS_URI`` from pymilvus while it is imported.

    pymilvus reads the ``MILVUS_URI`` environment variable at import time and
    rejects anything that is not an ``http[s]://`` URL. DocsGPT's setting of
    the same name defaults to a Milvus Lite file path, and ``load_dotenv``
    puts it on the environment — so an unguarded import raises before the
    store can pass its own ``uri``. The value is restored immediately after.
    """
    sentinel = object()
    previous = os.environ.pop("MILVUS_URI", sentinel)
    try:
        yield
    finally:
        if previous is not sentinel:
            os.environ["MILVUS_URI"] = previous


#: The ``text`` field's ``max_length``: Milvus' VARCHAR ceiling, counted here in
#: UTF-8 bytes (never more than the characters Milvus may count instead).
TEXT_MAX_BYTES = 65535


def _split_text(text: str, limit: int = TEXT_MAX_BYTES) -> List[str]:
    """Cut ``text`` into pieces of at most ``limit`` UTF-8 bytes, on character boundaries.

    Args:
        text: The chunk text.
        limit: The most bytes a piece may hold.

    Returns:
        ``[text]`` when it fits, else its consecutive pieces; joined, they are ``text``.
    """
    data = text.encode("utf-8")
    if len(data) <= limit:
        return [text]
    pieces, start = [], 0
    while start < len(data):
        end = min(start + limit, len(data))
        while end < len(data) and (data[end] & 0xC0) == 0x80:
            end -= 1  # not inside a multi-byte character
        pieces.append(data[start:end].decode("utf-8"))
        start = end
    return pieces


def _quote(value: str) -> str:
    """A Milvus expression string literal for ``value``, its backslashes and quotes escaped."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


class MilvusStore(BaseVectorStore):
    """Vector store backed by Milvus through the native ``pymilvus`` client.

    Defaults to Milvus Lite (a local file at ``MILVUS_URI``); point
    ``MILVUS_URI`` at a server URL to use a full deployment. Rows carry an
    indexed ``source_id`` so one collection can hold many sources.
    """

    score_kind = "cosine_similarity"

    tier = "basic"
    _capabilities = frozenset({"score_threshold"})

    def __init__(self, source_id: str = "", embeddings_key: Optional[str] = None):
        super().__init__()
        with _without_milvus_uri_env():
            pymilvus = require("pymilvus", "VECTOR_STORE=milvus")
        DataType, MilvusClient = pymilvus.DataType, pymilvus.MilvusClient

        self._DataType = DataType
        self._source_id = str(source_id).replace("docsgpt/indexes/", "").rstrip("/")
        self._collection = settings.MILVUS_COLLECTION_NAME
        self._embeddings = self._get_embeddings(settings.EMBEDDINGS_NAME, embeddings_key)
        self._client = MilvusClient(
            uri=settings.MILVUS_URI, token=settings.MILVUS_TOKEN or ""
        )
        self._ensure_collection()

    @property
    def _filter(self) -> str:
        """Boolean expression scoping every read to this source."""
        return f"source_id == {_quote(self._source_id)}"

    def _dimension(self) -> int:
        """Resolve the embedding width, probing the model when unset."""
        dimension = getattr(self._embeddings, "dimension", None)
        if not dimension:
            dimension = len(self._embeddings.embed_query("dimension probe"))
        return dimension

    def _ensure_collection(self) -> None:
        """Create the collection, its vector index and the source_id index."""
        if self._client.has_collection(self._collection):
            return
        DataType = self._DataType
        schema = self._client.create_schema(auto_id=False, enable_dynamic_field=True)
        schema.add_field("id", DataType.VARCHAR, is_primary=True, max_length=64)
        schema.add_field("vector", DataType.FLOAT_VECTOR, dim=self._dimension())
        schema.add_field("text", DataType.VARCHAR, max_length=TEXT_MAX_BYTES)
        schema.add_field("source_id", DataType.VARCHAR, max_length=512)
        schema.add_field("metadata", DataType.JSON, nullable=True)

        index_params = self._client.prepare_index_params()
        index_params.add_index(
            field_name="vector", index_type="AUTOINDEX", metric_type="COSINE"
        )
        try:
            self._client.create_collection(
                collection_name=self._collection,
                schema=schema,
                index_params=index_params,
            )
        except Exception as e:
            # A concurrent worker may have created it first.
            if "already exist" not in str(e).lower():
                raise

    @staticmethod
    def _to_document(row: Dict[str, Any]) -> Document:
        row = row or {}
        return Document(
            page_content=row.get("text") or "",
            metadata=row.get("metadata") or {},
        )

    def search_with_scores(
        self,
        question: str,
        k: int = 2,
        *args,
        score_threshold: Optional[float] = None,
        query_vector: Optional[List[float]] = None,
        **kwargs,
    ) -> List[Tuple[Document, float]]:
        """Search, pairing each hit with its cosine similarity.

        Args:
            query_vector: Precomputed embedding of ``question``; when given the
                store skips embedding the query itself.
        """
        if query_vector is None:
            query_vector = self._embeddings.embed_query(question)
        results = self._client.search(
            collection_name=self._collection,
            data=[query_vector],
            filter=self._filter,
            limit=k,
            output_fields=["text", "metadata"],
        )
        hits = results[0] if results else []
        out = []
        for hit in hits:
            score = hit.get("distance")
            if score_threshold is not None and score is not None and score < score_threshold:
                continue
            out.append((self._to_document(hit.get("entity") or {}), score))
        return out

    def add_texts(
        self,
        texts: List[str],
        metadatas: Optional[List[dict]] = None,
        *args,
        **kwargs,
    ) -> List[str]:
        """Embed and insert ``texts``, stamping each with the source id.

        A text over the ``text`` field's cap (:data:`TEXT_MAX_BYTES`) is
        stored as several rows, each with the text's metadata, instead of
        failing the whole insert.

        Returns:
            One id per row written: more than ``texts`` when one was split.
        """
        pieces: List[Tuple[str, Dict[str, Any]]] = []
        given = list(texts)
        if not given:
            return []
        for text, metadata in zip(given, list(metadatas or [{} for _ in given])):
            split = _split_text(text or "")
            if len(split) > 1:
                logging.warning(
                    "Splitting a %d-character chunk into %d rows to fit Milvus' text field", len(text), len(split)
                )
            pieces.extend((piece, metadata) for piece in split)
        texts = [piece for piece, _ in pieces]
        metadatas = [metadata for _, metadata in pieces]
        vectors = self._embeddings.embed_documents(texts)

        rows, ids = [], []
        for text, metadata, vector in zip(texts, metadatas, vectors):
            row_id = str(uuid.uuid4())
            row_metadata = dict(metadata or {})
            row_metadata["source_id"] = self._source_id
            ids.append(row_id)
            rows.append(
                {
                    "id": row_id,
                    "vector": vector,
                    "text": text,
                    "source_id": self._source_id,
                    "metadata": row_metadata,
                }
            )
        self._client.insert(collection_name=self._collection, data=rows)
        return ids

    def count_chunks(self) -> int:
        """Count the rows written so far, including writes from a worker that stopped."""
        rows = self._client.query(
            collection_name=self._collection, filter=self._filter,
            output_fields=["count(*)"], consistency_level="Strong",
        )
        return int(rows[0]["count(*)"])

    def rows_for(self, texts: List[str]) -> int:
        """How many rows (and ids) :meth:`add_texts` writes for ``texts``, counting each split text's pieces.

        Args:
            texts: The texts about to be added.

        Returns:
            The number of rows a complete write gives back.
        """
        return sum(len(_split_text(text or "")) for text in texts)

    def save_local(self, *args, **kwargs):
        """No-op: Milvus persists server-side."""
        pass

    def delete_index(self, *args, **kwargs):
        """Delete every row belonging to this source."""
        try:
            return self._client.delete(
                collection_name=self._collection, filter=self._filter
            )
        except Exception as e:
            logging.error("Error deleting index: %s", e, exc_info=True)
            return None

    def _scan_chunks(self) -> List[Dict[str, Any]]:
        """Every chunk of this source, as the last write or delete left it; a client error raises."""
        rows = self._client.query(
            collection_name=self._collection,
            filter=self._filter,
            output_fields=["id", "text", "metadata"],
            # The default (bounded) may miss the writes of the last seconds: a cleared source would still list chunks.
            consistency_level="Strong",
        )
        return [
            {
                "doc_id": row.get("id"),
                "text": row.get("text"),
                "metadata": row.get("metadata") or {},
            }
            for row in rows
        ]

    def add_chunk(self, text: str, metadata: Optional[Dict[str, Any]] = None) -> str:
        """Add one chunk and return its id.

        Raises:
            ValueError: The text is over the ``text`` field's cap; one chunk
                can't be split and still be one id.
        """
        if len((text or "").encode("utf-8")) > TEXT_MAX_BYTES:
            raise ValueError(f"Chunk text is over Milvus' {TEXT_MAX_BYTES:,}-byte text field")
        ids = self.add_texts([text], [metadata or {}])
        return ids[0]

    def clear_parent_text(self, chunk_ids: Iterable[str]) -> List[Tuple[str, str]]:
        """Remove the parent window from this source's chunks, keeping their stored vectors and ids.

        Each row is read with its vector and upserted without ``parent_text``,
        so nothing is embedded again (the base fallback would re-embed with
        the current model, under new ids).

        Args:
            chunk_ids: Ids of the chunks to clear; other sources' are skipped.

        Returns:
            ``(id, id)`` for each chunk that held a parent window.

        Raises:
            RuntimeError: Milvus reported an incomplete upsert.
        """
        ids = list(dict.fromkeys(str(chunk_id) for chunk_id in chunk_ids))
        if not ids:
            return []
        rows = self._client.query(
            collection_name=self._collection,
            filter=self._ids_filter(ids),
            output_fields=["id", "text", "vector", "source_id", "metadata"],
        )
        updates = []
        for row in rows:
            metadata = dict(row.get("metadata") or {})
            if metadata.get("source_id") != self._source_id or not metadata.get("parent_text"):
                continue
            metadata.pop("parent_text", None)
            updates.append({**row, "metadata": metadata})
        if updates:
            result = self._client.upsert(collection_name=self._collection, data=updates)
            if isinstance(result, dict):
                status = result.get("status") or {}
                error_code = status.get("error_code") if isinstance(status, dict) else None
                count = result.get("upsert_count")
                if error_code not in (None, 0, "0", "Success") or count not in (None, len(updates)):
                    raise RuntimeError("Milvus parent metadata update was incomplete")
        return [(str(row["id"]), str(row["id"])) for row in updates]

    def delete_chunks(self, chunk_ids: Iterable[str]) -> int:
        """Delete several of this source's chunks in one call.

        The collection holds every source, so an id alone could name another
        source's row: the rows are looked up and deleted with this source's
        filter, and only the ones found are counted.

        Args:
            chunk_ids: Ids to delete; other sources' and missing ids are skipped.

        Returns:
            How many were deleted; 0 when the client failed (logged).
        """
        ids = list(dict.fromkeys(str(chunk_id) for chunk_id in chunk_ids))
        if not ids:
            return 0
        try:
            own = self._client.query(
                collection_name=self._collection, filter=self._ids_filter(ids), output_fields=["id"],
            )
            own_ids = list(dict.fromkeys(str(row.get("id")) for row in own if row.get("id") in ids))
            if not own_ids:
                return 0
            self._client.delete(collection_name=self._collection, filter=self._ids_filter(own_ids))
            return len(own_ids)
        except Exception as e:
            logging.error("Error deleting chunks: %s", e, exc_info=True)
            return 0

    def _ids_filter(self, ids: List[str]) -> str:
        """Boolean expression for this source's rows among ``ids``.

        Args:
            ids: Row ids, quoted and escaped into the expression.

        Returns:
            ``id in [...] and source_id == "..."``.
        """
        quoted = ", ".join(_quote(chunk_id) for chunk_id in ids)
        return f"id in [{quoted}] and {self._filter}"

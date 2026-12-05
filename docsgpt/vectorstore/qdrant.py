import logging
import uuid
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Tuple

from docsgpt.core.settings import settings
from docsgpt.vectorstore.base import BaseVectorStore
from docsgpt.vectorstore.document_class import Document


class QdrantStore(BaseVectorStore):
    """Vector store backed by Qdrant through the native ``qdrant-client``.

    Points carry a ``page_content`` payload plus a nested ``metadata`` object;
    every read is filtered to the store's ``source_id`` so one collection can
    hold many sources.
    """

    score_kind = "cosine_similarity"

    tier = "standard"
    _capabilities = frozenset({"stable_chunk_ids"})

    @classmethod
    def capabilities(cls, config: Any = None) -> FrozenSet[str]:
        """The declared capabilities, plus ``score_threshold`` when the collection's distance is cosine.

        Args:
            config: The settings to read ``QDRANT_DISTANCE_FUNC`` from; the app's when None.

        Returns:
            The store's capabilities.
        """
        distance = str(getattr(config or settings, "QDRANT_DISTANCE_FUNC", "") or "")
        if distance.lower() == "cosine":
            return cls._capabilities | {"score_threshold"}
        return cls._capabilities

    def __init__(self, source_id: str = "", embeddings_key: Optional[str] = None):
        super().__init__()
        from qdrant_client import QdrantClient, models

        self._models = models
        self._source_id = str(source_id).replace("docsgpt/indexes/", "").rstrip("/")
        self._collection = settings.QDRANT_COLLECTION_NAME
        self._embeddings = self._get_embeddings(settings.EMBEDDINGS_NAME, embeddings_key)

        self._filter = models.Filter(
            must=[
                models.FieldCondition(
                    key="metadata.source_id",
                    match=models.MatchValue(value=self._source_id),
                )
            ]
        )
        self._client = QdrantClient(**self._client_kwargs())
        self._ensure_collection()

    @staticmethod
    def _client_kwargs() -> Dict[str, Any]:
        """Build ``QdrantClient`` kwargs, dropping unset optional settings.

        ``location``, ``url`` and ``path`` are mutually exclusive in
        qdrant-client, so only the ones actually configured are passed.
        """
        kwargs: Dict[str, Any] = {
            "prefer_grpc": settings.QDRANT_PREFER_GRPC,
            "grpc_port": settings.QDRANT_GRPC_PORT,
        }
        optional = {
            "location": settings.QDRANT_LOCATION,
            "url": settings.QDRANT_URL,
            "host": settings.QDRANT_HOST,
            "port": settings.QDRANT_PORT,
            "https": settings.QDRANT_HTTPS,
            "api_key": settings.QDRANT_API_KEY,
            "prefix": settings.QDRANT_PREFIX,
            "timeout": settings.QDRANT_TIMEOUT,
            "path": settings.QDRANT_PATH,
        }
        kwargs.update({k: v for k, v in optional.items() if v is not None})
        return kwargs

    def _dimension(self) -> int:
        """Resolve the embedding width, probing the model when unset."""
        dimension = getattr(self._embeddings, "dimension", None)
        if not dimension:
            dimension = len(self._embeddings.embed_query("dimension probe"))
        return dimension

    def _ensure_collection(self) -> None:
        """Create the collection and the source_id payload index if missing."""
        models = self._models
        try:
            if not self._client.collection_exists(self._collection):
                self._client.create_collection(
                    collection_name=self._collection,
                    vectors_config=models.VectorParams(
                        size=self._dimension(),
                        distance=models.Distance[settings.QDRANT_DISTANCE_FUNC.upper()],
                    ),
                )
            self._client.create_payload_index(
                collection_name=self._collection,
                field_name="metadata.source_id",
                field_schema=models.PayloadSchemaType.KEYWORD,
            )
        except Exception as e:
            # A concurrent worker may have created either object first.
            if "already exists" not in str(e).lower():
                logging.warning("Qdrant collection setup: %s", e)

    @staticmethod
    def _to_document(payload: Dict[str, Any]) -> Document:
        payload = payload or {}
        return Document(
            page_content=payload.get("page_content", ""),
            metadata=payload.get("metadata") or {},
        )

    def search(self, question: str, k: int = 2, *args, **kwargs) -> List[Document]:
        """Return the ``k`` nearest chunks for ``question``."""
        return [doc for doc, _ in self.search_with_scores(question, k, *args, **kwargs)]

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
        hits = self._client.query_points(
            collection_name=self._collection,
            query=query_vector,
            query_filter=self._filter,
            limit=k,
            with_payload=True,
            score_threshold=score_threshold,
        ).points
        return [(self._to_document(hit.payload), hit.score) for hit in hits]

    def add_texts(
        self,
        texts: List[str],
        metadatas: Optional[List[dict]] = None,
        *args,
        **kwargs,
    ) -> List[str]:
        """Embed and upsert ``texts``, stamping each with the source id."""
        texts = list(texts)
        if not texts:
            return []
        metadatas = list(metadatas or [{} for _ in texts])
        vectors = self._embeddings.embed_documents(texts)

        points, ids = [], []
        for text, metadata, vector in zip(texts, metadatas, vectors):
            point_id = str(uuid.uuid4())
            payload_metadata = dict(metadata or {})
            payload_metadata["source_id"] = self._source_id
            ids.append(point_id)
            points.append(
                self._models.PointStruct(
                    id=point_id,
                    vector=vector,
                    payload={"page_content": text, "metadata": payload_metadata},
                )
            )
        self._client.upsert(collection_name=self._collection, points=points)
        return ids

    def save_local(self, *args, **kwargs):
        """No-op: Qdrant persists server-side."""
        pass

    def delete_index(self, *args, **kwargs):
        """Delete every point belonging to this source."""
        return self._client.delete(
            collection_name=self._collection,
            points_selector=self._models.FilterSelector(filter=self._filter),
        )

    def get_chunks(self) -> List[Dict[str, Any]]:
        """Return every chunk stored for this source."""
        try:
            return self._scan_chunks()
        except Exception as e:
            logging.error("Error getting chunks: %s", e, exc_info=True)
            return []

    def _scan_chunks(self) -> List[Dict[str, Any]]:
        """Every chunk of this source; a client error raises."""
        chunks: List[Dict[str, Any]] = []
        offset = None
        while True:
            records, offset = self._client.scroll(
                collection_name=self._collection,
                scroll_filter=self._filter,
                limit=100,
                with_payload=True,
                with_vectors=False,
                offset=offset,
            )
            for record in records:
                payload = record.payload or {}
                chunks.append(
                    {
                        "doc_id": str(record.id),
                        "text": payload.get("page_content"),
                        "metadata": payload.get("metadata") or {},
                    }
                )
            if offset is None:
                break
        return chunks

    def add_chunk(self, text: str, metadata: Optional[Dict[str, Any]] = None) -> str:
        """Add one chunk and return its id."""
        ids = self.add_texts([text], [metadata or {}])
        return ids[0]

    def update_chunk(self, chunk_id: str, text: str, metadata: Dict[str, Any]) -> str:
        """Overwrite a chunk's point in place, keeping its id.

        Upserting the same id replaces the vector and payload; ``scroll``
        orders by point id, so the chunk also keeps its place in
        :meth:`get_chunks`. The payload has the shape :meth:`add_texts` writes.

        Args:
            chunk_id: Id of the point to replace.
            text: The chunk's new text.
            metadata: The chunk's complete new metadata; ``source_id`` is
                stamped on it for source scoping.

        Returns:
            ``chunk_id``, unchanged.

        Raises:
            KeyError: If this source has no point with that id.
        """
        records = self._client.retrieve(
            collection_name=self._collection,
            ids=[chunk_id],
            with_payload=True,
            with_vectors=False,
        )
        payload = (records[0].payload or {}) if records else {}
        if (payload.get("metadata") or {}).get("source_id") != self._source_id:
            raise KeyError(f"Chunk {chunk_id} not found for source {self._source_id}")

        vector = self._embeddings.embed_documents([text])[0]
        payload_metadata = dict(metadata or {})
        payload_metadata["source_id"] = self._source_id
        self._client.upsert(
            collection_name=self._collection,
            points=[
                self._models.PointStruct(
                    id=chunk_id,
                    vector=vector,
                    payload={"page_content": text, "metadata": payload_metadata},
                )
            ],
        )
        return chunk_id

    def clear_parent_text(self, chunk_ids: Iterable[str]) -> List[Tuple[str, str]]:
        """Delete nested parent metadata from this source's points without embedding."""
        ids = list(dict.fromkeys(str(chunk_id) for chunk_id in chunk_ids))
        if not ids:
            return []
        records = self._client.retrieve(
            collection_name=self._collection,
            ids=ids,
            with_payload=True,
            with_vectors=False,
        )
        own_ids = [
            record.id
            for record in records
            if ((record.payload or {}).get("metadata") or {}).get("source_id") == self._source_id
        ]
        if own_ids:
            self._client.delete_payload(
                collection_name=self._collection,
                keys=["metadata.parent_text"],
                points=own_ids,
            )
        return [(str(chunk_id), str(chunk_id)) for chunk_id in own_ids]

    def delete_chunk(self, chunk_id: str) -> bool:
        """Delete one of this source's chunks by id.

        Returns:
            False when this source has no such chunk (another source's id
            included) or the delete failed (logged).
        """
        return self.delete_chunks([chunk_id]) == 1

    def delete_chunks(self, chunk_ids: Iterable[str]) -> int:
        """Delete several of this source's chunks in one call.

        The collection holds every source, so an id alone could name another
        source's point: only the ids whose point carries this source's id are
        deleted, and the delete itself is filtered on the source too.

        Args:
            chunk_ids: Ids to delete; other sources' and missing ids are skipped.

        Returns:
            How many were deleted; 0 when the client failed (logged).
        """
        ids = list(dict.fromkeys(str(chunk_id) for chunk_id in chunk_ids))
        if not ids:
            return 0
        models = self._models
        try:
            records = self._client.retrieve(
                collection_name=self._collection, ids=ids, with_payload=True, with_vectors=False,
            )
            own = [
                str(record.id) for record in records
                if ((record.payload or {}).get("metadata") or {}).get("source_id") == self._source_id
            ]
            if not own:
                return 0
            self._client.delete(
                collection_name=self._collection,
                points_selector=models.FilterSelector(
                    filter=models.Filter(must=[models.HasIdCondition(has_id=own), *self._filter.must]),
                ),
            )
            return len(own)
        except Exception as e:
            logging.error("Error deleting chunks: %s", e, exc_info=True)
            return 0

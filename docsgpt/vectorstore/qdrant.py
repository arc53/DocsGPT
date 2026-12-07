import logging
import time
import uuid
from typing import (
    Any,
    Callable,
    ClassVar,
    Dict,
    FrozenSet,
    Iterable,
    Iterator,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from docsgpt.core.settings import settings
from docsgpt.retriever.labels import chunk_key
from docsgpt.vectorstore.base import BaseVectorStore, StagedIndexIncomplete
from docsgpt.vectorstore.document_class import Document

#: Top-level payload key holding the chunk key (the text's MD5,
#: ``retriever.labels.chunk_key``), indexed so a citation finds its chunk in
#: one filtered scroll. Outside ``metadata``, so a metadata rewrite keeps it.
CHUNK_KEY_FIELD = "chunk_key"

#: The chunk's document id (M03), indexed for citations (D26) and document filters (D28).
DOC_ID_FIELD = "metadata.doc_id"

#: Top-level payload key a staged rebuild's promote marks its points with, so
#: the live points it replaces are told from the ones it moved in.
REBUILD_FIELD = "rebuild"

#: Tries at deleting the replaced points when a staged rebuild is promoted.
PROMOTE_DELETE_ATTEMPTS = 5

#: Seconds before the first retry of that delete; doubled for each next one.
PROMOTE_DELETE_BACKOFF = 0.5

#: Most source ids one count of chunks by source returns.
_FACET_LIMIT = 1_000_000

#: The first Qdrant server with the facet API, which counting chunks by source uses.
FACET_MIN_VERSION = (1, 12)


class QdrantServerTooOld(RuntimeError):
    """The Qdrant server lacks an API an operation needs (facet counts need 1.12 or later)."""


def _missing_endpoint(err: Exception) -> Optional[str]:
    """How the server said it lacks an endpoint (REST 404, gRPC ``UNIMPLEMENTED``), or None for any other error."""
    from qdrant_client.http.exceptions import UnexpectedResponse

    if isinstance(err, UnexpectedResponse):
        return "404" if err.status_code == 404 else None
    code = getattr(err, "code", None)
    if callable(code):  # grpc.RpcError
        try:
            name = getattr(code(), "name", None)
        except Exception:
            return None
        return "UNIMPLEMENTED" if name == "UNIMPLEMENTED" else None
    return None


def _server_version(client: Any) -> Optional[str]:
    """The Qdrant server's version string, or None when it can't be read."""
    try:
        return str(client.info().version)
    except Exception:
        return None


def _version_tuple(version: str) -> Optional[Tuple[int, int]]:
    """``(major, minor)`` of a version string such as ``1.11.2``, or None when it doesn't parse."""
    parts = version.lstrip("v").split(".")
    try:
        return int(parts[0]), int(parts[1])
    except (IndexError, ValueError):
        return None


def _facet_unsupported(client: Any, err: Exception) -> Optional[QdrantServerTooOld]:
    """The error to raise when ``err`` means the server is older than the facet API, else None.

    Only a missing endpoint counts (REST 404, gRPC ``UNIMPLEMENTED``), and only
    when the server reports a version below 1.12: a 404 from a newer server (a
    collection deleted meanwhile) stays as it is. When the version can't be
    read the two can't be told apart, and the message says so.
    """
    answer = _missing_endpoint(err)
    if answer is None:
        return None
    version = _server_version(client)
    parsed = _version_tuple(version) if version else None
    minimum = ".".join(map(str, FACET_MIN_VERSION))
    if parsed is not None and parsed >= FACET_MIN_VERSION:
        return None
    if parsed is None:
        return QdrantServerTooOld(
            f"Qdrant answered the facet request with {answer} and its version could not be read; counting "
            f"chunks by source needs Qdrant server {minimum} or later, so an older server is the likely cause"
        )
    return QdrantServerTooOld(
        f"Qdrant server {version} has no facet API, which counting chunks by source needs: "
        f"upgrade Qdrant to {minimum} or later"
    )


def _vector_size(client: Any, collection: str) -> Optional[int]:
    """The (single, unnamed) vector size of ``collection``, or None when it doesn't exist or has named vectors."""
    if not client.collection_exists(collection):
        return None
    size = getattr(client.get_collection(collection).config.params.vectors, "size", None)
    return int(size) if size else None


def _reports_cosine(config: Any = None) -> bool:
    """Whether the collection's distance is cosine, the scale ``score_threshold`` applies to."""
    distance = str(getattr(config or settings, "QDRANT_DISTANCE_FUNC", "") or "")
    return distance.lower() == "cosine"


class QdrantStore(BaseVectorStore):
    """Vector store backed by Qdrant through the native ``qdrant-client``.

    Points carry a ``page_content`` payload plus a nested ``metadata`` object;
    every read is filtered to the store's ``source_id`` so one collection can
    hold many sources.
    """

    # Cosine similarity on a ``Cosine`` collection; an instance on another
    # distance reports Qdrant's own score as ``native`` (set in ``__init__``).
    score_kind = "cosine_similarity"

    tier = "standard"
    # Everything FAISS has (M00); no keyword search or GraphRAG (S7, S9).
    _capabilities = frozenset({
        "metadata_rewrite", "stable_chunk_ids", "staged_rebuild", "keyed_lookup", "ops_tooling", "filtered_search",
    })

    @classmethod
    def capabilities(cls, config: Any = None) -> FrozenSet[str]:
        """The declared capabilities, plus ``score_threshold`` when the collection's distance is cosine.

        Args:
            config: The settings to read ``QDRANT_DISTANCE_FUNC`` from; the app's when None.

        Returns:
            The store's capabilities.
        """
        if _reports_cosine(config):
            return cls._capabilities | {"score_threshold"}
        return cls._capabilities

    #: ``(server, collection)`` pairs whose payload indexes this process has
    #: ensured (``_ensure_collection``); the server is what ``_target`` names.
    _indexed: ClassVar[Set[Tuple[Any, ...]]] = set()

    @classmethod
    def forget_ensured_indexes(cls) -> None:
        """Forget which collections have their payload indexes, so the next store ensures them again (tests)."""
        cls._indexed.clear()

    @staticmethod
    def _target() -> Tuple[Any, ...]:
        """The configured server: the ``QdrantClient`` arguments that say which Qdrant it talks to."""
        kwargs = QdrantStore._client_kwargs()
        return tuple(kwargs.get(key) for key in ("location", "url", "host", "port", "path", "prefix"))

    @classmethod
    def _new_client(cls) -> Any:
        """A client for the configured Qdrant (``_client_kwargs``)."""
        from qdrant_client import QdrantClient

        return QdrantClient(**cls._client_kwargs())

    @classmethod
    def chunk_counts_by_source(cls) -> Optional[Dict[str, int]]:
        """Every source id in the collection with its point count, from one facet over the indexed source id.

        Returns:
            ``{source_id: point count}``; empty when the collection doesn't exist yet.

        Raises:
            QdrantServerTooOld: The server is older than 1.12 and has no facet API.
        """
        client = cls._new_client()
        try:
            collection = settings.QDRANT_COLLECTION_NAME
            if not client.collection_exists(collection):
                return {}
            try:
                hits = client.facet(collection, key="metadata.source_id", limit=_FACET_LIMIT, exact=True).hits
            except Exception as err:
                too_old = _facet_unsupported(client, err)
                if too_old is None:
                    raise
                raise too_old from err
            return {str(hit.value): int(hit.count) for hit in hits}
        finally:
            client.close()

    @classmethod
    def index_dimension(cls) -> Optional[int]:
        """The vector size of the configured collection, or None when it doesn't exist yet.

        Raises:
            Exception: Qdrant can't be reached.
        """
        client = cls._new_client()
        try:
            return _vector_size(client, settings.QDRANT_COLLECTION_NAME)
        finally:
            client.close()

    def collection_dimension(self) -> Optional[int]:
        """The vector size of this store's collection, or None when it doesn't exist."""
        return _vector_size(self._client, self._collection)

    def __init__(self, source_id: str = "", embeddings_key: Optional[str] = None):
        super().__init__()
        from qdrant_client import models

        self._models = models
        self._source_id = str(source_id).replace("docsgpt/indexes/", "").rstrip("/")
        self._collection = settings.QDRANT_COLLECTION_NAME
        self._embeddings = self._get_embeddings(settings.EMBEDDINGS_NAME, embeddings_key)
        self._cosine = _reports_cosine(settings)
        self.score_kind = "cosine_similarity" if self._cosine else "native"

        self._filter = self._source_filter(self._source_id)
        self._client = self._new_client()
        self._ensure_collection()

    def _source_filter(self, source_id: str, *conditions: Any, must_not: Sequence[Any] = ()) -> Any:
        """A filter on ``source_id``'s points, with any further conditions."""
        models = self._models
        return models.Filter(
            must=[
                models.FieldCondition(key="metadata.source_id", match=models.MatchValue(value=source_id)),
                *conditions,
            ],
            must_not=list(must_not) or None,
        )

    def _field_is(self, key: str, value: str) -> Any:
        """A condition that payload field ``key`` equals ``value``."""
        return self._models.FieldCondition(key=key, match=self._models.MatchValue(value=value))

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
        """Create the collection if missing, and its payload indexes once per process.

        The payload indexes are on the source id, the chunk key and the
        document id. A store is built per query and per source, so the indexes are asked
        for once per server and collection (``_indexed``), and again right
        after this store creates the collection. Each index is asked for on
        its own, so one failing doesn't skip the other; a failure is retried
        by the next store. Adding an index to a live collection is safe, but
        on a large one Qdrant takes a while to build it; reads work meanwhile.
        """
        models = self._models
        created = False
        try:
            if not self._client.collection_exists(self._collection):
                self._client.create_collection(
                    collection_name=self._collection,
                    vectors_config=models.VectorParams(
                        size=self._dimension(),
                        distance=models.Distance[settings.QDRANT_DISTANCE_FUNC.upper()],
                    ),
                )
                created = True
        except Exception as e:
            # A concurrent worker may have created it first.
            if "already exists" not in str(e).lower():
                logging.warning("Qdrant collection setup: %s", e)
                return
        key = (self._target(), self._collection)
        if not created and key in QdrantStore._indexed:
            return
        ensured = True
        for field in ("metadata.source_id", CHUNK_KEY_FIELD, DOC_ID_FIELD):
            try:
                self._client.create_payload_index(
                    collection_name=self._collection,
                    field_name=field,
                    field_schema=models.PayloadSchemaType.KEYWORD,
                )
            except Exception as e:
                if "already exists" not in str(e).lower():
                    ensured = False
                    logging.warning("Qdrant payload index on %s: %s", field, e)
        if ensured:
            QdrantStore._indexed.add(key)

    def _payload(self, text: str, metadata: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """A point's payload: the text, its chunk key, and the metadata stamped with this source's id."""
        return {
            "page_content": text,
            CHUNK_KEY_FIELD: chunk_key(text),
            "metadata": {**dict(metadata or {}), "source_id": self._source_id},
        }

    @staticmethod
    def _to_document(payload: Dict[str, Any], point_id: Any = None) -> Document:
        payload = payload or {}
        return Document(
            page_content=payload.get("page_content", ""),
            metadata=payload.get("metadata") or {},
            doc_id=None if point_id is None else str(point_id),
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
        """Search, pairing each hit (carrying its point id) with its score.

        The score is the cosine similarity on a ``Cosine`` collection, which
        ``score_threshold`` applies to. On another distance it is Qdrant's own
        score (``score_kind`` ``native``) and the threshold is not applied.

        Args:
            query_vector: Precomputed embedding of ``question``; when given the
                store skips embedding the query itself.
            doc_ids: Search only these documents' chunks (``filtered_search``,
                D28): a ``MatchAny`` on the indexed document id, in the query.
        """
        doc_ids = kwargs.pop("doc_ids", None)
        query_filter = self._filter
        if doc_ids is not None:
            if not doc_ids:
                return []
            query_filter = self._source_filter(
                self._source_id,
                self._models.FieldCondition(key=DOC_ID_FIELD, match=self._models.MatchAny(any=sorted(doc_ids))),
            )
        if query_vector is None:
            query_vector = self._embeddings.embed_query(question)
        hits = self._client.query_points(
            collection_name=self._collection,
            query=query_vector,
            query_filter=query_filter,
            limit=k,
            with_payload=True,
            score_threshold=score_threshold if self._cosine else None,
        ).points
        return [(self._to_document(hit.payload, hit.id), hit.score) for hit in hits]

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
            ids.append(point_id)
            points.append(
                self._models.PointStruct(id=point_id, vector=vector, payload=self._payload(text, metadata))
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

    def count_chunks(self) -> int:
        """How many points this source holds (an exact count)."""
        return int(self._client.count(self._collection, count_filter=self._filter, exact=True).count)

    def purge_index(self, batch_size: int = 1000) -> int:
        """Delete every point of this source in one filtered delete, returning how many there were.

        Args:
            batch_size: Unused: Qdrant deletes by filter server-side.

        Returns:
            The number of points counted just before the delete.
        """
        count = self.count_chunks()
        if count:
            self.delete_index()
        return count

    def promote_staged(
        self, staging_id: str, expected: Optional[int] = None, in_swap: Optional[Callable[[Any], None]] = None,
    ) -> int:
        """Replace this source's points with the ones a rebuild embedded under ``staging_id`` (S8).

        Two calls, so a reader never finds the source empty: first the staged
        points are marked with a token of this promote and moved to this
        source's id (one batch, in order); for a moment a search finds both
        sets. Then this source's points without that token, the old ones, are
        deleted; that delete is retried, since the old points stay searchable
        beside the new ones until it succeeds. A promote that still fails
        leaves both sets; the next one deletes every point it didn't move in.

        The delete waits for Qdrant to report the move completed and for every
        staged point to be found under this source's id. A move it can't
        confirm (``wait_timeout``, ``acknowledged``, fewer points moved) raises
        before anything is deleted: the old points stay searchable, the
        staged ones stay where the move left them, and the next promote
        replaces both. That is not ``StagedIndexIncomplete``, whose caller
        drops the staged points while a late move may still apply.

        Args:
            staging_id: The id the rebuild embedded under.
            expected: How many points the rebuild embedded; a staging id
                holding another number changes nothing.
            in_swap: Never given: Qdrant has no transaction to run it in
                (``shares_catalog_transaction`` is false).

        Returns:
            The number of points moved in.

        Raises:
            StagedIndexIncomplete: The staging id holds another number of points than ``expected``.
            ValueError: ``staging_id`` is this source's own id, or ``in_swap`` was given.
            RuntimeError: Qdrant didn't confirm the move; nothing was deleted.
            Exception: The delete kept failing; both sets stay.
        """
        staging_id = str(staging_id)
        if staging_id == self._source_id:
            raise ValueError("A staged index needs an id of its own")
        if in_swap is not None:
            # Two calls and no database transaction: the catalog is written after the swap.
            raise ValueError("Qdrant cannot run writes inside its swap")
        models = self._models
        staged = self._source_filter(staging_id)
        held = int(self._client.count(self._collection, count_filter=staged, exact=True).count)
        if expected is not None and held != int(expected):
            raise StagedIndexIncomplete(
                f"staged index {staging_id} holds {held} of {expected} chunks; the live one is kept"
            )
        token = uuid.uuid4().hex
        results = self._client.batch_update_points(
            collection_name=self._collection,
            update_operations=[
                models.SetPayloadOperation(set_payload=models.SetPayload(payload={REBUILD_FIELD: token}, filter=staged)),
                models.SetPayloadOperation(
                    set_payload=models.SetPayload(
                        payload={"source_id": self._source_id},
                        key="metadata",
                        filter=self._source_filter(staging_id, self._field_is(REBUILD_FIELD, token)),
                    )
                ),
            ],
            wait=True,
        )
        unfinished = [
            str(getattr(result, "status", None)) for result in results or []
            if getattr(result, "status", None) != models.UpdateStatus.COMPLETED
        ]
        if unfinished or not results:
            raise RuntimeError(
                f"Qdrant reported moving the staged index {staging_id} in as {', '.join(unfinished) or 'nothing'}, "
                f"not completed; source {self._source_id} keeps its old points"
            )
        moved = int(
            self._client.count(
                self._collection,
                count_filter=self._source_filter(self._source_id, self._field_is(REBUILD_FIELD, token)),
                exact=True,
            ).count
        )
        if moved != held:
            raise RuntimeError(
                f"Qdrant moved {moved} of {held} points of the staged index {staging_id} in; "
                f"source {self._source_id} keeps its old points"
            )
        replaced = models.FilterSelector(
            filter=self._source_filter(self._source_id, must_not=[self._field_is(REBUILD_FIELD, token)]),
        )
        for attempt in range(1, PROMOTE_DELETE_ATTEMPTS + 1):
            try:
                self._client.delete(collection_name=self._collection, points_selector=replaced)
                break
            except Exception as err:
                if attempt == PROMOTE_DELETE_ATTEMPTS:
                    raise
                logging.warning(
                    "Could not delete the replaced points of source %s (attempt %d): %s",
                    self._source_id, attempt, err,
                )
                time.sleep(PROMOTE_DELETE_BACKOFF * 2 ** (attempt - 1))
        return moved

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

    def chunk_text_pages(self, size: int) -> Iterator[List[Tuple[str, str]]]:
        """This source's ``(point id, text)`` pairs, ``size`` at a time, in point id order.

        Args:
            size: Points per page.

        Yields:
            One page of pairs.
        """
        offset = None
        while True:
            records, offset = self._client.scroll(
                collection_name=self._collection,
                scroll_filter=self._filter,
                limit=max(1, int(size)),
                with_payload=["page_content"],
                with_vectors=False,
                offset=offset,
            )
            if records:
                yield [(str(record.id), (record.payload or {}).get("page_content") or "") for record in records]
            if offset is None:
                return

    def replace_vectors(self, vectors: Iterable[Tuple[str, List[float]]]) -> None:
        """Overwrite some of this source's points' vectors, keeping their payloads (the re-embed script).

        Args:
            vectors: ``(point id, new vector)`` pairs of this source's points.

        Raises:
            RuntimeError: Qdrant did not report the update completed (``wait_timeout``, say), so the
                script must not stamp the source with the new model.
        """
        points = [self._models.PointVectors(id=point_id, vector=list(vector)) for point_id, vector in vectors]
        if points:
            result = self._client.update_vectors(collection_name=self._collection, points=points, wait=True)
            status = getattr(result, "status", None)
            if status != self._models.UpdateStatus.COMPLETED:
                raise RuntimeError(f"Qdrant vector update ended {getattr(status, 'value', status)}, not completed")

    def _has_unkeyed_points(self) -> bool:
        """Whether this source holds points written before points carried a chunk key."""
        models = self._models
        unkeyed = self._source_filter(
            self._source_id, models.IsEmptyCondition(is_empty=models.PayloadField(key=CHUNK_KEY_FIELD)),
        )
        return bool(self._client.count(self._collection, count_filter=unkeyed, exact=True).count)

    def get_chunk_by_key(
        self, key: str, excerpt: Optional[str] = None, doc_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Find this source's chunk by its text's MD5 in one filtered scroll on the indexed chunk key.

        With the citation's ``doc_id`` (D26) the scroll first asks for that
        document's copy, then, without an ``excerpt``, for any. A source that
        still holds points written before they carried a chunk key, and a
        miss with an ``excerpt`` (a re-chunked source), fall back to the base
        class's scan: an older duplicate of the text may have the lower id,
        the first copy wins, and the cited document's excerpt outranks the key
        in another document. Errors are raised, not read as "no chunk".

        Args:
            key: The chunk key, 32 lowercase hex characters.
            excerpt: Text to fall back on, matched case-insensitively.
            doc_id: The citation's document id, when it has one.

        Returns:
            ``{"doc_id", "text", "metadata"}`` for the lowest point id with
            that key, or ``None``.
        """
        needle = (excerpt or "").strip()
        records = []
        if doc_id:
            records = self._keyed(key, self._field_is(DOC_ID_FIELD, str(doc_id)))
        if not records and not (doc_id and needle):
            records = self._keyed(key)
        if records and not self._has_unkeyed_points():
            payload = records[0].payload or {}
            return {
                "doc_id": str(records[0].id),
                "text": payload.get("page_content") or "",
                "metadata": payload.get("metadata") or {},
            }
        if not records and not needle and not self._has_unkeyed_points():
            return None
        return super().get_chunk_by_key(key, excerpt, doc_id=doc_id)

    def _keyed(self, key: str, *conditions: Any) -> List[Any]:
        """At most one of this source's points with chunk key ``key`` (and ``conditions``)."""
        records, _ = self._client.scroll(
            collection_name=self._collection,
            scroll_filter=self._source_filter(self._source_id, self._field_is(CHUNK_KEY_FIELD, key), *conditions),
            limit=1,
            with_payload=True,
            with_vectors=False,
        )
        return records

    def update_chunks_metadata(self, updates: Dict[str, Dict[str, Any]]) -> int:
        """Replace several chunks' metadata in one batch through ``set_payload``; no vector is touched.

        Each point's chunk key is set from its stored text too, so a point
        written before points carried one gains it.

        Args:
            updates: ``{chunk id: complete new metadata}``; ``source_id`` is
                stamped on each as :meth:`add_texts` does. Other sources' and
                missing ids are skipped.

        Returns:
            How many of this source's points were updated.
        """
        ids = list(dict.fromkeys(str(chunk_id) for chunk_id in updates))
        if not ids:
            return 0
        models = self._models
        records = self._own_records(ids)
        if not records:
            return 0
        by_id = {str(chunk_id): metadata for chunk_id, metadata in updates.items()}
        operations = []
        for record in records:
            payload = self._payload((record.payload or {}).get("page_content") or "", by_id[str(record.id)])
            del payload["page_content"]
            operations.append(
                models.SetPayloadOperation(set_payload=models.SetPayload(payload=payload, points=[record.id]))
            )
        self._client.batch_update_points(collection_name=self._collection, update_operations=operations)
        return len(operations)

    def _own_records(self, ids: List[str]) -> List[Any]:
        """The records among ``ids`` that are this source's points, with payloads (a client error raises)."""
        records = self._client.retrieve(
            collection_name=self._collection, ids=ids, with_payload=True, with_vectors=False,
        )
        return [
            record for record in records
            if ((record.payload or {}).get("metadata") or {}).get("source_id") == self._source_id
        ]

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
        self._client.upsert(
            collection_name=self._collection,
            points=[self._models.PointStruct(id=chunk_id, vector=vector, payload=self._payload(text, metadata))],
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

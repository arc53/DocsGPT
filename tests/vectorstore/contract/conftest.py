"""One fixture, ``backend``, that opens each vector store the contract suite runs against.

pgvector runs against the test cluster with the ``vector`` extension (skipped
when the cluster has none; CI installs it), FAISS in process on local storage,
Qdrant in the client's local mode (``:memory:``), Milvus on Milvus Lite when
its extra is installed, and Elasticsearch and MongoDB against the in-memory
clients in ``fakes``. OceanBase uses a disposable table when
``DOCSGPT_TEST_OCEANBASE_URI`` names a local test database. Every store embeds through :class:`CountingEmbeddings`.
"""

from __future__ import annotations

import hashlib
import math
import os
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from typing import Any, Callable, ContextManager, Iterator, List
from unittest.mock import patch
from uuid import uuid4

import pytest

from tests.vectorstore.contract import fakes

DIM = 4

#: The threshold fixture: cosine to the query ``alpha`` is 1.0, 0.9, 0.6 and 0.
#: A threshold of 0.8 keeps exactly the first two.
THRESHOLD_FIXTURE = {
    "alpha one": [1.0, 0.0, 0.0, 0.0],
    "alpha near": [0.9, math.sqrt(1 - 0.81), 0.0, 0.0],
    "middle ground": [0.6, 0.8, 0.0, 0.0],
    "beta far": [0.0, 1.0, 0.0, 0.0],
}
THRESHOLD_QUERY = "alpha"


class CountingEmbeddings:
    """Deterministic unit vectors, counting every document embedded.

    The threshold fixture's texts and query get fixed vectors; any other text
    a unit vector in the last two dimensions, its angle from the text's MD5,
    so distinct texts point in distinct directions and a text is its own
    nearest neighbour.
    """

    dimension = DIM

    def __init__(self) -> None:
        self.documents_embedded = 0

    @staticmethod
    def vector(text: str) -> List[float]:
        if text in THRESHOLD_FIXTURE:
            return list(THRESHOLD_FIXTURE[text])
        if text == THRESHOLD_QUERY:
            return [1.0, 0.0, 0.0, 0.0]
        angle = int(hashlib.md5((text or "").encode("utf-8")).hexdigest()[:8], 16) / 0xFFFFFFFF * 2 * math.pi
        return [0.0, 0.0, math.cos(angle), math.sin(angle)]

    def embed_query(self, text: str) -> List[float]:
        return self.vector(text)

    def embed_documents(self, texts: List[str]) -> List[List[float]]:
        self.documents_embedded += len(texts)
        return [self.vector(text) for text in texts]


@dataclass
class Backend:
    """One store under test.

    Attributes:
        name: The ``VECTOR_STORE`` name.
        cls: The store class (its declared tier and capabilities are what is checked).
        make: Opens the store of a source id; every source shares one backend.
        fail_rebuild: Runs a full rebuild of a source with the given texts that
            fails before it replaces the live index.
        no_listing: Makes listing the source (or, for FAISS, reading storage)
            raise, around a store.
    """

    name: str
    cls: type
    make: Callable[[str], Any]
    fail_rebuild: Callable[[str, List[str]], None]
    no_listing: Callable[[Any], ContextManager]


@contextmanager
def _scan_forbidden(store: Any) -> Iterator[None]:
    with patch.object(store, "_scan_chunks", side_effect=AssertionError("listed the source")), patch.object(
        store, "get_chunks", side_effect=AssertionError("listed the source"),
    ):
        yield


def _staged_rebuild_that_fails(make: Callable[[str], Any]) -> Callable[[str, List[str]], None]:
    """A staged rebuild that embeds under the staging id, then fails: once short, once before the swap."""

    def run(source_id: str, texts: List[str]) -> None:
        from docsgpt.vectorstore.base import StagedIndexIncomplete
        from docsgpt.vectorstore.staged_rebuild import staging_id

        staged = make(staging_id(source_id))
        staged.add_chunks(texts, [{"source": "rebuilt.txt"} for _ in texts])
        with pytest.raises(StagedIndexIncomplete):
            make(source_id).promote_staged(staging_id(source_id), expected=len(texts) + 1)

    return run


def _in_place_rebuild_that_fails(make: Callable[[str], Any]) -> Callable[[str, List[str]], None]:
    """A store without a staged rebuild promises nothing here: the test is skipped before it runs."""

    def run(source_id: str, texts: List[str]) -> None:
        raise AssertionError("a store without staged_rebuild has no failed-rebuild promise")

    return run


def _faiss(stack: ExitStack, tmp_path) -> Backend:
    from docsgpt.storage.local import LocalStorage
    from docsgpt.vectorstore.faiss import FaissStore

    storage = LocalStorage(base_dir=str(tmp_path))
    stack.enter_context(patch("docsgpt.vectorstore.faiss.StorageCreator.get_storage", return_value=storage))

    def make(source_id: str) -> Any:
        return FaissStore(source_id, "key", create_if_missing=True)

    def fail_rebuild(source_id: str, texts: List[str]) -> None:
        # A FAISS rebuild is a new index, stored whole when done; its store fails here.
        from docsgpt.vectorstore.document_class import Document

        rebuilt = FaissStore(source_id, "key", docs_init=[Document(text, {"source": "rebuilt.txt"}) for text in texts])
        with patch.object(storage, "save_file", side_effect=OSError("storage refused the write")):
            with pytest.raises(OSError):
                rebuilt.save_local()

    @contextmanager
    def no_listing(store: Any) -> Iterator[None]:
        # The whole index is in memory: a lookup reads no file.
        with patch.object(storage, "get_file", side_effect=AssertionError("read storage")), patch.object(
            storage, "list_files", side_effect=AssertionError("listed storage"),
        ):
            yield

    return Backend("faiss", FaissStore, make, fail_rebuild, no_listing)


def _qdrant(stack: ExitStack) -> Backend:
    from qdrant_client import QdrantClient

    from docsgpt.vectorstore.qdrant import QdrantStore

    client = QdrantClient(location=":memory:")
    settings = stack.enter_context(patch("docsgpt.vectorstore.qdrant.settings"))
    settings.EMBEDDINGS_NAME = "contract"
    settings.QDRANT_COLLECTION_NAME = "contract"
    settings.QDRANT_DISTANCE_FUNC = "Cosine"
    stack.enter_context(patch.object(QdrantStore, "_new_client", return_value=client))

    def make(source_id: str) -> Any:
        return QdrantStore(source_id=source_id, embeddings_key="key")

    return Backend("qdrant", QdrantStore, make, _staged_rebuild_that_fails(make), _scan_forbidden)


def _pgvector(stack: ExitStack, request, monkeypatch) -> Backend:
    from docsgpt.vectorstore import pgvector as pgvector_module
    from docsgpt.vectorstore.pgvector import PGVectorStore

    request.getfixturevalue("requires_pgvector")
    conn = request.getfixturevalue("postgresql")
    conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
    PGVectorStore.create_schema(conn, dimension=DIM)
    conn.commit()
    info = conn.info
    password = f":{info.password}" if info.password else ""
    dsn = f"postgresql://{info.user}{password}@{info.host}:{info.port}/{info.dbname}"

    from docsgpt.core import settings as settings_module

    for name, value in (
        ("PGVECTOR_CONNECTION_STRING", dsn), ("PGVECTOR_IVFFLAT_PROBES", None), ("PGVECTOR_POOL_MAX_SIZE", 4),
    ):
        monkeypatch.setattr(settings_module.settings, name, value, raising=False)

    def close_pools() -> None:
        for key, pool in list(pgvector_module._POOLS.items()):
            try:
                pool.close()
            except Exception:  # noqa: BLE001 - the database goes with the test
                pass
            pgvector_module._POOLS.pop(key, None)

    stack.callback(close_pools)

    def make(source_id: str) -> Any:
        return PGVectorStore(source_id=source_id, connection_string=dsn)

    return Backend("pgvector", PGVectorStore, make, _staged_rebuild_that_fails(make), _scan_forbidden)


def _oceanbase(stack: ExitStack, monkeypatch) -> Backend:
    """Exercise the native indexes on an opt-in OceanBase server using a unique table."""
    uri = os.environ.get("DOCSGPT_TEST_OCEANBASE_URI")
    if not uri:
        pytest.skip("set DOCSGPT_TEST_OCEANBASE_URI to run against a local OceanBase MySQL tenant")
    from docsgpt.core.settings import settings
    from docsgpt.vectorstore.oceanbase import OceanBaseStore

    monkeypatch.setattr(settings, "OCEANBASE_TABLE_NAME", f"docsgpt_test_{uuid4().hex}")

    def make(source_id: str) -> OceanBaseStore:
        return OceanBaseStore(source_id, connection_string=uri)

    store = make("test")
    stack.callback(store._table.drop, store._db, checkfirst=True)
    return Backend("oceanbase", OceanBaseStore, make, _in_place_rebuild_that_fails(make), _scan_forbidden)


def _milvus(stack: ExitStack, tmp_path) -> Backend:
    pytest.importorskip("milvus_lite", reason="Milvus Lite (the milvus extra) is not installed")
    from docsgpt.vectorstore.milvus import MilvusStore

    settings = stack.enter_context(patch("docsgpt.vectorstore.milvus.settings"))
    settings.EMBEDDINGS_NAME = "contract"
    settings.MILVUS_COLLECTION_NAME = "contract"
    settings.MILVUS_URI = str(tmp_path / "milvus.db")
    settings.MILVUS_TOKEN = ""
    opened: List[Any] = []

    def make(source_id: str) -> Any:
        store = MilvusStore(source_id=source_id, embeddings_key="key")
        if opened:
            store._client = opened[0]._client
        opened.append(store)
        return store

    return Backend("milvus", MilvusStore, make, _in_place_rebuild_that_fails(make), _scan_forbidden)


def _elasticsearch(stack: ExitStack) -> Backend:
    from docsgpt.vectorstore.elasticsearch import ElasticsearchStore

    client = fakes.FakeElasticsearch()
    stack.enter_context(fakes.elasticsearch_modules(client))
    stack.enter_context(patch.object(ElasticsearchStore, "_es_connection", client))

    def make(source_id: str) -> Any:
        return ElasticsearchStore(source_id, "key", index_name="contract")

    return Backend("elasticsearch", ElasticsearchStore, make, _in_place_rebuild_that_fails(make), _scan_forbidden)


def _mongodb(stack: ExitStack) -> Backend:
    from docsgpt.vectorstore.mongodb import MongoDBVectorStore

    collection = fakes.FakeMongoCollection()
    stack.enter_context(fakes.bson_module())

    def make(source_id: str) -> Any:
        store = MongoDBVectorStore(source_id=source_id, embeddings_key="key")
        store._collection = collection
        return store

    return Backend("mongodb", MongoDBVectorStore, make, _in_place_rebuild_that_fails(make), _scan_forbidden)


@pytest.fixture
def embeddings() -> CountingEmbeddings:
    return CountingEmbeddings()


@pytest.fixture(params=[
    pytest.param("pgvector", marks=[pytest.mark.fresh_db, pytest.mark.integration]),
    "faiss",
    "qdrant",
    "milvus",
    pytest.param("oceanbase", marks=pytest.mark.integration),
    "elasticsearch",
    "mongodb",
])
def backend(request, embeddings, tmp_path, monkeypatch) -> Iterator[Backend]:
    """Each store, opened on a backend of its own for this test."""
    with ExitStack() as stack:
        stack.enter_context(
            patch("docsgpt.vectorstore.base.BaseVectorStore._get_embeddings", return_value=embeddings)
        )
        name = request.param
        if name == "faiss":
            yield _faiss(stack, tmp_path)
        elif name == "qdrant":
            yield _qdrant(stack)
        elif name == "pgvector":
            yield _pgvector(stack, request, monkeypatch)
        elif name == "oceanbase":
            yield _oceanbase(stack, monkeypatch)
        elif name == "milvus":
            yield _milvus(stack, tmp_path)
        elif name == "elasticsearch":
            yield _elasticsearch(stack)
        else:
            yield _mongodb(stack)

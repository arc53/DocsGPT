"""A basic-tier store implements six methods; ingest, search, a wiki page re-embed and a file-by-file sync work on it.

``BasicStore`` overrides only ``search_with_scores``, ``add_texts``,
``delete_index``, ``_scan_chunks``, ``add_chunk`` and ``delete_chunks``, over a
mocked client (an in-memory stand-in for a remote store shared by every source).
Everything else comes from ``BaseVectorStore``: search, chunk listing, single
deletes, edits (add, then delete), path lookups and batch adds.
"""

from __future__ import annotations

import functools
import itertools
import json
import math
import os
from typing import Any, Dict, Iterable, List, Optional
from unittest.mock import MagicMock

import pytest

from docsgpt import worker
from docsgpt.parser import incremental
from docsgpt.parser.schema.base import Document
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.vectorstore.base import BaseVectorStore
from docsgpt.vectorstore.document_class import Document as StoreDocument
from tests.worker.test_incremental_sync import FakeDriveLoader, FlakyParser, _files

CONTRACT = {"search_with_scores", "add_texts", "delete_index", "_scan_chunks", "add_chunk", "delete_chunks"}


def _embed(text: str) -> List[float]:
    """A deterministic letter-count vector, unit length."""
    counts = [float(text.lower().count(letter)) for letter in "abcdefghijklmnopqrstuvwxyz"]
    norm = math.sqrt(sum(c * c for c in counts)) or 1.0
    return [c / norm for c in counts]


class FakeClient:
    """The remote store: rows of every source in one collection, as Milvus, Elasticsearch and MongoDB keep them."""

    def __init__(self) -> None:
        self.rows: Dict[str, Dict[str, Any]] = {}
        self._ids = itertools.count(1)
        self.embedded: List[str] = []

    def insert(self, source_id: str, texts: List[str], metadatas: List[dict]) -> List[str]:
        ids = []
        for text, metadata in zip(texts, metadatas):
            row_id = f"r{next(self._ids)}"
            self.embedded.append(text)
            self.rows[row_id] = {
                "source_id": source_id, "text": text, "vector": _embed(text), "metadata": dict(metadata),
            }
            ids.append(row_id)
        return ids

    def query(self, source_id: str) -> List[tuple]:
        return [(row_id, row) for row_id, row in self.rows.items() if row["source_id"] == source_id]

    def delete(self, source_id: str, ids: Iterable[str]) -> int:
        own = [i for i in dict.fromkeys(ids) if self.rows.get(i, {}).get("source_id") == source_id]
        for row_id in own:
            del self.rows[row_id]
        return len(own)

    def knn(self, source_id: str, vector: List[float], k: int) -> List[tuple]:
        scored = [
            (row, sum(a * b for a, b in zip(vector, row["vector"]))) for _, row in self.query(source_id)
        ]
        return sorted(scored, key=lambda pair: -pair[1])[:k]


class BasicStore(BaseVectorStore):
    """The six methods of the basic contract, and nothing else."""

    score_kind = "native"

    def __init__(self, client: FakeClient, source_id: str):
        super().__init__()
        self.client = client
        self.source_id = str(source_id)

    def search_with_scores(self, question, k=2, *args, query_vector=None, **kwargs):
        vector = query_vector or _embed(question)
        return [
            (StoreDocument(page_content=row["text"], metadata=row["metadata"]), score)
            for row, score in self.client.knn(self.source_id, vector, k)
        ]

    def add_texts(self, texts, metadatas=None, *args, **kwargs):
        texts = list(texts)
        metadatas = list(metadatas or [{} for _ in texts])
        return self.client.insert(self.source_id, texts, metadatas)

    def delete_index(self, *args, **kwargs):
        self.client.delete(self.source_id, [row_id for row_id, _ in self.client.query(self.source_id)])

    def _scan_chunks(self):
        return [
            {"doc_id": row_id, "text": row["text"], "metadata": dict(row["metadata"])}
            for row_id, row in self.client.query(self.source_id)
        ]

    def add_chunk(self, text, metadata=None, *args, **kwargs):
        return self.add_texts([text], [metadata or {}])[0]

    def delete_chunks(self, chunk_ids):
        return self.client.delete(self.source_id, [str(c) for c in chunk_ids])


@pytest.fixture
def client() -> FakeClient:
    return FakeClient()


@pytest.fixture
def use_basic_store(monkeypatch, client):
    """Every ``VectorCreator.create_vectorstore`` builds a ``BasicStore`` on the shared client."""

    def _create(store_type, source_id=None, *args, **kwargs):
        return BasicStore(client, kwargs.get("source_id", source_id))

    from docsgpt.vectorstore.vector_creator import VectorCreator

    load = VectorCreator._load.__func__
    monkeypatch.setattr(VectorCreator, "create_vectorstore", _create)
    # Class lookups (store_class, capabilities, tier) find BasicStore under its name.
    monkeypatch.setattr(
        VectorCreator, "_load", classmethod(lambda cls, name: BasicStore if name == "basic" else load(cls, name)),
    )
    monkeypatch.setattr("docsgpt.core.settings.settings.VECTOR_STORE", "basic")
    return _create


@pytest.mark.unit
def test_the_store_overrides_only_the_contract():
    overridden = {
        name for name, value in vars(BasicStore).items()
        if callable(value) and not name.startswith("__") and hasattr(BaseVectorStore, name)
    }
    assert overridden == CONTRACT


@pytest.mark.unit
def test_ingest_then_search(monkeypatch, client, use_basic_store, tmp_path):
    from docsgpt.parser import embedding_pipeline
    from docsgpt.retriever.classic_rag import ClassicRAG

    monkeypatch.setattr(embedding_pipeline, "_init_progress_and_resume_index", lambda *a, **kw: 0)
    monkeypatch.setattr(embedding_pipeline, "_record_progress", lambda *a, **kw: None)
    # Another source's chunk in the same collection, which neither the ingest nor the search touches.
    BasicStore(client, "other").add_texts(["zebra zebra"], [{"source": "z.md"}])
    docs = [
        StoreDocument(page_content="apples and apricots", metadata={"source": "a.md"}),
        StoreDocument(page_content="bananas in a basket", metadata={"source": "b.md"}),
        StoreDocument(page_content="cherries on a cake", metadata={"source": "c.md"}),
    ]

    embedded = embedding_pipeline.embed_and_store_documents(docs, str(tmp_path / "idx"), "src-1", MagicMock())

    store = BasicStore(client, "src-1")
    assert embedded == 3
    assert sorted(c["metadata"]["source"] for c in store.get_chunks()) == ["a.md", "b.md", "c.md"]
    assert all(c["metadata"]["source_id"] == "src-1" for c in store.get_chunks())

    hits = store.search("bananas basket", k=1)
    assert [hit.page_content for hit in hits] == ["bananas in a basket"]
    retriever = ClassicRAG.__new__(ClassicRAG)
    retriever.include_scores = True
    scored = retriever._fetch_candidates(store, "cherries cake", 2, None)
    assert scored[0][0].page_content == "cherries on a cake"
    assert scored[0][1] >= scored[1][1]
    assert len(client.query("other")) == 1


@pytest.fixture
def wiki_source(pg_conn) -> str:
    src = SourcesRepository(pg_conn).create("wiki-set", user_id="alice", type="wiki", config={"kind": "wiki"})
    return str(src["id"])


@pytest.mark.unit
def test_a_wiki_page_reembed_replaces_only_that_page(
    pg_conn, patch_worker_db, task_self, monkeypatch, client, use_basic_store, wiki_source,
):
    store = BasicStore(client, wiki_source)
    store.add_texts(["old intro one", "old intro two", "faq"], [
        {"source": "guide/intro.md"}, {"source": "guide/intro.md"}, {"source": "guide/faq.md"},
    ])
    faq_id = next(c["doc_id"] for c in store.get_chunks() if c["metadata"]["source"] == "guide/faq.md")
    repo = MagicMock(name="wiki_repo")
    repo.get_by_path.return_value = {"content": "new intro", "title": "Intro", "version": 3}
    repo.set_embed_status.return_value = True
    monkeypatch.setattr("docsgpt.worker.WikiPagesRepository", lambda conn: repo)
    chunker = MagicMock(name="chunker")
    chunker.chunk.return_value = [Document(text="new intro part one"), Document(text="new intro part two")]
    monkeypatch.setattr("docsgpt.worker.ChunkerCreator.create_chunker", staticmethod(lambda *a, **kw: chunker))

    result = worker.reembed_wiki_page_worker(task_self, wiki_source, "guide/intro.md", "hash-1", "alice")

    assert result == {"status": "embedded", "added": 2, "deleted": 2}
    chunks = {c["doc_id"]: c for c in store.get_chunks()}
    assert sorted(c["text"] for c in chunks.values()) == ["faq", "new intro part one", "new intro part two"]
    assert faq_id in chunks
    assert all(c["metadata"]["title"] == "Intro" for c in chunks.values() if c["metadata"]["source"] == "guide/intro.md")
    repo.set_embed_status.assert_called_once_with(wiki_source, "guide/intro.md", "embedded", version=3, page_id=None)


@pytest.fixture
def drive_sync(pg_conn, patch_worker_db, task_self, published, monkeypatch, client, use_basic_store):
    """A Drive-like source of five files on a basic store, synced through the real worker."""
    loader = FakeDriveLoader(_files())
    monkeypatch.setattr(incremental, "_sleep", lambda seconds: None)
    monkeypatch.setattr(worker.ConnectorCreator, "is_supported", staticmethod(lambda s: True))
    monkeypatch.setattr(
        worker.ConnectorCreator, "create_connector",
        staticmethod(lambda source_type, session_token=None, connection_id=None: loader),
    )
    monkeypatch.setattr(
        worker, "SimpleDirectoryReader",
        functools.partial(worker.SimpleDirectoryReader, file_extractor={".md": FlakyParser()}),
    )
    src = SourcesRepository(pg_conn).create(
        "drive", user_id="dave", type="connector:file", sync_frequency="daily",
        remote_data={"provider": "google_drive", "folder_ids": ["root"], "file_ids": [], "recursive": True},
    )
    source_id = str(src["id"])

    def _embed_all(docs, folder, sid, task, **kwargs):
        # The full build: what embed_and_store_documents does on a basic store, without its progress rows.
        store = BasicStore(client, source_id)
        store.delete_index()
        store.add_texts([d.page_content for d in docs], [dict(d.metadata) for d in docs])

    monkeypatch.setattr(worker, "embed_and_store_documents", _embed_all)
    monkeypatch.setattr(worker, "assert_index_complete", lambda sid: None)

    def _upload(full_path, file_data):
        repo = SourcesRepository(pg_conn)
        row = repo.get_for_update(file_data["id"])
        remote = dict(row.get("remote_data") or {})
        remote.pop("sync_fingerprint", None)
        if file_data.get("sync_fingerprint"):
            remote["sync_fingerprint"] = file_data["sync_fingerprint"]
        repo.update(file_data["id"], row["user_id"], {
            "directory_structure": json.loads(file_data["directory_structure"]),
            "tokens": file_data["tokens"],
            "remote_data": remote,
        })
        return {"status": "ok"}

    monkeypatch.setattr(worker, "upload_index", _upload)

    def sync() -> Dict[str, Any]:
        return worker.ingest_connector(
            task_self, "drive", "dave", "google_drive", session_token="tok", folder_ids=["root"],
            operation_mode="sync", doc_id=source_id, sync_frequency="daily",
        )

    return loader, BasicStore(client, source_id), sync


def _by_path(store: BasicStore) -> Dict[Optional[str], List[str]]:
    out: Dict[Optional[str], List[str]] = {}
    for chunk in store.get_chunks():
        out.setdefault(chunk["metadata"].get("file_path") or chunk["metadata"].get("source"), []).append(chunk["doc_id"])
    return out


@pytest.mark.unit
def test_a_sync_changes_only_the_changed_file(drive_sync, client):
    loader, store, sync = drive_sync
    sync()
    before = _by_path(store)
    assert len(before) == 5
    changed = os.path.join("Docs", "doc2.md")
    loader.files["id2"].update(version="v2", text="# Doc 2\n\nrewritten " * 20)
    loader.full_downloads = 0
    client.embedded.clear()

    sync()

    after = _by_path(store)
    assert loader.full_downloads == 0
    assert loader.single_downloads[-1] == ["id2"]
    assert {path: ids for path, ids in after.items() if path != changed} == {
        path: ids for path, ids in before.items() if path != changed
    }
    assert set(after[changed]).isdisjoint(before[changed])
    assert client.embedded and all("rewritten" in text for text in client.embedded)

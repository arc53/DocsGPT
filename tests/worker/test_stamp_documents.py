"""The stamp pass (``docsgpt.worker.stamp_source_documents``, decision D12) on real stores.

Existing sources, indexed before document identity, are stamped from what
they store: rows created, every recoverable chunk carries ``doc_id``, and
nothing is embedded. FAISS (on local storage) and Qdrant (in memory) run for
real; pgvector's ``update_chunks_metadata`` is covered by its own live tests,
which skip without a server. The ``sources`` and ``source_documents`` rows are
real (``pg_conn``).
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from docsgpt import worker
from docsgpt.core.settings import settings
from docsgpt.parser.document_stamp import STAMP_VERSION
from docsgpt.storage.db.document_identity import document_id
from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.source_record import SourceOperationalState
from docsgpt.storage.local import LocalStorage


class _CountingEmbeddings:
    """Three-dimensional embeddings that count every text they embed."""

    dimension = 3

    def __init__(self) -> None:
        self.calls = 0

    def embed_query(self, query):
        self.calls += 1
        return [0.5, 0.5, 0.5]

    def embed_documents(self, documents):
        self.calls += len(documents)
        return [[float(len(text) % 7) + 1.0, 1.0, 0.5] for text in documents]


UPLOAD_CHUNKS = [
    ("Guide part one.", {"source": "f3a9/guide.md", "title": "guide.md", "chunk_index": 0}),
    ("Guide part two.", {"source": "f3a9/guide.md", "title": "guide.md", "chunk_index": 1}),
    ("Notes body.", {"source": "notes.html", "title": "Release notes"}),
]

CONNECTOR_CHUNKS = [
    ("Plan body.", {"source": "Team/plan.docx", "title": "plan.docx", "url": "https://drive/1"}),
    ("Spec body.", {"source": "Team/spec.pdf", "title": "spec.pdf"}),
    # Not in the manifest: stays legacy.
    ("Stray body.", {"source": "Team/stray.txt", "title": "stray.txt"}),
]

CONNECTOR_MANIFEST = {
    "format": 1,
    "kind": "connector",
    "settings": "k",
    "files": {
        "drive-1": {"path": "Team/plan.docx", "version": "v1", "url": "https://drive/1", "tokens": 3},
        "drive-2": {"path": "Team/spec.pdf", "version": "v7", "url": "https://drive/2", "tokens": 3},
    },
}


def _upload_source(pg_conn) -> str:
    repo = SourcesRepository(pg_conn)
    source = repo.create(
        "handbook",
        user_id="alice",
        type="local",
        directory_structure={
            "f3a9": {"guide.md": {"type": "text/markdown", "size_bytes": 30, "sha256": "sha-guide"}},
            "notes.html": {"type": "text/html", "size_bytes": 11, "sha256": "sha-notes"},
        },
    )
    source_id = str(source["id"])
    repo.update(source_id, "alice", {"sync_manifest": {"files": {"Справка/guide.md": {"path": "f3a9/guide.md"}}}})
    return source_id


def _connector_source(pg_conn) -> str:
    repo = SourcesRepository(pg_conn)
    source = repo.create(
        "drive", user_id="alice", type="connector:file", remote_data={"provider": "google_drive"},
    )
    source_id = str(source["id"])
    repo.update(source_id, "alice", {"remote_files": CONNECTOR_MANIFEST})
    return source_id


@pytest.fixture
def faiss_store(tmp_path, monkeypatch):
    """Build a FAISS index for a source on local storage and serve it as the configured store."""
    from docsgpt.vectorstore.faiss import FaissStore

    storage = LocalStorage(str(tmp_path))
    embeddings = _CountingEmbeddings()
    monkeypatch.setattr(settings, "VECTOR_STORE", "faiss")

    def _open(source_id, docs_init=None):
        with patch(
            "docsgpt.vectorstore.base.BaseVectorStore._get_embeddings", return_value=embeddings,
        ), patch("docsgpt.vectorstore.faiss.StorageCreator.get_storage", return_value=storage), patch(
            "docsgpt.vectorstore.faiss.settings",
        ) as mock_settings:
            mock_settings.EMBEDDINGS_NAME = "test_model"
            return FaissStore(source_id, "key", docs_init=docs_init)

    def _build(source_id, chunks):
        docs = [SimpleNamespace(page_content=text, metadata=dict(meta)) for text, meta in chunks]
        store = _open(source_id, docs_init=docs)
        store.save_local()
        built = embeddings.calls
        monkeypatch.setattr(
            "docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore",
            lambda *args, **kwargs: _open(source_id),
        )
        return SimpleNamespace(open=lambda: _open(source_id), embedded=lambda: embeddings.calls - built)

    return _build


@pytest.fixture
def qdrant_store(monkeypatch):
    """A Qdrant store in memory for one source, served as the configured store."""
    from docsgpt.vectorstore.qdrant import QdrantStore

    embeddings = _CountingEmbeddings()
    monkeypatch.setattr(settings, "VECTOR_STORE", "qdrant")

    def _build(source_id, chunks):
        with patch(
            "docsgpt.vectorstore.base.BaseVectorStore._get_embeddings", return_value=embeddings,
        ), patch("docsgpt.vectorstore.qdrant.settings") as mock_settings:
            mock_settings.EMBEDDINGS_NAME = "test_model"
            mock_settings.QDRANT_COLLECTION_NAME = "stamp_test"
            mock_settings.QDRANT_LOCATION = ":memory:"
            mock_settings.QDRANT_DISTANCE_FUNC = "Cosine"
            mock_settings.QDRANT_PREFER_GRPC = False
            mock_settings.QDRANT_GRPC_PORT = 6334
            for unset in (
                "QDRANT_URL", "QDRANT_HOST", "QDRANT_PORT", "QDRANT_HTTPS",
                "QDRANT_API_KEY", "QDRANT_PREFIX", "QDRANT_TIMEOUT", "QDRANT_PATH",
            ):
                setattr(mock_settings, unset, None)
            store = QdrantStore(source_id=source_id, embeddings_key="k")
            store.add_texts([text for text, _ in chunks], [dict(meta) for _, meta in chunks])
        built = embeddings.calls
        monkeypatch.setattr(
            "docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", lambda *args, **kwargs: store,
        )
        return SimpleNamespace(open=lambda: store, embedded=lambda: embeddings.calls - built)

    return _build


def _stamped_by_source(store) -> dict:
    return {chunk["metadata"]["source"]: chunk["metadata"] for chunk in store.get_chunks()}


def _mark(pg_conn, source_id):
    row = SourcesRepository(pg_conn).get_any(source_id, "alice")
    return SourceOperationalState.parse(row["metadata"]).documents_stamped


@pytest.mark.unit
class TestStampOnStores:
    @pytest.mark.parametrize("store_fixture", ["faiss_store", "qdrant_store"])
    def test_an_upload_source_is_stamped_without_embedding(self, request, store_fixture, pg_conn, patch_worker_db):
        source_id = _upload_source(pg_conn)
        index = request.getfixturevalue(store_fixture)(source_id, UPLOAD_CHUNKS)

        report = worker.stamp_source_documents(source_id)

        assert report["status"] == "stamped", report
        assert (report["chunks_stamped"], report["chunks_left_legacy"], report["documents_added"]) == (3, 0, 2)
        assert index.embedded() == 0
        chunks = index.open().get_chunks()
        assert len(chunks) == 3
        assert all(chunk["metadata"].get("doc_id") for chunk in chunks)
        by_source = _stamped_by_source(index.open())
        guide_id = str(document_id(source_id, "Справка/guide.md"))
        # Both of the guide's chunks recover its identity, not only the one the by-source map keeps.
        guides = [chunk["metadata"] for chunk in chunks if chunk["metadata"]["source"] == "f3a9/guide.md"]
        assert len(guides) == 2
        for guide in guides:
            assert (guide["doc_id"], guide["path"], guide["filename"], guide["title"]) == (
                guide_id, "Справка/guide.md", "guide.md", "guide.md",
            )
        assert by_source["notes.html"]["title"] == "Release notes"
        rows = {row["doc_key"]: row for row in SourceDocumentsRepository(pg_conn).list_for_source(source_id)}
        assert set(rows) == {"Справка/guide.md", "notes.html"}
        assert rows["Справка/guide.md"]["content_hash"] == "sha-guide"
        assert str(rows["Справка/guide.md"]["id"]) == guide_id
        mark = _mark(pg_conn, source_id)
        assert (mark["version"], mark["done"], mark["legacy"]) == (STAMP_VERSION, True, 0)

    @pytest.mark.parametrize("store_fixture", ["faiss_store", "qdrant_store"])
    def test_a_connector_source_is_stamped_by_provider_id(self, request, store_fixture, pg_conn, patch_worker_db):
        source_id = _connector_source(pg_conn)
        index = request.getfixturevalue(store_fixture)(source_id, CONNECTOR_CHUNKS)

        report = worker.stamp_source_documents(source_id)

        assert report["status"] == "stamped", report
        assert (report["origin"], report["chunks_stamped"], report["chunks_left_legacy"]) == ("google_drive", 2, 1)
        assert index.embedded() == 0
        by_source = _stamped_by_source(index.open())
        assert by_source["Team/plan.docx"]["doc_key"] == "drive-1"
        assert by_source["Team/spec.pdf"]["doc_id"] == str(document_id(source_id, "drive-2"))
        assert by_source["Team/spec.pdf"]["url"] == "https://drive/2"
        assert "doc_id" not in by_source["Team/stray.txt"]
        rows = {row["doc_key"]: row for row in SourceDocumentsRepository(pg_conn).list_for_source(source_id)}
        assert set(rows) == {"drive-1", "drive-2"}
        assert (rows["drive-2"]["upstream_id"], rows["drive-2"]["version"]) == ("drive-2", "v7")
        # The chunk left legacy keeps a document filter on this source reading chunk metadata.
        assert _mark(pg_conn, source_id)["legacy"] == 1

    def test_a_second_run_writes_nothing(self, faiss_store, pg_conn, patch_worker_db, monkeypatch):
        source_id = _upload_source(pg_conn)
        index = faiss_store(source_id, UPLOAD_CHUNKS)
        worker.stamp_source_documents(source_id)
        before = SourcesRepository(pg_conn).get_any(source_id, "alice")["metadata"]
        rewrite = MagicMock(wraps=worker.incremental.rewrite_chunks_metadata)
        monkeypatch.setattr(worker.incremental, "rewrite_chunks_metadata", rewrite)
        upsert = MagicMock()
        monkeypatch.setattr(SourceDocumentsRepository, "upsert", upsert)
        save = MagicMock()
        monkeypatch.setattr("docsgpt.vectorstore.faiss.FaissStore._save_to_storage", save)

        report = worker.stamp_source_documents(source_id)

        assert report["status"] == "stamped"
        assert (report["chunks_stamped"], report["chunks_already_stamped"], report["documents_added"]) == (0, 3, 0)
        assert rewrite.call_args.args[1] == {}
        save.assert_not_called()
        upsert.assert_not_called()
        # Only the visit's time moves: the mark is the same, and no count of visits begun is left.
        after = SourcesRepository(pg_conn).get_any(source_id, "alice")["metadata"]
        assert {**after, "documents_stamped": {**after["documents_stamped"], "at": None}} == {
            **before, "documents_stamped": {**before["documents_stamped"], "at": None},
        }
        assert index.embedded() == 0

    def test_a_dry_run_writes_nothing(self, faiss_store, pg_conn, patch_worker_db):
        source_id = _upload_source(pg_conn)
        index = faiss_store(source_id, UPLOAD_CHUNKS)

        report = worker.stamp_source_documents(source_id, dry_run=True)

        assert (report["status"], report["chunks_stamped"], report["documents"]) == ("dry_run", 3, 2)
        assert not any(chunk["metadata"].get("doc_id") for chunk in index.open().get_chunks())
        assert SourceDocumentsRepository(pg_conn).list_for_source(source_id) == []
        assert _mark(pg_conn, source_id) is None

    def test_rows_follow_the_chunks(self, faiss_store, pg_conn, patch_worker_db, monkeypatch):
        """D39: a failed chunk rewrite writes no row (chunks without rows read as legacy, never the reverse)."""
        source_id = _upload_source(pg_conn)
        faiss_store(source_id, UPLOAD_CHUNKS)
        monkeypatch.setattr(
            worker.incremental, "rewrite_chunks_metadata", MagicMock(side_effect=RuntimeError("store down")),
        )

        report = worker.stamp_source_documents(source_id)

        assert report["status"] == "failed"
        assert SourceDocumentsRepository(pg_conn).list_for_source(source_id) == []
        mark = _mark(pg_conn, source_id)
        assert mark["done"] is False


@pytest.mark.unit
class TestStampSkips:
    def test_a_basic_store_is_left_lazy(self, pg_conn, patch_worker_db, monkeypatch):
        monkeypatch.setattr(settings, "VECTOR_STORE", "milvus")
        create = MagicMock()
        monkeypatch.setattr("docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", create)
        source_id = _upload_source(pg_conn)

        assert worker.stamp_source_documents(source_id) == {
            "source_id": source_id, "status": "skipped", "reason": "store_reembeds",
        }
        assert worker.stamp_pending_sources() == {"sources": [], "skipped": "store_reembeds"}
        create.assert_not_called()
        assert _mark(pg_conn, source_id) is None

    def test_a_wikis_pages_are_stamped_by_page_id(self, faiss_store, pg_conn, patch_worker_db):
        """M09b: wiki pages are documents; chunks embedded before that get their page's identity and a row."""
        wiki = str(SourcesRepository(pg_conn).create("w", user_id="alice", type="wiki", config={"kind": "wiki"})["id"])
        page = "5f1d2c3b-4a59-4e6f-8a7b-9c0d1e2f3a4b"
        built = faiss_store(wiki, [
            ("Alpha body.", {"source": "docs/a.md", "file_path": "docs/a.md", "filename": "docs/a.md",
                             "title": "Alpha", "page_id": page, "version": 2, "content_hash": "h2"}),
        ])

        report = worker.stamp_source_documents(wiki)

        assert (report["status"], report["origin"], report["documents_added"]) == ("stamped", "wiki", 1)
        assert built.embedded() == 0
        [row] = SourceDocumentsRepository(pg_conn).list_for_source(wiki)
        assert (row["id"], row["path"], row["title"], row["version"]) == (
            str(document_id(wiki, page)), "docs/a.md", "Alpha", "2",
        )
        assert _stamped_by_source(built.open())["docs/a.md"]["doc_id"] == row["id"]

    def test_a_busy_source_is_left_for_later(self, pg_conn, patch_worker_db, busy_lock, monkeypatch):
        monkeypatch.setattr(settings, "VECTOR_STORE", "faiss")
        waits = busy_lock()
        source_id = _upload_source(pg_conn)

        assert worker.stamp_source_documents(source_id, wait_seconds=0)["reason"] == "busy"
        assert waits == [0]
        assert _mark(pg_conn, source_id) is None


@pytest.mark.unit
class TestPendingSources:
    def test_the_beat_visits_unfinished_sources_never_visited_first(
        self, faiss_store, pg_conn, patch_worker_db, monkeypatch,
    ):
        repo = SourcesRepository(pg_conn)
        done = _upload_source(pg_conn)
        repo.set_metadata_key(done, "alice", "documents_stamped", {"version": STAMP_VERSION, "done": True, "at": "x"})
        failed = _upload_source(pg_conn)
        repo.set_metadata_key(failed, "alice", "documents_stamped", {"version": STAMP_VERSION, "done": False, "at": "x"})
        older = _upload_source(pg_conn)
        repo.set_metadata_key(older, "alice", "documents_stamped", {"version": STAMP_VERSION - 1, "done": True})
        fresh = _upload_source(pg_conn)
        wiki = str(repo.create("w", user_id="alice", type="wiki")["id"])

        # The rows share one transaction's created_at here, so the three never finished come in any order.
        pending = repo.list_to_stamp("documents_stamped", STAMP_VERSION, 10)
        assert set(pending[:3]) == {older, fresh, wiki} and pending[3:] == [failed]
        assert repo.list_to_stamp("documents_stamped", STAMP_VERSION, 1) == pending[:1]

        visited = []
        monkeypatch.setattr(
            worker, "stamp_source_documents",
            lambda source_id, **kwargs: visited.append((source_id, kwargs)) or {"status": "stamped"},
        )
        report = worker.stamp_pending_sources(limit=2)

        assert visited == [(source_id, {"dry_run": False, "wait_seconds": 0}) for source_id in pending[:2]]
        assert (report["stamped"], report["skipped"], report["failed"]) == (2, 0, 0)

    def test_the_beat_task_runs_the_pending_pass(self, monkeypatch):
        from docsgpt.api.user import tasks

        monkeypatch.setattr(settings, "POSTGRES_URI", "postgresql://x")
        run = MagicMock(return_value={"sources": []})
        monkeypatch.setattr(worker, "stamp_pending_sources", run)

        assert tasks.stamp_documents.run() == {"sources": []}
        run.assert_called_once_with()

"""Tracer: one metadata-rich document per origin adapter, followed through every layer that keeps it.

For each origin the same layers are checked (``_check_layers``):

1. the document's catalog row (``source_documents``): derived id, key, path, filename, title, hash;
2. every chunk's identity fields (``doc_id``, ``doc_key``, ``path``, ``filename``, ``title``, ``url``),
   with ``source`` still the stored path;
3. the retrieval label a citation shows (``labels_from_metadata``);

then an update (a changed, an added and a removed document) and the source's delete.

Real parsing and chunking run; storage and the vector store are in memory, and the API's
``/api/upload_index`` is replaced by creating the source row as it would. Later origins
(web, GitHub, S3, Reddit, Linear, Drive, SharePoint, Confluence) add a class here using the
same helpers; later layers (wiki conversion, citation keys) add a check to ``_check_layers``.
"""

from __future__ import annotations

import hashlib
import io
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Dict, List, Optional

import pytest
from werkzeug.datastructures import FileStorage

from docsgpt import worker
from docsgpt.core.settings import settings
from docsgpt.retriever.labels import labels_from_metadata
from docsgpt.storage.db.document_identity import document_id
from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository

SOURCE_ID = "3f0c9b1e-8d2a-4c5b-9e6f-7a8b9c0d1e2f"
OWNER = "tracer-user"
BASE = "inputs/tracer-user/tracer"

HTML = (
    "<html><head><title>Getting started</title></head>"
    "<body><h1>Setup</h1><p>Install the agent, then point it at your documents.</p></body></html>"
).encode()
NOTES = b"# Plain notes\n\nNothing but notes about the rollout plan.\n"
NOTES_EDITED = b"# Plain notes\n\nThe rollout plan moved to Thursday.\n"
CHAPTER = b"Chapter one of the archived handbook.\n"
ADDED = b"A file added to the folder after the first upload.\n"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class MemoryStorage:
    """The storage calls the ingest and reingest make, over a dict of paths to bytes."""

    def __init__(self) -> None:
        self.files: Dict[str, bytes] = {}

    def save_file(self, file, path: str) -> None:
        self.files[path] = file.read()

    def get_file(self, path: str):
        return io.BytesIO(self.files[path])

    def is_directory(self, path: str) -> bool:
        return any(name.startswith(f"{path}/") for name in self.files)

    def list_files(self, path: str) -> List[str]:
        return sorted(name for name in self.files if name.startswith(f"{path}/"))


class MemoryStore:
    """A vector store as the reingest's stand-in path uses it: list, add and delete chunks."""

    def __init__(self) -> None:
        self.chunks: Dict[str, dict] = {}
        self._next = 0

    def add_chunk(self, text: str, metadata: Optional[dict] = None) -> str:
        self._next += 1
        chunk_id = f"c{self._next}"
        self.chunks[chunk_id] = {"doc_id": chunk_id, "text": text, "metadata": dict(metadata or {})}
        return chunk_id

    def delete_chunk(self, chunk_id: str) -> None:
        self.chunks.pop(chunk_id)

    def get_chunks(self) -> List[dict]:
        return list(self.chunks.values())


@dataclass
class Expected:
    """What one document should look like at every layer."""

    doc_key: str
    filename: str
    title: str
    content: bytes
    url: Optional[str] = None
    stored: Optional[str] = None


def _check_layers(conn, store: MemoryStore, source_id: str, expected: List[Expected]) -> Dict[str, dict]:
    """Assert the catalog, the chunks and the retrieval labels agree on each expected document.

    Returns:
        The catalog rows by key, for a caller's further checks.
    """
    rows = {row["doc_key"]: row for row in SourceDocumentsRepository(conn).list_for_source(source_id)}
    assert set(rows) == {doc.doc_key for doc in expected}
    for doc in expected:
        doc_id = str(document_id(source_id, doc.doc_key))
        row = rows[doc.doc_key]
        assert row["id"] == doc_id
        assert (row["path"], row["filename"], row["title"], row["url"]) == (
            doc.doc_key, doc.filename, doc.title, doc.url,
        )
        assert row["content_hash"] == _sha(doc.content)
        assert row["indexed_at"] is not None

        chunks = [chunk for chunk in store.get_chunks() if chunk["metadata"].get("doc_id") == doc_id]
        assert chunks, f"no chunk of {doc.doc_key}"
        for chunk in chunks:
            meta = chunk["metadata"]
            assert (meta["doc_key"], meta["path"], meta["filename"], meta["title"], meta.get("url")) == (
                doc.doc_key, doc.doc_key, doc.filename, doc.title, doc.url,
            )
            if doc.stored is not None:
                assert meta["source"] == doc.stored
            label = labels_from_metadata(meta, chunk["text"], source_id)
            assert (label["title"], label["filename"]) == (doc.title, doc.filename)
    # No chunk claims a document the catalog doesn't have.
    claimed = {chunk["metadata"].get("doc_id") for chunk in store.get_chunks()}
    assert claimed <= {row["id"] for row in rows.values()}
    return rows


@pytest.fixture
def upload_world(pg_conn, patch_worker_db, published, monkeypatch):
    """Storage, vector store and the API's upload endpoint for an upload source, all in memory or ``pg_conn``."""
    storage = MemoryStorage()
    store = MemoryStore()
    monkeypatch.setattr(worker.StorageCreator, "get_storage", lambda: storage)
    monkeypatch.setattr(
        "docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", lambda *a, **k: store,
    )

    def _embed(docs, folder, source_id, task, **kwargs):
        for doc in docs:
            if str(doc.page_content or "").strip():
                store.add_chunk(doc.page_content, {**doc.metadata, "source_id": str(source_id)})
        return len(store.chunks)

    def _upload_index(full_path, file_data):
        repo = SourcesRepository(pg_conn)
        if repo.get(file_data["id"], file_data["user"]):
            # A redelivered ingest: the API stores the index on the row it made the first time.
            return {}
        repo.create(
            file_data["name"], source_id=file_data["id"], user_id=file_data["user"], type="local",
            file_path=file_data["file_path"], directory_structure=file_data["directory_structure"],
            file_name_map=file_data.get("file_name_map"), model=settings.EMBEDDINGS_NAME,
        )
        return {}

    @contextmanager
    def _lock(source_id, **kwargs):
        yield

    monkeypatch.setattr(worker, "embed_and_store_documents", _embed)
    monkeypatch.setattr(worker, "assert_index_complete", lambda *a, **k: None)
    monkeypatch.setattr(worker, "upload_index", _upload_index)
    monkeypatch.setattr(worker, "source_index_lock", _lock)
    return storage, store


def _stage_upload(storage: MemoryStorage, files: Dict[str, bytes]):
    """Stage files as ``/api/upload`` does and store them; returns its file name map and manifest."""
    import tempfile

    from docsgpt.api.user.sources import upload as upload_api

    with tempfile.TemporaryDirectory() as temp_dir:
        stager = upload_api._UploadStager(temp_dir)
        stager.stage([FileStorage(stream=io.BytesIO(data), filename=name) for name, data in files.items()])
        manifest = {"version": 1, "generation": "g1", "indexed_generation": "g1",
                    "files": upload_api._staged_records(stager)[0]}
        stored = {}
        for local_path, rel_path in stager.pending:
            with open(local_path, "rb") as staged:
                storage.save_file(staged, f"{BASE}/{rel_path}")
            stored[manifest_client(manifest, rel_path)] = rel_path
    return stager.file_name_map, manifest, stored


def manifest_client(manifest: dict, rel_path: str) -> str:
    return next(client for client, entry in manifest["files"].items() if entry["path"] == rel_path)


def _zip(members: Dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return buffer.getvalue()


@pytest.mark.unit
class TestUploadTracer:
    """Uploads, folder files, archive members and files added later: keyed by their original relative path."""

    def test_a_document_is_traced_from_upload_to_delete(self, pg_conn, upload_world, task_self):
        storage, store = upload_world
        file_name_map, manifest, stored = _stage_upload(storage, {
            "гайд/введение.html": HTML,
            "notes/plain.md": NOTES,
            "bundle.zip": _zip({"chapter/one.txt": CHAPTER}),
        })
        html_stored = stored["гайд/введение.html"]
        # The stored name of a non-Latin file is a hash; the catalog keeps the path the user knows (G5).
        assert html_stored != "гайд/введение.html"

        worker.ingest_worker(
            task_self, "inputs", [".html", ".md", ".txt"], "tracer", BASE, "tracer", OWNER,
            file_name_map=file_name_map, sync_manifest=manifest, source_id=SOURCE_ID,
        )

        html = Expected("гайд/введение.html", "введение.html", "Getting started", HTML, stored=html_stored)
        notes = Expected("notes/plain.md", "plain.md", "plain.md", NOTES, stored="notes/plain.md")
        chapter = Expected("chapter/one.txt", "one.txt", "one.txt", CHAPTER)
        first = _check_layers(pg_conn, store, SOURCE_ID, [html, notes, chapter])

        # Update: one file edited, one removed, one added to an existing folder as ``add`` does.
        storage.files[f"{BASE}/notes/plain.md"] = NOTES_EDITED
        storage.files.pop(f"{BASE}/{stored['chapter/one.txt']}")
        added_stored = f"{html_stored.rsplit('/', 1)[0]}/added.md"
        storage.files[f"{BASE}/{added_stored}"] = ADDED
        SourcesRepository(pg_conn).update(
            SOURCE_ID, OWNER, {"file_name_map": {**file_name_map, added_stored: "добавлено.md"}},
        )

        result = worker.reingest_source_worker(task_self, SOURCE_ID, OWNER)

        assert result["status"] == "completed"
        notes_edited = Expected("notes/plain.md", "plain.md", "plain.md", NOTES_EDITED, stored="notes/plain.md")
        added = Expected("гайд/добавлено.md", "добавлено.md", "добавлено.md", ADDED, stored=added_stored)
        second = _check_layers(pg_conn, store, SOURCE_ID, [html, notes_edited, added])
        # The edited document is the same document; the untouched one was not rewritten.
        assert second["notes/plain.md"]["id"] == first["notes/plain.md"]["id"]
        assert second["гайд/введение.html"]["indexed_at"] == first["гайд/введение.html"]["indexed_at"]

        # Delete: the catalog goes with its source.
        assert SourcesRepository(pg_conn).delete(SOURCE_ID, OWNER)
        assert SourceDocumentsRepository(pg_conn).list_for_source(SOURCE_ID) == []

    def test_a_redelivered_ingest_writes_the_same_documents(self, pg_conn, upload_world, task_self):
        storage, store = upload_world
        file_name_map, manifest, _ = _stage_upload(storage, {"a.md": NOTES, "b.md": CHAPTER})
        ids = []
        for _ in range(2):
            store.chunks.clear()
            worker.ingest_worker(
                task_self, "inputs", [".md"], "tracer", BASE, "tracer", OWNER,
                file_name_map=file_name_map, sync_manifest=manifest, source_id=SOURCE_ID,
            )
            rows = _check_layers(pg_conn, store, SOURCE_ID, [
                Expected("a.md", "a.md", "a.md", NOTES), Expected("b.md", "b.md", "b.md", CHAPTER),
            ])
            ids.append(sorted(row["id"] for row in rows.values()))
        assert ids[0] == ids[1]

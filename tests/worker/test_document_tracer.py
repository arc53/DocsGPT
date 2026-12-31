"""Tracer: one metadata-rich document per origin adapter, followed through every layer that keeps it.

For each origin the same layers are checked (``_check_layers``):

1. the document's catalog row (``source_documents``): derived id, key, path, filename, title, hash;
2. every chunk's identity fields (``doc_id``, ``doc_key``, ``path``, ``filename``, ``title``, ``url``),
   with ``source`` still the stored path;
3. the retrieval label a citation shows (``labels_from_metadata``), its ``doc_id`` and a path filter's match;

then an update (a changed, an added and a removed document) and the source's delete.

Real parsing and chunking run; storage and the vector store are in memory, and the API's
``/api/upload_index`` is replaced by creating the source row as it would. The remote origins
(website pages, GitHub, S3, Reddit, Linear) run their real loaders against faked upstream
responses (no network). Later origins (Drive, SharePoint, Confluence) add a class here using
the same helpers; later layers (wiki conversion, citation keys) add a check to ``_check_layers``.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import re
import sys
import types
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Dict, List, Optional
from unittest.mock import patch

import pytest
from werkzeug.datastructures import FileStorage

from docsgpt import worker
from docsgpt.connectors import linear
from docsgpt.connectors.mcp import MCPToolError
from docsgpt.core.settings import settings
from docsgpt.parser.schema.base import Document
from docsgpt.retriever.filters import DocumentFilter
from docsgpt.retriever.labels import labels_from_metadata
from docsgpt.storage.db.document_identity import document_id
from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.vectorstore import staged_rebuild
from docsgpt.vectorstore.base import StagedIndexIncomplete
from docsgpt.vectorstore.staged_rebuild import staging_id
from tests.parser.remote.test_github_archive import _archive_response, _tarball
from tests.parser.remote.test_linear_loader import ISSUE as LINEAR_ISSUE
from tests.parser.remote.test_linear_loader import FakeLinear
from tests.parser.remote.test_website_loader import FakeWeb, page
from tests.worker.test_incremental_sync import MemoryStore as SyncStore

if TYPE_CHECKING:
    from pathlib import Path

    from tests.worker.conftest import Published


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
    """What one document should look like at every layer.

    ``content`` is what its ``content_hash`` hashes (a file's bytes, a remote
    document's text as loaded), or ``None`` when the test can't know it (a
    page's extracted text): the hash is then only checked to be one. ``path``
    defaults to the key (an upload's key is its path). ``stored`` is the
    legacy ``source`` every chunk keeps. ``upstream_id`` is checked when given. ``engine`` is the parse
    record's engine for a document read by a file parser (``None``: not checked).
    ``facts`` are upstream facts (M04, ``document_facts``) the row and every
    chunk must hold, dates as ISO strings; ``origin`` the items every chunk's
    ``origin`` object must hold. ``text`` is a phrase the document's stored
    chunks must hold and ``gone`` one none may hold any more (a changed
    document's new and old text): the store, not only the catalog's hash, has
    the new text. ``indexed`` is whether the row has an ``indexed_at``: a row a
    write that indexed nothing created has none.
    """

    doc_key: str
    filename: str
    title: str
    content: Optional[bytes]
    url: Optional[str] = None
    stored: Optional[str] = None
    path: Optional[str] = None
    upstream_id: Optional[str] = None
    engine: Optional[str] = None
    facts: Optional[Dict[str, str]] = None
    origin: Optional[Dict[str, object]] = None
    text: Optional[str] = None
    gone: Optional[str] = None
    indexed: bool = True


def _row_value(name: str, value):
    """A catalog value as a chunk carries it: an origin time (a timestamp column) as its ISO string in UTC."""
    import datetime

    if name not in ("origin_created_at", "origin_modified_at") or value is None:
        return value
    if isinstance(value, str):
        value = datetime.datetime.fromisoformat(value)
    return value.astimezone(datetime.timezone.utc).isoformat()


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
        path = doc.path or doc.doc_key
        assert row["id"] == doc_id
        assert (row["path"], row["filename"], row["title"], row["url"]) == (path, doc.filename, doc.title, doc.url)
        if doc.content is None:
            assert re.fullmatch(r"[0-9a-f]{64}", row["content_hash"])
        else:
            assert row["content_hash"] == _sha(doc.content)
        if doc.upstream_id is not None:
            assert row["upstream_id"] == doc.upstream_id
        for name, value in (doc.facts or {}).items():
            assert _row_value(name, row[name]) == value, f"{doc.doc_key}: row {name}"
        assert (row["indexed_at"] is not None) is doc.indexed
        if doc.engine is not None:
            assert row["parse"]["engine"] == doc.engine

        chunks = [chunk for chunk in store.get_chunks() if chunk["metadata"].get("doc_id") == doc_id]
        assert chunks, f"no chunk of {doc.doc_key}"
        for chunk in chunks:
            meta = chunk["metadata"]
            assert (meta["doc_key"], meta["path"], meta["filename"], meta["title"], meta.get("url")) == (
                doc.doc_key, path, doc.filename, doc.title, doc.url,
            )
            if doc.stored is not None:
                assert meta["source"] == doc.stored
            for name, value in (doc.facts or {}).items():
                assert meta.get(name) == value, f"{doc.doc_key}: chunk {name}"
            for name, value in (doc.origin or {}).items():
                assert (meta.get("origin") or {}).get(name) == value, f"{doc.doc_key}: chunk origin {name}"
            label = labels_from_metadata(meta, chunk["text"], source_id)
            assert (label["title"], label["filename"]) == (doc.title, doc.filename)
            # The citation keys on the document (D26), and a filter on the path finds it (D28).
            assert label["doc_id"] == doc_id
            assert DocumentFilter.parse(path_prefix=path).matches(meta)
        stored_text = " ".join(chunk["text"] for chunk in chunks)
        if doc.text is not None:
            assert doc.text in stored_text, f"{doc.doc_key}: the new text is not in the store"
        if doc.gone is not None:
            assert doc.gone not in stored_text, f"{doc.doc_key}: the replaced text is still in the store"
    # No chunk claims a document the catalog doesn't have (one added by hand keeps the id of a document gone).
    claimed = {chunk["metadata"].get("doc_id") for chunk in store.get_chunks()
               if chunk["metadata"].get("chunk_origin") != "manual"}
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
            file_name_map=file_name_map, sync_manifest=manifest, source_id=SOURCE_ID, actor_id="ada",
        )

        # M04: each document names who uploaded its bytes (the person, not the owning principal).
        by_ada = {"uploaded_by": "ada"}
        html = Expected(
            "гайд/введение.html", "введение.html", "Getting started", HTML, stored=html_stored, engine="html-markdown",
            origin=by_ada,
        )
        notes = Expected("notes/plain.md", "plain.md", "plain.md", NOTES, stored="notes/plain.md", engine="markdown",
                         origin=by_ada)
        chapter = Expected("chapter/one.txt", "one.txt", "one.txt", CHAPTER, engine="text", origin=by_ada)
        first = _check_layers(pg_conn, store, SOURCE_ID, [html, notes, chapter])
        html_id = first["гайд/введение.html"]["id"]
        html_chunks = {cid: c["text"] for cid, c in store.chunks.items() if c["metadata"].get("doc_id") == html_id}

        # Update: one file edited, one removed, one added to an existing folder as ``add`` does.
        storage.files[f"{BASE}/notes/plain.md"] = NOTES_EDITED
        storage.files.pop(f"{BASE}/{stored['chapter/one.txt']}")
        added_stored = f"{html_stored.rsplit('/', 1)[0]}/added.md"
        storage.files[f"{BASE}/{added_stored}"] = ADDED
        SourcesRepository(pg_conn).update(
            SOURCE_ID, OWNER, {"file_name_map": {**file_name_map, added_stored: "добавлено.md"}},
        )

        result = worker.reingest_source_worker(task_self, SOURCE_ID, OWNER, actor_id="sam")

        assert result["status"] == "completed"
        # The new bytes are sam's; the untouched file is still ada's.
        notes_edited = Expected(
            "notes/plain.md", "plain.md", "plain.md", NOTES_EDITED, stored="notes/plain.md", engine="markdown",
            origin={"uploaded_by": "sam"}, text="moved to Thursday", gone="Nothing but notes",
        )
        added = Expected("гайд/добавлено.md", "добавлено.md", "добавлено.md", ADDED, stored=added_stored,
                         origin={"uploaded_by": "sam"})
        second = _check_layers(pg_conn, store, SOURCE_ID, [html, notes_edited, added])
        # The edited document is the same document; the untouched one was not embedded again: its chunks are the
        # ones the first ingest stored.
        assert second["notes/plain.md"]["id"] == first["notes/plain.md"]["id"]
        assert html_chunks
        assert {cid: c["text"] for cid, c in store.chunks.items() if c["metadata"].get("doc_id") == html_id} == (
            html_chunks
        )
        assert second["гайд/введение.html"]["indexed_at"] == first["гайд/введение.html"]["indexed_at"]

        # Delete: the catalog goes with its source.
        assert SourcesRepository(pg_conn).delete(SOURCE_ID, OWNER)
        assert SourceDocumentsRepository(pg_conn).list_for_source(SOURCE_ID) == []

    def test_a_chunk_added_by_hand_survives_a_reingest_of_its_file(self, pg_conn, upload_world, task_self):
        """D23: the re-ingest replaces the edited file's chunks; the one added to it by hand stays."""
        storage, store = upload_world
        file_name_map, manifest, stored = _stage_upload(storage, {"notes/plain.md": NOTES})
        worker.ingest_worker(
            task_self, "inputs", [".md"], "tracer", BASE, "tracer", OWNER,
            file_name_map=file_name_map, sync_manifest=manifest, source_id=SOURCE_ID,
        )
        store.add_chunk("A note added by hand.", {
            "source": "notes/plain.md", "title": "Mine", "chunk_origin": "manual", "doc_key": "notes/plain.md",
            "doc_id": str(document_id(SOURCE_ID, "notes/plain.md")), "path": "notes/plain.md",
        })

        storage.files[f"{BASE}/notes/plain.md"] = NOTES_EDITED
        assert worker.reingest_source_worker(task_self, SOURCE_ID, OWNER)["status"] == "completed"

        texts = [chunk["text"] for chunk in store.get_chunks()]
        assert "A note added by hand." in texts and any("Thursday" in text for text in texts)
        assert not any("Nothing but notes" in text for text in texts)

    def test_the_parse_record_reaches_the_row_and_each_chunk_knows_its_place(
        self, pg_conn, upload_world, task_self, tmp_path, monkeypatch,
    ):
        pytest.importorskip("anydoc")
        from docsgpt.parser.file import bulk
        from tests.parser.file.test_ocr_parser import _text_pdf

        # The anydoc engine, whatever DOC_PARSER_ENGINE was when bulk was imported.
        monkeypatch.setitem(bulk.DEFAULT_FILE_EXTRACTOR, ".pdf", bulk.get_default_file_extractor(engine="anydoc")[".pdf"])

        storage, store = upload_world
        pdf = _text_pdf(tmp_path / "report.pdf", pages=3, lines=8).read_bytes()
        guide = b"# Guide\n\nWhat this covers.\n\n## Install\n\nRun the installer, then sign in.\n"
        file_name_map, manifest, _ = _stage_upload(storage, {"docs/guide.md": guide, "report.pdf": pdf})
        # Small chunks, so a document has several.
        worker.ingest_worker(
            task_self, "inputs", [".md", ".pdf"], "tracer", BASE, "tracer", OWNER,
            file_name_map=file_name_map, sync_manifest=manifest, source_id=SOURCE_ID,
            config={"chunking": {"max_tokens": 40, "min_tokens": 1}},
        )

        rows = _check_layers(pg_conn, store, SOURCE_ID, [
            Expected("docs/guide.md", "guide.md", "guide.md", guide),
            Expected("report.pdf", "report.pdf", "report.pdf", pdf),
        ])
        # The row keeps what read the file and the file's own numbers.
        assert rows["docs/guide.md"]["parse"]["engine"] == "markdown"
        report = rows["report.pdf"]["parse"]
        assert (report["engine"], report["pages"]) == ("anydoc", 3)
        assert report["settings"] and report["parsed_at"]

        for doc_key in rows:
            doc_id = str(document_id(SOURCE_ID, doc_key))
            chunks = sorted(
                (chunk for chunk in store.get_chunks() if chunk["metadata"]["doc_id"] == doc_id),
                key=lambda chunk: chunk["metadata"]["ordinal"],
            )
            assert [chunk["metadata"]["ordinal"] for chunk in chunks] == list(range(len(chunks)))
            starts = [chunk["metadata"]["char_start"] for chunk in chunks]
            assert starts == sorted(starts)
            for chunk in chunks:
                meta = chunk["metadata"]
                assert meta["char_end"] - meta["char_start"] == len(chunk["text"])
                # No file-level number on a chunk (D20).
                assert not {"parse_engine", "pdf_pages", "parse_warnings"} & set(meta)
                assert not any(key.startswith(("ocr_", "transcript_")) for key in meta)
        guide_paths = [
            chunk["metadata"]["loc"]["heading_path"] for chunk in store.get_chunks()
            if chunk["metadata"]["doc_key"] == "docs/guide.md"
        ]
        assert ["Guide", "Install"] in guide_paths
        assert all(path[0] == "Guide" for path in guide_paths)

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

    def test_a_surviving_file_keeps_its_key_when_the_name_it_lost_to_is_removed(
        self, pg_conn, upload_world, task_self,
    ):
        """Two promoted attachments sent as notes.md are stored as notes.md and notes-2.md.

        Removing the first frees the name notes.md; the survivor's unchanged chunks keep ``doc_key``
        notes-2.md, so its catalog row must keep that key too (no chunk may claim a document the
        catalog dropped).
        """
        storage, store = upload_world
        storage.files[f"{BASE}/notes.md"] = NOTES
        storage.files[f"{BASE}/notes-2.md"] = CHAPTER
        file_name_map = {"notes.md": "notes.md", "notes-2.md": "notes.md"}
        worker.ingest_worker(
            task_self, "inputs", [".md"], "tracer", BASE, "tracer", OWNER,
            file_name_map=file_name_map, source_id=SOURCE_ID,
        )
        _check_layers(pg_conn, store, SOURCE_ID, [
            Expected("notes.md", "notes.md", "notes.md", NOTES, stored="notes.md"),
            Expected("notes-2.md", "notes-2.md", "notes-2.md", CHAPTER, stored="notes-2.md"),
        ])

        storage.files.pop(f"{BASE}/notes.md")
        assert worker.reingest_source_worker(task_self, SOURCE_ID, OWNER)["status"] == "completed"

        _check_layers(pg_conn, store, SOURCE_ID, [
            Expected("notes-2.md", "notes-2.md", "notes-2.md", CHAPTER, stored="notes-2.md"),
        ])

    def test_a_surviving_file_keeps_its_key_on_every_later_reingest(self, pg_conn, upload_world, task_self):
        """The survivor keeps ``notes-2.md`` after a second reingest too, whose tree no longer holds notes.md."""
        storage, store = upload_world
        storage.files[f"{BASE}/notes.md"] = NOTES
        storage.files[f"{BASE}/notes-2.md"] = CHAPTER
        file_name_map = {"notes.md": "notes.md", "notes-2.md": "notes.md"}
        worker.ingest_worker(
            task_self, "inputs", [".md"], "tracer", BASE, "tracer", OWNER,
            file_name_map=file_name_map, source_id=SOURCE_ID,
        )
        storage.files.pop(f"{BASE}/notes.md")
        assert worker.reingest_source_worker(task_self, SOURCE_ID, OWNER)["status"] == "completed"

        storage.files[f"{BASE}/b.md"] = NOTES_EDITED
        assert worker.reingest_source_worker(task_self, SOURCE_ID, OWNER)["status"] == "completed"

        _check_layers(pg_conn, store, SOURCE_ID, [
            Expected("notes-2.md", "notes-2.md", "notes-2.md", CHAPTER, stored="notes-2.md"),
            Expected("b.md", "b.md", "b.md", NOTES_EDITED),
        ])

    def test_a_tree_saved_before_it_recorded_keys_finds_the_survivors_key_in_the_catalog(
        self, pg_conn, upload_world, task_self,
    ):
        storage, store = upload_world
        storage.files[f"{BASE}/notes.md"] = NOTES
        storage.files[f"{BASE}/notes-2.md"] = CHAPTER
        file_name_map = {"notes.md": "notes.md", "notes-2.md": "notes.md"}
        worker.ingest_worker(
            task_self, "inputs", [".md"], "tracer", BASE, "tracer", OWNER,
            file_name_map=file_name_map, source_id=SOURCE_ID,
        )
        storage.files.pop(f"{BASE}/notes.md")
        assert worker.reingest_source_worker(task_self, SOURCE_ID, OWNER)["status"] == "completed"
        # As a release before the record saved it: no entry names its key.
        repo = SourcesRepository(pg_conn)
        tree = repo.get(SOURCE_ID, OWNER)["directory_structure"]
        tree = {name: {k: v for k, v in entry.items() if k != "original_path"} for name, entry in tree.items()}
        repo.update(SOURCE_ID, OWNER, {"directory_structure": tree})

        storage.files[f"{BASE}/b.md"] = NOTES_EDITED
        assert worker.reingest_source_worker(task_self, SOURCE_ID, OWNER)["status"] == "completed"

        _check_layers(pg_conn, store, SOURCE_ID, [
            Expected("notes-2.md", "notes-2.md", "notes-2.md", CHAPTER, stored="notes-2.md"),
            Expected("b.md", "b.md", "b.md", NOTES_EDITED),
        ])
        assert repo.get(SOURCE_ID, OWNER)["directory_structure"]["notes-2.md"]["original_path"] == "notes-2.md"

    def test_a_reingest_counts_the_chunks_added_by_hand_in_the_sources_tokens(
        self, pg_conn, upload_world, task_self,
    ):
        storage, store = upload_world
        storage.files[f"{BASE}/a.md"] = NOTES
        worker.ingest_worker(task_self, "inputs", [".md"], "tracer", BASE, "tracer", OWNER, source_id=SOURCE_ID)
        _hand_entries(pg_conn, 7)

        storage.files[f"{BASE}/b.md"] = CHAPTER
        assert worker.reingest_source_worker(task_self, SOURCE_ID, OWNER)["status"] == "completed"

        row = SourcesRepository(pg_conn).get(SOURCE_ID, OWNER)
        files = row["directory_structure"]
        assert int(row["tokens"]) == files["a.md"]["token_count"] + files["b.md"]["token_count"] + 7


# ---------------------------------------------------------------------------
# Remote origins: website pages, GitHub, S3, Reddit, Linear
# ---------------------------------------------------------------------------


class IndexStore(SyncStore):
    """One index id's chunks in a shared map, so a staged rebuild can be swapped in; counts every embedding."""

    def __init__(self, world: "RemoteWorld", index_id: str) -> None:
        super().__init__()
        self.world = world
        self.index_id = index_id

    def _put(self, text: str, metadata: Optional[dict]) -> str:
        self.world.embedded.append(text)
        return super()._put(text, metadata)

    def promote_staged(self, staging_id, expected=None, in_swap=None):
        staged = self.world.indexes.pop(staging_id, None)
        chunks = dict(staged.chunks) if staged else {}
        if expected is not None and len(chunks) != expected:
            raise StagedIndexIncomplete(f"{len(chunks)} staged chunks, {expected} expected")
        self.chunks = chunks
        self.next_id = max(self.next_id, staged.next_id if staged else 0)
        return len(chunks)


class RemoteWorld:
    """A remote source's run: the real ``remote_worker`` and loaders, upstreams faked by each test."""

    def __init__(self, pg, task) -> None:
        self.pg = pg
        self.task = task
        self.directory = ""
        self.indexes: Dict[str, IndexStore] = {}
        # Every text embedded, staged or live.
        self.embedded: List[str] = []
        # Rebuild under a staging id (pgvector, Qdrant) rather than in place.
        self.staged = False
        # Fail the embedding after this many chunks.
        self.fail_after: Optional[int] = None

    def store(self, index_id: str = SOURCE_ID) -> IndexStore:
        return self.indexes.setdefault(str(index_id), IndexStore(self, str(index_id)))

    def ingest(self, loader: str, source_data):
        return worker.remote_worker(
            self.task, source_data, "tracer", OWNER, loader, directory=self.directory, source_id=SOURCE_ID,
        )

    def sync(self, loader: str, source_data):
        return worker.remote_worker(
            self.task, source_data, "tracer", OWNER, loader, directory=self.directory,
            operation_mode="sync", doc_id=SOURCE_ID,
        )

    def check(self, expected: List[Expected]) -> Dict[str, dict]:
        return _check_layers(self.pg, self.store(), SOURCE_ID, expected)

    def rows(self) -> Dict[str, dict]:
        return {row["doc_key"]: row for row in SourceDocumentsRepository(self.pg).list_for_source(SOURCE_ID)}

    def tree(self) -> dict:
        return SourcesRepository(self.pg).get(SOURCE_ID, OWNER)["directory_structure"]

    def forget_manifest(self) -> None:
        """Drop what the source indexed, so its next sync rebuilds it whole."""
        from sqlalchemy import text

        self.pg.execute(
            text("UPDATE sources SET remote_files = NULL WHERE id = CAST(:id AS uuid)"), {"id": SOURCE_ID},
        )

    def delete(self) -> None:
        assert SourcesRepository(self.pg).delete(SOURCE_ID, OWNER)
        assert SourceDocumentsRepository(self.pg).list_for_source(SOURCE_ID) == []


@pytest.fixture
def remote_world(pg_conn, patch_worker_db, published, monkeypatch, tmp_path, task_self):
    """The remote ingest and sync with an in-memory vector store and the API's upload endpoint faked."""
    world = RemoteWorld(pg_conn, task_self)
    world.directory = str(tmp_path)
    monkeypatch.setattr(
        "docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore",
        lambda store_type, *args, **kwargs: world.store(kwargs.get("source_id") or args[0]),
    )

    def _embed(docs, folder, source_id, task, index_id=None, **kwargs):
        # A rebuild in place starts from nothing; so does a staged one of other chunks than a failed one left.
        target = world.store(index_id or source_id)
        target.delete_index()
        stored = 0
        for doc in docs:
            if not str(doc.page_content or "").strip():
                continue
            if world.fail_after is not None and stored >= world.fail_after:
                raise RuntimeError("embedding service down")
            target.add_texts([doc.page_content], [{**doc.metadata, "source_id": str(source_id)}])
            stored += 1
        return stored

    def _upload_index(full_path, file_data):
        repo = SourcesRepository(pg_conn)
        tree = json.loads(file_data["directory_structure"])
        if repo.get(file_data["id"], file_data["user"]) is None:
            repo.create(
                file_data["name"], source_id=file_data["id"], user_id=file_data["user"], type=file_data["type"],
                remote_data=file_data["remote_data"], directory_structure=tree, model=settings.EMBEDDINGS_NAME,
            )
        elif not file_data.get("staged"):
            repo.update(file_data["id"], file_data["user"], {"directory_structure": tree})
        return {}

    @contextmanager
    def _same_conn():
        yield pg_conn

    @contextmanager
    def _lock(source_id, **kwargs):
        yield

    monkeypatch.setattr(worker, "embed_and_store_documents", _embed)
    monkeypatch.setattr(worker, "assert_index_complete", lambda *a, **k: None)
    monkeypatch.setattr(worker, "upload_index", _upload_index)
    monkeypatch.setattr(worker, "source_index_lock", _lock)
    monkeypatch.setattr(worker, "staged_index_id", lambda source_id: staging_id(str(source_id)) if world.staged else None)
    monkeypatch.setattr(staged_rebuild, "db_session", _same_conn)
    return world


SETUP_URL = "https://docs.example.com/guide/setup"
NOTES_URL = "https://docs.example.com/notes"
FAQ_URL = "https://docs.example.com/faq"
EXTRA_URL = "https://docs.example.com/extra"


def _untitled(body: str) -> tuple:
    return "text/html; charset=utf-8", f"<html><body><main><p>{body}</p></main></body></html>"


def _site(*urls: str) -> dict:
    return {"entries": [{"url": url, "mode": "page"} for url in urls]}


@pytest.fixture
def fake_web():
    """The web the page loaders fetch from: ``pinned_fetch_bytes`` answers from a URL map."""
    stacks = []

    def install(sites):
        from contextlib import ExitStack
        from unittest.mock import patch

        fake = FakeWeb(sites)
        stack = ExitStack()
        stack.enter_context(patch("docsgpt.parser.remote.page_content.pinned_fetch_bytes", fake))
        stack.enter_context(patch("docsgpt.core.url_validation.resolve_hostname", return_value="93.184.216.34"))
        stacks.append(stack)
        return fake

    yield install
    for stack in stacks:
        stack.close()


@pytest.mark.unit
class TestWebsiteTracer:
    """Website (and crawler, sitemap, URL) pages: keyed by their normalised address."""

    def test_a_page_is_traced_from_ingest_to_delete(self, remote_world, fake_web, task_self):
        sites = {
            SETUP_URL: page("Setup guide", "Install the agent, then point it at your documents."),
            NOTES_URL: _untitled("Nothing but notes about the rollout plan, written out in full."),
            FAQ_URL: page("FAQ", "Questions people ask about the rollout, answered at length."),
            EXTRA_URL: page("Extra", "A page added on its own after the source was made."),
        }
        fake_web(sites)
        remote_world.ingest("website", _site(SETUP_URL, NOTES_URL))

        setup = Expected(SETUP_URL, "setup.md", "Setup guide", None, url=SETUP_URL, stored=SETUP_URL,
                         path="guide/setup.md")
        notes = Expected(NOTES_URL, "notes.md", "notes.md", None, url=NOTES_URL, stored=NOTES_URL, path="notes.md")
        first = remote_world.check([setup, notes])
        # The tree names a page by the title the page gave, none when it gave none.
        assert remote_world.tree()["notes.md"].get("title") is None

        # A sync: one page edited, one dropped from the source, one added.
        sites[SETUP_URL] = page("Setup guide", "Install the agent on Thursday, then point it at your documents.")
        result = remote_world.sync("website", _site(SETUP_URL, FAQ_URL))

        assert result["incremental"] is True
        faq = Expected(FAQ_URL, "faq.md", "FAQ", None, url=FAQ_URL, stored=FAQ_URL, path="faq.md")
        second = remote_world.check([setup, faq])
        assert second[SETUP_URL]["id"] == first[SETUP_URL]["id"]
        assert second[SETUP_URL]["content_hash"] != first[SETUP_URL]["content_hash"]

        # A page added and removed on its own (``website_pages_worker``): its row follows its chunks.
        SourcesRepository(remote_world.pg).update(SOURCE_ID, OWNER, {"remote_data": _site(SETUP_URL, FAQ_URL, EXTRA_URL)})
        worker.website_pages_worker(task_self, SOURCE_ID, OWNER, "add", urls=[EXTRA_URL])
        extra = Expected(EXTRA_URL, "extra.md", "Extra", None, url=EXTRA_URL, stored=EXTRA_URL, path="extra.md")
        remote_world.check([setup, faq, extra])

        SourcesRepository(remote_world.pg).update(SOURCE_ID, OWNER, {"remote_data": _site(SETUP_URL, FAQ_URL)})
        worker.website_pages_worker(task_self, SOURCE_ID, OWNER, "remove", pages=[{"path": "extra.md", "url": EXTRA_URL}])
        remote_world.check([setup, faq])

        remote_world.delete()

    def test_a_page_keeps_what_its_response_and_its_meta_say(self, remote_world, fake_web):
        """M04: ETag, Last-Modified, ``<meta>`` author and dates, language and canonical address, from the one fetch."""
        head = (
            "<html lang='en'><head><title>Setup guide</title><meta name='author' content='Ada Lovelace'>"
            "<meta property='article:published_time' content='2024-01-02T03:04:05Z'>"
            "<link rel='canonical' href='https://docs.example.com/guide/setup'></head>"
        )
        body = f"{head}<body><main><p>Install the agent, then point it at your documents.</p></main></body></html>"
        headers = {"ETag": '"v7"', "Last-Modified": "Tue, 05 Mar 2024 10:00:00 GMT"}
        fake_web({SETUP_URL: ("text/html; charset=utf-8", body, headers)})

        remote_world.ingest("website", _site(SETUP_URL))

        remote_world.check([Expected(
            SETUP_URL, "setup.md", "Setup guide", None, url=SETUP_URL, stored=SETUP_URL, path="guide/setup.md",
            facts={"media_type": "text/html", "author": "Ada Lovelace",
                   "origin_created_at": "2024-01-02T03:04:05+00:00"},
            origin={"canonical_url": SETUP_URL, "language": "en"},
        )])
        row = remote_world.rows()[SETUP_URL]
        # Ours, not upstream's: the fetch time is never an origin date, nor is a response header.
        assert row["fetched_at"] is not None and row["origin_modified_at"] is None and row["version"] is None
        for chunk in remote_world.store().get_chunks():
            meta = chunk["metadata"]
            assert (meta["http_etag"], meta["http_last_modified"]) == ('"v7"', headers["Last-Modified"])

    def test_a_resync_where_only_the_validators_moved_rewrites_nothing(self, remote_world, fake_web):
        """A deploy moves ETag and Last-Modified for a page whose text did not change: volatile, so nothing happens."""
        sites = {SETUP_URL: page("Setup guide", "Install the agent, then point it at your documents.") + (
            {"ETag": '"v1"', "Last-Modified": "Tue, 05 Mar 2024 10:00:00 GMT"},
        )}
        fake_web(sites)
        remote_world.ingest("website", _site(SETUP_URL))
        held = {cid: dict(chunk) for cid, chunk in remote_world.store().chunks.items()}
        remote_world.embedded.clear()

        sites[SETUP_URL] = sites[SETUP_URL][:2] + ({"ETag": '"v2"', "Last-Modified": "Wed, 06 Mar 2024 10:00:00 GMT"},)
        result = remote_world.sync("website", _site(SETUP_URL))

        assert remote_world.embedded == []
        assert result.get("files_metadata_updated", 0) == 0 and result.get("files_changed", 0) == 0
        assert remote_world.store().chunks == held

    def test_a_page_that_answers_not_modified_is_kept_without_reading_it(self, remote_world, fake_web):
        """D22: the page's last ETag and Last-Modified are sent back; a 304 keeps its chunks and row as they are."""
        validators = {"ETag": '"v1"', "Last-Modified": "Tue, 05 Mar 2024 10:00:00 GMT"}
        sites = {
            SETUP_URL: page("Setup guide", "Install the agent, then point it at your documents.") + (validators,),
            NOTES_URL: _notes_page(),
        }
        web = fake_web(sites)
        remote_world.ingest("website", _site(SETUP_URL, NOTES_URL))
        setup = {cid: dict(c) for cid, c in remote_world.store().chunks.items() if c["metadata"]["url"] == SETUP_URL}
        before = remote_world.rows()[SETUP_URL]
        remote_world.embedded.clear()

        sites[NOTES_URL] = page("Notes", "The rollout plan moved to Thursday, written out in full.")
        result = remote_world.sync("website", _site(SETUP_URL, NOTES_URL))

        assert (web.headers[SETUP_URL]["If-None-Match"], web.headers[SETUP_URL]["If-Modified-Since"]) == (
            '"v1"', validators["Last-Modified"],
        )
        # No validator from the notes page: asked for as usual.
        assert "If-None-Match" not in (web.headers[NOTES_URL] or {})
        assert (result["files_changed"], result["files_removed"], result.get("files_failed", 0)) == (1, 0, 0)
        assert {cid: c for cid, c in remote_world.store().chunks.items() if cid in setup} == setup
        assert remote_world.rows()[SETUP_URL] == before
        assert "guide" in remote_world.tree() and remote_world.tree()["guide"]["setup.md"]["url"] == SETUP_URL

        # Unchanged again: still kept, and still asked for with its validators next time.
        remote_world.embedded.clear()
        result = remote_world.sync("website", _site(SETUP_URL, NOTES_URL))
        assert (result["files_changed"], result["files_removed"]) == (0, 0) and remote_world.embedded == []
        assert set(remote_world.rows()) == {SETUP_URL, NOTES_URL}

    def test_an_existing_page_gains_its_facts_on_its_next_sync_without_embedding(
        self, remote_world, fake_web, monkeypatch,
    ):
        """The facts are stable metadata (M06a): a page indexed before them is rewritten in place, 0 embeds."""
        from docsgpt.parser.remote import page_content

        fake_web({SETUP_URL: page("Setup guide", "Install the agent, then point it at your documents.") + (
            {"ETag": '"v1"'},
        )})
        with monkeypatch.context() as before:
            before.setattr(page_content, "_page_facts", lambda *args, **kwargs: {})
            remote_world.ingest("website", _site(SETUP_URL))
        assert "version" not in remote_world.store().get_chunks()[0]["metadata"]
        held = sorted(remote_world.store().chunks)
        remote_world.embedded.clear()

        result = remote_world.sync("website", _site(SETUP_URL))

        assert remote_world.embedded == []
        assert (result["files_metadata_updated"], result["files_changed"]) == (1, 0)
        assert sorted(remote_world.store().chunks) == held
        remote_world.check([Expected(
            SETUP_URL, "setup.md", "Setup guide", None, url=SETUP_URL, stored=SETUP_URL, path="guide/setup.md",
            facts={"media_type": "text/html"},
        )])

    def test_two_hosts_serving_one_path_are_two_documents(self, remote_world, fake_web):
        """Finding 1: ``a.example/docs/setup`` and ``b.example/docs/setup`` (both titled "Overview") never merge."""
        a, b = "https://a.example/docs/setup", "https://b.example/docs/setup"
        fake_web({a: page("Overview", "Host A explains its setup in a full sentence."),
                  b: page("Overview", "Host B explains a different setup in a full sentence.")})

        remote_world.ingest("website", _site(a, b))

        rows = remote_world.check([
            Expected(a, "setup.md", "Overview", None, url=a, stored=a, path="a.example/docs/setup.md"),
            Expected(b, "setup.md", "Overview", None, url=b, stored=b, path="b.example/docs/setup.md"),
        ])
        assert rows[a]["id"] != rows[b]["id"]


GITHUB_REPO = "https://github.com/Acme/Handbook"


# The commit the faked tarball holds: its top folder ends with it (``owner-repo-0123abc``).
GITHUB_COMMIT = "0123abc"


def _blob(path: str) -> str:
    return f"https://github.com/Acme/Handbook/blob/{GITHUB_COMMIT}/{path}"


class FakeGitHub(dict):
    """A repository's files (edit the dict to change it), served as GitHub's API serves them.

    The branch's head commit follows the files, so any edit is a new commit.
    A request at a commit the branch lookup returned reads the files as they
    were then; one at the branch reads them as they are. ``requests`` lists
    every URL asked for.
    """

    def __init__(self) -> None:
        super().__init__()
        self.requests: List[str] = []
        # The files at each head commit the branch lookup returned.
        self.commits: Dict[str, Dict[str, bytes]] = {}

    def _at(self, ref: str) -> Dict[str, bytes]:
        return dict(self.commits.get(ref, self))

    @property
    def head(self) -> str:
        return hashlib.sha1(json.dumps({k: v.hex() for k, v in sorted(self.items())}).encode()).hexdigest()

    def get(self, url, *args, **kwargs):  # noqa: D401 - ``requests.get``'s signature
        import base64

        from docsgpt.parser.remote.github_loader import git_blob_sha

        if not isinstance(url, str):
            return super().get(url, *args)
        self.requests.append(url)
        if "/tarball/" in url:
            return _archive_response(_tarball(self._at(url.split("/tarball/", 1)[1])))
        response = _archive_response(b"")
        if "/branches/" in url:
            self.commits[self.head] = dict(self)
            response.json.return_value = {"commit": {"sha": self.head}}
        elif "/git/trees/" in url:
            files = self._at(url.split("/git/trees/", 1)[1].split("?", 1)[0])
            response.json.return_value = {"tree": [
                {"path": path, "type": "blob", "sha": git_blob_sha(data), "size": len(data)}
                for path, data in sorted(files.items())
            ]}
        elif "/contents/" in url:
            path, _, query = url.split("/contents/", 1)[1].partition("?ref=")
            data = self._at(query)[path]
            response.json.return_value = {
                "encoding": "base64", "content": base64.b64encode(data).decode(), "sha": git_blob_sha(data),
            }
        return response

    def downloads(self) -> List[str]:
        """The requests that read file content (the tarball, or a file's contents)."""
        return [url for url in self.requests if "/tarball/" in url or "/contents/" in url]


@pytest.fixture
def github_repo(monkeypatch):
    """The repository the GitHub loader reads, as one tarball; edit the dict to change it."""
    from docsgpt.parser.remote.github_loader import GitHubLoader

    files = FakeGitHub()
    monkeypatch.setattr(settings, "GITHUB_ACCESS_TOKEN", None)
    # Archive mode (one tarball), whatever the environment sets; a per-file test sets the cap to 0 after this.
    monkeypatch.setattr(settings, "GITHUB_INGEST_MAX_ARCHIVE_BYTES", 1 << 20)
    monkeypatch.setattr(GitHubLoader, "get_default_branch", lambda self, repo: "main")
    monkeypatch.setattr("docsgpt.parser.remote.github_loader.requests.get", files.get)
    return files


def _gh(path: str, content: bytes) -> Expected:
    """A GitHub file's expected document: its text as loaded is the file's, stripped; pinned to the commit read."""
    from docsgpt.parser.remote.github_loader import git_blob_sha

    name = path.rsplit("/", 1)[-1]
    return Expected(
        f"acme/handbook:{path}", name, name, content.strip(), url=_blob(path), stored=_blob(path), path=path,
        facts={"version": git_blob_sha(content)}, origin={"branch": "main"},
    )


@pytest.mark.unit
class TestGitHubTracer:
    """GitHub files: keyed ``owner/repo:path``, titled by their file name."""

    def test_a_file_is_traced_from_ingest_to_delete(self, remote_world, github_repo):
        github_repo.update({"README.md": NOTES, "docs/guide.md": CHAPTER})
        remote_world.ingest("github", GITHUB_REPO)
        first = remote_world.check([_gh("README.md", NOTES), _gh("docs/guide.md", CHAPTER)])

        # The chunk links to the commit it was read at, not to the branch that moves on.
        assert all("/blob/main/" not in chunk["metadata"]["url"] for chunk in remote_world.store().get_chunks())

        github_repo.pop("README.md")
        github_repo["docs/guide.md"] = NOTES_EDITED
        github_repo["docs/added.md"] = ADDED
        result = remote_world.sync("github", GITHUB_REPO)

        assert (result["files_added"], result["files_changed"], result["files_removed"]) == (1, 1, 1)
        edited = replace(_gh("docs/guide.md", NOTES_EDITED), text="moved to Thursday", gone="Nothing but notes")
        second = remote_world.check([edited, _gh("docs/added.md", ADDED)])
        key = "acme/handbook:docs/guide.md"
        assert second[key]["id"] == first[key]["id"]

        remote_world.delete()

    def test_a_commit_that_touches_one_file_rewrites_no_other(self, remote_world, github_repo, monkeypatch):
        """The links pin the commit, but a new commit leaves an unchanged file alone: its older permalink holds."""
        from tests.parser.remote import test_github_archive

        github_repo.update({"README.md": NOTES, "docs/guide.md": CHAPTER})
        remote_world.ingest("github", GITHUB_REPO)
        readme = {cid: dict(chunk) for cid, chunk in remote_world.store().chunks.items()
                  if chunk["metadata"]["path"] == "README.md"}
        remote_world.embedded.clear()

        # The next commit edits the guide only.
        monkeypatch.setattr(test_github_archive, "PREFIX", "owner-repo-4567def")
        github_repo["docs/guide.md"] = NOTES_EDITED
        result = remote_world.sync("github", GITHUB_REPO)

        assert (result["files_changed"], result.get("files_metadata_updated", 0)) == (1, 0)
        assert {cid: chunk for cid, chunk in remote_world.store().chunks.items() if cid in readme} == readme
        guide = [c for c in remote_world.store().get_chunks() if c["metadata"]["path"] == "docs/guide.md"]
        new_link = "https://github.com/Acme/Handbook/blob/4567def/docs/guide.md"
        assert guide and all(chunk["metadata"]["url"] == new_link for chunk in guide)
        assert remote_world.rows()["acme/handbook:docs/guide.md"]["url"] == new_link

    def test_a_sync_at_the_same_commit_downloads_nothing(self, remote_world, github_repo):
        """D22: the branch's head commit is the one indexed: no tarball, no embedding, the index as it was."""
        github_repo.update({"README.md": NOTES, "docs/guide.md": CHAPTER})
        remote_world.ingest("github", GITHUB_REPO)
        held = {cid: dict(chunk) for cid, chunk in remote_world.store().chunks.items()}
        github_repo.requests.clear()
        remote_world.embedded.clear()

        result = remote_world.sync("github", GITHUB_REPO)

        assert result["no_changes"] is True
        assert github_repo.downloads() == []
        assert remote_world.embedded == [] and remote_world.store().chunks == held

        # A new commit is read again.
        github_repo["docs/added.md"] = ADDED
        result = remote_world.sync("github", GITHUB_REPO)
        assert result["files_added"] == 1 and len(github_repo.downloads()) == 1

    def test_without_the_tarball_only_files_whose_blob_changed_are_fetched(
        self, remote_world, github_repo, monkeypatch,
    ):
        """D22 on the per-file path: the tree listing's blob ids are compared before any file is fetched."""
        monkeypatch.setattr(settings, "GITHUB_INGEST_MAX_ARCHIVE_BYTES", 0)
        github_repo.update({"README.md": NOTES, "docs/guide.md": CHAPTER})
        remote_world.ingest("github", GITHUB_REPO)
        readme = {cid: dict(chunk) for cid, chunk in remote_world.store().chunks.items()
                  if chunk["metadata"]["path"] == "README.md"}
        github_repo.requests.clear()

        github_repo["docs/guide.md"] = NOTES_EDITED
        result = remote_world.sync("github", GITHUB_REPO)

        assert (result["files_changed"], result["files_added"], result["files_removed"]) == (1, 0, 0)
        # Read at the commit the sync's fingerprint saw.
        assert [url.rsplit("/contents/", 1)[1] for url in github_repo.downloads()] == [
            f"docs/guide.md?ref={github_repo.head}",
        ]
        assert {cid: c for cid, c in remote_world.store().chunks.items() if cid in readme} == readme
        assert set(remote_world.rows()) == {"acme/handbook:README.md", "acme/handbook:docs/guide.md"}

    def test_an_existing_source_gains_its_identity_on_its_next_sync_without_embedding(
        self, remote_world, github_repo, monkeypatch,
    ):
        """``doc_id``/``doc_key`` are stable metadata (M06a): a source indexed before them is rewritten in place."""
        from docsgpt.parser.remote.github_loader import GitHubLoader

        def _before(repo_name, branch, file_path, text, facts=None):
            # The loader's documents before identity: titled by their path, no key, no upstream facts.
            return Document(text=text, doc_id=file_path, extra_info={
                "title": file_path, "source": f"https://github.com/{repo_name}/blob/{branch}/{file_path}",
            })

        github_repo.update({"README.md": NOTES, "docs/guide.md": CHAPTER})
        with monkeypatch.context() as before:
            before.setattr(GitHubLoader, "_document", staticmethod(_before))
            # An older release: its fingerprint is not this one's, so the upgrade's first sync reads the files.
            before.setattr("docsgpt.version.__version__", "0.0.1")
            remote_world.ingest("github", GITHUB_REPO)
        assert remote_world.rows() == {}
        assert not any("doc_id" in chunk["metadata"] for chunk in remote_world.store().get_chunks())
        held = sorted(remote_world.store().chunks)
        remote_world.embedded.clear()

        result = remote_world.sync("github", GITHUB_REPO)

        assert remote_world.embedded == []
        assert (result["files_metadata_updated"], result["files_changed"], result["files_added"]) == (2, 0, 0)
        assert sorted(remote_world.store().chunks) == held
        # Nothing was indexed again: the rows they gain have no index date.
        remote_world.check([
            replace(_gh("README.md", NOTES), indexed=False), replace(_gh("docs/guide.md", CHAPTER), indexed=False),
        ])


class FakeBucket:
    """An S3 client over a dict of object keys to bytes."""

    meta = SimpleNamespace(endpoint_url=None)

    def __init__(self) -> None:
        self.objects: Dict[str, bytes] = {}
        # ``GetObject`` fields beside the body, by key (``ETag``, ``VersionId``, ``ContentType``...).
        self.heads: Dict[str, dict] = {}
        # The keys ``GetObject`` was asked for, in order.
        self.reads: List[str] = []
        # Keys whose ``GetObject`` fails (``ClientError`` code), though they are listed.
        self.failing: Dict[str, str] = {}

    def etag(self, key: str) -> str:
        """The object's ETag: what its head says, else one of its bytes, as S3 gives one per content."""
        return self.heads.get(key, {}).get("ETag") or f'"{hashlib.md5(self.objects[key]).hexdigest()}"'

    def get_paginator(self, name):
        return SimpleNamespace(paginate=lambda Bucket, Prefix: [
            {"Contents": [
                {"Key": key, "ETag": self.etag(key), "Size": len(self.objects[key]),
                 **({"LastModified": self.heads[key]["LastModified"]}
                    if "LastModified" in self.heads.get(key, {}) else {})}
                for key in sorted(self.objects) if key.startswith(Prefix)
            ]}
        ])

    def get_object(self, Bucket, Key):
        from botocore.exceptions import ClientError

        self.reads.append(Key)
        if Key in self.failing:
            raise ClientError({"Error": {"Code": self.failing[Key], "Message": "nope"}}, "GetObject")
        return {"ETag": self.etag(Key), **self.heads.get(Key, {}), "Body": io.BytesIO(self.objects[Key])}


S3_DATA = {"aws_access_key_id": "key", "aws_secret_access_key": "secret", "bucket": "tracer-bucket"}


@pytest.fixture
def bucket(monkeypatch):
    from unittest.mock import MagicMock

    from docsgpt.parser.remote import s3_loader

    fake = FakeBucket()

    def _init_client(self, key_id, secret, region_name="us-east-1", endpoint_url=None, bucket=None):
        self.s3_client = fake
        return bucket

    monkeypatch.setattr(s3_loader, "boto3", MagicMock())
    monkeypatch.setattr(s3_loader.S3Loader, "_init_client", _init_client)
    return fake


def _s3(key: str, content: bytes) -> Expected:
    name = key.rsplit("/", 1)[-1]
    address = f"s3://tracer-bucket/{key}"
    return Expected(address, name, name, content.strip(), stored=address, path=key,
                    facts={"version": f'"{hashlib.md5(content).hexdigest()}"'})


@pytest.mark.unit
class TestS3Tracer:
    """S3 objects: keyed ``s3://bucket/key``, in the tree at their object key, with no back-link."""

    def test_an_object_is_traced_from_ingest_to_delete(self, remote_world, bucket):
        bucket.objects.update({"docs/plain.md": NOTES, "chapter.txt": CHAPTER})
        remote_world.ingest("s3", S3_DATA)
        first = remote_world.check([_s3("docs/plain.md", NOTES), _s3("chapter.txt", CHAPTER)])

        bucket.objects["docs/plain.md"] = NOTES_EDITED
        bucket.objects.pop("chapter.txt")
        bucket.objects["docs/added.md"] = ADDED
        remote_world.sync("s3", S3_DATA)

        second = remote_world.check([_s3("docs/plain.md", NOTES_EDITED), _s3("docs/added.md", ADDED)])
        key = "s3://tracer-bucket/docs/plain.md"
        assert second[key]["id"] == first[key]["id"]

        remote_world.delete()

    def test_only_objects_whose_etag_changed_are_read(self, remote_world, bucket):
        """D22: an unchanged listing reads no object; a changed one reads only the objects whose ETag moved."""
        bucket.objects.update({"docs/plain.md": NOTES, "chapter.txt": CHAPTER})
        remote_world.ingest("s3", S3_DATA)
        bucket.reads.clear()
        remote_world.embedded.clear()

        assert remote_world.sync("s3", S3_DATA)["no_changes"] is True
        assert bucket.reads == [] and remote_world.embedded == []

        bucket.objects["docs/plain.md"] = NOTES_EDITED
        result = remote_world.sync("s3", S3_DATA)

        assert bucket.reads == ["docs/plain.md"]
        assert (result["files_changed"], result["files_removed"]) == (1, 0)
        remote_world.check([_s3("docs/plain.md", NOTES_EDITED), _s3("chapter.txt", CHAPTER)])

    def test_an_object_that_cannot_be_read_keeps_its_chunks(self, remote_world, bucket):
        """D1 for S3: listed but unreadable (a permission, a throttle) is a failed fetch, not a removal."""
        bucket.objects.update({"docs/plain.md": NOTES, "chapter.txt": CHAPTER})
        remote_world.ingest("s3", S3_DATA)
        bucket.objects["chapter.txt"] = CHAPTER + b"More.\n"
        bucket.failing["chapter.txt"] = "SlowDown"

        result = remote_world.sync("s3", S3_DATA)

        assert result["files_failed"] == 1 and result["files_removed"] == 0
        assert remote_world.rows()["s3://tracer-bucket/chapter.txt"]["fetch_failures"] == 1
        remote_world.check([_s3("docs/plain.md", NOTES), _s3("chapter.txt", CHAPTER)])

    def test_an_object_keeps_what_get_object_says_and_a_pdf_its_parser_metadata(self, remote_world, bucket, monkeypatch):
        """M04 and finding 6: ETag, VersionId, LastModified, ContentType, user metadata; a PDF's parser fields."""
        import datetime
        from pathlib import Path

        from docsgpt.parser.file import bulk

        pdf = (Path(__file__).parents[1] / "e2e/fixtures/docs/small.pdf").read_bytes()
        # Whatever the PDF parser in use says about the file it just read.
        monkeypatch.setattr(
            bulk.DEFAULT_FILE_EXTRACTOR[".pdf"], "get_file_metadata",
            lambda file: {"parse_engine": "pdf-engine", "pdf_pages": 1},
        )
        bucket.objects.update({"reports/q1.pdf": pdf})
        bucket.heads["reports/q1.pdf"] = {
            "ETag": '"e1"', "VersionId": "v-9", "ContentType": "application/pdf", "ContentLength": len(pdf),
            "LastModified": datetime.datetime(2024, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc),
            "Metadata": {"department": "finance"},
        }

        remote_world.ingest("s3", S3_DATA)

        address = "s3://tracer-bucket/reports/q1.pdf"
        remote_world.check([Expected(
            address, "q1.pdf", "q1.pdf", None, stored=address, path="reports/q1.pdf",
            facts={"version": '"e1"', "media_type": "application/pdf",
                   "origin_modified_at": "2024-01-02T03:04:05+00:00"},
            origin={"version_id": "v-9", "size": len(pdf),
                    "metadata": [{"name": "department", "value": "finance"}]},
        )])
        # The parser's record of the file reaches the row (M05); file-level keys never reach a chunk (D20).
        row = remote_world.rows()[address]
        assert (row["parse"]["engine"], row["parse"]["pages"]) == ("pdf-engine", 1)
        assert all("parse_engine" not in chunk["metadata"] for chunk in remote_world.store().get_chunks())


class FakeReddit:
    """``praw`` with one listing whose posts a test edits."""

    def __init__(self) -> None:
        self.posts: List[SimpleNamespace] = []
        self.module = types.ModuleType("praw")
        listing = SimpleNamespace(new=lambda limit: list(self.posts))
        reddit = SimpleNamespace(subreddit=lambda name: listing)
        self.module.Reddit = lambda **kwargs: reddit

    def post(self, post_id: str, title: str, body: str) -> None:
        self.posts.append(SimpleNamespace(
            id=post_id, title=title, selftext=body, subreddit_name_prefixed="r/docs", score=1,
            url=f"https://www.reddit.com/r/docs/comments/{post_id}/", author="someone",
        ))


REDDIT_DATA = json.dumps({
    "client_id": "id", "client_secret": "secret", "user_agent": "tracer", "search_queries": ["docs"],
    "categories": ["new"],
})


@pytest.fixture
def reddit(monkeypatch):
    fake = FakeReddit()
    monkeypatch.setitem(sys.modules, "praw", fake.module)
    return fake


def _post(post_id: str, title: str, body: str, path: str) -> Expected:
    link = f"https://www.reddit.com/r/docs/comments/{post_id}/"
    return Expected(f"reddit:{post_id}", path, title, body.encode(), url=link, stored=link, path=path)


@pytest.mark.unit
class TestRedditTracer:
    """Reddit posts: keyed ``reddit:<id>``, never by title (finding 18)."""

    def test_a_post_is_traced_from_ingest_to_delete(self, remote_world, reddit):
        reddit.post("abc1", "Release notes", "What shipped in the release, in a full paragraph.")
        reddit.post("abc2", "Roadmap", "What ships next quarter, in a full paragraph.")
        remote_world.ingest("reddit", REDDIT_DATA)
        first = remote_world.check([
            _post("abc1", "Release notes", "What shipped in the release, in a full paragraph.",
                  "Release notes (abc1).md"),
            _post("abc2", "Roadmap", "What ships next quarter, in a full paragraph.", "Roadmap (abc2).md"),
        ])

        reddit.posts[0].selftext = "What shipped in the release, corrected."
        reddit.posts.pop(1)
        reddit.post("abc3", "Hiring", "Open roles on the team, in a full paragraph.")
        remote_world.sync("reddit", REDDIT_DATA)

        second = remote_world.check([
            _post("abc1", "Release notes", "What shipped in the release, corrected.", "Release notes (abc1).md"),
            _post("abc3", "Hiring", "Open roles on the team, in a full paragraph.", "Hiring (abc3).md"),
        ])
        assert second["reddit:abc1"]["id"] == first["reddit:abc1"]["id"]

        remote_world.delete()

    def test_a_link_post_keeps_its_permalink_and_the_article_it_links_to(self, remote_world, reddit):
        """M04: the document is the post, so its link is the permalink; the linked article is kept beside it."""
        body = "Why the rollout moved, discussed in a full paragraph."
        reddit.posts.append(SimpleNamespace(
            id="lnk1", title="Rollout article", selftext=body, subreddit_name_prefixed="r/docs", score=7,
            num_comments=4, url="https://blog.example.com/rollout", permalink="/r/docs/comments/lnk1/rollout/",
            author=SimpleNamespace(name="ada"), created_utc=1704164645.0, edited=False,
        ))

        remote_world.ingest("reddit", REDDIT_DATA)

        permalink = "https://www.reddit.com/r/docs/comments/lnk1/rollout/"
        remote_world.check([Expected(
            "reddit:lnk1", "Rollout article (lnk1).md", "Rollout article", body.encode(), url=permalink,
            stored=permalink, path="Rollout article (lnk1).md",
            facts={"upstream_id": "lnk1", "author": "ada", "origin_created_at": "2024-01-02T03:04:05+00:00"},
            origin={"linked_url": "https://blog.example.com/rollout"},
        )])

    def test_two_posts_with_one_title_stay_two_documents_and_a_slash_makes_no_folder(self, remote_world, reddit):
        reddit.post("w1", "Weekly thread", "The first week's thread, in a full paragraph.")
        reddit.post("w2", "Weekly thread", "The second week's thread, in a full paragraph.")
        reddit.post("s1", "A/B testing", "How the team runs experiments, in a full paragraph.")

        remote_world.ingest("reddit", REDDIT_DATA)

        rows = remote_world.rows()
        assert set(rows) == {"reddit:w1", "reddit:w2", "reddit:s1"}
        assert rows["reddit:w1"]["id"] != rows["reddit:w2"]["id"]
        assert rows["reddit:s1"]["title"] == "A/B testing"
        tree = remote_world.tree()
        assert sorted(tree) == ["A B testing (s1).md", "Weekly thread (w1).md", "Weekly thread (w2).md"]
        assert all("type" in entry for entry in tree.values())


LINEAR_DATA = {
    "connection_id": "conn-1", "teams": [{"id": "team-1", "key": "ENG", "name": "Engineering"}],
    "projects": [{"id": "project-1", "name": "Acme"}], "include_documents": True, "include_comments": False,
}
LAUNCH_URL = "https://linear.app/acme/document/launch-plan-d1"


@pytest.fixture
def linear_workspace(monkeypatch):
    """Linear's MCP server for the source's connection; edit ``issues`` and ``documents`` to change it."""
    from docsgpt.parser.remote import linear_loader

    state = SimpleNamespace(
        issues=[dict(LINEAR_ISSUE)],
        documents=[{"id": "d1", "title": "Launch plan", "content": "We ship on Monday.", "url": LAUNCH_URL}],
        # What the connected account can see: a pick that lists empty is looked up here.
        teams=[{"id": "team-1", "key": "ENG", "name": "Engineering"}],
        projects=[{"id": "project-1", "name": "Acme"}],
    )
    session = FakeLinear({
        "list_issues": lambda args: {"issues": list(state.issues)},
        "list_documents": lambda args: {"documents": list(state.documents)},
        "list_teams": lambda args: {"teams": list(state.teams)},
        "list_projects": lambda args: {"projects": list(state.projects)},
    })
    state.session = session
    monkeypatch.setattr(settings, "LINEAR_MAX_ISSUES", 1)
    monkeypatch.setattr(settings, "LINEAR_MAX_DOCUMENTS", 1)
    monkeypatch.setattr(linear_loader, "_connection", lambda connection_id: {"id": connection_id})
    monkeypatch.setattr(
        linear_loader, "run_connection_session", lambda connection, url, work: asyncio.run(work(session)),
    )
    return state


@pytest.mark.unit
class TestLinearTracer:
    """Linear issues and documents: keyed ``linear:issue:<id>`` and ``linear:doc:<id>``."""

    def test_an_issue_and_a_document_are_traced_from_ingest_to_delete(self, remote_world, linear_workspace):
        remote_world.ingest("linear", LINEAR_DATA)

        # D16: the issue's fields are structured on the document (and still in its body), its times in full.
        issue = Expected(
            "linear:issue:ENG-1310", "ENG-1310.md", "ENG-1310: Fix the loader", None,
            url=LINEAR_ISSUE["url"], stored=LINEAR_ISSUE["url"], path="ENG/ENG-1310.md",
            facts={"upstream_id": "ENG-1310", "origin_created_at": "2026-09-20T10:00:00+00:00",
                   "origin_modified_at": "2026-09-25T09:30:00+00:00"},
            origin={"state": "In Progress", "assignee": "Sam", "priority": "High", "labels": ["bug", "ui"],
                    "project": "Acme", "team": "Engineering"},
        )
        launch = Expected("linear:doc:d1", "Launch plan.md", "Launch plan", None, url=LAUNCH_URL, stored=LAUNCH_URL,
                          path="Acme/Documents/Launch plan.md", facts={"upstream_id": "d1"},
                          origin={"project": "Acme", "project_id": "project-1"})
        first = remote_world.check([issue, launch])

        linear_workspace.issues[0]["description"] = "The spinner is gone."
        linear_workspace.documents.clear()
        remote_world.sync("linear", LINEAR_DATA)

        second = remote_world.check([issue])
        assert second[issue.doc_key]["id"] == first[issue.doc_key]["id"]
        assert second[issue.doc_key]["content_hash"] != first[issue.doc_key]["content_hash"]

        remote_world.delete()

    @staticmethod
    def _prepare(world: RemoteWorld, mode: str, data: Optional[dict] = None) -> None:
        """Seed the same indexed source, with or without a usable incremental manifest."""
        world.ingest("linear", data or LINEAR_DATA)
        world.staged = mode == "staged"
        if mode != "incremental":
            world.forget_manifest()
        world.embedded.clear()

    @pytest.mark.parametrize("mode", ["incremental", "rebuild", "staged"])
    def test_reordered_overlapping_picks_keep_both_later_page_winners(
        self, remote_world: RemoteWorld, linear_workspace: SimpleNamespace, published: Published, mode: str,
    ) -> None:
        """A reversed selection keeps the same catalog and only hydrates each winning issue once."""
        world = remote_world
        session = linear_workspace.session
        session.schemas = {
            **session.schemas,
            "list_issues": {"properties": {"team": {}, "project": {}, "cursor": {}}},
        }

        def issues(args: dict) -> dict:
            if args.get("cursor"):
                return {"issues": [{
                    "id": "issue-uuid", "identifier": "ENG-9", "descriptionTruncated": True, "updatedAt": "2026-10-11",
                }]}
            more = args.get("team") == "b" or args.get("project") == "q"
            return {"issues": [LINEAR_ISSUE], "nextCursor": "later" if more else None}

        def documents(args: dict) -> dict:
            if args.get("cursor"):
                return {"documents": [{"id": "doc-uuid", "title": "New plan", "updatedAt": "2026-10-11"}]}
            cursor = "later" if args["projectId"] == "q" else None
            return {"documents": linear_workspace.documents, "nextCursor": cursor}

        session.handlers.update(
            list_issues=issues, list_documents=documents, get_document=lambda args: {"content": "New plan."},
            get_issue=lambda args: {"description": "New issue."}, list_comments=lambda args: [{"body": "New comment."}],
        )
        data = {**LINEAR_DATA, "include_comments": True, "teams": ["a", "b"], "projects": ["p", "q"]}
        self._prepare(world, mode, data)
        before = {key: row["id"] for key, row in world.rows().items()}
        assert set(before) == {"linear:issue:issue-uuid", "linear:doc:doc-uuid"}
        session.calls.clear()
        result = world.sync("linear", {**data, "teams": ["b", "a"], "projects": ["q", "p"]})
        assert result["limited"] is published[-1][1]["limited"] is True
        assert {key: row["id"] for key, row in world.rows().items()} == before
        assert {chunk["metadata"]["doc_key"] for chunk in world.store().get_chunks()} == set(before)
        assert session.called("get_issue") == [{"id": "issue-uuid"}]
        assert session.called("list_comments") == [{"issueId": "issue-uuid"}]
        assert session.called("get_document") == [{"id": "doc-uuid"}]
        if mode == "incremental":
            assert result["incremental"] and not world.embedded

    @pytest.mark.parametrize("mode", ["incremental", "rebuild", "staged"])
    @pytest.mark.parametrize("kind", ["issues", "documents"])
    @pytest.mark.parametrize("cause", ["cursor", "budget"])
    def test_incomplete_coverage_leaves_the_whole_index_unchanged(
        self, remote_world: RemoteWorld, linear_workspace: SimpleNamespace, published: Published,
        monkeypatch: pytest.MonkeyPatch, mode: str, kind: str, cause: str,
    ) -> None:
        """Even a successful listing of the other kind cannot authorize a partial replacement."""
        world = remote_world
        self._prepare(world, mode)
        repo = SourcesRepository(world.pg)
        before = world.store().get_chunks(), world.rows(), world.tree(), repo.get_remote_files(SOURCE_ID)
        linear_workspace.issues[0]["description"] = "This change must wait."
        linear_workspace.documents[0]["content"] = "This change must wait too."
        monkeypatch.setattr(settings, "LINEAR_MAX_PAGES", 2)

        def stuck(args: dict) -> dict:
            cursor = "repeat" if cause == "cursor" else args.get("cursor", "") + "x"
            return {kind: [], "hasNextPage": True, "cursor": cursor}

        linear_workspace.session.handlers[f"list_{kind}"] = stuck
        published.clear()
        with pytest.raises(linear.IncompleteListing):
            world.sync("linear", LINEAR_DATA)
        assert world.embedded == []
        assert world.store().delete_calls == 0
        assert set(world.indexes) == {SOURCE_ID}
        assert (world.store().get_chunks(), world.rows(), world.tree(), repo.get_remote_files(SOURCE_ID)) == before
        assert published.kinds() == ["source.ingest.queued", "source.ingest.failed"]
        assert published[-1][1]["reason"] == ("linear_page_limit" if cause == "budget" else "linear_incomplete")

    @pytest.mark.parametrize("mode", ["incremental", "rebuild", "staged"])
    def test_newer_winners_evict_older_records_and_confirmed_deletions_remove_them(
        self, remote_world: RemoteWorld, linear_workspace: SimpleNamespace, published: Published, mode: str,
    ) -> None:
        """An intentional cap is publishable. Removing the winner upstream also updates the index."""
        world = remote_world
        self._prepare(world, mode)
        assert published[-1][1]["limited"] is False  # exactly at both caps, nothing excluded
        linear_workspace.issues.append({**LINEAR_ISSUE, "id": "ENG-1", "updatedAt": "2026-12-01"})
        linear_workspace.documents.append({
            "id": "d2", "title": "Follow-up", "content": "After launch.", "updatedAt": "2026-12-01",
        })
        result = world.sync("linear", LINEAR_DATA)
        assert bool(result.get("incremental")) == (mode == "incremental")
        assert set(world.rows()) == {"linear:issue:ENG-1", "linear:doc:d2"}
        assert {chunk["metadata"]["doc_key"] for chunk in world.store().get_chunks()} == set(world.rows())
        assert result["limited"] is published[-1][1]["limited"] is True
        assert "partial" not in result

        linear_workspace.documents.clear()
        linear_workspace.issues.pop(0)
        if mode != "incremental":
            world.forget_manifest()
        assert world.sync("linear", LINEAR_DATA)["limited"] is False
        assert set(world.rows()) == {"linear:issue:ENG-1"}
        assert {chunk["metadata"]["doc_key"] for chunk in world.store().get_chunks()} == set(world.rows())

    @pytest.mark.parametrize("mode", ["incremental", "rebuild", "staged"])
    def test_confirmed_empty_listing_deletes_the_last_records(
        self, remote_world: RemoteWorld, linear_workspace: SimpleNamespace, published: Published,
        monkeypatch: pytest.MonkeyPatch, mode: str,
    ) -> None:
        """The real embedding pipeline rejects empty batches. A confirmed deletion needs no embeddings."""
        world = remote_world
        session = linear_workspace.session
        self._prepare(world, mode)
        assert not session.called("list_teams") and not session.called("list_projects")
        linear_workspace.issues.clear()
        linear_workspace.documents.clear()
        monkeypatch.setattr(worker, "embed_and_store_documents", lambda *a, **k: pytest.fail("empty embedding"))
        result = world.sync("linear", LINEAR_DATA)
        # The account still sees both picks, archived projects included: that is what allows the deletion.
        assert len(session.called("list_teams")) == 1
        assert [args["includeArchived"] for args in session.called("list_projects")] == [True]
        assert not result.get("partial") and not result["limited"]
        assert published[-1][0] == "source.ingest.completed"
        assert world.store().get_chunks() == []
        assert world.rows() == world.tree() == {}
        assert SourcesRepository(world.pg).get_remote_files(SOURCE_ID)["files"] == {}
        linear_workspace.issues.append(dict(LINEAR_ISSUE))
        assert world.sync("linear", LINEAR_DATA)["files_added"] == 1
        assert set(world.rows()) == {"linear:issue:ENG-1310"}

    @staticmethod
    def _state(world: RemoteWorld) -> tuple:
        """Everything a failed sync must leave as it was."""
        return (
            world.store().get_chunks(), world.rows(), world.tree(),
            SourcesRepository(world.pg).get_remote_files(SOURCE_ID),
        )

    @staticmethod
    def _refuse_lookup(workspace: SimpleNamespace, cause: str) -> None:
        """Make both lookups unable to confirm any pick."""
        def refused(args: dict) -> dict:
            raise MCPToolError("access denied")

        for kind in ("teams", "projects"):
            workspace.session.handlers[f"list_{kind}"] = {
                "not listed": lambda args, kind=kind: {kind: [{"id": "another", "name": "Another"}]},
                "refused": refused,
                "incomplete": lambda args, kind=kind: {kind: [], "hasNextPage": True},
            }[cause]

    @pytest.mark.parametrize("mode", ["incremental", "rebuild", "staged"])
    @pytest.mark.parametrize("cause", ["not listed", "refused", "incomplete"])
    def test_an_empty_listing_without_confirmed_access_keeps_the_index(
        self, remote_world: RemoteWorld, linear_workspace: SimpleNamespace, published: Published, mode: str, cause: str,
    ) -> None:
        """An empty answer can also mean the account lost the team, so it is no proof of a deletion on its own."""
        world = remote_world
        self._prepare(world, mode)
        before = self._state(world)
        linear_workspace.issues.clear()
        linear_workspace.documents.clear()
        self._refuse_lookup(linear_workspace, cause)
        with pytest.raises(linear.UnconfirmedPicks, match="team Engineering, project Acme"):
            world.sync("linear", LINEAR_DATA)
        assert self._state(world) == before
        assert world.store().delete_calls == 0 and world.embedded == []
        kind, payload = published[-1]
        assert kind == "source.ingest.failed"
        assert payload["reason"] == "linear_unconfirmed" and payload["picks"] == ["Engineering", "Acme"]

    @pytest.mark.parametrize("mode", ["incremental", "rebuild", "staged"])
    @pytest.mark.parametrize("visible", [True, False])
    def test_one_empty_pick_among_several_needs_its_own_confirmation(
        self, remote_world: RemoteWorld, linear_workspace: SimpleNamespace, published: Published,
        monkeypatch: pytest.MonkeyPatch, mode: str, visible: bool,
    ) -> None:
        """The other team's issues say nothing about the team that went empty."""
        world = remote_world
        monkeypatch.setattr(settings, "LINEAR_MAX_ISSUES", 5)
        ops = {**LINEAR_ISSUE, "id": "OPS-7", "team": "Operations"}
        listed = {"team-1": [dict(LINEAR_ISSUE)], "team-2": [ops]}
        linear_workspace.session.handlers["list_issues"] = lambda args: {"issues": listed[args["team"]]}
        teams = [{"id": "team-1", "key": "ENG", "name": "Engineering"}, {"id": "team-2", "key": "OPS", "name": "Operations"}]
        data = {**LINEAR_DATA, "teams": teams, "projects": [], "include_documents": False}
        self._prepare(world, mode, data)
        before = self._state(world)
        listed["team-2"] = []
        linear_workspace.teams[:] = teams if visible else teams[:1]
        if visible:
            world.sync("linear", data)
            assert set(world.rows()) == {"linear:issue:ENG-1310"}
            assert {chunk["metadata"]["doc_key"] for chunk in world.store().get_chunks()} == {"linear:issue:ENG-1310"}
            return
        with pytest.raises(linear.UnconfirmedPicks, match="team Operations"):
            world.sync("linear", data)
        assert self._state(world) == before
        assert published[-1][1]["picks"] == ["Operations"]

    def test_an_empty_pick_with_nothing_indexed_is_not_looked_up(
        self, remote_world: RemoteWorld, linear_workspace: SimpleNamespace,
    ) -> None:
        """A pick that never brought anything has nothing to lose, whatever the account can see."""
        world = remote_world
        teams = [*LINEAR_DATA["teams"], {"id": "team-2", "key": "OPS", "name": "Operations"}]
        data = {**LINEAR_DATA, "teams": teams, "projects": [], "include_documents": False}
        linear_workspace.session.handlers["list_issues"] = lambda args: {
            "issues": linear_workspace.issues if args["team"] == "team-1" else [],
        }
        self._prepare(world, "incremental", data)
        _hand_chunk(world, "A note about operations.", None, "OPS/notes.md")
        self._refuse_lookup(linear_workspace, "not listed")
        world.sync("linear", data)
        assert set(world.rows()) == {"linear:issue:ENG-1310"}
        assert linear_workspace.session.called("list_teams") == []

    @pytest.mark.parametrize("catalog", [True, False])
    def test_an_index_that_cannot_be_read_still_needs_confirmed_access(
        self, remote_world: RemoteWorld, linear_workspace: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
        catalog: bool,
    ) -> None:
        """The catalog, or the file tree of a source without one, says what was indexed when the store does not."""
        world = remote_world
        self._prepare(world, "incremental")
        if not catalog:
            SourceDocumentsRepository(world.pg).replace_for_source(SOURCE_ID, [], None)
        before = self._state(world)
        linear_workspace.issues.clear()
        linear_workspace.documents.clear()
        self._refuse_lookup(linear_workspace, "not listed")
        with monkeypatch.context() as broken:
            broken.setattr(world.store(), "get_chunks", lambda: None)
            with pytest.raises(linear.UnconfirmedPicks, match="team Engineering, project Acme"):
                world.sync("linear", LINEAR_DATA)
        assert self._state(world) == before

    def test_a_sync_reports_the_unconfirmed_pick(
        self, remote_world: RemoteWorld, linear_workspace: SimpleNamespace,
    ) -> None:
        world = remote_world
        self._prepare(world, "incremental")
        SourcesRepository(world.pg).update(SOURCE_ID, OWNER, {"remote_data": LINEAR_DATA})
        linear_workspace.issues.clear()
        self._refuse_lookup(linear_workspace, "not listed")
        closed = []
        world.store().close = lambda: closed.append(True)
        result = worker.sync(world.task, LINEAR_DATA, "tracer", OWNER, "linear", "daily", doc_id=SOURCE_ID,
                             directory=world.directory)
        assert result["status"] == "error" and result["reason"] == "linear_unconfirmed"
        assert "Engineering" in result["error"] and "remove this source" in result["error"]
        assert closed  # the store read to find the picks' records is released
        assert set(world.rows()) == {"linear:issue:ENG-1310", "linear:doc:d1"}

    @pytest.mark.parametrize("stale_manifest", [False, True])
    def test_final_deletion_checks_live_chunks_even_when_the_manifest_is_empty(
        self, remote_world: RemoteWorld, linear_workspace: SimpleNamespace, published: Published, stale_manifest: bool,
    ) -> None:
        """A legacy issue without file_path cannot survive alongside its owner's attached note."""
        world = remote_world
        linear_workspace.documents.clear()
        self._prepare(world, "incremental")
        repo = SourcesRepository(world.pg)
        manifest = repo.get_remote_files(SOURCE_ID)
        issue = next(iter(world.store().chunks.values()))
        path = issue["metadata"].pop("file_path")
        assert path == issue["metadata"]["path"] == "ENG/ENG-1310.md"
        assert list(manifest["files"]) == [path]
        if stale_manifest:
            repo.update(SOURCE_ID, OWNER, {"remote_files": {**manifest, "files": {}}})
        _hand_chunk(world, "Keep this note.", issue["metadata"]["doc_key"], path)
        other = world.store("another-source")
        other.add_chunk("Unrelated issue.", {"file_path": path})
        world.embedded.clear()
        linear_workspace.issues.clear()

        result = world.sync("linear", LINEAR_DATA)

        assert published[-1][0] == "source.ingest.completed"
        assert not published[-1][1].get("no_changes")
        assert result["files_removed"] == result["chunks_deleted"] == 1
        assert not world.embedded
        assert _texts(world) == ["Keep this note."]
        assert [chunk["text"] for chunk in other.get_chunks()] == ["Unrelated issue."]
        assert world.rows() == world.tree() == {}
        assert repo.get_remote_files(SOURCE_ID)["files"] == {}
        world.sync("linear", LINEAR_DATA)
        assert published[-1][1]["no_changes"] is True
        assert _texts(world) == ["Keep this note."]

    def test_a_reported_delete_must_leave_no_linear_chunks(
        self, remote_world: RemoteWorld, linear_workspace: SimpleNamespace, published: Published,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A store reporting success without removing the last chunks cannot certify an empty source."""
        world = remote_world
        self._prepare(world, "incremental")
        before = world.store().get_chunks(), world.rows(), world.tree()
        linear_workspace.issues.clear()
        linear_workspace.documents.clear()
        monkeypatch.setattr(world.store(), "delete_chunks", lambda ids: len(ids))
        with pytest.raises(RuntimeError, match="Linear"):
            world.sync("linear", LINEAR_DATA)
        assert published[-1][0] == "source.ingest.failed"
        assert (world.store().get_chunks(), world.rows(), world.tree()) == before
        assert SourcesRepository(world.pg).get_remote_files(SOURCE_ID)["files"]

    @pytest.mark.parametrize("mode", ["incremental", "rebuild", "staged"])
    def test_an_empty_linear_sync_stops_before_removing_unrelated_content(
        self, remote_world: RemoteWorld, linear_workspace: SimpleNamespace, published: Published, mode: str,
    ) -> None:
        """An unexpected non-Linear document is not authorized for removal by Linear's listing."""
        world = remote_world
        self._prepare(world, mode)
        world.store().add_chunk("Not an issue.", {"doc_key": "s3://bucket/other.md", "file_path": "other.md"})
        before = world.store().get_chunks(), world.rows(), world.tree()
        linear_workspace.issues.clear()
        linear_workspace.documents.clear()
        with pytest.raises(RuntimeError, match="Linear"):
            world.sync("linear", LINEAR_DATA)
        assert published[-1][0] == "source.ingest.failed"
        assert (world.store().get_chunks(), world.rows(), world.tree()) == before

    @pytest.mark.parametrize("mode", ["incremental", "rebuild", "staged"])
    def test_a_final_deletion_preserves_manual_chunks_even_if_the_source_mark_is_missing(
        self, remote_world: RemoteWorld, linear_workspace: SimpleNamespace, mode: str,
    ) -> None:
        """The live chunks still identify an owner's additions when writing the mark failed."""
        world = remote_world
        self._prepare(world, mode)
        world.store().add_chunk("Keep this note.", {"chunk_origin": "manual", "source": "notes"})
        linear_workspace.issues.clear()
        linear_workspace.documents.clear()
        world.sync("linear", LINEAR_DATA)
        assert _texts(world) == ["Keep this note."]
        assert SourcesRepository(world.pg).get(SOURCE_ID, OWNER)["metadata"]["manual_chunks"] == [{"source": "notes"}]

    @pytest.mark.parametrize("index", ["missing", "unreadable"])
    def test_a_final_deletion_cannot_discard_unrecoverable_manual_chunks(
        self, remote_world: RemoteWorld, linear_workspace: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, index: str,
    ) -> None:
        """Keep the last publication if a marked manual chunk can't be recovered."""
        world = remote_world
        self._prepare(world, "rebuild")
        _hand_chunk(world, "Keep this note.", None, "notes")
        before = world.store().get_chunks(), world.rows(), world.tree()
        missing = None if index == "unreadable" else SyncStore()
        monkeypatch.setattr(worker, "_open_index_to_carry", lambda source_id: missing)
        linear_workspace.issues.clear()
        linear_workspace.documents.clear()
        with pytest.raises(RuntimeError, match="manual"):
            world.sync("linear", LINEAR_DATA)
        assert (world.store().get_chunks(), world.rows(), world.tree()) == before
        assert SourcesRepository(world.pg).get(SOURCE_ID, OWNER)["metadata"]["manual_chunks"] is True

    @pytest.mark.parametrize("loss", ["old_points", "manual_note", "wrong_note"])
    def test_a_staged_final_deletion_verifies_the_live_index(
        self, remote_world: RemoteWorld, linear_workspace: SimpleNamespace, published: Published,
        monkeypatch: pytest.MonkeyPatch, loss: str,
    ) -> None:
        """A successful swap count alone cannot prove the old points are gone or the manual notes survived."""
        world = remote_world
        self._prepare(world, "staged")
        linear_workspace.issues.clear()
        linear_workspace.documents.clear()
        if loss != "old_points":
            _hand_chunk(world, "Keep this note.", None, "notes")

        def broken_swap(staging_id: str, expected: int) -> int:
            """Report success with the wrong live contents."""
            if loss != "old_points":
                world.store().delete_index()
            if loss == "wrong_note":
                world.store().add_chunk("Another note.", {"chunk_origin": "manual", "source": "notes"})
            return expected

        monkeypatch.setattr(world.store(), "promote_staged", broken_swap)
        with pytest.raises(RuntimeError, match="Linear"):
            world.sync("linear", LINEAR_DATA)
        assert published[-1][0] == "source.ingest.failed"
        assert SourcesRepository(world.pg).get_remote_files(SOURCE_ID) is None

    def test_a_failed_in_place_final_deletion_keeps_manual_notes_for_retry(
        self, remote_world: RemoteWorld, linear_workspace: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A failed verification must not erase the temporary copy of the owner's notes."""
        world = remote_world
        monkeypatch.setattr(settings, "VECTOR_STORE", "mongodb")
        self._prepare(world, "rebuild")
        _hand_chunk(world, "Recover this note.", None, "notes")
        linear_workspace.issues.clear()
        linear_workspace.documents.clear()
        with monkeypatch.context() as broken:
            broken.setattr(worker, "embed_and_store_documents", lambda *a, **k: world.store().delete_index())
            with pytest.raises(RuntimeError, match="Linear"):
                world.sync("linear", LINEAR_DATA)
        assert world.store().get_chunks() == []
        world.sync("linear", LINEAR_DATA)
        assert _texts(world) == ["Recover this note."]
        assert SourcesRepository(world.pg).get_remote_files(SOURCE_ID)["files"] == {}

    @pytest.mark.parametrize("mode", ["incremental", "rebuild"])
    def test_an_empty_chunk_batch_is_not_a_confirmed_empty_listing(
        self, remote_world: RemoteWorld, linear_workspace: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, mode: str,
    ) -> None:
        """Never delete listed records because the chunker lost their text."""
        world = remote_world
        self._prepare(world, mode)
        before = world.store().get_chunks(), world.rows(), world.tree()
        chunker = SimpleNamespace(chunk=lambda documents: [])
        monkeypatch.setattr(worker.ChunkerCreator, "create_chunker", lambda *a, **k: chunker)
        with pytest.raises(worker.DocumentParseError):
            world.sync("linear", LINEAR_DATA)
        assert (world.store().get_chunks(), world.rows(), world.tree()) == before

    def test_a_final_deletion_cannot_rebuild_across_a_store_change(
        self, remote_world: RemoteWorld, linear_workspace: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Ordinary sync pauses and a confirmed cross-store rebuild still requires nonempty content."""
        world = remote_world
        self._prepare(world, "incremental")
        repo = SourcesRepository(world.pg)
        monkeypatch.setattr(settings, "VECTOR_STORE", "faiss")
        repo.set_metadata_key(SOURCE_ID, OWNER, "vector_store", "qdrant")
        repo.set_metadata_key(SOURCE_ID, OWNER, "store_rebuild", {
            "indexed": "qdrant", "configured": "faiss", "token": "confirmed",
        })
        before = world.store().get_chunks(), world.rows(), world.tree(), repo.get_remote_files(SOURCE_ID)
        linear_workspace.issues.clear()
        linear_workspace.documents.clear()
        assert world.sync("linear", LINEAR_DATA)["reason"] == "vector_store_mismatch"
        with pytest.raises(RuntimeError, match="incomplete"):
            worker.remote_worker(
                world.task, LINEAR_DATA, "tracer", OWNER, "linear", directory=world.directory,
                operation_mode="sync", doc_id=SOURCE_ID, store_rebuild={"token": "confirmed"},
            )
        assert (world.store().get_chunks(), world.rows(), world.tree(), repo.get_remote_files(SOURCE_ID)) == before
        assert repo.get(SOURCE_ID, OWNER)["metadata"]["vector_store"] == "qdrant"

    @pytest.mark.parametrize("mode", ["incremental", "rebuild", "staged"])
    def test_unreadable_items_backfill_and_report_partial_results(
        self, remote_world: RemoteWorld, linear_workspace: SimpleNamespace, published: Published, mode: str,
    ) -> None:
        """A missing document can be skipped and a clipped issue still supplies its listing."""
        world = remote_world
        self._prepare(world, mode)
        linear_workspace.issues[0]["descriptionTruncated"] = True
        linear_workspace.documents.append({"id": "unreadable", "updatedAt": "2026-12-01"})

        def unavailable(args: dict) -> None:
            raise MCPToolError("Entity not found")

        linear_workspace.session.handlers.update(get_issue=unavailable, get_document=unavailable)
        result = world.sync("linear", LINEAR_DATA)
        assert set(world.rows()) == {"linear:issue:ENG-1310", "linear:doc:d1"}
        assert published[-1][0] == "source.ingest.completed"
        for fields in (result, published[-1][1]):
            assert fields["partial"] is True and fields["files_failed"] == 2
            assert not fields.get("no_changes")
            assert fields["limited"] is False

    @pytest.mark.parametrize("page,reason", [
        ({"hasNextPage": True}, "linear_incomplete"),
        ({"nextCursor": "more"}, "linear_page_limit"),
    ])
    def test_locked_sync_reports_the_failure_and_keeps_the_catalog_trusted(
        self, remote_world: RemoteWorld, linear_workspace: SimpleNamespace, published: Published,
        monkeypatch: pytest.MonkeyPatch, page: dict, reason: str,
    ) -> None:
        """The task must also report a failed sync, leaving no catalog change to repair."""
        world = remote_world
        self._prepare(world, "incremental")
        monkeypatch.setattr(settings, "LINEAR_MAX_PAGES", 1)
        linear_workspace.session.handlers["list_documents"] = lambda args: {"documents": [], **page}
        result = worker.sync(world.task, LINEAR_DATA, "tracer", OWNER, "linear", "daily", doc_id=SOURCE_ID,
                             directory=world.directory)
        assert result["status"] == "error" and result["reason"] == reason
        assert published[-1][0] == "source.ingest.failed" and published[-1][1]["reason"] == reason
        metadata = SourcesRepository(world.pg).get(SOURCE_ID, OWNER)["metadata"]
        assert not metadata["documents_stamped"].get("writing")
        assert metadata["sync_failures"]["count"] == 1
        assert set(world.rows()) == {"linear:issue:ENG-1310", "linear:doc:d1"}

    def test_the_task_reports_both_a_comment_cap_and_a_partial_read(
        self, remote_world: RemoteWorld, linear_workspace: SimpleNamespace, published: Published,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An issue missing its full description can independently hit the comment cap."""
        world = remote_world
        data = {**LINEAR_DATA, "include_comments": True}
        monkeypatch.setattr(settings, "LINEAR_MAX_COMMENTS", 1)
        linear_workspace.session.handlers.update(
            list_comments=lambda args: [{"body": "First comment."}, {"body": "Next comment."}],
            get_issue=lambda args: {},
        )
        self._prepare(world, "incremental", data)
        assert published[-1][1]["limited"] is True
        assert "partial" not in published[-1][1]
        linear_workspace.issues[0]["descriptionTruncated"] = True
        result = worker.sync(
            world.task, data, "tracer", OWNER, "linear", "daily", doc_id=SOURCE_ID, directory=world.directory,
        )
        assert result == {"status": "partial", "partial": True, "files_failed": 1, "limited": True}
        assert published[-1][0] == "source.ingest.completed"
        assert published[-1][1]["partial"] and published[-1][1]["limited"]
        assert any("First comment." in text for text in _texts(world))
        assert all("Next comment." not in text for text in _texts(world))

    @pytest.mark.parametrize("mode", ["incremental", "rebuild", "staged"])
    def test_the_last_linear_deletion_keeps_manual_chunks(
        self, remote_world: RemoteWorld, linear_workspace: SimpleNamespace, mode: str,
    ) -> None:
        """The absence of Linear records cannot delete chunks the owner added independently."""
        world = remote_world
        self._prepare(world, mode)
        _hand_chunk(world, "Keep these notes.", None, "My notes")
        linear_workspace.issues.clear()
        linear_workspace.documents.clear()
        world.sync("linear", LINEAR_DATA)
        assert _texts(world) == ["Keep these notes."]
        assert world.rows() == {}

    @pytest.mark.parametrize("mode", ["incremental", "rebuild"])
    @pytest.mark.parametrize("old_index", ["intact", "missing", "no_sidecar", "different_width", "with_notes"])
    def test_an_empty_rebuild_persists_across_faiss_reopens(
        self, remote_world: RemoteWorld, linear_workspace: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path, old_index: str, mode: str,
    ) -> None:
        """A final deletion publishes a usable index even when the old files cannot be opened normally."""
        from pathlib import Path

        from docsgpt.parser import embedding_pipeline
        from docsgpt.storage.local import LocalStorage
        from docsgpt.vectorstore.faiss import FaissStore
        from docsgpt.vectorstore.vector_creator import VectorCreator
        from tests.vectorstore.test_faiss import _FakeEmbeddings

        storage = LocalStorage(base_dir=str(tmp_path / "faiss"))
        embeddings = _FakeEmbeddings()
        monkeypatch.setattr(settings, "VECTOR_STORE", "faiss")
        monkeypatch.setattr("docsgpt.vectorstore.faiss.StorageCreator.get_storage", lambda: storage)
        monkeypatch.setattr(
            "docsgpt.vectorstore.base.BaseVectorStore._get_embeddings", lambda *a, **k: embeddings,
        )
        monkeypatch.setattr(VectorCreator, "create_vectorstore", lambda kind, *a, **k: FaissStore(*a, **k))
        monkeypatch.setattr(embedding_pipeline, "db_session", worker.db_session)
        monkeypatch.setattr(embedding_pipeline, "publish_user_event", lambda *a, **k: None)
        monkeypatch.setattr(worker, "embed_and_store_documents", embedding_pipeline.embed_and_store_documents)
        monkeypatch.setattr(worker, "assert_index_complete", embedding_pipeline.assert_index_complete)
        upload = worker.upload_index
        index_dir = tmp_path / "faiss" / "indexes" / SOURCE_ID

        def files() -> dict[str, bytes]:
            """The live index, excluding the worker's scratch directory."""
            return {path.name: path.read_bytes() for path in index_dir.glob("index.*")}

        def publish(directory: str, fields: dict) -> dict:
            """Only the API's acceptance of the upload may change the live index."""
            assert files() == before
            payloads = {field: Path(path).read_bytes() for field, path in FaissStore.index_files(directory).items()}
            FaissStore.store_index_files(storage, SOURCE_ID, payloads)
            return upload(directory, fields)

        monkeypatch.setattr(worker, "upload_index", publish)

        def search() -> set[str]:
            """Load the stored index again for each query."""
            return {
                chunk.metadata.get("doc_key", chunk.page_content)
                for chunk in FaissStore(SOURCE_ID, "key").search("check")
            }

        world = remote_world
        world.task.request.id = None
        before = files()
        self._prepare(world, mode)
        assert search() == {"linear:issue:ENG-1310", "linear:doc:d1"}
        linear_workspace.issues.clear()
        linear_workspace.documents.clear()
        with monkeypatch.context() as broken:
            broken.setitem(linear_workspace.session.handlers, "list_issues", lambda args: {"issues": None})
            with pytest.raises(linear.IncompleteListing):
                world.sync("linear", LINEAR_DATA)
        assert search() == {"linear:issue:ENG-1310", "linear:doc:d1"}
        notes = set()
        if old_index == "with_notes":
            FaissStore(SOURCE_ID, "key").add_chunk("Keep this note.", {"chunk_origin": "manual", "source": "notes"})
            SourcesRepository(world.pg).set_metadata_key(SOURCE_ID, OWNER, "manual_chunks", True)
            notes.add("Keep this note.")
        if old_index == "missing":
            FaissStore.delete_index_files(storage, SOURCE_ID)
        elif old_index == "no_sidecar":
            (index_dir / "index.json").unlink()
            (index_dir / "index.pkl").unlink()
        elif old_index in {"different_width", "with_notes"}:
            embeddings.dimension = 4
            monkeypatch.setattr(embeddings, "_vector", lambda text: [1.0, 0.0, 0.0, 0.0])
        before = files()
        world.sync("linear", LINEAR_DATA)
        assert search() == notes
        assert FaissStore(SOURCE_ID, "key").index.d == embeddings.dimension
        assert world.rows() == world.tree() == {}
        assert SourcesRepository(world.pg).get_remote_files(SOURCE_ID)["files"] == {}
        linear_workspace.issues.append(dict(LINEAR_ISSUE))
        assert world.sync("linear", LINEAR_DATA)["files_added"] == 1
        assert search() == {"linear:issue:ENG-1310", *notes}


@pytest.mark.unit
class TestRemoteRebuild:
    """D39 on a full rebuild: the rows are swapped in with the index, or left as they were."""

    def test_a_staged_rebuild_swaps_its_rows_in_with_its_index(self, remote_world, bucket):
        remote_world.staged = True
        bucket.objects.update({"docs/plain.md": NOTES, "chapter.txt": CHAPTER})
        remote_world.ingest("s3", S3_DATA)
        first = remote_world.rows()

        bucket.objects["docs/plain.md"] = NOTES_EDITED
        remote_world.forget_manifest()
        result = remote_world.sync("s3", S3_DATA)

        assert "incremental" not in result
        second = remote_world.check([_s3("docs/plain.md", NOTES_EDITED), _s3("chapter.txt", CHAPTER)])
        assert {key: row["id"] for key, row in second.items()} == {key: row["id"] for key, row in first.items()}
        assert SOURCE_ID + ":staging" not in remote_world.indexes

    def test_a_rebuild_that_fails_half_way_leaves_the_previous_rows_and_a_retry_writes_the_same_ids(
        self, remote_world, bucket,
    ):
        remote_world.staged = True
        bucket.objects.update({"docs/plain.md": NOTES, "chapter.txt": CHAPTER, "docs/added.md": ADDED})
        remote_world.ingest("s3", S3_DATA)
        before = remote_world.rows()
        live = {cid: dict(chunk) for cid, chunk in remote_world.store().chunks.items()}

        bucket.objects["docs/plain.md"] = NOTES_EDITED
        remote_world.forget_manifest()
        remote_world.fail_after = 1
        with pytest.raises(RuntimeError, match="embedding service down"):
            remote_world.sync("s3", S3_DATA)

        # The live index and its rows are as they were.
        assert remote_world.rows() == before
        assert remote_world.store().chunks == live

        remote_world.fail_after = None
        remote_world.task.request.retries = 1
        remote_world.sync("s3", S3_DATA)

        after = remote_world.check([
            _s3("docs/plain.md", NOTES_EDITED), _s3("chapter.txt", CHAPTER), _s3("docs/added.md", ADDED),
        ])
        assert {key: row["id"] for key, row in after.items()} == {key: row["id"] for key, row in before.items()}


def _setup_page(body: str = "Install the agent, then point it at your documents.") -> tuple:
    return page("Setup guide", body)


def _notes_page() -> tuple:
    return page("Notes", "Nothing but notes about the rollout plan, written out in full.")


def _hand_chunk(world: "RemoteWorld", text: str, doc_key: Optional[str], path: str) -> str:
    """A chunk added by hand, as the chunk API stores it (D23), with the source's mark that it holds one."""
    meta = {"source": path, "title": "Mine", "chunk_origin": "manual", "source_id": SOURCE_ID}
    if doc_key:
        meta.update({"doc_id": str(document_id(SOURCE_ID, doc_key)), "doc_key": doc_key, "path": path})
    SourcesRepository(world.pg).set_metadata_key(SOURCE_ID, OWNER, "manual_chunks", True)
    return world.store().add_chunk(text, meta)


def _hand_entries(pg, tokens: int) -> None:
    """The source's mark of two chunks added by hand (D23), ``tokens`` between them, one from before counts."""
    entries = [{"source": "tracer", "tokens": tokens}, {"source": "tracer"}]
    assert SourcesRepository(pg).set_metadata_key(SOURCE_ID, OWNER, "manual_chunks", entries)


def _texts(world: "RemoteWorld") -> List[str]:
    return [chunk["text"] for chunk in world.store().get_chunks()]


@pytest.mark.unit
class TestFailedFetchesAndHandAddedChunks:
    """M06b: D1 on a full rebuild and over syncs in a row; D23 hand-added chunks through sync and rebuild."""

    @pytest.mark.parametrize("staged", [False, True])
    def test_a_full_rebuild_keeps_a_page_whose_fetch_failed_with_its_chunks_and_row(
        self, remote_world, fake_web, staged,
    ):
        import requests

        remote_world.staged = staged
        sites = {SETUP_URL: _setup_page(), NOTES_URL: _notes_page()}
        fake_web(sites)
        remote_world.ingest("website", _site(SETUP_URL, NOTES_URL))
        notes_texts = [c["text"] for c in remote_world.store().get_chunks() if c["metadata"]["url"] == NOTES_URL]

        # A rebuild (new chunking settings, say) while one page's fetch fails.
        remote_world.forget_manifest()
        sites[NOTES_URL] = requests.ConnectionError("connection reset")
        sites[SETUP_URL] = _setup_page("Install the agent on Thursday, then point it at your documents.")
        result = remote_world.sync("website", _site(SETUP_URL, NOTES_URL))

        assert "incremental" not in result
        rows = remote_world.rows()
        assert set(rows) == {SETUP_URL, NOTES_URL}
        assert (rows[NOTES_URL]["fetch_failures"], rows[NOTES_URL]["last_fetch_error"]) == (1, "connection reset")
        assert rows[SETUP_URL]["fetch_failures"] == 0
        assert set(notes_texts) <= set(_texts(remote_world))
        assert "notes.md" in remote_world.tree()

        # The rebuild recorded the kept page: the next sync is incremental and still keeps it.
        result = remote_world.sync("website", _site(SETUP_URL, NOTES_URL))
        assert result["incremental"] is True and result["files_failed"] == 1
        assert remote_world.rows()[NOTES_URL]["fetch_failures"] == 2

    def test_a_page_failing_five_syncs_in_a_row_is_stale_and_still_kept(self, remote_world, fake_web):
        import requests

        from docsgpt.storage.db.document_identity import is_stale

        sites = {SETUP_URL: _setup_page(), NOTES_URL: _notes_page()}
        fake_web(sites)
        remote_world.ingest("website", _site(SETUP_URL, NOTES_URL))
        sites[NOTES_URL] = requests.Timeout("read timed out")
        for attempt in range(1, 6):
            remote_world.sync("website", _site(SETUP_URL, NOTES_URL))
            row = remote_world.rows()[NOTES_URL]
            assert row["fetch_failures"] == attempt and is_stale(row["fetch_failures"]) is (attempt >= 5)
        assert row["fetch_failing_since"] is not None and row["last_fetch_error"] == "read timed out"
        assert any(c["metadata"]["url"] == NOTES_URL for c in remote_world.store().get_chunks())

        # Fetched again: the count ends, on the row and on the source.
        sites[NOTES_URL] = _notes_page()
        remote_world.sync("website", _site(SETUP_URL, NOTES_URL))
        assert remote_world.rows()[NOTES_URL]["fetch_failures"] == 0
        metadata = SourcesRepository(remote_world.pg).get(SOURCE_ID, OWNER)["metadata"] or {}
        assert "fetch_failures" not in metadata

    @pytest.mark.parametrize("staged", [False, True])
    def test_a_chunk_added_by_hand_survives_a_sync_and_a_rebuild_and_outlives_its_document(
        self, remote_world, fake_web, staged,
    ):
        remote_world.staged = staged
        sites = {SETUP_URL: _setup_page(), NOTES_URL: _notes_page()}
        fake_web(sites)
        remote_world.ingest("website", _site(SETUP_URL, NOTES_URL))
        _hand_chunk(remote_world, "A note added by hand about the setup page.", SETUP_URL, "guide/setup.md")
        _hand_chunk(remote_world, "A note added by hand to no page at all.", None, "tracer")

        # The page it was added to changes: its chunks are replaced, the hand-added one stays.
        sites[SETUP_URL] = _setup_page("Install the agent on Thursday, then point it at your documents.")
        assert remote_world.sync("website", _site(SETUP_URL, NOTES_URL))["files_changed"] == 1
        hand = [c for c in remote_world.store().get_chunks() if c["metadata"].get("chunk_origin") == "manual"]
        assert sorted(c["text"] for c in hand) == [
            "A note added by hand about the setup page.", "A note added by hand to no page at all.",
        ]

        # A full rebuild carries them over.
        remote_world.forget_manifest()
        remote_world.sync("website", _site(SETUP_URL, NOTES_URL))
        hand = [c for c in remote_world.store().get_chunks() if c["metadata"].get("chunk_origin") == "manual"]
        assert len(hand) == 2
        assert {c["metadata"].get("doc_key") for c in hand} == {SETUP_URL, None}
        # Nor do they make a document, or change one's row.
        assert set(remote_world.rows()) == {SETUP_URL, NOTES_URL}
        setup_id = str(document_id(SOURCE_ID, SETUP_URL))
        held = {c["text"]: c["metadata"].get("doc_id") for c in hand}
        assert held == {
            "A note added by hand about the setup page.": setup_id, "A note added by hand to no page at all.": None,
        }

        # The page leaves the source: its chunks go, the hand-added one stays with the id it had.
        remote_world.sync("website", _site(NOTES_URL))
        assert set(remote_world.rows()) == {NOTES_URL}
        hand = [c for c in remote_world.store().get_chunks() if c["metadata"].get("chunk_origin") == "manual"]
        assert {c["text"]: c["metadata"].get("doc_id") for c in hand} == held

    def test_a_sync_counts_the_chunks_added_by_hand_in_the_sources_tokens(self, remote_world, fake_web):
        sites = {SETUP_URL: _setup_page(), NOTES_URL: _notes_page()}
        fake_web(sites)
        remote_world.ingest("website", _site(SETUP_URL, NOTES_URL))
        _hand_chunk(remote_world, "A note added by hand about the setup page.", SETUP_URL, "guide/setup.md")
        _hand_entries(remote_world.pg, 9)

        sites[SETUP_URL] = _setup_page("Install the agent on Thursday, then point it at your documents.")
        assert remote_world.sync("website", _site(SETUP_URL, NOTES_URL))["files_changed"] == 1

        files = SourcesRepository(remote_world.pg).get_remote_files(SOURCE_ID)["files"]
        indexed = sum(int(record.get("tokens") or 0) for record in files.values())
        assert int(SourcesRepository(remote_world.pg).get(SOURCE_ID, OWNER)["tokens"]) == indexed + 9


# ---------------------------------------------------------------------------
# Connectors: Drive, SharePoint and Confluence, their real loaders over faked provider responses
# ---------------------------------------------------------------------------

GUIDE = b"# Guide\n\nHow the connector keeps a document's identity.\n"
GUIDE_EDITED = b"# Guide\n\nThe guide was rewritten upstream.\n"
SPEC = b"The attachment's own text.\n"


class ConnectorWorld:
    """One connector source synced through the real worker: the loader is rebuilt each run, as a task builds it."""

    def __init__(self, pg_conn, store, task_self, source_type: str, selection: dict) -> None:
        self.pg, self.store, self.task = pg_conn, store, task_self
        self.source_type, self.selection = source_type, selection
        self.make_loader = None

    def ingest(self):
        return worker.ingest_connector(
            self.task, "tracer", OWNER, self.source_type, session_token="tok", operation_mode="upload",
            source_id=SOURCE_ID, sync_frequency="daily", **self.selection,
        )

    def sync(self):
        return worker.ingest_connector(
            self.task, "tracer", OWNER, self.source_type, session_token="tok", operation_mode="sync",
            doc_id=SOURCE_ID, sync_frequency="daily", **self.selection,
        )

    def rows(self) -> Dict[str, dict]:
        return {row["doc_key"]: row for row in SourceDocumentsRepository(self.pg).list_for_source(SOURCE_ID)}

    def forget_manifest(self) -> None:
        """Make the next sync a full rebuild: no manifest or fingerprint vouches for the index."""
        worker._save_source_sync_state(SOURCE_ID, remote_files=None, fingerprint=None)


@pytest.fixture
def connector_world(pg_conn, patch_worker_db, published, task_self, monkeypatch):
    """The worker's connector ingest and sync over an in-memory vector store and ``pg_conn``.

    A test sets ``make_loader`` (a fresh loader per run) and calls ``world(source_type, selection)``.
    """
    from docsgpt.parser import incremental

    store = SyncStore()
    monkeypatch.setattr(incremental, "_sleep", lambda seconds: None)
    monkeypatch.setattr(
        "docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", lambda *a, **k: store,
    )
    # A rebuild in place unless a test stages it.
    monkeypatch.setattr(worker, "staged_index_id", lambda source_id: None)
    staged: Dict[str, list] = {}

    def _embed(docs, folder, source_id, task, index_id=None, **kwargs):
        texts = [d.page_content for d in docs]
        metas = [{**d.metadata, "source_id": str(source_id)} for d in docs]
        if index_id:
            staged[index_id] = list(zip(texts, metas))
        else:
            store.delete_index()
            store.add_texts(texts, metas)
        return len(texts)

    def _upload_index(full_path, file_data):
        # What the internal API stores: a new row for a first ingest, the index's state for a sync.
        repo = SourcesRepository(pg_conn)
        fields = {
            "directory_structure": json.loads(file_data["directory_structure"]), "tokens": file_data["tokens"],
        }
        if repo.get(file_data["id"], file_data["user"]) is None:
            repo.create(
                file_data["name"], source_id=file_data["id"], user_id=file_data["user"], type="connector:file",
                remote_data=json.loads(file_data["remote_data"]), sync_frequency=file_data["sync_frequency"],
                model=settings.EMBEDDINGS_NAME, **fields,
            )
        else:
            repo.update(file_data["id"], file_data["user"], fields)
        return {"status": "ok"}

    @contextmanager
    def _lock(source_id, **kwargs):
        yield

    def _loader(source_type, session_token=None, connection_id=None):
        loader = world.make_loader()
        # Named by the session token in a real run; no connection row here.
        loader.connection_id = None
        return loader

    monkeypatch.setattr(worker.ConnectorCreator, "is_supported", staticmethod(lambda s: True))
    monkeypatch.setattr(worker.ConnectorCreator, "create_connector", staticmethod(_loader))
    monkeypatch.setattr(worker, "embed_and_store_documents", _embed)
    monkeypatch.setattr(worker, "assert_index_complete", lambda *a, **k: None)
    monkeypatch.setattr(worker, "upload_index", _upload_index)
    monkeypatch.setattr(worker, "source_index_lock", _lock)

    world = ConnectorWorld(pg_conn, store, task_self, "", {})

    def configure(source_type: str, selection: dict) -> ConnectorWorld:
        world.source_type, world.selection = source_type, selection
        return world

    configure.world = world
    configure.staged = staged
    return configure


@pytest.mark.unit
class TestGoogleDriveTracer:
    """Drive files: keyed by their item id, so a rename or a move upstream keeps the document."""

    @pytest.fixture
    def drive(self, connector_world):
        from tests.parser.connectors import test_google_drive_loader as drive_tests

        tree = drive_tests.FakeDrive(
            {
                "root": {"name": "Team", "mimeType": drive_tests.FOLDER},
                "h1": {"name": "Handbook.html", "mimeType": "text/html", "parent": "root", "modifiedTime": "1",
                       "webViewLink": "https://drive/h1"},
                "n1": {"name": "notes.md", "mimeType": "text/markdown", "parent": "root", "modifiedTime": "1",
                       "webViewLink": "https://drive/n1"},
                "g1": {"name": "guide.md", "mimeType": "text/markdown", "parent": "root", "modifiedTime": "1"},
            },
            contents={"h1": HTML, "n1": NOTES, "g1": GUIDE},
        )
        drive_tests.FakeDownloader.drive = tree
        world = connector_world("google_drive", {"folder_ids": ["root"]})
        world.make_loader = lambda: drive_tests._make_loader(tree.service)
        with patch("docsgpt.parser.connectors.google_drive.loader.MediaIoBaseDownload",
                   drive_tests.FakeDownloader):
            yield world, tree

    def test_a_document_is_traced_from_ingest_to_delete(self, drive, pg_conn):
        world, tree = drive
        world.ingest()

        html = Expected("h1", "Handbook.html", "Getting started", HTML, url="https://drive/h1",
                        stored="Team/Handbook.html", path="Team/Handbook.html", upstream_id="h1")
        notes = Expected("n1", "notes.md", "notes.md", NOTES, url="https://drive/n1",
                         stored="Team/notes.md", path="Team/notes.md", upstream_id="n1")
        guide = Expected("g1", "guide.md", "guide.md", GUIDE, path="Team/guide.md")
        first = _check_layers(pg_conn, world.store, SOURCE_ID, [html, notes, guide])

        # Upstream: the notes renamed and moved (same content), the guide edited, the handbook deleted.
        tree.items["plans"] = {"name": "Plans", "mimeType": _drive_folder(), "parent": "root"}
        tree.items["n1"].update(name="rollout.md", parent="plans", webViewLink="https://drive/n1?moved")
        tree.items["g1"]["modifiedTime"] = "2"
        tree.contents["g1"] = GUIDE_EDITED
        del tree.items["h1"]
        embedded = len(world.store.embedded)

        result = world.sync()

        assert result["incremental"] and result["files_moved"] == 1 and result["files_removed"] == 1
        moved = Expected("n1", "rollout.md", "rollout.md", NOTES, url="https://drive/n1?moved",
                         stored="Team/Plans/rollout.md", path="Team/Plans/rollout.md", upstream_id="n1")
        edited = Expected("g1", "guide.md", "guide.md", GUIDE_EDITED, path="Team/guide.md",
                          text="rewritten upstream", gone="keeps a document's identity")
        second = _check_layers(pg_conn, world.store, SOURCE_ID, [moved, edited])
        # The renamed file is the same document, its chunks rewritten without embedding them again.
        assert second["n1"]["id"] == first["n1"]["id"]
        assert second["n1"]["indexed_at"] == first["n1"]["indexed_at"]
        assert len(world.store.embedded[embedded:]) == 1 and "rewritten" in world.store.embedded[-1]
        assert second["g1"]["id"] == first["g1"]["id"]

        assert SourcesRepository(pg_conn).delete(SOURCE_ID, OWNER)
        assert world.rows() == {}

    def test_a_file_keeps_what_the_listing_says_about_it(self, drive, pg_conn):
        """D17: MIME type, created and modified times, owner and parents from the listing the sync makes."""
        world, tree = drive
        tree.items["n1"].update(
            createdTime="2024-01-01T09:00:00.000Z", modifiedTime="2024-03-01T10:00:00.000Z",
            owners=[{"displayName": "Ada"}], parents=["root"],
        )

        world.ingest()

        notes = Expected(
            "n1", "notes.md", "notes.md", NOTES, url="https://drive/n1", stored="Team/notes.md", path="Team/notes.md",
            upstream_id="n1",
            facts={"media_type": "text/markdown", "version": "2024-03-01T10:00:00.000Z", "author": "Ada",
                   "origin_created_at": "2024-01-01T09:00:00+00:00",
                   "origin_modified_at": "2024-03-01T10:00:00+00:00"},
            origin={"parents": ["root"]},
        )
        _check_layers(pg_conn, world.store, SOURCE_ID, [
            notes,
            Expected("h1", "Handbook.html", "Getting started", HTML, url="https://drive/h1",
                     stored="Team/Handbook.html", path="Team/Handbook.html"),
            Expected("g1", "guide.md", "guide.md", GUIDE, path="Team/guide.md"),
        ])

    def test_a_move_writes_the_whole_identity_on_stamped_and_legacy_chunks(self, drive, pg_conn):
        world, tree = drive
        world.ingest()
        # The handbook as a sync before identity left it: no identity on its chunks, no row.
        for chunk in world.store.chunks.values():
            if chunk["metadata"].get("doc_key") == "h1":
                for field in ("doc_id", "doc_key", "path", "filename"):
                    chunk["metadata"].pop(field)
        SourceDocumentsRepository(pg_conn).delete_keys(SOURCE_ID, ["h1"])
        before = world.rows()
        tree.items["plans"] = {"name": "Plans", "mimeType": _drive_folder(), "parent": "root"}
        tree.items["h1"].update(name="Start.html", parent="plans")
        tree.items["n1"].update(name="rollout.md")
        embedded = len(world.store.embedded)

        result = world.sync()

        assert result["files_moved"] == 2 and world.store.embedded[embedded:] == []
        rows = world.rows()
        assert set(rows) == {"h1", "n1", "g1"}
        # The legacy one gains its identity and a row; its content hash was never known.
        h1 = rows["h1"]
        assert (h1["path"], h1["filename"], h1["title"], h1["url"], h1["upstream_id"], h1["content_hash"]) == (
            "Team/Plans/Start.html", "Start.html", "Getting started", "https://drive/h1", "h1", None,
        )
        h1_chunks = [
            c["metadata"] for c in world.store.get_chunks() if c["metadata"]["source"] == "Team/Plans/Start.html"
        ]
        assert h1_chunks and all(
            (m["doc_id"], m["doc_key"], m["path"], m["filename"], m["title"]) == (
                h1["id"], "h1", "Team/Plans/Start.html", "Start.html", "Getting started",
            )
            for m in h1_chunks
        )
        n1 = rows["n1"]
        assert (n1["path"], n1["filename"], n1["title"]) == ("Team/rollout.md", "rollout.md", "rollout.md")
        n1_chunks = [c["metadata"] for c in world.store.get_chunks() if c["metadata"]["doc_key"] == "n1"]
        assert n1_chunks and all(
            (m["source"], m["path"], m["filename"], m["title"]) == (
                "Team/rollout.md", "Team/rollout.md", "rollout.md", "rollout.md",
            )
            for m in n1_chunks
        )
        # A move changes where the document is, not what it holds: the stamped one keeps its hash and times.
        assert (rows["n1"]["content_hash"], rows["n1"]["indexed_at"]) == (
            before["n1"]["content_hash"], before["n1"]["indexed_at"],
        )

    def test_a_retried_sync_writes_the_same_documents(self, drive, pg_conn):
        world, tree = drive
        world.ingest()
        ids = {key: row["id"] for key, row in world.rows().items()}
        tree.items["g1"]["modifiedTime"] = "2"
        tree.contents["g1"] = GUIDE_EDITED

        world.store.fail_adds = True
        with pytest.raises(RuntimeError):
            world.sync()
        # Its old chunks went before the new ones failed, and its row with them: no row without chunks.
        assert not any(chunk["metadata"].get("doc_key") == "g1" for chunk in world.store.get_chunks())
        assert sorted(world.rows()) == ["h1", "n1"]

        world.store.fail_adds = False
        world.sync()
        rows = _check_layers(pg_conn, world.store, SOURCE_ID, [
            Expected("h1", "Handbook.html", "Getting started", HTML, url="https://drive/h1",
                     path="Team/Handbook.html"),
            Expected("n1", "notes.md", "notes.md", NOTES, url="https://drive/n1", path="Team/notes.md"),
            Expected("g1", "guide.md", "guide.md", GUIDE_EDITED, path="Team/guide.md"),
        ])
        assert {key: row["id"] for key, row in rows.items()} == ids

    def test_an_unchanged_file_gains_the_listings_facts_without_embedding(self, drive, pg_conn):
        """Step 9a's note (M06b): facts a listing gives reach a file synced before them, from the listing alone."""
        from sqlalchemy import text

        from docsgpt.storage.db.document_identity import FACT_FIELDS

        world, tree = drive
        tree.items["n1"].update(createdTime="2024-01-01T09:00:00.000Z", owners=[{"displayName": "Ada"}])
        world.ingest()
        # As a sync before step 9a left the source: no facts on chunks, rows or manifest records.
        for chunk in world.store.chunks.values():
            for name in (*FACT_FIELDS, "origin"):
                chunk["metadata"].pop(name, None)
        pg_conn.execute(text(
            "UPDATE source_documents SET media_type = NULL, version = NULL, author = NULL, "
            "origin_created_at = NULL, origin_modified_at = NULL"
        ))
        manifest = SourcesRepository(pg_conn).get_remote_files(SOURCE_ID)
        for record in manifest["files"].values():
            record.pop("facts", None)
        worker._save_source_sync_state(SOURCE_ID, remote_files=manifest)
        indexed = {key: row["indexed_at"] for key, row in world.rows().items()}
        embedded = len(world.store.embedded)

        result = world.sync()

        assert len(world.store.embedded) == embedded
        assert (result.get("files_metadata_updated"), result["files_moved"], result["files_changed"]) == (3, 0, 0)
        _check_layers(pg_conn, world.store, SOURCE_ID, [
            Expected("n1", "notes.md", "notes.md", NOTES, url="https://drive/n1", path="Team/notes.md",
                     facts={"media_type": "text/markdown", "author": "Ada", "version": "1",
                            "origin_created_at": "2024-01-01T09:00:00+00:00"}),
            Expected("h1", "Handbook.html", "Getting started", HTML, url="https://drive/h1",
                     path="Team/Handbook.html", facts={"media_type": "text/html"}),
            Expected("g1", "guide.md", "guide.md", GUIDE, path="Team/guide.md"),
        ])
        # Same revision: the rows keep when they were indexed.
        assert {key: row["indexed_at"] for key, row in world.rows().items()} == indexed
        # Nothing left to refresh.
        again = world.sync()
        assert again.get("files_metadata_updated", 0) == 0 and len(world.store.embedded) == embedded

    def test_a_chunk_added_by_hand_survives_a_sync_and_a_rebuild(self, drive, pg_conn):
        """D23: neither a file-by-file sync of its file nor a full rebuild drops it."""
        world, tree = drive
        world.ingest()
        meta = {"source": "Team/guide.md", "title": "Mine", "chunk_origin": "manual", "doc_key": "g1",
                "doc_id": str(document_id(SOURCE_ID, "g1")), "path": "Team/guide.md"}
        world.store.add_chunk("A hand-written note on the guide.", meta)
        # As the chunk API marks the source.
        assert SourcesRepository(pg_conn).set_metadata_key(SOURCE_ID, OWNER, "manual_chunks", True)

        tree.items["g1"]["modifiedTime"] = "2"
        tree.contents["g1"] = GUIDE_EDITED
        assert world.sync()["files_changed"] == 1
        world.forget_manifest()
        world.sync()

        hand = [c for c in world.store.get_chunks() if c["metadata"].get("chunk_origin") == "manual"]
        assert [c["text"] for c in hand] == ["A hand-written note on the guide."]
        assert set(world.rows()) == {"h1", "n1", "g1"}

    def test_a_sync_counts_the_chunks_added_by_hand_in_the_sources_tokens(self, drive, pg_conn):
        world, tree = drive
        world.ingest()
        _hand_entries(pg_conn, 5)

        tree.items["g1"]["modifiedTime"] = "2"
        tree.contents["g1"] = GUIDE_EDITED
        assert world.sync()["files_changed"] == 1

        files = SourcesRepository(pg_conn).get_remote_files(SOURCE_ID)["files"]
        indexed = sum(int(record.get("tokens") or 0) for record in files.values())
        assert indexed and int(SourcesRepository(pg_conn).get(SOURCE_ID, OWNER)["tokens"]) == indexed + 5

    def test_a_staged_rebuild_makes_its_rows_current_with_its_index_and_a_failed_one_keeps_the_old(
        self, drive, connector_world, pg_conn, monkeypatch,
    ):
        world, tree = drive
        world.ingest()
        before = world.rows()
        tree.items["g1"]["modifiedTime"] = "2"
        tree.contents["g1"] = GUIDE_EDITED
        del tree.items["h1"]
        monkeypatch.setattr(worker, "staged_index_id", lambda source_id: f"staged-{source_id}")
        swaps = []

        def _fails(source_id, staged_id, expected, documents=None, legacy=None):
            swaps.append(documents)
            raise RuntimeError("deadlock")

        monkeypatch.setattr(worker, "promote_staged_index", _fails)
        world.forget_manifest()
        with pytest.raises(RuntimeError, match="deadlock"):
            world.sync()
        # The swap was handed the rebuild's rows, and its failure left the previous ones.
        assert sorted(record.doc_key for record in swaps[0]) == ["g1", "n1"]
        assert world.rows() == before

        def _swaps(source_id, staged_id, expected, documents=None, legacy=None):
            world.store.delete_index()
            texts, metas = zip(*connector_world.staged.pop(staged_id))
            world.store.add_texts(list(texts), list(metas))
            SourceDocumentsRepository(pg_conn).replace_for_source(source_id, documents, legacy)
            return expected

        monkeypatch.setattr(worker, "promote_staged_index", _swaps)
        world.sync()
        _check_layers(pg_conn, world.store, SOURCE_ID, [
            Expected("n1", "notes.md", "notes.md", NOTES, url="https://drive/n1", path="Team/notes.md"),
            Expected("g1", "guide.md", "guide.md", GUIDE_EDITED, path="Team/guide.md"),
        ])


def _drive_folder() -> str:
    from tests.parser.connectors.test_google_drive_loader import FOLDER

    return FOLDER


@pytest.mark.unit
class TestSharePointTracer:
    """SharePoint files: keyed by their item id (``drive:item`` on a shared drive)."""

    GRAPH = "https://graph.microsoft.com/v1.0/me/drive/items"

    @pytest.fixture
    def sharepoint(self, connector_world):
        from tests.parser.connectors import test_share_point_loader as sp_tests

        files = {
            "a": {"name": "Guide.html", "content": HTML, "cTag": "c1", "webUrl": "https://sp/a"},
            "b": {"name": "plain.md", "content": NOTES, "cTag": "c1"},
        }

        def routes():
            out = {
                f"{self.GRAPH}/folder": sp_tests._graph_response(data={"id": "folder", "name": "Docs"}),
                f"{self.GRAPH}/folder/children": sp_tests._graph_response(data={"value": [
                    {"id": fid, "name": f["name"], "file": {"mimeType": "text/plain"}, "cTag": f["cTag"],
                     **({"webUrl": f["webUrl"]} if f.get("webUrl") else {}), **f.get("listed", {})}
                    for fid, f in files.items()
                ]}),
            }
            for fid, f in files.items():
                meta = {"id": fid, "name": f["name"], "file": {"mimeType": "text/plain"}, "cTag": f["cTag"],
                        **f.get("listed", {})}
                if f.get("webUrl"):
                    meta["webUrl"] = f["webUrl"]
                out[f"{self.GRAPH}/{fid}"] = sp_tests._graph_response(data=meta)
                out[f"{self.GRAPH}/{fid}/content"] = sp_tests._graph_response(content=f["content"])
            return out

        def get(url, **kwargs):
            return routes().get(url) or sp_tests._graph_response(404)

        world = connector_world("share_point", {"folder_ids": ["folder"]})
        world.make_loader = sp_tests._make_loader
        with patch("docsgpt.parser.connectors.share_point.loader.requests.get", side_effect=get):
            yield world, files

    def test_a_file_keeps_what_the_listing_says_about_it(self, sharepoint, pg_conn):
        """D17: MIME type, dates, creator, item and parent ids, cTag and eTag from the folder listing."""
        world, files = sharepoint
        files["b"]["listed"] = {
            "createdDateTime": "2024-01-01T09:00:00Z", "lastModifiedDateTime": "2024-03-01T10:00:00Z",
            "createdBy": {"user": {"displayName": "Ada"}}, "eTag": "e1", "size": 61,
            "parentReference": {"driveId": "drive-1", "id": "folder"},
        }

        world.ingest()

        plain = Expected(
            "b", "plain.md", "plain.md", NOTES, path="Docs/plain.md", upstream_id="b",
            facts={"media_type": "text/plain", "version": "c1", "author": "Ada",
                   "origin_created_at": "2024-01-01T09:00:00+00:00",
                   "origin_modified_at": "2024-03-01T10:00:00+00:00"},
            origin={"item_id": "b", "drive_id": "drive-1", "parent_id": "folder", "ctag": "c1", "etag": "e1",
                    "size": 61},
        )
        guide = Expected("a", "Guide.html", "Getting started", HTML, url="https://sp/a", stored="Docs/Guide.html",
                         path="Docs/Guide.html", upstream_id="a")
        _check_layers(pg_conn, world.store, SOURCE_ID, [guide, plain])

    def test_a_document_is_traced_from_ingest_to_delete(self, sharepoint, pg_conn):
        world, files = sharepoint
        world.ingest()
        guide = Expected("a", "Guide.html", "Getting started", HTML, url="https://sp/a", stored="Docs/Guide.html",
                         path="Docs/Guide.html", upstream_id="a")
        plain = Expected("b", "plain.md", "plain.md", NOTES, path="Docs/plain.md", upstream_id="b")
        first = _check_layers(pg_conn, world.store, SOURCE_ID, [guide, plain])

        # Renamed upstream with the same content and a new link; the other edited.
        files["a"].update(name="Start here.html", webUrl="https://sp/a?renamed")
        files["b"].update(cTag="c2", content=NOTES_EDITED)
        world.sync()

        renamed = Expected("a", "Start here.html", "Getting started", HTML, url="https://sp/a?renamed",
                           stored="Docs/Start here.html", path="Docs/Start here.html")
        edited = Expected("b", "plain.md", "plain.md", NOTES_EDITED, path="Docs/plain.md",
                          text="moved to Thursday", gone="Nothing but notes")
        second = _check_layers(pg_conn, world.store, SOURCE_ID, [renamed, edited])
        assert {key: row["id"] for key, row in second.items()} == {key: row["id"] for key, row in first.items()}

        assert SourcesRepository(pg_conn).delete(SOURCE_ID, OWNER)
        assert world.rows() == {}


@pytest.mark.unit
class TestConfluenceTracer:
    """Confluence pages and attachments: keyed ``cloud:space:page[/attachment]``, never by their file name."""

    @pytest.fixture
    def confluence(self, connector_world):
        from tests.parser.connectors.confluence import test_loader as conf_tests

        site = (
            conf_tests._Site()
            .page("11", "Overview", body="<h1>Overview</h1><p>The first overview page.</p>", space="77",
                  webui="/spaces/ENG/pages/11", links={"base": conf_tests._Site.BASE})
            .page("12", "Overview", body="<h1>Overview</h1><p>Another team's overview.</p>", space="77")
            .attachments("11", [("a1", "spec.txt", SPEC)])
            .space("ENG", ["11", "12"])
        )
        world = connector_world("confluence", {"folder_ids": ["ENG"]})
        world.make_loader = conf_tests._make_loader
        with site.patch():
            yield world, site

    def test_two_items_with_one_name_stay_two_documents_from_ingest_to_delete(self, confluence, pg_conn):
        world, site = confluence
        world.ingest()

        first_page = Expected(
            "test_cloud:77:11", "Overview (11).html", "Overview",
            b"<h1>Overview</h1><p>The first overview page.</p>", url=f"{site.BASE}/spaces/ENG/pages/11",
            stored="Overview (11).html", path="Overview (11).html", upstream_id="page:11",
            # D17: the page's ids and version number survive as its facts.
            facts={"version": "1"},
            origin={"cloud_id": "test_cloud", "space_id": "77", "page_id": "11", "version_number": "1"},
        )
        second_page = Expected(
            "test_cloud:77:12", "Overview (12).html", "Overview", b"<h1>Overview</h1><p>Another team's overview.</p>",
            path="Overview (12).html", upstream_id="page:12",
        )
        attachment = Expected(
            "test_cloud:77:11/a1", "spec.txt", "spec.txt", SPEC, url=f"{site.BASE}/pages/11/att/a1",
            path="spec.txt", upstream_id="attachment:a1", facts={"media_type": "text/plain"},
            origin={"cloud_id": "test_cloud", "space_id": "77", "page_id": "11", "attachment_id": "a1"},
        )
        first = _check_layers(pg_conn, world.store, SOURCE_ID, [first_page, second_page, attachment])
        manifest = SourcesRepository(pg_conn).get_remote_files(SOURCE_ID)
        assert manifest["files"]["page:11"]["key"] == "test_cloud:77:11"

        # The second page goes: the first takes its plain name back, a move with no embedding.
        del site.routes[f"{site.API}/pages/12"]
        site.space("ENG", ["11"])
        embedded = len(world.store.embedded)
        result = world.sync()

        assert result["files_moved"] == 1 and result["files_removed"] == 1
        assert world.store.embedded[embedded:] == []
        alone = Expected(
            "test_cloud:77:11", "Overview.html", "Overview", b"<h1>Overview</h1><p>The first overview page.</p>",
            url=f"{site.BASE}/spaces/ENG/pages/11", stored="Overview.html", path="Overview.html",
        )
        second = _check_layers(pg_conn, world.store, SOURCE_ID, [alone, attachment])
        assert second["test_cloud:77:11"]["id"] == first["test_cloud:77:11"]["id"]

        assert SourcesRepository(pg_conn).delete(SOURCE_ID, OWNER)
        assert world.rows() == {}

    def test_the_stamp_pass_recovers_a_confluence_key_from_the_manifest(self, confluence, pg_conn, monkeypatch):
        world, site = confluence
        world.ingest()
        # As a sync before identity left them: chunks titled by their file name, no identity, no rows.
        for chunk in world.store.chunks.values():
            meta = chunk["metadata"]
            for field in ("doc_id", "doc_key", "path", "filename"):
                meta.pop(field, None)
            meta["title"] = meta["source"]
        SourceDocumentsRepository(pg_conn).delete_for_source(SOURCE_ID)
        monkeypatch.setattr(worker, "_stamp_rewrites_in_place", lambda: True)

        report = worker.stamp_source_documents(SOURCE_ID)

        assert report["status"] == "stamped", report
        # The stamp pass knows no content hash for a connector file; the rest is as a sync writes it.
        rows = world.rows()
        assert {key: (row["path"], row["title"], row["url"], row["upstream_id"]) for key, row in rows.items()} == {
            "test_cloud:77:11": ("Overview (11).html", "Overview (11).html", f"{site.BASE}/spaces/ENG/pages/11",
                                 "page:11"),
            "test_cloud:77:12": ("Overview (12).html", "Overview (12).html", None, "page:12"),
            "test_cloud:77:11/a1": ("spec.txt", "spec.txt", f"{site.BASE}/pages/11/att/a1", "attachment:a1"),
        }
        # Every chunk carries the id a sync writes, so the next sync finds the same documents.
        assert {chunk["metadata"]["doc_id"] for chunk in world.store.get_chunks()} == {
            str(document_id(SOURCE_ID, key)) for key in rows
        }


@pytest.mark.unit
class TestPromotedAttachmentTracer:
    """Chat attachments made into a source: keyed by the name the user attached them under."""

    def test_attachments_keep_their_names_and_two_with_one_name_stay_two(self, pg_conn, upload_world, task_self):
        from docsgpt.api.user.sources import from_attachments

        storage, store = upload_world
        attached = [("Отчёт.md", NOTES, "att/1"), ("notes.md", CHAPTER, "att/2"), ("notes.md", ADDED, "att/3")]
        file_name_map, copy_files = {}, []
        # As ``/api/sources/from_attachments`` plans the copy, each naming its attachment and conversation.
        for number, (name, data, upload_path) in enumerate(attached, 1):
            storage.files[upload_path] = data
            stored = from_attachments._unique_name(from_attachments.safe_filename(name), set(file_name_map))
            file_name_map[stored] = name
            copy_files.append({"from": upload_path, "to": f"{BASE}/{stored}", "attachment_id": f"att-{number}",
                               "conversation_id": "conv-1", "media_type": "text/markdown"})

        worker.ingest_worker(
            task_self, "inputs", [".md"], "tracer", BASE, "tracer", OWNER,
            file_name_map=file_name_map, source_id=SOURCE_ID, copy_files=copy_files,
        )

        def lineage(number):
            # M04: the attachment and conversation a document came from, as structured lineage.
            return {"attachment_id": f"att-{number}", "conversation_id": "conv-1", "uploaded_by": OWNER}

        facts = {"media_type": "text/markdown"}
        _check_layers(pg_conn, store, SOURCE_ID, [
            Expected("Отчёт.md", "Отчёт.md", "Отчёт.md", NOTES, origin=lineage(1), facts=facts),
            Expected("notes.md", "notes.md", "notes.md", CHAPTER, origin=lineage(2), facts=facts),
            # The second "notes.md" can't take the name the first has: it keeps the one it is stored under.
            Expected("notes-2.md", "notes-2.md", "notes-2.md", ADDED, origin=lineage(3), facts=facts),
        ])


# ---------------------------------------------------------------------------
# Change detection edge cases: what a conditional fetch, a fingerprint or a rebuild must not miss
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestChangeDetectionEdges:
    """A metadata-only S3 replace, a branch that moves during a load, an unreadable old index, a partial parse."""

    def test_an_s3_metadata_only_replace_refreshes_the_objects_facts(self, remote_world, bucket):
        """CopyObject onto the same key with new metadata: same bytes and ETag, a new LastModified (D22)."""
        import datetime

        utc = datetime.timezone.utc
        bucket.objects["docs/plain.md"] = NOTES
        bucket.heads["docs/plain.md"] = {
            "ETag": '"e1"', "LastModified": datetime.datetime(2024, 1, 1, tzinfo=utc),
            "Metadata": {"department": "finance"},
        }
        remote_world.ingest("s3", S3_DATA)
        remote_world.embedded.clear()

        bucket.heads["docs/plain.md"] = {
            "ETag": '"e1"', "LastModified": datetime.datetime(2025, 6, 1, tzinfo=utc),
            "Metadata": {"department": "legal"},
        }
        result = remote_world.sync("s3", S3_DATA)

        # Read again, but the same text: its metadata is rewritten in place, nothing is embedded.
        assert result["files_metadata_updated"] == 1 and remote_world.embedded == []

        row = remote_world.rows()["s3://tracer-bucket/docs/plain.md"]
        assert _row_value("origin_modified_at", row["origin_modified_at"]) == "2025-06-01T00:00:00+00:00"
        for chunk in remote_world.store().get_chunks():
            assert chunk["metadata"]["origin"]["metadata"] == [{"name": "department", "value": "legal"}]

    def test_the_stored_github_fingerprint_is_the_commit_whose_files_were_read(
        self, remote_world, github_repo, monkeypatch,
    ):
        """The branch moves between the head-commit check and the tarball, then is reset to the first commit."""
        github_repo.update({"README.md": NOTES})
        serve = github_repo.get
        moved = {"done": False}

        def _racing_get(url, *args, **kwargs):
            if isinstance(url, str) and "/tarball/" in url and not moved["done"]:
                # Pushed after the fingerprint read commit A: the branch is at commit B, the tarball asked for is A.
                moved["done"] = True
                github_repo["README.md"] = NOTES_EDITED
            return serve(url, *args, **kwargs)

        monkeypatch.setattr("docsgpt.parser.remote.github_loader.requests.get", _racing_get)
        commit_a = github_repo.head
        remote_world.ingest("github", GITHUB_REPO)
        assert moved["done"]
        # The files were read at commit A, the head the fingerprint was taken from, not the branch's head then.
        assert [url.rsplit("/tarball/", 1)[1] for url in github_repo.requests if "/tarball/" in url] == [commit_a]
        assert "moved to Thursday" not in " ".join(_texts(remote_world))

        # Force-pushed back to commit A.
        github_repo["README.md"] = NOTES
        remote_world.sync("github", GITHUB_REPO)

        texts = " ".join(_texts(remote_world))
        assert "moved to Thursday" not in texts, "the index still holds commit B while the branch is at A"

    def test_a_rebuild_whose_old_index_cannot_be_read_loses_no_hand_added_chunk(
        self, remote_world, fake_web, monkeypatch,
    ):
        sites = {SETUP_URL: _setup_page(), NOTES_URL: _notes_page()}
        fake_web(sites)
        remote_world.ingest("website", _site(SETUP_URL, NOTES_URL))
        _hand_chunk(remote_world, "A note added by hand about the setup page.", SETUP_URL, "guide/setup.md")

        store = remote_world.store()
        original = type(store).get_chunks
        failed = {"n": 0}

        def _flaky(self, *args, **kwargs):
            if not failed["n"]:
                failed["n"] += 1
                raise RuntimeError("vector store timed out")
            return original(self, *args, **kwargs)

        remote_world.forget_manifest()
        monkeypatch.setattr(type(store), "get_chunks", _flaky)
        try:
            remote_world.sync("website", _site(SETUP_URL, NOTES_URL))
        except Exception:  # noqa: BLE001 - stopping the rebuild is one acceptable fix
            pass
        monkeypatch.setattr(type(store), "get_chunks", original)

        assert failed["n"] == 1
        assert "A note added by hand about the setup page." in _texts(remote_world)

    def test_an_index_that_can_never_be_read_is_rebuilt_but_a_storage_error_stops_the_rebuild(self, monkeypatch):
        """FAISS index files missing or out of step have nothing to carry; a storage outage is no such proof."""
        from docsgpt.vectorstore.vector_creator import VectorCreator

        opened = []

        def _failing(error):
            def _create(store_type, *args, **kwargs):
                opened.append(kwargs)
                try:
                    raise error
                except Exception as inner:
                    raise Exception(f"Error loading FAISS index: {inner}")
            return _create

        monkeypatch.setattr(settings, "VECTOR_STORE", "faiss")
        for error in (FileNotFoundError("Index files not found"), ValueError("out of step with its sidecar")):
            monkeypatch.setattr(VectorCreator, "create_vectorstore", _failing(error))
            assert worker._open_index_to_carry(SOURCE_ID) is None
        # Opened whatever model built it, and as empty when it has no files.
        assert opened[0] == {"create_if_missing": True, "skip_dimension_check": True}

        monkeypatch.setattr(VectorCreator, "create_vectorstore", _failing(ConnectionError("storage unreachable")))
        with pytest.raises(Exception, match="storage unreachable"):
            worker._open_index_to_carry(SOURCE_ID)

    def test_a_faiss_index_file_that_is_no_index_is_rebuilt_over_but_a_storage_error_is_not(
        self, monkeypatch, tmp_path,
    ):
        """A real FaissStore: bytes that read back as no index can never be carried; a failed read may pass."""
        from docsgpt.storage.local import LocalStorage
        from tests.vectorstore.test_faiss import _FakeEmbeddings

        storage = LocalStorage(base_dir=str(tmp_path))
        folder = tmp_path / "indexes" / SOURCE_ID
        folder.mkdir(parents=True)
        (folder / "index.faiss").write_bytes(b"not an index")
        (folder / "index.json").write_text("{}")
        monkeypatch.setattr(settings, "VECTOR_STORE", "faiss")
        monkeypatch.setattr("docsgpt.vectorstore.faiss.StorageCreator.get_storage", lambda: storage)
        monkeypatch.setattr(
            "docsgpt.vectorstore.base.BaseVectorStore._get_embeddings", lambda self, *a, **k: _FakeEmbeddings(),
        )

        assert worker._open_index_to_carry(SOURCE_ID) is None

        def _unreachable(path):
            raise ConnectionError("storage unreachable")

        monkeypatch.setattr(storage, "get_file", _unreachable)
        with pytest.raises(Exception, match="storage unreachable"):
            worker._open_index_to_carry(SOURCE_ID)

    def test_a_faiss_index_whose_sidecars_could_not_be_read_for_now_stops_the_rebuild(self, monkeypatch, tmp_path):
        """index.faiss reads fine but both sidecar reads fail: the next read may pass, so nothing is rebuilt over."""
        from docsgpt.storage.local import LocalStorage
        from docsgpt.vectorstore.faiss import FaissStore
        from tests.vectorstore.test_faiss import _FakeEmbeddings, _seed_docs

        storage = LocalStorage(base_dir=str(tmp_path))
        monkeypatch.setattr(settings, "VECTOR_STORE", "faiss")
        monkeypatch.setattr("docsgpt.vectorstore.faiss.StorageCreator.get_storage", lambda: storage)
        monkeypatch.setattr(
            "docsgpt.vectorstore.base.BaseVectorStore._get_embeddings", lambda self, *a, **k: _FakeEmbeddings(),
        )
        FaissStore(SOURCE_ID, "key", docs_init=_seed_docs()).save_local()
        real_get = storage.get_file

        def _sidecar_timeout(path):
            if path.endswith("index.faiss"):
                return real_get(path)
            raise TimeoutError(f"read timed out: {path}")

        monkeypatch.setattr(storage, "get_file", _sidecar_timeout)
        with pytest.raises(Exception, match="read timed out"):
            worker._open_index_to_carry(SOURCE_ID)

    def test_an_s3_pdf_parsed_without_some_pages_is_read_again_on_the_next_sync(
        self, remote_world, bucket, monkeypatch,
    ):
        """OCR failed for a page (no refusal): the text is indexed, but neither ETag nor fingerprint vouches for it."""
        from pathlib import Path

        from docsgpt.parser.file import bulk

        pdf = (Path(__file__).parents[1] / "e2e/fixtures/docs/small.pdf").read_bytes()
        meta = {"parse_engine": "pdf-engine", "pdf_pages": 2, "ocr_pages_failed": 1}
        extractor = bulk.DEFAULT_FILE_EXTRACTOR[".pdf"]
        monkeypatch.setattr(extractor, "get_file_metadata", lambda file: dict(meta))
        real_parse = extractor.parse_file
        monkeypatch.setattr(extractor, "parse_file", lambda file, errors="ignore": real_parse(file, errors=errors) + (
            "" if meta.get("ocr_pages_failed") else "\n\nThe recovered second page names the Halvorsen account."
        ))
        bucket.objects.update({"reports/q1.pdf": pdf, "notes.md": NOTES})
        remote_world.ingest("s3", S3_DATA)
        assert remote_world.rows()["s3://tracer-bucket/reports/q1.pdf"]["parse"].get("partial") is True
        bucket.reads.clear()

        # Nothing changed upstream and OCR still fails: read again, and again kept unvouched for.
        remote_world.sync("s3", S3_DATA)
        assert bucket.reads == ["reports/q1.pdf"]
        bucket.reads.clear()

        # OCR works again; nothing changed upstream.
        meta.pop("ocr_pages_failed")
        remote_world.sync("s3", S3_DATA)
        assert bucket.reads == ["reports/q1.pdf"], "only the partly parsed PDF is read again"
        assert "Halvorsen" in " ".join(_texts(remote_world)), "the recovered page's text is indexed"
        assert not remote_world.rows()["s3://tracer-bucket/reports/q1.pdf"]["parse"].get("partial")

        # Read whole now: the next sync reads nothing again.
        bucket.reads.clear()
        assert remote_world.sync("s3", S3_DATA)["no_changes"] is True
        assert bucket.reads == []


def _texts_by_url(world: "RemoteWorld") -> Dict[str, str]:
    """Each stored page's text (its chunks joined), by the address its chunks carry."""
    out: Dict[str, List[str]] = {}
    for chunk in world.store().get_chunks():
        meta = chunk["metadata"]
        out.setdefault(meta.get("url") or meta.get("source"), []).append(chunk["text"])
    return {url: " ".join(texts) for url, texts in out.items()}


@pytest.mark.unit
class TestWebsiteConditionalSyncEdges:
    """A Website sync that fetches only what changed (D22): what a 304, a refresh or a setting may leave stale."""

    LAST_MODIFIED = "Tue, 05 Mar 2024 10:00:00 GMT"

    def test_a_page_that_now_redirects_is_not_kept_on_its_targets_304(self, remote_world, fake_web):
        """Page A now redirects to page B; B must not answer A's validators and leave A's old text indexed."""
        old, new = "https://docs.example.com/old", "https://docs.example.com/new"
        sites = {old: page("Old", "The old page explains the retired setup in a full sentence.") + (
            {"Last-Modified": self.LAST_MODIFIED},
        )}
        fake_web(sites)
        remote_world.ingest("website", _site(old))

        sites[old] = (301, new)
        # B carries the same Last-Modified (a server comparing If-Modified-Since answers 304 to it).
        sites[new] = page("New", "The new page explains the current setup in a full sentence.") + (
            {"Last-Modified": self.LAST_MODIFIED},
        )
        remote_world.sync("website", _site(old))

        texts = " ".join(_texts_by_url(remote_world).values())
        assert "current setup" in texts
        assert "retired setup" not in texts

    def test_a_refresh_leaves_no_validator_that_vouches_for_the_text_it_replaced(
        self, remote_world, fake_web, task_self,
    ):
        """Sync indexes A (ETag v1), a refresh stores B (v2), upstream rolls back to A: the next sync must store A."""
        version_a = page("Setup guide", "Install the agent, then point it at your documents.") + ({"ETag": '"v1"'},)
        version_b = page("Setup guide", "Install the agent on Thursday, then point it elsewhere.") + ({"ETag": '"v2"'},)
        sites = {SETUP_URL: version_a}
        fake_web(sites)
        remote_world.ingest("website", _site(SETUP_URL))

        sites[SETUP_URL] = version_b
        worker.website_pages_worker(task_self, SOURCE_ID, OWNER, "refresh", file_path="guide/setup.md", url=SETUP_URL)
        assert "Thursday" in _texts_by_url(remote_world)[SETUP_URL]

        sites[SETUP_URL] = version_a
        remote_world.sync("website", _site(SETUP_URL))

        assert "Thursday" not in _texts_by_url(remote_world)[SETUP_URL]

    def test_a_refresh_leaves_no_text_hash_that_vouches_for_the_text_it_replaced(
        self, remote_world, fake_web, task_self,
    ):
        """The same rollback with no validators at all: the stale record's text hash matches A, so B stays."""
        version_a = page("Setup guide", "Install the agent, then point it at your documents.")
        version_b = page("Setup guide", "Install the agent on Thursday, then point it elsewhere.")
        sites = {SETUP_URL: version_a}
        fake_web(sites)
        remote_world.ingest("website", _site(SETUP_URL))

        sites[SETUP_URL] = version_b
        worker.website_pages_worker(task_self, SOURCE_ID, OWNER, "refresh", file_path="guide/setup.md", url=SETUP_URL)
        assert "Thursday" in _texts_by_url(remote_world)[SETUP_URL]
        sites[SETUP_URL] = version_a
        remote_world.sync("website", _site(SETUP_URL))

        assert "Thursday" not in _texts_by_url(remote_world)[SETUP_URL]

    @pytest.mark.parametrize("validators", [{"ETag": '"v2"'}, {}])
    def test_a_sync_after_a_refresh_embeds_nothing_when_the_page_is_unchanged(
        self, remote_world, fake_web, task_self, validators,
    ):
        """The refreshed copy's record is the one a sync would write: its 304, or its text again, keeps it."""
        version_b = page("Setup guide", "Install the agent on Thursday, then point it elsewhere.") + (validators,)
        sites = {SETUP_URL: page("Setup guide", "Install the agent, then point it at your documents.")}
        fake_web(sites)
        remote_world.ingest("website", _site(SETUP_URL))
        sites[SETUP_URL] = version_b
        worker.website_pages_worker(task_self, SOURCE_ID, OWNER, "refresh", file_path="guide/setup.md", url=SETUP_URL)
        remote_world.embedded.clear()

        remote_world.sync("website", _site(SETUP_URL))

        assert remote_world.embedded == []
        assert "Thursday" in _texts_by_url(remote_world)[SETUP_URL]

    def test_a_removed_page_leaves_no_manifest_record(self, remote_world, fake_web, task_self):
        """A page removed on its own takes its record with it: none vouches for it if it is added back."""
        fake_web({SETUP_URL: page("Setup guide") + ({"ETag": '"v1"'},), NOTES_URL: _notes_page()})
        remote_world.ingest("website", _site(SETUP_URL, NOTES_URL))

        def recorded():
            return set(SourcesRepository(remote_world.pg).get_remote_files(SOURCE_ID)["files"])

        assert recorded() == {"guide/setup.md", "notes.md"}
        SourcesRepository(remote_world.pg).update(SOURCE_ID, OWNER, {"remote_data": _site(NOTES_URL)})
        worker.website_pages_worker(
            task_self, SOURCE_ID, OWNER, "remove", pages=[{"path": "guide/setup.md", "url": SETUP_URL}],
        )

        assert recorded() == {"notes.md"}

    def test_an_unchanged_page_keeps_its_path_when_a_colliding_page_is_fetched(self, remote_world, fake_web):
        """``/a`` (a.md) answers 304 and ``/a.html`` (a-2.md) changes: both pages stay indexed."""
        a, a_html = "https://docs.example.com/a", "https://docs.example.com/a.html"
        sites = {
            a: page("Plain", "The plain address explains alpha in a full sentence.") + ({"ETag": '"a1"'},),
            a_html: page("Html", "The html address explains beta in a full sentence."),
        }
        fake_web(sites)
        remote_world.ingest("website", _site(a, a_html))
        assert set(_leaf_paths(remote_world.tree())) == {"a.md", "a-2.md"}

        sites[a_html] = page("Html", "The html address explains gamma now, in a full sentence.")
        remote_world.sync("website", _site(a, a_html))

        texts = _texts_by_url(remote_world)
        assert "alpha" in texts.get(a, ""), texts
        assert "gamma" in texts.get(a_html, ""), texts
        assert set(remote_world.rows()) == {a, a_html}

    LINKED = (
        "<html><head><title>Setup guide</title></head><body><main><p>Install the agent from "
        "<a href='https://example.com/download'>the download page</a>, then point it at your documents.</p>"
        "</main></body></html>"
    )

    def test_a_changed_keep_links_reaches_a_page_that_answers_304(self, remote_world, fake_web):
        """Toggling keep_links must change the stored text of every page, unchanged ones included."""
        fake_web({SETUP_URL: ("text/html; charset=utf-8", self.LINKED, {"ETag": '"v1"'})})
        remote_world.ingest("website", _site(SETUP_URL))
        assert "https://example.com/download" not in _texts_by_url(remote_world)[SETUP_URL]

        remote_world.sync("website", {**_site(SETUP_URL), "keep_links": True})

        assert "https://example.com/download" in _texts_by_url(remote_world)[SETUP_URL]

    def test_a_keep_links_toggle_re_embeds_only_the_pages_whose_text_changed(self, remote_world, fake_web):
        """The switch fetches every page whole once; a page without links reads the same and is not embedded."""
        sites = {
            SETUP_URL: ("text/html; charset=utf-8", self.LINKED, {"ETag": '"v1"'}),
            NOTES_URL: _notes_page() + ({"ETag": '"n1"'},),
        }
        web = fake_web(sites)
        remote_world.ingest("website", _site(SETUP_URL, NOTES_URL))
        remote_world.embedded.clear()

        on = {**_site(SETUP_URL, NOTES_URL), "keep_links": True}
        result = remote_world.sync("website", on)

        assert "If-None-Match" not in (web.headers[NOTES_URL] or {})
        assert result["files_changed"] == 1
        assert remote_world.embedded and all("https://example.com/download" in t for t in remote_world.embedded)
        assert "https://example.com/download" in _texts_by_url(remote_world)[SETUP_URL]

        # Under the new setting the validators are trusted again.
        remote_world.embedded.clear()
        remote_world.sync("website", on)
        assert web.headers[NOTES_URL]["If-None-Match"] == '"n1"' and remote_world.embedded == []

    def test_a_keep_links_source_whose_validators_name_no_setting_re_embeds_nothing(self, remote_world, fake_web):
        """A manifest whose validators were stored without the setting: its pages are fetched whole, none embedded."""
        sites = {SETUP_URL: ("text/html; charset=utf-8", self.LINKED, {"ETag": '"v1"'})}
        web = fake_web(sites)
        on = {**_site(SETUP_URL), "keep_links": True}
        remote_world.ingest("website", on)
        repo = SourcesRepository(remote_world.pg)
        manifest = repo.get_remote_files(SOURCE_ID)
        for record in manifest["files"].values():
            record["fetch"].pop("inputs")
        repo.update(SOURCE_ID, OWNER, {"remote_files": manifest})
        held = {cid: dict(chunk) for cid, chunk in remote_world.store().chunks.items()}
        remote_world.embedded.clear()

        result = remote_world.sync("website", on)

        assert "If-None-Match" not in (web.headers[SETUP_URL] or {})
        assert remote_world.embedded == [] and result.get("files_changed", 0) == 0
        assert remote_world.store().chunks == held
        assert all(r["fetch"]["inputs"] == {"keep_links": True} for r in repo.get_remote_files(SOURCE_ID)["files"].values())

        # That sync tagged the record: the next one asks for the page only if it changed, and embeds nothing.
        web.headers.clear()
        remote_world.sync("website", on)
        assert web.headers[SETUP_URL]["If-None-Match"] == '"v1"' and remote_world.embedded == []


def _leaf_paths(tree: dict, prefix: str = "") -> List[str]:
    """Every leaf path of a directory structure."""
    out = []
    for name, node in tree.items():
        path = f"{prefix}{name}"
        if isinstance(node, dict) and ("type" in node or "url" in node or "token_count" in node):
            out.append(path)
        elif isinstance(node, dict):
            out.extend(_leaf_paths(node, f"{path}/"))
    return out

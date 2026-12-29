"""A store change is checked on delivery before any shortcut, provider call or vector write."""

import datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from docsgpt import worker
from docsgpt.core.settings import settings
from docsgpt.parser.file.bulk import SimpleDirectoryReader
from docsgpt.parser.file.ocr_parser import OcrLanguageError
from docsgpt.storage.db import source_store
from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from tests.worker.test_incremental_sync import (  # noqa: F401 - pytest fixtures
    MemoryStore, SharedTable, harness, remote, staged, staged_remote,
)

_UPLOAD = worker.upload_index

OWNER = "owner"
PAUSED = {"status": "skipped", "reason": "vector_store_mismatch"}
TOKEN = {"token": "confirmed", "remove_manual": False}
PENDING = {"indexed": "qdrant", "configured": "faiss", "token": "confirmed"}


@pytest.fixture
def changed(pg_conn, patch_worker_db, published, monkeypatch):
    monkeypatch.setattr(settings, "VECTOR_STORE", "faiss")
    repo = SourcesRepository(pg_conn)
    return repo.create(
        "Docs", user_id=OWNER, type="crawler", file_path="files",
        remote_data={"url": "https://example.com", "sync_fingerprint": "unchanged"},
        metadata={"vector_store": "qdrant", "store_rebuild": PENDING, "rechunk_pending": True},
    )


def _unexpected(*args, **kwargs):
    pytest.fail("a mismatched source must pause before work starts")


def test_scheduled_checks_precede_account_or_credential_resolution(changed, task_self, monkeypatch):
    monkeypatch.setattr(worker, "_sync_pause_holds", _unexpected)
    monkeypatch.setattr(worker, "_scheduled_sync_payer", _unexpected)
    monkeypatch.setattr(worker, "_dispatch_scheduled_sync", _unexpected)
    assert worker._queue_scheduled_sync(changed, datetime.datetime.now(datetime.timezone.utc), None, {}) == "skipped"
    assert worker.sync_connector_source(task_self, str(changed["id"])) == PAUSED


@pytest.mark.parametrize("confirmation", [None, {"token": "stale"}, TOKEN])
def test_delivery_checks_the_locked_row_and_actual_destination(changed, task_self, monkeypatch, confirmation):
    if confirmation == TOKEN:
        monkeypatch.setattr(settings, "VECTOR_STORE", "milvus")
    monkeypatch.setattr(worker, "begin_catalog_write", _unexpected)
    monkeypatch.setattr(worker, "_reembed_for_current_model", _unexpected)
    source_id = str(changed["id"])
    option = {"store_rebuild": confirmation} if confirmation else {}
    assert worker.sync(task_self, {}, "Docs", OWNER, "crawler", "daily", doc_id=source_id, **option) == PAUSED
    assert worker.ingest_connector(
        task_self, "Docs", OWNER, "google_drive", operation_mode="sync", doc_id=source_id, **option,
    ) == PAUSED
    result = worker.reingest_source_worker(task_self, source_id, OWNER, **option)
    assert {key: result[key] for key in PAUSED} == PAUSED
    assert not worker._can_edit_index_in_place({**changed, "model": settings.EMBEDDINGS_NAME})


@pytest.mark.parametrize("kind", ["file", "remote", "connector", "direct_sync"])
def test_retried_ingest_does_not_overwrite_a_published_source(changed, task_self, tmp_path, monkeypatch, kind):
    monkeypatch.setattr(worker, "_ocr_billed", _unexpected)
    monkeypatch.setattr(worker, "embed_and_store_documents", _unexpected)
    monkeypatch.setattr(worker.RemoteCreator, "create_loader", _unexpected)
    monkeypatch.setattr(worker.ConnectorCreator, "create_connector", _unexpected)
    storage = MagicMock()
    storage.is_directory.side_effect = _unexpected
    monkeypatch.setattr(worker.StorageCreator, "get_storage", lambda: storage)
    source_id = str(changed["id"])
    task_self.request.retries = 1
    if kind == "file":
        result = worker.ingest_worker(
            task_self, "inputs", [".txt"], "Docs", "files", "a.txt", OWNER, source_id=source_id,
        )
    elif kind in {"remote", "direct_sync"}:
        options = {"operation_mode": "sync", "doc_id": source_id} if kind == "direct_sync" else {"source_id": source_id}
        result = worker.remote_worker(task_self, {}, "Docs", OWNER, "crawler", directory=str(tmp_path), **options)
    else:
        result = worker.ingest_connector(
            task_self, "Docs", OWNER, "google_drive", session_token="x", source_id=source_id,
        )
    assert {key: result[key] for key in PAUSED} == PAUSED


@pytest.fixture
def unchecked(pg_conn, changed, monkeypatch):
    """An unmarked source with a confirmation issued before the refusal existed, while the baseline is unreadable."""
    monkeypatch.setattr(source_store, "_baseline", "unknown")
    repo = SourcesRepository(pg_conn)
    repo.update(str(changed["id"]), OWNER, {"metadata": {"store_rebuild": {**PENDING, "indexed": "unknown"}}})
    return repo.get(str(changed["id"]), OWNER)


@pytest.mark.parametrize("job", ["sync", "reingest", "connector", "connector_retry", "scheduled_connector"])
def test_every_rebuild_job_refuses_while_the_store_is_unknown(unchecked, task_self, monkeypatch, published, job):
    monkeypatch.setattr(worker, "begin_catalog_write", _unexpected)
    monkeypatch.setattr(worker, "embed_and_store_documents", _unexpected)
    monkeypatch.setattr(worker.ConnectorCreator, "create_connector", _unexpected)
    source_id = str(unchecked["id"])
    if job == "sync":
        result = worker.sync(
            task_self, {}, "Docs", OWNER, "crawler", "daily", doc_id=source_id, notify_skip=True, store_rebuild=TOKEN,
        )
    elif job == "reingest":
        result = worker.reingest_source_worker(task_self, source_id, OWNER, store_rebuild=TOKEN)
    elif job == "scheduled_connector":
        result = worker.sync_connector_source(task_self, source_id)
    else:
        options = {"operation_mode": "sync", "doc_id": source_id, "store_rebuild": TOKEN}
        if job == "connector_retry":
            task_self.request.retries = 1
            options = {"source_id": source_id}
        result = worker.ingest_connector(task_self, "Docs", OWNER, "google_drive", session_token="x", **options)
    assert {key: result[key] for key in PAUSED} == {"status": "skipped", "reason": "vector_store_unchecked"}
    if job != "scheduled_connector":
        assert "Couldn't check which vector store" in str(published)


def test_a_publication_is_refused_while_the_store_is_unknown(unchecked, monkeypatch):
    """A confirmed run can lose sight of the baseline before its swap."""
    import json

    discard = MagicMock()
    monkeypatch.setattr(worker, "discard_staged_index", discard)
    monkeypatch.setattr(worker, "promote_staged_index", _unexpected)
    source_id = str(unchecked["id"])
    form = {"tokens": 1, "directory_structure": "{}", "store_rebuild": json.dumps(TOKEN)}
    with pytest.raises(RuntimeError, match="Couldn't check which vector store"):
        worker._publish_staged_index(source_id, f"{source_id}:staging", 1, form, [], 0)
    discard.assert_called_once_with(source_id)
    with pytest.raises(RuntimeError, match="Couldn't check which vector store"):
        worker._save_source_sync_state(source_id, published=True, confirmation=TOKEN)


def test_a_page_change_says_the_store_could_not_be_checked(unchecked, task_self, monkeypatch):
    monkeypatch.setattr(worker, "_website_to_change", lambda *args: unchecked)
    with pytest.raises(ValueError, match="Couldn't check which vector store"):
        worker.website_pages_worker(task_self, str(unchecked["id"]), OWNER, "refresh", url="https://example.com")


@pytest.mark.parametrize("state", ["changed", "unchecked"])
def test_a_scheduled_sync_passed_over_for_its_store_is_logged(request, caplog, state):
    source = request.getfixturevalue(state)
    with caplog.at_level("INFO"):
        outcome = worker._queue_scheduled_sync(source, datetime.datetime.now(datetime.timezone.utc), None, {})
    assert outcome == "skipped"
    reason = "vector_store_unchecked" if state == "unchecked" else "vector_store_mismatch"
    assert f"scheduled sync of source {source['id']}: {reason}" in caplog.text


@pytest.fixture
def publish_to_api(pg_conn, monkeypatch):
    """Upload through the Flask endpoint in-process, including the actual FAISS files."""
    import io

    from tests.api.test_internal_routes import _make_app, _patch_db, _TEST_KEY

    monkeypatch.setattr(settings, "INTERNAL_KEY", _TEST_KEY)

    def post(url, data, headers, files=None, **kwargs):
        form = dict(data)
        for name, file in (files or {}).items():
            form[name] = (io.BytesIO(file.read()), file.name)
        with _patch_db(pg_conn), _make_app().test_client() as client:
            response = client.post("/api/upload_index", headers=headers, data=form)
        assert response.status_code == 200, response.json
        answer = MagicMock()
        answer.json.return_value = response.json
        return answer

    monkeypatch.setattr(worker.requests, "post", post)


@pytest.fixture
def uploaded(changed, pg_conn, publish_to_api, tmp_path, monkeypatch):
    """An existing three-file source with matching hashes and no index in the destination."""
    import hashlib
    import io

    from docsgpt.storage.local import LocalStorage
    from docsgpt.vectorstore.base import BaseVectorStore
    from tests.vectorstore.test_faiss import _FakeEmbeddings

    storage = LocalStorage(base_dir=str(tmp_path))
    monkeypatch.setattr(settings, "EMBEDDINGS_BATCH_SIZE", 1)
    monkeypatch.setattr(BaseVectorStore, "_get_embeddings", lambda *args: _FakeEmbeddings())
    monkeypatch.setattr(worker.StorageCreator, "get_storage", lambda: storage)
    monkeypatch.setattr("docsgpt.parser.embedding_pipeline.db_session", worker.db_session)
    tree = {}
    for word in ("Paris", "Database", "Celery"):
        data = (word + " handbook").encode()
        storage.save_file(io.BytesIO(data), f"files/{word}.txt")
        tree[f"{word}.txt"] = {
            "type": "text/plain", "size_bytes": len(data), "token_count": 4, "sha256": hashlib.sha256(data).hexdigest(),
        }
    source_id = str(changed["id"])
    repo = SourcesRepository(pg_conn)
    repo.update(source_id, OWNER, {
        "directory_structure": tree, "type": "local", "model": "old-model", "chunk_count": 3,
        "config": {"chunking": {"max_tokens": 810}},
    })
    return source_id, storage


def _save_chunking(pg_conn, source_id: str, max_tokens: int, owner: str = OWNER) -> dict:
    """Save a chunking change through the settings endpoint while a worker is running."""
    from flask import Flask, request

    from docsgpt.api.user.sources.routes import SourceConfigResource
    from tests.api.user.sources.test_routes import _patch_db

    with _patch_db(pg_conn), Flask(__name__).test_request_context(
        f"/api/sources/{source_id}/config", method="PATCH", json={"chunking": {"max_tokens": max_tokens}},
    ):
        request.decoded_token = {"sub": owner}
        response = SourceConfigResource().patch(source_id)
    assert response.status_code == 200 and response.json["requires_reingest"], response.json
    return response.json


def test_a_new_chunking_save_after_upload_invalidates_the_swap_and_its_retry(
    uploaded, task_self, pg_conn, monkeypatch,
):
    """Only the latest confirmed build can replace the live index and consume the settings change."""
    from docsgpt.vectorstore.vector_creator import VectorCreator

    source_id, _ = uploaded
    repo = SourcesRepository(pg_conn)
    task_self.request.id = "first-publication"
    worker.reingest_source_worker(task_self, source_id, OWNER, store_rebuild=TOKEN)
    before = SourceDocumentsRepository(pg_conn).list_for_source(source_id)
    monkeypatch.setattr(settings, "VECTOR_STORE", "pgvector")
    first = _save_chunking(pg_conn, source_id, 820)["store_rebuild"]
    table = SharedTable()
    monkeypatch.setattr(VectorCreator, "create_vectorstore", lambda store, source_id, **kw: table.view(source_id))

    def embed(docs, folder, source, task, index_id=None, **kwargs):
        view = table.view(index_id)
        view.delete_index()
        return len(view.add_texts([doc.page_content for doc in docs], [doc.metadata for doc in docs]))

    monkeypatch.setattr(worker, "embed_and_store_documents", embed)
    saved = {}

    def accept_then_edit(path, data):
        result = _UPLOAD(path, data)
        assert result == {"status": "ok"} and data["staged"] == "1"
        saved.update(_save_chunking(pg_conn, source_id, 830))
        return result

    with monkeypatch.context() as racing:
        racing.setattr(worker, "upload_index", accept_then_edit)
        with pytest.raises(RuntimeError, match="Vector store changed"):
            worker.reingest_source_worker(task_self, source_id, OWNER, store_rebuild={"token": first})

    row = repo.get(source_id, OWNER)
    assert row["config"]["chunking"]["max_tokens"] == 830
    assert row["metadata"]["rechunk_pending"] is True
    assert row["metadata"]["store_rebuild"]["token"] == saved["store_rebuild"] != first
    assert row["metadata"]["vector_store"] == "faiss"
    assert not table.texts(source_id)
    assert SourceDocumentsRepository(pg_conn).list_for_source(source_id) == before
    task_self.request.retries = 1
    result = worker.reingest_source_worker(task_self, source_id, OWNER, store_rebuild={"token": first})
    assert result["reason"] == "vector_store_mismatch"
    assert repo.get(source_id, OWNER)["metadata"] == row["metadata"]
    result = worker.reingest_source_worker(task_self, source_id, OWNER, store_rebuild={"token": saved["store_rebuild"]})
    assert result["chunks_added"] == 3 == len(table.texts(source_id))
    metadata = repo.get(source_id, OWNER)["metadata"]
    assert metadata["vector_store"] == "pgvector"
    assert "store_rebuild" not in metadata and "rechunk_pending" not in metadata


@pytest.mark.parametrize("missing_index", [True, False])
def test_a_same_store_reingest_only_clears_the_chunking_change_it_applied(
    uploaded, task_self, pg_conn, monkeypatch, missing_index,
):
    """A save during the run must re-chunk every unchanged file on the next run."""
    source_id, _ = uploaded
    repo = SourcesRepository(pg_conn)
    task_self.request.id = "initial"
    if not missing_index:
        worker.reingest_source_worker(task_self, source_id, OWNER, store_rebuild=TOKEN)
    repo.update(source_id, OWNER, {"metadata": {"vector_store": "faiss", "rechunk_pending": True}})
    with monkeypatch.context() as racing:
        racing.setattr(worker, "_save_ocr_skipped", lambda *a, **kw: _save_chunking(pg_conn, source_id, 820))
        result = worker.reingest_source_worker(task_self, source_id, OWNER)
    assert result["status"] == "completed"
    row = repo.get(source_id, OWNER)
    assert row["config"]["chunking"]["max_tokens"] == 820
    assert row["metadata"]["rechunk_pending"] is True
    task_self.request.retries = 1
    result = worker.reingest_source_worker(task_self, source_id, OWNER)
    assert result["modified_files"] == ["Celery.txt", "Database.txt", "Paris.txt"]
    assert "rechunk_pending" not in repo.get(source_id, OWNER)["metadata"]
    assert worker.reingest_source_worker(task_self, source_id, OWNER)["status"] == "no_changes"


@pytest.mark.parametrize("save_again", [False, True])
def test_legacy_upload_metadata_does_not_hide_a_pending_rechunk(
    uploaded, task_self, pg_conn, save_again,
):
    """A pre-upgrade row can hold the metadata object as JSON text."""
    import json

    from sqlalchemy import text

    source_id, _ = uploaded
    task_self.request.id = "initial"
    worker.reingest_source_worker(task_self, source_id, OWNER, store_rebuild=TOKEN)
    metadata = {"vector_store": "faiss", "rechunk_pending": True, "other": 42}
    pg_conn.execute(
        text("UPDATE sources SET metadata = to_jsonb(CAST(:raw AS text)) WHERE id = CAST(:id AS uuid)"),
        {"id": source_id, "raw": json.dumps(metadata)},
    )
    if save_again:
        _save_chunking(pg_conn, source_id, 840)
    result = worker.reingest_source_worker(task_self, source_id, OWNER)
    assert result["modified_files"] == ["Celery.txt", "Database.txt", "Paris.txt"]
    after = SourcesRepository(pg_conn).get(source_id, OWNER)["metadata"]
    assert after["other"] == 42 and "rechunk_pending" not in after


def test_confirmed_upload_builds_all_files_in_empty_faiss_and_switching_back_pauses(
    uploaded, task_self, pg_conn, monkeypatch,
):
    from docsgpt.vectorstore.faiss import FaissStore

    source_id, storage = uploaded
    monkeypatch.setattr(worker, "_reembed_for_current_model", _unexpected)
    assert not storage.file_exists(f"indexes/{source_id}/index.faiss")
    result = worker.reingest_source_worker(task_self, source_id, OWNER, store_rebuild=TOKEN)
    assert result["status"] == "completed" and result["chunks_added"] == 3
    row = SourcesRepository(pg_conn).get(source_id, OWNER)
    assert row["metadata"]["vector_store"] == "faiss" and "store_rebuild" not in row["metadata"]
    assert "rechunk_pending" not in row["metadata"]
    assert row["model"] == settings.EMBEDDINGS_NAME
    assert {chunk["text"].strip() for chunk in FaissStore(source_id, "key").get_chunks()} == {
        "Paris handbook", "Database handbook", "Celery handbook",
    }
    assert worker.reingest_source_worker(task_self, source_id, OWNER, store_rebuild=TOKEN)["status"] == "skipped"
    monkeypatch.setattr(settings, "VECTOR_STORE", "qdrant")
    assert worker.reingest_source_worker(task_self, source_id, OWNER)["reason"] == "vector_store_mismatch"


def test_refused_rebuild_does_not_repair_the_faiss_catalog_from_empty_pgvector(
    uploaded, task_self, pg_conn, monkeypatch,
):
    """A failed job leaves a write mark. Only the published store can repair it."""
    from docsgpt.vectorstore.vector_creator import VectorCreator

    source_id, _ = uploaded
    repo = SourcesRepository(pg_conn)
    catalog = SourceDocumentsRepository(pg_conn)
    task_self.request.id = "first-publication"
    worker.reingest_source_worker(task_self, source_id, OWNER, store_rebuild=TOKEN)
    before = catalog.list_for_source(source_id)
    assert len(before) == 3

    with monkeypatch.context() as switched:
        switched.setattr(settings, "VECTOR_STORE", "pgvector")
        repo.set_metadata_key(source_id, OWNER, "store_rebuild", {
            "indexed": "faiss", "configured": "pgvector", "token": "confirmed",
        })
        switched.setattr(worker, "embed_and_store_documents", lambda *a, **kw: 3)
        switched.setattr(worker, "upload_index", lambda *a: PAUSED)
        destination = MemoryStore()
        switched.setattr(VectorCreator, "create_vectorstore", lambda *a, **kw: destination)
        with pytest.raises(RuntimeError, match="Vector store changed"):
            worker.reingest_source_worker(task_self, source_id, OWNER, store_rebuild=TOKEN)
        mark = repo.get(source_id, OWNER)["metadata"]["documents_stamped"]
        assert mark["writing"] is True

        worker.stamp_pending_sources()
        assert catalog.list_for_source(source_id) == before
        assert worker.stamp_source_documents(source_id) == {"source_id": source_id, **PAUSED}
        assert repo.get(source_id, OWNER)["metadata"]["documents_stamped"] == mark

    assert worker.stamp_pending_sources()["stamped"] == 1
    assert len(catalog.list_for_source(source_id)) == 3
    assert "writing" not in repo.get(source_id, OWNER)["metadata"]["documents_stamped"]


def test_a_published_swap_can_repair_its_catalog_without_consuming_a_later_save(
    uploaded, task_self, pg_conn, monkeypatch,
):
    """A settings save after the swap belongs to the new index, even if its catalog write fails."""
    from qdrant_client import QdrantClient

    from docsgpt.vectorstore.vector_creator import VectorCreator
    from tests.vectorstore.test_qdrant import _store_for

    source_id, _ = uploaded
    repo = SourcesRepository(pg_conn)
    repo.update(source_id, OWNER, {"metadata": {"vector_store": "faiss"}})
    monkeypatch.setattr(settings, "VECTOR_STORE", "qdrant")
    client = QdrantClient(location=":memory:")
    monkeypatch.setattr(
        VectorCreator, "create_vectorstore", lambda store, source_id, *a, **kw: _store_for(source_id, client),
    )
    task_self.request.id = "staged-publication"
    token = _save_chunking(pg_conn, source_id, 820)["store_rebuild"]
    saved = {}

    def save_then_fail(*args):
        saved.update(_save_chunking(pg_conn, source_id, 830))
        raise RuntimeError("catalog unavailable")

    with monkeypatch.context() as failure:
        failure.setattr(SourceDocumentsRepository, "replace_for_source", save_then_fail)
        result = worker.reingest_source_worker(task_self, source_id, OWNER, store_rebuild={"token": token})
    assert result["chunks_added"] == 3 == len(_store_for(source_id, client).get_chunks())
    assert saved["requires_reingest"] and "store_rebuild" not in saved
    catalog = SourceDocumentsRepository(pg_conn)
    assert not catalog.list_for_source(source_id)
    metadata = repo.get(source_id, OWNER)["metadata"]
    assert metadata["vector_store"] == "qdrant" and metadata["documents_stamped"]["repair"]
    report = worker.stamp_pending_sources()
    assert report["stamped"] == 1, report
    assert len(catalog.list_for_source(source_id)) == 3
    metadata = repo.get(source_id, OWNER)["metadata"]
    assert metadata["documents_stamped"]["done"] and metadata["rechunk_pending"]


@pytest.mark.parametrize("marked", [True, False])
def test_a_confirmed_rechunk_recovers_an_empty_faiss_directory_under_the_same_name(
    uploaded, task_self, pg_conn, monkeypatch, marked,
):
    from docsgpt.vectorstore.faiss import FaissStore

    source_id, _ = uploaded
    repo = SourcesRepository(pg_conn)
    metadata = {"rechunk_pending": True}
    if marked:
        metadata["vector_store"] = "faiss"
    repo.update(source_id, OWNER, {"metadata": metadata})
    monkeypatch.setattr(worker, "_reembed_for_current_model", _unexpected)
    result = worker.reingest_source_worker(task_self, source_id, OWNER)
    assert result["status"] == "completed"
    assert repo.get(source_id, OWNER)["metadata"]["vector_store"] == "faiss"
    assert "rechunk_pending" not in repo.get(source_id, OWNER)["metadata"]
    assert {chunk["text"].strip() for chunk in FaissStore(source_id, "key").get_chunks()} == {
        "Paris handbook", "Database handbook", "Celery handbook",
    }


def test_missing_faiss_cannot_silently_drop_manual_chunks_on_a_rechunk(uploaded, task_self, pg_conn, monkeypatch):
    source_id, _ = uploaded
    repo = SourcesRepository(pg_conn)
    metadata = {"rechunk_pending": True, "manual_chunks": True, "vector_store": "faiss"}
    repo.update(source_id, OWNER, {"metadata": metadata})
    monkeypatch.setattr(worker, "_ocr_billed", _unexpected)
    monkeypatch.setattr(worker, "_reembed_for_current_model", _unexpected)
    with pytest.raises(RuntimeError, match="incomplete"):
        worker.reingest_source_worker(task_self, source_id, OWNER)
    assert repo.get(source_id, OWNER)["metadata"] == metadata


def test_missing_original_refuses_recovery_before_billing_or_writing(uploaded, task_self, pg_conn, monkeypatch):
    source_id, storage = uploaded
    storage.delete_file("files/Paris.txt")
    monkeypatch.setattr(worker, "_reembed_for_current_model", _unexpected)
    monkeypatch.setattr(worker, "embed_and_store_documents", _unexpected)
    monkeypatch.setattr(worker, "_ocr_billed", _unexpected)
    with pytest.raises(RuntimeError, match="incomplete"):
        worker.reingest_source_worker(task_self, source_id, OWNER, store_rebuild=TOKEN)
    assert SourcesRepository(pg_conn).get(source_id, OWNER)["metadata"]["vector_store"] == "qdrant"
    assert not storage.file_exists(f"indexes/{source_id}/index.faiss")


@pytest.mark.parametrize("record_location", ["doc", "reader"])
def test_partial_upload_parse_record_stops_recovery_before_writing(
    uploaded: tuple, task_self: Any, pg_conn: Any, monkeypatch: pytest.MonkeyPatch, record_location: str,
) -> None:
    """Some readable text must not mask a partial file, even with no OCR diagnostics left."""
    source_id, storage = uploaded
    load = SimpleDirectoryReader.load_data

    def partial(reader: SimpleDirectoryReader, **kwargs: Any) -> list:
        """Simulate a reader that kept only the file-level partial flag."""
        docs = load(reader, **kwargs)
        if record_location == "doc":
            docs[0].parse = {"partial": True}
        else:
            reader.parse_records[docs[0].extra_info["source"]] = {"partial": True}
        return docs

    monkeypatch.setattr(SimpleDirectoryReader, "load_data", partial)
    monkeypatch.setattr(worker, "embed_and_store_documents", _unexpected)
    with pytest.raises(RuntimeError, match="incomplete"):
        worker.reingest_source_worker(task_self, source_id, OWNER, store_rebuild=TOKEN)
    assert SourcesRepository(pg_conn).get(source_id, OWNER)["metadata"]["vector_store"] == "qdrant"
    assert not storage.file_exists(f"indexes/{source_id}/index.faiss")


@pytest.mark.parametrize("all_unreadable", [False, True])
def test_recovery_names_the_original_upload_when_ocr_is_incomplete(
    uploaded: tuple, task_self: Any, pg_conn: Any, published: list, monkeypatch: pytest.MonkeyPatch,
    all_unreadable: bool,
) -> None:
    """The reingest worker owns the failed event for a recovery of stored files."""
    source_id, _ = uploaded
    repo = SourcesRepository(pg_conn)
    tree = repo.get(source_id, OWNER)["directory_structure"]
    tree["Paris.txt"]["original_path"] = "Reports/Paris.txt"
    repo.update(source_id, OWNER, {"directory_structure": tree, "file_name_map": {"Paris.txt": "Paris.txt"}})

    def read(reader: SimpleDirectoryReader, file: Path, **kwargs: Any) -> tuple[str, dict]:
        """Keep the digital text of a document that needs another pack."""
        if all_unreadable:
            raise OcrLanguageError({"unavailable": ["deu"]}, file.name)
        warning = {"ocr_language_warning": {"unavailable": ["deu"]}} if file.name == "Paris.txt" else {}
        return file.read_text(), warning

    monkeypatch.setattr(SimpleDirectoryReader, "_read_file", read)
    monkeypatch.setattr(worker, "embed_and_store_documents", _unexpected)
    with pytest.raises(OcrLanguageError, match="deu"):
        worker.reingest_source_worker(task_self, source_id, OWNER, store_rebuild=TOKEN)
    kind, event = published[-1]
    assert kind == "source.ingest.failed" and event["reason"] == "ocr_language_packs"
    warning = event["ocr_language_warning"]
    assert warning["unavailable"] == ["deu"]
    expected = {"Reports/Paris.txt", "Database.txt", "Celery.txt"} if all_unreadable else {"Reports/Paris.txt"}
    assert set(warning["files"]) == expected
    assert "Reports/Paris.txt" in event["error"]
    if not all_unreadable:
        assert "No text" not in event["error"]


def _manage_files(pg_conn: Any, source_id: str, **form: str) -> Any:
    """Change the source's files through the endpoint, as its editor."""
    from flask import Flask, request

    from docsgpt.api.user.sources.upload import ManageSourceFiles
    from tests.api.user.sources.test_upload import _patch_db

    with _patch_db(pg_conn), Flask(__name__).test_request_context(
        "/api/manage_source_files", method="POST", data={"source_id": source_id, **form},
    ):
        request.decoded_token = {"sub": OWNER}
        return ManageSourceFiles().post()


def _store_file(pg_conn: Any, storage: Any, source_id: str, path: str, data: bytes) -> None:
    """Add a file an earlier ingest stored and listed but could not read (no hash)."""
    import io

    storage.save_file(io.BytesIO(data), f"files/{path}")
    repo = SourcesRepository(pg_conn)
    tree = dict(repo.get(source_id, OWNER)["directory_structure"])
    node = tree
    *folders, name = path.split("/")
    for folder in folders:
        node = node.setdefault(folder, {})
    node[name] = {"type": "application/octet-stream", "size_bytes": len(data)}
    repo.update(source_id, OWNER, {"directory_structure": tree, "file_name_map": {path: f"Original {name}"}})


def _png() -> bytes:
    """A blank picture: nothing can be read from it without OCR."""
    import io

    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (40, 40), "white").save(out, "PNG")
    return out.getvalue()


@pytest.mark.parametrize("path, data, form", [
    ("budget.xlsx", b"not a workbook", {"operation": "remove", "file_paths": '["budget.xlsx"]'}),
    ("scan.png", None, {"operation": "remove", "file_paths": '["scan.png"]'}),
    ("old/2024/budget.xlsx", b"not a workbook", {"operation": "remove_directory", "directory_path": "old/"}),
])
def test_removing_an_unreadable_file_lets_a_paused_source_finish_its_rebuild(
    uploaded, task_self, pg_conn, monkeypatch, path, data, form,
):
    """The editor's removal touches the stored files and their list only; the confirmed rebuild then completes."""
    from docsgpt.api.user import tasks
    from docsgpt.vectorstore.faiss import FaissStore

    source_id, storage = uploaded
    _store_file(pg_conn, storage, source_id, path, data or _png())
    repo = SourcesRepository(pg_conn)
    repo.update(source_id, OWNER, {"config": {"parsing": {"ocr": "off"}}})
    for _ in range(2):
        with pytest.raises(RuntimeError, match=f"incomplete.*Original {path.split('/')[-1]}"):
            worker.reingest_source_worker(task_self, source_id, OWNER, store_rebuild=TOKEN)
    before = repo.get(source_id, OWNER)
    assert before["metadata"]["vector_store"] == "qdrant"

    with monkeypatch.context() as removing:
        removing.setattr("docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", _unexpected)
        removing.setattr(tasks.reingest_source_task, "apply_async", _unexpected)
        response = _manage_files(pg_conn, source_id, **form)
    assert response.status_code == 200, response.json
    assert response.json["removed_files"] == [path]
    assert response.json["vector_store_mismatch"] == {"indexed": "qdrant", "configured": "faiss"}
    assert "reingest_task_id" not in response.json
    assert not storage.file_exists(f"files/{path.split('/')[0]}")
    row = repo.get(source_id, OWNER)
    assert sorted(row["directory_structure"]) == ["Celery.txt", "Database.txt", "Paris.txt"]
    assert row["file_name_map"] == {}
    assert row["metadata"] == {**before["metadata"], "reingest_pending": [path]}

    result = worker.reingest_source_worker(task_self, source_id, OWNER, store_rebuild=TOKEN)
    assert result["status"] == "completed" and result["chunks_added"] == 3
    metadata = repo.get(source_id, OWNER)["metadata"]
    assert metadata["vector_store"] == "faiss" and "reingest_pending" not in metadata
    assert len(FaissStore(source_id, "key").get_chunks()) == 3


def test_a_listed_file_whose_original_is_gone_can_be_removed_while_paused(uploaded, task_self, pg_conn):
    source_id, storage = uploaded
    storage.delete_file("files/Paris.txt")
    with pytest.raises(RuntimeError, match="incomplete.*Paris.txt"):
        worker.reingest_source_worker(task_self, source_id, OWNER, store_rebuild=TOKEN)
    response = _manage_files(pg_conn, source_id, operation="remove", file_paths='["Paris.txt"]')
    assert response.json["removed_files"] == ["Paris.txt"]
    assert worker.reingest_source_worker(
        task_self, source_id, OWNER, store_rebuild=TOKEN,
    )["chunks_added"] == 2


def test_a_file_removed_while_paused_leaves_the_old_index_after_the_store_is_restored(
    uploaded, task_self, pg_conn, monkeypatch,
):
    """The old index still holds the removed file's chunks: the next reingest there deletes them."""
    from docsgpt.vectorstore.faiss import FaissStore

    source_id, _ = uploaded
    repo = SourcesRepository(pg_conn)
    worker.reingest_source_worker(task_self, source_id, OWNER, store_rebuild=TOKEN)
    monkeypatch.setattr(settings, "VECTOR_STORE", "pgvector")
    assert _manage_files(
        pg_conn, source_id, operation="remove", file_paths='["Paris.txt"]',
    ).status_code == 200
    assert len(FaissStore(source_id, "key").get_chunks()) == 3
    assert len(SourceDocumentsRepository(pg_conn).list_for_source(source_id)) == 3

    monkeypatch.setattr(settings, "VECTOR_STORE", "faiss")
    result = worker.reingest_source_worker(task_self, source_id, OWNER)
    assert result["removed_files"] == ["Paris.txt"]
    assert {chunk["text"].strip() for chunk in FaissStore(source_id, "key").get_chunks()} == {
        "Database handbook", "Celery handbook",
    }
    assert len(SourceDocumentsRepository(pg_conn).list_for_source(source_id)) == 2
    assert "reingest_pending" not in repo.get(source_id, OWNER)["metadata"]


def _change_store(world, monkeypatch, destination="mongodb"):
    """Leave a valid manifest from one backend in front of an empty destination."""
    row = world.row()
    repo = SourcesRepository(world.pg)
    source_id = str(row["id"])
    repo.set_metadata_key(source_id, "dave", "vector_store", "qdrant")
    repo.set_metadata_key(source_id, "dave", "store_rebuild", {**PENDING, "configured": destination})
    monkeypatch.setattr(settings, "VECTOR_STORE", destination)
    monkeypatch.setattr(worker, "upload_index", _UPLOAD)
    return source_id


def _rebuild_remote(world, task, tmp_path):
    return worker.remote_worker(
        task, "https://x", "crawl", "dave", "crawler", directory=str(tmp_path),
        operation_mode="sync", doc_id=str(world.row()["id"]), store_rebuild=TOKEN,
    )


def _rebuild_drive(world, task):
    return worker.ingest_connector(
        task, "drive", "dave", "google_drive", session_token="tok", folder_ids=["root"],
        operation_mode="sync", doc_id=world.source_id, sync_frequency="daily", store_rebuild=TOKEN,
    )


@pytest.mark.parametrize("fixture", ["staged", "staged_remote"])
def test_a_superseded_sync_cannot_promote_or_retire_the_previous_manifest(
    request, fixture, publish_to_api, task_self, tmp_path, monkeypatch,
):
    """Both connector and remote callbacks leave publication to the worker."""
    world = request.getfixturevalue(fixture)
    world.sync()
    source_id = _change_store(world, monkeypatch, destination="pgvector")
    previous = world.row()
    saved = {}

    def accept_then_edit(path, data):
        answer = _UPLOAD(path, data)
        assert answer == {"status": "ok"} and data["staged"] == "1"
        saved.update(_save_chunking(world.pg, source_id, 830, owner="dave"))
        return answer

    monkeypatch.setattr(worker, "upload_index", accept_then_edit)
    monkeypatch.setattr(worker, "promote_staged_index", _unexpected)
    with pytest.raises(RuntimeError, match="Vector store changed"):
        if fixture == "staged":
            _rebuild_drive(world, task_self)
        else:
            _rebuild_remote(world, task_self, tmp_path)
    row = world.row()
    assert row["metadata"]["store_rebuild"]["token"] == saved["store_rebuild"]
    assert row["metadata"]["vector_store"] == "qdrant"
    assert row["remote_files"] == previous["remote_files"] and row["remote_data"] == previous["remote_data"]
    assert world.table.texts(world.staging) == []


@pytest.mark.usefixtures("patch_worker_db")
class TestRemoteRecovery:
    def test_remote_pack_failure_uses_the_file_parse_record(
        self, remote: Any, task_self: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    ) -> None:
        """A loader can return partial text without a separate warning map."""
        remote.sync()
        _change_store(remote, monkeypatch)
        remote.loader.pages["scan.pdf"] = "partly readable"
        docs = remote.loader.load_data(None)
        docs[-1].parse = {"partial": True, "ocr": {"language_warning": {"unavailable": ["deu"]}}}
        monkeypatch.setattr(remote.loader, "load_data", lambda inputs: docs)
        monkeypatch.setattr(worker, "embed_and_store_documents", _unexpected)
        with pytest.raises(OcrLanguageError, match="scan.pdf"):
            _rebuild_remote(remote, task_self, tmp_path)
        kind, event = remote.events[-1]
        assert kind == "source.ingest.failed" and event["reason"] == "ocr_language_packs"
        assert event["ocr_language_warning"] == {"unavailable": ["deu"], "files": ["scan.pdf"]}
        assert "TESSERACT_LANGS" in event["error"]

    @pytest.mark.parametrize("metadata, record", [
        ({"ocr_refused": "budget", "ocr_pages_refused": 1}, None),
        ({"ocr_pages_refused": 1}, None),
        ({}, {"ocr": {"pages_refused": 1}}),
        ({}, {"partial": True}),
    ])
    def test_mixed_pdf_cannot_replace_a_complete_remote_index(
        self, remote: Any, task_self: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
        metadata: dict, record: dict | None,
    ) -> None:
        """Refused pages can leave usable text without a loader-level refusal."""
        remote.sync()
        _change_store(remote, monkeypatch)
        before = remote.row()
        remote.loader.pages["scan.pdf"] = "readable text layer"
        remote.loader.extra["scan.pdf"] = metadata
        docs = remote.loader.load_data(None)
        docs[-1].parse = record
        monkeypatch.setattr(remote.loader, "load_data", lambda inputs: docs)
        monkeypatch.setattr(worker, "embed_and_store_documents", _unexpected)
        monkeypatch.setattr(worker, "promote_staged_index", _unexpected)
        with pytest.raises(RuntimeError, match="incomplete"):
            _rebuild_remote(remote, task_self, tmp_path)
        assert remote.row()["metadata"]["vector_store"] == "qdrant"
        assert remote.row()["remote_files"] == before["remote_files"]

    def test_an_unchanged_remote_is_rebuilt_without_fetch_validators(
        self, remote, publish_to_api, task_self, tmp_path, monkeypatch,  # noqa: F811
    ):
        remote.sync()
        _change_store(remote, monkeypatch)
        remote.store.delete_index()
        monkeypatch.setattr(worker, "_conditional_sync", _unexpected)
        monkeypatch.setattr(worker, "_sync_remote_changes", _unexpected)
        monkeypatch.setattr(worker, "_carry_into_rebuild", _unexpected)
        _rebuild_remote(remote, task_self, tmp_path)
        assert remote.row()["metadata"]["vector_store"] == "mongodb"
        assert len(remote.store.get_chunks()) == 4
        assert remote.full_embeds == [4, 4]
        monkeypatch.setattr(settings, "VECTOR_STORE", "qdrant")
        assert remote.sync() == PAUSED

    @pytest.mark.parametrize("loss", ["empty", "partial", "failed", "ocr", "retained", "crawl_limit", "website_limit"])
    def test_a_remote_that_cannot_be_read_whole_keeps_its_last_publication(
        self, remote, publish_to_api, task_self, tmp_path, monkeypatch, loss,  # noqa: F811
    ):
        remote.sync()
        remote.sync()
        _change_store(remote, monkeypatch)
        before = remote.row()
        remote.loader.pages.pop("guide/p3.md")
        if loss == "empty":
            remote.loader.pages.clear()
        elif loss == "partial":
            remote.loader.listing_complete = False
        elif loss == "failed":
            remote.loader.fetch_failed = {"https://x/guide/p3.md": "403 Forbidden"}
        elif loss == "crawl_limit":
            remote.loader.limit_reached = True
        elif loss == "website_limit":
            remote.loader.report = {"limit_reached": True}
        elif loss == "ocr":
            remote.loader.ocr_refused = {"guide/p3.md": "quota"}
        else:
            # A retained object needs chunks in the previous store. A different
            # destination must not invent them from whatever it already holds.
            monkeypatch.setattr(worker, "_kept_on_rebuild", lambda *a, **kw: {"guide/p3.md": "too large"})
        monkeypatch.setattr(worker, "embed_and_store_documents", _unexpected)
        monkeypatch.setattr(worker, "_carry_into_rebuild", _unexpected)
        with pytest.raises(RuntimeError, match="incomplete"):
            _rebuild_remote(remote, task_self, tmp_path)
        assert remote.row()["metadata"]["vector_store"] == "qdrant"
        assert remote.row()["remote_files"] == before["remote_files"]
        assert remote.row()["directory_structure"] == before["directory_structure"]

    def test_interruption_keeps_the_previous_manifest_until_a_confirmed_retry(
        self, remote, publish_to_api, task_self, tmp_path, monkeypatch,  # noqa: F811
    ):
        remote.sync()
        before = remote.row()["remote_files"]
        _change_store(remote, monkeypatch)
        embed = worker.embed_and_store_documents
        monkeypatch.setattr(worker, "embed_and_store_documents", MagicMock(side_effect=RuntimeError("outage")))
        with pytest.raises(RuntimeError, match="outage"):
            _rebuild_remote(remote, task_self, tmp_path)
        assert remote.row()["metadata"]["vector_store"] == "qdrant"
        assert remote.row()["remote_files"] == before
        assert remote.sync() == PAUSED
        monkeypatch.setattr(worker, "embed_and_store_documents", embed)
        _rebuild_remote(remote, task_self, tmp_path)
        assert remote.row()["metadata"]["vector_store"] == "mongodb"
        assert len(remote.store.get_chunks()) == 4


class TestConnectorRecovery:
    def test_connector_recovery_names_all_files_affected_by_missing_packs(
        self, harness: Any, task_self: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    ) -> None:
        """A warning covers all affected files, even beside readable documents."""
        harness.sync()
        _change_store(harness, monkeypatch)
        packs = {"doc1.md": {"unavailable": ["deu"]}, "doc3.md": {"unverified": ["fra"]}}

        def metadata(file: Path) -> dict:
            """Report two separate problems with this worker's language packs."""
            issue = packs.get(Path(file).name)
            return {"ocr_language_warning": issue} if issue else {}

        monkeypatch.setattr(harness.parser, "get_file_metadata", metadata)
        monkeypatch.setattr(worker, "embed_and_store_documents", _unexpected)
        with pytest.raises(OcrLanguageError, match="deu"):
            _rebuild_drive(harness, task_self)
        kind, event = harness.events[-1]
        assert kind == "source.ingest.failed" and event["reason"] == "ocr_language_packs"
        assert event["ocr_language_warning"] == {
            "unavailable": ["deu"], "unverified": ["fra"], "files": ["Docs/doc1.md", "Docs/doc3.md"],
        }

    def test_mixed_file_with_only_a_refused_page_count_blocks_recovery(
        self, harness: Any, task_self: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    ) -> None:
        """Read the refusal before chunking drops file metadata."""
        harness.sync()
        _change_store(harness, monkeypatch)
        before = harness.row()["remote_files"]
        monkeypatch.setattr(harness.parser, "get_file_metadata", lambda file: {"ocr_pages_refused": 1})
        monkeypatch.setattr(worker, "embed_and_store_documents", _unexpected)
        with pytest.raises(RuntimeError, match="incomplete"):
            _rebuild_drive(harness, task_self)
        assert harness.row()["metadata"]["vector_store"] == "qdrant"
        assert harness.row()["remote_files"] == before

    def test_an_unchanged_selection_downloads_all_files(
        self, harness, publish_to_api, task_self, monkeypatch,  # noqa: F811
    ):
        harness.sync()
        harness.reset()
        harness.store.delete_index()
        _change_store(harness, monkeypatch)
        monkeypatch.setattr(worker, "_sync_connector_changes", _unexpected)
        monkeypatch.setattr(worker, "_carry_into_rebuild", _unexpected)
        assert _rebuild_drive(harness, task_self)["status"] == "complete"
        assert harness.loader.full_downloads == 1
        assert len(harness.store.by_source()) == 5
        assert harness.row()["metadata"]["vector_store"] == "mongodb"
        assert "store_rebuild" not in harness.row()["metadata"]

    @pytest.mark.parametrize("loss", ["empty", "partial", "failed", "parse"])
    def test_an_incomplete_connector_cannot_replace_the_previous_index(
        self, harness, publish_to_api, task_self, monkeypatch, loss,  # noqa: F811
    ):
        harness.sync()
        _change_store(harness, monkeypatch)
        before = harness.row()["remote_files"]
        if loss == "empty":
            harness.loader.files.clear()
        elif loss == "partial":
            harness.loader.hidden = {"id1"}
        elif loss == "parse":
            harness.loader.files["id2"]["path"] = ".hidden.md"
        else:
            harness.loader.download_failures["id1"] = "temporary"
        monkeypatch.setattr(worker, "embed_and_store_documents", _unexpected)
        with pytest.raises(RuntimeError, match="incomplete"):
            _rebuild_drive(harness, task_self)
        assert harness.row()["metadata"]["vector_store"] == "qdrant"
        assert harness.row()["remote_files"] == before

    def test_a_failed_swap_preserves_the_old_marker_and_manifest_until_the_retry(
        self, staged, publish_to_api, task_self, monkeypatch,  # noqa: F811
    ):
        staged.sync()
        _change_store(staged, monkeypatch, destination="pgvector")
        previous = staged.row()
        promote = worker.promote_staged_index
        monkeypatch.setattr(worker, "promote_staged_index", MagicMock(side_effect=RuntimeError("failed swap")))
        with pytest.raises(RuntimeError, match="failed swap"):
            _rebuild_drive(staged, task_self)
        assert staged.row()["metadata"]["vector_store"] == "qdrant"
        assert staged.row()["remote_files"] == previous["remote_files"]
        assert staged.row()["remote_data"] == previous["remote_data"]
        monkeypatch.setattr(worker, "promote_staged_index", promote)
        _rebuild_drive(staged, task_self)
        assert staged.row()["metadata"]["vector_store"] == "pgvector"
        assert "store_rebuild" not in staged.row()["metadata"]
        assert len(staged.table.texts(staged.source_id)) == 5

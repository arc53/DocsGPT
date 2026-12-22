"""A source follows its last published index, including an upgrade with existing unmarked rows."""

from contextlib import nullcontext
from unittest.mock import MagicMock

import pytest

from docsgpt import worker
from docsgpt.core.settings import settings
from docsgpt.storage.db.repositories.app_metadata import AppMetadataRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.source_record import record_fields
from tests.api.test_internal_routes import _AUTH, _TEST_KEY, _make_app, _patch_db

OWNER = "alice"


def test_every_boot_keeps_the_first_store_even_after_a_switch(pg_conn, monkeypatch):
    from docsgpt.storage.db import source_store

    monkeypatch.setattr(source_store, "db_session", lambda: nullcontext(pg_conn))
    monkeypatch.setattr(source_store, "_baseline", None)
    monkeypatch.setattr(settings, "VECTOR_STORE", "qdrant")
    source_store.record_baseline()
    row = SourcesRepository(pg_conn).create("Legacy", user_id=OWNER, type="local")
    assert "vector_store_mismatch" not in record_fields(row)
    monkeypatch.setattr(settings, "VECTOR_STORE", "faiss")
    source_store.record_baseline()
    assert AppMetadataRepository(pg_conn).get("vector_store_baseline") == "qdrant"
    assert record_fields(row)["vector_store_mismatch"] == {"indexed": "qdrant", "configured": "faiss"}
    assert "vector_store_mismatch" not in record_fields({**row, "config": {"kind": "wiki"}})
    marked = {**row, "metadata": {"vector_store": "faiss"}}
    assert "vector_store_mismatch" not in record_fields(marked)
    monkeypatch.setattr(settings, "VECTOR_STORE", "qdrant")
    source_store.record_baseline()
    assert "vector_store_mismatch" not in record_fields(row)
    assert record_fields(marked)["vector_store_mismatch"] == {"indexed": "faiss", "configured": "qdrant"}


@pytest.fixture
def callback(pg_conn, monkeypatch):
    """The real callback while the API and worker deliberately run different settings."""
    monkeypatch.setattr(settings, "INTERNAL_KEY", _TEST_KEY)
    monkeypatch.setattr(settings, "VECTOR_STORE", "faiss")
    with _patch_db(pg_conn), _make_app().test_client() as client:
        def post(source_id, **options):
            return client.post("/api/upload_index", headers=_AUTH, data={
                "user": OWNER, "name": "Docs", "tokens": "10", "id": source_id, "type": "local", **options,
            })

        yield post


def test_non_staged_publication_records_worker_backend_even_on_mixed_deploy(pg_conn, callback):
    result = callback("legacy-source", vector_store="pgvector")
    assert result.json == {"status": "ok"}
    row = SourcesRepository(pg_conn).get_by_legacy_id("legacy-source", OWNER)
    assert row["metadata"]["vector_store"] == "pgvector"
    assert record_fields(row)["vector_store_mismatch"] == {"indexed": "pgvector", "configured": "faiss"}


def test_failed_upload_and_staged_callback_keep_last_good_marker(pg_conn, callback, patch_worker_db, monkeypatch):
    repo = SourcesRepository(pg_conn)
    meta = {"vector_store": "pgvector", "other": 42}
    source_id = str(repo.create("Docs", user_id=OWNER, metadata=meta)["id"])
    assert callback(source_id, vector_store="faiss", operation="sync").json["status"] != "ok"
    assert repo.get(source_id, OWNER)["metadata"] == meta
    assert callback(source_id, operation="sync", vector_store="qdrant", staged="1").json == {"status": "ok"}
    assert repo.get(source_id, OWNER)["metadata"] == meta
    monkeypatch.setattr(settings, "VECTOR_STORE", "qdrant")
    assert worker._publish_swapped_index(source_id, {"tokens": 42, "directory_structure": "{}"})
    assert repo.get(source_id, OWNER)["metadata"] == {**meta, "vector_store": "qdrant"}


def test_pending_or_unchanged_sync_state_does_not_publish(pg_conn, patch_worker_db, monkeypatch):
    repo = SourcesRepository(pg_conn)
    source_id = str(repo.create("Docs", user_id=OWNER, metadata={"other": 42})["id"])
    monkeypatch.setattr(settings, "VECTOR_STORE", "qdrant")
    assert worker._save_source_sync_state(source_id, remote_files={"pending": True}, fingerprint=None)
    assert repo.get(source_id, OWNER)["metadata"] == {"other": 42}
    assert worker._save_source_sync_state(source_id, fields={"tokens": 123}, published=True)
    assert repo.get(source_id, OWNER)["metadata"] == {"other": 42, "vector_store": "qdrant"}


def test_callback_names_the_worker_store_and_rejects_unsaved_indexes(monkeypatch):
    monkeypatch.setattr(settings, "VECTOR_STORE", "qdrant")
    post = MagicMock()
    post.return_value.json.return_value = {"status": "no file"}
    monkeypatch.setattr(worker.requests, "post", post)
    with pytest.raises(RuntimeError, match="no file"):
        worker.upload_index("unused", {"id": "test"})
    assert post.call_args.kwargs["data"]["vector_store"] == "qdrant"

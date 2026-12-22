"""Only a chunk-setting save followed by its confirmation can rebuild a mismatched source."""

from contextlib import nullcontext
from unittest.mock import MagicMock

import pytest
from flask import Flask, request

from docsgpt.api.connector.routes import ConnectorSync
from docsgpt.api.user.sources import chunks, routes, upload
from docsgpt.core.settings import settings
from docsgpt.storage.db.repositories.sources import SourcesRepository
from tests.api.user.sources.test_routes import _connection, _patch_db, _reingest, _seed_source

OWNER = "operator"
CHANGE = {"indexed": "qdrant", "configured": "faiss"}


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(settings, "VECTOR_STORE", "faiss")
    return Flask(__name__)


def _save(app, pg_conn, source_id, body):
    with _patch_db(pg_conn), app.test_request_context("/api/sources/config", method="PATCH", json=body):
        request.decoded_token = {"sub": OWNER}
        response = routes.SourceConfigResource().patch(source_id)
    assert response.status_code == 200, response.json
    return response.json


def _changed(pg_conn, **options):
    return _seed_source(pg_conn, OWNER, metadata={"vector_store": "qdrant"}, **options)


def _paused(response):
    assert response.status_code == 409
    assert response.json["code"] == "vector_store_mismatch"
    assert response.json["vector_store_mismatch"] == CHANGE


@pytest.mark.parametrize("kind", ["local", "crawler", "connector:file"])
def test_a_save_without_confirmation_never_grants_an_ordinary_reingest(app, pg_conn, kind, monkeypatch):
    row = _changed(
        pg_conn, type=kind, file_path="inputs/source" if kind == "local" else None,
        remote_data={"provider": "google_drive"} if kind == "connector:file" else {"url": "https://example.com"},
    )
    source_id = str(row["id"])
    if kind == "connector:file":
        _connection(pg_conn, OWNER, source=row)
    patch = {"connection": MagicMock(return_value={"id": "ok"})}
    _paused(_reingest(app, pg_conn, OWNER, source_id, **patch)[0])
    save = _save(app, pg_conn, source_id, {"retrieval": {"chunks": 8}})
    assert "store_rebuild" not in save
    save = _save(app, pg_conn, source_id, {"chunking": {"max_tokens": 810}})
    assert save["requires_reingest"] and save["vector_store_mismatch"] == CHANGE
    token = save["store_rebuild"]
    _paused(_reingest(app, pg_conn, OWNER, source_id, **patch)[0])
    _paused(_reingest(app, pg_conn, OWNER, source_id, body={"store_rebuild": "other"}, **patch)[0])
    save = _save(app, pg_conn, source_id, {"chunking": {"max_tokens": 820}})
    _paused(_reingest(app, pg_conn, OWNER, source_id, body={"store_rebuild": token}, **patch)[0])
    token = save["store_rebuild"]
    result, mocks = _reingest(app, pg_conn, OWNER, source_id, body={"store_rebuild": token}, **patch)
    assert result.status_code == 200, result.json
    name = {"local": "reingest", "crawler": "sync", "connector:file": "connector"}[kind]
    assert mocks[name].call_args.kwargs["store_rebuild"] == {"token": token, "remove_manual": False}
    monkeypatch.setattr(settings, "VECTOR_STORE", "milvus")
    assert _reingest(app, pg_conn, OWNER, source_id, body={"store_rebuild": token}, **patch)[0].status_code == 409
    monkeypatch.setattr(settings, "VECTOR_STORE", "qdrant")
    assert _reingest(app, pg_conn, OWNER, source_id, body={"store_rebuild": token}, **patch)[0].status_code == 409
    assert _reingest(app, pg_conn, OWNER, source_id, **patch)[0].status_code == 200


@pytest.mark.parametrize("mark", [True, [{"source": "notes.txt"}]])
def test_manual_chunks_need_explicit_consent_and_survive_until_publication(app, pg_conn, monkeypatch, mark):
    source_id = str(_changed(pg_conn, type="local", file_path="files")["id"])
    repo = SourcesRepository(pg_conn)
    repo.set_metadata_key(source_id, OWNER, "manual_chunks", mark)
    remove = MagicMock()
    monkeypatch.setattr(routes, "remove_manual_chunks", remove)
    save = _save(app, pg_conn, source_id, {"chunking": {"max_tokens": 810}})
    assert save["has_manual_chunks"] is True
    body = {"store_rebuild": save["store_rebuild"]}
    _paused(_reingest(app, pg_conn, OWNER, source_id, body=body)[0])
    result, mocks = _reingest(app, pg_conn, OWNER, source_id, body={**body, "remove_manual": True})
    assert result.status_code == 200, result.json
    assert mocks["reingest"].call_args.kwargs["store_rebuild"]["remove_manual"] is True
    remove.assert_not_called()
    assert repo.get(source_id, OWNER)["metadata"]["manual_chunks"] == mark


@pytest.mark.parametrize("kind", ["crawler", "connector:file"])
def test_direct_sync_checks_the_store_before_resolving_credentials_or_queueing(app, pg_conn, kind, monkeypatch):
    row = _changed(pg_conn, type=kind, remote_data={"provider": "google_drive", "url": "https://example.com"})
    monkeypatch.setattr("docsgpt.api.connector.routes.db_readonly", lambda: nullcontext(pg_conn))
    check = MagicMock(return_value=None)
    monkeypatch.setattr(routes, "team_connection_sync_refusal", check)
    monkeypatch.setattr(routes.sync_source, "delay", MagicMock())
    with _patch_db(pg_conn), app.test_request_context("/sync", method="POST", json={"source_id": str(row["id"])}):
        request.decoded_token = {"sub": OWNER}
        resource = ConnectorSync() if kind == "connector:file" else routes.SyncSource()
        _paused(resource.post())
    check.assert_not_called()
    routes.sync_source.delay.assert_not_called()


@pytest.mark.parametrize("operation", ["add", "remove", "remove_directory", "sync", "sync_manifest"])
def test_file_mutations_and_manifest_shortcuts_are_refused_before_storage(app, pg_conn, monkeypatch, operation):
    row = _changed(pg_conn, type="local", file_path="files")
    monkeypatch.setattr(upload, "db_readonly", lambda: nullcontext(pg_conn))
    monkeypatch.setattr(upload.StorageCreator, "get_storage", MagicMock())
    with app.test_request_context("/files", method="POST", data={"source_id": str(row["id"]), "operation": operation}):
        request.decoded_token = {"sub": OWNER}
        _paused(upload.ManageSourceFiles().post())
    upload.StorageCreator.get_storage.assert_not_called()


def test_chunk_deletion_cannot_mutate_another_stores_index(app, pg_conn, monkeypatch):
    row = _changed(pg_conn, type="local", file_path="files")
    monkeypatch.setattr(chunks, "db_readonly", lambda: nullcontext(pg_conn))
    monkeypatch.setattr(chunks, "get_vector_store", MagicMock())
    with app.test_request_context(f"/chunks?id={row['id']}&chunk_id=1", method="DELETE"):
        request.decoded_token = {"sub": OWNER}
        _paused(chunks.DeleteChunk().delete())
    chunks.get_vector_store.assert_not_called()

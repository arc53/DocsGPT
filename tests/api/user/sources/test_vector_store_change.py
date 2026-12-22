"""Only a chunk-setting save followed by its confirmation can rebuild a mismatched source."""

from contextlib import nullcontext
from unittest.mock import MagicMock

import pytest
from flask import Flask, request

from docsgpt.api.connector.routes import ConnectorSync
from docsgpt.api.user.sources import chunks, routes, upload
from docsgpt.core.settings import settings
from docsgpt.storage.db import source_store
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


def _manage(app, pg_conn, row, user=OWNER, **form):
    from tests.api.user.sources.test_upload import _patch_db as _patch_upload_db

    with _patch_upload_db(pg_conn), app.test_request_context(
        "/files", method="POST", data={"source_id": str(row["id"]), **form},
    ):
        request.decoded_token = {"sub": user}
        return upload.ManageSourceFiles().post()


@pytest.mark.parametrize("operation, file_path", [
    ("add", "files"), ("sync", "files"), ("sync_manifest", "files"),
    # A website or connector source keeps no files to remove.
    ("remove", None), ("remove_directory", None),
])
def test_file_mutations_and_manifest_shortcuts_are_refused_before_storage(
    app, pg_conn, monkeypatch, operation, file_path,
):
    row = _changed(pg_conn, type="local", file_path=file_path)
    monkeypatch.setattr(upload.StorageCreator, "get_storage", MagicMock())
    _paused(_manage(app, pg_conn, row, operation=operation))
    upload.StorageCreator.get_storage.assert_not_called()


@pytest.fixture
def files(pg_conn, monkeypatch, tmp_path):
    """A paused upload of three files, two of them in a folder."""
    import io

    from docsgpt.storage.local import LocalStorage

    storage = LocalStorage(base_dir=str(tmp_path))
    for path in ("a.txt", "docs/b.txt", "docs/c.txt"):
        storage.save_file(io.BytesIO(b"text"), f"files/{path}")
    monkeypatch.setattr(upload.StorageCreator, "get_storage", lambda: storage)
    entry = {"type": "text/plain", "size_bytes": 4, "sha256": "x"}
    row = _changed(pg_conn, type="local", file_path="files", directory_structure={
        "a.txt": entry, "docs": {"b.txt": entry, "c.txt": entry},
    })
    return row, storage


def _state(pg_conn, row, storage):
    current = SourcesRepository(pg_conn).get(str(row["id"]), OWNER)
    return current["directory_structure"], current["metadata"], sorted(storage.list_files("files"))


@pytest.mark.parametrize("form, status", [
    ({"operation": "remove"}, 400),
    ({"operation": "remove", "file_paths": "{broken"}, 400),
    ({"operation": "remove", "file_paths": '"a.txt"'}, 400),
    ({"operation": "remove", "file_paths": '["../other/a.txt"]'}, 400),
    ({"operation": "remove", "file_paths": '["/a.txt"]'}, 400),
    ({"operation": "remove", "file_paths": '["."]'}, 400),
    ({"operation": "remove_directory"}, 400),
    ({"operation": "remove_directory", "directory_path": "./"}, 400),
    ({"operation": "remove_directory", "directory_path": "missing"}, 404),
    # A folder is not a file, nor the reverse.
    ({"operation": "remove", "file_paths": '["docs"]'}, 200),
    ({"operation": "remove_directory", "directory_path": "a.txt"}, 404),
    # Nothing would be left to rebuild from.
    ({"operation": "remove", "file_paths": '["a.txt", "docs/b.txt", "docs/c.txt"]'}, 409),
])
def test_a_paused_removal_that_cannot_apply_changes_nothing(app, pg_conn, files, form, status):
    row, storage = files
    before = _state(pg_conn, row, storage)
    response = _manage(app, pg_conn, row, **form)
    assert response.status_code == status, response.json
    assert _state(pg_conn, row, storage) == before
    if status == 409:
        assert response.json["code"] == "last_files"


@pytest.mark.parametrize("form", [
    {"operation": "remove", "file_paths": '["a.txt"]'},
    {"operation": "remove_directory", "directory_path": "docs"},
])
def test_a_removal_is_refused_while_the_store_cannot_be_checked(app, pg_conn, files, monkeypatch, form):
    """An unchecked store may be the same store: removing files without their chunks would leave them searchable."""
    row, storage = files
    SourcesRepository(pg_conn).update(str(row["id"]), OWNER, {"metadata": {}})
    monkeypatch.setattr(source_store, "_baseline", "unknown")
    before = _state(pg_conn, row, storage)
    response = _manage(app, pg_conn, row, **form)
    assert response.status_code == 409, response.json
    assert response.json["code"] == "vector_store_unchecked"
    assert _state(pg_conn, row, storage) == before


def test_paused_removals_keep_every_pending_path_and_read_legacy_text(app, pg_conn, files):
    """A second removal adds to the first one's paths, also on a row whose JSON was saved as text."""
    import json

    from sqlalchemy import text

    row, storage = files
    metadata = {"vector_store": "qdrant", "reingest_pending": ["z.txt"], "other": 1}
    pg_conn.execute(
        text(
            "UPDATE sources SET metadata = to_jsonb(CAST(:meta AS text)), "
            "directory_structure = to_jsonb(CAST(:tree AS text)) WHERE id = CAST(:id AS uuid)"
        ),
        {"id": str(row["id"]), "meta": json.dumps(metadata), "tree": json.dumps(row["directory_structure"])},
    )
    assert _manage(app, pg_conn, row, operation="remove", file_paths='["docs/b.txt"]').status_code == 200
    assert _manage(app, pg_conn, row, operation="remove_directory", directory_path="docs").status_code == 200
    tree, metadata, stored = _state(pg_conn, row, storage)
    assert list(tree) == ["a.txt"] and stored == ["files/a.txt"]
    assert metadata == {
        "vector_store": "qdrant", "reingest_pending": ["docs/b.txt", "docs/c.txt", "z.txt"], "other": 1,
    }


def test_a_file_list_that_is_gone_or_unreadable_does_not_stop_the_note(pg_conn):
    """A source deleted at the last moment is left alone; broken legacy text reads as an empty list."""
    import uuid

    from sqlalchemy import text

    from tests.api.user.sources.test_upload import _patch_db as _patch_upload_db

    source_id = str(_changed(pg_conn, type="local", file_path="files")["id"])
    pg_conn.execute(
        text("UPDATE sources SET file_name_map = to_jsonb('{broken'::text) WHERE id = CAST(:id AS uuid)"),
        {"id": source_id},
    )
    with _patch_upload_db(pg_conn):
        upload._forget_removed_files(str(uuid.uuid4()), OWNER, {"a.txt"})
        upload._forget_removed_files(source_id, OWNER, {"a.txt"})
    row = SourcesRepository(pg_conn).get(source_id, OWNER)
    assert row["file_name_map"] == {} and row["metadata"]["reingest_pending"] == ["a.txt"]


def test_a_paused_removal_needs_the_edit_role(app, pg_conn, files):
    row, storage = files
    before = _state(pg_conn, row, storage)
    form = {"operation": "remove", "file_paths": '["a.txt"]'}
    assert _manage(app, pg_conn, row, user="stranger", **form).status_code == 404
    assert _state(pg_conn, row, storage) == before


@pytest.mark.parametrize("case, status", [
    ("index_busy", 409), ("files_busy", 409), ("rebuilt", 409), ("deleted", 404), ("storage_fails", 500),
])
def test_a_paused_removal_yields_to_other_changes(app, pg_conn, files, monkeypatch, case, status):
    """A rebuild that is running, or finished meanwhile, must not have files taken from under it."""
    from contextlib import contextmanager

    from docsgpt.vectorstore.index_lock import SourceBusy

    row, storage = files
    before = _state(pg_conn, row, storage)
    repo = SourcesRepository(pg_conn)

    @contextmanager
    def lock(source_id):
        if case == "index_busy":
            raise SourceBusy(source_id)
        if case == "rebuilt":
            repo.set_metadata_key(source_id, OWNER, "vector_store", "faiss")
        if case == "deleted":
            repo.delete(source_id, OWNER)
        yield

    @contextmanager
    def files_lock(source_id):
        raise upload.SourceFilesBusy(source_id)
        yield

    monkeypatch.setattr(upload, "edit_lock", lock)
    if case == "files_busy":
        monkeypatch.setattr(upload, "_source_files_lock", files_lock)
    if case == "storage_fails":
        monkeypatch.setattr(storage, "delete_file", lambda path: False)
    response = _manage(app, pg_conn, row, operation="remove", file_paths='["a.txt"]')
    assert response.status_code == status, response.json
    if case == "deleted":
        assert "files/a.txt" in storage.list_files("files")
    else:
        assert _state(pg_conn, row, storage)[::2] == before[::2]


def test_chunk_deletion_cannot_mutate_another_stores_index(app, pg_conn, monkeypatch):
    row = _changed(pg_conn, type="local", file_path="files")
    monkeypatch.setattr(chunks, "db_readonly", lambda: nullcontext(pg_conn))
    monkeypatch.setattr(chunks, "get_vector_store", MagicMock())
    with app.test_request_context(f"/chunks?id={row['id']}&chunk_id=1", method="DELETE"):
        request.decoded_token = {"sub": OWNER}
        _paused(chunks.DeleteChunk().delete())
    chunks.get_vector_store.assert_not_called()


@pytest.mark.parametrize("kind", ["local", "crawler"])
def test_no_store_rebuild_is_offered_or_accepted_while_the_store_is_unknown(app, pg_conn, monkeypatch, kind):
    monkeypatch.setattr(source_store, "_baseline", "unknown")
    pending = {"indexed": "unknown", "configured": "faiss", "token": "issued-earlier"}
    row = _seed_source(
        pg_conn, OWNER, type=kind, file_path="files" if kind == "local" else None,
        remote_data={"url": "https://example.com"}, metadata={"store_rebuild": pending},
    )
    source_id = str(row["id"])

    def unchecked(response):
        assert response.status_code == 409
        assert response.json["code"] == "vector_store_unchecked"
        assert "Couldn't check which vector store" in response.json["message"]
        assert response.json["vector_store_mismatch"] == {"indexed": "unknown", "configured": "faiss"}

    def patch_config(body):
        with _patch_db(pg_conn), app.test_request_context("/api/sources/config", method="PATCH", json=body):
            request.decoded_token = {"sub": OWNER}
            return routes.SourceConfigResource().patch(source_id)

    before = SourcesRepository(pg_conn).get(source_id, OWNER)
    unchecked(patch_config({"chunking": {"max_tokens": 810}}))
    after = SourcesRepository(pg_conn).get(source_id, OWNER)
    assert (after["config"], after["metadata"]) == (before["config"], before["metadata"])
    for body in ({}, {"store_rebuild": "issued-earlier", "remove_manual": True}):
        response, mocks = _reingest(app, pg_conn, OWNER, source_id, body=body)
        unchecked(response)
        assert not mocks["reingest"].called and not mocks["sync"].called
    # Settings that need no rebuild still save, and once the store is known so does the rest.
    assert patch_config({"retrieval": {"chunks": 8}}).status_code == 200
    monkeypatch.setattr(source_store, "_baseline", "qdrant")
    save = _save(app, pg_conn, source_id, {"chunking": {"max_tokens": 810}})
    assert save["store_rebuild"] and save["vector_store_mismatch"] == CHANGE

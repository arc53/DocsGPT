"""The explicit removal action against a real S3 ingest, source row, catalog and sync."""

# Borrow the document tracer's in-memory index and fake S3 client by fixture name.
# ruff: noqa: F811

from __future__ import annotations

import uuid
from contextlib import nullcontext
from unittest.mock import MagicMock

import pytest
from flask import Flask, request

from docsgpt.core.settings import settings
from docsgpt.parser import incremental
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.vectorstore.index_lock import SourceBusy
from tests.api.user.sources.test_routes import _patch_db
from tests.worker.test_document_tracer import (  # noqa: F401
    NOTES,
    NOTES_EDITED,
    OWNER,
    S3_DATA,
    SOURCE_ID,
    bucket,
    remote_world,
)
from tests.worker.test_s3_conditional_sync import _keys
from tests.worker.test_s3_retention import LARGE, NEW, OLD, OLD_KEY, OTHER, _manifest, _seed, _status

pytestmark = pytest.mark.unit


@pytest.fixture
def source(remote_world, bucket, monkeypatch):
    """A bucket with a retained copy, a new excluded key and one current document."""
    bucket.objects[OTHER] = NOTES_EDITED
    _seed(remote_world, bucket, monkeypatch)
    bucket.objects[NEW] = LARGE
    remote_world.sync("s3", S3_DATA)
    return remote_world


@pytest.fixture
def api(source, monkeypatch):
    """Issue a request against the same test transaction and vector store as the worker."""
    from docsgpt.api.user.sources import s3

    app = Flask(__name__)
    monkeypatch.setattr(s3, "db_readonly", lambda: nullcontext(source.pg))
    monkeypatch.setattr(s3, "db_session", lambda: nullcontext(source.pg))
    monkeypatch.setattr(s3, "edit_lock", lambda source_id: nullcontext())

    def call(method="GET", body=None, user=OWNER, query=""):
        with app.test_request_context(f"/api/sources/{SOURCE_ID}/s3-skipped{query}", method=method, json=body):
            request.decoded_token = {"sub": user} if user else None
            return getattr(s3.S3SkippedFiles(), method.lower())(SOURCE_ID)

    return call


@pytest.mark.parametrize("paged", [True, False])
def test_source_list_shows_counts_without_exposing_the_manifest(source, paged):
    from docsgpt.api.user.sources.routes import CombinedJson, PaginatedSources

    with _patch_db(source.pg), Flask(__name__).test_request_context("/api/sources"):
        request.decoded_token = {"sub": OWNER}
        row = PaginatedSources().get().json["paginated"][0] if paged else CombinedJson().get().json[0]
    assert row["s3_skipped"] == {"files": 2, "retained": 1}
    assert "remote_files" not in row and "remote_data" not in row


def test_detail_lists_retained_keys_first_and_only_returns_display_fields(api, source):
    response = api(query="?page=1&rows=1")
    assert response.status_code == 200
    assert response.json["total"] == 2 and response.json["retained"] == 1
    (item,) = response.json["files"]
    assert item.pop("revision")
    assert item == {"path": OLD, "retained": True, "reason": "file_too_big", "limit": len(NOTES)}
    assert api(query="?page=2&rows=1").json["files"] == [
        {"path": NEW, "retained": False, "reason": "file_too_big", "limit": len(NOTES)},
    ]
    assert "secret" not in response.get_data(as_text=True)


def test_empty_files_are_in_neither_the_list_nor_its_totals(api, source, bucket):
    bucket.objects.update({"a.md": b"", "blank.md": b" \n", "_SUCCESS": b"", "latin.txt": "caf\xe9".encode("latin-1")})
    source.sync("s3", S3_DATA)
    assert {"a.md", "blank.md", "_SUCCESS"} < set(incremental.stored_skipped_files(_manifest(source)))

    pages = [api(query=f"?page={page}&rows=2").json for page in (1, 2)]

    assert [[item["path"] for item in page["files"]] for page in pages] == [[OLD, "latin.txt"], [NEW]]
    assert all((page["total"], page["retained"]) == (3, 1) for page in pages)
    assert _status(source) == {"files": 3, "retained": 1}


def test_a_copy_an_interrupted_sync_left_of_an_emptied_file_is_not_listed(api, source, bucket):
    """The next sync that finishes removes that copy, so there is nothing to confirm."""
    from docsgpt.api.user.sources import s3

    bucket.objects[OLD] = b""
    source.forget_manifest()
    source.staged = True
    source.fail_after = 0
    with pytest.raises(RuntimeError, match="embedding service down"):
        source.sync("s3", S3_DATA)
    manifest = _manifest(source)
    assert _keys(source) == {OLD, OTHER} and OLD in manifest["files"]

    listing = api().json
    assert [item["path"] for item in listing["files"]] == [NEW]
    assert (listing["total"], listing["retained"]) == (1, 0)
    revision = s3._revision(SOURCE_ID, incremental.stored_skipped_files(manifest)[OLD], manifest["files"][OLD])
    assert api("DELETE", {"path": OLD, "revision": revision}).status_code == 409


def test_a_fresh_list_explicitly_clears_an_open_sources_last_warning(source, monkeypatch):
    from docsgpt.api.user.sources.routes import CombinedJson

    monkeypatch.setattr(settings, "INGEST_MAX_FILE_BYTES", 0)
    source.sync("s3", S3_DATA)
    with _patch_db(source.pg), Flask(__name__).test_request_context("/api/sources"):
        request.decoded_token = {"sub": OWNER}
        assert CombinedJson().get().json[0]["s3_skipped"] is None


def test_remove_only_that_copy_then_leave_it_out_until_eligible(api, source, bucket, monkeypatch):
    source.store().add_chunk("Manual entry", {"chunk_origin": "manual", "key": OLD})
    repo = SourcesRepository(source.pg)
    repo.set_metadata_key(SOURCE_ID, OWNER, "manual_chunks", True)
    repo.set_metadata_key(SOURCE_ID, OWNER, "fetch_failures", {OLD: {"failures": 2}, OTHER: {"failures": 1}})
    retained = api().json["files"][0]
    before = dict(bucket.objects)

    removed = api("DELETE", retained)

    assert removed.status_code == 200
    assert bucket.objects == before and not bucket.reads
    assert OLD not in _manifest(source)["files"]
    assert set(incremental.stored_skipped_files(_manifest(source))) == {OLD, NEW}
    assert _status(source) == {"files": 2, "retained": 0}
    assert set(incremental.structure_files(source.tree())) == {OTHER}
    assert OLD_KEY not in source.rows()
    assert {c["text"] for c in source.store().get_chunks()} == {NOTES_EDITED.decode().strip(), "Manual entry"}
    row = repo.get(SOURCE_ID, OWNER)
    assert row["chunk_count"] == 2 and row["tokens"] > 0
    assert row["metadata"]["manual_chunks"] and set(row["metadata"]["fetch_failures"]) == {OTHER}
    assert api("DELETE", retained).status_code == 409
    source.sync("s3", S3_DATA)
    assert not any(c["text"] == NOTES.decode().strip() for c in source.store().get_chunks())
    assert _status(source) == {"files": 2, "retained": 0}
    monkeypatch.setattr(settings, "INGEST_MAX_FILE_BYTES", 0)
    source.sync("s3", S3_DATA)
    assert _keys(source) == {OLD, OTHER, NEW}
    assert _status(source) is None


def test_removal_cannot_forget_a_retained_copy_in_another_store(api, source, monkeypatch):
    retained = api().json["files"][0]
    SourcesRepository(source.pg).set_metadata_key(SOURCE_ID, OWNER, "vector_store", "pgvector")
    monkeypatch.setattr(settings, "VECTOR_STORE", "faiss")

    refused = api("DELETE", retained)

    assert refused.status_code == 409
    assert refused.json["code"] == "vector_store_mismatch"
    assert not source.store().delete_calls
    assert OLD in _manifest(source)["files"] and OLD_KEY in source.rows()
    assert api().json["files"][0] == retained
    monkeypatch.setattr(settings, "VECTOR_STORE", "pgvector")
    assert api("DELETE", retained).status_code == 200


def test_a_stale_confirmation_never_deletes_a_newer_revision(api, source, bucket):
    retained = api().json["files"][0]
    bucket.objects[OLD] = LARGE + b" another update"
    source.sync("s3", S3_DATA)
    assert api("DELETE", retained).status_code == 409
    bucket.objects[OLD] = NOTES_EDITED
    source.sync("s3", S3_DATA)
    assert api("DELETE", retained).status_code == 409
    assert source.rows()[OLD_KEY]["version"] == bucket.etag(OLD)


@pytest.mark.parametrize("path", [NEW, OTHER, "reports/../other.md", "reports/OLD.md"])
def test_a_path_must_match_an_indexed_skip_exactly(api, source, path):
    retained = api().json["files"][0]
    assert api("DELETE", {**retained, "path": path}).status_code == 409
    assert not source.store().delete_calls


def test_unauthorized_or_incomplete_requests_cannot_remove_a_copy(api, source):
    retained = api().json["files"][0]
    for user, expected in ((None, 401), ("outsider", 404)):
        assert api(user=user).status_code == expected
        assert api("DELETE", retained, user=user).status_code == expected
    for body in ({"path": OLD}, [], {}, {"path": 4, "revision": "x"}):
        assert api("DELETE", body).status_code == 400
    assert not source.store().delete_calls


def test_viewers_see_the_warning_and_only_editors_can_remove(api, source):
    from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
    from docsgpt.storage.db.repositories.team_resource_grants import TeamResourceGrantsRepository
    from docsgpt.storage.db.repositories.teams import TeamsRepository

    team = TeamsRepository(source.pg).create("T", f"t-{uuid.uuid4().hex[:8]}", OWNER)
    TeamMembersRepository(source.pg).add_member(team["id"], "viewer", role="team_member")
    grants = TeamResourceGrantsRepository(source.pg)
    grants.grant(team["id"], "source", SOURCE_ID, owner_id=OWNER, granted_by=OWNER, access_level="viewer")
    retained = api(user="viewer").json["files"][0]
    assert api("DELETE", retained, user="viewer").status_code == 403
    assert not source.store().delete_calls
    grants.grant(team["id"], "source", SOURCE_ID, owner_id=OWNER, granted_by=OWNER, access_level="editor")
    assert api("DELETE", retained, user="viewer").status_code == 200


def test_busy_source_and_storage_failures_keep_the_warning(api, source, monkeypatch):
    from docsgpt.api.user.sources import s3

    retained = api().json["files"][0]
    with monkeypatch.context() as patch:
        patch.setattr(s3, "edit_lock", MagicMock(side_effect=SourceBusy(SOURCE_ID)))
        assert api("DELETE", retained).status_code == 409
    source.store().listing_broken = True
    assert api("DELETE", retained).status_code == 503
    source.store().listing_broken = False
    monkeypatch.setattr(source.store(), "delete_chunks", lambda ids: len(ids))
    assert api("DELETE", retained).status_code == 503
    assert _status(source) == {"files": 2, "retained": 1}
    assert OLD_KEY in source.rows()
    assert OLD in _manifest(source)["files"]


def test_a_graph_failure_leaves_the_ids_available_to_retry(api, source, monkeypatch):
    from docsgpt.graphrag import store

    SourcesRepository(source.pg).update(SOURCE_ID, OWNER, {"config": {"kind": "graphrag"}})
    graph = MagicMock()
    graph.delete_chunks.side_effect = [RuntimeError("Graph unavailable"), {}]
    monkeypatch.setattr(store, "GraphStore", lambda: graph)
    retained = api().json["files"][0]

    assert api("DELETE", retained).status_code == 503
    assert _keys(source) == {OLD, OTHER}
    assert _status(source) == {"files": 2, "retained": 1}
    assert api("DELETE", retained).status_code == 200
    first, second = graph.delete_chunks.call_args_list
    assert first == second and first.args[0] == SOURCE_ID and len(first.args[1]) == 1
    assert _keys(source) == {OTHER}


@pytest.mark.parametrize("changes", [{"type": "github"}, {"config": {"kind": "wiki"}}])
def test_no_s3_removal_after_a_source_changes_kind(api, source, changes):
    retained = api().json["files"][0]
    SourcesRepository(source.pg).update(SOURCE_ID, OWNER, changes)
    assert api("DELETE", retained).status_code == 409
    assert not source.store().delete_calls


def test_search_after_a_deletion_removal_and_recovery_on_a_reopened_faiss_index(
    api, source, bucket, monkeypatch, tmp_path,
):
    """A fresh local index reader sees each change even after the last vector is removed."""
    from docsgpt.storage.local import LocalStorage
    from docsgpt.vectorstore.document_class import Document
    from docsgpt.vectorstore.faiss import FaissStore
    from tests.vectorstore.test_faiss import _FakeEmbeddings

    storage = LocalStorage(base_dir=str(tmp_path))
    monkeypatch.setattr(settings, "VECTOR_STORE", "faiss")
    monkeypatch.setattr("docsgpt.vectorstore.faiss.StorageCreator.get_storage", lambda: storage)
    monkeypatch.setattr(
        "docsgpt.vectorstore.base.BaseVectorStore._get_embeddings", lambda *a, **k: _FakeEmbeddings(),
    )
    chunks = [Document(c["text"], c["metadata"]) for c in source.store().get_chunks()]
    FaissStore(SOURCE_ID, "key", docs_init=chunks).save_local()
    monkeypatch.setattr(
        "docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore",
        lambda *args, **kwargs: FaissStore(SOURCE_ID, "key"),
    )

    del bucket.objects[OTHER]
    source.sync("s3", S3_DATA)
    (hit,) = FaissStore(SOURCE_ID, "key").search("rollout", k=2)
    assert hit.page_content == NOTES.decode().strip()
    assert hit.metadata["key"] == OLD
    retained = api().json["files"][0]
    assert api("DELETE", retained).status_code == 200
    assert not FaissStore(SOURCE_ID, "key").search("rollout", k=2)
    source.sync("s3", S3_DATA)
    assert not FaissStore(SOURCE_ID, "key").get_chunks()

    monkeypatch.setattr(settings, "INGEST_MAX_FILE_BYTES", 0)
    source.sync("s3", S3_DATA)
    hits = FaissStore(SOURCE_ID, "key").search("rollout", k=2)
    assert {hit.metadata["key"] for hit in hits} == {OLD, NEW}
    assert all(hit.page_content == LARGE.decode().strip() for hit in hits)

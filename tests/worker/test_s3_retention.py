"""An S3 skip describes an upstream revision, never permission to drop a searchable copy."""

# The fixtures are imported from the document tracer and taken by name.
# ruff: noqa: F811

from __future__ import annotations

import pytest

from docsgpt import worker
from docsgpt.core.settings import settings
from docsgpt.parser import incremental
from docsgpt.parser.file.base_parser import DocumentParseError
from docsgpt.parser.ingest_limits import IngestTooLarge
from docsgpt.storage.db.repositories.sources import SourcesRepository
from tests.worker.test_document_tracer import (  # noqa: F401 - fixtures taken by name
    NOTES,
    NOTES_EDITED,
    OWNER,
    S3_DATA,
    SOURCE_ID,
    bucket,
    remote_world,
)
from tests.worker.test_s3_conditional_sync import _cut_listing, _keys

pytestmark = pytest.mark.unit
OLD = "reports/old.md"
OLD_KEY = f"s3://tracer-bucket/{OLD}"
NEW = "new.md"
OTHER = "other.md"
LARGE = NOTES * 10


def _manifest(world) -> dict:
    """Return the raw manifest, including both indexed and skipped revisions."""
    return SourcesRepository(world.pg).get_remote_files(SOURCE_ID)


def _status(world) -> dict | None:
    """Return the compact status used by the source list."""
    return (SourcesRepository(world.pg).get(SOURCE_ID, OWNER).get("metadata") or {}).get("s3_skipped")


def _seed(world, bucket, monkeypatch) -> None:
    """Index a key, then replace its object with one over the limit."""
    monkeypatch.setattr(settings, "INGEST_MAX_FILE_BYTES", len(NOTES))
    bucket.objects[OLD] = NOTES
    world.ingest("s3", S3_DATA)
    bucket.objects[OLD] = LARGE
    world.embedded.clear()
    bucket.reads.clear()


def test_all_skipped_keep_the_index_and_report_both_kinds_on_unchanged_runs(
    remote_world, bucket, monkeypatch, published,
):
    _seed(remote_world, bucket, monkeypatch)
    old = _manifest(remote_world)["files"][OLD]
    indexed = remote_world.rows()[OLD_KEY]
    bucket.objects[NEW] = LARGE
    for run in range(2):
        result = remote_world.sync("s3", S3_DATA)

        assert _keys(remote_world) == {OLD}
        assert remote_world.rows()[OLD_KEY] == indexed
        assert _manifest(remote_world)["files"] == {OLD: old}
        skipped = incremental.stored_skipped_files(_manifest(remote_world))
        assert set(skipped) == {OLD, NEW}
        assert skipped[OLD].version == bucket.etag(OLD)
        assert skipped[OLD].limit == len(NOTES)
        assert _status(remote_world) == {"files": 2, "retained": 1}
        assert result["skipped"] == {"file_too_big": 2}
        assert published[-1][1]["s3_skipped"] == _status(remote_world)
        assert not result.get("files_failed")
        if run:
            assert result["no_changes"] is True
    assert bucket.reads == remote_world.embedded == []


@pytest.mark.parametrize("has_other_file", [False, True])
def test_confirmed_store_change_stops_and_reports_any_retained_copy(
    remote_world, bucket, monkeypatch, has_other_file,
):
    _seed(remote_world, bucket, monkeypatch)
    if has_other_file:
        bucket.objects[OTHER] = NOTES_EDITED
    original = _manifest(remote_world)["files"]
    repo = SourcesRepository(remote_world.pg)
    repo.set_metadata_key(SOURCE_ID, OWNER, "vector_store", "pgvector")
    monkeypatch.setattr(settings, "VECTOR_STORE", "faiss")
    pending = {"indexed": "pgvector", "configured": "faiss", "token": "confirmed"}
    repo.set_metadata_key(SOURCE_ID, OWNER, "store_rebuild", pending)

    with pytest.raises(RuntimeError, match="incomplete"):
        worker.remote_worker(
            remote_world.task, S3_DATA, "tracer", OWNER, "s3", directory=remote_world.directory,
            operation_mode="sync", doc_id=SOURCE_ID, store_rebuild={"token": pending["token"]},
        )

    assert remote_world.embedded == []
    assert _manifest(remote_world)["files"] == original
    assert repo.get(SOURCE_ID, OWNER)["metadata"]["vector_store"] == "pgvector"
    assert _status(remote_world) == {"files": 1, "retained": 1}


def test_raising_limit_retries_a_skipped_revision_without_a_bucket_change(remote_world, bucket, monkeypatch):
    _seed(remote_world, bucket, monkeypatch)
    bucket.objects[NEW] = LARGE + b" extra"
    remote_world.sync("s3", S3_DATA)
    monkeypatch.setattr(settings, "INGEST_MAX_FILE_BYTES", 0)

    result = remote_world.sync("s3", S3_DATA)

    assert set(bucket.reads) == {OLD, NEW}
    assert result["files_changed"] == 1 and result["files_added"] == 1
    assert _keys(remote_world) == {OLD, NEW}
    assert remote_world.rows()[OLD_KEY]["version"] == bucket.etag(OLD)
    assert not incremental.stored_skipped_files(_manifest(remote_world))
    assert not _status(remote_world)
    assert not remote_world.sync("s3", S3_DATA).get("skipped")


def test_policy_applies_even_when_an_indexed_etag_matches(remote_world, bucket, monkeypatch):
    bucket.objects[OLD] = NOTES
    bucket.heads[OLD] = {"ContentType": "text/markdown; charset=UTF-8"}
    remote_world.ingest("s3", S3_DATA)
    bucket.reads.clear()

    monkeypatch.setattr(settings, "INGEST_EXCLUDE_TYPES", ["text/markdown"])
    result = remote_world.sync("s3", S3_DATA)

    assert bucket.reads == [OLD]
    assert result["skipped"] == {"excluded_type": 1}
    assert _keys(remote_world) == {OLD}
    monkeypatch.setattr(settings, "INGEST_EXCLUDE_TYPES", [])
    remote_world.sync("s3", S3_DATA)
    assert not _status(remote_world)


@pytest.mark.parametrize("rebuild", [False, True])
def test_keeps_only_the_indexed_skip_alongside_a_confirmed_deletion(
    remote_world, bucket, monkeypatch, rebuild,
):
    bucket.objects[OTHER] = NOTES_EDITED
    _seed(remote_world, bucket, monkeypatch)
    old = remote_world.rows()[OLD_KEY]
    if rebuild:
        remote_world.staged = True
        remote_world.forget_manifest()
    del bucket.objects[OTHER]
    bucket.objects[NEW] = LARGE

    remote_world.sync("s3", S3_DATA)

    assert _keys(remote_world) == {OLD}
    assert set(remote_world.rows()) == {OLD_KEY}
    assert remote_world.rows()[OLD_KEY]["version"] == old["version"]
    assert set(incremental.structure_files(remote_world.tree())) == {OLD}
    assert set(_manifest(remote_world)["files"]) == {OLD}
    assert _status(remote_world) == {"files": 2, "retained": 1}
    del bucket.objects[OLD]
    remote_world.sync("s3", S3_DATA)
    assert not _keys(remote_world)
    assert not remote_world.rows()
    assert _status(remote_world) == {"files": 1, "retained": 0}


def test_cut_listing_preserves_known_skips_but_not_a_confirmed_404(remote_world, bucket, monkeypatch):
    bucket.objects[OTHER] = NOTES_EDITED
    _seed(remote_world, bucket, monkeypatch)
    bucket.objects[NEW] = LARGE
    remote_world.sync("s3", S3_DATA)
    bucket.objects[OTHER] = NOTES
    bucket.failing[OTHER] = "NoSuchKey"
    _cut_listing(bucket, monkeypatch, {OTHER})

    remote_world.sync("s3", S3_DATA)

    assert _keys(remote_world) == {OLD}
    assert set(incremental.stored_skipped_files(_manifest(remote_world))) == {OLD, NEW}
    assert _status(remote_world) == {"files": 2, "retained": 1}
    assert not incremental.manifest_fingerprint(_manifest(remote_world))


@pytest.mark.parametrize("rebuild", [False, True])
def test_combined_token_budget_stops_before_writes(remote_world, bucket, monkeypatch, rebuild):
    _seed(remote_world, bucket, monkeypatch)
    bucket.objects[OTHER] = NOTES
    limit = _manifest(remote_world)["files"][OLD]["tokens"]
    monkeypatch.setattr(worker, "token_limit_for", lambda owner: limit)
    if rebuild:
        remote_world.staged = True
        remote_world.forget_manifest()
    before = remote_world.rows()

    with pytest.raises(IngestTooLarge):
        remote_world.sync("s3", S3_DATA)

    assert _keys(remote_world) == {OLD}
    assert not remote_world.embedded
    assert remote_world.rows() == before


@pytest.mark.parametrize("failure", ["unreadable", "missing", "incomplete"])
@pytest.mark.parametrize("rebuild", [False, True])
def test_unverifiable_chunks_stop_before_replacing_anything(
    remote_world, bucket, monkeypatch, rebuild, failure,
):
    _seed(remote_world, bucket, monkeypatch)
    bucket.objects[OTHER] = NOTES_EDITED
    if rebuild:
        remote_world.staged = True
        remote_world.forget_manifest()
    store = remote_world.store()
    if failure == "unreadable":
        store.listing_broken = True
    elif failure == "missing":
        monkeypatch.setattr(store, "_scan_chunks", lambda: [])
    else:
        chunks = [{**chunk, "text": "incomplete"} for chunk in store.get_chunks()]
        monkeypatch.setattr(store, "_scan_chunks", lambda: chunks)

    with pytest.raises(RuntimeError):
        remote_world.sync("s3", S3_DATA)

    assert not remote_world.embedded
    assert set(remote_world.rows()) == {OLD_KEY}
    assert set(incremental.structure_files(remote_world.tree())) == {OLD}


def test_a_missing_index_on_rebuild_cannot_drop_skipped_keys(remote_world, bucket, monkeypatch):
    _seed(remote_world, bucket, monkeypatch)
    bucket.objects[OTHER] = NOTES_EDITED
    remote_world.forget_manifest()
    monkeypatch.setattr(worker, "_open_index_to_carry", lambda *args: None)

    with pytest.raises(RuntimeError, match="(?i)(retain|preserv|indexed)"):
        remote_world.sync("s3", S3_DATA)

    assert _keys(remote_world) == {OLD}
    assert not remote_world.embedded


def test_empty_first_ingest_names_the_skip_before_embedding(remote_world, bucket, monkeypatch):
    monkeypatch.setattr(settings, "INGEST_MAX_FILE_BYTES", 10)
    bucket.objects[OLD] = LARGE

    with pytest.raises(DocumentParseError, match=OLD):
        remote_world.ingest("s3", S3_DATA)

    assert not remote_world.indexes
    assert not bucket.reads


def test_remote_reingest_and_scheduled_sync_both_keep_the_old_copy(remote_world, bucket, monkeypatch, published):
    """Both paths queue the normal sync task with the same source row."""
    _seed(remote_world, bucket, monkeypatch)
    for notify in (True, False):
        result = worker.sync(
            remote_world.task, S3_DATA, "tracer", OWNER, "s3", "never", doc_id=SOURCE_ID,
            directory=remote_world.directory, notify_skip=notify,
        )
        assert result["status"] == "success"
        assert _keys(remote_world) == {OLD}
        assert published[-1][1]["s3_skipped"] == {"files": 1, "retained": 1}


def test_a_failed_attempt_to_read_a_previously_skipped_object_keeps_the_warning(
    remote_world, bucket, monkeypatch,
):
    _seed(remote_world, bucket, monkeypatch)
    remote_world.sync("s3", S3_DATA)
    monkeypatch.setattr(settings, "INGEST_MAX_FILE_BYTES", 0)
    bucket.failing[OLD] = "AccessDenied"

    remote_world.sync("s3", S3_DATA)

    assert _keys(remote_world) == {OLD}
    assert not incremental.manifest_fingerprint(_manifest(remote_world))
    assert _status(remote_world) == {"files": 1, "retained": 1}
    bucket.failing.clear()
    remote_world.sync("s3", S3_DATA)
    assert _status(remote_world) is None


def test_skipped_on_first_ingest_is_never_represented_as_indexed(remote_world, bucket, monkeypatch):
    monkeypatch.setattr(settings, "INGEST_MAX_FILE_BYTES", len(NOTES))
    bucket.objects.update({NEW: LARGE, OTHER: NOTES})
    remote_world.ingest("s3", S3_DATA)

    assert _keys(remote_world) == {OTHER}
    assert _status(remote_world) == {"files": 1, "retained": 0}
    assert _manifest(remote_world)["files"].keys() == {OTHER}
    assert remote_world.sync("s3", S3_DATA)["s3_skipped"]["retained"] == 0


def test_a_sync_cannot_replace_the_live_index_in_place_when_it_must_retain_a_copy(
    remote_world, bucket, monkeypatch,
):
    _seed(remote_world, bucket, monkeypatch)
    remote_world.forget_manifest()
    monkeypatch.setattr(worker, "_rebuilds_in_place", lambda source_id: True)
    bucket.objects[OTHER] = NOTES_EDITED

    with pytest.raises(RuntimeError, match="(?i)(retain|preserv|indexed)"):
        remote_world.sync("s3", S3_DATA)

    assert _keys(remote_world) == {OLD}
    assert not remote_world.embedded
    assert _status(remote_world) == {"files": 1, "retained": 1}


def test_failed_staged_rebuild_keeps_warning_and_retries_without_losing_the_copy(
    remote_world, bucket, monkeypatch,
):
    _seed(remote_world, bucket, monkeypatch)
    remote_world.forget_manifest()
    remote_world.staged = True
    bucket.objects[OTHER] = NOTES_EDITED
    remote_world.fail_after = 1
    with pytest.raises(RuntimeError, match="embedding service down"):
        remote_world.sync("s3", S3_DATA)

    assert _keys(remote_world) == {OLD}
    assert _status(remote_world) == {"files": 1, "retained": 1}
    assert not incremental.manifest_fingerprint(_manifest(remote_world))
    remote_world.fail_after = None
    remote_world.sync("s3", S3_DATA)
    assert _keys(remote_world) == {OLD, OTHER}
    assert _status(remote_world) == {"files": 1, "retained": 1}


def test_only_confirmed_deletions_and_new_skips_with_no_manifest_need_no_empty_embedding(
    remote_world, bucket, monkeypatch,
):
    _seed(remote_world, bucket, monkeypatch)
    del bucket.objects[OLD]
    bucket.objects[NEW] = LARGE
    remote_world.forget_manifest()
    monkeypatch.setattr(worker, "embed_and_store_documents", lambda *a, **k: pytest.fail("empty embedding batch"))

    remote_world.sync("s3", S3_DATA)

    assert not _keys(remote_world)
    assert not remote_world.rows()
    assert _status(remote_world) == {"files": 1, "retained": 0}


def test_get_that_outgrew_an_unchanged_listing_does_not_freeze_the_skip(remote_world, bucket, monkeypatch):
    _seed(remote_world, bucket, monkeypatch)
    bucket.objects[OLD] = NOTES_EDITED
    bucket.heads[OLD] = {"ContentLength": len(LARGE)}
    remote_world.sync("s3", S3_DATA)

    assert _status(remote_world) == {"files": 1, "retained": 1}
    bucket.heads.pop(OLD)
    remote_world.sync("s3", S3_DATA)
    assert _status(remote_world) is None
    assert remote_world.rows()[OLD_KEY]["version"] == bucket.etag(OLD)


def test_a_manual_chunk_is_part_of_the_combined_budget_even_with_a_legacy_mark(
    remote_world, bucket, monkeypatch,
):
    _seed(remote_world, bucket, monkeypatch)
    limit = _manifest(remote_world)["files"][OLD]["tokens"]
    remote_world.store().add_chunk("Added by hand", {"chunk_origin": "manual", "key": OLD})
    SourcesRepository(remote_world.pg).set_metadata_key(SOURCE_ID, OWNER, "manual_chunks", True)
    bucket.objects[OTHER] = NOTES
    monkeypatch.setattr(worker, "token_limit_for", lambda owner: limit * 2)

    with pytest.raises(IngestTooLarge):
        remote_world.sync("s3", S3_DATA)

    assert _keys(remote_world) == {OLD}
    assert _status(remote_world) == {"files": 1, "retained": 1}


def test_a_failed_rebuild_after_the_limit_is_raised_keeps_the_live_copys_warning(
    remote_world, bucket, monkeypatch,
):
    _seed(remote_world, bucket, monkeypatch)
    remote_world.sync("s3", S3_DATA)
    prior = _manifest(remote_world)
    prior["settings"] = "old chunking settings"
    SourcesRepository(remote_world.pg).update(SOURCE_ID, OWNER, {"remote_files": prior})
    monkeypatch.setattr(settings, "INGEST_MAX_FILE_BYTES", 0)
    remote_world.staged = True
    remote_world.fail_after = 0

    with pytest.raises(RuntimeError, match="embedding service down"):
        remote_world.sync("s3", S3_DATA)

    assert _status(remote_world) == {"files": 1, "retained": 1}
    assert OLD in incremental.stored_skipped_files(_manifest(remote_world))
    assert _manifest(remote_world)["files"][OLD] == prior["files"][OLD]
    remote_world.fail_after = None
    remote_world.sync("s3", S3_DATA)
    assert _status(remote_world) is None
    assert remote_world.rows()[OLD_KEY]["version"] == bucket.etag(OLD)


def test_a_tree_entry_missing_from_the_manifest_is_still_a_retained_copy(remote_world, bucket, monkeypatch):
    _seed(remote_world, bucket, monkeypatch)
    prior = _manifest(remote_world)
    prior["files"].pop(OLD)
    SourcesRepository(remote_world.pg).update(SOURCE_ID, OWNER, {"remote_files": prior})
    remote_world.staged = True
    bucket.objects[OTHER] = NOTES_EDITED

    remote_world.sync("s3", S3_DATA)

    assert _status(remote_world) == {"files": 1, "retained": 1}
    assert OLD_KEY in remote_world.rows()
    assert _keys(remote_world) == {OLD, OTHER}
    assert set(incremental.structure_files(remote_world.tree())) == {OLD, OTHER}


def test_no_manifest_or_tree_does_not_authorize_loss_of_catalogued_objects(remote_world, bucket, monkeypatch):
    _seed(remote_world, bucket, monkeypatch)
    remote_world.forget_manifest()
    SourcesRepository(remote_world.pg).update(SOURCE_ID, OWNER, {"directory_structure": {}})
    remote_world.staged = True
    bucket.objects[OTHER] = NOTES_EDITED
    monkeypatch.setattr(worker, "_open_index_to_carry", lambda *args: None)

    with pytest.raises(RuntimeError, match="(?i)(retain|preserv|indexed)"):
        remote_world.sync("s3", S3_DATA)

    assert _keys(remote_world) == {OLD}
    assert OLD_KEY in remote_world.rows()
    assert _status(remote_world) == {"files": 1, "retained": 1}


@pytest.mark.parametrize("listing_cut", [False, True])
def test_a_source_with_chunks_but_no_record_of_their_paths_cannot_drop_them(
    remote_world, bucket, monkeypatch, listing_cut,
):
    from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository

    _seed(remote_world, bucket, monkeypatch)
    remote_world.forget_manifest()
    repo = SourcesRepository(remote_world.pg)
    repo.update(SOURCE_ID, OWNER, {"directory_structure": {}})
    SourceDocumentsRepository(remote_world.pg).delete_for_source(SOURCE_ID)
    assert _keys(remote_world) == {OLD}
    remote_world.staged = True
    bucket.objects[OTHER] = NOTES_EDITED

    with monkeypatch.context() as patch:
        if listing_cut:
            _cut_listing(bucket, patch, {OTHER})
        for _ in range(2):
            with pytest.raises(RuntimeError, match="Cannot verify which S3 files were indexed"):
                remote_world.sync("s3", S3_DATA)
            assert _keys(remote_world) == {OLD}
            assert not remote_world.embedded
            assert _manifest(remote_world) is None

    # Once there are no possible exclusions, the normal rebuild can repair the missing records.
    monkeypatch.setattr(settings, "INGEST_MAX_FILE_BYTES", 0)
    remote_world.sync("s3", S3_DATA)
    assert _keys(remote_world) == {OLD, OTHER}
    assert _status(remote_world) is None


@pytest.mark.parametrize("rebuild", [False, True])
def test_a_skip_before_the_listing_cut_is_not_a_failed_fetch(remote_world, bucket, monkeypatch, rebuild):
    bucket.objects[OTHER] = NOTES_EDITED
    _seed(remote_world, bucket, monkeypatch)
    if rebuild:
        remote_world.forget_manifest()
        remote_world.staged = True
    _cut_listing(bucket, monkeypatch, {OLD})

    remote_world.sync("s3", S3_DATA)

    assert _keys(remote_world) == {OLD, OTHER}
    assert not remote_world.rows()[OLD_KEY]["fetch_failures"]
    assert remote_world.rows()[f"s3://tracer-bucket/{OTHER}"]["fetch_failures"] == 1
    assert _status(remote_world) == {"files": 1, "retained": 1}
    assert not incremental.manifest_fingerprint(_manifest(remote_world))

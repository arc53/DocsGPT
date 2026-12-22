"""An S3 object read whole that holds no text is a skip that keeps nothing, not a failed fetch."""

# The fixtures are imported from the document tracer and taken by name.
# ruff: noqa: F811

from __future__ import annotations

import pytest

from docsgpt import worker
from docsgpt.core.settings import settings
from docsgpt.parser import incremental
from docsgpt.parser.file.base_parser import DocumentParseError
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
from tests.worker.test_s3_retention import LARGE, _manifest, _status

pytestmark = pytest.mark.unit
OLD = "reports/old.md"
OTHER = "other.md"
UNREADABLE = [(b"", "no_text"), ("caf\xe9".encode("latin-1"), "undecodable")]


@pytest.fixture
def world(remote_world, bucket):
    """Two indexed objects, one of which the test then replaces."""
    bucket.objects.update({OLD: NOTES, OTHER: NOTES_EDITED})
    remote_world.ingest("s3", S3_DATA)
    remote_world.embedded.clear()
    bucket.reads.clear()
    return remote_world


def _reasons(world) -> dict:
    """The recorded reason of every skipped key."""
    return {path: record.reason for path, record in incremental.stored_skipped_files(_manifest(world)).items()}


def _confirm_store_change(world, monkeypatch) -> dict:
    """Move the source to another store, as a confirmed rebuild does."""
    repo = SourcesRepository(world.pg)
    repo.set_metadata_key(SOURCE_ID, OWNER, "vector_store", "pgvector")
    monkeypatch.setattr(settings, "VECTOR_STORE", "faiss")
    pending = {"indexed": "pgvector", "configured": "faiss", "token": "confirmed"}
    repo.set_metadata_key(SOURCE_ID, OWNER, "store_rebuild", pending)
    return worker.remote_worker(
        world.task, S3_DATA, "tracer", OWNER, "s3", directory=world.directory,
        operation_mode="sync", doc_id=SOURCE_ID, store_rebuild={"token": pending["token"]},
    )


@pytest.mark.parametrize("data, reason", UNREADABLE)
@pytest.mark.parametrize("rebuild", [False, True])
def test_a_blanked_object_loses_its_chunks_and_is_not_read_again(world, bucket, data, reason, rebuild):
    bucket.objects[OLD] = data
    if rebuild:
        world.staged = True
        world.forget_manifest()

    result = world.sync("s3", S3_DATA)

    assert _keys(world) == {OTHER}
    assert set(world.rows()) == {f"s3://tracer-bucket/{OTHER}"}
    assert set(incremental.structure_files(world.tree())) == {OTHER}
    assert not result.get("files_failed")
    assert result["skipped"] == {reason: 1}
    assert _reasons(world) == {OLD: reason}
    assert _status(world) == {"files": 1, "retained": 0}
    assert incremental.manifest_fingerprint(_manifest(world))
    bucket.reads.clear()
    assert world.sync("s3", S3_DATA)["no_changes"]
    assert not bucket.reads

    bucket.objects[OLD] = NOTES
    world.sync("s3", S3_DATA)
    assert _keys(world) == {OLD, OTHER}
    assert _status(world) is None


@pytest.mark.parametrize("manifest", ["current", "missing", "without_the_path"])
def test_a_source_with_every_object_blanked_is_emptied(world, bucket, manifest):
    bucket.objects.update({OLD: b"", OTHER: b" "})
    if manifest == "missing":
        world.forget_manifest()
    elif manifest == "without_the_path":
        stored = _manifest(world)
        stored["files"].pop(OLD)
        SourcesRepository(world.pg).update(SOURCE_ID, OWNER, {"remote_files": stored})

    world.sync("s3", S3_DATA)

    assert not _keys(world)
    assert not world.rows()
    assert _status(world) == {"files": 2, "retained": 0}


@pytest.mark.parametrize("data, reason", UNREADABLE)
def test_a_confirmed_store_change_is_not_refused_for_an_unreadable_object(world, bucket, monkeypatch, data, reason):
    bucket.objects[OLD] = data

    _confirm_store_change(world, monkeypatch)

    assert world.embedded
    assert _keys(world) == {OTHER}
    assert _reasons(world) == {OLD: reason}


def test_a_confirmed_store_change_is_still_refused_for_an_object_it_could_not_read(world, bucket, monkeypatch):
    bucket.failing[OLD] = "AccessDenied"

    with pytest.raises(RuntimeError, match="incomplete"):
        _confirm_store_change(world, monkeypatch)

    assert not world.embedded


def test_an_unreadable_object_does_not_block_a_rebuild_with_no_inventory(world, bucket):
    """Only a skip that keeps an older copy needs to know what was indexed."""
    from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository

    bucket.objects[OLD] = b""
    world.forget_manifest()
    SourcesRepository(world.pg).update(SOURCE_ID, OWNER, {"directory_structure": {}})
    SourceDocumentsRepository(world.pg).delete_for_source(SOURCE_ID)
    world.staged = True

    world.sync("s3", S3_DATA)

    assert _keys(world) == {OTHER}


def test_a_cut_listing_still_removes_an_object_it_read_as_blank(world, bucket, monkeypatch):
    bucket.objects[OLD] = b""
    _cut_listing(bucket, monkeypatch, {OLD})

    world.sync("s3", S3_DATA)

    assert _keys(world) == {OTHER}
    assert not incremental.manifest_fingerprint(_manifest(world))


def test_a_failed_read_after_an_interrupted_removal_keeps_the_live_copy(world, bucket):
    """The skip recorded by a rebuild that died describes a revision, not the copy still in the index."""
    bucket.objects[OLD] = b""
    world.forget_manifest()
    world.staged = True
    world.fail_after = 0
    with pytest.raises(RuntimeError, match="embedding service down"):
        world.sync("s3", S3_DATA)
    assert _keys(world) == {OLD, OTHER}
    assert _status(world) == {"files": 1, "retained": 1}
    world.fail_after = None
    bucket.failing[OLD] = "SlowDown"

    world.sync("s3", S3_DATA)
    assert _keys(world) == {OLD, OTHER}

    bucket.failing.clear()
    world.sync("s3", S3_DATA)
    assert _keys(world) == {OTHER}


def test_an_unreadable_replacement_ends_an_older_retained_copy(world, bucket, monkeypatch):
    monkeypatch.setattr(settings, "INGEST_MAX_FILE_BYTES", max(len(NOTES), len(NOTES_EDITED)))
    bucket.objects[OLD] = LARGE
    world.sync("s3", S3_DATA)
    assert _status(world) == {"files": 1, "retained": 1}
    bucket.objects[OLD] = b""

    world.sync("s3", S3_DATA)

    assert _keys(world) == {OTHER}
    assert _reasons(world) == {OLD: "no_text"}


def test_a_new_source_of_only_blank_objects_says_so(remote_world, bucket):
    bucket.objects[OLD] = b""

    with pytest.raises(DocumentParseError, match=f"{OLD}.*readable text"):
        remote_world.ingest("s3", S3_DATA)


@pytest.mark.parametrize("key, mime", [
    ("app.ts", "video/mp2t"), ("report.docx", "application/zip"), ("figures.xlsx", "application/zip"),
    ("slides.pptx", "application/zip"),
])
def test_a_misleading_content_type_neither_retains_a_copy_nor_refuses_a_store_change(
    remote_world, bucket, monkeypatch, key, mime,
):
    from docsgpt.parser.file.bulk import SimpleDirectoryReader
    from docsgpt.parser.schema.base import Document

    monkeypatch.setattr(
        SimpleDirectoryReader, "load_data", lambda self: [Document(text=self.input_files[0].read_text())],
    )
    bucket.objects.update({key: NOTES, OTHER: NOTES_EDITED})
    bucket.heads[key] = {"ContentType": mime}
    remote_world.ingest("s3", S3_DATA)
    assert _keys(remote_world) == {key, OTHER}
    bucket.objects[key] = NOTES + b" More."
    remote_world.sync("s3", S3_DATA)
    assert _status(remote_world) is None

    _confirm_store_change(remote_world, monkeypatch)

    assert _keys(remote_world) == {key, OTHER}
    assert _status(remote_world) is None

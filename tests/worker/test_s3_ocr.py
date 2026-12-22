"""OCR warnings and the indexed copies they describe during S3 syncs and recovery."""

# The tracer's fake S3 bucket and in-memory index are fixtures taken by name.
# ruff: noqa: F811

from pathlib import Path
from typing import Any

import pytest

from docsgpt import worker
from docsgpt.core.settings import settings
from docsgpt.parser.file.bulk import SimpleDirectoryReader
from docsgpt.parser.file.ocr_parser import OcrLanguageError
from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from tests.worker.test_document_tracer import (  # noqa: F401
    NOTES,
    OWNER,
    S3_DATA,
    SOURCE_ID,
    FakeBucket,
    RemoteWorld,
    bucket,
    remote_world,
)
from tests.worker.test_s3_retention import _manifest

pytestmark = pytest.mark.unit
SCAN = "reports/scan.pdf"
SCAN_KEY = f"s3://tracer-bucket/{SCAN}"
WARNING = {"unavailable": ["deu"]}


def _source_warning(world: RemoteWorld) -> dict | None:
    """Read the current warning from the persisted source, independently of the last event."""
    return SourcesRepository(world.pg).get(SOURCE_ID, OWNER)["metadata"].get("ocr_language_warning")


@pytest.fixture
def packs(monkeypatch: pytest.MonkeyPatch) -> dict[bytes, dict]:
    """Read the same text before and after repair, using the object bytes to select a pack."""
    issues = {b"scan": WARNING}

    def read(reader: SimpleDirectoryReader, path: Path, **kwargs: Any) -> tuple[str, dict]:
        """Simulate the PDF parser without contacting an OCR engine."""
        data = path.read_bytes()
        if data == b"no text":
            raise OcrLanguageError(WARNING, path.name)
        metadata = {"ocr_language_warning": issues[data]} if data in issues else {}
        return "the readable text layer", metadata

    monkeypatch.setattr(SimpleDirectoryReader, "_read_file", read)
    return issues


@pytest.mark.parametrize("content", [b"scan", b"no text"])
def test_failed_store_change_reports_the_object_and_missing_pack(
    remote_world: RemoteWorld, bucket: FakeBucket, packs: dict, content: bytes,
    published: list, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real loader reports both partial PDFs and files it could not read at all."""
    bucket.objects["notes.md"] = NOTES
    remote_world.ingest("s3", S3_DATA)
    remote_world.embedded.clear()
    repo = SourcesRepository(remote_world.pg)
    repo.set_metadata_key(SOURCE_ID, OWNER, "vector_store", "pgvector")
    monkeypatch.setattr(settings, "VECTOR_STORE", "faiss")
    pending = {"indexed": "pgvector", "configured": "faiss", "token": "confirmed"}
    repo.set_metadata_key(SOURCE_ID, OWNER, "store_rebuild", pending)
    bucket.objects[SCAN] = content

    result = worker.sync(
        remote_world.task, S3_DATA, "tracer", OWNER, "s3", "never", directory=remote_world.directory,
        doc_id=SOURCE_ID, store_rebuild={"token": pending["token"]},
    )

    assert not remote_world.embedded
    assert repo.get(SOURCE_ID, OWNER)["metadata"]["vector_store"] == "pgvector"
    kind, event = published[-1]
    assert kind == "source.ingest.failed" and event["reason"] == "ocr_language_packs"
    assert result["reason"] == event["reason"]
    assert result["ocr_language_warning"] == event["ocr_language_warning"] == {**WARNING, "files": [SCAN]}
    assert SCAN in event["error"] and "deu" in event["error"] and "TESSERACT_LANGS" in event["error"]


@pytest.mark.parametrize("other_change", [False, True])
def test_repair_refreshes_the_catalog_when_the_text_is_identical(
    remote_world: RemoteWorld, bucket: FakeBucket, packs: dict, published: list, other_change: bool,
) -> None:
    """An empty chunk diff must still replace the old file-level parse record."""
    bucket.objects[SCAN] = b"scan"
    remote_world.ingest("s3", S3_DATA)
    before = remote_world.rows()[SCAN_KEY]
    assert before["parse"]["partial"]
    assert "fetch" not in _manifest(remote_world)["files"][SCAN]
    assert _source_warning(remote_world) == {**WARNING, "files": [SCAN]}
    remote_world.embedded.clear()
    packs.clear()
    if other_change:
        bucket.objects["notes.md"] = NOTES

    result = remote_world.sync("s3", S3_DATA)

    after = remote_world.rows()[SCAN_KEY]
    assert not after["parse"].get("partial")
    assert not after["parse"].get("ocr", {}).get("language_warning")
    assert after["indexed_at"] == before["indexed_at"]
    assert "the readable text layer" not in remote_world.embedded
    assert not _source_warning(remote_world)
    assert "ocr_language_warning" not in result and "ocr_language_warning" not in published[-1][1]
    assert _manifest(remote_world)["files"][SCAN]["fetch"]["version"] == bucket.etag(SCAN)
    bucket.reads.clear()
    assert remote_world.sync("s3", S3_DATA)["no_changes"]
    assert not bucket.reads


def test_new_or_changed_pack_warning_updates_an_unchanged_document(
    remote_world: RemoteWorld, bucket: FakeBucket, packs: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reparsing the same bytes can change just the set of unavailable languages."""
    packs.clear()
    bucket.objects[SCAN] = b"scan"
    remote_world.ingest("s3", S3_DATA)
    remote_world.embedded.clear()
    monkeypatch.setattr(settings, "OCR_LANGS", "eng+deu+fra")

    for issue in (WARNING, {"unverified": ["fra"]}):
        packs[b"scan"] = issue
        result = remote_world.sync("s3", S3_DATA)
        record = remote_world.rows()[SCAN_KEY]["parse"]
        assert record["partial"] and record["ocr"]["language_warning"] == issue
        assert _source_warning(remote_world) == result["ocr_language_warning"] == {**issue, "files": [SCAN]}
        assert "fetch" not in _manifest(remote_world)["files"][SCAN]
        assert not remote_world.embedded


def test_failed_catalog_refresh_leaves_the_parse_retryable(
    remote_world: RemoteWorld, bucket: FakeBucket, packs: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Chunk metadata cannot repair a lost file-level parse, so retry before accepting validators."""
    bucket.objects[SCAN] = b"scan"
    remote_world.ingest("s3", S3_DATA)
    packs.clear()

    def fail(*args: Any) -> None:
        """Fail just the catalog update, after reading the repaired document."""
        raise RuntimeError("catalog unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(SourceDocumentsRepository, "upsert", fail)
        with pytest.raises(RuntimeError, match="catalog unavailable"):
            remote_world.sync("s3", S3_DATA)
    assert _source_warning(remote_world) == {**WARNING, "files": [SCAN]}
    assert "fetch" not in _manifest(remote_world)["files"][SCAN]
    remote_world.sync("s3", S3_DATA)
    assert not remote_world.rows()[SCAN_KEY]["parse"].get("partial")
    assert not _source_warning(remote_world)

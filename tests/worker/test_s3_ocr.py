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

pytestmark = pytest.mark.unit
SCAN = "reports/scan.pdf"
WARNING = {"unavailable": ["deu"]}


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

"""Language-pack warnings survive ingestion and are cleared after successful reprocessing."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from docsgpt import worker
from docsgpt.api.user.sources import routes
from docsgpt.api.user.sources.documents import public_parse
from docsgpt.parser import incremental
from docsgpt.parser.file.bulk import SimpleDirectoryReader
from docsgpt.parser.file.ocr_parser import OcrLanguageError
from docsgpt.parser.schema.base import Document
from docsgpt.storage.db.repositories.sources import SourcesRepository

pytestmark = pytest.mark.unit

WARNING = {"unavailable": ["chi_sim"], "unverified": ["deu"]}


def test_partial_upload_and_omitted_scan_report_original_names_and_remain_retryable(
    pg_conn: Any, patch_worker_db: Any, task_self: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The source, the completion event and the poll result must all name affected files."""
    storage = MagicMock()
    storage.is_directory.return_value = False
    storage.get_file.return_value = MagicMock(read=lambda: b"stub")
    monkeypatch.setattr(worker.StorageCreator, "get_storage", lambda: storage)
    stored = {}
    events = []
    monkeypatch.setattr(worker, "embed_and_store_documents", lambda *args, **kwargs: None)
    monkeypatch.setattr(worker, "assert_index_complete", lambda *args, **kwargs: None)
    monkeypatch.setattr(worker, "_publish_source_event", lambda *args, **kwargs: events.append(args[3]))

    def create(path: str, data: dict) -> None:
        stored.update(json.loads(data["directory_structure"]))
        SourcesRepository(pg_conn).create(data["name"], source_id=data["id"], user_id="bob")

    def read(self: SimpleDirectoryReader, path: Path, **kwargs: Any) -> tuple[str, dict]:
        if path.name == "scan.pdf":
            raise OcrLanguageError(WARNING, path.name)
        if path.name == "mixed.pdf":
            return "digital and partial text", {"ocr_language_warning": WARNING}
        return "text layer", {}

    def reader(*args: Any, **kwargs: Any) -> SimpleDirectoryReader:
        root = Path(kwargs["input_dir"])
        for name in ("plain.pdf", "mixed.pdf", "scan.pdf"):
            (root / name).write_bytes(b"data")
        return SimpleDirectoryReader(input_dir=str(root), file_metadata=worker.filename_metadata)

    monkeypatch.setattr(worker, "upload_index", create)
    monkeypatch.setattr(worker, "SimpleDirectoryReader", reader)
    monkeypatch.setattr(SimpleDirectoryReader, "_read_file", read)
    source_id = "44444444-4444-4444-8444-444444444448"
    result = worker.ingest_worker(
        task_self, "inputs", [".pdf"], "job", "inputs/bob/job/plain.pdf", "plain.pdf", "bob",
        file_name_map={"mixed.pdf": "Original name.pdf"}, source_id=source_id,
    )
    assert "sha256" not in stored["scan.pdf"] and "sha256" not in stored["mixed.pdf"]
    assert stored["plain.pdf"]["sha256"]
    row = SourcesRepository(pg_conn).get(source_id, "bob")
    expected = {**WARNING, "files": ["Original name.pdf", "scan.pdf"]}
    assert row["metadata"]["ocr_language_warning"] == expected
    assert events[-1]["ocr_language_warning"] == expected
    assert result["ocr_language_warning"] == expected
    assert routes._ocr_language_warning(row) == expected


def test_no_text_file_is_named_even_beside_a_different_parse_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A broken file cannot hide a pack error when the whole source fails."""
    from docsgpt.parser.file.base_parser import DocumentParseError

    def read(self: SimpleDirectoryReader, path: Path, **kwargs: Any) -> tuple[str, dict]:
        if path.name == "scan.pdf":
            raise OcrLanguageError(WARNING, path.name)
        raise DocumentParseError("invalid contents")

    for name in ("broken.pdf", "scan.pdf"):
        (tmp_path / name).write_bytes(b"x")
    monkeypatch.setattr(SimpleDirectoryReader, "_read_file", read)
    reader = SimpleDirectoryReader(input_files=[str(tmp_path / name) for name in ("broken.pdf", "scan.pdf")])
    with pytest.raises(DocumentParseError, match="chi_sim") as exc:
        reader.load_data()
    assert "TESSERACT_LANGS" in str(exc.value) and "scan.pdf" in str(exc.value)
    assert str(tmp_path) not in str(exc.value)


def test_partial_chunks_never_vouch_for_a_complete_remote_read() -> None:
    """A stored parse record is all the chunks carry after file metadata is removed."""
    doc = Document(
        text="digital and partial text", extra_info={"source": "docs/mixed.pdf", "file_path": "docs/mixed.pdf"},
        parse={"partial": True, "ocr": {"language_warning": WARNING}},
    )
    assert worker._partly_read_paths([doc]) == {"docs/mixed.pdf"}
    kind, reason = worker._incomplete_files([doc])["docs/mixed.pdf"]
    assert kind == incremental.TRANSIENT
    assert "chi_sim" in reason and "TESSERACT_LANGS" in reason


def test_warning_in_document_details_and_source_listing_has_only_public_fields() -> None:
    """Stored arbitrary metadata, stderr and server paths cannot reach the UI."""
    raw = {**WARNING, "unverified": ["deu", "bad\nvalue", 42], "stderr": "/secret", "files": ["a.pdf", "/tmp/x"]}
    parse = public_parse({"partial": True, "ocr": {"language_warning": raw, "password": "secret"}})
    assert parse == {"partial": True, "ocr": {"language_warning": WARNING}}
    assert routes._ocr_language_warning({"metadata": {"ocr_language_warning": raw}}) == {
        **WARNING, "files": ["a.pdf"],
    }
    assert routes._ocr_language_warning({"metadata": {"ocr_language_warning": "bad"}}) is None


def test_connector_keeps_language_warning_when_a_failed_file_moves_and_drops_it_after_repair() -> None:
    """An incremental sync might retry another file or update only the path."""
    from docsgpt.parser.connectors.base import FileEntry, SelectionListing

    file = FileEntry("id-1", "scan.pdf", "1")
    listing = SelectionListing([file])
    failed = incremental.record_failures(
        {}, [file], {file.id: (incremental.TRANSIENT, "incomplete")}, listing,
        language_warnings={file.path: WARNING},
    )
    stored = incremental.load_failed_files(incremental.dump_failed_files(failed))
    moved = FileEntry("id-1", "folder/scan.pdf", "1")
    renamed = incremental.record_failures(stored, [], {}, SelectionListing([moved]))
    assert renamed[moved.id].path == moved.path
    assert renamed[moved.id].language_warning == WARNING
    assert not incremental.record_failures(renamed, [moved], {}, SelectionListing([moved]))


def test_failed_upload_exposes_localizable_language_codes_and_original_file_name() -> None:
    """Even a failed source has a user-visible repair message."""
    assert worker._source_failure_fields(OcrLanguageError(WARNING, "a.pdf"), {"a.pdf": "合同.pdf"}) == {
        "reason": "ocr_language_packs", "ocr_language_warning": {**WARNING, "files": ["合同.pdf"]},
    }

"""What an S3 sync reads again although the bucket's listing vouches for its objects (D22).

The tracer's real ``remote_worker`` and ``S3Loader`` over a fake bucket
(``tests/worker/test_document_tracer.py``).
"""

# The fixtures are imported from the tracer tests and taken by name (F811).
# ruff: noqa: F811

from __future__ import annotations

import pytest

from docsgpt.core.settings import settings
from docsgpt.parser.file import bulk
from docsgpt.parser.parse_cache import settings_key
from docsgpt.parser.schema.base import Document
from tests.worker.test_document_tracer import (  # noqa: F401 - fixtures taken by name
    NOTES,
    NOTES_EDITED,
    S3_DATA,
    bucket,
    remote_world,
)

PDF_KEY = "reports/q1.pdf"


@pytest.fixture
def engine_aware_parser(monkeypatch):
    """Every parsed file reads as text naming the parser engine in force when it was parsed."""
    monkeypatch.setattr(settings, "DOC_PARSER_ENGINE", "anydoc")

    def _load(self, *args, **kwargs):
        return [Document(text=f"Quarterly report body as read by the {settings.DOC_PARSER_ENGINE} engine.")]

    monkeypatch.setattr(bulk.SimpleDirectoryReader, "load_data", _load)


def _pdf_texts(world) -> set:
    return {c["text"] for c in world.store().get_chunks() if c["metadata"].get("key") == PDF_KEY}


def _switch_engine(monkeypatch) -> None:
    before = settings_key()
    monkeypatch.setattr(settings, "DOC_PARSER_ENGINE", "docling")
    assert settings_key() != before


@pytest.mark.unit
class TestParseSettingsChange:
    """A document's text depends on the parse settings: once they change, its validators no longer vouch for it."""

    def test_an_unchanged_bucket_is_read_again_under_the_new_settings(
        self, remote_world, bucket, engine_aware_parser, monkeypatch,
    ):
        bucket.objects.update({PDF_KEY: b"%PDF-1.4 quarterly", "notes.md": NOTES})
        remote_world.ingest("s3", S3_DATA)
        assert _pdf_texts(remote_world) == {"Quarterly report body as read by the anydoc engine."}

        _switch_engine(monkeypatch)
        bucket.reads.clear()
        result = remote_world.sync("s3", S3_DATA)

        assert not result.get("no_changes")
        assert PDF_KEY in bucket.reads
        assert _pdf_texts(remote_world) == {"Quarterly report body as read by the docling engine."}

    def test_a_changed_bucket_reads_the_document_again_too(
        self, remote_world, bucket, engine_aware_parser, monkeypatch,
    ):
        bucket.objects.update({PDF_KEY: b"%PDF-1.4 quarterly", "notes.md": NOTES})
        remote_world.ingest("s3", S3_DATA)

        _switch_engine(monkeypatch)
        bucket.objects["notes.md"] = NOTES_EDITED
        bucket.reads.clear()
        remote_world.sync("s3", S3_DATA)

        assert PDF_KEY in bucket.reads
        assert _pdf_texts(remote_world) == {"Quarterly report body as read by the docling engine."}

    def test_the_same_settings_still_read_nothing(self, remote_world, bucket, engine_aware_parser):
        bucket.objects.update({PDF_KEY: b"%PDF-1.4 quarterly", "notes.md": NOTES})
        remote_world.ingest("s3", S3_DATA)
        bucket.reads.clear()

        assert remote_world.sync("s3", S3_DATA)["no_changes"] is True
        bucket.objects["notes.md"] = NOTES_EDITED
        remote_world.sync("s3", S3_DATA)

        assert bucket.reads == ["notes.md"]

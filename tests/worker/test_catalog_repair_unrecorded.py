"""A catalog write and the repair mark after it both fail: the sync fails before it vouches for its index.

Rows that no longer match the chunks are trusted only while nothing says
otherwise; when even the repair mark can't be written, the sync must not
store a manifest or fingerprint that would let the next one skip the files,
and a document filter must not trust the rows meanwhile: the sync marked the
source before it changed the chunks, and a sync that raises keeps the mark.
"""

# The harness fixture is imported from the incremental sync tests and taken by name (F811).
# ruff: noqa: F811

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import patch

import pytest

from docsgpt import worker
from docsgpt.retriever.filters import DocumentFilter, lookup_documents
from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.vectorstore.staged_rebuild import CatalogRepairUnrecorded
from tests.worker.test_incremental_sync import harness  # noqa: F401 - the fixture is taken by name


@pytest.mark.unit
class TestUnrecordedCatalogFailure:
    def test_a_sync_whose_catalog_and_repair_mark_both_fail_stores_no_manifest_for_its_files(
        self, harness, monkeypatch,
    ):
        harness.sync()
        before = harness.row()["remote_data"].get("sync_fingerprint")
        assert before
        harness.loader.files["id1"].update(version="v2", text="# Doc 1\n\nedited " * 20)
        monkeypatch.setattr(SourceDocumentsRepository, "upsert", _raises("catalog down"))
        monkeypatch.setattr(SourcesRepository, "request_documents_repair", _raises("still down"))
        saved = []
        real_save = worker._save_source_sync_state
        monkeypatch.setattr(
            worker, "_save_source_sync_state", lambda *a, **k: saved.append(k) or real_save(*a, **k),
        )
        harness.reset()

        with pytest.raises(CatalogRepairUnrecorded):
            harness.sync()

        # Only the pending record saved before the chunks changed: the edited file is redone next time.
        files = harness.row()["remote_files"]["files"]
        assert files["id1"]["version"] is None
        assert harness.row()["remote_data"].get("sync_fingerprint") == before
        assert len(saved) == 1

    def test_a_path_filter_reads_chunk_metadata_right_after_the_double_failure(self, harness, monkeypatch):
        harness.sync()
        flt = DocumentFilter.parse(path_prefix="Docs/")
        with _filter_reads(harness.pg):
            assert lookup_documents(harness.source_id, flt) is not None
        harness.loader.files["id1"].update(version="v2", text="# Doc 1\n\nedited " * 20)
        monkeypatch.setattr(SourceDocumentsRepository, "upsert", _raises("catalog down"))
        monkeypatch.setattr(SourcesRepository, "request_documents_repair", _raises("still down"))
        harness.reset()

        with pytest.raises(CatalogRepairUnrecorded):
            harness.sync()

        # The rows may name what the chunks no longer hold: the filter leaves them until the stamp pass repairs them.
        with _filter_reads(harness.pg):
            assert lookup_documents(harness.source_id, flt) is None
        assert SourcesRepository(harness.pg).list_documents_repairs(10) == [harness.source_id]

    def test_a_sync_that_ends_cleanly_leaves_the_filter_on_the_catalog(self, harness):
        harness.sync()
        harness.loader.files["id1"].update(version="v2", text="# Doc 1\n\nedited " * 20)

        harness.sync()

        with _filter_reads(harness.pg):
            assert lookup_documents(harness.source_id, DocumentFilter.parse(path_prefix="Docs/")) is not None
        assert SourcesRepository(harness.pg).list_documents_repairs(10) == []


def _filter_reads(pg_conn):
    @contextmanager
    def _yield():
        yield pg_conn

    return patch("docsgpt.storage.db.session.db_readonly", _yield)


def _raises(message):
    def _fail(*args, **kwargs):
        raise RuntimeError(message)

    return _fail

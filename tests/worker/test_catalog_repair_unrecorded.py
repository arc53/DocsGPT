"""A catalog write and the repair mark after it both fail: the sync fails before it vouches for its index.

Rows that no longer match the chunks are trusted only while nothing says
otherwise; when even the repair mark can't be written, the sync must not
store a manifest or fingerprint that would let the next one skip the files.
"""

# The harness fixture is imported from the incremental sync tests and taken by name (F811).
# ruff: noqa: F811

from __future__ import annotations

import pytest

from docsgpt import worker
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
        before = harness.row()["remote_files"]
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
        assert harness.row()["remote_files"].get("fingerprint") == before.get("fingerprint")
        assert len(saved) == 1


def _raises(message):
    def _fail(*args, **kwargs):
        raise RuntimeError(message)

    return _fail

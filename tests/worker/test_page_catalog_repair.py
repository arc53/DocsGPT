"""A Website or wiki page change whose catalog write fails asks for a catalog repair.

The page's chunks are already stored or deleted by then, so rows that no
longer match them must not stay trusted: the source is marked for the stamp
pass to rebuild them, as a sync's failed catalog write marks it.
"""

from __future__ import annotations

from contextlib import contextmanager

import pytest

from docsgpt import worker
from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
from docsgpt.vectorstore.staged_rebuild import CatalogRepairUnrecorded

SOURCE_ID = "11111111-1111-1111-1111-111111111111"


@contextmanager
def _session():
    yield object()


def _raises(message):
    def _fail(*_args, **_kwargs):
        raise RuntimeError(message)

    return _fail


@pytest.fixture
def failing_catalog(monkeypatch):
    """The catalog write fails; returns the source ids a repair was asked for."""
    asked = []
    monkeypatch.setattr(worker, "db_session", _session)
    monkeypatch.setattr(SourceDocumentsRepository, "upsert", _raises("catalog down"))
    monkeypatch.setattr(worker, "request_catalog_repair", lambda source_id: asked.append(source_id) or True)
    return asked


@pytest.mark.unit
class TestPageCatalogRepair:
    def test_a_failed_page_catalog_write_marks_the_source_for_a_repair(self, failing_catalog):
        worker._write_page_documents(SOURCE_ID, [], ["docs/page.md"])

        assert failing_catalog == [SOURCE_ID]

    def test_a_clean_page_catalog_write_asks_for_no_repair(self, monkeypatch):
        asked = []
        monkeypatch.setattr(worker, "db_session", _session)
        monkeypatch.setattr(SourceDocumentsRepository, "upsert", lambda *_a, **_k: None)
        monkeypatch.setattr(SourceDocumentsRepository, "list_for_source", lambda *_a, **_k: [])
        monkeypatch.setattr(worker, "request_catalog_repair", lambda source_id: asked.append(source_id) or True)

        worker._write_page_documents(SOURCE_ID, [], ["docs/page.md"])

        assert asked == []

    def test_a_website_change_stops_when_the_repair_mark_fails_too(self, failing_catalog, monkeypatch):
        def _unrecorded(source_id):
            raise CatalogRepairUnrecorded(f"Could not record that the catalog of source {source_id} is stale")

        monkeypatch.setattr(worker, "request_catalog_repair", _unrecorded)

        # The Website job then keeps the mark it set before the change, so filters leave the rows alone.
        with pytest.raises(CatalogRepairUnrecorded):
            worker._write_page_documents(SOURCE_ID, [], ["docs/page.md"])

    def test_a_wiki_page_write_raises_when_the_repair_mark_fails_too(self, failing_catalog, monkeypatch):
        def _unrecorded(source_id):
            raise CatalogRepairUnrecorded(f"Could not record that the catalog of source {source_id} is stale")

        monkeypatch.setattr(worker, "request_catalog_repair", _unrecorded)

        # The page's re-embed task then fails, so its retries write the row again.
        with pytest.raises(CatalogRepairUnrecorded):
            worker._write_wiki_page_document(SOURCE_ID, None, "guides/intro", 0)

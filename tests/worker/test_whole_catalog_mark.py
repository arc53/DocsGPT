"""A source whose index and catalog are written whole carries the stamp mark from that write on.

The stamp pass then has nothing to visit it for, and a path or date filter
runs in the store on the catalog's ids at once. A file-by-file sync leaves
the mark as it was.
"""

# The harness fixture is imported from the incremental sync tests and taken by name (F811).
# ruff: noqa: F811

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import patch

import pytest
from sqlalchemy import text

from docsgpt.parser.document_stamp import STAMP_VERSION
from docsgpt.retriever.filters import FILTERED_SEARCH, DocumentFilter, filter_scope
from docsgpt.storage.db.repositories.sources import SourcesRepository
from tests.worker.test_incremental_sync import harness  # noqa: F401 - the fixture is taken by name


def _mark(pg_conn, source_id):
    return pg_conn.execute(
        text("SELECT metadata -> 'documents_stamped' FROM sources WHERE id = CAST(:sid AS uuid)"),
        {"sid": source_id},
    ).scalar()


def _filter_reads(pg_conn):
    @contextmanager
    def _yield():
        yield pg_conn

    return patch("docsgpt.storage.db.session.db_readonly", _yield)


@pytest.mark.unit
class TestWholeCatalogWriteMarksTheSource:
    def test_a_full_sync_marks_the_source_finished_and_the_filter_runs_in_the_store(self, harness):
        harness.sync()

        mark = _mark(harness.pg, harness.source_id)
        assert (mark["version"], mark["done"], mark["legacy"]) == (STAMP_VERSION, True, 0)
        assert "writing" not in mark
        assert harness.source_id not in SourcesRepository(harness.pg).list_to_stamp(
            "documents_stamped", STAMP_VERSION, 100,
        )
        with _filter_reads(harness.pg):
            scope = filter_scope(
                DocumentFilter.parse(path_prefix="Docs/doc1"), harness.source_id, frozenset({FILTERED_SEARCH}),
            )
        assert scope.in_store is True and scope.legacy is False

    def test_a_file_by_file_sync_leaves_the_mark_as_it_was(self, harness):
        harness.sync()
        before = _mark(harness.pg, harness.source_id)
        harness.loader.files["id2"].update(version="v2", text="# Doc 2\n\nrewritten")

        assert harness.sync()["incremental"] is True

        assert _mark(harness.pg, harness.source_id) == before

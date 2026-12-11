"""A document's date filter and its date label read one rule, whether the filter runs on the catalog or on chunks."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from docsgpt.parser.document_stamp import plan_stamp
from docsgpt.retriever.filters import DocumentFilter, filter_scope
from docsgpt.retriever.labels import labels_from_metadata, origin_day
from docsgpt.storage.db.document_identity import records_from_chunks
from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository

IDENTITY = {"doc_id": "0c6f7d4e-6b1e-5b8e-9a51-6a3e0f1d2c3a", "doc_key": "a.md", "path": "a.md"}


def _catalog_day(record):
    """The day the catalog's date filter reads from a row: modified, else created, in UTC."""
    when = record.origin_modified_at or record.origin_created_at
    return when.date() if when is not None else None


@pytest.mark.unit
@pytest.mark.parametrize("dates", [
    {"updated_at": "2026-03-04T10:00:00Z"},
    {"last_modified": "Tue, 03 Feb 2026 23:30:00 GMT"},
    {"published_at": "2025-12-31T23:30:00-02:00"},
    {"created_at": "2025-06-01"},
    {"last_modified": "not a date", "created_at": "2025-06-01T00:00:00Z"},
    {"updated_at": "2026-03-04T10:00:00Z", "created_at": "2025-06-01T00:00:00Z"},
    {"origin_created_at": "2024-01-02T00:00:00+00:00", "updated_at": "2026-03-04T10:00:00Z"},
    {"origin_modified_at": "2024-05-06T00:00:00+00:00", "created_at": "2025-06-01T00:00:00Z"},
    {},
])
def test_a_documents_catalog_row_is_dated_as_its_label(dates):
    metadata = {**IDENTITY, **dates}
    (record,) = records_from_chunks([{"text": "Body.", "metadata": metadata}])
    assert _catalog_day(record) == origin_day(metadata)


@pytest.mark.unit
def test_an_older_loaders_date_keeps_its_meaning_in_the_row():
    (modified,) = records_from_chunks([{"text": "Body.", "metadata": {**IDENTITY, "updated_at": "2026-03-04"}}])
    (created,) = records_from_chunks([{"text": "Body.", "metadata": {**IDENTITY, "created_at": "2026-03-04"}}])
    assert (modified.origin_modified_at is not None, modified.origin_created_at) == (True, None)
    assert (created.origin_modified_at, created.origin_created_at is not None) == (None, True)


def test_a_stamped_legacy_linear_issue_stays_inside_the_date_filter_its_label_matches(pg_conn):
    source_id = str(uuid.uuid4())
    legacy = {
        "title": "ENG-1 Fix login", "source": "https://linear.app/acme/issue/ENG-1/fix-login",
        "file_path": "ENG/ENG-1.md", "linear_id": "abc123", "updated_at": "2026-03-04T10:00:00Z",
    }
    plan = plan_stamp(source_id, {"type": "linear"}, [{"doc_id": "c1", "text": "Login broke.", "metadata": legacy}])
    stamped = plan.updates["c1"]
    assert labels_from_metadata(stamped, "Login broke.", source_id)["date"] == "2026-03-04"

    sources = SourcesRepository(pg_conn)
    sources.create("Linear", source_id=source_id, user_id="u-filter", type="linear")
    SourceDocumentsRepository(pg_conn).upsert(source_id, plan.records)
    sources.set_metadata_key(source_id, "u-filter", "documents_stamped", {"version": 2, "done": True, "legacy": 0})

    @contextmanager
    def _readonly():
        yield pg_conn

    flt = DocumentFilter.parse(date_from="2026-03-01", date_to="2026-03-31")
    with patch("docsgpt.storage.db.session.db_readonly", _readonly):
        scope = filter_scope(flt, source_id, frozenset({"filtered_search"}))
    assert flt.matches(stamped)  # on chunk metadata, while the source is legacy or a sync runs
    assert scope.in_store and scope.keep(stamped)  # and through the catalog once it is stamped

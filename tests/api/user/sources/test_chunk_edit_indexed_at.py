"""Finding 17: a chunk's text edited through the chunk API is its document's text indexed again.

The citation reader warns "This passage changed after this answer" for an
edited passage; its document's "Indexed" date must then say the same.
"""

import datetime
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask
from sqlalchemy import text

from docsgpt.storage.db.document_identity import DocumentRecord
from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
from tests.api.user.sources.test_chunks import _patch_db, _seed_source

WHEN = datetime.datetime(2026, 11, 1, 9, 30, tzinfo=datetime.timezone.utc)
USER = "u-edit-indexed"


@pytest.fixture
def app():
    return Flask(__name__)


@pytest.fixture
def document(pg_conn):
    """A source with one catalogued document indexed at ``WHEN``."""
    src = _seed_source(pg_conn, user=USER)
    repo = SourceDocumentsRepository(pg_conn)
    repo.upsert(src["id"], [DocumentRecord(doc_key="guide.md", path="guide.md", content_hash="h1")])
    pg_conn.execute(text("UPDATE source_documents SET indexed_at = :t"), {"t": WHEN})
    return src, repo.get_by_key(src["id"], "guide.md")


def _put(app, pg_conn, src, metadata, body):
    from flask import request

    from docsgpt.api.user.sources.chunks import UpdateChunk

    store = MagicMock()
    store.get_chunks.return_value = [{"doc_id": "c1", "text": "old text", "metadata": dict(metadata)}]
    store.update_chunk.return_value = "c1"
    with _patch_db(pg_conn), patch(
        "docsgpt.api.user.sources.chunks.get_vector_store", return_value=store,
    ), app.test_request_context(
        "/api/update_chunk", method="PUT", json={"id": str(src["id"]), "chunk_id": "c1", **body},
    ):
        request.decoded_token = {"sub": USER}
        response = UpdateChunk().put()
    assert response.status_code == 200, response.json


def _indexed_at(pg_conn, src) -> datetime.datetime:
    value = SourceDocumentsRepository(pg_conn).get_by_key(src["id"], "guide.md")["indexed_at"]
    return datetime.datetime.fromisoformat(value)


def _tied(row) -> dict:
    return {"doc_id": row["id"], "doc_key": "guide.md", "path": "guide.md", "title": "guide.md"}


@pytest.mark.unit
class TestAnEditOfAChunksText:
    def test_moves_its_documents_index_date(self, app, pg_conn, document):
        src, row = document
        _put(app, pg_conn, src, _tied(row), {"text": "new text"})
        assert _indexed_at(pg_conn, src) > WHEN

    def test_of_a_chunk_added_by_hand_to_the_document_moves_it_too(self, app, pg_conn, document):
        src, row = document
        _put(app, pg_conn, src, {**_tied(row), "chunk_origin": "manual"}, {"text": "new text"})
        assert _indexed_at(pg_conn, src) > WHEN

    @pytest.mark.parametrize("body", [
        {"metadata": {"title": "Renamed"}},
        {"text": "old text", "metadata": {"title": "Renamed"}},
    ], ids=["title", "same-text"])
    def test_that_leaves_the_text_as_it_was_keeps_it(self, app, pg_conn, document, body):
        src, row = document
        _put(app, pg_conn, src, _tied(row), body)
        assert _indexed_at(pg_conn, src) == WHEN

    def test_of_a_chunk_naming_another_sources_document_changes_no_row(self, app, pg_conn, document):
        src, row = document
        other = _seed_source(pg_conn, user=USER, name="other")
        _put(app, pg_conn, other, _tied(row), {"text": "new text"})
        assert _indexed_at(pg_conn, src) == WHEN

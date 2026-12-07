"""``GET /api/sources/<id>/documents``: how a tree path finds its catalog row without listing the whole index."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from flask import Flask

from docsgpt.storage.db.document_identity import DocumentRecord
from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from tests.api.user.sources.test_source_documents import MODULE, OWNER, _get

SHA = "a" * 64


@pytest.fixture
def app():
    return Flask(__name__)


def _upload(pg_conn, **kwargs) -> str:
    """An upload source whose ``q3_report.pdf`` was sent as ``Q3 report.pdf``."""
    kwargs.setdefault("directory_structure", {
        "q3_report.pdf": {"type": "application/pdf", "size_bytes": 10, "token_count": 5, "sha256": SHA},
    })
    kwargs.setdefault("file_name_map", {"q3_report.pdf": "Q3 report.pdf"})
    return str(SourcesRepository(pg_conn).create("uploads", user_id=OWNER, type="local", **kwargs)["id"])


def _row(pg_conn, source_id: str, **fields) -> None:
    record = {"doc_key": "Q3 report.pdf", "path": "Q3 report.pdf", "filename": "Q3 report.pdf",
              "title": "Q3 report", "content_hash": SHA, **fields}
    SourceDocumentsRepository(pg_conn).upsert(source_id, [DocumentRecord(**record)])


def _no_store():
    """A vector store the route must not read."""
    return patch(f"{MODULE}.get_vector_store", side_effect=AssertionError("the whole index was listed"))


class TestUploadUnderAnotherName:
    def test_the_row_of_a_file_stored_under_another_name_is_found_without_listing_the_index(self, app, pg_conn):
        sid = _upload(pg_conn)
        _row(pg_conn, sid)
        with _no_store():
            response = _get(app, pg_conn, sid, "?path=q3_report.pdf")
        assert response.status_code == 200
        assert response.json["document"]["path"] == "Q3 report.pdf"
        assert response.json["unavailable"] is False

    def test_a_row_whose_content_is_another_files_is_not_taken(self, app, pg_conn):
        """The name a file was sent under is a guess for a file a later upload renamed; its hash settles it."""
        sid = _upload(pg_conn)
        _row(pg_conn, sid, content_hash="b" * 64)
        store = MagicMock()
        store.get_chunks.return_value = []
        with patch(f"{MODULE}.get_vector_store", return_value=store):
            response = _get(app, pg_conn, sid, "?path=q3_report.pdf")
        assert response.json["document"] is None
        store.get_chunks.assert_called_once()

    def test_a_connector_source_is_not_read_as_an_upload(self, app, pg_conn):
        sid = str(SourcesRepository(pg_conn).create(
            "drive", user_id=OWNER, type="connector:file",
            directory_structure={"q3_report.pdf": {"type": "application/pdf", "size_bytes": 1, "token_count": 1}},
            file_name_map={"q3_report.pdf": "Q3 report.pdf"},
        )["id"])
        _row(pg_conn, sid, content_hash=None)
        store = MagicMock()
        store.get_chunks.return_value = []
        with patch(f"{MODULE}.get_vector_store", return_value=store):
            assert _get(app, pg_conn, sid, "?path=q3_report.pdf").json["document"] is None


class TestASourceWithNoCatalog:
    @pytest.mark.parametrize("path", ["old.pdf", "guides/setup.md"])
    def test_a_source_with_no_rows_is_legacy_without_listing_the_index(self, app, pg_conn, path):
        """No row to find: listing every chunk for a ``doc_id`` could only end in none."""
        sid = str(SourcesRepository(pg_conn).create("legacy", user_id=OWNER)["id"])
        with _no_store():
            response = _get(app, pg_conn, sid, f"?path={path}")
        assert response.status_code == 200
        assert response.json["document"] is None and response.json["unavailable"] is False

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

    def test_a_row_at_the_path_whose_content_is_another_files_is_passed_over(self, app, pg_conn):
        """A later upload sent as ``my_report.md`` but stored as ``my_report-2.md`` owns that path in the catalog."""
        sid = _upload(
            pg_conn,
            directory_structure={
                "my_report.md": {"type": "text/markdown", "size_bytes": 1, "token_count": 1, "sha256": SHA},
                "my_report-2.md": {"type": "text/markdown", "size_bytes": 1, "token_count": 1, "sha256": "b" * 64},
            },
            file_name_map={"my_report.md": "my report.md", "my_report-2.md": "my_report.md"},
        )
        _row(pg_conn, sid, doc_key="my report.md", path="my report.md", filename="my report.md", title="First")
        _row(pg_conn, sid, doc_key="my_report.md", path="my_report.md", filename="my_report.md", title="Second",
             content_hash="b" * 64)
        with _no_store():
            first = _get(app, pg_conn, sid, "?path=my_report.md").json
            second = _get(app, pg_conn, sid, "?path=my_report-2.md").json
        assert (first["document"]["title"], first["shared_path"]) == ("First", False)
        assert second["document"]["title"] == "Second"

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


class TestTwoDocumentsAtOnePath:
    """Two Drive files of one name in one folder: two rows, one path."""

    def _two(self, pg_conn) -> tuple:
        sid = str(SourcesRepository(pg_conn).create("drive", user_id=OWNER, type="connector:file")["id"])
        repo = SourceDocumentsRepository(pg_conn)
        repo.upsert(sid, [
            DocumentRecord(doc_key="drive:A", path="Contracts/msa.pdf", filename="msa.pdf", title="MSA 2024"),
            DocumentRecord(doc_key="drive:B", path="Contracts/msa.pdf", filename="msa.pdf", title="MSA 2025"),
        ])
        return sid, str(repo.get_by_key(sid, "drive:A")["id"]), str(repo.get_by_key(sid, "drive:B")["id"])

    def test_the_chunks_document_id_picks_its_row(self, app, pg_conn):
        sid, _first, second = self._two(pg_conn)
        with _no_store():
            body = _get(app, pg_conn, sid, f"?path=Contracts/msa.pdf&doc_id={second}").json
        assert body["document"]["id"] == second and body["document"]["title"] == "MSA 2025"
        assert body["shared_path"] is False

    def test_the_path_alone_says_several_documents_share_it(self, app, pg_conn):
        sid, first, _second = self._two(pg_conn)
        body = _get(app, pg_conn, sid, "?path=Contracts/msa.pdf").json
        assert body["document"]["id"] == first
        assert body["shared_path"] is True

    def test_one_document_at_its_path_is_not_shared(self, app, pg_conn):
        sid = _upload(pg_conn)
        _row(pg_conn, sid, doc_key="q3_report.pdf", path="q3_report.pdf")
        assert _get(app, pg_conn, sid, "?path=q3_report.pdf").json["shared_path"] is False

    @pytest.mark.parametrize("doc_id", ["not-a-uuid", "00000000-0000-0000-0000-000000000000"])
    def test_an_unknown_or_malformed_document_id_falls_back_to_the_path(self, app, pg_conn, doc_id):
        sid, first, _second = self._two(pg_conn)
        body = _get(app, pg_conn, sid, f"?path=Contracts/msa.pdf&doc_id={doc_id}").json
        assert body["document"]["id"] == first and body["shared_path"] is True

    def test_another_sources_document_id_is_not_read(self, app, pg_conn):
        sid, _first, _second = self._two(pg_conn)
        other, _a, other_doc = self._two(pg_conn)
        body = _get(app, pg_conn, sid, f"?path=Contracts/msa.pdf&doc_id={other_doc}").json
        assert body["document"]["id"] != other_doc

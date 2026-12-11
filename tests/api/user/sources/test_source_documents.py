"""``GET /api/sources/<id>/documents?path=``: one document's catalog row, allowlisted, for the details panel."""

from __future__ import annotations

import datetime
import json
import uuid
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask
from sqlalchemy import text

from docsgpt.storage.db.document_identity import DocumentRecord
from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository

OWNER = "u-docs-owner"
VIEWER = "u-docs-viewer"
STRANGER = "u-docs-stranger"
MODULE = "docsgpt.api.user.sources.documents"
SECRET = "sk-SECRET-do-not-leak"
FONTS = "1 composite (Type0) font(s) carry no ToUnicode map; extracted text may silently omit glyphs"


@pytest.fixture
def app():
    return Flask(__name__)


@contextmanager
def _patch_db(conn):
    @contextmanager
    def _yield():
        yield conn

    with patch(f"{MODULE}.db_readonly", _yield):
        yield


def _get(app, pg_conn, source_id: str, query: str, user: str = OWNER):
    from docsgpt.api.user.sources.documents import SourceDocument

    with _patch_db(pg_conn), app.test_request_context(f"/api/sources/{source_id}/documents{query}"):
        from flask import request

        request.decoded_token = {"sub": user} if user else None
        return SourceDocument().get(source_id)


def _source(pg_conn, **kwargs) -> str:
    kwargs.setdefault("remote_data", {"provider": "google_drive", "refresh_token": SECRET, "client_secret": SECRET})
    return str(SourcesRepository(pg_conn).create("drive", user_id=OWNER, **kwargs)["id"])


def _catalog(pg_conn, source_id: str, **fields) -> None:
    record = {
        "doc_key": "drive:1Qe7",
        "path": "Contracts/msa.pdf",
        "filename": "msa.pdf",
        "title": "Master Services Agreement",
        "url": "https://drive.google.com/file/d/1Qe7/view",
        "upstream_id": "1Qe7",
        "media_type": "application/pdf",
        "version": "17",
        "origin_created_at": datetime.datetime(2026, 2, 3, 9, 14, tzinfo=datetime.timezone.utc),
        "origin_modified_at": datetime.datetime(2026, 11, 14, 16, 2, tzinfo=datetime.timezone.utc),
        "author": "Lena Fischer",
        "fetched_at": datetime.datetime(2026, 12, 6, 6, 0, tzinfo=datetime.timezone.utc),
        "parse": {
            "engine": "anydoc",
            "engine_version": "0.2.4",
            "settings": "f" * 64,
            "parsed_at": "2026-11-14T18:05:00+00:00",
            "duration_ms": 4200,
            "pages": 18,
            "warnings": [FONTS, "Something the code doesn't know"],
            "partial": True,
            "ocr": {"pages": 2, "pages_failed": 1, "requests": 2, "prompt_tokens": 900, "api_key": SECRET},
            "credentials": SECRET,
        },
        **fields,
    }
    SourceDocumentsRepository(pg_conn).upsert(source_id, [DocumentRecord(**record)])
    # Nothing writes ``custom`` yet; a future writer must still not leak through this route.
    pg_conn.execute(
        text("UPDATE source_documents SET custom = CAST(:custom AS jsonb) WHERE source_id = CAST(:sid AS uuid)"),
        {"custom": json.dumps({"connector": {"token": SECRET}}), "sid": source_id},
    )


class TestTheRow:
    def test_returns_the_allowlisted_row_at_the_path(self, app, pg_conn):
        sid = _source(pg_conn)
        _catalog(pg_conn, sid)
        response = _get(app, pg_conn, sid, "?path=Contracts/msa.pdf")
        assert response.status_code == 200
        document = response.json["document"]
        assert set(document) == {
            "id", "title", "filename", "path", "url", "media_type", "upstream_id", "version",
            "origin_created_at", "origin_modified_at", "author", "fetched_at", "indexed_at", "parse",
        }
        assert document["title"] == "Master Services Agreement"
        assert document["url"] == "https://drive.google.com/file/d/1Qe7/view"
        assert document["origin_created_at"].startswith("2026-02-03")
        assert document["indexed_at"]
        assert response.json["fetch_failure"] is None

    def test_the_parse_record_is_allowlisted_and_its_warnings_carry_codes(self, app, pg_conn):
        sid = _source(pg_conn)
        _catalog(pg_conn, sid)
        parse = _get(app, pg_conn, sid, "?path=Contracts/msa.pdf").json["document"]["parse"]
        assert set(parse) == {"engine", "engine_version", "parsed_at", "duration_ms", "pages", "partial", "ocr",
                              "warnings"}
        assert parse["ocr"] == {"pages": 2, "pages_failed": 1}
        assert parse["warnings"] == [
            {"code": "pdf_fonts_without_tounicode", "count": 1, "message": FONTS},
            {"code": None, "message": "Something the code doesn't know"},
        ]

    def test_no_credential_ever_leaves(self, app, pg_conn):
        """``remote_data``, ``custom``, unknown parse keys and the chunk's origin object never reach the reply."""
        sid = _source(pg_conn)
        _catalog(pg_conn, sid)
        chunk = {"text": "x", "metadata": {"path": "Contracts/msa.pdf", "origin": {"token": SECRET}}}
        store = MagicMock()
        store.get_chunks.return_value = [chunk]
        with patch(f"{MODULE}.get_vector_store", return_value=store):
            for query in ("?path=Contracts/msa.pdf", "?path=elsewhere.pdf"):
                body = _get(app, pg_conn, sid, query).get_data(as_text=True)
                assert SECRET not in body
                assert "remote_data" not in body and "custom" not in body and "origin\"" not in body

    @pytest.mark.parametrize(
        "url, expected",
        [
            ("https://user:pass@example.com/a?b=1", "https://example.com/a?b=1"),
            ("javascript:alert(1)", None),
            ("ftp://example.com/x", None),
            ("HTTPS://example.com:8443/a", "https://example.com:8443/a"),
            ("https://example.com:99999/a", None),
        ],
    )
    def test_a_link_is_web_only_and_without_credentials(self, app, pg_conn, url, expected):
        sid = _source(pg_conn)
        _catalog(pg_conn, sid, url=url)
        assert _get(app, pg_conn, sid, "?path=Contracts/msa.pdf").json["document"]["url"] == expected

    def test_a_row_without_a_parse_record_has_none(self, app, pg_conn):
        sid = _source(pg_conn)
        _catalog(pg_conn, sid, parse=None)
        assert _get(app, pg_conn, sid, "?path=Contracts/msa.pdf").json["document"]["parse"] is None

    def test_a_catalog_that_cannot_be_read_is_400(self, app, pg_conn):
        sid = _source(pg_conn)
        with patch.object(SourceDocumentsRepository, "rows_at_path", side_effect=RuntimeError("down")):
            response = _get(app, pg_conn, sid, "?path=Contracts/msa.pdf")
        assert response.status_code == 400 and response.json == {"success": False}

    def test_a_tree_path_its_row_does_not_spell_is_found_through_its_chunks(self, app, pg_conn):
        """An upload's tree names the stored file; its row names the file as uploaded."""
        sid = _source(pg_conn)
        _catalog(pg_conn, sid, doc_key="Q3 report.pdf", path="Q3 report.pdf", url=None)
        doc_id = str(SourceDocumentsRepository(pg_conn).get_by_key(sid, "Q3 report.pdf")["id"])
        store = MagicMock()
        store.get_chunks.return_value = [
            {"text": "x", "metadata": {"source": "inputs/u/q3_report.pdf", "doc_id": doc_id}},
        ]
        with patch(f"{MODULE}.get_vector_store", return_value=store):
            document = _get(app, pg_conn, sid, "?path=q3_report.pdf").json["document"]
        assert document["path"] == "Q3 report.pdf"

    def test_a_legacy_document_has_no_row(self, app, pg_conn):
        sid = _source(pg_conn)
        store = MagicMock()
        store.get_chunks.return_value = [{"text": "x", "metadata": {"source": "old.pdf"}}]
        with patch(f"{MODULE}.get_vector_store", return_value=store):
            response = _get(app, pg_conn, sid, "?path=old.pdf")
        assert response.status_code == 200
        assert response.json["document"] is None

    def test_a_legacy_document_is_not_unavailable(self, app, pg_conn):
        """A lookup that completed and found no row: the panel says the file predates document details."""
        sid = _source(pg_conn)
        store = MagicMock()
        store.get_chunks.return_value = []
        with patch(f"{MODULE}.get_vector_store", return_value=store):
            response = _get(app, pg_conn, sid, "?path=old.pdf")
        assert response.json["document"] is None and response.json["unavailable"] is False

    def test_a_found_row_is_not_unavailable(self, app, pg_conn):
        sid = _source(pg_conn)
        _catalog(pg_conn, sid)
        assert _get(app, pg_conn, sid, "?path=Contracts/msa.pdf").json["unavailable"] is False

    def test_a_store_that_fails_says_the_details_are_unavailable(self, app, pg_conn):
        """A failed lookup is not a legacy file: the panel must not say the file predates document details."""
        sid = _source(pg_conn)
        # Another file's row: a source with none is never listed (``test_source_document_lookup.py``).
        _catalog(pg_conn, sid)
        with patch(f"{MODULE}.get_vector_store", side_effect=RuntimeError("down")):
            response = _get(app, pg_conn, sid, "?path=old.pdf")
        assert response.status_code == 200 and response.json["document"] is None
        assert response.json["unavailable"] is True

    @pytest.mark.parametrize("store_path", [
        "docsgpt.vectorstore.pgvector.PGVectorStore",
        "docsgpt.vectorstore.qdrant.QdrantStore",
    ])
    def test_a_chunk_listing_that_fails_says_the_details_are_unavailable(self, app, pg_conn, store_path):
        """A store whose lenient ``get_chunks`` answers ``[]`` on an error must not read as a legacy file."""
        module_name, class_name = store_path.rsplit(".", 1)
        store_class = getattr(__import__(module_name, fromlist=[class_name]), class_name)
        store = object.__new__(store_class)
        sid = _source(pg_conn)
        _catalog(pg_conn, sid)
        with patch.object(store_class, "_scan_chunks", side_effect=RuntimeError("down")), \
                patch(f"{MODULE}.get_vector_store", return_value=store):
            response = _get(app, pg_conn, sid, "?path=old.pdf")
        assert response.status_code == 200 and response.json["document"] is None
        assert response.json["unavailable"] is True


class TestTreePathToRow:
    """An upload's tree names stored files; a root ``Q3 report.md`` is stored as ``Q3_report.md``."""

    def _rows(self, pg_conn, sid):
        _catalog(pg_conn, sid, doc_key="Q3 report.md", path="Q3 report.md", filename="Q3 report.md", url=None)
        _catalog(pg_conn, sid, doc_key="guides/Q3_report.md", path="guides/Q3_report.md", filename="Q3_report.md",
                 title="Guide", url=None)
        repo = SourceDocumentsRepository(pg_conn)
        return str(repo.get_by_key(sid, "Q3 report.md")["id"]), str(repo.get_by_key(sid, "guides/Q3_report.md")["id"])

    def _path_of(self, app, pg_conn, sid, chunks, path="Q3_report.md"):
        store = MagicMock()
        store.get_chunks.return_value = chunks
        with patch(f"{MODULE}.get_vector_store", return_value=store):
            response = _get(app, pg_conn, sid, f"?path={path}")
        document = response.json["document"]
        return document["path"] if document else None

    def test_the_file_itself_wins_over_a_nested_file_listed_first(self, app, pg_conn):
        sid = _source(pg_conn)
        root, nested = self._rows(pg_conn, sid)
        chunks = [
            {"text": "n", "metadata": {"source": "guides/Q3_report.md", "path": "guides/Q3_report.md",
                                       "doc_id": nested}},
            {"text": "r", "metadata": {"source": "Q3_report.md", "path": "Q3 report.md", "doc_id": root}},
        ]
        assert self._path_of(app, pg_conn, sid, chunks) == "Q3 report.md"

    def test_two_documents_that_only_end_with_the_path_name_none(self, app, pg_conn):
        sid = _source(pg_conn)
        root, nested = self._rows(pg_conn, sid)
        chunks = [
            {"text": "n", "metadata": {"source": "inputs/u/guides/Q3_report.md", "doc_id": nested}},
            {"text": "r", "metadata": {"source": "inputs/u/Q3_report.md", "doc_id": root}},
        ]
        assert self._path_of(app, pg_conn, sid, chunks) is None

    def test_one_document_that_ends_with_the_path_is_found(self, app, pg_conn):
        sid = _source(pg_conn)
        root, nested = self._rows(pg_conn, sid)
        chunks = [
            {"text": "r", "metadata": {"source": "inputs/u/Q3_report.md", "doc_id": root}},
            {"text": "r2", "metadata": {"source": "inputs/u/Q3_report.md", "doc_id": root}},
        ]
        assert self._path_of(app, pg_conn, sid, chunks) == "Q3 report.md"

    def test_a_nested_file_with_a_relative_path_is_never_a_root_file_of_its_name(self, app, pg_conn):
        """Only a legacy storage path or an unstamped chunk is matched by its end."""
        sid = _source(pg_conn)
        _root, nested = self._rows(pg_conn, sid)
        chunks = [
            {"text": "n", "metadata": {"source": "guides/Q3_report.md", "path": "guides/Q3_report.md",
                                       "doc_id": nested}},
        ]
        assert self._path_of(app, pg_conn, sid, chunks) is None

    def test_a_nested_file_listed_after_the_file_itself_is_passed_over(self, app, pg_conn):
        sid = _source(pg_conn)
        root, nested = self._rows(pg_conn, sid)
        chunks = [
            {"text": "r", "metadata": {"source": "Q3_report.md", "path": "Q3 report.md", "doc_id": root}},
            {"text": "n", "metadata": {"source": "guides/Q3_report.md", "doc_id": nested}},
        ]
        assert self._path_of(app, pg_conn, sid, chunks) == "Q3 report.md"

    def test_a_chunk_whose_path_names_the_file_wins_and_other_files_are_ignored(self, app, pg_conn):
        sid = _source(pg_conn)
        root, nested = self._rows(pg_conn, sid)
        chunks = [
            {"text": "o", "metadata": {"source": "other.md", "doc_id": nested}},
            {"text": "n", "metadata": {"source": "guides/Q3_report.md", "doc_id": nested}},
            {"text": "r", "metadata": {"source": "inputs/u/upload.bin", "path": "Q3_report.md", "doc_id": root}},
        ]
        assert self._path_of(app, pg_conn, sid, chunks) == "Q3 report.md"

    def test_a_remote_chunk_keyed_by_its_title_wins_over_a_nested_file(self, app, pg_conn):
        sid = _source(pg_conn)
        root, nested = self._rows(pg_conn, sid)
        chunks = [
            {"text": "n", "metadata": {"source": "guides/Q3_report.md", "doc_id": nested}},
            {"text": "r", "metadata": {"source": "https://example.com/q3", "title": "Q3_report.md", "doc_id": root}},
        ]
        assert self._path_of(app, pg_conn, sid, chunks) == "Q3 report.md"


class TestFetchFailures:
    def test_the_rows_failures_are_returned_with_stale(self, app, pg_conn):
        sid = _source(pg_conn)
        _catalog(pg_conn, sid)
        since = datetime.datetime(2026, 11, 28, tzinfo=datetime.timezone.utc)
        SourceDocumentsRepository(pg_conn).record_fetch_failures(
            sid, {"Contracts/msa.pdf": (6, "403 Forbidden", since)}
        )
        failure = _get(app, pg_conn, sid, "?path=Contracts/msa.pdf").json["fetch_failure"]
        assert failure["failures"] == 6 and failure["error"] == "403 Forbidden" and failure["stale"] is True
        assert failure["since"].startswith("2026-11-28")

    def test_a_file_without_a_row_reads_the_sources_own_count(self, app, pg_conn):
        sid = _source(pg_conn, metadata={
            "fetch_failures": {"old.pdf": {"failures": 2, "error": "Timeout", "since": "2026-12-01T00:00:00+00:00"}},
        })
        with patch(f"{MODULE}.get_vector_store", side_effect=RuntimeError("down")):
            failure = _get(app, pg_conn, sid, "?path=old.pdf").json["fetch_failure"]
        assert failure == {"failures": 2, "error": "Timeout", "since": "2026-12-01T00:00:00+00:00", "stale": False}


class TestAccess:
    def _shared(self, pg_conn) -> str:
        from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
        from docsgpt.storage.db.repositories.team_resource_grants import TeamResourceGrantsRepository
        from docsgpt.storage.db.repositories.teams import TeamsRepository

        sid = _source(pg_conn)
        team = TeamsRepository(pg_conn).create("T", f"t-{uuid.uuid4().hex[:8]}", OWNER)
        TeamMembersRepository(pg_conn).add_member(team["id"], VIEWER, role="team_member")
        TeamResourceGrantsRepository(pg_conn).grant(
            team["id"], "source", sid, owner_id=OWNER, granted_by=OWNER, access_level="viewer",
        )
        return sid

    def test_a_viewer_of_a_shared_source_reads_it(self, app, pg_conn):
        sid = self._shared(pg_conn)
        _catalog(pg_conn, sid)
        response = _get(app, pg_conn, sid, "?path=Contracts/msa.pdf", user=VIEWER)
        assert response.status_code == 200 and response.json["document"]["title"] == "Master Services Agreement"

    def test_a_stranger_gets_404(self, app, pg_conn):
        sid = self._shared(pg_conn)
        _catalog(pg_conn, sid)
        assert _get(app, pg_conn, sid, "?path=Contracts/msa.pdf", user=STRANGER).status_code == 404

    def test_no_token_is_401(self, app, pg_conn):
        assert _get(app, pg_conn, str(uuid.uuid4()), "?path=a.pdf", user="").status_code == 401

    @pytest.mark.parametrize("query", ["", "?path=", "?path=" + "a" * 5000])
    def test_a_missing_or_overlong_path_is_400(self, app, pg_conn, query):
        sid = _source(pg_conn)
        assert _get(app, pg_conn, sid, query).status_code == 400

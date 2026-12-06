"""Document filters (D28): parsing, the chunk-metadata predicate and the catalog lookup."""

from __future__ import annotations

import datetime
import uuid
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from docsgpt.retriever.filters import DocumentFilter, chunk_path, filter_scope, resolve_document_ids
from docsgpt.storage.db.document_identity import DocumentRecord, document_id
from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository

DOC = "0c6f7d4e-6b1e-5b8e-9a51-6a3e0f1d2c3a"


@pytest.mark.unit
class TestParse:
    def test_an_empty_filter_narrows_nothing(self):
        assert not DocumentFilter.parse().active
        assert not DocumentFilter.parse(doc_ids=[], path_prefix="  ", date_from="").active

    def test_document_ids_are_canonical_uuids(self):
        flt = DocumentFilter.parse(doc_ids=[DOC.upper()])
        assert flt.doc_ids == {DOC} and flt.active and not flt.needs_catalog
        assert DocumentFilter.parse(doc_ids=DOC).doc_ids == {DOC}

    @pytest.mark.parametrize("kwargs, message", [
        ({"doc_ids": ["not-an-id"]}, "doc_ids"),
        ({"date_from": "last week"}, "date_from"),
        ({"date_to": "2026-13-01"}, "date_to"),
        ({"date_from": "2026-03-01", "date_to": "2026-01-01"}, "after"),
        ({"path_prefix": 5}, "path_prefix"),
    ])
    def test_a_malformed_argument_says_which(self, kwargs, message):
        with pytest.raises(ValueError, match=message):
            DocumentFilter.parse(**kwargs)

    def test_a_path_is_normalised_and_a_trailing_slash_names_a_folder(self):
        assert DocumentFilter.parse(path_prefix="/docs\\setup").path_prefix == "docs/setup"
        assert DocumentFilter.parse(path_prefix="docs/setup/").path_prefix == "docs/setup/"

    def test_dates(self):
        flt = DocumentFilter.parse(date_from="2026-01-01", date_to="2026-03-31T23:00:00Z")
        assert (flt.date_from, flt.date_to) == (datetime.date(2026, 1, 1), datetime.date(2026, 3, 31))
        assert flt.needs_catalog
        assert flt.describe() == "dated 2026-01-01 to 2026-03-31"


@pytest.mark.unit
class TestMatches:
    @pytest.mark.parametrize("prefix, path, expected", [
        ("docs/", "docs/setup.md", True),
        ("docs/", "docs-old/setup.md", False),
        ("docs", "docs-old/setup.md", True),
        ("Docs/Set", "docs/setup.md", True),
        ("src/", "docs/src/a.py", False),
    ])
    def test_path_prefix(self, prefix, path, expected):
        assert DocumentFilter.parse(path_prefix=prefix).matches({"path": path}) is expected

    @pytest.mark.parametrize("metadata, path", [
        ({"path": "a/b.md", "source": "stored/x.md"}, "a/b.md"),
        ({"file_path": "pages/install.md", "source": "https://x.test/install"}, "pages/install.md"),
        ({"key": "reports/q1.pdf", "source": "s3://bucket/reports/q1.pdf"}, "reports/q1.pdf"),
        ({"source": "/guide/intro.md"}, "guide/intro.md"),
        ({"source": "https://x.test/a"}, ""),
    ])
    def test_a_chunks_path_reads_legacy_keys(self, metadata, path):
        assert chunk_path(metadata) == path

    def test_document_ids(self):
        flt = DocumentFilter.parse(doc_ids=[DOC])
        assert flt.matches({"doc_id": DOC}) and not flt.matches({"doc_id": str(uuid.uuid4())})
        assert not flt.matches({})

    def test_a_date_range_is_inclusive_and_an_undated_document_never_matches(self):
        flt = DocumentFilter.parse(date_from="2026-01-01", date_to="2026-01-31")
        assert flt.matches({"origin_modified_at": "2026-01-31T22:00:00+00:00"})
        assert flt.matches({"origin_created_at": "2026-01-01"})
        assert not flt.matches({"origin_modified_at": "2026-02-01T00:00:00Z"})
        assert not flt.matches({"title": "undated"})


def _db(conn):
    @contextmanager
    def _yield():
        yield conn

    return patch("docsgpt.storage.db.session.db_readonly", _yield)


def _source(conn, docs, *, legacy=None):
    """A source with ``docs`` in its catalog; ``legacy`` = what its finished stamp pass left (None: not run)."""
    source_id = str(uuid.uuid4())
    sources = SourcesRepository(conn)
    sources.create("Handbook", source_id=source_id, user_id="u-filter", type="local")
    SourceDocumentsRepository(conn).upsert(source_id, docs)
    if legacy is not None:
        mark = {"version": 2, "done": True, "legacy": legacy}
        sources.set_metadata_key(source_id, "u-filter", "documents_stamped", mark)
    return source_id


def _at(day: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(f"{day}T12:00:00+00:00")


class TestCatalogLookup:
    def test_a_path_resolves_to_the_documents_under_it(self, pg_conn):
        source_id = _source(pg_conn, [
            DocumentRecord("docs/setup/install.md", path="docs/setup/install.md"),
            DocumentRecord("docs/setup/upgrade.md", path="docs/setup/upgrade.md"),
            DocumentRecord("docs/faq.md", path="docs/faq.md"),
            DocumentRecord("docs_100%/x.md", path="docs_100%/x.md"),
        ])
        with _db(pg_conn):
            found = resolve_document_ids(source_id, DocumentFilter.parse(path_prefix="Docs/Setup/"))
            literal = resolve_document_ids(source_id, DocumentFilter.parse(path_prefix="docs_100%"))
        assert found == {str(document_id(source_id, key)) for key in ("docs/setup/install.md", "docs/setup/upgrade.md")}
        # ``%`` and ``_`` are the path's own characters, not wildcards.
        assert literal == {str(document_id(source_id, "docs_100%/x.md"))}

    def test_dates_and_ids_combine(self, pg_conn):
        source_id = _source(pg_conn, [
            DocumentRecord("a.md", path="a.md", origin_modified_at=_at("2026-01-10")),
            DocumentRecord("b.md", path="b.md", origin_created_at=_at("2026-02-10")),
            DocumentRecord("c.md", path="c.md"),
        ])
        a, b = (str(document_id(source_id, key)) for key in ("a.md", "b.md"))
        with _db(pg_conn):
            january = resolve_document_ids(source_id, DocumentFilter.parse(date_to="2026-01-31"))
            since = resolve_document_ids(source_id, DocumentFilter.parse(date_from="2026-01-01"))
            narrowed = resolve_document_ids(source_id, DocumentFilter.parse(doc_ids=[b], date_from="2026-01-01"))
        assert (january, since, narrowed) == ({a}, {a, b}, {b})

    def test_a_source_without_a_catalog_reads_chunk_metadata(self, pg_conn):
        source_id = _source(pg_conn, [])
        with _db(pg_conn):
            assert resolve_document_ids(source_id, DocumentFilter.parse(path_prefix="docs/")) is None
            scope = filter_scope(DocumentFilter.parse(path_prefix="docs/"), source_id, frozenset({"filtered_search"}))
        assert scope.doc_ids is None and not scope.in_store
        assert scope.keep({"source": "docs/a.md"}) and not scope.keep({"source": "src/a.py"})

    def test_a_failed_lookup_reads_chunk_metadata(self):
        with patch("docsgpt.storage.db.session.db_readonly", side_effect=RuntimeError("down")):
            assert resolve_document_ids(str(uuid.uuid4()), DocumentFilter.parse(path_prefix="docs/")) is None

    def test_the_scope_asks_the_store_what_it_can_filter(self, pg_conn):
        source_id = _source(pg_conn, [DocumentRecord("docs/a.md", path="docs/a.md")], legacy=0)

        capable_store = frozenset({"filtered_search", "keyed_lookup"})
        with _db(pg_conn):
            capable = filter_scope(DocumentFilter.parse(path_prefix="docs/"), source_id, capable_store)
            basic = filter_scope(DocumentFilter.parse(path_prefix="docs/"), source_id, frozenset())
        wanted = {str(document_id(source_id, "docs/a.md"))}
        assert (capable.doc_ids, capable.in_store) == (wanted, True)
        assert (basic.doc_ids, basic.in_store) == (wanted, False)
        assert basic.keep({"doc_id": next(iter(wanted))}) and not basic.keep({"path": "docs/a.md"})
        # Ids alone need no catalog.
        assert filter_scope(DocumentFilter.parse(doc_ids=[DOC]), "not-a-uuid", capable_store).doc_ids == {DOC}

    def test_a_store_that_declares_nothing_readable_filters_after(self):
        from unittest.mock import Mock

        from docsgpt.retriever.filters import store_capabilities

        assert store_capabilities(Mock()) == frozenset()
        assert store_capabilities(object()) == frozenset()


class TestPartlyCatalogedSource:
    """One catalog row does not mean every chunk has document identity."""

    def test_a_legacy_chunk_still_matches_a_path_filter(self, pg_conn):
        # Like the stamp pass leaving ``Team/stray.txt`` legacy next to two stamped Drive files.
        source_id = _source(pg_conn, [DocumentRecord("drive-1", path="Team/plan.docx")])
        flt = DocumentFilter.parse(path_prefix="Team/stray")
        with _db(pg_conn):
            basic = filter_scope(flt, source_id, frozenset())
            capable = filter_scope(flt, source_id, frozenset({"filtered_search"}))
        assert not basic.empty and basic.keep({"source": "Team/stray.txt"})
        # A capable store can't filter a chunk without doc_id in its search: the filter runs after.
        assert not capable.empty and not capable.in_store and capable.legacy

    def test_a_folder_filter_keeps_stamped_and_legacy_chunks(self, pg_conn):
        source_id = _source(pg_conn, [DocumentRecord("drive-1", path="Team/plan.docx")])
        stamped = str(document_id(source_id, "drive-1"))
        with _db(pg_conn):
            scope = filter_scope(DocumentFilter.parse(path_prefix="Team/"), source_id, frozenset())
        assert scope.keep({"doc_id": stamped, "path": "Team/plan.docx"})
        assert scope.keep({"source": "Team/stray.txt"})
        assert not scope.keep({"source": "Other/x.txt"})
        # A stamped chunk is judged by its row, a hand-added one never by its own path.
        assert not scope.keep({"doc_id": DOC, "path": "Team/other.md"})
        assert not scope.keep({"path": "Team/notes.md", "chunk_origin": "manual"})

    def test_a_stamp_pass_that_left_legacy_chunks_keeps_the_fallback(self, pg_conn):
        source_id = _source(pg_conn, [DocumentRecord("drive-1", path="Team/plan.docx")], legacy=3)
        with _db(pg_conn):
            scope = filter_scope(DocumentFilter.parse(path_prefix="Team/"), source_id, frozenset({"filtered_search"}))
        assert (scope.in_store, scope.legacy) == (False, True)

    def test_a_source_without_legacy_chunks_filters_in_the_store_and_can_be_empty(self, pg_conn):
        source_id = _source(pg_conn, [DocumentRecord("drive-1", path="Team/plan.docx")], legacy=0)
        with _db(pg_conn):
            scope = filter_scope(DocumentFilter.parse(path_prefix="Team/"), source_id, frozenset({"filtered_search"}))
            none = filter_scope(DocumentFilter.parse(path_prefix="Other/"), source_id, frozenset({"filtered_search"}))
        assert (scope.in_store, scope.legacy) == (True, False)
        assert not scope.keep({"source": "Team/stray.txt"})
        assert none.empty

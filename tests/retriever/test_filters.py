"""Document filters (D28): parsing, the chunk-metadata predicate and the catalog lookup."""

from __future__ import annotations

import datetime
import json
import uuid
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from sqlalchemy import text

from docsgpt.retriever.filters import (
    MAX_NAME_DOCUMENTS,
    NAME_SEPARATORS,
    DocumentFilter,
    chunk_path,
    filter_scope,
    lookup_documents,
    name_clause,
    name_candidates,
    name_has_words,
    name_terms,
    name_text_sql,
    name_words,
    normalize_name,
    resolve_document_ids,
)
from docsgpt.retriever.catalogue import load_rows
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
        ({"name_contains": 5}, "name_contains must be text"),
        ({"name_contains": "x" * 201}, "200 characters"),
        ({"name_contains": "a b c d e f g h i"}, "8 words"),
        ({"name_contains": "-- .. // %"}, "letter or a digit"),
        ({"name_contains": "_"}, "letter or a digit"),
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

    @pytest.mark.parametrize("field", ["date_from", "date_to"])
    @pytest.mark.parametrize("value", [
        "2026-03-01garbage",
        "2026-03-01T",
        "2026-03-01x12:00:00",
        "2026-02-30",
        "2026-03-01T25:00:00",
        "2026-03-01T12:60:00Z",
        "2026-03-01T12:00:00+01:99",
        "2026-03-01T12:00:00Zjunk",
        "20260301xx",
        "20260301T1",
        123,
        False,
        [],
        {},
    ])
    def test_invalid_dates_are_rejected(self, field, value):
        with pytest.raises(ValueError, match=field):
            DocumentFilter.parse(**{field: value})

    @pytest.mark.parametrize(("value", "expected"), [
        ("2026-03-01", datetime.date(2026, 3, 1)),
        ("20260301", datetime.date(2026, 3, 1)),
        ("20260301T123000Z", datetime.date(2026, 3, 1)),
        ("2026-W09", datetime.date(2026, 2, 23)),
        ("2026-W09-7T12:00:00Z", datetime.date(2026, 3, 1)),
        ("2026W097T120000Z", datetime.date(2026, 3, 1)),
        ("2026-03-01t12:00:00+01:30:45.123456", datetime.date(2026, 3, 1)),
        (" 2026-03-01T23:00:00Z ", datetime.date(2026, 3, 1)),
        ("2026-03-01T00:30:00+14:00", datetime.date(2026, 3, 1)),
        ("2026-03-01T00:30:00+0530", datetime.date(2026, 3, 1)),
        ("2026-03-01T23:30:00-05:00", datetime.date(2026, 3, 1)),
        ("2026-03-01 12:30:45.123", datetime.date(2026, 3, 1)),
        (datetime.date(2026, 3, 1), datetime.date(2026, 3, 1)),
        (datetime.datetime(2026, 3, 1, 0, 30, tzinfo=datetime.timezone(datetime.timedelta(hours=14))),
         datetime.date(2026, 3, 1)),
        (None, None),
        ("  ", None),
    ])
    def test_supported_dates_keep_their_calendar_day(self, value, expected):
        flt = DocumentFilter.parse(date_from=value, date_to=value)
        assert (flt.date_from, flt.date_to) == (expected, expected)

    def test_a_name_is_trimmed_and_read_from_the_catalog(self):
        flt = DocumentFilter.parse(name_contains="  X1241241 ")
        assert flt.name_contains == "X1241241" and flt.name_words == ("x1241241",)
        assert flt.active and flt.needs_catalog
        assert flt.describe() == "named 'X1241241'"
        assert not DocumentFilter.parse(name_contains="   ").active

    def test_a_name_is_described_with_the_other_parts(self):
        flt = DocumentFilter.parse(doc_ids=[DOC], name_contains="KD-4410 manual", path_prefix="src/")
        assert flt.describe() == "in the 1 given document named 'KD-4410 manual' in path 'src/'"

    def test_a_name_of_the_limit_is_accepted(self):
        assert DocumentFilter.parse(name_contains="x" * 200).active
        assert DocumentFilter.parse(name_contains="a b c d e f g h").name_words == tuple("abcdefgh")
        # A word that is only punctuation is dropped, so it does not count as a ninth.
        assert DocumentFilter.parse(name_contains="a b c d e f g h --").name_words == tuple("abcdefgh")


@pytest.mark.unit
class TestNameRule:
    """D41: lowercase, separators removed on both sides, every word found, never across two fields."""

    def test_the_separators_are_the_six_the_rule_names(self):
        assert sorted(NAME_SEPARATORS) == sorted(" -_./\\")

    def test_normalising_lowercases_and_removes_separators(self):
        assert normalize_name("Manuals/X-1241_241\\Setup Guide.MD") == "manualsx1241241setupguidemd"
        assert normalize_name("100% (v2)") == "100%(v2)"
        assert normalize_name(None) == ""

    def test_words_are_normalised_and_a_word_without_a_letter_or_digit_is_dropped(self):
        assert name_words("X-1241241  Setup_Guide.PDF") == ("x1241241", "setupguidepdf")
        assert name_words("manual -- 100% %") == ("manual", "100%")
        assert name_words("Manual manual MAN-UAL") == ("manual",)
        assert name_words(" ./ ") == ()

    def test_every_word_is_found_and_none_across_two_fields(self):
        assert name_has_words(("x1241241", "manual"), "Installation Manual", None, "docs/X-1241241/a.md")
        assert not name_has_words(("x1241241", "reset"), "Installation Manual", None, "docs/X-1241241/a.md")
        assert not name_has_words(("manualsetup",), "Manual", "setup.md")
        assert name_has_words(("installationmanual",), "Installation Manual")
        # No word is no match, on both sides.
        assert not name_has_words((), "Installation Manual")
        assert name_clause((), {}) == "FALSE"

    def test_the_clause_is_like_over_the_indexed_expression(self):
        """One ``LIKE`` per word over the expression the trigram index has (0074); each pattern is bound."""
        params = {}
        clause = name_clause(("x1241241", "100%"), params)
        # ``%`` in a word is escaped, so it is the character itself.
        assert params == {"name_pattern_0": "%x1241241%", "name_pattern_1": "%100\\%%"}
        assert clause == (
            f"{name_text_sql()} LIKE CAST(:name_pattern_0 AS text) AND "
            f"{name_text_sql()} LIKE CAST(:name_pattern_1 AS text)"
        )
        assert "strpos" not in clause
        other = {}
        name_clause(("a",), other, prefix="term3")
        assert set(other) == {"term3_pattern_0"}

    def test_the_expression_writes_the_separators_as_a_constant(self):
        """Constant separators let the expression match the index; an E'' string reads the same whatever
        standard_conforming_strings says."""
        assert name_text_sql() == (
            "translate(lower(coalesce(title, '') || chr(10) || coalesce(filename, '') || chr(10) || "
            "coalesce(path, '')), E' -_./\\\\', '')"
        )
        assert name_text_sql(("f.name",)) == "translate(lower(coalesce(f.name, '')), E' -_./\\\\', '')"

    def test_a_word_with_capitals_is_also_looked_for_as_the_database_lowers_it(self):
        """Under ``LC_CTYPE 'C'`` the database lowers ASCII only; a second arm, served by the same index, covers it."""
        params = {}
        clause = name_clause(("ÉCOLE", "x1241241"), params)
        assert params == {"name_pattern_0": "%école%", "name_raw_0": "%ÉCOLE%", "name_pattern_1": "%x1241241%"}
        assert clause == (
            f"({name_text_sql()} LIKE CAST(:name_pattern_0 AS text) OR "
            f"{name_text_sql()} LIKE lower(CAST(:name_raw_0 AS text))) AND "
            f"{name_text_sql()} LIKE CAST(:name_pattern_1 AS text)"
        )

    def test_terms_keep_their_case_and_count_once_in_any_case(self):
        assert name_terms("X-1241241  Setup_Guide.PDF") == ("X1241241", "SetupGuidePDF")
        assert name_terms("ÉCOLE école -- %") == ("ÉCOLE",)
        assert DocumentFilter.parse(name_contains="ÉCOLE-2024").name_terms == ("ÉCOLE2024",)
        assert DocumentFilter.parse(name_contains="ÉCOLE-2024").name_words == ("école2024",)

    def test_a_word_that_still_holds_an_escape_character_is_escaped(self):
        """``_`` and ``\\`` are separators, so a normalised word has none; a raw one is escaped anyway."""
        params = {}
        name_clause(("a_b\\c%",), params)
        assert params == {"name_pattern_0": "%a\\_b\\\\c\\%%"}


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

    @pytest.mark.parametrize("value, metadata, expected", [
        # The number only in the title, only in the file name, only in a folder name.
        ("X1241241", {"title": "X1241241 Installation Manual", "source": "doc-000123.html"}, True),
        ("X1241241", {"title": "Setup", "filename": "X1241241.md"}, True),
        ("X1241241", {"title": "Setup", "path": "manuals/X1241241/setup.md"}, True),
        ("X1241241", {"title": "Setup", "source": "manuals/X1241241/setup.md"}, True),
        ("X1241241", {"title": "Setup", "path": "manuals/X1241242/setup.md"}, False),
        # Case and separators are ignored on both sides.
        ("X-1241241", {"title": "X1241241 Manual"}, True),
        ("X1241241", {"title": "X-1241241 Manual"}, True),
        ("x1241241", {"filename": "X1241241.pdf"}, True),
        ("a_b", {"title": "AB"}, True),
        # A substring match: the longer code is found too.
        ("X1241241", {"title": "X12412410 Manual"}, True),
        ("X12412410", {"title": "X1241241 Manual"}, False),
        # Every word, in any order, in any field.
        ("manual X1241241", {"title": "X1241241 Installation Manual"}, True),
        ("setup X1241241", {"title": "Setup", "path": "manuals/X1241241/a.md"}, True),
        ("X1241241 reset", {"title": "X1241241 Installation Manual"}, False),
        # One word is not put together from two fields.
        ("manualsetup", {"title": "Manual", "filename": "setup.md"}, False),
        ("installationmanual", {"title": "Installation Manual"}, True),
        # ``%`` is the character itself.
        ("100%", {"title": "100% wool"}, True),
        ("100%", {"title": "1000 wool"}, False),
        # A chunk that names nothing has no name to match.
        ("untitled", {}, False),
        ("untitled", {"title": "Untitled", "source": "notes/untitled.md"}, True),
    ])
    def test_name_contains(self, value, metadata, expected):
        assert DocumentFilter.parse(name_contains=value).matches(metadata) is expected

    def test_a_name_holds_together_with_the_path_the_dates_and_the_ids(self):
        flt = DocumentFilter.parse(
            doc_ids=[DOC], name_contains="X1241241", path_prefix="manuals/", date_from="2026-01-01",
        )
        inside = {
            "doc_id": DOC, "title": "X1241241 Manual", "path": "manuals/a.md", "origin_modified_at": "2026-02-01",
        }
        assert flt.matches(inside)
        for key, other in (
            ("doc_id", str(uuid.uuid4())), ("title", "X999 Manual"), ("path", "guides/a.md"),
            ("origin_modified_at", "2025-12-31"),
        ):
            assert not flt.matches({**inside, key: other}), key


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


#: ``(title, filename, path)`` of the documents the name tests search.
NAMED = [
    ("X1241241 Installation Manual", "doc-000123.html", "doc-000123.html"),
    (None, "X1241241.md", "X1241241.md"),
    ("Setup", "setup.md", "manuals/X1241241/setup.md"),
    ("X-1241241 Quick Start", "qs.pdf", "qs.pdf"),
    ("X12412410 Manual", "m.pdf", "m.pdf"),
    ("KD-4410-B Service Guide", "KD_4410_B.PDF", "service/KD_4410_B.PDF"),
    ("100% Wool Care", "wool.md", "care/wool.md"),
    ("1000 Wool Care", "wool2.md", "care/wool2.md"),
    ("Manual", "setup.md", "x/setup.md"),
    ("Tabs\tand  spaces", "a b.md", "dir with space/a b.md"),
    ("Back\\slash and under_score", "b_s.txt", "b_s.txt"),
    (None, None, None),
    # Non-ASCII in lower case only: Postgres lowers non-ASCII capitals by the database's locale and Python
    # does not (the known gap of D41), so the table holds none.
    ("Gerät Größe 5%", "größe.md", "geräte/größe.md"),
    ("Rabatt 50%ab", "r.md", "r.md"),
]


def _named_source(conn, names=NAMED, **kwargs):
    """A source whose catalog holds ``names``; returns ``(source_id, [document id per name])``."""
    records = [
        DocumentRecord(f"doc-{i}", path=path, filename=filename, title=title)
        for i, (title, filename, path) in enumerate(names)
    ]
    source_id = _source(conn, records, **kwargs)
    return source_id, [str(document_id(source_id, record.doc_key)) for record in records]


def _name_metadata(title, filename, path):
    """The chunk metadata a document with these names stamps on its chunks."""
    return {key: value for key, value in (("title", title), ("filename", filename), ("path", path)) if value}


class TestNameLookup:
    def _found(self, conn, source_id, ids, **kwargs):
        with _db(conn):
            found = resolve_document_ids(source_id, DocumentFilter.parse(**kwargs))
        return sorted(ids.index(doc_id) for doc_id in found)

    def test_a_name_is_found_in_the_title_the_file_name_or_a_folder(self, pg_conn):
        source_id, ids = _named_source(pg_conn)
        # 0: title only, 1: file name (and path), 2: a folder, 3: written with a hyphen, 4: a longer code.
        assert self._found(pg_conn, source_id, ids, name_contains="X1241241") == [0, 1, 2, 3, 4]
        assert self._found(pg_conn, source_id, ids, name_contains="x-1241241") == [0, 1, 2, 3, 4]
        assert self._found(pg_conn, source_id, ids, name_contains="X12412410") == [4]
        assert self._found(pg_conn, source_id, ids, name_contains="kd4410b") == [5]

    def test_every_word_is_needed_in_any_order_and_any_field(self, pg_conn):
        source_id, ids = _named_source(pg_conn)
        # 2 has the number in a folder under ``manuals/``.
        assert self._found(pg_conn, source_id, ids, name_contains="manual X1241241") == [0, 2, 4]
        assert self._found(pg_conn, source_id, ids, name_contains="x1241241 MANUAL") == [0, 2, 4]
        assert self._found(pg_conn, source_id, ids, name_contains="installation X1241241") == [0]
        assert self._found(pg_conn, source_id, ids, name_contains="setup X1241241") == [2]
        assert self._found(pg_conn, source_id, ids, name_contains="X1241241 reset") == []
        # One word is not put together from the title and the file name.
        assert self._found(pg_conn, source_id, ids, name_contains="manualsetup") == []

    def test_a_percent_sign_is_literal(self, pg_conn):
        source_id, ids = _named_source(pg_conn)
        assert self._found(pg_conn, source_id, ids, name_contains="100%") == [6]
        assert self._found(pg_conn, source_id, ids, name_contains="100") == [6, 7]

    def test_a_name_holds_together_with_the_path_the_dates_and_the_ids(self, pg_conn):
        source_id = _source(pg_conn, [
            DocumentRecord("a", path="manuals/a.md", title="X1241241 Manual", origin_modified_at=_at("2026-02-01")),
            DocumentRecord("b", path="guides/b.md", title="X1241241 Guide", origin_modified_at=_at("2026-02-01")),
            DocumentRecord("c", path="manuals/c.md", title="X1241241 Notes", origin_modified_at=_at("2025-06-01")),
            DocumentRecord("d", path="manuals/d.md", title="X999 Manual", origin_modified_at=_at("2026-02-01")),
        ])
        a, b, c = (str(document_id(source_id, key)) for key in "abc")

        def found(**kwargs):
            with _db(pg_conn):
                return resolve_document_ids(source_id, DocumentFilter.parse(name_contains="X1241241", **kwargs))

        assert found() == {a, b, c}
        assert found(path_prefix="manuals/") == {a, c}
        assert found(path_prefix="manuals/", date_from="2026-01-01") == {a}
        assert found(doc_ids=[b, c]) == {b, c}
        assert found(doc_ids=[b, c], path_prefix="manuals/", date_from="2026-01-01") == set()

    #: Values for the parity table: each is matched by the SQL clause and by chunk metadata, which must agree.
    PARITY = [
        "X1241241", "x-1241241", "X_1241241.md", "X12412410", "manual x1241241", "x1241241 manual",
        "setup X1241241", "X1241241 reset", "kd4410b", "KD-4410-B pdf", "service/kd", "100%", "100", "wool care",
        "manualsetup", "tabsand", "andspaces", "a b", "dir space", "slashand", "under_score back", "untitled", "md",
        # ``%`` inside, at the start and at the end of a word, and twice.
        "0%", "%ab", "5%", "100%%", "0%w",
        # One and two characters: a trigram index can't serve them, the answer must still be right.
        "w", "x", "wo", "5", "ab x",
        # Non-ASCII, also of one and two characters.
        "größe", "rätgr", "geräte/größe.md", "ä", "öß", "ß",
    ]

    @pytest.mark.parametrize("value", PARITY)
    def test_the_catalog_and_chunk_metadata_agree(self, pg_conn, value):
        """Parity: the SQL clause and :meth:`DocumentFilter.matches` give one answer for every pair."""
        source_id, ids = _named_source(pg_conn)
        flt = DocumentFilter.parse(name_contains=value)
        by_metadata = [i for i, names in enumerate(NAMED) if flt.matches(_name_metadata(*names))]
        assert self._found(pg_conn, source_id, ids, name_contains=value) == by_metadata

    @pytest.mark.usefixtures("requires_pg_trgm")
    def test_the_trigram_index_gives_the_same_answers(self, pg_conn):
        """The parity table again, answered through the index.

        The table is too small for the planner to pick the index by itself, so the other ways are taken
        away for this transaction: the plain scan and index scans off, and the source's btree index dropped
        (the rollback brings it back). The plans are checked, so the test cannot pass on another path.
        """
        source_id, ids = _named_source(pg_conn)
        pg_conn.execute(text("SET LOCAL enable_seqscan = off"))
        pg_conn.execute(text("SET LOCAL enable_indexscan = off"))
        pg_conn.execute(text("DROP INDEX source_documents_source_key_idx"))
        for value in self.PARITY:
            flt = DocumentFilter.parse(name_contains=value)
            by_metadata = [i for i, names in enumerate(NAMED) if flt.matches(_name_metadata(*names))]
            plans = []
            with _explained(pg_conn, plans):
                found = lookup_documents(source_id, flt)
            assert sorted(ids.index(doc_id) for doc_id in found.ids) == by_metadata, value
            assert NAME_INDEX in plans[0], value

    def test_the_parity_table_matches_something(self):
        hits = {
            value: [i for i, names in enumerate(NAMED) if DocumentFilter.parse(name_contains=value).matches(
                _name_metadata(*names)
            )]
            for value in (
                "X1241241", "tabsand", "andspaces", "slashand", "under_score back", "untitled", "dir space",
                "0%", "%ab", "100%%", "w", "rätgr", "öß",
            )
        }
        assert hits == {
            "X1241241": [0, 1, 2, 3, 4], "tabsand": [], "andspaces": [9], "slashand": [10],
            "under_score back": [10], "untitled": [], "dir space": [9],
            "0%": [6, 13], "%ab": [13], "100%%": [], "w": [6, 7, 9], "rätgr": [12], "öß": [12],
        }


#: The trigram index of migration 0074.
NAME_INDEX = "source_documents_name_trgm_idx"


def _explained(conn, plans):
    """``db_readonly`` over ``conn`` that records each statement's plan before running it."""

    class _Explaining:
        def execute(self, statement, params=None):
            plan = conn.execute(text(f"EXPLAIN (FORMAT JSON) {statement.text}"), params).scalar()
            plans.append(json.dumps(plan))
            return conn.execute(statement, params)

    @contextmanager
    def _yield():
        yield _Explaining()

    return patch("docsgpt.storage.db.session.db_readonly", _yield)


@pytest.mark.usefixtures("requires_pg_trgm")
class TestNameIndexIsUsed:
    """On a large source the planner reads the trigram index for a word of 3 characters or more."""

    #: Large enough that a plain scan costs the planner more than the index, with nothing switched off.
    DOCUMENTS = 10_000

    def _big_source(self, conn):
        """A source whose code is by turns only in the title, the file name or a folder.

        Names that differ as real ones do matter: when every row shares most trigrams (one title for all),
        the index costs the planner more than a scan of a source this size.
        """
        source_id = _source(conn, [], legacy=0)
        conn.execute(
            text(
                "INSERT INTO source_documents (id, source_id, doc_key, path, filename, title) "
                "SELECT gen_random_uuid(), CAST(:sid AS uuid), 'k' || n, "
                "CASE n % 3 WHEN 0 THEN 'library/doc-' || n || '.html' WHEN 1 THEN 'files/S' || (1000000 + n) "
                "|| '.md' ELSE 'manuals/S' || (1000000 + n) || '/setup.md' END, "
                "CASE n % 3 WHEN 0 THEN 'doc-' || n || '.html' WHEN 1 THEN 'S' || (1000000 + n) || '.md' "
                "ELSE 'setup.md' END, "
                "CASE n % 3 WHEN 0 THEN 'S' || (1000000 + n) || ' Installation Manual' END "
                "FROM generate_series(1, :count) AS n"
            ),
            {"sid": source_id, "count": self.DOCUMENTS},
        )
        # Autovacuum moves new rows from the GIN index's pending list into the index; this test's transaction
        # can't wait for it, and the planner prices an unmerged list as read in full.
        conn.execute(text(f"SELECT gin_clean_pending_list('{NAME_INDEX}')"))
        conn.execute(text("ANALYZE source_documents"))
        return source_id

    def test_the_filter_lookup_reads_the_index(self, pg_conn):
        source_id = self._big_source(pg_conn)
        plans = []
        with _explained(pg_conn, plans):
            found = lookup_documents(source_id, DocumentFilter.parse(name_contains="S1005001"))
        assert len(found.ids) == 1
        assert NAME_INDEX in plans[0], json.dumps(json.loads(plans[0]), indent=1)

    def test_the_automatic_lookup_reads_the_index_for_every_term(self, pg_conn):
        source_id = self._big_source(pg_conn)
        plans = []
        with _explained(pg_conn, plans):
            found = name_candidates(source_id, ("s1005001", "s1007777", "x9999999"), 51)
        assert [len(rows) for rows in found.values()] == [1, 1, 0]
        assert plans[0].count(NAME_INDEX) == 3


@pytest.fixture(scope="module")
def c_locale_engine(postgresql_proc):
    """An engine on a database of the test cluster created with ``LC_CTYPE 'C'``, where ``lower()`` lowers ASCII only.

    It holds only what a name match reads: the two catalog columns of ``sources`` and ``source_documents`` the
    lookups use, and the name index of migration 0074 when the cluster has pg_trgm. Created once per module and
    dropped after it; each test works in a transaction it rolls back.
    """
    from sqlalchemy import create_engine

    def url(dbname):
        password = postgresql_proc.password or ""
        return f"postgresql+psycopg://{postgresql_proc.user}:{password}@{postgresql_proc.host}:{postgresql_proc.port}/{dbname}"

    dbname = f"c_ctype_{uuid.uuid4().hex[:12]}"
    admin = create_engine(url("postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(
            f"CREATE DATABASE {dbname} ENCODING 'UTF8' LC_COLLATE 'C' LC_CTYPE 'C' TEMPLATE template0"
        ))
    engine = create_engine(url(dbname))
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE sources (id uuid PRIMARY KEY, metadata jsonb)"))
            conn.execute(text(
                "CREATE TABLE source_documents (id uuid PRIMARY KEY, source_id uuid NOT NULL, title text, "
                "filename text, path text, media_type text, origin_modified_at timestamptz, "
                "origin_created_at timestamptz)"
            ))
            trgm = conn.execute(text("SELECT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'pg_trgm')"))
            if trgm.scalar():
                conn.execute(text("CREATE EXTENSION pg_trgm"))
                conn.execute(text(f"CREATE INDEX {NAME_INDEX} ON source_documents USING gin (({name_text_sql()}) "
                                  "gin_trgm_ops)"))
        yield engine
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f"DROP DATABASE IF EXISTS {dbname} WITH (FORCE)"))
        admin.dispose()


class TestNameOnACLocaleDatabase:
    """Under ``LC_CTYPE 'C'`` the database lowers ASCII only, so ``ÉCOLE`` is stored as ``École`` in the name text.

    A word typed with capitals is then also looked for as the database lowers it. A word typed in lower case
    still misses a name written in non-ASCII capitals there (``école`` and ``ÉCOLE``): only the index's
    expression could change that.
    """

    NAMES = ["ÉCOLE-2024.pdf", "école-2024.pdf", "ОТЧЁТ-2024.pdf", "отчёт-2024.pdf", "Größe-X1241241.md"]

    @pytest.fixture()
    def conn(self, c_locale_engine):
        conn = c_locale_engine.connect()
        txn = conn.begin()
        yield conn
        txn.rollback()
        conn.close()

    def _source(self, conn):
        source_id = str(uuid.uuid4())
        conn.execute(
            text("INSERT INTO sources (id, metadata) VALUES (CAST(:sid AS uuid), CAST(:meta AS jsonb))"),
            {"sid": source_id, "meta": json.dumps({"documents_stamped": {"version": 2, "done": True, "legacy": 0}})},
        )
        ids = [str(uuid.uuid4()) for _ in self.NAMES]
        for doc_id, name in zip(ids, self.NAMES):
            conn.execute(
                text("INSERT INTO source_documents (id, source_id, filename, path) "
                     "VALUES (CAST(:id AS uuid), CAST(:sid AS uuid), :name, :name)"),
                {"id": doc_id, "sid": source_id, "name": name},
            )
        return source_id, ids

    def _found(self, conn, source_id, ids, value):
        with _db(conn):
            found = lookup_documents(source_id, DocumentFilter.parse(name_contains=value))
        return sorted(self.NAMES[ids.index(doc_id)] for doc_id in found.ids)

    def test_the_database_lowers_ascii_only(self, conn):
        # PostgreSQL 16 dropped the lc_ctype setting; the database's row keeps it.
        ctype = text("SELECT datctype, lower('ÉCOLE') FROM pg_database WHERE datname = current_database()")
        assert conn.execute(ctype).one() == ("C", "École")

    def test_a_name_typed_in_capitals_finds_the_name_written_so(self, conn):
        source_id, ids = self._source(conn)
        assert self._found(conn, source_id, ids, "ÉCOLE") == ["ÉCOLE-2024.pdf", "école-2024.pdf"]
        assert self._found(conn, source_id, ids, "ОТЧЁТ-2024") == ["ОТЧЁТ-2024.pdf", "отчёт-2024.pdf"]
        assert self._found(conn, source_id, ids, "école") == ["école-2024.pdf"]
        # ASCII capitals are lowered alike on both sides, next to non-ASCII letters too.
        assert self._found(conn, source_id, ids, "Größe-x1241241") == ["Größe-X1241241.md"]
        assert self._found(conn, source_id, ids, "größe-X1241241") == ["Größe-X1241241.md"]

    def test_the_catalogue_finds_a_name_typed_in_capitals(self, conn):
        source_id, ids = self._source(conn)
        with _db(conn):
            rows, _ = load_rows(source_id, DocumentFilter.parse(name_contains="ÉCOLE"))
        assert sorted(row.filename for row in rows) == ["ÉCOLE-2024.pdf", "école-2024.pdf"]

    def test_the_automatic_lookup_finds_a_code_typed_in_capitals(self, conn):
        source_id, ids = self._source(conn)
        with _db(conn):
            found = name_candidates(source_id, ("ÉCOLE2024", "école2024", "ОТЧЁТ2024"), 51)
        # The two spellings of one term are one term, looked for as first written.
        assert {term: sorted(row.filename for row in rows) for term, rows in found.items()} == {
            "école2024": ["ÉCOLE-2024.pdf", "école-2024.pdf"], "отчёт2024": ["ОТЧЁТ-2024.pdf", "отчёт-2024.pdf"],
        }

    @pytest.mark.usefixtures("requires_pg_trgm")
    def test_both_spellings_of_a_word_are_read_from_the_trigram_index(self, conn):
        source_id, ids = self._source(conn)
        conn.execute(text("SET LOCAL enable_seqscan = off"))
        conn.execute(text("SET LOCAL enable_indexscan = off"))
        plans = []
        with _explained(conn, plans):
            found = lookup_documents(source_id, DocumentFilter.parse(name_contains="ÉCOLE"))
        assert len(found.ids) == 2
        plan = json.loads(plans[0])
        assert plans[0].count(NAME_INDEX) == 2 and "BitmapOr" in plans[0], json.dumps(plan, indent=1)


class TestTooBroadAName:
    """D46: a name that matches more than 200 documents of a source does not pick a document."""

    def _manuals(self, conn, count):
        return _source(
            conn, [DocumentRecord(f"m{i}.md", path=f"m{i}.md", title=f"Manual {i}") for i in range(count)], legacy=0,
        )

    def test_two_hundred_documents_are_all_searched(self, pg_conn):
        source_id = self._manuals(pg_conn, MAX_NAME_DOCUMENTS)
        flt = DocumentFilter.parse(name_contains="manual")
        with _db(pg_conn):
            found = lookup_documents(source_id, flt)
            scope = filter_scope(flt, source_id, frozenset({"filtered_search"}))
        assert (len(found.ids), found.complete, found.too_broad) == (200, True, False)
        assert (len(scope.doc_ids), scope.in_store, scope.too_broad, scope.documents) == (200, True, False, 200)

    def test_one_more_is_too_broad_and_nothing_is_cut(self, pg_conn):
        source_id = self._manuals(pg_conn, MAX_NAME_DOCUMENTS + 1)
        flt = DocumentFilter.parse(name_contains="manual")
        with _db(pg_conn):
            found = lookup_documents(source_id, flt)
            scope = filter_scope(flt, source_id, frozenset({"filtered_search"}))
            narrowed = lookup_documents(source_id, DocumentFilter.parse(name_contains="manual 17"))
        # No part of the list is handed out: 200 of 201 would be a silent cut.
        assert (found.ids, found.too_broad) == (frozenset(), True)
        assert scope.too_broad and scope.doc_ids == frozenset() and scope.documents is None
        assert not scope.keep({"title": "Manual 1"}) and not scope.in_store
        assert (len(narrowed.ids), narrowed.too_broad) == (12, False)

    def test_the_other_parts_of_the_filter_count_before_the_limit(self, pg_conn):
        source_id = self._manuals(pg_conn, MAX_NAME_DOCUMENTS + 1)
        wanted = [str(document_id(source_id, f"m{i}.md")) for i in (3, 150)]
        with _db(pg_conn):
            found = lookup_documents(source_id, DocumentFilter.parse(name_contains="manual", doc_ids=wanted))
            by_path = lookup_documents(source_id, DocumentFilter.parse(name_contains="manual", path_prefix="m1"))
        assert (found.ids, found.too_broad) == (frozenset(wanted), False)
        assert (len(by_path.ids), by_path.too_broad) == (111, False)

    def test_a_path_or_a_date_alone_has_no_limit(self, pg_conn):
        source_id = self._manuals(pg_conn, MAX_NAME_DOCUMENTS + 1)
        with _db(pg_conn):
            found = lookup_documents(source_id, DocumentFilter.parse(path_prefix="m"))
        assert (len(found.ids), found.too_broad) == (201, False)


class TestNameWithoutAUsableCatalog:
    FLT = DocumentFilter.parse(name_contains="X-1241241")

    def _reads_chunk_metadata(self, scope):
        assert scope.doc_ids is None and not scope.in_store and not scope.too_broad and scope.documents is None
        assert scope.keep({"title": "X1241241 Manual"}) and scope.keep({"source": "manuals/x1241241/a.md"})
        assert not scope.keep({"title": "X999 Manual", "source": "manuals/x999/a.md"})

    def test_a_source_without_a_catalog_reads_chunk_metadata(self, pg_conn):
        source_id = _source(pg_conn, [])
        with _db(pg_conn):
            assert lookup_documents(source_id, self.FLT) is None
            self._reads_chunk_metadata(filter_scope(self.FLT, source_id, frozenset({"filtered_search"})))

    def test_a_pending_repair_reads_chunk_metadata(self, pg_conn):
        source_id = _source(pg_conn, [DocumentRecord("a.md", path="a.md", title="X1241241 Manual")], legacy=0)
        SourcesRepository(pg_conn).set_metadata_key(
            source_id, "u-filter", "documents_stamped", {"version": 2, "done": True, "legacy": 0, "repair": True},
        )
        with _db(pg_conn):
            assert lookup_documents(source_id, self.FLT) is None
            self._reads_chunk_metadata(filter_scope(self.FLT, source_id, frozenset({"filtered_search"})))

    @pytest.mark.parametrize("mark", [{"writing": True}, {"repair": True}])
    def test_a_date_filter_under_a_mark_keeps_a_chunk_without_its_own_date_by_its_row(self, pg_conn, mark):
        # An Office upload's property date lives on its row only; its chunks carry identity and no date.
        source_id = _source(pg_conn, [
            DocumentRecord("a.docx", path="a.docx", title="X1241241 Manual", origin_modified_at=_at("2024-05-01")),
            DocumentRecord("old.docx", path="old.docx", title="X1241241 Old", origin_modified_at=_at("2019-05-01")),
            DocumentRecord("b.docx", path="b.docx", title="Other", origin_modified_at=_at("2024-05-01")),
        ], legacy=0)
        SourcesRepository(pg_conn).set_metadata_key(
            source_id, "u-filter", "documents_stamped", {"version": 2, "done": True, "legacy": 0, **mark},
        )
        a, old, b = (str(document_id(source_id, key)) for key in ("a.docx", "old.docx", "b.docx"))
        flt = DocumentFilter.parse(date_from="2020-01-01")
        named = DocumentFilter.parse(date_from="2020-01-01", name_contains="X1241241")
        with _db(pg_conn):
            assert lookup_documents(source_id, flt) is None
            scope = filter_scope(flt, source_id, frozenset({"filtered_search"}))
            by_name = filter_scope(named, source_id, frozenset({"filtered_search"}))
        assert scope.doc_ids is None and not scope.in_store
        assert scope.keep({"doc_id": a, "doc_key": "a.docx", "source": "a.docx"})
        assert not scope.keep({"doc_id": old, "doc_key": "old.docx", "source": "old.docx"})
        # A date of the chunk's own still decides, and a chunk without identity has no row to read.
        assert not scope.keep({"doc_id": a, "source": "a.docx", "origin_modified_at": "2019-01-01"})
        assert scope.keep({"doc_id": old, "source": "old.docx", "origin_modified_at": "2024-01-01"})
        assert not scope.keep({"source": "a.docx"})
        # The filter's other parts still read the chunk's own metadata.
        assert by_name.keep({"doc_id": a, "title": "X1241241 Manual", "source": "a.docx"})
        assert not by_name.keep({"doc_id": b, "title": "Other", "source": "b.docx"})

    def test_a_partly_cataloged_source_keeps_its_legacy_chunks_by_their_own_name(self, pg_conn):
        source_id = _source(pg_conn, [DocumentRecord("a.md", path="a.md", title="X1241241 Manual")])
        stamped = str(document_id(source_id, "a.md"))
        with _db(pg_conn):
            scope = filter_scope(self.FLT, source_id, frozenset({"filtered_search"}))
        assert scope.doc_ids == {stamped} and scope.legacy and not scope.in_store and scope.documents is None
        assert scope.keep({"doc_id": stamped}) and scope.keep({"source": "old/X1241241.txt"})
        assert not scope.keep({"source": "old/other.txt"})

    def test_a_whole_catalog_counts_its_documents(self, pg_conn):
        source_id = _source(pg_conn, [DocumentRecord("a.md", path="a.md", title="X1241241 Manual")], legacy=0)
        with _db(pg_conn):
            scope = filter_scope(self.FLT, source_id, frozenset())
            none = filter_scope(DocumentFilter.parse(name_contains="X999"), source_id, frozenset())
            by_id = filter_scope(DocumentFilter.parse(doc_ids=[DOC]), source_id, frozenset())
        assert (scope.documents, none.documents) == (1, 0)
        # Ids alone are never looked up, so how many of them the source holds is not known.
        assert by_id.documents is None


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

"""The file list for list questions and ``list_documents`` (``docsgpt.retriever.catalogue``)."""

from unittest.mock import patch

import pytest

from docsgpt.core.run_budget import RunDeadlineExceeded
from docsgpt.retriever import catalogue
from docsgpt.retriever.catalogue import (
    CatalogueRow,
    apply_pattern,
    catalogue_text,
    compile_name_pattern,
    is_list_question,
    list_documents,
    question_words,
    render,
    resolve_document,
    score_rows,
    select_rows,
)
from docsgpt.retriever.filters import DocumentFilter

pytestmark = pytest.mark.unit

SOURCE = "11111111-1111-1111-1111-111111111111"


def _rows():
    rows = []
    for n, (product, doctype) in enumerate([
        ("RIDR80FL60CWP", "MTBF"), ("RIDR20FL28CWS", "MTBF"), ("RIDR20FL28CWS", "IK10"),
        ("MITC80FL60CWS", "IP67"), ("MITC80FL60CWS", "MTBF"), ("PTZ5050X", "IK10"),
    ]):
        name = f"Matrix_{product}_{doctype}_Report_2025-0{n + 1}.pdf"
        rows.append(CatalogueRow(id=f"id{n}", source_id=SOURCE, title=name[:-4], filename=name,
                                 path=f"Reports/{doctype}/{name}", media_type="application/pdf",
                                 date=f"2025-0{n + 1}-15"))
    rows += [
        CatalogueRow(id=f"m{n}", source_id=SOURCE, filename=f"manual_{n}.docx", path=f"Manuals/manual_{n}.docx")
        for n in range(20)
    ]
    return rows


class TestListQuestion:
    @pytest.mark.parametrize("question", [
        "List all the models with an MTBF report",
        "Which models have an IK10 report?",
        "What products are certified?",
        "How many reports from NTEK?",
        "Give me a list of the test labs",
        "Show it in a table",
        "all the RIDR models",
        "What versions of the firmware are supported?",
        "List the reports of all the accredited laboratories",
        "all of the test laboratories",
    ])
    def test_list_questions(self, question):
        assert is_list_question(question)

    @pytest.mark.parametrize("question", [
        "What is the MTBF of RIDR80FL60CWP?",
        "Which CPU does MODEL1X use?",
        "Explain the impact test",
        "What version of the firmware supports Bluetooth?",
        "Which model has the longest MTBF?",
        "Is that all the document says about cooling?",
        "Are these all the laboratory results?",
        None,
    ])
    def test_other_questions(self, question):
        assert not is_list_question(question)


class TestNamePattern:
    def test_groups_become_fields(self):
        pattern = compile_name_pattern(r"Matrix_(?P<product>[^_]+)_(?P<type>[^_]+)_")
        rows = _rows()[:2]
        apply_pattern(rows, pattern)
        assert rows[0].fields == {"product": "RIDR80FL60CWP", "type": "MTBF"}

    @pytest.mark.parametrize("bad, message", [
        ("(unclosed", "does not compile"),
        ("no groups", "named group"),
        ("(?P<a>x)" * 60, "at most"),
        ("", "regular expression"),
    ])
    def test_bad_patterns_are_refused(self, bad, message):
        with pytest.raises(ValueError, match=message):
            compile_name_pattern(bad)

    def test_a_name_that_times_out_gets_no_fields(self):
        class Slow:
            def search(self, name, timeout):
                raise TimeoutError

        rows = _rows()[:1]
        apply_pattern(rows, Slow())
        assert rows[0].fields == {}


class TestSelection:
    def test_list_words_do_not_count(self):
        assert question_words("List all the models with an MTBF report") == ["models", "model", "mtbf", "report"]

    def test_a_product_line_prefix_matches_its_codes(self):
        chosen = select_rows(["ridr"], _rows())
        assert {row.id for row in chosen} == {"id0", "id1", "id2"}

    def test_a_letter_prefix_matches_a_numbered_type(self):
        chosen = select_rows(["ip"], _rows())
        assert [row.id for row in chosen] == ["id3"]

    def test_files_matching_more_words_rank_first(self):
        rows = _rows()
        scores = score_rows(["ridr", "mtbf"], rows)
        best = max(range(len(rows)), key=lambda i: scores[i])
        assert rows[best].id in {"id0", "id1"}
        assert scores[2] < scores[0]

    def test_nothing_matches_nothing_selected(self):
        assert select_rows(["zebra"], _rows()) == []

    def test_pattern_fields_weigh_more_than_the_rest_of_the_name(self):
        rows = _rows()
        apply_pattern(rows, compile_name_pattern(r"Matrix_(?P<product>[^_]+)_(?P<type>[^_]+)_"))
        plain = score_rows(["mtbf"], _rows())
        fielded = score_rows(["mtbf"], rows)
        assert fielded[0] > plain[0]


class TestRender:
    @pytest.mark.parametrize("show", [True, False])
    def test_a_url_title_used_as_the_file_name_also_follows_the_link_setting(self, show: bool) -> None:
        """A title-only row can put the address in both its name and a pattern group."""
        address = "HTTPS://private.example.com/report"
        row = CatalogueRow(id="r", source_id=SOURCE, title=address)
        apply_pattern([row], compile_name_pattern(r"(?P<name>.+)"))
        with patch("docsgpt.connectors.attribution.connector_labels_and_names",
                   return_value=({SOURCE: {"show_links": show}}, {})):
            listing = render([row], total=1)
        assert (address in listing) is show
        assert ("Untitled" in listing) is not show
        assert row.name == address and row.fields == {"name": address}

    def test_groups_by_folder_with_counts(self):
        text = render(select_rows(["mtbf"], _rows()), total=26)
        assert text.startswith("Files whose names match the question: 3 of the 26 documents")
        assert "- Reports/MTBF (3 files):" in text and "2025-01-15" in text

    def test_groups_by_the_first_pattern_field(self):
        rows = _rows()
        apply_pattern(rows, compile_name_pattern(r"Matrix_(?P<product>[^_]+)_(?P<type>[^_]+)_"))
        text = render(select_rows(["mtbf"], rows), total=26)
        assert "grouped by product" in text and "- RIDR80FL60CWP (1 file):" in text and "type: MTBF" in text

    def test_the_budget_cuts_whole_groups_and_says_so(self):
        text = render(_rows()[:6], total=26, budget=60)
        assert text.endswith("more not shown.")


class TestCatalogueText:
    @pytest.mark.parametrize("initially_on", [True, False])
    def test_url_titles_follow_each_new_search_without_changing_cached_rows(self, initially_on: bool) -> None:
        """A catalogue can outlive a toggle in either direction."""
        from docsgpt.api.answer.services.prompt_renderer import format_docs_for_prompt
        from docsgpt.retriever.hybrid_rag import HybridRetriever

        address = "HtTpS://private.example.com/report"
        row = CatalogueRow(id="r", source_id=SOURCE, title=address, filename="report.pdf", path="files/report.pdf")
        plan = {"id": SOURCE, "question": "Which files have a report?"}
        chunk = {"text": "Annual totals.", "metadata": {"title": address, "source": address, "filename": row.filename}}
        with patch.object(catalogue, "load_rows", return_value=([row], catalogue.MIN_DOCUMENTS)):
            for show in (initially_on, not initially_on):
                with patch("docsgpt.connectors.attribution.connector_labels_and_names",
                           return_value=({SOURCE: {"show_links": show}}, {})) as lookup:
                    retriever = HybridRetriever(source={"active_docs": [SOURCE]})
                    passage = retriever._entry(SOURCE, chunk, chunk["text"], "excerpt")
                    [listing] = retriever._extra_entries([plan], [passage], token_room=10000)
                lookup.assert_called_once_with([SOURCE])
                prompt = format_docs_for_prompt([passage, listing])
                assert prompt and "<file_list>" in prompt and "report.pdf" in listing["text"]
                assert (f"title: {address}" in listing["text"]) is show
                assert ("private.example.com" in prompt) is show
                assert row.title == address

    def test_a_list_question_gets_the_list(self):
        with patch.object(catalogue, "load_rows", return_value=(_rows(), 26)):
            text = catalogue_text(SOURCE, "Which models have an MTBF report?")
        assert text and "Matrix_RIDR80FL60CWP_MTBF" in text and "IK10" not in text.split("\n", 1)[1]

    def test_other_questions_read_nothing(self):
        with patch.object(catalogue, "load_rows") as load:
            assert catalogue_text(SOURCE, "What is the MTBF of RIDR80FL60CWP?") is None
        load.assert_not_called()

    def test_an_incomplete_or_small_catalog_gives_nothing(self):
        with patch.object(catalogue, "load_rows", return_value=None):
            assert catalogue_text(SOURCE, "Which models have an MTBF report?") is None
        with patch.object(catalogue, "load_rows", return_value=(_rows()[:6], 6)):
            assert catalogue_text(SOURCE, "Which models have an MTBF report?") is None

    def test_an_invalid_stored_pattern_is_ignored(self):
        with patch.object(catalogue, "load_rows", return_value=(_rows(), 26)):
            assert catalogue_text(SOURCE, "Which models have an MTBF report?", "(broken")

    def test_the_cached_rows_are_not_changed_by_a_pattern(self):
        rows = _rows()
        with patch.object(catalogue, "load_rows", return_value=(rows, 26)):
            catalogue_text(SOURCE, "Which models have an MTBF report?", r"Matrix_(?P<product>[^_]+)_")
        assert all(row.fields == {} for row in rows)


class TestListDocuments:
    def test_filters_facets_and_pages(self):
        with patch.object(catalogue, "load_rows", return_value=(_rows(), 26)):
            found = list_documents([SOURCE], doc_type="pdf", limit=2, offset=1)
        assert found["total"] == 6 and found["documents"] == 26
        assert [row.id for row in found["rows"]] == ["id1", "id2"]
        assert found["facets"]["types"] == [("pdf", 6)]
        assert found["facets"]["dates"] == ("2025-01-15", "2025-06-15")

    def test_a_query_alone_keeps_the_good_matches(self):
        with patch.object(catalogue, "load_rows", return_value=(_rows(), 26)):
            found = list_documents([SOURCE], query="ridr models")
        assert {row.id for row in found["rows"]} == {"id0", "id1", "id2"}

    def test_a_source_without_a_catalog_is_reported(self):
        with patch.object(catalogue, "load_rows", return_value=None):
            found = list_documents([SOURCE])
        assert found["unavailable"] == [SOURCE] and found["total"] == 0

    def test_too_many_rows_are_cut_and_flagged(self, monkeypatch):
        monkeypatch.setattr(catalogue, "LIST_MAX_ROWS", 3)
        with patch.object(catalogue, "load_rows", return_value=(_rows(), 26)):
            found = list_documents([SOURCE])
        assert found["truncated"] and found["total"] == 3

    def test_the_name_filter_is_checked_on_the_rows_too(self):
        flt = DocumentFilter.parse(name_contains="ptz5050x")
        with patch.object(catalogue, "load_rows", return_value=(_rows(), 26)):
            found = list_documents([SOURCE], flt=flt)
        assert [row.id for row in found["rows"]] == ["id5"]


def _by_exact_name(rows):
    """A ``load_rows`` stand-in that answers an exact-name lookup as the SQL does."""
    import posixpath

    from docsgpt.retriever.filters import normalize_name

    def load(source_id, flt=None, *, exact_name=None, verbatim_name=None, **kwargs):
        if verbatim_name is not None:
            names = lambda row: {v.lower() for v in (row.filename, row.title, row.path) if v}  # noqa: E731
            return [row for row in rows if verbatim_name.lower() in names(row)], len(rows)
        if exact_name is None:
            return rows, len(rows)
        def stems(row):
            return {normalize_name(posixpath.splitext(v)[0]) for v in (row.filename, row.title, row.path) if v}

        return [row for row in rows if exact_name in stems(row)], len(rows)

    return load


class TestResolveDocument:
    def test_an_exact_file_name_wins_over_partial_matches(self):
        rows = _rows()
        with patch.object(catalogue, "load_rows", side_effect=_by_exact_name(rows)):
            found = resolve_document([SOURCE], "Matrix_RIDR80FL60CWP_MTBF_Report_2025-01.pdf")
        assert [row.id for row in found] == ["id0"]

    def test_a_partial_name_returns_every_match(self):
        with patch.object(catalogue, "load_rows", return_value=(_rows()[:3], 26)):
            assert len(resolve_document([SOURCE], "RIDR")) == 3

    def test_nothing_to_resolve(self):
        assert resolve_document([SOURCE], "   ") == []


def test_row_properties():
    row = CatalogueRow(id="x", source_id=SOURCE, path="a/b/report.PDF", media_type="application/pdf")
    assert row.name == "report.PDF" and row.folder == "a/b" and row.kind == "pdf"
    assert CatalogueRow(id="y", source_id=SOURCE, title="T", media_type="text/markdown").kind == "markdown"


# ---- The catalog itself (the user-data database) ---------------------------------------------------------


def _db(conn):
    from contextlib import contextmanager

    @contextmanager
    def _yield():
        yield conn

    return patch("docsgpt.storage.db.session.db_readonly", _yield)


def _catalog_source(conn, count=24, *, legacy=0):
    """A source whose catalog holds ``count`` reports; ``legacy`` as its finished stamp pass left it (None: not run)."""
    import datetime
    import uuid

    from docsgpt.storage.db.document_identity import DocumentRecord
    from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
    from docsgpt.storage.db.repositories.sources import SourcesRepository

    source_id = str(uuid.uuid4())
    sources = SourcesRepository(conn)
    sources.create("Reports", source_id=source_id, user_id="u-cat", type="local")
    records = [
        DocumentRecord(
            f"doc-{n}", path=f"{'MTBF' if n % 2 else 'IK10'}/Matrix_RIDR{n}0FL28CWP_{'MTBF' if n % 2 else 'IK10'}.pdf",
            filename=f"Matrix_RIDR{n}0FL28CWP_{'MTBF' if n % 2 else 'IK10'}.pdf", title=f"Report {n}",
            media_type="application/pdf",
            origin_modified_at=datetime.datetime(2025, 1 + n % 12, 1, tzinfo=datetime.timezone.utc),
        )
        for n in range(count)
    ]
    SourceDocumentsRepository(conn).upsert(source_id, records)
    if legacy is not None:
        sources.set_metadata_key(
            source_id, "u-cat", "documents_stamped", {"version": 2, "done": True, "legacy": legacy},
        )
    return source_id


@pytest.fixture(autouse=False)
def _fresh_cache():
    catalogue._ROWS_CACHE.clear()
    yield
    catalogue._ROWS_CACHE.clear()


@pytest.mark.usefixtures("_fresh_cache")
class TestCatalogRows:
    def test_a_complete_catalog_is_read_and_cached(self, pg_conn):
        source_id = _catalog_source(pg_conn)
        with _db(pg_conn):
            rows, total = catalogue.load_rows(source_id)
        assert total == 24 and len(rows) == 24
        assert rows[0].date.startswith("2025-") and rows[0].media_type == "application/pdf"
        with patch("docsgpt.storage.db.session.db_readonly", side_effect=AssertionError("cached")):
            assert catalogue.load_rows(source_id)[1] == 24

    def test_an_unfinished_catalog_answers_only_when_completeness_is_not_needed(self, pg_conn):
        source_id = _catalog_source(pg_conn, 3, legacy=None)
        with _db(pg_conn):
            assert catalogue.load_rows(source_id) is None
            rows, total = catalogue.load_rows(source_id, require_complete=False)
        assert total == 3 and len(rows) == 3

    def test_filters_are_applied_in_sql(self, pg_conn):
        source_id = _catalog_source(pg_conn)
        flt = DocumentFilter.parse(name_contains="ridr10fl28cwp", path_prefix="MTBF/", date_from="2025-01-01")
        with _db(pg_conn):
            rows, _ = catalogue.load_rows(source_id, flt, require_complete=False)
            by_id, _ = catalogue.load_rows(source_id, DocumentFilter(doc_ids=frozenset({rows[0].id})),
                                           require_complete=False)
            before, _ = catalogue.load_rows(source_id, DocumentFilter.parse(date_to="2025-01-31"),
                                            require_complete=False)
        assert [row.filename for row in rows] == ["Matrix_RIDR10FL28CWP_MTBF.pdf"]
        assert [row.id for row in by_id] == [rows[0].id]
        assert {row.date for row in before} == {"2025-01-01"}

    def test_a_large_catalog_is_narrowed_to_the_question_words(self, pg_conn, monkeypatch):
        monkeypatch.setattr(catalogue, "PREFILTER_ABOVE", 5)
        source_id = _catalog_source(pg_conn)
        with _db(pg_conn):
            rows, total = catalogue.load_rows(source_id, words=["ridr10fl28cwp", "ridr20fl28cwp"])
        assert total == 24 and sorted(row.filename for row in rows) == [
            "Matrix_RIDR10FL28CWP_MTBF.pdf", "Matrix_RIDR20FL28CWP_IK10.pdf",
        ]
        assert source_id not in catalogue._ROWS_CACHE

    def test_bad_ids_and_failures_read_nothing(self, pg_conn):
        assert catalogue.load_rows("not-a-source") is None
        with patch("docsgpt.storage.db.session.db_readonly", side_effect=RunDeadlineExceeded()):
            with pytest.raises(RunDeadlineExceeded):
                catalogue.load_rows("11111111-1111-1111-1111-111111111111")
        with patch("docsgpt.storage.db.session.db_readonly", side_effect=RuntimeError("down")):
            assert catalogue.load_rows("11111111-1111-1111-1111-111111111111") is None

    def test_the_list_of_a_list_question_end_to_end(self, pg_conn):
        source_id = _catalog_source(pg_conn)
        with _db(pg_conn):
            text = catalogue_text(source_id, "Which models have an MTBF report?")
        assert text.startswith("Files whose names match the question: 12 of the 24 documents")
        assert "- MTBF (12 files)" in text

    def test_the_cache_keeps_its_size(self, pg_conn, monkeypatch):
        monkeypatch.setattr(catalogue, "ROWS_CACHED_SOURCES", 1)
        first, second = _catalog_source(pg_conn, 2), _catalog_source(pg_conn, 2)
        with _db(pg_conn):
            catalogue.load_rows(first)
            catalogue.load_rows(second)
        assert list(catalogue._ROWS_CACHE) == [second]


class TestEdges:
    def test_no_rows_or_words_score_nothing(self):
        assert score_rows([], _rows()[:2]) == [0.0, 0.0] and score_rows(["x"], []) == []

    def test_a_month_field_stands_for_the_date_and_a_distinct_title_is_shown(self):
        row = CatalogueRow(id="r", source_id=SOURCE, filename="a.pdf", title="Annual", date="2025-01-02",
                           fields={"month": "2025-01"})
        assert catalogue._row_line(row, None) == "a.pdf (title: Annual, month: 2025-01)"

    def test_a_list_question_with_nothing_to_list_reads_nothing(self):
        with patch.object(catalogue, "load_rows") as load:
            assert catalogue_text(SOURCE, "list all") is None
        load.assert_not_called()

    def test_no_file_matching_gives_no_list(self):
        with patch.object(catalogue, "load_rows", return_value=(_rows(), 26)):
            assert catalogue_text(SOURCE, "Which zebras are listed?") is None

    def test_an_invalid_pattern_is_ignored_by_list_documents(self):
        with patch.object(catalogue, "load_rows", return_value=(_rows(), 26)):
            found = list_documents([SOURCE], patterns={SOURCE: "(broken"})
        assert found["total"] == 26

    def test_a_name_that_parses_to_nothing_resolves_nothing(self):
        with patch.object(catalogue, "load_rows", return_value=([], 3)) as load:
            assert resolve_document([SOURCE], "---") == []
        assert [set(call.kwargs) & {"verbatim_name", "exact_name"} for call in load.call_args_list] == [
            {"verbatim_name"},
        ], "only the name as written is looked up"

    def test_dates_without_a_datetime(self):
        assert catalogue._date_of(None, None) == ""



class TestReviewFixes:
    def test_part_of_a_group_too_big_for_the_budget_is_shown(self):
        rows = [CatalogueRow(id=f"r{n}", source_id=SOURCE, filename=f"file_{n}.pdf", path=f"one/file_{n}.pdf")
                for n in range(200)]
        text = render(rows, total=200, budget=200)
        assert "- one (200 files): file_0.pdf" in text and text.endswith("more not shown.")

    def test_an_exact_name_is_found_among_many_partial_matches(self):
        rows = [CatalogueRow(id=f"p{n}", source_id=SOURCE, filename=f"manual_{n}.pdf") for n in range(40)]
        rows.append(CatalogueRow(id="exact", source_id=SOURCE, filename="manual.pdf"))
        with patch.object(catalogue, "load_rows", side_effect=_by_exact_name(rows)):
            found = resolve_document([SOURCE], "manual.pdf", limit=31)
        assert [row.id for row in found] == ["exact"]



@pytest.mark.usefixtures("_fresh_cache")
class TestExactNames:
    def test_an_exact_name_wins_however_long_and_however_many_partial_matches(self, pg_conn):
        import uuid

        from docsgpt.storage.db.document_identity import DocumentRecord
        from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        source_id = str(uuid.uuid4())
        SourcesRepository(pg_conn).create("Minutes", source_id=source_id, user_id="u-cat", type="local")
        long_name = "Q3 2024 Board Meeting Minutes Final Approved Version Signed Copy.pdf"
        records = [DocumentRecord(f"a/manual.pdf.backup{n}", path=f"a/manual.pdf.backup{n}",
                                  filename=f"manual.pdf.backup{n}") for n in range(40)]
        records += [
            DocumentRecord("z/manual.pdf", path="z/manual.pdf", filename="manual.pdf"),
            DocumentRecord(long_name, path=long_name, filename=long_name),
        ]
        SourceDocumentsRepository(pg_conn).upsert(source_id, records)
        with _db(pg_conn):
            assert [row.filename for row in resolve_document([source_id], "manual.pdf", limit=5)] == ["manual.pdf"]
            assert [row.filename for row in resolve_document([source_id], long_name)] == [long_name]
            assert len(resolve_document([source_id], "backup", limit=5)) == 5



@pytest.mark.usefixtures("_fresh_cache")
def test_a_leading_dot_name_is_its_own_stem(pg_conn):
    import uuid

    from docsgpt.storage.db.document_identity import DocumentRecord
    from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
    from docsgpt.storage.db.repositories.sources import SourcesRepository

    source_id = str(uuid.uuid4())
    SourcesRepository(pg_conn).create("Repo", source_id=source_id, user_id="u-cat", type="local")
    SourceDocumentsRepository(pg_conn).upsert(source_id, [
        DocumentRecord(".gitignore", path=".gitignore", filename=".gitignore"),
        DocumentRecord("gitignore.md", path="gitignore.md", filename="gitignore.md"),
        DocumentRecord("..notes.txt", path="..notes.txt", filename="..notes.txt"),
    ])
    with _db(pg_conn):
        assert [row.filename for row in resolve_document([source_id], ".gitignore")] == [".gitignore"]
        assert [row.filename for row in resolve_document([source_id], "gitignore.md")] == ["gitignore.md"]
        assert [row.filename for row in resolve_document([source_id], "..notes.txt")] == ["..notes.txt"]



@pytest.mark.usefixtures("_fresh_cache")
def test_names_differing_only_in_extension_resolve_as_written(pg_conn):
    import uuid

    from docsgpt.storage.db.document_identity import DocumentRecord
    from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
    from docsgpt.storage.db.repositories.sources import SourcesRepository

    source_id = str(uuid.uuid4())
    SourcesRepository(pg_conn).create("Files", source_id=source_id, user_id="u-cat", type="local")
    records = [DocumentRecord(f"manual.{n:03d}", path=f"manual.{n:03d}", filename=f"manual.{n:03d}") for n in range(32)]
    records += [
        DocumentRecord("manual.pdf", path="manual.pdf", filename="manual.pdf"),
        DocumentRecord("notes..txt", path="notes..txt", filename="notes..txt"),
        DocumentRecord("notes.md", path="notes.md", filename="notes.md"),
    ]
    SourceDocumentsRepository(pg_conn).upsert(source_id, records)
    with _db(pg_conn):
        assert [row.filename for row in resolve_document([source_id], "manual.pdf", limit=31)] == ["manual.pdf"]
        assert [row.filename for row in resolve_document([source_id], "notes..txt")] == ["notes..txt"]
        # Without an exact spelling, the stem as a name filter compares it (separators and dots aside).
        assert sorted(row.filename for row in resolve_document([source_id], "Notes")) == ["notes..txt", "notes.md"]

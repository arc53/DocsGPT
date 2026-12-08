"""The file list for list questions and ``list_documents`` (``docsgpt.retriever.catalogue``)."""

from unittest.mock import patch

import pytest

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
    ])
    def test_list_questions(self, question):
        assert is_list_question(question)

    @pytest.mark.parametrize("question", [
        "What is the MTBF of RIDR80FL60CWP?",
        "Which CPU does MODEL1X use?",
        "Explain the impact test",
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


class TestResolveDocument:
    def test_an_exact_file_name_wins_over_partial_matches(self):
        rows = _rows()
        with patch.object(catalogue, "load_rows", return_value=(rows, 26)):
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

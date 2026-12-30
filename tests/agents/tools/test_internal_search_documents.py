"""internal_search's excerpted hits, search timeout, ``list_documents`` and ``read_document``."""

import threading
from unittest.mock import Mock, patch

import pytest
from celery.exceptions import SoftTimeLimitExceeded

from docsgpt.agents.tools.internal_search import (
    InternalSearchTool,
    build_internal_tool_entry,
)
from docsgpt.core.settings import settings
from docsgpt.retriever import catalogue
from docsgpt.retriever.catalogue import CatalogueRow
from tests.retriever.lexical_fakes import FakeLexicalStore, chunk

pytestmark = pytest.mark.unit

SOURCE = "33333333-3333-3333-3333-333333333333"
OTHER = "66666666-6666-6666-6666-666666666666"
DOC = "44444444-4444-4444-4444-444444444444"


def _tool(**config):
    return InternalSearchTool({"source": {"active_docs": [SOURCE]}, "retriever_name": "classic", "chunks": 2, **config})


def _rows(n=3):
    return [
        CatalogueRow(id=DOC if i == 0 else f"5555555{i}-5555-5555-5555-555555555555", source_id=SOURCE,
                     title=f"Report {i}", filename=f"MODEL{i}X_IK10_Report.pdf",
                     path=f"Reports/MODEL{i}X_IK10_Report.pdf",
                     media_type="application/pdf", date=f"2025-0{i + 1}-01")
        for i in range(n)
    ]


class TestExcerptedHits:
    def test_a_long_hit_shows_only_the_part_that_matched(self):
        tool = _tool()
        text = "\n".join(f"filler {n} " + "z" * 80 for n in range(80))
        child = "filler 50 " + "z" * 80
        tool._retriever = Mock(search=Mock(return_value=[{"text": text, "matched_text": child, "title": "Doc"}]))
        result = tool.execute_action("search", query="anything")
        assert child in result and "[...]" in result and len(result) < 2500
        # The source keeps the whole passage for its citation.
        assert tool.retrieved_docs[0]["text"] == text

    def test_a_file_list_is_not_a_search_hit(self):
        tool = _tool()
        tool._retriever = Mock(search=Mock(return_value=[
            {"text": "passage", "title": "Doc"}, {"text": "files", "kind": "catalogue"},
        ]))
        result = tool.execute_action("search", query="q")
        assert "files" not in result and len(tool.retrieved_docs) == 1

    def test_a_search_past_its_timeout_returns_and_drops_the_retriever(self, monkeypatch):
        monkeypatch.setattr(settings, "INTERNAL_SEARCH_TIMEOUT_SECONDS", 1)
        release = threading.Event()
        tool = _tool()
        tool._retriever = Mock(search=Mock(side_effect=lambda q: release.wait(5) and []))
        with patch("docsgpt.agents.tools.internal_search.FutureTimeout", TimeoutError):
            with patch("concurrent.futures.Future.result", side_effect=TimeoutError):
                result = tool.execute_action("search", query="slow")
        release.set()
        assert "did not finish within 1 seconds" in result and "not a sign that nothing matches" in result
        assert tool._retriever is None

    def test_no_timeout_runs_inline(self, monkeypatch):
        monkeypatch.setattr(settings, "INTERNAL_SEARCH_TIMEOUT_SECONDS", 0)
        tool = _tool()
        caller = threading.get_ident()
        seen = []
        tool._retriever = Mock(search=Mock(side_effect=lambda q: seen.append(threading.get_ident()) or []))
        tool.execute_action("search", query="q")
        assert seen == [caller]


class TestListDocuments:
    def test_url_titles_follow_each_sources_own_link_setting(self) -> None:
        """One page can include enabled, hidden and unavailable source settings."""
        rows = [
            CatalogueRow(id="a", source_id="on", title="HTTPS://visible.example.com/report", filename="report.pdf"),
            CatalogueRow(id="b", source_id="off", title="HTTPS://hidden.example.com/report", path="files/report.pdf"),
            CatalogueRow(id="c", source_id="off", title="HTTP://hidden.example.com/guide"),
            CatalogueRow(id="d", source_id="unknown", title="https://unknown.example.com/setup", filename="setup.md"),
            CatalogueRow(id="e", source_id="off", title="Ordinary title", filename="guide.md"),
        ]
        labels = {"on": {"show_links": True}, "off": {"show_links": False}}
        sources = ["on", "off", "unknown"]
        tool = _tool(source={"active_docs": sources})
        by_source = [[row for row in rows if row.source_id == sid] for sid in sources]
        with patch.object(catalogue, "load_rows", side_effect=[(group, len(group)) for group in by_source]), patch(
            "docsgpt.connectors.attribution.connector_labels_and_names", return_value=(labels, {}),
        ) as lookup:
            result = tool.execute_action("list_documents")
        assert 'title: "HTTPS://visible.example.com/report"' in result
        assert "hidden.example.com" not in result and "unknown.example.com" not in result
        assert '"files/report.pdf"' in result and '"Untitled"' in result and '"setup.md"' in result
        assert 'title: "Ordinary title"' in result
        assert all(f"document: {row.id}" in result for row in rows)
        lookup.assert_called_once_with(sources)

    def test_a_page_with_facets_and_ids(self):
        with patch.object(catalogue, "load_rows", return_value=(_rows(), 3)):
            result = _tool().execute_action("list_documents", doc_type="pdf")
        assert result.startswith("3 of 3 documents match. Types: pdf (3).")
        assert f"document: {DOC}" in result and "Dates: 2025-01-01 to 2025-03-01." in result

    def test_paging(self, monkeypatch):
        monkeypatch.setattr(catalogue, "LIST_DEFAULT_LIMIT", 2)
        with patch.object(catalogue, "load_rows", return_value=(_rows(), 3)):
            first = _tool().execute_action("list_documents")
            second = _tool().execute_action("list_documents", offset=2)
            past = _tool().execute_action("list_documents", offset=9)
        assert "Pass offset=2 for more" in first
        assert "Showing 3 to 3 of 3." in second
        assert past.startswith("offset=9 is past the end")

    def test_no_catalog_says_so(self):
        with patch.object(catalogue, "load_rows", return_value=None):
            assert "no document catalog yet" in _tool().execute_action("list_documents")

    def test_no_match(self):
        with patch.object(catalogue, "load_rows", return_value=(_rows(), 3)):
            result = _tool().execute_action("list_documents", doc_type="docx")
        assert result == "None of the 3 documents matches these filters."

    def test_bad_filters_are_reported(self):
        assert _tool().execute_action("list_documents", date_from="yesterday").startswith("Error:")
        assert _tool().execute_action("list_documents", offset=-1).startswith("Error:")

    def test_no_sources(self):
        tool = InternalSearchTool({"source": {}})
        assert "No sources are attached" in tool.execute_action("list_documents")


def _store():
    report = "\n".join(f"Row {n} | housing part {n} | Pass" for n in range(60))
    report = report.replace("Row 30 | housing part 30", "Row 30 | CPU processor SSC339G")
    return FakeLexicalStore([chunk(report, DOC, "MODEL0X_IK10_Report", ordinal=0)])


class TestTheCatalogueCannotBeRead:
    """A lookup that failed is not a document that doesn't exist, and an error that ends the run ends it."""

    CALLS = (
        ("search", {"query": "q", "doc_ids": ["a.pdf"]}, "Looking up 'a.pdf' failed, so nothing was searched."),
        ("read_document", {"file": "a.pdf"}, "Reading failed: an internal error occurred."),
        ("read_document", {"file": DOC}, "Reading failed: an internal error occurred."),
    )

    @pytest.mark.parametrize("action, kwargs, message", CALLS)
    def test_it_says_so(self, action, kwargs, message):
        with patch("docsgpt.storage.db.session.db_readonly", side_effect=RuntimeError("down")):
            assert _tool().execute_action(action, **kwargs).startswith(message)

    @pytest.mark.parametrize("action, kwargs", [call[:2] for call in CALLS] + [("list_documents", {})])
    def test_a_run_out_of_time_ends(self, action, kwargs):
        with patch("docsgpt.storage.db.session.db_readonly", side_effect=SoftTimeLimitExceeded()):
            with pytest.raises(SoftTimeLimitExceeded):
                _tool().execute_action(action, **kwargs)

    def test_a_match_in_another_source_is_still_used(self):
        rows = _rows(1)
        loads = {SOURCE: None, OTHER: (rows, 1)}
        with patch.object(catalogue, "load_rows", side_effect=lambda source_id, *args, **kwargs: loads[source_id]):
            assert catalogue.resolve_document([SOURCE, OTHER], "MODEL0X_IK10_Report.pdf") == rows
            with pytest.raises(RuntimeError):
                catalogue.resolve_document([SOURCE], "MODEL0X_IK10_Report.pdf")


class TestReadDocument:
    def _read(self, rows, **kwargs):
        store = _store()
        with patch.object(catalogue, "load_rows", return_value=(rows, len(rows))), patch(
            "docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", return_value=store
        ):
            tool = _tool(citation_registry=[])
            return tool, tool.execute_action("read_document", **kwargs)

    def test_the_matching_rows_of_one_document(self):
        tool, result = self._read(_rows(1), file="MODEL0X_IK10_Report.pdf", query="CPU processor")
        assert result.startswith("[1] ") and "SSC339G" in result
        assert tool.retrieved_docs and tool.config["citation_registry"]

    def test_a_number_after_it_means_what_it_showed(self):
        tool, _ = self._read(_rows(1), file="MODEL0X_IK10_Report.pdf", query="CPU processor")
        tool.config["citation_registry"] = None
        assert tool._document_ids("[1]").ids == [DOC]

    def test_by_document_id(self):
        _, result = self._read(_rows(1), file=DOC, query="CPU")
        assert "SSC339G" in result

    def test_without_a_query_the_start_is_read(self):
        _, result = self._read(_rows(1), file="MODEL0X_IK10_Report.pdf")
        assert "Row 0 |" in result and "the start of the document" in result

    def test_a_name_matching_many_documents_lists_them(self):
        rows = _rows(6)
        _, result = self._read(rows, file="IK10")
        assert result.startswith("6 documents match 'IK10', so none was read.") and DOC in result

    def test_no_match_for_the_name(self):
        _, result = self._read([], file="nothing")
        assert result.startswith("No document's title, file name or path matches 'nothing'.")

    def test_no_passage_for_the_query(self):
        _, result = self._read(_rows(1), file="MODEL0X_IK10_Report.pdf", query="warranty")
        assert result.startswith("No passage of")

    def test_file_is_required(self):
        assert _tool().execute_action("read_document", query="x") == "Error: 'file' parameter is required."


def test_both_new_actions_are_offered():
    names = [action["name"] for action in build_internal_tool_entry()["actions"]]
    assert names == ["search", "list_documents", "read_document"]
    names = [action["name"] for action in _tool().get_actions_metadata()]
    assert names[-2:] == ["list_documents", "read_document"]


class TestEdgePaths:
    def test_name_patterns_come_from_each_source_config(self):
        from docsgpt.storage.db.source_config import RetrievalConfig

        tool = _tool(sources=[
            {"id": SOURCE, "retrieval": RetrievalConfig(name_pattern="(?P<p>[^_]+)_")},
            {"id": DOC, "retrieval": {"name_pattern": "(?P<q>.+)"}},
            {"id": "x", "retrieval": {"name_pattern": "  "}},
            "not a dict",
        ])
        assert tool._name_patterns() == {SOURCE: "(?P<p>[^_]+)_", DOC: "(?P<q>.+)"}

    def test_a_failed_listing_says_so(self):
        with patch.object(catalogue, "list_documents", side_effect=RuntimeError("down")):
            assert _tool().execute_action("list_documents") == "Listing failed: an internal error occurred."

    def test_a_cut_listing_says_so(self):
        found = {
            "rows": _rows(1), "total": 1, "documents": 9000, "truncated": True, "offset": 0, "limit": 50,
            "facets": {"types": [("pdf", 1)], "folders": [("Reports", 1)], "dates": ("", "")},
            "unavailable": [],
        }
        with patch.object(catalogue, "list_documents", return_value=found):
            result = _tool().execute_action("list_documents")
        assert "narrow the filters" in result and "Dates:" not in result

    def test_an_unknown_document_id(self):
        with patch.object(catalogue, "load_rows", return_value=([], 0)):
            result = _tool().execute_action("read_document", file=DOC)
        assert result == f"No document of these sources has the id {DOC}."

    def test_lookup_and_store_failures(self):
        with patch.object(InternalSearchTool, "_read_target", side_effect=RuntimeError("down")):
            assert _tool().execute_action("read_document", file="a") == "Reading failed: an internal error occurred."
        with patch.object(catalogue, "load_rows", return_value=(_rows(1), 1)), patch(
            "docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", side_effect=RuntimeError("down")
        ):
            result = _tool().execute_action("read_document", file="MODEL0X_IK10_Report.pdf")
        assert result == "Reading failed: an internal error occurred."

    def test_a_document_without_chunks(self):
        empty = FakeLexicalStore([])
        with patch.object(catalogue, "load_rows", return_value=(_rows(1), 1)), patch(
            "docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", return_value=empty
        ):
            result = _tool().execute_action("read_document", file="MODEL0X_IK10_Report.pdf")
        assert result.endswith("has no indexed text to read.")

    def test_withheld_passages(self):
        with patch.object(catalogue, "load_rows", return_value=(_rows(1), 1)), patch(
            "docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", return_value=_store()
        ):
            result = _tool(retrieval_screen=lambda entries: []).execute_action(
                "read_document", file="MODEL0X_IK10_Report.pdf", query="CPU",
            )
        assert result == "The passages found were withheld by a retrieval control."



class TestReviewFixes:
    def test_sources_without_a_catalog_are_named_as_not_counted(self):
        found = {
            "rows": _rows(1), "total": 1, "documents": 1, "truncated": False, "offset": 0, "limit": 50,
            "facets": {"types": [("pdf", 1)], "folders": [("Reports", 1)], "dates": ("", "")},
            "unavailable": [DOC],
        }
        with patch.object(catalogue, "list_documents", return_value=found), patch.object(
            InternalSearchTool, "_source_names", return_value={DOC: "Legacy"}
        ):
            result = _tool().execute_action("list_documents")
        assert "1 source(s) have no document catalog yet" in result and '"Legacy"' in result

    def test_an_empty_result_of_a_cut_scan_says_so(self):
        found = {
            "rows": [], "total": 0, "documents": 9000, "truncated": True, "offset": 0, "limit": 50,
            "facets": {"types": [], "folders": [], "dates": ("", "")}, "unavailable": [],
        }
        with patch.object(catalogue, "list_documents", return_value=found):
            result = _tool().execute_action("list_documents", doc_type="pdf")
        assert result.startswith("None of the 9,000 documents") and "more matches than are read" in result

    def test_a_part_number_is_found_inside_the_named_document(self):
        _, result = TestReadDocument()._read(_rows(1), file="MODEL0X_IK10_Report.pdf", query="SSC339G")
        assert "SSC339G" in result

    def test_a_document_past_the_chunk_cap_says_it_was_cut(self, monkeypatch):
        from docsgpt.agents.tools import internal_search

        monkeypatch.setattr(internal_search, "READ_MAX_CHUNKS", 1)
        store = FakeLexicalStore([chunk("alpha CPU", DOC, "R", ordinal=0), chunk("beta", DOC, "R", ordinal=1)])
        with patch.object(catalogue, "load_rows", return_value=(_rows(1), 1)), patch(
            "docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", return_value=store
        ):
            found = _tool().execute_action("read_document", file="MODEL0X_IK10_Report.pdf", query="CPU")
            missing = _tool().execute_action("read_document", file="MODEL0X_IK10_Report.pdf", query="beta")
        assert found.endswith("Only the first 1 chunks of the document were read.")
        assert "(only its first 1 chunks were read)" in missing

    def test_a_read_passage_carries_its_connector_labels(self):
        from docsgpt.connectors.attribution import ConnectorLabelCache

        with patch.object(ConnectorLabelCache, "for_source", return_value={"source_name": "Drive docs"}):
            tool, _ = TestReadDocument()._read(_rows(1), file="MODEL0X_IK10_Report.pdf", query="CPU")
        assert tool.retrieved_docs[0]["source_name"] == "Drive docs"

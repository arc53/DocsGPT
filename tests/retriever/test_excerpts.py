"""Excerpt windows inside the top documents (``docsgpt.retriever.excerpts``)."""

import pytest

from docsgpt.retriever import excerpts
from docsgpt.retriever.excerpts import (
    best_excerpts,
    choose_documents,
    document_lines,
    document_start,
    excerpt_of,
    excerpts_for_source,
    ordered_chunks,
    sent_check,
    topic_terms,
    windows,
)
from docsgpt.retriever.lexical_rank import rank_source
from tests.retriever.lexical_fakes import FakeLexicalStore, chunk

pytestmark = pytest.mark.unit


def _row(row_id, text, doc="d1", title="Report", **meta):
    return {"doc_id": str(row_id), "text": text, "metadata": {"doc_id": doc, "title": title, **meta}}


def _table_report(rows=40, doc="d1", title="Satatya_MODEL1X_IK10_Report"):
    """A long table report: many near-identical rows, one of which is about the CPU."""
    lines = [f"Row {n} | Component housing part {n} | Manufacturer Acme | Pass" for n in range(rows)]
    lines[27] = "Row 27 | CPU processor SSC339G | Manufacturer SigmaStar | Pass"
    text = "\n".join(lines)
    half = len(text) // 2
    cut = text.rfind("\n", 0, half) + 1
    return [_row(1, text[:cut], doc, title), _row(2, text[cut:], doc, title)]


class TestLines:
    def test_chunks_are_laid_in_document_order(self):
        chunks = [
            _row(9, "second", ordinal=1, char_start=6, char_end=12),
            _row(3, "first", ordinal=0, char_start=0, char_end=5),
            _row(1, "legacy"),
        ]
        assert [line for line, _ in document_lines(ordered_chunks(chunks))] == ["first", "second", "legacy"]

    def test_an_overlap_with_the_chunk_before_is_read_once(self):
        chunks = [
            _row(1, "alpha\nbeta\n", ordinal=0, char_start=0, char_end=11),
            _row(2, "beta\ngamma", ordinal=1, char_start=6, char_end=16),
        ]
        assert [line for line, _ in document_lines(chunks)] == ["alpha", "beta", "gamma"]

    def test_small_children_join_back_into_their_text(self):
        """``parent_child`` children are consecutive cuts a few hundred characters long."""
        text = "line one\nline two\nline three\n"
        chunks = [_row(i + 1, piece, ordinal=i, char_start=start, char_end=start + len(piece))
                  for i, (start, piece) in enumerate([(0, text[:9]), (9, text[9:18]), (18, text[18:])])]
        assert [line for line, _ in document_lines(chunks)] == ["line one", "line two", "line three"]

    def test_windows_overlap_and_cover_every_line(self):
        lines = [(f"line {n} " + "x" * 90, 0) for n in range(20)]
        spans = windows(lines, size=300, step=150)
        assert spans[0][0] == 0 and spans[-1][1] == 20
        assert all(b[0] < a[1] for a, b in zip(spans, spans[1:]))


class TestTerms:
    def test_codes_names_digits_and_framing_words_go(self):
        terms = topic_terms("What are the details of the CPU used in MODEL1X IK10 report 2024?", {"satatya"})
        assert terms == ["cpu"]


class TestBestExcerpts:
    def test_the_row_asked_about_is_found(self):
        documents = [("d1", _table_report())]
        found = best_excerpts("Which CPU is used in MODEL1X?", documents)
        assert found and "SSC339G" in found[0].text
        assert found[0].document == "d1"

    def test_context_lines_surround_the_window(self, monkeypatch):
        monkeypatch.setattr(excerpts, "CONTEXT_BEFORE", 1)
        monkeypatch.setattr(excerpts, "CONTEXT_AFTER", 1)
        found = best_excerpts("CPU processor", [("d1", _table_report())], limit=1)
        assert "Row 26" in found[0].text or "Row 25" in found[0].text

    def test_a_window_only_from_chunks_already_sent_is_dropped(self):
        report = _table_report()
        is_sent = sent_check([report[0]["text"], report[1]["text"]])
        assert best_excerpts("CPU processor", [("d1", report)], is_sent) == []

    def test_a_parent_window_sent_whole_counts_its_children_as_sent(self):
        is_sent = sent_check(["parent window holding child text and more"])
        assert is_sent({"text": "child text"}) and not is_sent({"text": "other"})

    def test_no_topic_word_no_excerpt(self):
        assert best_excerpts("MODEL1X IK10 report", [("d1", _table_report())]) == []

    def test_overlapping_windows_are_kept_once(self):
        found = best_excerpts("CPU processor SigmaStar", [("d1", _table_report())], limit=4)
        spans = [excerpt.text for excerpt in found]
        assert len(spans) == len(set(spans))

    def test_a_long_document_is_read_around_its_best_chunks(self, monkeypatch):
        monkeypatch.setattr(excerpts, "LONG_DOCUMENT_CHARS", 100)
        monkeypatch.setattr(excerpts, "LONG_DOCUMENT_KEEP_CHARS", 10)
        chunks = [_row(i, f"chunk {i} text here") for i in range(1, 11)]
        kept = excerpts._limit_long(chunks, {"6": 5.0})
        assert [chunk["doc_id"] for chunk in kept] == ["5", "6", "7"]


class TestChooseDocuments:
    def test_documents_naming_the_code_win(self):
        chunks = {
            "a": [_row(1, "text", "a", "Other_Report")],
            "b": [_row(2, "text", "b", "MODEL1X_Report")],
            "c": [_row(3, "mentions model1x inside", "c", "Third")],
        }
        assert choose_documents(["a", "b", "c"], chunks, ["model1x"]) == ["b"]
        assert choose_documents(["a", "c"], chunks, ["model1x"]) == ["c"]
        assert choose_documents(["a", "c"], chunks, []) == ["a", "c"]


def test_excerpts_for_a_ranked_source():
    report_chunks = [
        chunk(text, "d1", "Satatya_MODEL1X_IK10_Report", ordinal=i)
        for i, text in enumerate(row["text"] for row in _table_report())
    ]
    others = [chunk(f"Unrelated chunk {n} about shipping", f"x{n}", f"Other {n}") for n in range(20)]
    store = FakeLexicalStore(report_chunks + others)
    question = "Which CPU is used in MODEL1X?"
    _, report = rank_source(store, question)
    found = excerpts_for_source(store, report, question)
    assert found and "SSC339G" in found[0].text and found[0].chunk["metadata"]["doc_id"] == "d1"


class TestExcerptOf:
    def test_a_short_passage_is_shown_whole(self):
        assert excerpt_of("short text", "anything") == "short text"

    def test_the_matched_child_is_centred(self):
        text = "\n".join(f"filler line {n} " + "z" * 60 for n in range(60))
        child = "filler line 40 " + "z" * 60
        shown = excerpt_of(text, "query", focus=child, size=400)
        assert child in shown and shown.startswith("[...]") and shown.endswith("[...]")

    def test_without_a_child_the_best_lines_are_shown(self):
        text = "\n".join(["header " * 20] * 10 + ["the CPU is SSC339G"] + ["footer " * 20] * 10)
        shown = excerpt_of(text, "cpu", size=300)
        assert "SSC339G" in shown and len(shown) < 700

    def test_without_a_child_handles_crlf_line_endings(self):
        lines = [f"Row {n:03d} filler text" for n in range(250)]
        lines[230] = "Row 230 CPU processor SSC339G SigmaStar"
        shown = excerpt_of("\r\n".join(lines), "CPU processor SSC339G", size=300)
        assert "SSC339G" in shown
        assert shown.startswith("[...]\n") and shown.endswith("\n[...]")
        assert len(shown) <= 300 + excerpts.HIT_SLACK + 20

    def test_without_a_child_handles_bare_cr_line_endings(self):
        lines = [f"Row {n:03d} filler text" for n in range(250)]
        lines[230] = "Row 230 CPU processor SSC339G SigmaStar"
        shown = excerpt_of("\r".join(lines), "CPU processor SSC339G", size=300)
        assert "SSC339G" in shown
        assert shown.startswith("[...]\n") and shown.endswith("\n[...]")
        assert len(shown) <= 300 + excerpts.HIT_SLACK + 20

    def test_without_a_child_at_end_with_trailing_crlf_omits_trailing_ellipsis(self):
        lines = [f"Row {n:03d} filler text" for n in range(250)]
        lines[-1] = "Row 249 CPU processor SSC339G SigmaStar"
        shown = excerpt_of("\r\n".join(lines) + "\r\n", "CPU processor SSC339G", size=300)
        assert "SSC339G" in shown
        assert shown.startswith("[...]\n") and not shown.endswith("[...]")


def test_document_start():
    text, first = document_start([_row(1, "a\nb"), _row(2, "c")], size=3)
    assert text == "a\nb" and first["doc_id"] == "1"
    assert document_start([]) == ("", None)


class TestEdges:
    def test_odd_row_ids_and_empty_inputs(self):
        assert excerpts._location({"doc_id": "x1", "metadata": {}})[3] == 0
        assert excerpts._document_names([]) == set()
        assert excerpts._bm25([], [["a"]]) == [0.0]

    def test_a_source_ranked_to_no_document_has_no_excerpt(self):
        from types import SimpleNamespace

        report = SimpleNamespace(ranked_documents=[])
        assert excerpts_for_source(FakeLexicalStore([]), report, "anything") == []

    def test_a_window_of_one_endless_line_is_still_cut(self):
        text = "short\n" + "x" * 5000 + "\nend"
        shown = excerpt_of(text, "nothing matches", size=200)
        assert len(shown) <= 200 + excerpts.HIT_SLACK + 20



class TestReviewFixes:
    def test_a_line_cut_between_two_children_is_one_line_again(self):
        text = "the microprocessor is SSC339G\nnext line"
        chunks = [
            _row(1, text[:9], ordinal=0, char_start=0, char_end=9),
            _row(2, text[9:], ordinal=1, char_start=9, char_end=len(text)),
        ]
        assert document_lines(chunks) == [("the microprocessor is SSC339G", 0), ("next line", 1)]
        assert document_start(chunks)[0].startswith("the microprocessor")

    def test_a_window_ranked_up_by_its_name_alone_does_not_stop_the_scan(self):
        falcon = [_row(1, "\n".join(f"filler {n}" for n in range(20)), "f", "Falcon")]
        other = [_row(2, "\n".join(f"torque spec {n} Nm" for n in range(3)), "o", "Other")]
        found = best_excerpts("Falcon torque", [("f", falcon), ("o", other)])
        assert found and found[0].document == "o"

    def test_only_returned_excerpts_block_the_windows_that_overlap_them(self):
        report = _table_report()
        first = report[0]["text"]
        found = best_excerpts("CPU processor Component", [("d1", report)], sent_check([first]), limit=4)
        assert found and all(excerpt.chunk["doc_id"] == "2" or "CPU" in excerpt.text for excerpt in found)

    def test_codes_are_kept_when_reading_a_known_document(self):
        report = _table_report()
        assert best_excerpts("SSC339G", [("d1", report)]) == []
        found = best_excerpts("SSC339G", [("d1", report)], keep_codes=True)
        assert found and "SSC339G" in found[0].text

    def test_a_cut_long_line_keeps_what_matched(self):
        text = "intro\n" + "x " * 2000 + " the CPU is SSC339G " + "y " * 2000 + "\nend"
        shown = excerpt_of(text, "cpu", size=300)
        assert "SSC339G" in shown

    def test_the_preview_keeps_long_lines_whole(self):
        text, _ = document_start([_row(1, "z" * 2000)], size=5000)
        assert len(text) == 2000

    def test_under_a_document_filter_only_its_chunks_are_read(self):
        from types import SimpleNamespace

        store = FakeLexicalStore([
            chunk("CPU processor SSC339G row", "d1", "Report"),
            chunk("CPU processor other row", "d2", "Report"),
        ])
        report = SimpleNamespace(
            ranked_documents=["d1", "d2"], analysis=SimpleNamespace(identifiers=[]), stage_scores={}, doc_ids=["d2"],
        )
        found = excerpts_for_source(store, report, "CPU processor")
        assert {excerpt.document for excerpt in found} == {"d2"}



class TestSecondReview:
    def test_a_joined_line_longer_than_the_cap_keeps_all_its_text(self):
        first, second = "a " * 500, "b " * 250 + "the CPU is SSC339G " + "c " * 200
        chunks = [
            _row(1, first, ordinal=0, char_start=0, char_end=len(first)),
            _row(2, second, ordinal=1, char_start=len(first), char_end=len(first) + len(second)),
        ]
        lines = document_lines(chunks)
        assert all(len(line) <= excerpts.LINE_MAX_CHARS for line, _ in lines)
        assert any("SSC339G" in line for line, _ in lines)
        found = best_excerpts("CPU", [("d1", chunks)], keep_codes=True)
        assert found and "SSC339G" in found[0].text

    def test_a_window_running_on_into_an_unsent_chunk_is_kept(self):
        first, second = "Row header " * 10, " continues with the CPU SSC339G row"
        chunks = [
            _row(1, first, ordinal=0, char_start=0, char_end=len(first)),
            _row(2, second, ordinal=1, char_start=len(first), char_end=len(first) + len(second)),
        ]
        found = best_excerpts("CPU", [("d1", chunks)], sent_check([first]))
        assert found and "SSC339G" in found[0].text and found[0].chunk["doc_id"] == "1"



def test_a_word_at_a_hard_cut_stays_whole_in_one_piece():
    line = "x-" * 599 + "CPU" + "-y" * 700
    lines = document_lines([_row(1, line)])
    assert any("CPU" in piece for piece, _ in lines)
    found = best_excerpts("CPU", [("d1", [_row(1, line)])], keep_codes=True)
    assert found and "CPU" in found[0].text

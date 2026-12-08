"""Chunk positions and locators (D18), small-section merging (D19), file-level keys off chunks (D20)."""

import pytest

from docsgpt.parser.chunk_locators import (
    PARSED_TEXT_JOINER,
    Layout,
    chunk_metadata,
    layout_from_metadata,
    locate_pieces,
    markdown_heading_spans,
    markdown_table_row_spans,
    page_spans,
    segment_spans,
)
from docsgpt.parser.chunking import Chunker
from docsgpt.parser.chunking_strategies import MarkdownChunker, ParentChildChunker, RecursiveChunker
from docsgpt.parser.schema.base import Document
from docsgpt.parser.tokenization import HuggingFaceCounter
from tests.parser.counter_fakes import CharTokenizer


def _chars(chunker):
    """One token per character, so budgets are lengths."""
    chunker.counter = HuggingFaceCounter(CharTokenizer(), "chars")
    return chunker


def _text(size: int) -> str:
    return "".join(chr(ord("a") + i % 26) for i in range(size))


@pytest.mark.unit
class TestClassicOverlap:
    def test_each_chunk_after_the_first_repeats_the_overlap_and_stays_in_budget(self):
        text = _text(100)
        chunker = _chars(Chunker(max_tokens=30, min_tokens=0, chunk_overlap=10))

        chunks = chunker.chunk([Document(text=text, extra_info={"source": "a.txt"})])

        assert len(chunks) > 1
        for previous, chunk in zip(chunks, chunks[1:]):
            assert chunk.extra_info["char_start"] == previous.extra_info["char_end"] - 10
            assert chunk.text[:10] == previous.text[-10:]
        for chunk in chunks:
            meta = chunk.extra_info
            assert len(chunk.text) <= 30
            assert text[meta["char_start"]:meta["char_end"]] == chunk.text
        assert chunks[0].extra_info["char_start"] == 0
        assert chunks[-1].extra_info["char_end"] == len(text)

    def test_no_overlap_cuts_end_to_end(self):
        text = _text(100)
        chunks = _chars(Chunker(max_tokens=30, min_tokens=0)).chunk([Document(text=text)])

        assert "".join(chunk.text for chunk in chunks) == text
        for previous, chunk in zip(chunks, chunks[1:]):
            assert chunk.extra_info["char_start"] == previous.extra_info["char_end"]

    def test_overlap_is_held_to_half_the_budget(self):
        assert Chunker(max_tokens=30, chunk_overlap=500).chunk_overlap == 15


@pytest.mark.unit
class TestPositions:
    def test_ordinals_count_a_documents_chunks_from_zero_across_its_parsed_parts(self):
        chunker = _chars(Chunker(max_tokens=20, min_tokens=0))
        docs = [
            Document(text=_text(50), extra_info={"source": "a.md", "doc_id": "A"}),
            Document(text=_text(30), extra_info={"source": "a.md", "doc_id": "A"}),
            Document(text=_text(30), extra_info={"source": "b.md", "doc_id": "B"}),
        ]

        chunks = chunker.chunk(docs)

        by_doc = {}
        for chunk in chunks:
            by_doc.setdefault(chunk.extra_info["doc_id"], []).append(chunk.extra_info["ordinal"])
        assert by_doc["A"] == list(range(len(by_doc["A"])))
        assert by_doc["B"] == [0, 1]

    def test_a_blank_chunk_gets_no_ordinal(self):
        chunks = _chars(Chunker(max_tokens=20, min_tokens=0)).chunk(
            [Document(text="  ", extra_info={"source": "a"}), Document(text="x", extra_info={"source": "a"})]
        )
        assert "ordinal" not in chunks[0].extra_info
        assert chunks[1].extra_info["ordinal"] == 0

    def test_ranges_count_in_the_files_parsed_text(self):
        items = ["first item", "second one"]
        parsed = PARSED_TEXT_JOINER.join(items)
        layout = Layout()
        docs = [
            Document(text=items[0], extra_info={"source": "f"}, layout=layout.at(0)),
            Document(text=items[1], extra_info={"source": "f"}, layout=layout.at(len(items[0]) + 1)),
        ]

        chunks = _chars(Chunker(max_tokens=100, min_tokens=0)).chunk(docs)

        for chunk in chunks:
            assert parsed[chunk.extra_info["char_start"]:chunk.extra_info["char_end"]] == chunk.text

    def test_file_level_keys_stay_off_chunks_and_the_parse_record_rides_along(self):
        record = {"engine": "tesseract", "ocr": {"pages": 3, "requests": 3}}
        doc = Document(
            text=_text(40),
            extra_info={
                "source": "scan.pdf", "title": "Scan", "ocr_pages": 3, "ocr_requests": 3,
                "ocr_prompt_tokens": 900, "pdf_pages": 3, "parse_engine": "tesseract",
                "transcript_segments": [{"start": 0, "end": 1, "text": "x"}], "parse_warnings": ["w"],
            },
            parse=record,
        )

        chunks = _chars(Chunker(max_tokens=15, min_tokens=0)).chunk([doc])

        for chunk in chunks:
            assert not any(key.startswith(("ocr_", "transcript_")) for key in chunk.extra_info)
            assert {"pdf_pages", "parse_engine", "parse_warnings"}.isdisjoint(chunk.extra_info)
            assert chunk.extra_info["title"] == "Scan"
            assert chunk.parse is record
            assert chunk.to_vector_format().parse is record

    def test_page_locators_follow_the_pages_a_chunk_covers(self):
        pages = [_text(30), _text(30), _text(30)]
        text = "\n\n".join(pages)
        layout = Layout(spans=layout_from_metadata({"pages": page_spans(pages, "\n\n")}))

        chunks = _chars(Chunker(max_tokens=40, min_tokens=0)).chunk(
            [Document(text=text, extra_info={"source": "p.pdf"}, layout=layout)]
        )

        locs = [chunk.extra_info["loc"] for chunk in chunks]
        assert locs[0]["page_start"] == 1
        assert locs[-1]["page_end"] == 3
        for previous, loc in zip(locs, locs[1:]):
            assert loc["page_start"] >= previous["page_start"]
            assert loc["page_start"] <= loc["page_end"]
        assert [chunk.extra_info["ordinal"] for chunk in chunks] == list(range(len(chunks)))

    def test_no_layout_means_no_loc(self):
        chunks = _chars(Chunker(max_tokens=40, min_tokens=0)).chunk([Document(text=_text(10))])
        assert "loc" not in chunks[0].extra_info

    def test_strategy_chunkers_give_positions_too(self):
        text = "Para one is here.\n\nPara two is here.\n\nPara three is here."
        for chunker in (RecursiveChunker(max_tokens=20, min_tokens=0), MarkdownChunker(max_tokens=20)):
            chunks = _chars(chunker).chunk([Document(text=text, extra_info={"source": "x"})])
            assert [chunk.extra_info["ordinal"] for chunk in chunks] == list(range(len(chunks)))
            for chunk in chunks:
                assert text[chunk.extra_info["char_start"]:chunk.extra_info["char_end"]] == chunk.text

    def test_without_overlap_a_repeated_piece_is_looked_for_after_the_previous_one(self):
        pieces = ["abab"] * 3
        assert locate_pieces("abababababab", pieces) == [(0, 4), (2, 6), (4, 8)]
        assert locate_pieces("abababababab", pieces, overlapping=False) == [(0, 4), (4, 8), (8, 12)]

    def test_repeated_chunks_of_a_strategy_chunker_without_overlap_keep_their_own_ranges(self):
        text = "ab " * 60
        for chunker in (RecursiveChunker(max_tokens=30, min_tokens=0), MarkdownChunker(max_tokens=30)):
            chunks = _chars(chunker).chunk([Document(text=text, extra_info={"source": "x"})])

            ranges = [(chunk.extra_info["char_start"], chunk.extra_info["char_end"]) for chunk in chunks]
            assert len(set(chunk.text for chunk in chunks)) == 1
            assert ranges == [(start, start + 30) for start in range(0, len(text), 30)]

    def test_children_of_one_parent_window_share_its_id(self):
        chunker = _chars(ParentChildChunker(max_tokens=20, min_tokens=5))
        chunks = chunker.chunk([Document(text=_text(40), extra_info={"source": "x", "doc_id": "D"})])

        by_parent = {}
        for chunk in chunks:
            by_parent.setdefault(chunk.extra_info["parent_id"], []).append(chunk.extra_info["parent_text"])
        assert len(by_parent) == 2
        for texts in by_parent.values():
            assert len(set(texts)) == 1

    def test_children_of_repeated_text_keep_their_own_ranges(self):
        text = "a" * 8 + " " + "a" * 8
        chunker = _chars(ParentChildChunker(max_tokens=8, min_tokens=4))
        chunks = chunker.chunk([Document(text=text, extra_info={"source": "x"})])

        ranges = [(chunk.extra_info["char_start"], chunk.extra_info["char_end"]) for chunk in chunks]
        assert ranges[:2] == [(0, 4), (4, 8)]
        assert ranges == sorted(set(ranges))
        for chunk in chunks:
            assert text[chunk.extra_info["char_start"]:chunk.extra_info["char_end"]] == chunk.text


@pytest.mark.unit
class TestMergeSmallSections:
    def _sections(self, items, paths):
        parsed = PARSED_TEXT_JOINER.join(items)
        spans = []
        cursor = 0
        for item, path in zip(items, paths):
            spans.append([cursor, cursor + len(item), path])
            cursor += len(item) + len(PARSED_TEXT_JOINER)
        layout = Layout(spans=layout_from_metadata({"headings": spans}))
        docs, cursor = [], 0
        for item in items:
            docs.append(Document(text=item, extra_info={"source": "g.md"}, layout=layout.at(cursor, section=True)))
            cursor += len(item) + len(PARSED_TEXT_JOINER)
        return parsed, docs

    def test_tiny_sections_merge_up_to_min_tokens_under_their_common_heading_path(self):
        items = ["Guide\nintro", "Install\nrun it", "Linux\napt get", "Usage\n" + _text(40)]
        paths = [["Guide"], ["Guide", "Install"], ["Guide", "Install", "Linux"], ["Guide", "Usage"]]
        parsed, docs = self._sections(items, paths)

        chunks = _chars(Chunker(max_tokens=60, min_tokens=30)).chunk(docs)

        assert chunks[0].text == PARSED_TEXT_JOINER.join(items[:3])
        assert chunks[0].extra_info["loc"]["heading_path"] == ["Guide"]
        assert chunks[1].text == items[3]
        assert chunks[1].extra_info["loc"]["heading_path"] == ["Guide", "Usage"]
        for chunk in chunks:
            assert parsed[chunk.extra_info["char_start"]:chunk.extra_info["char_end"]] == chunk.text

    def test_a_merge_never_passes_max_tokens(self):
        items = ["A\n" + _text(10), "B\n" + _text(10), "C\n" + _text(10)]
        _, docs = self._sections(items, [["A"], ["B"], ["C"]])

        chunks = _chars(Chunker(max_tokens=26, min_tokens=100)).chunk(docs)

        assert [chunk.text for chunk in chunks] == [PARSED_TEXT_JOINER.join(items[:2]), items[2]]

    def test_sections_of_two_files_never_merge(self):
        _, first = self._sections(["A\nx"], [["A"]])
        _, second = self._sections(["B\ny"], [["B"]])
        chunks = _chars(Chunker(max_tokens=60, min_tokens=50)).chunk(first + second)
        assert [chunk.text for chunk in chunks] == ["A\nx", "B\ny"]


@pytest.mark.unit
class TestLayoutsFromText:
    def test_markdown_heading_paths_nest_and_skip_code(self):
        text = "intro\n# Guide\nbody\n## Install\n```\n# not a heading\n```\n### Linux\napt\n## Usage\nrun\n"
        spans = markdown_heading_spans(text)

        # The intro is under no heading: an empty path, so a chunk taking it in names none.
        assert [path for _, _, path in spans] == [
            [], ["Guide"], ["Guide", "Install"], ["Guide", "Install", "Linux"], ["Guide", "Usage"],
        ]
        assert spans[0][:2] == [0, text.index("# Guide")]
        assert text[spans[2][0]:spans[2][1]].startswith("## Install")
        assert spans[-1][1] == len(text)

    def test_spreadsheet_rows_are_numbered_as_the_sheet_numbers_them(self):
        text = (
            "## Alpha\n\n| name | qty |\n| --- | --- |\n| apple | 1 |\n| pear | 2 |\n\n"
            "## Beta\n\n| k | v |\n| --- | --- |\n| x | 1 |\n"
        )
        sources = [
            ("Alpha", iter([(1, ["name", "qty"]), (2, ["apple", 1.0]), (3, ["pear", 2.0])])),
            ("Beta", iter([(4, ["k", "v"]), (5, ["x", 1.0])])),
        ]
        spans = markdown_table_row_spans(text, sources)

        assert [value for _, _, value in spans] == [
            ["Alpha", 1], ["Alpha", 2], ["Alpha", 3], ["Beta", 4], ["Beta", 5],
        ]
        assert text[spans[2][0]:spans[2][1]] == "| pear | 2 |"
        layout = Layout(spans=layout_from_metadata({"rows": spans}))
        assert layout.loc(spans[1][0], spans[2][1]) == {"sheet": "Alpha", "row_start": 2, "row_end": 3}
        # Rows of two sheets: no one sheet to name, so no rows either.
        assert layout.loc(spans[0][0], spans[3][1]) is None

    def test_a_csv_has_rows_and_no_sheet(self):
        source = [(None, iter([(1, ["a", "b"]), (2, ["1", "2"])]))]
        spans = markdown_table_row_spans("| a | b |\n| --- | --- |\n| 1 | 2 |\n", source, sheets=False)
        layout = Layout(spans=layout_from_metadata({"rows": spans}))
        assert layout.loc(0, 100) == {"row_start": 1, "row_end": 2}

    def test_audio_segments_are_found_in_order(self):
        segments = [
            {"start": 0.0, "end": 2.5, "text": "Hello there.", "speaker": "A"},
            {"start": 2.5, "end": 5.0, "text": "General Kenobi.", "speaker": "B"},
            {"start": 5.0, "end": 6.0, "text": "Hello there."},
        ]
        text = "Hello there. General Kenobi. Hello there."
        spans = segment_spans(text, segments)

        assert [span[0] for span in spans] == [0, 13, 29]
        layout = Layout(spans=layout_from_metadata({"segments": spans}))
        assert layout.loc(0, 12) == {"t_start": 0.0, "t_end": 2.5, "speaker": "A"}
        assert layout.loc(0, 28) == {"t_start": 0.0, "t_end": 5.0}
        # A chunk cutting through a segment takes the share of its time its characters cover.
        assert layout.loc(0, 6) == {"t_start": 0.0, "t_end": 1.25, "speaker": "A"}
        assert layout.loc(6, 12)["t_start"] == 1.25

    def test_locate_pieces_allows_overlap_and_misses(self):
        assert locate_pieces("abcdefabc", ["abc", "cdef", "zzz", "abc"]) == [(0, 3), (2, 6), None, (6, 9)]

    def test_chunk_metadata_drops_file_level_and_old_positions(self):
        meta = {"title": "t", "ocr_pages": 1, "transcript_language": "en", "ordinal": 4, "loc": {}, "layout": {}}
        assert chunk_metadata(meta) == {"title": "t"}

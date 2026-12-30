"""Chunk positions and locators (D18), small-section merging (D19), file-level keys off chunks (D20)."""

from unittest.mock import patch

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
    spreadsheet_rows,
)
from docsgpt.parser.chunking import Chunker
from docsgpt.parser.chunking_strategies import (
    MarkdownChunker,
    ParentChildChunker,
    RecursiveChunker,
    SemanticChunker,
)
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

    def test_semantic_chunks_of_a_repeated_passage_keep_their_own_ranges_with_an_overlap_set(self):
        # The semantic chunker never overlaps its chunks, whatever ``chunk_overlap`` says.
        text = "Same words here. " * 8
        chunker = _chars(SemanticChunker(max_tokens=34, min_tokens=0, chunk_overlap=5))
        with patch("docsgpt.vectorstore.base.get_embeddings", return_value=_SentenceEmbeddings()):
            chunks = chunker.chunk([Document(text=text, extra_info={"source": "x"})])

        ranges = [(chunk.extra_info["char_start"], chunk.extra_info["char_end"]) for chunk in chunks]
        assert len(set(chunk.text for chunk in chunks)) == 1
        assert ranges == [(start, start + 34) for start in range(0, len(text), 34)]

    def test_a_recursive_chunk_that_leaves_a_blank_run_out_spans_it(self):
        text = "alpha beta.\n\n\n\ngamma delta.\n\n" + "z" * 20
        layout = Layout(spans=layout_from_metadata({"pages": [[0, 20, 1], [20, len(text), 2]]}))
        chunker = _chars(RecursiveChunker(max_tokens=30, min_tokens=0))

        chunks = chunker.chunk([Document(text=text, extra_info={"source": "x"}, layout=layout)])

        # The blank "\n\n" between the paragraphs is left out of the first chunk's text, as before.
        assert [chunk.text for chunk in chunks] == ["alpha beta.\n\ngamma delta.\n\n", "z" * 20]
        first, second = (chunk.extra_info for chunk in chunks)
        assert (first["char_start"], first["char_end"]) == (0, 29)
        assert first["loc"] == {"page_start": 1, "page_end": 2}
        assert (second["char_start"], second["char_end"]) == (29, 49)
        assert text[29:49] == chunks[1].text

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

    @pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16"])
    def test_csv_rows_are_read_in_the_encoding_of_the_byte_order_mark(self, tmp_path, encoding):
        path = tmp_path / "data.csv"
        path.write_bytes("name;note\r\n\r\nx;Caf\u00e9\r\n".encode(encoding))
        [(sheet, rows)] = spreadsheet_rows(path)
        assert (sheet, list(rows)) == (None, [(1, ["name", "note"]), (3, ["x", "Caf\u00e9"])])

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


# ---------------------------------------------------------------------------
# Ranges of the strategy chunkers over varied documents
# ---------------------------------------------------------------------------

_WORDS = ["ab", "invoice", "total", "Disclaimer:", "confidential.", "Intro", "section.", "Done!", "Why?"]
_BREAKS = ["\n", "\n\n", "\n\n\n\n", "   \n", "\t\n\n", "\n \n", "  "]
_HEADINGS = ["# Title\n", "## Sub\n", "### Deep\n", "#### \n"]
_REPEATED = "Disclaimer: this report is confidential and intended only for the named recipient.\n\n"
_FENCE = "```\n# not a heading\ncode()\n```\n"


def _synthetic_texts():
    """Documents with headings, fenced code, blank runs and repeated paragraphs, the same on every run."""
    import random

    rng = random.Random(8)
    texts = ["ab " * 150, _REPEATED * 12, "# Only\n\n" + ("x " * 90 + "\n\n\n\n") * 3]
    for _ in range(12):
        parts = []
        for _ in range(rng.randint(30, 400)):
            roll = rng.random()
            if roll < 0.06:
                parts.append(rng.choice(_HEADINGS))
            elif roll < 0.10:
                parts.append(_REPEATED)
            elif roll < 0.12:
                parts.append(_FENCE)
            elif roll < 0.27:
                parts.append(rng.choice(_BREAKS))
            else:
                parts.append(rng.choice(_WORDS) + " ")
        texts.append("".join(parts))
    return texts


def _counter(name):
    if name == "chars":
        return HuggingFaceCounter(CharTokenizer(), "chars")
    if name == "chars-no-space":
        # WordPiece gives whitespace no token: a blank run is free, so it can end up a piece of its own.
        return HuggingFaceCounter(CharTokenizer(skip_whitespace=True), "chars-no-space")
    from docsgpt.parser.tokenization import TiktokenCounter
    from tests.parser.counter_fakes import real_cl100k

    real_cl100k()
    return TiktokenCounter()


class _SentenceEmbeddings:
    """Deterministic vectors that differ from sentence to sentence, so the semantic chunker finds breakpoints."""

    def embed_documents(self, sentences):
        return [[float(len(s) % 5) + 0.5, float(sum(map(ord, s)) % 3) + 0.5] for s in sentences]


_CHUNKERS = {
    "markdown/0": lambda: MarkdownChunker(max_tokens=60, min_tokens=0),
    "markdown/10": lambda: MarkdownChunker(max_tokens=60, min_tokens=0, chunk_overlap=10),
    "recursive/0": lambda: RecursiveChunker(max_tokens=60, min_tokens=0),
    "recursive/10": lambda: RecursiveChunker(max_tokens=60, min_tokens=0, chunk_overlap=10),
    "semantic/0": lambda: SemanticChunker(max_tokens=60, min_tokens=0),
    "semantic/10": lambda: SemanticChunker(max_tokens=60, min_tokens=20, chunk_overlap=10),
    "classic/0": lambda: Chunker(max_tokens=60, min_tokens=0),
    "classic/10": lambda: Chunker(max_tokens=60, min_tokens=0, chunk_overlap=10),
    "parent_child": lambda: ParentChildChunker(max_tokens=60, min_tokens=15),
}


def _paged(text):
    """A layout of 100-character pages, so every chunk with a range has a location."""
    pages = [[start, min(start + 100, len(text)), number] for number, start in enumerate(range(0, len(text), 100), 1)]
    return Layout(spans=layout_from_metadata({"pages": pages}))


def _chunk_all(name, counter_name):
    chunker = _CHUNKERS[name]()
    chunker.counter = _counter(counter_name)
    with patch("docsgpt.vectorstore.base.get_embeddings", return_value=_SentenceEmbeddings()):
        return [
            (text, chunker.chunk([Document(text=text, doc_id=f"d{i}", extra_info={"source": f"{i}.md"},
                                           layout=_paged(text))]))
            for i, text in enumerate(_synthetic_texts())
        ]


def _digest(values) -> str:
    import hashlib
    import json

    return hashlib.sha256(json.dumps(values, sort_keys=True).encode("utf-8")).hexdigest()[:16]


#: What the chunkers cut before they gave ranges: the chunk text must not change, or every stored
#: chunk and embedding would differ on a re-ingest for no reason. The default and parent-child
#: chunkers keep their ranges and locations as well.
_UNCHANGED = {
    "classic/0:chars": "3b312097e5b3a035",
    "classic/0:chars-no-space": "78f56a9815f56fdc",
    "classic/0:cl100k": "3bddea24f6411712",
    "classic/10:chars": "170082729136bbe0",
    "classic/10:chars-no-space": "c76884cfd9ec4a2f",
    "classic/10:cl100k": "9997d2eb0e015b26",
    "markdown/0:chars": "d097b08fffe5442a",
    "markdown/0:chars-no-space": "f431501f26d454d8",
    "markdown/0:cl100k": "5b10cf056045e435",
    "markdown/10:chars": "d097b08fffe5442a",
    "markdown/10:chars-no-space": "f431501f26d454d8",
    "markdown/10:cl100k": "5b10cf056045e435",
    "parent_child:chars": "a706205317313e7f",
    "parent_child:chars-no-space": "21c5f67a46366934",
    "parent_child:cl100k": "eef2b77a2719e249",
    "recursive/0:chars": "1514346a24220f35",
    "recursive/0:chars-no-space": "6223a9c11fc5bfa6",
    "recursive/0:cl100k": "e0c90cf4dced8718",
    "recursive/10:chars": "14c2d629f13e66ce",
    "recursive/10:chars-no-space": "0e8e9f045430ef08",
    "recursive/10:cl100k": "9bfc21a419bdf9ba",
    "semantic/0:chars": "c8a1cf76e57a5394",
    "semantic/0:chars-no-space": "7d5f3fd604725cba",
    "semantic/0:cl100k": "3e66452f4a567fbb",
    "semantic/10:chars": "0e26bd2aaa26be40",
    "semantic/10:chars-no-space": "3c89bbb3a9c68bea",
    "semantic/10:cl100k": "e477ffc1795e849e",
}


@pytest.mark.unit
class TestStrategyRanges:
    @pytest.mark.parametrize("counter_name", ["chars", "chars-no-space", "cl100k"])
    @pytest.mark.parametrize("name", sorted(_CHUNKERS))
    def test_the_chunks_cut_stay_as_they_were(self, name, counter_name):
        out = _chunk_all(name, counter_name)

        if name.startswith(("classic", "parent_child")):
            positions = ("ordinal", "char_start", "char_end", "loc", "parent_id")
            values = [[c.text, {k: c.extra_info.get(k) for k in positions}] for _, chunks in out for c in chunks]
        else:
            values = [c.text for _, chunks in out for c in chunks]
        assert _digest(values) == _UNCHANGED[f"{name}:{counter_name}"]

    @pytest.mark.parametrize("counter_name", ["chars", "chars-no-space", "cl100k"])
    @pytest.mark.parametrize(
        "name", ["markdown/0", "markdown/10", "semantic/0", "semantic/10", "recursive/0", "recursive/10"]
    )
    def test_every_chunk_has_a_range_and_a_location(self, name, counter_name):
        overlap = _CHUNKERS[name]().chunk_overlap
        for text, chunks in _chunk_all(name, counter_name):
            # The semantic chunker falls back to the recursive one on fewer than two sentences
            # (the stub embeddings never fail).
            recursive = name.startswith("recursive") or (
                name.startswith("semantic") and len(SemanticChunker()._split_sentences(text)) < 2
            )
            ranges = []
            for chunk in chunks:
                meta = chunk.extra_info
                start, end = meta["char_start"], meta["char_end"]
                assert meta["loc"]["page_start"] == start // 100 + 1
                if recursive and end - start != len(chunk.text):
                    # Blank runs between its fragments are left out of the chunk's text, never anything else.
                    assert _without_blank_runs(text[start:end], chunk.text)
                else:
                    assert text[start:end] == chunk.text
                ranges.append((start, end))
            if not (recursive and overlap):
                # Each chunk starts at or after the end of the one before it.
                assert all(previous[1] <= current[0] for previous, current in zip(ranges, ranges[1:]))


def _without_blank_runs(span: str, chunk: str) -> bool:
    """Whether ``chunk`` is ``span`` with some whitespace left out, starting and ending where ``span`` does."""
    if not chunk or span[0] != chunk[0] or span[-1] != chunk[-1]:
        return False
    position = 0
    for char in span:
        if position < len(chunk) and char == chunk[position]:
            position += 1
        elif not char.isspace():
            return False
    return position == len(chunk)

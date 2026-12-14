"""The parse record each engine leaves on its file (G1, D20) and the locators its chunks get (D18)."""

import datetime
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from docsgpt.parser.chunking import Chunker
from docsgpt.parser.file import ocr_parser as op
from docsgpt.parser.file.audio_parser import AudioParser
from docsgpt.parser.file.bulk import SimpleDirectoryReader
from docsgpt.parser.file.docs_parser import PDFParser
from docsgpt.parser.file.markdown_parser import MarkdownParser
from docsgpt.parser.file.pdfium_parser import PdfiumTextParser
from docsgpt.parser.file.properties import document_properties
from docsgpt.parser.file.tabular_parser import ExcelParser
from docsgpt.parser.parse_record import build_parse_record
from docsgpt.parser.schema.base import Document
from docsgpt.storage.db.document_identity import records_from_chunks, stamp_chunk_metadata
from tests.parser.file.test_ocr_parser import FakeEngine, _text_pdf


def _read(path: Path, parser=None):
    """Read one file the way an ingest does; returns (reader, parsed documents)."""
    extractor = {path.suffix.lower(): parser} if parser is not None else None
    reader = SimpleDirectoryReader(
        input_files=[str(path)], base_dir=str(path.parent), file_extractor=extractor,
        file_metadata=lambda name: {"filename": name},
    )
    return reader, reader.load_data()


def _chunks(docs, max_tokens=12, min_tokens=0):
    return Chunker(max_tokens=max_tokens, min_tokens=min_tokens).chunk(docs)


def _record(docs):
    records = {id(doc.parse) for doc in docs}
    assert len(records) == 1, "one parse record per file"
    return docs[0].parse


def _three_page_pdf(tmp_path: Path) -> Path:
    return _text_pdf(tmp_path / "three.pdf", pages=3, lines=8)


def _assert_pages_cover_one_to_three(chunks):
    locs = [chunk.extra_info["loc"] for chunk in chunks]
    assert locs[0]["page_start"] == 1
    assert locs[-1]["page_end"] == 3
    for previous, loc in zip(locs, locs[1:]):
        assert previous["page_start"] <= loc["page_start"] <= loc["page_end"]
    assert [chunk.extra_info["ordinal"] for chunk in chunks] == list(range(len(chunks)))


@pytest.mark.unit
class TestEnginesRecordThemselves:
    def test_pypdfium2_records_engine_pages_and_page_locators(self, tmp_path):
        reader, docs = _read(_three_page_pdf(tmp_path), PdfiumTextParser(min_median_chars=1))

        record = _record(docs)
        assert (record["engine"], record["pages"]) == ("pypdfium2", 3)
        assert record["engine_version"]
        assert record["settings"] and len(record["settings"]) == 64
        assert reader.parse_records["three.pdf"] is record
        _assert_pages_cover_one_to_three(_chunks(docs))

    def test_pypdf_records_engine_pages_and_page_locators(self, tmp_path):
        _, docs = _read(_three_page_pdf(tmp_path), PDFParser())

        assert (_record(docs)["engine"], _record(docs)["pages"]) == ("pypdf", 3)
        _assert_pages_cover_one_to_three(_chunks(docs))

    def test_native_ocr_records_its_engine_and_page_locators(self, tmp_path):
        _, docs = _read(_three_page_pdf(tmp_path), op.NativeOcrPdfParser(engine=FakeEngine()))

        assert (_record(docs)["engine"], _record(docs)["pages"]) == ("fake", 3)
        _assert_pages_cover_one_to_three(_chunks(docs))

    def test_anydoc_records_engine_and_pages_but_no_page_it_cannot_map(self, tmp_path):
        pytest.importorskip("anydoc")
        from docsgpt.parser.file.anydoc_parser import AnydocParser

        _, docs = _read(_three_page_pdf(tmp_path), AnydocParser())

        record = _record(docs)
        assert (record["engine"], record["pages"]) == ("anydoc", 3)
        for chunk in _chunks(docs):
            assert "page_start" not in (chunk.extra_info.get("loc") or {})

    def test_a_plain_read_and_markdown_record_their_engine(self, tmp_path):
        (tmp_path / "a.txt").write_text("plain words")
        (tmp_path / "b.md").write_text("# Guide\n\nIntro words.\n\n## Install\n\nRun the installer.\n")

        _, text_docs = _read(tmp_path / "a.txt")
        _, md_docs = _read(tmp_path / "b.md", MarkdownParser())

        assert _record(text_docs)["engine"] == "text"
        assert _record(md_docs)["engine"] == "markdown"
        chunks = Chunker(max_tokens=500, min_tokens=150).chunk(md_docs)
        paths = [chunk.extra_info["loc"]["heading_path"] for chunk in chunks]
        # The two tiny sections merge (D19) under the path they share.
        assert paths == [["Guide"]]

    def test_markdown_sections_keep_their_own_path_when_large_enough(self, tmp_path):
        (tmp_path / "b.md").write_text(
            "# Guide\n\nIntro words here.\n\n## Install\n\nRun the installer now.\n"
        )
        _, docs = _read(tmp_path / "b.md", MarkdownParser())
        chunks = Chunker(max_tokens=500, min_tokens=1).chunk(docs)

        assert [chunk.extra_info["loc"]["heading_path"] for chunk in chunks] == [["Guide"], ["Guide", "Install"]]
        parsed = "\n".join(doc.text for doc in docs)
        for chunk in chunks:
            assert parsed[chunk.extra_info["char_start"]:chunk.extra_info["char_end"]] == chunk.text

    def test_a_plain_read_times_the_read(self, tmp_path, monkeypatch):
        import builtins

        from docsgpt.parser.file import bulk

        (tmp_path / "a.txt").write_text("plain words")
        clock = [100.0]
        monkeypatch.setattr(bulk, "_monotonic", lambda: clock[0])

        def slow_open(*args, **kwargs):
            clock[0] += 2.5
            return builtins.open(*args, **kwargs)

        monkeypatch.setattr(bulk, "open", slow_open, raising=False)

        _, docs = _read(tmp_path / "a.txt")

        assert _record(docs)["duration_ms"] == 2500

    def test_a_cache_hit_says_so(self, tmp_path):
        record = build_parse_record(PDFParser(), {"parse_engine": "pypdf", "pdf_pages": 2}, cached=True,
                                    duration_ms=5)
        assert record["cached"] is True and "duration_ms" not in record
        assert record["pages"] == 2


@pytest.mark.unit
class TestAudio:
    @patch("docsgpt.stt.upload_limits.settings")
    @patch("docsgpt.parser.file.audio_parser.STTCreator")
    @patch("docsgpt.parser.file.audio_parser.settings")
    def test_chunks_carry_their_own_time_range_and_never_the_segment_list(
        self, mock_settings, mock_creator, mock_limits, tmp_path,
    ):
        mock_settings.STT_PROVIDER = "openai"
        mock_limits.STT_MAX_FILE_SIZE_MB = 25
        mock_creator.is_enabled.return_value = True
        segments = [
            {"start": float(i * 5), "end": float(i * 5 + 5), "text": f"Sentence number {i} of the meeting."}
            for i in range(6)
        ]
        stt = MagicMock()
        stt.transcribe.return_value = {
            "text": " ".join(seg["text"] for seg in segments), "segments": segments,
            "language": "en", "duration_s": 30.0, "provider": "openai",
        }
        mock_creator.create_stt.return_value = stt
        audio = tmp_path / "meeting.wav"
        audio.write_bytes(b"audio")

        _, docs = _read(audio, AudioParser())
        chunks = _chunks(docs)

        record = _record(docs)
        assert record["engine"] == "openai"
        assert record["transcript"] == {"duration_s": 30.0, "language": "en", "provider": "openai"}
        assert len(chunks) > 1
        ranges = [(chunk.extra_info["loc"]["t_start"], chunk.extra_info["loc"]["t_end"]) for chunk in chunks]
        for (_, end), (start, _) in zip(ranges, ranges[1:]):
            assert start >= end
        for chunk in chunks:
            assert not any(key.startswith("transcript_") for key in chunk.extra_info)


@pytest.mark.unit
class TestSpreadsheets:
    def _workbook(self, path: Path) -> Path:
        import openpyxl

        workbook = openpyxl.Workbook()
        first = workbook.active
        first.title = "Alpha"
        first.append(["name", "qty"])
        first.append(["apple", 1])
        second = workbook.create_sheet("Beta")
        second.append(["k", "v"])
        second.append(["pear", 2])
        workbook.save(path)
        return path

    def test_the_legacy_path_reads_every_sheet(self, tmp_path):
        _, docs = _read(self._workbook(tmp_path / "book.xlsx"), ExcelParser())

        text = docs[0].text
        assert "apple" in text and "pear" in text
        locs = [chunk.extra_info["loc"] for chunk in _chunks(docs, max_tokens=8)]
        assert {loc.get("sheet") for loc in locs} == {"Alpha", "Beta"}
        assert all(loc["row_start"] >= 1 for loc in locs if "row_start" in loc)

    def test_anydoc_rows_are_located_by_sheet_and_row(self, tmp_path):
        pytest.importorskip("anydoc")
        from docsgpt.parser.file.anydoc_parser import AnydocParser

        _, docs = _read(self._workbook(tmp_path / "book.xlsx"), AnydocParser())
        chunks = _chunks(docs, max_tokens=500)

        assert _record(docs)["engine"] == "anydoc"
        assert chunks[0].extra_info.get("loc") is None or "sheet" not in chunks[0].extra_info["loc"]
        pear = [chunk for chunk in _chunks(docs, max_tokens=6) if "pear" in chunk.text]
        assert pear and pear[0].extra_info["loc"]["sheet"] == "Beta"
        assert pear[0].extra_info["loc"]["row_start"] == 2


    @staticmethod
    def _rows(parser, path: Path):
        """``(sheet, row, line)`` per row span the parser reported for ``path``."""
        text = parser.parse_file(path)
        spans = parser.get_file_metadata(path)["layout"]["rows"]
        return [(value[0], value[1], text[start:end]) for start, end, value in spans]

    @pytest.mark.parametrize("selector", ["Beta", 1, [1]])
    def test_a_selected_sheet_keeps_its_name(self, tmp_path, selector):
        path = self._workbook(tmp_path / "book.xlsx")

        rows = self._rows(ExcelParser(pandas_config={"sheet_name": selector}), path)

        assert {sheet for sheet, _, _ in rows} == {"Beta"}
        assert [row for _, row, _ in rows] == [1, 2]


@pytest.mark.unit
class TestRowsAreTheSheetsOwn:
    """A row locator is the row a spreadsheet shows, or absent when the read options hide it."""

    def _sheet(self, path: Path, rows) -> Path:
        import openpyxl

        workbook = openpyxl.Workbook()
        for row in rows:
            workbook.active.append(row)
        workbook.save(path)
        return path

    def _rows(self, parser, path: Path):
        text = parser.parse_file(path)
        spans = parser.get_file_metadata(path)["layout"]["rows"]
        return {text[start:end]: value[1] for start, end, value in spans}

    def test_the_default_read_numbers_the_header_row_1(self, tmp_path):
        path = self._sheet(tmp_path / "s.xlsx", [["name", "qty"], ["apple", 1], ["pear", 2]])

        rows = self._rows(ExcelParser(header_period=0), path)

        assert rows["HEADERS: name, qty"] == 1 and rows["apple, 1"] == 2 and rows["pear, 2"] == 3

    def test_no_header_row(self, tmp_path):
        path = self._sheet(tmp_path / "s.xlsx", [["apple", 1], ["pear", 2]])

        rows = self._rows(ExcelParser(header_period=0, pandas_config={"header": None}), path)

        assert rows == {"apple, 1": 1, "pear, 2": 2}

    def test_a_header_further_down(self, tmp_path):
        path = self._sheet(tmp_path / "s.xlsx", [["Report"], [None], ["name", "qty"], ["apple", 1]])

        for config in ({"header": 2}, {"skiprows": 2}, {"skiprows": 1, "header": 1}):
            rows = self._rows(ExcelParser(header_period=0, pandas_config=config), path)
            assert rows == {"HEADERS: name, qty": 3, "apple, 1": 4}, config

    def test_rows_skipped_by_list_have_no_numbers(self, tmp_path):
        path = self._sheet(tmp_path / "s.xlsx", [["name", "qty"], ["skip", 0], ["apple", 1]])

        parser = ExcelParser(header_period=0, pandas_config={"skiprows": [1]})
        text = parser.parse_file(path)

        assert "apple, 1" in text and "skip" not in text
        assert parser.get_file_metadata(path)["layout"]["rows"] == []

    def test_a_csv_without_a_header_row(self, tmp_path):
        from docsgpt.parser.file.tabular_parser import PandasCSVParser

        path = tmp_path / "s.csv"
        path.write_text("apple,1\npear,2\n")

        for config in ({"header": None}, {"names": ["name", "qty"]}):
            rows = self._rows(PandasCSVParser(header_period=0, pandas_config=config), path)
            assert rows["apple, 1"] == 1 and rows["pear, 2"] == 2, config

    @pytest.mark.parametrize("content", [
        "name,qty\r\napple,1\r\npear,2\r\n",
        "name,qty\napple,1\npear,2\n\n\n",
    ], ids=["crlf", "trailing-blank-lines"])
    def test_a_csv_whose_records_are_its_lines_is_numbered_by_line(self, tmp_path, content):
        from docsgpt.parser.file.tabular_parser import PandasCSVParser

        path = tmp_path / "s.csv"
        path.write_bytes(content.encode())

        rows = self._rows(PandasCSVParser(header_period=0), path)

        assert rows == {"HEADERS: name, qty": 1, "apple, 1": 2, "pear, 2": 3}

    @pytest.mark.parametrize("content", [
        "name,qty\napple,1\n\npear,2\n",
        'name,qty\n"apple\nred",1\npear,2\n',
    ], ids=["blank-line", "multi-line-record"])
    def test_a_csv_whose_records_drift_from_its_lines_is_not_numbered(self, tmp_path, content):
        """pandas skips a blank line and reads a quoted record across lines: a record's position is not its line."""
        from docsgpt.parser.file.tabular_parser import PandasCSVParser

        path = tmp_path / "s.csv"
        path.write_text(content)
        parser = PandasCSVParser(header_period=0)

        text = parser.parse_file(path)

        assert "pear, 2" in text
        assert parser.get_file_metadata(path)["layout"]["rows"] == []


@pytest.mark.unit
class TestOcrAccountingLeavesTheChunks:
    def test_the_parse_record_holds_the_file_totals_and_no_chunk_does(self, tmp_path):
        engine = FakeEngine()
        engine.usage = lambda: {"requests": 3, "prompt_tokens": 900, "completion_tokens": 300}
        parser = op.NativeOcrPdfParser(engine=engine)
        _, docs = _read(_three_page_pdf(tmp_path), parser)
        old_totals = {key: value for key, value in docs[0].extra_info.items() if key.startswith("ocr_")}

        chunks = _chunks(docs)

        assert old_totals == {"ocr_pages": 0, "ocr_requests": 3, "ocr_prompt_tokens": 900,
                              "ocr_completion_tokens": 300}
        assert _record(docs)["ocr"] == {key[len("ocr_"):]: value for key, value in old_totals.items()}
        for chunk in chunks:
            assert not any(key.startswith("ocr_") for key in chunk.extra_info)
            assert chunk.parse is _record(docs)


def _docx(path: Path) -> Path:
    import docx

    document = docx.Document()
    document.add_heading("Quarterly plan", level=1)
    document.add_paragraph("We ship the rollout in March.")
    document.core_properties.title = "Q1 plan"
    document.core_properties.author = "Lena Hart"
    document.core_properties.created = datetime.datetime(2024, 1, 2, 3, 4, 5)
    document.core_properties.modified = datetime.datetime(2024, 2, 3, 4, 5, 6)
    document.save(path)
    return path


def _epub(path: Path) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container version="1.0" '
            'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
            '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
            "</rootfiles></container>",
        )
        archive.writestr(
            "OEBPS/content.opf",
            '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            "<dc:title>The Handbook</dc:title><dc:creator>Ada Writer</dc:creator>"
            "<dc:date>2020-05-01</dc:date>"
            '<meta property="dcterms:modified">2021-06-07T08:09:10Z</meta>'
            "</metadata></package>",
        )
    return path


@pytest.mark.unit
class TestDocumentProperties:
    def test_office_title_author_and_dates_go_to_the_document_row_not_the_chunks(self, tmp_path):
        pytest.importorskip("anydoc")
        from docsgpt.parser.file.anydoc_parser import AnydocParser

        _, docs = _read(_docx(tmp_path / "plan.docx"), AnydocParser())
        for doc in docs:
            stamp_chunk_metadata(
                doc.extra_info, "3f0c9b1e-8d2a-4c5b-9e6f-7a8b9c0d1e2f", "plan.docx",
                path="plan.docx", filename="plan.docx", title=doc.extra_info["title"],
            )
        chunks = _chunks(docs, max_tokens=500)

        (record,) = records_from_chunks([chunk.to_vector_format() for chunk in chunks])
        assert record.title == "Q1 plan"
        assert record.author == "Lena Hart"
        assert record.origin_created_at == datetime.datetime(2024, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc)
        assert record.origin_modified_at == datetime.datetime(2024, 2, 3, 4, 5, 6, tzinfo=datetime.timezone.utc)
        assert record.parse["engine"] == "anydoc" and "properties" not in record.parse
        for chunk in chunks:
            assert "author" not in chunk.extra_info
            assert chunk.extra_info["loc"]["heading_path"] == ["Quarterly plan"]

    def test_epub_properties(self, tmp_path):
        assert document_properties(_epub(tmp_path / "book.epub")) == {
            "title": "The Handbook",
            "author": "Ada Writer",
            "created": "2020-05-01T00:00:00+00:00",
            "modified": "2021-06-07T08:09:10+00:00",
        }

    @pytest.mark.parametrize(
        "value, expected",
        [
            ("2026-12-06", "2026-12-06T00:00:00+00:00"),
            ("2026-12-06T10:11:12Z", "2026-12-06T10:11:12+00:00"),
            ("2026-12-06T10:11:12+02:00", "2026-12-06T10:11:12+02:00"),
            ("2026-12-06T99:99:99", None),
            ("2026-12-06 sometime", None),
            ("not a date", None),
        ],
    )
    def test_a_property_date_is_read_whole_or_not_at_all(self, value, expected):
        from docsgpt.parser.file.properties import parse_timestamp

        parsed = parse_timestamp(value)
        assert (parsed.isoformat() if parsed else None) == expected

    def test_other_formats_and_broken_files_have_none(self, tmp_path):
        (tmp_path / "x.docx").write_bytes(b"not a zip")
        (tmp_path / "x.pdf").write_bytes(b"%PDF")
        assert document_properties(tmp_path / "x.docx") == {}
        assert document_properties(tmp_path / "x.pdf") == {}

    def test_a_document_without_a_parse_record_makes_a_row_without_one(self):
        doc = Document(text="body", extra_info={})
        stamp_chunk_metadata(doc.extra_info, "3f0c9b1e-8d2a-4c5b-9e6f-7a8b9c0d1e2f", "k", path="k",
                             filename="k", title="k")
        (record,) = records_from_chunks([doc.to_vector_format()])
        assert record.parse is None and record.author is None


@pytest.mark.unit
def test_a_parser_whose_output_changed_misses_only_its_own_stored_parses():
    from docsgpt.parser.parse_cache import parser_key

    excel_before, pdf_before = parser_key(ExcelParser()), parser_key(PDFParser())
    with patch.object(ExcelParser, "parse_version", ExcelParser.parse_version + 1):
        excel_after, pdf_after = parser_key(ExcelParser()), parser_key(PDFParser())
    assert excel_after != excel_before
    assert pdf_after == pdf_before


@pytest.mark.unit
def test_a_pdf_whose_engine_counts_no_pages_still_gets_its_page_count(tmp_path):
    class Silent(PDFParser):
        def get_file_metadata(self, file):
            return {}

    _, docs = _read(_three_page_pdf(tmp_path), Silent())
    assert _record(docs)["pages"] == 3


@pytest.mark.unit
def test_rst_sections_carry_their_title_path(tmp_path):
    from docsgpt.parser.file.rst_parser import RstParser

    (tmp_path / "guide.rst").write_text(
        "Guide\n=====\n\nIntro words for the guide.\n\nInstall\n-------\n\nRun the installer now.\n\n"
        "Usage\n=====\n\nUse it daily.\n"
    )
    _, docs = _read(tmp_path / "guide.rst", RstParser())
    chunks = Chunker(max_tokens=500, min_tokens=1).chunk(docs)

    assert _record(docs)["engine"] == "rst"
    assert [chunk.extra_info["loc"]["heading_path"] for chunk in chunks] == [
        ["Guide"], ["Guide", "Install"], ["Usage"],
    ]


@pytest.mark.unit
class TestTextBeforeTheFirstHeading:
    """Text before a file's first heading is under no heading, so a chunk that takes it in names none."""

    TEXT = "Intro words before any heading.\n\n# Guide\n\nShort guide.\n"

    def test_a_markdown_preamble_merged_with_the_first_section(self, tmp_path):
        (tmp_path / "b.md").write_text(self.TEXT)
        _, docs = _read(tmp_path / "b.md", MarkdownParser())

        merged = Chunker(max_tokens=500, min_tokens=150).chunk(docs)
        apart = Chunker(max_tokens=500, min_tokens=1).chunk(docs)

        assert len(merged) == 1 and "heading_path" not in (merged[0].extra_info.get("loc") or {})
        assert [(chunk.extra_info.get("loc") or {}).get("heading_path") for chunk in apart] == [None, ["Guide"]]

    def test_a_preamble_in_markdown_an_engine_produced(self):
        from docsgpt.parser.chunk_locators import file_layout

        layout = file_layout("b.docx", [self.TEXT], {"engine": "anydoc"}, {}, None)

        assert layout.loc(0, len(self.TEXT)) is None
        start = self.TEXT.index("# Guide")
        assert layout.loc(start, len(self.TEXT)) == {"heading_path": ["Guide"]}

    def test_an_rst_preamble_merged_with_the_first_section(self, tmp_path):
        from docsgpt.parser.file.rst_parser import RstParser

        (tmp_path / "guide.rst").write_text("Intro words before any title.\n\nGuide\n=====\n\nShort guide.\n")
        _, docs = _read(tmp_path / "guide.rst", RstParser())

        merged = Chunker(max_tokens=500, min_tokens=150).chunk(docs)

        assert "heading_path" not in (merged[0].extra_info.get("loc") or {})

    def test_a_file_without_headings_has_no_sections(self, tmp_path):
        (tmp_path / "b.md").write_text("Just words.\n\nMore words.\n")
        reader, docs = _read(tmp_path / "b.md", MarkdownParser())

        assert all(not doc.layout.section for doc in docs)


class TestDescribeWarnings:
    """A parse record's warnings as a reader gets them: a stable code (and its number) beside the stored text."""

    def test_a_pdf_trust_warning_gets_its_code_and_number(self):
        from docsgpt.parser.file.pdf_trust import FONTS_WITHOUT_TOUNICODE
        from docsgpt.parser.parse_record import describe_warnings

        text = "2 composite (Type0) font(s) carry no ToUnicode map; extracted text may silently omit glyphs"
        assert describe_warnings([text]) == [{"code": FONTS_WITHOUT_TOUNICODE, "count": 2, "message": text}]

    def test_text_with_no_code_keeps_its_text_only(self):
        from docsgpt.parser.parse_record import describe_warnings

        assert describe_warnings(["Something else"]) == [{"code": None, "message": "Something else"}]

    def test_anything_but_a_list_of_text_describes_nothing(self):
        from docsgpt.parser.parse_record import describe_warnings

        assert describe_warnings(None) == []
        assert describe_warnings("one string") == []
        assert describe_warnings([{"code": "x"}, 3, ""]) == []

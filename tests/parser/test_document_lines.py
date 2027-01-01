"""Tests for ``docsgpt.parser.document_lines``: documents to numbered-line text.

Real DOCX/XLSX/PDF bytes are built in memory (python-docx, openpyxl,
reportlab) so each format's own reader runs; nothing is mocked except the
configured-parser fallback.
"""

from __future__ import annotations

import io

import pytest

from docsgpt.parser import document_lines
from docsgpt.parser.document_lines import extract_document_lines, number_lines


def _docx_bytes() -> bytes:
    docx = pytest.importorskip("docx")
    doc = docx.Document()
    doc.add_paragraph("Supply contract")
    doc.add_paragraph("")
    doc.add_paragraph("3.2. Delivery time — no more than 30 days")
    table = doc.add_table(rows=3, cols=3)
    for row, values in zip(table.rows, (("Item", "Qty", "Price"), ("Bolt", "10", "2.50"), ("Nut", "", "0.20"))):
        for cell, value in zip(row.cells, values):
            cell.text = value
    doc.add_paragraph("Signed by both parties")
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _xlsx_bytes() -> bytes:
    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["B2"] = "Item"
    ws["C2"] = "Qty"
    ws["B3"] = "Bolt"
    ws["C3"] = 10.0
    ws["C5"] = 3
    other = wb.create_sheet("Price list")
    other["A1"] = "Total"
    other["B1"] = 12.5
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _pdf_bytes() -> bytes:
    pytest.importorskip("reportlab")
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    pdf = canvas.Canvas(buf)
    pdf.drawString(72, 750, "First page heading")
    pdf.drawString(72, 730, "First page body")
    pdf.showPage()
    pdf.drawString(72, 750, "Second page text")
    pdf.showPage()
    pdf.save()
    return buf.getvalue()


def _mixed_pdf_bytes(two_scans: bool = False) -> bytes:
    pytest.importorskip("reportlab")
    from PIL import Image
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    pdf = canvas.Canvas(buf)
    pdf.drawString(72, 750, "First text")
    pdf.showPage()
    pdf.drawImage(ImageReader(Image.new("RGB", (20, 20), "white")), 72, 700, 100, 50)
    pdf.showPage()
    if two_scans:
        pdf.drawImage(ImageReader(Image.new("RGB", (20, 20), "black")), 72, 700, 100, 50)
        pdf.showPage()
    pdf.drawString(72, 750, "Last text")
    pdf.showPage()
    pdf.save()
    return buf.getvalue()


def _scanned_pdf_bytes() -> bytes:
    pytest.importorskip("reportlab")
    from PIL import Image
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    pdf = canvas.Canvas(buf)
    pdf.drawImage(ImageReader(Image.new("RGB", (20, 20), "white")), 72, 700, 100, 50)
    pdf.showPage()
    pdf.save()
    return buf.getvalue()


@pytest.mark.unit
@pytest.mark.parametrize(("recognised", "lines"), [
    ("Recognized scanned content\nABC-000123", ["(p.2) Recognized scanned content", "(p.2) ABC-000123"]),
    ("Recognized scanned content\nABC - 000123", ["(p.2) Recognized scanned content", "(p.2) ABC - 000123"]),
    ("Recognized scanned content", ["(p.2) ABC-000123", "(p.2) Recognized scanned content"]),
])
def test_scanned_page_with_small_text_stamp_is_ocr_processed(monkeypatch, mixed_ocr_enabled, recognised, lines):
    pytest.importorskip("reportlab")
    pytest.importorskip("pypdfium2")
    from PIL import Image
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas
    from docsgpt.parser import document_reader

    buf = io.BytesIO()
    pdf = canvas.Canvas(buf)
    pdf.drawString(72, 750, "Readable first page with enough text to identify the text layer")
    pdf.showPage()
    pdf.drawImage(ImageReader(Image.new("RGB", (20, 20), "white")), 72, 700, 100, 50)
    pdf.drawString(72, 50, "ABC-000123")
    pdf.showPage()
    pdf.drawString(72, 750, "Readable last page with enough text to identify the text layer")
    pdf.showPage()
    pdf.save()
    calls = []

    class _Parser:
        ocr_enabled = True
        parser_config_set = True

        def ocr_pages(self, path, indices, skip_failed=False):
            calls.append(indices)
            return {1: recognised}

    monkeypatch.setattr(document_reader, "_pick_parser", lambda *a, **kw: _Parser())
    result = extract_document_lines(buf.getvalue(), "stamp.pdf")
    assert calls == [[1]]
    assert result["lines"] == [
        "(p.1) Readable first page with enough text to identify the text layer",
        *lines,
        "(p.3) Readable last page with enough text to identify the text layer",
    ]
    assert "ocr_skipped" not in result


@pytest.mark.unit
def test_whitespace_only_pdf_page_does_not_trigger_ocr(monkeypatch, mixed_ocr_enabled):
    pytest.importorskip("reportlab")
    pytest.importorskip("pypdfium2")
    from reportlab.pdfgen import canvas
    from docsgpt.parser import document_reader

    buf = io.BytesIO()
    pdf = canvas.Canvas(buf)
    pdf.drawString(72, 750, "Readable page with enough text to identify the text layer")
    pdf.showPage()
    pdf.drawString(72, 750, "   ")
    pdf.showPage()
    pdf.save()

    def unexpected_parser(*args, **kwargs):
        pytest.fail("Whitespace-only pages must not trigger OCR")

    monkeypatch.setattr(document_reader, "_pick_parser", unexpected_parser)
    assert extract_document_lines(buf.getvalue(), "blank.pdf") == {
        "lines": ["(p.1) Readable page with enough text to identify the text layer"], "tables": [],
    }


@pytest.fixture
def mixed_ocr_enabled(monkeypatch):
    from docsgpt.parser import document_reader

    monkeypatch.setattr(document_reader, "_resolve_ocr_enabled", lambda value: True)


@pytest.mark.unit
@pytest.mark.parametrize("empty", ["", "  \n\t"])
def test_empty_selective_ocr_counts_as_a_read_page(monkeypatch, mixed_ocr_enabled, empty):
    from docsgpt.parser import document_reader

    class _Parser:
        ocr_enabled = True
        parser_config_set = True

        def ocr_pages(self, path, indices, skip_failed=False):
            assert indices == [1, 2]
            return {1: "Recognised", 2: empty}

    monkeypatch.setattr(document_reader, "_pick_parser", lambda *a, **kw: _Parser())
    result = extract_document_lines(_mixed_pdf_bytes(two_scans=True), "mixed.pdf")
    assert result == {"lines": ["(p.1) First text", "(p.2) Recognised", "(p.4) Last text"], "tables": []}


@pytest.mark.unit
def test_scan_with_a_blank_page_fails_when_ocr_is_off(monkeypatch):
    pytest.importorskip("reportlab")
    from PIL import Image
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    from docsgpt.core.settings import settings

    monkeypatch.setattr(settings, "OCR_ENABLED", False)
    buf = io.BytesIO()
    pdf = canvas.Canvas(buf)
    pdf.drawImage(ImageReader(Image.new("RGB", (20, 20), "black")), 72, 700, 100, 50)
    pdf.showPage()
    pdf.showPage()
    pdf.save()

    assert extract_document_lines(buf.getvalue(), "scan.pdf") == {"error": "could not read the pdf document."}


@pytest.mark.unit
def test_mixed_pdf_rate_limit_keeps_text_and_marks_ocr_skipped(monkeypatch, mixed_ocr_enabled):
    from docsgpt.parser import document_reader
    from docsgpt.parser.file.ocr_parser import OcrRateLimitedError

    class _Parser:
        ocr_enabled = True
        parser_config_set = True

        def ocr_pages(self, path, indices, skip_failed=False):
            raise OcrRateLimitedError("rate limited")

    monkeypatch.setattr(document_reader, "_pick_parser", lambda *args, **kwargs: _Parser())
    out = extract_document_lines(_mixed_pdf_bytes(), "mixed.pdf")
    assert out == {
        "lines": ["(p.1) First text", "(p.3) Last text"],
        "tables": [],
        "ocr_skipped": {"reason": "failed", "pages": 1},
    }


@pytest.mark.unit
def test_scanned_pdf_transient_failure_still_returns_error(monkeypatch):
    from docsgpt.parser.file.base_parser import TransientParseError

    def fail_parse(*args):
        raise TransientParseError("rate limited")

    monkeypatch.setattr(document_lines, "_parse_with_configured_parser", fail_parse)
    assert extract_document_lines(_scanned_pdf_bytes(), "scan.pdf") == {"error": "could not read the pdf document."}


@pytest.mark.unit
def test_selective_ocr_markdown_table_keeps_page_markers_and_spans(monkeypatch):
    monkeypatch.setattr(
        document_lines, "_ocr_missing_pdf_pages",
        lambda data, name, indices: {1: "Heading\n| Item | Qty |\n| --- | ---: |\n| Bolt | 10 |\nEnd"},
    )
    out = extract_document_lines(_mixed_pdf_bytes(), "mixed.pdf")
    assert out["lines"] == [
        "(p.1) First text", "(p.2) Heading", "(p.2) Item | Qty", "(p.2) Bolt | 10", "(p.2) End", "(p.3) Last text",
    ]
    assert out["tables"] == [{"first_line": 3, "last_line": 4, "header": ["Item", "Qty"]}]


@pytest.mark.unit
def test_state_only_pdf_page_does_not_trigger_ocr(monkeypatch):
    pytest.importorskip("reportlab")
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    pdf = canvas.Canvas(buf)
    pdf.drawString(72, 750, "Text")
    pdf.showPage()
    pdf.addLiteral("q 1 0 0 rg 0.5 w 0 0 1 RG 2 J 1 j Q")
    pdf.showPage()
    pdf.save()

    def unexpected_ocr(*args):
        pytest.fail("Graphics-state changes must not trigger OCR")

    monkeypatch.setattr(document_lines, "_ocr_missing_pdf_pages", unexpected_ocr)
    assert extract_document_lines(buf.getvalue(), "blank.pdf") == {"lines": ["(p.1) Text"], "tables": []}


@pytest.mark.unit
@pytest.mark.parametrize("operator", [b"Do", b"Tj", b"S", b"f", b"sh", b"INLINE IMAGE", b"unknown"])
def test_pdf_page_content_operators_are_conservative(operator):
    from types import SimpleNamespace

    page = SimpleNamespace(get_contents=lambda: SimpleNamespace(operations=[([], operator)]))
    assert document_lines._pdf_page_may_have_content(page)


@pytest.mark.unit
def test_unreadable_pdf_stream_is_offered_to_ocr():
    class _Page:
        def get_contents(self):
            raise ValueError("unreadable")

    assert document_lines._pdf_page_may_have_content(_Page())


@pytest.mark.unit
def test_mixed_pdf_ocr_is_inserted_at_its_original_page(monkeypatch, mixed_ocr_enabled):
    from docsgpt.parser import document_reader

    calls = []

    class _Parser:
        ocr_enabled = True
        parser_config_set = True

        def ocr_pages(self, path, indices, skip_failed=False):
            calls.append((indices, skip_failed, path.read_bytes()))
            return {1: "Scanned text"}

    data = _mixed_pdf_bytes()
    monkeypatch.setattr(document_reader, "_pick_parser", lambda *args, **kwargs: _Parser())
    out = extract_document_lines(data, "mixed.pdf")

    assert calls == [([1], True, data)]
    assert out == {"lines": ["(p.1) First text", "(p.2) Scanned text", "(p.3) Last text"], "tables": []}


@pytest.mark.unit
def test_mixed_pdf_reports_refused_ocr(monkeypatch, mixed_ocr_enabled):
    from docsgpt.parser import document_reader

    class _Parser:
        ocr_enabled = True
        parser_config_set = True
        last_ocr_refused = ("budget", 1)

        def ocr_pages(self, path, indices, skip_failed=False):
            return {}

    monkeypatch.setattr(document_reader, "_pick_parser", lambda *args, **kwargs: _Parser())
    out = extract_document_lines(_mixed_pdf_bytes(), "mixed.pdf")

    assert out["lines"] == ["(p.1) First text", "(p.3) Last text"]
    assert out["ocr_skipped"] == {"reason": "budget", "pages": 1}


@pytest.mark.unit
def test_mixed_pdf_uses_anydoc_fallback_for_ocr(monkeypatch, mixed_ocr_enabled):
    from types import SimpleNamespace

    from docsgpt.parser import document_reader

    class _Parser:
        ocr_enabled = True
        parser_config_set = True

        def ocr_pages(self, path, indices, skip_failed=False):
            assert indices == [1]
            return {1: "Recognised"}

    monkeypatch.setattr(document_reader, "_pick_parser", lambda *args, **kwargs: SimpleNamespace(fallback_parser=_Parser()))
    out = extract_document_lines(_mixed_pdf_bytes(), "mixed.pdf")
    assert out["lines"] == ["(p.1) First text", "(p.2) Recognised", "(p.3) Last text"]


@pytest.mark.unit
@pytest.mark.parametrize(("enabled", "reason"), [(False, "off"), (True, "unavailable")])
def test_mixed_pdf_without_ocr_marks_text_only_result_incomplete(monkeypatch, enabled, reason):
    from docsgpt.parser import document_reader

    monkeypatch.setattr(document_reader, "_resolve_ocr_enabled", lambda value: enabled)
    monkeypatch.setattr(document_reader, "_pick_parser", lambda *args, **kwargs: None)
    out = extract_document_lines(_mixed_pdf_bytes(), "mixed.pdf")
    assert out == {
        "lines": ["(p.1) First text", "(p.3) Last text"],
        "tables": [],
        "ocr_skipped": {"reason": reason, "pages": 1},
    }


@pytest.mark.unit
def test_mixed_pdf_keeps_text_when_ocr_fails_and_marks_incomplete(monkeypatch, mixed_ocr_enabled):
    from docsgpt.parser import document_reader

    class _Parser:
        ocr_enabled = True
        parser_config_set = True

        def ocr_pages(self, path, indices, skip_failed=False):
            return {}

    monkeypatch.setattr(document_reader, "_pick_parser", lambda *args, **kwargs: _Parser())
    out = extract_document_lines(_mixed_pdf_bytes(), "mixed.pdf")
    assert out["lines"] == ["(p.1) First text", "(p.3) Last text"]
    assert out["ocr_skipped"] == {"reason": "failed", "pages": 1}


@pytest.mark.unit
def test_mixed_pdf_blank_page_does_not_trigger_ocr(monkeypatch):
    pytest.importorskip("reportlab")
    from reportlab.pdfgen import canvas

    from docsgpt.parser import document_reader

    buf = io.BytesIO()
    pdf = canvas.Canvas(buf)
    pdf.drawString(72, 750, "Text")
    pdf.showPage()
    pdf.showPage()
    pdf.save()

    def unexpected_parser(*args, **kwargs):
        pytest.fail("An empty page must not trigger OCR")

    monkeypatch.setattr(document_reader, "_pick_parser", unexpected_parser)
    assert extract_document_lines(buf.getvalue(), "blank.pdf") == {"lines": ["(p.1) Text"], "tables": []}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("refused", "warning", "expected"),
    [
        (None, None, {"reason": "failed", "pages": 1}),
        (("budget", 1), None, {"reason": "budget", "pages": 1}),
        (None, {"unavailable": ["fra"]}, {"reason": "language_packs", "unavailable": ["fra"]}),
    ],
)
def test_mixed_pdf_partial_ocr_preserves_pages_and_cleans_up(monkeypatch, mixed_ocr_enabled, refused, warning, expected):
    from docsgpt.parser import document_reader

    paths = []

    class _Parser:
        ocr_enabled = True
        parser_config_set = False
        last_ocr_refused = refused
        last_ocr_usage = {"ocr_language_warning": warning} if warning else {}

        def init_parser(self):
            self.parser_config_set = True

        def ocr_pages(self, path, indices, skip_failed=False):
            assert self.parser_config_set and indices == [1, 2] and skip_failed
            paths.append(path)
            return {1: "OCR text"}

    monkeypatch.setattr(document_reader, "_pick_parser", lambda *args, **kwargs: _Parser())
    out = extract_document_lines(_mixed_pdf_bytes(two_scans=True), "mixed.pdf")
    assert out["lines"] == ["(p.1) First text", "(p.2) OCR text", "(p.4) Last text"]
    assert out["ocr_skipped"] == expected
    assert len(paths) == 1 and not paths[0].exists() and not paths[0].parent.exists()


@pytest.mark.unit
@pytest.mark.parametrize("unavailable", [True, False])
def test_mixed_pdf_keeps_text_when_ocr_initialization_fails(monkeypatch, mixed_ocr_enabled, unavailable):
    from docsgpt.parser import document_reader
    from docsgpt.parser.file.ocr_parser import OcrUnavailableError

    class _Parser:
        ocr_enabled = True
        parser_config_set = False

        def init_parser(self):
            if unavailable:
                raise OcrUnavailableError("OCR binary unavailable")
            raise RuntimeError("OCR initialization failed")

        def ocr_pages(self, path, indices, skip_failed=False):
            pytest.fail("OCR must not run after initialization fails")

    monkeypatch.setattr(document_reader, "_pick_parser", lambda *args, **kwargs: _Parser())
    out = extract_document_lines(_mixed_pdf_bytes(), "mixed.pdf")
    assert out["lines"] == ["(p.1) First text", "(p.3) Last text"]
    assert out["ocr_skipped"] == {"reason": "unavailable" if unavailable else "failed", "pages": 1}


@pytest.mark.unit
@pytest.mark.parametrize("failure", ["directory", "write", "selection"])
def test_mixed_pdf_keeps_text_when_ocr_staging_fails(monkeypatch, mixed_ocr_enabled, failure):
    from docsgpt.parser import document_reader

    class _Parser:
        ocr_enabled = True
        parser_config_set = True

        def ocr_pages(self, *args, **kwargs):
            pytest.fail("OCR must not run after staging fails")

    def fail(*args, **kwargs):
        raise OSError("staging failed")

    monkeypatch.setattr(document_reader, "_pick_parser", fail if failure == "selection" else lambda *a, **kw: _Parser())
    if failure == "directory":
        monkeypatch.setattr(document_lines.tempfile, "TemporaryDirectory", fail)
    elif failure == "write":
        monkeypatch.setattr(document_lines.Path, "write_bytes", fail)
    out = extract_document_lines(_mixed_pdf_bytes(), "mixed.pdf")
    assert out["lines"] == ["(p.1) First text", "(p.3) Last text"]
    assert out["ocr_skipped"] == {"reason": "failed", "pages": 1}


@pytest.mark.unit
def test_mixed_pdf_keeps_ocr_results_if_staging_cleanup_fails(monkeypatch, mixed_ocr_enabled):
    from contextlib import contextmanager

    from docsgpt.parser import document_reader

    temporary_directory = document_lines.tempfile.TemporaryDirectory

    @contextmanager
    def failing_cleanup(**kwargs):
        with temporary_directory(**kwargs) as directory:
            yield directory
        raise OSError("cleanup failed")

    class _Parser:
        ocr_enabled = True
        parser_config_set = True

        def ocr_pages(self, path, indices, skip_failed=False):
            return {1: "Recognised"}

    monkeypatch.setattr(document_reader, "_pick_parser", lambda *a, **kw: _Parser())
    monkeypatch.setattr(document_lines.tempfile, "TemporaryDirectory", failing_cleanup)
    assert extract_document_lines(_mixed_pdf_bytes(), "mixed.pdf") == {
        "lines": ["(p.1) First text", "(p.2) Recognised", "(p.3) Last text"], "tables": [],
    }


@pytest.mark.unit
def test_text_pdf_does_not_initialize_ocr(monkeypatch):
    from docsgpt.parser import document_reader

    def unexpected_parser(**kwargs):
        pytest.fail("Text-only PDFs must not initialize the configured parser")

    monkeypatch.setattr(document_reader, "_pick_parser", unexpected_parser)
    assert len(extract_document_lines(_pdf_bytes(), "text.pdf")["lines"]) == 3


@pytest.mark.unit
def test_docx_keeps_paragraph_and_table_order_with_rows_as_lines():
    out = extract_document_lines(_docx_bytes(), "contract.docx")

    assert "error" not in out
    assert out["lines"] == [
        "Supply contract",
        "3.2. Delivery time — no more than 30 days",
        "Item | Qty | Price",
        "Bolt | 10 | 2.50",
        "Nut |  | 0.20",
        "Signed by both parties",
    ]
    assert out["tables"] == [{"first_line": 3, "last_line": 5, "header": ["Item", "Qty", "Price"]}]


@pytest.mark.unit
def test_xlsx_rows_carry_sheet_and_cell_markers():
    out = extract_document_lines(_xlsx_bytes(), "book.xlsx")

    assert "error" not in out
    assert out["lines"] == [
        "(Sheet1!B2) Item | Qty",
        "(Sheet1!B3) Bolt | 10",
        "(Sheet1!B5)  | 3",
        "('Price list'!A1) Total | 12.5",
    ]
    assert out["tables"] == [
        {"first_line": 1, "last_line": 3, "header": ["Item", "Qty"]},
        {"first_line": 4, "last_line": 4, "header": ["Total", "12.5"]},
    ]


@pytest.mark.unit
def test_pdf_lines_carry_page_markers():
    out = extract_document_lines(_pdf_bytes(), "report.pdf")

    assert "error" not in out
    assert out["lines"] == [
        "(p.1) First page heading",
        "(p.1) First page body",
        "(p.2) Second page text",
    ]
    assert out["tables"] == []


@pytest.mark.unit
def test_scanned_pdf_falls_back_to_the_configured_parser(monkeypatch):
    calls = []

    def _fake_parse(data, safe_name, suffix):
        calls.append(suffix)
        return "OCR line one\fOCR page two"

    monkeypatch.setattr(document_lines, "_parse_with_configured_parser", _fake_parse)

    out = extract_document_lines(_scanned_pdf_bytes(), "scan.pdf")

    assert calls == [".pdf"]
    assert out["lines"] == ["(p.1) OCR line one", "(p.2) OCR page two"]


@pytest.mark.unit
def test_a_scan_read_without_the_ocr_some_pages_need_says_so(monkeypatch):
    """The configured parser reports the pages OCR was refused for; the lines carry it, once."""
    from docsgpt.parser import document_reader

    class _Parser:
        def get_file_metadata(self, path):
            return {"ocr_refused": "budget", "ocr_pages_refused": 2}

    monkeypatch.setattr(document_reader, "_pick_parser", lambda suffix, ocr_enabled, engine: _Parser())
    monkeypatch.setattr(document_reader, "_parse_to_text", lambda parser, path: "page one\fpage two")

    out = extract_document_lines(_scanned_pdf_bytes(), "scan.pdf")

    assert out["lines"] == ["(p.1) page one", "(p.2) page two"]
    assert out["ocr_skipped"] == {"reason": "budget", "pages": 2}
    # The next document read in the same thread starts clean.
    assert "ocr_skipped" not in extract_document_lines(b"plain text", "notes.txt")


@pytest.mark.unit
def test_plain_text_drops_blank_lines():
    out = extract_document_lines("first\n\n  \nsecond  \r\nthird".encode(), "notes.txt")

    assert out == {"lines": ["first", "second", "third"], "tables": []}


@pytest.mark.unit
def test_text_mime_without_a_known_extension_reads_as_text():
    out = extract_document_lines(b"a\nb", "attachment", mime_type="text/plain")

    assert out["lines"] == ["a", "b"]


@pytest.mark.unit
@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le", "utf-16-be"])
@pytest.mark.parametrize(
    ("name", "source"),
    [("notes.txt", "| Item | Qty |\n| --- | --- |\n| Caf\u00e9 | 10 |\n"), ("items.csv", "Item,Qty\r\nCaf\u00e9,10\r\n")],
)
def test_byte_order_mark_picks_the_encoding(name, source, encoding):
    out = extract_document_lines(f"\ufeff{source}".encode(encoding), name)

    assert out["lines"] == ["Item | Qty", "Caf\u00e9 | 10"]
    assert out["tables"] == [{"first_line": 1, "last_line": 2, "header": ["Item", "Qty"]}]


@pytest.mark.unit
def test_csv_rows_become_table_lines():
    out = extract_document_lines(b'Item,Qty\n"Bolt, steel",10\n', "items.csv")

    assert out["lines"] == ["Item | Qty", "Bolt, steel | 10"]
    assert out["tables"] == [{"first_line": 1, "last_line": 2, "header": ["Item", "Qty"]}]


@pytest.mark.unit
def test_csv_semicolon_preserves_quoted_commas_and_decimal_amounts():
    data = b'item;amount\n"Bolt, steel";12,50\nNut;4,25\n'
    out = extract_document_lines(data, "orders.csv", "text/csv")

    assert out["lines"] == ["item | amount", "Bolt, steel | 12,50", "Nut | 4,25"]
    assert out["tables"] == [{"first_line": 1, "last_line": 3, "header": ["item", "amount"]}]


@pytest.mark.unit
def test_csv_prefers_commas_when_semicolons_also_fit():
    out = extract_document_lines(b"A,B;C\n1,2;3\n", "items.csv")

    assert out["lines"] == ["A | B;C", "1 | 2;3"]


@pytest.mark.unit
def test_csv_separator_sample_ends_inside_a_quoted_field():
    description = "x" * (64 * 1024)
    data = f'item;amount\nNut;4,25\n"{description}";12,50\n'.encode()

    out = extract_document_lines(data, "orders.csv")

    assert out["lines"] == ["item | amount", "Nut | 4,25", f"{description} | 12,50"]


@pytest.mark.unit
def test_markdown_tables_from_the_fallback_parser_become_rows(monkeypatch):
    markdown = "# Deck\n\n| Item | Qty |\n|---|---:|\n| Bolt | 10 |\n\nClosing"
    monkeypatch.setattr(document_lines, "_parse_with_configured_parser", lambda data, name, suffix: markdown)

    out = extract_document_lines(b"PK fake", "slides.pptx")

    assert out["lines"] == ["# Deck", "Item | Qty", "Bolt | 10", "Closing"]
    assert out["tables"] == [{"first_line": 2, "last_line": 3, "header": ["Item", "Qty"]}]


@pytest.mark.unit
def test_unsupported_type_is_an_error():
    out = extract_document_lines(b"\x00\x01", "blob.exe")

    assert "unsupported file type" in out["error"]


@pytest.mark.unit
def test_oversized_input_is_an_error(monkeypatch):
    monkeypatch.setattr(document_lines, "_max_input_bytes", lambda: 4)

    out = extract_document_lines(b"0123456789", "notes.txt")

    assert "too large" in out["error"]


@pytest.mark.unit
def test_broken_docx_is_an_error_not_an_exception():
    out = extract_document_lines(b"not a zip", "broken.docx")

    assert out["error"].startswith("could not read")


@pytest.mark.unit
def test_number_lines_prefixes_document_and_line_numbers():
    assert number_lines(3, ["a", "(p.2) b"]) == "[D3:L1] a\n[D3:L2] (p.2) b"


@pytest.mark.unit
def test_xlsx_ignores_a_forged_sheet_dimension(monkeypatch):
    openpyxl = pytest.importorskip("openpyxl")
    import re
    import zipfile

    wb = openpyxl.Workbook()
    wb.active["A1"] = "only"
    buf = io.BytesIO()
    wb.save(buf)
    src = zipfile.ZipFile(io.BytesIO(buf.getvalue()))
    out_buf = io.BytesIO()
    with zipfile.ZipFile(out_buf, "w") as out:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                data = re.sub(rb'<dimension ref="[^"]*"/>', b'<dimension ref="A1:XFD1048576"/>', data)
            out.writestr(item, data)

    converted = []
    real_cell_text = document_lines._cell_text
    monkeypatch.setattr(document_lines, "_cell_text", lambda value: converted.append(value) or real_cell_text(value))

    result = extract_document_lines(out_buf.getvalue(), "forged.xlsx")

    assert result["lines"] == ["(Sheet!A1) only"]
    # Rows are sized from their own cells, not padded to the declared 16,384 columns.
    assert len(converted) == 1

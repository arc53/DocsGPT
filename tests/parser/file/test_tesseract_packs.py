"""Pack loading, retries and visible partial reads for both Tesseract backends."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from docsgpt.core.settings import settings
from docsgpt.parser.file import ocr_parser as op
from docsgpt.parser.file.anydoc_parser import AnydocParser
from docsgpt.parser.file.bulk import SimpleDirectoryReader
from docsgpt.parser.parse_record import build_parse_record
from docsgpt.scripts import ocr_check

pytestmark = pytest.mark.unit


class Tesseract:
    """A binary whose inventory lists every pack, including a broken one."""

    def __init__(self) -> None:
        self.broken = {"chi_sim"}
        self.timeout: set[str] = set()
        self.probes: list[str] = []
        self.pages: list[str] = []
        self.text = "scanned text"
        self.stderr = b""

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        """Recognise the probe separately from a document page."""
        if "--list-langs" in cmd:
            return subprocess.CompletedProcess(cmd, 0, b"eng\nchi_sim\ndeu\n", b"")
        lang = cmd[cmd.index("-l") + 1]
        if kwargs["input"].startswith(b"P5"):
            self.probes.append(lang)
            if lang in self.timeout:
                raise subprocess.TimeoutExpired(cmd, 10)
            if lang in self.broken:
                error = f"Error opening data file /private/test/{lang}.traineddata\nFailed loading language '{lang}'"
                return subprocess.CompletedProcess(cmd, 1, b"", error.encode())
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        self.pages.append(lang)
        return subprocess.CompletedProcess(cmd, 0, self.text.encode(), self.stderr)


@pytest.fixture
def binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Tesseract:
    """Give each test a distinct installation without touching any real pack."""
    stub = Tesseract()
    monkeypatch.setenv("TESSDATA_PREFIX", str(tmp_path))
    monkeypatch.setattr(settings, "OCR_LANGS", "eng+chi_sim")
    monkeypatch.setattr(settings, "OCR_ENGINE", "tesseract")
    monkeypatch.setattr(settings, "OCR_RENDER_DPI", 72)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/tesseract")
    monkeypatch.setattr(subprocess, "run", stub)
    return stub


def _pdf(path: Path, pages: list[str | None]) -> Path:
    """Build a PDF with text or an image on each page, small enough to OCR cheaply."""
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen.canvas import Canvas

    canvas = Canvas(str(path), pagesize=(250, 250))
    for page in pages:
        if page is None:
            canvas.drawImage(ImageReader(Image.new("RGB", (80, 80), "white")), 0, 0, 250, 250)
        else:
            canvas.drawString(10, 80, page)
        canvas.showPage()
    canvas.save()
    return path


def _image(path: Path) -> Path:
    """Build a tiny valid image."""
    Image.new("RGB", (40, 40), "white").save(path)
    return path


def _captioned_scan(path: Path, caption: str) -> Path:
    """Create a page with a digital caption above a scanned region."""
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen.canvas import Canvas

    canvas = Canvas(str(path), pagesize=(300, 300))
    canvas.drawString(10, 250, caption)
    canvas.drawImage(ImageReader(Image.new("L", (60, 60), 150)), 0, 0, 200, 200)
    canvas.save()
    return path


def test_real_tesseract_lists_a_corrupt_pack_but_only_uses_it_after_repair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The probe must exercise language initialization, even when a name is in the inventory."""
    from docsgpt.parser.file.tesseract import check_languages

    if not shutil.which("tesseract"):
        pytest.skip("Tesseract isn't installed")
    inventory = subprocess.run(["tesseract", "--list-langs"], capture_output=True, check=False, text=True)
    directory = re.search(r'"([^"]+)"', inventory.stdout + inventory.stderr)
    if not directory or not (english := Path(directory[1]) / "eng.traineddata").is_file():
        pytest.skip("Cannot locate the English pack")
    (tmp_path / "eng.traineddata").symlink_to(english)
    bad = tmp_path / "broken.traineddata"
    bad.write_bytes(b"not trained data")
    monkeypatch.setenv("TESSDATA_PREFIX", str(tmp_path))
    assert b"broken" in subprocess.check_output(["tesseract", "--list-langs"])
    packs = check_languages(["eng", "broken"])
    assert packs.usable == ("eng",)
    assert packs.warning == {"unavailable": ["broken"]}
    bad.unlink()
    bad.symlink_to(english)
    assert check_languages(["eng", "broken"]).usable == ("eng", "broken")


def test_checks_each_pack_and_rechecks_only_failures_after_repair(binary: Tesseract) -> None:
    """Overrides are ordered, deduplicated and take precedence over OCR_LANGS."""
    from docsgpt.parser.file.tesseract import check_languages

    binary.timeout.add("fra")
    langs = ["deu", " chi_sim ", "fra", "deu"]
    packs = check_languages(langs)
    assert packs.usable == ("deu",)
    assert packs.warning == {"unavailable": ["chi_sim"], "unverified": ["fra"]}
    binary.broken.clear()
    binary.timeout.clear()
    assert check_languages(langs).usable == ("deu", "chi_sim", "fra")
    assert binary.probes == ["deu", "chi_sim", "fra", "chi_sim", "fra"]
    assert check_languages().usable == ("eng", "chi_sim")
    assert binary.probes[-1] == "eng"


def test_an_empty_setting_requests_no_language(binary: Tesseract, monkeypatch: pytest.MonkeyPatch) -> None:
    """English is the setting's default, not a stand-in for an empty value; the warning names the setting."""
    monkeypatch.setattr(settings, "OCR_LANGS", "")
    with pytest.raises(op.OcrLanguageError, match="OCR_LANGS"):
        op.TesseractEngine().ocr_image(Image.new("RGB", (40, 40), "white"))
    assert not binary.probes and not binary.pages


def test_native_partial_pdf_keeps_every_page_and_does_not_taint_the_next_file(
    binary: Tesseract,
    tmp_path: Path,
) -> None:
    """One missing pack is a partial extraction even when every scan yielded some text."""
    parser = op.NativeOcrPdfParser()
    mixed = _pdf(tmp_path / "mixed.pdf", ["A long digital page with plenty of text.", None, None])
    text = parser.parse_file(mixed)
    assert "long digital page" in text and text.count("scanned text") == 2
    assert binary.pages == ["eng", "eng"]
    assert binary.probes == ["eng", "chi_sim"]
    meta = parser.get_file_metadata(mixed)
    assert meta["ocr_language_warning"] == {"unavailable": ["chi_sim"]}
    assert meta["ocr_pages"] == 2 and "ocr_pages_failed" not in meta
    assert build_parse_record(parser, meta)["partial"] is True
    digital = _pdf(tmp_path / "digital.pdf", ["Brief text", "Another long digital page with plenty of text."])
    assert "Brief text" in parser.parse_file(digital)
    assert "ocr_language_warning" not in parser.get_file_metadata(digital)
    assert binary.pages == ["eng", "eng"] and binary.probes == ["eng", "chi_sim"]
    binary.broken.clear()
    assert parser.parse_file(mixed) == text
    assert binary.pages[-2:] == ["eng+chi_sim", "eng+chi_sim"]
    assert not parser.get_file_metadata(mixed).get("ocr_language_warning")


def test_no_packs_preserves_text_and_page_locations_without_using_english(binary: Tesseract, tmp_path: Path) -> None:
    """Even a page after the first failed scan must survive."""
    parser = op.NativeOcrPdfParser(engine=op.TesseractEngine(languages=["chi_sim"]))
    mixed = _pdf(tmp_path / "mixed.pdf", [None, "Digital page after a missing scanned page", None])
    assert parser.parse_file(mixed) == "Digital page after a missing scanned page"
    meta = parser.get_file_metadata(mixed)
    assert meta["ocr_pages_failed"] == 2
    assert meta["layout"]["pages"][0][2] == 2
    assert meta["ocr_language_warning"] == {"unavailable": ["chi_sim"]}
    assert not binary.pages


@pytest.mark.parametrize("recognised", ["scanned text", "Order 713\nscanned text", ""])
def test_partial_native_read_preserves_a_thin_text_layer_once(
    recognised: str, binary: Tesseract, tmp_path: Path,
) -> None:
    """A partial page's OCR may or may not include its digital caption."""
    path = _captioned_scan(tmp_path / "hybrid.pdf", "Order 713")
    binary.text = recognised
    parser = op.NativeOcrPdfParser()
    text = parser.parse_file(path)
    assert text.count("Order 713") == 1
    if recognised:
        assert "scanned text" in text
    assert parser.get_file_metadata(path)["ocr_language_warning"] == {"unavailable": ["chi_sim"]}


@pytest.mark.parametrize("image", [False, True])
def test_no_packs_for_a_scan_or_image_gives_a_safe_file_specific_reason(
    image: bool,
    binary: Tesseract,
    tmp_path: Path,
) -> None:
    """No text is a typed failure suitable for chat's native-file fallback."""
    engine = op.TesseractEngine(languages=["chi_sim"])
    parser = op.NativeOcrImageParser(engine=engine) if image else op.NativeOcrPdfParser(engine=engine)
    path = _image(tmp_path / "scan.png") if image else _pdf(tmp_path / "scan.pdf", [None])
    with pytest.raises(op.OcrLanguageError) as raised:
        parser.parse_file(path)
    assert raised.value.warning == {"unavailable": ["chi_sim"]}
    for detail in (path.name, "chi_sim", "TESSERACT_LANGS", "retry"):
        assert detail in str(raised.value)
    assert "private" not in str(raised.value)
    assert binary.pages == []


def test_native_uses_stderr_even_when_the_verified_pack_breaks_during_ocr(binary: Tesseract, tmp_path: Path) -> None:
    """A successful real command can still omit a requested pack."""
    binary.broken.clear()
    binary.stderr = b"Error opening data file /secret/chi_sim.traineddata\nFailed loading language 'chi_sim'"
    image = _image(tmp_path / "page.png")
    parser = op.NativeOcrImageParser()
    assert parser.parse_file(image) == binary.text
    assert parser.get_file_metadata(image)["ocr_language_warning"] == {"unavailable": ["chi_sim"]}
    binary.stderr = b""
    binary.broken.add("chi_sim")
    assert parser.parse_file(image) == binary.text
    assert binary.pages[-1] == "eng"


def test_empty_partial_image_is_not_a_successful_extraction(binary: Tesseract, tmp_path: Path) -> None:
    """A partial engine that returns no usable words gives the repair instructions."""
    binary.text = " "
    with pytest.raises(op.OcrLanguageError, match="chi_sim"):
        op.NativeOcrImageParser().parse_file(_image(tmp_path / "scan.png"))


def test_anydoc_mixed_pages_and_short_scan_keep_the_warning(
    binary: Tesseract, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default parser must not discard a short, real partial result."""
    import anydoc

    monkeypatch.setattr(settings, "PDF_TRUST_CHECK", False)
    monkeypatch.setattr(anydoc, "to_markdown", lambda _: "digital words")
    mixed = _pdf(tmp_path / "mix.pdf", ["Long text layer that satisfies the probe.", None])
    parser = AnydocParser(fallback_parser=op.NativeOcrPdfParser())
    assert "scanned text" in parser.parse_file(mixed)
    assert parser.get_file_metadata(mixed)["ocr_language_warning"] == {"unavailable": ["chi_sim"]}
    scan = _pdf(tmp_path / "scan.pdf", [None])
    assert parser._delegate(scan, "ignore", "needs OCR", ocr_needed=True) == binary.text


def test_reader_keeps_warning_out_of_the_document_text(binary: Tesseract, tmp_path: Path) -> None:
    """Both the raw metadata and stored parse record identify the issue."""
    image = _image(tmp_path / "scan.png")
    reader = SimpleDirectoryReader(
        input_files=[str(image)],
        file_extractor={".png": op.NativeOcrImageParser()},
        file_metadata=lambda _: {},
    )
    [doc] = reader.load_data()
    assert doc.text == binary.text
    assert doc.parse["partial"] is True
    assert doc.parse["ocr"]["language_warning"] == {"unavailable": ["chi_sim"]}


def test_ocr_check_fails_deployment_check_for_a_partial_installation(
    binary: Tesseract, capsys: pytest.CaptureFixture[str]
) -> None:
    """Reading the English sample cannot certify a missing second language."""
    binary.text = " ".join(ocr_check.SAMPLE_LINES)
    assert ocr_check.main(["--engine", "tesseract"]) == 1
    output = capsys.readouterr().out
    assert "chi_sim" in output and "TESSERACT_LANGS" in output
    assert "OCR CHECK: FAIL" in output


class Docling:
    """Record real adapter options while standing in for the optional layout models."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import sys
        from importlib.machinery import ModuleSpec
        from types import ModuleType, SimpleNamespace

        self.converters: list[tuple[bool, list[str], bool]] = []
        self.ranges: list[Any] = []
        self.results: list[str] = []
        self.options = ModuleType("docling.datamodel.pipeline_options")
        self.options.PdfPipelineOptions = SimpleNamespace
        self.options.TesseractCliOcrOptions = SimpleNamespace
        converter = ModuleType("docling.document_converter")
        converter.__spec__ = ModuleSpec("docling.document_converter", None)
        converter.InputFormat = SimpleNamespace(PDF="pdf", IMAGE="image")
        converter.PdfFormatOption = SimpleNamespace
        converter.ImageFormatOption = SimpleNamespace
        converter.DocumentConverter = self.build
        monkeypatch.setitem(sys.modules, "docling.document_converter", converter)
        monkeypatch.setitem(sys.modules, "docling.datamodel.pipeline_options", self.options)
        monkeypatch.setattr("docsgpt.parser.file.docling_parser._apply_inference_settings", lambda: None)

    def build(self, format_options: dict) -> Docling:
        """Record whether OCR actually ran and with which options."""
        pipeline = format_options["pdf"].pipeline_options
        options = getattr(pipeline, "ocr_options", None)
        self.converters.append(
            (pipeline.do_ocr, getattr(options, "lang", []), getattr(options, "force_full_page_ocr", False))
        )
        return self

    def convert(self, path: str, page_range: Any = None) -> Any:
        """A conversion result suitable for text and structured reads."""
        from types import SimpleNamespace

        self.ranges.append(page_range)
        content = self.results.pop(0)
        return SimpleNamespace(
            document=SimpleNamespace(
                pages={1: object()},
                texts=[],
                tables=[],
                export_to_markdown=lambda: content,
                export_to_dict=lambda: {"texts": [content]},
            )
        )


@pytest.fixture
def docling(monkeypatch: pytest.MonkeyPatch) -> Docling:
    """Use the Docling adapter without importing the optional dependency."""
    return Docling(monkeypatch)


def test_docling_detects_bitmap_regions_even_beside_long_text_and_rebuilds_after_repair(
    binary: Tesseract,
    docling: Docling,
    tmp_path: Path,
) -> None:
    """A hybrid page can have both selectable text and an OCR region."""
    from docsgpt.parser.file.docling_parser import DoclingPDFParser

    pdf = _captioned_scan(tmp_path / "hybrid.pdf", "A long caption, with more than thirty-two characters.")
    parser = DoclingPDFParser()
    parser.init_parser()
    assert not binary.probes
    docling.results = ["digital plus some of the image text", "digital plus all of the image text", "short"]
    assert "some" in parser.parse_file(pdf)
    assert docling.converters == [(True, ["eng"], False)]
    assert parser.get_file_metadata(pdf)["ocr_language_warning"] == {"unavailable": ["chi_sim"]}
    binary.broken.clear()
    assert "all" in parser.parse_file(pdf)
    assert docling.converters[-1] == (True, ["eng", "chi_sim"], False)
    assert "ocr_language_warning" not in parser.get_file_metadata(pdf)
    parser.ocr_languages = ["deu"]
    digital = _pdf(tmp_path / "text.pdf", ["short"])
    assert parser.parse_file(digital) == "short"
    assert "deu" not in binary.probes and docling.converters[-1][0] is False
    assert "ocr_language_warning" not in parser.get_file_metadata(digital)


def test_docling_no_requested_pack_keeps_only_embedded_text(
    binary: Tesseract, docling: Docling, tmp_path: Path
) -> None:
    """Neither the installed English pack nor Docling's default engine may be used."""
    from docsgpt.parser.file.docling_parser import DoclingPDFParser, DoclingImageParser

    parser = DoclingPDFParser(ocr_languages=["chi_sim"])
    mixed = _pdf(tmp_path / "mixed.pdf", ["text", None])
    docling.results = ["text", "<!-- image -->"]
    assert parser.parse_file(mixed) == "text"
    assert parser.get_file_metadata(mixed)["ocr_language_warning"] == {"unavailable": ["chi_sim"]}
    scan = _pdf(tmp_path / "scan.pdf", [None])
    with pytest.raises(op.OcrLanguageError, match="chi_sim"):
        parser.parse_file(scan)
    with pytest.raises(op.OcrLanguageError, match="chi_sim"):
        DoclingImageParser(ocr_languages=["chi_sim"]).parse_file(_image(tmp_path / "scan.png"))
    assert docling.converters == [(False, [], False)]


def test_docling_option_failure_reports_an_unverifiable_installation_and_reads_the_text_layer(
    binary: Tesseract,
    docling: Docling,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed Tesseract options constructor must never enable default OCR."""
    from docsgpt.parser.file.docling_parser import DoclingPDFParser

    def bad_options(**kwargs: Any) -> None:
        raise ValueError("private path")

    monkeypatch.setattr(docling.options, "TesseractCliOcrOptions", bad_options)
    mixed = _pdf(tmp_path / "mixed.pdf", ["text", None])
    parser = DoclingPDFParser(ocr_languages=["deu"])
    docling.results = ["text"]
    assert parser.parse_file(mixed) == "text"
    assert docling.converters == [(False, [], False)]
    assert parser.get_file_metadata(mixed)["ocr_language_warning"] == {"unverified": ["deu"]}


def test_docling_full_page_retry_keeps_the_verified_subset(binary: Tesseract, docling: Docling, tmp_path: Path) -> None:
    """The retry cannot revert to Docling's defaults or discard the first pass warning."""
    from docsgpt.parser.file.docling_parser import DoclingPDFParser

    scan = _pdf(tmp_path / "scan.pdf", [None])
    docling.results = ["<!-- image -->", "read on the full page retry"]
    parser = DoclingPDFParser()
    assert "full page" in parser.parse_file(scan)
    assert docling.converters == [(True, ["eng"], False), (True, ["eng"], True)]
    assert parser.get_file_metadata(scan)["ocr_language_warning"] == {"unavailable": ["chi_sim"]}


def test_docling_selected_pages_carry_the_language_warning_through_anydoc(
    binary: Tesseract, docling: Docling, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default mixed PDF path reads only the selected page."""
    import anydoc
    from docsgpt.parser.file.docling_parser import DoclingPDFParser

    monkeypatch.setattr(settings, "PDF_TRUST_CHECK", False)
    monkeypatch.setattr(anydoc, "to_markdown", lambda _: "digital text")
    pdf = _pdf(tmp_path / "mixed.pdf", ["selectable first page", None])
    fallback = DoclingPDFParser()
    parser = AnydocParser(fallback_parser=fallback)
    docling.results = ["scan words", "selectable first page"]
    assert "scan words" in parser.parse_file(pdf)
    assert docling.ranges == [(2, 2)]
    assert parser.get_file_metadata(pdf)["ocr_language_warning"] == {"unavailable": ["chi_sim"]}
    fallback.ocr_languages = ["deu"]
    assert fallback.ocr_pages(pdf, [0]) == {0: "selectable first page"}
    assert "deu" not in binary.probes
    assert not fallback.last_ocr_usage


def test_docling_selected_pages_that_read_blank_still_report_the_missing_pack(
    binary: Tesseract, docling: Docling, tmp_path: Path
) -> None:
    """Blank pages are no text: a strict read with a missing pack must name the pack, a lenient one keeps the pages."""
    from docsgpt.parser.file.docling_parser import DoclingPDFParser

    pdf = _pdf(tmp_path / "scan.pdf", [None, None])
    parser = DoclingPDFParser()
    docling.results = ["<!-- image -->", ""]
    with pytest.raises(op.OcrLanguageError, match="chi_sim"):
        parser.ocr_pages(pdf, [0, 1])
    docling.results = ["<!-- image -->", ""]
    assert parser.ocr_pages(pdf, [0, 1], skip_failed=True) == {0: "", 1: ""}
    assert parser.last_ocr_usage["ocr_language_warning"] == {"unavailable": ["chi_sim"]}
    binary.broken.clear()
    docling.results = ["<!-- image -->", ""]
    assert parser.ocr_pages(pdf, [0, 1]) == {0: "", 1: ""}


def test_docling_page_read_without_ocr_is_not_a_blank_page(
    binary: Tesseract, docling: Docling, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tesseract lost during the conversion leaves a text-only read, which cannot say that a scan is blank."""
    from docsgpt.parser.file.docling_parser import DoclingPDFParser

    pdf = _pdf(tmp_path / "scan.pdf", [None, None])
    parser = DoclingPDFParser(ocr_languages=["eng"])
    convert = docling.convert

    def lose_tesseract(path: str, page_range: Any = None) -> Any:
        if docling.converters[-1][0]:
            raise RuntimeError("Tesseract is not available")
        return convert(path, page_range)

    monkeypatch.setattr(docling, "convert", lose_tesseract)
    docling.results = ["<!-- image -->", "a digital caption"]
    assert parser.ocr_pages(pdf, [0, 1], skip_failed=True) == {1: "a digital caption"}
    assert parser.last_ocr_usage["ocr_language_warning"] == {"unverified": ["eng"]}


def test_attachment_fast_path_cannot_hide_a_scan_after_two_text_pages(binary: Tesseract, tmp_path: Path) -> None:
    """The median page has text, but chat still needs the third page's OCR."""
    from docsgpt.parser.file.pdfium_parser import PdfiumTextParser

    pdf = _pdf(tmp_path / "fast.pdf", ["a digital page with enough characters"] * 2 + [None])
    parser = PdfiumTextParser(fallback_parser=op.NativeOcrPdfParser())
    assert "scanned text" in parser.parse_file(pdf)
    assert parser.get_file_metadata(pdf)["ocr_language_warning"] == {"unavailable": ["chi_sim"]}


@pytest.mark.parametrize("output", ["structured", "markdown"])
def test_document_reader_uses_the_same_verified_options_for_structure_and_tables(
    binary: Tesseract,
    docling: Docling,
    tmp_path: Path,
    output: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A table or structure read cannot start a vanilla Docling OCR pass."""
    from docsgpt.parser import document_reader
    from docsgpt.parser.file.docling_parser import DoclingPDFParser

    monkeypatch.setattr(document_reader, "_pick_parser", lambda *args, **kwargs: DoclingPDFParser())
    pdf = _pdf(tmp_path / "source.pdf", ["digital text", None])
    docling.results = ["digital text and partial OCR"]
    result = document_reader.parse_document_bytes(
        pdf.read_bytes(),
        pdf.name,
        output=output,
        engine="docling",
        ocr="on",
        include_tables=True,
    )
    assert result["content"] == "digital text and partial OCR"
    assert docling.converters == [(True, ["eng"], False)]
    assert result["ocr_skipped"] == {"reason": "language_packs", "unavailable": ["chi_sim"]}
    assert "source.pdf" in result["note"] and "TESSERACT_LANGS" in result["note"]


def test_structured_read_respects_ocr_off(binary: Tesseract, docling: Docling, tmp_path: Path) -> None:
    """Structured reads must not choose another OCR engine when OCR is disabled."""
    from docsgpt.parser.document_reader import parse_document_bytes

    pdf = _pdf(tmp_path / "source.pdf", ["digital text", None])
    docling.results = ["digital text"]
    result = parse_document_bytes(pdf.read_bytes(), pdf.name, output="structured", ocr="off")
    assert result["content"] == "digital text" and "ocr_skipped" not in result
    assert not binary.probes
    assert docling.converters == [(False, [], False)]


def test_structured_read_reports_empty_scan_as_a_pack_problem(
    binary: Tesseract,
    docling: Docling,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The failure must name the file and packs, not suggest installing Docling."""
    from docsgpt.parser.document_reader import parse_document_bytes

    monkeypatch.setattr(settings, "OCR_LANGS", "chi_sim")
    pdf = _pdf(tmp_path / "source.pdf", [None])
    docling.results = ["<!-- image -->"]
    result = parse_document_bytes(pdf.read_bytes(), pdf.name, output="structured", ocr="on")
    assert result["code"] == "ocr_language_packs"
    assert all(s in result["error"] for s in ("source.pdf", "chi_sim", "TESSERACT_LANGS"))

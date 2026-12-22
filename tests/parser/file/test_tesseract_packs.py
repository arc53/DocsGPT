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


def test_anydoc_mixed_pages_and_short_scan_keep_the_warning(binary: Tesseract, tmp_path: Path, monkeypatch) -> None:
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


def test_ocr_check_fails_deployment_check_for_a_partial_installation(binary: Tesseract, capsys) -> None:
    """Reading the English sample cannot certify a missing second language."""
    binary.text = " ".join(ocr_check.SAMPLE_LINES)
    assert ocr_check.main(["--engine", "tesseract"]) == 1
    output = capsys.readouterr().out
    assert "chi_sim" in output and "TESSERACT_LANGS" in output
    assert "OCR CHECK: FAIL" in output

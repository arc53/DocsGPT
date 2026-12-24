"""Docling parser.

Uses docling library for advanced document parsing with layout detection,
table structure recognition, and unified document representation.

Supports: PDF, DOCX, PPTX, XLSX, HTML, XHTML, CSV, Markdown, AsciiDoc,
images (PNG, JPEG, TIFF, BMP, WEBP), WebVTT, and specialized XML formats.
"""
import importlib.util
import logging
import os
import re
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from docsgpt.parser.file.base_parser import (
    BaseParser,
    DocumentParseError,
    delegate_parse as _delegate,
)
from docsgpt.parser.file.ocr_parser import IMAGE_SUFFIXES as _IMAGE_SUFFIXES
from docsgpt.parser.file.ocr_parser import VALID_OCR_ENGINES as _VALID_OCR_ENGINES
from docsgpt.parser.file.ocr_parser import OcrLanguageError, _page_has_image, collapse_cjk_spaces
from docsgpt.parser.file.tesseract import LanguageSelection, check_languages
from docsgpt.utils import truncate_to_line_boundary

from docsgpt.core.optional_deps import install_hint

logger = logging.getLogger(__name__)


# Per-stage batch size for docling's threaded pipeline; 1 holds the
# concurrent working set to a single page (see _apply_pipeline_caps).
_PIPELINE_BATCH_SIZE = 1


def _apply_pipeline_caps(pipeline_options) -> None:
    """Cap docling's threaded-pipeline queue depth and batch sizes in place.

    hasattr-guarded so docling builds without these knobs are unaffected.
    """
    from docsgpt.core.settings import settings

    caps = {
        "queue_max_size": max(1, settings.DOCLING_PIPELINE_QUEUE_MAX_SIZE),
        "layout_batch_size": _PIPELINE_BATCH_SIZE,
        "table_batch_size": _PIPELINE_BATCH_SIZE,
        "ocr_batch_size": _PIPELINE_BATCH_SIZE,
    }
    for name, value in caps.items():
        if hasattr(pipeline_options, name):
            setattr(pipeline_options, name, value)


def _apply_inference_settings() -> None:
    """Set docling's global torch.compile toggle from ``DOCLING_COMPILE_TORCH_MODELS``.

    docling compiles its layout/table/OCR models with ``torch.compile`` by
    default. For DocsGPT's one-shot, per-file parses that warmup is never
    amortized, and it hard-fails wherever TorchInductor cannot build: it emits
    invalid Metal on Apple Silicon, and its C++ path does not quote the ``-L``
    library path, so any install directory containing a space fails to build.

    Guarded so docling builds without the inference settings are unaffected.
    """
    from docsgpt.core.settings import settings

    try:
        from docling.datamodel.settings import settings as docling_settings
    except ImportError:  # pragma: no cover - docling always present here
        return

    inference = getattr(docling_settings, "inference", None)
    if inference is not None and hasattr(inference, "compile_torch_models"):
        inference.compile_torch_models = settings.DOCLING_COMPILE_TORCH_MODELS




def _resolve_ocr_engine(requested: Optional[str]) -> str:
    """Resolve the configured engine. Tesseract is checked only for files that need it.

    Docling's own auto-selection remains available for missing ocrmac and
    rapidocr installations. A Tesseract failure must never switch engines.

    Args:
        requested: Engine name, or None to read ``settings.OCR_ENGINE``.

    Returns:
        The requested engine or Docling's auto-selection.
    """
    from docsgpt.core.settings import settings
    from docsgpt.parser.file.base_parser import module_available

    engine = str(requested or settings.OCR_ENGINE or "auto").strip().lower()
    if engine not in _VALID_OCR_ENGINES:
        logger.warning(
            f"Unknown OCR_ENGINE {engine!r}; using docling auto-selection"
        )
        return "auto"
    if engine == "deepseek":
        # DeepSeek-OCR runs only on the native backend (ocr_parser.py), which
        # resolve_ocr_backend always picks for it; a docling parser built with
        # it anyway (a direct construction) OCRs with docling's own engine.
        logger.warning("OCR_ENGINE=deepseek runs on the native OCR backend, not docling; using docling auto-selection")
        return "auto"
    if engine == "ocrmac" and (
        sys.platform != "darwin" or not module_available("ocrmac")
    ):
        logger.warning(
            "OCR_ENGINE=ocrmac needs macOS with the ocrmac package; "
            "using docling auto-selection"
        )
        return "auto"
    if engine == "rapidocr" and not module_available("rapidocr"):
        logger.warning(
            "OCR_ENGINE=rapidocr but rapidocr is not installed; "
            "using docling auto-selection"
        )
        return "auto"
    return engine


def _build_ocr_options(
    engine: str, languages: Optional[List[str]], force_full_page_ocr: bool
) -> Any:
    """Build options for an enabled engine. Tesseract receives only verified packs.

    Raises:
        OcrLanguageError: The Tesseract adapter could not be configured.
            Returning None here would silently enable another engine.
    """
    if engine == "auto":
        return None
    if engine == "tesseract":
        if not languages:
            raise OcrLanguageError({"unverified": ["OCR_LANGS"]})
        try:
            from docling.datamodel.pipeline_options import TesseractCliOcrOptions

            return TesseractCliOcrOptions(lang=languages, force_full_page_ocr=force_full_page_ocr)
        except Exception as exc:
            raise OcrLanguageError({"unverified": languages}) from exc

    try:
        if engine == "rapidocr":
            from docling.datamodel.pipeline_options import RapidOcrOptions

            return RapidOcrOptions(
                lang=languages or ["english"],
                force_full_page_ocr=force_full_page_ocr,
            )
        if engine == "ocrmac":
            from docling.datamodel.pipeline_options import OcrMacOptions

            if languages:
                return OcrMacOptions(
                    lang=languages, force_full_page_ocr=force_full_page_ocr
                )
            return OcrMacOptions(force_full_page_ocr=force_full_page_ocr)
    except ImportError as e:
        logger.warning(f"Failed to build {engine} OCR options: {e}")
        return None
    except Exception as e:
        logger.error(f"Error building {engine} OCR options: {e}")
        return None
    return None


def _tabular_content_size(file: Path) -> int:
    """Effective content size of a tabular file, in bytes.

    Docling's memory scales with cell count, and for XLSX the cell count is
    hidden by zip compression — a 2 MB xlsx can hold ~850k cells. So for the
    zip-based ``.xlsx`` the measure is the inner-uncompressed size (read from
    the central directory without decompressing); for plain-text CSV the
    on-disk size already reflects the content.

    Args:
        file: Path to the tabular file.

    Returns:
        Content size in bytes, or -1 when it can't be determined.
    """
    path = Path(file)
    try:
        if path.suffix.lower() == ".xlsx":
            with zipfile.ZipFile(path) as zf:
                return sum(info.file_size for info in zf.infolist())
        return path.stat().st_size
    except (OSError, zipfile.BadZipFile):
        try:
            return path.stat().st_size
        except OSError:
            return -1


def _exceeds_tabular_gate(file: Path) -> bool:
    """Whether a tabular file is too large (by content) to hand to docling.

    Docling materializes a ``TableCell`` model per cell, so tabular memory
    scales with cell count, not on-disk bytes (~11 KB of RSS per 4-cell CSV
    row — an 88 MB CSV needs ~26 GB). Oversized CSV/XLSX files are routed to
    the lightweight parsers in ``tabular_parser`` instead.

    Args:
        file: Path to the tabular file about to be parsed.

    Returns:
        True when the file's content exceeds ``DOCLING_TABULAR_MAX_BYTES``
        (and the gate is enabled), False otherwise or when size is unknown.
    """
    from docsgpt.core.settings import settings

    max_bytes = settings.DOCLING_TABULAR_MAX_BYTES
    if max_bytes <= 0:
        return False
    return _tabular_content_size(file) > max_bytes


def _capped_markup_copy(file: Path) -> Optional[str]:
    """Head-truncate an oversized markup file to a temp copy for docling.

    HTML/VTT have no lightweight full-content parser to fall back to (unlike
    CSV/XLSX), so element-dense markup is bounded by parsing only the first
    ``DOCLING_MARKUP_MAX_BYTES`` — enough context for retrieval, and docling's
    lenient HTML/VTT backends handle a truncated tail. Cuts on a line boundary
    when one is reasonably close to the limit.

    Args:
        file: Path to the markup file about to be parsed.

    Returns:
        Path to a temp copy the caller must delete, or None when the file is
        within the limit / the gate is disabled / the size can't be read.
    """
    from docsgpt.core.settings import settings

    max_bytes = settings.DOCLING_MARKUP_MAX_BYTES
    if max_bytes <= 0:
        return None
    try:
        if Path(file).stat().st_size <= max_bytes:
            return None
        with open(file, "rb") as src:
            head = src.read(max_bytes)
    except OSError:
        return None
    head = truncate_to_line_boundary(head)
    with tempfile.NamedTemporaryFile(
        delete=False, suffix=Path(file).suffix
    ) as tmp:
        tmp.write(head)
    return tmp.name


def _parse_markup_bounded(
    parser: "DoclingParser", file: Path, errors: str
) -> Union[str, List[str]]:
    """Run ``parser`` on ``file``, first truncating it if it is oversized markup."""
    capped = _capped_markup_copy(file)
    if capped is None:
        return DoclingParser.parse_file(parser, file, errors)
    logger.warning(
        f"Markup {Path(file).name} exceeds DOCLING_MARKUP_MAX_BYTES; "
        "parsing a head-truncated copy to bound memory"
    )
    try:
        return DoclingParser.parse_file(parser, Path(capped), errors)
    finally:
        try:
            os.unlink(capped)
        except OSError:
            pass


# Suffixes whose text comes (wholly or partly) from OCR, and are therefore
# covered by the near-empty-output dropout guard. Everything else docling
# handles (docx/xlsx/html/vtt/...) has a native text layer and legitimately
# short files, so the guard would only produce false alarms there.
_OCR_GUARDED_SUFFIXES = _IMAGE_SUFFIXES | {".pdf"}

# Chars-per-page floor below which an OCR parse is treated as a pipeline
# dropout rather than as the document's real content. Scanned pages that
# carry any text at all clear this comfortably; the observed failure mode
# returns literally zero characters per page.
_DEFAULT_OCR_MIN_CHARS_PER_PAGE = 20

# Docling emits this placeholder for a picture it did not read; it is markup,
# not document text, so it must not count towards the chars-per-page ratio.
_IMAGE_PLACEHOLDER_RE = re.compile(r"<!--\s*image\s*-->")


def _ocr_min_chars_per_page() -> int:
    """Chars-per-page floor for the OCR dropout guard; 0 disables it."""
    from docsgpt.core.settings import settings

    try:
        return int(
            settings.OCR_MIN_CHARS_PER_PAGE
        )
    except (TypeError, ValueError):
        return _DEFAULT_OCR_MIN_CHARS_PER_PAGE


def _text_char_count(content: Optional[str]) -> int:
    """Count real text characters in exported content, ignoring placeholders."""
    if not content:
        return 0
    return len(_IMAGE_PLACEHOLDER_RE.sub("", content).strip())


def _positive_len(value: object) -> int:
    """``len(value)`` when it is a positive int, 0 when it is neither."""
    try:
        length = len(value)
    except TypeError:
        return 0
    return length if isinstance(length, int) and length > 0 else 0


def _result_page_count(result: object, file: Path) -> int:
    """Page count of a conversion result, never below 1.

    Args:
        result: Docling ``ConversionResult``.
        file: Path of the file that was converted.

    Returns:
        Number of pages; 1 for images and whenever docling reports none.
    """
    if Path(file).suffix.lower() in _IMAGE_SUFFIXES:
        return 1
    document = getattr(result, "document", None)
    pages = _positive_len(getattr(document, "pages", None))
    if pages:
        return pages
    num_pages = getattr(document, "num_pages", None)
    if callable(num_pages):
        try:
            reported = num_pages()
        except Exception:  # pragma: no cover - defensive, docling-version drift
            reported = None
        if isinstance(reported, int) and reported > 0:
            return reported
    return _positive_len(getattr(result, "pages", None)) or 1


def _pdf_text_layer_probe(file: Path) -> Tuple[int, int]:
    """Measure a PDF's embedded text layer with pypdfium2.

    Used only to explain a suspected OCR dropout: a near-empty parse of a PDF
    that *does* carry a text layer means docling failed to read text it never
    needed OCR for, while an absent text layer points at the OCR stage itself.

    Args:
        file: Path to the PDF.

    Returns:
        Tuple of (page count, characters in the text layer); (0, 0) when the
        file cannot be probed.
    """
    try:
        import pypdfium2 as pdfium
    except ImportError:
        return 0, 0
    try:
        pdf = pdfium.PdfDocument(str(file))
    except Exception:
        return 0, 0
    try:
        total = 0
        for index in range(len(pdf)):
            page = pdf[index]
            textpage = page.get_textpage()
            try:
                total += max(0, textpage.count_chars())
            finally:
                textpage.close()
                page.close()
        return len(pdf), total
    except Exception:
        return 0, 0
    finally:
        pdf.close()


def _pdf_needs_ocr(file: Path, indices: Optional[List[int]] = None) -> bool:
    """Whether any selected page could need hybrid OCR, even beside a long text layer."""
    import pypdfium2 as pdfium

    try:
        pdf = pdfium.PdfDocument(str(file))
        try:
            for index in indices if indices is not None else range(len(pdf)):
                if not 0 <= index < len(pdf):
                    continue
                page = pdf[index]
                try:
                    if _page_has_image(page):
                        return True
                    text = page.get_textpage()
                    try:
                        if not text.count_chars():
                            return True
                    finally:
                        text.close()
                finally:
                    page.close()
        finally:
            pdf.close()
    except Exception:  # Let Docling read a PDF the probe cannot open.
        return True
    return False


class DoclingParser(BaseParser):
    """Parser using docling for advanced document processing.

    Docling provides:
    - Advanced PDF layout analysis
    - Table structure recognition
    - Reading order detection
    - OCR for scanned documents (engine chosen by ``OCR_ENGINE``)
    - Unified DoclingDocument format
    - Export to Markdown

    Uses hybrid OCR approach by default:
    - Text regions: Direct PDF text extraction (fast)
    - Bitmap/image regions: OCR only these areas (smart)
    """

    def __init__(
        self,
        ocr_enabled: bool = True,
        table_structure: bool = True,
        export_format: str = "markdown",
        ocr_engine: Optional[str] = None,
        ocr_languages: Optional[List[str]] = None,
        force_full_page_ocr: bool = False,
    ) -> None:
        """Initialize DoclingParser.

        Args:
            ocr_enabled: Enable OCR for bitmap/image regions in documents
            table_structure: Enable table structure recognition
            export_format: Output format ('markdown', 'text', 'html')
            ocr_engine: OCR engine when OCR is enabled — one of
                ``tesseract | auto | ocrmac | rapidocr`` (``deepseek`` belongs
                to the native backend and becomes ``auto`` here). None
                reads ``settings.OCR_ENGINE`` at converter build time.
                Unavailable Tesseract packs leave a partial extraction.
            ocr_languages: Engine-specific language list; None keeps the
                engine's own default (tesseract reads ``settings.OCR_LANGS``).
            force_full_page_ocr: Force OCR on entire page (False = smart hybrid OCR)
        """
        super().__init__()
        self.ocr_enabled = ocr_enabled
        self.table_structure = table_structure
        self.export_format = export_format
        self.ocr_engine = ocr_engine
        self.ocr_languages = ocr_languages
        self.force_full_page_ocr = force_full_page_ocr
        # Engine the current converter was built for (None with OCR off);
        # drives tesseract-specific post-processing of the export.
        self._active_ocr_engine: Optional[str] = None
        self._converter = None
        # Reuse the expensive layout pipeline only for the same effective
        # languages. No usable languages means a text-only converter.
        self._packs: Optional[LanguageSelection] = None
        if ocr_enabled:
            self.parse_version = 2
        # (path, metadata) of the most recent parse: engine and page count.
        self._last_metadata: Optional[Tuple[Path, Dict]] = None

    def get_file_metadata(self, file: Path) -> Dict:
        """The engine (``docling``, or the parser an oversized file went to) and a PDF's page count."""
        last = self._last_metadata
        return dict(last[1]) if last is not None and last[0] == Path(file) else {}

    def _note_parse(self, file: Path, pages: Optional[int] = None) -> None:
        metadata: Dict = {"parse_engine": "docling", **self._language_metadata()}
        if pages and Path(file).suffix.lower() == ".pdf":
            metadata["pdf_pages"] = pages
        self._last_metadata = (Path(file), metadata)

    def _delegated(self, parser: BaseParser, file: Path, errors: str) -> Union[str, List[str]]:
        """Hand ``file`` to a lighter parser (``delegate_parse``), keeping what it reports as this parse's."""
        result = _delegate(parser, file, errors)
        try:
            metadata = dict(parser.get_file_metadata(file) or {})
        except Exception:  # noqa: BLE001 - metadata must never fail a parse
            metadata = {}
        metadata["parse_engine"] = type(parser).__name__
        self._last_metadata = (Path(file), metadata)
        return result

    def _language_metadata(self) -> Dict[str, Any]:
        """Only the current file's pack warning, including for a text-only fallback."""
        return {"ocr_language_warning": self._packs.warning} if self._packs and self._packs.warning else {}

    def _prepare_converter(self, file: Path, indices: Optional[List[int]] = None) -> None:
        """Check languages for OCR work and rebuild a stale converter after a repair."""
        if self._converter is None and not self.parser_config_set:
            self.init_parser()
        if self.ocr_enabled and _resolve_ocr_engine(self.ocr_engine) == "tesseract":
            suffix = Path(file).suffix.lower()
            needs_ocr = suffix in _IMAGE_SUFFIXES or (
                suffix == ".pdf" and (self.force_full_page_ocr or _pdf_needs_ocr(file, indices))
            )
            packs = check_languages(self.ocr_languages) if needs_ocr else LanguageSelection((), {})
            if self._packs is not None and packs.usable != self._packs.usable:
                self._converter = None
            self._packs = packs
            if not packs.usable and suffix in _IMAGE_SUFFIXES:
                raise OcrLanguageError(packs.warning, Path(file).name)
        if self._converter is None:
            try:
                self._converter = self._create_converter()
            except OcrLanguageError as exc:
                self._without_tesseract(file, exc.warning)

    def _without_tesseract(self, file: Path, warning: Dict[str, List[str]]) -> None:
        """Keep the embedded text when Docling cannot initialise the verified packs."""
        previous = self._packs.warning if self._packs else {}
        combined = {key: list(values) for key, values in previous.items()}
        for key, values in warning.items():
            combined.setdefault(key, []).extend(values)
        self._packs = LanguageSelection((), combined)
        self._converter = None
        if Path(file).suffix.lower() != ".pdf":
            raise OcrLanguageError(combined, Path(file).name)
        self._converter = self._create_converter()

    def _create_converter(self) -> Any:
        """Create a docling converter for the configured OCR engine.

        - ``ocr_enabled=False``: no OCR, native text extraction only.
        - Classic engines (tesseract / auto / ocrmac / rapidocr): the standard
          PDF pipeline (layout + TableFormer) with that engine's OCR options.
          ``force_full_page_ocr=False`` (default) OCRs only the bitmap regions
          the layout model finds; True routes whole pages through OCR.

        Returns:
            DocumentConverter instance
        """
        from docling.document_converter import (
            DocumentConverter,
            ImageFormatOption,
            InputFormat,
            PdfFormatOption,
        )
        from docling.datamodel.pipeline_options import PdfPipelineOptions

        _apply_inference_settings()

        engine = _resolve_ocr_engine(self.ocr_engine) if self.ocr_enabled else None
        languages = self.ocr_languages
        if engine == "tesseract":
            packs = self._packs or check_languages(self.ocr_languages)
            languages = list(packs.usable)
            if not languages:
                engine = None
        self._active_ocr_engine = engine

        pipeline_options = PdfPipelineOptions(
            do_ocr=engine is not None,
            do_table_structure=self.table_structure,
        )
        _apply_pipeline_caps(pipeline_options)

        if engine is not None:
            ocr_options = _build_ocr_options(
                engine, languages, self.force_full_page_ocr
            )
            if ocr_options is not None:
                pipeline_options.ocr_options = ocr_options
            # Docling's *default* OCR options carry their own flag, so without
            # this the setting was silently dropped whenever no explicit
            # options were built (engine=auto, or a build failure) — including
            # the dropout retry, whose whole point is forcing full-page OCR.
            active_ocr_options = getattr(pipeline_options, "ocr_options", None)
            if hasattr(active_ocr_options, "force_full_page_ocr"):
                active_ocr_options.force_full_page_ocr = self.force_full_page_ocr

        return DocumentConverter(
            format_options={
                InputFormat.PDF: PdfFormatOption(
                    pipeline_options=pipeline_options,
                ),
                InputFormat.IMAGE: ImageFormatOption(
                    pipeline_options=pipeline_options,
                ),
            }
        )

    def _init_parser(self) -> Dict:
        """Initialize the docling converter with hybrid OCR."""
        from docsgpt.core.settings import settings

        logger.info("Initializing DoclingParser...")
        logger.info(f"  ocr_enabled={self.ocr_enabled}")
        logger.info(f"  force_full_page_ocr={self.force_full_page_ocr}")
        logger.info(f"  ocr_engine={self.ocr_engine or settings.OCR_ENGINE}")

        # find_spec raises when the parent package is absent, so the hint has
        # to cover both a missing docling and a docling without the submodule.
        try:
            converter_spec = importlib.util.find_spec("docling.document_converter")
        except ModuleNotFoundError:
            converter_spec = None
        if converter_spec is None:
            raise ImportError(f"docling is required for DoclingParser. {install_hint('docling')}")

        # The Tesseract pipeline is built per effective selection, once
        # we know whether this file has anything to OCR.
        if not self.ocr_enabled or _resolve_ocr_engine(self.ocr_engine) != "tesseract":
            self._converter = self._create_converter()

        logger.info("DoclingParser initialized successfully")
        return {
            "ocr_enabled": self.ocr_enabled,
            "table_structure": self.table_structure,
            "export_format": self.export_format,
            "ocr_engine": self.ocr_engine,
            "ocr_languages": self.ocr_languages,
            "force_full_page_ocr": self.force_full_page_ocr,
        }

    def _export_content(self, document) -> str:
        """Export document content in the configured format.

        Handles edge case where text is nested under picture elements (e.g., OCR'd
        images). If the standard export returns minimal content but document.texts
        contains extracted text, falls back to direct text extraction.
        """
        if self.export_format == "markdown":
            content = document.export_to_markdown()
        elif self.export_format == "html":
            content = document.export_to_html()
        else:
            content = document.export_to_text()

        # Handle case where text is nested under pictures (common with OCR'd images)
        # Standard exports may return just "<!-- image -->" while actual text exists
        stripped_content = content.strip()
        is_minimal = len(stripped_content) < 50 or stripped_content == "<!-- image -->"

        if is_minimal and hasattr(document, "texts") and document.texts:
            # Extract text directly from document.texts
            extracted_texts = [t.text for t in document.texts if t.text]
            if extracted_texts:
                logger.info(
                    f"Standard export minimal ({len(stripped_content)} chars), "
                    f"extracting {len(extracted_texts)} texts directly"
                )
                content = "\n\n".join(extracted_texts)

        return self._postprocess_ocr_text(content)

    def _postprocess_ocr_text(self, content: str) -> str:
        """Engine-specific cleanup of OCR'd text.

        tesseract's CJK models space every glyph ("互相 保密 协议"); the native
        backend collapses that in ``TesseractEngine`` and the docling path
        needs the same treatment or Chinese scans index worse here than there.
        Other engines (and OCR off) return the export untouched. Only the PDF
        and image parsers construct with OCR on — the office/markup parsers
        never OCR, so their born-digital text must not be rewritten. On a
        hybrid-OCR PDF the collapse still covers the whole export, native
        text included; deliberate spaces inside CJK runs are rare enough
        there that indexing scans correctly wins.
        """
        if self.ocr_enabled and self._active_ocr_engine == "tesseract":
            return collapse_cjk_spaces(content)
        return content

    def _ocr_guard_applies(self, file: Path) -> bool:
        """Whether the near-empty-output dropout guard covers this parse."""
        return (
            bool(self.ocr_enabled)
            and (self._packs is None or bool(self._packs.usable))
            and _ocr_min_chars_per_page() > 0
            and Path(file).suffix.lower() in _OCR_GUARDED_SUFFIXES
        )

    def _recover_from_ocr_dropout(
        self, file: Path, first_pass_chars: int, pages: int
    ) -> Tuple[str, int, Any]:
        """Retry a near-empty OCR parse once on a fresh full-page-OCR converter.

        Docling caches its pipeline (and the threaded page queue behind it) on
        the ``DocumentConverter`` instance, so a converter that has degraded
        mid-worker keeps returning empty pages while a fresh one starts clean —
        hence a brand new converter rather than a second `convert` call.

        ``self._converter`` is dropped either way instead of being replaced by
        the retry converter: the degraded instance must not survive, but the
        retry one is configured for full-page OCR, and keeping it would impose
        that cost (and its worse results on text PDFs) on every later file in
        the worker. The next parse lazily rebuilds one with normal options.

        Args:
            file: Path to the file being parsed.
            first_pass_chars: Text characters the first pass produced.
            pages: Page count reported for the first pass.

        Returns:
            ``(content, pages, document)``: the retry's content, either because it
            cleared the chars-per-page floor or because the document is
            genuinely text-sparse, and the page count the retry reported
            (never below the first pass's), and its structured document.

        Raises:
            DocumentParseError: Only with positive evidence of a dropout — a
                PDF text layer docling should have read without OCR, or a
                multi-page document that OCR'd to literally zero characters.
        """
        name = Path(file).name
        logger.warning(
            "OCR output for %s is near-empty (%d chars over %d page(s)); "
            "retrying once on a fresh converter with full-page OCR",
            name,
            first_pass_chars,
            pages,
        )
        original_force_full_page_ocr = self.force_full_page_ocr
        try:
            self.force_full_page_ocr = True
            try:
                self._converter = self._create_converter()
            except OcrLanguageError as exc:
                self._without_tesseract(file, exc.warning)
            result = self._convert(file)
            content = self._export_content(result.document)
        finally:
            self.force_full_page_ocr = original_force_full_page_ocr
            self._converter = None

        retry_chars = _text_char_count(content)
        retry_pages = max(pages, _result_page_count(result, file))
        if retry_chars >= _ocr_min_chars_per_page() * retry_pages:
            logger.warning(
                "Recovered %s on retry: %d chars over %d page(s) after a "
                "near-empty first pass (%d chars); the degraded converter has "
                "been discarded",
                name,
                retry_chars,
                retry_pages,
                first_pass_chars,
            )
            return content, retry_pages, result.document

        detail = ""
        layer_pages = layer_chars = 0
        if Path(file).suffix.lower() == ".pdf":
            layer_pages, layer_chars = _pdf_text_layer_probe(file)
            if layer_chars > 0:
                detail = (
                    f" The PDF carries a {layer_chars}-char text layer over "
                    f"{layer_pages} page(s) that docling should have read "
                    "without OCR at all."
                )
            elif layer_pages > 0:
                detail = (
                    f" The PDF has no text layer over {layer_pages} page(s), "
                    "so OCR was the only possible source."
                )

        # Sparse is not the same as dropped. Fail only on positive evidence
        # that there was text to find: a text layer docling should have read
        # without OCR, or a multi-page document that OCR'd to literally
        # nothing (the observed incident). A photo, logo, chart or picture-led
        # catalogue is genuinely text-poor — failing it would reject the
        # upload permanently, since DocumentParseError skips autoretry.
        if self._packs and self._packs.warning:
            return content, retry_pages, result.document
        if layer_chars > 0 or (retry_chars == 0 and retry_pages > 1):
            raise DocumentParseError(
                f"OCR produced {retry_chars} chars over {retry_pages} pages for "
                f"{name}; likely OCR pipeline dropout — document not indexed."
                + detail
            )

        logger.warning(
            "%s yielded only %d chars over %d page(s) after a full-page-OCR "
            "retry; indexing it as genuinely text-sparse rather than treating "
            "it as an OCR dropout.%s",
            name,
            retry_chars,
            retry_pages,
            detail,
        )
        return content, retry_pages, result.document

    def parse_file(self, file: Path, errors: str = "ignore") -> Union[str, List[str]]:
        """Parse file using docling with hybrid OCR.

        Uses smart OCR approach where the layout model detects text vs bitmap
        regions. Text is extracted directly, bitmaps are OCR'd only when needed.

        When OCR is enabled for a PDF or image, a near-empty result is retried
        once on a fresh converter. It is only rejected as a pipeline dropout if
        the retry is near-empty *and* there is evidence text was there to find;
        a genuinely text-sparse document (a photo, a picture-led catalogue) is
        indexed with a warning.

        Args:
            file: Path to the file to parse
            errors: Error handling mode (ignored, docling handles internally)

        Returns:
            Parsed document content as markdown string

        Raises:
            DocumentParseError: If docling fails, or if an OCR parse stays
                near-empty across both passes on a document that demonstrably
                carried text.
        """
        return self.convert_document(file)[1]

    def convert_document(self, file: Path) -> Tuple[Any, str]:
        """Return the structured document and text from the same checked conversion."""
        self._last_metadata = None
        self._prepare_converter(file)
        try:
            logger.info(f"Converting file with hybrid OCR: {file}")
            result = self._convert(file)
            document = result.document
            content = self._export_content(document)
            pages = _result_page_count(result, file)
            chars = _text_char_count(content)
            logger.info(
                "Parse complete for %s: %d chars (%d text) over %d page(s), "
                "%.1f chars/page",
                Path(file).name,
                len(content),
                chars,
                pages,
                chars / pages,
            )

            # A partial installation explains a sparse read. Never replace
            # readable text with a full-page pass in the wrong language.
            warning = self._packs.warning if self._packs else {}
            if self._ocr_guard_applies(file) and chars < _ocr_min_chars_per_page() * pages and not (warning and chars):
                content, pages, document = self._recover_from_ocr_dropout(file, chars, pages)
            if self._packs and self._packs.warning and not _text_char_count(content):
                raise OcrLanguageError(self._packs.warning, Path(file).name)
            self._note_parse(Path(file), pages)
            return document, content

        except DocumentParseError:
            # Already the loud, actionable failure — do not re-wrap it into a
            # generic "Failed to parse ..." and lose the dropout diagnosis.
            raise
        except Exception as e:
            logger.error(f"Error parsing file with docling: {e}", exc_info=True)
            # ``errors`` governs *decoding* leniency, not whether a total
            # conversion failure may be substituted for the document. Returning
            # the message here (the old ``errors == "ignore"`` branch) made the
            # caller store the traceback as the file's text and report the
            # upload successful — the model then read the error as the document.
            raise DocumentParseError(
                f"Failed to parse {Path(file).name} with docling: {e}"
            ) from e

    def _convert(self, file: Path, **kwargs: Any) -> Any:
        """Handle a Tesseract setup failure deferred until Docling builds its pipeline."""
        try:
            return self._converter.convert(str(file), **kwargs)
        except Exception as exc:
            if not (self._packs and self._packs.usable) or not (
                type(exc).__name__ == "OcrLanguageNotSupportedError" or "tesseract is not available" in str(exc).lower()
            ):
                raise
            self._without_tesseract(file, {"unverified": list(self._packs.usable)})
            return self._converter.convert(str(file), **kwargs)


class DoclingPDFParser(DoclingParser):
    """Docling-based PDF parser with advanced features and configurable OCR.

    Uses hybrid OCR approach by default:
    - Text regions: Direct PDF text extraction (fast)
    - Bitmap/image regions: OCR only these areas (smart)

    Set force_full_page_ocr=True only for fully scanned documents.
    """

    batch_ocr_pages = True

    def __init__(
        self,
        ocr_enabled: bool = True,
        table_structure: bool = True,
        ocr_engine: Optional[str] = None,
        ocr_languages: Optional[List[str]] = None,
        force_full_page_ocr: bool = False,
    ) -> None:
        super().__init__(
            ocr_enabled=ocr_enabled,
            table_structure=table_structure,
            export_format="markdown",
            ocr_engine=ocr_engine,
            ocr_languages=ocr_languages,
            force_full_page_ocr=force_full_page_ocr,
        )
        self.last_ocr_usage: Dict[str, Any] = {}

    def ocr_pages(self, file: Path, indices: List[int], skip_failed: bool = False) -> Dict[int, str]:
        """Read selected pages for AnyDoc, reporting the same pack issues as a whole-file read.

        Args:
            file: The PDF.
            indices: Zero-based page indices.
            skip_failed: Keep other pages when one fails, as AnyDoc already has the text layer.

        Returns:
            Page index to text, ``""`` for a page that was read and has none (blank, or only a picture).
            With ``skip_failed`` a page is left out only when it failed or its OCR could not run. AnyDoc
            copies ``last_ocr_usage`` into the file's parse record.

        Raises:
            DocumentParseError: A page failed and ``skip_failed`` is off.
            OcrLanguageError: No page gave any text and a requested language pack is missing.
        """
        path = Path(file)
        self.last_ocr_usage = {}
        requested = list(dict.fromkeys(index for index in indices if index >= 0))
        if not requested:
            return {}
        self._prepare_converter(path, requested)
        self.last_ocr_usage = self._language_metadata()
        if skip_failed and self._packs and not self._packs.usable and self._packs.warning:
            return {}
        texts: Dict[int, str] = {}
        for index in requested:
            try:
                result = self._convert(path, page_range=(index + 1, index + 1))
                self.last_ocr_usage = self._language_metadata()
                text = self._export_content(result.document).strip()
                if _text_char_count(text):
                    texts[index] = text
                elif not (self._packs and self._packs.warning and not self._packs.usable):
                    # Without a usable pack this was a text-only read: the page may hold a scan nobody read.
                    texts[index] = ""
            except Exception as exc:
                if skip_failed:
                    logger.warning("Could not OCR page %d of %s", index + 1, path.name, exc_info=True)
                    continue
                raise DocumentParseError(
                    f"Failed to OCR page {index + 1} of {path.name} with docling: {exc}"
                ) from exc
        if not any(texts.values()) and not skip_failed and self._packs and self._packs.warning:
            raise OcrLanguageError(self._packs.warning, path.name)
        return texts


class DoclingDocxParser(DoclingParser):
    """Docling-based DOCX parser."""

    def __init__(self):
        super().__init__(ocr_enabled=False, export_format="markdown")


class DoclingPPTXParser(DoclingParser):
    """Docling-based PPTX parser."""

    def __init__(self):
        super().__init__(ocr_enabled=False, export_format="markdown")


class DoclingXLSXParser(DoclingParser):
    """Docling-based XLSX parser with table structure."""

    #: The oversized-file fallback (``ExcelParser``) now reads every sheet: the parse cache reads it again.
    parse_version = 2

    def __init__(self):
        super().__init__(ocr_enabled=False, table_structure=True, export_format="markdown")

    def parse_file(self, file: Path, errors: str = "ignore") -> Union[str, List[str]]:
        """Parse an XLSX file, delegating oversized files to ``ExcelParser``."""
        if _exceeds_tabular_gate(file):
            logger.warning(
                f"XLSX {file.name} exceeds DOCLING_TABULAR_MAX_BYTES; "
                "using lightweight Excel parser instead of docling"
            )
            from docsgpt.parser.file.tabular_parser import ExcelParser

            return self._delegated(ExcelParser(), file, errors)
        return super().parse_file(file, errors)


class DoclingHTMLParser(DoclingParser):
    """Docling-based HTML parser."""

    def __init__(self):
        super().__init__(ocr_enabled=False, export_format="markdown")

    def parse_file(self, file: Path, errors: str = "ignore") -> Union[str, List[str]]:
        """Parse HTML, truncating oversized element-dense markup first."""
        return _parse_markup_bounded(self, file, errors)


class DoclingImageParser(DoclingParser):
    """Docling-based image parser with configurable OCR.

    For images, force_full_page_ocr=True is used since images are entirely
    visual and require full OCR to extract any text.
    """

    def __init__(
        self,
        ocr_enabled: bool = True,
        ocr_engine: Optional[str] = None,
        ocr_languages: Optional[List[str]] = None,
        force_full_page_ocr: bool = True,
    ):
        super().__init__(
            ocr_enabled=ocr_enabled,
            export_format="markdown",
            ocr_engine=ocr_engine,
            ocr_languages=ocr_languages,
            force_full_page_ocr=force_full_page_ocr,
        )


class DoclingCSVParser(DoclingParser):
    """Docling-based CSV parser."""

    def __init__(self):
        super().__init__(ocr_enabled=False, table_structure=True, export_format="markdown")

    def parse_file(self, file: Path, errors: str = "ignore") -> Union[str, List[str]]:
        """Parse a CSV file, delegating oversized files to the plain ``CSVParser``."""
        if _exceeds_tabular_gate(file):
            logger.warning(
                f"CSV {file.name} exceeds DOCLING_TABULAR_MAX_BYTES; "
                "using plain CSV parser instead of docling"
            )
            from docsgpt.parser.file.tabular_parser import CSVParser

            return self._delegated(CSVParser(), file, errors)
        return super().parse_file(file, errors)


class DoclingMarkdownParser(DoclingParser):
    """Docling-based Markdown parser."""

    def __init__(self):
        super().__init__(ocr_enabled=False, export_format="markdown")


class DoclingAsciiDocParser(DoclingParser):
    """Docling-based AsciiDoc parser."""

    def __init__(self):
        super().__init__(ocr_enabled=False, export_format="markdown")


class DoclingVTTParser(DoclingParser):
    """Docling-based WebVTT (video text tracks) parser."""

    def __init__(self):
        super().__init__(ocr_enabled=False, export_format="markdown")

    def parse_file(self, file: Path, errors: str = "ignore") -> Union[str, List[str]]:
        """Parse WebVTT, truncating oversized cue-dense tracks first."""
        return _parse_markup_bounded(self, file, errors)


class DoclingXMLParser(DoclingParser):
    """Docling-based XML parser (USPTO, JATS)."""

    def __init__(self):
        super().__init__(ocr_enabled=False, export_format="markdown")

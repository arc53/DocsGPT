"""anydoc parser.

Converts documents to GitHub-Flavored Markdown with `firecrawl-anydoc
<https://github.com/firecrawl/anydoc>`_: a single Rust extension with no ML
models and no Python dependencies. Measured against docling on a 20-document
corpus it was 20-160x faster per file (1.2 s vs 193 s on a 150-page annual
report), imported in 6 ms instead of 3.9 s, and peaked at 107 MB RSS instead
of 2.3 GB, with equivalent output on clean office files, CSV and text-layer
PDFs.

anydoc never OCRs. It *detects* a scanned or image-only PDF and raises
``NeedsOcrError`` (``UnsupportedError`` "OCR is required" before 0.2.4),
which is the routing point: a parser given a ``fallback_parser`` (docling
when installed, the native OCR parser when OCR is on without docling,
otherwise the legacy parser for the suffix) delegates there; without one the
file fails loudly as ``DocumentParseError`` rather than being stored empty.
"""
import logging
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union

from docsgpt.core.settings import settings
from docsgpt.parser.file.base_parser import (
    BaseParser,
    DocumentParseError,
    NoTextLayerError,
    delegate_parse,
    module_available,
    text_chars,
)

logger = logging.getLogger(__name__)

# A fallback parse (scanned-PDF delegation or trust-check re-parse) yielding
# fewer stripped characters than this is an empty document in the making,
# not content.
_MIN_SCAN_FALLBACK_CHARS = 50

# Suffixes anydoc 0.2.4 converts, verified with ``anydoc.format_from_extension``.
# ``.epub`` is deliberately absent: it stays on ``EpubParser``.
ANYDOC_SUFFIXES: Tuple[str, ...] = (
    # Word processing
    ".pdf",
    ".docx",
    ".docm",
    ".doc",
    ".odt",
    ".rtf",
    # Presentations
    ".pptx",
    ".pptm",
    ".ppsx",
    ".ppsm",
    ".ppt",
    ".pps",
    ".pot",
    ".odp",
    # Spreadsheets / tabular
    ".xlsx",
    ".xlsm",
    ".xlsb",
    ".xls",
    ".ods",
    ".csv",
)


# The five formats every engine has its own parser for (docling / legacy);
# under the anydoc engine they get that parser as the fallback. Everything
# else in ``ANYDOC_SUFFIXES`` is anydoc-only ("gained") and is mapped to a
# fallback-less ``AnydocParser`` in every parser map.
_CORE_SUFFIXES = frozenset({".pdf", ".docx", ".pptx", ".xlsx", ".csv"})

# Spreadsheets anydoc may refuse on its fixed, non-configurable limits
# (2M XML nodes per part, 128 MiB decompressed per part — a ~265k-row sheet
# trips them) that the plain tabular parsers read fine in a few hundred MB.
# For these a ResourceLimitError is a reason to delegate, not to fail.
_TABULAR_SUFFIXES = frozenset({".csv", ".xlsx", ".xlsm", ".xlsb", ".xls", ".ods"})
ANYDOC_GAINED_SUFFIXES: Tuple[str, ...] = tuple(
    suffix for suffix in ANYDOC_SUFFIXES if suffix not in _CORE_SUFFIXES
)


def anydoc_available() -> bool:
    """Whether the ``anydoc`` extension can be imported."""
    return module_available("anydoc")


def _result_chars(result: Union[str, List[str]]) -> int:
    """Stripped character count of a parser result (str or list of rows), image placeholders left out."""
    return text_chars(result)


def _needs_ocr(exc: Exception) -> bool:
    """Whether an ``anydoc.ConvertError`` means "text exists but needs OCR".

    anydoc 0.2.4 raises a dedicated ``NeedsOcrError`` for a PDF with no text
    layer; 0.2.3 raised ``UnsupportedError`` with "OCR" in the message. Both
    spellings route the same way, and the class is looked up lazily so an
    anydoc without it still works.
    """
    import anydoc

    needs_ocr_error = getattr(anydoc, "NeedsOcrError", None)
    if needs_ocr_error is not None and isinstance(exc, needs_ocr_error):
        return True
    return isinstance(exc, anydoc.UnsupportedError) and "OCR" in str(exc)


def _is_docling_backed(parser: Optional[BaseParser]) -> bool:
    """True when ``parser`` is a docling parser (worth a trust-check re-parse).

    Looks through ``NativeOcrPdfParser``, which under ``OCR_BACKEND=native``
    wraps the docling PDF parser as its ``text_parser`` and hands text-layer
    PDFs — the only kind the trust check flags — straight to it.
    """
    if parser is None:
        return False
    try:
        from docsgpt.parser.file.docling_parser import DoclingParser
    except ImportError:
        return False
    if isinstance(parser, DoclingParser):
        return True
    return isinstance(getattr(parser, "text_parser", None), DoclingParser)


class AnydocParser(BaseParser):
    """Markdown conversion via ``anydoc.to_markdown`` with a typed fallback.

    Attributes:
        fallback_parser: Parser used when anydoc cannot convert the file
            (scanned PDF, unsupported or malformed input). ``None`` means
            such files raise ``DocumentParseError``.
        last_engine: Name of the engine that produced the most recent parse:
            ``"anydoc"``, or the fallback parser's ``last_engine`` / class
            name when it was delegated to. Mirrors ``PdfiumTextParser`` so
            the attachment worker records what actually ran.
    """

    def __init__(
        self,
        fallback_parser: Optional[BaseParser] = None,
        parser_config: Optional[Dict] = None,
    ) -> None:
        super().__init__(parser_config)
        self.fallback_parser = fallback_parser
        self.last_engine: Optional[str] = None
        # (path, problems) from the most recent parse whose output the trust
        # check flagged but kept — surfaced via ``get_file_metadata`` as
        # ``parse_warnings`` so the document carries its own caveat.
        self._last_warnings: Optional[Tuple[Path, List[str]]] = None
        # (path, count) of scanned pages OCR'd into the most recent parse.
        self._last_ocr_pages: Optional[Tuple[Path, int]] = None
        # (path, ocr_* fields) the OCR fallback reported for the most recent
        # parse: request and token counts of an API engine, and for a fully
        # scanned file the fallback's page count.
        self._last_ocr_metadata: Optional[Tuple[Path, Dict]] = None
        # (path, count) of scanned pages the most recent parse left out
        # because their OCR failed: the document is incomplete.
        self._last_ocr_failed: Optional[Tuple[Path, int]] = None
        # (path, metadata) the parser the most recent parse was handed to
        # reported (its engine, page count and layout), when it was.
        self._last_fallback_metadata: Optional[Tuple[Path, Dict]] = None
        # (path, engine) of the most recent parse, for its metadata.
        self._last_parsed: Optional[Tuple[Path, Optional[str]]] = None
        # (path, reason, count) of scanned pages the most recent parse left
        # out because OCR was refused for the run (no allowance, no payer).
        self._last_ocr_refused: Optional[Tuple[Path, str, int]] = None

    def _init_parser(self) -> Dict:
        # Import for real rather than trusting ``find_spec``: a wheel whose
        # native extension fails to load (glibc/arch mismatch) has a spec but
        # no importable module, and that must fail here — where the ingest
        # task treats it as a setup error — not as a bare ImportError from
        # ``parse_file`` mid-batch, which ``load_data`` does not catch.
        try:
            import anydoc  # noqa: F401
        except ImportError as exc:
            raise ImportError(
                "firecrawl-anydoc is required for AnydocParser. "
                "Install it with: pip install firecrawl-anydoc"
            ) from exc
        fallback = self.fallback_parser
        return {"fallback_parser": type(fallback).__name__ if fallback else None}

    def parse_file(self, file: Path, errors: str = "ignore") -> Union[str, List[str]]:
        """Convert ``file`` to Markdown, noting the engine that produced it for ``get_file_metadata``.

        Args:
            file: Path to the document.
            errors: Decoding error policy; anydoc decodes internally, so this
                is only forwarded to the fallback parser.

        Returns:
            The document as Markdown.

        Raises:
            DocumentParseError: When neither anydoc nor the fallback could
                produce text for the file, or anydoc hit a resource limit.
        """
        path = Path(file)
        self._last_warnings = None
        self._last_ocr_pages = None
        self._last_ocr_metadata = None
        self._last_ocr_failed = None
        self._last_ocr_refused = None
        self._last_fallback_metadata = None
        self._last_parsed = None
        result = self._convert(path, errors)
        self._last_parsed = (path, self.last_engine)
        return result

    def _convert(self, path: Path, errors: str) -> Union[str, List[str]]:
        """Convert ``path`` with anydoc, or hand it to the fallback parser (see ``parse_file``)."""
        import anydoc

        try:
            content = anydoc.to_markdown(str(path))
        except anydoc.ResourceLimitError as exc:
            # anydoc refused because the file is too expensive (declared
            # decompression size, nesting depth, node count). For office
            # documents a heavier engine would spend exactly what was just
            # refused, so this is terminal. Spreadsheets are the exception:
            # anydoc's cell/node limits sit below what ordinary business
            # exports reach, and the tabular fallback (docling's gate hands
            # oversized sheets to pandas/openpyxl) is lighter, not heavier.
            if path.suffix.lower() in _TABULAR_SUFFIXES and self.fallback_parser is not None:
                return self._delegate(path, errors, f"{type(exc).__name__}: {exc}")
            self.last_engine = None
            raise DocumentParseError(
                f"Failed to parse {path.name}: {type(exc).__name__}: {exc}"
            ) from exc
        except anydoc.ConvertError as exc:
            # Typed, per-document failures another engine may still handle:
            # NeedsOcrError (scanned PDF), UnsupportedError (unknown format),
            # MalformedError, EncryptedError, MissingPartError.
            return self._delegate(
                path, errors, f"{type(exc).__name__}: {exc}", ocr_needed=_needs_ocr(exc)
            )
        except OSError as exc:
            raise DocumentParseError(
                f"Failed to parse {path.name}: the file could not be read."
            ) from exc
        except Exception as exc:
            logger.error(f"anydoc failed on {path.name}: {exc}", exc_info=True)
            raise DocumentParseError(
                f"Failed to parse {path.name} with anydoc: {exc}"
            ) from exc

        if not content or not content.strip():
            return self._delegate(path, errors, "anydoc produced no text")

        self.last_engine = "anydoc"
        if path.suffix.lower() == ".pdf":
            content = self._finish_pdf(path, content, errors)
        return content

    def _finish_pdf(self, path: Path, content: str, errors: str) -> Union[str, List[str]]:
        """Post-process a successful anydoc PDF conversion.

        Three PDF-only steps:

        1. Trust check (``PDF_TRUST_CHECK``): the two classes where anydoc
           drops text *silently* — Type0 fonts without ToUnicode, and
           CJK-declaring PDFs with CJK-less output. A flagged file re-parses
           on the docling fallback when one is wired; otherwise the anydoc
           output is kept and the problems ride along as ``parse_warnings``
           metadata.
        2. Mixed documents: anydoc only refuses a PDF when *every* page lacks
           text, so a text document with scanned pages in it converts fine
           and silently loses those pages. When the fallback parser can OCR
           (it is wired with OCR on), the pages with no text layer are OCR'd
           through it and appended (``_ocr_scanned_pages``).
        3. ``ANYDOC_TABLEIZE`` (off by default): rewrite dot-leader /
           whitespace table runs as GFM tables. Never applied to a docling
           re-parse — docling emits real tables already.
        """
        problems = self._trust_problems(path, content)
        if problems:
            rerouted = self._reroute_flagged(path, errors, problems)
            if rerouted is not None:
                return rerouted
            self._last_warnings = (path, problems)
            logger.warning(
                f"anydoc output for {path.name} failed the PDF trust check "
                f"({'; '.join(problems)}); keeping it with parse_warnings"
            )
        content = self._ocr_scanned_pages(path, content)
        if settings.ANYDOC_TABLEIZE:
            from docsgpt.parser.file.tableize import tableize

            content = tableize(content)
        return content

    def _trust_problems(self, path: Path, content: str) -> List[str]:
        """Trust-check findings for ``content``; [] when disabled, clean, or the check errors."""
        if not settings.PDF_TRUST_CHECK:
            return []
        try:
            from docsgpt.parser.file.pdf_trust import verify_pdf_file

            return verify_pdf_file(path, content)
        except Exception:
            # The check exists to catch silent loss; it must never turn a
            # successful parse into a failure.
            logger.warning(
                f"PDF trust check errored on {path.name}; trusting the output",
                exc_info=True,
            )
            return []

    def _reroute_flagged(
        self, path: Path, errors: str, problems: List[str]
    ) -> Optional[Union[str, List[str]]]:
        """Re-parse a trust-flagged PDF with a docling-backed fallback.

        Returns the fallback's output, or None when there is no docling
        fallback, it fails, or it comes back near-empty — the caller then
        keeps the anydoc output.
        Only docling is worth the re-parse: it ships Adobe's predefined
        CMaps, which is exactly what the flagged font class needs; the
        legacy pypdf parser does not.
        """
        fallback = self.fallback_parser
        if not _is_docling_backed(fallback):
            return None
        logger.warning(
            f"anydoc output for {path.name} failed the PDF trust check "
            f"({'; '.join(problems)}); re-parsing with {type(fallback).__name__}"
        )
        try:
            result = delegate_parse(fallback, path, errors)
        except DocumentParseError:
            logger.warning(
                f"docling re-parse of trust-flagged {path.name} failed; "
                "keeping the anydoc output",
                exc_info=True,
            )
            return None
        if _result_chars(result) < _MIN_SCAN_FALLBACK_CHARS:
            # A docling pipeline dropout ('' / '<!-- image -->') returns
            # without raising; adopting it would swap anydoc's real text for
            # an empty document.
            logger.warning(
                f"docling re-parse of trust-flagged {path.name} returned almost "
                "no text; keeping the anydoc output"
            )
            return None
        self.last_engine = getattr(fallback, "last_engine", None) or type(fallback).__name__
        self._record_fallback_metadata(path, fallback)
        return result

    def _ocr_scanned_pages(self, path: Path, content: str) -> str:
        """Append OCR text for the pages of ``path`` that have no text layer.

        Runs only when the fallback parser both has OCR on and exposes
        ``ocr_pages`` (the native OCR PDF parser, or the docling PDF parser).
        With OCR off the fallback is the plain pypdf parser and mixed
        documents keep today's behaviour: text pages only. Pages are OCR'd
        one at a time so a failure on one page costs that page, not the OCR
        of every other; the anydoc text is always kept — a partial document
        beats a rejected upload, and the loud-failure path stays reserved
        for fully scanned files. anydoc's PDF markdown carries no page
        separators, so the OCR'd pages are appended after the text pages
        rather than spliced into position. The pages left out are counted in
        the file's ``ocr_pages_failed`` metadata, so nothing stores the
        partial text as if it were whole. A rate limit is the exception: it
        raises (``OcrRateLimitedError``), so the reader parses the file again
        later, and the pages already recognised are not sent twice.

        Pages left out because OCR was refused for the run (its payer is out
        of allowance, or it has none) are not failures: they are counted in
        ``ocr_pages_refused``, with the reason in ``ocr_refused``, and the
        text pages are kept as always.
        """
        fallback = self.fallback_parser
        if not (getattr(fallback, "ocr_enabled", False) and hasattr(fallback, "ocr_pages")):
            return content
        from docsgpt.parser.file.ocr_parser import OcrRateLimitedError, scanned_page_indices

        indices = scanned_page_indices(path)
        if not indices:
            return content
        logger.info(
            "%s has %d page(s) without a text layer among its text pages; OCR-ing them with %s",
            path.name,
            len(indices),
            type(fallback).__name__,
        )
        try:
            if not fallback.parser_config_set:
                fallback.init_parser()
        except Exception:  # noqa: BLE001 - keep the text pages rather than fail the file
            logger.warning(
                "OCR of the scanned pages of %s failed; indexing the text pages only",
                path.name,
                exc_info=True,
            )
            self._last_ocr_failed = (path, len(indices))
            return content
        extra: List[str] = []
        failed = 0
        if getattr(fallback, "batch_ocr_pages", False) is True:
            # The native parser takes every page at once, so an API engine can
            # keep several in flight, and still skips a page that fails.
            try:
                texts = fallback.ocr_pages(path, indices, skip_failed=True)
            except OcrRateLimitedError:
                raise
            except Exception:  # noqa: BLE001 - keep the text pages rather than fail the file
                logger.warning(
                    "OCR of the scanned pages of %s failed; indexing the text pages only",
                    path.name,
                    exc_info=True,
                )
                texts = {}
            failed = sum(1 for index in indices if index not in texts)
            refused = getattr(fallback, "last_ocr_refused", None)
            if refused and texts is not None and failed:
                reason, count = refused
                count = min(int(count), failed)
                failed -= count
                self._last_ocr_refused = (path, str(reason), count)
            extra = [texts[index] for index in indices if (texts.get(index) or "").strip()]
            usage = getattr(fallback, "last_ocr_usage", None) or {}
            if usage:
                self._last_ocr_metadata = (path, dict(usage))
        else:
            for index in indices:
                try:
                    text = fallback.ocr_pages(path, [index]).get(index, "")
                except OcrRateLimitedError:
                    raise
                except Exception:  # noqa: BLE001 - one page's failure must not drop the others
                    failed += 1
                    logger.warning(
                        "OCR of page %d of %s failed; skipping that page",
                        index + 1,
                        path.name,
                        exc_info=True,
                    )
                    continue
                if text and text.strip():
                    extra.append(text)
        if failed:
            self._last_ocr_failed = (path, failed)
        if not extra:
            return content
        self._last_ocr_pages = (path, len(extra))
        return content.rstrip() + "\n\n" + "\n\n".join(extra) + "\n"

    def get_file_metadata(self, file: Path) -> Dict:
        """The engine, page count, trust-check findings and OCR'd page counts for the file just parsed.

        A file handed to the fallback parser keeps what that parser reported
        (its page count and page layout, say) under the engine that read it.
        """
        metadata: Dict = {}
        fallback = self._last_fallback_metadata
        if fallback is not None and fallback[0] == Path(file):
            metadata.update(fallback[1])
        parsed = self._last_parsed
        if parsed is not None and parsed[0] == Path(file) and parsed[1]:
            metadata["parse_engine"] = parsed[1]
            if Path(file).suffix.lower() == ".pdf" and "pdf_pages" not in metadata:
                from docsgpt.parser.file.pdfium_parser import pdf_page_count

                pages = pdf_page_count(Path(file))
                if pages:
                    metadata["pdf_pages"] = pages
        last = self._last_warnings
        if last is not None and last[0] == Path(file):
            metadata["parse_warnings"] = list(last[1])
        ocr_metadata = self._last_ocr_metadata
        if ocr_metadata is not None and ocr_metadata[0] == Path(file):
            metadata.update(ocr_metadata[1])
        ocr = self._last_ocr_pages
        if ocr is not None and ocr[0] == Path(file):
            metadata["ocr_pages"] = ocr[1]
        failed = self._last_ocr_failed
        if failed is not None and failed[0] == Path(file):
            metadata["ocr_pages_failed"] = failed[1]
        refused = self._last_ocr_refused
        if refused is not None and refused[0] == Path(file) and refused[2]:
            metadata["ocr_refused"] = refused[1]
            metadata["ocr_pages_refused"] = refused[2]
        return metadata

    def _delegate(
        self, path: Path, errors: str, reason: str, ocr_needed: bool = False
    ) -> Union[str, List[str]]:
        """Hand ``path`` to the fallback parser, or fail loudly without one.

        ``ocr_needed`` marks anydoc's scanned-PDF refusal ("OCR is required").
        The fallback still runs first — docling extracts text layers anydoc
        refuses (seen on degenerate CJK text layers) even with OCR off — but
        when it comes back near-empty the parse fails loudly, telling the
        user how to get OCR, instead of silently storing an empty document
        for a scan.
        """
        fallback = self.fallback_parser
        if fallback is None:
            self.last_engine = None
            raise DocumentParseError(f"Failed to parse {path.name}: {reason}")
        logger.warning(
            f"anydoc could not convert {path.name} ({reason}); "
            f"falling back to {type(fallback).__name__}"
        )
        result = delegate_parse(fallback, path, errors)
        self.last_engine = getattr(fallback, "last_engine", None) or type(fallback).__name__
        self._record_fallback_metadata(path, fallback)
        partial_ocr = self._last_fallback_metadata and self._last_fallback_metadata[1].get("ocr_language_warning")
        if ocr_needed and _result_chars(result) < _MIN_SCAN_FALLBACK_CHARS and not partial_ocr:
            self.last_engine = None
            if getattr(fallback, "ocr_enabled", False):
                hint = " even with OCR enabled."
            else:
                hint = (
                    ". Enable OCR to ingest scans: set OCR_ENABLED=true (and "
                    "OCR_ATTACHMENTS_ENABLED for attachments). OCR runs on the "
                    "tesseract binary or a DeepSeek-OCR endpoint (OCR_ENGINE), or "
                    "through the optional docling extra when installed."
                )
            raise NoTextLayerError(
                f"{path.name} appears to be a scanned PDF (no text layer), and "
                f"{type(fallback).__name__} extracted almost nothing{hint}"
            )
        return result

    def _record_fallback_metadata(self, path: Path, fallback: BaseParser) -> None:
        """Keep what the fallback parser reported for ``path``: OCR pages and API usage, page count, layout.

        The engine it names wins over ``last_engine``: a fallback that handed
        the file on again (docling's spreadsheet gate to pandas) names the
        parser that read it there.
        """
        try:
            fallback_metadata = dict(fallback.get_file_metadata(path) or {})
        except Exception:  # noqa: BLE001 - metadata must never fail a parse
            return
        reported = fallback_metadata.pop("parse_engine", None)
        if isinstance(reported, str) and reported.strip():
            self.last_engine = reported.strip()
        self._last_fallback_metadata = (path, fallback_metadata)

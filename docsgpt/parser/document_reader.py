"""In-process document parsing for the ``read_document`` tool, run on the Celery parsing worker.

``parse_document_bytes`` turns untrusted document bytes into a bounded, shaped
result (markdown/text/structured/chunks) using the BACKEND parsers (the engine
selected by ``DOC_PARSER_ENGINE``; ``structured`` output always needs Docling).
It applies the same untrusted-content safeguards as uploads — an extension
whitelist, a byte cap, ``safe_filename`` staging into a temp file, and temp
cleanup — so a hostile filename or document is treated as inert data.
"""

from __future__ import annotations

import io
import logging
import os
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Union

from docsgpt.core.settings import settings
from docsgpt.parser.file.base_parser import OcrRefusedError, file_text_encoding
from docsgpt.parser.file.bulk import get_default_file_extractor
from docsgpt.parser.file.constants import SUPPORTED_SOURCE_EXTENSIONS
from docsgpt.parser.file.ocr_parser import IMAGE_SUFFIXES, OcrLanguageError
from docsgpt.parser.file.tesseract import warning_text
from docsgpt.utils import safe_filename

logger = logging.getLogger(__name__)

# Default cap for the LLM-facing VIEW of the text (applied in ``bound_parse_payload``,
# NOT during parsing) so a huge document can't flood context; the full result is still
# persisted as a ``data`` artifact. When the text exceeds the cap a head+tail window keeps
# both the document's beginning AND end (e.g. totals/signatures) within the byte budget.
_TEXT_MAX_BYTES = 8000
_MAX_TABLES_RETURNED = 20
_MAX_TABLE_ROWS = 50
_MAX_CELL_CHARS = 200
# Caps applied to the bounded view that rides back through the Redis result
# backend (the full result still lives in the persisted artifact).
_MAX_CHUNKS_RETURNED = 50
_MAX_PAGE_SELECTIONS = 10_000
_MAX_PAGE_SELECTOR_TOKENS = 20_000

_VALID_OUTPUTS = ("markdown", "text", "structured", "chunks")
_VALID_OCR = ("auto", "on", "off")
_VALID_ENGINES = ("auto", "docling", "anydoc", "fast")


def truncate_text_head_tail(text: str, max_bytes: Optional[int] = None) -> str:
    """Bound text to a head+tail byte window so a large file can't flood context."""
    cap = int(max_bytes or _TEXT_MAX_BYTES)
    if cap <= 0:
        return text
    encoded = text.encode("utf-8")
    if len(encoded) <= cap:
        return text
    head = cap // 2
    tail = cap - head
    dropped = len(encoded) - head - tail
    head_text = encoded[:head].decode("utf-8", errors="ignore")
    tail_text = encoded[-tail:].decode("utf-8", errors="ignore")
    return f"{head_text}\n\n...[truncated {dropped} bytes]...\n\n{tail_text}"


def bound_parse_payload(payload: Dict[str, Any], max_chars: Optional[int] = None) -> Dict[str, Any]:
    """Bound every shape of a parse payload so the Redis-backed result stays small.

    This is where ALL view-bounding happens: parsing now returns the FULL content and the
    persisted ``data`` artifact keeps it, while the view ridden back through the Redis result
    backend is bounded here. ``content`` is capped to ``max_chars`` when given, else re-windowed
    to a head+tail byte window; ``chunks`` is capped in count and per-chunk length. ``structured``
    is left as-is: it rides back so json_schema validation in the tool can run against it, and it
    is already bounded by the input byte cap plus the table caps (``_compact_table`` /
    ``summary``). ``payload['truncated']`` is set when the content view actually cut. The dict is
    mutated in place.
    """
    content = payload.get("content")
    if isinstance(content, str):
        if max_chars and int(max_chars) > 0:
            capped = content[: int(max_chars)]
        else:
            capped = truncate_text_head_tail(content)
        payload["content"] = capped
        payload["truncated"] = capped != content

    chunks = payload.get("chunks")
    if isinstance(chunks, list):
        bounded = [
            truncate_text_head_tail(chunk) if isinstance(chunk, str) else chunk
            for chunk in chunks[:_MAX_CHUNKS_RETURNED]
        ]
        if len(chunks) > _MAX_CHUNKS_RETURNED:
            payload["chunks_truncated"] = True
            payload["total_chunks"] = len(chunks)
        payload["chunks"] = bounded

    return payload


def _max_input_bytes() -> int:
    """Return the size cap for a parsed document (its own setting, else the sandbox cap)."""
    explicit = int(settings.DOCUMENT_PARSE_MAX_BYTES or 0)
    if explicit > 0:
        return explicit
    return int(settings.SANDBOX_MAX_INPUT_BYTES)


# Every zip-packaged format a parser map can route: OOXML and its macro/
# binary variants, OpenDocument, EPUB. Chat attachments have no extension
# whitelist, so the anydoc engine can receive any of these.
_ZIP_CONTAINER_EXTENSIONS = frozenset({
    ".docx", ".docm", ".xlsx", ".xlsm", ".xlsb", ".pptx", ".pptm", ".ppsx", ".ppsm",
    ".odt", ".ods", ".odp", ".epub",
})


def _zip_bomb_reason(source: Union[bytes, str, Path], suffix: str) -> Optional[str]:
    """Return an error string if a zip container declares an implausible expansion, else None.

    Reads only the central directory (declared sizes), never decompressing.

    Args:
        source: Document bytes, or a filesystem path to the document.
        suffix: Lowercased file extension; non-zip formats are not gated here.

    Returns:
        The rejection reason, or None when the archive is acceptable, is not a
        zip container, or is not a readable zip.
    """
    if suffix not in _ZIP_CONTAINER_EXTENSIONS:
        return None
    max_entries = int(settings.DOCUMENT_MAX_ARCHIVE_ENTRIES)
    cap = int(settings.DOCUMENT_MAX_DECOMPRESSED_BYTES)
    opened = io.BytesIO(source) if isinstance(source, bytes) else source
    try:
        with zipfile.ZipFile(opened) as zf:
            infos = zf.infolist()
            if len(infos) > max_entries:
                return f"document archive has too many entries ({len(infos)} > {max_entries})."
            total = 0
            for info in infos:
                total += info.file_size
                if total > cap:
                    return f"document decompresses to too much data: exceeds the {cap}-byte cap."
    except zipfile.BadZipFile:
        # Not a readable zip; the format-specific parser will surface a clean error.
        return None
    return None


def _reject_zip_bomb(data: bytes, suffix: str) -> Optional[str]:
    """Return an error string if a zip-based document declares an implausible expansion, else None."""
    return _zip_bomb_reason(data, suffix)


def reject_zip_bomb_path(path: Union[str, Path]) -> Optional[str]:
    """Path-taking sibling of ``_reject_zip_bomb`` for callers that have a file, not bytes.

    Args:
        path: Filesystem path of the document about to be parsed.

    Returns:
        The rejection reason, or None when the file is acceptable / not a zip container.
    """
    return _zip_bomb_reason(path, os.path.splitext(str(path))[1].lower())


def _resolve_ocr_enabled(ocr: str) -> bool:
    """Resolve the OCR flag from the ``ocr`` arg and the deployment setting."""
    if ocr == "on":
        return True
    if ocr == "off":
        return False
    return bool(settings.OCR_ENABLED)


def _effective_engine(engine: str) -> str:
    """Resolve ``auto`` to the server's ``DOC_PARSER_ENGINE``; other values pass through."""
    if engine != "auto":
        return engine
    configured = settings.DOC_PARSER_ENGINE or "anydoc"
    return str(configured).strip().lower()


def _pick_parser(suffix: str, *, ocr_enabled: bool, engine: str):
    """Select the parser for ``suffix`` honoring the requested engine; None when unsupported."""
    if engine == "fast":
        legacy = _legacy_parser_for(suffix)
        if legacy is not None:
            return legacy
        from docsgpt.parser.file.anydoc_parser import ANYDOC_GAINED_SUFFIXES

        if suffix in ANYDOC_GAINED_SUFFIXES:
            # anydoc-only office formats have no legacy parser. Falling through
            # would run the configured engine the caller explicitly opted out
            # of; images/audio/.txt still fall through (no legacy alternative).
            return None
    if engine in ("docling", "anydoc"):
        extractor = get_default_file_extractor(ocr_enabled=ocr_enabled, engine=engine)
    else:
        extractor = get_default_file_extractor(ocr_enabled=ocr_enabled)
    return extractor.get(suffix)


def _legacy_parser_for(suffix: str):
    """Return a non-Docling parser for ``suffix`` (the ``fast`` engine), or None."""
    from docsgpt.parser.file.docs_parser import DocxParser, PDFParser
    from docsgpt.parser.file.epub_parser import EpubParser
    from docsgpt.parser.file.html_parser import HTMLParser
    from docsgpt.parser.file.json_parser import JSONParser
    from docsgpt.parser.file.markdown_parser import MarkdownParser
    from docsgpt.parser.file.pptx_parser import PPTXParser
    from docsgpt.parser.file.rst_parser import RstParser
    from docsgpt.parser.file.tabular_parser import ExcelParser, PandasCSVParser

    legacy = {
        ".pdf": PDFParser,
        ".docx": DocxParser,
        ".pptx": PPTXParser,
        ".csv": PandasCSVParser,
        ".xlsx": ExcelParser,
        ".html": HTMLParser,
        ".xhtml": HTMLParser,
        ".epub": EpubParser,
        ".md": MarkdownParser,
        ".mdx": MarkdownParser,
        ".rst": RstParser,
        ".json": JSONParser,
    }
    cls = legacy.get(suffix)
    return cls() if cls is not None else None


def _parse_to_text(parser: Any, path: Path) -> str:
    """Run a parser and coerce its ``str | List[str]`` result to a single text blob."""
    if not parser.parser_config_set:
        parser.init_parser()
    parsed = parser.parse_file(path, errors="ignore")
    if isinstance(parsed, list):
        return "\n\n".join(str(part) for part in parsed)
    return str(parsed)


def _is_native_ocr_parser(parser: Any) -> bool:
    """True for the native OCR PDF parser (OCR_BACKEND=native): a docling table pass would OCR the scan again."""
    if parser is None:
        return False
    try:
        from docsgpt.parser.file.ocr_parser import NativeOcrPdfParser
    except Exception:
        return False
    return isinstance(parser, NativeOcrPdfParser)


def _is_docling_parser(parser: Any) -> bool:
    """True when ``parser`` is Docling-backed (collecting tables would otherwise re-convert)."""
    if parser is None:
        return False
    try:
        from docsgpt.parser.file.docling_parser import DoclingParser
    except Exception:
        return False
    return isinstance(parser, DoclingParser)


def _compact_table(table: Dict[str, Any]) -> Dict[str, Any]:
    """Bound a single table's rows and cell sizes so one giant table can't bloat context."""

    def _cell(value: Any) -> Any:
        if isinstance(value, str) and len(value) > _MAX_CELL_CHARS:
            return value[:_MAX_CELL_CHARS] + "...[truncated]"
        return value

    rows = table.get("rows")
    if not isinstance(rows, list):
        return table
    capped = [[_cell(c) for c in row] if isinstance(row, list) else _cell(row) for row in rows[:_MAX_TABLE_ROWS]]
    compact = dict(table)
    compact["rows"] = capped
    if len(rows) > _MAX_TABLE_ROWS:
        compact["rows_truncated"] = True
        compact["total_rows"] = len(rows)
    return compact


def _docling_structured(path: Path, *, ocr_enabled: bool, include_tables: bool, parser: Any = None) -> Dict[str, Any]:
    """Convert a document with Docling and return markdown + structured dict + bounded tables.

    Use the configured converter for tables and structure. Even when the
    caller has no parser, PDFs and images must respect OCR settings, pack
    checks and the explicit request to turn off OCR.
    """
    if parser is None:
        from docsgpt.parser.file.docling_parser import DoclingImageParser, DoclingPDFParser

        suffix = path.suffix.lower()
        if suffix == ".pdf":
            parser = DoclingPDFParser(ocr_enabled=ocr_enabled)
        elif suffix in IMAGE_SUFFIXES:
            parser = DoclingImageParser(ocr_enabled=ocr_enabled)
    if _is_docling_parser(parser):
        doc, markdown = parser.convert_document(path)
    else:
        from docling.document_converter import DocumentConverter

        from docsgpt.parser.file.docling_parser import _apply_inference_settings

        _apply_inference_settings()
        converter = DocumentConverter()
        doc = converter.convert(str(path)).document
        markdown = doc.export_to_markdown()
    structured = doc.export_to_dict()
    tables: List[Dict[str, Any]] = []
    if include_tables:
        for tbl in getattr(doc, "tables", []) or []:
            try:
                from docsgpt.parser.file.tabular_parser import cell_to_text

                # ``astype(str)`` leaks pandas-3 NaNs and mangles gapped int
                # columns ("1001.0") — same contract as the tabular parser.
                df = tbl.export_to_dataframe()
                tables.append({
                    "columns": [cell_to_text(c) for c in df.columns],
                    "rows": [[cell_to_text(v) for v in row] for row in df.values.tolist()],
                })
            except Exception:
                try:
                    tables.append({"markdown": tbl.export_to_markdown()})
                except Exception:
                    continue
            if len(tables) >= _MAX_TABLES_RETURNED:
                break
    page_count = len(getattr(doc, "pages", {}) or {})
    return {
        "markdown": markdown,
        "structured": structured,
        "tables": tables,
        "page_count": page_count,
        **_ocr_skipped_note(parser, path),
    }


def _structure_summary(structured: Any) -> Dict[str, int]:
    """Summarize the Docling structured dict by top-level element counts (keeps context compact)."""
    if not isinstance(structured, dict):
        return {}
    counts: Dict[str, int] = {}
    for key in ("texts", "tables", "pictures", "groups", "pages"):
        value = structured.get(key)
        if isinstance(value, (list, dict)):
            counts[key] = len(value)
    return counts


def _apply_pages(text: str, pages: Any) -> str:
    """Best-effort page-range slice on a page-delimited markdown blob (``\\f`` separated)."""
    if not pages or "\f" not in text:
        return text
    total = text.count("\f") + 1
    selected = _selected_page_indices(pages, total)
    if not selected:
        return text

    # Splitting a hostile form-feed blob could allocate millions of strings.
    # Walk boundaries and retain only the bounded set of requested pages.
    wanted = set(selected)
    found: Dict[int, tuple[int, int]] = {}
    page_index = 0
    start = 0
    while wanted:
        end = text.find("\f", start)
        if end < 0:
            end = len(text)
        if page_index in wanted:
            found[page_index] = (start, end)
            wanted.remove(page_index)
        if end == len(text):
            break
        page_index += 1
        start = end + 1

    # Preserve requested order and ordinary duplicates, but never let repeated
    # selectors amplify the output beyond the source text's resident size.
    output = io.StringIO()
    output_chars = 0
    wrote_page = False
    for index in selected:
        span = found.get(index)
        if span is None:
            continue
        page_start, page_end = span
        added = (page_end - page_start) + (1 if wrote_page else 0)
        if output_chars + added > len(text):
            break
        if wrote_page:
            output.write("\f")
        output.write(text[page_start:page_end])
        output_chars += added
        wrote_page = True
    return output.getvalue() if wrote_page else text


def _iter_page_tokens(pages: Any) -> Iterator[Any]:
    """Yield bounded selector tokens without materializing a comma-split list."""
    if isinstance(pages, list):
        for position, token in enumerate(pages):
            if position >= _MAX_PAGE_SELECTOR_TOKENS:
                break
            yield token
        return

    raw = str(pages)
    start = 0
    emitted = 0
    while emitted < _MAX_PAGE_SELECTOR_TOKENS:
        end = raw.find(",", start)
        if end < 0:
            yield raw[start:]
            return
        yield raw[start:end]
        emitted += 1
        start = end + 1


def _selected_page_indices(pages: Any, total: int) -> List[int]:
    """Parse ``pages`` into a bounded list of valid 0-based page occurrences."""
    if total <= 0:
        return []

    indices: List[int] = []
    for token in _iter_page_tokens(pages):
        if len(indices) >= _MAX_PAGE_SELECTIONS:
            break
        token = str(token).strip()
        if "-" in token:
            try:
                lo, hi = (int(p) for p in token.split("-", 1))
            except ValueError:
                continue
            start = max(lo - 1, 0)
            stop = min(hi, total, start + (_MAX_PAGE_SELECTIONS - len(indices)))
            indices.extend(range(start, stop))
        else:
            try:
                index = int(token) - 1
            except ValueError:
                continue
            if 0 <= index < total:
                indices.append(index)
    return indices


def _to_chunks(text: str, max_chars: Optional[int]) -> List[str]:
    """Chunk parsed text via the ingestion chunker; bounded and JSON-safe for the result."""
    from docsgpt.parser.chunking_creator import ChunkerCreator
    from docsgpt.parser.schema.base import Document

    chunker = ChunkerCreator.create_chunker("classic_chunk")
    chunks = chunker.chunk([Document(text=text)])
    cap = int(max_chars or 0)
    out: List[str] = []
    for chunk in chunks:
        body = getattr(chunk, "text", str(chunk))
        out.append(body[:cap] if cap > 0 else body)
        if len(out) >= 200:
            break
    return out


def parse_document_bytes(
    data: bytes,
    filename: str,
    *,
    output: str = "markdown",
    ocr: str = "auto",
    pages: Any = None,
    engine: str = "auto",
    max_chars: Optional[int] = None,
    include_tables: bool = True,
) -> Dict[str, Any]:
    """Parse untrusted document bytes into a bounded shaped result; whitelist + size + cleanup guarded."""
    if output not in _VALID_OUTPUTS:
        return {"error": f"unsupported output '{output}'; expected one of {_VALID_OUTPUTS}."}
    if ocr not in _VALID_OCR:
        return {"error": f"unsupported ocr '{ocr}'; expected one of {_VALID_OCR}."}
    if engine not in _VALID_ENGINES:
        return {"error": f"unsupported engine '{engine}'; expected one of {_VALID_ENGINES}."}

    safe_name = safe_filename(filename) or "document"
    suffix = os.path.splitext(safe_name)[1].lower()
    if suffix not in SUPPORTED_SOURCE_EXTENSIONS:
        return {"error": f"unsupported file type '{suffix or filename}'."}

    cap = _max_input_bytes()
    if len(data) > cap:
        return {"error": f"input document is too large: {len(data)} bytes exceeds the {cap}-byte cap."}

    bomb = _reject_zip_bomb(data, suffix)
    if bomb is not None:
        return {"error": bomb}

    ocr_enabled = _resolve_ocr_enabled(ocr)
    tmp_dir = tempfile.mkdtemp(prefix="docparse-")
    tmp_path = Path(tmp_dir) / safe_name
    try:
        tmp_path.write_bytes(data)
        return _shape(tmp_path, suffix, output, ocr_enabled, engine, pages, max_chars, include_tables)
    except OcrLanguageError as exc:
        return {"error": str(exc), "code": "ocr_language_packs"}
    except OcrRefusedError as exc:
        # Not a broken document: OCR may not run for this chat or run, and
        # the document has no text without it. Say so in the caller's words.
        return {
            "error": f"{exc} This document has no text that can be read without OCR.",
            "code": f"ocr_{exc.reason}",
        }
    except Exception as exc:
        logger.exception("parse_document_bytes: parsing failed")
        return {"error": f"parsing failed: {type(exc).__name__}: {exc}"}
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
            os.rmdir(tmp_dir)
        except OSError:
            logger.warning("parse_document_bytes: temp cleanup failed for %s", tmp_dir, exc_info=True)


def _shape(
    path: Path,
    suffix: str,
    output: str,
    ocr_enabled: bool,
    engine: str,
    pages: Any,
    max_chars: Optional[int],
    include_tables: bool,
) -> Dict[str, Any]:
    """Run the selected parser/engine and shape the result per ``output``; bounded throughout.

    ``output='structured'`` always uses Docling regardless of ``engine`` — the ``fast``
    engine is markdown/text only and cannot produce the structured dict.
    """
    if output == "structured":
        try:
            extracted = _docling_structured(path, ocr_enabled=ocr_enabled, include_tables=include_tables)
        except OcrLanguageError:
            raise
        except Exception as exc:
            return {"error": f"structured parsing requires Docling: {type(exc).__name__}: {exc}"}
        bounded, truncated = _bounded(extracted["markdown"])
        return {
            "output": "structured",
            "content": bounded,
            "truncated": truncated,
            "tables": [_compact_table(t) for t in extracted["tables"]],
            "structured": extracted["structured"],
            "summary": _structure_summary(extracted["structured"]),
            "page_count": extracted["page_count"],
            **{key: extracted[key] for key in ("ocr_skipped", "note") if key in extracted},
        }

    parser = _pick_parser(suffix, ocr_enabled=ocr_enabled, engine=engine)
    # Under OCR_BACKEND=native with the docling engine the PDF parser is the
    # native OCR parser wrapping a DoclingParser as its text_parser. A PDF
    # with a text layer on every page is handed to that parser untouched, so
    # when tables are wanted run it directly: the single docling conversion
    # below then yields both the markdown and the tables. Scans and mixed
    # documents keep the native parser (and the exclusion just below).
    if include_tables and output != "chunks" and _is_native_ocr_parser(parser):
        delegate = parser.text_layer_delegate(path)
        if _is_docling_parser(delegate):
            parser = delegate
    # Tables come from a Docling conversion, so they are only collected when
    # a Docling parser is actually in play: under anydoc/fast a table pass
    # would be a second, full docling conversion that costs more than the
    # whole read, and under OCR_BACKEND=native the PDF parser is the native
    # OCR parser (docling only as its text_parser), where a vanilla
    # DocumentConverter pass would OCR the scan a second time with docling's
    # default engine, ignoring OCR_ENGINE.
    wants_tables = (
        include_tables
        and output != "chunks"
        and _effective_engine(engine) == "docling"
        and not _is_native_ocr_parser(parser)
    )

    # A Docling-backed parser already converts the whole document to produce its text.
    # When tables are also requested, reuse that single conversion for both the markdown
    # content and the tables instead of converting a second time just to collect tables
    # (Docling/torch conversion dominates the cost, so a re-convert ~doubles latency).
    if wants_tables and _is_docling_parser(parser):
        try:
            extracted = _docling_structured(path, ocr_enabled=ocr_enabled, include_tables=True, parser=parser)
            text = extracted["markdown"]
            tables: List[Dict[str, Any]] = [_compact_table(t) for t in extracted["tables"]]
        except OcrLanguageError:
            raise
        except Exception:
            text, tables = _parse_to_text(parser, path), []
        text = _apply_pages(text, pages)
        bounded, truncated = _bounded(text)
        payload: Dict[str, Any] = {"output": output, "content": bounded, "truncated": truncated}
        payload.update(_ocr_skipped_note(parser, path))
        if tables:
            payload["tables"] = tables
        return payload

    if parser is None:
        # A whitelisted extension with no dedicated parser (e.g. .txt) reads as plain
        # text, matching SimpleDirectoryReader's standard-read fallback. Binary
        # office formats that only anydoc reads must not: without anydoc they
        # would come back as OLE/zip bytes decoded as text.
        from docsgpt.parser.file.anydoc_parser import ANYDOC_GAINED_SUFFIXES

        if suffix in ANYDOC_GAINED_SUFFIXES:
            if engine == "fast":
                return {
                    "error": f"The fast engine has no parser for {suffix} files; "
                    "use engine='anydoc' or 'auto'."
                }
            return {
                "error": f"No parser is available for {suffix} files: firecrawl-anydoc "
                "is not installed (pip install firecrawl-anydoc)"
            }
        text = path.read_text(encoding=file_text_encoding(path), errors="ignore")
    else:
        text = _parse_to_text(parser, path)
    text = _apply_pages(text, pages)
    ocr_note = _ocr_skipped_note(parser, path)

    if output == "chunks":
        return {"output": "chunks", "chunks": _to_chunks(text, max_chars), "truncated": False, **ocr_note}

    tables: List[Dict[str, Any]] = []
    if wants_tables:
        try:
            tables = [
                _compact_table(t)
                for t in _docling_structured(path, ocr_enabled=ocr_enabled, include_tables=True)["tables"]
            ]
        except Exception:
            tables = []
    bounded, truncated = _bounded(text)
    payload: Dict[str, Any] = {"output": output, "content": bounded, "truncated": truncated, **ocr_note}
    if tables:
        payload["tables"] = tables
    return payload


def _ocr_skipped_note(parser: Any, path: Path) -> Dict[str, Any]:
    """What a result says when the document was read without the OCR some of its pages need.

    OCR is refused for a chat or run whose payer is out of allowance, or that
    nobody pays for; the pages with a text layer are still read. Whoever gets
    the result (a model) must know the text is not the whole document.

    Args:
        parser: The parser that read the file; None for a plain-text read.
        path: The file.

    Returns:
        ``{"ocr_skipped": {reason, pages}, "note": ...}``, or ``{}`` when OCR ran or was not needed.
    """
    if parser is None:
        return {}
    try:
        metadata = parser.get_file_metadata(path) or {}
    except Exception:  # noqa: BLE001 - metadata never fails a read
        return {}
    if warning := metadata.get("ocr_language_warning"):
        return {
            "ocr_skipped": {"reason": "language_packs", **warning},
            "note": f"OCR for {path.name} is incomplete. {warning_text(warning)}",
        }
    reason, pages = metadata.get("ocr_refused"), metadata.get("ocr_pages_refused")
    if not reason or not pages:
        return {}
    why = "nobody can be billed for it" if reason == "no_payer" else "the usage quota is reached"
    return {
        "ocr_skipped": {"reason": str(reason), "pages": int(pages)},
        "note": (
            f"OCR was not run on {int(pages)} scanned page(s) of this document ({why}), so their text is "
            "missing below. Only the pages with a text layer were read."
        ),
    }


def _bounded(text: str) -> tuple[str, bool]:
    """Return the FULL extracted text (never truncated here); the view is bounded in ``bound_parse_payload``.

    Parsing keeps the complete text so the persisted ``data`` artifact is the full parse;
    ``max_chars`` and the default head+tail window now bound only the LLM-facing view.
    """
    return text, False

"""The parse record: what read a file, how, and the file-level numbers of that read (decisions G1, D20).

One record per file, built by ``SimpleDirectoryReader`` and kept on the
document's catalog row (``source_documents.parse``). Shape (keys absent when
unknown)::

    {
      "engine": "anydoc",              # what produced the text (anydoc, docling, pypdfium2,
                                       # tesseract, deepseek, pypdf, faster_whisper, markdown, text, ...)
      "engine_version": "0.2.4",       # the engine's package version, when it is a package (for a
                                       # cached parse, the version that produced it, absent if unknown)
      "settings": "<sha256>",          # parse_cache.parser_key: parser chain + parse settings
      "parsed_at": "2026-12-06T10:00:00+00:00",
      "duration_ms": 120,              # a parse run now, not one reused from the parse cache
      "cached": true,                  # reused from the parse cache
      "pages": 3,                      # the file's page count, where the engine knows it
      "warnings": ["..."],             # the PDF trust check's findings, when the text was kept anyway
      "partial": true,                 # OCR failed, was refused, or used only some languages
      "ocr": {"pages": 2, "requests": 2, "prompt_tokens": 900, "completion_tokens": 400,
              "pages_failed": 1, "pages_refused": 0, "refused": "budget",
              "language_warning": {"unavailable": ["deu"], "unverified": ["fra"]}},
      "transcript": {"language": "en", "duration_s": 61.2, "provider": "openai"},
      "properties": {"author": "...", "created": "...", "modified": "..."},   # in memory only
    }

``properties`` (EPUB and Office document properties) feed the row's
``author`` / ``origin_created_at`` / ``origin_modified_at`` columns and are
not kept in the stored record. Chunks carry none of this: the numbers are the
file's, and summed over chunks they would count each file many times.
"""

from __future__ import annotations

import datetime
import functools
import logging
from importlib import metadata as package_metadata
from typing import Any, Dict, List, Mapping, Optional

logger = logging.getLogger(__name__)

#: The engine behind a parser that does not name one in its metadata.
_PARSER_ENGINES = {
    "AnydocParser": "anydoc",
    "PdfiumTextParser": "pypdfium2",
    "PDFParser": "pypdf",
    "DocxParser": "docx2txt",
    "MarkdownParser": "markdown",
    "RstParser": "rst",
    "HTMLParser": "html",
    "HTMLMarkdownParser": "html-markdown",
    "EpubParser": "fast-ebook",
    "PandasCSVParser": "pandas",
    "CSVParser": "csv",
    "ExcelParser": "pandas",
    "JSONParser": "json",
    "PPTXParser": "python-pptx",
    "ImageParser": "image",
    "AudioParser": "stt",
}

#: Engines whose output is Markdown, so headings in it are the document's own.
MARKDOWN_ENGINES = frozenset({"anydoc", "docling", "html-markdown", "fast-ebook"})

#: The package an engine is, for its version.
_DISTRIBUTIONS = {
    "anydoc": "firecrawl-anydoc",
    "docling": "docling",
    "pypdfium2": "pypdfium2",
    "pypdf": "pypdf",
    "docx2txt": "docx2txt",
    "pandas": "pandas",
    "fast-ebook": "fast-ebook",
    "python-pptx": "python-pptx",
    "html-markdown": "markdownify",
    "faster_whisper": "faster-whisper",
}

#: The parser metadata key a parse cache entry keeps the version of the engine that produced it under.
ENGINE_VERSION_KEY = "parse_engine_version"

#: The record keys a parse's metadata maps to directly.
_SCALARS = {"pdf_pages": "pages", "page_count": "pages"}


def engine_name(parser: Any, parser_metadata: Optional[Mapping[str, Any]] = None) -> str:
    """The engine that produced a file's text.

    The parser's metadata names it when the parser can hand a file on
    (``parse_engine``: anydoc to its fallback, pypdfium2 to OCR); a parser
    class name there, or the parser's own class, maps through a table.

    Args:
        parser: The parser that read the file; None for a plain text read.
        parser_metadata: What the parser reported for the file.

    Returns:
        A short engine name.
    """
    named = (parser_metadata or {}).get("parse_engine")
    if isinstance(named, str) and named.strip():
        named = named.strip()
        if named.startswith("Docling"):
            return "docling"
        return _PARSER_ENGINES.get(named, named.lower())
    if parser is None:
        return "text"
    name = type(parser).__name__
    if name.startswith("Docling"):
        return "docling"
    return _PARSER_ENGINES.get(name, name)


@functools.lru_cache(maxsize=64)
def engine_version(engine: str) -> Optional[str]:
    """The installed version of an engine's package, or None (not a package, or not installed)."""
    distribution = _DISTRIBUTIONS.get(engine)
    if not distribution:
        return None
    try:
        return package_metadata.version(distribution)
    except package_metadata.PackageNotFoundError:
        return None


def _as_count(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def incomplete_ocr(metadata: Mapping[str, Any]) -> bool:
    """Whether a parser left out pages or languages, even if it returned some text."""
    return bool(
        metadata.get("ocr_language_warning") or metadata.get("ocr_pages_failed")
        or metadata.get("ocr_pages_refused") or metadata.get("ocr_refused")
    )


def build_parse_record(
    parser: Any,
    parser_metadata: Optional[Mapping[str, Any]],
    *,
    settings: Optional[str] = None,
    parsed_at: Optional[datetime.datetime] = None,
    duration_ms: Optional[int] = None,
    cached: bool = False,
    properties: Optional[Mapping[str, Any]] = None,
    cached_engine_version: Optional[str] = None,
) -> Dict[str, Any]:
    """The parse record of one file.

    Args:
        parser: The parser that read it (None for a plain text read).
        parser_metadata: What the parser reported (``get_file_metadata``, or
            the parse cache's copy of it).
        settings: The parse settings fingerprint (``parse_cache.parser_key``).
        parsed_at: When it was parsed (now, for a parse reused from the cache).
        duration_ms: How long the parse took, for a parse run now.
        cached: Whether the parse was reused from the parse cache.
        properties: The document's own properties (author, created, modified).
        cached_engine_version: For a parse reused from the cache, the engine
            version it was stored with (``ENGINE_VERSION_KEY``); without one
            the record names no version, since the installed one may not be
            the one that produced the text.

    Returns:
        The record (see the module docstring).
    """
    meta = dict(parser_metadata or {})
    engine = engine_name(parser, meta)
    record: Dict[str, Any] = {"engine": engine}
    version = cached_engine_version if cached else engine_version(engine)
    if version:
        record["engine_version"] = version
    if settings:
        record["settings"] = settings
    record["parsed_at"] = (parsed_at or datetime.datetime.now(datetime.timezone.utc)).isoformat()
    if duration_ms is not None and not cached:
        record["duration_ms"] = int(duration_ms)
    if cached:
        record["cached"] = True
    for key, name in _SCALARS.items():
        value = meta.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0 and name not in record:
            record[name] = value
    warnings = meta.get("parse_warnings")
    if isinstance(warnings, (list, tuple)) and warnings:
        record["warnings"] = [str(warning) for warning in warnings]
    ocr = {key[len("ocr_"):]: _as_count(value) for key, value in meta.items() if key.startswith("ocr_")}
    if "billed_pages" in meta:
        ocr["billed_pages"] = _as_count(meta["billed_pages"])
    if ocr:
        record["ocr"] = ocr
    transcript = {
        key[len("transcript_"):]: value
        for key, value in meta.items()
        if key.startswith("transcript_") and key != "transcript_segments" and value not in (None, "", [], {})
    }
    if transcript:
        record["transcript"] = transcript
    if incomplete_ocr(meta):
        record["partial"] = True
    if properties:
        record["properties"] = dict(properties)
    return record


def with_engine_version(parser: Any, parser_metadata: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """A parse's metadata as the parse cache keeps it: with the version of the engine that produced it.

    Args:
        parser: The parser that read the file.
        parser_metadata: What it reported.

    Returns:
        A copy of the metadata, with ``ENGINE_VERSION_KEY`` when the engine is a package.
    """
    meta = dict(parser_metadata or {})
    version = engine_version(engine_name(parser, meta))
    if version:
        meta[ENGINE_VERSION_KEY] = version
    return meta


def stored_parse(record: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """The record as a catalog row keeps it: without the properties its own columns hold."""
    if not isinstance(record, Mapping):
        return None
    return {key: value for key, value in record.items() if key != "properties"}


def record_properties(record: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """The document properties a record carries (``author``, ``created``, ``modified``), or ``{}``."""
    properties = record.get("properties") if isinstance(record, Mapping) else None
    return dict(properties) if isinstance(properties, Mapping) else {}


def describe_warnings(warnings: Any) -> List[Dict[str, Any]]:
    """A parse record's warnings as a reader gets them: each one's stable code beside its stored text.

    The warnings are stored as English text (``warnings`` above). The PDF
    trust check's carry a code (``pdf_trust.warning_code``), and the number
    in the text as ``count``, so the UI words them in the reader's language;
    any other text has no code and is shown as written.

    Args:
        warnings: The record's ``warnings``.

    Returns:
        ``[{"code", "message"}, ...]`` (``count`` too when the text has one);
        empty when ``warnings`` is no list, and without entries that aren't text.
    """
    from docsgpt.parser.file.pdf_trust import warning_code

    if not isinstance(warnings, (list, tuple)):
        return []
    described: List[Dict[str, Any]] = []
    for warning in warnings:
        if not isinstance(warning, str) or not warning.strip():
            continue
        found = warning_code(warning)
        entry: Dict[str, Any] = {"code": found[0] if found else None, "message": warning}
        if found and found[1] is not None:
            entry["count"] = found[1]
        described.append(entry)
    return described

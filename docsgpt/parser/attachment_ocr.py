"""Shared OCR compatibility checks for chat uploads and inline /v1 attachments."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from docsgpt.core.settings import settings
from docsgpt.parser.file.constants import is_attachment_archive
from docsgpt.parser.parse_record import incomplete_ocr


def attachment_ocr_key(filename: str, parser: Any = None) -> str | None:
    """Fingerprint the OCR parser that would read a chat attachment, without running it.

    Args:
        filename: The original name, including its suffix.
        parser: The worker's actual parser, including any language overrides.
            The API builds the lightweight parser map only for an OCR candidate.

    Returns:
        The parse cache key, or None for uploads unaffected by OCR. An archive
        may contain both images and PDFs, so it depends on both parsers.
    """
    if not settings.OCR_ATTACHMENTS_ENABLED:
        return None

    from docsgpt.parser.file.ocr_parser import IMAGE_SUFFIXES
    from docsgpt.parser.parse_cache import parser_key

    suffix = Path(filename).suffix.lower()
    archive = is_attachment_archive(filename)
    if not archive and suffix != ".pdf" and suffix not in IMAGE_SUFFIXES:
        return None
    if parser is None or archive:
        from docsgpt.parser.file.bulk import get_default_file_extractor

        parsers = get_default_file_extractor(
            ocr_enabled=True, pdf_text_fast_path=settings.ATTACHMENT_PDF_TEXT_FAST_PATH
        )
        if archive:
            return f"{parser_key(parsers.get('.pdf'))}:{parser_key(parsers.get('.png'))}"
        parser = parsers.get(suffix)
    return parser_key(parser)


def can_reuse_ocr(row: dict[str, Any], key: str | None) -> bool:
    """Reject incomplete reads, changed OCR choices and pre-verification OCR candidates.

    A later upload of the same bytes can succeed after a repair without a
    settings change. Rows from before verification have no reliable indication
    that all requested packs were available.
    """
    metadata = row.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    extraction = metadata.get("extraction")
    extraction = extraction if isinstance(extraction, dict) else {}
    if incomplete_ocr(metadata) or extraction.get("partial") or extraction.get("status") == "partial":
        return False
    if extraction.get("ocr_key") != key:
        return False
    return key is None or extraction.get("status") == "ok"

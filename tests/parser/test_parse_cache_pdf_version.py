"""A PDF parse stored before the PDF parsers reported their engine and pages misses the parse cache once."""

from contextlib import ExitStack
from unittest.mock import patch

import pytest

from docsgpt.parser.file.anydoc_parser import AnydocParser
from docsgpt.parser.file.docs_parser import DocxParser, PDFParser
from docsgpt.parser.file.ocr_parser import NativeOcrPdfParser
from docsgpt.parser.file.pdfium_parser import PdfiumTextParser
from docsgpt.parser.parse_cache import parser_key

#: The parsers that now report a PDF's engine and page layout with its text.
PDF_PARSERS = (PDFParser, PdfiumTextParser, NativeOcrPdfParser)


def _previous_release_key(parser) -> str:
    """The key the previous release stored a parse under: no parser had a ``parse_version``."""
    with ExitStack() as stack:
        for cls in (*PDF_PARSERS, AnydocParser, DocxParser):
            stack.enter_context(patch.object(cls, "parse_version", None, create=True))
        return parser_key(parser)


@pytest.mark.unit
@pytest.mark.parametrize(
    "build",
    [
        PDFParser,
        lambda: PdfiumTextParser(fallback_parser=PDFParser()),
        NativeOcrPdfParser,
        lambda: AnydocParser(fallback_parser=PdfiumTextParser(fallback_parser=PDFParser())),
        lambda: AnydocParser(fallback_parser=NativeOcrPdfParser()),
    ],
    ids=["pypdf", "pdfium", "native-ocr", "anydoc-pdfium", "anydoc-ocr"],
)
def test_a_pdf_parse_stored_by_the_previous_release_is_parsed_again(build):
    parser = build()

    assert parser_key(parser) != _previous_release_key(parser)


@pytest.mark.unit
def test_a_word_file_parse_stored_by_the_previous_release_is_still_read():
    parser = AnydocParser(fallback_parser=DocxParser())

    assert parser_key(parser) == _previous_release_key(parser)

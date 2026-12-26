"""Docs parser.

Contains parsers for docx, pdf files.

"""
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from docsgpt.parser.chunk_locators import LAYOUT_KEY, page_spans
from docsgpt.parser.file.base_parser import BaseParser, DocumentParseError, TransientParseError
from docsgpt.core.settings import settings
import requests
from requests import ConnectionError, HTTPError, RequestException, Timeout

class PDFParser(BaseParser):
    """PDF parser."""

    #: Its metadata now has the engine and the page layout: the parse cache reads a PDF again.
    parse_version = 2

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # (path, metadata) of the most recent parse: engine, page count and page layout.
        self._last: Optional[Tuple[Path, Dict[str, Any]]] = None

    def _init_parser(self) -> Dict:
        """Init parser."""
        return {}

    def get_file_metadata(self, file: Path) -> Dict:
        """The engine, page count and page layout of the file just parsed."""
        last = self._last
        return dict(last[1]) if last is not None and last[0] == Path(file) else {}

    def parse_file(self, file: Path, errors: str = "ignore") -> str:
        """Parse file."""
        self._last = None
        if settings.PARSE_PDF_AS_IMAGE:
            doc2md_service = "https://llm.arc53.com/doc2md"
            # alternatively you can use local vision capable LLM
            with open(file, "rb") as file_loaded:
                files = {'file': file_loaded}
                try:
                    response = requests.post(doc2md_service, files=files, timeout=100)
                    response.raise_for_status()
                    payload = response.json()
                except (ConnectionError, Timeout) as exc:
                    raise TransientParseError(
                        f"doc2md service {doc2md_service} unreachable: {exc}"
                    ) from exc
                except HTTPError as exc:
                    status = exc.response.status_code if exc.response is not None else None
                    error = (
                        TransientParseError
                        if status == 429 or (status is not None and status >= 500)
                        else DocumentParseError
                    )
                    raise error(
                        f"doc2md service {doc2md_service} returned {status}: {exc}"
                    ) from exc
                except (RequestException, ValueError) as exc:
                    raise DocumentParseError(
                        f"doc2md service {doc2md_service} request failed: {exc}"
                    ) from exc
                if not isinstance(payload, dict) or not isinstance(payload.get("markdown"), str):
                    raise DocumentParseError(
                        f"doc2md service {doc2md_service} returned no markdown: {str(payload)[:200]}"
                    )
                data = payload["markdown"]
            self._last = (Path(file), {"parse_engine": "doc2md"})
            return data

        try:
            from pypdf import PdfReader
        except ImportError:
            raise ValueError("pypdf is required to read PDF files.")
        text_list = []
        with open(file, "rb") as fp:
            # Create a PDF object
            pdf = PdfReader(fp)

            # Get the number of pages in the PDF document
            num_pages = len(pdf.pages)

            # Iterate over every page
            for page_index in range(num_pages):
                # Extract the text from the page
                page = pdf.pages[page_index]
                page_text = page.extract_text()
                text_list.append(page_text)
        text = "\n".join(text_list)
        self._last = (Path(file), {
            "parse_engine": "pypdf",
            "pdf_pages": num_pages,
            LAYOUT_KEY: {"pages": page_spans(text_list, "\n")},
        })
        return text


class DocxParser(BaseParser):
    """Docx parser."""

    def _init_parser(self) -> Dict:
        """Init parser."""
        return {}

    def parse_file(self, file: Path, errors: str = "ignore") -> str:
        """Parse file."""
        try:
            import docx2txt
        except ImportError:
            raise ValueError("docx2txt is required to read Microsoft Word files.")

        text = docx2txt.process(file)

        return text
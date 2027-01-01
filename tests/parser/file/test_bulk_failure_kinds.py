"""Which unreadable files a reader reports as worth trying again (``transient_failures``)."""

from pathlib import Path

import pytest

from docsgpt.parser.file.base_parser import BaseParser, DocumentParseError, TransientParseError
from docsgpt.parser.file.bulk import SimpleDirectoryReader
from docsgpt.parser.file.ocr_parser import OcrUnavailableError


class _Raising(BaseParser):
    def __init__(self, errors):
        super().__init__()
        self.errors = errors

    def _init_parser(self):
        return {}

    def parse_file(self, file, errors="ignore"):
        error = self.errors.get(Path(file).name)
        if error:
            raise error
        return "text"


@pytest.mark.unit
def test_transient_and_unavailable_ocr_failures_are_worth_retrying(tmp_path):
    for name in ("ok.pdf", "busy.pdf", "nokey.pdf", "corrupt.pdf"):
        (tmp_path / name).write_bytes(b"%PDF")
    parser = _Raising({
        "busy.pdf": TransientParseError("503"),
        "nokey.pdf": OcrUnavailableError("401: check OCR_DEEPSEEK_API_KEY"),
        "corrupt.pdf": DocumentParseError("not a PDF"),
    })
    reader = SimpleDirectoryReader(input_dir=str(tmp_path), file_extractor={".pdf": parser})
    reader.load_data()
    assert sorted(p.name for p, _ in reader.failed_files) == ["busy.pdf", "corrupt.pdf", "nokey.pdf"]
    assert sorted(p.name for p in reader.transient_failures) == ["busy.pdf", "nokey.pdf"]


@pytest.mark.unit
def test_all_transient_failures_raise_a_transient_error(tmp_path):
    """A batch where every miss may pass later raises ``TransientParseError``."""
    for name in ("a.pdf", "b.pdf"):
        (tmp_path / name).write_bytes(b"%PDF")
    parser = _Raising({
        "a.pdf": TransientParseError("503 from the OCR endpoint"),
        "b.pdf": TransientParseError("timed out after 100s"),
    })
    reader = SimpleDirectoryReader(input_dir=str(tmp_path), file_extractor={".pdf": parser})
    with pytest.raises(TransientParseError, match="None of the 2 files"):
        reader.load_data()


@pytest.mark.unit
def test_a_permanent_failure_keeps_the_batch_a_document_error(tmp_path):
    """One deterministic miss keeps the whole batch a permanent ``DocumentParseError``."""
    for name in ("a.pdf", "b.pdf"):
        (tmp_path / name).write_bytes(b"%PDF")
    parser = _Raising({
        "a.pdf": TransientParseError("503 from the OCR endpoint"),
        "b.pdf": DocumentParseError("not a PDF"),
    })
    reader = SimpleDirectoryReader(input_dir=str(tmp_path), file_extractor={".pdf": parser})
    with pytest.raises(DocumentParseError, match="None of the 2 files") as exc_info:
        reader.load_data()
    # ``TransientParseError`` subclasses ``DocumentParseError``, so the match alone
    # would also accept the retryable kind this batch must not be.
    assert type(exc_info.value) is DocumentParseError

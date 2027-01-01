"""Base parser and config class."""

import codecs
import importlib.util
import logging
import re
import sys
from abc import abstractmethod
from pathlib import Path
from typing import Dict, List, Optional, Union

logger = logging.getLogger(__name__)

#: What docling exports for a picture it did not read: with OCR off, one per
#: scanned page. A placeholder is not text, however many of them there are.
IMAGE_PLACEHOLDER_RE = re.compile(r"<!--\s*image\s*-->")


def text_chars(result: Union[str, List[str]]) -> int:
    """Stripped character count of a parser's output (text or a list of rows), image placeholders left out."""
    parts = result if isinstance(result, list) else [result]
    return sum(len(IMAGE_PLACEHOLDER_RE.sub("", str(part)).strip()) for part in parts)


def only_image_placeholders(result: Union[str, List[str]]) -> bool:
    """Whether a parser's output is image placeholders and nothing else: a scan that was not read."""
    parts = result if isinstance(result, list) else [result]
    return any(IMAGE_PLACEHOLDER_RE.search(str(part)) for part in parts) and text_chars(result) == 0


class DocumentParseError(Exception):
    """A file could not be converted to text.

    Raised instead of returning the failure message as the document body: a
    parser that hands back its own traceback produces an attachment/source
    whose "content" is an error string, which then reaches the LLM as if it
    were the document. Callers should treat this as a failed upload and tell
    the user, rather than storing anything.

    Deterministic for a given input, so it is marked non-retryable on the
    Celery tasks that parse (alongside ``DataError`` and
    ``AttachmentRejectedError``) — a poison file fails once instead of
    re-failing identically on every retry.
    """


class TransientParseError(DocumentParseError):
    """A parse failed for a reason that may pass on a later try.

    A rate limit, a 5xx from a parsing service, a timeout or a refused
    connection: the file itself may be fine. ``SimpleDirectoryReader`` lists
    such files in ``transient_failures``, so an ingest can try them again
    later instead of treating them as unreadable for good.
    """


class OcrRefusedError(DocumentParseError):
    """Remote OCR was not run for a file: the run it would be billed to may not spend on it.

    The file is fine and so is the engine. Its payer's allowance is used up,
    or nobody can be billed (``docsgpt.parser.file.ocr_usage.ocr_refusal``).
    Not a failure of the file: an ingest leaves the file out (or keeps the
    text it has without OCR) and marks it, so it is read again once OCR may
    run, and a chat is told why its attachment has no text.

    Attributes:
        reason: ``budget`` or ``no_payer`` (``ocr_usage.REFUSED_REASONS``).
    """

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class NoTextLayerError(DocumentParseError):
    """A readable document with no text to extract, such as a scanned PDF.

    Still a failed parse wherever text is the point (source ingestion needs
    something to embed), so it subclasses ``DocumentParseError`` and callers
    that do not know about it keep failing loudly. The file itself is intact,
    though: a chat attachment can still go to a model that reads the format
    natively, which is why the attachment worker catches this type.
    """


class BaseParser:
    """Base class for all parsers."""

    def __init__(self, parser_config: Optional[Dict] = None):
        """Init params."""
        self._parser_config = parser_config

    def init_parser(self) -> None:
        """Init parser and store it."""
        parser_config = self._init_parser()
        self._parser_config = parser_config

    @property
    def parser_config_set(self) -> bool:
        """Check if parser config is set."""
        return self._parser_config is not None

    @property
    def parser_config(self) -> Dict:
        """Check if parser config is set."""
        if self._parser_config is None:
            raise ValueError("Parser config not set.")
        return self._parser_config

    @abstractmethod
    def _init_parser(self) -> Dict:
        """Initialize the parser with the config."""

    @abstractmethod
    def parse_file(self, file: Path, errors: str = "ignore") -> Union[str, List[str]]:
        """Parse file."""

    def get_file_metadata(self, file: Path) -> Dict:
        """Return parser-specific metadata for the most recently parsed file."""
        _ = file
        return {}


def text_encoding(data: bytes) -> str:
    """The encoding a text file's byte order mark names: UTF-32, UTF-16 or, for any other start, UTF-8.

    Args:
        data: The file's bytes, or at least its first four.

    Returns:
        A codec name that also drops the mark, so it never reaches the text.
    """
    # UTF-32 first: its little-endian mark starts with the UTF-16 one.
    if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return "utf-32"
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return "utf-16"
    return "utf-8-sig"


def file_text_encoding(file: Path) -> str:
    """The encoding to open a text file with, by its byte order mark (see ``text_encoding``).

    A file that cannot be read here is left to the caller's own reader, which
    reports the error.

    Args:
        file: Path to the text file.

    Returns:
        The codec name.
    """
    try:
        with Path(file).open("rb") as handle:
            return text_encoding(handle.read(4))
    except OSError:
        return "utf-8-sig"


def module_available(name: str) -> bool:
    """Whether top-level module ``name`` can be imported, without importing it.

    Cheap enough to call while building a parser map. Honors ``sys.modules``
    first so tests that stub a module in (or block one out with ``None``)
    are seen the same way the import system would see them; a stub with no
    ``__spec__`` counts as present rather than raising.

    Args:
        name: Top-level module name, e.g. ``"docling"``.

    Returns:
        True when an import of ``name`` would succeed.
    """
    if name in sys.modules:
        return sys.modules[name] is not None
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def delegate_parse(
    parser: "BaseParser", file: Path, errors: str
) -> Union[str, List[str]]:
    """Run a fallback parser, normalizing its failures to ``DocumentParseError``.

    Used wherever one parser hands a file to another (docling to the plain
    tabular parsers for oversized sheets, anydoc to docling/legacy parsers
    for files it cannot convert). Wrapping matters twice over: the Celery
    tasks that own these paths list ``DocumentParseError`` in
    ``dont_autoretry_for``, so a deterministic content error fails once
    instead of retrying four times; and ``SimpleDirectoryReader.load_data``
    catches only ``DocumentParseError``, so one poison file is skipped into
    ``failed_files`` instead of aborting an entire multi-file ingest.

    Args:
        parser: The parser to delegate to; initialized here if needed.
        file: Path to the file being parsed.
        errors: Decoding error policy, forwarded to the parser.

    Returns:
        The parsed text, or list of row strings.

    Raises:
        DocumentParseError: If the fallback parser fails for any reason.
    """
    try:
        if not parser.parser_config_set:
            parser.init_parser()
        return parser.parse_file(file, errors)
    except DocumentParseError:
        raise
    except ImportError:
        # A fallback whose dependency is missing is a deployment problem, not
        # a bad document: let it reach the ingest task's setup-error path
        # instead of blaming every file with "could not be read".
        raise
    except Exception as e:
        logger.error(
            f"Fallback parse of {Path(file).name} with "
            f"{type(parser).__name__} failed: {e}",
            exc_info=True,
        )
        raise DocumentParseError(
            f"Failed to parse {Path(file).name}: the file could not be read."
        ) from e

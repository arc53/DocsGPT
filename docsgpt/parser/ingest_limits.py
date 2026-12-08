"""Size caps on one source ingest: files once the remote is listed, tokens once it is parsed.

A connector lists its selection before it downloads anything, so its size is
also estimated from the listing (:func:`estimate_listing`) and a selection
clearly over the token cap is refused there (:func:`check_listing`), before
the download and the parse that the exact count needs.

A connector source that turns out over the token cap while it is read is not
refused: its files are read in order against a :class:`TokenBudget`, reading
stops when the next file would pass the cap, and the files that fit are
indexed (a partial index). Uploads and remote loaders hold every file before
they can count it, so they keep the all-or-nothing :func:`check_token_count`.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Dict, Iterable, Optional

from docsgpt.core.settings import settings

if TYPE_CHECKING:
    from docsgpt.parser.connectors.base import FileEntry

TOO_MANY_FILES = "too_many_files"
TOO_MANY_TOKENS = "too_many_tokens"
#: The listing's estimate is clearly over the token cap; nothing was downloaded.
TOO_BIG_ESTIMATED = "too_big_estimated"
#: Not one file of the selection fits under the token cap on its own.
NOTHING_FITS = "nothing_fits"

# Bytes of a listed file per token of text it parses to, by kind of file. The
# estimate gates, it does not bill, and a refusal on it stops a source that
# may well have fitted: so only plain text, where bytes are the text, errs
# high. Every format that wraps its text in pictures and markup errs low, and
# ``INGEST_PREFLIGHT_MARGIN`` and the exact count made while parsing decide
# what the estimate lets through.
BYTES_PER_TOKEN: Dict[str, int] = {
    # Plain text, Markdown, code, CSV, JSON: about four bytes a token.
    "text": 4,
    # HTML: about half markup.
    "html": 8,
    # Spreadsheets: zipped XML of mostly cell values (measured at 1 to 3; errs low).
    "sheet": 8,
    # Word-like documents (DOCX, DOC, ODT, RTF, EPUB): embedded pictures and
    # themes outweigh the text. 384 real DOCX files measured 30 bytes a token
    # on average and 76 at the median.
    "word": 50,
    # Decks are almost all pictures: real PPTX files measured 175 to 689, 273 at the median.
    "slides": 250,
    # PDFs and images: calibrated on scans, the bulk of the big sources seen
    # (4,048 PDFs, 7.6 GB, parsed to 21.7M tokens). A PDF with a text layer
    # holds more text per byte, so it is underestimated and left to the exact count.
    "pdf": 350,
    # Anything else a connector lists.
    "other": 50,
}
#: Most text one page is taken to hold; an image is one page.
PDF_TOKENS_PER_PAGE = 800
#: Most pages one PDF is taken to have, whatever its size.
PDF_MAX_PAGES_GUESS = 2_000
#: Most tokens one file of a kind counts for, whatever its size: past a point
#: a bigger file means bigger pictures, not more text. A PDF by its page
#: guess, a Word-like document as half of one, a deck as 500 slides of 300 tokens.
MAX_FILE_TOKENS: Dict[str, int] = {
    "pdf": PDF_MAX_PAGES_GUESS * PDF_TOKENS_PER_PAGE,
    "word": PDF_MAX_PAGES_GUESS * PDF_TOKENS_PER_PAGE // 2,
    "slides": 150_000,
}
#: Tokens counted for a file whose size the listing does not give (a native Google Doc, a Confluence page).
UNKNOWN_SIZE_TOKENS = 1_500

_TEXT_EXTENSIONS = frozenset({
    ".txt", ".md", ".mdx", ".rst", ".csv", ".tsv", ".json", ".xml", ".yaml", ".yml",
    ".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".go", ".rs", ".c", ".h", ".cpp", ".cs", ".rb", ".php", ".sh",
    ".sql", ".css", ".toml", ".ini", ".log", ".tex", ".adoc",
})
_KIND_BY_EXTENSION: Dict[str, str] = {
    **{extension: "text" for extension in _TEXT_EXTENSIONS},
    ".html": "html", ".htm": "html", ".xhtml": "html",
    ".pdf": "pdf",
    ".docx": "word", ".doc": "word", ".docm": "word", ".odt": "word", ".rtf": "word", ".epub": "word",
    ".xlsx": "sheet", ".xls": "sheet", ".xlsm": "sheet", ".ods": "sheet",
    ".pptx": "slides", ".ppt": "slides", ".pptm": "slides", ".odp": "slides",
    ".png": "image", ".jpg": "image", ".jpeg": "image",
}
_KIND_BY_MIME: Dict[str, str] = {
    "application/pdf": "pdf",
    "application/json": "text",
    "application/xml": "text",
    "application/xhtml+xml": "html",
    "text/html": "html",
    "application/rtf": "word",
    "application/epub+zip": "word",
    "application/msword": "word",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "word",
    "application/vnd.oasis.opendocument.text": "word",
    "application/vnd.google-apps.document": "word",
    "application/vnd.ms-excel": "sheet",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "sheet",
    "application/vnd.oasis.opendocument.spreadsheet": "sheet",
    "application/vnd.google-apps.spreadsheet": "sheet",
    "application/vnd.ms-powerpoint": "slides",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "slides",
    "application/vnd.oasis.opendocument.presentation": "slides",
    "application/vnd.google-apps.presentation": "slides",
}


@dataclass(frozen=True)
class ListingEstimate:
    """How big a selection is, as far as its listing says.

    Attributes:
        files: Files listed.
        known_bytes: Bytes of the files whose size the listing gives.
        unknown_size_files: Files it gives no size for.
        tokens: Tokens of text the files are estimated to parse to.
    """

    files: int
    known_bytes: int
    unknown_size_files: int
    tokens: int

    def to_dict(self) -> Dict[str, int]:
        """The estimate as stored on a source (``metadata.estimate``) and sent with a refusal."""
        return {
            "files": self.files,
            "bytes": self.known_bytes,
            "unknown_size_files": self.unknown_size_files,
            "tokens": self.tokens,
        }


class IngestTooLarge(Exception):
    """A source is over ``INGEST_MAX_FILES`` or ``INGEST_MAX_TOKENS``; every attempt fails the same way.

    Attributes:
        reason: ``too_many_files``, ``too_many_tokens``, ``too_big_estimated`` or ``nothing_fits``.
        count: What was counted (files, tokens, or estimated tokens).
        limit: The cap it is over.
        estimate: The listing's estimate, for ``too_big_estimated``.
        file: For ``nothing_fits``, the path of the file that alone is over the cap.
        ocr: For ``nothing_fits``, why OCR could not run on the files that need it
            (``budget``, ``no_payer`` or ``off``), when some did; else None.
        ocr_files: How many files that is.
    """

    def __init__(
        self, reason: str, count: int, limit: int, message: str, estimate: Optional[ListingEstimate] = None,
        file: Optional[str] = None, ocr: Optional[str] = None, ocr_files: int = 0,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.count = count
        self.limit = limit
        self.estimate = estimate
        self.file = file
        self.ocr = ocr
        self.ocr_files = ocr_files


class TokenBudget:
    """How many more tokens a source may take in while its files are read one by one.

    Two kinds of file are turned away. One that would fit an empty source
    but not what is left of this one reaches the budget: reading stops there,
    and nothing after it is opened. One that is over the source's whole limit
    on its own could never be held, whatever else is indexed: it is left out
    and reading goes on, so a single huge file does not keep the others out.

    Attributes:
        limit: The most tokens to admit; ``0`` admits everything.
        ceiling: The source's whole token limit, which is ``limit`` unless a
            sync has less room than that (part of the limit is already used).
        used: Tokens admitted so far.
        reached: Whether a file that the whole limit could hold was turned
            away for want of room. From then on nothing is admitted.
    """

    def __init__(self, limit: int, ceiling: Optional[int] = None) -> None:
        self.limit = max(0, int(limit or 0))
        self.ceiling = max(self.limit, int(ceiling or 0))
        self.used = 0
        self.reached = False

    @property
    def left(self) -> Optional[int]:
        """Tokens still free, or ``None`` when there is no limit."""
        return None if self.limit <= 0 else max(0, self.limit - self.used)

    def admit(self, tokens: int) -> bool:
        """Take a file's tokens out of the budget when they fit.

        Args:
            tokens: The tokens the file's text came to.

        Returns:
            False when they do not fit. The budget is then reached, unless
            the file is over the whole limit on its own (see the class).
        """
        tokens = max(0, int(tokens or 0))
        if self.limit <= 0:
            self.used += tokens
            return True
        if self.reached:
            return False
        if tokens > self.ceiling:
            return False
        if self.used + tokens > self.limit:
            self.reached = True
            return False
        self.used += tokens
        return True


def budget_order(entries: Iterable["FileEntry"], room: Optional[int]) -> list:
    """The order to read files in when they may not all fit.

    The listing's own order while the files are estimated to fit in ``room``.
    When they are not, smallest first (a file of unknown size, which is text,
    before any sized one): the many small files with a text layer get in ahead
    of the few large scans, so the budget buys the most files.

    Args:
        entries: The listed files to read.
        room: Tokens free for them, or ``None`` when there is no limit.

    Returns:
        The entries, reordered or not.
    """
    entries = list(entries)
    if room is None or estimate_listing(entries).tokens <= room:
        return entries
    return sorted(entries, key=lambda entry: -1 if entry.size is None else entry.size)


def too_big_by_estimate(entries: Iterable["FileEntry"], limit: int) -> Dict[str, int]:
    """The listed files whose size alone says they are clearly over the token cap.

    Such a file is left out without being downloaded, parsed or OCR'd. As for
    a whole selection (:func:`check_listing`), "clearly" is
    ``INGEST_PREFLIGHT_MARGIN`` times the cap: an estimate overcounts some
    files, and one near the cap is read and counted exactly instead. A file
    whose size the listing does not give is never left out on a guess.

    Args:
        entries: The listed files about to be read.
        limit: The owner's token cap; ``0`` is none.

    Returns:
        ``{file id: estimated tokens}``.
    """
    if limit <= 0:
        return {}
    threshold = limit * float(settings.INGEST_PREFLIGHT_MARGIN)
    out: Dict[str, int] = {}
    for entry in entries:
        if entry.size is None:
            continue
        tokens = estimate_file_tokens(entry.size, entry.mime_type, entry.path)
        if tokens > threshold:
            out[entry.id] = tokens
    return out


#: Why OCR could not run, by refusal reason, for :func:`nothing_fits`.
_OCR_WHY = {
    "budget": "the usage quota is used up",
    "no_payer": "nobody can be billed for it",
    "off": "it is turned off for this source",
}


def nothing_fits(
    limit: int, files: int, path: Optional[str] = None, *, ocr: Optional[str] = None, ocr_files: int = 0,
) -> "IngestTooLarge":
    """The error for a selection of which nothing could be indexed under the token cap.

    A file that is over the cap on its own is left out and the rest are still
    read, so this is the case where every file was: there is nothing to index.
    Or every other one, when OCR could not run on some: those are not over
    the cap, and splitting files would not get them read, so the error says so.

    Args:
        limit: The token cap.
        files: Files in the selection.
        path: The first of the files that are over the cap on their own, when it is known.
        ocr: Why OCR could not run on the files left out for it (``budget``,
            ``no_payer`` or ``off``), when there are any.
        ocr_files: How many files OCR could not run on.
    """
    first = f' The first is "{path}".' if path else ""
    cap = f"{compact_count(limit)} tokens of text on its own, the most one source can hold.{first}"
    if ocr and ocr_files:
        needs = "1 needs" if ocr_files == 1 else f"{ocr_files:,} need"
        message = (
            f"None of this selection's {files:,} files could be indexed: {needs} OCR, which can't run "
            f"for it now ({_OCR_WHY.get(ocr, ocr)}), and every other has more than {cap} "
            "Split those files or pick others."
        )
    else:
        message = (
            f"None of this selection's {files:,} files could be indexed: each has more than {cap} "
            "Split the files or pick others."
        )
    return IngestTooLarge(
        NOTHING_FITS, files, limit, message, file=path or None,
        ocr=ocr if ocr_files else None, ocr_files=ocr_files if ocr else 0,
    )



def check_file_count(count: int) -> None:
    """Raise :class:`IngestTooLarge` when ``count`` files are over ``INGEST_MAX_FILES``.

    Args:
        count: Files the ingest would load.

    Raises:
        IngestTooLarge: The cap is on and ``count`` is over it.
    """
    limit = int(settings.INGEST_MAX_FILES)
    if limit > 0 and count > limit:
        raise IngestTooLarge(
            TOO_MANY_FILES, count, limit,
            f"This source has {count:,} files; one source can hold at most {limit:,}. "
            "Choose a smaller folder, path or selection.",
        )


def check_token_count(count: int, limit: Optional[int] = None) -> None:
    """Raise :class:`IngestTooLarge` when ``count`` tokens are over the token cap.

    Args:
        count: Tokens of chunked text the ingest would embed.
        limit: The owner's cap (:func:`token_limit_for`); ``INGEST_MAX_TOKENS`` when left out.

    Raises:
        IngestTooLarge: The cap is on and ``count`` is over it.
    """
    limit = int(settings.INGEST_MAX_TOKENS if limit is None else limit)
    if limit > 0 and count > limit:
        raise IngestTooLarge(
            TOO_MANY_TOKENS, count, limit,
            f"This source has {count:,} tokens of text, chunk overlap included; one source can hold at most {limit:,}. "
            "Split it into smaller sources.",
        )


def token_limit_for(user_id: Optional[str]) -> int:
    """The most tokens one source of this owner may hold; ``0`` is no limit.

    Every owner gets ``INGEST_MAX_TOKENS``. A deployment with per-owner
    limits (a plan's) resolves them here.

    Args:
        user_id: The source's owner (a user, or a team's principal), or ``None``.
    """
    return int(settings.INGEST_MAX_TOKENS)


def _kind(path: str, mime_type: Optional[str]) -> str:
    """The kind of file an entry is, for its bytes-per-token factor: by MIME type, else by extension."""
    mime = (mime_type or "").strip().lower()
    if mime in _KIND_BY_MIME:
        return _KIND_BY_MIME[mime]
    if mime.startswith("text/"):
        return "text"
    if mime.startswith("image/"):
        return "image"
    return _KIND_BY_EXTENSION.get(os.path.splitext(path or "")[1].lower(), "other")


def estimate_file_tokens(size: Optional[int], mime_type: Optional[str] = None, path: str = "") -> int:
    """Tokens one listed file is estimated to parse to.

    Args:
        size: The bytes its download fetches, or ``None`` when the listing does not say.
        mime_type: The MIME type the provider lists, if any.
        path: Its path, for the extension when the MIME type does not tell.

    Returns:
        ``UNKNOWN_SIZE_TOKENS`` without a size. Else the size over its kind's
        ``BYTES_PER_TOKEN``, at most the kind's ``MAX_FILE_TOKENS`` (a PDF
        ``PDF_MAX_PAGES_GUESS`` pages' worth); an image at most one page's.
    """
    if size is None or size < 0:
        return UNKNOWN_SIZE_TOKENS
    kind = _kind(path, mime_type)
    if kind == "image":
        return min(size // BYTES_PER_TOKEN["pdf"], PDF_TOKENS_PER_PAGE)
    tokens = size // BYTES_PER_TOKEN[kind]
    return min(tokens, MAX_FILE_TOKENS[kind]) if kind in MAX_FILE_TOKENS else tokens


def estimate_listing(entries: Iterable["FileEntry"]) -> ListingEstimate:
    """Estimate a selection's size from its listing, without downloading anything.

    Args:
        entries: The listed files (``SelectionListing.entries``).

    Returns:
        The file count, the bytes of the files with a listed size, how many
        have none, and the tokens they are estimated to parse to.
    """
    files = known_bytes = unknown = tokens = 0
    for entry in entries:
        files += 1
        size = entry.size
        if size is None or size < 0:
            unknown += 1
            size = None
        else:
            known_bytes += size
        tokens += estimate_file_tokens(size, entry.mime_type, entry.path)
    return ListingEstimate(files=files, known_bytes=known_bytes, unknown_size_files=unknown, tokens=tokens)


def compact_count(count: int) -> str:
    """A count worded shortly: ``950K``, ``1.5M``, ``22M``.

    Args:
        count: The number.
    """
    count = int(count)
    for unit, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        # From just under the unit, so 999,600 reads 1M rather than 1,000K.
        if count >= unit * 0.9995:
            value = count / unit
            if value >= 10 or round(value, 1) == int(round(value, 1)):
                return f"{round(value):,}{suffix}"
            return f"{value:.1f}{suffix}"
    return f"{count:,}"


def _compact_bytes(count: int) -> str:
    """A byte count worded shortly, in decimal units as the UI words it: ``7.6 GB``, ``200 kB``."""
    value = float(max(0, int(count)))
    for suffix in ("bytes", "kB", "MB", "GB"):
        if value < 1000:
            break
        value /= 1000
    else:
        suffix = "TB"
    if suffix == "bytes" or value >= 100:
        return f"{value:,.0f} {suffix}"
    return f"{value:.1f} {suffix}"


def check_listing(estimate: ListingEstimate, limit: Optional[int] = None) -> None:
    """Raise :class:`IngestTooLarge` when a listing's estimate is clearly over the token cap.

    "Clearly" is ``INGEST_PREFLIGHT_MARGIN`` times the cap: an estimate near
    the cap goes through, and the exact count made while parsing decides it.

    Args:
        estimate: The selection's estimate (:func:`estimate_listing`).
        limit: The owner's token cap (:func:`token_limit_for`); ``INGEST_MAX_TOKENS`` when left out.

    Raises:
        IngestTooLarge: With reason ``too_big_estimated``; nothing was downloaded.
    """
    limit = int(settings.INGEST_MAX_TOKENS if limit is None else limit)
    if limit <= 0 or estimate.tokens <= limit * float(settings.INGEST_PREFLIGHT_MARGIN):
        return
    size = f"{estimate.files:,} files, {_compact_bytes(estimate.known_bytes)}"
    raise IngestTooLarge(
        TOO_BIG_ESTIMATED, estimate.tokens, limit,
        f"This selection has about {compact_count(estimate.tokens)} tokens of text "
        f"(limit {compact_count(limit)}): {size}. Pick a smaller folder or split it.",
        estimate=estimate,
    )


def failure_fields(error: BaseException) -> Dict[str, Any]:
    """The ``reason`` and ``limit`` a ``source.ingest.failed`` event carries for a capped ingest.

    Args:
        error: The error the ingest failed with.

    Returns:
        ``{"reason", "limit"}`` for :class:`IngestTooLarge`, with the
        ``estimate`` it was refused on, or the ``file`` that is over the cap
        on its own, when there is one; else ``{}``.
    """
    if isinstance(error, IngestTooLarge):
        fields: Dict[str, Any] = {"reason": error.reason, "limit": error.limit}
        if error.estimate is not None:
            fields["estimate"] = error.estimate.to_dict()
        if error.file:
            fields["file"] = error.file
        if error.ocr:
            fields.update(ocr=error.ocr, ocr_files=error.ocr_files)
        return fields
    return {}


def refusal_body(error: IngestTooLarge) -> Dict[str, Any]:
    """What a request refused for size answers with, besides ``success``.

    Args:
        error: The cap the selection is over.

    Returns:
        ``{"error", "code", "limit"}``, with the ``estimate`` when there is one.
    """
    fields = failure_fields(error)
    body: Dict[str, Any] = {"error": str(error), "code": fields["reason"], "limit": fields["limit"]}
    if "estimate" in fields:
        body["estimate"] = fields["estimate"]
    return body

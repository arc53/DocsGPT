"""HTML parsers.

``HTMLParser`` returns the visible text of a page (the ``fast`` engine and
the legacy no-docling map rely on that plain-text contract).
``HTMLMarkdownParser`` returns Markdown instead and is what the anydoc
engine maps ``.html``/``.xhtml`` to: anydoc has no HTML support, and
markdownify — already a dependency of the web crawler — keeps links, GFM
tables, headings and byte-exact code blocks at a few ms per page.
"""
import logging
import re
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple, Union

from docsgpt.core.settings import settings
from docsgpt.parser.file.base_parser import BaseParser
from docsgpt.parser.html_text import html_to_text
from docsgpt.utils import truncate_to_line_boundary

logger = logging.getLogger(__name__)

# Shared with the web loaders (``remote/page_content.py``) and the
# ``read_webpage`` tool, so file and web ingestion produce the same Markdown
# shape.
#
# ``table_infer_header``: a GFM table cannot start with a body row, so without
# it markdownify puts an empty header above any table that carries no ``<th>``
# and the column names end up in the first body row. Plenty of pages -- and
# every Word table converted to HTML -- are written that way, and the header is
# what gives each value in the table its meaning.
MARKDOWNIFY_OPTIONS = {
    "heading_style": "ATX",
    "newline_style": "BACKSLASH",
    "table_infer_header": True,
}

# Elements whose text is never document content. ``title`` is reported via
# ``get_file_metadata`` instead of leaking in as a stray first line.
_DROP_TAGS = ("title", "script", "style", "noscript", "template")
# Attributes whose ``data:`` URIs would otherwise land in the Markdown as
# link/image targets: one inline image is megabytes of base64 "text" for the
# chunker and embedder (a 5 MB data-URI ``<img>`` measured 7 MB of output).
_URI_ATTRIBUTES = ("src", "href", "srcset", "poster", "data")
_DATA_SCHEME_RE = re.compile(r"^[\x00-\x20]*d[\t\r\n]*a[\t\r\n]*t[\t\r\n]*a[\t\r\n]*:", re.IGNORECASE)
_SRCSET_SKIP_RE = re.compile(r"[ \t\n\f\r,]+")
_SRCSET_URL_RE = re.compile(r"[^ \t\n\f\r]+")
_SRCSET_DESC_TOKEN_RE = re.compile(r"[(),]")


def _iter_srcset_urls(value: str) -> Iterator[str]:
    """Yield each candidate URL in an HTML ``srcset`` attribute per WHATWG rules.

    Distinguishes candidate separators from commas inside URLs (such as query
    strings like ``?q=a,data:csv``) and commas inside parenthesized descriptors.

    Args:
        value: Raw ``srcset`` attribute value.

    Yields:
        Candidate URL strings in attribute order.
    """
    pos, end = 0, len(value)
    while pos < end:
        skip = _SRCSET_SKIP_RE.match(value, pos)
        if skip:
            pos = skip.end()
        url_match = _SRCSET_URL_RE.match(value, pos)
        if not url_match:
            break
        url = url_match.group(0)
        pos = url_match.end()
        if url.endswith(","):
            yield url.rstrip(",")
            continue
        yield url
        depth = 0
        while pos < end:
            token = _SRCSET_DESC_TOKEN_RE.search(value, pos)
            if not token:
                return
            pos = token.end()
            ch = token.group(0)
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth = max(0, depth - 1)
            elif depth == 0:
                break


def _has_data_uri(attribute: str, value: str) -> bool:
    """Whether an HTML URI attribute carries a ``data:`` scheme URI.

    Matches only the URI scheme (allowing leading ASCII controls/spaces and
    embedded tab/newline characters stripped by HTML URL parsers), so regular
    URLs whose path or query happens to contain ``data:`` stay intact.
    """
    if attribute == "srcset":
        return any(_DATA_SCHEME_RE.match(url) for url in _iter_srcset_urls(value))
    return bool(_DATA_SCHEME_RE.match(value))


def _span_number(value) -> Optional[int]:
    """A span attribute's ASCII digits as a number, clamped to 1000, or ``None``.

    ``str.isdigit`` also accepts digits such as ``²`` that ``int()`` rejects, and
    ``int()`` refuses a digit run past Python's conversion limit, so a run longer
    than the clamp is clamped by its length instead of converted.
    """
    if not (isinstance(value, str) and value.isascii() and value.isdigit()):
        return None
    digits = value.lstrip("0")
    return 1000 if len(digits) > 4 else min(1000, int(digits or "0"))


def _span(cell, attribute: str) -> int:
    """A cell's ``rowspan`` or ``colspan``, clamped the way markdownify clamps colspan."""
    number = _span_number(cell.get(attribute))
    return 1 if number is None else max(1, number)


def _spans_row_group(cell) -> bool:
    """Whether the cell carries ``rowspan="0"``: the rest of its row group.

    HTML keeps ``rowspan="0"`` (``colspan="0"`` was dropped in HTML5 and is
    one column): a browser reports ``rowSpan === 0`` and lays the cell out to
    the last row of its ``thead``/``tbody``/``tfoot``, so the rows below it
    are short a cell exactly as they are under a numeric ``rowspan``.

    Args:
        cell: A ``td``/``th`` tag.

    Returns:
        True when ``rowspan`` reads as zero.
    """
    return _span_number(cell.get("rowspan")) == 0


def _readable_colspan(cell) -> None:
    """Rewrite a ``colspan`` that markdownify would fail to read.

    markdownify reads it with ``str.isdigit()`` and ``int()``, so a digit such as
    ``²`` or a run past the conversion limit raises. The first is no number to a
    browser either and is dropped; the second is written as its clamp.
    """
    value = cell.get("colspan")
    if isinstance(value, str) and value.isdigit():
        number = _span_number(value)
        if number is None:
            del cell["colspan"]
        else:
            cell["colspan"] = str(number)


# A span attribute must not be able to make the output, or the conversion, much
# larger than the page: a table gets its placeholders only while they stay within
# a few per real cell, and is otherwise converted as markdownify converts it.
_PLACEHOLDERS_PER_CELL = 8
_MIN_PLACEHOLDERS = 64


def _fill_row_spans(soup) -> None:
    """Give every row the cells a ``rowspan`` from an earlier row takes up.

    A GFM table cannot merge cells downwards, so a ``rowspan`` cell is written
    once and the rows it reaches into come out one cell short. Every value in
    those rows then reads under the wrong column: a table whose first column is
    a region spanning several product rows puts the product under ``Region``
    and the count under ``Product``.
    """
    for table in soup.find_all("table"):
        # A nested table's rows are its own grid; it comes up in this loop itself.
        rows = [row for row in table.find_all("tr") if row.find_parent("table") is table]
        cells = [row.find_all(["td", "th"], recursive=False) for row in rows]
        for row_cells in cells:
            for cell in row_cells:
                _readable_colspan(cell)
        layout = _row_span_layout(cells, _row_group_ends(rows))
        if layout is None:
            continue
        placed, covered = layout
        for row, row_placed, row_covered in zip(rows, placed, covered):
            if row_covered:
                _pad_row(soup, row, row_placed, sorted(row_covered))


def _row_group_ends(rows: list) -> List[int]:
    """For each row, the index of the last row of the row group it sits in.

    A row group is the row's ``thead``/``tbody``/``tfoot``; rows written
    directly under the table are grouped by the table itself. A rowspan never
    reaches past its group: ``rowspan="0"`` ends at its last row, and a numeric
    rowspan stops there too.

    Args:
        rows: The table's ``tr`` tags, in document order.

    Returns:
        One index per row, positional with ``rows``.
    """
    groups: List[int] = []
    last: Dict[int, int] = {}
    for index, row in enumerate(rows):
        group = row.find_parent(["thead", "tbody", "tfoot", "table"])
        groups.append(id(group))
        last[id(group)] = index
    return [last[group] for group in groups]


def _row_span_layout(cells: List[list], group_ends: List[int]) -> Optional[Tuple[List[list], List[set]]]:
    """Where each row's own cells sit, and which columns earlier rowspans take.

    Returns ``None`` once the placeholders would pass the table's budget.
    """
    budget = _MIN_PLACEHOLDERS + _PLACEHOLDERS_PER_CELL * sum(map(len, cells))
    covered: List[set] = [set() for _ in cells]
    placed: List[list] = []
    needed = 0
    for index, row_cells in enumerate(cells):
        column = 0
        row_placed = []
        for cell in row_cells:
            while column in covered[index]:
                column += 1
            row_placed.append((column, cell))
            columns = _span(cell, "colspan")
            if _spans_row_group(cell):
                # ``rowspan="0"``: down to the last row of the row group.
                rows_below = group_ends[index] - index
            else:
                # A rowspan never reaches past its row group.
                rows_below = min(_span(cell, "rowspan") - 1, group_ends[index] - index)
            needed += columns * rows_below
            if needed > budget:
                return None
            for below in range(index + 1, index + 1 + rows_below):
                covered[below].update(range(column, column + columns))
            column += columns
        placed.append(row_placed)
    return placed, covered


def _pad_row(soup, row, placed: list, columns: List[int]) -> None:
    """Put an empty cell in front of the first own cell after each column.

    The row is rebuilt in one pass. Its children are taken out front to back,
    so every ``extract()`` finds its node at index 0, and put back in order; a
    placeholder inserted with ``insert_before`` would scan its siblings instead.
    """
    column_of = {id(cell): at for at, cell in placed}
    children = list(row.contents)
    for child in children:
        child.extract()
    pending = iter(columns)
    column = next(pending, None)
    for child in children:
        at = column_of.get(id(child))
        while at is not None and column is not None and column < at:
            row.append(soup.new_tag("td"))
            column = next(pending, None)
        row.append(child)
    while column is not None:
        row.append(soup.new_tag("td"))
        column = next(pending, None)


class MarkupTooDeepError(ValueError):
    """Markup nested too deep for the recursive Markdown conversion."""


def soup_to_markdown(soup, converter=None, plain_when_too_deep: bool = True) -> str:
    """Convert a parsed ``BeautifulSoup`` tree to Markdown.

    Destructive: the non-content elements in ``_DROP_TAGS`` (including
    ``<title>``) are removed from ``soup``; read the title first.

    markdownify converts one element per recursion level, so a tree nested a
    few hundred deep (html.parser nests every unclosed ``<p>``, ``<li>`` or
    ``<span>`` in the one before it) exhausts Python's recursion limit.

    Args:
        soup: The parsed document (or one element of it).
        converter: A ``MarkdownConverter`` to use instead of the default one
            built from ``MARKDOWNIFY_OPTIONS`` (the web extractor passes one
            that rewrites links).
        plain_when_too_deep: For a tree nested too deep, return its plain
            text, one line per string; ``False`` raises ``MarkupTooDeepError``.

    Returns:
        Markdown with runs of blank lines collapsed to one.

    Raises:
        MarkupTooDeepError: The tree is too deep and ``plain_when_too_deep`` is off.
    """
    from bs4 import CData, Declaration, ProcessingInstruction

    from docsgpt.parser.markdown_conversion import WhitespacePreservingConverter

    for tag in soup.find_all(_DROP_TAGS):
        tag.decompose()
    # ``<?xml ...?>`` (every XHTML file), CDATA and stray declarations are
    # not text; markdownify would emit them as the document's first line.
    for node in soup.find_all(string=lambda s: isinstance(s, (ProcessingInstruction, CData, Declaration))):
        node.extract()
    for tag in soup.find_all(True):
        for attribute in _URI_ATTRIBUTES:
            value = tag.get(attribute)
            if isinstance(value, list):
                value = " ".join(value)
            if isinstance(value, str) and _has_data_uri(attribute, value):
                del tag[attribute]
    _fill_row_spans(soup)
    converter = converter or WhitespacePreservingConverter(**MARKDOWNIFY_OPTIONS)
    try:
        markdown = converter.convert_soup(soup)
    except RecursionError as e:
        if not plain_when_too_deep:
            raise MarkupTooDeepError("markup is nested too deep to convert to Markdown") from e
        logger.warning("Markup is nested too deep to convert to Markdown; keeping its plain text")
        # get_text walks the tree without recursing.
        markdown = soup.get_text("\n", strip=True)
    return re.sub(r"\n{3,}", "\n\n", markdown).strip()


def _soup_title(soup) -> Optional[str]:
    """The document's ``<title>`` text, or None."""
    if soup.title and soup.title.string:
        return str(soup.title.string)
    return None


def _trim_torn_utf8_tail(data: bytes) -> bytes:
    """Drop a trailing partial multi-byte UTF-8 sequence left by a byte cut.

    A cut that lands inside a multi-byte character matters more than one
    lost glyph: BeautifulSoup decodes strictly and, when the declared UTF-8
    fails on the torn tail, retries as windows-1252 — and if every other
    non-ASCII byte happens to be cp1252-valid (German umlauts are), the
    *whole* document comes back as mojibake. Only a UTF-8 tail is
    recognised; a single-byte page loses at most the final byte.

    Args:
        data: A head window whose last bytes may be a torn sequence.

    Returns:
        ``data`` minus any trailing incomplete UTF-8 sequence.
    """
    end = len(data)
    trailing = 0
    while end > 0 and trailing < 3 and 0x80 <= data[end - 1] < 0xC0:
        end -= 1
        trailing += 1
    if end == 0:
        return data
    lead = data[end - 1]
    if lead < 0xC0:
        return data
    need = 2 if lead < 0xE0 else 3 if lead < 0xF0 else 4
    if trailing + 1 < need:
        return data[: end - 1]
    return data


def read_markup_head(file: Path, max_bytes: int) -> bytes:
    """Read a markup file, head-truncated to ``max_bytes`` on a line boundary.

    HTML has no lightweight fallback parser to bound it by other means (the
    way oversized CSV/XLSX go to the plain tabular parsers), and the soup +
    markdownify tree costs ~50x the input — 30 MB measured at 1.6 GB RSS,
    against a 100 MB upload cap. Parsing only the head keeps one upload from
    taking the ingest worker down; the cut lands on a line boundary when one
    is reasonably close, and the lenient HTML parser copes with the torn tail.

    Args:
        file: Path to the markup file.
        max_bytes: Size gate; ``<= 0`` reads the whole file.

    Returns:
        The file's bytes, or its first ``max_bytes`` when it is larger.
    """
    with open(file, "rb") as fh:
        if max_bytes <= 0:
            return fh.read()
        head = fh.read(max_bytes + 1)
    return cap_markup_bytes(head, max_bytes, Path(file).name)


def cap_markup_bytes(data: bytes, max_bytes: int, label: str = "markup") -> bytes:
    """Head-truncate markup bytes to ``max_bytes``, as ``read_markup_head`` does.

    Args:
        data: The markup.
        max_bytes: Size gate; ``<= 0`` keeps everything.
        label: What to name in the warning (a file name or a URL).

    Returns:
        ``data``, or its first ``max_bytes`` cut on a line boundary and
        without a torn trailing character.
    """
    if max_bytes <= 0 or len(data) <= max_bytes:
        return data
    logger.warning(
        f"Markup {label} exceeds MARKUP_MAX_BYTES ({max_bytes}); "
        f"parsing the first {max_bytes} bytes to bound memory"
    )
    head = data[:max_bytes]
    if head[:2] in (b"\xff\xfe", b"\xfe\xff"):
        # UTF-16 (BOM-declared): a byte-level line cut lands between the two
        # bytes of a code unit and the strict decode then fails outright, so
        # keep an even byte count and let the lenient parser take the torn
        # tail. (Only 2-byte units matter here; a torn surrogate pair is one
        # lost character.)
        return head[: len(head) - (len(head) % 2)]
    return _trim_torn_utf8_tail(truncate_to_line_boundary(head))


class HTMLParser(BaseParser):
    """HTML parser."""

    def _init_parser(self) -> Dict:
        """Init parser."""
        return {}

    def parse_file(self, file: Path, errors: str = "ignore") -> Union[str, list[str]]:
        """Extract the visible text of an HTML file.

        Returns the text as a string, matching the other file parsers — the
        title is recovered separately by ``get_file_metadata``.
        """
        from bs4 import BeautifulSoup

        with open(file, "r", errors=errors) as f:
            soup = BeautifulSoup(f, "html.parser")
        return html_to_text(soup)

    def get_file_metadata(self, file: Path) -> Dict:
        """Return the document title, when the markup carries one."""
        from bs4 import BeautifulSoup

        try:
            with open(file, "r", errors="ignore") as f:
                soup = BeautifulSoup(f, "html.parser")
        except OSError:
            return {}
        if soup.title and soup.title.string:
            return {"title": str(soup.title.string)}
        return {}


class HTMLMarkdownParser(HTMLParser):
    """HTML/XHTML to Markdown, for chunking and retrieval.

    Differs from ``HTMLParser`` in three ways: the body comes back as
    Markdown; the file is read as bytes so the document's own charset
    declaration wins over the process locale; and input is head-truncated at
    ``MARKUP_MAX_BYTES`` (the docling HTML path has the same gate under
    ``DOCLING_MARKUP_MAX_BYTES``).
    """

    def __init__(self, parser_config: Optional[Dict] = None) -> None:
        super().__init__(parser_config)
        # (path, title) of the most recent ``parse_file``, so the metadata
        # call that follows it does not build the soup a second time.
        self._last_title: Optional[Tuple[Path, Optional[str]]] = None

    @staticmethod
    def _read(file: Path) -> bytes:
        return read_markup_head(Path(file), int(settings.MARKUP_MAX_BYTES))

    def parse_file(self, file: Path, errors: str = "ignore") -> Union[str, list[str]]:
        """Convert an HTML file to Markdown.

        ``errors`` is accepted for the ``BaseParser`` contract but unused:
        decoding is done by BeautifulSoup from the raw bytes.
        """
        from bs4 import BeautifulSoup

        _ = errors
        soup = BeautifulSoup(self._read(file), "html.parser")
        self._last_title = (Path(file), _soup_title(soup))
        return soup_to_markdown(soup)

    def get_file_metadata(self, file: Path) -> Dict:
        """Return the document title, decoded the same way as the body."""
        from bs4 import BeautifulSoup

        last = self._last_title
        if last is not None and last[0] == Path(file):
            title = last[1]
        else:
            try:
                title = _soup_title(BeautifulSoup(self._read(file), "html.parser"))
            except OSError:
                return {}
        return {"title": title} if title else {}

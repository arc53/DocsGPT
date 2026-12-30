"""Where each chunk sits in its document (decision D18), and what stays off chunks (decision D20).

A parser reads a file into *parsed text*: its output string, or, for a parser
that returns a list (Markdown and RST sections), the items joined by
:data:`PARSED_TEXT_JOINER`. Every chunk cut from it gets:

* ``ordinal``: its 0-based place among its document's chunks (blank chunks,
  which the index never stores, get none);
* ``char_start`` / ``char_end``: the range of the parsed text it was cut from
  (a duplicated header or an overlap does not move it: the range is where the
  chunk's own text starts and ends). It is exactly the chunk's text unless it
  is longer: recursive chunking leaves blank runs out of a chunk that crosses
  them, and its range spans them;
* ``parent_id``: for parent-child chunking, the parent window it belongs to;
* ``loc``: what the format can say about that range, from the parse's
  :class:`Layout`: ``page_start``/``page_end`` (PDF pages, 1-based),
  ``heading_path`` (Markdown, RST, HTML and other Markdown output: the deepest
  heading path every part of the chunk shares), ``t_start``/``t_end`` (+
  ``speaker``, audio, seconds; within a timed segment the chunk cuts through,
  by the share of its characters), ``sheet``/``row_start``/``row_end``
  (spreadsheets and CSV, 1-based, the header row is row 1). A key the parse
  cannot map is left out, never guessed; a chunk with none has no ``loc``.

File-level numbers (OCR pages and requests, transcript language, the page
count, parser warnings) describe the file, not a chunk: they belong to the
document's parse record (``source_documents.parse``), and :func:`chunk_metadata`
keeps them off every chunk, so nothing can sum them over chunks.
"""

from __future__ import annotations

import bisect
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

#: Joins the items of a parser's list output into the parsed text the offsets count in.
PARSED_TEXT_JOINER = "\n"

#: Chunk metadata a chunker writes; any earlier value is replaced.
CHUNK_POSITION_FIELDS = ("ordinal", "char_start", "char_end", "parent_id", "loc")

#: Parser metadata about the whole file. Kept on the parsed document and its
#: parse record, never on a chunk.
FILE_LEVEL_KEYS = frozenset(
    {"parse_engine", "pdf_pages", "page_count", "parse_warnings", "billed_pages", "partial", "layout"}
)
FILE_LEVEL_PREFIXES = ("ocr_", "transcript_")

#: The parser metadata key a parser reports its layout under (see :func:`layout_from_metadata`).
LAYOUT_KEY = "layout"

#: Pins ``parent_id`` values; never change.
_PARENT_NAMESPACE = uuid.UUID("5b0f8d0e-3c2a-4f61-9a51-2d0b7e6c4a19")

Span = Tuple[int, int, Any]


def is_file_level(key: str) -> bool:
    """Whether a metadata key describes the whole file (D20), so no chunk carries it."""
    return key in FILE_LEVEL_KEYS or key.startswith(FILE_LEVEL_PREFIXES)


def chunk_metadata(metadata: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """A chunk's metadata from its parsed document's: file-level keys and earlier positions left out."""
    return {
        key: value
        for key, value in (metadata or {}).items()
        if not is_file_level(key) and key not in CHUNK_POSITION_FIELDS
    }


@dataclass
class Layout:
    """What a parse knows about the positions in a file's parsed text.

    Attributes:
        base: Where the parsed document this layout is attached to starts in
            the file's parsed text (0 unless it is one item of a list output).
        spans: Per kind (``pages``, ``headings``, ``rows``, ``segments``), sorted
            non-overlapping ``(start, end, value)`` ranges of the parsed text.
            Shared by every parsed document of one file.
        section: Whether the parsed document is one heading section of a list
            output, which may be merged with its small neighbours (D19).
    """

    base: int = 0
    spans: Dict[str, List[Span]] = field(default_factory=dict)
    section: bool = False
    _starts: Dict[str, List[int]] = field(default_factory=dict, repr=False, compare=False)

    def at(self, base: int, section: bool = False) -> "Layout":
        """The same spans, for a parsed document starting at ``base``."""
        twin = Layout(base=base, spans=self.spans, section=section)
        twin._starts = self._starts
        return twin

    def overlapping(self, kind: str, start: int, end: int) -> List[Span]:
        """The spans of ``kind`` that share at least one character with ``[start, end)``."""
        spans = self.spans.get(kind) or []
        if not spans or end <= start:
            return []
        starts = self._starts.get(kind)
        if starts is None or len(starts) != len(spans):
            starts = self._starts[kind] = [span[0] for span in spans]
        index = max(0, bisect.bisect_right(starts, start) - 1)
        found: List[Span] = []
        while index < len(spans) and spans[index][0] < end:
            if spans[index][1] > start:
                found.append(spans[index])
            index += 1
        return found

    def loc(self, start: int, end: int) -> Optional[Dict[str, Any]]:
        """The locator of the parsed-text range ``[start, end)``; None when no kind maps it."""
        loc: Dict[str, Any] = {}
        pages = [value for _, _, value in self.overlapping("pages", start, end)]
        if pages:
            loc["page_start"], loc["page_end"] = min(pages), max(pages)
        paths = [list(value) for _, _, value in self.overlapping("headings", start, end)]
        common = _common_prefix(paths)
        if common:
            loc["heading_path"] = common
        rows = [value for _, _, value in self.overlapping("rows", start, end)]
        sheets = {sheet for sheet, _ in rows}
        if rows and len(sheets) == 1:
            sheet = next(iter(sheets))
            if sheet is not None:
                loc["sheet"] = sheet
            numbers = [row for _, row in rows if row is not None]
            # A line with no known row (``[sheet, None]``) leaves the range unknown.
            if numbers and len(numbers) == len(rows):
                loc["row_start"] = min(numbers)
                loc["row_end"] = max(numbers)
        segments = self.overlapping("segments", start, end)
        if segments:
            first, last = segments[0], segments[-1]
            loc["t_start"] = _time_at(first, start)
            loc["t_end"] = _time_at(last, end)
            speakers = {value[2] for _, _, value in segments}
            if len(speakers) == 1 and None not in speakers:
                loc["speaker"] = next(iter(speakers))
        return loc or None


def _time_at(segment: Span, offset: int) -> float:
    """The time at a character of a timed segment, linear between its start and end (clamped to it).

    A chunk that cuts through a segment takes the part of its time range its
    characters cover, so neighbouring chunks' ranges meet instead of overlapping.
    """
    seg_start, seg_end, (t0, t1, _) = segment
    share = min(max(offset - seg_start, 0), seg_end - seg_start) / max(1, seg_end - seg_start)
    return round(float(t0) + (float(t1) - float(t0)) * share, 3)


def _common_prefix(paths: List[List[str]]) -> List[str]:
    if not paths:
        return []
    common = list(paths[0])
    for path in paths[1:]:
        size = 0
        while size < min(len(common), len(path)) and common[size] == path[size]:
            size += 1
        common = common[:size]
    return common


# ---------------------------------------------------------------------------
# Layouts parsers report, and layouts read off the parsed text
# ---------------------------------------------------------------------------


def joined_spans(parts: Sequence[str], values: Sequence[Any], joiner: str) -> List[Span]:
    """Spans of ``parts`` in ``joiner.join(parts)``, each with its value; an empty part gets none.

    Args:
        parts: The texts that were joined (pages, sections).
        values: One value per part (a page number, a heading path).
        joiner: What joined them.

    Returns:
        ``[[start, end, value], ...]`` in order, JSON-ready for a parser's metadata.
    """
    spans: List[Span] = []
    cursor = 0
    for index, (part, value) in enumerate(zip(parts, values)):
        if index:
            cursor += len(joiner)
        if part:
            spans.append([cursor, cursor + len(part), value])
        cursor += len(part)
    return spans


def section_spans(sections: Sequence[str], paths: Sequence[Sequence[str]], joiner: str) -> List[Span]:
    """Heading spans of a parser's sections, joined by ``joiner``, each with its heading path.

    Text under no heading (before the first one) keeps its empty path, so a
    chunk that takes it in shares no heading path with the rest. A file
    without headings has no heading spans, and so no sections to merge.

    Args:
        sections: The parser's sections, in order.
        paths: Each section's heading path (``[]`` for text under no heading).
        joiner: What joined them.

    Returns:
        ``[[start, end, path], ...]``, JSON-ready for a parser's metadata.
    """
    spans = joined_spans(sections, [list(path) for path in paths], joiner)
    if not any(path for _, _, path in spans):
        return []
    text = joiner.join(sections)
    return [span for span in spans if span[2] or text[span[0]:span[1]].strip()]


def page_spans(pages: Sequence[str], joiner: str, numbers: Optional[Sequence[int]] = None) -> List[Span]:
    """Page spans of a PDF whose pages' texts were joined by ``joiner`` (pages numbered from 1)."""
    return joined_spans(pages, list(numbers) if numbers is not None else range(1, len(pages) + 1), joiner)


_ATX_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def _lines(text: str) -> Iterable[Tuple[int, str]]:
    offset = 0
    for line in text.split("\n"):
        yield offset, line
        offset += len(line) + 1


def markdown_heading_spans(text: str) -> List[Span]:
    """Heading sections of Markdown text: from each ATX heading to the next, with its heading path.

    A ``#`` line inside a fenced code block is code. Text before the first
    heading is under none: its span has an empty path (none when it is blank).

    Args:
        text: Markdown.

    Returns:
        ``[start, end, [heading, ...]]`` per section.
    """
    spans: List[Span] = []
    stack: List[Tuple[int, str]] = []
    open_fence: Optional[str] = None
    current: Optional[Tuple[int, List[str]]] = None
    for offset, line in _lines(text):
        fence = _FENCE.match(line)
        if open_fence is not None:
            if fence and fence.group(1)[0] == open_fence[0] and len(fence.group(1)) >= len(open_fence):
                open_fence = None
            continue
        if fence:
            open_fence = fence.group(1)
            continue
        heading = _ATX_HEADING.match(line)
        if not heading:
            continue
        title = heading.group(2).strip()
        if not title:
            continue
        level = len(heading.group(1))
        if current is not None and offset > current[0]:
            spans.append([current[0], offset, current[1]])
        elif current is None and text[:offset].strip():
            spans.append([0, offset, []])
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, title))
        current = (offset, [name for _, name in stack])
    if current is not None and len(text) > current[0]:
        spans.append([current[0], len(text), current[1]])
    return spans


_TABLE_SEPARATOR = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")
_EMPTY_TABLE_LINE = re.compile(r"^[\s|]*$")
_MARKDOWN_ESCAPE = re.compile(r"\\([!-/:-@\[-`{-~])")
_NOT_TEXT = re.compile(r"[\W_]+")

#: The rows of one sheet a converter writes, in order: ``(sheet row number, cells)``.
SheetRows = Iterable[Tuple[int, Sequence[Any]]]


def _markdown_tables(text: str, sheets: bool) -> List[Tuple[Optional[str], List[Tuple[int, int, str]]]]:
    """The Markdown tables of a converted spreadsheet: the heading above each, and its row lines.

    The separator line is left out, and so is a header line with no text in
    any cell: anydoc writes one of its own when the sheet's first row cannot be
    a header (a blank, repeated or non-text cell), above that row.
    """
    tables: List[Tuple[Optional[str], List[Tuple[int, int, str]]]] = []
    sheet: Optional[str] = None
    current: Optional[List[Tuple[int, int, str]]] = None
    for offset, line in _lines(text):
        stripped = line.strip()
        heading = _ATX_HEADING.match(line)
        if heading and not stripped.startswith("|"):
            if sheets:
                sheet = _MARKDOWN_ESCAPE.sub(r"\1", heading.group(2).strip()) or None
            current = None
            continue
        if not stripped.startswith("|"):
            current = None
            continue
        if current is None:
            current = []
            tables.append((sheet, current))
            current.append((offset, offset + len(line), stripped))
            continue
        if len(current) == 1 and _TABLE_SEPARATOR.match(stripped):
            if _EMPTY_TABLE_LINE.match(current[0][2]):
                current.pop()
            continue
        current.append((offset, offset + len(line), stripped))
    return tables


def _row_numbers(lines: Sequence[Tuple[int, int, str]], rows: SheetRows) -> Optional[List[int]]:
    """The sheet row of each table line, when the source rows match the lines one to one.

    They match when there are as many of each and every text cell of a row is
    in its line (compared on letters and digits, past Markdown escapes and
    folded line breaks). Anything else (a hidden row or column the converter
    left out, a blank row it dropped) numbers no line rather than a wrong one.
    """
    numbers: List[int] = []
    try:
        source = iter(rows)
        for _, _, line in lines:
            item = next(source, None)
            if item is None:
                return None
            number, cells = item
            written = _NOT_TEXT.sub("", line).casefold()
            if any(_NOT_TEXT.sub("", cell).casefold() not in written for cell in cells if isinstance(cell, str)):
                return None
            numbers.append(number)
        return numbers if next(source, None) is None else None
    except Exception:  # noqa: BLE001 - a source that fails part way numbers no line
        return None


def markdown_table_row_spans(
    text: str, sources: Optional[Sequence[Tuple[Optional[str], SheetRows]]] = None, sheets: bool = True,
) -> List[Span]:
    """Row spans of the Markdown tables a spreadsheet converted to (one table per sheet).

    The text alone cannot number rows: anydoc leaves out blank rows above a
    sheet's first filled one and hidden rows, and drops a CSV's empty lines. So
    a table's lines take their numbers from the rows ``sources`` read from the
    file (:func:`spreadsheet_rows`), when they match (:func:`_row_numbers`); a
    table is matched to the sheet its heading names (anydoc writes
    ``## <sheet>`` when the workbook has more than one), when no other table
    has that heading, or to the only source when it has no heading. A table
    that matches no source names its sheet without a row.

    Args:
        text: The converted spreadsheet.
        sources: Per sheet of the file, its name (None for a CSV) and its rows.
        sheets: Whether headings name sheets.

    Returns:
        ``[start, end, [sheet or None, row or None]]`` per table line that has
        a sheet or a row.
    """
    sources = list(sources or [])
    names = [name for name, _ in sources]
    spans: List[Span] = []
    tables = _markdown_tables(text, sheets)
    headings = [sheet for sheet, _ in tables]
    for sheet, lines in tables:
        rows: Optional[SheetRows] = None
        if sheet is not None and names.count(sheet) == 1 and headings.count(sheet) == 1:
            rows = sources[names.index(sheet)][1]
        elif sheet is None and len(tables) == 1 and len(sources) == 1:
            sheet, rows = sources[0]
        numbers = _row_numbers(lines, rows) if rows is not None else None
        for index, (start, end, _) in enumerate(lines):
            row = numbers[index] if numbers else None
            if sheet is not None or row is not None:
                spans.append([start, end, [sheet, row]])
    return spans


def spreadsheet_rows(path: Any) -> List[Tuple[Optional[str], SheetRows]]:
    """The rows anydoc writes from a spreadsheet file, numbered as the sheet numbers them.

    A workbook gives each visible worksheet (anydoc leaves hidden ones out)
    from its first to its last filled row, as calamine reads its range; a
    hidden row in that range is still there, so that sheet then matches no
    table. A CSV gives its records, numbered as a spreadsheet shows the file
    (an empty line is a row, a quoted line break is not), without the empty
    lines anydoc drops.

    Args:
        path: The file.

    Returns:
        ``(sheet name or None, rows)`` per sheet, read lazily; ``[]`` when the
        file cannot be read.
    """
    from pathlib import Path

    file = Path(str(path))
    suffix = file.suffix.lower()
    if suffix == ".csv":
        return [(None, _csv_rows(file))]
    try:
        from python_calamine import CalamineWorkbook, SheetTypeEnum, SheetVisibleEnum

        book = CalamineWorkbook.from_path(str(file))
        return [
            (meta.name, _sheet_rows(book, meta.name))
            for meta in book.sheets_metadata
            if meta.visible == SheetVisibleEnum.Visible and meta.typ == SheetTypeEnum.WorkSheet
        ]
    except Exception:  # noqa: BLE001 - rows unread are rows unnumbered
        return []


def _sheet_rows(book: Any, name: str) -> Iterator[Tuple[int, Sequence[Any]]]:
    """The filled range of one calamine sheet, its first to its last filled row, numbered as the sheet does."""
    sheet = book.get_sheet_by_name(name)
    if sheet.start is None or sheet.end is None:
        return
    # calamine's rows start at row 1 (blank ones above the range included); a read
    # that ends anywhere but the range's last row cannot be numbered.
    first, last = sheet.start[0] + 1, sheet.end[0] + 1
    number = 0
    for number, cells in enumerate(sheet.iter_rows(), start=1):
        if number >= first:
            yield number, cells
    if number != last:
        raise ValueError(f"sheet {name!r} read {number} rows, its range ends at row {last}")


def _csv_rows(file: Any) -> Iterator[Tuple[int, Sequence[Any]]]:
    """A CSV's non-empty records, numbered by record, empty lines counted."""
    import csv

    from docsgpt.parser.file.base_parser import file_text_encoding
    from docsgpt.parser.file.tabular_parser import detect_file_separator

    encoding = file_text_encoding(file)
    separator = detect_file_separator(file, encoding=encoding)
    with open(file, "r", encoding=encoding, errors="replace", newline="") as handle:
        for number, record in enumerate(csv.reader(handle, delimiter=separator), start=1):
            if record:
                yield number, record


def segment_spans(text: str, segments: Iterable[Mapping[str, Any]]) -> List[Span]:
    """Spans of a transcript's timed segments in its text, found in order.

    A segment whose text is not found after the previous one (a provider that
    rewrites the joined text) gets no span.

    Args:
        text: The transcript text.
        segments: The provider's segments (``start``, ``end``, ``text``, ``speaker`` when diarized).

    Returns:
        ``[start, end, [t_start, t_end, speaker]]`` per located segment.
    """
    spans: List[Span] = []
    cursor = 0
    for segment in segments or ():
        if not isinstance(segment, Mapping):
            continue
        piece = str(segment.get("text") or "").strip()
        t0, t1 = segment.get("start"), segment.get("end")
        if not piece or not isinstance(t0, (int, float)) or not isinstance(t1, (int, float)):
            continue
        found = text.find(piece, cursor)
        if found < 0:
            continue
        speaker = segment.get("speaker")
        spans.append([found, found + len(piece), [float(t0), float(t1), str(speaker) if speaker else None]])
        cursor = found + len(piece)
    return spans


def layout_from_metadata(spans: Optional[Mapping[str, Any]]) -> Dict[str, List[Span]]:
    """The spans a parser reported under :data:`LAYOUT_KEY`, cleaned: well-formed, sorted, as tuples."""
    out: Dict[str, List[Span]] = {}
    if not isinstance(spans, Mapping):
        return out
    for kind, items in spans.items():
        if kind not in ("pages", "headings", "rows", "segments") or not isinstance(items, list):
            continue
        clean: List[Span] = []
        for item in items:
            if (
                isinstance(item, (list, tuple)) and len(item) == 3
                and isinstance(item[0], int) and isinstance(item[1], int) and item[1] > item[0]
            ):
                value = item[2]
                clean.append((item[0], item[1], tuple(value) if isinstance(value, list) else value))
        if clean:
            out[kind] = sorted(clean, key=lambda span: span[0])
    return out


# ---------------------------------------------------------------------------
# Positions of the chunks cut from a parsed document
# ---------------------------------------------------------------------------


def locate_pieces(
    text: str, pieces: Sequence[str], overlapping: bool = True,
) -> List[Optional[Tuple[int, int]]]:
    """Where each chunk's text sits in its parsed document's text, in order.

    Chunks are cut from the text in order. Chunks that may overlap are each
    looked for after the previous one's start; chunks that never overlap,
    after its end, so a repeated passage is not placed on an earlier copy of
    itself. A chunk not found as is (a header duplicated onto it) has no range.

    Args:
        text: The parsed document's text.
        pieces: Its chunks' texts, in the order they were cut.
        overlapping: Whether a chunk may repeat the end of the one before it.

    Returns:
        ``(start, end)`` per chunk, or None.
    """
    found: List[Optional[Tuple[int, int]]] = []
    cursor = 0
    for piece in pieces:
        if not piece:
            found.append(None)
            continue
        start = text.find(piece, cursor)
        if start < 0:
            found.append(None)
            continue
        found.append((start, start + len(piece)))
        cursor = start + 1 if overlapping else start + len(piece)
    return found


def parent_id(group: str, parent: Any) -> str:
    """The id of a parent window: stable for a document's key (or file) and the window's place."""
    return str(uuid.uuid5(_PARENT_NAMESPACE, f"{group}\x00{parent}"))


def _group_of(metadata: Mapping[str, Any], fallback: str) -> str:
    doc_id = metadata.get("doc_id")
    if isinstance(doc_id, str) and doc_id:
        return f"doc:{doc_id}"
    source = metadata.get("source")
    if isinstance(source, str) and source:
        return f"source:{source}"
    return fallback


def position_chunks(
    documents: Sequence[Any],
    split: Callable[[Any], List[Any]],
    make: Callable[..., Any],
    overlapping: bool = True,
) -> List[Any]:
    """Cut each parsed document into chunks and give every chunk its place (D18).

    Args:
        documents: The parsed documents (``text``, ``extra_info``, ``layout``, ``parse``).
        split: Cuts one parsed document into chunk documents, in order. A chunk
            may say where it sits with ``layout = {"span": (start, end)}``
            (relative to its parsed document) and its parent window with
            ``{"parent": n}``.
        make: Builds a chunk document: ``make(text=, doc_id=, embedding=, extra_info=, parse=)``.
        overlapping: Whether a chunk may repeat the end of the one before it
            (see :func:`locate_pieces`).

    Returns:
        The chunks, each with file-level keys left out (D20), and with
        ``ordinal``, ``char_start``/``char_end``, ``parent_id`` and ``loc``
        where they are known.
    """
    chunks: List[Any] = []
    ordinals: Dict[str, int] = {}
    for doc_index, doc in enumerate(documents):
        pieces = split(doc)
        text = doc.text or ""
        hints = [getattr(piece, "layout", None) for piece in pieces]
        located = locate_pieces(text, [piece.text or "" for piece in pieces], overlapping)
        layout = getattr(doc, "layout", None)
        base = layout.base if isinstance(layout, Layout) else 0
        for piece, hint, span in zip(pieces, hints, located):
            hint = hint if isinstance(hint, Mapping) else {}
            if hint.get("span") is not None:
                span = tuple(hint["span"])
            metadata = chunk_metadata(piece.extra_info)
            group = _group_of(metadata, f"doc#{doc_index}")
            if (piece.text or "").strip():
                metadata["ordinal"] = ordinals.get(group, 0)
                ordinals[group] = metadata["ordinal"] + 1
                if span is not None:
                    start, end = base + span[0], base + span[1]
                    metadata["char_start"], metadata["char_end"] = start, end
                    loc = layout.loc(start, end) if isinstance(layout, Layout) else None
                    if loc:
                        metadata["loc"] = loc
            if hint.get("parent") is not None:
                metadata["parent_id"] = parent_id(group, f"{doc_index}:{hint['parent']}")
            chunks.append(
                make(
                    text=piece.text,
                    doc_id=piece.doc_id,
                    embedding=piece.embedding,
                    extra_info=metadata,
                    parse=getattr(doc, "parse", None),
                )
            )
    return chunks


def merge_small_sections(
    documents: Sequence[Any],
    count: Callable[[str], int],
    min_tokens: int,
    max_tokens: int,
    make: Callable[..., Any],
) -> List[Any]:
    """Merge consecutive small heading sections of one file up to ``min_tokens`` (D19).

    Only sections (``layout.section``, Markdown and RST items) that follow
    each other in the same file's parsed text are merged, and never past
    ``max_tokens``. A merged section is their text joined as the parsed text
    joins them, so its range and the deepest heading path its parts share
    (:meth:`Layout.loc`) come out of the same layout.

    Args:
        documents: Parsed documents, in order.
        count: Token counter.
        min_tokens: A section below this takes its next neighbour in.
        max_tokens: No merge grows past this.
        make: Builds a parsed document (see :func:`position_chunks`), with ``layout=``.

    Returns:
        The documents, small neighbouring sections merged.
    """
    if min_tokens <= 0:
        return list(documents)
    merged: List[Any] = []
    buffer: Optional[Any] = None
    buffer_tokens = 0

    def flush() -> None:
        nonlocal buffer
        if buffer is not None:
            merged.append(buffer)
            buffer = None

    for doc in documents:
        layout = getattr(doc, "layout", None)
        if not (isinstance(layout, Layout) and layout.section):
            flush()
            merged.append(doc)
            continue
        tokens = count(doc.text or "")
        if buffer is not None:
            previous = buffer.layout
            follows = (
                layout.spans is previous.spans
                and layout.base == previous.base + len(buffer.text) + len(PARSED_TEXT_JOINER)
            )
            joined = f"{buffer.text}{PARSED_TEXT_JOINER}{doc.text}"
            if follows and buffer_tokens < min_tokens and count(joined) <= max_tokens:
                buffer = make(
                    text=joined,
                    doc_id=buffer.doc_id,
                    embedding=None,
                    extra_info=dict(buffer.extra_info or {}),
                    parse=getattr(buffer, "parse", None),
                    layout=previous,
                )
                buffer_tokens = count(joined)
                continue
            flush()
        buffer, buffer_tokens = doc, tokens
    flush()
    return merged


#: Spreadsheet formats: their Markdown tables are rows, not prose under headings.
SPREADSHEET_SUFFIXES = frozenset({".csv", ".xlsx", ".xlsm", ".xlsb", ".xls", ".ods"})


def file_layout(
    path: Any,
    items: Sequence[str],
    record: Mapping[str, Any],
    parser_metadata: Mapping[str, Any],
    reported: Optional[Mapping[str, Any]],
) -> Layout:
    """The layout of a file's parse: what its parser reported, and what its text shows.

    A parser that knows positions reports them under :data:`LAYOUT_KEY` (PDF
    pages, spreadsheet rows, Markdown/RST sections). Otherwise, for an engine
    whose output is Markdown (``parse_record.MARKDOWN_ENGINES``), headings are
    read off the text, or table rows for a spreadsheet; and a transcript's
    timed segments are found in its text.

    Args:
        path: The file (its suffix says whether it is a spreadsheet).
        items: The parser's output (one item for a string output).
        record: The file's parse record (its ``engine``).
        parser_metadata: What the parser reported (``transcript_segments``).
        reported: The parser's own layout, if it gave one.

    Returns:
        The file's layout, based at 0.
    """
    from pathlib import PurePath

    from docsgpt.parser.parse_record import MARKDOWN_ENGINES

    found: Dict[str, Any] = dict(reported) if isinstance(reported, Mapping) else {}
    text: Optional[str] = None

    def parsed() -> str:
        nonlocal text
        if text is None:
            text = PARSED_TEXT_JOINER.join(items)
        return text

    suffix = PurePath(str(path)).suffix.lower()
    markdown = record.get("engine") in MARKDOWN_ENGINES
    if suffix in SPREADSHEET_SUFFIXES:
        if "rows" not in found and markdown:
            found["rows"] = markdown_table_row_spans(parsed(), spreadsheet_rows(path), sheets=suffix != ".csv")
    elif "headings" not in found and markdown:
        found["headings"] = markdown_heading_spans(parsed())
    segments = parser_metadata.get("transcript_segments")
    if segments and "segments" not in found:
        found["segments"] = segment_spans(parsed(), segments)
    return Layout(spans=layout_from_metadata(found))

"""What a visual says: its visible text and tables, read from its HTML without a browser.

``visual_markdown`` follows ``visualMarkdown`` in the web app
(``frontend/src/conversation/visualText.ts``); both are tested with
``visualText.samples.json`` beside it. The reader builds the elements a
browser builds from the markup models write, end tags left out included, in
one pass whose cost the limits below bound.
"""

from __future__ import annotations

import re
from html import unescape
from html.parser import HTMLParser
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Union
from unicodedata import category

#: Past these a browser is slow to read a page too, and no visual needs them.
MAX_ELEMENTS = 10_000
MAX_DEPTH = 100

MAX_BLOCKS = 200
MAX_ROWS = 200
MAX_CELLS = 20

_VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())
_INLINE = frozenset(
    "a abbr b bdi bdo br cite code em i img kbd mark output q s small span strong sub sup time u var".split()
)
# A browser opens these again in every block that follows, until their end tag comes.
_FORMATTING = frozenset("a b big code em font i nobr s small strike strong tt u".split())
_ENDS_PARAGRAPH = frozenset(
    "address article aside blockquote center dd details dialog dir div dl dt fieldset figcaption figure footer form "
    "h1 h2 h3 h4 h5 h6 header hgroup hr li listing main menu nav ol p pre section summary ul xmp".split()
)
_HEADINGS = frozenset("h1 h2 h3 h4 h5 h6".split())
_SECTIONS = frozenset({"thead", "tbody", "tfoot"})
_CELLS = frozenset({"td", "th"})
_TABLE_PARTS = _SECTIONS | _CELLS | {"tr", "caption", "colgroup", "col"}
# Only table parts belong right inside these; a browser moves anything else to before the table.
_TABLE_ONLY = _SECTIONS | {"table", "tr"}
# An end tag never closes an element outside the nearest of these.
_SCOPE = _CELLS | {"table", "caption", "template", "object", "button"}
_INVISIBLE = frozenset({"script", "style", "template", "noscript", "title"})
# None of these can be in a drawing, so one ends a drawing left open.
_ENDS_DRAWING = frozenset(
    "b blockquote br center code dd div dl dt em h1 h2 h3 h4 h5 h6 hr i img li ol p pre small span strong sub sup "
    "table u ul".split()
)
# The nearest open element a new one ends, and the elements that keep it open.
_SIBLINGS = {
    "li": (frozenset({"li"}), _SCOPE | {"ul", "ol", "menu"}),
    "dt": (frozenset({"dt", "dd"}), _SCOPE | {"dl"}),
    "dd": (frozenset({"dt", "dd"}), _SCOPE | {"dl"}),
    "option": (frozenset({"option"}), _SCOPE | {"select"}),
}


class PageTooComplex(ValueError):
    """The page has more elements, or more of them inside each other, than any visual needs."""


class _Element:
    __slots__ = ("tag", "children", "classes", "is_stat_label", "is_step", "is_time", "is_block", "may_be_name")

    def __init__(self, tag: str, classes: Iterable[str] = (), parents: Sequence["_Element"] = ()) -> None:
        self.tag = tag
        self.children: List[Union[str, _Element]] = []
        self.classes = frozenset(classes)
        self.is_stat_label = tag == "span" and bool(parents) and "stat" in parents[-1].classes
        self.is_step = tag == "li" and bool(parents) and "steps" in parents[-1].classes
        in_step = bool(parents) and parents[-1].is_step
        self.is_time = tag == "small" and in_step
        self.is_block = tag not in _INLINE or self.is_time
        self.may_be_name = tag in ("b", "strong") and (in_step or (bool(parents) and "card" in parents[-1].classes))

    def elements(self) -> Iterator["_Element"]:
        return (child for child in self.children if isinstance(child, _Element))


class _Reader(HTMLParser):
    """Builds the elements of a page. What nobody sees is parsed, but never joins the others."""

    def __init__(self, whole: bool) -> None:
        super().__init__()
        self._whole = whole
        self._invisible = _INVISIBLE if whole else _INVISIBLE | {"svg"}
        self.body = _Element("body")
        self._open = [self.body]
        self._count = 0
        self._unclosed = dict.fromkeys(_FORMATTING, 0)
        self.broken_table = False
        self._charts: List[_Element] = []
        self._wide_cells: set[_Element] = set()

    def handle_starttag(self, tag: str, attrs: List[tuple[str, Optional[str]]]) -> None:
        if tag in ("html", "head", "body"):
            return
        self._count += 1
        if tag in _FORMATTING:
            self._unclosed[tag] += 1
        if self._count > MAX_ELEMENTS or max(len(self._open), sum(self._unclosed.values())) > MAX_DEPTH:
            raise PageTooComplex()
        if tag in _ENDS_DRAWING:
            while self._close({"svg"}, {"foreignobject"}):
                pass
        if tag in _TABLE_PARTS:
            if not self._make_room_in_table(tag):
                self.broken_table |= tag in _CELLS and all(element.tag != "template" for element in self._open)
                return
        elif tag == "table" and self._open[-1].tag in _TABLE_ONLY:
            self._close({"table"})
        else:
            if tag in _ENDS_PARAGRAPH:
                self._close({"p"}, _SCOPE)
            if tag in _SIBLINGS:
                self._close(*_SIBLINGS[tag])
            if tag in _HEADINGS and self._open[-1].tag in _HEADINGS:
                self._close(_HEADINGS)
        values = dict(attrs)
        element = _Element(tag, (values.get("class") or "").split(), self._open)
        if tag in _CELLS and "colspan" in values:
            self._wide_cells.add(element)
        if tag == "table" and "data-chart" in values:
            self._charts.append(element)
        if tag == "br":
            element.children.append(" ")
        if tag == "img":
            element.children.append(values.get("alt") or "")
        if tag == "input" and self._whole:
            element.children.extend(f" {values.get(name) or ''} " for name in ("value", "placeholder"))
        if tag == "small" and any(parent.tag == "caption" for parent in self._open):
            element.children.append(", ")
        if tag not in self._invisible and "hidden" not in values:
            self._add(element, belongs_in_table=tag in _TABLE_PARTS)
        if tag not in _VOID:
            self._open.append(element)

    def handle_startendtag(self, tag: str, attrs: List[tuple[str, Optional[str]]]) -> None:
        # Outside a drawing a browser ignores the slash.
        self.handle_starttag(tag, attrs)
        if any(element.tag == "svg" for element in self._open):
            self._close({tag})

    def handle_endtag(self, tag: str) -> None:
        if self._unclosed.get(tag):
            self._unclosed[tag] -= 1
        if tag == "br":
            self.handle_starttag("br", [])
        elif tag in _TABLE_PARTS:
            self._close({tag}, {"table"})
        elif tag == "table":
            self._close({"table"})
        elif tag in _INLINE:
            self._close({tag}, _SCOPE | _ENDS_PARAGRAPH)
        elif tag in _HEADINGS:
            self._close(_HEADINGS, _SCOPE)
        elif not self._close({tag}, _SCOPE) and tag == "p":
            self._add(_Element("p"))

    def handle_data(self, data: str) -> None:
        in_table = self._open[-1].tag in _TABLE_ONLY
        if data.strip() or not in_table:
            self.broken_table |= in_table
            self._add(data)

    def _add(self, child: Union[str, _Element], belongs_in_table: bool = False) -> None:
        """Put ``child`` in the innermost open element, or before the table it can't be in."""
        if belongs_in_table or self._open[-1].tag not in _TABLE_ONLY:
            siblings = self._open[-1].children
            if isinstance(child, str) and _is_name(siblings, child):
                siblings[-1].is_block = True
            siblings.append(child)
            return
        index = max(i for i, element in enumerate(self._open) if element.tag == "table")
        table, siblings = self._open[index], self._open[index - 1].children
        siblings.insert(len(siblings) - (table in siblings[-1:]), child)

    def _make_room_in_table(self, tag: str) -> bool:
        """End what the new table part ends, and start the row a cell left out. False outside a table."""
        around = {"table"} | (_SECTIONS | {"tr"} if tag in _CELLS else _SECTIONS if tag == "tr" else set())
        for index in range(len(self._open) - 1, 0, -1):
            if self._open[index].tag in around:
                self._close_from(index + 1)
                if tag in _CELLS and self._open[-1].tag != "tr":
                    self.handle_starttag("tr", [])
                return True
        return False

    def _close(self, tags: set[str] | frozenset[str], scope: set[str] | frozenset[str] = frozenset()) -> bool:
        """End the nearest open element in ``tags`` and all in it. False when none is, or one in ``scope`` is nearer."""
        for index in range(len(self._open) - 1, 0, -1):
            if self._open[index].tag in tags:
                self._close_from(index)
                return True
            if self._open[index].tag in scope:
                break
        return False

    def _close_from(self, index: int) -> None:
        for element in self._open[index:]:
            if element.is_stat_label:
                element.children.append(": ")
        del self._open[index:]

    def close(self) -> None:
        # What is left is text, or markup the page ends inside, which a browser drops. The parser's own ``close``
        # would try it again at each "<", which takes minutes in older Python versions.
        rest, self.rawdata = self.rawdata, ""
        if self.cdata_elem or not re.match("<([a-z!?]|/.)", rest, re.IGNORECASE | re.DOTALL):
            self.handle_data(unescape(rest))
        self._close_from(1)
        for rows in map(_rows, self._charts):
            if self._wide_cells.isdisjoint(cell for row in rows for cell in row):
                self.broken_table |= any(len(row) > len(rows[0]) for row in rows)


def _is_name(before: List[Union[str, _Element]], text: str) -> bool:
    """Whether ``text`` starts a new line after the name of a card or a step: "<b>Accepted</b>Payment in 14 days"."""
    name = before[-1] if before else ""
    is_first = len(before) == 1 or (len(before) == 2 and isinstance(before[0], str) and not before[0].strip())
    return (
        is_first and isinstance(name, _Element) and name.may_be_name
        and bool(text[:1].strip()) and not text[0].islower() and category(text[0])[0] != "P"
    )


def _one_line(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _text(element: _Element) -> str:
    return "".join(child if isinstance(child, str) else _text(child) for child in element.children)


def _rows(table: _Element) -> List[List[_Element]]:
    """The cells of a table's rows in the order they are shown: the head's first, the foot's last."""
    parts: Dict[str, List[List[_Element]]] = {"thead": [], "tbody": [], "tfoot": []}
    for part in table.elements():
        rows = [part] if part.tag == "tr" else [row for row in part.elements() if row.tag == "tr"]
        if part.tag == "tr" or part.tag in _SECTIONS:
            parts[part.tag if part.tag in _SECTIONS else "tbody"].extend(
                [cell for cell in row.elements() if cell.tag in _CELLS] for row in rows
            )
    return parts["thead"] + parts["tbody"] + parts["tfoot"]


def _has_value_cell(element: _Element) -> bool:
    return any(child.tag == "td" or _has_value_cell(child) for child in element.elements())


class _Step:
    """A step of a timeline, or a card in one, as one line: "Claim filed (By day 30): To the court."."""

    def __init__(self) -> None:
        self._words: List[str] = []
        self._times: List[str] = []

    def add(self, text: str, is_time: bool = False) -> None:
        (self._times if is_time and len(self._words) < 2 else self._words).append(text)

    def take_line(self) -> str:
        """What was added since the last time, or ''."""
        line, *rest = self._words or [""]
        if time := ", ".join(re.sub(r"^\((.*)\)$", r"\1", time) for time in self._times):
            line = f"{line} ({time})" if line else time
        for index, text in enumerate(rest):
            line += (" " if line[-1] in ".:;!?…。：；！？" else "; " if index else ": ") + text
        self._words, self._times = [], []
        return line


def _read(html: str, whole: bool) -> _Reader:
    reader = _Reader(whole)
    reader.feed(html)
    reader.close()
    return reader


def _blocks(html: str, whole: bool, title: str = "") -> List[Dict[str, Any]]:
    """The blocks of a page: as the web app shows them, or ``whole``, with all it leaves out."""
    reader = _read(html, whole)
    max_blocks, max_rows, max_cells = (None, None, None) if whole else (MAX_BLOCKS, MAX_ROWS, MAX_CELLS)
    blocks: List[Dict[str, Any]] = []
    line: List[str] = []
    steps: List[_Step] = []  # the open one, and the cards open in it
    above: List[str] = []  # the lines a step may join: a heading or the steps before it
    needs_title = bool(title)  # until there is a heading

    def add_text(text: str) -> None:
        if text:
            blocks.append({"kind": "text", "lines": [text]})

    def add_step(text: str) -> None:
        nonlocal above, needs_title
        if needs_title:
            needs_title = False
            heading = [_one_line(title)]
            above = above if blocks else heading
            blocks.insert(0, {"kind": "text", "lines": heading})
        if blocks and blocks[-1].get("lines") is above:
            above.append(text)
        else:
            above = [text]
            blocks.append({"kind": "text", "lines": above})

    def end_line(is_time: bool = False) -> None:
        text = _one_line("".join(line))
        line.clear()
        if steps and text:
            steps[-1].add(text, is_time)
        else:
            add_text(text)

    def walk(node: Union[str, _Element]) -> None:
        nonlocal above, needs_title
        if max_blocks and len(blocks) >= max_blocks:
            return
        if isinstance(node, str):
            line.append(node)
        elif node.tag == "table":
            end_line()
            if not whole and not _has_value_cell(node):
                return
            for step in steps:
                if text := step.take_line():
                    add_step(text)
            caption = next((part for part in node.elements() if part.tag == "caption"), None)
            if caption:
                add_text(_one_line(_text(caption)).replace(" ,", ","))
            rows = [
                [{"text": _one_line(_text(cell)), "head": cell.tag == "th"} for cell in row[:max_cells]]
                for row in _rows(node)[:max_rows]
            ]
            blocks.append({"kind": "table", "rows": rows})
        else:
            is_line = node.is_step or (bool(steps) and "card" in node.classes)
            if node.is_block or (steps and node.tag == "br"):
                end_line()
            if is_line:
                steps.append(_Step())
            count = len(blocks)
            for child in node.children:
                walk(child)
            if node.is_block:
                end_line(node.is_time)
            if is_line and (text := steps.pop().take_line()):
                (steps[-1].add if steps else add_step)(text)
            if node.tag in _HEADINGS and len(blocks) > count:
                above = blocks[-1].get("lines", above)
                needs_title = False

    walk(reader.body)
    end_line()
    return [
        {"kind": "text", "text": "\n".join(block["lines"][:max_rows])} if "lines" in block else block
        for block in blocks[:max_blocks]
    ]


def visual_blocks(html: str, title: str = "") -> List[Dict[str, Any]]:
    """The page as text and tables, in the web app's ``VisualBlock`` shape.

    Args:
        html: The page.
        title: The visual's title. It comes first when the page has a timeline (``class="steps"``) without a heading
            above it.

    Returns:
        ``{"kind": "text", "text"}`` and ``{"kind": "table", "rows": [[{"text", "head"}]]}``, cut to the ``MAX_``
        numbers. A timeline is one text: the title or heading right above it, and a line for each step. A table
        without a value cell, which a script would fill, is left out.

    Raises:
        PageTooComplex: When the page is past ``MAX_ELEMENTS`` or ``MAX_DEPTH``.
    """
    return _blocks(html, whole=False, title=title)


#: A pair of these signs makes what is between them italic, bold or crossed out; "3 * 4", "Fee*, VAT*", "a_b" and
#: "~5-~10" stay.
_PAIRS = {
    "*": r"(\*[^\s*,]|(?<![a-zA-Z0-9])\*,).*\*",
    "_": r"(?<![a-zA-Z0-9_])_+[^\s_].*_",
    "~": r"~[^\s~]([^~]*[^\s~])?~(?<![-–/]~(?=[0-9]))",
}


def _plain_text(text: str) -> str:
    """A visual's text as Markdown that reads the same.

    The text is a stranger's: it must not become a picture, a link or markup where the Markdown is shown. An address
    is code, as a program links one even when it is escaped.
    """
    signs = "".join(sign for sign, pair in _PAIRS.items() if re.search(pair, text, re.DOTALL))
    markup = re.compile(rf"[\\`[{signs}]|<(?=[a-z/!?])|&(?=#?[a-z0-9]+;)", re.IGNORECASE)

    def escape(match: re.Match[str]) -> str:
        word = match[0]
        if re.search(r"://|www\.|@.", word, re.IGNORECASE):
            return f"`{word.replace('`', '%60').replace('|', '%7C')}`"
        return markup.sub(r"\\\g<0>", word)

    return re.sub(r"[^ \n]+", escape, text)


def text_markdown(text: str) -> str:
    """Lines of a visual's text as Markdown: no heading, list or quote, and no start of a stretch of code.

    Nor signs that would make a rule, or a heading or a table of the line above. A list would count "3. May" and
    "17. May" as 3 and 4.
    """
    start = r"^([0-9]{1,9}(?=[.)]( |$))|(?=#+( |$)|[-+*]( |$)|>|~~~|[-=:|_* ]+$))"
    # Two spaces at its end keep a line apart from the next one, and a reader of the plain text sees none.
    return re.sub(start, r"\1\\", _plain_text(text), flags=re.MULTILINE).replace("\n", "  \n")


def visual_markdown(html: str, title: str = "") -> str:
    """The page as Markdown: ``visual_blocks``, its tables as Markdown tables.

    Args:
        html: The page.
        title: The visual's title.

    Raises:
        PageTooComplex: When the page is past ``MAX_ELEMENTS`` or ``MAX_DEPTH``.
    """
    parts: List[str] = []
    for block in visual_blocks(html, title):
        if block["kind"] == "text":
            parts.append(text_markdown(block["text"]))
        elif rows := [row for row in block["rows"] if row]:
            # Cells past the first row's last one would be dropped.
            width = max(map(len, rows))
            cells = [[_plain_text(cell["text"]).replace("|", "\\|") for cell in row] for row in rows]
            lines = [f"| {' | '.join(row + [''] * (width - len(row)))} |" for row in cells]
            parts.append("\n".join([lines[0], "|" + " --- |" * width, *lines[1:]]))
    return "\n\n".join(parts)


def visual_text(html: str) -> str:
    """All text a person sees in the page, a line for each block and table row; nothing is cut.

    Unlike ``visual_blocks`` it has the labels of a drawing, the headings of an empty table and the words in a
    field too.

    Args:
        html: The page.

    Returns:
        The text, the cells of a row separated by ``|``.

    Raises:
        PageTooComplex: When the page is past ``MAX_ELEMENTS`` or ``MAX_DEPTH``.
    """
    lines: List[str] = []
    for block in _blocks(html, whole=True):
        if block["kind"] == "text":
            lines.append(block["text"])
        else:
            lines.extend(" | ".join(cell["text"] for cell in row) for row in block["rows"])
    return "\n".join(lines)


def has_broken_table(html: str) -> bool:
    """Whether a table has text in none of its cells, cells are in no table, or a chart's row has more than the first.

    A browser moves such text to before the table, so the row loses a name or a number, or its numbers move to other
    names. Of a cell in no table it keeps only the text, and all cells run together. A chart has no place for a cell
    without a heading.

    Args:
        html: The page.

    Raises:
        PageTooComplex: When the page is past ``MAX_ELEMENTS`` or ``MAX_DEPTH``.
    """
    return _read(html, whole=True).broken_table

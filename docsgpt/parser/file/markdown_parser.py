"""Markdown parser.

Contains parser for md files.

"""
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from docsgpt.parser.chunk_locators import LAYOUT_KEY, PARSED_TEXT_JOINER, section_spans
from docsgpt.parser.file.base_parser import BaseParser
from docsgpt.parser.tokenization import count_tokens_windowed

# Only these names count as tags, so prose like "x < 10" or "List<String>" survives.
_HTML_TAG_NAMES = """
    a abbr address area article aside audio b base bdi bdo blockquote body br button canvas caption
    center cite code col colgroup data datalist dd del details dfn dialog div dl dt em embed
    fieldset figcaption figure font footer form h1 h2 h3 h4 h5 h6 head header hgroup hr html i
    iframe img input ins kbd label legend li link main map mark menu meta meter nav noscript object
    ol optgroup option output p param picture pre progress q rp rt ruby s samp script search
    section select slot small source span strike strong style sub summary sup svg table tbody td
    template textarea tfoot th thead time title tr track tt u ul var video wbr
""".split()
_HTML_TAG_PATTERN = "|".join(_HTML_TAG_NAMES)
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_HTML_TAG_LOWERCASE = re.compile(r"</?(?:%s)(?=[\s/>])[^<>]*>" % _HTML_TAG_PATTERN)
# Tag-shapes inside an <svg> are all markup, so strip them there rather than
# listing names like "path" globally, where they would eat prose placeholders.
_SVG_ELEMENT = re.compile(r"<svg(?=[\s/>])[^<>]*>.*?</svg\s*>", re.DOTALL | re.IGNORECASE)
_ANY_TAG = re.compile(r"<[^<>]*>")
# Case only has to match for a bare tag, where <BR> cannot be told from
# Array<Map>. Attributes or a trailing slash mark it as markup either way.
_HTML_TAG_ANY_CASE = re.compile(
    r"</?(?:%s)(?:\s+[^\s<>][^<>]*|\s*/)>" % _HTML_TAG_PATTERN,
    re.IGNORECASE,
)
# A bare tag is markup when the same name closes somewhere in the text, however
# it nests. Collected first, since removing pairs one at a time would orphan the
# opening tag of any nested pair.
_HTML_BARE_TAG = re.compile(r"</?(%s)\s*>" % _HTML_TAG_PATTERN, re.IGNORECASE)
_HTML_CLOSING_TAG = re.compile(r"</(%s)\s*>" % _HTML_TAG_PATTERN, re.IGNORECASE)


def _strip_html(text: str) -> str:
    """Remove inline SVG markup, known HTML tags and HTML comments from text.

    Comments go first, so a tag commented out cannot make a generic argument of
    the same name look like markup.
    """
    text = _HTML_COMMENT.sub("", text)
    text = _SVG_ELEMENT.sub(lambda match: _ANY_TAG.sub("", match.group(0)), text)
    text = _HTML_TAG_ANY_CASE.sub("", text)
    closed = {match.group(1).lower() for match in _HTML_CLOSING_TAG.finditer(text)}
    if closed:
        text = _HTML_BARE_TAG.sub(
            lambda match: "" if match.group(1).lower() in closed else match.group(0), text
        )
    return _HTML_TAG_LOWERCASE.sub("", text)


# A fenced code block opens with three or more backticks or tildes, indented by
# at most three spaces (CommonMark). Backtick info strings cannot hold backticks.
_FENCE_OPEN = re.compile(r"^ {0,3}(?:(`{3,})[^`]*|(~{3,}).*)$")
_FENCE_CLOSE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t\r]*$")


# The leading hashes and an optional closing run of hashes (CommonMark ATX) are not part of the title.
# A closing run follows a space or tab, so "C#" keeps its "#".
_ATX_MARKS = re.compile(r"^#+|[ \t]#+[ \t\r]*$")


def _header_text(line: str) -> str:
    """Return the title of a heading line, keeping any "#" inside it (C#, [#anchor])."""
    return _ATX_MARKS.sub("", line).strip()


_LINK = re.compile(r"\[(.*?)\]\((.*?)\)")
_BACKTICKS = re.compile(r"`+")
_NOT_NEWLINE = re.compile(r"[^\n]")
_INDENTED = re.compile(r"^(?: {4}| {0,3}\t)")
_LIST_ITEM = re.compile(r"^ {0,3}(?:[-*+]|\d{1,9}[.)])[ \t]")
# What may stand before a fence inside a list item or a block quote.
_CONTAINER_PREFIX = re.compile(r"^(?:[ \t>]|(?:[-*+]|\d{1,9}[.)])[ \t]+)*")


def _mask_inline_code(paragraph: str) -> str:
    """Blank out the inline code of one paragraph, keeping its length and line breaks.

    As in CommonMark, a code span runs from a run of backticks to the next run
    of the same length. A run without a partner is literal text.
    """
    runs = list(_BACKTICKS.finditer(paragraph))
    partner: Dict[int, int] = {}
    last_of_length: Dict[int, int] = {}
    for index in range(len(runs) - 1, -1, -1):
        length = len(runs[index].group())
        if length in last_of_length:
            partner[index] = last_of_length[length]
        last_of_length[length] = index

    out: List[str] = []
    position = index = 0
    while index < len(runs):
        start = runs[index].start()
        if index not in partner or paragraph[start - 1:start] == "\\":
            index += 1
            continue
        end = runs[partner[index]].end()
        out += [paragraph[position:start], _NOT_NEWLINE.sub(" ", paragraph[start:end])]
        position = end
        index = partner[index] + 1
    return "".join(out) + paragraph[position:]


def _mask_code(text: str) -> str:
    """Blank out code in Markdown, so a pattern meant for prose cannot match inside it.

    Covers fenced blocks (also in list items and block quotes), indented blocks
    and inline code. An indented line under a list item is read as the item's
    text, because that is where a list continues its paragraphs.

    Args:
        text: The Markdown.

    Returns:
        The text with each character of code replaced by a space. Its length
        and line breaks are unchanged, so offsets match the original.
    """
    out: List[str] = []
    paragraph: List[str] = []
    open_fence: Optional[str] = None
    # Whether the open fence stands inside a list item or a block quote.
    nested = False
    in_list = False
    # An indented block cannot interrupt a paragraph: it needs a blank line, or code, before it.
    may_indent = True

    def flush() -> None:
        if paragraph:
            out.append(_mask_inline_code("\n".join(paragraph)))
            paragraph.clear()

    for line in text.split("\n"):
        blank = not line.strip()
        if open_fence is not None and nested and not blank and line[0] not in " \t>":
            # The list item or quote ended, and an unclosed fence ends with it.
            open_fence = None
        was_fenced = open_fence is not None
        if was_fenced:
            open_fence = MarkdownParser._next_fence_state(line.lstrip(" \t>") if nested else line, open_fence)
        else:
            if not blank and _LIST_ITEM.match(line):
                in_list = True
            elif not blank and may_indent and not line[0].isspace():
                in_list = False
            if not in_list and may_indent and not blank and _INDENTED.match(line):
                flush()
                out.append(" " * len(line))
                continue
            prefix = _CONTAINER_PREFIX.match(line).group()
            open_fence = MarkdownParser._next_fence_state(line[len(prefix):], None)
            nested = len(prefix) > 3 or bool(prefix.strip())
        if was_fenced or open_fence is not None:
            flush()
            out.append(" " * len(line))
            may_indent = True
        elif blank:
            flush()
            out.append(line)
            may_indent = True
        else:
            paragraph.append(line)
            may_indent = False
    flush()
    return "\n".join(out)


class MarkdownParser(BaseParser):
    """Markdown parser.

    Extract text from markdown files.
    Returns dictionary with keys as headers and values as the text between headers.

    """

    def __init__(
            self,
            *args: Any,
            remove_hyperlinks: bool = True,
            remove_images: bool = True,
            max_tokens: int = 2048,
            # remove_tables: bool = True,
            **kwargs: Any,
    ) -> None:
        """Init params."""
        super().__init__(*args, **kwargs)
        self._remove_hyperlinks = remove_hyperlinks
        self._remove_images = remove_images
        self._max_tokens = max_tokens
        # self._remove_tables = remove_tables

    def tups_chunk_append(self, tups: List[Tuple[Optional[str], str]], current_header: Optional[str],
                          current_text: str):
        """Append to tups chunk."""
        num_tokens = count_tokens_windowed(current_text)
        if num_tokens > self._max_tokens:
            chunks = [current_text[i:i + self._max_tokens] for i in range(0, len(current_text), self._max_tokens)]
            for chunk in chunks:
                tups.append((current_header, chunk))
        else:
            tups.append((current_header, current_text))
        return tups

    def markdown_to_tups(self, markdown_text: str) -> List[Tuple[Optional[str], str]]:
        """Convert a markdown file to a dictionary.

        The keys are the headers and the values are the text under each header.

        """
        return self.markdown_to_sections(markdown_text)[0]

    def markdown_to_sections(
        self, markdown_text: str,
    ) -> Tuple[List[Tuple[Optional[str], str]], List[List[str]]]:
        """Split Markdown into ``(header, text)`` sections and each section's heading path.

        Args:
            markdown_text: The Markdown.

        Returns:
            ``(tups, paths)``: the sections as ``markdown_to_tups`` gives them,
            and per section the headings it sits under, outermost first
            (``[]`` for text before the first heading).
        """
        markdown_tups: List[Tuple[Optional[str], str]] = []
        paths: List[List[str]] = []
        lines = markdown_text.split("\n")

        current_header = None
        current_text = ""
        # Headings open above the current line: (level, title).
        stack: List[Tuple[int, str]] = []
        current_path: List[str] = []
        # Marker of the open fenced code block, or None outside a code block.
        open_fence: Optional[str] = None

        def append(header: Optional[str], text: str) -> None:
            nonlocal markdown_tups
            before = len(markdown_tups)
            markdown_tups = self.tups_chunk_append(markdown_tups, header, text)
            paths.extend([list(current_path)] * (len(markdown_tups) - before))

        for line in lines:
            # A "#" line inside a fenced code block is code (a shell comment, say), not a heading.
            in_code_block = open_fence is not None
            open_fence = self._next_fence_state(line, open_fence)
            header_match = None if in_code_block else re.match(r"^#+\s", line)
            if header_match:
                # An empty section contributes no tuple, but the header still
                # advances: a body after a header chain belongs to the last one.
                if current_header is not None and current_text:
                    append(current_header, current_text)
                elif current_header is None and current_text.strip():
                    # Text before the first heading is a section of its own, without a header.
                    append(None, current_text)

                current_header = line
                current_text = ""
                level = len(header_match.group(0).strip())
                while stack and stack[-1][0] >= level:
                    stack.pop()
                stack.append((level, re.sub(r"#", "", line).strip()))
                current_path = [title for _, title in stack if title]
            else:
                current_text += line + "\n"
        if current_header is None:
            # Trailing line breaks end the document. Internal breaks stay in each chunk.
            current_text = current_text.rstrip("\n")
        append(current_header, current_text)

        if current_header is not None:
            markdown_tups = [
                (None if key is None else _header_text(key), _strip_html(value))
                for key, value in markdown_tups
            ]

        return markdown_tups, paths

    @staticmethod
    def _next_fence_state(line: str, open_fence: Optional[str]) -> Optional[str]:
        """Track whether the parser is inside a fenced code block.

        Args:
            line: A single line of markdown, without the trailing newline.
            open_fence: The marker of the currently open fence, or None.

        Returns:
            The marker of the fence that is open after this line, or None.
        """
        if open_fence is None:
            match = _FENCE_OPEN.match(line)
            return (match.group(1) or match.group(2)) if match else None
        close = _FENCE_CLOSE.match(line)
        # A fence is closed by the same character, repeated at least as many times.
        if close and close.group(1)[0] == open_fence[0] and len(close.group(1)) >= len(open_fence):
            return None
        return open_fence

    def remove_images(self, content: str) -> str:
        """Get a dictionary of a markdown file from its path."""
        pattern = r"!{1}\[\[(.*)\]\]"
        content = re.sub(pattern, "", content)
        return content

    # def remove_tables(self, content: str) -> List[List[str]]:
    #     """Convert markdown tables to nested lists."""
    #     table_rows_pattern = r"((\r?\n){2}|^)([^\r\n]*\|[^\r\n]*(\r?\n)?)+(?=(\r?\n){2}|$)"
    #     table_cells_pattern = r"([^\|\r\n]*)\|"
    #
    #     table_rows = re.findall(table_rows_pattern, content, re.MULTILINE)
    #     table_lists = []
    #     for row in table_rows:
    #         cells = re.findall(table_cells_pattern, row[2])
    #         cells = [cell.strip() for cell in cells if cell.strip()]
    #         table_lists.append(cells)
    #     return str(table_lists)

    def remove_hyperlinks(self, content: str) -> str:
        """Replace each link with its label, leaving code as it is written.

        Code such as ``handlers[name](event)`` has the shape of a link, so links
        are looked for in a copy with the code blanked out.

        Args:
            content: The Markdown.

        Returns:
            The Markdown with link targets removed from its prose.
        """
        if "](" not in content:
            return content
        out: List[str] = []
        position = 0
        for match in _LINK.finditer(_mask_code(content)):
            out += [content[position:match.start()], content[match.start(1):match.end(1)]]
            position = match.end()
        return "".join(out) + content[position:]

    def _init_parser(self) -> Dict:
        """Initialize the parser with the config."""
        return {}

    def _read_content(self, filepath: Path, errors: str) -> str:
        with open(filepath, "r", encoding="utf-8", errors=errors) as f:
            content = f.read()
        if self._remove_hyperlinks:
            content = self.remove_hyperlinks(content)
        if self._remove_images:
            content = self.remove_images(content)
        # if self._remove_tables:
        #     content = self.remove_tables(content)
        return content

    def parse_tups(
            self, filepath: Path, errors: str = "ignore"
    ) -> List[Tuple[Optional[str], str]]:
        """Parse file into tuples."""
        return self.markdown_to_tups(self._read_content(filepath, errors))

    def parse_file(
            self, filepath: Path, errors: str = "ignore"
    ) -> Union[str, List[str]]:
        """Parse file into its sections, noting each one's heading path for ``get_file_metadata``."""
        self._last_layout = None
        tups, paths = self.markdown_to_sections(self._read_content(filepath, errors))
        results = []
        # TODO: don't include headers right now
        for header, value in tups:
            if header is None:
                results.append(value)
            else:
                results.append(f"\n\n{header}\n{value}")
        spans = section_spans(results, paths, PARSED_TEXT_JOINER)
        self._last_layout = (Path(filepath), {"headings": spans})
        return results

    def get_file_metadata(self, file: Path) -> Dict:
        """The heading path of each section of the file just parsed (in the parsed text's offsets)."""
        last = getattr(self, "_last_layout", None)
        return {LAYOUT_KEY: last[1]} if last is not None and last[0] == Path(file) else {}

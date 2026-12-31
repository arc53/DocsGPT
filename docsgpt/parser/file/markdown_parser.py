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
_HTML_TAG_LOWERCASE = re.compile(r"</?(?:%s)(?=[\s/>])[^<>]*>" % _HTML_TAG_PATTERN)
# Tag-shapes inside an <svg> are all markup, so strip them there rather than
# listing names like "path" globally, where they would eat prose placeholders.
_SVG_OPEN_TAG = re.compile(r"<svg(?=[\s/>])[^<>]*>", re.IGNORECASE)
_SVG_CLOSING_TAG = re.compile(r"</svg\s*>", re.IGNORECASE)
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


# A fenced code block opens with three or more backticks or tildes, indented by
# at most three spaces (CommonMark). Backtick info strings cannot hold backticks.
_FENCE_OPEN = re.compile(r"^ {0,3}(?:(`{3,})[^`]*|(~{3,}).*)$")
_FENCE_CLOSE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t\r]*$")
_BLANK_LINE = re.compile(r"\r?\n[ \t]*\r?\n")


def _is_escaped(text: str, index: int) -> bool:
    """Return whether the character at ``index`` has an odd backslash prefix."""
    backslashes = 0
    index -= 1
    while index >= 0 and text[index] == "\\":
        backslashes += 1
        index -= 1
    return backslashes % 2 == 1


def _closing_delimiter(
    text: str,
    start: int,
    opening: str,
    closing: str,
    end: int,
) -> Optional[int]:
    """Find a balanced closing delimiter, ignoring escaped delimiters."""
    depth = 0
    for index in range(start, end):
        char = text[index]
        if char not in {opening, closing} or _is_escaped(text, index):
            continue
        if char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if depth == 0:
                return index
    return None


def _closing_inline_destination(text: str, start: int, end: int) -> Optional[int]:
    """Find the end of an inline image destination and optional title."""
    depth = 0
    quote: Optional[str] = None
    in_angle_destination = False
    for index in range(start, end):
        char = text[index]
        if char not in {'"', "'", "<", ">", "(", ")"} or _is_escaped(text, index):
            continue
        if quote is not None:
            if char == quote:
                quote = None
            continue
        if in_angle_destination:
            if char == ">":
                in_angle_destination = False
            continue
        if char in {'"', "'"} and depth == 1 and index > start and text[index - 1].isspace():
            quote = char
        elif char == "<" and depth == 1:
            in_angle_destination = True
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index
    return None


def _remove_markdown_images(content: str) -> str:
    """Remove unescaped inline, reference, shortcut and Obsidian image syntax."""
    cleaned: List[str] = []
    cursor = 0
    search_from = 0

    while True:
        image_start = content.find("![", search_from)
        if image_start == -1:
            cleaned.append(content[cursor:])
            break
        if _is_escaped(content, image_start):
            search_from = image_start + 2
            continue

        paragraph_break = _BLANK_LINE.search(content, image_start)
        paragraph_end = paragraph_break.start() if paragraph_break else len(content)
        alt_end = _closing_delimiter(
            content, image_start + 1, "[", "]", paragraph_end
        )
        if alt_end is None:
            search_from = image_start + 2
            continue

        image_end = alt_end + 1
        if image_end < len(content) and content[image_end] == "(":
            destination_end = _closing_inline_destination(
                content, image_end, paragraph_end
            )
            if destination_end is None:
                search_from = image_end + 1
                continue
            image_end = destination_end + 1
        elif image_end < len(content) and content[image_end] == "[":
            reference_end = _closing_delimiter(
                content, image_end, "[", "]", paragraph_end
            )
            if reference_end is None:
                search_from = image_end + 1
                continue
            image_end = reference_end + 1

        cleaned.append(content[cursor:image_start])
        cursor = image_end
        search_from = image_end

    return "".join(cleaned)

_COMMENT_OR_BACKTICK = re.compile(r"<!--|`+")
_BACKTICK_RUN = re.compile(r"`+")
_FENCE_PREFIX = re.compile(r"^ {0,3}(?:`{3,}|~{3,})")

# The leading hashes and an optional closing run of hashes (CommonMark ATX) are not part of the title.
# A closing run follows a space or tab, so "C#" keeps its "#".
_ATX_MARKS = re.compile(r"^#+|[ \t]#+[ \t\r]*$")


def _header_text(line: str) -> str:
    """Return the title of a heading line, keeping any "#" inside it (C#, [#anchor])."""
    return _ATX_MARKS.sub("", line).strip()


def _inline_code_span_ends(text: str) -> Dict[int, int]:
    """Index the next equal-length backtick run without rescanning suffixes.

    Code spans may span lines but cannot span a paragraph break or a block
    fence or heading. Mixed-length runs inside a span are literal content.
    """
    ends: Dict[int, int] = {}
    previous: Dict[int, int] = {}
    offset = 0
    for line in text.split("\n"):
        heading = re.match(r"^#+\s", line)
        if not line.strip() or _FENCE_OPEN.match(line.rstrip("\r")):
            previous.clear()
        else:
            if heading:
                previous.clear()
            for match in _BACKTICK_RUN.finditer(line):
                length = match.end() - match.start()
                if length in previous:
                    ends[previous[length]] = offset + match.end()
                previous[length] = offset + match.start()
            if heading:
                previous.clear()
        offset += len(line) + 1
    return ends


def _strip_comments(text: str) -> str:
    """Remove complete prose comments while preserving code examples.

    Track fences on retained logical lines: a removed comment can join
    physical lines or expose an opening fence. Match inline code delimiters
    by run length before stripping comments. Searches move forward; an
    unmatched comment opener leaves the remaining suffix unchanged.
    """
    if "<!--" not in text:
        return text

    code_ends = _inline_code_span_ends(text) if "`" in text else {}
    out: List[str] = []
    retained: List[str] = []
    retained_prefix = ""
    fence_checked = False
    open_fence: Optional[str] = None
    pos = 0

    def retain(fragment: str) -> None:
        nonlocal retained_prefix
        retained.append(fragment)
        if len(retained_prefix) < 6:
            retained_prefix = (retained_prefix + fragment[:6])[:6]

    while pos < len(text):
        newline = text.find("\n", pos)
        end = len(text) if newline == -1 else newline + 1

        if open_fence is not None:
            line = text[pos:end]
            out.append(line)
            open_fence = MarkdownParser._next_fence_state(line.rstrip("\r\n"), open_fence)
            pos = end
            continue

        while pos < end:
            # Test the retained logical prefix, not only the current physical
            # line. Probe at most once per logical line to avoid rescanning
            # long lines with many adjacent comments.
            prefix = retained_prefix + text[pos:min(pos + 6, end)]
            if not fence_checked and _FENCE_PREFIX.match(prefix):
                fence_checked = True
                line = "".join(retained) + text[pos:end]
                if MarkdownParser._next_fence_state(line.rstrip("\r\n"), None):
                    retain(text[pos:end])
                    pos = end
                    break

            token = _COMMENT_OR_BACKTICK.search(text, pos, end)
            if token is None:
                retain(text[pos:end])
                pos = end
                break

            if token.group().startswith("`"):
                # An escaped backtick cannot open a code span. Backslashes
                # inside matched spans are literal, so the closer needs no
                # escape check.
                start = token.start()
                escape = start
                while escape > 0 and text[escape - 1] == "\\":
                    escape -= 1
                close = code_ends.get(start)
                if close is not None and (start - escape) % 2 == 0:
                    retain(text[pos:close])
                    pos = close
                else:
                    retain(text[pos:token.end()])
                    pos = token.end()
                continue

            closer = text.find("-->", token.end())
            if closer == -1:
                return "".join(out + retained) + text[pos:]
            if token.start() > pos:
                retain(text[pos:token.start()])
            pos = closer + 3

        # Comments or code spans can consume physical newlines. Continue from
        # their end without losing the prefix of the retained logical line.
        if pos > end:
            continue
        line = "".join(retained)
        out.append(line)
        open_fence = MarkdownParser._next_fence_state(line.rstrip("\r\n"), None)
        retained.clear()
        retained_prefix = ""
        fence_checked = False

    return "".join(out + retained)


def _strip_svg_tags(text: str) -> str:
    """Strip tags inside complete ``<svg>...</svg>`` blocks in a single forward pass."""
    pos = 0
    out: List[str] = []
    while (opener := _SVG_OPEN_TAG.search(text, pos)) is not None:
        closer = _SVG_CLOSING_TAG.search(text, opener.end())
        if closer is None:
            break
        out.append(text[pos : opener.start()])
        out.append(_ANY_TAG.sub("", text[opener.start() : closer.end()]))
        pos = closer.end()
    if pos == 0:
        return text
    out.append(text[pos:])
    return "".join(out)


def _strip_html_outside_fences(text: str) -> str:
    """Strip prose tags using closing tags from the entire section.

    Args:
        text: A Markdown section after comment removal.

    Returns:
        The cleaned section, preserving code and ignoring tags in examples
        when deciding whether a bare tag like Array<Map> is markup.
    """
    parts: List[str] = []
    prose: List[str] = []
    prose_indices: List[int] = []
    closed = set()
    open_fence: Optional[str] = None

    def flush_prose() -> None:
        if not prose:
            return
        run = _strip_svg_tags("".join(prose))
        run = _HTML_TAG_ANY_CASE.sub("", run)
        closed.update(match.group(1).lower() for match in _HTML_CLOSING_TAG.finditer(run))
        prose_indices.append(len(parts))
        parts.append(run)
        prose.clear()

    for line in text.splitlines(keepends=True):
        was_fenced = open_fence is not None
        open_fence = MarkdownParser._next_fence_state(line.rstrip("\r\n"), open_fence)
        if was_fenced or open_fence is not None:
            flush_prose()
            parts.append(line)
        else:
            prose.append(line)
    flush_prose()

    for i in prose_indices:
        if closed:
            parts[i] = _HTML_BARE_TAG.sub(
                lambda match: "" if match.group(1).lower() in closed else match.group(0), parts[i]
            )
        parts[i] = _HTML_TAG_LOWERCASE.sub("", parts[i])
    return "".join(parts)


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
        lines = _strip_comments(markdown_text).split("\n")

        current_header = None
        current_text = ""
        # Headings open above the current line: (level, title).
        stack: List[Tuple[int, str]] = []
        current_path: List[str] = []
        # Marker of the open fenced code block, or None outside a code block.
        open_fence: Optional[str] = None

        def append(header: Optional[str], text: str) -> None:
            nonlocal markdown_tups
            cleaned_header = None if header is None else _header_text(header)
            cleaned_text = _strip_html_outside_fences(text)
            before = len(markdown_tups)
            markdown_tups = self.tups_chunk_append(markdown_tups, cleaned_header, cleaned_text)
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
        """Remove supported Markdown image syntax while preserving escaped images."""
        return _remove_markdown_images(content)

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
        """Remove ordinary link destinations while keeping labels and images."""
        pattern = r"(?<!!)\[(.*?)\]\((.*?)\)"
        content = re.sub(pattern, r"\1", content)
        return content

    def _init_parser(self) -> Dict:
        """Initialize the parser with the config."""
        return {}

    def _read_content(self, filepath: Path, errors: str) -> str:
        with open(filepath, "r", encoding="utf-8", errors=errors) as f:
            content = f.read()
        if self._remove_images:
            content = self.remove_images(content)
        if self._remove_hyperlinks:
            content = self.remove_hyperlinks(content)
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

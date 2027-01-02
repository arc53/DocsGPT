"""reStructuredText parser.

Contains parser for md files.

"""
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from docsgpt.parser.chunk_locators import LAYOUT_KEY, PARSED_TEXT_JOINER, section_spans
from docsgpt.parser.file.base_parser import BaseParser

# A role name, with its domain if it has one: "ref", "py:func", "my-role".
_ROLE_NAME = r"\w+(?:[-+.:]\w+)*"
# The marker of an interpreted text role touches the backticks of its text
# (:ref:`x` or `x`:ref:). One standing on its own between spaces goes too.
# Anything else between two colons is content: 12:30:45, host:8080:80, a::b::c.
_ROLE_MARKER = re.compile(
    rf"(?<![\w:]):{_ROLE_NAME}:(?=`)"
    rf"|(?<=[^`]`):{_ROLE_NAME}:(?![\w:])"
    r"|(?<!\S):[^\W\d]\w*:(?!\S)"
)


class RstParser(BaseParser):
    """reStructuredText parser.

    Extract text from .rst files.
    Returns dictionary with keys as headers and values as the text between headers.

    """

    def __init__(
            self,
            *args: Any,
            remove_hyperlinks: bool = True,
            remove_images: bool = True,
            remove_table_excess: bool = True,
            remove_interpreters: bool = True,
            remove_directives: bool = True,
            remove_whitespaces_excess: bool = True,
            remove_characters_excess: bool = True,
            **kwargs: Any,
    ) -> None:
        """Init params."""
        super().__init__(*args, **kwargs)
        self._remove_hyperlinks = remove_hyperlinks
        self._remove_images = remove_images
        self._remove_table_excess = remove_table_excess
        self._remove_interpreters = remove_interpreters
        self._remove_directives = remove_directives
        self._remove_whitespaces_excess = remove_whitespaces_excess
        self._remove_characters_excess = remove_characters_excess

    def rst_to_tups(self, rst_text: str) -> List[Tuple[Optional[str], str]]:
        """Convert a reStructuredText file to a dictionary.

        The keys are the headers and the values are the text under each header.

        """
        return self.rst_to_sections(rst_text)[0]

    def rst_to_sections(self, rst_text: str) -> Tuple[List[Tuple[Optional[str], str]], List[List[str]]]:
        """Split reStructuredText into ``(header, text)`` sections and each section's heading path.

        A title's level is the order in which its adornment style (the
        character, and whether it has an overline) first appears, as docutils
        reads it.

        Args:
            rst_text: The reStructuredText.

        Returns:
            ``(tups, paths)``: the sections as ``rst_to_tups`` gives them, and
            per section the titles it sits under, outermost first.
        """
        rst_tups: List[Tuple[Optional[str], str]] = []
        paths: List[List[str]] = []
        lines = rst_text.split("\n")

        current_header = None
        current_text = ""
        styles: List[Tuple[str, bool]] = []
        stack: List[Tuple[int, str]] = []
        current_path: List[str] = []

        for i, line in enumerate(lines):
            header_match = re.match(r"^[^\S\n]*[-=]+[^\S\n]*$", line)
            title_line = lines[i - 1] if header_match and i > 0 else ""
            title_len = len(title_line.strip())
            underline_len = len(header_match.group().strip()) if header_match else 0
            # A line of dashes/equals is a real section underline if the
            # line above it is an actual title (non-blank -- a heading
            # cannot have an empty title, so a blank line never counts,
            # even though its stripped length of 0 would otherwise satisfy
            # the length checks below) AND that underline is either at
            # least as long as the title (the common case), OR merely too
            # short for that title but still at least 4 characters:
            # docutils still parses this as a heading (emitting only a
            # "Title underline too short" warning, not rejecting it), so a
            # 4+ character underline under a longer title is still a real
            # section title, not ordinary text.
            if header_match and i > 0 and title_len > 0 and (
                    underline_len >= title_len or underline_len >= 4):
                # Strip the header's own title line back out of the text
                # accumulated so far, whether that text belongs to a
                # previous section (current_header is set) or is preamble
                # before the document's first header (current_header is
                # still None). Previously this whole block was skipped
                # whenever current_header was None, which silently
                # discarded any preamble text preceding the first header.
                overlined = False
                if current_text.endswith(lines[i - 1] + "\n"):
                    # removes the next heading from current Document
                    current_text = current_text[:len(current_text) - len(lines[i - 1] + "\n")]
                    # An overline-style title (====\nTitle\n====) has a
                    # second adornment line directly above the title line
                    # we just removed. That line is decoration, not real
                    # preamble content, so strip it too when present -- but
                    # only when i >= 2, since lines[i - 2] is meaningless
                    # (wraps to the document's last line) for a header this
                    # close to the start of the document.
                    if i >= 2:
                        overline_candidate = lines[i - 2]
                        # reStructuredText requires an overline to match its
                        # underline exactly (same character, same length).
                        # A different adornment line (e.g. a "----" divider
                        # above a "=====" underline) is ordinary content and
                        # must stay in the preamble.
                        if (overline_candidate.strip() == header_match.group().strip()
                                and current_text.endswith(overline_candidate + "\n")):
                            current_text = current_text[:len(current_text) - len(overline_candidate + "\n")]
                            overlined = True
                # Skip the tuple only when there is truly nothing to keep:
                # no real header yet AND nothing but whitespace accumulated
                # (e.g. a header at the very start of the document, or a
                # file beginning with a blank line before its first
                # heading). .strip() rather than a bare "" check so a
                # whitespace-only preamble isn't silently kept as an empty
                # chunk either. A titled section's own text is always kept,
                # even if empty, since current_header is not None there.
                if current_text.strip() != "" or current_header is not None:
                    rst_tups.append((current_header, current_text))
                    paths.append(list(current_path))

                current_header = lines[i - 1]
                current_text = ""
                style = (header_match.group().strip()[0], overlined)
                if style not in styles:
                    styles.append(style)
                level = styles.index(style)
                while stack and stack[-1][0] >= level:
                    stack.pop()
                stack.append((level, current_header.strip()))
                current_path = [title for _, title in stack]
            else:
                current_text += line + "\n"

        if current_header is None:
            # Trailing line breaks end the document. Internal breaks keep its lines apart.
            current_text = current_text.rstrip("\n")
        rst_tups.append((current_header, current_text))
        paths.append(list(current_path))

        # TODO: Format for rst
        #
        # if current_header is not None:
        #     # pass linting, assert keys are defined
        #     rst_tups = [
        #         (re.sub(r"#", "", cast(str, key)).strip(), re.sub(r"<.*?>", "", value))
        #         for key, value in rst_tups
        #     ]
        # else:
        #     rst_tups = [
        #         (key, re.sub("\n", "", value)) for key, value in rst_tups
        #     ]

        return rst_tups, paths

    def chunk_by_token_count(self, text: str, max_tokens: int = 100) -> List[str]:
        """Chunk text by approximate token count without losing any content.

        Each chunk is at most ``max_tokens * 5`` characters long. A chunk is cut at the last
        whitespace inside its window so words are not split; the next chunk starts exactly
        where the previous one ended. A single word longer than the window is hard-split.

        Args:
            text: The text to split.
            max_tokens: Approximate maximum number of tokens per chunk.

        Returns:
            The non-empty, whitespace-stripped chunks, in order.
        """
        avg_token_length = 5
        if max_tokens <= 0:
            raise ValueError(f"max_tokens must be a positive integer, got {max_tokens}")

        chunk_size = max_tokens * avg_token_length

        chunks: List[str] = []
        start = 0
        while start < len(text):
            end = min(start + chunk_size, len(text))
            if end < len(text) and not text[end].isspace():
                # The window ends inside a word: back up to the last whitespace in it.
                cut = end
                while cut > start and not text[cut - 1].isspace():
                    cut -= 1
                if cut > start:
                    end = cut
            chunk = text[start:end].strip()
            if chunk:
                chunks.append(chunk)
            start = end

        return chunks
    
    def remove_images(self, content: str) -> str:
        pattern = r"\.\. image:: (.*)"
        content = re.sub(pattern, "", content)
        return content

    def remove_hyperlinks(self, content: str) -> str:
        pattern = r"`(.*?) <(.*?)>`_"
        content = re.sub(pattern, r"\1", content)
        return content

    def remove_directives(self, content: str) -> str:
        """Remove standard reStructuredText directive markers."""
        pattern = r"^[ \t]*\.\.[ \t]+[\w-]+::[ \t]*"
        return re.sub(pattern, "", content, flags=re.MULTILINE)

    def remove_interpreters(self, content: str) -> str:
        """Remove reStructuredText role markers, keeping the text they mark."""
        return _ROLE_MARKER.sub("", content)

    def remove_table_excess(self, content: str) -> str:
        """Pattern to remove grid table separators"""
        pattern = r"^\+[-]+\+[-]+\+$"
        content = re.sub(pattern, "", content, flags=re.MULTILINE)
        return content

    def remove_whitespaces_excess(self, content: List[Tuple[str, Any]]) -> List[Tuple[str, Any]]:
        """Collapse extra spaces that sit inside a line.

        A run of spaces or tabs is reduced to two spaces only when it follows
        a visible character. Newlines and leading indentation are left as they
        are, so a blank line and a code block keep their shape.

        Args:
            content: Header and body pairs from ``rst_to_tups``.

        Returns:
            The same pairs, with in-line space runs shortened.
        """
        pattern = r"(?<=\S)[ \t]{2,}"
        return [(key, re.sub(pattern, "  ", value)) for key, value in content]

    def remove_characters_excess(self, content: List[Tuple[str, Any]]) -> List[Tuple[str, Any]]:
        """Shorten a long run of the same punctuation mark to three.

        Letters and digits are left alone. A value such as ``100000`` used to
        be rewritten because the old pattern matched any repeated character.

        Args:
            content: Header and body pairs from ``rst_to_tups``.

        Returns:
            The same pairs, with repeated punctuation shortened.
        """
        pattern = r"([^\w\s])\1{2,}"
        return [(key, re.sub(pattern, r"\1\1\1", value)) for key, value in content]

    def _init_parser(self) -> Dict:
        """Initialize the parser with the config."""
        return {}

    def parse_tups(
            self, filepath: Path, errors: str = "ignore",max_tokens: Optional[int] = 1000
    ) -> List[Tuple[Optional[str], str]]:
        """Parse file into tuples."""
        return self._parse_sections(filepath, errors, max_tokens)[0]

    def _parse_sections(
            self, filepath: Path, errors: str = "ignore", max_tokens: Optional[int] = 1000
    ) -> Tuple[List[Tuple[Optional[str], str]], List[List[str]]]:
        """Parse file into tuples, with each tuple's heading path."""
        with open(filepath, "r", encoding="utf-8", errors=errors) as f:
            content = f.read()
        if self._remove_hyperlinks:
            content = self.remove_hyperlinks(content)
        if self._remove_images:
            content = self.remove_images(content)
        if self._remove_table_excess:
            content = self.remove_table_excess(content)
        if self._remove_directives:
            content = self.remove_directives(content)
        if self._remove_interpreters:
            content = self.remove_interpreters(content)
        rst_tups, paths = self.rst_to_sections(content)
        if self._remove_whitespaces_excess:
            rst_tups = self.remove_whitespaces_excess(rst_tups)
        if self._remove_characters_excess:
            rst_tups = self.remove_characters_excess(rst_tups)

        # Apply chunking if max_tokens is provided
        if max_tokens is not None:
            chunked_tups = []
            chunked_paths = []
            for (header, text), path in zip(rst_tups, paths):
                chunks = self.chunk_by_token_count(text, max_tokens)
                for idx, chunk in enumerate(chunks):
                    # Text with no section title keeps its None header: formatting
                    # it would put the text "None - Chunk 1" into the document.
                    label = (
                        f"{header} - Chunk {idx + 1}" if header is not None else None
                    )
                    chunked_tups.append((label, chunk))
                    chunked_paths.append(path)
            return chunked_tups, chunked_paths
        return rst_tups, paths

    def parse_file(
            self, filepath: Path, errors: str = "ignore"
    ) -> Union[str, List[str]]:
        """Parse file into its sections, noting each one's heading path for ``get_file_metadata``."""
        self._last_layout = None
        tups, paths = self._parse_sections(filepath, errors=errors)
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

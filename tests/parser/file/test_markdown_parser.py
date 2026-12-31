from pathlib import Path
from unittest.mock import mock_open, patch

import pytest

from docsgpt.parser.file.markdown_parser import MarkdownParser
from docsgpt.parser import tokenization
from tests.parser.counter_fakes import spy_cl100k


class _Enc:
    def encode(self, s: str):
        return list(s)

    def encode_ordinary(self, s: str):
        return list(s)


@pytest.fixture(autouse=True)
def encoding(monkeypatch):
    return spy_cl100k(monkeypatch, inner=_Enc())


def test_markdown_init_parser():
    parser = MarkdownParser()
    assert isinstance(parser._init_parser(), dict)
    assert not parser.parser_config_set
    parser.init_parser()
    assert parser.parser_config_set


def test_markdown_parse_file_basic_structure():
    content = "# Title\npara1\npara2\n## Sub\ntext\n"
    parser = MarkdownParser()
    with patch("builtins.open", mock_open(read_data=content)):
        result = parser.parse_file(Path("doc.md"))
    assert isinstance(result, list) and len(result) >= 2

    assert "Title" in result[0]
    assert "para1" in result[0] and "para2" in result[0]
    assert "Sub" in result[1]
    assert "text" in result[1]


def test_markdown_removes_links_and_images_in_parse():
    content = "# T\nSee [link](http://x) and ![[img.png]] here.\n"
    parser = MarkdownParser()
    with patch("builtins.open", mock_open(read_data=content)):
        result = parser.parse_file(Path("doc.md"))
    joined = "\n".join(result)
    assert "(http://x)" not in joined
    assert "![[img.png]]" not in joined
    assert "link" in joined


def test_markdown_removes_standard_images_before_links_in_parse():
    content = (
        "# Architecture\n"
        "See [deployment docs](https://example.com/docs) before "
        '![deployment diagram](assets/flow.png "system flow") after.\n'
    )
    parser = MarkdownParser()

    with patch("builtins.open", mock_open(read_data=content)):
        result = parser.parse_file(Path("doc.md"))

    joined = "\n".join(result)
    assert "deployment docs" in joined
    assert "https://example.com/docs" not in joined
    assert "deployment diagram" not in joined
    assert "assets/flow.png" not in joined
    assert "!deployment diagram" not in joined


def test_markdown_keeps_standard_images_when_image_removal_is_disabled():
    content = (
        "# Architecture\n"
        "See [deployment docs](https://example.com/docs) and "
        '![deployment diagram](assets/flow.png "system flow").\n'
    )
    parser = MarkdownParser(remove_images=False)

    with patch("builtins.open", mock_open(read_data=content)):
        result = parser.parse_file(Path("doc.md"))

    joined = "\n".join(result)
    assert "deployment docs" in joined
    assert "https://example.com/docs" not in joined
    assert '![deployment diagram](assets/flow.png "system flow")' in joined


def test_markdown_removes_supported_image_forms_and_preserves_escaped_images():
    content = (
        "inline ![one](image.png) titled ![two](image.png 'title') "
        'angle ![three](<images/flow diagram.png> "title") '
        "reference ![four][flow] collapsed ![five][] shortcut ![six] "
        "obsidian ![[seven.png]] apostrophe ![eight](images/it's.png) "
        "escaped \\![literal](keep.png)"
    )

    cleaned = MarkdownParser().remove_images(content)

    assert cleaned == "inline  titled  angle  reference  collapsed  shortcut  obsidian  apostrophe  escaped \\![literal](keep.png)"


def test_markdown_unclosed_alt_text_does_not_block_later_images():
    content = "Type ![ to start.\n\nLater ![ok](a.png)"

    cleaned = MarkdownParser().remove_images(content)

    assert cleaned == "Type ![ to start.\n\nLater "


def test_markdown_image_destination_does_not_cross_paragraphs():
    content = "Before ![broken](asset\n\nkeep) after\n\nLater ![ok](a.png)"

    cleaned = MarkdownParser().remove_images(content)

    assert cleaned == "Before ![broken](asset\n\nkeep) after\n\nLater "


def test_markdown_image_reference_does_not_cross_paragraphs():
    content = "Before ![broken][label\n\nkeep] after\n\nLater ![ok](a.png)"

    cleaned = MarkdownParser().remove_images(content)

    assert cleaned == "Before ![broken][label\n\nkeep] after\n\nLater "


def test_markdown_token_chunking_via_max_tokens():

    raw = "abcdefghij"  # 10 chars
    parser = MarkdownParser(max_tokens=4)
    with patch("builtins.open", mock_open(read_data=raw)):
        tups = parser.parse_tups(Path("doc.md"))
    assert len(tups) > 1
    for _hdr, chunk in tups:
        assert len(chunk) <= 4


def test_markdown_html_cleanup_keeps_comparisons() -> None:
    tups = MarkdownParser().markdown_to_tups("# Compare\nIf x < 10 and y > 5 then stop.\n")
    assert tups == [("Compare", "If x < 10 and y > 5 then stop.\n\n")]


def test_markdown_html_cleanup_keeps_generics() -> None:
    content = "# Types\nUse List<String>, Map<K, V> or Optional<T>; List<Object> and Array<Map> too.\n"
    text = MarkdownParser().markdown_to_tups(content)[0][1]
    for kept in ("List<String>", "Map<K, V>", "Optional<T>", "List<Object>", "Array<Map>"):
        assert kept in text


def test_markdown_html_cleanup_removes_real_tags() -> None:
    content = '# Note\n<div class="note">Keep <b>bold</b> and line<br/>break <img src="a.png" alt="x"></div>\n'
    text = MarkdownParser().markdown_to_tups(content)[0][1]
    assert text == "Keep bold and linebreak \n\n"


def test_markdown_html_cleanup_removes_comments() -> None:
    content = "# C\nbefore <!-- a\nmulti-line comment with <b>tags</b> --> after\n"
    text = MarkdownParser().markdown_to_tups(content)[0][1]
    assert text == "before  after\n\n"


def test_markdown_html_cleanup_removes_uppercase_tags() -> None:
    content = '# Note\n<DIV class="note">Keep <B>bold</B> and line<BR/>break <IMG SRC="a.png"></DIV>\n'
    text = MarkdownParser().markdown_to_tups(content)[0][1]
    assert text == "Keep bold and linebreak \n\n"


def test_markdown_html_cleanup_keeps_generics_with_trailing_space() -> None:
    content = "# Types\nUse List<Object > and Array<Map > here.\n"
    text = MarkdownParser().markdown_to_tups(content)[0][1]
    assert "List<Object >" in text
    assert "Array<Map >" in text


def test_markdown_html_cleanup_ignores_tags_inside_comments() -> None:
    content = "# C\nkeep List<Map> <!-- </Map> --> here\n"
    text = MarkdownParser().markdown_to_tups(content)[0][1]
    assert text == "keep List<Map>  here\n\n"


def test_markdown_html_cleanup_removes_nested_bare_tags() -> None:
    content = "# Nest\n<DIV><B>bold</B></DIV> and <P>a <EM>b <B>c</B></EM> d</P>\n"
    text = MarkdownParser().markdown_to_tups(content)[0][1]
    assert text == "bold and a b c d\n\n"


def test_markdown_html_cleanup_keeps_generics_whatever_the_case() -> None:
    content = "# Types\nUse List<Object>, Array<Map> and Map<K, V> with x < 10 and y > 5.\n"
    text = MarkdownParser().markdown_to_tups(content)[0][1]
    for kept in ("List<Object>", "Array<Map>", "Map<K, V>", "x < 10", "y > 5"):
        assert kept in text


def test_markdown_html_cleanup_removes_inline_svg() -> None:
    content = (
        '# Icon\nIf x < 10 use List<int> <svg viewBox="0 0 24 24">\n'
        '<g><path d="M0 0h24v24H0z"/><circle cx="12" cy="12" r="4"/></g>\n'
        "</svg> and pass <path> here.\n"
    )
    text = MarkdownParser().markdown_to_tups(content)[0][1]
    assert text == "If x < 10 use List<int> \n\n and pass <path> here.\n\n"


def test_markdown_hash_lines_in_backtick_fence_are_not_headings():
    content = "# Install\n```bash\n# install dependencies\npip install -r requirements.txt\n```\nDone.\n"
    tups = MarkdownParser().markdown_to_tups(content)
    assert [h for h, _ in tups] == ["Install"]
    assert "# install dependencies\npip install -r requirements.txt\n```\nDone." in tups[0][1]


def test_markdown_hash_lines_in_tilde_fence_are_not_headings():
    content = "# Config\n~~~yaml\n# a comment\nkey: value\n~~~\n## Next\ntext\n"
    tups = MarkdownParser().markdown_to_tups(content)
    assert [h for h, _ in tups] == ["Config", "Next"]
    assert "# a comment\nkey: value" in tups[0][1]
    assert "text" in tups[1][1]


def test_markdown_fence_closes_only_on_matching_marker():
    # A shorter or different fence inside a longer one does not close it.
    content = "# Doc\n````md\n```\n~~~\n# still code\n````\n# After\nbody\n"
    tups = MarkdownParser().markdown_to_tups(content)
    assert [h for h, _ in tups] == ["Doc", "After"]
    assert "# still code" in tups[0][1]


def test_markdown_indented_fence_and_headings_after_it():
    content = "# A\n   ```\n# code\n   ```\n# B\nb text\n"
    tups = MarkdownParser().markdown_to_tups(content)
    assert [h for h, _ in tups] == ["A", "B"]
    assert "# code" in tups[0][1]


def test_markdown_fence_closes_with_crlf_line_endings():
    content = "# Install\r\n```bash\r\n# install dependencies\r\npip install x\r\n```\r\n# Usage\r\nrun it\r\n"
    tups = MarkdownParser().markdown_to_tups(content)
    assert [h.strip() for h, _ in tups] == ["Install", "Usage"]
    assert "# install dependencies" in tups[0][1]
    assert "run it" in tups[1][1]


def test_markdown_header_keeps_a_hash_inside_its_title():
    content = "## Using C# and F#\nbody\n## Entra [#entra-id]\nmore\n"
    tups = MarkdownParser().markdown_to_tups(content)
    assert [h for h, _ in tups] == ["Using C# and F#", "Entra [#entra-id]"]


def test_markdown_header_drops_its_closing_hashes():
    content = "## Install ##\nrun it\n## Tabs\t#\nmore\n## Windows ##\r\nlast\r\n"
    tups = MarkdownParser().markdown_to_tups(content)
    assert [h for h, _ in tups] == ["Install", "Tabs", "Windows"]


def test_markdown_text_before_first_heading_is_kept():
    content = "Intro paragraph.\n\n# Install\nrun it\n"
    tups = MarkdownParser().markdown_to_tups(content)
    assert tups == [(None, "Intro paragraph.\n\n"), ("Install", "run it\n\n")]


def test_markdown_whitespace_only_preamble_adds_no_section():
    tups = MarkdownParser().markdown_to_tups("\n  \n\t\n# Install\nrun it\n")
    assert tups == [("Install", "run it\n\n")]


def test_markdown_parse_file_keeps_text_before_first_heading():
    content = "Project summary.\n## Usage\ntext\n"
    parser = MarkdownParser()
    with patch("builtins.open", mock_open(read_data=content)):
        result = parser.parse_file(Path("doc.md"))
    assert result == ["Project summary.\n", "\n\nUsage\ntext\n\n"]


def test_tups_chunk_append_small_text_golden():
    parser = MarkdownParser(max_tokens=4)
    assert parser.tups_chunk_append([], None, "ab\n") == [(None, "ab\n")]
    assert parser.tups_chunk_append([], None, "abcdefghij\n") == [
        (None, "abcd"),
        (None, "efgh"),
        (None, "ij\n"),
    ]
    assert parser.tups_chunk_append([("h", "x")], "# H", "abcde") == [("h", "x"), ("# H", "abcd"), ("# H", "e")]


_WINDOW = 64


def test_tups_chunk_append_counts_large_text_in_bounded_windows(encoding, monkeypatch):
    monkeypatch.setattr(tokenization, "_WINDOW_CHARS", _WINDOW, raising=False)
    text = "plain text line without any header\n" * 60
    assert MarkdownParser(max_tokens=10**6).tups_chunk_append([], None, text) == [(None, text)]
    assert max(encoding.encode_lengths) <= 2 * _WINDOW


def test_tups_chunk_append_windowed_count_still_chunks_over_budget(encoding, monkeypatch):
    monkeypatch.setattr(tokenization, "_WINDOW_CHARS", _WINDOW, raising=False)
    tups = MarkdownParser(max_tokens=300).tups_chunk_append([], None, "x" * 1000)
    assert [len(chunk) for _, chunk in tups] == [300, 300, 300, 100]
    assert max(encoding.encode_lengths) <= 2 * _WINDOW


def test_markdown_to_tups_keeps_later_header_after_consecutive_headers() -> None:
    raw = "# H1\n# H2\nbody\n"
    parser = MarkdownParser()
    tups = parser.markdown_to_tups(raw)
    assert tups == [("H2", "body\n\n")]


def test_markdown_to_tups_keeps_only_last_header_when_several_chain() -> None:
    raw = "# H1\n## H2\n### H3\nbody\n"
    parser = MarkdownParser()
    tups = parser.markdown_to_tups(raw)
    assert tups == [("H3", "body\n\n")]


def test_markdown_parse_file_attributes_a_body_to_the_header_above_it() -> None:
    # parse_file puts the header in the text that gets embedded, so the wrong
    # one here means the wrong heading is indexed with the body.
    content = "# H1\n# H2\nbody\n"
    parser = MarkdownParser()
    with patch("builtins.open", mock_open(read_data=content)):
        result = parser.parse_file(Path("doc.md"))

    assert result == ["\n\nH2\nbody\n\n"]


def test_markdown_without_headings_keeps_its_line_breaks() -> None:
    content = "first line\nsecond line\n\nnext paragraph\n"
    assert MarkdownParser().markdown_to_tups(content) == [(None, "first line\nsecond line\n\nnext paragraph")]


def test_markdown_parse_file_without_headings_keeps_words_apart() -> None:
    content = "- **What changed?**\n\n- **Why?**\n"
    parser = MarkdownParser()
    with patch("builtins.open", mock_open(read_data=content)):
        result = parser.parse_file(Path("template.md"))
    assert result == ["- **What changed?**\n\n- **Why?**"]


def test_markdown_without_headings_keeps_line_breaks_at_chunk_boundaries() -> None:
    content = "abc\ndefgh ijklm nopqr stuvw xyz\n"
    tups = MarkdownParser(max_tokens=4).markdown_to_tups(content)
    assert len(tups) > 1
    assert tups[0] == (None, "abc\n")
    assert "".join(value for _, value in tups) == content.rstrip("\n")


def test_markdown_without_headings_strips_html_and_comments() -> None:
    content = "<!-- hidden note -->\n<div>Hello</div><br/>world\n"
    assert MarkdownParser().markdown_to_tups(content) == [(None, "\nHelloworld")]


def test_markdown_parse_file_without_headings_strips_html() -> None:
    content = "<!-- comment -->\n<p>Body</p>\n"
    parser = MarkdownParser()
    with patch("builtins.open", mock_open(read_data=content)):
        result = parser.parse_file(Path("notes.md"))
    assert result == ["\nBody"]


def test_markdown_without_headings_preserves_html_in_fenced_code() -> None:
    content = "<div>Outside</div>\n```html\n<div>Inside</div>\n```\n"
    assert MarkdownParser().markdown_to_tups(content) == [
        (None, "Outside\n```html\n<div>Inside</div>\n```")
    ]


def test_markdown_strips_comment_spanning_chunk_boundary() -> None:
    content = "<!-- secret comment -->\nvisible text\n"
    tups = MarkdownParser(max_tokens=4).markdown_to_tups(content)
    joined = "".join(value for _, value in tups)
    assert "secret" not in joined
    assert "<!--" not in joined
    assert "visible text" in joined


def test_markdown_keeps_repeated_unmatched_comment_openers() -> None:
    content = "<!-- removed -->visible\n" + "<!-- draft note\n" * 2000
    tups = MarkdownParser(max_tokens=256).markdown_to_tups(content)
    assert "".join(body for _, body in tups) == "visible\n" + ("<!-- draft note\n" * 2000).rstrip("\n")


def test_markdown_comments_hide_fences_and_headings_but_not_real_code() -> None:
    content = "# H\n<!--\n```\nhidden note\n```\n# hidden title\n-->\n~~~html\n<!-- literal -->\n~~~\n"
    assert MarkdownParser().markdown_to_tups(content) == [("H", "\n~~~html\n<!-- literal -->\n~~~\n\n")]


def test_markdown_matches_prose_tags_across_fences_only() -> None:
    content = "# H\n<DIV>\n```html\n</Map>\n<b>example</b>\n```\n</DIV>\nArray<Map>\n"
    assert MarkdownParser().markdown_to_tups(content) == [
        ("H", "\n```html\n</Map>\n<b>example</b>\n```\n\nArray<Map>\n\n")
    ]


def test_markdown_resumes_after_a_comment_on_the_same_line() -> None:
    content = "first<!--\n```\n--> second<!-- another --> third\n# Visible\nbody"
    assert MarkdownParser().markdown_to_sections(content) == (
        [(None, "first second third\n"), ("Visible", "body\n")],
        [[], ["Visible"]],
    )


def test_markdown_keeps_repeated_unmatched_svg_openers() -> None:
    content = "<svg><path/></svg>visible\n" + "<SVG> draft note\n" * 4000
    tups = MarkdownParser(max_tokens=256).markdown_to_tups(content)
    assert "".join(body for _, body in tups) == "visible\n" + ("<SVG> draft note\n" * 4000).rstrip("\n")


def test_markdown_strips_svg_spanning_chunk_boundary() -> None:
    content = '<svg viewBox="0 0 10 10"><path d="M0 0"/><text>Label</text></svg>\nafter\n'
    tups = MarkdownParser(max_tokens=4).markdown_to_tups(content)
    joined = "".join(body for _, body in tups)
    assert "<svg" not in joined
    assert "<path" not in joined
    assert "Label" in joined
    assert "after" in joined


@pytest.mark.parametrize(
    ("source_opening", "expected_opening", "closing"),
    [
        ("<!-- gone -->```html", "```html", "```"),
        ("<!-- gone\n note -->~~~html", "~~~html", "~~~"),
        ("<!-- a --><!-- b -->```html", "```html", "```"),
        ("  <!-- gone -->```html", "  ```html", "```"),
        ("``<!-- gone -->`html", "```html", "```"),
        ("``<!-- gone\n note -->`html", "```html", "```"),
        (
            "<!-- gone -->```html <!-- info -->",
            "```html <!-- info -->",
            "```",
        ),
        (
            "  <!-- gone -->```html <!-- info -->",
            "  ```html <!-- info -->",
            "```",
        ),
        (
            "  <!-- gone -->```html <!-- info",
            "  ```html <!-- info",
            "```",
        ),
        (
            "  <!-- gone\n note -->~~~html <!-- info -->",
            "  ~~~html <!-- info -->",
            "~~~",
        ),
        (
            "``<!-- gone -->`html <!-- info -->",
            "```html <!-- info -->",
            "```",
        ),
    ],
)
def test_markdown_preserves_comments_in_exposed_fences(
    source_opening: str, expected_opening: str, closing: str
) -> None:
    content = (
        f"{source_opening}\n<!-- literal -->\n{closing}\n"
        "<!-- outside -->\n# Visible\nbody"
    )
    assert MarkdownParser().markdown_to_sections(content) == (
        [
            (None, f"{expected_opening}\n<!-- literal -->\n{closing}\n\n"),
            ("Visible", "body\n"),
        ],
        [[], ["Visible"]],
    )


def test_markdown_preserves_unmatched_comment_inside_exposed_fence() -> None:
    content = "<!-- gone -->```html\n<!-- literal\n```\n<!-- outside -->\n"
    assert MarkdownParser().markdown_to_tups(content) == [
        (None, "```html\n<!-- literal\n```")
    ]


@pytest.mark.parametrize(
    "code",
    [
        "`<!--`",
        "``<!-- ` example``",
        "```<!-- `` example```",
        "`<!-- literal -->`",
        "`<!--\nliteral`",
    ],
)
def test_markdown_preserves_inline_comment_openers_before_fenced_examples(code: str) -> None:
    content = f"Use {code} to open.\n\n```html\n<!-- example -->\n```\n\nAfter <!-- remove -->here.\n"
    assert MarkdownParser().markdown_to_tups(content) == [
        (None, f"Use {code} to open.\n\n```html\n<!-- example -->\n```\n\nAfter here.")
    ]


@pytest.mark.parametrize("prefix", ["Unmatched `", r"Escaped \`"])
def test_markdown_unmatched_or_escaped_backticks_do_not_protect_comments(prefix: str) -> None:
    content = f"{prefix} <!-- remove -->here."
    assert MarkdownParser().markdown_to_tups(content) == [(None, f"{prefix} here.")]


def test_markdown_inline_backticks_cannot_match_across_fence() -> None:
    content = "Unmatched ` <!-- remove -->here.\n```html\n`<!-- literal -->`\n```\n"
    assert MarkdownParser().markdown_to_tups(content) == [
        (None, "Unmatched ` here.\n```html\n`<!-- literal -->`\n```")
    ]


def test_markdown_escaped_backticks_do_not_open_a_matched_code_span() -> None:
    content = r"Escaped \` <!-- remove -->here \`."
    assert MarkdownParser().markdown_to_tups(content) == [(None, r"Escaped \` here \`.")]

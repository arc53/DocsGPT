import pytest

from docsgpt.parser.file.html_parser import HTMLParser


HTML = (
    "<html><head><title>My Page</title></head>"
    "<body><h1>Heading</h1><p>Hello world.</p></body></html>"
)


@pytest.fixture
def html_file(tmp_path):
    path = tmp_path / "page.html"
    path.write_text(HTML)
    return path


def test_html_init_parser():
    parser = HTMLParser()
    assert isinstance(parser._init_parser(), dict)
    assert not parser.parser_config_set
    parser.init_parser()
    assert parser.parser_config_set


def test_html_parser_extracts_text(html_file):
    text = HTMLParser().parse_file(html_file)
    assert "Heading" in text
    assert "Hello world." in text


def test_html_parser_returns_plain_text(html_file):
    """bulk.py stringifies parser output, so it must not be a repr.

    The previous langchain BSHTMLLoader returned a Document whose ``str()`` is
    ``page_content='...' metadata={...}``, which leaked into indexed content.
    """
    text = HTMLParser().parse_file(html_file)
    assert isinstance(text, str)
    assert "page_content" not in str(text)
    assert "metadata=" not in str(text)


def test_html_parser_reports_title_metadata(html_file):
    assert HTMLParser().get_file_metadata(html_file) == {"title": "My Page"}


def test_html_parser_metadata_without_title(tmp_path):
    path = tmp_path / "no_title.html"
    path.write_text("<html><body><p>Just text.</p></body></html>")
    assert HTMLParser().get_file_metadata(path) == {}


def test_html_parser_metadata_unreadable_file(tmp_path):
    assert HTMLParser().get_file_metadata(tmp_path / "missing.html") == {}


# --- HTMLMarkdownParser: the anydoc engine's HTML path ---------------------------

from bs4 import BeautifulSoup  # noqa: E402

from docsgpt.parser.file.html_parser import HTMLMarkdownParser, _fill_row_spans, soup_to_markdown  # noqa: E402


def _markdown(html: str) -> str:
    return soup_to_markdown(BeautifulSoup(html, "html.parser"))

RICH_HTML = """<html><head><title>Doc Title</title>
<style>.x { color: red }</style><script>var secret = 1;</script></head>
<body>
<h1>Heading</h1>
<p>See <a href="../ref.html#anchor">the ref</a> for details.</p>
<table><tr><th>h1</th><th>h2</th></tr><tr><td>1</td><td>2</td></tr></table>
<pre><code>typing.__name__, typing.__spec__.name</code></pre>
</body></html>"""


@pytest.fixture
def rich_html_file(tmp_path):
    path = tmp_path / "rich.html"
    path.write_text(RICH_HTML)
    return path


def test_markdown_parser_keeps_structure(rich_html_file):
    out = HTMLMarkdownParser().parse_file(rich_html_file)

    assert isinstance(out, str)
    assert "# Heading" in out
    assert "[the ref](../ref.html#anchor)" in out  # links kept, hrefs verbatim
    assert "| h1 | h2 |" in out and "| 1 | 2 |" in out  # GFM table
    assert "typing.__name__, typing.__spec__.name" in out  # code byte-exact


def test_markdown_parser_drops_non_content(rich_html_file):
    out = HTMLMarkdownParser().parse_file(rich_html_file)

    assert "var secret" not in out
    assert "color: red" not in out
    assert "Doc Title" not in out  # title is metadata, not body text


def test_markdown_parser_reports_title_metadata(rich_html_file):
    assert HTMLMarkdownParser().get_file_metadata(rich_html_file) == {"title": "Doc Title"}


def test_markdown_parser_differs_from_plain_text_contract(rich_html_file):
    """``HTMLParser`` stays plain text (the ``fast`` engine's contract); only the new class emits Markdown."""
    plain = HTMLParser().parse_file(rich_html_file)
    assert "# Heading" not in plain
    assert "[the ref]" not in plain


def test_markdown_parser_handles_xhtml(tmp_path):
    path = tmp_path / "page.xhtml"
    path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Strict//EN" '
        '"http://www.w3.org/TR/xhtml1/DTD/xhtml1-strict.dtd">\n'
        '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>X</title></head>'
        "<body><h2>Section</h2><p>Body &amp; entities.</p></body></html>"
    )
    out = HTMLMarkdownParser().parse_file(path)
    assert "## Section" in out
    assert "Body & entities." in out


def test_markdown_parser_init():
    parser = HTMLMarkdownParser()
    assert not parser.parser_config_set
    parser.init_parser()
    assert parser.parser_config_set


def test_html_to_markdown_collapses_blank_runs():
    out = soup_to_markdown(BeautifulSoup("<p>a</p><br/><br/><br/><br/><p>b</p>", "html.parser"))
    assert "\n\n\n" not in out
    assert out.startswith("a") and out.endswith("b")


# --- HTMLMarkdownParser: input bounding and decoding ------------------------------


def test_markdown_parser_head_truncates_oversized_markup(tmp_path, monkeypatch):
    """Markup past MARKUP_MAX_BYTES is not parsed: the soup+markdownify tree costs
    ~50x the input, and the upload cap is 100 MB."""
    from docsgpt.core.settings import settings

    monkeypatch.setattr(settings, "MARKUP_MAX_BYTES", 600)
    path = tmp_path / "big.html"
    body = "".join(f"<p>para {i}</p>\n" for i in range(300))
    path.write_text("<html><head><title>Big</title></head><body>\n" + body + "</body></html>")
    assert path.stat().st_size > 600

    out = HTMLMarkdownParser().parse_file(path)

    assert "para 0" in out
    assert "para 299" not in out
    assert HTMLMarkdownParser().get_file_metadata(path) == {"title": "Big"}


def test_markdown_parser_gate_disabled_reads_everything(tmp_path, monkeypatch):
    from docsgpt.core.settings import settings

    monkeypatch.setattr(settings, "MARKUP_MAX_BYTES", 0)
    path = tmp_path / "big.html"
    body = "".join(f"<p>para {i}</p>\n" for i in range(300))
    path.write_text("<html><body>\n" + body + "</body></html>")

    out = HTMLMarkdownParser().parse_file(path)

    assert "para 299" in out


def test_markdown_parser_honours_declared_charset(tmp_path):
    """The file is handed to BeautifulSoup as bytes so ``<meta charset>`` wins
    over the process locale (docling did the same; the text parser does not)."""
    path = tmp_path / "cp1250.html"
    path.write_bytes(
        '<html><head><meta charset="windows-1250"><title>Plzeň</title></head>'
        "<body><p>Jiří z Plzně</p></body></html>".encode("cp1250")
    )

    assert "Jiří z Plzně" in HTMLMarkdownParser().parse_file(path)
    assert HTMLMarkdownParser().get_file_metadata(path) == {"title": "Plzeň"}


def test_markdown_parser_metadata_unreadable_file(tmp_path):
    assert HTMLMarkdownParser().get_file_metadata(tmp_path / "missing.html") == {}


def test_markdown_parser_cut_inside_utf8_char_does_not_mojibake_the_page(tmp_path, monkeypatch):
    """A byte cut mid-character makes strict UTF-8 fail; BeautifulSoup would then
    retry as windows-1252, which *succeeds* on umlauts and garbles everything."""
    from docsgpt.core.settings import settings

    path = tmp_path / "minified.html"
    body = "<p>Größe Übermaß schön für</p>" * 400  # no newlines: the cut is arbitrary
    path.write_bytes(
        ('<html><head><meta charset="utf-8"><title>Größe</title></head><body>' + body + "</body></html>")
        .encode("utf-8")
    )
    for cap in (2001, 2002, 2003):  # one of these lands inside a 2-byte sequence
        monkeypatch.setattr(settings, "MARKUP_MAX_BYTES", cap)
        out = HTMLMarkdownParser().parse_file(path)
        assert "Größe Übermaß schön für" in out, cap
        assert "Ã" not in out, cap


def test_trim_torn_utf8_tail():
    from docsgpt.parser.file.html_parser import _trim_torn_utf8_tail as trim

    e_acute, snowman, emoji = "é".encode(), "☃".encode(), "😀".encode()
    assert trim(b"abc") == b"abc"
    assert trim(b"abc" + e_acute) == b"abc" + e_acute  # complete 2-byte
    assert trim(b"abc" + e_acute[:1]) == b"abc"  # torn 2-byte
    assert trim(b"abc" + snowman[:2]) == b"abc"  # torn 3-byte
    assert trim(b"abc" + emoji[:3]) == b"abc"  # torn 4-byte
    assert trim(b"abc" + emoji) == b"abc" + emoji
    assert trim(b"") == b""
    assert trim(b"\xe8") == b""  # lone lead byte (also a cp1250 letter: at most one glyph lost)


def test_markdown_parser_metadata_reuses_last_parse(tmp_path, rich_html_file, monkeypatch):
    """The metadata call after parse_file must not build the soup again."""
    from docsgpt.parser.file import html_parser as mod

    parser = HTMLMarkdownParser()
    parser.parse_file(rich_html_file)
    calls = []
    monkeypatch.setattr(mod, "read_markup_head", lambda *a, **k: calls.append(a) or b"")
    assert parser.get_file_metadata(rich_html_file) == {"title": "Doc Title"}
    assert calls == []
    # A different file is read afresh.
    other = tmp_path / "other.html"
    other.write_text("<title>Other</title>")
    parser.get_file_metadata(other)
    assert len(calls) == 1


# --- second-pass fixes: XML prolog, data URIs, UTF-16 heads ---------------------


def test_xml_prolog_does_not_leak_into_markdown(tmp_path):
    from docsgpt.parser.file.html_parser import HTMLMarkdownParser

    path = tmp_path / "doc.xhtml"
    path.write_bytes(
        b'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE html>\n'
        b'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>T</title></head>'
        b"<body><h1>Hi</h1><p>para</p><![CDATA[raw]]></body></html>"
    )
    text = HTMLMarkdownParser().parse_file(path)
    assert "xml version" not in text
    assert "raw" not in text
    assert text.startswith("# Hi")


def test_data_uris_are_stripped_from_images_and_links():
    payload = "data:image/png;base64," + "A" * 200_000
    html = (
        f'<p>before</p><img src="{payload}" alt="chart"><a href="{payload}">dl</a>'
        f'<img srcset="{payload} 1x" alt="x"><p>after</p>'
    )
    text = soup_to_markdown(BeautifulSoup(html, "html.parser"))
    assert "AAAA" not in text
    assert "before" in text and "after" in text
    assert len(text) < 200


def test_urls_containing_data_colon_outside_scheme_are_preserved():
    html = (
        '<a href="https://commons.wikimedia.org/wiki/Data:Population.tab">Dataset</a> '
        '<a href="https://docs.example.com/api/metadata:export?q=data:csv">Export</a> '
        '<img src="https://cdn.example.com/Data:chart.png" '
        'srcset="https://cdn.example.com/chart.png?q=a,data:csv 1x, '
        'https://cdn.example.com/b.png (1,data:x), " alt="chart">'
    )
    soup = BeautifulSoup(html, "html.parser")
    text = soup_to_markdown(soup)
    assert "https://commons.wikimedia.org/wiki/Data:Population.tab" in text
    assert "https://docs.example.com/api/metadata:export?q=data:csv" in text
    assert "https://cdn.example.com/Data:chart.png" in text
    assert soup.find("img").get("srcset") == (
        "https://cdn.example.com/chart.png?q=a,data:csv 1x, "
        "https://cdn.example.com/b.png (1,data:x), "
    )


def test_data_uris_with_whitespace_case_or_srcset_candidate_are_stripped():
    html = (
        '<a href="  DATA:text/plain;base64,AAAA">dl</a>'
        '<img src="&#9;da&#9;ta:image/png;base64,BBBB" alt="pic">'
        '<img srcset="https://cdn.example.com/a.png 1x, data:image/png;base64,CCCC 2x" alt="hi">'
        '<img srcset="https://cdn.example.com/a.png 1x,data:image/png;base64,DDDD 2x" alt="tight">'
        '<img srcset="https://cdn.example.com/a.png, data:image/png;base64,EEEE 2x" alt="nodesc">'
    )
    soup = BeautifulSoup(html, "html.parser")
    text = soup_to_markdown(soup)
    for marker in ("AAAA", "BBBB", "CCCC", "DDDD", "EEEE"):
        assert marker not in text
    assert all(not img.has_attr("srcset") for img in soup.find_all("img"))


def test_utf16_head_keeps_an_even_byte_count(tmp_path, monkeypatch):
    from docsgpt.core.settings import settings
    from docsgpt.parser.file.html_parser import HTMLMarkdownParser, read_markup_head

    body = "".join(f"<p>Zeile {i} Über Größe</p>\n" for i in range(200))
    path = tmp_path / "wide.html"
    path.write_bytes(("<html><body>" + body + "</body></html>").encode("utf-16"))  # BOM-prefixed
    head = read_markup_head(path, 3001)
    assert len(head) % 2 == 0
    monkeypatch.setattr(settings, "MARKUP_MAX_BYTES", 3001)
    text = HTMLMarkdownParser().parse_file(path)
    assert "Zeile 0 Über Größe" in text
    assert "\x00" not in text


def _table_rows(markdown):
    """Read the markdown table back the way a reader does."""
    import re

    rows = []
    for line in markdown.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = re.split(r"(?<!\\)\|", line.strip("|"))
        rows.append([cell.strip() for cell in cells])
    return rows


def test_a_rowspan_keeps_the_rows_below_it_in_their_columns():
    """A GFM table cannot merge cells downwards, so the span needs empty cells.

    Without them ``Hub`` reads under ``Region`` and ``7`` under ``Product``.
    """

    html = (
        "<table><tr><th>Region</th><th>Product</th><th>Units</th></tr>"
        "<tr><td rowspan='2'>EU</td><td>Cable</td><td>12</td></tr>"
        "<tr><td>Hub</td><td>7</td></tr>"
        "<tr><td>US</td><td>Cable</td><td>3</td></tr></table>"
    )

    assert _table_rows(_markdown(html)) == [
        ["Region", "Product", "Units"],
        ["---", "---", "---"],
        ["EU", "Cable", "12"],
        ["", "Hub", "7"],
        ["US", "Cable", "3"],
    ]


def test_a_rowspan_in_the_last_column_is_filled_at_the_end():
    html = (
        "<table><tr><th>A</th><th>B</th></tr>"
        "<tr><td>1</td><td rowspan='2'>y</td></tr><tr><td>2</td></tr></table>"
    )

    assert _table_rows(_markdown(html))[2:] == [["1", "y"], ["2", ""]]


def test_a_cell_that_spans_in_both_directions_fills_both_columns():
    html = (
        "<table><tr><th>A</th><th>B</th><th>C</th></tr>"
        "<tr><td rowspan='2' colspan='2'>x</td><td>1</td></tr><tr><td>2</td></tr></table>"
    )

    assert _table_rows(_markdown(html))[3] == ["", "", "2"]


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        # The controls: neither carries a rowspan.
        (
            "<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr></table>",
            [["A", "B"], ["---", "---"], ["1", "2"]],
        ),
        (
            "<table><tr><th>A</th><th>B</th></tr><tr><td colspan='2'>wide</td></tr></table>",
            [["A", "B"], ["---", "---"], ["wide", ""]],
        ),
    ],
)
def test_a_table_without_a_rowspan_is_unchanged(html, expected):
    assert _table_rows(_markdown(html)) == expected



def test_a_span_attribute_does_not_blow_up_the_output():
    """One cell spanning 1000 rows and 1000 columns asked for a million
    placeholders. Past a few placeholders per real cell the table is converted
    without the padding, so the output stays the size of the page."""
    import time


    html = (
        "<table><tr><td rowspan='1000' colspan='1000'>x</td></tr>"
        + "<tr><td>a</td></tr>" * 999
        + "</table><p>after</p>"
    )

    started = time.perf_counter()
    markdown = _markdown(html)
    elapsed = time.perf_counter() - started

    assert elapsed < 5
    assert len(markdown) < 10 * len(html)
    assert markdown.rstrip().endswith("after")


def test_many_rowspans_are_filled_in_linear_time():
    """Inserting each placeholder with insert_before scanned its siblings, so
    30,000 of them in front of one cell took quadratic time."""
    import time


    spans = 30_000
    html = (
        "<table><tr>"
        + "<td rowspan='2'>h</td>" * spans
        + "</tr><tr><td>last</td></tr></table>"
    )

    soup = BeautifulSoup(html, "html.parser")

    started = time.perf_counter()
    _fill_row_spans(soup)
    elapsed = time.perf_counter() - started

    assert elapsed < 5
    last_row = soup.find_all("tr")[-1].find_all("td")
    assert [cell.get_text() for cell in last_row] == [""] * spans + ["last"]


def test_a_rowspan_of_zero_covers_the_rest_of_its_row_group():
    """``rowspan="0"`` reaches the end of the row group, not one row.

    A browser reports ``rowSpan === 0`` and makes the cell as tall as the
    whole ``tbody``, so ``Hub`` reads under ``Region`` and ``7`` under
    ``Product`` unless every remaining row of the group gets the column.
    """

    html = (
        "<table><thead><tr><th>Region</th><th>Product</th><th>Units</th></tr></thead>"
        "<tbody><tr><td rowspan='0'>EU</td><td>Cable</td><td>12</td></tr>"
        "<tr><td>Hub</td><td>7</td></tr>"
        "<tr><td>Dock</td><td>3</td></tr></tbody></table>"
    )

    assert _table_rows(_markdown(html)) == [
        ["Region", "Product", "Units"],
        ["---", "---", "---"],
        ["EU", "Cable", "12"],
        ["", "Hub", "7"],
        ["", "Dock", "3"],
    ]


def test_a_rowspan_of_zero_stops_at_the_end_of_its_row_group():
    """The next group starts a fresh grid, so its rows keep the first column."""

    html = (
        "<table><thead><tr><th>Region</th><th>Units</th></tr></thead>"
        "<tbody><tr><td rowspan='0'>EU</td><td>12</td></tr><tr><td>7</td></tr></tbody>"
        "<tfoot><tr><td>Total</td><td>19</td></tr></tfoot></table>"
    )

    rows = _table_rows(_markdown(html))

    assert rows[2:4] == [["EU", "12"], ["", "7"]]
    # markdownify writes a separator next to a <tfoot> row, so the footer is
    # found by its content rather than by its position.
    assert ["Total", "19"] in rows


def test_span_values_int_cannot_read_do_not_break_the_table():
    """``²`` passes str.isdigit() but not int(), and so does a run past Python's
    conversion limit. A browser reads ``²`` as no span; a long run is clamped."""
    html = "<table><tr><th>A</th><th>B</th></tr><tr><td {}>x</td><td>y</td></tr><tr><td>{}</td></tr></table>"
    huge = "1" + "0" * 5000

    assert _table_rows(_markdown(html.format("rowspan='²'", "z</td><td>w")))[2:] == [["x", "y"], ["z", "w"]]
    assert _table_rows(_markdown(html.format("colspan='²'", "z</td><td>w")))[2:] == [["x", "y"], ["z", "w"]]
    assert _table_rows(_markdown(html.format(f"rowspan='{huge}'", "w")))[2:] == [["x", "y"], ["", "w"]]
    wide = _markdown(f"<table><tr><th>A</th></tr><tr><td colspan='{huge}'>x</td></tr></table>")
    assert len(_table_rows(wide)[-1]) == 1000


def test_a_nested_table_does_not_take_the_outer_rowspan():
    """The rows of a table inside a cell are its own grid, not the outer table's."""
    html = (
        "<table><tr><th>Region</th><th>Detail</th></tr>"
        "<tr><td rowspan='2'>EU</td><td><table><tr><td>a</td></tr><tr><td>b</td></tr></table></td></tr>"
        "<tr><td>second</td></tr><tr><td>US</td><td>third</td></tr></table>"
    )

    assert _table_rows(_markdown(html))[-2:] == [["", "second"], ["US", "third"]]


def test_a_numeric_rowspan_stops_at_the_end_of_its_row_group():
    """A rowspan cannot reach into the next row group, so the footer keeps its columns."""
    html = (
        "<table><thead><tr><th>Region</th><th>Units</th></tr></thead>"
        "<tbody><tr><td rowspan='3'>EU</td><td>12</td></tr><tr><td>7</td></tr></tbody>"
        "<tfoot><tr><td>Total</td><td>19</td></tr></tfoot></table>"
    )

    rows = _table_rows(_markdown(html))
    assert rows[2:4] == [["EU", "12"], ["", "7"]]
    assert ["Total", "19"] in rows


def test_a_rowspan_inside_a_page_element_is_filled():
    """The web extractor converts one element of a page, such as its ``<article>``."""
    html = (
        "<html><body><article><table><tr><th>Region</th><th>Units</th></tr>"
        "<tr><td rowspan='2'>EU</td><td>12</td></tr><tr><td>7</td></tr></table></article></body></html>"
    )
    article = BeautifulSoup(html, "html.parser").find("article")

    assert _table_rows(soup_to_markdown(article))[2:] == [["EU", "12"], ["", "7"]]


def test_a_rowspan_of_zero_without_a_row_group_covers_the_table():
    html = (
        "<table><tr><th>A</th><th>B</th></tr>"
        "<tr><td rowspan='0'>x</td><td>1</td></tr><tr><td>2</td></tr></table>"
    )

    assert _table_rows(_markdown(html))[3] == ["", "2"]


def test_a_rowspan_of_zero_stays_inside_the_span_budget():
    """The budget bounds ``rowspan="0"`` the way it bounds a numeric span."""

    html = (
        "<table><tr><td rowspan='0' colspan='1000'>x</td></tr>"
        + "<tr><td>a</td></tr>" * 999
        + "</table><p>after</p>"
    )

    markdown = _markdown(html)

    assert len(markdown) < 10 * len(html)
    assert markdown.rstrip().endswith("after")


@pytest.mark.parametrize(
    "html",
    [
        # A table written with no <th> at all: what a Word table converted to
        # HTML looks like, and a great deal of hand-written markup besides.
        "<table><tr><td>Product</td><td>Spec</td></tr><tr><td>Cable</td><td>USB-C</td></tr></table>",
        # The same table wrapped in a <tbody>, which is what a browser's DOM has.
        "<table><tbody><tr><td>Product</td><td>Spec</td></tr>"
        "<tr><td>Cable</td><td>USB-C</td></tr></tbody></table>",
    ],
)
def test_a_table_without_th_keeps_its_first_row_as_the_header(html):
    """Without it the column names are read as data under a blank header."""
    rows = [line for line in soup_to_markdown(BeautifulSoup(html, "html.parser")).splitlines() if line.startswith("|")]

    assert rows == ["| Product | Spec |", "| --- | --- |", "| Cable | USB-C |"]


@pytest.mark.parametrize(
    "html",
    [
        "<table><tr><th>Product</th><th>Spec</th></tr><tr><td>Cable</td><td>USB-C</td></tr></table>",
        "<table><thead><tr><th>Product</th><th>Spec</th></tr></thead>"
        "<tbody><tr><td>Cable</td><td>USB-C</td></tr></tbody></table>",
    ],
)
def test_a_table_that_marks_its_header_is_unchanged(html):
    rows = [line for line in soup_to_markdown(BeautifulSoup(html, "html.parser")).splitlines() if line.startswith("|")]

    assert rows == ["| Product | Spec |", "| --- | --- |", "| Cable | USB-C |"]


def test_the_web_extractor_gives_a_crawled_table_the_same_shape():
    """File and web ingestion are meant to produce the same Markdown."""
    from docsgpt.parser.remote.page_content import extract_page

    html = (
        "<html><head><title>T</title></head><body>"
        "<table><tr><td>Product</td><td>Spec</td></tr>"
        "<tr><td>Cable</td><td>USB-C</td></tr></table></body></html>"
    )

    markdown = extract_page(html, "https://example.com/").text

    rows = [line for line in markdown.splitlines() if line.startswith("|")]
    assert rows == ["| Product | Spec |", "| --- | --- |", "| Cable | USB-C |"]


def test_markup_nested_too_deep_to_convert_keeps_its_text():
    # markdownify converts recursively; a few hundred unclosed tags (which
    # html.parser nests) used to raise RecursionError and lose the file.
    html = "<html><body><h1>Changelog</h1>" + "".join(f"<span>entry {i}\n" for i in range(3000)) + "</body></html>"

    text = soup_to_markdown(BeautifulSoup(html, "html.parser"))

    assert "Changelog" in text
    assert "entry 0" in text and "entry 2999" in text

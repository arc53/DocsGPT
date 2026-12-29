"""The visible text of a visual, tested with the samples that the web app's Markdown is tested with."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from docsgpt.visuals.text import (
    MAX_BLOCKS,
    MAX_CELLS,
    MAX_ROWS,
    PageTooComplex,
    has_broken_table,
    visual_blocks,
    visual_markdown,
    visual_text,
)

SAMPLES = Path(__file__).parents[2] / "frontend/src/conversation/visualText.samples.json"


@pytest.mark.unit
@pytest.mark.parametrize("sample", json.loads(SAMPLES.read_text("utf-8")), ids=lambda sample: sample["name"])
def test_the_samples_shared_with_the_web_app(sample):
    title = sample.get("title", "")
    assert visual_blocks(sample["html"], title) == sample["blocks"]
    if "markdown" in sample:
        assert visual_markdown(sample["html"], title) == sample["markdown"]


@pytest.mark.unit
def test_a_table_without_cells_is_no_markdown_table():
    assert visual_markdown("<table><caption>Fees <table><tr><td>x</table></caption></table><p>end") == "Fees x\n\nend"
    assert visual_markdown("<table><tr></tr><tr><td>x</table>") == "| x |\n| --- |"


@pytest.mark.unit
@pytest.mark.parametrize("html, broken", [
    ("<table><tr>Sep</td><td>12,600</td></tr></table>", True),
    ("<table><tr><td>Q1</td> 18.400</td><td>12.150</td></tr></table>", True),
    ("<table><tbody><tr data-tone=bad>Feb<td>3,900<tr>Mar<td>5,100</table>", True),
    ("<div data-chart=bars><tr><td>Jan</td><td>4,200</td></tr></div>", True),
    ("<table><tr><td>Jan<td>4,200</table><tr><td>Feb<td>3,900", True),
    ("<table><tr><td>Sep<td>12,600<tr><td>Oct<td>9,800</table> after", False),
    ("<template><tr><td>Sep</td></tr></template>", False),
    ("<table>\n<caption>Fees</caption> <tr> <td>1</td> </tr>\n</table>", False),
    ("<table data-chart=bars><tr><th>Status<th>Claims<tr><td>Open<td>12<td>Disputed</table>", True),
    ("<table data-chart=bars><tr><th>Status<th>Claims<tr><td>Open<td>12<tr><td>Disputed</table>", False),
    ("<table data-chart=grouped><tr><th><th colspan=2>2026<tr><td>Fees<td>12<td>5</table>", False),
    ("<table><tr><td colspan=2>x</table><table data-chart=bars><tr><th>Month<th>Fee<tr><td>Jan<td>4<td>99</table>", True),
    ("<table><tr><th>Fees<tr><td>Jan<td>4,200</table>", False),
    ("<p>Sep</p><script>const row = `<table><tr>Sep</td>`</script>", False),
])
def test_a_table_a_browser_would_take_apart(html, broken):
    assert has_broken_table(html) is broken


#: Seconds. A page that is read again and again takes minutes; a slow machine that counts coverage takes 2.
SOON = 5


@pytest.mark.unit
class TestLimits:
    def test_blocks_rows_and_cells_are_cut(self):
        assert len(visual_blocks("<p>x" * (MAX_BLOCKS + 5))) == MAX_BLOCKS
        [table] = visual_blocks("<table>" + ("<tr>" + "<td>x" * (MAX_CELLS + 1)) * (MAX_ROWS + 1) + "</table>")
        assert len(table["rows"]) == MAX_ROWS and {len(row) for row in table["rows"]} == {MAX_CELLS}
        [steps] = visual_blocks("<ol class=steps>" + "<li>x" * (MAX_ROWS + 5) + "</ol>", "Title")
        assert steps["text"] == "Title" + "\nx" * (MAX_ROWS - 1)
        many = visual_blocks("<p>x" * (MAX_BLOCKS - 1) + "<ol class=steps><li>y</ol>", "Title")
        assert len(many) == MAX_BLOCKS and many[0]["text"] == "Title"

    @pytest.mark.parametrize("html", [
        "<div>" * 100_000,
        "<b>" * 100_000,
        "<i><p>" * 5_000,
        "<p>x" * 100_000,
        "<br>" * 60_000,
        "<table><tr><td>" * 15_000,
        "<svg>" * 50_000,
    ])
    def test_a_page_no_browser_reads_quickly_is_refused_at_once(self, html):
        start = time.process_time()
        with pytest.raises(PageTooComplex):
            visual_blocks(html)
        assert time.process_time() - start < SOON

    @pytest.mark.parametrize("html", [
        "<" * 262_144,
        "&" * 262_144,
        "<!--" * 65_536,
        "<p " * 87_381,
        "<p a='" * 43_690,
        "</p " * 65_536,
        "<table>" + "x<!---->" * 32_000,
        "<table>" + "x<tr>" * 9_900,
        "<b>x</b>" * 9_900,
        "<script>" + "</scrip" * 37_000,
        "<svg>" + "<path/>" * 9_900,
        "".join(f"</x{n}>" for n in range(30_000)),
        "\n" * 262_144,
        " \n<!---->" * 29_000,
        "<p a=\"<p " * 29_127,
        "<?" * 131_072,
        "</" * 131_072,
        "<textarea>" + "</textare" * 29_000,
        "<ol class=steps>" + "<li>" * 9_900,
        "<ol class=steps>" + "<li>x" * 9_900,
        "<ol class=steps><li>" + "<p>x" * 9_900,
        "<ol class=steps><li>" * 49,
    ])
    def test_hostile_text_takes_no_longer_than_plain_text(self, html):
        start = time.process_time()
        visual_blocks(html)
        assert time.process_time() - start < SOON


@pytest.mark.unit
class TestVisualText:
    def test_a_line_for_each_block_and_row(self):
        html = (
            "<h2>Fees</h2><table><caption>By month <small>EUR</small></caption>"
            "<tr><th>Month<th>Fee<tr><td>Jan<td>4</table>"
        )
        assert visual_text(html) == "Fees\nBy month, EUR\nMonth | Fee\nJan | 4"

    def test_a_line_for_each_step(self):
        html = '<ol class="steps">' + "<li><b>Filed</b><small>Day 1</small>To the court.</li>" * 300 + "</ol>"
        assert visual_text(html).split("\n") == ["Filed (Day 1): To the court."] * 300

    def test_it_has_what_the_blocks_leave_out(self):
        html = "<svg><text>label</text></svg><table><tr><th>heading</table>" + "<p>x" * MAX_BLOCKS + "<p>last"
        text = visual_text(html)
        assert text.startswith("label\nheading\n") and text.endswith("last")

    def test_it_has_what_a_field_shows(self):
        html = '<label>Name <input placeholder="Your name"></label><input type=button value="Send &gt;"><input>'
        assert visual_text(html) == "Name\nYour name\nSend >"
        assert visual_blocks(html) == [{"kind": "text", "text": "Name"}]

    def test_what_nobody_sees_is_left_out(self):
        assert visual_text("<title>t</title><script>s</script><p hidden>h</p><p>seen") == "seen"

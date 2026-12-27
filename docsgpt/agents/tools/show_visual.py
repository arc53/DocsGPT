"""show_visual: the model shows a small HTML page (a chart, a calculator, a timeline) inside its answer.

Offered only to a chat turn whose client draws visuals (``ToolExecutor.offers_visuals``).
The executor runs it (``ToolExecutor._show_visual``): it stores the page and
takes it out of the call, so this module only holds what the model reads.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from docsgpt.agents.tools.action_contracts import contract, scalar
from docsgpt.agents.tools.base import Tool

SHOW_VISUAL = "show_visual"

DESCRIPTION = """\
Show a small page inside your answer. Answer data with a trend or comparison with a chart: call this first, unasked, instead of a Markdown table. Also use it to try other numbers, or when a timeline or side-by-side view beats text. Not for a single fact. Terms, lists and exact values to look up stay a Markdown table in your reply. A diagram of boxes and arrows (a flow, a sequence, states, an org chart) goes into `mermaid`, never into `html`, and only when the user asks for one or it is clearly the best way to answer. Make sure its syntax is valid.

One idea, under 500px high, in the language of the answer. No links, and no sentences about what the data shows: those go in your reply.

`html` is body content, with an inline <script> if needed; nothing loads from the internet. Plain elements already look like the app: CSS for layout only, no page background, outer card or fonts. Colours only var(--chart-1) to var(--chart-5), --success, --destructive-text, --muted-foreground for text only, --border for lines only, and --muted behind text. A box is <div class="card">.

A chart is a table, drawn for you. Never draw one yourself:
<table data-chart="columns" lang="en"><caption>Late fees by month <small>EUR, 2026</small></caption><thead><tr><th>Month</th><th>Fees</th></tr></thead><tbody><tr><td>Jan</td><td>4,200</td></tr><tr><td>Feb</td><td>5,100</td></tr></tbody></table>
data-chart is one of columns (up to 12 periods), line (more, or two years), bars (compare names), stacked, grouped (several number columns), share (parts of a whole). One unit per chart: no counts next to euros. Cells as people read them: 4,200, +12%. Seldom needed on a tr or th: data-focus for the one that matters, data-tone="good|careful|bad" for paid, open, disputed. When a script changes cells, the chart redraws. Write the first numbers into the table yourself: Copy and export read them from there.

A calculator has sliders, not number fields. It starts at a typical case and charts the whole range:
<label>Days late <output id="days-out">7</output><input id="days" type="range"></label>
<div class="stat"><span>Fee</span><b id="fee">€420</b></div>

Steps in time; what depends on an answer goes side by side:
<ol class="steps"><li><b>Claim filed</b><small>Day 1</small>Text</li><li><b>They answer</b><div class="grid"><div class="card">If yes</div><div class="card">If no</div></div></li></ol>

Works from 330 to 720px wide. Use only numbers you have."""

#: Ends ``run_code``'s description in a turn that also has ``show_visual``.
CODE_NOTE = (
    "\nA chart for your answer: print its numbers here, then draw it with show_visual instead of matplotlib. Save a "
    "chart as an image only when the user asks for an image or a file."
)


class ShowVisualTool(Tool):
    """Visuals
    Shows charts and small calculators in an answer.
    """

    internal = True
    output_tokens = 16_000
    announces_start = True
    action_contracts = {SHOW_VISUAL: contract(scalar("string", "Whether the visual is shown."), read_only=False)}

    def __init__(self, config: Optional[Dict[str, Any]] = None) -> None:
        pass

    def execute_action(self, action_name: str, **kwargs: Any) -> str:
        """Never reached: ``ToolExecutor`` runs the call itself."""
        raise NotImplementedError("ToolExecutor runs show_visual")

    def get_actions_metadata(self) -> List[Dict[str, Any]]:
        """The one action, its ``title`` first so that it is known while the page is still being written."""
        return [
            {
                "name": SHOW_VISUAL,
                "access": "read",
                "description": DESCRIPTION,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "description": "What the visual shows, in a few words."},
                        "html": {"type": "string", "description": "The page's body content."},
                        # Small models draw every diagram with this tool, whatever its text says. Here they write
                        # good Mermaid, and ``checked_page`` sends it on to the reply, where the app draws it.
                        "mermaid": {
                            "type": "string",
                            "description": "Instead of html, for a diagram of boxes and arrows or when asked for "
                            "Mermaid: its Mermaid source.",
                        },
                    },
                    "required": ["title"],
                },
            }
        ]

    def get_config_requirements(self) -> Dict[str, Any]:
        """It has nothing to configure."""
        return {}

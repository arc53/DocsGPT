"""The page a visual runs in, built from the files in ``frame_src``.

A visual is HTML and JavaScript a model wrote, possibly from a document an
attacker wrote, so it runs in two nested frames under the policy below. The
page is the same for everybody and holds no user data: the web app sends the
visual to it as a message. ``frame_src/README.md`` says what a visual can and
cannot do and what each file is for.
"""

from __future__ import annotations

import base64
import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

SOURCES = Path(__file__).parent / "frame_src"

# Joined in this order into one script, inside one function: nothing of it is a global the visual could change.
INNER_SCRIPTS = (
    "loop-guard.js",
    "numbers.js",
    "chart-data.js",
    "chart-drawing.js",
    "charts.js",
    "pictures.js",
    "inner-frame.js",
)

_PAGE = """<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>Visual</title>
<style>
html, body { margin: 0; height: 100%; background: transparent; }
iframe { display: block; width: 100%; height: 100%; border: 0; }
</style>
</head>
<body><script>__OUTER_SCRIPT__</script></body>
</html>
"""


class FramePage(NamedTuple):
    """The page and what it is served with."""

    html: str
    inner_script: str
    headers: dict[str, str]
    headers_without_scripts: dict[str, str]


def _read(name: str) -> str:
    return (SOURCES / name).read_text(encoding="utf-8")


def csp_hash(script: str) -> str:
    """The CSP source that lets exactly this script run."""
    return f"'sha256-{base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()}'"


def js_string(text: str) -> str:
    """``text`` as a JavaScript string; ``<`` is escaped so it cannot end the script element."""
    return json.dumps(text).replace("<", "\\u003c")


def page_headers(policy: list[str]) -> dict[str, str]:
    """What every page of ours for foreign content is served with; the file viewer uses it too.

    Args:
        policy: The directives of its Content-Security-Policy.

    Returns:
        The headers by name.
    """
    return {
        "Content-Type": "text/html; charset=utf-8",
        # No frame-ancestors: it would blank the visuals of an installation shown in another site's frame,
        # and the page holds nothing to protect from such a site.
        "Content-Security-Policy": "; ".join(policy),
        # Chrome and Edge from 152: no connection of any kind, whatever asks for it.
        "Connection-Allowlist": "()",
        # Firefox: no name lookups for addresses on the page.
        "X-DNS-Prefetch-Control": "off",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "Permissions-Policy": (
            "camera=(), microphone=(), geolocation=(), clipboard-read=(), clipboard-write=(), autoplay=(), "
            "picture-in-picture=(), fullscreen=()"
        ),
        # Kept by the browser but asked for each time (a 304): an updated app must not talk to an older frame.
        "Cache-Control": "public, no-cache",
    }


def _headers(outer_script: str, inner_script: str, *, visual_scripts: bool) -> dict[str, str]:
    """The page's headers.

    Args:
        outer_script: The script of the page itself.
        inner_script: The first script of the frame it makes, which inherits the policy.
        visual_scripts: Whether the visual's own scripts may run.

    Returns:
        The headers by name.
    """
    # Only our two scripts can start. The visual's scripts have no other way in than the inner one, which
    # runs them with eval; without 'unsafe-eval' the browser itself refuses them.
    script_src = f"script-src {csp_hash(outer_script)} {csp_hash(inner_script)}"
    if visual_scripts:
        script_src += " 'unsafe-eval'"
    policy = [
        # Also when somebody opens the address by itself in a tab.
        "sandbox allow-scripts allow-forms",
        "default-src 'none'",
        script_src,
        "style-src 'unsafe-inline'",
        "img-src blob:",
        "font-src data:",
        # No media-src: a playlist in a data: address is itself a list of addresses to load.
        # Keeps the inner frame from going anywhere: its address is this page's business.
        "frame-src 'none'",
        "form-action 'none'",
        "base-uri 'none'",
        # Every piece of HTML a script makes passes the filter in inner-frame.js.
        "require-trusted-types-for 'script'",
        "trusted-types default",
    ]
    return page_headers(policy)


def outer_script_for(inner_script: str, style: str, *, document: bool = False) -> str:
    """Build the outer frame with the renderer and message set chosen by the server."""
    return (
        _read("outer-frame.js")
        .replace("__DOCUMENT_PREVIEW__", json.dumps(document))
        .replace("__INNER_SCRIPT__", js_string(inner_script))
        .replace("__STYLE__", js_string(style))
    )


@lru_cache(maxsize=1)
def frame_page() -> FramePage:
    """The page, built once per process.

    Returns:
        The HTML, the inner script the policy names, and the headers with and
        without the visual's own scripts.
    """
    inner_script = "(() => {\n'use strict';\n" + "\n".join(_read(name) for name in INNER_SCRIPTS) + "})();\n"
    outer_script = outer_script_for(inner_script, _read("visual.css"))
    return FramePage(
        html=_PAGE.replace("__OUTER_SCRIPT__", outer_script),
        inner_script=inner_script,
        headers=_headers(outer_script, inner_script, visual_scripts=True),
        headers_without_scripts=_headers(outer_script, inner_script, visual_scripts=False),
    )

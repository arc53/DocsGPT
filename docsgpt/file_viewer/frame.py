"""The page a Word, Excel, PowerPoint or PDF file is shown in, built from the files in ``frame_src``.

The viewers that read a file are big packages of other people, so they run in
two nested frames under the policy below. The page is the same for everybody
and holds no user data: the web app sends the viewer, its fonts and the file to
it as messages. ``frame_src/README.md`` says what each script is for.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

from docsgpt.visuals.frame import SOURCES as VISUAL_SOURCES
from docsgpt.visuals.frame import csp_hash, js_string, outer_script_for, page_headers

SOURCES = Path(__file__).parent / "frame_src"

# Joined in this order into one script, inside one function.
INNER_SCRIPTS = (
    "guards.js",
    "pictures.js",
    "fit.js",
    "fonts.js",
    "links.js",
    "office.js",
    "pdf.js",
    "inner-frame.js",
)

_PAGE = """<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>File</title>
<style>
html, body { margin: 0; height: 100%; overflow: hidden; background: transparent; }
iframe { display: block; width: 100%; height: 100%; border: 0; }
</style>
</head>
<body><script>__OUTER_SCRIPT__</script></body>
</html>
"""


class ViewerPage(NamedTuple):
    """The page and what it is served with."""

    html: str
    inner_script: str
    headers: dict[str, str]


def _read(name: str) -> str:
    return (SOURCES / name).read_text(encoding="utf-8")


def _policy(outer_script: str, inner_script: str) -> list[str]:
    """The page's Content-Security-Policy; the inner frame and the workers inherit it.

    Args:
        outer_script: The script of the page itself.
        inner_script: The first script of the frame it makes.

    Returns:
        The directives.
    """
    return [
        # Also when somebody opens the address by itself in a tab.
        "sandbox allow-scripts",
        "default-src 'none'",
        # Our two scripts, and what the app handed over as bytes.
        f"script-src {csp_hash(outer_script)} {csp_hash(inner_script)} blob:",
        "worker-src blob:",
        "style-src 'unsafe-inline'",
        "img-src blob:",
        # Fonts come as bytes, which need no font-src.
        "frame-src 'none'",
        "form-action 'none'",
        "base-uri 'none'",
        # No text becomes HTML, and only the viewer's own files become scripts (guards.js).
        "require-trusted-types-for 'script'",
        "trusted-types default",
    ]


@lru_cache(maxsize=1)
def viewer_page() -> ViewerPage:
    """The page, built once per process.

    Returns:
        The HTML, the inner script the policy names, and the headers.
    """
    inner_script = (
        "(() => {\n'use strict';\n"
        + "\n".join(_read(name) for name in INNER_SCRIPTS).replace(
            "__WORKER_GUARDS__", js_string(_read("worker-guards.js"))
        )
        + "})();\n"
    )
    outer_script = (
        _read("outer-frame.js")
        .replace("__INNER_SCRIPT__", js_string(inner_script))
        .replace("__STYLE__", js_string(_read("viewer.css")))
    )
    return ViewerPage(
        html=_PAGE.replace("__OUTER_SCRIPT__", outer_script),
        inner_script=inner_script,
        headers=page_headers(_policy(outer_script, inner_script)),
    )


@lru_cache(maxsize=1)
def document_page() -> ViewerPage:
    """Build the static HTML, SVG and diagram viewer, independent of chat visuals."""
    pictures = (VISUAL_SOURCES / "pictures.js").read_text(encoding="utf-8")
    inner = "(() => {\n'use strict';\n" + pictures + "\n" + _read("document.js") + "})();\n"
    outer = outer_script_for(inner, _read("document.css"), document=True)
    policy = [
        "sandbox allow-scripts",
        "default-src 'none'",
        f"script-src {csp_hash(outer)} {csp_hash(inner)}",
        "style-src 'unsafe-inline'",
        "img-src blob:",
        "font-src data:",
        "frame-src 'none'",
        "form-action 'none'",
        "base-uri 'none'",
        "require-trusted-types-for 'script'",
        "trusted-types default",
    ]
    return ViewerPage(
        html=_PAGE.replace("__OUTER_SCRIPT__", outer),
        inner_script=inner,
        headers=page_headers(policy),
    )

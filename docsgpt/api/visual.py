"""``GET /api/visual``: the page the web app shows a visual in (``docsgpt/visuals/frame.py``).

Public and the same for everybody. It sits under ``/api`` because the bundled
web UI answers every other first path segment itself.
"""

from __future__ import annotations

import hashlib

from flask import Blueprint, Response, request

from docsgpt.visuals.frame import frame_page

visual_bp = Blueprint("visual", __name__)


def page_response(html: str, headers: dict[str, str]) -> Response:
    """A page that is the same for everybody, or a 304 when the browser has it already.

    Args:
        html: The page.
        headers: What it is served with.

    Returns:
        The answer to the current request.
    """
    response = Response(html, headers=headers)
    # Over the headers too: when only the policy changes, a browser must not keep the page with the old one.
    response.set_etag(hashlib.sha256("\n".join([html, *headers.values()]).encode()).hexdigest())
    return response.make_conditional(request)


@visual_bp.route("/api/visual")
def visual_frame() -> Response:
    """The frame page; with ``?scripts=off`` the browser refuses the visual's own scripts."""
    page = frame_page()
    headers = page.headers_without_scripts if request.args.get("scripts") == "off" else page.headers
    return page_response(page.html, headers)

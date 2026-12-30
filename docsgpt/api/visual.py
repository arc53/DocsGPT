"""``GET /api/visual``: the page the web app shows a visual in (``docsgpt/visuals/frame.py``).

Public and the same for everybody. It sits under ``/api`` because the bundled
web UI answers every other first path segment itself.
"""

from __future__ import annotations

import hashlib

from flask import Blueprint, Response, request

from docsgpt.visuals.frame import frame_page

visual_bp = Blueprint("visual", __name__)


@visual_bp.route("/api/visual")
def visual_frame() -> Response:
    """The frame page; with ``?scripts=off`` the browser refuses the visual's own scripts."""
    page = frame_page()
    headers = page.headers_without_scripts if request.args.get("scripts") == "off" else page.headers
    response = Response(page.html, headers=headers)
    # Over the headers too: when only the policy changes, a browser must not keep the page with the old one.
    response.set_etag(hashlib.sha256("\n".join([page.html, *headers.values()]).encode()).hexdigest())
    return response.make_conditional(request)

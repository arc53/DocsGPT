"""``GET /api/file-viewer``: the page the web app shows a file in (``docsgpt/file_viewer/frame.py``).

Public and the same for everybody, like ``/api/visual``.
"""

from __future__ import annotations

from flask import Blueprint, Response

from docsgpt.api.visual import page_response
from docsgpt.file_viewer.frame import viewer_page

file_viewer_bp = Blueprint("file_viewer", __name__)


@file_viewer_bp.route("/api/file-viewer")
def file_viewer_frame() -> Response:
    """The frame page. Nothing in the request changes it."""
    page = viewer_page()
    return page_response(page.html, page.headers)

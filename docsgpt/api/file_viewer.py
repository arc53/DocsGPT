"""``GET /api/file-viewer``: the page the web app shows a file in (``docsgpt/file_viewer/frame.py``).

Public and the same for everybody, like ``/api/visual``.
"""

from __future__ import annotations

from flask import Blueprint, Response, request

from docsgpt.api.visual import page_response
from docsgpt.file_viewer.frame import document_page, viewer_page

file_viewer_bp = Blueprint("file_viewer", __name__)


@file_viewer_bp.route("/api/file-viewer")
def file_viewer_frame() -> Response:
    """Serve the static document reader or the Office and PDF viewer."""
    page = document_page() if request.args.get("mode") == "document" else viewer_page()
    return page_response(page.html, page.headers)

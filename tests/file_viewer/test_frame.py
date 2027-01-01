"""The page a file is shown in: one static page, its Content-Security-Policy and the ways it is served."""

import base64
import hashlib
import re

import pytest
from a2wsgi import WSGIMiddleware
from starlette.testclient import TestClient

from docsgpt.file_viewer.frame import INNER_SCRIPTS, SOURCES, viewer_page
from docsgpt.ui import StaticUI

URL = "/api/file-viewer"

CONTENT_SECURITY_POLICY = (
    "sandbox allow-scripts; default-src 'none'; script-src {outer} {inner} blob:; worker-src blob:; "
    "style-src 'unsafe-inline'; img-src blob:; frame-src 'none'; "
    "form-action 'none'; base-uri 'none'; require-trusted-types-for 'script'; trusted-types default"
)


@pytest.fixture
def client():
    from docsgpt.app import app

    return app.test_client()


def _script_hash(script: str) -> str:
    return f"'sha256-{base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()}'"


def _outer_script(page: str) -> str:
    """The one script of the page, as a browser cuts it out."""
    (script,) = re.findall(r"<script>(.*?)</script>", page, re.S)
    return script


@pytest.mark.unit
class TestHeaders:
    def test_policy_names_the_scripts_of_the_page(self, client):
        response = client.get(URL)

        assert response.status_code == 200
        assert response.headers["Content-Type"] == "text/html; charset=utf-8"
        assert response.headers["Content-Security-Policy"] == CONTENT_SECURITY_POLICY.format(
            outer=_script_hash(_outer_script(response.text)), inner=_script_hash(viewer_page().inner_script)
        )

    def test_scripts_come_from_the_app_only(self, client):
        policy = client.get(URL).headers["Content-Security-Policy"]

        assert "strict-dynamic" not in policy
        assert "nonce-" not in policy
        assert "http" not in policy

    def test_no_code_from_text(self, client):
        assert "unsafe-eval" not in client.get(URL).headers["Content-Security-Policy"]

    def test_the_other_headers(self, client):
        headers = client.get(URL).headers

        assert headers["Connection-Allowlist"] == "()"
        assert headers["X-DNS-Prefetch-Control"] == "off"
        assert headers["Referrer-Policy"] == "no-referrer"
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert headers["Permissions-Policy"] == (
            "camera=(), microphone=(), geolocation=(), clipboard-read=(), clipboard-write=(), autoplay=(), "
            "picture-in-picture=(), fullscreen=()"
        )
        # An installation may itself be shown in another site's frame.
        assert "frame-ancestors" not in headers["Content-Security-Policy"]
        assert "X-Frame-Options" not in headers


@pytest.mark.unit
class TestCaching:
    def test_one_public_copy_for_everybody(self, client):
        response = client.get(URL)

        assert response.headers["Cache-Control"] == "public, no-cache"
        assert "Set-Cookie" not in response.headers

    def test_an_unchanged_page_is_not_sent_again(self, client):
        etag = client.get(URL).headers["ETag"]

        assert client.get(URL, headers={"If-None-Match": etag}).status_code == 304

    def test_nothing_in_the_request_changes_the_page(self, client):
        assert client.get(f"{URL}?file=1&scripts=off", headers={"Origin": "null"}).data == client.get(URL).data


@pytest.mark.unit
class TestServing:
    @pytest.mark.parametrize("auth_type", [None, "session_jwt", "oidc"])
    def test_needs_no_login(self, client, monkeypatch, auth_type):
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "AUTH_TYPE", auth_type)

        assert client.get(URL).status_code == 200

    def test_served_by_the_asgi_app(self, client):
        from docsgpt.asgi import asgi_app

        response = TestClient(asgi_app).get(URL)

        assert response.status_code == 200
        assert response.content == client.get(URL).data
        assert response.headers["content-security-policy"] == client.get(URL).headers["Content-Security-Policy"]

    def test_the_web_ui_does_not_take_the_path(self, tmp_path):
        from docsgpt.app import app

        (tmp_path / "index.html").write_text("web ui")
        served = StaticUI.wrap(WSGIMiddleware(app), app.url_map, static_dir=tmp_path)

        assert "web ui" not in TestClient(served).get(URL).text


@pytest.mark.unit
class TestSources:
    def test_no_placeholder_is_left(self):
        assert not re.search(r"__[A-Z]+_[A-Z_]+__|__STYLE__", viewer_page().html)

    def test_nothing_ends_the_inner_script_early(self):
        """The inner script is written into a script element, where these would end or change it."""
        assert not re.search(r"</script|<!--", viewer_page().inner_script, re.I)

    def test_the_guards_come_first(self):
        assert INNER_SCRIPTS[0] == "guards.js"

    def test_every_script_is_used(self):
        others = {"outer-frame.js", "worker-guards.js", "document.js"}

        assert {path.name for path in SOURCES.glob("*.js")} == {*INNER_SCRIPTS, *others}


@pytest.mark.unit
class TestDocumentPreview:
    def test_uses_the_document_renderer_and_its_own_headers(self, client):
        from docsgpt.file_viewer.frame import document_page

        response = client.get(f"{URL}?mode=document")
        page = document_page()
        assert response.text == page.html
        assert response.headers["Content-Security-Policy"] == (
            "sandbox allow-scripts; default-src 'none'; "
            f"script-src {_script_hash(_outer_script(page.html))} {_script_hash(page.inner_script)}; "
            "style-src 'unsafe-inline'; img-src blob:; font-src data:; frame-src 'none'; "
            "form-action 'none'; base-uri 'none'; require-trusted-types-for 'script'; trusted-types default"
        )
        assert "startCharts" not in page.inner_script
        assert "background: #fff" in page.html
        assert not re.search(r"__[A-Z_]+__", page.html)
        assert not re.search(r"</script|<!--", page.inner_script, re.I)

    def test_document_and_office_pages_cache_separately(self, client):
        etag = client.get(URL).headers["ETag"]
        response = client.get(f"{URL}?mode=document", headers={"If-None-Match": etag})

        assert response.status_code == 200
        assert response.headers["ETag"] != etag
        assert "Set-Cookie" not in response.headers
        assert response.headers["Referrer-Policy"] == "no-referrer"

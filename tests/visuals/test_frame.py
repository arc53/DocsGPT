"""The page a visual runs in: one static page, its Content-Security-Policy and the ways it is served."""

import base64
import hashlib
import re

import pytest
from a2wsgi import WSGIMiddleware
from starlette.testclient import TestClient

from docsgpt.ui import StaticUI
from docsgpt.visuals.frame import frame_page

ON = "/api/visual"
OFF = "/api/visual?scripts=off"

CONTENT_SECURITY_POLICY = (
    "sandbox allow-scripts allow-forms; default-src 'none'; script-src {outer} {inner} 'unsafe-eval'; "
    "style-src 'unsafe-inline'; img-src data: blob:; font-src data:; frame-src 'none'; "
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
        response = client.get(ON)

        assert response.status_code == 200
        assert response.headers["Content-Type"] == "text/html; charset=utf-8"
        assert response.headers["Content-Security-Policy"] == CONTENT_SECURITY_POLICY.format(
            outer=_script_hash(_outer_script(response.text)), inner=_script_hash(frame_page().inner_script)
        )

    def test_without_scripts_the_browser_refuses_code_from_text(self, client):
        on, off = client.get(ON), client.get(OFF)

        assert "'unsafe-eval'" not in off.headers["Content-Security-Policy"]
        assert off.headers["Content-Security-Policy"] == on.headers["Content-Security-Policy"].replace(
            " 'unsafe-eval'", ""
        )
        assert off.data == on.data

    @pytest.mark.parametrize("url", [ON, OFF])
    def test_the_other_headers(self, client, url):
        headers = client.get(url).headers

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
        response = client.get(ON)

        assert response.headers["Cache-Control"] == "public, no-cache"
        assert "Set-Cookie" not in response.headers

    def test_an_unchanged_page_is_not_sent_again(self, client):
        etag = client.get(ON).headers["ETag"]

        assert client.get(ON, headers={"If-None-Match": etag}).status_code == 304

    def test_a_page_with_another_policy_is_sent_again(self, client):
        etag = client.get(ON).headers["ETag"]

        assert client.get(OFF, headers={"If-None-Match": etag}).status_code == 200


@pytest.mark.unit
class TestServing:
    @pytest.mark.parametrize("auth_type", [None, "session_jwt", "oidc"])
    def test_needs_no_login(self, client, monkeypatch, auth_type):
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "AUTH_TYPE", auth_type)

        assert client.get(ON).status_code == 200

    def test_served_by_the_asgi_app(self, client):
        from docsgpt.asgi import asgi_app

        response = TestClient(asgi_app).get(OFF)

        assert response.status_code == 200
        assert response.content == client.get(OFF).data
        assert response.headers["content-security-policy"] == client.get(OFF).headers["Content-Security-Policy"]

    def test_the_web_ui_does_not_take_the_path(self, tmp_path):
        from docsgpt.app import app

        (tmp_path / "index.html").write_text("web ui")
        served = StaticUI.wrap(WSGIMiddleware(app), app.url_map, static_dir=tmp_path)

        assert "web ui" not in TestClient(served).get(ON).text


@pytest.mark.unit
class TestSources:
    def test_no_placeholder_is_left(self):
        assert "__INNER_SCRIPT__" not in frame_page().html
        assert "__STYLE__" not in frame_page().html

    def test_nothing_ends_the_inner_script_early(self):
        """The inner script is written into a script element, where these would end or change it."""
        assert not re.search(r"</script|<!--", frame_page().inner_script, re.I)

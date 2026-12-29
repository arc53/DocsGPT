"""Admin > Defaults > Visuals: who may switch visuals on, off, or to "without scripts", and what is recorded."""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import patch

import pytest
from sqlalchemy import text

from docsgpt.core.settings import settings
from docsgpt.visuals import mode

URL = "/api/admin/defaults/visuals"


@pytest.fixture
def client():
    from docsgpt.app import app as flask_app

    flask_app.config["TESTING"] = True
    return flask_app.test_client()


@pytest.fixture
def db(pg_conn, monkeypatch):
    @contextmanager
    def yielding():
        yield pg_conn

    for target in ("api.admin.defaults.db_readonly", "api.admin.defaults.db_session", "visuals.mode.db_readonly"):
        monkeypatch.setattr(f"docsgpt.{target}", yielding)
    monkeypatch.setattr(settings, "INLINE_VISUALS", "no_scripts")
    return pg_conn


@contextmanager
def _as(sub, *roles):
    with patch("docsgpt.app.handle_auth", return_value={"sub": sub}), patch(
        "docsgpt.app.resolve_roles", return_value=list(roles) or ["user"]
    ):
        yield


def _admin():
    return _as("admin1", "admin", "user")


@pytest.mark.unit
class TestAdminVisuals:
    @pytest.mark.parametrize("method", ["get", "put"])
    def test_unauthenticated(self, client, method):
        with patch("docsgpt.app.handle_auth", return_value=None):
            assert getattr(client, method)(URL, json={}).status_code == 401

    @pytest.mark.parametrize("method", ["get", "put"])
    def test_non_admin_forbidden(self, client, db, method):
        with _as("member"):
            assert getattr(client, method)(URL, json={"mode": "on"}).status_code == 403
        assert mode.read(db) == "no_scripts"

    def test_the_environment_gives_the_start_value(self, client, db):
        with _admin():
            resp = client.get(URL)
        assert resp.status_code == 200
        assert resp.json == {"success": True, "mode": "no_scripts"}

    def test_a_save_wins_over_the_environment_and_is_audited_once(self, client, db):
        with _admin():
            resp = client.put(URL, json={"mode": "on"})
            again = client.put(URL, json={"mode": "on"})
            assert client.get(URL).json == resp.json == again.json == {"success": True, "mode": "on"}
        rows = db.execute(text("SELECT actor_id, metadata FROM auth_events WHERE event = 'visuals_set'")).fetchall()
        assert len(rows) == 1, "an unchanged save records nothing"
        assert rows[0][0] == "admin1"
        assert rows[0][1]["changes"] == {"mode": ["no_scripts", "on"]}

    def test_the_next_chat_of_this_process_follows_a_save_at_once(self, client, db):
        assert mode.current() == "no_scripts"
        with _admin():
            client.put(URL, json={"mode": "off"})
        assert mode.current() == "off"

    @pytest.mark.parametrize("body", [{}, {"mode": None}, {"mode": "yes"}, {"mode": ["on"]}, []])
    def test_put_validates(self, client, db, body):
        with _admin():
            resp = client.put(URL, json=body)
        assert resp.status_code == 400 and resp.json["success"] is False
        assert mode.read(db) == "no_scripts"

    def test_tokens_are_refused(self):
        from docsgpt.api.pat.rules import is_denied

        assert is_denied(URL, "GET") and is_denied(URL, "PUT")

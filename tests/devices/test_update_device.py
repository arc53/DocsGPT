"""Device PATCH validation and ordering of overlapping settings changes."""

from __future__ import annotations

from contextlib import nullcontext

import pytest
from flask import Flask, request
from sqlalchemy import Connection

from docsgpt.api.devices import routes as routes_module
from docsgpt.storage.db.repositories.devices import DevicesRepository


@pytest.fixture
def app():
    return Flask(__name__)


def _call_update(app: Flask, body, device_id: str = "dev_abc"):
    with app.test_request_context(
        f"/api/devices/{device_id}", method="PATCH", json=body,
    ):
        from flask import request as flask_request

        flask_request.decoded_token = {"sub": "user_abc"}
        return routes_module.update_device(device_id)


def test_patch_rejects_null_name(app):
    response = _call_update(app, {"name": None})
    assert response.status_code == 400
    assert response.get_json()["error"] == "invalid_name"


def test_patch_rejects_blank_name(app):
    response = _call_update(app, {"name": "  "})
    assert response.status_code == 400
    assert response.get_json()["error"] == "invalid_name"


def test_patch_rejects_non_string_name(app):
    response = _call_update(app, {"name": 123})
    assert response.status_code == 400
    assert response.get_json()["error"] == "invalid_name"


def test_patch_rejects_null_description(app):
    response = _call_update(app, {"description": None})
    assert response.status_code == 400
    assert response.get_json()["error"] == "invalid_description"


def test_patch_rejects_non_string_description(app):
    response = _call_update(app, {"description": ["x"]})
    assert response.status_code == 400
    assert response.get_json()["error"] == "invalid_description"


def test_patch_still_validates_approval_mode(app):
    response = _call_update(app, {"approval_mode": "bogus"})
    assert response.status_code == 400
    assert response.get_json()["error"] == "invalid_approval_mode"


def test_patch_empty_body_is_no_fields(app):
    response = _call_update(app, {})
    assert response.status_code == 400
    assert response.get_json()["error"] == "no_fields"


def test_patch_requires_object(app: Flask) -> None:
    """A non-object request cannot supply a revision."""
    assert _call_update(app, ["settings_revision"]).status_code == 400


@pytest.mark.parametrize("revision", [-1, 1.5, True, "1", None, 2**63])
def test_invalid_settings_revision(app: Flask, revision: object) -> None:
    """Invalid revisions cannot turn a conditional save into an unconditional one."""
    response = _call_update(app, {"approval_mode": "ask", "settings_revision": revision})
    assert response.status_code == 400
    assert response.get_json()["error"] == "invalid_settings_revision"


def test_delayed_update_cannot_overwrite_a_confirmed_reversal(
    app: Flask, monkeypatch: pytest.MonkeyPatch, pg_conn: Connection,
) -> None:
    """A reversal advances the revision even when the first write hasn't reached the database."""
    monkeypatch.setattr(routes_module, "db_session", lambda: nullcontext(pg_conn))
    monkeypatch.setattr(routes_module, "db_readonly", lambda: nullcontext(pg_conn))
    devices = DevicesRepository(pg_conn)
    devices.create("dev_abc", "user_abc", "Desk", machine_pubkey_fingerprint="abc", token_hash="abc")
    with app.test_request_context("/api/devices/dev_abc"):
        request.decoded_token = {"sub": "user_abc"}
        initial = routes_module.get_device("dev_abc").get_json()
    assert initial["settings_revision"] == 0
    delayed = {"approval_mode": "full", "settings_revision": 0}
    devices.touch_last_seen("dev_abc")
    reversal = _call_update(app, {"approval_mode": "ask", "settings_revision": 0})
    assert reversal.status_code == 200
    assert reversal.get_json()["settings_revision"] == 1
    stale = _call_update(app, delayed)
    assert stale.status_code == 409
    assert stale.get_json()["error"] == "device_revision_conflict"
    assert devices.get("dev_abc")["approval_mode"] == "ask"

    # A client without revision support still invalidates older snapshots.
    legacy = _call_update(app, {"approval_mode": "full"})
    assert legacy.get_json()["settings_revision"] == 2
    assert _call_update(app, {"approval_mode": "ask", "settings_revision": 1}).status_code == 409
    retry = _call_update(app, {"approval_mode": "ask", "settings_revision": 2})
    assert retry.get_json()["approval_mode"] == "ask"
    assert retry.get_json()["settings_revision"] == 3

    devices.create("other", "someone", "Desk", machine_pubkey_fingerprint="def", token_hash="def")
    assert _call_update(app, delayed, "other").status_code == 404
    assert _call_update(app, delayed, "missing").status_code == 404


def test_patch_valid_name_trimmed_and_persisted(app, monkeypatch):
    """A valid PATCH trims the name and writes the stripped value."""
    captured: dict = {}

    class _Repo:
        def __init__(self, _conn):
            pass

        def update(self, _device_id, _user_id, fields, *, expected_revision=None):
            captured.update(fields)
            return True

        def get(self, device_id, user_id=None):
            return {"id": device_id, "name": fields_name(), "description": "", "settings_revision": 1}

    def fields_name():
        return captured.get("name")

    class _Sess:
        def __enter__(self):
            return None

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(routes_module, "DevicesRepository", _Repo)
    monkeypatch.setattr(routes_module, "db_session", _Sess)
    monkeypatch.setattr(
        "docsgpt.api.devices.pairing._upsert_remote_device_user_tool",
        lambda conn, **kwargs: None,
    )

    response = _call_update(app, {"name": "  laptop  ", "description": "  box "})
    assert response.status_code == 200
    assert captured["name"] == "laptop"
    assert captured["description"] == "box"

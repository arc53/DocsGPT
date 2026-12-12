"""PATCH /api/sources/<id>: rename a source and write its description, owner or editor only, audited."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from flask import Flask
from sqlalchemy import text

from docsgpt.storage.db.repositories.sources import SourcesRepository

OWNER = "alice-details"
EDITOR = "bob-details-editor"
VIEWER = "carol-details-viewer"


@pytest.fixture
def app():
    return Flask(__name__)


@contextmanager
def _patch_db(conn):
    @contextmanager
    def _yield():
        yield conn

    with patch("docsgpt.api.user.sources.details.db_session", _yield):
        yield


def _shared_source(pg_conn) -> str:
    """A source OWNER owns, shared with EDITOR as editor and VIEWER as viewer."""
    from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
    from docsgpt.storage.db.repositories.team_resource_grants import TeamResourceGrantsRepository
    from docsgpt.storage.db.repositories.teams import TeamsRepository

    sid = str(SourcesRepository(pg_conn).create("Handbook", user_id=OWNER)["id"])
    for member, level in ((EDITOR, "editor"), (VIEWER, "viewer")):
        team = TeamsRepository(pg_conn).create(f"T-{level}", f"t-{level}-{uuid.uuid4().hex[:8]}", OWNER)
        TeamMembersRepository(pg_conn).add_member(team["id"], member, role="team_member")
        TeamResourceGrantsRepository(pg_conn).grant(
            team["id"], "source", sid, owner_id=OWNER, granted_by=OWNER, access_level=level,
        )
    return sid


def _patch(app, pg_conn, user, sid, body):
    from docsgpt.api.user.sources.details import SourceDetails

    with _patch_db(pg_conn), app.test_request_context(f"/api/sources/{sid}", method="PATCH", json=body):
        from flask import request

        request.decoded_token = {"sub": user} if user else None
        return SourceDetails().patch(sid)


def _audits(pg_conn, actor: str) -> list:
    return pg_conn.execute(
        text("SELECT metadata FROM auth_events WHERE event = 'source.updated' AND actor_id = :a"), {"a": actor}
    ).scalars().all()


def test_the_owner_renames_and_describes(app, pg_conn):
    sid = _shared_source(pg_conn)
    response = _patch(app, pg_conn, OWNER, sid, {"name": "  Staff handbook  ", "description": "Policies for staff."})
    assert response.status_code == 200
    assert response.json["success"] is True
    assert (response.json["name"], response.json["description"]) == ("Staff handbook", "Policies for staff.")
    row = SourcesRepository(pg_conn).get_by_id(sid)
    assert (row["name"], row["description"]) == ("Staff handbook", "Policies for staff.")
    [audit] = _audits(pg_conn, OWNER)
    assert audit["source_id"] == sid and audit["name"] == "Staff handbook"
    assert audit["previous_name"] == "Handbook" and audit["fields"] == ["description", "name"]


def test_an_editor_may_and_a_viewer_may_not(app, pg_conn):
    sid = _shared_source(pg_conn)
    assert _patch(app, pg_conn, EDITOR, sid, {"description": "by the editor"}).status_code == 200
    assert _audits(pg_conn, EDITOR)[0]["owner"] == OWNER
    assert _patch(app, pg_conn, VIEWER, sid, {"name": "mine now"}).status_code == 403
    assert _patch(app, pg_conn, "stranger-details", sid, {"name": "x"}).status_code == 404
    row = SourcesRepository(pg_conn).get_by_id(sid)
    assert (row["name"], row["description"]) == ("Handbook", "by the editor")
    assert _audits(pg_conn, VIEWER) == []


def test_a_field_left_out_keeps_its_value_and_an_empty_description_clears_it(app, pg_conn):
    sid = _shared_source(pg_conn)
    _patch(app, pg_conn, OWNER, sid, {"description": "first"})
    _patch(app, pg_conn, OWNER, sid, {"name": "Renamed"})
    assert SourcesRepository(pg_conn).get_by_id(sid)["description"] == "first"
    _patch(app, pg_conn, OWNER, sid, {"description": "   "})
    assert SourcesRepository(pg_conn).get_by_id(sid)["description"] is None


@pytest.mark.parametrize(
    "body, code",
    [
        ({}, "nothing_to_change"),
        ({"name": "   "}, "invalid_name"),
        ({"name": 5}, "invalid_name"),
        ({"name": "x" * 256}, "invalid_name"),
        ({"description": "x" * 2001}, "invalid_description"),
        ({"description": ["no"]}, "invalid_description"),
    ],
)
def test_a_bad_body_is_refused(app, pg_conn, body, code):
    sid = _shared_source(pg_conn)
    response = _patch(app, pg_conn, OWNER, sid, body)
    assert response.status_code == 400 and response.json["code"] == code


def test_unauthenticated_is_401(app, pg_conn):
    assert _patch(app, pg_conn, None, str(uuid.uuid4()), {"name": "x"}).status_code == 401

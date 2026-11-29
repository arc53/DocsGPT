"""A broken team connection: when it broke, and a member telling the team's Admins about it.

Only the team's owner and Admins can reconnect a team's account. The first break tells them once; a
member who later hits it in chat can tell them again, at most once a day per connection (across members).
The time they were told is kept on the connection (``session_data.reconnect``), so it survives a reload.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from flask import Flask
from sqlalchemy import text

from docsgpt.connectors import service
from docsgpt.security.encryption import encrypt_json
from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository
from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
from docsgpt.storage.db.repositories.teams import TeamsRepository
from docsgpt.workspaces.principal import principal_id


@pytest.fixture
def app():
    return Flask(__name__)


@pytest.fixture
def team(pg_conn):
    """Team Ops: alice owns it; adam and ana are Admins, eddie an Editor, vi a Viewer."""
    row = TeamsRepository(pg_conn).create("Ops", f"ops-{uuid.uuid4().hex[:6]}", "alice")
    tid = str(row["id"])
    members = TeamMembersRepository(pg_conn)
    for user, role in (("alice", "team_admin"), ("adam", "team_admin"), ("ana", "team_admin"),
                       ("eddie", "team_editor"), ("vi", "team_viewer")):
        members.add_member(tid, user, role=role)
    return tid


@contextmanager
def _db(conn):
    @contextmanager
    def _yield():
        yield conn

    with patch.multiple("docsgpt.api.connector.connections", db_session=_yield, db_readonly=_yield), \
            patch.multiple("docsgpt.connectors.service", db_session=_yield, db_readonly=_yield), \
            patch("docsgpt.storage.db.session.db_readonly", _yield):
        yield


def _row(conn, owner, connected_by=None, *, status="connected"):
    return ConnectorSessionsRepository(conn).create(
        owner, "google_drive", connector_key="google_drive", auth_kind="oauth", status=status,
        account_label=f"{uuid.uuid4().hex[:6]}@example.com", connected_by=connected_by,
        encrypted_credentials=encrypt_json({"token_info": {"access_token": "at", "refresh_token": "rt"}}, owner),
    )


def _team_row(conn, team, **kw):
    return _row(conn, principal_id(team), "adam", **kw)


def _get(conn, row):
    return ConnectorSessionsRepository(conn).get(str(row["id"]))


def _call(app, method, cid, user):
    from flask import request

    from docsgpt.api.connector.connections import ConnectionTellAdmins

    with app.test_request_context(f"/api/connections/{cid}/tell-admins", method=method.upper()):
        request.decoded_token = {"sub": user} if user else None
        return getattr(ConnectionTellAdmins(), method)(cid)


class _Deliveries:
    """Captures who each published event reached, by event type."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []

    def __call__(self, user_id, event_type, payload, scope):
        self.calls.append((user_id, event_type, payload))
        return "1-0"

    def recipients(self, event_type="connection.reconnect_needed"):
        return sorted(user for user, kind, _ in self.calls if kind == event_type)


class TestBrokenSince:
    def test_the_first_break_is_stamped_and_listed(self, pg_conn, team):
        row = _team_row(pg_conn, team)
        with _db(pg_conn), patch("docsgpt.events.publisher._deliver", return_value="1-0"):
            service.mark_reconnect_needed(str(row["id"]), "revoked")
        stamped = _get(pg_conn, row)
        since = service.broken_since(stamped)
        assert since is not None
        assert service.serialize_connection(stamped)["broken_since"] == since

    def test_a_later_failure_keeps_the_first_breaks_time(self, pg_conn, team):
        row = _team_row(pg_conn, team)
        with _db(pg_conn), patch("docsgpt.events.publisher._deliver", return_value="1-0"):
            service.mark_reconnect_needed(str(row["id"]), "revoked")
            pg_conn.execute(
                text("UPDATE connector_sessions SET session_data = jsonb_set(session_data, '{reconnect,since}', "
                     "'\"2026-11-29T02:14:00+00:00\"') WHERE id = CAST(:id AS uuid)"),
                {"id": str(row["id"])},
            )
            service.mark_reconnect_needed(str(row["id"]), "revoked again")
        assert service.broken_since(_get(pg_conn, row)) == "2026-11-29T02:14:00+00:00"

    def test_a_working_connection_has_no_break(self, pg_conn, team):
        row = _team_row(pg_conn, team)
        assert service.broken_since(row) is None
        assert service.serialize_connection(row)["broken_since"] is None

    def test_an_error_row_from_before_the_stamp_falls_back_to_its_last_change(self, pg_conn, team):
        row = _team_row(pg_conn, team, status="error")
        assert service.broken_since(row) == service.serialize_connection(row)["updated_at"]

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

    def test_an_error_row_flagged_for_reconnect_keeps_when_it_broke(self, pg_conn, team):
        stamped = _team_row(pg_conn, team, status="error")
        pg_conn.execute(
            text("UPDATE connector_sessions SET session_data = jsonb_build_object('reconnect', "
                 "jsonb_build_object('since', '2026-11-29T02:14:00+00:00')) WHERE id = CAST(:id AS uuid)"),
            {"id": str(stamped["id"])},
        )
        unstamped = _team_row(pg_conn, team, status="error")
        before = service.broken_since(unstamped)
        deliveries = _Deliveries()
        with _db(pg_conn), patch("docsgpt.events.publisher._deliver", side_effect=deliveries):
            service.mark_reconnect_needed(str(stamped["id"]), "revoked")
            service.mark_reconnect_needed(str(unstamped["id"]), "revoked")
        assert service.broken_since(_get(pg_conn, stamped)) == "2026-11-29T02:14:00+00:00"
        assert service.broken_since(_get(pg_conn, unstamped)) == before
        # Going from error to needing a sign-in still tells those who can reconnect it.
        assert len(deliveries.recipients()) == 6

    def test_a_working_connection_has_no_break(self, pg_conn, team):
        row = _team_row(pg_conn, team)
        assert service.broken_since(row) is None
        assert service.serialize_connection(row)["broken_since"] is None

    def test_an_error_row_from_before_the_stamp_falls_back_to_its_last_change(self, pg_conn, team):
        row = _team_row(pg_conn, team, status="error")
        assert service.broken_since(row) == service.serialize_connection(row)["updated_at"]


class TestTellAdmins:
    def test_a_member_tells_the_owner_and_admins(self, app, pg_conn, team):
        row = _team_row(pg_conn, team, status="reconnect_needed")
        deliveries = _Deliveries()
        with _db(pg_conn), patch("docsgpt.events.publisher._deliver", side_effect=deliveries):
            resp = _call(app, "post", str(row["id"]), "eddie")

        assert resp.status_code == 200
        body = resp.get_json()
        assert body["told"] is True and body["told_at"]
        assert deliveries.recipients() == ["adam", "alice", "ana"]
        payload = deliveries.calls[0][2]
        assert payload["connection_id"] == str(row["id"])
        assert payload["requested_by"] == "eddie"
        assert service.admins_told_at(_get(pg_conn, row)) == body["told_at"]

    def test_only_once_a_day_across_members(self, app, pg_conn, team):
        row = _team_row(pg_conn, team, status="reconnect_needed")
        deliveries = _Deliveries()
        with _db(pg_conn), patch("docsgpt.events.publisher._deliver", side_effect=deliveries):
            first = _call(app, "post", str(row["id"]), "eddie").get_json()
            second = _call(app, "post", str(row["id"]), "vi")

        assert second.status_code == 200
        assert second.get_json() == {
            "success": True, "told": False, "told_at": first["told_at"], "told_until": first["told_until"],
        }
        assert len(deliveries.calls) == 3  # the first tell only, to its three people

    def test_a_day_later_they_can_be_told_again(self, app, pg_conn, team):
        row = _team_row(pg_conn, team, status="reconnect_needed")
        pg_conn.execute(
            text("UPDATE connector_sessions SET session_data = jsonb_build_object('reconnect', "
                 "jsonb_build_object('admins_told_at', to_jsonb(now() - interval '25 hours'))) "
                 "WHERE id = CAST(:id AS uuid)"),
            {"id": str(row["id"])},
        )
        assert service.admins_told_at(_get(pg_conn, row)) is None
        deliveries = _Deliveries()
        with _db(pg_conn), patch("docsgpt.events.publisher._deliver", side_effect=deliveries):
            resp = _call(app, "post", str(row["id"]), "vi")
        assert resp.get_json()["told"] is True
        assert deliveries.recipients() == ["adam", "alice", "ana"]

    def test_the_time_they_were_told_is_read_back(self, app, pg_conn, team):
        row = _team_row(pg_conn, team, status="reconnect_needed")
        with _db(pg_conn), patch("docsgpt.events.publisher._deliver", return_value="1-0"):
            assert _call(app, "get", str(row["id"]), "vi").get_json() == {
                "success": True, "told_at": None, "told_until": None,
            }
            told = _call(app, "post", str(row["id"]), "eddie").get_json()
            assert _call(app, "get", str(row["id"]), "vi").get_json() == {
                "success": True, "told_at": told["told_at"], "told_until": told["told_until"],
            }

    def test_says_until_when_the_tell_holds(self, app, pg_conn, team):
        """The card brings the link back at ``told_until``, the server's own interval after the tell."""
        from datetime import datetime, timedelta

        row = _team_row(pg_conn, team, status="reconnect_needed")
        with _db(pg_conn), patch("docsgpt.events.publisher._deliver", return_value="1-0"):
            told = _call(app, "post", str(row["id"]), "eddie").get_json()
        held = datetime.fromisoformat(told["told_until"]) - datetime.fromisoformat(told["told_at"])
        assert held == timedelta(hours=service.ADMINS_TOLD_INTERVAL_HOURS)

    def test_flagging_the_same_break_keeps_todays_tell(self, app, pg_conn, team):
        row = _team_row(pg_conn, team, status="error")
        with _db(pg_conn), patch("docsgpt.events.publisher._deliver", return_value="1-0"):
            told = _call(app, "post", str(row["id"]), "eddie").get_json()["told_at"]
            service.mark_reconnect_needed(str(row["id"]), "revoked")
        assert service.admins_told_at(_get(pg_conn, row)) == told

    def test_a_reconnect_forgets_the_break_and_the_tell(self, app, pg_conn, team):
        row = _team_row(pg_conn, team, status="reconnect_needed")
        with _db(pg_conn), patch("docsgpt.events.publisher._deliver", return_value="1-0"):
            _call(app, "post", str(row["id"]), "eddie")
            pg_conn.execute(
                text("UPDATE connector_sessions SET session_data = jsonb_set(session_data, '{reconnect,since}', "
                     "'\"2026-11-29T02:14:00+00:00\"') WHERE id = CAST(:id AS uuid)"),
                {"id": str(row["id"])},
            )
            service.write_secrets(
                pg_conn, _get(pg_conn, row), {"token_info": {"access_token": "new", "refresh_token": "rt"}},
                status="connected", last_error=None,
            )
            assert "reconnect" not in (_get(pg_conn, row)["session_data"] or {})
            # It breaks again within the day: nobody has told the Admins about this break.
            service.mark_reconnect_needed(str(row["id"]), "revoked again")
        broken = _get(pg_conn, row)
        assert service.admins_told_at(broken) is None
        assert service.broken_since(broken) != "2026-11-29T02:14:00+00:00"

    def test_rewriting_a_broken_connections_secrets_keeps_its_tell(self, app, pg_conn, team):
        row = _team_row(pg_conn, team, status="reconnect_needed")
        with _db(pg_conn), patch("docsgpt.events.publisher._deliver", return_value="1-0"):
            told = _call(app, "post", str(row["id"]), "eddie").get_json()["told_at"]
            # A key rotation writes the same secrets back and leaves the status alone.
            service.write_secrets(pg_conn, _get(pg_conn, row), {"token_info": {"access_token": "at"}})
        assert service.admins_told_at(_get(pg_conn, row)) == told

    def test_the_broken_check_locks_the_connection(self, app, pg_conn, team):
        """A reconnect that takes the row lock waits until the tell commits, so it can't land in between."""
        from docsgpt.api.connector import connections

        row = _team_row(pg_conn, team, status="reconnect_needed")
        with _db(pg_conn), patch("docsgpt.events.publisher._deliver", return_value="1-0"), \
                patch.object(connections, "authorize_connection", wraps=connections.authorize_connection) as auth:
            assert _call(app, "post", str(row["id"]), "eddie").get_json()["told"] is True
        assert auth.call_args.kwargs.get("for_update") is True

    def test_a_reconnect_before_the_tell_is_not_told(self, app, pg_conn, team):
        """A writer that doesn't take the lock (a token refresh healing it) fixes it before the tell's write."""
        row = _team_row(pg_conn, team, status="reconnect_needed")
        real = service.tell_admins

        def reconnect_then_tell(conn, r, user):
            service.write_secrets(
                pg_conn, _get(pg_conn, row), {"token_info": {"access_token": "new", "refresh_token": "rt"}},
                status="connected", last_error=None,
            )
            return real(conn, r, user)

        deliveries = _Deliveries()
        with _db(pg_conn), patch("docsgpt.events.publisher._deliver", side_effect=deliveries), \
                patch.object(service, "tell_admins", side_effect=reconnect_then_tell):
            resp = _call(app, "post", str(row["id"]), "eddie")

        assert resp.status_code == 200
        assert resp.get_json()["told"] is False
        assert deliveries.recipients() == []
        assert "reconnect" not in (_get(pg_conn, row)["session_data"] or {})

    def test_an_outsider_is_told_it_does_not_exist(self, app, pg_conn, team):
        row = _team_row(pg_conn, team, status="reconnect_needed")
        with _db(pg_conn), patch("docsgpt.events.publisher._deliver") as deliver:
            assert _call(app, "post", str(row["id"]), "mallory").status_code == 404
            assert _call(app, "get", str(row["id"]), "mallory").status_code == 404
        deliver.assert_not_called()

    def test_a_working_connection_needs_no_tell(self, app, pg_conn, team):
        row = _team_row(pg_conn, team)
        with _db(pg_conn), patch("docsgpt.events.publisher._deliver") as deliver:
            resp = _call(app, "post", str(row["id"]), "eddie")
        assert resp.status_code == 409
        assert resp.get_json()["error"] == "connection_working"
        deliver.assert_not_called()

    def test_a_personal_connection_has_no_admins(self, app, pg_conn):
        row = _row(pg_conn, "eddie", status="reconnect_needed")
        with _db(pg_conn), patch("docsgpt.events.publisher._deliver") as deliver:
            resp = _call(app, "post", str(row["id"]), "eddie")
        assert resp.status_code == 400
        assert resp.get_json()["error"] == "not_a_team_connection"
        deliver.assert_not_called()

    def test_signed_out_is_refused(self, app, pg_conn, team):
        row = _team_row(pg_conn, team, status="reconnect_needed")
        with _db(pg_conn):
            assert _call(app, "post", str(row["id"]), None).status_code == 401


def _telegram_tool(principal, cid):
    return {
        "id": str(uuid.uuid4()), "user_id": principal, "name": "telegram", "config": {},
        "actions": [{"name": "telegram_send_message", "active": True, "require_approval": False}],
        "connection_id": cid, "credential_mode": "owner",
    }


def _pause(user, tool, **flags):
    from types import SimpleNamespace

    from docsgpt.agents.tool_executor import ToolExecutor

    call = SimpleNamespace(id="call-1", name="telegram_send_message", arguments="{}", thought_signature=None)
    with patch("docsgpt.agents.tool_executor.ToolActionParser") as parser:
        parser.return_value.parse_args.return_value = ("t1", "telegram_send_message", {})
        return ToolExecutor(user=user, **flags).check_pause({"t1": tool}, call, "OpenAILLM")


@contextmanager
def _run_db(conn):
    @contextmanager
    def _yield():
        yield conn

    with patch.multiple("docsgpt.connectors.service", db_session=_yield, db_readonly=_yield), \
            patch.multiple("docsgpt.connectors.resolve", db_readonly=_yield), \
            patch.multiple("docsgpt.agents.tool_executor", db_readonly=_yield):
        yield


class TestChatCard:
    def _broken_telegram(self, conn, team):
        row = ConnectorSessionsRepository(conn).create(
            principal_id(team), "telegram", connector_key="telegram", auth_kind="api_key",
            account_label=f"{uuid.uuid4().hex[:6]}-bot", connected_by="adam", status="reconnect_needed",
            encrypted_credentials=encrypt_json({"credentials": {"token": "bot"}}, principal_id(team)),
        )
        return str(row["id"])

    def test_a_member_can_tell_the_admins_about_the_teams_account(self, pg_conn, team):
        cid = self._broken_telegram(pg_conn, team)
        with _run_db(pg_conn):
            pause = _pause("eddie", _telegram_tool(principal_id(team), cid))
        required = pause["connection_required"]
        assert required["owner_account"] is True
        assert "connection_id" not in required
        assert required["team_connection_id"] == cid
        assert required["admins_told_at"] is None

    def test_the_card_says_when_they_were_told(self, pg_conn, team):
        cid = self._broken_telegram(pg_conn, team)
        with _run_db(pg_conn), patch("docsgpt.events.publisher._deliver", return_value="1-0"):
            told, told_at = service.tell_admins(pg_conn, ConnectorSessionsRepository(pg_conn).get(cid), "vi")
            pause = _pause("eddie", _telegram_tool(principal_id(team), cid))
        assert told is True
        assert pause["connection_required"]["admins_told_at"] == told_at

    def test_a_persons_account_has_no_admins_to_tell(self, pg_conn):
        row = ConnectorSessionsRepository(pg_conn).create(
            "alice", "telegram", connector_key="telegram", auth_kind="api_key", account_label="alice-bot",
            status="reconnect_needed", encrypted_credentials=encrypt_json({"credentials": {"token": "b"}}, "alice"),
        )
        with _run_db(pg_conn):
            pause = _pause("bob", _telegram_tool("alice", str(row["id"])))
        required = pause["connection_required"]
        assert required["owner_account"] is True
        assert "team_connection_id" not in required
        assert "admins_told_at" not in required

"""A deactivated account is refused on every signed-in request, on Flask and on the async routes."""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from unittest.mock import patch

import jwt
import pytest
from sqlalchemy import event
from starlette.requests import Request

from docsgpt.api import account_state, asgi_auth
from docsgpt.core.settings import settings
from docsgpt.storage.db.repositories.user_roles import UserRolesRepository
from docsgpt.storage.db.repositories.users import UsersRepository

SECRET = "a-test-secret-of-at-least-32-bytes"


@pytest.fixture
def client():
    from docsgpt.app import app

    app.config["TESTING"] = True
    return app.test_client()


@pytest.fixture
def accounts(pg_conn, monkeypatch) -> UsersRepository:
    """The per-test database behind the account read, with JWT sessions on."""

    @contextmanager
    def use_pg_conn():
        yield pg_conn

    monkeypatch.setattr(account_state, "db_readonly", use_pg_conn)
    monkeypatch.setattr("docsgpt.app.oidc_session_denied", lambda token: False)
    monkeypatch.setattr(asgi_auth, "oidc_session_denied", lambda token: False)
    monkeypatch.setattr(settings, "JWT_SECRET_KEY", SECRET)
    return UsersRepository(pg_conn)


def _bearer(sub: str) -> dict[str, str]:
    token = jwt.encode({"sub": sub, "iat": 1, "exp": 4102444800}, SECRET, algorithm="HS256")
    return {"Authorization": f"Bearer {token}"}


def _request(headers: dict[str, str]) -> Request:
    raw = [(name.lower().encode(), value.encode()) for name, value in headers.items()]
    return Request({"type": "http", "method": "GET", "path": "/", "headers": raw, "query_string": b""})


@pytest.mark.parametrize("auth_type", ["simple_jwt", "session_jwt", "oidc"])
class TestBothGates:
    def test_flask_refuses_until_the_account_is_reactivated(self, client, accounts, monkeypatch, auth_type):
        monkeypatch.setattr(settings, "AUTH_TYPE", auth_type)
        pk = accounts.upsert("alice")["id"]
        assert client.get("/api/user/me", headers=_bearer("alice")).status_code == 200

        accounts.set_active(pk, False)
        refused = client.get("/api/user/me", headers=_bearer("alice"))
        assert refused.status_code == 403
        assert refused.get_json() == account_state.ACCOUNT_DEACTIVATED
        assert refused.get_json()["error"] == "account_deactivated"
        assert client.get("/api/user/me", headers=_bearer("bob")).status_code == 200

        accounts.set_active(pk, True)
        assert client.get("/api/user/me", headers=_bearer("alice")).status_code == 200

    @pytest.mark.asyncio
    async def test_async_routes_refuse_until_the_account_is_reactivated(self, accounts, monkeypatch, auth_type):
        monkeypatch.setattr(settings, "AUTH_TYPE", auth_type)
        pk = accounts.upsert("alice")["id"]
        accounts.set_active(pk, False)
        decoded, refused = await asgi_auth.authenticate(_request(_bearer("alice")))
        assert decoded is None
        assert refused.status_code == 403
        assert json.loads(refused.body) == account_state.ACCOUNT_DEACTIVATED

        accounts.set_active(pk, True)
        decoded, refused = await asgi_auth.authenticate(_request(_bearer("alice")))
        assert refused is None
        assert decoded["sub"] == "alice"


def test_an_auth_type_added_later_is_covered(client, accounts, monkeypatch):
    monkeypatch.setattr(account_state, "settings", type("S", (), {"AUTH_TYPE": "another_mode"}))
    accounts.set_active(accounts.upsert("alice")["id"], False)
    with patch("docsgpt.app.handle_auth", return_value={"sub": "alice"}):
        assert client.get("/api/user/me").status_code == 403


def test_reads_the_database_once_per_request(client, accounts, pg_conn, monkeypatch):
    monkeypatch.setattr(settings, "AUTH_TYPE", "oidc")
    UserRolesRepository(pg_conn).grant("alice")
    statements: list[str] = []

    def record(conn, cursor, statement, *args):
        statements.append(statement)

    event.listen(pg_conn, "before_cursor_execute", record)
    try:
        response = client.get("/api/user/me", headers=_bearer("alice"))
    finally:
        event.remove(pg_conn, "before_cursor_execute", record)
    assert response.get_json()["roles"] == ["admin", "user"]
    assert len(statements) == 1


@pytest.mark.unit
class TestReadAccount:
    def test_reads_nothing_without_an_auth_type_or_a_subject(self, monkeypatch):
        with patch.object(account_state, "db_readonly") as opened:
            monkeypatch.setattr(settings, "AUTH_TYPE", None)
            assert account_state.read_account({"sub": "local"}) == account_state.AccountState()
            monkeypatch.setattr(settings, "AUTH_TYPE", "simple_jwt")
            assert account_state.read_account({}) == account_state.AccountState()
            assert account_state.read_account(None) == account_state.AccountState()
        opened.assert_not_called()

    def test_a_database_error_is_logged_and_the_request_goes_on(self, client, monkeypatch, caplog):
        monkeypatch.setattr(settings, "AUTH_TYPE", "simple_jwt")
        monkeypatch.setattr(settings, "JWT_SECRET_KEY", SECRET)
        with patch.object(account_state, "db_readonly", side_effect=RuntimeError("db down")), caplog.at_level(
            logging.ERROR, logger=account_state.__name__
        ):
            response = client.get("/api/user/me", headers=_bearer("alice"))
        assert response.status_code == 200
        assert response.get_json()["roles"] == ["user"]
        assert "account read failed for sub=alice" in caplog.text

"""Unit tests for role resolution and the authorization decorator."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from flask import Flask, request

from docsgpt.api.account_state import AccountState
from docsgpt.api.user import authz


def _patch_oidc(role_names=None):
    """Patch authz for OIDC mode with a stubbed account read."""
    state = AccountState(granted_roles=tuple(role_names or ()))
    return patch.object(authz, "settings"), patch.object(authz, "read_account", return_value=state)


@pytest.mark.unit
class TestResolveRoles:
    def test_no_token_is_user_only(self):
        assert authz.resolve_roles(None) == ["user"]

    def test_simple_jwt_never_admin(self):
        with patch.object(authz, "settings") as s:
            s.AUTH_TYPE = "simple_jwt"
            assert authz.resolve_roles({"sub": "local"}) == ["user"]

    def test_session_jwt_never_admin(self):
        with patch.object(authz, "settings") as s:
            s.AUTH_TYPE = "session_jwt"
            assert authz.resolve_roles({"sub": "abc-uuid"}) == ["user"]

    def test_none_mode_local_admin_disabled(self):
        with patch.object(authz, "settings") as s:
            s.AUTH_TYPE = None
            s.LOCAL_MODE_ADMIN = False
            assert authz.resolve_roles({"sub": "local"}) == ["user"]

    def test_none_mode_local_admin_enabled(self):
        with patch.object(authz, "settings") as s:
            s.AUTH_TYPE = None
            s.LOCAL_MODE_ADMIN = True
            assert authz.resolve_roles({"sub": "local"}) == ["admin", "user"]

    def test_oidc_db_grant_makes_admin(self):
        sp, rp = _patch_oidc(role_names=["admin"])
        with sp as s, rp as read:
            s.AUTH_TYPE = "oidc"
            assert authz.resolve_roles({"sub": "alice"}) == ["admin", "user"]
            read.assert_called_once_with({"sub": "alice"})

    def test_oidc_grants_already_read_are_not_read_again(self):
        sp, rp = _patch_oidc()
        with sp as s, rp as read:
            s.AUTH_TYPE = "oidc"
            assert authz.resolve_roles({"sub": "alice"}, ("admin",)) == ["admin", "user"]
            assert authz.resolve_roles({"sub": "alice"}, ()) == ["user"]
            read.assert_not_called()

    @pytest.mark.parametrize("auth_type", ["simple_jwt", "session_jwt"])
    def test_grants_count_only_under_oidc(self, auth_type):
        with patch.object(authz, "settings") as s:
            s.AUTH_TYPE = auth_type
            assert authz.resolve_roles({"sub": "local"}, ("admin",)) == ["user"]

    def test_oidc_no_grant_is_user(self):
        sp, rp = _patch_oidc(role_names=[])
        with sp as s, rp:
            s.AUTH_TYPE = "oidc"
            assert authz.resolve_roles({"sub": "bob"}) == ["user"]

    def test_oidc_ignores_forged_roles_claim(self):
        sp, rp = _patch_oidc(role_names=[])
        with sp as s, rp:
            s.AUTH_TYPE = "oidc"
            # A self-minted token asserting admin must NOT be trusted.
            assert authz.resolve_roles({"sub": "bob", "roles": ["admin"]}) == ["user"]


@pytest.mark.unit
class TestHasRole:
    def test_user_role_always_true(self):
        assert authz.has_role(None, "user")
        assert authz.has_role({}, "user")
        assert authz.has_role({"roles": []}, "user")

    def test_admin_requires_grant(self):
        assert authz.has_role({"roles": ["admin"]}, "admin")
        assert not authz.has_role({"roles": ["user"]}, "admin")

    def test_missing_roles_key_is_not_admin(self):
        assert not authz.has_role({"sub": "x"}, "admin")
        assert not authz.has_role(None, "admin")


@pytest.mark.unit
class TestRequireRole:
    def _invoke(self, token):
        app = Flask(__name__)

        @authz.require_role("admin")
        def view():
            return "ok"

        with app.test_request_context("/"):
            request.decoded_token = token
            return view()

    def test_no_token_returns_401(self):
        resp = self._invoke(None)
        assert resp.status_code == 401

    def test_non_admin_returns_403(self):
        resp = self._invoke({"sub": "x", "roles": ["user"]})
        assert resp.status_code == 403

    def test_missing_roles_key_returns_403_without_raising(self):
        resp = self._invoke({"sub": "x"})
        assert resp.status_code == 403

    def test_admin_passes_through(self):
        assert self._invoke({"sub": "x", "roles": ["admin"]}) == "ok"

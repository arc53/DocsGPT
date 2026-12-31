"""Tests for the OIDC SSO module (docsgpt/api/oidc/)."""

import base64
import hashlib
import hmac
import json
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from flask import Flask
from flask.testing import FlaskClient
from jwt.algorithms import RSAAlgorithm
from redis.exceptions import RedisError, WatchError

from docsgpt.core.settings import settings

ISSUER = "https://idp.test/app/"
CLIENT_ID = "docsgpt-test"
FRONTEND_URL = "http://frontend.test"
JWT_SECRET = "test-oidc-secret"
KID = "test-key-1"
BCL_EVENT = "http://schemas.openid.net/event/backchannel-logout"

DISCOVERY = {
    "issuer": ISSUER,
    "authorization_endpoint": "https://idp.test/authorize",
    "token_endpoint": "https://idp.test/token",
    "jwks_uri": "https://idp.test/jwks",
    "userinfo_endpoint": "https://idp.test/userinfo",
    "end_session_endpoint": "https://idp.test/end-session",
}


def _generate_rsa_pem():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")


def _public_jwk(private_pem):
    public_key = serialization.load_pem_private_key(private_pem.encode("ascii"), None).public_key()
    return {**RSAAlgorithm.to_jwk(public_key, as_dict=True), "alg": "RS256"}


PRIVATE_PEM = _generate_rsa_pem()
PUBLIC_JWK = {
    **_public_jwk(PRIVATE_PEM),
    "kid": KID,
    "use": "sig",
}


def sign_id_token(claims, kid=KID, key=PRIVATE_PEM, algorithm="RS256"):
    return jwt.encode(claims, key, algorithm=algorithm, headers={"kid": kid})


def id_token_claims(**overrides):
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "sub": "oidc-user-1",
        "email": "user@example.com",
        "name": "OIDC User",
        "nonce": "test-nonce",
        "iat": now,
        "exp": now + 300,
    }
    claims.update(overrides)
    return claims


#: What Entra puts in an ID token for a user in more than 200 groups: no ``groups`` claim, only a pointer to Graph.
OVERAGE_GRAPH_ENDPOINT = "https://graph.windows.net/tenant-x/users/user-x/getMemberObjects"
GROUPS_OVERAGE_CLAIMS = {
    "_claim_names": {"groups": "src1"},
    "_claim_sources": {"src1": {"endpoint": OVERAGE_GRAPH_ENDPOINT}},
}


def logout_token_claims(**overrides):
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "sub": "oidc-user-1",
        "iat": now,
        "jti": "bcl-jti-1",
        "events": {BCL_EVENT: {}},
    }
    claims.update(overrides)
    return claims


def make_session_token(**overrides):
    """Mint a session JWT the way the callback does, for refresh-route tests."""
    now = int(time.time())
    payload = {
        "sub": "oidc-user-1",
        "jti": "jti-1",
        "iat": now,
        "exp": now + 3600,
        "oidc_sub": "oidc-user-1",
    }
    payload.update(overrides)
    return jwt.encode(payload, JWT_SECRET, algorithm="HS256")


class FakeRedis:
    """Minimal stand-in for the redis-py client used by the oidc routes."""

    def __init__(self):
        self.store = {}
        self.expiries = {}
        self.versions = {}

    def set(self, key, value, ex=None, nx=False, exat=None):
        if nx and key in self.store:
            return None
        self.store[key] = value.encode("utf-8") if isinstance(value, str) else value
        self.expiries[key] = exat if exat is not None else time.time() + ex if ex is not None else None
        self.versions[key] = self.versions.get(key, 0) + 1
        return True

    def getdel(self, key):
        if key in self.store:
            self.versions[key] = self.versions.get(key, 0) + 1
        return self.store.pop(key, None)

    def get(self, key: str) -> bytes | None:
        """Read without consuming pending state."""
        return self.store.get(key)

    def delete(self, key: str) -> int:
        """Delete the watched removal after a successful EXEC."""
        return int(self.getdel(key) is not None)

    @contextmanager
    def pipeline(self) -> Iterator[Mock]:
        """Model WATCH and MULTI/EXEC for the pending removal key."""
        watched = {}
        pipe = Mock()

        def watch(key: str) -> None:
            watched[key] = self.versions.get(key, 0)

        def execute() -> list[int]:
            pipe.multi.assert_called_once()
            key = pipe.delete.call_args.args[0]
            if watched[key] != self.versions.get(key, 0):
                raise WatchError
            return [self.delete(key)]

        pipe.get.side_effect = self.get
        pipe.watch.side_effect = watch
        pipe.execute.side_effect = execute
        yield pipe

    def mget(self, keys):
        return [self.store.get(key) for key in keys]


def make_fake_get(jwks_keys, discovery=None, userinfo=None, userinfo_status=200):
    """requests.get stub serving discovery + JWKS (+ optional userinfo); ``jwks_keys`` is mutable."""
    document = dict(DISCOVERY if discovery is None else discovery)

    def fake_get(url, timeout=None, headers=None):
        resp = Mock()
        resp.status_code = 200
        if "openid-configuration" in url:
            resp.json.return_value = dict(document)
        elif url == document["jwks_uri"]:
            resp.json.return_value = {"keys": list(jwks_keys)}
        elif userinfo is not None and url == document.get("userinfo_endpoint"):
            resp.status_code = userinfo_status
            resp.json.return_value = dict(userinfo)
        else:
            resp.status_code = 404
        return resp

    return fake_get


@pytest.fixture(autouse=True)
def oidc_settings(monkeypatch):
    monkeypatch.setattr(settings, "AUTH_TYPE", "oidc")
    monkeypatch.setattr(settings, "OIDC_ISSUER", ISSUER)
    monkeypatch.setattr(settings, "OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setattr(settings, "OIDC_CLIENT_SECRET", None)
    monkeypatch.setattr(settings, "OIDC_SCOPES", "openid profile email")
    monkeypatch.setattr(settings, "OIDC_USER_ID_CLAIM", "sub")
    monkeypatch.setattr(settings, "OIDC_FRONTEND_URL", FRONTEND_URL)
    monkeypatch.setattr(settings, "OIDC_REDIRECT_URI", None)
    monkeypatch.setattr(settings, "OIDC_SESSION_LIFETIME_SECONDS", 28800)
    monkeypatch.setattr(settings, "OIDC_PROVIDER_NAME", None)
    monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", None)
    monkeypatch.setattr(settings, "OIDC_ADMIN_GROUPS", None)
    monkeypatch.setattr(settings, "OIDC_GROUPS_CLAIM", "groups")
    monkeypatch.setattr(settings, "OIDC_GROUPS_REUSE_MAX_AGE_SECONDS", 86400)
    monkeypatch.setattr(settings, "JWT_SECRET_KEY", JWT_SECRET)


@pytest.fixture(autouse=True)
def reset_provider_cache():
    from docsgpt.api.oidc import provider

    provider.reset_cache()
    yield
    provider.reset_cache()


@pytest.mark.unit
class TestProviderDiscovery:

    def test_discovery_fetched_once_then_cached(self):
        from docsgpt.api.oidc import provider

        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get([PUBLIC_JWK])
            first = provider.get_discovery()
            second = provider.get_discovery()

        assert first == second == DISCOVERY
        assert mock_requests.get.call_count == 1

    def test_discovery_refetched_after_ttl(self):
        from docsgpt.api.oidc import provider

        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get([PUBLIC_JWK])
            provider.get_discovery()
            provider._cache["discovery_at"] -= provider.DISCOVERY_TTL_SECONDS + 1
            provider.get_discovery()

        assert mock_requests.get.call_count == 2

    def test_discovery_failure_raises_oidc_error(self):
        from docsgpt.api.oidc import provider

        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.return_value = Mock(status_code=502)
            mock_requests.RequestException = Exception
            with pytest.raises(provider.OIDCError):
                provider.get_discovery()


@pytest.mark.unit
class TestValidateIdToken:

    def _validate(self, token, nonce="test-nonce", jwks_keys=None):
        from docsgpt.api.oidc import provider

        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get(
                jwks_keys if jwks_keys is not None else [PUBLIC_JWK]
            )
            return provider.validate_id_token(token, nonce)

    def test_valid_token_returns_claims(self):
        claims = self._validate(sign_id_token(id_token_claims()))
        assert claims["sub"] == "oidc-user-1"
        assert claims["email"] == "user@example.com"

    @pytest.mark.parametrize("claims", [{"sub": ""}, {"sub": "  "}, {"sid": 42}, {"sid": ["id"]}])
    def test_invalid_provider_identifiers_rejected(self, claims):
        from docsgpt.api.oidc import provider

        with pytest.raises(provider.OIDCError):
            self._validate(sign_id_token(id_token_claims(**claims)))

    def test_empty_jwks_is_a_retryable_lookup_failure_and_is_not_cached(self):
        from docsgpt.api.oidc import provider

        token = sign_id_token(id_token_claims())
        with pytest.raises(provider.OIDCTransientError):
            self._validate(token, jwks_keys=[])
        assert self._validate(token)["sub"] == "oidc-user-1"

    def test_nonce_mismatch_rejected(self):
        from docsgpt.api.oidc import provider

        with pytest.raises(provider.OIDCError):
            self._validate(sign_id_token(id_token_claims(nonce="other")))

    def test_wrong_audience_rejected(self):
        from docsgpt.api.oidc import provider

        with pytest.raises(provider.OIDCError):
            self._validate(sign_id_token(id_token_claims(aud="someone-else")))

    def test_wrong_issuer_rejected(self):
        from docsgpt.api.oidc import provider

        with pytest.raises(provider.OIDCError):
            self._validate(sign_id_token(id_token_claims(iss="https://evil.test/")))

    def test_expired_beyond_leeway_rejected(self):
        from docsgpt.api.oidc import provider

        expired = id_token_claims(exp=int(time.time()) - 120)
        with pytest.raises(provider.OIDCError):
            self._validate(sign_id_token(expired))

    def test_expired_within_leeway_accepted(self):
        barely = id_token_claims(exp=int(time.time()) - 30)
        claims = self._validate(sign_id_token(barely))
        assert claims["sub"] == "oidc-user-1"

    def test_hs256_id_token_rejected(self):
        from docsgpt.api.oidc import provider

        forged = jwt.encode(
            id_token_claims(), JWT_SECRET, algorithm="HS256", headers={"kid": KID}
        )
        with pytest.raises(provider.OIDCError):
            self._validate(forged)

    def test_hs256_signed_with_der_public_key_rejected(self):
        # Algorithm confusion: an HMAC token keyed with the IdP's public key in
        # DER form (no PEM armor to give it away) must not verify.
        from docsgpt.api.oidc import provider

        der = serialization.load_pem_private_key(PRIVATE_PEM.encode("ascii"), None).public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        # Signed by hand: PyJWT itself refuses an asymmetric key as an HMAC secret.
        def b64(raw):
            return base64.urlsafe_b64encode(raw).rstrip(b"=")

        signing_input = b".".join(
            b64(json.dumps(part).encode()) for part in ({"alg": "HS256", "kid": KID}, id_token_claims())
        )
        signature = hmac.new(der, signing_input, hashlib.sha256).digest()
        forged = (signing_input + b"." + b64(signature)).decode("ascii")
        with pytest.raises(provider.OIDCError):
            self._validate(forged)

    def test_unsigned_id_token_rejected(self):
        from docsgpt.api.oidc import provider

        forged = jwt.encode(id_token_claims(), None, algorithm="none", headers={"kid": KID})
        with pytest.raises(provider.OIDCError):
            self._validate(forged)

    def test_rekeyed_idp_with_reused_kid_recovers(self):
        # The IdP replaced its signing key but kept the kid (mock IdP
        # restarts, sloppy rotations): the cached key fails the signature,
        # one forced JWKS refetch picks up the new key and validation
        # succeeds.
        from docsgpt.api.oidc import provider

        new_pem = _generate_rsa_pem()
        new_jwk = {
            **_public_jwk(new_pem),
            "kid": KID,
            "use": "sig",
        }
        token = sign_id_token(id_token_claims(), key=new_pem)

        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get([PUBLIC_JWK])
            provider.get_jwks()  # prime the cache with the OLD key
            mock_requests.get.side_effect = make_fake_get([new_jwk])
            claims = provider.validate_id_token(token, "test-nonce")

        assert claims["sub"] == "oidc-user-1"

    def test_unknown_kid_triggers_single_jwks_refetch(self):
        from docsgpt.api.oidc import provider

        rotated_pem = _generate_rsa_pem()
        rotated_jwk = {
            **_public_jwk(rotated_pem),
            "kid": "rotated-key",
            "use": "sig",
        }
        token = sign_id_token(id_token_claims(), kid="rotated-key", key=rotated_pem)

        jwks_keys = [PUBLIC_JWK]
        jwks_calls = []

        def fake_get(url, timeout=None):
            resp = Mock()
            resp.status_code = 200
            if "openid-configuration" in url:
                resp.json.return_value = dict(DISCOVERY)
            elif url == DISCOVERY["jwks_uri"]:
                jwks_calls.append(url)
                # Old key on first fetch, rotated key appears on refetch.
                resp.json.return_value = {"keys": list(jwks_keys)}
                jwks_keys.append(rotated_jwk)
            else:
                resp.status_code = 404
            return resp

        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = fake_get
            claims = provider.validate_id_token(token, "test-nonce")

        assert claims["sub"] == "oidc-user-1"
        assert len(jwks_calls) == 2

    def test_successful_refetch_without_matching_key_stays_terminal_during_cooldown(self) -> None:
        """A completed lookup is authoritative even while refetches are rate limited."""
        from docsgpt.api.oidc import provider

        unknown = sign_id_token(id_token_claims(), kid="unknown")
        with patch.object(provider.requests, "get", side_effect=make_fake_get([PUBLIC_JWK])) as fetch:
            provider.get_jwks()
            fetch.reset_mock()
            for _ in range(2):
                with pytest.raises(provider.OIDCError, match="No matching key") as error:
                    provider.validate_id_token(unknown)
                assert not isinstance(error.value, provider.OIDCTransientError)
            assert fetch.call_count == 1

    def test_concurrent_key_miss_waiting_for_refetch_is_retryable(self) -> None:
        """A second caller cannot rule out rotation before the first lookup finishes."""
        from docsgpt.api.oidc import provider

        token = sign_id_token(id_token_claims(), kid="new")
        with patch.object(provider.requests, "get", side_effect=make_fake_get([PUBLIC_JWK])):
            provider.get_jwks()

        def fetch_keys(url: str) -> dict:
            assert url == DISCOVERY["jwks_uri"]
            with pytest.raises(provider.OIDCTransientError):
                provider.validate_id_token(token)
            return {"keys": [{**PUBLIC_JWK, "kid": "new"}]}

        with patch.object(provider, "_fetch_json", side_effect=fetch_keys) as fetch:
            assert provider.validate_id_token(token)["sub"] == "oidc-user-1"
            fetch.assert_called_once()


@pytest.mark.unit
class TestExchangeCode:

    def test_token_error_logs_only_the_provider_diagnostic_code(self, caplog):
        from docsgpt.api.oidc import provider

        body = {"error": "invalid_client", "error_description": "AADSTS7000215: sensitive text"}
        with patch("docsgpt.api.oidc.provider.requests") as http:
            http.get.side_effect = make_fake_get([PUBLIC_JWK])
            http.post.return_value = Mock(status_code=400, json=Mock(return_value=body), text=json.dumps(body))
            with pytest.raises(provider.OIDCError):
                provider.exchange_code("auth-code", "verifier-123", "https://app.test/cb")
        assert "AADSTS7000215" in caplog.text
        assert "sensitive text" not in caplog.text

    def test_posts_code_and_verifier(self):
        from docsgpt.api.oidc import provider

        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get([PUBLIC_JWK])
            mock_requests.post.return_value = Mock(
                status_code=200, json=Mock(return_value={"id_token": "x"})
            )
            tokens = provider.exchange_code("auth-code", "verifier-123", "https://app.test/cb")

        assert tokens == {"id_token": "x"}
        args, kwargs = mock_requests.post.call_args
        assert args[0] == DISCOVERY["token_endpoint"]
        sent = kwargs["data"]
        assert sent["grant_type"] == "authorization_code"
        assert sent["code"] == "auth-code"
        assert sent["code_verifier"] == "verifier-123"
        assert sent["redirect_uri"] == "https://app.test/cb"
        assert sent["client_id"] == CLIENT_ID
        assert "client_secret" not in sent

    def test_includes_client_secret_when_post_method_supported(self, monkeypatch):
        from docsgpt.api.oidc import provider

        monkeypatch.setattr(settings, "OIDC_CLIENT_SECRET", "s3cret")
        discovery = {**DISCOVERY, "token_endpoint_auth_methods_supported": ["client_secret_post"]}
        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get([PUBLIC_JWK], discovery=discovery)
            mock_requests.post.return_value = Mock(
                status_code=200, json=Mock(return_value={"id_token": "x"})
            )
            provider.exchange_code("auth-code", "verifier-123", "https://app.test/cb")

        assert mock_requests.post.call_args.kwargs["data"]["client_secret"] == "s3cret"

    def test_non_200_raises_oidc_error(self):
        from docsgpt.api.oidc import provider

        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get([PUBLIC_JWK])
            mock_requests.post.return_value = Mock(status_code=400, text="bad request")
            with pytest.raises(provider.OIDCError):
                provider.exchange_code("auth-code", "verifier-123", "https://app.test/cb")


@pytest.mark.unit
class TestTokenEndpointAuthMethod:

    def _exchange(self, discovery=None):
        from docsgpt.api.oidc import provider

        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get([PUBLIC_JWK], discovery=discovery)
            mock_requests.post.return_value = Mock(
                status_code=200, json=Mock(return_value={"id_token": "x"})
            )
            provider.exchange_code("auth-code", "verifier-123", "https://app.test/cb")
        return mock_requests.post.call_args

    def test_basic_auth_when_discovery_omits_methods(self, monkeypatch):
        monkeypatch.setattr(settings, "OIDC_CLIENT_SECRET", "s3cret")
        call = self._exchange()

        assert call.kwargs["auth"] == (CLIENT_ID, "s3cret")
        assert "client_secret" not in call.kwargs["data"]

    def test_basic_auth_when_only_client_secret_basic_supported(self, monkeypatch):
        monkeypatch.setattr(settings, "OIDC_CLIENT_SECRET", "s3cret")
        discovery = {**DISCOVERY, "token_endpoint_auth_methods_supported": ["client_secret_basic"]}
        call = self._exchange(discovery)

        assert call.kwargs["auth"] == (CLIENT_ID, "s3cret")
        assert "client_secret" not in call.kwargs["data"]

    def test_post_auth_when_client_secret_post_supported(self, monkeypatch):
        monkeypatch.setattr(settings, "OIDC_CLIENT_SECRET", "s3cret")
        discovery = {
            **DISCOVERY,
            "token_endpoint_auth_methods_supported": ["client_secret_post", "client_secret_basic"],
        }
        call = self._exchange(discovery)

        assert call.kwargs["data"]["client_secret"] == "s3cret"
        assert "auth" not in call.kwargs

    def test_no_auth_kwarg_when_no_secret(self):
        call = self._exchange()

        assert "auth" not in call.kwargs
        assert "client_secret" not in call.kwargs["data"]


@pytest.mark.unit
class TestFetchUserinfo:

    def test_sends_bearer_token_and_returns_claims(self):
        from docsgpt.api.oidc import provider

        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get(
                [PUBLIC_JWK], userinfo={"sub": "oidc-user-1", "groups": ["devs"]}
            )
            info = provider.fetch_userinfo("at-123")

        assert info == {"sub": "oidc-user-1", "groups": ["devs"]}
        userinfo_calls = [
            call
            for call in mock_requests.get.call_args_list
            if call.args[0] == DISCOVERY["userinfo_endpoint"]
        ]
        assert len(userinfo_calls) == 1
        assert userinfo_calls[0].kwargs["headers"]["Authorization"] == "Bearer at-123"

    def test_missing_endpoint_means_no_backfill(self):
        from docsgpt.api.oidc import provider

        discovery = {k: v for k, v in DISCOVERY.items() if k != "userinfo_endpoint"}
        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get([PUBLIC_JWK], discovery=discovery)
            assert provider.fetch_userinfo("at-123") is None

    @pytest.mark.parametrize("status", [408, 429, 500, 503])
    def test_temporary_userinfo_failure_is_retryable(self, status):
        from docsgpt.api.oidc import provider

        with patch.object(provider, "get_discovery", return_value=DISCOVERY), patch.object(
            provider.requests, "get", return_value=Mock(status_code=status)
        ), pytest.raises(provider.OIDCTransientError):
            provider.fetch_userinfo("at-123")

    @pytest.mark.parametrize("fetch", ["get_discovery", "get_jwks", "fetch_userinfo"])
    def test_lookup_timeout_is_retryable(self, fetch):
        from docsgpt.api.oidc import provider

        with patch.object(provider.requests, "get", side_effect=requests.Timeout), pytest.raises(
            provider.OIDCTransientError
        ):
            if fetch == "fetch_userinfo":
                with patch.object(provider, "get_discovery", return_value=DISCOVERY):
                    provider.fetch_userinfo("at-123")
            elif fetch == "get_jwks":
                with patch.object(provider, "get_discovery", return_value=DISCOVERY):
                    provider.get_jwks()
            else:
                provider.get_discovery()

    @pytest.mark.parametrize("body", [None, [], "invalid", ValueError("truncated JSON")])
    def test_invalid_userinfo_response_is_not_missing_membership(self, body):
        from docsgpt.api.oidc import provider

        response = Mock(status_code=200, json=Mock(side_effect=[body]))
        with patch.object(provider, "get_discovery", return_value=DISCOVERY), patch.object(
            provider.requests, "get", return_value=response
        ), pytest.raises(provider.OIDCTransientError):
            provider.fetch_userinfo("at-123")

    def test_non_200_raises(self):
        from docsgpt.api.oidc import provider

        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get(
                [PUBLIC_JWK], userinfo={"sub": "x"}, userinfo_status=500
            )
            with pytest.raises(provider.OIDCError):
                provider.fetch_userinfo("at-123")


@pytest.mark.unit
class TestRefreshGrant:

    def test_posts_refresh_token_grant(self):
        from docsgpt.api.oidc import provider

        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get([PUBLIC_JWK])
            mock_requests.post.return_value = Mock(
                status_code=200, json=Mock(return_value={"access_token": "at-2"})
            )
            tokens = provider.refresh_grant("rt-old")

        assert tokens == {"access_token": "at-2"}
        sent = mock_requests.post.call_args.kwargs["data"]
        assert sent["grant_type"] == "refresh_token"
        assert sent["refresh_token"] == "rt-old"
        assert sent["client_id"] == CLIENT_ID


@pytest.mark.unit
class TestValidateIdTokenNonceOptional:

    def test_nonce_none_skips_nonce_check(self):
        from docsgpt.api.oidc import provider

        claims = id_token_claims()
        del claims["nonce"]
        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get([PUBLIC_JWK])
            decoded = provider.validate_id_token(sign_id_token(claims), nonce=None)

        assert decoded["sub"] == "oidc-user-1"

    def test_nonce_none_accepts_token_that_still_has_nonce(self):
        from docsgpt.api.oidc import provider

        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get([PUBLIC_JWK])
            decoded = provider.validate_id_token(sign_id_token(id_token_claims()), nonce=None)

        assert decoded["sub"] == "oidc-user-1"


@pytest.mark.unit
class TestValidateLogoutToken:

    def _validate(self, token, jwks_keys=None):
        from docsgpt.api.oidc import provider

        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get(
                jwks_keys if jwks_keys is not None else [PUBLIC_JWK]
            )
            return provider.validate_logout_token(token)

    def test_valid_sub_token_returns_claims(self):
        claims = self._validate(sign_id_token(logout_token_claims()))
        assert claims["sub"] == "oidc-user-1"

    def test_valid_sid_only_token(self):
        claims = logout_token_claims(sid="sess-9")
        del claims["sub"]
        assert self._validate(sign_id_token(claims))["sid"] == "sess-9"

    def test_missing_events_claim_rejected(self):
        from docsgpt.api.oidc import provider

        claims = logout_token_claims()
        del claims["events"]
        with pytest.raises(provider.OIDCError):
            self._validate(sign_id_token(claims))

    def test_wrong_event_uri_rejected(self):
        from docsgpt.api.oidc import provider

        claims = logout_token_claims(events={"http://other.event/uri": {}})
        with pytest.raises(provider.OIDCError):
            self._validate(sign_id_token(claims))

    def test_nonce_prohibited(self):
        from docsgpt.api.oidc import provider

        with pytest.raises(provider.OIDCError):
            self._validate(sign_id_token(logout_token_claims(nonce="n-1")))

    def test_missing_sub_and_sid_rejected(self):
        from docsgpt.api.oidc import provider

        claims = logout_token_claims()
        del claims["sub"]
        with pytest.raises(provider.OIDCError):
            self._validate(sign_id_token(claims))

    def test_wrong_audience_rejected(self):
        from docsgpt.api.oidc import provider

        with pytest.raises(provider.OIDCError):
            self._validate(sign_id_token(logout_token_claims(aud="someone-else")))


class _WatermarkRedis:
    """Minimal redis stand-in for the denylist (set + mget)."""

    def __init__(self):
        self.store = {}

    def set(self, key, value, ex=None):
        self.store[key] = value.encode("utf-8") if isinstance(value, str) else value
        return True

    def mget(self, keys):
        return [self.store.get(key) for key in keys]


@pytest.mark.unit
class TestDenylistWatermark:
    """is_denied compares the token iat against the stored revocation timestamp."""

    def _wire(self, monkeypatch):
        from docsgpt.api.oidc import denylist

        redis = _WatermarkRedis()
        monkeypatch.setattr(denylist, "get_redis_instance", lambda: redis)
        return denylist, redis

    def test_session_before_revocation_denied_after_allowed(self, monkeypatch):
        denylist, redis = self._wire(monkeypatch)
        denylist.deny_user("u1")
        watermark = float(redis.store[denylist._USER_PREFIX + "u1"])
        # Issued before the revocation -> denied.
        assert denylist.is_denied({"sub": "u1", "iat": watermark - 5}) is True
        assert denylist.is_denied({"sub": "u1", "iat": watermark}) is True
        # A new login after revocation is allowed, even in the same second.
        assert denylist.is_denied({"sub": "u1", "iat": watermark + 0.01}) is False
        assert denylist.is_denied({"sub": "u1", "iat": watermark + 5}) is False

    def test_unrelated_identity_not_denied(self, monkeypatch):
        denylist, redis = self._wire(monkeypatch)
        denylist.deny_user("u1")
        watermark = float(redis.store[denylist._USER_PREFIX + "u1"])
        assert denylist.is_denied({"sub": "u2", "iat": watermark - 5}) is False

    def test_missing_iat_is_conservatively_denied(self, monkeypatch):
        denylist, _ = self._wire(monkeypatch)
        denylist.deny_idp_sub("idp-1")
        assert denylist.is_denied({"oidc_sub": "idp-1"}) is True

    def test_no_entry_means_allowed(self, monkeypatch):
        denylist, _ = self._wire(monkeypatch)
        assert denylist.is_denied({"sub": "u1", "iat": 1}) is False


@pytest.fixture(scope="module")
def app():
    with patch("docsgpt.app.handle_auth", return_value={"sub": "test_user"}):
        from docsgpt.app import app as flask_app

        flask_app.config["TESTING"] = True
        yield flask_app


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def fake_redis():
    redis = FakeRedis()
    with patch("docsgpt.api.oidc.routes.get_redis_instance", return_value=redis), patch(
        "docsgpt.api.oidc.denylist.get_redis_instance", return_value=redis
    ):
        yield redis


@pytest.fixture
def db_mocks():
    """Patch the DB seams of the oidc routes; default: unknown user, active on upsert."""
    users_repo = Mock()
    users_repo.get.return_value = None
    users_repo.upsert.side_effect = lambda user_id, email=None: {
        "user_id": user_id,
        "active": True,
    }
    events_repo = Mock()

    @contextmanager
    def fake_session():
        yield Mock()

    with patch("docsgpt.api.oidc.routes.db_session", fake_session), patch(
        "docsgpt.api.oidc.routes.db_readonly", fake_session
    ), patch(
        "docsgpt.api.oidc.routes.UsersRepository", return_value=users_repo
    ), patch(
        "docsgpt.api.oidc.routes.AuthEventsRepository", return_value=events_repo
    ):
        yield SimpleNamespace(users=users_repo, events=events_repo)


def _seed_state(client, fake_redis, state="state-1", nonce="nonce-1"):
    fake_redis.set(
        f"oidc:state:{state}",
        json.dumps({"code_verifier": "verifier-1", "nonce": nonce}),
    )
    # Mirror the browser cookie the login route sets, so the callback's
    # state-binding (CSRF) check passes.
    client.set_cookie("oidc_state", state)
    return state, nonce


def _signed_token_response(claims, **extra):
    """Token-endpoint response carrying an id_token signed over ``claims``."""
    body = {
        "access_token": "at",
        "token_type": "Bearer",
        "id_token": sign_id_token(claims),
    }
    body.update(extra)
    return Mock(status_code=200, json=Mock(return_value=body))


def _mint_id_token_response(stored_nonce, **extra):
    return _signed_token_response(id_token_claims(nonce=stored_nonce), **extra)


@pytest.mark.unit
class TestLoginRoute:

    def test_redirects_to_idp_with_pkce_and_stores_state(self, client, fake_redis):
        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get([PUBLIC_JWK])
            response = client.get("/api/auth/oidc/login")

        assert response.status_code == 302
        location = response.headers["Location"]
        assert location.startswith(DISCOVERY["authorization_endpoint"])
        params = {k: v[0] for k, v in parse_qs(urlparse(location).query).items()}
        assert params["response_type"] == "code"
        assert params["client_id"] == CLIENT_ID
        assert params["scope"] == "openid profile email"
        assert params["code_challenge_method"] == "S256"
        assert params["redirect_uri"].endswith("/api/auth/oidc/callback")

        stored = json.loads(fake_redis.store[f"oidc:state:{params['state']}"])
        assert stored["nonce"] == params["nonce"]
        expected_challenge = (
            base64.urlsafe_b64encode(
                hashlib.sha256(stored["code_verifier"].encode("ascii")).digest()
            )
            .rstrip(b"=")
            .decode("ascii")
        )
        assert params["code_challenge"] == expected_challenge

    def test_503_when_redis_unavailable(self, client):
        with patch("docsgpt.api.oidc.routes.get_redis_instance", return_value=None):
            response = client.get("/api/auth/oidc/login")
        assert response.status_code == 503

    def test_503_when_discovery_fails(self, client, fake_redis):
        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.return_value = Mock(status_code=502)
            mock_requests.RequestException = Exception
            response = client.get("/api/auth/oidc/login")
        assert response.status_code == 503

    @pytest.mark.parametrize("storage_outage", [True, False])
    def test_unavailable_browser_login_returns_to_the_retry_screen(self, client, fake_redis, storage_outage):
        from docsgpt.api.oidc import provider

        with patch.object(provider, "get_discovery", return_value=DISCOVERY) as discovery, patch.object(
            fake_redis, "set", side_effect=ConnectionError
        ):
            if not storage_outage:
                discovery.side_effect = provider.OIDCTransientError("offline")
            response = client.get("/api/auth/oidc/login", headers={"Accept": "text/html, */*"})
        assert response.headers["Location"] == f"{FRONTEND_URL}/#oidc_error=auth_unavailable"


@pytest.mark.unit
class TestOidcDisabled:
    """Outside AUTH_TYPE=oidc the routes 404 cleanly instead of 500-ing."""

    def test_routes_404_when_not_oidc(self, client, monkeypatch):
        monkeypatch.setattr(settings, "AUTH_TYPE", "session_jwt")
        assert client.get("/api/auth/oidc/login").status_code == 404
        assert client.get("/api/auth/oidc/logout").status_code == 404
        # Even a (would-be) RS256 logout token must not reach discovery.
        post = client.post(
            "/api/auth/oidc/backchannel-logout", data={"logout_token": "x"}
        )
        assert post.status_code == 404


@pytest.mark.unit
class TestCallbackRoute:

    @pytest.fixture(autouse=True)
    def _db(self, db_mocks):
        self.db = db_mocks

    def _seed_state(self, client, fake_redis, state="state-1", nonce="nonce-1"):
        return _seed_state(client, fake_redis, state=state, nonce=nonce)

    def test_two_tabs_can_complete_browser_bound_logins_independently(self, app, client, fake_redis):
        other_browser = app.test_client()
        with patch("docsgpt.api.oidc.provider.requests") as http:
            http.get.side_effect = make_fake_get([PUBLIC_JWK])
            logins = [client.get("/api/auth/oidc/login") for _ in range(2)]
            for login in logins:
                params = parse_qs(urlparse(login.headers["Location"]).query)
                state = params["state"][0]
                callback = f"/api/auth/oidc/callback?code=abc&state={state}"
                assert "invalid_state" in other_browser.get(callback).headers["Location"]
                http.post.return_value = _mint_id_token_response(params["nonce"][0])
                response = client.get(callback)
                assert "#oidc_code=" in response.headers["Location"]
                assert "Max-Age=0" in response.headers["Set-Cookie"]
                assert "invalid_state" in client.get(callback).headers["Location"]
        assert http.post.call_count == 2

    @pytest.mark.parametrize("operation", ["getdel", "set"])
    def test_storage_outage_during_callback_offers_retry(self, client, fake_redis, operation):
        state, nonce = self._seed_state(client, fake_redis)
        with patch("docsgpt.api.oidc.provider.requests") as http, patch.object(
            fake_redis, operation, side_effect=ConnectionError
        ):
            http.get.side_effect = make_fake_get([PUBLIC_JWK])
            http.post.return_value = _mint_id_token_response(nonce, refresh_token="rt-1")
            response = client.get(f"/api/auth/oidc/callback?code=abc&state={state}")
        assert response.headers["Location"].endswith("#oidc_error=auth_unavailable")
        assert not any(key.startswith("oidc:handoff:") for key in fake_redis.store)

    def test_happy_path_mints_session_and_redirects_with_handoff(self, client, fake_redis):
        state, nonce = self._seed_state(client, fake_redis)
        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get([PUBLIC_JWK])
            mock_requests.post.return_value = _mint_id_token_response(nonce)
            response = client.get(f"/api/auth/oidc/callback?code=abc&state={state}")

        assert response.status_code == 302
        location = response.headers["Location"]
        assert location.startswith(f"{FRONTEND_URL}/#oidc_code=")
        handoff = location.split("#oidc_code=", 1)[1]

        session_token = fake_redis.store[f"oidc:handoff:{handoff}"].decode("utf-8")
        decoded = jwt.decode(session_token, JWT_SECRET, algorithms=["HS256"])
        assert decoded["sub"] == "oidc-user-1"
        assert decoded["email"] == "user@example.com"
        assert decoded["name"] == "OIDC User"
        now = int(time.time())
        assert now + 28800 - 60 <= decoded["exp"] <= now + 28800 + 60
        # State must have been consumed.
        assert f"oidc:state:{state}" not in fake_redis.store

    def test_replayed_state_rejected(self, client, fake_redis):
        state, nonce = self._seed_state(client, fake_redis)
        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get([PUBLIC_JWK])
            mock_requests.post.return_value = _mint_id_token_response(nonce)
            first = client.get(f"/api/auth/oidc/callback?code=abc&state={state}")
            replay = client.get(f"/api/auth/oidc/callback?code=abc&state={state}")

        assert "#oidc_code=" in first.headers["Location"]
        assert replay.headers["Location"] == f"{FRONTEND_URL}/#oidc_error=invalid_state"

    def test_unknown_state_rejected(self, client, fake_redis):
        # Cookie matches the state (passes the CSRF binding) but the state was
        # never stored in Redis — the server-side lookup must still reject it.
        client.set_cookie("oidc_state", "forged")
        response = client.get("/api/auth/oidc/callback?code=abc&state=forged")
        assert response.headers["Location"] == f"{FRONTEND_URL}/#oidc_error=invalid_state"

    def test_missing_state_cookie_rejected(self, client, fake_redis):
        # State is valid server-side, but no browser cookie binds it — a forged
        # cross-browser callback (login CSRF) lands here.
        self._seed_state(client, fake_redis)
        client.delete_cookie("oidc_state")
        response = client.get("/api/auth/oidc/callback?code=abc&state=state-1")
        assert response.headers["Location"] == f"{FRONTEND_URL}/#oidc_error=invalid_state"

    def test_mismatched_state_cookie_rejected(self, client, fake_redis):
        # The cookie carries a different login attempt's state than the query
        # param — reject rather than complete an attacker-seeded flow.
        self._seed_state(client, fake_redis)
        client.set_cookie("oidc_state", "attacker-state")
        response = client.get("/api/auth/oidc/callback?code=abc&state=state-1")
        assert response.headers["Location"] == f"{FRONTEND_URL}/#oidc_error=invalid_state"

    def test_idp_error_forwarded(self, client, fake_redis):
        response = client.get("/api/auth/oidc/callback?error=access_denied")
        assert (
            response.headers["Location"]
            == f"{FRONTEND_URL}/#oidc_error=access_denied"
        )

    def test_nonce_mismatch_fails_auth(self, client, fake_redis):
        state, _ = self._seed_state(client, fake_redis, nonce="nonce-1")
        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get([PUBLIC_JWK])
            mock_requests.post.return_value = _mint_id_token_response("evil-nonce")
            response = client.get(f"/api/auth/oidc/callback?code=abc&state={state}")

        assert response.headers["Location"] == f"{FRONTEND_URL}/#oidc_error=auth_failed"

    def test_missing_user_id_claim(self, client, fake_redis, monkeypatch):
        monkeypatch.setattr(settings, "OIDC_USER_ID_CLAIM", "preferred_username")
        state, nonce = self._seed_state(client, fake_redis)
        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get([PUBLIC_JWK], userinfo={"sub": "oidc-user-1"})
            mock_requests.post.return_value = _mint_id_token_response(nonce)
            response = client.get(f"/api/auth/oidc/callback?code=abc&state={state}")

        assert response.headers["Location"] == f"{FRONTEND_URL}/#oidc_error=missing_claim"

    def test_optional_profile_claims_omitted_when_absent(self, client, fake_redis):
        state, nonce = self._seed_state(client, fake_redis)
        claims = id_token_claims(nonce=nonce)
        del claims["email"]
        del claims["name"]
        token_response = Mock(
            status_code=200,
            json=Mock(return_value={"id_token": sign_id_token(claims)}),
        )
        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get([PUBLIC_JWK])
            mock_requests.post.return_value = token_response
            response = client.get(f"/api/auth/oidc/callback?code=abc&state={state}")

        handoff = response.headers["Location"].split("#oidc_code=", 1)[1]
        session_token = fake_redis.store[f"oidc:handoff:{handoff}"].decode("utf-8")
        decoded = jwt.decode(session_token, JWT_SECRET, algorithms=["HS256"])
        assert "email" not in decoded
        assert "name" not in decoded


@pytest.mark.unit
class TestTokenRoute:

    def test_handoff_code_single_use(self, client, fake_redis):
        fake_redis.set("oidc:handoff:code-1", "minted-jwt")
        first = client.post("/api/auth/oidc/token", json={"code": "code-1"})
        replay = client.post("/api/auth/oidc/token", json={"code": "code-1"})

        assert first.status_code == 200
        assert first.get_json() == {"token": "minted-jwt"}
        assert first.headers["Cache-Control"] == "no-store"
        assert replay.status_code == 401

    def test_storage_error_during_handoff_is_retryable(self, client, fake_redis):
        with patch.object(fake_redis, "getdel", side_effect=ConnectionError):
            response = client.post("/api/auth/oidc/token", json={"code": "code-1"})
        assert response.status_code == 503

    def test_unknown_code_rejected(self, client, fake_redis):
        response = client.post("/api/auth/oidc/token", json={"code": "nope"})
        assert response.status_code == 401

    def test_missing_body_rejected(self, client, fake_redis):
        response = client.post("/api/auth/oidc/token")
        assert response.status_code == 401

    def test_503_when_redis_unavailable(self, client):
        with patch("docsgpt.api.oidc.routes.get_redis_instance", return_value=None):
            response = client.post("/api/auth/oidc/token", json={"code": "code-1"})
        assert response.status_code == 503


@pytest.mark.unit
class TestLogoutRoute:

    def test_redirects_to_idp_end_session(self, client):
        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get([PUBLIC_JWK])
            response = client.get("/api/auth/oidc/logout")

        assert response.status_code == 302
        location = response.headers["Location"]
        assert location.startswith(DISCOVERY["end_session_endpoint"])
        params = {k: v[0] for k, v in parse_qs(urlparse(location).query).items()}
        assert params["post_logout_redirect_uri"] == FRONTEND_URL
        assert params["client_id"] == CLIENT_ID

    def test_falls_back_to_frontend_when_discovery_fails(self, client):
        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.return_value = Mock(status_code=502)
            mock_requests.RequestException = Exception
            response = client.get("/api/auth/oidc/logout")

        assert response.status_code == 302
        assert response.headers["Location"] == FRONTEND_URL


@pytest.mark.unit
class TestCallbackGroups:

    @pytest.fixture(autouse=True)
    def _db(self, db_mocks):
        self.db = db_mocks

    def _callback(self, client, fake_redis, claims, userinfo=None, userinfo_status=200):
        state, nonce = _seed_state(client, fake_redis)
        claims = {**claims, "nonce": nonce}
        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get(
                [PUBLIC_JWK], userinfo=userinfo, userinfo_status=userinfo_status
            )
            mock_requests.post.return_value = _signed_token_response(claims)
            return client.get(f"/api/auth/oidc/callback?code=abc&state={state}")

    def test_login_allowed_when_group_matches(self, client, fake_redis, monkeypatch):
        monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", "admins, devs")
        response = self._callback(client, fake_redis, id_token_claims(groups=["devs", "qa"]))

        assert "#oidc_code=" in response.headers["Location"]

    def test_login_denied_when_no_group_matches(self, client, fake_redis, monkeypatch):
        monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", "admins, devs")
        response = self._callback(client, fake_redis, id_token_claims(groups=["qa"]))

        assert response.headers["Location"] == f"{FRONTEND_URL}/#oidc_error=not_authorized"
        call = self.db.events.insert.call_args
        assert call.args == ("oidc-user-1", "oidc_login_denied")
        assert call.kwargs["metadata"] == {"reason": "not_authorized", "groups": ["qa"]}

    def test_groups_overage_is_named_in_the_log_and_the_audit(self, client, fake_redis, monkeypatch, caplog):
        monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", "devs")
        with caplog.at_level(logging.INFO, logger="docsgpt.api.oidc.routes"):
            response = self._callback(
                client,
                fake_redis,
                id_token_claims(**GROUPS_OVERAGE_CLAIMS),
                userinfo={"sub": "oidc-user-1"},
            )

        # Still refused: naming the cause doesn't let the user in.
        assert response.headers["Location"] == f"{FRONTEND_URL}/#oidc_error=not_authorized"
        call = self.db.events.insert.call_args
        assert call.args == ("oidc-user-1", "oidc_login_denied")
        assert call.kwargs["metadata"] == {"reason": "not_authorized", "groups": None, "groups_overage": True}
        assert "overage" in caplog.text
        assert OVERAGE_GRAPH_ENDPOINT not in caplog.text

    def test_groups_overage_marker_is_ignored_when_userinfo_sends_groups(self, client, fake_redis, monkeypatch):
        monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", "devs")
        response = self._callback(
            client,
            fake_redis,
            id_token_claims(**GROUPS_OVERAGE_CLAIMS),
            userinfo={"sub": "oidc-user-1", "groups": ["qa"]},
        )

        assert response.headers["Location"] == f"{FRONTEND_URL}/#oidc_error=not_authorized"
        call = self.db.events.insert.call_args
        assert call.kwargs["metadata"] == {"reason": "not_authorized", "groups": ["qa"]}

    def test_existing_account_does_not_prove_allowlist_membership(self, client, fake_redis, monkeypatch):
        monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", "devs")
        self.db.users.get.return_value = {"active": True, "user_id": "oidc-user-1"}
        response = self._callback(client, fake_redis, id_token_claims(), userinfo={"sub": "oidc-user-1"})
        assert response.headers["Location"].endswith("#oidc_error=not_authorized")
        assert self.db.events.insert.call_args.kwargs["metadata"]["groups"] is None
        assert not any(key.startswith("oidc:deny:") for key in fake_redis.store)

    @pytest.mark.parametrize("overage", [GROUPS_OVERAGE_CLAIMS, {"hasgroups": True}])
    def test_overage_is_audited_on_success_without_granting_admin(
        self, client, fake_redis, monkeypatch, overage
    ):
        monkeypatch.setattr(settings, "OIDC_ADMIN_GROUPS", "admins")
        with patch("docsgpt.api.oidc.routes.UserRolesRepository") as roles:
            response = self._callback(
                client, fake_redis, id_token_claims(**overage), userinfo={"sub": "oidc-user-1"}
            )
        assert "#oidc_code=" in response.headers["Location"]
        roles.assert_not_called()
        event = self.db.events.insert.call_args
        assert event.args[1] == "oidc_login"
        assert event.kwargs["metadata"]["groups_overage"] is True
        assert OVERAGE_GRAPH_ENDPOINT not in str(event)

    @pytest.mark.parametrize("groups", [None, {}, [False], [123], ""])
    def test_malformed_group_data_cannot_grant_or_remove_access(self, client, fake_redis, monkeypatch, groups):
        monkeypatch.setattr(settings, "OIDC_ADMIN_GROUPS", "False,123")
        with patch("docsgpt.api.oidc.routes.UserRolesRepository") as roles:
            response = self._callback(client, fake_redis, id_token_claims(groups=groups))
        assert response.headers["Location"].endswith("#oidc_error=auth_failed")
        roles.assert_not_called()
        assert not any(key.startswith("oidc:deny:") for key in fake_redis.store)

    def test_single_string_group_claim_coerced_to_list(self, client, fake_redis, monkeypatch):
        monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", "devs")
        response = self._callback(client, fake_redis, id_token_claims(groups="devs"))

        assert "#oidc_code=" in response.headers["Location"]

    def test_allow_everyone_when_allowlist_unset(self, client, fake_redis):
        response = self._callback(client, fake_redis, id_token_claims())

        assert "#oidc_code=" in response.headers["Location"]

    def test_custom_groups_claim_name(self, client, fake_redis, monkeypatch):
        monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", "admin")
        monkeypatch.setattr(settings, "OIDC_GROUPS_CLAIM", "roles")
        response = self._callback(client, fake_redis, id_token_claims(roles=["admin"]))

        assert "#oidc_code=" in response.headers["Location"]

    def test_missing_groups_claim_recovered_via_userinfo(self, client, fake_redis, monkeypatch):
        monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", "devs")
        response = self._callback(
            client,
            fake_redis,
            id_token_claims(),
            userinfo={"sub": "oidc-user-1", "groups": ["devs"]},
        )

        assert "#oidc_code=" in response.headers["Location"]

    def test_userinfo_sub_mismatch_fails_auth(self, client, fake_redis, monkeypatch):
        monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", "devs")
        response = self._callback(
            client,
            fake_redis,
            id_token_claims(),
            userinfo={"sub": "intruder", "groups": ["devs"]},
        )

        assert response.headers["Location"] == f"{FRONTEND_URL}/#oidc_error=auth_failed"

    def test_userinfo_outage_is_not_a_group_denial(self, client, fake_redis, monkeypatch):
        monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", "devs")
        response = self._callback(
            client,
            fake_redis,
            id_token_claims(),
            userinfo={"sub": "oidc-user-1", "groups": ["devs"]},
            userinfo_status=500,
        )

        assert response.headers["Location"] == f"{FRONTEND_URL}/#oidc_error=auth_unavailable"
        self.db.events.insert.assert_not_called()
        assert not any(key.startswith("oidc:handoff:") for key in fake_redis.store)

    def test_missing_user_id_claim_recovered_via_userinfo(self, client, fake_redis, monkeypatch):
        monkeypatch.setattr(settings, "OIDC_USER_ID_CLAIM", "preferred_username")
        response = self._callback(
            client,
            fake_redis,
            id_token_claims(),
            userinfo={"sub": "oidc-user-1", "preferred_username": "alice"},
        )

        handoff = response.headers["Location"].split("#oidc_code=", 1)[1]
        session_token = fake_redis.store[f"oidc:handoff:{handoff}"].decode("utf-8")
        decoded = jwt.decode(session_token, JWT_SECRET, algorithms=["HS256"])
        assert decoded["sub"] == "alice"


@pytest.mark.unit
class TestCallbackAdminReconcile:
    """OIDC group -> admin reconcile fires on the login callback."""

    @pytest.fixture(autouse=True)
    def _db(self, db_mocks):
        self.db = db_mocks

    @pytest.fixture
    def roles_repo(self):
        repo = Mock()
        repo.reconcile_oidc_admin.return_value = None
        with patch("docsgpt.api.oidc.routes.UserRolesRepository", return_value=repo):
            yield repo

    def _callback(self, client, fake_redis, claims, userinfo=None):
        state, nonce = _seed_state(client, fake_redis)
        claims = {**claims, "nonce": nonce}
        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get([PUBLIC_JWK], userinfo=userinfo)
            mock_requests.post.return_value = _signed_token_response(claims)
            return client.get(f"/api/auth/oidc/callback?code=abc&state={state}")

    def _role_events(self, name):
        return [
            c
            for c in self.db.events.insert.call_args_list
            if len(c.args) >= 2 and c.args[1] == name
        ]

    def test_no_admin_groups_is_a_noop(self, client, fake_redis, roles_repo):
        # OIDC_ADMIN_GROUPS unset (default) — reconcile must never run.
        response = self._callback(client, fake_redis, id_token_claims(groups=["devs"]))
        assert "#oidc_code=" in response.headers["Location"]
        roles_repo.reconcile_oidc_admin.assert_not_called()

    def test_matching_group_grants_admin_and_audits(
        self, client, fake_redis, roles_repo, monkeypatch
    ):
        monkeypatch.setattr(settings, "OIDC_ADMIN_GROUPS", "admins")
        roles_repo.reconcile_oidc_admin.return_value = "granted"
        response = self._callback(client, fake_redis, id_token_claims(groups=["admins", "devs"]))
        assert "#oidc_code=" in response.headers["Location"]
        roles_repo.reconcile_oidc_admin.assert_called_once_with("oidc-user-1", True)
        granted = self._role_events("role_granted")
        assert len(granted) == 1
        assert granted[0].kwargs["metadata"] == {"role": "admin", "source": "oidc_group"}

    def test_non_matching_group_revokes_and_audits(
        self, client, fake_redis, roles_repo, monkeypatch
    ):
        monkeypatch.setattr(settings, "OIDC_ADMIN_GROUPS", "admins")
        roles_repo.reconcile_oidc_admin.return_value = "revoked"
        response = self._callback(client, fake_redis, id_token_claims(groups=["devs"]))
        assert "#oidc_code=" in response.headers["Location"]
        roles_repo.reconcile_oidc_admin.assert_called_once_with("oidc-user-1", False)
        assert len(self._role_events("role_revoked")) == 1

    def test_absent_groups_claim_does_not_revoke(
        self, client, fake_redis, roles_repo, monkeypatch
    ):
        # Admin mapping configured, but the IdP asserts NO groups claim (absent
        # from both id_token and userinfo) — must skip, not revoke.
        monkeypatch.setattr(settings, "OIDC_ADMIN_GROUPS", "admins")
        response = self._callback(
            client,
            fake_redis,
            id_token_claims(),
            userinfo={"sub": "oidc-user-1"},
        )
        assert "#oidc_code=" in response.headers["Location"]
        roles_repo.reconcile_oidc_admin.assert_not_called()

    def test_reconcile_failure_blocks_login(
        self, client, fake_redis, roles_repo, monkeypatch
    ):
        monkeypatch.setattr(settings, "OIDC_ADMIN_GROUPS", "admins")
        roles_repo.reconcile_oidc_admin.side_effect = RuntimeError("db down")
        response = self._callback(client, fake_redis, id_token_claims(groups=["admins"]))
        assert response.headers["Location"].endswith("#oidc_error=auth_unavailable")
        assert not self._role_events("oidc_login")
        assert not any(key.startswith("oidc:handoff:") for key in fake_redis.store)

    def test_denied_login_cannot_grant_admin(self, client, fake_redis, roles_repo, monkeypatch):
        monkeypatch.setattr(settings, "OIDC_ADMIN_GROUPS", "admins")
        monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", "users")
        response = self._callback(client, fake_redis, id_token_claims(groups=["admins"]))
        assert response.headers["Location"].endswith("#oidc_error=not_authorized")
        roles_repo.reconcile_oidc_admin.assert_not_called()
        self.db.users.upsert.assert_not_called()

    def test_admin_group_backfilled_from_userinfo_grants(
        self, client, fake_redis, roles_repo, monkeypatch
    ):
        # OIDC_ALLOWED_GROUPS unset but OIDC_ADMIN_GROUPS set, and the id_token
        # omits groups: userinfo backfill (driven by the admin-groups clause in
        # _effective_claims) must still surface the group and grant admin.
        monkeypatch.setattr(settings, "OIDC_ADMIN_GROUPS", "admins")
        roles_repo.reconcile_oidc_admin.return_value = "granted"
        response = self._callback(
            client,
            fake_redis,
            id_token_claims(),  # no groups claim in the id_token
            userinfo={"sub": "oidc-user-1", "groups": ["admins"]},
        )
        assert "#oidc_code=" in response.headers["Location"]
        roles_repo.reconcile_oidc_admin.assert_called_once_with("oidc-user-1", True)


@pytest.mark.unit
class TestCallbackUserGate:

    @pytest.fixture(autouse=True)
    def _db(self, db_mocks):
        self.db = db_mocks

    def _callback(self, client, fake_redis):
        state, nonce = _seed_state(client, fake_redis)
        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get([PUBLIC_JWK])
            mock_requests.post.return_value = _mint_id_token_response(nonce)
            return client.get(f"/api/auth/oidc/callback?code=abc&state={state}")

    def test_disabled_user_rejected(self, client, fake_redis):
        self.db.users.get.return_value = {"user_id": "oidc-user-1", "active": False}
        response = self._callback(client, fake_redis)

        assert response.headers["Location"] == f"{FRONTEND_URL}/#oidc_error=account_disabled"
        assert not any(key.startswith("oidc:handoff:") for key in fake_redis.store)
        call = self.db.events.insert.call_args
        assert call.args == ("oidc-user-1", "oidc_login_denied")
        assert call.kwargs["metadata"] == {"reason": "account_disabled"}

    def test_new_user_provisioned_and_login_audited(self, client, fake_redis):
        response = self._callback(client, fake_redis)

        assert "#oidc_code=" in response.headers["Location"]
        # New user is provisioned with the email claim (for add-by-email).
        self.db.users.upsert.assert_called_once_with(
            "oidc-user-1", email="user@example.com"
        )
        call = self.db.events.insert.call_args
        assert call.args == ("oidc-user-1", "oidc_login")
        assert call.kwargs["metadata"] == {"email": "user@example.com", "groups": None}
        assert call.kwargs["user_agent"]

    def test_existing_active_user_not_upserted(self, client, fake_redis):
        self.db.users.get.return_value = {"user_id": "oidc-user-1", "active": True}
        response = self._callback(client, fake_redis)

        assert "#oidc_code=" in response.headers["Location"]
        self.db.users.upsert.assert_not_called()
        # Existing user still gets a targeted email backfill (not a full upsert).
        self.db.users.set_email.assert_called_once_with(
            "oidc-user-1", "user@example.com"
        )

    def test_db_outage_cannot_bypass_the_disabled_account_gate(self, client, fake_redis):
        with patch(
            "docsgpt.api.oidc.routes.db_session",
            side_effect=RuntimeError("db down"),
        ):
            response = self._callback(client, fake_redis)

        assert response.headers["Location"].endswith("#oidc_error=auth_unavailable")
        assert not any(key.startswith("oidc:handoff:") for key in fake_redis.store)

    def test_disabled_account_created_during_provisioning_is_refused(self, client, fake_redis):
        self.db.users.upsert.side_effect = None
        self.db.users.upsert.return_value = {"user_id": "oidc-user-1", "active": False}
        response = self._callback(client, fake_redis)
        assert response.headers["Location"].endswith("#oidc_error=account_disabled")
        assert not any(key.startswith("oidc:handoff:") for key in fake_redis.store)

    def test_audit_insert_failure_does_not_block_login(self, client, fake_redis):
        self.db.events.insert.side_effect = RuntimeError("insert failed")
        response = self._callback(client, fake_redis)

        assert "#oidc_code=" in response.headers["Location"]

    def test_successful_login_does_not_touch_denylist(self, client, fake_redis):
        # The denylist keys on a revocation timestamp and the minted session
        # carries a newer iat, so a fresh login is allowed without clearing any
        # entry — clearing would resurrect sessions revoked on other devices.
        with patch("docsgpt.api.oidc.routes.denylist") as deny:
            response = self._callback(client, fake_redis)

        assert "#oidc_code=" in response.headers["Location"]
        assert not deny.allow_user.called
        assert not deny.allow_idp_sub.called

    def test_denied_login_does_not_touch_denylist(self, client, fake_redis):
        self.db.users.get.return_value = {"user_id": "oidc-user-1", "active": False}
        with patch("docsgpt.api.oidc.routes.denylist") as deny:
            response = self._callback(client, fake_redis)

        assert "account_disabled" in response.headers["Location"]
        assert not deny.allow_user.called
        assert not deny.allow_idp_sub.called


@pytest.mark.unit
class TestSessionTokenMint:

    @pytest.fixture(autouse=True)
    def _db(self, db_mocks):
        self.db = db_mocks

    def _login_decoded(self, client, fake_redis, claims=None, **token_extra):
        state, nonce = _seed_state(client, fake_redis)
        claims = {**(claims or id_token_claims()), "nonce": nonce}
        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get([PUBLIC_JWK])
            mock_requests.post.return_value = _signed_token_response(claims, **token_extra)
            response = client.get(f"/api/auth/oidc/callback?code=abc&state={state}")
        handoff = response.headers["Location"].split("#oidc_code=", 1)[1]
        session_token = fake_redis.store[f"oidc:handoff:{handoff}"].decode("utf-8")
        return jwt.decode(session_token, JWT_SECRET, algorithms=["HS256"])

    def test_contains_jti_and_oidc_sub(self, client, fake_redis):
        decoded = self._login_decoded(client, fake_redis)

        assert len(decoded["jti"]) == 36
        assert decoded["oidc_sub"] == "oidc-user-1"
        assert "oidc_sid" not in decoded

    def test_oidc_sid_included_when_id_token_has_sid(self, client, fake_redis):
        decoded = self._login_decoded(client, fake_redis, claims=id_token_claims(sid="sess-42"))

        assert decoded["oidc_sid"] == "sess-42"

    def test_picture_claim_passthrough(self, client, fake_redis):
        decoded = self._login_decoded(
            client, fake_redis, claims=id_token_claims(picture="https://img.test/me.png")
        )

        assert decoded["picture"] == "https://img.test/me.png"

    def test_overlong_picture_dropped(self, client, fake_redis):
        decoded = self._login_decoded(
            client, fake_redis, claims=id_token_claims(picture="https://img.test/" + "x" * 2048)
        )

        assert "picture" not in decoded

    def test_refresh_token_stored_under_jti(self, client, fake_redis):
        decoded = self._login_decoded(client, fake_redis, refresh_token="rt-1")

        assert fake_redis.store[f"oidc:refresh:{decoded['jti']}"] == b"rt-1"

    def test_no_refresh_key_when_idp_sends_none(self, client, fake_redis):
        self._login_decoded(client, fake_redis)

        assert not any(key.startswith("oidc:refresh:") for key in fake_redis.store)


@pytest.mark.unit
class TestBackchannelLogoutRoute:

    URL = "/api/auth/oidc/backchannel-logout"

    @pytest.fixture(autouse=True)
    def _seams(self, db_mocks):
        self.db = db_mocks
        with patch("docsgpt.api.oidc.routes.denylist") as deny:
            self.denylist = deny
            yield

    def _post(self, client, claims=None, **kwargs):
        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get([PUBLIC_JWK])
            if claims is not None:
                kwargs.setdefault("data", {"logout_token": sign_id_token(claims)})
            return client.post(self.URL, **kwargs)

    def test_sub_logout_denylists_sub(self, client, fake_redis):
        response = self._post(client, logout_token_claims())

        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        self.denylist.deny_idp_sub.assert_called_once_with("oidc-user-1")
        self.denylist.deny_sid.assert_not_called()
        call = self.db.events.insert.call_args
        assert call.args == ("oidc-user-1", "backchannel_logout")
        assert call.kwargs["metadata"] is None

    def test_sid_only_logout_denylists_sid(self, client, fake_redis):
        claims = logout_token_claims(sid="sess-7", jti="bcl-jti-2")
        del claims["sub"]
        response = self._post(client, claims)

        assert response.status_code == 200
        self.denylist.deny_sid.assert_called_once_with("sess-7")
        self.denylist.deny_idp_sub.assert_not_called()
        call = self.db.events.insert.call_args
        assert call.args == ("sid:sess-7", "backchannel_logout")
        assert call.kwargs["metadata"] == {"sid": "sess-7"}

    def test_sub_and_sid_denylists_both(self, client, fake_redis):
        response = self._post(client, logout_token_claims(sid="sess-8", jti="bcl-jti-3"))

        assert response.status_code == 200
        self.denylist.deny_idp_sub.assert_called_once_with("oidc-user-1")
        self.denylist.deny_sid.assert_called_once_with("sess-8")

    def test_json_body_accepted(self, client, fake_redis):
        token = sign_id_token(logout_token_claims(jti="bcl-jti-4"))
        response = self._post(client, json={"logout_token": token})

        assert response.status_code == 200

    def test_missing_token_rejected(self, client, fake_redis):
        response = client.post(self.URL)

        assert response.status_code == 400
        assert response.headers["Cache-Control"] == "no-store"

    def test_missing_events_rejected(self, client, fake_redis):
        claims = logout_token_claims()
        del claims["events"]
        response = self._post(client, claims)

        assert response.status_code == 400
        assert response.get_json() == {"error": "invalid_logout_token"}
        assert response.headers["Cache-Control"] == "no-store"
        self.denylist.deny_idp_sub.assert_not_called()

    def test_nonce_present_rejected(self, client, fake_redis):
        response = self._post(client, logout_token_claims(nonce="n-1"))

        assert response.status_code == 400
        self.denylist.deny_idp_sub.assert_not_called()

    def test_bad_signature_rejected(self, client, fake_redis):
        rogue_pem = _generate_rsa_pem()
        token = sign_id_token(logout_token_claims(), key=rogue_pem)
        response = self._post(client, data={"logout_token": token})

        assert response.status_code == 400
        self.denylist.deny_idp_sub.assert_not_called()

    def test_jti_replay_rejected(self, client, fake_redis):
        token = sign_id_token(logout_token_claims(jti="bcl-jti-replay"))
        first = self._post(client, data={"logout_token": token})
        replay = self._post(client, data={"logout_token": token})

        assert first.status_code == 200
        assert replay.status_code == 400
        assert self.denylist.deny_idp_sub.call_count == 1

    def test_missing_jti_rejected(self, client, fake_redis):
        # jti is required (Back-Channel Logout 1.0) and underpins replay
        # protection — a token without one must not be accepted.
        claims = logout_token_claims()
        del claims["jti"]
        response = self._post(client, claims)

        assert response.status_code == 400
        self.denylist.deny_idp_sub.assert_not_called()

    def test_stale_iat_rejected(self, client, fake_redis):
        # Beyond the jti replay-cache window the token can no longer be deduped,
        # so an old iat is rejected outright (bounds replay after eviction).
        claims = logout_token_claims(jti="bcl-stale", iat=int(time.time()) - 10000)
        response = self._post(client, claims)

        assert response.status_code == 400
        self.denylist.deny_idp_sub.assert_not_called()

    def test_revocation_write_failure_returns_502(self, client, fake_redis):
        # Redis down: report failure so the IdP retries instead of recording a
        # logout that never revoked anything.
        self.denylist.deny_idp_sub.return_value = False
        response = self._post(client, logout_token_claims(jti="bcl-502"))

        assert response.status_code == 502
        assert response.get_json() == {"error": "revocation_unavailable"}


@pytest.mark.unit
class TestRefreshRoute:

    URL = "/api/auth/oidc/refresh"

    @pytest.fixture(autouse=True)
    def _seams(self, db_mocks):
        self.db = db_mocks
        with patch("docsgpt.api.oidc.routes.denylist") as deny:
            deny.is_denied.return_value = False
            self.denylist = deny
            yield

    def _auth(self, token):
        return {"Authorization": f"Bearer {token}"}

    def _login(self, client, fake_redis, *, userinfo=None, **claims):
        """Obtain a real signed session and its server-side refresh token through the callback."""
        state, nonce = _seed_state(client, fake_redis)
        with patch("docsgpt.api.oidc.provider.requests") as http:
            http.get.side_effect = make_fake_get([PUBLIC_JWK], userinfo=userinfo)
            http.post.return_value = _signed_token_response(
                id_token_claims(nonce=nonce, **claims), refresh_token="rt-1"
            )
            response = client.get(f"/api/auth/oidc/callback?code=abc&state={state}")
        code = response.headers["Location"].split("#oidc_code=")[1]
        return client.post("/api/auth/oidc/token", json={"code": code}).get_json()["token"]

    def _refresh(self, client, token, idp_response=None, idp_status=200, userinfo=None, userinfo_status=200):
        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get(
                [PUBLIC_JWK], userinfo=userinfo, userinfo_status=userinfo_status
            )
            mock_requests.post.return_value = Mock(
                status_code=idp_status,
                text="error",
                json=Mock(return_value=idp_response or {}),
            )
            response = client.post(self.URL, headers=self._auth(token))
            return response, mock_requests

    def test_happy_path_rotates_refresh_token(self, client, fake_redis):
        token = make_session_token()
        fake_redis.store["oidc:refresh:jti-1"] = b"rt-old"
        id_claims = id_token_claims(sid="sess-1")
        del id_claims["nonce"]
        response, mock_requests = self._refresh(
            client,
            token,
            idp_response={
                "access_token": "at-2",
                "refresh_token": "rt-new",
                "id_token": sign_id_token(id_claims),
            },
        )

        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        decoded = jwt.decode(
            response.get_json()["token"], JWT_SECRET, algorithms=["HS256"]
        )
        assert decoded["sub"] == "oidc-user-1"
        assert decoded["jti"] != "jti-1"
        assert decoded["oidc_sub"] == "oidc-user-1"
        assert decoded["oidc_sid"] == "sess-1"
        assert "oidc:refresh:jti-1" not in fake_redis.store
        assert fake_redis.store[f"oidc:refresh:{decoded['jti']}"] == b"rt-new"
        sent = mock_requests.post.call_args.kwargs["data"]
        assert sent["grant_type"] == "refresh_token"
        assert sent["refresh_token"] == "rt-old"
        call = self.db.events.insert.call_args
        assert call.args == ("oidc-user-1", "oidc_refresh")

    def test_identity_reused_when_no_id_token_returned(self, client, fake_redis):
        token = make_session_token(
            email="user@example.com", name="OIDC User", oidc_sid="sess-2"
        )
        fake_redis.store["oidc:refresh:jti-1"] = b"rt-old"
        response, _ = self._refresh(client, token, idp_response={"access_token": "at-2"})

        assert response.status_code == 200
        decoded = jwt.decode(
            response.get_json()["token"], JWT_SECRET, algorithms=["HS256"]
        )
        assert decoded["sub"] == "oidc-user-1"
        assert decoded["email"] == "user@example.com"
        assert decoded["oidc_sid"] == "sess-2"
        # IdP kept the old refresh token, so it is re-stored under the new jti.
        assert fake_redis.store[f"oidc:refresh:{decoded['jti']}"] == b"rt-old"

    def test_refresh_reconciles_oidc_admin_with_fresh_claims(
        self, client, fake_redis, monkeypatch
    ):
        monkeypatch.setattr(settings, "OIDC_ADMIN_GROUPS", "admins")
        token = make_session_token()
        fake_redis.store["oidc:refresh:jti-1"] = b"rt-old"
        id_claims = id_token_claims(groups=["admins"])
        del id_claims["nonce"]
        roles_repo = Mock()
        roles_repo.reconcile_oidc_admin.return_value = "granted"
        with patch(
            "docsgpt.api.oidc.routes.UserRolesRepository", return_value=roles_repo
        ):
            response, _ = self._refresh(
                client,
                token,
                idp_response={
                    "access_token": "at-2",
                    "refresh_token": "rt-new",
                    "id_token": sign_id_token(id_claims),
                },
            )
        assert response.status_code == 200
        roles_repo.reconcile_oidc_admin.assert_called_once_with("oidc-user-1", True)

    def test_refresh_absent_groups_claim_does_not_revoke(
        self, client, fake_redis, monkeypatch
    ):
        # Same absent-claim guard as the login path: a refresh id_token carrying
        # no groups claim (and no userinfo backfill) must NOT revoke admin.
        monkeypatch.setattr(settings, "OIDC_ADMIN_GROUPS", "admins")
        token = make_session_token()
        fake_redis.store["oidc:refresh:jti-1"] = b"rt-old"
        id_claims = id_token_claims()  # no groups claim
        del id_claims["nonce"]
        roles_repo = Mock()
        with patch(
            "docsgpt.api.oidc.routes.UserRolesRepository", return_value=roles_repo
        ):
            response, _ = self._refresh(
                client,
                token,
                userinfo={"sub": "oidc-user-1"},
                idp_response={
                    "access_token": "at-2",
                    "refresh_token": "rt-new",
                    "id_token": sign_id_token(id_claims),
                },
            )
        assert response.status_code == 200
        roles_repo.reconcile_oidc_admin.assert_not_called()

    def test_refresh_denied_when_groups_no_longer_allowed(
        self, client, fake_redis, monkeypatch
    ):
        monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", "admins")
        token = make_session_token()
        fake_redis.store["oidc:refresh:jti-1"] = b"rt-old"
        id_claims = id_token_claims(groups=["users"])
        del id_claims["nonce"]
        response, _ = self._refresh(
            client,
            token,
            idp_response={
                "access_token": "at-2",
                "refresh_token": "rt-new",
                "id_token": sign_id_token(id_claims),
            },
        )

        assert response.status_code == 401
        assert response.get_json() == {"error": "not_authorized"}
        # Denial is audited and no renewed session/refresh token exists.
        call = self.db.events.insert.call_args
        assert call.args[1] == "oidc_login_denied"
        assert call.kwargs["metadata"]["via"] == "refresh"
        assert not any(k.startswith("oidc:refresh:") for k in fake_redis.store)

    def test_refresh_denial_names_the_groups_overage(self, client, fake_redis, monkeypatch, caplog):
        monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", "admins")
        token = make_session_token()
        fake_redis.store["oidc:refresh:jti-1"] = b"rt-old"
        id_claims = id_token_claims(**GROUPS_OVERAGE_CLAIMS)
        del id_claims["nonce"]
        with caplog.at_level(logging.INFO, logger="docsgpt.api.oidc.routes"):
            response, _ = self._refresh(
                client,
                token,
                idp_response={"refresh_token": "rt-new", "id_token": sign_id_token(id_claims)},
            )

        assert response.status_code == 401
        assert response.get_json() == {"error": "not_authorized"}
        call = self.db.events.insert.call_args
        assert call.kwargs["metadata"] == {
            "reason": "not_authorized",
            "via": "refresh",
            "groups": None,
            "groups_overage": True,
        }
        assert "overage" in caplog.text
        assert OVERAGE_GRAPH_ENDPOINT not in caplog.text

    def test_refresh_allowed_when_group_still_matches(
        self, client, fake_redis, monkeypatch
    ):
        monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", "users, admins")
        token = make_session_token()
        fake_redis.store["oidc:refresh:jti-1"] = b"rt-old"
        id_claims = id_token_claims(groups=["users"])
        del id_claims["nonce"]
        response, _ = self._refresh(
            client,
            token,
            idp_response={
                "access_token": "at-2",
                "refresh_token": "rt-new",
                "id_token": sign_id_token(id_claims),
            },
        )

        assert response.status_code == 200

    @pytest.mark.parametrize("rule", ["OIDC_ALLOWED_GROUPS", "OIDC_ADMIN_GROUPS"])
    def test_no_id_token_without_a_session_decision_requires_sign_in(
        self, client, fake_redis, monkeypatch, rule
    ):
        monkeypatch.setattr(settings, rule, "admins")
        token = make_session_token(groups=["admins"], roles=["admin"])
        fake_redis.store["oidc:refresh:jti-1"] = b"rt-old"
        response, http = self._refresh(client, token, {"access_token": "at-2"}, userinfo={"groups": ["admins"]})

        assert response.status_code == 401
        assert response.get_json() == {"error": "reauth_required"}
        assert not any(key.startswith("oidc:refresh:") for key in fake_redis.store)
        assert DISCOVERY["userinfo_endpoint"] not in [call.args[0] for call in http.get.call_args_list]
        self.denylist.deny_user.assert_not_called()

    @pytest.mark.parametrize("via_userinfo", [True, False])
    def test_no_id_token_reuses_only_this_sessions_verified_decision_across_rotations(
        self, client, fake_redis, monkeypatch, via_userinfo
    ):
        monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", "devs, contributors")
        monkeypatch.setattr(settings, "OIDC_ADMIN_GROUPS", "admins")
        monkeypatch.setattr(settings, "OIDC_USER_ID_CLAIM", "email")
        monkeypatch.setattr(settings, "OIDC_GROUPS_CLAIM", "roles")
        groups = ["devs", "admins", "private-membership"]
        claims = {"userinfo": {"sub": "oidc-user-1", "roles": groups}} if via_userinfo else {"roles": groups}
        with patch("docsgpt.api.oidc.routes.UserRolesRepository") as roles:
            roles.return_value.reconcile_oidc_admin.return_value = "granted"
            token = self._login(client, fake_redis, **claims)
            monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", "contributors,devs")
            for i in range(2, 5):
                decoded = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
                assert "private-membership" not in str(decoded)
                assert decoded["sub"] == "user@example.com" and decoded["oidc_sub"] == "oidc-user-1"
                response, http = self._refresh(client, token, {"access_token": "at", "refresh_token": f"rt-{i}"})
                assert response.status_code == 200
                assert DISCOVERY["userinfo_endpoint"] not in [call.args[0] for call in http.get.call_args_list]
                assert http.post.call_args.kwargs["data"]["refresh_token"] == f"rt-{i - 1}"
                assert f"oidc:refresh:{decoded['jti']}" not in fake_redis.store
                token = response.get_json()["token"]
            # A stale group decision must never write a grant back over a later revocation.
            roles.return_value.reconcile_oidc_admin.assert_called_once_with("user@example.com", True)

    @pytest.mark.parametrize(
        "setting, value",
        [
            ("OIDC_ALLOWED_GROUPS", "other"),
            ("OIDC_ADMIN_GROUPS", "other"),
            ("OIDC_GROUPS_CLAIM", "other"),
            ("OIDC_USER_ID_CLAIM", "email"),
            ("OIDC_CLIENT_ID", "new-client"),
            ("OIDC_ISSUER", "https://new-idp.test"),
        ],
    )
    def test_no_reuse_under_a_different_group_or_identity_configuration(
        self, client, fake_redis, monkeypatch, setting, value
    ):
        monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", "users")
        token = self._login(client, fake_redis, groups=["users"])
        monkeypatch.setattr(settings, setting, value)
        response, _ = self._refresh(client, token, {"access_token": "at"})
        assert response.status_code == 401
        assert response.get_json() == {"error": "reauth_required"}

    def test_fresh_membership_establishes_a_decision_for_an_older_session(self, client, fake_redis, monkeypatch):
        monkeypatch.setattr(settings, "OIDC_ADMIN_GROUPS", "admins")
        fake_redis.set("oidc:refresh:jti-1", "rt-1")
        with patch("docsgpt.api.oidc.routes.UserRolesRepository") as roles:
            response, _ = self._refresh(
                client, make_session_token(), {"id_token": sign_id_token(id_token_claims(groups=[]))}
            )
            assert response.status_code == 200
            renewed, _ = self._refresh(client, response.get_json()["token"], {"access_token": "at"})
            assert renewed.status_code == 200
            roles.return_value.reconcile_oidc_admin.assert_called_once_with("oidc-user-1", False)

    def test_missing_groups_cannot_create_a_prior_decision_for_an_admin_only_login(
        self, client, fake_redis, monkeypatch
    ):
        monkeypatch.setattr(settings, "OIDC_ADMIN_GROUPS", "admins")
        token = self._login(client, fake_redis, userinfo={"sub": "oidc-user-1"})
        response, _ = self._refresh(client, token, {"access_token": "at"})
        assert response.status_code == 401
        assert response.get_json() == {"error": "reauth_required"}

    @pytest.mark.parametrize("missing", [{}, GROUPS_OVERAGE_CLAIMS, {"hasgroups": True}])
    def test_missing_groups_after_userinfo_retain_recently_verified_access_and_audit_overage(
        self, client, fake_redis, monkeypatch, missing, caplog
    ):
        monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", "users")
        monkeypatch.setattr(settings, "OIDC_ADMIN_GROUPS", "admins")
        with patch("docsgpt.api.oidc.routes.UserRolesRepository") as roles:
            token = self._login(client, fake_redis, groups=["admins", "users"])
            response, http = self._refresh(
                client,
                token,
                {"access_token": "at", "id_token": sign_id_token(id_token_claims(**missing))},
                userinfo={"sub": "oidc-user-1"},
            )
            assert response.status_code == 200
            assert DISCOVERY["userinfo_endpoint"] in [call.args[0] for call in http.get.call_args_list]
            event = self.db.events.insert.call_args
            assert event.args[1] == "oidc_refresh"
            assert event.kwargs["metadata"].get("groups_overage", False) == bool(missing)
            assert OVERAGE_GRAPH_ENDPOINT not in str(event) + caplog.text
            renewed, _ = self._refresh(client, response.get_json()["token"], {"access_token": "at-2"})
            assert renewed.status_code == 200
            with _groups_clock(time.time() + 86400):
                refused, _ = self._refresh(
                    client,
                    renewed.get_json()["token"],
                    {"access_token": "at-3", "id_token": sign_id_token(id_token_claims(**missing))},
                    userinfo={"sub": "oidc-user-1"},
                )
            assert refused.status_code == 401
            assert refused.get_json() == {"error": "not_authorized"}
            roles.return_value.reconcile_oidc_admin.assert_called_once_with("oidc-user-1", True)
            self.denylist.deny_user.assert_not_called()

    def test_expired_session_rejected(self, client, fake_redis):
        token = make_session_token(exp=int(time.time()) - 120)
        response = client.post(self.URL, headers=self._auth(token))

        assert response.status_code == 401
        assert response.get_json() == {"error": "token_expired"}

    def test_garbage_token_rejected(self, client, fake_redis):
        response = client.post(self.URL, headers=self._auth("not-a-jwt"))

        assert response.status_code == 401
        assert response.get_json() == {"error": "invalid_token"}

    def test_missing_authorization_rejected(self, client, fake_redis):
        response = client.post(self.URL)

        assert response.status_code == 401
        assert response.get_json() == {"error": "invalid_token"}

    def test_session_without_jti_rejected(self, client, fake_redis):
        token = make_session_token(jti=None)
        response = client.post(self.URL, headers=self._auth(token))

        assert response.status_code == 401
        assert response.get_json() == {"error": "invalid_token"}

    def test_denylisted_session_rejected(self, client, fake_redis):
        self.denylist.is_denied.return_value = True
        token = make_session_token()
        fake_redis.store["oidc:refresh:jti-1"] = b"rt-old"
        response = client.post(self.URL, headers=self._auth(token))

        assert response.status_code == 401
        assert response.get_json() == {"error": "token_revoked"}
        assert "oidc:refresh:jti-1" in fake_redis.store

    def test_revocation_during_grant_blocks_renewal(self, client, fake_redis):
        # is_denied passes the pre-grant check, but a back-channel logout lands
        # during the IdP grant; the pre-mint re-check (anchored on the old iat)
        # must catch it instead of minting a session that escapes the watermark.
        self.denylist.is_denied.side_effect = [False, True]
        token = make_session_token()
        fake_redis.store["oidc:refresh:jti-1"] = b"rt-old"
        id_claims = id_token_claims(sid="sess-1")
        del id_claims["nonce"]
        response, _ = self._refresh(
            client,
            token,
            idp_response={
                "access_token": "at-2",
                "refresh_token": "rt-new",
                "id_token": sign_id_token(id_claims),
            },
        )

        assert response.status_code == 401
        assert response.get_json() == {"error": "token_revoked"}

    def test_revocation_during_grant_blocks_role_writes(self, client, fake_redis, monkeypatch):
        monkeypatch.setattr(settings, "OIDC_ADMIN_GROUPS", "admins")
        fake_redis.set("oidc:refresh:jti-1", "rt-1")
        self.denylist.is_denied.side_effect = [False, True]
        with patch("docsgpt.api.oidc.routes.UserRolesRepository") as roles:
            response, _ = self._refresh(
                client,
                make_session_token(),
                {"id_token": sign_id_token(id_token_claims(groups=["admins"]))},
            )
        assert response.status_code == 401
        assert response.get_json()["error"] == "token_revoked"
        roles.assert_not_called()

    @pytest.mark.parametrize("with_id_token", [False, True])
    def test_account_disabled_during_grant_is_refused_before_writing_roles(
        self, client, fake_redis, monkeypatch, with_id_token
    ):
        body = {"access_token": "at"}
        if with_id_token:
            monkeypatch.setattr(settings, "OIDC_ADMIN_GROUPS", "admins")
            body["id_token"] = sign_id_token(id_token_claims(groups=["admins"]))
        fake_redis.set("oidc:refresh:jti-1", "rt-1")
        self.db.users.get.side_effect = [{"active": True}, {"active": False}]
        with patch("docsgpt.api.oidc.routes.UserRolesRepository") as roles:
            response, _ = self._refresh(client, make_session_token(), body)
        assert response.status_code == 401
        assert response.get_json()["error"] == "account_disabled"
        roles.assert_not_called()
        assert not any(key.startswith("oidc:refresh:") for key in fake_redis.store)

    @pytest.mark.parametrize("before_grant", [True, False])
    def test_database_lookup_failure_is_retryable_and_keeps_the_current_credential(
        self, client, fake_redis, before_grant
    ):
        fake_redis.set("oidc:refresh:jti-1", "rt-1")
        self.db.users.get.side_effect = ([] if before_grant else [{"active": True}]) + [RuntimeError("db down")]
        response, http = self._refresh(client, make_session_token(), {"access_token": "at", "refresh_token": "rt-2"})
        assert response.status_code == 503
        assert http.post.call_count == (0 if before_grant else 1)
        assert fake_redis.store == {"oidc:refresh:jti-1": b"rt-1" if before_grant else b"rt-2"}
        self.db.events.insert.assert_not_called()

    @pytest.mark.parametrize("groups", [[], ["admins"]])
    def test_failed_role_write_never_renews_stale_privileges(self, client, fake_redis, monkeypatch, groups):
        monkeypatch.setattr(settings, "OIDC_ADMIN_GROUPS", "admins")
        fake_redis.set("oidc:refresh:jti-1", "rt-1")
        with patch("docsgpt.api.oidc.routes.UserRolesRepository") as roles:
            roles.return_value.reconcile_oidc_admin.side_effect = RuntimeError("db down")
            response, _ = self._refresh(
                client,
                make_session_token(),
                {"refresh_token": "rt-2", "id_token": sign_id_token(id_token_claims(groups=groups))},
            )
        assert response.status_code == 503
        assert "token" not in response.get_json()
        assert not any(call.args[1] == "oidc_refresh" for call in self.db.events.insert.call_args_list)
        if not groups:
            self.denylist.deny_user.assert_called_once_with("oidc-user-1")
        else:
            assert fake_redis.store == {"oidc:refresh:jti-1": b"rt-2"}

    def test_even_failed_demotion_does_not_skip_allowlist_revocation(self, client, fake_redis, monkeypatch):
        monkeypatch.setattr(settings, "OIDC_ADMIN_GROUPS", "admins")
        monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", "users")
        fake_redis.set("oidc:refresh:jti-1", "rt-1")
        with patch("docsgpt.api.oidc.routes.UserRolesRepository") as roles:
            roles.return_value.reconcile_oidc_admin.side_effect = RuntimeError("db down")
            response, _ = self._refresh(
                client, make_session_token(), {"id_token": sign_id_token(id_token_claims(groups=[]))}
            )
        assert response.status_code == 401
        assert response.get_json()["error"] == "not_authorized"
        self.denylist.deny_user.assert_called_once_with("oidc-user-1")
        roles.return_value.reconcile_oidc_admin.assert_called_once_with("oidc-user-1", False)
        assert not any(key.startswith("oidc:refresh:") for key in fake_redis.store)

    def test_redis_read_failure_can_be_retried_without_spending_the_grant(self, client, fake_redis):
        fake_redis.set("oidc:refresh:jti-1", "rt-1")
        with patch.object(fake_redis, "getdel", side_effect=ConnectionError):
            response, http = self._refresh(client, make_session_token(), {"access_token": "at"})
        assert response.status_code == 503
        http.post.assert_not_called()
        assert fake_redis.store == {"oidc:refresh:jti-1": b"rt-1"}

    def test_rotated_token_write_failure_never_returns_an_unrenewable_session(self, client, fake_redis):
        fake_redis.set("oidc:refresh:jti-1", "rt-1")
        save = fake_redis.set

        def fail_new_key(key, value, **kwargs):
            if key != "oidc:refresh:jti-1":
                raise ConnectionError
            return save(key, value, **kwargs)

        with patch.object(fake_redis, "set", side_effect=fail_new_key):
            response, _ = self._refresh(client, make_session_token(), {"access_token": "at", "refresh_token": "rt-2"})
        assert response.status_code == 503
        assert fake_redis.store == {"oidc:refresh:jti-1": b"rt-2"}
        self.db.events.insert.assert_not_called()

    def test_disabled_user_rejected(self, client, fake_redis):
        self.db.users.get.return_value = {"user_id": "oidc-user-1", "active": False}
        token = make_session_token()
        fake_redis.store["oidc:refresh:jti-1"] = b"rt-old"
        response = client.post(self.URL, headers=self._auth(token))

        assert response.status_code == 401
        assert response.get_json() == {"error": "account_disabled"}

    def test_no_stored_refresh_token_404(self, client, fake_redis):
        token = make_session_token()
        response = client.post(self.URL, headers=self._auth(token))

        assert response.status_code == 404
        assert response.get_json() == {"error": "no_refresh_token"}

    def test_idp_refresh_failure_401(self, client, fake_redis):
        token = make_session_token()
        fake_redis.store["oidc:refresh:jti-1"] = b"rt-old"
        response, _ = self._refresh(client, token, idp_status=400)

        assert response.status_code == 401
        assert response.get_json() == {"error": "refresh_failed"}

    def test_503_when_redis_unavailable(self, client):
        token = make_session_token()
        with patch("docsgpt.api.oidc.routes.get_redis_instance", return_value=None):
            response = client.post(self.URL, headers=self._auth(token))

        assert response.status_code == 503
        assert response.get_json() == {"error": "redis_unavailable"}

    def test_transient_idp_failure_503_and_token_restored(self, client, fake_redis):
        # 5xx from the IdP is transient: keep the (still-valid) refresh token and
        # tell the client to retry rather than dropping a live session.
        token = make_session_token()
        fake_redis.store["oidc:refresh:jti-1"] = b"rt-old"
        response, _ = self._refresh(client, token, idp_status=503)

        assert response.status_code == 503
        assert response.get_json() == {"error": "refresh_unavailable"}
        assert fake_redis.store["oidc:refresh:jti-1"] == b"rt-old"

    def test_changed_subject_rejected_before_looking_up_the_other_account(self, client, fake_redis):
        token = make_session_token()
        fake_redis.store["oidc:refresh:jti-1"] = b"rt-old"
        self.db.users.get.side_effect = (
            lambda uid: {"user_id": uid, "active": False} if uid == "oidc-user-2" else None
        )
        id_claims = id_token_claims(sub="oidc-user-2")
        del id_claims["nonce"]
        response, _ = self._refresh(
            client,
            token,
            idp_response={
                "access_token": "at-2",
                "refresh_token": "rt-new",
                "id_token": sign_id_token(id_claims),
            },
        )

        assert response.status_code == 401
        assert response.get_json() == {"error": "reauth_required"}
        self.db.users.get.assert_called_once_with("oidc-user-1")

    def test_provider_subject_checked_before_userinfo_even_for_an_email_login(
        self, client, fake_redis, monkeypatch
    ):
        monkeypatch.setattr(settings, "OIDC_USER_ID_CLAIM", "email")
        monkeypatch.setattr(settings, "OIDC_ADMIN_GROUPS", "admins")
        token = make_session_token(sub="user@example.com")
        fake_redis.set("oidc:refresh:jti-1", "rt-old")
        with patch("docsgpt.api.oidc.routes.UserRolesRepository") as roles:
            response, http = self._refresh(
                client,
                token,
                {"access_token": "at", "id_token": sign_id_token(id_token_claims(sub="other"))},
                userinfo={"sub": "other", "groups": ["admins"]},
            )
        assert response.status_code == 401
        assert response.get_json()["error"] == "reauth_required"
        assert DISCOVERY["userinfo_endpoint"] not in [call.args[0] for call in http.get.call_args_list]
        roles.assert_not_called()
        assert not any(key.startswith("oidc:refresh:") for key in fake_redis.store)

    @pytest.mark.parametrize("via_userinfo", [True, False])
    def test_remapped_local_identity_never_changes_account_or_roles(
        self, client, fake_redis, monkeypatch, via_userinfo
    ):
        monkeypatch.setattr(settings, "OIDC_USER_ID_CLAIM", "oid")
        monkeypatch.setattr(settings, "OIDC_ADMIN_GROUPS", "admins")
        token = make_session_token(sub="original")
        fake_redis.set("oidc:refresh:jti-1", "rt-old")
        claims = id_token_claims(groups=["admins"])
        if not via_userinfo:
            claims["oid"] = "other"
        with patch("docsgpt.api.oidc.routes.UserRolesRepository") as roles:
            response, _ = self._refresh(
                client,
                token,
                {"access_token": "at", "id_token": sign_id_token(claims)},
                userinfo={"sub": "oidc-user-1", "oid": "other"},
            )
        assert response.status_code == 401
        assert response.get_json()["error"] == "reauth_required"
        roles.assert_not_called()
        self.db.users.get.assert_called_once_with("original")

    def test_same_provider_subject_backfills_user_id_and_groups(self, client, fake_redis, monkeypatch):
        monkeypatch.setattr(settings, "OIDC_USER_ID_CLAIM", "oid")
        monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", "devs")
        token = make_session_token(sub="object-42")
        fake_redis.set("oidc:refresh:jti-1", "rt-old")
        response, _ = self._refresh(
            client,
            token,
            {"access_token": "at", "id_token": sign_id_token(id_token_claims())},
            userinfo={"sub": "oidc-user-1", "oid": "object-42", "groups": ["devs"]},
        )
        assert response.status_code == 200
        renewed = jwt.decode(response.get_json()["token"], JWT_SECRET, algorithms=["HS256"])
        assert renewed["sub"] == "object-42"
        assert renewed["oidc_sub"] == "oidc-user-1"

    def test_userinfo_subject_mismatch_never_falls_back(self, client, fake_redis, monkeypatch):
        monkeypatch.setattr(settings, "OIDC_ADMIN_GROUPS", "admins")
        token = make_session_token()
        fake_redis.set("oidc:refresh:jti-1", "rt-old")
        with patch("docsgpt.api.oidc.routes.UserRolesRepository") as roles:
            response, _ = self._refresh(
                client,
                token,
                {"access_token": "at", "id_token": sign_id_token(id_token_claims())},
                userinfo={"sub": "other", "groups": ["admins"]},
            )
        assert response.status_code == 401
        roles.assert_not_called()
        assert not any(key.startswith("oidc:refresh:") for key in fake_redis.store)

    @pytest.mark.parametrize("status", [408, 429, 503])
    def test_temporary_grant_failure_restores_only_remaining_lifetime(self, client, fake_redis, status):
        exp = int(time.time()) + 52
        fake_redis.set("oidc:refresh:jti-1", "rt-1")
        response, _ = self._refresh(client, make_session_token(exp=exp), idp_status=status)
        assert response.status_code == 503
        assert fake_redis.store == {"oidc:refresh:jti-1": b"rt-1"}
        assert fake_redis.expiries["oidc:refresh:jti-1"] == exp

    @pytest.mark.parametrize("status", [200, 400])
    @pytest.mark.parametrize("error", ["temporarily_unavailable", "server_error"])
    def test_explicit_provider_outage_keeps_the_session_retryable(self, client, fake_redis, status, error):
        fake_redis.set("oidc:refresh:jti-1", "rt-1")
        response, _ = self._refresh(client, make_session_token(), {"error": error}, idp_status=status)
        assert response.status_code == 503
        assert fake_redis.store == {"oidc:refresh:jti-1": b"rt-1"}
        self.db.events.insert.assert_not_called()

    def test_error_response_is_never_a_successful_grant(self, client, fake_redis):
        fake_redis.set("oidc:refresh:jti-1", "rt-1")
        body = {"error": "invalid_grant", "access_token": "unused"}
        response, _ = self._refresh(client, make_session_token(), body)
        assert response.status_code == 401
        assert not fake_redis.store
        self.db.events.insert.assert_not_called()

    @pytest.mark.parametrize("rotated", [True, False])
    def test_userinfo_outage_keeps_current_refresh_token_for_retry(
        self, client, fake_redis, monkeypatch, rotated
    ):
        monkeypatch.setattr(settings, "OIDC_ADMIN_GROUPS", "admins")
        monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", "devs")
        exp = int(time.time()) + 95
        token = make_session_token(exp=exp)
        fake_redis.set("oidc:refresh:jti-1", "rt-1")
        body = {"access_token": "at", "id_token": sign_id_token(id_token_claims())}
        if rotated:
            body["refresh_token"] = "rt-2"
        with patch("docsgpt.api.oidc.routes.UserRolesRepository") as roles:
            response, _ = self._refresh(client, token, body, userinfo={}, userinfo_status=503)
            assert response.status_code == 503
            assert response.get_json() == {"error": "refresh_unavailable"}
            roles.assert_not_called()
            self.db.events.insert.assert_not_called()
            self.denylist.deny_user.assert_not_called()
            expected = "rt-2" if rotated else "rt-1"
            assert fake_redis.store == {"oidc:refresh:jti-1": expected.encode()}
            assert fake_redis.expiries["oidc:refresh:jti-1"] == exp
            response, http = self._refresh(client, token, body, userinfo={"sub": "oidc-user-1", "groups": ["devs"]})
            assert http.post.call_args.kwargs["data"]["refresh_token"] == expected
            assert response.status_code == 200

    def test_temporary_jwks_failure_retains_rotated_token(self, client, fake_redis):
        from docsgpt.api.oidc import provider

        exp = int(time.time()) + 95
        fake_redis.set("oidc:refresh:jti-1", "rt-1")
        with patch.object(provider, "get_jwks", side_effect=provider.OIDCTransientError("outage")):
            response, _ = self._refresh(
                client,
                make_session_token(exp=exp),
                {"refresh_token": "rt-2", "id_token": sign_id_token(id_token_claims())},
            )
        assert response.status_code == 503
        assert fake_redis.store == {"oidc:refresh:jti-1": b"rt-2"}
        assert fake_redis.expiries["oidc:refresh:jti-1"] == exp

    @pytest.mark.parametrize("old_kid", ["old-key", KID])
    def test_jwks_outage_during_rotation_stays_retryable_until_refetch(
        self, client: FlaskClient, fake_redis: FakeRedis, old_kid: str
    ) -> None:
        """Keep each rotated credential under the original expiry while keys are unavailable."""
        from docsgpt.api.oidc import provider

        old_pem = _generate_rsa_pem()
        old_key = {**_public_jwk(old_pem), "kid": old_kid}
        old_token = sign_id_token(id_token_claims(), kid=old_kid, key=old_pem)
        new_token = sign_id_token(id_token_claims())
        exp = int(time.time()) + 95
        session = make_session_token(exp=exp)
        fake_redis.set("oidc:refresh:jti-1", "rt-1")
        with patch.object(provider, "time") as clock:
            clock.time.return_value = time.time()
            with patch.object(provider.requests, "get", side_effect=make_fake_get([old_key])):
                provider.get_jwks()
            with patch.object(provider, "_fetch_json", side_effect=provider.OIDCTransientError("down")) as fetch:
                for index in (1, 2):
                    response, http = self._refresh(
                        client, session, {"refresh_token": f"rt-{index + 1}", "id_token": new_token}
                    )
                    assert http.post.call_args.kwargs["data"]["refresh_token"] == f"rt-{index}"
                    assert response.status_code == 503
                    assert fake_redis.store == {"oidc:refresh:jti-1": f"rt-{index + 1}".encode()}
                    assert fake_redis.expiries["oidc:refresh:jti-1"] == exp
                    # Tokens verifiable with the cached key are still usable.
                    assert provider.validate_id_token(old_token)["sub"] == "oidc-user-1"
                    clock.time.return_value += 7.5
                fetch.assert_called_once_with(DISCOVERY["jwks_uri"])
            response, http = self._refresh(client, session, {"id_token": new_token})
        assert response.status_code == 200
        assert http.post.call_args.kwargs["data"]["refresh_token"] == "rt-3"
        assert "oidc:refresh:jti-1" not in fake_redis.store

    def test_expired_session_within_jwt_leeway_cannot_refresh(self, client, fake_redis):
        fake_redis.set("oidc:refresh:jti-1", "rt-1")
        response, http = self._refresh(client, make_session_token(exp=int(time.time()) - 2), {"access_token": "at"})
        assert response.status_code == 401
        assert response.get_json()["error"] == "token_expired"
        http.post.assert_not_called()

    @pytest.mark.parametrize("outage", [True, False])
    def test_expiry_during_grant_prevents_retry_or_renewal(self, client, fake_redis, outage):
        from docsgpt.api.oidc import provider, routes

        exp = int(time.time()) + 20
        fake_redis.set("oidc:refresh:jti-1", "rt-1")
        clock = Mock()
        clock.time.return_value = exp - 10

        def grant(token):
            clock.time.return_value = exp
            if outage:
                raise provider.OIDCTransientError("offline")
            return {"access_token": "at", "refresh_token": "rt-2"}

        with patch.object(routes, "time", clock), patch.object(provider, "refresh_grant", side_effect=grant):
            response = client.post(self.URL, headers=self._auth(make_session_token(exp=exp)))
        assert response.status_code == 401
        assert response.get_json()["error"] == "token_expired"
        assert fake_redis.store == {}


PRINCIPAL = "__team__3f1f2bd6-8a87-4f7e-9c2b-2f76c1a4f0d3"


@contextmanager
def _groups_clock(now: float) -> Iterator[None]:
    """Move only the clock that dates group evidence, leaving JWT expiry on real time."""
    with patch("docsgpt.api.oidc.groups.time") as clock:
        clock.time.return_value = now
        yield


@pytest.mark.unit
class TestGroupReuseAge:
    """A stored group decision renews a session only until its evidence is too old."""

    HOUR = 3600
    MISSING = [
        pytest.param({}, id="missing"),
        pytest.param(GROUPS_OVERAGE_CLAIMS, id="overage"),
        pytest.param({"hasgroups": True}, id="hasgroups"),
        pytest.param(None, id="no-id-token"),
    ]

    @pytest.fixture(autouse=True)
    def _seams(self, db_mocks, fake_redis, client, monkeypatch):
        monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", "users")
        self.db, self.redis, self.client = db_mocks, fake_redis, client
        self.start = int(time.time())

    def _sign_in(self, hours=0, **claims):
        """Return the callback's error, or the session token it issued."""
        state, nonce = _seed_state(self.client, self.redis)
        with _groups_clock(self.start + hours * self.HOUR), patch("docsgpt.api.oidc.provider.requests") as http:
            http.get.side_effect = make_fake_get([PUBLIC_JWK], userinfo={"sub": "oidc-user-1"})
            http.post.return_value = _signed_token_response(
                id_token_claims(nonce=nonce, **claims), refresh_token="rt"
            )
            response = self.client.get(f"/api/auth/oidc/callback?code=abc&state={state}")
        kind, value = response.headers["Location"].split("#")[1].split("=")
        if kind == "oidc_error":
            return value
        return self.client.post("/api/auth/oidc/token", json={"code": value}).get_json()["token"]

    def _renew(self, token, hours, claims, *, via_userinfo=None):
        """Renew ``hours`` after sign-in. ``claims`` None means no ID token came back."""
        body = {"access_token": "at", "refresh_token": "rt"}
        if claims is not None:
            body["id_token"] = sign_id_token(id_token_claims(**claims))
        userinfo = {"sub": "oidc-user-1", **(via_userinfo or {})}
        with _groups_clock(self.start + hours * self.HOUR), patch("docsgpt.api.oidc.provider.requests") as http:
            http.get.side_effect = make_fake_get([PUBLIC_JWK], userinfo=userinfo)
            http.post.return_value = Mock(status_code=200, json=Mock(return_value=body))
            return self.client.post("/api/auth/oidc/refresh", headers={"Authorization": f"Bearer {token}"})

    @staticmethod
    def _claims(token):
        return jwt.decode(token, JWT_SECRET, algorithms=["HS256"])

    def _resign(self, token, **changes):
        """Sign a session as DocsGPT would, with claims changed or (None) left out."""
        claims = {**self._claims(token), **changes}
        return jwt.encode({k: v for k, v in claims.items() if v is not None}, JWT_SECRET, algorithm="HS256")

    def _assert_refused(self, response, claims):
        assert response.status_code == 401
        assert response.get_json() == {"error": "reauth_required" if claims is None else "not_authorized"}
        assert not any(key.startswith(("oidc:refresh:", "oidc:deny:")) for key in self.redis.store)
        if claims is not None:
            event = self.db.events.insert.call_args
            assert event.args == ("oidc-user-1", "oidc_login_denied")
            metadata = {"reason": "not_authorized", "groups": None, "via": "refresh"}
            assert event.kwargs["metadata"] == ({**metadata, "groups_overage": True} if claims else metadata)

    @pytest.mark.parametrize("missing", MISSING)
    def test_reuse_keeps_the_original_time_and_stops_at_the_limit(self, missing):
        token = self._sign_in(groups=["users"])
        for hours in (7.75, 15.5, 23.25):
            response = self._renew(token, hours, missing)
            assert response.status_code == 200
            assert self.db.events.insert.call_args.kwargs["metadata"]["groups_reused"] is True
            token = response.get_json()["token"]
            assert self._claims(token)["oidc_groups_verified_at"] == self.start
        self._assert_refused(self._renew(token, 24, missing), missing)

    @pytest.mark.parametrize("missing", MISSING)
    @pytest.mark.parametrize("via_userinfo", [True, False])
    def test_an_explicit_allowed_list_restarts_the_clock(self, missing, via_userinfo):
        token = self._renew(self._sign_in(groups=["users"]), 20, missing).get_json()["token"]
        groups = {"groups": ["users"]}
        # Evidence counts even for a session whose earlier decision is too old to reuse.
        response = self._renew(token, 30, {} if via_userinfo else groups, via_userinfo=groups if via_userinfo else None)
        assert response.status_code == 200
        token = response.get_json()["token"]
        assert self._claims(token)["oidc_groups_verified_at"] == self.start + 30 * self.HOUR
        assert self._renew(token, 53, missing).status_code == 200

    @pytest.mark.parametrize("missing", MISSING)
    @pytest.mark.parametrize(
        "verified_at",
        [None, "soon", True, 10**12],
        ids=["before-upgrade", "text", "boolean", "far-future"],
    )
    def test_a_session_without_a_usable_time_needs_a_fresh_sign_in(self, missing, verified_at):
        token = self._resign(self._sign_in(groups=["users"]), oidc_groups_verified_at=verified_at)
        self._assert_refused(self._renew(token, 0, missing), missing)

    def test_an_older_session_renews_on_explicit_groups_and_gains_a_time(self):
        token = self._resign(self._sign_in(groups=["users"]), oidc_groups_verified_at=None)
        response = self._renew(token, 1, {"groups": ["users"]})
        assert response.status_code == 200
        assert self._claims(response.get_json()["token"])["oidc_groups_verified_at"] == self.start + self.HOUR

    def test_a_tampered_time_is_rejected(self):
        token = self._sign_in(groups=["users"])
        header, _, signature = token.split(".")
        payload = {**self._claims(token), "oidc_groups_verified_at": self.start + 100 * self.HOUR}
        forged = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
        response = self._renew(f"{header}.{forged}.{signature}", 1, {})
        assert response.status_code == 401
        assert response.get_json() == {"error": "invalid_token"}

    @pytest.mark.parametrize("missing", MISSING)
    @pytest.mark.parametrize("hours", [-0.01, 0])
    def test_zero_turns_reuse_off(self, monkeypatch, missing, hours):
        """Even another API host with a slightly slower clock must not reuse the decision."""
        monkeypatch.setattr(settings, "OIDC_GROUPS_REUSE_MAX_AGE_SECONDS", 0)
        self._assert_refused(self._renew(self._sign_in(groups=["users"]), hours, missing), missing)

    def test_a_slightly_slower_clock_can_still_renew(self):
        assert self._renew(self._sign_in(groups=["users"]), -0.01, {}).status_code == 200

    @pytest.mark.parametrize("missing", MISSING)
    def test_an_admin_mapping_alone_has_no_deadline(self, monkeypatch, missing):
        """Without an allowlist there is no access decision to expire."""
        monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", None)
        monkeypatch.setattr(settings, "OIDC_ADMIN_GROUPS", "admins")
        with patch("docsgpt.api.oidc.routes.UserRolesRepository") as roles:
            roles.return_value.reconcile_oidc_admin.return_value = None
            token = self._sign_in(groups=["admins"])
            assert self._renew(token, 1000, missing).status_code == 200
            roles.return_value.reconcile_oidc_admin.assert_called_once_with("oidc-user-1", True)

    @pytest.mark.parametrize("claims", [{}, GROUPS_OVERAGE_CLAIMS, {"hasgroups": True}])
    def test_a_fresh_sign_in_still_needs_an_explicit_group(self, claims):
        assert self._sign_in(25, **claims) == "not_authorized"


@pytest.mark.unit
class TestRejectedUserinfo:
    """A rejected UserInfo call may cost an admin update, never an allowlist check."""

    #: allowed, admins, user id claim, sign-in result, renewal status, renewal error
    RULES = [
        pytest.param("users", None, "sub", "oidc_error=auth_failed", 401, "refresh_failed", id="allowlist"),
        pytest.param("users", "admins", "sub", "oidc_error=auth_failed", 401, "refresh_failed", id="both"),
        pytest.param(None, "admins", "sub", "oidc_code=", 200, None, id="admin-mapping"),
        pytest.param(" , ", "admins", "sub", "oidc_code=", 200, None, id="blank-allowlist"),
        pytest.param(None, None, "sub", "oidc_code=", 200, None, id="no-rules"),
        # UserInfo is also the source of a missing user id. The account cannot be guessed.
        pytest.param(None, None, "email", "oidc_error=missing_claim", 401, "reauth_required", id="no-rules-no-id"),
    ]

    @pytest.fixture(autouse=True)
    def _seams(self, db_mocks):
        self.db = db_mocks
        with patch("docsgpt.api.oidc.routes.UserRolesRepository") as roles:
            roles.return_value.reconcile_oidc_admin.return_value = None
            self.roles = roles.return_value
            yield

    def _sign_in(self, client, fake_redis, claims, userinfo_status=200):
        """Return the callback's redirect fragment."""
        state, nonce = _seed_state(client, fake_redis)
        with patch("docsgpt.api.oidc.provider.requests") as http:
            http.get.side_effect = make_fake_get([PUBLIC_JWK], userinfo={}, userinfo_status=userinfo_status)
            http.post.return_value = _signed_token_response({**claims, "nonce": nonce}, refresh_token="rt-1")
            response = client.get(f"/api/auth/oidc/callback?code=abc&state={state}")
        return response.headers["Location"].split("#")[1]

    def _renew(self, client, fake_redis, claims, userinfo_status):
        """Renew a session whose sign-in verified explicit groups."""
        fragment = self._sign_in(client, fake_redis, id_token_claims(groups=["users", "admins"]))
        code = fragment.removeprefix("oidc_code=")
        token = client.post("/api/auth/oidc/token", json={"code": code}).get_json()["token"]
        self.roles.reset_mock()
        with patch("docsgpt.api.oidc.provider.requests") as http:
            http.get.side_effect = make_fake_get([PUBLIC_JWK], userinfo={}, userinfo_status=userinfo_status)
            http.post.return_value = _signed_token_response(claims, refresh_token="rt-2")
            return client.post("/api/auth/oidc/refresh", headers={"Authorization": f"Bearer {token}"})

    @staticmethod
    def _claims_without_groups(user_id_claim):
        claims = id_token_claims()
        if user_id_claim != "sub":
            del claims[user_id_claim]
        return claims

    @pytest.mark.parametrize("status", [401, 403, 404])
    @pytest.mark.parametrize("allowed, admins, user_id_claim, sign_in, renewal, error", RULES)
    def test_only_an_allowlist_needs_the_rejected_answer(
        self, client, fake_redis, monkeypatch, status, allowed, admins, user_id_claim, sign_in, renewal, error
    ):
        monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", allowed)
        monkeypatch.setattr(settings, "OIDC_ADMIN_GROUPS", admins)
        monkeypatch.setattr(settings, "OIDC_USER_ID_CLAIM", user_id_claim)
        claims = self._claims_without_groups(user_id_claim)

        assert self._sign_in(client, fake_redis, claims, status).startswith(sign_in)
        self.roles.reconcile_oidc_admin.assert_not_called()

        response = self._renew(client, fake_redis, claims, status)
        assert response.status_code == renewal
        assert response.get_json().get("error") == error
        self.roles.reconcile_oidc_admin.assert_not_called()
        # A refused renewal is not a stored decision that was reused, nor a verified group loss.
        if error:
            assert not any(call.args[1] == "oidc_refresh" for call in self.db.events.insert.call_args_list)
            assert not any(key.startswith("oidc:deny:") for key in fake_redis.store)

    def test_userinfo_outage_stays_retryable_with_only_an_admin_mapping(self, client, fake_redis, monkeypatch):
        monkeypatch.setattr(settings, "OIDC_ADMIN_GROUPS", "admins")
        assert self._sign_in(client, fake_redis, id_token_claims(), 503) == "oidc_error=auth_unavailable"
        response = self._renew(client, fake_redis, id_token_claims(), 503)
        assert response.status_code == 503
        assert response.get_json() == {"error": "refresh_unavailable"}


@pytest.mark.unit
class TestTeamPrincipalIsNotALogin:
    """A claim that names a team principal (or a row that is not a person) never signs in."""

    @pytest.fixture(autouse=True)
    def _db(self, db_mocks):
        self.db = db_mocks

    def _callback(self, client, fake_redis, sub):
        state, nonce = _seed_state(client, fake_redis)
        with patch("docsgpt.api.oidc.provider.requests") as mock_requests:
            mock_requests.get.side_effect = make_fake_get([PUBLIC_JWK])
            mock_requests.post.return_value = _signed_token_response(id_token_claims(sub=sub, nonce=nonce))
            return client.get(f"/api/auth/oidc/callback?code=abc&state={state}")

    def test_a_principal_claim_is_denied_and_audited(self, client, fake_redis):
        self.db.users.get.return_value = {"user_id": PRINCIPAL, "kind": "team", "active": True}
        response = self._callback(client, fake_redis, PRINCIPAL)

        assert response.headers["Location"] == f"{FRONTEND_URL}/#oidc_error=not_authorized"
        assert not any(key.startswith("oidc:handoff:") for key in fake_redis.store)
        self.db.users.upsert.assert_not_called()
        self.db.users.set_email.assert_not_called()
        call = self.db.events.insert.call_args
        assert call.args == (PRINCIPAL, "oidc_login_denied")
        assert call.kwargs["metadata"] == {"reason": "account_not_a_person"}

    def test_a_principal_claim_is_denied_during_a_db_outage(self, client, fake_redis):
        with patch("docsgpt.api.oidc.routes.db_session", side_effect=RuntimeError("db down")):
            response = self._callback(client, fake_redis, PRINCIPAL)
        assert response.headers["Location"] == f"{FRONTEND_URL}/#oidc_error=not_authorized"

    def test_a_claim_mapping_to_a_non_person_row_is_denied(self, client, fake_redis):
        self.db.users.get.return_value = {"user_id": "__system__", "kind": "system", "active": True}
        response = self._callback(client, fake_redis, "__system__")

        assert response.headers["Location"] == f"{FRONTEND_URL}/#oidc_error=not_authorized"
        self.db.users.set_email.assert_not_called()
        call = self.db.events.insert.call_args
        assert call.args == ("__system__", "oidc_login_denied")
        assert call.kwargs["metadata"] == {"reason": "account_not_a_person"}

    def _refresh(self, client, session_sub, id_sub):
        token = make_session_token(sub=session_sub)
        id_claims = id_token_claims(sub=id_sub)
        del id_claims["nonce"]
        with patch("docsgpt.api.oidc.provider.requests") as mock_requests, patch(
            "docsgpt.api.oidc.routes.denylist"
        ) as deny:
            deny.is_denied.return_value = False
            mock_requests.get.side_effect = make_fake_get([PUBLIC_JWK])
            mock_requests.post.return_value = Mock(
                status_code=200,
                json=Mock(
                    return_value={
                        "access_token": "at-2",
                        "refresh_token": "rt-new",
                        "id_token": sign_id_token(id_claims),
                    }
                ),
            )
            return client.post("/api/auth/oidc/refresh", headers={"Authorization": f"Bearer {token}"})

    def test_refresh_remapped_to_a_principal_is_refused(self, client, fake_redis):
        fake_redis.store["oidc:refresh:jti-1"] = b"rt-old"
        response = self._refresh(client, "oidc-user-1", PRINCIPAL)

        assert response.status_code == 401
        assert response.get_json() == {"error": "reauth_required"}
        self.db.users.get.assert_called_once_with("oidc-user-1")
        assert not any(call.args[1] == "oidc_refresh" for call in self.db.events.insert.call_args_list)

    def test_refresh_of_a_principal_session_is_refused(self, client, fake_redis):
        fake_redis.store["oidc:refresh:jti-1"] = b"rt-old"
        response = self._refresh(client, PRINCIPAL, PRINCIPAL)

        assert response.status_code == 401
        # The refresh token is not spent on a session that should never have existed.
        assert fake_redis.store["oidc:refresh:jti-1"] == b"rt-old"


class TestSessionAccess:
    """Exercise the real JWT, revocation, PostgreSQL roles and request gates together."""

    @pytest.fixture(autouse=True)
    def _wire(self, pg_conn, fake_redis, monkeypatch):
        from docsgpt.api import account_state
        from docsgpt.api.oidc import routes
        from docsgpt.auth import handle_auth
        from docsgpt.storage.db.repositories.auth_events import AuthEventsRepository
        from docsgpt.storage.db.repositories.user_roles import UserRolesRepository

        @contextmanager
        def session():
            with pg_conn.begin_nested():
                yield pg_conn

        monkeypatch.setattr(routes, "db_session", session)
        monkeypatch.setattr(routes, "db_readonly", session)
        monkeypatch.setattr(account_state, "db_readonly", session)
        monkeypatch.setattr("docsgpt.app.handle_auth", handle_auth)
        monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", "users")
        monkeypatch.setattr(settings, "OIDC_ADMIN_GROUPS", "admins")
        self.redis = fake_redis
        self.roles = UserRolesRepository(pg_conn)
        self.events = AuthEventsRepository(pg_conn)

    @staticmethod
    def _auth(token):
        return {"Authorization": f"Bearer {token}"}

    def _login(
        self, client: FlaskClient, groups: list[str] | None = None, *, sid: str = "first", userinfo_status: int = 200
    ) -> str:
        """Sign in with explicit groups or with the field absent from both identity sources."""
        state, nonce = _seed_state(client, self.redis)
        claims = id_token_claims(nonce=nonce, sid=sid)
        if groups is not None:
            claims["groups"] = groups
        with patch("docsgpt.api.oidc.provider.requests") as http:
            http.get.side_effect = make_fake_get(
                [PUBLIC_JWK], userinfo={"sub": claims["sub"]}, userinfo_status=userinfo_status
            )
            http.post.return_value = _signed_token_response(claims, refresh_token="rt")
            response = client.get(f"/api/auth/oidc/callback?code=abc&state={state}")
        location = response.headers["Location"]
        if "#oidc_error=" in location:
            return location.split("#oidc_error=")[1]
        code = location.split("#oidc_code=")[1]
        return client.post("/api/auth/oidc/token", json={"code": code}).get_json()["token"]

    def _refresh(self, client, token, groups=None, *, via_userinfo=False, userinfo_status=200):
        body = {"access_token": "at", "refresh_token": "rt-2"}
        userinfo = None
        if userinfo_status != 200:
            userinfo = {}
            body["id_token"] = sign_id_token(id_token_claims(sid="second"))
        if groups is not None:
            claims = id_token_claims(sid="second")
            if via_userinfo:
                userinfo = {"sub": claims["sub"], "groups": groups}
            else:
                claims["groups"] = groups
            body["id_token"] = sign_id_token(claims)
        with patch("docsgpt.api.oidc.provider.requests") as http:
            http.get.side_effect = make_fake_get(
                [PUBLIC_JWK], userinfo=userinfo, userinfo_status=userinfo_status
            )
            http.post.return_value = Mock(status_code=200, json=Mock(return_value=body))
            return client.post("/api/auth/oidc/refresh", headers=self._auth(token))

    @pytest.mark.parametrize("held", [True, False])
    def test_rejected_userinfo_neither_grants_nor_removes_admin(self, client, monkeypatch, held):
        """An unknown membership leaves the group grant as the last explicit list set it."""
        monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", None)
        self._login(client, ["admins"] if held else ["users"])
        token = self._login(client, userinfo_status=401)
        renewed = self._refresh(client, token, userinfo_status=401)
        assert renewed.status_code == 200
        roles = client.get("/api/user/me", headers=self._auth(renewed.get_json()["token"])).get_json()["roles"]
        assert roles == (["admin", "user"] if held else ["user"])
        assert not any(row["event"] == "role_revoked" for row in self.events.list_recent("oidc-user-1"))

    @pytest.mark.parametrize("via", ["login", "refresh", "userinfo"])
    @pytest.mark.parametrize("groups", [[], ["other"]])
    def test_confirmed_loss_revokes_both_sessions_and_only_the_group_grant(self, client, via, groups):
        first = self._login(client, ["users", "admins"])
        second = self._login(client, ["users", "admins"])
        self.roles.grant("oidc-user-1", source="manual")
        assert {row["source"] for row in self.roles.list_for("oidc-user-1")} == {"manual", "oidc_group"}
        assert client.get("/api/user/me", headers=self._auth(second)).status_code == 200
        if via == "login":
            assert self._login(client, groups) == "not_authorized"
        else:
            response = self._refresh(client, first, groups, via_userinfo=via == "userinfo")
            assert response.status_code == 401
            assert response.get_json()["error"] == "not_authorized"

        assert {row["source"] for row in self.roles.list_for("oidc-user-1")} == {"manual"}
        events = self.events.list_recent("oidc-user-1")
        assert any(row["event"] == "oidc_login_denied" and row["metadata"]["groups"] == groups for row in events)
        revoked = [row for row in events if row["event"] == "role_revoked"]
        assert len(revoked) == 1
        assert revoked[0]["actor_id"] == "system:oidc" and revoked[0]["metadata"]["source"] == "oidc_group"
        for old_token in (first, second):
            response = client.get("/api/user/me", headers=self._auth(old_token))
            assert response.status_code == 401
            assert response.get_json()["error"] == "token_revoked"
            response = self._refresh(client, old_token)
            assert response.status_code == 401
            assert response.get_json()["error"] == "token_revoked"

        # Signing in again after being added back must not resurrect earlier sessions.
        restored = self._login(client, ["users"])
        assert client.get("/api/user/me", headers=self._auth(restored)).status_code == 200
        assert client.get("/api/user/me", headers=self._auth(first)).status_code == 401

    def test_loss_of_admin_alone_is_immediate_and_a_stale_session_cannot_restore_it(self, client):
        first = self._login(client, ["users", "admins"])
        second = self._login(client, ["users", "admins"])
        assert "admin" in client.get("/api/user/me", headers=self._auth(second)).get_json()["roles"]
        assert self._refresh(client, first, ["users"]).status_code == 200
        assert client.get("/api/user/me", headers=self._auth(second)).get_json()["roles"] == ["user"]
        response = self._refresh(client, second)
        assert response.status_code == 200
        renewed = response.get_json()["token"]
        assert client.get("/api/user/me", headers=self._auth(renewed)).get_json()["roles"] == ["user"]
        assert self.roles.list_for("oidc-user-1") == []

    @pytest.mark.parametrize("sid", ["first", "second"])
    def test_logout_during_grant_blocks_both_the_original_and_replacement_sid(self, client, sid):
        from docsgpt.api.oidc import denylist, provider

        token = self._login(client, ["users"])
        grant = provider.refresh_grant

        def revoke_during_grant(refresh_token):
            assert denylist.deny_sid(sid)
            return grant(refresh_token)

        with patch.object(provider, "refresh_grant", side_effect=revoke_during_grant):
            response = self._refresh(client, token, ["users", "admins"])
        assert response.status_code == 401
        assert response.get_json()["error"] == "token_revoked"
        assert self.roles.list_for("oidc-user-1") == []

    @pytest.mark.parametrize("sid", ["first", "second"])
    def test_sid_logout_during_grant_still_removes_admin_from_other_sessions(
        self, client: FlaskClient, sid: str
    ) -> None:
        """A revoked session cannot renew, but verified admin loss applies to all sessions."""
        from docsgpt.api.oidc import denylist, provider

        token = self._login(client, ["users", "admins"])
        other = self._login(client, ["users", "admins"], sid="other")
        grant = provider.refresh_grant

        def revoke_during_grant(refresh_token: str) -> dict:
            assert denylist.deny_sid(sid)
            return grant(refresh_token)

        with patch.object(provider, "refresh_grant", side_effect=revoke_during_grant):
            response = self._refresh(client, token, ["users"])
        assert response.status_code == 401
        assert response.get_json() == {"error": "token_revoked"}
        assert client.get("/api/user/me", headers=self._auth(other)).get_json()["roles"] == ["user"]
        assert self.roles.list_for("oidc-user-1") == []

    @pytest.mark.parametrize("lookup", ["after_grant", "before_commit"])
    def test_silent_retry_reconciles_confirmed_admin_loss_after_lookup_outage(
        self, client: FlaskClient, lookup: str
    ) -> None:
        """A retry with no ID token cannot forget a verified removal from a previous grant."""
        from docsgpt.api.oidc import denylist

        token = self._login(client, ["users", "admins"])
        decoded = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
        key = f"oidc:refresh:{decoded['jti']}"
        checks = [False] if lookup == "after_grant" else [False, False]
        with patch.object(denylist, "is_denied", side_effect=[*checks, denylist.DenylistUnavailable()]):
            response = self._refresh(client, token, ["users"])
        assert response.status_code == 503
        assert self.redis.store[key] == b"rt-2"
        assert self.redis.expiries[key] == decoded["exp"]
        assert self.roles.list_for("oidc-user-1")[0]["source"] == "oidc_group"
        assert not any(row["event"] == "role_revoked" for row in self.events.list_recent("oidc-user-1"))

        retry = self._refresh(client, token)
        assert retry.status_code == 200
        renewed = retry.get_json()["token"]
        assert client.get("/api/user/me", headers=self._auth(renewed)).get_json()["roles"] == ["user"]
        assert self.roles.list_for("oidc-user-1") == []
        assert sum(row["event"] == "role_revoked" for row in self.events.list_recent("oidc-user-1")) == 1

    @pytest.mark.parametrize("via", ["login", "refresh"])
    @pytest.mark.parametrize("manual", [False, True])
    def test_absent_groups_at_sign_in_retry_a_failed_admin_removal(
        self, client: FlaskClient, monkeypatch: pytest.MonkeyPatch, via: str, manual: bool
    ) -> None:
        """An admin-only mapping cannot restore the old grant by starting a new login."""
        from docsgpt.storage.db.repositories.user_roles import UserRolesRepository

        monkeypatch.setattr(settings, "OIDC_ALLOWED_GROUPS", None)
        old = self._login(client, ["admins"])
        if manual:
            self.roles.grant("oidc-user-1", source="manual")
        with patch.object(UserRolesRepository, "reconcile_oidc_admin", side_effect=RuntimeError("db down")):
            if via == "login":
                assert self._login(client, []) == "auth_unavailable"
            else:
                assert self._refresh(client, old, []).status_code == 503
            assert self._login(client) == "auth_unavailable"
        assert client.get("/api/user/me", headers=self._auth(old)).status_code == 401
        restored = self._login(client)
        roles = client.get("/api/user/me", headers=self._auth(restored)).get_json()["roles"]
        assert roles == (["admin", "user"] if manual else ["user"])
        assert [row["source"] for row in self.roles.list_for("oidc-user-1")] == (["manual"] if manual else [])
        assert sum(row["event"] == "role_revoked" for row in self.events.list_recent("oidc-user-1")) == 1
        assert client.get("/api/user/me", headers=self._auth(old)).status_code == 401

    @pytest.mark.parametrize("via", ["login", "refresh"])
    def test_new_explicit_admin_evidence_supersedes_a_pending_removal(self, client: FlaskClient, via: str) -> None:
        """A later authorized confirmation wins even when the grant row already exists."""
        from docsgpt.api.oidc import denylist

        admin = ["users", "admins"]
        token = self._login(client, admin)
        with patch.object(denylist, "is_denied", side_effect=[False, False, denylist.DenylistUnavailable()]):
            assert self._refresh(client, token, ["users"]).status_code == 503
        if via == "login":
            restored = self._login(client, admin, sid="other")
            assert client.get("/api/user/me", headers=self._auth(restored)).status_code == 200
        else:
            renewed = self._refresh(client, token, admin)
            assert renewed.status_code == 200
            token = renewed.get_json()["token"]
        assert self._refresh(client, token).status_code == 200
        assert [row["source"] for row in self.roles.list_for("oidc-user-1")] == ["oidc_group"]
        assert not any(row["event"] == "role_revoked" for row in self.events.list_recent("oidc-user-1"))

    def test_revoked_refresh_cannot_cancel_another_sessions_pending_removal(self, client: FlaskClient) -> None:
        """A refused grant is never authority to disregard confirmed admin loss."""
        from docsgpt.api.oidc import denylist

        token = self._login(client, ["users", "admins"])
        other = self._login(client, ["users", "admins"], sid="other")
        with patch.object(denylist, "is_denied", side_effect=[False, denylist.DenylistUnavailable()]):
            assert self._refresh(client, token, ["users"]).status_code == 503
        with patch.object(denylist, "is_denied", side_effect=[False, False, True]):
            refused = self._refresh(client, other, ["users", "admins"])
        assert refused.status_code == 401
        assert refused.get_json()["error"] == "token_revoked"
        assert self._refresh(client, token).status_code == 200
        assert self.roles.list_for("oidc-user-1") == []

    @pytest.mark.parametrize("logout", [True, False])
    def test_waiting_removal_cannot_undo_a_newer_explicit_sign_in(
        self, app: Flask, client: FlaskClient, logout: bool
    ) -> None:
        """A queued silent retry must recheck pending state after acquiring the account lock."""
        from docsgpt.api.oidc import denylist
        from docsgpt.storage.db.repositories.user_roles import UserRolesRepository

        admin = ["users", "admins"]
        token = self._login(client, admin)
        with patch.object(denylist, "is_denied", side_effect=[False, denylist.DenylistUnavailable()]):
            assert self._refresh(client, token, ["users"]).status_code == 503
        lock = UserRolesRepository.lock_oidc_admin

        def sign_in_before_lock(repo: UserRolesRepository, user_id: str) -> None:
            with patch.object(UserRolesRepository, "lock_oidc_admin", lock):
                restored = self._login(app.test_client(), admin, sid="other")
                assert client.get("/api/user/me", headers=self._auth(restored)).status_code == 200
                if logout:
                    assert denylist.deny_sid("first")
            lock(repo, user_id)

        with patch.object(UserRolesRepository, "lock_oidc_admin", sign_in_before_lock):
            response = self._refresh(client, token)
        if logout:
            assert response.status_code == 401
            assert response.get_json()["error"] == "token_revoked"
        else:
            assert response.status_code == 200
        assert [row["source"] for row in self.roles.list_for("oidc-user-1")] == ["oidc_group"]
        assert not any(row["event"] == "role_revoked" for row in self.events.list_recent("oidc-user-1"))

    @pytest.mark.parametrize("interrupted", [False, True])
    def test_earlier_confirmation_cannot_overwrite_a_later_admin_removal(
        self, app: Flask, client: FlaskClient, interrupted: bool
    ) -> None:
        """Observe a newer removal while an older confirmation is still checking access."""
        from docsgpt.api.oidc import denylist, routes

        admin = ["users", "admins"]
        token = self._login(client, admin)
        other = self._login(client, admin, sid="other")
        check = routes._refresh_refusal

        def overlap(session: dict, additional_sid: str | None = None, **kwargs: object) -> str | None:
            if additional_sid and not kwargs:
                with patch.object(routes, "_refresh_refusal", check):
                    if interrupted:
                        with patch.object(denylist, "is_denied", side_effect=[False, denylist.DenylistUnavailable()]):
                            assert self._refresh(app.test_client(), other, ["users"]).status_code == 503
                    else:
                        assert self._refresh(app.test_client(), other, ["users"]).status_code == 200
            return check(session, additional_sid, **kwargs)

        with patch.object(routes, "_refresh_refusal", side_effect=overlap):
            response = self._refresh(client, token, admin)
        assert response.status_code == 503
        assert self._refresh(client, token).status_code == 200
        assert self.roles.list_for("oidc-user-1") == []

    @pytest.mark.parametrize("failure", ["record", "read", "clear"])
    def test_demotion_storage_outage_never_loses_a_verified_removal(
        self, client: FlaskClient, failure: str
    ) -> None:
        """Retry temporary storage failures without ever issuing a stale admin session."""
        token = self._login(client, ["users", "admins"])
        key = next(k for k in self.redis.store if k.startswith("oidc:refresh:"))
        write = self.redis.set

        def fail_record(name: str, value: str | bytes, **kwargs: object) -> bool | None:
            if name.startswith("oidc:pending_demotion:"):
                raise ConnectionError
            return write(name, value, **kwargs)

        operation = {"record": "set", "read": "get", "clear": "delete"}[failure]
        with patch.object(self.redis, operation, side_effect=fail_record if failure == "record" else RedisError):
            response = self._refresh(client, token, ["users"])
        assert response.status_code == 503
        assert self.redis.store[key] == b"rt-2"
        retry = self._refresh(client, token)
        assert retry.status_code == 200
        assert self.roles.list_for("oidc-user-1") == []
        assert sum(row["event"] == "role_revoked" for row in self.events.list_recent("oidc-user-1")) == 1

    def test_revocation_lookup_outage_cannot_extend_a_session(self, client):
        token = self._login(client, ["users"])
        before = self.redis.store.copy()
        with patch.object(self.redis, "mget", side_effect=ConnectionError):
            response = self._refresh(client, token)
        assert response.status_code == 503
        assert self.redis.store == before
        assert self._refresh(client, token).status_code == 200

    @pytest.mark.parametrize("promoting", [True, False])
    def test_logout_during_role_write_cannot_be_escaped_with_a_new_sid(self, client, promoting):
        from docsgpt.api.oidc import denylist
        from docsgpt.storage.db.repositories.user_roles import UserRolesRepository

        member, admin = ["users"], ["users", "admins"]
        token = self._login(client, member if promoting else admin)
        reconcile = UserRolesRepository.reconcile_oidc_admin

        def revoke_during_write(repo, user_id, is_admin):
            result = reconcile(repo, user_id, is_admin)
            assert denylist.deny_sid("first")
            return result

        with patch.object(UserRolesRepository, "reconcile_oidc_admin", revoke_during_write):
            response = self._refresh(client, token, admin if promoting else member)
        assert response.status_code == 401
        assert response.get_json()["error"] == "token_revoked"
        assert not any(key.startswith("oidc:refresh:") for key in self.redis.store)
        # A revoked session cannot promote the account. A confirmed removal
        # still applies to all of its other sessions.
        assert self.roles.list_for("oidc-user-1") == []
        events = self.events.list_recent("oidc-user-1")
        assert not any(row["event"] == "oidc_refresh" for row in events)
        assert sum(row["event"] == "role_granted" for row in events) == (0 if promoting else 1)

    @pytest.mark.parametrize("promoting", [True, False])
    def test_lookup_outage_during_role_write_rolls_back_and_retains_rotation(self, client, monkeypatch, promoting):
        from docsgpt.storage.db.repositories.user_roles import UserRolesRepository

        member, admin = ["users"], ["users", "admins"]
        token = self._login(client, member if promoting else admin)
        original = self.roles.list_for("oidc-user-1")
        key = next(key for key in self.redis.store if key.startswith("oidc:refresh:"))
        reconcile = UserRolesRepository.reconcile_oidc_admin

        def outage_during_write(repo, user_id, is_admin):
            result = reconcile(repo, user_id, is_admin)
            monkeypatch.setattr(self.redis, "mget", Mock(side_effect=ConnectionError))
            return result

        with patch.object(UserRolesRepository, "reconcile_oidc_admin", outage_during_write):
            response = self._refresh(client, token, admin if promoting else member)
        assert response.status_code == 503
        expected = {key: b"rt-2"}
        if not promoting:
            pending = "oidc:pending_demotion:oidc-user-1"
            expected[pending] = b"1"
            assert self.redis.expiries[pending] is None
        assert self.redis.store == expected
        assert self.roles.list_for("oidc-user-1") == original
        assert not any(row["event"] == "oidc_refresh" for row in self.events.list_recent("oidc-user-1"))

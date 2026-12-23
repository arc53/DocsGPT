"""OIDC provider client: discovery, JWKS, token grants, ID/logout-token validation."""

from __future__ import annotations

import logging
import re
import threading
import time

import jwt
import requests

from docsgpt.core.settings import settings

logger = logging.getLogger(__name__)

DISCOVERY_TTL_SECONDS = 3600
FORCE_REFETCH_COOLDOWN_SECONDS = 10
LEEWAY_SECONDS = 60
HTTP_TIMEOUT_SECONDS = 10
BACKCHANNEL_LOGOUT_EVENT = "http://schemas.openid.net/event/backchannel-logout"
# Asymmetric algorithms only: a symmetric alg here would let an attacker
# forge ID tokens signed with the (public) JWKS material.
ALLOWED_ID_TOKEN_ALGS = [
    "RS256", "RS384", "RS512",
    "ES256", "ES384", "ES512",
    "PS256", "PS384", "PS512",
]

# A token that reached these failed on its claims, not its signature: refetching
# the JWKS cannot help.
_CLAIM_ERRORS = (
    jwt.ExpiredSignatureError,
    jwt.ImmatureSignatureError,
    jwt.InvalidAudienceError,
    jwt.InvalidIssuerError,
    jwt.InvalidIssuedAtError,
    jwt.exceptions.InvalidSubjectError,
    jwt.exceptions.InvalidJTIError,
    jwt.MissingRequiredClaimError,
)

_lock = threading.Lock()
_EMPTY_CACHE = {
    "discovery": None,
    "discovery_at": 0.0,
    "jwks": None,
    "jwks_at": 0.0,
    "jwks_force_at": None,
    "jwks_force_pending": False,
}
_cache: dict = _EMPTY_CACHE.copy()


class OIDCError(Exception):
    """Raised when an OIDC flow step fails."""


class OIDCTransientError(OIDCError):
    """The IdP was unreachable, overloaded or returned an unreadable response.

    Subclasses OIDCError so existing ``except OIDCError`` handlers still catch
    it; callers that can retry (e.g. session refresh) catch this first.
    """


def reset_cache() -> None:
    """Clear the cached discovery document and JWKS (used by tests)."""
    with _lock:
        _cache.update(_EMPTY_CACHE)


def _response_json(response: requests.Response, endpoint: str) -> dict:
    """Read a provider response, distinguishing lookup failures from rejected credentials.

    Args:
        response: The response from the identity provider.
        endpoint: A diagnostic name for the endpoint.

    Returns:
        The JSON object, never an error page or a partial response.

    Raises:
        OIDCTransientError: The provider timed out, throttled the client or failed to return JSON.
        OIDCError: The request was rejected.
    """
    status = response.status_code
    try:
        body = response.json()
    except ValueError:
        body = None
    # Some providers report an OAuth error in a 400 or even a 200 response.
    # A rejected grant must never be used as an access-token-only success.
    error = body.get("error") if isinstance(body, dict) else None
    if status in (408, 429) or status >= 500 or error in ("server_error", "temporarily_unavailable"):
        raise OIDCTransientError(f"{endpoint} temporarily unavailable ({status})")
    if status != 200 or error is not None:
        # Preserve Entra's troubleshooting code without logging responses
        # that may echo credentials, identifiers or provider diagnostics.
        description = body.get("error_description") if isinstance(body, dict) else None
        code = re.search(r"\bAADSTS\d{5,10}\b", description) if isinstance(description, str) else None
        if code:
            logger.error("%s rejected the request (%s): %s", endpoint, status, code.group())
        raise OIDCError(f"{endpoint} rejected the request ({status})")
    if not isinstance(body, dict):
        raise OIDCTransientError(f"{endpoint} returned no JSON object")
    return body


def _fetch_json(url: str) -> dict:
    """Fetch discovery or signing keys, preserving retryable lookup errors."""
    try:
        response = requests.get(url, timeout=HTTP_TIMEOUT_SECONDS)
    except requests.RequestException as exc:
        raise OIDCTransientError(f"OIDC request to {url} failed") from exc
    return _response_json(response, "OIDC metadata endpoint")


def get_discovery() -> dict:
    """Return the IdP discovery document, fetching/caching it per process."""
    with _lock:
        if _cache["discovery"] is not None and time.time() - _cache["discovery_at"] < DISCOVERY_TTL_SECONDS:
            return _cache["discovery"]
    url = settings.OIDC_ISSUER.rstrip("/") + "/.well-known/openid-configuration"
    document = _fetch_json(url)
    if not all(document.get(key) for key in ("issuer", "jwks_uri", "token_endpoint")):
        raise OIDCTransientError("Incomplete OIDC discovery document")
    with _lock:
        _cache["discovery"] = document
        _cache["discovery_at"] = time.time()
    return document


def get_jwks(force: bool = False) -> dict:
    """Return the cached signing keys or request a rate-limited refetch on key rotation.

    Raises:
        OIDCTransientError: A forced lookup is in progress or failed during cooldown.
            The cached keys can still verify known signatures but cannot rule out rotation.
    """
    with _lock:
        now = time.time()
        if _cache["jwks"] is not None and now - _cache["jwks_at"] < DISCOVERY_TTL_SECONDS:
            if not force:
                return _cache["jwks"]
            # Rate-limit forced refetches: unauthenticated callers (back-channel
            # logout) must not be able to hammer the IdP through us.
            last_attempt = _cache["jwks_force_at"]
            if last_attempt is not None and now - last_attempt < FORCE_REFETCH_COOLDOWN_SECONDS:
                if _cache["jwks_force_pending"]:
                    raise OIDCTransientError("Provider JWKS refetch unavailable")
                return _cache["jwks"]
            _cache["jwks_force_at"] = now
            _cache["jwks_force_pending"] = True
    jwks = _fetch_json(get_discovery()["jwks_uri"])
    keys = jwks.get("keys")
    if not isinstance(keys, list) or not keys or not all(isinstance(key, dict) for key in keys):
        raise OIDCTransientError("Invalid provider JWKS")
    with _lock:
        _cache["jwks"] = jwks
        _cache["jwks_at"] = time.time()
        _cache["jwks_force_pending"] = False
    return jwks


def _find_key(kid: str | None) -> dict | None:
    keys = get_jwks().get("keys", [])
    if kid is None:
        return keys[0] if len(keys) == 1 else None
    return next((key for key in keys if key.get("kid") == kid), None)


def _resolve_signing_key(token: str) -> dict:
    """Return the JWKS key matching the token header, refetching once on unknown kid."""
    try:
        header = jwt.get_unverified_header(token)
    except Exception as exc:
        raise OIDCError(f"Malformed token: {exc}") from exc
    if header.get("alg") not in ALLOWED_ID_TOKEN_ALGS:
        raise OIDCError(f"Disallowed token alg: {header.get('alg')}")

    key = _find_key(header.get("kid"))
    if key is None:
        get_jwks(force=True)
        key = _find_key(header.get("kid"))
    if key is None:
        raise OIDCError("No matching key in IdP JWKS")
    return key


def _decode_verified(token: str, require: list[str]) -> dict:
    """Decode ``token`` against the JWKS, retrying once if the IdP re-keyed.

    A signature failure can mean the IdP replaced its signing key while
    reusing the same kid — the kid-miss refetch never triggers then, so
    retry once against a freshly fetched JWKS (rate-limited in get_jwks).

    Args:
        token: The compact JWT from the IdP.
        require: Claims the token must carry.

    Returns:
        The verified claims.

    Raises:
        OIDCError: The token is malformed, unsigned by the IdP, or fails a claim check.
    """

    def decode(jwk: dict) -> dict:
        # The JWK becomes a cryptography public key, which the HMAC algorithms
        # refuse; the header alg was already checked against the asymmetric list.
        return jwt.decode(
            token,
            jwt.PyJWK(jwk).key,
            algorithms=ALLOWED_ID_TOKEN_ALGS,
            audience=settings.OIDC_CLIENT_ID,
            # Compare against the discovery document's own issuer value —
            # some IdPs (Authentik) use a trailing slash the operator may
            # not have typed into OIDC_ISSUER.
            issuer=get_discovery()["issuer"],
            leeway=LEEWAY_SECONDS,
            options={"require": require},
        )

    key = _resolve_signing_key(token)
    try:
        return decode(key)
    except OIDCTransientError:
        raise
    except _CLAIM_ERRORS as exc:
        raise OIDCError(f"token validation failed: {exc}") from exc
    except Exception:
        get_jwks(force=True)
        key = _find_key(jwt.get_unverified_header(token).get("kid"))
        if key is None:
            raise OIDCError("No matching key in IdP JWKS")
        try:
            return decode(key)
        except OIDCTransientError:
            raise
        except Exception as exc:
            raise OIDCError(f"token validation failed: {exc}") from exc


def validate_id_token(id_token: str, nonce: str | None = None) -> dict:
    """Verify the ID token's signature, iss, aud, exp, and (when given) nonce; return claims."""
    claims = _decode_verified(id_token, require=["iss", "aud", "exp", "sub"])
    for name in ("sub", "sid"):
        if name in claims and (not isinstance(claims[name], str) or not claims[name].strip()):
            raise OIDCError(f"Invalid ID token {name}")
    # Refresh-issued id_tokens carry no nonce; callers pass None to skip the check.
    if nonce is not None and claims.get("nonce") != nonce:
        raise OIDCError("nonce mismatch")
    return claims


def validate_logout_token(logout_token: str) -> dict:
    """Verify a back-channel logout token per OIDC Back-Channel Logout 1.0; return claims."""
    # jti is REQUIRED by OIDC Back-Channel Logout 1.0 and underpins replay
    # protection — reject tokens that omit it. exp is not a required
    # logout-token claim, so it stays optional (checked only when present; the
    # caller bounds replay via iat freshness instead).
    claims = _decode_verified(logout_token, require=["iss", "aud", "iat", "jti"])
    events = claims.get("events")
    if not isinstance(events, dict) or BACKCHANNEL_LOGOUT_EVENT not in events:
        raise OIDCError("logout_token missing the backchannel-logout event")
    if "nonce" in claims:
        raise OIDCError("logout_token must not contain a nonce")
    if not claims.get("sub") and not claims.get("sid"):
        raise OIDCError("logout_token must contain sub or sid")
    return claims


def _token_request(data: dict) -> dict:
    """POST to the token endpoint using the discovery-advertised client auth method."""
    discovery = get_discovery()
    data = {**data, "client_id": settings.OIDC_CLIENT_ID}
    post_kwargs: dict = {"data": data, "timeout": HTTP_TIMEOUT_SECONDS}
    if settings.OIDC_CLIENT_SECRET:
        # Absent metadata means the RFC 8414 default, client_secret_basic.
        methods = discovery.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
        if "client_secret_post" in methods:
            data["client_secret"] = settings.OIDC_CLIENT_SECRET
        else:
            post_kwargs["auth"] = (settings.OIDC_CLIENT_ID, settings.OIDC_CLIENT_SECRET)
    try:
        response = requests.post(discovery["token_endpoint"], **post_kwargs)
    except requests.RequestException as exc:
        # Network failure — retryable.
        raise OIDCTransientError(f"Token request failed: {exc}") from exc
    return _response_json(response, "Token endpoint")


def exchange_code(code: str, code_verifier: str, redirect_uri: str) -> dict:
    """Exchange the authorization code at the IdP token endpoint."""
    return _token_request(
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
        }
    )


def refresh_grant(refresh_token: str) -> dict:
    """Redeem a refresh token at the IdP token endpoint."""
    return _token_request({"grant_type": "refresh_token", "refresh_token": refresh_token})


def fetch_userinfo(access_token: str) -> dict | None:
    """Fetch additional claims with a Bearer token.

    Returns:
        The UserInfo response, or None if the provider advertises no endpoint.

    Raises:
        OIDCError: The lookup failed. An outage is not evidence about membership.
    """
    endpoint = get_discovery().get("userinfo_endpoint")
    if not endpoint:
        return None
    try:
        response = requests.get(
            endpoint,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=HTTP_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        raise OIDCTransientError("UserInfo request failed") from exc
    return _response_json(response, "UserInfo endpoint")

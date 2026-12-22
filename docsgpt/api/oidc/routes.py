"""Login, callback, session-token, logout, and refresh endpoints for AUTH_TYPE=oidc.

Flow: the backend redirects the browser to the IdP (Authorization Code +
PKCE), validates the ID token at the callback, mints a local HS256 session
JWT, and hands it to the SPA via a short-lived single-use code in the URL
fragment. Browser redirects only ever target the configured
``OIDC_FRONTEND_URL`` or IdP endpoints taken from discovery.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
import uuid
from urllib.parse import quote, urlencode

import jwt
from flask import Blueprint, Response, jsonify, make_response, redirect, request
from redis import Redis

from docsgpt.api.oidc import denylist, provider
from docsgpt.auth import handle_auth
from docsgpt.cache import get_redis_instance
from docsgpt.core.settings import settings
from docsgpt.storage.db.repositories.auth_events import (
    SYSTEM_ACTOR_OIDC,
    AuthEventsRepository,
)
from docsgpt.storage.db.repositories.user_roles import UserRolesRepository
from docsgpt.storage.db.repositories.users import UsersRepository
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.workspaces.principal import is_principal_id

logger = logging.getLogger(__name__)

STATE_TTL_SECONDS = 600
HANDOFF_TTL_SECONDS = 60
LOGOUT_JTI_TTL_SECONDS = 600
MAX_PICTURE_CLAIM_CHARS = 2048
# Browser-bound CSRF guard for the login flow: the callback requires this
# cookie to echo the ``state`` it received. Scoped to the oidc paths so it is
# only ever sent on the callback.
STATE_COOKIE_NAME = "oidc_state"
STATE_COOKIE_PATH = "/api/auth/oidc/"


class _IdentityChanged(provider.OIDCError):
    """The provider subject or the mapped DocsGPT account changed during authentication."""


def _state_key(state: str) -> str:
    return f"oidc:state:{state}"


def _handoff_key(code: str) -> str:
    return f"oidc:handoff:{code}"


def _refresh_key(jti: str) -> str:
    return f"oidc:refresh:{jti}"


def _logout_jti_key(jti: str) -> str:
    return f"oidc:bcl:jti:{jti}"


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _redirect_uri() -> str:
    return settings.OIDC_REDIRECT_URI or request.host_url.rstrip("/") + "/api/auth/oidc/callback"


def _frontend_url() -> str:
    return (settings.OIDC_FRONTEND_URL or "").rstrip("/") or "/"


def _state_cookie_secure() -> bool:
    """Mark the state cookie ``Secure`` when the app is served over HTTPS."""
    return (settings.OIDC_FRONTEND_URL or "").lower().startswith("https")


def _frontend_redirect(fragment: str):
    base = (settings.OIDC_FRONTEND_URL or "").rstrip("/")
    return redirect(f"{base}/#{fragment}", code=302)


def _no_store(payload, status: int = 200) -> Response:
    """Build a response marked non-cacheable (back-channel logout requirement)."""
    response = make_response(payload, status)
    response.headers["Cache-Control"] = "no-store"
    return response


def _allowed_groups() -> list[str]:
    """Parse the comma-separated group allowlist; empty/unset means everyone."""
    raw = settings.OIDC_ALLOWED_GROUPS or ""
    return [group.strip() for group in raw.split(",") if group.strip()]


def _admin_groups() -> list[str]:
    """Parse the comma-separated admin-group list; empty/unset disables OIDC admin mapping."""
    raw = settings.OIDC_ADMIN_GROUPS or ""
    return [group.strip() for group in raw.split(",") if group.strip()]


def _reconcile_oidc_admin(user_id: str, groups: list[str] | None) -> None:
    """Sync the OIDC-group-derived admin grant for ``user_id``; best-effort, never raises.

    Empty/unset ``OIDC_ADMIN_GROUPS`` disables the mapping entirely (no-op), so a
    blank env var never mass-revokes. ``groups`` is ``None`` when the IdP asserted
    no groups claim at all (absent from both id_token and userinfo); admin-ness is
    then unknowable, so we skip rather than revoke — otherwise a silent refresh
    whose token omits groups would demote a still-eligible admin. Only the
    ``oidc_group`` grant source is touched — manual grants are left intact. A
    change is audited.
    """
    admin_groups = _admin_groups()
    if not admin_groups:
        return
    if groups is None:
        return
    is_admin = bool(set(groups) & set(admin_groups))
    try:
        with db_session() as conn:
            change = UserRolesRepository(conn).reconcile_oidc_admin(user_id, is_admin)
            if change:
                AuthEventsRepository(conn).insert(
                    user_id,
                    "role_granted" if change == "granted" else "role_revoked",
                    ip=request.remote_addr,
                    user_agent=request.headers.get("User-Agent"),
                    metadata={"role": "admin", "source": "oidc_group"},
                    # The provider's group membership drove this, not the user.
                    actor_id=SYSTEM_ACTOR_OIDC,
                    target_id=user_id,
                )
    except Exception:
        logger.error("OIDC admin reconcile failed for %s", user_id, exc_info=True)


def _claim_groups(claims: dict) -> list[str]:
    """Read the groups claim as a list of strings; missing means no groups."""
    value = claims.get(settings.OIDC_GROUPS_CLAIM)
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(member) for member in value]
    return [str(value)]


def _groups_overage(claims: dict) -> bool:
    """Whether the IdP left the groups claim out and pointed elsewhere for it (an Entra groups overage).

    Entra drops the ``groups`` claim from an ID token for a user in more than 200 groups and names a
    Microsoft Graph source in ``_claim_names`` / ``_claim_sources`` instead (OIDC Core 5.6.2,
    distributed claims). DocsGPT doesn't follow that source, so the user's groups read as empty.

    Args:
        claims: The merged id_token and userinfo claims.

    Returns:
        True when the groups claim is absent and ``_claim_names`` names it.
    """
    if settings.OIDC_GROUPS_CLAIM in claims:
        return False
    claim_names = claims.get("_claim_names")
    return isinstance(claim_names, dict) and settings.OIDC_GROUPS_CLAIM in claim_names


def _deny_for_groups(user_id: str, groups: list[str], effective: dict, via: str | None = None) -> None:
    """Log and audit a group-allowlist denial, naming a groups overage when that is the cause.

    Args:
        user_id: The id the denial is recorded against.
        groups: The groups the claim held (empty in an overage).
        effective: The merged claims the denial was decided on.
        via: ``"refresh"`` for a denied silent renewal, None for a login.

    The Graph endpoint in ``_claim_sources`` is never logged or audited.
    """
    stage = "refresh" if via == "refresh" else "login"
    metadata: dict = {"reason": "not_authorized"}
    if via:
        metadata["via"] = via
    metadata["groups"] = groups
    if _groups_overage(effective):
        logger.info(
            "OIDC %s denied for %s: groups overage, the IdP sent no groups claim (more than 200 groups on Entra), "
            "so it can't match the allowlist",
            stage,
            user_id,
        )
        metadata["groups_overage"] = True
    else:
        logger.info("OIDC %s denied for %s: groups %s not in allowlist", stage, user_id, groups)
    _record_login_denied(user_id, metadata)


def _effective_claims(tokens: dict, claims: dict) -> dict:
    """Merge userinfo into the id_token claims when required claims are missing."""
    effective = dict(claims)
    need_user_id = not effective.get(settings.OIDC_USER_ID_CLAIM)
    # Fetch userinfo to backfill groups when EITHER a login allowlist or an admin
    # mapping is configured — many IdPs (Okta/Auth0/Azure AD) only expose groups
    # via userinfo, and without this the admin reconcile would see no groups.
    need_groups = (
        bool(_allowed_groups()) or bool(_admin_groups())
    ) and settings.OIDC_GROUPS_CLAIM not in effective
    if not (need_user_id or need_groups) or not tokens.get("access_token"):
        return effective
    userinfo = provider.fetch_userinfo(tokens["access_token"])
    if userinfo is None:
        return effective
    if userinfo.get("sub") != claims.get("sub"):
        raise _IdentityChanged("UserInfo sub does not match ID token sub")
    for key, value in userinfo.items():
        effective.setdefault(key, value)
    return effective


def _refresh_claims(tokens: dict, session: dict) -> dict | None:
    """Validate a refreshed ID token and bind its claims to the original login.

    Args:
        tokens: The refresh grant response.
        session: The verified DocsGPT session. Its local sub may be an email or object ID.

    Returns:
        Claims for the same person, or None when the grant omits an ID token.

    Raises:
        _IdentityChanged: The provider subject or mapped account cannot be verified.
        provider.OIDCError: The grant or a provider lookup failed.
    """
    if "id_token" not in tokens:
        if not isinstance(tokens.get("access_token"), str) or not tokens["access_token"]:
            raise provider.OIDCError("Refresh grant returned no token")
        return None
    claims = provider.validate_id_token(tokens["id_token"], nonce=None)
    if not session.get("oidc_sub") or claims["sub"] != session["oidc_sub"]:
        raise _IdentityChanged("Refreshed subject does not match the original ID token")
    effective = _effective_claims(tokens, claims)
    user_id = effective.get(settings.OIDC_USER_ID_CLAIM)
    if not user_id or str(user_id) != session["sub"]:
        raise _IdentityChanged("Refreshed identity does not match the original DocsGPT account")
    return effective


def _mint_session_token(identity: dict) -> tuple[str, str]:
    """Mint the local HS256 session JWT for ``identity``; returns (token, jti)."""
    now = int(time.time())
    jti = str(uuid.uuid4())
    payload = {
        "sub": str(identity["sub"]),
        "jti": jti,
        "iat": now,
        "exp": now + settings.OIDC_SESSION_LIFETIME_SECONDS,
    }
    if identity.get("oidc_sub"):
        payload["oidc_sub"] = str(identity["oidc_sub"])
    if identity.get("oidc_sid"):
        payload["oidc_sid"] = str(identity["oidc_sid"])
    for claim in ("email", "name"):
        if identity.get(claim):
            payload[claim] = identity[claim]
    picture = identity.get("picture")
    if picture and isinstance(picture, str) and len(picture) < MAX_PICTURE_CLAIM_CHARS:
        payload["picture"] = picture
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm="HS256"), jti


def _record_login_denied(user_id: str, metadata: dict) -> None:
    """Best-effort audit of a denied login; never raises."""
    try:
        with db_session() as conn:
            AuthEventsRepository(conn).insert(
                user_id,
                "oidc_login_denied",
                ip=request.remote_addr,
                user_agent=request.headers.get("User-Agent"),
                metadata=metadata,
            )
    except Exception:
        logger.warning("Failed to record oidc_login_denied for %s", user_id, exc_info=True)


def _not_a_person(row: dict | None) -> bool:
    """Whether a ``users`` row exists and is not a person (a team principal, ``__system__``)."""
    return row is not None and row.get("kind", "user") != "user"


def _gate_and_audit_login(user_id: str, effective: dict, groups: list[str]) -> str | None:
    """Reject disabled users and rows that are not a person, provision new users, audit the login.

    Args:
        user_id: The id the user-id claim maps to.
        effective: The merged id_token and userinfo claims.
        groups: The groups claim, for the audit row.

    Returns:
        str | None: The ``oidc_error`` code that refuses the login
        (``account_disabled`` or ``not_authorized``), or None to let it
        through. A DB outage logs an error and lets the login proceed; the
        callback refuses a principal id by syntax before this runs.
    """
    refusal = None
    try:
        with db_session() as conn:
            users = UsersRepository(conn)
            row = users.get(user_id)
            if _not_a_person(row):
                refusal = "not_authorized"
                reason = "account_not_a_person"
            elif row is not None and row.get("active") is False:
                refusal = "account_disabled"
                reason = "account_disabled"
            if refusal is not None:
                AuthEventsRepository(conn).insert(
                    user_id,
                    "oidc_login_denied",
                    ip=request.remote_addr,
                    user_agent=request.headers.get("User-Agent"),
                    metadata={"reason": reason},
                )
            else:
                if row is None:
                    # New user: provision with the email claim so a team admin
                    # can later add them by email.
                    users.upsert(user_id, email=effective.get("email"))
                else:
                    # Existing user: targeted email backfill only (don't re-run
                    # the full upsert — preserves the no-upsert-on-login path).
                    users.set_email(user_id, effective.get("email"))
                AuthEventsRepository(conn).insert(
                    user_id,
                    "oidc_login",
                    ip=request.remote_addr,
                    user_agent=request.headers.get("User-Agent"),
                    metadata={"email": effective.get("email"), "groups": groups or None},
                )
    except Exception:
        logger.error(
            "OIDC provisioning/audit failed for %s%s",
            user_id,
            "" if refusal else "; continuing login",
            exc_info=True,
        )
    return refusal


def oidc_login():
    """Start the Authorization Code + PKCE flow with a 302 to the IdP."""
    redis = get_redis_instance()
    if redis is None:
        return make_response(jsonify({"error": "redis_unavailable"}), 503)
    try:
        authorization_endpoint = provider.get_discovery()["authorization_endpoint"]
    except (provider.OIDCError, KeyError):
        logger.error("OIDC discovery failed during login", exc_info=True)
        return make_response(jsonify({"error": "idp_unavailable"}), 503)

    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(64)
    redis.set(
        _state_key(state),
        json.dumps({"code_verifier": code_verifier, "nonce": nonce}),
        ex=STATE_TTL_SECONDS,
        nx=True,
    )
    params = {
        "response_type": "code",
        "client_id": settings.OIDC_CLIENT_ID,
        "redirect_uri": _redirect_uri(),
        "scope": settings.OIDC_SCOPES,
        "state": state,
        "nonce": nonce,
        "code_challenge": _pkce_challenge(code_verifier),
        "code_challenge_method": "S256",
    }
    response = redirect(f"{authorization_endpoint}?{urlencode(params)}", code=302)
    # Bind this login to the browser: the callback rejects any state that
    # isn't echoed by this cookie, so a code+state captured from another
    # browser (login CSRF / session fixation) can't complete the flow.
    response.set_cookie(
        STATE_COOKIE_NAME,
        state,
        max_age=STATE_TTL_SECONDS,
        httponly=True,
        secure=_state_cookie_secure(),
        samesite="Lax",
        path=STATE_COOKIE_PATH,
    )
    return response


def oidc_callback():
    """Validate the IdP response, mint a session JWT, redirect with a handoff code."""
    if request.args.get("error"):
        return _frontend_redirect("oidc_error=" + quote(request.args["error"]))
    state = request.args.get("state")
    code = request.args.get("code")
    if not state or not code:
        return _frontend_redirect("oidc_error=invalid_state")

    # Browser binding: the state must match the cookie set at login. Without
    # this, an attacker could feed a victim a code+state from the attacker's
    # own login and silently sign the victim into the attacker's account.
    cookie_state = request.cookies.get(STATE_COOKIE_NAME)
    if not cookie_state or not hmac.compare_digest(cookie_state, state):
        logger.warning("OIDC callback rejected: state cookie missing or mismatched")
        return _frontend_redirect("oidc_error=invalid_state")

    redis = get_redis_instance()
    if redis is None:
        logger.error("Redis unavailable during OIDC callback")
        return _frontend_redirect("oidc_error=auth_failed")
    raw_state = redis.getdel(_state_key(state))
    if raw_state is None:
        return _frontend_redirect("oidc_error=invalid_state")
    stored = json.loads(raw_state)

    try:
        tokens = provider.exchange_code(code, stored["code_verifier"], _redirect_uri())
        claims = provider.validate_id_token(tokens["id_token"], stored["nonce"])
        effective = _effective_claims(tokens, claims)
    except provider.OIDCTransientError:
        logger.warning("OIDC provider unavailable during login", exc_info=True)
        return _frontend_redirect("oidc_error=auth_unavailable")
    except (provider.OIDCError, KeyError):
        logger.error("OIDC callback failed", exc_info=True)
        return _frontend_redirect("oidc_error=auth_failed")

    user_id = effective.get(settings.OIDC_USER_ID_CLAIM)
    if not user_id:
        logger.error("OIDC id_token missing user id claim %r", settings.OIDC_USER_ID_CLAIM)
        return _frontend_redirect("oidc_error=missing_claim")
    user_id = str(user_id)

    if is_principal_id(user_id):
        # A team principal owns its team's items; a claim that maps to one
        # must never sign in as it. Refused by syntax, so a DB outage can't let it through.
        logger.warning("OIDC login denied for %s: the id names a team principal", user_id)
        _record_login_denied(user_id, {"reason": "account_not_a_person"})
        return _frontend_redirect("oidc_error=not_authorized")

    allowed = _allowed_groups()
    groups = _claim_groups(effective)
    if allowed and not set(groups) & set(allowed):
        _deny_for_groups(user_id, groups, effective)
        return _frontend_redirect("oidc_error=not_authorized")

    refusal = _gate_and_audit_login(user_id, effective, groups)
    if refusal is not None:
        return _frontend_redirect(f"oidc_error={refusal}")

    # Reconcile OIDC-group-derived admin against the fresh group claims so
    # adds/removals take effect at login (manual grants are untouched). Pass
    # None when the claim is absent entirely so a missing claim never revokes.
    groups_present = settings.OIDC_GROUPS_CLAIM in effective
    _reconcile_oidc_admin(user_id, groups if groups_present else None)

    # No need to lift prior revocations here: the denylist keys on a revocation
    # timestamp and the session minted below carries a newer ``iat``, so it is
    # allowed automatically while still-live sessions revoked on other devices
    # stay denied.
    session_token, jti = _mint_session_token(
        {
            "sub": user_id,
            "email": effective.get("email"),
            "name": effective.get("name"),
            "picture": effective.get("picture"),
            "oidc_sub": claims["sub"],
            "oidc_sid": claims.get("sid"),
        }
    )

    refresh_token = tokens.get("refresh_token")
    if refresh_token:
        try:
            redis.set(_refresh_key(jti), refresh_token, ex=settings.OIDC_SESSION_LIFETIME_SECONDS)
        except Exception:
            logger.warning("Failed to store OIDC refresh token", exc_info=True)

    handoff = secrets.token_urlsafe(32)
    redis.set(_handoff_key(handoff), session_token, ex=HANDOFF_TTL_SECONDS, nx=True)
    return _frontend_redirect("oidc_code=" + handoff)


def oidc_token():
    """Redeem a single-use handoff code for the minted session JWT."""
    body = request.get_json(silent=True) or {}
    code = body.get("code")
    if not code or not isinstance(code, str):
        return make_response(jsonify({"error": "invalid_code"}), 401)
    redis = get_redis_instance()
    if redis is None:
        return make_response(jsonify({"error": "redis_unavailable"}), 503)
    raw = redis.getdel(_handoff_key(code))
    if raw is None:
        return make_response(jsonify({"error": "invalid_code"}), 401)
    token = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    return jsonify({"token": token})


def _refresh_refusal(user_id: str) -> str | None:
    """Why a refresh may not mint a session for ``user_id``, or None.

    Args:
        user_id: The session's (or the remapped) user id.

    Returns:
        str | None: ``not_authorized`` for a team principal (by syntax) or a
        row that is not a person, ``account_disabled`` for an inactive row,
        else None. A DB outage fails open, as the login gate does.
    """
    if is_principal_id(user_id):
        return "not_authorized"
    try:
        with db_readonly() as conn:
            row = UsersRepository(conn).get(user_id)
    except Exception:
        logger.error("User lookup failed during OIDC refresh", exc_info=True)
        return None
    if _not_a_person(row):
        return "not_authorized"
    if row is not None and row.get("active") is False:
        return "account_disabled"
    return None


def _retry_refresh(redis: Redis, session: dict, refresh_token: str) -> Response:
    """Put the latest provider token back under the original, still-live session.

    The grant may have rotated the token before JWKS or UserInfo failed. Use
    the session's absolute expiry so retries never extend the credential.
    """
    if session["exp"] <= time.time():
        return make_response(jsonify({"error": "token_expired"}), 401)
    try:
        redis.set(_refresh_key(session["jti"]), refresh_token, exat=session["exp"], nx=True)
    except Exception:
        logger.warning("Failed to restore refresh token after transient error", exc_info=True)
    return make_response(jsonify({"error": "refresh_unavailable"}), 503)


def oidc_refresh() -> Response:
    """Rotate the provider token for an unexpired session without switching identities."""
    decoded = handle_auth(request)
    if (
        not isinstance(decoded, dict)
        or "error" in decoded
        or not decoded.get("sub")
        or not decoded.get("jti")
        or not isinstance(decoded.get("exp"), int)
    ):
        error = "invalid_token"
        if isinstance(decoded, dict) and decoded.get("error") == "token_expired":
            error = "token_expired"
        return make_response(jsonify({"error": error}), 401)

    if decoded["exp"] <= time.time():
        return make_response(jsonify({"error": "token_expired"}), 401)

    if denylist.is_denied(decoded):
        return make_response(jsonify({"error": "token_revoked"}), 401)

    # Gate the current session identity before spending the refresh token.
    refusal = _refresh_refusal(str(decoded["sub"]))
    if refusal is not None:
        return make_response(jsonify({"error": refusal}), 401)

    redis = get_redis_instance()
    if redis is None:
        return make_response(jsonify({"error": "redis_unavailable"}), 503)
    raw = redis.getdel(_refresh_key(str(decoded["jti"])))
    if raw is None:
        return make_response(jsonify({"error": "no_refresh_token"}), 404)
    refresh_token = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)

    try:
        tokens = provider.refresh_grant(refresh_token)
        refresh_token = tokens.get("refresh_token") or refresh_token
        effective = _refresh_claims(tokens, decoded)
    except provider.OIDCTransientError:
        logger.warning("OIDC refresh temporarily unavailable", exc_info=True)
        return _retry_refresh(redis, decoded, refresh_token)
    except _IdentityChanged:
        logger.warning("OIDC refresh identity changed, requiring a fresh login")
        return make_response(jsonify({"error": "reauth_required"}), 401)
    except provider.OIDCError:
        # Leave rejected grants and invalid ID tokens consumed.
        logger.warning("OIDC refresh grant rejected", exc_info=True)
        return make_response(jsonify({"error": "refresh_failed"}), 401)

    if decoded["exp"] <= time.time():
        return make_response(jsonify({"error": "token_expired"}), 401)

    identity = {
        "sub": str(decoded["sub"]),
        "email": decoded.get("email"),
        "name": decoded.get("name"),
        "picture": decoded.get("picture"),
        "oidc_sub": decoded.get("oidc_sub"),
        "oidc_sid": decoded.get("oidc_sid"),
    }
    if effective is not None:
        # Re-gate group membership on every renewal that carries fresh
        # claims — otherwise removal from the allowlist would never bite
        # while silent renewal keeps extending the session.
        allowed = _allowed_groups()
        groups = _claim_groups(effective)
        if allowed and not (set(groups) & set(allowed)):
            _deny_for_groups(identity["sub"], groups, effective, via="refresh")
            return make_response(jsonify({"error": "not_authorized"}), 401)
        for claim in ("email", "name", "picture"):
            if effective.get(claim):
                identity[claim] = effective[claim]
        if effective.get("sid"):
            identity["oidc_sid"] = effective["sid"]
        # Re-reconcile admin on every renewal carrying fresh group claims, so an
        # OIDC group add/remove takes effect without waiting for a full re-login.
        # None when the claim is absent so a missing claim never revokes admin.
        groups_present = settings.OIDC_GROUPS_CLAIM in effective
        _reconcile_oidc_admin(identity["sub"], groups if groups_present else None)

    # Check against the original iat so revocations during the grant still apply.
    if denylist.is_denied(
        {
            "sub": identity["sub"],
            "oidc_sub": identity.get("oidc_sub"),
            "oidc_sid": identity.get("oidc_sid"),
            "iat": decoded.get("iat"),
        }
    ):
        return make_response(jsonify({"error": "token_revoked"}), 401)

    new_token, new_jti = _mint_session_token(identity)
    try:
        redis.set(_refresh_key(new_jti), refresh_token, ex=settings.OIDC_SESSION_LIFETIME_SECONDS)
    except Exception:
        logger.warning("Failed to store rotated OIDC refresh token", exc_info=True)

    try:
        with db_session() as conn:
            AuthEventsRepository(conn).insert(
                identity["sub"],
                "oidc_refresh",
                ip=request.remote_addr,
                user_agent=request.headers.get("User-Agent"),
            )
    except Exception:
        logger.warning("Failed to record oidc_refresh for %s", identity["sub"], exc_info=True)

    return jsonify({"token": new_token})


def oidc_backchannel_logout():
    """Revoke sessions named by a signed IdP back-channel logout token."""
    logout_token = request.form.get("logout_token")
    if not logout_token:
        body = request.get_json(silent=True)
        if isinstance(body, dict):
            logout_token = body.get("logout_token")
    if not logout_token or not isinstance(logout_token, str):
        return _no_store(jsonify({"error": "missing_logout_token"}), 400)

    try:
        claims = provider.validate_logout_token(logout_token)
    except provider.OIDCError:
        logger.warning("Rejected OIDC back-channel logout token", exc_info=True)
        return _no_store(jsonify({"error": "invalid_logout_token"}), 400)

    # Reject stale tokens: past the jti replay-cache window we can no longer
    # detect replays by jti, so bound acceptance to that window (logout tokens
    # are short-lived). Combined with the always-on jti check below, a captured
    # token can be replayed neither within the window (jti dedupe) nor after it
    # (iat too old).
    now = int(time.time())
    iat = claims.get("iat")
    if not isinstance(iat, (int, float)) or now - iat > LOGOUT_JTI_TTL_SECONDS:
        logger.warning("Rejected stale OIDC back-channel logout token")
        return _no_store(jsonify({"error": "invalid_logout_token"}), 400)

    jti = claims.get("jti")
    redis = get_redis_instance()
    if redis is not None and jti:
        try:
            fresh = redis.set(_logout_jti_key(str(jti)), "1", ex=LOGOUT_JTI_TTL_SECONDS, nx=True)
        except Exception:
            logger.warning("Logout-token jti replay check failed; accepting token", exc_info=True)
            fresh = True
        if not fresh:
            return _no_store(jsonify({"error": "invalid_logout_token"}), 400)

    sub = claims.get("sub")
    sid = claims.get("sid")
    revoked = True
    if sub:
        revoked = bool(denylist.deny_idp_sub(str(sub))) and revoked
    if sid:
        revoked = bool(denylist.deny_sid(str(sid))) and revoked
    if not revoked:
        # The denylist write failed (Redis down). Report failure so the IdP
        # retries rather than recording a logout that never took effect.
        logger.error("Back-channel logout could not persist the revocation")
        return _no_store(jsonify({"error": "revocation_unavailable"}), 502)

    user_id = str(sub) if sub else f"sid:{sid}"
    try:
        with db_session() as conn:
            AuthEventsRepository(conn).insert(
                user_id,
                "backchannel_logout",
                ip=request.remote_addr,
                user_agent=request.headers.get("User-Agent"),
                metadata={"sid": str(sid)} if sid else None,
            )
    except Exception:
        logger.warning("Failed to record backchannel_logout for %s", user_id, exc_info=True)

    return _no_store("", 200)


def oidc_logout():
    """Redirect to the IdP end-session endpoint, falling back to the frontend."""
    frontend = _frontend_url()
    try:
        end_session = provider.get_discovery().get("end_session_endpoint")
    except provider.OIDCError:
        end_session = None
    if not end_session:
        return redirect(frontend, code=302)
    params = {
        "post_logout_redirect_uri": frontend,
        "client_id": settings.OIDC_CLIENT_ID,
    }
    return redirect(f"{end_session}?{urlencode(params)}", code=302)


def _require_oidc_enabled() -> Response | None:
    """404 every oidc route unless OIDC is the active auth mode.

    Registration is unconditional (so the import-time auth mode doesn't matter),
    but the endpoints only work under ``AUTH_TYPE=oidc`` — otherwise OIDC_ISSUER
    is unset and ``get_discovery`` would dereference ``None`` and 500. Mirrors
    SCIM's ``SCIM_ENABLED`` gate.
    """
    if settings.AUTH_TYPE != "oidc":
        return make_response(jsonify({"error": "oidc_not_enabled"}), 404)
    return None


def register(bp: Blueprint) -> None:
    """Attach the oidc auth routes to ``bp``."""
    bp.before_request(_require_oidc_enabled)
    bp.add_url_rule(
        "/api/auth/oidc/login", view_func=oidc_login, methods=["GET"], endpoint="login"
    )
    bp.add_url_rule(
        "/api/auth/oidc/callback", view_func=oidc_callback, methods=["GET"], endpoint="callback"
    )
    bp.add_url_rule(
        "/api/auth/oidc/token", view_func=oidc_token, methods=["POST"], endpoint="token"
    )
    bp.add_url_rule(
        "/api/auth/oidc/refresh", view_func=oidc_refresh, methods=["POST"], endpoint="refresh"
    )
    bp.add_url_rule(
        "/api/auth/oidc/backchannel-logout",
        view_func=oidc_backchannel_logout,
        methods=["POST"],
        endpoint="backchannel_logout",
    )
    bp.add_url_rule(
        "/api/auth/oidc/logout", view_func=oidc_logout, methods=["GET"], endpoint="logout"
    )

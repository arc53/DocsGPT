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
from collections.abc import Callable
from urllib.parse import quote, urlencode

import jwt
from flask import Blueprint, Response, jsonify, make_response, redirect, request
from redis import Redis
from redis.client import Pipeline
from redis.exceptions import RedisError, WatchError
from sqlalchemy import Connection

from docsgpt.api.oidc import denylist, provider
from docsgpt.api.oidc.groups import GroupDecision, allowlist_enabled, decide_groups, rules_enabled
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


class _RoleUpdateCancelled(Exception):
    """Roll back a pending role change and its audit when the final access check fails."""


def _state_key(state: str) -> str:
    return f"oidc:state:{state}"


def _handoff_key(code: str) -> str:
    return f"oidc:handoff:{code}"


def _refresh_key(jti: str) -> str:
    return f"oidc:refresh:{jti}"


def _demotion_key(user_id: str) -> str:
    """Track the outstanding removal for the account across sessions and sign-ins."""
    return f"oidc:pending_demotion:{user_id}"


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


def _state_cookie_name(state: str) -> str:
    """Give each tab its own binding, keeping query-string characters out of cookie names."""
    return f"{STATE_COOKIE_NAME}_{hashlib.sha256(state.encode()).hexdigest()}"


def _frontend_redirect(fragment: str) -> Response:
    """Finish a callback and clear only this sign-in's temporary binding."""
    base = (settings.OIDC_FRONTEND_URL or "").rstrip("/")
    response = redirect(f"{base}/#{fragment}", code=302)
    state = request.args.get("state")
    if state and _state_cookie_name(state) in request.cookies:
        response.delete_cookie(_state_cookie_name(state), path=STATE_COOKIE_PATH, secure=_state_cookie_secure())
    return response


def _login_unavailable(error: str) -> Response:
    """Offer browser users a retry on the original frontend and keep the API's JSON 503."""
    if request.accept_mimetypes.best == "text/html":
        return _frontend_redirect("oidc_error=auth_unavailable")
    return make_response(jsonify({"error": error}), 503)


def _no_store(payload, status: int = 200) -> Response:
    """Build a response marked non-cacheable (back-channel logout requirement)."""
    response = make_response(payload, status)
    response.headers["Cache-Control"] = "no-store"
    return response


def _remember_demotion(redis: Redis, user_id: str) -> bool:
    """Record verified loss before later checks can interrupt the role update.

    The database grant outlives every session, so the pending removal has no TTL.
    """
    try:
        if redis.set(_demotion_key(user_id), "1"):
            return True
    except Exception:
        logger.warning("Cannot record pending OIDC admin removal for %s", user_id, exc_info=True)
    return False


def _finish_demotion(watch: Pipeline, key: str) -> None:
    """Clear only the removal observed by this request, even if the key changed twice."""
    watch.multi()
    watch.delete(key)
    watch.execute()


def _reconcile_oidc_admin(
    user_id: str,
    is_admin: bool,
    *,
    watch: Pipeline | None = None,
    session: dict | None = None,
    additional_sid: str | None = None,
) -> str | None:
    """Commit a verified provider role change and its audit together.

    Args:
        user_id: The verified local account.
        is_admin: Only fresh, authorized membership can grant admin.
        watch: Guard against a concurrent removal. Omitted only for a direct
            withdrawal when Redis could not store verified loss.
        session: At renewal, the original session to check before committing a promotion.
        additional_sid: The provider session ID that the replacement would carry.

    Returns:
        A refusal code if no session may be issued, otherwise None.
    """
    key = _demotion_key(user_id)
    refusal = None
    try:
        with db_session() as conn:
            roles = UserRolesRepository(conn)
            roles.lock_oidc_admin(user_id)
            if not is_admin and watch is not None and watch.get(key) is None:
                # Another request already committed or superseded this removal.
                # Logout may also have landed while we waited for the lock.
                return _refresh_refusal(session, additional_sid, conn=conn) if session is not None else None
            change = roles.reconcile_oidc_admin(user_id, is_admin)
            if change:
                AuthEventsRepository(conn).insert(
                    user_id,
                    "role_granted" if change == "granted" else "role_revoked",
                    ip=request.remote_addr,
                    user_agent=request.headers.get("User-Agent"),
                    metadata={"role": "admin", "source": "oidc_group"},
                    actor_id=SYSTEM_ACTOR_OIDC,
                    target_id=user_id,
                )
            if session is not None:
                # A revoked session cannot promote the account, but an explicit
                # removal still applies to the user's other sessions.
                refusal = _refresh_refusal(session, additional_sid, conn=conn)
                if refusal and (is_admin or refusal == "refresh_unavailable"):
                    raise _RoleUpdateCancelled(refusal)
            if is_admin and watch is not None:
                # An authorized confirmation supersedes the removal under
                # the lock, before a waiting retry can act on it. WATCH also
                # detects a concurrent removal that has already been cleared.
                _finish_demotion(watch, key)
        if not is_admin and watch is not None:
            # Only acknowledge the withdrawal after its transaction commits.
            _finish_demotion(watch, key)
        return refusal
    except _RoleUpdateCancelled as exc:
        return str(exc)
    except WatchError:
        # Another session changed the evidence, or the connection dropped
        # while watching. Do not treat either as a failed database write.
        return refusal or "refresh_unavailable"
    except RedisError:
        logger.warning("OIDC admin decision unavailable for %s", user_id, exc_info=True)
        return refusal or "refresh_unavailable"
    except Exception:
        logger.error("OIDC admin reconcile failed for %s", user_id, exc_info=True)
        return "role_update_failed"


def _check_access_and_roles(
    redis: Redis,
    user_id: str,
    admin: bool | None,
    *,
    check_access: Callable[[], str | None] | None = None,
    session: dict | None = None,
    additional_sid: str | None = None,
) -> str | None:
    """Preserve verified removals across failed access checks, writes and sign-ins.

    Args:
        redis: Shared OIDC state across workers.
        user_id: Verified local account.
        admin: Explicit membership decision, or None when membership is unknown.
        check_access: Login provisioning or renewal gate. An already denied
            allowlist check only needs to withdraw a grant.
        session: Original signed session at renewal.
        additional_sid: Replacement provider session ID, if supplied.

    Returns:
        A refusal code or None. A failed withdrawal also revokes live sessions.
    """
    key = _demotion_key(user_id)
    refusal = None
    if admin is False and not _remember_demotion(redis, user_id):
        # No session is issued on a storage outage. PostgreSQL can still
        # withdraw the verified grant independently of Redis.
        result = _reconcile_oidc_admin(user_id, False)
        if not result and check_access is not None:
            return "refresh_unavailable"
    else:
        try:
            with redis.pipeline() as watch:
                if admin is True:
                    # A removal can arrive and finish during the access check.
                    # Comparing the key before and after would miss it.
                    watch.watch(key)
                if check_access is not None:
                    refusal = check_access()
                if refusal and (session is None or admin is True or refusal == "refresh_unavailable"):
                    return refusal
                if admin is not True:
                    if redis.get(key) is None:
                        return refusal
                    watch.watch(key)
                result = _reconcile_oidc_admin(
                    user_id,
                    admin is True,
                    watch=watch,
                    session=None if refusal else session,
                    additional_sid=additional_sid,
                )
        except Exception:
            logger.warning("Pending OIDC admin removal unavailable for %s", user_id, exc_info=True)
            return refusal or "refresh_unavailable"
    if result == "role_update_failed" and admin is not True and check_access is not None:
        # Until withdrawal commits, existing sessions could still use the old grant.
        denylist.deny_user(user_id)
        return refusal or "demotion_failed"
    return refusal or result


def _deny_for_groups(redis: Redis, user_id: str, decision: GroupDecision, via: str | None = None) -> None:
    """Audit an access denial, distinguishing missing information from explicit group loss."""
    stage = via or "login"
    metadata = {"reason": "not_authorized", "groups": decision.groups, **decision.audit_metadata()}
    if via:
        metadata["via"] = via
    if decision.groups is not None:
        # An explicit non-match ends access on every device. Do not let a
        # failed role write hide that revocation, or vice versa.
        if not denylist.deny_user(user_id):
            metadata["revocation_failed"] = True
            logger.error("Failed to revoke OIDC sessions after group loss for %s", user_id)
        if decision.admin is False and _check_access_and_roles(redis, user_id, False):
            metadata["role_update_failed"] = True
    if decision.overage:
        logger.info("OIDC %s denied for %s: groups overage", stage, user_id)
    else:
        logger.info("OIDC %s denied for %s: no matching group", stage, user_id)
    _record_event(user_id, "oidc_login_denied", metadata)


def _effective_claims(tokens: dict, claims: dict) -> dict:
    """Merge userinfo into the id_token claims when required claims are missing.

    Args:
        tokens: The provider's token response.
        claims: The verified ID token claims.

    Returns:
        The ID token claims, with any other UserInfo claims added.

    Raises:
        _IdentityChanged: UserInfo describes a different subject.
        provider.OIDCTransientError: UserInfo is temporarily unavailable.
        provider.OIDCError: UserInfo rejected the call and an allowlist is set.
    """
    effective = dict(claims)
    need_user_id = not effective.get(settings.OIDC_USER_ID_CLAIM)
    # Fetch userinfo to backfill groups when EITHER a login allowlist or an admin
    # mapping is configured — many IdPs (Okta/Auth0/Azure AD) only expose groups
    # via userinfo, and without this the admin reconcile would see no groups.
    need_groups = rules_enabled() and settings.OIDC_GROUPS_CLAIM not in effective
    if not (need_user_id or need_groups) or not tokens.get("access_token"):
        return effective
    try:
        userinfo = provider.fetch_userinfo(tokens["access_token"])
    except provider.OIDCTransientError:
        raise
    except provider.OIDCError:
        # A rejected call must not read as "groups missing" under an allowlist:
        # that could renew access on the session's earlier decision. Without
        # one, unknown groups only leave the admin grant as it is.
        if allowlist_enabled():
            raise
        logger.warning("OIDC UserInfo rejected the request; continuing with the ID token claims", exc_info=True)
        return effective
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


def _mint_session_token(identity: dict, issued_at: float) -> tuple[str, str]:
    """Mint a local session anchored to the instant before the final access checks.

    A revocation between those checks and signing still covers this session.
    Sub-second precision distinguishes an immediate re-login from a revoked token.
    """
    jti = str(uuid.uuid4())
    payload = {
        "sub": str(identity["sub"]),
        "jti": jti,
        "iat": issued_at,
        "exp": int(issued_at) + settings.OIDC_SESSION_LIFETIME_SECONDS,
    }
    if identity.get("oidc_sub"):
        payload["oidc_sub"] = str(identity["oidc_sub"])
    if identity.get("oidc_sid"):
        payload["oidc_sid"] = str(identity["oidc_sid"])
    if identity.get("oidc_group_policy"):
        payload["oidc_group_policy"] = identity["oidc_group_policy"]
    if identity.get("oidc_groups_verified_at"):
        payload["oidc_groups_verified_at"] = identity["oidc_groups_verified_at"]
    for claim in ("email", "name"):
        if identity.get(claim):
            payload[claim] = identity[claim]
    picture = identity.get("picture")
    if picture and isinstance(picture, str) and len(picture) < MAX_PICTURE_CLAIM_CHARS:
        payload["picture"] = picture
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm="HS256"), jti


def _record_event(user_id: str, event: str, metadata: dict) -> None:
    """Record a login or renewal separately so audit outages cannot change an access decision."""
    try:
        with db_session() as conn:
            AuthEventsRepository(conn).insert(
                user_id,
                event,
                ip=request.remote_addr,
                user_agent=request.headers.get("User-Agent"),
                metadata=metadata,
            )
    except Exception:
        logger.warning("Failed to record %s for %s", event, user_id, exc_info=True)


def _account_refusal(row: dict | None) -> str | None:
    """Refuse disabled accounts and non-person rows, including system principals."""
    if row is not None:
        if row.get("kind", "user") != "user":
            return "not_authorized"
        if row.get("active") is False:
            return "account_disabled"
    return None


def _provision_login(user_id: str, email: str | None) -> str | None:
    """Provision an eligible person, refusing login if the account cannot be checked.

    The upsert may find an account created concurrently by SCIM. Its active
    flag matters as much as the one from the initial read.
    """
    try:
        with db_session() as conn:
            users = UsersRepository(conn)
            row = users.get(user_id)
            if row is None:
                row = users.upsert(user_id, email=email)
            elif not _account_refusal(row):
                users.set_email(user_id, email)
            return _account_refusal(row)
    except Exception:
        logger.error("OIDC account check failed for %s", user_id, exc_info=True)
        return "auth_unavailable"


def oidc_login() -> Response:
    """Start the Authorization Code + PKCE flow with a 302 to the IdP."""
    redis = get_redis_instance()
    if redis is None:
        return _login_unavailable("redis_unavailable")
    try:
        authorization_endpoint = provider.get_discovery()["authorization_endpoint"]
    except (provider.OIDCError, KeyError):
        logger.error("OIDC discovery failed during login", exc_info=True)
        return _login_unavailable("idp_unavailable")

    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(64)
    try:
        saved = redis.set(
            _state_key(state),
            json.dumps({"code_verifier": code_verifier, "nonce": nonce}),
            ex=STATE_TTL_SECONDS,
            nx=True,
        )
    except Exception:
        logger.warning("Failed to store OIDC state", exc_info=True)
        return _login_unavailable("redis_unavailable")
    if not saved:
        return _login_unavailable("redis_unavailable")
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
        _state_cookie_name(state),
        state,
        max_age=STATE_TTL_SECONDS,
        httponly=True,
        secure=_state_cookie_secure(),
        samesite="Lax",
        path=STATE_COOKIE_PATH,
    )
    return response


def oidc_callback() -> Response:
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
    # Also accept a still-pending sign-in started just before the upgrade.
    cookie_state = request.cookies.get(_state_cookie_name(state)) or request.cookies.get(STATE_COOKIE_NAME)
    if not cookie_state or not hmac.compare_digest(cookie_state.encode(), state.encode()):
        logger.warning("OIDC callback rejected: state cookie missing or mismatched")
        return _frontend_redirect("oidc_error=invalid_state")

    redis = get_redis_instance()
    if redis is None:
        logger.error("Redis unavailable during OIDC callback")
        return _frontend_redirect("oidc_error=auth_unavailable")
    try:
        raw_state = redis.getdel(_state_key(state))
    except Exception:
        logger.warning("Failed to read OIDC state", exc_info=True)
        return _frontend_redirect("oidc_error=auth_unavailable")
    if raw_state is None:
        return _frontend_redirect("oidc_error=invalid_state")
    stored = json.loads(raw_state)

    try:
        tokens = provider.exchange_code(code, stored["code_verifier"], _redirect_uri())
        claims = provider.validate_id_token(tokens["id_token"], stored["nonce"])
        effective = _effective_claims(tokens, claims)
        decision = decide_groups(effective)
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
        _record_event(user_id, "oidc_login_denied", {"reason": "account_not_a_person"})
        return _frontend_redirect("oidc_error=not_authorized")

    if decision.refusal:
        _deny_for_groups(redis, user_id, decision)
        return _frontend_redirect("oidc_error=not_authorized")

    issued_at = time.time()
    refusal = _check_access_and_roles(
        redis, user_id, decision.admin, check_access=lambda: _provision_login(user_id, effective.get("email"))
    )
    if refusal in ("role_update_failed", "demotion_failed", "refresh_unavailable"):
        return _frontend_redirect("oidc_error=auth_unavailable")
    if refusal is not None:
        reason = "account_not_a_person" if refusal == "not_authorized" else refusal
        _record_event(user_id, "oidc_login_denied", {"reason": reason})
        return _frontend_redirect(f"oidc_error={refusal}")

    session_token, jti = _mint_session_token(
        {
            "sub": user_id,
            "email": effective.get("email"),
            "name": effective.get("name"),
            "picture": effective.get("picture"),
            "oidc_sub": claims["sub"],
            "oidc_sid": claims.get("sid"),
            "oidc_group_policy": decision.verified_policy,
            "oidc_groups_verified_at": decision.verified_at,
        },
        issued_at,
    )

    refresh_token = tokens.get("refresh_token")
    handoff = secrets.token_urlsafe(32)
    try:
        expires = int(issued_at) + settings.OIDC_SESSION_LIFETIME_SECONDS
        if refresh_token and not redis.set(_refresh_key(jti), refresh_token, exat=expires):
            return _frontend_redirect("oidc_error=auth_unavailable")
        handoff_expiry = min(expires, int(time.time()) + HANDOFF_TTL_SECONDS)
        if not redis.set(_handoff_key(handoff), session_token, exat=handoff_expiry, nx=True):
            return _frontend_redirect("oidc_error=auth_unavailable")
    except Exception:
        logger.warning("Failed to store OIDC login credentials", exc_info=True)
        return _frontend_redirect("oidc_error=auth_unavailable")
    _record_event(
        user_id, "oidc_login", {"email": effective.get("email"), "groups": decision.groups, **decision.audit_metadata()}
    )
    return _frontend_redirect("oidc_code=" + handoff)


def oidc_token() -> Response:
    """Redeem a single-use handoff code for the minted session JWT."""
    body = request.get_json(silent=True) or {}
    code = body.get("code")
    if not code or not isinstance(code, str):
        return make_response(jsonify({"error": "invalid_code"}), 401)
    redis = get_redis_instance()
    if redis is None:
        return make_response(jsonify({"error": "redis_unavailable"}), 503)
    try:
        raw = redis.getdel(_handoff_key(code))
    except Exception:
        logger.warning("Failed to read OIDC handoff", exc_info=True)
        return make_response(jsonify({"error": "redis_unavailable"}), 503)
    if raw is None:
        return make_response(jsonify({"error": "invalid_code"}), 401)
    token = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    return _no_store(jsonify({"token": token}))


def _refresh_refusal(
    session: dict, additional_sid: str | None = None, *, conn: Connection | None = None
) -> str | None:
    """Check the original session before and after the provider grant and during a role write.

    Args:
        session: The original signed session.
        additional_sid: Also check a replacement provider session ID.
        conn: Reuse the role transaction when checking access before commit.

    Returns:
        None to proceed, refresh_unavailable to retry, or a terminal refusal code.
    """
    if session["exp"] <= time.time():
        return "token_expired"
    if is_principal_id(session["sub"]):
        return "not_authorized"
    try:
        if denylist.is_denied(session, strict=True, additional_sid=additional_sid):
            return "token_revoked"
        if conn is not None:
            return _account_refusal(UsersRepository(conn).get(session["sub"]))
        with db_readonly() as reader:
            return _account_refusal(UsersRepository(reader).get(session["sub"]))
    except Exception:
        logger.warning("OIDC account or revocation lookup unavailable", exc_info=True)
        return "refresh_unavailable"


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

    redis = get_redis_instance()
    if redis is None:
        return make_response(jsonify({"error": "redis_unavailable"}), 503)
    refusal = _refresh_refusal(decoded)
    if refusal:
        return make_response(jsonify({"error": refusal}), 503 if refusal == "refresh_unavailable" else 401)
    try:
        raw = redis.getdel(_refresh_key(decoded["jti"]))
    except Exception:
        logger.warning("OIDC refresh preflight unavailable", exc_info=True)
        return make_response(jsonify({"error": "refresh_unavailable"}), 503)
    if raw is None:
        return make_response(jsonify({"error": "no_refresh_token"}), 404)
    refresh_token = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)

    try:
        tokens = provider.refresh_grant(refresh_token)
        refresh_token = tokens.get("refresh_token") or refresh_token
        effective = _refresh_claims(tokens, decoded)
        decision = decide_groups(effective, decoded)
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

    if decision.refusal:
        if decision.refusal == "not_authorized":
            _deny_for_groups(redis, decoded["sub"], decision, via="refresh")
        return make_response(jsonify({"error": decision.refusal}), 401)

    identity = {
        "sub": str(decoded["sub"]),
        "oidc_group_policy": decision.verified_policy,
        "oidc_groups_verified_at": decision.verified_at,
        "email": decoded.get("email"),
        "name": decoded.get("name"),
        "picture": decoded.get("picture"),
        "oidc_sub": decoded.get("oidc_sub"),
        "oidc_sid": decoded.get("oidc_sid"),
    }
    if effective is not None:
        for claim in ("email", "name", "picture"):
            if effective.get(claim):
                identity[claim] = effective[claim]
        if effective.get("sid"):
            identity["oidc_sid"] = effective["sid"]

    issued_at = time.time()
    refusal = _check_access_and_roles(
        redis,
        identity["sub"],
        decision.admin,
        check_access=lambda: _refresh_refusal(decoded, identity["oidc_sid"]),
        session=decoded,
        additional_sid=identity["oidc_sid"],
    )
    if refusal == "demotion_failed":
        return make_response(jsonify({"error": "refresh_unavailable"}), 503)
    if refusal in ("role_update_failed", "refresh_unavailable"):
        return _retry_refresh(redis, decoded, refresh_token)
    if refusal:
        return make_response(jsonify({"error": refusal}), 401)

    new_token, new_jti = _mint_session_token(identity, issued_at)
    try:
        expires = int(issued_at) + settings.OIDC_SESSION_LIFETIME_SECONDS
        if not redis.set(_refresh_key(new_jti), refresh_token, exat=expires):
            return _retry_refresh(redis, decoded, refresh_token)
    except Exception:
        logger.warning("Failed to store rotated OIDC refresh token", exc_info=True)
        return _retry_refresh(redis, decoded, refresh_token)

    _record_event(identity["sub"], "oidc_refresh", decision.audit_metadata())
    return _no_store(jsonify({"token": new_token}))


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

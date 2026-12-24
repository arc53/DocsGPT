"""Redis-backed session denylist for OIDC revocation.

Back-channel logout and SCIM deactivation drop identifiers here; the
request path refuses any session token whose identifiers match. Each entry
stores a revocation *watermark* (a Unix timestamp): a session is denied
only when it was issued (``iat``) at or before the watermark. Storing a
watermark instead of a boolean is what lets a fresh login self-supersede a
prior revocation — its newer ``iat`` simply sits above the watermark —
without deleting the entry and thereby resurrecting still-live sessions
that were revoked on other devices.

Entries live slightly longer than ``OIDC_SESSION_LIFETIME_SECONDS`` —
every session issued at or before the watermark expires before the entry
does, so nothing needs to be stored durably.

Ordinary requests retain the best-effort check during a Redis outage. A
renewal must verify revocation before it can extend the session.
"""

from __future__ import annotations

import logging
import time

from docsgpt.cache import get_redis_instance
from docsgpt.core.settings import settings

logger = logging.getLogger(__name__)

_USER_PREFIX = "oidc:deny:user:"
_SUB_PREFIX = "oidc:deny:sub:"
_SID_PREFIX = "oidc:deny:sid:"


class DenylistUnavailable(RuntimeError):
    """A caller requiring a revocation check could not reach Redis."""


def _ttl_seconds() -> int:
    return settings.OIDC_SESSION_LIFETIME_SECONDS + 60


def _set(key: str) -> bool:
    redis = get_redis_instance()
    if redis is None:
        logger.error("Redis unavailable — could not denylist %s", key)
        return False
    try:
        # Keep sub-second precision to distinguish a new login from a session
        # revoked a moment after it was issued.
        return bool(redis.set(key, str(time.time()), ex=_ttl_seconds()))
    except Exception:
        logger.error("Failed to denylist %s", key, exc_info=True)
        return False


def deny_user(user_id: str) -> bool:
    """Revoke every live session of the DocsGPT user ``user_id``."""
    return _set(_USER_PREFIX + user_id)


def deny_idp_sub(sub: str) -> bool:
    """Revoke sessions by IdP ``sub`` (back-channel logout tokens carry this)."""
    return _set(_SUB_PREFIX + sub)


def deny_sid(sid: str) -> bool:
    """Revoke sessions of one IdP session id (``sid``-only logout tokens)."""
    return _set(_SID_PREFIX + sid)


def _watermark(value) -> float:
    """Parse a stored watermark to a float; unparseable values deny everything."""
    if isinstance(value, bytes):
        value = value.decode("utf-8", "ignore")
    try:
        return float(value)
    except (TypeError, ValueError):
        # Corrupt/legacy entry: treat as "deny" (a watermark far in the future).
        return float("inf")


def is_denied(decoded_token: dict, *, strict: bool = False, additional_sid: str | None = None) -> bool:
    """Check the original session against every relevant revocation watermark.

    Args:
        decoded_token: The verified session including its original issuance time.
        strict: Raise DenylistUnavailable if the decision cannot be made.
        additional_sid: Also check a replacement session ID returned by the provider.

    Returns:
        True when the session was issued at or before a matching revocation.
    """
    keys = []
    if decoded_token.get("sub"):
        keys.append(_USER_PREFIX + str(decoded_token["sub"]))
    if decoded_token.get("oidc_sub"):
        keys.append(_SUB_PREFIX + str(decoded_token["oidc_sub"]))
    if decoded_token.get("oidc_sid"):
        keys.append(_SID_PREFIX + str(decoded_token["oidc_sid"]))
    if additional_sid and additional_sid != decoded_token.get("oidc_sid"):
        keys.append(_SID_PREFIX + additional_sid)
    if not keys:
        return False
    redis = get_redis_instance()
    if redis is None:
        if strict:
            raise DenylistUnavailable("Redis unavailable during OIDC renewal")
        return False
    try:
        values = redis.mget(keys)
    except Exception as exc:
        if strict:
            raise DenylistUnavailable("OIDC revocation lookup failed") from exc
        logger.warning("Denylist check failed — allowing request", exc_info=True)
        return False
    try:
        iat = float(decoded_token.get("iat"))
    except (TypeError, ValueError):
        # No usable issue time — if any revocation exists for this identity we
        # cannot prove the token post-dates it, so deny.
        return any(value is not None for value in values)
    return any(value is not None and iat <= _watermark(value) for value in values)

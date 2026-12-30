"""Interpret verified OIDC membership for sign-in and renewal."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass

from docsgpt.api.oidc.provider import OIDCError
from docsgpt.auth import CLOCK_SKEW_SECONDS
from docsgpt.core.settings import settings


def _configured_groups(value: str | None) -> set[str]:
    """Read the group names as a set so reordering a rule leaves it unchanged."""
    return {group.strip() for group in (value or "").split(",") if group.strip()}


def allowlist_enabled() -> bool:
    """Whether sign-in and renewal require membership in an allowed group."""
    return bool(_configured_groups(settings.OIDC_ALLOWED_GROUPS))


def rules_enabled() -> bool:
    """Whether either group rule requires checking UserInfo for missing groups."""
    return allowlist_enabled() or bool(_configured_groups(settings.OIDC_ADMIN_GROUPS))


def _policy_key(allowed: set[str], admins: set[str]) -> str:
    """Identify the rules a session satisfied without copying group names into the JWT.

    The signature binds this marker to the session and its original subject.
    The marker only permits continuation. It is never evidence for writing a role.
    """
    policy = [
        settings.OIDC_ISSUER,
        settings.OIDC_CLIENT_ID,
        settings.OIDC_USER_ID_CLAIM,
        settings.OIDC_GROUPS_CLAIM,
        sorted(allowed),
        sorted(admins),
    ]
    return hashlib.sha256(json.dumps(policy).encode()).hexdigest()


def _membership(claims: dict) -> list[str] | None:
    """Read explicit membership, keeping absence distinct from an empty list."""
    name = settings.OIDC_GROUPS_CLAIM
    if name not in claims:
        return None
    value = claims[name]
    if isinstance(value, str):
        value = [value]
    if isinstance(value, list) and all(isinstance(group, str) and group.strip() for group in value):
        return value
    # Never turn arbitrary JSON into a matching group name or a demotion.
    if rules_enabled():
        raise OIDCError("Invalid group membership claim")
    return None


def _overage(claims: dict) -> bool:
    """Recognize Entra's distributed claim and short marker without following any source URL."""
    name = settings.OIDC_GROUPS_CLAIM
    names = claims.get("_claim_names")
    return (isinstance(names, dict) and name in names) or (name == "groups" and claims.get("hasgroups") is True)


@dataclass(frozen=True)
class GroupDecision:
    """Group evidence and its effects. Only a non-None admin decision can change a grant."""

    groups: list[str] | None = None
    verified_policy: str | None = None
    verified_at: int | None = None
    admin: bool | None = None
    refusal: str | None = None
    overage: bool = False

    def audit_metadata(self) -> dict:
        """Identify overage separately, including on successful logins and renewals."""
        metadata = {}
        if self.overage:
            metadata["groups_overage"] = True
        if self.groups is None and self.verified_policy:
            metadata["groups_reused"] = True
        return metadata


def _recently_verified(session: dict) -> bool:
    """Whether the session's last explicit group list is recent enough to rely on.

    A session without a usable time counts as too old: its renewals would
    otherwise have no deadline.
    """
    verified_at = session.get("oidc_groups_verified_at")
    if isinstance(verified_at, bool) or not isinstance(verified_at, (int, float)):
        return False
    age = time.time() - verified_at
    # Another API host may have a slightly faster clock.
    return age >= -CLOCK_SKEW_SECONDS and max(age, 0) < settings.OIDC_GROUPS_REUSE_MAX_AGE_SECONDS


def decide_groups(claims: dict | None, session: dict | None = None) -> GroupDecision:
    """Apply the same access and admin rules at login and renewal.

    Args:
        claims: The verified ID token with same-subject UserInfo backfill, or None
            when a refresh returned no ID token.
        session: The verified original session at renewal. A new login has none.

    Returns:
        A decision for this session only. Missing data never creates a grant or
        a new proof of membership. An explicit list supersedes any earlier decision
        and restarts the time an allowlisted session can renew without one.
    """
    allowed = _configured_groups(settings.OIDC_ALLOWED_GROUPS)
    admins = _configured_groups(settings.OIDC_ADMIN_GROUPS)
    policy = _policy_key(allowed, admins) if allowed or admins else None
    groups = _membership(claims or {})
    if groups is None:
        overage = _overage(claims or {})
        same_rules = policy and session and session.get("oidc_sub") and session.get("oidc_group_policy") == policy
        # Only access expires. An admin mapping alone never decides who may sign in.
        if same_rules and (not allowed or _recently_verified(session)):
            return GroupDecision(
                verified_policy=policy, verified_at=session.get("oidc_groups_verified_at"), overage=overage
            )
        if claims is None and policy:
            return GroupDecision(refusal="reauth_required")
        return GroupDecision(refusal="not_authorized" if allowed else None, overage=overage)

    denied = bool(allowed and allowed.isdisjoint(groups))
    admin = not admins.isdisjoint(groups) if admins else None
    return GroupDecision(
        groups=groups,
        verified_policy=None if denied else policy,
        verified_at=int(time.time()) if policy and not denied else None,
        # Never grant admin to a refused login. Still withdraw an explicitly lost grant.
        admin=None if denied and admin else admin,
        refusal="not_authorized" if denied else None,
    )

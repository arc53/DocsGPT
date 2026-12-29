"""Compare a user's usage with their effective limits."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

from docsgpt.core.settings import settings
from docsgpt.pricing import COST_DECIMALS, format_usd
from docsgpt.quotas.payer import NO_PAYER_CODE, NO_PAYER_MESSAGE
from docsgpt.quotas.providers import default_rows, get_defaults_provider
from docsgpt.quotas.resolver import ResolvedLimit, ResolvedLimits, resolve_limits
from docsgpt.quotas.windows import window_bounds
from docsgpt.storage.db.repositories.quota_policies import QuotaPoliciesRepository
from docsgpt.storage.db.repositories.token_usage import TokenUsageRepository
from docsgpt.storage.db.session import db_readonly
from docsgpt.workspaces.principal import is_principal_id

logger = logging.getLogger(__name__)

REQUEST_BUCKETS = ("direct", "agent")

_UNITS = {"tokens": "tokens", "cost": "USD"}


@dataclass(frozen=True)
class BucketStatus:
    """A user's limits and usage for one policy bucket in the current window."""

    bucket: str
    limits: ResolvedLimits
    tokens_used: int
    cost_used: float
    resets_at: datetime

    def exceeded_budget(self) -> Optional[str]:
        """Return ``tokens`` or ``cost`` when that budget is used up, else ``None``."""
        if not self.limits.tokens.unlimited and self.tokens_used >= self.limits.tokens.limit:
            return "tokens"
        if not self.limits.cost.unlimited and self.cost_used >= self.limits.cost.limit:
            return "cost"
        return None

    def to_dict(self) -> dict:
        """Return the JSON shape shared by the admin and user quota endpoints."""

        def budget(limit: Optional[float], resolved: ResolvedLimit, used: float) -> dict:
            return {
                "limit": limit,
                "used": used,
                "source": resolved.source,
                "source_id": resolved.source_id,
            }

        tokens, cost = self.limits.tokens, self.limits.cost
        return {
            "bucket": self.bucket,
            "tokens": budget(None if tokens.unlimited else int(tokens.limit), tokens, self.tokens_used),
            "cost": budget(cost.limit, cost, round(self.cost_used, COST_DECIMALS)),
            "resets_at": self.resets_at.isoformat(),
        }


@dataclass(frozen=True)
class QuotaExceeded:
    """The exhausted budget that blocks a request."""

    user_id: str
    bucket: str
    budget: str
    usage: float
    limit: float
    source: Optional[str]
    source_id: Optional[str]
    resets_at: datetime

    @property
    def retry_after_seconds(self) -> int:
        now = datetime.now(self.resets_at.tzinfo)
        return max(int((self.resets_at - now).total_seconds()), 1)

    def to_payload(self) -> dict:
        """Return the client-facing error body, after the provider's adjustments."""
        unit = _UNITS[self.budget]
        if self.budget == "cost":
            amounts = f"{format_usd(self.usage)} of {format_usd(self.limit)}"
        else:
            amounts = f"{int(self.usage):,} of {int(self.limit):,} tokens"
        payload = {
            "success": False,
            "error_code": "quota-exceeded",
            "message": f"Usage quota reached ({amounts}). It resets at {self.resets_at.isoformat()}.",
            "limit_scope": "user_quota",
            "dimension": self.budget,
            "unit": unit,
            "usage": round(self.usage, COST_DECIMALS) if self.budget == "cost" else int(self.usage),
            "limit": self.limit if self.budget == "cost" else int(self.limit),
            "bucket": self.bucket,
            "source": self.source,
            "resets_at": self.resets_at.isoformat(),
        }
        try:
            return get_defaults_provider().error_payload(payload, self.user_id) or payload
        except Exception:
            logger.exception("quota defaults provider failed to build the error payload")
            return payload


class QuotaExceededError(Exception):
    """Raised where a refused request has no HTTP response to carry the refusal.

    Attributes:
        exceeded: The used-up budget.
        outside: The refused run is outside traffic on a published agent.
    """

    def __init__(self, exceeded: QuotaExceeded, *, outside: bool = False) -> None:
        """Build the refusal.

        Args:
            exceeded: The used-up budget.
            outside: The run is outside traffic on a published agent, whose
                caller is told only that the agent is paused: the message
                carries none of the payer's numbers, and the provider hook is
                not asked about the payer.
        """
        self.exceeded = exceeded
        self.outside = outside
        if outside:
            from docsgpt.api.owner_pause import PAUSED_MESSAGE

            super().__init__(PAUSED_MESSAGE)
            return
        super().__init__(exceeded.to_payload()["message"])


class NoPayerError(QuotaExceededError):
    """A run whose payer would be a team principal: nobody can be billed, so it never starts.

    A :class:`QuotaExceededError`, so every headless caller stops the run the
    way it stops one over the payer's allowance. ``exceeded`` is None; the
    refusal carries :data:`~docsgpt.quotas.payer.NO_PAYER_CODE` instead.

    Attributes:
        user_id: The principal that was offered as the payer, if any.
    """

    code = NO_PAYER_CODE
    message = NO_PAYER_MESSAGE

    def __init__(self, user_id: Optional[str] = None) -> None:
        self.user_id = user_id
        self.exceeded = None
        Exception.__init__(self, NO_PAYER_MESSAGE)

    def to_payload(self) -> dict:
        """Return the client-facing error body."""
        return {"success": False, "error_code": NO_PAYER_CODE, "code": NO_PAYER_CODE, "message": NO_PAYER_MESSAGE}


def policy_rows(conn: Any, user_id: str, memo: Optional[dict[str, list[dict]]] = None) -> list[dict]:
    """The policy rows that apply to ``user_id``: the stored ones and the defaults provider's.

    Args:
        conn: Open connection.
        user_id: The payer.
        memo: Rows already read in this request, by payer; filled on a read.
            A turn's pre-run check and its run limits read the same payer's
            rows, so they share one read.

    Returns:
        The rows :func:`~docsgpt.quotas.resolver.resolve_limits` takes.
    """
    if memo is not None and user_id in memo:
        return memo[user_id]
    rows = QuotaPoliciesRepository(conn).policies_for_user(user_id) + default_rows(user_id)
    if memo is not None:
        memo[user_id] = rows
    return rows


class QuotaService:
    """Resolve limits and measure usage for the current ``QUOTA_PERIOD`` window."""

    @staticmethod
    def status(
        user_id: str,
        buckets: tuple[str, ...] = ("all",),
        now: Optional[datetime] = None,
        *,
        policy_memo: Optional[dict[str, list[dict]]] = None,
        include_unlimited_usage: bool = False,
    ) -> list[BucketStatus]:
        """Return the user's status for each of ``buckets``.

        By default, a user with no applicable policy costs one policy lookup
        and no usage query.

        Args:
            user_id: The user.
            buckets: The buckets to report.
            now: Reference instant, for tests.
            policy_memo: Policy rows already read in this request (:func:`policy_rows`).
            include_unlimited_usage: Measure every requested bucket together for
                the admin report, even if no limit applies.

        Raises:
            NoPayerError: ``user_id`` is a team principal, which has no allowance
                (the defaults provider never sees one).
        """
        if is_principal_id(user_id):
            raise NoPayerError(user_id)
        start, resets_at = window_bounds(settings.QUOTA_PERIOD, now)
        statuses: list[BucketStatus] = []
        with db_readonly() as conn:
            rows = policy_rows(conn, user_id, policy_memo)
            usage_repo = TokenUsageRepository(conn)
            totals = usage_repo.usage_totals_for_buckets(user_id, start, buckets) if include_unlimited_usage else None
            for bucket in buckets:
                limits = resolve_limits(rows, bucket)
                if totals is not None:
                    tokens_used, cost_used = totals[bucket]
                elif limits.unlimited:
                    tokens_used, cost_used = 0, 0.0
                else:
                    tokens_used, cost_used = usage_repo.usage_totals(user_id=user_id, start=start, bucket=bucket)
                statuses.append(BucketStatus(bucket, limits, tokens_used, cost_used, resets_at))
        return statuses

    @classmethod
    def check(
        cls,
        user_id: Optional[str],
        bucket: str = "direct",
        now: Optional[datetime] = None,
        *,
        policy_memo: Optional[dict[str, list[dict]]] = None,
    ) -> Optional[QuotaExceeded]:
        """Return why ``user_id`` may not start a request, or ``None`` if they may.

        Both the ``all`` policies and the request's own bucket must have room.
        The check runs before the request, so the call that crosses a limit
        completes and the next one is refused. Any failure here allows the
        request: a quota outage must not take chat down.

        Args:
            user_id: The billable user. Requests with no user are not limited.
            bucket: ``direct`` for chat without an agent, ``agent`` for traffic through one.
            now: Reference instant, for tests.
            policy_memo: Policy rows already read in this request, filled on a
                read (:func:`policy_rows`), so the run's limits reuse them.

        Raises:
            NoPayerError: ``user_id`` is a team principal. This fails closed,
                before any lookup and outside the "an outage allows" rule: a
                principal is never a payer.
        """
        if not user_id:
            return None
        if is_principal_id(user_id):
            raise NoPayerError(user_id)
        if bucket not in REQUEST_BUCKETS:
            raise ValueError(f"unknown request bucket: {bucket!r}")
        try:
            statuses = cls.status(user_id, ("all", bucket), now, policy_memo=policy_memo)
        except Exception:
            logger.exception("quota check failed; allowing the request", extra={"user_id": user_id})
            return None
        for status in statuses:
            budget = status.exceeded_budget()
            if budget is None:
                continue
            limit = status.limits.tokens if budget == "tokens" else status.limits.cost
            return QuotaExceeded(
                user_id=user_id,
                bucket=status.bucket,
                budget=budget,
                usage=status.tokens_used if budget == "tokens" else status.cost_used,
                limit=limit.limit,
                source=limit.source,
                source_id=limit.source_id,
                resets_at=status.resets_at,
            )
        return None

"""Extension point for limits that do not come from ``quota_policies``.

A deployment can register a provider that supplies per-user default policies
(for example from a subscription plan), adjusts the quota error payload, and
holds a run to a budget of its own (:meth:`QuotaDefaultsProvider.run_budget_exceeded`).
Defaults sit below every stored layer: a stored instance, team or user row
with an opinion always wins.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Mapping, Optional

if TYPE_CHECKING:
    from docsgpt.quotas.service import QuotaExceeded


class QuotaDefaultsProvider:
    """Base provider: no defaults, error payload unchanged."""

    def default_policies(self, user_id: str) -> list[dict]:
        """Return default policy rows for ``user_id``.

        Each row uses the ``quota_policies`` field names (``bucket``,
        ``token_limit``, ``token_unlimited``, ``cost_limit_usd``,
        ``cost_unlimited``); ``scope`` is set by the caller.
        """
        return []

    def error_payload(self, payload: dict, user_id: str) -> dict:
        """Return the payload sent to a client whose quota is exhausted."""
        return payload

    def run_budget_exceeded(self, payer: str, kind: Optional[str]) -> Optional["QuotaExceeded"]:
        """Say whether a budget this deployment keeps outside ``quota_policies`` is used up.

        Asked by a run in progress before its paid calls (model calls, and
        remote OCR requests), after the stored limits let the call through
        (``RunLimits.check_call``), at most once every
        ``run_limits.PROVIDER_CHECK_SECONDS`` per run. Returning a
        :class:`~docsgpt.quotas.service.QuotaExceeded` stops the run as a
        stored limit would. An error raised here is logged and allows the call.

        Args:
            payer: The person the run bills.
            kind: What the run is (``docsgpt.quotas.payer.RUN_KINDS``), or None when unknown.

        Returns:
            The budget that is used up, or None. The base provider has none.
        """
        return None


_provider: QuotaDefaultsProvider = QuotaDefaultsProvider()


def register_defaults_provider(provider: QuotaDefaultsProvider) -> None:
    """Replace the process-wide defaults provider."""
    global _provider
    _provider = provider


def get_defaults_provider() -> QuotaDefaultsProvider:
    """Return the registered defaults provider."""
    return _provider


def default_rows(user_id: str) -> list[dict]:
    """Return the provider's defaults for ``user_id`` as ``default``-layer rows."""
    rows: list[dict] = []
    for row in get_defaults_provider().default_policies(user_id) or []:
        if isinstance(row, Mapping):
            rows.append({"bucket": "all", "enabled": True, **row, "scope": "default", "subject_id": None})
    return rows

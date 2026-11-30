"""What remote OCR costs, recorded as it is spent.

Every billed request to a remote OCR engine (one page image for DeepSeek-OCR,
one batch of pages for an engine billed by the page) goes through
:func:`record_ocr_request`, which

* prices it from the OCR model's rates in the model catalogs
  (``docsgpt.pricing.compute_ocr_cost_usd``),
* writes one ``token_usage`` row (``source="ocr"``) for the payer of the run
  in progress (``docsgpt.quotas.payer.billed_to``), with the run's kind and
  team, so OCR counts toward the same allowance as a model call, and
* adds it to the run's :class:`OcrTally` (:func:`tallied`), from which an
  ingest writes the source's OCR totals.

Rows are written per request, not per file: a limit check sees spend as it
happens, and a worker that is killed has already recorded what it spent.
Outside any run with a payer (a CLI parse, a test) nothing is written, as
for a model call nobody pays for. A parse reused from the parse cache sends
no request, so it records nothing.
"""

from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, Mapping, Optional

from docsgpt import tracing
from docsgpt.quotas.payer import current_run_billing
from docsgpt.storage.db.repositories.token_usage import TokenUsageRepository
from docsgpt.storage.db.session import db_session
from docsgpt.workspaces.principal import is_principal_id

logger = logging.getLogger(__name__)

#: ``token_usage.source`` of an OCR request's row.
OCR_USAGE_SOURCE = "ocr"


@dataclass
class OcrTally:
    """What the OCR of one run (an ingest, a sync, an attachment) was billed, across its files and threads.

    Attributes:
        source_id: The source the run reads into, for the usage log line; None when it has none.
        requests: Billed requests.
        pages: Pages they were billed for.
        prompt_tokens: Prompt tokens the engine reported.
        generated_tokens: Generated tokens the engine reported.
        cost_usd: What they cost, at the OCR model's rates.
    """

    source_id: Optional[str] = None
    requests: int = 0
    pages: int = 0
    prompt_tokens: int = 0
    generated_tokens: int = 0
    cost_usd: float = 0.0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def add(self, *, pages: int, prompt_tokens: int, generated_tokens: int, cost_usd: float) -> None:
        """Count one billed request; safe from the threads a parse sends its pages on."""
        with self._lock:
            self.requests += 1
            self.pages += pages
            self.prompt_tokens += prompt_tokens
            self.generated_tokens += generated_tokens
            self.cost_usd += cost_usd

    def snapshot(self) -> Dict[str, Any]:
        """The totals so far: ``{requests, pages, prompt_tokens, generated_tokens, cost_usd}``."""
        with self._lock:
            return {
                "requests": self.requests,
                "pages": self.pages,
                "prompt_tokens": self.prompt_tokens,
                "generated_tokens": self.generated_tokens,
                "cost_usd": round(self.cost_usd, 8),
            }


# Carried into the threads a parse sends its page requests on (``tracing.wrap``).
_tally: ContextVar[Optional[OcrTally]] = tracing.carry(ContextVar("docsgpt_ocr_tally", default=None))


def current_tally() -> Optional[OcrTally]:
    """The tally of the run in progress, or None outside :func:`tallied`."""
    return _tally.get()


@contextmanager
def tallied(source_id: Optional[str] = None) -> Iterator[OcrTally]:
    """Sum the OCR requests billed inside the block.

    Args:
        source_id: The source being read into, named in the usage log lines.

    Yields:
        The block's :class:`OcrTally`.
    """
    tally = OcrTally(source_id=str(source_id) if source_id else None)
    token = _tally.set(tally)
    try:
        yield tally
    finally:
        _tally.reset(token)


def record_ocr_request(
    model_id: Optional[str],
    *,
    pages: int = 1,
    prompt_tokens: int = 0,
    generated_tokens: int = 0,
) -> float:
    """Price one billed OCR request, add it to the run's tally and write its usage row.

    Never raises: a request that was sent is already spent, and failing to
    record it must not cost the page it paid for.

    Args:
        model_id: The OCR model's registry id (``docsgpt.core.ocr_models``).
        pages: Pages the request was billed for.
        prompt_tokens: Prompt tokens the engine reported (0 for an engine billed by the page).
        generated_tokens: Generated tokens the engine reported.

    Returns:
        The request's cost in USD; 0.0 for a model with no rate.
    """
    pages = max(int(pages or 0), 0)
    prompt_tokens = max(int(prompt_tokens or 0), 0)
    generated_tokens = max(int(generated_tokens or 0), 0)
    try:
        from docsgpt.pricing import compute_ocr_cost_usd

        cost = float(
            compute_ocr_cost_usd(
                model_id, pages=pages, prompt_tokens=prompt_tokens, generated_tokens=generated_tokens,
            )
        )
    except Exception:  # noqa: BLE001 - a pricing failure records $0 rather than dropping the row
        logger.exception("OCR cost computation failed")
        cost = 0.0
    tally = _tally.get()
    if tally is not None:
        tally.add(pages=pages, prompt_tokens=prompt_tokens, generated_tokens=generated_tokens, cost_usd=cost)
    try:
        _write_usage_row(model_id, pages, prompt_tokens, generated_tokens, cost)
    except Exception:  # noqa: BLE001 - see the docstring
        logger.exception("OCR usage persist failed")
    return cost


def _write_usage_row(
    model_id: Optional[str], pages: int, prompt_tokens: int, generated_tokens: int, cost: float,
) -> None:
    """Write the request's ``token_usage`` row for the payer of the run in progress, if there is one."""
    run = current_run_billing()
    payer = run.payer if run is not None else None
    if not payer:
        # A parse nobody pays for (the CLI, a test): nothing to record it against.
        return
    if is_principal_id(payer):
        # A team's principal never pays; the run's payer was resolved wrongly.
        logger.error("principal_billed: an OCR request would bill team principal %s", payer)
        return
    with db_session() as conn:
        TokenUsageRepository(conn).insert(
            user_id=payer,
            prompt_tokens=prompt_tokens,
            generated_tokens=generated_tokens,
            cost=cost,
            source=OCR_USAGE_SOURCE,
            request_id=run.request_id,
            model_id=model_id,
            team_id=run.team_id,
            run_kind=run.kind,
            billed_pages=pages,
        )


def log_context() -> Dict[str, Optional[str]]:
    """Who the OCR in progress bills and which source it reads into, for a usage log line.

    Returns:
        ``{"user_id", "source_id"}``; each None when unknown.
    """
    run = current_run_billing()
    tally = _tally.get()
    return {
        "user_id": run.payer if run is not None else None,
        "source_id": tally.source_id if tally is not None else None,
    }


def log_cached_parse(name: str, parser_metadata: Optional[Mapping[str, Any]]) -> None:
    """Log that a file's OCR was reused from the parse cache: no request, no cost.

    The same shape as the line a billed parse logs (``ocr_parser._log_usage``),
    so pages can be counted as cached or billed from the logs alone.

    Args:
        name: The file's name.
        parser_metadata: The stored parse's metadata; a parse that was not OCR'd logs nothing.
    """
    meta = parser_metadata or {}
    pages = meta.get("ocr_pages") or meta.get("ocr_requests")
    if not pages:
        return
    context = log_context()
    logger.info(
        "OCR of %s (%s): cached, %d page(s) reused, 0 page(s) billed, cost_usd=0.000000, user_id=%s, "
        "source_id=%s, cached=true",
        name,
        meta.get("parse_engine") or "ocr",
        int(pages),
        context["user_id"],
        context["source_id"],
        extra={"ocr_cached": True, "ocr_pages": int(pages), "cost_usd": 0.0, **context},
    )


# ---------------------------------------------------------------------------
# A source's OCR totals (``sources.metadata.ocr``)
# ---------------------------------------------------------------------------


def _period_start(now: Optional[datetime] = None) -> datetime:
    """Start of the quota window (``QUOTA_PERIOD``) that ``now`` is in."""
    from docsgpt.core.settings import settings
    from docsgpt.quotas.windows import window_bounds

    return window_bounds(settings.QUOTA_PERIOD, now)[0]


def _stored_period(stored: Mapping[str, Any], period_start: datetime) -> tuple[int, float]:
    """A stored total's pages and cost for the window starting at ``period_start``; zeros for an earlier one."""
    if stored.get("period_start") != period_start.isoformat():
        return 0, 0.0
    try:
        return int(stored.get("period_pages") or 0), float(stored.get("period_cost_usd") or 0.0)
    except (TypeError, ValueError):
        return 0, 0.0


def merge_source_ocr(
    stored: Optional[Mapping[str, Any]], run: Mapping[str, Any], now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """A source's OCR totals after a run that billed OCR.

    Args:
        stored: ``metadata.ocr`` as stored, or None.
        run: The run's :meth:`OcrTally.snapshot`.
        now: When the run ended; the current time by default.

    Returns:
        ``{pages, cost_usd, last_run_at}`` for this run, and the running
        total of the quota window it ended in: ``{period_start, period_pages,
        period_cost_usd}``, starting again from this run when the stored
        total is an earlier window's.
    """
    now = now or datetime.now(timezone.utc)
    period_start = _period_start(now)
    pages, cost = _stored_period(stored or {}, period_start)
    run_pages = int(run.get("pages") or 0)
    run_cost = float(run.get("cost_usd") or 0.0)
    return {
        "pages": run_pages,
        "cost_usd": round(run_cost, 6),
        "last_run_at": now.isoformat(),
        "period_start": period_start.isoformat(),
        "period_pages": pages + run_pages,
        "period_cost_usd": round(cost + run_cost, 6),
    }


def source_ocr_view(stored: Any, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """A source's OCR totals as the sources API returns them.

    Args:
        stored: ``metadata.ocr`` as stored.
        now: The time to read the current quota window at; now by default.

    Returns:
        The stored totals, with the window's running total at zero once that
        window is over; None for a source whose OCR was never billed.
    """
    if not isinstance(stored, Mapping) or not stored.get("last_run_at"):
        return None
    period_start = _period_start(now)
    pages, cost = _stored_period(stored, period_start)
    try:
        last_pages, last_cost = int(stored.get("pages") or 0), float(stored.get("cost_usd") or 0.0)
    except (TypeError, ValueError):
        last_pages, last_cost = 0, 0.0
    return {
        "pages": last_pages,
        "cost_usd": last_cost,
        "last_run_at": stored.get("last_run_at"),
        "period_start": period_start.isoformat(),
        "period_pages": pages,
        "period_cost_usd": cost,
    }

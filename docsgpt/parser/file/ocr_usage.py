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
A request to free OCR (the operator's own hardware with no price put on it)
is still a row, with its pages, at cost 0 and with no tokens: a local OCR
ingest uses up nothing of its payer's token quota.
Outside any run with a payer (a CLI parse, a test) nothing is written, as
for a model call nobody pays for. A parse reused from the parse cache sends
no request, so it records nothing.

Before each request an engine asks whether it may be sent
(:func:`check_ocr_allowed`): a run whose payer is out of allowance, or that
nobody pays for, sends none. The refusal is a parse outcome of its own
(``OcrRefusedError``), never a failed file.

A source can also have OCR turned off (``SourceConfig.parsing.ocr``). Its
parses run inside :func:`ocr_turned_off`: the reader then reads text layers
only and leaves scans and images out, and an engine reached anyway is
refused (reason ``off``), whoever pays and whatever OCR costs.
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
from docsgpt.parser.file.base_parser import OcrRefusedError
from docsgpt.quotas.payer import current_run_billing
from docsgpt.storage.db.repositories.token_usage import TokenUsageRepository
from docsgpt.storage.db.session import db_session
from docsgpt.workspaces.principal import is_principal_id

logger = logging.getLogger(__name__)

#: ``token_usage.source`` of an OCR request's row.
OCR_USAGE_SOURCE = "ocr"

#: Why a run may not send an OCR request: its payer's allowance (or the
#: deployment's own budget) is used up, or nobody can be billed for it.
REFUSED_BUDGET = "budget"
REFUSED_NO_PAYER = "no_payer"
#: ... or OCR is turned off for the source being read (its owner's choice).
REFUSED_OFF = "off"
#: Worst first: when a run met several, the first of these it met is the one it reports.
REFUSED_REASONS = (REFUSED_BUDGET, REFUSED_NO_PAYER, REFUSED_OFF)

#: What a file left out for it is said to be.
OCR_OFF_MESSAGE = "OCR is turned off for this source, so scanned pages and images are not read."

# Carried into the threads a parse sends its page requests on (``tracing.wrap``).
_ocr_off: ContextVar[bool] = tracing.carry(ContextVar("docsgpt_ocr_off", default=False))


def ocr_is_off() -> bool:
    """Whether the parse in progress is of a source with OCR turned off (:func:`ocr_turned_off`)."""
    return bool(_ocr_off.get())


@contextmanager
def ocr_turned_off(off: bool = True) -> Iterator[None]:
    """Read the files parsed inside the block without OCR.

    ``SimpleDirectoryReader`` then reads text layers only: a file with none
    (a scan, an image) is left out, a document with some scanned pages keeps
    its text pages, and both are marked (``ocr_refused: "off"``), so they can
    be read again once OCR is turned back on. No OCR engine is built.

    Args:
        off: False restores OCR inside an outer block that turned it off.
    """
    token = _ocr_off.set(bool(off))
    try:
        yield
    finally:
        _ocr_off.reset(token)


@dataclass(frozen=True)
class OcrRefusal:
    """Why the run in progress may not send a billed OCR request.

    Attributes:
        reason: One of :data:`REFUSED_REASONS`.
        message: What whoever asked for the parse is told.
    """

    reason: str
    message: str

    def error(self) -> OcrRefusedError:
        """The refusal as the error a parser raises."""
        return OcrRefusedError(self.reason, self.message)


def _off_refusal() -> Optional[OcrRefusal]:
    """The refusal for a parse of a source with OCR turned off."""
    return OcrRefusal(REFUSED_OFF, OCR_OFF_MESSAGE) if ocr_is_off() else None


def _budget_refusal(stop: BaseException) -> OcrRefusal:
    return OcrRefusal(REFUSED_BUDGET, f"OCR was not run: {getattr(stop, 'message', None) or stop}")


def _no_payer_refusal(run: Any) -> Optional[OcrRefusal]:
    """The refusal for a run nobody pays for, unless OCR is free (:func:`_ocr_is_free`)."""
    if run.payer or _ocr_is_free():
        return None
    return OcrRefusal(REFUSED_NO_PAYER, "OCR was not run: nobody can be billed for it here.")


def _ocr_is_free() -> bool:
    """Whether the configured OCR costs nothing: the operator's own hardware, with no price put on it.

    A local engine, or ``OCR_MODEL`` unset on a local Ollama or vLLM
    (``ocr_models.ocr_is_free``). Such OCR is never gated: not for want of a
    payer, not by a balance. An operator who names an entry for their own
    GPU (``OCR_MODEL``) has put a price on it, and it is held to both.
    """
    from docsgpt.core.ocr_models import ocr_is_free

    try:
        return ocr_is_free()
    except Exception:  # noqa: BLE001 - an engine that cannot be resolved is not known to be free
        logger.warning("Could not tell whether OCR is free; treating it as billed", exc_info=True)
        return False


def standing_refusal() -> Optional[OcrRefusal]:
    """The refusal the run in progress already has, found without any query.

    Lets a parser skip the work that only leads to a request (rendering a
    page) once the run was refused.

    Returns:
        The refusal, or None while nothing was refused (the next request is
        still checked by :func:`ocr_refusal`).
    """
    off = _off_refusal()
    if off is not None:
        return off
    run = current_run_billing()
    if run is None:
        return None
    refusal = _no_payer_refusal(run)
    if refusal is not None:
        return refusal
    reached = getattr(run.limits, "reached", None) if run.limits is not None else None
    if reached is None or _ocr_is_free():
        return None
    return _budget_refusal(reached)


def ocr_refusal() -> Optional[OcrRefusal]:
    """Whether the run in progress may send one more billed OCR request.

    The same check a model call of the run makes (``RunLimits.check_call``):
    the payer's stored limits, then the deployment's own budget. Once it
    refuses, the run's limits stay stopped, so every later request is refused
    without another query.

    A parse outside any run (the CLI, a test) is never refused. OCR that is
    free (the operator's own hardware with no price put on it,
    :func:`_ocr_is_free`) is never refused either: a run nobody pays for
    still gets it, and the limits are not even asked, so a payer at a token
    quota does too. Priced OCR is held to both: a run that has billing but no
    payer (a team's source nobody can pay for) is refused, a team's principal
    never being billed instead, and so is a payer out of allowance. A check
    that fails lets the request through, as it does for a model call.

    A parse of a source with OCR turned off (:func:`ocr_turned_off`) is
    refused before any of that, for every engine.

    Returns:
        The refusal, or None when the request may be sent.
    """
    off = _off_refusal()
    if off is not None:
        return off
    run = current_run_billing()
    if run is None:
        return None
    refusal = _no_payer_refusal(run)
    if refusal is not None:
        return refusal
    limits = run.limits
    if limits is None or _ocr_is_free():
        return None
    from docsgpt.quotas.run_limits import RunLimitReached

    try:
        limits.check_call()
    except RunLimitReached as stop:
        return _budget_refusal(stop)
    except Exception:  # noqa: BLE001 - a quota outage must not stop OCR
        logger.exception("OCR limit check failed; allowing the request")
    return None


def check_ocr_allowed() -> None:
    """Refuse a billed OCR request the run in progress may not send; every engine calls it before each one.

    Raises:
        OcrRefusedError: See :func:`ocr_refusal`.
    """
    refusal = ocr_refusal()
    if refusal is not None:
        raise refusal.error()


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
        refused_files: Files read without the OCR they need because it was
            refused for the run: left out, or indexed from their text layer alone.
        refused_reason: Why (one of :data:`REFUSED_REASONS`); None when none was.
    """

    source_id: Optional[str] = None
    requests: int = 0
    pages: int = 0
    prompt_tokens: int = 0
    generated_tokens: int = 0
    cost_usd: float = 0.0
    refused_files: int = 0
    refused_reason: Optional[str] = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def add(self, *, pages: int, prompt_tokens: int, generated_tokens: int, cost_usd: float) -> None:
        """Count one billed request; safe from the threads a parse sends its pages on."""
        with self._lock:
            self.requests += 1
            self.pages += pages
            self.prompt_tokens += prompt_tokens
            self.generated_tokens += generated_tokens
            self.cost_usd += cost_usd

    def note_refused(self, reason: str) -> None:
        """Count one file read without the OCR it needs."""
        with self._lock:
            self.refused_files += 1
            # The worst a run met is what it reports: an allowance used up
            # before "nobody pays", either before the owner's own "off".
            ranks = {name: rank for rank, name in enumerate(REFUSED_REASONS)}
            if self.refused_reason is None or ranks.get(reason, 99) < ranks.get(self.refused_reason, 99):
                self.refused_reason = reason

    def refused(self) -> Optional[Dict[str, Any]]:
        """``{reason, files}`` when OCR was refused for files of the run, else None."""
        with self._lock:
            if not self.refused_files:
                return None
            return {"reason": self.refused_reason or REFUSED_BUDGET, "files": self.refused_files}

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


def note_refused_file(reason: Optional[str]) -> None:
    """Count, on the run's tally, a file read without the OCR it needs (the reader calls it).

    Args:
        reason: The refusal's reason; nothing is counted without one.
    """
    tally = _tally.get()
    if tally is not None and reason:
        tally.note_refused(str(reason))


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

    The row of a request to free OCR (:func:`_sent_for_free`) carries its
    pages and no tokens, so it counts toward no token quota. The tally, and
    the engine's own counts for the file's metadata and usage log line, keep
    the tokens the engine reported.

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
    if _sent_for_free(model_id, cost):
        # Nobody is charged for it, in dollars or in a token quota's tokens.
        prompt_tokens = generated_tokens = 0
    try:
        _write_usage_row(model_id, pages, prompt_tokens, generated_tokens, cost)
    except Exception:  # noqa: BLE001 - see the docstring
        logger.exception("OCR usage persist failed")
    return cost


def _sent_for_free(model_id: Optional[str], cost: float) -> bool:
    """Whether a request went to free OCR: the operator's own hardware, with no price put on it.

    That is the live model of a local Ollama or vLLM while ``OCR_MODEL`` is
    unset (``ocr_models.free_ocr_model_id``), which is also what prices it at
    0. A hosted engine, an entry named with ``OCR_MODEL`` and any request that
    was given a cost are not free, and record the tokens they reported.

    Args:
        model_id: The registry id the request is recorded under.
        cost: What the request was priced at.
    """
    if cost or not model_id:
        return False
    from docsgpt.core.ocr_models import free_ocr_model_id

    try:
        return str(model_id) == free_ocr_model_id()
    except Exception:  # noqa: BLE001 - an engine that cannot be resolved is not known to be free
        logger.warning("Could not tell whether OCR is free; recording its tokens", exc_info=True)
        return False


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

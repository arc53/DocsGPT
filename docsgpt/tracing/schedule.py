"""Let the scheduler settle a headless trace after it accounts for all segments."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Iterator

from docsgpt import tracing


@dataclass
class _ScheduledRun:
    """One invocation, including just the current segment of a resumed run."""

    run_id: str
    trace: tracing.Trace | None = None
    saved_for_retry: bool = False


_current: ContextVar[_ScheduledRun | None] = ContextVar("scheduled_run_trace", default=None)


@contextmanager
def scheduled_run(run_id: str | None) -> Iterator[None]:
    """Keep a segment's trace local until the scheduler records its result.

    If delivery can retry a durably saved tool outcome, report the agent's
    execution status. Losing an unsaved result is a failure. Neither case
    carries trace data into a later task.
    """
    if not run_id:
        yield
        return
    run = _ScheduledRun(str(run_id))
    token = _current.set(run)
    try:
        yield
    finally:
        _current.reset(token)
        if run.trace is not None:
            if not run.saved_for_retry:
                run.trace.status = tracing.STATUS_ERROR
            tracing.flush(run.trace)


def finish_headless(trace: tracing.Trace | None, status: str | None) -> None:
    """Freeze spans and duration now. Only a matching scheduler owns the final status."""
    run = _current.get()
    if run is None or trace is None or trace.source != "schedule" or trace.request_id != run.run_id:
        tracing.flush(trace, status)
        return
    trace.finish(status)
    run.trace = trace


def saved_for_retry(run_id: str) -> None:
    """The pause holds the outcome, so a delivery failure need not fail this segment."""
    run = _current.get()
    if run is not None and run.run_id == str(run_id):
        run.saved_for_retry = True


def recorded(run_id: str, status: str) -> None:
    """Export after the scheduler commits, before chat delivery or notifications."""
    run = _current.get()
    if run is None or run.run_id != str(run_id) or run.trace is None:
        return
    trace, run.trace = run.trace, None
    if status == "waiting":
        trace.status = tracing.STATUS_PAUSED
    elif status != "success":
        trace.status = tracing.STATUS_ERROR
    tracing.flush(trace)

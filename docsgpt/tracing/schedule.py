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
    result: str | None = None


_current: ContextVar[_ScheduledRun | None] = ContextVar("scheduled_run_trace", default=None)


@contextmanager
def scheduled_run(run_id: str | None) -> Iterator[None]:
    """Keep a segment's trace local until the scheduler records its result.

    A failed write, lost claim or exception can leave the segment without a
    result. Never report success in that case or keep a trace across tasks.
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
        trace = run.trace
        if trace is not None:
            if run.result == "waiting":
                trace.status = tracing.STATUS_PAUSED
            elif run.result != "success":
                trace.status = tracing.STATUS_ERROR
            tracing.flush(trace)


def finish_headless(trace: tracing.Trace | None, status: str | None) -> None:
    """Freeze spans and duration now. Only a matching scheduler owns the final status."""
    run = _current.get()
    if run is None or trace is None or trace.source != "schedule" or trace.request_id != run.run_id:
        tracing.flush(trace, status)
        return
    trace.finish(status)
    run.trace = trace


def recorded(run_id: str, status: str) -> None:
    """Use the scheduler's decision, including tokens added under the run's row lock."""
    run = _current.get()
    if run is not None and run.run_id == str(run_id):
        run.result = status

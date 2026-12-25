"""Log rows a response need not wait for, written by a small background pool.

A stream ends by writing its ``stack_logs`` and ``user_logs`` rows; the client's
``end`` event does not wait for them. Only best-effort log rows belong here: a
process killed in the milliseconds before the pool gets to a row loses it. An
orderly shutdown runs what is queued.
"""

from __future__ import annotations

import contextvars
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

_WORKERS = 2
#: Writes waiting or running before callers write their own again, so a slow
#: database slows the streams down instead of piling rows up in memory.
_MAX_PENDING = 200

_pool: Optional[ThreadPoolExecutor] = None
_pool_lock = threading.Lock()
_slots = threading.BoundedSemaphore(_MAX_PENDING)
_inline = False


def write_inline(inline: bool = True) -> None:
    """Make :func:`run_later` write at once.

    Celery workers do: a recycled worker child exits without waiting for the pool.
    """
    global _inline
    _inline = inline


def _get_pool() -> ThreadPoolExecutor:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="deferred-write")
        return _pool


def run_later(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
    """Run ``fn(*args, **kwargs)`` in the background, in a copy of the current context.

    Runs it at once in a Celery worker, when the queue is full and when the
    process is shutting down. A failure is logged, never raised.
    """

    def run() -> None:
        try:
            fn(*args, **kwargs)
        except Exception:
            logger.exception("deferred write %s failed", getattr(fn, "__name__", fn))

    if _inline or not _slots.acquire(blocking=False):
        run()
        return
    context = contextvars.copy_context()
    claim = threading.Lock()

    def run_and_release() -> None:
        # ``submit`` can fail after queuing the call (no thread could be
        # started); the fallback below runs it, and a later worker must not.
        if not claim.acquire(blocking=False):
            return
        try:
            context.run(run)
        finally:
            _slots.release()

    try:
        _get_pool().submit(run_and_release)
    except RuntimeError:  # shutting down, or out of threads
        run_and_release()

"""Per-request memo of the rows an answer request reads again and again.

One ``/stream`` turn looks its agent up by key about seven times (origin check,
run config, usage check, tool executor, conversation creation) and reads the
same prompt, source and owner rows two or three times, each in a session of its
own. Inside an answer request the memo hands back the row already read.

It is deliberately short-sighted:

* It exists only for the answer routes (``docsgpt.app`` opens it) and is never
  shared between requests, so a revoked key or a changed limit applies to the
  next request at once.
* An entry is reused for at most ``MAX_AGE_S``. A stream can run for minutes,
  and what it re-reads later (a permission, a deactivated owner) must be fresh.
* The first tool call ends it: what a tool may do (a revoked key, a withdrawn
  grant) is checked against the database, as it is right before the tool runs.
* A repository write to a table stops memoizing that table for the rest of the
  request, so a turn always reads its own writes, committed or not.

The memo lives in a ``ContextVar``. A streaming body is iterated after the view
returned, so the routes hand the memo on with :func:`carry`.
"""

from __future__ import annotations

import copy
import functools
import threading
import time
from contextvars import ContextVar, Token
from typing import Any, Callable, Iterable, Iterator, Optional

#: How long a row may be reused, in seconds. Covers a request's setup (about a
#: second), not the minutes an agent may then run for.
MAX_AGE_S = 5.0


class _Memo:
    """The rows one request has read, by ``(table, key)``. Tool threads share it, hence the lock."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rows: dict[tuple[str, str], tuple[float, Any]] = {}
        self._written: set[str] = set()
        self._stopped = False

    def get(self, table: str, key: str) -> Any:
        """A copy of the row, or None when it is absent or too old."""
        with self._lock:
            entry = self._rows.get((table, key))
        if entry is None or time.monotonic() - entry[0] > MAX_AGE_S:
            return None
        return copy.deepcopy(entry[1])

    def put(self, table: str, keys: Iterable[str], row: Any, read_at: float) -> None:
        """Keep a copy of ``row`` under each key, unless the request has written to ``table``."""
        kept = copy.deepcopy(row)
        with self._lock:
            if not self._stopped and table not in self._written:
                for key in keys:
                    self._rows[(table, key)] = (read_at, kept)

    def stop(self) -> None:
        """Drop everything and keep nothing from now on."""
        with self._lock:
            self._stopped = True
            self._rows.clear()

    def forget(self, table: str) -> None:
        """Drop ``table``'s rows and keep none from now on."""
        with self._lock:
            self._written.add(table)
            for entry in [entry for entry in self._rows if entry[0] == table]:
                del self._rows[entry]


_MEMO: ContextVar[Optional[_Memo]] = ContextVar("db_request_memo", default=None)


def start() -> Token:
    """Open a memo in the current context; pass the token to :func:`end`."""
    return _MEMO.set(_Memo())


def end(token: Token) -> None:
    """Close the memo :func:`start` opened."""
    _MEMO.reset(token)


def carry(stream: Iterator[Any]) -> Iterator[Any]:
    """Iterate ``stream`` under the memo that is open now.

    Args:
        stream: A streaming response's body, first iterated after the request's
            memo was closed, usually in another thread.

    Returns:
        ``stream`` itself when no memo is open, else a generator over it.
    """
    memo = _MEMO.get()
    if memo is None:
        return stream

    def run() -> Iterator[Any]:
        _MEMO.set(memo)
        try:
            yield from stream
        finally:
            _MEMO.set(None)

    return run()


def memoized(
    table: str,
    key: str,
    load: Callable[[], Any],
    also: Optional[Callable[[Any], Iterable[str]]] = None,
) -> Any:
    """``load()``, or a copy of what it returned earlier in this request.

    A missing row (None) is not kept. Outside an answer request this is ``load()``.

    Args:
        table: The table the row is from; :func:`forget` drops rows by table.
        key: What identifies the read, e.g. ``"key:<api key>"``.
        load: Reads the row.
        also: Maps the row to other keys it answers (an agent read by key is also its id's row).

    Returns:
        The row.
    """
    memo = _MEMO.get()
    if memo is None:
        return load()
    row = memo.get(table, key)
    if row is not None:
        return row
    read_at = time.monotonic()
    row = load()
    if row is not None:
        memo.put(table, [key, *(also(row) if also else ())], row, read_at)
    return row


def stop() -> None:
    """Read everything from the database for the rest of this request."""
    memo = _MEMO.get()
    if memo is not None:
        memo.stop()


def forget(table: str) -> None:
    """Stop memoizing ``table`` for the rest of this request; every write to it calls this."""
    memo = _MEMO.get()
    if memo is not None:
        memo.forget(table)


def writes(table: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Mark a repository method that writes to a memoized table: it calls :func:`forget` first."""

    def decorate(method: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(method)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            forget(table)
            return method(*args, **kwargs)

        wrapper.__memo_writes__ = table
        return wrapper

    return decorate

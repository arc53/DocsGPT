"""Bound blocking synchronous streams without advancing abandoned iterators."""

from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field
from queue import Empty, Queue
from threading import Event, Lock, Thread
from time import monotonic
from typing import Any, Callable, Dict, Iterable, Iterator

from docsgpt import tracing
from docsgpt.core.run_budget import RunDeadlineExceeded, remaining_seconds


class StreamStalledError(TimeoutError):
    """A provider missed its first-token or inter-chunk deadline; fallback is allowed."""


class StreamNoAnswerError(StreamStalledError):
    """A provider kept reasoning past its time-to-answer limit without starting the answer."""


class StreamLengthNoAnswerError(StreamNoAnswerError):
    """A provider used up its output-token limit without starting the answer."""


class StreamAbandoned(BaseException):
    """The consumer gave up on this stream; its reader stops at the next provider event."""


@dataclass
class _ReaderState:
    """Shared between a stream's consumer and the thread reading it."""

    done: Event = field(default_factory=Event)
    lock: Lock = field(default_factory=Lock)
    activity: float = field(default_factory=monotonic)


_reader: ContextVar[_ReaderState | None] = ContextVar("llm_stream_reader", default=None)
_interrupt: ContextVar[Callable[[], BaseException | None] | None] = ContextVar("llm_stream_interrupt", default=None)

# How often a waiting stream asks whether it was stopped.
_INTERRUPT_POLL = 0.25


def interruptible(events: Iterable[Any], check: Callable[[], BaseException | None]) -> Iterator[Any]:
    """Iterate ``events`` so a Stop can end an in-flight provider read, not just the next chunk.

    ``check`` returns the exception a waiting stream raises, or None. It is
    bound around each step only, never across a yield, so the binding can't
    leak into whatever else the thread runs.
    """
    iterator = iter(events)
    try:
        while True:
            token = _interrupt.set(check)
            try:
                event = next(iterator)
            except StopIteration:
                return
            finally:
                _interrupt.reset(token)
            yield event
    finally:
        close = getattr(iterator, "close", None)
        if callable(close):
            close()


def provider_event() -> None:
    """Note one raw provider event from an adapter's read loop.

    Events the adapter doesn't yield (tool-call arguments, server-side tools)
    still prove the stream is alive, so they refresh the stall clock. A read
    the consumer abandoned stops here, and the adapter's ``finally`` closes
    the connection instead of reading the rest of the response.
    """
    state = _reader.get()
    if state is None:
        return
    if state.done.is_set():
        raise StreamAbandoned()
    state.activity = monotonic()


@contextmanager
def stream_commit() -> Iterator[None]:
    """Guard writes of per-call provider state; an abandoned read must not make them."""
    state = _reader.get()
    if state is None:
        yield
        return
    with state.lock:
        if state.done.is_set():
            raise StreamAbandoned()
        yield


def is_thought(chunk: Any) -> bool:
    """Whether a stream chunk is reasoning rather than the answer."""
    return isinstance(chunk, dict) and chunk.get("type") == "thought"


def call_started(name: str, position: int) -> Dict[str, Any]:
    """The chunk an adapter yields when the model begins a call it can only yield whole later.

    Yielded for the tools in ``BaseLLM._announced_tools`` alone.

    Args:
        name: The tool the model calls.
        position: The call's place among the calls of this answer, from 0.
    """
    return {"type": "tool_call_started", "name": name, "position": position}


def is_call_started(chunk: Any) -> bool:
    """Whether a stream chunk only says that a call began (:func:`call_started`)."""
    return isinstance(chunk, dict) and chunk.get("type") == "tool_call_started"


def carries_answer(chunk: Any) -> bool:
    """Whether a stream chunk delivers part of the answer: text or a tool call.

    Reasoning does not, nor does the bare length-stop marker the Responses
    path yields when the output cap cuts a response off.
    """
    if isinstance(chunk, str):
        return bool(chunk)
    if is_thought(chunk):
        return False
    if getattr(chunk, "finish_reason", None) == "length":
        return bool(getattr(getattr(chunk, "delta", None), "tool_calls", None))
    return True


def timed_stream(
    factory: Callable[[], Iterator[Any]],
    *,
    first_token: float,
    stall: float,
    answer_deadline: float | None = None,
) -> Iterator[Any]:
    """Read one chunk at a time with deadlines, including stream creation.

    ``answer_deadline`` bounds the time from the start of the stream to the
    first chunk that is not reasoning. Reasoning chunks and provider events
    keep the idle timers fresh, so without it a model that thinks forever
    never times out. Once the answer starts only the idle timers apply.

    A daemon owns the blocking iterator and closes it when a pending read
    returns. It advances only on demand: timing out never starts another read
    or executes trailing provider code. Adapters that call
    :func:`provider_event` keep a stream that is busy but not yielding alive,
    and stop reading at their next event once the consumer is gone.
    Context is copied for billing/tracing. The transport's own read timeout
    remains the backstop for an in-flight read on a silent connection.
    """
    results: Queue[tuple[bool, Any]] = Queue(maxsize=1)
    demand = Event()
    state = _ReaderState()

    def produce() -> None:
        _reader.set(state)
        iterator = None
        try:
            demand.wait()
            if state.done.is_set():
                return
            iterator = iter(factory())
            while not state.done.is_set():
                demand.wait()
                demand.clear()
                if state.done.is_set():
                    return
                try:
                    chunk = next(iterator)
                except BaseException as exc:
                    # Relay cancellation/process-control errors across this
                    # thread boundary too; the consumer re-raises them.
                    results.put((False, exc))
                    return
                results.put((True, chunk))
        except BaseException as exc:
            results.put((False, exc))
        finally:
            close = getattr(iterator, "close", None)
            if callable(close):
                close()

    # The copied context carries the run budget and request memo. Span stacks
    # are per thread, so also bind the caller's parent once for the whole read.
    context = copy_context()
    reader = Thread(target=context.run, args=(tracing.wrap(produce),), name="llm-stream-reader", daemon=True)
    reader.start()
    timeout = first_token
    started = monotonic()
    answering = answer_deadline is None
    try:
        while True:
            state.activity = monotonic()
            demand.set()
            while True:
                check = _interrupt.get()
                interrupt = check() if check is not None else None
                if interrupt is not None:
                    raise interrupt
                remaining = remaining_seconds()
                if remaining is not None and remaining <= 0:
                    raise RunDeadlineExceeded("Stopped: time limit.")
                now = monotonic()
                idle_left = timeout - (now - state.activity)
                if idle_left <= 0:
                    raise StreamStalledError(f"Provider stream produced no event for {timeout:g} seconds.")
                wait = min(idle_left, remaining) if remaining is not None else idle_left
                if not answering:
                    answer_left = answer_deadline - (now - started)
                    if answer_left <= 0:
                        raise StreamNoAnswerError(f"No answer within {answer_deadline:g} seconds.")
                    wait = min(wait, answer_left)
                if check is not None:
                    wait = min(wait, _INTERRUPT_POLL)
                try:
                    ok, value = results.get(timeout=wait)
                    break
                except Empty:
                    continue
            if not ok:
                if isinstance(value, StopIteration):
                    return
                raise value
            yield value
            if not answering and not is_thought(value):
                answering = True
            # A reasoning model can think silently between summary parts; that is not a stall.
            timeout = max(first_token, stall) if is_thought(value) else stall
    finally:
        with state.lock:
            state.done.set()
        demand.set()

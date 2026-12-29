"""Tests for ``docsgpt/storage/db/deferred.py``."""

from __future__ import annotations

import threading
from contextvars import ContextVar

import pytest

from docsgpt.storage.db import deferred

pytestmark = pytest.mark.unit


@pytest.fixture()
def background(monkeypatch):
    """The real pool, which the suite otherwise replaces with inline writes."""
    monkeypatch.setattr(deferred, "_inline", False)
    monkeypatch.setattr(deferred, "_pool", None)
    yield
    if deferred._pool is not None:
        deferred._pool.shutdown(wait=True)


def test_runs_in_the_background_with_the_callers_context(background):
    var: ContextVar[str] = ContextVar("var", default="unset")
    var.set("request")
    release, done, seen = threading.Event(), threading.Event(), {}

    def write(value, *, extra):
        assert release.wait(5)
        seen.update(value=value, extra=extra, context=var.get(), thread=threading.current_thread())
        done.set()

    deferred.run_later(write, 1, extra=2)
    assert seen == {}
    release.set()
    assert done.wait(5)
    assert (seen["value"], seen["extra"], seen["context"]) == (1, 2, "request")
    assert seen["thread"] is not threading.current_thread()


def test_a_full_queue_makes_the_caller_write(background, monkeypatch):
    monkeypatch.setattr(deferred, "_slots", threading.BoundedSemaphore(1))
    release, threads = threading.Event(), []
    deferred.run_later(release.wait, 5)

    deferred.run_later(lambda: threads.append(threading.current_thread()))

    assert threads == [threading.current_thread()]
    release.set()


def test_a_slot_is_free_again_after_a_failed_write(background, monkeypatch, caplog):
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(deferred, "_slots", slots)

    def write():
        raise RuntimeError("database down")

    deferred.run_later(write)
    assert slots.acquire(timeout=5)
    assert "deferred write write failed" in caplog.text


def test_a_celery_worker_writes_inline(background):
    from docsgpt.celery_init import _write_log_rows_inline

    _write_log_rows_inline()
    threads = []
    deferred.run_later(lambda: threads.append(threading.current_thread()))
    assert threads == [threading.current_thread()]


def test_a_write_queued_by_a_failed_submit_runs_once(background, monkeypatch):
    """``ThreadPoolExecutor.submit`` queues the call before it starts a thread, which can fail."""
    slots = threading.BoundedSemaphore(2)
    monkeypatch.setattr(deferred, "_slots", slots)
    writes, done = [], threading.Event()
    real_start = threading.Thread.start

    def no_thread(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", no_thread)
    deferred.run_later(writes.append, 1)
    assert writes == [1]

    monkeypatch.setattr(threading.Thread, "start", real_start)
    deferred.run_later(done.set)
    assert done.wait(5)
    deferred._pool.shutdown(wait=True)
    assert writes == [1]
    assert [slots.acquire(blocking=False) for _ in range(3)] == [True, True, False]

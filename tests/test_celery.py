import importlib
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from docsgpt.celery_init import make_celery
from docsgpt.core.settings import settings


@pytest.mark.unit
@patch("docsgpt.celery_init.Celery")
def test_make_celery(mock_celery):
    app_name = "test_app_name"

    celery = make_celery(app_name)

    mock_celery.assert_called_once_with(
        app_name,
        broker=settings.CELERY_BROKER_URL,
        backend=settings.CELERY_RESULT_BACKEND,
    )
    celery.conf.update.assert_called_once_with(settings)
    assert celery == mock_celery.return_value


@pytest.mark.unit
def test_celeryconfig_durability_defaults():
    from docsgpt import celeryconfig

    assert celeryconfig.task_acks_late is True
    assert celeryconfig.task_reject_on_worker_lost is True
    assert celeryconfig.worker_prefetch_multiplier == settings.CELERY_WORKER_PREFETCH_MULTIPLIER
    assert celeryconfig.worker_prefetch_multiplier == 1
    assert celeryconfig.broker_transport_options == {
        "visibility_timeout": settings.CELERY_VISIBILITY_TIMEOUT
    }
    # 1h matches Onyx/Dify defaults; long enough for ingest, short enough
    # that a SIGKILLed task redelivers within the same operator session.
    assert celeryconfig.broker_transport_options["visibility_timeout"] == 3600
    assert celeryconfig.result_expires == 86400 * 7
    assert celeryconfig.task_track_started is True
    # Project-scoped queue prevents a sibling worker on the same broker
    # from grabbing DocsGPT tasks.
    assert celeryconfig.task_default_queue == "docsgpt"


@pytest.mark.unit
def test_a_bare_worker_consumes_the_analytics_queue():
    """The sweep and the digest run on ``ANALYTICS_QUEUE``, which is declared, so a worker with no ``-Q`` takes it."""
    from docsgpt import celeryconfig

    assert "docsgpt.analytics.tasks" in celeryconfig.imports
    assert settings.ANALYTICS_QUEUE in {queue.name for queue in celeryconfig.task_queues}
    for task in ("analytics_sweep", "analytics_gap_digest", "analytics_discover_topics"):
        assert celeryconfig.task_routes[f"docsgpt.analytics.tasks.{task}"] == {"queue": settings.ANALYTICS_QUEUE}


@pytest.mark.unit
def test_durable_task_retry_envelope_spans_a_multi_minute_outage():
    """``retry_backoff`` is a FACTOR, not a boolean toggle.

    Celery's ``add_autoretry_behaviour`` overwrites
    ``retry_kwargs["countdown"]`` whenever ``retry_backoff`` is truthy
    (celery/app/autoretry.py). With ``retry_backoff=True`` the factor is
    ``int(max(1.0, True)) == 1``, so the declared 60 s countdown never reached
    ``task.retry`` and the three waits were jittered 0-1 s, 0-2 s and 0-4 s —
    a whole envelope of at most 7 seconds, which a 3.5-minute network blip
    (2026-08-21) exhausted immediately. On exhaustion these tasks publish a
    terminal ``source.ingest.failed`` / ``attachment.failed``, so the user sees
    a permanent failure caused by a transient one.
    """
    from unittest.mock import MagicMock

    from celery.app.autoretry import add_autoretry_behaviour

    from docsgpt.api.user.tasks import DURABLE_TASK

    assert DURABLE_TASK["retry_backoff"] == 60
    # ``retry_kwargs`` must stay absent: celery captures it by reference and
    # writes ``countdown`` into it on every retry, so one dict shared across
    # every decorator would race and would mutate the module constant.
    assert "retry_kwargs" not in DURABLE_TASK
    assert DURABLE_TASK["max_retries"] == 3

    seen: list[dict] = []

    class _Task:
        max_retries = DURABLE_TASK["max_retries"]

        def __init__(self) -> None:
            self.request = MagicMock()

        def run(self):
            raise ConnectionError("Network is unreachable")

        def retry(self, **kwargs):
            seen.append(dict(kwargs))
            return RuntimeError("retry-sentinel")

    task = _Task()
    add_autoretry_behaviour(
        task,
        autoretry_for=DURABLE_TASK["autoretry_for"],
        retry_kwargs={"max_retries": DURABLE_TASK["max_retries"]},
        retry_backoff=DURABLE_TASK["retry_backoff"],
    )

    ceilings = []
    for attempt in range(DURABLE_TASK["max_retries"]):
        task.request.retries = attempt
        with pytest.raises(RuntimeError, match="retry-sentinel"):
            task.run()
        ceilings.append(DURABLE_TASK["retry_backoff"] * 2**attempt)
        # full jitter: the wait is drawn from [0, factor * 2**retries].
        assert 0 <= seen[-1]["countdown"] <= ceilings[-1]

    # 60 / 120 / 240 ceilings, versus the 1 / 2 / 4 the old settings produced.
    assert ceilings == [60, 120, 240]

    # Full jitter means the ceilings are not the waits, so pin the
    # DISTRIBUTION rather than the nominal sum: asserting only
    # ``0 <= countdown <= ceiling`` passes even when every draw is 0.
    import statistics

    from celery.utils.time import get_exponential_backoff_interval

    envelopes = [
        sum(
            get_exponential_backoff_interval(
                factor=DURABLE_TASK["retry_backoff"],
                retries=attempt,
                maximum=600,
                full_jitter=True,
            )
            for attempt in range(DURABLE_TASK["max_retries"])
        )
        for _ in range(2000)
    ]
    # Median envelope is half the 420 s nominal; a wide margin keeps this
    # from flaking while still failing if the factor or jitter regresses.
    assert 150 <= statistics.median(envelopes) <= 270
    # A 60 s outage must be survivable in the large majority of retry runs.
    assert sum(e >= 60 for e in envelopes) / len(envelopes) > 0.9


@pytest.mark.unit
def test_durable_tasks_never_retry_a_deterministic_parse_failure():
    """The widened envelope needs ``dont_autoretry_for`` as its counterweight.

    ``autoretry_for=(Exception,)`` retries EVERYTHING, so raising the backoff
    factor to 60 also stretched permanent failures — an empty, image-only or
    unparseable file — from a ~7 s envelope to a median 3.5 min and up to ~7.
    Anything polling ``/api/task_status`` (the wiki-convert and GraphRAG-enable
    modals) reports "pending" for that whole time, and the work re-runs four
    times to fail identically. ``e2e specs/tier-b/upload.spec.ts`` went red on
    exactly this.
    """
    from unittest.mock import MagicMock

    from celery.app.autoretry import add_autoretry_behaviour

    from docsgpt.api.user.tasks import DURABLE_TASK
    from docsgpt.parser.file.base_parser import DocumentParseError

    assert DocumentParseError in DURABLE_TASK["dont_autoretry_for"]

    retried: list[dict] = []

    class _Task:
        max_retries = DURABLE_TASK["max_retries"]

        def __init__(self) -> None:
            self.request = MagicMock()
            self.request.retries = 0

        def run(self):
            raise DocumentParseError("No text could be extracted from this file.")

        def retry(self, **kwargs):
            retried.append(dict(kwargs))
            return RuntimeError("retry-sentinel")

    task = _Task()
    add_autoretry_behaviour(
        task,
        autoretry_for=DURABLE_TASK["autoretry_for"],
        dont_autoretry_for=DURABLE_TASK["dont_autoretry_for"],
        retry_kwargs={"max_retries": DURABLE_TASK["max_retries"]},
        retry_backoff=DURABLE_TASK["retry_backoff"],
    )

    # Propagates unchanged to the poison/failure path instead of being
    # swallowed into a retry.
    with pytest.raises(DocumentParseError):
        task.run()
    assert retried == []


@pytest.mark.unit
def test_every_durable_task_carries_the_parse_failure_guard():
    """Registered tasks, not just the shared dict — a decorator can override it.

    ``store_attachment`` passes a wider tuple through ``durable_task()``; the
    point is that no durable task ends up with a NARROWER one, which is how
    seven of the nine came to retry a permanent parse failure four times.
    """
    from docsgpt.api.user import tasks as user_tasks
    from docsgpt.parser.file.base_parser import DocumentParseError

    durable = (
        "ingest",
        "ingest_remote",
        "reingest_source_task",
        "reembed_wiki_page",
        "convert_source_to_wiki",
        "finish_wiki_agent_move",
        "extract_graph",
        "ingest_connector_task",
        # Not built from DURABLE_TASK, but it autoretries the same way.
        "sync_connector_source",
        "store_attachment",
    )
    for name in durable:
        task = getattr(user_tasks, name)
        assert DocumentParseError in getattr(task, "dont_autoretry_for", ()), name


@pytest.mark.unit
def test_a_sync_whose_workbook_has_no_reader_runs_once(tmp_path, monkeypatch):
    """A missing workbook reader is the same on every attempt, so the sync is not rerun (ledger #90).

    Each rerun walked a whole drive again: about 5.5 hours, three more times.
    """
    import shutil
    import sys
    from pathlib import Path
    from unittest.mock import MagicMock

    from celery.app.autoretry import add_autoretry_behaviour

    from docsgpt.api.user import tasks as user_tasks
    from docsgpt.parser.file.base_parser import DocumentParseError
    from docsgpt.parser.file.bulk import SimpleDirectoryReader
    from docsgpt.parser.file.tabular_parser import ExcelParser

    monkeypatch.setitem(sys.modules, "python_calamine", None)
    fixture = Path(__file__).parent / "parser" / "file" / "fixtures" / "legacy.xls"
    shutil.copy(fixture, tmp_path / "budget.xls")
    registered = user_tasks.sync_connector_source
    attempts: list[int] = []
    retried: list[dict] = []

    class _Task:
        max_retries = registered.max_retries

        def __init__(self) -> None:
            self.request = MagicMock()
            self.request.retries = 0

        def run(self):
            attempts.append(1)
            SimpleDirectoryReader(input_dir=str(tmp_path), file_extractor={".xls": ExcelParser()}).load_data()

        def retry(self, **kwargs):
            retried.append(dict(kwargs))
            return RuntimeError("retry-sentinel")

    task = _Task()
    add_autoretry_behaviour(
        task,
        autoretry_for=registered.autoretry_for,
        dont_autoretry_for=registered.dont_autoretry_for,
        retry_kwargs={"max_retries": registered.max_retries},
        retry_backoff=registered.retry_backoff,
    )

    with pytest.raises(DocumentParseError, match="python-calamine"):
        task.run()
    assert (len(attempts), retried) == (1, [])


@pytest.mark.unit
def test_unparseable_file_raises_the_non_retryable_type():
    """The guard is only reachable if the pipeline raises the right class.

    This used to be a bare ``ValueError``, which ``autoretry_for=(Exception,)``
    swept up regardless of the ``dont_autoretry_for`` tuple.
    """
    from docsgpt.parser.embedding_pipeline import embed_and_store_documents
    from docsgpt.parser.file.base_parser import DocumentParseError

    with pytest.raises(DocumentParseError, match="No text could be extracted"):
        embed_and_store_documents([], "/tmp", "src", None)


@pytest.mark.unit
class TestReclaimIsSkippedForEmbeds:
    """The post-task heap reclaim must not run on the query hot path.

    ``_reclaim_memory_after_task`` exists for the large transient allocations
    docling/torch parsing makes. Query embedding became a Celery task, and a
    full generational collect on a worker holding the ONNX model measured ~86 ms
    against ~8 ms for the embed itself -- a 9x slowdown of the round trip for a
    task that allocates a few kilobytes.
    """

    @staticmethod
    def _collects(task_name):
        from docsgpt.celery_init import _reclaim_memory_after_task

        task = MagicMock()
        task.name = task_name
        with patch("docsgpt.celery_init.gc.collect") as collect, patch(
            "docsgpt.celery_init._trim_native_heap"
        ):
            _reclaim_memory_after_task(task=task, task_id="t", state="SUCCESS")
        return collect.called

    def test_the_embed_task_is_skipped(self):
        assert not self._collects("docsgpt.vectorstore.embeddings_tasks.embed_texts")

    def test_parsing_still_reclaims(self):
        assert self._collects("docsgpt.api.user.tasks.parse_document")

    def test_ingest_still_reclaims(self):
        assert self._collects("docsgpt.api.user.tasks.ingest")

    def test_an_unnamed_sender_still_reclaims(self):
        """Unknown callers keep the old behaviour rather than silently skipping."""
        from docsgpt.celery_init import _reclaim_memory_after_task

        with patch("docsgpt.celery_init.gc.collect") as collect, patch(
            "docsgpt.celery_init._trim_native_heap"
        ):
            _reclaim_memory_after_task(task_id="t", state="SUCCESS")
        assert collect.called

    def test_the_skip_list_names_the_real_task(self):
        """A renamed task must not silently start paying the collect again."""
        from docsgpt.celery_init import _NO_RECLAIM_TASKS
        from docsgpt.vectorstore.embeddings_delegated import EMBED_TASK

        assert EMBED_TASK in _NO_RECLAIM_TASKS


@pytest.mark.unit
class TestStartupHeapIsFrozenBeforeTheFork:
    """Prefork children share the startup heap only while no collection writes to it."""

    @staticmethod
    def _calls(pool, platform="linux", start_method="fork"):
        from docsgpt.celery_init import _share_memory_with_children

        instance = SimpleNamespace(pool=pool, pool_start_method=start_method)
        gc_calls = MagicMock()
        with patch("docsgpt.celery_init.sys.platform", platform), patch("docsgpt.celery_init.gc", gc_calls):
            _share_memory_with_children(instance=instance, sender="celery@test", signal=None, conf=None)
        return [call[0] for call in gc_calls.method_calls]

    @staticmethod
    def _pool(module):
        cls = importlib.import_module(f"celery.concurrency.{module}").TaskPool
        return cls.__new__(cls)

    def test_prefork_collects_then_freezes(self):
        assert self._calls(self._pool("prefork")) == ["collect", "freeze"]

    @pytest.mark.parametrize("module", ["solo", "thread"])
    def test_pools_that_run_tasks_in_the_main_process_do_not(self, module):
        assert self._calls(self._pool(module)) == []

    def test_spawned_children_share_nothing_to_protect(self):
        assert self._calls(self._pool("prefork"), start_method="spawn") == []

    def test_other_platforms_do_not(self):
        assert self._calls(self._pool("prefork"), platform="darwin") == []

    def test_it_listens_to_the_signal_and_celery_still_names_the_start_method(self):
        """Celery only logs a failing handler, so a renamed attribute would silently lose the saving."""
        from celery.signals import celeryd_after_setup

        from docsgpt.celery_init import _share_memory_with_children, celery

        assert _share_memory_with_children in [ref() for _, ref in celeryd_after_setup.receivers]

        worker = celery.WorkController.__new__(celery.WorkController)
        worker.app = celery
        worker.setup_defaults()
        assert worker.pool_start_method == "fork"


@pytest.mark.unit
@pytest.mark.parametrize("given, built_with", [("0", None), ("3", 3)])
def test_a_task_limit_of_zero_is_no_limit(monkeypatch, given, built_with):
    """``celery worker`` reads CELERY_WORKER_MAX_TASKS_PER_CHILD as its own option, and its pool refuses 0.

    Runs Celery's own command line, up to where the worker would build its pool.
    """
    from celery.bin.celery import main
    from celery.signals import worker_init

    from docsgpt import celery_init

    worker_class = celery_init.celery.WorkController
    built = []

    def start_worker(**options):
        worker_class(max_tasks_per_child=options["max_tasks_per_child"])
        return SimpleNamespace(start=lambda: None, exitcode=0)

    monkeypatch.setenv("CELERY_WORKER_MAX_TASKS_PER_CHILD", given)
    monkeypatch.setattr("sys.argv", ["celery", "-A", "docsgpt.celery_init:celery", "worker"])
    monkeypatch.setattr(celery_init.celery, "Worker", start_worker)
    monkeypatch.setattr(
        worker_class.Blueprint, "apply", lambda _, worker, **__: built.append(worker.max_tasks_per_child)
    )
    # Only this handler: the others record that the test process is a worker.
    handler = celery_init._zero_means_no_task_limit
    monkeypatch.setattr(worker_init, "receivers", [entry for entry in worker_init.receivers if entry[1]() is handler])

    with pytest.raises(SystemExit) as exit_info:
        main()

    assert exit_info.value.code == 0
    assert built == [built_with]


@pytest.mark.unit
class TestInWorker:
    """Whether code runs inside a worker must not depend on which thread asks.

    Celery records the executing task on the thread that runs it, so a thread
    that task starts sees no task at all. Code deciding "am I in the worker?"
    from that alone takes the web-process branch there: it dispatches to the
    worker it is running in and blocks on the result, which Celery refuses
    ("Never call result.get() within a task!") or, where joins are allowed,
    waits on a queue only this busy process serves.
    """

    @staticmethod
    def _ask_from_a_new_thread():
        import threading

        from docsgpt.celery_init import in_worker

        seen = []
        thread = threading.Thread(target=lambda: seen.append(in_worker()))
        thread.start()
        thread.join()
        return seen[0]

    def test_false_outside_a_worker(self):
        from docsgpt.celery_init import in_worker

        assert in_worker() is False
        assert self._ask_from_a_new_thread() is False

    def test_true_on_a_thread_started_inside_a_worker(self):
        # Blocking pools (prefork, solo, threads) mark the whole process as one
        # where joining a task would block; ``denied_join_result`` sets exactly
        # that flag.
        from celery.result import denied_join_result

        with denied_join_result():
            assert self._ask_from_a_new_thread() is True

    def test_true_on_any_thread_of_a_non_blocking_pool_worker(self, monkeypatch):
        # eventlet/gevent leave the join flag unset and scope the current task
        # to one greenlet, so only the worker's own startup can say this
        # process is a worker. The lifecycle signal records that for every
        # thread and greenlet in it.
        from celery.signals import worker_init

        monkeypatch.setattr("docsgpt.celery_init._IS_WORKER_PROCESS", False)
        assert self._ask_from_a_new_thread() is False

        worker_init.send(sender=None)

        assert self._ask_from_a_new_thread() is True

    def test_prefork_children_record_it_on_their_own_start(self, monkeypatch):
        from celery.signals import worker_process_init

        monkeypatch.setattr("docsgpt.celery_init._IS_WORKER_PROCESS", False)
        worker_process_init.send(sender=None)

        assert self._ask_from_a_new_thread() is True

    def test_true_on_the_task_thread_of_a_non_blocking_pool(self):
        # eventlet/gevent pools leave the process flag unset; the thread
        # running the task still knows it is in one.
        from unittest.mock import PropertyMock

        from docsgpt.celery_init import celery, in_worker

        with patch.object(
            type(celery), "current_worker_task", new_callable=PropertyMock, return_value=object()
        ):
            assert in_worker() is True


@pytest.mark.unit
def test_a_github_rate_limit_is_not_retried_by_celery():
    """Retrying in 60/120/240 s cannot help before the hour-long reset; the user is told when instead."""
    from docsgpt.api.user import tasks as user_tasks
    from docsgpt.parser.remote.github_loader import GitHubRateLimited

    assert GitHubRateLimited in user_tasks.ingest_remote.dont_autoretry_for


@pytest.mark.unit
def test_a_rejected_connector_sign_in_is_not_retried_by_celery():
    """The account has to be reconnected; a retry would fail the same way."""
    from docsgpt.api.user import tasks as user_tasks
    from docsgpt.parser.connectors.base import ConnectorAuthError

    assert ConnectorAuthError in user_tasks.ingest_connector_task.dont_autoretry_for
    assert ConnectorAuthError in user_tasks.sync_connector_source.dont_autoretry_for

from contextlib import contextmanager
from unittest.mock import ANY, MagicMock, patch

import pytest
from celery import chain
from celery.app.task import Context


@contextmanager
def _patch_decorator_db(conn):
    """Route the decorator's own ``db_session`` / ``db_readonly`` at ``conn``."""

    @contextmanager
    def _yield():
        yield conn

    with patch(
        "docsgpt.api.user.idempotency.db_session", _yield
    ), patch(
        "docsgpt.api.user.idempotency.db_readonly", _yield
    ):
        yield


class TestIngestTask:
    @pytest.mark.unit
    @patch("docsgpt.api.user.tasks.ingest_worker")
    def test_calls_ingest_worker(self, mock_worker):
        from docsgpt.api.user.tasks import ingest

        mock_worker.return_value = {"status": "ok"}

        result = ingest("dir", ["pdf"], "job1", "user1", "/path", "file.pdf")

        mock_worker.assert_called_once_with(
            ANY, "dir", ["pdf"], "job1", "/path", "file.pdf", "user1",
            file_name_map=None, config=None, idempotency_key=None, source_id=None,
        )
        assert result == {"status": "ok"}

    @pytest.mark.unit
    @patch("docsgpt.api.user.tasks.ingest_worker")
    def test_passes_file_name_map(self, mock_worker):
        from docsgpt.api.user.tasks import ingest

        mock_worker.return_value = {"status": "ok"}
        name_map = {"a.pdf": "b.pdf"}

        ingest("dir", ["pdf"], "job1", "user1", "/path", "file.pdf",
               file_name_map=name_map)

        mock_worker.assert_called_once_with(
            ANY, "dir", ["pdf"], "job1", "/path", "file.pdf", "user1",
            file_name_map=name_map, config=None, idempotency_key=None,
            source_id=None,
        )


    @pytest.mark.unit
    @patch("docsgpt.api.user.tasks.ingest_worker")
    def test_passes_the_files_to_copy(self, mock_worker):
        from docsgpt.api.user.tasks import ingest

        mock_worker.return_value = {"status": "ok"}
        copies = [{"from": "inputs/u/attachments/h/a.pdf", "to": "/path/a.pdf"}]

        ingest("dir", ["pdf"], "job1", "user1", "/path", "file.pdf", copy_files=copies)

        assert mock_worker.call_args.kwargs["copy_files"] == copies


class TestIngestRemoteTask:
    @pytest.mark.unit
    @patch("docsgpt.api.user.tasks.remote_worker")
    def test_calls_remote_worker(self, mock_worker):
        from docsgpt.api.user.tasks import ingest_remote

        mock_worker.return_value = {"status": "ok"}

        result = ingest_remote({"url": "http://x"}, "job1", "user1", "web")

        mock_worker.assert_called_once_with(
            ANY, {"url": "http://x"}, "job1", "user1", "web",
            sync_frequency="never",
            config=None, idempotency_key=None, source_id=None, connection_id=None,
        )
        assert result == {"status": "ok"}


class TestReingestSourceTask:
    @pytest.mark.unit
    @patch("docsgpt.worker.reingest_source_worker")
    def test_calls_reingest_worker(self, mock_worker):
        from docsgpt.api.user.tasks import reingest_source_task

        mock_worker.return_value = {"status": "ok"}

        result = reingest_source_task("source123", "user1")

        mock_worker.assert_called_once_with(ANY, "source123", "user1", actor_id=None)
        assert result == {"status": "ok"}

    @pytest.mark.unit
    def test_a_busy_skip_does_not_stick_to_the_source_key(self, pg_conn):
        """The route keys every reingest of a source alike; a busy skip must not replay for 24h."""
        from docsgpt.api.user.tasks import reingest_source_task

        outcomes = [{"status": "skipped", "reason": "busy"}, {"status": "completed"}]
        runs = []

        def _fake_worker(self, source_id, user, actor_id=None):
            runs.append(source_id)
            return outcomes[len(runs) - 1]

        key = "reingest-source:user1:source123"
        with _patch_decorator_db(pg_conn), patch(
            "docsgpt.worker.reingest_source_worker", side_effect=_fake_worker,
        ):
            first = reingest_source_task("source123", "user1", idempotency_key=key)
            second = reingest_source_task("source123", "user1", idempotency_key=key)

        assert first == {"status": "skipped", "reason": "busy"}
        assert second == {"status": "completed"}
        assert len(runs) == 2


class TestConvertSourceToWikiTask:
    @pytest.mark.unit
    @patch("docsgpt.worker.convert_source_to_wiki_worker")
    def test_calls_convert_worker(self, mock_worker):
        from docsgpt.api.user.tasks import convert_source_to_wiki

        mock_worker.return_value = {"status": "converted"}

        result = convert_source_to_wiki("source123", "user1")

        mock_worker.assert_called_once_with(
            ANY, "source123", "user1", actor_id=None, copy_id=None, move_agents=False,
        )
        assert result == {"status": "converted"}

    @pytest.mark.unit
    @patch("docsgpt.worker.convert_source_to_wiki_worker")
    def test_passes_the_copy_id_and_agent_move(self, mock_worker):
        from docsgpt.api.user.tasks import convert_source_to_wiki

        mock_worker.return_value = {"status": "converted"}

        convert_source_to_wiki("source123", "user1", copy_id="c1", move_agents=True)

        mock_worker.assert_called_once_with(
            ANY, "source123", "user1", actor_id=None, copy_id="c1", move_agents=True,
        )


class TestFinishWikiAgentMoveTask:
    @pytest.mark.unit
    @patch("docsgpt.worker.finish_wiki_agent_move_worker")
    def test_calls_the_move_worker(self, mock_worker):
        from docsgpt.api.user.tasks import finish_wiki_agent_move

        mock_worker.return_value = {"agents_moved": 1, "agents_move_pending": False}

        result = finish_wiki_agent_move("copy123", "user1")

        mock_worker.assert_called_once_with("copy123", "user1")
        assert result == {"agents_moved": 1, "agents_move_pending": False}


class TestExtractGraphTask:
    @pytest.mark.unit
    @patch("docsgpt.worker.extract_graph_worker")
    def test_calls_extract_graph_worker(self, mock_worker):
        from docsgpt.api.user.tasks import extract_graph

        mock_worker.return_value = {"nodes": 2, "edges": 1}

        result = extract_graph("source123", "user1")

        mock_worker.assert_called_once_with(ANY, "source123", "user1", chunk_ids=None, sync=False)
        assert result == {"nodes": 2, "edges": 1}

    @pytest.mark.unit
    def test_repeat_with_same_key_short_circuits(self, pg_conn):
        from docsgpt.api.user import tasks

        calls: list[str] = []

        def _fake_worker(self, source_id, user, chunk_ids=None, sync=False):
            calls.append(source_id)
            return {"nodes": 1, "edges": 0}

        with _patch_decorator_db(pg_conn), patch(
            "docsgpt.worker.extract_graph_worker", _fake_worker
        ):
            first = tasks.extract_graph(
                "src-g", "user1", idempotency_key="extract-graph:src-g",
            )
            second = tasks.extract_graph(
                "src-g", "user1", idempotency_key="extract-graph:src-g",
            )

        assert first == second
        assert len(calls) == 1


class TestScheduleSyncsTask:
    @pytest.mark.unit
    @patch("docsgpt.api.user.tasks.sync_worker")
    def test_calls_sync_worker(self, mock_worker):
        from docsgpt.api.user.tasks import schedule_due_syncs

        mock_worker.return_value = {"status": "ok"}

        result = schedule_due_syncs()

        mock_worker.assert_called_once_with(ANY)
        assert result == {"status": "ok"}

    @pytest.mark.unit
    @patch("docsgpt.api.user.tasks.sync_worker")
    def test_the_tick_of_the_release_before_runs_the_same_pass(self, mock_worker):
        """A beat not upgraded yet still sends ``schedule_syncs(frequency)``: not unknown, not every source at once."""
        from docsgpt.api.user.tasks import schedule_syncs

        mock_worker.return_value = {"status": "ok"}

        assert schedule_syncs("weekly") == {"status": "ok"}
        mock_worker.assert_called_once_with(ANY)


class TestSyncSourceTask:
    @pytest.mark.unit
    @patch("docsgpt.api.user.tasks.sync")
    def test_calls_sync(self, mock_sync):
        from docsgpt.api.user.tasks import sync_source

        mock_sync.return_value = {"status": "ok"}

        result = sync_source(
            {"data": 1}, "job1", "user1", "web", "daily", "classic", "doc1"
        )

        mock_sync.assert_called_once_with(
            ANY, {"data": 1}, "job1", "user1", "web", "daily", "classic", "doc1",
            connection_id=None, actor_id=None, notify_skip=True,
        )
        assert result == {"status": "ok"}

    @pytest.mark.unit
    @patch("docsgpt.api.user.tasks.sync")
    def test_passes_the_sources_connection(self, mock_sync):
        from docsgpt.api.user.tasks import sync_source

        sync_source({"data": 1}, "job1", "user1", "s3", "daily", "classic", "doc1", connection_id="c-1")

        assert mock_sync.call_args.kwargs["connection_id"] == "c-1"


# ``retriever`` is no longer sent (a source has none): a message queued before
# the upgrade still carries it, positionally or by keyword, and both run.
SYNC_KWARGS = {
    "source_data": {"data": 1}, "job_name": "job1", "user": "user1", "loader": "web",
    "sync_frequency": "daily", "doc_id": "doc1",
}
SYNC_SHAPES = {
    "without a retriever": ((), SYNC_KWARGS),
    "positional, from before": (({"data": 1}, "job1", "user1", "web", "daily", "classic", "doc1"), {}),
    "by keyword, from before": ((), {**SYNC_KWARGS, "retriever": "classic"}),
    "a scheduled one from before": ((), {**SYNC_KWARGS, "retriever": None}),
}


@pytest.mark.unit
class TestSyncSourceMessageShapes:
    @pytest.mark.parametrize("args, kwargs", SYNC_SHAPES.values(), ids=SYNC_SHAPES.keys())
    def test_a_queued_sync_runs_with_or_without_a_retriever(self, args, kwargs):
        from docsgpt.api.user.tasks import sync_source

        with patch("docsgpt.api.user.tasks.sync", return_value={"status": "ok"}) as run:
            assert sync_source.run(*args, **kwargs) == {"status": "ok"}

        # ``sync`` takes it positionally: the source and the rest land in their places.
        assert run.call_args.args[1:6] == ({"data": 1}, "job1", "user1", "web", "daily")
        assert run.call_args.args[7] == "doc1"

    @pytest.mark.parametrize("send", [
        lambda task, args, kwargs: task.delay(*args, **kwargs),
        lambda task, args, kwargs: task.apply_async(args=args, kwargs=kwargs),
        lambda task, args, kwargs: task.signature(args, kwargs).apply_async(),
        lambda task, args, kwargs: task.s(*args, **kwargs).delay(),
        lambda task, args, kwargs: chain(task.si(*args, **kwargs)).apply_async(),
        # A task over the per-user ingest cap is published again from its own request.
        lambda task, args, kwargs: task.signature_from_request(
            Context(args=args, kwargs=kwargs, delivery_info={}), countdown=5,
        ).apply_async(),
    ], ids=["delay", "apply_async", "signature", "s", "chain", "requeue"])
    @pytest.mark.parametrize("args, kwargs", SYNC_SHAPES.values(), ids=SYNC_SHAPES.keys())
    def test_every_way_of_queueing_it_reaches_the_worker(self, send, args, kwargs):
        from docsgpt.api.user.tasks import sync_source

        with patch.object(sync_source.app, "send_task") as publish:
            send(sync_source, args, kwargs)
        [(name, sent_args, sent_kwargs, *_rest)] = [call.args for call in publish.call_args_list]
        assert name == sync_source.name

        with patch("docsgpt.api.user.tasks.sync", return_value={"status": "ok"}) as run:
            sync_source.run(*(sent_args or ()), **(sent_kwargs or {}))
        assert run.call_args.args[7] == "doc1"

    @pytest.mark.parametrize("args, kwargs", SYNC_SHAPES.values(), ids=SYNC_SHAPES.keys())
    def test_a_resumed_sync_is_stored_and_runs_again(self, args, kwargs):
        from docsgpt.api.user.tasks import sync_source
        from docsgpt.parser.ingest_resume import dispatch_of

        task = MagicMock(run=sync_source.run)
        task.request.task = sync_source.name
        task.request.args, task.request.kwargs = list(args), dict(kwargs)

        dispatch = dispatch_of(task, "doc1")

        with patch("docsgpt.api.user.tasks.sync", return_value={"status": "ok"}) as run:
            sync_source.run(**dispatch["kwargs"])
        assert run.call_args.args[7] == "doc1"


EDITOR = "editor-1"


@pytest.mark.unit
@pytest.mark.parametrize("task_name, target, args, kwargs", [
    ("website_pages", "docsgpt.worker.website_pages_worker", ("src", "u1", "add"),
     {"urls": ["https://x.io/a"], "actor_id": EDITOR}),
    ("website_pages", "docsgpt.worker.website_pages_worker", ("src", "u1", "refresh"),
     {"file_path": "a.md", "url": "https://x.io/a"}),
    ("website_pages", "docsgpt.worker.website_pages_worker", ("src", "u1", "remove"),
     {"pages": [{"path": "a.md", "url": "https://x.io/a"}]}),
    ("reingest_source_task", "docsgpt.worker.reingest_source_worker", ("src", "u1"), {"actor_id": EDITOR}),
    ("sync_source", "docsgpt.api.user.tasks.sync", ({}, "Docs", "u1", "website", "never", "classic", "src"),
     {"actor_id": EDITOR}),
    ("ingest_connector_task", "docsgpt.worker.ingest_connector", ("job", "u1", "google_drive"),
     {"actor_id": EDITOR}),
    ("ingest_connector_task", "docsgpt.worker.ingest_connector", ("job", "u1", "google_drive"),
     {"sync_frequency": "weekly"}),
])
def test_a_task_passes_its_keywords_to_the_worker(task_name, target, args, kwargs):
    from docsgpt.api.user import tasks

    with patch(target, return_value={"status": "ok"}) as run:
        getattr(tasks, task_name).run(*args, **kwargs)

    assert {key: run.call_args.kwargs[key] for key in kwargs} == kwargs


class TestStoreAttachmentTask:
    @pytest.mark.unit
    @patch("docsgpt.api.user.tasks.attachment_worker")
    def test_calls_attachment_worker(self, mock_worker):
        from docsgpt.api.user.tasks import store_attachment

        mock_worker.return_value = {"status": "ok"}

        result = store_attachment({"file": "info"}, "user1")

        mock_worker.assert_called_once_with(ANY, {"file": "info"}, "user1")
        assert result == {"status": "ok"}

    @pytest.mark.unit
    def test_data_errors_are_not_autoretried(self):
        # A DataError is deterministic (poison payload) — retrying it five
        # times just multiplies log noise for the same terminal failure.
        from sqlalchemy.exc import DataError

        from docsgpt.api.user.tasks import store_attachment

        assert DataError in getattr(store_attachment, "dont_autoretry_for", ())


class TestProcessAgentWebhookTask:
    @pytest.mark.unit
    @patch("docsgpt.api.user.tasks.agent_webhook_worker")
    def test_calls_agent_webhook_worker(self, mock_worker):
        from docsgpt.api.user.tasks import process_agent_webhook

        mock_worker.return_value = {"status": "ok"}

        result = process_agent_webhook("agent123", {"event": "test"})

        mock_worker.assert_called_once_with(ANY, "agent123", {"event": "test"})
        assert result == {"status": "ok"}

    @pytest.mark.unit
    def test_time_limits_follow_webhook_run_timeout(self):
        from docsgpt.api.user.tasks import process_agent_webhook
        from docsgpt.core.settings import settings

        assert process_agent_webhook.soft_time_limit == max(30, settings.WEBHOOK_RUN_TIMEOUT)
        assert process_agent_webhook.time_limit == process_agent_webhook.soft_time_limit + 60

    @pytest.mark.unit
    def test_run_is_never_retried(self):
        """A webhook run has side effects, so a failure must not re-run the agent."""
        from docsgpt.api.user.tasks import process_agent_webhook

        assert process_agent_webhook.acks_late is True
        assert not getattr(process_agent_webhook, "autoretry_for", None)
        assert process_agent_webhook.max_retries == 0


class TestIngestConnectorTask:
    @pytest.mark.unit
    @patch("docsgpt.worker.ingest_connector")
    def test_calls_ingest_connector_defaults(self, mock_worker):
        from docsgpt.api.user.tasks import ingest_connector_task

        mock_worker.return_value = {"status": "ok"}

        result = ingest_connector_task("job1", "user1", "gdrive")

        mock_worker.assert_called_once_with(
            ANY,
            "job1",
            "user1",
            "gdrive",
            session_token=None,
            connection_id=None,
            file_ids=None,
            folder_ids=None,
            recursive=True,
            retriever="classic",
            operation_mode="upload",
            doc_id=None,
            sync_frequency="never",
            config=None,
            idempotency_key=None,
            source_id=None,
            actor_id=None,
        )
        assert result == {"status": "ok"}

    @pytest.mark.unit
    @patch("docsgpt.worker.ingest_connector")
    def test_calls_ingest_connector_custom(self, mock_worker):
        from docsgpt.api.user.tasks import ingest_connector_task

        mock_worker.return_value = {"status": "ok"}

        result = ingest_connector_task(
            "job1",
            "user1",
            "sharepoint",
            session_token="tok",
            connection_id=None,
            file_ids=["f1"],
            folder_ids=["d1"],
            recursive=False,
            retriever="duckdb",
            operation_mode="sync",
            doc_id="doc1",
            sync_frequency="daily",
        )

        mock_worker.assert_called_once_with(
            ANY,
            "job1",
            "user1",
            "sharepoint",
            session_token="tok",
            connection_id=None,
            file_ids=["f1"],
            folder_ids=["d1"],
            recursive=False,
            retriever="duckdb",
            operation_mode="sync",
            doc_id="doc1",
            sync_frequency="daily",
            config=None,
            idempotency_key=None,
            source_id=None,
            actor_id=None,
            # A sync someone asked for retries every file the last one couldn't read.
            retry_failed=True,
        )
        assert result == {"status": "ok"}


class TestMcpOauthTask:
    @pytest.mark.unit
    @patch("docsgpt.api.user.tasks.mcp_oauth")
    def test_calls_mcp_oauth(self, mock_worker):
        from docsgpt.api.user.tasks import mcp_oauth_task

        mock_worker.return_value = {"url": "http://auth"}

        result = mcp_oauth_task({"server": "mcp"}, "user1")

        mock_worker.assert_called_once_with(ANY, {"server": "mcp"}, "user1", None)
        assert result == {"url": "http://auth"}


class TestParseDocumentTask:
    """parse_document runs on the parsing queue under a bounded time limit."""

    @pytest.mark.unit
    @patch("docsgpt.api.user.tasks.parse_document_worker")
    def test_calls_parse_document_worker(self, mock_worker):
        from docsgpt.api.user.tasks import parse_document

        mock_worker.return_value = {"status": "ok", "content": "hi"}

        result = parse_document(
            "art-1", {"conversation_id": "c1"}, "user1", {"output": "markdown"},
        )

        mock_worker.assert_called_once_with(
            ANY, "art-1", {"conversation_id": "c1"}, "user1",
            {"output": "markdown"},
        )
        assert result == {"status": "ok", "content": "hi"}

    @pytest.mark.unit
    @patch("docsgpt.api.user.tasks.parse_document_worker")
    def test_soft_time_limit_returns_clean_error(self, mock_worker):
        from celery.exceptions import SoftTimeLimitExceeded

        from docsgpt.api.user.tasks import parse_document

        mock_worker.side_effect = SoftTimeLimitExceeded("parse")

        # The task must swallow the soft-limit signal and return the worker's
        # clean error shape so the parsing-worker slot frees instead of crashing.
        result = parse_document("art-1", {"conversation_id": "c1"}, "user1")

        assert result["status"] == "error"
        assert "timed out" in result["error"]

    @pytest.mark.unit
    def test_time_limits_derived_from_document_parse_timeout(self):
        from docsgpt.api.user.tasks import parse_document
        from docsgpt.core.settings import settings

        assert parse_document.soft_time_limit == settings.DOCUMENT_PARSE_TIMEOUT
        assert parse_document.time_limit == settings.DOCUMENT_PARSE_TIMEOUT + 30
        # Hard limit must exceed the soft limit so the handler can unwind first.
        assert parse_document.time_limit > parse_document.soft_time_limit


class TestDurableTaskRetryPolicy:
    """The long-running tasks share a uniform retry policy."""

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "task_name",
        [
            "ingest",
            "ingest_remote",
            "reingest_source_task",
            "store_attachment",
            "ingest_connector_task",
            "reembed_wiki_page",
            "convert_source_to_wiki",
            "finish_wiki_agent_move",
            "extract_graph",
        ],
    )
    def test_task_has_retry_config(self, task_name):
        import docsgpt.api.user.tasks as tasks_module

        task = getattr(tasks_module, task_name)
        assert task.acks_late is True
        assert Exception in task.autoretry_for
        assert task.retry_backoff == 60
        assert task.max_retries == 3
        # ``retry_kwargs`` is deliberately unset: celery mutates that dict in
        # place on every retry, so sharing one across the decorators would
        # race. See the DURABLE_TASK comment in docsgpt/api/user/tasks.py.
        assert not getattr(task, "retry_kwargs", None)

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "task_name",
        [
            "schedule_due_syncs",
            "schedule_syncs",
            "sync_source",
            "mcp_oauth_task",
            "cleanup_pending_tool_state",
            "reconciliation_task",
            "version_check_task",
            "cleanup_orphan_memories",
        ],
    )
    def test_short_periodic_tasks_have_no_retry_config(self, task_name):
        import docsgpt.api.user.tasks as tasks_module

        task = getattr(tasks_module, task_name)
        assert not getattr(task, "autoretry_for", None)

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "error_kind, retried",
        [("transient", True), ("permanent", False)],
    )
    def test_transient_parse_error_is_retried_but_permanent_is_not(self, error_kind, retried):
        """A transient parse failure retries; a deterministic one fails once."""
        from celery.exceptions import Retry

        from docsgpt.api.user.tasks import finish_wiki_agent_move
        from docsgpt.parser.file.base_parser import DocumentParseError, TransientParseError

        error = (
            TransientParseError("503 from the OCR endpoint")
            if error_kind == "transient"
            else DocumentParseError("the file has no parseable text")
        )

        # Eager ``apply`` drives the retry synchronously to ``max_retries`` and then
        # re-raises the original error, so stub ``retry`` to observe whether the
        # transient path asks for a retry while the permanent path never does.
        with patch("docsgpt.worker.finish_wiki_agent_move_worker", side_effect=error), patch.object(
            finish_wiki_agent_move, "retry", side_effect=Retry()
        ) as mock_retry:
            if retried:
                with pytest.raises(Retry):
                    finish_wiki_agent_move.apply(args=("copy-1", "user-1"), throw=True)
                mock_retry.assert_called_once()
                assert mock_retry.call_args.kwargs["exc"] is error
            else:
                with pytest.raises(DocumentParseError):
                    finish_wiki_agent_move.apply(args=("copy-1", "user-1"), throw=True)
                mock_retry.assert_not_called()


class TestFinalAttemptForTransientRetry:
    """``_is_final_attempt`` agrees with the ``_DurableTask`` transient retry."""

    @staticmethod
    def _task(retries, max_retries=3, durable=True):
        from types import SimpleNamespace

        from docsgpt.parser.file.base_parser import DocumentParseError

        return SimpleNamespace(
            _retries_transient_parse_error=durable,
            dont_autoretry_for=(DocumentParseError,),
            max_retries=max_retries,
            request=SimpleNamespace(retries=retries),
        )

    @pytest.mark.unit
    def test_transient_before_the_last_retry_is_not_final(self):
        from docsgpt.parser.file.base_parser import TransientParseError
        from docsgpt.worker import _is_final_attempt

        assert _is_final_attempt(self._task(0), TransientParseError("503")) is False
        assert _is_final_attempt(self._task(2), TransientParseError("503")) is False

    @pytest.mark.unit
    def test_transient_with_retries_spent_is_final(self):
        from docsgpt.parser.file.base_parser import TransientParseError
        from docsgpt.worker import _is_final_attempt

        assert _is_final_attempt(self._task(3), TransientParseError("503")) is True

    @pytest.mark.unit
    def test_permanent_error_is_final(self):
        from docsgpt.parser.file.base_parser import DocumentParseError
        from docsgpt.worker import _is_final_attempt

        assert _is_final_attempt(self._task(0), DocumentParseError("no text")) is True

    @pytest.mark.unit
    def test_transient_without_the_durable_base_is_final(self):
        from docsgpt.parser.file.base_parser import TransientParseError
        from docsgpt.worker import _is_final_attempt

        # Falls back to dont_autoretry_for (the DocumentParseError base): not retried.
        assert _is_final_attempt(self._task(0, durable=False), TransientParseError("503")) is True

    @pytest.mark.unit
    def test_archive_member_reraises_a_transient_error_before_recording(self):
        from docsgpt.parser.file.base_parser import TransientParseError
        from docsgpt.worker import archive_member_worker

        member = {"filename": "x.pdf", "attachment_id": "a1", "path": "/tmp/x.pdf", "metadata": {}}
        with patch(
            "docsgpt.worker._single_attachment_worker", side_effect=TransientParseError("503")
        ), patch("docsgpt.worker._record_archive_member_outcome") as record:
            with pytest.raises(TransientParseError):
                archive_member_worker(self._task(0), member, "u1")
            record.assert_not_called()

    @pytest.mark.unit
    def test_connector_failure_is_not_counted_while_retries_remain(self):
        from docsgpt.parser.file.base_parser import TransientParseError
        from docsgpt.worker import _record_sync_failure

        with patch("docsgpt.worker.db_session") as db:
            _record_sync_failure(
                self._task(0), {"id": "s1"}, "u1", TransientParseError("503"), None, final=False,
            )
            db.assert_not_called()

    @pytest.mark.unit
    def test_archive_member_records_one_failure_only_when_retries_are_spent(self):
        from docsgpt.parser.file.base_parser import TransientParseError
        from docsgpt.worker import archive_member_worker

        member = {"filename": "x.pdf", "attachment_id": "a1", "path": "/tmp/x.pdf", "metadata": {}}
        recorded = []
        with patch(
            "docsgpt.worker._single_attachment_worker", side_effect=TransientParseError("503")
        ), patch(
            "docsgpt.worker._record_archive_member_outcome",
            side_effect=lambda user, info, outcome: recorded.append((user, info, outcome)),
        ):
            for retries in range(3):
                with pytest.raises(TransientParseError):
                    archive_member_worker(self._task(retries), member, "u1")
                assert recorded == []
            outcome = archive_member_worker(self._task(3), member, "u1")

        assert len(recorded) == 1
        user, info, recorded_outcome = recorded[0]
        assert user == "u1"
        assert info is member
        assert recorded_outcome["status"] == "failed"
        assert isinstance(recorded_outcome["reason"], str) and recorded_outcome["reason"]
        assert outcome == {"attachment_id": "a1", **recorded_outcome}

    @pytest.mark.unit
    def test_connector_sync_records_one_failure_only_when_retries_are_spent(self, monkeypatch):
        from contextlib import contextmanager
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        from docsgpt import worker
        from docsgpt.parser.file.base_parser import TransientParseError

        state = {"metadata": {}, "writes": [], "notices": []}

        def _row(user):
            return {
                "id": "s1",
                "user_id": user,
                "name": "Docs",
                "config": None,
                "metadata": dict(state["metadata"]),
                "remote_data": {},
            }

        class _SourcesRepository:
            def __init__(self, conn):
                pass

            def get_any(self, source_id, user):
                return _row(user)

            def get_for_update(self, source_id, user):
                return _row(user)

            def set_metadata_key(self, source_id, owner, key, value):
                state["metadata"][key] = value
                state["writes"].append((source_id, owner, key, value))

        @contextmanager
        def _yield_conn():
            yield MagicMock(name="conn")

        @contextmanager
        def _no_lock(*args, **kwargs):
            yield

        def _run(row):
            raise TransientParseError("503 from the connector")

        monkeypatch.setattr(worker, "source_index_lock", _no_lock)
        monkeypatch.setattr(worker, "db_readonly", _yield_conn)
        monkeypatch.setattr(worker, "db_session", _yield_conn)
        monkeypatch.setattr(worker, "SourcesRepository", _SourcesRepository)
        monkeypatch.setattr(worker, "begin_catalog_write", lambda doc_id: None)
        monkeypatch.setattr(worker, "end_catalog_write", lambda doc_id: None)
        monkeypatch.setattr(worker.source_store, "can_write", lambda row, rebuild=None: True)
        monkeypatch.setattr(worker.sync_health, "send_notice", lambda notice: state["notices"].append(notice))

        for retries in range(3):
            task = SimpleNamespace(
                _retries_transient_parse_error=True,
                autoretry_for=(Exception,),
                dont_autoretry_for=(worker.DocumentParseError,),
                max_retries=3,
                request=SimpleNamespace(retries=retries),
            )
            with pytest.raises(TransientParseError):
                worker._run_locked_sync(task, "u1", "s1", "Docs", "connector", _run)
            assert state["writes"] == []

        task = SimpleNamespace(
            _retries_transient_parse_error=True,
            autoretry_for=(Exception,),
            dont_autoretry_for=(worker.DocumentParseError,),
            max_retries=3,
            request=SimpleNamespace(retries=3),
        )
        with pytest.raises(TransientParseError):
            worker._run_locked_sync(task, "u1", "s1", "Docs", "connector", _run)

        assert len(state["writes"]) == 1
        source_id, owner, key, failures = state["writes"][0]
        assert (source_id, owner, key) == ("s1", "u1", "sync_failures")
        assert failures["count"] == 1
        assert state["notices"] == []


class TestTransientRetryGatesInWorkers:
    """Worker failure paths leave a transient retry open instead of closing it as final."""

    @staticmethod
    def _task(retries, max_retries=3, durable=True):
        from types import SimpleNamespace

        from docsgpt.parser.file.base_parser import DocumentParseError

        return SimpleNamespace(
            _retries_transient_parse_error=durable,
            autoretry_for=(Exception,),
            dont_autoretry_for=(DocumentParseError,),
            max_retries=max_retries,
            request=SimpleNamespace(retries=retries),
            update_state=lambda **kwargs: None,
        )

    @pytest.mark.unit
    def test_celery_will_retry_for_a_transient_parse_error_with_attempts_left(self):
        from docsgpt.parser.file.base_parser import TransientParseError
        from docsgpt.worker import _celery_will_retry

        assert _celery_will_retry(self._task(0), TransientParseError("503")) is True
        assert _celery_will_retry(self._task(2), TransientParseError("503")) is True

    @pytest.mark.unit
    def test_celery_will_retry_is_false_for_spent_or_permanent_errors(self):
        from docsgpt.parser.file.base_parser import DocumentParseError, TransientParseError
        from docsgpt.worker import _celery_will_retry

        assert _celery_will_retry(self._task(3), TransientParseError("503")) is False
        assert _celery_will_retry(self._task(0), DocumentParseError("no text")) is False

    @staticmethod
    def _run_reingest(monkeypatch, retries):
        import os
        import sys
        import types
        from contextlib import contextmanager
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        from docsgpt import worker
        from docsgpt.parser.file.base_parser import DocumentParseError, TransientParseError

        published = []
        progress_failed = []
        chunk_ids_by_path = MagicMock(name="chunk_ids_by_path")
        delete_chunk_ids = MagicMock(name="delete_chunk_ids")

        source = {
            "id": "src-1",
            "name": "doc-set",
            "file_path": "inputs/alice/doc-set",
            "directory_structure": {
                "notes.md": {
                    "type": "text/markdown",
                    "size_bytes": 8,
                    "sha256": "old-hash",
                    "token_count": 2,
                }
            },
            "config": None,
            "metadata": {},
        }

        class _SourcesRepository:
            def __init__(self, conn):
                pass

            def get_any(self, source_id, user):
                return dict(source)

            def get_for_update(self, source_id, user):
                return dict(source)

            def update(self, *args, **kwargs):
                pass

            def set_metadata_key(self, *args, **kwargs):
                pass

            def clear_sync_indexed(self, *args, **kwargs):
                pass

        class _IngestChunkProgressRepository:
            def __init__(self, conn):
                pass

            def mark_failed(self, source_id):
                progress_failed.append(source_id)

        @contextmanager
        def _yield_conn():
            yield MagicMock(name="conn")

        class _TransientReader:
            directory_structure = {
                "notes.md": {
                    "type": "text/markdown",
                    "size_bytes": 8,
                    "sha256": "new-hash",
                    "token_count": 2,
                }
            }
            file_token_counts = {"notes.md": 2}
            failed_files = []

            def __init__(self, *args, **kwargs):
                pass

            def scan_directory(self):
                return None

            def load_data(self):
                raise TransientParseError("503 from the parse endpoint")

        def _write_notes(storage, source_file_path, temp_dir):
            with open(os.path.join(temp_dir, "notes.md"), "w", encoding="utf-8") as fh:
                fh.write("new body")
            return True

        @contextmanager
        def _no_lock(source_id):
            yield

        @contextmanager
        def _ocr_none(*args, **kwargs):
            yield None

        reembed_stub = types.ModuleType("docsgpt.scripts.reembed")
        reembed_stub.ReembedError = type("ReembedError", (Exception,), {})
        monkeypatch.setitem(sys.modules, "docsgpt.scripts.reembed", reembed_stub)

        task = SimpleNamespace(
            _retries_transient_parse_error=True,
            autoretry_for=(Exception,),
            dont_autoretry_for=(DocumentParseError,),
            max_retries=3,
            request=SimpleNamespace(retries=retries),
            update_state=lambda **kwargs: None,
        )

        monkeypatch.setattr(worker, "db_readonly", _yield_conn)
        monkeypatch.setattr(worker, "db_session", _yield_conn)
        monkeypatch.setattr(worker, "SourcesRepository", _SourcesRepository)
        monkeypatch.setattr(worker, "source_index_lock", _no_lock)
        monkeypatch.setattr(worker, "_reembed_for_current_model", lambda source, user: 0)
        monkeypatch.setattr(worker, "_mark_ingest_running", lambda user, actor_id, queued: None)
        monkeypatch.setattr(worker, "StorageCreator", SimpleNamespace(get_storage=lambda: MagicMock()))
        monkeypatch.setattr(worker, "_download_source_files_to_dir", _write_notes)
        monkeypatch.setattr(worker, "SimpleDirectoryReader", _TransientReader)
        monkeypatch.setattr(worker, "begin_catalog_write", lambda source_id: None)
        monkeypatch.setattr(
            "docsgpt.vectorstore.vector_creator.VectorCreator",
            SimpleNamespace(create_vectorstore=lambda *args, **kwargs: MagicMock()),
        )
        monkeypatch.setattr(worker, "upload_original_paths", lambda *args, **kwargs: {})
        monkeypatch.setattr(worker, "_previous_upload_paths", lambda *args, **kwargs: {})
        monkeypatch.setattr(worker, "note_original_paths", lambda *args, **kwargs: None)
        monkeypatch.setattr(worker, "_ocr_billed", _ocr_none)
        monkeypatch.setattr(worker, "IngestChunkProgressRepository", _IngestChunkProgressRepository)
        monkeypatch.setattr(
            worker,
            "_publish_source_event",
            lambda user, actor_id, event_type, payload, **kwargs: published.append((event_type, payload)),
        )
        monkeypatch.setattr(worker.incremental, "chunk_ids_by_path", chunk_ids_by_path)
        monkeypatch.setattr(worker.incremental, "delete_chunk_ids", delete_chunk_ids)

        with pytest.raises(TransientParseError):
            worker.reingest_source_worker(task, "src-1", "alice")

        return published, progress_failed, chunk_ids_by_path, delete_chunk_ids

    @pytest.mark.unit
    def test_reingest_reraises_transient_and_keeps_the_old_chunks(self, monkeypatch):
        published, progress_failed, chunk_ids_by_path, delete_chunk_ids = self._run_reingest(monkeypatch, retries=0)

        assert "source.ingest.failed" not in [kind for kind, _ in published]
        assert progress_failed == []
        chunk_ids_by_path.assert_not_called()
        delete_chunk_ids.assert_not_called()

    @pytest.mark.unit
    def test_reingest_publishes_the_failure_once_retries_are_spent(self, monkeypatch):
        published, progress_failed, _, _ = self._run_reingest(monkeypatch, retries=3)

        failed = [payload for kind, payload in published if kind == "source.ingest.failed"]
        assert len(failed) == 1
        assert failed[0]["source_id"] == "src-1"
        assert progress_failed == ["src-1"]


class TestProcessAgentWebhookIdempotency:
    """Wrapper short-circuits a second call with the same key on the durable webhook task."""

    @pytest.mark.unit
    def test_repeat_with_same_key_short_circuits(self, pg_conn):
        from docsgpt.api.user.tasks import process_agent_webhook

        worker_calls = []

        def _fake_worker(self, agent_id, payload):
            worker_calls.append((agent_id, payload))
            return {"status": "success", "result": {"answer": "ok"}}

        with _patch_decorator_db(pg_conn), patch(
            "docsgpt.api.user.tasks.agent_webhook_worker",
            side_effect=_fake_worker,
        ):
            first = process_agent_webhook(
                "agent", {"event": "x"}, idempotency_key="dur-k1",
            )
            second = process_agent_webhook(
                "agent", {"event": "x"}, idempotency_key="dur-k1",
            )

        assert first == {"status": "success", "result": {"answer": "ok"}}
        assert second == first
        assert len(worker_calls) == 1


class TestCleanupPendingToolState:
    """Janitor reverts stale 'resuming' rows and deletes TTL-expired rows."""

    @pytest.mark.unit
    def test_reverts_stale_and_deletes_expired(self, pg_conn):
        from sqlalchemy import text as _text

        from docsgpt.api.user.tasks import cleanup_pending_tool_state
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )
        from docsgpt.storage.db.repositories.pending_tool_state import (
            PendingToolStateRepository,
        )

        repo = PendingToolStateRepository(pg_conn)

        def _sample() -> dict:
            return {
                "messages": [],
                "pending_tool_calls": [],
                "tools_dict": {},
                "tool_schemas": [],
                "agent_config": {},
            }

        # Pending and fresh — should be left alone.
        c1 = ConversationsRepository(pg_conn).create("u", "fresh-pending")
        repo.save_state(c1["id"], "u", **_sample())

        # Pending but already expired — should be deleted.
        c2 = ConversationsRepository(pg_conn).create("u", "expired-pending")
        expired_state = _sample()
        expired_state["agent_config"] = {
            "reserved_message_id": "22222222-2222-2222-2222-222222222222"
        }
        repo.save_state(c2["id"], "u", **expired_state, ttl_seconds=0)

        # Resuming within grace — should stay 'resuming'.
        c3 = ConversationsRepository(pg_conn).create("u", "fresh-resuming")
        repo.save_state(c3["id"], "u", **_sample())
        repo.mark_resuming(c3["id"], "u")

        # Resuming past grace — should revert to 'pending'.
        c4 = ConversationsRepository(pg_conn).create("u", "stale-resuming")
        repo.save_state(c4["id"], "u", **_sample())
        repo.mark_resuming(c4["id"], "u")
        pg_conn.execute(
            _text(
                "UPDATE pending_tool_state "
                "SET resumed_at = clock_timestamp() "
                "             - make_interval(secs => 660) "
                "WHERE conversation_id = CAST(:conv_id AS uuid)"
            ),
            {"conv_id": c4["id"]},
        )

        from contextlib import contextmanager

        @contextmanager
        def _fake_begin():
            yield pg_conn

        fake_engine = MagicMock()
        fake_engine.begin = _fake_begin

        with patch(
            "docsgpt.storage.db.engine.get_engine",
            return_value=fake_engine,
        ), patch(
            "docsgpt.api.answer.services.continuation_service.retire_paused_message",
        ) as retire_expired:
            result = cleanup_pending_tool_state.run()

        assert result["reverted"] == 1
        assert result["deleted"] == 1
        retire_expired.assert_called_once()
        retired_row = retire_expired.call_args.args[1]
        assert retired_row["agent_config"]["reserved_message_id"] == (
            "22222222-2222-2222-2222-222222222222"
        )
        assert retire_expired.call_args.args[2] == "expired"

        # Final state assertions.
        assert repo.load_state(c1["id"], "u")["status"] == "pending"
        assert repo.load_state(c2["id"], "u") is None
        assert repo.load_state(c3["id"], "u") is None
        assert repo.load_state_any(c3["id"], "u")["status"] == "resuming"
        c4_row = repo.load_state(c4["id"], "u")
        assert c4_row["status"] == "pending"
        assert c4_row["resumed_at"] is None

    @pytest.mark.unit
    def test_an_expired_pause_keeps_its_calls_and_says_it_expired(self, pg_conn):
        """The turn that waited out its approval is finalized with what it did, not failed."""
        from contextlib import contextmanager

        from sqlalchemy import text as _text

        from docsgpt.api.user.tasks import cleanup_pending_tool_state
        from tests.api.answer.services.test_abandoned_pause_pg import USER, _paused_turn

        turn = _paused_turn(pg_conn)
        pg_conn.execute(
            _text(
                "UPDATE pending_tool_state SET expires_at = clock_timestamp() - interval '1 second' "
                "WHERE conversation_id = CAST(:c AS uuid)"
            ),
            {"c": turn["conversation_id"]},
        )

        @contextmanager
        def _fake_begin():
            yield pg_conn

        fake_engine = MagicMock()
        fake_engine.begin = _fake_begin
        published = []
        with patch("docsgpt.storage.db.engine.get_engine", return_value=fake_engine), patch(
            "docsgpt.events.publisher.publish_user_event",
            side_effect=lambda *a, **kw: published.append((a, kw)),
        ), patch("docsgpt.monitors.secret_refs.exposed_values", return_value={}):
            result = cleanup_pending_tool_state.run()

        assert result["deleted"] == 1
        row = pg_conn.execute(
            _text("SELECT status, tool_calls FROM conversation_messages WHERE id = CAST(:id AS uuid)"),
            {"id": turn["message_id"]},
        ).fetchone()
        assert row.status == "complete"
        assert [c["call_id"] for c in row.tool_calls] == ["call-1", "call-2", "call-3", "call-4", "call-5"]
        assert row.tool_calls[-1]["not_run"] == "expired"
        ((user, kind, payload), _) = published[0]
        assert (user, kind) == (USER, "tool.approval.cleared")
        assert payload == {
            "conversation_id": turn["conversation_id"],
            "message_id": turn["message_id"],
            "reason": "expired",
        }

    @pytest.mark.unit
    def test_a_live_resumed_turn_outlives_its_deadline_until_its_heartbeat_stops(self, pg_conn):
        """A resume that never accepts decisions (widget, API key, client tools) may stream past both the
        ten-minute grace and the pause's deadline; the sweep retires it only once its stream is gone."""
        from contextlib import contextmanager

        from sqlalchemy import text as _text

        from docsgpt.api.user.tasks import cleanup_pending_tool_state
        from docsgpt.storage.db.repositories.pending_tool_state import PendingToolStateRepository
        from tests.api.answer.services.test_abandoned_pause_pg import USER, _paused_turn

        turn = _paused_turn(pg_conn)
        repo = PendingToolStateRepository(pg_conn)
        assert repo.mark_resuming(turn["conversation_id"], USER)
        pg_conn.execute(
            _text(
                "UPDATE pending_tool_state SET resumed_at = clock_timestamp() - interval '11 minutes', "
                "expires_at = clock_timestamp() - interval '1 second' WHERE conversation_id = CAST(:c AS uuid)"
            ),
            {"c": turn["conversation_id"]},
        )

        def heartbeat(secs_ago: int) -> None:
            pg_conn.execute(
                _text(
                    "UPDATE conversation_messages SET message_metadata = COALESCE(message_metadata, '{}'::jsonb) "
                    "|| jsonb_build_object('last_heartbeat_at', "
                    "to_jsonb(clock_timestamp() - make_interval(secs => :secs))) WHERE id = CAST(:id AS uuid)"
                ),
                {"id": turn["message_id"], "secs": secs_ago},
            )

        def status() -> str:
            return pg_conn.execute(
                _text("SELECT status FROM conversation_messages WHERE id = CAST(:id AS uuid)"),
                {"id": turn["message_id"]},
            ).scalar_one()

        @contextmanager
        def _fake_begin():
            yield pg_conn

        fake_engine = MagicMock()
        fake_engine.begin = _fake_begin
        with patch("docsgpt.storage.db.engine.get_engine", return_value=fake_engine), patch(
            "docsgpt.events.publisher.publish_user_event"
        ), patch("docsgpt.background.wake.schedule_pending"), patch(
            "docsgpt.monitors.secret_refs.exposed_values", return_value={}
        ):
            heartbeat(30)
            assert cleanup_pending_tool_state.run() == {"deleted": 0, "reverted": 0}
            assert repo.load_state_any(turn["conversation_id"], USER)["status"] == "resuming"
            assert status() == "streaming"

            heartbeat(660)
            assert cleanup_pending_tool_state.run() == {"deleted": 1, "reverted": 1}
        assert repo.load_state_any(turn["conversation_id"], USER) is None
        assert status() == "complete"

    @pytest.mark.unit
    def test_failed_retirement_preserves_the_saved_turn_for_the_next_sweep(self, pg_conn):
        from contextlib import contextmanager

        from docsgpt.api.user.tasks import cleanup_pending_tool_state
        from docsgpt.storage.db.repositories.conversations import ConversationsRepository
        from docsgpt.storage.db.repositories.pending_tool_state import PendingToolStateRepository

        conv = ConversationsRepository(pg_conn).create("u-x", "expired")
        PendingToolStateRepository(pg_conn).save_state(
            conv["id"], "u-x", messages=[], pending_tool_calls=[], tools_dict={}, tool_schemas=[],
            agent_config={"reserved_message_id": "33333333-3333-3333-3333-333333333333"}, ttl_seconds=0,
        )

        @contextmanager
        def _fake_begin():
            yield pg_conn

        fake_engine = MagicMock()
        fake_engine.begin = _fake_begin
        with patch("docsgpt.storage.db.engine.get_engine", return_value=fake_engine), patch(
            "docsgpt.events.publisher.publish_user_event"
        ) as publish, patch("docsgpt.background.wake.schedule_pending") as schedule:
            with patch(
                "docsgpt.api.answer.services.continuation_service.retire_paused_message",
                side_effect=RuntimeError("db blip"),
            ):
                assert cleanup_pending_tool_state.run()["deleted"] == 0
            assert PendingToolStateRepository(pg_conn).load_state_any(conv["id"], "u-x")
            publish.assert_not_called()
            schedule.assert_not_called()
            assert cleanup_pending_tool_state.run()["deleted"] == 1
            schedule.assert_called_once_with(str(conv["id"]))

        publish.assert_called_once()
        assert publish.call_args.args[2]["reason"] == "expired"

    @pytest.mark.unit
    def test_skips_when_postgres_uri_missing(self, monkeypatch):
        from docsgpt.api.user.tasks import cleanup_pending_tool_state
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "POSTGRES_URI", None, raising=False)

        result = cleanup_pending_tool_state.run()
        assert result == {
            "deleted": 0,
            "reverted": 0,
            "skipped": "POSTGRES_URI not set",
        }


class TestCleanupMessageEventsTask:
    """Retention janitor delegates to MessageEventsRepository.cleanup_older_than."""

    @pytest.mark.unit
    def test_skips_when_postgres_uri_missing(self, monkeypatch):
        from docsgpt.api.user.tasks import cleanup_message_events
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "POSTGRES_URI", None, raising=False)

        result = cleanup_message_events.run()
        assert result == {"deleted": 0, "skipped": "POSTGRES_URI not set"}

    @pytest.mark.unit
    def test_deletes_rows_past_retention_window(self, pg_conn, monkeypatch):
        import uuid

        from sqlalchemy import text as _text

        from docsgpt.api.user.tasks import cleanup_message_events
        from docsgpt.core.settings import settings
        from docsgpt.storage.db.repositories.message_events import (
            MessageEventsRepository,
        )

        # Seed parent rows so the FK on message_events holds.
        user_id = f"user-{uuid.uuid4().hex[:8]}"
        conv_id = uuid.uuid4()
        msg_id = uuid.uuid4()
        pg_conn.execute(
            _text("INSERT INTO users (user_id) VALUES (:u)"),
            {"u": user_id},
        )
        pg_conn.execute(
            _text(
                "INSERT INTO conversations (id, user_id, name) "
                "VALUES (:id, :u, 'test')"
            ),
            {"id": conv_id, "u": user_id},
        )
        pg_conn.execute(
            _text(
                "INSERT INTO conversation_messages (id, conversation_id, "
                "user_id, position) VALUES (:id, :c, :u, 0)"
            ),
            {"id": msg_id, "c": conv_id, "u": user_id},
        )

        repo = MessageEventsRepository(pg_conn)
        repo.record(str(msg_id), 0, "answer", {"chunk": "stale"})
        repo.record(str(msg_id), 1, "answer", {"chunk": "fresh"})
        # Backdate seq=0 past the default 14-day retention so the
        # janitor catches it; seq=1 stays at "now" and must survive.
        pg_conn.execute(
            _text(
                "UPDATE message_events SET created_at = now() - interval '20 days' "
                "WHERE message_id = CAST(:id AS uuid) AND sequence_no = 0"
            ),
            {"id": str(msg_id)},
        )

        monkeypatch.setattr(
            settings, "POSTGRES_URI", "postgresql://stub", raising=False
        )

        @contextmanager
        def _fake_begin():
            yield pg_conn

        fake_engine = MagicMock()
        fake_engine.begin = _fake_begin

        with patch(
            "docsgpt.storage.db.engine.get_engine",
            return_value=fake_engine,
        ):
            result = cleanup_message_events.run()

        assert result == {
            "deleted": 1,
            # Supersede tombstones ride the same retention beat.
            "superseded_deleted": 0,
            "ttl_days": settings.MESSAGE_EVENTS_RETENTION_DAYS,
        }
        # Only the fresh row survives.
        rows = repo.read_after(str(msg_id))
        assert [r["sequence_no"] for r in rows] == [1]


class TestCleanupDecisionUsageTask:
    """Retention janitor for ``decision_usage``."""

    @pytest.mark.unit
    def test_skips_when_postgres_uri_missing(self, monkeypatch):
        from docsgpt.api.user.tasks import cleanup_decision_usage
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "POSTGRES_URI", None, raising=False)

        assert cleanup_decision_usage.run() == {"deleted": 0, "skipped": "POSTGRES_URI not set"}

    @pytest.mark.unit
    def test_deletes_days_past_retention_window(self, pg_conn, monkeypatch):
        import datetime

        from sqlalchemy import text as _text

        from docsgpt.api.user.tasks import cleanup_decision_usage
        from docsgpt.core.settings import settings
        from docsgpt.storage.db.repositories.decision_usage import DecisionUsageRepository

        today = datetime.date.today()
        DecisionUsageRepository(pg_conn).add([
            {"day": day, "feature": "injection_input", "mode": "local", "model_version": "v", "status": "ok",
             "calls": 1, "states": 1, "answered": 1, "ms_total": 1.0, "queue_ms_total": 0.0}
            for day in (today - datetime.timedelta(days=120), today)
        ])
        monkeypatch.setattr(settings, "POSTGRES_URI", "postgresql://stub", raising=False)
        monkeypatch.setattr(settings, "DECISION_USAGE_RETENTION_DAYS", 90)

        @contextmanager
        def _fake_begin():
            yield pg_conn

        fake_engine = MagicMock()
        fake_engine.begin = _fake_begin

        with patch("docsgpt.storage.db.engine.get_engine", return_value=fake_engine):
            result = cleanup_decision_usage.run()

        assert result == {"deleted": 1, "ttl_days": 90}
        assert pg_conn.execute(_text("SELECT day FROM decision_usage")).scalars().all() == [today]


class TestCleanupContentScoresTask:
    """Retention janitor for ``content_scores``."""

    @pytest.mark.unit
    def test_skips_when_postgres_uri_missing(self, monkeypatch):
        from docsgpt.api.user.tasks import cleanup_content_scores
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "POSTGRES_URI", None, raising=False)

        assert cleanup_content_scores.run() == {"deleted": 0, "skipped": "POSTGRES_URI not set"}

    @pytest.mark.unit
    def test_deletes_rows_unseen_past_the_retention_window(self, pg_conn, monkeypatch):
        from sqlalchemy import text as _text

        from docsgpt.api.user.tasks import cleanup_content_scores
        from docsgpt.core.settings import settings
        from docsgpt.storage.db.repositories.content_scores import ContentScoresRepository

        ContentScoresRepository(pg_conn).upsert_many([
            {"content_hash": h, "scorer": "s", "p": 0.1, "windows_scored": 1, "windows_total": 1}
            for h in ("old", "recent")
        ])
        pg_conn.execute(_text(
            "UPDATE content_scores SET last_seen_at = now() - interval '200 days' WHERE content_hash = 'old'"
        ))
        monkeypatch.setattr(settings, "POSTGRES_URI", "postgresql://stub", raising=False)
        monkeypatch.setattr(settings, "GUARDRAILS_CONTENT_SCORES_RETENTION_DAYS", 180)

        @contextmanager
        def _fake_begin():
            yield pg_conn

        fake_engine = MagicMock()
        fake_engine.begin = _fake_begin

        with patch("docsgpt.storage.db.engine.get_engine", return_value=fake_engine):
            result = cleanup_content_scores.run()

        assert result == {"deleted": 1, "ttl_days": 180}
        assert pg_conn.execute(_text("SELECT content_hash FROM content_scores")).scalars().all() == ["recent"]


class TestCleanupParsedFilesTask:
    """Retention janitor for ``parsed_files``."""

    @pytest.mark.unit
    def test_skips_when_postgres_uri_missing(self, monkeypatch):
        from docsgpt.api.user.tasks import cleanup_parsed_files
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "POSTGRES_URI", None, raising=False)

        assert cleanup_parsed_files.run() == {"deleted": 0, "skipped": "POSTGRES_URI not set"}

    @pytest.mark.unit
    def test_deletes_rows_unused_past_the_ttl(self, pg_conn, monkeypatch):
        from sqlalchemy import text as _text

        from docsgpt.api.user.tasks import cleanup_parsed_files
        from docsgpt.core.settings import settings
        from docsgpt.parser import parse_cache
        from docsgpt.storage.db.repositories.parsed_files import ParsedFilesRepository

        repo = ParsedFilesRepository(pg_conn)
        repo.store("alice", "old", "key", content="text")
        repo.store("alice", "recent", "key", content="text")
        pg_conn.execute(_text(
            "UPDATE parsed_files SET last_used_at = now() - interval '100 days' WHERE content_sha256 = 'old'"
        ))
        monkeypatch.setattr(settings, "POSTGRES_URI", "postgresql://stub", raising=False)
        monkeypatch.setattr(settings, "PARSE_CACHE_TTL_DAYS", 90)

        @contextmanager
        def _use_pg_conn():
            yield pg_conn

        monkeypatch.setattr(parse_cache, "db_session", _use_pg_conn)

        assert cleanup_parsed_files.run() == {"deleted": 1, "ttl_days": 90}
        assert pg_conn.execute(_text("SELECT content_sha256 FROM parsed_files")).scalars().all() == ["recent"]


class TestCleanupTracesTask:
    """Retention janitor for ``request_traces``."""

    @pytest.mark.unit
    def test_skips_when_postgres_uri_missing(self, monkeypatch):
        from docsgpt.api.user.tasks import cleanup_traces
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "POSTGRES_URI", None, raising=False)

        assert cleanup_traces.run() == {"deleted": 0, "skipped": "POSTGRES_URI not set"}

    @pytest.mark.unit
    def test_deletes_traces_past_retention_window(self, pg_conn, monkeypatch):
        import time
        import uuid

        from sqlalchemy import text as _text

        from docsgpt.api.user.tasks import cleanup_traces
        from docsgpt.core.settings import settings
        from docsgpt.storage.db.repositories.request_traces import (
            RequestTracesRepository,
        )

        repo = RequestTracesRepository(pg_conn)
        for request_id in ("stale", "fresh"):
            repo.insert(
                {
                    "id": str(uuid.uuid4()),
                    "request_id": request_id,
                    "user_id": "u1",
                    "source": "stream",
                    "status": "ok",
                    "started_at_ns": time.time_ns(),
                }
            )
        pg_conn.execute(
            _text(
                "UPDATE request_traces SET created_at = now() - interval '45 days' "
                "WHERE request_id = 'stale'"
            )
        )
        monkeypatch.setattr(settings, "POSTGRES_URI", "postgresql://stub", raising=False)
        monkeypatch.setattr(settings, "TRACES_RETENTION_DAYS", 30)

        @contextmanager
        def _fake_begin():
            yield pg_conn

        fake_engine = MagicMock()
        fake_engine.begin = _fake_begin

        with patch("docsgpt.storage.db.engine.get_engine", return_value=fake_engine):
            result = cleanup_traces.run()

        assert result == {"deleted": 1, "ttl_days": 30}
        remaining = pg_conn.execute(_text("SELECT request_id FROM request_traces")).scalars().all()
        assert remaining == ["fresh"]


class TestCleanupRequestLogsTask:
    """Retention janitor for the request logs (``user_logs``, ``stack_logs``); off by default."""

    @pytest.mark.unit
    def test_skips_when_postgres_uri_missing(self, monkeypatch):
        from docsgpt.api.user.tasks import cleanup_request_logs
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "POSTGRES_URI", None, raising=False)
        monkeypatch.setattr(settings, "REQUEST_LOGS_RETENTION_DAYS", 30)

        assert cleanup_request_logs.run() == {"deleted": 0, "skipped": "POSTGRES_URI not set"}

    @pytest.mark.unit
    def test_the_default_keeps_every_row(self, monkeypatch):
        from docsgpt.api.user.tasks import cleanup_request_logs
        from docsgpt.core.settings import Settings, settings

        assert Settings.model_fields["REQUEST_LOGS_RETENTION_DAYS"].default == 0
        monkeypatch.setattr(settings, "POSTGRES_URI", "postgresql://stub", raising=False)
        monkeypatch.setattr(settings, "REQUEST_LOGS_RETENTION_DAYS", 0)

        with patch("docsgpt.storage.db.engine.get_engine") as get_engine:
            result = cleanup_request_logs.run()

        assert result == {"deleted": 0, "skipped": "REQUEST_LOGS_RETENTION_DAYS is 0 (keep)"}
        get_engine.assert_not_called()

    @pytest.mark.unit
    def test_deletes_both_logs_past_the_retention_window(self, pg_conn, monkeypatch):
        from datetime import datetime, timedelta, timezone

        from sqlalchemy import text as _text

        from docsgpt.api.user.tasks import cleanup_request_logs
        from docsgpt.core.settings import settings
        from docsgpt.storage.db.repositories.stack_logs import StackLogsRepository
        from docsgpt.storage.db.repositories.user_logs import UserLogsRepository

        now = datetime.now(timezone.utc)
        for age, days in (("stale", 45), ("fresh", 2)):
            UserLogsRepository(pg_conn).insert(user_id="u1", data={"age": age}, timestamp=now - timedelta(days=days))
            StackLogsRepository(pg_conn).insert(activity_id=age, user_id="u1", timestamp=now - timedelta(days=days))
        monkeypatch.setattr(settings, "POSTGRES_URI", "postgresql://stub", raising=False)
        monkeypatch.setattr(settings, "REQUEST_LOGS_RETENTION_DAYS", 30)

        @contextmanager
        def _fake_begin():
            yield pg_conn

        fake_engine = MagicMock()
        fake_engine.begin = _fake_begin

        with patch("docsgpt.storage.db.engine.get_engine", return_value=fake_engine):
            result = cleanup_request_logs.run()

        assert result == {"deleted": {"user_logs": 1, "stack_logs": 1}, "ttl_days": 30}
        users = pg_conn.execute(_text("SELECT data->>'age' FROM user_logs")).scalars().all()
        stacks = pg_conn.execute(_text("SELECT activity_id FROM stack_logs")).scalars().all()
        assert users == ["fresh"]
        assert stacks == ["fresh"]

    @staticmethod
    def _seed_and_engine(pg_conn, monkeypatch, *, stale: int):
        """Seed ``stale`` old rows and one fresh row per table; return an engine counting its transactions."""
        from datetime import datetime, timedelta, timezone

        from docsgpt.core.settings import settings
        from docsgpt.storage.db.repositories.stack_logs import StackLogsRepository
        from docsgpt.storage.db.repositories.user_logs import UserLogsRepository

        now = datetime.now(timezone.utc)
        for i in range(stale):
            UserLogsRepository(pg_conn).insert(user_id="u1", data={"age": "stale"}, timestamp=now - timedelta(days=45))
            StackLogsRepository(pg_conn).insert(activity_id=f"stale-{i}", timestamp=now - timedelta(days=45))
        UserLogsRepository(pg_conn).insert(user_id="u1", data={"age": "fresh"}, timestamp=now - timedelta(days=2))
        StackLogsRepository(pg_conn).insert(activity_id="fresh", timestamp=now - timedelta(days=2))
        monkeypatch.setattr(settings, "POSTGRES_URI", "postgresql://stub", raising=False)
        monkeypatch.setattr(settings, "REQUEST_LOGS_RETENTION_DAYS", 30)

        transactions = []

        @contextmanager
        def _fake_begin():
            transactions.append(1)
            yield pg_conn

        fake_engine = MagicMock()
        fake_engine.begin = _fake_begin
        return fake_engine, transactions

    @staticmethod
    def _left(pg_conn):
        from sqlalchemy import text as _text

        return (
            pg_conn.execute(_text("SELECT count(*) FROM user_logs")).scalar(),
            pg_conn.execute(_text("SELECT count(*) FROM stack_logs")).scalar(),
        )

    @pytest.mark.unit
    def test_a_backlog_larger_than_a_batch_is_deleted_one_transaction_per_batch(self, pg_conn, monkeypatch):
        from docsgpt.api.user import tasks

        fake_engine, transactions = self._seed_and_engine(pg_conn, monkeypatch, stale=5)
        monkeypatch.setattr(tasks, "_REQUEST_LOGS_PURGE_BATCH", 2)

        with patch("docsgpt.storage.db.engine.get_engine", return_value=fake_engine):
            result = tasks.cleanup_request_logs.run()

        assert result == {"deleted": {"user_logs": 5, "stack_logs": 5}, "ttl_days": 30}
        assert self._left(pg_conn) == (1, 1)
        # 2 + 2 + 1 per table: three batches each, every one its own transaction.
        assert len(transactions) == 6

    @pytest.mark.unit
    def test_one_run_stops_at_the_batch_cap_and_the_next_run_continues(self, pg_conn, monkeypatch):
        from docsgpt.api.user import tasks

        fake_engine, _ = self._seed_and_engine(pg_conn, monkeypatch, stale=5)
        monkeypatch.setattr(tasks, "_REQUEST_LOGS_PURGE_BATCH", 2)
        monkeypatch.setattr(tasks, "_REQUEST_LOGS_PURGE_MAX_BATCHES", 2)

        with patch("docsgpt.storage.db.engine.get_engine", return_value=fake_engine):
            first = tasks.cleanup_request_logs.run()
            second = tasks.cleanup_request_logs.run()

        assert first["deleted"] == {"user_logs": 4, "stack_logs": 4}
        assert second["deleted"] == {"user_logs": 1, "stack_logs": 1}
        assert self._left(pg_conn) == (1, 1)

    @pytest.mark.unit
    def test_a_failing_table_keeps_its_done_batches_and_the_other_table_still_runs(self, pg_conn, monkeypatch):
        from docsgpt.api.user import tasks
        from docsgpt.storage.db.repositories.user_logs import UserLogsRepository

        fake_engine, _ = self._seed_and_engine(pg_conn, monkeypatch, stale=5)
        monkeypatch.setattr(tasks, "_REQUEST_LOGS_PURGE_BATCH", 2)
        real_purge = UserLogsRepository.purge_older_than
        calls = []

        def _second_batch_times_out(repo, days, *, limit=None):
            calls.append(limit)
            if len(calls) == 2:
                raise RuntimeError("canceling statement due to statement timeout")
            return real_purge(repo, days, limit=limit)

        monkeypatch.setattr(UserLogsRepository, "purge_older_than", _second_batch_times_out)

        with patch("docsgpt.storage.db.engine.get_engine", return_value=fake_engine):
            result = tasks.cleanup_request_logs.run()

        assert result == {"deleted": {"user_logs": 2, "stack_logs": 5}, "ttl_days": 30, "failed": ["user_logs"]}
        assert self._left(pg_conn) == (4, 1)


class TestReapStaleWorkflowRuns:
    """The stale-run reaper never fails a run its time limit still lets run."""

    @staticmethod
    def _cutoff_age(monkeypatch) -> float:
        from datetime import datetime, timezone

        from docsgpt.api.user.tasks import reap_stale_workflow_runs

        @contextmanager
        def _fake_begin():
            yield MagicMock()

        fake_engine = MagicMock()
        fake_engine.begin = _fake_begin
        with (
            patch("docsgpt.storage.db.engine.get_engine", return_value=fake_engine),
            patch(
                "docsgpt.storage.db.repositories.workflow_runs.WorkflowRunsRepository.mark_stale_running_failed",
                return_value=0,
            ) as mark,
        ):
            assert reap_stale_workflow_runs.run() == {"reaped": 0}
        return (datetime.now(timezone.utc) - mark.call_args.args[0]).total_seconds()

    @pytest.mark.unit
    def test_the_setting_stands_while_it_is_the_larger(self, monkeypatch):
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "WORKFLOW_RUN_STALE_SECONDS", 3600)
        assert 3600 <= self._cutoff_age(monkeypatch) < 3660

    @pytest.mark.unit
    def test_a_run_time_limit_above_the_setting_raises_the_threshold(self, monkeypatch):
        from docsgpt.core.settings import settings
        from docsgpt.person_requests import tool_resume

        monkeypatch.setattr(settings, "WORKFLOW_RUN_STALE_SECONDS", 3600)
        monkeypatch.setattr(settings, "SCHEDULE_RUN_TIMEOUT", 7200)
        expected = 7200 + 60 + tool_resume.STUCK_RESUME_MARGIN_SECONDS
        assert expected <= self._cutoff_age(monkeypatch) < expected + 60


class TestCleanupOrphanMemoriesTask:
    """Sweeps orphan memories from the FK-to-trigger orphan window."""

    @pytest.mark.unit
    def test_skips_when_postgres_uri_missing(self, monkeypatch):
        from docsgpt.api.user.tasks import cleanup_orphan_memories
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "POSTGRES_URI", None, raising=False)

        result = cleanup_orphan_memories.run()
        assert result == {"deleted": 0, "skipped": "POSTGRES_URI not set"}

    @pytest.mark.unit
    def test_deletes_orphan_keeps_synthetic_and_live(
        self, pg_conn, monkeypatch
    ):
        import uuid

        from sqlalchemy import text as _text

        from docsgpt.agents.default_tools import default_tool_id
        from docsgpt.api.user.tasks import cleanup_orphan_memories
        from docsgpt.core.settings import settings
        from docsgpt.storage.db.repositories.memories import (
            MemoriesRepository,
        )

        repo = MemoriesRepository(pg_conn)
        synthetic_id = default_tool_id("memory")
        live_id = str(
            pg_conn.execute(
                _text(
                    "INSERT INTO user_tools (user_id, name) "
                    "VALUES ('u-task-mem', 'memory') RETURNING id"
                )
            ).scalar()
        )
        orphan_id = str(uuid.uuid4())
        repo.upsert("u-task-mem", synthetic_id, "/syn.txt", "keep")
        repo.upsert("u-task-mem", live_id, "/live.txt", "keep")
        repo.upsert("u-task-mem", orphan_id, "/orphan.txt", "drop")

        monkeypatch.setattr(
            settings, "POSTGRES_URI", "postgresql://stub", raising=False
        )

        @contextmanager
        def _fake_begin():
            yield pg_conn

        fake_engine = MagicMock()
        fake_engine.begin = _fake_begin

        with patch(
            "docsgpt.storage.db.engine.get_engine",
            return_value=fake_engine,
        ):
            result = cleanup_orphan_memories.run()

        assert result == {"deleted": 1}
        assert repo.get_by_path("u-task-mem", synthetic_id, "/syn.txt")
        assert repo.get_by_path("u-task-mem", live_id, "/live.txt")
        assert repo.get_by_path("u-task-mem", orphan_id, "/orphan.txt") is None


class TestIngestIdempotency:
    """Same short-circuit applies to the ingest task path."""

    @pytest.mark.unit
    def test_repeat_with_same_key_short_circuits(self, pg_conn):
        from docsgpt.api.user.tasks import ingest

        worker_calls = []

        def _fake_worker(self, directory, formats, job_name, file_path,
                         filename, user, file_name_map=None, config=None,
                         idempotency_key=None, source_id=None):
            worker_calls.append(filename)
            return {"status": "ok", "directory": directory}

        with _patch_decorator_db(pg_conn), patch(
            "docsgpt.api.user.tasks.ingest_worker",
            side_effect=_fake_worker,
        ):
            first = ingest(
                "dir", ["pdf"], "job1", "user1", "/path", "file.pdf",
                idempotency_key="dur-ing-1",
            )
            second = ingest(
                "dir", ["pdf"], "job1", "user1", "/path", "file.pdf",
                idempotency_key="dur-ing-1",
            )

        assert first == second
        assert first == {"status": "ok", "directory": "dir"}
        assert len(worker_calls) == 1


class TestIngestPoisonEvent:
    """The poison hook publishes a terminal source.ingest.failed so the
    upload toast resolves instead of hanging on "training".
    """

    @pytest.fixture(autouse=True)
    def _no_progress_close(self):
        # Closing the progress row opens a DB session; covered in
        # tests/worker/test_ingest_failure_progress.py.
        with patch("docsgpt.worker.close_failed_ingest_progress"):
            yield

    @pytest.mark.unit
    def test_publishes_failed_event(self):
        from docsgpt.api.user.tasks import _emit_ingest_poison_event

        published = []

        def _fake_publish(user, event_type, payload, *, scope=None):
            published.append((user, event_type, payload, scope))

        with patch(
            "docsgpt.worker.publish_user_event",
            side_effect=_fake_publish,
        ):
            _emit_ingest_poison_event(
                "ingest",
                {"user": "u1", "source_id": "src-9", "filename": "doc.pdf"},
            )

        assert len(published) == 1
        user, event_type, payload, scope = published[0]
        assert user == "u1"
        assert event_type == "source.ingest.failed"
        assert payload["source_id"] == "src-9"
        assert payload["filename"] == "doc.pdf"
        assert payload["operation"] == "upload"
        assert scope == {"kind": "source", "id": "src-9"}

    @pytest.mark.unit
    def test_skips_when_source_id_missing(self):
        from docsgpt.api.user.tasks import _emit_ingest_poison_event

        with patch(
            "docsgpt.worker.publish_user_event",
        ) as mock_publish:
            _emit_ingest_poison_event("ingest", {"user": "u1"})

        mock_publish.assert_not_called()

    @pytest.mark.unit
    def test_reingest_uses_reingest_operation(self):
        from docsgpt.api.user.tasks import _emit_ingest_poison_event

        published = []
        with patch(
            "docsgpt.worker.publish_user_event",
            side_effect=lambda *a, **k: published.append((a, k)),
        ):
            _emit_ingest_poison_event(
                "reingest_source_task",
                {"user": "u1", "source_id": "src-r"},
            )

        assert published[0][0][2]["operation"] == "reingest"


@pytest.mark.unit
def test_bare_worker_consumes_app_and_parsing_queues():
    """task_queues declares every queue, so a worker started without -Q serves
    both app tasks and document parsing — a -Q-less dev worker must never
    silently strand attachment uploads or parse_document tasks."""
    import docsgpt.celeryconfig as celeryconfig
    from docsgpt.core.settings import settings

    names = {queue.name for queue in celeryconfig.task_queues}
    assert "docsgpt" in names
    assert settings.DOCUMENT_PARSE_QUEUE in names


# Whole-source jobs: each can hold a worker slot for minutes to hours.
INGEST_LANE_TASKS = (
    "docsgpt.api.user.tasks.ingest",
    "docsgpt.api.user.tasks.ingest_remote",
    "docsgpt.api.user.tasks.ingest_connector_task",
    "docsgpt.api.user.tasks.reingest_source_task",
    "docsgpt.api.user.tasks.sync_source",
    "docsgpt.api.user.tasks.sync_connector_source",
    "docsgpt.api.user.tasks.extract_graph",
    "docsgpt.api.user.tasks.convert_source_to_wiki",
    # Up to WEB_MAX_PAGES fetches of up to 30 seconds each.
    "docsgpt.api.user.tasks.website_pages",
    # The keyword index backfill reads and writes up to 50k chunks a run.
    "docsgpt.api.user.tasks.index_lexical",
)

# Work a user or the scheduler is waiting on; it must never queue behind an ingest.
CONTROL_LANE_TASKS = (
    "docsgpt.api.user.tasks.reconciliation_task",
    "docsgpt.api.user.tasks.dispatch_scheduled_runs",
    "docsgpt.api.user.tasks.schedule_due_syncs",
    "docsgpt.api.user.tasks.schedule_syncs",
    "docsgpt.api.user.tasks.store_attachment",
    "docsgpt.api.user.tasks.store_archive_member",
    "docsgpt.api.user.tasks.reembed_wiki_page",
    "docsgpt.api.user.tasks.finish_wiki_agent_move",
    "docsgpt.api.user.tasks.sweep_background_jobs",
)


def _routed_queue(task_name):
    """Return the queue name Celery's router picks for ``task_name``."""
    from docsgpt.celery_init import celery

    return celery.amqp.router.route({}, task_name)["queue"].name


@pytest.mark.unit
def test_bare_worker_consumes_ingest_queue():
    """A -Q-less worker must still run ingests, or a default install strands every upload."""
    import docsgpt.celeryconfig as celeryconfig
    from docsgpt.core.settings import settings

    names = {queue.name for queue in celeryconfig.task_queues}
    assert settings.INGEST_QUEUE in names


@pytest.mark.unit
@pytest.mark.parametrize("task_name", INGEST_LANE_TASKS)
def test_whole_source_tasks_route_to_ingest_queue(task_name):
    from docsgpt.core.settings import settings

    assert _routed_queue(task_name) == settings.INGEST_QUEUE


@pytest.mark.unit
@pytest.mark.parametrize("task_name", CONTROL_LANE_TASKS)
def test_interactive_and_beat_tasks_stay_on_default_queue(task_name):
    assert _routed_queue(task_name) == "docsgpt"


@pytest.mark.unit
def test_every_ingest_route_names_a_registered_task():
    """A typo in a route key silently leaves that task on the default queue."""
    from docsgpt.api.user.tasks import ingest  # noqa: F401  (importing the module registers the tasks)
    import docsgpt.celeryconfig as celeryconfig
    from docsgpt.celery_init import celery
    from docsgpt.core.settings import settings

    # Select by task name, not by destination queue: INGEST_QUEUE may share a
    # name with another queue (e.g. parsing), which is a valid configuration.
    assert sorted(celeryconfig.INGEST_TASKS) == sorted(INGEST_LANE_TASKS)
    for name in INGEST_LANE_TASKS:
        assert celeryconfig.task_routes[name] == {"queue": settings.INGEST_QUEUE}
    assert set(INGEST_LANE_TASKS) <= set(celery.tasks)


class TestParseTimeoutForSize:
    """The awaited parse window is floored at the base timeout, scales with size, and is capped."""

    @pytest.mark.unit
    def test_unknown_size_uses_the_base_timeout(self):
        from docsgpt.api.user.tasks import parse_timeout_for_size
        from docsgpt.core.settings import settings

        base = float(settings.DOCUMENT_PARSE_TIMEOUT)
        assert parse_timeout_for_size(None) == base
        assert parse_timeout_for_size(0) == base
        # A negative/garbage size can never shrink the window below the floor.
        assert parse_timeout_for_size(-1) == base
        assert parse_timeout_for_size("nope") == base

    @pytest.mark.unit
    def test_window_grows_with_the_document_size(self, monkeypatch):
        from docsgpt.api.user import tasks
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "DOCUMENT_PARSE_TIMEOUT", 120, raising=False)
        monkeypatch.setattr(settings, "DOCUMENT_PARSE_TIMEOUT_PER_MB", 60, raising=False)
        monkeypatch.setattr(settings, "DOCUMENT_PARSE_TIMEOUT_MAX", 900, raising=False)

        assert tasks.parse_timeout_for_size(1024 * 1024) == 180.0
        assert tasks.parse_timeout_for_size(5 * 1024 * 1024) == 420.0
        # Fractional sizes scale proportionally, never rounded down to the floor.
        assert tasks.parse_timeout_for_size(512 * 1024) == 150.0

    @pytest.mark.unit
    def test_window_is_capped(self, monkeypatch):
        from docsgpt.api.user import tasks
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "DOCUMENT_PARSE_TIMEOUT", 120, raising=False)
        monkeypatch.setattr(settings, "DOCUMENT_PARSE_TIMEOUT_PER_MB", 60, raising=False)
        monkeypatch.setattr(settings, "DOCUMENT_PARSE_TIMEOUT_MAX", 900, raising=False)

        # A huge document cannot pin a parsing-worker slot indefinitely.
        assert tasks.parse_timeout_for_size(500 * 1024 * 1024) == 900.0

    @pytest.mark.unit
    def test_scaling_disabled_by_zero_per_mb(self, monkeypatch):
        from docsgpt.api.user import tasks
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "DOCUMENT_PARSE_TIMEOUT", 120, raising=False)
        monkeypatch.setattr(settings, "DOCUMENT_PARSE_TIMEOUT_PER_MB", 0, raising=False)

        assert tasks.parse_timeout_for_size(50 * 1024 * 1024) == 120.0

    @pytest.mark.unit
    def test_task_time_limits_track_the_awaited_window(self):
        from docsgpt.api.user.tasks import parse_document, parse_task_time_limits

        limits = parse_task_time_limits(420.0)
        assert limits == {"soft_time_limit": 420, "time_limit": 450}
        # Same grace as the import-time binding, so per-call limits stay comparable.
        grace = parse_document.time_limit - parse_document.soft_time_limit
        assert limits["time_limit"] - limits["soft_time_limit"] == grace
        # Never zero/negative, whatever the caller computed.
        assert parse_task_time_limits(0)["soft_time_limit"] == 1


class TestReconciliationTaskShape:
    """The beat's error fallback must report the same counters as a good tick."""

    @pytest.mark.unit
    def test_error_fallback_matches_the_real_summary_keys(self):
        from docsgpt.api.user import reconciliation
        from docsgpt.api.user.tasks import reconciliation_task

        with patch.object(
            reconciliation, "run_reconciliation", side_effect=RuntimeError("db down")
        ):
            result = reconciliation_task.run()

        assert result["error"] is True
        # Hand-writing the fallback drifted immediately: it invented
        # ``attachments_stalled`` (no sweep produces it) and dropped
        # ``idempotency_pending_failed``, so a failed tick reported counters
        # that could never appear and hid one that can.
        counters = {k: v for k, v in result.items() if k != "error"}
        assert counters == reconciliation.zero_summary()
        assert all(v == 0 for v in counters.values())

    @pytest.mark.unit
    def test_skipped_tick_reports_the_same_counters(self, monkeypatch):
        from docsgpt.api.user import reconciliation

        monkeypatch.setattr(reconciliation.settings, "POSTGRES_URI", "", raising=False)
        result = reconciliation.run_reconciliation()

        assert result["skipped"] == "POSTGRES_URI not set"
        assert {k: v for k, v in result.items() if k != "skipped"} == (
            reconciliation.zero_summary()
        )


class TestCleanupOrphanedGraphs:
    @pytest.mark.unit
    def test_runs_the_sweep(self):
        from docsgpt.api.user.tasks import cleanup_orphaned_graphs

        with patch("docsgpt.graphrag.sweep.sweep_orphaned_graphs", return_value={"sources_deleted": 1}):
            assert cleanup_orphaned_graphs.run() == {"sources_deleted": 1}


class TestCleanupOrphanedIngests:
    @pytest.mark.unit
    def test_runs_the_sweep(self):
        from docsgpt.api.user.tasks import cleanup_orphaned_ingests

        with patch(
            "docsgpt.api.user.ingest_orphans.sweep_orphaned_ingests", return_value={"orphans_deleted": 2},
        ):
            assert cleanup_orphaned_ingests.run() == {"orphans_deleted": 2}


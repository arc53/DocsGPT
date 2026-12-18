"""The keyword index backfill: the sweep, its beat entry and routing, and ``docsgpt lexical-index``."""

import argparse
from unittest.mock import MagicMock, patch

import pytest

from docsgpt.vectorstore import lexical_backfill

pytestmark = pytest.mark.unit


@pytest.fixture
def no_counts():
    """The task's count phase finds nothing: on a pgvector store it would read the database (a test that wants
    counts patches them itself)."""
    with patch("docsgpt.vectorstore.lexical_backfill.chunk_counts_for_sweep", return_value=None) as counts:
        yield counts


class _Store:
    def __init__(self, batches):
        self.batches = list(batches)
        self.calls = []
        self.closed = False

    def index_lexical_batch(self, after_id=0, limit=1000):
        self.calls.append((after_id, limit))
        return self.batches.pop(0)

    def close(self):
        self.closed = True


def _creating(store):
    return patch("docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", return_value=store)


class TestIndexSource:
    def test_batches_resume_after_the_last_id_until_none_is_left(self):
        store = _Store([(2, 7), (1, None)])
        with _creating(store):
            report = lexical_backfill.index_source("s1", batch_size=2)
        assert store.calls == [(0, 2), (7, 2)]
        assert report["indexed"] == 3 and report["done"] and store.closed

    def test_a_chunk_budget_stops_early(self):
        store = _Store([(2, 5), (2, 9), (2, 12)])
        with _creating(store):
            report = lexical_backfill.index_source("s1", max_chunks=3, batch_size=2)
        assert store.calls == [(0, 2), (5, 1)] and report["indexed"] == 4 and not report["done"]

    def test_a_failed_batch_is_reported_and_the_store_closed(self):
        store = _Store([])
        with _creating(store):
            report = lexical_backfill.index_source("s1")
        assert report["error"] == "IndexError" and store.closed


class TestPendingSources:
    def test_a_store_without_the_index_does_nothing(self):
        with patch.object(lexical_backfill, "store_has_index", return_value=False):
            assert lexical_backfill.index_pending_sources()["skipped"] == "store has no lexical index"

    def test_fewest_missing_first_within_the_limits(self):
        pending = {"a": 500, "b": 3, "c": 40}
        with patch.object(lexical_backfill, "store_has_index", return_value=True), patch(
            "docsgpt.vectorstore.pgvector.lexical_pending_sources", return_value=pending
        ), patch.object(
            lexical_backfill, "index_source", side_effect=lambda source, max_chunks=None: {
                "source_id": source, "indexed": min(pending[source], max_chunks), "done": True,
            },
        ) as index:
            result = lexical_backfill.index_pending_sources(limit=5, chunk_budget=50)
        assert [call.args[0] for call in index.call_args_list] == ["b", "c", "a"]
        assert [call.kwargs["max_chunks"] for call in index.call_args_list] == [50, 47, 7]
        assert result["pending"] == 3

    def test_only_pgvector_declares_the_index(self, monkeypatch):
        monkeypatch.setattr(lexical_backfill.settings, "VECTOR_STORE", "pgvector")
        assert lexical_backfill.store_has_index()
        monkeypatch.setattr(lexical_backfill.settings, "VECTOR_STORE", "faiss")
        assert not lexical_backfill.store_has_index()


def test_the_beat_entry_and_its_queue():
    from docsgpt.celeryconfig import task_routes
    from docsgpt.core.settings import settings
    from docsgpt.periodic_tasks import beat_schedule

    entry = beat_schedule()["index-lexical"]
    assert entry["task"] == "docsgpt.api.user.tasks.index_lexical"
    assert task_routes["docsgpt.api.user.tasks.index_lexical"] == {"queue": settings.INGEST_QUEUE}


def test_the_task_builds_the_lookup_index_then_runs_the_sweep(no_counts):
    from docsgpt.api.user import tasks

    calls = MagicMock()
    with patch("docsgpt.vectorstore.lexical_backfill.index_pending_sources", return_value={"sources": []}) as sweep, \
            patch("docsgpt.vectorstore.lexical_backfill.ensure_lookup_index", return_value="present") as lookup:
        calls.attach_mock(lookup, "lookup")
        calls.attach_mock(sweep, "sweep")
        assert tasks.index_lexical.run() == {"sources": []}
    assert [name for name, _, _ in calls.mock_calls] == ["lookup", "sweep"]
    sweep.assert_called_once_with()


def test_the_sweep_runs_even_when_the_lookup_index_build_fails(no_counts):
    from docsgpt.api.user import tasks

    with patch.object(lexical_backfill, "store_has_index", return_value=True), patch(
        "docsgpt.vectorstore.pgvector.ensure_document_key_index", side_effect=ConnectionError("pooler gone")
    ), patch("docsgpt.vectorstore.lexical_backfill.index_pending_sources", return_value={"sources": []}) as sweep, \
            patch("docsgpt.vectorstore.lexical_backfill.backfill_side_tables", return_value=None), \
            patch("docsgpt.vectorstore.lexical_backfill.reconcile_vector_indexes", return_value=None):
        assert tasks.index_lexical.run() == {"sources": []}
    sweep.assert_called_once_with()


def test_the_task_then_fills_the_side_tables_and_reconciles_the_source_indexes(no_counts):
    from docsgpt.api.user import tasks

    calls = MagicMock()
    with patch("docsgpt.vectorstore.lexical_backfill.ensure_lookup_index", return_value="present") as lookup, \
            patch("docsgpt.vectorstore.lexical_backfill.index_pending_sources",
                  return_value={"sources": []}) as sweep, \
            patch("docsgpt.vectorstore.lexical_backfill.backfill_side_tables",
                  return_value={"sources": [], "pending": 0}) as side, \
            patch("docsgpt.vectorstore.lexical_backfill.reconcile_vector_indexes",
                  return_value={"built": ["i"], "dropped": [], "skipped": []}) as indexes:
        for name, mock in (("lookup", lookup), ("sweep", sweep), ("side", side), ("indexes", indexes)):
            calls.attach_mock(mock, name)
        report = tasks.index_lexical.run()
    assert [name for name, _, _ in calls.mock_calls] == ["lookup", "sweep", "side", "indexes"]
    assert report == {
        "sources": [], "side_tables": {"sources": [], "pending": 0},
        "source_indexes": {"built": ["i"], "dropped": [], "skipped": []},
    }


def test_a_failed_phase_is_reported_and_the_next_one_still_runs(no_counts):
    from docsgpt.api.user import tasks

    with patch("docsgpt.vectorstore.lexical_backfill.ensure_lookup_index", return_value="present"), \
            patch("docsgpt.vectorstore.lexical_backfill.index_pending_sources", return_value={"sources": []}), \
            patch("docsgpt.vectorstore.lexical_backfill.backfill_side_tables", side_effect=ConnectionError("x")), \
            patch("docsgpt.vectorstore.lexical_backfill.reconcile_vector_indexes", return_value=None) as indexes:
        report = tasks.index_lexical.run()
    assert report == {"sources": [], "side_tables": {"error": "ConnectionError"}}
    indexes.assert_called_once_with(chunk_counts=None)


def test_with_per_source_indexes_on_the_chunks_are_counted_once_for_both_phases():
    from docsgpt.api.user import tasks

    with patch("docsgpt.vectorstore.lexical_backfill.ensure_lookup_index", return_value="present"), \
            patch("docsgpt.vectorstore.lexical_backfill.chunk_counts_for_sweep", return_value={"a": (3, 2)}), \
            patch("docsgpt.vectorstore.lexical_backfill.index_pending_sources",
                  return_value={"sources": []}) as sweep, \
            patch("docsgpt.vectorstore.lexical_backfill.backfill_side_tables", return_value=None), \
            patch("docsgpt.vectorstore.lexical_backfill.reconcile_vector_indexes", return_value=None) as indexes:
        tasks.index_lexical.run()
    # The keyword phase gets the chunks, the index phase the chunks with a vector.
    sweep.assert_called_once_with(chunk_counts={"a": 3})
    indexes.assert_called_once_with(chunk_counts={"a": 2})


class TestLookupIndex:
    def test_nothing_on_a_store_without_the_keyword_index(self):
        with patch.object(lexical_backfill, "store_has_index", return_value=False), patch(
            "docsgpt.vectorstore.pgvector.ensure_document_key_index"
        ) as build:
            assert lexical_backfill.ensure_lookup_index() is None
        build.assert_not_called()

    def test_builds_it_on_pgvector(self):
        with patch.object(lexical_backfill, "store_has_index", return_value=True), patch(
            "docsgpt.vectorstore.pgvector.ensure_document_key_index", return_value="built"
        ) as build:
            assert lexical_backfill.ensure_lookup_index() == "built"
        build.assert_called_once_with()

    def test_a_failed_build_is_logged_not_raised(self, caplog):
        with patch.object(lexical_backfill, "store_has_index", return_value=True), patch(
            "docsgpt.vectorstore.pgvector.ensure_document_key_index", side_effect=RuntimeError("lock timeout")
        ):
            assert lexical_backfill.ensure_lookup_index() == "error"
        assert "document-key index" in caplog.text


class TestCli:
    @pytest.fixture(autouse=True)
    def _lookup(self):
        with patch.object(lexical_backfill, "ensure_lookup_index", return_value="present") as lookup:
            self.lookup = lookup
            yield

    def _run(self, argv):
        from docsgpt import cli

        args = cli.build_parser().parse_args(argv)
        return args.func(args)

    def test_the_lookup_index_is_built_first_and_reported(self, capsys):
        self.lookup.return_value = "built"
        with patch.object(lexical_backfill, "store_has_index", return_value=True), patch.object(
            lexical_backfill, "index_source", return_value={"source_id": "x", "indexed": 0, "done": True}
        ):
            assert self._run(["lexical-index", "--source", "11111111-1111-1111-1111-111111111111"]) == 0
        self.lookup.assert_called_once_with()
        assert "document lookup index of the vectors table: built" in capsys.readouterr().err

    def test_one_source(self, capsys):
        with patch.object(lexical_backfill, "store_has_index", return_value=True), patch.object(
            lexical_backfill, "index_source", return_value={"source_id": "x", "indexed": 4, "done": True}
        ) as index:
            code = self._run(["lexical-index", "--source", "11111111-1111-1111-1111-111111111111"])
        assert code == 0 and index.call_args.args == ("11111111-1111-1111-1111-111111111111",)
        assert "4 chunks indexed across 1 sources" in capsys.readouterr().err

    def test_every_pending_source_and_a_failure(self):
        sweep = MagicMock(return_value={"sources": [{"indexed": 1, "error": "OperationalError"}]})
        with patch.object(lexical_backfill, "store_has_index", return_value=True), patch.object(
            lexical_backfill, "index_pending_sources", sweep
        ):
            assert self._run(["lexical-index", "--limit", "2"]) == 1
        sweep.assert_called_once_with(limit=2, chunk_budget=None)

    def test_a_bad_source_id_and_a_store_without_the_index(self):
        assert self._run(["lexical-index", "--source", "nope"]) == 2
        with patch.object(lexical_backfill, "store_has_index", return_value=False):
            assert self._run(["lexical-index"]) == 0
        self.lookup.assert_not_called()

    def test_the_parser_knows_the_command(self):
        from docsgpt import cli

        args = cli.build_parser().parse_args(["lexical-index"])
        assert isinstance(args, argparse.Namespace) and args.source is None and args.limit is None


def test_a_store_that_cannot_be_asked_has_no_index(monkeypatch):
    with patch("docsgpt.vectorstore.vector_creator.VectorCreator.capabilities", side_effect=RuntimeError("x")):
        assert not lexical_backfill.store_has_index()


def test_a_spent_budget_stops_the_tick():
    pending = {"a": 5, "b": 9}
    with patch.object(lexical_backfill, "store_has_index", return_value=True), patch(
        "docsgpt.vectorstore.pgvector.lexical_pending_sources", return_value=pending
    ), patch.object(
        lexical_backfill, "index_source", return_value={"source_id": "a", "indexed": 5, "done": True},
    ) as index:
        lexical_backfill.index_pending_sources(limit=None, chunk_budget=5)
    assert index.call_count == 1



def test_a_source_that_failed_lately_waits_behind_the_others(monkeypatch):
    class _Redis(dict):
        def mget(self, keys):
            return [self.get(key) for key in keys]

        def set(self, key, value, ex=None):
            self[key] = value

    redis = _Redis()
    monkeypatch.setattr("docsgpt.cache.get_redis_instance", lambda: redis)
    pending = {"bad": 1, "good": 9}
    reports = {"bad": {"indexed": 0, "error": "OperationalError"}, "good": {"indexed": 9, "done": True}}
    with patch.object(lexical_backfill, "store_has_index", return_value=True), patch(
        "docsgpt.vectorstore.pgvector.lexical_pending_sources", return_value=pending
    ), patch.object(lexical_backfill, "index_source", side_effect=lambda s, max_chunks=None: dict(reports[s])) as index:
        lexical_backfill.index_pending_sources(limit=1)
        lexical_backfill.index_pending_sources(limit=1)
    assert [call.args[0] for call in index.call_args_list] == ["bad", "good"]


def test_the_backoff_needs_no_redis(monkeypatch):
    monkeypatch.setattr("docsgpt.cache.get_redis_instance", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    assert lexical_backfill._failed_recently(["a"]) == set()
    lexical_backfill._mark_failed("a")



def test_chunks_held_by_an_edit_end_the_visit_unfinished():
    store = _Store([(3, 7), (0, 7)])
    with _creating(store):
        report = lexical_backfill.index_source("s1", batch_size=5)
    assert report["indexed"] == 3 and report["locked"] and not report["done"]


def test_a_failed_keyword_phase_is_reported_and_the_side_phases_still_run(no_counts):
    from docsgpt.api.user import tasks

    with patch("docsgpt.vectorstore.lexical_backfill.ensure_lookup_index", return_value="present"), \
            patch("docsgpt.vectorstore.lexical_backfill.index_pending_sources", side_effect=ConnectionError("x")), \
            patch("docsgpt.vectorstore.lexical_backfill.backfill_side_tables",
                  return_value={"sources": [], "pending": 0}) as side, \
            patch("docsgpt.vectorstore.lexical_backfill.reconcile_vector_indexes", return_value=None) as indexes:
        report = tasks.index_lexical.run()
    assert report == {"sources": [], "error": "ConnectionError", "side_tables": {"sources": [], "pending": 0}}
    side.assert_called_once_with(chunk_counts=None)
    indexes.assert_called_once_with(chunk_counts=None)


class TestOneSweepAtATime:
    """A tick that starts while the last one still runs (a first fill of many sources) takes no second slot."""

    def test_a_tick_that_finds_another_sweep_running_returns_at_once(self):
        from docsgpt.api.user import tasks
        from docsgpt.vectorstore.index_lock import SourceBusy

        with patch("docsgpt.vectorstore.index_lock.lexical_sweep_lock",
                   side_effect=SourceBusy("Another index-lexical sweep is running")), \
                patch("docsgpt.vectorstore.lexical_backfill.ensure_lookup_index") as lookup, \
                patch("docsgpt.vectorstore.lexical_backfill.chunk_counts_for_sweep") as counts, \
                patch("docsgpt.vectorstore.lexical_backfill.index_pending_sources") as keyword, \
                patch("docsgpt.vectorstore.lexical_backfill.backfill_side_tables") as side, \
                patch("docsgpt.vectorstore.lexical_backfill.reconcile_vector_indexes") as vectors:
            assert tasks.index_lexical.run() == {"skipped": "another sweep running"}
        for phase in (lookup, counts, keyword, side, vectors):
            phase.assert_not_called()

    def test_the_phases_run_under_the_lock_and_it_is_released_after(self, no_counts):
        from contextlib import contextmanager

        from docsgpt.api.user import tasks

        events = []

        @contextmanager
        def lock():
            events.append("held")
            try:
                yield
            finally:
                events.append("released")

        with patch("docsgpt.vectorstore.index_lock.lexical_sweep_lock", lock), \
                patch("docsgpt.vectorstore.lexical_backfill.ensure_lookup_index",
                      side_effect=lambda: events.append("lookup")), \
                patch("docsgpt.vectorstore.lexical_backfill.index_pending_sources",
                      side_effect=lambda: events.append("keyword") or {"sources": []}), \
                patch("docsgpt.vectorstore.lexical_backfill.backfill_side_tables",
                      side_effect=lambda **_: events.append("side") or {"sources": []}), \
                patch("docsgpt.vectorstore.lexical_backfill.reconcile_vector_indexes",
                      side_effect=lambda **_: events.append("vectors")):
            report = tasks.index_lexical.run()
        assert events == ["held", "lookup", "keyword", "side", "vectors", "released"]
        assert report["side_tables"] == {"sources": []}

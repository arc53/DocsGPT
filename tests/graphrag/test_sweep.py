"""Tests for the beat sweep that removes graph rows of deleted sources and old tombstones."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from docsgpt.graphrag import sweep
from docsgpt.storage.db.repositories.sources import SourcesRepository


class _FakeGraphStore:
    def __init__(self, source_ids, fail_on=(), linked=False):
        self._ids = list(source_ids)
        self._fail_on = set(fail_on)
        self._linked = linked
        self.deleted = []
        self.pruned_with = None
        self.closed = False

    def source_ids(self):
        if self._linked:
            raise AssertionError("a graph linked to its sources has no orphans to look for")
        return list(self._ids)

    def sources_linked(self):
        return self._linked

    def delete_by_source(self, source_id, keep_tombstones=True):
        if source_id in self._fail_on:
            raise RuntimeError("graph db down")
        self.deleted.append((source_id, keep_tombstones))

    def prune_tombstones(self, older_than_days):
        self.pruned_with = older_than_days
        return 4

    def close(self):
        self.closed = True


@pytest.fixture
def graph_on(monkeypatch, pg_conn):
    """GraphRAG available, ``sources`` read from the test transaction; returns a store installer."""
    monkeypatch.setattr(sweep, "graphrag_available", lambda: True)

    @contextmanager
    def _connect():
        yield pg_conn

    monkeypatch.setattr("docsgpt.storage.db.engine.get_engine", lambda: SimpleNamespace(connect=_connect))

    def _install(store):
        monkeypatch.setattr("docsgpt.graphrag.store.GraphStore", lambda *a, **kw: store)
        return store

    return _install


@pytest.mark.unit
class TestSweepOrphanedGraphs:
    def test_removes_the_graph_of_a_deleted_source_and_keeps_a_live_one(self, graph_on, pg_conn):
        live = str(SourcesRepository(pg_conn).create("kept", user_id="alice")["id"])
        gone = str(uuid.uuid4())
        store = graph_on(_FakeGraphStore([live, gone]))

        result = sweep.sweep_orphaned_graphs()

        assert store.deleted == [(gone, False)]
        assert store.pruned_with == sweep.TOMBSTONE_RETENTION_DAYS == 30
        assert result == {"sources_deleted": 1, "tombstones_pruned": 4, "failed": 0}
        assert store.closed

    def test_a_graph_that_follows_its_sources_by_fk_only_prunes_tombstones(self, graph_on):
        """With the cascading source FK (M10b) a source delete takes its graph; the tombstones still age out."""
        store = graph_on(_FakeGraphStore([str(uuid.uuid4())], linked=True))

        result = sweep.sweep_orphaned_graphs()

        assert store.deleted == []
        assert result == {"sources_deleted": 0, "tombstones_pruned": 4, "failed": 0}

    def test_a_failed_delete_is_counted_and_the_rest_go_on(self, graph_on):
        first, second = str(uuid.uuid4()), str(uuid.uuid4())
        store = graph_on(_FakeGraphStore([first, second], fail_on={first}))

        result = sweep.sweep_orphaned_graphs()

        assert store.deleted == [(second, False)]
        assert result["failed"] == 1 and result["sources_deleted"] == 1

    def test_skipped_without_graphrag(self, monkeypatch):
        monkeypatch.setattr(sweep, "graphrag_available", lambda: False)

        assert sweep.sweep_orphaned_graphs()["skipped"] == "GraphRAG unavailable"

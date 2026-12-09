"""Tests for the beat sweep that removes graph rows of deleted sources and old tombstones."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from docsgpt.graphrag import sweep
from docsgpt.storage.db.repositories.auth_events import AuthEventsRepository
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
    # The graph tables in the app database unless a test says otherwise.
    monkeypatch.setattr(sweep.settings, "PGVECTOR_CONNECTION_STRING", None)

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


def _record_delete(pg_conn, source_id: str) -> None:
    AuthEventsRepository(pg_conn).insert(
        "alice", "source.deleted", metadata={"source_id": source_id}, target_id=None,
    )


@pytest.mark.unit
class TestSweepOnASeparateVectorDatabase:
    """Another instance may keep its graphs in the same vector database: only deletes this one recorded go."""

    @pytest.fixture
    def separate(self, monkeypatch):
        monkeypatch.setattr(sweep.settings, "POSTGRES_URI", "postgresql+psycopg://docsgpt@app-db:5432/docsgpt")
        monkeypatch.setattr(sweep.settings, "PGVECTOR_CONNECTION_STRING", "postgresql://docsgpt@vectors:5432/vec")

    def test_only_a_source_this_instance_recorded_deleting_loses_its_graph(self, graph_on, separate, pg_conn):
        live = str(SourcesRepository(pg_conn).create("kept", user_id="alice")["id"])
        recorded, unknown = str(uuid.uuid4()), str(uuid.uuid4())
        _record_delete(pg_conn, recorded)
        store = graph_on(_FakeGraphStore([live, recorded, unknown]))

        result = sweep.sweep_orphaned_graphs()

        assert store.deleted == [(recorded, False)]
        assert result["sources_deleted"] == 1 and result["kept_unrecorded"] == 1
        assert store.pruned_with == sweep.TOMBSTONE_RETENTION_DAYS

    def test_another_event_for_the_id_is_no_delete(self, graph_on, separate, pg_conn):
        other = str(uuid.uuid4())
        AuthEventsRepository(pg_conn).insert("alice", "source.created", metadata={"source_id": other})
        store = graph_on(_FakeGraphStore([other]))

        sweep.sweep_orphaned_graphs()

        assert store.deleted == []

    def test_the_same_database_deletes_every_orphan(self, graph_on, pg_conn, monkeypatch):
        monkeypatch.setattr(sweep.settings, "POSTGRES_URI", "postgresql+psycopg://docsgpt@db:5432/docsgpt")
        monkeypatch.setattr(sweep.settings, "PGVECTOR_CONNECTION_STRING", "postgres://docsgpt@DB/docsgpt")
        recorded, unknown = str(uuid.uuid4()), str(uuid.uuid4())
        _record_delete(pg_conn, recorded)
        store = graph_on(_FakeGraphStore([recorded, unknown]))

        result = sweep.sweep_orphaned_graphs()

        assert sorted(store.deleted) == sorted([(recorded, False), (unknown, False)])
        assert "kept_unrecorded" not in result


@pytest.mark.unit
class TestVectorDatabaseIsTheAppDatabase:
    APP = "postgresql+psycopg://docsgpt:secret@db:5432/docsgpt"

    @pytest.mark.parametrize("vectors", [
        None,
        "",
        "postgresql://docsgpt:secret@db:5432/docsgpt",
        "postgresql+psycopg://other:pw@db/docsgpt",
        "postgres://docsgpt@DB:5432/docsgpt?sslmode=require",
        "host=db port=5432 dbname=docsgpt user=docsgpt",
    ])
    def test_same(self, monkeypatch, vectors):
        monkeypatch.delenv("PGPORT", raising=False)
        monkeypatch.setattr(sweep.settings, "POSTGRES_URI", self.APP)
        monkeypatch.setattr(sweep.settings, "PGVECTOR_CONNECTION_STRING", vectors)

        assert sweep.vector_db_is_app_db()

    @pytest.mark.parametrize("vectors", [
        "postgresql://docsgpt@db:5433/docsgpt",
        "postgresql://docsgpt@db:5432/vectors",
        "postgresql://docsgpt@other-db:5432/docsgpt",
        "postgresql://docsgpt@127.0.0.1:5432/docsgpt",
        "postgresql://docsgpt@db:5432",
        "postgresql:///docsgpt",
        "service=vectors",
        "not a connection string ===",
    ])
    def test_separate(self, monkeypatch, vectors):
        monkeypatch.setattr(sweep.settings, "POSTGRES_URI", self.APP)
        monkeypatch.setattr(sweep.settings, "PGVECTOR_CONNECTION_STRING", vectors)

        assert not sweep.vector_db_is_app_db()

    def test_localhost_is_not_read_as_127_0_0_1(self, monkeypatch):
        monkeypatch.setattr(sweep.settings, "POSTGRES_URI", "postgresql+psycopg://u@localhost/docsgpt")
        monkeypatch.setattr(sweep.settings, "PGVECTOR_CONNECTION_STRING", "postgresql://u@127.0.0.1/docsgpt")

        assert not sweep.vector_db_is_app_db()

    def test_no_app_database_uri_counts_as_separate(self, monkeypatch):
        monkeypatch.setattr(sweep.settings, "POSTGRES_URI", None)
        monkeypatch.setattr(sweep.settings, "PGVECTOR_CONNECTION_STRING", "postgresql://u@db/docsgpt")

        assert not sweep.vector_db_is_app_db()

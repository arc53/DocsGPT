"""A source delete racing a graph write in the same database.

The graph tables carry cascading foreign keys to ``sources`` there. A delete
locks the source row and then, through the cascade, the graph rows; a graph
write locks graph rows first and reaches the source row only through a key
check. The delete takes the graph's per-source advisory lock first, so the two
take turns instead of deadlocking.

The live tests run without needing the pgvector extension: where the database
has no ``vector`` type (migration 0075 creates the extension when the server
has it), ``vector`` is a plain ``float8[]`` domain, which nothing exercised here
reads as a vector.
"""

from __future__ import annotations

import re
import threading
import time
import uuid
from unittest.mock import MagicMock

import psycopg
import pytest
from psycopg import errors
from sqlalchemy import create_engine, text

import docsgpt.graphrag.store as store_module
from docsgpt.graphrag.schema import source_lock_key
from docsgpt.storage.db.repositories.sources import SourcesRepository

GraphStore = store_module.GraphStore

OWNER = "owner-delete-race"
_VECTOR = re.compile(r"vector\(\d+\)")


class _Cursor:
    """A cursor that runs the graph DDL without pgvector, and can pause before a statement."""

    def __init__(self, cursor, hook=None):
        self._c = cursor
        self._hook = hook

    def execute(self, query, params=None):
        if isinstance(query, str):
            if self._hook is not None:
                self._hook(query)
            query = _VECTOR.sub("vector", query.replace("CREATE EXTENSION IF NOT EXISTS vector;", "SELECT 1;"))
        return self._c.execute(query, params)

    def __getattr__(self, name):
        return getattr(self._c, name)


class _Conn:
    def __init__(self, conn, hook=None):
        self._conn = conn
        self._hook = hook

    def cursor(self):
        return _Cursor(self._conn.cursor(), self._hook)

    def __getattr__(self, name):
        return getattr(self._conn, name)


class _Pause:
    """Hold the writer once, just before its first statement containing ``marker``."""

    def __init__(self, marker: str):
        self.marker = marker
        self.reached = threading.Event()
        self.release = threading.Event()
        self._done = False

    def __call__(self, query: str) -> None:
        if self._done or self.marker not in query:
            return
        self._done = True
        self.reached.set()
        assert self.release.wait(20), "the writer was never released"


def _dsn(info) -> str:
    password = f":{info.password}" if info.password else ""
    return f"postgresql://{info.user}{password}@{info.host}:{info.port}/{info.dbname}"


def _entity(name: str, type_: str) -> dict:
    return {"name": name, "normalized_name": name.lower(), "type": type_, "description": f"{name}.",
            "evidence": None}


@pytest.fixture
def linked(postgresql):
    """A source, the graph schema linked to ``sources``, a store on it and an engine for the delete."""
    dsn = _dsn(postgresql.info)
    engine = create_engine(dsn.replace("postgresql://", "postgresql+psycopg://", 1))
    source_id = str(uuid.uuid4())
    with engine.begin() as conn:
        SourcesRepository(conn).create("Delete race", source_id=source_id, user_id=OWNER)
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "DO $$ BEGIN IF to_regtype('vector') IS NULL THEN CREATE DOMAIN vector AS float8[]; END IF; END $$;"
        )
        GraphStore.create_schema(_Conn(conn), dimension=8, link_sources=True)
        conn.commit()
    store = GraphStore(connection_string=dsn)
    store._pool_max_size = 0
    store._tables_ensured = True
    assert store.sources_linked() is True
    try:
        yield dsn, engine, source_id, store
    finally:
        store.close()
        engine.dispose()


def _race(dsn, engine, source_id, store, writer, marker):
    """Run ``writer`` held before ``marker``, start the source delete, then let the writer go.

    Returns:
        ``(writer_error, delete_error, writer_errors_seen)``; the last lists
        what the store's reconnect wrapper caught, where a deadlock would be
        retried once.
    """
    pause = _Pause(marker)
    real_get = store._get_connection
    store._get_connection = lambda: _Conn(real_get(), pause)
    seen = []
    real_lost = store_module._is_connection_lost
    store_module._is_connection_lost = lambda exc: seen.append(type(exc)) or real_lost(exc)
    out = {"writer": None, "delete": None, "pid": None}

    def _write():
        try:
            writer()
        except Exception as exc:  # noqa: BLE001 - reported to the test
            out["writer"] = exc

    def _delete():
        try:
            with engine.begin() as conn:
                out["pid"] = conn.execute(text("SELECT pg_backend_pid()")).scalar()
                SourcesRepository(conn).delete(source_id, OWNER)
        except Exception as exc:  # noqa: BLE001 - reported to the test
            out["delete"] = exc

    try:
        writer_thread = threading.Thread(target=_write)
        writer_thread.start()
        assert pause.reached.wait(10), "the writer never reached the pause"
        delete_thread = threading.Thread(target=_delete)
        delete_thread.start()
        deadline = time.monotonic() + 10
        with psycopg.connect(dsn, autocommit=True) as monitor:
            while time.monotonic() < deadline:
                if out["pid"] is not None:
                    row = monitor.execute(
                        "SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s;", (out["pid"],)
                    ).fetchone()
                    if row and row[0] == "Lock":
                        break
                time.sleep(0.02)
        pause.release.set()
        writer_thread.join(30)
        delete_thread.join(30)
    finally:
        pause.release.set()
        store_module._is_connection_lost = real_lost
        store._get_connection = real_get
    return out["writer"], out["delete"], seen


def _rows(dsn: str, source_id: str) -> dict:
    with psycopg.connect(dsn) as conn:
        return {
            "sources": conn.execute("SELECT count(*) FROM sources WHERE id = %s;", (source_id,)).fetchone()[0],
            "nodes": conn.execute(
                "SELECT count(*) FROM graph_nodes WHERE source_id = %s;", (source_id,)
            ).fetchone()[0],
            "assertions": conn.execute(
                "SELECT count(*) FROM graph_assertions WHERE source_id = %s;", (source_id,)
            ).fetchone()[0],
        }


@pytest.mark.integration
@pytest.mark.fresh_db
def test_a_delete_waits_for_the_chunk_being_written_and_takes_its_graph(linked):
    """The chunk locks an existing node, then its first link insert checks the source key."""
    dsn, engine, sid, store = linked
    store.apply_chunk(sid, "c1", [_entity("Acme", "Organization")], [], {})

    writer_error, delete_error, seen = _race(
        dsn, engine, sid, store,
        lambda: store.apply_chunk(sid, "c2", [_entity("Acme", "Organization"), _entity("Bob", "Person")], [], {}),
        "INSERT INTO graph_node_chunks",
    )

    assert writer_error is None and delete_error is None, (writer_error, delete_error)
    assert errors.DeadlockDetected not in seen
    assert _rows(dsn, sid) == {"sources": 0, "nodes": 0, "assertions": 0}


@pytest.mark.integration
@pytest.mark.fresh_db
def test_a_delete_waits_for_a_chunk_delete_and_takes_the_graph(linked):
    """``delete_chunks`` locks assertions before nodes, the cascade nodes before assertions."""
    dsn, engine, sid, store = linked
    rel = {"source": "Acme", "target": "Bob", "type": "employs", "description": "Acme employs Bob",
           "weight": 1.0, "evidence": None}
    store.apply_chunk(sid, "c1", [_entity("Acme", "Organization"), _entity("Bob", "Person")], [rel], {})
    store.apply_chunk(sid, "c2", [_entity("Acme", "Organization")], [], {})

    writer_error, delete_error, seen = _race(
        dsn, engine, sid, store, lambda: store.delete_chunks(sid, ["c1"]), "DELETE FROM graph_node_chunks"
    )

    assert writer_error is None and delete_error is None, (writer_error, delete_error)
    assert errors.DeadlockDetected not in seen
    assert _rows(dsn, sid) == {"sources": 0, "nodes": 0, "assertions": 0}


class _Embedding:
    dimension = 8

    def embed_documents(self, texts):
        return [[0.0] * 8 for _ in texts]


def _build(monkeypatch, store, source_id, chunks, extract, workers=1):
    """Run the graph build of ``chunks`` on ``store`` with ``extract`` as the model call."""
    from docsgpt.graphrag import extraction
    from docsgpt.storage.db.source_config import SourceConfig

    monkeypatch.setattr(store_module, "GraphStore", lambda *a, **k: store)
    monkeypatch.setattr(extraction, "get_embeddings", lambda: _Embedding())
    monkeypatch.setattr(extraction, "_resolve_extraction_model", lambda config, user: "m")
    monkeypatch.setattr(extraction, "_build_extraction_llm", lambda *a, **k: object())
    monkeypatch.setattr(extraction, "_extract_chunk", extract)
    monkeypatch.setattr(extraction.settings, "GRAPHRAG_EXTRACTION_WORKERS", workers)
    return extraction._build_graph(source_id, OWNER, chunks, config=SourceConfig.parse({"kind": "graphrag"}))


def _delete_source(dsn: str, source_id: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DELETE FROM sources WHERE id = %s;", (source_id,))


def _answer(chunk_id: str) -> dict:
    return {"entities": [{"name": f"E{chunk_id}", "type": "T", "description": "d"}], "relationships": []}


@pytest.mark.integration
@pytest.mark.fresh_db
def test_a_build_whose_source_is_deleted_stops_at_the_next_write(linked, monkeypatch):
    """No second model call per remaining chunk, and no error out of the build."""
    dsn, _, sid, store = linked
    calls = []

    def extract(llm, text_, chunk_id):
        calls.append(chunk_id)
        if chunk_id == "c1":
            _delete_source(dsn, sid)
        return _answer(chunk_id)

    chunks = [{"doc_id": f"c{i}", "text": f"text {i}"} for i in range(5)]
    summary = _build(monkeypatch, store, sid, chunks, extract)

    assert calls == ["c0", "c1"]
    assert summary["source_deleted"] is True
    assert summary["chunks_processed"] == 1
    assert summary["failed_chunks"] == 0
    assert _rows(dsn, sid) == {"sources": 0, "nodes": 0, "assertions": 0}


@pytest.mark.integration
@pytest.mark.fresh_db
def test_a_build_whose_source_is_deleted_before_it_marks_a_failed_chunk_ends_cleanly(linked, monkeypatch):
    dsn, _, sid, store = linked
    calls = []

    def extract(llm, text_, chunk_id):
        calls.append(chunk_id)
        if len(calls) == 2:
            _delete_source(dsn, sid)
        return None  # the model's answer did not parse, both times

    summary = _build(monkeypatch, store, sid, [{"doc_id": "c0", "text": "text"}], extract)

    assert calls == ["c0", "c0"]
    assert summary["source_deleted"] is True
    with psycopg.connect(dsn) as conn:
        assert conn.execute(
            "SELECT count(*) FROM graph_ingest_progress WHERE source_id = %s;", (sid,)
        ).fetchone()[0] == 0


@pytest.mark.integration
@pytest.mark.fresh_db
def test_a_parallel_build_whose_source_is_deleted_drops_the_calls_not_yet_started(linked, monkeypatch):
    import concurrent.futures

    dsn, _, sid, store = linked
    calls = []
    cancelled = threading.Event()

    class _Pool(concurrent.futures.ThreadPoolExecutor):
        """Lets the held calls finish only once the build's shutdown has cancelled what had not started."""

        def shutdown(self, wait=True, *, cancel_futures=False):
            super().shutdown(wait=False, cancel_futures=cancel_futures)
            cancelled.set()
            super().shutdown(wait=wait)

    def extract(llm, text_, chunk_id):
        calls.append(chunk_id)
        if chunk_id == "c1":
            _delete_source(dsn, sid)
        elif chunk_id != "c0":
            # Both workers stay busy until the build stops, so c4 is still queued then.
            assert cancelled.wait(20), "the build never shut its pool down"
        return _answer(chunk_id)

    monkeypatch.setattr(concurrent.futures, "ThreadPoolExecutor", _Pool)

    chunks = [{"doc_id": f"c{i}", "text": f"text {i}"} for i in range(5)]
    summary = _build(monkeypatch, store, sid, chunks, extract, workers=2)

    assert summary["source_deleted"] is True
    assert "c4" not in calls
    assert len(calls) == len(set(calls))


@pytest.mark.integration
def test_the_delete_lock_is_the_graph_writers_lock(pg_conn):
    """The delete holds the key ``_lock_source`` takes, until its transaction ends."""
    source_id = str(uuid.uuid4())
    repo = SourcesRepository(pg_conn)
    repo.create("Locked", source_id=source_id, user_id=OWNER)

    assert repo.delete(source_id, OWNER) is True

    held = pg_conn.execute(
        text(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid() "
            "AND objid = (hashtext(:key)::bigint & 4294967295)::oid"
        ),
        {"key": source_lock_key(source_id)},
    ).scalar()
    assert held == 1


def _mock_store():
    store = GraphStore.__new__(GraphStore)
    cursor = MagicMock()
    cursor.fetchall.return_value = []
    conn = MagicMock()
    conn.cursor.return_value = cursor
    cursor.__enter__.return_value = cursor
    store._connection = conn
    store._get_connection = lambda: conn
    store._tables_ensured = True
    return store, cursor


def _first_statement(cursor) -> str:
    return str(cursor.execute.call_args_list[0].args[0])


@pytest.mark.unit
@pytest.mark.parametrize(
    "call",
    [lambda s: s.set_node_degrees("sid"), lambda s: s.recount_doc_freq("sid")],
    ids=["set_node_degrees", "recount_doc_freq"],
)
def test_end_of_build_updates_take_the_source_lock_first(call):
    store, cursor = _mock_store()

    call(store)

    assert "pg_advisory_xact_lock" in _first_statement(cursor)
    assert cursor.execute.call_args_list[0].args[1] == (source_lock_key("sid"),)


@pytest.mark.unit
def test_the_embedding_refresh_write_takes_the_source_lock_first():
    store, cursor = _mock_store()
    node_id = str(uuid.uuid4())
    cursor.fetchall.side_effect = [[(node_id, "Acme", "Organization", "A company.")], []]
    embedding = MagicMock()
    embedding.embed_documents.return_value = [[0.0] * 8]

    store.refresh_embeddings("sid", [node_id], [], embedding=embedding)

    calls = [(name, args) for name, args, _ in cursor.mock_calls if name in ("execute", "executemany")]
    lock = next(i for i, (name, args) in enumerate(calls) if "pg_advisory_xact_lock" in str(args[0]))
    write = next(i for i, (name, _) in enumerate(calls) if name == "executemany")
    assert lock < write
    assert calls[lock][1][1] == (source_lock_key("sid"),)

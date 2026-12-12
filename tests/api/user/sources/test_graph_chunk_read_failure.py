"""The graph chunk route tells a failed store read from a chunk that is gone.

``GraphStore._read_chunks`` swallows a failed read for its retrieval and node
detail callers; the chunk route asks it to raise instead, so a failing store
answers 400 rather than 404 "Chunk not found". These tests drive the real store
method against a fake connection, not a mock store.
"""

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask

from docsgpt.storage.db.repositories.sources import SourcesRepository


@pytest.fixture
def app():
    return Flask(__name__)


@contextmanager
def _patch_db(conn):
    @contextmanager
    def _yield():
        yield conn

    with patch("docsgpt.api.user.sources.routes.db_session", _yield), patch(
        "docsgpt.api.user.sources.routes.db_readonly", _yield
    ):
        yield


def _graphrag_source(pg_conn, user):
    src = SourcesRepository(pg_conn).create(
        "graph-src", user_id=user, type="file",
        config={"kind": "graphrag", "retrieval": {"retriever": "graphrag"}},
        directory_structure={"a.md": {"type": "text/markdown"}},
    )
    return str(src["id"])


def _store(*, fails=False, rows=(), facts_fail=False):
    """A real ``GraphStore`` on a fake connection whose chunk read fails or returns ``rows``; with ``facts_fail``
    the chunk read works and the next read (the chunk's facts) fails."""
    from docsgpt.graphrag.store import GraphStore

    store = GraphStore.__new__(GraphStore)
    cursor = MagicMock()
    if fails:
        cursor.execute.side_effect = RuntimeError("connection reset")
    elif facts_fail:
        cursor.execute.side_effect = [None, RuntimeError("connection reset")]
    cursor.fetchall.return_value = list(rows)
    conn = MagicMock()
    conn.cursor.return_value = cursor
    store._connection = conn
    store._get_connection = lambda: conn
    return store


@pytest.mark.unit
class TestReadChunksFailure:
    def test_a_failed_read_still_reads_as_no_chunks_by_default(self):
        assert _store(fails=True).get_chunk_texts("sid", ["7"]) == {}
        assert _store(fails=True).get_chunk_metadata("sid", ["7"]) == {}

    def test_a_strict_read_raises_when_the_read_fails(self):
        with pytest.raises(RuntimeError, match="connection reset"):
            _store(fails=True).get_chunk_texts("sid", ["7"], strict=True)

    def test_a_strict_read_of_a_missing_chunk_is_empty(self):
        assert _store().get_chunk_texts("sid", ["7"], strict=True) == {}


@pytest.mark.unit
class TestRelationsForChunksFailure:
    def test_a_failed_read_still_reads_as_no_facts_by_default(self):
        assert _store(fails=True).relations_for_chunks("sid", ["7"]) == {}

    def test_a_strict_read_raises_when_the_read_fails(self):
        with pytest.raises(RuntimeError, match="connection reset"):
            _store(fails=True).relations_for_chunks("sid", ["7"], strict=True)

    def test_a_strict_read_of_a_chunk_with_no_facts_is_empty(self):
        assert _store().relations_for_chunks("sid", ["7"], strict=True) == {}


@pytest.mark.unit
class TestGraphChunkRouteReadFailure:
    def _get(self, app, pg_conn, user, store, chunk_id="7"):
        from docsgpt.api.user.sources.routes import SourceGraphChunk

        sid = _graphrag_source(pg_conn, user)
        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore", return_value=store
        ), app.test_request_context(f"/api/sources/{sid}/graph/chunk/{chunk_id}"):
            from flask import request
            request.decoded_token = {"sub": user}
            return SourceGraphChunk().get(sid, chunk_id)

    def test_a_store_read_that_fails_is_400_not_404(self, app, pg_conn):
        response = self._get(app, pg_conn, "u-graph-chunk-read-fails", _store(fails=True))

        assert response.status_code == 400
        assert response.json == {"success": False}

    def test_a_facts_read_that_fails_is_400_not_a_chunk_without_facts(self, app, pg_conn):
        store = _store(facts_fail=True, rows=[("7", "chunk text", {"source": "a.md"})])
        response = self._get(app, pg_conn, "u-graph-chunk-facts-fail", store)

        assert response.status_code == 400
        assert response.json == {"success": False}

    def test_a_chunk_the_store_does_not_hold_is_still_404(self, app, pg_conn):
        response = self._get(app, pg_conn, "u-graph-chunk-read-gone", _store(), chunk_id="99")

        assert response.status_code == 404
        assert response.json["message"] == "Chunk not found"

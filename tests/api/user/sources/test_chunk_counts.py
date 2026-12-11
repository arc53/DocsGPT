"""Chunk writes keep the source's index totals (tokens, chunk_count, byte_size) current."""

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask

from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.utils import num_tokens_from_string

USER = "u-counts"


@pytest.fixture
def app():
    return Flask(__name__)


@contextmanager
def _patch_db(conn):
    @contextmanager
    def _yield():
        yield conn

    with patch("docsgpt.api.user.sources.chunks.db_readonly", _yield), patch(
        "docsgpt.api.user.sources.chunks.db_session", _yield
    ):
        yield


def _source(pg_conn) -> dict:
    repo = SourcesRepository(pg_conn)
    src = repo.create("src", user_id=USER, tokens=100, model="emb")
    repo.update(str(src["id"]), USER, {"chunk_count": 10, "byte_size": 1000})
    return src


def _totals(pg_conn, src) -> tuple:
    row = SourcesRepository(pg_conn).get(str(src["id"]), USER)
    return row["tokens"], row["chunk_count"], row["byte_size"]


def _call(app, pg_conn, store, path, method, view, **kwargs):
    with _patch_db(pg_conn), patch(
        "docsgpt.api.user.sources.chunks.get_vector_store", return_value=store
    ), patch("docsgpt.api.user.sources.chunks.settings.EMBEDDINGS_NAME", "emb"), app.test_request_context(
        path, method=method, **kwargs
    ):
        from flask import request

        request.decoded_token = {"sub": USER}
        return view()


def test_adding_a_chunk_adds_its_counts(app, pg_conn):
    from docsgpt.api.user.sources.chunks import AddChunk

    src = _source(pg_conn)
    store = MagicMock()
    store.add_chunk.return_value = "new"
    text = "héllo world"
    response = _call(
        app, pg_conn, store, "/api/add_chunk", "POST", lambda: AddChunk().post(),
        json={"id": str(src["id"]), "text": text},
    )
    assert response.status_code == 201
    assert _totals(pg_conn, src) == (100 + num_tokens_from_string(text), 11, 1000 + len(text.encode()))


def test_editing_a_chunk_moves_the_counts_by_the_difference(app, pg_conn):
    from docsgpt.api.user.sources.chunks import UpdateChunk

    src = _source(pg_conn)
    store = MagicMock()
    store.get_chunks.return_value = [{"doc_id": "c", "text": "old", "metadata": {}}]
    store.update_chunk.return_value = "c"
    new = "a much longer replacement text"
    response = _call(
        app, pg_conn, store, "/api/update_chunk", "PUT", lambda: UpdateChunk().put(),
        json={"id": str(src["id"]), "chunk_id": "c", "text": new},
    )
    assert response.status_code == 200
    tokens = 100 + num_tokens_from_string(new) - num_tokens_from_string("old")
    assert _totals(pg_conn, src) == (tokens, 10, 1000 + len(new) - 3)


def test_a_title_only_edit_leaves_the_counts(app, pg_conn):
    from docsgpt.api.user.sources.chunks import UpdateChunk

    src = _source(pg_conn)
    store = MagicMock()
    store.get_chunks.return_value = [{"doc_id": "c", "text": "old", "metadata": {}}]
    store.update_chunk.return_value = "c"
    _call(
        app, pg_conn, store, "/api/update_chunk", "PUT", lambda: UpdateChunk().put(),
        json={"id": str(src["id"]), "chunk_id": "c", "metadata": {"title": "T"}},
    )
    assert _totals(pg_conn, src) == (100, 10, 1000)


def test_deleting_a_chunk_removes_its_counts(app, pg_conn):
    from docsgpt.api.user.sources.chunks import DeleteChunk

    src = _source(pg_conn)
    store = MagicMock()
    store.get_chunks.return_value = [{"doc_id": "c", "text": "gone text", "metadata": {}}]
    store.delete_chunk.return_value = True
    response = _call(
        app, pg_conn, store, f"/api/delete_chunk?id={src['id']}&chunk_id=c", "DELETE",
        lambda: DeleteChunk().delete(),
    )
    assert response.status_code == 200
    assert _totals(pg_conn, src) == (100 - num_tokens_from_string("gone text"), 9, 1000 - 9)


def test_a_failed_delete_leaves_the_counts(app, pg_conn):
    from docsgpt.api.user.sources.chunks import DeleteChunk

    src = _source(pg_conn)
    store = MagicMock()
    store.get_chunks.return_value = [{"doc_id": "c", "text": "t", "metadata": {}}]
    store.delete_chunk.return_value = False
    _call(
        app, pg_conn, store, f"/api/delete_chunk?id={src['id']}&chunk_id=c", "DELETE",
        lambda: DeleteChunk().delete(),
    )
    assert _totals(pg_conn, src) == (100, 10, 1000)


class TestModelMismatch:
    """A chunk write on a source built by another embedding model is refused: re-ingest to edit."""

    def _old_source(self, pg_conn) -> dict:
        return SourcesRepository(pg_conn).create("src", user_id=USER, model="old-model")

    def test_add_is_refused_with_a_stable_code(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import AddChunk

        src = self._old_source(pg_conn)
        store = MagicMock()
        response = _call(
            app, pg_conn, store, "/api/add_chunk", "POST", lambda: AddChunk().post(),
            json={"id": str(src["id"]), "text": "x"},
        )
        assert response.status_code == 409
        assert response.json["code"] == "embedding_model_mismatch"
        assert response.json["source_model"] == "old-model" and response.json["current_model"] == "emb"
        store.add_chunk.assert_not_called()

    def test_edit_is_refused(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import UpdateChunk

        src = self._old_source(pg_conn)
        store = MagicMock()
        response = _call(
            app, pg_conn, store, "/api/update_chunk", "PUT", lambda: UpdateChunk().put(),
            json={"id": str(src["id"]), "chunk_id": "c", "text": "y"},
        )
        assert response.status_code == 409 and response.json["code"] == "embedding_model_mismatch"
        store.update_chunk.assert_not_called()

    def test_a_file_source_is_told_to_reingest(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import AddChunk

        src = self._old_source(pg_conn)
        response = _call(
            app, pg_conn, MagicMock(), "/api/add_chunk", "POST", lambda: AddChunk().post(),
            json={"id": str(src["id"]), "text": "x"},
        )
        assert "Re-ingest it" in response.json["error"]

    def test_a_wiki_without_a_model_is_told_to_edit_a_page_or_reembed(self, app, pg_conn):
        """A wiki can't be re-ingested, and one without a recorded model was built by the legacy model."""
        from docsgpt.api.user.sources.chunks import UpdateChunk

        src = SourcesRepository(pg_conn).create("wiki", user_id=USER, type="wiki")
        store = MagicMock()
        response = _call(
            app, pg_conn, store, "/api/update_chunk", "PUT", lambda: UpdateChunk().put(),
            json={"id": str(src["id"]), "chunk_id": "c", "text": "x"},
        )
        assert response.status_code == 409 and response.json["code"] == "embedding_model_mismatch"
        assert response.json["source_model"] == "huggingface_sentence-transformers/all-mpnet-base-v2"
        assert "Re-ingest" not in response.json["error"]
        assert "edit one of its pages" in response.json["error"] and "docsgpt reembed" in response.json["error"]
        store.update_chunk.assert_not_called()

    def test_delete_still_works(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import DeleteChunk

        src = self._old_source(pg_conn)
        store = MagicMock()
        store.get_chunks.return_value = [{"doc_id": "c", "text": "t", "metadata": {}}]
        store.delete_chunk.return_value = True
        response = _call(
            app, pg_conn, store, f"/api/delete_chunk?id={src['id']}&chunk_id=c", "DELETE",
            lambda: DeleteChunk().delete(),
        )
        assert response.status_code == 200

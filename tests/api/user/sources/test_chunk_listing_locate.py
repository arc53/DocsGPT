"""``GET /api/get_chunks?locate=``: where a chunk now sits in the list, for a reader following an edit to a new id.

A store without an in-place update (Milvus; the base ``update_chunk``) re-adds an edited chunk under a new id at
the end of its own order. The list keeps each document's chunks together, so a chunk added by hand to a document
that isn't last in the list lands at the end of its document's chunks: neither where it was nor last.
"""

from contextlib import contextmanager
from unittest.mock import patch

import pytest
from flask import Flask

from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.vectorstore.base import BaseVectorStore

USER = "u-locate"
DOC_A = "00000000-0000-0000-0000-00000000000a"
DOC_B = "00000000-0000-0000-0000-00000000000b"


class _AddDeleteStore(BaseVectorStore):
    """An in-memory store that edits as the base class does: add the new copy, delete the old."""

    def __init__(self, chunks):
        super().__init__()
        self.chunks = list(chunks)
        self.next_id = 100

    def search(self, *args, **kwargs):
        return []

    def add_texts(self, texts, metadatas=None, *args, **kwargs):
        return [self.add_chunk(text, metadata) for text, metadata in zip(texts, metadatas or [{}] * len(texts))]

    def get_chunks(self):
        return [dict(chunk) for chunk in self.chunks]

    def add_chunk(self, text, metadata=None, *args, **kwargs):
        self.next_id += 1
        self.chunks.append({"doc_id": f"c{self.next_id}", "text": text, "metadata": dict(metadata or {})})
        return f"c{self.next_id}"

    def delete_chunk(self, chunk_id, *args, **kwargs):
        before = len(self.chunks)
        self.chunks = [chunk for chunk in self.chunks if chunk["doc_id"] != chunk_id]
        return len(self.chunks) < before


@pytest.fixture
def app():
    return Flask(__name__)


@contextmanager
def _patch_db(conn):
    @contextmanager
    def _yield():
        yield conn

    with patch("docsgpt.api.user.sources.chunks.db_readonly", _yield), \
            patch("docsgpt.api.user.sources.chunks.db_session", _yield):
        yield


def _list(app, pg_conn, store, query):
    from docsgpt.api.user.sources.chunks import GetChunks

    src = SourcesRepository(pg_conn).create("src", user_id=USER)
    with _patch_db(pg_conn), patch("docsgpt.api.user.sources.chunks.get_vector_store", return_value=store), \
            app.test_request_context(f"/api/get_chunks?id={src['id']}{query}"):
        from flask import request

        request.decoded_token = {"sub": USER}
        response = GetChunks().get()
    assert response.status_code == 200
    return response.json


def _edited_store():
    """Document A: two parsed chunks and two added by hand; document B after it. ``m1`` is then edited."""
    store = _AddDeleteStore([
        {"doc_id": "a1", "text": "A one", "metadata": {"doc_id": DOC_A, "ordinal": 0}},
        {"doc_id": "a2", "text": "A two", "metadata": {"doc_id": DOC_A, "ordinal": 1}},
        {"doc_id": "m1", "text": "note one", "metadata": {"doc_id": DOC_A, "chunk_origin": "manual"}},
        {"doc_id": "m2", "text": "note two", "metadata": {"doc_id": DOC_A, "chunk_origin": "manual"}},
        {"doc_id": "b1", "text": "B one", "metadata": {"doc_id": DOC_B, "ordinal": 0}},
    ])
    new_id = store.update_chunk("m1", "note one, edited", {"doc_id": DOC_A, "chunk_origin": "manual"})
    return store, new_id


def test_an_edited_chunk_added_by_hand_is_neither_where_it_was_nor_last(app, pg_conn):
    store, new_id = _edited_store()
    ids = [chunk["doc_id"] for chunk in _list(app, pg_conn, store, "&per_page=10")["chunks"]]
    assert new_id != "m1"
    assert ids == ["a1", "a2", "m2", new_id, "b1"]


def test_locate_returns_the_page_that_holds_the_chunk_and_its_place(app, pg_conn):
    store, new_id = _edited_store()
    body = _list(app, pg_conn, store, f"&per_page=1&page=3&locate={new_id}")
    assert body["position"] == 4 and body["page"] == 4
    assert [chunk["doc_id"] for chunk in body["chunks"]] == [new_id]
    assert body["total"] == 5


def test_locate_on_a_larger_page_returns_the_page_it_is_on(app, pg_conn):
    store, new_id = _edited_store()
    body = _list(app, pg_conn, store, f"&per_page=2&locate={new_id}")
    assert body["position"] == 4 and body["page"] == 2
    assert [chunk["doc_id"] for chunk in body["chunks"]] == ["m2", new_id]


def test_a_chunk_the_list_does_not_hold_has_no_position_and_the_page_asked_for(app, pg_conn):
    store, _new_id = _edited_store()
    body = _list(app, pg_conn, store, "&per_page=1&page=2&locate=m1&search=B one")
    assert body["position"] is None and body["page"] == 2


def test_without_locate_there_is_no_position(app, pg_conn):
    store, _new_id = _edited_store()
    assert _list(app, pg_conn, store, "&per_page=1")["position"] is None

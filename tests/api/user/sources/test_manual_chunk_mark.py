"""The ``manual_chunks`` mark of a source: what the file tree knows of its chunks added by hand (D23)."""

from contextlib import contextmanager
from unittest.mock import patch

import pytest
from flask import Flask

from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.vectorstore.base import BaseVectorStore


@pytest.fixture
def app():
    return Flask(__name__)


def _yield_conn(conn):
    @contextmanager
    def _yield():
        yield conn

    return _yield


class _Store:
    """An index in memory, listing its chunks, and counting each listing."""

    def __init__(self, chunks=()):
        self.chunks = {c["doc_id"]: c for c in chunks}
        self.listings = 0
        self.next_id = 0

    def get_chunks(self):
        self.listings += 1
        return [dict(c, metadata=dict(c["metadata"])) for c in self.chunks.values()]

    def add_chunk(self, text, metadata):
        self.next_id += 1
        cid = f"new{self.next_id}"
        self.chunks[cid] = {"doc_id": cid, "text": text, "metadata": dict(metadata)}
        return cid

    def delete_chunk(self, chunk_id):
        return self.chunks.pop(chunk_id, None) is not None

    def delete_chunks(self, chunk_ids):
        return sum(1 for cid in chunk_ids if self.delete_chunk(cid))

    def update_chunk(self, chunk_id, text, metadata):
        self.chunks[chunk_id] = {"doc_id": chunk_id, "text": text, "metadata": dict(metadata)}
        return chunk_id

    def clear_parent_text(self, chunk_ids):
        return []


def _manual(cid, source):
    return {"doc_id": cid, "text": f"hand {cid}", "metadata": {"source": source, "chunk_origin": "manual"}}


def _fetched(cid, source):
    return {"doc_id": cid, "text": f"file {cid}", "metadata": {"source": source}}


def _source(pg_conn, user, tree=None):
    return SourcesRepository(pg_conn).create(
        "src", user_id=user, directory_structure=tree or {"a.md": {"type": "text/markdown"}},
    )


def _mark(pg_conn, src, user):
    """The source's mark, its entries less their ``tokens`` (counted in ``TestTheTreeReadsTheMark``)."""
    mark = (SourcesRepository(pg_conn).get(str(src["id"]), user)["metadata"] or {}).get("manual_chunks")
    if isinstance(mark, list):
        return [{k: v for k, v in entry.items() if k != "tokens"} for entry in mark]
    return mark


@contextmanager
def _chunk_api(app, pg_conn, user, store, path, method, json=None):
    with patch("docsgpt.api.user.sources.chunks.db_readonly", _yield_conn(pg_conn)), patch(
        "docsgpt.api.user.sources.chunks.db_session", _yield_conn(pg_conn),
    ), patch("docsgpt.api.user.sources.chunks.get_vector_store", return_value=store), app.test_request_context(
        path, method=method, json=json,
    ):
        from flask import request
        request.decoded_token = {"sub": user}
        yield


def _add(app, pg_conn, user, src, store, source):
    from docsgpt.api.user.sources.chunks import AddChunk

    body = {"id": str(src["id"]), "text": "by hand", "metadata": {"source": source}}
    with _chunk_api(app, pg_conn, user, store, "/api/add_chunk", "POST", body):
        response = AddChunk().post()
    assert response.status_code == 201
    return response.json["chunk_id"]


def _delete(app, pg_conn, user, src, store, chunk_id):
    from docsgpt.api.user.sources.chunks import DeleteChunk

    with _chunk_api(app, pg_conn, user, store, f"/api/delete_chunk?id={src['id']}&chunk_id={chunk_id}", "DELETE"):
        response = DeleteChunk().delete()
    assert response.status_code == 200


def _edit(app, pg_conn, user, src, store, chunk_id, metadata, text=None):
    from docsgpt.api.user.sources.chunks import UpdateChunk

    body = {"id": str(src["id"]), "chunk_id": chunk_id, "metadata": metadata}
    if text is not None:
        body["text"] = text
    with _chunk_api(app, pg_conn, user, store, "/api/update_chunk", "PUT", body):
        response = UpdateChunk().put()
    assert response.status_code == 200


def _tree(app, pg_conn, user, src, store):
    from docsgpt.api.user.sources.routes import DirectoryStructure

    with patch("docsgpt.api.user.sources.routes.db_readonly", _yield_conn(pg_conn)), patch(
        "docsgpt.api.user.sources.routes.db_session", _yield_conn(pg_conn),
    ), patch("docsgpt.api.user.sources.chunks.db_session", _yield_conn(pg_conn)), patch(
        "docsgpt.api.user.sources.routes.get_vector_store", return_value=store,
    ), app.test_request_context(f"/api/directory_structure?id={src['id']}"):
        from flask import request
        request.decoded_token = {"sub": user}
        response = DirectoryStructure().get()
    assert response.status_code == 200
    return response.json


class TestTheMarkFollowsTheChunks:
    def test_an_add_records_what_the_tree_needs_of_the_chunk(self, app, pg_conn):
        user = "u-mark-add"
        src = _source(pg_conn, user)
        store = _Store()

        _add(app, pg_conn, user, src, store, "a.md")
        _add(app, pg_conn, user, src, store, "gone.md")

        assert _mark(pg_conn, src, user) == [{"source": "a.md"}, {"source": "gone.md"}]

    def test_an_add_to_a_source_marked_before_the_entries_keeps_the_old_mark(self, app, pg_conn):
        """A plain ``true`` does not say which chunks there are: the tree reads them once and replaces it."""
        user = "u-mark-add-legacy"
        src = _source(pg_conn, user)
        SourcesRepository(pg_conn).set_metadata_key(str(src["id"]), user, "manual_chunks", True)

        _add(app, pg_conn, user, src, _Store([_manual("m1", "a.md")]), "gone.md")

        assert _mark(pg_conn, src, user) is True

    def test_deleting_the_last_hand_added_chunk_clears_the_mark(self, app, pg_conn):
        user = "u-mark-delete"
        src = _source(pg_conn, user)
        store = _Store([_fetched("f1", "a.md")])
        first = _add(app, pg_conn, user, src, store, "a.md")
        second = _add(app, pg_conn, user, src, store, "gone.md")

        _delete(app, pg_conn, user, src, store, first)
        assert _mark(pg_conn, src, user) == [{"source": "gone.md"}]
        _delete(app, pg_conn, user, src, store, second)
        assert _mark(pg_conn, src, user) is None

    def test_deleting_a_fetched_chunk_leaves_the_mark(self, app, pg_conn):
        user = "u-mark-delete-fetched"
        src = _source(pg_conn, user)
        store = _Store([_fetched("f1", "a.md")])
        _add(app, pg_conn, user, src, store, "gone.md")

        _delete(app, pg_conn, user, src, store, "f1")

        assert _mark(pg_conn, src, user) == [{"source": "gone.md"}]

    def test_deleting_a_chunk_of_a_source_marked_before_the_entries_writes_them(self, app, pg_conn):
        user = "u-mark-delete-legacy"
        src = _source(pg_conn, user)
        SourcesRepository(pg_conn).set_metadata_key(str(src["id"]), user, "manual_chunks", True)
        store = _Store([_manual("m1", "a.md"), _manual("m2", "gone.md")])

        _delete(app, pg_conn, user, src, store, "m1")

        assert _mark(pg_conn, src, user) == [{"source": "gone.md"}]

    def test_an_edit_of_a_hand_added_chunk_counts_its_new_text_in_its_entry(self, app, pg_conn):
        """An edit changes only the text and title, so the chunk keeps its file and its entry takes the new tokens."""
        from docsgpt.utils import num_tokens_from_string

        user = "u-mark-edit"
        src = _source(pg_conn, user)
        store = _Store()
        chunk = _add(app, pg_conn, user, src, store, "a.md")
        text = "a much longer text than the chunk had when it was added by hand"

        _edit(app, pg_conn, user, src, store, chunk, {"source": "gone.md"}, text=text)

        mark = SourcesRepository(pg_conn).get(str(src["id"]), user)["metadata"]["manual_chunks"]
        assert mark == [{"source": "a.md", "tokens": num_tokens_from_string(text)}]


def _try_add(app, pg_conn, user, src, store, source):
    from docsgpt.api.user.sources.chunks import AddChunk

    body = {"id": str(src["id"]), "text": "by hand", "metadata": {"source": source}}
    with _chunk_api(app, pg_conn, user, store, "/api/add_chunk", "POST", body):
        return AddChunk().post()


class TestAnAddMarksTheSourceFirst:
    """A chunk stored without its mark would be dropped by the next full rebuild, which reads the mark."""

    def test_the_mark_is_written_before_the_chunk(self, app, pg_conn):
        user = "u-mark-first"
        src = _source(pg_conn, user)
        store = _Store()
        marks = []
        add = store.add_chunk
        store.add_chunk = lambda text, metadata: marks.append(_mark(pg_conn, src, user)) or add(text, metadata)

        _add(app, pg_conn, user, src, store, "gone.md")

        assert marks == [[{"source": "gone.md"}]]

    def test_a_mark_that_cannot_be_written_stores_no_chunk(self, app, pg_conn):
        user = "u-mark-first-fails"
        src = _source(pg_conn, user)
        store = _Store()

        with patch.object(SourcesRepository, "add_manual_chunk_entry", side_effect=RuntimeError("db down")):
            response = _try_add(app, pg_conn, user, src, store, "gone.md")

        assert response.status_code == 500
        assert store.chunks == {}

    def test_a_mark_that_updates_no_row_stores_no_chunk(self, app, pg_conn):
        user = "u-mark-first-no-row"
        src = _source(pg_conn, user)
        store = _Store()

        with patch.object(SourcesRepository, "add_manual_chunk_entry", return_value=False):
            response = _try_add(app, pg_conn, user, src, store, "gone.md")

        assert response.status_code == 500
        assert store.chunks == {}

    def test_a_chunk_that_cannot_be_stored_leaves_no_stray_entry(self, app, pg_conn):
        user = "u-mark-first-store-fails"
        src = _source(pg_conn, user)
        store = _Store([_manual("m1", "a.md"), _fetched("f1", "a.md")])
        SourcesRepository(pg_conn).set_metadata_key(str(src["id"]), user, "manual_chunks", [{"source": "a.md"}])

        def _fails(text, metadata):
            raise RuntimeError("index down")

        store.add_chunk = _fails
        response = _try_add(app, pg_conn, user, src, store, "gone.md")

        assert response.status_code == 500
        assert set(store.chunks) == {"m1", "f1"}
        assert _mark(pg_conn, src, user) == [{"source": "a.md"}]

    def test_invalid_metadata_still_answers_400_and_leaves_no_stray_entry(self, app, pg_conn):
        from docsgpt.vectorstore.base import InvalidChunkMetadataError

        user = "u-mark-first-invalid"
        src = _source(pg_conn, user)
        store = _Store()

        def _rejects(text, metadata):
            raise InvalidChunkMetadataError("bad key")

        store.add_chunk = _rejects
        response = _try_add(app, pg_conn, user, src, store, "gone.md")

        assert response.status_code == 400
        assert _mark(pg_conn, src, user) is None

    def test_when_the_index_cannot_be_listed_either_the_entry_stays(self, app, pg_conn):
        """An extra entry is harmless, and the next rebuild drops it; a mark cleared wrongly would lose chunks."""
        user = "u-mark-first-unlisted"
        src = _source(pg_conn, user)
        store = _FailingListing()
        SourcesRepository(pg_conn).set_metadata_key(str(src["id"]), user, "manual_chunks", [{"source": "a.md"}])

        def _fails(text, metadata):
            raise RuntimeError("index down")

        # Its lenient ``get_chunks`` answers ``[]``: read as "no chunks", the mark would be cleared.
        store.add_chunk = _fails
        response = _try_add(app, pg_conn, user, src, store, "gone.md")

        assert response.status_code == 500
        assert _mark(pg_conn, src, user) == [{"source": "a.md"}, {"source": "gone.md"}]


class _FailingListing(BaseVectorStore):
    """A real store's shape whose listing fails: ``get_chunks`` logs it and answers ``[]``, as several stores do."""

    def __init__(self):
        super().__init__()
        self.deleted = []

    def add_texts(self, texts, metadatas=None, *args, **kwargs):
        raise NotImplementedError

    def _scan_chunks(self):
        raise RuntimeError("the index is unreachable")

    def delete_chunks(self, chunk_ids):
        self.deleted.extend(chunk_ids)
        return len(self.deleted)


class TestRemovingTheHandAddedChunks:
    def test_a_listing_that_fails_removes_nothing_and_keeps_the_mark(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import remove_manual_chunks

        user = "u-mark-remove-unlisted"
        src = _source(pg_conn, user)
        SourcesRepository(pg_conn).set_metadata_key(str(src["id"]), user, "manual_chunks", [{"source": "a.md"}])
        store = _FailingListing()

        with app.app_context(), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store", return_value=store,
        ), patch("docsgpt.api.user.sources.chunks.db_session", _yield_conn(pg_conn)), pytest.raises(RuntimeError):
            remove_manual_chunks(SourcesRepository(pg_conn).get(str(src["id"]), user))

        assert store.deleted == []
        assert _mark(pg_conn, src, user) == [{"source": "a.md"}]

    def _remove(self, app, pg_conn, user, src, store):
        from docsgpt.api.user.sources.chunks import remove_manual_chunks

        with app.app_context(), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store", return_value=store,
        ), patch("docsgpt.api.user.sources.chunks.db_session", _yield_conn(pg_conn)):
            return remove_manual_chunks(SourcesRepository(pg_conn).get(str(src["id"]), user))

    def test_they_go_in_one_delete_of_the_store(self, app, pg_conn):
        """On FAISS each delete call saves the whole index: one call saves it once."""
        user = "u-mark-remove-batch"
        src = _source(pg_conn, user)
        SourcesRepository(pg_conn).set_metadata_key(str(src["id"]), user, "manual_chunks", True)
        store = _Store([_manual("m1", "a.md"), _manual("m2", "gone.md"), _manual("m3", "b.md"), _fetched("f1", "a.md")])
        calls = []
        store.delete_chunk = lambda cid: calls.append([cid]) or bool(store.chunks.pop(cid, None))
        store.delete_chunks = lambda ids: calls.append(list(ids)) or sum(bool(store.chunks.pop(c, None)) for c in ids)

        assert self._remove(app, pg_conn, user, src, store) == 3

        assert calls == [["m1", "m2", "m3"]]
        assert set(store.chunks) == {"f1"}
        assert _mark(pg_conn, src, user) is None

    def test_a_delete_that_falls_short_keeps_the_mark_of_the_chunks_left(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import ManualChunksLeft

        user = "u-mark-remove-short"
        src = _source(pg_conn, user)
        SourcesRepository(pg_conn).set_metadata_key(str(src["id"]), user, "manual_chunks", True)
        store = _Store([_manual("m1", "a.md"), _manual("m2", "gone.md")])
        store.delete_chunks = lambda ids: int(store.delete_chunk("m1"))

        with pytest.raises(ManualChunksLeft) as short:
            self._remove(app, pg_conn, user, src, store)

        assert (short.value.removed, short.value.left) == (1, 1)

        assert set(store.chunks) == {"m2"}
        assert _mark(pg_conn, src, user) == [{"source": "gone.md"}]


class TestTheTreeReadsTheMark:
    def test_the_tree_counts_unattached_chunks_without_reading_the_index(self, app, pg_conn):
        user = "u-mark-tree"
        src = _source(pg_conn, user, {"docs": {"a.md": {"type": "text/markdown"}}})
        store = _Store([_fetched("f1", "docs/a.md")])
        for source in ("docs/a.md", "gone.md", "src"):
            _add(app, pg_conn, user, src, store, source)
        store.listings = 0

        data = _tree(app, pg_conn, user, src, store)

        assert data["manual_chunks"] == {"total": 3, "unattached": 2, "unattached_tokens": 4}
        assert store.listings == 0

    def test_a_tree_open_reads_the_index_once_for_a_source_marked_before_the_entries(self, app, pg_conn):
        user = "u-mark-tree-legacy"
        src = _source(pg_conn, user)
        SourcesRepository(pg_conn).set_metadata_key(str(src["id"]), user, "manual_chunks", True)
        store = _Store([_manual("m1", "a.md"), _manual("m2", "gone.md"), _fetched("f1", "a.md")])

        first = _tree(app, pg_conn, user, src, store)
        second = _tree(app, pg_conn, user, src, store)

        assert first["manual_chunks"] == second["manual_chunks"] == {
            "total": 2, "unattached": 1, "unattached_tokens": 3,
        }
        assert store.listings == 1
        assert _mark(pg_conn, src, user) == [{"source": "a.md"}, {"source": "gone.md"}]

    def test_a_source_marked_before_the_entries_that_holds_none_is_unmarked(self, app, pg_conn):
        user = "u-mark-tree-none"
        src = _source(pg_conn, user)
        SourcesRepository(pg_conn).set_metadata_key(str(src["id"]), user, "manual_chunks", True)
        store = _Store([_fetched("f1", "a.md")])

        data = _tree(app, pg_conn, user, src, store)

        assert "manual_chunks" not in data
        assert _mark(pg_conn, src, user) is None

    def test_a_busy_source_marked_before_the_entries_is_read_but_not_rewritten(self, app, pg_conn):
        """The rewrite holds the source's lock, so no add or delete runs between the reading and the writing."""
        from docsgpt.vectorstore.index_lock import SourceBusy

        user = "u-mark-tree-busy"
        src = _source(pg_conn, user)
        SourcesRepository(pg_conn).set_metadata_key(str(src["id"]), user, "manual_chunks", True)
        store = _Store([_manual("m1", "gone.md")])

        @contextmanager
        def _busy(source_id, **kwargs):
            raise SourceBusy(source_id)
            yield

        with patch("docsgpt.api.user.sources.routes.source_index_lock", _busy):
            data = _tree(app, pg_conn, user, src, store)

        assert data["manual_chunks"] == {"total": 1, "unattached": 1, "unattached_tokens": 3}
        assert _mark(pg_conn, src, user) is True

"""The chunk API and what a failed rebuild in place carries of a source's chunks added by hand (D23).

A rebuild in place that fails part way leaves the chunks it carries in ``sources.remote_files``, and its retry
embeds them again. Removing, editing or deleting a chunk added by hand takes it out of that record as well.
"""

from contextlib import contextmanager
from unittest.mock import patch

import pytest
from flask import Flask

from docsgpt.parser import incremental
from docsgpt.storage.db.repositories.sources import SourcesRepository


@pytest.fixture
def app():
    return Flask(__name__)


@pytest.fixture(autouse=True)
def in_place(monkeypatch):
    """A store that rebuilds in place, the only kind that leaves such a record."""
    monkeypatch.setattr("docsgpt.core.settings.settings.VECTOR_STORE", "mongodb")


def _yield_conn(conn):
    @contextmanager
    def _yield():
        yield conn

    return _yield


class _Store:
    """An index in memory, its chunks listed with the store's ``source_id``, as the stores list them."""

    def __init__(self, source_id, chunks=()):
        self.source_id = source_id
        self.chunks = {c["doc_id"]: c for c in chunks}

    def get_chunks(self):
        return [
            dict(c, metadata={**c["metadata"], "source_id": self.source_id}) for c in self.chunks.values()
        ]

    def delete_chunk(self, chunk_id):
        return self.chunks.pop(chunk_id, None) is not None

    def delete_chunks(self, chunk_ids):
        return sum(1 for cid in chunk_ids if self.delete_chunk(cid))

    def update_chunk(self, chunk_id, text, metadata):
        self.chunks[chunk_id] = {"doc_id": chunk_id, "text": text, "metadata": dict(metadata)}
        return chunk_id

    def clear_parent_text(self, chunk_ids):
        return []


def _hand(cid):
    return {"doc_id": cid, "text": f"hand {cid}", "metadata": {"source": "notes", "chunk_origin": "manual"}}


def _carried(chunk):
    """A chunk as a rebuild carries it: its text and metadata, with no id and no ``source_id``."""
    return {"text": chunk["text"], "metadata": dict(chunk["metadata"])}


KEPT_PATHS = {"a.md": [{"text": "file a", "metadata": {"source": "a.md"}}]}


def _source(pg_conn, user, remote_files):
    repo = SourcesRepository(pg_conn)
    src = repo.create("src", user_id=user, directory_structure={"a.md": {"type": "text/markdown"}})
    if remote_files is not None:
        repo.update(str(src["id"]), user, {"remote_files": remote_files})
    return repo.get(str(src["id"]), user)


def _carry(*chunks):
    return {"kind": incremental.REBUILD_CARRY_KIND, "paths": KEPT_PATHS, "manual": [_carried(c) for c in chunks]}


def _remote_files(pg_conn, src):
    return SourcesRepository(pg_conn).get_remote_files(str(src["id"]))


@contextmanager
def _chunk_api(app, pg_conn, user, store, path="/", method="GET", json=None):
    with patch("docsgpt.api.user.sources.chunks.db_readonly", _yield_conn(pg_conn)), patch(
        "docsgpt.api.user.sources.chunks.db_session", _yield_conn(pg_conn),
    ), patch("docsgpt.api.user.sources.chunks.get_vector_store", return_value=store), app.test_request_context(
        path, method=method, json=json,
    ):
        from flask import request
        request.decoded_token = {"sub": user}
        yield


def _delete(app, pg_conn, user, src, store, chunk_id):
    from docsgpt.api.user.sources.chunks import DeleteChunk

    path = f"/api/delete_chunk?id={src['id']}&chunk_id={chunk_id}"
    with _chunk_api(app, pg_conn, user, store, path, "DELETE"):
        return DeleteChunk().delete()


def _edit(app, pg_conn, user, src, store, chunk_id, text):
    from docsgpt.api.user.sources.chunks import UpdateChunk

    body = {"id": str(src["id"]), "chunk_id": chunk_id, "text": text}
    with _chunk_api(app, pg_conn, user, store, "/api/update_chunk", "PUT", body):
        return UpdateChunk().put()


def _remove(app, pg_conn, user, src, store):
    from docsgpt.api.user.sources.chunks import remove_manual_chunks

    with _chunk_api(app, pg_conn, user, store):
        return remove_manual_chunks(src)


@contextmanager
def _record_write_fails():
    def _fail(self, *args, **kwargs):
        raise RuntimeError("database down")

    with patch.object(SourcesRepository, "update", _fail):
        yield


class TestTheHelper:
    def test_it_takes_the_listed_chunk_out_of_the_record_and_leaves_the_rest(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import _forget_carried_manual_chunks

        user = "u-carry-one"
        m1, m2 = _hand("m1"), _hand("m2")
        src = _source(pg_conn, user, _carry(m1, m2))
        store = _Store(str(src["id"]), [m1, m2])
        listed = next(c for c in store.get_chunks() if c["doc_id"] == "m1")

        with _chunk_api(app, pg_conn, user, store):
            assert _forget_carried_manual_chunks(src, [listed]) == [_carried(m1)]

        assert _remote_files(pg_conn, src) == {
            "kind": incremental.REBUILD_CARRY_KIND, "paths": KEPT_PATHS, "manual": [_carried(m2)],
        }

    def test_with_no_chunks_named_it_empties_the_list_and_keeps_the_record(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import _forget_carried_manual_chunks

        user = "u-carry-all"
        m1, m2 = _hand("m1"), _hand("m2")
        src = _source(pg_conn, user, _carry(m1, m2))

        with _chunk_api(app, pg_conn, user, _Store(str(src["id"]))):
            assert _forget_carried_manual_chunks(src) == [_carried(m1), _carried(m2)]

        assert _remote_files(pg_conn, src) == {
            "kind": incremental.REBUILD_CARRY_KIND, "paths": KEPT_PATHS, "manual": [],
        }

    @pytest.mark.parametrize("remote_files", [
        None,
        {"kind": "content", "format": 1, "files": {"a.md": {"text_sha": "x"}}},
    ])
    def test_another_manifest_is_left_alone(self, app, pg_conn, remote_files):
        from docsgpt.api.user.sources.chunks import _forget_carried_manual_chunks

        user = "u-carry-other"
        src = _source(pg_conn, user, remote_files)

        with _chunk_api(app, pg_conn, user, _Store(str(src["id"]))), patch.object(
            SourcesRepository, "update", side_effect=AssertionError("written"),
        ), patch.object(SourcesRepository, "get_remote_files", side_effect=AssertionError("read whole")):
            assert _forget_carried_manual_chunks(src) == []

        assert _remote_files(pg_conn, src) == remote_files

    @pytest.mark.parametrize("vector_store", ["faiss", "pgvector", "qdrant"])
    def test_a_store_that_never_rebuilds_in_place_reads_nothing(self, app, pg_conn, monkeypatch, vector_store):
        from docsgpt.api.user.sources.chunks import _forget_carried_manual_chunks

        monkeypatch.setattr("docsgpt.core.settings.settings.VECTOR_STORE", vector_store)
        user = "u-carry-store"
        src = _source(pg_conn, user, None)

        with _chunk_api(app, pg_conn, user, _Store(str(src["id"]))), patch(
            "docsgpt.api.user.sources.chunks.db_session", side_effect=AssertionError("read"),
        ):
            assert _forget_carried_manual_chunks(src) == []


class TestTheChunkWrites:
    def test_a_delete_of_a_chunk_added_by_hand_takes_it_out_of_the_record(self, app, pg_conn):
        user = "u-carry-delete"
        m1, m2 = _hand("m1"), _hand("m2")
        src = _source(pg_conn, user, _carry(m1, m2))
        store = _Store(str(src["id"]), [m1])

        assert _delete(app, pg_conn, user, src, store, "m1").status_code == 200

        assert _remote_files(pg_conn, src)["manual"] == [_carried(m2)]

    def test_an_edit_of_a_chunk_added_by_hand_takes_its_old_self_out_of_the_record(self, app, pg_conn):
        user = "u-carry-edit"
        m1, m2 = _hand("m1"), _hand("m2")
        src = _source(pg_conn, user, _carry(m1, m2))
        store = _Store(str(src["id"]), [m1])

        assert _edit(app, pg_conn, user, src, store, "m1", "hand m1, edited").status_code == 200

        assert store.chunks["m1"]["text"] == "hand m1, edited"
        assert _remote_files(pg_conn, src)["manual"] == [_carried(m2)]

    def test_a_delete_of_a_fetched_chunk_leaves_the_record(self, app, pg_conn):
        user = "u-carry-fetched"
        m1 = _hand("m1")
        fetched = {"doc_id": "f1", "text": "file a", "metadata": {"source": "a.md"}}
        src = _source(pg_conn, user, _carry(m1))
        store = _Store(str(src["id"]), [fetched, m1])

        assert _delete(app, pg_conn, user, src, store, "f1").status_code == 200

        assert _remote_files(pg_conn, src) == _carry(m1)

    def test_a_removal_counts_the_chunks_only_the_record_holds_once_each(self, app, pg_conn):
        user = "u-carry-remove"
        m1, m2 = _hand("m1"), _hand("m2")
        # m1 is in the half-built index and the record; m2 only in the record, twice.
        src = _source(pg_conn, user, _carry(m1, m2, m2))
        store = _Store(str(src["id"]), [m1])

        assert _remove(app, pg_conn, user, src, store) == 2

        assert store.chunks == {}
        assert _remote_files(pg_conn, src) == {
            "kind": incremental.REBUILD_CARRY_KIND, "paths": KEPT_PATHS, "manual": [],
        }

    def test_a_removal_with_no_record_counts_what_it_deleted(self, app, pg_conn):
        user = "u-carry-remove-none"
        src = _source(pg_conn, user, None)
        store = _Store(str(src["id"]), [_hand("m1")])

        assert _remove(app, pg_conn, user, src, store) == 1
        assert _remote_files(pg_conn, src) is None


class TestARecordWriteThatFails:
    """The record goes first: a chunk deleted or edited while it still carries the old one would come back."""

    def test_a_delete_fails_and_deletes_nothing(self, app, pg_conn):
        user = "u-carry-delete-fails"
        m1 = _hand("m1")
        src = _source(pg_conn, user, _carry(m1))
        store = _Store(str(src["id"]), [m1])

        with _record_write_fails():
            assert _delete(app, pg_conn, user, src, store, "m1").status_code == 500

        assert list(store.chunks) == ["m1"]
        assert _remote_files(pg_conn, src) == _carry(m1)
        # Once the database is back, the same delete takes it out of both.
        assert _delete(app, pg_conn, user, src, store, "m1").status_code == 200
        assert store.chunks == {} and _remote_files(pg_conn, src)["manual"] == []

    def test_an_edit_fails_and_changes_nothing(self, app, pg_conn):
        user = "u-carry-edit-fails"
        m1 = _hand("m1")
        src = _source(pg_conn, user, _carry(m1))
        store = _Store(str(src["id"]), [m1])

        with _record_write_fails():
            assert _edit(app, pg_conn, user, src, store, "m1", "edited").status_code == 500

        assert store.chunks["m1"]["text"] == "hand m1"
        assert _remote_files(pg_conn, src) == _carry(m1)

    def test_an_edit_the_store_fails_puts_the_chunk_back_in_the_record(self, app, pg_conn):
        """A store that edits by deleting and adding again can lose the chunk: the record keeps its old self."""
        user = "u-carry-edit-store-fails"
        m1, m2 = _hand("m1"), _hand("m2")
        src = _source(pg_conn, user, _carry(m1, m2))
        store = _Store(str(src["id"]), [m1])

        def _lost(chunk_id, text, metadata):
            store.chunks.pop(chunk_id)
            raise RuntimeError("add failed")

        store.update_chunk = _lost
        assert _edit(app, pg_conn, user, src, store, "m1", "edited").status_code == 500

        assert sorted(c["text"] for c in _remote_files(pg_conn, src)["manual"]) == ["hand m1", "hand m2"]

    def test_a_removal_raises_and_deletes_nothing(self, app, pg_conn):
        user = "u-carry-remove-fails"
        m1, m2 = _hand("m1"), _hand("m2")
        src = _source(pg_conn, user, _carry(m1, m2))
        store = _Store(str(src["id"]), [m1])

        with _record_write_fails(), pytest.raises(RuntimeError, match="database down"):
            _remove(app, pg_conn, user, src, store)

        assert list(store.chunks) == ["m1"]
        assert _remote_files(pg_conn, src) == _carry(m1, m2)

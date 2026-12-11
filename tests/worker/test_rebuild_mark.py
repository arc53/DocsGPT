"""The ``manual_chunks`` mark a full rebuild leaves on its source: the chunks added by hand it carried (D23).

A rebuild replaces the whole index, so once its index is live it writes the mark from what it carried: a
list of their entries, or no mark when it carried none. A rebuild that never read the index, or whose index
never went live, leaves the mark as it was.
"""

from __future__ import annotations

from typing import List

import pytest

from docsgpt import worker
from docsgpt.parser import incremental
from docsgpt.storage.db.repositories.sources import SourcesRepository
from tests.worker.test_basic_store_contract import client, drive_sync, use_basic_store  # noqa: F401 - fixtures
from tests.worker.test_document_tracer import (  # noqa: F401 - fixtures
    NOTES_URL,
    OWNER,
    SETUP_URL,
    SOURCE_ID,
    _hand_chunk,
    _notes_page,
    _setup_page,
    _site,
    fake_web,
    remote_world,
)
from tests.worker.test_rebuild_carry import HAND, _manual, in_place  # noqa: F401 - fixtures

#: The entry of the chunk ``_hand_chunk`` adds under ``tracer``.
ENTRY = {"source": "tracer"}
#: A mark that no rebuild of these sources would write.
WRONG = [{"source": "tracer"}, {"source": "nowhere"}]


def _mark(world):
    return (SourcesRepository(world.pg).get(SOURCE_ID, OWNER)["metadata"] or {}).get("manual_chunks")


def _set_mark(world, value) -> None:
    SourcesRepository(world.pg).set_metadata_key(SOURCE_ID, OWNER, "manual_chunks", value)


@pytest.fixture
def website(remote_world, fake_web):  # noqa: F811
    """A Website source of two pages, ingested; ``rebuild()`` syncs it whole."""
    fake_web({SETUP_URL: _setup_page(), NOTES_URL: _notes_page()})
    remote_world.ingest("website", _site(SETUP_URL, NOTES_URL))

    def rebuild():
        remote_world.forget_manifest()
        return remote_world.sync("website", _site(SETUP_URL, NOTES_URL))

    remote_world.rebuild = rebuild
    return remote_world


@pytest.mark.unit
class TestARemoteRebuildWritesTheMark:

    @pytest.mark.parametrize("staged", [False, True])
    def test_it_lists_the_chunks_it_carried_in_place_of_a_legacy_true(self, website, staged):
        website.staged = staged
        _hand_chunk(website, HAND, None, "tracer")
        assert _mark(website) is True

        website.rebuild()

        assert _manual(website) == [HAND]
        assert _mark(website) == [ENTRY]

    def test_it_corrects_a_list_that_names_chunks_the_index_lacks(self, website):
        _hand_chunk(website, HAND, None, "tracer")
        _set_mark(website, WRONG)

        website.rebuild()

        assert _mark(website) == [ENTRY]

    def test_it_drops_the_mark_when_the_index_held_none(self, website):
        _set_mark(website, WRONG)

        website.rebuild()

        assert _manual(website) == []
        assert _mark(website) is None

    @pytest.mark.parametrize("why", ["unreadable", "unlistable"])
    def test_it_drops_the_mark_when_it_could_carry_nothing(self, website, monkeypatch, why):
        """An index that can never be read, or a store that cannot list: the rebuilt index holds none."""
        _hand_chunk(website, HAND, None, "tracer")
        if why == "unreadable":
            monkeypatch.setattr(worker, "_open_index_to_carry", lambda source_id: None)
        else:
            def _cannot_list(*args, **kwargs):
                raise NotImplementedError("this store cannot list its chunks")

            monkeypatch.setattr(incremental, "carried_chunks", _cannot_list)

        website.rebuild()

        assert _manual(website) == []
        assert _mark(website) is None

    def test_one_that_already_matches_is_not_written_again(self, website, monkeypatch):
        _hand_chunk(website, HAND, None, "tracer")
        website.rebuild()
        assert _mark(website) == [ENTRY]
        keys: List[str] = []
        for name in ("set_metadata_key", "remove_metadata_key"):
            original = getattr(SourcesRepository, name)

            def _recording(self, source_id, user_id, key, *args, _original=original):
                keys.append(key)
                return _original(self, source_id, user_id, key, *args)

            monkeypatch.setattr(SourcesRepository, name, _recording)

        website.rebuild()

        assert "manual_chunks" not in keys
        assert _mark(website) == [ENTRY]

    def test_a_rebuild_with_no_mark_never_opens_the_index_nor_writes_one(self, website, monkeypatch):
        def _down(source_id):
            raise RuntimeError("storage down")

        monkeypatch.setattr(worker, "_open_index_to_carry", _down)

        website.rebuild()

        assert _mark(website) is None


@pytest.mark.unit
class TestARebuildThatNeverWentLive:
    """The index it would have replaced is still there, with the chunks the mark names: it stays."""

    @pytest.mark.parametrize("staged", [False, True])
    def test_a_refused_one_leaves_the_mark(self, website, monkeypatch, staged):
        website.staged = staged
        _hand_chunk(website, HAND, None, "tracer")
        _set_mark(website, WRONG)
        monkeypatch.setattr(worker, "upload_index", lambda full_path, file_data: {"status": "skipped", "reason": "wiki"})

        result = website.rebuild()

        assert result["status"] == "skipped"
        assert _mark(website) == WRONG

    @pytest.mark.parametrize("staged", [False, True])
    def test_a_failed_one_leaves_the_mark(self, website, staged):
        website.staged = staged
        _hand_chunk(website, HAND, None, "tracer")
        _set_mark(website, WRONG)
        website.fail_after = 1

        with pytest.raises(RuntimeError):
            website.rebuild()

        assert _mark(website) == WRONG


@pytest.mark.unit
def test_a_retry_in_place_marks_every_chunk_it_restores_from_the_carry_record(in_place, fake_web):  # noqa: F811
    """A delete during the failed rebuild rewrote the mark from the half-built index: the retry writes it back."""
    fake_web({SETUP_URL: _setup_page(), NOTES_URL: _notes_page()})
    in_place.ingest("website", _site(SETUP_URL, NOTES_URL))
    _hand_chunk(in_place, HAND, None, "tracer")
    in_place.forget_manifest()
    in_place.fail_after = 1
    with pytest.raises(RuntimeError):
        in_place.sync("website", _site(SETUP_URL, NOTES_URL))
    assert _manual(in_place) == []
    SourcesRepository(in_place.pg).remove_metadata_key(SOURCE_ID, OWNER, "manual_chunks")

    in_place.fail_after = None
    in_place.sync("website", _site(SETUP_URL, NOTES_URL))

    assert _manual(in_place) == [HAND]
    assert _mark(in_place) == [ENTRY]


@pytest.mark.unit
class TestAConnectorRebuildWritesTheMark:

    def _mark(self, pg_conn, source_id):
        return (SourcesRepository(pg_conn).get(source_id, "dave")["metadata"] or {}).get("manual_chunks")

    def _force_rebuild(self, pg_conn, source_id, mark) -> None:
        SourcesRepository(pg_conn).set_metadata_key(source_id, "dave", "manual_chunks", mark)
        assert worker._save_source_sync_state(source_id, remote_files=None, fingerprint=None)

    def test_it_lists_the_chunks_it_carried(self, drive_sync, pg_conn):  # noqa: F811
        loader, store, sync = drive_sync
        sync()
        store.add_chunk(HAND, {"source": "tracer", "chunk_origin": "manual"})
        self._force_rebuild(pg_conn, store.source_id, True)

        sync()

        assert [c["text"] for c in store.get_chunks()].count(HAND) == 1
        assert self._mark(pg_conn, store.source_id) == [ENTRY]

    def test_it_drops_the_mark_when_the_index_held_none(self, drive_sync, pg_conn):  # noqa: F811
        loader, store, sync = drive_sync
        sync()
        self._force_rebuild(pg_conn, store.source_id, WRONG)

        sync()

        assert self._mark(pg_conn, store.source_id) is None

    def test_a_retry_in_place_marks_the_chunks_it_restores(self, drive_sync, pg_conn, monkeypatch):  # noqa: F811
        loader, store, sync = drive_sync
        sync()
        store.add_chunk(HAND, {"source": "tracer", "chunk_origin": "manual"})
        self._force_rebuild(pg_conn, store.source_id, True)
        embed = worker.embed_and_store_documents

        def _fails_part_way(docs, *args, **kwargs):
            store.delete_index()
            store.add_texts([docs[0].page_content], [dict(docs[0].metadata)])
            raise RuntimeError("embedding service down")

        monkeypatch.setattr(worker, "embed_and_store_documents", _fails_part_way)
        with pytest.raises(RuntimeError):
            sync()
        assert self._mark(pg_conn, store.source_id) is True
        SourcesRepository(pg_conn).remove_metadata_key(store.source_id, "dave", "manual_chunks")

        monkeypatch.setattr(worker, "embed_and_store_documents", embed)
        sync()

        assert [c["text"] for c in store.get_chunks()].count(HAND) == 1
        assert self._mark(pg_conn, store.source_id) == [ENTRY]

"""What a full rebuild of a remote source carries over from the index it replaces, and how it records it.

A rebuild keeps the chunks of the files it could not fetch and every chunk added by hand (D1, D23). On a store
that rebuilds in place (Milvus, Elasticsearch, MongoDB) it keeps them in ``sources.remote_files`` until its index
is stored, so a rebuild that fails part way loses none of them.
"""

from __future__ import annotations

from typing import List

import pytest
import requests

from docsgpt import worker
from docsgpt.parser.ingest_resume import chunk_fingerprint
from docsgpt.storage.db.repositories.sources import SourcesRepository
from tests.worker.test_basic_store_contract import client, drive_sync, use_basic_store  # noqa: F401 - fixtures
from tests.worker.test_document_tracer import (  # noqa: F401 - fixtures
    NOTES_URL,
    SETUP_URL,
    SOURCE_ID,
    _hand_chunk,
    _notes_page,
    _setup_page,
    _site,
    fake_web,
    remote_world,
)

HAND = "A note added by hand to no page at all."


def _manual(world) -> List[str]:
    return [c["text"] for c in world.store().get_chunks() if c["metadata"].get("chunk_origin") == "manual"]


@pytest.fixture
def in_place(remote_world, monkeypatch):  # noqa: F811
    """The world on a basic-tier store: its rebuild deletes the live chunks before it embeds."""
    monkeypatch.setattr("docsgpt.core.settings.settings.VECTOR_STORE", "mongodb")
    remote_world.staged = False
    embedded: List[List[str]] = []
    embed = worker.embed_and_store_documents

    def _recording(docs, *args, **kwargs):
        embedded.append([d.page_content for d in docs])
        return embed(docs, *args, **kwargs)

    monkeypatch.setattr(worker, "embed_and_store_documents", _recording)
    remote_world.embed_calls = embedded
    return remote_world


@pytest.mark.unit
class TestAFailedRebuildInPlace:

    def test_its_retry_keeps_the_chunks_added_by_hand_and_resumes_the_same_chunk_list(
        self, in_place, fake_web,  # noqa: F811
    ):
        sites = {SETUP_URL: _setup_page(), NOTES_URL: _notes_page()}
        fake_web(sites)
        in_place.ingest("website", _site(SETUP_URL, NOTES_URL))
        _hand_chunk(in_place, HAND, None, "tracer")

        in_place.forget_manifest()
        in_place.fail_after = 1
        with pytest.raises(RuntimeError):
            in_place.sync("website", _site(SETUP_URL, NOTES_URL))
        assert _manual(in_place) == []  # gone from the half-built index, kept on the row

        in_place.fail_after = None
        in_place.sync("website", _site(SETUP_URL, NOTES_URL))

        assert _manual(in_place) == [HAND]
        first, retry = in_place.embed_calls[-2:]
        # The same chunks in the same order: the embed resumes where the failed one stopped.
        assert chunk_fingerprint(first) == chunk_fingerprint(retry)
        # Stored whole: the row no longer keeps them, and a later rebuild reads the index.
        raw = SourcesRepository(in_place.pg).get_remote_files(SOURCE_ID)
        assert not (isinstance(raw, dict) and raw.get("kind") == worker.REBUILD_CARRY_KIND)
        in_place.forget_manifest()
        in_place.sync("website", _site(SETUP_URL, NOTES_URL))
        assert _manual(in_place) == [HAND]

    def test_its_retry_keeps_a_page_whose_fetch_still_fails(self, in_place, fake_web):  # noqa: F811
        sites = {SETUP_URL: _setup_page(), NOTES_URL: _notes_page()}
        fake_web(sites)
        in_place.ingest("website", _site(SETUP_URL, NOTES_URL))
        notes = sorted(c["text"] for c in in_place.store().get_chunks() if c["metadata"].get("url") == NOTES_URL)

        in_place.forget_manifest()
        sites[NOTES_URL] = requests.Timeout("read timed out")
        in_place.fail_after = 1
        with pytest.raises(RuntimeError):
            in_place.sync("website", _site(SETUP_URL, NOTES_URL))
        in_place.fail_after = None
        in_place.sync("website", _site(SETUP_URL, NOTES_URL))

        kept = sorted(c["text"] for c in in_place.store().get_chunks() if c["metadata"].get("url") == NOTES_URL)
        assert notes and kept == notes

    def test_a_connector_retry_keeps_the_chunks_added_by_hand(
        self, drive_sync, client, pg_conn, monkeypatch,  # noqa: F811
    ):
        loader, store, sync = drive_sync
        sync()
        store.add_chunk(HAND, {"source": "tracer", "chunk_origin": "manual"})
        SourcesRepository(pg_conn).set_metadata_key(store.source_id, "dave", "manual_chunks", True)
        assert worker._save_source_sync_state(store.source_id, remote_files=None, fingerprint=None)
        embed = worker.embed_and_store_documents

        def _fails_part_way(docs, *args, **kwargs):
            store.delete_index()
            store.add_texts([docs[0].page_content], [dict(docs[0].metadata)])
            raise RuntimeError("embedding service down")

        monkeypatch.setattr(worker, "embed_and_store_documents", _fails_part_way)
        with pytest.raises(RuntimeError):
            sync()
        assert HAND not in [c["text"] for c in store.get_chunks()]

        monkeypatch.setattr(worker, "embed_and_store_documents", embed)
        sync()
        assert [c["text"] for c in store.get_chunks()].count(HAND) == 1

    def test_a_staged_rebuild_keeps_nothing_on_the_row(self, remote_world, fake_web):  # noqa: F811
        remote_world.staged = True
        sites = {SETUP_URL: _setup_page(), NOTES_URL: _notes_page()}
        fake_web(sites)
        remote_world.ingest("website", _site(SETUP_URL, NOTES_URL))
        _hand_chunk(remote_world, HAND, None, "tracer")

        remote_world.forget_manifest()
        remote_world.fail_after = 1
        with pytest.raises(RuntimeError):
            remote_world.sync("website", _site(SETUP_URL, NOTES_URL))

        # The live index was never touched: nothing to keep elsewhere.
        assert SourcesRepository(remote_world.pg).get_remote_files(SOURCE_ID) is None
        assert _manual(remote_world) == [HAND]


@pytest.mark.unit
def test_a_rebuild_of_an_index_holding_two_copies_of_each_chunk_carries_one(remote_world, fake_web):  # noqa: F811
    """A Qdrant promote whose delete kept failing leaves both point sets: the next rebuild must not keep both."""
    remote_world.staged = True
    sites = {SETUP_URL: _setup_page(), NOTES_URL: _notes_page()}
    fake_web(sites)
    remote_world.ingest("website", _site(SETUP_URL, NOTES_URL))
    _hand_chunk(remote_world, HAND, None, "tracer")
    store = remote_world.store()
    for chunk in list(store.get_chunks()):
        store.add_chunk(chunk["text"], dict(chunk["metadata"]))
    notes = sorted({c["text"] for c in store.get_chunks() if c["metadata"].get("url") == NOTES_URL})

    remote_world.forget_manifest()
    sites[NOTES_URL] = requests.Timeout("read timed out")
    remote_world.sync("website", _site(SETUP_URL, NOTES_URL))

    assert _manual(remote_world) == [HAND]
    kept = sorted(c["text"] for c in remote_world.store().get_chunks() if c["metadata"].get("url") == NOTES_URL)
    assert notes and kept == notes


@pytest.mark.unit
class TestWhenARebuildReadsTheIndex:
    """It reads the index it replaces only for something to carry: a file to keep, or a chunk added by hand."""

    @pytest.fixture
    def unreadable(self, remote_world, fake_web, monkeypatch):  # noqa: F811
        sites = {SETUP_URL: _setup_page(), NOTES_URL: _notes_page()}
        fake_web(sites)
        remote_world.ingest("website", _site(SETUP_URL, NOTES_URL))

        def _down(source_id):
            raise RuntimeError("storage down")

        monkeypatch.setattr(worker, "_open_index_to_carry", _down)
        remote_world.forget_manifest()
        return remote_world

    def test_with_nothing_to_carry_it_never_opens_the_index(self, unreadable):
        result = unreadable.sync("website", _site(SETUP_URL, NOTES_URL))

        assert "incremental" not in result
        assert {c["metadata"].get("url") for c in unreadable.store().get_chunks()} == {SETUP_URL, NOTES_URL}

    def test_with_chunks_added_by_hand_a_read_that_fails_stops_the_rebuild(self, unreadable):
        _hand_chunk(unreadable, HAND, None, "tracer")
        before = sorted(c["text"] for c in unreadable.store().get_chunks())

        with pytest.raises(RuntimeError, match="storage down"):
            unreadable.sync("website", _site(SETUP_URL, NOTES_URL))

        assert sorted(c["text"] for c in unreadable.store().get_chunks()) == before


@pytest.mark.unit
class TestTheTokensOfARebuild:
    """A rebuild's token total counts the chunks added by hand it carries, as the chunk API counted them in."""

    def test_a_remote_rebuild_counts_them(self, remote_world, fake_web, monkeypatch):  # noqa: F811
        from docsgpt.parser.tokenization import count_tokens_windowed

        sites = {SETUP_URL: _setup_page(), NOTES_URL: _notes_page()}
        fake_web(sites)
        remote_world.ingest("website", _site(SETUP_URL, NOTES_URL))
        uploaded: List[int] = []
        upload = worker.upload_index

        def _recording(full_path, file_data):
            uploaded.append(int(file_data["tokens"]))
            return upload(full_path, file_data)

        monkeypatch.setattr(worker, "upload_index", _recording)
        remote_world.forget_manifest()
        remote_world.sync("website", _site(SETUP_URL, NOTES_URL))
        _hand_chunk(remote_world, HAND, None, "tracer")
        remote_world.forget_manifest()
        remote_world.sync("website", _site(SETUP_URL, NOTES_URL))

        assert uploaded[1] - uploaded[0] == count_tokens_windowed(HAND)

    def test_a_connector_rebuild_counts_them(self, drive_sync, pg_conn):  # noqa: F811
        from docsgpt.parser.tokenization import count_tokens_windowed

        loader, store, sync = drive_sync
        sync()
        tokens = SourcesRepository(pg_conn).get(store.source_id, "dave")["tokens"]
        store.add_chunk(HAND, {"source": "tracer", "chunk_origin": "manual"})
        SourcesRepository(pg_conn).set_metadata_key(store.source_id, "dave", "manual_chunks", True)
        assert worker._save_source_sync_state(store.source_id, remote_files=None, fingerprint=None)

        sync()

        after = SourcesRepository(pg_conn).get(store.source_id, "dave")["tokens"]
        assert int(after) - int(tokens) == count_tokens_windowed(HAND)


@pytest.mark.unit
def test_a_page_kept_by_a_rebuild_under_new_settings_is_recorded_without_its_validators(
    remote_world, fake_web,  # noqa: F811
):
    """It was not read again, so the next sync must fetch it whole rather than take a 304 for the old text."""
    sites = {SETUP_URL: _setup_page(), NOTES_URL: _notes_page()}
    fake_web(sites)
    remote_world.ingest("website", _site(SETUP_URL, NOTES_URL))
    raw = dict(SourcesRepository(remote_world.pg).get_remote_files(SOURCE_ID))
    notes = next(path for path in raw["files"] if "notes" in path)
    raw["files"][notes] = {**raw["files"][notes], "fetch": {"doc_key": NOTES_URL, "etag": '"v1"'}}
    raw["settings"] = "the chunking settings before"
    assert worker._save_source_sync_state(SOURCE_ID, remote_files=raw)

    sites[NOTES_URL] = requests.Timeout("read timed out")
    remote_world.sync("website", _site(SETUP_URL, NOTES_URL))

    record = SourcesRepository(remote_world.pg).get_remote_files(SOURCE_ID)["files"][notes]
    assert record.get("text_sha") and "fetch" not in record

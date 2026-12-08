"""Chunk edits between a rebuild in place that failed part way and its retry.

A rebuild in place (Milvus, Elasticsearch, MongoDB) keeps the chunks added by hand it carries in
``sources.remote_files`` until its index is stored, and its retry embeds them from there. A removal, an edit
or a delete of a chunk added by hand made in between must take the chunk out of that record too, or the retry
brings it back.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import List
from unittest.mock import patch

import pytest
from flask import Flask

from docsgpt import worker
from docsgpt.parser import incremental
from docsgpt.storage.db.repositories.sources import SourcesRepository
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
from tests.worker.test_rebuild_carry import in_place  # noqa: F401 - fixture

HAND = "A note added by hand to no page at all."
OTHER = "A second note added by hand."
EDITED = "The note, edited after the rebuild failed."


def _manual(world) -> List[str]:
    return sorted(c["text"] for c in world.store().get_chunks() if c["metadata"].get("chunk_origin") == "manual")


def _record(world) -> dict:
    raw = SourcesRepository(world.pg).get_remote_files(SOURCE_ID)
    assert isinstance(raw, dict) and raw.get("kind") == worker.REBUILD_CARRY_KIND
    return raw


@contextmanager
def _chunk_api(world, path: str, method: str, json=None):
    """A chunk API request as the source's owner, its database reads and writes on the test's connection."""

    @contextmanager
    def _same_conn():
        yield world.pg

    with patch("docsgpt.api.user.sources.chunks.db_readonly", _same_conn), patch(
        "docsgpt.api.user.sources.chunks.db_session", _same_conn,
    ), Flask(__name__).test_request_context(path, method=method, json=json):
        from flask import request

        request.decoded_token = {"sub": OWNER}
        yield


@pytest.fixture
def half_built(in_place, fake_web):  # noqa: F811
    """A rebuild in place that failed after its pages and the first chunk added by hand: ``HAND`` is in the
    half-built index, ``OTHER`` only in the record the rebuild left."""
    sites = {SETUP_URL: _setup_page(), NOTES_URL: _notes_page()}
    fake_web(sites)
    in_place.ingest("website", _site(SETUP_URL, NOTES_URL))
    pages = len(in_place.store().get_chunks())
    _hand_chunk(in_place, HAND, None, "tracer")
    _hand_chunk(in_place, OTHER, None, "tracer")

    in_place.forget_manifest()
    in_place.fail_after = pages + 1
    with pytest.raises(RuntimeError):
        in_place.sync("website", _site(SETUP_URL, NOTES_URL))
    in_place.fail_after = None
    assert _manual(in_place) == [HAND]
    assert sorted(c["text"] for c in _record(in_place)["manual"]) == [HAND, OTHER]
    return in_place


def _retry(world) -> None:
    world.sync("website", _site(SETUP_URL, NOTES_URL))


@pytest.mark.unit
class TestBetweenAFailedRebuildInPlaceAndItsRetry:

    def test_the_index_and_the_record_name_a_chunk_added_by_hand_by_one_identity(self, half_built):
        """The chunk API knows a carried chunk by its listing; the record holds it as the rebuild carried it."""
        listed = next(c for c in half_built.store().get_chunks() if c["text"] == HAND)
        carried = next(c for c in _record(half_built)["manual"] if c["text"] == HAND)

        assert listed["metadata"].get("source_id") == SOURCE_ID
        assert "source_id" not in carried["metadata"]
        assert incremental.chunk_identity(listed) == incremental.chunk_identity(carried)

    def test_removing_the_chunks_added_by_hand_keeps_the_retry_from_bringing_them_back(self, half_built):
        from docsgpt.api.user.sources.chunks import remove_manual_chunks

        doc = SourcesRepository(half_built.pg).get(SOURCE_ID, OWNER)
        with _chunk_api(half_built, "/api/manage_source", "POST"):
            removed = remove_manual_chunks(doc)

        # HAND was in the index and in the record, OTHER only in the record: each counted once.
        assert removed == 2
        assert _record(half_built)["manual"] == []
        _retry(half_built)
        assert _manual(half_built) == []

    def test_an_edit_of_a_chunk_added_by_hand_leaves_one_copy_with_its_new_text(self, half_built):
        from docsgpt.api.user.sources.chunks import UpdateChunk

        chunk_id = next(c["doc_id"] for c in half_built.store().get_chunks() if c["text"] == HAND)
        body = {"id": SOURCE_ID, "chunk_id": chunk_id, "text": EDITED}
        with _chunk_api(half_built, "/api/update_chunk", "PUT", body):
            response = UpdateChunk().put()
        assert response.status_code == 200

        _retry(half_built)
        assert _manual(half_built) == sorted([EDITED, OTHER])

    def test_a_deleted_chunk_added_by_hand_stays_gone_and_the_others_are_still_carried(self, half_built):
        from docsgpt.api.user.sources.chunks import DeleteChunk

        chunk_id = next(c["doc_id"] for c in half_built.store().get_chunks() if c["text"] == HAND)
        with _chunk_api(half_built, f"/api/delete_chunk?id={SOURCE_ID}&chunk_id={chunk_id}", "DELETE"):
            response = DeleteChunk().delete()
        assert response.status_code == 200

        _retry(half_built)
        assert _manual(half_built) == [OTHER]

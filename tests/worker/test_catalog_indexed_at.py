"""``source_documents.indexed_at`` moves only when a document's text is indexed again.

The citation reader compares it with the answer's time ("Indexed <date>, after
this answer"), so a write that indexed nothing must not move it: the stamp
pass and a catalog repair create rows without a date, and a metadata-only
rewrite or a file a full rebuild carries without reading it keep the row's.
"""

from __future__ import annotations

import datetime
from unittest.mock import patch

import pytest
from flask import Flask
from sqlalchemy import text

from docsgpt import worker
from docsgpt.parser import incremental
from docsgpt.retriever.labels import chunk_key
from tests.api.user.sources.test_chunks import _patch_db
from tests.worker.test_document_tracer import (  # noqa: F401 - fixtures
    NOTES_URL,
    SETUP_URL,
    SOURCE_ID,
    _notes_page,
    _setup_page,
    _site,
    fake_web,
    remote_world,
)
from tests.worker.test_stamp_documents import UPLOAD_CHUNKS, _upload_source, faiss_store  # noqa: F401

WHEN = datetime.datetime(2026, 11, 1, 9, 30, tzinfo=datetime.timezone.utc)
#: What a source indexed before document identity lacks on its chunks: the stamp pass writes the first
#: two back, the page loader writes the last two on every page and the stamp pass can't recover them.
_IDENTITY = ("doc_id", "doc_key")
_UNRECOVERED = ("media_type", "origin")


def _indexed_at(pg_conn, source_id: str) -> dict:
    rows = pg_conn.execute(
        text("SELECT doc_key, indexed_at FROM source_documents WHERE source_id = CAST(:id AS uuid)"),
        {"id": source_id},
    ).fetchall()
    return {row[0]: row[1] for row in rows}


def _as_before_identity(world) -> None:
    """Make an ingested website source look like one indexed before document identity, then stamp it."""
    store = world.store()
    for chunk in store.chunks.values():
        for name in (*_IDENTITY, *_UNRECOVERED):
            chunk["metadata"].pop(name, None)
    world.pg.execute(text("DELETE FROM source_documents WHERE source_id = CAST(:id AS uuid)"), {"id": SOURCE_ID})
    # The manifest's metadata hashes, as the release before identity computed them.
    manifest = incremental._manifest_object(world.pg.execute(
        text("SELECT remote_files FROM sources WHERE id = CAST(:id AS uuid)"), {"id": SOURCE_ID},
    ).scalar())
    by_path = incremental.chunks_by_path(store, key=lambda meta: meta.get("file_path") or meta.get("source"))
    for path, record in manifest["files"].items():
        chunks = by_path.get(path) or []
        record.update(incremental.file_hashes(
            [chunk["text"] for chunk in chunks], [incremental._metadata_of(chunk) for chunk in chunks],
        ))
    assert worker._save_source_sync_state(SOURCE_ID, remote_files=manifest)
    with patch.object(worker, "_stamp_rewrites_in_place", return_value=True):
        report = worker.stamp_source_documents(SOURCE_ID)
    assert report["status"] == "stamped", report


@pytest.mark.unit
class TestTheStampPass:
    def test_it_creates_rows_without_an_index_date(self, faiss_store, pg_conn, patch_worker_db):  # noqa: F811
        source_id = _upload_source(pg_conn)
        faiss_store(source_id, UPLOAD_CHUNKS)

        assert worker.stamp_source_documents(source_id)["status"] == "stamped"

        dates = _indexed_at(pg_conn, source_id)
        assert dates and set(dates.values()) == {None}

    def test_an_old_answer_citing_a_stamped_document_shows_no_index_date(
        self, faiss_store, pg_conn, patch_worker_db,  # noqa: F811
    ):
        """Finding 1: the reader said "Indexed <stamp time>, after this answer" for nothing indexed."""
        from flask import request

        from docsgpt.api.user.sources.chunks import ChunkByKey

        source_id = _upload_source(pg_conn)
        index = faiss_store(source_id, UPLOAD_CHUNKS)
        assert worker.stamp_source_documents(source_id)["status"] == "stamped"

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store", return_value=index.open(),
        ), Flask(__name__).test_request_context(
            f"/api/sources/{source_id}/chunk", query_string={"chunk_key": chunk_key(UPLOAD_CHUNKS[0][0])},
        ):
            request.decoded_token = {"sub": "alice"}
            response = ChunkByKey().get(source_id)

        assert response.status_code == 200, response.json
        assert (response.json["matched"], response.json["indexed_at"]) == ("key", None)


@pytest.mark.unit
class TestWritesThatIndexNothing:
    def test_the_first_sync_after_the_stamp_pass_keeps_the_rows_index_date(
        self, remote_world, fake_web,  # noqa: F811
    ):
        """Q1: every page's metadata changed (the loader now writes facts the stamp pass can't recover), the text
        did not: the sync rewrites the chunks' metadata and fills the rows' hashes, and indexes nothing."""
        fake_web({SETUP_URL: _setup_page(), NOTES_URL: _notes_page()})
        remote_world.ingest("website", _site(SETUP_URL, NOTES_URL))
        _as_before_identity(remote_world)
        # Whatever the stamp pass wrote, as it reads a month later.
        remote_world.pg.execute(
            text("UPDATE source_documents SET indexed_at = :t WHERE indexed_at IS NOT NULL"), {"t": WHEN},
        )
        before = {key: row["indexed_at"] for key, row in remote_world.rows().items()}
        embedded = len(remote_world.embedded)

        result = remote_world.sync("website", _site(SETUP_URL, NOTES_URL))

        assert (result.get("files_metadata_updated"), result["files_changed"]) == (2, 0)
        assert len(remote_world.embedded) == embedded
        rows = remote_world.rows()
        assert all(row["content_hash"] for row in rows.values())
        assert {key: row["indexed_at"] for key, row in rows.items()} == before

    def test_a_page_read_again_after_the_stamp_pass_is_indexed_now(self, remote_world, fake_web):  # noqa: F811
        sites = {SETUP_URL: _setup_page(), NOTES_URL: _notes_page()}
        fake_web(sites)
        remote_world.ingest("website", _site(SETUP_URL, NOTES_URL))
        _as_before_identity(remote_world)
        sites[SETUP_URL] = _setup_page("Install the agent on Thursday, then point it at your documents.")

        remote_world.sync("website", _site(SETUP_URL, NOTES_URL))

        rows = remote_world.rows()
        # The test's one transaction: now() is the time a write in it stamps.
        now = remote_world.pg.execute(text("SELECT now()")).scalar()
        assert rows[SETUP_URL]["indexed_at"] and datetime.datetime.fromisoformat(rows[SETUP_URL]["indexed_at"]) == now
        assert rows[NOTES_URL]["indexed_at"] is None

    @pytest.mark.parametrize("staged", [False, True])
    def test_a_full_rebuild_keeps_the_index_date_of_a_page_it_carries(
        self, remote_world, fake_web, staged,  # noqa: F811
    ):
        """``_record_of``: a page whose fetch failed is carried without being read, even when its row has no
        hash and no version (a stamped web page)."""
        import requests

        remote_world.staged = staged
        sites = {SETUP_URL: _setup_page(), NOTES_URL: _notes_page()}
        fake_web(sites)
        remote_world.ingest("website", _site(SETUP_URL, NOTES_URL))
        remote_world.pg.execute(
            text("UPDATE source_documents SET content_hash = NULL, version = NULL, indexed_at = :t"), {"t": WHEN},
        )
        remote_world.forget_manifest()
        sites[NOTES_URL] = requests.ConnectionError("connection reset")

        remote_world.sync("website", _site(SETUP_URL, NOTES_URL))

        rows = remote_world.rows()
        assert rows[NOTES_URL]["fetch_failures"] == 1
        assert datetime.datetime.fromisoformat(rows[NOTES_URL]["indexed_at"]) == WHEN
        # The page the rebuild read again is indexed now.
        assert datetime.datetime.fromisoformat(rows[SETUP_URL]["indexed_at"]) > WHEN


@pytest.mark.unit
class TestTheCatalogRepair:
    def test_a_row_whose_hash_the_repair_changes_loses_its_index_date(
        self, faiss_store, pg_conn, patch_worker_db,  # noqa: F811
    ):
        """The chunks hold a revision stored after the row was written: the row's date was the older one's, and
        when the new one was indexed is not known."""
        from docsgpt.storage.db.document_identity import DocumentRecord
        from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        source_id = _upload_source(pg_conn)
        faiss_store(source_id, UPLOAD_CHUNKS)
        worker.stamp_source_documents(source_id)
        # A file uploaded again whose catalog write failed: its row still names the old file's hash.
        SourceDocumentsRepository(pg_conn).upsert(
            source_id, [DocumentRecord("Справка/guide.md", path="Справка/guide.md", content_hash="sha-old")],
        )
        pg_conn.execute(
            text("UPDATE source_documents SET indexed_at = :t WHERE source_id = CAST(:id AS uuid)"),
            {"t": WHEN, "id": source_id},
        )
        SourcesRepository(pg_conn).request_documents_repair(source_id)

        assert worker.stamp_source_documents(source_id)["status"] == "stamped"

        dates = _indexed_at(pg_conn, source_id)
        assert dates["Справка/guide.md"] is None
        # A row whose hash the repair writes again unchanged keeps its date.
        assert dates["notes.html"] == WHEN

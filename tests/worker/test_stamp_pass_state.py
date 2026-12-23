"""The stamp pass (``docsgpt.worker.stamp_source_documents``) against what a sync leaves behind.

The pass reads the source under its index lock, works through busy sources
to the ones it can stamp, and repairs a catalog a sync could not write.
"""

# The FAISS fixture is imported from the stamp tests and taken by name (F811).
# ruff: noqa: F811

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

from docsgpt import worker
from docsgpt.parser.document_stamp import STAMP_VERSION
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.retriever.filters import DocumentFilter, lookup_documents
from docsgpt.core.settings import settings
from docsgpt.storage.db.document_identity import DocumentRecord, document_id, stamp_chunk_metadata
from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
from tests.worker.test_stamp_documents import (  # noqa: F401 - the fixture is taken by name
    CONNECTOR_CHUNKS,
    CONNECTOR_MANIFEST,
    UPLOAD_CHUNKS,
    _connector_source,
    _mark,
    _stamped_by_source,
    _upload_source,
    faiss_store,
)


@pytest.mark.unit
class TestStampReadsUnderTheLock:
    def test_a_standalone_stamp_uses_the_saved_baseline_without_an_app_boot(
        self, pg_conn, patch_worker_db, monkeypatch,
    ):
        """The stamp-documents command imports the worker directly, without booting the app."""
        from docsgpt.storage.db import source_store
        from docsgpt.storage.db.repositories.app_metadata import AppMetadataRepository

        source_id = _upload_source(pg_conn)
        SourcesRepository(pg_conn).request_documents_repair(source_id)
        monkeypatch.setattr(source_store, "_baseline", None)
        AppMetadataRepository(pg_conn).set("vector_store_baseline", "faiss")
        store = _basic_store(monkeypatch, source_id)
        report = worker.stamp_source_documents(source_id)
        assert report == {"source_id": source_id, "status": "skipped", "reason": "vector_store_mismatch"}
        store._scan_chunks.assert_not_called()
        assert _mark(pg_conn, source_id) == {"done": False, "repair": True}

    @pytest.mark.parametrize("store", ["pgvector", "milvus"])
    def test_a_publication_while_the_pass_waits_changes_which_store_can_repair(
        self, pg_conn, patch_worker_db, held_lock, monkeypatch, store,
    ):
        """A repair must use the store on the row read after acquiring the lock."""
        from docsgpt.storage.db import source_store

        source_id = _upload_source(pg_conn)
        repo = SourcesRepository(pg_conn)
        repo.request_documents_repair(source_id)
        monkeypatch.setattr(settings, "VECTOR_STORE", store)
        monkeypatch.setattr(source_store, "_baseline", "faiss")
        destination = MagicMock()
        destination._scan_chunks.return_value = []
        open_store = MagicMock(return_value=destination)
        monkeypatch.setattr("docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", open_store)

        pending = _mark(pg_conn, source_id)
        assert worker.stamp_source_documents(source_id, dry_run=True)["reason"] == "vector_store_mismatch"
        assert worker.stamp_source_documents(source_id)["reason"] == "vector_store_mismatch"
        open_store.assert_not_called()
        assert _mark(pg_conn, source_id) == pending

        held_lock.while_waiting.append(lambda: repo.set_metadata_key(source_id, "alice", "vector_store", store))
        result = worker.stamp_source_documents(source_id)
        assert result["status"] == ("repaired" if store == "milvus" else "stamped")
        destination._scan_chunks.assert_called_once()
        assert _mark(pg_conn, source_id)["done"] is True

    def test_a_manifest_a_sync_wrote_while_the_pass_waited_is_the_one_stamped_from(
        self, faiss_store, pg_conn, patch_worker_db, held_lock,
    ):
        source_id = _connector_source(pg_conn)
        index = faiss_store(source_id, CONNECTOR_CHUNKS)
        replaced = {
            **CONNECTOR_MANIFEST,
            "files": {
                "drive-9": {"path": "Team/plan.docx", "version": "v1", "url": "https://drive/9", "tokens": 3},
                "drive-2": CONNECTOR_MANIFEST["files"]["drive-2"],
            },
        }
        held_lock.while_waiting.append(
            lambda: SourcesRepository(pg_conn).update(source_id, "alice", {"remote_files": replaced})
        )

        report = worker.stamp_source_documents(source_id)

        assert report["status"] == "stamped", report
        assert held_lock[0] == source_id
        assert _stamped_by_source(index.open())["Team/plan.docx"]["doc_key"] == "drive-9"

    def test_a_source_deleted_while_the_pass_waited_is_not_found(self, pg_conn, patch_worker_db, held_lock):
        source_id = _connector_source(pg_conn)
        held_lock.while_waiting.append(lambda: SourcesRepository(pg_conn).delete(source_id, "alice"))

        report = worker.stamp_source_documents(source_id)

        assert (report["status"], report["reason"]) == ("skipped", "not_found")


@pytest.mark.unit
class TestBusySources:
    @pytest.mark.parametrize("store", ["pgvector", "milvus"])
    @pytest.mark.parametrize("marked", [True, False])
    def test_a_full_page_on_another_store_cannot_starve_an_eligible_repair(
        self, pg_conn, patch_worker_db, monkeypatch, store, marked,
    ):
        """A paused repair keeps its place indefinitely, even across many ticks."""
        from docsgpt.storage.db import source_store

        monkeypatch.setattr(settings, "VECTOR_STORE", store)
        monkeypatch.setattr(source_store, "_baseline", store if marked else "faiss")
        repo = SourcesRepository(pg_conn)
        paused = [_upload_source(pg_conn) for _ in range(worker.STAMP_CANDIDATES_PER_SOURCE)]
        for source_id in paused:
            if marked:
                repo.set_metadata_key(source_id, "alice", "vector_store", "faiss")
            repo.mark_documents_writing(source_id)
        ready = _upload_source(pg_conn)
        repo.set_metadata_key(ready, "alice", "vector_store", store)
        repo.set_metadata_key(ready, "alice", "documents_stamped", {"repair": True, "at": "2026-01-01"})
        destination = MagicMock()
        destination._scan_chunks.return_value = []
        monkeypatch.setattr(
            "docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", lambda *a: destination,
        )

        report = worker.stamp_pending_sources(limit=1)
        assert report["stamped"] + report["repaired"] == 1
        assert _mark(pg_conn, ready)["done"] is True
        assert all(_mark(pg_conn, source_id)["writing"] for source_id in paused)
        destination._scan_chunks.assert_called_once()

    def test_busy_sources_at_the_head_of_the_queue_do_not_keep_the_pass_from_the_ones_behind(
        self, pg_conn, patch_worker_db, monkeypatch,
    ):
        repo = SourcesRepository(pg_conn)
        ids = [str(repo.create(f"s{n}", user_id="alice", type="local")["id"]) for n in range(8)]
        queue = repo.list_to_stamp("documents_stamped", STAMP_VERSION, 10)
        assert sorted(queue) == sorted(ids)
        busy = set(queue[:5])
        visited = []

        def _stamp(source_id, **kwargs):
            visited.append(source_id)
            if source_id in busy:
                return {"source_id": source_id, "status": "skipped", "reason": "busy"}
            return {"source_id": source_id, "status": "stamped"}

        monkeypatch.setattr(worker, "stamp_source_documents", _stamp)

        report = worker.stamp_pending_sources(limit=2)

        # Busy ones don't count toward the limit; the pass stops once it stamped two.
        assert visited == queue[:7]
        assert (report["stamped"], report["skipped"]) == (2, 5)


class _Killed(BaseException):
    """Stands for the worker process being killed (an OOM): nothing in the worker catches it."""


@pytest.fixture
def killed_scan(pg_conn, patch_worker_db, held_lock, monkeypatch):
    """Sources whose chunk scan kills the process: ``killed_scan.add(source_id)``; the others scan no chunk."""
    monkeypatch.setattr(settings, "VECTOR_STORE", "faiss")
    doomed = set()

    class _Store:
        def __init__(self, source_id):
            self.source_id = source_id

        def _scan_chunks(self):
            if self.source_id in doomed:
                raise _Killed()
            return []

    monkeypatch.setattr(
        "docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore",
        lambda store, source_id, key: _Store(source_id),
    )
    return doomed


@pytest.mark.unit
class TestAVisitThatNeverReports:
    """A visit killed mid-scan reports nothing, so its start is recorded before the scan."""

    def test_a_killed_visit_sends_the_source_behind_the_never_visited_ones(self, pg_conn, killed_scan):
        from sqlalchemy import text

        repo = SourcesRepository(pg_conn)
        big = _upload_source(pg_conn)
        newer = [_upload_source(pg_conn) for _ in range(6)]
        for days, source_id in enumerate([big, *newer]):
            pg_conn.execute(
                text(
                    "UPDATE sources SET created_at = now() - make_interval(days => :ago) WHERE id = CAST(:sid AS uuid)"
                ),
                {"ago": 10 - days, "sid": source_id},
            )
        killed_scan.add(big)
        assert repo.list_to_stamp("documents_stamped", STAMP_VERSION, 20)[0] == big

        with pytest.raises(_Killed):
            worker.stamp_pending_sources()

        mark = _mark(pg_conn, big)
        assert mark["at"] and (mark["attempts"], mark["attempts_version"]) == (1, STAMP_VERSION)
        assert "done" not in mark
        assert repo.list_to_stamp("documents_stamped", STAMP_VERSION, 20) == [*newer, big]
        report = worker.stamp_pending_sources()
        assert [entry["source_id"] for entry in report["sources"]] == newer[:5]

    def test_the_start_keeps_the_mark_and_a_finished_old_version_stays_unfinished(self, pg_conn, killed_scan):
        repo = SourcesRepository(pg_conn)
        source_id = _upload_source(pg_conn)
        repo.set_metadata_key(
            source_id, "alice", "documents_stamped",
            {"version": STAMP_VERSION - 1, "done": True, "legacy": 0, "at": "x", "repair": True},
        )
        repo.mark_documents_writing(source_id)
        killed_scan.add(source_id)

        with pytest.raises(_Killed):
            worker.stamp_source_documents(source_id)

        mark = _mark(pg_conn, source_id)
        # A document filter still trusts nothing it did not before; the pass still owes the visit.
        assert (mark["version"], mark["done"], mark["legacy"]) == (STAMP_VERSION - 1, True, 0)
        assert (mark["repair"], mark["writing"], mark["attempts"]) == (True, True, 1)
        assert mark["at"] != "x"
        assert repo.list_to_stamp("documents_stamped", STAMP_VERSION, 10) == [source_id]

    def test_after_three_killed_visits_the_pass_leaves_the_source_and_a_forced_run_still_visits_it(
        self, pg_conn, killed_scan,
    ):
        repo = SourcesRepository(pg_conn)
        source_id = _upload_source(pg_conn)
        repo.request_documents_repair(source_id)
        killed_scan.add(source_id)
        for _tick in range(worker.STAMP_MAX_ATTEMPTS):
            # Repairs go first; it stays listed while it has attempts left.
            assert repo.list_to_stamp(
                "documents_stamped", STAMP_VERSION, 10, max_attempts=worker.STAMP_MAX_ATTEMPTS,
            ) == [source_id]
            with pytest.raises(_Killed):
                worker.stamp_pending_sources()
        assert _mark(pg_conn, source_id)["attempts"] == 3

        assert repo.list_to_stamp(
            "documents_stamped", STAMP_VERSION, 10, max_attempts=worker.STAMP_MAX_ATTEMPTS,
        ) == []
        assert worker.stamp_pending_sources()["sources"] == []

        # ``docsgpt stamp-documents --source`` visits it anyway; a visit that reports clears the count.
        killed_scan.discard(source_id)
        assert worker.stamp_source_documents(source_id)["status"] == "stamped"
        mark = _mark(pg_conn, source_id)
        assert "attempts" not in mark and "attempts_version" not in mark and mark["done"] is True

    def test_a_basic_store_leaves_a_repair_whose_visits_keep_being_killed(self, pg_conn, killed_scan, monkeypatch):
        monkeypatch.setattr(worker, "_stamp_rewrites_in_place", lambda: False)
        source_id = _upload_source(pg_conn)
        SourcesRepository(pg_conn).request_documents_repair(source_id)
        killed_scan.add(source_id)
        for _tick in range(worker.STAMP_MAX_ATTEMPTS):
            with pytest.raises(_Killed):
                worker.stamp_pending_sources()

        assert worker.stamp_pending_sources() == {"sources": [], "skipped": "store_reembeds"}
        assert _mark(pg_conn, source_id)["repair"] is True

    def test_a_failure_the_pass_reports_clears_the_count(self, pg_conn, killed_scan):
        source_id = _upload_source(pg_conn)
        SourcesRepository(pg_conn).set_metadata_key(
            source_id, "alice", "documents_stamped", {"attempts": 2, "attempts_version": STAMP_VERSION},
        )
        with patch.object(worker, "_stamp_source", MagicMock(side_effect=MemoryError())):
            assert worker.stamp_source_documents(source_id)["status"] == "failed"

        mark = _mark(pg_conn, source_id)
        assert mark["done"] is False and "attempts" not in mark

    def test_attempts_at_an_older_version_do_not_count(self, pg_conn, killed_scan):
        repo = SourcesRepository(pg_conn)
        source_id = _upload_source(pg_conn)
        repo.set_metadata_key(
            source_id, "alice", "documents_stamped", {"attempts": 3, "attempts_version": STAMP_VERSION - 1},
        )
        assert repo.list_to_stamp("documents_stamped", STAMP_VERSION, 10, max_attempts=3) == [source_id]
        killed_scan.add(source_id)
        with pytest.raises(_Killed):
            worker.stamp_source_documents(source_id)
        assert (_mark(pg_conn, source_id)["attempts"], _mark(pg_conn, source_id)["attempts_version"]) == (
            1, STAMP_VERSION,
        )


def _yielding(pg_conn):
    """A ``db_session`` / ``db_readonly`` stand-in that yields the test's connection."""

    @contextmanager
    def _yield():
        yield pg_conn

    return _yield


def _filter_reads(pg_conn):
    return patch("docsgpt.storage.db.session.db_readonly", _yielding(pg_conn))


def _rows(pg_conn, source_id) -> dict:
    return {row["doc_key"]: row for row in SourceDocumentsRepository(pg_conn).list_for_source(source_id)}


@pytest.mark.unit
class TestCatalogRepair:
    """A catalog write that fails after the chunks were stored leaves the source marked for a repair."""

    def test_a_failed_catalog_write_marks_the_source_for_a_repair_the_pass_visits_first(
        self, pg_conn, patch_worker_db, monkeypatch,
    ):
        repo = SourcesRepository(pg_conn)
        visited = _upload_source(pg_conn)
        repo.set_metadata_key(visited, "alice", "documents_stamped", {"version": STAMP_VERSION, "done": False, "at": "x"})
        source_id = _upload_source(pg_conn)
        repo.set_metadata_key(
            source_id, "alice", "documents_stamped", {"version": STAMP_VERSION, "done": True, "legacy": 0, "at": "y"},
        )
        monkeypatch.setattr(SourceDocumentsRepository, "upsert", MagicMock(side_effect=RuntimeError("deadlock")))
        monkeypatch.setattr("docsgpt.vectorstore.staged_rebuild.db_session", _yielding(pg_conn))

        worker._write_document_changes(source_id, [DocumentRecord(doc_key="guide.md", path="guide.md")], ["guide.md"])

        mark = _mark(pg_conn, source_id)
        assert (mark["done"], mark["repair"]) == (False, True)
        assert repo.list_to_stamp("documents_stamped", STAMP_VERSION, 10) == [source_id, visited]

    def test_a_document_filter_reads_chunk_metadata_while_a_repair_is_pending(self, pg_conn):
        repo = SourcesRepository(pg_conn)
        source_id = _upload_source(pg_conn)
        SourceDocumentsRepository(pg_conn).upsert(source_id, [DocumentRecord("old/guide.md", path="old/guide.md")])
        repo.set_metadata_key(source_id, "alice", "documents_stamped", {"done": True, "legacy": 0})
        flt = DocumentFilter.parse(path_prefix="old/")
        with _filter_reads(pg_conn):
            assert lookup_documents(source_id, flt)[1] is True
            repo.set_metadata_key(source_id, "alice", "documents_stamped", {"done": False, "repair": True})
            assert lookup_documents(source_id, flt) is None

    def test_the_stamp_pass_repairs_the_catalog_from_the_chunks(self, faiss_store, pg_conn, patch_worker_db):
        source_id = _upload_source(pg_conn)
        faiss_store(source_id, UPLOAD_CHUNKS)
        worker.stamp_source_documents(source_id)
        catalog = SourceDocumentsRepository(pg_conn)
        # What a rebuild whose catalog write failed leaves: a row at the path before, and one of a document gone.
        catalog.relocate(source_id, [DocumentRecord("Справка/guide.md", path="old/guide.md", filename="guide.md")])
        catalog.upsert(source_id, [DocumentRecord("gone.md", path="gone.md")])
        SourcesRepository(pg_conn).request_documents_repair(source_id)

        report = worker.stamp_source_documents(source_id)

        # Both documents' rows written from their chunks, and the row of the one gone removed.
        assert (report["status"], report["documents_repaired"]) == ("stamped", 3), report
        rows = _rows(pg_conn, source_id)
        assert set(rows) == {"Справка/guide.md", "notes.html"}
        assert rows["Справка/guide.md"]["path"] == "Справка/guide.md"
        assert rows["Справка/guide.md"]["content_hash"] == "sha-guide"
        mark = _mark(pg_conn, source_id)
        assert (mark["done"], mark["legacy"], "repair" in mark) == (True, 0, False)

    def test_the_repair_writes_the_hash_of_the_content_the_chunks_hold(self, faiss_store, pg_conn, patch_worker_db):
        """A file uploaded again whose catalog write failed: its row takes the new file's hash from the tree."""
        source_id = _upload_source(pg_conn)
        faiss_store(source_id, UPLOAD_CHUNKS)
        worker.stamp_source_documents(source_id)
        catalog = SourceDocumentsRepository(pg_conn)
        catalog.upsert(source_id, [DocumentRecord("Справка/guide.md", path="Справка/guide.md", content_hash="sha-old")])
        SourcesRepository(pg_conn).request_documents_repair(source_id)

        report = worker.stamp_source_documents(source_id)

        assert report["status"] == "stamped", report
        assert _rows(pg_conn, source_id)["Справка/guide.md"]["content_hash"] == "sha-guide"

    def test_a_repair_that_fails_stays_pending(self, faiss_store, pg_conn, patch_worker_db, monkeypatch):
        source_id = _upload_source(pg_conn)
        faiss_store(source_id, UPLOAD_CHUNKS)
        SourcesRepository(pg_conn).request_documents_repair(source_id)
        monkeypatch.setattr(
            worker.incremental, "rewrite_chunks_metadata", MagicMock(side_effect=RuntimeError("store down")),
        )

        assert worker.stamp_source_documents(source_id)["status"] == "failed"

        mark = _mark(pg_conn, source_id)
        assert (mark["done"], mark["repair"]) == (False, True)

    def test_a_whole_catalog_written_ends_a_pending_repair(self, pg_conn):
        source_id = _upload_source(pg_conn)
        SourcesRepository(pg_conn).request_documents_repair(source_id)

        SourceDocumentsRepository(pg_conn).replace_for_source(source_id, [DocumentRecord("guide.md", path="guide.md")])

        assert "repair" not in _mark(pg_conn, source_id)
        assert str(document_id(source_id, "guide.md")) in {str(row["id"]) for row in _rows(pg_conn, source_id).values()}


@pytest.mark.unit
class TestCatalogWriteMark:
    """A sync or re-ingest marks the source while it changes the chunks; one that fails leaves it for the pass."""

    def test_the_mark_keeps_the_pass_state_and_goes_with_its_clear(self, pg_conn):
        repo = SourcesRepository(pg_conn)
        stamped = _upload_source(pg_conn)
        repo.set_metadata_key(stamped, "alice", "documents_stamped", {"version": STAMP_VERSION, "done": True})
        fresh = _upload_source(pg_conn)

        assert repo.mark_documents_writing(stamped) and repo.mark_documents_writing(fresh)
        assert _mark(pg_conn, stamped) == {"version": STAMP_VERSION, "done": True, "writing": True}
        assert _mark(pg_conn, fresh) == {"writing": True}

        assert repo.clear_documents_writing(stamped) and repo.clear_documents_writing(fresh)
        assert _mark(pg_conn, stamped) == {"version": STAMP_VERSION, "done": True}
        assert _mark(pg_conn, fresh) is None
        assert not repo.clear_documents_writing(stamped)

    def test_a_mark_a_failed_job_left_outlives_the_next_jobs_clean_end(self, pg_conn):
        """The next job's clean end clears its own mark only: the rows the failed job left still wait for a repair."""
        repo = SourcesRepository(pg_conn)
        source_id = _upload_source(pg_conn)
        repo.mark_documents_writing(source_id)  # a job that fails and never clears it

        repo.mark_documents_writing(source_id)
        repo.clear_documents_writing(source_id)

        assert _mark(pg_conn, source_id) == {"done": False, "repair": True}
        assert repo.list_documents_repairs(10) == [source_id]
        assert repo.list_to_stamp("documents_stamped", STAMP_VERSION, 10) == [source_id]

    def test_a_document_filter_reads_chunk_metadata_while_the_mark_is_set(self, pg_conn):
        repo = SourcesRepository(pg_conn)
        source_id = _upload_source(pg_conn)
        SourceDocumentsRepository(pg_conn).upsert(source_id, [DocumentRecord("old/guide.md", path="old/guide.md")])
        flt = DocumentFilter.parse(path_prefix="old/")
        repo.mark_documents_writing(source_id)
        with _filter_reads(pg_conn):
            assert lookup_documents(source_id, flt) is None
            repo.clear_documents_writing(source_id)
            assert lookup_documents(source_id, flt) is not None

    def test_a_mark_left_on_a_finished_source_is_listed_repaired_and_cleared(
        self, faiss_store, pg_conn, patch_worker_db,
    ):
        repo = SourcesRepository(pg_conn)
        source_id = _upload_source(pg_conn)
        faiss_store(source_id, UPLOAD_CHUNKS)
        worker.stamp_source_documents(source_id)
        # What a sync that failed after moving a document's chunks leaves: its row at the path before.
        SourceDocumentsRepository(pg_conn).relocate(
            source_id, [DocumentRecord("Справка/guide.md", path="old/guide.md", filename="guide.md")],
        )
        repo.mark_documents_writing(source_id)
        assert repo.list_to_stamp("documents_stamped", STAMP_VERSION, 10) == [source_id]

        report = worker.stamp_source_documents(source_id)

        assert report["status"] == "stamped" and report["documents_repaired"] >= 1, report
        assert _rows(pg_conn, source_id)["Справка/guide.md"]["path"] == "Справка/guide.md"
        assert "writing" not in _mark(pg_conn, source_id)
        assert repo.list_to_stamp("documents_stamped", STAMP_VERSION, 10) == []

    def test_a_source_left_marked_goes_before_every_never_visited_one(self, pg_conn):
        """Its filters read chunk metadata until the pass repairs its rows: the backlog of legacy sources waits."""
        from sqlalchemy import text

        repo = SourcesRepository(pg_conn)
        never = [_upload_source(pg_conn) for _ in range(3)]
        writing = _upload_source(pg_conn)
        repo.set_metadata_key(
            writing, "alice", "documents_stamped", {"version": STAMP_VERSION, "done": True, "legacy": 0, "at": "y"},
        )
        repo.mark_documents_writing(writing)
        repair = _upload_source(pg_conn)
        repo.request_documents_repair(repair)
        # Both newer than every never-visited source, which a created_at order would put first.
        for days, source_id in enumerate([*never, writing, repair]):
            pg_conn.execute(
                text(
                    "UPDATE sources SET created_at = now() - make_interval(days => :ago) WHERE id = CAST(:sid AS uuid)"
                ),
                {"ago": 10 - days, "sid": source_id},
            )

        queue = repo.list_to_stamp("documents_stamped", STAMP_VERSION, 10)

        assert queue == [repair, writing, *never]

    def test_a_basic_store_repairs_the_rows_of_a_source_left_marked(self, pg_conn, patch_worker_db, monkeypatch):
        source_id = _upload_source(pg_conn)
        store = _basic_store(monkeypatch, source_id)
        SourceDocumentsRepository(pg_conn).upsert(source_id, [DocumentRecord("gone.md", path="gone.md")])
        SourcesRepository(pg_conn).mark_documents_writing(source_id)

        report = worker.stamp_pending_sources()

        assert [entry["status"] for entry in report["sources"]] == ["repaired"], report
        assert set(_rows(pg_conn, source_id)) == {"Справка/guide.md"}
        store.update_chunks_metadata.assert_not_called()
        assert "writing" not in _mark(pg_conn, source_id)


def _basic_store(monkeypatch, source_id):
    """A Milvus-like store: it lists its chunks, and any metadata rewrite would embed (so none may happen)."""
    guide = stamp_chunk_metadata(
        {"source": "f3a9/guide.md"}, source_id, "Справка/guide.md",
        path="Справка/guide.md", filename="guide.md", title="guide.md",
    )
    store = MagicMock(name="milvus")
    store._scan_chunks.return_value = [
        {"doc_id": "c1", "text": "Guide part one.", "metadata": guide},
        {"doc_id": "c2", "text": "Notes body.", "metadata": {"source": "notes.html", "title": "Release notes"}},
    ]
    monkeypatch.setattr(settings, "VECTOR_STORE", "milvus")
    monkeypatch.setattr("docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", lambda *a, **k: store)
    return store


@pytest.mark.unit
class TestRowsOnlyRepair:
    """On a store whose metadata rewrite embeds, a pending repair rebuilds the rows alone."""

    def test_a_marked_source_gets_its_rows_from_its_chunks_without_any_chunk_written(
        self, pg_conn, patch_worker_db, monkeypatch,
    ):
        source_id = _upload_source(pg_conn)
        store = _basic_store(monkeypatch, source_id)
        catalog = SourceDocumentsRepository(pg_conn)
        catalog.upsert(source_id, [
            DocumentRecord("Справка/guide.md", path="old/guide.md"), DocumentRecord("gone.md", path="gone.md"),
        ])
        SourcesRepository(pg_conn).request_documents_repair(source_id)

        report = worker.stamp_source_documents(source_id)

        assert report["status"] == "repaired", report
        rows = _rows(pg_conn, source_id)
        # The legacy chunk stays legacy (stamping it would embed): no row of its own.
        assert set(rows) == {"Справка/guide.md"}
        assert rows["Справка/guide.md"]["path"] == "Справка/guide.md"
        store.update_chunks_metadata.assert_not_called()
        store.add_texts.assert_not_called()
        mark = _mark(pg_conn, source_id)
        assert ("repair" in mark, mark["legacy"]) == (False, 1)

    def test_an_unmarked_source_is_still_left_alone(self, pg_conn, patch_worker_db, monkeypatch):
        source_id = _upload_source(pg_conn)
        store = _basic_store(monkeypatch, source_id)

        report = worker.stamp_source_documents(source_id)

        assert (report["status"], report["reason"]) == ("skipped", "store_reembeds")
        store._scan_chunks.assert_not_called()
        assert _mark(pg_conn, source_id) is None

    def test_the_beat_visits_only_the_marked_sources(self, pg_conn, patch_worker_db, monkeypatch):
        marked = _upload_source(pg_conn)
        _upload_source(pg_conn)
        _basic_store(monkeypatch, marked)
        SourcesRepository(pg_conn).request_documents_repair(marked)

        report = worker.stamp_pending_sources()

        assert [entry["source_id"] for entry in report["sources"]] == [marked]
        assert report["repaired"] == 1

    def test_a_repair_whose_visit_failed_goes_behind_one_never_visited(self, pg_conn):
        """A source whose repair keeps failing can't hold the newer ones out of each tick's few visits."""
        from sqlalchemy import text

        repo = SourcesRepository(pg_conn)
        old = _upload_source(pg_conn)
        new = _upload_source(pg_conn)
        pg_conn.execute(
            text("UPDATE sources SET created_at = now() - interval '1 day' WHERE id = CAST(:sid AS uuid)"), {"sid": old},
        )
        for source_id in (old, new):
            repo.request_documents_repair(source_id)
        # What a visit that failed writes: the repair stays pending, with the visit's time.
        repo.set_metadata_key(
            old, "alice", "documents_stamped",
            {"version": STAMP_VERSION, "done": False, "at": "2026-12-08T00:00:00+00:00", "repair": True},
        )

        assert repo.list_documents_repairs(1, STAMP_VERSION, 3) == [new]

"""Tests for the ingest chunk checkpoint and heartbeat.

* ``embed_and_store_documents`` writes/reads ``ingest_chunk_progress``;
  fresh runs end with ``embedded_chunks=N`` and resumes seeded at
  ``last_index=k`` embed only chunks ``k+1..N-1``.
* ``_ingest_heartbeat_loop`` is the daemon body that bumps ``last_updated``.
"""

from __future__ import annotations

import hashlib
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator
from unittest.mock import MagicMock

import pytest
from sqlalchemy import Connection, text

from docsgpt.parser import embedding_pipeline as ep
from docsgpt.storage.db.repositories.ingest_chunk_progress import IngestChunkProgressRepository
from docsgpt.vectorstore.base import BaseVectorStore


@dataclass
class _LCDoc:
    """Tiny stand-in for a LangChain document — only the fields the loop reads."""
    page_content: str
    metadata: dict = field(default_factory=dict)


@pytest.fixture
def patch_pipeline_db(pg_conn, monkeypatch):
    """Make ``db_session`` inside the embedding pipeline yield ``pg_conn``."""

    @contextmanager
    def _use_pg_conn() -> Iterator[Connection]:
        yield pg_conn

    monkeypatch.setattr(
        "docsgpt.parser.embedding_pipeline.db_session", _use_pg_conn
    )


@pytest.fixture
def faiss_settings(monkeypatch):
    """Force the embed pipeline down the faiss branch with a stub vector store."""
    from docsgpt.parser import embedding_pipeline as ep

    monkeypatch.setattr(ep.settings, "VECTOR_STORE", "faiss", raising=False)

    fake_store = MagicMock(name="vector_store")
    monkeypatch.setattr(
        ep.VectorCreator, "create_vectorstore", lambda *a, **kw: fake_store
    )
    return fake_store


def _seed_progress_row(
    pg_conn, source_id: str, total: int, last_index: int,
    attempt_id: str | None = None,
) -> None:
    pg_conn.execute(
        text(
            """
            INSERT INTO ingest_chunk_progress
                (source_id, total_chunks, embedded_chunks, last_index,
                 attempt_id, last_updated)
            VALUES (CAST(:sid AS uuid), :total, :emb, :idx, :att, now())
            """
        ),
        {
            "sid": source_id,
            "total": total,
            "emb": last_index + 1,
            "idx": last_index,
            "att": attempt_id,
        },
    )


def _make_docs(n: int) -> list:
    return [_LCDoc(page_content=f"chunk-{i}", metadata={"i": i}) for i in range(n)]


@pytest.mark.unit
class TestEmbedCheckpoint:
    def test_fresh_run_records_progress_to_completion(
        self, pg_conn, patch_pipeline_db, faiss_settings, tmp_path
    ):
        source_id = str(uuid.uuid4())
        docs = _make_docs(5)
        captured_chunks: list[str] = []

        def _fake_add(store, batch, sid):
            captured_chunks.extend(d.page_content for d in batch)

        # The retry decorator wraps the real fn. Patch the module-level name
        # so our loop calls the spy directly. The loop embeds a batch at a
        # time, so the spy receives a list and flattens it back out.
        import docsgpt.parser.embedding_pipeline as ep_mod

        original = ep_mod.add_texts_to_store_with_retry
        ep_mod.add_texts_to_store_with_retry = _fake_add
        try:
            ep_mod.embed_and_store_documents(
                docs, str(tmp_path), source_id, MagicMock()
            )
        finally:
            ep_mod.add_texts_to_store_with_retry = original

        # Faiss seeds the store with docs[0]; the loop picks up at idx=1.
        assert captured_chunks == ["chunk-1", "chunk-2", "chunk-3", "chunk-4"]

        row = pg_conn.execute(
            text(
                "SELECT total_chunks, embedded_chunks, last_index "
                "FROM ingest_chunk_progress WHERE source_id = CAST(:sid AS uuid)"
            ),
            {"sid": source_id},
        ).fetchone()
        assert row is not None
        m = dict(row._mapping)
        # Loop wrote the last record at idx=4 over the full 5-doc list.
        assert m["total_chunks"] == 5
        assert m["embedded_chunks"] == 5
        assert m["last_index"] == 4

    @pytest.mark.parametrize("attempt_id", [None, "task-A"])
    def test_faiss_starts_with_a_new_seed_even_on_the_same_task(
        self, pg_conn, patch_pipeline_db, faiss_settings, tmp_path, monkeypatch, attempt_id
    ):
        """The prior task's temporary FAISS index was never published."""
        from docsgpt.parser import embedding_pipeline as ep

        source_id = str(uuid.uuid4())
        docs = _make_docs(3)
        _seed_progress_row(pg_conn, source_id, total=3, last_index=1, attempt_id=attempt_id)
        create = MagicMock(return_value=faiss_settings)
        monkeypatch.setattr(ep.VectorCreator, "create_vectorstore", create)

        ep.embed_and_store_documents(docs, str(tmp_path), source_id, MagicMock(), attempt_id=attempt_id)

        assert create.call_args.kwargs["docs_init"] == [docs[0]]
        assert faiss_settings.add_texts.call_args.args[0] == ["chunk-1", "chunk-2"]
        ep.assert_index_complete(source_id)

    @pytest.mark.parametrize("attempt_id", [None, "task-A"])
    def test_a_legacy_checkpoint_never_skips_chunks(
        self, pg_conn, patch_pipeline_db, qdrant_store, tmp_path, attempt_id
    ):
        """A task id alone cannot tell which store received the first chunks."""
        source_id = str(uuid.uuid4())
        _seed_progress_row(pg_conn, source_id, total=3, last_index=1, attempt_id=attempt_id)

        captured = _embed_capturing(_make_docs(3), source_id, tmp_path, MagicMock(), attempt_id)

        assert captured == ["chunk-0", "chunk-1", "chunk-2"]
        qdrant_store.delete_index.assert_called_once()

    def test_different_attempt_id_resets_checkpoint(
        self, pg_conn, patch_pipeline_db, faiss_settings, tmp_path
    ):
        """A fresh sync/reingest passes a new ``attempt_id`` and must
        reset the checkpoint so the index is rebuilt from chunk 0.
        """
        import docsgpt.parser.embedding_pipeline as ep_mod

        source_id = str(uuid.uuid4())
        # Prior run completed: last_index=4 (chunks 0..4 embedded over a
        # 5-doc list). New run brings 5 fresh docs under a different
        # attempt_id.
        _seed_progress_row(
            pg_conn, source_id, total=5, last_index=4, attempt_id="att-old",
        )
        docs = _make_docs(5)

        captured: list[str] = []
        original = ep_mod.add_texts_to_store_with_retry
        ep_mod.add_texts_to_store_with_retry = (
            lambda store, batch, sid: captured.extend(
                d.page_content for d in batch
            )
        )
        try:
            ep_mod.embed_and_store_documents(
                docs, str(tmp_path), source_id, MagicMock(),
                attempt_id="att-new",
            )
        finally:
            ep_mod.add_texts_to_store_with_retry = original

        # Fresh attempt → reset to chunk 0; FAISS branch seeds with
        # docs[0] and the loop picks up at idx=1.
        assert captured == ["chunk-1", "chunk-2", "chunk-3", "chunk-4"]

        # Post-run state belongs to the new attempt.
        row = pg_conn.execute(
            text(
                "SELECT total_chunks, embedded_chunks, last_index, attempt_id "
                "FROM ingest_chunk_progress WHERE source_id = CAST(:sid AS uuid)"
            ),
            {"sid": source_id},
        ).fetchone()
        m = dict(row._mapping)
        assert m["embedded_chunks"] == 5
        assert m["last_index"] == 4
        assert m["attempt_id"] == "att-new"

    def test_completed_checkpoint_does_not_block_fresh_attempt(
        self, pg_conn, patch_pipeline_db, faiss_settings, tmp_path
    ):
        """Regression: a completed-and-cached checkpoint from an earlier
        upload must not silently no-op a later sync. Pre-fix the embed
        loop saw ``loop_start >= total_docs`` and embedded zero chunks,
        leaving stale vectors in place.
        """
        import docsgpt.parser.embedding_pipeline as ep_mod

        source_id = str(uuid.uuid4())
        # Upload finished cleanly with 5 chunks; checkpoint reflects done.
        _seed_progress_row(
            pg_conn, source_id, total=5, last_index=4, attempt_id="upload-1",
        )
        # Sync brings the same number of docs (the dangerous case where
        # the old code's ``loop_start >= total_docs`` branch fired).
        docs = _make_docs(5)

        captured: list[str] = []
        original = ep_mod.add_texts_to_store_with_retry
        ep_mod.add_texts_to_store_with_retry = (
            lambda store, batch, sid: captured.extend(
                d.page_content for d in batch
            )
        )
        try:
            ep_mod.embed_and_store_documents(
                docs, str(tmp_path), source_id, MagicMock(),
                attempt_id="sync-2",
            )
        finally:
            ep_mod.add_texts_to_store_with_retry = original

        # All non-seed chunks re-embedded under the new attempt.
        assert captured == ["chunk-1", "chunk-2", "chunk-3", "chunk-4"]

    def test_a_real_faiss_retry_builds_all_chunks_without_publishing(
        self, pg_conn, patch_pipeline_db, monkeypatch, tmp_path,
    ):
        """An empty destination needs no old files and a retry leaves publication to the API."""
        from docsgpt.storage.local import LocalStorage
        from docsgpt.vectorstore.faiss import FaissStore
        from tests.vectorstore.test_faiss import _FakeEmbeddings, _seed_docs

        storage = LocalStorage(base_dir=str(tmp_path))
        monkeypatch.setattr(ep.settings, "VECTOR_STORE", "faiss")
        monkeypatch.setattr(ep.settings, "EMBEDDINGS_BATCH_SIZE", 1)
        monkeypatch.setattr(BaseVectorStore, "_get_embeddings", lambda *args: _FakeEmbeddings())
        monkeypatch.setattr("docsgpt.vectorstore.faiss.StorageCreator.get_storage", lambda: storage)
        source_id = str(uuid.uuid4())
        task = MagicMock()
        task.update_state.side_effect = [None, KeyboardInterrupt]
        with pytest.raises(KeyboardInterrupt):
            ep.embed_and_store_documents(_seed_docs(), str(tmp_path / "lost"), source_id, task, attempt_id="job")
        assert IngestChunkProgressRepository(pg_conn).get_progress(source_id)["embedded_chunks"] == 2

        scratch = str(tmp_path / "restart")
        ep.embed_and_store_documents(_seed_docs(), scratch, source_id, MagicMock(), attempt_id="job")
        assert not storage.file_exists(f"indexes/{source_id}/index.faiss")
        files = FaissStore.index_files(scratch)
        FaissStore.store_index_files(storage, source_id, {k: Path(v).read_bytes() for k, v in files.items()})
        store = FaissStore(source_id, "key")
        assert [c["text"] for c in store.get_chunks()] == [d.page_content for d in _seed_docs()]
        assert store.search("Paris", k=1)[0].page_content == _seed_docs()[0].page_content

    def test_single_chunk_faiss_records_seeded_doc(
        self, pg_conn, patch_pipeline_db, faiss_settings, tmp_path
    ):
        """Regression: a 1-doc FAISS ingest seeds with ``docs[0]`` and
        the loop runs zero iterations. Pre-fix, no ``_record_progress``
        call ever ran, ``embedded_chunks`` stayed at 0, and
        ``assert_index_complete`` raised on every retry until the
        poison-loop guard finalised the row. Post-fix, the seed is
        recorded immediately so ``embedded == total == 1``.
        """
        import docsgpt.parser.embedding_pipeline as ep_mod

        source_id = str(uuid.uuid4())
        docs = _make_docs(1)

        original = ep_mod.add_texts_to_store_with_retry
        ep_mod.add_texts_to_store_with_retry = lambda store, batch, sid: None
        try:
            ep_mod.embed_and_store_documents(
                docs, str(tmp_path), source_id, MagicMock(),
                attempt_id="att-single",
            )
        finally:
            ep_mod.add_texts_to_store_with_retry = original

        row = pg_conn.execute(
            text(
                "SELECT total_chunks, embedded_chunks, last_index, attempt_id "
                "FROM ingest_chunk_progress WHERE source_id = CAST(:sid AS uuid)"
            ),
            {"sid": source_id},
        ).fetchone()
        assert row is not None
        m = dict(row._mapping)
        assert m["total_chunks"] == 1
        assert m["embedded_chunks"] == 1
        assert m["last_index"] == 0
        assert m["attempt_id"] == "att-single"

        # Tripwire passes — assert_index_complete reads the same row.
        ep_mod.assert_index_complete(source_id)

    def test_multi_chunk_faiss_seed_record_is_overwritten_correctly(
        self, pg_conn, patch_pipeline_db, faiss_settings, tmp_path
    ):
        """The new seed-record call must not break multi-chunk runs:
        the loop's per-iteration record overshoots correctly (counts
        seed + iterations) and the final state is ``embedded=total``.
        """
        import docsgpt.parser.embedding_pipeline as ep_mod

        source_id = str(uuid.uuid4())
        docs = _make_docs(4)

        original = ep_mod.add_texts_to_store_with_retry
        ep_mod.add_texts_to_store_with_retry = lambda store, batch, sid: None
        try:
            ep_mod.embed_and_store_documents(
                docs, str(tmp_path), source_id, MagicMock(),
                attempt_id="att-multi",
            )
        finally:
            ep_mod.add_texts_to_store_with_retry = original

        row = pg_conn.execute(
            text(
                "SELECT total_chunks, embedded_chunks, last_index "
                "FROM ingest_chunk_progress WHERE source_id = CAST(:sid AS uuid)"
            ),
            {"sid": source_id},
        ).fetchone()
        m = dict(row._mapping)
        assert m["total_chunks"] == 4
        assert m["embedded_chunks"] == 4
        assert m["last_index"] == 3


@pytest.fixture
def qdrant_store(monkeypatch):
    """Force the embed pipeline down the non-faiss branch with a stub vector store."""
    from docsgpt.parser import embedding_pipeline as ep

    monkeypatch.setattr(ep.settings, "VECTOR_STORE", "qdrant", raising=False)
    fake_store = MagicMock(name="vector_store")
    monkeypatch.setattr(ep.VectorCreator, "create_vectorstore", lambda *a, **kw: fake_store)
    return fake_store


def _embed_capturing(docs, source_id, tmp_path, task, attempt_id) -> list[str]:
    """Run the embed loop with a spy store write; return the chunk texts it embedded."""
    import docsgpt.parser.embedding_pipeline as ep_mod

    captured: list[str] = []
    original = ep_mod.add_texts_to_store_with_retry
    ep_mod.add_texts_to_store_with_retry = lambda store, batch, sid: captured.extend(d.page_content for d in batch)
    try:
        ep_mod.embed_and_store_documents(docs, str(tmp_path), source_id, task, attempt_id=attempt_id)
    finally:
        ep_mod.add_texts_to_store_with_retry = original
    return captured


def _seed_checkpoint(pg_conn, source_id: str, docs: list, *, last_index: int, attempt_id: str) -> None:
    """Write a checkpoint the way an earlier task embedding ``docs`` would have."""
    from docsgpt.parser.ingest_resume import chunk_fingerprint
    from docsgpt.storage.db.repositories.ingest_chunk_progress import IngestChunkProgressRepository

    repo = IngestChunkProgressRepository(pg_conn)
    fingerprint = chunk_fingerprint(docs, index_id=source_id)
    repo.init_progress(source_id, len(docs), attempt_id, fingerprint=fingerprint)
    repo.record_chunk(source_id, last_index=last_index, embedded_chunks=last_index + 1, fingerprint=fingerprint)


def _ingest_task(**kwargs):
    """A stand-in for the bound ``ingest`` Celery task as the embed loop sees it."""

    def run(directory, formats, job_name, user, file_path, filename, file_name_map=None, config=None,
            idempotency_key=None, source_id=None, copy_files=None):
        return None

    request = MagicMock()
    request.task = "docsgpt.api.user.tasks.ingest"
    request.args = ["inputs", [".md"], "job", "u-1"]
    request.kwargs = {"file_path": "inputs/u-1/job", "filename": "job", "idempotency_key": "k-1", **kwargs}
    task = MagicMock()
    task.request = request
    task.run = run
    return task


@pytest.mark.unit
class TestResumeAcrossTasks:
    def test_a_new_task_for_the_same_chunk_set_resumes(
        self, pg_conn, patch_pipeline_db, qdrant_store, tmp_path
    ):
        source_id = str(uuid.uuid4())
        docs = _make_docs(6)
        _seed_checkpoint(pg_conn, source_id, docs, last_index=2, attempt_id="task-killed")

        captured = _embed_capturing(_make_docs(6), source_id, tmp_path, MagicMock(), "task-new")

        assert captured == ["chunk-3", "chunk-4", "chunk-5"]
        qdrant_store.delete_index.assert_not_called()

    def test_a_changed_chunk_set_restarts_from_zero(
        self, pg_conn, patch_pipeline_db, qdrant_store, tmp_path
    ):
        source_id = str(uuid.uuid4())
        _seed_checkpoint(pg_conn, source_id, _make_docs(6), last_index=2, attempt_id="task-killed")
        changed = _make_docs(6)
        changed[4].page_content = "edited"

        captured = _embed_capturing(changed, source_id, tmp_path, MagicMock(), "task-new")

        assert captured == ["chunk-0", "chunk-1", "chunk-2", "chunk-3", "edited", "chunk-5"]
        qdrant_store.delete_index.assert_called_once()

    def test_another_embeddings_model_restarts_from_zero(
        self, pg_conn, patch_pipeline_db, qdrant_store, tmp_path, monkeypatch
    ):
        import docsgpt.parser.embedding_pipeline as ep_mod

        source_id = str(uuid.uuid4())
        _seed_checkpoint(pg_conn, source_id, _make_docs(4), last_index=1, attempt_id="task-killed")
        monkeypatch.setattr(ep_mod.settings, "EMBEDDINGS_NAME", "another/model", raising=False)

        captured = _embed_capturing(_make_docs(4), source_id, tmp_path, MagicMock(), "task-new")

        assert captured == ["chunk-0", "chunk-1", "chunk-2", "chunk-3"]

    def test_the_running_task_is_stored_for_a_resume(
        self, pg_conn, patch_pipeline_db, qdrant_store, tmp_path
    ):
        from docsgpt.storage.db.repositories.ingest_chunk_progress import IngestChunkProgressRepository

        source_id = str(uuid.uuid4())
        docs = _make_docs(3)
        import docsgpt.parser.embedding_pipeline as ep_mod

        original = ep_mod.add_texts_to_store_with_retry
        seen: list[dict] = []

        def _spy(store, batch, sid):
            seen.append(IngestChunkProgressRepository(pg_conn).get_progress(source_id)["dispatch"])

        ep_mod.add_texts_to_store_with_retry = _spy
        try:
            ep_mod.embed_and_store_documents(docs, str(tmp_path), source_id, _ingest_task(), attempt_id="task-1")
        finally:
            ep_mod.add_texts_to_store_with_retry = original

        assert seen[0] == {
            "task": "docsgpt.api.user.tasks.ingest",
            "kwargs": {
                "directory": "inputs",
                "formats": [".md"],
                "job_name": "job",
                "user": "u-1",
                "file_path": "inputs/u-1/job",
                "filename": "job",
                "idempotency_key": "k-1",
                # Pinned so a resume lands on this source even when the
                # first dispatch let the worker pick the id.
                "source_id": source_id,
            },
        }
        # The finished embed drops it.
        assert IngestChunkProgressRepository(pg_conn).get_progress(source_id)["dispatch"] is None

    def test_a_task_that_is_not_resumable_stores_nothing(
        self, pg_conn, patch_pipeline_db, qdrant_store, tmp_path
    ):
        from docsgpt.parser.ingest_resume import dispatch_of

        task = _ingest_task()
        task.request.task = "docsgpt.api.user.tasks.ingest_connector_task"
        assert dispatch_of(task, "s-1") is None
        assert dispatch_of(MagicMock(), "s-1") is None



class _Destination(BaseVectorStore):
    """Keep the actual rows independently of the progress reported to PostgreSQL."""

    def __init__(self) -> None:
        self.rows: list[str] = []
        self.paths: list[str | None] = []
        self.written: list[str] = []
        self.drop_last = False

    def delete_index(self) -> None:
        self.rows.clear()
        self.paths.clear()

    def add_texts(self, texts: list[str], metadatas: list[dict]) -> list[str]:
        accepted = texts[:-1] if self.drop_last else texts
        self.rows.extend(accepted)
        self.paths.extend(meta.get("path") for meta in metadatas[:len(accepted)])
        self.written.extend(accepted)
        return list(accepted)

    def _scan_chunks(self) -> list[dict]:
        return [{"text": text} for text in self.rows]


@pytest.fixture
def destinations(monkeypatch, patch_pipeline_db):
    """Give each store and index its own persistent rows, with a two-chunk first batch."""
    stores = {}

    def create(backend, *, source_id, **kwargs):
        return stores.setdefault((backend, ep.settings.QDRANT_COLLECTION_NAME, source_id), _Destination())

    monkeypatch.setattr(ep.VectorCreator, "create_vectorstore", create)
    monkeypatch.setattr(ep.settings, "EMBEDDINGS_BATCH_SIZE", 2)
    monkeypatch.setattr(ep.settings, "VECTOR_STORE", "qdrant")
    monkeypatch.setattr(ep.settings, "QDRANT_COLLECTION_NAME", "first")
    return stores


@pytest.mark.unit
class TestDestinationCheckpoints:
    """A restart must leave all three texts in the actual destination."""

    texts = ["chunk-0", "chunk-1", "chunk-2"]

    @staticmethod
    def _interrupt(source_id, tmp_path, pg_conn, index_id=None):
        task = MagicMock()
        task.update_state.side_effect = [None, KeyboardInterrupt]
        with pytest.raises(KeyboardInterrupt):
            ep.embed_and_store_documents(
                _make_docs(3), str(tmp_path), source_id, task, attempt_id="job", index_id=index_id,
            )
        assert IngestChunkProgressRepository(pg_conn).get_progress(source_id)["embedded_chunks"] == 2

    @pytest.mark.parametrize("retry", ["job", "new-job"])
    @pytest.mark.parametrize("switch", ["backend", "collection", "staging", "nothing", "lost-prefix", "extra-row"])
    def test_interrupt_and_resume(self, pg_conn, tmp_path, destinations, monkeypatch, retry, switch):
        source_id = str(uuid.uuid4())
        self._interrupt(source_id, tmp_path, pg_conn)
        first = destinations["qdrant", "first", source_id]
        assert first.rows == self.texts[:2]
        first.written.clear()
        index_id = source_id
        if switch == "backend":
            monkeypatch.setattr(ep.settings, "VECTOR_STORE", "pgvector")
        elif switch == "collection":
            monkeypatch.setattr(ep.settings, "QDRANT_COLLECTION_NAME", "second")
        elif switch == "staging":
            index_id = f"{source_id}:staging"
        elif switch == "lost-prefix":
            first.rows.clear()
        elif switch == "extra-row":
            first.rows.append("written just before a crash")

        ep.embed_and_store_documents(
            _make_docs(3), str(tmp_path), source_id, MagicMock(), attempt_id=retry, index_id=index_id,
        )
        ep.assert_index_complete(source_id)
        destination = destinations[ep.settings.VECTOR_STORE, ep.settings.QDRANT_COLLECTION_NAME, index_id]
        assert destination.rows == self.texts
        assert destination.written == (self.texts[2:] if switch == "nothing" else self.texts)
        if destination is not first:
            assert first.rows == self.texts[:2]

    @pytest.mark.parametrize("changed", [None, "OCEANBASE_URI", "OCEANBASE_TABLE_NAME"])
    def test_oceanbase_resume_requires_the_same_database_and_table(
        self, pg_conn: Connection, patch_pipeline_db: None, tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch, changed: str | None,
    ) -> None:
        """A matching row count in another OceanBase destination cannot justify skipping chunks."""
        monkeypatch.setattr(ep.settings, "VECTOR_STORE", "oceanbase")
        monkeypatch.setattr(ep.settings, "OCEANBASE_URI", "mysql://user@host:2881/first")
        monkeypatch.setattr(ep.settings, "OCEANBASE_TABLE_NAME", "chunks")
        source_id = str(uuid.uuid4())
        docs = _make_docs(3)
        _seed_checkpoint(pg_conn, source_id, docs, last_index=1, attempt_id="job")

        destination = _Destination()
        monkeypatch.setattr(ep.VectorCreator, "create_vectorstore", lambda *args, **kwargs: destination)
        if changed == "OCEANBASE_URI":
            monkeypatch.setattr(ep.settings, changed, "mysql://user@host:2881/second")
        elif changed == "OCEANBASE_TABLE_NAME":
            monkeypatch.setattr(ep.settings, changed, "other_chunks")
        destination.rows = ["stale", "rows"] if changed else self.texts[:2]
        ep.embed_and_store_documents(docs, str(tmp_path), source_id, MagicMock(), attempt_id="job")
        ep.assert_index_complete(source_id)
        assert destination.rows == self.texts
        assert destination.written == (self.texts if changed else self.texts[2:])

    @pytest.mark.parametrize("renamed", [True, False])
    def test_resuming_identical_text_requires_the_same_document_identities(
        self, pg_conn, tmp_path, destinations, renamed,
    ):
        """A renamed S3 key changes the index even when the text and chunk count are identical."""
        source_id = str(uuid.uuid4())

        def files(middle: str, fetched_at: str) -> list[_LCDoc]:
            return [
                _LCDoc(content, {"doc_key": f"s3://reports/{path}", "path": path, "fetched_at": fetched_at})
                for content, path in zip(self.texts, ["a", middle, "d"])
            ]

        task = MagicMock()
        task.update_state.side_effect = [None, KeyboardInterrupt]
        with pytest.raises(KeyboardInterrupt):
            ep.embed_and_store_documents(files("b", "first"), str(tmp_path), source_id, task, attempt_id="job")
        destination = destinations["qdrant", "first", source_id]
        assert destination.paths == ["a", "b"]
        destination.written.clear()

        middle = "c" if renamed else "b"
        ep.embed_and_store_documents(files(middle, "later"), str(tmp_path), source_id, MagicMock(), attempt_id="job")
        ep.assert_index_complete(source_id)
        assert destination.rows == self.texts
        assert destination.paths == ["a", middle, "d"]
        assert destination.written == (self.texts if renamed else self.texts[2:])

    @pytest.mark.parametrize("staged", [False, True])
    def test_a_pre_upgrade_digest_cannot_justify_resuming_even_with_the_right_count(
        self, pg_conn, tmp_path, destinations, staged,
    ):
        source_id = str(uuid.uuid4())
        index_id = f"{source_id}:staging" if staged else source_id
        old = hashlib.sha256(str(ep.settings.EMBEDDINGS_NAME or "").encode())
        for chunk in self.texts:
            old.update(len(chunk).to_bytes(8, "big"))
            old.update(chunk.encode())
        digest = old.hexdigest()
        if staged:
            digest = hashlib.sha256(f"{index_id}\n{digest}".encode()).hexdigest()
        repo = IngestChunkProgressRepository(pg_conn)
        repo.init_progress(source_id, 3, "job", fingerprint=digest)
        repo.record_chunk(source_id, last_index=1, embedded_chunks=2, fingerprint=digest)
        store = destinations["qdrant", "first", index_id] = _Destination()
        store.rows = ["left over", "from an older build"]

        ep.embed_and_store_documents(
            _make_docs(3), str(tmp_path), source_id, MagicMock(), attempt_id="job", index_id=index_id,
        )
        assert store.rows == store.written == self.texts

    def test_switch_back_after_an_interruption_in_both_stores(self, pg_conn, tmp_path, destinations, monkeypatch):
        source_id = str(uuid.uuid4())
        staging = f"{source_id}:staging"
        self._interrupt(source_id, tmp_path, pg_conn, staging)
        first = destinations["qdrant", "first", staging]
        first.written.clear()
        monkeypatch.setattr(ep.settings, "VECTOR_STORE", "pgvector")
        self._interrupt(source_id, tmp_path, pg_conn, staging)
        assert destinations["pgvector", "first", staging].rows == self.texts[:2]
        monkeypatch.setattr(ep.settings, "VECTOR_STORE", "qdrant")
        ep.embed_and_store_documents(
            _make_docs(3), str(tmp_path), source_id, MagicMock(), attempt_id="job", index_id=staging,
        )
        assert first.rows == first.written == self.texts

    def test_a_short_write_cannot_finish_even_when_the_store_reports_success(self, pg_conn, tmp_path, destinations):
        source_id = str(uuid.uuid4())
        store = destinations["qdrant", "first", source_id] = _Destination()
        store.drop_last = True
        with pytest.raises(ep.EmbeddingPipelineError, match="partial index"):
            ep.embed_and_store_documents(_make_docs(3), str(tmp_path), source_id, MagicMock(), attempt_id="job")
        assert IngestChunkProgressRepository(pg_conn).get_progress(source_id)["embedded_chunks"] < 3
        store.drop_last = False
        ep.embed_and_store_documents(_make_docs(3), str(tmp_path), source_id, MagicMock(), attempt_id="job")
        assert store.rows == self.texts


@pytest.mark.unit
class TestStagedEmbed:
    """A full rebuild embeds under a staging id; its checkpoint stays on the source."""

    @pytest.fixture
    def stores(self, monkeypatch):
        from docsgpt.parser import embedding_pipeline as ep

        monkeypatch.setattr(ep.settings, "VECTOR_STORE", "pgvector", raising=False)
        built = {}

        def _create(store_type, *args, source_id=None, **kwargs):
            return built.setdefault(source_id, MagicMock(name=f"store:{source_id}"))

        monkeypatch.setattr(ep.VectorCreator, "create_vectorstore", _create)
        return built

    def test_the_chunks_go_to_the_staging_id_and_the_live_index_is_not_wiped(
        self, pg_conn, patch_pipeline_db, stores, tmp_path
    ):
        import docsgpt.parser.embedding_pipeline as ep_mod
        from docsgpt.storage.db.repositories.ingest_chunk_progress import IngestChunkProgressRepository

        source_id = str(uuid.uuid4())
        staging = f"{source_id}:staging"
        stored = ep_mod.embed_and_store_documents(
            _make_docs(3), str(tmp_path), source_id, MagicMock(), attempt_id="att-1", index_id=staging,
        )

        assert stored == 3
        assert set(stores) == {staging}
        stores[staging].delete_index.assert_called_once()
        metadatas = stores[staging].add_texts.call_args.kwargs["metadatas"]
        # Written with the source's own id: the swap moves the rows, not their metadata.
        assert {m["source_id"] for m in metadatas} == {source_id}
        progress = IngestChunkProgressRepository(pg_conn).get_progress(source_id)
        assert (progress["embedded_chunks"], progress["total_chunks"]) == (3, 3)

    def test_a_staged_run_never_resumes_an_in_place_checkpoint(
        self, pg_conn, patch_pipeline_db, stores, tmp_path
    ):
        # The first chunks of an in-place run sit under the live id, which the swap replaces.
        source_id = str(uuid.uuid4())
        docs = _make_docs(6)
        _seed_checkpoint(pg_conn, source_id, docs, last_index=2, attempt_id="task-killed")
        import docsgpt.parser.embedding_pipeline as ep_mod

        captured: list[str] = []
        original = ep_mod.add_texts_to_store_with_retry
        ep_mod.add_texts_to_store_with_retry = lambda store, batch, sid: captured.extend(d.page_content for d in batch)
        try:
            ep_mod.embed_and_store_documents(
                _make_docs(6), str(tmp_path), source_id, MagicMock(), attempt_id="task-new",
                index_id=f"{source_id}:staging",
            )
        finally:
            ep_mod.add_texts_to_store_with_retry = original

        assert captured == [f"chunk-{i}" for i in range(6)]

    def test_a_staged_run_resumes_its_own_checkpoint(self, pg_conn, patch_pipeline_db, stores, tmp_path):
        import docsgpt.parser.embedding_pipeline as ep_mod

        source_id = str(uuid.uuid4())
        staging = f"{source_id}:staging"
        captured: list[str] = []
        original = ep_mod.add_texts_to_store_with_retry

        def _fail_at_chunk_three(store, batch, sid):
            # A batch is written whole or not at all; chunk 3 can't be embedded.
            if any(doc.page_content == "chunk-3" for doc in batch):
                raise RuntimeError("embeddings down")
            captured.extend(doc.page_content for doc in batch)

        ep_mod.add_texts_to_store_with_retry = _fail_at_chunk_three
        try:
            with pytest.raises(ep_mod.EmbeddingPipelineError):
                ep_mod.embed_and_store_documents(
                    _make_docs(6), str(tmp_path), source_id, MagicMock(), attempt_id="task-killed", index_id=staging,
                )
            captured.clear()
            ep_mod.add_texts_to_store_with_retry = lambda store, batch, sid: captured.extend(
                d.page_content for d in batch
            )
            ep_mod.embed_and_store_documents(
                _make_docs(6), str(tmp_path), source_id, MagicMock(), attempt_id="task-new", index_id=staging,
            )
        finally:
            ep_mod.add_texts_to_store_with_retry = original

        assert captured == ["chunk-3", "chunk-4", "chunk-5"]
        stores[staging].delete_index.assert_called_once()


@pytest.mark.unit
class TestIngestHeartbeat:
    def test_loop_bumps_last_updated_then_exits(
        self, pg_conn, patch_worker_db, monkeypatch
    ):
        """One tick of the heartbeat must move ``last_updated`` forward."""
        from docsgpt import worker

        source_id = str(uuid.uuid4())
        # Seed a row with ``last_updated`` deliberately in the past so we
        # can assert the heartbeat tick moves it forward.
        pg_conn.execute(
            text(
                """
                INSERT INTO ingest_chunk_progress
                    (source_id, total_chunks, embedded_chunks, last_index, last_updated)
                VALUES (CAST(:sid AS uuid), 1, 0, -1, now() - interval '1 hour')
                """
            ),
            {"sid": source_id},
        )
        before = pg_conn.execute(
            text(
                "SELECT last_updated FROM ingest_chunk_progress "
                "WHERE source_id = CAST(:sid AS uuid)"
            ),
            {"sid": source_id},
        ).fetchone()._mapping["last_updated"]

        stop_event = threading.Event()
        # First call returns False -> loop body runs once. Second returns
        # True -> loop exits cleanly.
        wait_returns = iter([False, True])
        monkeypatch.setattr(stop_event, "wait", lambda interval: next(wait_returns))

        worker._ingest_heartbeat_loop(source_id, stop_event, interval=0)

        after = pg_conn.execute(
            text(
                "SELECT last_updated FROM ingest_chunk_progress "
                "WHERE source_id = CAST(:sid AS uuid)"
            ),
            {"sid": source_id},
        ).fetchone()._mapping["last_updated"]
        assert after > before

    def test_loop_swallows_db_errors(self, monkeypatch):
        """A failing DB call must not crash the daemon — it should keep ticking."""
        from docsgpt import worker

        @contextmanager
        def _broken_session():
            raise RuntimeError("boom")
            yield  # pragma: no cover

        monkeypatch.setattr(worker, "db_session", _broken_session)

        stop_event = threading.Event()
        wait_returns = iter([False, False, True])
        monkeypatch.setattr(stop_event, "wait", lambda interval: next(wait_returns))

        # Should not raise — failures are logged, loop continues.
        worker._ingest_heartbeat_loop("00000000-0000-0000-0000-000000000000", stop_event, interval=0)

    def test_start_and_stop_helpers_join_quickly(self, monkeypatch):
        """``_start_ingest_heartbeat`` + ``_stop_ingest_heartbeat`` must not hang."""
        from docsgpt import worker

        @contextmanager
        def _noop_session():
            yield MagicMock()

        monkeypatch.setattr(worker, "db_session", _noop_session)

        thread, stop_event = worker._start_ingest_heartbeat(
            "00000000-0000-0000-0000-000000000000"
        )
        assert thread.is_alive()
        worker._stop_ingest_heartbeat(thread, stop_event)
        assert not thread.is_alive()

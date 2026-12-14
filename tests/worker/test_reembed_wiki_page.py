"""Tests for the per-page wiki re-embed worker and Celery task.

The worker loads the source row from the ephemeral DB, then re-embeds (or
purges) one wiki page. The vector store, ``ChunkerCreator``, and the page
lookup are mocked so no live embeddings run; the ``sources`` row is real so
``SourcesRepository.get_any`` resolves.
"""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest
from celery.exceptions import Retry

from docsgpt import worker
from docsgpt.parser.schema.base import Document
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.vectorstore.index_lock import SourceBusy


def _seed_source(pg_conn) -> str:
    src = SourcesRepository(pg_conn).create(
        "wiki-set",
        user_id="alice",
        type="wiki",
        config={"kind": "wiki"},
    )
    return str(src["id"])


def _patch_store(monkeypatch, store):
    monkeypatch.setattr(
        "docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore",
        lambda *a, **kw: store,
    )


def _patch_repo(monkeypatch, page):
    """Replace ``WikiPagesRepository`` with one returning ``page`` and a stub setter."""
    repo = MagicMock(name="wiki_repo")
    repo.get_by_path.return_value = page
    repo.set_embed_status.return_value = True
    monkeypatch.setattr(
        "docsgpt.worker.WikiPagesRepository", lambda conn: repo
    )
    return repo


def _patch_chunker(monkeypatch, chunks):
    calls: list[dict] = []

    def _create_chunker(strategy, **kwargs):
        calls.append({"strategy": strategy, **kwargs})
        chunker = MagicMock(name="chunker")
        chunker.chunk.return_value = chunks
        return chunker

    monkeypatch.setattr(
        "docsgpt.worker.ChunkerCreator.create_chunker",
        staticmethod(_create_chunker),
    )
    return calls


@pytest.mark.unit
class TestReembedWikiPageWorker:
    def test_page_exists_reembeds(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker

        source_id = _seed_source(pg_conn)

        store = MagicMock(name="vector_store")
        store.chunk_ids_by_source_paths.return_value = ["1", "2", "3"]
        store.delete_chunks.return_value = 3
        _patch_store(monkeypatch, store)

        repo = _patch_repo(
            monkeypatch,
            {"content": "page body", "title": "Page Title"},
        )
        _patch_chunker(
            monkeypatch,
            [Document(text="c1"), Document(text="c2")],
        )

        result = worker.reembed_wiki_page_worker(
            task_self, source_id, "guide/intro.md", "hash-1", "alice"
        )

        store.delete_chunks.assert_called_once_with(["1", "2", "3"])
        # One call per page: FAISS saves the whole index on every add.
        store.add_chunk.assert_not_called()
        store.add_chunks.assert_called_once()
        texts, metadatas = store.add_chunks.call_args.args
        assert texts == ["c1", "c2"]
        for metadata in metadatas:
            assert metadata["source"] == "guide/intro.md"
            assert metadata["title"] == "Page Title"
            assert metadata["filename"] == "intro.md"
        repo.set_embed_status.assert_called_once_with(
            source_id, "guide/intro.md", "embedded", version=None, page_id=None
        )
        assert result == {"status": "embedded", "added": 2, "deleted": 3}

    def test_a_reembed_records_the_wikis_chunk_totals(self, pg_conn, patch_worker_db, task_self, monkeypatch):
        from docsgpt import worker

        source_id = _seed_source(pg_conn)
        store = MagicMock(name="vector_store")
        store.chunk_ids_by_source_paths.return_value = []
        store.delete_chunks.return_value = 0
        # What the wiki's index holds once the page is in.
        store.get_chunks.return_value = [{"text": "c1"}, {"text": "c2"}, {"text": "other page"}]
        _patch_store(monkeypatch, store)
        _patch_repo(monkeypatch, {"content": "page body", "title": "Page Title"})
        _patch_chunker(monkeypatch, [Document(text="c1"), Document(text="c2")])

        worker.reembed_wiki_page_worker(task_self, source_id, "guide/intro.md", "hash-1", "alice")

        row = SourcesRepository(pg_conn).get(source_id, "alice")
        assert (row["chunk_count"], row["byte_size"]) == (3, 2 + 2 + len("other page"))

    def test_chunk_metadata_survives_the_rewrite(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        """The chunker's own metadata -- ``token_count`` above all -- has to
        reach the store, or the source viewer shows "-" for every wiki chunk.
        """
        from docsgpt import worker

        source_id = _seed_source(pg_conn)

        store = MagicMock(name="vector_store")
        store.chunk_ids_by_source_paths.return_value = []
        _patch_store(monkeypatch, store)

        _patch_repo(monkeypatch, {"content": "page body", "title": "Page Title"})
        _patch_chunker(
            monkeypatch,
            [
                Document(text="c1", extra_info={"token_count": 11, "custom": "keep"}),
                Document(text="c2", extra_info={"token_count": 7}),
            ],
        )

        worker.reembed_wiki_page_worker(
            task_self, source_id, "guide/intro.md", "hash-1", "alice"
        )

        metadatas = store.add_chunks.call_args.args[1]
        assert [metadata["token_count"] for metadata in metadatas] == [11, 7]
        assert metadatas[0]["custom"] == "keep"

    def test_page_identity_wins_over_stale_chunk_metadata(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        """Whatever the chunker inherited, the page's own path and title are
        what the store is keyed and filtered on.
        """
        from docsgpt import worker

        source_id = _seed_source(pg_conn)

        store = MagicMock(name="vector_store")
        store.chunk_ids_by_source_paths.return_value = []
        _patch_store(monkeypatch, store)

        _patch_repo(monkeypatch, {"content": "body", "title": "Page Title"})
        _patch_chunker(
            monkeypatch,
            [
                Document(
                    text="c1",
                    extra_info={
                        "source": "stale/path.md",
                        "title": "Stale",
                        "filename": "stale/path.md",
                        "token_count": 5,
                    },
                )
            ],
        )

        worker.reembed_wiki_page_worker(
            task_self, source_id, "guide/intro.md", "hash-1", "alice"
        )

        metadata = store.add_chunks.call_args.args[1][0]
        assert metadata["source"] == "guide/intro.md"
        assert metadata["filename"] == "intro.md"
        assert metadata["title"] == "Page Title"
        assert metadata["token_count"] == 5

    def test_a_reembed_stamps_the_model_on_the_source(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        """Wiki sources are created with ``model`` NULL, which the boot mismatch
        check reads as the legacy model and reports as stale on every startup.
        Stamping here heals a source created before it was recorded.
        """
        from docsgpt import worker
        from docsgpt.core.settings import settings

        source_id = _seed_source(pg_conn)
        assert SourcesRepository(pg_conn).get_any(source_id, "alice")["model"] is None

        _patch_store(monkeypatch, MagicMock(name="vector_store"))
        _patch_repo(monkeypatch, {"content": "body", "title": "T"})
        _patch_chunker(monkeypatch, [Document(text="c1")])

        worker.reembed_wiki_page_worker(
            task_self, source_id, "p.md", "hash-1", "alice"
        )

        row = SourcesRepository(pg_conn).get_any(source_id, "alice")
        assert row["model"] == settings.EMBEDDINGS_NAME

    def test_a_purge_leaves_the_model_alone(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        """Deleting a page embeds nothing, so it claims nothing about the model."""
        from docsgpt import worker

        source_id = _seed_source(pg_conn)
        _patch_store(monkeypatch, MagicMock(name="vector_store"))
        _patch_repo(monkeypatch, None)

        worker.reembed_wiki_page_worker(
            task_self, source_id, "gone.md", "hash-x", "alice"
        )

        assert SourcesRepository(pg_conn).get_any(source_id, "alice")["model"] is None

    def test_page_missing_purges(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker

        source_id = _seed_source(pg_conn)

        store = MagicMock(name="vector_store")
        store.chunk_ids_by_source_paths.return_value = ["1", "2", "3", "4"]
        store.delete_chunks.return_value = 4
        _patch_store(monkeypatch, store)

        repo = _patch_repo(monkeypatch, None)

        result = worker.reembed_wiki_page_worker(
            task_self, source_id, "old/page.md", "hash-x", "alice"
        )

        store.delete_chunks.assert_called_once_with(["1", "2", "3", "4"])
        store.add_chunks.assert_not_called()
        repo.set_embed_status.assert_not_called()
        assert result == {"status": "deleted", "deleted": 4}

    def test_embed_failure_sets_failed_and_reraises(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker

        source_id = _seed_source(pg_conn)

        store = MagicMock(name="vector_store")
        store.chunk_ids_by_source_paths.return_value = []
        store.add_chunks.side_effect = RuntimeError("embed boom")
        _patch_store(monkeypatch, store)

        repo = _patch_repo(
            monkeypatch, {"content": "page body", "title": "T"}
        )
        _patch_chunker(monkeypatch, [Document(text="c1")])

        with pytest.raises(RuntimeError, match="embed boom"):
            worker.reembed_wiki_page_worker(
                task_self, source_id, "p.md", "hash-2", "alice"
            )

        repo.set_embed_status.assert_called_once_with(source_id, "p.md", "failed", version=None, page_id=None)

    def test_a_catalog_write_whose_repair_mark_fails_marks_the_page_failed(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        """The row could not be written nor the source marked for a repair: the task fails, so its retries run."""
        from docsgpt.vectorstore.staged_rebuild import CatalogRepairUnrecorded

        source_id = _seed_source(pg_conn)

        store = MagicMock(name="vector_store")
        store.chunk_ids_by_source_paths.return_value = []
        _patch_store(monkeypatch, store)

        repo = _patch_repo(monkeypatch, {"content": "page body", "title": "T"})
        _patch_chunker(monkeypatch, [Document(text="c1")])

        def _unrecorded(source_id, records, paths):
            raise CatalogRepairUnrecorded(f"Could not record that the catalog of source {source_id} is stale")

        monkeypatch.setattr(worker, "_write_page_documents", _unrecorded)

        with pytest.raises(CatalogRepairUnrecorded):
            worker.reembed_wiki_page_worker(task_self, source_id, "p.md", "hash-2", "alice")

        store.add_chunks.assert_called_once()
        repo.set_embed_status.assert_called_once_with(source_id, "p.md", "failed", version=None, page_id=None)


@pytest.mark.unit
class TestReembedWikiPageTask:
    def test_idempotency_key_is_content_hash(self, pg_conn, monkeypatch):
        """A redelivery with the same content_hash key short-circuits the worker."""
        from docsgpt.api.user import tasks

        @contextmanager
        def _yield():
            yield pg_conn

        monkeypatch.setattr(
            "docsgpt.api.user.idempotency.db_session", _yield
        )
        monkeypatch.setattr(
            "docsgpt.api.user.idempotency.db_readonly", _yield
        )

        calls: list[str] = []

        def _fake_worker(self, source_id, path, content_hash, user, idempotency_key=None):
            calls.append(content_hash)
            return {"status": "embedded", "added": 1, "deleted": 0}

        monkeypatch.setattr(tasks, "reembed_wiki_page_worker", _fake_worker)

        first = tasks.reembed_wiki_page(
            "src-1", "p.md", "abc123", "alice", idempotency_key="abc123",
        )
        second = tasks.reembed_wiki_page(
            "src-1", "p.md", "abc123", "alice", idempotency_key="abc123",
        )

        assert first == second
        assert len(calls) == 1


@pytest.mark.unit
class TestReembedTakesTurns:
    def test_reembeds_holding_the_source_index_lock(self, pg_conn, patch_worker_db, task_self, monkeypatch, held_lock):
        # Two pages re-embedded at once on FAISS each load, change and save
        # the whole index: the later save drops the other page's chunks.
        source_id = _seed_source(pg_conn)
        store = MagicMock(name="vector_store")
        store.chunk_ids_by_source_paths.side_effect = lambda paths: held_lock.append("deleting") or []
        store.add_chunks.side_effect = lambda *a, **k: held_lock.append("adding")
        _patch_store(monkeypatch, store)
        _patch_repo(monkeypatch, {"content": "page body", "title": "T"})
        _patch_chunker(monkeypatch, [Document(text="c1")])

        worker.reembed_wiki_page_worker(task_self, source_id, "p.md", "h", "alice")

        assert held_lock == [source_id, "deleting", "adding", "released"]

    def test_a_busy_source_retries_the_task_later(self, pg_conn, patch_worker_db, task_self, monkeypatch, busy_lock):
        source_id = _seed_source(pg_conn)
        store = MagicMock(name="vector_store")
        _patch_store(monkeypatch, store)
        repo = _patch_repo(monkeypatch, {"content": "page body", "title": "T"})
        busy_lock()
        task_self.retry.side_effect = lambda **kwargs: Retry()

        with pytest.raises(Retry):
            worker.reembed_wiki_page_worker(task_self, source_id, "p.md", "h", "alice")

        assert task_self.retry.call_args.kwargs["countdown"] > 0
        assert isinstance(task_self.retry.call_args.kwargs["exc"], SourceBusy)
        store.chunk_ids_by_source_paths.assert_not_called()
        repo.set_embed_status.assert_not_called()

    def test_a_source_busy_past_the_retries_marks_the_page_failed(
        self, pg_conn, patch_worker_db, task_self, monkeypatch, busy_lock,
    ):
        source_id = _seed_source(pg_conn)
        _patch_store(monkeypatch, MagicMock(name="vector_store"))
        repo = _patch_repo(monkeypatch, {"content": "page body", "title": "T"})
        busy_lock()

        def exhausted(exc=None, **kwargs):
            raise exc

        task_self.retry.side_effect = exhausted

        with pytest.raises(SourceBusy):
            worker.reembed_wiki_page_worker(task_self, source_id, "p.md", "h", "alice")

        repo.set_embed_status.assert_called_once_with(source_id, "p.md", "failed")


@pytest.mark.unit
class TestAFailureMarksOnlyItsOwnPage:
    """A task that fails before it reads the page at its path never marks another page there."""

    @pytest.mark.parametrize("content_hash, key, marked", [
        ("h", "reembed-wiki:3f1c:4:p.md", {"page_id": "3f1c", "version": 4}),
        ("h", "reembed-wiki:3f1c:4:p.md:requeue:2", {"page_id": "3f1c", "version": 4}),
        ("h", "reembed-wiki:3f1c:4:p.md:rebuild:model-b", {"page_id": "3f1c", "version": 4}),
        ("", "purge-wiki:src-1:p.md:0f3c", None),
        ("", "purge-wiki:src-1:p.md:0f3c.1", None),
        ("", None, None),
        ("h", None, {}),
    ], ids=["re_embed", "re_embed_sent_again", "rebuild", "purge", "purge_sent_again", "keyless_purge",
            "keyless_re_embed"])
    def test_which_page_a_failure_marks(self, content_hash, key, marked):
        assert worker._wiki_failure_mark(content_hash, key) == marked

    def test_a_purge_busy_past_the_retries_marks_no_page(
        self, pg_conn, patch_worker_db, task_self, monkeypatch, busy_lock,
    ):
        source_id = _seed_source(pg_conn)
        _patch_store(monkeypatch, MagicMock(name="vector_store"))
        repo = _patch_repo(monkeypatch, {"content": "page body", "title": "T"})
        busy_lock()

        def exhausted(exc=None, **kwargs):
            raise exc

        task_self.retry.side_effect = exhausted

        with pytest.raises(SourceBusy):
            worker.reembed_wiki_page_worker(
                task_self, source_id, "p.md", "", "alice", idempotency_key=f"purge-wiki:{source_id}:p.md:0f3c",
            )

        repo.set_embed_status.assert_not_called()

    def test_a_re_embed_busy_past_the_retries_marks_only_its_page(
        self, pg_conn, patch_worker_db, task_self, monkeypatch, busy_lock,
    ):
        source_id = _seed_source(pg_conn)
        _patch_store(monkeypatch, MagicMock(name="vector_store"))
        repo = _patch_repo(monkeypatch, {"content": "page body", "title": "T"})
        busy_lock()

        def exhausted(exc=None, **kwargs):
            raise exc

        task_self.retry.side_effect = exhausted

        with pytest.raises(SourceBusy):
            worker.reembed_wiki_page_worker(
                task_self, source_id, "p.md", "h", "alice", idempotency_key="reembed-wiki:3f1c:4:p.md",
            )

        repo.set_embed_status.assert_called_once_with(source_id, "p.md", "failed", page_id="3f1c", version=4)

    @pytest.mark.parametrize("content_hash, key, marked", [
        ("", "purge-wiki:src:p.md:0f3c", None),
        ("h", "reembed-wiki:3f1c:4:p.md", {"page_id": "3f1c", "version": 4}),
    ], ids=["purge", "re_embed"])
    def test_a_failure_before_the_page_is_read_marks_only_the_page_sent_for(
        self, pg_conn, patch_worker_db, task_self, monkeypatch, content_hash, key, marked,
    ):
        source_id = _seed_source(pg_conn)
        store = MagicMock(name="vector_store")
        store.chunk_ids_by_source_paths.side_effect = RuntimeError("store unreachable")
        _patch_store(monkeypatch, store)
        repo = _patch_repo(monkeypatch, {"content": "page body", "title": "T"})

        with pytest.raises(RuntimeError, match="store unreachable"):
            worker.reembed_wiki_page_worker(task_self, source_id, "p.md", content_hash, "alice", idempotency_key=key)

        if marked is None:
            repo.set_embed_status.assert_not_called()
        else:
            repo.set_embed_status.assert_called_once_with(source_id, "p.md", "failed", **marked)

    def test_the_task_hands_the_worker_its_key(self, monkeypatch):
        from docsgpt.api.user import tasks

        seen = {}

        def _fake_worker(self, source_id, path, content_hash, user, idempotency_key=None):
            seen["key"] = idempotency_key
            return {"status": "embedded"}

        monkeypatch.setattr(tasks, "reembed_wiki_page_worker", _fake_worker)
        monkeypatch.setattr("docsgpt.api.user.idempotency._lookup_completed", lambda key: None)
        monkeypatch.setattr("docsgpt.api.user.idempotency._try_claim_lease", lambda *a, **k: 1)
        monkeypatch.setattr("docsgpt.api.user.idempotency._finalize", lambda *a, **k: None)
        monkeypatch.setattr("docsgpt.api.user.idempotency._start_lease_heartbeat", lambda *a, **k: (None, None))
        monkeypatch.setattr("docsgpt.api.user.idempotency._stop_lease_heartbeat", lambda *a, **k: None)

        tasks.reembed_wiki_page("src", "p.md", "h", "alice", idempotency_key="reembed-wiki:3f1c:4:p.md")

        assert seen["key"] == "reembed-wiki:3f1c:4:p.md"


class _ThreeDimEmbeddings:
    """Deterministic embeddings for a real FAISS index."""

    dimension = 3

    def embed_query(self, query):
        return [1.0, 0.0, 0.0]

    def embed_documents(self, documents):
        return [[1.0, 0.0, 0.0] for _ in documents]


@pytest.mark.unit
class TestReembedOnAFreshFaissWiki:
    """A wiki made from nothing has no FAISS index until its first page is embedded."""

    @pytest.fixture
    def faiss_wiki(self, pg_conn, tmp_path, monkeypatch):
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository
        from docsgpt.storage.local import LocalStorage

        storage = LocalStorage(base_dir=str(tmp_path))
        monkeypatch.setattr(worker.settings, "VECTOR_STORE", "faiss")
        monkeypatch.setattr(
            "docsgpt.vectorstore.base.BaseVectorStore._get_embeddings",
            lambda self, name, key=None: _ThreeDimEmbeddings(),
        )
        monkeypatch.setattr("docsgpt.vectorstore.faiss.StorageCreator.get_storage", lambda: storage)
        _patch_chunker(monkeypatch, [Document(text="c1"), Document(text="c2")])
        source_id = _seed_source(pg_conn)
        WikiPagesRepository(pg_conn).upsert(source_id, "/index.md", "body", updated_via="human")
        return source_id

    def test_the_first_page_creates_the_index_and_ends_embedded(
        self, pg_conn, patch_worker_db, task_self, held_lock, faiss_wiki,
    ):
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository
        from docsgpt.vectorstore.faiss import FaissStore

        result = worker.reembed_wiki_page_worker(task_self, faiss_wiki, "/index.md", "h", "alice")

        assert result == {"status": "embedded", "added": 2, "deleted": 0}
        assert WikiPagesRepository(pg_conn).get_by_path(faiss_wiki, "/index.md")["embed_status"] == "embedded"
        stored = FaissStore(faiss_wiki, "key").get_chunks()
        assert [c["metadata"]["source"] for c in stored] == ["index.md", "index.md"]

    def test_a_failed_open_ends_failed_not_pending(
        self, pg_conn, patch_worker_db, task_self, held_lock, faiss_wiki, monkeypatch,
    ):
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        def _refuse(*args, **kwargs):
            raise RuntimeError("store unreachable")

        monkeypatch.setattr("docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", _refuse)

        with pytest.raises(RuntimeError, match="store unreachable"):
            worker.reembed_wiki_page_worker(task_self, faiss_wiki, "/index.md", "h", "alice")

        assert WikiPagesRepository(pg_conn).get_by_path(faiss_wiki, "/index.md")["embed_status"] == "failed"


@pytest.mark.unit
class TestAnEditDuringAnEmbed:
    """The worker marks the version it embedded, never a newer one written meanwhile."""

    def _store(self, on_add=None):
        store = MagicMock(name="vector_store")
        store.chunk_ids_by_source_paths.return_value = []
        store.chunk_ids_by_source_paths.return_value = []
        if on_add is not None:
            store.add_chunks.side_effect = on_add
        return store

    def test_an_edit_while_embedding_ends_pending_then_re_embeds(
        self, pg_conn, patch_worker_db, task_self, held_lock, monkeypatch,
    ):
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        source_id = _seed_source(pg_conn)
        repo = WikiPagesRepository(pg_conn)
        repo.upsert(source_id, "/p.md", "first", title="P", updated_via="human")
        monkeypatch.setattr(
            "docsgpt.worker.ChunkerCreator.create_chunker",
            staticmethod(lambda strategy, **kw: MagicMock(chunk=lambda documents: list(documents))),
        )

        def _edit_meanwhile(texts, metadatas):
            repo.upsert(source_id, "/p.md", "second", updated_via="human")

        store = self._store(on_add=_edit_meanwhile)
        _patch_store(monkeypatch, store)

        worker.reembed_wiki_page_worker(task_self, source_id, "/p.md", "h1", "alice")

        assert repo.get_by_path(source_id, "/p.md")["embed_status"] == "pending"

        # The edit queued its own re-embed, which runs once the lock is free.
        store = self._store()
        _patch_store(monkeypatch, store)
        worker.reembed_wiki_page_worker(task_self, source_id, "/p.md", "h2", "alice")

        page = repo.get_by_path(source_id, "/p.md")
        assert page["embed_status"] == "embedded"
        texts, metadatas = store.add_chunks.call_args.args
        assert texts == ["second"]
        assert metadatas[0]["version"] == page["version"] == 2

    def test_chunks_carry_the_page_id_version_and_hash(
        self, pg_conn, patch_worker_db, task_self, held_lock, monkeypatch,
    ):
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        source_id = _seed_source(pg_conn)
        page = WikiPagesRepository(pg_conn).upsert(source_id, "/p.md", "body", title="P")
        _patch_chunker(monkeypatch, [Document(text="c1"), Document(text="c2")])
        store = self._store()
        _patch_store(monkeypatch, store)

        worker.reembed_wiki_page_worker(task_self, source_id, "/p.md", "h", "alice")

        for metadata in store.add_chunks.call_args.args[1]:
            assert metadata["page_id"] == str(page["id"])
            assert metadata["version"] == page["version"]
            assert metadata["content_hash"] == page["content_hash"]


@pytest.mark.unit
class TestOnePathForm:
    """A wiki chunk names its page the way the source's file tree does: no leading slash."""

    def test_chunks_carry_the_tree_path_as_source_and_file_path(
        self, pg_conn, patch_worker_db, task_self, held_lock, monkeypatch,
    ):
        from docsgpt.api.user.sources.chunks import _chunk_matches_path
        from docsgpt.storage.db.repositories.wiki_pages import (
            WikiPagesRepository,
            build_wiki_directory_structure,
        )
        from docsgpt.vectorstore.base import legacy_path_key

        source_id = _seed_source(pg_conn)
        repo = WikiPagesRepository(pg_conn)
        repo.upsert(source_id, "/docs/setup.md", "body", title="Setup")
        _patch_chunker(monkeypatch, [Document(text="c1")])
        store = MagicMock(name="vector_store")
        store.chunk_ids_by_source_paths.return_value = []
        _patch_store(monkeypatch, store)

        worker.reembed_wiki_page_worker(task_self, source_id, "/docs/setup.md", "h", "alice")

        metadata = store.add_chunks.call_args.args[1][0]
        assert metadata["source"] == metadata["file_path"] == metadata["path"] == "docs/setup.md"
        # The document contract's file name is the last segment.
        assert metadata["filename"] == "setup.md"
        tree = build_wiki_directory_structure(repo.list_for_source(source_id))
        assert "setup.md" in tree["docs"]
        # The chunk list's path filter and the store's file-path lookup both find it by the tree key.
        assert _chunk_matches_path(metadata, "docs/setup.md")
        assert legacy_path_key(metadata) == "docs/setup.md"

    def test_a_re_embed_purges_chunks_stored_under_either_form(
        self, pg_conn, patch_worker_db, task_self, held_lock, monkeypatch,
    ):
        """Chunks embedded before the change carry ``/docs/setup.md``; they go too."""
        source_id = _seed_source(pg_conn)
        _patch_repo(monkeypatch, None)
        store = MagicMock(name="vector_store")
        store.chunk_ids_by_source_paths.return_value = ["1", "2"]
        store.delete_chunks.return_value = 2
        _patch_store(monkeypatch, store)

        result = worker.reembed_wiki_page_worker(task_self, source_id, "/docs/setup.md", "h", "alice")

        assert sorted(store.chunk_ids_by_source_paths.call_args.args[0]) == ["/docs/setup.md", "docs/setup.md"]
        store.delete_chunks.assert_called_once_with(["1", "2"])
        assert result == {"status": "deleted", "deleted": 2}


@pytest.mark.unit
class TestAWikiEmbeddedWithAnotherModel:
    """D8: the pages are the source of truth, so a wiki re-embeds whole after a model switch."""

    @pytest.fixture
    def wiki(self, pg_conn, patch_worker_db, held_lock, monkeypatch):
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        source_id = _seed_source(pg_conn)
        SourcesRepository(pg_conn).update(source_id, "alice", {"model": "old-model"})
        repo = WikiPagesRepository(pg_conn)
        for path in ("/a.md", "/b.md", "/c.md"):
            repo.upsert(source_id, path, f"body of {path}", updated_via="human")
        monkeypatch.setattr(
            "docsgpt.worker.ChunkerCreator.create_chunker",
            staticmethod(lambda strategy, **kw: MagicMock(chunk=lambda documents: list(documents))),
        )
        store = MagicMock(name="vector_store")
        store.chunk_ids_by_source_paths.return_value = []
        _patch_store(monkeypatch, store)
        return source_id, repo, store

    def _model(self, pg_conn, source_id):
        return SourcesRepository(pg_conn).get_any(source_id, "alice")["model"]

    def test_one_page_edit_re_embeds_every_page_then_stamps_the_model(self, pg_conn, task_self, wiki):
        from docsgpt.core.settings import settings

        source_id, repo, store = wiki

        worker.reembed_wiki_page_worker(task_self, source_id, "/a.md", "h", "alice")

        embedded = sorted(call.args[1][0]["source"] for call in store.add_chunks.call_args_list)
        assert embedded == ["a.md", "b.md", "c.md"]
        assert {page["embed_status"] for page in repo.list_for_source(source_id)} == {"embedded"}
        assert self._model(pg_conn, source_id) == settings.EMBEDDINGS_NAME

    @pytest.fixture
    def queued(self, monkeypatch):
        from docsgpt.api.user import tasks

        delay = MagicMock(name="reembed_wiki_page.delay")
        monkeypatch.setattr(tasks.reembed_wiki_page, "delay", delay)
        return delay

    @staticmethod
    def _fail_adding(store, page_source):
        def _add(texts, metadatas):
            if metadatas[0]["source"] == page_source:
                raise RuntimeError("embed boom")

        store.add_chunks.side_effect = _add

    def test_a_page_that_fails_stays_failed_is_queued_and_the_model_is_stamped(
        self, pg_conn, task_self, wiki, queued,
    ):
        """B11a: the failed page lost its old chunks, so the wiki holds only the new model's vectors."""
        from docsgpt.core.settings import settings
        from docsgpt.storage.db.repositories.wiki_pages import wiki_reembed_key

        source_id, repo, store = wiki
        self._fail_adding(store, "b.md")

        result = worker.reembed_wiki_page_worker(task_self, source_id, "/a.md", "h", "alice")

        assert result["status"] == "embedded"
        assert result["failed_pages"] == ["/b.md"]
        statuses = {page["path"]: page["embed_status"] for page in repo.list_for_source(source_id)}
        assert statuses == {"/a.md": "embedded", "/b.md": "failed", "/c.md": "embedded"}
        assert self._model(pg_conn, source_id) == settings.EMBEDDINGS_NAME
        page_b = repo.get_by_path(source_id, "/b.md")
        queued.assert_called_once_with(
            source_id, "/b.md", page_b["content_hash"], user="alice",
            idempotency_key=f"{wiki_reembed_key(page_b)}:rebuild:{settings.EMBEDDINGS_NAME}",
        )

    def test_the_queued_page_re_embeds_alone(self, pg_conn, task_self, wiki, queued):
        source_id, repo, store = wiki
        self._fail_adding(store, "b.md")
        worker.reembed_wiki_page_worker(task_self, source_id, "/a.md", "h", "alice")
        store.add_chunks.reset_mock(side_effect=True)

        worker.reembed_wiki_page_worker(task_self, source_id, "/b.md", "h", "alice")

        assert [call.args[1][0]["source"] for call in store.add_chunks.call_args_list] == ["b.md"]
        assert {page["embed_status"] for page in repo.list_for_source(source_id)} == {"embedded"}
        assert queued.call_count == 1

    def test_a_queued_page_that_fails_again_ends_failed_and_queues_nothing(self, pg_conn, task_self, wiki, queued):
        """The page's task fails, so only its own retries run: the wiki is not rebuilt and nothing more is queued."""
        source_id, repo, store = wiki
        self._fail_adding(store, "b.md")
        worker.reembed_wiki_page_worker(task_self, source_id, "/a.md", "h", "alice")
        store.add_chunks.reset_mock()

        with pytest.raises(RuntimeError, match="embed boom"):
            worker.reembed_wiki_page_worker(task_self, source_id, "/b.md", "h", "alice")

        assert store.add_chunks.call_count == 1
        assert repo.get_by_path(source_id, "/b.md")["embed_status"] == "failed"
        assert queued.call_count == 1

    def test_a_page_whose_old_chunks_stay_keeps_the_old_model_and_fails_the_task(
        self, pg_conn, task_self, wiki, queued,
    ):
        """The old model's chunks of that page are still searchable, so the wiki can't name the new model yet."""
        from docsgpt.core.settings import settings

        source_id, repo, store = wiki
        store.chunk_ids_by_source_paths.side_effect = lambda paths: ["9"] if "b.md" in paths else []
        store.delete_chunks.return_value = 0

        with pytest.raises(RuntimeError, match="1 page"):
            worker.reembed_wiki_page_worker(task_self, source_id, "/a.md", "h", "alice")

        assert repo.get_by_path(source_id, "/b.md")["embed_status"] == "failed"
        assert self._model(pg_conn, source_id) == "old-model"
        queued.assert_not_called()

        # The retry finds the old model still stamped and rebuilds every page.
        store.chunk_ids_by_source_paths.side_effect = None
        result = worker.reembed_wiki_page_worker(task_self, source_id, "/a.md", "h", "alice")

        assert result["status"] == "embedded"
        assert {page["embed_status"] for page in repo.list_for_source(source_id)} == {"embedded"}
        assert self._model(pg_conn, source_id) == settings.EMBEDDINGS_NAME

    def test_a_page_that_fails_in_the_rebuild_loses_its_catalog_row(self, pg_conn, task_self, wiki, queued):
        """Its old chunks were purged before its new ones failed: its row goes too; the others keep theirs."""
        from docsgpt.storage.db.document_identity import DocumentRecord, wiki_page_key
        from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository

        source_id, repo, store = wiki
        pages = {page["path"]: page for page in repo.list_for_source(source_id)}
        SourceDocumentsRepository(pg_conn).upsert(source_id, [
            DocumentRecord(doc_key=wiki_page_key(pages[path]["id"]), path=path.lstrip("/"))
            for path in ("/b.md", "/c.md")
        ])
        self._fail_adding(store, "b.md")

        # The page lost its old chunks, so it is queued on its own rather than failing the task.
        result = worker.reembed_wiki_page_worker(task_self, source_id, "/a.md", "h", "alice")

        assert result["failed_pages"] == ["/b.md"]
        assert queued.call_count == 1
        paths = {row["path"] for row in SourceDocumentsRepository(pg_conn).list_for_source(source_id)}
        assert paths == {"a.md", "c.md"}

    def test_a_wiki_with_no_model_recorded_is_rebuilt_as_the_legacy_model(
        self, pg_conn, task_self, wiki, monkeypatch,
    ):
        """NULL pre-dates the column, so the vectors are the legacy model's, not the configured one's."""
        from docsgpt.vectorstore.model_registry import DEFAULT_NEW_INSTALL

        source_id, repo, store = wiki
        SourcesRepository(pg_conn).update(source_id, "alice", {"model": None})
        monkeypatch.setattr(worker.settings, "EMBEDDINGS_NAME", DEFAULT_NEW_INSTALL)

        worker.reembed_wiki_page_worker(task_self, source_id, "/a.md", "h", "alice")

        embedded = sorted(call.args[1][0]["source"] for call in store.add_chunks.call_args_list)
        assert embedded == ["a.md", "b.md", "c.md"]
        assert self._model(pg_conn, source_id) == DEFAULT_NEW_INSTALL

    def test_a_wiki_with_no_model_recorded_on_the_legacy_model_re_embeds_only_the_page(
        self, pg_conn, task_self, wiki, monkeypatch,
    ):
        from docsgpt.vectorstore.model_registry import DEFAULT_LEGACY

        source_id, repo, store = wiki
        SourcesRepository(pg_conn).update(source_id, "alice", {"model": None})
        monkeypatch.setattr(worker.settings, "EMBEDDINGS_NAME", DEFAULT_LEGACY)

        worker.reembed_wiki_page_worker(task_self, source_id, "/a.md", "h", "alice")

        assert store.add_chunks.call_count == 1
        # Recorded, so the boot check needn't read NULL as the legacy model any more.
        assert self._model(pg_conn, source_id) == DEFAULT_LEGACY

    def test_a_wiki_recorded_under_an_alias_of_the_model_re_embeds_only_the_page(self, pg_conn, task_self, wiki):
        from docsgpt.core.settings import settings
        from docsgpt.vectorstore.model_registry import resolve

        source_id, repo, store = wiki
        alias = next(a for a in resolve(settings.EMBEDDINGS_NAME).aliases if a != settings.EMBEDDINGS_NAME)
        SourcesRepository(pg_conn).update(source_id, "alice", {"model": alias})

        worker.reembed_wiki_page_worker(task_self, source_id, "/a.md", "h", "alice")

        assert store.add_chunks.call_count == 1
        assert self._model(pg_conn, source_id) == alias

    def test_a_wiki_on_the_current_model_re_embeds_only_the_page(self, pg_conn, task_self, wiki):
        from docsgpt.core.settings import settings

        source_id, repo, store = wiki
        SourcesRepository(pg_conn).update(source_id, "alice", {"model": settings.EMBEDDINGS_NAME})

        worker.reembed_wiki_page_worker(task_self, source_id, "/a.md", "h", "alice")

        assert store.add_chunks.call_count == 1
        assert repo.get_by_path(source_id, "/b.md")["embed_status"] == "pending"

    def test_a_purge_does_not_re_embed_the_wiki(self, pg_conn, task_self, wiki):
        source_id, repo, store = wiki

        worker.reembed_wiki_page_worker(task_self, source_id, "/gone.md", "h", "alice")

        store.add_chunks.assert_not_called()
        assert self._model(pg_conn, source_id) == "old-model"


class _MemoryStore:
    """An in-memory wiki store; ``delete_works=False`` fails a delete the way Mongo, Qdrant, Milvus and ES do:
    logged, counted as 0."""

    def __init__(self):
        self.chunks: dict = {}
        self.delete_works = True
        self._next = 0

    def chunk_ids_by_source_paths(self, paths):
        return [cid for cid, (_, meta) in self.chunks.items() if meta.get("source") in set(paths)]

    def delete_chunks(self, ids):
        if not self.delete_works:
            return 0
        return len([cid for cid in ids if self.chunks.pop(cid, None) is not None])

    def add_chunks(self, texts, metadatas):
        for text, meta in zip(texts, metadatas):
            self._next += 1
            self.chunks[str(self._next)] = (text, meta)

    def get_chunks(self):
        return [{"text": text, "metadata": meta} for text, meta in self.chunks.values()]

    def texts(self):
        return sorted(text for text, _ in self.chunks.values())


@pytest.mark.unit
class TestAPurgeTheStoreRefuses:
    """A delete the store logs and doesn't count leaves the old chunks searchable: the task fails, to run again."""

    @pytest.fixture
    def wiki(self, pg_conn, patch_worker_db, held_lock, monkeypatch):
        from docsgpt.core.settings import settings
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        source_id = _seed_source(pg_conn)
        SourcesRepository(pg_conn).update(source_id, "alice", {"model": settings.EMBEDDINGS_NAME})
        monkeypatch.setattr(
            "docsgpt.worker.ChunkerCreator.create_chunker",
            staticmethod(lambda strategy, **kw: MagicMock(chunk=lambda documents: list(documents))),
        )
        store = _MemoryStore()
        _patch_store(monkeypatch, store)
        return source_id, WikiPagesRepository(pg_conn), store

    def test_an_edit_whose_old_chunks_stay_fails_without_adding_the_new_text(self, task_self, wiki):
        source_id, repo, store = wiki
        repo.upsert(source_id, "/p.md", "old text", updated_via="human")
        worker.reembed_wiki_page_worker(task_self, source_id, "/p.md", "h1", "alice")
        repo.upsert(source_id, "/p.md", "new text", updated_via="human")
        store.delete_works = False

        with pytest.raises(RuntimeError, match="could not be deleted"):
            worker.reembed_wiki_page_worker(task_self, source_id, "/p.md", "h2", "alice")

        assert store.texts() == ["old text"]
        assert repo.get_by_path(source_id, "/p.md")["embed_status"] == "failed"

    def test_a_deleted_page_whose_chunks_stay_fails(self, task_self, wiki):
        source_id, repo, store = wiki
        repo.upsert(source_id, "/p.md", "old text", updated_via="human")
        worker.reembed_wiki_page_worker(task_self, source_id, "/p.md", "h1", "alice")
        repo.delete_by_path(source_id, "/p.md")
        store.delete_works = False

        with pytest.raises(RuntimeError, match="could not be deleted"):
            worker.reembed_wiki_page_worker(task_self, source_id, "/p.md", "", "alice")

        assert store.texts() == ["old text"]

    def test_chunks_already_gone_are_not_a_failure(self, task_self, wiki):
        source_id, repo, store = wiki
        repo.upsert(source_id, "/p.md", "old text", updated_via="human")
        worker.reembed_wiki_page_worker(task_self, source_id, "/p.md", "h1", "alice")
        repo.delete_by_path(source_id, "/p.md")
        real_delete = store.delete_chunks

        def _short_count(ids):
            real_delete(ids)
            return 0

        store.delete_chunks = _short_count

        result = worker.reembed_wiki_page_worker(task_self, source_id, "/p.md", "", "alice")

        assert result["status"] == "deleted"
        assert store.texts() == []


@pytest.mark.unit
class TestAStaleTaskAndARecreatedPage:
    """A page deleted and made again at the same path starts at version 1 again: its id tells them apart."""

    def test_the_replacement_page_is_not_marked_with_the_old_page_s_status(
        self, pg_conn, patch_worker_db, task_self, held_lock, monkeypatch,
    ):
        from docsgpt.core.settings import settings
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        source_id = _seed_source(pg_conn)
        SourcesRepository(pg_conn).update(source_id, "alice", {"model": settings.EMBEDDINGS_NAME})
        repo = WikiPagesRepository(pg_conn)
        first = repo.upsert(source_id, "/p.md", "A text", updated_via="human")
        monkeypatch.setattr(
            "docsgpt.worker.ChunkerCreator.create_chunker",
            staticmethod(lambda strategy, **kw: MagicMock(chunk=lambda documents: list(documents))),
        )
        store = _MemoryStore()
        real_add = store.add_chunks

        def _recreate_meanwhile(texts, metadatas):
            real_add(texts, metadatas)
            repo.delete_by_path(source_id, "/p.md")
            repo.upsert(source_id, "/p.md", "B text", updated_via="human")

        store.add_chunks = _recreate_meanwhile
        _patch_store(monkeypatch, store)

        worker.reembed_wiki_page_worker(task_self, source_id, "/p.md", "h", "alice")

        page = repo.get_by_path(source_id, "/p.md")
        assert page["id"] != first["id"] and page["version"] == first["version"]
        assert page["embed_status"] == "pending"


@pytest.mark.unit
class TestWikiPagesInTheCatalog:
    """A page's chunks carry its document id and the page has a catalog row while its chunks are stored (D39)."""

    @pytest.fixture
    def wiki(self, pg_conn, tmp_path, monkeypatch, held_lock):
        from docsgpt.storage.local import LocalStorage

        storage = LocalStorage(base_dir=str(tmp_path))
        monkeypatch.setattr(worker.settings, "VECTOR_STORE", "faiss")
        monkeypatch.setattr(
            "docsgpt.vectorstore.base.BaseVectorStore._get_embeddings",
            lambda self, name, key=None: _ThreeDimEmbeddings(),
        )
        monkeypatch.setattr("docsgpt.vectorstore.faiss.StorageCreator.get_storage", lambda: storage)
        monkeypatch.setattr(
            "docsgpt.worker.ChunkerCreator.create_chunker",
            staticmethod(lambda strategy, **kw: MagicMock(chunk=lambda documents: list(documents))),
        )
        return _seed_source(pg_conn)

    def _embed(self, task_self, source_id, path):
        return worker.reembed_wiki_page_worker(task_self, source_id, path, "h", "alice")

    def _chunks(self, source_id):
        from docsgpt.vectorstore.faiss import FaissStore

        return [chunk["metadata"] for chunk in FaissStore(source_id, "key").get_chunks()]

    def _rows(self, pg_conn, source_id):
        from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository

        return SourceDocumentsRepository(pg_conn).list_for_source(source_id)

    def test_a_page_embeds_with_its_document_id_and_gets_a_row(self, pg_conn, patch_worker_db, task_self, wiki):
        from docsgpt.storage.db.document_identity import document_id, wiki_page_key
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        page = WikiPagesRepository(pg_conn).upsert(wiki, "/docs/setup.md", "body", title="Setup")
        self._embed(task_self, wiki, "/docs/setup.md")

        doc_id = str(document_id(wiki, wiki_page_key(page["id"])))
        [chunk] = self._chunks(wiki)
        assert (chunk["doc_id"], chunk["doc_key"], chunk["path"], chunk["filename"], chunk["title"]) == (
            doc_id, str(page["id"]), "docs/setup.md", "setup.md", "Setup",
        )
        assert chunk["source"] == chunk["file_path"] == "docs/setup.md"
        [row] = self._rows(pg_conn, wiki)
        assert (row["id"], row["path"], row["filename"], row["title"]) == (doc_id, "docs/setup.md", "setup.md", "Setup")
        assert (row["content_hash"], row["version"]) == (page["content_hash"], "1")
        assert row["origin_modified_at"] is not None

    def test_an_untitled_page_is_titled_by_its_file_name(self, pg_conn, patch_worker_db, task_self, wiki):
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        WikiPagesRepository(pg_conn).upsert(wiki, "/docs/setup.md", "body")
        self._embed(task_self, wiki, "/docs/setup.md")
        assert self._chunks(wiki)[0]["title"] == "setup.md"

    def test_the_row_goes_with_the_page(self, pg_conn, patch_worker_db, task_self, wiki):
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        repo = WikiPagesRepository(pg_conn)
        repo.upsert(wiki, "/a.md", "body")
        self._embed(task_self, wiki, "/a.md")
        assert len(self._rows(pg_conn, wiki)) == 1

        repo.delete_by_path(wiki, "/a.md")
        assert self._embed(task_self, wiki, "/a.md")["status"] == "deleted"
        assert self._chunks(wiki) == []
        assert self._rows(pg_conn, wiki) == []

    def test_a_renamed_page_keeps_its_document_at_its_new_path(self, pg_conn, patch_worker_db, task_self, wiki):
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        repo = WikiPagesRepository(pg_conn)
        repo.upsert(wiki, "/a.md", "body")
        self._embed(task_self, wiki, "/a.md")
        [before] = self._rows(pg_conn, wiki)

        repo.update_path(wiki, "/a.md", "/b.md")
        # The new path embeds first; the old path's purge must not take the moved row with it.
        self._embed(task_self, wiki, "/b.md")
        self._embed(task_self, wiki, "/a.md")

        [after] = self._rows(pg_conn, wiki)
        assert (after["id"], after["path"]) == (before["id"], "b.md")
        # Retrieval sees the catalog's document: the one chunk left carries the row's id at the new path.
        assert [(chunk["path"], chunk["doc_id"]) for chunk in self._chunks(wiki)] == [("b.md", str(before["id"]))]

    def test_an_edit_whose_new_chunks_fail_to_store_drops_the_old_row(
        self, pg_conn, patch_worker_db, task_self, wiki, monkeypatch,
    ):
        """The old chunks are purged before the new ones fail: no row may describe chunks that are gone."""
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        repo = WikiPagesRepository(pg_conn)
        repo.upsert(wiki, "/a.md", "old body")
        self._embed(task_self, wiki, "/a.md")
        assert len(self._rows(pg_conn, wiki)) == 1

        repo.upsert(wiki, "/a.md", "new body")
        monkeypatch.setattr(
            "docsgpt.vectorstore.faiss.FaissStore.add_chunks",
            lambda self, texts, metadatas: (_ for _ in ()).throw(RuntimeError("embed boom")),
        )
        with pytest.raises(RuntimeError, match="embed boom"):
            self._embed(task_self, wiki, "/a.md")

        assert self._chunks(wiki) == []
        assert self._rows(pg_conn, wiki) == []

    def test_a_new_page_at_a_deleted_pages_path_is_another_document(self, pg_conn, patch_worker_db, task_self, wiki):
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        repo = WikiPagesRepository(pg_conn)
        repo.upsert(wiki, "/a.md", "old")
        self._embed(task_self, wiki, "/a.md")
        [old] = self._rows(pg_conn, wiki)
        repo.delete_by_path(wiki, "/a.md")
        repo.upsert(wiki, "/a.md", "new")
        self._embed(task_self, wiki, "/a.md")

        [new] = self._rows(pg_conn, wiki)
        assert new["id"] != old["id"]
        assert {chunk["doc_id"] for chunk in self._chunks(wiki)} == {new["id"]}

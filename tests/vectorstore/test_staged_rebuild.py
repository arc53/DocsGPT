"""Staged full rebuilds: embed under a staging id, then swap it in (docsgpt/vectorstore/staged_rebuild.py)."""

from unittest.mock import MagicMock

import pytest

from docsgpt.vectorstore import staged_rebuild
from docsgpt.vectorstore.vector_creator import VectorCreator


@pytest.fixture
def stores(monkeypatch):
    """Every store built, by the source id it was built for."""
    built = {}

    def _create(store_type, *args, source_id=None, **kwargs):
        store = MagicMock(name=f"store:{source_id}")
        store.promote_staged.return_value = 3
        store.purge_index.return_value = 2
        built[source_id] = store
        return store

    monkeypatch.setattr(VectorCreator, "create_vectorstore", staticmethod(_create))
    return built


@pytest.mark.unit
class TestWhichStoresStage:
    @pytest.mark.parametrize("store, staged", [
        ("pgvector", True), ("PGVector", True), ("faiss", False), ("mongodb", False), ("qdrant", True),
        ("milvus", False), ("elasticsearch", False), ("nope", False), ("", False), (None, False),
    ])
    def test_only_stores_that_can_swap_a_staged_id_in_stage(self, store, staged):
        assert VectorCreator.supports_staged_rebuild(store) is staged

    def test_the_staging_id_is_derived_from_the_source(self):
        assert staged_rebuild.staging_id("abc") == "abc:staging"
        assert staged_rebuild.owner_of("abc:staging") == "abc"
        assert staged_rebuild.owner_of("abc") == "abc"

    def test_a_store_that_cannot_swap_gets_no_staging_id(self, monkeypatch):
        monkeypatch.setattr(staged_rebuild.settings, "VECTOR_STORE", "mongodb")
        assert staged_rebuild.staged_index_id("abc") is None
        monkeypatch.setattr(staged_rebuild.settings, "VECTOR_STORE", "pgvector")
        assert staged_rebuild.staged_index_id("abc") == "abc:staging"


@pytest.mark.unit
class TestPromote:
    def test_the_live_store_takes_the_staged_chunks_and_is_closed(self, stores):
        assert staged_rebuild.promote_staged_index("abc", "abc:staging", 3) == 3
        stores["abc"].promote_staged.assert_called_once_with("abc:staging", expected=3)
        stores["abc"].close.assert_called_once_with()

    def test_an_error_is_raised_and_the_store_still_closed(self, stores, monkeypatch):
        def _create(store_type, *args, source_id=None, **kwargs):
            store = MagicMock()
            store.promote_staged.side_effect = RuntimeError("deadlock")
            stores[source_id] = store
            return store

        monkeypatch.setattr(VectorCreator, "create_vectorstore", staticmethod(_create))
        with pytest.raises(RuntimeError, match="deadlock"):
            staged_rebuild.promote_staged_index("abc", "abc:staging", 3)
        stores["abc"].close.assert_called_once_with()


@pytest.mark.unit
class TestPromoteWithDocuments:
    """D39: a rebuild's document rows become current with its index, never before, never without it."""

    def test_a_store_in_the_catalogs_database_writes_them_in_its_swap(self, stores, monkeypatch):
        from docsgpt.storage.db.document_identity import DocumentRecord

        def _create(store_type, *args, source_id=None, **kwargs):
            store = MagicMock(name=f"store:{source_id}")
            store.shares_catalog_transaction.return_value = True
            store.promote_staged.return_value = 3
            stores[source_id] = store
            return store

        monkeypatch.setattr(VectorCreator, "create_vectorstore", staticmethod(_create))
        replaced = MagicMock()
        monkeypatch.setattr(staged_rebuild, "_replace_catalog", replaced)
        source = "6a1f2c3e-0b4d-4e5f-8a9b-0c1d2e3f4a5b"

        staged_rebuild.promote_staged_index(
            source, f"{source}:staging", 3, documents=[DocumentRecord(doc_key="a")], legacy=0,
        )

        in_swap = stores[source].promote_staged.call_args.kwargs["in_swap"]
        cursor = MagicMock()
        in_swap(cursor)
        statements = [call.args[0] for call in cursor.execute.call_args_list]
        assert "DELETE FROM source_documents" in statements[0] and "INSERT INTO source_documents" in statements[1]
        # The source's stamp mark changes in the same transaction as its catalog.
        assert "documents_stamped" in statements[-1] and "jsonb_set" in statements[-1]
        replaced.assert_not_called()

    def test_another_store_writes_them_right_after_its_swap(self, stores, monkeypatch):
        from docsgpt.storage.db.document_identity import DocumentRecord

        order = []

        def _create(store_type, *args, source_id=None, **kwargs):
            store = MagicMock(name=f"store:{source_id}")
            store.shares_catalog_transaction.return_value = False
            store.promote_staged.side_effect = lambda *a, **k: order.append("swap") or 3
            stores[source_id] = store
            return store

        monkeypatch.setattr(VectorCreator, "create_vectorstore", staticmethod(_create))
        monkeypatch.setattr(staged_rebuild, "_replace_catalog", lambda source_id, records, legacy: order.append(
            ("catalog", source_id, [record.doc_key for record in records], legacy)
        ))

        staged_rebuild.promote_staged_index(
            "abc", "abc:staging", 3, documents=[DocumentRecord(doc_key="a")], legacy=0,
        )

        stores["abc"].promote_staged.assert_called_once_with("abc:staging", expected=3)
        assert order == ["swap", ("catalog", "abc", ["a"], 0)]

    def test_a_failed_swap_leaves_the_previous_rows(self, stores, monkeypatch):
        from docsgpt.storage.db.document_identity import DocumentRecord

        def _create(store_type, *args, source_id=None, **kwargs):
            store = MagicMock()
            store.shares_catalog_transaction.return_value = False
            store.promote_staged.side_effect = RuntimeError("deadlock")
            return store

        monkeypatch.setattr(VectorCreator, "create_vectorstore", staticmethod(_create))
        replaced = MagicMock()
        monkeypatch.setattr(staged_rebuild, "_replace_catalog", replaced)

        with pytest.raises(RuntimeError, match="deadlock"):
            staged_rebuild.promote_staged_index("abc", "abc:staging", 3, documents=[DocumentRecord(doc_key="a")])
        replaced.assert_not_called()

    def test_the_catalog_is_replaced_through_the_repository(self, pg_conn, monkeypatch):
        from contextlib import contextmanager

        from docsgpt.storage.db.document_identity import DocumentRecord
        from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        @contextmanager
        def _session():
            yield pg_conn

        monkeypatch.setattr(staged_rebuild, "db_session", _session)
        source = SourcesRepository(pg_conn).create("docs", user_id="u")
        SourceDocumentsRepository(pg_conn).upsert(source["id"], [DocumentRecord(doc_key="old")])

        staged_rebuild._replace_catalog(source["id"], [DocumentRecord(doc_key="new")])

        assert [row["doc_key"] for row in SourceDocumentsRepository(pg_conn).list_for_source(source["id"])] == ["new"]

    def test_a_catalog_write_that_fails_after_the_swap_leaves_the_source_marked_for_a_repair(
        self, pg_conn, monkeypatch,
    ):
        """The old rows stay beside the new index, so document filters stop trusting them until the repair."""
        from contextlib import contextmanager

        from docsgpt.storage.db.document_identity import DocumentRecord
        from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        @contextmanager
        def _session():
            # As db_session: one transaction, rolled back when the block raises.
            with pg_conn.begin_nested():
                yield pg_conn

        monkeypatch.setattr(staged_rebuild, "db_session", _session)
        sources = SourcesRepository(pg_conn)
        source = sources.create("docs", user_id="u")
        sources.set_metadata_key(source["id"], "u", "documents_stamped", {"version": 2, "done": True, "legacy": 0})
        SourceDocumentsRepository(pg_conn).upsert(source["id"], [DocumentRecord(doc_key="old")])
        real_replace = SourceDocumentsRepository.replace_for_source
        written = []

        def _fails_after_writing(self, *args, **kwargs):
            real_replace(self, *args, **kwargs)
            # Recorded, not asserted here: _replace_catalog catches what this raises.
            written.append([row["doc_key"] for row in self.list_for_source(source["id"])])
            raise RuntimeError("deadlock")

        monkeypatch.setattr(SourceDocumentsRepository, "replace_for_source", _fails_after_writing)

        staged_rebuild._replace_catalog(source["id"], [DocumentRecord(doc_key="new")])

        assert written == [["new"]]
        mark = sources.get_any(str(source["id"]), "u")["metadata"]["documents_stamped"]
        assert (mark["done"], mark["repair"]) == (False, True)
        assert [row["doc_key"] for row in SourceDocumentsRepository(pg_conn).list_for_source(source["id"])] == ["old"]

    def test_a_catalog_write_and_a_repair_mark_that_both_fail_fail_the_promote(self, stores, monkeypatch):
        """Nothing then says the rows are stale: the sync must stop before it stores its fingerprint."""
        from docsgpt.storage.db.document_identity import DocumentRecord
        from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        def _create(store_type, *args, source_id=None, **kwargs):
            store = MagicMock(name=f"store:{source_id}")
            store.shares_catalog_transaction.return_value = False
            store.promote_staged.return_value = 3
            stores[source_id] = store
            return store

        monkeypatch.setattr(VectorCreator, "create_vectorstore", staticmethod(_create))
        monkeypatch.setattr(staged_rebuild, "db_session", MagicMock())
        monkeypatch.setattr(
            SourceDocumentsRepository, "replace_for_source", MagicMock(side_effect=RuntimeError("deadlock")),
        )
        monkeypatch.setattr(
            SourcesRepository, "request_documents_repair", MagicMock(side_effect=RuntimeError("still down")),
        )
        source = "6a1f2c3e-0b4d-4e5f-8a9b-0c1d2e3f4a5b"

        with pytest.raises(staged_rebuild.CatalogRepairUnrecorded):
            staged_rebuild.promote_staged_index(source, f"{source}:staging", 3, documents=[DocumentRecord("a")])
        stores[source].promote_staged.assert_called_once()


@pytest.mark.unit
class TestDiscard:
    def test_the_staged_chunks_are_purged(self, stores, monkeypatch):
        monkeypatch.setattr(staged_rebuild.settings, "VECTOR_STORE", "pgvector")
        staged_rebuild.discard_staged_index("abc")
        stores["abc:staging"].purge_index.assert_called_once_with()
        stores["abc:staging"].close.assert_called_once_with()

    def test_nothing_is_built_for_a_store_that_never_stages(self, stores, monkeypatch):
        monkeypatch.setattr(staged_rebuild.settings, "VECTOR_STORE", "faiss")
        staged_rebuild.discard_staged_index("abc")
        assert stores == {}

    def test_a_failure_is_logged_not_raised(self, monkeypatch, caplog):
        monkeypatch.setattr(staged_rebuild.settings, "VECTOR_STORE", "pgvector")
        monkeypatch.setattr(
            VectorCreator, "create_vectorstore", staticmethod(MagicMock(side_effect=RuntimeError("db down"))),
        )
        staged_rebuild.discard_staged_index("abc")
        assert "abc:staging" in caplog.text


@pytest.mark.unit
class TestEdges:
    def test_a_store_without_a_swap_refuses_one(self):
        from docsgpt.vectorstore.base import BaseVectorStore

        class Plain(BaseVectorStore):
            def search(self, *args, **kwargs):
                return []

            def add_texts(self, texts, metadatas=None, *args, **kwargs):
                return []

        with pytest.raises(NotImplementedError):
            Plain().promote_staged("abc:staging")

    def test_an_incomplete_staging_set_is_dropped_with_the_checkpoint(self, stores, monkeypatch):
        from docsgpt.vectorstore.base import StagedIndexIncomplete

        forgotten = []
        monkeypatch.setattr(staged_rebuild.settings, "VECTOR_STORE", "pgvector")
        monkeypatch.setattr(staged_rebuild, "_forget_checkpoint", forgotten.append)

        def _create(store_type, *args, source_id=None, **kwargs):
            store = MagicMock(name=f"store:{source_id}")
            store.promote_staged.side_effect = StagedIndexIncomplete("2 of 3")
            stores[source_id] = store
            return store

        monkeypatch.setattr(VectorCreator, "create_vectorstore", staticmethod(_create))
        with pytest.raises(StagedIndexIncomplete):
            staged_rebuild.promote_staged_index("abc", "abc:staging", 3)
        stores["abc:staging"].purge_index.assert_called_once_with()
        assert forgotten == ["abc"]

    def test_forgetting_a_checkpoint_never_raises(self, monkeypatch, caplog):
        from contextlib import contextmanager

        @contextmanager
        def _down():
            raise RuntimeError("db down")
            yield  # pragma: no cover

        monkeypatch.setattr(staged_rebuild, "db_session", _down)
        staged_rebuild._forget_checkpoint("abc")
        assert "checkpoint of source abc" in caplog.text

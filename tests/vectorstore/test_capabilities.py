"""Store tiers and capabilities (docsgpt/vectorstore/base.py, M00 S1 and S6)."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from docsgpt.vectorstore.base import CAPABILITIES, STORE_TIERS, BaseVectorStore
from docsgpt.vectorstore.elasticsearch import ElasticsearchStore
from docsgpt.vectorstore.faiss import FaissStore
from docsgpt.vectorstore.milvus import MilvusStore
from docsgpt.vectorstore.mongodb import MongoDBVectorStore
from docsgpt.vectorstore.oceanbase import OceanBaseStore
from docsgpt.vectorstore.pgvector import PGVectorStore
from docsgpt.vectorstore.qdrant import QdrantStore
from docsgpt.vectorstore.vector_creator import VectorCreator

STORES = [PGVectorStore, FaissStore, QdrantStore, MilvusStore, ElasticsearchStore, MongoDBVectorStore, OceanBaseStore]


def _overrides(cls, name):
    return getattr(cls, name) is not getattr(BaseVectorStore, name)


@pytest.mark.unit
class TestTiers:
    @pytest.mark.parametrize("cls, tier", [
        (PGVectorStore, "full"), (FaissStore, "standard"), (QdrantStore, "standard"),
        (OceanBaseStore, "basic"), (MilvusStore, "basic"), (ElasticsearchStore, "basic"), (MongoDBVectorStore, "basic"),
    ])
    def test_each_store_has_its_tier(self, cls, tier):
        assert cls.tier == tier

    def test_a_store_that_declares_nothing_is_basic_and_promises_nothing(self):
        class Bare(BaseVectorStore):
            def search(self, *args, **kwargs):
                return []

            def add_texts(self, texts, metadatas=None, *args, **kwargs):
                return []

        assert Bare.tier == "basic"
        assert Bare.capabilities() == frozenset()

    def test_the_tiers_are_ordered_from_most_promised(self):
        assert STORE_TIERS == ("full", "standard", "basic")


@pytest.mark.unit
class TestCapabilities:
    def test_pgvector_has_every_capability(self):
        assert PGVectorStore.capabilities() == CAPABILITIES

    def test_faiss(self):
        assert FaissStore.capabilities() == {
            "metadata_rewrite", "stable_chunk_ids", "staged_rebuild", "keyed_lookup", "ops_tooling", "filtered_search",
        }

    def test_qdrant_matches_faiss_and_has_a_threshold_only_on_cosine(self, monkeypatch):
        standard = {"metadata_rewrite", "stable_chunk_ids", "staged_rebuild", "keyed_lookup", "ops_tooling", "filtered_search"}
        assert QdrantStore.capabilities(SimpleNamespace(QDRANT_DISTANCE_FUNC="Cosine")) == standard | {
            "score_threshold",
        }
        assert QdrantStore.capabilities(SimpleNamespace(QDRANT_DISTANCE_FUNC="cosine")) == standard | {
            "score_threshold",
        }
        assert QdrantStore.capabilities(SimpleNamespace(QDRANT_DISTANCE_FUNC="Euclid")) == standard

    def test_qdrant_reads_the_app_settings_by_default(self, monkeypatch):
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "QDRANT_DISTANCE_FUNC", "Dot")
        assert "score_threshold" not in QdrantStore.capabilities()

    def test_the_basic_stores(self):
        assert MilvusStore.capabilities() == {"score_threshold"}
        assert ElasticsearchStore.capabilities() == frozenset()
        assert MongoDBVectorStore.capabilities() == frozenset()
        assert OceanBaseStore.capabilities() == {
            "metadata_rewrite", "stable_chunk_ids", "score_threshold", "keyword_search", "filtered_search",
        }

    @pytest.mark.parametrize("cls", STORES)
    def test_only_known_names(self, cls):
        assert cls.capabilities() <= CAPABILITIES
        assert isinstance(cls.capabilities(), frozenset)

    @pytest.mark.parametrize("cls", STORES)
    def test_a_store_claims_only_what_it_implements(self, cls):
        """A capability the store declares needs the method behind it (a store can't claim what it fails)."""
        caps = cls.capabilities()
        if "stable_chunk_ids" in caps:
            assert _overrides(cls, "update_chunk")
        if "metadata_rewrite" in caps:
            assert _overrides(cls, "update_chunks_metadata")
        if "keyword_search" in caps:
            assert _overrides(cls, "keyword_search")
        if "score_threshold" in caps:
            assert cls.score_kind == "cosine_similarity"
        assert cls.supports_staged_rebuild() == _overrides(cls, "promote_staged")

    @pytest.mark.parametrize("cls", STORES)
    def test_every_store_clears_a_parent_window_without_the_base_fallback(self, cls):
        """The fallback embeds the siblings again with the current model, into an index another may have built."""
        assert _overrides(cls, "clear_parent_text")


@pytest.mark.unit
class TestVectorCreatorLookups:
    def test_by_name(self):
        assert VectorCreator.tier("pgvector") == "full"
        assert VectorCreator.tier("FAISS") == "standard"
        assert VectorCreator.capabilities("pgvector") == CAPABILITIES
        assert VectorCreator.store_class("qdrant") is QdrantStore

    @pytest.mark.parametrize("name", ["nope", "", None])
    def test_an_unknown_store_has_no_tier_and_no_capability(self, name):
        assert VectorCreator.tier(name) is None
        assert VectorCreator.capabilities(name) == frozenset()

    def test_an_unknown_store_has_no_class(self):
        with pytest.raises(ValueError):
            VectorCreator.store_class("nope")


@pytest.mark.unit
class TestIndexFiles:
    """FAISS's file handling, behind the store (S6): the app never asks which store it is."""

    @pytest.mark.parametrize("cls", [c for c in STORES if c is not FaissStore])
    def test_a_store_that_writes_in_place_has_no_files(self, cls, tmp_path):
        assert not cls.builds_index_files()
        assert cls.index_files(str(tmp_path)) == {}
        storage = MagicMock()
        cls.store_index_files(storage, "src", {})
        cls.delete_index_files(storage, "src")
        assert storage.mock_calls == []

    def test_faiss_builds_two_files(self, tmp_path):
        assert FaissStore.builds_index_files()
        (tmp_path / "index.faiss").write_bytes(b"i")
        (tmp_path / "index.pkl").write_bytes(b"p")
        assert FaissStore.index_files(str(tmp_path)) == {
            "file_faiss": str(tmp_path / "index.faiss"), "file_pkl": str(tmp_path / "index.pkl"),
        }

    def test_faiss_refuses_a_missing_file(self, tmp_path):
        (tmp_path / "index.faiss").write_bytes(b"i")
        with pytest.raises(FileNotFoundError):
            FaissStore.index_files(str(tmp_path))

    def test_faiss_stores_and_deletes_under_the_source(self, monkeypatch):
        from docsgpt.vectorstore import faiss

        stored, deleted = [], []
        monkeypatch.setattr(faiss, "store_uploaded_index", lambda *args: stored.append(args))
        monkeypatch.setattr(faiss, "delete_stored_index", lambda *args: deleted.append(args))
        storage = object()
        FaissStore.store_index_files(storage, "src", {"file_faiss": b"i", "file_pkl": b"p"})
        FaissStore.delete_index_files(storage, "src")
        assert stored == [(storage, "indexes/src", b"i", b"p")]
        assert deleted == [(storage, "indexes/src")]


@pytest.mark.unit
class TestOtherStoreHooks:
    def test_pgvector_and_qdrant_count_chunks_by_source(self, monkeypatch):
        from docsgpt.vectorstore import pgvector

        monkeypatch.setattr(pgvector, "chunk_counts_by_source", lambda: {"a": 2})
        assert PGVectorStore.chunk_counts_by_source() == {"a": 2}
        assert QdrantStore.chunk_counts_by_source is not BaseVectorStore.chunk_counts_by_source
        for cls in (FaissStore, MilvusStore, ElasticsearchStore, MongoDBVectorStore):
            assert cls.chunk_counts_by_source() is None

    def test_only_qdrant_reports_an_index_dimension_for_the_boot_check(self):
        assert QdrantStore.index_dimension is not BaseVectorStore.index_dimension
        for cls in (PGVectorStore, FaissStore, MilvusStore, ElasticsearchStore, MongoDBVectorStore):
            assert cls.index_dimension() is None

    def test_only_pgvector_has_a_boot_schema(self):
        assert [cls for cls in STORES if cls.creates_schema_at_boot] == [PGVectorStore]

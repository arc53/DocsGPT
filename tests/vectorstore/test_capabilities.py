"""Store tiers and capabilities (docsgpt/vectorstore/base.py, M00 S1 and S6)."""

from types import SimpleNamespace

import pytest

from docsgpt.vectorstore.base import CAPABILITIES, STORE_TIERS, BaseVectorStore
from docsgpt.vectorstore.elasticsearch import ElasticsearchStore
from docsgpt.vectorstore.faiss import FaissStore
from docsgpt.vectorstore.milvus import MilvusStore
from docsgpt.vectorstore.mongodb import MongoDBVectorStore
from docsgpt.vectorstore.pgvector import PGVectorStore
from docsgpt.vectorstore.qdrant import QdrantStore
from docsgpt.vectorstore.vector_creator import VectorCreator

STORES = [PGVectorStore, FaissStore, QdrantStore, MilvusStore, ElasticsearchStore, MongoDBVectorStore]


def _overrides(cls, name):
    return getattr(cls, name) is not getattr(BaseVectorStore, name)


@pytest.mark.unit
class TestTiers:
    @pytest.mark.parametrize("cls, tier", [
        (PGVectorStore, "full"), (FaissStore, "standard"), (QdrantStore, "standard"),
        (MilvusStore, "basic"), (ElasticsearchStore, "basic"), (MongoDBVectorStore, "basic"),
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
            "metadata_rewrite", "stable_chunk_ids", "staged_rebuild", "keyed_lookup", "ops_tooling",
        }

    def test_qdrant_has_a_threshold_only_on_cosine(self, monkeypatch):
        assert QdrantStore.capabilities(SimpleNamespace(QDRANT_DISTANCE_FUNC="Cosine")) == {
            "stable_chunk_ids", "score_threshold",
        }
        assert QdrantStore.capabilities(SimpleNamespace(QDRANT_DISTANCE_FUNC="cosine")) == {
            "stable_chunk_ids", "score_threshold",
        }
        assert QdrantStore.capabilities(SimpleNamespace(QDRANT_DISTANCE_FUNC="Euclid")) == {"stable_chunk_ids"}

    def test_qdrant_reads_the_app_settings_by_default(self, monkeypatch):
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "QDRANT_DISTANCE_FUNC", "Dot")
        assert "score_threshold" not in QdrantStore.capabilities()

    def test_the_basic_stores(self):
        assert MilvusStore.capabilities() == {"score_threshold"}
        assert ElasticsearchStore.capabilities() == frozenset()
        assert MongoDBVectorStore.capabilities() == {"stable_chunk_ids"}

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

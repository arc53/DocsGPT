"""Tests for the hybrid retriever (vector + keyword RRF fusion)."""

from unittest.mock import MagicMock, Mock, patch

import pytest

from docsgpt.retriever.hybrid_rag import fuse_with_scores, HybridRetriever
from docsgpt.retriever.retriever_creator import RetrieverCreator


@pytest.fixture
def _patch_llm_creator(mock_llm, monkeypatch):
    monkeypatch.setattr(
        "docsgpt.retriever.classic_rag.LLMCreator.create_llm",
        Mock(return_value=mock_llm),
    )
    return mock_llm


def _make_doc(page_content, source="s", title="t"):
    doc = Mock()
    doc.page_content = page_content
    doc.metadata = {"title": title, "source": source}
    return doc


def _make_hybrid(source=None, **overrides):
    defaults = dict(
        source=source or {"question": "q", "active_docs": ["vs1"]},
        chat_history=None,
        prompt="",
        chunks=2,
        doc_token_limit=50000,
        model_id="test-model",
        llm_name="openai",
        api_key="fake",
        decoded_token={"sub": "user1"},
    )
    defaults.update(overrides)
    return HybridRetriever(**defaults)


# ── RRF fusion ──────────────────────────────────────────────────────────────


@pytest.mark.unit
class TestReciprocalRankFusion:
    def test_doc_in_both_lists_outranks_singletons(self):
        shared = _make_doc("shared", source="x")
        only_vec = _make_doc("vec_only", source="v")
        only_kw = _make_doc("kw_only", source="k")
        # "shared" is rank-1 in vector and rank-0 in keyword → highest summed score.
        vector_hits = [only_vec, shared]
        keyword_hits = [shared, only_kw]

        fused = [doc for doc, _ in fuse_with_scores(vector_hits, keyword_hits)]

        assert fused[0].page_content == "shared"
        assert {d.page_content for d in fused} == {"shared", "vec_only", "kw_only"}

    def test_empty_keyword_is_vector_only_order(self):
        vector_hits = [_make_doc("a", source="a"), _make_doc("b", source="b")]
        fused = [doc for doc, _ in fuse_with_scores(vector_hits, [])]
        assert [d.page_content for d in fused] == ["a", "b"]

    def test_dedupes_same_doc(self):
        d_vec = _make_doc("same", source="same")
        d_kw = _make_doc("same", source="same")
        fused = [doc for doc, _ in fuse_with_scores([d_vec], [d_kw])]
        assert len(fused) == 1

    def test_the_same_text_of_two_documents_without_a_source_stays_two_hits(self):
        # A chunk added through the API may have no ``source``; its document id still tells two documents apart.
        d_vec = _make_doc("same", source=None)
        d_vec.metadata = {"doc_id": "11111111-1111-1111-1111-111111111111"}
        d_kw = _make_doc("same", source=None)
        d_kw.metadata = {"doc_id": "22222222-2222-2222-2222-222222222222"}
        fused = [doc for doc, _ in fuse_with_scores([d_vec], [d_kw])]
        assert fused == [d_vec, d_kw]

    def test_higher_keyword_rank_can_promote(self):
        # Vector top is "v0"; keyword strongly favours "kw" (rank 0 vs v0's rank 1).
        v0 = _make_doc("v0", source="v0")
        kw = _make_doc("kw", source="kw")
        fused = [doc for doc, _ in fuse_with_scores([v0, kw], [kw])]
        assert fused[0].page_content == "kw"


# ── HybridRetriever._get_data ────────────────────────────────────────────────


@pytest.mark.unit
class TestHybridGetData:
    @patch("docsgpt.retriever.classic_rag.VectorCreator")
    @patch("docsgpt.retriever.classic_rag.num_tokens_from_string", return_value=10)
    def test_fuses_vector_and_keyword(self, _tok, mock_vc, _patch_llm_creator):
        docsearch = MagicMock()
        docsearch.search.return_value = [_make_doc("vec", source="vec")]
        docsearch.keyword_search.return_value = [_make_doc("kw", source="kw")]
        mock_vc.create_vectorstore.return_value = docsearch

        rag = _make_hybrid()
        docs = rag._get_data()

        docsearch.search.assert_called_once()
        docsearch.keyword_search.assert_called_once()
        assert {d["text"] for d in docs} == {"vec", "kw"}

    @patch("docsgpt.retriever.classic_rag.VectorCreator")
    @patch("docsgpt.retriever.classic_rag.num_tokens_from_string", return_value=10)
    def test_keyword_empty_equals_vector_only(self, _tok, mock_vc, _patch_llm_creator):
        vec_docs = [_make_doc("a", source="a"), _make_doc("b", source="b")]

        # Hybrid with empty keyword results.
        ds_hybrid = MagicMock()
        ds_hybrid.search.return_value = list(vec_docs)
        ds_hybrid.keyword_search.return_value = []
        mock_vc.create_vectorstore.return_value = ds_hybrid
        hybrid_out = _make_hybrid().search("query")

        # Vector-only baseline: same vector hits, no keyword call.
        from docsgpt.retriever.classic_rag import ClassicRAG

        with patch(
            "docsgpt.retriever.classic_rag.VectorCreator"
        ) as mock_vc_classic, patch(
            "docsgpt.retriever.classic_rag.num_tokens_from_string", return_value=10
        ):
            ds_classic = MagicMock()
            ds_classic.search.return_value = list(vec_docs)
            mock_vc_classic.create_vectorstore.return_value = ds_classic
            classic_out = ClassicRAG(
                source={"question": "q", "active_docs": ["vs1"]},
                chat_history=None,
                chunks=2,
                doc_token_limit=50000,
                model_id="test-model",
                llm_name="openai",
                api_key="fake",
                decoded_token={"sub": "user1"},
            ).search("query")

        assert hybrid_out == classic_out

    @patch("docsgpt.retriever.classic_rag.VectorCreator")
    @patch("docsgpt.retriever.classic_rag.num_tokens_from_string", return_value=10)
    def test_score_threshold_not_applied_to_fused(self, _tok, mock_vc, _patch_llm_creator):
        from docsgpt.storage.db.source_config import RetrievalConfig

        docsearch = MagicMock()
        docsearch.search.return_value = [_make_doc("a", source="a")]
        docsearch.keyword_search.return_value = []
        mock_vc.create_vectorstore.return_value = docsearch

        rag = _make_hybrid()
        rag.per_source_retrieval = {"vs1": RetrievalConfig(score_threshold=0.9)}
        rag._get_data()

        # RRF scores are not cosine — score_threshold must not reach the store.
        assert "score_threshold" not in docsearch.search.call_args.kwargs
        assert "score_threshold" not in docsearch.keyword_search.call_args.kwargs

    @patch("docsgpt.retriever.classic_rag.VectorCreator")
    @patch("docsgpt.retriever.classic_rag.num_tokens_from_string", return_value=10)
    def test_chunks_zero_returns_empty(self, _tok, mock_vc, _patch_llm_creator):
        rag = _make_hybrid(chunks=0)
        assert rag._get_data() == []
        mock_vc.create_vectorstore.assert_not_called()

    @patch("docsgpt.retriever.classic_rag.VectorCreator")
    @patch("docsgpt.retriever.classic_rag.num_tokens_from_string", return_value=10)
    def test_store_error_continues(self, _tok, mock_vc, _patch_llm_creator):
        mock_vc.create_vectorstore.side_effect = RuntimeError("boom")
        rag = _make_hybrid()
        assert rag._get_data() == []


# ── Registry resolution ──────────────────────────────────────────────────────


@pytest.mark.unit
class TestHybridRegistration:
    def test_hybrid_resolves_via_creator(self):
        assert RetrieverCreator.retrievers["hybrid"] is HybridRetriever

    def test_create_retriever_builds_hybrid(self, _patch_llm_creator):
        retriever = RetrieverCreator.create_retriever(
            "hybrid",
            source={"question": "q", "active_docs": ["vs1"]},
            chunks=2,
            doc_token_limit=50000,
            model_id="m",
            llm_name="openai",
            api_key="fake",
            decoded_token={"sub": "u"},
        )
        assert isinstance(retriever, HybridRetriever)


# ── Document filter on the keyword half (D28) ───────────────────────────────


class _RankedStore:
    """A store whose keyword ranking puts many out-of-scope hits before the in-scope one."""

    WANTED = "11111111-1111-5111-8111-111111111111"
    OTHER = "22222222-2222-5222-8222-222222222222"

    def __init__(self):
        self.keyword = [_Hit(f"other {i}", self.OTHER) for i in range(150)] + [_Hit("in scope", self.WANTED)]

    def search(self, question, k=4, doc_ids=None, **kwargs):
        return []  # the vector half misses the exact term

    def keyword_search(self, question, k=10, doc_ids=None):
        hits = [hit for hit in self.keyword if doc_ids is None or hit.metadata["doc_id"] in doc_ids]
        return hits[:k]  # LIMIT after the filter, as a store-side filter would


class _Hit:
    def __init__(self, text, doc_id):
        self.page_content = text
        self.metadata = {"source": text, "doc_id": doc_id}


@pytest.mark.unit
class TestHybridKeywordFilter:
    def test_an_in_store_filter_narrows_the_keyword_half_before_its_limit(self, _patch_llm_creator):
        from docsgpt.retriever.filters import FilterScope

        wanted = frozenset({_RankedStore.WANTED})
        scope = FilterScope(wanted, True, lambda metadata: metadata.get("doc_id") in wanted)

        rag = _make_hybrid()
        hits = rag._fetch_candidates(_RankedStore(), "term", 2, None, scope=scope)

        assert [hit.page_content for hit in hits] == ["in scope"]

    def test_a_filter_the_store_cannot_apply_widens_and_filters_the_keyword_half(self, _patch_llm_creator):
        from docsgpt.retriever.filters import FilterScope

        store = MagicMock()
        store.search.return_value = []
        store.keyword_search.return_value = [_Hit("in scope", _RankedStore.WANTED), _Hit("other", _RankedStore.OTHER)]
        wanted = frozenset({_RankedStore.WANTED})
        scope = FilterScope(wanted, False, lambda metadata: metadata.get("doc_id") in wanted)

        hits = _make_hybrid()._fetch_candidates(store, "term", 2, None, scope=scope)

        assert [hit.page_content for hit in hits] == ["in scope"]
        assert store.keyword_search.call_args.kwargs == {"k": 100}

    def test_a_rerank_pool_under_a_filter_the_store_cannot_apply_leads_with_the_usual_fusion(self, _patch_llm_creator):
        """The pool's head is what the plain fetch returns: the usual lists are filtered from their own wider fetch."""
        from docsgpt.retriever.filters import FilterScope

        wanted = frozenset({_RankedStore.WANTED})
        vector = [_Hit(f"other {i}", _RankedStore.OTHER) for i in range(98)] + [
            _Hit(text, _RankedStore.WANTED) for text in ("C", "B", "A")
        ]
        keyword = [_Hit(text, _RankedStore.WANTED) for text in ("A", "D", "B")]
        store = MagicMock()
        store.search.side_effect = lambda question, k, **kwargs: vector[:k]
        store.keyword_search.side_effect = lambda question, k, **kwargs: keyword[:k]
        scope = FilterScope(wanted, False, lambda metadata: metadata.get("doc_id") in wanted)
        rag = _make_hybrid()

        plain = rag._fetch_candidates(store, "q", 1, None, scope=scope)
        pooled = rag._fetch_candidates(store, "q", 1, None, candidate_k=40, scope=scope)

        assert [hit.page_content for hit in pooled][:len(plain)] == [hit.page_content for hit in plain]

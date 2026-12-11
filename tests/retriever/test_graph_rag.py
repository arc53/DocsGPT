"""Tests for the GraphRAG local PPR retriever.

The GraphStore and embeddings are mocked (no DB, no model load); ``networkx``
runs for real on small crafted graphs. The composed ClassicRAG is mocked when
exercising the fallback path.
"""

from unittest.mock import MagicMock, Mock, patch

import pytest

from docsgpt.retriever.graph_rag import GraphRAGRetriever
from docsgpt.retriever.retriever_creator import RetrieverCreator


@pytest.fixture
def _patch_llm_creator(mock_llm, monkeypatch):
    monkeypatch.setattr(
        "docsgpt.retriever.classic_rag.LLMCreator.create_llm",
        Mock(return_value=mock_llm),
    )
    return mock_llm


def _make_retriever(source=None, **overrides):
    defaults = dict(
        source=source or {"question": "q", "active_docs": ["src1"]},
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
    return GraphRAGRetriever(**defaults)


@pytest.fixture
def _patch_embed(monkeypatch):
    monkeypatch.setattr(
        GraphRAGRetriever, "_embed_query", lambda self, q: [0.1, 0.2, 0.3]
    )


@pytest.fixture(autouse=True)
def _entity_only_ranking(monkeypatch):
    """Pin the ranking path these tests were written for.

    Everything here exercises entity-only PPR ranking without vector blending,
    driven through ``MagicMock`` stores. The shipped default now walks the
    passages and blends with vector search — covered end to end in
    ``tests/graphrag/test_retriever_default_path.py`` with a store that returns
    real values. Pinning keeps each test here asserting what it was written to
    assert, rather than whatever a mock happens to return on a path it never set
    up.
    """
    from docsgpt.storage.db.source_config import GraphRetrievalConfig

    monkeypatch.setattr(
        GraphRAGRetriever,
        "_graph_options",
        lambda self, source_id: GraphRetrievalConfig(
            passage_nodes=False, blend_vector=False
        ),
    )


# ── Fallback to ClassicRAG ────────────────────────────────────────────────────


@pytest.mark.unit
class TestGraphRAGFallback:
    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=True)
    def test_no_graph_delegates_to_classic(
        self, _avail, mock_store_cls, _patch_llm_creator
    ):
        store = MagicMock()
        store.count_nodes_many.return_value = {"src1": 0}
        mock_store_cls.return_value = store

        rag = _make_retriever()
        classic_docs = [{"title": "c", "text": "classic", "source": "src1", "filename": "c"}]
        rag._classic._get_data = Mock(return_value=list(classic_docs))

        docs = rag._get_data()

        assert docs == classic_docs
        store.search_nodes_by_embedding.assert_not_called()
        store.get_subgraph.assert_not_called()
        # Released early (before the classic fallback checks out of the same
        # pool) and again in _get_data's finally; close() is idempotent.
        assert store.close.called

    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=False)
    def test_graphrag_unavailable_delegates_to_classic(
        self, _avail, mock_store_cls, _patch_llm_creator
    ):
        rag = _make_retriever()
        classic_docs = [{"title": "c", "text": "classic", "source": "src1", "filename": "c"}]
        rag._classic._get_data = Mock(return_value=list(classic_docs))

        docs = rag._get_data()

        assert docs == classic_docs
        mock_store_cls.assert_not_called()


# ── Happy path: seed -> subgraph -> PPR -> rank ───────────────────────────────


def _as_chunk_data(chunk_texts, metadata_by_chunk=None):
    """Wrap plain ``{chunk_id: text}`` into the richer get_chunk_texts shape."""
    metadata_by_chunk = metadata_by_chunk or {}
    return {
        chunk_id: {"text": text, "metadata": metadata_by_chunk.get(chunk_id, {})}
        for chunk_id, text in chunk_texts.items()
    }


def _store_with_graph(
    nodes, edges, node_chunks, chunk_texts, seed_rows, metadata_by_chunk=None
):
    store = MagicMock()
    store.count_nodes.return_value = len(nodes)
    store.count_nodes_many.side_effect = lambda ids: {
        source_id: len(nodes) for source_id in ids
    }
    store.search_nodes_by_embedding.return_value = seed_rows
    store.get_subgraph.return_value = {"nodes": nodes, "edges": edges}
    store.get_chunk_ids_for_nodes.return_value = node_chunks
    store.get_chunk_texts.return_value = _as_chunk_data(chunk_texts, metadata_by_chunk)
    return store


@pytest.mark.unit
class TestGraphRAGPoolDiscipline:
    """The graph store must not hold a pooled connection across its fallback.

    ``_classic_for_sources`` runs its own per-source fan-out, each leg of which
    checks out of the *same* per-DSN pool. Holding the graph store's connection
    while recursing into it lets concurrent GraphRAG retrievals occupy every
    slot and then block on their own inner fan-outs until PoolTimeout.
    """

    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=True)
    def test_connection_is_released_before_the_classic_fallback(
        self, _avail, mock_store_cls, _patch_llm_creator
    ):
        store = MagicMock()
        store.count_nodes_many.return_value = {"src1": 0}
        mock_store_cls.return_value = store

        order = []
        store.close.side_effect = lambda: order.append("close")

        rag = _make_retriever()
        with patch.object(
            rag, "_classic_for_sources",
            side_effect=lambda ids: order.append("classic") or [],
        ):
            rag._get_data()

        assert order[:2] == ["close", "classic"]

    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=True)
    def test_a_graph_only_retrieval_keeps_its_connection(
        self, _avail, mock_store_cls, _patch_llm_creator, _patch_embed
    ):
        # Nothing falls back, so there is no nested checkout to guard against;
        # the store keeps its connection until _get_data's finally.
        store = MagicMock()
        store.count_nodes_many.return_value = {"src1": 3}
        mock_store_cls.return_value = store

        rag = _make_retriever()
        # A real result: an empty one now falls back like a failure does.
        graph_docs = [{"title": "g", "text": "graph text", "source": "src1", "filename": "g"}]
        with patch.object(rag, "_graph_docs_for_source", return_value=graph_docs):
            with patch.object(rag, "_classic_for_sources") as classic:
                rag._get_data()

        classic.assert_not_called()
        # Exactly one close: _get_data's finally, not an early release.
        assert store.close.call_count == 1


@pytest.mark.unit
def test_combined_graph_sources_share_the_expanded_document_budget(_patch_llm_creator, _patch_embed):
    rag = _make_retriever(
        source={"question": "q", "active_docs": ["a", "b"]},
        doc_token_limit=8192,
        chunks=2,
    )
    store = MagicMock()
    store.count_nodes_many.return_value = {"a": 1, "b": 1}
    rag._connector_labels.prefetch = Mock()

    with patch.object(
        rag,
        "_graph_docs_for_source",
        side_effect=[
            [{"text": "parent-a", "filename": "a", "source_id": "a"}],
            [{"text": "parent-b", "filename": "b", "source_id": "b"}],
        ],
    ), patch(
        "docsgpt.retriever.graph_rag.num_tokens_from_string",
        side_effect=lambda text: 4000 if "parent-" in text else 0,
    ):
        docs = rag._retrieve_with_store(store, ["a", "b"])

    assert len(docs) == 1
    assert sum(4000 for _ in docs) <= 8192


@pytest.mark.unit
class TestGraphRAGHappyPath:
    @patch("docsgpt.retriever.graph_rag.num_tokens_from_string")
    def test_oversized_parent_does_not_hide_a_later_parent_that_fits(
        self, token_count, _patch_llm_creator, _patch_embed
    ):
        store = MagicMock()
        store.get_subgraph.return_value = {"nodes": [], "edges": []}
        store.get_chunk_texts.return_value = _as_chunk_data(
            {"large": "large child", "small": "small child"},
            {
                "large": {"parent_text": "large parent contains large child", "filename": "large.txt"},
                "small": {"parent_text": "small parent contains small child", "filename": "small.txt"},
            },
        )
        rag = _make_retriever(chunks=2, doc_token_limit=200)
        token_count.side_effect = lambda text: 200 if "large parent" in text else 10

        with patch.object(rag, "_seed_rows", return_value=[{"id": "n1", "distance": 0.0}]), patch.object(
            rag, "_ppr_scores", return_value={"n1": 1.0}
        ), patch.object(rag, "_rank_chunks", return_value=["large", "small"]):
            docs = rag._graph_docs_for_source(store, "src1", [0.1, 0.2, 0.3])

        assert [doc["text"] for doc in docs] == ["small parent contains small child"]

    @patch("docsgpt.retriever.graph_rag.num_tokens_from_string", return_value=10)
    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=True)
    def test_ppr_ranks_near_seed_higher(
        self, _avail, mock_store_cls, _tok, _patch_llm_creator, _patch_embed
    ):
        # Chain: seed(n1) - n2 - n3. Personalization on n1 biases the walk toward
        # the seed neighborhood, so the far node n3 lands the least PPR mass and
        # must rank below the seed and its direct neighbor.
        nodes = [
            {"id": "n1", "doc_freq": 1},
            {"id": "n2", "doc_freq": 1},
            {"id": "n3", "doc_freq": 1},
        ]
        edges = [
            {"src_node_id": "n1", "dst_node_id": "n2", "weight": 1.0},
            {"src_node_id": "n2", "dst_node_id": "n3", "weight": 1.0},
        ]
        node_chunks = {"n1": ["c1"], "n2": ["c2"], "n3": ["c3"]}
        chunk_texts = {"c1": "near", "c2": "mid", "c3": "far"}
        seed_rows = [{"id": "n1", "distance": 0.0}]
        store = _store_with_graph(nodes, edges, node_chunks, chunk_texts, seed_rows)
        mock_store_cls.return_value = store

        rag = _make_retriever(chunks=3)
        docs = rag._get_data()

        texts = [d["text"] for d in docs]
        assert texts[-1] == "far"
        assert texts.index("near") < texts.index("far")
        assert docs[0].keys() == {"title", "text", "source", "filename", "source_id", "chunk_key"}

    @patch("docsgpt.retriever.graph_rag.num_tokens_from_string", return_value=10)
    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=True)
    def test_seed_distance_over_one_is_clamped(
        self, _avail, mock_store_cls, _tok, _patch_llm_creator, _patch_embed
    ):
        # One seed at cosine distance > 1 (negative similarity) => raw weight
        # 1 - 1.5 < 0. Paired with a positive seed the personalization sums to
        # ~0, which makes networkx pagerank raise ZeroDivisionError. Clamping
        # each weight to >= 0 keeps the personalization a valid distribution.
        nodes = [{"id": "n1", "doc_freq": 1}, {"id": "n2", "doc_freq": 1}]
        edges = [{"src_node_id": "n1", "dst_node_id": "n2", "weight": 1.0}]
        node_chunks = {"n1": ["c1"], "n2": ["c2"]}
        chunk_texts = {"c1": "a", "c2": "b"}
        seed_rows = [
            {"id": "n1", "distance": 0.5},
            {"id": "n2", "distance": 1.5},
        ]
        store = _store_with_graph(nodes, edges, node_chunks, chunk_texts, seed_rows)
        mock_store_cls.return_value = store

        rag = _make_retriever(chunks=2)
        # Call the PPR path directly: _get_data would swallow a raise and fall
        # back to ClassicRAG, hiding the regression.
        docs = rag._graph_docs_for_source(store, "src1", [0.1, 0.2, 0.3])

        assert len(docs) >= 1

    @patch("docsgpt.retriever.graph_rag.num_tokens_from_string", return_value=10)
    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=True)
    def test_topk_respected(
        self, _avail, mock_store_cls, _tok, _patch_llm_creator, _patch_embed
    ):
        nodes = [{"id": f"n{i}", "doc_freq": 1} for i in range(1, 5)]
        edges = [
            {"src_node_id": "n1", "dst_node_id": "n2", "weight": 1.0},
            {"src_node_id": "n1", "dst_node_id": "n3", "weight": 1.0},
            {"src_node_id": "n1", "dst_node_id": "n4", "weight": 1.0},
        ]
        node_chunks = {f"n{i}": [f"c{i}"] for i in range(1, 5)}
        chunk_texts = {f"c{i}": f"t{i}" for i in range(1, 5)}
        seed_rows = [{"id": "n1", "distance": 0.0}]
        store = _store_with_graph(nodes, edges, node_chunks, chunk_texts, seed_rows)
        mock_store_cls.return_value = store

        rag = _make_retriever(chunks=2)
        docs = rag._get_data()

        assert len(docs) == 2

    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=True)
    def test_token_budget_honored(
        self, _avail, mock_store_cls, _patch_llm_creator, _patch_embed
    ):
        nodes = [{"id": f"n{i}", "doc_freq": 1} for i in range(1, 4)]
        edges = [
            {"src_node_id": "n1", "dst_node_id": "n2", "weight": 1.0},
            {"src_node_id": "n2", "dst_node_id": "n3", "weight": 1.0},
        ]
        node_chunks = {f"n{i}": [f"c{i}"] for i in range(1, 4)}
        chunk_texts = {f"c{i}": f"t{i}" for i in range(1, 4)}
        seed_rows = [{"id": "n1", "distance": 0.0}]
        store = _store_with_graph(nodes, edges, node_chunks, chunk_texts, seed_rows)
        mock_store_cls.return_value = store

        # Tiny budget: 0.9 * 100 = 90; each chunk costs 50 tokens → only one fits.
        rag = _make_retriever(chunks=3, doc_token_limit=100)
        with patch(
            "docsgpt.retriever.graph_rag.num_tokens_from_string", return_value=50
        ):
            docs = rag._get_data()

        assert len(docs) == 1

    @patch("docsgpt.retriever.graph_rag.num_tokens_from_string", return_value=10)
    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=True)
    def test_labels_derived_from_metadata_not_source_id(
        self, _avail, mock_store_cls, _tok, _patch_llm_creator, _patch_embed
    ):
        nodes = [{"id": "n1", "doc_freq": 1}]
        edges = []
        node_chunks = {"n1": ["c1"]}
        chunk_texts = {"c1": "near"}
        metadata = {"c1": {"title": "My Title", "source": "/docs/report.pdf"}}
        seed_rows = [{"id": "n1", "distance": 0.0}]
        store = _store_with_graph(
            nodes, edges, node_chunks, chunk_texts, seed_rows, metadata
        )
        mock_store_cls.return_value = store

        rag = _make_retriever(chunks=1)
        docs = rag._get_data()

        assert len(docs) == 1
        doc = docs[0]
        assert doc["title"] == "My Title"
        assert doc["filename"] == "report.pdf"
        assert doc["source"] == "/docs/report.pdf"
        assert "src1" not in (doc["title"], doc["filename"])

    @patch("docsgpt.retriever.graph_rag.num_tokens_from_string", return_value=10)
    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=True)
    def test_overfetch_fills_when_some_text_missing(
        self, _avail, mock_store_cls, _tok, _patch_llm_creator, _patch_embed
    ):
        # n2 ranks above n3 but its chunk text is missing; over-fetching past
        # ``chunks`` lets c3 fill the gap so the result still reaches ``chunks``.
        nodes = [{"id": f"n{i}", "doc_freq": 1} for i in range(1, 4)]
        edges = [
            {"src_node_id": "n1", "dst_node_id": "n2", "weight": 2.0},
            {"src_node_id": "n2", "dst_node_id": "n3", "weight": 1.0},
        ]
        node_chunks = {"n1": ["c1"], "n2": ["c2"], "n3": ["c3"]}
        chunk_texts = {"c1": "first", "c3": "third"}  # c2 missing
        seed_rows = [{"id": "n1", "distance": 0.0}]
        store = _store_with_graph(nodes, edges, node_chunks, chunk_texts, seed_rows)
        mock_store_cls.return_value = store

        rag = _make_retriever(chunks=2)
        docs = rag._get_data()

        texts = [d["text"] for d in docs]
        assert len(docs) == 2
        assert texts == ["first", "third"]

    @patch("docsgpt.retriever.graph_rag.num_tokens_from_string", return_value=10)
    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=True)
    def test_a_graph_that_answers_nothing_falls_back_to_classic(
        self, _avail, mock_store_cls, _tok, _patch_llm_creator, _patch_embed
    ):
        """Empty is not an answer. Every graph read swallows its own errors and
        returns nothing, so "no rows" covers a broken query as much as a walk
        that found nothing — and the source would contribute nothing at all,
        with no fallback, because only a raise routes one to ClassicRAG."""
        store = _store_with_graph([], [], {}, {}, [])
        store.count_nodes_many.side_effect = lambda ids: {s: 5 for s in ids}
        mock_store_cls.return_value = store

        rag = _make_retriever()
        seen = _recording_classic(rag, [_CLASSIC_DOC])

        docs = rag._get_data()

        assert seen == [["src1"]]
        assert [doc["text"] for doc in docs] == ["classic"]


# ── IDF down-weighting ────────────────────────────────────────────────────────


@pytest.mark.unit
@pytest.mark.usefixtures("_patch_llm_creator")
class TestDocumentFilterBeforeTheCandidateCut:
    """Six chunks asked for; only graph ranks 1 and 13-17 are in the filtered document."""

    IN, OUT = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
    MATCHING = {1, 13, 14, 15, 16, 17}

    def _store(self):
        nodes = [{"id": f"n{i}", "doc_freq": 1} for i in range(1, 21)]
        store = MagicMock()
        store.get_subgraph.return_value = {"nodes": nodes, "edges": []}
        store.get_chunk_ids_for_nodes.return_value = {f"n{i}": [f"c{i}"] for i in range(1, 21)}
        store.search_nodes_by_embedding.return_value = [{"id": "n1", "distance": 0.0}]
        store.chunk_similarities.side_effect = lambda source_id, ids, emb: {c: 0.5 for c in ids}
        metadata = {
            f"c{i}": {"doc_id": self.IN if i in self.MATCHING else self.OUT} for i in range(1, 21)
        }
        store.get_chunk_texts.side_effect = lambda source_id, ids: {
            c: {"text": f"text {c}", "metadata": metadata[c]} for c in ids
        }
        return store

    def _retriever(self, monkeypatch, passage_nodes):
        from docsgpt.retriever.filters import DocumentFilter
        from docsgpt.storage.db.source_config import GraphRetrievalConfig

        monkeypatch.setattr(
            GraphRAGRetriever, "_graph_options",
            lambda self, source_id: GraphRetrievalConfig(passage_nodes=passage_nodes, blend_vector=False),
        )
        rag = _make_retriever(chunks=6)
        rag.document_filter = DocumentFilter(doc_ids=frozenset({self.IN}))
        return rag

    def _texts(self, docs):
        return sorted(doc["text"] for doc in docs)

    def test_the_entity_walk_fills_the_request_from_matches_ranked_below_the_cut(self, monkeypatch):
        rag = self._retriever(monkeypatch, passage_nodes=False)
        monkeypatch.setattr(
            GraphRAGRetriever, "_ppr_scores", lambda self, subgraph, seeds: {f"n{i}": 1.0 / i for i in range(1, 21)}
        )

        docs = rag._graph_docs_for_source(self._store(), "src1", [0.1, 0.2, 0.3])

        assert self._texts(docs) == sorted(f"text c{i}" for i in self.MATCHING)

    def test_the_passage_walk_fills_the_request_from_matches_ranked_below_the_cut(self, monkeypatch):
        rag = self._retriever(monkeypatch, passage_nodes=True)
        monkeypatch.setattr(
            "docsgpt.retriever.graph_rag._personalized_pagerank",
            lambda graph, **kwargs: {f"chunk::c{i}": 1.0 / i for i in range(1, 21)},
        )

        docs = rag._graph_docs_for_source(self._store(), "src1", [0.1, 0.2, 0.3])

        assert self._texts(docs) == sorted(f"text c{i}" for i in self.MATCHING)


@pytest.mark.unit
class TestGraphRAGIdf:
    @patch("docsgpt.retriever.graph_rag.num_tokens_from_string", return_value=10)
    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=True)
    def test_hub_downweighted_below_specific_node(
        self, _avail, mock_store_cls, _tok, _patch_llm_creator, _patch_embed
    ):
        # Star: seed n1 links a hub node (huge doc_freq) and a specific node
        # (doc_freq=1). PPR mass is symmetric across the two leaves, so only IDF
        # can break the tie — the specific node must rank above the hub.
        nodes = [
            {"id": "n1", "doc_freq": 1},
            {"id": "hub", "doc_freq": 100000},
            {"id": "specific", "doc_freq": 1},
        ]
        edges = [
            {"src_node_id": "n1", "dst_node_id": "hub", "weight": 1.0},
            {"src_node_id": "n1", "dst_node_id": "specific", "weight": 1.0},
        ]
        node_chunks = {"hub": ["c_hub"], "specific": ["c_spec"]}
        chunk_texts = {"c_hub": "hub_text", "c_spec": "spec_text"}
        seed_rows = [{"id": "n1", "distance": 0.0}]
        store = _store_with_graph(nodes, edges, node_chunks, chunk_texts, seed_rows)
        mock_store_cls.return_value = store

        rag = _make_retriever(chunks=2)
        docs = rag._get_data()
        texts = [d["text"] for d in docs]

        assert texts.index("spec_text") < texts.index("hub_text")

    @pytest.mark.unit
    def test_idf_helper_monotonic(self):
        from docsgpt.retriever.graph_rag import _idf

        assert _idf(1) > _idf(10) > _idf(1000)


# ── Registry resolution ──────────────────────────────────────────────────────


@pytest.mark.unit
class TestGraphRAGRegistration:
    def test_graphrag_resolves_via_creator(self):
        assert RetrieverCreator.retrievers["graphrag"] is GraphRAGRetriever

    def test_create_retriever_builds_graphrag(self, _patch_llm_creator):
        retriever = RetrieverCreator.create_retriever(
            "graphrag",
            source={"question": "q", "active_docs": ["src1"]},
            chunks=2,
            doc_token_limit=50000,
            model_id="m",
            llm_name="openai",
            api_key="fake",
            decoded_token={"sub": "u"},
        )
        assert isinstance(retriever, GraphRAGRetriever)


# ── get_chunk_texts parameterization ─────────────────────────────────────────


@pytest.mark.unit
class TestGetChunkTexts:
    def _store_with_mock_conn(self):
        from docsgpt.graphrag.store import GraphStore

        store = GraphStore.__new__(GraphStore)
        cursor = MagicMock()
        cursor.fetchall.return_value = [
            (1, "alpha", {"filename": "a.pdf"}),
            (2, "beta", None),
        ]
        conn = MagicMock()
        conn.cursor.return_value = cursor
        store._connection = conn
        store._get_connection = lambda: conn
        return store, cursor

    def test_returns_text_and_metadata_shape(self):
        import uuid

        store, cursor = self._store_with_mock_conn()
        sid = str(uuid.uuid4())
        result = store.get_chunk_texts(sid, ["1", "2"])

        assert result == {
            "1": {"text": "alpha", "metadata": {"filename": "a.pdf"}},
            "2": {"text": "beta", "metadata": {}},
        }

    def test_uses_configured_identifiers_and_binds_params(self):
        import uuid

        from docsgpt.graphrag.store import _pgvector_identifiers

        table, text_col, metadata_col, source_col = _pgvector_identifiers()
        store, cursor = self._store_with_mock_conn()
        sid = str(uuid.uuid4())
        store.get_chunk_texts(sid, ["1", "2"])

        from psycopg import sql as pgsql

        query, params = cursor.execute.call_args.args[0], cursor.execute.call_args.args[1]
        # Identifiers are composed and quoted by psycopg, never formatted in.
        assert isinstance(query, pgsql.Composable)
        sql = query.as_string()
        assert f'FROM "{table}"' in sql
        assert f'"{text_col}"' in sql
        assert f'"{metadata_col}"' in sql
        assert f'"{source_col}" = %s' in sql
        assert "id::text = ANY(%s)" in sql
        assert sid not in sql
        assert params == (sid, ["1", "2"])

    def test_identifiers_match_pgvector_defaults(self):
        from docsgpt.graphrag.store import _pgvector_identifiers
        from docsgpt.vectorstore.pgvector import PGVectorStore
        import inspect

        params = inspect.signature(PGVectorStore.__init__).parameters
        table, text_col, metadata_col, source_col = _pgvector_identifiers()
        assert table == params["table_name"].default
        assert text_col == params["text_column"].default
        assert metadata_col == params["metadata_column"].default
        assert source_col == "source_id"

    def test_empty_chunk_ids_short_circuits(self):
        store, cursor = self._store_with_mock_conn()
        assert store.get_chunk_texts("sid", []) == {}
        cursor.execute.assert_not_called()


class TestGraphRAGTopK:
    """A prescreen source elsewhere in the group inflates ``chunks``; a graph
    source must still contribute only its own top-k."""

    @patch("docsgpt.retriever.graph_rag.num_tokens_from_string", return_value=10)
    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=True)
    def test_inflated_chunks_do_not_raise_a_graph_source_top_k(
        self, _avail, mock_store_cls, _tok, _patch_llm_creator, _patch_embed
    ):
        nodes = [{"id": f"n{i}", "doc_freq": 1} for i in range(1, 5)]
        edges = [
            {"src_node_id": "n1", "dst_node_id": "n2", "weight": 1.0},
            {"src_node_id": "n2", "dst_node_id": "n3", "weight": 1.0},
            {"src_node_id": "n3", "dst_node_id": "n4", "weight": 1.0},
        ]
        node_chunks = {f"n{i}": [f"c{i}"] for i in range(1, 5)}
        chunk_texts = {f"c{i}": f"text {i}" for i in range(1, 5)}
        seed_rows = [{"id": "n1", "distance": 0.0}]
        mock_store_cls.return_value = _store_with_graph(
            nodes, edges, node_chunks, chunk_texts, seed_rows
        )

        # What the Dispatcher does when another source in the group prescreens
        # at candidate_k=40: chunks inflated to 40, base_chunks left at the real 2.
        rag = _make_retriever(chunks=40)
        rag.base_chunks = 2

        docs = rag._get_data()

        assert len(docs) == 2


# ── Embeddings resolution ─────────────────────────────────────────────────────


@pytest.mark.unit
class TestEmbedQueryResolution:
    def test_embed_query_uses_shared_resolver(self):
        """Query embedding must go through ``get_embeddings``.

        Only the resolver knows the bundled local-model path, so calling the
        singleton directly loads a second copy of the model (or crashes on the
        positional key).
        """
        fake = Mock()
        fake.embed_query.return_value = [0.1, 0.2, 0.3]

        with patch(
            "docsgpt.retriever.graph_rag.get_embeddings", return_value=fake
        ) as mock_resolver:
            result = GraphRAGRetriever._embed_query(object(), "a question")

        mock_resolver.assert_called_once_with()
        fake.embed_query.assert_called_once_with("a question")
        assert result == [0.1, 0.2, 0.3]


# ── Batched retrieval across sources ─────────────────────────────────────────


def _multi_source_retriever(sources, **overrides):
    """Retriever over several attached sources."""
    return _make_retriever(
        source={"question": "q", "active_docs": list(sources)}, **overrides
    )


def _recording_classic(rag, docs):
    """Stub ``ClassicRAG._get_data`` that records the sources it was handed."""
    seen = []

    def _run():
        seen.append(list(rag._classic.vectorstores))
        return [dict(doc) for doc in docs]

    rag._classic._get_data = Mock(side_effect=_run)
    return seen


def _single_node_store(counts):
    """Graph store whose every source yields one chunk, with ``counts`` shape."""
    store = _store_with_graph(
        [{"id": "n1", "doc_freq": 1}],
        [],
        {"n1": ["c1"]},
        {"c1": "graph text"},
        [{"id": "n1", "distance": 0.0}],
    )
    store.count_nodes_many.side_effect = lambda ids: {
        source_id: counts[source_id] for source_id in ids
    }
    return store


_CLASSIC_DOC = {"title": "cl", "text": "classic", "source": "a", "filename": "cl"}


class _SourceConfig:
    """Minimal stand-in for the Dispatcher's per-source RetrievalConfig."""

    def __init__(self, chunks: int):
        self.chunks = chunks


@pytest.mark.unit
class TestGraphRAGBatching:
    """N attached sources cost one count query and one classic run, not N of each."""

    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=True)
    def test_node_counts_fetched_in_one_query(
        self, _avail, mock_store_cls, _patch_llm_creator
    ):
        store = MagicMock()
        store.count_nodes_many.return_value = {"a": 0, "b": 0, "c": 0}
        mock_store_cls.return_value = store

        rag = _multi_source_retriever(["a", "b", "c"])
        _recording_classic(rag, [])

        rag._get_data()

        store.count_nodes_many.assert_called_once_with(["a", "b", "c"])
        store.count_nodes.assert_not_called()

    @patch("docsgpt.retriever.graph_rag.num_tokens_from_string", return_value=10)
    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=True)
    def test_graphless_sources_share_one_classic_call(
        self, _avail, mock_store_cls, _tok, _patch_llm_creator, _patch_embed
    ):
        store = _single_node_store({"a": 0, "b": 3, "c": 0})
        mock_store_cls.return_value = store

        rag = _multi_source_retriever(["a", "b", "c"], chunks=3)
        seen = _recording_classic(rag, [_CLASSIC_DOC])

        docs = rag._get_data()

        assert rag._classic._get_data.call_count == 1
        assert seen == [["a", "c"]]
        # The classic batch occupies the slot of the first graphless source, so
        # the graph source's docs still follow it in attachment order.
        assert [doc["text"] for doc in docs] == ["classic", "graph text"]

    @patch("docsgpt.retriever.graph_rag.num_tokens_from_string", return_value=10)
    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=True)
    def test_only_the_batched_sources_keep_their_overrides(
        self, _avail, mock_store_cls, _tok, _patch_llm_creator, _patch_embed
    ):
        store = _single_node_store({"a": 0, "b": 3, "c": 0})
        mock_store_cls.return_value = store

        rag = _multi_source_retriever(["a", "b", "c"], chunks=3)
        configs = {sid: _SourceConfig(2) for sid in ("a", "b", "c")}
        rag.per_source_retrieval = dict(configs)
        captured = {}

        def _run():
            captured["overrides"] = dict(rag._classic.per_source_retrieval)
            return []

        rag._classic._get_data = Mock(side_effect=_run)

        rag._get_data()

        assert captured["overrides"] == {"a": configs["a"], "c": configs["c"]}
        # Restored afterwards, exactly as the per-source path did.
        assert rag._classic.per_source_retrieval == {}

    @patch("docsgpt.retriever.graph_rag.num_tokens_from_string", return_value=10)
    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=True)
    def test_query_is_embedded_once_for_several_graph_sources(
        self, _avail, mock_store_cls, _tok, _patch_llm_creator
    ):
        store = _single_node_store({"a": 3, "b": 3})
        mock_store_cls.return_value = store

        rag = _multi_source_retriever(["a", "b"], chunks=4)
        rag._embed_query = Mock(return_value=[0.1, 0.2, 0.3])

        docs = rag._get_data()

        assert rag._embed_query.call_count == 1
        assert store.search_nodes_by_embedding.call_count == 2
        # The one vector is what every source searches with.
        for call in store.search_nodes_by_embedding.call_args_list:
            assert call.args[1] == [0.1, 0.2, 0.3]
        assert [doc["text"] for doc in docs] == ["graph text", "graph text"]

    @patch("docsgpt.retriever.graph_rag.num_tokens_from_string", return_value=10)
    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=True)
    def test_graph_sources_look_up_their_labels_in_one_query_each(
        self, _avail, mock_store_cls, _tok, _patch_llm_creator, _patch_embed
    ):
        mock_store_cls.return_value = _single_node_store({"a": 3, "b": 3, "c": 3})
        rag = _multi_source_retriever(["a", "b", "c"], chunks=6)

        with patch("docsgpt.connectors.attribution.connector_labels", return_value={}) as labels, \
                patch("docsgpt.connectors.attribution.source_names", return_value={"c": "test-1"}) as names:
            docs = rag._get_data()

        labels.assert_called_once_with(["a", "b", "c"])
        names.assert_called_once_with(["a", "b", "c"])
        assert [doc.get("source_name") for doc in docs] == [None, None, "test-1"]

    @patch("docsgpt.retriever.graph_rag.num_tokens_from_string", return_value=10)
    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=True)
    def test_failed_graph_sources_land_in_one_batched_fallback(
        self, _avail, mock_store_cls, _tok, _patch_llm_creator, _patch_embed
    ):
        store = _single_node_store({"a": 3, "b": 3, "c": 3})

        def _seed(source_id, embedding, k=10):
            if source_id in ("b", "c"):
                raise RuntimeError("graph exploded")
            return [{"id": "n1", "distance": 0.0}]

        store.search_nodes_by_embedding.side_effect = _seed
        mock_store_cls.return_value = store

        rag = _multi_source_retriever(["a", "b", "c"], chunks=6)
        seen = _recording_classic(rag, [_CLASSIC_DOC])

        docs = rag._get_data()

        assert rag._classic._get_data.call_count == 1
        assert seen == [["b", "c"]]
        # The retried batch is appended after the graph results.
        assert [doc["text"] for doc in docs] == ["graph text", "classic"]

    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=True)
    def test_embedding_failure_falls_back_for_every_graph_source(
        self, _avail, mock_store_cls, _patch_llm_creator
    ):
        store = _single_node_store({"a": 3, "b": 3})
        mock_store_cls.return_value = store

        rag = _multi_source_retriever(["a", "b"])
        rag._embed_query = Mock(side_effect=RuntimeError("no embeddings"))
        seen = _recording_classic(rag, [_CLASSIC_DOC])

        docs = rag._get_data()

        assert seen == [["a", "b"]]
        assert [doc["text"] for doc in docs] == ["classic"]
        store.search_nodes_by_embedding.assert_not_called()

    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=True)
    def test_count_failure_falls_back_in_one_call(
        self, _avail, mock_store_cls, _patch_llm_creator
    ):
        store = MagicMock()
        store.count_nodes_many.side_effect = RuntimeError("no graph tables")
        mock_store_cls.return_value = store

        rag = _multi_source_retriever(["a", "b"])
        seen = _recording_classic(rag, [_CLASSIC_DOC])

        docs = rag._get_data()

        assert seen == [["a", "b"]]
        assert [doc["text"] for doc in docs] == ["classic"]

    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=True)
    def test_unbuildable_store_falls_back_in_one_call(
        self, _avail, mock_store_cls, _patch_llm_creator
    ):
        mock_store_cls.side_effect = RuntimeError("no connection string")

        rag = _multi_source_retriever(["a", "b"])
        seen = _recording_classic(rag, [_CLASSIC_DOC])

        rag._get_data()

        assert seen == [["a", "b"]]

    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=False)
    def test_unavailable_graphrag_makes_one_batched_classic_call(
        self, _avail, mock_store_cls, _patch_llm_creator
    ):
        rag = _multi_source_retriever(["a", "b", "c"])
        seen = _recording_classic(rag, [_CLASSIC_DOC])

        rag._get_data()

        assert rag._classic._get_data.call_count == 1
        assert seen == [["a", "b", "c"]]
        mock_store_cls.assert_not_called()

    @patch("docsgpt.retriever.graph_rag.num_tokens_from_string", return_value=10)
    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=True)
    def test_store_is_closed_on_the_success_path(
        self, _avail, mock_store_cls, _tok, _patch_llm_creator, _patch_embed
    ):
        store = _single_node_store({"a": 3})
        mock_store_cls.return_value = store

        rag = _multi_source_retriever(["a"], chunks=2)
        rag._get_data()

        store.close.assert_called_once()

    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=True)
    def test_store_is_closed_when_retrieval_raises(
        self, _avail, mock_store_cls, _patch_llm_creator
    ):
        store = MagicMock()
        store.count_nodes_many.return_value = {"a": 0}
        mock_store_cls.return_value = store

        rag = _multi_source_retriever(["a"])
        rag._classic._get_data = Mock(side_effect=RuntimeError("boom"))

        with pytest.raises(RuntimeError):
            rag._get_data()

        assert store.close.called

    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=True)
    def test_empty_source_list_never_builds_a_store(
        self, _avail, mock_store_cls, _patch_llm_creator
    ):
        rag = _make_retriever(source={"question": "q", "active_docs": []})
        rag._classic._get_data = Mock(return_value=[])

        assert rag._get_data() == []
        mock_store_cls.assert_not_called()
        rag._classic._get_data.assert_not_called()


# ── Personalized PageRank without scipy ──────────────────────────────────────


@pytest.fixture
def _no_scipy(monkeypatch):
    """Make ``import scipy`` fail, as it does in a default install.

    ``scipy`` is not a DocsGPT dependency — it only reaches this test env
    through the optional docling extra. ``networkx.pagerank`` delegates to its
    scipy implementation, so ranking must not go through it.
    """
    import sys

    for name in [m for m in list(sys.modules) if m == "scipy" or m.startswith("scipy.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, "scipy", None)


def _chain_graph():
    """Weighted chain a-b-c-d plus a heavier shortcut a-d."""
    import networkx as nx

    graph = nx.Graph()
    graph.add_weighted_edges_from(
        [("a", "b", 1.0), ("b", "c", 2.0), ("c", "d", 1.0), ("a", "d", 0.5)]
    )
    return graph


@pytest.mark.unit
class TestPersonalizedPageRankWithoutScipy:
    def test_ranking_runs_when_scipy_is_missing(self, _no_scipy):
        from docsgpt.retriever.graph_rag import _personalized_pagerank

        graph = _chain_graph()
        ranks = _personalized_pagerank(
            graph, personalization={"a": 1.0, "b": 0.0, "c": 0.0, "d": 0.0}
        )

        assert set(ranks) == {"a", "b", "c", "d"}
        assert sum(ranks.values()) == pytest.approx(1.0, abs=1e-6)
        assert all(rank > 0 for rank in ranks.values())
        # Pinned from the parity test below, which runs the library
        # implementation over the same graph while scipy is installed here.
        assert sorted(ranks, key=ranks.get, reverse=True) == ["b", "a", "c", "d"]
        # The seed outranks the node furthest from it along the heavy path.
        assert ranks["a"] > ranks["d"]

    def test_matches_networkx_within_tolerance(self):
        """Parity with the library implementation, while it is installed here."""
        import networkx as nx

        pytest.importorskip("scipy")
        from docsgpt.retriever.graph_rag import _personalized_pagerank

        graph = _chain_graph()
        personalization = {"a": 1.0, "b": 0.0, "c": 0.0, "d": 0.0}

        ours = _personalized_pagerank(graph, personalization=personalization)
        theirs = nx.pagerank(graph, personalization=personalization, weight="weight")

        for node in theirs:
            assert ours[node] == pytest.approx(theirs[node], abs=1e-6)

    def test_uniform_personalization_when_none(self):
        pytest.importorskip("scipy")
        import networkx as nx

        from docsgpt.retriever.graph_rag import _personalized_pagerank

        graph = _chain_graph()
        ours = _personalized_pagerank(graph, personalization=None)
        theirs = nx.pagerank(graph, personalization=None, weight="weight")

        for node in theirs:
            assert ours[node] == pytest.approx(theirs[node], abs=1e-6)

    def test_isolated_node_still_gets_mass(self):
        """A node with no edges is dangling; its mass must not vanish."""
        import networkx as nx

        from docsgpt.retriever.graph_rag import _personalized_pagerank

        graph = nx.Graph()
        graph.add_edge("a", "b", weight=1.0)
        graph.add_node("lonely")

        ranks = _personalized_pagerank(graph, personalization=None)

        assert ranks["lonely"] > 0
        assert sum(ranks.values()) == pytest.approx(1.0, abs=1e-6)

    def test_empty_graph_returns_empty(self):
        import networkx as nx

        from docsgpt.retriever.graph_rag import _personalized_pagerank

        assert _personalized_pagerank(nx.Graph(), personalization=None) == {}

    def test_a_zero_weight_edge_is_not_traversable(self):
        """Zero means "not related", not "use the default weight"."""
        import networkx as nx

        from docsgpt.retriever.graph_rag import _personalized_pagerank

        graph = nx.Graph()
        graph.add_edge("seed", "zero", weight=0.0)
        graph.add_edge("seed", "real", weight=1.0)

        ranks = _personalized_pagerank(
            graph, personalization={"seed": 1.0, "zero": 0.0, "real": 0.0}
        )

        # ``zero`` is reachable only across the zero-weight edge, so no mass
        # walks to it; ``real`` is on a live edge and must outrank it.
        assert ranks["real"] > ranks["zero"]
        assert ranks["zero"] == pytest.approx(0.0, abs=1e-9)
        assert sum(ranks.values()) == pytest.approx(1.0, abs=1e-6)

    def test_stored_zero_weights_reach_the_ranker_intact(self):
        """The subgraph builder must not coerce a stored 0 into a real edge.

        Without this the ranker's zero-weight rule is unreachable in
        production: every 0 from ``graph_edges`` arrives as 1.0.
        """
        subgraph = {
            "nodes": [
                {"id": "seed", "doc_freq": 1},
                {"id": "zero", "doc_freq": 1},
                {"id": "real", "doc_freq": 1},
            ],
            "edges": [
                {"src_node_id": "seed", "dst_node_id": "zero", "weight": 0},
                {"src_node_id": "seed", "dst_node_id": "real", "weight": 1.0},
            ],
        }
        # Called unbound with ``None`` for self: _ppr_scores reads no state.
        scores = GraphRAGRetriever._ppr_scores(None, subgraph, {"seed": 1.0})

        assert scores["real"] > scores["zero"]
        assert scores["zero"] == pytest.approx(0.0, abs=1e-9)

    def test_missing_and_null_weights_default_to_one(self):
        import networkx as nx

        from docsgpt.retriever.graph_rag import _personalized_pagerank

        absent = nx.Graph()
        absent.add_edge("a", "b")  # no weight attribute at all
        null = nx.Graph()
        null.add_edge("a", "b", weight=None)

        personalization = {"a": 1.0, "b": 0.0}
        from_absent = _personalized_pagerank(absent, personalization=personalization)
        from_null = _personalized_pagerank(null, personalization=personalization)

        assert from_absent["b"] == pytest.approx(from_null["b"], abs=1e-9)
        assert from_absent["b"] > 0

    @patch("docsgpt.retriever.graph_rag.num_tokens_from_string", return_value=10)
    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=True)
    def test_graph_retrieval_does_not_fall_back_without_scipy(
        self, _avail, mock_store_cls, _tok, _patch_llm_creator, _patch_embed, _no_scipy
    ):
        """The whole PPR path runs with scipy absent — no ClassicRAG fallback."""
        nodes = [{"id": "n1", "doc_freq": 1}, {"id": "n2", "doc_freq": 1}]
        edges = [{"src_node_id": "n1", "dst_node_id": "n2", "weight": 1.0}]
        node_chunks = {"n1": ["c1"], "n2": ["c2"]}
        chunk_texts = {"c1": "near", "c2": "far"}
        seed_rows = [{"id": "n1", "distance": 0.0}]
        store = _store_with_graph(nodes, edges, node_chunks, chunk_texts, seed_rows)
        mock_store_cls.return_value = store

        rag = _make_retriever(chunks=2)
        rag._classic_for_sources = Mock(side_effect=AssertionError("fell back"))

        docs = rag._get_data()

        assert [doc["text"] for doc in docs] == ["near", "far"]


class TestTraceSpans:
    """GraphRAG searches and query embeddings are recorded in the execution trace."""

    @pytest.fixture(autouse=True)
    def _trace(self, monkeypatch):
        from docsgpt import tracing
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "TRACES_ENABLED", True)
        monkeypatch.setattr(settings, "TRACES_CAPTURE_CONTENT", True)
        self.trace = tracing.start_trace(source="stream", capture_otel_context=False)
        with tracing.activate(self.trace):
            yield

    def test_search_is_a_retrieval_span(self, _patch_llm_creator):
        rag = _make_retriever()
        docs = [{"text": "alpha", "title": "Doc A", "source": "a.md"}]
        with patch.object(rag, "_get_data", return_value=docs):
            assert rag.search("new question") == docs
        (span,) = [s for s in self.trace.spans if s.kind == "retrieval"]
        assert span.name == "retrieval GraphRAGRetriever"
        assert span.attributes["docsgpt.retriever"] == "GraphRAGRetriever"
        assert span.attributes["gen_ai.data_source.id"] == "src1"
        assert span.attributes["docsgpt.chunk_count"] == 1
        assert span.previews["chunks"][0]["title"] == "Doc A"

    def test_embed_query_is_an_embedding_span(self):
        embedder = Mock()
        embedder.embed_query.return_value = [0.5]
        with patch(
            "docsgpt.retriever.graph_rag.get_embeddings", return_value=embedder
        ):
            assert GraphRAGRetriever._embed_query(object(), "q") == [0.5]
        (span,) = self.trace.spans
        assert span.kind == "embedding"
        assert span.attributes["gen_ai.operation.name"] == "embeddings"

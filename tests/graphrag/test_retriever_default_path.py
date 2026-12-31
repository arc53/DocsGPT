"""The graph retriever's default path, end to end through ``_graph_docs_for_source``.

The shipped defaults — seed from entities, walk the passages, blend with vector
search — are the configuration that measured best, so they are what most graph
sources run. This drives that whole path with a store that returns real values,
and checks each per-source option actually switches its stage off.
"""

from __future__ import annotations

import pytest

from docsgpt.retriever.graph_rag import GraphRAGRetriever
from docsgpt.storage.db.source_config import RetrievalConfig

TEXTS = {
    "c-alder": "Alder streams audit events to Quill.",
    "c-quill": "Quill is compacted every six hours.",
}
VECTOR_ONLY = "A passage only plain vector search found."


class _Store:
    """A two-entity chain: the question matches Alder, the answer is on Quill."""

    def __init__(self):
        self.calls: list[str] = []

    def search_nodes_by_embedding(self, source_id, query_embedding, k=10):
        return [{"id": "alder", "name": "Alder", "distance": 0.1}]

    def get_subgraph(self, source_id, node_ids, hops=1):
        return {
            "nodes": [{"id": "alder", "doc_freq": 1}, {"id": "quill", "doc_freq": 1}],
            "edges": [{"src_node_id": "alder", "dst_node_id": "quill", "weight": 1.0}],
        }

    def get_chunk_ids_for_nodes(self, source_id, node_ids):
        return {"alder": ["c-alder"], "quill": ["c-quill"]}

    def chunk_similarities(self, source_id, chunk_ids, query_embedding):
        self.calls.append("chunk_similarities")
        return {"c-alder": 0.9, "c-quill": 0.2}

    def get_chunk_texts(self, source_id, chunk_ids):
        return {
            c: {"text": TEXTS[c], "metadata": {"title": c}}
            for c in chunk_ids
            if c in TEXTS
        }

    def relations_for_chunks(self, source_id, chunk_ids, per_chunk=3):
        edge = {"id": "e1", "source": "Alder", "type": "streams_to", "target": "Quill",
                "description": "audit events", "weight": 1.0}
        return {"c-alder": [edge]} if "c-alder" in chunk_ids else {}


def _retriever(per_source=None):
    """A retriever without its constructor (which builds a ClassicRAG)."""
    retriever = object.__new__(GraphRAGRetriever)
    retriever.chunks = 3
    retriever.base_chunks = None
    retriever.doc_token_limit = 50000
    retriever.vectorstores = ["src"]
    retriever.per_source_retrieval = per_source or {}
    retriever.vector_calls = 0

    def _vector_ranking(source_id, query_embedding, scope=None):
        retriever.vector_calls += 1
        return [(("", "id:v-only"), VECTOR_ONLY, {"title": "vector"}, 0.7)]

    retriever._vector_ranking = _vector_ranking
    return retriever


def _texts(docs):
    return [doc["text"] for doc in docs]


class TestDefaultPath:
    def test_walks_passages_and_blends_in_vector_hits(self):
        store = _Store()
        retriever = _retriever()

        docs = retriever._graph_docs_for_source(store, "src", [0.1, 0.2])

        # The answer sits one edge away from the seed: the walk reached it.
        assert TEXTS["c-quill"] in _texts(docs)
        # A hit only vector search found is blended in, not lost.
        assert VECTOR_ONLY in _texts(docs)
        assert store.calls == ["chunk_similarities"]
        assert retriever.vector_calls == 1

    def test_a_graph_chunk_brings_the_relationships_behind_it(self):
        """G11: pre-fetch shows the top relations behind the chunks it returns, not chunks alone."""
        docs = _retriever()._graph_docs_for_source(_Store(), "src", [0.1, 0.2])

        by_text = {doc["text"]: doc for doc in docs}
        assert by_text[TEXTS["c-alder"]]["graph_relations"] == [
            {"id": "e1", "source": "Alder", "type": "streams_to", "target": "Quill", "description": "audit events"}
        ]
        assert "graph_relations" not in by_text[TEXTS["c-quill"]]
        assert "graph_relations" not in by_text[VECTOR_ONLY]

    def test_relationships_count_against_the_document_budget(self):
        from docsgpt.retriever.graph_rag import doc_budget_tokens

        doc = {"text": "Alder.", "filename": "a.md", "graph_relations": [
            {"source": "Alder", "type": "streams_to", "target": "Quill", "description": "audit events " * 20}
        ]}
        assert doc_budget_tokens(doc) > doc_budget_tokens({k: v for k, v in doc.items() if k != "graph_relations"})


def _words(count, prefix):
    return " ".join(f"{prefix}{i}" for i in range(count))


class _PoolStore(_Store):
    """Alder's chunk is too big for the selection budget and joins only the rerank pool; Quill's is a base doc."""

    def get_chunk_texts(self, source_id, chunk_ids):
        texts = {"c-alder": _words(520, "a"), "c-quill": _words(340, "q")}
        return {c: {"text": texts[c], "metadata": {"title": c}} for c in chunk_ids if c in texts}

    def relations_for_chunks(self, source_id, chunk_ids, per_chunk=3):
        edge = {"id": "e1", "source": "Alder", "type": "streams_to", "target": "Quill",
                "description": _words(85, "d"), "weight": 1.0}
        return {"c-alder": [edge]} if "c-alder" in chunk_ids else {}


class TestRelationshipsWithARerankPool:
    def test_a_pool_only_docs_relationships_never_push_the_pool_past_its_budget(self):
        from docsgpt.retriever.graph_rag import doc_budget_tokens

        retriever = _retriever()
        retriever.doc_token_limit, retriever.candidate_k, retriever.candidate_tokens = 1000, 10, 2000
        retriever._vector_ranking = lambda source_id, query_embedding, scope=None: []
        pool_budget = int(2000 * 0.9)

        docs = retriever._graph_docs_for_source(_PoolStore(), "src", [0.1, 0.2])

        # Both docs fit the pool, the base one inside the selection budget too.
        assert [d["title"] for d in docs] == ["c-alder", "c-quill"]
        assert [d["_base"] for d in docs] == [False, True]
        # Relationships added past the pool's budget would make the combined cap drop the base doc.
        assert sum(doc_budget_tokens(d) for d in docs) < pool_budget


DOC_A = "0c6f7d4e-6b1e-5b8e-9a51-6a3e0f1d2c3a"
DOC_B = "8d2b1a90-3c4d-5e6f-8a9b-0c1d2e3f4a5b"
FOOTER = "Copyright 2026 Meridian. All rights reserved."


class _FooterStore(_Store):
    """Both chunks the walk reaches carry the same footer text, in two documents."""

    def get_chunk_texts(self, source_id, chunk_ids):
        meta = {"c-alder": {"title": "a.md", "doc_id": DOC_A}, "c-quill": {"title": "b.md", "doc_id": DOC_B}}
        return {c: {"text": FOOTER, "metadata": meta[c]} for c in chunk_ids if c in meta}


class TestFusionKeys:
    """21b: graph and vector rankings fuse on document + chunk id, never on text alone."""

    def test_identical_text_in_two_documents_stays_two_each_labelled_by_its_own(self):
        retriever = _retriever()
        retriever._vector_ranking = lambda source_id, query_embedding, scope=None: [
            ((DOC_B, "id:c-quill"), FOOTER, {"title": "b.md", "doc_id": DOC_B}, 0.9),
        ]

        docs = retriever._graph_docs_for_source(_FooterStore(), "src", [0.1, 0.2])

        assert sorted((d["text"], d["title"], d["doc_id"]) for d in docs) == [
            (FOOTER, "a.md", DOC_A), (FOOTER, "b.md", DOC_B),
        ]

    def test_relationships_follow_the_chunk_id_not_its_text(self):
        # Matched by text, both footers would get a.md's relationship; by id only a.md's chunk has it.
        retriever = _retriever()
        retriever._vector_ranking = lambda source_id, query_embedding, scope=None: []

        docs = retriever._graph_docs_for_source(_FooterStore(), "src", [0.1, 0.2])

        by_title = {doc["title"]: doc for doc in docs}
        assert by_title["a.md"]["graph_relations"][0]["id"] == "e1"
        assert "graph_relations" not in by_title["b.md"]

    def test_a_chunk_both_rankings_found_is_one_candidate(self):
        retriever = _retriever()
        retriever._vector_ranking = lambda source_id, query_embedding, scope=None: [
            (("", "id:c-quill"), TEXTS["c-quill"], {"title": "c-quill"}, 0.9),
        ]

        docs = retriever._graph_docs_for_source(_Store(), "src", [0.1, 0.2])

        assert _texts(docs).count(TEXTS["c-quill"]) == 1
        # Fused from both lists, it now leads.
        assert _texts(docs)[0] == TEXTS["c-quill"]

    def test_a_pgvector_hit_is_keyed_on_its_row_id(self, monkeypatch):
        from docsgpt.vectorstore.document_class import Document

        class _VectorStore:
            def search_with_scores(self, question, **kwargs):
                return [(Document(FOOTER, {"doc_id": DOC_A}, doc_id="17"), 0.8)]

        retriever = _retriever()
        retriever._classic = type("C", (), {"_get_rephrased_question": lambda self: "q"})()
        del retriever._vector_ranking
        monkeypatch.setattr(
            "docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", lambda *a, **k: _VectorStore(),
        )
        [(key, text, _meta, _score)] = retriever._vector_ranking("src", [0.1])
        assert key == (DOC_A, "id:17") and text == FOOTER


class TestPerSourceOptions:
    @pytest.mark.parametrize("settings, searched", [
        ({}, "rewritten"),
        ({"a": {"rephrase_query": False}, "b": {"rephrase_query": False}}, "typed"),
        ({"a": {"rephrase_with": "previous_question"}, "b": {"rephrase_with": "previous_question"}}, "joined"),
        # Searched as typed, whatever each would have used otherwise.
        ({"a": {"rephrase_query": False, "rephrase_with": "previous_question"}, "b": {"rephrase_query": False}},
         "typed"),
        # One query serves every graph source, so sources that disagree get the default.
        ({"a": {"rephrase_query": False}}, "rewritten"),
        ({"a": {"rephrase_with": "previous_question"}, "b": {"rephrase_query": False}}, "rewritten"),
    ])
    def test_the_follow_up_setting_picks_the_query(self, settings, searched):
        from types import SimpleNamespace

        retriever = object.__new__(GraphRAGRetriever)
        retriever.vectorstores = ["a", "b"]
        retriever.per_source_retrieval = {key: RetrievalConfig(**value) for key, value in settings.items()}
        retriever._classic = SimpleNamespace(
            _get_rephrased_question=lambda: "rewritten",
            question_for=lambda cfg: {"model": "rewritten", "previous_question": "joined"}.get(cfg.follow_up, "typed"),
        )
        assert retriever._search_question() == searched

    def test_passage_walk_can_be_switched_off(self):
        store = _Store()
        retriever = _retriever(
            {"src": RetrievalConfig(chunks=3, graph={"passage_nodes": False})}
        )

        docs = retriever._graph_docs_for_source(store, "src", [0.1, 0.2])

        assert "chunk_similarities" not in store.calls
        assert TEXTS["c-quill"] in _texts(docs)

    def test_vector_blending_can_be_switched_off(self):
        store = _Store()
        retriever = _retriever(
            {"src": RetrievalConfig(chunks=3, graph={"blend_vector": False})}
        )

        docs = retriever._graph_docs_for_source(store, "src", [0.1, 0.2])

        assert retriever.vector_calls == 0
        assert VECTOR_ONLY not in _texts(docs)


class TestScores:
    """Graph docs carry the cosine similarity pgvector reports, and honour the threshold."""

    def test_docs_carry_their_cosine_similarity_when_asked(self):
        store = _Store()
        retriever = _retriever()
        retriever.include_scores = True

        docs = retriever._graph_docs_for_source(store, "src", [0.1, 0.2])

        scores = {doc["text"]: doc["score"] for doc in docs}
        assert scores[TEXTS["c-alder"]] == 0.9
        assert scores[TEXTS["c-quill"]] == 0.2
        assert scores[VECTOR_ONLY] == 0.7
        assert {doc["score_kind"] for doc in docs} == {"cosine_similarity"}
        # The passage walk already scored the chunks: no second query.
        assert store.calls == ["chunk_similarities"]

    def test_unscored_unless_asked(self):
        docs = _retriever()._graph_docs_for_source(_Store(), "src", [0.1, 0.2])

        assert all("score" not in doc for doc in docs)

    def test_the_threshold_drops_graph_chunks_below_it(self):
        store = _Store()
        retriever = _retriever({"src": RetrievalConfig(chunks=3, score_threshold=0.5)})

        docs = retriever._graph_docs_for_source(store, "src", [0.1, 0.2])

        assert TEXTS["c-alder"] in _texts(docs)
        assert TEXTS["c-quill"] not in _texts(docs)
        assert VECTOR_ONLY in _texts(docs)

    def test_the_threshold_scores_chunks_the_entity_walk_reached(self):
        # Without the passage walk nothing scored the chunks yet.
        store = _Store()
        retriever = _retriever(
            {"src": RetrievalConfig(chunks=3, score_threshold=0.5, graph={"passage_nodes": False})}
        )

        docs = retriever._graph_docs_for_source(store, "src", [0.1, 0.2])

        assert store.calls == ["chunk_similarities"]
        assert TEXTS["c-quill"] not in _texts(docs)


class TestVectorRanking:
    """The vector half of the blend, keyed on chunk text since hits carry no id."""

    class _VectorStore:
        def __init__(self, hits=None, error=None):
            self.hits = hits or []
            self.error = error
            self.searched = None
            self.closed = False

        def search_with_scores(self, question, k, query_vector=None, score_threshold=None):
            self.searched = (question, k, query_vector)
            self.threshold = score_threshold
            if self.error:
                raise self.error
            return [(hit, 0.5) for hit in self.hits]

        def close(self):
            self.closed = True

    @staticmethod
    def _real_retriever(monkeypatch, store):
        from types import SimpleNamespace

        retriever = object.__new__(GraphRAGRetriever)
        retriever.chunks = 3
        retriever._classic = SimpleNamespace(_get_rephrased_question=lambda: "where does Alder stream?")
        monkeypatch.setattr(
            "docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore",
            lambda *args, **kwargs: store,
        )
        return retriever

    def test_object_and_dict_hits_become_text_and_metadata(self, monkeypatch):
        from types import SimpleNamespace

        store = self._VectorStore(
            hits=[
                SimpleNamespace(page_content="Alder streams to Quill.", metadata={"title": "alder.md"}),
                {"text": "Quill is compacted every six hours.", "metadata": {"title": "quill.md"}},
                {"page_content": "A passage without metadata."},
                {"metadata": {"title": "no text"}},
            ]
        )
        retriever = self._real_retriever(monkeypatch, store)

        ranked = retriever._vector_ranking("src", [0.1, 0.2])

        assert ranked == [
            (("", "text:Alder streams to Quill."), "Alder streams to Quill.", {"title": "alder.md"}, 0.5),
            (("", "text:Quill is compacted every six hours."), "Quill is compacted every six hours.",
             {"title": "quill.md"}, 0.5),
            (("", "text:A passage without metadata."), "A passage without metadata.", {}, 0.5),
        ]
        # The rephrased question and the shared query vector, with room to fuse.
        assert store.searched == ("where does Alder stream?", 20, [0.1, 0.2])
        assert store.closed

    def test_the_sources_threshold_reaches_the_vector_search(self, monkeypatch):
        store = self._VectorStore(hits=[{"text": "t", "metadata": {}}])
        retriever = self._real_retriever(monkeypatch, store)
        retriever.per_source_retrieval = {"src": RetrievalConfig(score_threshold=0.6)}

        retriever._vector_ranking("src", [0.1])

        assert store.threshold == 0.6

    def test_a_failed_search_ranks_nothing_and_still_closes_the_store(self, monkeypatch):
        store = self._VectorStore(error=RuntimeError("pgvector down"))
        retriever = self._real_retriever(monkeypatch, store)

        assert retriever._vector_ranking("src", [0.1]) == []
        assert store.closed

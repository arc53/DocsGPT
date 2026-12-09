"""What a filtered search reports beside its hits, on every retriever.

``last_filter_after`` names the sources whose filter ran after the search,
``last_filter_documents`` says how many documents the filter resolved to in a
source whose catalog covers every chunk, and ``last_filter_too_broad`` names
the sources a name matched too many documents of (D46), which are not searched.
"""

from unittest.mock import MagicMock, Mock, patch

import pytest

from docsgpt.retriever.base import BaseRetriever, SearchOutcome
from docsgpt.retriever.classic_rag import ClassicRAG
from docsgpt.retriever.dispatcher import Dispatcher
from docsgpt.retriever.filters import DocumentFilter, FilterScope
from docsgpt.retriever.graph_rag import GraphRAGRetriever
from docsgpt.retriever.hybrid_rag import HybridRetriever

D1, D2 = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
NAMED = DocumentFilter.parse(name_contains="X1241241")


@pytest.fixture(autouse=True)
def _patch_llm_creator(mock_llm, monkeypatch):
    monkeypatch.setattr("docsgpt.retriever.classic_rag.LLMCreator.create_llm", Mock(return_value=mock_llm))
    return mock_llm


def _doc(text, doc_id=D1):
    doc = Mock()
    doc.page_content = text
    doc.metadata = {"title": "X1241241 Manual", "source": "s", "doc_id": doc_id}
    return doc


def _store(hits=()):
    store = Mock()
    store._embedding = Mock(embed_query=Mock(return_value=[0.1, 0.2]))
    store.score_kind = None
    store.search.return_value = list(hits)
    store.keyword_search.return_value = []
    return store


def _in_documents(ids, **kwargs):
    ids = frozenset(ids)
    return FilterScope(ids, True, lambda metadata: metadata.get("doc_id") in ids, complete=True, **kwargs)


#: One scope per kind of source: resolved in the store, resolved to nothing,
#: a name too broad (in a source that still holds legacy chunks, so the scope
#: is not ``empty``), and no usable catalog (the filter reads chunk metadata).
SCOPES = {
    "in_store": _in_documents({D1, D2}),
    "nothing": _in_documents(()),
    "too_broad": FilterScope(frozenset(), False, lambda metadata: False, legacy=True, too_broad=True),
    "no_catalog": FilterScope(None, False, NAMED.matches),
}


def _search(rag, stores, scopes=SCOPES):
    with patch(
        "docsgpt.retriever.classic_rag.VectorCreator.create_vectorstore", side_effect=lambda _t, sid, _k: stores[sid],
    ), patch("docsgpt.retriever.classic_rag.num_tokens_from_string", return_value=10), patch(
        "docsgpt.retriever.classic_rag.filter_scope",
        side_effect=lambda flt, sid, caps: scopes[sid] if flt is not None and flt.active else None,
    ):
        return rag.search()


def _rag(cls=ClassicRAG, sources=tuple(SCOPES)):
    rag = cls(
        source={"question": "q", "active_docs": list(sources)}, chunks=8, model_id="test-model", llm_name="openai",
        api_key="fake", decoded_token={"sub": "user1"},
    )
    rag.document_filter = NAMED
    return rag


@pytest.mark.unit
class TestDefaults:
    def test_a_retriever_that_never_searched_reports_nothing(self):
        assert BaseRetriever.last_filter_after == ()
        assert BaseRetriever.last_filter_documents == {}
        assert BaseRetriever.last_filter_too_broad == ()


@pytest.mark.unit
class TestClassicReports:
    @pytest.mark.parametrize("cls", [ClassicRAG, HybridRetriever])
    def test_each_kind_of_source_is_reported(self, cls):
        stores = {source: _store([_doc(f"hit {source}")]) for source in SCOPES}
        rag = _rag(cls)

        docs = _search(rag, stores)

        assert [doc["text"] for doc in docs] == ["hit in_store", "hit no_catalog"]
        assert rag.last_filter_documents == {"in_store": 2, "nothing": 0}
        assert rag.last_filter_too_broad == ("too_broad",)
        assert rag.last_filter_after == ("no_catalog",)
        # A name that picks no document is not a failed search.
        assert rag.last_outcome == SearchOutcome(tuple(SCOPES), ())

    def test_a_source_too_broad_is_not_searched(self):
        stores = {source: _store([_doc(f"hit {source}")]) for source in SCOPES}

        _search(_rag(), stores)

        stores["too_broad"].search.assert_not_called()
        stores["nothing"].search.assert_not_called()
        assert stores["in_store"].search.call_args.kwargs["doc_ids"] == {D1, D2}

    def test_a_search_without_a_filter_reports_nothing_and_clears_the_last_one(self):
        stores = {source: _store([_doc(f"hit {source}")]) for source in SCOPES}
        rag = _rag()
        _search(rag, stores)

        rag.document_filter = None
        docs = _search(rag, stores)

        assert len(docs) == len(SCOPES)
        assert (rag.last_filter_documents, rag.last_filter_too_broad, rag.last_filter_after) == ({}, (), ())

    def test_nothing_attached_reports_nothing(self):
        rag = _rag(sources=())

        assert rag.search() == []
        assert (rag.last_filter_documents, rag.last_filter_too_broad, rag.last_filter_after) == ({}, (), ())


def _graph(sources):
    rag = GraphRAGRetriever(
        source={"question": "q", "active_docs": list(sources)}, chunks=4, model_id="test-model", llm_name="openai",
        api_key="fake", decoded_token={"sub": "user1"},
    )
    rag.document_filter = NAMED
    return rag


@pytest.mark.unit
class TestGraphReports:
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=False)
    def test_the_classic_retrievals_reports_are_the_graph_retrievals(self, _avail):
        rag = _graph(["a", "b", "c"])

        def classic():
            rag._classic.last_outcome = SearchOutcome.of(rag._classic.vectorstores, [])
            rag._classic.last_filter_after = ("c",)
            rag._classic.last_filter_documents = {"a": 3}
            rag._classic.last_filter_too_broad = ("b",)
            return []

        rag._classic._get_data = Mock(side_effect=classic)

        rag.search()

        assert rag._classic.document_filter is NAMED
        assert rag.last_filter_documents == {"a": 3}
        assert rag.last_filter_too_broad == ("b",)
        assert rag.last_filter_after == ("c",)

    def _graph_search(self, monkeypatch, mock_store_cls, scopes):
        """Search graph sources whose scopes are ``scopes``; the classic fallback finds and reports nothing."""
        from docsgpt.storage.db.source_config import GraphRetrievalConfig

        monkeypatch.setattr(GraphRAGRetriever, "_embed_query", lambda self, q: [0.1, 0.2, 0.3])
        monkeypatch.setattr(GraphRAGRetriever, "_graph_options", lambda self, source_id: GraphRetrievalConfig())
        store = MagicMock()
        store.count_nodes_many.return_value = {source: 3 for source in scopes}
        store.search_nodes_by_embedding.return_value = []
        store.seed_nodes_from_facts.return_value = []
        mock_store_cls.return_value = store
        rag = _graph(list(scopes))

        def classic():
            rag._classic.last_outcome = SearchOutcome.of(rag._classic.vectorstores, [])
            return []

        rag._classic._get_data = Mock(side_effect=classic)
        with patch("docsgpt.retriever.graph_rag.filter_scope", side_effect=lambda flt, sid, caps: scopes[sid]):
            rag.search()
        return rag, store

    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=True)
    def test_a_graph_source_reports_its_documents(self, _avail, mock_store_cls, monkeypatch):
        rag, _ = self._graph_search(monkeypatch, mock_store_cls, SCOPES)

        assert rag.last_filter_documents == {"in_store": 2, "nothing": 0}
        assert rag.last_filter_too_broad == ("too_broad",)
        assert rag.last_filter_after == ("no_catalog",)

    @patch("docsgpt.retriever.graph_rag.GraphStore")
    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=True)
    def test_a_graph_source_too_broad_is_not_walked(self, _avail, mock_store_cls, monkeypatch):
        rag, store = self._graph_search(monkeypatch, mock_store_cls, {"too_broad": SCOPES["too_broad"]})

        store.search_nodes_by_embedding.assert_not_called()
        store.get_subgraph.assert_not_called()
        assert rag.last_filter_too_broad == ("too_broad",)

    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=False)
    def test_a_search_without_a_filter_clears_the_last_reports(self, _avail):
        rag = _graph(["a"])
        rag._classic._get_data = Mock(return_value=[])
        rag._classic.last_filter_documents = {"a": 3}
        rag._classic.last_filter_too_broad = ("a",)
        rag.search()
        assert rag.last_filter_documents == {"a": 3}

        rag._classic.last_filter_documents = {}
        rag._classic.last_filter_too_broad = ()
        rag.search()

        assert (rag.last_filter_documents, rag.last_filter_too_broad) == ({}, ())


@pytest.mark.unit
class TestDispatcherReports:
    def _dispatcher(self, groups):
        keys = ["classic", "hybrid"]
        sources = [
            {"id": doc_id, "retrieval": {"retriever": keys[idx]}} for idx, ids in enumerate(groups) for doc_id in ids
        ]
        active = [doc_id for ids in groups for doc_id in ids]
        dispatcher = Dispatcher(source={"question": "q", "active_docs": active}, sources=sources)
        dispatcher.document_filter = NAMED
        return dispatcher

    @staticmethod
    def _group(sources, **reports):
        retriever = MagicMock(spec=["search", "last_outcome", *reports])
        retriever.search.return_value = []
        retriever.last_outcome = SearchOutcome.of(sources, [])
        for name, value in reports.items():
            setattr(retriever, name, value)
        return retriever

    def test_every_groups_reports_are_merged(self):
        dispatcher = self._dispatcher([["a", "b"], ["c", "d"]])
        retrievers = iter([
            self._group(["a", "b"], last_filter_documents={"a": 2, "b": 0}, last_filter_too_broad=()),
            self._group(
                ["c", "d"], last_filter_documents={}, last_filter_too_broad=("c",), last_filter_after=("d",),
            ),
        ])
        dispatcher._build_group_retriever = lambda group, budget: next(retrievers)

        dispatcher.search("q")

        assert dispatcher.last_filter_documents == {"a": 2, "b": 0}
        assert dispatcher.last_filter_too_broad == ("c",)
        assert dispatcher.last_filter_after == ("d",)

    def test_a_single_group_reports_through(self):
        dispatcher = self._dispatcher([["a"]])
        retriever = self._group(["a"], last_filter_documents={"a": 0}, last_filter_too_broad=("a",))
        dispatcher._build_group_retriever = lambda group, budget: retriever

        dispatcher.search("q")

        assert (dispatcher.last_filter_documents, dispatcher.last_filter_too_broad) == ({"a": 0}, ("a",))

    def test_a_retriever_that_reports_nothing_readable_is_ignored_and_the_last_reports_cleared(self):
        dispatcher = self._dispatcher([["a"]])
        first = self._group(["a"], last_filter_documents={"a": 1}, last_filter_too_broad=("a",))
        retrievers = iter([first, MagicMock()])
        dispatcher._build_group_retriever = lambda group, budget: next(retrievers)
        dispatcher.search("q")
        assert dispatcher.last_filter_documents == {"a": 1}

        dispatcher.search("q")

        assert (dispatcher.last_filter_documents, dispatcher.last_filter_too_broad) == ({}, ())

    def test_the_groups_retriever_gets_the_filter(self):
        dispatcher = self._dispatcher([["a"]])
        with patch("docsgpt.retriever.dispatcher.RetrieverCreator.create_retriever") as create:
            retriever = dispatcher._build_group_retriever(dispatcher._groups[0], 1000)
        assert create.called and retriever.document_filter is NAMED

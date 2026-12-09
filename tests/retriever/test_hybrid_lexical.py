"""The hybrid retriever with the word-rarity index: ranking, fallback, excerpts and file lists end to end."""

from unittest.mock import Mock, patch

import pytest

from docsgpt.api.answer.services.prompt_renderer import format_docs_for_prompt
from docsgpt.connectors.attribution import ConnectorLabelCache, client_sources
from docsgpt.retriever import hybrid_rag
from docsgpt.retriever.classic_rag import ClassicRAG
from docsgpt.retriever.dispatcher import Dispatcher
from docsgpt.retriever.excerpts import Excerpt
from docsgpt.retriever.hybrid_rag import HybridRetriever
from docsgpt.retriever.labels import chunk_key, is_file_list
from docsgpt.storage.db.source_config import RetrievalConfig
from tests.retriever.lexical_fakes import FakeLexicalStore, chunk
from tests.retriever.test_excerpts import _table_report

pytestmark = pytest.mark.unit

SOURCE = "22222222-2222-2222-2222-222222222222"
QUESTION = "Which CPU is used in MODEL1X?"


@pytest.fixture(autouse=True)
def _no_db(monkeypatch, mock_llm):
    monkeypatch.setattr("docsgpt.retriever.classic_rag.LLMCreator.create_llm", Mock(return_value=mock_llm))
    monkeypatch.setattr(ConnectorLabelCache, "prefetch", lambda self, ids: None)
    monkeypatch.setattr(ConnectorLabelCache, "for_source", lambda self, source_id, metadata: {})


def _corpus():
    report = [
        chunk(row["text"], "d1", "Satatya_MODEL1X_IK10_Report", ordinal=i)
        for i, row in enumerate(_table_report(rows=80))
    ]
    others = [
        chunk(
            f"MODEL{n}X general product overview, housing and installation guide", f"o{n}", f"Satatya_MODEL{n}X_Manual",
        )
        for n in range(2, 30)
    ]
    return report + others


def _retriever(cls=HybridRetriever, chunks=2, **attrs):
    retriever = cls(
        source={"question": QUESTION, "active_docs": [SOURCE]},
        chat_history=None,
        prompt="",
        chunks=chunks,
        doc_token_limit=50000,
        model_id="m",
        llm_name="openai",
        api_key="k",
        decoded_token={"sub": "u"},
    )
    for key, value in attrs.items():
        setattr(retriever, key, value)
    return retriever


def _search(retriever, store, question=QUESTION, catalogue=None):
    with patch("docsgpt.retriever.classic_rag.VectorCreator.create_vectorstore", return_value=store), patch(
        "docsgpt.retriever.hybrid_rag.VectorCreator.create_vectorstore", return_value=store
    ), patch.object(hybrid_rag, "catalogue_text", return_value=catalogue):
        return retriever.search(question)


class TestRanking:
    def test_a_complete_index_ranks_by_it(self):
        store = FakeLexicalStore(_corpus())
        docs = _search(_retriever(), store)
        assert "keyword" not in store.calls and "rank" in store.calls
        chunks = [doc for doc in docs if "kind" not in doc]
        assert len(chunks) == 2 and chunks[0]["title"] == "Satatya_MODEL1X_IK10_Report"

    def test_excerpts_follow_the_chunks_with_their_parent_labels(self):
        store = FakeLexicalStore(_corpus())
        parent = store.rows[1]
        seen = {}

        def fake_excerpts(store_, report, question, is_sent):
            seen["sent"] = is_sent(store.rows[0])
            seen["unsent"] = is_sent({"text": "never sent"})
            return [Excerpt("Row 27 | CPU processor SSC339G", parent, "d1", 3.0)]

        with patch.object(hybrid_rag, "excerpts_for_source", side_effect=fake_excerpts):
            docs = _search(_retriever(chunks=1), store)
        excerpt = docs[-1]
        assert excerpt["kind"] == "excerpt" and "SSC339G" in excerpt["text"]
        # The excerpt carries its parent chunk's labels, so a citation opens that chunk.
        assert excerpt["title"] == "Satatya_MODEL1X_IK10_Report"
        assert excerpt["chunk_key"] == chunk_key(parent["text"])
        assert seen == {"sent": True, "unsent": False}

    def test_a_ranked_report_whose_row_was_not_sent_gets_it_as_an_excerpt(self):
        """End to end with the real windows: the CPU row sits in a chunk the selection left out."""
        report = _table_report(rows=80)
        filler = "\n".join(f"Row {n} | General housing overview for MODEL1X | Pass" for n in range(30))
        chunks = [
            chunk(filler, "d1", "Satatya_MODEL1X_IK10_Report", ordinal=0),
            *[chunk(row["text"], "d1", "Satatya_MODEL1X_IK10_Report", ordinal=i + 1) for i, row in enumerate(report)],
        ] + _corpus()[2:]
        store = FakeLexicalStore(chunks)
        docs = _search(_retriever(chunks=1), store, "What is the MODEL1X housing overview and its CPU?")
        excerpts = [doc for doc in docs if doc.get("kind") == "excerpt"]
        assert not any("SSC339G" in doc["text"] for doc in docs if "kind" not in doc)
        assert any("SSC339G" in doc["text"] for doc in excerpts)

    def test_an_incomplete_index_ranks_as_before(self):
        store = FakeLexicalStore(_corpus(), ready=False)
        docs = _search(_retriever(), store)
        assert "keyword" in store.calls and "rank" not in store.calls
        assert not any("kind" in doc for doc in docs)

    def test_the_fallback_is_logged_once_per_source(self, caplog):
        store = FakeLexicalStore(_corpus(), ready=False)
        hybrid_rag._UNINDEXED_LOGGED.discard(SOURCE)
        with caplog.at_level("INFO", logger="docsgpt.retriever.hybrid_rag"):
            _search(_retriever(), store)
            _search(_retriever(), store)
        assert sum("word-rarity index is not complete" in record.message for record in caplog.records) == 1

    def test_a_failing_ranking_ranks_as_before(self):
        store = FakeLexicalStore(_corpus())
        store.lexical_df = Mock(side_effect=RuntimeError("boom"))
        docs = _search(_retriever(), store)
        assert "keyword" in store.calls and docs

    def test_classic_never_uses_the_index(self):
        store = FakeLexicalStore(_corpus())
        docs = _search(_retriever(ClassicRAG), store)
        assert "rank" not in store.calls and not any("kind" in doc for doc in docs)

    def test_excerpts_can_be_turned_off_per_source(self):
        store = FakeLexicalStore(_corpus())
        retriever = _retriever(source_retrievals={SOURCE: RetrievalConfig(retriever="hybrid", excerpts=False)})
        docs = _search(retriever, store)
        assert not any(doc.get("kind") == "excerpt" for doc in docs)

    def test_scores_are_fused_scores(self):
        store = FakeLexicalStore(_corpus())
        docs = _search(_retriever(include_scores=True), store)
        assert all(doc["score_kind"] == "rrf" for doc in docs)


class TestFileList:
    def test_a_list_question_gets_the_file_list_last(self):
        store = FakeLexicalStore(_corpus())
        docs = _search(_retriever(), store, "Which models have a manual?", catalogue="Files whose names match ...")
        assert is_file_list(docs[-1]) and docs[-1]["source_id"] == SOURCE

    def test_the_file_list_can_be_turned_off_per_source(self):
        store = FakeLexicalStore(_corpus())
        retriever = _retriever(source_retrievals={SOURCE: RetrievalConfig(retriever="hybrid", catalogue=False)})
        docs = _search(retriever, store, "Which models have a manual?", catalogue="Files ...")
        assert not any(is_file_list(doc) for doc in docs)

    def test_an_entry_past_the_budget_is_left_out(self):
        store = FakeLexicalStore(_corpus())
        retriever = _retriever()
        retriever.doc_token_limit = 600
        docs = _search(retriever, store, "Which models have a manual?", catalogue="word " * 2000)
        assert not any(is_file_list(doc) for doc in docs)

    def test_the_prompt_shows_it_unnumbered_after_the_documents(self):
        docs = [
            {"text": "passage", "title": "A"}, {"text": "file list", "kind": "catalogue"}, {"text": "p2", "title": "B"},
        ]
        rendered = format_docs_for_prompt(docs)
        assert '<document index="1">' in rendered and '<document index="2">' in rendered
        assert '<document index="3">' not in rendered
        assert rendered.index("<file_list>") > rendered.index('<document index="2">')

    def test_it_is_never_a_source_the_client_sees(self):
        assert client_sources([{"text": "a", "title": "A"}, {"text": "list", "kind": "catalogue"}]) == [
            {"text": "a", "title": "A"}
        ]


class TestDispatcher:
    def test_stages_pass_excerpts_and_file_lists_through(self):
        dispatcher = Dispatcher.__new__(Dispatcher)
        seen = []

        def stage(docs, context):
            seen.append([doc.get("kind") for doc in docs])
            return docs[:1]

        docs = [{"text": "a"}, {"text": "b"}, {"text": "w", "kind": "excerpt"}, {"text": "l", "kind": "catalogue"}]
        out = dispatcher._run_stages(docs, {}, [stage])
        assert seen == [[None, None]]
        assert [doc["text"] for doc in out] == ["a", "w", "l"]

    def test_every_source_config_reaches_the_retriever(self):
        config = RetrievalConfig(retriever="hybrid", excerpts=False)
        dispatcher = Dispatcher(
            source={"question": QUESTION, "active_docs": [SOURCE]},
            sources=[{"id": SOURCE, "retrieval": config}],
            model_id="m", llm_name="openai", api_key="k", decoded_token={"sub": "u"},
        )
        group = dispatcher._groups[0]
        assert group["configs"] == {SOURCE: config} and group["retrievals"] == {}
        retriever = dispatcher._build_group_retriever(group, 1000)
        assert retriever.source_retrievals == {SOURCE: config}


class TestSourceConfig:
    def test_defaults(self):
        config = RetrievalConfig()
        assert config.excerpts is True and config.catalogue is True and config.name_pattern is None

    def test_a_name_pattern_is_checked_on_write(self):
        assert RetrievalConfig(name_pattern="(?P<product>[^_]+)_").name_pattern == "(?P<product>[^_]+)_"
        assert RetrievalConfig(name_pattern="  ").name_pattern is None
        with pytest.raises(ValueError):
            RetrievalConfig(name_pattern="no groups")


class TestExtraEdges:
    def test_a_failing_excerpt_or_file_list_leaves_the_chunks(self):
        store = FakeLexicalStore(_corpus())
        with patch.object(hybrid_rag, "excerpts_for_source", side_effect=RuntimeError("boom")):
            docs = _search(_retriever(), store, "Which models have a manual?")
        assert docs and not any("kind" in doc for doc in docs)
        with patch.object(hybrid_rag, "catalogue_text", side_effect=RuntimeError("boom")), patch(
            "docsgpt.retriever.classic_rag.VectorCreator.create_vectorstore", return_value=store
        ), patch("docsgpt.retriever.hybrid_rag.VectorCreator.create_vectorstore", return_value=store):
            docs = _retriever().search("Which models have a manual?")
        assert docs and not any(doc.get("kind") == "catalogue" for doc in docs)

    def test_an_excerpt_past_the_budget_is_left_out(self):
        store = FakeLexicalStore(_corpus())
        big = Excerpt("word " * 5000, store.rows[1], "d1", 1.0)
        retriever = _retriever()
        retriever.doc_token_limit = 3000
        with patch.object(hybrid_rag, "excerpts_for_source", return_value=[big]):
            docs = _search(retriever, store)
        assert not any(doc.get("kind") == "excerpt" for doc in docs)

    def test_extras_in_a_rerank_pool_count_as_the_usual_selection(self):
        store = FakeLexicalStore(_corpus())
        parent = store.rows[1]
        retriever = _retriever(candidate_k=10, candidate_tokens=50000, include_scores=True)
        with patch.object(hybrid_rag, "excerpts_for_source", return_value=[Excerpt("CPU row", parent, "d1", 1.0)]):
            docs = _search(retriever, store)
        excerpt = [doc for doc in docs if doc.get("kind") == "excerpt"][0]
        assert excerpt["_base"] is True and excerpt["score"] is None and excerpt["score_kind"] == "rrf"



class TestReviewFixes:
    def test_a_filtered_search_gets_no_file_list(self):
        from docsgpt.retriever.filters import DocumentFilter

        store = FakeLexicalStore(_corpus())
        retriever = _retriever()
        retriever.document_filter = DocumentFilter.parse(name_contains="manual")
        with patch.object(hybrid_rag, "catalogue_text", return_value="Files ...") as listing, patch(
            "docsgpt.retriever.classic_rag.VectorCreator.create_vectorstore", return_value=store
        ), patch("docsgpt.retriever.hybrid_rag.VectorCreator.create_vectorstore", return_value=store), patch(
            "docsgpt.retriever.classic_rag.filter_scope", return_value=None
        ):
            retriever.search("Which models have a manual?")
        listing.assert_not_called()

    def test_a_chunk_only_the_rerank_pool_holds_is_not_counted_as_sent(self):
        retriever = _retriever()
        plan = {"id": SOURCE, "question": QUESTION, "lexical": object()}
        seen = {}

        def fake(store_, report, question, is_sent):
            seen["pool_only"] = is_sent({"text": "pool chunk"})
            seen["selected"] = is_sent({"text": "kept chunk"})
            return []

        docs = [{"text": "kept chunk", "_base": True}, {"text": "pool chunk", "_base": False}]
        with patch.object(hybrid_rag, "excerpts_for_source", side_effect=fake), patch(
            "docsgpt.retriever.hybrid_rag.VectorCreator.create_vectorstore"
        ), patch.object(hybrid_rag, "catalogue_text", return_value=None):
            retriever._extra_entries([plan], docs, 10000)
        assert seen == {"pool_only": False, "selected": True}


class TestDispatcherReviewFixes:
    def test_candidates_count_only_chunks(self):
        dispatcher = Dispatcher.__new__(Dispatcher)
        dispatcher.last_candidate_count = 0
        dispatcher.last_candidates = []
        dispatcher.last_top_relevance = None
        dispatcher._record_candidates = True
        dispatcher._group_stages = lambda group: []
        dispatcher._fit = lambda docs, budget: docs
        retriever = Mock(last_filter_after=(), last_filter_documents={}, last_filter_too_broad=(), search_query="q")
        docs = [{"text": "a"}, {"text": "l", "kind": "catalogue"}]
        out = dispatcher._stage_group("q", retriever, {"retriever": "hybrid"}, docs, 1000)
        assert dispatcher.last_candidate_count == 1 and len(dispatcher.last_candidates) == 1
        assert [doc["text"] for doc in out] == ["a", "l"]

    def test_scored_chunks_are_sorted_across_groups_with_extras_after(self):
        dispatcher = Dispatcher(
            source={"question": QUESTION, "active_docs": [SOURCE, "other"]},
            sources=[
                {"id": SOURCE, "retrieval": RetrievalConfig(retriever="hybrid")},
                {"id": "other", "retrieval": RetrievalConfig()},
            ],
            model_id="m", llm_name="openai", api_key="k", decoded_token={"sub": "u"},
        )
        outputs = iter([
            [{"text": "low", "relevance": 0.2}, {"text": "list", "kind": "catalogue"}],
            [{"text": "high", "relevance": 0.9}],
        ])
        dispatcher._group_outcomes = []
        with patch.object(Dispatcher, "_build_group_retriever", return_value=Mock(search=Mock(return_value=[]))), \
                patch.object(Dispatcher, "_stage_group", side_effect=lambda *a, **k: next(outputs)), \
                patch("docsgpt.retriever.dispatcher.search_outcome_of", return_value=None):
            merged = dispatcher._search_groups("q")
        assert [doc["text"] for doc in merged] == ["high", "low", "list"]


def test_an_invalid_stored_name_pattern_keeps_the_rest_of_the_config():
    from docsgpt.storage.db.source_config import SourceConfig

    config = SourceConfig.parse({"retrieval": {"retriever": "hybrid", "chunks": 12, "name_pattern": "no groups"}})
    assert config.retrieval.retriever == "hybrid" and config.retrieval.chunks == 12
    assert config.retrieval.name_pattern is None

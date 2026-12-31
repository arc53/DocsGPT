from unittest.mock import MagicMock, Mock, patch

import pytest

from docsgpt.retriever.base import BaseRetriever
from docsgpt.retriever.retriever_creator import RetrieverCreator


# ── BaseRetriever ──────────────────────────────────────────────────────────────


@pytest.mark.unit
class TestBaseRetriever:
    def test_cannot_instantiate_directly(self):
        with pytest.raises(TypeError):
            BaseRetriever()

    def test_subclass_must_implement_search(self):
        class Incomplete(BaseRetriever):
            pass

        with pytest.raises(TypeError):
            Incomplete()

    def test_concrete_subclass_works(self):
        class Concrete(BaseRetriever):
            def search(self, *args, **kwargs):
                return "ok"

        instance = Concrete()
        assert instance.search() == "ok"


# ── RetrieverCreator ───────────────────────────────────────────────────────────


@pytest.mark.unit
class TestRetrieverCreator:
    def test_create_classic(self):
        mock_cls = Mock(return_value="rag_instance")
        original = RetrieverCreator.retrievers.copy()
        RetrieverCreator.retrievers["classic"] = mock_cls
        try:
            result = RetrieverCreator.create_retriever("classic", "arg1", key="val")
            mock_cls.assert_called_once_with("arg1", key="val")
            assert result == "rag_instance"
        finally:
            RetrieverCreator.retrievers.update(original)

    def test_create_default(self):
        mock_cls = Mock(return_value="rag_instance")
        original = RetrieverCreator.retrievers.copy()
        RetrieverCreator.retrievers["default"] = mock_cls
        try:
            result = RetrieverCreator.create_retriever("default")
            mock_cls.assert_called_once_with()
            assert result == "rag_instance"
        finally:
            RetrieverCreator.retrievers.update(original)

    def test_create_none_type_uses_default(self):
        mock_cls = Mock(return_value="rag_instance")
        original = RetrieverCreator.retrievers.copy()
        RetrieverCreator.retrievers["default"] = mock_cls
        try:
            result = RetrieverCreator.create_retriever(None)
            mock_cls.assert_called_once()
            assert result == "rag_instance"
        finally:
            RetrieverCreator.retrievers.update(original)

    def test_case_insensitive(self):
        mock_cls = Mock(return_value="rag_instance")
        original = RetrieverCreator.retrievers.copy()
        RetrieverCreator.retrievers["classic"] = mock_cls
        try:
            RetrieverCreator.create_retriever("CLASSIC")
            mock_cls.assert_called_once()
        finally:
            RetrieverCreator.retrievers.update(original)

    def test_invalid_type_raises(self):
        with pytest.raises(ValueError, match="No retievers class found"):
            RetrieverCreator.create_retriever("nonexistent")


# ── ClassicRAG ─────────────────────────────────────────────────────────────────


@pytest.fixture
def _patch_llm_creator(mock_llm, monkeypatch):
    """Patch LLMCreator.create_llm to return the shared mock_llm fixture."""
    monkeypatch.setattr(
        "docsgpt.retriever.classic_rag.LLMCreator.create_llm",
        Mock(return_value=mock_llm),
    )
    return mock_llm


def _make_rag(source=None, _patch_llm_creator=None, **overrides):
    """Helper – builds a ClassicRAG with sensible defaults."""
    from docsgpt.retriever.classic_rag import ClassicRAG

    defaults = dict(
        source=source or {"question": "hello"},
        chat_history=None,
        prompt="",
        chunks=2,
        doc_token_limit=50000,
        model_id="test-model",
        user_api_key=None,
        agent_id=None,
        llm_name="openai",
        api_key="fake",
        decoded_token={"sub": "user1"},
    )
    defaults.update(overrides)
    return ClassicRAG(**defaults)


@pytest.mark.unit
class TestClassicRAGInit:
    def test_basic_init(self, _patch_llm_creator):
        rag = _make_rag()
        assert rag.original_question == "hello"
        assert rag.chunks == 2
        assert rag.vectorstores == []

    def test_request_id_and_source_stamped_on_rephrase_llm(
        self, _patch_llm_creator
    ):
        _make_rag(
            source={"question": "where?", "active_docs": ["vs1"]},
            chat_history=[{"prompt": "hi", "response": "hello"}],
            request_id="req-123",
        )
        assert _patch_llm_creator._request_id == "req-123"
        assert _patch_llm_creator._token_usage_source == "rag_condense"

    def test_active_docs_as_list(self, _patch_llm_creator):
        rag = _make_rag(source={"question": "q", "active_docs": ["a", "b"]})
        assert rag.vectorstores == ["a", "b"]

    def test_active_docs_as_string(self, _patch_llm_creator):
        rag = _make_rag(source={"question": "q", "active_docs": "single"})
        assert rag.vectorstores == ["single"]

    def test_active_docs_none(self, _patch_llm_creator):
        rag = _make_rag(source={"question": "q", "active_docs": None})
        assert rag.vectorstores == []

    def test_chunks_string_converted(self, _patch_llm_creator):
        rag = _make_rag(chunks="5")
        assert rag.chunks == 5

    def test_chunks_invalid_string_defaults(self, _patch_llm_creator):
        rag = _make_rag(chunks="abc")
        assert rag.chunks == 6

    def test_decoded_token_none(self, _patch_llm_creator):
        rag = _make_rag(decoded_token=None)
        assert rag.decoded_token is None


@pytest.mark.unit
class TestClassicRAGValidateVectorstore:
    def test_removes_empty_ids(self, _patch_llm_creator):
        rag = _make_rag(source={"question": "q", "active_docs": ["ok", "", "  ", "good"]})
        assert rag.vectorstores == ["ok", "good"]

    def test_empty_vectorstores_no_error(self, _patch_llm_creator):
        rag = _make_rag(source={"question": "q"})
        assert rag.vectorstores == []


@pytest.mark.unit
class TestClassicRAGRephraseQuery:
    def test_no_history_returns_original(self, _patch_llm_creator):
        rag = _make_rag(
            source={"question": "original", "active_docs": ["vs1"]},
            chat_history=[],
        )
        assert rag.question == "original"

    def test_no_vectorstores_returns_original(self, _patch_llm_creator):
        rag = _make_rag(
            source={"question": "original"},
            chat_history=[{"prompt": "hi", "response": "hello"}],
        )
        assert rag.question == "original"

    def test_chunks_zero_returns_original(self, _patch_llm_creator):
        rag = _make_rag(
            source={"question": "original", "active_docs": ["vs1"]},
            chat_history=[{"prompt": "hi", "response": "hello"}],
            chunks=0,
        )
        assert rag.question == "original"

    def test_rephrase_called_with_history(self, _patch_llm_creator, mock_llm):
        mock_llm.gen = Mock(return_value="rephrased question")
        rag = _make_rag(
            source={"question": "original", "active_docs": ["vs1"]},
            chat_history=[{"prompt": "hi", "response": "hello"}],
        )
        assert rag.question == "rephrased question"
        mock_llm.gen.assert_called_once()

    def test_rephrase_prompt_keeps_names_and_codes(self, _patch_llm_creator, mock_llm):
        mock_llm.gen = Mock(return_value="how do I reset the X1241241")
        _make_rag(
            source={"question": "and how do I reset it?", "active_docs": ["vs1"]},
            chat_history=[{"prompt": "How do I set up X1241241?", "response": "Like this."}],
        )
        messages = mock_llm.gen.call_args.kwargs["messages"]
        system = messages[0]["content"]
        assert "exactly as written" in system
        assert "product code" in system
        assert "put that name or code in the query" in system
        # The rule is an instruction, so it stays out of the user turn.
        assert messages[1] == {"role": "user", "content": "and how do I reset it?"}

    def test_rephrase_llm_returns_empty_falls_back(self, _patch_llm_creator, mock_llm):
        mock_llm.gen = Mock(return_value="")
        rag = _make_rag(
            source={"question": "original", "active_docs": ["vs1"]},
            chat_history=[{"prompt": "hi", "response": "hello"}],
        )
        assert rag.question == "original"

    def test_rephrase_llm_exception_falls_back(self, _patch_llm_creator, mock_llm):
        mock_llm.gen = Mock(side_effect=RuntimeError("boom"))
        rag = _make_rag(
            source={"question": "original", "active_docs": ["vs1"]},
            chat_history=[{"prompt": "hi", "response": "hello"}],
        )
        assert rag.question == "original"


@pytest.mark.unit
class TestClassicRAGLLMCreatorWiring:
    """ClassicRAG must forward model_id + model_user_id to LLMCreator so
    the registry-resolution path runs (BYOM api_key/base_url overrides
    and upstream_model_id translation). Without these the rephrase
    client dispatches the registry UUID to the plugin's default endpoint
    with the instance API key."""

    def test_passes_model_id_and_user_id_to_llmcreator(self, mock_llm, monkeypatch):
        captured = Mock(return_value=mock_llm)
        monkeypatch.setattr(
            "docsgpt.retriever.classic_rag.LLMCreator.create_llm", captured
        )

        _make_rag(
            source={"question": "where?", "active_docs": ["vs1"]},
            chat_history=[{"prompt": "hi", "response": "hello"}],
            model_id="byom-uuid",
            model_user_id="owner",
            decoded_token={"sub": "caller"},
        )

        assert captured.call_count == 1
        kwargs = captured.call_args.kwargs
        assert kwargs["model_id"] == "byom-uuid"
        assert kwargs["model_user_id"] == "owner"
        # Caller identity still flows so non-BYOM paths keep working.
        assert kwargs["decoded_token"] == {"sub": "caller"}

    def test_default_model_user_id_is_none(self, mock_llm, monkeypatch):
        captured = Mock(return_value=mock_llm)
        monkeypatch.setattr(
            "docsgpt.retriever.classic_rag.LLMCreator.create_llm", captured
        )

        _make_rag(
            source={"question": "where?", "active_docs": ["vs1"]},
            chat_history=[{"prompt": "hi", "response": "hello"}],
        )

        assert captured.call_args.kwargs["model_user_id"] is None


@pytest.mark.unit
class TestClassicRAGGetData:
    def test_chunks_zero_returns_empty(self, _patch_llm_creator):
        rag = _make_rag(chunks=0)
        assert rag._get_data() == []

    def test_no_vectorstores_returns_empty(self, _patch_llm_creator):
        rag = _make_rag(source={"question": "q"})
        assert rag._get_data() == []

    # A web ``source`` is kept only while its source shows links.
    @patch(
        "docsgpt.connectors.attribution.connector_labels_and_names", return_value=({"vs1": {"show_links": True}}, {}),
    )
    @patch("docsgpt.retriever.classic_rag.VectorCreator")
    @patch("docsgpt.retriever.classic_rag.num_tokens_from_string", return_value=10)
    def test_returns_docs_with_metadata(self, mock_tokens, mock_vc, _links, _patch_llm_creator):
        mock_docsearch = MagicMock()
        mock_doc = MagicMock()
        mock_doc.page_content = "content here"
        mock_doc.metadata = {
            "title": "path/to/Title",
            "filename": "/docs/file.txt",
            "source": "http://example.com",
        }
        mock_docsearch.search.return_value = [mock_doc]
        mock_vc.create_vectorstore.return_value = mock_docsearch

        rag = _make_rag(source={"question": "q", "active_docs": ["vs1"]})
        docs = rag._get_data()

        assert len(docs) == 1
        assert docs[0]["text"] == "content here"
        assert docs[0]["title"] == "path/to/Title"  # a title stays whole (finding 10)
        assert docs[0]["filename"] == "file.txt"
        assert docs[0]["source"] == "http://example.com"

    @patch("docsgpt.retriever.classic_rag.VectorCreator")
    @patch("docsgpt.retriever.classic_rag.num_tokens_from_string", return_value=10)
    def test_dict_style_docs(self, mock_tokens, mock_vc, _patch_llm_creator):
        mock_docsearch = MagicMock()
        mock_docsearch.search.return_value = [
            {"text": "dict content", "metadata": {"title": "Dict Title"}}
        ]
        mock_vc.create_vectorstore.return_value = mock_docsearch

        rag = _make_rag(source={"question": "q", "active_docs": ["vs1"]})
        docs = rag._get_data()

        assert len(docs) == 1
        assert docs[0]["text"] == "dict content"

    @patch("docsgpt.retriever.classic_rag.VectorCreator")
    @patch("docsgpt.retriever.classic_rag.num_tokens_from_string", return_value=100000)
    def test_token_budget_respected(self, mock_tokens, mock_vc, _patch_llm_creator):
        mock_docsearch = MagicMock()
        mock_doc = MagicMock()
        mock_doc.page_content = "big content"
        mock_doc.metadata = {"title": "t"}
        mock_docsearch.search.return_value = [mock_doc, mock_doc, mock_doc]
        mock_vc.create_vectorstore.return_value = mock_docsearch

        rag = _make_rag(
            source={"question": "q", "active_docs": ["vs1"]},
            doc_token_limit=100,
        )
        docs = rag._get_data()
        # tokens (100000) exceed budget (90), so no docs should be added
        assert len(docs) == 0

    @patch("docsgpt.retriever.classic_rag.VectorCreator")
    def test_vectorstore_error_continues(self, mock_vc, _patch_llm_creator):
        mock_vc.create_vectorstore.side_effect = RuntimeError("connection failed")

        rag = _make_rag(source={"question": "q", "active_docs": ["vs1"]})
        docs = rag._get_data()
        assert docs == []

    @patch("docsgpt.retriever.classic_rag.VectorCreator")
    @patch("docsgpt.retriever.classic_rag.num_tokens_from_string", return_value=10)
    def test_multiple_vectorstores(self, mock_tokens, mock_vc, _patch_llm_creator):
        mock_docsearch = MagicMock()
        mock_doc = MagicMock()
        mock_doc.page_content = "content"
        mock_doc.metadata = {"title": "t", "source": "s"}
        mock_docsearch.search.return_value = [mock_doc]
        mock_vc.create_vectorstore.return_value = mock_docsearch

        rag = _make_rag(source={"question": "q", "active_docs": ["vs1", "vs2"]})
        docs = rag._get_data()
        assert len(docs) == 2

    @patch("docsgpt.retriever.classic_rag.VectorCreator")
    @patch("docsgpt.retriever.classic_rag.num_tokens_from_string", return_value=10)
    def test_doc_missing_filename_uses_title(self, mock_tokens, mock_vc, _patch_llm_creator):
        mock_docsearch = MagicMock()
        mock_doc = MagicMock()
        mock_doc.page_content = "content"
        mock_doc.metadata = {"title": "MyTitle"}
        mock_docsearch.search.return_value = [mock_doc]
        mock_vc.create_vectorstore.return_value = mock_docsearch

        rag = _make_rag(source={"question": "q", "active_docs": ["vs1"]})
        docs = rag._get_data()
        assert docs[0]["filename"] == "MyTitle"

    @patch("docsgpt.retriever.classic_rag.VectorCreator")
    @patch("docsgpt.retriever.classic_rag.num_tokens_from_string", return_value=10)
    def test_non_string_title_converted(self, mock_tokens, mock_vc, _patch_llm_creator):
        mock_docsearch = MagicMock()
        mock_doc = MagicMock()
        mock_doc.page_content = "content"
        mock_doc.metadata = {"title": 42}
        mock_docsearch.search.return_value = [mock_doc]
        mock_vc.create_vectorstore.return_value = mock_docsearch

        rag = _make_rag(source={"question": "q", "active_docs": ["vs1"]})
        docs = rag._get_data()
        assert docs[0]["title"] == "42"


@pytest.mark.unit
class TestClassicRAGCountsTheKnowledgeName:
    """Each chunk's ``<knowledge>`` line is part of the document block, so it is part of the budget."""

    SOURCE = "00000000-0000-0000-0000-000000000001"

    @patch("docsgpt.retriever.classic_rag.VectorCreator")
    @patch("docsgpt.retriever.classic_rag.num_tokens_from_string", side_effect=len)
    def test_a_long_name_takes_its_share(self, _tokens, mock_vc, _patch_llm_creator):
        from docsgpt.retriever.base import quote_source_name

        name = "n" * 40
        docs_temp = []
        for i in range(5):
            doc = MagicMock()
            doc.page_content = f"chunk {i} " + "w" * 10
            doc.metadata = {"title": f"f{i}"}
            docs_temp.append(doc)
        mock_vc.create_vectorstore.return_value = MagicMock(search=MagicMock(return_value=docs_temp))

        rag = _make_rag(source={"question": "q", "active_docs": [self.SOURCE]}, chunks=5, doc_token_limit=150)
        with patch("docsgpt.connectors.attribution.connector_labels_and_names", return_value=({}, {self.SOURCE: name})):
            docs = rag._get_data()

        counted = sum(len(f"{quote_source_name(d['source_name'])}\n{d['filename']}\n{d['text']}") for d in docs)
        assert docs and counted < 135
        assert len(docs) < 5


@pytest.mark.unit
class TestClassicRAGSearch:
    @patch("docsgpt.retriever.classic_rag.VectorCreator")
    @patch("docsgpt.retriever.classic_rag.num_tokens_from_string", return_value=10)
    def test_search_with_query_override(self, mock_tokens, mock_vc, _patch_llm_creator, mock_llm):
        mock_docsearch = MagicMock()
        mock_doc = MagicMock()
        mock_doc.page_content = "result"
        mock_doc.metadata = {"title": "t"}
        mock_docsearch.search.return_value = [mock_doc]
        mock_vc.create_vectorstore.return_value = mock_docsearch
        mock_llm.gen = Mock(return_value="")

        rag = _make_rag(source={"question": "original", "active_docs": ["vs1"]})
        docs = rag.search(query="override query")
        assert rag.original_question == "override query"
        assert len(docs) == 1

    def test_search_without_query_uses_default(self, _patch_llm_creator):
        rag = _make_rag(source={"question": "q"})
        docs = rag.search()
        assert docs == []


# ── ClassicRAG per-source overrides (C1) ────────────────────────────────────────


@pytest.mark.unit
class TestClassicRAGPerSource:
    """Per-source chunks / score_threshold / rephrase_query in the loop."""

    @patch("docsgpt.retriever.classic_rag.VectorCreator")
    @patch("docsgpt.retriever.classic_rag.num_tokens_from_string", return_value=10)
    def test_per_source_chunks_changes_k(self, _tok, mock_vc, _patch_llm_creator):
        from docsgpt.storage.db.source_config import RetrievalConfig

        docsearch = MagicMock()
        doc = MagicMock()
        doc.page_content = "c"
        doc.metadata = {"title": "t"}
        docsearch.search.return_value = [doc]
        mock_vc.create_vectorstore.return_value = docsearch

        rag = _make_rag(source={"question": "q", "active_docs": ["vs1"]}, chunks=2)
        rag.per_source_retrieval = {"vs1": RetrievalConfig(chunks=6)}
        rag._get_data()
        # src_k=6 → k = max(6*2, 20) = 20 (vs default chunks_per_source=2 → 20).
        assert docsearch.search.call_args.kwargs["k"] == 20

        docsearch.search.reset_mock()
        rag.per_source_retrieval = {"vs1": RetrievalConfig(chunks=15)}
        rag._get_data()
        # src_k=15 → k = max(30, 20) = 30.
        assert docsearch.search.call_args.kwargs["k"] == 30

    @patch("docsgpt.retriever.classic_rag.VectorCreator")
    @patch("docsgpt.retriever.classic_rag.num_tokens_from_string", return_value=10)
    def test_per_source_score_threshold_passed(self, _tok, mock_vc, _patch_llm_creator):
        from docsgpt.storage.db.source_config import RetrievalConfig

        docsearch = MagicMock()
        docsearch.search.return_value = []
        mock_vc.create_vectorstore.return_value = docsearch

        rag = _make_rag(source={"question": "q", "active_docs": ["vs1"]})
        rag.per_source_retrieval = {"vs1": RetrievalConfig(score_threshold=0.7)}
        rag._get_data()
        assert docsearch.search.call_args.kwargs["score_threshold"] == 0.7

    @patch("docsgpt.retriever.classic_rag.VectorCreator")
    @patch("docsgpt.retriever.classic_rag.num_tokens_from_string", return_value=10)
    def test_default_path_omits_score_threshold(self, _tok, mock_vc, _patch_llm_creator):
        docsearch = MagicMock()
        docsearch.search.return_value = []
        mock_vc.create_vectorstore.return_value = docsearch

        rag = _make_rag(source={"question": "q", "active_docs": ["vs1"]})
        rag._get_data()
        assert "score_threshold" not in docsearch.search.call_args.kwargs

    @patch("docsgpt.retriever.classic_rag.VectorCreator")
    @patch("docsgpt.retriever.classic_rag.num_tokens_from_string", return_value=10)
    def test_rephrase_false_skips_llm_and_uses_original(
        self, _tok, mock_vc, _patch_llm_creator, mock_llm
    ):
        from docsgpt.storage.db.source_config import RetrievalConfig

        docsearch = MagicMock()
        docsearch.search.return_value = []
        mock_vc.create_vectorstore.return_value = docsearch
        mock_llm.gen = Mock(return_value="REPHRASED")

        # defer_rephrase mirrors what the Dispatcher does for per-source configs.
        rag = _make_rag(
            source={"question": "original", "active_docs": ["vs1"]},
            chat_history=[{"prompt": "hi", "response": "yo"}],
            defer_rephrase=True,
        )
        rag.per_source_retrieval = {"vs1": RetrievalConfig(rephrase_query=False)}
        rag._get_data()

        # No rephrase LLM call, and the raw original question is searched.
        mock_llm.gen.assert_not_called()
        assert docsearch.search.call_args.args[0] == "original"

    @pytest.mark.parametrize("retrieval, searched, calls", [
        ({"rephrase_query": False}, "and its weight?", 0),
        ({"rephrase_with": "previous_question"}, "What is the AB80? and its weight?", 0),
        ({"rephrase_query": False, "rephrase_with": "previous_question"}, "and its weight?", 0),
        ({}, "REPHRASED", 1),
    ])
    @patch("docsgpt.retriever.classic_rag.VectorCreator")
    @patch("docsgpt.retriever.classic_rag.num_tokens_from_string", return_value=10)
    def test_a_search_makes_the_model_call_only_for_a_source_that_wants_it(
        self, _tok, mock_vc, _patch_llm_creator, mock_llm, retrieval, searched, calls
    ):
        """``search(query)`` used to rephrase first, whatever its sources' settings said."""
        from docsgpt.storage.db.source_config import RetrievalConfig

        docsearch = MagicMock()
        docsearch.search.return_value = []
        mock_vc.create_vectorstore.return_value = docsearch
        mock_llm.gen = Mock(return_value="REPHRASED")
        rag = _make_rag(
            source={"active_docs": ["vs1"]},
            chat_history=[{"prompt": "hello", "response": "hi"}, {"prompt": " What is the AB80? ", "response": "..."}],
            defer_rephrase=True,
        )
        rag.per_source_retrieval = {"vs1": RetrievalConfig(**retrieval)}

        rag.search("and its weight?")

        assert mock_llm.gen.call_count == calls
        assert docsearch.search.call_args.args[0] == searched
        assert rag.search_query == searched

    @pytest.mark.parametrize("history", [[], None, [{"response": "no prompt"}], [{"prompt": "  "}], ["odd"]])
    def test_with_no_previous_question_the_message_is_searched_as_typed(self, _patch_llm_creator, history):
        rag = _make_rag(source={"question": "raw", "active_docs": ["a"]}, chat_history=history, defer_rephrase=True)
        assert rag._get_joined_question() == "raw"

    def test_a_long_previous_question_is_cut(self, _patch_llm_creator):
        from docsgpt.retriever.classic_rag import PREVIOUS_QUESTION_CHARS

        rag = _make_rag(
            source={"question": "raw", "active_docs": ["a"]}, chat_history=[{"prompt": "x" * 5000}],
            defer_rephrase=True,
        )
        assert rag._get_joined_question() == "x" * PREVIOUS_QUESTION_CHARS + " raw"

    @patch("docsgpt.retriever.classic_rag.VectorCreator")
    @patch("docsgpt.retriever.classic_rag.num_tokens_from_string", return_value=10)
    def test_rephrase_true_uses_rephrased(
        self, _tok, mock_vc, _patch_llm_creator, mock_llm
    ):
        from docsgpt.storage.db.source_config import RetrievalConfig

        docsearch = MagicMock()
        docsearch.search.return_value = []
        mock_vc.create_vectorstore.return_value = docsearch
        mock_llm.gen = Mock(return_value="REPHRASED")

        rag = _make_rag(
            source={"question": "original", "active_docs": ["vs1"]},
            chat_history=[{"prompt": "hi", "response": "yo"}],
            defer_rephrase=True,
        )
        rag.per_source_retrieval = {"vs1": RetrievalConfig(rephrase_query=True)}
        rag._get_data()
        assert docsearch.search.call_args.args[0] == "REPHRASED"

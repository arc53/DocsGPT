"""The automatic name lookup (D48): a question that names a document by its code searches that document too.

A product code is often only in a manual's title, file name or folder, never in
its text, so a plain search for "How do I set up X1241241?" cannot find it. The
lookup reads code-like terms from the question, finds the few documents whose
name holds one as a whole code, and puts their passages first.
"""

from __future__ import annotations

import logging
import uuid
from contextlib import contextmanager
from unittest.mock import Mock, patch

import pytest

from docsgpt.core.settings import settings
from docsgpt.retriever.classic_rag import ClassicRAG
from docsgpt.retriever.filters import DocumentFilter, name_candidates
from docsgpt.retriever.graph_rag import GraphRAGRetriever
from docsgpt.retriever.hybrid_rag import HybridRetriever
from docsgpt.retriever.name_lookup import (
    MAX_LOOKUP_TERMS,
    MAX_TERM_DOCUMENTS,
    TERM_CANDIDATES,
    code_terms,
    is_whole_code,
    lead_with_name_hits,
    named_documents,
)
from docsgpt.storage.db.document_identity import DocumentRecord, document_id
from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository

NAMED_ID = "11111111-1111-1111-1111-111111111111"


@pytest.mark.unit
class TestTerms:
    def test_a_code_is_read_without_its_punctuation(self):
        # The case is kept for the catalog, which lowers a term as the database does.
        assert code_terms("How do I set up X1241241?") == ("X1241241",)
        assert code_terms('Is ("KD-4410-B"), the right part?') == ("KD4410B",)
        assert code_terms("x-1241241 / X_1241241.") == ("x1241241",)
        assert code_terms("Was ist im ÄRA-2024 Bericht?") == ("ÄRA2024",)

    def test_years_and_voltages_are_code_like(self):
        # The rule keeps them; the whole-code check and the 5-document limit decide.
        assert code_terms("What changed in 2019?") == ("2019",)
        assert code_terms("Does it run on 230V or 24V?") == ("230V", "24V")

    def test_short_or_digitless_words_are_not(self):
        assert code_terms("version 3.5 of the pump") == ()
        assert code_terms("a1 b2 is it on?") == ()
        assert code_terms("How do I reset the pump?") == ()
        assert code_terms(None, "", 42) == ()

    def test_duplicates_count_once_and_five_terms_at_most(self):
        # In any case, as first written.
        assert code_terms("X1241241 or x-1241241 or X1241241?") == ("X1241241",)
        terms = code_terms("A100 B200 C300 D400 E500 F600")
        assert len(terms) == MAX_LOOKUP_TERMS == 5
        assert terms == ("A100", "B200", "C300", "D400", "E500")

    def test_the_search_query_and_the_question_are_both_read(self):
        assert code_terms("setting up the A100", "and the B200?") == ("A100", "B200")
        assert code_terms("A100 reset", "how do I reset a100") == ("A100",)


@pytest.mark.unit
class TestWholeCode:
    @pytest.mark.parametrize("field", [
        "X1241241.pdf", "X1241241 Manual", "X-1241241", "manuals/X1241241/setup.md", "x_1241241", "Pump (X1241241)",
    ])
    def test_a_whole_code_matches(self, field):
        assert is_whole_code("x1241241", field)
        assert is_whole_code("X1241241", field)

    @pytest.mark.parametrize("field", ["X12412410 Manual", "X1241241v2.pdf", "AX1241241", "X12412", "", None])
    def test_a_longer_or_shorter_code_does_not(self, field):
        assert not is_whole_code("x1241241", field)

    def test_a_hyphenated_code_matches_in_parts_that_follow_each_other(self):
        assert is_whole_code("kd4410b", "KD-4410-B Service Guide")
        assert is_whole_code("kd4410b", "service/KD_4410_B.PDF")
        assert is_whole_code("kd4410", "KD-4410-B")
        assert is_whole_code("4410", "KD-4410-B")
        assert not is_whole_code("d4410", "KD-4410-B")
        assert not is_whole_code("kdb", "KD-4410-B")

    def test_a_code_is_never_put_together_from_two_fields(self):
        assert not is_whole_code("setup2019", "Setup", "2019")
        assert is_whole_code("2019", "Setup", "2019 notes")


def _hit(text, source="s"):
    doc = Mock()
    doc.page_content = text
    doc.metadata = {"source": source}
    return doc


@pytest.mark.unit
class TestCombine:
    def test_name_hits_lead_up_to_half_and_the_usual_hits_follow_without_duplicates(self):
        names = [_hit(f"n{i}") for i in range(4)]
        usual = [_hit("u1"), _hit("n1"), _hit("u2")]

        combined, lead = lead_with_name_hits(names, usual, src_k=6)

        assert [doc.page_content for doc in combined] == ["n0", "n1", "n2", "u1", "u2"]
        assert lead == 3

    def test_at_least_one_name_hit_leads(self):
        combined, lead = lead_with_name_hits([_hit("n0"), _hit("n1")], [_hit("u1")], src_k=1)

        assert [doc.page_content for doc in combined] == ["n0", "u1"]
        assert lead == 1

    def test_the_same_text_from_another_document_is_no_duplicate(self):
        combined, _ = lead_with_name_hits([_hit("same", "a.md")], [_hit("same", "b.md")], src_k=4)

        assert [doc.metadata["source"] for doc in combined] == ["a.md", "b.md"]

    def test_the_same_text_of_another_document_without_a_source_is_no_duplicate(self):
        # Only a chunk added through the API can lack ``source``; its document id tells the two apart.
        first = {"text": "same", "metadata": {"doc_id": "11111111-1111-1111-1111-111111111111"}}
        second = {"text": "same", "metadata": {"doc_id": "22222222-2222-2222-2222-222222222222"}}

        combined, _ = lead_with_name_hits([first], [second, dict(first)], src_k=4)

        assert combined == [first, second]

    def test_scored_and_dict_hits_combine(self):
        names = [({"text": "n0", "metadata": {"source": "a"}}, 0.9)]
        usual = [({"text": "n0", "metadata": {"source": "a"}}, 0.5), ({"text": "u1", "metadata": {}}, 0.4)]

        combined, lead = lead_with_name_hits(names, usual, src_k=4)

        assert [(hit[0]["text"], hit[1]) for hit in combined] == [("n0", 0.9), ("u1", 0.4)]
        assert lead == 1

    def test_no_name_hits_leave_the_list_alone(self):
        usual = [_hit("u1")]
        combined, lead = lead_with_name_hits([], usual, src_k=4)
        assert combined is usual and lead == 0


# --- The catalog query ----------------------------------------------------------------------------------------


def _db(conn, calls=None):
    @contextmanager
    def _yield():
        if calls is not None:
            calls.append(1)
        yield conn

    return patch("docsgpt.storage.db.session.db_readonly", _yield)


def _source(conn, names, *, mark=None):
    """A source whose catalog holds ``names`` (``(title, filename, path)``); ``mark`` is its stamp pass's mark.

    Returns ``(source_id, [document id per name])``.
    """
    source_id = str(uuid.uuid4())
    sources = SourcesRepository(conn)
    sources.create("Manuals", source_id=source_id, user_id="u-names", type="local")
    records = [
        DocumentRecord(f"doc-{i}", path=path, filename=filename, title=title)
        for i, (title, filename, path) in enumerate(names)
    ]
    SourceDocumentsRepository(conn).upsert(source_id, records)
    if mark is not None:
        sources.set_metadata_key(source_id, "u-names", "documents_stamped", mark)
    return source_id, [str(document_id(source_id, record.doc_key)) for record in records]


COMPLETE = {"version": 2, "done": True, "legacy": 0}

MANUALS = [
    ("X1241241 Installation Manual", "doc-000123.html", "doc-000123.html"),
    (None, "X1241241.md", "X1241241.md"),
    ("Setup", "setup.md", "manuals/X1241241/setup.md"),
    ("X-1241241 Quick Start", "qs.pdf", "qs.pdf"),
    ("X12412410 Manual", "m.pdf", "m.pdf"),
    ("X1241242 Manual", "n.pdf", "n.pdf"),
    ("KD-4410-B Service Guide", "KD_4410_B.PDF", "service/KD_4410_B.PDF"),
    ("Warranty", "warranty.md", "general/warranty.md"),
]


class TestCatalog:
    def _named(self, conn, source_id, ids, *terms):
        with _db(conn):
            found = named_documents(source_id, terms)
        return sorted(ids.index(doc_id) for doc_id in found)

    def test_only_documents_named_by_the_whole_code_match(self, pg_conn):
        source_id, ids = _source(pg_conn, MANUALS, mark=COMPLETE)

        assert self._named(pg_conn, source_id, ids, "x1241241") == [0, 1, 2, 3]
        assert self._named(pg_conn, source_id, ids, "x12412410") == [4]
        assert self._named(pg_conn, source_id, ids, "kd4410b") == [6]
        assert self._named(pg_conn, source_id, ids, "x9999999") == []

    def test_every_term_is_looked_up_in_one_round_trip(self, pg_conn):
        source_id, ids = _source(pg_conn, MANUALS, mark=COMPLETE)
        calls = []
        with _db(pg_conn, calls):
            found = named_documents(source_id, ("kd4410b", "x1241242", "x9999999"))

        assert sorted(ids.index(doc_id) for doc_id in found) == [5, 6]
        assert len(calls) == 1

    def test_a_term_with_too_many_candidates_is_dropped(self, pg_conn):
        names = [(f"Pump A100 part {i}", f"p{i}.md", f"p{i}.md") for i in range(TERM_CANDIDATES + 1)]
        source_id, ids = _source(pg_conn, names + MANUALS, mark=COMPLETE)

        # 51 names hold "a100": too common, though each of them holds it as a whole code.
        assert self._named(pg_conn, source_id, ids, "a100") == []
        assert self._named(pg_conn, source_id, ids, "a100", "kd4410b") == [TERM_CANDIDATES + 1 + 6]

    def test_fifty_candidates_are_read_and_checked(self, pg_conn):
        # 50 substring matches, one of them the whole code.
        names = [(f"Part A100{i:02d}", f"p{i}.md", f"p{i}.md") for i in range(TERM_CANDIDATES - 1)]
        source_id, ids = _source(pg_conn, names + [("A100 Manual", "a.md", "a.md")], mark=COMPLETE)

        assert self._named(pg_conn, source_id, ids, "a100") == [TERM_CANDIDATES - 1]

    def test_a_term_that_names_more_than_five_documents_is_dropped(self, pg_conn):
        five = [(f"2019 Report {i}", f"r{i}.md", f"r{i}.md") for i in range(MAX_TERM_DOCUMENTS)]
        source_id, ids = _source(pg_conn, five, mark=COMPLETE)
        assert self._named(pg_conn, source_id, ids, "2019") == list(range(MAX_TERM_DOCUMENTS))

        six = five + [("Notes", "n.md", "2019/n.md")]
        source_id, ids = _source(pg_conn, six, mark=COMPLETE)
        assert self._named(pg_conn, source_id, ids, "2019") == []
        assert self._named(pg_conn, source_id, ids, "2019", "x1241241") == []

    @pytest.mark.parametrize("mark", [
        None,
        {"version": 2, "done": False, "legacy": 0},
        {"version": 2, "done": True, "legacy": 3},
        {**COMPLETE, "repair": True},
        {**COMPLETE, "writing": True},
    ])
    def test_a_catalog_that_does_not_cover_every_chunk_gives_no_lookup(self, pg_conn, mark):
        source_id, ids = _source(pg_conn, MANUALS, mark=mark)

        with _db(pg_conn):
            assert name_candidates(source_id, ("x1241241",), TERM_CANDIDATES + 1) is None
        assert self._named(pg_conn, source_id, ids, "x1241241") == []

    def test_a_failed_catalog_query_gives_no_lookup_and_is_logged(self, caplog):
        with patch("docsgpt.storage.db.session.db_readonly", side_effect=RuntimeError("down")), caplog.at_level(
            logging.WARNING, logger="docsgpt.retriever.filters",
        ):
            assert named_documents(str(uuid.uuid4()), ("x1241241",)) == frozenset()
        assert "name lookup" in caplog.text

    def test_no_term_and_a_bad_source_id_query_nothing(self):
        with patch("docsgpt.storage.db.session.db_readonly") as readonly:
            assert named_documents(str(uuid.uuid4()), ()) == frozenset()
            assert named_documents("not-a-uuid", ("x1241241",)) == frozenset()
        readonly.assert_not_called()


# --- In the retrievers ----------------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _patch_llm_creator(mock_llm, monkeypatch):
    monkeypatch.setattr("docsgpt.retriever.classic_rag.LLMCreator.create_llm", Mock(return_value=mock_llm))
    return mock_llm


def _doc(text, doc_id="22222222-2222-2222-2222-222222222222"):
    doc = Mock()
    doc.page_content = text
    doc.metadata = {"title": f"Manual of {text}", "source": f"{text}.md", "doc_id": doc_id}
    return doc


USUAL = [_doc(f"usual {i}") for i in range(6)]
NAME_HITS = [_doc(f"named {i}", NAMED_ID) for i in range(4)]


def _store(capabilities=frozenset({"filtered_search"})):
    """A store whose search returns the name hits when asked for documents, else the usual hits."""
    store = Mock()
    store._embedding = Mock(embed_query=Mock(return_value=[0.1, 0.2]))
    store.score_kind = None
    store.capabilities.return_value = set(capabilities)
    store.search.side_effect = lambda q, **kw: list(NAME_HITS if kw.get("doc_ids") else USUAL)
    store.keyword_search.side_effect = lambda q, **kw: list(NAME_HITS[:1] if kw.get("doc_ids") else USUAL[:1])
    return store


def _rag(cls=ClassicRAG, question="How do I set up X1241241?", chunks=4):
    return cls(
        source={"question": question, "active_docs": ["src"]}, chunks=chunks, model_id="test-model",
        llm_name="openai", api_key="fake", decoded_token={"sub": "user1"},
    )


@contextmanager
def _searching(store, named=frozenset({NAMED_ID})):
    with patch("docsgpt.retriever.classic_rag.VectorCreator.create_vectorstore", return_value=store), patch(
        "docsgpt.retriever.classic_rag.num_tokens_from_string", return_value=10,
    ), patch("docsgpt.retriever.classic_rag.named_documents", return_value=named) as lookup:
        yield lookup


def _texts(docs):
    return [(doc["text"], doc.get("name_match", False)) for doc in docs]


@pytest.mark.unit
class TestInTheRetriever:
    def test_the_named_documents_lead_and_are_marked(self):
        store = _store()
        with _searching(store) as lookup:
            docs = _rag().search()

        lookup.assert_called_once_with("src", ("X1241241",))
        assert _texts(docs) == [
            ("named 0", True), ("named 1", True), ("usual 0", False), ("usual 1", False),
        ]
        assert store.search.call_count == 2
        assert store.search.call_args_list[1].kwargs["doc_ids"] == {NAMED_ID}
        # The mark is on the returned doc, never on the store's own metadata.
        assert all("name_match" not in doc.metadata for doc in NAME_HITS + USUAL)
        assert all("name_match" not in doc for doc in docs[2:])

    def test_a_code_only_in_a_folder_reaches_the_prompt(self):
        # D54: the manual's title falls back to its file name, so only its path names the product.
        from docsgpt.api.answer.services.prompt_renderer import format_docs_for_prompt

        manual = Mock(page_content="Torque: 261.92 Nm", metadata={
            "doc_id": NAMED_ID, "doc_key": "manuals/TS-1653-D/setup.md", "path": "manuals/TS-1653-D/setup.md",
            "filename": "setup.md", "title": "setup.md", "source": "manuals/TS-1653-D/setup.md",
        })
        store = _store()
        store.search.side_effect = lambda q, **kw: [manual]
        with _searching(store):
            docs = _rag(question="What torque does the TS-1653-D need?").search()

        assert docs[0]["name_match"] is True
        assert '<source>"setup.md"</source>\n<path>"manuals/TS-1653-D/setup.md"</path>' in format_docs_for_prompt(docs)

    def test_a_name_hit_the_usual_search_found_is_not_repeated(self):
        store = _store()
        store.search.side_effect = lambda q, **kw: list(NAME_HITS[:1] if kw.get("doc_ids") else [NAME_HITS[0], *USUAL])
        with _searching(store):
            docs = _rag().search()

        assert _texts(docs) == [("named 0", True), ("usual 0", False), ("usual 1", False), ("usual 2", False)]

    def test_scored_hits_keep_their_scores(self):
        store = _store()
        store.search_with_scores.side_effect = lambda q, **kw: [
            (doc, 0.5) for doc in (NAME_HITS if kw.get("doc_ids") else USUAL)
        ]
        rag = _rag()
        rag.include_scores = True
        with _searching(store):
            docs = rag.search()

        assert [(doc["text"], doc["score"], doc.get("name_match", False)) for doc in docs[:3]] == [
            ("named 0", 0.5, True), ("named 1", 0.5, True), ("usual 0", 0.5, False),
        ]

    def _unchanged(self, rag, store, *, looked_up=False):
        """The search ran exactly as it does without the lookup: one store search, the usual hits."""
        with _searching(store) as lookup:
            docs = rag.search()
        assert lookup.called is looked_up
        assert store.search.call_count == 1
        assert "doc_ids" not in store.search.call_args.kwargs
        assert _texts(docs) == [(f"usual {i}", False) for i in range(4)]
        assert all("name_match" not in doc for doc in docs)

    def test_the_switch_turns_it_off(self, monkeypatch):
        monkeypatch.setattr(settings, "RETRIEVAL_NAME_LOOKUP_ENABLED", False)
        self._unchanged(_rag(), _store())

    def test_a_search_with_a_document_filter_is_left_alone(self):
        store = _store()
        store.search.side_effect = lambda q, **kw: list(USUAL)
        rag = _rag()
        rag.document_filter = DocumentFilter.parse(doc_ids=["33333333-3333-3333-3333-333333333333"])
        with _searching(store) as lookup:
            rag.search()
        lookup.assert_not_called()
        assert store.search.call_count == 1

    def test_a_store_without_filtered_search_is_left_alone(self):
        self._unchanged(_rag(), _store(capabilities=frozenset()))

    def test_a_question_without_a_code_queries_no_catalog(self):
        store = _store()
        with patch("docsgpt.storage.db.session.db_readonly") as readonly, patch(
            "docsgpt.retriever.classic_rag.VectorCreator.create_vectorstore", return_value=store,
        ):
            docs = _rag(question="How do I reset the pump?").search()
        readonly.assert_not_called()
        assert store.search.call_count == 1
        assert all("name_match" not in doc for doc in docs)

    def test_a_catalog_that_names_nothing_leaves_the_search_alone(self):
        # Also what an incomplete catalog or a failed query gives (TestCatalog).
        store = _store()
        with _searching(store, named=frozenset()):
            docs = _rag().search()
        assert store.search.call_count == 1
        assert _texts(docs) == [(f"usual {i}", False) for i in range(4)]

    def test_a_failed_catalog_query_falls_back_silently(self):
        store = _store()
        with patch("docsgpt.retriever.classic_rag.VectorCreator.create_vectorstore", return_value=store), patch(
            "docsgpt.storage.db.session.db_readonly", side_effect=RuntimeError("down"),
        ), patch("docsgpt.retriever.classic_rag.num_tokens_from_string", return_value=10):
            rag = _rag()
            docs = rag.search()
        assert _texts(docs) == [(f"usual {i}", False) for i in range(4)]
        assert rag.last_outcome.failed == ()

    def test_a_failed_name_search_falls_back_to_the_usual_hits(self):
        store = _store()

        def search(q, **kw):
            if kw.get("doc_ids"):
                raise RuntimeError("store down")
            return list(USUAL)

        store.search.side_effect = search
        with _searching(store):
            rag = _rag()
            docs = rag.search()
        assert _texts(docs) == [(f"usual {i}", False) for i in range(4)]
        assert rag.last_outcome.failed == ()

    def test_the_hybrid_retriever_goes_through_it(self):
        store = _store()
        with _searching(store) as lookup:
            docs = _rag(HybridRetriever).search()

        lookup.assert_called_once()
        assert store.keyword_search.call_args_list[1].kwargs["doc_ids"] == {NAMED_ID}
        assert [name_match for _, name_match in _texts(docs)] == [True, True, False, False]
        assert _texts(docs)[0] == ("named 0", True)

    @patch("docsgpt.retriever.graph_rag.graphrag_available", return_value=False)
    def test_the_classic_retriever_inside_graph_rag_goes_through_it(self, _avail):
        store = _store()
        rag = GraphRAGRetriever(
            source={"question": "How do I set up X1241241?", "active_docs": ["src"]}, chunks=4,
            model_id="test-model", llm_name="openai", api_key="fake", decoded_token={"sub": "user1"},
        )
        with _searching(store) as lookup:
            docs = rag.search()

        lookup.assert_called_once()
        assert _texts(docs)[:3] == [("named 0", True), ("named 1", True), ("usual 0", False)]

    def test_each_source_gets_its_own_lookup(self):
        stores = {"a": _store(), "b": _store(capabilities=frozenset())}
        rag = ClassicRAG(
            source={"question": "X1241241 setup", "active_docs": ["a", "b"]}, chunks=4, model_id="test-model",
            llm_name="openai", api_key="fake", decoded_token={"sub": "user1"},
        )
        create = "docsgpt.retriever.classic_rag.VectorCreator.create_vectorstore"
        with patch(create, side_effect=lambda _t, sid, _k: stores[sid]), patch("docsgpt.retriever.classic_rag.num_tokens_from_string", return_value=10), patch(
            "docsgpt.retriever.classic_rag.named_documents", return_value=frozenset({NAMED_ID}),
        ) as lookup:
            docs = rag.search()

        lookup.assert_called_once_with("a", ("X1241241",))
        assert _texts(docs) == [("named 0", True), ("usual 0", False), ("usual 0", False), ("usual 1", False)]


@pytest.mark.unit
class TestThroughTheDispatcher:
    def test_the_mark_survives_the_dispatcher(self):
        from docsgpt.retriever.dispatcher import Dispatcher

        store = _store()
        dispatcher = Dispatcher(
            source={"question": "How do I set up X1241241?", "active_docs": ["src"]},
            sources=[{"id": "src", "retrieval": {"retriever": "classic"}}], chunks=4, model_id="test-model",
            llm_name="openai", api_key="fake", decoded_token={"sub": "user1"},
        )
        with _searching(store):
            docs = dispatcher.search()

        assert _texts(docs)[:3] == [("named 0", True), ("named 1", True), ("usual 0", False)]


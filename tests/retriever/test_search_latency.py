"""The hybrid search's latency work, on the in-memory store: lean hits read late, reads side by side, the excerpt
read narrowed and started early. Every case checks that the answer is the one the plain path gives."""

import threading
import time
from unittest.mock import Mock, patch

import pytest

from docsgpt.retriever import excerpts as excerpts_module
from docsgpt.retriever import hybrid_rag
from docsgpt.retriever.excerpts import (
    ExcerptCandidates,
    excerpt_candidate_chunks,
    excerpts_for_source,
)
from docsgpt.retriever.hybrid_rag import HYDRATION_WINDOW, Hydration
from docsgpt.retriever.lexical_rank import Beside, LexicalReport, QueryAnalysis, rank_source
from docsgpt.vectorstore.document_class import Document, LeanDocument
from tests.retriever.lexical_fakes import FakeLexicalStore, LeanFakeLexicalStore, chunk
from tests.retriever.test_hybrid_lexical import (  # noqa: F401 - the autouse fixture
    QUESTION,
    _corpus,
    _no_db,
    _retriever,
    _search,
)

pytestmark = pytest.mark.unit


def _plain(hits):
    """Hits as comparable tuples: row id, score, text and metadata."""
    out = []
    for hit in hits:
        doc, score = hit if isinstance(hit, tuple) else (hit, None)
        out.append((doc.doc_id, score, str(doc.page_content), dict(doc.metadata)))
    return out


class TestBeside:
    def test_nothing_starts_on_a_store_without_helpers(self):
        assert Beside.start(FakeLexicalStore([chunk("a", "d")]), lambda reader: 1) is None
        store = LeanFakeLexicalStore([chunk("a", "d")], siblings=0)
        assert Beside.start(store, lambda reader: 1) is None

    def test_the_read_runs_on_a_helper_and_hands_its_connection_back_once(self):
        store = LeanFakeLexicalStore([chunk("a", "d")], siblings=1)
        seen = {}

        def read(reader):
            seen["thread"] = threading.current_thread().name
            seen["reader"] = reader
            return 42

        beside = Beside.start(store, read)
        assert beside.result_or(lambda: 0) == 42
        assert seen["reader"] is not store and seen["thread"].startswith("fake-helper")
        assert store.free == 0
        beside.close()
        beside.close()
        assert store.free == 1 and seen["reader"].closed == 1

    def test_a_failed_read_runs_again_in_line(self):
        store = LeanFakeLexicalStore([chunk("a", "d")], siblings=1)

        def broken(reader):
            raise RuntimeError("helper connection gone")

        beside = Beside.start(store, broken)
        assert beside.result_or(lambda: "in line") == "in line"
        beside.close()
        assert store.free == 1

    def test_close_waits_for_the_read_before_handing_the_connection_back(self):
        store = LeanFakeLexicalStore([chunk("a", "d")], siblings=1)
        finished = []

        def slow(reader):
            time.sleep(0.05)
            finished.append(reader.closed)
            return 1

        Beside.start(store, slow).close()
        assert finished == [0] and store.free == 1


class TestRankSource:
    def test_lean_ranking_reads_the_same_hits(self):
        plain = rank_source(FakeLexicalStore(_corpus()), QUESTION)
        lean_store = LeanFakeLexicalStore(_corpus())
        lean = rank_source(lean_store, QUESTION, lean=True)
        assert [hit[0].doc_id for hit in lean[0]] == [hit[0].doc_id for hit in plain[0]]
        assert [hit[1] for hit in lean[0]] == [hit[1] for hit in plain[0]]
        assert all(isinstance(hit[0], LeanDocument) for hit in lean[0])
        assert lean[1].ranked_documents == plain[1].ranked_documents
        assert lean[1].stage_scores == plain[1].stage_scores

    def test_without_lean_every_hit_is_read_in_full(self):
        """A caller outside the hybrid retriever gets full documents."""
        hits, _ = rank_source(LeanFakeLexicalStore(_corpus()), QUESTION)
        assert hits and not any(isinstance(hit[0], LeanDocument) for hit in hits)
        assert all(hit[0].page_content for hit in hits)

    def test_a_store_that_cant_read_by_id_is_never_asked_for_lean_hits(self):
        hits, _ = rank_source(FakeLexicalStore(_corpus()), QUESTION, lean=True)
        assert not any(isinstance(hit[0], LeanDocument) for hit in hits)

    def test_the_dense_search_and_the_vector_ranking_run_beside(self):
        store = LeanFakeLexicalStore(_corpus(), siblings=4)
        plain = rank_source(FakeLexicalStore(_corpus()), QUESTION)
        hits, _ = rank_source(store, QUESTION, lean=True)
        helpers = [name for name in store.threads if name.startswith("fake-helper")]
        # The dense search and the second stage's vector ranking, each on a helper.
        assert len(helpers) == 2 and store.taken == 2
        assert store.free == 4, "every helper connection is handed back"
        assert [hit[0].doc_id for hit in hits] == [hit[0].doc_id for hit in plain[0]]

    def test_with_no_helper_free_everything_runs_in_line(self):
        store = LeanFakeLexicalStore(_corpus(), siblings=0)
        hits, _ = rank_source(store, QUESTION, lean=True)
        assert hits and not any(name.startswith("fake-helper") for name in store.threads)

    def test_an_incomplete_index_takes_no_helper(self):
        store = LeanFakeLexicalStore(_corpus(), ready=False)
        assert rank_source(store, QUESTION, lean=True) is None
        assert store.taken == 0

    def test_the_excerpt_read_starts_once_the_documents_are_ranked(self):
        store = LeanFakeLexicalStore(_corpus(), siblings=4)
        _, report = rank_source(store, QUESTION, lean=True, prefetch_excerpts=True)
        assert isinstance(report.excerpt_prefetch, Beside)
        found = excerpts_for_source(store, report, QUESTION)
        assert report.excerpt_prefetch is None and store.free == 4
        expected = excerpts_for_source(FakeLexicalStore(_corpus()), rank_source(FakeLexicalStore(_corpus()),
                                                                                QUESTION)[1], QUESTION)
        assert [(e.text, e.document, e.score) for e in found] == [(e.text, e.document, e.score) for e in expected]


class TestHydration:
    @staticmethod
    def _hits(count, scored=True):
        hits = [LeanDocument(page_content="", metadata={"doc_id": "d"}, doc_id=str(n)) for n in range(1, count + 1)]
        return [(doc, 1.0 / n) for n, doc in enumerate(hits, 1)] if scored else hits

    @staticmethod
    def _store(count, missing=()):
        rows = {str(n): Document(page_content=f"text {n}", metadata={"doc_id": "d", "n": n}, doc_id=str(n))
                for n in range(1, count + 1) if str(n) not in set(missing)}
        store = Mock()
        store.chunks_by_ids.side_effect = lambda ids: {i: rows[i] for i in map(str, ids) if i in rows}
        return store

    def test_the_first_window_is_read_in_one_read_and_the_rest_is_left(self):
        hits = self._hits(100)
        hydration = Hydration(self._store(100), hits, HYDRATION_WINDOW, scored=True)
        hydration.read(0)
        assert hydration.batches == 1
        assert all(not isinstance(doc, LeanDocument) for doc, _ in hits[:HYDRATION_WINDOW])
        assert all(isinstance(doc, LeanDocument) for doc, _ in hits[HYDRATION_WINDOW:])
        assert hits[0][1] == 1.0, "the score stays with its hit"

    def test_a_position_past_the_window_is_read_when_asked_for(self):
        hits = self._hits(100)
        hydration = Hydration(self._store(100), hits, HYDRATION_WINDOW, scored=True)
        hydration.read(0)
        doc, _ = hydration(HYDRATION_WINDOW + 5)
        assert doc.page_content == f"text {HYDRATION_WINDOW + 6}"
        assert hydration.batches == 2
        assert hydration(HYDRATION_WINDOW + 6)[0].page_content == f"text {HYDRATION_WINDOW + 7}"
        assert hydration.batches == 2, "the second window was read in one go"

    def test_no_lazy_list_slicing_past_the_window_shows_what_is_there(self):
        """The list is a plain list: nothing reads behind indexing, so a caller sees lean hits as lean."""
        hits = self._hits(60)
        hydration = Hydration(self._store(60), hits, HYDRATION_WINDOW, scored=True)
        hydration.read(0)
        assert type(hydration.hits) is list
        assert isinstance(hits[50:][0][0], LeanDocument) and hydration.batches == 1

    def test_a_chunk_deleted_since_the_ranking_is_skipped(self):
        hits = self._hits(5, scored=False)
        store = self._store(5, missing={"3"})
        hydration = Hydration(store, hits, HYDRATION_WINDOW, scored=False)
        hydration.read(0)
        assert hydration(2) is None
        assert hydration(2) is None and store.chunks_by_ids.call_count == 1, "it is not looked for again"
        assert hydration(3).page_content == "text 4"


class TestHybridRetriever:
    def test_the_answer_is_the_plain_paths(self):
        plain = _search(_retriever(chunks=4), FakeLexicalStore(_corpus()))
        store = LeanFakeLexicalStore(_corpus())
        lean = _search(_retriever(chunks=4), store)
        assert lean == plain
        # One read of the kept hits, and every helper connection handed back.
        assert len(store.by_id_reads) == 1 and store.free == 4

    def test_more_sources_than_pool_slots_hold_one_connection_at_a_time(self, monkeypatch):
        """Each source's connection goes back once it is ranked and its first hits read, before the next one."""
        from docsgpt.core.settings import settings
        from tests.retriever.test_hybrid_lexical import SOURCE

        monkeypatch.setattr(settings, "RETRIEVAL_MAX_PARALLEL_SOURCES", 1, raising=False)
        sources = [SOURCE] + [f"3333333{n}-3333-3333-3333-333333333333" for n in range(8)]
        stores = {source: LeanFakeLexicalStore(_corpus()) for source in sources}
        LeanFakeLexicalStore.reset_pool()
        retriever = _retriever(chunks=len(sources), vectorstores=sources)
        with patch("docsgpt.retriever.classic_rag.VectorCreator.create_vectorstore",
                   side_effect=lambda name, source_id, key: stores[source_id]), \
                patch("docsgpt.retriever.hybrid_rag.VectorCreator.create_vectorstore",
                      side_effect=lambda name, source_id, key: stores[source_id]), \
                patch.object(hybrid_rag, "catalogue_text", return_value=None):
            docs = retriever.search(QUESTION)
        assert docs and retriever.last_outcome.failed == ()
        assert all(store.by_id_reads for store in stores.values()), "every source ranked and read"
        assert LeanFakeLexicalStore.peak == 1 and LeanFakeLexicalStore.in_use == 0
        assert LeanFakeLexicalStore.taken > len(sources), "several sources hand theirs back between reads"

    def test_one_source_keeps_its_connection_through_its_reads(self):
        """No other connection of the pool is taken meanwhile, so it holds one, taken once, released at the end."""
        parent = "\n".join(text for text, metadata in _corpus() if metadata["doc_id"] == "d1")
        corpus = [
            (text, {**metadata, "parent_text": parent}) if metadata["doc_id"] == "d1" else (text, metadata)
            for text, metadata in _corpus()
        ]
        store = LeanFakeLexicalStore(corpus)
        LeanFakeLexicalStore.reset_pool()
        with patch.object(hybrid_rag, "HYDRATION_WINDOW", 1):  # a second read, past the first window
            docs = _search(_retriever(chunks=3), store)
        assert docs and len(store.by_id_reads) > 1
        assert LeanFakeLexicalStore.taken == 1, "taken once, kept through the reads and the excerpts"
        assert LeanFakeLexicalStore.in_use == 0, "handed back when the retrieval ends"

    def test_the_store_is_closed_when_the_retrieval_ends(self):
        store = LeanFakeLexicalStore(_corpus())
        retriever = _retriever(chunks=2)
        _search(retriever, store)
        assert store.closed >= 1

    def test_an_excerpt_read_nobody_took_is_closed(self):
        store = LeanFakeLexicalStore(_corpus())
        # The ranking starts it; the excerpts are not computed (no room left), so the retrieval closes it.
        with patch.object(hybrid_rag, "excerpts_for_source", return_value=[]) as excerpts:
            _search(_retriever(chunks=2), store)
        assert excerpts.called and store.free == 4

    def test_the_selection_reads_past_the_first_window_when_it_gets_there(self):
        """Hits that expand to one parent window are sent once, so the selection walks past its first k."""
        parent = "\n".join(text for text, metadata in _corpus() if metadata["doc_id"] == "d1")
        corpus = [
            (text, {**metadata, "parent_text": parent}) if metadata["doc_id"] == "d1" else (text, metadata)
            for text, metadata in _corpus()
        ]
        store = LeanFakeLexicalStore(corpus)
        plain = _search(_retriever(chunks=3), FakeLexicalStore(corpus))
        with patch.object(hybrid_rag, "HYDRATION_WINDOW", 1):  # the window is then the selection's k
            docs = _search(_retriever(chunks=3), store)
        assert docs == plain
        assert len(store.by_id_reads) > 1
        assert all(len(read) <= 3 for read in store.by_id_reads[1:]), "one window at a time"

    def test_a_source_whose_later_read_fails_gives_back_what_it_took(self, monkeypatch):
        """All of a source's entries or none, as when its search fails; the other sources keep theirs."""
        from docsgpt.core.settings import settings
        from tests.retriever.test_hybrid_lexical import SOURCE

        monkeypatch.setattr(settings, "RETRIEVAL_MAX_PARALLEL_SOURCES", 1, raising=False)
        parent = "\n".join(text for text, metadata in _corpus() if metadata["doc_id"] == "d1")
        corpus = [
            (text, {**metadata, "parent_text": parent}) if metadata["doc_id"] == "d1" else (text, metadata)
            for text, metadata in _corpus()
        ]
        other = "33333333-3333-3333-3333-333333333333"
        failing, working = LeanFakeLexicalStore(corpus), LeanFakeLexicalStore(_corpus())
        reads = {"n": 0}
        original = failing.chunks_by_ids

        def second_read_fails(ids):
            reads["n"] += 1
            if reads["n"] > 1:
                raise RuntimeError("connection lost")
            return original(ids)

        failing.chunks_by_ids = second_read_fails
        stores = {SOURCE: failing, other: working}
        retriever = _retriever(chunks=6, vectorstores=[SOURCE, other])
        extras_for = []
        extra_entries = retriever._extra_entries

        def spy(plans, docs, room):
            extras_for.append([plan["id"] for plan in plans])
            return extra_entries(plans, docs, room)

        retriever._extra_entries = spy
        with patch.object(hybrid_rag, "HYDRATION_WINDOW", 1), \
                patch("docsgpt.retriever.classic_rag.VectorCreator.create_vectorstore",
                      side_effect=lambda name, source_id, key: stores[source_id]), \
                patch("docsgpt.retriever.hybrid_rag.VectorCreator.create_vectorstore",
                      side_effect=lambda name, source_id, key: stores[source_id]):
            docs = retriever.search(QUESTION)
        assert reads["n"] == 2 and retriever.last_outcome.failed == (SOURCE,)
        chunks = [doc for doc in docs if "kind" not in doc]
        assert chunks and all(doc["source_id"] == other for doc in chunks)
        # No excerpts or file list of it either, as for a source whose search failed.
        assert extras_for == [[other]]
        assert all(doc.get("source_id") == other for doc in docs)

    def test_a_failed_read_of_the_kept_hits_ranks_as_before(self):
        store = LeanFakeLexicalStore(_corpus())
        store.chunks_by_ids = Mock(side_effect=RuntimeError("db down"))
        docs = _search(_retriever(), store)
        assert "keyword" in store.calls and docs
        assert not any(doc.get("kind") == "excerpt" for doc in docs)


def _report(store, question=QUESTION):
    return rank_source(store, question)[1]


class TestExcerptCandidates:
    def test_without_a_code_only_the_first_documents_are_read(self):
        store = LeanFakeLexicalStore(_corpus())
        report = _report(store)
        report.analysis.identifiers = []
        found = excerpt_candidate_chunks(store, report)
        assert found.chosen == report.ranked_documents[:excerpts_module.EXCERPT_FILES]
        assert {chunk_["metadata"]["doc_id"] for chunk_ in found.chunks} == set(found.chosen)

    def test_with_a_code_the_documents_named_by_it(self):
        store = LeanFakeLexicalStore(_corpus())
        report = _report(store)
        assert report.analysis.identifiers
        found = excerpt_candidate_chunks(store, report)
        assert found.chosen == ["d1"]

    def test_a_document_filter_or_a_plain_store_reads_every_candidate(self):
        store = LeanFakeLexicalStore(_corpus())
        report = _report(store)
        report.doc_ids = ["d1"]
        assert excerpt_candidate_chunks(store, report).chosen is None
        report.doc_ids = None
        assert excerpt_candidate_chunks(FakeLexicalStore(_corpus()), report).chosen is None

    def test_no_document_named_by_the_code_reads_every_candidate(self):
        """Choosing by text needs every candidate's text."""
        store = LeanFakeLexicalStore(_corpus())
        report = _report(store)
        report.analysis.identifiers = ["zz9999"]
        assert excerpt_candidate_chunks(store, report).chosen is None

    def test_a_kept_document_past_the_limit_reads_every_candidate(self):
        store = LeanFakeLexicalStore(_corpus())
        report = _report(store)
        report.analysis.identifiers = []
        store.excerpt_chunks = Mock(return_value=[])
        assert excerpt_candidate_chunks(store, report).chosen is None

    def test_the_excerpts_match_the_full_read(self):
        for question in (QUESTION, "MODEL1X housing installation guide", "What is the CPU?"):
            plain_store = FakeLexicalStore(_corpus())
            plain = excerpts_for_source(plain_store, _report(plain_store, question), question)
            store = LeanFakeLexicalStore(_corpus())
            narrow = excerpts_for_source(store, _report(store, question), question)
            assert [(e.text, e.document, e.score, e.chunk["metadata"]) for e in narrow] == [
                (e.text, e.document, e.score, {k: v for k, v in e.chunk["metadata"].items() if k != "parent_text"})
                for e in plain
            ]

    def test_documents_picked_by_name_stay_picked_when_their_rows_carry_no_names(self):
        """A position-only row has no names: the pick made before the read stands, it is not made again."""
        rows = [
            chunk("Clause 4 impact energy result pass", "a", "Report_ZX81", ordinal=0),
            chunk("Housing overview", "b", "Manual_ZX81", ordinal=0),
            chunk("ZX81 appears only in this text", "c", "Unrelated", ordinal=0),
        ]
        store = LeanFakeLexicalStore(rows)
        analysis = QueryAnalysis(["zx81"], {"zx81": 2}, {"zx81": 1.0}, ["zx81"], ["zx81"], 3)
        report = LexicalReport(analysis=analysis, ranked_documents=["c", "a", "b"])
        found = excerpt_candidate_chunks(store, report)
        assert found == ExcerptCandidates(found.chunks, ["a", "b"])
        assert all(row.get("_lean") for row in found.chunks)

    def test_a_chunk_edited_after_its_text_was_read_keeps_the_offsets_of_that_text(self):
        """The text and its offsets come from one read; the later metadata read only adds names and labels."""
        from docsgpt.retriever.excerpts import _read_metadata

        store = Mock()
        # Edited since: new text (offsets cleared) and a new title.
        store.metadata_by_ids.return_value = {
            "1": {"doc_id": "d", "title": "New", "ordinal": 0},
            "2": {"doc_id": "d", "title": "New", "char_start": 3, "char_end": 9},
        }
        chunks = [
            {"doc_id": "1", "text": "impact ener", "_lean": True,
             "metadata": {"doc_id": "d", "ordinal": 0, "char_start": 0, "char_end": 11}},
            {"doc_id": "2", "text": "energy result", "_lean": True, "metadata": {"doc_id": "d", "ordinal": 1}},
        ]
        _read_metadata(store, chunks)
        assert chunks[0]["metadata"] == {"doc_id": "d", "title": "New", "ordinal": 0, "char_start": 0, "char_end": 11}
        assert chunks[1]["metadata"] == {"doc_id": "d", "title": "New"}
        assert not any(chunk.get("_lean") for chunk in chunks)

    def test_the_rows_without_metadata_get_it_where_it_is_used(self):
        store = LeanFakeLexicalStore(_corpus())
        report = _report(store)
        found = excerpts_for_source(store, report, QUESTION)
        assert found and all(not excerpt.chunk.get("_lean") for excerpt in found)
        assert all(excerpt.chunk["metadata"].get("title") for excerpt in found)

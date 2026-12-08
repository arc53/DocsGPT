"""The hybrid retriever's word-rarity ranking (``docsgpt.retriever.lexical_rank``), on an in-memory store."""

import pytest

from docsgpt.retriever import lexical_rank
from docsgpt.retriever.lexical_rank import (
    analyse_query,
    hit_document,
    idf,
    per_document_cap,
    rank_source,
    rrf,
    soft_cap,
)
from docsgpt.vectorstore.document_class import Document
from docsgpt.vectorstore.lexical import LexicalStatus
from tests.retriever.lexical_fakes import FakeLexicalStore, chunk

pytestmark = pytest.mark.unit


def _corpus():
    """Eight product reports; the code is only in the file names, the test words in the text."""
    chunks = []
    for n in range(8):
        code = f"MODEL{n}X"
        chunks += [
            chunk("General overview of the camera housing and the product test test test", f"d{n}",
                  f"Satatya_{code}_IK10_Report"),
            chunk(f"Clause 4 impact energy 20 joules result pass for sample {n}", f"d{n}",
                  f"Satatya_{code}_IK10_Report"),
            chunk(f"Ingress clause water jets result pass {n}", f"d{n}", f"Satatya_{code}_IK10_Report"),
        ]
    chunks.append(chunk("A general note about test procedures and the camera", "notes", "General notes"))
    chunks += [chunk(f"Shipping and warranty terms, part {n}", f"terms{n}", f"Terms {n}") for n in range(30)]
    return chunks


class TestAnalyseQuery:
    def test_rare_terms_select_and_common_terms_only_score(self):
        status = LexicalStatus(chunks=100, indexed=100, avg_length=10.0)
        df = {"model3x": 3, "impact": 8, "test": 60, "satatya": 90}
        analysis = analyse_query(
            "satatya MODEL3X impact test", status, lambda terms, n: {t: df.get(t, 0) for t in terms},
        )
        assert analysis.terms == ["satatya", "model3x", "impact", "test"]
        assert analysis.selective == ["model3x", "impact"]
        assert analysis.idf["model3x"] > analysis.idf["impact"] > analysis.idf["test"] > analysis.idf["satatya"]
        assert analysis.identifiers == ["model3x"]

    def test_terms_the_source_lacks_are_dropped_but_codes_are_reported(self):
        status = LexicalStatus(10, 10, 5.0)
        analysis = analyse_query("ZZZ999 impact", status, lambda terms, n: {"impact": 2})
        assert analysis.terms == ["impact"] and analysis.identifiers == ["zzz999"]

    def test_the_selection_budget_stops_at_the_first_term_past_it(self, monkeypatch):
        monkeypatch.setattr(lexical_rank, "SELECT_DF_BUDGET", 10)
        status = LexicalStatus(1000, 1000, 5.0)
        df = {"aa1": 4, "bb2": 5, "cc3": 6}
        analysis = analyse_query("aa1 bb2 cc3", status, lambda terms, n: df)
        assert analysis.selective == ["aa1", "bb2"]

    def test_no_terms_no_lookup(self):
        calls = []
        analysis = analyse_query("the of and", LexicalStatus(5, 5, 1.0), lambda t, n: calls.append(t) or {})
        assert analysis.terms == [] and calls == []

    def test_idf_never_negative(self):
        assert idf(10, 10) > 0 and idf(10, 1) > idf(10, 5)


class TestFusionAndCap:
    @staticmethod
    def _hit(row_id, doc):
        return Document(page_content=f"text {row_id}", metadata={"doc_id": doc}, doc_id=str(row_id)), 0.0

    def test_rrf_sums_ranks_and_keeps_one_copy(self):
        a, b, c = self._hit(1, "x"), self._hit(2, "y"), self._hit(3, "z")
        fused = rrf([a, b], [b, c])
        assert [doc.doc_id for doc, _ in fused] == ["2", "1", "3"]
        assert fused[0][1] == pytest.approx(1 / 61 + 1 / 60)

    def test_cap_grows_with_k(self):
        assert [per_document_cap(k) for k in (1, 4, 6, 12, 20)] == [2, 2, 3, 4, 4]

    def test_soft_cap_holds_back_then_refills(self):
        hits = [self._hit(i, "big") for i in range(1, 6)] + [self._hit(9, "small")]
        capped = soft_cap(hits, 6)
        assert [doc.doc_id for doc, _ in capped][:4] == ["1", "2", "3", "9"]
        assert [doc.doc_id for doc, _ in capped][4:] == ["4", "5"]
        assert len(capped) == len(hits)

    def test_hits_without_a_document_are_never_capped(self):
        hits = [(Document(page_content=str(i), metadata={}, doc_id=str(i)), 0.0) for i in range(5)]
        assert soft_cap(hits, 4) == hits


class TestRankSource:
    def test_an_incomplete_index_ranks_nothing(self):
        assert rank_source(FakeLexicalStore(_corpus(), ready=False), "MODEL3X impact") is None

    def test_a_code_only_in_file_names_finds_its_document_first(self):
        store = FakeLexicalStore(_corpus())
        hits, report = rank_source(store, "What is the impact energy result of MODEL3X?")
        assert hit_document(hits[0]) == "d3"
        assert "joules" in hits[0][0].page_content
        assert report.documents[0] == "d3"
        assert report.ranked_documents[0] == "d3"

    def test_entity_terms_are_the_ones_most_documents_are_named_by(self):
        store = FakeLexicalStore(_corpus())
        _, report = rank_source(store, "satatya ik10 impact energy")
        assert {"satatya", "ik10"} <= set(report.entity_terms)
        assert "impact" in report.topic_terms and "satatya" not in report.topic_terms

    def test_only_common_words_rank_by_the_vector_alone(self):
        store = FakeLexicalStore(_corpus())
        hits, report = rank_source(store, "satatya report")
        assert report.analysis.selective == [] and report.documents == []
        assert "rank" not in store.calls and hits

    def test_a_document_filter_narrows_every_list(self):
        store = FakeLexicalStore(_corpus())
        hits, report = rank_source(store, "impact energy MODEL3X", doc_ids=["d5"])
        assert {hit_document(hit) for hit in hits} == {"d5"}
        assert report.documents in ([], ["d5"])

    def test_the_shared_query_vector_is_used(self):
        store = FakeLexicalStore(_corpus())
        before = store._embedding.calls
        rank_source(store, "impact MODEL1X", query_vector=[0.0] * 64)
        assert store._embedding.calls == before

    def test_a_missing_vector_is_embedded_once(self):
        store = FakeLexicalStore(_corpus())
        before = store._embedding.calls
        rank_source(store, "impact MODEL1X")
        assert store._embedding.calls == before + 1

    def test_stage_scores_cover_the_documents_chunks(self):
        store = FakeLexicalStore(_corpus())
        _, report = rank_source(store, "impact clause MODEL2X")
        assert report.stage_scores
        assert all(isinstance(score, float) for score in report.stage_scores.values())


def test_a_hit_without_a_row_id_is_known_by_its_text():
    from docsgpt.retriever.lexical_rank import hit_id

    doc = Document(page_content="text", metadata={"source": "a.md"})
    assert hit_id((doc, 1.0)) == "a.md\x00text"



def test_in_a_small_source_a_rare_term_still_picks_its_rows():
    status = LexicalStatus(3, 3, 4.0)
    analysis = analyse_query("IK10 report", status, lambda terms, n: {"ik10": 1, "ik": 1, "10": 1, "report": 3})
    assert "ik10" in analysis.selective and "report" in analysis.selective


def test_a_joined_code_keeps_its_place_among_the_question_terms():
    from docsgpt.vectorstore.lexical import query_terms

    terms = query_terms("X-1241241 " + " ".join(f"word{n}x" for n in range(40)))
    assert terms.index("x1241241") < 4

"""The word-rarity index's tokenizer and row builder (``docsgpt.vectorstore.lexical``)."""

import pytest

from docsgpt.vectorstore import lexical
from docsgpt.vectorstore.lexical import (
    LexicalStatus,
    chunk_names,
    document_key,
    index_terms,
    is_identifier,
    lexical_table_name,
    query_terms,
    term_rows,
    tokenize,
    tsquery_literal,
)

pytestmark = pytest.mark.unit


class TestTokenize:
    def test_a_short_mixed_run_also_gives_its_parts(self):
        assert tokenize("IK10") == ["ik10", "ik", "10"]

    def test_a_long_code_stays_whole(self):
        assert tokenize("RIDR20FL28CWP") == ["ridr20fl28cwp"]

    def test_stopwords_go_and_case_folds(self):
        assert tokenize("What is the Impact of THE test") == ["impact", "test"]

    def test_a_plural_word_also_gives_its_singular(self):
        assert tokenize("reports class") == ["reports", "report", "class"]

    def test_a_code_ending_in_s_is_not_read_as_a_plural(self):
        assert tokenize("MITR80FL60CWS") == ["mitr80fl60cws"]

    def test_a_hyphen_or_dot_pair_also_gives_its_join(self):
        terms = tokenize("X-1241241 and ab2.5x")
        assert "x1241241" in terms and "x" in terms and "1241241" in terms
        assert "ab25x" in terms

    def test_a_join_needs_letters_and_digits_and_a_sane_length(self):
        assert "wellknown" not in tokenize("well-known")
        assert "abcdefghijklmnop123456789" not in tokenize("abcdefghijklmnop-123456789")

    def test_only_a_pair_of_whole_runs_is_joined(self):
        assert "bcdef12" not in tokenize("abc-def12")
        assert "abcdef12" in tokenize("abc-def12")

    def test_underscores_split_file_names(self):
        assert tokenize("Matrix_PTZ5050X_IK10_Report.pdf") == [
            "matrix", "ptz5050x", "ik10", "ik", "10", "report", "pdf",
        ]

    def test_unicode_words_are_kept(self):
        assert tokenize("Größe café") == ["grösse", "café"]

    def test_overlong_runs_and_non_text_give_nothing(self):
        assert tokenize("a" * (lexical.TERM_MAX + 1)) == []
        assert tokenize(None) == [] and tokenize(42) == []

    def test_only_the_first_characters_are_read(self):
        assert tokenize("alpha " * 10, max_chars=11) == ["alpha", "alpha"]

    def test_query_terms_are_distinct_and_ordered(self):
        assert query_terms("IK10 test and IK10 again") == ["ik10", "ik", "10", "test", "again"]


class TestIdentifiers:
    @pytest.mark.parametrize("term", ["ik10", "x1241241", "12345", "ridr20fl28cwp"])
    def test_codes(self, term):
        assert is_identifier(term)

    @pytest.mark.parametrize("term", ["10", "2024", "ik", "test", "ab1"])
    def test_not_codes(self, term):
        assert not is_identifier(term)


class TestIndexRows:
    def test_names_come_first_with_weight_a(self):
        literal, length = index_terms(
            "Impact test IK10", {"title": "PTZ5050X Report", "doc_id": "d1"},
        )
        assert literal.startswith("'ptz5050x':1A 'report':2A")
        assert "'ik10':5" in literal and length == 7

    def test_positions_and_terms_are_capped(self, monkeypatch):
        monkeypatch.setattr(lexical, "MAX_POSITIONS", 2)
        monkeypatch.setattr(lexical, "MAX_TERMS", 3)
        literal, length = index_terms("one two three four five six one one one", {})
        assert literal == "'one':1,7 'two':2 'three':3"
        assert length == 9

    def test_an_oversized_chunk_stays_far_below_the_tsvector_limit(self):
        text = " ".join(f"w{i}x" for i in range(200_000))
        literal, _ = index_terms(text, {})
        assert len(literal.encode()) < 200_000

    def test_a_chunk_with_no_terms_has_an_empty_row(self):
        assert index_terms("the of and", {}) == ("", 0)

    def test_term_rows_carry_the_document_key(self):
        rows = term_rows([(7, "alpha", {"doc_id": "doc-1"}), ("8", "beta", {"source": "a/b.md"}), (9, "x", None)])
        assert [(row[0], row[1]) for row in rows] == [(7, "doc-1"), (8, "a/b.md"), (9, "")]

    def test_names_are_read_as_the_citation_reads_them(self):
        assert chunk_names({"title": "Manual", "file_path": "folder/manual.pdf"})[0] == "Manual"
        assert chunk_names({}) == ("", "", "")

    def test_document_key_prefers_the_doc_id(self):
        assert document_key({"doc_id": "d", "source": "s"}) == "d"
        assert document_key({"doc_id": " ", "source": "s"}) == "s"
        assert document_key("nope") == ""


class TestQueryLiterals:
    def test_or_and_and(self):
        assert tsquery_literal(["ik10", "test", "ik10"]) == "'ik10' | 'test'"
        assert tsquery_literal(["a1", "b2"], "&") == "'a1' & 'b2'"

    def test_anything_but_a_run_is_dropped(self):
        assert tsquery_literal(["ok", "it's", ""]) == "'ok'"

    def test_an_unknown_operator_is_refused(self):
        with pytest.raises(ValueError):
            tsquery_literal(["a"], "!")


def test_status_is_ready_only_when_every_chunk_is_indexed():
    assert LexicalStatus(10, 10, 5.0).ready
    assert not LexicalStatus(10, 9, 5.0).ready
    assert not LexicalStatus(0, 0, 0.0).ready


def test_the_index_table_sits_beside_the_vectors_table():
    assert lexical_table_name("documents") == "documents_lexical"


class TestStoresWithoutTheIndex:
    def _store(self, chunks):
        from docsgpt.vectorstore.base import BaseVectorStore

        class Store(BaseVectorStore):
            def add_texts(self, texts, metadatas=None, *args, **kwargs):
                return []

            def _scan_chunks(self):
                return chunks

        return Store()

    def test_documents_chunks_by_scanning(self):
        chunks = [
            {"doc_id": "1", "text": "a", "metadata": {"doc_id": "d1"}},
            {"doc_id": "2", "text": "b", "metadata": {"source": "x.md"}},
            {"doc_id": "3", "text": "c", "metadata": {"doc_id": "d2"}},
        ]
        store = self._store(chunks)
        assert [c["doc_id"] for c in store.chunks_of_documents(["d1", "x.md"])] == ["1", "2"]
        assert store.chunks_of_documents([]) == []
        assert len(store.chunks_of_documents(["d1", "x.md"], limit=1)) == 1

    def test_no_index_status(self):
        with pytest.raises(NotImplementedError):
            self._store([]).lexical_status()

    def test_only_pgvector_declares_the_index(self):
        from docsgpt.vectorstore.vector_creator import VectorCreator

        assert "lexical_index" in VectorCreator.capabilities("pgvector")
        for name in ("faiss", "qdrant", "milvus", "elasticsearch", "mongodb"):
            assert "lexical_index" not in VectorCreator.capabilities(name)



def test_a_scanned_store_returns_the_lowest_ids_first():
    from docsgpt.vectorstore.base import BaseVectorStore

    class Store(BaseVectorStore):
        def add_texts(self, texts, metadatas=None, *args, **kwargs):
            return []

        def _scan_chunks(self):
            return [{"doc_id": i, "text": "", "metadata": {"doc_id": "d"}} for i in ("9", "10", "2", "abc")]

    assert [c["doc_id"] for c in Store().chunks_of_documents(["d"], limit=3)] == ["2", "9", "10"]



def test_a_scanned_store_reads_a_document_from_its_start():
    from docsgpt.vectorstore.base import BaseVectorStore

    class Store(BaseVectorStore):
        def add_texts(self, texts, metadatas=None, *args, **kwargs):
            return []

        def _scan_chunks(self):
            return [
                {"doc_id": "f3", "text": "", "metadata": {"doc_id": "d", "ordinal": 2}},
                {"doc_id": "a1", "text": "", "metadata": {"doc_id": "d", "ordinal": 0}},
                {"doc_id": "zz", "text": "", "metadata": {"doc_id": "d", "ordinal": 1}},
            ]

    assert [c["doc_id"] for c in Store().chunks_of_documents(["d"], limit=2)] == ["a1", "zz"]

"""The citation lookup: the cited document's own matches before any other document's."""

import pytest

from docsgpt.retriever.labels import chunk_key
from tests.vectorstore.test_base import _ChunkListStore
from tests.vectorstore.test_pgvector import _make_store

pytestmark = pytest.mark.unit

DOC_A = "0c6f7d4e-6b1e-5b8e-9a51-6a3e0f1d2c3a"
DOC_B = "8d2b1a90-3c4d-5e6f-8a9b-0c1d2e3f4a5b"


class TestBaseRanking:
    """The base class's scan: the cited document's matches before any other document's."""

    def test_the_cited_documents_excerpt_outranks_another_documents_key(self):
        store = _ChunkListStore([
            {"doc_id": "1", "text": "Old wording of clause 9.", "metadata": {"doc_id": DOC_B}},
            {"doc_id": "2", "text": "Old wording, now edited.", "metadata": {"doc_id": DOC_A}},
        ])
        found = store.get_chunk_by_key(chunk_key("Old wording of clause 9."), excerpt="old wording", doc_id=DOC_A)
        assert found["doc_id"] == "2"

    def test_another_documents_key_outranks_another_documents_excerpt(self):
        store = _ChunkListStore([
            {"doc_id": "1", "text": "Old wording, elsewhere.", "metadata": {"doc_id": DOC_B}},
            {"doc_id": "2", "text": "Old wording of clause 9.", "metadata": {"doc_id": DOC_B}},
        ])
        found = store.get_chunk_by_key(chunk_key("Old wording of clause 9."), excerpt="old wording", doc_id=DOC_A)
        assert found["doc_id"] == "2"

    def test_the_chunk_where_the_excerpt_sits_earliest_wins(self):
        store = _ChunkListStore([
            {"doc_id": "1", "text": "Intro. The carrier shall notify", "metadata": {"doc_id": DOC_A}},
            {"doc_id": "2", "text": "The carrier shall notify within 72 hours.", "metadata": {"doc_id": DOC_A}},
        ])
        assert store.get_chunk_by_key("0" * 32, excerpt="the carrier shall", doc_id=DOC_A)["doc_id"] == "2"


class TestPGVectorRanking:
    def test_the_cited_documents_excerpt_outranks_the_key_in_another_document(self):
        store, _, cursor, _ = _make_store(source_id="src1")
        cursor.fetchone.side_effect = [(1, "old", {"doc_id": DOC_B}), (2, "Old, edited", {"doc_id": DOC_A})]

        found = store.get_chunk_by_key("a" * 32, excerpt="Old", doc_id=DOC_A)

        assert found["doc_id"] == "2"
        sql, params = cursor.execute.call_args[0]
        assert "ORDER BY (metadata->>'doc_id' = %s) DESC NULLS LAST, strpos(lower(text), %s), id" in " ".join(
            sql.split()
        )
        assert params == ("src1", "old", DOC_A, "old")

    def test_the_key_in_another_document_outranks_another_documents_excerpt(self):
        store, _, cursor, _ = _make_store()
        cursor.fetchone.side_effect = [(1, "old", {"doc_id": DOC_B}), (3, "Old, other", {"doc_id": DOC_B})]
        assert store.get_chunk_by_key("a" * 32, excerpt="Old", doc_id=DOC_A)["doc_id"] == "1"

    def test_the_cited_documents_key_runs_one_query(self):
        store, _, cursor, _ = _make_store()
        cursor.fetchone.return_value = (1, "old", {"doc_id": DOC_A})
        assert store.get_chunk_by_key("a" * 32, excerpt="Old", doc_id=DOC_A)["doc_id"] == "1"
        assert cursor.execute.call_count == 1

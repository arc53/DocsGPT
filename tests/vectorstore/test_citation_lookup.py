"""The citation lookup: the cited document's matches first, and its check that a re-cut passage's text is unchanged."""

import pytest

from docsgpt.parser.chunking import Chunker
from docsgpt.parser.schema.base import Document
from docsgpt.retriever.labels import chunk_key
from docsgpt.vectorstore.base import cited_text_in
from tests.vectorstore.test_base import _ChunkListStore
from tests.vectorstore.test_pgvector import _make_store

pytestmark = pytest.mark.unit

DOC_A = "0c6f7d4e-6b1e-5b8e-9a51-6a3e0f1d2c3a"
DOC_B = "8d2b1a90-3c4d-5e6f-8a9b-0c1d2e3f4a5b"
BODY = " ".join(f"Clause {i}: the carrier shall deliver goods number {i} on time." for i in range(40))


def _cut(text, max_tokens=60, overlap=0):
    pieces = Chunker(max_tokens=max_tokens, min_tokens=0, chunk_overlap=overlap).chunk(
        [Document(text=text, extra_info={"source": "a.md", "doc_id": DOC_A})]
    )
    return [
        {"doc_id": str(i), "text": piece.text, "metadata": dict(piece.extra_info)} for i, piece in enumerate(pieces)
    ]


def _excerpt(text):
    return text[:100].strip()[:80].strip()


class TestCitedTextIn:
    def test_a_passage_split_across_two_new_chunks_is_found(self):
        cited = _cut(BODY)[4]["text"]
        current = _cut("A new opening line. " + BODY)
        assert chunk_key(cited) not in {chunk_key(c["text"]) for c in current}
        assert cited_text_in(chunk_key(cited), _excerpt(cited), current)

    def test_new_chunks_with_overlap_are_joined_once(self):
        cited = _cut(BODY, max_tokens=80)[3]["text"]
        current = _cut(BODY, max_tokens=50, overlap=10)
        assert cited_text_in(chunk_key(cited), _excerpt(cited), current)

    def test_a_cited_chunk_that_began_with_whitespace_is_found(self):
        cited = "\n\n" + "Clause 5: the carrier shall deliver goods number 5 on time."
        current = [{"doc_id": "1", "text": "Before." + cited + " After.", "metadata": {}}]
        assert cited_text_in(chunk_key(cited), "clause 5: the carrier", current)

    def test_a_passage_whole_in_one_chunk_without_ranges_is_found(self):
        cited = "Late pickup fees apply after 6pm."
        current = [{"doc_id": "1", "text": "Section 2. Late pickup fees apply after 6pm. Section 3.", "metadata": {}}]
        assert cited_text_in(chunk_key(cited), "Late pickup", current)

    def test_a_word_changed_past_the_excerpt_is_not_found(self):
        cited = _cut(BODY)[4]["text"]
        edited = BODY.replace(cited, cited[:-12] + "late, sorry.")
        assert not cited_text_in(chunk_key(cited), _excerpt(cited), _cut(edited))

    def test_chunks_whose_ranges_disagree_are_not_joined(self):
        # Two chunks claim adjacent ranges, but the second's text is not what follows the first.
        current = [
            {"doc_id": "1", "text": "Alpha beta ", "metadata": {"ordinal": 0, "char_start": 0, "char_end": 11}},
            {"doc_id": "2", "text": "gamma delta", "metadata": {"ordinal": 1, "char_start": 8, "char_end": 19}},
        ]
        assert not cited_text_in(chunk_key("Alpha beta gamma delta"), "Alpha", current)
        assert cited_text_in(chunk_key("Alpha beta "), "Alpha", current)

    def test_no_excerpt_or_a_bad_key_confirms_nothing(self):
        current = [{"doc_id": "1", "text": "x", "metadata": {}}]
        assert not cited_text_in(chunk_key("x"), "", current)
        assert not cited_text_in("not hex", "x", current)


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

    def test_document_chunks_are_the_chunks_with_its_id(self):
        chunks = [
            {"doc_id": "1", "text": "a", "metadata": {"doc_id": DOC_A}},
            {"doc_id": "2", "text": "b", "metadata": {"doc_id": DOC_B}},
            {"doc_id": "3", "text": "c", "metadata": {"source": "legacy.md"}},
        ]
        store = _ChunkListStore(chunks)
        assert [c["doc_id"] for c in store._document_chunks(chunks[0])] == ["1"]
        assert [c["doc_id"] for c in store._document_chunks(chunks[2])] == ["3"]
        lone = {"doc_id": "9", "text": "z", "metadata": {}}
        assert store._document_chunks(lone) == [lone]


class TestCitedTextIntact:
    """The check vouches for the chunk the lookup shows, not for another copy of its opening words."""

    # Longer than an excerpt, so an edit past it leaves the excerpt in both copies.
    OPENING = (
        "Section 4. Liability. Subject to the conditions of this agreement and the applicable convention, "
        "the carrier's liability for loss of goods is limited to "
    )

    def test_an_edited_copy_shown_is_not_vouched_for_by_an_intact_copy_elsewhere(self):
        cited = self.OPENING + "8.33 SDR per kilogram."
        intact = "Intro text here. " + cited
        edited = self.OPENING + "10 SDR per kilogram (amended)."
        store = _ChunkListStore([
            {"doc_id": "1", "text": intact, "metadata": {"doc_id": DOC_A}},
            {"doc_id": "2", "text": edited, "metadata": {"doc_id": DOC_A}},
        ])
        excerpt = _excerpt(cited)

        shown = store.get_chunk_by_key(chunk_key(cited), excerpt=excerpt, doc_id=DOC_A)

        assert shown["doc_id"] == "2"
        assert store.cited_text_intact(chunk_key(cited), excerpt, shown) is False

    def test_a_passage_split_across_two_new_chunks_is_still_vouched_for(self):
        cited = _cut(BODY)[4]["text"]
        current = _cut("A new opening line. " + BODY)
        store = _ChunkListStore(current)

        shown = store.get_chunk_by_key(chunk_key(cited), excerpt=_excerpt(cited), doc_id=DOC_A)

        assert shown["text"] != cited
        assert store.cited_text_intact(chunk_key(cited), _excerpt(cited), shown) is True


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

    def test_document_chunks_are_read_by_the_document_id(self):
        store, _, cursor, _ = _make_store(source_id="src1")
        cursor.fetchall.return_value = [(1, "a", {"doc_id": DOC_A})]

        chunks = store._document_chunks({"doc_id": "1", "text": "a", "metadata": {"doc_id": DOC_A}})

        assert chunks == [{"doc_id": "1", "text": "a", "metadata": {"doc_id": DOC_A}}]
        sql, params = cursor.execute.call_args[0]
        assert "WHERE source_id = %s AND metadata->>%s = %s" in " ".join(sql.split())
        assert params == ("src1", "doc_id", DOC_A)

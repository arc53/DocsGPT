"""Live pgvector: a search filtered to documents is the exact top k of their chunks, whatever index the source has.

A source with a partial HNSW index of its own answers a filtered search badly
through it: the index walks the source's nearest chunks and the filter keeps
the few of a small document, so the search comes back short. The filtered
search reads those documents' chunks through the document-key index instead,
and is compared here with an exact reference query on the same rows, also for
the ids the document-key index cannot find (blank, the text of a non-string
JSON value). Runs against the ephemeral pytest-postgresql cluster; skips
without pgvector.
"""

from __future__ import annotations

import json

import pytest

from docsgpt.vectorstore import pgvector as pgvector_module
from docsgpt.vectorstore.pgvector import document_key_index_name
from tests.vectorstore.test_pgvector_live_schema import (  # noqa: F401 - fixtures
    _close_pools,
    live_dsn,
    stub_embeddings,
)
from tests.vectorstore.test_pgvector_side_tables_live import (  # noqa: F401 - fixtures
    _rows,
    _run,
    redis,
    store,
)

pytestmark = [pytest.mark.integration, pytest.mark.fresh_db, pytest.mark.usefixtures("requires_pgvector")]

#: The source's documents: a large one, small ones, and the ids the document-key index cannot find.
BIG = 300


def _corpus():
    """Chunks of a large document, a small one (with an exact tie and a chunk without a vector), and documents
    whose key is their ``source``: a blank ``doc_id`` and non-string ones (a number, a boolean)."""
    texts, metas = [], []

    def add(text, meta):
        texts.append(text)
        metas.append(meta)

    for n in range(BIG):
        add(f"Big document passage {n} about energy and impact", {"doc_id": "big", "source": "big.pdf"})
    for n in range(5):
        add(f"Small document passage {n}", {"doc_id": "small", "source": "small.pdf", "parent_text": "whole"})
    add("Small document passage 0", {"doc_id": "small", "source": "small.pdf"})  # the same vector: a tie
    add("Small document, no vector", {"doc_id": "small", "source": "small.pdf", "novector": True})
    for n in range(3):
        add(f"Blank id passage {n}", {"doc_id": " ", "source": "blank.md"})
        add(f"Numeric id passage {n}", {"doc_id": 123, "source": "numeric.md"})
        add(f"String numeric id passage {n}", {"doc_id": "123", "source": "string-numeric.md"})
        add(f"Boolean id passage {n}", {"doc_id": True, "source": "boolean.md"})
        add(f"Tab id passage {n}", {"doc_id": "\t", "source": "tab.md"})
    add("No id at all", {"source": "none.md"})
    return texts, metas


@pytest.fixture
def source(store, postgresql):  # noqa: F811
    """The source, with a partial HNSW index of its own tuned so a filtered search through it comes back short,
    and another source holding the same document ids."""
    _run(postgresql, "DO $$ BEGIN EXECUTE format('ALTER DATABASE %%I SET hnsw.ef_search = 10', "
                     "current_database()); EXECUTE format('ALTER DATABASE %%I SET hnsw.iterative_scan = off', "
                     "current_database()); END $$;")
    s = store()
    s.add_texts(*_corpus())
    _run(postgresql, "UPDATE documents SET embedding = NULL WHERE source_id = %s AND metadata ? 'novector'",
         (s._source_id,))
    other = store()
    other.add_texts(*_corpus())
    _run(postgresql, f"CREATE INDEX filtered_search_hnsw ON documents USING hnsw (embedding vector_cosine_ops) "
                     f"WHERE source_id = '{s._source_id}'")
    _run(postgresql, "ANALYZE documents")
    assert _rows(postgresql, "SELECT to_regclass(%s) IS NOT NULL", (document_key_index_name(),)) == [(True,)]
    return s


def _vector(postgresql, s, text):
    """A stored chunk's vector, as a query."""
    return json.loads(_rows(postgresql, "SELECT embedding::text FROM documents WHERE source_id = %s AND text = %s "
                                        "LIMIT 1", (s._source_id, text))[0][0])


def _reference(postgresql, s, vector, k, doc_ids):
    """The exact top k by a scan of every row, no index: ``(row id, cosine similarity)``, nearest first, ties by id,
    chunks without a vector last."""
    postgresql.rollback()
    with postgresql.cursor() as cursor:
        cursor.execute("SET LOCAL enable_indexscan = off")
        cursor.execute("SET LOCAL enable_bitmapscan = off")
        cursor.execute("SELECT id, embedding <=> %s::vector FROM documents WHERE source_id = %s "
                       "AND metadata->>'doc_id' = ANY(%s) ORDER BY embedding <=> %s::vector, id LIMIT %s",
                       (str(vector), s._source_id, list(doc_ids), str(vector), k))
        rows = cursor.fetchall()
    postgresql.rollback()
    return [(str(row_id), None if distance is None else 1.0 - float(distance)) for row_id, distance in rows]


def _ann(postgresql, s, vector, k, doc_ids):
    """origin/main's first read of a filtered search, through the HNSW index as a large source's plan reads it (a
    tiny table needs the other plans priced out)."""
    sql = ("SELECT id FROM documents WHERE source_id = %s AND metadata->>'doc_id' = ANY(%s) "
           "ORDER BY embedding <=> %s::vector LIMIT %s")
    params = (s._source_id, list(doc_ids), str(vector), k)
    postgresql.rollback()
    with postgresql.cursor() as cursor:
        cursor.execute("SET LOCAL enable_seqscan = off")
        cursor.execute("SET LOCAL enable_sort = off")
        cursor.execute("EXPLAIN (FORMAT JSON) " + sql, params, prepare=False)
        assert "filtered_search_hnsw" in json.dumps(cursor.fetchall())
        cursor.execute(sql, params, prepare=False)
        rows = cursor.fetchall()
    postgresql.rollback()
    return rows


def _hits(s, vector, k, doc_ids, **kwargs):
    return [(doc.doc_id, score) for doc, score in s.search_with_scores("q", k, query_vector=vector, doc_ids=doc_ids,
                                                                        **kwargs)]


QUERIES = ("Big document passage 7 about energy and impact", "Big document passage 150 about energy and impact",
           "Small document passage 3")
FILTERS = (
    ["small"], ["big"], ["small", "big"], [" "], ["123"], ["true"], ["\t"], ["small", " ", "123", "true", "missing"],
    ["missing"],
)


class TestFilteredSearch:
    def test_the_index_comes_back_short_and_the_search_is_exact(self, source, postgresql):
        vector = _vector(postgresql, source, QUERIES[0])
        assert len(_ann(postgresql, source, vector, 10, ["small"])) < 7, "the HNSW read must under-return here"
        for k in (1, 3, 7, 10, 50):
            assert _hits(source, vector, k, ["small"]) == _reference(postgresql, source, vector, k, ["small"])

    @pytest.mark.parametrize("doc_ids", FILTERS)
    def test_every_filter_is_the_exact_reference(self, source, postgresql, doc_ids):
        for text in QUERIES:
            vector = _vector(postgresql, source, text)
            for k in (2, 7, 20):
                expected = _reference(postgresql, source, vector, k, doc_ids)
                assert _hits(source, vector, k, doc_ids) == expected
                assert _hits(source, vector, k, doc_ids, lean=True) == expected

    def test_a_tie_comes_back_by_row_id_and_a_chunk_without_a_vector_last(self, source, postgresql):
        vector = _vector(postgresql, source, "Small document passage 0")
        hits = _hits(source, vector, 20, ["small"])
        assert len(hits) == 7 and hits[0][1] == hits[1][1] and int(hits[0][0]) < int(hits[1][0])
        assert hits[-1][1] is None

    def test_lean_hits_carry_the_metadata_without_its_text(self, source, postgresql):
        vector = _vector(postgresql, source, "Small document passage 1")
        full = source.search_with_scores("q", 3, query_vector=vector, doc_ids=["small"])
        lean = source.search_with_scores("q", 3, query_vector=vector, doc_ids=["small"], lean=True)
        assert [doc.doc_id for doc, _ in lean] == [doc.doc_id for doc, _ in full]
        assert all(str(doc) == "" and "parent_text" not in doc.metadata for doc, _ in lean)
        assert any("parent_text" in doc.metadata for doc, _ in full)

    def test_the_threshold_drops_far_chunks_and_keeps_those_without_a_vector(self, source, postgresql):
        vector = _vector(postgresql, source, "Small document passage 2")
        reference = _reference(postgresql, source, vector, 20, ["small", "big"])
        threshold = reference[3][1]
        kept = [(row_id, score) for row_id, score in reference if score is None or score >= threshold]
        assert _hits(source, vector, 20, ["small", "big"], score_threshold=threshold) == kept

    def test_without_the_document_key_index_the_same_rows(self, source, postgresql):
        _run(postgresql, f"DROP INDEX {document_key_index_name()}")
        for doc_ids in FILTERS:
            vector = _vector(postgresql, source, QUERIES[2])
            assert _hits(source, vector, 7, doc_ids) == _reference(postgresql, source, vector, 7, doc_ids)

    def test_its_plan_reads_the_documents_by_key_and_never_through_the_vector_index(self, source, postgresql):
        vector = _vector(postgresql, source, QUERIES[0])
        for doc_ids, index in ((["small"], document_key_index_name()), ([" "], None)):
            sql, params = source._exact_sql(vector, 10, doc_ids)
            postgresql.rollback()
            with postgresql.cursor() as cursor:
                cursor.execute("SET LOCAL enable_seqscan = off")  # a tiny table: price the scan of it out
                cursor.execute("EXPLAIN (FORMAT JSON) " + sql, params, prepare=False)
                plan = json.dumps(cursor.fetchall())
            postgresql.rollback()
            assert "filtered_search_hnsw" not in plan and "Seq Scan" not in plan
            assert index is None or index in plan


class TestExactFallback:
    def test_a_short_unfiltered_search_is_redone_exactly_within_the_source(self, source, postgresql):
        vector = _vector(postgresql, source, QUERIES[0])
        every = [row[0] for row in _rows(postgresql, "SELECT DISTINCT metadata->>'doc_id' FROM documents "
                                                     "WHERE source_id = %s AND metadata ? 'doc_id'",
                                         (source._source_id,))]
        expected = _rows(postgresql, "SELECT count(*) FROM documents WHERE source_id = %s", (source._source_id,))[0][0]
        hits = [(doc.doc_id, score) for doc, score in source.search_with_scores("q", 400, query_vector=vector)]
        assert len(hits) == expected, "the HNSW read comes back short and the exact one has every chunk"
        # Every chunk with a doc_id, in the reference's order; the one without sorts in by its distance.
        with_id = {row_id for row_id, _ in _reference(postgresql, source, vector, 400, every)}
        assert [hit for hit in hits if hit[0] in with_id] == _reference(postgresql, source, vector, 400, every)

    def test_no_planner_setting_is_changed(self):
        import inspect

        assert "enable_bitmapscan" not in inspect.getsource(pgvector_module)
        assert "enable_indexscan" not in inspect.getsource(pgvector_module)

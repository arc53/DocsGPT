"""The source-record helpers: counts read one way, and the totals of an index."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from docsgpt.storage.db.source_record import chunk_totals, coerce_count, store_totals


@pytest.mark.parametrize(
    "value, expected",
    [(5, 5), ("12", 12), (" 7 ", 7), ("3.6", 4), (0, 0), (None, None), ("", None), ("x", None),
     (True, None), (-1, None), (float("inf"), None)],
)
def test_coerce_count(value, expected):
    assert coerce_count(value) == expected


def test_chunk_totals_count_only_chunks_with_text():
    docs = [SimpleNamespace(page_content="héllo"), SimpleNamespace(page_content="  "), "ab"]
    assert chunk_totals(docs) == {"chunk_count": 2, "byte_size": 8}


def test_store_totals_list_the_store():
    store = SimpleNamespace(get_chunks=lambda: [{"text": "abc"}, {"text": "дa"}, {"text": None}])
    assert store_totals(store) == {"chunk_count": 3, "byte_size": 6}


def test_store_totals_of_a_store_that_cannot_list_are_unknown():
    def broken():
        raise RuntimeError("down")

    assert store_totals(SimpleNamespace(get_chunks=broken)) == {"chunk_count": None, "byte_size": None}


@pytest.mark.parametrize("store_path", [
    "docsgpt.vectorstore.qdrant:QdrantStore", "docsgpt.vectorstore.milvus:MilvusStore",
])
def test_store_totals_read_a_store_through_its_raising_listing(store_path):
    """``get_chunks`` reads a store error as no chunks; the totals must not save 0 for a failed read."""
    import importlib

    module, _, name = store_path.partition(":")
    cls = getattr(importlib.import_module(module), name)
    store = object.__new__(cls)
    with patch.object(cls, "_scan_chunks", side_effect=RuntimeError("down")):
        assert store_totals(store) == {"chunk_count": None, "byte_size": None}
    with patch.object(cls, "_scan_chunks", return_value=[{"text": "abc"}, {"text": "дa"}, {"text": None}]):
        assert store_totals(store) == {"chunk_count": 3, "byte_size": 6}


def test_store_totals_on_pgvector_count_in_the_database():
    """One aggregate query instead of reading every chunk's text, which a wiki page edit would otherwise do."""
    from docsgpt.vectorstore.pgvector import PGVectorStore

    store = object.__new__(PGVectorStore)
    store._table_name, store._text_column, store._source_id = "documents", "text", "s1"
    with patch.object(PGVectorStore, "_run_statement", return_value=[(4, 120)]) as run:
        assert store_totals(store) == {"chunk_count": 4, "byte_size": 120}
    sql, params = run.call_args.args[:2]
    assert "COUNT(*)" in sql and "octet_length(text)" in sql and "source_id = %s" in sql
    assert params == ("s1",)
    with patch.object(PGVectorStore, "_run_statement", side_effect=RuntimeError("down")):
        assert store_totals(store) == {"chunk_count": None, "byte_size": None}


def test_pgvector_index_totals_query_runs_on_postgres(pg_conn):
    """The aggregate itself, on a table shaped like ``documents`` minus the vector column (no pgvector here)."""
    from docsgpt.vectorstore.pgvector import PGVectorStore

    pg_conn.exec_driver_sql("CREATE TEMP TABLE docs_totals (id serial, text text, source_id text)")
    pg_conn.exec_driver_sql(
        "INSERT INTO docs_totals (text, source_id) VALUES ('abc', 's1'), ('Grüße', 's1'), ('', 's1'), ('x', 's2')"
    )
    store = object.__new__(PGVectorStore)
    store._table_name, store._text_column = "docs_totals", "text"

    def run(sql, params, fetch=False):
        return pg_conn.exec_driver_sql(sql, params).fetchall()

    with patch.object(PGVectorStore, "_run_statement", side_effect=run):
        store._source_id = "s1"
        assert store.index_totals() == (3, 3 + len("Grüße".encode("utf-8")))
        store._source_id = "none"
        assert store.index_totals() == (0, 0)


def test_same_model_reads_aliases_and_the_legacy_default():
    from docsgpt.storage.db.source_record import same_model, source_model
    from docsgpt.vectorstore.model_registry import DEFAULT_LEGACY, MPNET

    assert same_model("custom-a", "custom-a")
    assert not same_model("custom-a", "custom-b")
    assert same_model(MPNET.name, DEFAULT_LEGACY)
    # A row without a model pre-dates the column: it is the legacy model.
    assert source_model({"model": None}) == DEFAULT_LEGACY
    assert source_model({"model": "custom-a"}) == "custom-a"


class TestOperationalState:
    def test_known_keys_are_typed_and_unknown_ones_kept(self):
        from docsgpt.storage.db.source_record import SourceOperationalState

        raw = {
            "sync_scheduled_at": "2026-12-05T00:00:00Z",
            "reingest_pending": ["a.md"],
            "rechunk_pending": True,
            "injection_review": {"allowed": ["ab" * 32]},
            "fetch_failures": {"docs/a.md": {"failures": 2, "error": "timeout", "since": "x"}},
            # A key a newer writer added, or an old row still carries.
            "per_path_counter": {"a": 1},
        }
        state = SourceOperationalState.parse(raw)
        assert state.reingest_pending == ["a.md"] and state.rechunk_pending is True
        assert state.fetch_failures["docs/a.md"]["failures"] == 2
        assert state.as_dict() == raw

    def test_a_malformed_row_still_reads(self):
        from docsgpt.storage.db.source_record import SourceOperationalState

        raw = {"rechunk_pending": "not a bool", "ocr": [1, 2], "other": 1}
        assert SourceOperationalState.parse(raw).as_dict() == raw
        assert SourceOperationalState.parse(None).as_dict() == {}
        assert SourceOperationalState.parse('{"sync_paused": {"reason": "x"}}').sync_paused == {"reason": "x"}
        assert SourceOperationalState.parse("not json").as_dict() == {}

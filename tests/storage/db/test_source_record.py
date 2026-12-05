"""The source-record helpers: counts read one way, and the totals of an index."""

from types import SimpleNamespace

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

    assert store_totals(SimpleNamespace(get_chunks=broken)) == {}

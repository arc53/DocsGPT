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

"""MilvusStore chunk deletes stay in their source, checked against a mocked client.

``test_milvus.py`` drives a real Milvus Lite, which isn't available on every
platform; these run everywhere.
"""

from unittest.mock import MagicMock

import pytest


def _store(source_id="src-A"):
    from docsgpt.vectorstore.milvus import MilvusStore

    store = MilvusStore.__new__(MilvusStore)
    store._source_id = source_id
    store._collection = "c"
    store._client = MagicMock()
    return store


@pytest.mark.unit
class TestMilvusChunkDeletesStayInTheirSource:
    def test_a_parent_clear_rewrites_metadata_in_place_without_embedding(self):
        store = _store()
        store._embeddings = MagicMock()
        store._client.query.return_value = [
            {"id": "s1", "text": "sib", "vector": [0.1, 0.2], "source_id": "src-A",
             "metadata": {"parent_text": "P", "source": "a.md", "source_id": "src-A"}},
            {"id": "s2", "text": "plain", "vector": [0.3, 0.4], "source_id": "src-A",
             "metadata": {"source": "b.md", "source_id": "src-A"}},
        ]
        store._client.upsert.return_value = {"upsert_count": 1}

        assert store.clear_parent_text(["s1", "s2", "s1"]) == [("s1", "s1")]

        store._embeddings.embed_documents.assert_not_called()
        store._client.insert.assert_not_called()
        store._client.delete.assert_not_called()
        query = store._client.query.call_args.kwargs
        assert query["filter"] == 'id in ["s1", "s2"] and source_id == "src-A"'
        assert "vector" in query["output_fields"]
        [row] = store._client.upsert.call_args.kwargs["data"]
        assert row["id"] == "s1" and row["vector"] == [0.1, 0.2] and row["text"] == "sib"
        assert row["metadata"] == {"source": "a.md", "source_id": "src-A"}

    def test_an_incomplete_parent_clear_raises(self):
        store = _store()
        store._client.query.return_value = [
            {"id": "s1", "text": "sib", "vector": [0.1], "metadata": {"parent_text": "P", "source_id": "src-A"}},
        ]
        store._client.upsert.return_value = {"upsert_count": 0}

        with pytest.raises(RuntimeError, match="incomplete"):
            store.clear_parent_text(["s1"])

    def test_a_parent_clear_with_no_ids_reads_nothing(self):
        store = _store()

        assert store.clear_parent_text([]) == []
        store._client.query.assert_not_called()

    def test_delete_chunk_is_filtered_on_the_source(self):
        store = _store()
        store._client.query.return_value = [{"id": "x1"}]

        assert store.delete_chunk("x1") is True

        delete = store._client.delete.call_args.kwargs
        assert "ids" not in delete
        assert delete["filter"] == 'id in ["x1"] and source_id == "src-A"'
        assert store._client.query.call_args.kwargs["filter"] == delete["filter"]

    def test_another_sources_chunk_is_not_deleted(self):
        store = _store()
        store._client.query.return_value = []

        assert store.delete_chunk("victim") is False
        store._client.delete.assert_not_called()

    def test_delete_chunks_counts_only_this_sources(self):
        store = _store()
        store._client.query.return_value = [{"id": "a"}]

        assert store.delete_chunks(["a", "b", "a"]) == 1

        assert store._client.delete.call_args.kwargs["filter"] == 'id in ["a"] and source_id == "src-A"'

    def test_an_id_cannot_break_out_of_the_expression(self):
        store = _store()
        store._client.query.return_value = []

        store.delete_chunk('x"] or source_id != "')

        expression = store._client.query.call_args.kwargs["filter"]
        assert expression == 'id in ["x\\"] or source_id != \\""] and source_id == "src-A"'

    def test_a_client_error_is_false(self):
        store = _store()
        store._client.query.side_effect = RuntimeError("milvus down")

        assert store.delete_chunk("x1") is False
        assert store.delete_chunks(["x1"]) == 0

    def test_update_of_another_sources_chunk_is_refused_and_leaves_nothing(self):
        store = _store()
        store._embeddings = MagicMock()
        store._embeddings.embed_documents.return_value = [[0.1, 0.2]]
        store._client.query.return_value = []

        with pytest.raises(RuntimeError, match="Failed to delete old chunk"):
            store.update_chunk("victim", "PWNED", {})

        # The chunk the update added to this source was taken out again.
        [inserted] = store._client.insert.call_args.kwargs["data"]
        assert store._client.query.call_args_list[-1].kwargs["filter"].startswith(f'id in ["{inserted["id"]}"]')


@pytest.mark.unit
class TestMilvusExpressionsAndFieldCap:
    def test_filter_escapes_backslashes_and_quotes(self):
        store = _store(source_id='a\\b"c')
        assert store._filter == 'source_id == "a\\\\b\\"c"'

    def test_text_over_the_field_cap_is_split_across_rows(self):
        from docsgpt.vectorstore.milvus import TEXT_MAX_BYTES

        store = _store()
        store._embeddings = MagicMock()
        store._embeddings.embed_documents.side_effect = lambda texts: [[0.1, 0.2] for _ in texts]
        long_text = "é" * (TEXT_MAX_BYTES // 2) + "tail" + "x" * 10

        ids = store.add_texts(["short", long_text], [{"source": "a.md"}, {"source": "b.md"}])

        rows = store._client.insert.call_args.kwargs["data"]
        assert len(ids) == len(rows) == 3
        assert [row["text"] for row in rows[1:]] == [
            "é" * (TEXT_MAX_BYTES // 2) + "t"[: TEXT_MAX_BYTES % 2],
            long_text[TEXT_MAX_BYTES // 2 + TEXT_MAX_BYTES % 2:],
        ]
        assert "".join(row["text"] for row in rows[1:]) == long_text
        assert all(len(row["text"].encode("utf-8")) <= TEXT_MAX_BYTES for row in rows)
        assert [row["metadata"]["source"] for row in rows] == ["a.md", "b.md", "b.md"]
        # Each piece is embedded on its own.
        assert store._embeddings.embed_documents.call_args.args[0] == [row["text"] for row in rows]

    def test_a_single_chunk_over_the_cap_is_refused_before_any_write(self):
        from docsgpt.vectorstore.milvus import TEXT_MAX_BYTES

        store = _store()
        store._embeddings = MagicMock()

        with pytest.raises(ValueError, match="65,535"):
            store.add_chunk("x" * (TEXT_MAX_BYTES + 1), {})

        store._embeddings.embed_documents.assert_not_called()
        store._client.insert.assert_not_called()


@pytest.mark.unit
def test_a_scan_sees_a_delete_made_just_before_it():
    """The collection's default consistency (bounded) may still list rows deleted a moment ago."""
    store = _store()
    store._client.query.return_value = []

    assert store._scan_chunks() == []

    assert store._client.query.call_args.kwargs["consistency_level"] == "Strong"


@pytest.mark.unit
class TestMilvusSplitRows:
    """A text over the ``text`` field's cap is stored as several rows (one id each)."""

    def _embedding_store(self):
        store = _store()
        store._embeddings = MagicMock()
        store._embeddings.embed_documents.side_effect = lambda texts: [[0.1, 0.2] for _ in texts]
        return store

    def test_rows_for_counts_the_rows_a_split_writes(self):
        from docsgpt.vectorstore.milvus import TEXT_MAX_BYTES

        store = self._embedding_store()
        texts = ["x" * (TEXT_MAX_BYTES * 2 + 1), "small", ""]

        assert store.rows_for(texts) == 5 == len(store.add_texts(texts, [{}, {}, {}]))
        store._client.query.return_value = [{"count(*)": 5}]
        assert store.has_expected_rows(texts)
        store._client.query.assert_called_once_with(
            collection_name="c", filter='source_id == "src-A"', output_fields=["count(*)"], consistency_level="Strong",
        )

    def test_a_sync_adds_a_split_chunk_and_the_files_after_it(self, monkeypatch):
        from docsgpt.parser import incremental
        from docsgpt.vectorstore.milvus import TEXT_MAX_BYTES

        monkeypatch.setattr(incremental, "_sleep", lambda s: None)
        store = self._embedding_store()
        chunks = [("x" * (TEXT_MAX_BYTES + 10), {"source": "a.md"}), ("small", {"source": "b.md"})]

        assert incremental.add_chunks(store, chunks, source_id="src-A", batch=1) == 2

        inserts = [call.kwargs["data"] for call in store._client.insert.call_args_list]
        assert [len(rows) for rows in inserts] == [2, 1]
        assert inserts[1][0]["text"] == "small" and inserts[1][0]["metadata"]["source"] == "b.md"

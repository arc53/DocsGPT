from unittest.mock import MagicMock, Mock, patch

import pytest


def _make_mongodb_store(source_id="test-source"):
    """Helper to create a MongoDBVectorStore with all external deps mocked."""
    with patch(
        "docsgpt.vectorstore.base.BaseVectorStore._get_embeddings"
    ) as mock_get_emb, patch(
        "docsgpt.vectorstore.mongodb.settings"
    ) as mock_settings, patch.dict(
        "sys.modules", {"pymongo": MagicMock()}
    ):
        mock_emb = Mock()
        mock_emb.embed_query = Mock(return_value=[0.1, 0.2, 0.3])
        mock_emb.embed_documents = Mock(return_value=[[0.1, 0.2, 0.3]])
        mock_get_emb.return_value = mock_emb
        mock_settings.EMBEDDINGS_NAME = "test_model"
        mock_settings.MONGO_URI = "mongodb://localhost:27017"

        from docsgpt.vectorstore.mongodb import MongoDBVectorStore

        store = MongoDBVectorStore(
            source_id=source_id,
            embeddings_key="key",
            collection="test_docs",
            database="test_db",
        )

        mock_collection = MagicMock()
        store._collection = mock_collection

        return store, mock_collection, mock_emb


@pytest.mark.unit
class TestMongoDBVectorStoreInit:
    def test_source_id_cleaned(self):
        store, _, _ = _make_mongodb_store(source_id="docsgpt/indexes/abc123/")
        assert store._source_id == "abc123"


@pytest.mark.unit
class TestMongoDBVectorStoreSearch:
    def test_search_builds_pipeline(self):
        store, mock_collection, mock_emb = _make_mongodb_store()

        doc1 = {
            "_id": "id1",
            "text": "hello world",
            "embedding": [0.1, 0.2],
            "source": "test",
        }
        mock_collection.aggregate.return_value = iter([doc1])

        results = store.search("query", k=3)

        mock_emb.embed_query.assert_called_once_with("query")
        mock_collection.aggregate.assert_called_once()
        pipeline = mock_collection.aggregate.call_args[0][0]
        assert pipeline[0]["$vectorSearch"]["limit"] == 3
        assert pipeline[0]["$vectorSearch"]["numCandidates"] == 30

        assert len(results) == 1
        assert str(results[0]) == "hello world"

    def test_score_threshold_is_not_applied(self):
        # vectorSearchScore is Atlas' own scale, (1 + cos) / 2: no cosine threshold applies to it.
        store, mock_collection, _ = _make_mongodb_store()
        mock_collection.aggregate.return_value = iter([])

        store.search("query", k=3, score_threshold=0.6)

        pipeline = mock_collection.aggregate.call_args[0][0]
        assert any("$addFields" in stage for stage in pipeline)
        assert not any("$match" in stage for stage in pipeline)

    def test_no_score_threshold_omits_match_stage(self):
        store, mock_collection, _ = _make_mongodb_store()
        mock_collection.aggregate.return_value = iter([])

        store.search("query", k=3)

        pipeline = mock_collection.aggregate.call_args[0][0]
        assert not any("$match" in stage for stage in pipeline)

    def test_score_field_stripped_from_metadata(self):
        store, mock_collection, _ = _make_mongodb_store()
        doc = {"_id": "i", "text": "t", "embedding": [0.1], "_score": 0.9, "k": "v"}
        mock_collection.aggregate.return_value = iter([doc])

        results = store.search("q", k=1, score_threshold=0.5)
        assert "_score" not in results[0].metadata
        assert results[0].metadata["k"] == "v"

    def test_search_removes_id_text_embedding_from_metadata(self):
        store, mock_collection, _ = _make_mongodb_store()

        doc = {
            "_id": "id1",
            "text": "content",
            "embedding": [0.1],
            "custom_key": "custom_val",
        }
        mock_collection.aggregate.return_value = iter([doc])

        results = store.search("q", k=1)
        metadata = results[0].metadata
        assert "_id" not in metadata
        assert "text" not in metadata
        assert "embedding" not in metadata
        assert metadata["custom_key"] == "custom_val"


@pytest.mark.unit
class TestMongoDBVectorStoreAddTexts:
    def test_add_texts_batches(self):
        store, mock_collection, mock_emb = _make_mongodb_store()
        # Generate 150 texts to trigger batching at 100
        texts = [f"text_{i}" for i in range(150)]
        metadatas = [{"i": i} for i in range(150)]
        mock_emb.embed_documents.return_value = [[0.1]] * 100  # per batch

        mock_collection.insert_many.return_value = Mock(
            inserted_ids=list(range(100))
        )

        store.add_texts(texts, metadatas)

        # Should have been called twice: batch of 100, then batch of 50
        assert mock_collection.insert_many.call_count == 2

    def test_add_texts_default_metadata(self):
        store, mock_collection, mock_emb = _make_mongodb_store()
        mock_emb.embed_documents.return_value = [[0.1]]
        mock_collection.insert_many.return_value = Mock(inserted_ids=["id1"])

        store.add_texts(["text1"])
        mock_collection.insert_many.assert_called_once()

    def test_add_texts_empty(self):
        store, mock_collection, mock_emb = _make_mongodb_store()
        mock_emb.embed_documents.return_value = []
        mock_collection.insert_many.return_value = Mock(inserted_ids=[])

        result = store.add_texts([], [])
        # _insert_texts returns [] for empty input
        assert result == []


@pytest.mark.unit
class TestMongoDBVectorStoreInsertTexts:
    def test_insert_texts_empty_returns_empty(self):
        store, _, _ = _make_mongodb_store()
        result = store._insert_texts([], [])
        assert result == []

    def test_insert_texts_builds_correct_documents(self):
        store, mock_collection, mock_emb = _make_mongodb_store()
        mock_emb.embed_documents.return_value = [[0.1, 0.2]]
        mock_collection.insert_many.return_value = Mock(inserted_ids=["id1"])

        store._insert_texts(["hello"], [{"source": "test"}])

        inserted_docs = mock_collection.insert_many.call_args[0][0]
        assert len(inserted_docs) == 1
        assert inserted_docs[0]["text"] == "hello"
        assert inserted_docs[0]["embedding"] == [0.1, 0.2]
        assert inserted_docs[0]["source"] == "test"

    def test_add_texts_stamps_its_own_source(self):
        store, mock_collection, mock_emb = _make_mongodb_store(source_id="src1")
        mock_emb.embed_documents.return_value = [[0.1, 0.2]]
        mock_collection.insert_many.return_value = Mock(inserted_ids=["id1"])

        store.add_texts(["hello"], [{"source_id": "src1", "title": "T"}])

        inserted = mock_collection.insert_many.call_args[0][0][0]
        assert inserted["source_id"] == "src1"
        assert inserted["text"] == "hello"
        assert inserted["embedding"] == [0.1, 0.2]
        assert inserted["title"] == "T"
        assert "_id" not in inserted

    def test_add_texts_refuses_another_source_id_before_embedding(self):
        from docsgpt.vectorstore.base import InvalidChunkMetadataError

        store, mock_collection, mock_emb = _make_mongodb_store(source_id="src1")

        with pytest.raises(InvalidChunkMetadataError):
            store.add_texts(["hello"], [{"source_id": "victim"}])

        mock_emb.embed_documents.assert_not_called()
        mock_collection.insert_many.assert_not_called()


@pytest.mark.unit
class TestMongoDBVectorStoreDeleteIndex:
    def test_verify_count_in_this_source(self):
        store, collection, _ = _make_mongodb_store()
        collection.count_documents.return_value = 1
        assert not store.has_expected_rows(["a", "b"])
        collection.count_documents.assert_called_once_with({"source_id": "test-source"})

    def test_delete_index_calls_delete_many(self):
        store, mock_collection, _ = _make_mongodb_store(source_id="src1")

        store.delete_index()

        mock_collection.delete_many.assert_called_once_with({"source_id": "src1"})


@pytest.mark.unit
class TestMongoDBVectorStoreGetChunks:
    def test_get_chunks(self):
        store, mock_collection, _ = _make_mongodb_store()

        docs = [
            {
                "_id": "id1",
                "text": "chunk1",
                "embedding": [0.1],
                "source_id": "src",
                "extra": "val",
            },
            {
                "_id": "id2",
                "text": "chunk2",
                "embedding": [0.2],
                "source_id": "src",
            },
        ]
        mock_collection.find.return_value = iter(docs)

        chunks = store.get_chunks()

        assert len(chunks) == 2
        assert chunks[0]["doc_id"] == "id1"
        assert chunks[0]["text"] == "chunk1"
        # source_id stays, as search returns it, so a listed chunk's metadata round-trips.
        assert chunks[0]["metadata"] == {"extra": "val", "source_id": "src"}
        assert "embedding" not in chunks[0]["metadata"]

    def test_get_chunks_lists_chunks_with_no_text(self):
        # Removing a page lists its chunks by metadata; one with no text must still be found and deleted.
        store, mock_collection, _ = _make_mongodb_store()

        docs = [
            {"_id": "id1", "text": None, "embedding": [0.1], "source_id": "src", "source": "a.md"},
            {"_id": "id2", "text": "", "embedding": [0.1], "source_id": "src", "source": "a.md"},
        ]
        mock_collection.find.return_value = iter(docs)

        chunks = store.get_chunks()
        assert [(c["doc_id"], c["text"], c["metadata"]) for c in chunks] == [
            ("id1", "", {"source_id": "src", "source": "a.md"}),
            ("id2", "", {"source_id": "src", "source": "a.md"}),
        ]

    def test_chunks_with_no_text_are_found_by_source(self):
        store, mock_collection, _ = _make_mongodb_store()
        mock_collection.find.return_value = iter(
            [{"_id": "id1", "text": "", "embedding": [0.1], "source_id": "src", "source": "a.md"}]
        )

        assert store.chunk_ids_by_source_paths(["a.md"]) == ["id1"]

    def test_get_chunks_returns_empty_on_error(self):
        store, mock_collection, _ = _make_mongodb_store()
        mock_collection.find.side_effect = Exception("connection error")

        assert store.get_chunks() == []

    def test_chunk_lookup_raises_on_error(self):
        # A citation that is only unreachable must not read as "gone".
        store, mock_collection, _ = _make_mongodb_store()
        mock_collection.find.side_effect = Exception("connection error")

        with pytest.raises(Exception, match="connection error"):
            store.get_chunk_by_key("0" * 32)


@pytest.mark.unit
class TestMongoDBVectorStoreAddChunk:
    def test_add_chunk(self):
        store, mock_collection, mock_emb = _make_mongodb_store(source_id="src1")
        mock_emb.embed_documents.return_value = [[0.1, 0.2]]
        mock_collection.insert_one.return_value = Mock(inserted_id="new_id")

        result = store.add_chunk("hello chunk", metadata={"key": "val"})

        assert result == "new_id"
        inserted = mock_collection.insert_one.call_args[0][0]
        assert inserted["text"] == "hello chunk"
        assert inserted["source_id"] == "src1"
        assert inserted["key"] == "val"

    def test_add_chunk_default_metadata(self):
        store, mock_collection, mock_emb = _make_mongodb_store()
        mock_emb.embed_documents.return_value = [[0.1]]
        mock_collection.insert_one.return_value = Mock(inserted_id="id")

        store.add_chunk("text")

        inserted = mock_collection.insert_one.call_args[0][0]
        assert "source_id" in inserted

    @pytest.mark.parametrize(
        "metadata",
        [{"source_id": "victim"}, {"_id": "forged"}, {"text": "other"}, {"embedding": [9.0]}],
    )
    def test_add_chunk_rejects_reserved_fields(self, metadata):
        # POST /api/add_chunk passes caller metadata through: it must not move the chunk to another source.
        from docsgpt.vectorstore.base import InvalidChunkMetadataError

        store, mock_collection, mock_emb = _make_mongodb_store(source_id="src1")

        with pytest.raises(InvalidChunkMetadataError):
            store.add_chunk("hello chunk", metadata={"key": "val", **metadata})

        mock_emb.embed_documents.assert_not_called()
        mock_collection.insert_one.assert_not_called()

    def test_add_chunk_accepts_its_own_source_id(self):
        # What get_chunks lists comes back through the base update (add, then delete).
        store, mock_collection, mock_emb = _make_mongodb_store(source_id="src1")
        mock_emb.embed_documents.return_value = [[0.1, 0.2]]
        mock_collection.insert_one.return_value = Mock(inserted_id="new_id")

        store.add_chunk("hello chunk", metadata={"source_id": "src1", "key": "val"})

        inserted = mock_collection.insert_one.call_args[0][0]
        assert inserted["source_id"] == "src1"
        assert inserted["key"] == "val"

    @pytest.mark.parametrize("key", ["a.b", "$where", "", "meta.$x", 3])
    def test_keys_mongo_cannot_store_are_rejected_before_any_write(self, key):
        from docsgpt.vectorstore.base import InvalidChunkMetadataError

        store, mock_collection, mock_emb = _make_mongodb_store(source_id="src1")

        with pytest.raises(InvalidChunkMetadataError) as excinfo:
            store.add_chunk("text", {"title": "T", key: 1})
        with pytest.raises(InvalidChunkMetadataError):
            store.add_texts(["a", "b"], [{"title": "T"}, {key: 1}])

        assert isinstance(excinfo.value, ValueError)
        mock_emb.embed_documents.assert_not_called()
        mock_collection.insert_one.assert_not_called()
        mock_collection.insert_many.assert_not_called()

    def test_dollar_inside_a_key_is_allowed(self):
        store, mock_collection, mock_emb = _make_mongodb_store(source_id="src1")
        mock_emb.embed_documents.return_value = [[0.4]]
        mock_collection.insert_one.return_value = Mock(inserted_id="new_id")

        store.add_chunk("text", {"price$": 1})

        assert mock_collection.insert_one.call_args[0][0]["price$"] == 1

    def test_add_chunk_raises_on_empty_embedding(self):
        store, _, mock_emb = _make_mongodb_store()
        mock_emb.embed_documents.return_value = []

        with pytest.raises(ValueError, match="Could not generate embedding"):
            store.add_chunk("text")


@pytest.mark.unit
class TestMongoDBSearchWithScores:
    def test_reports_vector_search_score(self):
        store, mock_collection, _ = _make_mongodb_store()
        mock_collection.aggregate.return_value = iter(
            [
                {
                    "_id": "id1",
                    "text": "hello",
                    "embedding": [0.1],
                    "source": "a",
                    "_score": 0.83,
                }
            ]
        )

        results = store.search_with_scores("query", k=1)

        assert store.score_kind == "native"
        assert results[0][0].page_content == "hello"
        assert results[0][1] == pytest.approx(0.83)
        # The score must not leak into metadata — it rides alongside the doc.
        assert "_score" not in results[0][0].metadata

    def test_score_is_added_even_without_a_threshold(self):
        """The $addFields stage is unconditional, so an unfiltered search still
        carries a score (the whole point of the retrieval tester)."""
        store, mock_collection, _ = _make_mongodb_store()
        mock_collection.aggregate.return_value = iter([])

        store.search_with_scores("query", k=1)

        pipeline = mock_collection.aggregate.call_args[0][0]
        assert any("$addFields" in stage for stage in pipeline)
        assert not any("$match" in stage for stage in pipeline)


def _fake_bson():
    """``bson.objectid`` stand-in: pymongo is an optional extra."""
    objectid = MagicMock()
    objectid.ObjectId = lambda value: ("oid", value)
    return {"bson": MagicMock(objectid=objectid), "bson.objectid": objectid}


@pytest.mark.unit
class TestMongoDBChunkDeletesStayInTheirSource:
    """Every source shares one collection; a store deletes only its own chunks."""

    @pytest.mark.parametrize("deleted_count, result", [(1, True), (0, False)])
    def test_delete_chunk_filters_on_the_source(self, deleted_count, result):
        store, mock_collection, _ = _make_mongodb_store(source_id="src1")
        mock_collection.delete_many.return_value = Mock(deleted_count=deleted_count)

        with patch.dict("sys.modules", _fake_bson()):
            assert store.delete_chunk("abc") is result

        mock_collection.delete_many.assert_called_once_with({"_id": {"$in": [("oid", "abc")]}, "source_id": "src1"})

    def test_delete_chunk_returns_false_on_error(self):
        store, mock_collection, _ = _make_mongodb_store()
        mock_collection.delete_many.side_effect = Exception("fail")

        with patch.dict("sys.modules", _fake_bson()):
            assert store.delete_chunk("abc") is False

    def test_delete_chunks_is_one_scoped_delete(self):
        store, mock_collection, _ = _make_mongodb_store(source_id="src1")
        mock_collection.delete_many.return_value = Mock(deleted_count=1)

        with patch.dict("sys.modules", _fake_bson()):
            assert store.delete_chunks(["abc", "def", "abc"]) == 1

        mock_collection.delete_many.assert_called_once_with(
            {"_id": {"$in": [("oid", "abc"), ("oid", "def")]}, "source_id": "src1"}
        )

    def test_delete_chunks_with_a_failing_store_counts_nothing(self):
        store, mock_collection, _ = _make_mongodb_store(source_id="src1")
        mock_collection.delete_many.side_effect = Exception("down")

        with patch.dict("sys.modules", _fake_bson()):
            assert store.delete_chunks(["abc"]) == 0


@pytest.mark.unit
class TestMongoDBBasicContract:
    def test_edits_go_through_the_base_add_then_delete(self):
        from docsgpt.vectorstore.base import BaseVectorStore
        from docsgpt.vectorstore.mongodb import MongoDBVectorStore

        assert MongoDBVectorStore.update_chunk is BaseVectorStore.update_chunk

    def test_a_parent_clear_unsets_the_field_without_embedding(self):
        store, mock_collection, mock_emb = _make_mongodb_store(source_id="src1")

        with patch.dict("sys.modules", _fake_bson()):
            assert store.clear_parent_text(["abc", "def", "abc"]) == [("abc", "abc"), ("def", "def")]

        mock_collection.update_many.assert_called_once_with(
            {"_id": {"$in": [("oid", "abc"), ("oid", "def")]}, "source_id": "src1"},
            {"$unset": {"parent_text": ""}},
        )
        mock_emb.embed_documents.assert_not_called()
        mock_collection.insert_one.assert_not_called()
        mock_collection.delete_many.assert_not_called()

    def test_a_parent_clear_with_no_ids_writes_nothing(self):
        store, mock_collection, _ = _make_mongodb_store(source_id="src1")

        assert store.clear_parent_text([]) == []
        mock_collection.update_many.assert_not_called()

    def test_update_adds_the_new_chunk_and_deletes_the_old_one(self):
        store, mock_collection, mock_emb = _make_mongodb_store(source_id="src1")
        mock_emb.embed_documents.return_value = [[0.4]]
        mock_collection.insert_one.return_value = Mock(inserted_id="new")
        mock_collection.delete_many.return_value = Mock(deleted_count=1)

        with patch.dict("sys.modules", _fake_bson()):
            returned = store.update_chunk("abc", "new text", {"title": "T2", "source_id": "src1"})

        assert returned == "new"
        inserted = mock_collection.insert_one.call_args[0][0]
        assert inserted["text"] == "new text"
        assert inserted["title"] == "T2"
        mock_collection.delete_many.assert_called_once_with({"_id": {"$in": [("oid", "abc")]}, "source_id": "src1"})

    def test_update_with_a_bad_key_writes_nothing(self):
        from docsgpt.vectorstore.base import InvalidChunkMetadataError

        store, mock_collection, _ = _make_mongodb_store(source_id="src1")

        with patch.dict("sys.modules", _fake_bson()):
            with pytest.raises(InvalidChunkMetadataError):
                store.update_chunk("abc", "new text", {"a.b": 1})

        mock_collection.insert_one.assert_not_called()
        mock_collection.delete_many.assert_not_called()

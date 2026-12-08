"""QdrantStore tests, run against a real in-process Qdrant.

qdrant-client is a first-party dependency now that the store no longer goes
through langchain, so these exercise the real client in ``:memory:`` mode
rather than asserting against mocks.
"""

from unittest.mock import Mock, patch

import pytest

from docsgpt.retriever.labels import chunk_key


class _FakeEmbeddings:
    """Deterministic 3-dim embeddings: distinct texts get distinct directions."""

    dimension = 3

    _VECTORS = {
        "paris": [1.0, 0.0, 0.0],
        "database": [0.0, 1.0, 0.0],
        "celery": [0.0, 0.0, 1.0],
    }

    def _vector(self, text):
        lowered = (text or "").lower()
        for keyword, vector in self._VECTORS.items():
            if keyword in lowered:
                return vector
        return [0.577, 0.577, 0.577]

    def embed_query(self, query):
        return self._vector(query)

    def embed_documents(self, documents):
        return [self._vector(d) for d in documents]


def _settings(mock_settings, collection="test_collection"):
    mock_settings.EMBEDDINGS_NAME = "test_model"
    mock_settings.QDRANT_COLLECTION_NAME = collection
    mock_settings.QDRANT_LOCATION = ":memory:"
    mock_settings.QDRANT_DISTANCE_FUNC = "Cosine"
    mock_settings.QDRANT_PREFER_GRPC = False
    mock_settings.QDRANT_GRPC_PORT = 6334
    for unset in (
        "QDRANT_URL", "QDRANT_HOST", "QDRANT_PORT", "QDRANT_HTTPS",
        "QDRANT_API_KEY", "QDRANT_PREFIX", "QDRANT_TIMEOUT", "QDRANT_PATH",
    ):
        setattr(mock_settings, unset, None)


@pytest.fixture
def store():
    from docsgpt.vectorstore.qdrant import QdrantStore

    with patch(
        "docsgpt.vectorstore.base.BaseVectorStore._get_embeddings",
        return_value=_FakeEmbeddings(),
    ), patch("docsgpt.vectorstore.qdrant.settings") as mock_settings:
        _settings(mock_settings)
        yield QdrantStore(source_id="src-A", embeddings_key="k")


@pytest.fixture
def populated(store):
    store.add_texts(
        ["The capital of France is Paris.",
         "Postgres is a relational database.",
         "Celery runs background tasks."],
        [{"source": "geo.txt"}, {"source": "db.txt"}, {"source": "queue.txt"}],
    )
    return store


@pytest.fixture
def other(populated):
    """Source src-B on ``populated``'s in-memory backend: one collection, two sources."""
    from docsgpt.vectorstore.qdrant import QdrantStore

    with patch(
        "docsgpt.vectorstore.base.BaseVectorStore._get_embeddings",
        return_value=_FakeEmbeddings(),
    ), patch("docsgpt.vectorstore.qdrant.settings") as mock_settings:
        _settings(mock_settings)
        store_b = QdrantStore(source_id="src-B", embeddings_key="k")
    store_b._client = populated._client
    return store_b


@pytest.mark.unit
class TestQdrantStore:
    def test_clears_parent_metadata_without_embedding(self, store):
        ids = store.add_texts(
            ["first child", "second child"],
            [{"parent_text": "parent"}, {"parent_text": "parent"}],
        )
        embed = Mock(wraps=store._embeddings.embed_documents)
        store._embeddings.embed_documents = embed

        updated = store.clear_parent_text(ids)

        assert updated == [(chunk_id, chunk_id) for chunk_id in ids]
        assert all("parent_text" not in chunk["metadata"] for chunk in store.get_chunks())
        embed.assert_not_called()

    def test_source_id_strips_index_prefix(self, store):
        assert store._source_id == "src-A"

    def test_add_texts_returns_one_id_per_text(self, store):
        ids = store.add_texts(["a", "b"], [{}, {}])
        assert len(ids) == 2 and len(set(ids)) == 2

    def test_add_texts_empty_is_noop(self, store):
        assert store.add_texts([], []) == []

    def test_search_ranks_by_similarity(self, populated):
        hits = populated.search("Tell me about Paris", k=2)
        assert "Paris" in str(hits[0])
        assert hits[0].metadata["source"] == "geo.txt"

    def test_search_with_scores_reports_cosine(self, populated):
        scored = populated.search_with_scores("Tell me about Paris", k=3)
        assert populated.score_kind == "cosine_similarity"
        assert scored[0][1] == pytest.approx(1.0, abs=1e-3)
        # Scores must come back in descending rank order.
        assert [s for _, s in scored] == sorted(
            (s for _, s in scored), reverse=True
        )

    def test_search_honours_score_threshold(self, populated):
        assert populated.search_with_scores("Paris", k=3, score_threshold=0.99)
        assert not populated.search_with_scores("Paris", k=3, score_threshold=1.01)

    def test_add_texts_stamps_source_id(self, populated):
        assert all(c["metadata"]["source_id"] == "src-A" for c in populated.get_chunks())

    def test_get_chunks_returns_all(self, populated):
        chunks = populated.get_chunks()
        assert len(chunks) == 3
        assert {c["metadata"]["source"] for c in chunks} == {
            "geo.txt", "db.txt", "queue.txt"
        }

    def test_add_and_delete_chunk(self, populated):
        chunk_id = populated.add_chunk("Redis caches things.", {"source": "cache.txt"})
        assert len(populated.get_chunks()) == 4
        assert populated.delete_chunk(chunk_id) is True
        assert len(populated.get_chunks()) == 3

    def test_delete_chunk_returns_false_when_client_raises(self, populated):
        with patch.object(
            populated._client, "delete", side_effect=RuntimeError("qdrant down")
        ):
            assert populated.delete_chunk("some-id") is False

    def test_get_chunks_returns_empty_when_client_raises(self, populated):
        with patch.object(
            populated._client, "scroll", side_effect=RuntimeError("qdrant down")
        ):
            assert populated.get_chunks() == []

    def test_chunk_lookup_raises_when_client_raises(self, populated):
        # A citation that is only unreachable must not read as "gone".
        with patch.object(
            populated._client, "scroll", side_effect=RuntimeError("qdrant down")
        ), pytest.raises(RuntimeError):
            populated.get_chunk_by_key("0" * 32)

    def test_delete_chunks_by_source_path(self, populated):
        assert populated.delete_chunks_by_source_path("db.txt") == 1
        assert len(populated.get_chunks()) == 2

    def test_delete_index_removes_only_this_source(self, populated, other):
        other.add_texts(["Another source entirely."], [{"source": "other.txt"}])

        populated.delete_index()

        assert populated.get_chunks() == []
        assert len(other.get_chunks()) == 1

    def test_save_local_is_noop(self, store):
        assert store.save_local() is None


@pytest.fixture
def two_sources(populated, other):
    """``populated`` (src-A) plus src-B in the same collection."""
    [b_id] = other.add_texts(["Source B's private database notes."], [{"source": "b.txt"}])
    return populated, other, b_id


@pytest.mark.unit
class TestQdrantChunkMutationsStayInTheirSource:
    """A chunk id names a point in a collection shared by every source; a store may only change its own."""

    def test_delete_chunk_of_another_source_is_refused(self, two_sources):
        store_a, store_b, b_id = two_sources

        assert store_a.delete_chunk(b_id) is False
        assert [c["doc_id"] for c in store_b.get_chunks()] == [b_id]

    def test_delete_chunk_of_a_missing_id_is_false(self, populated):
        assert populated.delete_chunk("00000000-0000-0000-0000-000000000000") is False

    def test_delete_chunks_counts_only_this_sources(self, two_sources):
        store_a, store_b, b_id = two_sources
        own = store_a.get_chunks()[0]["doc_id"]

        assert store_a.delete_chunks([own, b_id]) == 1
        assert own not in [c["doc_id"] for c in store_a.get_chunks()]
        assert [c["doc_id"] for c in store_b.get_chunks()] == [b_id]

    def test_update_chunk_of_another_source_is_refused(self, two_sources):
        store_a, store_b, b_id = two_sources

        with pytest.raises(KeyError):
            store_a.update_chunk(b_id, "PWNED", {})
        assert [c["text"] for c in store_b.get_chunks()] == ["Source B's private database notes."]


@pytest.mark.unit
class TestQdrantClientKwargs:
    def test_unset_settings_are_omitted(self):
        from docsgpt.vectorstore.qdrant import QdrantStore

        with patch("docsgpt.vectorstore.qdrant.settings") as mock_settings:
            _settings(mock_settings)
            kwargs = QdrantStore._client_kwargs()
        # location/url/path are mutually exclusive in qdrant-client, so only
        # the configured one may be forwarded.
        assert kwargs["location"] == ":memory:"
        assert "url" not in kwargs and "path" not in kwargs and "host" not in kwargs

    def test_configured_settings_are_forwarded(self):
        from docsgpt.vectorstore.qdrant import QdrantStore

        with patch("docsgpt.vectorstore.qdrant.settings") as mock_settings:
            _settings(mock_settings)
            mock_settings.QDRANT_LOCATION = None
            mock_settings.QDRANT_URL = "http://qdrant:6333"
            mock_settings.QDRANT_API_KEY = "secret"
            kwargs = QdrantStore._client_kwargs()
        assert kwargs["url"] == "http://qdrant:6333"
        assert kwargs["api_key"] == "secret"
        assert "location" not in kwargs


@pytest.mark.unit
class TestQdrantPayloadIndexes:
    """The payload indexes are ensured once per process and collection, not on every store construction."""

    @pytest.fixture(autouse=True)
    def _fresh_process(self):
        from docsgpt.vectorstore.qdrant import QdrantStore

        QdrantStore.forget_ensured_indexes()
        yield
        QdrantStore.forget_ensured_indexes()

    @staticmethod
    def _build(client, collection="test_collection", url=None):
        from docsgpt.vectorstore.qdrant import QdrantStore

        with patch(
            "docsgpt.vectorstore.base.BaseVectorStore._get_embeddings", return_value=_FakeEmbeddings(),
        ), patch("docsgpt.vectorstore.qdrant.settings") as mock_settings, patch.object(
            QdrantStore, "_new_client", return_value=client,
        ):
            _settings(mock_settings, collection=collection)
            if url:
                mock_settings.QDRANT_LOCATION = None
                mock_settings.QDRANT_URL = url
            return QdrantStore(source_id="src-A", embeddings_key="k")

    @staticmethod
    def _client():
        from qdrant_client import QdrantClient

        client = QdrantClient(location=":memory:")
        return client, patch.object(client, "create_payload_index", wraps=client.create_payload_index)

    def test_two_constructions_create_the_indexes_once(self):
        client, spy = self._client()
        with spy as create_index:
            self._build(client)
            self._build(client)
        assert create_index.call_count == 3
        assert {c.kwargs["field_name"] for c in create_index.call_args_list} == {
            "metadata.source_id", "chunk_key", "metadata.doc_id",
        }

    def test_a_new_collection_gets_its_indexes_even_when_the_key_was_seen(self):
        """Each new in-memory client is an empty store: a collection it creates is indexed again."""
        first, _ = self._client()
        self._build(first)
        second, spy = self._client()
        with spy as create_index:
            self._build(second)
        assert create_index.call_count == 3

    def test_an_existing_collection_is_indexed_once_by_a_new_process(self):
        client, _ = self._client()
        self._build(client)
        from docsgpt.vectorstore.qdrant import QdrantStore

        QdrantStore.forget_ensured_indexes()
        with patch.object(client, "create_payload_index") as create_index:
            self._build(client)
            self._build(client)
        assert create_index.call_count == 3

    @pytest.mark.parametrize("other", [{"collection": "another"}, {"url": "http://elsewhere:6333"}])
    def test_another_collection_or_server_is_not_skipped(self, other):
        from qdrant_client import models

        client, _ = self._client()
        self._build(client)
        # Already there, made by someone else: only the key decides.
        client.create_collection("another", vectors_config=models.VectorParams(size=3, distance=models.Distance.COSINE))
        with patch.object(client, "create_payload_index") as create_index:
            self._build(client, **other)
        assert create_index.call_count == 3

    def test_a_failing_index_does_not_skip_the_other_and_is_retried(self):
        client, _ = self._client()
        self._build(client)
        from docsgpt.vectorstore.qdrant import QdrantStore

        QdrantStore.forget_ensured_indexes()
        failing = Mock(side_effect=[RuntimeError("qdrant blinked"), None, None, None, None, None])
        with patch.object(client, "create_payload_index", failing):
            self._build(client)
            assert [c.kwargs["field_name"] for c in failing.call_args_list] == [
                "metadata.source_id", "chunk_key", "metadata.doc_id",
            ]
            self._build(client)
        assert failing.call_count == 6, "a failed index is tried again by the next construction"


@pytest.mark.unit
class TestQdrantUpdateChunk:
    def test_keeps_id_and_position(self, populated):
        before = populated.get_chunks()
        target = before[1]["doc_id"]

        returned = populated.update_chunk(target, "Redis caches things.", {"source": "cache.txt"})

        assert returned == target
        after = populated.get_chunks()
        assert [c["doc_id"] for c in after] == [c["doc_id"] for c in before]
        assert after[1]["text"] == "Redis caches things."
        assert after[1]["metadata"] == {"source": "cache.txt", "source_id": "src-A"}

    def test_replaces_the_vector(self, populated):
        target = next(
            c["doc_id"] for c in populated.get_chunks() if c["metadata"]["source"] == "geo.txt"
        )

        populated.update_chunk(target, "Celery workers are busy.", {"source": "geo.txt"})

        hits = populated.search_with_scores("celery", k=3)
        assert sorted(doc.page_content for doc, score in hits if score > 0.99) == [
            "Celery runs background tasks.",
            "Celery workers are busy.",
        ]
        assert not any("Paris" in doc.page_content for doc, _ in hits)

    def test_payload_shape_matches_add_texts(self, populated):
        target = populated.get_chunks()[0]["doc_id"]

        populated.update_chunk(target, "Redis caches things.", {"source": "cache.txt"})

        record = populated._client.retrieve(
            populated._collection, ids=[target], with_payload=True
        )[0]
        assert record.payload == {
            "page_content": "Redis caches things.",
            "chunk_key": chunk_key("Redis caches things."),
            "metadata": {"source": "cache.txt", "source_id": "src-A"},
        }

    def test_embedding_failure_leaves_the_point_untouched(self, populated):
        before = populated.get_chunks()
        target = before[0]["doc_id"]

        with patch.object(
            populated._embeddings, "embed_documents", side_effect=RuntimeError("embed down")
        ):
            with pytest.raises(RuntimeError):
                populated.update_chunk(target, "Redis caches things.", {})

        assert populated.get_chunks() == before

    def test_unknown_id_raises(self, populated):
        import uuid

        with pytest.raises(KeyError):
            populated.update_chunk(str(uuid.uuid4()), "text", {})
        assert len(populated.get_chunks()) == 3

    def test_other_sources_point_is_refused(self, populated, other):
        target = populated.get_chunks()[0]["doc_id"]

        with pytest.raises(KeyError):
            other.update_chunk(target, "hijack", {})
        assert populated.get_chunks()[0]["text"] != "hijack"


def _store_for(source_id, client, distance="Cosine"):
    """A store of ``source_id`` on ``client`` (one in-memory collection shared by every source)."""
    from docsgpt.vectorstore.qdrant import QdrantStore

    with patch(
        "docsgpt.vectorstore.base.BaseVectorStore._get_embeddings",
        return_value=_FakeEmbeddings(),
    ), patch("docsgpt.vectorstore.qdrant.settings") as mock_settings, patch(
        "docsgpt.vectorstore.qdrant.QdrantStore._new_client", return_value=client,
    ):
        _settings(mock_settings)
        mock_settings.QDRANT_DISTANCE_FUNC = distance
        return QdrantStore(source_id=source_id, embeddings_key="k")


@pytest.mark.unit
class TestQdrantMetadataRewrite:
    def test_rewrites_metadata_without_embedding_or_touching_the_vector(self, populated):
        chunk = populated.get_chunks()[0]
        before = populated._client.retrieve(populated._collection, ids=[chunk["doc_id"]], with_vectors=True)[0]
        embed = Mock(wraps=populated._embeddings.embed_documents)
        populated._embeddings.embed_documents = embed

        updated = populated.update_chunks_metadata({chunk["doc_id"]: {"source": "renamed.txt", "nested": {"a": [1]}}})

        assert updated == 1
        embed.assert_not_called()
        after = populated._client.retrieve(populated._collection, ids=[chunk["doc_id"]], with_vectors=True)[0]
        assert after.vector == before.vector
        assert after.payload["metadata"] == {"source": "renamed.txt", "nested": {"a": [1]}, "source_id": "src-A"}
        assert after.payload["page_content"] == chunk["text"]

    def test_skips_other_sources_and_missing_ids(self, two_sources):
        import uuid

        store_a, store_b, b_id = two_sources
        assert store_a.update_chunks_metadata({b_id: {"x": 1}, str(uuid.uuid4()): {"x": 1}}) == 0
        assert store_b.get_chunks()[0]["metadata"] == {"source": "b.txt", "source_id": "src-B"}

    def test_nothing_to_do(self, populated):
        assert populated.update_chunks_metadata({}) == 0

    def test_keys_an_older_point_from_its_text(self, populated):
        chunk = populated.get_chunks()[0]
        populated._client.delete_payload(populated._collection, keys=["chunk_key"], points=[chunk["doc_id"]])

        populated.update_chunks_metadata({chunk["doc_id"]: {"source": "geo.txt"}})

        record = populated._client.retrieve(populated._collection, ids=[chunk["doc_id"]])[0]
        assert record.payload["chunk_key"] == chunk_key(chunk["text"])


@pytest.mark.unit
class TestQdrantKeyedLookup:
    def test_finds_the_chunk_by_key_without_listing_the_source(self, populated):
        chunk = next(c for c in populated.get_chunks() if c["metadata"]["source"] == "db.txt")
        with patch.object(populated, "_scan_chunks", side_effect=AssertionError("listed the source")):
            found = populated.get_chunk_by_key(chunk_key(chunk["text"]))
            assert populated.get_chunk_by_key("0" * 32) is None
        assert found == {"doc_id": chunk["doc_id"], "text": chunk["text"], "metadata": chunk["metadata"]}

    def test_does_not_find_another_sources_chunk(self, two_sources):
        store_a, _, _ = two_sources
        assert store_a.get_chunk_by_key(chunk_key("Source B's private database notes.")) is None

    def test_an_older_point_without_a_key_is_found_by_the_scan(self, populated):
        chunk = populated.get_chunks()[0]
        populated._client.delete_payload(populated._collection, keys=["chunk_key"], points=[chunk["doc_id"]])

        assert populated.get_chunk_by_key(chunk_key(chunk["text"]))["doc_id"] == chunk["doc_id"]

    def test_an_older_duplicate_with_a_lower_id_wins_as_in_the_scan(self):
        """Duplicate texts share a key; the first copy wins, whether or not it carries the key yet."""
        from qdrant_client import QdrantClient

        store = _store_for("src-L", QdrantClient(location=":memory:"))
        text = "The capital of France is Paris."
        store.add_texts([text, text], [{"source": "a.txt"}, {"source": "b.txt"}])
        first = store.get_chunks()[0]  # the lowest point id
        store._client.delete_payload(store._collection, keys=["chunk_key"], points=[first["doc_id"]])

        found = store.get_chunk_by_key(chunk_key(text))

        assert found["doc_id"] == first["doc_id"]
        assert found["metadata"]["source"] == first["metadata"]["source"]

    def test_falls_back_to_the_excerpt(self, populated):
        found = populated.get_chunk_by_key("0" * 32, excerpt="relational DATABASE")
        assert found["text"] == "Postgres is a relational database."


@pytest.mark.unit
class TestQdrantSearchIds:
    def test_hits_carry_the_point_id(self, populated):
        ids = {c["text"]: c["doc_id"] for c in populated.get_chunks()}
        for doc, _ in populated.search_with_scores("Paris", k=3):
            assert doc.doc_id == ids[doc.page_content]


@pytest.mark.unit
class TestQdrantScoreKind:
    def test_cosine_reports_cosine_and_honours_the_threshold(self, populated):
        assert populated.score_kind == "cosine_similarity"

    def test_another_distance_reports_its_native_score_and_ignores_the_threshold(self, populated):
        from qdrant_client import QdrantClient

        store = _store_for("src-E", QdrantClient(location=":memory:"), distance="Euclid")
        store.add_texts(["The capital of France is Paris.", "Celery runs background tasks."])

        assert store.score_kind == "native"
        assert len(store.search_with_scores("Paris", k=2, score_threshold=0.99)) == 2


@pytest.mark.unit
class TestQdrantStagedRebuild:
    @pytest.fixture
    def live_and_staged(self, populated):
        staged = _store_for("src-A:staging", populated._client)
        staged.add_texts(["Rebuilt: Paris.", "Rebuilt: databases."], [{"source": "geo.txt"}, {"source": "db.txt"}])
        return populated, staged

    def test_supports_it(self):
        from docsgpt.vectorstore.qdrant import QdrantStore

        assert QdrantStore.supports_staged_rebuild()

    def test_promote_swaps_the_staged_points_in(self, live_and_staged):
        live, staged = live_and_staged

        assert live.promote_staged("src-A:staging", expected=2) == 2

        chunks = live.get_chunks()
        assert sorted(c["text"] for c in chunks) == ["Rebuilt: Paris.", "Rebuilt: databases."]
        assert all(c["metadata"]["source_id"] == "src-A" for c in chunks)
        assert staged.get_chunks() == []
        assert {doc.page_content for doc in live.search("Paris", k=5)} == {"Rebuilt: Paris.", "Rebuilt: databases."}

    def test_a_short_staged_index_changes_nothing(self, live_and_staged):
        from docsgpt.vectorstore.base import StagedIndexIncomplete

        live, staged = live_and_staged
        before = live.get_chunks()

        with pytest.raises(StagedIndexIncomplete):
            live.promote_staged("src-A:staging", expected=3)

        assert live.get_chunks() == before
        assert len(staged.get_chunks()) == 2

    def test_a_rebuild_that_fails_before_promote_leaves_the_old_points(self, populated):
        staged = _store_for("src-A:staging", populated._client)
        staged.add_texts(["half a rebuild"])

        assert len(populated.get_chunks()) == 3
        assert "Paris" in populated.search("Paris", k=1)[0].page_content

    def test_a_failed_delete_is_retried(self, live_and_staged, monkeypatch):
        from docsgpt.vectorstore import qdrant

        live, _ = live_and_staged
        monkeypatch.setattr(qdrant.time, "sleep", lambda seconds: None)
        real_delete = live._client.delete
        seen = []

        def flaky(*args, **kwargs):
            seen.append(len(live.get_chunks()))
            if len(seen) == 1:
                raise RuntimeError("qdrant blinked")
            return real_delete(*args, **kwargs)

        monkeypatch.setattr(live._client, "delete", flaky)
        assert live.promote_staged("src-A:staging", expected=2) == 2

        assert seen == [5, 5], "both sets are searchable until the delete succeeds"
        assert sorted(c["text"] for c in live.get_chunks()) == ["Rebuilt: Paris.", "Rebuilt: databases."]

    def test_a_delete_that_keeps_failing_leaves_both_sets_and_raises(self, live_and_staged, monkeypatch):
        from docsgpt.vectorstore import qdrant

        live, _ = live_and_staged
        monkeypatch.setattr(qdrant.time, "sleep", lambda seconds: None)
        monkeypatch.setattr(live._client, "delete", Mock(side_effect=RuntimeError("qdrant down")))

        with pytest.raises(RuntimeError):
            live.promote_staged("src-A:staging", expected=2)

        assert live._client.delete.call_count == qdrant.PROMOTE_DELETE_ATTEMPTS
        assert len(live.get_chunks()) == 5

    def test_the_next_promote_clears_what_a_failed_one_left(self, live_and_staged, monkeypatch):
        from docsgpt.vectorstore import qdrant

        live, staged = live_and_staged
        monkeypatch.setattr(qdrant.time, "sleep", lambda seconds: None)
        with patch.object(live._client, "delete", side_effect=RuntimeError("down")), pytest.raises(RuntimeError):
            live.promote_staged("src-A:staging", expected=2)

        staged.add_texts(["Third build."])
        assert live.promote_staged("src-A:staging", expected=1) == 1
        assert [c["text"] for c in live.get_chunks()] == ["Third build."]

    @staticmethod
    def _unapplied_batch(client, status, seen):
        """A ``batch_update_points`` that records its operations, applies none, and reports ``status``."""
        from qdrant_client.http.models import UpdateResult, UpdateStatus

        def batch(collection_name, update_operations, **kwargs):
            seen.append((collection_name, update_operations))
            return [UpdateResult(operation_id=1, status=UpdateStatus(status)) for _ in update_operations]

        return patch.object(client, "batch_update_points", side_effect=batch)

    @pytest.mark.parametrize("status", ["wait_timeout", "acknowledged", "completed"])
    def test_a_move_not_confirmed_deletes_nothing(self, live_and_staged, status):
        """Not completed, or completed with nothing moved: both sets stay, and the live source stays whole."""
        from docsgpt.vectorstore.base import StagedIndexIncomplete

        live, staged = live_and_staged
        before = live.get_chunks()
        delete = Mock(side_effect=AssertionError("deleted the live points"))

        with self._unapplied_batch(live._client, status, []), patch.object(live._client, "delete", delete):
            with pytest.raises(RuntimeError, match="src-A:staging") as raised:
                live.promote_staged("src-A:staging", expected=2)

        assert not isinstance(raised.value, StagedIndexIncomplete)
        delete.assert_not_called()
        assert live.get_chunks() == before
        assert "Paris" in live.search("Paris", k=1)[0].page_content
        assert len(staged.get_chunks()) == 2

    def test_a_partial_move_deletes_nothing(self, live_and_staged):
        live, staged = live_and_staged
        real_batch = live._client.batch_update_points

        def one_point_only(collection_name, update_operations, **kwargs):
            # Mark and move a single staged point, as if the rest had not applied yet.
            first = staged.get_chunks()[0]["doc_id"]
            for operation in update_operations:
                operation.set_payload.filter.must.append(
                    live._models.HasIdCondition(has_id=[first]),
                )
            return real_batch(collection_name=collection_name, update_operations=update_operations, **kwargs)

        with patch.object(live._client, "batch_update_points", side_effect=one_point_only), pytest.raises(
            RuntimeError, match="1 of 2",
        ):
            live.promote_staged("src-A:staging", expected=2)

        assert len(live.get_chunks()) == 4, "the old three stay beside the one moved point"
        assert len(staged.get_chunks()) == 1

    def test_the_next_promote_clears_a_late_move(self, live_and_staged):
        """A batch that applies after its promote gave up leaves both sets; the next rebuild's promote replaces them."""
        live, staged = live_and_staged
        seen = []
        with self._unapplied_batch(live._client, "wait_timeout", seen), pytest.raises(RuntimeError):
            live.promote_staged("src-A:staging", expected=2)

        [(collection, operations)] = seen
        live._client.batch_update_points(collection_name=collection, update_operations=operations)
        assert len(live.get_chunks()) == 5 and staged.get_chunks() == []

        staged.add_texts(["Next build."])
        assert live.promote_staged("src-A:staging", expected=1) == 1
        assert [c["text"] for c in live.get_chunks()] == ["Next build."]

    def test_an_unconfirmed_move_keeps_the_staged_set_and_the_checkpoint(self, live_and_staged, monkeypatch):
        """``promote_staged_index`` drops the staging set only for an incomplete one, not for an unconfirmed move."""
        from docsgpt.vectorstore import staged_rebuild
        from docsgpt.vectorstore.base import StagedIndexIncomplete
        from docsgpt.vectorstore.vector_creator import VectorCreator

        live, staged = live_and_staged
        client = live._client
        forgotten = []
        monkeypatch.setattr(staged_rebuild.settings, "VECTOR_STORE", "qdrant")
        monkeypatch.setattr(staged_rebuild, "_forget_checkpoint", forgotten.append)
        monkeypatch.setattr(
            VectorCreator, "create_vectorstore",
            staticmethod(lambda store_type, *args, source_id=None, **kwargs: _store_for(source_id, client)),
        )

        with self._unapplied_batch(client, "wait_timeout", []), pytest.raises(RuntimeError) as raised:
            staged_rebuild.promote_staged_index("src-A", "src-A:staging", 2)

        assert not isinstance(raised.value, StagedIndexIncomplete)
        assert forgotten == []
        assert len(live.get_chunks()) == 3 and len(staged.get_chunks()) == 2

        assert staged_rebuild.promote_staged_index("src-A", "src-A:staging", 2) == 2
        assert sorted(c["text"] for c in live.get_chunks()) == ["Rebuilt: Paris.", "Rebuilt: databases."]

    def test_promote_refuses_its_own_id(self, populated):
        with pytest.raises(ValueError):
            populated.promote_staged("src-A")

    def test_promote_leaves_other_sources_alone(self, live_and_staged, other):
        live, _ = live_and_staged
        other.add_texts(["B stays."])

        live.promote_staged("src-A:staging", expected=2)

        assert [c["text"] for c in other.get_chunks()] == ["B stays."]


@pytest.mark.unit
class TestQdrantOperations:
    def test_purge_index_counts_what_it_deleted(self, populated, other):
        other.add_texts(["B stays."])
        assert populated.purge_index() == 3
        assert populated.get_chunks() == []
        assert len(other.get_chunks()) == 1

    def test_counts_chunks_by_source(self, populated, other):
        from docsgpt.vectorstore.qdrant import QdrantStore

        other.add_texts(["B one.", "B two."])
        with patch("docsgpt.vectorstore.qdrant.settings") as mock_settings, patch.object(
            QdrantStore, "_new_client", return_value=populated._client,
        ):
            _settings(mock_settings)
            assert QdrantStore.chunk_counts_by_source() == {"src-A": 3, "src-B": 2}

    def test_counts_nothing_without_a_collection(self):
        from qdrant_client import QdrantClient

        from docsgpt.vectorstore.qdrant import QdrantStore

        with patch("docsgpt.vectorstore.qdrant.settings") as mock_settings, patch.object(
            QdrantStore, "_new_client", return_value=QdrantClient(location=":memory:"),
        ):
            _settings(mock_settings)
            assert QdrantStore.chunk_counts_by_source() == {}

    @staticmethod
    def _count_with(client, facet_error, version="1.11.2"):
        """``chunk_counts_by_source`` on ``client`` with ``facet`` raising ``facet_error``, the server at ``version``.

        ``version`` None makes reading the server's version fail too.
        """
        from qdrant_client.http.models import VersionInfo

        from docsgpt.vectorstore.qdrant import QdrantStore

        info = Mock(side_effect=RuntimeError("no version")) if version is None else Mock(
            return_value=VersionInfo(title="qdrant - vector search engine", version=version),
        )
        with patch("docsgpt.vectorstore.qdrant.settings") as mock_settings, patch.object(
            QdrantStore, "_new_client", return_value=client,
        ), patch.object(client, "facet", side_effect=facet_error), patch.object(client, "info", info):
            _settings(mock_settings)
            return QdrantStore.chunk_counts_by_source()

    @staticmethod
    def _not_found(body=b""):
        from httpx import Headers
        from qdrant_client.http.exceptions import UnexpectedResponse

        return UnexpectedResponse(status_code=404, reason_phrase="Not Found", content=body, headers=Headers())

    @staticmethod
    def _grpc_error(code_name):
        import grpc

        class _RpcError(grpc.RpcError):
            def code(self):
                return getattr(grpc.StatusCode, code_name)

        return _RpcError()

    def test_a_server_without_facet_over_rest_names_the_minimum_version(self, populated):
        from docsgpt.vectorstore.qdrant import QdrantServerTooOld

        with pytest.raises(QdrantServerTooOld, match=r"1\.12") as raised:
            self._count_with(populated._client, self._not_found())
        assert "1.11.2" in str(raised.value)

    def test_a_server_without_facet_over_grpc_names_the_minimum_version(self, populated):
        from docsgpt.vectorstore.qdrant import QdrantServerTooOld

        with pytest.raises(QdrantServerTooOld, match=r"1\.12"):
            self._count_with(populated._client, self._grpc_error("UNIMPLEMENTED"), version="1.10.0")

    def test_an_unreadable_version_still_names_the_minimum_but_says_it_is_a_guess(self, populated):
        from docsgpt.vectorstore.qdrant import QdrantServerTooOld

        with pytest.raises(QdrantServerTooOld, match=r"1\.12") as raised:
            self._count_with(populated._client, self._not_found(), version=None)
        assert "could not be read" in str(raised.value)

    def test_a_404_from_a_new_enough_server_is_not_called_too_old(self, populated):
        from qdrant_client.http.exceptions import UnexpectedResponse

        missing = self._not_found(b'{"status":{"error":"Not found: Collection `x` doesn\'t exist!"}}')
        with pytest.raises(UnexpectedResponse):
            self._count_with(populated._client, missing, version="1.13.4")

    @pytest.mark.parametrize("error", [RuntimeError("qdrant down"), "grpc NOT_FOUND"])
    def test_other_errors_are_raised_as_they_are(self, populated, error):
        from docsgpt.vectorstore.qdrant import QdrantServerTooOld

        if error == "grpc NOT_FOUND":
            error = self._grpc_error("NOT_FOUND")
        with pytest.raises(type(error)) as raised:
            self._count_with(populated._client, error)
        assert not isinstance(raised.value, QdrantServerTooOld)

    def test_index_dimension_is_the_collections_vector_size(self, populated):
        from docsgpt.vectorstore.qdrant import QdrantStore

        with patch("docsgpt.vectorstore.qdrant.settings") as mock_settings, patch.object(
            QdrantStore, "_new_client", return_value=populated._client,
        ):
            _settings(mock_settings)
            assert QdrantStore.index_dimension() == 3

    def test_index_dimension_is_none_without_a_collection(self):
        from qdrant_client import QdrantClient

        from docsgpt.vectorstore.qdrant import QdrantStore

        with patch("docsgpt.vectorstore.qdrant.settings") as mock_settings, patch.object(
            QdrantStore, "_new_client", return_value=QdrantClient(location=":memory:"),
        ):
            _settings(mock_settings)
            assert QdrantStore.index_dimension() is None

    def test_rewrites_vectors_in_pages(self, populated):
        pages = list(populated.chunk_text_pages(2))
        assert [len(page) for page in pages] == [2, 1]
        point_id, _ = pages[0][0]

        populated.replace_vectors([(point_id, [0.0, 0.0, 1.0])])

        record = populated._client.retrieve(populated._collection, ids=[point_id], with_vectors=True)[0]
        assert record.vector == pytest.approx([0.0, 0.0, 1.0])
        assert populated.count_chunks() == 3

    @pytest.mark.parametrize("status", ["acknowledged", "wait_timeout"])
    def test_rewrite_not_reported_completed_raises(self, populated, status):
        """Only a completed update is written: anything else must not let the re-embed stamp the new model."""
        from qdrant_client.http.models import UpdateResult, UpdateStatus

        point_id, _ = next(populated.chunk_text_pages(1))[0]
        with patch.object(
            type(populated._client), "update_vectors",
            lambda self, **kw: UpdateResult(operation_id=1, status=UpdateStatus(status)),
        ), pytest.raises(RuntimeError, match=status):
            populated.replace_vectors([(point_id, [0.0, 0.0, 1.0])])

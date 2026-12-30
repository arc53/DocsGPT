"""FaissStore tests, run against a real FAISS index and real local storage.

The store no longer wraps langchain, so these drive the actual index rather
than asserting that calls were forwarded to a mock.
"""

import json
from collections.abc import Callable
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from docsgpt.storage.local import LocalStorage
from docsgpt.vectorstore.faiss import FaissStore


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
        return [0.5, 0.5, 0.5]

    def embed_query(self, query):
        return self._vector(query)

    def embed_documents(self, documents):
        return [self._vector(d) for d in documents]


class _SeedDoc:
    def __init__(self, page_content, metadata):
        self.page_content = page_content
        self.metadata = metadata


@pytest.fixture
def storage(tmp_path):
    return LocalStorage(base_dir=str(tmp_path))


def _seed_docs():
    return [
        _SeedDoc("The capital of France is Paris.", {"source": "geo.txt"}),
        _SeedDoc("Postgres is a relational database.", {"source": "db.txt"}),
        _SeedDoc("Celery runs background tasks.", {"source": "queue.txt"}),
    ]


@pytest.fixture
def make_store(storage):
    """Opens (or with ``docs_init`` builds) a store on ``on``, the ``storage`` fixture by default."""

    def _make(on=None, source_id="src", docs_init=None, **kwargs):
        with patch(
            "docsgpt.vectorstore.base.BaseVectorStore._get_embeddings", return_value=_FakeEmbeddings(),
        ), patch(
            "docsgpt.vectorstore.faiss.StorageCreator.get_storage", return_value=on or storage,
        ), patch("docsgpt.vectorstore.faiss.settings") as mock_settings:
            mock_settings.EMBEDDINGS_NAME = "test_model"
            return FaissStore(source_id, "key", docs_init=docs_init, **kwargs)

    return _make


@pytest.fixture
def populated(make_store):
    store = make_store(docs_init=_seed_docs())
    store.save_local()
    return store


@pytest.mark.unit
class TestFaissStore:
    def test_build_from_documents(self, populated):
        assert populated.index.ntotal == 3
        assert len(populated.get_chunks()) == 3

    def test_search_ranks_by_similarity(self, populated):
        hits = populated.search("Tell me about Paris", k=2)
        assert "Paris" in str(hits[0])
        assert hits[0].metadata["source"] == "geo.txt"

    def test_search_with_scores_reports_l2_on_unnormalised_vectors(self, make_store):
        store = make_store(docs_init=[*_seed_docs(), _SeedDoc("Something else.", {})])
        scored = store.search_with_scores("Tell me about Paris", k=4)
        assert store.score_kind == "l2_distance"
        # L2 is lower-is-better, so the ranking must be ascending.
        assert [s for _, s in scored] == sorted(s for _, s in scored)
        assert scored[0][1] == pytest.approx(0.0, abs=1e-4)

    def test_search_drops_score_threshold_on_unnormalised_vectors(self, make_store):
        """Without a cosine score the threshold means nothing; the kwarg must be ignored, not raise."""
        store = make_store(docs_init=[*_seed_docs(), _SeedDoc("Something else.", {})])
        assert len(store.search("Paris", k=4, score_threshold=0.9)) == 4

    def test_search_on_empty_index_returns_empty(self, make_store):
        store = make_store(docs_init=[_SeedDoc("only doc", {})])
        store.delete_index()
        assert store.search("anything") == []

    def test_add_texts_appends(self, populated):
        ids = populated.add_texts(["Redis caches things."], [{"source": "cache.txt"}])
        assert len(ids) == 1
        assert populated.index.ntotal == 4
        assert len(populated.get_chunks()) == 4

    def test_add_texts_empty_is_noop(self, populated):
        assert populated.add_texts([], []) == []
        assert populated.index.ntotal == 3

    def test_add_and_delete_chunk_roundtrip(self, populated):
        chunk_id = populated.add_chunk("Redis caches things.", {"source": "cache.txt"})
        assert len(populated.get_chunks()) == 4
        populated.delete_chunk(chunk_id)
        assert len(populated.get_chunks()) == 3
        assert populated.index.ntotal == 3
        # The index must stay searchable after a removal renumbers the mapping.
        assert populated.search("Paris", k=1)

    def test_add_chunk_keeps_its_own_source_id(self, populated):
        # metadata comes from the chunk API: it must not claim another source, as the other stores ensure
        chunk_id = populated.add_chunk("Redis caches things.", {"source": "cache.txt", "source_id": "other"})
        assert populated.documents[chunk_id]["metadata"] == {"source": "cache.txt", "source_id": "src"}

    def test_delete_chunk_with_unknown_id_is_false(self, populated):
        with patch.object(populated, "_save_to_storage") as save:
            assert populated.delete_chunk("nope") is False
        save.assert_not_called()
        assert len(populated.get_chunks()) == 3

    def test_delete_index_with_unknown_id_raises(self, populated):
        with pytest.raises(ValueError, match="not found in index"):
            populated.delete_index(["nope"])

    def test_delete_index_without_ids_clears(self, populated):
        populated.delete_index()
        assert populated.get_chunks() == []
        assert populated.index.ntotal == 0

    def test_get_chunks_shape(self, populated):
        chunk = populated.get_chunks()[0]
        assert set(chunk) == {"doc_id", "text", "metadata"}


@pytest.mark.unit
class TestFaissPersistence:
    def test_save_writes_both_sidecars(self, populated, storage, tmp_path):
        for name in ("index.faiss", "index.json", "index.pkl"):
            assert storage.file_exists(f"indexes/src/{name}"), name

    def test_reload_prefers_json_sidecar(self, populated, make_store, storage):
        reloaded = make_store()
        assert len(reloaded.get_chunks()) == 3
        assert reloaded.index.ntotal == 3
        assert "Paris" in str(reloaded.search("Paris", k=1)[0])

    def test_reload_falls_back_to_legacy_pickle(self, populated, make_store, storage, tmp_path):
        (tmp_path / "indexes" / "src" / "index.json").unlink()
        reloaded = make_store()
        assert len(reloaded.get_chunks()) == 3
        assert "Paris" in str(reloaded.search("Paris", k=1)[0])

    def test_missing_index_raises(self, make_store):
        with pytest.raises(Exception, match="Error loading FAISS index"):
            make_store(source_id="never-written")

    def test_an_index_file_faiss_cannot_read_is_a_value_error(self, populated, make_store, tmp_path):
        """Bytes that were read but are no index: unreadable for good, unlike a storage error."""
        (tmp_path / "indexes" / "src" / "index.faiss").write_bytes(b"not an index")
        with pytest.raises(Exception, match="Error loading FAISS index") as raised:
            make_store()
        assert isinstance(raised.value.__context__, ValueError)

    def test_create_if_missing_starts_an_empty_index_the_first_add_stores(self, make_store):
        store = make_store(source_id="new-wiki", create_if_missing=True)
        assert store.get_chunks() == []
        assert store.delete_chunks_by_source_path("p.md") == 0

        store.add_chunks(["The capital of France is Paris."], [{"source": "p.md"}])

        reloaded = make_store(source_id="new-wiki")
        assert [c["metadata"]["source"] for c in reloaded.get_chunks()] == ["p.md"]

    @pytest.mark.parametrize("known_width", [True, False])
    def test_empty_build_uses_the_current_width_without_embedding_documents(
        self, make_store: Callable[..., FaissStore], populated: FaissStore, monkeypatch: pytest.MonkeyPatch,
        known_width: bool,
    ) -> None:
        """An explicit empty build starts fresh and probes only a model of unknown width."""
        probe = Mock(return_value=[1.0, 0.0, 0.0, 0.0])
        monkeypatch.setattr(_FakeEmbeddings, "dimension", 4 if known_width else None)
        monkeypatch.setattr(_FakeEmbeddings, "embed_query", probe)
        monkeypatch.setattr(_FakeEmbeddings, "embed_documents", Mock(side_effect=AssertionError("empty batch")))
        assert populated.index.d == 3
        empty = make_store(docs_init=[])
        assert empty.index.d == 4
        assert empty.index.ntotal == 0
        assert empty.get_chunks() == []
        assert probe.call_count == int(not known_width)

    def test_create_if_missing_still_refuses_a_sidecar_without_its_index(self, make_store, tmp_path):
        folder = tmp_path / "indexes" / "half-written"
        folder.mkdir(parents=True)
        (folder / "index.json").write_text("{}")
        with pytest.raises(Exception, match="Error loading FAISS index"):
            make_store(source_id="half-written", create_if_missing=True)

    def test_save_local_writes_to_path(self, populated, tmp_path):
        target = tmp_path / "exported"
        populated.save_local(str(target))
        assert {p.name for p in target.iterdir()} == {
            "index.faiss", "index.json", "index.pkl"
        }

    def test_json_sidecar_is_readable_json(self, populated, tmp_path):
        payload = json.loads((tmp_path / "indexes" / "src" / "index.json").read_text())
        assert payload["version"] == 1
        assert len(payload["documents"]) == 3
        assert len(payload["index_to_docstore_id"]) == 3


@pytest.mark.unit
class TestFaissStoreAssertEmbeddingDimensions:
    def test_dimension_mismatch_raises(self, populated):
        with patch("docsgpt.vectorstore.faiss.settings") as mock_settings:
            mock_settings.EMBEDDINGS_NAME = (
                "huggingface_sentence-transformers/all-mpnet-base-v2"
            )
            with pytest.raises(ValueError, match="Embedding dimension mismatch"):
                populated.assert_embedding_dimensions(Mock(dimension=768))

    def test_unknown_dimension_defers_rather_than_raising(self, populated):
        """A remote model reports no width until its first call.

        Refusing to open the index in that window would break startup for a
        perfectly valid remote configuration, so an unknown width is deferred,
        not treated as a mismatch.
        """
        with patch("docsgpt.vectorstore.faiss.settings") as mock_settings:
            mock_settings.EMBEDDINGS_NAME = (
                "huggingface_sentence-transformers/all-mpnet-base-v2"
            )
            embeddings = Mock()
            embeddings.dimension = None
            assert populated.assert_embedding_dimensions(embeddings) is None

    def test_dimension_match_passes(self, populated):
        with patch("docsgpt.vectorstore.faiss.settings") as mock_settings:
            mock_settings.EMBEDDINGS_NAME = (
                "huggingface_sentence-transformers/all-mpnet-base-v2"
            )
            assert populated.assert_embedding_dimensions(Mock(dimension=3)) is None

    def test_mismatch_is_caught_for_every_model_not_just_mpnet(self, populated):
        """The check used to run only when EMBEDDINGS_NAME was mpnet.

        That skipped exactly the case it exists for: an index built with one
        model being opened under a different one.
        """
        with patch("docsgpt.vectorstore.faiss.settings") as mock_settings:
            mock_settings.EMBEDDINGS_NAME = "openai_text-embedding-ada-002"
            with pytest.raises(ValueError, match="Embedding dimension mismatch"):
                populated.assert_embedding_dimensions(Mock(dimension=1536))

    def test_mismatch_message_points_at_the_reembed_script(self, populated):
        with patch("docsgpt.vectorstore.faiss.settings") as mock_settings:
            mock_settings.EMBEDDINGS_NAME = "granite-311m"
            with pytest.raises(ValueError, match="docsgpt.scripts.reembed"):
                populated.assert_embedding_dimensions(Mock(dimension=768))


@pytest.mark.unit
class TestGetVectorstore:
    def test_empty_path_returns_base(self):
        from docsgpt.vectorstore.faiss import get_vectorstore

        assert get_vectorstore("") == "indexes"

    def test_normal_path(self):
        from docsgpt.vectorstore.faiss import get_vectorstore

        assert get_vectorstore("abc") == "indexes/abc"

    @pytest.mark.parametrize("bad", ["../etc", "..\\etc", "a/../../b"])
    def test_traversal_rejected(self, bad):
        from docsgpt.vectorstore.faiss import get_vectorstore

        with pytest.raises(ValueError, match="Invalid source_id path"):
            get_vectorstore(bad)


class TestBuildFromDocumentsBatching:
    """The full rebuild path: honour caller ids and embed in batches."""

    def _docs(self, n):
        return [
            SimpleNamespace(page_content=f"chunk {i}", metadata={"i": i})
            for i in range(n)
        ]

    def _store(self, embed):
        store = FaissStore.__new__(FaissStore)
        store.embeddings = MagicMock()
        store.embeddings.embed_documents.side_effect = embed
        store.documents = {}
        store.index_to_docstore_id = {}
        store.index = None
        return store

    def test_supplied_ids_are_used(self):
        store = self._store(lambda texts: [[float(len(texts))] * 2 for _ in texts])
        store._build_from_documents(self._docs(3), ids=["a", "b", "c"])
        assert list(store.documents) == ["a", "b", "c"]

    def test_embedding_is_split_into_batches(self):
        sizes = []

        def embed(texts):
            sizes.append(len(texts))
            return [[1.0, 2.0] for _ in texts]

        store = self._store(embed)
        store._build_from_documents(self._docs(5), batch_size=2)
        assert sizes == [2, 2, 1]
        assert len(store.index_to_docstore_id) == 5

    def test_embedding_override_preserves_full_stored_text(self):
        embedded = []

        def embed(texts):
            embedded.extend(texts)
            return [[1.0, 2.0] for _ in texts]

        store = self._store(embed)
        docs = [_SeedDoc("full legacy chunk text", {"source": "legacy"})]
        store._build_from_documents(docs, embedding_texts=["bounded prefix"])

        assert embedded == ["bounded prefix"]
        assert store.get_chunks()[0]["text"] == "full legacy chunk text"

    def test_embedding_override_must_match_document_count(self):
        store = self._store(lambda texts: [[1.0, 2.0] for _ in texts])
        with pytest.raises(ValueError, match="must match docs_init length"):
            store._build_from_documents(self._docs(2), embedding_texts=["one"])

    def test_defaults_are_unchanged(self):
        store = self._store(lambda texts: [[1.0, 2.0] for _ in texts])
        store._build_from_documents(self._docs(3))
        assert len(store.documents) == 3
        assert all(len(k) == 36 for k in store.documents), "uuid4 ids by default"


def _assert_rows_match_documents(store):
    """Every FAISS row must hold the embedding of the chunk it maps to."""
    import numpy as np

    embeddings = _FakeEmbeddings()
    assert store.index.ntotal == len(store.documents) == len(store.index_to_docstore_id)
    assert sorted(store.index_to_docstore_id) == list(range(store.index.ntotal))
    for row, doc_id in store.index_to_docstore_id.items():
        expected = embeddings.embed_documents([store.documents[doc_id]["page_content"]])[0]
        assert np.allclose(store.index.reconstruct(row), expected), (row, doc_id)


@pytest.mark.unit
class TestFaissShortEmbeddings:
    def test_a_short_embedding_answer_adds_nothing(self, populated):
        before = (populated.index.ntotal, dict(populated.documents))
        with patch.object(populated.embeddings, "embed_documents", side_effect=lambda texts: [[0.0] * populated.index.d]):
            with pytest.raises(ValueError):
                populated.add_texts(["one", "two"], [{}, {}])
        assert (populated.index.ntotal, dict(populated.documents)) == before


@pytest.mark.unit
class TestFaissOffsettingBatches:
    def test_a_short_batch_and_a_long_one_are_refused_though_the_total_matches(self, populated, monkeypatch):
        d = populated.index.d
        answers = iter([[[0.0] * d], [[0.0] * d] * 3])
        monkeypatch.setattr("docsgpt.parser.embedding_pipeline._resolve_batch_size", lambda: 2)
        before = populated.index.ntotal
        with patch.object(populated.embeddings, "embed_documents", side_effect=lambda texts: next(answers)):
            with pytest.raises(ValueError, match="1 embeddings for 2 texts"):
                populated.add_texts(["a", "b", "c", "d"], [{}, {}, {}, {}])
        assert populated.index.ntotal == before


@pytest.mark.unit
class TestFaissUpdateChunksMetadata:
    def test_rewrites_metadata_without_embedding_and_saves_once(self, populated):
        chunks = populated.get_chunks()
        import numpy as np

        target, other = chunks[0]["doc_id"], chunks[1]["doc_id"]
        vectors = populated.index.reconstruct_n(0, populated.index.ntotal).copy()

        with patch.object(populated.embeddings, "embed_documents") as embed, patch.object(
            populated, "_save_to_storage",
        ) as save:
            count = populated.update_chunks_metadata({target: {"source": "moved.txt"}, "missing": {}})

        assert count == 1
        embed.assert_not_called()
        save.assert_called_once()
        assert populated.documents[target]["metadata"] == {"source": "moved.txt", "source_id": "src"}
        assert populated.documents[target]["page_content"] == chunks[0]["text"]
        assert populated.documents[other]["metadata"] == chunks[1]["metadata"]
        assert np.allclose(populated.index.reconstruct_n(0, populated.index.ntotal), vectors)

    def test_a_failed_save_puts_the_metadata_back(self, populated):
        import copy

        target = populated.get_chunks()[0]["doc_id"]
        before = copy.deepcopy(populated.documents[target])
        with patch.object(populated, "_save_to_storage", side_effect=OSError("disk full")):
            with pytest.raises(OSError):
                populated.update_chunks_metadata({target: {"source": "moved.txt"}})
        assert populated.documents[target] == before


@pytest.mark.unit
class TestFaissUpdateChunk:
    def test_clears_parent_metadata_without_embedding(self, make_store):
        store = make_store(docs_init=[
            _SeedDoc("first child", {"parent_text": "parent", "source": "doc.txt"}),
            _SeedDoc("second child", {"parent_text": "parent", "source": "doc.txt"}),
        ])
        ids = [chunk["doc_id"] for chunk in store.get_chunks()]
        embed = Mock(wraps=store.embeddings.embed_documents)
        store.embeddings.embed_documents = embed

        updated = store.clear_parent_text(ids)

        assert updated == [(chunk_id, chunk_id) for chunk_id in ids]
        assert all("parent_text" not in chunk["metadata"] for chunk in store.get_chunks())
        embed.assert_not_called()

    def test_keeps_id_and_position(self, populated):
        before = [c["doc_id"] for c in populated.get_chunks()]
        target = before[1]

        returned = populated.update_chunk(target, "Redis caches things.", {"source": "cache.txt"})

        assert returned == target
        chunks = populated.get_chunks()
        assert [c["doc_id"] for c in chunks] == before
        assert chunks[1]["text"] == "Redis caches things."
        assert chunks[1]["metadata"] == {"source": "cache.txt", "source_id": "src"}
        assert populated.documents[target] == {
            "page_content": "Redis caches things.",
            "metadata": {"source": "cache.txt", "source_id": "src"},
        }

    def test_keeps_its_own_source_id(self, make_store):
        store = make_store(source_id="docsgpt/indexes/src/", docs_init=[_SeedDoc("Paris.", {"source": "geo.txt"})])
        target = store.get_chunks()[0]["doc_id"]

        store.update_chunk(target, "Redis caches things.", {"source": "cache.txt", "source_id": "other"})

        assert store.documents[target]["metadata"] == {"source": "cache.txt", "source_id": "src"}

    def test_replaces_the_vector_and_keeps_rows_consistent(self, populated):
        target = populated.get_chunks()[0]["doc_id"]

        populated.update_chunk(target, "Redis caches things.", {})

        _assert_rows_match_documents(populated)
        # The old "Paris" vector is gone and the neutral query finds the edit.
        assert "Paris" not in str(populated.search("Paris", k=1)[0])
        assert "Redis" in str(populated.search("something neutral", k=1)[0])

    def test_saves_once(self, populated):
        target = populated.get_chunks()[0]["doc_id"]
        with patch.object(populated, "_save_to_storage") as save:
            populated.update_chunk(target, "Redis caches things.", {})
        save.assert_called_once()

    def test_embedding_failure_leaves_the_chunk_untouched(self, populated):
        chunks_before = populated.get_chunks()
        mapping_before = dict(populated.index_to_docstore_id)
        target = chunks_before[1]["doc_id"]

        with patch.object(
            populated.embeddings, "embed_documents", side_effect=RuntimeError("embed down")
        ), patch.object(populated, "_save_to_storage") as save:
            with pytest.raises(RuntimeError):
                populated.update_chunk(target, "Redis caches things.", {})

        assert populated.get_chunks() == chunks_before
        assert populated.index_to_docstore_id == mapping_before
        assert populated.index.ntotal == 3
        save.assert_not_called()

    def test_unknown_id_raises(self, populated):
        with pytest.raises(KeyError):
            populated.update_chunk("nope", "text", {})
        assert populated.index.ntotal == 3

    @pytest.mark.parametrize("sidecar", ["json", "pickle"])
    def test_survives_save_and_reload(self, populated, make_store, tmp_path, sidecar):
        before = [c["doc_id"] for c in populated.get_chunks()]
        target = before[1]
        populated.update_chunk(target, "Redis caches things.", {"source": "cache.txt"})

        if sidecar == "pickle":
            (tmp_path / "indexes" / "src" / "index.json").unlink()
        reloaded = make_store()

        chunks = reloaded.get_chunks()
        assert [c["doc_id"] for c in chunks] == before
        assert chunks[1]["text"] == "Redis caches things."
        assert chunks[1]["metadata"] == {"source": "cache.txt", "source_id": "src"}
        _assert_rows_match_documents(reloaded)
        assert "Redis" in str(reloaded.search("something neutral", k=1)[0])


@pytest.mark.unit
class TestFaissDeleteChunks:
    def test_deletes_several_chunks_with_one_save(self, populated):
        ids = {c["metadata"]["source"]: c["doc_id"] for c in populated.get_chunks()}
        with patch.object(populated, "_save_to_storage") as save:
            deleted = populated.delete_chunks([ids["geo.txt"], ids["db.txt"], "missing"])

        assert deleted == 2
        save.assert_called_once()
        assert [c["metadata"]["source"] for c in populated.get_chunks()] == ["queue.txt"]
        _assert_rows_match_documents(populated)

    def test_nothing_to_delete_saves_nothing(self, populated):
        with patch.object(populated, "_save_to_storage") as save:
            assert populated.delete_chunks(["missing"]) == 0
        save.assert_not_called()

    def test_delete_by_source_path_saves_once(self, populated):
        populated.add_chunk("More geography.", {"source": "geo.txt"})
        with patch.object(populated, "_save_to_storage") as save:
            assert populated.delete_chunks_by_source_path("geo.txt") == 2
        save.assert_called_once()


@pytest.mark.unit
class TestFaissAddChunks:
    def test_adds_several_chunks_with_one_save(self, populated):
        with patch.object(populated, "_save_to_storage") as save:
            ids = populated.add_chunks(
                ["Redis caches things.", "Kafka streams things."],
                [{"source": "cache.txt"}, {"source": "stream.txt", "source_id": "other"}],
            )

        save.assert_called_once()
        assert len(ids) == 2
        stored = {c["doc_id"]: c["metadata"] for c in populated.get_chunks()}
        assert stored[ids[0]]["source"] == "cache.txt"
        # Each keeps this index's source, as add_chunk does.
        assert stored[ids[1]]["source_id"] != "other"
        _assert_rows_match_documents(populated)

    def test_nothing_to_add_saves_nothing(self, populated):
        with patch.object(populated, "_save_to_storage") as save:
            assert populated.add_chunks([], []) == []
        save.assert_not_called()

    def test_a_failed_save_takes_the_chunks_back_out(self, populated):
        before = [c["doc_id"] for c in populated.get_chunks()]
        with patch.object(populated, "_save_to_storage", side_effect=OSError("disk full")):
            with pytest.raises(OSError):
                populated.add_chunks(["Redis caches things."], [{"source": "cache.txt"}])

        assert [c["doc_id"] for c in populated.get_chunks()] == before
        _assert_rows_match_documents(populated)


class _FlakyStorage(LocalStorage):
    """Local storage that refuses writes of the files named in ``refuse``, and all writes after ``ok_writes`` more."""

    def __init__(self, base_dir):
        super().__init__(base_dir=base_dir)
        self.ok_writes = None
        self.refuse = set()
        self.written = []

    def save_file(self, file_data, path, **kwargs):
        name = path.rsplit("/", 1)[-1]
        if name in self.refuse:
            raise OSError(f"storage refused {name}")
        if self.ok_writes is not None:
            if self.ok_writes <= 0:
                raise OSError("storage write failed")
            self.ok_writes -= 1
        self.written.append(name)
        return super().save_file(file_data, path, **kwargs)


@pytest.fixture
def flaky(tmp_path):
    return _FlakyStorage(str(tmp_path))


@pytest.fixture
def flaky_store(flaky, make_store):
    store = make_store(flaky, docs_init=_seed_docs())
    store.save_local()
    flaky.written.clear()
    return store


def _ids_by_source(store):
    return {c["metadata"]["source"]: c["doc_id"] for c in store.get_chunks()}


@pytest.mark.unit
class TestFaissSaveIsNeverMisaligned:
    """index.faiss and its sidecar are separate files; a save that stops between them must not pair rows wrongly."""

    def test_the_json_sidecar_is_written_last_and_names_its_index(self, flaky_store, flaky, tmp_path):
        flaky_store.delete_chunks([_ids_by_source(flaky_store)["geo.txt"]])

        assert flaky.written == ["index.pkl", "index.faiss", "index.json"]
        payload = json.loads((tmp_path / "indexes" / "src" / "index.json").read_text())
        import hashlib

        index_bytes = (tmp_path / "indexes" / "src" / "index.faiss").read_bytes()
        assert payload["index_sha256"] == hashlib.sha256(index_bytes).hexdigest()

    @pytest.mark.parametrize("ok_writes", [0, 1, 2])
    def test_a_delete_whose_save_stops_part_way_reloads_consistently(
        self, flaky_store, flaky, make_store, ok_writes,
    ):
        geo = _ids_by_source(flaky_store)["geo.txt"]
        flaky.ok_writes = ok_writes

        with pytest.raises(OSError):
            flaky_store.delete_chunks([geo])

        # The loaded store is back as it was, so a caller relisting it learns nothing was deleted.
        assert geo in flaky_store.documents
        _assert_rows_match_documents(flaky_store)
        flaky.ok_writes = None
        reloaded = make_store(flaky)
        _assert_rows_match_documents(reloaded)
        hit = reloaded.search_with_scores("q", k=1, query_vector=[0.0, 0.0, 1.0])[0][0]
        assert "Celery" in hit.page_content

    @pytest.mark.parametrize("ok_writes", [0, 1, 2])
    def test_an_update_whose_save_stops_part_way_reloads_consistently(
        self, flaky_store, flaky, make_store, ok_writes,
    ):
        geo = _ids_by_source(flaky_store)["geo.txt"]
        flaky.ok_writes = ok_writes

        with pytest.raises(OSError):
            flaky_store.update_chunk(geo, "Celery workers in Paris? No: about celery.", {"source": "geo.txt"})

        assert flaky_store.documents[geo]["page_content"] == "The capital of France is Paris."
        _assert_rows_match_documents(flaky_store)
        flaky.ok_writes = None
        _assert_rows_match_documents(make_store(flaky))

    def test_a_failed_save_is_undone_in_storage_when_it_can_be(self, flaky_store, flaky, make_store):
        geo = _ids_by_source(flaky_store)["geo.txt"]
        flaky.ok_writes = 2  # pkl + index written, json refused; the undo's writes then go through

        def recover(*a, **k):
            flaky.ok_writes = None

        real_save = flaky.save_file

        def save_file(file_data, path, **kwargs):
            try:
                return real_save(file_data, path, **kwargs)
            except OSError:
                recover()
                raise

        flaky.save_file = save_file
        with pytest.raises(OSError):
            flaky_store.delete_chunks([geo])

        reloaded = make_store(flaky)
        assert geo in reloaded.documents
        _assert_rows_match_documents(reloaded)

    def test_a_stale_json_sidecar_falls_back_to_the_pickle_that_matches(self, flaky_store, flaky, make_store,
                                                                        tmp_path):
        # A sync's upload stores index.faiss + index.pkl and leaves the json an earlier edit wrote.
        folder = tmp_path / "indexes" / "src"
        stale_json = (folder / "index.json").read_bytes()
        flaky_store.delete_chunks([_ids_by_source(flaky_store)["geo.txt"]])
        (folder / "index.json").write_bytes(stale_json)

        reloaded = make_store(flaky)

        assert sorted(_ids_by_source(reloaded)) == ["db.txt", "queue.txt"]
        _assert_rows_match_documents(reloaded)

    def test_a_sidecar_storage_could_not_read_for_now_falls_back_to_the_pickle(self, flaky_store, flaky, make_store):
        real_get = flaky.get_file

        def get_file(path):
            if path.endswith("index.json"):
                raise TimeoutError("read timed out")
            return real_get(path)

        flaky.get_file = get_file
        reloaded = make_store(flaky)

        assert reloaded._paired_sidecar == "index.pkl"
        _assert_rows_match_documents(reloaded)

    def test_sidecars_storage_could_not_read_are_no_index_out_of_step(self, flaky_store, flaky, make_store):
        """A read that timed out may pass next time: it must not read as an index that can never be read."""
        real_get = flaky.get_file

        def get_file(path):
            if not path.endswith("index.faiss"):
                raise TimeoutError("read timed out")
            return real_get(path)

        flaky.get_file = get_file
        with pytest.raises(Exception) as raised:
            make_store(flaky)

        chain, error = [], raised.value
        while error is not None:
            chain.append(error)
            error = error.__cause__ or error.__context__
        assert any(isinstance(e, TimeoutError) for e in chain)
        assert not any(isinstance(e, (ValueError, FileNotFoundError)) for e in chain)

    def test_an_index_that_matches_no_sidecar_fails_loudly(self, flaky_store, flaky, make_store, tmp_path):
        folder = tmp_path / "indexes" / "src"
        old_pkl = (folder / "index.pkl").read_bytes()
        old_json = json.loads((folder / "index.json").read_text())
        flaky_store.delete_chunks([_ids_by_source(flaky_store)["geo.txt"]])
        (folder / "index.pkl").write_bytes(old_pkl)
        # A sidecar from before sidecars named their index: only the row count can be checked.
        old_json.pop("index_sha256", None)
        (folder / "index.json").write_text(json.dumps(old_json))

        with pytest.raises(Exception, match="out of step"):
            make_store(flaky)


class _CappedEmbeddings(_FakeEmbeddings):
    """Records each request's size and refuses one over ``cap`` inputs, as a remote provider does."""

    def __init__(self, cap):
        self.cap = cap
        self.calls = []

    def embed_documents(self, documents):
        self.calls.append(len(documents))
        if len(documents) > self.cap:
            raise RuntimeError(f"400: {len(documents)} inputs in one request")
        return super().embed_documents(documents)


@pytest.mark.unit
class TestFaissEmbedsInBatches:
    """A long page's chunks go to the embeddings provider in EMBEDDINGS_BATCH_SIZE slices, then one save."""

    @pytest.fixture
    def capped(self, populated, monkeypatch):
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "EMBEDDINGS_BATCH_SIZE", 2)
        populated.embeddings = _CappedEmbeddings(cap=2)
        return populated

    def test_add_chunks_embeds_in_slices_and_saves_once(self, capped):
        texts = [f"Paris fact {i}" for i in range(5)]
        with patch.object(capped, "_save_to_storage") as save:
            ids = capped.add_chunks(texts, [{"source": "big.html"}] * 5)

        assert capped.embeddings.calls == [2, 2, 1]
        save.assert_called_once()
        assert len(ids) == 5 and capped.index.ntotal == 8
        assert [capped.documents[i]["page_content"] for i in ids] == texts
        _assert_rows_match_documents(capped)

    def test_add_texts_embeds_in_slices(self, capped):
        ids = capped.add_texts([f"Celery fact {i}" for i in range(3)], [{}] * 3)

        assert capped.embeddings.calls == [2, 1]
        assert len(ids) == 3 and capped.index.ntotal == 6
        _assert_rows_match_documents(capped)

    def test_a_failed_slice_adds_nothing(self, capped):
        before = [c["doc_id"] for c in capped.get_chunks()]
        real = capped.embeddings.embed_documents

        def fail_second(documents):
            if len(capped.embeddings.calls) == 1:
                capped.embeddings.calls.append(len(documents))
                raise RuntimeError("provider unavailable")
            return real(documents)

        capped.embeddings.embed_documents = fail_second
        with patch.object(capped, "_save_to_storage") as save:
            with pytest.raises(RuntimeError, match="provider unavailable"):
                capped.add_chunks([f"t{i}" for i in range(4)], [{}] * 4)

        save.assert_not_called()
        assert [c["doc_id"] for c in capped.get_chunks()] == before
        assert capped.index.ntotal == 3


@pytest.fixture
def legacy(flaky, flaky_store, tmp_path):
    """Storage holding an index from before index.json: index.faiss and index.pkl only."""
    (tmp_path / "indexes" / "src" / "index.json").unlink()
    return flaky


def _edit_geo(store, text="About celery instead."):
    store.update_chunk(_ids_by_source(store)["geo.txt"], text, {"source": "geo.txt"})


@pytest.mark.unit
class TestFaissSaveOverAnUnnamedPair:
    """A pickle is checked on its row count alone, so a save must not replace it while no index.json names the
    stored index.faiss: an edit keeps the row count and moves rows, and the pair would read silently wrong."""

    def test_a_legacy_index_is_saved_json_first_then_json_last(self, legacy, make_store):
        store = make_store(legacy)
        _edit_geo(store)
        _edit_geo(store, "Celery again.")

        assert legacy.written == ["index.json", "index.faiss", "index.pkl", "index.pkl", "index.faiss", "index.json"]
        _assert_rows_match_documents(make_store(legacy))

    @pytest.mark.parametrize("refused", ["index.faiss", "index.pkl"])
    def test_a_save_of_a_legacy_index_that_stops_part_way_reloads_consistently(
        self, legacy, make_store, refused,
    ):
        store = make_store(legacy)
        legacy.refuse = {refused}  # the undo's save is refused too

        with pytest.raises(OSError):
            _edit_geo(store)

        legacy.refuse = set()
        _assert_rows_match_documents(make_store(legacy))

    def test_a_save_after_a_stale_json_that_stops_part_way_reloads_consistently(
        self, legacy, make_store, tmp_path,
    ):
        # index.faiss and index.pkl from one save, index.json from an older one: the pickle is what pairs.
        folder = tmp_path / "indexes" / "src"
        make_store(legacy).save_local()
        stale_json = (folder / "index.json").read_bytes()
        _edit_geo(make_store(legacy))
        (folder / "index.json").write_bytes(stale_json)
        store = make_store(legacy)
        legacy.refuse = {"index.faiss"}

        with pytest.raises(OSError):
            store.update_chunk(_ids_by_source(store)["db.txt"], "Celery, not a database.", {"source": "db.txt"})

        legacy.refuse = set()
        reloaded = make_store(legacy)
        _assert_rows_match_documents(reloaded)
        assert "celery" in reloaded.documents[_ids_by_source(reloaded)["geo.txt"]]["page_content"]

    def test_a_failed_save_is_retried_in_the_order_its_files_allow(self, flaky, flaky_store, make_store):
        # Stopped before index.json: index.faiss and index.pkl are the new pair, the json still names the old index.
        storage = flaky
        store = make_store(storage)
        storage.refuse = {"index.json"}
        with pytest.raises(OSError):
            _edit_geo(store)
        storage.refuse = {"index.faiss"}

        with pytest.raises(OSError):
            store.update_chunk(_ids_by_source(store)["db.txt"], "Celery, not a database.", {"source": "db.txt"})

        storage.refuse = set()
        _assert_rows_match_documents(make_store(storage))

    def test_a_fresh_build_over_a_legacy_index_that_stops_part_way_reloads_consistently(
        self, legacy, make_store,
    ):
        rebuilt = make_store(legacy, docs_init=list(reversed(_seed_docs())))
        legacy.refuse = {"index.faiss"}

        with pytest.raises(OSError):
            rebuilt.save_local()

        legacy.refuse = set()
        _assert_rows_match_documents(make_store(legacy))

    @pytest.mark.parametrize("upload", [False, True], ids=["fresh-build", "upload"])
    @pytest.mark.parametrize("fingerprint", [True, False], ids=["fingerprinted-json", "legacy-json"])
    def test_rebuild_preserves_the_pickle_when_the_existing_json_is_stale(
        self, tmp_path, flaky, flaky_store, make_store, upload, fingerprint,
    ):
        from docsgpt.vectorstore.faiss import store_uploaded_index

        storage = flaky
        folder = tmp_path / "indexes" / "src"
        stale_json = json.loads((folder / "index.json").read_text())
        current = make_store(storage)
        if fingerprint:
            _edit_geo(current)
        else:
            # Before fingerprints, only a different row count reveals the stale JSON.
            stale_json.pop("index_sha256")
            current.delete_chunk(_ids_by_source(current)["geo.txt"])
        # A preceding upload stopped after index.faiss, before its JSON sidecar.
        (folder / "index.json").write_text(json.dumps(stale_json))
        rebuilt = make_store(storage, docs_init=list(reversed(_seed_docs())))
        storage.refuse = {"index.faiss"}

        with pytest.raises(OSError):
            if upload:
                export = tmp_path / "export"
                rebuilt._write_index_files(str(export))
                store_uploaded_index(
                    storage, "indexes/src", (export / "index.faiss").read_bytes(), (export / "index.pkl").read_bytes(),
                )
            else:
                rebuilt.save_local()

        storage.refuse = set()
        _assert_rows_match_documents(make_store(storage))

    @pytest.mark.parametrize("upload", [False, True], ids=["fresh-build", "upload"])
    def test_an_unreadable_stored_index_does_not_stop_its_replacement(
        self, tmp_path, flaky, flaky_store, make_store, upload,
    ):
        from docsgpt.vectorstore.faiss import store_uploaded_index

        storage = flaky
        folder = tmp_path / "indexes" / "src"
        legacy_json = json.loads((folder / "index.json").read_text())
        legacy_json.pop("index_sha256")
        (folder / "index.json").write_text(json.dumps(legacy_json))
        (folder / "index.faiss").write_bytes(b"not an index")
        rebuilt = make_store(storage, docs_init=list(reversed(_seed_docs())))

        if upload:
            export = tmp_path / "export"
            rebuilt._write_index_files(str(export))
            store_uploaded_index(
                storage, "indexes/src", (export / "index.faiss").read_bytes(), (export / "index.pkl").read_bytes(),
            )
        else:
            rebuilt.save_local()

        _assert_rows_match_documents(make_store(storage))


class _ReadHookStorage(LocalStorage):
    """Local storage that runs ``hook`` once as the named file is first read: after it for
    index.faiss (the reader holds the old index), before it for anything else (the reader gets the new file)."""

    def __init__(self, base_dir):
        super().__init__(base_dir=base_dir)
        self.hook_on = None
        self.hook = None

    def get_file(self, path):
        import io

        name = path.rsplit("/", 1)[-1]
        if self.hook is None or name != self.hook_on:
            return super().get_file(path)
        hook, self.hook = self.hook, None
        if name != "index.faiss":
            hook()
            return super().get_file(path)
        data = super().get_file(path).read()
        hook()
        return io.BytesIO(data)


@pytest.mark.unit
class TestFaissLoadDuringASave:
    """A reader takes no lock: a save landing between its reads must not pair one save's index with another's rows."""

    def _editor(self, storage, make_store):
        return lambda: _edit_geo(make_store(storage))

    def test_an_index_read_just_before_a_save_is_read_again(self, tmp_path, make_store):
        storage = _ReadHookStorage(str(tmp_path))
        make_store(storage, docs_init=_seed_docs()).save_local()
        storage.hook_on, storage.hook = "index.faiss", self._editor(storage, make_store)

        reader = make_store(storage)

        _assert_rows_match_documents(reader)
        assert "celery" in reader.documents[_ids_by_source(reader)["geo.txt"]]["page_content"]

    def test_a_legacy_index_saved_while_its_pickle_is_read_is_read_again(self, tmp_path, make_store):
        storage = _ReadHookStorage(str(tmp_path))
        make_store(storage, docs_init=_seed_docs()).save_local()
        (tmp_path / "indexes" / "src" / "index.json").unlink()
        storage.hook_on, storage.hook = "index.pkl", self._editor(storage, make_store)

        reader = make_store(storage)

        _assert_rows_match_documents(reader)


@pytest.mark.unit
class TestStoreUploadedIndex:
    """What /api/upload_index stores: the worker's index.faiss and index.pkl, plus an index.json naming them."""

    def _upload(self, storage, tmp_path, make_store, docs):
        from docsgpt.vectorstore.faiss import store_uploaded_index

        built = make_store(storage, docs_init=docs)
        folder = tmp_path / "built"
        built._write_index_files(str(folder))
        store_uploaded_index(
            storage, "indexes/src", (folder / "index.faiss").read_bytes(), (folder / "index.pkl").read_bytes(),
        )

    def test_the_upload_loads_through_its_json(self, legacy, tmp_path, make_store):
        self._upload(legacy, tmp_path, make_store, list(reversed(_seed_docs())))

        reloaded = make_store(legacy)

        assert reloaded._paired_sidecar == "index.json"
        _assert_rows_match_documents(reloaded)

    @pytest.mark.parametrize("named", [False, True])
    @pytest.mark.parametrize("refused", ["index.json", "index.faiss", "index.pkl"])
    def test_an_upload_that_stops_part_way_reloads_consistently(
        self, legacy, tmp_path, make_store, named, refused,
    ):
        if named:
            make_store(legacy).save_local()
        legacy.refuse = {refused}

        with pytest.raises(OSError):
            self._upload(legacy, tmp_path, make_store, list(reversed(_seed_docs())))

        legacy.refuse = set()
        _assert_rows_match_documents(make_store(legacy))

    def test_an_unreadable_pickle_stores_nothing(self, legacy):
        from docsgpt.vectorstore.faiss import store_uploaded_index

        with pytest.raises(ValueError, match="not a FAISS sidecar"):
            store_uploaded_index(legacy, "indexes/src", b"faiss", b"not a pickle")

        assert legacy.written == []


def _norm_docs():
    """Three seed docs plus one whose vector is not unit length ([0.5, 0.5, 0.5])."""
    return [*_seed_docs(), _SeedDoc("Something else.", {"source": "other.txt"})]


@pytest.mark.unit
class TestFaissScores:
    """D24: an index of unit vectors reports cosine (1 - d²/2) and honours the threshold; others keep L2."""

    def test_unit_vectors_report_cosine(self, populated):
        scored = populated.search_with_scores("Paris", k=3)
        assert populated.score_kind == "cosine_similarity"
        assert scored[0][1] == pytest.approx(1.0, abs=1e-5)
        assert [s for _, s in scored[1:]] == pytest.approx([0.0, 0.0], abs=1e-5)

    def test_unit_vectors_honour_the_threshold(self, populated):
        assert [d.page_content for d in populated.search("Paris", k=3, score_threshold=0.8)] == [
            "The capital of France is Paris.",
        ]

    def test_a_query_of_any_length_reports_its_cosine(self, populated):
        """The query is normalised before the search, so ``1 - d²/2`` is the cosine for it too."""
        scaled = populated.search_with_scores("x", k=3, query_vector=[2.0, 0.0, 0.0])
        assert [s for _, s in scaled] == pytest.approx([1.0, 0.0, 0.0], abs=1e-5)
        tilted = populated.search_with_scores("x", k=1, query_vector=[3.0, 4.0, 0.0])
        assert tilted[0][1] == pytest.approx(0.8, abs=1e-5)

        kept = populated.search("x", k=3, score_threshold=0.6, query_vector=[2.0, 0.0, 0.0])
        assert [d.page_content for d in kept] == ["The capital of France is Paris."]
        kept = populated.search("x", k=3, score_threshold=0.5, query_vector=[3.0, 4.0, 0.0])
        assert [d.page_content for d in kept] == ["Postgres is a relational database.", "The capital of France is Paris."]
        assert populated.search("x", k=3, score_threshold=0.9, query_vector=[3.0, 4.0, 0.0]) == []

    def test_a_zero_query_scores_zero(self, populated):
        scored = populated.search_with_scores("x", k=3, query_vector=[0.0, 0.0, 0.0])
        assert [s for _, s in scored] == [0.0, 0.0, 0.0]
        assert populated.search("x", k=3, score_threshold=0.1, query_vector=[0.0, 0.0, 0.0]) == []

    def test_a_query_on_an_unnormalised_index_is_not_normalised(self, make_store):
        store = make_store(docs_init=_norm_docs())
        scored = store.search_with_scores("x", k=1, query_vector=[2.0, 0.0, 0.0])
        assert scored[0][1] == pytest.approx(1.0, abs=1e-5)  # L2² from [1, 0, 0]

    def test_hits_carry_their_chunk_id(self, populated):
        ids = {c["text"]: c["doc_id"] for c in populated.get_chunks()}
        for doc, _ in populated.search_with_scores("Paris", k=3):
            assert doc.doc_id == ids[doc.page_content]

    def test_adding_an_unnormalised_vector_falls_back_to_distance(self, populated, make_store):
        populated.add_chunk("Something else.", {})
        assert populated.score_kind == "l2_distance"
        assert make_store().score_kind == "l2_distance"

    def test_an_edit_to_an_unnormalised_vector_falls_back_to_distance(self, populated):
        chunk = populated.get_chunks()[0]
        populated.update_chunk(chunk["doc_id"], "Something else.", chunk["metadata"])
        assert populated.score_kind == "l2_distance"

    def test_editing_the_one_unnormalised_vector_back_to_unit_reports_cosine(self, make_store):
        store = make_store(docs_init=_norm_docs())
        store.save_local()
        odd = next(c for c in store.get_chunks() if c["text"] == "Something else.")

        store.update_chunk(odd["doc_id"], "More about Paris.", odd["metadata"])

        assert store.score_kind == "cosine_similarity"
        assert make_store().score_kind == "cosine_similarity"

    def test_deleting_the_one_unnormalised_vector_reports_cosine(self, make_store):
        store = make_store(docs_init=_norm_docs())
        store.save_local()
        odd = next(c for c in store.get_chunks() if c["text"] == "Something else.")

        assert store.delete_chunk(odd["doc_id"]) is True

        assert store.score_kind == "cosine_similarity"
        assert make_store().score_kind == "cosine_similarity"

    def test_deleting_one_of_two_unnormalised_vectors_keeps_distance(self, make_store):
        store = make_store(docs_init=[*_norm_docs(), _SeedDoc("Yet another thing.", {})])
        store.save_local()
        odd = next(c for c in store.get_chunks() if c["text"] == "Something else.")

        store.delete_chunk(odd["doc_id"])

        assert store.score_kind == "l2_distance"
        assert make_store().score_kind == "l2_distance"

    def test_a_unit_index_is_not_read_back_on_an_edit_or_delete(self, populated):
        from docsgpt.vectorstore import faiss

        chunks = populated.get_chunks()
        with patch.object(faiss, "_index_has_unit_vectors", side_effect=AssertionError("read the index back")):
            populated.update_chunk(chunks[0]["doc_id"], "Paris again.", chunks[0]["metadata"])
            populated.delete_chunk(chunks[1]["doc_id"])
        assert populated.score_kind == "cosine_similarity"

    def test_the_sidecar_records_it_at_build(self, populated, make_store, tmp_path):
        from docsgpt.vectorstore import faiss

        payload = json.loads((tmp_path / "indexes" / "src" / "index.json").read_text())
        assert payload["unit_vectors"] is True
        with patch.object(faiss, "_index_has_unit_vectors", side_effect=AssertionError("checked again")):
            assert make_store().score_kind == "cosine_similarity"

    def test_an_unnormalised_index_records_false(self, make_store, tmp_path):
        make_store(docs_init=_norm_docs()).save_local()
        payload = json.loads((tmp_path / "indexes" / "src" / "index.json").read_text())
        assert payload["unit_vectors"] is False

    @pytest.mark.parametrize("sidecar", ["json", "pickle"])
    def test_an_older_index_is_checked_once_on_load(self, populated, make_store, tmp_path, sidecar):
        from docsgpt.vectorstore import faiss

        folder = tmp_path / "indexes" / "src"
        if sidecar == "json":
            payload = json.loads((folder / "index.json").read_text())
            del payload["unit_vectors"]
            (folder / "index.json").write_text(json.dumps(payload))
        else:
            (folder / "index.json").unlink()
        faiss._UNIT_VECTORS_BY_INDEX.clear()
        check = Mock(wraps=faiss._index_has_unit_vectors)
        with patch.object(faiss, "_index_has_unit_vectors", check):
            assert make_store().score_kind == "cosine_similarity"
            assert make_store().score_kind == "cosine_similarity"
        assert check.call_count == 1

    def test_an_upload_records_it(self, storage, tmp_path, make_store):
        from docsgpt.vectorstore.faiss import store_uploaded_index

        built = make_store(docs_init=_norm_docs())
        folder = tmp_path / "built"
        built._write_index_files(str(folder))
        store_uploaded_index(
            storage, "indexes/src", (folder / "index.faiss").read_bytes(), (folder / "index.pkl").read_bytes(),
        )
        payload = json.loads((tmp_path / "indexes" / "src" / "index.json").read_text())
        assert payload["unit_vectors"] is False

    @staticmethod
    def _flat_index(rows):
        import faiss as faiss_lib
        import numpy as np

        array = np.asarray(rows, dtype=np.float32)
        index = faiss_lib.IndexFlatL2(array.shape[1])
        index.add(array)
        return index, array

    @pytest.mark.parametrize("odd_row", [None, 0, 4, 9])
    @pytest.mark.parametrize("length", [1.0 + 0.9e-3, 1.0 - 0.9e-3, 1.0 + 1.1e-3, 1.0 - 1.1e-3, 2.0, 0.0])
    @pytest.mark.parametrize("budget", [1, 48, 64, 10_000])
    def test_the_index_check_reads_slices_sized_by_bytes_with_the_same_answer(
        self, monkeypatch, odd_row, length, budget,
    ):
        """A tiny byte budget gives the answer one whole-index norm gives, for any row across slice boundaries."""
        import numpy as np

        from docsgpt.vectorstore import faiss

        rng = np.random.default_rng(7)
        rows = rng.normal(size=(10, 4))
        rows /= np.linalg.norm(rows, axis=1, keepdims=True)
        if odd_row is not None:
            rows[odd_row] *= length
        index, array = self._flat_index(rows)
        whole = bool(np.all(np.abs(np.linalg.norm(array, axis=1) - 1.0) <= faiss.UNIT_NORM_TOLERANCE))

        monkeypatch.setattr(faiss, "_UNIT_CHECK_BYTES", budget)
        reads = []
        real_reconstruct = index.reconstruct_n
        monkeypatch.setattr(index, "reconstruct_n", lambda start, n: reads.append(n) or real_reconstruct(start, n))

        assert faiss._index_has_unit_vectors(index) is whole
        assert whole is (odd_row is None or abs(length - 1.0) < 1e-3)
        rows_per_slice = max(1, budget // (4 * 4))
        assert reads and max(reads) == min(rows_per_slice, 10)

    def test_the_vector_check_keeps_its_tolerance(self):
        from docsgpt.vectorstore import faiss

        assert faiss._vectors_are_unit([[1.0 + 0.9e-3, 0.0]]) is True
        assert faiss._vectors_are_unit([[1.0 + 1.1e-3, 0.0]]) is False
        assert faiss._vectors_are_unit([[0.6, 0.8], [0.0, 1.0]]) is True
        assert faiss._vectors_are_unit([]) is True
        assert faiss._vectors_are_unit([[0.0, 0.0]]) is False


@pytest.mark.unit
class TestFaissSidecarValues:
    def test_dates_and_other_values_serialise_instead_of_failing_the_save(self, make_store, tmp_path):
        import datetime
        import decimal
        import uuid

        store = make_store(docs_init=_seed_docs())
        when = datetime.datetime(2026, 12, 5, 10, 30, tzinfo=datetime.timezone.utc)
        ident = uuid.UUID(int=7)
        store.add_chunk("About Paris.", {
            "at": when, "day": datetime.date(2026, 12, 5), "amount": decimal.Decimal("1.50"),
            "id": ident, "tags": {"b"}, "nested": {"at": when},
        })
        store.save_local()

        payload = json.loads((tmp_path / "indexes" / "src" / "index.json").read_text())
        [meta] = [d["metadata"] for d in payload["documents"].values() if d["page_content"] == "About Paris."]
        assert meta == {
            "at": "2026-12-05T10:30:00+00:00", "day": "2026-12-05", "amount": "1.50",
            "id": str(ident), "tags": ["b"], "nested": {"at": "2026-12-05T10:30:00+00:00"}, "source_id": "src",
        }
        reloaded = make_store()
        assert reloaded._paired_sidecar == "index.json"
        assert len(reloaded.get_chunks()) == 4

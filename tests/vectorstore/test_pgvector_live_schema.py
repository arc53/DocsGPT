"""Live pgvector end-to-end: boot-owned schema, pure-read queries, pooling.

Runs against the ephemeral pytest-postgresql cluster (never the operator's dev
database) with an 8-dimension stub embeddings model, so a real ``CREATE
EXTENSION vector`` / ``vector(8)`` round trip is exercised in a few seconds.
Skips when the cluster's Postgres has no pgvector build installed.
"""

from __future__ import annotations

import threading
from unittest.mock import patch

import pytest

from docsgpt.storage.db.bootstrap import ensure_vector_schema
from docsgpt.vectorstore import pgvector as pgvector_module
from docsgpt.vectorstore.pgvector import PGVectorStore

# Each test commits (the extension, the schema, its rows) through connections of its own.
pytestmark = [pytest.mark.integration, pytest.mark.fresh_db, pytest.mark.usefixtures("requires_pgvector")]

STUB_DIM = 8


class _StubEmbeddings:
    """Deterministic tiny embeddings; no model download, no network."""

    dimension = STUB_DIM

    def embed_documents(self, texts):
        return [self._vector(float(i + 1)) for i, _ in enumerate(texts)]

    def embed_query(self, query):
        return self._vector(1.0)

    @staticmethod
    def _vector(seed: float):
        vector = [0.0] * STUB_DIM
        vector[0] = seed
        return vector


class _WideStubEmbeddings(_StubEmbeddings):
    dimension = 16


def _dsn(info) -> str:
    password = f":{info.password}" if info.password else ""
    return (
        f"postgresql://{info.user}{password}@{info.host}:{info.port}/{info.dbname}"
    )


def _regclass(conn, name: str):
    """Look a relation up on ``conn``, in a transaction that starts fresh.

    ``to_regclass`` takes no lock, so a negative catalog-cache entry from an
    earlier lookup in the same transaction survives another backend's DDL. A
    new transaction accepts the invalidation.
    """
    conn.rollback()
    with conn.cursor() as cursor:
        cursor.execute("SELECT to_regclass(%s);", (name,))
        return cursor.fetchone()[0]


@pytest.fixture(autouse=True)
def _close_pools():
    """Never leak a pool into another test; the DSN dies with the test DB."""
    yield
    for dsn, pool in list(pgvector_module._POOLS.items()):
        try:
            pool.close()
        except Exception:
            pass
        pgvector_module._POOLS.pop(dsn, None)


@pytest.fixture
def live_dsn(postgresql, monkeypatch):
    """DSN of an empty ephemeral DB, with pgvector proven installable."""
    try:
        with postgresql.cursor() as cursor:
            cursor.execute("CREATE EXTENSION vector;")
        postgresql.rollback()  # leave the database pristine for the hook
    except Exception as exc:
        postgresql.rollback()
        pytest.skip(f"pgvector extension unavailable: {exc}")

    dsn = _dsn(postgresql.info)
    from docsgpt.core import settings as settings_module

    settings = settings_module.settings
    monkeypatch.setattr(settings, "VECTOR_STORE", "pgvector", raising=False)
    monkeypatch.setattr(
        settings, "PGVECTOR_CONNECTION_STRING", dsn, raising=False
    )
    monkeypatch.setattr(settings, "GRAPHRAG_ENABLED", False, raising=False)
    monkeypatch.setattr(settings, "PGVECTOR_IVFFLAT_PROBES", None, raising=False)
    monkeypatch.setattr(settings, "PGVECTOR_POOL_MAX_SIZE", 4, raising=False)
    return dsn


@pytest.fixture
def stub_embeddings():
    """Stand in for the configured model everywhere its width is read.

    ``ensure_vector_schema`` takes the width from the registry rather than by
    constructing the model, so patching only the constructors would leave the
    boot hook sizing the table from whatever EMBEDDINGS_NAME happens to be.
    """
    stub = _StubEmbeddings()
    with patch(
        "docsgpt.vectorstore.base.get_embeddings", return_value=stub
    ), patch(
        "docsgpt.vectorstore.base.build_local_embeddings", return_value=stub
    ), patch(
        "docsgpt.vectorstore.model_registry.dimension_for",
        return_value=STUB_DIM,
    ), patch(
        "docsgpt.vectorstore.base.BaseVectorStore._get_embeddings",
        return_value=stub,
    ):
        yield stub


def _store(dsn, source_id="live-source"):
    return PGVectorStore(source_id=source_id, connection_string=dsn)


class TestBootHookCreatesTheSchema:
    def test_creates_the_table_and_indexes_and_is_idempotent(
        self, live_dsn, postgresql, stub_embeddings
    ):
        ensure_vector_schema()
        ensure_vector_schema()  # second boot must be a no-op

        assert _regclass(postgresql, "documents") is not None
        with postgresql.cursor() as cursor:
            cursor.execute(
                "SELECT indexname FROM pg_indexes WHERE tablename = 'documents';"
            )
            indexes = {row[0] for row in cursor.fetchall()}
        assert "documents_source_id_idx" in indexes
        assert "documents_text_fts_idx" in indexes
        assert PGVectorStore.table_dimension(postgresql) == STUB_DIM

    def test_mismatched_model_width_fails_loudly(self, live_dsn, stub_embeddings):
        ensure_vector_schema()

        wide = _WideStubEmbeddings()
        with patch(
            "docsgpt.vectorstore.base.get_embeddings", return_value=wide
        ), patch(
            "docsgpt.vectorstore.model_registry.dimension_for",
            return_value=wide.dimension,
        ):
            with pytest.raises(RuntimeError) as excinfo:
                ensure_vector_schema()

        message = str(excinfo.value)
        assert f"vector({STUB_DIM})" in message
        assert "16-dim" in message

    def test_creates_graph_tables_when_graphrag_is_enabled(
        self, live_dsn, postgresql, stub_embeddings, monkeypatch
    ):
        from docsgpt.core import settings as settings_module

        monkeypatch.setattr(
            settings_module.settings, "GRAPHRAG_ENABLED", True, raising=False
        )

        ensure_vector_schema()

        for table in (
            "graph_nodes",
            "graph_edges",
            "graph_node_chunks",
            "graph_ingest_progress",
        ):
            assert _regclass(postgresql, table) is not None


class TestNulBytesAreDropped:
    def test_writes_with_nul_in_text_and_metadata_are_stored(self, live_dsn, stub_embeddings):
        ensure_vector_schema()
        store = _store(live_dsn)

        [added] = store.add_texts(["al\x00pha"], [{"title": "T\x00itle", "source": "a.txt"}])
        chunk = store.add_chunk("be\x00ta", {"title": "\x00"})
        store.update_chunk(chunk, "ga\x00mma", {"tags": ["x\x00"]})

        chunks = {c["doc_id"]: c for c in store.get_chunks()}
        assert chunks[added]["text"] == "alpha"
        assert chunks[added]["metadata"]["title"] == "Title"
        assert chunks[chunk]["text"] == "gamma"
        assert chunks[chunk]["metadata"]["tags"] == ["x"]


class TestStoreRoundTrip:
    def test_construction_is_free_and_writes_then_reads_survive(
        self, live_dsn, stub_embeddings
    ):
        ensure_vector_schema()

        store = _store(live_dsn)
        # Construction must not open a connection or build a pool: the
        # retriever makes one of these per source, per request.
        assert store._connection is None
        assert pgvector_module._POOLS == {}

        ids = store.add_texts(
            ["alpha chunk", "beta chunk"],
            [{"source": "a.txt"}, {"source": "b.txt"}],
        )
        assert len(ids) == 2

        results = store.search_with_scores("alpha", k=2)
        assert [doc.page_content for doc, _ in results] == [
            "alpha chunk",
            "beta chunk",
        ]
        assert results[0][1] == pytest.approx(1.0)

        keyword_hits = store.keyword_search("alpha", k=5)
        assert [doc.page_content for doc in keyword_hits] == ["alpha chunk"]

        # The read paths must not leave the pooled connection in a transaction.
        assert store._connection.info.transaction_status.name == "IDLE"
        store.close()
        assert store._connection is None


class TestKeywordSearchFilter:
    def test_a_document_filter_applies_before_the_keyword_limit(self, live_dsn, stub_embeddings):
        ensure_vector_schema()
        store = _store(live_dsn)
        wanted, other = "11111111-1111-5111-8111-111111111111", "22222222-2222-5222-8222-222222222222"
        texts = ["alpha alpha alpha"] * 5 + ["alpha in scope"]
        metadatas = [{"source": "o.txt", "doc_id": other}] * 5 + [{"source": "w.txt", "doc_id": wanted}]
        store.add_texts(texts, metadatas)

        assert all(doc.metadata["doc_id"] == other for doc in store.keyword_search("alpha", k=2))
        hits = store.keyword_search("alpha", k=2, doc_ids=frozenset({wanted}))
        assert [doc.page_content for doc in hits] == ["alpha in scope"]
        store.close()


class TestUpdateChunkInPlace:
    def test_update_keeps_id_and_list_position(self, live_dsn, stub_embeddings):
        ensure_vector_schema()
        store = _store(live_dsn)
        ids = store.add_texts(
            ["first", "second", "third"],
            [{"source": "a.txt"}, {"source": "b.txt"}, {"source": "c.txt"}],
        )

        # Rewrite the first row: an UPDATE writes a new tuple at the heap's
        # end, which an unordered scan would return last.
        assert store.update_chunk(ids[0], "first edited", {"source": "a2.txt"}) == ids[0]

        chunks = store.get_chunks()
        assert [c["doc_id"] for c in chunks] == ids
        assert chunks[0]["text"] == "first edited"
        assert chunks[0]["metadata"] == {"source": "a2.txt", "source_id": "live-source"}
        store.close()

    def test_update_of_another_sources_chunk_is_refused(self, live_dsn, stub_embeddings):
        ensure_vector_schema()
        owner = _store(live_dsn, source_id="owner")
        (chunk_id,) = owner.add_texts(["mine"], [{}])

        intruder = _store(live_dsn, source_id="intruder")
        with pytest.raises(KeyError):
            intruder.update_chunk(chunk_id, "hijack", {})
        intruder.close()

        assert owner.get_chunks()[0]["text"] == "mine"
        owner.close()


class TestChunkByKey:
    def test_finds_a_chunk_by_the_key_retrieval_labels_it_with(self, live_dsn, stub_embeddings):
        from docsgpt.retriever.labels import chunk_key

        ensure_vector_schema()
        store = _store(live_dsn)
        ids = store.add_texts(["Café — Highlands", "other"], [{"source": "a.txt"}, {"source": "b.txt"}])

        found = store.get_chunk_by_key(chunk_key("Café — Highlands"))

        assert found["doc_id"] == ids[0]
        assert found["text"] == "Café — Highlands"
        assert _store(live_dsn, source_id="elsewhere").get_chunk_by_key(chunk_key("other")) is None
        # A re-chunked passage is found by the start of its excerpt.
        assert store.get_chunk_by_key("0" * 32, excerpt="café — high")["doc_id"] == ids[0]
        store.close()


class TestWritePathSafetyNet:
    """A process that never ran the boot hook must still be able to ingest.

    ``register_vector`` raises when the ``vector`` type is absent, which is the
    state of a brand-new database — so the store has to tolerate that, create
    the extension, and re-register before it inserts a vector.
    """

    def test_first_write_bootstraps_a_brand_new_database(
        self, live_dsn, postgresql, stub_embeddings
    ):
        assert _regclass(postgresql, "documents") is None

        store = _store(live_dsn)
        store.add_texts(["alpha chunk"], [{"source": "a.txt"}])


        assert _regclass(postgresql, "documents") is not None
        assert [doc.page_content for doc in store.search("alpha", k=2)] == [
            "alpha chunk"
        ]
        store.close()


class TestPooling:
    def test_concurrent_stores_share_one_pool_and_return_connections(
        self, live_dsn, stub_embeddings
    ):
        ensure_vector_schema()
        seed = _store(live_dsn)
        seed.add_texts(["alpha chunk"], [{"source": "a.txt"}])
        seed.close()

        errors: list[Exception] = []
        hits: list[int] = []

        def _search():
            store = _store(live_dsn)
            try:
                hits.append(len(store.search("alpha", k=2)))
            except Exception as exc:  # surfaced below
                errors.append(exc)
            finally:
                store.close()

        threads = [threading.Thread(target=_search) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)

        assert errors == []
        assert hits == [1, 1]
        assert list(pgvector_module._POOLS) == [live_dsn]
        stats = pgvector_module._POOLS[live_dsn].get_stats()
        assert stats["pool_size"] <= 4
        assert stats["pool_available"] == stats["pool_size"]


class TestStagedRebuildLive:
    """A staged rebuild on a real pgvector table: the swap is one transaction readers never see half of."""

    def _ids(self, conn, source_id):
        conn.rollback()
        with conn.cursor() as cursor:
            cursor.execute("SELECT text, metadata->>'source_id' FROM documents WHERE source_id = %s ORDER BY id", (source_id,))
            return cursor.fetchall()

    def test_the_staged_chunks_replace_the_live_ones(self, live_dsn, postgresql, stub_embeddings):
        ensure_vector_schema()
        live = _store(live_dsn, "live-src")
        live.add_texts(["old a", "old b"], metadatas=[{"source_id": "live-src"}, {"source_id": "live-src"}])
        staging = _store(live_dsn, "live-src:staging")
        staging.add_texts(["new a", "new b", "new c"], metadatas=[{"source_id": "live-src"}] * 3)

        # While the rebuild runs, the live source still answers with its old chunks.
        assert [text for text, _ in self._ids(postgresql, "live-src")] == ["old a", "old b"]

        assert live.promote_staged("live-src:staging", expected=3) == 3

        assert self._ids(postgresql, "live-src") == [("new a", "live-src"), ("new b", "live-src"), ("new c", "live-src")]
        assert self._ids(postgresql, "live-src:staging") == []
        assert [doc.page_content for doc in live.search("anything", k=5)]
        live.close()
        staging.close()

    def test_a_short_staging_set_leaves_the_live_chunks(self, live_dsn, postgresql, stub_embeddings):
        from docsgpt.vectorstore.base import StagedIndexIncomplete

        ensure_vector_schema()
        live = _store(live_dsn, "live-src")
        live.add_texts(["old a"], metadatas=[{}])
        _store(live_dsn, "live-src:staging").add_texts(["new a"], metadatas=[{}])

        with pytest.raises(StagedIndexIncomplete):
            live.promote_staged("live-src:staging", expected=2)

        assert [text for text, _ in self._ids(postgresql, "live-src")] == ["old a"]
        assert [text for text, _ in self._ids(postgresql, "live-src:staging")] == ["new a"]
        live.close()

"""Live GraphRAG retrieval: real graph store, real pool, batched classic fallback.

Runs against the ephemeral pytest-postgresql cluster (never the operator's dev
database) with an 8-dimension stub embeddings model, so the whole
``GraphRAGRetriever._get_data`` path — count batching, PPR over a real graph,
one pooled connection, one ClassicRAG call for the graphless sources — is
exercised end to end in a few seconds. Skips when the cluster's Postgres has no
pgvector build installed.
"""

from __future__ import annotations

import uuid
from unittest.mock import MagicMock, Mock, patch

import pytest

from docsgpt.retriever.graph_rag import GraphRAGRetriever
from docsgpt.vectorstore import pgconn

# Each test commits (the extension, the schema, its rows) through connections of its own.
pytestmark = [pytest.mark.integration, pytest.mark.fresh_db, pytest.mark.usefixtures("requires_pgvector")]

STUB_DIM = 8


class _StubEmbeddings:
    """Deterministic tiny embeddings; no model download, no network."""

    dimension = STUB_DIM

    def embed_documents(self, texts):
        return [self._vector(1.0) for _ in texts]

    def embed_query(self, query):
        return self._vector(1.0)

    @staticmethod
    def _vector(seed: float):
        vector = [0.0] * STUB_DIM
        vector[0] = seed
        return vector


def _dsn(info) -> str:
    password = f":{info.password}" if info.password else ""
    return (
        f"postgresql://{info.user}{password}@{info.host}:{info.port}/{info.dbname}"
    )


@pytest.fixture(autouse=True)
def _close_pools():
    """Never leak a pool into another test; the ephemeral DSN dies with its DB."""
    yield
    for dsn, pool in list(pgconn._POOLS.items()):
        try:
            pool.close()
        except Exception:
            pass
        pgconn._POOLS.pop(dsn, None)


@pytest.fixture
def stub_embeddings():
    stub = _StubEmbeddings()
    with patch(
        "docsgpt.vectorstore.base.get_embeddings", return_value=stub
    ), patch(
        "docsgpt.vectorstore.base.BaseVectorStore._get_embeddings",
        return_value=stub,
    ), patch(
        "docsgpt.retriever.graph_rag.get_embeddings", return_value=stub
    ):
        yield stub


@pytest.fixture
def live_dsn(postgresql, monkeypatch):
    """DSN of an empty ephemeral DB with GraphRAG enabled and pooling on."""
    try:
        with postgresql.cursor() as cursor:
            cursor.execute("CREATE EXTENSION vector;")
        postgresql.commit()
    except Exception as exc:
        postgresql.rollback()
        pytest.skip(f"pgvector extension unavailable: {exc}")

    dsn = _dsn(postgresql.info)
    from docsgpt.core import settings as settings_module

    settings = settings_module.settings
    monkeypatch.setattr(settings, "VECTOR_STORE", "pgvector", raising=False)
    monkeypatch.setattr(settings, "GRAPHRAG_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "PGVECTOR_CONNECTION_STRING", dsn, raising=False)
    monkeypatch.setattr(settings, "PGVECTOR_IVFFLAT_PROBES", None, raising=False)
    monkeypatch.setattr(settings, "PGVECTOR_POOL_MAX_SIZE", 4, raising=False)
    return dsn


def _seed(dsn, graph_source_id):
    """Ingest one chunk and one graph node for ``graph_source_id``."""
    from docsgpt.graphrag.store import GraphStore
    from docsgpt.vectorstore.pgvector import PGVectorStore

    vector_store = PGVectorStore(
        source_id=graph_source_id, connection_string=dsn
    )
    try:
        chunk_ids = vector_store.add_texts(
            ["Ada Lovelace wrote the first algorithm."],
            [{"title": "Ada", "source": "/docs/ada.txt"}],
        )
    finally:
        vector_store.close()

    store = GraphStore(connection_string=dsn)
    try:
        store._ensure_tables()
        node_id = store.upsert_node(
            graph_source_id,
            "Ada Lovelace",
            "ada lovelace",
            "person",
            "A mathematician.",
            _StubEmbeddings._vector(1.0),
        )
        store.link_node_chunk(graph_source_id, node_id, chunk_ids[0])
    finally:
        store.close()
    return chunk_ids[0]


def _retriever(sources):
    with patch(
        "docsgpt.retriever.classic_rag.LLMCreator.create_llm",
        Mock(return_value=MagicMock()),
    ):
        return GraphRAGRetriever(
            source={"question": "who wrote the first algorithm?",
                    "active_docs": list(sources)},
            chat_history=None,
            prompt="",
            chunks=2,
            doc_token_limit=50000,
            model_id="test-model",
            llm_name="openai",
            api_key="fake",
            decoded_token={"sub": "user1"},
        )


class TestGraphRAGRetrieverLive:
    def test_one_pool_one_classic_batch_and_the_connection_goes_back(
        self, live_dsn, stub_embeddings
    ):
        graph_source = str(uuid.uuid4())
        graphless_source = str(uuid.uuid4())
        _seed(live_dsn, graph_source)

        rag = _retriever([graphless_source, graph_source])
        seen = []

        def _classic():
            seen.append(list(rag._classic.vectorstores))
            return [
                {
                    "title": "classic",
                    "text": "classic chunk",
                    "source": graphless_source,
                    "filename": "classic",
                }
            ]

        rag._classic._get_data = Mock(side_effect=_classic)

        docs = rag._get_data()

        # The graphless source is retrieved by exactly one ClassicRAG run.
        assert rag._classic._get_data.call_count == 1
        assert seen == [[graphless_source]]

        # The graph source came back through PPR, not the fallback.
        texts = [doc["text"] for doc in docs]
        assert texts == ["classic chunk", "Ada Lovelace wrote the first algorithm."]
        assert docs[1]["source"] == "/docs/ada.txt"

        # One pool for the DSN, shared with the vector store that seeded it,
        # and the retriever handed its connection back when it finished.
        assert list(pgconn._POOLS) == [live_dsn]
        stats = pgconn._POOLS[live_dsn].get_stats()
        assert stats["pool_size"] <= 4
        assert stats["pool_available"] == stats["pool_size"]

    def test_all_graphless_sources_take_one_classic_call(
        self, live_dsn, stub_embeddings
    ):
        from docsgpt.graphrag.store import GraphStore

        store = GraphStore(connection_string=live_dsn)
        store._ensure_tables()  # tables exist, but no source has a graph
        store.close()

        sources = [str(uuid.uuid4()) for _ in range(3)]
        rag = _retriever(sources)
        seen = []
        rag._classic._get_data = Mock(
            side_effect=lambda: seen.append(list(rag._classic.vectorstores)) or []
        )

        assert rag._get_data() == []
        assert seen == [sources]
        stats = pgconn._POOLS[live_dsn].get_stats()
        assert stats["pool_available"] == stats["pool_size"]


def _seed_evidence(dsn, source_id):
    """One chunk stating a fact, extracted with assertions; returns the chunk text."""
    from docsgpt.graphrag.store import GraphStore
    from docsgpt.vectorstore.pgvector import PGVectorStore

    text = "Acme acquired Globex in 2020."
    vector_store = PGVectorStore(source_id=source_id, connection_string=dsn)
    try:
        [chunk_id] = vector_store.add_texts([text], [{"title": "deals.md", "source": "deals.md"}])
    finally:
        vector_store.close()
    store = GraphStore(connection_string=dsn)
    try:
        store._ensure_tables()
        store.apply_chunk(
            source_id, str(chunk_id),
            [{"name": "Acme", "normalized_name": "acme", "type": "org", "description": "Buyer",
              "evidence": "Acme acquired Globex"},
             {"name": "Globex", "normalized_name": "globex", "type": "org", "description": "Bought"}],
            [{"source": "Acme", "target": "Globex", "type": "acquired", "description": "In 2020.",
              "evidence": "Acme acquired Globex"}],
            {"acme": _StubEmbeddings._vector(1.0), "globex": _StubEmbeddings._vector(0.5)},
        )
    finally:
        store.close()
    return text


class TestGraphEvidenceReachesTheAnswer:
    def test_an_entity_result_carries_ids_and_opens_its_citation(self, live_dsn, stub_embeddings):
        """D38: the graph tool's entity cites its chunk, and the citation's key finds that chunk again."""
        from docsgpt.agents.tools.graph_search import GraphSearchTool
        from docsgpt.vectorstore.pgvector import PGVectorStore

        source_id = str(uuid.uuid4())
        text = _seed_evidence(live_dsn, source_id)
        registry = []
        tool = GraphSearchTool({"source": {"active_docs": [source_id]}, "citation_registry": registry})

        result = tool.execute_action("search_entities", query="who bought Globex", k=2)

        acme = next(line for line in result.splitlines() if line.startswith("- Acme"))
        block = result[result.index(acme):]
        assert f"source={source_id} node=" in block
        assert '[1] deals.md: "Acme acquired Globex"' in block
        vector_store = PGVectorStore(source_id=source_id, connection_string=live_dsn)
        try:
            opened = vector_store.get_chunk_by_key(registry[0]["chunk_key"])
        finally:
            vector_store.close()
        assert opened["text"] == text and registry[0]["source_id"] == source_id

    def test_prefetch_shows_the_relationships_behind_the_chunks_it_returns(self, live_dsn, stub_embeddings):
        source_id = str(uuid.uuid4())
        text = _seed_evidence(live_dsn, source_id)
        rag = _retriever([source_id])
        rag._classic._get_data = Mock(return_value=[])

        docs = rag._get_data()

        [doc] = [doc for doc in docs if doc["text"] == text]
        assert [(r["source"], r["type"], r["target"]) for r in doc["graph_relations"]] == [
            ("Acme", "acquired", "Globex")
        ]

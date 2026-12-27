"""Live pgvector: the hybrid retriever over more lexical-ready sources than the connection pool has slots.

Each source's connection goes back to the pool once its ranking and first
read are done, so a retrieval never holds one per source while it waits for
another. Skips when the ephemeral cluster has no pgvector build.
"""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest

from docsgpt.retriever import hybrid_rag
from docsgpt.retriever.hybrid_rag import HybridRetriever
from docsgpt.storage.db.bootstrap import ensure_vector_schema
from docsgpt.vectorstore import pgconn
from docsgpt.vectorstore import pgvector as pgvector_module
from docsgpt.vectorstore.pgvector import PGVectorStore
from tests.retriever.test_hybrid_lexical import _no_db  # noqa: F401 - the autouse fixture
from tests.vectorstore.test_pgvector_live_schema import (  # noqa: F401 - fixtures
    _close_pools,
    live_dsn,
    stub_embeddings,
)
from tests.vectorstore.test_pgvector_side_tables_live import _corpus, _SeededEmbeddings

pytestmark = [pytest.mark.integration, pytest.mark.fresh_db, pytest.mark.usefixtures("requires_pgvector")]


@pytest.fixture(autouse=True)
def _no_cache(monkeypatch):
    monkeypatch.setattr(pgvector_module, "_redis", lambda: None)


@pytest.fixture(autouse=True)
def _close_helper_pools():
    yield
    for pool in list(pgconn._HELPER_POOLS.values()):
        pool.close()
    for executor in pgconn._HELPER_EXECUTORS.values():
        executor.shutdown(wait=False)
    pgconn._HELPER_POOLS.clear()
    pgconn._HELPER_EXECUTORS.clear()


def test_more_sources_than_pool_slots(live_dsn, stub_embeddings, monkeypatch):  # noqa: F811
    from docsgpt.core.settings import settings

    ensure_vector_schema()
    monkeypatch.setattr(settings, "PGVECTOR_POOL_MAX_SIZE", 2)
    monkeypatch.setattr(settings, "RETRIEVAL_MAX_PARALLEL_SOURCES", 1, raising=False)
    # A source left waiting on the pool would give up quickly and drop out of the answer.
    monkeypatch.setattr(pgconn, "POOL_TIMEOUT_SECONDS", 1.0)
    sources = [str(uuid.uuid4()) for _ in range(5)]
    for source_id in sources:
        store = PGVectorStore(source_id=source_id, connection_string=live_dsn)
        store._embedding = _SeededEmbeddings()
        texts, metas = _corpus(2, 6, ties=False)
        store.add_texts(texts, metas)
        assert store.lexical_status().ready
        store.close()

    def build(store_name, source_id, key):
        store = PGVectorStore(source_id=source_id, connection_string=live_dsn)
        store._embedding = _SeededEmbeddings()
        return store

    retriever = HybridRetriever(
        source={"question": "impact energy result IK10", "active_docs": sources},
        chat_history=None, prompt="", chunks=len(sources), doc_token_limit=50000, model_id="m",
        llm_name="openai", api_key="k", decoded_token={"sub": "u"},
    )
    with patch("docsgpt.retriever.classic_rag.VectorCreator.create_vectorstore", side_effect=build), patch(
        "docsgpt.retriever.hybrid_rag.VectorCreator.create_vectorstore", side_effect=build,
    ), patch.object(hybrid_rag, "catalogue_text", return_value=None):
        docs = retriever.search("impact energy result IK10")

    chunks = [doc for doc in docs if "kind" not in doc]
    assert sorted({doc["source_id"] for doc in chunks}) == sorted(sources), "every source answered"
    assert retriever.last_outcome.failed == ()
    stats = pgconn._POOLS[live_dsn].get_stats()
    assert stats.get("requests_errors", 0) == 0 and stats.get("requests_waiting", 0) == 0

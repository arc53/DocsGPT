"""Graph vectors refreshed after a chunk delete or reset are embedded in batches.

The text a deleted chunk gave the nodes and edges it shared with other chunks
leaves them, and their vectors are embedded again. A large page touches more
of them than one embedding request may carry, so the refresh goes in the
batches a build's own refresh uses (``REFRESH_EMBEDDINGS_BATCH``).
"""

from __future__ import annotations

import uuid

import pytest

import docsgpt.graphrag.store as store_module
from tests.graphrag.test_store_untyped_endpoint import graph  # noqa: F401 - the fixture


class _BatchEmbeddings:
    """Embeddings model that records each request's size."""

    def __init__(self):
        self.batches = []

    def embed_documents(self, texts):
        self.batches.append(len(texts))
        return [[0.0] * 8 for _ in texts]


def _graph_over_two_chunks(store, source_id, count):
    """``count`` people, each described by chunk c1 and by chunk c2, related in a chain."""
    for chunk in ("c1", "c2"):
        entities = [
            {"name": f"P{i}", "normalized_name": f"p{i}", "type": "Person", "description": f"From {chunk}."}
            for i in range(count)
        ]
        relationships = [
            {"source": f"P{i}", "target": f"P{i + 1}", "type": "knows", "description": f"Said in {chunk}."}
            for i in range(count - 1)
        ]
        store.apply_chunk(source_id, chunk, entities, relationships, {})


@pytest.fixture
def embeddings(monkeypatch):
    model = _BatchEmbeddings()
    monkeypatch.setattr("docsgpt.vectorstore.base.get_embeddings", lambda *a, **k: model)
    monkeypatch.setattr(store_module, "REFRESH_EMBEDDINGS_BATCH", 3)
    return model


@pytest.mark.integration
@pytest.mark.fresh_db
class TestTakingChunksOutReEmbedsInBatches:
    @pytest.mark.parametrize("take_out", ["delete_chunks", "reset_chunks"])
    def test_no_request_carries_more_than_a_batch(self, graph, embeddings, take_out):  # noqa: F811
        store, _ = graph
        sid = str(uuid.uuid4())
        _graph_over_two_chunks(store, sid, 7)

        getattr(store, take_out)(sid, ["c2"])

        # Every node lost c2's description (the edges keep c1's, asserted first): 7 vectors.
        assert sum(embeddings.batches) == 7
        assert max(embeddings.batches) <= 3

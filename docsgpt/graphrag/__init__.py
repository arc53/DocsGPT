"""GraphRAG feature package (flag-gated; needs a store with the ``graphrag`` capability: pgvector)."""

from __future__ import annotations

from docsgpt.core.settings import settings


def graphrag_available() -> bool:
    """Return True when GraphRAG is enabled and the vector store has the ``graphrag`` capability."""
    if not settings.GRAPHRAG_ENABLED:
        return False
    from docsgpt.vectorstore.vector_creator import VectorCreator

    return "graphrag" in VectorCreator.capabilities(settings.VECTOR_STORE)

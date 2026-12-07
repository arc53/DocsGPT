"""The citation lookup on every store: the cited document's own matches first.

Runs once per store (``backend`` in this folder's conftest), so a store that overrides ``get_chunk_by_key``
(pgvector, Qdrant) ranks as the base class's scan does.
"""

from __future__ import annotations

import pytest

from docsgpt.retriever.labels import chunk_key

pytestmark = pytest.mark.unit

DOC_A = "0c6f7d4e-6b1e-5b8e-9a51-6a3e0f1d2c3a"
DOC_B = "8d2b1a90-3c4d-5e6f-8a9b-0c1d2e3f4a5b"
OLD = "Clause 9: liability is capped at 8.33 SDR per kilogram."


def test_the_cited_documents_excerpt_outranks_the_key_in_another_document(backend):
    store = backend.make("src")
    store.add_chunks(
        [OLD, "Clause 9: liability is capped at 10 SDR per kilogram."],
        [{"source": "b.md", "doc_id": DOC_B}, {"source": "a.md", "doc_id": DOC_A}],
    )
    store = backend.make("src")

    found = store.get_chunk_by_key(chunk_key(OLD), excerpt="clause 9: liability", doc_id=DOC_A)
    assert found["metadata"]["source"] == "a.md"
    # Without an excerpt of its own to fall back on, the other document's copy of the text is the match.
    assert store.get_chunk_by_key(chunk_key(OLD), doc_id=DOC_A)["metadata"]["source"] == "b.md"


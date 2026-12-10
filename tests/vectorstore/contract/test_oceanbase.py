"""Checks for native OceanBase SQL against the opt-in, disposable contract table."""

from unittest.mock import patch

import pytest

from tests.vectorstore.contract.conftest import Backend, CountingEmbeddings


@pytest.mark.integration
@pytest.mark.parametrize("backend", ["oceanbase"], indirect=True)
def test_dimension_survives_source_deletion(backend: Backend, embeddings: CountingEmbeddings) -> None:
    """Read the real VECTOR(n) declaration even after deleting all the original source's rows."""
    source = backend.make("original")
    source.add_chunk("first width")
    backend.make("other").add_chunk("keep this row")
    source.delete_index()
    reopened = backend.make("original")
    new_width = embeddings.dimension + 1
    with patch.object(embeddings, "embed_documents", return_value=[[1.0] * new_width]):
        with pytest.raises(ValueError, match=rf"{embeddings.dimension}.*{new_width}.*OCEANBASE_URI"):
            reopened.add_chunk("new width")
    assert reopened.get_chunks() == []
    assert backend.make("other").search("keep this row")[0].page_content == "keep this row"


@pytest.mark.integration
@pytest.mark.parametrize("backend", ["oceanbase"], indirect=True)
def test_source_and_document_scope_on_both_indexes(backend: Backend, embeddings: CountingEmbeddings) -> None:
    """An identical row ID and keyword in another source cannot leak into either search."""
    store, other = backend.make("source'one"), backend.make("other")
    store.add_texts(["zeppelin manual", "zeppelin diagram"], [{"doc_id": "a"}, {"doc_id": "b"}], ids=["x", "y"])
    other.add_texts(["zeppelin foreign"], [{"doc_id": "a"}], ids=["x"])

    with patch.object(embeddings, "embed_query", side_effect=AssertionError("embedded twice")):
        [(hit, similarity)] = store.search_with_scores(
            "ignored", k=3, query_vector=embeddings.vector("zeppelin manual"), doc_ids={"a"}
        )
        assert (hit.doc_id, hit.page_content, similarity) == ("x", "zeppelin manual", pytest.approx(1.0))
    assert [doc.doc_id for doc in store.keyword_search("zeppelin", doc_ids={"b"})] == ["y"]

    assert store.delete_chunk("x")
    assert other.get_chunks()[0]["text"] == "zeppelin foreign"


@pytest.mark.integration
@pytest.mark.parametrize("backend", ["oceanbase"], indirect=True)
def test_ingested_batch_can_be_reopened_searched_and_removed_by_path(backend: Backend) -> None:
    """Write through the ingest batch entry point and reopen the source for retrieval."""
    from docsgpt.parser.embedding_pipeline import add_texts_to_store_with_retry
    from docsgpt.vectorstore.document_class import Document

    docs = [
        Document("Meridian cargo handbook", {"source": "team's/handbook.md"}),
        Document("Airport terminal map", {"source": "map.md"}),
    ]
    add_texts_to_store_with_retry(backend.make("sample"), docs, "sample")
    store = backend.make("sample")
    hit = store.search("Meridian cargo handbook", k=1)[0]
    assert hit.page_content == docs[0].page_content
    assert hit.metadata == {"source": "team's/handbook.md", "source_id": "sample"}
    assert [doc.doc_id for doc in store.keyword_search("Meridian")] == [hit.doc_id]
    assert store.delete_chunks_by_source_path("team's/handbook.md") == 1
    assert [row["text"] for row in store.get_chunks()] == ["Airport terminal map"]

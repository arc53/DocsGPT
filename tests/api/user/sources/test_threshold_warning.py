"""A saved ``score_threshold`` warns where the store can't apply it (the ``score_threshold`` capability)."""

from types import SimpleNamespace

import pytest

from docsgpt.api.user.sources import routes


def _config(threshold=0.5, retriever="classic"):
    return SimpleNamespace(retrieval=SimpleNamespace(score_threshold=threshold, retriever=retriever))


@pytest.mark.unit
@pytest.mark.parametrize("store, warns", [
    ("pgvector", False), ("milvus", False), ("faiss", True), ("elasticsearch", True), ("mongodb", True),
])
def test_warns_where_the_store_has_no_threshold(monkeypatch, store, warns):
    monkeypatch.setattr(routes.settings, "VECTOR_STORE", store)
    assert bool(routes._unsupported_retrieval_warnings(_config())) is warns


@pytest.mark.unit
def test_qdrant_warns_unless_its_distance_is_cosine(monkeypatch):
    monkeypatch.setattr(routes.settings, "VECTOR_STORE", "qdrant")
    monkeypatch.setattr(routes.settings, "QDRANT_DISTANCE_FUNC", "Cosine")
    assert routes._unsupported_retrieval_warnings(_config()) == []
    monkeypatch.setattr(routes.settings, "QDRANT_DISTANCE_FUNC", "Euclid")
    assert routes._unsupported_retrieval_warnings(_config())


@pytest.mark.unit
def test_no_threshold_no_warning(monkeypatch):
    monkeypatch.setattr(routes.settings, "VECTOR_STORE", "faiss")
    assert routes._unsupported_retrieval_warnings(_config(threshold=None)) == []


@pytest.mark.unit
def test_faiss_says_the_threshold_holds_on_an_index_of_unit_vectors(monkeypatch):
    monkeypatch.setattr(routes.settings, "VECTOR_STORE", "faiss")
    [warning] = routes._unsupported_retrieval_warnings(_config())
    assert "unit-length vectors" in warning
    monkeypatch.setattr(routes.settings, "VECTOR_STORE", "elasticsearch")
    [warning] = routes._unsupported_retrieval_warnings(_config())
    assert "does not report cosine" in warning

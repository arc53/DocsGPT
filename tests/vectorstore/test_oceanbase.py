"""OceanBase adapter tests that run on a core install without a server or optional SDK."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import JSON, create_engine
from sqlalchemy.exc import IntegrityError

from docsgpt.core.settings.retrieval import RetrievalSettings
from docsgpt.vectorstore import oceanbase
from docsgpt.vectorstore.oceanbase import OceanBaseStore


@pytest.fixture
def stores(monkeypatch):
    """Run the adapter's transactional CRUD on SQLite with vectors stored as JSON."""
    db = create_engine("sqlite://")
    monkeypatch.setattr(oceanbase, "_engine", lambda *_: db)
    monkeypatch.setattr(oceanbase, "require", lambda *_: SimpleNamespace(VECTOR=JSON))
    embeddings = Mock()
    embeddings.embed_documents.side_effect = lambda texts: [[1.0, 0.0] for _ in texts]
    monkeypatch.setattr(OceanBaseStore, "_get_embeddings", lambda *_: embeddings)

    def make(source: str) -> OceanBaseStore:
        return OceanBaseStore(source, connection_string="test")

    with db.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE docsgpt_oceanbase_chunks (source_id TEXT, id TEXT, content TEXT, "
            "metadata JSON, embedding JSON, PRIMARY KEY (source_id, id))"
        )
    yield make, embeddings
    db.dispose()


def test_source_scoped_mutations(stores):
    make, embeddings = stores
    first, other = make("docsgpt/indexes/first/"), make("other")
    metadata = {"source": "a'b.md", "source_id": "spoofed", "parent_text": "window"}
    for store in (first, other):
        assert store.add_texts(iter(["hello"]), [metadata], ids=["same"]) == ["same"]
    assert metadata["source_id"] == "spoofed"
    assert first.get_chunks()[0]["metadata"]["source_id"] == "first"
    assert first.clear_parent_text(["same", "absent"]) == []
    assert embeddings.embed_documents.call_count == 2
    assert "parent_text" not in first.get_chunks()[0]["metadata"]
    assert other.get_chunks()[0]["metadata"]["parent_text"] == "window"
    assert first.update_chunk("same", "edited", metadata) == "same"
    assert first.delete_chunks_by_source_path("a'b.md") == 1
    assert not first.delete_chunk("same")
    first.delete_index()
    assert [row["text"] for row in other.get_chunks()] == ["hello"]


def test_batch_rollback_and_length_validation(stores):
    make, embeddings = stores
    store = make("src")
    with pytest.raises(ValueError, match="same length"):
        store.add_texts(["a"], [])
    with pytest.raises(ValueError, match="same length"):
        store.add_texts(["a"], ids=[])
    assert store.add_texts([]) == []
    embeddings.embed_documents.assert_not_called()
    with pytest.raises(IntegrityError):
        store.add_texts(["a", "b"], ids=["key", "key"])
    assert store.get_chunks() == []
    embeddings.embed_documents.side_effect = lambda _: [[1.0]]
    with pytest.raises(ValueError):
        store.add_chunks(["a", "b"])
    assert store.get_chunks() == []


def test_empty_queries_do_not_embed(stores):
    make, embeddings = stores
    store = make("src")
    assert store.search("ignored", k=0) == []
    assert store.search("ignored", doc_ids=set()) == []
    assert store.keyword_search("  ") == []
    assert store.keyword_search("ignored", doc_ids=set()) == []
    embeddings.embed_query.assert_not_called()


@pytest.mark.parametrize(
    "uri",
    [
        "postgresql://user@localhost:5432/db",
        "mysql://user@localhost/db",
        "mysql://localhost:2881/db",
        "mysql://user@localhost:2881",
        "mysql://user@:2881/db",
        "mysql://user@localhost:unknown/db",
        "mysql://user@localhost:65536/db",
        "mysql://user@localhost:2881/two/db",
        "mysql://user@localhost:2881/two%2Fdb",
        "invalid",
    ],
)
def test_uri_requires_mysql_and_an_explicit_endpoint(uri):
    with pytest.raises(ValueError, match="OCEANBASE_URI"):
        oceanbase._engine(uri, 0)


def test_uri_preserves_credentials_and_driver_options(monkeypatch):
    create = Mock()
    monkeypatch.setattr(oceanbase, "create_engine", create)
    uri = "mysql://user%40tenant:p%40ss%2Fword@[::1]:2883/db?charset=utf8mb4"
    oceanbase._engine(uri, 42)
    url = create.call_args.args[0]
    assert (url.drivername, url.username, url.password) == ("mysql+pymysql", "user@tenant", "p@ss/word")
    assert (url.host, url.port, url.database, url.query["charset"]) == ("::1", 2883, "db", "utf8mb4")
    assert RetrievalSettings(VECTOR_STORE="oceanbase").VECTOR_STORE == "oceanbase"

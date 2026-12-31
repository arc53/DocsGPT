"""OceanBase adapter tests that run on a core install without a server or optional SDK."""

import json
from collections.abc import Callable, Iterator
from math import sumprod
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from sqlalchemy import JSON, create_engine, func
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import IntegrityError, OperationalError

from docsgpt.core.settings.retrieval import RetrievalSettings
from docsgpt.vectorstore import oceanbase
from docsgpt.vectorstore.oceanbase import OceanBaseStore

Stores = tuple[Callable[[str], OceanBaseStore], Mock]


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> Iterator[Stores]:
    """Yield a store factory and mock embeddings sharing one in-memory SQLite database."""
    db = create_engine("sqlite://")
    monkeypatch.setattr(oceanbase.settings, "OCEANBASE_TABLE_NAME", "docsgpt_oceanbase_chunks")
    monkeypatch.setattr(oceanbase, "_engine", lambda *_: db)
    monkeypatch.setattr(oceanbase, "require", lambda *_: SimpleNamespace(VECTOR=JSON, MatchAgainst=func.match_against))
    embeddings = Mock()
    embeddings.embed_documents.side_effect = lambda texts: [[1.0, 0.0] for _ in texts]
    monkeypatch.setattr(OceanBaseStore, "_get_embeddings", lambda *_: embeddings)

    def make(source: str) -> OceanBaseStore:
        return OceanBaseStore(source, connection_string="test")

    with db.begin() as conn:
        # Supply scores only. The adapter's SQL handles filtering, ordering and limits.
        sqlite = conn.connection.driver_connection
        sqlite.create_function("match_against", 2, lambda query, content: content.count(query))
        # All test vectors have unit length, so their dot product is the cosine similarity.
        sqlite.create_function("cosine_distance", 2, lambda a, b: 1.0 - sumprod(json.loads(a), json.loads(b)))

        # Mirror the MySQL catalog entry for the two-dimensional test table.
        sqlite.create_function("DATABASE", 0, lambda: "test")
        conn.exec_driver_sql("ATTACH DATABASE ':memory:' AS information_schema")
        conn.exec_driver_sql(
            "CREATE TABLE information_schema.columns (table_schema TEXT, table_name TEXT, "
            "column_name TEXT, column_type TEXT)"
        )
        conn.exec_driver_sql(
            "INSERT INTO information_schema.columns "
            "VALUES ('test', 'docsgpt_oceanbase_chunks', 'embedding', 'VECTOR(2)')"
        )
        conn.exec_driver_sql(
            "CREATE TABLE docsgpt_oceanbase_chunks (source_id TEXT, id TEXT, content TEXT, "
            "metadata JSON, embedding JSON, PRIMARY KEY (source_id, id))"
        )
    yield make, embeddings
    db.dispose()


def test_missing_source_or_uri_fails_before_loading_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reject an empty normalized source ID and a missing connection string on a core install."""
    monkeypatch.setattr(oceanbase.settings, "OCEANBASE_URI", "")
    monkeypatch.setattr(oceanbase, "require", Mock(side_effect=AssertionError("loaded SDK")))
    with pytest.raises(ValueError, match="source id"):
        OceanBaseStore("docsgpt/indexes/", connection_string="test")
    with pytest.raises(ValueError, match="OCEANBASE_URI"):
        OceanBaseStore("source")


@pytest.mark.parametrize("name", ["", "   "])
def test_empty_table_name_fails_before_loading_sdk(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Reject blank names when opening OceanBase, before loading optional dependencies."""
    monkeypatch.setattr(oceanbase.settings, "OCEANBASE_TABLE_NAME", name)
    monkeypatch.setattr(oceanbase, "require", Mock(side_effect=AssertionError("loaded SDK")))
    with pytest.raises(ValueError, match="OCEANBASE_TABLE_NAME"):
        OceanBaseStore("source", connection_string="test")


def test_create_table_quotes_custom_name(stores: Stores, monkeypatch: pytest.MonkeyPatch) -> None:
    """Use the trimmed table name for catalog lookup and escape it in native MySQL DDL."""
    make, _ = stores
    monkeypatch.setattr(oceanbase.settings, "OCEANBASE_TABLE_NAME", " custom-`chunks ")
    store = make("source")
    assert store._table.name == "custom-`chunks"
    with patch.object(store._db, "begin") as begin:
        conn = begin.return_value.__enter__.return_value
        conn.dialect = mysql.dialect()
        store._ensure_table(2)
    conn.exec_driver_sql.assert_called_once()
    ddl = conn.exec_driver_sql.call_args.args[0]
    assert "CREATE TABLE IF NOT EXISTS `custom-``chunks` (" in ddl


def test_missing_table_is_empty_but_cannot_update_a_chunk(stores: Stores, monkeypatch: pytest.MonkeyPatch) -> None:
    """Treat an unused table as empty until the first insert defines its vector width."""
    make, _ = stores
    monkeypatch.setattr(oceanbase.settings, "OCEANBASE_TABLE_NAME", "unused_chunks")
    store = make("source")

    assert store.count_chunks() == 0
    assert store._scan_chunks() == []
    assert store.delete_chunks(["missing"]) == 0
    assert store.purge_index() == 0
    assert store.update_chunks_metadata({"missing": {"page": 1}}) == 0
    with pytest.raises(RuntimeError, match="unused_chunks has no embedding column"):
        store.update_chunk("missing", "replacement", {})


def test_rejects_non_vector_embedding_column(stores: Stores) -> None:
    """Report the actual column type when the configured table has an incompatible schema."""
    make, _ = stores
    store = make("source")
    with store._db.begin() as conn:
        conn.exec_driver_sql("UPDATE information_schema.columns SET column_type = 'BLOB'")

    with pytest.raises(ValueError, match=r"Expected VECTOR\(n\).*embedding.*BLOB"):
        store.count_chunks()


def test_checkpoint_counts_only_this_source_without_scanning(stores: Stores) -> None:
    """Check a partial ingest without loading text or counting another source's rows."""
    make, _ = stores
    store = make("source")
    make("other").add_chunk("unrelated")
    with patch.object(store, "_scan_chunks", side_effect=AssertionError("scanned all chunks")):
        assert store.count_chunks() == 0
        store.add_texts(["one", "two"])
        assert store.has_expected_rows(["one", "two"])
        assert not store.has_expected_rows(["one"])


@pytest.mark.parametrize("last_batch", [0, 17])
def test_delete_index_commits_each_batch(stores: Stores, last_batch: int) -> None:
    """Stop on a short or empty batch, including sources with exactly 5,000 chunks."""
    make, _ = stores
    store = make("team's source")
    with patch.object(store._db, "begin") as begin:
        conn = begin.return_value.__enter__.return_value
        conn.execute.side_effect = [SimpleNamespace(rowcount=n) for n in (5_000, last_batch)]
        store.delete_index()

    assert begin.call_count == conn.execute.call_count == 2
    for call in conn.execute.call_args_list:
        # SQLite ignores MySQL's DELETE LIMIT, so check the SQL sent to OceanBase.
        compiled = call.args[0].compile(dialect=mysql.dialect())
        assert str(compiled).endswith(" LIMIT 5000")
        assert list(compiled.params.values()) == ["team's source"]


def test_purge_reduces_the_batch_after_a_query_timeout(stores: Stores) -> None:
    """Keep the smaller limit for the remaining batches and count only committed rows."""
    make, _ = stores
    store = make("source")
    timeout = OperationalError(None, None, Exception(4012, "query timeout"))
    with patch.object(store._db, "begin") as begin:
        conn = begin.return_value.__enter__.return_value
        conn.execute.side_effect = [
            SimpleNamespace(rowcount=5_000),
            timeout,
            SimpleNamespace(rowcount=2_500),
            SimpleNamespace(rowcount=1),
        ]
        assert store.purge_index(batch_size=5_000) == 7_501

    assert begin.call_count == 4
    conn.rollback.assert_called_once()
    for call, limit in zip(conn.execute.call_args_list, [5_000, 5_000, 2_500, 2_500], strict=True):
        assert str(call.args[0].compile(dialect=mysql.dialect())).endswith(f" LIMIT {limit}")


@pytest.mark.parametrize(("code", "size"), [(4012, 1), (1142, 5_000)])
def test_purge_propagates_other_errors_and_single_row_timeouts(stores: Stores, code: int, size: int) -> None:
    """A failed delete must not loop indefinitely or report a successful purge."""
    make, _ = stores
    store = make("source")
    with patch.object(store._db, "begin") as begin:
        conn = begin.return_value.__enter__.return_value
        conn.execute.side_effect = [OperationalError(None, None, Exception(code, "delete failed"))]
        with pytest.raises(OperationalError, match="delete failed"):
            store.purge_index(batch_size=size)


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


def test_metadata_updates_are_source_scoped_without_reembedding(stores: Stores) -> None:
    """Replace metadata while preserving the original text and chunks from other sources."""
    make, embeddings = stores
    store, other = make("source"), make("other")
    store.add_texts(["one", "two"], [{"title": "old title"}, {"page": 0}], ids=["a", "b"])
    other.add_texts(["keep", "foreign"], ids=["a", "c"])
    embeddings.embed_documents.reset_mock()

    assert store.update_chunks_metadata({}) == 0
    updates = {"a": {"source_id": "spoofed", "page": 1}, "b": {"page": 2}, "c": {"page": 3}}
    assert store.update_chunks_metadata(updates) == 2
    assert {row["doc_id"]: (row["text"], row["metadata"]) for row in store.get_chunks()} == {
        "a": ("one", {"source_id": "source", "page": 1}),
        "b": ("two", {"source_id": "source", "page": 2}),
    }
    embeddings.embed_documents.assert_not_called()
    with pytest.raises(RuntimeError, match="does not exist in this source"):
        store.update_chunk("c", "replacement", {})
    assert [(row["text"], row["metadata"]) for row in other.get_chunks()] == [
        ("keep", {"source_id": "other"}),
        ("foreign", {"source_id": "other"}),
    ]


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


def test_filtered_search_ranks_hits_without_reembedding_the_query(stores: Stores) -> None:
    """Keep a hit exactly at the threshold and exclude better matches outside the requested document."""
    make, embeddings = stores
    store, other = make("source"), make("other")
    vectors = {"low": [0.0, 1.0], "near": [0.8, 0.6], "exact": [1.0, 0.0]}
    embeddings.embed_documents.side_effect = lambda texts: [vectors[text] for text in texts]
    store.add_texts(["low", "near", "exact"], [{"doc_id": "a"}] * 3, ids=["x", "y", "z"])
    store.add_texts(["exact"], [{"doc_id": "b"}], ids=["outside"])
    other.add_texts(["exact"], [{"doc_id": "a"}], ids=["z"])

    hits = store.search_with_scores("ignored", k=3, query_vector=vectors["exact"], doc_ids={"a"}, score_threshold=0.8)
    assert [(doc.doc_id, score) for doc, score in hits] == [("z", 1.0), ("y", pytest.approx(0.8))]
    [(best, _)] = store.search_with_scores("ignored", k=1, query_vector=vectors["exact"], doc_ids={"a"})
    assert best.doc_id == "z"
    embeddings.embed_query.assert_not_called()


def test_unfiltered_search_uses_approximate_limit_and_skips_null_distances(stores: Stores) -> None:
    """Check OceanBase's approximate search SQL and convert distances to similarity scores."""
    make, embeddings = stores
    store = make("source")
    embeddings.embed_query.return_value = [0.0, 1.0]
    with patch.object(store, "_table_dimension", return_value=2), patch.object(store._db, "connect") as connect:
        execute = connect.return_value.__enter__.return_value.execute
        execute.return_value = [("a", "match", {"page": 1}, 0.25), ("b", "unknown", {}, None)]
        [(doc, score)] = store.search_with_scores("query", k=7)

    embeddings.embed_query.assert_called_once_with("query")
    stmt, params = execute.call_args.args
    assert stmt.whereclause is not None
    assert stmt.whereclause.compare(store._table.c.source_id == "source")
    # Named placeholders let us check that the limit uses the caller's k.
    compiled = stmt.compile(dialect=mysql.dialect(paramstyle="named"))
    sql = str(compiled).rstrip()
    assert "ORDER BY cosine_distance(" in sql
    assert " DESC" not in sql
    assert sql.endswith("APPROXIMATE LIMIT :k")
    assert params == {"query_vector": [0.0, 1.0], "k": 7}
    assert params.keys() <= compiled.params.keys()
    assert (doc.doc_id, doc.page_content, doc.metadata, score) == ("a", "match", {"page": 1}, 0.75)


def test_keyword_search_filters_before_ranking_and_limiting(stores: Stores) -> None:
    """Ignore non-matches and apply the limit within the selected source and documents."""
    make, _ = stores
    store, other = make("source"), make("other")
    store.add_texts(["red", "red red", "blue"], [{"doc_id": "a"}] * 3, ids=["x", "y", "z"])
    store.add_texts(["red red red"], [{"doc_id": "b"}], ids=["outside"])
    other.add_texts(["red red red red"], [{"doc_id": "a"}], ids=["foreign"])

    assert [doc.doc_id for doc in store.keyword_search("red", doc_ids={"a"})] == ["y", "x"]
    assert [doc.doc_id for doc in store.keyword_search("red", k=1, doc_ids={"a"})] == ["y"]
    assert [doc.doc_id for doc in store.keyword_search("red", k=1)] == ["outside"]


def test_dimension_change_reports_recovery_before_writing_or_searching(stores):
    make, embeddings = stores
    store, other = make("source"), make("other")
    store.add_texts(["original"], ids=["old"])
    other.add_chunk("keep")
    embeddings.embed_documents.side_effect = lambda texts: [[1.0] * 3 for _ in texts]
    embeddings.embed_query.return_value = [1.0] * 3
    mismatch = r"2.*3.*OCEANBASE_TABLE_NAME.*unused table name.*uploaded files as new sources.*agents"
    with pytest.raises(ValueError, match=mismatch):
        store.update_chunk("old", "replacement", {})
    assert store.get_chunks()[0]["text"] == "original"
    with pytest.raises(ValueError, match=mismatch):
        store.search_with_scores("query")
    with pytest.raises(ValueError, match=mismatch):
        store.search_with_scores("query", query_vector=[1.0] * 3)
    store.delete_index()
    with pytest.raises(ValueError, match=mismatch):
        make("source").add_chunk("new model")
    assert store.get_chunks() == []
    assert other.get_chunks()[0]["text"] == "keep"


def test_dimension_mismatch_later_in_batch_is_atomic(stores):
    make, embeddings = stores
    embeddings.embed_documents.side_effect = lambda _: [[1.0, 0.0], [1.0, 0.0, 0.0]]
    store = make("source")
    with pytest.raises(ValueError, match=r"2.*3"):
        store.add_chunks(["right width", "wrong width"])
    assert store.get_chunks() == []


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

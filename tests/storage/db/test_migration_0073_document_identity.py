"""Migration 0073: ``source_documents`` survives an idempotent round trip and follows its source."""

import importlib
from unittest.mock import patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from docsgpt.storage.db.document_identity import DocumentRecord, document_id
from docsgpt.storage.db.models import source_documents_table
from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository

MIGRATION = "docsgpt.alembic.versions.0073_document_identity"


def _has_table(conn) -> bool:
    return bool(conn.execute(text(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_schema = current_schema() AND table_name = 'source_documents'"
    )).scalar())


def _columns(conn) -> dict:
    return {
        row[0]: (row[1], row[2]) for row in conn.execute(text(
            "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'source_documents'"
        ))
    }


def test_the_revision_follows_the_source_record():
    migration = importlib.import_module(MIGRATION)
    assert migration.revision == "0073_document_identity"
    assert migration.down_revision == "0072_source_record"


def test_round_trip_creates_then_drops_the_table(pg_conn):
    migration = importlib.import_module(MIGRATION)
    with patch.object(migration, "op", Operations(MigrationContext.configure(pg_conn))):
        migration.upgrade()
        migration.upgrade()
        source = SourcesRepository(pg_conn).create("docs", user_id="u")
        repo = SourceDocumentsRepository(pg_conn)
        repo.upsert(source["id"], [DocumentRecord(doc_key="a.md", path="a.md", filename="a.md", title="A")])
        assert [row["doc_key"] for row in repo.list_for_source(source["id"])] == ["a.md"]
        triggers = set(pg_conn.execute(text(
            "SELECT tgname FROM pg_trigger WHERE tgrelid = 'source_documents'::regclass AND NOT tgisinternal"
        )).scalars())
        assert "source_documents_set_updated_at" in triggers

        migration.downgrade()
        migration.downgrade()
        assert not _has_table(pg_conn)

        migration.upgrade()
        assert _has_table(pg_conn)
        assert repo.list_for_source(source["id"]) == []


def test_the_columns_match_the_model(pg_conn):
    """The Core table in ``models.py`` declares exactly what the migration creates."""
    columns = _columns(pg_conn)
    assert set(columns) == {column.name for column in source_documents_table.c}
    assert columns["id"] == ("uuid", "NO")
    assert columns["source_id"] == ("uuid", "NO")
    assert columns["doc_key"] == ("text", "NO")
    assert columns["parse"] == ("jsonb", "YES")
    assert columns["custom"] == ("jsonb", "NO")
    assert columns["fetch_failures"] == ("integer", "NO")
    for nullable in ("upstream_id", "path", "filename", "title", "url", "media_type", "content_hash", "version",
                     "author", "last_fetch_error"):
        assert columns[nullable] == ("text", "YES"), nullable
    for stamp in ("origin_created_at", "origin_modified_at", "fetched_at", "indexed_at", "fetch_failing_since"):
        assert columns[stamp] == ("timestamp with time zone", "YES"), stamp


def test_rows_go_with_their_source(pg_conn):
    sources = SourcesRepository(pg_conn)
    source = sources.create("docs", user_id="u")
    other = sources.create("other", user_id="u")
    repo = SourceDocumentsRepository(pg_conn)
    repo.upsert(source["id"], [DocumentRecord(doc_key="a.md"), DocumentRecord(doc_key="b.md")])
    repo.upsert(other["id"], [DocumentRecord(doc_key="a.md")])

    assert sources.delete(str(source["id"]), "u")

    assert repo.list_for_source(source["id"]) == []
    assert [row["doc_key"] for row in repo.list_for_source(other["id"])] == ["a.md"]


@pytest.mark.parametrize("statement, params", [
    # One key per document in a source.
    (
        "INSERT INTO source_documents (id, source_id, doc_key) VALUES (gen_random_uuid(), :source, 'a.md')",
        {},
    ),
    # A key is never empty.
    ("INSERT INTO source_documents (id, source_id, doc_key) VALUES (gen_random_uuid(), :source, '')", {}),
    # ``custom`` is a namespaced object, never a list or a scalar.
    (
        "INSERT INTO source_documents (id, source_id, doc_key, custom) "
        "VALUES (gen_random_uuid(), :source, 'c.md', '[]'::jsonb)",
        {},
    ),
    # A row needs a source that exists.
    (
        "INSERT INTO source_documents (id, source_id, doc_key) "
        "VALUES (gen_random_uuid(), gen_random_uuid(), 'd.md')",
        {},
    ),
])
def test_the_table_refuses_a_row_that_breaks_the_contract(pg_conn, statement, params):
    source = SourcesRepository(pg_conn).create("docs", user_id="u")
    SourceDocumentsRepository(pg_conn).upsert(source["id"], [DocumentRecord(doc_key="a.md")])
    savepoint = pg_conn.begin_nested()
    with pytest.raises(IntegrityError):
        pg_conn.execute(text(statement), {"source": source["id"], **params})
    savepoint.rollback()


def test_the_row_id_is_the_derived_document_id(pg_conn):
    source = SourcesRepository(pg_conn).create("docs", user_id="u")
    repo = SourceDocumentsRepository(pg_conn)
    repo.upsert(source["id"], [DocumentRecord(doc_key="guide/intro.md")])
    assert repo.list_for_source(source["id"])[0]["id"] == str(document_id(source["id"], "guide/intro.md"))

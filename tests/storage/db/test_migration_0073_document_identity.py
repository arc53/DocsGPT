"""Migration 0073: ``source_documents`` survives an idempotent round trip and follows its source."""

import importlib
import uuid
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


def _stamp_mark(conn, source_id):
    return conn.execute(
        text("SELECT metadata -> 'documents_stamped' FROM sources WHERE id = CAST(:sid AS uuid)"), {"sid": source_id},
    ).scalar()


def test_the_stamp_mark_goes_with_the_catalog_it_vouches_for(pg_conn):
    """A finished mark over a catalog the downgrade dropped would make the next partial catalog read complete."""
    migration = importlib.import_module(MIGRATION)
    sources = SourcesRepository(pg_conn)
    source_id = str(sources.create("docs", user_id="u")["id"])
    finished = {"version": 2, "done": True, "legacy": 0, "at": "x"}
    sources.set_metadata_key(source_id, "u", "documents_stamped", finished)
    sources.set_metadata_key(source_id, "u", "kept", 1)
    with patch.object(migration, "op", Operations(MigrationContext.configure(pg_conn))):
        migration.downgrade()
        assert _stamp_mark(pg_conn, source_id) is None
        assert sources.get(source_id, "u")["metadata"]["kept"] == 1

        # A database downgraded before the downgrade cleared it: the upgrade that creates the table does.
        sources.set_metadata_key(source_id, "u", "documents_stamped", finished)
        migration.upgrade()
        assert _stamp_mark(pg_conn, source_id) is None
        assert source_id in sources.list_to_stamp("documents_stamped", 2, 100)

        # An upgrade run again over the table it made leaves a mark written since alone.
        sources.set_metadata_key(source_id, "u", "documents_stamped", finished)
        migration.upgrade()
        assert _stamp_mark(pg_conn, source_id) == finished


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


def test_the_key_is_unique_over_its_hash_also_on_a_database_migrated_before(pg_conn):
    """A plain UNIQUE (source_id, doc_key) refuses a key past a btree entry's size; the upgrade replaces it."""
    pg_conn.execute(text("DROP INDEX source_documents_source_key_idx"))
    pg_conn.execute(text(
        "ALTER TABLE source_documents ADD CONSTRAINT source_documents_source_key UNIQUE (source_id, doc_key)"
    ))
    migration = importlib.import_module(MIGRATION)
    with patch.object(migration, "op", Operations(MigrationContext.configure(pg_conn))):
        migration.upgrade()
        migration.upgrade()
    assert not pg_conn.execute(text(
        "SELECT 1 FROM pg_constraint WHERE conname = 'source_documents_source_key'"
    )).scalar()
    definition = pg_conn.execute(text(
        "SELECT indexdef FROM pg_indexes WHERE indexname = 'source_documents_source_key_idx'"
    )).scalar()
    assert definition.startswith("CREATE UNIQUE INDEX") and "md5(doc_key)" in definition


def test_the_row_id_is_the_derived_document_id(pg_conn):
    source = SourcesRepository(pg_conn).create("docs", user_id="u")
    repo = SourceDocumentsRepository(pg_conn)
    repo.upsert(source["id"], [DocumentRecord(doc_key="guide/intro.md")])
    assert repo.list_for_source(source["id"])[0]["id"] == str(document_id(source["id"], "guide/intro.md"))


# -- graph evidence (M10b) ---------------------------------------------------

# The graph tables as boot creates them, minus the vector columns: the
# migration only reads their ``id`` and ``source_id``, and the test cluster
# has no pgvector.
_GRAPH_TABLES_SQL = (
    "CREATE TABLE graph_nodes (id uuid PRIMARY KEY, source_id uuid NOT NULL, name text)",
    "CREATE TABLE graph_edges (id uuid PRIMARY KEY, source_id uuid NOT NULL, src_node_id uuid, dst_node_id uuid)",
    "CREATE TABLE graph_node_chunks (source_id uuid NOT NULL, node_id uuid NOT NULL, chunk_id text NOT NULL, "
    "PRIMARY KEY (source_id, node_id, chunk_id))",
    "CREATE TABLE graph_ingest_progress (source_id uuid NOT NULL, chunk_id text NOT NULL, status text, "
    "PRIMARY KEY (source_id, chunk_id))",
    "CREATE TABLE graph_pending_chunk_remaps (source_id uuid NOT NULL, old_chunk_id text NOT NULL, "
    "new_chunk_id text NOT NULL, PRIMARY KEY (source_id, old_chunk_id))",
)
_GRAPH_TABLES = ("graph_nodes", "graph_edges", "graph_node_chunks", "graph_ingest_progress",
                 "graph_pending_chunk_remaps")


def _table_exists(conn, name: str) -> bool:
    return conn.execute(text("SELECT to_regclass(:name) IS NOT NULL"), {"name": name}).scalar()


def _graph_fks(conn) -> set:
    return set(conn.execute(text(
        "SELECT conname FROM pg_constraint WHERE contype = 'f' AND conname LIKE 'graph_%_source_fk'"
    )).scalars())


def _seed_graph(conn, source_id: str) -> None:
    node, edge = str(uuid.uuid4()), str(uuid.uuid4())
    conn.execute(text("INSERT INTO graph_nodes (id, source_id, name) VALUES (:n, :s, 'Acme')"), {"n": node, "s": source_id})
    conn.execute(text("INSERT INTO graph_edges (id, source_id, src_node_id, dst_node_id) VALUES (:e, :s, :n, :n)"),
                 {"e": edge, "s": source_id, "n": node})
    conn.execute(text("INSERT INTO graph_node_chunks VALUES (:s, :n, '1')"), {"s": source_id, "n": node})
    conn.execute(text("INSERT INTO graph_ingest_progress VALUES (:s, '1', 'done')"), {"s": source_id})
    conn.execute(text("INSERT INTO graph_pending_chunk_remaps VALUES (:s, '1', '2')"), {"s": source_id})


def _graph_rows(conn, source_id: str) -> dict:
    return {
        table: conn.execute(text(f"SELECT count(*) FROM {table} WHERE source_id = :s"), {"s": source_id}).scalar()
        for table in _GRAPH_TABLES
    }


def test_a_graph_in_the_app_database_gets_evidence_and_follows_its_sources(pg_conn):
    """Orphan rows go before the FK is added; then a graph goes with its source, and a downgrade unlinks it."""
    migration = importlib.import_module(MIGRATION)
    sources = SourcesRepository(pg_conn)
    for statement in _GRAPH_TABLES_SQL:
        pg_conn.execute(text(statement))
    kept = str(sources.create("graph", user_id="u")["id"])
    orphan = str(uuid.uuid4())
    _seed_graph(pg_conn, kept)
    _seed_graph(pg_conn, orphan)

    with patch.object(migration, "op", Operations(MigrationContext.configure(pg_conn))):
        migration.upgrade()
        migration.upgrade()

        assert _table_exists(pg_conn, "graph_assertions")
        assert _graph_fks(pg_conn) == {f"{table}_source_fk" for table in (*_GRAPH_TABLES, "graph_assertions")}
        assert set(_graph_rows(pg_conn, orphan).values()) == {0}
        assert set(_graph_rows(pg_conn, kept).values()) == {1}

        node = pg_conn.execute(text("SELECT id FROM graph_nodes WHERE source_id = :s"), {"s": kept}).scalar()
        pg_conn.execute(text(
            "INSERT INTO graph_assertions (id, source_id, chunk_id, node_id, name) "
            "VALUES (gen_random_uuid(), :s, '1', :n, 'Acme')"
        ), {"s": kept, "n": node})
        savepoint = pg_conn.begin_nested()
        with pytest.raises(IntegrityError):
            pg_conn.execute(text("INSERT INTO graph_nodes (id, source_id) VALUES (gen_random_uuid(), :s)"),
                            {"s": orphan})
        savepoint.rollback()

        migration.downgrade()
        migration.downgrade()
        assert not _table_exists(pg_conn, "graph_assertions")
        assert _graph_fks(pg_conn) == set()
        assert set(_graph_rows(pg_conn, kept).values()) == {1}

        migration.upgrade()
        assert sources.delete(kept, "u")
        assert set(_graph_rows(pg_conn, kept).values()) == {0}
        assert pg_conn.execute(text("SELECT count(*) FROM graph_assertions")).scalar() == 0


def test_a_graph_kept_elsewhere_is_left_to_boot(pg_conn):
    """Without graph tables in the app database the migration adds nothing graph-related."""
    migration = importlib.import_module(MIGRATION)
    with patch.object(migration, "op", Operations(MigrationContext.configure(pg_conn))):
        migration.upgrade()
        assert not _table_exists(pg_conn, "graph_assertions")
        assert _graph_fks(pg_conn) == set()
        migration.downgrade()
        assert not _table_exists(pg_conn, "source_documents")


# -- wiki revisions (M09b) ---------------------------------------------------

def _wiki_columns(conn, table: str) -> dict:
    return {
        row[0]: (row[1], row[2]) for row in conn.execute(text(
            "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = :t"
        ), {"t": table})
    }


def _wiki_page(conn, source_id: str, path: str = "/a.md") -> str:
    return str(conn.execute(text(
        "INSERT INTO wiki_pages (source_id, path, content) VALUES (:s, :p, 'x') RETURNING id"
    ), {"s": source_id, "p": path}).scalar())


def test_wiki_revisions_round_trip(pg_conn):
    """The revisions table and the pages' new columns come and go with the migration, idempotently."""
    migration = importlib.import_module(MIGRATION)
    with patch.object(migration, "op", Operations(MigrationContext.configure(pg_conn))):
        migration.upgrade()
        migration.upgrade()
        assert _table_exists(pg_conn, "wiki_page_revisions")
        assert {"created_by", "origin_documents"} <= set(_wiki_columns(pg_conn, "wiki_pages"))

        migration.downgrade()
        migration.downgrade()
        assert not _table_exists(pg_conn, "wiki_page_revisions")
        assert not {"created_by", "origin_documents"} & set(_wiki_columns(pg_conn, "wiki_pages"))

        # A page written before the upgrade gets its state as its first revision, once.
        source = str(SourcesRepository(pg_conn).create("wiki", user_id="u", type="wiki")["id"])
        page = _wiki_page(pg_conn, source)
        pg_conn.execute(text("UPDATE wiki_pages SET version = 3, updated_via = 'agent' WHERE id = :p"), {"p": page})
        migration.upgrade()
        migration.upgrade()
        seeded = pg_conn.execute(text(
            "SELECT version, action, content, channel FROM wiki_page_revisions WHERE page_id = :p"
        ), {"p": page}).all()
        assert [tuple(row) for row in seeded] == [(3, "edit", "x", "agent")]
        assert {"page_created_by", "origin_documents"} <= set(_wiki_columns(pg_conn, "wiki_page_revisions"))


def test_the_wiki_columns_match_the_model(pg_conn):
    from docsgpt.storage.db.models import wiki_page_revisions_table, wiki_pages_table

    revisions = _wiki_columns(pg_conn, "wiki_page_revisions")
    assert set(revisions) == {column.name for column in wiki_page_revisions_table.c}
    pages = _wiki_columns(pg_conn, "wiki_pages")
    assert set(pages) == {column.name for column in wiki_pages_table.c}
    assert pages["origin_documents"] == ("jsonb", "YES")
    assert revisions["page_id"] == ("uuid", "NO")
    assert revisions["source_id"] == ("uuid", "NO")
    assert revisions["version"] == ("integer", "NO")
    assert revisions["content"] == ("text", "YES")


def test_a_revision_outlives_its_page_but_goes_with_its_source(pg_conn):
    """A deleted page's tombstone stays to restore it from; deleting the wiki takes its history."""
    sources = SourcesRepository(pg_conn)
    source = str(sources.create("wiki", user_id="u", type="wiki")["id"])
    page = _wiki_page(pg_conn, source)
    pg_conn.execute(text(
        "INSERT INTO wiki_page_revisions (page_id, source_id, path, version, action, content, channel) "
        "VALUES (:p, :s, '/a.md', 1, 'delete', 'x', 'human')"
    ), {"p": page, "s": source})
    pg_conn.execute(text("DELETE FROM wiki_pages WHERE id = :p"), {"p": page})
    count = "SELECT count(*) FROM wiki_page_revisions WHERE page_id = :p"
    assert pg_conn.execute(text(count), {"p": page}).scalar() == 1

    assert sources.delete(source, "u")
    assert pg_conn.execute(text(count), {"p": page}).scalar() == 0


def test_an_agent_delete_finds_its_revisions_through_an_index(pg_conn):
    """The FK's ``SET NULL`` looks revisions up by ``agent_id``; without an index every agent delete scans them."""
    from docsgpt.storage.db.models import wiki_page_revisions_table

    migration = importlib.import_module(MIGRATION)
    with patch.object(migration, "op", Operations(MigrationContext.configure(pg_conn))):
        migration.upgrade()
        migration.upgrade()
    definition = pg_conn.execute(text(
        "SELECT indexdef FROM pg_indexes WHERE schemaname = current_schema() "
        "AND indexname = 'wiki_page_revisions_agent_idx'"
    )).scalar()
    assert definition is not None and "(agent_id)" in definition
    assert "wiki_page_revisions_agent_idx" in {index.name for index in wiki_page_revisions_table.indexes}


@pytest.mark.parametrize("statement", [
    # Channels are the five D30 names.
    "INSERT INTO wiki_page_revisions (page_id, source_id, path, version, action, channel) "
    "VALUES (gen_random_uuid(), :source, '/a.md', 1, 'edit', 'telepathy')",
    # Actions are create, edit, rename, delete, restore.
    "INSERT INTO wiki_page_revisions (page_id, source_id, path, version, action) "
    "VALUES (gen_random_uuid(), :source, '/a.md', 1, 'shred')",
    # One revision per page version.
    "INSERT INTO wiki_page_revisions (page_id, source_id, path, version, action) "
    "VALUES (:page, :source, '/a.md', 1, 'edit')",
    # A page's channel is one of them too.
    "UPDATE wiki_pages SET updated_via = 'telepathy' WHERE id = :page",
    # Origin documents are a list.
    "UPDATE wiki_pages SET origin_documents = '{}'::jsonb WHERE id = :page",
])
def test_the_wiki_tables_refuse_a_row_that_breaks_the_contract(pg_conn, statement):
    source = str(SourcesRepository(pg_conn).create("wiki", user_id="u", type="wiki")["id"])
    page = _wiki_page(pg_conn, source)
    pg_conn.execute(text(
        "INSERT INTO wiki_page_revisions (page_id, source_id, path, version, action) "
        "VALUES (:p, :s, '/a.md', 1, 'create')"
    ), {"p": page, "s": source})
    savepoint = pg_conn.begin_nested()
    with pytest.raises(IntegrityError):
        pg_conn.execute(text(statement), {"source": source, "page": page})
    savepoint.rollback()

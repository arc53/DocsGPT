"""Migration 0072: typed counts, a description, no duplicate columns, and operational writes that keep the date."""

import importlib
import json
from contextlib import contextmanager
from unittest.mock import patch

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

from docsgpt.storage.db.models import metadata
from docsgpt.storage.db.source_config import SourceConfig

_OLD = "2020-01-01T00:00:00+00:00"


@contextmanager
def _migration(conn):
    migration = importlib.import_module("docsgpt.alembic.versions.0072_source_record")
    with patch.object(migration, "op", Operations(MigrationContext.configure(conn))):
        yield migration


def _columns(conn) -> dict:
    rows = conn.execute(text(
        "SELECT column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'sources'"
    ))
    return dict(rows.fetchall())


def _insert_old(conn, name: str, tokens) -> str:
    """A source as the old schema stored it: text tokens, a retriever, its name as the language."""
    return str(conn.execute(
        text(
            "INSERT INTO sources (user_id, name, tokens, retriever, language) "
            "VALUES ('u', :name, :tokens, 'classic', :name) RETURNING id"
        ),
        {"name": name, "tokens": tokens},
    ).scalar())


def _updated_at(conn, source_id: str) -> str:
    return conn.execute(
        text("SELECT to_char(updated_at AT TIME ZONE 'UTC', 'YYYY-MM-DD') FROM sources WHERE id = CAST(:id AS uuid)"),
        {"id": source_id},
    ).scalar()


def test_upgrade_converts_tokens_and_drops_the_duplicate_columns(pg_conn):
    with _migration(pg_conn) as migration:
        migration.downgrade()
        assert _columns(pg_conn)["tokens"] == "text"
        ids = {
            name: _insert_old(pg_conn, name, tokens)
            for name, tokens in (
                ("big", "1200"), ("small", "999"), ("padded", " 42 "), ("decimal", "12.6"),
                ("words", "about 5k"), ("empty", ""), ("none", None), ("huge", "9" * 30),
            )
        }
        # The old trigger moves the date on every update, so it is set with the trigger off.
        pg_conn.execute(text("ALTER TABLE sources DISABLE TRIGGER sources_set_updated_at"))
        pg_conn.execute(text("UPDATE sources SET updated_at = CAST(:old AS timestamptz)"), {"old": _OLD})
        pg_conn.execute(text("ALTER TABLE sources ENABLE TRIGGER sources_set_updated_at"))

        migration.upgrade()
        migration.upgrade()

        columns = _columns(pg_conn)
        assert columns["tokens"] == "bigint"
        assert columns["chunk_count"] == "integer"
        assert columns["byte_size"] == "bigint"
        assert columns["description"] == "text"
        assert "retriever" not in columns and "credential_mode" not in columns
        rows = dict(pg_conn.execute(text("SELECT name, tokens FROM sources")).fetchall())
        assert rows == {
            "big": 1200, "small": 999, "padded": 42, "decimal": 13,
            # Not a count: unknown until the next ingest counts it.
            "words": None, "empty": None, "none": None, "huge": None,
        }
        order = pg_conn.execute(
            text("SELECT name FROM sources WHERE tokens IS NOT NULL ORDER BY tokens DESC")
        ).scalars().all()
        assert order == ["big", "small", "padded", "decimal"]
        # The name it held is not a language; clearing it is no change anyone made.
        assert pg_conn.execute(text("SELECT count(*) FROM sources WHERE language IS NOT NULL")).scalar() == 0
        assert _updated_at(pg_conn, ids["big"]) == "2020-01-01"


def test_upgrade_keeps_a_retriever_only_the_column_held(pg_conn):
    """A connector upload could set ``hybrid`` in the column alone; the config is where it lives now."""
    with _migration(pg_conn) as migration:
        migration.downgrade()
        rows = {
            "hybrid": ("hybrid", {}),
            "kept_settings": ("hybrid", {"retrieval": {"chunks": 5}, "chunking": {"max_tokens": 100}}),
            "not_an_object": ("hybrid", {"retrieval": "x", "chunking": {"max_tokens": 100}}),
            "config_wins": ("hybrid", {"retrieval": {"retriever": "graphrag"}}),
            "classic": ("classic", {}),
            "unset": (None, {}),
        }
        for name, (retriever, config) in rows.items():
            pg_conn.execute(
                text(
                    "INSERT INTO sources (user_id, name, retriever, config) "
                    "VALUES ('u', :name, :retriever, CAST(:config AS jsonb))"
                ),
                {"name": name, "retriever": retriever, "config": json.dumps(config)},
            )
        pg_conn.execute(text("ALTER TABLE sources DISABLE TRIGGER sources_set_updated_at"))
        pg_conn.execute(text("UPDATE sources SET updated_at = CAST(:old AS timestamptz)"), {"old": _OLD})
        pg_conn.execute(text("ALTER TABLE sources ENABLE TRIGGER sources_set_updated_at"))

        migration.upgrade()

        configs = dict(pg_conn.execute(text("SELECT name, config FROM sources")).fetchall())
        assert configs["hybrid"] == {"retrieval": {"retriever": "hybrid"}}
        assert configs["kept_settings"] == {
            "retrieval": {"chunks": 5, "retriever": "hybrid"}, "chunking": {"max_tokens": 100},
        }
        # The merged row is one the app reads as written, not the defaults.
        kept = SourceConfig.parse(configs["kept_settings"])
        assert (kept.retrieval.retriever, kept.retrieval.chunks) == ("hybrid", 5)
        assert configs["not_an_object"] == {"retrieval": {"retriever": "hybrid"}, "chunking": {"max_tokens": 100}}
        assert configs["config_wins"] == {"retrieval": {"retriever": "graphrag"}}
        assert configs["classic"] == {} and configs["unset"] == {}
        # Moving a value is no change anyone made.
        dates = pg_conn.execute(text("SELECT DISTINCT to_char(updated_at, 'YYYY') FROM sources")).scalars().all()
        assert dates == ["2020"]


def _app_metadata_key_collation(conn) -> str:
    return conn.execute(text(
        "SELECT c.collname FROM pg_attribute a JOIN pg_collation c ON c.oid = a.attcollation "
        "WHERE a.attrelid = 'app_metadata'::regclass AND a.attname = 'key'"
    )).scalar()


def test_app_metadata_keys_compare_bytes_so_the_libc_marker_is_found_on_any_libc(pg_conn):
    """The libc marker is read through ``app_metadata_pkey`` before any index is rebuilt: its order is libc-free."""
    assert _app_metadata_key_collation(pg_conn) == "C"
    assert metadata.tables["app_metadata"].c.key.type.collation == "C"
    with _migration(pg_conn) as migration:
        migration.downgrade()
        migration.downgrade()
        assert _app_metadata_key_collation(pg_conn) == "default"

        migration.upgrade()
        migration.upgrade()
        assert _app_metadata_key_collation(pg_conn) == "C"


def test_operational_writes_keep_updated_at_and_real_changes_move_it(pg_conn):
    source_id = str(pg_conn.execute(text("INSERT INTO sources (user_id, name) VALUES ('u', 's') RETURNING id")).scalar())
    pg_conn.execute(text("UPDATE sources SET updated_at = CAST(:old AS timestamptz)"), {"old": _OLD})
    for operational in (
        "metadata = jsonb_build_object('sync_scheduled_at', 'x')",
        "date = now()",
        "sync_manifest = '{}'::jsonb",
        "remote_files = '{}'::jsonb",
    ):
        pg_conn.execute(text(f"UPDATE sources SET {operational} WHERE id = CAST(:id AS uuid)"), {"id": source_id})
        assert _updated_at(pg_conn, source_id) == "2020-01-01", operational

    pg_conn.execute(text("UPDATE sources SET name = 'renamed' WHERE id = CAST(:id AS uuid)"), {"id": source_id})
    assert _updated_at(pg_conn, source_id) != "2020-01-01"

    # A writer that sets the date itself still decides it.
    pg_conn.execute(
        text("UPDATE sources SET description = 'd', updated_at = CAST(:old AS timestamptz) WHERE id = CAST(:id AS uuid)"),
        {"id": source_id, "old": _OLD},
    )
    assert _updated_at(pg_conn, source_id) == "2020-01-01"


def test_downgrade_restores_the_old_columns(pg_conn):
    with _migration(pg_conn) as migration:
        migration.upgrade()
        pg_conn.execute(text(
            "INSERT INTO sources (user_id, name, tokens, description, chunk_count, config) VALUES "
            "('u', 'graph', 50, 'd', 3, '{\"retrieval\": {\"retriever\": \"graphrag\"}}'::jsonb), "
            "('u', 'plain', NULL, NULL, NULL, '{}'::jsonb)"
        ))

        migration.downgrade()
        migration.downgrade()

        columns = _columns(pg_conn)
        assert columns["tokens"] == "text" and columns["retriever"] == "text"
        assert "description" not in columns and "chunk_count" not in columns and "byte_size" not in columns
        rows = {
            row.name: row
            for row in pg_conn.execute(text("SELECT name, tokens, retriever, language, credential_mode FROM sources"))
        }
        assert (rows["graph"].tokens, rows["graph"].retriever, rows["graph"].language) == ("50", "graphrag", "graph")
        assert (rows["plain"].tokens, rows["plain"].retriever) == (None, "classic")
        assert rows["plain"].credential_mode == "owner"

        migration.upgrade()
        assert _columns(pg_conn)["tokens"] == "bigint"

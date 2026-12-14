"""Migration 0076: topic discovery's tables on pgvector, and an upgrade that goes on without them."""

from __future__ import annotations

import importlib
import logging
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

_PREVIOUS = "0075_device_settings_revision"
_MIGRATION = importlib.import_module("docsgpt.alembic.versions.0076_discovered_topics")
_TABLES = ("discovered_topics", "discovered_questions", "discovery_runs")


def _run_alembic(url: str, *args: str) -> None:
    ini = Path(__file__).resolve().parents[3] / "docsgpt" / "alembic.ini"
    subprocess.check_call(
        [sys.executable, "-m", "alembic", "-c", str(ini), *args],
        timeout=120,
        env={**os.environ, "POSTGRES_URI": url},
    )


def _tables(conn) -> set[str]:
    rows = conn.execute(text("SELECT to_regclass(t) IS NOT NULL FROM unnest(CAST(:t AS text[])) AS t"),
                        {"t": list(_TABLES)}).scalars().all()
    return {name for name, present in zip(_TABLES, rows) if present}


def _column_type(conn, table: str, column: str) -> str:
    return conn.execute(
        text("SELECT format_type(atttypid, atttypmod) FROM pg_attribute "
             "WHERE attrelid = to_regclass(:t) AND attname = :c"),
        {"t": table, "c": column},
    ).scalar()


@contextmanager
def _migration(conn):
    """The migration with ``op`` bound to ``conn``; what ``conn`` did before is committed first."""
    if conn.in_transaction():
        conn.commit()
    with patch.object(_MIGRATION, "op", Operations(MigrationContext.configure(conn))):
        yield _MIGRATION


@pytest.mark.usefixtures("requires_pgvector")
class TestWithPgvector:
    def test_head_has_the_tables_with_vector_columns(self, pg_engine):
        with pg_engine.connect() as conn:
            assert _tables(conn) == set(_TABLES)
            assert _column_type(conn, "discovered_questions", "embedding").endswith("vector")
            assert _column_type(conn, "discovered_topics", "centroid").endswith("vector")

    def test_downgrade_drops_the_tables_and_upgrade_restores_them(self, pg_engine):
        url = pg_engine.url.render_as_string(hide_password=False)
        _run_alembic(url, "downgrade", _PREVIOUS)
        with pg_engine.connect() as conn:
            assert _tables(conn) == set()
            # other things (the pgvector store, GraphRAG) may use it
            assert conn.execute(text("SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector')")).scalar()
        _run_alembic(url, "upgrade", "head")
        with pg_engine.connect() as conn:
            assert _tables(conn) == set(_TABLES)

    def test_upgrade_again_keeps_what_is_there(self, pg_engine):
        with pg_engine.connect() as conn:
            before = conn.execute(text("SELECT to_regclass('discovered_topics')::oid")).scalar()
            with _migration(conn) as migration:
                migration.upgrade()
            after = conn.execute(text("SELECT to_regclass('discovered_topics')::oid")).scalar()
        assert before is not None and before == after

    def test_deleting_a_message_or_an_agent_takes_its_rows(self, pg_engine):
        with pg_engine.begin() as conn:
            agent = conn.execute(text(
                "INSERT INTO agents (user_id, name, status) VALUES ('u', 'a', 'published') RETURNING id"
            )).scalar()
            conv = conn.execute(text(
                "INSERT INTO conversations (user_id, name, agent_id) VALUES ('u', 'c', :a) RETURNING id"
            ), {"a": agent}).scalar()
            message = conn.execute(text(
                "INSERT INTO conversation_messages (conversation_id, user_id, position, prompt, response) "
                "VALUES (:c, 'u', 0, 'q', 'a') RETURNING id"
            ), {"c": conv}).scalar()
            topic = conn.execute(text(
                "INSERT INTO discovered_topics (agent_id, model, centroid) VALUES (:a, 'm', '[1,0]') RETURNING id"
            ), {"a": agent}).scalar()
            conn.execute(text(
                "INSERT INTO discovered_questions (message_id, conversation_id, agent_id, model, embedding, prompt_hash, "
                "topic_id, occurred_at) VALUES (:m, :c, :a, 'm', '[1,0]', 'h', :t, now())"
            ), {"m": message, "c": conv, "a": agent, "t": topic})
            conn.execute(text("DELETE FROM discovered_topics WHERE id = :t"), {"t": topic})
            assert conn.execute(text("SELECT topic_id FROM discovered_questions")).scalar() is None
            conn.execute(text("DELETE FROM conversation_messages WHERE id = :m"), {"m": message})
            assert conn.execute(text("SELECT COUNT(*) FROM discovered_questions")).scalar() == 0
            conn.execute(text(
                "INSERT INTO discovery_runs (agent_id, model, grouped_at) VALUES (:a, 'm', now())"
            ), {"a": agent})
            conn.execute(text("DELETE FROM agents WHERE id = :a"), {"a": agent})
            assert conn.execute(text("SELECT COUNT(*) FROM discovery_runs")).scalar() == 0


def test_a_server_without_pgvector_upgrades_without_the_tables(pg_engine, caplog):
    """Discovery is off without the tables; the rest of Insights works, so the upgrade is not blocked."""
    with pg_engine.connect() as conn:
        with _migration(conn) as migration:
            migration.downgrade()
        with patch.object(_MIGRATION, "EXTENSION", "vector_not_on_this_server"):
            with caplog.at_level(logging.WARNING), _migration(conn) as migration:
                migration.upgrade()
        assert _tables(conn) == set()
    warning = " ".join(record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING)
    assert "not installed" in warning and "discovered topics" in warning.lower()


def test_the_upgrade_notes_name_the_extension_statement():
    notes = Path(__file__).resolve().parents[3] / "docs" / "content" / "upgrading.mdx"
    assert "0076_discovered_topics" in notes.read_text(encoding="utf-8")

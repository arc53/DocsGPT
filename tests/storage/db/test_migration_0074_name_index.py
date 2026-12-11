"""Migration 0074: the catalog's trigram name index, and an upgrade that goes on without it."""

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

from docsgpt.retriever.filters import name_text_sql

_0073 = "0073_document_identity"
_INDEX = "source_documents_name_trgm_idx"
_MIGRATION = importlib.import_module("docsgpt.alembic.versions.0074_name_trigram_index")


def _run_alembic(url: str, *args: str) -> None:
    ini = Path(__file__).resolve().parents[3] / "docsgpt" / "alembic.ini"
    subprocess.check_call(
        [sys.executable, "-m", "alembic", "-c", str(ini), *args],
        timeout=120,
        env={**os.environ, "POSTGRES_URI": url},
    )


def _index_def(conn):
    return conn.execute(text("SELECT pg_get_indexdef(to_regclass(:name))"), {"name": _INDEX}).scalar()


def _has_extension(conn) -> bool:
    return bool(conn.execute(text("SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm')")).scalar())


@contextmanager
def _migration(conn):
    """The migration with ``op`` bound to ``conn``; what ``conn`` did before is committed first.

    Its autocommit block expects a connection outside a transaction, as alembic hands it one.
    """
    if conn.in_transaction():
        conn.commit()
    with patch.object(_MIGRATION, "op", Operations(MigrationContext.configure(conn))):
        yield _MIGRATION


def test_the_index_and_the_runtime_clause_use_one_expression():
    """The planner uses the index only for the expression it was built on, so the two must not drift.

    Migrations are frozen, so 0074 writes the expression out; a change to the separators or the columns
    of the runtime clause needs a new migration that rebuilds the index.
    """
    assert _MIGRATION.NAME_TEXT == name_text_sql()


def test_the_upgrade_notes_give_the_statement_the_migration_runs():
    """A restricted role's fix is copied from the upgrade notes; an index written differently is never used."""
    notes = Path(__file__).resolve().parents[3] / "docs" / "content" / "upgrading.mdx"
    assert _MIGRATION._index_sql("gin_trgm_ops") + ";" in notes.read_text(encoding="utf-8")


@pytest.mark.usefixtures("requires_pg_trgm")
class TestWithTheExtension:
    def test_head_has_the_index(self, pg_engine):
        with pg_engine.connect() as conn:
            definition = _index_def(conn)
            assert _has_extension(conn)
        assert definition is not None
        assert "USING gin" in definition and "gin_trgm_ops" in definition
        assert "translate(lower(" in definition and "chr(10)" in definition

    def test_downgrade_drops_the_index_and_keeps_the_extension_then_upgrade_restores(self, pg_engine):
        url = pg_engine.url.render_as_string(hide_password=False)
        _run_alembic(url, "downgrade", _0073)
        with pg_engine.connect() as conn:
            assert _index_def(conn) is None
            # Other things may use it; dropping it would also need the rights creating it did.
            assert _has_extension(conn)
        _run_alembic(url, "upgrade", "head")
        with pg_engine.connect() as conn:
            assert _index_def(conn) is not None

    def test_upgrade_again_keeps_an_existing_extension_and_index(self, pg_engine):
        with pg_engine.connect() as conn:
            before = conn.execute(text("SELECT to_regclass(:name)::oid"), {"name": _INDEX}).scalar()
            with _migration(conn) as migration:
                migration.upgrade()
            after = conn.execute(text("SELECT to_regclass(:name)::oid"), {"name": _INDEX}).scalar()
        assert before is not None and before == after

    def test_upgrade_rebuilds_an_index_a_failed_concurrent_build_left_invalid(self, pg_engine):
        url = pg_engine.url.render_as_string(hide_password=False)
        _run_alembic(url, "downgrade", _0073)
        with pg_engine.begin() as conn:
            conn.execute(text(f"CREATE INDEX {_INDEX} ON source_documents (id)"))
            conn.execute(text(f"UPDATE pg_index SET indisvalid = false WHERE indexrelid = '{_INDEX}'::regclass"))
        _run_alembic(url, "upgrade", "head")
        with pg_engine.connect() as conn:
            valid = conn.execute(text(f"SELECT indisvalid FROM pg_index WHERE indexrelid = '{_INDEX}'::regclass")).scalar()
            definition = _index_def(conn)
        assert valid is True and "gin_trgm_ops" in definition

    def test_an_extension_in_another_schema_is_used_where_it_is(self, pg_engine):
        """A managed service may keep extensions in their own schema (Supabase: ``extensions``)."""
        with pg_engine.connect() as conn:
            with _migration(conn) as migration:
                migration.downgrade()
            conn.execute(text("DROP EXTENSION pg_trgm"))
            conn.execute(text("CREATE SCHEMA trgm_home"))
            conn.execute(text("CREATE EXTENSION pg_trgm SCHEMA trgm_home"))
            conn.commit()
            with _migration(conn) as migration:
                migration.upgrade()
            definition = _index_def(conn)
        assert "trgm_home.gin_trgm_ops" in definition

    def test_a_role_that_may_not_create_the_extension_upgrades_without_the_index(self, pg_engine, caplog):
        """The clause works without the index, only slower, so the upgrade is not blocked; a later run adds it."""
        role = f"docsgpt_no_extensions_{os.getpid()}"
        with pg_engine.connect() as conn:
            with _migration(conn) as migration:
                migration.downgrade()
            superuser = conn.execute(text("SELECT current_user")).scalar()
            database = conn.execute(text("SELECT current_database()")).scalar()
            conn.execute(text("DROP EXTENSION pg_trgm"))
            conn.execute(text(f"DROP ROLE IF EXISTS {role}"))
            conn.execute(text(f"CREATE ROLE {role}"))
            # The table's owner may index it, but without CREATE on the database it may not add an extension.
            conn.execute(text(f'REVOKE CREATE ON DATABASE "{database}" FROM PUBLIC'))
            conn.execute(text(f"ALTER TABLE source_documents OWNER TO {role}"))
            conn.commit()
            try:
                conn.execute(text(f"SET ROLE {role}"))
                conn.commit()
                with caplog.at_level(logging.WARNING), _migration(conn) as migration:
                    migration.upgrade()
                conn.execute(text("RESET ROLE"))
                conn.commit()
                assert _index_def(conn) is None
                assert not _has_extension(conn)
                warning = " ".join(record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING)
                assert "pg_trgm" in warning and "CREATE EXTENSION" in warning and _INDEX in warning

                # A superuser adds the extension, and running the upgrade again adds the index.
                with _migration(conn) as migration:
                    migration.upgrade()
                assert "gin_trgm_ops" in _index_def(conn)
            finally:
                conn.rollback()
                conn.execute(text("RESET ROLE"))
                conn.execute(text(f"ALTER TABLE source_documents OWNER TO {superuser}"))
                conn.execute(text(f"DROP ROLE IF EXISTS {role}"))
                conn.commit()


def test_an_extension_the_server_does_not_have_leaves_the_index_out(pg_engine, caplog):
    """A server built without contrib has no pg_trgm to create: the upgrade warns and goes on."""
    with pg_engine.connect() as conn:
        with _migration(conn) as migration:
            migration.downgrade()
        conn.commit()
        with patch.object(_MIGRATION, "EXTENSION", "pg_trgm_not_on_this_server"):
            with caplog.at_level(logging.WARNING), _migration(conn) as migration:
                migration.upgrade()
        assert _index_def(conn) is None
    warning = " ".join(record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING)
    assert "not installed" in warning and _INDEX in warning

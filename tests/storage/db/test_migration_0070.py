"""Migration 0070 survives an idempotent round trip: ``token_usage.billed_pages`` and the indexes on ``sources``."""

import importlib
from unittest.mock import patch

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

from docsgpt.storage.db.repositories.token_usage import TokenUsageRepository


def _has_column(conn) -> bool:
    return bool(conn.execute(text(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'token_usage' AND column_name = 'billed_pages'"
    )).scalar())


def _indexes(conn) -> set:
    return {row[0] for row in conn.execute(text(
        "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() AND tablename = 'sources'"
    ))}


def _pages(conn) -> list:
    return [row[0] for row in conn.execute(text("SELECT billed_pages FROM token_usage ORDER BY id"))]


def test_round_trip_adds_then_drops_the_column(pg_conn):
    migration = importlib.import_module("docsgpt.alembic.versions.0070_ocr_usage")
    with patch.object(migration, "op", Operations(MigrationContext.configure(pg_conn))):
        migration.upgrade()
        migration.upgrade()
        repo = TokenUsageRepository(pg_conn)
        repo.insert(user_id="u", source="ocr", model_id="per-page", cost=0.12, billed_pages=30)
        # A model call has no pages.
        repo.insert(user_id="u", prompt_tokens=5, generated_tokens=7)
        assert _pages(pg_conn) == [30, None]

        migration.downgrade()
        migration.downgrade()
        assert not _has_column(pg_conn)

        migration.upgrade()
        assert _has_column(pg_conn)
        assert _pages(pg_conn) == [None, None]


def test_round_trip_adds_then_drops_the_index_the_sync_scheduler_reads_through(pg_conn):
    """Every five minutes the scheduler reads the sources that have a schedule: most have none."""
    migration = importlib.import_module("docsgpt.alembic.versions.0070_ocr_usage")
    with patch.object(migration, "op", Operations(MigrationContext.configure(pg_conn))):
        migration.upgrade()
        migration.upgrade()
        assert "sources_scheduled_sync_idx" in _indexes(pg_conn)
        definition = pg_conn.execute(text(
            "SELECT indexdef FROM pg_indexes WHERE indexname = 'sources_scheduled_sync_idx'"
        )).scalar()
        assert "(sync_frequency)" in definition and "<> 'never'" in definition

        migration.downgrade()
        migration.downgrade()
        assert "sources_scheduled_sync_idx" not in _indexes(pg_conn)
        migration.upgrade()

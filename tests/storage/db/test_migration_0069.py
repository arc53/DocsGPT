"""``token_usage.billed_pages`` survives an idempotent migration round trip."""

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


def _pages(conn) -> list:
    return [row[0] for row in conn.execute(text("SELECT billed_pages FROM token_usage ORDER BY id"))]


def test_round_trip_adds_then_drops_the_column(pg_conn):
    migration = importlib.import_module("docsgpt.alembic.versions.0069_ocr_usage")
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

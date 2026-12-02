"""Migration 0071 stores ``quota_policies.cost_limit_usd`` to eight decimals, and can go back to four."""

import importlib
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError


@contextmanager
def _migration(conn):
    migration = importlib.import_module("docsgpt.alembic.versions.0071_cost_limit_precision")
    with patch.object(migration, "op", Operations(MigrationContext.configure(conn))):
        yield migration


def _shape(conn) -> tuple:
    return tuple(conn.execute(text(
        "SELECT numeric_precision, numeric_scale FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'quota_policies' AND column_name = 'cost_limit_usd'"
    )).one())


def _set(conn, subject: str, limit: str) -> None:
    conn.execute(
        text(
            "INSERT INTO quota_policies (scope, subject_id, cost_limit_usd) "
            "VALUES ('user', :subject, CAST(:limit AS numeric))"
        ),
        {"subject": subject, "limit": limit},
    )


def _limits(conn) -> dict:
    rows = conn.execute(text("SELECT subject_id, cost_limit_usd::text FROM quota_policies"))
    return {subject: limit for subject, limit in rows}


def _filenode(conn, table: str) -> int:
    return conn.execute(text("SELECT pg_relation_filenode(CAST(:table AS regclass))"), {"table": table}).scalar()


def test_upgrade_keeps_stored_limits_and_then_takes_a_tiny_one(pg_conn):
    with _migration(pg_conn) as migration:
        migration.downgrade()
        assert _shape(pg_conn) == (12, 4)
        _set(pg_conn, "u-plain", "25")
        _set(pg_conn, "u-cents", "0.0123")
        _set(pg_conn, "u-largest", "99999999.9999")
        # What four decimals did to a limit of one OCR page: it became a block.
        _set(pg_conn, "u-lost", "0.00003")
        assert _limits(pg_conn)["u-lost"] == "0.0000"

        migration.upgrade()
        migration.upgrade()

        assert _shape(pg_conn) == (16, 8)
        assert _limits(pg_conn) == {
            "u-plain": "25.00000000",
            "u-cents": "0.01230000",
            "u-largest": "99999999.99990000",
            "u-lost": "0.00000000",
        }
        _set(pg_conn, "u-page", "0.00003")
        _set(pg_conn, "u-smallest", "0.00000001")
        assert (_limits(pg_conn)["u-page"], _limits(pg_conn)["u-smallest"]) == ("0.00003000", "0.00000001")


def test_upgrade_keeps_the_checks_on_the_column(pg_conn):
    with _migration(pg_conn) as migration:
        migration.downgrade()
        migration.upgrade()
        for limit, unlimited in (("-0.00000001", False), ("1", True)):
            with pytest.raises(DBAPIError), pg_conn.begin_nested():
                pg_conn.execute(
                    text(
                        "INSERT INTO quota_policies (scope, subject_id, cost_limit_usd, cost_unlimited) "
                        "VALUES ('user', 'u-bad', CAST(:limit AS numeric), :unlimited)"
                    ),
                    {"limit": limit, "unlimited": unlimited},
                )


def test_upgrade_leaves_token_usage_alone(pg_conn):
    """Only the small policy table is rewritten; the usage table already stores eight decimals."""
    with _migration(pg_conn) as migration:
        migration.downgrade()
        before = _filenode(pg_conn, "token_usage")
        migration.upgrade()
        assert _filenode(pg_conn, "token_usage") == before
        pg_conn.execute(text("INSERT INTO token_usage (user_id, cost) VALUES ('u', 0.00003)"))
        assert pg_conn.execute(text("SELECT cost::text FROM token_usage")).scalar() == "0.00003000"


def test_downgrade_rounds_up_so_a_tiny_limit_does_not_become_a_block(pg_conn):
    with _migration(pg_conn) as migration:
        migration.upgrade()
        _set(pg_conn, "u-page", "0.00003")
        _set(pg_conn, "u-between", "0.00012345")
        _set(pg_conn, "u-plain", "2.5")
        _set(pg_conn, "u-blocked", "0")
        _set(pg_conn, "u-largest", "99999999.99999999")
        pg_conn.execute(
            text("INSERT INTO quota_policies (scope, subject_id, token_limit) VALUES ('user', 'u-none', 5)")
        )
        pg_conn.execute(
            text("INSERT INTO quota_policies (scope, subject_id, cost_unlimited) VALUES ('user', 'u-unlimited', true)")
        )

        migration.downgrade()
        migration.downgrade()

        assert _shape(pg_conn) == (12, 4)
        assert _limits(pg_conn) == {
            "u-page": "0.0001",
            "u-between": "0.0002",
            "u-plain": "2.5000",
            # A limit of zero was a block, and stays one.
            "u-blocked": "0.0000",
            # Rounded up it would not fit the narrower column.
            "u-largest": "99999999.9999",
            # No cost limit is still no cost limit.
            "u-none": None,
            "u-unlimited": None,
        }

        migration.upgrade()
        assert _shape(pg_conn) == (16, 8)
        assert _limits(pg_conn)["u-page"] == "0.00010000"

"""Round-trip the durable steering schema on PostgreSQL."""

from importlib import import_module
from unittest.mock import patch

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, inspect


def test_steering_schema_round_trip(pg_conn: Connection) -> None:
    """Both directions are repeatable and preserve the two existing tables."""
    migration = import_module("docsgpt.alembic.versions.0077_superseded_steering")
    operations = Operations(MigrationContext.configure(pg_conn))
    with patch.object(migration, "op", operations):
        migration.downgrade()
        migration.downgrade()
        schema = inspect(pg_conn)
        messages = {column["name"] for column in schema.get_columns("conversation_messages")}
        superseded = {column["name"] for column in schema.get_columns("superseded_messages")}
        assert "steering_state" not in messages
        assert not {"steering_user_id", "steering_outcomes"} & superseded
        assert "ix_superseded_messages_steering_owner" not in {
            index["name"] for index in schema.get_indexes("superseded_messages")
        }

        migration.upgrade()
        migration.upgrade()
        schema = inspect(pg_conn)
        assert {column["name"] for column in schema.get_columns("conversation_messages")} == messages | {
            "steering_state"
        }
        assert {column["name"] for column in schema.get_columns("superseded_messages")} == superseded | {
            "steering_user_id", "steering_outcomes"
        }
        index = next(
            index for index in schema.get_indexes("superseded_messages")
            if index["name"] == "ix_superseded_messages_steering_owner"
        )
        assert index["column_names"] == ["conversation_id", "steering_user_id"]
        assert "steering_user_id IS NOT NULL" in index["dialect_options"]["postgresql_where"]

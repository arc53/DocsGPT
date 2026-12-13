"""Round-trip the device settings revision with an existing paired device."""

from importlib import import_module
from unittest.mock import patch

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text


def test_device_settings_revision(pg_conn: Connection) -> None:
    """Repeated downgrade and upgrade preserve the mode and initialize the revision."""
    migration = import_module("docsgpt.alembic.versions.0075_device_settings_revision")
    with patch.object(migration, "op", Operations(MigrationContext.configure(pg_conn))):
        migration.downgrade()
        migration.downgrade()
        pg_conn.execute(text(
            "INSERT INTO devices (id, user_id, name, approval_mode, machine_pubkey_fingerprint, token_hash) "
            "VALUES ('paired', 'owner', 'Desk', 'full', 'fp', 'hash')"
        ))
        assert "settings_revision" not in pg_conn.execute(text("SELECT * FROM devices WHERE id = 'paired'")).keys()
        migration.upgrade()
        migration.upgrade()
        assert pg_conn.execute(text(
            "SELECT approval_mode, settings_revision FROM devices WHERE id = 'paired'"
        )).one() == ("full", 0)

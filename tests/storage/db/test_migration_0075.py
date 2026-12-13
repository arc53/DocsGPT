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
        pg_conn.execute(text(
            "INSERT INTO devices (id, user_id, name, approval_mode, machine_pubkey_fingerprint, token_hash, "
            "settings_revision) VALUES ('paired', 'owner', 'Desk', 'full', 'fp', 'hash', 7)"
        ))
        migration.downgrade()
        migration.downgrade()
        paired = pg_conn.execute(text("SELECT * FROM devices WHERE id = 'paired'")).mappings().one()
        assert "settings_revision" not in paired
        assert paired["approval_mode"] == "full"
        migration.upgrade()
        migration.upgrade()
        assert pg_conn.execute(text(
            "SELECT approval_mode, settings_revision FROM devices WHERE id = 'paired'"
        )).one() == ("full", 0)

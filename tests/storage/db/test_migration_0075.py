"""Round-trip the device settings revision with an existing paired device."""

from importlib import import_module
from unittest.mock import patch

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection

from docsgpt.storage.db.repositories.devices import DevicesRepository


def test_device_settings_revision(pg_conn: Connection) -> None:
    """A rollback preserves settings without letting stale clients reuse a revision."""
    migration = import_module("docsgpt.alembic.versions.0075_device_settings_revision")
    devices = DevicesRepository(pg_conn)
    paired = devices.create(
        "paired", "owner", "Desk", machine_pubkey_fingerprint="fp", token_hash="hash", approval_mode="full"
    )
    assert paired["settings_revision"] == 0
    with patch.object(migration, "op", Operations(MigrationContext.configure(pg_conn))):
        migration.downgrade()
        migration.downgrade()
        paired = devices.get("paired")
        assert paired is not None
        assert "settings_revision" not in paired
        assert paired["approval_mode"] == "full"
        with patch("secrets.randbits", return_value=2**52 - 1):
            migration.upgrade()
        assert not devices.update("paired", "owner", {"approval_mode": "ask"}, expected_revision=0)
        with patch("secrets.randbits", return_value=41):
            migration.upgrade()
        paired = devices.get("paired")
        assert paired is not None
        assert paired["approval_mode"] == "full"
        assert paired["settings_revision"] == 2**52
        assert devices.update("paired", "owner", {"approval_mode": "ask"}, expected_revision=2**52)
        paired = devices.get("paired")
        assert paired is not None
        assert paired["approval_mode"] == "ask"
        assert paired["settings_revision"] == 2**52 + 1

        migration.downgrade()
        with patch("secrets.randbits", return_value=41):
            migration.upgrade()
        assert not devices.update("paired", "owner", {"approval_mode": "full"}, expected_revision=2**52)
        assert devices.update("paired", "owner", {"approval_mode": "full"}, expected_revision=42)

        new = devices.create("new", "owner", "Laptop", machine_pubkey_fingerprint="new-fp", token_hash="new-hash")
        assert new["settings_revision"] == 0

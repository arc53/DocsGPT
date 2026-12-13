"""Order edits to device settings independently of CLI heartbeats."""

import secrets

from alembic import op

revision = "0075_device_settings_revision"
down_revision = "0074_name_trigram_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Give existing devices a fresh revision after rollback and start new devices at zero."""
    # A tab can retain a revision across downgrade and re-upgrade. Seed once
    # so PostgreSQL can use a constant default without rewriting the table.
    # Leave room for increments within JavaScript's safe integer range.
    seed = secrets.randbits(52) + 1
    op.execute(f"ALTER TABLE devices ADD COLUMN IF NOT EXISTS settings_revision BIGINT NOT NULL DEFAULT {seed}")
    op.execute("ALTER TABLE devices ALTER COLUMN settings_revision SET DEFAULT 0")


def downgrade() -> None:
    """Remove the ordering counter without changing device settings."""
    op.execute("ALTER TABLE devices DROP COLUMN IF EXISTS settings_revision")

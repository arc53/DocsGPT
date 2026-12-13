"""Order edits to device settings independently of CLI heartbeats."""

from alembic import op

revision = "0075_device_settings_revision"
down_revision = "0074_name_trigram_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Start existing and new devices at revision zero."""
    op.execute("ALTER TABLE devices ADD COLUMN IF NOT EXISTS settings_revision BIGINT NOT NULL DEFAULT 0")


def downgrade() -> None:
    """Remove the ordering counter without changing device settings."""
    op.execute("ALTER TABLE devices DROP COLUMN IF EXISTS settings_revision")

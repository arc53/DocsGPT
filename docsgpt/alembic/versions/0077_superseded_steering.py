"""Retain steering outcomes after a native turn's journal is deleted."""

from alembic import op

revision = "0077_superseded_steering"
down_revision = "0076_monitor_paused_kind"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Store accepted instructions with the message and preserve retired outcomes."""
    op.execute("ALTER TABLE conversation_messages ADD COLUMN IF NOT EXISTS steering_state jsonb")
    op.execute(
        "ALTER TABLE superseded_messages ADD COLUMN IF NOT EXISTS steering_user_id text, "
        "ADD COLUMN IF NOT EXISTS steering_outcomes jsonb"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_superseded_messages_steering_owner "
        "ON superseded_messages (conversation_id, steering_user_id) "
        "WHERE steering_user_id IS NOT NULL"
    )


def downgrade() -> None:
    """Remove superseded steering recovery data."""
    op.execute("DROP INDEX IF EXISTS ix_superseded_messages_steering_owner")
    op.execute(
        "ALTER TABLE superseded_messages DROP COLUMN IF EXISTS steering_outcomes, "
        "DROP COLUMN IF EXISTS steering_user_id"
    )
    op.execute("ALTER TABLE conversation_messages DROP COLUMN IF EXISTS steering_state")

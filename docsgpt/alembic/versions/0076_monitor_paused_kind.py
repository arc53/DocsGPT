"""Record why a monitor paused independently of its display text."""

from alembic import op

revision = "0076_monitor_paused_kind"
down_revision = "0075_device_settings_revision"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Classify legacy pauses without changing their text or overwriting newer codes."""
    op.execute("ALTER TABLE monitors ADD COLUMN IF NOT EXISTS paused_kind TEXT")
    op.execute(
        """
        UPDATE monitors AS m
           SET paused_kind = CASE
               WHEN m.paused_reason = 'paused by the user' THEN 'user'
               WHEN m.paused_reason = 'repeated errors' THEN 'errors'
               WHEN m.paused_reason ~
                    '^unreachable since [0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]+)?Z$'
                   THEN 'unreachable'
               WHEN m.paused_reason = 'woke too often' THEN 'breaker'
               WHEN m.paused_reason = 'judge budget used up' THEN 'budget'
               WHEN m.paused_reason = 'source no longer allowed' THEN 'revoked'
           END
          FROM schedules AS s
         WHERE s.id = m.schedule_id
           AND s.trigger_type = 'monitor'
           AND s.status = 'paused'
           AND m.paused_kind IS NULL
        """
    )


def downgrade() -> None:
    """Drop the code and keep the original reasons for old readers."""
    op.execute("ALTER TABLE monitors DROP COLUMN IF EXISTS paused_kind")

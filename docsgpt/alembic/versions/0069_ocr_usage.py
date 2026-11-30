"""0069 OCR usage and source scheduling — the pages a billed OCR request covered, and an index for the sync tick.

* ``token_usage.billed_pages``: how many pages the request a row records was
  billed for. Set on rows of ``source = 'ocr'``, one per request to a remote
  OCR engine (``docsgpt/parser/file/ocr_usage.py``), so pages can be summed
  and shown beside the cost; NULL on every other row, a model call having no
  pages.
* ``sources_scheduled_sync_idx``: the sources that have a sync schedule
  (``sync_frequency`` other than ``never``), which the scheduler reads every
  five minutes to find the ones that are due (``docsgpt/worker.py``,
  ``_due_syncs``). Partial, since most sources have none.

Idempotent both ways; downgrade drops the column and the index.

Revision ID: 0069_ocr_usage
Revises: 0068_source_remote_files
"""

from alembic import op

revision = "0069_ocr_usage"
down_revision = "0068_source_remote_files"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add ``token_usage.billed_pages`` and the index of scheduled sources."""
    op.execute("ALTER TABLE token_usage ADD COLUMN IF NOT EXISTS billed_pages INTEGER")
    op.execute(
        "CREATE INDEX IF NOT EXISTS sources_scheduled_sync_idx ON sources (sync_frequency) "
        "WHERE sync_frequency <> 'never'"
    )


def downgrade() -> None:
    """Drop the index of scheduled sources and ``token_usage.billed_pages``."""
    op.execute("DROP INDEX IF EXISTS sources_scheduled_sync_idx")
    op.execute("ALTER TABLE token_usage DROP COLUMN IF EXISTS billed_pages")

"""0069 OCR usage — the pages a billed OCR request covered.

* ``token_usage.billed_pages``: how many pages the request a row records was
  billed for. Set on rows of ``source = 'ocr'``, one per request to a remote
  OCR engine (``docsgpt/parser/file/ocr_usage.py``), so pages can be summed
  and shown beside the cost; NULL on every other row, a model call having no
  pages.

Idempotent both ways; downgrade drops the column.

Revision ID: 0069_ocr_usage
Revises: 0068_source_remote_files
"""

from alembic import op

revision = "0069_ocr_usage"
down_revision = "0068_source_remote_files"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add ``token_usage.billed_pages``."""
    op.execute("ALTER TABLE token_usage ADD COLUMN IF NOT EXISTS billed_pages INTEGER")


def downgrade() -> None:
    """Drop ``token_usage.billed_pages``."""
    op.execute("ALTER TABLE token_usage DROP COLUMN IF EXISTS billed_pages")

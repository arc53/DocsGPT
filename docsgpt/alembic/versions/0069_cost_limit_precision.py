"""0069 cost limit precision — a cost limit to eight decimal places, as costs are recorded.

``quota_policies.cost_limit_usd`` was ``NUMERIC(12,4)``, so no limit could be
under $0.0001, and a smaller one was rounded on the way in: $0.00003 was
stored as 0, which blocks the user. A call's cost is recorded to eight places
(``token_usage.cost`` is ``NUMERIC(12,8)``): a page of OCR is about $0.00003,
and a call to a cheap model is a fraction of a cent.

The column becomes ``NUMERIC(16,8)``: the scale of ``token_usage.cost``, with
the eight whole digits it had, so every stored limit still fits and none
changes value. A limit already rounded to 0 stays 0; the upgrade cannot tell
it from a deliberate block.

Changing a numeric's scale rewrites the table under an ``ACCESS EXCLUSIVE``
lock. ``quota_policies`` holds a few rows per team and per user with an
override, so that is brief. ``token_usage`` is not touched.

Idempotent both ways: the column is altered only while it has the other
scale. Downgrade goes back to four places, rounding up so that a limit under
$0.0001 becomes $0.0001 and not a block, and capping at the most the narrower
column holds.

Revision ID: 0069_cost_limit_precision
Revises: 0068_source_remote_files
"""

from alembic import op

revision = "0069_cost_limit_precision"
down_revision = "0068_source_remote_files"
branch_labels = None
depends_on = None


def _scale() -> int:
    """Return the number of decimal places ``quota_policies.cost_limit_usd`` has now."""
    return op.get_bind().exec_driver_sql(
        "SELECT numeric_scale FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'quota_policies' "
        "AND column_name = 'cost_limit_usd'"
    ).scalar()


def upgrade() -> None:
    """Store ``quota_policies.cost_limit_usd`` to eight decimal places."""
    if _scale() != 8:
        op.execute("ALTER TABLE quota_policies ALTER COLUMN cost_limit_usd TYPE NUMERIC(16,8)")


def downgrade() -> None:
    """Store ``quota_policies.cost_limit_usd`` to four decimal places, rounding up."""
    if _scale() != 4:
        op.execute(
            # LEAST skips a NULL, so a row without a cost limit is passed through by hand.
            "ALTER TABLE quota_policies ALTER COLUMN cost_limit_usd TYPE NUMERIC(12,4) USING CASE "
            "WHEN cost_limit_usd IS NULL THEN NULL "
            "ELSE LEAST(CEIL(cost_limit_usd * 10000) / 10000, 99999999.9999) END"
        )

"""0069 human in the loop — the schema for pausing a run until a person answers.

One migration for the whole feature; each section has its own upgrade and
downgrade helper, applied in order (and undone in reverse).

* **Tool call decisions.** ``tool_call_attempts`` records who approved or
  denied a call that waited for approval, and when: ``decision``
  (``approved`` or ``denied``), ``decided_at``, ``decided_by_kind`` (``user``:
  a person decided, ``api_key``: a request carrying the agent's key did) and
  ``decided_by`` (the person's user id; NULL for an API key, which is nobody,
  never the agent's owner). ``tool_call_attempts_decision_chk`` keeps the four
  all set or all NULL, and ``decided_by`` set exactly for a person. A call
  nobody was asked about carries no decision; rows written before this keep
  none. Metadata-only columns, no backfill.

Idempotent both ways; downgrade drops what each section added.

Revision ID: 0069_human_in_the_loop
Revises: 0068_source_remote_files
"""

from alembic import op

revision = "0069_human_in_the_loop"
down_revision = "0068_source_remote_files"
branch_labels = None
depends_on = None


def _add_constraint(table: str, name: str, definition: str) -> None:
    """Replace ``name`` on ``table`` with ``definition`` (idempotent)."""
    op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}")
    op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} {definition}")


# --- Tool call decisions ------------------------------------------------------


def _upgrade_tool_call_decisions() -> None:
    """Add who decided a tool call's approval, and when, to ``tool_call_attempts``."""
    op.execute(
        """
        ALTER TABLE tool_call_attempts
            ADD COLUMN IF NOT EXISTS decision        text,
            ADD COLUMN IF NOT EXISTS decided_by      text,
            ADD COLUMN IF NOT EXISTS decided_by_kind text,
            ADD COLUMN IF NOT EXISTS decided_at      timestamptz
        """
    )
    _add_constraint(
        "tool_call_attempts",
        "tool_call_attempts_decision_chk",
        """
        CHECK (
            (decision IS NULL AND decided_by IS NULL AND decided_by_kind IS NULL AND decided_at IS NULL)
            OR (
                -- Never NULL: a CHECK that comes out NULL passes.
                COALESCE(decision IN ('approved', 'denied'), false)
                AND decided_at IS NOT NULL
                AND (
                    (decided_by_kind IS NOT DISTINCT FROM 'user' AND decided_by IS NOT NULL)
                    OR (decided_by_kind IS NOT DISTINCT FROM 'api_key' AND decided_by IS NULL)
                )
            )
        )
        """,
    )


def _downgrade_tool_call_decisions() -> None:
    """Drop the decision columns (their check goes with them)."""
    op.execute("ALTER TABLE tool_call_attempts DROP CONSTRAINT IF EXISTS tool_call_attempts_decision_chk")
    op.execute(
        """
        ALTER TABLE tool_call_attempts
            DROP COLUMN IF EXISTS decided_at,
            DROP COLUMN IF EXISTS decided_by_kind,
            DROP COLUMN IF EXISTS decided_by,
            DROP COLUMN IF EXISTS decision
        """
    )


# --- Apply ---------------------------------------------------------------------


def upgrade() -> None:
    """Apply every section, in order."""
    _upgrade_tool_call_decisions()


def downgrade() -> None:
    """Undo every section, in reverse order."""
    _downgrade_tool_call_decisions()

"""0069 human in the loop — the schema for pausing a run until a person answers.

One migration for the whole feature; each section has its own upgrade and
downgrade helper. Upgrade creates the two new tables before it alters the
three existing ones (see the last paragraph); downgrade undoes the sections
in the order listed here, last first.

* **Tool call decisions.** ``tool_call_attempts`` records who approved or
  denied a call that waited for approval, and when: ``decision``
  (``approved`` or ``denied``), ``decided_at``, ``decided_by_kind`` (``user``:
  a person decided, ``api_key``: a request carrying the agent's key did) and
  ``decided_by`` (the person's user id; NULL for an API key, which is nobody,
  never the agent's owner). ``tool_call_attempts_decision_chk`` keeps the four
  all set or all NULL, and ``decided_by`` set exactly for a person. A call
  nobody was asked about carries no decision; rows written before this keep
  none. Metadata-only columns, no backfill.
* **Waiting runs.** ``workflow_runs.status`` may be ``waiting``: the run
  stopped at an Ask a Person step until a person answers. ``checkpoint``
  (jsonb) holds what a resume rebuilds the run from (state, the node it
  stopped at, the step count, the payer, the trigger); NULL for every other
  run. Downgrade ends waiting runs as ``failed`` first.
* **Person requests.** ``person_requests``: one row per question a run puts
  to people. The workspace is ``team_id`` (NULL for Personal) and
  ``owner_id`` (the Personal owner, or the team's principal), as on the
  items it comes from; ``asked_user_ids`` lists the people who may answer
  (GIN-indexed for "open requests that ask me"). ``kind`` is ``step`` (a
  workflow step) or ``tool`` (a tool call waiting for approval); ``status``
  is ``open``, ``answered``, ``expired`` or ``cancelled``; the answer
  columns are set exactly when it was answered, ``closed_at`` exactly when
  it is no longer open. At most one open request per run. Deleting the chat
  a request came from leaves the request (``conversation_id`` becomes NULL):
  the run still waits on it and the people asked can still answer it.
* **Agent run pauses.** ``agent_run_pauses``: an agent run with nobody in
  the chat (scheduled, webhook, API) stopped at a tool call that needs
  approval while a ``tool`` request asks someone (the agent's
  ``unattended_approvals`` setting). ``state`` (``json``, key order kept: the
  resumed turn replays it to the model) holds the paused turn and what the
  run needs to go on; ``current_call_id`` the call the open request is
  about; ``request_id`` that request (NULL for the moment between two calls
  of one turn), and the pause goes with it. ``status`` is ``waiting``, or
  ``resuming`` once a resume claimed it.
* **Scheduled run endings.** ``schedule_runs.error_type`` may be
  ``request_expired``, ``request_cancelled`` or ``request_denied``: a
  scheduled workflow run that ended at its Ask a Person step says why, and
  so does a scheduled run that could not finish after a person's tool
  request stopped one of its calls (denied, expired or cancelled).
  Downgrade records them as ``agent_error``, as before.

Idempotent both ways; downgrade drops what each section added.

The checks on ``tool_call_attempts`` (written by every tool call),
``workflow_runs`` and ``schedule_runs`` are added ``NOT VALID``, which scans
nothing, then validated in an autocommit block, which scans the table under a
lock that lets reads and writes go on (as 0016 intends, and 0018 does for its
index). The ``ALTER`` still takes each table's ``ACCESS EXCLUSIVE`` lock, held
until the block commits what the migration did before it, so those sections
run last: the new tables come first, and their foreign keys wait for their
locks on ``teams``, ``conversations``, ``agents`` and ``workflow_runs``
before any tool call or run is kept waiting. Every section is idempotent,
so a run that fails after the block just runs again.

Revision ID: 0069_human_in_the_loop
Revises: 0068_source_remote_files
"""

from alembic import op

revision = "0069_human_in_the_loop"
down_revision = "0068_source_remote_files"
branch_labels = None
depends_on = None


def _add_constraint(table: str, name: str, definition: str, *, not_valid: bool = False) -> None:
    """Replace ``name`` on ``table`` with ``definition`` (idempotent).

    Args:
        table: The table.
        name: The constraint.
        definition: Its ``CHECK (…)``.
        not_valid: Add it without checking the rows already there (:func:`_validate` checks them after).
    """
    op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}")
    suffix = " NOT VALID" if not_valid else ""
    op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} {definition.rstrip()}{suffix}")


def _validate(*constraints: tuple[str, str]) -> None:
    """Check the rows already in each table against its ``NOT VALID`` constraint, outside the transaction.

    ``VALIDATE CONSTRAINT`` takes a ``SHARE UPDATE EXCLUSIVE`` lock: the table stays readable and writable
    while it is scanned. In the migration's transaction the ``ACCESS EXCLUSIVE`` lock of the ``ADD`` would be
    held through the scan, so it runs in an autocommit block.

    Args:
        constraints: ``(table, constraint)`` pairs.
    """
    with op.get_context().autocommit_block():
        for table, name in constraints:
            op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")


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
        not_valid=True,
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


# --- Waiting runs ---------------------------------------------------------------


def _upgrade_waiting_runs() -> None:
    """Allow ``waiting`` on ``workflow_runs`` and add the ``checkpoint`` a resume reads."""
    op.execute("ALTER TABLE workflow_runs ADD COLUMN IF NOT EXISTS checkpoint jsonb")
    _add_constraint(
        "workflow_runs",
        "workflow_runs_status_chk",
        "CHECK (status IN ('pending', 'running', 'waiting', 'completed', 'failed'))",
        not_valid=True,
    )


def _downgrade_waiting_runs() -> None:
    """End waiting runs as failed, restore the old status check, drop ``checkpoint``."""
    op.execute(
        """
        UPDATE workflow_runs
        SET status = 'failed', ended_at = COALESCE(ended_at, now())
        WHERE status = 'waiting'
        """
    )
    _add_constraint(
        "workflow_runs",
        "workflow_runs_status_chk",
        "CHECK (status IN ('pending', 'running', 'completed', 'failed'))",
        not_valid=True,
    )
    op.execute("ALTER TABLE workflow_runs DROP COLUMN IF EXISTS checkpoint")
    _validate(("workflow_runs", "workflow_runs_status_chk"))


# --- Person requests ------------------------------------------------------------


def _upgrade_person_requests() -> None:
    """Create ``person_requests`` with its checks and the indexes its reads use."""
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS person_requests (
            id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            team_id          uuid REFERENCES teams(id) ON DELETE CASCADE,
            owner_id         text NOT NULL,
            kind             text NOT NULL,
            status           text NOT NULL DEFAULT 'open',
            workflow_run_id  uuid REFERENCES workflow_runs(id) ON DELETE CASCADE,
            node_id          text,
            conversation_id  uuid REFERENCES conversations(id) ON DELETE SET NULL,
            agent_id         uuid REFERENCES agents(id) ON DELETE SET NULL,
            starter_id       text,
            trigger          text NOT NULL DEFAULT 'app',
            title            text NOT NULL,
            message          text NOT NULL DEFAULT '',
            answers          jsonb NOT NULL DEFAULT '[]'::jsonb,
            fields           jsonb NOT NULL DEFAULT '[]'::jsonb,
            details          jsonb NOT NULL DEFAULT '{}'::jsonb,
            ask              jsonb NOT NULL DEFAULT '{}'::jsonb,
            asked_user_ids   text[] NOT NULL,
            deadline         timestamptz NOT NULL,
            answer           text,
            answered_by      text,
            answered_at      timestamptz,
            comment          text,
            field_values     jsonb,
            closed_at        timestamptz,
            created_at       timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    checks = {
        "person_requests_kind_chk": "CHECK (kind IN ('step', 'tool'))",
        "person_requests_status_chk": "CHECK (status IN ('open', 'answered', 'expired', 'cancelled'))",
        "person_requests_trigger_chk": "CHECK (trigger IN ('app', 'schedule', 'webhook', 'api'))",
        # Personal: a person owns it and there is no team; a team: its principal owns it.
        "person_requests_workspace_chk": """
            CHECK (
                (team_id IS NULL AND left(owner_id, 8) <> '__team__')
                OR (team_id IS NOT NULL AND owner_id = '__team__' || team_id::text)
            )
        """,
        # A workflow step names its run and node.
        "person_requests_step_chk": """
            CHECK (kind <> 'step' OR (workflow_run_id IS NOT NULL AND node_id IS NOT NULL))
        """,
        "person_requests_asked_chk": "CHECK (cardinality(asked_user_ids) > 0)",
        "person_requests_deadline_chk": "CHECK (deadline > created_at)",
        # Answered: the answer is whole. Not answered: no part of one, nor a comment or values.
        "person_requests_answer_chk": """
            CHECK (
                CASE WHEN status = 'answered'
                    THEN num_nulls(answer, answered_by, answered_at) = 0
                    ELSE num_nonnulls(answer, answered_by, answered_at, comment, field_values) = 0
                END
            )
        """,
        "person_requests_closed_chk": "CHECK ((status = 'open') = (closed_at IS NULL))",
    }
    for name, definition in checks.items():
        _add_constraint("person_requests", name, definition)
    for statement in (
        # Open (and past) requests that ask a person: ``asked_user_ids @> ARRAY[:user]``.
        "CREATE INDEX IF NOT EXISTS person_requests_asked_gin ON person_requests USING gin (asked_user_ids)",
        # The expiry sweep.
        "CREATE INDEX IF NOT EXISTS person_requests_open_deadline_idx ON person_requests (deadline) "
        "WHERE status = 'open'",
        # A run waits on one request at a time.
        "CREATE UNIQUE INDEX IF NOT EXISTS person_requests_open_run_uidx ON person_requests (workflow_run_id) "
        "WHERE status = 'open' AND workflow_run_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS person_requests_run_idx ON person_requests (workflow_run_id, created_at) "
        "WHERE workflow_run_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS person_requests_conversation_idx ON person_requests (conversation_id, created_at) "
        "WHERE conversation_id IS NOT NULL",
        # What a person asked: History and "Waiting for".
        "CREATE INDEX IF NOT EXISTS person_requests_starter_idx ON person_requests (starter_id, created_at DESC) "
        "WHERE starter_id IS NOT NULL",
        # History by time, and the cascades from teams and agents.
        "CREATE INDEX IF NOT EXISTS person_requests_closed_idx ON person_requests (closed_at DESC) "
        "WHERE closed_at IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS person_requests_team_idx ON person_requests (team_id) WHERE team_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS person_requests_agent_idx ON person_requests (agent_id) WHERE agent_id IS NOT NULL",
        # The cap on an agent's open tool requests (``count_open_tool_for_agent``).
        "CREATE INDEX IF NOT EXISTS person_requests_open_tool_agent_idx ON person_requests (agent_id) "
        "WHERE status = 'open' AND kind = 'tool'",
        # The tool requests about a paused run (the reconcile and the pause sweep start from the pause).
        "CREATE INDEX IF NOT EXISTS person_requests_pause_idx ON person_requests ((details ->> 'pause_id')) "
        "WHERE kind = 'tool'",
    ):
        op.execute(statement)


def _downgrade_person_requests() -> None:
    """Drop ``person_requests`` (its checks and indexes go with it)."""
    op.execute("DROP TABLE IF EXISTS person_requests")


# --- Agent run pauses -----------------------------------------------------------


def _upgrade_agent_run_pauses() -> None:
    """Create ``agent_run_pauses``: a paused agent run waiting on a ``tool`` request."""
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_run_pauses (
            id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            request_id       uuid REFERENCES person_requests(id) ON DELETE CASCADE,
            current_call_id  text NOT NULL,
            status           text NOT NULL DEFAULT 'waiting',
            trigger          text NOT NULL,
            state            json NOT NULL,
            created_at       timestamptz NOT NULL DEFAULT now(),
            updated_at       timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    checks = {
        "agent_run_pauses_status_chk": "CHECK (status IN ('waiting', 'resuming'))",
        "agent_run_pauses_trigger_chk": "CHECK (trigger IN ('schedule', 'webhook', 'api'))",
        "agent_run_pauses_call_chk": "CHECK (current_call_id <> '')",
    }
    for name, definition in checks.items():
        _add_constraint("agent_run_pauses", name, definition)
    for statement in (
        # The pause a request is about (the resume finds it from the request, the reconcile the other way).
        "CREATE UNIQUE INDEX IF NOT EXISTS agent_run_pauses_request_uidx ON agent_run_pauses (request_id) "
        "WHERE request_id IS NOT NULL",
        # The sweep of pauses a dead resume or a broken pause left behind.
        "CREATE INDEX IF NOT EXISTS agent_run_pauses_status_idx ON agent_run_pauses (status, updated_at)",
    ):
        op.execute(statement)


def _downgrade_agent_run_pauses() -> None:
    """Drop ``agent_run_pauses`` (its checks and indexes go with it)."""
    op.execute("DROP TABLE IF EXISTS agent_run_pauses")


# --- Scheduled run endings ------------------------------------------------------

#: ``schedule_runs.error_type`` as 0065 left it.
_RUN_ERRORS = (
    "'auth_expired', 'tool_not_allowed', 'budget_exceeded', 'timeout', 'agent_error', 'internal', 'missed', "
    "'overlap', 'stream_error', 'empty_output', 'cannot_complete', 'owner_inactive', "
    "'payer_out_of_allowance', 'payer_left', 'no_payer'"
)
#: A scheduled run a person's request stopped: nobody answered in time, it was cancelled, or (a tool request) a
#: person denied the call.
_REQUEST_ENDINGS = "'request_expired', 'request_cancelled', 'request_denied'"


def _upgrade_schedule_run_errors() -> None:
    """Let a scheduled run's ``error_type`` name how a request stopped it (checked by :func:`_validate`)."""
    _add_constraint(
        "schedule_runs",
        "schedule_runs_error_type_chk",
        f"CHECK (error_type IS NULL OR error_type IN ({_RUN_ERRORS}, {_REQUEST_ENDINGS}))",
        not_valid=True,
    )


def _downgrade_schedule_run_errors() -> None:
    """Record those endings as ``agent_error`` again, as before, and put the old check back."""
    op.execute(f"UPDATE schedule_runs SET error_type = 'agent_error' WHERE error_type IN ({_REQUEST_ENDINGS})")
    _add_constraint(
        "schedule_runs",
        "schedule_runs_error_type_chk",
        f"CHECK (error_type IS NULL OR error_type IN ({_RUN_ERRORS}))",
        not_valid=True,
    )
    _validate(("schedule_runs", "schedule_runs_error_type_chk"))


# --- Apply ---------------------------------------------------------------------


def upgrade() -> None:
    """Apply every section: the new tables first, the busy tables' exclusive locks last, just before the commit."""
    _upgrade_person_requests()
    _upgrade_agent_run_pauses()
    _upgrade_tool_call_decisions()
    _upgrade_waiting_runs()
    _upgrade_schedule_run_errors()
    _validate(
        ("tool_call_attempts", "tool_call_attempts_decision_chk"),
        ("workflow_runs", "workflow_runs_status_chk"),
        ("schedule_runs", "schedule_runs_error_type_chk"),
    )


def downgrade() -> None:
    """Undo every section, in reverse order."""
    _downgrade_schedule_run_errors()
    _downgrade_agent_run_pauses()
    _downgrade_person_requests()
    _downgrade_waiting_runs()
    _downgrade_tool_call_decisions()

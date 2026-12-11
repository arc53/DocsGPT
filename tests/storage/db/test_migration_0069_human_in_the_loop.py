"""0069 human in the loop survives an idempotent migration round trip, section by section."""

import contextlib
import importlib
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from docsgpt.storage.db.models import metadata

_MIGRATION = "docsgpt.alembic.versions.0069_human_in_the_loop"

_AT = "2026-11-29T10:00:00Z"

_DECISION_COLUMNS = {"decision", "decided_by", "decided_by_kind", "decided_at"}


@contextlib.contextmanager
def _ops(conn, statements: list | None = None):
    """The migration's ``op`` on the test's connection, its autocommit blocks run in the test's transaction.

    ``statements``, when given, collects ``(in_autocommit_block, sql)`` for every statement it runs.
    """
    migration = importlib.import_module(_MIGRATION)
    ops = Operations(MigrationContext.configure(conn))
    autocommit = {"on": False}

    @contextlib.contextmanager
    def _block(self):
        autocommit["on"] = True
        try:
            yield
        finally:
            autocommit["on"] = False

    execute = ops.execute

    def _execute(sql, *args, **kwargs):
        if statements is not None:
            statements.append((autocommit["on"], " ".join(str(sql).split())))
        return execute(sql, *args, **kwargs)

    with patch.object(migration, "op", ops), patch.object(MigrationContext, "autocommit_block", _block), patch.object(
        ops, "execute", _execute
    ):
        yield migration


def _columns(conn, table: str) -> set:
    return set(
        conn.execute(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = :t"
            ),
            {"t": table},
        ).scalars()
    )


def _insert_attempt(conn, call_id: str, **decision) -> None:
    columns = ["call_id", "tool_name", "action_name", "arguments", "status", "user_id", *decision]
    values = [":call_id", "'t'", "'a'", "'{}'::jsonb", "'executed'", "'alice'", *(f":{k}" for k in decision)]
    conn.execute(
        text(f"INSERT INTO tool_call_attempts ({', '.join(columns)}) VALUES ({', '.join(values)})"),
        {"call_id": call_id, **decision},
    )


def _exclusive_locks(conn, tables: tuple) -> list:
    """The ``tables`` this connection's transaction holds an ``ACCESS EXCLUSIVE`` lock on."""
    return sorted(
        conn.execute(
            text(
                "SELECT c.relname FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
                "WHERE l.pid = pg_backend_pid() AND l.granted AND l.mode = 'AccessExclusiveLock' "
                "AND c.relname = ANY(:tables)"
            ),
            {"tables": list(tables)},
        ).scalars()
    )


def _validated(conn, name: str) -> bool:
    return conn.execute(text("SELECT convalidated FROM pg_constraint WHERE conname = :n"), {"n": name}).scalar()


class TestBigTableChecks:
    """A check on a table every run or tool call writes is added without a long lock, then validated."""

    @pytest.mark.parametrize(
        "table, name",
        [
            ("tool_call_attempts", "tool_call_attempts_decision_chk"),
            ("workflow_runs", "workflow_runs_status_chk"),
            ("schedule_runs", "schedule_runs_error_type_chk"),
        ],
    )
    def test_added_not_valid_then_validated_outside_the_transaction(self, pg_conn, table, name):
        statements: list = []
        with _ops(pg_conn, statements) as migration:
            migration.upgrade()
        added = [sql for _block, sql in statements if f"ADD CONSTRAINT {name}" in sql]
        assert added and all(sql.endswith("NOT VALID") for sql in added)
        assert (True, f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}") in statements
        assert _validated(pg_conn, name)

    def test_the_big_tables_are_locked_only_after_the_new_tables_exist(self, pg_conn):
        """The new tables' foreign keys wait for locks on other tables; no exclusive lock is held while they do."""
        hot = ("tool_call_attempts", "workflow_runs", "schedule_runs")
        held_at_create: dict = {}
        statements: list = []
        with _ops(pg_conn, statements) as migration:
            execute = migration.op.execute

            def _watch(sql, *args, **kwargs):
                create = " ".join(str(sql).split())
                if create.startswith("CREATE TABLE IF NOT EXISTS "):
                    held_at_create[create.split()[5]] = _exclusive_locks(pg_conn, hot)
                return execute(sql, *args, **kwargs)

            with patch.object(migration.op, "execute", _watch):
                migration.upgrade()
        assert held_at_create.keys() == {"person_requests", "agent_run_pauses"}
        assert held_at_create == {"person_requests": [], "agent_run_pauses": []}
        # The exclusive locks come last: nothing but the checks' tables between them and the commit.
        in_tx = [sql for block, sql in statements if not block]
        first_hot = min(i for i, sql in enumerate(in_tx) if sql.startswith(tuple(f"ALTER TABLE {t} " for t in hot)))
        assert all(sql.startswith(tuple(f"ALTER TABLE {t} " for t in hot)) for sql in in_tx[first_hot:])

    def test_the_downgrade_restores_the_status_check_the_same_way(self, pg_conn):
        statements: list = []
        with _ops(pg_conn, statements) as migration:
            migration.upgrade()
            statements.clear()
            migration.downgrade()
        added = [sql for _block, sql in statements if "ADD CONSTRAINT workflow_runs_status_chk" in sql]
        assert added and all(sql.endswith("NOT VALID") for sql in added)
        assert (True, "ALTER TABLE workflow_runs VALIDATE CONSTRAINT workflow_runs_status_chk") in statements
        assert _validated(pg_conn, "workflow_runs_status_chk")


def test_alembic_runs_the_validation_outside_its_transaction(pg_engine):
    """Down to 0068 and back up to head through Alembic itself, autocommit block included."""
    ini = Path(__file__).resolve().parents[3] / "docsgpt" / "alembic.ini"
    url = pg_engine.url.render_as_string(hide_password=False)
    for args in (("downgrade", "0068_source_remote_files"), ("upgrade", "head")):
        subprocess.check_call(
            [sys.executable, "-m", "alembic", "-c", str(ini), *args],
            timeout=120,
            env={**os.environ, "POSTGRES_URI": url},
        )
    with pg_engine.connect() as conn:
        assert _validated(conn, "tool_call_attempts_decision_chk")
        assert _validated(conn, "workflow_runs_status_chk")
        assert _validated(conn, "schedule_runs_error_type_chk")


class TestToolCallDecisions:
    """Section 0.1: who approved or denied a tool call, and when."""

    def test_round_trip_adds_then_drops_the_columns(self, pg_conn):
        with _ops(pg_conn) as migration:
            migration.upgrade()
            migration.upgrade()
            assert _DECISION_COLUMNS <= _columns(pg_conn, "tool_call_attempts")
            _insert_attempt(
                pg_conn, "person", decision="approved", decided_by="alice", decided_by_kind="user",
                decided_at=_AT,
            )
            _insert_attempt(
                pg_conn, "key", decision="denied", decided_by=None, decided_by_kind="api_key",
                decided_at=_AT,
            )
            # A call nobody was asked about carries no decision.
            _insert_attempt(pg_conn, "ungated")

            migration.downgrade()
            migration.downgrade()
            assert not (_DECISION_COLUMNS & _columns(pg_conn, "tool_call_attempts"))

            migration.upgrade()
            assert _DECISION_COLUMNS <= _columns(pg_conn, "tool_call_attempts")

    def test_a_decision_is_whole_and_names_a_person_only_when_one_decided(self, pg_conn):
        refused = [
            # A person's decision names the person.
            {"decision": "approved", "decided_by": None, "decided_by_kind": "user", "decided_at": _AT},
            # An API key is not a person: it names nobody.
            {"decision": "approved", "decided_by": "alice", "decided_by_kind": "api_key", "decided_at": _AT},
            # Half a decision.
            {"decision": "approved", "decided_by": "alice", "decided_by_kind": "user", "decided_at": None},
            {"decision": None, "decided_by": "alice", "decided_by_kind": "user", "decided_at": _AT},
            # Unknown values.
            {"decision": "maybe", "decided_by": "alice", "decided_by_kind": "user", "decided_at": _AT},
            {"decision": "denied", "decided_by": "alice", "decided_by_kind": "owner", "decided_at": _AT},
        ]
        with _ops(pg_conn) as migration:
            migration.upgrade()
            for index, decision in enumerate(refused):
                with pytest.raises(IntegrityError):
                    with pg_conn.begin_nested():
                        _insert_attempt(pg_conn, f"bad-{index}", **decision)


def _workflow_run(conn, status: str = "running") -> str:
    workflow_id = conn.execute(
        text("INSERT INTO workflows (user_id, name) VALUES ('alice', 'wf') RETURNING id")
    ).scalar()
    return str(
        conn.execute(
            text(
                "INSERT INTO workflow_runs (workflow_id, user_id, status) "
                "VALUES (:w, 'alice', :s) RETURNING id"
            ),
            {"w": workflow_id, "s": status},
        ).scalar()
    )


class TestWaitingRuns:
    """A run may wait for a person, with the checkpoint a resume reads."""

    def test_round_trip_allows_waiting_then_ends_waiting_runs_as_failed(self, pg_conn):
        with _ops(pg_conn) as migration:
            migration.upgrade()
            migration.upgrade()
            assert "checkpoint" in _columns(pg_conn, "workflow_runs")
            run_id = _workflow_run(pg_conn, "waiting")
            pg_conn.execute(
                text("UPDATE workflow_runs SET checkpoint = CAST(:c AS jsonb) WHERE id = CAST(:id AS uuid)"),
                {"c": '{"node_id": "ask"}', "id": run_id},
            )
            with pytest.raises(IntegrityError):
                with pg_conn.begin_nested():
                    _workflow_run(pg_conn, "paused")

            migration.downgrade()
            migration.downgrade()
            assert "checkpoint" not in _columns(pg_conn, "workflow_runs")
            row = pg_conn.execute(
                text("SELECT status, ended_at FROM workflow_runs WHERE id = CAST(:id AS uuid)"), {"id": run_id}
            ).fetchone()
            assert row[0] == "failed" and row[1] is not None
            with pytest.raises(IntegrityError):
                with pg_conn.begin_nested():
                    _workflow_run(pg_conn, "waiting")

            migration.upgrade()
            assert "checkpoint" in _columns(pg_conn, "workflow_runs")


def _team(conn) -> str:
    return str(
        conn.execute(
            text("INSERT INTO teams (name, slug, owner_id) VALUES ('T', 't-0069', 'olga') RETURNING id")
        ).scalar()
    )


def _insert_request(conn, **overrides) -> str:
    values = {
        "team_id": None,
        "owner_id": "alice",
        "kind": "tool",
        "status": "open",
        "title": "Approve refund",
        "asked_user_ids": ["alice"],
        "deadline": "2026-12-02T10:00:00Z",
        "created_at": _AT,
        **overrides,
    }
    columns = ", ".join(values)
    params = ", ".join(
        f"CAST(:{k} AS uuid)" if k in ("team_id", "workflow_run_id", "conversation_id") else f":{k}" for k in values
    )
    return str(
        conn.execute(text(f"INSERT INTO person_requests ({columns}) VALUES ({params}) RETURNING id"), values).scalar()
    )


class TestPersonRequests:
    """The requests a run puts to people."""

    def test_round_trip_creates_then_drops_the_table(self, pg_conn):
        with _ops(pg_conn) as migration:
            migration.upgrade()
            migration.upgrade()
            team_id = _team(pg_conn)
            run_id = _workflow_run(pg_conn)
            _insert_request(pg_conn)
            _insert_request(
                pg_conn, team_id=team_id, owner_id=f"__team__{team_id}", kind="step",
                workflow_run_id=run_id, node_id="ask", asked_user_ids=["olga", "bob"],
            )
            _insert_request(
                pg_conn, status="answered", answer="approve", answered_by="alice", answered_at=_AT,
                comment="ok", field_values='{"amount": 5}', closed_at=_AT,
            )
            _insert_request(pg_conn, status="expired", closed_at=_AT)

            migration.downgrade()
            migration.downgrade()
            assert not _columns(pg_conn, "person_requests")
            migration.upgrade()
            assert "asked_user_ids" in _columns(pg_conn, "person_requests")

    def test_checks_refuse_rows_that_do_not_add_up(self, pg_conn):
        with _ops(pg_conn) as migration:
            migration.upgrade()
            team_id = _team(pg_conn)
            refused = [
                {"kind": "question"},
                {"status": "pending"},
                {"trigger": "cron"},
                # A team's request is owned by its principal; a Personal one by a person.
                {"team_id": team_id, "owner_id": "alice"},
                {"owner_id": f"__team__{team_id}"},
                # A step names its run and node.
                {"kind": "step"},
                {"asked_user_ids": []},
                {"deadline": "2026-11-29T09:00:00Z"},
                # Answered means a whole answer, and a closing time.
                {"status": "answered", "closed_at": _AT},
                {"status": "answered", "answer": "approve", "answered_by": "alice", "answered_at": _AT},
                # Not answered means no part of an answer either.
                {"answer": "approve"},
                {"answered_by": "alice"},
                {"status": "cancelled", "answered_at": _AT, "closed_at": _AT},
                {"comment": "too early"},
                {"status": "expired"},
                {"closed_at": _AT},
            ]
            for overrides in refused:
                with pytest.raises(IntegrityError):
                    with pg_conn.begin_nested():
                        _insert_request(pg_conn, **overrides)

    def test_deleting_the_chat_keeps_the_request_without_it(self, pg_conn):
        with _ops(pg_conn) as migration:
            migration.upgrade()
            conversation_id = str(
                pg_conn.execute(text("INSERT INTO conversations (user_id) VALUES ('alice') RETURNING id")).scalar()
            )
            request_id = _insert_request(pg_conn, conversation_id=conversation_id)
            pg_conn.execute(text("DELETE FROM conversations WHERE id = CAST(:c AS uuid)"), {"c": conversation_id})
            row = pg_conn.execute(
                text("SELECT status, conversation_id FROM person_requests WHERE id = CAST(:i AS uuid)"),
                {"i": request_id},
            ).fetchone()
            assert tuple(row) == ("open", None)

    def test_a_run_has_at_most_one_open_request(self, pg_conn):
        with _ops(pg_conn) as migration:
            migration.upgrade()
            run_id = _workflow_run(pg_conn, "waiting")
            step = {"kind": "step", "workflow_run_id": run_id, "node_id": "ask"}
            _insert_request(pg_conn, **step, status="expired", closed_at=_AT)
            _insert_request(pg_conn, **step)
            with pytest.raises(IntegrityError):
                with pg_conn.begin_nested():
                    _insert_request(pg_conn, **step)


def _insert_pause(conn, **overrides) -> str:
    values = {"current_call_id": "call-1", "trigger": "schedule", "state": '{"messages": []}', **overrides}
    columns = ", ".join(values)
    params = ", ".join(f"CAST(:{k} AS uuid)" if k == "request_id" else f":{k}" for k in values)
    return str(
        conn.execute(text(f"INSERT INTO agent_run_pauses ({columns}) VALUES ({params}) RETURNING id"), values).scalar()
    )


class TestAgentRunPauses:
    """An agent run with nobody in the chat, paused at a tool call until someone approves it."""

    def test_round_trip_creates_then_drops_the_table(self, pg_conn):
        with _ops(pg_conn) as migration:
            migration.upgrade()
            migration.upgrade()
            request_id = _insert_request(pg_conn)
            pause_id = _insert_pause(pg_conn, request_id=request_id)
            _insert_pause(pg_conn, trigger="webhook", status="resuming")
            # The state keeps its key order (a resumed turn replays it to the model).
            stored = pg_conn.execute(
                text("SELECT state::text FROM agent_run_pauses WHERE id = CAST(:i AS uuid)"), {"i": pause_id}
            ).scalar()
            assert stored == '{"messages": []}'

            migration.downgrade()
            migration.downgrade()
            assert not _columns(pg_conn, "agent_run_pauses")
            migration.upgrade()
            assert "current_call_id" in _columns(pg_conn, "agent_run_pauses")

    def test_checks_refuse_rows_that_do_not_add_up(self, pg_conn):
        with _ops(pg_conn) as migration:
            migration.upgrade()
            for overrides in ({"status": "done"}, {"trigger": "app"}, {"current_call_id": ""}):
                with pytest.raises(IntegrityError):
                    with pg_conn.begin_nested():
                        _insert_pause(pg_conn, **overrides)

    def test_one_pause_per_request_and_it_goes_with_its_request(self, pg_conn):
        with _ops(pg_conn) as migration:
            migration.upgrade()
            request_id = _insert_request(pg_conn)
            pause_id = _insert_pause(pg_conn, request_id=request_id)
            with pytest.raises(IntegrityError):
                with pg_conn.begin_nested():
                    _insert_pause(pg_conn, request_id=request_id)
            pg_conn.execute(text("DELETE FROM person_requests WHERE id = CAST(:i AS uuid)"), {"i": request_id})
            assert pg_conn.execute(
                text("SELECT count(*) FROM agent_run_pauses WHERE id = CAST(:i AS uuid)"), {"i": pause_id}
            ).scalar() == 0


@pytest.mark.parametrize("table", ["person_requests", "agent_run_pauses"])
def test_the_models_match_the_migrated_tables(pg_conn, table):
    """``models.py`` says what the migration made: each foreign key's delete rule and every index."""
    model = metadata.tables[table]
    db = inspect(pg_conn)
    migrated_fks = {
        (fk["constrained_columns"][0], fk["referred_table"], (fk.get("options") or {}).get("ondelete"))
        for fk in db.get_foreign_keys(table)
    }
    model_fks = {(fk.parent.name, fk.column.table.name, fk.ondelete) for fk in model.foreign_keys}
    assert model_fks == migrated_fks
    migrated_indexes = {index["name"] for index in db.get_indexes(table)}
    assert {index.name for index in model.indexes} == migrated_indexes


def _scheduled_run(conn, error_type: str | None = None) -> str:
    schedule = conn.execute(
        text(
            "INSERT INTO schedules (user_id, trigger_type, instruction, cron) "
            "VALUES ('alice', 'recurring', 'digest', '0 7 * * *') RETURNING id"
        )
    ).scalar()
    return str(
        conn.execute(
            text(
                "INSERT INTO schedule_runs (schedule_id, user_id, status, scheduled_for, error_type) "
                "VALUES (:s, 'alice', 'failed', now(), :e) RETURNING id"
            ),
            {"s": schedule, "e": error_type},
        ).scalar()
    )


class TestScheduledRunEndings:
    """A scheduled workflow run that ended at its Ask a Person step names why."""

    @pytest.mark.parametrize("reason", ["request_expired", "request_cancelled", "request_denied"])
    def test_round_trip_allows_the_reason_then_records_it_as_an_agent_error(self, pg_conn, reason):
        with _ops(pg_conn) as migration:
            migration.upgrade()
            migration.upgrade()
            run_id = _scheduled_run(pg_conn, reason)
            with pytest.raises(IntegrityError):
                with pg_conn.begin_nested():
                    _scheduled_run(pg_conn, "request_lost")

            migration.downgrade()
            migration.downgrade()
            assert pg_conn.execute(
                text("SELECT error_type FROM schedule_runs WHERE id = CAST(:id AS uuid)"), {"id": run_id}
            ).scalar() == "agent_error"
            with pytest.raises(IntegrityError):
                with pg_conn.begin_nested():
                    _scheduled_run(pg_conn, reason)
            assert _validated(pg_conn, "schedule_runs_error_type_chk")

            migration.upgrade()
            _scheduled_run(pg_conn, reason)

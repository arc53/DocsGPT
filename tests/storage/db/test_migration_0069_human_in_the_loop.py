"""0069 human in the loop survives an idempotent migration round trip, section by section."""

import contextlib
import importlib
from unittest.mock import patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

_MIGRATION = "docsgpt.alembic.versions.0069_human_in_the_loop"

_AT = "2026-11-29T10:00:00Z"

_DECISION_COLUMNS = {"decision", "decided_by", "decided_by_kind", "decided_at"}


@contextlib.contextmanager
def _ops(conn):
    migration = importlib.import_module(_MIGRATION)
    with patch.object(migration, "op", Operations(MigrationContext.configure(conn))):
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

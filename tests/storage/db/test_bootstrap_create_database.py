"""Creating the database at boot, when two processes do it at once.

``docsgpt dev`` starts the API and the worker together, and both create a database that does not exist yet.
Postgres tells the loser either that the database exists (``DuplicateDatabase``) or, when both passed that
check, that its row breaks the catalog's unique index on the name: a ``UniqueViolation`` naming
``pg_database_datname_index``. Either way the database is there.
"""

from __future__ import annotations

import logging
import threading
import uuid
from unittest.mock import MagicMock, patch

import psycopg
import pytest
from psycopg import sql
from psycopg.pq import DiagnosticField
from sqlalchemy.engine import make_url

from docsgpt.storage.db.bootstrap import _create_database, _created_concurrently

URL = make_url("postgresql+psycopg://user:pass@localhost:5432/docsgpt")


def _unique_violation(constraint: str) -> psycopg.errors.UniqueViolation:
    """The error Postgres raises for a duplicate key in ``constraint``."""
    return psycopg.errors.UniqueViolation(
        f'duplicate key value violates unique constraint "{constraint}"',
        info={DiagnosticField.CONSTRAINT_NAME: constraint.encode()},
    )


def _create_with(error: Exception, caplog) -> None:
    """Run ``_create_database`` with ``CREATE DATABASE`` raising ``error``."""
    engine = MagicMock()
    connection = engine.connect.return_value.__enter__.return_value
    cursor = connection.connection.dbapi_connection.cursor.return_value.__enter__.return_value
    cursor.execute.side_effect = error
    with patch("sqlalchemy.create_engine", return_value=engine), caplog.at_level(logging.INFO):
        _create_database(URL, "docsgpt", logging.getLogger("test.bootstrap"))
    engine.dispose.assert_called_once()


@pytest.mark.unit
class TestLosingTheCreateRace:
    def test_a_duplicate_database_is_fine(self, caplog):
        _create_with(psycopg.errors.DuplicateDatabase('database "docsgpt" already exists'), caplog)

        assert "already created by a concurrent" in caplog.text

    def test_a_duplicate_name_in_the_catalog_is_fine(self, caplog):
        """Both processes passed the existence check, and the other one's row got in first."""
        _create_with(_unique_violation("pg_database_datname_index"), caplog)

        assert "already created by a concurrent" in caplog.text

    def test_another_unique_violation_is_raised(self, caplog):
        with pytest.raises(psycopg.errors.UniqueViolation):
            _create_with(_unique_violation("pg_database_oid_index"), caplog)

        assert "already created" not in caplog.text

    def test_a_unique_violation_naming_no_constraint_is_raised(self, caplog):
        with pytest.raises(psycopg.errors.UniqueViolation):
            _create_with(psycopg.errors.UniqueViolation("duplicate key value"), caplog)

    def test_an_unrelated_error_is_not_a_lost_race(self):
        assert _created_concurrently(psycopg.errors.InsufficientPrivilege("permission denied")) is False


def test_every_process_racing_to_create_the_database_gets_it(postgresql_proc, caplog):
    """Against a real server: none of the processes creating the database at once fails, and it exists."""
    proc = postgresql_proc
    # A name of its own: a database left by an aborted run would turn every racer into a plain duplicate.
    name = f"docsgpt_create_race_{uuid.uuid4().hex[:12]}"
    url = make_url(f"postgresql+psycopg://{proc.user}:{proc.password or ''}@{proc.host}:{proc.port}/{name}")
    racers = 4
    start = threading.Barrier(racers)
    failures: list[Exception] = []

    def create() -> None:
        start.wait(30)
        try:
            _create_database(url, name, logging.getLogger("test.bootstrap"))
        except Exception as exc:  # noqa: BLE001 - reported by the assertion below
            failures.append(exc)

    def maintenance() -> psycopg.Connection:
        return psycopg.connect(
            host=proc.host, port=proc.port, user=proc.user, password=proc.password, dbname="postgres", autocommit=True
        )

    threads = [threading.Thread(target=create, daemon=True) for _ in range(racers)]
    try:
        with caplog.at_level(logging.INFO):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(60)
        hung = [thread for thread in threads if thread.is_alive()]
        with maintenance() as conn:
            exists = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone()
    finally:
        with maintenance() as conn:
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(name)))

    assert not hung
    assert failures == []
    assert exists

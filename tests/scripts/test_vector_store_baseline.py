"""``docsgpt vector-store-baseline``: what it shows, what it changes, and what it leaves alone."""

from __future__ import annotations

import json
from contextlib import contextmanager, nullcontext
from unittest.mock import MagicMock

import pytest
from sqlalchemy import Connection, text

from docsgpt import cli
from docsgpt.core.settings import settings
from docsgpt.scripts import vector_store_baseline as command
from docsgpt.storage.db.repositories.app_metadata import AppMetadataRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.source_store import BASELINE_KEY, count_unmarked

OWNER = "alice"


@pytest.fixture
def database(pg_conn: Connection, monkeypatch: pytest.MonkeyPatch) -> Connection:
    """Two unmarked sources among marked ones and wikis, saved as faiss while the install runs qdrant."""
    monkeypatch.setattr(command, "db_session", lambda: nullcontext(pg_conn))
    monkeypatch.setattr(command, "db_readonly", lambda: nullcontext(pg_conn))
    monkeypatch.setattr(settings, "VECTOR_STORE", "qdrant")
    repo = SourcesRepository(pg_conn)
    repo.create("Unmarked", user_id=OWNER, type="local", metadata={"manual_chunks": True})
    legacy = repo.create("Legacy text", user_id=OWNER, type="local")
    pg_conn.execute(
        text("UPDATE sources SET metadata = to_jsonb(CAST(:raw AS text)) WHERE id = CAST(:id AS uuid)"),
        {"id": str(legacy["id"]), "raw": json.dumps({"other": 42})},
    )
    repo.create("Marked", user_id=OWNER, type="local", metadata={"vector_store": "faiss"})
    repo.create("Wiki", user_id=OWNER, type="wiki")
    repo.create("Converted", user_id=OWNER, type="local", config={"kind": "wiki"})
    AppMetadataRepository(pg_conn).set(BASELINE_KEY, "faiss")
    return pg_conn


def _saved(conn: Connection) -> str | None:
    return AppMetadataRepository(conn).get(BASELINE_KEY)


def _rows(conn: Connection) -> list:
    return conn.execute(text("SELECT * FROM sources ORDER BY id")).fetchall()


def _terminal(monkeypatch: pytest.MonkeyPatch, answer: str) -> None:
    monkeypatch.setattr(command.sys, "stdin", MagicMock(isatty=lambda: True))
    monkeypatch.setattr("builtins.input", lambda question: answer)


def test_view_shows_both_stores_and_the_unmarked_count(database, capsys):
    assert cli.main(["vector-store-baseline"]) == 0
    out = capsys.readouterr().out
    assert "faiss" in out and "qdrant" in out and "Unmarked sources: 2 " in out
    assert _saved(database) == "faiss" and count_unmarked(database) == 2


def test_view_before_the_first_start(database, capsys):
    database.execute(text("DELETE FROM app_metadata"))
    assert command.main([]) == 0
    assert "none yet" in capsys.readouterr().out


def test_a_confirmed_correction_shows_the_count_rewrites_no_source_and_asks_for_a_restart(
    database, monkeypatch, capsys,
):
    before = _rows(database)
    _terminal(monkeypatch, "y")
    assert command.main(["--set", "Qdrant"]) == 0
    out = capsys.readouterr().out
    assert "affects 2 unmarked source(s): 2 count as mismatched and paused now, 0 after" in out
    assert "Restart the API and every worker" in out
    assert _saved(database) == "qdrant" and _rows(database) == before


def test_a_correction_can_pause_sources_too(database, capsys):
    AppMetadataRepository(database).set(BASELINE_KEY, "qdrant")
    assert command.main(["--set", "pgvector", "--yes"]) == 0
    assert "0 count as mismatched and paused now, 2 after" in capsys.readouterr().out
    assert _saved(database) == "pgvector"


def test_nothing_is_saved_without_a_confirmation(database, monkeypatch, capsys):
    _terminal(monkeypatch, "")
    assert command.main(["--set", "qdrant"]) == 1
    monkeypatch.setattr(command.sys, "stdin", MagicMock(isatty=lambda: False))
    assert command.main(["--set", "qdrant"]) == 1
    captured = capsys.readouterr()
    assert "--yes" in captured.err and "Restart" not in captured.out
    assert _saved(database) == "faiss"


def test_the_saved_store_again_changes_nothing(database, capsys):
    assert command.main(["--set", "faiss"]) == 0
    assert "Nothing changed" in capsys.readouterr().out


def test_an_unknown_store_is_a_usage_error(database, capsys):
    with pytest.raises(SystemExit) as stopped:
        command.main(["--set", "lancedb"])
    assert stopped.value.code == 2 and "pgvector" in capsys.readouterr().err
    assert _saved(database) == "faiss"


def test_a_database_error_exits_2(monkeypatch):
    @contextmanager
    def offline():
        raise OSError("database offline")
        yield  # pragma: no cover

    monkeypatch.setattr(command, "db_readonly", offline)
    assert command.main([]) == 2

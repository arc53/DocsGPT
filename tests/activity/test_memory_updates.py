"""Automatic memory updates in Activity: queued and running in Now, what they saved or why not in History."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from docsgpt.activity import history
from docsgpt.activity import now as activity_now
from docsgpt.memory import processor
from docsgpt.memory.capture import queue_turn
from docsgpt.storage.db.repositories.memory_updates import MemoryUpdatesRepository
from tests.memory.conftest import World, change, wired, world  # noqa: F401  (fixtures)


@pytest.fixture(autouse=True)
def _no_markers(monkeypatch):
    monkeypatch.setattr(activity_now, "list_runs", lambda user_id: [])


def _queue(world) -> str:  # noqa: F811
    return str(queue_turn(world.conn, world.scope, world.message())["id"])


def _running(conn, user="u1") -> list:
    return [r for r in activity_now.build_now(conn, user)["running"] if r["kind"] == "memory"]


def _history(conn, user="u1", **filters) -> list:
    return history.list_history(conn, user, kind="memory", **filters)["runs"]


def test_now_shows_it_queued_saving_and_waiting_to_retry(world, wired):  # noqa: F811
    _queue(world)
    row = _running(world.conn)[0]
    assert (row["status"], row["retrying"], row["title"], row["agent_name"]) == ("pending", False, "Trip", "Desk")
    repo = MemoryUpdatesRepository(world.conn)
    claimed = repo.claim_next("u1", world.tool_id)
    assert _running(world.conn)[0]["status"] == "processing"
    repo.release(str(claimed["id"]), str(claimed["lease_token"]), delay_seconds=60, error="model_failed")
    assert _running(world.conn)[0]["retrying"] is True
    assert _running(world.conn, "u2") == []


def test_history_shows_what_was_saved_and_when(world, wired):  # noqa: F811
    wired.llm.replies = [[change("create", "/profile.md", "Lives in Lisbon.")]]
    processor.process(_queue(world))
    assert _running(world.conn) == []
    row = _history(world.conn)[0]
    assert (row["status"], row["trigger"], row["conversation_id"]) == ("success", "turn", world.conversation_id)
    assert row["at"] is not None
    assert row["memory_changes"] == [{"path": "/profile.md", "action": "created", "text": "Lives in Lisbon."}]
    assert _history(world.conn, "u2") == []


def test_a_memory_deleted_since_is_not_quoted(world, wired):  # noqa: F811
    wired.llm.replies = [[change("create", "/profile.md", "Lives in Lisbon.")]]
    processor.process(_queue(world))
    world.conn.execute(text("DELETE FROM memories"))
    assert _history(world.conn)[0]["memory_changes"] == [{"path": "/profile.md", "action": "created", "text": None}]


def test_one_that_saved_nothing_is_not_listed(world, wired):  # noqa: F811
    processor.process(_queue(world))
    assert _history(world.conn) == []


def test_a_failure_is_listed_with_its_reason_and_counted(world, wired):  # noqa: F811
    wired.llm.replies = [processor._NoModel()]
    processor.process(_queue(world))
    row = _history(world.conn, status="failed")[0]
    assert (row["status"], row["error_type"], row["memory_changes"]) == ("failed", "no_model", [])
    assert activity_now.build_now(world.conn, "u1")["stats"]["failed_24h"] == 1


def test_a_teams_chat_lists_in_its_team_only(pg_conn, wired):  # noqa: F811
    from docsgpt.storage.db.repositories.teams import TeamsRepository

    world = World(pg_conn)  # noqa: F811
    team_id = str(TeamsRepository(pg_conn).create("T", "t", "u1")["id"])
    pg_conn.execute(text("UPDATE conversations SET team_id = CAST(:t AS uuid)"), {"t": team_id})
    wired.llm.replies = [[change("create", "/a.md", "x")]]
    processor.process(_queue(world))
    assert _history(pg_conn) == []
    assert len(_history(pg_conn, team_id=team_id)) == 1

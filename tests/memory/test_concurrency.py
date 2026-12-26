"""Updates of one memory run one at a time, across real connections, and lose nothing."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from docsgpt.agents.tools.memory import MemoryTool
from docsgpt.memory import extraction, processor
from docsgpt.memory.capture import capture_messages, queue_turn
from docsgpt.storage.db.repositories.memories import MemoriesRepository

from .conftest import InlineThread, World, change

pytestmark = pytest.mark.fresh_db


@pytest.fixture()
def live(pg_engine, monkeypatch):
    """A committed world on the per-test database; tasks are recorded, not queued."""
    monkeypatch.setattr("docsgpt.storage.db.engine._engine", pg_engine)
    monkeypatch.setattr("docsgpt.memory.events.publish_user_event", lambda *a, **k: None)
    monkeypatch.setattr("docsgpt.memory.capture.threading", SimpleNamespace(Thread=InlineThread))
    for module in ("capture", "processor"):
        monkeypatch.setattr(f"docsgpt.memory.{module}.dispatch", lambda *a, **k: None)
    monkeypatch.setattr(extraction, "get_token_limit", lambda *a, **k: 128_000)
    with pg_engine.begin() as conn:
        world = World(conn)
    return pg_engine, world


def _files(engine, world):
    with engine.begin() as conn:
        return {r["path"]: r["content"] for r in MemoriesRepository(conn).list_by_prefix("u1", world.tool_id, "/")}


def _turn(engine, world, prompt) -> str:
    with engine.begin() as conn:
        world.conn = conn
        return str(queue_turn(conn, world.scope, world.message(prompt=prompt))["id"])


def test_two_updates_of_one_memory_never_overlap_and_keep_their_order(live, monkeypatch):
    engine, world = live
    ids = [_turn(engine, world, f"fact {i}") for i in range(3)]
    running, most = [], []

    class _LLM:
        def gen(self, *, messages, **_):
            running.append(1)
            most.append(len(running))
            said = messages[1]["content"].rsplit("fact ", 1)[1][0]
            running.pop()
            return json.dumps({"changes": [change("append", "/log.md", f"fact {said}")]})

    monkeypatch.setattr(processor, "_build_llm", lambda row: (_LLM(), "m"))
    with ThreadPoolExecutor(3) as pool:
        for _ in range(4):
            list(pool.map(processor.process, ids))
    assert max(most) == 1 and len(most) == 3
    assert _files(engine, world) == {"/log.md": "fact 0\nfact 1\nfact 2"}


def test_an_edit_made_while_the_model_was_reading_survives(live, monkeypatch):
    engine, world = live
    tool = MemoryTool({"tool_id": world.tool_id}, "u1")
    tool.execute_action("memory_create", path="/p.md", file_text="Lives in Porto.\nHas a cat.")
    update_id = _turn(engine, world, "I moved")

    class _LLM:
        def gen(self, **_):
            tool.execute_action("memory_str_replace", path="/p.md", old_str="Has a cat.", new_str="Has two cats.")
            return json.dumps({"changes": [
                change("replace", "/p.md", "Lives in Lisbon.", "Lives in Porto."),
                change("replace", "/p.md", "Has no cat.", "Has a cat."),
            ]})

    monkeypatch.setattr(processor, "_build_llm", lambda row: (_LLM(), "m"))
    assert processor.process(update_id)["changed"] == 1
    assert _files(engine, world) == {"/p.md": "Lives in Lisbon.\nHas two cats."}


def test_the_originals_are_committed_before_capture_returns(live):
    """Another connection sees them at once, so a crash right after loses nothing."""
    engine, world = live
    row = capture_messages(world.scope, [{"prompt": "The budget is 40k", "response": "ok"}], conversation_id=None)
    with engine.connect() as other:
        stored = other.execute(
            text("SELECT source::text FROM memory_updates WHERE id = CAST(:id AS uuid) AND status = 'pending'"),
            {"id": str(row["id"])},
        ).scalar()
    assert "The budget is 40k" in stored


def test_the_same_range_captured_at_once_is_kept_once(live):
    engine, world = live
    gate = threading.Barrier(4)

    def _capture(_):
        gate.wait(10)
        return capture_messages(world.scope, [{"prompt": "same", "response": "ok"}], conversation_id=None)

    with ThreadPoolExecutor(4) as pool:
        kept = [row for row in pool.map(_capture, range(4)) if row]
    assert len(kept) == 1

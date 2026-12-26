"""Fixtures for the automatic memory update tests: no model is ever called, and no task is really queued."""

from __future__ import annotations

import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from docsgpt.agents.tools.memory import MemoryTool
from docsgpt.memory import capture, events, extraction, processor
from docsgpt.memory.settings import MemoryScope
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.conversations import ConversationsRepository
from docsgpt.storage.db.repositories.memories import MemoriesRepository
from docsgpt.storage.db.repositories.memory_updates import MemoryUpdatesRepository
from docsgpt.storage.db.repositories.user_tools import UserToolsRepository

ALL_ON = {"update_after_conversation": True, "save_before_compression": True, "search": True}


class FakeLLM:
    """Answers each call with the next reply: a list of changes, raw text, or an exception to raise."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.prompts: list[str] = []

    def gen(self, *, messages, **_options):
        self.prompts.append("\n".join(m["content"] for m in messages))
        reply = self.replies.pop(0) if self.replies else []
        if isinstance(reply, BaseException):
            raise reply
        return reply if isinstance(reply, str) else json.dumps({"changes": reply})


def change(action, path, text_, old_text=""):
    return {"action": action, "path": path, "old_text": old_text, "text": text_}


class World:
    """One user's agent with a Memory tool, on the test's connection."""

    def __init__(self, conn, user="u1", memory=None, with_tool=True):
        self.conn, self.user = conn, user
        tool = UserToolsRepository(conn).create(
            user, "memory", display_name="Memory", actions=MemoryTool({}, user).get_actions_metadata()
        )
        self.tool_id = str(tool["id"])
        agent = AgentsRepository(conn).create(
            user, "Desk", "published", tools=[self.tool_id] if with_tool else [],
            config={"memory": ALL_ON if memory is None else memory},
        )
        self.agent_id = str(agent["id"])
        self.conversation_id = str(ConversationsRepository(conn).create(user, "Trip", agent_id=self.agent_id)["id"])
        self.scope = MemoryScope(user_id=user, agent_id=self.agent_id, payer_id=user, run_kind="chat")

    def message(self, prompt="I moved to Lisbon.", response="Noted.", **fields) -> str:
        row = ConversationsRepository(self.conn).append_message(
            self.conversation_id, {"prompt": prompt, "response": response, **fields}
        )
        return str(row["id"])

    def set_memory(self, **switches):
        self.conn.execute(
            text("UPDATE agents SET config = CAST(:c AS jsonb) WHERE id = CAST(:id AS uuid)"),
            {"c": json.dumps({"memory": {**ALL_ON, **switches}}), "id": self.agent_id},
        )

    def save(self, path, content):
        MemoriesRepository(self.conn).upsert(self.user, self.tool_id, path, content)

    def files(self) -> dict:
        rows = MemoriesRepository(self.conn).list_by_prefix(self.user, self.tool_id, "/")
        return {row["path"]: row["content"] for row in rows}

    def updates(self) -> list[dict]:
        rows = self.conn.execute(text("SELECT id::text FROM memory_updates ORDER BY created_at, id")).scalars()
        return [MemoryUpdatesRepository(self.conn).get(i) for i in rows.all()]


class InlineThread:
    """Runs its target at once, so a test sees what an update's thread did."""

    def __init__(self, *, target, args=(), **_options):
        self._run = lambda: target(*args)

    def start(self):
        self._run()


@pytest.fixture()
def world(pg_conn):
    return World(pg_conn)


@pytest.fixture()
def wired(pg_conn, monkeypatch):
    """The package on the test's connection; what it published and queued is recorded instead of sent.

    A failed block rolls back to its own savepoint, as a transaction would.
    """

    @contextmanager
    def _session():
        with pg_conn.begin_nested():
            yield pg_conn

    seen = SimpleNamespace(events=[], queued=[], llm=FakeLLM())
    for module in (capture, processor):
        monkeypatch.setattr(module, "db_session", _session)
    monkeypatch.setattr(processor, "db_readonly", _session)

    def _publish(user_id, event, payload, scope=None):
        seen.events.append((user_id, event, payload))

    def _dispatch(update_id, *, countdown=0):
        seen.queued.append((update_id, countdown))

    monkeypatch.setattr(capture, "threading", SimpleNamespace(Thread=InlineThread))
    monkeypatch.setattr(events, "publish_user_event", _publish)
    monkeypatch.setattr(capture, "dispatch", _dispatch)
    monkeypatch.setattr(processor, "dispatch", _dispatch)
    monkeypatch.setattr(processor, "_build_llm", lambda row: (seen.llm, "test-model"))
    monkeypatch.setattr(extraction, "get_token_limit", lambda *a, **k: 128_000)
    return seen

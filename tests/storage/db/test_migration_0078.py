"""The memory-update queue, and the search action added to the Memory tools already saved."""

import importlib
from unittest.mock import patch

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

from docsgpt.agents.tools.memory import MemoryTool
from docsgpt.api.user.tools.routes import transform_actions
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.user_tools import UserToolsRepository

_MIGRATION = "docsgpt.alembic.versions.0078_memory_updates"


def _names(conn, tool) -> list:
    return [a["name"] for a in UserToolsRepository(conn).get_any(str(tool["id"]), "u")["actions"]]


def test_round_trip(pg_conn):
    migration = importlib.import_module(_MIGRATION)
    repo = UserToolsRepository(pg_conn)
    actions = [{"name": "memory_view", "active": False}, {"name": "memory_delete", "active": True}]
    old = repo.create("u", "memory", actions=actions)
    empty = repo.create("u", "memory", actions=[])
    other = repo.create("u", "notes", actions=[{"name": "view", "active": True}])
    agent = AgentsRepository(pg_conn).create("u", "a", "draft", config={"memory": {"search": False}, "guardrails": {}})
    exists = text("SELECT to_regclass('memory_updates') IS NOT NULL")
    with patch.object(migration, "op", Operations(MigrationContext.configure(pg_conn))):
        migration.downgrade()
        migration.downgrade()
        assert not pg_conn.execute(exists).scalar()
        assert AgentsRepository(pg_conn).get_by_id(str(agent["id"]))["config"] == {"guardrails": {}}
        migration.upgrade()
        migration.upgrade()
        assert pg_conn.execute(exists).scalar()
        assert _names(pg_conn, old) == ["memory_view", "memory_delete", "memory_search"]
        assert _names(pg_conn, empty) == [] and _names(pg_conn, other) == ["view"]
        migration.downgrade()
        assert _names(pg_conn, old) == ["memory_view", "memory_delete"]
        migration.upgrade()


def test_running_it_again_keeps_what_was_set(pg_conn):
    """``alembic stamp`` to an older revision and an upgrade, the way to add 0077's tables later."""
    migration = importlib.import_module(_MIGRATION)
    actions = [{"name": "memory_view", "active": True}, {"name": "memory_search", "active": False}]
    tool = UserToolsRepository(pg_conn).create("u", "memory", actions=actions)
    config = {"memory": {"update_after_conversation": True, "search": False}}
    agent = AgentsRepository(pg_conn).create("u", "a", "draft", config=config)
    pg_conn.execute(
        text(
            "INSERT INTO memory_updates (user_id, agent_id, tool_id, trigger, dedupe_key) "
            "VALUES ('u', CAST(:agent AS uuid), CAST(:tool AS uuid), 'turn', 'k')"
        ),
        {"agent": str(agent["id"]), "tool": str(tool["id"])},
    )
    with patch.object(migration, "op", Operations(MigrationContext.configure(pg_conn))):
        migration.upgrade()
    assert UserToolsRepository(pg_conn).get_any(str(tool["id"]), "u")["actions"] == actions
    assert AgentsRepository(pg_conn).get_by_id(str(agent["id"]))["config"] == config
    assert pg_conn.execute(text("SELECT dedupe_key FROM memory_updates")).scalars().all() == ["k"]


def test_the_action_is_the_one_a_new_tool_gets():
    migration = importlib.import_module(_MIGRATION)
    stored = transform_actions(MemoryTool({}, "u").get_actions_metadata())
    assert migration.SEARCH_ACTION == next(a for a in stored if a["name"] == "memory_search")

"""``memory_search``: relevance, limits, isolation, and an agent that has it turned off."""

from __future__ import annotations

from contextlib import contextmanager

import pytest

from docsgpt.agents.tool_executor import ToolExecutor
from docsgpt.agents.tools import memory as memory_module
from docsgpt.agents.tools.memory import MAX_SEARCH_RESULTS, SEARCH_SNIPPET_CHARS, MemoryTool

from .conftest import World


@pytest.fixture()
def on_conn(pg_conn, monkeypatch):
    @contextmanager
    def _yield():
        yield pg_conn

    for name in ("db_session", "db_readonly"):
        monkeypatch.setattr(memory_module, name, _yield)
        monkeypatch.setattr(f"docsgpt.agents.tool_executor.{name}", _yield)


def _search(world, query, **kwargs) -> str:
    return MemoryTool({"tool_id": world.tool_id}, world.user).execute_action("memory_search", query=query, **kwargs)


def _paths(result: str) -> list[str]:
    return [line for line in result.splitlines() if line.startswith("/")]


class TestSearch:
    def test_the_best_match_comes_first_with_its_path(self, world, on_conn):
        world.save("/prefs.md", "Prefers Python for scripts.\nLikes tea.")
        world.save("/work.md", "Works at Acme on Python packaging, deploys on Fridays.")
        world.save("/pets.md", "Has a dog.")
        result = _search(world, "which day do we deploy?")
        assert _paths(result)[0] == "/work.md"
        assert "deploys on Fridays" in result and "/pets.md" not in result

    @pytest.mark.parametrize(
        "query, path",
        [("deployment", "/work.md"), ("PREFERENCES", "/preferences.md"), ("東京", "/jp.md"), ("Лиссабон", "/ru.md")],
    )
    def test_word_forms_paths_and_other_scripts(self, world, on_conn, query, path):
        world.save("/work.md", "We deployed on Friday.")
        world.save("/preferences.md", "tea")
        world.save("/jp.md", "来年は東京に住みます")
        world.save("/ru.md", "Живёт в городе Лиссабон")
        assert _paths(_search(world, query)) == [path]

    @pytest.mark.parametrize("query", ["", "   ", None, 5])
    def test_an_empty_query_is_an_error(self, world, on_conn, query):
        assert _search(world, query) == "Error: query is required."

    @pytest.mark.parametrize("query", ["zebra", "!!! ???", "' OR 1=1 --", "zq & | ! ( :*", "\\"])
    def test_no_match_says_so_whatever_the_query_holds(self, world, on_conn, query):
        world.save("/pets.md", "Has a dog.")
        assert _search(world, query).startswith("No memories match")

    def test_the_number_of_files_is_limited(self, world, on_conn):
        for i in range(30):
            world.save(f"/n{i}.md", "a note about hotels")
        count = lambda **kw: len(_paths(_search(world, "hotels", **kw)))  # noqa: E731
        assert (count(), count(limit=2), count(limit=500), count(limit=-1), count(limit="x")) == (
            5, 2, MAX_SEARCH_RESULTS, 1, 5
        )

    def test_a_long_file_returns_only_the_part_that_matches(self, world, on_conn):
        world.save("/log.md", "x " * 40_000 + "the hotel is Aurora " + "y " * 5_000)
        result = _search(world, "hotel")
        assert "Aurora" in result and len(result) < SEARCH_SNIPPET_CHARS + 100

    def test_another_user_or_tool_is_never_searched(self, pg_conn, on_conn):
        mine, same_user, other_user = World(pg_conn), World(pg_conn), World(pg_conn, user="u2")
        same_user.save("/a.md", "hotel one")
        other_user.save("/b.md", "hotel two")
        assert _search(mine, "hotel").startswith("No memories match")
        stolen = MemoryTool({"tool_id": other_user.tool_id}, "u1").execute_action("memory_search", query="hotel")
        assert stolen.startswith("No memories match")


class TestTurnedOff:
    def _names(self, world) -> set[str]:
        tool = ToolExecutor(user=world.user, agent_id=world.agent_id).get_tools()[world.tool_id]
        return {a["name"] for a in tool["actions"]}

    def test_the_agent_is_not_offered_it(self, world, on_conn):
        assert "memory_search" in self._names(world)
        world.set_memory(search=False)
        names = self._names(world)
        assert "memory_search" not in names and "memory_view" in names

    def test_a_call_that_gets_in_anyway_is_refused(self, world, on_conn):
        world.save("/a.md", "hotel")
        world.set_memory(search=False)
        config = ToolExecutor(user=world.user, agent_id=world.agent_id).get_tools()[world.tool_id]["config"]
        tool = MemoryTool({**config, "tool_id": world.tool_id}, world.user)
        assert "turned off" in tool.execute_action("memory_search", query="hotel")
        assert "hotel" in tool.execute_action("memory_view", path="/a.md")
        assert "memory_search" not in {a["name"] for a in tool.get_actions_metadata()}

    def test_a_workflow_step_follows_its_agent(self, world, on_conn):
        world.set_memory(search=False)
        executor = ToolExecutor(user=world.user, agent_id=world.agent_id)
        executor.tool_owner = world.user
        tool = executor._get_tools_by_ids([world.tool_id])[world.tool_id]
        assert "memory_search" not in {a["name"] for a in tool["actions"]}

    def test_the_other_switches_do_not_affect_it(self, world, on_conn):
        world.set_memory(update_after_conversation=False, save_before_compression=False)
        assert "memory_search" in self._names(world)

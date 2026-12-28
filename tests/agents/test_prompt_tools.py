"""The ``{{ tools.<tool>.<action> }}`` values of a prompt: reading them changes nothing and asks nobody.

The chats here run the real processor, tool executor and tools on ``pg_conn``.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from celery.exceptions import SoftTimeLimitExceeded

import docsgpt.agents.tool_executor as tool_executor
import docsgpt.agents.tools.memory as memory
import docsgpt.agents.tools.notes as notes
import docsgpt.api.answer.services.stream_processor as stream_processor
from docsgpt.agents.default_tools import default_tool_id
from docsgpt.api.answer.services.prompt_renderer import PromptRenderer
from docsgpt.api.user.tools.routes import transform_actions
from docsgpt.core.run_budget import RunDeadlineExceeded
from docsgpt.core.settings import settings
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.memories import MemoriesRepository
from docsgpt.storage.db.repositories.notes import NotesRepository
from docsgpt.storage.db.repositories.prompts import PromptsRepository
from docsgpt.storage.db.repositories.user_tools import UserToolsRepository

OWNER = "prompt-tools-owner"
NOTE = "Ship on Friday."


@pytest.fixture
def db(pg_conn, monkeypatch):
    @contextmanager
    def _yield():
        yield pg_conn

    for module in (tool_executor, memory, notes, stream_processor):
        for name in ("db_readonly", "db_session"):
            monkeypatch.setattr(module, name, _yield, raising=False)
    monkeypatch.setattr(settings, "ENABLE_TOOL_PREFETCH", True)
    return pg_conn


@pytest.fixture
def ran(monkeypatch):
    """The Notes and Memory actions that ran, in order."""
    calls = []
    for tool in (notes.NotesTool, memory.MemoryTool):
        execute = tool.execute_action

        def _record(self, action_name, _execute=execute, **kwargs):
            calls.append(action_name)
            return _execute(self, action_name, **kwargs)

        monkeypatch.setattr(tool, "execute_action", _record)
    return calls


def _tool(conn, tool_class, **flags) -> str:
    """A tool as the Tools page saves it, its actions carrying ``flags``."""
    actions = [{**action, **flags} for action in transform_actions(tool_class({}).get_actions_metadata())]
    name = tool_class.__module__.rsplit(".", 1)[-1]
    return str(UserToolsRepository(conn).create(OWNER, name, actions=actions)["id"])


def _notes_tool(conn, **flags) -> str:
    tool_id = _tool(conn, notes.NotesTool, **flags)
    NotesRepository(conn).upsert(OWNER, tool_id, "note", NOTE)
    return tool_id


def _with_old_action_names(conn, tool_id: str) -> str:
    """The Notes tool as saved before its actions were named after it: ``view``, not ``note_view``."""
    repo = UserToolsRepository(conn)
    actions = [{**a, "name": a["name"].removeprefix("note_")} for a in repo.get_any(tool_id, OWNER)["actions"]]
    repo.update(tool_id, OWNER, {"actions": actions})
    return tool_id


def _note(conn, tool_id):
    return (NotesRepository(conn).get_for_user_tool(OWNER, tool_id) or {}).get("content")


def _agent(conn, prompt: str, *tool_ids: str) -> dict:
    prompt_id = str(PromptsRepository(conn).create(OWNER, "p", prompt)["id"])
    row = AgentsRepository(conn).create(
        OWNER, "A", "published", key=f"k-{uuid.uuid4().hex}", agent_type="classic", tools=list(tool_ids),
        prompt_id=prompt_id,
    )
    return AgentsRepository(conn).get_by_id(str(row["id"]))


def _chat(agent: dict, by_key: bool = False):
    """The owner's chat with ``agent``, or a call with its API key."""
    if by_key:
        processor = stream_processor.StreamProcessor({"question": "q", "api_key": agent["key"]}, None)
    else:
        processor = stream_processor.StreamProcessor({"question": "q", "agent_id": str(agent["id"])}, {"sub": OWNER})
    processor._configure_agent()
    return processor


def _rendered(processor) -> str:
    return PromptRenderer().render_prompt(
        processor._get_prompt_content(), tools_data=processor.pre_fetch_tools()
    )


class TestReadingANote:
    @pytest.mark.parametrize("by_key", [False, True], ids=["owner", "api_key"])
    @pytest.mark.parametrize("prompt", [
        "{{ tools.notes.note_view }}",
        "{{ tools.notes }}",
        "{% if tools.notes %}{{ tools.notes.note_view }}{% endif %}",
        "{{ tools.notes['note_view'] }}",
        "{{ tools['TOOL_ID'].note_view }}",
        "{{ tools['TOOL_ID']['note_view'] }}",
    ], ids=["named", "bare", "if", "bracket", "by_id", "by_id_bracket"])
    def test_every_form_prints_the_note_and_keeps_it(self, db, ran, prompt, by_key):
        tool_id = _notes_tool(db)
        agent = _agent(db, prompt.replace("TOOL_ID", tool_id), tool_id)

        assert NOTE in _rendered(_chat(agent, by_key))
        assert set(ran) == {"note_view"}
        assert _note(db, tool_id) == NOTE

    @pytest.mark.parametrize("by_key", [False, True], ids=["owner", "api_key"])
    def test_a_tool_saved_with_the_old_action_names(self, db, by_key):
        agent = _agent(db, "{{ tools.notes.note_view }}", _with_old_action_names(db, _notes_tool(db)))

        assert _rendered(_chat(agent, by_key)) == NOTE

    def test_the_last_of_two_notes_tools_has_the_name(self, db):
        first, last = _notes_tool(db), _notes_tool(db)
        NotesRepository(db).upsert(OWNER, first, "note", "An older note.")
        agent = _agent(db, f"{{{{ tools.notes.note_view }}}} / {{{{ tools['{first}'].note_view }}}}", first, last)

        assert _rendered(_chat(agent)) == f"{NOTE} / An older note."


class TestWhatNeverRuns:
    @pytest.mark.parametrize("by_key", [False, True], ids=["owner", "api_key"])
    @pytest.mark.parametrize("action", ["note_delete", "note_overwrite"])
    def test_a_write_action_the_prompt_names(self, db, ran, action, by_key):
        tool_id = _notes_tool(db)
        agent = _agent(db, f"[{{{{ tools.notes.{action} }}}}]", tool_id)

        assert _rendered(_chat(agent, by_key)) == "[]"
        assert ran == []
        assert _note(db, tool_id) == NOTE

    @pytest.mark.parametrize("by_key", [False, True], ids=["owner", "api_key"])
    @pytest.mark.parametrize("flags", [{"require_approval": True}, {"active": False}], ids=["ask_first", "off"])
    @pytest.mark.parametrize("old_names", [False, True], ids=["", "old_names"])
    def test_an_ask_first_or_switched_off_action(self, db, ran, old_names, flags, by_key):
        tool_id = _notes_tool(db, **flags)
        if old_names:
            _with_old_action_names(db, tool_id)
        agent = _agent(db, "[{{ tools.notes.note_view }}]", tool_id)

        assert _rendered(_chat(agent, by_key)) == "[]"
        assert ran == []

    def test_a_tool_on_a_connected_account(self, db, ran):
        from docsgpt.agents.prompt_tools import prompt_tool_values

        row = UserToolsRepository(db).get_any(_notes_tool(db), OWNER)
        template = "{{ tools.notes.note_view }}"

        connected = SimpleNamespace(get_tools=lambda: {"0": {**row, "connection_id": str(uuid.uuid4())}})
        assert prompt_tool_values(connected, template, OWNER) is None
        assert ran == []
        plain = SimpleNamespace(get_tools=lambda: {"0": row})
        assert prompt_tool_values(plain, template, OWNER)["notes"] == {"note_view": NOTE}

    def test_a_tool_the_prompt_does_not_name(self, db, ran):
        notes_id, memory_id = _notes_tool(db), _tool(db, memory.MemoryTool)
        _rendered(_chat(_agent(db, "{{ tools.memory.memory_view }}", notes_id, memory_id)))
        assert ran == ["memory_view"]

    def test_anything_when_the_prompt_cannot_be_read(self, db, ran, monkeypatch):
        tool_id = _notes_tool(db)
        processor = _chat(_agent(db, "{{ tools.notes.note_view }}", tool_id))

        def _unreadable(*_args):
            raise RuntimeError("connection lost")

        monkeypatch.setattr(stream_processor, "get_prompt", _unreadable)
        assert processor.pre_fetch_tools() is None
        assert ran == []
        assert _note(db, tool_id) == NOTE

    def test_anything_with_the_setting_off(self, db, ran, monkeypatch):
        monkeypatch.setattr(settings, "ENABLE_TOOL_PREFETCH", False)
        assert _chat(_agent(db, "{{ tools.notes.note_view }}", _notes_tool(db))).pre_fetch_tools() is None
        assert ran == []


class TestSavedArguments:
    """A tool added on the Tools page saves every parameter with an empty value."""

    def _memory(self, db) -> str:
        tool_id = _tool(db, memory.MemoryTool)
        MemoriesRepository(db).upsert(OWNER, tool_id, "/clients.txt", "Acme pays in euros.")
        return tool_id

    def test_an_empty_saved_value_is_ignored(self, db):
        prompt = _rendered(_chat(_agent(db, "{{ tools.memory.memory_view }}", self._memory(db))))
        assert "clients.txt" in prompt
        assert "Error" not in prompt

    def test_a_saved_value_is_used(self, db):
        tool_id = self._memory(db)
        repo = UserToolsRepository(db)
        actions = repo.get_any(tool_id, OWNER)["actions"]
        view = next(action for action in actions if action["name"] == "memory_view")
        view["parameters"]["properties"]["path"]["value"] = "/clients.txt"
        repo.update(tool_id, OWNER, {"actions": actions})

        prompt = _rendered(_chat(_agent(db, "{{ tools.memory.memory_view }}", tool_id)))
        assert "Acme pays in euros." in prompt


class TestABareTool:
    """``{{ tools.memory }}`` prints what can be read as is; it never searches without a query."""

    ERROR = "Error: query is required."

    @staticmethod
    def _memory(db) -> str:
        tool_id = _tool(db, memory.MemoryTool)
        MemoriesRepository(db).upsert(OWNER, tool_id, "/clients.txt", "Acme pays in euros.")
        return tool_id

    @staticmethod
    def _save_query(db, tool_id: str, query: str) -> None:
        repo = UserToolsRepository(db)
        actions = repo.get_any(tool_id, OWNER)["actions"]
        search = next(action for action in actions if action["name"] == "memory_search")
        search["parameters"]["properties"]["query"]["value"] = query
        repo.update(tool_id, OWNER, {"actions": actions})

    @pytest.mark.parametrize("by_key", [False, True], ids=["owner", "api_key"])
    @pytest.mark.parametrize("prompt", [
        "{{ tools.memory }}", "{{ tools['TOOL_ID'] }}", "{% if tools.memory %}{{ tools.memory }}{% endif %}",
    ], ids=["bare", "by_id", "if"])
    def test_memory_lists_its_files_and_searches_nothing(self, db, ran, prompt, by_key):
        tool_id = self._memory(db)
        rendered = _rendered(_chat(_agent(db, prompt.replace("TOOL_ID", tool_id), tool_id), by_key))

        assert "clients.txt" in rendered
        assert "Error" not in rendered and "memory_search" not in rendered
        assert ran == ["memory_view"]

    def test_the_default_memory_of_an_agentless_chat(self, db, ran, monkeypatch):
        MemoriesRepository(db).upsert(OWNER, default_tool_id("memory"), "/tone.txt", "Be brief.")
        processor = stream_processor.StreamProcessor({"question": "q"}, {"sub": OWNER})
        processor._configure_agent()
        monkeypatch.setattr(processor, "_get_prompt_content", lambda: "{{ tools.memory }}")

        rendered = _rendered(processor)
        assert "tone.txt" in rendered and "Error" not in rendered
        assert ran == ["memory_view"]

    def test_next_to_another_tool(self, db, ran):
        agent = _agent(db, "{{ tools.memory }}|{{ tools.notes }}", self._memory(db), _notes_tool(db))

        listing, note = _rendered(_chat(agent)).split("|")
        assert "clients.txt" in listing and "Error" not in listing
        assert NOTE in note
        assert sorted(ran) == ["memory_view", "note_view"]

    def test_a_search_with_a_saved_query_runs(self, db, ran):
        tool_id = self._memory(db)
        self._save_query(db, tool_id, "euros")

        assert "Acme pays in euros." in _rendered(_chat(_agent(db, "{{ tools.memory }}", tool_id)))
        assert sorted(ran) == ["memory_search", "memory_view"]

    def test_naming_the_search_runs_it(self, db, ran):
        """Asked for by name, it says what is missing; with a query saved on it, it prints what it finds."""
        tool_id = self._memory(db)
        agent = _agent(db, "{{ tools.memory.memory_search }}", tool_id)
        assert _rendered(_chat(agent)) == self.ERROR

        self._save_query(db, tool_id, "euros")
        assert "Acme pays in euros." in _rendered(_chat(agent))
        assert ran == ["memory_search", "memory_search"]

    def test_an_agent_with_search_off_never_searches(self, db, ran):
        tool_id = self._memory(db)
        self._save_query(db, tool_id, "euros")
        agent = _agent(db, "[{{ tools.memory.memory_search }}]{{ tools.memory }}", tool_id)
        AgentsRepository(db).update(str(agent["id"]), OWNER, {"config": {"memory": {"search": False}}})

        rendered = _rendered(_chat(AgentsRepository(db).get_by_id(str(agent["id"]))))
        assert rendered.startswith("[]") and "clients.txt" in rendered and "Acme" not in rendered
        assert ran == ["memory_view"]

    def test_the_model_still_calls_the_search_itself(self, db):
        """What a prompt prints and what the model calls are apart: the call needs a query, and works with one."""
        tool_id = self._memory(db)
        processor = _chat(_agent(db, "{{ tools.memory }}", tool_id))
        assert self.ERROR not in _rendered(processor)

        tool = memory.MemoryTool({"tool_id": tool_id}, OWNER)
        search = next(a for a in tool.get_actions_metadata() if a["name"] == "memory_search")
        assert search["parameters"]["required"] == ["query"]
        assert "Acme pays in euros." in tool.execute_action("memory_search", query="euros")
        for missing in ({}, {"query": ""}, {"query": "   "}, {"query": None}):
            assert tool.execute_action("memory_search", **missing) == self.ERROR

    def test_only_an_action_marked_so_waits_for_its_input(self, db, monkeypatch):
        """Any other read still runs without a value for its required parameter, as it did before the mark."""
        from docsgpt.agents.prompt_tools import prompt_tool_values
        from docsgpt.agents.tools.read_webpage import ReadWebpageTool

        monkeypatch.setattr(ReadWebpageTool, "execute_action", lambda self, action_name, **kwargs: f"ran {kwargs}")
        row = {"id": "t1", "name": "read_webpage", "actions": [{"name": "read_webpage", "active": True}]}
        run = SimpleNamespace(get_tools=lambda: {"0": row})
        values = prompt_tool_values(run, "{{ tools.read_webpage }}", OWNER)
        assert values["read_webpage"] == {"read_webpage": "ran {}"}


class TestFailures:
    BOTH = "{{ tools.memory.memory_view }}|{{ tools.notes.note_view }}"

    @pytest.mark.parametrize("broken", ["__init__", "execute_action"])
    def test_a_tool_that_fails_leaves_the_other_tools_values(self, db, monkeypatch, broken):
        def _fail(self, *_args, **_kwargs):
            raise RuntimeError("no such server")

        agent = _agent(db, self.BOTH, _tool(db, memory.MemoryTool), _notes_tool(db))
        processor = _chat(agent)
        # Loaded with its row's config; the class still answers for its own metadata.
        if broken == "__init__":
            init = memory.MemoryTool.__init__
            monkeypatch.setattr(
                memory.MemoryTool, "__init__",
                lambda self, config=None, user_id=None: _fail(self) if user_id else init(self, config),
            )
        else:
            monkeypatch.setattr(memory.MemoryTool, "execute_action", _fail)
        assert _rendered(processor) == f"|{NOTE}"

    @pytest.mark.parametrize("error", [RunDeadlineExceeded("out of time"), SoftTimeLimitExceeded()])
    def test_a_time_limit_ends_the_run(self, db, monkeypatch, error):
        def _out_of_time(self, *_args, **_kwargs):
            raise error

        processor = _chat(_agent(db, self.BOTH, _tool(db, memory.MemoryTool), _notes_tool(db)))
        monkeypatch.setattr(memory.MemoryTool, "execute_action", _out_of_time)
        with pytest.raises(type(error)):
            processor.pre_fetch_tools()


def test_an_agentless_chat_prints_the_default_memory(db):
    MemoriesRepository(db).upsert(OWNER, default_tool_id("memory"), "/tone.txt", "Be brief.")
    processor = stream_processor.StreamProcessor({"question": "q"}, {"sub": OWNER})
    processor._configure_agent()
    assert "tone.txt" in _rendered(processor)

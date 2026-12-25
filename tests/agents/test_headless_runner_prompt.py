"""``run_agent_headless`` renders only a prompt the agent's owner may use.

Scheduled and webhook runs execute as the owner; a prompt the owner lost
access to (a revoked team grant, a deleted prompt) falls back to the default.
A prompt that fails to render fails the run, as it fails a chat turn.
"""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

PROMPT_ID = "11111111-1111-1111-1111-111111111111"


def _run_with_prompt(monkeypatch, content: str, endpoint: str, agents: list | None = None, **run_kwargs) -> list:
    """Run an agent whose prompt is ``content``; returns the agents built (none when the run failed first).

    ``agents`` collects the agent the run built; ``run_kwargs`` go to ``run_agent_headless``.
    """
    from docsgpt.agents import headless_runner as hr

    agent = MagicMock(name="agent")
    agent.gen.return_value = iter([{"answer": "ok"}])
    agent.llm.token_usage = {"prompt_tokens": 1, "generated_tokens": 1}
    retriever = MagicMock(name="retriever")
    retriever.search.return_value = []
    tool_executor = MagicMock(name="tool_executor")
    tool_executor.headless_denials = []
    tool_executor.get_enabled_tool_names.return_value = set()
    built: list = []

    def _create_agent(cls, *args, **kwargs):
        built.append(kwargs)
        if agents is not None:
            agents.append(agent)
        return agent

    monkeypatch.setattr(hr, "get_prompt", lambda _pid: content)
    monkeypatch.setattr(
        hr.RetrieverCreator, "create_retriever",
        classmethod(lambda cls, *a, **kw: retriever),
    )
    monkeypatch.setattr(hr, "ToolExecutor", lambda *a, **kw: tool_executor)
    monkeypatch.setattr(hr.AgentCreator, "create_agent", classmethod(_create_agent))
    with patch("docsgpt.core.model_utils.validate_model_id", return_value=True), \
         patch("docsgpt.core.model_utils.get_default_model_id", return_value="m"), \
         patch("docsgpt.core.model_utils.get_provider_from_model_id", return_value="openai"), \
         patch("docsgpt.core.model_utils.get_api_key_for_provider", return_value="k"), \
         patch("docsgpt.utils.calculate_doc_token_budget", return_value=1000):
        hr.run_agent_headless(
            {"user_id": "owner-1", "id": "agent-1", "default_model_id": "m"},
            "do the thing",
            endpoint=endpoint,
            **run_kwargs,
        )
    return built


@pytest.mark.unit
class TestHeadlessRunnerPromptRenderFailure:
    # A background-job continuation sends the freshly rendered prompt too, so it fails like a scheduled run.
    @pytest.mark.parametrize("endpoint", ["schedule", "webhook", "continuation"])
    def test_a_prompt_that_fails_to_render_fails_the_run(self, monkeypatch, endpoint):
        from docsgpt.templates.template_engine import TemplateRenderError

        built: list = []
        with pytest.raises(TemplateRenderError, match="no_such_filter"):
            built = _run_with_prompt(monkeypatch, "Docs: {{ source.summaries | no_such_filter }}", endpoint)
        # No agent runs on the template's source.
        assert built == []

    def test_a_prompt_that_renders_reaches_the_agent(self, monkeypatch):
        built = _run_with_prompt(monkeypatch, "Hello {{ 'world' }}", "schedule")
        assert built[0]["prompt"] == "Hello world"

    def test_an_approved_call_carries_on_after_the_prompt_stopped_rendering(self, monkeypatch):
        # The rest of a paused turn goes on from its saved messages, which hold the system prompt it started
        # with, so a prompt that has since become a broken template does not stop it.
        saved = [{"role": "system", "content": "The prompt the turn started with"}, {"role": "user", "content": "q"}]
        pending = [{"call_id": "c1", "name": "act", "arguments": {}}]
        tool_resume = {
            "state": {"messages": saved, "pending_tool_calls": pending, "trigger": "schedule"},
            "pause_id": "pause-1",
            "actions": [{"call_id": "c1", "decision": "approved"}],
            "deciders": {},
            "denials": {},
        }
        agents: list = []
        built = _run_with_prompt(
            monkeypatch,
            "Docs: {{ source.summaries | no_such_filter }}",
            "schedule",
            agents=agents,
            tool_resume=tool_resume,
        )
        assert len(built) == 1
        agent = agents[0]
        agent.gen.assert_not_called()
        agent.gen_continuation.assert_called_once()
        assert agent.gen_continuation.call_args.args[0][:2] == saved


@pytest.mark.unit
class TestHeadlessRunnerLocalTimezone:
    """A scheduled run reads ``system.local_*`` in its schedule's zone; a run with none, in UTC."""

    def test_the_runs_zone_fills_the_local_variables(self, monkeypatch):
        agents: list = []
        built = _run_with_prompt(
            monkeypatch, "Zone: {{ system.timezone }}", "schedule", agents, local_timezone="America/New_York"
        )
        assert built[0]["prompt"] == "Zone: America/New_York"
        # A workflow agent's steps render with the same zone.
        assert agents[0].local_timezone == "America/New_York"

    @pytest.mark.parametrize("zone", [None, "Nowhere/Special"])
    def test_a_run_with_no_zone_or_an_unknown_one_reads_utc(self, monkeypatch, zone):
        agents: list = []
        built = _run_with_prompt(monkeypatch, "Zone: {{ system.timezone }}", "webhook", agents, local_timezone=zone)
        assert built[0]["prompt"] == "Zone: UTC"
        assert agents[0].local_timezone is None


def _rendered_prompt_id(monkeypatch, *, usable: bool) -> str:
    from docsgpt.agents import headless_runner as hr
    from docsgpt.api.user.resource_access import build

    agent = MagicMock(name="agent")
    agent.gen.return_value = iter([{"answer": "ok"}])
    agent.llm.token_usage = {"prompt_tokens": 1, "generated_tokens": 1}
    retriever = MagicMock(name="retriever")
    retriever.search.return_value = []
    tool_executor = MagicMock(name="tool_executor")
    tool_executor.headless_denials = []
    rendered: list = []

    def _get_prompt(pid):
        rendered.append(pid)
        return "system prompt"

    seen: list = []

    def _resolve(_conn, resource_type, resource_id, user_id):
        seen.append((resource_type, resource_id, user_id))
        return build(resource_type, resource_id, "viewer", "x", {}) if usable else None

    @contextmanager
    def _conn():
        yield MagicMock()

    monkeypatch.setattr(hr, "get_prompt", _get_prompt)
    monkeypatch.setattr(
        hr.RetrieverCreator, "create_retriever",
        classmethod(lambda cls, *a, **kw: retriever),
    )
    monkeypatch.setattr(hr, "ToolExecutor", lambda *a, **kw: tool_executor)
    monkeypatch.setattr(
        hr.AgentCreator, "create_agent", classmethod(lambda cls, *a, **kw: agent),
    )
    config = {
        "user_id": "owner-1", "id": "agent-1", "default_model_id": "m",
        "prompt_id": PROMPT_ID,
    }
    with patch("docsgpt.core.model_utils.validate_model_id", return_value=True), \
         patch("docsgpt.core.model_utils.get_default_model_id", return_value="m"), \
         patch("docsgpt.core.model_utils.get_provider_from_model_id", return_value="openai"), \
         patch("docsgpt.core.model_utils.get_api_key_for_provider", return_value="k"), \
         patch("docsgpt.utils.calculate_doc_token_budget", return_value=1000), \
         patch("docsgpt.api.user.resource_access.resolve", _resolve), \
         patch("docsgpt.api.answer.services.stream_processor.db_readonly", _conn):
        hr.run_agent_headless(config, "do the thing")
    # Checked as the agent's owner, not whoever scheduled the run.
    assert seen == [("prompt", PROMPT_ID, "owner-1")]
    return rendered[0]


@pytest.mark.unit
class TestHeadlessRunnerPromptAccess:
    def test_usable_prompt_is_rendered(self, monkeypatch):
        assert _rendered_prompt_id(monkeypatch, usable=True) == PROMPT_ID

    def test_unusable_prompt_falls_back_to_default(self, monkeypatch):
        assert _rendered_prompt_id(monkeypatch, usable=False) == "default"


@pytest.mark.unit
class TestHeadlessRunnerPromptTools:
    """A run prints the memory its prompt names, as a chat does, when it is the owner's own run."""

    OWNER, TEAMMATE = "memory-owner", "memory-teammate"

    @pytest.fixture
    def conn(self, pg_conn, monkeypatch):
        from docsgpt.agents import headless_runner, tool_executor
        from docsgpt.agents.tools import memory
        from docsgpt.api.answer.services import stream_processor
        from docsgpt.core.settings import settings

        @contextmanager
        def _yield():
            yield pg_conn

        for module in (headless_runner, tool_executor, memory, stream_processor):
            for name in ("db_readonly", "db_session"):
                monkeypatch.setattr(module, name, _yield, raising=False)
        monkeypatch.setattr(settings, "ENABLE_TOOL_PREFETCH", True)
        return pg_conn

    def _agent(self, conn) -> dict:
        """The owner's agent on the default prompt, with a Memory tool where the owner and a teammate keep a file."""
        from docsgpt.agents.tools.memory import MemoryTool
        from docsgpt.storage.db.repositories.agents import AgentsRepository
        from docsgpt.storage.db.repositories.user_tools import UserToolsRepository

        actions = MemoryTool({}).get_actions_metadata()
        tool_id = str(UserToolsRepository(conn).create(self.OWNER, "memory", actions=actions)["id"])
        self._remember(conn, self.OWNER, tool_id, "/owner.txt")
        self._remember(conn, self.TEAMMATE, tool_id, "/teammate.txt")
        row = AgentsRepository(conn).create(
            self.OWNER, "A", "published", key="memory-agent-key", agent_type="classic", tools=[tool_id],
            default_model_id="m",
        )
        return AgentsRepository(conn).get_by_id(str(row["id"]))

    @staticmethod
    def _remember(conn, user: str, tool_id: str, path: str) -> None:
        from docsgpt.storage.db.repositories.memories import MemoriesRepository

        MemoriesRepository(conn).upsert(user, tool_id, path, "Reply in French.")

    @staticmethod
    def _prompt(monkeypatch, config: dict, **run_kwargs) -> str:
        """The system prompt the run hands its agent."""
        from docsgpt.agents import headless_runner as hr

        agent = MagicMock(name="agent")
        agent.gen.return_value = iter([{"answer": "ok"}])
        agent.llm.token_usage = {}
        built: list = []
        retriever = MagicMock(search=MagicMock(return_value=[]))
        monkeypatch.setattr(hr.RetrieverCreator, "create_retriever", classmethod(lambda cls, *a, **kw: retriever))
        monkeypatch.setattr(
            hr.AgentCreator, "create_agent", classmethod(lambda cls, *a, **kw: built.append(kw) or agent),
        )
        monkeypatch.setattr(hr.QuotaService, "check", lambda *a, **kw: None)
        with patch("docsgpt.core.model_utils.validate_model_id", return_value=True), \
             patch("docsgpt.core.model_utils.get_provider_from_model_id", return_value="openai"), \
             patch("docsgpt.core.model_utils.get_api_key_for_provider", return_value="k"), \
             patch("docsgpt.utils.calculate_doc_token_budget", return_value=1000):
            hr.run_agent_headless(config, "do the thing", **run_kwargs)
        return built[0]["prompt"]

    # The scheduler and a continuation name the person their run is for; a webhook has none.
    @pytest.mark.parametrize("endpoint, person", [("schedule", OWNER), ("webhook", None), ("continuation", OWNER)])
    def test_the_owners_run_prints_the_owners_memory(self, conn, monkeypatch, endpoint, person):
        prompt = self._prompt(monkeypatch, self._agent(conn), endpoint=endpoint, trace_user_id=person)
        assert "owner.txt" in prompt
        assert "teammate.txt" not in prompt

    @pytest.mark.parametrize("endpoint", ["schedule", "continuation"])
    def test_a_teammates_run_prints_nobodys_memory(self, conn, monkeypatch, endpoint):
        # Its tools act as the agent's owner, so the owner's files are what it would read.
        prompt = self._prompt(monkeypatch, self._agent(conn), endpoint=endpoint, trace_user_id=self.TEAMMATE)
        assert "owner.txt" not in prompt
        assert "teammate.txt" not in prompt

    @pytest.mark.parametrize("endpoint", ["schedule", "continuation"])
    def test_a_run_of_an_ordinary_chat_prints_its_users_memory(self, conn, monkeypatch, endpoint):
        from docsgpt.agents.default_tools import default_tool_id

        self._remember(conn, self.OWNER, default_tool_id("memory"), "/tone.txt")
        config = {"user_id": self.OWNER, "default_model_id": "m"}
        assert "tone.txt" in self._prompt(monkeypatch, config, endpoint=endpoint, trace_user_id=self.OWNER)

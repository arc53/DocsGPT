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

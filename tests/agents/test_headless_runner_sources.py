"""Webhook and scheduled runs use an agent's sources the way a chat turn does.

The headless runner built every agent without a ``retriever_config``, so an
agentic or research agent had no ``internal_search`` tool, and it pre-fetched
every source with the raw run input (a webhook's whole JSON body) as the
query, which a chat turn of those agents never does.
"""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

QUERY = '{"event": "push", "ref": "main"}'


def _source(source_id: str, exposure: str = "prefetch") -> dict:
    return {"id": source_id, "config": {"retrieval": {"exposure": exposure}}}


def _run(
    monkeypatch,
    agent_type: str,
    sources: list,
    prompt_id: str = "default",
    prompt_text: str = "system prompt",
    retriever: MagicMock = None,
    **run_kwargs,
) -> dict:
    """Run a headless agent over ``sources``; return what the run was built with."""
    from docsgpt.agents import headless_runner as hr

    agent = MagicMock(name="agent")
    agent.gen.return_value = iter([{"answer": "ok"}])
    agent.llm.token_usage = {"prompt_tokens": 1, "generated_tokens": 1}
    if retriever is None:
        retriever = MagicMock(name="retriever")
        retriever.search.return_value = [{"text": "chunk", "source": "s"}]
    tool_executor = MagicMock(name="tool_executor")
    tool_executor.headless_denials = []
    seen: dict = {"dispatchers": [], "prompts": []}

    def _dispatcher(_legacy, sources=None, **kwargs):
        seen["dispatchers"].append(
            {"sources": sources, "source": kwargs.get("source"), "conversation_id": kwargs.get("conversation_id")}
        )
        return retriever

    def _create_agent(cls, agent_type, **kwargs):
        seen["agent_type"] = agent_type
        seen["agent_kwargs"] = kwargs
        return agent

    def _get_prompt(pid):
        seen["prompts"].append(pid)
        return prompt_text

    @contextmanager
    def _conn():
        yield MagicMock()

    monkeypatch.setattr(hr, "get_prompt", _get_prompt)
    monkeypatch.setattr(hr, "db_readonly", _conn)
    monkeypatch.setattr(hr, "authorized_agent_sources", lambda _c, _row: (sources[0], sources))
    monkeypatch.setattr(hr, "build_dispatcher", _dispatcher)
    monkeypatch.setattr(hr, "ToolExecutor", lambda *a, **kw: tool_executor)
    monkeypatch.setattr(hr.AgentCreator, "create_agent", classmethod(_create_agent))
    config = {
        "user_id": "owner-1", "id": "agent-1", "default_model_id": "m",
        "agent_type": agent_type, "prompt_id": prompt_id, "source_id": sources[0]["id"],
    }
    with patch("docsgpt.core.model_utils.validate_model_id", return_value=True), \
         patch("docsgpt.core.model_utils.get_provider_from_model_id", return_value="openai"), \
         patch("docsgpt.core.model_utils.get_api_key_for_provider", return_value="k"), \
         patch("docsgpt.utils.calculate_doc_token_budget", return_value=1000), \
         patch("docsgpt.agents.headless_runner.QuotaService.check", return_value=None):
        hr.run_agent_headless(config, QUERY, **{"endpoint": "webhook", **run_kwargs})
    seen["searches"] = [c.args[0] for c in retriever.search.call_args_list]
    return seen


def _ids(entries) -> list:
    return [entry["id"] for entry in entries]


@pytest.mark.unit
class TestHeadlessAgenticSources:
    @pytest.mark.parametrize("agent_type", ["agentic", "research"])
    def test_gets_internal_search_over_every_source_and_no_prefetch(self, monkeypatch, agent_type):
        from docsgpt.agents.tools.internal_search import INTERNAL_TOOL_ID, add_internal_search_tool

        seen = _run(monkeypatch, agent_type, [_source("s1"), _source("s2"), _source("s3")])

        assert seen["searches"] == []
        assert seen["agent_kwargs"]["retrieved_docs"] == []
        config = seen["agent_kwargs"]["retriever_config"]
        assert _ids(config["sources"]) == ["s1", "s2", "s3"]
        assert config["source"] == {"active_docs": ["s1", "s2", "s3"]}
        assert config["agent_id"] == "agent-1"
        assert config["source_owner_id"] == "owner-1"
        tools: dict = {}
        add_internal_search_tool(tools, config)
        assert INTERNAL_TOOL_ID in tools

    def test_uses_the_agentic_prompt_preset(self, monkeypatch):
        seen = _run(monkeypatch, "agentic", [_source("s1")])
        assert seen["prompts"] == ["agentic_default"]

    def test_mixed_exposure_prefetches_only_prefetch_sources(self, monkeypatch):
        seen = _run(monkeypatch, "agentic", [_source("s1"), _source("s2", "agentic_tool")])

        assert seen["searches"] == [QUERY]
        prefetch = seen["dispatchers"][-1]
        assert _ids(prefetch["sources"]) == ["s1"]
        assert prefetch["source"] == {"active_docs": ["s1"]}
        config = seen["agent_kwargs"]["retriever_config"]
        assert _ids(config["sources"]) == ["s2"]
        assert config["source"] == {"active_docs": ["s2"]}

    def test_prefetch_and_tool_source_alone_is_prefetched_and_searchable(self, monkeypatch):
        seen = _run(monkeypatch, "agentic", [_source("s1", "prefetch_and_tool")])

        assert seen["searches"] == [QUERY]
        assert _ids(seen["dispatchers"][-1]["sources"]) == ["s1"]
        config = seen["agent_kwargs"]["retriever_config"]
        assert _ids(config["sources"]) == ["s1"]
        assert config["source"] == {"active_docs": ["s1"]}


@pytest.mark.unit
class TestHeadlessClassicSources:
    def test_prefetches_every_source_and_adds_no_search_tool(self, monkeypatch):
        seen = _run(monkeypatch, "classic", [_source("s1"), _source("s2")])

        assert seen["searches"] == [QUERY]
        assert _ids(seen["dispatchers"][-1]["sources"]) == ["s1", "s2"]
        assert "retriever_config" not in seen["agent_kwargs"]
        assert seen["prompts"] == ["default"]

    def test_agentic_tool_sources_get_the_search_tool(self, monkeypatch):
        seen = _run(monkeypatch, "classic", [_source("s1"), _source("s2", "agentic_tool")])

        assert seen["searches"] == [QUERY]
        assert _ids(seen["dispatchers"][-1]["sources"]) == ["s1"]
        assert _ids(seen["agent_kwargs"]["retriever_config"]["sources"]) == ["s2"]

    def test_prefetch_and_tool_sources_are_prefetched_and_searchable(self, monkeypatch):
        seen = _run(
            monkeypatch,
            "classic",
            [_source("s1"), _source("s2", "agentic_tool"), _source("s3", "prefetch_and_tool")],
        )

        assert seen["searches"] == [QUERY]
        assert _ids(seen["dispatchers"][-1]["sources"]) == ["s1", "s3"]
        assert _ids(seen["agent_kwargs"]["retriever_config"]["sources"]) == ["s2", "s3"]

    def test_the_conversation_keys_the_rerank_arm(self, monkeypatch):
        # Every turn of a conversation lands in the same rerank rollout arm, run headless or not.
        seen = _run(monkeypatch, "classic", [_source("s1")], conversation_id="conv-1")
        assert seen["dispatchers"][-1]["conversation_id"] == "conv-1"


@pytest.mark.unit
class TestHeadlessCitations:
    """A scheduled or webhook run cites the way a chat turn of its prompt does."""

    def test_the_built_in_prompt_with_sources_cites(self, monkeypatch):
        from docsgpt.prompts.composer import compose_preset

        seen = _run(
            monkeypatch, "classic", [_source("s1")], prompt_text=compose_preset("default")
        )
        kwargs = seen["agent_kwargs"]
        assert "## Citations" in kwargs["prompt"]
        assert kwargs["prompt_cites_sources"] is True

    def test_a_plain_text_prompt_with_sources_cites(self, monkeypatch):
        monkeypatch.setattr(
            "docsgpt.agents.headless_runner.authorized_prompt_id", lambda pid, *_a: pid
        )
        seen = _run(
            monkeypatch,
            "classic",
            [_source("s1")],
            prompt_id="custom-1",
            prompt_text="You are Vicky, a terse support assistant.",
        )
        kwargs = seen["agent_kwargs"]
        assert "You are Vicky" in kwargs["prompt"]
        assert "## Citations" in kwargs["prompt"]
        assert kwargs["prompt_cites_sources"] is True

    def test_a_template_prompt_gets_nothing_added(self, monkeypatch):
        seen = _run(
            monkeypatch, "classic", [_source("s1")], prompt_text="Today is {{ system.date }}."
        )
        kwargs = seen["agent_kwargs"]
        assert "## Citations" not in kwargs["prompt"]
        assert kwargs["prompt_cites_sources"] is False

    def test_a_template_prompt_opts_in(self, monkeypatch):
        seen = _run(
            monkeypatch,
            "agentic",
            [_source("s1", "agentic_tool")],
            prompt_text="Acme.\n\n{{ source.citation_rules }}",
        )
        kwargs = seen["agent_kwargs"]
        assert "## Citations" in kwargs["prompt"]
        assert kwargs["prompt_cites_sources"] is True


@pytest.mark.unit
class TestHeadlessSearchOutcome:
    """The run's agent learns which pre-fetched sources could not be searched."""

    def test_the_retrievers_outcome_reaches_the_agent(self, monkeypatch):
        from docsgpt.retriever.base import SearchOutcome

        retriever = MagicMock(name="retriever")
        retriever.search.return_value = []
        retriever.last_outcome = SearchOutcome.of(["s1", "s2"], ["s2"])

        seen = _run(monkeypatch, "classic", [_source("s1"), _source("s2")], retriever=retriever)

        assert seen["agent_kwargs"]["search_outcome"] == SearchOutcome(("s1", "s2"), ("s2",))
        assert seen["agent_kwargs"]["sources_were_searched"] is True

    def test_a_retrieval_that_raises_fails_every_prefetched_source(self, monkeypatch):
        from docsgpt.retriever.base import SearchOutcome

        retriever = MagicMock(name="retriever")
        retriever.search.side_effect = RuntimeError("no embeddings worker answered")

        seen = _run(
            monkeypatch, "agentic", [_source("s1"), _source("s2", "agentic_tool")], retriever=retriever
        )

        assert seen["agent_kwargs"]["search_outcome"] == SearchOutcome(("s1",), ("s1",))

    def test_no_prefetch_hands_over_no_outcome(self, monkeypatch):
        seen = _run(monkeypatch, "agentic", [_source("s1")])

        assert seen["agent_kwargs"]["search_outcome"] is None
        # Having sources is not a search: the agent searches them itself.
        assert seen["agent_kwargs"]["sources_were_searched"] is False


@pytest.mark.unit
class TestHeadlessSearchModel:
    """A run of an agent with a search model gets its passages the way a chat turn does."""

    def _scouted(self, monkeypatch, agent_type, report, **run_kwargs):
        scout = MagicMock(side_effect=[report])
        monkeypatch.setattr("docsgpt.agents.headless_runner.scout_documents", scout)
        monkeypatch.setattr("docsgpt.agents.headless_runner.search_model_of", lambda config: "fast")
        seen = _run(monkeypatch, agent_type, [_source("s1"), _source("s2", "agentic_tool")], **run_kwargs)
        return seen, scout

    @pytest.mark.parametrize("agent_type", ["classic", "agentic"])
    def test_every_source_is_searched_and_its_choice_is_given(self, monkeypatch, agent_type):
        from docsgpt.agents.search_scout import ScoutReport

        seen, scout = self._scouted(monkeypatch, agent_type, ScoutReport([{"text": "chosen"}], True))

        assert _ids(seen["dispatchers"][0]["sources"]) == ["s1", "s2"]
        assert seen["agent_kwargs"]["retrieved_docs"] == [{"text": "chosen"}]
        assert seen["agent_kwargs"]["documents_scouted"] is True
        config = scout.call_args.kwargs["search_config"]
        assert _ids(config["sources"]) == ["s1", "s2"] and config["source_owner_id"] == "owner-1"
        assert scout.call_args.kwargs["search_model"] == "fast"

    def test_a_failed_search_model_leaves_the_prefetch(self, monkeypatch):
        seen, _ = self._scouted(monkeypatch, "classic", None)
        assert seen["agent_kwargs"]["retrieved_docs"] == [{"text": "chunk", "source": "s"}]
        assert seen["agent_kwargs"]["documents_scouted"] is False

    def test_a_source_it_reached_is_no_longer_reported_unsearched(self, monkeypatch):
        from docsgpt.agents.search_scout import ScoutReport
        from docsgpt.retriever.base import SearchOutcome

        retriever = MagicMock(name="retriever", last_outcome=SearchOutcome.of(["s1", "s2"], ["s2"]))
        retriever.search.return_value = [{"text": "chunk", "source_id": "s1"}]
        report = ScoutReport([{"text": "chosen", "source_id": "s2"}], True)
        seen, _ = self._scouted(monkeypatch, "classic", report, retriever=retriever)
        assert seen["agent_kwargs"]["search_outcome"] == SearchOutcome(("s1", "s2"), ())

    def test_a_run_that_must_stop_ends_there(self, monkeypatch):
        class _Spent(Exception):
            stops_run = True

        with pytest.raises(_Spent):
            self._scouted(monkeypatch, "classic", _Spent())

    def test_a_research_agent_searches_by_itself(self, monkeypatch):
        seen, scout = self._scouted(monkeypatch, "research", None)
        scout.assert_not_called()
        assert _ids(seen["dispatchers"][0]["sources"]) == ["s1"]

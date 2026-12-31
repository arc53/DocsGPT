"""Tests for per-source search exposure partitioning (E1 / D11)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from docsgpt.api.answer.services.stream_processor import (
    StreamProcessor,
    exposure_includes,
    internal_search_config,
    per_source_list,
    plan_source_use,
)
from docsgpt.storage.db.source_config import RetrievalConfig


def _processor() -> StreamProcessor:
    """A bare StreamProcessor with only the fields the exposure helpers touch.

    Built via ``__new__`` to skip the DB-heavy ``__init__``; the exposure
    methods read ``all_sources`` / ``source`` / ``agent_config`` only.
    """
    sp = StreamProcessor.__new__(StreamProcessor)
    sp.all_sources = []
    sp.source = {}
    sp.agent_config = {}
    sp.retriever_config = {"retriever_name": "classic", "chunks": 2, "doc_token_limit": 50000}
    sp.data = {}
    sp.decoded_token = {"sub": "u"}
    return sp


@pytest.mark.unit
class TestExposurePartition:
    def test_no_config_all_default_to_prefetch(self):
        sp = _processor()
        sp.all_sources = [{"id": "a", "retrieval": None}, {"id": "b", "retrieval": None}]
        prefetch, agentic = sp._exposure_partition()
        assert [e["id"] for e in prefetch] == ["a", "b"]
        assert agentic == []

    def test_mixed_partition(self):
        sp = _processor()
        sp.all_sources = [
            {"id": "a", "retrieval": RetrievalConfig(exposure="prefetch")},
            {"id": "b", "retrieval": RetrievalConfig(exposure="agentic_tool")},
            {"id": "c", "retrieval": RetrievalConfig()},  # default prefetch
        ]
        prefetch, agentic = sp._exposure_partition()
        assert sorted(e["id"] for e in prefetch) == ["a", "c"]
        assert [e["id"] for e in agentic] == ["b"]

    def test_exposure_of_dict_and_model_and_missing(self):
        sp = _processor()
        assert sp._exposure_of(RetrievalConfig(exposure="agentic_tool")) == "agentic_tool"
        assert sp._exposure_of({"exposure": "agentic_tool"}) == "agentic_tool"
        assert sp._exposure_of(None) == "prefetch"
        assert sp._exposure_of({}) == "prefetch"

    def test_source_for_docs(self):
        sp = _processor()
        assert sp._source_for_docs(["a", "b"]) == {"active_docs": ["a", "b"]}
        assert sp._source_for_docs([]) == {}


@pytest.mark.unit
class TestBuildAgentExposure:
    def _agentic_processor(self):
        sp = _processor()
        sp.agent_config = {"agent_type": "agentic"}
        sp.initialize = MagicMock()
        sp.pre_fetch_docs = MagicMock(return_value=("docs_together", ["doc"]))
        sp.pre_fetch_tools = MagicMock(return_value={"tool": {}})
        sp.create_agent = MagicMock(return_value="AGENT")
        return sp

    def test_all_prefetch_is_today_no_partition(self):
        # No agentic_tool source → today's behavior: no pre-fetch, no
        # agentic_sources passed (tool exposes all sources).
        sp = self._agentic_processor()
        sp.all_sources = [
            {"id": "a", "retrieval": RetrievalConfig()},
            {"id": "b", "retrieval": None},
        ]
        result = sp.build_agent("q")
        assert result == "AGENT"
        sp.pre_fetch_docs.assert_not_called()
        _, kwargs = sp.create_agent.call_args
        assert kwargs.get("agentic_sources") is None

    def test_mixed_prefetches_and_scopes_tool(self):
        sp = self._agentic_processor()
        sp.all_sources = [
            {"id": "a", "retrieval": RetrievalConfig(exposure="prefetch")},
            {"id": "b", "retrieval": RetrievalConfig(exposure="agentic_tool")},
        ]
        sp.build_agent("q")
        # Pre-fetch ran scoped to the prefetch subset.
        sp.pre_fetch_docs.assert_called_once()
        _, pf_kwargs = sp.pre_fetch_docs.call_args
        assert pf_kwargs.get("exposure") == "prefetch"
        # create_agent received only the agentic_tool subset as the tool sources.
        _, kwargs = sp.create_agent.call_args
        assert [e["id"] for e in kwargs["agentic_sources"]] == ["b"]

    def _classic_processor(self):
        sp = _processor()
        sp.agent_config = {"agent_type": "classic"}
        sp.initialize = MagicMock()
        sp.pre_fetch_docs = MagicMock(return_value=("docs_together", ["doc"]))
        sp.pre_fetch_tools = MagicMock(return_value=None)
        sp.create_agent = MagicMock(return_value="AGENT")
        return sp

    def test_classic_default_prefetches_all_no_partition(self):
        # Default classic (all prefetch / no config): byte-identical to today —
        # unscoped pre-fetch and no agentic_sources, so no search tool is added.
        sp = self._classic_processor()
        sp.all_sources = [
            {"id": "a", "retrieval": RetrievalConfig()},
            {"id": "b", "retrieval": None},
        ]
        result = sp.build_agent("q")
        assert result == "AGENT"
        sp.pre_fetch_docs.assert_called_once_with("q", exposure=None)
        _, kwargs = sp.create_agent.call_args
        assert kwargs.get("agentic_sources") is None

    def test_classic_no_per_source_detail_is_today(self):
        # Single-source / no-config requests carry no per-source detail; classic
        # must fall back to the unscoped pre-fetch (no exposure scoping).
        sp = self._classic_processor()
        sp.all_sources = []
        sp.source = {"active_docs": ["a"]}
        sp.build_agent("q")
        sp.pre_fetch_docs.assert_called_once_with("q", exposure=None)
        _, kwargs = sp.create_agent.call_args
        assert kwargs.get("agentic_sources") is None

    def test_classic_mixed_prefetches_and_scopes_tool(self):
        # Classic with an agentic_tool source now pre-fetches only the prefetch
        # subset and exposes the agentic_tool subset via the search tool.
        sp = self._classic_processor()
        sp.all_sources = [
            {"id": "a", "retrieval": RetrievalConfig(exposure="prefetch")},
            {"id": "b", "retrieval": RetrievalConfig(exposure="agentic_tool")},
        ]
        sp.build_agent("q")
        sp.pre_fetch_docs.assert_called_once()
        _, pf_kwargs = sp.pre_fetch_docs.call_args
        assert pf_kwargs.get("exposure") == "prefetch"
        _, kwargs = sp.create_agent.call_args
        assert [e["id"] for e in kwargs["agentic_sources"]] == ["b"]


@pytest.mark.unit
class TestPrefetchAndToolExposure:
    """``prefetch_and_tool``: a source pre-fetched into the prompt and searchable with the tool."""

    def test_source_is_in_both_subsets(self):
        sp = _processor()
        sp.all_sources = [
            {"id": "a", "retrieval": RetrievalConfig(exposure="prefetch")},
            {"id": "b", "retrieval": RetrievalConfig(exposure="agentic_tool")},
            {"id": "c", "retrieval": RetrievalConfig(exposure="prefetch_and_tool")},
            {"id": "d", "retrieval": {"exposure": "prefetch_and_tool"}},
        ]
        prefetch, agentic = sp._exposure_partition()
        assert [e["id"] for e in prefetch] == ["a", "c", "d"]
        assert [e["id"] for e in agentic] == ["b", "c", "d"]

    def test_exposure_includes(self):
        assert exposure_includes("prefetch_and_tool", "prefetch")
        assert exposure_includes("prefetch_and_tool", "agentic_tool")
        assert exposure_includes("prefetch", "prefetch")
        assert not exposure_includes("prefetch", "agentic_tool")
        assert not exposure_includes("agentic_tool", "prefetch")

    def test_unfiltered_list_keeps_each_source_once(self):
        sources = [
            {"id": "a", "retrieval": RetrievalConfig(exposure="prefetch_and_tool")},
            {"id": "b", "retrieval": None},
        ]
        assert [e["id"] for e in per_source_list(sources)] == ["a", "b"]

    @pytest.mark.parametrize("agent_type", ["classic", "agentic", "research"])
    def test_plan_prefetches_and_offers_the_tool(self, agent_type):
        sources = [
            {"id": "a", "retrieval": RetrievalConfig(exposure="prefetch_and_tool")},
            {"id": "b", "retrieval": RetrievalConfig()},
        ]
        use = plan_source_use(agent_type, per_source_list(sources, "agentic_tool"))
        assert use.prefetch is True
        assert use.exposure == "prefetch"
        assert [e["id"] for e in use.agentic_sources] == ["a"]
        assert [e["id"] for e in per_source_list(sources, use.exposure)] == ["a", "b"]

    def test_classic_gets_the_search_tool(self):
        sources = [{"id": "a", "retrieval": RetrievalConfig(exposure="prefetch_and_tool")}]
        use = plan_source_use("classic", per_source_list(sources, "agentic_tool"))
        config = internal_search_config("classic", use.agentic_sources, sources, {"active_docs": ["a"]})
        assert config is not None
        assert config["source"] == {"active_docs": ["a"]}
        assert [e["id"] for e in config["sources"]] == ["a"]

    def test_a_workflow_agent_gets_no_search_tool_config(self):
        """A workflow agent takes no ``retriever_config``, so a tool-exposed source must not give it one."""
        sources = [{"id": "a", "retrieval": RetrievalConfig(exposure="prefetch_and_tool")}]
        use = plan_source_use("workflow", per_source_list(sources, "agentic_tool"))
        assert use.agentic_sources
        assert internal_search_config("workflow", use.agentic_sources, sources, {"active_docs": ["a"]}) is None
        assert internal_search_config(" Workflow", use.agentic_sources, sources, {"active_docs": ["a"]}) is None

    @pytest.mark.parametrize("agent_type", ["classic", "react", "agentic", "research", " Classic", "AGENTIC"])
    def test_agent_types_that_take_the_tool_get_it(self, agent_type):
        sources = [{"id": "a", "retrieval": RetrievalConfig(exposure="agentic_tool")}]
        assert internal_search_config(agent_type, per_source_list(sources, "agentic_tool"), sources, {}) is not None

    def test_classic_build_prefetches_and_scopes_tool(self):
        sp = TestBuildAgentExposure()._classic_processor()
        sp.all_sources = [
            {"id": "a", "retrieval": RetrievalConfig(exposure="prefetch")},
            {"id": "b", "retrieval": RetrievalConfig(exposure="agentic_tool")},
            {"id": "c", "retrieval": RetrievalConfig(exposure="prefetch_and_tool")},
        ]
        sp.build_agent("q")
        sp.pre_fetch_docs.assert_called_once_with("q", exposure="prefetch")
        _, kwargs = sp.create_agent.call_args
        assert [e["id"] for e in kwargs["agentic_sources"]] == ["b", "c"]
        assert [e["id"] for e in sp._build_per_source_list(exposure="prefetch")] == ["a", "c"]

    def test_agentic_build_prefetches_a_prefetch_and_tool_source(self):
        sp = TestBuildAgentExposure()._agentic_processor()
        sp.all_sources = [{"id": "a", "retrieval": RetrievalConfig(exposure="prefetch_and_tool")}]
        sp.build_agent("q")
        sp.pre_fetch_docs.assert_called_once_with("q", exposure="prefetch")
        _, kwargs = sp.create_agent.call_args
        assert [e["id"] for e in kwargs["agentic_sources"]] == ["a"]


@pytest.mark.unit
class TestNonAgentSourceConfig:
    """The non-agent chat path must also load per-source config so exposure
    (and other per-source overrides) are honored, not just the agent path."""

    def test_active_docs_loads_per_source_retrieval_config(self):
        sp = StreamProcessor.__new__(StreamProcessor)
        sp._agent_data = None
        sp.data = {"active_docs": "s1"}
        sp.initial_user_id = "user1"
        sp.source = {}
        sp.all_sources = []
        fake_source = {
            "config": {"retrieval": {"exposure": "agentic_tool", "chunks": 7}}
        }
        with patch(
            "docsgpt.api.answer.services.stream_processor.db_readonly"
        ), patch(
            "docsgpt.api.answer.services.stream_processor.can_access",
            return_value=True,
        ), patch(
            "docsgpt.api.answer.services.stream_processor.SourcesRepository"
        ) as repo:
            # Read unscoped after the access check, so a team grantee gets the
            # source's real config instead of silently falling back to defaults.
            repo.return_value.get_by_id.return_value = fake_source
            sp._configure_source()
        assert sp.source == {"active_docs": "s1"}
        assert len(sp.all_sources) == 1
        assert sp.all_sources[0]["id"] == "s1"
        assert sp.all_sources[0]["retrieval"].exposure == "agentic_tool"
        assert sp.all_sources[0]["retrieval"].chunks == 7


@pytest.mark.unit
class TestSearchModelPlan:
    """With a search model every source is searched up front; the search tool keeps its scope."""

    SOURCES = [
        {"id": "a", "retrieval": RetrievalConfig()},
        {"id": "b", "retrieval": RetrievalConfig(exposure="agentic_tool")},
    ]

    @pytest.mark.parametrize("agent_type", ["classic", "react", "agentic"])
    def test_every_source_is_searched_first(self, agent_type):
        use = plan_source_use(agent_type, per_source_list(self.SOURCES, "agentic_tool"), "fast")
        assert (use.prefetch, use.exposure) == (True, None)
        assert [e["id"] for e in use.agentic_sources] == ["b"]
        assert plan_source_use(agent_type, [], "fast").agentic_sources is None

    @pytest.mark.parametrize("agent_type", ["research", "workflow"])
    def test_an_agent_type_that_does_not_use_it_plans_as_before(self, agent_type):
        agentic = per_source_list(self.SOURCES, "agentic_tool")
        assert plan_source_use(agent_type, agentic, "fast") == plan_source_use(agent_type, agentic)

    def test_the_processor_reads_it_from_the_agents_config(self):
        sp = TestBuildAgentExposure()._agentic_processor()
        sp.agent_config["config"] = {"search_model": "fast"}
        sp.all_sources = self.SOURCES
        sp.build_agent("q")
        sp.pre_fetch_docs.assert_called_once_with("q", exposure=None)
        _, kwargs = sp.create_agent.call_args
        assert [e["id"] for e in kwargs["agentic_sources"]] == ["b"]

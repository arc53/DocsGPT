"""Tests for new agent types (agentic, research) in the workflow builder."""

from types import SimpleNamespace
from typing import Any, Dict

from unittest.mock import MagicMock

import pytest

from docsgpt.agents.agentic_agent import AgenticAgent
from docsgpt.agents.classic_agent import ClassicAgent
from docsgpt.agents.research_agent import ResearchAgent
from docsgpt.agents.workflows.node_agent import (
    WorkflowNodeAgenticAgent,
    WorkflowNodeAgentFactory,
    WorkflowNodeClassicAgent,
    WorkflowNodeResearchAgent,
)
from docsgpt.agents.workflows.schemas import (
    AgentNodeConfig,
    AgentType,
    NodeType,
    Workflow,
    WorkflowGraph,
    WorkflowNode,
)
from docsgpt.agents.workflows.workflow_engine import WorkflowEngine
from tests.agents.stand_ins import StandInNodeAgent


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class StubNodeAgent(StandInNodeAgent):
    """Minimal agent stub that yields pre-defined events."""

    def __init__(self, events):
        self.events = events

    def gen(self, _prompt):
        yield from self.events


def create_engine() -> WorkflowEngine:
    graph = WorkflowGraph(workflow=Workflow(name="Test"), nodes=[], edges=[])
    agent = SimpleNamespace(
        endpoint="stream",
        llm_name="openai",
        model_id="gpt-4o-mini",
        api_key="test-key",
        chat_history=[],
        decoded_token={"sub": "user-1"},
    )
    return WorkflowEngine(graph, agent)


def create_agent_node(
    node_id: str,
    agent_type: str = "classic",
    sources: list = None,
    chunks: str = "2",
    retriever: str = "",
    output_variable: str = "",
) -> WorkflowNode:
    config: Dict[str, Any] = {
        "agent_type": agent_type,
        "system_prompt": "You are a helpful assistant.",
        "prompt_template": "",
        "stream_to_user": False,
        "tools": [],
        "sources": sources or [],
        "chunks": chunks,
        "retriever": retriever,
    }
    if output_variable:
        config["output_variable"] = output_variable
    return WorkflowNode(
        id=node_id,
        workflow_id="workflow-1",
        type=NodeType.AGENT,
        title="Agent",
        position={"x": 0, "y": 0},
        config=config,
    )


# ---------------------------------------------------------------------------
# AgentType enum
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestAgentTypeEnum:

    def test_agentic_value_exists(self):
        assert AgentType.AGENTIC == "agentic"

    def test_research_value_exists(self):
        assert AgentType.RESEARCH == "research"

    def test_classic_still_exists(self):
        assert AgentType.CLASSIC == "classic"

    def test_react_still_exists(self):
        assert AgentType.REACT == "react"


# ---------------------------------------------------------------------------
# AgentNodeConfig schema validation
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestAgentNodeConfigValidation:

    def test_accepts_agentic_agent_type(self):
        config = AgentNodeConfig(agent_type="agentic")
        assert config.agent_type == AgentType.AGENTIC

    def test_accepts_research_agent_type(self):
        config = AgentNodeConfig(agent_type="research")
        assert config.agent_type == AgentType.RESEARCH

    def test_rejects_unknown_agent_type(self):
        with pytest.raises(Exception):
            AgentNodeConfig(agent_type="nonexistent")

    def test_default_agent_type_is_classic(self):
        config = AgentNodeConfig()
        assert config.agent_type == AgentType.CLASSIC


# ---------------------------------------------------------------------------
# WorkflowNodeAgentFactory registry
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestWorkflowNodeAgentFactoryRegistry:

    def test_factory_has_agentic(self):
        assert AgentType.AGENTIC in WorkflowNodeAgentFactory._agents
        assert WorkflowNodeAgentFactory._agents[AgentType.AGENTIC] is WorkflowNodeAgenticAgent

    def test_factory_has_research(self):
        assert AgentType.RESEARCH in WorkflowNodeAgentFactory._agents
        assert WorkflowNodeAgentFactory._agents[AgentType.RESEARCH] is WorkflowNodeResearchAgent

    def test_factory_raises_for_unknown_type(self):
        with pytest.raises(ValueError, match="Unsupported agent type"):
            WorkflowNodeAgentFactory.create(
                agent_type="nonexistent",
                endpoint="stream",
                llm_name="openai",
                model_id="gpt-4o-mini",
                api_key="key",
            )


# ---------------------------------------------------------------------------
# WorkflowNode agent classes (inheritance)
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestWorkflowNodeAgentClasses:

    def test_agentic_agent_inherits_correctly(self):
        assert issubclass(WorkflowNodeAgenticAgent, AgenticAgent)

    def test_research_agent_inherits_correctly(self):
        assert issubclass(WorkflowNodeResearchAgent, ResearchAgent)

    def test_classic_agent_inherits_correctly(self):
        assert issubclass(WorkflowNodeClassicAgent, ClassicAgent)


# ---------------------------------------------------------------------------
# Workflow engine: agentic agent node execution
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestWorkflowEngineAgenticNode:

    def test_agentic_node_executes_and_saves_output(self, monkeypatch):
        engine = create_engine()
        node = create_agent_node(
            node_id="agent_agentic",
            agent_type="agentic",
            output_variable="result",
        )
        node_events = [{"answer": "agentic answer"}]

        captured: Dict[str, Any] = {}

        def capture_create(**kwargs):
            captured.update(kwargs)
            return StubNodeAgent(node_events)

        monkeypatch.setattr(
            WorkflowNodeAgentFactory,
            "create",
            staticmethod(capture_create),
        )
        monkeypatch.setattr(
            "docsgpt.core.model_utils.get_api_key_for_provider",
            lambda _provider: None,
        )

        list(engine._execute_agent_node(node))

        assert engine.state["node_agent_agentic_output"] == "agentic answer"
        assert engine.state["result"] == "agentic answer"

    def test_node_usage_is_attributed_to_the_workflow_agent(self, monkeypatch):
        engine = create_engine()
        engine.agent.agent_id = "11111111-1111-1111-1111-111111111111"
        node = create_agent_node(node_id="agent_attr", agent_type="classic")

        captured: Dict[str, Any] = {}

        def capture_create(**kwargs):
            captured.update(kwargs)
            return StubNodeAgent([{"answer": "ok"}])

        monkeypatch.setattr(WorkflowNodeAgentFactory, "create", staticmethod(capture_create))
        monkeypatch.setattr(
            "docsgpt.core.model_utils.get_api_key_for_provider",
            lambda _provider: None,
        )

        list(engine._execute_agent_node(node))

        assert captured["agent_id"] == "11111111-1111-1111-1111-111111111111"

    def test_node_on_the_parents_provider_inherits_the_parents_key(self, monkeypatch):
        engine = create_engine()
        node = create_agent_node(node_id="agent_same", agent_type="classic")
        captured: Dict[str, Any] = {}

        def capture_create(**kwargs):
            captured.update(kwargs)
            return StubNodeAgent([{"answer": "ok"}])

        monkeypatch.setattr(WorkflowNodeAgentFactory, "create", staticmethod(capture_create))
        monkeypatch.setattr("docsgpt.core.model_utils.get_api_key_for_provider", lambda _provider: None)

        list(engine._execute_agent_node(node))

        assert captured["llm_name"] == "openai"
        assert captured["api_key"] == "test-key"

    def test_node_on_another_provider_does_not_get_the_parents_key(self, monkeypatch):
        # The parent's key belongs to the parent's provider; a node that runs
        # on another provider must not send it there.
        engine = create_engine()
        node = create_agent_node(node_id="agent_other", agent_type="classic")
        node.config["llm_name"] = "anthropic"
        node.config["model_id"] = "claude-from-a-stale-node"
        captured: Dict[str, Any] = {}

        def capture_create(**kwargs):
            captured.update(kwargs)
            return StubNodeAgent([{"answer": "ok"}])

        monkeypatch.setattr(WorkflowNodeAgentFactory, "create", staticmethod(capture_create))
        monkeypatch.setattr("docsgpt.core.model_utils.get_api_key_for_provider", lambda _provider: None)

        list(engine._execute_agent_node(node))

        assert captured["llm_name"] == "anthropic"
        assert captured["api_key"] is None

    def test_agentic_node_passes_retriever_config(self, monkeypatch):
        engine = create_engine()
        # The node-source authorization gate is exercised separately;
        # these ids are fixtures with no rows to authorize against.
        monkeypatch.setattr(
            type(engine), "_authorized_node_sources",
            lambda self, sources: list(sources or []),
        )
        node = create_agent_node(
            node_id="agent_rc",
            agent_type="agentic",
            sources=["source-abc"],
            chunks="4",
            retriever="semantic",
        )
        node_events = [{"answer": "ok"}]

        captured: Dict[str, Any] = {}

        def capture_create(**kwargs):
            captured.update(kwargs)
            return StubNodeAgent(node_events)

        monkeypatch.setattr(
            WorkflowNodeAgentFactory,
            "create",
            staticmethod(capture_create),
        )
        monkeypatch.setattr(
            "docsgpt.core.model_utils.get_api_key_for_provider",
            lambda _provider: None,
        )

        list(engine._execute_agent_node(node))

        rc = captured.get("retriever_config")
        assert rc is not None
        assert rc["source"] == {"active_docs": ["source-abc"]}
        assert rc["retriever_name"] == "semantic"
        assert rc["chunks"] == 4

    @pytest.mark.parametrize("agent_type", ["agentic", "research"])
    def test_a_node_resolves_its_sources_and_folders_once(self, monkeypatch, agent_type):
        """The node's prefetch and its on-demand search get the same sources from one resolution."""
        engine = create_engine()
        engine.state["query"] = "q"
        calls = {"authorized": 0, "folders": 0}

        def _authorized(self, sources):
            calls["authorized"] += 1
            return list(sources or [])

        def _with_folders(self, source_ids, folders):
            calls["folders"] += 1
            return list(source_ids) + ["folder-source"]

        monkeypatch.setattr(type(engine), "_authorized_node_sources", _authorized)
        monkeypatch.setattr(type(engine), "_with_folder_sources", _with_folders)
        searched = []

        class _R:
            def search(self, q):
                return []

        def _create_retriever(*_a, **kwargs):
            searched.append(kwargs["source"])
            return _R()

        monkeypatch.setattr("docsgpt.retriever.retriever_creator.RetrieverCreator.create_retriever", _create_retriever)
        node = create_agent_node(node_id="agent_once", agent_type=agent_type, sources=["source-abc"])
        node.config["folders"] = ["folder-1"]
        captured: Dict[str, Any] = {}

        def capture_create(**kwargs):
            captured.update(kwargs)
            return StubNodeAgent([{"answer": "ok"}])

        monkeypatch.setattr(WorkflowNodeAgentFactory, "create", staticmethod(capture_create))
        monkeypatch.setattr("docsgpt.core.model_utils.get_api_key_for_provider", lambda _provider: None)

        list(engine._execute_agent_node(node))

        expected = {"active_docs": ["source-abc", "folder-source"]}
        assert searched == [expected]
        assert captured["retriever_config"]["source"] == expected
        assert calls == {"authorized": 1, "folders": 1}

    def test_agentic_node_empty_sources_gives_empty_source_dict(self, monkeypatch):
        engine = create_engine()
        node = create_agent_node(
            node_id="agent_nosrc",
            agent_type="agentic",
            sources=[],
        )
        node_events = [{"answer": "ok"}]

        captured: Dict[str, Any] = {}

        def capture_create(**kwargs):
            captured.update(kwargs)
            return StubNodeAgent(node_events)

        monkeypatch.setattr(
            WorkflowNodeAgentFactory,
            "create",
            staticmethod(capture_create),
        )
        monkeypatch.setattr(
            "docsgpt.core.model_utils.get_api_key_for_provider",
            lambda _provider: None,
        )

        list(engine._execute_agent_node(node))

        rc = captured["retriever_config"]
        assert rc["source"] == {}


# ---------------------------------------------------------------------------
# Workflow engine: research agent node execution
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestWorkflowEngineResearchNode:

    def test_research_node_executes_and_saves_output(self, monkeypatch):
        engine = create_engine()
        node = create_agent_node(
            node_id="agent_research",
            agent_type="research",
            output_variable="report",
        )
        node_events = [{"answer": "research report"}]

        monkeypatch.setattr(
            WorkflowNodeAgentFactory,
            "create",
            staticmethod(lambda **kwargs: StubNodeAgent(node_events)),
        )
        monkeypatch.setattr(
            "docsgpt.core.model_utils.get_api_key_for_provider",
            lambda _provider: None,
        )

        list(engine._execute_agent_node(node))

        assert engine.state["node_agent_research_output"] == "research report"
        assert engine.state["report"] == "research report"

    def test_research_node_passes_retriever_config(self, monkeypatch):
        engine = create_engine()
        # The node-source authorization gate is exercised separately;
        # these ids are fixtures with no rows to authorize against.
        monkeypatch.setattr(
            type(engine), "_authorized_node_sources",
            lambda self, sources: list(sources or []),
        )
        node = create_agent_node(
            node_id="agent_rr",
            agent_type="research",
            sources=["doc-1", "doc-2"],
            chunks="6",
        )
        node_events = [{"answer": "ok"}]

        captured: Dict[str, Any] = {}

        def capture_create(**kwargs):
            captured.update(kwargs)
            return StubNodeAgent(node_events)

        monkeypatch.setattr(
            WorkflowNodeAgentFactory,
            "create",
            staticmethod(capture_create),
        )
        monkeypatch.setattr(
            "docsgpt.core.model_utils.get_api_key_for_provider",
            lambda _provider: None,
        )

        list(engine._execute_agent_node(node))

        rc = captured["retriever_config"]
        assert rc["source"] == {"active_docs": ["doc-1", "doc-2"]}
        assert rc["chunks"] == 6
        assert rc["decoded_token"] == {"sub": "user-1"}

    def test_research_node_handles_structured_output(self, monkeypatch):
        engine = create_engine()
        node = create_agent_node(
            node_id="agent_rs",
            agent_type="research",
            output_variable="data",
        )
        # Simulate structured JSON output from research agent
        node_events = [
            {"answer": '{"findings": "important"}', "structured": True},
        ]

        monkeypatch.setattr(
            WorkflowNodeAgentFactory,
            "create",
            staticmethod(lambda **kwargs: StubNodeAgent(node_events)),
        )
        monkeypatch.setattr(
            "docsgpt.core.model_utils.get_api_key_for_provider",
            lambda _provider: None,
        )

        list(engine._execute_agent_node(node))

        # structured=True causes the engine to parse JSON
        assert engine.state["data"] == {"findings": "important"}


# ---------------------------------------------------------------------------
# Workflow engine: classic node does NOT get retriever_config
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestWorkflowEngineClassicNodeNoRetrieverConfig:

    def test_classic_node_does_not_pass_retriever_config(self, monkeypatch):
        engine = create_engine()
        node = create_agent_node(
            node_id="agent_classic",
            agent_type="classic",
            sources=["some-source"],
        )
        node_events = [{"answer": "classic answer"}]

        captured: Dict[str, Any] = {}

        def capture_create(**kwargs):
            captured.update(kwargs)
            return StubNodeAgent(node_events)

        monkeypatch.setattr(
            WorkflowNodeAgentFactory,
            "create",
            staticmethod(capture_create),
        )
        monkeypatch.setattr(
            "docsgpt.core.model_utils.get_api_key_for_provider",
            lambda _provider: None,
        )

        list(engine._execute_agent_node(node))

        assert "retriever_config" not in captured


# ---------------------------------------------------------------------------
# Workflow engine: streaming events from new agent types
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestWorkflowEngineStreamingEvents:

    def test_agentic_node_streams_answer_events(self, monkeypatch):
        engine = create_engine()
        node = create_agent_node(node_id="agent_s1", agent_type="agentic")
        # Modify config to enable streaming
        node.config["stream_to_user"] = True

        node_events = [
            {"answer": "chunk 1"},
            {"answer": "chunk 2"},
        ]

        monkeypatch.setattr(
            WorkflowNodeAgentFactory,
            "create",
            staticmethod(lambda **kwargs: StubNodeAgent(node_events)),
        )
        monkeypatch.setattr(
            "docsgpt.core.model_utils.get_api_key_for_provider",
            lambda _provider: None,
        )

        results = list(engine._execute_agent_node(node))
        answer_events = [r for r in results if "answer" in r]
        assert len(answer_events) == 2

    def test_research_node_passes_through_non_answer_events(self, monkeypatch):
        """Research agents yield research_plan/research_progress events.
        The workflow engine only forwards 'answer' events to the user."""
        engine = create_engine()
        node = create_agent_node(node_id="agent_s2", agent_type="research")
        node.config["stream_to_user"] = True

        node_events = [
            {"type": "research_plan", "data": {"steps": [], "complexity": "simple"}},
            {"type": "research_progress", "data": {"status": "planning"}},
            {"answer": "final report"},
        ]

        monkeypatch.setattr(
            WorkflowNodeAgentFactory,
            "create",
            staticmethod(lambda **kwargs: StubNodeAgent(node_events)),
        )
        monkeypatch.setattr(
            "docsgpt.core.model_utils.get_api_key_for_provider",
            lambda _provider: None,
        )

        results = list(engine._execute_agent_node(node))
        # Only answer events are streamed to user
        answer_events = [r for r in results if "answer" in r]
        assert len(answer_events) == 1
        assert answer_events[0]["answer"] == "final report"

        # State still captures the full text
        assert engine.state["node_agent_s2_output"] == "final report"


@pytest.mark.unit
class TestWorkflowNodeSourceAuthorization:
    """A node's ``sources`` are client-written and must be authorized.

    ``AgentNodeConfig.sources`` is stored verbatim from the workflow JSON and
    nothing validated it, so a node could name any tenant's source id and the
    retriever — which filters only on ``source_id`` — returned the documents.
    The check runs against the workflow *owner*, so a shared workflow keeps
    reading its owner's sources exactly like a shared agent does.
    """

    def _engine(self, owner):
        engine = create_engine()
        engine.agent._resolve_owner_id = lambda: owner
        return engine

    @staticmethod
    def _stub_db(monkeypatch):
        """``_authorized_node_sources`` opens a connection; don't need a real one."""
        import contextlib

        import docsgpt.storage.db.session as session

        @contextlib.contextmanager
        def _conn():
            yield MagicMock()

        monkeypatch.setattr(session, "db_readonly", _conn)

    def test_owner_sources_survive(self, monkeypatch):
        import docsgpt.api.user.resource_access as ra

        self._stub_db(monkeypatch)
        monkeypatch.setattr(ra, "can_use_ref", lambda *a, **k: True)
        engine = self._engine("owner")
        assert engine._authorized_node_sources(["s1", "s2"]) == ["s1", "s2"]

    def test_foreign_sources_are_dropped(self, monkeypatch):
        import docsgpt.api.user.resource_access as ra

        self._stub_db(monkeypatch)
        monkeypatch.setattr(ra, "can_use_ref", lambda conn, k, sid, u: sid == "mine")
        engine = self._engine("owner")
        assert engine._authorized_node_sources(["mine", "theirs"]) == ["mine"]

    def test_no_owner_drops_everything(self):
        engine = create_engine()
        engine.agent._resolve_owner_id = lambda: None
        engine.agent.decoded_token = {}
        engine.agent.user = None
        assert engine._authorized_node_sources(["s1"]) == []

    def test_authorization_error_fails_closed(self, monkeypatch):
        import docsgpt.api.user.resource_access as ra

        def _boom(*a, **k):
            raise RuntimeError("db down")

        self._stub_db(monkeypatch)
        monkeypatch.setattr(ra, "can_use_ref", _boom)
        engine = self._engine("owner")
        assert engine._authorized_node_sources(["s1"]) == []

    def test_empty_is_noop(self):
        assert create_engine()._authorized_node_sources([]) == []


@pytest.mark.unit
class TestWorkflowNodeDocumentsReachTheAgent:
    """A classic node's retrieved documents must reach its agent.

    Retrieval ran and the results were stashed on the *parent* agent for
    ``{{ source.* }}`` template resolution only, and ``factory_kwargs`` never
    carried them — so a node with a source and an ordinary prompt answered "I
    do not have any documents" while ``workflow_runs.status`` stayed
    ``completed``. Classic is the schema default, so this was the common case.
    """

    def test_retrieve_returns_the_documents(self, monkeypatch):
        engine = create_engine()
        docs = [{"text": "the radius is 88 metres", "title": "spec.md"}]

        class _R:
            def search(self, q):
                return docs

        monkeypatch.setattr(
            "docsgpt.retriever.retriever_creator.RetrieverCreator.create_retriever",
            lambda *a, **k: _R(),
        )
        monkeypatch.setattr(
            type(engine), "_authorized_node_sources", lambda self, s: list(s or [])
        )
        engine.state["query"] = "what is the radius?"
        cfg = create_agent_node(node_id="n", agent_type="classic", sources=["s1"])
        node_config = AgentNodeConfig(
            **cfg.config.get("config", cfg.config)
        )

        assert engine._retrieve_node_sources(node_config) == docs
        # still mirrored onto the parent for template resolution
        assert engine.agent.retrieved_docs == docs

    def test_retrieval_failure_returns_empty_not_none(self, monkeypatch):
        engine = create_engine()

        def _boom(*a, **k):
            raise RuntimeError("vector store down")

        monkeypatch.setattr(
            "docsgpt.retriever.retriever_creator.RetrieverCreator.create_retriever",
            _boom,
        )
        monkeypatch.setattr(
            type(engine), "_authorized_node_sources", lambda self, s: list(s or [])
        )
        engine.state["query"] = "q"
        cfg = create_agent_node(node_id="n", agent_type="classic", sources=["s1"])
        node_config = AgentNodeConfig(**cfg.config.get("config", cfg.config))

        assert engine._retrieve_node_sources(node_config) == []
        # A failure is not "nothing matched": the node agent is told so.
        assert engine._node_search_outcome.failed == ("s1",)

    @pytest.mark.parametrize("broken", [{"retriever": "invalid"}, {"chunks": "abc"}])
    def test_a_failure_never_names_a_foreign_source(self, monkeypatch, pg_conn, broken):
        """An inline workflow naming another user's source must not get its name back.

        A node that lists only a foreign source and a retriever (or chunk
        count) that raises fell back to the raw configured ids, so the node
        agent was told the foreign source "could not be searched" — and named it.
        """
        from contextlib import contextmanager

        from docsgpt.storage.db.repositories.sources import SourcesRepository

        foreign = str(SourcesRepository(pg_conn).create("Victim payroll", user_id="someone-else")["id"])

        @contextmanager
        def _yield():
            yield pg_conn

        monkeypatch.setattr("docsgpt.storage.db.session.db_readonly", _yield)
        engine = create_engine()
        engine.agent._resolve_owner_id = lambda: "user-1"
        engine.state["query"] = "q"
        node_config = AgentNodeConfig(agent_type="classic", sources=[foreign], **broken)

        assert engine._retrieve_node_sources(node_config) == []
        # Nothing it may read is left, so nothing is searched and nothing named.
        assert engine._node_search_outcome is None

    def test_retrieve_keeps_the_retrievers_outcome(self, monkeypatch):
        from docsgpt.retriever.base import SearchOutcome

        engine = create_engine()

        class _R:
            last_outcome = SearchOutcome.of(["s1", "s2"], ["s2"])

            def search(self, q):
                return []

        monkeypatch.setattr(
            "docsgpt.retriever.retriever_creator.RetrieverCreator.create_retriever",
            lambda *a, **k: _R(),
        )
        monkeypatch.setattr(type(engine), "_authorized_node_sources", lambda self, s: list(s or []))
        engine.state["query"] = "q"
        cfg = create_agent_node(node_id="n", agent_type="classic", sources=["s1", "s2"])
        node_config = AgentNodeConfig(**cfg.config.get("config", cfg.config))

        assert engine._retrieve_node_sources(node_config) == []
        assert engine._node_search_outcome == SearchOutcome(("s1", "s2"), ("s2",))

    def test_the_outcome_reaches_the_node_agent(self, monkeypatch):
        from docsgpt.retriever.base import SearchOutcome

        engine = create_engine()
        outcome = SearchOutcome.of(["s1"], ["s1"])

        def retrieve(self, node_config, source_ids=None):
            self._node_search_outcome = outcome
            return []

        monkeypatch.setattr(type(engine), "_retrieve_node_sources", retrieve)
        node = create_agent_node(node_id="n", agent_type="classic", sources=["s1"])
        captured: Dict[str, Any] = {}

        def capture_create(**kwargs):
            captured.update(kwargs)
            return StubNodeAgent([{"answer": "ok"}])

        monkeypatch.setattr(WorkflowNodeAgentFactory, "create", staticmethod(capture_create))
        monkeypatch.setattr("docsgpt.core.model_utils.get_api_key_for_provider", lambda _provider: None)

        list(engine._execute_agent_node(node))

        assert captured["search_outcome"] is outcome
        assert captured["sources_were_searched"] is True

    @pytest.mark.parametrize("config", [{"folders": ["0b6c1f3e-8a4c-4c1e-9f3a-2d1e5c7a9b10"]}, {"sources": ["gone"]}])
    def test_a_node_whose_sources_resolve_to_nothing_searched_nothing(self, monkeypatch, config):
        """A folder that is gone or empty, or sources that are all gone, are not "searched, nothing matched"."""
        engine = create_engine()
        engine.state["query"] = "q"
        monkeypatch.setattr(type(engine), "_node_source_ids", lambda self, node_config: [])
        retrieve = MagicMock()
        monkeypatch.setattr(
            "docsgpt.retriever.retriever_creator.RetrieverCreator.create_retriever", retrieve,
        )
        node = create_agent_node(node_id="n", agent_type="classic")
        node.config.update(config)
        captured: Dict[str, Any] = {}

        def capture_create(**kwargs):
            captured.update(kwargs)
            return StubNodeAgent([{"answer": "ok"}])

        monkeypatch.setattr(WorkflowNodeAgentFactory, "create", staticmethod(capture_create))
        monkeypatch.setattr("docsgpt.core.model_utils.get_api_key_for_provider", lambda _provider: None)

        list(engine._execute_agent_node(node))

        assert captured["sources_were_searched"] is False
        assert captured["search_outcome"] is None
        retrieve.assert_not_called()

    def test_null_lists_read_as_empty(self, monkeypatch):
        """A graph saved through the API with ``null`` for a node's tools, sources or folders still runs."""
        engine = create_engine()
        node = create_agent_node(node_id="n", agent_type="classic")
        node.config.update({"tools": None, "sources": None, "folders": None, "input_documents": None})
        captured: Dict[str, Any] = {}

        def capture_create(**kwargs):
            captured.update(kwargs)
            return StubNodeAgent([{"answer": "ok"}])

        monkeypatch.setattr(WorkflowNodeAgentFactory, "create", staticmethod(capture_create))
        monkeypatch.setattr("docsgpt.core.model_utils.get_api_key_for_provider", lambda _provider: None)

        list(engine._execute_agent_node(node))

        assert captured["sources_were_searched"] is False


@pytest.mark.unit
class TestWorkflowNodeRelevance:
    """A node's documents follow each source's own ``reranker``, and only while the operator's switch is on."""

    DOCS = [
        {"text": "low chunk", "title": "a.md", "source_id": "s1"},
        {"text": "other chunk", "title": "x.md", "source_id": "s2"},
        {"text": "top chunk", "title": "b.md", "source_id": "s1"},
        {"text": "mid chunk", "title": "c.md", "source_id": "s1"},
    ]

    def _retrieve(self, monkeypatch, rerankers):
        engine = create_engine()
        docs = [dict(d) for d in self.DOCS]

        class _R:
            def search(self, q):
                return docs

        monkeypatch.setattr(
            "docsgpt.retriever.retriever_creator.RetrieverCreator.create_retriever",
            lambda *a, **k: _R(),
        )
        monkeypatch.setattr(type(engine), "_authorized_node_sources", lambda self, s: list(s or []))
        asked = []

        def node_rerankers(sources):
            asked.append(sources)
            return rerankers

        monkeypatch.setattr(type(engine), "_node_rerankers", staticmethod(node_rerankers))
        engine.state["query"] = "what is the radius?"
        cfg = create_agent_node(node_id="n", agent_type="classic", sources=["s1", "s2"])
        node_config = AgentNodeConfig(**cfg.config.get("config", cfg.config))
        out = engine._retrieve_node_sources(node_config)
        assert asked == [["s1", "s2"]]
        return out

    @staticmethod
    def _scores(state, question):
        return {"low": 0.1, "top": 0.9, "mid": 0.5, "other": 0.0}[state["passage"].split()[0]]

    def test_a_source_reranker_orders_its_own_chunks(self, monkeypatch):
        from docsgpt.core.settings import settings
        from docsgpt.decisions.testing import FakeDecider, installed
        from docsgpt.storage.db.source_config import RerankerConfig

        monkeypatch.setattr(settings, "DECISION_RELEVANCE_ENABLED", True)
        fake = FakeDecider({"relevant": self._scores})
        with installed(fake):
            out = self._retrieve(monkeypatch, {"s1": RerankerConfig()})
        assert [d["title"] for d in out] == ["b.md", "x.md", "c.md", "a.md"]
        assert [d.get("relevance") for d in out] == [0.9, None, 0.5, 0.1]
        (call,) = fake.calls
        assert call.feature == "rag_rerank" and len(call.requests) == 3

    def test_a_source_threshold_filters_its_own_chunks(self, monkeypatch):
        from docsgpt.core.settings import settings
        from docsgpt.decisions.testing import FakeDecider, installed
        from docsgpt.storage.db.source_config import RerankerConfig

        monkeypatch.setattr(settings, "DECISION_RELEVANCE_ENABLED", True)
        with installed(FakeDecider({"relevant": self._scores})):
            out = self._retrieve(monkeypatch, {"s1": RerankerConfig(min_relevance=0.6)})
        assert [d["title"] for d in out] == ["b.md", "x.md"]

    def test_no_source_reranker_asks_nothing(self, monkeypatch):
        from docsgpt.core.settings import settings
        from docsgpt.decisions.testing import FakeDecider, installed

        monkeypatch.setattr(settings, "DECISION_RELEVANCE_ENABLED", True)
        fake = FakeDecider({"relevant": self._scores})
        with installed(fake):
            assert self._retrieve(monkeypatch, {}) == self.DOCS
        assert fake.calls == []

    @pytest.mark.parametrize("reasons", [{"*": "timeout"}, {"*": "unavailable"}])
    def test_a_failure_keeps_the_retriever_order(self, monkeypatch, reasons):
        from docsgpt.core.settings import settings
        from docsgpt.decisions.testing import FakeDecider, installed
        from docsgpt.storage.db.source_config import RerankerConfig

        monkeypatch.setattr(settings, "DECISION_RELEVANCE_ENABLED", True)
        fake = FakeDecider({"relevant": self._scores}, reasons=reasons)
        with installed(fake):
            out = self._retrieve(monkeypatch, {"s1": RerankerConfig()})
        assert fake.calls and out == self.DOCS

    def test_with_the_switch_off_no_source_row_is_read(self, monkeypatch):
        from docsgpt.agents.workflows.workflow_engine import WorkflowEngine
        from docsgpt.core.settings import settings

        def refuse():
            raise AssertionError("read the source rows while relevance is off")

        monkeypatch.setattr(settings, "DECISION_RELEVANCE_ENABLED", False)
        monkeypatch.setattr("docsgpt.storage.db.session.db_readonly", refuse)
        assert WorkflowEngine._node_rerankers(["s1"]) == {}

    def test_without_per_source_retrieval_no_source_row_is_read(self, monkeypatch):
        from docsgpt.agents.workflows.workflow_engine import WorkflowEngine
        from docsgpt.core.settings import settings
        from docsgpt.decisions.testing import FakeDecider, installed

        def refuse():
            raise AssertionError("read the source rows with per-source retrieval off")

        monkeypatch.setattr(settings, "DECISION_RELEVANCE_ENABLED", True)
        monkeypatch.setattr(settings, "PER_SOURCE_RETRIEVAL_ENABLED", False)
        monkeypatch.setattr("docsgpt.storage.db.session.db_readonly", refuse)
        with installed(FakeDecider()):
            assert WorkflowEngine._node_rerankers(["s1"]) == {}

    def test_a_failed_settings_lookup_keeps_the_retrieved_docs(self, monkeypatch):
        from docsgpt.core.settings import settings
        from docsgpt.decisions.testing import FakeDecider, installed

        monkeypatch.setattr(settings, "DECISION_RELEVANCE_ENABLED", True)
        engine = create_engine()
        docs = [dict(d) for d in self.DOCS]

        class _R:
            def search(self, q):
                return docs

        def broken(sources):
            raise RuntimeError("database unavailable")

        monkeypatch.setattr(
            "docsgpt.retriever.retriever_creator.RetrieverCreator.create_retriever",
            lambda *a, **k: _R(),
        )
        monkeypatch.setattr(type(engine), "_authorized_node_sources", lambda self, s: list(s or []))
        monkeypatch.setattr(type(engine), "_node_rerankers", staticmethod(broken))
        engine.state["query"] = "what is the radius?"
        cfg = create_agent_node(node_id="n", agent_type="classic", sources=["s1"])
        node_config = AgentNodeConfig(**cfg.config.get("config", cfg.config))
        fake = FakeDecider({"relevant": self._scores})
        with installed(fake):
            out = engine._retrieve_node_sources(node_config)
        assert out == self.DOCS and engine.agent.retrieved_docs == self.DOCS
        assert fake.calls == []

    def test_the_node_reads_each_source_reranker(self, monkeypatch, pg_conn):
        from contextlib import contextmanager

        from docsgpt.agents.workflows.workflow_engine import WorkflowEngine
        from docsgpt.core.settings import settings
        from docsgpt.decisions.testing import FakeDecider, installed
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        repo = SourcesRepository(pg_conn)
        on = repo.create("on", user_id="u", config={"retrieval": {"reranker": {"min_relevance": 0.3}}})
        off = repo.create("off", user_id="u")

        @contextmanager
        def _yield():
            yield pg_conn

        monkeypatch.setattr("docsgpt.storage.db.session.db_readonly", _yield)
        monkeypatch.setattr(settings, "DECISION_RELEVANCE_ENABLED", True)
        with installed(FakeDecider()):
            rerankers = WorkflowEngine._node_rerankers([str(on["id"]), str(off["id"])])
        assert list(rerankers) == [str(on["id"])] and rerankers[str(on["id"])].threshold == 0.3

"""A node's custom model resolves in the account of whoever chose it.

A model set on a node was picked by the workflow's author, so it resolves in
the workflow owner's account whoever runs the workflow: a shared or published
workflow agent must not look the owner's custom model up in the caller's
account. A node without a model runs on the run's model, in the run's scope
(the parent agent's ``model_user_id``, else the caller), as before.

These run the real model registry, provider resolution, node agent factory
and ``LLMCreator``; only the per-user model layer and the node's reply are
stubbed.
"""

from __future__ import annotations

import json
import threading
import uuid
from types import SimpleNamespace
from typing import Dict, Optional
from unittest.mock import MagicMock

import pytest
from flask import Flask

from docsgpt.agents.workflows.node_agent import WorkflowNodeAgentFactory
from docsgpt.agents.workflows.schemas import NodeType, Workflow, WorkflowEdge, WorkflowGraph, WorkflowNode
from docsgpt.agents.workflows.workflow_engine import WorkflowEngine
from docsgpt.core.model_registry import ModelRegistry
from docsgpt.core.model_settings import AvailableModel, ModelCapabilities, ModelProvider
from docsgpt.core.model_yaml import BUILTIN_MODELS_DIR, load_model_yamls
from docsgpt.core.settings import settings
from docsgpt.llm.llm_creator import ModelNotAvailableError
from tests.agents.stand_ins import StandInNodeAgent

OWNER = "owner-1"
CALLER = "caller-1"

_LLM_SETTINGS = (
    "LLM_PROVIDER",
    "ENABLE_HOSTED_DOCSGPT",
    "LLM_NAME",
    "API_KEY",
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "MODELS_CONFIG_DIR",
    "FALLBACK_LLM_PROVIDER",
    "FALLBACK_LLM_NAME",
    "FALLBACK_LLM_API_KEY",
)


def _custom_model(key: str, *, structured: bool = True) -> AvailableModel:
    """A user's own OpenAI-compatible model with its own key and endpoint."""
    return AvailableModel(
        id=str(uuid.uuid4()),
        provider=ModelProvider.OPENAI_COMPATIBLE,
        display_name="Mine",
        capabilities=ModelCapabilities(supports_tools=True, supports_structured_output=structured),
        base_url="https://api.example.com/v1",
        upstream_model_id="my-model",
        source="user",
        api_key=key,
    )


@pytest.fixture
def user_models(monkeypatch) -> Dict[str, Dict[str, AvailableModel]]:
    """Each user's custom models, by user id; fill it in the test."""
    import docsgpt.security.safe_url as safe_url

    for name in _LLM_SETTINGS:
        monkeypatch.setattr(settings, name, None)
    for catalog in load_model_yamls([BUILTIN_MODELS_DIR]):
        if catalog.api_key_env:
            monkeypatch.delenv(catalog.api_key_env, raising=False)
    monkeypatch.setattr(settings, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(settings, "API_KEY", "sk-deployment")
    ModelRegistry.reset()
    layers: Dict[str, Dict[str, AvailableModel]] = {}
    monkeypatch.setattr(
        ModelRegistry, "_user_models_for", lambda self, user_id: dict(layers.get(user_id, {}))
    )
    monkeypatch.setattr(safe_url, "validate_user_base_url", lambda url: None)
    monkeypatch.setattr(safe_url, "pinned_httpx_client", lambda url: None)
    yield layers
    ModelRegistry.reset()


@pytest.fixture
def built_agents(monkeypatch):
    """Build each node agent for real (its LLM included), then answer ``ok``."""
    real_create = WorkflowNodeAgentFactory.create.__func__
    agents = []

    class _Reply(StandInNodeAgent):
        def __init__(self, agent):
            self.llm = agent.llm
            self.tool_executor = None

        def gen(self, _prompt):
            yield {"answer": "ok"}

    def _create(**kwargs):
        agent = real_create(WorkflowNodeAgentFactory, **kwargs)
        agents.append(agent)
        return _Reply(agent)

    monkeypatch.setattr(WorkflowNodeAgentFactory, "create", staticmethod(_create))
    return agents


def _engine(*, parent_model_id: str = "gpt-4o-mini", parent_model_user_id: Optional[str] = None) -> WorkflowEngine:
    """A shared workflow agent of ``OWNER``, run by ``CALLER``."""
    graph = WorkflowGraph(workflow=Workflow(name="Shared"), nodes=[], edges=[])
    agent = SimpleNamespace(
        endpoint="stream",
        llm_name="openai",
        model_id=parent_model_id,
        model_user_id=parent_model_user_id,
        api_key=None,
        chat_history=[],
        decoded_token={"sub": CALLER},
        user=CALLER,
        workflow_owner=OWNER,
        _resolve_owner_id=lambda: OWNER,
    )
    engine = WorkflowEngine(graph, agent)
    engine.state["query"] = "hi"
    return engine


def _node(model_id: Optional[str] = None, *, json_schema: Optional[dict] = None) -> WorkflowNode:
    config = {
        "agent_type": "classic",
        "system_prompt": "You help.",
        "prompt_template": "",
        "stream_to_user": False,
        "tools": [],
    }
    if model_id:
        config["model_id"] = model_id
        config["llm_name"] = "openai_compatible"
    if json_schema is not None:
        config["json_schema"] = json_schema
    return WorkflowNode(
        id="agent-1",
        workflow_id="workflow-1",
        type=NodeType.AGENT,
        title="Agent",
        position={"x": 0, "y": 0},
        config=config,
    )


def test_a_node_pinned_to_the_owners_custom_model_runs_for_another_user(user_models, built_agents):
    owners = _custom_model("sk-owners-own")
    user_models[OWNER] = {owners.id: owners}
    engine = _engine()

    list(engine._execute_agent_node(_node(owners.id)))

    llm = built_agents[0].llm
    assert built_agents[0].model_user_id == OWNER
    assert llm.model_user_id == OWNER
    assert (llm.api_key, llm._effective_base_url) == ("sk-owners-own", "https://api.example.com/v1")
    assert llm.model_id == "my-model"
    assert engine.state[f"node_{'agent-1'}_output"] == "ok"


def test_a_loop_bodys_node_resolves_the_owners_model_too(user_models, built_agents):
    owners = _custom_model("sk-owners-own")
    user_models[OWNER] = {owners.id: owners}
    child = _engine()._loop_child(_node(), 0, 1, threading.Event())

    list(child._execute_agent_node(_node(owners.id)))

    assert built_agents[0].llm.model_user_id == OWNER


def test_an_agentic_nodes_search_resolves_the_owners_model(user_models, built_agents, monkeypatch):
    owners = _custom_model("sk-owners-own")
    user_models[OWNER] = {owners.id: owners}
    engine = _engine()
    monkeypatch.setattr(engine, "_retrieve_node_sources", lambda _config, source_ids=None: [])
    monkeypatch.setattr(engine, "_authorized_node_sources", lambda sources: ",".join(sources))
    node = _node(owners.id)
    node.config.update(agent_type="agentic", sources=["src-1"])

    list(engine._execute_agent_node(node))

    assert built_agents[0].retriever_config["model_user_id"] == OWNER


def test_a_pinned_model_the_owner_no_longer_has_still_fails(user_models, built_agents):
    # Even when the caller happens to hold a model under that id, the owner's
    # node never falls through to the caller's account.
    gone = _custom_model("sk-callers-own")
    user_models[CALLER] = {gone.id: gone}
    engine = _engine()

    with pytest.raises(ModelNotAvailableError):
        list(engine._execute_agent_node(_node(gone.id)))


@pytest.mark.parametrize("digits", ["401", "429", "503"])
@pytest.mark.parametrize("in_loop", [False, True], ids=["step", "loop"])
def test_deleted_model_names_the_step_in_the_run_and_chat(
    user_models: dict, built_agents: list, flask_app: Flask, digits: str, in_loop: bool
) -> None:
    """An owner's missing model fails once, even when its UUID resembles a provider error."""
    from docsgpt.api.answer.routes.base import BaseAnswerResource

    model_id = f"7ca{digits}ab-4365-4d3e-8f2c-e4270e845ecb"
    callers_model = _custom_model("sk-callers-own")
    callers_model.id = model_id
    user_models[CALLER] = {model_id: callers_model}
    engine = _engine()
    step = _node(model_id)
    step.title = "Review quota"  # Re-sanitizing the message would turn the title into a rate-limit error.
    start = WorkflowNode(id="start", workflow_id=step.workflow_id, type=NodeType.START)
    engine.graph.nodes = [start, step]
    if in_loop:
        step.config["parent_id"] = "each"
        engine.graph.nodes.append(
            WorkflowNode(
                id="each",
                workflow_id=step.workflow_id,
                type=NodeType.LOOP,
                title="Invoices",
                config={"items": "invoices", "on_item_error": "fail"},
            )
        )
    engine.graph.edges = [
        WorkflowEdge(id="go", workflow_id=step.workflow_id, source=start.id, target="each" if in_loop else step.id)
    ]

    events = list(engine.execute({"invoices": ["one"]}, "hi"))
    assert built_agents == []
    failed = next(e for e in events if e.get("node_id") == step.id and e.get("status") == "failed")
    (error,) = [e for e in events if e.get("type") == "error"]
    assert error["user_facing"] is True
    assert "Review quota" in failed["error"]
    assert "choose another model" in failed["error"].lower()
    assert failed["error"] in error["error"]
    assert model_id not in str(events)
    assert model_id not in str(engine.execution_log)
    if in_loop:
        assert "Invoices" in error["error"]
        assert "item 1" in error["error"]
        assert engine.execution_log[-1]["items"][0]["error"] == failed["error"]

    agent = MagicMock()
    agent.gen.return_value = iter(events)
    with flask_app.app_context():
        stream = list(
            BaseAnswerResource().complete_stream(
                question="hi",
                agent=agent,
                conversation_id=None,
                user_api_key=None,
                decoded_token={"sub": CALLER},
                should_persist=False,
            )
        )
    (streamed,) = [json.loads(line.split("data: ", 1)[1]) for line in stream if '"type": "error"' in line]
    assert streamed["error"] == error["error"]
    assert streamed["code"] == "workflow_model_unavailable"
    context = {"loop": "Invoices", "item": 1, "total": 1} if in_loop else {}
    assert streamed["params"] == {"step": step.title, **context}
    if in_loop:
        assert streamed["error"].count("Invoices") == 1


def test_a_node_without_a_model_still_runs_in_the_callers_scope(user_models, built_agents):
    callers = _custom_model("sk-callers-own")
    user_models[CALLER] = {callers.id: callers}
    engine = _engine(parent_model_id=callers.id)

    list(engine._execute_agent_node(_node()))

    llm = built_agents[0].llm
    assert built_agents[0].model_user_id is None
    assert llm.model_user_id == CALLER
    assert llm.api_key == "sk-callers-own"


def test_a_node_without_a_model_keeps_the_parent_agents_scope(user_models, built_agents):
    owners = _custom_model("sk-owners-own")
    user_models[OWNER] = {owners.id: owners}
    engine = _engine(parent_model_id=owners.id, parent_model_user_id=OWNER)

    list(engine._execute_agent_node(_node()))

    assert built_agents[0].llm.model_user_id == OWNER
    assert built_agents[0].llm.api_key == "sk-owners-own"


def test_the_structured_output_check_reads_the_owners_model(user_models, built_agents):
    owners = _custom_model("sk-owners-own", structured=False)
    user_models[OWNER] = {owners.id: owners}
    engine = _engine()
    schema = {"type": "object", "properties": {"x": {"type": "string"}}}

    with pytest.raises(ValueError, match="does not support structured output"):
        list(engine._execute_agent_node(_node(owners.id, json_schema=schema)))
    assert built_agents == []


def test_a_saved_hosted_provider_cannot_override_the_nodes_current_model(user_models, built_agents, monkeypatch):
    from unittest.mock import Mock

    client = Mock()
    monkeypatch.setattr("docsgpt.llm.openai.OpenAI", client)
    monkeypatch.setattr(settings, "LLM_PROVIDER", "opeani")
    owners = _custom_model("owner-key")
    user_models[OWNER] = {owners.id: owners}
    node = _node(owners.id)
    node.config["llm_name"] = "docsgpt"
    list(_engine()._execute_agent_node(node))

    client.assert_called_once_with(api_key="owner-key", base_url="https://api.example.com/v1")
    assert built_agents[0].llm_name == "openai_compatible"


@pytest.mark.parametrize("model_id", ["docsgpt-local", "deleted-id"])
def test_stale_workflow_model_and_provider_cannot_construct_a_hosted_client(
    user_models, built_agents, monkeypatch, model_id,
):
    from unittest.mock import Mock

    client = Mock()
    monkeypatch.setattr("docsgpt.llm.openai.OpenAI", client)
    node = _node(model_id)
    node.config["llm_name"] = "docsgpt"
    with pytest.raises(ModelNotAvailableError):
        list(_engine()._execute_agent_node(node))
    client.assert_not_called()
    assert not built_agents


def test_workflow_prefetch_uses_the_nodes_model_and_scope(user_models, monkeypatch):
    from unittest.mock import Mock

    from docsgpt.agents.workflows.schemas import AgentNodeConfig
    from docsgpt.retriever.retriever_creator import RetrieverCreator

    owners = _custom_model("sk-owners-own")
    user_models[OWNER] = {owners.id: owners}
    create = Mock(return_value=Mock(search=Mock(return_value=[])))
    monkeypatch.setattr(RetrieverCreator, "create_retriever", create)
    config = AgentNodeConfig(**_node(owners.id).config)
    _engine()._retrieve_node_sources(config, source_ids=lambda: ["source"])
    assert create.call_args.kwargs["model_id"] == owners.id
    assert create.call_args.kwargs["model_user_id"] == OWNER

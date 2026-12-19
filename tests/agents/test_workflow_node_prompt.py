"""A workflow AI Agent step's system prompt: a saved prompt (``prompt_id``) or its own text, rendered like chat.

``prompt_id`` (a preset name or a saved prompt's id) wins over ``system_prompt``
and resolves as the workflow's owner, falling back like an agent's prompt. The
text, saved or typed, goes through the chat prompt namespaces with the step's
documents, its real tool set and the workflow's ``agent.*`` variables; text
without ``{{ }}`` is sent as typed, and a render error fails the step.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from docsgpt.agents.workflows.node_agent import WorkflowNodeAgentFactory
from docsgpt.agents.workflows.schemas import NodeType, Workflow, WorkflowEdge, WorkflowGraph, WorkflowNode
from docsgpt.agents.workflows.workflow_engine import WorkflowEngine, WorkflowPromptError

pytestmark = pytest.mark.unit

_STREAM_PROCESSOR = "docsgpt.api.answer.services.stream_processor"


class _Executor:
    def __init__(self, names: Optional[set]):
        self.names = names
        self.message_id = None

    def get_enabled_tool_names(self) -> set:
        if self.names is None:
            raise RuntimeError("tools could not be resolved")
        return set(self.names)


class _NodeAgent:
    """Stands in for a node agent: keeps what the engine hands it."""

    def __init__(self, kwargs: Dict[str, Any], tool_names: Optional[set]):
        self.kwargs = kwargs
        self.prompt = kwargs["prompt"]
        self.prompt_embeds_documents = kwargs.get("prompt_embeds_documents")
        self.prompt_cites_sources = kwargs.get("prompt_cites_sources")
        self.tool_executor = _Executor(tool_names)
        self.queries: List[str] = []

    def gen(self, query):
        self.queries.append(query)
        yield {"answer": "ok"}


def _engine(monkeypatch, tool_names: Optional[set] = frozenset(), docs: Optional[List[dict]] = None):
    graph = WorkflowGraph(workflow=Workflow(name="Prompt test"), nodes=[], edges=[])
    agent = SimpleNamespace(
        endpoint="stream", llm_name="openai", model_id="gpt-4o-mini", api_key="k", chat_history=[],
        decoded_token={"sub": "runner"}, user="runner", _resolve_owner_id=lambda: "owner",
        workflow_row={"id": "11111111-1111-1111-1111-111111111111", "user_id": "owner"},
    )
    engine = WorkflowEngine(graph, agent)
    engine.state["query"] = "How long do refunds take?"
    built: List[_NodeAgent] = []

    def _create(**kwargs):
        built.append(_NodeAgent(kwargs, tool_names))
        return built[-1]

    monkeypatch.setattr(WorkflowNodeAgentFactory, "create", staticmethod(_create))
    monkeypatch.setattr("docsgpt.core.model_utils.get_api_key_for_provider", lambda _name: None)
    if docs is not None:
        monkeypatch.setattr(engine, "_retrieve_node_sources", lambda _cfg, source_ids=None: list(docs))
    return engine, built


def _node(**config) -> WorkflowNode:
    config.setdefault("agent_type", "classic")
    config.setdefault("stream_to_user", False)
    return WorkflowNode(
        id="step", workflow_id="wf", type=NodeType.AGENT, title="Step", position={"x": 0, "y": 0}, config=config,
    )


def _run(engine, node) -> None:
    list(engine._execute_agent_node(node))


class TestInlineText:
    def test_text_without_template_syntax_is_sent_as_typed(self, monkeypatch):
        engine, built = _engine(monkeypatch)
        text = "Answer briefly. Keep {summaries} and {braces} as they are."
        _run(engine, _node(system_prompt=text))
        assert built[0].kwargs["prompt"] == text
        assert built[0].prompt == text
        assert built[0].prompt_embeds_documents is False

    def test_workflow_variables_render(self, monkeypatch):
        engine, built = _engine(monkeypatch)
        engine.state["topic"] = "billing"
        _run(engine, _node(system_prompt="Handle {{ agent.topic }} questions."))
        assert built[0].prompt == "Handle billing questions."

    def test_a_render_error_fails_the_step(self, monkeypatch):
        engine, built = _engine(monkeypatch, docs=[{"text": "doc", "filename": "a.md"}])
        text = "Docs: {{ source.summaries | no_such_filter }}"
        with pytest.raises(WorkflowPromptError, match="no_such_filter") as raised:
            _run(engine, _node(system_prompt=text, sources=["src-1"]))
        assert "system prompt" in str(raised.value)
        # The author's raw Jinja never reaches the model: the step's agent is not run.
        assert built[0].queries == []

    def test_a_render_error_ends_the_run_with_a_message_the_author_can_act_on(self, monkeypatch):
        engine, built = _engine(monkeypatch)
        step = _node(system_prompt="Docs: {{ source.summaries | no_such_filter }}")
        engine.graph = WorkflowGraph(
            workflow=Workflow(name="Prompt test"),
            nodes=[
                WorkflowNode(id="start", workflow_id="wf", type=NodeType.START, title="Start",
                             position={"x": 0, "y": 0}, config={}),
                step,
                WorkflowNode(id="end", workflow_id="wf", type=NodeType.END, title="End",
                             position={"x": 0, "y": 0}, config={}),
            ],
            edges=[
                WorkflowEdge(id="e1", workflow_id="wf", source="start", target="step"),
                WorkflowEdge(id="e2", workflow_id="wf", source="step", target="end"),
            ],
        )
        events = list(engine.execute({}, "q"))
        assert [agent.queries for agent in built] == [[]]
        failed = [e for e in events if e.get("type") == "workflow_step" and e.get("status") == "failed"]
        assert failed and failed[0]["node_id"] == "step"
        error = next(e for e in events if e.get("type") == "error")
        # Shown as written (a config error), not replaced by the generic "try again later".
        assert error["user_facing"] is True
        assert error["error"].startswith("Step: ")
        assert "no_such_filter" in error["error"]
        assert not any("answer" in e for e in events)

    def test_a_failing_expression_names_its_error_type_without_the_run_value(self, monkeypatch):
        engine, built = _engine(monkeypatch)
        engine.state["query"] = "private-caller-text"
        text = "Pick: {{ ['a', 'b'].index(agent.query) }}"
        with pytest.raises(WorkflowPromptError) as raised:
            _run(engine, _node(system_prompt=text))
        message = str(raised.value)
        assert "private-caller-text" not in message
        assert "system prompt" in message
        assert "ValueError" in message
        assert built[0].queries == []

    def test_an_undefined_variable_keeps_the_template_detail(self, monkeypatch):
        engine, _built = _engine(monkeypatch)
        with pytest.raises(WorkflowPromptError, match="no_such_name"):
            _run(engine, _node(system_prompt="Hi {{ no_such_name() }}"))

    def test_the_backend_default_stays_for_a_graph_without_the_key(self, monkeypatch):
        engine, built = _engine(monkeypatch)
        _run(engine, _node())
        assert built[0].prompt == "You are a helpful assistant."


class TestNamespaces:
    def test_the_step_documents_and_citation_rules_render(self, monkeypatch):
        from docsgpt.templates.namespaces import citation_rules

        docs = [{"text": "Refunds take 5 days.", "filename": "faq.md"}]
        engine, built = _engine(monkeypatch, docs=docs)
        _run(engine, _node(
            system_prompt="Use these:\n{{ source.summaries }}\n{{ source.citation_rules }}", sources=["src-1"],
        ))
        prompt = built[0].prompt
        assert "Refunds take 5 days." in prompt
        assert '<document index="1">' in prompt
        assert citation_rules() in prompt
        # The prompt carries the documents and the citation rule itself, as in chat.
        assert built[0].prompt_embeds_documents is True
        assert built[0].prompt_cites_sources is True

    def test_citation_rules_are_empty_without_sources(self, monkeypatch):
        engine, built = _engine(monkeypatch)
        _run(engine, _node(system_prompt="A{{ source.citation_rules }}B"))
        assert built[0].prompt == "AB"

    @pytest.mark.parametrize("names,shown", [({"memory"}, True), (set(), False)])
    def test_tool_sections_follow_the_steps_own_tools(self, monkeypatch, names, shown):
        engine, built = _engine(monkeypatch, tool_names=names)
        _run(engine, _node(system_prompt="Hi{% if 'memory' in tools.enabled %} with memory{% endif %}{{ '' }}"))
        assert ("with memory" in built[0].prompt) is shown

    def test_unresolved_tools_leave_tool_sections_in(self, monkeypatch):
        # As in chat: a tool set that can't be worked out fails open.
        engine, built = _engine(monkeypatch, tool_names=None)
        _run(engine, _node(system_prompt="Hi{% if not tools.enabled %} open{% endif %}{{ '' }}"))
        assert built[0].prompt == "Hi open"

    def test_the_documents_manifest_follows_the_rendered_text(self, monkeypatch):
        engine, built = _engine(monkeypatch)
        engine.state["topic"] = "billing"
        monkeypatch.setattr(engine, "_node_document_manifest", lambda _cfg: "MANIFEST")
        _run(engine, _node(system_prompt="On {{ agent.topic }}"))
        assert built[0].prompt == "On billing\n\nMANIFEST"


class TestSavedPrompt:
    def _patch(self, monkeypatch, authorized, content: Dict[str, str]):
        calls: Dict[str, Any] = {}

        def _authorized(prompt_id, principal, holder=None, *, holder_type="agent"):
            calls["authorized"] = (prompt_id, principal, (holder or {}).get("id"), holder_type)
            return authorized(prompt_id)

        def _get_prompt(prompt_id, *_args):
            calls.setdefault("fetched", []).append(prompt_id)
            if prompt_id not in content:
                raise ValueError(f"Prompt with ID {prompt_id} not found")
            return content[prompt_id]

        monkeypatch.setattr(f"{_STREAM_PROCESSOR}.authorized_prompt_id", _authorized)
        monkeypatch.setattr(f"{_STREAM_PROCESSOR}.get_prompt", _get_prompt)
        return calls

    def test_a_saved_prompt_wins_over_the_steps_text(self, monkeypatch):
        pid = "22222222-2222-2222-2222-222222222222"
        calls = self._patch(monkeypatch, lambda p: p, {pid: "Saved prompt for {{ agent.topic }}."})
        engine, built = _engine(monkeypatch)
        engine.state["topic"] = "billing"
        _run(engine, _node(system_prompt="inline", prompt_id=pid))
        assert built[0].prompt == "Saved prompt for billing."
        # Resolved as the workflow's owner, on the workflow row (its sponsors).
        assert calls["authorized"] == (pid, "owner", "11111111-1111-1111-1111-111111111111", "workflow")

    def test_a_prompt_the_owner_cant_use_falls_back_to_the_default_preset(self, monkeypatch):
        pid = "22222222-2222-2222-2222-222222222222"
        calls = self._patch(monkeypatch, lambda p: "default", {"default": "Default preset"})
        engine, built = _engine(monkeypatch)
        _run(engine, _node(system_prompt="inline", prompt_id=pid))
        assert calls["fetched"] == ["default"]
        assert built[0].prompt == "Default preset"

    def test_a_missing_prompt_row_falls_back_to_the_default_preset(self, monkeypatch):
        pid = "22222222-2222-2222-2222-222222222222"
        calls = self._patch(monkeypatch, lambda p: p, {"default": "Default preset"})
        engine, built = _engine(monkeypatch)
        _run(engine, _node(system_prompt="inline", prompt_id=pid))
        assert calls["fetched"] == [pid, "default"]
        assert built[0].prompt == "Default preset"

    @pytest.mark.parametrize("preset", ["default", "creative", "strict"])
    def test_a_preset_renders_without_a_database(self, monkeypatch, preset):
        from docsgpt.prompts.composer import compose_preset

        engine, built = _engine(monkeypatch)
        _run(engine, _node(system_prompt="inline", prompt_id=preset))
        prompt = built[0].prompt
        assert "inline" not in prompt
        assert "{{" not in prompt and "{%" not in prompt
        assert len(prompt) > 200 and prompt != compose_preset(preset)

    @pytest.mark.parametrize("empty", ["", None])
    def test_an_empty_prompt_id_keeps_the_steps_text(self, monkeypatch, empty):
        engine, built = _engine(monkeypatch)
        _run(engine, _node(system_prompt="inline", prompt_id=empty))
        assert built[0].prompt == "inline"

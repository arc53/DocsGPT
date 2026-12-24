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

import json

import pytest

from docsgpt.agents.workflows.node_agent import WorkflowNodeAgentFactory
from docsgpt.agents.workflows.schemas import (
    NodeExecutionLog,
    NodeType,
    Workflow,
    WorkflowEdge,
    WorkflowGraph,
    WorkflowNode,
)
from docsgpt.agents.workflows.workflow_engine import WorkflowEngine, WorkflowPromptError
from tests.agents.stand_ins import StandInNodeAgent

pytestmark = pytest.mark.unit

_STREAM_PROCESSOR = "docsgpt.api.answer.services.stream_processor"

# What chat, the widget, shared links and API callers read when a step's prompt fails to render.
_PUBLIC = {
    "syntax": "This step failed because its prompt has a template syntax error.",
    "unknown_filter": "This step failed because its prompt uses a filter that does not exist.",
    "unknown_test": "This step failed because its prompt uses a test that does not exist.",
    "undefined": "This step failed because its prompt references an undefined variable.",
    "security": "This step failed because its prompt tried an access the template sandbox refuses.",
    "limit": "This step failed because its prompt went past a template limit.",
    "other": "This step failed because an expression in its prompt raised an error.",
}
_PRIVATE = "private-caller-text"


class _Executor:
    def __init__(self, names: Optional[set]):
        self.names = names
        self.message_id = None

    def get_enabled_tool_names(self) -> set:
        if self.names is None:
            raise RuntimeError("tools could not be resolved")
        return set(self.names)


class _NodeAgent(StandInNodeAgent):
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


def _plain(node_id: str, node_type: NodeType, title: str, **config) -> WorkflowNode:
    return WorkflowNode(
        id=node_id, workflow_id="wf", type=node_type, title=title, position={"x": 0, "y": 0}, config=config,
    )


def _with_graph(engine, step: WorkflowNode) -> None:
    """Start -> ``step`` -> End."""
    engine.graph = WorkflowGraph(
        workflow=Workflow(name="Prompt test"),
        nodes=[_plain("start", NodeType.START, "Start"), step, _plain("end", NodeType.END, "End")],
        edges=[
            WorkflowEdge(id="e1", workflow_id="wf", source="start", target=step.id),
            WorkflowEdge(id="e2", workflow_id="wf", source=step.id, target="end"),
        ],
    )


def _failed_step(events: List[dict], node_id: str = "step") -> dict:
    return next(
        e for e in events
        if e.get("type") == "workflow_step" and e.get("status") == "failed" and e.get("node_id") == node_id
    )


def _final_error(events: List[dict]) -> dict:
    return next(e for e in events if e.get("type") == "error")


def _saved_steps(engine) -> List[dict]:
    return [step.model_dump(mode="json") for step in engine.get_execution_summary()]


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
        with pytest.raises(WorkflowPromptError) as raised:
            _run(engine, _node(system_prompt=text, sources=["src-1"]))
        assert str(raised.value) == _PUBLIC["unknown_filter"]
        assert raised.value.public == _PUBLIC["unknown_filter"]
        assert raised.value.detail == "Step, prompt line 1. Unknown filter 'no_such_filter'."
        # The author's raw Jinja never reaches the model: the step's agent is not run.
        assert built[0].queries == []

    def test_a_render_error_ends_the_run_with_the_short_reason(self, monkeypatch):
        engine, built = _engine(monkeypatch)
        _with_graph(engine, _node(system_prompt="Docs: {{ source.summaries | no_such_filter }}"))
        events = list(engine.execute({}, "q"))
        assert [agent.queries for agent in built] == [[]]
        failed = _failed_step(events)
        assert failed["node_id"] == "step"
        error = _final_error(events)
        # Shown as written (a config error), not replaced by the generic "try again later".
        assert error["user_facing"] is True
        assert error["error"] == f"Step: {_PUBLIC['unknown_filter']}"
        assert failed["error"] == error["error"]
        assert not any("answer" in e for e in events)

    def test_a_failing_expression_names_its_error_type_only_in_the_detail(self, monkeypatch):
        engine, built = _engine(monkeypatch)
        engine.state["query"] = "private-caller-text"
        text = "Pick: {{ ['a', 'b'].index(agent.query) }}"
        with pytest.raises(WorkflowPromptError) as raised:
            _run(engine, _node(system_prompt=text))
        assert str(raised.value) == _PUBLIC["other"]
        assert raised.value.detail == "Step, prompt line 1. An expression raised ValueError."
        assert built[0].queries == []

    def test_an_undefined_variable_is_named_only_in_the_detail(self, monkeypatch):
        engine, _built = _engine(monkeypatch)
        with pytest.raises(WorkflowPromptError) as raised:
            _run(engine, _node(system_prompt="Hi\n{{ no_such_name() }}"))
        assert str(raised.value) == _PUBLIC["undefined"]
        assert raised.value.detail == "Step, prompt line 2. Undefined variable 'no_such_name'."

    @pytest.mark.parametrize("text,category,detail", [
        ("Hi {{ agent.query }}\n{{ agent.query + }}", "syntax",
         "Step, prompt line 2. Syntax error: unexpected 'end of print statement'."),
        ("{{ agent.query }} {% endif %}", "syntax",
         "Step, prompt line 1. Syntax error: Encountered unknown tag 'endif'."),
        ("{{ agent.query is no_such_test }}", "unknown_test", "Step, prompt line 1. Unknown test 'no_such_test'."),
        ("{{ agent.query.__class__() }}", "security", "Step, prompt line 1. The template sandbox refused an access."),
        ("{{ 2 ** 100000 }}", "limit", "Step, prompt line 1. A number in the prompt is too large."),
        ("{{ 'x' * 10000000 }}", "limit", "Step, prompt line 1. A value in the prompt is too large."),
    ])
    def test_each_kind_of_failure_has_its_own_reason(self, monkeypatch, text, category, detail):
        engine, _built = _engine(monkeypatch)
        with pytest.raises(WorkflowPromptError) as raised:
            _run(engine, _node(system_prompt=text))
        assert str(raised.value) == _PUBLIC[category]
        assert raised.value.detail == detail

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


class TestRenderErrorAudience:
    """Chat callers get a short reason; the builder's Preview gets the step, line and error, never run values."""

    @pytest.mark.parametrize("preview", [False, True], ids=["chat", "preview"])
    @pytest.mark.parametrize("text,category,detail", [
        ("{{ agent[agent.query]() }}", "undefined", "Step, prompt line 1. Undefined variable."),
        ("{{ agent[agent.query] | int }}", "undefined", "Step, prompt line 1. Undefined variable."),
        ("{{ (agent | attr(agent.query))() }}", "undefined", "Step, prompt line 1. Undefined variable."),
        ("{{ ['a', 'b'].index(agent.query) }}", "other", "Step, prompt line 1. An expression raised ValueError."),
    ], ids=["subscript-call", "int-filter", "attr-call", "index"])
    def test_a_dynamic_lookup_keeps_the_run_value_out_of_the_step_event_saved_step_and_final_error(
        self, monkeypatch, preview, text, category, detail
    ):
        engine, built = _engine(monkeypatch)
        engine.show_prompt_detail = preview
        _with_graph(engine, _node(system_prompt=text))
        events = list(engine.execute({}, _PRIVATE))
        assert built[0].queries == []

        failed, error = _failed_step(events), _final_error(events)
        saved = next(step for step in _saved_steps(engine) if step["node_id"] == "step")
        for text_shown in (failed["error"], error["error"], saved["error"], saved["error_detail"]):
            assert _PRIVATE not in text_shown
        assert _PRIVATE not in json.dumps(failed)

        public = f"Step: {_PUBLIC[category]}"
        shown = detail if preview else public
        assert failed["error"] == shown
        assert error["error"] == shown
        assert error["user_facing"] is True
        # The saved step keeps both: the short reason any reader gets, and the detail for its author.
        assert saved["error"] == _PUBLIC[category]
        assert saved["error_detail"] == detail

    @pytest.mark.parametrize("text,line", [
        ("Hello\n{{ agent.query | summarise }}", 2),
        ("Hello\n{% if agent.query %}\n{{ agent.query | summarise }}\n{% endif %}", 3),
    ], ids=["compile-time", "taken-if"])
    def test_a_missing_filter_names_step_line_and_filter_in_preview(self, monkeypatch, text, line):
        engine, _built = _engine(monkeypatch)
        engine.show_prompt_detail = True
        step = _node(system_prompt=text)
        step.title = "Summarize"
        _with_graph(engine, step)
        events = list(engine.execute({}, "q"))
        detail = f"Summarize, prompt line {line}. Unknown filter 'summarise'."
        assert _failed_step(events)["error"] == detail
        assert _final_error(events)["error"] == detail
        # The stream never carries the short reason next to the detail.
        assert _PUBLIC["unknown_filter"] not in json.dumps(events, default=str)

    def test_preview_and_saved_detail_do_not_follow_a_key_shadowed_by_a_method(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A dotted dictionary method cannot identify a missing path in a same-named entry."""
        engine, _built = _engine(monkeypatch)
        engine.show_prompt_detail = True
        engine.state["items"] = {"foo": {}}
        _with_graph(engine, _node(system_prompt="{{ agent.items.foo.bar() }}"))
        events = list(engine.execute({}, "q"))
        saved = next(step for step in _saved_steps(engine) if step["node_id"] == "step")
        detail = "Step, prompt line 1. Undefined variable."
        assert _failed_step(events)["error"] == _final_error(events)["error"] == saved["error_detail"] == detail
        assert saved["error"] == _PUBLIC["undefined"]

    def test_a_chat_run_gets_the_short_summary(self, monkeypatch):
        engine, _built = _engine(monkeypatch)
        step = _node(system_prompt="Hello\n{{ agent.query | summarise }}")
        step.title = "Summarize"
        _with_graph(engine, step)
        events = list(engine.execute({}, "q"))
        public = f"Summarize: {_PUBLIC['unknown_filter']}"
        assert _failed_step(events)["error"] == public
        assert _final_error(events)["error"] == public
        streamed = json.dumps(events, default=str)
        assert "summarise" not in streamed
        assert "line" not in streamed.lower().replace("pipeline", "")

    @pytest.mark.parametrize("preview", [False, True], ids=["chat", "preview"])
    def test_a_loop_item_inherits_the_audience(self, monkeypatch, preview):
        engine, _built = _engine(monkeypatch)
        engine.show_prompt_detail = preview
        engine.graph = WorkflowGraph(
            workflow=Workflow(name="Loop"),
            nodes=[
                _plain("start", NodeType.START, "Start"),
                _plain("each", NodeType.LOOP, "Each", items="extracted.items"),
                _plain("end", NodeType.END, "End"),
                _plain(
                    "summarize", NodeType.AGENT, "Summarize", agent_type="classic", stream_to_user=False,
                    parent_id="each", system_prompt="{{ agent.query | summarise }}",
                ),
            ],
            edges=[
                WorkflowEdge(id="e1", workflow_id="wf", source="start", target="each"),
                WorkflowEdge(id="e2", workflow_id="wf", source="each", target="end"),
            ],
        )
        events = list(engine.execute({"extracted": {"items": [{"name": "a"}]}}, "q"))
        public = f"Summarize: {_PUBLIC['unknown_filter']}"
        detail = "Summarize, prompt line 1. Unknown filter 'summarise'."
        shown = detail if preview else public

        item_step = _failed_step(events, "summarize")
        assert item_step["parent_node_id"] == "each"
        assert item_step["error"] == shown
        item = next(e for e in events if e.get("type") == "workflow_loop_item" and e.get("status") == "failed")
        assert item["error"] == shown
        # The loop's own failure, and the output later steps read, carry the short reason in both audiences.
        assert _final_error(events)["error"] == f'Each: Loop "Each": item 1 of 1 failed: {public}'

        loop = next(step for step in _saved_steps(engine) if step["node_id"] == "each")
        assert loop["error"] == f'Loop "Each": item 1 of 1 failed: {public}'
        assert "error_detail" not in loop
        saved_item = loop["items"][0]
        assert saved_item["error"] == public
        assert saved_item["error_detail"] == detail
        assert saved_item["steps"][0]["error"] == _PUBLIC["unknown_filter"]
        assert saved_item["steps"][0]["error_detail"] == detail

    def test_the_saved_steps_read_back_with_the_short_reason_as_the_runs_error(self, monkeypatch):
        from docsgpt.api.user.workflow_runs.routes import _run_error

        engine, _built = _engine(monkeypatch)
        _with_graph(engine, _node(system_prompt="{{ agent[agent.query]() }}"))
        list(engine.execute({}, _PRIVATE))
        steps = _saved_steps(engine)
        # A step that did not fail saves no detail key at all.
        assert "error_detail" not in steps[0]
        # The saved JSON validates against the step schema it is read back with.
        assert [NodeExecutionLog.model_validate(step).model_dump(mode="json") for step in steps] == steps
        assert _run_error({"status": "failed", "steps": steps}) == _PUBLIC["undefined"]


class TestSavedPromptErrorDetail:
    """A saved prompt's detail describes that prompt's text, which someone who can open the workflow may not be
    allowed to read: the saved step names the prompt, and the Preview shows the detail only to a caller who may
    read it."""

    _PID = "22222222-2222-2222-2222-222222222222"
    _TEXT = "Hello\n{{ agent.query | summarise }}"
    _DETAIL = "Summarize, prompt line 2. Unknown filter 'summarise'."

    def _setup(self, monkeypatch, may_read):
        """A saved prompt that fails to render, and a stand-in for the prompt read check."""
        from contextlib import contextmanager

        monkeypatch.setattr(f"{_STREAM_PROCESSOR}.authorized_prompt_id", lambda p, *_a, **_k: p)
        monkeypatch.setattr(f"{_STREAM_PROCESSOR}.get_prompt", lambda p, *_a: {self._PID: self._TEXT}[p])
        calls: List[tuple] = []

        def _may_read(conn, request, prompt_id, user_id):
            calls.append((conn, request.decoded_token, prompt_id, user_id))
            if isinstance(may_read, Exception):
                raise may_read
            return may_read

        @contextmanager
        def _conn():
            yield "conn"

        monkeypatch.setattr("docsgpt.api.user.workflow_runs.access.may_read_prompt_text", _may_read)
        monkeypatch.setattr("docsgpt.storage.db.session.db_readonly", _conn)
        return calls

    def _step(self, **config) -> WorkflowNode:
        step = _node(system_prompt="inline", prompt_id=self._PID, **config)
        step.title = "Summarize"
        return step

    def test_the_saved_step_names_the_prompt_it_rendered(self, monkeypatch):
        calls = self._setup(monkeypatch, True)
        engine, _built = _engine(monkeypatch)
        _with_graph(engine, self._step())
        events = list(engine.execute({}, "q"))

        saved = next(step for step in _saved_steps(engine) if step["node_id"] == "step")
        assert saved["error"] == _PUBLIC["unknown_filter"]
        assert saved["error_detail"] == self._DETAIL
        assert saved["error_prompt_id"] == self._PID
        assert NodeExecutionLog.model_validate(saved).model_dump(mode="json") == saved
        # A chat run shows the short reason and never asks who may read the prompt.
        assert _failed_step(events)["error"] == f"Summarize: {_PUBLIC['unknown_filter']}"
        assert calls == []

    def test_an_inline_prompts_step_names_no_prompt(self, monkeypatch):
        engine, _built = _engine(monkeypatch)
        _with_graph(engine, _node(system_prompt=self._TEXT))
        list(engine.execute({}, "q"))
        saved = next(step for step in _saved_steps(engine) if step["node_id"] == "step")
        assert saved["error_detail"] == "Step, prompt line 2. Unknown filter 'summarise'."
        assert "error_prompt_id" not in saved

    @pytest.mark.parametrize("may_read,shows_detail", [
        (True, True), (False, False), (RuntimeError("db down"), False),
    ], ids=["may-read", "may-not", "check-failed"])
    def test_preview_shows_the_detail_only_to_a_caller_who_may_read_the_prompt(
        self, monkeypatch, may_read, shows_detail
    ):
        calls = self._setup(monkeypatch, may_read)
        engine, _built = _engine(monkeypatch)
        engine.show_prompt_detail = True
        _with_graph(engine, self._step())
        events = list(engine.execute({}, "q"))

        shown = self._DETAIL if shows_detail else f"Summarize: {_PUBLIC['unknown_filter']}"
        assert _failed_step(events)["error"] == shown
        assert _final_error(events)["error"] == shown
        if not shows_detail:
            assert "summarise" not in json.dumps(events, default=str)
        # Asked as the Preview's caller, about the prompt the step rendered.
        assert [call[1:] for call in calls] == [({"sub": "runner"}, self._PID, "runner")]
        assert calls[0][0] == "conn" or isinstance(may_read, Exception)

    @pytest.mark.parametrize("may_read", [True, False], ids=["may-read", "may-not"])
    def test_a_preview_loop_item_follows_the_same_rule(self, monkeypatch, may_read):
        self._setup(monkeypatch, may_read)
        engine, _built = _engine(monkeypatch)
        engine.show_prompt_detail = True
        engine.graph = WorkflowGraph(
            workflow=Workflow(name="Loop"),
            nodes=[
                _plain("start", NodeType.START, "Start"),
                _plain("each", NodeType.LOOP, "Each", items="extracted.items"),
                _plain("end", NodeType.END, "End"),
                _plain(
                    "summarize", NodeType.AGENT, "Summarize", agent_type="classic", stream_to_user=False,
                    parent_id="each", system_prompt="inline", prompt_id=self._PID,
                ),
            ],
            edges=[
                WorkflowEdge(id="e1", workflow_id="wf", source="start", target="each"),
                WorkflowEdge(id="e2", workflow_id="wf", source="each", target="end"),
            ],
        )
        events = list(engine.execute({"extracted": {"items": [{"name": "a"}]}}, "q"))

        shown = self._DETAIL if may_read else f"Summarize: {_PUBLIC['unknown_filter']}"
        assert _failed_step(events, "summarize")["error"] == shown
        item = next(e for e in events if e.get("type") == "workflow_loop_item" and e.get("status") == "failed")
        assert item["error"] == shown
        saved_item = next(step for step in _saved_steps(engine) if step["node_id"] == "each")["items"][0]
        assert saved_item["error_prompt_id"] == self._PID
        assert saved_item["steps"][0]["error_prompt_id"] == self._PID

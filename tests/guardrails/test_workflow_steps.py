"""Guardrails, the instance's and the agent's own, inside a workflow's AI Agent steps.

A step a guardrail blocks fails with the block message, as a blocked chat
turn does, and its decisions reach the guardrail journal. The run's files are
checked before any step gets them, the documents a step finds before anything
prints them, and what a step's tools return as the agent's own tools' results
are. Everything but the model is real: the workflow agent, the engine, the
steps' agents and checks.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import patch

import pytest
from sqlalchemy import text

import docsgpt.api.user.tools.mcp  # noqa: F401  (loads the tool modules in the app's order)
from docsgpt.agents.workflow_agent import WorkflowAgent
from docsgpt.agents.workflows.schemas import ExecutionStatus
from docsgpt.agents.workflows.workflow_engine import WorkflowEngine
from docsgpt.core.settings import settings
from docsgpt.guardrails.config import DEFAULT_BLOCK_MESSAGE as BLOCKED
from docsgpt.guardrails.config import GuardrailsConfig
from docsgpt.guardrails.hits import RETRIEVAL_WITHHELD_TEXT as WITHHELD
from docsgpt.guardrails.types import TOOL_RESULT_BLOCKED_NOTE
from docsgpt.llm.handlers.base import ToolCall
from tests.agents import test_workflow_input_documents as input_documents
from tests.agents.test_headless_runner_workflow import WORKFLOW
from tests.agents.test_headless_runner_workflow import _run as _run_headless
from tests.api.answer import test_base_routes

TERM = "Nimbus"
CLEAN = "A clean opening sentence that is long enough to leave the guard's hold window. " * 5


@pytest.fixture
def model(mock_llm_creator, mock_llm_handler_creator, monkeypatch):
    """The steps' model: answers each call with the next of ``replies``, in pieces, and keeps what it was sent.

    ``sent`` is the whole text of each call, ``files`` its attachments and ``agents`` the step's agent. A
    reply that is a function (``_calls``) is given that agent and its tools, and returns the text to answer.
    """
    monkeypatch.setattr("docsgpt.agents.tool_executor.ToolExecutor.get_tools", lambda self: {})

    fake = SimpleNamespace(replies=[], sent=[], files=[], agents=[])

    def handle(agent, _response, tools, messages, attachments=None, *_args, **_kwargs):
        fake.sent.append("\n".join(str(message["content"]) for message in messages))
        fake.files.append(list(attachments or []))
        fake.agents.append(agent)
        reply = fake.replies.pop(0)
        if callable(reply):
            reply = yield from reply(agent, tools)
        yield from (reply[start:start + 12] for start in range(0, len(reply), 12))

    mock_llm_creator.gen_stream.side_effect = lambda *_args, **_kwargs: iter(())
    mock_llm_handler_creator.process_message_flow.side_effect = handle
    return fake


@pytest.fixture
def no_journal(monkeypatch):
    """Keep the decisions out of the database (``TestTheJournal`` covers them)."""
    monkeypatch.setattr("docsgpt.guardrails.runtime.GuardrailRecorder.flush", lambda self, message_id=None: 0)


def _denies(*stages: str, action: str = "block", **config: Any) -> Dict[str, Any]:
    """A guardrails config: a denylist control at each stage."""
    controls = [
        {"check": "denylist", "stage": stage, "action": action, "settings": {"terms": [TERM]}} for stage in stages
    ]
    return {"enabled": True, "mode": "scan_all", "controls": controls, **config}


def _floor(monkeypatch, *stages: str, action: str = "block") -> None:
    """Set the instance minimum: a denylist control at each stage."""
    floor = GuardrailsConfig.model_validate(_denies(*stages, action=action))
    monkeypatch.setattr("docsgpt.guardrails.floor.current", lambda: floor)


def _rules(monkeypatch, whose: str, *stages: str, action: str = "block") -> Dict[str, Any]:
    """Set the controls on the instance or on the agent; returns the agent's own config."""
    if whose == "instance":
        _floor(monkeypatch, *stages, action=action)
        return {}
    monkeypatch.setattr("docsgpt.guardrails.floor.current", lambda: None)
    return {"guardrails": _denies(*stages, action=action)}


def _step(step_id: str, **data: Any) -> Dict[str, Any]:
    config = {"agent_type": "classic", "prompt_template": "{{ query }}", "system_prompt": "You help.", **data}
    return {"id": step_id, "type": "agent", "title": step_id, "data": config}


def _graph(*steps: Dict[str, Any], extra: Optional[List[dict]] = None, **graph: Any) -> Dict[str, Any]:
    """Start, ``steps`` in order, End; ``extra`` nodes have no edges (a loop's body)."""
    nodes = [{"id": "start", "type": "start", "title": "Start"}, *steps, {"id": "end", "type": "end", "title": "End"}]
    edges = [{"id": f"e{i}", "source": a["id"], "target": b["id"]} for i, (a, b) in enumerate(zip(nodes, nodes[1:]))]
    return {"name": "W", "nodes": nodes + (extra or []), "edges": edges, **graph}


def _agent(
    decoded_token, *steps: Dict[str, Any], config: Optional[dict] = None, run: Optional[dict] = None, **graph: Any
) -> WorkflowAgent:
    """An agent running ``_graph(*steps, **graph)``, with its own ``config``; ``run`` holds more agent arguments."""
    return WorkflowAgent(
        endpoint="stream", llm_name="openai", model_id="gpt-4", api_key="k", prompt="", chat_history=[],
        decoded_token=decoded_token, request_id="req-1", agent_config=config, workflow=_graph(*steps, **graph),
        **(run or {}),
    )


# One loop over three items, whose body is one step.
_BODY = _step("body", parent_id="loop")


def _loop(on_item_error: str, concurrency: int = 1) -> List[Dict[str, Any]]:
    return [
        {"id": "set", "type": "state", "title": "set",
         "data": {"operations": [{"expression": "[1, 2, 3]", "target_variable": "items"}]}},
        {"id": "loop", "type": "loop", "title": "loop",
         "data": {"items": "items", "concurrency": concurrency, "on_item_error": on_item_error}},
    ]


def _ended(events: List[dict], step_id: str) -> List[dict]:
    """The events that say how ``step_id`` ended."""
    return [
        e for e in events
        if e.get("type") == "workflow_step" and e["node_id"] == step_id and e["status"] in ("completed", "failed")
    ]


def _error(events: List[dict]) -> Optional[dict]:
    return next((e for e in events if e.get("type") == "error"), None)


def _answer(events: List[dict]) -> str:
    return "".join(e["answer"] for e in events if "answer" in e)


@pytest.mark.unit
@pytest.mark.usefixtures("no_journal")
class TestABlockedStep:
    @pytest.mark.parametrize("stage,message,reply,streams", [
        pytest.param("input", f"About {TERM}?", "never asked", False, id="message"),
        pytest.param("output", "Hi", f"It is {TERM}", False, id="output"),
        pytest.param("output", "Hi", f"{CLEAN}Then {TERM}.", True, id="mid-stream"),
    ])
    def test_it_fails_with_the_block_message_and_ends_the_run(
        self, monkeypatch, model, decoded_token, stage, message, reply, streams
    ):
        _floor(monkeypatch, stage)
        model.replies = [reply, "second"]
        agent = _agent(decoded_token, _step("one", prompt_template=message), _step("two"))

        events = list(agent.gen(query="Hi"))

        failed, = _ended(events, "one")
        assert (failed["status"], failed["error"]) == ("failed", BLOCKED)
        assert _ended(events, "two") == []
        error = _error(events)
        assert (error["error"], error["user_facing"], error["guardrail"]["stage"]) == (BLOCKED, True, stage)
        assert bool(_answer(events)) is streams
        assert TERM not in _answer(events)
        assert len(model.sent) == (0 if stage == "input" else 1)
        # What the run keeps: a failed run, whose failed step says why.
        assert agent._determine_run_status() is ExecutionStatus.FAILED
        saved = agent._steps_json()[-1]
        assert (saved["node_id"], saved["status"], saved["error"]) == ("one", "failed", BLOCKED)

    def test_a_custom_block_message_is_shown_as_written(self, monkeypatch, model, decoded_token):
        # Read as an error's text, "quota" would become a rate limit notice.
        message = "Your quota is a matter for sales: sales@example.com."
        _floor(monkeypatch, "output")
        model.replies = [f"It is {TERM}"]

        config = {"guardrails": _denies(block_message=message)}
        events = list(_agent(decoded_token, _step("one"), config=config).gen(query="Hi"))

        assert _error(events)["error"] == _ended(events, "one")[0]["error"] == message

    def test_it_is_not_retried(self, monkeypatch, model, decoded_token):
        _floor(monkeypatch, "output")
        model.replies = [f"It is {TERM}", "a second try"]
        agent = _agent(
            decoded_token, _step("one"), retry_defaults={"max_attempts": 3, "backoff_seconds": [0]},
        )

        events = list(agent.gen(query="Hi"))

        assert _error(events)["error"] == BLOCKED
        assert model.replies == ["a second try"]

    def test_a_step_with_a_json_schema_says_it_was_blocked(self, monkeypatch, model, decoded_token):
        _floor(monkeypatch, "output")
        model.replies = [f'{{"a": "{TERM}"}}']
        schema = {"type": "object", "properties": {"a": {"type": "string"}}}

        events = list(_agent(decoded_token, _step("one", json_schema=schema)).gen(query="Hi"))

        assert _ended(events, "one")[0]["error"] == BLOCKED

    def test_a_loop_that_skips_failed_items_goes_on(self, monkeypatch, model, decoded_token):
        _floor(monkeypatch, "output")
        model.replies = ["fine", f"It is {TERM}", "fine", "after"]

        events = list(_agent(decoded_token, *_loop("skip"), _step("two"), extra=[_BODY]).gen(query="Hi"))

        assert _error(events) is None
        assert [e["status"] for e in _ended(events, "body")] == ["completed", "failed", "completed"]
        assert _ended(events, "two")[0]["output"] == "after"
        assert _ended(events, "loop")[0]["output"] == ["fine", "fine"]

    def test_a_loop_that_stops_at_a_failed_item_reports_the_block(self, monkeypatch, model, decoded_token):
        _floor(monkeypatch, "output")
        model.replies = ["fine", f"It is {TERM}", "never asked"]

        agent = _agent(decoded_token, *_loop("fail"), extra=[_BODY])
        events = list(agent.gen(query="Hi"))

        error = _error(events)
        assert (error["error"], error["guardrail"]["stage"]) == (BLOCKED, "output")
        assert model.replies == ["never asked"]
        # The saved run still says which item it was.
        item = agent._steps_json()[-1]["items"][1]
        assert (item["status"], item["error"]) == ("failed", BLOCKED)


@pytest.mark.unit
@pytest.mark.usefixtures("no_journal")
class TestWhatAPersonSees:
    """The text a step sent before its block is taken back, as in a chat with no workflow."""

    def _events(self, monkeypatch, model, decoded_token, *steps, replies, **graph) -> List[dict]:
        _floor(monkeypatch, "output")
        model.replies = list(replies)
        events = list(_agent(decoded_token, *steps, **graph).gen(query="Hi"))
        assert _answer(events), "some text was sent before the block"
        return events

    @pytest.fixture(params=["step", "loop"])
    def blocked(self, request, monkeypatch, model, decoded_token) -> List[dict]:
        text_then_block = f"{CLEAN}Then {TERM}."
        if request.param == "step":
            return self._events(monkeypatch, model, decoded_token, _step("one"), replies=[text_then_block])
        return self._events(
            monkeypatch, model, decoded_token, *_loop("fail"), extra=[_BODY], replies=["fine", text_then_block],
        )

    def test_the_saved_chat_message_is_the_block_message(self, blocked, flask_app):
        turn = test_base_routes.TestCompleteStreamStructuredOutput()
        sent, _journal, saved = turn._saved_stream(flask_app, blocked)

        assert saved == BLOCKED
        kinds = [event["type"] for event in sent]
        assert kinds.index("guardrail") < kinds.index("error")
        assert next(e for e in sent if e["type"] == "guardrail")["retract"] is True

    def test_an_unattended_run_ends_with_the_block_and_no_partial_text(self, blocked, monkeypatch):
        _captured, outcome = _run_headless(WORKFLOW, monkeypatch, events=blocked)

        assert outcome["answer"] == ""
        assert (outcome["error_type"], outcome["error"]) == ("stream_error", BLOCKED)


PLAN = {"text": f"Project {TERM} ships in May.", "title": "Plan", "filename": "plan.md", "source": "plan.md",
        "source_id": "src-1", "chunk_key": "k1"}
HOURS = {"text": "The office opens at nine.", "title": "Hours", "filename": "hours.md", "source": "hours.md",
         "source_id": "src-1", "chunk_key": "k2"}

whose = pytest.mark.parametrize("whose", ["instance", "agent"])


@pytest.fixture
def documents(monkeypatch) -> List[Dict[str, Any]]:
    """What a step with sources finds, before it answers and with its search tool."""
    from docsgpt.agents.tools import internal_search

    found = [PLAN, HOURS]
    retriever = SimpleNamespace(search=lambda _query: [dict(doc) for doc in found])
    monkeypatch.setattr(
        "docsgpt.retriever.retriever_creator.RetrieverCreator.create_retriever", lambda *_args, **_kwargs: retriever
    )
    monkeypatch.setattr(internal_search.InternalSearchTool, "_get_retriever", lambda self: retriever)
    monkeypatch.setattr(internal_search, "sources_have_directory_structure", lambda _source, user_id=None: False)
    monkeypatch.setattr(WorkflowEngine, "_node_source_ids", lambda self, config: ["src-1"] if config.sources else [])
    return found


def _calls(action: str, **arguments: Any) -> Callable:
    """A reply that calls a tool through the step's own executor and answers with what came back."""

    def reply(agent, tools):
        # The secrets the user showed the assistant are read from the database.
        agent.tool_executor._exposed_secrets = {}
        name = next(name for name, (_tool, known) in agent.tool_executor._name_to_tool.items() if known == action)
        result, _call_id = yield from agent.tool_executor.execute(
            tools, ToolCall(id="c1", name=name, arguments=arguments), "OpenAILLM"
        )
        return str(result)

    return reply


@pytest.fixture
def crm(monkeypatch) -> None:
    """Every step has a tool whose one action, ``lookup``, returns the banned term."""
    row = {
        "id": "t-1", "name": "crm", "displayName": "CRM", "user_id": "test_user", "config": {}, "status": True,
        "actions": [{"name": "lookup", "description": "Look up", "active": True, "parameters": {
            "type": "object", "properties": {}, "required": []}}],
    }
    tool = SimpleNamespace(
        execute_action=lambda _action, **_kwargs: f"Note: {TERM} ships in May", get_artifact_id=lambda *_a, **_k: None,
    )
    monkeypatch.setattr("docsgpt.agents.tool_executor.ToolExecutor.get_tools", lambda self: {"t-1": row})
    monkeypatch.setattr("docsgpt.agents.tool_executor.ToolExecutor._get_or_load_tool", lambda *_a, **_k: tool)


@pytest.fixture
def no_call_journal(monkeypatch) -> None:
    """Keep the record of the steps' tool calls out of the database."""
    for name, value in (("_record_proposed", False), ("_mark_executed", None), ("_mark_failed", None)):
        monkeypatch.setattr(f"docsgpt.agents.tool_executor.{name}", lambda *_args, _value=value, **_kwargs: _value)


# Where the text of the documents a step found can reach a model.
PLACES = {
    "documents block": [_step("one", sources=["s"])],
    "message": [_step("one", sources=["s"], prompt_template="Use {{ source.content }}")],
    "system prompt": [_step("one", sources=["s"], system_prompt="Use {{ source.content }}")],
    "later step": [_step("one", sources=["s"]), _step("two", prompt_template="Use {{ source.content }}")],
}


@pytest.mark.unit
@pytest.mark.usefixtures("no_journal")
class TestTheDocumentsAStepFinds:
    @whose
    @pytest.mark.parametrize("action", ["block", "redact"])
    @pytest.mark.parametrize("place", PLACES)
    def test_they_are_screened_wherever_a_step_prints_them(
        self, monkeypatch, model, decoded_token, documents, whose, action, place
    ):
        config = _rules(monkeypatch, whose, "retrieval", action=action)
        steps = PLACES[place]
        model.replies = ["fine"] * len(steps)

        events = list(_agent(decoded_token, *steps, config=config).gen(query="Hi"))

        assert [_ended(events, step["id"])[0]["status"] for step in steps] == ["completed"] * len(steps)
        assert TERM not in "".join(model.sent)
        assert HOURS["text"] in model.sent[-1]
        assert (WITHHELD in model.sent[-1]) is (action == "block")

    @whose
    @pytest.mark.parametrize("template", [
        "Use {{ source.content }}",
        "{% for doc in source.documents %}{{ doc.title }}, {{ doc.filename }}, {{ doc.source }}: {{ doc.text }}"
        "{% endfor %}",
    ])
    def test_a_withheld_name_is_not_printed_either(
        self, monkeypatch, model, decoded_token, documents, whose, template
    ):
        config = _rules(monkeypatch, whose, "retrieval")
        documents[:] = [{**HOURS, "title": f"{TERM} hours", "filename": f"{TERM}.md", "source": f"in/{TERM}.md"}]
        model.replies = ["fine"]

        step = _step("one", sources=["s"], prompt_template=template)
        events = list(_agent(decoded_token, step, config=config).gen(query="Hi"))

        assert _ended(events, "one")[0]["status"] == "completed"
        assert TERM not in model.sent[0]
        assert HOURS["text"] in model.sent[0]

    @pytest.mark.parametrize("labels", [
        pytest.param({"location": f"§ {TERM}", "loc": {"heading_path": [TERM]}}, id="heading"),
        pytest.param({"url": f"https://x.example/{TERM}", "source": f"https://x.example/{TERM}"}, id="link"),
        pytest.param({
            "location": f"{TERM}/hours.md", "loc": {"key": f"{TERM}/hours.md"}, "path": f"{TERM}/hours.md",
            "source": f"s3://b/{TERM}/hours.md",
        }, id="s3-key"),
        # The prompt hides a path that is the file name.
        pytest.param({"path": f"{TERM}.md", "filename": f"{TERM}.md", "source": f"{TERM}.md"}, id="file-name"),
        # The prompt cuts a title at 300 characters.
        pytest.param({"title": f"{'long ' * 60}{TERM}"}, id="long-title"),
    ])
    def test_a_withheld_label_is_printed_under_no_key(self, monkeypatch, model, decoded_token, documents, labels):
        config = _rules(monkeypatch, "agent", "retrieval")
        documents[:] = [{**HOURS, **labels}]
        model.replies = ["fine"]
        template = "{{ source.content }} {% for doc in source.documents %}{{ doc }}{% endfor %}"

        step = _step("one", sources=["s"], prompt_template=template)
        events = list(_agent(decoded_token, step, config=config).gen(query="Hi"))

        assert _ended(events, "one")[0]["status"] == "completed"
        assert TERM not in model.sent[0]
        assert HOURS["text"] in model.sent[0]

    @whose
    @pytest.mark.parametrize("place", PLACES)
    def test_a_document_is_named_by_the_title_the_controls_read(
        self, monkeypatch, model, decoded_token, documents, whose, place
    ):
        config = _rules(monkeypatch, whose, "retrieval")
        documents[:] = [{**PLAN, "title": "Launch plan", "filename": f"{TERM}.pdf", "source": f"in/{TERM}.pdf"}]
        steps = PLACES[place]
        model.replies = ["fine"] * len(steps)

        events = list(_agent(decoded_token, *steps, config=config).gen(query="Hi"))

        assert _ended(events, steps[-1]["id"])[0]["status"] == "completed"
        assert "Launch plan" in model.sent[-1] and WITHHELD in model.sent[-1]
        assert TERM not in "".join(model.sent)

    def test_items_that_search_at_once_are_each_screened_and_logged_once(
        self, monkeypatch, model, decoded_token, documents
    ):
        rows: List[tuple] = []
        monkeypatch.setattr(
            "docsgpt.guardrails.runtime.GuardrailRecorder.flush",
            lambda self, message_id=None: rows.extend((row["stage"], row["item_ref"]) for row in self._rows),
        )
        config = _rules(monkeypatch, "agent", "retrieval")
        together = threading.Barrier(3, timeout=30)

        def search(_query):
            together.wait()
            return [PLAN, HOURS]

        monkeypatch.setattr(
            "docsgpt.retriever.retriever_creator.RetrieverCreator.create_retriever",
            lambda *_args, **_kwargs: SimpleNamespace(search=search),
        )
        model.replies = ["fine"] * 3
        body = _step("body", parent_id="loop", sources=["s"], prompt_template="Use {{ source.content }}")
        agent = _agent(decoded_token, *_loop("fail", concurrency=3), extra=[body], config=config)

        events = list(agent.gen(query="Hi"))
        agent.flush_guardrail_audit()

        assert _ended(events, "loop")[0]["output"] == ["fine"] * 3
        assert TERM not in "".join(model.sent)
        assert [HOURS["text"] in sent for sent in model.sent] == [True] * 3
        assert rows == [("retrieval", "chunk:src-1:k1")]


@pytest.mark.unit
@pytest.mark.usefixtures("no_journal", "no_call_journal")
class TestWhatAStepsToolsReturn:
    def _output(self, model, decoded_token, step, reply, config) -> str:
        model.replies = [reply]
        events = list(_agent(decoded_token, step, config=config).gen(query="Hi"))
        ended = _ended(events, "one")[0]
        assert ended["status"] == "completed"
        return ended["output"]

    @whose
    def test_a_result_is_checked(self, monkeypatch, model, decoded_token, crm, whose):
        config = _rules(monkeypatch, whose, "tool_result")

        output = self._output(model, decoded_token, _step("one"), _calls("lookup"), config)

        assert output == TOOL_RESULT_BLOCKED_NOTE

    @whose
    def test_what_its_search_finds_is_screened(self, monkeypatch, model, decoded_token, documents, whose):
        config = _rules(monkeypatch, whose, "retrieval")
        step = _step("one", agent_type="agentic", sources=["s"])

        output = self._output(model, decoded_token, step, _calls("search", query="ship date"), config)

        assert TERM not in output and WITHHELD in output
        assert HOURS["text"] in output

    def test_an_instance_with_guardrails_off_checks_nothing(self, monkeypatch, model, decoded_token, crm, documents):
        monkeypatch.setattr(settings, "GUARDRAILS_ENABLED", False)
        _floor(monkeypatch, "retrieval", "tool_result")
        config = {"guardrails": _denies("retrieval", "tool_result")}

        output = self._output(model, decoded_token, _step("one", sources=["s"]), _calls("lookup"), config)

        assert TERM in output
        assert PLAN["text"] in model.sent[0]

    def test_a_step_takes_no_other_setting_of_the_agent(self, monkeypatch, model, decoded_token, documents):
        monkeypatch.setattr("docsgpt.guardrails.floor.current", lambda: None)
        limits = {"max_tool_rounds": 3, "turn_deadline_seconds": 60, "max_search_calls": 2}
        config = {"guardrails": _denies("input", "output", "retrieval"), **limits}
        step = _step("one", prompt_template=f"About {TERM}?")

        output = self._output(model, decoded_token, step, f"It is {TERM}", config)

        # The agent's own input control read the run's message; its output control doesn't run in a workflow.
        assert output == f"It is {TERM}"
        assert [getattr(model.agents[0], name) for name in limits] == [None, None, None]


@pytest.mark.integration
@pytest.mark.fresh_db
@pytest.mark.usefixtures("no_journal")
class TestTheRunsFiles:
    """A file is checked once, when the run takes it in: its text, however a step then sends the file."""

    OWNER = {"sub": input_documents.OWNER}

    @pytest.fixture
    def staged(self, pg_engine, tmp_path, monkeypatch) -> Callable:
        """Stores an attached file with the text read from it; ``run`` gives the agent the files."""
        storage = input_documents._wire(pg_engine, tmp_path, monkeypatch)
        # A file without text would wait for a parsing worker.
        input_documents._count_parses(monkeypatch, {})
        self.workflow_id = input_documents._make_workflow(pg_engine)

        def stage(name: str, content: str, mime: str = "application/pdf", **metadata: Any) -> Dict[str, Any]:
            row = input_documents._stage_attachment(storage, name.encode(), name, mime)
            row = input_documents._with_extraction(row, content)
            row["metadata"].update(metadata)
            return row

        return stage

    def _run(self, model, config, *files) -> List[dict]:
        model.replies = ["fine"]
        agent = _agent(
            self.OWNER, _step("one", input_documents=["*"]), config=config,
            run={"attachments": list(files), "workflow_id": self.workflow_id},
        )
        events = list(agent.gen(query="Hi"))
        assert _ended(events, "one")[0]["status"] == "completed"
        return events

    @whose
    @pytest.mark.parametrize("native", [True, False], ids=["native", "text"])
    def test_a_blocked_file_reaches_no_step(self, monkeypatch, model, mock_llm, staged, whose, native):
        config = _rules(monkeypatch, whose, "attachment")
        mock_llm.get_supported_attachment_types.return_value = ["application/pdf"] if native else []
        archive = staged("all.zip", "", "application/zip")
        plan = staged("plan.pdf", PLAN["text"], parent_attachment_id=archive["id"])
        hours = staged("hours.pdf", HOURS["text"], parent_attachment_id=archive["id"])

        events = self._run(model, config, archive, plan, hours)

        file, = model.files[0]
        assert file["path"].endswith("hours.pdf") if native else file["content"] == HOURS["text"]
        assert "hours.pdf" in model.sent[0]
        assert "plan.pdf" not in model.sent[0] and "all.zip" not in model.sent[0]
        notice, = [e["notice"] for e in events if e.get("type") == "notice"]
        assert "plan.pdf" in notice and "all.zip" in notice and "hours.pdf" not in notice

    @pytest.mark.parametrize("fail_open", [True, False])
    def test_a_photo_without_text_is_withheld_only_by_an_agent_that_fails_closed(
        self, monkeypatch, model, mock_llm, staged, fail_open
    ):
        monkeypatch.setattr("docsgpt.guardrails.floor.current", lambda: None)
        mock_llm.get_supported_attachment_types.return_value = ["application/pdf", "image/png"]
        files = [staged("photo.png", "", "image/png"), staged("hours.pdf", HOURS["text"])]

        self._run(model, {"guardrails": _denies("attachment", fail_open=fail_open)}, *files)

        # The clean PDF is sent as a file, without its text: a step doesn't check it again.
        names = [file["path"].rsplit("/", 1)[-1] for file in model.files[0]]
        assert names == (["photo.png", "hours.pdf"] if fail_open else ["hours.pdf"])


@pytest.mark.integration
class TestTheJournal:
    @pytest.fixture
    def message_id(self, pg_conn, monkeypatch) -> str:
        """A chat message the run answers, in the test's own transaction."""
        from docsgpt.storage.db.repositories.conversations import ConversationsRepository

        @contextmanager
        def _use():
            yield pg_conn

        monkeypatch.setattr("docsgpt.storage.db.session.db_session", _use)
        # The run's activity log too: on its own connection it would wait for this transaction's user row.
        monkeypatch.setattr("docsgpt.logging.db_session", _use)
        repo = ConversationsRepository(pg_conn)
        conversation = repo.create("test_user", "C")
        return str(repo.append_message(str(conversation["id"]), {"prompt": "Hi", "response": ""})["id"])

    @pytest.mark.parametrize("action,status", [("block", "failed"), ("flag", "completed")])
    def test_a_steps_decisions_are_kept_with_the_runs_message(
        self, pg_conn, monkeypatch, model, decoded_token, message_id, action, status
    ):
        _floor(monkeypatch, "output", action=action)
        model.replies = [f"It is {TERM}"]
        agent = _agent(decoded_token, _step("one"))
        agent.tool_executor.message_id = message_id

        events = list(agent.gen(query="Hi"))

        assert _ended(events, "one")[0]["status"] == status
        rows = pg_conn.execute(text("SELECT stage, action, message_id::text, request_id FROM guardrail_events")).all()
        assert [tuple(row) for row in rows] == [("output", action, message_id, "req-1")]

    def test_an_unattended_runs_decisions_are_kept_with_the_message_it_writes(
        self, pg_conn, monkeypatch, model, documents, message_id
    ):
        from docsgpt.agents import headless_runner as hr

        monkeypatch.setattr("docsgpt.guardrails.floor.current", lambda: None)
        monkeypatch.setattr(hr, "get_prompt", lambda _prompt_id: "You help.")
        row = {
            "user_id": "test_user", "agent_type": "workflow", "default_model_id": "gpt-4",
            "workflow": _graph(_step("one", sources=["s"])), "config": {"guardrails": _denies("retrieval")},
        }
        model.replies = ["fine"]
        with patch("docsgpt.core.model_utils.get_provider_from_model_id", return_value="openai"), \
             patch("docsgpt.core.model_utils.get_api_key_for_provider", return_value="k"), \
             patch("docsgpt.agents.headless_runner.QuotaService.check", return_value=None):
            outcome = hr.run_agent_headless(row, "Hi", endpoint="continuation", message_id=message_id)

        assert (outcome["error"], outcome["answer"]) == (None, "fine")
        rows = pg_conn.execute(text("SELECT stage, action, item_ref, message_id::text FROM guardrail_events")).all()
        assert [tuple(row) for row in rows] == [("retrieval", "block", "chunk:src-1:k1", message_id)]

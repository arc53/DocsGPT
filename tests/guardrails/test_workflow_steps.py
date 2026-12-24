"""The instance's guardrails inside a workflow's AI Agent steps.

A step a guardrail blocks fails with the block message, as a blocked chat
turn does, and its decisions reach the guardrail journal. Everything but the
model is real: the workflow agent, the engine, the steps' agents and checks.
"""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from sqlalchemy import text

import docsgpt.api.user.tools.mcp  # noqa: F401  (loads the tool modules in the app's order)
from docsgpt.agents.workflow_agent import WorkflowAgent
from docsgpt.agents.workflows.schemas import ExecutionStatus
from docsgpt.guardrails.config import DEFAULT_BLOCK_MESSAGE as BLOCKED
from docsgpt.guardrails.config import GuardrailsConfig
from tests.agents.test_headless_runner_workflow import WORKFLOW
from tests.agents.test_headless_runner_workflow import _run as _run_headless
from tests.api.answer import test_base_routes

TERM = "Nimbus"
CLEAN = "A clean opening sentence that is long enough to leave the guard's hold window. " * 5


@pytest.fixture
def model(mock_llm_creator, mock_llm_handler_creator, monkeypatch):
    """The steps' model: answers each call with the next of ``replies``, in pieces, and keeps what it was sent."""
    monkeypatch.setattr("docsgpt.agents.tool_executor.ToolExecutor.get_tools", lambda self: {})

    fake = SimpleNamespace(replies=[], sent=[])

    def handle(_agent, _response, _tools, messages, *_args, **_kwargs):
        fake.sent.append(messages[-1]["content"])
        reply = fake.replies.pop(0)
        yield from (reply[start:start + 12] for start in range(0, len(reply), 12))

    mock_llm_creator.gen_stream.side_effect = lambda *_args, **_kwargs: iter(())
    mock_llm_handler_creator.process_message_flow.side_effect = handle
    return fake


@pytest.fixture
def no_journal(monkeypatch):
    """Keep the decisions out of the database (``TestTheJournal`` covers them)."""
    monkeypatch.setattr("docsgpt.guardrails.runtime.GuardrailRecorder.flush", lambda self, message_id=None: 0)


def _floor(monkeypatch, *stages: str, action: str = "block") -> None:
    """Set the instance minimum: a denylist control at each stage."""
    floor = GuardrailsConfig.model_validate({
        "enabled": True,
        "mode": "scan_all",
        "controls": [
            {"check": "denylist", "stage": stage, "action": action, "settings": {"terms": [TERM]}}
            for stage in stages
        ],
    })
    monkeypatch.setattr("docsgpt.guardrails.floor.current", lambda: floor)


def _step(step_id: str, **data: Any) -> Dict[str, Any]:
    config = {"agent_type": "classic", "prompt_template": "{{ query }}", "system_prompt": "You help.", **data}
    return {"id": step_id, "type": "agent", "title": step_id, "data": config}


def _agent(decoded_token, *steps: Dict[str, Any], extra: Optional[List[dict]] = None, **graph: Any) -> WorkflowAgent:
    """An agent running Start, ``steps`` in order, End; ``extra`` nodes have no edges (a loop's body)."""
    nodes = [{"id": "start", "type": "start", "title": "Start"}, *steps, {"id": "end", "type": "end", "title": "End"}]
    edges = [{"id": f"e{i}", "source": a["id"], "target": b["id"]} for i, (a, b) in enumerate(zip(nodes, nodes[1:]))]
    return WorkflowAgent(
        endpoint="stream", llm_name="openai", model_id="gpt-4", api_key="k", prompt="", chat_history=[],
        decoded_token=decoded_token, request_id="req-1",
        workflow={"name": "W", "nodes": nodes + (extra or []), "edges": edges, **graph},
    )


# One loop over three items, whose body is one step.
_BODY = _step("body", parent_id="loop")


def _loop(on_item_error: str) -> List[Dict[str, Any]]:
    return [
        {"id": "set", "type": "state", "title": "set",
         "data": {"operations": [{"expression": "[1, 2, 3]", "target_variable": "items"}]}},
        {"id": "loop", "type": "loop", "title": "loop",
         "data": {"items": "items", "concurrency": 1, "on_item_error": on_item_error}},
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
        config = GuardrailsConfig.model_validate({
            "enabled": True, "mode": "scan_all", "block_message": message,
            "controls": [{"check": "denylist", "stage": "output", "action": "block", "settings": {"terms": [TERM]}}],
        })
        monkeypatch.setattr("docsgpt.agents.base.resolve_guardrails_config", lambda _raw: config)
        model.replies = [f"It is {TERM}"]

        events = list(_agent(decoded_token, _step("one")).gen(query="Hi"))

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

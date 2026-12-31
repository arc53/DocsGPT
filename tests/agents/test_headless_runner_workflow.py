"""``run_agent_headless`` must bind a workflow agent to its workflow.

Regression (prod 2026-08-06): the streaming path passes ``workflow_id`` /
``workflow_owner`` into ``AgentCreator.create_agent`` (see
``StreamProcessor``), but the headless path never did. A schedule or webhook
bound to a workflow agent therefore built ``WorkflowAgent(workflow_id=None)``,
``_load_workflow_graph()`` returned ``None``, and the agent's whole run was a
single ``{"type": "error", "error": "Failed to load workflow configuration."}``
— which the runner then dropped, so the schedule recorded ``success`` with no
output for as long as the schedule existed.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock, patch

import pytest


def _run(
    agent_config: dict,
    monkeypatch: pytest.MonkeyPatch,
    events: list[dict] | None = None,
    run_usage: dict | None = None,
    setup: Callable[[MagicMock], None] | None = None,
    **run_options: Any,
) -> tuple[dict, dict]:
    """Drive ``run_agent_headless`` and capture the agent-factory kwargs; ``setup`` gets the agent to shape."""
    from docsgpt.agents import headless_runner as hr

    agent = MagicMock(name="agent")
    agent.gen.return_value = iter(events if events is not None else [{"answer": "ok"}])
    agent.llm.token_usage = {"prompt_tokens": 1, "generated_tokens": 1}
    if run_usage is not None:
        agent.token_usage = run_usage
    if setup is not None:
        setup(agent)

    captured = {}

    def _create_agent(cls, agent_type, **kwargs):
        captured["agent_type"] = agent_type
        captured.update(kwargs)
        return agent

    retriever = MagicMock(name="retriever")
    retriever.search.return_value = []

    tool_executor = MagicMock(name="tool_executor")
    tool_executor.headless_denials = []

    monkeypatch.setattr(hr, "get_prompt", lambda _pid: "system prompt")
    monkeypatch.setattr(
        hr.RetrieverCreator, "create_retriever",
        classmethod(lambda cls, *a, **kw: retriever),
    )
    monkeypatch.setattr(hr, "ToolExecutor", lambda *a, **kw: tool_executor)
    monkeypatch.setattr(
        hr.AgentCreator, "create_agent", classmethod(_create_agent),
    )

    with patch("docsgpt.core.model_utils.validate_model_id", return_value=True), \
         patch("docsgpt.core.model_utils.get_default_model_id", return_value="m"), \
         patch(
             "docsgpt.core.model_utils.get_provider_from_model_id",
             return_value="openai",
         ), \
         patch("docsgpt.core.model_utils.get_api_key_for_provider", return_value="k"), \
         patch("docsgpt.utils.calculate_doc_token_budget", return_value=1000):
        outcome = hr.run_agent_headless(agent_config, "do the thing", **run_options)
    return captured, outcome


@pytest.mark.unit
class TestHeadlessWorkflowBinding:
    def test_workflow_agent_receives_workflow_id_and_owner(self, monkeypatch):
        """The PG ``agents.workflow_id`` column must reach the agent."""
        captured, _ = _run(
            {
                "user_id": "u1",
                "id": "agent-1",
                "agent_type": "workflow",
                "workflow_id": "0f0c4b9e-1111-2222-3333-444455556666",
                "default_model_id": "m",
            },
            monkeypatch,
        )

        assert captured["agent_type"] == "workflow"
        assert captured["workflow_id"] == "0f0c4b9e-1111-2222-3333-444455556666"
        # Without an owner the repository lookup is unscoped and returns nothing.
        assert captured["workflow_owner"] == "u1"

    def test_legacy_workflow_key_also_binds(self, monkeypatch):
        """Legacy Mongo shape stored the reference under ``workflow``."""
        captured, _ = _run(
            {
                "user_id": "u1",
                "id": "agent-1",
                "agent_type": "workflow",
                "workflow": "wf-legacy-ref",
                "default_model_id": "m",
            },
            monkeypatch,
        )

        assert captured["workflow_id"] == "wf-legacy-ref"
        assert captured["workflow_owner"] == "u1"

    def test_embedded_graph_is_passed_as_workflow(self, monkeypatch):
        """An inline graph goes to ``workflow=``, not stringified into an id."""
        graph = {"name": "inline", "nodes": [], "edges": []}
        captured, _ = _run(
            {
                "user_id": "u1",
                "id": "agent-1",
                "agent_type": "workflow",
                "workflow": graph,
                "default_model_id": "m",
            },
            monkeypatch,
        )

        assert captured["workflow"] == graph
        assert "workflow_id" not in captured
        assert captured["workflow_owner"] == "u1"

    def test_non_workflow_agent_gets_no_workflow_kwargs(self, monkeypatch):
        """``ClassicAgent`` has no such kwargs; passing them would TypeError."""
        captured, _ = _run(
            {
                "user_id": "u1",
                "id": "agent-1",
                "agent_type": "classic",
                "workflow_id": "should-be-ignored",
                "default_model_id": "m",
            },
            monkeypatch,
        )

        assert "workflow_id" not in captured
        assert "workflow" not in captured
        assert "workflow_owner" not in captured

    def test_workflow_steps_are_counted_as_work(self, monkeypatch):
        """Completed nodes are the workflow's proof of work.

        A workflow's tool calls never reach the caller as ``tool_calls``
        events (the engine keeps them in its execution log), and a node that
        only calls tools streams nothing. Without a step count, a
        side-effecting workflow looks identical to one that did nothing at all.
        """
        _, outcome = _run(
            {
                "user_id": "u1",
                "id": "agent-1",
                "agent_type": "workflow",
                "workflow_id": "wf-1",
                "default_model_id": "m",
            },
            monkeypatch,
            events=[
                {"type": "workflow_step", "node_id": "n1", "status": "running"},
                {"type": "workflow_step", "node_id": "n1", "status": "completed"},
                {"type": "workflow_step", "node_id": "n2", "status": "completed"},
            ],
        )

        assert outcome["steps_completed"] == 2
        assert outcome["error_type"] is None

    def test_failed_steps_are_not_counted(self, monkeypatch):
        _, outcome = _run(
            {
                "user_id": "u1",
                "id": "agent-1",
                "agent_type": "workflow",
                "workflow_id": "wf-1",
                "default_model_id": "m",
            },
            monkeypatch,
            events=[
                {"type": "workflow_step", "node_id": "n1", "status": "failed"},
                {"type": "error", "error": "Node http_1: connection refused"},
            ],
        )

        assert outcome["steps_completed"] == 0
        assert outcome["error_type"] == "stream_error"


WORKFLOW = {"user_id": "u1", "id": "agent-1", "agent_type": "workflow", "workflow_id": "wf-1", "default_model_id": "m"}


@pytest.mark.unit
@pytest.mark.parametrize("trigger", ["app", "api", "webhook", "schedule"])
def test_agent_resume_keeps_the_agent_model_account(monkeypatch: pytest.MonkeyPatch, trigger: str) -> None:
    """A shared agent's owner supplies its model even when a different person pays or answers."""
    resume = {"run_user_id": "u2", "checkpoint": {"trigger": trigger, "model_id": "original", "model_user_id": "u1"}}
    captured, _ = _run(WORKFLOW, monkeypatch, payer="u2", workflow_resume=resume)
    assert captured["model_id"] == "original"
    assert captured["model_user_id"] == captured["workflow_owner"] == "u1"
    assert captured["decoded_token"] == {"sub": "u1"}


@pytest.mark.unit
def test_legacy_checkpoint_uses_graph_owner_and_ignores_input_owners(monkeypatch: pytest.MonkeyPatch) -> None:
    """An old checkpoint carries no model scope. Neither the answer nor the graph can provide one."""
    supplied = {"model_user_id": "u3"}
    resume = {
        "run_user_id": "u2",
        "checkpoint": {"trigger": "app", "model_id": "original", "state": supplied},
        "output": supplied,
    }
    config = {**WORKFLOW, "id": None, "workflow": supplied, "model_user_id": "u3"}
    captured, _ = _run(config, monkeypatch, model_id_override="original", workflow_resume=resume)
    assert captured["model_id"] == "original"
    assert captured["model_user_id"] == captured["workflow_owner"] == "u1"


@pytest.mark.unit
def test_resume_cannot_replace_a_missing_selection_with_a_new_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """A checkpoint that recorded a model account needs its original model id too."""
    from docsgpt.llm.llm_creator import ModelNotAvailableError

    resume = {"run_user_id": "u2", "checkpoint": {"trigger": "app", "model_user_id": "u1", "model_id": None}}
    with pytest.raises(ModelNotAvailableError):
        _run(WORKFLOW, monkeypatch, workflow_resume=resume)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("agent_id", "trigger", "team_id", "saved_scope"),
    [
        ("agent-1", "app", None, "u2"),
        (None, "api", None, "u2"),
        (None, "app", None, "u3"),
        (None, "app", "0f0c4b9e-1111-2222-3333-444455556666", "u2"),
    ],
    ids=["shared-agent", "api", "unrelated-account", "personal-model-in-team"],
)
def test_resume_rejects_an_unauthorized_model_account(
    monkeypatch: pytest.MonkeyPatch, agent_id: str | None, trigger: str, team_id: str | None, saved_scope: str
) -> None:
    """A mismatched saved scope must fail even when the same model id is available elsewhere."""
    from docsgpt.llm.llm_creator import ModelNotAvailableError

    resume = {"run_user_id": "u2", "checkpoint": {"trigger": trigger, "model_id": "m", "model_user_id": saved_scope}}
    with pytest.raises(ModelNotAvailableError) as refused:
        _run({**WORKFLOW, "id": agent_id}, monkeypatch, workflow_resume=resume, team_id=team_id)
    assert refused.value.model_id == "m"


def _moved_before_asking(error_event: dict):
    """The events of a workflow whose Ask a Person step found its agent moved, and the reason its agent keeps."""
    from docsgpt.person_requests.resume import AGENT_MOVED_BEFORE_ASKING, REQUEST_CANCELLED

    ended = {"failed_reason": REQUEST_CANCELLED, "error": AGENT_MOVED_BEFORE_ASKING}

    def _wrap(agent):
        def _events():
            yield {"type": "workflow_step", "node_id": "n1", "status": "completed"}
            # The agent sets its reason before the engine reports the step's error.
            agent._ended_reason = ended
            yield error_event

        agent.gen.return_value = _events()

    return _wrap


@pytest.mark.unit
class TestHeadlessWorkflowEndedReason:
    def test_a_step_that_found_its_agent_moved_ends_as_a_cancel(self, monkeypatch):
        from docsgpt.person_requests.resume import AGENT_MOVED_BEFORE_ASKING

        _, outcome = _run(
            WORKFLOW, monkeypatch,
            setup=_moved_before_asking({"type": "error", "error": f"Approve refund: {AGENT_MOVED_BEFORE_ASKING}"}),
        )

        assert outcome["error_type"] == "request_cancelled"
        assert outcome["error"] == AGENT_MOVED_BEFORE_ASKING

    def test_a_guardrail_block_stays_the_block(self, monkeypatch):
        _, outcome = _run(
            WORKFLOW, monkeypatch,
            setup=_moved_before_asking({"type": "error", "error": "Blocked.", "guardrail": True}),
        )

        assert outcome["error_type"] == "stream_error"
        assert outcome["error"] == "Blocked."

    def test_a_limit_stop_stays_the_limit_stop(self, monkeypatch):
        from docsgpt.agents import headless_runner as hr

        class _Stop(Exception):
            error_type = "budget_exceeded"

        monkeypatch.setattr(hr, "limits_stop", lambda: _Stop("Out of budget."))
        _, outcome = _run(
            WORKFLOW, monkeypatch, setup=_moved_before_asking({"type": "error", "error": "Approve refund: moved"}),
        )

        assert outcome["error_type"] == "budget_exceeded"
        assert outcome["error"] == "Out of budget."

    def test_an_agent_without_a_reason_still_reports_a_stream_error(self, monkeypatch):
        def _no_reason(agent):
            agent._ended_reason = None
            agent.gen.return_value = iter([{"type": "error", "error": "Node http_1: connection refused"}])

        _, outcome = _run(WORKFLOW, monkeypatch, setup=_no_reason)

        assert outcome["error_type"] == "stream_error"
        assert outcome["error"] == "Node http_1: connection refused"


@pytest.mark.unit
class TestHeadlessWorkflowTokenUsage:
    def test_a_workflow_reports_its_nodes_tokens(self, monkeypatch):
        """Its node agents own their LLMs; the workflow agent's total sums them."""
        _, outcome = _run(
            {"user_id": "u1", "id": "agent-1", "agent_type": "workflow", "workflow_id": "wf-1",
             "default_model_id": "m"},
            monkeypatch,
            run_usage={"prompt_tokens": 200, "generated_tokens": 50},
        )

        assert (outcome["prompt_tokens"], outcome["generated_tokens"]) == (200, 50)

    def test_a_classic_agent_still_reports_its_llms_tokens(self, monkeypatch):
        _, outcome = _run(
            {"user_id": "u1", "id": "agent-1", "agent_type": "classic", "default_model_id": "m"},
            monkeypatch,
            run_usage={"prompt_tokens": 200, "generated_tokens": 50},
        )

        assert (outcome["prompt_tokens"], outcome["generated_tokens"]) == (1, 1)

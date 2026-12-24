"""A workflow with an Ask a Person step, run for real against ``pg_conn``: shared by the pause and resume tests.

Every module that opens its own transaction is pointed at the test's
connection, and events and notifications are recorded instead of sent.
Only the model is never called: the graph has no agent step.
"""

from __future__ import annotations

import copy
import importlib.util
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import patch

from docsgpt.storage.db.repositories.workflows import WorkflowsRepository

OWNER = "u-owner"

#: Start → Set amount → Ask (approve / reject / no answer) → three ends.
GRAPH: dict = {
    "name": "Refunds",
    "nodes": [
        {"id": "start", "type": "start", "title": "Start", "data": {}},
        {
            "id": "set",
            "type": "state",
            "title": "Set amount",
            "data": {"operations": [{"expression": "640", "target_variable": "amount"}]},
        },
        {
            "id": "ask",
            "type": "ask_person",
            "title": "Approve refund",
            "data": {
                "message": "Refund {{ agent.amount }} to Halvorsen.",
                "answers": [
                    {"label": "Approve", "sourceHandle": "approve"},
                    {"label": "Reject", "sourceHandle": "reject"},
                ],
                "fields": [{"key": "note", "label": "Note", "type": "text", "default": "Amount {{ agent.amount }}"}],
                "wait": "1d",
                "output_variable": "review",
            },
        },
        {
            "id": "ok",
            "type": "end",
            "title": "Done",
            "data": {"output_template": "Refunded after {{ agent.review.answer }} by {{ agent.review.by }}."},
        },
        {"id": "no", "type": "end", "title": "Rejected", "data": {"output_template": "Not refunded."}},
        {"id": "late", "type": "end", "title": "Late", "data": {"output_template": "Nobody answered."}},
    ],
    "edges": [
        {"id": "e1", "source": "start", "target": "set"},
        {"id": "e2", "source": "set", "target": "ask"},
        {"id": "e3", "source": "ask", "target": "ok", "sourceHandle": "approve"},
        {"id": "e4", "source": "ask", "target": "no", "sourceHandle": "reject"},
        {"id": "e5", "source": "ask", "target": "late", "sourceHandle": "no_answer"},
    ],
}


def graph(*, no_answer: bool = True, second_ask: bool = False) -> dict:
    """The test graph; without the No answer edge, or with a second Ask a Person after Approve."""
    built = copy.deepcopy(GRAPH)
    if not no_answer:
        built["edges"] = [e for e in built["edges"] if e.get("sourceHandle") != "no_answer"]
    if second_ask:
        ask2 = copy.deepcopy(next(n for n in built["nodes"] if n["id"] == "ask"))
        ask2.update({"id": "ask2", "title": "Second look"})
        ask2["data"] = {**ask2["data"], "output_variable": "second"}
        built["nodes"].append(ask2)
        built["edges"] = [e for e in built["edges"] if e["id"] != "e3"] + [
            {"id": "e6", "source": "ask", "target": "ask2", "sourceHandle": "approve"},
            {"id": "e7", "source": "ask2", "target": "ok", "sourceHandle": "approve"},
            {"id": "e8", "source": "ask2", "target": "no", "sourceHandle": "reject"},
        ]
    return built


def saved_workflow(conn, owner: str = OWNER) -> str:
    """A saved workflow of ``owner``; the run row hangs off it."""
    return str(WorkflowsRepository(conn).create(owner, "Refunds")["id"])


@contextmanager
def routed(conn, sent: Optional[dict] = None):
    """Point every transaction the pause and resume open at ``conn``; record events and notifications."""
    sent = sent if sent is not None else {}
    sent.setdefault("events", [])
    sent.setdefault("notes", [])

    @contextmanager
    def _conn():
        yield conn

    def _event(user, kind, payload=None, scope=None, **_kw):
        sent["events"].append((user, kind, payload))

    def _note(**kw):
        sent["notes"].append(kw)

    targets = [
        "docsgpt.agents.workflow_agent.db_session",
        "docsgpt.agents.workflow_agent.db_readonly",
        "docsgpt.person_requests.service.db_session",
        "docsgpt.person_requests.notices.db_readonly",
        "docsgpt.person_requests.chat.db_readonly",
        "docsgpt.person_requests.resume.db_session",
        "docsgpt.person_requests.resume.db_readonly",
        "docsgpt.background.live_turn.db_session",
    ]
    with ExitStack() as stack:
        for target in targets:
            module, _, _name = target.rpartition(".")
            if importlib.util.find_spec(module) is None:
                continue
            stack.enter_context(patch(target, _conn))
        stack.enter_context(patch("docsgpt.logging._log_activity_to_db", lambda **kw: None))
        stack.enter_context(patch("docsgpt.person_requests.notices.publish_user_event", _event))
        stack.enter_context(patch("docsgpt.person_requests.notices.notify_user", _note))
        stack.enter_context(patch("docsgpt.agents.workflow_agent.publish_user_event", _event))
        if importlib.util.find_spec("docsgpt.person_requests.resume") is not None:
            stack.enter_context(patch("docsgpt.person_requests.resume.notify_user", _note))
            stack.enter_context(patch("docsgpt.person_requests.resume.publish_user_event", _event))
        yield sent


def make_agent(
    workflow: dict,
    workflow_id: str,
    *,
    owner: str = OWNER,
    resume: Optional[dict] = None,
    endpoint: str = "stream",
    **extra: Any,
):
    """A real ``WorkflowAgent`` on an embedded graph that names a saved workflow (as the builder's Preview does)."""
    from docsgpt.agents.workflow_agent import WorkflowAgent

    # This graph has no model step. Keep its run metadata independent of the operator's enabled providers.
    extra.setdefault("llm", SimpleNamespace(model_id="gpt-4o-mini"))
    return WorkflowAgent(
        endpoint=endpoint,
        llm_name="openai",
        model_id="gpt-4o-mini",
        api_key="test-key",
        user_api_key=None,
        prompt="",
        chat_history=[],
        decoded_token={"sub": owner},
        attachments=[],
        json_schema=None,
        workflow=workflow,
        workflow_id=workflow_id,
        workflow_owner=owner,
        resume=resume,
        **extra,
    )


def run(agent, query: str = "refund please", *, stop_after: Optional[str] = None) -> list:
    """Drive the agent's stream; ``stop_after`` closes it (a client leaving) after that event type."""
    events = []
    gen = agent.gen(query)
    for event in gen:
        events.append(event)
        if stop_after and event.get("type") == stop_after:
            gen.close()
            break
    return events


def of_type(events: list, kind: str) -> list:
    return [e for e in events if isinstance(e, dict) and e.get("type") == kind]


def answers(events: list) -> str:
    return "".join(str(e["answer"]) for e in events if isinstance(e, dict) and "answer" in e)

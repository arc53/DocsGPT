"""What each caller of a run gets when a workflow stops at an Ask a Person step."""

from __future__ import annotations

import functools
import json
from unittest.mock import MagicMock

import pytest

from docsgpt.agents.base import BaseAgent
from docsgpt.person_requests.chat import waiting_view

CARD = {
    "id": "11111111-1111-1111-1111-111111111111",
    "status": "open",
    "title": "Approve refund",
    "deadline": "2026-12-02T14:02:00+00:00",
    "you_are_asked": True,
    "message": "Refund 640.",
}
EVENTS = [
    {"type": "workflow_run", "workflow_run_id": "r1", "step_total": None, "run_saved": True},
    {"type": "workflow_step", "node_id": "ask", "node_type": "ask_person", "status": "waiting",
     "request_id": CARD["id"]},
    {"type": "person_request", "request": CARD},
]


def _resource():
    from docsgpt.api.answer.routes.base import BaseAnswerResource

    resource = BaseAnswerResource()
    resource.conversation_service = MagicMock()
    resource.conversation_service.save_user_question.return_value = {"conversation_id": "c1", "message_id": "m1"}
    return resource


def _agent():
    agent = MagicMock()
    agent.tool_calls = []
    agent.compression_metadata = None
    agent.compression_saved = False
    agent.attachments = []
    agent.last_compression_at = None
    agent.paused_turn_state = functools.partial(BaseAgent.paused_turn_state, agent)
    agent.gen.side_effect = lambda *a, **k: iter(list(EVENTS))
    return agent


def _sse(lines) -> list:
    out = []
    for line in lines:
        for raw in line.split("\n"):
            if raw.startswith("data:"):
                out.append(json.loads(raw[len("data:"):].strip()))
    return out


@pytest.mark.unit
class TestTheChat:
    def test_the_turn_ends_and_its_message_keeps_the_request(self, flask_app, mock_mongo_db):
        resource = _resource()
        with flask_app.app_context():
            lines = list(
                resource.complete_stream(
                    question="refund please", agent=_agent(), conversation_id=None, user_api_key=None,
                    decoded_token={"sub": "u1"}, should_persist=True, model_id="gpt-4",
                )
            )
        events = _sse(lines)
        assert [e["type"] for e in events][-2:] == ["id", "end"]
        assert {"type": "person_request", "request": CARD} in events
        finalize = resource.conversation_service.finalize_message.call_args
        assert finalize.kwargs["status"] == "complete"
        assert finalize.kwargs["metadata"]["person_request"] == CARD
        assert finalize.kwargs["metadata"]["workflow_run_id"] == "r1"


@pytest.mark.unit
class TestOutsideCallers:
    def test_the_answer_api_says_waiting_with_the_request(self, flask_app, mock_mongo_db):
        resource = _resource()
        stream = [f"data: {json.dumps(e)}\n\n" for e in [*EVENTS, {"type": "id", "id": "c1"}, {"type": "end"}]]
        with flask_app.app_context():
            result = resource.process_response_stream(iter(stream))
        assert result["error"] is None
        assert result["extra"]["waiting"] == {
            "status": "waiting",
            "request_id": CARD["id"],
            "title": "Approve refund",
            "deadline": CARD["deadline"],
        }

    def test_v1_streams_a_waiting_extension_chunk(self):
        from docsgpt.api.v1.translator import translate_stream_event

        (chunk,) = translate_stream_event({"type": "person_request", "request": CARD}, "chatcmpl-1", "agent")
        body = json.loads(chunk[len("data: "):])
        assert body["object"] == "chat.completion.chunk"
        assert body["docsgpt"] == {"type": "waiting", **waiting_view(CARD)}

    def test_v1_answers_with_docsgpt_waiting(self):
        from docsgpt.api.v1.translator import translate_response

        response = translate_response("c1", "Checked.", [], [], "", "agent", waiting=waiting_view(CARD))
        assert response["choices"][0]["finish_reason"] == "stop"
        assert response["docsgpt"]["waiting"]["request_id"] == CARD["id"]

    def test_the_waiting_view_names_nothing_else(self):
        assert set(waiting_view(CARD)) == {"status", "request_id", "title", "deadline"}

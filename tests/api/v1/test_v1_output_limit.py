"""A ``max_tokens`` of the caller that cuts a tool call off ends the answer, as OpenAI's API does."""

from __future__ import annotations

import json

import pytest

from docsgpt.storage.db.repositories.agents import AgentsRepository

from tests.api.answer.test_visual_turns import chat  # noqa: F401

pytestmark = pytest.mark.fresh_db

SAVE = {"type": "function", "function": {
    "name": "save_file", "description": "d",
    "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
}}


@pytest.mark.parametrize("stream", [False, True])
def test_the_model_is_not_asked_again_without_the_limit(chat, stream):  # noqa: F811
    with chat.engine.begin() as conn:
        AgentsRepository(conn).create(user_id="local", name="a", status="published", key="agent-key")
    chat.rounds = [("I'll save it.", [("c1", "save_file", '{"text": "Late f')], "length"), ("Much more text.", [])]

    response = chat.client.post(
        "/v1/chat/completions",
        headers={"Authorization": "Bearer agent-key"},
        json={
            "messages": [{"role": "user", "content": "Save it"}], "tools": [SAVE], "max_tokens": 20, "stream": stream,
        },
    )

    body = response.get_data(as_text=True)
    chunks = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: {")] or [json.loads(body)]
    choices = [choice for chunk in chunks for choice in chunk.get("choices") or []]
    said = "".join((choice.get("delta") or choice.get("message") or {}).get("content") or "" for choice in choices)
    assert said == "I'll save it."
    assert [choice["finish_reason"] for choice in choices if choice.get("finish_reason")] == ["length"]
    assert len(chat.sent) == 1 and 20 in (chat.sent[0].get("max_tokens"), chat.sent[0].get("max_completion_tokens"))

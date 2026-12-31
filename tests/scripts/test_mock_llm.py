"""The mock model's visuals: a page for each case the web app has to handle, by a word in the prompt."""

from __future__ import annotations

import json

import pytest

from docsgpt.agents.tools.show_visual import ShowVisualTool
from docsgpt.visuals.pages import VisualRefused, checked_page
from scripts import mock_llm

TOOLS = [{"type": "function", "function": ShowVisualTool().get_actions_metadata()[0]}]


@pytest.fixture
def slept(monkeypatch):
    waits = []
    monkeypatch.setattr(mock_llm.time, "sleep", waits.append)
    return waits


def _ask(*messages, tools=TOOLS):
    """``(text, calls' arguments)`` of the mock's streamed answer."""
    body = {"stream": True, "messages": list(messages), "tools": tools}
    response = mock_llm.app.test_client().post("/v1/chat/completions", json=body)
    text, calls = "", {}
    for line in response.get_data(as_text=True).splitlines():
        if line.startswith("data: {"):
            delta = json.loads(line[6:])["choices"][0]["delta"]
            text += delta.get("content") or ""
            for call in delta.get("tool_calls") or []:
                calls[call["index"]] = calls.get(call["index"], "") + call["function"]["arguments"]
    return text, [json.loads(arguments) for arguments in calls.values()]


def _user(text):
    return {"role": "user", "content": text}


@pytest.mark.parametrize("name, count", [("chart", 1), ("calculator", 1), ("two visuals", 2), ("broken page", 1)])
def test_a_prompt_gets_its_visuals(slept, name, count):
    text, calls = _ask(_user(f"Show me a {name}, please"))
    assert text and len(calls) == count
    for arguments in calls:
        checked_page(arguments)


def test_a_page_can_be_too_big(slept):
    _text, [arguments] = _ask(_user("One that is too big"))
    with pytest.raises(VisualRefused, match="262,144"):
        checked_page(arguments)


def test_slow_arguments_take_their_time(slept):
    _ask(_user("A chart"))
    quick = sum(slept)
    slept.clear()
    _ask(_user("Slow arguments"))
    assert sum(slept) > 10 > quick


@pytest.mark.parametrize("messages, tools", [
    ([_user("Show me a chart")], None),
    ([_user("Hello")], TOOLS),
    ([_user("Show me a chart"), {"role": "tool", "tool_call_id": "c", "content": "Shown."}], TOOLS),
])
def test_everything_else_gets_the_filler_text(slept, messages, tools):
    text, calls = _ask(*messages, tools=tools)
    assert text.startswith("Lorem") and not calls


def test_the_next_question_gets_a_visual_again(slept):
    earlier = [_user("A chart"), {"role": "tool", "tool_call_id": "c", "content": "Shown."}]
    assert _ask(*earlier, _user("Now a calculator"))[1]

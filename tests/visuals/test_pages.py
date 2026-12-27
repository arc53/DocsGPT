"""The page of a visual in what outlives its turn: a pause, a summary and later turns."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from docsgpt.visuals import pages

PAGE = "<p class=zq7page>Late fees doubled</p>"


def _messages(arguments: str, name: str = "show_visual", result: str = pages.SHOWN) -> list:
    call = {"id": "c1", "type": "function", "function": {"name": name, "arguments": arguments}}
    return [
        {"role": "user", "content": "Show it"},
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "c1", "content": result},
    ]


AGENT = SimpleNamespace(tool_executor=SimpleNamespace(page_calls={"show_visual"}))


class TestCheckedPage:
    """Small models take the colour for quiet text as a light ground, and nobody can read what is on it."""

    @pytest.mark.parametrize("page", [
        '<div style="background: var(COLOUR); padding: 15px"><b>€420</b></div>',
        "<div style='padding:1rem;background-color:var(COLOUR, #f5f5f5)'>€420</div>",
        "<style>.stat { padding: 12px; background: var(COLOUR); }</style><p class=stat>€420</p>",
    ])
    def test_a_box_in_the_colour_for_text_gets_the_one_for_grounds(self, page):
        arguments = {"title": "Fee", "html": page.replace("COLOUR", "--muted-foreground")}
        assert pages.checked_page(arguments)[1] == page.replace("COLOUR", "--muted")

    @pytest.mark.parametrize("page", [
        '<div style="background: var(--muted-foreground); padding: 9px; color: white">€420</div>',
        '<div style="background: var(--muted-foreground); padding: 9px; color: var(--primary-foreground)">€420</div>',
        '<div style="background: var(--muted-foreground); padding: 9px; color: rgb(255, 255, 255)">€420</div>',
        '<div style="background: var(--muted-foreground); height: 1px"></div>',
        '<i style="padding: 0; background: var(--muted-foreground); width: 10px"></i>',
        '<i style="padding:0;background: var(--muted-foreground); width: 10px"></i>',
        '<p style="padding: 9px; color: var(--muted-foreground)">background: var(--muted-foreground)</p>',
    ])
    def test_white_text_lines_and_words_keep_it(self, page):
        assert pages.checked_page({"title": "Fee", "html": page})[1] == page


class TestWithoutPages:
    def test_the_result_says_what_the_page_said(self):
        messages = _messages(json.dumps({"title": "Fees", "html": PAGE}))
        before = json.dumps(messages)
        _question, call, result = pages.without_pages(AGENT, messages)
        assert json.loads(call["tool_calls"][0]["function"]["arguments"]) == {"title": "Fees"}
        assert result["content"] == "Shown to the user, in your answer. It says:\nLate fees doubled"
        assert json.dumps(messages) == before

    def test_a_refused_page_goes_and_its_error_stays(self):
        messages = _messages(json.dumps({"title": "Fees", "html": "<b>zq7page" * 200}), result="Not shown.")
        cleaned = pages.without_pages(AGENT, messages)
        assert "zq7page" not in json.dumps(cleaned) and cleaned[-1]["content"] == "Not shown."

    def test_arguments_that_are_no_object_go(self):
        for arguments in (json.dumps([PAGE]), '{"html": "<p class=zq7page>cut', json.dumps({"html": 7}),
                          json.dumps({"html": "&#" + "9" * 5000})):
            [call] = pages.without_pages(AGENT, _messages(arguments))[1]["tool_calls"]
            assert json.loads(call["function"]["arguments"]) == {}

    def test_other_calls_stay_as_they_are(self):
        messages = _messages(json.dumps({"html": PAGE}), name="save_page")
        assert pages.without_pages(AGENT, messages) == messages

    def test_a_summary_of_the_turn_never_reads_the_page(self, monkeypatch):
        from docsgpt.llm.handlers.openai import OpenAILLMHandler

        handler = OpenAILLMHandler()
        monkeypatch.setattr(handler, "_carry_current_summary", MagicMock(side_effect=RuntimeError))  # stops there
        read = MagicMock(wraps=handler._build_conversation_from_messages)
        monkeypatch.setattr(handler, "_build_conversation_from_messages", read)
        handler._perform_in_memory_compression(AGENT, _messages(json.dumps({"title": "Fees", "html": PAGE})))
        messages = json.dumps(read.call_args.args)
        assert "zq7page" not in messages and "Late fees doubled" in messages


def test_a_chat_without_visuals_reads_nothing(monkeypatch):
    monkeypatch.setattr(pages, "db_readonly", MagicMock(side_effect=AssertionError("a query was made")))
    history = [{"prompt": "q", "response": "a"}, {"prompt": "q", "tool_calls": [{"action_name": "x"}]}]
    assert pages.with_visual_texts(history, "chat") is history


def test_an_answer_has_the_title_of_its_timeline(monkeypatch):
    repo = MagicMock()
    repo.return_value.visual_pages.return_value = {
        "v1": '<ol class="steps"><li><b>Claim filed</b><small>By day 30</small></li></ol>'
    }
    monkeypatch.setattr(pages, "ArtifactsRepository", repo)
    message = {
        "conversation_id": "c", "response": "Done.", "message_metadata": {},
        "tool_calls": [{"call_id": "a", "visual": {"id": "v1", "title": "Damage claim"}}],
    }
    assert pages.answer_markdown(MagicMock(), message) == "Damage claim  \nClaim filed (By day 30)\n\nDone."

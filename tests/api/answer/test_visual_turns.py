"""Chats that show visuals, from the request to what each table keeps: the page is only ever in its own row."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text

from docsgpt.agents.default_tools import default_tool_id
from docsgpt.core.model_settings import ModelCapabilities
from docsgpt.core.settings import settings
from docsgpt.storage.db.repositories.users import UsersRepository

from tests.llm.handlers.test_cut_off_tool_calls import _openai_chat_events

pytestmark = pytest.mark.fresh_db

#: In the page and in nothing a person sees of it.
MARK = "zq7page"
#: What the page says.
WORDS = "Late fees doubled"
PAGE = f'<div class="{MARK}"><p>{WORDS}</p><script>{MARK}()</script></div>'
VISUAL_ID = default_tool_id("show_visual")
CLIENT = {"capabilities": ["forms", "visuals"]}


def _call(call_id="c1", **arguments):
    return (call_id, "show_visual", json.dumps({"title": "Late fees", "html": PAGE, **arguments}))


@pytest.fixture
def chat(pg_engine, monkeypatch):
    """Send questions to ``/stream``; the model answers each round with the next of ``chat.rounds``."""
    from docsgpt.app import app

    monkeypatch.setattr("docsgpt.storage.db.engine._engine", pg_engine)
    monkeypatch.setattr(settings, "INLINE_VISUALS", "on")
    monkeypatch.setattr(settings, "LLM_CACHE_ENABLED", False)
    monkeypatch.setattr(settings, "AUTH_TYPE", None)
    chat = SimpleNamespace(rounds=[], sent=[], engine=pg_engine, client=app.test_client(), conversation_id=None)

    def create(**kwargs):
        chat.sent.append(json.loads(json.dumps(kwargs, default=str)))
        text_, calls, *finish = chat.rounds.pop(0) if chat.rounds else ("ok", [])
        return _openai_chat_events(text_, calls, finish[0] if finish else "tool_calls" if calls else "stop")

    def model(*_args, **_kwargs):
        from docsgpt.llm.openai import OpenAILLM

        llm = OpenAILLM(api_key="sk-test", model_id="m")
        llm.capabilities = ModelCapabilities(supports_tools=True)
        llm.client = MagicMock()
        llm.client.chat.completions.create = create
        return llm

    monkeypatch.setattr("docsgpt.llm.llm_creator.LLMCreator.create_llm", model)

    def ask(question="Show it", **data):
        body = {"question": question, "conversation_id": chat.conversation_id, "retriever": "none", **CLIENT, **data}
        response = chat.client.post("/stream", json=body)
        events = [
            json.loads(line[6:]) for line in response.get_data(as_text=True).splitlines() if line.startswith("data: ")
        ]
        chat.conversation_id = next((e["id"] for e in events if e.get("type") == "id"), chat.conversation_id)
        return events

    chat.ask = ask
    return chat


def _holding(engine, needle: str) -> set:
    """Every table with ``needle`` in one of its rows."""
    found = set()
    with engine.connect() as conn:
        tables = conn.execute(text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")).scalars().all()
        for table in tables:
            if conn.execute(
                text(f'SELECT 1 FROM "{table}" t WHERE t::text LIKE :needle LIMIT 1'), {"needle": f"%{needle}%"}
            ).first():
                found.add(table)
    return found


def _agent(chat, tools: list, **fields) -> str:
    from docsgpt.storage.db.repositories.agents import AgentsRepository

    with chat.engine.begin() as conn:
        agent = AgentsRepository(conn).create(
            user_id="local", name="a", status="published", key=str(uuid.uuid4()), tools=tools, **fields
        )
    return str(agent["id"])


def _calls(events):
    return [event["data"] for event in events if event.get("type") == "tool_call"]


class TestTheTurn:
    def test_the_page_is_in_no_event_and_in_no_table_but_its_own(self, chat):
        chat.rounds = [("", [_call()]), ("Fees doubled.", [])]
        events = chat.ask()

        pending, done = _calls(events)
        assert pending == {
            "tool_name": "show_visual", "call_id": "c1", "action_name": "show_visual",
            "arguments": {"title": "Late fees"}, "status": "pending",
        }
        assert done["status"] == "completed" and done["arguments"] == {"title": "Late fees"}
        assert done["visual"]["title"] == "Late fees"
        assert MARK not in json.dumps(events)
        assert _holding(chat.engine, MARK) == {"artifact_versions"}

    def test_the_client_hears_when_the_model_begins_one_and_a_reload_does_not(self, chat):
        chat.rounds = [("", [_call()]), ("Fees doubled.", [])]
        types = [event["type"] for event in chat.ask() if event["type"].startswith("tool_call")]
        assert types == ["tool_call_started", "tool_call", "tool_call", "tool_calls"]
        with chat.engine.connect() as conn:
            kept = conn.execute(text("SELECT event_type FROM message_events ORDER BY sequence_no")).scalars().all()
        assert "tool_call" in kept and "tool_call_started" not in kept

    def test_the_saved_message_names_the_visual_and_no_file(self, chat):
        chat.rounds = [("", [_call()]), ("Fees doubled.", [])]
        visual = _calls(chat.ask())[-1]["visual"]

        body = chat.client.get(f"/api/get_single_conversation?id={chat.conversation_id}").get_json()
        [call] = body["queries"][0]["tool_calls"]
        assert call["visual"] == visual
        assert call["arguments"] == {"title": "Late fees"} and not call.get("artifacts")
        assert "user_logs" in _holding(chat.engine, "Late fees")

    def test_the_model_sees_its_own_page_only_until_the_turn_ends(self, chat):
        chat.rounds = [("", [_call()]), ("Fees doubled.", [])]
        chat.ask()
        assert MARK in json.dumps(chat.sent[1]["messages"])
        assert chat.sent[1]["messages"][-1]["content"] == (
            "Shown to the user, in your answer. Go on in words: no HTML, and don't repeat its table."
        )

        chat.ask("And now?")
        earlier = chat.sent[2]["messages"]
        [call] = [call for message in earlier for call in message.get("tool_calls") or []]
        assert json.loads(call["function"]["arguments"]) == {"title": "Late fees"}
        [result] = [message["content"] for message in earlier if message["role"] == "tool"]
        assert result == f"Shown to the user, in your answer. It says:\n{WORDS}"
        assert MARK not in json.dumps(earlier)

    def test_a_later_turn_is_told_all_of_the_newest_visual_and_little_of_older_ones(self, chat):
        long_page = "<p>" + "word " * 1000 + "end</p>"
        for name in ("a", "b"):
            chat.rounds = [("", [_call(name, html=long_page)]), ("Done.", [])]
            chat.ask()
        chat.ask("And now?")
        older, newest = [message["content"] for message in chat.sent[-1]["messages"] if message["role"] == "tool"]
        assert newest.endswith("word end") and len(older) < 1200 and "left out" in older

    def test_it_counts_in_the_persons_storage(self, chat):
        from docsgpt.storage.db.repositories.artifacts import ArtifactsRepository

        chat.rounds = [("", [_call()]), ("Done.", [])]
        chat.ask()
        with chat.engine.connect() as conn:
            assert ArtifactsRepository(conn).total_bytes_for_user("local") == len(PAGE.encode())


class TestDeleted:
    @pytest.fixture
    def shown(self, chat):
        chat.rounds = [("Hello.", []), ("", [_call()]), ("Fees doubled.", [])]
        chat.ask("Hi")
        chat.ask()
        assert _holding(chat.engine, MARK)
        return chat

    def test_with_its_chat(self, shown):
        assert shown.client.post(f"/api/delete_conversation?id={shown.conversation_id}").status_code == 200
        assert _holding(shown.engine, MARK) == set()

    def test_with_all_chats(self, shown):
        with shown.engine.begin() as conn:
            conn.execute(text("UPDATE conversations SET visibility = 'listed'"))
        response = shown.client.delete("/api/delete_all_conversations")
        assert response.status_code == 200, response.get_json()
        assert _holding(shown.engine, MARK) == set()

    def test_when_its_question_is_edited_or_retried(self, shown):
        shown.rounds = [("No visual.", [])]
        shown.ask("Something else", index=1)
        assert _holding(shown.engine, MARK) == set()

    @pytest.mark.parametrize("question", ["Show it", "Show it again"])
    def test_the_model_is_not_told_that_it_is_still_there(self, shown, question):
        shown.rounds = [("", [_call("c2")]), ("Done.", [])]
        shown.ask(question, index=1)
        first, second = shown.sent[-2:]
        [result] = [message["content"] for message in first["messages"] if message["role"] == "tool"]
        assert result == "This visual is no longer shown to the user."
        # The new one is.
        assert second["messages"][-1]["content"].startswith("Shown to the user, in your answer. Go on in words")

    def test_not_when_a_later_question_is_edited(self, shown):
        shown.ask("Third")
        shown.ask("Third, edited", index=2)
        assert _holding(shown.engine, MARK) == {"artifact_versions"}

    def test_nothing_is_kept_for_a_message_that_is_gone_already(self, shown):
        from docsgpt.storage.db.repositories.artifacts import ArtifactsRepository

        with shown.engine.begin() as conn:
            kept = ArtifactsRepository(conn).create_visual(
                "local", conversation_id=shown.conversation_id, message_id="11111111-1111-1111-1111-111111111111",
                title="t", html=PAGE,
            )
        assert kept is None


class TestShared:
    @pytest.fixture
    def link(self, chat):
        """A link to a chat with a visual, which takes new questions."""
        chat.rounds = [("", [_call()]), ("Fees doubled.", [])]
        chat.ask()
        shared = chat.client.post("/api/share?isPromptable=true", json={"conversation_id": chat.conversation_id})
        return shared.get_json()["identifier"]

    def _shared(self, chat, link) -> dict:
        return chat.client.get(f"/api/shared_conversation/{link}").get_json()

    def test_a_reader_without_a_login_sees_the_visual(self, chat, link, monkeypatch):
        monkeypatch.setattr("docsgpt.app.handle_auth", lambda _request: None)
        shared = self._shared(chat, link)
        [call] = shared["queries"][0]["tool_calls"]
        visual = call["visual"]
        assert visual == {"id": visual["id"], "title": "Late fees"} and call["arguments"] == {"title": "Late fees"}
        assert MARK not in json.dumps(shared)
        page = chat.client.get(f"/api/visuals/{visual['id']}?share_token={link}")
        assert page.get_json()["visual"]["html"] == PAGE
        assert chat.client.get(f"/api/visuals/{visual['id']}").status_code == 403

    def test_a_visitor_goes_on_in_a_chat_of_their_own_without_a_copy(self, chat, link):
        owners = chat.conversation_id
        chat.conversation_id = None
        chat.ask("And now?", api_key=self._shared(chat, link)["api_key"], share_link_id=link)
        assert chat.conversation_id not in (None, owners)
        assert not chat.sent[-1].get("tools")
        # What the page says is known to the model, as it is to the reader.
        [result] = [message["content"] for message in chat.sent[-1]["messages"] if message["role"] == "tool"]
        assert result.endswith(f"It says:\n{WORDS}")

        assert _holding(chat.engine, MARK) == {"artifact_versions"}
        chat.client.post(f"/api/delete_conversation?id={owners}")
        assert _holding(chat.engine, MARK) == set()


class TestNotShown:
    def _refused(self, chat, *call) -> str:
        """Ask for a visual that is refused; what the model is told."""
        chat.rounds = [("", [call]), ("In words, then.", [])]
        events = chat.ask()
        [event] = _calls(events)
        assert event["status"] == "error" and "visual" not in event and MARK not in json.dumps(events)
        assert _holding(chat.engine, MARK) == set()
        assert events[-1] == {"type": "end"}
        return chat.sent[-1]["messages"][-1]["content"]

    def test_without_a_title_or_a_page(self, chat):
        assert "title is missing" in self._refused(chat, *_call(title=" "))
        for html in ("\n", "..."):
            assert "html is missing" in self._refused(chat, *_call(html=html))

    @pytest.mark.parametrize("html", ["", PAGE])
    def test_a_diagram_belongs_in_the_reply_and_the_call_is_not_for_the_reader(self, chat, html):
        assert "```mermaid" in self._refused(chat, *_call(html=html, mermaid=f"flowchart TD\n  a[{MARK}] --> b"))
        queries = chat.client.get(f"/api/get_single_conversation?id={chat.conversation_id}").get_json()["queries"]
        assert queries[-1]["tool_calls"][0]["error_type"] == "mermaid_in_reply"
        # The way a diagram is meant to go is no failure in the analytics.
        [tool] = chat.client.post("/api/get_tool_analytics", json={}).get_json()["tools"]
        assert (tool["tool_name"], tool["calls"], tool["failures"]) == ("show_visual", 1, 0)

    def test_a_table_with_text_outside_its_cells(self, chat):
        told = self._refused(chat, *_call(html=f"<table data-chart=columns><tr>{MARK}</td><td>12,600</td></tr>"))
        assert "<td>" in told and "Call show_visual again" in told

    def test_a_page_over_the_byte_limit(self, chat):
        told = self._refused(chat, *_call(html=PAGE + "é" * 131_072))
        assert "262,144" in told and "Markdown table" in told

    @pytest.mark.parametrize("html", [f"<p>{MARK}" * 10_001, f"<b>{MARK}" * 101])
    def test_a_page_that_is_slow_to_read(self, chat, html):
        assert "simpler page" in self._refused(chat, *_call(html=html))

    @pytest.mark.parametrize("html", [f"<p class={MARK}>&#{'9' * 5000};", f"<p class={MARK}>\ud800<p>\0"])
    def test_characters_that_do_not_exist_never_send_the_page_out(self, chat, html):
        chat.rounds = [("", [_call(html=html)]), ("In words, then.", [])]
        events = chat.ask()
        assert _calls(events)[-1]["status"] in ("completed", "error") and events[-1] == {"type": "end"}
        assert MARK not in json.dumps(events)
        assert _holding(chat.engine, MARK) <= {"artifact_versions"}

    def test_a_check_that_fails_shows_nothing(self, chat, monkeypatch):
        monkeypatch.setattr(
            "docsgpt.agents.base.BaseAgent._holds_back_visual", MagicMock(side_effect=RuntimeError("down"))
        )
        assert "could not be checked" in self._refused(chat, *_call())

    def test_arguments_cut_off_by_the_model_reach_no_log(self, chat, caplog):
        told = self._refused(chat, "c1", "show_visual", '{"title": "Late fees", "html": "<p class=' + MARK)
        assert "JSON" in told and MARK not in caplog.text

    def test_arguments_that_are_no_object(self, chat):
        assert "title is missing" in self._refused(chat, "c1", "show_visual", json.dumps([PAGE]))

    def test_when_the_storage_is_full(self, chat, monkeypatch):
        monkeypatch.setattr(settings, "ARTIFACT_MAX_TOTAL_BYTES_PER_USER", 10)
        chat.rounds = [("", [_call()]), ("In words, then.", [])]
        pending, failed = _calls(chat.ask())
        assert failed["status"] == "error" and "visual" not in failed
        assert "storage" in failed["result"] and "Markdown table" in failed["result"]
        assert _holding(chat.engine, MARK) == set()

    def _guarded(self, chat, action: str, term: str) -> str:
        """An agent with ``show_visual`` whose answers may not have ``term``."""
        rule = {"check": "denylist", "stage": "output", "action": action, "settings": {"terms": [term]}}
        guardrails = {"enabled": True, "mode": "scan_all", "controls": [rule]}
        return _agent(chat, [VISUAL_ID], config={"guardrails": guardrails})

    @pytest.mark.parametrize("action", ["block", "redact"])
    @pytest.mark.parametrize("hit", [{"title": "Our falcon"}, {"html": f"<i class={MARK}>fal<b>con</b></i>"}])
    def test_a_guardrail_hit_holds_all_of_it_back(self, chat, action, hit):
        chat.rounds = [("", [_call(**hit)]), ("In words, then.", [])]
        events = chat.ask(agent_id=self._guarded(chat, action, "falcon"))
        [event] = _calls(events)
        assert event["status"] == "error" and event["arguments"] == {} and "content rule" in event["result"]
        assert "falcon" not in json.dumps(events)
        assert _holding(chat.engine, MARK) == set()

    def test_words_only_in_the_markup_are_no_hit(self, chat):
        chat.rounds = [("", [_call()]), ("Done.", [])]
        events = chat.ask(agent_id=self._guarded(chat, "block", MARK))
        assert _calls(events)[-1]["status"] == "completed"


class TestPaused:
    TOOL = {"type": "function", "function": {
        "name": "local_clock", "description": "d", "parameters": {"type": "object", "properties": {}},
    }}

    def test_a_paused_turn_keeps_no_page_and_goes_on(self, chat):
        chat.rounds = [("", [_call(), ("c2", "local_clock", "{}")])]
        events = chat.ask(client_tools=[self.TOOL])
        assert "tool_calls_pending" in [event.get("type") for event in events]
        assert _holding(chat.engine, MARK) == {"artifact_versions"}

        self._goes_on(chat)

    def test_another_tool_of_the_same_name_changes_nothing(self, chat):
        namesake = {"type": "function", "function": {**self.TOOL["function"], "name": "show_visual"}}
        # The namesake, listed first, takes the shorter one.
        alias = "show_visual_show_visual_1"
        chat.rounds = [("", [("c1", alias, _call()[2]), ("c2", "local_clock", "{}")])]
        chat.ask(client_tools=[self.TOOL, namesake])
        assert alias in [tool["function"]["name"] for tool in chat.sent[0]["tools"]]
        assert _holding(chat.engine, MARK) == {"artifact_versions"}
        self._goes_on(chat)

    @pytest.mark.parametrize("capabilities", [["visuals"], []])
    def test_a_call_that_could_not_be_read_leaves_no_page_either(self, chat, capabilities):
        broken = ("c1", "show_visual", '{"title": "Late fees", "html": "<p class=' + MARK + '>"')
        chat.rounds = [("", [broken, ("c2", "local_clock", "{}")])]
        events = chat.ask(client_tools=[self.TOOL], capabilities=capabilities)
        assert "tool_calls_pending" in [event.get("type") for event in events]
        assert _holding(chat.engine, MARK) == set()

    def _goes_on(self, chat):
        chat.rounds = [("It is noon.", [])]
        events = chat.ask(None, tool_actions=[{"call_id": "c2", "result": "noon"}])
        assert events[-1] == {"type": "end"}
        [visual_call, _clock] = [c for m in chat.sent[-1]["messages"] for c in m.get("tool_calls") or []]
        assert json.loads(visual_call["function"]["arguments"]) == {"title": "Late fees"}
        assert WORDS in json.dumps(chat.sent[-1]["messages"])


class TestWhereItIsNotOffered:
    def _names(self, chat) -> list:
        return [tool["function"]["name"] for tool in chat.sent[-1]["tools"]]

    def test_the_request_is_the_same_as_before_for_an_older_client_and_with_off(self, chat, monkeypatch):
        chat.ask()
        assert "show_visual" in self._names(chat)

        looked = MagicMock(side_effect=AssertionError("the mode was read"))
        with monkeypatch.context() as older_client:
            older_client.setattr("docsgpt.visuals.mode.current", looked)
            chat.conversation_id = None
            chat.ask(capabilities=["forms"])
        monkeypatch.setattr(settings, "INLINE_VISUALS", "off")
        chat.conversation_id = None
        chat.ask()
        for tools in (chat.sent[1]["tools"], chat.sent[2]["tools"]):
            assert tools == [tool for tool in chat.sent[0]["tools"] if tool["function"]["name"] != "show_visual"]
        assert chat.sent[1] == chat.sent[2]
        # Its rule for Mermaid stands in the tool where the tool is offered.
        (offered, *turn), (prompt, *same_turn) = chat.sent[0]["messages"], chat.sent[1]["messages"]
        [rule] = [line for line in prompt["content"].splitlines(keepends=True) if "mermaid" in line]
        assert offered["content"] == prompt["content"].replace(rule, "") and turn == same_turn

    def test_alone_it_brings_no_other_tool(self, chat, monkeypatch):
        """A person who switched every other tool off gets no question tool for it either."""
        chat.ask()
        assert "ask_user" in self._names(chat)

        monkeypatch.setattr(settings, "DEFAULT_CHAT_TOOLS", ["memory"])
        with chat.engine.begin() as conn:
            UsersRepository(conn).set_default_tool_enabled("local", "memory", False)
        chat.conversation_id = None
        chat.ask()
        assert self._names(chat) == ["show_visual"]

    def test_a_call_from_habit_keeps_no_page(self, chat):
        chat.rounds = [("", [_call(mermaid=f"flowchart TD\n  a[{MARK}]")]), ("In words, then.", [])]
        events = chat.ask(capabilities=[])
        [event] = _calls(events)
        assert event["status"] == "error" and event["arguments"] == {"title": "Late fees"}
        assert MARK not in json.dumps(events)
        assert _holding(chat.engine, MARK) == set()

    def test_an_agent_shows_visuals_when_its_owner_added_them(self, chat):
        for tools, offered in (([], False), ([VISUAL_ID], True)):
            chat.conversation_id = None
            chat.ask(agent_id=_agent(chat, tools))
            names = [tool["function"]["name"] for tool in chat.sent[-1].get("tools") or []]
            assert ("show_visual" in names) is offered

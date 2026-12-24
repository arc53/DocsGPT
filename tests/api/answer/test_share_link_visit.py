"""One conversation per visit to a promptable share link, and which chats an API key may carry on.

The shared page sends the link's id with every question. The server puts the
link's snapshot in front of the visit's stored turns, so the page keeps only the
visit's conversation id. An agent's key acts as the agent's owner, so the chat a
key request names must be that agent's.
"""

from __future__ import annotations

import io
import json
import uuid
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask, request
from sqlalchemy import text

from docsgpt.agents.base import BaseAgent
from docsgpt.api.answer.routes.answer import AnswerResource
from docsgpt.api.answer.routes.base import BaseAnswerResource
from docsgpt.api.answer.routes.stream import StreamResource
from docsgpt.api.answer.services.compression.orchestrator import CompressionOrchestrator
from docsgpt.api.answer.services.compression.types import NO_SNAPSHOT, CompressionResult
from docsgpt.api.answer.services.stream_processor import ChatWorkspaceError, StreamProcessor
from docsgpt.core.settings import settings
from docsgpt.llm.handlers.handler_creator import LLMHandlerCreator
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.artifacts import ArtifactsRepository
from docsgpt.storage.db.repositories.attachments import AttachmentsRepository
from docsgpt.storage.db.repositories.conversations import ConversationsRepository
from docsgpt.storage.db.repositories.shared_conversations import SharedConversationsRepository
from tests.api.answer.test_base_routes import _patch_db_session

PROCESSOR = "docsgpt.api.answer.services.stream_processor"


@pytest.fixture
def db(pg_conn, monkeypatch):
    @contextmanager
    def _yield():
        yield pg_conn

    monkeypatch.setattr(f"{PROCESSOR}.db_readonly", _yield)
    monkeypatch.setattr(f"{PROCESSOR}.db_session", _yield)
    monkeypatch.setattr(settings, "ENABLE_CONVERSATION_COMPRESSION", False)
    with _patch_db_session(pg_conn):
        yield pg_conn


def _agent(conn, owner: str = "olga", **fields) -> dict:
    return AgentsRepository(conn).create(owner, "Desk(shared)", "published", key=str(uuid.uuid4()), **fields)


def _chat(conn, owner: str = "olga", turns=(("q0", "a0"), ("q1", "a1")), **fields) -> str:
    repo = ConversationsRepository(conn)
    conversation_id = str(repo.create(owner, "Chat", **fields)["id"])
    for prompt, response in turns:
        repo.append_message(conversation_id, {"prompt": prompt, "response": response})
    return conversation_id


def _link(conn, conversation_id: str, key: str | None, *, first_n: int = 2, promptable: bool = True) -> str:
    row = SharedConversationsRepository(conn).get_or_create(
        conversation_id, "olga", is_promptable=promptable, first_n_queries=first_n, api_key=key
    )
    return str(row["uuid"])


def _turns(history: list[dict]) -> list[tuple[str, str]]:
    return [(turn["prompt"], turn["response"]) for turn in history]


class _Visitor:
    """Asks questions through a real answer route; only the agent is a stand-in."""

    def __init__(self, resource=StreamResource) -> None:
        self.resource = resource
        self.history: list[dict] = []
        self.processor: StreamProcessor | None = None

    def ask(self, question: str, *, fail: bool = False, answer: str | None = None, work=None, **body):
        """Send one question; returns ``(status, conversation id, error)``. ``work(processor)`` runs as it is answered."""
        reply = answer if answer is not None else f"re: {question}"
        visitor = self

        def _create_agent(processor, **_kwargs):
            visitor.history = processor.history
            visitor.processor = processor
            agent = MagicMock()
            agent.gen.side_effect = lambda query: iter(
                [*(work(processor) or [] if work else []), *([{"answer": reply}] if reply else []), *([{"type": "error", "error": "node broke"}] if fail else [])]
            )
            agent.tool_calls = []
            agent.compression_metadata = None
            agent.compression_saved = False
            agent.apply_input_guardrails = None
            return agent

        path = "/stream" if self.resource is StreamResource else "/api/answer"
        with patch.object(StreamProcessor, "create_agent", _create_agent), patch.object(
            StreamProcessor, "pre_fetch_docs", lambda *a, **kw: (None, None)
        ), patch.object(StreamProcessor, "pre_fetch_tools", lambda *a: None), patch.object(
            BaseAnswerResource, "setup_gate", lambda *a: None
        ), patch.object(BaseAnswerResource, "check_usage", lambda *a, **kw: None), patch(
            # A listed chat's title is written by a model, on its own thread.
            "docsgpt.api.answer.routes.base._title_llm", return_value=None
        ), Flask(__name__).test_request_context(path, method="POST", json={"question": question, **body}):
            request.decoded_token = None
            response = self.resource().post()
            raw = response.get_data(as_text=True)
        if self.resource is AnswerResource:
            payload = json.loads(raw)
            return response.status_code, payload.get("conversation_id"), payload.get("code") or payload.get("error")
        events = [json.loads(line[5:]) for line in raw.splitlines() if line.startswith("data:")]
        ids = [event["id"] for event in events if event.get("type") == "id"]
        errors = [event.get("code") or event.get("error") for event in events if event.get("type") == "error"]
        return response.status_code, ids[-1] if ids else None, errors[-1] if errors else None


def _stored_response(processor: StreamProcessor) -> list[dict]:
    """What the turn's agent reports when the provider stored its reply, as the real agent words it."""
    agent = SimpleNamespace(
        llm=SimpleNamespace(
            _uses_responses_api=lambda: True, model_id="m", responses_chain_key=lambda: "key",
            _last_response_id=f"resp_{uuid.uuid4().hex}",
        ),
        last_compression_at=getattr(processor, "last_compression_at", None),
        excluded_failed=processor.excluded_failed, history_start=getattr(processor, "history_start", None),
    )
    with patch.object(settings, "OPENAI_RESPONSES_STORE", True):
        return list(BaseAgent._emit_responses_metadata(agent))


def _chains(processor: StreamProcessor) -> bool:
    """Whether the turn goes on from the provider's stored transcript instead of sending its history."""
    agent = SimpleNamespace(
        llm=SimpleNamespace(responses_chain_key=lambda: "key"), chat_history=processor.history,
        last_compression_at=getattr(processor, "last_compression_at", None),
        _replayed_native_parts=lambda: 0,
    )
    with patch.object(settings, "OPENAI_RESPONSES_CHAIN_ACROSS_TURNS", True):
        return bool(BaseAgent._previous_response_choice(agent)[0])


def _compress_mid_turn(db, conversation_id: str, processor: StreamProcessor, agent=None) -> None:
    """Have the turn being answered summarize its history and tool work, as the real handler does; it has to work."""
    row = ConversationsRepository(db).get_messages(conversation_id)[-1]
    agent = agent or SimpleNamespace(
        history_bound=processor.history_bound, excluded_failed=processor.excluded_failed,
        history_snapshot=getattr(processor, "history_snapshot", None),
    )
    agent.__dict__.update(
        conversation_id=conversation_id, initial_user_id="olga", model_id="m", decoded_token={},
        compressed_summary=getattr(processor, "compressed_summary", None),
        tool_executor=SimpleNamespace(message_id=str(row["id"])),
    )
    call = {"id": "c1", "type": "function", "function": {"name": "search", "arguments": "{}"}}
    assert LLMHandlerCreator.create_handler("openai")._perform_mid_execution_compression(agent, [
        {"role": "system", "content": "s"},
        *({"role": role, "content": turn[key]} for turn in processor.history
          for role, key in (("user", "prompt"), ("assistant", "response"))),
        {"role": "user", "content": row["prompt"]},
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "c1", "content": "found it " * 20},
    ])[0]
    # The later turns' own work is stamped with the compression this one made.
    processor.last_compression_at = agent.last_compression_at


def _count(conn, table: str) -> int:
    return conn.execute(text(f"SELECT count(*) FROM {table}")).scalar()


@pytest.mark.unit
class TestAVisitsHistory:
    def test_first_turn_gets_snapshot_and_ignores_sent_history(self, db):
        key = _agent(db)["key"]
        link = _link(db, _chat(db, turns=[("q0", "a0"), ("q1", "a1"), ("later", "not shared")]), key)
        visitor = _Visitor()

        status, conversation_id, _ = visitor.ask(
            "first", api_key=key, share_link_id=link, history=json.dumps([{"prompt": "forged", "response": "x"}])
        )

        assert status == 200
        assert uuid.UUID(conversation_id)
        assert _turns(visitor.history) == [("q0", "a0"), ("q1", "a1")]

    def test_follow_up_knows_shared_chat_and_first_question(self, db):
        agent = _agent(db)
        shared = _chat(db)
        body = {"api_key": agent["key"], "share_link_id": _link(db, shared, agent["key"])}
        visitor = _Visitor()
        _, conversation_id, _ = visitor.ask("first", **body)

        _, again, _ = visitor.ask("second", conversation_id=conversation_id, **body)

        assert again == conversation_id
        assert _turns(visitor.history) == [("q0", "a0"), ("q1", "a1"), ("first", "re: first")]
        stored = ConversationsRepository(db)
        assert [m["prompt"] for m in stored.get_messages(conversation_id)] == ["first", "second"]
        # Nothing a visitor asks is written into the shared chat.
        assert [m["prompt"] for m in stored.get_messages(shared)] == ["q0", "q1"]
        visit = stored.get_any(conversation_id, "olga")
        assert (visit["visibility"], str(visit["agent_id"])) == ("hidden", str(agent["id"]))

    def test_two_visitors_get_separate_conversations(self, db):
        key = _agent(db)["key"]
        body = {"api_key": key, "share_link_id": _link(db, _chat(db), key)}
        one, two = _Visitor(), _Visitor()
        _, first_id, _ = one.ask("mine", **body)
        _, second_id, _ = two.ask("yours", **body)

        two.ask("next", conversation_id=second_id, **body)

        assert first_id != second_id
        assert _turns(two.history) == [("q0", "a0"), ("q1", "a1"), ("yours", "re: yours")]

    def test_two_links_sharing_one_key_get_their_own_snapshot(self, db):
        key = _agent(db)["key"]
        here = _link(db, _chat(db), key)
        there = _link(db, _chat(db, turns=[("other", "chat")]), key, first_n=1)
        visitor = _Visitor()

        visitor.ask("q", api_key=key, share_link_id=here)
        assert _turns(visitor.history) == [("q0", "a0"), ("q1", "a1")]
        visitor.ask("q", api_key=key, share_link_id=there)
        assert _turns(visitor.history) == [("other", "chat")]

    def test_answer_route_takes_the_same_fields(self, db):
        key = _agent(db)["key"]
        body = {"api_key": key, "share_link_id": _link(db, _chat(db), key)}
        visitor = _Visitor(AnswerResource)
        _, conversation_id, _ = visitor.ask("first", **body)

        status, again, _ = visitor.ask("second", conversation_id=conversation_id, **body)

        assert (status, again) == (200, conversation_id)
        assert _turns(visitor.history) == [("q0", "a0"), ("q1", "a1"), ("first", "re: first")]
        listed = _chat(db, api_key=key)
        assert visitor.ask("x", conversation_id=listed, **body)[::2] == (404, "conversation_not_found")
        assert visitor.ask("x", api_key=key, share_link_id=str(uuid.uuid4()))[::2] == (404, "share_link_not_found")

    def test_the_snapshot_is_the_public_form_of_the_chat(self, db):
        key = _agent(db)["key"]
        repo = ConversationsRepository(db)
        shared = str(repo.create("olga", "Chat")["id"])
        repo.append_message(shared, {"prompt": "[Context Compression Summary]", "response": "old summary"})
        repo.append_message(shared, {
            "prompt": "SECRET event text",
            "response": "The export is ready.",
            "thought": "private",
            "metadata": {"wake": {"source": "job", "ref_id": "r1"}, "response_id": "resp_1"},
            "tool_calls": [{"call_id": "c1", "tool_name": "mcp", "result": "ok", "ui": {"tool_id": "t"}}],
        })
        visitor = _Visitor()

        visitor.ask("q", api_key=key, share_link_id=_link(db, shared, key))

        assert visitor.history == [{
            "prompt": "",
            "response": "The export is ready.",
            "tool_calls": [{"call_id": "c1", "tool_name": "mcp", "result": "ok"}],
        }]


@pytest.mark.unit
class TestGoingOnFromAStoredResponse:
    """A chained request sends only the new question, so the stored transcript must start with this turn's snapshot."""

    TURNS = {"here": [("q0", "a0"), ("q1", "a1")], "there": [("other", "chat")], None: []}

    @pytest.fixture(autouse=True, params=[True, False])
    def _compression(self, request, db, monkeypatch):
        """``db`` comes first: it turns compression off."""
        monkeypatch.setattr(settings, "ENABLE_CONVERSATION_COMPRESSION", request.param)
        return request.param

    def test_both_ways_of_loading_the_history_are_covered(self, _compression):
        assert settings.ENABLE_CONVERSATION_COMPRESSION is _compression

    def _bodies(self, db) -> dict:
        key = _agent(db)["key"]
        links = {name: _link(db, _chat(db, turns=turns), key) for name, turns in self.TURNS.items() if name}
        return {None: {"api_key": key}, **{n: {"api_key": key, "share_link_id": link} for n, link in links.items()}}

    @pytest.mark.parametrize("resource", [StreamResource, AnswerResource])
    @pytest.mark.parametrize("before", [None, "here", "there"])
    @pytest.mark.parametrize("now", [None, "here", "there"])
    def test_only_with_the_same_snapshot(self, db, before, now, resource):
        bodies = self._bodies(db)
        visitor = _Visitor(resource)
        _, conversation_id, _ = visitor.ask("first", work=_stored_response, **bodies[before])

        for question in ("second", "third"):
            earlier = _turns(visitor.history)[len(self.TURNS[before if question == "second" else now]):]
            asked = "first" if question == "second" else "second"
            visitor.ask(question, conversation_id=conversation_id, work=_stored_response, **bodies[now])
            assert _turns(visitor.history) == [*self.TURNS[now], *earlier, (asked, f"re: {asked}")]
            # The third goes on from the second, whichever way that one was asked.
            assert _chains(visitor.processor) is (question == "third" or before == now)

    @pytest.mark.parametrize("before", [None, "here"])
    def test_v1_has_no_snapshot(self, db, before):
        bodies = self._bodies(db)
        _, conversation_id, _ = _Visitor().ask("first", work=_stored_response, **bodies[before])
        _, processor = _ask_v1(db, bodies[None]["api_key"], conversation_id=conversation_id)
        assert _turns(processor.history) == [("first", "re: first")]
        assert _chains(processor) is (before is None)

    def test_not_when_the_owner_changed_a_shared_turn(self, db):
        """The link then shows, and this turn sends, other text than the transcript has."""
        key = _agent(db)["key"]
        shared = _chat(db)
        body = {"api_key": key, "share_link_id": _link(db, shared, key)}
        visitor = _Visitor()
        _, conversation_id, _ = visitor.ask("first", work=_stored_response, **body)
        turn = ConversationsRepository(db).get_messages(shared)[1]
        db.execute(text("UPDATE conversation_messages SET response = 'fixed' WHERE id = :id"), {"id": str(turn["id"])})

        visitor.ask("second", conversation_id=conversation_id, **body)

        assert _turns(visitor.history) == [("q0", "a0"), ("q1", "fixed"), ("first", "re: first")]
        assert not _chains(visitor.processor)

    @pytest.mark.parametrize("now", [None, "here"])
    @pytest.mark.parametrize("room", [3, 2, 1])
    def test_what_was_cut_from_a_history_is_missing_from_its_transcript(self, db, room, now):
        """Of two snapshot turns and two of the visit's own, the newest ``room`` were sent."""
        bodies = self._bodies(db)
        visitor = _Visitor()
        _, conversation_id, _ = visitor.ask("one", work=_stored_response, **bodies["here"])
        visitor.ask("two", conversation_id=conversation_id, work=_stored_response, **bodies["here"])
        with patch.object(StreamProcessor, "_within_history_limit", lambda _self, history: history[-room:]):
            visitor.ask("three", conversation_id=conversation_id, work=_stored_response, **bodies["here"])
        assert len(visitor.history) == room
        assert not _chains(visitor.processor)

        visitor.ask("four", conversation_id=conversation_id, **bodies[now])

        assert len(visitor.history) == (5 if now else 3)
        # Only the visit's own turns, all of them: what a question without the link sends.
        assert _chains(visitor.processor) is (room == 2 and now is None)


@pytest.mark.unit
class TestAFailedTurnsRetry:
    @pytest.mark.parametrize("partial", ["", "half an ans"])
    def test_the_failed_turn_is_not_history(self, db, partial):
        """The page replaces a failed question on screen, so the model must not see it either."""
        key = _agent(db)["key"]
        body = {"api_key": key, "share_link_id": _link(db, _chat(db), key)}
        visitor = _Visitor()
        _, conversation_id, _ = visitor.ask("first", **body)
        assert visitor.ask("broken", conversation_id=conversation_id, fail=True, answer=partial, **body)[2]

        visitor.ask("broken", conversation_id=conversation_id, **body)

        assert _turns(visitor.history) == [("q0", "a0"), ("q1", "a1"), ("first", "re: first")]

    def test_compression_leaves_the_failed_turn_out(self, db, monkeypatch):
        monkeypatch.setattr(settings, "ENABLE_CONVERSATION_COMPRESSION", True)
        key = _agent(db)["key"]
        body = {"api_key": key, "share_link_id": _link(db, _chat(db), key)}
        visitor = _Visitor()
        _, conversation_id, _ = visitor.ask("first", **body)
        visitor.ask("broken", conversation_id=conversation_id, fail=True, answer="", **body)

        visitor.ask("next", conversation_id=conversation_id, **body)

        assert _turns(visitor.history) == [("q0", "a0"), ("q1", "a1"), ("first", "re: first")]

    def _visit_with_a_failed_turn(self, db, monkeypatch, *, question: str = "broken"):
        """A visit whose second turn failed; returns the visitor, its chat, the request body and the turns."""
        monkeypatch.setattr(settings, "ENABLE_CONVERSATION_COMPRESSION", True)
        key = _agent(db)["key"]
        body = {"api_key": key, "share_link_id": _link(db, _chat(db), key)}
        visitor = _Visitor()
        _, conversation_id, _ = visitor.ask("first", **body)
        visitor.ask(question, conversation_id=conversation_id, fail=True, answer="", **body)
        return visitor, conversation_id, body, ConversationsRepository(db).get_messages(conversation_id)

    @staticmethod
    def _save_points(db, conversation_id: str, *points: dict) -> None:
        points = [{"compressed_token_count": 5, "history_snapshot": NO_SNAPSHOT, **point} for point in points]
        ConversationsRepository(db).update_compression_metadata(conversation_id, "olga", {
            "is_compressed": True, "last_compression_at": points[-1]["timestamp"], "compression_points": points,
        })

    @pytest.mark.parametrize("linked_by", ["turn_message_id", "turn_index"])
    def test_a_summary_of_the_failed_turns_work_is_not_used(self, db, monkeypatch, linked_by):
        """A turn that compressed while it ran, then failed, leaves its tool work in the saved point."""
        visitor, conversation_id, body, turns = self._visit_with_a_failed_turn(db, monkeypatch)
        link = {"turn_message_id": str(turns[1]["id"])} if linked_by == "turn_message_id" else {"turn_index": 1}
        self._save_points(
            db, conversation_id,
            {"query_index": 0, "compressed_summary": "FAILED WORK", "timestamp": "2020-01-01T00:00:00+00:00", **link},
        )

        visitor.ask("next", conversation_id=conversation_id, **body)

        assert not getattr(visitor.processor, "compressed_summary", None)
        assert _turns(visitor.history) == [("q0", "a0"), ("q1", "a1"), ("first", "re: first")]

    def test_an_earlier_summary_takes_its_place(self, db, monkeypatch):
        visitor, conversation_id, body, turns = self._visit_with_a_failed_turn(db, monkeypatch)
        self._save_points(
            db, conversation_id,
            {"query_index": 0, "compressed_summary": "first turn", "timestamp": "2020-01-01T00:00:00+00:00"},
            {"query_index": 0, "compressed_summary": "FAILED WORK", "timestamp": "2020-01-02T00:00:00+00:00",
             "turn_index": 1, "turn_message_id": str(turns[1]["id"])},
        )

        visitor.ask("next", conversation_id=conversation_id, **body)

        assert visitor.processor.compressed_summary == "first turn"
        assert str(visitor.processor.last_compression_at) == "2020-01-01T00:00:00+00:00"
        assert _turns(visitor.history) == [("q0", "a0"), ("q1", "a1")]

    @pytest.mark.parametrize("mid_turn", [False, True])
    @pytest.mark.parametrize("left_out", [False, True])
    def test_a_summary_past_the_failed_turn_counts_only_when_it_left_the_turn_out(
        self, db, monkeypatch, mid_turn, left_out
    ):
        """A page that lost the stream retries while the turn still runs: a summary made then holds its question."""
        visitor, conversation_id, body, turns = self._visit_with_a_failed_turn(db, monkeypatch)
        visitor.ask("retried", conversation_id=conversation_id, **body)
        retried = ConversationsRepository(db).get_messages(conversation_id)[2]
        self._save_points(db, conversation_id, {
            # Dated after the failure either way: it says nothing about what the summary's read saw.
            "compressed_summary": "the visit so far", "timestamp": "2099-01-01T00:00:00+00:00",
            **({"query_index": 0, "turn_index": 2, "turn_message_id": str(retried["id"])}
               if mid_turn else {"query_index": 1}),
            **({"excluded_failed": [str(turns[1]["id"])]} if left_out else {}),
        })

        visitor.ask("next", conversation_id=conversation_id, **body)

        summary = getattr(visitor.processor, "compressed_summary", None)
        if left_out:
            assert summary == "the visit so far"
            assert _turns(visitor.history) == [("q0", "a0"), ("q1", "a1"), ("retried", "re: retried")]
        else:
            assert not summary
            assert _turns(visitor.history) == [
                ("q0", "a0"), ("q1", "a1"), ("first", "re: first"), ("retried", "re: retried")
            ]

    def test_a_summary_without_a_turn_answered_after_all_is_not_used(self, db, monkeypatch):
        """A failed turn can still be answered (a resume tried again), and the summary lacks it."""
        visitor, conversation_id, body, turns = self._visit_with_a_failed_turn(db, monkeypatch)
        self._save_points(db, conversation_id, {
            "compressed_summary": "the visit so far", "timestamp": "2099-01-01T00:00:00+00:00", "query_index": 1,
            "excluded_failed": [str(turns[1]["id"])],
        })
        db.execute(text("UPDATE conversation_messages SET status = 'complete', message_metadata = '{}', "
                        "response = 'late' WHERE id = :id"), {"id": turns[1]["id"]})

        visitor.ask("next", conversation_id=conversation_id, **body)

        assert not getattr(visitor.processor, "compressed_summary", None)
        assert _turns(visitor.history)[2:] == [("first", "re: first"), ("broken", "late")]

    @pytest.mark.parametrize("link", [{}, {"turn_index": 2, "turn_message_id": str(uuid.uuid4())}])
    def test_a_summary_that_cannot_say_what_it_read_is_not_used(self, db, monkeypatch, link):
        """A point that lists no failed turn left none out, so it may hold the failed question."""
        visitor, conversation_id, body, _ = self._visit_with_a_failed_turn(db, monkeypatch)
        self._save_points(db, conversation_id, {
            "query_index": 1, "compressed_summary": "the visit so far", "timestamp": "2099-01-01T00:00:00+00:00", **link,
        })

        visitor.ask("next", conversation_id=conversation_id, **body)

        assert not getattr(visitor.processor, "compressed_summary", None)
        assert _turns(visitor.history) == [("q0", "a0"), ("q1", "a1"), ("first", "re: first")]

    @staticmethod
    def _set_status(db, turn_id, status: str) -> None:
        # The row's ``updated_at`` is this transaction's start, so it is always older than any read here:
        # a failure still being committed when a read ran is dated before that read.
        db.execute(text("UPDATE conversation_messages SET status = :status, message_metadata = '{}' WHERE id = :id"),
                   {"status": status, "id": turn_id})

    @staticmethod
    @contextmanager
    def _summaries(*replies, over_the_limit: bool = True):
        """Compress with a stand-in model that gives ``replies`` (texts, or callables of its messages)."""
        left, prompts = list(replies), []

        def _gen(*_args, messages, **_kwargs) -> str:
            prompts.append(str(messages))
            reply = left.pop(0)
            return f"<summary>{reply() if callable(reply) else reply}</summary>"

        module = "docsgpt.api.answer.services.compression"
        llm = MagicMock(model_id="m")
        llm.gen.side_effect = _gen
        with patch(f"{module}.orchestrator.LLMCreator.create_llm", return_value=llm), patch(
            f"{module}.orchestrator.get_provider_from_model_id", return_value="openai"
        ), patch(f"{module}.orchestrator.get_api_key_for_provider", return_value="k"), patch(
            f"{module}.threshold_checker.CompressionThresholdChecker.should_compress", return_value=over_the_limit
        ):
            yield prompts

    @staticmethod
    def _saved_points(db, conversation_id: str) -> list[dict]:
        stored = ConversationsRepository(db).get_any(conversation_id, "olga")["compression_metadata"]
        return stored["compression_points"]

    @pytest.mark.parametrize("fails_after_the_read", [True, False])
    def test_a_turn_the_summary_read_as_running_is_not_in_later_history(
        self, db, monkeypatch, fails_after_the_read
    ):
        """The retry reads the visit, a model summarizes it, and only then does the first turn's failure commit."""
        visitor, conversation_id, body, turns = self._visit_with_a_failed_turn(db, monkeypatch)
        broken = turns[1]["id"]
        self._set_status(db, broken, "pending" if fails_after_the_read else "failed")

        def _fail_meanwhile() -> str:
            self._set_status(db, broken, "failed")
            return "ok"

        with self._summaries(_fail_meanwhile) as prompts:
            visitor.ask("retried", conversation_id=conversation_id, **body)
        assert len(prompts) == 1 and ("broken" in prompts[0]) is fails_after_the_read
        [point] = self._saved_points(db, conversation_id)
        assert point.get("excluded_failed") == (None if fails_after_the_read else [str(broken)])

        # Used on every later turn, without another summary, or on none.
        for question in ("next", "after that"):
            with self._summaries(over_the_limit=False):
                visitor.ask(question, conversation_id=conversation_id, **body)
            summary = getattr(visitor.processor, "compressed_summary", None)
            assert summary == (None if fails_after_the_read else "ok")
            assert (("first", "re: first") in _turns(visitor.history)) is fails_after_the_read
            assert "broken" not in [prompt for prompt, _ in _turns(visitor.history)]

    def test_a_second_failure_replaces_the_summary_once(self, db, monkeypatch):
        """The next summary lists both failed turns, even in the same words, and stays in use."""
        visitor, conversation_id, body, turns = self._visit_with_a_failed_turn(db, monkeypatch)
        visitor.ask("slow", conversation_id=conversation_id, **body)
        slow = ConversationsRepository(db).get_messages(conversation_id)[2]["id"]
        self._set_status(db, slow, "streaming")
        with self._summaries("ok"):
            visitor.ask("retried", conversation_id=conversation_id, **body)
        self._set_status(db, slow, "failed")
        # The retry is out of the way, so the second summary ends at the same turn as the first.
        db.execute(text("DELETE FROM conversation_messages WHERE conversation_id = :id AND position > 2"),
                   {"id": conversation_id})

        with self._summaries("ok") as prompts:
            visitor.ask("again", conversation_id=conversation_id, **body)

        assert len(prompts) == 1 and "slow" not in prompts[0] and "broken" not in prompts[0]
        failed = [str(turns[1]["id"]), str(slow)]
        assert [point["excluded_failed"] for point in self._saved_points(db, conversation_id)] == [failed[:1], failed]
        with self._summaries(over_the_limit=False):
            visitor.ask("next", conversation_id=conversation_id, **body)
        assert visitor.processor.compressed_summary == "ok"
        assert _turns(visitor.history)[2:] == [("again", "re: again")]

    @pytest.mark.parametrize("older_left_it_out", [True, False])
    def test_a_summary_builds_only_on_one_that_left_the_failed_turn_out(self, db, monkeypatch, older_left_it_out):
        visitor, conversation_id, body, turns = self._visit_with_a_failed_turn(db, monkeypatch)
        visitor.ask("retried", conversation_id=conversation_id, **body)
        failed = [str(turns[1]["id"])]
        self._save_points(db, conversation_id, {
            "compressed_summary": "OLDER", "timestamp": "2099-01-01T00:00:00+00:00", "query_index": 1,
            **({"excluded_failed": failed} if older_left_it_out else {}),
        })

        with self._summaries("newer") as prompts:
            visitor.ask("again", conversation_id=conversation_id, **body)

        assert ("OLDER" in prompts[0]) is older_left_it_out
        assert ("re: first" in prompts[0]) is not older_left_it_out
        assert self._saved_points(db, conversation_id)[-1]["excluded_failed"] == failed
        with self._summaries(over_the_limit=False):
            visitor.ask("next", conversation_id=conversation_id, **body)
        assert visitor.processor.compressed_summary == "newer"

    def test_an_older_summary_of_a_later_turns_work_is_not_used(self, db, monkeypatch):
        """Saved without the failed turns its turn left out, so it may hold the failed question."""
        visitor, conversation_id, body, _ = self._visit_with_a_failed_turn(db, monkeypatch)
        visitor.ask("retried", conversation_id=conversation_id, **body)
        retried = ConversationsRepository(db).get_messages(conversation_id)[2]
        self._save_points(db, conversation_id, {
            "query_index": 0, "turn_index": 2, "turn_message_id": str(retried["id"]),
            "compressed_summary": "the visit so far", "timestamp": "2099-01-02T00:00:00+00:00",
        })

        visitor.ask("next", conversation_id=conversation_id, **body)

        assert not getattr(visitor.processor, "compressed_summary", None)
        assert _turns(visitor.history)[2:] == [("first", "re: first"), ("retried", "re: retried")]

    @pytest.mark.parametrize("built_on_a_summary", [False, True])
    @pytest.mark.parametrize("failed", ["before_the_read", "before_the_row"])
    def test_a_turn_that_fails_before_the_retrys_row_exists_is_not_in_later_history(
        self, db, monkeypatch, failed, built_on_a_summary
    ):
        """The retry reads the visit, its row is created later, and its tool work is summarized after that."""
        visitor, conversation_id, body, turns = self._visit_with_a_failed_turn(db, monkeypatch)
        in_the_read = failed == "before_the_row"
        self._set_status(db, turns[1]["id"], "pending" if in_the_read else "failed")

        def _summarize_tool_work(processor) -> None:
            self._set_status(db, turns[1]["id"], "failed")
            _compress_mid_turn(db, conversation_id, processor)

        replies = ["ok"] * built_on_a_summary + ["work done"]
        with self._summaries(*replies, over_the_limit=built_on_a_summary):
            visitor.ask("retried", conversation_id=conversation_id, work=_summarize_tool_work, **body)
        points = self._saved_points(db, conversation_id)
        assert [point["compressed_summary"] for point in points] == replies
        left_out = None if in_the_read else [str(turns[1]["id"])]
        assert [point.get("excluded_failed") for point in points] == [left_out] * len(points)

        visitor.ask("next", conversation_id=conversation_id, **body)

        summary = getattr(visitor.processor, "compressed_summary", None)
        if in_the_read:
            assert not summary
            assert ("first", "re: first") in _turns(visitor.history)
        else:
            assert summary == "work done"
        assert ("retried", "re: retried") in _turns(visitor.history)
        assert "broken" not in [prompt for prompt, _ in _turns(visitor.history)]

    @pytest.mark.parametrize("compressed", [True, False])
    def test_a_turn_records_what_the_history_it_uses_left_out(self, db, monkeypatch, compressed):
        """The visit is read twice: by the turn, then by the compression check, whose turns are used if it works."""
        visitor, conversation_id, body, turns = self._visit_with_a_failed_turn(db, monkeypatch)
        broken = turns[1]["id"]
        self._set_status(db, broken, "pending")
        orchestrator = "docsgpt.api.answer.services.compression.orchestrator.CompressionOrchestrator"
        check = CompressionOrchestrator.compress_if_needed

        def _fail_between(self_, **kwargs):
            TestAFailedTurnsRetry._set_status(db, broken, "failed")
            return check(self_, **kwargs) if compressed else CompressionResult.failure("no")

        with patch(f"{orchestrator}.compress_if_needed", _fail_between):
            visitor.ask("retried", conversation_id=conversation_id, **body)

        assert ("broken" in [prompt for prompt, _ in _turns(visitor.history)]) is not compressed
        assert visitor.processor.excluded_failed == ([str(broken)] if compressed else [])

    def test_a_summary_made_without_the_link_is_not_used_when_a_turn_failed(self, db, monkeypatch):
        """Asked with the key alone, a question replays the failed turn, so a summary made then holds it."""
        visitor, conversation_id, body, _ = self._visit_with_a_failed_turn(db, monkeypatch)
        with self._summaries("ok") as prompts:
            visitor.ask("keyed", conversation_id=conversation_id, api_key=body["api_key"])
        assert "broken" in prompts[0]
        assert visitor.processor.compressed_summary == "ok"

        visitor.ask("next", conversation_id=conversation_id, **body)

        assert not getattr(visitor.processor, "compressed_summary", None)
        assert _turns(visitor.history)[2:] == [("first", "re: first"), ("keyed", "re: keyed")]

    @pytest.mark.parametrize("answered_since", [False, True])
    def test_a_visits_summary_is_not_used_when_the_failed_turn_is_replayed(self, db, monkeypatch, answered_since):
        """Asked with the key alone, a question replays failed turns, which the summary of a visit lacks."""
        visitor, conversation_id, body, turns = self._visit_with_a_failed_turn(db, monkeypatch)
        with self._summaries("ok"):
            visitor.ask("retried", conversation_id=conversation_id, **body)
        [point] = self._saved_points(db, conversation_id)
        assert (point["query_index"], point["excluded_failed"]) == (1, [str(turns[1]["id"])])
        if answered_since:
            self._set_status(db, turns[1]["id"], "complete")

        visitor.ask("keyed", conversation_id=conversation_id, api_key=body["api_key"])

        assert not getattr(visitor.processor, "compressed_summary", None)
        assert [prompt for prompt, _ in _turns(visitor.history)] == ["first", "broken", "retried"]

        # The visit goes on with its own summary while the turn is still a failed one.
        visitor.ask("next", conversation_id=conversation_id, **body)
        assert getattr(visitor.processor, "compressed_summary", None) == (None if answered_since else "ok")

    def test_a_summary_made_without_the_link_does_not_build_on_a_visits(self, db, monkeypatch):
        """The new one holds every turn, and each kind of question then uses its own."""
        visitor, conversation_id, body, _ = self._visit_with_a_failed_turn(db, monkeypatch)
        with self._summaries("of the visit"):
            visitor.ask("retried", conversation_id=conversation_id, **body)

        with self._summaries("of every turn") as prompts:
            visitor.ask("keyed", conversation_id=conversation_id, api_key=body["api_key"])

        assert "of the visit" not in prompts[0] and "broken" in prompts[0] and "re: first" in prompts[0]
        assert "excluded_failed" not in self._saved_points(db, conversation_id)[-1]
        for asked, summary in (({"api_key": body["api_key"]}, "of every turn"), (body, "of the visit")):
            with self._summaries(over_the_limit=False):
                visitor.ask("next", conversation_id=conversation_id, **asked)
            assert visitor.processor.compressed_summary == summary

    @pytest.mark.parametrize("point", [
        {"query_index": 0, "excluded_failed": ["broken"]},
        {"query_index": 0, "turn_index": 2, "excluded_failed": ["broken"]},
        {"query_index": 1, "excluded_failed": ["a turn no longer in the chat"]},
        {"query_index": 1, "excluded_failed": []},
        {"query_index": 1},
    ])
    def test_a_summary_that_lacks_no_turn_it_covers_is_used_without_the_link(self, db, monkeypatch, point):
        """A turn left out past ``query_index`` is replayed word for word, so it is not missing."""
        visitor, conversation_id, body, turns = self._visit_with_a_failed_turn(db, monkeypatch)
        if "excluded_failed" in point:
            left_out = [str(turns[1]["id"]) if turn == "broken" else turn for turn in point["excluded_failed"]]
            point = {**point, "excluded_failed": left_out}
        self._save_points(db, conversation_id, {
            "compressed_summary": "so far", "timestamp": "2099-01-01T00:00:00+00:00", **point,
        })

        visitor.ask("keyed", conversation_id=conversation_id, api_key=body["api_key"])

        assert visitor.processor.compressed_summary == "so far"
        assert [prompt for prompt, _ in _turns(visitor.history)] == ["broken"][point["query_index"]:]

    def test_an_earlier_summary_with_every_turn_takes_the_place_of_a_visits(self, db, monkeypatch):
        """The turns past it are whole only up to one still being answered."""
        visitor, conversation_id, body, turns = self._visit_with_a_failed_turn(db, monkeypatch)
        visitor.ask("retried", conversation_id=conversation_id, **body)
        self._set_status(db, turns[1]["id"], "streaming")
        self._save_points(
            db, conversation_id,
            {"query_index": 0, "compressed_summary": "first turn", "timestamp": "2020-01-01T00:00:00+00:00"},
            {"query_index": 2, "compressed_summary": "the visit", "timestamp": "2020-01-02T00:00:00+00:00",
             "excluded_failed": [str(turns[1]["id"])]},
        )

        visitor.ask("keyed", conversation_id=conversation_id, api_key=body["api_key"])

        assert visitor.processor.compressed_summary == "first turn"
        assert [prompt for prompt, _ in _turns(visitor.history)] == ["broken", "retried"]
        assert visitor.processor.history_bound == 0

    def _chained_visit(self, db, monkeypatch, *, compressed: bool = False):
        """A visit with a failed second turn and a third the provider stored a transcript of, without the failed one."""
        visitor, conversation_id, body, turns = self._visit_with_a_failed_turn(db, monkeypatch)
        with self._summaries("ok", over_the_limit=compressed):
            visitor.ask("retried", conversation_id=conversation_id, work=_stored_response, **body)
        return visitor, conversation_id, body, turns

    @pytest.mark.parametrize("history", ["summary", "raw", "compression_off", "compression_failed", "check_raised"])
    @pytest.mark.parametrize("resource", [StreamResource, AnswerResource])
    @pytest.mark.parametrize("answered_since", [False, True])
    def test_a_replayed_failed_turn_is_not_lost_to_the_stored_transcript(
        self, db, monkeypatch, history, resource, answered_since
    ):
        """The transcript behind the visit's last answer lacks the failed turn a question by key alone replays."""
        visitor, conversation_id, body, turns = self._chained_visit(db, monkeypatch, compressed=history == "summary")
        if answered_since:
            self._set_status(db, turns[1]["id"], "complete")
        check = {
            "compression_failed": {"return_value": CompressionResult.failure("no")},
            "check_raised": {"side_effect": RuntimeError("no")},
        }.get(history)
        monkeypatch.setattr(settings, "ENABLE_CONVERSATION_COMPRESSION", history != "compression_off")
        visitor.resource = resource

        with patch(f"{PROCESSOR}.CompressionOrchestrator.compress_if_needed", **check) if check else nullcontext():
            visitor.ask("keyed", conversation_id=conversation_id, api_key=body["api_key"], work=_stored_response)

        assert [prompt for prompt, _ in _turns(visitor.history)] == ["first", "broken", "retried"]
        assert not _chains(visitor.processor)

        # Its own answer was made with every turn, so the next one like it goes on from there.
        visitor.ask("keyed again", conversation_id=conversation_id, api_key=body["api_key"])
        assert _chains(visitor.processor)

    def test_v1_replays_the_failed_turn_too(self, db, monkeypatch):
        """``/v1`` reads the visit without the link, as any question by key alone does."""
        _, conversation_id, body, _ = self._chained_visit(db, monkeypatch)
        _, processor = _ask_v1(db, body["api_key"], conversation_id=conversation_id)
        assert [prompt for prompt, _ in _turns(processor.history)] == ["first", "broken", "retried"]
        assert not _chains(processor)

    @pytest.mark.parametrize("compression", [True, False])
    def test_a_visit_goes_on_from_its_own_transcript(self, db, monkeypatch, compression):
        visitor, conversation_id, body, _ = self._chained_visit(db, monkeypatch)
        monkeypatch.setattr(settings, "ENABLE_CONVERSATION_COMPRESSION", compression)
        visitor.ask("next", conversation_id=conversation_id, **body)
        assert _chains(visitor.processor)

    def test_a_visit_goes_on_from_the_turn_that_compressed_it(self, db, monkeypatch):
        visitor, conversation_id, body, _ = self._chained_visit(db, monkeypatch, compressed=True)
        visitor.ask("next", conversation_id=conversation_id, **body)
        assert visitor.processor.compressed_summary == "ok"
        assert _chains(visitor.processor)

    @pytest.mark.parametrize("compression", [True, False])
    def test_a_visit_does_not_go_on_from_a_transcript_with_the_failed_turn(self, db, monkeypatch, compression):
        """The turn asked by key alone sent the failed one, which the visit leaves out."""
        visitor, conversation_id, body, _ = self._visit_with_a_failed_turn(db, monkeypatch)
        monkeypatch.setattr(settings, "ENABLE_CONVERSATION_COMPRESSION", compression)
        visitor.ask("keyed", conversation_id=conversation_id, api_key=body["api_key"], work=_stored_response)
        visitor.ask("next", conversation_id=conversation_id, **body)
        assert "broken" not in [prompt for prompt, _ in _turns(visitor.history)]
        assert not _chains(visitor.processor)

    @pytest.mark.parametrize("change", ["fails_later", "answered_after_all"])
    def test_a_visit_does_not_go_on_when_an_earlier_turns_outcome_changed(self, db, monkeypatch, change):
        """What the stored transcript left out is what had failed when its turn read the visit, not what has now."""
        visitor, conversation_id, body, turns = self._visit_with_a_failed_turn(db, monkeypatch)
        before, after = ("pending", "failed") if change == "fails_later" else ("failed", "complete")
        self._set_status(db, turns[1]["id"], before)
        visitor.ask("retried", conversation_id=conversation_id, work=_stored_response, **body)
        self._set_status(db, turns[1]["id"], after)
        visitor.ask("next", conversation_id=conversation_id, **body)
        assert not _chains(visitor.processor)

    def test_a_failure_after_the_stored_transcript_changes_nothing(self, db, monkeypatch):
        """The failed turn is no part of what came before it, so its retry goes on from the turn before."""
        key = _agent(db)["key"]
        body = {"api_key": key, "share_link_id": _link(db, _chat(db), key)}
        visitor = _Visitor()
        _, conversation_id, _ = visitor.ask("first", work=_stored_response, **body)
        visitor.ask("broken", conversation_id=conversation_id, fail=True, answer="", **body)
        visitor.ask("broken", conversation_id=conversation_id, **body)
        assert _chains(visitor.processor)

    def test_the_failed_turns_size_does_not_start_a_compression(self, db, monkeypatch):
        """Counted, a long failed question would summarize a chat that is nowhere near the limit."""
        visitor, conversation_id, body, _ = self._visit_with_a_failed_turn(
            db, monkeypatch, question="broken" + " word" * 400
        )
        monkeypatch.setattr(StreamProcessor, "_history_token_limit", lambda self: 200)

        with patch(
            "docsgpt.api.answer.services.compression.orchestrator.CompressionOrchestrator._perform_compression",
            return_value=CompressionResult.failure("not wanted"),
        ) as compress:
            visitor.ask("next", conversation_id=conversation_id, **body)

        compress.assert_not_called()
        assert _turns(visitor.history) == [("q0", "a0"), ("q1", "a1"), ("first", "re: first")]


@pytest.mark.unit
class TestASummaryThatHoldsTheSnapshot:
    """A turn summarized while it is answered puts the link's snapshot into the saved summary."""

    save_points = staticmethod(TestAFailedTurnsRetry._save_points)
    saved_points = staticmethod(TestAFailedTurnsRetry._saved_points)
    summaries = staticmethod(TestAFailedTurnsRetry._summaries)
    OWN = [("first", "re: first"), ("second", "re: second")]

    @pytest.fixture
    def visit(self, db, monkeypatch):
        """A visit of two turns; the second one's history and work, the snapshot included, are in a saved summary."""
        monkeypatch.setattr(settings, "ENABLE_CONVERSATION_COMPRESSION", True)
        agent = _agent(db)
        shared = _chat(db)
        links = {"here": _link(db, shared, agent["key"]),
                 "there": _link(db, _chat(db, turns=[("other", "chat")]), agent["key"], first_n=1)}
        visit = SimpleNamespace(key=agent["key"], agent_id=str(agent["id"]), shared=shared, visitor=_Visitor(), links=links)
        _, visit.id, _ = self._ask(visit, "first", "here")
        with self.summaries("old snapshot", over_the_limit=False) as prompts:
            self._ask(visit, "second", "here", work=lambda processor: self._mid_turn(db, visit, processor))
        assert "a1" in prompts[0]
        return visit

    @staticmethod
    def _mid_turn(db, visit, processor):
        _compress_mid_turn(db, visit.id, processor)
        return _stored_response(processor)

    @staticmethod
    def _ask(visit, question, link, **kwargs):
        body = {"share_link_id": visit.links[link]} if link else {}
        if getattr(visit, "id", None):
            body["conversation_id"] = visit.id
        return visit.visitor.ask(question, api_key=visit.key, **body, **kwargs)

    @staticmethod
    def _edit(db, visit):
        turn = ConversationsRepository(db).get_messages(visit.shared)[1]
        db.execute(text("UPDATE conversation_messages SET response = 'fixed' WHERE id = :id"), {"id": str(turn["id"])})

    @staticmethod
    def _summary(visit):
        return getattr(visit.visitor.processor, "compressed_summary", None)

    @pytest.mark.parametrize("resource", [StreamResource, AnswerResource])
    @pytest.mark.parametrize("change", ["none", "edited", "there", None])
    def test_is_used_only_with_that_snapshot(self, db, visit, change, resource):
        visit.visitor.resource = resource
        if change == "edited":
            self._edit(db, visit)
        link = "here" if change in ("none", "edited") else change

        self._ask(visit, "third", link)

        snapshot = {"none": [("q0", "a0"), ("q1", "a1")], "edited": [("q0", "a0"), ("q1", "fixed")],
                    "there": [("other", "chat")], None: []}[change]
        if change == "none":
            assert self._summary(visit) == "old snapshot"
            assert _turns(visit.visitor.history) == [*snapshot, self.OWN[1]]
        else:
            assert not self._summary(visit)
            assert _turns(visit.visitor.history) == [*snapshot, *self.OWN]
        assert _chains(visit.visitor.processor) is (change == "none")

    def test_is_used_again_once_the_visit_returns_to_the_link(self, db, visit):
        self._ask(visit, "third", None)
        self._ask(visit, "fourth", "here")
        assert self._summary(visit) == "old snapshot"

    def test_v1_does_not_use_it(self, db, visit):
        _, processor = _ask_v1(db, visit.key, conversation_id=visit.id)
        assert not processor.compressed_summary
        assert _turns(processor.history) == self.OWN

    def test_a_first_questions_summary_holds_it_too(self, db, monkeypatch):
        """No stored turn is read then, only the snapshot."""
        monkeypatch.setattr(settings, "ENABLE_CONVERSATION_COMPRESSION", True)
        key = _agent(db)["key"]
        body = {"api_key": key, "share_link_id": _link(db, _chat(db), key)}
        visitor = _Visitor()

        def _summarize(_processor) -> None:
            [visit] = [c for c in db.execute(text("SELECT id::text FROM conversations WHERE visibility = 'hidden'"))]
            _compress_mid_turn(db, visit[0], visitor.processor)

        with self.summaries("old snapshot"):
            _, conversation_id, _ = visitor.ask("first", work=_summarize, **body)
        visitor.ask("second", conversation_id=conversation_id, **body)
        assert visitor.processor.compressed_summary == "old snapshot"
        visitor.ask("third", conversation_id=conversation_id, api_key=key)
        assert not visitor.processor.compressed_summary

    @pytest.mark.parametrize("newer", ["between_turns", "mid_turn"])
    def test_a_summary_built_on_it_holds_it_as_well(self, db, visit, newer):
        with self.summaries("newer", over_the_limit=newer == "between_turns") as prompts:
            work = None if newer == "between_turns" else (lambda p: _compress_mid_turn(db, visit.id, p))
            self._ask(visit, "third", "here", work=work)
        assert "old snapshot" in prompts[0]
        assert [p["compressed_summary"] for p in self.saved_points(db, visit.id)] == ["old snapshot", "newer"]

        self._ask(visit, "fourth", "here")
        assert self._summary(visit) == "newer"
        self._ask(visit, "fifth", None)
        assert not self._summary(visit)

    def test_a_new_summary_does_not_build_on_another_snapshots(self, db, visit):
        """The same words with another snapshot are a point of their own, and each question finds its own."""
        self._edit(db, visit)
        with self.summaries("new snapshot", over_the_limit=False) as prompts:
            self._ask(visit, "third", "here", work=lambda p: _compress_mid_turn(db, visit.id, p))
        assert "old snapshot" not in prompts[0] and "fixed" in prompts[0] and "re: first" in prompts[0]
        self._ask(visit, "fourth", "here")
        assert self._summary(visit) == "new snapshot"

    def test_a_summary_of_the_visits_own_turns_goes_with_any_snapshot(self, db, visit):
        """Made between turns, it holds no snapshot, whichever link or key asked."""
        with self.summaries("own turns") as prompts:
            self._ask(visit, "third", None)
        assert "old snapshot" not in prompts[0] and "re: first" in prompts[0]
        for link in ("here", "there", None):
            self._ask(visit, "next", link)
            assert self._summary(visit) == "own turns"

    def test_an_earlier_summary_that_fits_takes_its_place(self, db, visit):
        held = self.saved_points(db, visit.id)[0]
        self.save_points(
            db, visit.id,
            {"query_index": 0, "compressed_summary": "first turn", "timestamp": "2020-01-01T00:00:00+00:00"}, held,
        )
        self._edit(db, visit)
        self._ask(visit, "third", "here")
        assert self._summary(visit) == "first turn"
        assert _turns(visit.visitor.history) == [("q0", "a0"), ("q1", "fixed"), self.OWN[1]]
        assert visit.visitor.processor.history_bound == 1

    def test_a_snapshot_left_only_in_the_summary_still_tells_the_transcripts_apart(self, db, visit):
        """No shared turn fits next to the summary, but the stored transcript has the snapshot all the same."""
        with patch.object(StreamProcessor, "_within_history_limit", lambda _self, history: history[-1:]):
            self._ask(visit, "third", "here", work=_stored_response)
            assert _turns(visit.visitor.history) == [self.OWN[1]]
            assert visit.visitor.processor.history_snapshot != NO_SNAPSHOT
        self._ask(visit, "fourth", None)
        assert not self._summary(visit)
        assert not _chains(visit.visitor.processor)

    def test_a_summary_with_no_shared_turn_in_it_goes_with_any_snapshot(self, db, monkeypatch):
        """The snapshot was cut to fit, so what the turn summarized has none of it."""
        monkeypatch.setattr(settings, "ENABLE_CONVERSATION_COMPRESSION", True)
        key = _agent(db)["key"]
        body = {"api_key": key, "share_link_id": _link(db, _chat(db), key)}
        visitor = _Visitor()
        _, conversation_id, _ = visitor.ask("first", **body)
        with patch.object(
            StreamProcessor, "_within_history_limit", lambda _self, history: history[-1:]
        ), self.summaries("own", over_the_limit=False):
            visitor.ask("second", conversation_id=conversation_id,
                        work=lambda p: _compress_mid_turn(db, conversation_id, p), **body)
        visitor.ask("third", conversation_id=conversation_id, api_key=key)
        assert visitor.processor.compressed_summary == "own"

    def test_a_turn_resumed_after_a_pause_records_what_it_began_with(self, db, visit):
        """The summary is made after the resume, whose agent has only the paused turn's state to go by."""
        self._edit(db, visit)

        def _resumed(processor) -> None:
            began = {"history_bound": processor.history_bound, "excluded_failed": processor.excluded_failed,
                     "history_snapshot": processor.history_snapshot}
            state = SimpleNamespace(attachments=[], llm=None, **began)
            saved = json.loads(json.dumps(BaseAgent.paused_turn_state(state)))
            self._edit(db, visit)
            _compress_mid_turn(db, visit.id, processor, SimpleNamespace(**{key: saved[key] for key in began}))

        with self.summaries("after the pause", over_the_limit=False):
            self._ask(visit, "third", "here", work=_resumed)
        self._ask(visit, "fourth", "here")
        assert self._summary(visit) == "after the pause"
        self._ask(visit, "fifth", "there")
        assert not self._summary(visit)

    @pytest.mark.parametrize("asked", ["here", "there", None, "v1"])
    @pytest.mark.parametrize("mid_turn", [True, False])
    def test_an_older_summary_that_does_not_say_is_not_used_in_a_visit(self, db, visit, asked, mid_turn):
        """It can hold a snapshot itself, or be built on a summary that did."""
        [point] = self.saved_points(db, visit.id)
        kept = ("query_index", "timestamp", *(("turn_index", "turn_message_id") if mid_turn else ()))
        self.save_points(db, visit.id, {
            "compressed_summary": "old snapshot", "history_snapshot": None, **{key: point[key] for key in kept},
        })
        if asked == "v1":
            _, processor = _ask_v1(db, visit.key, conversation_id=visit.id)
        else:
            self._ask(visit, "third", asked)
            processor = visit.visitor.processor
        assert not processor.compressed_summary
        assert _turns(processor.history)[-2:] == self.OWN

    @pytest.mark.parametrize("chat", ["listed", "of a key no link has", "of a read-only link's key"])
    def test_an_older_summary_that_does_not_say_is_used_in_any_other_chat(self, db, monkeypatch, chat):
        monkeypatch.setattr(settings, "ENABLE_CONVERSATION_COMPRESSION", True)
        agent = _agent(db)
        if chat != "of a key no link has":
            _link(db, _chat(db), agent["key"], promptable=chat == "listed")
        conversation_id = _chat(db, agent_id=str(agent["id"]), api_key=agent["key"],
                                visibility="listed" if chat == "listed" else "hidden")
        self.save_points(db, conversation_id, {
            "query_index": 0, "compressed_summary": "so far", "timestamp": "2020-01-01T00:00:00+00:00",
            "history_snapshot": None, "turn_index": 1,
        })
        processor = StreamProcessor(
            {"question": "q", "conversation_id": conversation_id}, {"sub": "olga"}
        )
        processor.initial_user_id = "olga"
        processor._load_conversation_history()
        assert processor.compressed_summary == "so far"
        assert _turns(processor.history) == [("q1", "a1")]

    def test_a_failed_check_uses_no_older_summary(self, db, visit):
        [point] = self.saved_points(db, visit.id)
        self.save_points(db, visit.id, {**point, "history_snapshot": None})
        with patch("docsgpt.api.user.sharing.snapshot.may_be_link_visit", side_effect=RuntimeError("db")):
            self._ask(visit, "third", None)
        assert not self._summary(visit)

    @pytest.mark.parametrize("recorded", [True, False])
    def test_a_background_continuation_does_not_use_it(self, db, visit, recorded):
        """It replays the visit's own turns, with no snapshot in front."""
        from docsgpt.background import continuation

        if not recorded:
            [point] = self.saved_points(db, visit.id)
            self.save_points(db, visit.id, {**point, "history_snapshot": None})
        repo = ConversationsRepository(db)
        with patch.object(continuation, "db_readonly", lambda: nullcontext(db)), patch(
            "docsgpt.agents.headless_runner.run_agent_headless"
        ) as run:
            continuation._run_turn(
                repo.get_any(visit.id, "olga"), repo.get_messages(visit.id), [{"title": "Done", "body": "ok"}],
                message_id=str(uuid.uuid4()),
            )
        sent = run.call_args.kwargs
        assert sent["compressed_summary"] is None
        assert _turns(sent["chat_history"]) == self.OWN
        assert "response_id" not in sent["chat_history"][-1]["metadata"]


@pytest.mark.unit
class TestHistoryLimits:
    def _visit(self, db, config=None):
        key = _agent(db, config=config)["key"]
        long = " word" * 400
        body = {"api_key": key, "share_link_id": _link(db, _chat(db, turns=[("q0", long), ("q1", "a1")]), key)}
        visitor = _Visitor()
        _, conversation_id, _ = visitor.ask("first", **body)
        visitor.ask("second", conversation_id=conversation_id, **body)
        return visitor

    def test_the_agents_history_limit_drops_the_oldest_shared_turns_first(self, db, monkeypatch):
        monkeypatch.setattr(StreamProcessor, "_history_token_limit", lambda self: 200)
        visitor = self._visit(db)
        assert _turns(visitor.history) == [("q1", "a1"), ("first", "re: first")]
        # Every stored turn is still there, so a summary made now may be saved.
        assert visitor.processor.history_bound == 0

    def test_a_context_limit_drops_them_too(self, db, monkeypatch):
        monkeypatch.setattr(StreamProcessor, "_context_window_limit", lambda self: 200)
        assert _turns(self._visit(db).history) == [("q1", "a1"), ("first", "re: first")]

    def test_a_dropped_stored_turn_unsets_the_saved_bound(self, db, monkeypatch):
        """A summary of a history missing a saved turn must not be stored as covering it."""
        key = _agent(db)["key"]
        body = {"api_key": key, "share_link_id": _link(db, _chat(db), key)}
        visitor = _Visitor()
        _, conversation_id, _ = visitor.ask("first", answer=" word" * 400, **body)
        visitor.ask("second", conversation_id=conversation_id, **body)
        monkeypatch.setattr(StreamProcessor, "_history_token_limit", lambda self: 200)

        visitor.ask("third", conversation_id=conversation_id, **body)

        assert _turns(visitor.history) == [("second", "re: second")]
        assert visitor.processor.history_bound is None

    def test_the_visits_turns_are_compressed_and_the_snapshot_kept(self, db, monkeypatch):
        monkeypatch.setattr(settings, "ENABLE_CONVERSATION_COMPRESSION", True)
        key = _agent(db)["key"]
        body = {"api_key": key, "share_link_id": _link(db, _chat(db), key)}
        visitor = _Visitor()
        _, conversation_id, _ = visitor.ask("first", **body)
        result = CompressionResult.success_from_existing("the visit so far", [])

        with patch(f"{PROCESSOR}.CompressionOrchestrator.compress_if_needed", return_value=result):
            visitor.ask("second", conversation_id=conversation_id, **body)

        assert visitor.processor.compressed_summary == "the visit so far"
        assert _turns(visitor.history) == [("q0", "a0"), ("q1", "a1")]


@pytest.mark.unit
class TestALinkThatCantBeUsed:
    def _refused(self, db, **body):
        before = _count(db, "conversations"), _count(db, "conversation_messages")
        status, _, code = _Visitor().ask("q", **body)
        assert (status, code) == (404, "share_link_not_found")
        assert (_count(db, "conversations"), _count(db, "conversation_messages")) == before

    def test_share_link_id_with_another_key_or_unknown_is_refused(self, db):
        key, other = _agent(db)["key"], _agent(db)["key"]
        link = _link(db, _chat(db), key)
        self._refused(db, api_key=other, share_link_id=link)
        self._refused(db, share_link_id=link, api_key=key[:-1])
        self._refused(db, api_key=key, share_link_id=str(uuid.uuid4()))
        self._refused(db, api_key=key, share_link_id="not-a-uuid")
        self._refused(db, api_key=key, share_link_id={"a": 1})

    def test_a_read_only_link_is_refused(self, db):
        key = _agent(db)["key"]
        self._refused(db, api_key=key, share_link_id=_link(db, _chat(db), key, promptable=False))

    def test_a_revoked_link_is_refused_mid_visit(self, db):
        key = _agent(db)["key"]
        link = _link(db, _chat(db), key)
        _, conversation_id, _ = _Visitor().ask("first", api_key=key, share_link_id=link)
        db.execute(text("DELETE FROM shared_conversations WHERE uuid = CAST(:id AS uuid)"), {"id": link})

        self._refused(db, api_key=key, share_link_id=link, conversation_id=conversation_id)

    def test_a_paused_link_is_refused(self, db, monkeypatch):
        key = _agent(db)["key"]
        link = _link(db, _chat(db), key)
        monkeypatch.setattr("docsgpt.api.user.sharing.routes.chat_link_paused", lambda conn, conversation: True)
        self._refused(db, api_key=key, share_link_id=link)

    def test_a_link_without_a_key_is_refused(self, db):
        link = _link(db, _chat(db), _agent(db)["key"])
        processor = StreamProcessor({"question": "q", "share_link_id": link}, {"sub": "olga"})
        with pytest.raises(ChatWorkspaceError) as refused:
            processor._configure_agent()
        assert (refused.value.status, refused.value.code) == (404, "share_link_not_found")


@pytest.mark.unit
class TestTheChatAKeyCarriesOn:
    def _refused(self, db, **body):
        before = _count(db, "conversation_messages")
        status, _, code = _Visitor().ask("q", **body)
        assert (status, code) == (404, "conversation_not_found")
        assert _count(db, "conversation_messages") == before

    def test_conversation_of_another_agent_of_the_same_owner_is_refused(self, db):
        agent, other = _agent(db), _agent(db)
        link = _link(db, _chat(db), agent["key"])
        theirs = _chat(db, agent_id=str(other["id"]), api_key=other["key"], visibility="hidden")
        self._refused(db, api_key=agent["key"], conversation_id=theirs, share_link_id=link)
        self._refused(db, api_key=agent["key"], conversation_id=theirs)

    def test_a_chat_without_an_agent_is_refused(self, db):
        self._refused(db, api_key=_agent(db)["key"], conversation_id=_chat(db, visibility="hidden"))

    def test_an_unknown_conversation_gets_the_same_answer(self, db):
        self._refused(db, api_key=_agent(db)["key"], conversation_id=str(uuid.uuid4()))

    def test_listed_conversation_is_refused_for_key_traffic(self, db):
        """With or without the link's id: whoever opened the link holds its key and can leave the id out."""
        agent = _agent(db)
        link = _link(db, _chat(db), agent["key"])
        owners = _chat(db, agent_id=str(agent["id"]), api_key=agent["key"], visibility="listed")
        self._refused(db, api_key=agent["key"], conversation_id=owners, share_link_id=link)
        self._refused(db, api_key=agent["key"], conversation_id=owners)

    def test_an_api_client_continues_the_chat_it_listed(self, db):
        """``visibility: "listed"`` is a documented option of the Agent API; its chats stay continuable."""
        key = _agent(db)["key"]
        visitor = _Visitor()
        _, conversation_id, _ = visitor.ask("first", api_key=key, visibility="listed")

        status, again, _ = visitor.ask("second", api_key=key, conversation_id=conversation_id, visibility="listed")

        assert (status, again) == (200, conversation_id)
        assert _turns(visitor.history) == [("first", "re: first")]

    def test_widget_key_traffic_continues_its_hidden_conversation(self, db):
        agent = _agent(db)
        # Another link of the owner's doesn't matter to a key it doesn't carry.
        _link(db, _chat(db), _agent(db)["key"])
        visitor = _Visitor()
        _, conversation_id, _ = visitor.ask("first", api_key=agent["key"])

        status, again, _ = visitor.ask("second", api_key=agent["key"], conversation_id=conversation_id)

        assert (status, again) == (200, conversation_id)
        assert _turns(visitor.history) == [("first", "re: first")]

    def test_a_rotated_key_continues_the_agents_chats(self, db):
        agent = _agent(db)
        chat = _chat(db, agent_id=str(agent["id"]), api_key="the-old-key", visibility="hidden")
        assert _Visitor().ask("q", api_key=agent["key"], conversation_id=chat)[0] == 200

    def test_widget_key_traffic_keeps_the_history_it_sends(self, db):
        visitor = _Visitor()
        visitor.ask("q", api_key=_agent(db)["key"], history=json.dumps([{"prompt": "p", "response": "r"}]))
        assert _turns(visitor.history) == [("p", "r")]

    @pytest.mark.parametrize("resource", [StreamResource, AnswerResource])
    def test_a_resume_by_key_is_checked_too(self, db, resource):
        agent = _agent(db)
        _link(db, _chat(db), agent["key"])
        owners = _chat(db, agent_id=str(agent["id"]), api_key=agent["key"], visibility="listed")
        actions = [{"call_id": "c1", "decision": "approved"}]
        with patch(
            "docsgpt.api.answer.services.continuation_service.ContinuationService.claim_state"
        ) as claim:
            status, _, code = _Visitor(resource).ask(
                "", api_key=agent["key"], conversation_id=owners, tool_actions=actions
            )
        assert (status, code) == (404, "conversation_not_found")
        claim.assert_not_called()

    def test_the_keys_letter_case_does_not_lift_the_rule(self, db):
        """Agent keys match in any letter case, so the check on the links must too."""
        agent = _agent(db)
        _link(db, _chat(db), agent["key"])
        owners = _chat(db, agent_id=str(agent["id"]), api_key=agent["key"], visibility="listed")
        self._refused(db, api_key=agent["key"].upper(), conversation_id=owners)

    def test_v1_answers_a_listed_chat_like_an_unknown_one(self, db):
        agent = _agent(db)
        _link(db, _chat(db), agent["key"])
        owners = _chat(db, agent_id=str(agent["id"]), api_key=agent["key"], visibility="listed")

        listed, _ = _ask_v1(db, agent["key"], conversation_id=owners)
        unknown, _ = _ask_v1(db, agent["key"], conversation_id=str(uuid.uuid4()))

        assert (listed.status_code, listed.json["error"]["code"]) == (400, "conversation_not_found")
        assert (unknown.status_code, unknown.json) == (listed.status_code, listed.json)


def _ask_v1(db, key: str, **body):
    """Post to the real ``/v1`` route; returns the response and the processor that got as far as an agent."""
    from docsgpt.api.v1.routes import v1_bp

    app = Flask(__name__)
    app.register_blueprint(v1_bp)
    built: list[StreamProcessor] = []

    @contextmanager
    def _yield():
        yield db

    def _create_agent(processor, **_kwargs):
        built.append(processor)
        raise RuntimeError("far enough")

    with patch("docsgpt.api.v1.routes.db_readonly", _yield), patch.object(
        StreamProcessor, "create_agent", _create_agent
    ), patch.object(StreamProcessor, "pre_fetch_docs", lambda *a, **kw: (None, None)), patch.object(
        StreamProcessor, "pre_fetch_tools", lambda *a: None
    ), patch.object(BaseAnswerResource, "setup_gate", lambda *a: None), patch.object(
        BaseAnswerResource, "check_usage", lambda *a, **kw: None
    ):
        response = app.test_client().post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={"messages": [{"role": "user", "content": "hi"}], **body},
        )
    return response, built[0] if built else None


def _file(conn, name: str = "plan.txt", owner: str = "olga", **fields) -> dict:
    handle = str(uuid.uuid4())
    return AttachmentsRepository(conn).create(
        owner, name, f"inputs/{handle}/{name}", content=f"text of {name}", legacy_mongo_id=handle, **fields
    )


def _send(conn, conversation_id: str, *files: dict) -> None:
    ConversationsRepository(conn).append_message(
        conversation_id, {"prompt": "see file", "response": "ok", "attachments": [str(f["id"]) for f in files]}
    )


def _zip(conn, *names: str, **fields) -> tuple[dict, ...]:
    """A finished zip upload: the zip's row, then one row per file unpacked from it."""
    bundle = _file(conn, "all.zip", metadata={"archive": {"status": "complete"}}, **fields)
    return bundle, *(
        _file(conn, name, metadata={"parent_attachment_id": str(bundle["id"]), "archive_index": index})
        for index, name in enumerate(names)
    )


def _names(rows: list[dict]) -> list[str]:
    return [row["filename"] for row in rows]


def _bytes_tools_load(db, attachments: list[dict], reference: str) -> bytes | None:
    """The original bytes ``code_executor`` loads for one of the turn's files, or None when it finds no such file."""
    from docsgpt.agents.tools import attachment_bridge
    from docsgpt.agents.tools.code_executor import CodeExecutorTool

    storage, loaded = MagicMock(), []
    storage.get_file.side_effect = lambda path: io.BytesIO(f"bytes of {path}".encode())

    @contextmanager
    def _yield():
        yield db

    def _persist(**kwargs):
        loaded.append(kwargs["data"])
        return {"artifact_id": str(uuid.uuid4())}

    config = {"attachments": attachments, "conversation_id": str(uuid.uuid4())}
    with patch.object(attachment_bridge, "db_readonly", _yield), patch.object(
        attachment_bridge.StorageCreator, "get_storage", return_value=storage
    ), patch.object(attachment_bridge, "persist_new_artifact", side_effect=_persist):
        CodeExecutorTool(config, user_id="olga")._bridge_chat_attachment(reference)
    return loaded[0] if loaded else None


@pytest.mark.unit
class TestTheFilesAKeyMayName:
    """The key reads files as the agent's owner, so an id seen on the shared page must not open the file."""

    @pytest.mark.parametrize("resource", [StreamResource, AnswerResource])
    @pytest.mark.parametrize("with_link", [True, False])
    @pytest.mark.parametrize("handle", ["id", "legacy_mongo_id"])
    def test_a_file_of_the_shared_chat_is_refused(self, db, resource, with_link, handle):
        key = _agent(db)["key"]
        shared, secret, own = _chat(db), _file(db), _file(db, "mine.txt")
        _send(db, shared, secret)
        body = {"api_key": key, **({"share_link_id": _link(db, shared, key)} if with_link else {})}
        if not with_link:
            _link(db, shared, key)
        visitor = _Visitor(resource)

        status, conversation_id, _ = visitor.ask("q", attachments=[secret[handle], own[handle]], **body)

        assert status == 200
        assert _names(visitor.processor.attachments) == ["mine.txt"]
        # Named like a file that isn't there.
        assert visitor.processor.missing_attachment_ids == [str(secret[handle])]
        # Nor is it stored with the visit, where a later turn would find it.
        stored = ConversationsRepository(db).get_messages(conversation_id)
        assert str(secret["id"]) not in [str(a) for m in stored for a in m.get("attachments") or []]

    def test_a_file_of_another_agents_chat_is_refused(self, db):
        key, other = _agent(db)["key"], _agent(db)
        secret = _file(db)
        _send(db, _chat(db, agent_id=str(other["id"]), api_key=other["key"], visibility="hidden"), secret)
        visitor = _Visitor()
        visitor.ask("q", api_key=key, share_link_id=_link(db, _chat(db), key), attachments=[str(secret["id"])])
        assert visitor.processor.attachments == []

    def test_a_file_on_both_the_visit_and_the_shared_chat_is_refused(self, db):
        """A visit that attached the id before this check existed doesn't keep the file."""
        agent = _agent(db)
        shared, secret = _chat(db), _file(db)
        visit = _chat(db, agent_id=str(agent["id"]), api_key=agent["key"], visibility="hidden")
        _send(db, shared, secret)
        _send(db, visit, secret)
        visitor = _Visitor()

        visitor.ask(
            "q", api_key=agent["key"], share_link_id=_link(db, shared, agent["key"]), conversation_id=visit,
            attachments=[str(secret["id"])],
        )

        assert visitor.processor.attachments == []
        assert visitor.processor.earlier_attachments == []

    @pytest.mark.parametrize("resource", [StreamResource, AnswerResource])
    def test_a_visitors_own_files_work_on_every_turn(self, db, resource):
        """Each route saves the file with its message: a later turn, and this rule, find it there."""
        key = _agent(db)["key"]
        body = {"api_key": key, "share_link_id": _link(db, _chat(db), key)}
        first, second = _file(db, "one.txt"), _file(db, "two.txt")
        visitor = _Visitor(resource)
        _, conversation_id, _ = visitor.ask("q", attachments=[first["legacy_mongo_id"]], **body)
        assert [row["content"] for row in visitor.processor.attachments] == ["text of one.txt"]

        visitor.ask("q", conversation_id=conversation_id, attachments=[first["id"], second["id"]], **body)

        assert _names(visitor.processor.attachments) == ["one.txt", "two.txt"]
        assert _names(visitor.processor.earlier_attachments) == ["one.txt"]

    @pytest.mark.parametrize("resource", [StreamResource, AnswerResource])
    @pytest.mark.parametrize("handle", ["id", "legacy_mongo_id"])
    @pytest.mark.parametrize("sent", ["zip", "member"])
    @pytest.mark.parametrize("named", ["zip", "member", "sibling"])
    def test_a_zip_and_its_files_are_refused_together(self, db, resource, handle, sent, named):
        """The zip's bytes hold every file in it, so none of them opens once one was sent elsewhere."""
        key = _agent(db)["key"]
        shared, own = _chat(db), _file(db, "mine.txt")
        rows = dict(zip(["zip", "member", "sibling"], _zip(db, "a.txt", "b.txt")))
        _send(db, shared, rows[sent])
        visitor = _Visitor(resource)

        _, conversation_id, _ = visitor.ask(
            "q", api_key=key, share_link_id=_link(db, shared, key), attachments=[rows[named][handle], own[handle]]
        )

        assert _names(visitor.processor.attachments) == ["mine.txt"]
        assert visitor.processor.missing_attachment_ids == [str(rows[named][handle])]
        stored = ConversationsRepository(db).get_messages(conversation_id)
        assert str(rows[named]["id"]) not in [str(a) for m in stored for a in m.get("attachments") or []]

    def test_tools_cannot_load_a_refused_file_through_its_zip(self, db):
        key = _agent(db)["key"]
        shared = _chat(db)
        bundle, member = _zip(db, "a.txt")
        link = _link(db, shared, key)
        visitor = _Visitor()

        visitor.ask("q", api_key=key, share_link_id=link, attachments=[str(bundle["id"])])
        loaded = _bytes_tools_load(db, visitor.processor.attachments, "all.zip")
        assert loaded == f"bytes of {bundle['upload_path']}".encode()

        _send(db, shared, member)
        visitor.ask("q", api_key=key, share_link_id=link, attachments=[str(bundle["id"])])
        assert _bytes_tools_load(db, visitor.processor.attachments, "all.zip") is None

    def test_a_visitors_own_zip_opens_next_to_the_owners_copy_of_it(self, db):
        key = _agent(db)["key"]
        shared = _chat(db)
        theirs, own = _zip(db, "a.txt", content_hash="z1"), _zip(db, "a.txt", content_hash="z1")
        _send(db, shared, theirs[1])
        visitor = _Visitor()

        visitor.ask(
            "q", api_key=key, share_link_id=_link(db, shared, key), attachments=[str(theirs[0]["id"]), str(own[0]["id"])]
        )

        assert [row["id"] for row in visitor.processor.attachments] == [own[0]["id"], own[1]["id"]]

    def test_a_zip_is_unchanged_for_its_owner_and_for_a_key_without_a_promptable_link(self, db):
        agent = _agent(db)
        shared = _chat(db)
        bundle, member = _zip(db, "a.txt")
        _send(db, shared, member)
        _link(db, shared, None, promptable=False)
        visitor = _Visitor()
        visitor.ask("q", api_key=agent["key"], attachments=[str(bundle["id"])])
        assert _names(visitor.processor.attachments) == ["all.zip", "a.txt"]

        _link(db, shared, agent["key"])
        owner = StreamProcessor({}, {"sub": "olga"})
        assert _names(owner._get_attachments_content([str(bundle["id"])], "olga")) == ["all.zip", "a.txt"]

    def test_a_failed_check_opens_no_file(self, db):
        key = _agent(db)["key"]
        visitor = _Visitor()
        with patch.object(AttachmentsRepository, "sent_outside_agents_hidden_chats", side_effect=RuntimeError("db")):
            visitor.ask(
                "q", api_key=key, share_link_id=_link(db, _chat(db), key), attachments=[str(_file(db)["id"])]
            )
        assert visitor.processor.attachments == []

    def test_a_key_without_a_promptable_link_is_unchanged(self, db):
        file = _file(db)
        _send(db, _chat(db), file)
        visitor = _Visitor()
        visitor.ask("q", api_key=_agent(db)["key"], attachments=[str(file["id"])])
        assert _names(visitor.processor.attachments) == ["plan.txt"]

    def test_a_resumes_added_file_is_checked_too(self, db):
        agent = _agent(db)
        shared, secret = _chat(db), _file(db)
        _send(db, shared, secret)
        _link(db, shared, agent["key"])
        visit = _chat(db, agent_id=str(agent["id"]), api_key=agent["key"], visibility="hidden")
        processor = StreamProcessor({"api_key": agent["key"], "conversation_id": visit}, None)
        processor.initial_user_id = "olga"
        processor._refuse_other_key_conversation("olga", str(agent["id"]))

        assert processor._resume_added_attachments(None, None, [str(secret["id"])]) == []

    def test_v1_refuses_it_too(self, db):
        key = _agent(db)["key"]
        shared, secret, own = _chat(db), _file(db), _file(db, "mine.txt")
        _send(db, shared, secret)
        _link(db, shared, key)

        _, processor = _ask_v1(db, key, docsgpt={"attachments": [str(secret["id"]), str(own["id"])]})

        assert _names(processor.attachments) == ["mine.txt"]

    @pytest.mark.parametrize("sent", [0, 1])
    def test_v1_refuses_a_zip_with_its_files(self, db, sent):
        key = _agent(db)["key"]
        shared, rows = _chat(db), _zip(db, "a.txt", "b.txt")
        _send(db, shared, rows[sent])
        _link(db, shared, key)

        _, processor = _ask_v1(db, key, docsgpt={"attachments": [str(row["id"]) for row in rows]})

        assert processor.attachments == []
        for row in rows:
            processor.data["earlier_attachments"] = [str(row["legacy_mongo_id"])]
            assert processor._with_request_earlier_attachments([]) == []

    def test_v1_stores_a_resent_file_again_when_its_zip_is_off_limits(self, db):
        """The same bytes as a file in the owner's zip: that file's row is not the request's."""
        from docsgpt.api.v1 import attachments as ingest

        agent = _agent(db)
        shared = _chat(db)
        _, member, sibling = _zip(db, "a.txt", "b.txt")
        _link(db, shared, agent["key"])

        @contextmanager
        def _yield():
            yield db

        with patch("docsgpt.storage.db.session.db_readonly", _yield):
            assert ingest._open_to_agents_key(sibling, str(agent["id"]))
            _send(db, shared, member)
            assert not ingest._open_to_agents_key(sibling, str(agent["id"]))

    def test_v1_stores_a_resent_file_again_when_the_owners_copy_is_off_limits(self, db):
        """Whoever sends the bytes has the file, but must not be handed the owner's row for it."""
        from docsgpt.api.v1 import attachments as ingest
        from docsgpt.api.v1.translator import InlineFile

        agent = _agent(db)
        shared, secret = _chat(db), _file(db, content_hash="h1")
        _send(db, shared, secret)
        inline = MagicMock(spec=InlineFile, content_hash="h1", data=b"x", filename="plan.txt")

        @contextmanager
        def _yield():
            yield db

        with patch("docsgpt.storage.db.session.db_readonly", _yield), patch.object(
            ingest, "_store_original", return_value={"attachment_id": "fresh"}
        ), patch.object(ingest, "_dispatch_parse"), patch.object(ingest, "_parse_timeout", return_value=1.0):
            before = ingest.start_inline_files([inline], "olga", str(agent["id"]))
            _link(db, shared, agent["key"])
            after = ingest.start_inline_files([inline], "olga", str(agent["id"]))

        assert before.converted == {"h1": str(secret["id"])}
        assert after.converted == {}
        assert [entry[1] for entry in after.pending] == ["fresh"]

    def test_v1_stores_a_resent_zip_again_when_one_of_its_files_is_off_limits(self, db):
        """The zip's own row was sent nowhere, but a file unpacked from it was."""
        from docsgpt.api.v1 import attachments as ingest
        from docsgpt.api.v1.translator import InlineFile

        agent = _agent(db)
        shared = _chat(db)
        bundle = _file(db, "all.zip", content_hash="z1", metadata={"archive": {"status": "complete"}})
        member = _file(db, "a.txt", metadata={"parent_attachment_id": str(bundle["id"]), "archive_index": 0})
        _file(db, "b.txt", metadata={"parent_attachment_id": str(bundle["id"]), "archive_index": 1})
        _link(db, shared, agent["key"])
        inline = MagicMock(spec=InlineFile, content_hash="z1", data=b"x", filename="all.zip")

        @contextmanager
        def _yield():
            yield db

        with patch("docsgpt.storage.db.session.db_readonly", _yield), patch.object(
            ingest, "_store_original", return_value={"attachment_id": "fresh"}
        ), patch.object(ingest, "_dispatch_parse"), patch.object(ingest, "_parse_timeout", return_value=1.0):
            before = ingest.start_inline_files([inline], "olga", str(agent["id"]))
            _send(db, shared, member)
            after = ingest.start_inline_files([inline], "olga", str(agent["id"]))

        assert before.converted == {"z1": str(bundle["id"])}
        assert after.converted == {}
        assert [entry[1] for entry in after.pending] == ["fresh"]

    @pytest.mark.parametrize("attached", [0, 1, 2])
    def test_an_earlier_zip_and_a_resumed_one_are_refused_with_a_refused_member(self, db, attached):
        """The visit attached the zip, or one of its files, before the owner sent one of them elsewhere."""
        agent = _agent(db)
        shared = _chat(db)
        rows = _zip(db, "a.txt", "b.txt")
        visit = _chat(db, agent_id=str(agent["id"]), api_key=agent["key"], visibility="hidden")
        _send(db, visit, rows[attached])
        _link(db, shared, agent["key"])
        visitor = _Visitor()
        visitor.ask("q", api_key=agent["key"], conversation_id=visit)
        before = _names(visitor.processor.earlier_attachments)
        assert before == (["all.zip", "a.txt", "b.txt"] if attached == 0 else [rows[attached]["filename"]])

        _send(db, shared, rows[1])
        visitor.ask("q", api_key=agent["key"], conversation_id=visit)

        assert visitor.processor.earlier_attachments == []
        named = str(rows[attached]["id"])
        assert visitor.processor._resume_added_attachments(None, None, [named]) == []
        for saved in ({"current": [named]}, {"earlier": [named]}):
            restored, _ = visitor.processor._resumed_attachment_kwargs(saved)
            assert (restored["attachments"], restored["earlier_attachments"]) == ([], [])


@pytest.mark.unit
class TestOtherRoutesTakingAKeyAndAChat:
    def _chats(self, db) -> tuple[dict, str, str]:
        agent = _agent(db)
        fields = {"agent_id": str(agent["id"]), "api_key": agent["key"]}
        return agent, _chat(db, visibility="listed", **fields), _chat(db, visibility="hidden", **fields)

    def _feedback(self, db, key: str, conversation_id: str) -> tuple[int, dict]:
        from docsgpt.api.user.conversations.routes import SubmitFeedback

        @contextmanager
        def _yield():
            yield db

        payload = {"feedback": "like", "question_index": 0, "conversation_id": conversation_id, "api_key": key}
        with patch("docsgpt.api.user.conversations.routes.db_readonly", _yield), patch(
            "docsgpt.api.user.conversations.routes.db_session", _yield
        ), Flask(__name__).test_request_context("/api/feedback", method="POST", json=payload):
            request.decoded_token = None
            response = SubmitFeedback().post()
        return response.status_code, response.json

    def test_feedback_follows_the_same_rule(self, db):
        agent, listed, hidden = self._chats(db)
        assert self._feedback(db, agent["key"], listed)[0] == 200
        ConversationsRepository(db).set_feedback(listed, 0, None)

        _link(db, _chat(db), agent["key"])

        assert self._feedback(db, agent["key"], listed) == self._feedback(db, agent["key"], str(uuid.uuid4()))
        assert self._feedback(db, agent["key"], listed)[0] == 404
        assert not ConversationsRepository(db).get_messages(listed)[0].get("feedback")
        assert self._feedback(db, agent["key"], hidden)[0] == 200

    @pytest.mark.parametrize("started_with", [None, "the-old-key"])
    @pytest.mark.parametrize("visibility", ["hidden", "listed"])
    def test_a_key_rates_only_chats_started_with_it(self, db, started_with, visibility):
        """The agent's other chats can be continued with the key, but their ratings aren't the key holder's."""
        agent = _agent(db)
        fields = {"api_key": started_with} if started_with else {}
        chat = _chat(db, agent_id=str(agent["id"]), visibility=visibility, **fields)

        assert self._feedback(db, agent["key"], chat) == (404, {"success": False, "message": "Not found"})
        assert not ConversationsRepository(db).get_messages(chat)[0].get("feedback")
        assert _Visitor().ask("q", api_key=agent["key"], conversation_id=chat)[0] == 200

    def test_a_visitor_rates_an_answer_of_the_visit(self, db):
        agent = _agent(db)
        body = {"api_key": agent["key"], "share_link_id": _link(db, _chat(db), agent["key"])}
        _, visit, _ = _Visitor().ask("first", **body)

        assert self._feedback(db, agent["key"], visit)[0] == 200
        assert ConversationsRepository(db).get_messages(visit)[0]["feedback"]["text"] == "like"

    def test_artifacts_follow_the_same_rule(self, db):
        from docsgpt.api.user.artifacts import authz
        from docsgpt.api.user.artifacts.routes import GetArtifact, ListArtifacts

        agent, listed, hidden = self._chats(db)
        artifacts = {
            chat: str(ArtifactsRepository(db).create_artifact("olga", "document", conversation_id=chat)["id"])
            for chat in (listed, hidden)
        }

        @contextmanager
        def _yield():
            yield db

        def _read(resource, chat, *args):
            query = {"api_key": agent["key"], "conversation_id": chat}
            with patch.object(authz, "db_readonly", _yield), patch(
                "docsgpt.api.user.artifacts.routes.db_readonly", _yield
            ), Flask(__name__).test_request_context(query_string=query):
                request.decoded_token = None
                return resource().get(*args)

        assert _read(GetArtifact, listed, artifacts[listed]).status_code == 200
        _link(db, _chat(db), agent["key"])

        assert _read(GetArtifact, listed, artifacts[listed]).status_code == 403
        assert _read(ListArtifacts, listed).json["artifacts"] == []
        assert _read(GetArtifact, hidden, artifacts[hidden]).status_code == 200
        assert [a["id"] for a in _read(ListArtifacts, hidden).json["artifacts"]] == [artifacts[hidden]]


@pytest.mark.unit
def test_logs_filtered_by_conversation_lists_the_visit(db):
    from tests.api.user.test_logs_passthrough import _logs

    key = _agent(db)["key"]
    body = {"api_key": key, "share_link_id": _link(db, _chat(db), key)}
    visitor = _Visitor()
    _, conversation_id, _ = visitor.ask("one", **body)
    for question in ("two", "three"):
        visitor.ask(question, conversation_id=conversation_id, **body)
    _Visitor().ask("someone else", **body)

    with patch("docsgpt.api.user.analytics.routes.list_runs", lambda user_id: []):
        rows = _logs(Flask(__name__), db, "olga", {"conversation_id": conversation_id})

    # One transaction gives its rows one timestamp, so their order says nothing here.
    assert sorted(row["question"] for row in rows) == ["one", "three", "two"]
    assert {row["conversation_id"] for row in rows} == {conversation_id}

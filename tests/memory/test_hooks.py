"""Where the text is captured: the saved answer, and every place a conversation is compressed."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest
from flask import Flask
from sqlalchemy import text

from docsgpt.api.answer.routes.base import BaseAnswerResource
from docsgpt.api.answer.services import conversation_service as service_module
from docsgpt.api.answer.services.compression.orchestrator import CompressionOrchestrator
from docsgpt.api.answer.services.compression.types import CompressionMetadata
from docsgpt.api.answer.services.conversation_service import ConversationService
from docsgpt.api.answer.services.stream_processor import StreamProcessor
from docsgpt.guardrails.config import MemoryConfig
from docsgpt.llm.handlers.base import CURRENT_TURN_STUB, LLMHandler
from docsgpt.quotas.payer import billed_to
from docsgpt.storage.db.repositories.conversations import ConversationsRepository, MessageUpdateOutcome

from .conftest import World

AGENT = "00000000-0000-0000-0000-0000000000aa"


# ── after an answer ──────────────────────────────────────────────────────────


@pytest.fixture()
def service(pg_conn, monkeypatch):
    @contextmanager
    def _yield():
        with pg_conn.begin_nested():
            yield pg_conn

    monkeypatch.setattr(service_module, "db_session", _yield)
    monkeypatch.setattr(service_module, "db_readonly", _yield)
    return ConversationService()


def _reserved(world) -> str:
    row = ConversationsRepository(world.conn).reserve_message(
        world.conversation_id, prompt="I moved to Lisbon.", placeholder_response="", status="streaming"
    )
    return str(row["id"])


class TestFinalize:
    def test_a_finished_answer_queues_its_review(self, world, wired, service):
        message_id = _reserved(world)
        outcome = service.finalize_message(message_id, "Noted.", memory_scope=world.scope)
        assert outcome is MessageUpdateOutcome.UPDATED
        update = world.updates()[0]
        assert update["message_ids"] == [message_id]
        assert "Noted." in str(update["source"])
        assert wired.queued == [(str(update["id"]), 0)]

    def test_finalizing_twice_queues_once(self, world, wired, service):
        message_id = _reserved(world)
        for _ in range(2):
            service.finalize_message(message_id, "Noted.", memory_scope=world.scope)
        assert len(world.updates()) == 1 and len(wired.queued) == 1

    def test_a_failed_answer_queues_nothing(self, world, wired, service):
        service.finalize_message(
            _reserved(world), "", status="failed", error=RuntimeError("x"), memory_scope=world.scope
        )
        assert world.updates() == []

    def test_a_memory_failure_never_loses_the_answer(self, world, wired, service, monkeypatch):
        message_id = _reserved(world)

        def _broken(conn, *_args):
            conn.execute(text("SELECT * FROM no_such_table"))

        monkeypatch.setattr("docsgpt.memory.capture.writable_tool_ids", _broken)
        assert service.finalize_message(message_id, "Noted.", memory_scope=world.scope) is MessageUpdateOutcome.UPDATED
        saved = ConversationsRepository(world.conn).get_messages(world.conversation_id)[-1]
        assert (saved["response"], saved["status"]) == ("Noted.", "complete")


class TestStream:
    def _finalize_kwargs(self, chunks, *, memory, **executor):
        agent = MagicMock()
        agent.gen.return_value = iter(chunks)
        agent.memory_config = MemoryConfig(update_after_conversation=memory)
        agent.tool_executor = SimpleNamespace(
            user="u1", agent_id=AGENT, conversation_id=None,
            **{"external_caller": False, "public_link_caller": False, **executor},
        )
        resource = BaseAnswerResource()
        ids = {"conversation_id": AGENT, "message_id": AGENT, "request_id": "r"}
        with Flask(__name__).app_context(), billed_to("u1", "r", kind="chat", team_id=None), \
                patch.object(resource.conversation_service, "save_user_question", return_value=ids), \
                patch.object(resource.conversation_service, "finalize_message") as finalize:
            finalize.return_value = MessageUpdateOutcome.UPDATED
            stream = list(resource.complete_stream(
                question="Q?", agent=agent, conversation_id=None, user_api_key=None,
                decoded_token={"sub": "u1"}, should_persist=True,
            ))
        assert finalize.called
        return finalize.call_args.kwargs, stream

    def test_a_turn_that_ends_by_itself_is_reviewed(self):
        kwargs, stream = self._finalize_kwargs([{"answer": "Hello"}], memory=True)
        assert (kwargs["memory_scope"].user_id, kwargs["memory_scope"].agent_id) == ("u1", AGENT)
        assert any("Hello" in s for s in stream)

    @pytest.mark.parametrize(
        "chunks, options",
        [
            ([{"answer": "Hello"}], {"memory": False}),
            ([{"answer": "Hello"}], {"memory": True, "external_caller": True}),
            ([{"answer": "Hello"}], {"memory": True, "public_link_caller": True}),
            ([{"answer": "Hel"}, {"type": "error", "error": "the model stopped"}], {"memory": True}),
        ],
    )
    def test_not_with_the_switch_off_for_outside_callers_or_after_an_error(self, chunks, options):
        kwargs, _ = self._finalize_kwargs(chunks, **options)
        assert "memory_scope" not in kwargs


# ── before a compression ─────────────────────────────────────────────────────


def _metadata():
    return CompressionMetadata(
        timestamp="2026-12-25T00:00:00+00:00", query_index=1, compressed_summary="summary",
        original_token_count=1000, compressed_token_count=10, compression_ratio=100.0, model_used="m",
        compression_prompt_version="v1",
    )


@contextmanager
def _compressor(order, error=None):
    """The compression service, noting when its model would be called."""
    service = Mock()

    def _compress(*_args, **_kwargs):
        order.append("compress")
        if error:
            raise error
        return _metadata()

    service.compress_and_save.side_effect = service.compress_conversation.side_effect = _compress
    service.get_compressed_context.return_value = ("summary", [])
    base = "docsgpt.api.answer.services.compression"
    with patch(f"{base}.orchestrator.CompressionService", return_value=service), \
            patch(f"{base}.service.CompressionService", return_value=service), \
            patch(f"{base}.orchestrator.get_provider_from_model_id", return_value="openai"), \
            patch(f"{base}.orchestrator.get_api_key_for_provider", return_value="k"), \
            patch(f"{base}.orchestrator.LLMCreator.create_llm", return_value=Mock()), \
            patch("docsgpt.core.model_utils.get_provider_from_model_id", return_value="openai"), \
            patch("docsgpt.core.model_utils.get_api_key_for_provider", return_value="k"), \
            patch("docsgpt.llm.llm_creator.LLMCreator.create_llm", return_value=Mock()):
        yield service


class TestRequestTime:
    def _run(self, keep, order, error=None, point=None):
        queries = [{"id": f"m{i}", "prompt": f"q{i}", "response": f"r{i}"} for i in range(3)]
        conversations = Mock()
        conversations.get_conversation.return_value = {
            "queries": queries,
            "compression_metadata": {"is_compressed": True, "compression_points": [point]} if point else {},
        }
        checker = Mock()
        checker.should_compress.return_value = True
        with _compressor(order, error):
            return CompressionOrchestrator(conversations, checker).compress_if_needed(
                conversation_id="c", user_id="u1", model_id="m", decoded_token={"sub": "u1"},
                before_compression=keep,
            )

    def test_the_originals_are_handed_over_before_the_summary(self):
        order = []
        result = self._run(lambda turns: order.append([t["prompt"] for t in turns]), order)
        assert result.compression_performed
        assert order[0][0] == "q0" and order[-1] == "compress"

    def test_only_the_new_part_of_the_range_is_handed_over(self):
        order = []
        self._run(
            lambda turns: order.append([t["prompt"] for t in turns]), order,
            point={"query_index": 0, "compressed_summary": "s", "compressed_token_count": 1},
        )
        assert "q0" not in order[0] and "q1" in order[0]

    def test_a_failure_to_keep_them_does_not_stop_the_compression(self):
        def _broken(_turns):
            raise RuntimeError("db down")

        order = []
        assert self._run(_broken, order).compression_performed
        assert order == ["compress"]

    def test_they_are_kept_even_when_the_compression_fails(self):
        order = []
        assert not self._run(lambda turns: order.append("kept"), order, error=RuntimeError("model down")).success
        assert order == ["kept", "compress"]

    def _processor(self, world, **config):
        processor = StreamProcessor.__new__(StreamProcessor)
        processor.initial_user_id, processor.agent_id = world.user, world.agent_id
        processor.conversation_id = world.conversation_id
        processor.agent_config = {"config": {"memory": {"save_before_compression": True}}, **config}
        return processor

    def test_the_chat_keeps_them_for_its_own_user_and_agent(self, world, wired):
        turn = {"id": world.message(prompt="Budget is 40k"), "prompt": "Budget is 40k", "response": "ok"}
        self._processor(world)._keep_for_memory([turn])
        update = world.updates()[0]
        assert (update["user_id"], str(update["agent_id"])) == ("u1", world.agent_id)
        assert update["message_ids"] == [turn["id"]]

    def test_off_or_outside_callers_keep_nothing(self, world, wired):
        turn = {"id": world.message(), "prompt": "I moved to Lisbon.", "response": "Noted."}
        off = self._processor(world, config={"memory": {"save_before_compression": False}})
        for processor in (
            off, self._processor(world, external_api_caller=True), self._processor(world, public_link_caller=True)
        ):
            processor._keep_for_memory([turn])
        assert world.updates() == []

    def test_the_chats_own_compression_asks_to_keep_them(self, world):
        processor = self._processor(world)
        processor.compression_orchestrator = Mock()
        processor.compression_orchestrator.compress_if_needed.return_value = SimpleNamespace(success=False, error="x")
        processor.model_id, processor.decoded_token = "m", {"sub": world.user}
        processor.model_user_id = processor.share_link_id = processor._link_snapshot = None
        processor._handle_compression({"queries": []})
        kwargs = processor.compression_orchestrator.compress_if_needed.call_args.kwargs
        assert kwargs["before_compression"] == processor._keep_for_memory

    def test_a_loaded_conversation_carries_the_message_ids(self, world, service):
        message_id = world.message()
        loaded = service.get_conversation(world.conversation_id, "u1")
        assert str(loaded["queries"][0]["id"]) == message_id


class _Handler(LLMHandler):
    def parse_response(self, response):
        raise NotImplementedError

    def create_tool_message(self, tool_call, result):
        raise NotImplementedError

    def _iterate_stream(self, response):
        raise NotImplementedError


MESSAGES = [
    {"role": "system", "content": "s"},
    {"role": "user", "content": "The budget is 40k."},
    {"role": "assistant", "content": "Noted."},
    {"role": "user", "content": "Research hotels."},
    {"role": "assistant", "content": None, "tool_calls": [
        {"id": "c1", "function": {"name": "search", "arguments": '{"q": "hotels"}'}}]},
    {"role": "tool", "tool_call_id": "c1", "content": "Hotel Aurora has rooms."},
]


def _agent(world, **fields):
    agent = Mock()
    agent.memory_config = MemoryConfig(save_before_compression=True)
    agent.tool_executor = SimpleNamespace(
        user=world.user, agent_id=world.agent_id, external_caller=False, public_link_caller=False
    )
    agent.conversation_id, agent.initial_user_id, agent.model_id = world.conversation_id, world.user, "m"
    agent.compressed_summary, agent.excluded_failed, agent.history_snapshot = None, [], None
    agent.history_bound, agent.reserved_message_id, agent.current_turn_text = None, None, "Research hotels."
    agent.decoded_token = {"sub": world.user}
    for name, value in fields.items():
        setattr(agent, name, value)
    return agent


class TestInsideATurn:
    def _compress_saved(self, world, agent, service, order=None):
        order = [] if order is None else order
        real = CompressionOrchestrator.compress_mid_execution
        with _compressor(order), patch.object(service_module, "ConversationService", return_value=service), \
                patch.object(CompressionOrchestrator, "compress_mid_execution", autospec=True, side_effect=real):
            return _Handler()._perform_mid_execution_compression(agent, [dict(m) for m in MESSAGES])

    def test_saved_turns_and_the_tool_work_so_far_are_kept(self, world, wired, service):
        saved = world.message(prompt="The budget is 40k.", response="Noted.")
        done, _ = self._compress_saved(world, _agent(world), service)
        assert done is True
        update = world.updates()[0]
        kept = [(e["role"], e["text"]) for part in update["source"] for e in part]
        assert update["message_ids"] == [saved]
        assert ("user", "The budget is 40k.") in kept
        assert ("tool", "Hotel Aurora has rooms.") in kept
        assert not [t for _r, t in kept if CURRENT_TURN_STUB in t]

    @pytest.mark.parametrize("payer, kept", [("u1", 1), ("teammate", 0)])
    def test_a_background_turn_in_a_teammates_chat_keeps_nothing(self, world, wired, service, payer, kept):
        world.message(prompt="The budget is 40k.")
        agent = _agent(world)
        agent.tool_executor.headless = True
        with billed_to(payer, "r", kind="chat", team_id=None):
            done, _ = self._compress_saved(world, agent, service)
        assert done is True and len(world.updates()) == kept

    def test_a_failed_turn_the_history_left_out_is_not_kept(self, world, wired, service):
        left_out = world.message(prompt="My budget is 10k.", response="", status="failed")
        world.message(prompt="The budget is 40k.", response="Noted.")
        self._compress_saved(world, _agent(world, excluded_failed=[left_out]), service)
        kept = str(world.updates()[0]["source"])
        assert "40k" in kept and "10k" not in kept

    def test_what_is_kept_is_stored_before_the_summary_is_made(self, world, wired, service):
        world.message(prompt="The budget is 40k.")
        stored_when_compressing = []

        class _Order(list):
            def append(self, item):
                stored_when_compressing.append(len(world.updates()))
                super().append(item)

        self._compress_saved(world, _agent(world), service, _Order())
        assert stored_when_compressing == [1]

    def test_the_switch_off_keeps_nothing_and_compresses(self, world, wired, service):
        world.message(prompt="The budget is 40k.")
        done, _ = self._compress_saved(world, _agent(world, memory_config=MemoryConfig()), service)
        assert done is True and world.updates() == []

    def test_a_failure_to_keep_does_not_stop_the_compression(self, world, wired, service):
        world.message(prompt="The budget is 40k.")
        with patch("docsgpt.memory.capture.capture_messages", side_effect=RuntimeError("db down")):
            done, _ = self._compress_saved(world, _agent(world), service)
        assert done is True

    def test_an_unsaved_conversation_is_kept_too(self, world, wired):
        with _compressor([]):
            done, _ = _Handler()._perform_in_memory_compression(
                _agent(world, conversation_id=None), [dict(m) for m in MESSAGES]
            )
        assert done is True
        kept = str(world.updates()[0]["source"])
        assert "40k" in kept and "Hotel Aurora" in kept

    def test_a_share_links_messages_are_not_remembered(self, world, wired):
        with _compressor([]):
            _Handler()._perform_in_memory_compression(
                _agent(world, conversation_id=None, history_snapshot="abc"), [dict(m) for m in MESSAGES]
            )
        kept = str(world.updates()[0]["source"])
        assert "40k" not in kept and "Hotel Aurora" in kept


def test_two_agents_keep_to_their_own_tool(pg_conn, wired, service):
    one, two = World(pg_conn), World(pg_conn)
    for world in (one, two):
        service.finalize_message(_reserved(world), "ok", memory_scope=world.scope)
    assert {str(u["tool_id"]) for u in one.updates()} == {one.tool_id, two.tool_id}

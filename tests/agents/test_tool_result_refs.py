"""Large tool results are stored whole and read back with ``query_tool_result``."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from docsgpt.agents import tool_result_refs as refs
from docsgpt.agents.tool_executor import ToolExecutor
from docsgpt.agents.tools.query_tool_result import (
    QUERY_TOOL_RESULT,
    QueryToolResultTool,
    add_query_tool_result_tool,
)
from docsgpt.llm.handlers.base import LLMHandler, LLMResponse, ToolCall, bound_tool_result_for_llm
from docsgpt.llm.tool_images import replayed_result
from docsgpt.storage.local import LocalStorage

ITEMS = [{"id": i, "name": f"item{i}", "price": i * 1.5, "status": "open" if i % 2 else "closed"} for i in range(3000)]


@pytest.fixture
def storage(tmp_path, monkeypatch):
    store = LocalStorage(base_dir=str(tmp_path))
    monkeypatch.setattr(refs, "_storage", lambda: store)
    return store


@pytest.fixture
def small_cap(monkeypatch):
    monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_RESULT_MAX_TOKENS", 200, raising=False)
    monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_RESULT_REFS_ENABLED", True, raising=False)


def _executor(user="alice", conversation_id="conv-1", **secrets):
    executor = ToolExecutor(user=user)
    executor.conversation_id = conversation_id
    executor._exposed_secrets = dict(secrets)
    return executor


def _store(value, executor, tool="list_items"):
    text = value if isinstance(value, str) else str(value)
    from docsgpt.utils import num_tokens_from_string

    return refs.offload_result(value, executor=executor, tool=tool, tokens=num_tokens_from_string(text), text=text)


@pytest.mark.unit
class TestStorage:
    def test_offload_returns_shape_preview_and_ref(self, storage, small_cap):
        offloaded = _store(ITEMS, _executor())
        assert offloaded is not None
        assert offloaded.ref in offloaded.text
        assert "array of 3,000 items" in offloaded.text
        assert "id (integer), name (string), price (number), status (string)" in offloaded.text
        assert "query_tool_result" in offloaded.text
        assert len(offloaded.text) < len(json.dumps(ITEMS))

    def test_round_trip_keeps_the_whole_result(self, storage, small_cap):
        executor = _executor()
        offloaded = _store(ITEMS, executor)
        stored = refs.load_result(offloaded.ref, executor=executor)
        assert stored.format == refs.FORMAT_JSON
        assert stored.data == ITEMS
        assert stored.tool == "list_items"

    def test_a_later_turn_or_resumed_executor_reads_it(self, storage, small_cap):
        offloaded = _store(ITEMS, _executor())
        resumed = _executor()
        assert refs.load_result(offloaded.ref, executor=resumed).data == ITEMS

    def test_another_user_or_conversation_cannot_read_it(self, storage, small_cap):
        offloaded = _store(ITEMS, _executor())
        assert refs.load_result(offloaded.ref, executor=_executor(user="bob")) is None
        assert refs.load_result(offloaded.ref, executor=_executor(conversation_id="conv-2")) is None

    @pytest.mark.parametrize("ref", ["", "res-../../x", "res-20260101-zz", "../tool_results/x", None])
    def test_malformed_refs_are_not_found(self, storage, ref):
        assert refs.load_result(ref, executor=_executor()) is None

    def test_json_text_is_stored_as_json(self, storage, small_cap):
        executor = _executor()
        offloaded = _store(json.dumps({"data": ITEMS}), executor)
        stored = refs.load_result(offloaded.ref, executor=executor)
        assert stored.format == refs.FORMAT_JSON
        assert stored.data["data"][5]["name"] == "item5"

    def test_shown_secrets_are_stored_as_references(self, storage, small_cap):
        executor = _executor(**{"sk-live-123": "{{secret:API}}"})
        offloaded = _store([{"token": "sk-live-123", "n": i} for i in range(500)], executor)
        stored = refs.load_result(offloaded.ref, executor=executor)
        assert stored.data[0]["token"] == "{{secret:API}}"

    def test_off_or_over_the_size_cap_means_nothing_is_stored(self, storage, small_cap, monkeypatch, tmp_path):
        monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_RESULT_REFS_ENABLED", False, raising=False)
        assert _store(ITEMS, _executor()) is None
        monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_RESULT_REFS_ENABLED", True, raising=False)
        monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_RESULT_REF_MAX_BYTES", 100, raising=False)
        assert _store(ITEMS, _executor()) is None
        assert not os.path.exists(tmp_path / refs.ROOT)

    def test_an_executor_without_a_real_user_stores_nothing(self, storage, small_cap):
        assert _store(ITEMS, Mock()) is None
        assert _store(ITEMS, None) is None


@pytest.mark.unit
class TestQueryJson:
    @pytest.fixture
    def stored(self):
        return refs.StoredResult(ref="res-20260101-aaaaaaaaaaaa", format=refs.FORMAT_JSON, data=ITEMS)

    def test_length(self, stored):
        assert refs.query_stored(stored, expression="length(@)")["result"] == 3000

    def test_filter_sort_and_projection(self, stored):
        out = refs.query_stored(stored, expression="sort_by([?status=='open'], &price)[-2:].name")
        assert out["items"] == ["item2997", "item2999"]
        top = refs.query_stored(stored, expression="max_by(@, &price).{id: id}")
        assert top["result"] == {"id": 2999}

    def test_a_bad_expression_names_the_shape(self, stored):
        out = refs.query_stored(stored, expression="[?price > `10`")
        assert isinstance(out, str) and out.startswith("Error:")
        assert "array of 3,000 items" in out
        assert "price (number)" in out

    def test_nothing_matched_says_so(self, stored):
        out = refs.query_stored(stored, expression="missing_key")
        assert out["result"] is None
        assert "Nothing matched" in out["note"]

    def test_a_large_list_is_paged(self, stored):
        first = refs.query_stored(stored)
        assert first["total"] == 3000
        assert 0 < first["count"] < 3000
        assert first["next_offset"] == first["count"]
        second = refs.query_stored(stored, offset=first["next_offset"], limit=5)
        assert [item["id"] for item in second["items"]] == list(range(first["count"], first["count"] + 5))

    def test_pattern_filters_list_items(self, stored):
        out = refs.query_stored(stored, pattern=r'"name": "item1\d"', limit=100)
        assert [item["id"] for item in out["items"]] == list(range(10, 20))

    def test_a_value_over_the_page_size_asks_for_a_narrower_expression(self):
        big = refs.StoredResult(ref="res-20260101-aaaaaaaaaaaa", format=refs.FORMAT_JSON, data={"blob": "x " * 50000})
        out = refs.query_stored(big, expression="@")
        assert "result" not in out
        assert "Narrow the expression" in out["note"]


@pytest.mark.unit
class TestQueryText:
    @pytest.fixture
    def stored(self):
        text = "\n".join(f"line {i} {'ERROR' if i % 100 == 0 else 'ok'}" for i in range(5000))
        return refs.StoredResult(ref="res-20260101-bbbbbbbbbbbb", format=refs.FORMAT_TEXT, data=text)

    def test_offset_and_limit_page_lines(self, stored):
        out = refs.query_stored(stored, offset=10, limit=2)
        assert "11: line 10 ok" in out and "12: line 11 ok" in out
        assert "13:" not in out
        assert "offset=12" in out

    def test_pattern_keeps_matching_lines(self, stored):
        out = refs.query_stored(stored, pattern="error", limit=3)
        assert "1: line 0 ERROR" in out and "201: line 200 ERROR" in out
        assert "ok" not in out.split("\n", 1)[1]
        assert "50 lines matching" in out

    def test_an_expression_on_text_is_refused(self, stored):
        out = refs.query_stored(stored, expression="length(@)")
        assert out.startswith("Error:") and "text, not JSON" in out


@pytest.mark.unit
class TestQueryTool:
    def test_reads_its_own_conversations_result(self, storage, small_cap):
        executor = _executor()
        offloaded = _store(ITEMS, executor)
        tool = QueryToolResultTool({"executor": executor})
        assert tool.execute_action(QUERY_TOOL_RESULT, ref=offloaded.ref, expression="length(@)")["result"] == 3000

    def test_unknown_ref_and_missing_ref_are_errors(self, storage):
        tool = QueryToolResultTool({"executor": _executor()})
        assert "no stored result" in tool.execute_action(QUERY_TOOL_RESULT, ref="res-20260101-cccccccccccc")
        assert tool.execute_action(QUERY_TOOL_RESULT).startswith("Error: ref is required")

    def test_added_once_and_never_over_a_tool_of_the_same_name(self):
        tools = {}
        assert add_query_tool_result_tool(tools) is True
        assert add_query_tool_result_tool(tools) is True
        assert tools[QUERY_TOOL_RESULT]["actions"][0]["name"] == QUERY_TOOL_RESULT
        clashing = {"c": {"name": "x", "client_side": True, "actions": [{"name": QUERY_TOOL_RESULT}]}}
        assert add_query_tool_result_tool(clashing) is False


@pytest.mark.unit
class TestBoundingPath:
    @staticmethod
    def _agent(executor):
        tools_dict = {
            "t1": {
                "id": "t1",
                "name": "read_webpage",
                "actions": [{"name": "fetch", "description": "Fetch", "active": True, "parameters": {}}],
                "config": {},
            }
        }
        agent = SimpleNamespace(tool_executor=executor)
        agent.tools = executor.prepare_tools_for_llm(tools_dict)
        return agent, tools_dict

    def test_small_result_passes_through(self, storage):
        executor = _executor()
        agent, tools_dict = self._agent(executor)
        result = {"ok": True}
        assert bound_tool_result_for_llm(agent, tools_dict, "c1", result, tool="fetch") is result

    def test_large_result_becomes_a_ref_and_the_query_tool_joins_the_turn(self, storage, small_cap):
        executor = _executor()
        agent, tools_dict = self._agent(executor)
        executor.tool_calls.append({"call_id": "c1", "tool_name": "read_webpage", "action_name": "fetch"})

        out = bound_tool_result_for_llm(agent, tools_dict, "c1", ITEMS, tool="fetch")

        ref = executor.tool_calls[-1]["result_ref"]
        assert ref in out and "tool result truncated" not in out
        assert [t["function"]["name"] for t in agent.tools] == ["fetch", QUERY_TOOL_RESULT]
        assert executor._name_to_tool[QUERY_TOOL_RESULT] == (QUERY_TOOL_RESULT, QUERY_TOOL_RESULT)
        assert QUERY_TOOL_RESULT in tools_dict
        assert executor.get_truncated_tool_calls()[-1]["result_ref"] == ref
        # A second large result does not add the tool twice.
        executor.tool_calls.append({"call_id": "c2", "tool_name": "read_webpage", "action_name": "fetch"})
        bound_tool_result_for_llm(agent, tools_dict, "c2", ITEMS, tool="fetch")
        assert [t["function"]["name"] for t in agent.tools].count(QUERY_TOOL_RESULT) == 1

    def test_the_query_tools_own_output_is_never_stored(self, storage, small_cap, tmp_path):
        executor = _executor()
        agent, tools_dict = self._agent(executor)
        executor.tool_calls.append({"call_id": "q1", "tool_name": QUERY_TOOL_RESULT, "action_name": QUERY_TOOL_RESULT})
        out = bound_tool_result_for_llm(agent, tools_dict, "q1", ITEMS, tool=QUERY_TOOL_RESULT)
        assert "tool result truncated" in out
        assert not os.path.exists(tmp_path / refs.ROOT)

    def test_a_storage_failure_cuts_the_result_instead(self, small_cap, monkeypatch):
        broken = Mock()
        broken.save_file.side_effect = OSError("disk full")
        monkeypatch.setattr(refs, "_storage", lambda: broken)
        executor = _executor()
        agent, tools_dict = self._agent(executor)
        out = bound_tool_result_for_llm(agent, tools_dict, "c1", ITEMS, tool="fetch")
        assert "tool result truncated" in out
        assert QUERY_TOOL_RESULT not in tools_dict

    def test_a_client_result_is_marked_on_its_record(self, storage, small_cap):
        executor = _executor()
        agent, tools_dict = self._agent(executor)
        record = {"call_id": "x1", "tool_name": "client", "action_name": "lookup"}
        out = bound_tool_result_for_llm(agent, tools_dict, "x1", json.dumps(ITEMS), tool="lookup", record=record)
        assert record["result_ref"] in out


class _Handler(LLMHandler):
    def parse_response(self, response):
        return LLMResponse(content="", tool_calls=[], finish_reason="stop", raw_response=None)

    def create_tool_message(self, tool_call, result):
        content = result if isinstance(result, str) else str(result)
        return {"role": "tool", "tool_call_id": tool_call.id, "content": content}

    def _iterate_stream(self, response):
        yield from response


@pytest.mark.unit
def test_handle_tool_calls_hands_the_model_a_ref(storage, small_cap):
    executor = _executor()
    executor.check_pause = Mock(return_value=None)

    def fake_execute(tools_dict, call):
        executor.tool_calls.append({"call_id": "call_1", "tool_name": "read_webpage", "action_name": "fetch"})
        yield {"type": "tool_call", "data": {}}
        return ITEMS, "call_1"

    agent = Mock()
    agent._check_context_limit = Mock(return_value=False)
    agent._execute_tool_action = Mock(side_effect=fake_execute)
    agent.tool_executor = executor
    agent.tools = []
    tools_dict = {}

    gen = _Handler().handle_tool_calls(agent, [ToolCall(id="call_1", name="fetch", arguments="{}")], tools_dict, [])
    while True:
        try:
            next(gen)
        except StopIteration as stop:
            messages, pending = stop.value
            break

    content = [m for m in messages if m.get("role") == "tool"][0]["content"]
    ref = executor.tool_calls[-1]["result_ref"]
    assert ref in content
    assert pending is None
    assert any(t["function"]["name"] == QUERY_TOOL_RESULT for t in agent.tools)
    assert refs.load_result(ref, executor=executor).data == ITEMS


@pytest.mark.unit
class TestLaterTurns:
    def test_replayed_result_points_to_the_ref(self):
        text = replayed_result({"result": "[{...", "result_ref": "res-20260101-aaaaaaaaaaaa"})
        assert "res-20260101-aaaaaaaaaaaa" in text and "query_tool_result" in text
        assert replayed_result({"result": "plain"}) == "plain"

    def test_history_has_refs(self):
        assert refs.history_has_refs([{"tool_calls": [{"result_ref": "res-20260101-aaaaaaaaaaaa"}]}])
        assert not refs.history_has_refs([{"tool_calls": [{"result": "x"}]}, {"prompt": "p"}])
        assert not refs.history_has_refs(None)

    def test_a_conversation_with_a_stored_result_offers_the_query_tool(
        self, agent_base_params, mock_llm_creator, mock_llm_handler_creator
    ):
        from docsgpt.agents.classic_agent import ClassicAgent

        history = [{"prompt": "p", "response": "r", "tool_calls": [{"result_ref": "res-20260101-aaaaaaaaaaaa"}]}]
        agent = ClassicAgent(**{**agent_base_params, "chat_history": history})
        agent._llm_supports_tools = lambda: True
        tools = {}
        agent._prepare_tools(tools)
        assert QUERY_TOOL_RESULT in tools
        assert any(t["function"]["name"] == QUERY_TOOL_RESULT for t in agent.tools)

    def test_a_conversation_without_one_does_not(self, agent_base_params, mock_llm_creator, mock_llm_handler_creator):
        from docsgpt.agents.classic_agent import ClassicAgent

        agent = ClassicAgent(**agent_base_params)
        agent._llm_supports_tools = lambda: True
        tools = {}
        agent._prepare_tools(tools)
        assert QUERY_TOOL_RESULT not in tools


@pytest.mark.unit
class TestSweep:
    def test_deletes_days_past_retention_and_keeps_recent_ones(self, storage, tmp_path):
        for day in ("20260301", "20260520", "20260601"):
            folder = tmp_path / refs.ROOT / day / "u" / "s"
            folder.mkdir(parents=True)
            (folder / "x.json").write_text("{}")
        out = refs.sweep_expired(30, today=datetime(2026, 6, 10, tzinfo=timezone.utc))
        assert out == {"deleted_days": 1, "retention_days": 30}
        assert not (tmp_path / refs.ROOT / "20260301").exists()
        assert (tmp_path / refs.ROOT / "20260520").exists()
        assert (tmp_path / refs.ROOT / "20260601").exists()

    def test_celery_task_runs_the_sweep(self, monkeypatch):
        from docsgpt.api.user.tasks import cleanup_tool_results

        monkeypatch.setattr(refs, "sweep_expired", lambda: {"deleted_days": 2, "retention_days": 30})
        assert cleanup_tool_results.run() == {"deleted_days": 2, "retention_days": 30}


@pytest.mark.unit
def test_append_tools_for_llm_keeps_existing_names():
    executor = ToolExecutor()
    tools = {
        "a": {"id": "a", "name": "x", "actions": [{"name": "search", "active": True, "parameters": {}}], "config": {}},
    }
    before = executor.prepare_tools_for_llm(tools)
    tools["b"] = {
        "id": "b",
        "name": "y",
        "actions": [
            {"name": "search", "active": True, "parameters": {}},
            {"name": "lookup", "active": True, "parameters": {}},
        ],
        "config": {},
    }
    added = executor.append_tools_for_llm(tools, ["b"])
    assert [t["function"]["name"] for t in before] == ["search"]
    assert [t["function"]["name"] for t in added] == ["lookup"]
    assert executor._name_to_tool["search"] == ("a", "search")
    assert executor._name_to_tool["lookup"] == ("b", "lookup")

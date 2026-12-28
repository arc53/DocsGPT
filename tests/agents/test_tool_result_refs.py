"""Large tool results are stored whole and read back with ``query_tool_result``."""

from __future__ import annotations

import json
import os
import re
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

    def test_an_explicit_budget_sets_the_limit_in_the_message(self, storage, small_cap):
        """A per-action budget is what the model is told, not the global one."""
        from docsgpt.utils import num_tokens_from_string

        text = str(ITEMS)
        offloaded = refs.offload_result(
            ITEMS,
            executor=_executor(),
            tool="list_items",
            tokens=num_tokens_from_string(text),
            text=text,
            max_tokens=500,
        )

        assert "the limit is 500" in offloaded.text

    @pytest.mark.parametrize("budget", [1, 5, 20, 40, 100])
    @pytest.mark.parametrize("value", [ITEMS, "word " * 1000])
    def test_tiny_budget_bounds_ref_message(self, storage, small_cap, budget, value):
        from docsgpt.utils import num_tokens_from_string

        executor = _executor()
        text = str(value)
        offloaded = refs.offload_result(
            value, executor=executor, tool="list_items",
            tokens=num_tokens_from_string(text), text=text, max_tokens=budget,
        )

        assert offloaded is not None
        assert isinstance(offloaded.text, str)
        assert num_tokens_from_string(offloaded.text) <= budget
        assert refs.load_result(offloaded.ref, executor=executor).data == value

    def test_an_explicit_budget_offloads_while_the_global_cap_is_off(self, storage, monkeypatch):
        """A positive per-call budget is enough to store a reference even with the global cap at zero."""
        from docsgpt.utils import num_tokens_from_string

        monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_RESULT_MAX_TOKENS", 0, raising=False)
        monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_RESULT_REFS_ENABLED", True, raising=False)
        executor = _executor()
        text = str(ITEMS)

        offloaded = refs.offload_result(
            ITEMS,
            executor=executor,
            tool="list_items",
            tokens=num_tokens_from_string(text),
            text=text,
            max_tokens=500,
        )

        assert offloaded is not None
        assert offloaded.ref in offloaded.text
        assert refs.load_result(offloaded.ref, executor=executor).data == ITEMS

    def test_the_global_cap_off_without_a_budget_stores_nothing(self, storage, monkeypatch):
        """No explicit budget keeps the old behavior: a disabled global cap means cut, not store."""
        monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_RESULT_MAX_TOKENS", 0, raising=False)
        monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_RESULT_REFS_ENABLED", True, raising=False)

        assert _store(ITEMS, _executor()) is None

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

    @pytest.mark.parametrize("cap", [200, 400, 2000])
    def test_the_whole_ref_text_fits_the_cap(self, storage, small_cap, monkeypatch, cap):
        from docsgpt.utils import num_tokens_from_string

        monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_RESULT_MAX_TOKENS", cap, raising=False)
        value = {"k" * 100_000: list(range(2000)), "rows": [{"v" * 50_000: i} for i in range(50)]}
        offloaded = _store(value, _executor())
        assert offloaded is not None
        assert offloaded.ref in offloaded.text and "query_tool_result" in offloaded.text
        if "Shape: " in offloaded.text:
            shape = offloaded.text.split("Shape: ", 1)[1].split("\nPreview:", 1)[0]
            assert len(shape) <= refs.SHAPE_MAX_CHARS + 4
        assert num_tokens_from_string(offloaded.text) <= cap

    def test_a_cap_too_small_for_the_instructions_still_gets_the_ref(self, storage, small_cap, monkeypatch):
        monkeypatch.setattr("docsgpt.core.settings.settings.TOOL_RESULT_MAX_TOKENS", 40, raising=False)
        offloaded = _store(ITEMS, _executor())
        assert offloaded.ref in offloaded.text and "query_tool_result" in offloaded.text
        from docsgpt.utils import num_tokens_from_string

        assert num_tokens_from_string(offloaded.text) <= 40
        assert "Shape:" not in offloaded.text

    def test_a_turn_only_scope_is_kept_in_memory_and_never_written(self, storage, small_cap, tmp_path):
        executor = _executor(conversation_id=None)
        offloaded = _store(ITEMS, executor)
        assert offloaded is not None
        assert refs.load_result(offloaded.ref, executor=executor).data == ITEMS
        assert not os.path.exists(tmp_path / refs.ROOT)
        assert refs.load_result(offloaded.ref, executor=_executor(conversation_id=None)) is None

    def test_turn_only_results_past_the_memory_budget_are_cut(self, storage, small_cap, monkeypatch):
        monkeypatch.setattr(refs, "CACHE_MAX_BYTES", 3000)
        executor = _executor(conversation_id=None)
        first = refs.store_result(["a" * 1000], executor=executor)
        second = refs.store_result(["b" * 1000], executor=executor)
        assert first is not None and second is not None
        assert refs.store_result(["c" * 1500], executor=executor) is None
        assert refs.load_result(first.ref, executor=executor).data == ["a" * 1000]

    def test_an_evicted_durable_result_is_reloaded_from_storage(self, storage, small_cap, monkeypatch):
        monkeypatch.setattr(refs, "CACHE_MAX_BYTES", 3000)
        executor = _executor()
        first = refs.store_result(["a" * 1000], executor=executor)
        refs.store_result(["b" * 1000], executor=executor)
        refs.store_result(["c" * 1500], executor=executor)
        cache = executor._result_ref_cache
        assert cache.total <= 3000
        assert cache.get(refs.result_scope(executor), first.ref) is None
        reads = []
        original = storage.get_file
        monkeypatch.setattr(storage, "get_file", lambda path: reads.append(path) or original(path))
        assert refs.load_result(first.ref, executor=executor).data == ["a" * 1000]
        assert len(reads) == 1

    def test_the_cache_is_keyed_by_scope(self, storage, small_cap):
        executor = _executor()
        stored = refs.store_result(["a" * 1000], executor=executor)
        executor.conversation_id = "conv-2"
        assert refs.load_result(stored.ref, executor=executor) is None

    def test_a_loaded_result_is_cached_for_the_turn(self, storage, small_cap, monkeypatch):
        offloaded = _store(ITEMS, _executor())
        reader = _executor()
        reads = []
        original = storage.get_file
        monkeypatch.setattr(storage, "get_file", lambda path: reads.append(path) or original(path))
        assert refs.load_result(offloaded.ref, executor=reader).data == ITEMS
        assert refs.load_result(offloaded.ref, executor=reader).data == ITEMS
        assert len(reads) == 1


ORDERS = [{"id": i, "customer": f"c{i % 40}", "total": round(i * 3.25, 2)} for i in range(1500)]


def _mcp(*texts, is_error=False):
    return {"content": [{"type": "text", "text": text} for text in texts], "isError": is_error}


def _go_style(text: str) -> str:
    """JSON text as Go's encoder writes it: ``&``, ``<`` and ``>`` escaped, upper-case hex, ``\\/``."""
    text = text.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e").replace("/", "\\/")
    return re.sub(r"\\u([0-9a-f]{4})", lambda match: "\\u" + match.group(1).upper(), text)


@pytest.mark.unit
@pytest.mark.parametrize("style", ["ascii", "unicode", "go"])
def test_a_filled_secret_escaped_in_json_text_stays_out_once_parsed(style):
    from docsgpt.agents.tool_executor import with_json_escapes
    from docsgpt.monitors import secret_refs

    secret = 'pä"s&s<1>/23'
    text = json.dumps({"token": secret, "n": 1}, ensure_ascii=style != "unicode")
    result = _mcp(_go_style(text) if style == "go" else text)
    assert secret not in json.dumps(result)
    # As the executor redacts a call's value, before a job or a stored result parses its JSON text.
    redacted = secret_refs.redact(result, with_json_escapes({secret: "{{secret:K}}"}))
    assert refs.stored_value(redacted) == {"token": "{{secret:K}}", "n": 1}
    assert secret_refs.redact(f"raw {secret}", with_json_escapes({secret: "{{secret:K}}"})) == "raw {{secret:K}}"


@pytest.mark.unit
class TestMcpResults:
    def test_a_json_text_result_is_stored_as_its_data_and_pages(self, storage, small_cap):
        executor = _executor()
        offloaded = _store(_mcp(json.dumps(ORDERS)), executor, tool="list_orders")
        assert "JSON array of 1,500 items" in offloaded.text
        assert "id (integer), customer (string), total (number)" in offloaded.text
        assert '"content"' not in offloaded.text.split("Preview:", 1)[1]
        stored = refs.load_result(offloaded.ref, executor=executor)
        assert stored.format == refs.FORMAT_JSON and stored.data == ORDERS
        page = refs.query_stored(stored, offset=1400, limit=100)
        assert page["total"] == 1500 and page["items"][0]["id"] == 1400
        last = refs.query_stored(stored, expression="[-1:]")
        assert last["items"] == [ORDERS[-1]]
        assert refs.query_stored(stored, expression="max_by(@, &total).id")["result"] == 1499

    def test_text_that_is_not_json_uses_the_structured_content(self, storage, small_cap):
        executor = _executor()
        offered = []

        def structured():
            offered.append(True)
            return {"value": {"orders": ORDERS}}

        offloaded = refs.offload_result(
            _mcp("Found 1,500 orders. " * 200), executor=executor, tool="list_orders", tokens=5000,
            text="x" * 20000, structured=structured,
        )
        stored = refs.load_result(offloaded.ref, executor=executor)
        assert stored.data == {"orders": ORDERS} and offered == [True]
        assert "orders (array of 1,500 items" in offloaded.text

    def test_json_text_is_preferred_and_the_structured_content_is_not_screened(self, storage, small_cap):
        executor = _executor()
        offloaded = refs.offload_result(
            _mcp(json.dumps(ORDERS)), executor=executor, tool="t", tokens=5000, text="x" * 20000,
            structured=lambda: pytest.fail("the parsed text is enough"),
        )
        assert refs.load_result(offloaded.ref, executor=executor).data == ORDERS

    def test_text_without_structured_content_stays_text(self, storage, small_cap):
        executor = _executor()
        text = "\n".join(f"order {i}" for i in range(3000))
        offloaded = _store(_mcp(text), executor)
        stored = refs.load_result(offloaded.ref, executor=executor)
        assert stored.format == refs.FORMAT_TEXT and stored.data == text

    def test_several_texts_are_stored_as_a_list(self, storage, small_cap):
        executor = _executor()
        value = _mcp("Found 1,500 orders.", json.dumps(ORDERS[:700]), json.dumps(ORDERS[700:]))
        stored = refs.load_result(_store(value, executor).ref, executor=executor)
        assert stored.data[0] == "Found 1,500 orders."
        assert stored.data[1] == ORDERS[:700] and stored.data[2] == ORDERS[700:]

    def test_an_error_result_and_other_content_are_kept_as_they_are(self):
        error = _mcp("boom", is_error=True)
        assert refs.stored_value(error, lambda: {"value": "x"}) is error
        mixed = {"content": [{"type": "text", "text": "[1]"}, {"type": "image", "note": "shown"}], "isError": False}
        assert refs.stored_value(mixed) is mixed
        assert refs.stored_value(mixed, lambda: {"value": [1, 2]}) == [1, 2]
        not_mcp = {"content": "[1, 2]", "title": "x"}
        assert refs.stored_value(not_mcp, lambda: pytest.fail("not an MCP result")) is not_mcp

    def test_an_mcp_result_sent_as_json_text_is_unwrapped_too(self):
        assert refs.stored_value(json.dumps(_mcp(json.dumps(ORDERS[:3])))) == ORDERS[:3]

    def test_a_filled_secret_only_escaped_in_the_text_is_stored_as_its_reference(self, storage, small_cap):
        executor = _executor()
        secret = 'pä"ss-123'
        executor.secret_values = {secret: "{{secret:API}}"}
        text = json.dumps([{"token": secret, "n": i} for i in range(500)])
        # The text escapes it, so a redaction of the text alone misses it.
        assert secret not in text
        stored = refs.load_result(_store(_mcp(text), executor).ref, executor=executor)
        assert stored.data[0] == {"token": "{{secret:API}}", "n": 0}

    def test_an_empty_json_block_is_parsed_too(self):
        assert refs.stored_value(_mcp("[]", "{}", "note")) == [[], {}, "note"]

    def test_a_background_jobs_result_is_stored_with_shown_secrets_as_references(
        self, storage, small_cap, monkeypatch
    ):
        monkeypatch.setattr(
            "docsgpt.monitors.secret_refs.exposed_values", lambda user: {"sk-live-9": "{{secret:K}}"}
        )
        rows = [{"key": "sk-live-9", "n": i} for i in range(500)]
        offloaded = refs.offload_job_result(
            _mcp(json.dumps(rows)), user="alice", conversation_id="conv-1", tool="list_keys", max_chars=16_000
        )
        stored = refs.load_result(offloaded.ref, executor=_executor())
        assert stored.data[0] == {"key": "{{secret:K}}", "n": 0}
        assert "array of 500 items" in offloaded.text and "query_tool_result" in offloaded.text

    def test_secrets_in_the_parsed_text_are_stored_as_references(self, storage, small_cap):
        executor = _executor(**{"sk-live-123": "{{secret:API}}"})
        rows = [{"token": "sk-live-123", "n": i} for i in range(500)]
        stored = refs.load_result(_store(_mcp(json.dumps(rows)), executor).ref, executor=executor)
        assert stored.data[0] == {"token": "{{secret:API}}", "n": 0}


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

    def test_a_pattern_on_a_non_list_says_it_was_not_applied(self, stored):
        out = refs.query_stored(stored, expression="length(@)", pattern="x")
        assert out["result"] == 3000
        assert "not applied" in out["pattern_note"]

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

    def test_a_catastrophic_pattern_times_out(self):
        text = "\n".join(["x" * 3000 + "!"] * 500)
        stored = refs.StoredResult(ref="res-20260101-bbbbbbbbbbbb", format=refs.FORMAT_TEXT, data=text)
        out = refs.query_stored(stored, pattern=r"(x+x+)+y")
        assert out.startswith("Error:") and "too long" in out

    def test_an_overlong_pattern_is_refused(self, stored):
        out = refs.query_stored(stored, pattern="a" * (refs.PATTERN_MAX_CHARS + 1))
        assert out.startswith("Error:") and "longer than" in out

    def test_a_long_line_pages_in_parts(self):
        line = "a" * 4500 + "needle"
        stored = refs.StoredResult(ref="res-20260101-bbbbbbbbbbbb", format=refs.FORMAT_TEXT, data=f"short\n{line}")
        first = refs.query_stored(stored, limit=2)
        assert "1: short" in first and "2 (part 1/3): " in first
        assert "offset=2" in first
        last = refs.query_stored(stored, offset=3)
        assert "2 (part 3/3): " in last and last.rstrip().endswith("needle")
        matched = refs.query_stored(stored, pattern="needle")
        assert "1 lines matching" in matched and "2 (part 3/3): " in matched

    def test_short_lines_are_one_entry_each(self, stored):
        out = refs.query_stored(stored, limit=3)
        assert "entries 1-3 of 5,000 lines;" in out

    def test_a_line_past_the_match_cap_is_noted(self):
        line = "a" * refs.MATCH_MAX_CHARS + "needle"
        stored = refs.StoredResult(ref="res-20260101-bbbbbbbbbbbb", format=refs.FORMAT_TEXT, data=f"needle\n{line}")
        out = refs.query_stored(stored, pattern="needle")
        assert "1 lines matching" in out
        assert f"longer than {refs.MATCH_MAX_CHARS:,} characters" in out

    def test_a_mid_sized_object_matches_without_a_note(self):
        items = [{"id": i, "blob": "y" * 8000, "state": "closed" if i % 2 else "open"} for i in range(20)]
        stored = refs.StoredResult(ref="res-20260101-aaaaaaaaaaaa", format=refs.FORMAT_JSON, data=items)
        out = refs.query_stored(stored, pattern='"state": "closed"', limit=50)
        assert out["total"] == 10
        assert "pattern_note" not in out

    def test_an_item_past_the_match_cap_is_noted(self):
        items = [{"blob": "z" * refs.MATCH_MAX_CHARS, "state": "closed"}]
        stored = refs.StoredResult(ref="res-20260101-aaaaaaaaaaaa", format=refs.FORMAT_JSON, data=items)
        out = refs.query_stored(stored, pattern="closed")
        assert out["total"] == 0
        assert "longer than" in out["pattern_note"]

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
        missing = tool.execute_action(QUERY_TOOL_RESULT, ref="res-20260101-cccccccccccc")
        assert "no stored result" in missing and "another participant" in missing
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

    def test_the_final_round_cuts_instead_of_storing(self, storage, small_cap, tmp_path):
        executor = _executor()
        agent, tools_dict = self._agent(executor)
        out = bound_tool_result_for_llm(agent, tools_dict, "c1", ITEMS, tool="fetch", final=True)
        assert "tool result truncated" in out
        assert QUERY_TOOL_RESULT not in tools_dict
        assert not os.path.exists(tmp_path / refs.ROOT)

    def test_a_tool_owning_the_name_means_the_result_is_cut(self, storage, small_cap, tmp_path):
        executor = _executor()
        tools_dict = {
            "mine": {
                "id": "mine",
                "name": "custom",
                "actions": [{"name": QUERY_TOOL_RESULT, "active": True, "parameters": {}}],
                "config": {},
            }
        }
        agent = SimpleNamespace(tool_executor=executor, tools=executor.prepare_tools_for_llm(tools_dict))
        out = bound_tool_result_for_llm(agent, tools_dict, "c1", ITEMS, tool="fetch")
        assert "tool result truncated" in out
        assert not os.path.exists(tmp_path / refs.ROOT)

    def test_past_the_context_limit_the_result_is_cut(self, storage, small_cap, tmp_path):
        executor = _executor()
        agent, tools_dict = self._agent(executor)
        agent.context_limit_reached = True
        out = bound_tool_result_for_llm(agent, tools_dict, "c1", ITEMS, tool="fetch")
        assert "tool result truncated" in out
        assert not os.path.exists(tmp_path / refs.ROOT)

    def test_a_client_result_is_marked_on_its_record(self, storage, small_cap):
        executor = _executor()
        agent, tools_dict = self._agent(executor)
        record = {"call_id": "x1", "tool_name": "client", "action_name": "lookup"}
        out = bound_tool_result_for_llm(agent, tools_dict, "x1", json.dumps(ITEMS), tool="lookup", record=record)
        assert record["result_ref"] in out

    def test_an_mcp_result_held_with_its_structured_content_is_stored_as_that(self, storage, small_cap):
        executor = _executor()
        agent, tools_dict = self._agent(executor)
        executor.tool_calls.append({"call_id": "c1", "tool_name": "mcp_tool", "action_name": "fetch"})
        executor._held_structured = {
            "call_id": "c1", "value": {"orders": ORDERS}, "secrets": {}, "tool_name": "mcp_tool",
            "action_name": "fetch",
        }

        out = bound_tool_result_for_llm(agent, tools_dict, "c1", _mcp("Found the orders. " * 300), tool="fetch")

        ref = executor.tool_calls[-1]["result_ref"]
        assert ref in out and "orders (array of 1,500 items" in out
        assert refs.load_result(ref, executor=executor).data == {"orders": ORDERS}
        assert executor._held_structured is None

    def test_a_job_result_check_job_shows_by_ref_makes_the_query_tool_callable(self, storage, small_cap):
        executor = _executor()
        agent, tools_dict = self._agent(executor)
        executor.tool_calls.append({"call_id": "j1", "tool_name": "check_job", "action_name": "check_job"})
        view = {"job_id": "job-1", "status": "completed", "result": "stored", "result_ref": "res-20261205-aaaaaaaaaaaa"}

        assert bound_tool_result_for_llm(agent, tools_dict, "j1", view, tool="check_job") is view

        assert executor.tool_calls[-1]["result_ref"] == "res-20261205-aaaaaaaaaaaa"
        assert QUERY_TOOL_RESULT in [t["function"]["name"] for t in agent.tools]

    def test_another_tools_result_ref_key_offers_nothing(self, storage, small_cap):
        executor = _executor()
        agent, tools_dict = self._agent(executor)
        executor.tool_calls.append({"call_id": "c1", "tool_name": "read_webpage", "action_name": "fetch"})
        bound_tool_result_for_llm(agent, tools_dict, "c1", {"result_ref": "res-20261205-aaaaaaaaaaaa"}, tool="fetch")
        assert "result_ref" not in executor.tool_calls[-1]
        assert QUERY_TOOL_RESULT not in [t["function"]["name"] for t in agent.tools]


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
def test_handle_tool_calls_on_the_last_round_cuts(storage, small_cap, tmp_path):
    executor = _executor()
    executor.check_pause = Mock(return_value=None)

    def fake_execute(tools_dict, call):
        yield {"type": "tool_call", "data": {}}
        return ITEMS, "call_1"

    agent = Mock()
    agent._check_context_limit = Mock(return_value=False)
    agent._execute_tool_action = Mock(side_effect=fake_execute)
    agent.tool_executor = executor
    agent.tools = []
    handler = _Handler()
    handler._final_tool_round = True
    gen = handler.handle_tool_calls(agent, [ToolCall(id="call_1", name="fetch", arguments="{}")], {}, [])
    while True:
        try:
            next(gen)
        except StopIteration as stop:
            messages, _ = stop.value
            break
    assert "tool result truncated" in [m for m in messages if m.get("role") == "tool"][0]["content"]
    assert not os.path.exists(tmp_path / refs.ROOT)


@pytest.mark.unit
class TestLaterTurns:
    def test_replayed_result_points_to_the_ref(self):
        text = replayed_result({"result": "[{...", "result_ref": "res-20260101-aaaaaaaaaaaa"})
        assert "res-20260101-aaaaaaaaaaaa" in text and "query_tool_result" in text
        assert replayed_result({"result": "plain"}) == "plain"

    def test_text_has_ref(self):
        assert refs.text_has_ref("stored as ref res-20260101-aaaaaaaaaaaa, which query_tool_result reads")
        assert not refs.text_has_ref("xres-20260101-aaaaaaaaaaaa")
        assert not refs.text_has_ref("res-20260101-aaaaaaaaaaaab")
        assert not refs.text_has_ref(None)

    def test_history_has_refs(self):
        assert refs.history_has_refs([{"tool_calls": [{"result_ref": "res-20260101-aaaaaaaaaaaa"}]}])
        assert not refs.history_has_refs([{"tool_calls": [{"result": "x"}]}, {"prompt": "p"}])
        assert not refs.history_has_refs(None)

    @pytest.mark.parametrize(("cap", "refs_enabled"), [(200, True), (0, True), (0, False)])
    def test_a_conversation_with_a_stored_result_offers_the_query_tool(
        self, agent_base_params, mock_llm_creator, mock_llm_handler_creator, monkeypatch, cap, refs_enabled
    ):
        from docsgpt.agents.classic_agent import ClassicAgent

        monkeypatch.setattr(refs.settings, "TOOL_RESULT_MAX_TOKENS", cap)
        monkeypatch.setattr(refs.settings, "TOOL_RESULT_REFS_ENABLED", refs_enabled)
        history = [{"prompt": "p", "response": "r", "tool_calls": [{"result_ref": "res-20260101-aaaaaaaaaaaa"}]}]
        agent = ClassicAgent(**{**agent_base_params, "chat_history": history})
        agent._llm_supports_tools = lambda: True
        agent.tool_executor.conversation_id = "conv-1"
        tools = {}
        agent._prepare_tools(tools)
        assert (QUERY_TOOL_RESULT in tools) is refs_enabled
        assert any(t["function"]["name"] == QUERY_TOOL_RESULT for t in agent.tools) is refs_enabled

    def test_a_job_event_naming_a_ref_offers_the_query_tool_without_history(
        self, agent_base_params, mock_llm_creator, mock_llm_handler_creator
    ):
        from docsgpt.agents.classic_agent import ClassicAgent

        # The origin message can fall outside a compressed or trimmed replay; the event still names the ref.
        agent = ClassicAgent(**agent_base_params)
        agent._llm_supports_tools = lambda: True
        agent.tool_executor.conversation_id = "conv-1"
        agent._turn_query = "Its result is too long to show whole; it is stored as ref res-20260101-aaaaaaaaaaaa, which"
        tools = {}
        agent._prepare_tools(tools)
        assert QUERY_TOOL_RESULT in tools

        plain = ClassicAgent(**agent_base_params)
        plain._llm_supports_tools = lambda: True
        plain.tool_executor.conversation_id = "conv-1"
        plain._turn_query = "what changed in res-20260101-aaaa?"
        tools = {}
        plain._prepare_tools(tools)
        assert QUERY_TOOL_RESULT not in tools

    @pytest.mark.parametrize("case", ["no_conversation", "workflow_node", "schema_only"])
    def test_not_offered_where_its_refs_cannot_be_read(
        self, agent_base_params, mock_llm_creator, mock_llm_handler_creator, case
    ):
        from docsgpt.agents.classic_agent import ClassicAgent

        history = [{"prompt": "p", "response": "r", "tool_calls": [{"result_ref": "res-20260101-aaaaaaaaaaaa"}]}]
        params = {**agent_base_params, "chat_history": history}
        if case == "schema_only":
            params["json_schema"] = {"type": "object", "properties": {"a": {"type": "string"}}}
        agent = ClassicAgent(**params)
        agent._llm_supports_tools = lambda: True
        if case != "no_conversation":
            agent.tool_executor.conversation_id = "conv-1"
        if case == "workflow_node":
            agent.tool_executor.allowed_tool_ids = []
        tools = {}
        agent._prepare_tools(tools)
        assert QUERY_TOOL_RESULT not in tools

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
def test_research_steps_last_round_cuts(
    agent_base_params, mock_llm, mock_llm_handler, mock_llm_creator, mock_llm_handler_creator, small_cap, storage,
    tmp_path,
):
    from docsgpt.agents.research_agent import ResearchAgent

    agent = ResearchAgent(**agent_base_params)
    agent.tool_executor.conversation_id = "conv-1"
    agent.tool_executor._exposed_secrets = {}

    def gen_execute(tools_dict, tc, llm_class):
        return (ITEMS, "tc1")
        yield  # noqa: B901 - makes it a generator

    agent.tool_executor.execute = gen_execute
    mock_llm_handler.create_tool_message = Mock(
        side_effect=lambda call, result: {"role": "tool", "tool_call_id": call.id, "content": result}
    )
    call = ToolCall(id="tc1", name="fetch", arguments={})
    messages, _ = agent._execute_step_tools_with_refinement(
        [call], {}, [], agent.tool_executor, False, final_round=True
    )
    assert "tool result truncated" in messages[1]["content"]
    assert not os.path.exists(tmp_path / refs.ROOT)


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

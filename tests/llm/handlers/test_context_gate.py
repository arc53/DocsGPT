"""Pre-send context gate and per-tool-result cap.

Covers the two guards that keep tool-loop payloads inside the model's
context window: ``_bound_tool_response_for_llm`` (one giant tool result
must not enter the message array uncapped) and
``BaseAgent._enforce_context_window`` (an over-window payload is shrunk
or refused *before* the usage decorators run).
"""

import json
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import Mock, patch

import pytest

from docsgpt.agents.base import BaseAgent
from docsgpt.llm.handlers.base import (
    LLMHandler,
    LLMResponse,
    ToolCall,
    _bound_tool_response_for_llm,
    _cut_tool_response,
    _secret_redactor,
    _trim_json_for_llm,
)
from docsgpt.utils import num_tokens_from_string


class GateHandler(LLMHandler):
    def parse_response(self, response):
        kind = response.get("kind")
        if kind == "tool_call":
            return LLMResponse(
                content="",
                tool_calls=[ToolCall(id="1", name="t", arguments="{}", index=0)],
                finish_reason="tool_calls",
                raw_response=None,
            )
        return LLMResponse(
            content="", tool_calls=[], finish_reason="stop", raw_response=None
        )

    def create_tool_message(self, tool_call, result):
        return {
            "role": "tool",
            "tool_call_id": tool_call.id,
            "content": result if isinstance(result, str) else str(result),
        }

    def _iterate_stream(self, response):
        yield from response


class MockAgent(BaseAgent):
    def _gen_inner(self, query, log_context=None):
        yield {"answer": "test"}


@pytest.fixture
def agent() -> MockAgent:
    """Exercise the context gate without constructing a provider from the deployment's catalog."""
    return MockAgent(
        endpoint="test",
        llm_name="openai",
        model_id="gpt-4o",
        api_key="test-key",
        llm=Mock(model_id="gpt-4o"),
    )


@pytest.mark.unit
class TestBoundToolResponse:
    def test_small_result_passes_through_unchanged(self):
        result = {"status": "ok", "data": "small"}
        assert _bound_tool_response_for_llm(result) is result

    def test_oversized_result_is_truncated(self, monkeypatch):
        monkeypatch.setattr(
            "docsgpt.core.settings.settings.TOOL_RESULT_MAX_TOKENS",
            30,
            raising=False,
        )
        big = "word " * 2000
        bounded = _bound_tool_response_for_llm(big)
        assert "tool result truncated" in bounded
        assert len(bounded) < len(big)

    def test_zero_cap_disables_truncation(self, monkeypatch):
        monkeypatch.setattr(
            "docsgpt.core.settings.settings.TOOL_RESULT_MAX_TOKENS",
            0,
            raising=False,
        )
        big = "word " * 2000
        assert _bound_tool_response_for_llm(big) is big

    def test_handle_tool_calls_bounds_the_llm_copy(self, monkeypatch):
        """The message handed to the LLM is capped even though the executor
        returned the full result (journal/persistence keep the original)."""
        monkeypatch.setattr(
            "docsgpt.core.settings.settings.TOOL_RESULT_MAX_TOKENS",
            30,
            raising=False,
        )
        handler = GateHandler()
        big = "word " * 2000

        def fake_executor(tools_dict, call):
            yield {"type": "tool_call", "data": {}}
            return big, "call_1"

        mock_agent = Mock()
        mock_agent._check_context_limit = Mock(return_value=False)
        mock_agent._execute_tool_action = Mock(side_effect=fake_executor)
        mock_agent.tool_executor.check_pause = Mock(return_value=None)

        gen = handler.handle_tool_calls(
            mock_agent,
            [ToolCall(id="call_1", name="t", arguments="{}", index=0)],
            {},
            [],
        )
        while True:
            try:
                next(gen)
            except StopIteration as e:
                messages, pending = e.value
                break

        tool_messages = [m for m in messages if m.get("role") == "tool"]
        assert len(tool_messages) == 1
        assert "tool result truncated" in tool_messages[0]["content"]
        assert len(tool_messages[0]["content"]) < len(big)
        assert pending is None


@pytest.mark.unit
class TestEnforceContextWindow:
    def test_within_window_returns_messages_untouched(self, agent):
        messages = [{"role": "user", "content": "hello"}]
        with patch(
            "docsgpt.core.model_utils.get_token_limit", return_value=1000
        ):
            assert agent._enforce_context_window(messages) is messages

    def test_over_window_shrinks_tool_messages(self, agent):
        messages = [
            {"role": "user", "content": "question"},
            {"role": "tool", "tool_call_id": "1", "content": "word " * 2000},
        ]
        with patch(
            "docsgpt.core.model_utils.get_token_limit", return_value=1000
        ):
            shrunk = agent._enforce_context_window(messages)
        tool_content = shrunk[1]["content"]
        assert "truncated to fit context limit" in tool_content
        assert agent._calculate_current_context_tokens(shrunk) < 1000

    def test_impossible_payload_raises_before_dispatch(self, agent):
        # The bulk is NOT in tool messages, so shrinking cannot help.
        messages = [{"role": "user", "content": "word " * 3000}]
        with patch(
            "docsgpt.core.model_utils.get_token_limit", return_value=100
        ):
            with pytest.raises(ValueError, match="exceeds the model's context window"):
                agent._enforce_context_window(messages)

    def test_streaming_loop_gates_before_next_round(self):
        """handle_streaming must run the gate before dispatching the next
        round's gen_stream."""
        handler = GateHandler()
        order = []

        mock_agent = Mock()
        mock_agent.context_limit_reached = False
        mock_agent.tools = []
        mock_agent.model_id = "m"
        mock_agent._enforce_context_window = Mock(
            side_effect=lambda msgs: (order.append("gate"), msgs)[1]
        )
        mock_agent.llm.gen_stream = Mock(
            side_effect=lambda **kw: (order.append("dispatch"), [{"kind": "stop"}])[1]
        )

        def fake_tool_calls(a, calls, tools_dict, messages, **kwargs):
            yield {"type": "tool_call", "data": {}}
            return messages, None

        with patch.object(handler, "handle_tool_calls", fake_tool_calls):
            list(
                handler.handle_streaming(
                    mock_agent, [{"kind": "tool_call"}], {}, []
                )
            )

        assert order == ["gate", "dispatch"]


@pytest.mark.unit
class TestTinyCapTruncation:
    def test_tiny_cap_never_returns_more_than_original(self, monkeypatch):
        """keep==0 used to produce marker + FULL text (text[-0:] is the
        whole string) — a 'truncation' that grows the payload."""
        monkeypatch.setattr(
            "docsgpt.core.settings.settings.TOOL_RESULT_MAX_TOKENS",
            1,
            raising=False,
        )
        big = "word " * 500
        bounded = _bound_tool_response_for_llm(big)
        assert len(bounded) < len(big)
        assert isinstance(bounded, str)
        assert num_tokens_from_string(bounded) <= 1


def _set_cap(monkeypatch, tokens):
    monkeypatch.setattr(
        "docsgpt.core.settings.settings.TOOL_RESULT_MAX_TOKENS",
        tokens,
        raising=False,
    )


def _api_result(count, text="item"):
    """An ``api_tool`` result: the tool wraps the parsed JSON body in ``data``."""
    return {
        "status_code": 200,
        "message": "API call successful.",
        "data": {
            "total": count,
            "items": [{"id": i, "name": f"{text} {i}", "tags": ["a", "b"]} for i in range(count)],
        },
    }


def _split(bounded):
    """The JSON the model gets, and the note after it."""
    body, note = bounded.split("\n\n", 1)
    return json.loads(body), note


def _api_tool_with_budget(budget=None, *, tool_name="api_tool", action_name="list_items"):
    """One API tool whose action may carry a per-action token budget."""
    action = {"name": action_name, "active": True}
    if budget is not None:
        action["max_result_tokens"] = budget
    tool_id = f"id-{tool_name}"
    return {
        tool_id: {
            "id": tool_id,
            "name": tool_name,
            "config": {"actions": {action_name: action}},
        }
    }


def _executor_named(llm_name="list_items", *, tool_id="id-api_tool", action_name="list_items"):
    """An executor that resolves an LLM tool name to its tool row and action, as the real one does."""
    executor = type("Executor", (), {})()
    executor._name_to_tool = {llm_name: (tool_id, action_name)}
    return executor


def _note(tokens, cap, *kept):
    return (
        f"[... tool result truncated: {tokens:,} tokens exceeded the {cap:,}-token per-result limit; "
        f"{', '.join(kept)}; each cut is marked in place ...]"
    )


@pytest.mark.unit
class TestJsonAwareBound:
    def test_oversized_api_result_reaches_the_model_as_valid_json(self, monkeypatch):
        _set_cap(monkeypatch, 500)
        result = _api_result(500)
        tokens = num_tokens_from_string(str(result))

        bounded = _bound_tool_response_for_llm(result)

        trimmed, note = _split(bounded)
        assert trimmed["status_code"] == 200
        assert trimmed["message"] == "API call successful."
        assert trimmed["data"]["total"] == 500
        *kept, marker = trimmed["data"]["items"]
        assert kept and kept == result["data"]["items"][: len(kept)]
        assert marker == f"[... {500 - len(kept)} more items not shown]"
        assert note == _note(tokens, 500, f"lists keep their first {len(kept)} items")
        assert num_tokens_from_string(bounded) <= 500

    def test_json_text_result_is_trimmed_as_json(self, monkeypatch):
        """Client-supplied results and screened results reach the cap as text."""
        _set_cap(monkeypatch, 500)
        result = _api_result(500)

        bounded = _bound_tool_response_for_llm(json.dumps(result))

        trimmed, note = _split(bounded)
        *kept, _ = trimmed["data"]["items"]
        assert trimmed["data"]["total"] == 500
        assert kept == result["data"]["items"][: len(kept)]
        assert note == _note(
            num_tokens_from_string(json.dumps(result)), 500, f"lists keep their first {len(kept)} items"
        )
        assert num_tokens_from_string(bounded) <= 500

    def test_a_long_string_is_shortened_before_any_record_is_dropped(self, monkeypatch):
        _set_cap(monkeypatch, 2000)
        items = [{"id": i, "desc": "d" * 150} for i in range(10)]
        readme = "r" * 200_000
        result = {"items": items, "readme": readme}
        tokens = num_tokens_from_string(str(result))

        bounded = _bound_tool_response_for_llm(result)

        trimmed, note = _split(bounded)
        assert trimmed["items"] == items
        head, cut = trimmed["readme"].split("[... ", 1)
        assert readme.startswith(head)
        assert cut == f"{len(readme) - len(head)} more characters not shown]"
        assert note == _note(tokens, 2000, f"strings keep their first {len(head):,} characters")
        # The blob gets the budget the records leave, not just the 200-character floor.
        assert len(head) > 2000
        assert num_tokens_from_string(bounded) <= 2000

    @pytest.mark.parametrize("as_text", [False, True], ids=["dict", "json-text"])
    def test_mixed_density_result_fills_the_cap(self, monkeypatch, as_text):
        """Records that tokenize differently at the start and the end still get most of the budget."""
        _set_cap(monkeypatch, 2000)
        records = [{"id": i, "note": "plain words here"} for i in range(100)]
        records += [{"id": i, "note": "😀🎉🚀" * 5} for i in range(100, 200)]
        result = {"records": records}

        bounded = _bound_tool_response_for_llm(json.dumps(result) if as_text else result)

        trimmed, _ = _split(bounded)
        *kept, _ = trimmed["records"]
        assert kept == records[: len(kept)]
        assert 0.9 * 2000 <= num_tokens_from_string(bounded) <= 2000

    def test_long_non_ascii_fields_are_shortened_below_the_usual_floor(self, monkeypatch):
        """1,000 CJK characters take about as many tokens: a dict of such fields needs the lower floor."""
        _set_cap(monkeypatch, 20000)
        result = {f"field{i}": "東京の天気" * 200 for i in range(30)}
        assert num_tokens_from_string(json.dumps(result, ensure_ascii=False)) > 20000

        bounded = _bound_tool_response_for_llm(result)

        trimmed, note = _split(bounded)
        assert list(trimmed) == list(result)
        assert all(value.startswith("東京の天気" * 40) for value in trimmed.values())
        assert "strings keep their first" in note
        assert num_tokens_from_string(bounded) <= 20000

    @pytest.mark.parametrize("number", [float("nan"), float("inf")])
    def test_non_finite_numbers_get_the_text_cut_not_invalid_json(self, monkeypatch, number):
        _set_cap(monkeypatch, 100)
        result = {"x": number, "rows": list(range(1000))}

        bounded = _bound_tool_response_for_llm(result)

        assert bounded.startswith(str(result)[:20])
        assert "tool result truncated" in bounded

    def test_non_ascii_text_is_kept_unescaped(self, monkeypatch):
        _set_cap(monkeypatch, 500)
        result = _api_result(300, text="東京の天気")

        bounded = _bound_tool_response_for_llm(result)

        trimmed, _ = _split(bounded)
        assert "東京の天気 0" in bounded
        assert trimmed["data"]["items"][0] == result["data"]["items"][0]
        assert num_tokens_from_string(bounded) <= 500

    def test_pg_native_values_and_tuples_are_trimmed(self, monkeypatch):
        """``postgres_tool`` rows carry datetimes, decimals and bytes, and may come as tuples."""
        _set_cap(monkeypatch, 300)
        rows = tuple((i, datetime(2026, 1, 1, tzinfo=timezone.utc), Decimal("1.50"), b"\x00\x01") for i in range(400))

        bounded = _bound_tool_response_for_llm({"rows": rows})

        trimmed, _ = _split(bounded)
        *kept, marker = trimmed["rows"]
        assert kept[0] == [0, "2026-01-01T00:00:00+00:00", "1.50", "AAE="]
        assert marker == f"[... {400 - len(kept)} more items not shown]"
        assert num_tokens_from_string(bounded) <= 300

    def test_a_list_can_be_emptied_when_one_item_is_too_big(self, monkeypatch):
        _set_cap(monkeypatch, 100)
        result = {"status": "ok", "rows": [{f"col{c}": c for c in range(200)}]}

        trimmed, _ = _split(_bound_tool_response_for_llm(result))

        assert trimmed == {"status": "ok", "rows": ["[... 1 more item not shown]"]}

    def test_json_too_wide_to_trim_falls_back_to_the_text_cut(self, monkeypatch):
        """Thousands of keys have no list or string to shorten: the existing cut applies."""
        _set_cap(monkeypatch, 100)
        result = {f"k{i}": i for i in range(5000)}

        bounded = _bound_tool_response_for_llm(result)

        assert bounded.startswith(str(result)[:20])
        assert "tool result truncated" in bounded
        assert len(bounded) < len(str(result))

    @pytest.mark.parametrize(
        "text",
        [
            "[" * 100_000,
            "{" + '"a": 1, ' * 5000,
            "[not json " * 2000,
            json.dumps("a JSON string " * 2000),
        ],
        ids=["too-deep", "unterminated", "malformed", "json-scalar"],
    )
    def test_text_that_is_not_a_json_object_or_array_gets_the_text_cut(self, monkeypatch, text):
        _set_cap(monkeypatch, 100)

        bounded = _bound_tool_response_for_llm(text)

        assert "tool result truncated" in bounded
        assert len(bounded) < len(text)

    def test_small_json_text_passes_through_unchanged(self, monkeypatch):
        _set_cap(monkeypatch, 500)
        result = json.dumps(_api_result(2))
        assert _bound_tool_response_for_llm(result) is result

    def test_the_tool_message_the_model_gets_stays_within_the_cap(self, monkeypatch):
        from docsgpt.llm.handlers.openai import OpenAILLMHandler

        _set_cap(monkeypatch, 500)
        message = OpenAILLMHandler().create_tool_message(
            ToolCall(id="call_1", name="list", arguments={}), _bound_tool_response_for_llm(_api_result(500))
        )

        assert num_tokens_from_string(message["content"]) <= 500
        assert json.loads(message["content"].split("\n\n", 1)[0])["status_code"] == 200

    def test_a_result_that_cannot_be_stored_is_trimmed_as_json(self, monkeypatch):
        """With no query tool for the turn, ``bound_tool_result_for_llm`` cuts instead of storing."""
        from docsgpt.llm.handlers.base import bound_tool_result_for_llm

        _set_cap(monkeypatch, 500)
        result = _api_result(500)

        bounded = bound_tool_result_for_llm(None, None, "call_1", result)

        trimmed, _ = _split(bounded)
        *kept, _ = trimmed["data"]["items"]
        assert trimmed["status_code"] == 200
        assert kept == result["data"]["items"][: len(kept)]
        assert num_tokens_from_string(bounded) <= 500


@pytest.mark.unit
class TestPerActionTokenBudget:
    """An API action's ``max_result_tokens`` replaces the global per-result cap for that call."""

    def test_an_action_budget_overrides_a_larger_global_cap(self, monkeypatch):
        from docsgpt.llm.handlers.base import bound_tool_result_for_llm

        _set_cap(monkeypatch, 20_000)
        result = _api_result(400)

        bounded = bound_tool_result_for_llm(
            None,
            _api_tool_with_budget(300),
            "call_1",
            result,
            tool="list_items",
            executor=_executor_named(),
        )

        assert num_tokens_from_string(bounded) <= 300
        trimmed, note = _split(bounded)
        assert "300-token" in note
        *kept, _ = trimmed["data"]["items"]
        assert kept == result["data"]["items"][: len(kept)]
        assert len(kept) < 400

    def test_an_action_budget_above_the_global_cap_is_honored(self, monkeypatch):
        """The action's value replaces the global cap, it is not clamped to it."""
        from docsgpt.llm.handlers.base import bound_tool_result_for_llm

        _set_cap(monkeypatch, 300)
        result = _api_result(400)

        bounded = bound_tool_result_for_llm(
            None,
            _api_tool_with_budget(20_000),
            "call_1",
            result,
            tool="list_items",
            executor=_executor_named(),
        )

        assert bounded is result

    def test_no_action_budget_keeps_the_global_cap(self, monkeypatch):
        from docsgpt.llm.handlers.base import bound_tool_result_for_llm

        _set_cap(monkeypatch, 300)
        result = _api_result(400)

        bounded = bound_tool_result_for_llm(
            None,
            _api_tool_with_budget(),
            "call_1",
            result,
            tool="list_items",
            executor=_executor_named(),
        )

        assert num_tokens_from_string(bounded) <= 300
        _, note = _split(bounded)
        assert "300-token" in note

    @pytest.mark.parametrize("budget", [0, -5, -100, 1.9, "20000", "many", True, None, float("inf")])
    def test_an_unusable_budget_falls_back_to_the_global_cap(self, budget, monkeypatch):
        from docsgpt.llm.handlers.base import bound_tool_result_for_llm

        _set_cap(monkeypatch, 300)
        result = _api_result(400)

        bounded = bound_tool_result_for_llm(
            None,
            _api_tool_with_budget(budget),
            "call_1",
            result,
            tool="list_items",
            executor=_executor_named(),
        )

        assert num_tokens_from_string(bounded) <= 300
        _, note = _split(bounded)
        assert "300-token" in note

    def test_a_positive_integer_budget_of_500_is_honored(self, monkeypatch):
        """An exact positive integer is a valid override; only non-integers fall back."""
        from docsgpt.llm.handlers.base import bound_tool_result_for_llm

        _set_cap(monkeypatch, 20_000)
        result = _api_result(400)

        bounded = bound_tool_result_for_llm(
            None,
            _api_tool_with_budget(500),
            "call_1",
            result,
            tool="list_items",
            executor=_executor_named(),
        )

        assert num_tokens_from_string(bounded) <= 500
        _, note = _split(bounded)
        assert "500-token" in note

    def test_a_tool_other_than_api_tool_ignores_the_budget_key(self, monkeypatch):
        from docsgpt.llm.handlers.base import bound_tool_result_for_llm

        _set_cap(monkeypatch, 300)
        result = _api_result(400)

        bounded = bound_tool_result_for_llm(
            None,
            _api_tool_with_budget(20_000, tool_name="mcp_tool"),
            "call_1",
            result,
            tool="list_items",
            executor=_executor_named(tool_id="id-mcp_tool"),
        )

        assert isinstance(bounded, str)
        assert num_tokens_from_string(bounded) <= 300

    def test_an_unknown_llm_name_keeps_the_global_cap(self, monkeypatch):
        from docsgpt.llm.handlers.base import bound_tool_result_for_llm

        _set_cap(monkeypatch, 300)
        result = _api_result(400)

        bounded = bound_tool_result_for_llm(
            None,
            _api_tool_with_budget(20_000),
            "call_1",
            result,
            tool="not_this_turn",
            executor=_executor_named(),
        )

        assert isinstance(bounded, str)
        assert num_tokens_from_string(bounded) <= 300

    def test_an_unmapped_call_keeps_the_global_cap(self, monkeypatch):
        """A call the executor cannot resolve (no name map, or a client tool) uses the global cap."""
        from docsgpt.llm.handlers.base import bound_tool_result_for_llm

        _set_cap(monkeypatch, 300)
        result = _api_result(400)

        bounded = bound_tool_result_for_llm(
            None,
            _api_tool_with_budget(20_000),
            "call_1",
            result,
            tool="list_items",
            executor=type("Executor", (), {})(),
        )

        assert isinstance(bounded, str)
        assert num_tokens_from_string(bounded) <= 300


    @pytest.mark.parametrize("budget", [1, 5, 20, 40, 100])
    @pytest.mark.parametrize("result", ["word " * 1000, {"items": list(range(1000))}])
    def test_tiny_budget_includes_truncation_marker(self, monkeypatch, budget, result):
        from docsgpt.llm.handlers.base import bound_tool_result_for_llm

        _set_cap(monkeypatch, 20_000)
        bounded = bound_tool_result_for_llm(
            None,
            _api_tool_with_budget(budget),
            "call_1",
            result,
            tool="list_items",
            executor=_executor_named(),
            final=True,
        )
        assert isinstance(bounded, str)
        assert num_tokens_from_string(bounded) <= budget

    def test_small_result_keeps_original_object(self, monkeypatch):
        from docsgpt.llm.handlers.base import bound_tool_result_for_llm

        result = {"ok": True}
        bounded = bound_tool_result_for_llm(
            None, _api_tool_with_budget(20), "call_1", result,
            tool="list_items", executor=_executor_named(),
        )
        assert bounded is result


def _escaped_records(count, note):
    """A JSON object whose records carry ``note`` as written, escapes and all."""
    records = ",".join(f'{{"id": {i}, "note": "{note}"}}' for i in range(count))
    return '{"items": [' + records + "]}"


@pytest.mark.unit
class TestJsonTrimSafety:
    def test_a_secret_escaped_in_the_raw_text_is_redacted_before_the_trim(self):
        raw = _escaped_records(200, "\\u0073ecret123 filler filler filler")
        tokens = num_tokens_from_string(raw)
        executor = type("Executor", (), {"secret_values": {"secret123": "{{vault.token}}"}})()

        # Without the redaction the decoded secret reaches the model.
        assert "secret123" in _cut_tool_response(raw, tokens, 300, raw)

        bounded = _cut_tool_response(raw, tokens, 300, raw, _secret_redactor(executor))
        assert "secret123" not in bounded
        assert "{{vault.token}}" in bounded
        trimmed, _ = _split(bounded)
        assert trimmed["items"][0]["id"] == 0

    def test_a_lone_surrogate_escape_gets_the_text_cut_not_a_failed_encode(self):
        raw = _escaped_records(200, "\\ud83d filler filler filler")
        tokens = num_tokens_from_string(raw)

        assert _trim_json_for_llm(raw, tokens, 300, len(raw) / tokens) is None
        bounded = _cut_tool_response(raw, tokens, 300, raw)
        bounded.encode("utf-8")
        assert "\\ud83d" in bounded

    def test_a_number_a_float_cannot_hold_gets_the_text_cut(self):
        raw = '{"price": 0.12345678901234567890, "items": [' + ",".join(
            f'"{"filler " * 20}"' for _ in range(200)
        ) + "]}"
        tokens = num_tokens_from_string(raw)

        assert _trim_json_for_llm(raw, tokens, 300, len(raw) / tokens) is None
        assert "0.12345678901234567890" in _cut_tool_response(raw, tokens, 300, raw)

    def test_complete_json_that_fits_once_unescaped_is_kept_whole(self):
        raw = json.dumps({"rows": ["東京の天気" * 6]})
        tokens = num_tokens_from_string(raw)
        assert tokens > 100

        trimmed = _trim_json_for_llm(raw, tokens, 100, len(raw) / tokens)
        assert json.loads(trimmed) == {"rows": ["東京の天気" * 6]}

    def test_a_plain_number_still_trims_as_json(self):
        raw = '{"price": 0.5, "items": [' + ",".join(f'{{"id": {i}}}' for i in range(300)) + "]}"
        tokens = num_tokens_from_string(raw)

        trimmed, _ = _split(_cut_tool_response(raw, tokens, 300, raw))
        assert trimmed["price"] == 0.5

    def test_budget_exhaustion_escapes_the_trim(self):
        class Stopped(Exception):
            stops_run = True

        raw = _escaped_records(200, "filler filler")
        tokens = num_tokens_from_string(raw)
        with patch("docsgpt.llm.handlers.base._trim_json_for_llm", side_effect=Stopped()):
            with pytest.raises(Stopped):
                _cut_tool_response(raw, tokens, 300, raw)

"""Pre-send context gate and per-tool-result cap.

Covers the two guards that keep tool-loop payloads inside the model's
context window: ``_bound_tool_response_for_llm`` (one giant tool result
must not enter the message array uncapped) and
``BaseAgent._enforce_context_window`` (an over-window payload is shrunk
or refused *before* the usage decorators run).
"""

import json
import re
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
def agent():
    a = MockAgent(
        endpoint="test",
        llm_name="openai",
        model_id="gpt-4o",
        api_key="test-key",
    )
    a.llm = Mock()
    return a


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
        assert "truncated" in bounded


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


def _note(tokens, cap, *kept):
    total = tokens if isinstance(tokens, str) else f"{tokens:,}"
    return (
        f"[... tool result trimmed: {total} tokens exceeded the {cap:,}-token per-result limit; "
        f"{', '.join(kept)}; each cut is marked in place ...]"
    )


@pytest.mark.unit
class TestJsonAwareBound:
    def test_oversized_api_result_reaches_the_model_as_valid_json(self, monkeypatch):
        _set_cap(monkeypatch, 500)
        result = _api_result(500)
        tokens = num_tokens_from_string(json.dumps(result))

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
        tokens = num_tokens_from_string(json.dumps(result))

        bounded = _bound_tool_response_for_llm(result)

        trimmed, note = _split(bounded)
        assert trimmed["items"] == items
        head, cut = trimmed["readme"].split("[... ", 1)
        assert readme.startswith(head)
        assert cut == f"{len(readme) - len(head)} more characters not shown]"
        # A result this long is counted on a prefix only: the note gives a true lower bound.
        counted = re.match(r"\[\.\.\. tool result trimmed: more than ([\d,]+) tokens", note).group(1)
        assert 2000 < int(counted.replace(",", "")) < tokens
        assert note == _note(f"more than {counted}", 2000, f"strings keep their first {len(head):,} characters")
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

    def test_long_plain_text_is_cut_to_the_cap_as_before(self, monkeypatch):
        """Past the counted prefix, the text cut still sizes its start and end on the whole text."""
        _set_cap(monkeypatch, 20000)
        text = "<p>hello world</p>" * 100_000 + "東京の天気は晴れです" * 100_000

        bounded = _bound_tool_response_for_llm(text)

        assert f"[... tool result truncated: {num_tokens_from_string(text):,} tokens exceeded" in bounded
        assert num_tokens_from_string(bounded) <= 20000

    @pytest.mark.parametrize("number", [float("nan"), float("inf")])
    def test_non_finite_numbers_get_the_text_cut_not_invalid_json(self, monkeypatch, number):
        _set_cap(monkeypatch, 100)
        result = {"x": number, "rows": list(range(1000))}

        assert "tool result truncated" in _bound_tool_response_for_llm(result)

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

    def test_json_too_wide_to_trim_falls_back_to_a_json_text_cut(self, monkeypatch):
        """Thousands of keys have no list or string to shorten: the old cut applies, to JSON text."""
        _set_cap(monkeypatch, 100)
        result = {f"k{i}": i for i in range(5000)}

        bounded = _bound_tool_response_for_llm(result)

        assert bounded.startswith('{"k0": 0, "k1": 1')
        assert "tool result truncated" in bounded
        assert len(bounded) < len(json.dumps(result))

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

    def test_dict_under_the_cap_is_measured_as_the_json_the_model_gets(self, monkeypatch):
        """``str()`` of a dict counts fewer tokens than the escaped JSON the handlers send."""
        _set_cap(monkeypatch, 1100)
        result = _api_result(40, text="東京")
        assert num_tokens_from_string(str(result)) <= 1100 < num_tokens_from_string(json.dumps(result))

        bounded = _bound_tool_response_for_llm(result)

        # Unescaped, the whole result fits: nothing is cut and no note is added.
        assert json.loads(bounded) == result
        assert "東京 39" in bounded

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

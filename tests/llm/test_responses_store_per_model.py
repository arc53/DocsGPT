"""Per-model ``responses_store: false``: unchained Responses requests for one model.

Some models do not reuse the prompt cache across requests chained with
``previous_response_id``, while the same conversation sent as the full input
on every request caches normally. ``responses_store: false`` in a model's
catalog entry turns store mode off for that model only: no
``previous_response_id`` (within a turn or across turns), ``store`` false, the
full input on every request, reasoning carried as encrypted items. Every other
model keeps chaining while ``OPENAI_RESPONSES_STORE`` is on.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from docsgpt.core.model_settings import ModelCapabilities
from tests.llm.test_openai_responses import _bare_agent, _make_llm, _ns

pytestmark = pytest.mark.unit


def _caps(**overrides) -> ModelCapabilities:
    return ModelCapabilities(supports_tools=True, api_flavor="responses", **overrides)


def _tool_round_response(rid: str, call_id: str):
    """A response that reasoned, then called one tool."""
    return _ns(
        id=rid,
        status="completed",
        error=None,
        incomplete_details=None,
        usage=None,
        output=[
            _ns(type="reasoning", id=f"rs_{rid}", encrypted_content=f"enc_{rid}", summary=[]),
            _ns(type="function_call", call_id=call_id, id=f"fc_{rid}", name="search", arguments="{}"),
        ],
    )


def _answer_response(rid: str):
    return _ns(
        id=rid,
        status="completed",
        error=None,
        incomplete_details=None,
        usage=None,
        output=[_ns(type="message", content=[_ns(type="output_text", text="done")])],
    )


_TOOLS = [{"type": "function", "function": {"name": "search", "parameters": {"type": "object"}}}]


def _run_two_rounds(llm):
    """Drive a tool round then the answer; return the params of both requests."""
    sent = []
    responses = iter([_tool_round_response("resp_1", "call_1"), _answer_response("resp_2")])

    def _create(**params):
        sent.append(params)
        return next(responses)

    llm.client.responses.create = MagicMock(side_effect=_create)
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "find it"},
    ]
    first = llm._responses_gen("m", messages, tools=_TOOLS)
    call = first.message.tool_calls[0]
    messages += [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": call.id, "type": "function", "function": {"name": "search", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "tool_call_id": call.id, "content": "result"},
    ]
    llm._responses_gen("m", messages, tools=_TOOLS)
    return sent


class TestUnchainedModel:
    def test_tool_round_sends_full_input_with_encrypted_reasoning(self, monkeypatch):
        llm = _make_llm(monkeypatch, _caps(responses_store=False), store_responses=True)

        first, second = _run_two_rounds(llm)

        for params in (first, second):
            assert "previous_response_id" not in params
            assert params["store"] is False
            assert params["include"] == ["reasoning.encrypted_content"]
        types = [item.get("type") or item.get("role") for item in second["input"]]
        assert types == ["system", "user", "reasoning", "function_call", "function_call_output"]
        reasoning = second["input"][2]
        assert reasoning["encrypted_content"] == "enc_resp_1"

    def test_a_passed_previous_response_id_is_not_chained(self, monkeypatch):
        llm = _make_llm(monkeypatch, _caps(responses_store=False), store_responses=True)
        llm.client.responses.create = MagicMock(return_value=_answer_response("resp_9"))

        llm._responses_gen(
            "m",
            [{"role": "system", "content": "sys"}, {"role": "user", "content": "again"}],
            previous_response_id="resp_prev",
        )

        params = llm.client.responses.create.call_args.kwargs
        assert "previous_response_id" not in params
        assert params["store"] is False
        assert [item.get("role") for item in params["input"]] == ["system", "user"]

    def test_exported_state_has_no_response_id(self, monkeypatch):
        llm = _make_llm(monkeypatch, _caps(responses_store=False), store_responses=True)
        _run_two_rounds(llm)

        state = llm.export_responses_state()

        assert state["response_id"] is None
        assert llm.responses_store_enabled() is False

    def test_chain_key_does_not_depend_on_the_option(self, monkeypatch):
        """The key scopes saved replay state (reasoning, tool rounds), which
        stays valid when the option flips; chaining is gated separately."""
        unchained = _make_llm(monkeypatch, _caps(responses_store=False), store_responses=True)
        chained = _make_llm(monkeypatch, _caps(), store_responses=True)

        assert unchained.responses_chain_key() == chained.responses_chain_key()

    def test_state_saved_while_chaining_resumes_unchained_with_its_reasoning(self, monkeypatch):
        """A checkpoint saved before the model opted out still restores its
        encrypted reasoning; the resumed request replays it by value instead
        of chaining onto the saved response id."""
        before = _make_llm(monkeypatch, _caps(), store_responses=True)
        before.client.responses.create = MagicMock(return_value=_tool_round_response("resp_1", "call_1"))
        messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "find it"}]
        before._responses_gen("m", messages, tools=_TOOLS)
        state = before.export_responses_state()
        assert state["response_id"] == "resp_1"

        after = _make_llm(monkeypatch, _caps(responses_store=False), store_responses=True)
        assert after.import_responses_state(state) is True
        after.client.responses.create = MagicMock(return_value=_answer_response("resp_2"))
        messages += [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "search", "arguments": "{}"}}],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "result"},
        ]
        after._responses_gen("m", messages, tools=_TOOLS)

        params = after.client.responses.create.call_args.kwargs
        assert "previous_response_id" not in params
        assert params["store"] is False
        reasoning = [item for item in params["input"] if item.get("type") == "reasoning"]
        assert [item["encrypted_content"] for item in reasoning] == ["enc_resp_1"]

    def test_unchained_call_is_logged_as_disabled(self, monkeypatch):
        llm = _make_llm(monkeypatch, _caps(responses_store=False), store_responses=True)
        llm.note_chain_turn(None)
        llm.client.responses.create = MagicMock(return_value=_answer_response("resp_1"))

        llm._responses_gen("m", [{"role": "user", "content": "hi"}], previous_response_id="resp_prev")

        assert llm._chain_reset_reason == "disabled"


class TestOtherModelsStillChain:
    def test_default_model_chains_the_tool_round(self, monkeypatch):
        llm = _make_llm(monkeypatch, _caps(), store_responses=True)

        first, second = _run_two_rounds(llm)

        assert first["store"] is True
        assert "previous_response_id" not in first
        assert second["store"] is True
        assert second["previous_response_id"] == "resp_1"
        assert [item.get("type") for item in second["input"]] == ["function_call_output"]
        assert llm.responses_store_enabled() is True

    def test_option_cannot_turn_store_on_when_the_setting_is_off(self, monkeypatch):
        llm = _make_llm(monkeypatch, _caps(responses_store=True), store_responses=False)

        first, second = _run_two_rounds(llm)

        assert second["store"] is False
        assert "previous_response_id" not in second
        assert llm.responses_store_enabled() is False


class TestAgentCrossTurn:
    def test_unchained_model_never_chains_onto_the_previous_turn(self, monkeypatch):
        from docsgpt.agents import base as base_mod

        monkeypatch.setattr(base_mod.settings, "OPENAI_RESPONSES_STORE", True)
        agent = _bare_agent()
        agent.llm = _ns(
            capabilities=_caps(responses_store=False),
            _last_response_id="resp_1",
            _last_usage=None,
            _uses_responses_api=lambda: True,
            responses_chain_key=lambda: "chain-current",
            export_responses_state=lambda: {"reasoning_items": [{"id": "rs_1"}]},
        )

        metadata = list(agent._emit_responses_metadata())[0]["metadata"]

        assert "response_id" not in metadata
        assert "response_chain_key" not in metadata
        assert metadata["responses_state"]["reasoning_items"][0]["id"] == "rs_1"

    def test_default_model_keeps_the_response_id(self, monkeypatch):
        from docsgpt.agents import base as base_mod

        monkeypatch.setattr(base_mod.settings, "OPENAI_RESPONSES_STORE", True)
        agent = _bare_agent()
        agent.llm = _ns(
            capabilities=_caps(),
            _last_response_id="resp_1",
            _last_usage=None,
            _uses_responses_api=lambda: True,
            responses_chain_key=lambda: "chain-current",
            export_responses_state=lambda: None,
        )

        metadata = list(agent._emit_responses_metadata())[0]["metadata"]

        assert metadata["response_id"] == "resp_1"

    def test_history_written_while_chaining_still_replays_after_opting_out(self, monkeypatch):
        """Saved reasoning and tool rounds stay usable; only the response id is not chained onto."""
        chained = _make_llm(monkeypatch, _caps(), store_responses=True)
        saved = {"chain_key": chained.responses_chain_key(), "reasoning_items": [{"id": "rs_1"}]}
        agent = _bare_agent()
        agent.llm = _make_llm(monkeypatch, _caps(responses_store=False), store_responses=True)

        assert agent._compatible_responses_state({"responses_state": saved}) == saved

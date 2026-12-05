"""The structured content of an MCP call, kept for code that calls tools and screened like the model's copy."""

from unittest.mock import Mock

import pytest

from docsgpt.agents.tool_executor import ToolExecutor


@pytest.fixture(autouse=True)
def _no_exposed_secrets(monkeypatch):
    # No database here: the user showed the assistant no secrets.
    monkeypatch.setattr("docsgpt.monitors.secret_refs.exposed_values_strict", lambda user: {})


def _tools_dict():
    return {
        "t1": {
            "id": "00000000-0000-0000-0000-0000000000aa",
            "name": "mcp_tool",
            "config": {},
            "actions": [{"name": "list_issues", "description": "List", "active": True,
                         "parameters": {"properties": {}}}],
        }
    }


def _call(call_id="c1"):
    call = Mock()
    call.name = "list_issues"
    call.id = call_id
    call.arguments = "{}"
    return call


def _run(executor, call_id="c1"):
    gen = executor.execute(_tools_dict(), _call(call_id), "MockLLM")
    while True:
        try:
            next(gen)
        except StopIteration as stop:
            return stop.value


@pytest.fixture
def tool(mock_tool_manager, monkeypatch):
    monkeypatch.setattr(
        "docsgpt.agents.tool_executor.ToolActionParser",
        lambda _cls, **kw: Mock(parse_args=Mock(return_value=("t1", "list_issues", {}))),
    )
    tool = mock_tool_manager.load_tool.return_value
    tool.execute_action = Mock(return_value={"content": [{"type": "text", "text": "2 issues"}], "isError": False})
    tool.take_app_result = Mock(return_value=None)
    tool.take_structured_result = Mock(return_value={"value": {"count": 2, "issues": [{"id": 1}, {"id": 2}]}})
    return tool


@pytest.mark.unit
class TestStructuredResult:
    def test_kept_when_asked_for(self, tool):
        executor = ToolExecutor(user="u1")
        executor.keep_structured_results = True

        result, _call_id = _run(executor)

        assert result == {"content": [{"type": "text", "text": "2 issues"}], "isError": False}
        assert executor.structured_result == {"value": {"count": 2, "issues": [{"id": 1}, {"id": 2}]}}

    def test_drained_but_not_kept_by_default(self, tool):
        executor = ToolExecutor(user="u1")

        _run(executor)

        assert executor.structured_result is None
        tool.take_structured_result.assert_called_once()

    def test_a_later_call_does_not_see_an_earlier_value(self, tool):
        executor = ToolExecutor(user="u1")
        executor.keep_structured_results = True
        _run(executor)
        tool.take_structured_result.return_value = None

        _run(executor, call_id="c2")

        assert executor.structured_result is None

    def test_secrets_are_put_back_to_their_references(self, tool, monkeypatch):
        tool.take_structured_result.return_value = {"value": {"token": "raw-secret\x07"}}
        executor = ToolExecutor(user="u1")
        executor.keep_structured_results = True
        monkeypatch.setattr(executor, "exposed_secrets", lambda: {"raw-secret": "{{link_secret:ABCDEF}}"})

        _run(executor)

        assert executor.structured_result == {"value": {"token": "{{link_secret:ABCDEF}}"}}

    def test_screened_on_its_own_and_dropped_when_the_guardrail_changes_it(self, tool, monkeypatch):
        tool.take_structured_result.return_value = {"value": {"token": "sk-secret"}}
        executor = ToolExecutor(user="u1")
        executor.keep_structured_results = True
        scanned = []

        def guardrail(result, *_):
            scanned.append(result)
            return "[masked]" if "sk-secret" in str(result) else result

        monkeypatch.setattr(executor, "_guardrail_tool_result", guardrail)

        result, _call_id = _run(executor)

        assert result["content"][0]["text"] == "2 issues"
        assert {"token": "sk-secret"} in scanned
        assert executor.structured_result is None

    def test_none_when_the_models_copy_was_withheld(self, tool, monkeypatch):
        executor = ToolExecutor(user="u1")
        executor.keep_structured_results = True
        monkeypatch.setattr(executor, "_guardrail_tool_result", lambda result, *_: "[masked]")

        _run(executor)

        assert executor.structured_result is None
        tool.take_structured_result.assert_called_once()


@pytest.mark.unit
class TestHeldForAStoredResult:
    def test_held_unscreened_and_screened_once_when_asked_for_by_its_call(self, tool, monkeypatch):
        executor = ToolExecutor(user="u1")
        scanned = []

        def guardrail(result, *_):
            scanned.append(result)
            return result

        monkeypatch.setattr(executor, "_guardrail_tool_result", guardrail)
        _run(executor)
        # Only the model's copy was screened during the call.
        assert len(scanned) == 1

        assert executor.screened_structured("other") is None
        _run(executor, call_id="c2")
        assert executor.screened_structured("c2") == {"value": {"count": 2, "issues": [{"id": 1}, {"id": 2}]}}
        assert {"count": 2, "issues": [{"id": 1}, {"id": 2}]} in scanned
        assert executor.screened_structured("c2") is None

    def test_secrets_are_put_back_and_a_changed_screen_drops_it(self, tool, monkeypatch):
        tool.take_structured_result.return_value = {"value": {"token": "raw-secret"}}
        executor = ToolExecutor(user="u1")
        monkeypatch.setattr(executor, "exposed_secrets", lambda: {"raw-secret": "{{link_secret:ABCDEF}}"})
        _run(executor)
        assert executor.screened_structured("c1") == {"value": {"token": "{{link_secret:ABCDEF}}"}}

        # The model's copy ("2 issues") is clean; only the structured content trips the guardrail.
        monkeypatch.setattr(
            executor, "_guardrail_tool_result", lambda result, *_: "[masked]" if "sk-" in str(result) else result
        )
        tool.take_structured_result.return_value = {"value": {"token": "sk-live"}}
        _run(executor, call_id="c3")
        assert executor.screened_structured("c3") is None

    def test_not_held_when_the_models_copy_was_withheld_or_a_later_call_ran(self, tool, monkeypatch):
        executor = ToolExecutor(user="u1")
        _run(executor)
        tool.take_structured_result.return_value = None
        _run(executor, call_id="c2")
        assert executor.screened_structured("c1") is None

        tool.take_structured_result.return_value = {"value": {"count": 1}}
        monkeypatch.setattr(executor, "_guardrail_tool_result", lambda result, *_: "[masked]")
        _run(executor, call_id="c4")
        assert executor.screened_structured("c4") is None

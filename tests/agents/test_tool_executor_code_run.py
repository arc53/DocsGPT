"""What the chat shows of a code run: the files it read, what it printed, why it failed."""

from unittest.mock import Mock

import pytest

from docsgpt.agents.tool_executor import ToolExecutor
from docsgpt.agents.tools.code_executor import CodeExecutorTool

TOOL_ID = "t1"
OK = {
    "status": "ok",
    "session": "new",
    "environment": "Python 3.12. " + "Packages: pandas. " * 150,
    "stdout_tail": "212 rows",
    "artifacts": [],
    "inputs_loaded": ["inputs/late-fees-2026.csv"],
}


def _run(monkeypatch, payload, executor=None):
    """The saved call and the model's copy of a run that returned ``payload``."""
    monkeypatch.setattr("docsgpt.monitors.secret_refs.exposed_values_strict", lambda user: {})
    monkeypatch.setattr(CodeExecutorTool, "execute_action", lambda self, action, **kwargs: dict(payload))
    executor = executor or ToolExecutor(user="u1")
    monkeypatch.setattr(executor, "_get_or_load_tool", lambda *args, **kwargs: CodeExecutorTool({}, user_id="u1"))
    action = {"name": "run_code", "description": "Run", "active": True,
              "parameters": {"properties": {"code": {"type": "string"}}, "required": ["code"]}}
    tools = {TOOL_ID: {"id": TOOL_ID, "name": "code_executor", "config": {}, "actions": [action]}}
    executor.prepare_tools_for_llm(tools)
    call = Mock(id="c1", arguments='{"code": "print(1)"}', thought_signature=None)
    call.name = "run_code"
    steps = executor.execute(tools, call, "MockLLM")
    events = []
    while True:
        try:
            events.append(next(steps))
        except StopIteration as stop:
            [saved] = executor.get_truncated_tool_calls()
            assert events[-1]["data"].get("run") == saved.get("run")
            return saved, stop.value[0]


@pytest.mark.unit
class TestCodeRun:
    def test_the_files_and_the_output_are_kept_whole(self, monkeypatch):
        saved, model = _run(monkeypatch, OK)
        assert saved["run"] == {"files": ["late-fees-2026.csv"], "output": "212 rows"}
        assert "212 rows" not in saved["result"]
        assert model == OK

    def test_a_failed_run_says_why(self, monkeypatch):
        saved, _ = _run(monkeypatch, {"status": "error", "stdout_tail": "half\n", "error": "KeyError: 'fee'"})
        assert saved["status"] == "error"
        assert saved["run"] == {"files": [], "output": "half\n", "error": "KeyError: 'fee'"}

    def test_output_a_guardrail_masked_is_not_shown_beside_the_masked_text(self, monkeypatch):
        executor = ToolExecutor(user="u1")
        monkeypatch.setattr(executor, "_guardrail_tool_result", lambda result, *_: "[masked]")
        saved, _ = _run(monkeypatch, OK, executor)
        assert "run" not in saved

    def test_a_secret_the_model_may_read_is_not_kept(self, monkeypatch):
        executor = ToolExecutor(user="u1")
        monkeypatch.setattr(executor, "exposed_secrets", lambda: {"raw-secret": "{{link_secret:ABCDEF}}"})
        saved, _ = _run(monkeypatch, {**OK, "stdout_tail": "raw-secret"}, executor)
        assert saved["run"]["output"] == "{{link_secret:ABCDEF}}"

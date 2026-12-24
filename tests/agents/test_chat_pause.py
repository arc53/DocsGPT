"""Chat approvals must still describe an available operation at the point of use."""

from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import Connection, text

from docsgpt.agents import chat_pause
from docsgpt.agents.chat_pause import CHANGED, UNAVAILABLE, ChatResume, restore_tools, snapshot
from docsgpt.agents.tool_executor import ToolExecutor
from docsgpt.agents.tools.wiki import add_wiki_tool
from docsgpt.background import handoff
from docsgpt.background.context import BackgroundContext
from docsgpt.connectors import resolve, service
from docsgpt.connectors.resolve import ResolvedConnection
from docsgpt.core.run_budget import RunDeadlineExceeded

TOOL_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


def _pending(tool: str = "github", action: str = "create_issue", key: str = "0") -> dict:
    """Build the approval card for one call."""
    return {
        "call_id": "c1",
        "pause_type": "awaiting_approval",
        "tool_name": tool,
        "tool_id": key,
        "name": action,
        "action_name": action,
        "arguments": {},
    }


def _pause(executor: ToolExecutor, tools: dict, call: dict) -> tuple[dict, ChatResume]:
    """Resume from just the tools and approval context that survived the pause."""
    state = {"tools_dict": tools, "pending_tool_calls": [call]}
    saved, context = snapshot(executor, state)
    return saved, ChatResume({**state, "tools_dict": saved, "agent_config": {"chat_pause": context}}, dict)


@pytest.fixture
def executor() -> ToolExecutor:
    """A chat with no exposed secrets and one unambiguous action."""
    executor = ToolExecutor(user="alice")
    executor._exposed_secrets = {}
    executor._name_to_tool = {"create_issue": ("0", "create_issue")}
    return executor


def test_turn_local_tools_restore_only_the_credentials_they_need(executor: ToolExecutor) -> None:
    """Refreshing a session preserves a wiki approval, but switching its source invalidates it."""
    old = {"api_key": "old-provider", "user_api_key": "old-agent", "decoded_token": {"sub": "alice"}}
    tools = {"internal": {"name": "internal_search", "config": {"source": "docs", **old}}}
    add_wiki_tool(tools, {"source_id": "docs", "source_owner_id": "alice", "approval_required": True, **old})
    executor.merge_client_tools(tools, [{"name": "get_weather"}])
    executor.prepare_tools_for_llm(tools)
    call = _pending("wiki", "wiki_create", "wiki")
    saved, resume = _pause(executor, tools, call)
    assert saved["internal"]["config"] == {"source": "docs"}
    assert "decoded_token" not in saved["wiki"]["config"]

    new = {"api_key": "provider", "user_api_key": "agent", "decoded_token": {"sub": "alice", "fresh": True}}
    restored = restore_tools(executor, saved, new)
    assert list(restored) == list(tools)
    assert restored["internal"]["config"] == {"source": "docs", **new}
    assert restored["wiki"]["config"] == {**saved["wiki"]["config"], "decoded_token": new["decoded_token"]}
    assert restored["ct0"] == tools["ct0"]
    assert resume.refusal(executor, restored, call) is None
    restored["wiki"]["config"]["source_id"] = "other"
    assert resume.refusal(executor, restored, call) == CHANGED


def test_missing_or_client_tool_cannot_receive_server_approval(executor: ToolExecutor) -> None:
    """A missing tool leaves no approval to transfer to a client replacement."""
    call = _pending()
    _, resume = _pause(executor, {}, call)
    assert resume.approvals == {}
    assert resume.refusal(executor, {}, call) == UNAVAILABLE
    assert resume.refusal(executor, {"0": {"client_side": True}}, call) == UNAVAILABLE


def test_approval_cannot_cross_api_wire_versions(executor: ToolExecutor, monkeypatch: pytest.MonkeyPatch) -> None:
    """A boolean path can address a different destination after upgrading or rolling back."""
    action = {
        "name": "create_issue", "method": "POST", "url": "https://example.test/{live}",
        "query_params": {"properties": {"live": {"type": "boolean"}}},
    }
    tools = {"0": {"id": TOOL_ID, "name": "api_tool", "config": {"actions": {"create_issue": action}}}}
    call = _pending("api_tool")
    call["arguments"] = {"live": False}
    _, resume = _pause(executor, tools, call)
    assert resume.refusal(executor, tools, call) is None
    monkeypatch.setattr(chat_pause, "API_REQUEST_VERSION", 1, raising=False)
    assert resume.refusal(executor, tools, call) == CHANGED
    assert ("0", "create_issue") in resume.fresh


def test_api_action_name_must_agree_with_its_key(executor: ToolExecutor) -> None:
    """An action stored under another name cannot inherit the original approval."""
    action = {"name": "create_issue", "method": "POST", "url": "https://example.test/issues"}
    tools = {"0": {"id": TOOL_ID, "name": "api_tool", "config": {"actions": {"create_issue": action}}}}
    call = _pending("api_tool")
    _, resume = _pause(executor, tools, call)
    assert resume.refusal(executor, tools, call) is None
    action["name"] = "delete_issue"
    assert resume.refusal(executor, tools, call) == CHANGED
    assert resume.fresh == {("0", "create_issue")}


@pytest.fixture
def implicit_mcp(monkeypatch: pytest.MonkeyPatch) -> tuple[dict, dict]:
    """An OAuth tool whose account is selected by the server URL."""
    tool = {
        "id": TOOL_ID,
        "name": "mcp_tool",
        "actions": [{"name": "create_issue", "require_approval": True}],
        "config": {"auth_type": "oauth", "server_url": "https://example.test/mcp"},
    }
    row = {"id": "account", "user_id": "alice", "status": "connected"}
    monkeypatch.setattr(chat_pause, "db_readonly", nullcontext)
    monkeypatch.setattr(service, "_mcp_row", Mock(return_value=row))
    return {"0": tool}, row


def test_implicit_mcp_requires_a_verified_account_at_both_checks(
    executor: ToolExecutor, implicit_mcp: tuple[dict, dict]
) -> None:
    """A pre-upgrade pause cannot identify the account, and a disconnected account loses approval."""
    tools, row = implicit_mcp
    call = _pending("mcp_tool")
    legacy = ChatResume({"agent_config": {}, "tools_dict": tools, "pending_tool_calls": [call]}, dict)
    assert legacy.refusal(executor, tools, call) == CHANGED

    _, resume = _pause(executor, tools, call)
    assert resume.refusal(executor, tools, call) is None
    assert resume.implicit_mcp == {TOOL_ID: "account"}
    row["status"] = "reconnect_needed"
    assert resume.refusal(executor, tools, call) == CHANGED


def test_approved_background_call_keeps_the_checked_mcp_account(
    executor: ToolExecutor, implicit_mcp: tuple[dict, dict], mock_tool_manager: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The background pool receives the approved MCP instance without a worker payload to resolve it again."""
    tools, row = implicit_mcp
    executor.background = BackgroundContext(user_id="alice", conversation_id="chat")
    executor.get_tools = Mock(return_value=tools)
    call = SimpleNamespace(id="c1", name="create_issue", arguments='{"background":true}')
    pending = executor.check_pause(tools, call, "OpenAILLM")
    assert pending and pending["pause_type"] == "awaiting_approval"
    _, executor.chat_resume = _pause(executor, tools, pending)
    executor.approved_call_ids.add(call.id)
    monkeypatch.setattr("docsgpt.agents.tool_executor._record_proposed", Mock(return_value=True))
    run = Mock(return_value=handoff.Outcome(handed_off=True, payload={"job_id": "job"}))
    monkeypatch.setattr(handoff, "run_call", run)

    list(executor.execute(tools, call, "OpenAILLM"))

    assert mock_tool_manager.load_tool.call_args.kwargs["tool_config"]["connection_id"] == row["id"]
    _, spec, tool, _ = run.call_args.args
    assert run.call_args.kwargs["explicit"] is True
    assert spec.worker_payload is None
    assert tool is mock_tool_manager.load_tool.return_value


def test_account_switch_after_pending_fails_the_proposed_call(
    executor: ToolExecutor,
    implicit_mcp: tuple[dict, dict],
    mock_tool_manager: Mock,
    pg_conn: Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refusal at dispatch must close the journal entry without loading the tool."""
    tools, row = implicit_mcp
    executor.get_tools = Mock(return_value=tools)
    _, executor.chat_resume = _pause(executor, tools, _pending("mcp_tool"))
    executor.approved_call_ids.add("c1")
    monkeypatch.setattr("docsgpt.agents.tool_executor.db_session", lambda: nullcontext(pg_conn))
    call = SimpleNamespace(id="c1", name="create_issue", arguments="{}")
    events = executor.execute(tools, call, "OpenAILLM")
    assert next(events)["data"]["status"] == "pending"
    attempt = text("SELECT status, error FROM tool_call_attempts WHERE call_id = 'c1'")
    assert pg_conn.execute(attempt).one() == ("proposed", None)

    row["id"] = "other-account"
    error = list(events)[-1]["data"]
    assert error["status"] == "error"
    assert error["error"] == CHANGED
    assert pg_conn.execute(attempt).one() == ("failed", CHANGED)
    mock_tool_manager.load_tool.assert_not_called()


@pytest.fixture
def github(executor: ToolExecutor, lookup: Mock) -> dict:
    """Offer one write through the caller's own GitHub account."""
    action = {"name": "create_issue", "require_approval": True}
    tool = {"id": TOOL_ID, "name": "github", "credential_mode": "member", "actions": [action]}
    executor.get_tools = Mock(return_value={"1": tool})
    executor.approved_call_ids.add("c1")
    return {"0": tool}


@pytest.fixture
def lookup(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Let the live account change independently of the executor's cached connection."""
    row = {"id": "account", "user_id": "alice"}
    lookup = Mock(return_value=ResolvedConnection(row, True, "github", "GitHub", mode="member"))
    monkeypatch.setattr(resolve, "resolve_connection", lookup)
    return lookup


def _recheck(resume: ChatResume, executor: ToolExecutor, tools: dict) -> str | None:
    """Check the approved call immediately before execution."""
    call = SimpleNamespace(id="c1", name="create_issue", arguments="{}")
    return resume.recheck(executor, tools, call, "OpenAILLM", "0", "create_issue", {})


@pytest.mark.parametrize("problem", ["disconnected", "unreadable"])
def test_unverified_account_cannot_gain_approval_after_recovery(
    executor: ToolExecutor, github: dict, lookup: Mock, problem: str
) -> None:
    """A repaired connection still needs a fresh approval."""
    good = lookup.return_value
    broken = {**good.row, "encrypted_credentials": "invalid-envelope"}
    lookup.return_value = replace(good, available=False) if problem == "disconnected" else replace(good, row=broken)
    _, resume = _pause(executor, github, _pending())
    assert resume.approvals == {"c1": None}
    assert resume.refusal(executor, github, _pending()) == CHANGED
    lookup.return_value = good
    assert _recheck(resume, executor, github) == CHANGED


@pytest.mark.parametrize("change", [{"available": False}, {"writes_allowed": False}])
def test_recheck_reloads_account_and_write_permission(
    executor: ToolExecutor, github: dict, lookup: Mock, change: dict
) -> None:
    """A cached account cannot bypass a disconnect or an admin's read-only policy."""
    _, resume = _pause(executor, github, _pending())
    lookup.return_value = replace(lookup.return_value, **change)
    assert _recheck(resume, executor, github) == UNAVAILABLE


def test_approval_cannot_be_replayed_or_redirected(executor: ToolExecutor, github: dict) -> None:
    """Only the first execution under the original name mapping is authorized."""
    _, resume = _pause(executor, github, _pending())
    assert _recheck(resume, executor, github) is None
    assert _recheck(resume, executor, github) == CHANGED

    _, resume = _pause(executor, github, _pending())
    executor._name_to_tool["create_issue"] = ("1", "create_issue")
    assert _recheck(resume, executor, github) == UNAVAILABLE


def test_connect_card_does_not_approve_a_write(executor: ToolExecutor, github: dict) -> None:
    """Signing in satisfies the Connect card alone."""
    _, resume = _pause(executor, github, {**_pending(), "connection_required": {"connector_key": "github"}})
    assert _recheck(resume, executor, github) == CHANGED


def test_deadline_escapes_every_approval_check(executor: ToolExecutor, github: dict, lookup: Mock) -> None:
    """A run timeout must stop the run even when it occurs during account lookup."""
    call = _pending()
    _, resume = _pause(executor, github, call)
    executor._connections.clear()
    lookup.side_effect = RunDeadlineExceeded
    with pytest.raises(RunDeadlineExceeded):
        snapshot(executor, {"tools_dict": github, "pending_tool_calls": [call]})
    with pytest.raises(RunDeadlineExceeded):
        resume.refusal(executor, github, call)
    with pytest.raises(RunDeadlineExceeded):
        _recheck(resume, executor, github)

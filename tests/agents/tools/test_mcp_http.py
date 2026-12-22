"""Exercise the installed MCP SDK over mocked HTTP, counting requests at the server."""

from __future__ import annotations

import json
from collections.abc import Generator
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx2
import pytest
from mcp.types import HEADER_MISMATCH

import docsgpt.api.user  # noqa: F401 (import through the package to avoid a cycle)
from docsgpt.agents.chat_pause import CHANGED, ChatResume, snapshot
from docsgpt.agents.tool_executor import ToolExecutor
from docsgpt.agents.tools import mcp_tool
from docsgpt.agents.tools.mcp_tool import MCPTool

URL = "https://mcp.example.com/mcp"
ACTION = "create_issue"
SUCCESS = {"content": [{"type": "text", "text": "Created"}]}


def _reply(payload: dict, status: int = 200, **body: Any) -> httpx2.Response:
    """Correlate an HTTP reply with the incoming RPC."""
    return httpx2.Response(status, json={"jsonrpc": "2.0", "id": payload["id"], **body})


def _error(payload: dict, message: str, status: int = 200, code: int = -32000) -> httpx2.Response:
    """Return a JSON-RPC error at the specified HTTP status."""
    return _reply(payload, status, error={"code": code, "message": message})


class Server:
    """Answer the handshake and let tests control each subsequent RPC."""

    def __init__(self) -> None:
        self.requests: list[httpx2.Request] = []
        self.calls: list[dict] = []
        self.call = Mock(side_effect=lambda payload: _reply(payload, result=SUCCESS))
        self.list_tools = Mock(
            side_effect=lambda payload: _reply(
                payload,
                result={
                    "tools": [
                        {"name": ACTION, "inputSchema": {"type": "object"}},
                    ]
                },
            )
        )

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        """Record each actual request, including SDK-initiated schema checks."""
        self.requests.append(request)
        if request.method != "POST":
            return httpx2.Response(405)
        payload = json.loads(request.content)
        method = payload["method"]
        if method == "server/discover":
            return _error(payload, "Method not found", code=-32601)
        if method == "initialize":
            return _reply(
                payload,
                result={
                    "protocolVersion": payload["params"]["protocolVersion"],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "test-mcp", "version": "1.0"},
                },
            )
        if method.startswith("notifications/"):
            return httpx2.Response(202)
        if method == "tools/list":
            return self.list_tools(payload)
        assert method == "tools/call"
        self.calls.append(payload["params"])
        return self.call(payload)


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, public_dns: None) -> Server:
    """Replace only the network underneath the guarded MCP client."""
    server = Server()
    monkeypatch.setattr(mcp_tool, "_mcp_clients_cache", {})
    monkeypatch.setattr(httpx2, "AsyncHTTPTransport", lambda **kwargs: httpx2.MockTransport(server))
    return server


@pytest.mark.parametrize(
    "failure", ["Browser session expired", "HTTP 401 Unauthorized", "re-authorize", "unauthorized"]
)
def test_rpc_error_text_cannot_replay_a_write(server: Server, failure: str) -> None:
    """An application can report an auth-like error after completing a write."""
    server.call.side_effect = lambda payload: _error(payload, failure)
    tool = MCPTool({"server_url": URL, "auth_type": "bearer", "auth_credentials": {"bearer_token": "test"}})

    with pytest.raises(Exception, match=failure):
        tool.execute_action(ACTION, title="Bug")
    assert len(server.calls) == 1


@pytest.mark.parametrize("failure", ["rpc", "result", "disconnect", "validation-auth", "validation-headers"])
def test_approved_write_is_never_replayed(server: Server, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """Count the POSTs after an actual approval, including failures validating a successful result."""
    if failure == "rpc":
        server.call.side_effect = lambda payload: _error(payload, "Browser session expired")
    elif failure == "result":
        server.call.side_effect = lambda payload: _reply(
            payload,
            result={
                "isError": True,
                "content": [{"type": "text", "text": "HTTP 401 Unauthorized"}],
            },
        )
    elif failure == "disconnect":
        server.call.side_effect = httpx2.ReadError("Connection lost after write")
    elif failure == "validation-auth":
        server.list_tools.side_effect = lambda payload: _error(payload, "Credentials required", 401)
    else:
        server.list_tools.side_effect = lambda payload: _error(payload, "Missing header", 400, HEADER_MISMATCH)

    tools = {
        "0": {
            "id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            "name": "mcp_tool",
            "config": {"server_url": URL, "timeout": 2},
            "actions": [{"name": ACTION, "require_approval": True}],
        }
    }
    executor = ToolExecutor(user="alice")
    executor._exposed_secrets = {}
    executor._name_to_tool = {ACTION: ("0", ACTION)}
    executor.get_tools = Mock(return_value=tools)
    monkeypatch.setattr("docsgpt.agents.tool_executor._record_proposed", Mock(return_value=False))
    monkeypatch.setattr("docsgpt.agents.tool_executor.ToolManager.load_tools", lambda self: None)
    call = SimpleNamespace(id="c1", name=ACTION, arguments="{}")
    pending = executor.check_pause(tools, call, "OpenAILLM")
    assert pending and pending["pause_type"] == "awaiting_approval"
    state = {"tools_dict": tools, "pending_tool_calls": [pending]}
    saved, context = snapshot(executor, state)
    executor.chat_resume = ChatResume({**state, "tools_dict": saved, "agent_config": {"chat_pause": context}}, dict)
    executor.approved_call_ids.add(call.id)

    with pytest.raises(Exception, match=ACTION):
        list(executor.execute(tools, call, "OpenAILLM"))
    assert list(executor.execute(tools, call, "OpenAILLM"))[-1]["data"]["error"] == CHANGED
    assert [item["name"] for item in server.calls] == [ACTION]


@pytest.mark.parametrize("status", [401, 403, 429, 500])
def test_retry_only_an_actual_auth_refusal(server: Server, status: int) -> None:
    """Only a 401 on the call itself can trigger one credential retry."""
    server.call.side_effect = lambda payload: _error(payload, "Unauthorized", status)
    tool = MCPTool({"server_url": URL, "auth_type": "bearer", "auth_credentials": {"bearer_token": "test"}})
    with pytest.raises(Exception):
        tool.execute_action(ACTION)
    assert len(server.calls) == (2 if status == 401 else 1)


@pytest.mark.parametrize("app", [True, False])
def test_a_real_header_refusal_is_retried_only_once(server: Server, app: bool) -> None:
    """Both agent and app calls may refresh an outdated schema once after a refusal."""
    server.call.side_effect = lambda payload: _error(payload, "Rejected", 400, HEADER_MISMATCH)
    tool = MCPTool({"server_url": URL})
    with pytest.raises(Exception, match="Rejected"):
        (tool.call_app_tool if app else tool.execute_action)(ACTION)
    assert len(server.calls) == 2
    assert server.list_tools.call_count == 1


def test_do_not_reuse_challenge_status_after_a_disconnect(server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    """A second attempt abandoned after dispatch is ambiguous, even after a real challenge."""

    class Challenge(httpx2.Auth):
        def auth_flow(self, request: httpx2.Request) -> Generator[httpx2.Request, httpx2.Response, None]:
            """Simulate an SDK auth handler answering a challenge once."""
            response = yield request
            if response.status_code == 401:
                request.headers["Authorization"] = "Bearer renewed"
                yield request

    def respond(payload: dict) -> httpx2.Response:
        if len(server.calls) == 1:
            return _error(payload, "Challenge", 401)
        raise httpx2.ReadError("No reply")

    server.call.side_effect = respond
    monkeypatch.setattr(mcp_tool, "BearerAuth", lambda token: Challenge())
    tool = MCPTool({"server_url": URL, "auth_type": "bearer", "auth_credentials": {"bearer_token": "test"}})
    with pytest.raises(Exception, match=ACTION):
        tool.execute_action(ACTION)
    assert len(server.calls) == 2

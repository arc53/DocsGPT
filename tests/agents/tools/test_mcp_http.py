"""Exercise the installed MCP SDK over mocked HTTP, counting requests at the server."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Generator
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx2
import pytest
from mcp.shared.exceptions import MCPError
from mcp.types import HEADER_MISMATCH

import docsgpt.api.user  # noqa: F401 (import through the package to avoid a cycle)
from docsgpt.agents.chat_pause import CHANGED, ChatResume, snapshot
from docsgpt.agents.tool_executor import ToolExecutor
from docsgpt.agents.tools import mcp_tool
from docsgpt.agents.tools.mcp_tool import MCPTool

URL = "https://mcp.example.com/mcp"
EVENTS = "https://mcp.example.com/events"
ACTION = "create_issue"
SUCCESS = {"content": [{"type": "text", "text": "Created"}]}


def _reply(payload: dict, status: int = 200, **body: Any) -> httpx2.Response:
    """Correlate an HTTP reply with the incoming RPC."""
    return httpx2.Response(status, json={"jsonrpc": "2.0", "id": payload["id"], **body})


def _error(payload: dict, message: str, status: int = 200, code: int = -32000) -> httpx2.Response:
    """Return a JSON-RPC error at the specified HTTP status."""
    return _reply(payload, status, error={"code": code, "message": message})


def _initialize(payload: dict) -> httpx2.Response:
    """Accept the proposed protocol revision."""
    return _reply(
        payload,
        result={
            "protocolVersion": payload["params"]["protocolVersion"],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "test-mcp", "version": "1.0"},
        },
    )


class _Events(httpx2.AsyncByteStream):
    """Send an endpoint event and stream replies to the client's legacy POSTs."""

    def __init__(self, first: bytes) -> None:
        self.first = first
        self.messages: asyncio.Queue[bytes] = asyncio.Queue()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.first
        while True:
            yield await self.messages.get()


class Server:
    """Answer the handshake and let tests control each subsequent RPC."""

    def __init__(self) -> None:
        self.requests: list[httpx2.Request] = []
        self.calls: list[dict] = []
        self.discover = Mock(side_effect=lambda payload: _error(payload, "Method not found", code=-32601))
        self.initialize = Mock(side_effect=_initialize)
        self.sse_status = 200
        self.endpoint = b": comment\n\nevent: endpoint\ndata: /messages?sessionId=123\n\n"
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
        if request.method == "GET":
            self.events = _Events(self.endpoint)
            return httpx2.Response(self.sse_status, headers={"Content-Type": "text/event-stream"}, stream=self.events)
        if request.method != "POST":
            return httpx2.Response(405)
        payload = json.loads(request.content)
        legacy = request.url.path == "/messages"
        response = self.respond(payload, legacy)
        if legacy and "id" in payload:
            self.events.messages.put_nowait(b"event: message\ndata: " + response.content + b"\n\n")
            return httpx2.Response(202)
        return response

    def respond(self, payload: dict, legacy: bool) -> httpx2.Response:
        """Share a tool implementation across both transports."""
        method = payload["method"]
        if method == "server/discover":
            return self.discover(payload)
        if method == "initialize":
            return _initialize(payload) if legacy else self.initialize(payload)
        if method.startswith("notifications/"):
            return httpx2.Response(202)
        if method == "tools/list":
            return self.list_tools(payload)
        assert method == "tools/call"
        self.calls.append(payload["params"])
        return self.call(payload)

    def legacy_only(self, status: int = 405) -> None:
        """Reject all Streamable HTTP POSTs, as a GET-only SSE endpoint does."""
        self.discover.side_effect = self.initialize.side_effect = lambda payload: httpx2.Response(status)

    @property
    def methods(self) -> list[str]:
        """Include each actual HTTP request and distinguish the SDK's two handshakes."""
        return [
            f"{r.url.path} {json.loads(r.content)['method'] if r.method == 'POST' else r.method}"
            for r in self.requests
        ]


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


@pytest.mark.parametrize("status", [400, 200])
@pytest.mark.parametrize("app", [True, False])
def test_a_real_header_refusal_is_retried_only_once(server: Server, app: bool, status: int) -> None:
    """Both agent and app calls may refresh an outdated schema once after a refusal."""
    server.call.side_effect = lambda payload: _error(payload, "Rejected", status, HEADER_MISMATCH)
    tool = MCPTool({"server_url": URL})
    with pytest.raises(Exception, match="Rejected"):
        (tool.call_app_tool if app else tool.execute_action)(ACTION)
    assert len(server.calls) == 2
    assert server.list_tools.call_count == 1


def _open_get_stream(server: Server) -> None:
    """Give the session an id, without which the SDK opens no GET stream."""

    def initialize(payload: dict) -> httpx2.Response:
        response = _initialize(payload)
        response.headers["Mcp-Session-Id"] = "session-1"
        return response

    server.endpoint = b": comment\n\n"
    server.initialize.side_effect = initialize


def _request_during_the_call(
    server: Server,
    *,
    method: str = "ping",
    reply_status: int = 202,
    code: int = HEADER_MISMATCH,
    get_stream: bool = False,
    answered: bool = True,
) -> list[dict]:
    """Have the server ask DocsGPT something mid-call, then fail the call with ``code`` over HTTP 200.

    Args:
        server: The server to script.
        method: What it asks.
        reply_status: The HTTP status DocsGPT's reply is answered with.
        code: The JSON-RPC error the call ends with.
        get_stream: Ask over the session's GET stream, not in the call's own response.
        answered: Wait for the reply before failing the call; otherwise send both at once.

    Returns:
        DocsGPT's replies, filled in as they arrive.
    """
    replies: list[dict] = []
    question = json.dumps({"jsonrpc": "2.0", "id": "server-1", "method": method}).encode()
    question = b"event: message\ndata: " + question + b"\n\n"

    class Stream(httpx2.AsyncByteStream):
        def __init__(self, payload: dict) -> None:
            self.failure = b"event: message\ndata: " + _error(payload, "Failed", code=code).content + b"\n\n"

        async def __aiter__(self) -> AsyncIterator[bytes]:
            before = len(replies)
            if not answered:
                yield question + self.failure
                return
            if get_stream:
                while not hasattr(server, "events"):
                    await asyncio.sleep(0)
                server.events.messages.put_nowait(question)
            else:
                yield question
            while len(replies) == before:
                await asyncio.sleep(0)
            await asyncio.sleep(0.02)  # Let the client finish handling the reply's response.
            yield self.failure

    respond = server.respond

    def handle(payload: dict, legacy: bool) -> httpx2.Response:
        if "method" in payload:
            return respond(payload, legacy)
        replies.append(payload)
        return httpx2.Response(reply_status)

    if get_stream:
        _open_get_stream(server)
    server.respond = handle
    server.call.side_effect = lambda payload: httpx2.Response(
        200, headers={"Content-Type": "text/event-stream"}, stream=Stream(payload)
    )
    return replies


def test_a_refused_reply_to_a_mid_call_ping_never_replays_the_call(server: Server) -> None:
    """The 401 answers DocsGPT's own reply. The server accepted the call and may have run it."""
    replies = _request_during_the_call(server, reply_status=401, code=-32000)
    tool = MCPTool({"server_url": URL, "auth_type": "bearer", "auth_credentials": {"bearer_token": "test"}})
    with pytest.raises(Exception, match="Failed"):
        tool.execute_action(ACTION)
    assert len(server.calls) == 1
    assert [reply["id"] for reply in replies] == ["server-1"]


@pytest.mark.parametrize("method", ["ping", "sampling/createMessage", "elicitation/create", "roots/list"])
@pytest.mark.parametrize("app", [True, False])
def test_a_header_refusal_after_a_mid_call_request_never_replays_the_call(
    server: Server, app: bool, method: str
) -> None:
    """A server that asked for something mid-call may have run the tool, whatever error follows."""
    replies = _request_during_the_call(server, method=method)
    tool = MCPTool({"server_url": URL})
    with pytest.raises(Exception, match="Failed"):
        (tool.call_app_tool if app else tool.execute_action)(ACTION)
    assert len(server.calls) == 1
    assert len(replies) == 1


def test_a_mid_call_request_counts_before_it_is_answered(server: Server) -> None:
    """The failure can follow the request at once, before DocsGPT has sent its reply."""
    _request_during_the_call(server, answered=False)
    with pytest.raises(Exception, match="Failed"):
        MCPTool({"server_url": URL}).execute_action(ACTION)
    assert len(server.calls) == 1


@pytest.mark.parametrize("status", [401, 400])
def test_a_request_on_the_get_stream_never_replays_the_call(server: Server, status: int) -> None:
    """Nothing says which call it belongs to, so even a refusal of the call itself is not retried."""
    replies = _request_during_the_call(server, get_stream=True)
    ask = server.call.side_effect

    async def refuse(payload: dict) -> httpx2.Response:
        await ask(payload).aread()
        return _error(payload, "Rejected", status, HEADER_MISMATCH)

    server.call.side_effect = refuse
    tool = MCPTool({"server_url": URL, "auth_type": "bearer", "auth_credentials": {"bearer_token": "test"}})
    with pytest.raises(Exception, match="401 Unauthorized" if status == 401 else "Rejected"):
        tool.execute_action(ACTION)
    assert len(server.calls) == 1
    assert len(replies) == 1


def test_a_mid_call_request_does_not_affect_the_tools_next_call(server: Server) -> None:
    """The next call is refused outright, so it is retried once."""
    tool = MCPTool({"server_url": URL})
    _request_during_the_call(server)
    with pytest.raises(Exception, match="Failed"):
        tool.execute_action(ACTION)
    assert len(server.calls) == 1
    server.call.side_effect = lambda payload: _error(payload, "Rejected", 400, HEADER_MISMATCH)
    with pytest.raises(Exception, match="Rejected"):
        tool.execute_action(ACTION)
    assert len(server.calls) == 3


@pytest.mark.parametrize("get_stream", [True, False])
def test_a_mid_call_request_does_not_affect_the_next_call_in_its_session(server: Server, get_stream: bool) -> None:
    """A mark outlives neither its call nor, on the GET stream, the calls it could belong to."""
    replies = _request_during_the_call(server, get_stream=get_stream)

    async def two_calls() -> None:
        async with MCPTool({"server_url": URL})._build_client() as client:
            with pytest.raises(MCPError, match="Failed"):
                await client.call_tool(ACTION)
            server.call.side_effect = lambda payload: _error(payload, "Rejected", 400, HEADER_MISMATCH)
            with pytest.raises(mcp_tool._ToolHeaderMismatch, match="Rejected"):
                await client.call_tool(ACTION)

    asyncio.run(two_calls())
    assert len(replies) == 1


def test_a_mid_call_request_marks_only_the_call_it_arrived_on(server: Server) -> None:
    """Two calls share a session. One's ping must not hide that the other was refused outright."""
    replies = _request_during_the_call(server)
    ask = server.call.side_effect

    async def refuse(payload: dict) -> httpx2.Response:
        while not replies:
            await asyncio.sleep(0)
        return _error(payload, "Rejected", 400, HEADER_MISMATCH)

    server.call.side_effect = lambda payload: (ask if payload["params"]["name"] == ACTION else refuse)(payload)

    async def both() -> list[Any]:
        async with MCPTool({"server_url": URL})._build_client() as client:
            return await asyncio.gather(client.call_tool(ACTION), client.call_tool("other"), return_exceptions=True)

    asked, refused = asyncio.run(both())
    assert isinstance(asked, MCPError)
    assert isinstance(refused, mcp_tool._ToolHeaderMismatch)


@pytest.mark.parametrize("status, code", [(401, -32000), (400, HEADER_MISMATCH)])
def test_an_unfinished_call_is_continued_but_never_restarted(server: Server, status: int, code: int) -> None:
    """A 2026 server took the call and asked for a second round. Refusing that round doesn't refuse the call."""
    from mcp_types.version import LATEST_MODERN_VERSION

    fields = {"resultType": "complete", "cacheScope": "private", "ttlMs": 0}
    server.discover.side_effect = lambda payload: _reply(
        payload, result={"supportedVersions": [LATEST_MODERN_VERSION], "capabilities": {"tools": {}}, **fields}
    )
    server.list_tools.side_effect = lambda payload: _reply(
        payload, result={"tools": [{"name": ACTION, "inputSchema": {"type": "object"}}], **fields}
    )
    server.call.side_effect = lambda payload: (
        _error(payload, "Rejected", status, code)
        if "requestState" in payload["params"]
        else _reply(payload, result={"resultType": "input_required", "requestState": "round-2"})
    )
    tool = MCPTool({"server_url": URL, "auth_type": "bearer", "auth_credentials": {"bearer_token": "test"}})
    with pytest.raises(Exception, match="401 Unauthorized" if status == 401 else "Rejected"):
        tool.execute_action(ACTION)
    assert [call.get("requestState") for call in server.calls] == [None, "round-2"]


def _notify_during_the_call(server: Server, method: str, get_stream: bool = False) -> None:
    """Have the server send one notification mid-call, then fail the call over its headers with HTTP 200."""

    class Stream(httpx2.AsyncByteStream):
        def __init__(self, payload: dict) -> None:
            params = {
                "notifications/progress": {"progressToken": payload["params"]["_meta"]["progressToken"], "progress": 1},
                "notifications/message": {"level": "info", "data": "Creating the issue"},
            }.get(method, {})
            note = json.dumps({"jsonrpc": "2.0", "method": method, "params": params}).encode()
            self.note = b"event: message\ndata: " + note + b"\n\n"
            self.failure = b"event: message\ndata: "
            self.failure += _error(payload, "Failed", code=HEADER_MISMATCH).content + b"\n\n"

        async def __aiter__(self) -> AsyncIterator[bytes]:
            if not get_stream:
                yield self.note + self.failure
                return
            while not hasattr(server, "events"):
                await asyncio.sleep(0)
            server.events.messages.put_nowait(self.note)
            await asyncio.sleep(0.02)  # Let the client read the other stream.
            yield self.failure

    if get_stream:
        _open_get_stream(server)
    server.call.side_effect = lambda payload: httpx2.Response(
        200, headers={"Content-Type": "text/event-stream"}, stream=Stream(payload)
    )


@pytest.mark.parametrize("app", [True, False])
@pytest.mark.parametrize("method, get_stream, calls", [
    ("notifications/progress", False, 1),
    ("notifications/progress", True, 1),
    ("notifications/message", False, 1),
    # A log outside the call's response may be about anything, and a changed tool list explains the refusal.
    ("notifications/message", True, 2),
    ("notifications/tools/list_changed", False, 2),
])
def test_a_sign_that_the_tool_is_running_never_replays_the_call(
    server: Server, app: bool, method: str, get_stream: bool, calls: int
) -> None:
    """Progress, or a log in the call's own response, means the server took the call."""
    _notify_during_the_call(server, method, get_stream)
    tool = MCPTool({"server_url": URL})
    with pytest.raises(Exception, match="Failed"):
        (tool.call_app_tool if app else tool.execute_action)(ACTION)
    assert len(server.calls) == calls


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


@pytest.mark.parametrize("path", ["/mcp", "/sse"])
def test_auto_always_attempts_http_first(server: Server, path: str) -> None:
    """Both protocols work here. Neither the host nor the path selects SSE."""
    tool = MCPTool({"server_url": "https://assets.example.com" + path, "timeout": 1})
    assert tool.discover_tools()[0]["name"] == ACTION
    assert server.methods == [
        f"{path} server/discover",
        f"{path} initialize",
        f"{path} notifications/initialized",
        f"{path} tools/list",
    ]


def test_saved_numeric_string_timeout_applies_to_negotiation(server: Server) -> None:
    """Existing server forms accepted numeric strings as timeout values."""
    server.legacy_only()
    tool = MCPTool({"server_url": EVENTS, "timeout": "30"})
    assert tool.discover_tools()[0]["name"] == ACTION
    assert tool.timeout == 30


@pytest.mark.parametrize("value", ["NaN", "inf", "-1", 0])
def test_invalid_timeout_cannot_disable_the_session_deadline(server: Server, value: str | int) -> None:
    with pytest.raises(ValueError, match="timeout"):
        MCPTool({"server_url": EVENTS, "timeout": value})
    assert not server.requests


@pytest.mark.parametrize("status", [201, 206])
def test_other_success_statuses_cannot_skip_the_first_endpoint_event(server: Server, status: int) -> None:
    """A later endpoint after an unrelated event does not establish the legacy session."""
    server.legacy_only()
    server.sse_status = status
    server.endpoint = b"event: other\ndata: /messages\n\n" + server.endpoint
    tool = MCPTool({"server_url": EVENTS, "timeout": 1})
    with pytest.raises(Exception):
        tool.discover_tools()
    assert server.methods == ["/events server/discover", "/events initialize", "/events GET"]
    server.initialize.side_effect = _initialize
    assert MCPTool(tool.config).discover_tools()[0]["name"] == ACTION
    assert server.methods[-1] == "/events tools/list"


@pytest.mark.parametrize("status", [400, 404, 405])
def test_auto_attempts_legacy_only_after_http_initialize(server: Server, status: int) -> None:
    """The same guarded endpoint, credentials and custom headers apply to both attempts."""
    server.legacy_only(status)
    config = {
        "server_url": f"{EVENTS}?workspace=alpha",
        "auth_type": "bearer",
        "auth_credentials": {"bearer_token": "access"},
        "headers": {"X-Workspace": "alpha"},
        "timeout": 1,
    }
    assert MCPTool(config).discover_tools()[0]["name"] == ACTION
    assert server.methods == [
        "/events server/discover",
        "/events initialize",
        "/events GET",
        "/messages initialize",
        "/messages notifications/initialized",
        "/messages tools/list",
    ]
    for request in server.requests:
        assert request.headers["host"] == "mcp.example.com"
        assert request.url.host != "mcp.example.com"  # The guard dialled the pinned IP.
        assert request.headers["authorization"] == "Bearer access"
        assert request.headers["x-workspace"] == "alpha"
    assert {request.url.query for request in server.requests[:3]} == {b"workspace=alpha"}
    assert {request.url.query for request in server.requests[3:]} == {b"sessionId=123"}
    assert "text/event-stream" in server.requests[0].headers["accept"]
    assert "application/json" in server.requests[0].headers["accept"]
    assert "transport_type" not in config


def test_discovery_failure_alone_is_not_a_reason_to_switch(server: Server) -> None:
    server.discover.side_effect = lambda payload: httpx2.Response(405)
    assert MCPTool({"server_url": URL}).discover_tools()[0]["name"] == ACTION
    assert server.methods[-1] == "/mcp tools/list"
    assert "/mcp GET" not in server.methods


@pytest.mark.parametrize("status", [401, 403, 408, 429, 500, 502, 503])
@pytest.mark.parametrize("stage", ["discover", "initialize"])
def test_failure_status_never_switches_transport(server: Server, status: int, stage: str) -> None:
    """The SDK normalizes several of these into the same -32603 error as 405."""
    server.legacy_only()
    getattr(server, stage).side_effect = lambda payload: httpx2.Response(status)
    with pytest.raises(Exception):
        MCPTool({"server_url": EVENTS, "timeout": 1}).discover_tools()
    assert "/events GET" not in server.methods


@pytest.mark.parametrize("stage", ["discover", "initialize"])
@pytest.mark.parametrize("error", ["json", "text", "no-id", "challenge", "retry", "timeout", "disconnect"])
def test_http_rejection_requires_unambiguous_evidence(server: Server, stage: str, error: str) -> None:
    """A protocol error or a transient/auth failure must not cause a downgrade."""
    server.legacy_only()

    def refuse(payload: dict) -> httpx2.Response:
        if error == "json":
            return _error(payload, "Header mismatch", 400, HEADER_MISMATCH)
        if error == "text":
            return httpx2.Response(
                404,
                text=json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32601, "message": "Unknown"}}),
            )
        if error == "no-id":
            return httpx2.Response(
                400, json={"jsonrpc": "2.0", "error": {"code": HEADER_MISMATCH, "message": "Missing header"}}
            )
        if error == "challenge":
            return httpx2.Response(400, headers={"WWW-Authenticate": "Bearer"})
        if error == "retry":
            return httpx2.Response(405, headers={"Retry-After": "2"})
        if error == "timeout":
            raise httpx2.ReadTimeout("Timed out")
        raise httpx2.ReadError("Disconnected")

    getattr(server, stage).side_effect = refuse
    with pytest.raises(Exception):
        MCPTool({"server_url": EVENTS, "timeout": 1}).discover_tools()
    assert "/events GET" not in server.methods


@pytest.mark.parametrize("choice", ["http", "sse"])
def test_explicit_transport_never_probes_the_other_protocol(server: Server, choice: str) -> None:
    server.legacy_only()
    tool = MCPTool({"server_url": EVENTS, "transport_type": choice, "timeout": 1})
    if choice == "http":
        with pytest.raises(Exception):
            tool.discover_tools()
        assert server.methods == ["/events server/discover", "/events initialize"]
    else:
        assert tool.discover_tools()[0]["name"] == ACTION
        assert server.methods[0] == "/events GET"
        assert "/events server/discover" not in server.methods


@pytest.mark.parametrize(
    "endpoint",
    [
        b"event: other\ndata: /messages\n\nevent: endpoint\ndata: /messages\n\n",
        b"event: endpoint\ndata: https://other.example.com/messages\n\n",
        b"event: endpoint\ndata: \n\n",
        b"event: message\ndata: {}\n\n",
    ],
)
def test_legacy_requires_an_initial_same_origin_endpoint_event(server: Server, endpoint: bytes) -> None:
    server.legacy_only()
    server.endpoint = endpoint
    tool = MCPTool({"server_url": EVENTS, "timeout": 0.25})
    with pytest.raises(Exception):
        tool.discover_tools()
    assert server.methods == ["/events server/discover", "/events initialize", "/events GET"]
    server.initialize.side_effect = _initialize
    assert MCPTool(tool.config).discover_tools()[0]["name"] == ACTION
    assert server.methods[-1] == "/events tools/list"


def test_successful_legacy_hint_is_scoped_to_account_and_transport(server: Server) -> None:
    server.legacy_only()
    alice = {"server_url": EVENTS, "connection_id": "account-a", "transport_type": "auto", "timeout": 1}
    assert MCPTool(alice).discover_tools()[0]["name"] == ACTION
    assert alice["transport_type"] == "auto"
    server.initialize.side_effect = _initialize
    server.requests.clear()
    assert MCPTool({**alice, "connection_id": "account-b"}).discover_tools()[0]["name"] == ACTION
    assert server.methods[-1] == "/events tools/list"
    assert MCPTool({**alice, "transport_type": "http"}).discover_tools()[0]["name"] == ACTION
    assert server.methods[-1] == "/events tools/list"
    server.requests.clear()
    assert MCPTool(alice).discover_tools()[0]["name"] == ACTION
    assert server.methods[0] == "/events GET"
    assert server.methods[-1] == "/messages tools/list"


def test_test_connection_negotiates_once(server: Server) -> None:
    """Ping and discovery must not start two separate negotiations."""
    server.legacy_only()
    result = MCPTool({"server_url": EVENTS, "timeout": 1}).test_connection()
    assert result["success"], result
    assert result["tools_count"] == 1
    assert server.methods.count("/events GET") == 1
    assert server.methods.count("/events initialize") == 1


def test_a_tool_failure_does_not_switch_transport(server: Server) -> None:
    server.call.side_effect = lambda payload: httpx2.Response(405)
    with pytest.raises(Exception):
        MCPTool({"server_url": EVENTS, "timeout": 1}).execute_action(ACTION)
    assert "/events GET" not in server.methods
    assert len(server.calls) == 1


def test_successful_modern_probe_needs_no_older_handshake(server: Server) -> None:
    """The SDK can complete discovery directly on modern servers."""
    from mcp_types.version import LATEST_MODERN_VERSION

    fields = {"resultType": "complete", "cacheScope": "private", "ttlMs": 0}
    server.discover.side_effect = lambda payload: _reply(
        payload, result={"supportedVersions": [LATEST_MODERN_VERSION], "capabilities": {"tools": {}}, **fields}
    )
    server.list_tools.side_effect = lambda payload: _reply(
        payload, result={"tools": [{"name": ACTION, "inputSchema": {"type": "object"}}], **fields}
    )
    assert MCPTool({"server_url": EVENTS, "timeout": 1}).discover_tools()[0]["name"] == ACTION
    assert server.methods == ["/events server/discover", "/events tools/list"]


def test_server_answering_discovery_is_not_legacy_sse(server: Server) -> None:
    """A successful HTTP discovery is protocol evidence even if the later handshake fails."""
    server.legacy_only()
    server.discover.side_effect = lambda payload: _reply(
        payload, result={"supportedVersions": ["2025-11-25"], "capabilities": {"tools": {}}}
    )
    with pytest.raises(Exception):
        MCPTool({"server_url": EVENTS, "timeout": 1}).discover_tools()
    assert server.methods == ["/events server/discover", "/events initialize"]


def test_failed_legacy_handshake_has_no_hint_and_no_second_get(server: Server) -> None:
    """An endpoint alone does not prove the server completed initialization."""
    server.legacy_only()
    respond = server.respond

    def broken(payload: dict, legacy: bool) -> httpx2.Response:
        if legacy and payload["method"] == "initialize":
            return _error(payload, "Sign-in denied")
        return respond(payload, legacy)

    server.respond = broken
    config = {"server_url": EVENTS, "timeout": 1}
    assert not MCPTool(config).test_connection()["success"]
    assert server.methods == ["/events server/discover", "/events initialize", "/events GET", "/messages initialize"]
    server.initialize.side_effect = _initialize
    assert MCPTool(config).discover_tools()[0]["name"] == ACTION
    assert server.methods[-1] == "/events tools/list"


def test_both_protocols_spend_one_opening_budget(server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    """Advance the loop clock by less than the budget on each attempt, but more in total."""
    server.legacy_only()
    offset = 0.0

    def handle(request: httpx2.Request) -> httpx2.Response:
        nonlocal offset
        response = server(request)
        if len(server.requests) == 1:
            loop = asyncio.get_running_loop()
            clock = loop.time
            monkeypatch.setattr(loop, "time", lambda: clock() + offset)
        if server.methods[-1] in ("/events initialize", "/events GET"):
            offset += 0.6
        return response

    monkeypatch.setattr(httpx2, "AsyncHTTPTransport", lambda **kwargs: httpx2.MockTransport(handle))
    with pytest.raises(Exception, match="Timed out"):
        MCPTool({"server_url": EVENTS, "timeout": 1}).discover_tools()
    assert server.methods.count("/events GET") == 1
    assert "/messages tools/list" not in server.methods


@pytest.mark.parametrize("user_wait,request_time", [(0, 0.6), (5, 0.6), (5, 0.2)])
def test_only_time_waiting_for_sign_in_is_excluded_from_the_opening_budget(
    server: Server, monkeypatch: pytest.MonkeyPatch, user_wait: int, request_time: float
) -> None:
    """An interactive task cannot spend its five-minute callback allowance on a slow server."""
    server.legacy_only()
    offset = 0.0

    def read_code(key: str) -> bytes | None:
        nonlocal offset
        if key == "mcp_oauth:code:state":
            offset += user_wait
            return b"code"
        return None

    async def sign_in(provider: mcp_tool.DocsGPTOAuth, request: httpx2.Request) -> AsyncIterator[httpx2.Request]:
        if not server.requests:
            loop = asyncio.get_running_loop()
            clock = loop.time
            monkeypatch.setattr(loop, "time", lambda: clock() + offset)
            if user_wait:
                provider.extracted_state = "state"
                await provider.callback_handler()
        yield request

    def handle(request: httpx2.Request) -> httpx2.Response:
        nonlocal offset
        response = server(request)
        if server.methods[-1] in ("/events initialize", "/events GET"):
            offset += request_time
        return response

    redis = Mock()
    redis.get.side_effect = read_code
    monkeypatch.setattr(mcp_tool, "get_redis_instance", lambda: redis)
    monkeypatch.setattr(mcp_tool.DocsGPTOAuth, "async_auth_flow", sign_in)
    monkeypatch.setattr(httpx2, "AsyncHTTPTransport", lambda **kwargs: httpx2.MockTransport(handle))
    tool = MCPTool({"server_url": EVENTS, "auth_type": "oauth", "oauth_task_id": "task", "timeout": 1})
    if request_time * 2 > tool.timeout:
        with pytest.raises(Exception, match="Timed out"):
            tool.discover_tools()
        assert "/messages tools/list" not in server.methods
    else:
        assert tool.discover_tools()[0]["name"] == ACTION
    assert server.methods.count("/events GET") == 1


def test_teardown_error_cannot_reopen_a_completed_operation(server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    """Even an error shaped like a handshake rejection belongs only to its original stage."""
    original = mcp_tool.Client.__aexit__

    async def fail_close(self: Any, *args: Any) -> None:
        await original(self, *args)
        raise mcp_tool._LegacyEndpointCandidate(-32603, "Teardown failed")

    monkeypatch.setattr(mcp_tool.Client, "__aexit__", fail_close)
    with pytest.raises(Exception, match="Teardown failed"):
        MCPTool({"server_url": EVENTS, "timeout": 1}).execute_action(ACTION)
    assert "/events GET" not in server.methods
    assert len(server.calls) == 1


def test_refresh_can_negotiate_sse_without_changing_a_pending_approval(
    server: Server, pg_conn: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refresh a real saved tool across a protocol change, then check the outstanding approval."""
    from contextlib import nullcontext
    from copy import deepcopy

    from docsgpt.agents.chat_pause import restore_tools
    from docsgpt.connectors import mcp, resolve
    from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository
    from docsgpt.storage.db.repositories.user_tools import UserToolsRepository

    monkeypatch.setattr(mcp, "db_session", lambda: nullcontext(pg_conn))
    monkeypatch.setattr(mcp, "db_readonly", lambda: nullcontext(pg_conn))
    monkeypatch.setattr(mcp.tool_descriptions, "score_actions", lambda actions: None)
    connection = ConnectorSessionsRepository(pg_conn).create(
        "alice", "custom_mcp", connector_key="custom_mcp", auth_kind="none", server_url="https://mcp.example.com"
    )
    account = str(connection["id"])
    repo = UserToolsRepository(pg_conn)
    config = {"server_url": EVENTS, "transport_type": "auto", "auth_type": "none", "timeout": 1}
    row = repo.create("alice", "mcp_tool", connection_id=account, config=config, display_name="Issues")
    tool_id = str(row["id"])
    mcp.refresh_mcp_tools("alice", connection)
    assert server.methods[-1] == "/events tools/list"
    executor = ToolExecutor(user="alice")
    executor._exposed_secrets = {}
    executor._name_to_tool = {ACTION: ("0", ACTION)}
    executor.get_tools = lambda: {"0": repo.get_any(tool_id, "alice")}
    resolved = Mock(return_value=resolve.ResolvedConnection(connection, True, "custom_mcp", "Issues"))
    monkeypatch.setattr(resolve, "resolve_connection", resolved)
    tools = executor.get_tools()
    call = SimpleNamespace(id="c1", name=ACTION, arguments="{}")
    pending = executor.check_pause(tools, call, "OpenAILLM")
    assert pending and pending["pause_type"] == "awaiting_approval"
    state = {"tools_dict": tools, "pending_tool_calls": [pending]}
    saved, context = snapshot(executor, state)

    server.legacy_only()
    mcp.refresh_mcp_tools("alice", connection)
    assert server.methods[-1] == "/messages tools/list"
    assert repo.get_any(tool_id, "alice")["config"] == config
    restored = restore_tools(executor, saved, {})
    resume = ChatResume({**state, "tools_dict": saved, "agent_config": {"chat_pause": context}}, dict)
    assert resume.refusal(executor, restored, pending) is None
    executor.chat_resume = resume
    executor.approved_call_ids.add(call.id)
    monkeypatch.setattr("docsgpt.agents.tool_executor._record_proposed", Mock(return_value=False))
    monkeypatch.setattr("docsgpt.agents.tool_executor._mark_executed", Mock())
    monkeypatch.setattr("docsgpt.agents.tool_executor.ToolManager.load_tools", lambda self: None)
    server.requests.clear()
    list(executor.execute(restored, call, "OpenAILLM"))
    assert server.methods[0] == "/events GET"
    assert [item["name"] for item in server.calls] == [ACTION]

    resume = ChatResume({**state, "tools_dict": saved, "agent_config": {"chat_pause": context}}, dict)
    for field, value in [("server_url", URL), ("transport_type", "http")]:
        changed = deepcopy(restored)
        changed["0"]["config"][field] = value
        assert resume.refusal(executor, changed, pending) == CHANGED
    changed = deepcopy(restored)
    changed["0"]["actions"][0]["parameters"] = {"type": "object", "required": ["title"]}
    assert resume.refusal(executor, changed, pending) == CHANGED
    executor._connections.clear()
    resolved.return_value = resolve.ResolvedConnection({**connection, "id": "other"}, True, "custom_mcp", "Issues")
    assert resume.refusal(executor, restored, pending) == CHANGED


def test_legacy_attempt_rechecks_dns_before_opening(server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    """A server that rebinds to loopback after initialize must never receive the legacy GET."""
    import socket

    server.legacy_only()

    def rebind(payload: dict) -> httpx2.Response:
        private = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 443))]
        monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: private)
        return httpx2.Response(405)

    server.initialize.side_effect = rebind
    with pytest.raises(Exception):
        MCPTool({"server_url": EVENTS, "timeout": 1}).discover_tools()
    assert server.methods == ["/events server/discover", "/events initialize"]


def test_auto_reuses_the_oauth_provider_for_only_its_own_account(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The account's auth object survives fallback. Signing out forgets its successful hint."""
    provider = Mock(side_effect=lambda **options: mcp_tool.BearerAuth(options["connection_id"]))
    monkeypatch.setattr(mcp_tool, "NonInteractiveOAuth", provider)
    monkeypatch.setattr(mcp_tool, "get_redis_instance", lambda: None)
    config = {"server_url": EVENTS, "auth_type": "oauth", "query_mode": True, "timeout": 1}
    server.legacy_only()
    assert MCPTool({**config, "connection_id": "alpha"}).discover_tools()[0]["name"] == ACTION
    assert provider.call_count == 1
    assert {r.headers.get("authorization") for r in server.requests} == {"Bearer alpha"}
    assert server.methods[-1] == "/messages tools/list"

    server.initialize.side_effect = _initialize
    server.requests.clear()
    assert MCPTool({**config, "connection_id": "beta"}).discover_tools()[0]["name"] == ACTION
    assert {r.headers.get("authorization") for r in server.requests} == {"Bearer beta"}
    assert server.methods[-1] == "/events tools/list"
    mcp_tool.forget_cached_clients("alpha")
    server.requests.clear()
    assert MCPTool({**config, "connection_id": "alpha"}).discover_tools()[0]["name"] == ACTION
    assert server.methods[0] == "/events server/discover"
    assert provider.call_count == 3


def test_an_inspected_chunked_error_reaches_the_sdk_intact(server: Server) -> None:
    """The SDK still receives the exact protocol error, including a split JSON token."""

    class ErrorStream(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'{"jsonrpc":"2.0","id":null,"err'
            yield b'or":{"code":-32602,"message":"Unsupported argument"}}'

    server.legacy_only()
    server.initialize.side_effect = lambda payload: httpx2.Response(
        400, stream=ErrorStream(), headers={"content-type": "application/json"}
    )
    with pytest.raises(Exception, match="Unsupported argument"):
        MCPTool({"server_url": EVENTS, "timeout": 2}).discover_tools()
    assert server.methods == ["/events server/discover", "/events initialize"]


@pytest.mark.parametrize("choice", ["auto", "http"])
def test_unbounded_handshake_error_is_not_downgrade_evidence(server: Server, choice: str) -> None:
    """A streaming rejection must not exhaust memory while checking for a protocol error."""
    reads = 0

    class LargeError(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            nonlocal reads
            for _ in range(64):
                reads += 1
                yield b" " * 65536

    server.legacy_only()
    server.initialize.side_effect = lambda payload: httpx2.Response(400, stream=LargeError())
    with pytest.raises(Exception):
        MCPTool({"server_url": EVENTS, "transport_type": choice, "timeout": 2}).discover_tools()
    if choice == "auto":
        assert 0 < reads < 64
    else:
        assert reads == 0
    assert "/events GET" not in server.methods


def _saved_server(pg_conn: Any, monkeypatch: pytest.MonkeyPatch, config: dict) -> tuple[dict, str]:
    """A saved server on a connection of its own, read and written through the test's transaction."""
    from contextlib import nullcontext

    from docsgpt.api.connector import connections
    from docsgpt.api.user.tools import mcp as mcp_routes
    from docsgpt.connectors import mcp
    from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository
    from docsgpt.storage.db.repositories.user_tools import UserToolsRepository

    for module in (connections, mcp_routes, mcp):
        monkeypatch.setattr(module, "db_session", lambda: nullcontext(pg_conn))
        monkeypatch.setattr(module, "db_readonly", lambda: nullcontext(pg_conn))
    monkeypatch.setattr(mcp_routes, "_mcp_policy_error", lambda config: None)
    monkeypatch.setattr(mcp_routes, "validate_url", lambda url: url)
    connection = ConnectorSessionsRepository(pg_conn).create(
        "alice", "custom_mcp", connector_key="custom_mcp", auth_kind="none", server_url="https://mcp.example.com"
    )
    row = UserToolsRepository(pg_conn).create(
        "alice", "mcp_tool", connection_id=str(connection["id"]), config=config, display_name="Issues"
    )
    return connection, str(row["id"])


@pytest.mark.parametrize("route", ["test", "save", "refresh"])
@pytest.mark.parametrize(
    "path,transport,works,hinted",
    [
        ("/sse", "auto", False, True),
        ("/v1/sse/?workspace=alpha", "auto", False, True),
        ("/sse", "sse", False, False),
        ("/sse", "http", False, False),
        ("/mcp", "auto", False, False),
        ("/assets?next=/sse", "auto", False, False),
        ("/sse", "auto", True, False),
    ],
)
def test_routes_suggest_sse_when_a_saved_auto_server_fails(
    server: Server, pg_conn: Any, monkeypatch: pytest.MonkeyPatch,
    route: str, path: str, transport: str, works: bool, hinted: bool,
) -> None:
    """The saved transport decides, even when the request omits it. The cause never reaches the response."""
    from flask import Flask, request

    from docsgpt.api.connector.connections import ConnectionRefreshTools
    from docsgpt.api.user.tools.mcp import MCPServerSave, TestMCPServerConfig

    config = {"server_url": "https://mcp.example.com" + path, "auth_type": "none", "timeout": 1}
    connection, tool_id = _saved_server(pg_conn, monkeypatch, {**config, "transport_type": transport})
    if not works:
        server.sse_status = 501
        server.discover.side_effect = server.initialize.side_effect = lambda payload: httpx2.Response(
            501, text="secret upstream detail"
        )
    app = Flask(__name__)
    body = {"id": tool_id, "displayName": "Issues", "config": config}
    with app.test_request_context("/", method="POST", json=body):
        request.decoded_token = {"sub": "alice"}
        if route == "refresh":
            response = ConnectionRefreshTools().post(str(connection["id"]))
        else:
            response = (TestMCPServerConfig if route == "test" else MCPServerSave)().post()

    assert response.json["success"] is works
    assert response.json.get("hint") == ("try_sse_transport" if hinted else None)
    if not works:
        generic = {
            "test": {"message": "Connection test failed", "tools_count": 0},
            "save": {"error": "Failed to save MCP server"},
            "refresh": {"error": "Failed to refresh tools"},
        }[route]
        assert {k: v for k, v in response.json.items() if k != "hint"} == {"success": False, **generic}
    # Advice only: Auto still never tries SSE after this failure.
    if transport == "auto":
        assert "GET" not in {r.method for r in server.requests}


def test_a_failure_after_connecting_does_not_blame_the_transport(server: Server) -> None:
    """The handshake succeeded over HTTP, so choosing SSE could not fix the listing."""
    server.list_tools.side_effect = lambda payload: _error(payload, "Listing broke")
    tool = MCPTool({"server_url": "https://mcp.example.com/sse", "timeout": 1})
    result = tool.test_connection()
    assert not result["success"]
    assert "hint" not in result
    with pytest.raises(mcp_tool.MCPDiscoveryError) as failed:
        tool.discover_tools()
    assert failed.value.hint is None


@pytest.mark.parametrize("signed_in", [True, False])
def test_oauth_hint_needs_a_connection_failure_not_an_unfinished_sign_in(
    server: Server, monkeypatch: pytest.MonkeyPatch, signed_in: bool
) -> None:
    """Cancelling a sign-in is no evidence about the transport. A refusal after signing in is."""
    server.legacy_only(501)
    redis = Mock()
    redis.get.side_effect = lambda key: {
        "mcp_oauth:code:state": b"code" if signed_in else None,
        "mcp_oauth:error:state": b"access_denied",
    }.get(key)

    async def sign_in(provider: mcp_tool.DocsGPTOAuth, request: httpx2.Request) -> AsyncIterator[httpx2.Request]:
        if provider.auth_url is None:
            await provider.redirect_handler("https://auth.example.com/authorize?state=state")
            await provider.callback_handler()
        yield request

    monkeypatch.setattr(mcp_tool, "get_redis_instance", lambda: redis)
    monkeypatch.setattr(mcp_tool.DocsGPTOAuth, "async_auth_flow", sign_in)
    config = {"server_url": "https://mcp.example.com/sse", "auth_type": "oauth", "oauth_task_id": "task", "timeout": 1}
    tool = MCPTool(config)
    with pytest.raises(mcp_tool.MCPDiscoveryError):
        tool.discover_tools()
    assert tool.connection_hint == ("try_sse_transport" if signed_in else None)

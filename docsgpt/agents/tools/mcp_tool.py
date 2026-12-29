import asyncio
import base64
import concurrent.futures
import hashlib
import json
import logging
import math
import re
import secrets
import threading
import time
import weakref
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import partial
from http import HTTPStatus
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import parse_qs, urljoin, urlparse

from fastmcp import Client
from fastmcp.client.auth import BearerAuth
from fastmcp.client.transports.base import TransportOptions
from fastmcp.client.transports import (
    SSETransport,
    StreamableHttpTransport,
)
from fastmcp.exceptions import ToolError
import httpx2
from mcp import ClientSession
from mcp.client import advertise
from mcp.client.auth import OAuthClientProvider, TokenStorage
from mcp.client.auth.utils import (
    build_oauth_authorization_server_metadata_discovery_urls,
    build_protected_resource_metadata_discovery_urls,
    create_oauth_metadata_request,
    handle_auth_metadata_response,
    handle_protected_resource_response,
    issuers_match,
    validate_metadata_issuer,
)
from mcp.shared.dispatcher import CallOptions, DispatchContext, OnNotify, OnRequest
from mcp.shared.jsonrpc_dispatcher import JSONRPCDispatcher
from mcp.shared._httpx_utils import MCP_DEFAULT_SSE_READ_TIMEOUT, MCP_DEFAULT_TIMEOUT
from mcp.shared.inbound import (
    MCP_PARAM_HEADER_PREFIX,
    decode_header_value,
    find_invalid_x_mcp_header,
    mcp_param_headers,
    x_mcp_header_map,
)
from mcp.shared.exceptions import MCPError
from mcp.types import HEADER_MISMATCH, METHOD_NOT_FOUND, JSONRPCError, RequestId
from mcp.shared.auth import (
    AuthorizationCodeResult,
    OAuthClientInformationFull,
    OAuthClientMetadata,
    OAuthToken,
)
from pydantic import AnyHttpUrl, ValidationError
from redis import Redis
from redis.client import Pipeline

from docsgpt.agents import mcp_apps
from docsgpt.agents.tools.action_contracts import RETURNS, mcp_returns, mcp_structured
from docsgpt.agents.tools.base import Tool
from docsgpt.llm.tool_images import image_ref
from docsgpt.api.user.tasks import mcp_oauth_task
from docsgpt.cache import get_redis_instance
from docsgpt.core.settings import settings
from docsgpt.events.keys import stream_key
from docsgpt.security.encryption import decrypt_tool_credentials, encrypt_tool_credentials
from docsgpt.security.safe_url import UnsafeUserUrlError, guarded_async_client, validate_user_base_url

logger = logging.getLogger(__name__)

_mcp_clients_cache = {}
# One lock per client: a cached client is shared by every tool on its server, and
# its session belongs to the event loop that opened it, so a second loop using it
# at the same time waits on that session for good. A call that finds a shared
# static-credential client busy runs on a client of its own instead
# (``MCPTool._run_in_new_loop``); an OAuth client is waited for.
_client_locks: "weakref.WeakKeyDictionary[Any, threading.RLock]" = weakref.WeakKeyDictionary()
_client_locks_guard = threading.Lock()

# MCP App views read from servers: (client cache key, ui:// URI) -> (read at, view).
_ui_resource_cache: Dict[tuple, tuple] = {}
_ui_resource_cache_guard = threading.Lock()
UI_RESOURCE_TTL = 600
UI_RESOURCE_CACHE_SIZE = 32


# The hint code for an Auto server that failed to connect at a legacy-looking address.
TRY_SSE_TRANSPORT = "try_sse_transport"


class MCPDiscoveryError(Exception):
    """A server's tools could not be read; ``hint`` is a code the client can word, if one applies."""

    def __init__(self, message: str, hint: Optional[str] = None) -> None:
        super().__init__(message)
        self.hint = hint


def hint_fields(exc: BaseException) -> Dict[str, str]:
    """The ``hint`` field an error response adds for a failed discovery.

    Args:
        exc: The error being answered.

    Returns:
        ``{"hint": code}``, or an empty dict when there is nothing to suggest.
    """
    hint = exc.hint if isinstance(exc, MCPDiscoveryError) else None
    return {"hint": hint} if hint else {}


def _is_http_401_error(error_msg: str) -> bool:
    """Return whether an error message explicitly reports HTTP 401."""
    return bool(
        re.search(
            r"\b(?:HTTP(?:/\d+(?:\.\d+)?)?\s+|status(?:\s+code)?\s*[:=]?\s*)401\b"
            r"|\b401\s+Unauthorized\b",
            error_msg,
            re.IGNORECASE,
        )
    )


class _ToolCallUnauthorized(Exception):
    """The tools/call POST itself was refused with HTTP 401."""


class _ToolHeaderMismatch(Exception):
    """The server rejected tools/call before dispatch over its MCP headers."""


class _LegacyEndpointCandidate(MCPError):
    """The HTTP initialize POST was refused by a possible legacy SSE endpoint."""


@dataclass
class _MCPRequestStatus:
    status_code: int | None = None
    legacy_candidate: bool = False
    challenged: bool = False
    server_active: bool = False


_mcp_request_status: ContextVar[_MCPRequestStatus | None] = ContextVar("_mcp_request_status", default=None)


async def _capture_mcp_http_status(response: httpx2.Response, *, detect_legacy: bool = False) -> None:
    """Record the HTTP status for the RPC that sent this POST."""
    status = _mcp_request_status.get()
    if status is None or response.request.method != "POST":
        return
    try:
        payload = json.loads(response.request.content)
    except (ValueError, httpx2.RequestNotRead):
        return
    if not isinstance(payload, dict):
        return
    # A reply to a server's mid-call request has an id but no method; its status is not the call's.
    if "method" not in payload or not isinstance(payload.get("id"), (str, int)):
        return

    # An auth retry can produce a later response for this same RPC.
    status.status_code = response.status_code
    if not detect_legacy or payload.get("method") not in ("server/discover", "initialize"):
        return
    if (
        response.status_code in (401, 403, 429)
        or "www-authenticate" in response.headers
        or "retry-after" in response.headers
    ):
        status.challenged = True
    if status.challenged or response.status_code not in (400, 404, 405):
        return

    # Inspect the actual response before the SDK synthesizes a JSON-RPC
    # error from the status. Some servers mislabel JSON as text/plain.
    body = bytearray()
    async with aclosing(_HandshakeStream.probe(response).aiter_bytes()) as chunks:
        async for chunk in chunks:
            if len(body) + len(chunk) > _HandshakeStream.MAX_BYTES:
                raise ValueError("MCP handshake error too large")
            body.extend(chunk)
    try:
        message = json.loads(body)
        if isinstance(message, dict):
            # Some servers reject the envelope before correlating an id.
            message.setdefault("id", None)
        JSONRPCError.model_validate(message)
    except ValueError:
        status.legacy_candidate = True


class _MCPHTTPDispatcher(JSONRPCDispatcher):
    """Associate transport evidence with the individual RPC that produced it."""

    _allow_legacy = True
    # Signs of a running call that came outside any RPC's own response, on the session's GET stream.
    _unplaced_activity = 0

    async def run(self, on_request: OnRequest, on_notify: OnNotify, *args: Any, **kwargs: Any) -> None:
        """Note each message that shows the server took a call: a request of its own, progress or a log.

        The SDK handles one in the context of the POST whose response carried
        it, so it sees that RPC's status. The GET stream has none, and a log
        there may be about anything. Other notifications say nothing of a call.
        """

        def note_activity() -> None:
            if (status := _mcp_request_status.get()) is not None:
                status.server_active = True
            else:
                self._unplaced_activity += 1

        async def note_request(dctx: DispatchContext, method: str, params: Mapping[str, Any] | None) -> dict[str, Any]:
            note_activity()
            return await on_request(dctx, method, params)

        async def note_notification(dctx: DispatchContext, method: str, params: Mapping[str, Any] | None) -> None:
            placed = _mcp_request_status.get() is not None
            if method == "notifications/progress" or (method == "notifications/message" and placed):
                note_activity()
            await on_notify(dctx, method, params)

        await super().run(note_request, note_notification, *args, **kwargs)

    async def send_raw_request(
        self,
        method: str,
        params: Mapping[str, Any] | None,
        opts: CallOptions | None = None,
        *,
        _related_request_id: RequestId | None = None,
    ) -> dict[str, Any]:
        """Identify refused HTTP handshakes and tool requests before SDK result validation."""
        status = _MCPRequestStatus()
        unplaced_activity = self._unplaced_activity
        token = _mcp_request_status.set(status)
        try:
            result = await super().send_raw_request(method, params, opts, _related_request_id=_related_request_id)
            if method == "server/discover":
                self._allow_legacy = False
            return result
        except MCPError as exc:
            # The SDK can recover from a failed discovery probe by sending
            # initialize over HTTP. A probe alone never justifies switching.
            if method == "server/discover":
                unknown_method = status.status_code == 200 and exc.code == METHOD_NOT_FOUND and not status.challenged
                if not status.legacy_candidate and not unknown_method:
                    self._allow_legacy = False
            if method == "initialize" and self._allow_legacy and status.legacy_candidate:
                raise _LegacyEndpointCandidate.from_error_data(exc.error) from exc
            # FastMCP may call tools/list to validate the result *after* a
            # successful write. Only a refusal of tools/call itself is safe
            # to retry. Neither exception text nor an earlier cause proves it.
            # A server that was active meanwhile may have run the tool. Activity
            # on the GET stream could belong to any call in flight.
            # A call with ``requestState`` is the SDK's next round of one the
            # server already took.
            server_active = status.server_active or self._unplaced_activity != unplaced_activity
            can_retry = method == "tools/call" and not server_active and "requestState" not in (params or {})
            if status.status_code == HTTPStatus.UNAUTHORIZED:
                if can_retry:
                    raise _ToolCallUnauthorized("HTTP 401 Unauthorized") from exc
                exc.docsgpt_http_status = status.status_code
            if (
                can_retry
                and exc.code == HEADER_MISMATCH
                and status.status_code in (HTTPStatus.BAD_REQUEST, HTTPStatus.OK)
            ):
                raise _ToolHeaderMismatch(exc.message) from exc
            raise
        finally:
            _mcp_request_status.reset(token)


class _MCPHTTPSession(ClientSession):
    def __init__(self, read_stream, write_stream, **session_kwargs):
        super().__init__(
            dispatcher=_MCPHTTPDispatcher(read_stream, write_stream),
            **session_kwargs,
        )


class _MCPStreamableHTTPTransport(StreamableHttpTransport):
    @asynccontextmanager
    async def connect_session(
        self,
        *,
        transport_options: TransportOptions | None = None,
        **session_kwargs,
    ):
        options = replace(
            transport_options or TransportOptions(),
            session_class=_MCPHTTPSession,
        )
        async with super().connect_session(transport_options=options, **session_kwargs) as session:
            yield session


class _HandshakeStream(httpx2.AsyncByteStream):
    """Replay the inspected handshake bytes for the SDK without another request."""

    # Match httpx2's default limit for one SSE event. Bound comments and
    # non-JSON HTTP error bodies too: an untrusted server can stream forever.
    MAX_BYTES = 1024 * 1024

    def __init__(self, stream: httpx2.AsyncByteStream) -> None:
        self.stream = stream
        self.chunks = aiter(stream)
        self.prefix: list[bytes] = []

    @classmethod
    def probe(cls, response: httpx2.Response) -> httpx2.Response:
        """Read an error or the first event, leaving the original stream intact."""
        if response.is_stream_consumed:
            return response
        stream = cls(response.stream)
        response.stream = stream
        return httpx2.Response(
            response.status_code, request=response.request, headers=response.headers, content=stream.peek()
        )

    async def peek(self) -> AsyncIterator[bytes]:
        """Buffer only the raw prefix consumed while checking the handshake."""
        size = 0
        async for chunk in self.chunks:
            size += len(chunk)
            if size > self.MAX_BYTES:
                raise ValueError("MCP handshake response too large")
            self.prefix.append(chunk)
            yield chunk

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.prefix:
            yield chunk
        self.prefix.clear()
        async for chunk in self.chunks:
            yield chunk

    async def aclose(self) -> None:
        await self.stream.aclose()


async def _check_sse_endpoint(response: httpx2.Response) -> None:
    """Require an endpoint as the first SSE event without making a second GET."""
    if response.request.method != "GET" or not response.is_success:
        return
    if "text/event-stream" not in response.request.headers.get("accept", ""):
        return  # OAuth metadata request
    probe = _HandshakeStream.probe(response)
    async with aclosing(aiter(httpx2.EventSource(probe))) as events:
        event = await anext(events, None)
    if event is None or event.event != "endpoint" or not event.data.strip():
        raise ValueError("Expected an MCP SSE endpoint event")
    base = urlparse(str(response.request.url))
    endpoint = urlparse(urljoin(base.geturl(), event.data))
    if (endpoint.scheme, endpoint.netloc) != (base.scheme, base.netloc):
        raise ValueError("MCP SSE endpoint origin must match the server")


def _mcp_http_client(
    headers: Optional[Dict[str, str]] = None,
    timeout: Optional[httpx2.Timeout] = None,
    auth: Optional[httpx2.Auth] = None,
) -> httpx2.AsyncClient:
    """The MCP SDK's HTTP client, with every host it is sent to SSRF-checked and pinned to the checked IP."""
    if timeout is None:
        timeout = httpx2.Timeout(MCP_DEFAULT_TIMEOUT, read=MCP_DEFAULT_SSE_READ_TIMEOUT)
    return guarded_async_client(headers=headers, timeout=timeout, auth=auth)


def _client_lock(client: Any) -> threading.RLock:
    """The lock a client's operations take, one at a time; a fresh one for no client.

    Args:
        client: The FastMCP client an operation runs on.

    Returns:
        That client's lock.
    """
    if client is None:
        return threading.RLock()
    with _client_locks_guard:
        lock = _client_locks.get(client)
        if lock is None:
            lock = _client_locks[client] = threading.RLock()
        return lock


def forget_cached_clients(*identities: str) -> None:
    """Drop cached OAuth clients signed in as any of ``identities``.

    OAuth cache keys name the connection or user whose tokens the client
    holds (see ``MCPTool._generate_cache_key``).

    Args:
        identities: Connection ids and user ids.
    """
    markers = tuple(f"#oauth:{identity}:" for identity in identities if identity)
    for key in [k for k in list(_mcp_clients_cache) if any(marker in k for marker in markers)]:
        _mcp_clients_cache.pop(key, None)

# A token expiry long past: a stored token of unknown age is renewed before use.
_EXPIRED = 1.0

_ANNOTATION_HINTS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")

# How long a sign-in's owner and cancel marks are kept: past the worker's
# 5-minute wait for the callback, plus time spent queued.
OAUTH_TASK_KEY_TTL = 900
_OAUTH_CALLBACK_TIMEOUT = 300
OAUTH_CANCELLED = "1"
_CLAIMED_ACCOUNT = "claimed"


# Salts the tokens that stand for secrets in cache keys; random per process, never stored.
_SECRET_TOKEN_SALT = secrets.token_bytes(32)
_SECRET_TOKEN_ROUNDS = 1_000


def _secret_token(secret: str) -> str:
    """An opaque token for a whole secret, for telling cached clients apart.

    A prefix of the secret itself is not enough: every fine-grained GitHub
    token starts with ``github_pat_``, so two users' tokens would share (and
    reuse) one cached client carrying the first user's token. The token is
    PBKDF2-HMAC-SHA256 under a salt that lives only in this process: the same
    secret always gets the same token, no table of raw secrets is kept, and
    the token is worthless outside the process. The salt, not the round
    count, is what protects it; the rounds are kept low because this runs
    every time a tool is built.
    """
    digest = hashlib.pbkdf2_hmac("sha256", secret.encode("utf-8"), _SECRET_TOKEN_SALT, _SECRET_TOKEN_ROUNDS)
    return digest.hex()[:32]


def param_header_maps(schemas: Dict[str, Any]) -> Dict[str, Dict[tuple, str]]:
    """Each MCP tool's ``x-mcp-header`` annotations, as tool name -> {property path: header token}.

    A schema whose annotations break the rules (SEP-2243) contributes none,
    so its calls go out without ``Mcp-Param-*`` headers rather than with
    wrong ones.

    Args:
        schemas: Tool name -> input schema, from ``tools/list`` or the
            actions stored on the tool row.
    """
    maps: Dict[str, Dict[tuple, str]] = {}
    for name, schema in (schemas or {}).items():
        if not isinstance(schema, dict):
            continue
        header_map = x_mcp_header_map(schema)
        if not header_map:
            continue
        reason = find_invalid_x_mcp_header(schema)
        if reason:
            logger.warning("MCP tool %s: ignoring its x-mcp-header annotations: %s", name, reason)
            continue
        maps[name] = header_map
    return maps


def _param_header_hook(header_maps: Dict[str, Dict[tuple, str]]) -> Callable:
    """An httpx request hook that mirrors a ``tools/call``'s annotated arguments into ``Mcp-Param-*`` headers.

    The values are read from the request body itself, so each header matches
    the argument it mirrors. They replace any static header of the same name;
    a call whose argument disagrees with one is refused before it is sent
    (see ``MCPTool._pinned_param_conflict``).
    """

    async def add_param_headers(request: Any) -> None:
        if request.method != "POST":
            return
        try:
            body = json.loads(request.content or b"null")
        except (ValueError, TypeError, RuntimeError):
            return
        if not isinstance(body, dict) or "method" not in body or not isinstance(body.get("id"), (str, int)):
            return
        # A challenge handler can send this request again. If it then
        # disconnects, the earlier 401 says nothing about the last attempt.
        if (status := _mcp_request_status.get()) is not None:
            status.status_code = None
            status.legacy_candidate = False
        if body.get("method") != "tools/call":
            return
        params = body.get("params") or {}
        header_map = header_maps.get(params.get("name"))
        if not header_map:
            return
        for token in header_map.values():
            request.headers.pop(f"{MCP_PARAM_HEADER_PREFIX}{token}", None)
        request.headers.update(mcp_param_headers(header_map, params.get("arguments") or {}))

    return add_param_headers


def _field(obj: Any, *names: str) -> Any:
    """The first of ``names`` set on an MCP SDK object, read without the SDK's deprecated camelCase aliases."""
    fields = getattr(type(obj), "model_fields", None)
    for name in names:
        if isinstance(fields, dict) and name not in fields:
            continue
        value = getattr(obj, name, None)
        if value is not None:
            return value
    return None


def _tool_field(tool: Any, *names: str) -> Optional[Dict[str, Any]]:
    """The first of ``names`` a listed MCP tool holds a schema in."""
    for name in names:
        value = _field(tool, name)
        if isinstance(value, dict):
            return value
    return None


def _annotation_hints(annotations: Any) -> Dict[str, bool]:
    """The boolean MCP tool annotation hints, from a model or a dict."""
    if annotations is None:
        return {}
    if hasattr(annotations, "model_dump"):
        # By alias: MCP SDK v2 names the fields ``read_only_hint``; the protocol (and stored actions) camelCase.
        annotations = annotations.model_dump(by_alias=True)
    if not isinstance(annotations, dict):
        return {}
    hints = {}
    for key in _ANNOTATION_HINTS:
        value = annotations.get(key, annotations.get(_snake(key)))
        if isinstance(value, bool):
            hints[key] = value
    return hints


def _snake(name: str) -> str:
    """``readOnlyHint`` as ``read_only_hint``."""
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


class MCPTool(Tool):
    """
    MCP Tool
    Connect to remote Model Context Protocol (MCP) servers to access dynamic tools and resources.
    """

    connection_id: Optional[str] = None
    oauth_connected_by: Optional[str] = None
    oauth_separate_account: bool = False
    _oauth_provider: Optional["DocsGPTOAuth"] = None
    # Whether the last session finished its handshake: a later failure is not the transport's.
    _session_opened: bool = False

    def __init__(self, config: Dict[str, Any], user_id: Optional[str] = None):
        """
        Initialize the MCP Tool with configuration.

        Args:
            config: Dictionary containing MCP server configuration:
                - server_url: URL of the remote MCP server
                - transport_type: Transport type (auto, sse, http, stdio)
                - auth_type: Type of authentication (bearer, oauth, api_key, basic, none)
                - encrypted_credentials: Encrypted credentials (if available)
                - timeout: Request timeout in seconds (default: 30)
                - headers: Custom headers for requests
                - command: Command for STDIO transport
                - args: Arguments for STDIO transport
                - oauth_scopes: OAuth scopes for oauth auth type
                - oauth_client_name: OAuth client name for oauth auth type
                - query_mode: If True, use non-interactive OAuth (fail-fast on 401)
            user_id: User ID for decrypting credentials (required if encrypted_credentials exist)
        """
        self.config = config
        self.user_id = user_id
        raw_url = config.get("server_url", "")
        self.server_url = self._validate_server_url(raw_url) if raw_url else ""
        self.transport_type = config.get("transport_type", "auto")
        self.auth_type = config.get("auth_type", "none")
        # Older server forms accepted and stored numeric strings.
        timeout = config.get("timeout")
        self.timeout = 30 if timeout in (None, "") else float(timeout)
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("MCP timeout must be a positive number of seconds")
        self.custom_headers = config.get("headers", {})

        self.auth_credentials = {}
        if config.get("encrypted_credentials") and user_id:
            self.auth_credentials = decrypt_tool_credentials(
                config["encrypted_credentials"], user_id
            )
        else:
            self.auth_credentials = config.get("auth_credentials", {})
        self.oauth_scopes = config.get("oauth_scopes", [])
        self.oauth_task_id = config.get("oauth_task_id", None)
        self.oauth_client_name = config.get("oauth_client_name", "DocsGPT-MCP")
        # The connection whose OAuth tokens this tool uses. Set by the tool
        # executor for connection-backed tools, so a shared tool in ``owner``
        # mode signs in with its owner's account rather than the invoker's.
        self.connection_id = config.get("connection_id")
        self.redirect_uri = self._resolve_redirect_uri(config.get("redirect_uri"))
        # Pulled out of ``config`` (rather than left in ``self.config``)
        # because it is a callable supplied by the OAuth worker — not
        # something the rest of the tool plumbing should marshal or
        # serialize. ``DocsGPTOAuth`` invokes it from ``redirect_handler``
        # so the SSE envelope can carry ``authorization_url``.
        self.oauth_redirect_publish = config.pop("oauth_redirect_publish", None)
        # Set only by the OAuth worker for a team's sign-in: the Admin signing
        # in, recorded as who connected the team's account. Popped so it
        # never lands in a stored config.
        self.oauth_connected_by = config.pop("oauth_connected_by", None)
        self.oauth_separate_account = config.pop("oauth_separate_account", False)

        self.available_tools = []
        # Tool name -> ``x-mcp-header`` map; seeded from the stored actions,
        # refreshed by ``tools/list``. Shared with the cached client's hook.
        self._param_headers = param_header_maps(config.get("action_schemas") or {})
        self._cache_key = self._generate_cache_key()
        self._client = None
        # Whether ``_client`` is the cached one other tools on the server share.
        self._shared_client = False
        self.query_mode = config.get("query_mode", False)
        # Images the last call returned, for the model to see (``drain_native_parts``).
        self._native_queue: List[Dict] = []
        # The last call's full result, for an MCP App view (``take_app_result``).
        self._app_result: Optional[Dict] = None
        # The last call's structured content, for code callers (``take_structured_result``).
        self._structured_result: Optional[Dict[str, Any]] = None

        if self.server_url and self.auth_type != "oauth":
            self._setup_client()

    @staticmethod
    def _validate_server_url(server_url: str) -> str:
        """Validate server_url to prevent SSRF to internal networks.

        Raises:
            ValueError: If the URL points to a private/internal address.
        """
        try:
            validate_user_base_url(server_url)
        except UnsafeUserUrlError as exc:
            raise ValueError(f"Invalid MCP server URL: {exc}") from exc
        return server_url

    def _resolve_redirect_uri(self, configured_redirect_uri: Optional[str]) -> str:
        # The operator's setting wins over the page's own origin: a page opened
        # on a plain-HTTP address would otherwise register a callback that
        # servers such as Linear refuse.
        explicit = settings.MCP_OAUTH_REDIRECT_URI
        if explicit:
            return explicit.rstrip("/")

        if configured_redirect_uri:
            return configured_redirect_uri.rstrip("/")

        connector_base = settings.CONNECTOR_REDIRECT_BASE_URI
        if connector_base:
            parsed = urlparse(connector_base)
            if parsed.scheme and parsed.netloc:
                return f"{parsed.scheme}://{parsed.netloc}/api/mcp_server/callback"

        return f"{settings.API_URL.rstrip('/')}/api/mcp_server/callback"

    def _generate_cache_key(self) -> str:
        """Identify the account and transport without putting header contents in the cache key."""
        auth_key = ""
        key_header = None
        if self.auth_type == "oauth":
            scopes_str = ",".join(self.oauth_scopes) if self.oauth_scopes else "none"
            # A connection-backed tool shares a client only with calls that
            # use the same connection's tokens.
            oauth_identity = self.connection_id or self.user_id or self.oauth_task_id or "anonymous"
            auth_key = (
                f"oauth:{oauth_identity}:{self.oauth_client_name}:{scopes_str}:{self.redirect_uri}"
            )
        elif self.auth_type in ["bearer"]:
            token = self.auth_credentials.get(
                "bearer_token", ""
            ) or self.auth_credentials.get("access_token", "")
            auth_key = f"bearer:{_secret_token(token)}" if token else "bearer:none"
        elif self.auth_type == "api_key":
            api_key = self.auth_credentials.get("api_key", "")
            key_header = self.auth_credentials.get("api_key_header", "X-API-Key")
            auth_key = f"apikey:{_secret_token(api_key)}" if api_key else "apikey:none"
        elif self.auth_type == "basic":
            username = self.auth_credentials.get("username", "")
            password = self.auth_credentials.get("password", "")
            # The password too: two rows with one username and different
            # passwords must not share a client or a cached view.
            auth_key = f"basic:{username}:{_secret_token(password)}" if password else f"basic:{username}"
        else:
            auth_key = "none"
        # A cached client keeps its transport's original headers. Two tools
        # can use the same key at one address but send it in different headers.
        account = (self.connection_id or self.user_id) if self.auth_type != "oauth" else None
        if account or key_header or self.custom_headers:
            scope = json.dumps((str(account or ""), key_header, self.custom_headers), sort_keys=True)
            auth_key += f":{_secret_token(scope)}"
        return f"{self.server_url}#{self.transport_type}#{auth_key}"

    def _setup_client(self):
        global _mcp_clients_cache
        if not hasattr(self, "_param_headers"):
            self._param_headers = {}
        # A sign-in's client belongs to its task: its OAuth handler carries the
        # task's id and event publisher. Shared, the next sign-in would run as
        # the previous one (publishing its redirect to the old task, or
        # stopping on that task's cancel), so it is never cached.
        shareable = not (self.auth_type == "oauth" and self.oauth_task_id and not self.query_mode)
        if shareable and self._cache_key in _mcp_clients_cache:
            cached_data = _mcp_clients_cache[self._cache_key]
            if time.time() - cached_data["created_at"] < 300:
                self._client = cached_data["client"]
                self._shared_client = True
                # One map per cached client: its hook reads the latest schemas.
                shared = cached_data.setdefault("param_headers", {})
                shared.update(self._param_headers)
                self._param_headers = shared
                return
            else:
                del _mcp_clients_cache[self._cache_key]
        self._client = self._build_client()
        self._shared_client = shareable
        if not shareable:
            return
        _mcp_clients_cache[self._cache_key] = {
            "client": self._client,
            "created_at": time.time(),
            "param_headers": self._param_headers,
        }

    def _build_client(self) -> Client:
        """A FastMCP client for this server, with its transport and auth."""
        transport = self._create_transport()
        auth = None

        if self.auth_type == "oauth":
            redis_client = get_redis_instance()
            if self.query_mode:
                auth = NonInteractiveOAuth(
                    mcp_url=self.server_url,
                    scopes=self.oauth_scopes,
                    redis_client=redis_client,
                    redirect_uri=self.redirect_uri,
                    user_id=self.user_id,
                    connection_id=self.connection_id,
                )
            else:
                auth = DocsGPTOAuth(
                    mcp_url=self.server_url,
                    scopes=self.oauth_scopes,
                    redis_client=redis_client,
                    redirect_uri=self.redirect_uri,
                    task_id=self.oauth_task_id,
                    user_id=self.user_id,
                    redirect_publish=self.oauth_redirect_publish,
                    connection_id=self.connection_id,
                    connected_by=self.oauth_connected_by,
                    separate_account=self.oauth_separate_account,
                )
            self._oauth_provider = auth
        elif self.auth_type == "bearer":
            token = self.auth_credentials.get(
                "bearer_token", ""
            ) or self.auth_credentials.get("access_token", "")
            if token:
                auth = BearerAuth(token)
        return self._new_client(transport, auth)

    @staticmethod
    def _new_client(transport: StreamableHttpTransport | SSETransport, auth: httpx2.Auth | None) -> Client:
        """Advertise the same capabilities and use the same account on both transports."""
        # Servers send their MCP App views only to a client that says it renders them.
        extensions = (
            {"extensions": [advertise(mcp_apps.EXTENSION_ID, {"mimeTypes": [mcp_apps.APP_MIME_TYPE]})]}
            if mcp_apps.enabled()
            else {}
        )
        return Client(transport, auth=auth, **extensions)

    @property
    def oauth_connection_id(self) -> Optional[str]:
        """The connection this tool's sign-in wrote its tokens to, once it did (a team's new one included)."""
        provider = self._oauth_provider
        return provider.token_storage.connection_id if provider is not None else self.connection_id

    @property
    def connection_hint(self) -> Optional[str]:
        """What to suggest after a failed connection. Advice only: it never changes the transport tried.

        Returns:
            ``TRY_SSE_TRANSPORT`` when Auto could not open a session at an address whose path ends in
            ``/sse``, else None. An unfinished sign-in says nothing about the transport.
        """
        if self._session_opened or self.transport_type != "auto":
            return None
        if self._oauth_provider is not None and getattr(self._oauth_provider, "awaiting_code", False):
            return None
        path = urlparse(self.server_url).path.rstrip("/").lower()
        return TRY_SSE_TRANSPORT if path.endswith("/sse") else None

    def _create_transport(self, transport_type: str | None = None) -> StreamableHttpTransport | SSETransport:
        """Start Auto with Streamable HTTP regardless of the server's URL."""
        headers = {"Content-Type": "application/json", "User-Agent": "DocsGPT-MCP/1.0"}
        headers.update(self.custom_headers)

        if self.auth_type == "api_key":
            api_key = self.auth_credentials.get("api_key", "")
            header_name = self.auth_credentials.get("api_key_header", "X-API-Key")
            if api_key:
                headers[header_name] = api_key
        elif self.auth_type == "basic":
            username = self.auth_credentials.get("username", "")
            password = self.auth_credentials.get("password", "")
            if username and password:
                credentials = base64.b64encode(
                    f"{username}:{password}".encode()
                ).decode()
                headers["Authorization"] = f"Basic {credentials}"
        transport_type = transport_type or self.transport_type
        if transport_type == "stdio":
            raise ValueError("STDIO transport is disabled")
        if transport_type == "sse":
            headers.update({"Accept": "text/event-stream", "Cache-Control": "no-cache"})
            return SSETransport(
                url=self.server_url,
                headers=headers,
                httpx_client_factory=self._http_client_factory(check_endpoint=self.transport_type == "auto"),
            )
        return _MCPStreamableHTTPTransport(
            url=self.server_url, headers=headers, httpx_client_factory=self._http_client_factory(),
        )

    def _http_client_factory(self, *, check_endpoint: bool = False) -> Callable:
        """The MCP SDK's HTTP client, plus the hook that sends each call's ``Mcp-Param-*`` headers."""
        header_maps = self._param_headers
        response_hook = (
            _check_sse_endpoint
            if check_endpoint
            else partial(_capture_mcp_http_status, detect_legacy=self.transport_type == "auto")
        )

        def factory(
            headers: Optional[Dict[str, str]] = None,
            timeout: Any = None,
            auth: Any = None,
            **_kwargs: Any,
        ):
            client = _mcp_http_client(headers=headers, timeout=timeout, auth=auth)
            client.event_hooks.setdefault("request", []).append(_param_header_hook(header_maps))
            client.event_hooks.setdefault("response", []).append(response_hook)
            return client

        return factory

    def _format_tools(self, tools_response) -> List[Dict]:
        """Format tools response to match expected format."""
        if hasattr(tools_response, "tools"):
            tools = tools_response.tools
        elif isinstance(tools_response, list):
            tools = tools_response
        else:
            tools = []
        tools_dict = []
        for tool in tools:
            if hasattr(tool, "name"):
                tool_dict = {
                    "name": tool.name,
                    "description": tool.description,
                }
                # MCP SDK v2 names them ``input_schema`` / ``output_schema``; earlier versions camelCase.
                input_schema = _tool_field(tool, "input_schema", "inputSchema")
                if input_schema is not None:
                    tool_dict["inputSchema"] = input_schema
                output_schema = _tool_field(tool, "output_schema", "outputSchema")
                if output_schema is not None:
                    tool_dict["outputSchema"] = output_schema
                annotations = _annotation_hints(getattr(tool, "annotations", None))
                if annotations:
                    tool_dict["annotations"] = annotations
                ui = mcp_apps.tool_ui_metadata(getattr(tool, "meta", None))
                if ui:
                    tool_dict["ui"] = ui
                tools_dict.append(tool_dict)
            elif isinstance(tool, dict):
                tools_dict.append(tool)
            else:
                if hasattr(tool, "model_dump"):
                    tools_dict.append(tool.model_dump())
                else:
                    tools_dict.append({"name": str(tool), "description": ""})
        return tools_dict

    def _refresh_param_headers(self, tools: List[Dict]) -> None:
        """Rebuild the ``Mcp-Param-*`` map from a complete tool listing, in the dict the client's hook reads."""
        header_maps = self.__dict__.setdefault("_param_headers", {})
        header_maps.clear()
        header_maps.update(param_header_maps({t.get("name"): t.get("inputSchema") for t in tools}))

    async def _execute_with_client(self, operation: str, *args, **kwargs):
        """Execute operation with FastMCP client."""
        if not self._client:
            raise Exception("FastMCP client not initialized")
        return await self._execute_on(self._client, operation, *args, **kwargs)

    @asynccontextmanager
    async def _open_session(self, client: Client) -> AsyncIterator[Client]:
        """Negotiate once, before yielding to any operation or its teardown."""
        self._session_opened = False
        cached = _mcp_clients_cache.get(self._cache_key)
        if not cached or cached["client"] is not client:
            cached = None
        selected = cached.get("legacy_client", client) if cached else client
        # Only an interactive task owns its provider. Its callback can pause
        # this deadline while the user signs in, never during network I/O.
        sign_in = self._oauth_provider if self.oauth_task_id and not self.query_mode else None
        async with AsyncExitStack() as stack:
            async with asyncio.timeout(self.timeout) as budget:
                if sign_in is not None:
                    sign_in.opening_timeout = budget
                try:
                    await stack.enter_async_context(selected)
                except _LegacyEndpointCandidate:
                    if self.transport_type != "auto" or selected is not client:
                        raise
                    selected = self._new_client(self._create_transport("sse"), client.transport.auth)
                    await stack.enter_async_context(selected)
                    # Only a complete SSE handshake earns a hint. It expires
                    # with the account's client and never changes saved config.
                    if cached is not None:
                        cached["legacy_client"] = selected
                finally:
                    if sign_in is not None:
                        sign_in.opening_timeout = None
            self._session_opened = True
            yield selected

    async def _execute_on(self, client: Client, operation: str, /, *args, **kwargs):
        """Run ``operation`` in a session of its own on ``client``."""
        try:
            async with self._open_session(client) as client:
                if operation == "ping":
                    return await client.ping()
                elif operation in ("list_tools", "test_connection"):
                    tools_response = await client.list_tools()
                    self.available_tools = self._format_tools(tools_response)
                    self._refresh_param_headers(self.available_tools)
                    if operation == "test_connection" and not self.available_tools:
                        await client.ping()
                    return self.available_tools
                elif operation == "call_tool":
                    tool_name = args[0]
                    tool_args = kwargs
                    return await client.call_tool(tool_name, tool_args)
                elif operation == "call_tool_raw":
                    # An MCP App's own call: a failed tool comes back as its result, not an exception.
                    return await client.call_tool(
                        args[0], args[1], raise_on_error=False
                    )
                elif operation == "read_resource":
                    return await client.read_resource(args[0])
                elif operation == "list_resources":
                    return await client.list_resources()
                elif operation == "list_prompts":
                    return await client.list_prompts()
                else:
                    raise Exception(f"Unknown operation: {operation}")
        except MCPError as exc:
            if getattr(exc, "docsgpt_http_status", None) == HTTPStatus.UNAUTHORIZED:
                raise Exception("HTTP 401 Unauthorized") from exc
            raise

    _ERROR_MAP = [
        (concurrent.futures.TimeoutError, lambda op, t, _: f"Timed out after {t}s"),
        (ConnectionRefusedError, lambda *_: "Connection refused"),
    ]

    _ERROR_PATTERNS = {
        ("403", "Forbidden"): "Access denied (403 Forbidden)",
        ("ECONNREFUSED",): "Connection refused",
        ("SSL", "certificate"): "SSL/TLS error",
    }

    def _run_async_operation(self, operation: str, *args, **kwargs):
        try:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return self._run_in_new_loop(operation, *args, **kwargs)
            executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            try:
                future = executor.submit(self._run_in_new_loop, operation, *args, **kwargs)
                return future.result(timeout=self.timeout)
            finally:
                # The caller waits no longer than the timeout; a late worker finishes on its own.
                executor.shutdown(wait=False)
        except (_ToolCallUnauthorized, _ToolHeaderMismatch):
            raise
        except Exception as e:
            raise self._map_error(operation, e) from e

    def _run_in_new_loop(self, operation, *args, **kwargs):
        lock = _client_lock(self._client)
        if not lock.acquire(blocking=False):
            if self._fresh_client_when_busy():
                # One slow call on a shared client must not hold up every other user's.
                return self._run_loop(self._execute_on(self._build_client(), operation, *args, **kwargs))
            # A wait for another call on the client counts against the timeout too.
            if not lock.acquire(timeout=self.timeout):
                raise concurrent.futures.TimeoutError()
        try:
            return self._run_loop(self._execute_with_client(operation, *args, **kwargs))
        finally:
            lock.release()

    def _fresh_client_when_busy(self) -> bool:
        """Whether a call that finds the client busy may run on a client of its own.

        Only a cached client shared on static credentials: an OAuth client's
        tokens are refreshed through it, and two clients refreshing one
        rotating token at once could sign the connection out.
        """
        return bool(getattr(self, "_shared_client", False)) and self.auth_type != "oauth"

    @staticmethod
    def _run_loop(coroutine: Any) -> Any:
        """Run the operation on its own loop and close any unfinished HTTP response streams."""
        return asyncio.run(coroutine)

    def _map_error(self, operation: str, exc: Exception) -> Exception:
        if isinstance(exc, (ToolError, MCPError)):
            logger.error("MCP %s failed: %s", operation, exc)
            return exc
        for exc_type, msg_fn in self._ERROR_MAP:
            if isinstance(exc, exc_type):
                return Exception(msg_fn(operation, self.timeout, exc))
        error_msg = str(exc)
        if _is_http_401_error(error_msg):
            return Exception("Authentication failed (401 Unauthorized)")
        for patterns, friendly in self._ERROR_PATTERNS.items():
            if any(p.lower() in error_msg.lower() for p in patterns):
                return Exception(friendly)
        logger.error("MCP %s failed: %s", operation, exc)
        return exc

    def discover_tools(self) -> List[Dict]:
        """
        Discover available tools from the MCP server using FastMCP.

        Returns:
            List of tool definitions from the server

        Raises:
            MCPDiscoveryError: The server could not be reached or listed.
        """
        if not self.server_url:
            return []
        if not self._client:
            self._setup_client()
        try:
            tools = self._run_async_operation("list_tools")
            self.available_tools = tools
            return self.available_tools
        except Exception as e:
            raise MCPDiscoveryError(f"Failed to discover tools from MCP server: {str(e)}", self.connection_hint)

    def execute_action(self, action_name: str, **kwargs: Any) -> Any:
        """Call an MCP tool, retrying once only on a proven pre-execution refusal.

        Args:
            action_name: Name of the server tool.
            **kwargs: Arguments for this call.

        Returns:
            The formatted result, or a local error for a pinned parameter conflict.
        """
        # Images a failed earlier call queued are not this call's.
        self._native_queue = []
        self._app_result = None
        self._structured_result = None
        if not self.server_url:
            raise Exception("No MCP server configured")
        if not self._client:
            self._setup_client()
        cleaned_kwargs = {}
        for key, value in kwargs.items():
            if value == "" or value is None:
                continue
            cleaned_kwargs[key] = value
        conflict = self._pinned_param_conflict(action_name, cleaned_kwargs)
        if conflict:
            return {"status": "error", "error": conflict}
        try:
            result = self._run_async_operation(
                "call_tool", action_name, **cleaned_kwargs
            )
        except _ToolHeaderMismatch as exc:
            return self._retry_with_listed_schemas(action_name, cleaned_kwargs, exc)
        except _ToolCallUnauthorized as exc:
            if self.auth_type == "oauth":
                # The OAuth handler already had its chance to refresh.
                raise Exception(
                    f"Action '{action_name}' failed: OAuth session expired. "
                    "Please re-authorize this MCP server in tool settings."
                ) from exc
            _mcp_clients_cache.pop(self._cache_key, None)
            self._client = None
            self._setup_client()
            try:
                result = self._run_async_operation("call_tool", action_name, **cleaned_kwargs)
            except Exception as retry_error:
                raise Exception(f"Action '{action_name}' failed after re-auth attempt: {retry_error}") from retry_error
        except Exception as exc:
            raise Exception(f"Failed to execute action '{action_name}': {exc}") from exc
        return self._format_result(result, action_name)

    def _retry_with_listed_schemas(self, action_name: str, arguments: Dict, error: Exception) -> Any:
        """Retry a call the server refused over its ``Mcp-Param-*`` headers, with the tool's current schema.

        The stored schema may predate the server's ``x-mcp-header``
        annotations; ``tools/list`` refreshes them, as SEP-2243 asks.
        """
        try:
            self._run_async_operation("list_tools")
            conflict = self._pinned_param_conflict(action_name, arguments)
            if conflict:
                return {"status": "error", "error": conflict}
            result = self._run_async_operation("call_tool", action_name, **arguments)
        except Exception as retry_e:
            raise Exception(f"Failed to execute action '{action_name}': {retry_e}") from error
        return self._format_result(result, action_name)

    def _pinned_param_conflict(self, action_name: str, arguments: Dict) -> Optional[str]:
        """Why a call can't be sent: an argument disagrees with a ``Mcp-Param-*`` header set on the tool.

        A static ``Mcp-Param-repo`` header pins the tool to one repository.
        The call's own value would replace it, so a call for another value is
        refused here instead of quietly going out.
        """
        header_map = (getattr(self, "_param_headers", None) or {}).get(action_name)
        pinned = {
            str(name).lower(): value
            for name, value in (self.custom_headers or {}).items()
            if str(name).lower().startswith(MCP_PARAM_HEADER_PREFIX.lower())
        }
        if not header_map or not pinned:
            return None
        for path, token in header_map.items():
            header = f"{MCP_PARAM_HEADER_PREFIX}{token}"
            fixed = pinned.get(header.lower())
            sent = mcp_param_headers({path: token}, arguments).get(header)
            if fixed is None or sent is None:
                continue
            if decode_header_value(str(fixed)) != decode_header_value(sent):
                return (
                    f"This tool is limited to {'.'.join(path)} = {fixed!r} by its {header} header; "
                    f"the call asked for {decode_header_value(sent)!r}."
                )
        return None

    def _format_result(self, result, action_name: str = "") -> Dict:
        """Format a FastMCP result for the model.

        Images (inline, or an embedded image resource) are queued to be shown
        to the model as images rather than handed over as base64 text; other
        binary content is described, not inlined.
        """
        self._structured_result = None
        if not hasattr(result, "content"):
            return result
        self._app_result = mcp_apps.app_result(result)
        structured = _field(result, "structured_content", "structuredContent")
        if isinstance(structured, dict) and _field(result, "is_error", "isError") in (None, False):
            self._structured_result = {"value": mcp_structured(structured, _field(result, "meta", "_meta"))}
        content_list = []
        for item in result.content:
            kind = getattr(item, "type", None)
            resource = getattr(item, "resource", None)
            source = resource or item
            # MCP SDK v2 names it ``mime_type``; earlier versions ``mimeType``.
            mime_type = str(getattr(source, "mime_type", None) or getattr(source, "mimeType", None) or "")
            image_blob = resource is not None and mime_type.startswith("image/") and hasattr(resource, "blob")
            if hasattr(item, "text"):
                content_list.append({"type": "text", "text": item.text})
            elif kind == "image" or image_blob:
                content_list.append(self._queue_image(item.data if kind == "image" else resource.blob, action_name))
            elif resource is not None:
                entry = {"type": "resource", "uri": str(getattr(resource, "uri", "")), "mimeType": mime_type}
                text = getattr(resource, "text", None)
                entry.update({"text": text} if text is not None else {"note": "binary content, not shown"})
                content_list.append(entry)
            elif kind == "resource_link":
                content_list.append(
                    {"type": "resource_link", "uri": str(item.uri), "name": item.name, "mimeType": mime_type}
                )
            elif kind == "audio":
                content_list.append({"type": "audio", "mimeType": mime_type, "note": "audio, not shown"})
            else:
                content_list.append({"type": "unknown", "content": str(item)})
        if not content_list:
            # Some servers (Airtable) answer only in structured content and leave ``content`` empty.
            structured = _field(result, "structured_content", "structuredContent")
            if structured:
                content_list.append({"type": "text", "text": json.dumps(structured, default=str)})
        # FastMCP's client result names it ``is_error``; the MCP type ``isError``.
        is_error = getattr(result, "is_error", None)
        if not isinstance(is_error, bool):
            is_error = bool(getattr(result, "isError", False))
        return {"content": content_list, "isError": is_error}

    def _queue_image(self, data: str, action_name: str) -> Dict:
        """Queue a base64 image the server returned; the entry that stands for it in the result."""
        label = f"{action_name or 'mcp'} image {len(self._native_queue) + 1}"
        try:
            self._native_queue.append(image_ref(base64.b64decode(data), label))
        except (ValueError, TypeError):
            return {"type": "image", "note": "an image that could not be read"}
        return {"type": "image", "note": f"shown to you as {label}"}

    def drain_native_parts(self) -> List[Dict]:
        """Images the last call returned, emptied as they are taken."""
        parts, self._native_queue = self._native_queue, []
        return parts

    def take_structured_result(self) -> Optional[Dict[str, Any]]:
        """The last call's structured content as ``{"value": ...}`` (``result`` unwrapped), emptied as taken."""
        result, self._structured_result = getattr(self, "_structured_result", None), None
        return result

    def take_app_result(self) -> Optional[Dict]:
        """The last call's ``CallToolResult`` for an MCP App view, emptied as it is taken."""
        result, self._app_result = getattr(self, "_app_result", None), None
        return result

    def read_ui_resource(self, uri: str) -> Dict:
        """Read the MCP App view at ``uri``, cached per server sign-in for ``UI_RESOURCE_TTL``.

        Args:
            uri: The tool's ``_meta.ui.resourceUri``.

        Returns:
            ``html`` plus the resource's ``csp``, ``permissions`` and
            ``prefersBorder``; see :func:`mcp_apps.resource_view`.

        Raises:
            ValueError: ``uri`` is not ``ui://`` or the resource is not an MCP App.
        """
        if not isinstance(uri, str) or not uri.startswith("ui://"):
            raise ValueError("Not a ui:// resource")
        if not self.server_url:
            raise Exception("No MCP server configured")
        key = (self._cache_key, uri)
        cached = _ui_resource_cache.get(key)
        if cached and time.time() - cached[0] < UI_RESOURCE_TTL:
            return cached[1]
        if not self._client:
            self._setup_client()
        contents = self._run_async_operation("read_resource", uri)
        listing_meta = None if mcp_apps.declares_ui(contents) else self._listed_resource_meta(uri)
        view = mcp_apps.resource_view(contents, listing_meta)
        # Request threads share the cache: two evicting at once must not pick the same oldest entry.
        with _ui_resource_cache_guard:
            while len(_ui_resource_cache) >= UI_RESOURCE_CACHE_SIZE:
                _ui_resource_cache.pop(next(iter(_ui_resource_cache)), None)
            _ui_resource_cache[key] = (time.time(), view)
        return view

    def _listed_resource_meta(self, uri: str) -> Optional[Dict]:
        """The ``_meta`` ``resources/list`` gives ``uri``, for a read that carried none."""
        try:
            listing = self._run_async_operation("list_resources")
        except Exception:
            logger.warning("MCP resources/list failed while reading %s", uri)
            return None
        for resource in listing or []:
            if str(getattr(resource, "uri", "")) == uri:
                meta = getattr(resource, "meta", None)
                return meta if isinstance(meta, dict) else None
        return None

    def call_app_tool(self, action_name: str, arguments: Optional[Dict] = None) -> Dict:
        """Run a tool an MCP App view asked for, and hand its full result back to the view.

        The caller has checked the tool's visibility and permission.

        Args:
            action_name: The tool.
            arguments: Its arguments.

        Returns:
            The ``CallToolResult`` as :func:`mcp_apps.app_result` projects it.
        """
        if not self.server_url:
            raise Exception("No MCP server configured")
        if not self._client:
            self._setup_client()
        arguments = dict(arguments or {})
        conflict = self._pinned_param_conflict(action_name, arguments)
        if conflict:
            return {"content": [{"type": "text", "text": conflict}], "isError": True}
        try:
            result = self._run_async_operation("call_tool_raw", action_name, arguments)
        except _ToolHeaderMismatch:
            # As ``execute_action``: the stored schema predates the server's header annotations.
            self._run_async_operation("list_tools")
            conflict = self._pinned_param_conflict(action_name, arguments)
            if conflict:
                return {"content": [{"type": "text", "text": conflict}], "isError": True}
            result = self._run_async_operation("call_tool_raw", action_name, arguments)
        return mcp_apps.app_result(result)

    def test_connection(self) -> Dict:
        if not self.server_url:
            return {
                "success": False,
                "message": "No server URL configured",
                "tools_count": 0,
            }
        try:
            parsed = urlparse(self.server_url)
            if parsed.scheme not in ("http", "https"):
                return {
                    "success": False,
                    "message": f"Invalid URL scheme '{parsed.scheme}' — use http:// or https://",
                    "tools_count": 0,
                }
        except Exception:
            return {
                "success": False,
                "message": "Invalid URL format",
                "tools_count": 0,
            }
        if not self._client:
            try:
                self._setup_client()
            except Exception as e:
                return {
                    "success": False,
                    "message": f"Client init failed: {str(e)}",
                    "tools_count": 0,
                }
        try:
            if self.auth_type == "oauth":
                return self._test_oauth_connection()
            else:
                return self._test_regular_connection()
        except Exception as e:
            return {
                "success": False,
                "message": f"Connection failed: {str(e)}",
                "tools_count": 0,
            }

    def _test_regular_connection(self) -> Dict:
        """Test discovery and, if needed, ping within one negotiated session."""
        try:
            tools = self._run_async_operation("test_connection")
        except Exception as e:
            return {
                "success": False,
                "message": f"Connection failed: {e}",
                "tools_count": 0,
                **({"hint": self.connection_hint} if self.connection_hint else {}),
            }

        return {
            "success": True,
            "message": f"Connected — found {len(tools)} tool{'s' if len(tools) != 1 else ''}.",
            "tools_count": len(tools),
            "tools": [
                {
                    "name": tool.get("name", "unknown"),
                    "description": tool.get("description", ""),
                }
                for tool in tools
            ],
        }

    def _test_oauth_connection(self) -> Dict:
        if self.oauth_separate_account and not self.connection_id:
            return self._start_oauth_task()
        storage = DBTokenStorage(
            server_url=self.server_url, user_id=self.user_id, connection_id=self.connection_id,
        )
        loop = asyncio.new_event_loop()
        try:
            tokens = loop.run_until_complete(storage.get_tokens())
        finally:
            loop.close()

        if tokens and tokens.access_token:
            self.query_mode = True
            _mcp_clients_cache.pop(self._cache_key, None)
            self._client = None
            self._setup_client()
            try:
                tools = self.discover_tools()
                return {
                    "success": True,
                    "message": f"Connected — found {len(tools)} tool{'s' if len(tools) != 1 else ''}.",
                    "tools_count": len(tools),
                    "tools": [
                        {
                            "name": t.get("name", "unknown"),
                            "description": t.get("description", ""),
                        }
                        for t in tools
                    ],
                }
            except Exception as e:
                logger.warning("OAuth token validation failed: %s", e)
                _mcp_clients_cache.pop(self._cache_key, None)
                self._client = None

        return self._start_oauth_task()

    def _start_oauth_task(self) -> Dict:
        task_config = self.config.copy()
        task_config.pop("query_mode", None)
        if self.oauth_separate_account:
            # A new personal sign-in cannot refresh another account if one
            # appears between the test and the worker receiving its tokens.
            task_config.pop("connection_id", None)
            task_config["oauth_separate_account"] = True
        result = mcp_oauth_task.delay(task_config, self.user_id)
        return {
            "success": False,
            "requires_oauth": True,
            "task_id": result.id,
            "message": "OAuth authorization required.",
            "tools_count": 0,
        }

    def get_actions_metadata(self) -> List[Dict]:
        """
        Get metadata for all available actions.

        Returns:
            List of action metadata dictionaries
        """
        actions = []
        for tool in self.available_tools:
            input_schema = (
                tool.get("inputSchema")
                or tool.get("input_schema")
                or tool.get("schema")
                or tool.get("parameters")
            )

            parameters_schema = {
                "type": "object",
                "properties": {},
                "required": [],
            }

            if input_schema and isinstance(input_schema, dict):
                if "properties" in input_schema or input_schema.get("type") == "object":
                    properties = input_schema.get("properties")
                    parameters_schema = {
                        "type": input_schema.get("type", "object"),
                        "properties": properties if isinstance(properties, dict) else {},
                        "required": input_schema.get("required", []),
                    }

                    for key in ["additionalProperties", "description"]:
                        if key in input_schema:
                            parameters_schema[key] = input_schema[key]
                else:
                    parameters_schema["properties"] = input_schema
            action = {
                "name": tool.get("name", ""),
                "description": tool.get("description", ""),
                "parameters": parameters_schema,
            }
            # ``readOnlyHint`` / ``destructiveHint`` decide whether the action
            # is a read (always allowed) or a write (needs approval).
            annotations = _annotation_hints(tool.get("annotations"))
            if annotations:
                action["annotations"] = annotations
            # What the structured content holds, for code that calls the tool; never sent to the model.
            returns = mcp_returns(tool.get("outputSchema") or tool.get("output_schema"))
            if returns:
                action[RETURNS] = returns
            # The MCP App view this action renders, and who may call it (model, app).
            ui = tool.get("ui") or mcp_apps.tool_ui_metadata(tool.get("_meta") or tool.get("meta"))
            if ui:
                action["ui"] = ui
            actions.append(action)
        return actions

    def get_config_requirements(self) -> Dict:
        return {
            "server_url": {
                "type": "string",
                "label": "Server URL",
                "description": "URL of the remote MCP server",
                "required": True,
                "secret": False,
                "order": 1,
            },
            "auth_type": {
                "type": "string",
                "label": "Authentication Type",
                "description": "Authentication method for the MCP server",
                "enum": ["none", "bearer", "oauth", "api_key", "basic"],
                "default": "none",
                "required": True,
                "secret": False,
                "order": 2,
            },
            "api_key": {
                "type": "string",
                "label": "API Key",
                "description": "API key for authentication",
                "required": False,
                "secret": True,
                "order": 3,
                "depends_on": {"auth_type": "api_key"},
            },
            "api_key_header": {
                "type": "string",
                "label": "API Key Header",
                "description": "Header name for API key (default: X-API-Key)",
                "default": "X-API-Key",
                "required": False,
                "secret": False,
                "order": 4,
                "depends_on": {"auth_type": "api_key"},
            },
            "bearer_token": {
                "type": "string",
                "label": "Bearer Token",
                "description": "Bearer token for authentication",
                "required": False,
                "secret": True,
                "order": 3,
                "depends_on": {"auth_type": "bearer"},
            },
            "username": {
                "type": "string",
                "label": "Username",
                "description": "Username for basic authentication",
                "required": False,
                "secret": False,
                "order": 3,
                "depends_on": {"auth_type": "basic"},
            },
            "password": {
                "type": "string",
                "label": "Password",
                "description": "Password for basic authentication",
                "required": False,
                "secret": True,
                "order": 4,
                "depends_on": {"auth_type": "basic"},
            },
            "oauth_scopes": {
                "type": "string",
                "label": "OAuth Scopes",
                "description": "Comma-separated OAuth scopes to request",
                "required": False,
                "secret": False,
                "order": 3,
                "depends_on": {"auth_type": "oauth"},
            },
            "timeout": {
                "type": "number",
                "label": "Timeout (seconds)",
                "description": "Request timeout in seconds (1-300)",
                "default": 30,
                "required": False,
                "secret": False,
                "order": 10,
            },
        }


class MCPReauthorizationRequired(Exception):
    """An MCP sign-in expired and could not be renewed: its owner must sign in again."""


class DocsGPTOAuth(OAuthClientProvider):
    """
    Custom OAuth handler for DocsGPT that uses frontend redirect instead of browser.
    """

    opening_timeout: asyncio.Timeout | None = None
    # True from the redirect to the provider until its code comes back.
    awaiting_code: bool = False

    def __init__(
        self,
        mcp_url: str,
        redirect_uri: str,
        redis_client: Redis | None = None,
        redis_prefix: str = "mcp_oauth:",
        task_id: str = None,
        scopes: str | list[str] | None = None,
        client_name: str = "DocsGPT-MCP",
        user_id=None,
        additional_client_metadata: dict[str, Any] | None = None,
        skip_redirect_validation: bool = False,
        redirect_publish=None,
        connection_id: Optional[str] = None,
        connected_by: Optional[str] = None,
        separate_account: bool = False,
    ):
        self.redirect_uri = redirect_uri
        self.redis_client = redis_client
        self.redis_prefix = redis_prefix
        self.task_id = task_id
        self.user_id = user_id
        # Worker-supplied callback. Invoked from ``redirect_handler``
        # once the authorization URL is known so the SSE envelope can
        # carry it. ``None`` for any non-worker entrypoint.
        self.redirect_publish = redirect_publish

        parsed_url = urlparse(mcp_url)
        self.server_base_url = f"{parsed_url.scheme}://{parsed_url.netloc}"

        if isinstance(scopes, list):
            scopes = " ".join(scopes)
        client_metadata = OAuthClientMetadata(
            client_name=client_name,
            redirect_uris=[AnyHttpUrl(redirect_uri)],
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            scope=scopes,
            **(additional_client_metadata or {}),
        )

        stage_account = None
        if separate_account and task_id:
            manager = MCPOAuthManager(redis_client, redis_prefix)
            stage_account = partial(manager.stage_account, task_id, user_id, mcp_url)
        storage = DBTokenStorage(
            server_url=self.server_base_url,
            user_id=self.user_id,
            expected_redirect_uri=None if skip_redirect_validation else redirect_uri,
            connection_id=connection_id,
            connected_by=connected_by,
            stage_account=stage_account,
        )
        self.token_storage = storage

        # The SDK checks the server's protected-resource metadata against a
        # resource derived from this URL, so it gets the full MCP endpoint:
        # Linear and Sentry publish ``https://host/mcp``, and an origin-only
        # URL fails that check before sign-in. Tokens stay keyed by origin.
        super().__init__(
            server_url=mcp_url.rstrip("/") or self.server_base_url,
            client_metadata=client_metadata,
            storage=storage,
            redirect_handler=self.redirect_handler,
            callback_handler=self.callback_handler,
        )
        self.context.prepare_token_auth = self._one_client_authentication(self.context.prepare_token_auth)

        self.auth_url = None
        self.extracted_state = None

    @staticmethod
    def _one_client_authentication(prepare: Callable) -> Callable:
        """Wrap the SDK's token-request auth so the client authenticates one way.

        With ``client_secret_basic`` the SDK sets the Basic header but leaves
        ``client_id`` in the body, which servers such as Linear reject as a
        second method; RFC 6749 names the client in the body only when it does
        not authenticate otherwise.

        Args:
            prepare: The SDK context's ``prepare_token_auth``.

        Returns:
            The same function, minus ``client_id`` in the body under Basic auth.
        """

        def prepare_token_auth(
            data: dict[str, str], headers: dict[str, str] | None = None
        ) -> tuple[dict[str, str], dict[str, str]]:
            data, headers = prepare(data, headers)
            if headers.get("Authorization", "").startswith("Basic "):
                data = {k: v for k, v in data.items() if k != "client_id"}
            return data, headers

        return prepare_token_auth

    async def _initialize(self) -> None:
        """Load the stored sign-in along with when its access token expires.

        The SDK learns a token's expiry only from a token response in this
        process, so a token read back from the connection gets the expiry
        saved with it, and an expired one is renewed with its refresh token
        before it is sent. One saved before expiries were kept is of unknown
        age and is renewed once.
        """
        await super()._initialize()
        tokens = self.context.current_tokens
        if tokens is None:
            return
        expires_at = getattr(self.context.storage, "expires_at", None)
        if expires_at:
            self.context.token_expiry_time = float(expires_at)
        elif tokens.refresh_token and tokens.expires_in:
            self.context.token_expiry_time = _EXPIRED
        if (
            self.context.oauth_metadata is None
            and not self.context.is_token_valid()
            and self.context.can_refresh_token()
        ):
            await self._discover_authorization_server()

    async def _discover_authorization_server(self) -> None:
        """Read the authorization server's metadata so a renewal goes to its token endpoint.

        The SDK fills this in only during a sign-in in the same process; without
        it a renewal is sent to ``<server>/token``, which is wrong for servers
        such as Sentry (``/oauth/token``, where ``/token`` answers 500) and ends
        in "OAuth session expired". Uses the SDK's own discovery order and
        issuer check. A failure leaves the SDK's default in place.
        """
        server_url = self.context.server_url
        try:
            async with _mcp_http_client(timeout=httpx2.Timeout(10.0)) as client:
                auth_server_url = None
                for url in build_protected_resource_metadata_discovery_urls(None, server_url):
                    prm = await handle_protected_resource_response(
                        await client.send(create_oauth_metadata_request(url))
                    )
                    if prm and prm.authorization_servers:
                        auth_server_url = str(prm.authorization_servers[0])
                        self.context.protected_resource_metadata = prm
                        self.context.auth_server_url = auth_server_url
                        break
                expected_issuer = auth_server_url or self._expected_issuer()
                for url in build_oauth_authorization_server_metadata_discovery_urls(auth_server_url, server_url):
                    ok, metadata = await handle_auth_metadata_response(
                        await client.send(create_oauth_metadata_request(url))
                    )
                    if not ok:
                        break
                    if metadata:
                        # On the legacy path a root issuer written with its
                        # trailing slash names the same server, as in the SDK.
                        if auth_server_url is None and issuers_match(str(metadata.issuer), expected_issuer):
                            expected_issuer = str(metadata.issuer)
                        validate_metadata_issuer(metadata, expected_issuer)
                        self.context.oauth_metadata = metadata
                        return
        except Exception as exc:  # noqa: BLE001 - the SDK's default endpoint is still tried
            logger.warning("Could not read OAuth metadata for %s before renewing: %s", server_url, exc)

    def _process_auth_url(self, authorization_url: str) -> tuple[str, str]:
        """Process authorization URL to extract state"""
        try:
            parsed_url = urlparse(authorization_url)
            query_params = parse_qs(parsed_url.query)

            state_params = query_params.get("state", [])
            if state_params:
                state = state_params[0]
            else:
                raise ValueError("No state in auth URL")
            return authorization_url, state
        except Exception as e:
            raise Exception(f"Failed to process auth URL: {e}")

    def _cancelled(self) -> bool:
        """Whether the user cancelled this sign-in (``MCPOAuthManager.cancel``)."""
        if not self.redis_client or not self.task_id:
            return False
        try:
            mark = self.redis_client.get(f"{self.redis_prefix}cancel:{self.task_id}")
        except Exception:
            return False
        return mark in (OAUTH_CANCELLED, OAUTH_CANCELLED.encode())

    async def redirect_handler(self, authorization_url: str) -> None:
        """Store auth URL and state in Redis for frontend to use."""
        self.awaiting_code = True
        # A sign-in cancelled while queued never sends the user to the provider.
        if self._cancelled():
            raise Exception("OAuth cancelled")
        auth_url, state = self._process_auth_url(authorization_url)
        logger.info("Processed auth_url: %s, state: %s", auth_url, state)
        self.auth_url = auth_url
        self.extracted_state = state

        if self.redis_client and self.extracted_state:
            key = f"{self.redis_prefix}auth_url:{self.extracted_state}"
            self.redis_client.setex(key, 600, auth_url)
            logger.info("Stored auth_url in Redis: %s", key)

        if self.redirect_publish is not None:
            # Best-effort: a publish failure must not abort the OAuth
            # handshake — the user can still authorize via the popup
            # opened from the legacy polling fallback if the SSE
            # envelope is lost.
            try:
                self.redirect_publish(auth_url)
            except Exception:
                logger.warning(
                    "redirect_publish callback raised for task_id=%s",
                    self.task_id,
                    exc_info=True,
                )

    async def callback_handler(self) -> AuthorizationCodeResult:
        """Allow time for the user to sign in without extending the network budget.

        Returns:
            The code, the state it came back with, and the RFC 9207 issuer
            when the authorization server sent one.
        """
        budget = self.opening_timeout
        if budget is None or (deadline := budget.when()) is None:
            return await self._wait_for_code()
        clock = asyncio.get_running_loop().time
        started = clock()
        if started >= deadline:
            raise TimeoutError
        budget.reschedule(deadline + _OAUTH_CALLBACK_TIMEOUT)
        try:
            return await self._wait_for_code()
        finally:
            if self.opening_timeout is budget and not budget.expired():
                budget.reschedule(deadline + min(_OAUTH_CALLBACK_TIMEOUT, clock() - started))

    async def _wait_for_code(self) -> AuthorizationCodeResult:
        """Wait for the authorization code in Redis using the state value."""
        if not self.redis_client or not self.extracted_state:
            raise Exception("Redis client or state not configured for OAuth")
        poll_interval = 1
        max_wait_time = _OAUTH_CALLBACK_TIMEOUT
        code_key = f"{self.redis_prefix}code:{self.extracted_state}"

        start_time = time.time()
        while time.time() - start_time < max_wait_time:
            code_data = self.redis_client.get(code_key)
            if code_data:
                code = code_data.decode()
                returned_state = self.extracted_state
                iss_key = f"{self.redis_prefix}iss:{self.extracted_state}"
                iss_data = self.redis_client.get(iss_key)

                self.redis_client.delete(code_key)
                self.redis_client.delete(iss_key)
                self.redis_client.delete(
                    f"{self.redis_prefix}auth_url:{self.extracted_state}"
                )
                self.redis_client.delete(
                    f"{self.redis_prefix}state:{self.extracted_state}"
                )
                self.token_storage.new_grant = True
                self.awaiting_code = False
                return AuthorizationCodeResult(
                    code=code,
                    state=returned_state,
                    iss=iss_data.decode() if iss_data else None,
                )
            error_key = f"{self.redis_prefix}error:{self.extracted_state}"
            error_data = self.redis_client.get(error_key)
            if error_data:
                error_msg = error_data.decode()
                self.redis_client.delete(error_key)
                self.redis_client.delete(
                    f"{self.redis_prefix}auth_url:{self.extracted_state}"
                )
                self.redis_client.delete(
                    f"{self.redis_prefix}state:{self.extracted_state}"
                )
                raise Exception(f"OAuth error: {error_msg}")
            if self._cancelled():
                # The user cancelled: free the worker instead of waiting out the timeout.
                self.redis_client.delete(
                    f"{self.redis_prefix}auth_url:{self.extracted_state}"
                )
                self.redis_client.delete(
                    f"{self.redis_prefix}state:{self.extracted_state}"
                )
                raise Exception("OAuth cancelled")
            await asyncio.sleep(poll_interval)
        self.redis_client.delete(f"{self.redis_prefix}auth_url:{self.extracted_state}")
        self.redis_client.delete(f"{self.redis_prefix}state:{self.extracted_state}")
        raise Exception("OAuth timeout: no code received within 5 minutes")


class NonInteractiveOAuth(DocsGPTOAuth):
    """OAuth provider that fails fast on 401 instead of starting interactive auth.

    Used during query execution to prevent the streaming response from blocking
    while waiting for user authorization that will never come.
    """

    def __init__(self, **kwargs):
        kwargs.setdefault("task_id", None)
        kwargs["skip_redirect_validation"] = True
        super().__init__(**kwargs)

    async def redirect_handler(self, authorization_url: str) -> None:
        raise MCPReauthorizationRequired(
            "OAuth session expired — please re-authorize this MCP server in tool settings."
        )

    async def callback_handler(self) -> AuthorizationCodeResult:
        raise MCPReauthorizationRequired(
            "OAuth session expired — please re-authorize this MCP server in tool settings."
        )


def _default_token_endpoint_auth_method(info: dict) -> dict:
    """Apply RFC 7591 §2's default when a registration omits the auth method.

    A server that issues a ``client_secret`` has registered a confidential
    client, but a registration response need not echo
    ``token_endpoint_auth_method``: Supabase returns only ``client_id``,
    ``client_secret``, ``client_secret_expires_at``, ``id`` and
    ``redirect_uris``. The SDK reads an absent method as a public client and
    sends no credentials at all, which no confidential server accepts —
    Supabase answers ``422 {"message":"Required parameter: client_secret"}``.

    RFC 7591 §2 makes ``client_secret_basic`` the default in exactly this
    case, and it is a form this client already applies: the Basic header is
    what ``DocsGPTOAuth._one_client_authentication`` handles by dropping the
    redundant ``client_id`` from the body.

    A registration that names a method, or issued no secret, is left alone.
    """
    if info.get("client_secret") and not info.get("token_endpoint_auth_method"):
        info["token_endpoint_auth_method"] = "client_secret_basic"
    return info


class DBTokenStorage(TokenStorage):
    """MCP OAuth tokens and client registration, kept encrypted on the connection.

    Reads and writes go through ``docsgpt.connectors.service``, which stores
    them in the connection's owner-bound ``encrypted_credentials``. A tool
    that runs with a specific connection (``owner`` mode on a shared tool)
    passes its ``connection_id``; otherwise the invoking user's connection
    for the server's base URL is used.

    A team's sign-in (``connected_by``, the Admin signing in) and a new
    personal sign-in (``stage_account``) start empty. Registration stays
    in memory until the server sends tokens. A new personal account waits
    for the tool save. A team sign-in writes the team's connection by ID.
    """

    def __init__(
        self,
        server_url: str,
        user_id: str,
        expected_redirect_uri: Optional[str] = None,
        connection_id: Optional[str] = None,
        connected_by: Optional[str] = None,
        stage_account: Optional[Callable[[dict], None]] = None,
    ):
        self.server_url = server_url
        self.user_id = user_id
        self.expected_redirect_uri = expected_redirect_uri
        self.connection_id = connection_id
        self.connected_by = connected_by
        self._stage_account = stage_account
        self._unsaved: Optional[dict] = {} if connected_by or stage_account else None
        # When the stored access token expires (epoch seconds), once read.
        self.expires_at: Optional[float] = None
        # Set once a sign-in returns a code: the tokens it is exchanged for start a new grant.
        self.new_grant = False

    @staticmethod
    def get_base_url(url: str) -> str:
        parsed = urlparse(url)
        return f"{parsed.scheme}://{parsed.netloc}"

    def _pg_provider(self) -> str:
        return f"mcp:{self.get_base_url(self.server_url)}"

    def _fetch_session_data(self) -> dict:
        """The decrypted ``tokens`` / ``client_info`` for this MCP server."""
        from docsgpt.connectors import service

        if self._unsaved is not None:
            return dict(self._unsaved)
        return service.read_mcp_secrets(
            self.user_id, self.get_base_url(self.server_url), self.connection_id,
        )

    async def get_tokens(self) -> OAuthToken | None:
        data = await asyncio.to_thread(self._fetch_session_data)
        if not data or "tokens" not in data:
            return None
        self.expires_at = data.get("tokens_expires_at")
        try:
            return OAuthToken.model_validate(data["tokens"])
        except ValidationError as e:
            logger.error("Could not load tokens: %s", e)
            return None

    def _merge(self, patch: dict) -> None:
        """Merge ``patch`` into the connection's secrets; ``None`` drops a key."""
        from docsgpt.connectors import service

        if self._unsaved is not None:
            self._save_fresh_sign_in(patch)
            return
        status = None
        if patch.get("tokens"):
            status = service.STATUS_CONNECTED
        service.update_mcp_secrets(
            self.user_id,
            self.get_base_url(self.server_url),
            patch,
            connection_id=self.connection_id,
            status=status,
        )

    def _save_fresh_sign_in(self, patch: dict) -> None:
        """Wait for tokens before staging a personal sign-in or writing the team's connection.

        Args:
            patch: Secrets to merge; ``None`` drops a key.
        """
        from docsgpt.connectors import service

        for key, value in patch.items():
            if value is None:
                self._unsaved.pop(key, None)
            else:
                self._unsaved[key] = value
        if not self._unsaved.get("tokens"):
            return
        if self._stage_account:
            self._stage_account(dict(self._unsaved))
            return
        row = service.update_mcp_secrets(
            self.user_id,
            self.get_base_url(self.server_url),
            dict(self._unsaved),
            connection_id=self.connection_id,
            status=service.STATUS_CONNECTED,
            connected_by=self.connected_by,
        )
        self.connection_id = str(row["id"])

    def _delete(self) -> None:
        if self._unsaved is not None:
            # A fresh sign-in never deletes another connection.
            self._unsaved.clear()
            return
        from docsgpt.storage.db.repositories.connector_sessions import (
            ConnectorSessionsRepository,
        )
        from docsgpt.storage.db.session import db_session

        with db_session() as conn:
            ConnectorSessionsRepository(conn).delete(
                self.user_id, self._pg_provider(),
            )

    async def set_tokens(self, tokens: OAuthToken) -> None:
        base_url = self.get_base_url(self.server_url)
        token_dump = tokens.model_dump()
        # Kept beside the token: a later process cannot tell from
        # ``expires_in`` alone whether it has expired.
        self.expires_at = time.time() + tokens.expires_in if tokens.expires_in else None
        patch = {"tokens": token_dump, "tokens_expires_at": self.expires_at}
        if self.new_grant:
            # Nothing else names the account a sign-in chose, and a refresh keeps this id, so a paused chat
            # approval can tell a renewed token from a new sign-in (see ``chat_pause._binding``).
            patch["grant_id"] = secrets.token_hex(16)
            self.new_grant = False
        await asyncio.to_thread(self._merge, patch)
        logger.info("Saved tokens for %s", base_url)

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        data = await asyncio.to_thread(self._fetch_session_data)
        base_url = self.get_base_url(self.server_url)
        if not data or "client_info" not in data:
            logger.debug("No client_info in DB for %s", base_url)
            return None
        try:
            client_info = OAuthClientInformationFull.model_validate(
                _default_token_endpoint_auth_method(dict(data["client_info"]))
            )
            if self.expected_redirect_uri:
                stored_uris = [
                    str(uri).rstrip("/") for uri in client_info.redirect_uris
                ]
                expected_uri = self.expected_redirect_uri.rstrip("/")
                if expected_uri not in stored_uris:
                    logger.warning(
                        "Redirect URI mismatch for %s: expected=%s stored=%s — clearing.",
                        base_url,
                        expected_uri,
                        stored_uris,
                    )
                    # Drop ``tokens`` and ``client_info`` from the JSONB
                    # blob via merge_session_data's ``None``-drops-key
                    # semantics — preserves the row + any other keys.
                    await asyncio.to_thread(
                        self._merge,
                        {"tokens": None, "client_info": None},
                    )
                    return None
            return client_info
        except ValidationError as e:
            logger.error("Could not load client info: %s", e)
            return None

    def _serialize_client_info(self, info: dict) -> dict:
        if "redirect_uris" in info and isinstance(info["redirect_uris"], list):
            info["redirect_uris"] = [str(u) for u in info["redirect_uris"]]
        return info

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        """Save a registration, applying the RFC 7591 default auth method to it.

        The SDK exchanges a fresh registration's first code with this same
        object, so the default goes onto it as well as onto the saved copy.

        Args:
            client_info: The registration the SDK holds for this flow.
        """
        serialized_info = _default_token_endpoint_auth_method(
            self._serialize_client_info(client_info.model_dump())
        )
        client_info.token_endpoint_auth_method = serialized_info.get("token_endpoint_auth_method")
        base_url = self.get_base_url(self.server_url)
        await asyncio.to_thread(
            self._merge, {"client_info": serialized_info},
        )
        logger.info("Saved client info for %s", base_url)

    async def clear(self) -> None:
        await asyncio.to_thread(self._delete)
        logger.info("Cleared OAuth cache for %s", self.get_base_url(self.server_url))

    @classmethod
    async def clear_all(cls, db_client=None) -> None:
        """Delete every MCP-tagged connector session row.

        ``db_client`` retained for call-site compatibility but unused —
        storage is Postgres-only now.
        """
        from sqlalchemy import text

        from docsgpt.storage.db.session import db_session

        def _delete_all() -> None:
            with db_session() as conn:
                conn.execute(
                    text(
                        "DELETE FROM connector_sessions "
                        "WHERE provider LIKE 'mcp:%'"
                    )
                )

        await asyncio.to_thread(_delete_all)
        logger.info("Cleared all OAuth client cache data.")


class MCPOAuthManager:
    """Manager for handling MCP OAuth callbacks."""

    def __init__(self, redis_client: Redis | None, redis_prefix: str = "mcp_oauth:"):
        self.redis_client = redis_client
        self.redis_prefix = redis_prefix

    def register_task(self, task_id: str, user_id: str) -> None:
        """Remember who started sign-in ``task_id``, so only they can cancel it.

        Args:
            task_id: The ``mcp_oauth_task`` id handed to the browser.
            user_id: The user who started the sign-in.
        """
        if not self.redis_client or not task_id or not user_id:
            return
        try:
            self.redis_client.setex(f"{self.redis_prefix}owner:{task_id}", OAUTH_TASK_KEY_TTL, user_id)
        except Exception as e:
            logger.warning("Could not record the owner of OAuth task %s: %s", task_id, e)

    def stage_account(self, task_id: str, user_id: str, server_url: str, secrets: dict) -> None:
        """Keep a fresh sign-in encrypted and private to its attempt until the tool is saved.

        Args:
            task_id: OAuth attempt receiving the tokens.
            user_id: Personal account owner.
            server_url: Full endpoint being tested, including the project, if any.
            secrets: Registration and tokens from this attempt only.
        """
        if not self.redis_client:
            raise ValueError("Sign-in expired or cancelled")
        sealed = encrypt_tool_credentials(
            {"task_id": task_id, "server_url": server_url, "secrets": secrets}, user_id,
        )
        cancelled = f"{self.redis_prefix}cancel:{task_id}"
        account = f"{self.redis_prefix}account:{task_id}"

        def stage(pipe: Pipeline) -> None:
            """Recheck both keys if Cancel or Save wins between WATCH and EXEC."""
            if pipe.get(cancelled) or pipe.get(account) in (_CLAIMED_ACCOUNT, _CLAIMED_ACCOUNT.encode()):
                raise ValueError("Sign-in expired or cancelled")
            pipe.multi()
            pipe.setex(account, OAUTH_TASK_KEY_TTL, sealed)

        self.redis_client.transaction(stage, cancelled, account)

    @contextmanager
    def reserve_account(self, task_id: str, user_id: str, server_url: str) -> Iterator[Optional[dict]]:
        """Claim a staged sign-in under the save lock until the database transaction exits.

        The encrypted value is replaced by a single-use marker with the same
        expiry. A successful commit leaves only this marker, so a second save
        or late worker cannot reuse the sign-in. On rollback, restore the
        original value only if the attempt has not expired or been cancelled.

        Args:
            task_id: Completed OAuth attempt from this person's event stream.
            user_id: Personal account owner.
            server_url: Full endpoint being saved.

        Yields:
            The secrets once, or None for a stale, cancelled or mismatched attempt.
        """
        if not self._owns_task(task_id, user_id):
            yield None
            return
        cancelled = f"{self.redis_prefix}cancel:{task_id}"
        account = f"{self.redis_prefix}account:{task_id}"

        def claim(pipe: Pipeline) -> tuple[bytes | str, dict] | None:
            """Replace only an active sign-in for this exact server and task."""
            blob = pipe.get(account)
            if not blob or blob in (_CLAIMED_ACCOUNT, _CLAIMED_ACCOUNT.encode()) or pipe.get(cancelled):
                return None
            data = decrypt_tool_credentials(blob.decode() if isinstance(blob, bytes) else blob, user_id)
            if data.get("task_id") != task_id or data.get("server_url") != server_url or not data.get("secrets"):
                return None
            pipe.multi()
            pipe.set(account, _CLAIMED_ACCOUNT, keepttl=True)
            return blob, data["secrets"]

        claimed = self.redis_client.transaction(claim, cancelled, account, value_from_callable=True)
        if claimed is None:
            yield None
            return
        blob, credentials = claimed
        try:
            yield credentials
        except BaseException:
            # Cancel deletes the marker. XX also prevents recreating an expired key.
            self.redis_client.set(account, blob, xx=True, keepttl=True)
            raise

    def _owns_task(self, task_id: str, user_id: str) -> bool:
        """Check the owner registered by the sign-in route before cancelling or consuming a task."""
        if not self.redis_client or not task_id or not user_id:
            return False
        owner = self.redis_client.get(f"{self.redis_prefix}owner:{task_id}")
        return (owner.decode() if isinstance(owner, bytes) else owner) == user_id

    def cancel(self, task_id: str, user_id: str) -> bool:
        """Mark ``user_id``'s sign-in ``task_id`` cancelled.

        The worker stops waiting for the callback within a second, and a
        sign-in still queued stops before it sends the user anywhere, so the
        worker is free for the next attempt.

        Args:
            task_id: The ``mcp_oauth_task`` id.
            user_id: The user cancelling it.

        Returns:
            True when the sign-in was the user's and is now marked cancelled.
        """
        if not self._owns_task(task_id, user_id):
            return False
        self.redis_client.setex(f"{self.redis_prefix}cancel:{task_id}", OAUTH_TASK_KEY_TTL, OAUTH_CANCELLED)
        self.redis_client.delete(f"{self.redis_prefix}account:{task_id}")
        return True

    def handle_oauth_callback(
        self, state: str, code: str, error: Optional[str] = None, iss: Optional[str] = None
    ) -> bool:
        """
        Handle OAuth callback from provider.

        The callback is only accepted for a sign-in this server actually
        started. The flow writes ``auth_url:<state>`` before the user is sent
        to the provider, and removes it once the flow ends, so the key's
        presence is the record of a live sign-in. A callback for any other
        state is refused, so a stray or forged redirect cannot be reported
        as a successful authorization.

        Args:
            state: The state parameter from OAuth callback
            code: The authorization code from OAuth callback
            error: Error message if OAuth failed
            iss: The RFC 9207 issuer from the callback, if the server sent one

        Returns:
            True if successful, False otherwise
        """
        try:
            if not self.redis_client or not state:
                raise Exception("Redis client or state not provided")
            if not self._state_is_pending(state):
                logger.warning("Refused an OAuth callback for an unknown state")
                return False
            if error:
                error_key = f"{self.redis_prefix}error:{state}"
                self.redis_client.setex(error_key, 300, error)
                raise Exception(f"OAuth error received: {error}")
            # The issuer goes first: the waiting sign-in reads it once the code lands.
            if iss:
                self.redis_client.setex(f"{self.redis_prefix}iss:{state}", 300, iss)
            code_key = f"{self.redis_prefix}code:{state}"
            self.redis_client.setex(code_key, 300, code)

            state_key = f"{self.redis_prefix}state:{state}"
            self.redis_client.setex(state_key, 300, "completed")

            return True
        except Exception as e:
            logger.error("Error handling OAuth callback: %s", e)
            return False

    def _state_is_pending(self, state: str) -> bool:
        """Check whether a sign-in is waiting for the callback of ``state``.

        Args:
            state: The state parameter from the OAuth callback.

        Returns:
            True when a sign-in for ``state`` is in flight.
        """
        if not self.redis_client or not state:
            return False
        try:
            return bool(self.redis_client.exists(f"{self.redis_prefix}auth_url:{state}"))
        except Exception as e:
            logger.warning("Could not check the pending OAuth state: %s", e)
            return False

    def get_oauth_status(self, task_id: str, user_id: str) -> Dict[str, Any]:
        """Return the latest OAuth status for ``task_id`` from the user's SSE journal.

        Mirrors the legacy polling contract: ``status`` derived from the
        ``mcp.oauth.*`` event-type suffix, with payload fields surfaced
        (e.g. ``tools``/``tools_count`` on ``completed``).
        """
        if not task_id:
            return {"status": "not_started", "message": "OAuth flow not started"}
        if not user_id:
            return {"status": "not_found", "message": "User not provided"}
        if self.redis_client is None:
            return {"status": "not_found", "message": "Redis unavailable"}

        try:
            # OAuth flows are short-lived but a concurrent source
            # ingest can flood the user channel between the OAuth
            # popup completing and the user clicking Save, pushing the
            # completion envelope outside the read window. Bound the
            # scan by the configured stream cap so we cover the full
            # journal — XADD MAXLEN keeps that bounded too.
            scan_count = max(settings.EVENTS_STREAM_MAXLEN, 200)
            entries = self.redis_client.xrevrange(
                stream_key(user_id), count=scan_count
            )
        except Exception:
            logger.exception(
                "xrevrange failed for oauth status: user_id=%s task_id=%s",
                user_id,
                task_id,
            )
            return {"status": "not_found", "message": "Status unavailable"}

        for _entry_id, fields in entries:
            if not isinstance(fields, dict):
                continue
            # decode_responses=False ⇒ bytes keys; the string-key fallback
            # covers a future flip of that default without a forced refactor.
            event_raw = fields.get(b"event")
            if event_raw is None:
                event_raw = fields.get("event")
            if event_raw is None:
                continue
            if isinstance(event_raw, bytes):
                try:
                    event_raw = event_raw.decode("utf-8")
                except Exception:
                    continue
            try:
                envelope = json.loads(event_raw)
            except Exception:
                continue
            if not isinstance(envelope, dict):
                continue
            event_type = envelope.get("type", "")
            if not isinstance(event_type, str) or not event_type.startswith(
                "mcp.oauth."
            ):
                continue
            scope = envelope.get("scope") or {}
            if scope.get("kind") != "mcp_oauth" or scope.get("id") != task_id:
                continue
            payload = envelope.get("payload") or {}
            return {
                "status": event_type[len("mcp.oauth."):],
                "task_id": task_id,
                **payload,
            }

        return {"status": "not_found", "message": "Status not found"}

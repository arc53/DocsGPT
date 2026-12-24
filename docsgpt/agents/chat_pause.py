"""Keep credentials out of chat pauses and bind approvals to the operation shown.

The tool dictionary uses positional keys in an agentless chat. Preserve those
keys and their order, but resolve every stored or synthesized tool by its
stable id. Only turn-local tools (search, wiki, attachments, client tools,
etc.) need a serialized definition.
"""

from __future__ import annotations

import hmac
import json
import logging
from typing import Any, Callable, Mapping

from docsgpt.agents.tool_pins import resolve_arguments
from docsgpt.connectors.permissions import PERMISSION_OFF, action_permission, tool_actions
from docsgpt.core.run_budget import is_budget_exhausted
from docsgpt.core.secret_key import resolve_jwt_secret_key
from docsgpt.core.settings import settings
from docsgpt.guardrails.config import AgentConfig
from docsgpt.security.encryption import CredentialDecryptionError
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.serialization import PGNativeJSONEncoder
from docsgpt.storage.db.session import db_readonly

logger = logging.getLogger(__name__)

# Bump when an unchanged API action and arguments can produce a different
# HTTP request. Other tools keep their existing approvals.
API_REQUEST_VERSION = 2

CHANGED = "The tool, account or arguments changed. Nothing ran. Request fresh approval before trying again."
UNAVAILABLE = "Access to this tool or action could not be verified. Nothing ran."


def without_credentials(config: dict | None) -> dict | None:
    """Remove provider, agent and session credentials from a turn-local tool or retriever."""
    if not isinstance(config, dict):
        return None
    return {k: v for k, v in config.items() if k not in ("api_key", "user_api_key", "decoded_token")}


def _row_id(tool: Mapping) -> str | None:
    """Return the stable row id, including defaults with synthesized UUIDs."""
    value = str(tool.get("id") or "")
    return value if looks_like_uuid(value) and not tool.get("client_side") else None


def _action(tool: dict, name: str) -> dict | None:
    """Find exactly one enabled action with the requested name."""
    actions = [a for a in tool_actions(tool) if a.get("name") == name]
    if len(actions) != 1 or action_permission(actions[0]) == PERMISSION_OFF:
        return None
    if tool.get("name") == "api_tool" and tool["config"]["actions"].get(name) != actions[0]:
        return None
    return actions[0]


def _grant(row: Mapping) -> dict:
    """What in a connection's secrets names its account, leaving out the tokens a refresh rewrites.

    A refresh rewrites ``token_info`` (built-in OAuth) or ``tokens`` (MCP OAuth),
    and every write encrypts with a new salt, so neither the blob nor the tokens
    can tell a refresh from another account. Pasted credentials are the account
    itself. An MCP sign-in stores a new ``grant_id`` that refreshes keep. A
    built-in OAuth sign-in instead writes a new ``session_token`` column and
    names its account in ``account_label`` / ``user_email``.

    Args:
        row: The ``connector_sessions`` row.

    Returns:
        Values that only ever enter the keyed digest in :func:`_binding`.

    Raises:
        CredentialDecryptionError: The secrets can't be decrypted.
    """
    from docsgpt.connectors import service

    secrets = service.read_secrets(dict(row))
    return {"credentials": secrets.get("credentials"), "grant_id": secrets.get("grant_id")}


def _binding(executor: Any, tool: dict, pending: Mapping, *, implicit_mcp: dict | None = None) -> str | None:
    """Identify one approval without saving fixed arguments, account data or credential blobs.

    Include the original call and the resolved parameter sections, even when
    the card masks a fixed value. A connection can be replaced in place, or
    member mode can pick another account without the tool row changing.
    The account is bound by its identity (:func:`_grant`), so a token refresh
    keeps the approval. A Connect card deliberately has no usable account to bind yet.
    """
    action = _action(tool, pending["action_name"])
    if not action or tool.get("client_side") or (not _row_id(tool) and tool.get("id") != "wiki"):
        return None
    config = tool.get("config") or {}
    if not _row_id(tool):
        config = without_credentials(config)
    if tool["name"] == "api_tool":
        # The chosen action includes the URL, method and body encoding. Its
        # encrypted header/query values live beside the actions in config.
        config = {k: v for k, v in config.items() if k != "actions"}
    account, row, mode, pins = None, None, None, {}
    connected = tool.get("connection_id") or tool.get("credential_mode") == "member"
    if connected and not pending.get("connection_required"):
        resolved = executor._resolve_connection(tool)
        if not resolved or not resolved.available or not resolved.row:
            return None
        row, mode = resolved.row, resolved.mode
        pins = executor._connection_parameters(tool)
    elif not connected and tool["name"] == "mcp_tool" and config.get("auth_type") == "oauth":
        # Legacy MCP tools select the most recently updated account for the
        # server. A prior pause without a binding can't prove which it was.
        if executor is None:
            return None
        from docsgpt.connectors import catalog, service

        owner = tool.get("user_id") or executor.user
        with db_readonly() as conn:
            row = service._mcp_row(conn, owner, catalog.base_url(config.get("server_url")), None)
            if not row or row.get("status") != service.STATUS_CONNECTED:
                return None
            service.ensure_account_usable(conn, row)
        if implicit_mcp is not None:
            implicit_mcp[str(tool["id"])] = str(row["id"])
    if row:
        account = {
            k: row.get(k)
            for k in (
                "id",
                "user_id",
                "connected_by",
                "provider",
                "connector_key",
                "server_url",
                "auth_kind",
                "account_label",
                "account_name",
                "user_email",
                "session_token",
            )
        }
        account["mode"] = mode
        try:
            account["grant"] = _grant(row)
        except CredentialDecryptionError:
            return None
    call = {k: pending.get(k) for k in ("call_id", "name", "tool_id", "tool_name", "action_name", "arguments")}
    identity = {k: tool.get(k) for k in ("id", "name", "user_id", "connection_id", "connector_key", "credential_mode")}
    # A change from Ask to Always allow alone needn't invalidate an approval.
    operation = {k: v for k, v in action.items() if k not in ("description", "active", "require_approval")}
    arguments = resolve_arguments(action, pending["arguments"], pins)
    data = [call, identity, config, operation, account, arguments, bool(pending.get("connection_required"))]
    if tool["name"] == "api_tool":
        # A pre-binding pause cannot establish which serializer made the card.
        if executor is None:
            return None
        data.append(API_REQUEST_VERSION)
    encoded = json.dumps(data, sort_keys=True, cls=PGNativeJSONEncoder, allow_nan=False).encode()
    key = resolve_jwt_secret_key(settings.JWT_SECRET_KEY, settings.DEPLOYMENT_TYPE)
    return hmac.new(key.encode(), b"docsgpt:chat-approval:v1\0" + encoded, "sha256").hexdigest()


def snapshot(executor: Any, continuation: dict) -> tuple[dict, dict]:
    """Save references and per-call checks separately from the cards sent to clients.

    A call whose check can't be computed (its account paused or unreadable)
    is saved with no binding, so approving it is refused, while the pause and
    the round's other calls are saved as usual.

    Args:
        executor: The paused turn's tool executor.
        continuation: The agent's pending continuation.

    Returns:
        The tools to save and the pause context (workspace and per-call bindings).

    Raises:
        Exception: The run's budget ran out (:func:`is_budget_exhausted`).
    """
    tools = continuation["tools_dict"]
    saved = {}
    for key, tool in tools.items():
        if row_id := _row_id(tool):
            saved[key] = {"id": row_id, "name": tool["name"]}
        elif "config" in tool:
            saved[key] = {**tool, "config": without_credentials(tool["config"])}
        else:
            saved[key] = tool

    approvals = {}
    for call in continuation["pending_tool_calls"]:
        if call.get("pause_type") != "awaiting_approval":
            continue
        tool = tools.get(call.get("tool_id"))
        if not tool:
            continue
        try:
            approvals[call["call_id"]] = _binding(executor, tool, call)
        except Exception as exc:
            if is_budget_exhausted(exc):
                raise
            logger.warning("Could not bind a paused tool call; approving it will be refused", exc_info=True)
            approvals[call["call_id"]] = None
    team = getattr(executor, "workspace_team_id", None)
    return saved, {"workspace_team_id": team if isinstance(team, str) else None, "approvals": approvals}


def _available(executor: Any) -> dict[str, dict]:
    """The current workspace or agent tool set, including live shares, by stable id."""
    return {str(t["id"]): t for t in executor.get_tools().values() if _row_id(t)}


def restore_tools(executor: Any, saved: dict, credentials: dict) -> dict:
    """Restore only tools originally offered and still available, in their original order."""
    live = _available(executor) if any(_row_id(t) for t in saved.values()) else {}
    tools = {}
    for key, tool in saved.items():
        if row_id := _row_id(tool):
            if row_id in live and live[row_id]["name"] == tool["name"]:
                tools[key] = live[row_id]
        elif tool.get("name") == "internal_search":
            tools[key] = {**tool, "config": {**tool["config"], **credentials}}
        elif tool.get("name") == "wiki":
            tools[key] = {**tool, "config": {**tool["config"], "decoded_token": credentials["decoded_token"]}}
        else:
            tools[key] = tool
    return tools


class ChatResume:
    """Checks specific to a saved chat. Stateless and unattended runs have their own gates."""

    def __init__(self, state: dict, authorize: Callable[[], dict]) -> None:
        """Remember the stored approvals and how to reauthorize this session."""
        self.authorize = authorize
        context = state["agent_config"].get("chat_pause")
        self.approvals = context.get("approvals", {}) if context else {}
        self.pending = {
            p["call_id"]: p for p in state["pending_tool_calls"] if p.get("pause_type") == "awaiting_approval"
        }
        self.fresh: set[tuple[str, str]] = set()
        self.refused: dict[str, str] = {}
        self.implicit_mcp: dict[str, str] = {}
        if context is None:
            # Pre-upgrade pauses contain full tool rows. Without a saved
            # account identity an old connection approval cannot be verified.
            for call_id, call in self.pending.items():
                tool = state["tools_dict"].get(call.get("tool_id"))
                if tool and (
                    call.get("connection_required")
                    or (not tool.get("connection_id") and tool.get("credential_mode") != "member")
                ):
                    self.approvals[call_id] = _binding(None, tool, call)

    def refusal(self, executor: Any, tools: Mapping, call: Mapping) -> str | None:
        """Validate the actual name mapping and the call described by the original card."""
        key, action = call.get("tool_id"), call.get("action_name")
        tool = tools.get(key)
        expected = self.approvals.get(call["call_id"])
        if not tool or tool.get("client_side") or not action:
            return UNAVAILABLE
        try:
            actual = _binding(executor, tool, call, implicit_mcp=self.implicit_mcp)
        except Exception as exc:
            if is_budget_exhausted(exc):
                raise
            logger.warning("Could not verify the approved tool operation", exc_info=True)
            return UNAVAILABLE
        if (
            executor._name_to_tool.get(call["name"]) != (key, action)
            or not actual
            or not expected
            or not hmac.compare_digest(expected, actual)
        ):
            self.fresh.add((key, action))
            return CHANGED
        return None

    def recheck(
        self,
        executor: Any,
        tools: dict,
        call: Any,
        llm_class_name: str,
        key: str,
        action: str,
        arguments: dict,
    ) -> str | None:
        """Reauthorize after the last stream yield, before loading credentials or invoking the tool.

        Reuse the executor's normal tool resolution and caller policy gates.
        A call after a question or client result also needs live permissions.
        """
        approved = getattr(call, "id", None) in executor.approved_call_ids
        pending = self.pending.pop(call.id, None) if approved else None
        try:
            agent = self.authorize()
            if agent:
                executor.user_api_key = agent.get("key")
                allowed = AgentConfig.parse(agent.get("config")).api_write_allowlist
                executor.api_write_allowlist.intersection_update(allowed)
            tool = tools[key]
            if tool.get("client_side") or executor._name_to_tool.get(call.name) != (key, action):
                return UNAVAILABLE
            if row_id := _row_id(tool):
                self.implicit_mcp.pop(row_id, None)
                executor._connections.pop(row_id, None)
                executor._connection_params.pop(row_id, None)
                executor._team_readers.clear()
                current = _available(executor).get(row_id)
                if not current or current.get("name") != tool["name"] or not _action(current, action):
                    return UNAVAILABLE
                if current.get("connection_id") or current.get("credential_mode") == "member":
                    connection = executor._resolve_connection(current)
                    if not connection or not connection.available:
                        return UNAVAILABLE
                executor._loaded_tools.pop(f"{tool['name']}:{key}:{executor.user or ''}", None)
                tools[key] = current
            if approved:
                if not pending or (pending["tool_id"], pending["action_name"]) != (key, action):
                    return CHANGED
                reason = self.refusal(executor, tools, {**pending, "name": call.name, "arguments": arguments})
                if reason:
                    return reason
            gate = executor.check_pause(tools, call, llm_class_name)
            if gate and (gate["pause_type"] != "awaiting_approval" or gate.get("connection_required")):
                return UNAVAILABLE
            if gate and (not pending or pending.get("connection_required")):
                return CHANGED
            return None
        except Exception as exc:
            if is_budget_exhausted(exc):
                raise
            logger.warning("Could not revalidate a resumed chat tool call", exc_info=True)
            return UNAVAILABLE

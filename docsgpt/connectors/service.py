"""Connection lifecycle: listing, status, and what each connection provides.

A connection is one ``connector_sessions`` row: a signed-in OAuth account, an
MCP server or a set of API credentials. Sources and tools point at it through
``connection_id``. Everything the API returns about a connection goes through
:func:`serialize_connection`, which never includes credentials.
"""

from __future__ import annotations

import json
import sys
from typing import TYPE_CHECKING, Any, Iterable, Optional

from docsgpt.connectors import catalog
from docsgpt.connectors.catalog import ConnectorDefinition
from docsgpt.storage.db.repositories.connector_sessions import (
    ConnectorSessionsRepository,
    owns_connector_session,
)
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.storage.db.source_config import SourceConfig

if TYPE_CHECKING:
    from sqlalchemy import Connection

    from docsgpt.connectors.team import ConnectionAccess

STATUS_CONNECTED = "connected"
STATUS_RECONNECT = "reconnect_needed"
STATUS_DISCONNECTED = "disconnected"
STATUS_ERROR = "error"
STATUS_PENDING = "pending"
#: A team's account the person who connected it can't use now (never stored; see :func:`ensure_account_usable`).
STATUS_PAUSED = "paused"

# Worst first: a card shows the worst status among the user's accounts. A paused team account
# needs an Admin (a Reconnect, or the person back) but nobody's fresh sign-in, so it ranks below reconnect.
_STATUS_SEVERITY = {
    STATUS_RECONNECT: 5,
    STATUS_PAUSED: 4,
    STATUS_ERROR: 3,
    STATUS_DISCONNECTED: 2,
    STATUS_CONNECTED: 1,
    STATUS_PENDING: 0,
}


def _json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def has_credentials(row: dict) -> bool:
    """Whether a connection holds usable credentials (without decrypting them)."""
    if row.get("encrypted_credentials"):
        return True
    return _has_plaintext_tokens(row)


def _has_plaintext_tokens(row: dict) -> bool:
    """Legacy plaintext tokens on a row not yet converted by migration 0040."""
    token_info = _json(row.get("token_info")) or {}
    if isinstance(token_info, dict) and token_info.get("access_token"):
        return True
    session_data = _json(row.get("session_data")) or {}
    tokens = session_data.get("tokens") if isinstance(session_data, dict) else None
    return bool(isinstance(tokens, dict) and tokens.get("access_token"))


def normalize_status(row: dict) -> str:
    """Map a row's stored status onto the connection status set.

    Rows written before ``0040_connections`` use ``authorized`` for a
    finished OAuth sign-in, and MCP rows carry no status at all; both are
    read from whether the row holds credentials.
    """
    raw = (row.get("status") or "").lower()
    if raw in (STATUS_RECONNECT, STATUS_DISCONNECTED, STATUS_ERROR):
        return raw
    if raw in ("authorized", STATUS_CONNECTED, "active"):
        return STATUS_CONNECTED
    if raw == STATUS_PENDING:
        # A legacy row whose plaintext tokens landed after the pending mark.
        return STATUS_CONNECTED if _has_plaintext_tokens(row) else STATUS_PENDING
    return STATUS_CONNECTED if has_credentials(row) else STATUS_PENDING


def worst_status(statuses: Iterable[str]) -> Optional[str]:
    """The status that needs the most attention, or None for an empty list."""
    ranked = sorted(statuses, key=lambda s: _STATUS_SEVERITY.get(s, 0), reverse=True)
    return ranked[0] if ranked else None


def account_label(row: dict) -> str:
    """What identifies the account to its owner: an email, a workspace or a host."""
    return (
        row.get("account_label")
        or row.get("user_email")
        or row.get("display_name")
        or catalog.base_url(row.get("server_url")).split("://")[-1]
        or ""
    )


#: Longest name a user can give an account.
ACCOUNT_NAME_MAX = 80


def account_name(row: dict) -> str:
    """What the user calls the account, falling back to its label."""
    return (row.get("account_name") or "").strip() or account_label(row)


def rename_connection(conn, row: dict, name: str) -> dict:
    """Give an account a name (an empty one clears it).

    The name is only a name: the account is still found by its label when
    its owner signs in again.

    Args:
        conn: Open connection inside a transaction.
        row: The connection, already authorised for its owner.
        name: The new name; surrounding spaces are dropped.

    Returns:
        The connection's public shape after the change.
    """
    repo = ConnectorSessionsRepository(conn)
    repo.update(str(row["id"]), {"account_name": name.strip() or None})
    return serialize_connection(repo.get(str(row["id"])))


def with_account(name: str, account: str) -> str:
    """``Telegram · Alerts bot``: a tool's name with the account it uses."""
    return f"{name} · {account}" if account and account not in name else name


def account_tool_names(conn, tools: Iterable[dict]) -> dict[str, str]:
    """Names for tools whose owner has several accounts of the tool's service.

    With one Telegram bot a tool is just "Telegram"; with two, each tool
    still named after the service becomes "Telegram · <account>", so people
    (and the model) can tell them apart. A name the user chose is kept.

    Args:
        conn: Open database connection.
        tools: ``user_tools`` rows.

    Returns:
        Tool id to its name, only for tools whose name changes.
    """
    repo = ConnectorSessionsRepository(conn)
    connections: dict[str, dict] = {}
    for tool in tools:
        connection_id = str(tool.get("connection_id") or "")
        if connection_id and connection_id not in connections:
            row = repo.get(connection_id)
            if row is not None:
                connections[connection_id] = row
    counts: dict[tuple, int] = {}
    for owner in {row["user_id"] for row in connections.values()}:
        for row in repo.list_for_user(owner):
            if normalize_status(row) != STATUS_PENDING:
                key = (owner, catalog.connector_key_for_row(row))
                counts[key] = counts.get(key, 0) + 1
    names = {}
    for tool in tools:
        row = connections.get(str(tool.get("connection_id") or ""))
        if row is None or counts.get((row["user_id"], catalog.connector_key_for_row(row)), 0) < 2:
            continue
        name = tool.get("custom_name") or tool.get("display_name") or ""
        if name == serialize_connection(row)["name"]:
            names[str(tool["id"])] = with_account(name, account_name(row))
    return names


def _iso(value: Any) -> Optional[str]:
    return value.isoformat() if hasattr(value, "isoformat") else value


def serialize_connection(
    row: dict,
    counts: Optional[dict] = None,
    *,
    conn: Any = None,
    viewer: Optional[str] = None,
    checks: Any = None,
) -> dict:
    """Public shape of a connection. Never includes tokens or secrets.

    Args:
        row: The ``connector_sessions`` row.
        counts: ``{sources, tools}`` linked to it.
        conn: Open connection; with ``viewer``, adds who owns it and what the viewer may do.
        viewer: The person reading it.
        checks: The request's ``PayerChecks``, shared across a list.

    Returns:
        The connection's fields. With ``conn`` and ``viewer`` also ``owner``, ``team_id``,
        ``connected_by``, ``paused_for``, ``allowed_actions`` and ``can_pick``; a team account paused
        for everyone then reads ``status: paused`` (unless it holds no credentials at all).
    """
    key = catalog.connector_key_for_row(row)
    definition = catalog.get_definition(key)
    counts = counts or {}
    payload = _connection_payload(row, key, definition, counts)
    if conn is not None and viewer:
        from docsgpt.connectors.team import connection_fields

        payload.update(connection_fields(conn, row, viewer, checks=checks))
        if payload["paused_for"] and payload["status"] not in (STATUS_PENDING, STATUS_DISCONNECTED):
            payload["status"] = STATUS_PAUSED
    return payload


def _connection_payload(row: dict, key: Optional[str], definition: Any, counts: dict) -> dict:
    return {
        "id": str(row["id"]),
        "connector_key": key,
        "name": (definition.name if definition and definition.publisher != "custom" else None)
        or row.get("display_name")
        or (definition.name if definition else key),
        "display_name": row.get("display_name"),
        "icon": definition.icon if definition else "tool_mcp_tool",
        "account_label": account_label(row),
        "account_name": (row.get("account_name") or "").strip() or None,
        "auth_kind": row.get("auth_kind") or (definition.auth_kind if definition else None),
        "status": normalize_status(row),
        "server_url": row.get("server_url"),
        "last_error": row.get("last_error"),
        "created_at": _iso(row.get("created_at")),
        "updated_at": _iso(row.get("updated_at")),
        "last_used_at": _iso(row.get("last_used_at")),
        "source_count": counts.get("sources", 0),
        "tool_count": counts.get("tools", 0),
        "credential_mode": row.get("credential_mode"),
        "url_parameters": connection_url_parameters(row),
        "broken_since": broken_since(row),
        "admins_told_at": admins_told_at(row),
    }


def list_connections(conn, user_id: str, *, viewer: Optional[str] = None) -> list[dict]:
    """An owner's connections, finished sign-ins only, with resource counts.

    Args:
        conn: Open connection.
        user_id: The owner: the person, or a team's principal.
        viewer: The person reading the list (defaults to ``user_id``); each entry says what they may do.

    Returns:
        The serialized connections.
    """
    from docsgpt.connectors.team import is_team_connection
    from docsgpt.quotas.pause import PayerChecks

    repo = ConnectorSessionsRepository(conn)
    rows = [r for r in repo.list_for_user(user_id) if normalize_status(r) != STATUS_PENDING]
    counts = repo.resource_counts([str(r["id"]) for r in rows])
    checks = PayerChecks()
    # One lookup names whoever connected each team account, instead of one per row.
    checks.emails(conn, [r.get("connected_by") for r in rows if is_team_connection(r)])
    viewer = viewer or user_id
    return [
        serialize_connection(r, counts.get(str(r["id"])), conn=conn, viewer=viewer, checks=checks) for r in rows
    ]


def serialize_source(row: dict, connection_status: Optional[str] = None) -> dict:
    """A source linked to a connection, as the connection drawer lists it.

    ``kind`` is the source's behaviour (``classic``, ``wiki``, ``graphrag``):
    a source converted to a wiki doesn't sync, so the drawer offers no Sync now.
    """
    metadata = _json(row.get("metadata")) or {}
    sync_state = metadata.get("sync_state") if isinstance(metadata, dict) else None
    if connection_status in (STATUS_RECONNECT, STATUS_DISCONNECTED) and not sync_state:
        sync_state = "paused_reconnect"
    return {
        "id": str(row["id"]),
        "name": row.get("name"),
        "type": row.get("type"),
        "kind": SourceConfig.parse(_json(row.get("config"))).kind,
        "last_sync": _iso(row.get("date")),
        "sync_frequency": row.get("sync_frequency") or "never",
        "sync_state": sync_state or "active",
    }


def serialize_parameters(action: dict, account_parameters: Optional[dict] = None) -> list[dict]:
    """An action's parameters as the connection drawer shows them.

    ``fixed`` parameters are sent with ``value`` on every call and hidden
    from the model; the others are left to it. A parameter the connection
    itself sets (Telegram's default chat) is fixed with ``set_by: account``.
    """
    account_parameters = account_parameters or {}
    from docsgpt.agents.tool_pins import is_pinned, iter_parameters

    schema = action.get("parameters") if isinstance(action.get("parameters"), dict) else {}
    required = set(schema.get("required") or []) if isinstance(schema.get("required"), list) else set()
    parameters = []
    for _section, name, details in iter_parameters(action):
        fixed = is_pinned(details)
        entry = {
            "name": name,
            "description": details.get("description") or "",
            "type": details.get("type") if isinstance(details.get("type"), str) else "string",
            "required": bool(details.get("required")) or name in required,
            "fixed": fixed,
            "value": details.get("value") if fixed else None,
            "set_by": "tool" if fixed else None,
        }
        if name in account_parameters:
            entry.update(fixed=True, value=account_parameters[name], set_by="account")
        parameters.append(entry)
    return parameters


def serialize_tool(
    row: dict, account_parameters: Optional[dict] = None, display_name: Optional[str] = None,
    *, include_parameters: bool = True,
) -> dict:
    """A tool linked to a connection, with its actions, permissions and parameters.

    Args:
        row: The ``user_tools`` row.
        account_parameters: Parameters its connection sets, from
            :func:`connection_parameters`.
        display_name: The name to show instead of the stored one, from
            :func:`account_tool_names`.
        include_parameters: Include the editable parameter list for a connection manager.

    Returns:
        The tool with action summaries and, when authorized, fixed values.
    """
    from docsgpt.connectors.permissions import action_access, action_permission

    actions = []
    for action in _json(row.get("actions")) or []:
        if not isinstance(action, dict):
            continue
        access = action_access(row.get("name"), action)
        actions.append(
            {
                "name": action.get("name"),
                "description": action.get("description", ""),
                "access": access,
                "permission": action_permission(action),
                "parameters": serialize_parameters(action, account_parameters) if include_parameters else [],
                # ``{p, scorer}`` while Admin > Guardrails warns on tool descriptions.
                "injection": action.get("injection") if isinstance(action.get("injection"), dict) else None,
            }
        )
    return {
        "id": str(row["id"]),
        "name": row.get("name"),
        "display_name": display_name or row.get("custom_name") or row.get("display_name") or row.get("name"),
        "status": bool(row.get("status")),
        "credential_mode": row.get("credential_mode") or "owner",
        "actions": actions,
    }


def connection_detail(conn: Connection, row: dict, viewer: Optional[str] = None) -> dict:
    """A connection with the sources and tools it feeds.

    Args:
        conn: Open connection.
        row: The connection, already authorised for the viewer.
        viewer: The person reading it; adds the owner and permission fields (see :func:`serialize_connection`).

    Returns:
        The connection with ``sources``, ``tools`` and ``writes``. Only a manager receives the tools'
        parameters. Other readers can inspect action descriptions, warnings and permissions.
    """
    repo = ConnectorSessionsRepository(conn)
    status = normalize_status(row)
    sources = [serialize_source(s, status) for s in repo.list_sources(str(row["id"]))]
    tool_rows = repo.list_tools(str(row["id"]))
    detail = serialize_connection(row, {"sources": len(sources), "tools": len(tool_rows)}, conn=conn, viewer=viewer)
    # Sync access doesn't grant access to connection settings. Avoid decrypting
    # account-set parameters at all when returning the read-only summary.
    can_manage = "manage" in detail.get("allowed_actions", ())
    account_parameters = connection_parameters(row) if can_manage and status == STATUS_CONNECTED else {}
    names = account_tool_names(conn, tool_rows)
    detail["sources"] = sources
    detail["tools"] = []
    for tool in tool_rows:
        item = serialize_tool(tool, account_parameters, names.get(str(tool["id"])), include_parameters=can_manage)
        if can_manage and tool.get("name") == "mcp_tool":
            # The account stores only the origin. Reconnect needs the tool's
            # actual endpoint and chosen transport, never its secret headers.
            config = _json(tool.get("config")) or {}
            item["mcp_config"] = {
                key: config[key]
                for key in ("server_url", "transport_type", "auth_type", "timeout", "oauth_scopes", "api_key_header")
                if key in config
            }
        detail["tools"].append(item)
    detail["writes"] = builtin_writes(catalog.get_definition(detail["connector_key"]), tool_rows)
    return detail


def _card_state(definition: ConnectorDefinition, available: bool, disabled: bool, status: Optional[str]) -> str:
    if disabled:
        return "disabled"
    if status in (STATUS_RECONNECT, STATUS_ERROR):
        return "reconnect"
    if status == STATUS_PAUSED:
        return "paused"
    if status == STATUS_CONNECTED:
        return "connected"
    if not available:
        return "needs_setup"
    if definition.publisher == "custom":
        return "custom"
    return "available"


def catalog_for_user(
    conn, user_id: str, *, is_admin: bool, policies: Optional[dict] = None, viewer: Optional[str] = None,
) -> list[dict]:
    """Catalog entries with availability and a summary of one owner's connections.

    Args:
        conn: Open database connection.
        user_id: Whose connections the cards summarise: the caller, or a team's principal.
        is_admin: Admins see the names of missing server settings; everyone
            else only learns that setup is needed.
        policies: ``connector_key`` to policy row, when admin policies exist.
        viewer: The caller, when ``user_id`` is a team's principal (a paused team account shows as paused).

    Returns:
        One entry per connector; ``state`` is ``disabled``, ``reconnect``, ``paused``, ``connected``,
        ``needs_setup``, ``custom`` or ``available``.
    """
    if policies is None:
        policies = load_policies(conn)
    by_key: dict[str, list[str]] = {}
    for connection in list_connections(conn, user_id, viewer=viewer):
        by_key.setdefault(connection["connector_key"], []).append(connection["status"])

    entries = []
    for definition in catalog.all_definitions():
        policy = policies.get(definition.key) or {}
        disabled = not connector_is_enabled(policies, definition.key)
        missing = definition.missing_settings
        available = not missing and not disabled
        statuses = by_key.get(definition.key, [])
        if not available and not statuses:
            # Members only see what they can use, plus what they connected
            # before an admin turned it off (to manage or remove it).
            continue
        status = worst_status(statuses)
        entries.append(
            {
                **definition.to_dict(),
                "available": available,
                "disabled": disabled,
                "needs_setup": bool(missing),
                "missing_settings": missing if is_admin else [],
                "connected_count": sum(1 for s in statuses if s == STATUS_CONNECTED),
                "connection_count": len(statuses),
                "status": status,
                "state": _card_state(definition, available, disabled, status),
                "credential_policy": policy.get("credential_mode") or "choose",
                "writes_allowed": writes_allowed(policies, definition.key),
            }
        )
    return entries


def disconnect(conn, row: dict) -> dict:
    """Forget a connection's credentials but keep the row and what it feeds.

    Revokes the grant at the provider where that is supported (Google),
    unless another connection to the same account still holds it; a failed
    revocation never blocks forgetting the tokens here. Sources keep
    their indexed content and pause syncing; tools stop working until the
    account is reconnected. An MCP server's client registration is kept so
    reconnecting skips dynamic client registration.

    Args:
        conn: Open database connection inside a transaction.
        row: The connection row, already authorised for the caller.

    Returns:
        The connection's public shape after the change.
    """
    from sqlalchemy import text

    from docsgpt.security.encryption import CredentialDecryptionError

    try:
        secrets = read_secrets(row)
    except CredentialDecryptionError:
        secrets = {}
    _revoke_unless_shared(conn, row, secrets)
    _forget_mcp_clients(row)
    kept = {"client_info": secrets["client_info"]} if secrets.get("client_info") else {}
    write_secrets(
        conn, row, kept, status=STATUS_DISCONNECTED, session_token=None, last_error=None,
    )
    conn.execute(
        text(
            "UPDATE sources SET metadata = metadata || '{\"sync_state\": \"paused_reconnect\"}'::jsonb "
            "WHERE connection_id = CAST(:id AS uuid)"
        ),
        {"id": str(row["id"])},
    )
    return serialize_connection(ConnectorSessionsRepository(conn).get(str(row["id"])))


def grant_held_elsewhere(conn, row: dict) -> bool:
    """Whether another connection still holds credentials for the same account of the same service.

    Google revokes a person's whole grant to the app (every connection signs in through the one
    client the server is set up with), so revoking for one of their connections, a team's say,
    would sign out their personal one too, and the reverse.

    Args:
        conn: Open connection.
        row: The connection whose credentials are being forgotten.

    Returns:
        True while another row with the same provider and account holds credentials.
    """
    from sqlalchemy import text

    label = account_label(row)
    if not label or not row.get("provider"):
        return False
    return conn.execute(
        text(
            "SELECT 1 FROM connector_sessions WHERE provider = :provider AND id <> CAST(:id AS uuid) "
            "AND COALESCE(account_label, user_email) = :label "
            "AND (encrypted_credentials IS NOT NULL OR token_info IS NOT NULL) LIMIT 1"
        ),
        {"provider": row["provider"], "id": str(row["id"]), "label": label},
    ).first() is not None


def _revoke_unless_shared(conn, row: dict, secrets: dict) -> None:
    """Revoke the grant at the provider unless another connection still uses it.

    See :func:`grant_held_elsewhere`; the local credentials are forgotten by the caller either way.
    """
    if not grant_held_elsewhere(conn, row):
        revoke_at_provider(row, secrets)


def revoke_at_provider(row: dict, secrets: dict) -> bool:
    """Best-effort revocation of an OAuth grant. Returns whether it succeeded.

    Only Google offers a public revocation endpoint for these apps; Microsoft
    and Atlassian tokens are simply forgotten locally.
    """
    import logging

    import requests

    token_info = secrets.get("token_info") or {}
    token = token_info.get("refresh_token") or token_info.get("access_token")
    if row.get("provider") != "google_drive" or not token:
        return False
    try:
        response = requests.post(
            "https://oauth2.googleapis.com/revoke",
            data={"token": token},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=10,
        )
        return response.status_code == 200
    except requests.RequestException as exc:
        logging.getLogger(__name__).warning("Google token revocation failed: %s", type(exc).__name__)
        return False


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------
#
# A connection's secrets are one dict, encrypted as a whole into
# ``encrypted_credentials``:
#
#   token_info   OAuth tokens of an ingest provider (Drive, SharePoint, Confluence)
#   tokens       MCP OAuth tokens
#   client_info  MCP dynamic client registration (client_id / client_secret)
#   credentials  API keys and other pasted secrets, by credential field key
#
# This module is the only caller of encrypt_json / decrypt_json for
# connections, and get_valid_token_info the only reader of OAuth tokens.

DECRYPT_ERROR = "Stored credentials could not be decrypted. Reconnect to continue."
_SECRET_SESSION_KEYS = ("tokens", "client_info")


class ConnectionUnavailable(ValueError):
    """A connection cannot be used until its owner reconnects it.

    Attributes:
        connection_id: The connection, when known.
        status: ``reconnect_needed``, ``disconnected``, ``missing`` or ``paused``.
        paused_for: For ``paused``: why, as ``Pause.payload()``; else None.
    """

    def __init__(
        self,
        message: str,
        *,
        connection_id: Optional[str] = None,
        status: str = STATUS_RECONNECT,
        paused_for: Optional[dict] = None,
    ):
        super().__init__(message)
        self.connection_id = connection_id
        self.status = status
        self.paused_for = paused_for


class TransientConnectionError(Exception):
    """The provider failed in a way worth retrying (5xx, rate limit, network)."""


class EncryptionKeyNotConfigured(Exception):
    """New credentials are refused while a multi-user install uses the public default key."""


def ensure_can_store_credentials() -> None:
    """Refuse to store new credentials under the public default encryption key.

    Only multi-user installs (any ``AUTH_TYPE``) are refused; a single-user
    local install keeps working and logs a warning at startup instead.

    Raises:
        EncryptionKeyNotConfigured: When the key is the default and auth is on.
    """
    from docsgpt.core.settings import settings
    from docsgpt.security.encryption import is_default_encryption_key

    if settings.AUTH_TYPE and is_default_encryption_key():
        raise EncryptionKeyNotConfigured("Set ENCRYPTION_SECRET_KEY before connecting services.")


def read_secrets(row: dict) -> dict:
    """Decrypt a connection's secrets.

    Rows not yet converted by migration 0040 (or written by an older process
    during a rolling deploy) still carry plaintext ``token_info`` and
    ``session_data`` tokens; those are read as they are.

    Raises:
        CredentialDecryptionError: The envelope cannot be decrypted.
    """
    from docsgpt.security.encryption import decrypt_json

    blob = row.get("encrypted_credentials")
    if blob:
        return decrypt_json(blob, row["user_id"])
    secrets: dict = {}
    token_info = _json(row.get("token_info"))
    if isinstance(token_info, dict) and token_info:
        secrets["token_info"] = token_info
    session_data = _json(row.get("session_data")) or {}
    if isinstance(session_data, dict):
        for key in _SECRET_SESSION_KEYS:
            if key in session_data:
                secrets[key] = session_data[key]
    return secrets


def _has_refresh(secrets: dict) -> bool:
    token_info = secrets.get("token_info") or {}
    tokens = secrets.get("tokens") or {}
    return bool(
        (isinstance(token_info, dict) and token_info.get("refresh_token"))
        or (isinstance(tokens, dict) and tokens.get("refresh_token"))
    )


def write_secrets(conn, row: dict, secrets: dict, **fields: Any) -> None:
    """Replace a connection's secrets and clear every plaintext copy.

    Writing ``status=connected`` (a reconnect, or a refresh that worked) also drops
    ``session_data.reconnect``: the next break gets its own ``since``, and its Admins are not shown as told.

    Args:
        conn: Open connection inside a transaction.
        row: The connection row (only ``id``, ``user_id`` and ``session_data``
            are read).
        secrets: The complete secrets dict; empty clears the credentials.
        **fields: Other columns to update in the same statement.
    """
    from docsgpt.security.encryption import encrypt_json

    dropped = _SECRET_SESSION_KEYS + (("reconnect",) if fields.get("status") == STATUS_CONNECTED else ())
    session_data = _json(row.get("session_data")) or {}
    if isinstance(session_data, dict):
        session_data = {k: v for k, v in session_data.items() if k not in dropped}
    else:
        session_data = {}
    update = {
        "encrypted_credentials": encrypt_json(secrets, row["user_id"]) if secrets else None,
        "has_refresh_token": _has_refresh(secrets),
        "token_info": None,
        "session_data": session_data,
        **fields,
    }
    token_info = secrets.get("token_info")
    if isinstance(token_info, dict) and token_info.get("scopes") and "scopes" not in fields:
        scopes = token_info["scopes"]
        update["scopes"] = scopes.split() if isinstance(scopes, str) else list(scopes)
    ConnectorSessionsRepository(conn).update(str(row["id"]), update)


PAUSED_ERROR = "This team account is paused: the person who connected it can't use it now. An Admin can reconnect it."


def ensure_account_usable(conn, row: dict) -> None:
    """Refuse a team's account while the person who connected it can't use it.

    A team's connection runs on the account of the person who connected it.
    While they are deactivated, out of the team or below Admin, or nobody is
    recorded, the account is not used at all: no token refresh, no
    credentials, no MCP tokens. The connection is not flagged for reconnect
    (the grant may be fine); the pause lifts by itself when they are back,
    or another Admin reconnects it. A personal connection always passes.

    Args:
        conn: Open connection, or None to open a read-only one when needed.
        row: The ``connector_sessions`` row.

    Raises:
        ConnectionUnavailable: ``status="paused"``, with ``paused_for``.
    """
    from docsgpt.workspaces.principal import is_principal_id

    if not row or not is_principal_id(row.get("user_id")):
        return
    from docsgpt.quotas.pause import connection_pause

    if conn is None:
        with db_readonly() as own:
            pause = connection_pause(own, row)
    else:
        pause = connection_pause(conn, row)
    if pause is not None:
        raise ConnectionUnavailable(
            PAUSED_ERROR, connection_id=str(row.get("id")), status=STATUS_PAUSED, paused_for=pause.payload(),
        )


def credential_hint(credentials: dict) -> str:
    """``…abcd``: the last four characters of the first long secret, never more."""
    for value in credentials.values():
        if isinstance(value, str) and len(value) >= 8:
            return "…" + value[-4:]
    return "…"


def mark_reconnect_needed(connection_id: str, error: str) -> None:
    """Flag a connection whose credentials stopped working and tell its owner.

    Pauses syncing on every source the connection feeds (no retry storm) and
    publishes a ``connection.reconnect_needed`` user event, which the
    frontend shows as a toast with a Reconnect action. Runs in its own
    transaction so it sticks even when the caller's transaction rolls back.
    """
    from sqlalchemy import text

    with db_session() as conn:
        repo = ConnectorSessionsRepository(conn)
        row = repo.get(connection_id)
        if row is None:
            return
        already = normalize_status(row) == STATUS_RECONNECT
        # An ``error`` row was broken already: its break keeps its time, read before the update moves it.
        since = broken_since(row)
        counts = repo.resource_counts([connection_id]).get(str(connection_id), {})
        repo.update(connection_id, {"status": STATUS_RECONNECT, "last_error": error[:500]})
        if not already:
            # When it broke (Activity's "since 02:14"); a tell of the Admins today is kept.
            conn.execute(
                text(
                    "UPDATE connector_sessions SET session_data = COALESCE(session_data, '{}'::jsonb) "
                    "|| jsonb_build_object('reconnect', COALESCE(session_data -> 'reconnect', '{}'::jsonb) "
                    "|| jsonb_build_object('since', COALESCE(to_jsonb(CAST(:since AS text)), to_jsonb(now())))) "
                    "WHERE id = CAST(:id AS uuid)"
                ),
                {"id": connection_id, "since": since},
            )
        conn.execute(
            text(
                "UPDATE sources SET metadata = metadata || '{\"sync_state\": \"paused_reconnect\"}'::jsonb "
                "WHERE connection_id = CAST(:id AS uuid)"
            ),
            {"id": connection_id},
        )
    if not already:
        publish_reconnect_notice(row, counts)


def publish_reconnect_notice(row: dict, counts: dict, *, requested_by: Optional[str] = None) -> None:
    """Publish ``connection.reconnect_needed`` to whoever can reconnect the connection.

    A person's connection tells that person; a team's (owned by its principal) tells the team's owner and
    Admins (``ADMIN_NOTICE_KINDS``). Sent when the connection first breaks, and again when a member tells
    the Admins (:func:`tell_admins`).

    Args:
        row: The connection row.
        counts: ``{sources, tools}`` linked to it.
        requested_by: The member who asked the Admins to reconnect it, if any.
    """
    from docsgpt.events.publisher import publish_user_event

    connection_id = str(row["id"])
    payload = {
        "connection_id": connection_id,
        "connector_key": catalog.connector_key_for_row(row),
        "name": serialize_connection(row)["name"],
        "source_count": counts.get("sources", 0),
        "tool_count": counts.get("tools", 0),
    }
    if requested_by:
        payload["requested_by"] = requested_by
    publish_user_event(
        row["user_id"], "connection.reconnect_needed", payload, scope={"kind": "connection", "id": connection_id},
    )


#: How long one member's "Tell the Admins" holds for a connection, for every member.
ADMINS_TOLD_INTERVAL_HOURS = 24


def _reconnect_marker(row: dict) -> dict:
    """``session_data.reconnect``: ``since`` (when it broke) and ``admins_told_at``; empty when unset."""
    session_data = _json(row.get("session_data")) or {}
    marker = session_data.get("reconnect") if isinstance(session_data, dict) else None
    return marker if isinstance(marker, dict) else {}


def _is_broken(row: dict) -> bool:
    return normalize_status(row) in (STATUS_RECONNECT, STATUS_ERROR)


def broken_since(row: dict) -> Optional[str]:
    """When a connection that needs signing in again broke; None while it works.

    Args:
        row: The connection row.

    Returns:
        ISO time of the break (stamped by :func:`mark_reconnect_needed`); a row flagged before the stamp
        existed falls back to its last change.
    """
    if not _is_broken(row):
        return None
    since = _reconnect_marker(row).get("since")
    return since if isinstance(since, str) and since else _iso(row.get("updated_at"))


def admins_told_at(row: dict) -> Optional[str]:
    """When a member last told a broken team connection's Admins, while that still holds.

    Args:
        row: The connection row.

    Returns:
        The ISO time, or None: not a team's, working, never told, or told over a day ago (they may be
        told again).
    """
    from datetime import datetime, timedelta, timezone

    from docsgpt.workspaces.principal import is_principal_id

    if not is_principal_id(row.get("user_id")) or not _is_broken(row):
        return None
    told = _reconnect_marker(row).get("admins_told_at")
    if not isinstance(told, str) or not told:
        return None
    try:
        when = datetime.fromisoformat(told)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) - when >= timedelta(hours=ADMINS_TOLD_INTERVAL_HOURS):
        return None
    return told


def admins_told_until(told_at: Optional[str]) -> Optional[str]:
    """When a tell holds until: after it, the Admins may be told again.

    Args:
        told_at: When they were told (:func:`admins_told_at`, :func:`tell_admins`), or None.

    Returns:
        The ISO time :data:`ADMINS_TOLD_INTERVAL_HOURS` after it, or None with no (readable) time.
    """
    from datetime import datetime, timedelta, timezone

    if not told_at:
        return None
    try:
        when = datetime.fromisoformat(told_at)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (when + timedelta(hours=ADMINS_TOLD_INTERVAL_HOURS)).isoformat()


def tell_admins(conn, row: dict, user_id: str) -> tuple[bool, Optional[str]]:
    """Record that a member told a broken team connection's Admins, at most once a day per connection.

    The check and the write are one statement, so two members telling at once record (and send) one.
    It also checks the connection is still broken: a reconnect or token refresh that doesn't take the
    row lock may have fixed it since the caller read ``row``, and then there is nothing to tell.
    The caller publishes the notice (:func:`publish_reconnect_notice`) once its transaction commits.

    Args:
        conn: Open connection inside a transaction.
        row: The team's connection, already authorised for ``user_id`` and broken.
        user_id: The member telling them.

    Returns:
        ``(told, told_at)``: True with the new time when this call told them; False with the earlier
        time when they were already told within the day, or with None when it works again.
    """
    from sqlalchemy import text

    result = conn.execute(
        text(
            "UPDATE connector_sessions SET session_data = COALESCE(session_data, '{}'::jsonb) "
            "|| jsonb_build_object('reconnect', COALESCE(session_data -> 'reconnect', '{}'::jsonb) "
            "|| jsonb_build_object('admins_told_at', now(), 'admins_told_by', CAST(:user AS text))) "
            "WHERE id = CAST(:id AS uuid) AND lower(status) IN (:reconnect, :error) AND NOT COALESCE("
            "  (session_data #>> '{reconnect,admins_told_at}')::timestamptz "
            "    > now() - make_interval(hours => :hours), false) "
            "RETURNING session_data #>> '{reconnect,admins_told_at}' AS told_at"
        ),
        {
            "id": str(row["id"]), "user": user_id, "hours": ADMINS_TOLD_INTERVAL_HOURS,
            "reconnect": STATUS_RECONNECT, "error": STATUS_ERROR,
        },
    ).fetchone()
    if result is not None:
        return True, result.told_at
    current = ConnectorSessionsRepository(conn).get(str(row["id"])) or row
    if not _is_broken(current):
        return False, None
    return False, _reconnect_marker(current).get("admins_told_at")


def resume_sources(conn, connection_id: str) -> None:
    """Lift the reconnect pause from a connection's sources."""
    from sqlalchemy import text

    conn.execute(
        text(
            "UPDATE sources SET metadata = metadata - 'sync_state' "
            "WHERE connection_id = CAST(:id AS uuid) AND metadata ? 'sync_state'"
        ),
        {"id": connection_id},
    )


def load_secrets(row: dict) -> Optional[dict]:
    """Decrypt a row's secrets; on failure flag it for reconnect and return None."""
    from docsgpt.security.encryption import CredentialDecryptionError

    try:
        return read_secrets(row)
    except CredentialDecryptionError:
        mark_reconnect_needed(str(row["id"]), DECRYPT_ERROR)
        return None


def _is_auth_failure(exc: BaseException) -> bool:
    """Whether a refresh failure means the grant is gone (vs. a retryable blip)."""
    import requests

    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(exc, requests.exceptions.HTTPError) and status is not None:
        return status in (400, 401, 403)
    if isinstance(exc, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)):
        return False
    message = str(exc).lower()
    if any(word in message for word in ("timed out", "temporarily", "rate limit", "503", "502", "504")):
        return False
    try:
        from google.auth.exceptions import RefreshError, TransportError

        if isinstance(exc, TransportError):
            return False
        if isinstance(exc, RefreshError):
            return True
    except ImportError:  # pragma: no cover - google libs are core deps
        pass
    return True


def connection_id_for_session_token(session_token: Optional[str]) -> str:
    """The connection behind a legacy browser session token.

    Raises:
        ConnectionUnavailable: No connection holds that token.
    """
    from docsgpt.parser.connectors._auth_utils import session_token_fingerprint
    row = None
    if session_token:
        with db_readonly() as conn:
            row = ConnectorSessionsRepository(conn).get_by_session_token(session_token)
    if row is None:
        raise ConnectionUnavailable(
            f"Invalid session token ({session_token_fingerprint(session_token or '')})", status="missing",
        )
    return str(row["id"])


def get_valid_token_info(connection_id: str, *, rejected_access_token: Optional[str] = None) -> dict:
    """An unexpired OAuth ``token_info`` for an ingest connection.

    Holds a row lock (``SELECT ... FOR UPDATE``) while it checks expiry and
    refreshes, and writes the rotated refresh token back in the same
    transaction, so two workers refreshing a rotating token (Microsoft,
    Atlassian) never spend the same one twice: the second waits and then
    reads the first one's fresh token.

    Args:
        connection_id: The connection to use.
        rejected_access_token: An access token the provider just answered
            with 401. The token is refreshed when it is still the stored one;
            when another worker already replaced it, the new one is returned.

    Returns:
        The decrypted token info, refreshed if it was about to expire.

    Raises:
        ConnectionUnavailable: The connection is missing, disconnected, a
            paused team account (:func:`ensure_account_usable`), cannot be
            decrypted, or its grant was revoked (it is then flagged
            ``reconnect_needed``).
        TransientConnectionError: The provider failed in a retryable way.
    """
    from docsgpt.parser.connectors.connector_creator import ConnectorCreator
    from docsgpt.security.encryption import CredentialDecryptionError
    failure: Optional[str] = None
    transient: Optional[BaseException] = None
    token_info: Optional[dict] = None
    with db_session() as conn:
        repo = ConnectorSessionsRepository(conn)
        row = repo.get_for_update(connection_id)
        if row is None:
            raise ConnectionUnavailable("Connection not found", connection_id=connection_id, status="missing")
        # Before any refresh, and never flagged for reconnect: the grant itself may be fine.
        ensure_account_usable(conn, row)
        status = normalize_status(row)
        if status == STATUS_DISCONNECTED:
            raise ConnectionUnavailable(
                "Connection is disconnected", connection_id=connection_id, status=STATUS_DISCONNECTED
            )
        try:
            secrets = read_secrets(row)
        except CredentialDecryptionError:
            secrets, failure = {}, DECRYPT_ERROR
        token_info = secrets.get("token_info") if not failure else None
        if not failure and not token_info:
            failure = "No stored sign-in for this connection. Reconnect to continue."
        if not failure:
            auth = ConnectorCreator.create_auth(row["provider"])
            rejected = bool(rejected_access_token) and token_info.get("access_token") == rejected_access_token
            if rejected or auth.is_token_expired(token_info):
                refresh_token = token_info.get("refresh_token")
                if not refresh_token:
                    failure = "The sign-in expired and cannot be renewed. Reconnect to continue."
                else:
                    try:
                        refreshed = auth.refresh_access_token(refresh_token)
                    except Exception as exc:  # classified below
                        if _is_auth_failure(exc):
                            failure = f"The provider rejected the stored sign-in: {type(exc).__name__}"
                        else:
                            transient = exc
                    else:
                        merged = {**token_info, **{k: v for k, v in refreshed.items() if v is not None}}
                        token_info = auth.sanitize_token_info(merged)
                        write_secrets(
                            conn, row, {**secrets, "token_info": token_info},
                            status=STATUS_CONNECTED, last_error=None,
                        )
        if not failure and transient is None:
            repo.update(connection_id, {"last_used_at": _now()})
    if failure:
        mark_reconnect_needed(connection_id, failure)
        raise ConnectionUnavailable(failure, connection_id=connection_id)
    if transient is not None:
        raise TransientConnectionError(str(transient)) from transient
    return token_info


def _now():
    import datetime

    return datetime.datetime.now(datetime.timezone.utc)


def get_credentials(row: dict) -> dict:
    """The pasted credentials (API keys) of an ``api_key`` connection.

    Raises:
        ConnectionUnavailable: Disconnected, flagged, a paused team account, or undecryptable.
    """
    ensure_account_usable(None, row)
    return _pasted_credentials(row)


def _pasted_credentials(row: dict) -> dict:
    """:func:`get_credentials` once the account is known to be usable.

    Raises:
        ConnectionUnavailable: Disconnected, flagged, or undecryptable.
    """
    status = normalize_status(row)
    if status in (STATUS_DISCONNECTED, STATUS_RECONNECT):
        raise ConnectionUnavailable(f"Connection is {status}", connection_id=str(row["id"]), status=status)
    secrets = load_secrets(row)
    if secrets is None:
        raise ConnectionUnavailable(DECRYPT_ERROR, connection_id=str(row["id"]))
    return dict(secrets.get("credentials") or {})


def access_credentials(row: dict) -> dict:
    """What a loader or tool authenticates with through this connection.

    Pasted credentials for an ``api_key`` connection. An OAuth connection
    whose token a loader or tool sends itself (GitHub's App sign-in) gives
    its current access token as ``access_token``, refreshed first when it
    has expired.

    Raises:
        ConnectionUnavailable: Disconnected, flagged, a paused team account,
            undecryptable, or the refresh was refused (the connection is then flagged).
        TransientConnectionError: The provider failed in a retryable way.
    """
    ensure_account_usable(None, row)
    if (row.get("auth_kind") or "") == "oauth":
        status = normalize_status(row)
        if status in (STATUS_DISCONNECTED, STATUS_RECONNECT):
            raise ConnectionUnavailable(f"Connection is {status}", connection_id=str(row["id"]), status=status)
        return {"access_token": get_valid_token_info(str(row["id"])).get("access_token")}
    # The account was just checked: get_credentials would check it again.
    return _pasted_credentials(row)


def connection_parameters(row: Optional[dict]) -> dict:
    """Tool parameters a connection sets, from its credential fields.

    Only fields the catalog marks with ``parameter`` count (Telegram's
    default chat); an empty value sets nothing. A connection that cannot be
    read sets nothing either: the call then fails on its credentials.

    Args:
        row: The connection row, or None.

    Returns:
        Parameter name to value.
    """
    if row is None:
        return {}
    fields = catalog.parameter_fields(catalog.connector_key_for_row(row))
    if not fields:
        return {}
    try:
        credentials = get_credentials(row)
    except ConnectionUnavailable:
        return {}
    return {
        f.parameter: credentials[f.key]
        for f in fields
        if credentials.get(f.key) not in (None, "")
    }


def _api_key_account(
    repo: ConnectorSessionsRepository,
    user_id: str,
    connector_key: str,
    server_url: Optional[str],
    label: str,
    credentials: dict,
) -> tuple[Optional[dict], str]:
    """The connection holding exactly ``credentials``, or a free label for a new one.

    A label (a hint of the key, or what the user typed) is not an identity:
    two different keys can share it. A row under the label is reused only
    when it holds the same credentials; otherwise the label gets a
    ``(2)``, ``(3)`` suffix until it names a matching row or no row.

    Returns:
        ``(row, label)``: the row to reuse (None to create one) and its label.
    """
    from docsgpt.security.encryption import CredentialDecryptionError

    candidate, suffix = label, 1
    while True:
        existing = repo.find_account(user_id, connector_key, server_url=server_url, account_label=candidate)
        if existing is None:
            return None, candidate
        try:
            if (read_secrets(existing).get("credentials") or {}) == credentials:
                return existing, candidate
        except CredentialDecryptionError:
            pass
        suffix += 1
        candidate = f"{label} ({suffix})"


class MissingCredentials(ValueError):
    """Pasted credentials leave a required field empty."""


def api_key_credentials(definition, credentials: dict) -> dict:
    """The pasted credentials a connection stores: every required field, only known fields, no blanks.

    Args:
        definition: The catalog entry, or None for a connector the catalog no longer knows.
        credentials: Field key to value, as the user entered them.

    Returns:
        The credentials to store.

    Raises:
        MissingCredentials: A required credential field is missing (a ``ValueError``).
    """
    fields = {f.key: f for f in definition.credential_fields} if definition is not None else {}
    if not fields:
        return {k: v for k, v in credentials.items() if v not in (None, "")}
    missing = [f.label for f in fields.values() if f.required and not str(credentials.get(f.key) or "").strip()]
    if missing:
        raise MissingCredentials(f"Missing credentials: {', '.join(missing)}")
    return {k: v for k, v in credentials.items() if k in fields and v not in (None, "")}


def replacement_api_key_label(conn, row: dict, definition, credentials: dict, label: Optional[str] = None) -> str:
    """The label of a connection whose pasted key is replaced by another person's.

    The old label names the old account, so it is derived again from the new key, the way a new
    connection's is. Another of the owner's connections may hold the same hint with another key: the
    label then takes a ``(2)``, ``(3)`` suffix.

    Args:
        conn: Open connection.
        row: The connection being reconnected.
        definition: Its catalog entry, or None.
        credentials: The new credentials, as :func:`api_key_credentials` returns them.
        label: What the account is called when the caller knows (a GitHub login); else a hint of the key.

    Returns:
        A label no other of the owner's connections for that service uses.

    Raises:
        AccountAlreadyConnected: Another of the owner's connections already holds exactly these credentials.
    """
    from docsgpt.security.encryption import CredentialDecryptionError

    fields = {f.key: f for f in definition.credential_fields} if definition is not None else {}
    secret_values = {k: v for k, v in credentials.items() if (fields[k].secret if k in fields else True)}
    base = label or credential_hint(secret_values or credentials)
    repo = ConnectorSessionsRepository(conn)
    candidate, suffix = base, 1
    while True:
        other = repo.find_account(
            row["user_id"], row["provider"], server_url=row.get("server_url"), account_label=candidate,
        )
        if other is None or str(other["id"]) == str(row["id"]):
            return candidate
        try:
            if (read_secrets(other).get("credentials") or {}) == credentials:
                raise AccountAlreadyConnected(str(other["id"]))
        except CredentialDecryptionError:
            pass
        suffix += 1
        candidate = f"{base} ({suffix})"


class ReplacementNeedsAccountName(Exception):
    """The locked connection says a reconnect replaces the account, and the new account's name wasn't looked up.

    Only for connectors whose account is named by asking the provider (GitHub); the caller looks it up
    outside the row lock and calls :func:`reconnect_api_key` again with ``label``.
    """


def reconnect_api_key(
    conn,
    connection_id: str,
    user: str,
    definition,
    credentials: dict,
    *,
    label: Optional[str] = None,
    names_account: bool = False,
) -> tuple[dict, ConnectionAccess, bool]:
    """Store a pasted key on a connection, deciding everything from the row it locks.

    Who may reconnect, whether the key replaces the account or patches it, which fields it must fill and
    who is recorded as connecting it are all read from the row under ``FOR UPDATE``, so another Admin's
    reconnect landing first can't have its account patched under someone else's name.

    On a team's connection an Admin other than whoever connected it (or any Admin while the account is
    paused) replaces the account: every required field, nothing of the old credentials, a label derived
    from the new key. Otherwise the non-empty fields given overwrite the stored ones.

    Args:
        conn: Open connection inside a transaction; the row stays locked until it ends.
        connection_id: The connection.
        user: The person reconnecting.
        definition: The connector's catalog entry, or None.
        credentials: Field key to value, as entered.
        label: The new account's name, when the caller looked it up (a GitHub login).
        names_account: The connector names a replaced account by ``label`` only; refuse to replace without it.

    Returns:
        ``(previous, access, replaced)``: the row as locked before the write, the caller's
        ``ConnectionAccess`` from it, and whether the account was replaced.

    Raises:
        ConnectionDenied: The caller may not manage the connection (re-checked under the lock).
        MissingCredentials: A replacement misses a required field.
        ReplacementNeedsAccountName: A replacement for a connector that ``names_account`` without ``label``.
        AccountAlreadyConnected: Another of the owner's connections already holds exactly these credentials.
    """
    from docsgpt.connectors.team import authorize_connection
    from docsgpt.quotas.pause import connection_pause
    from docsgpt.security.encryption import CredentialDecryptionError

    access = authorize_connection(conn, connection_id, user, "manage", for_update=True)
    locked = dict(access.row)
    # A paused account is not theirs to patch: a key pasted now takes it over whole.
    replace = access.is_team and (user != access.connected_by or connection_pause(conn, locked) is not None)
    if replace:
        # Another person's key replaces the account: nothing of the old one may stay, so every field is
        # theirs and the label names their account.
        credentials = api_key_credentials(definition, credentials)
        if names_account and not label:
            raise ReplacementNeedsAccountName()
        secrets = {"credentials": credentials}
        fields = {"account_label": replacement_api_key_label(conn, locked, definition, credentials, label)}
    else:
        # read_secrets, not load_secrets: flagging an unreadable row would write it from a second
        # transaction while this one holds its lock. The new credentials replace it anyway.
        try:
            stored = read_secrets(locked)
        except CredentialDecryptionError:
            stored = {}
        # Whoever connected it may change one field and keep the others.
        merged = {**(stored.get("credentials") or {}), **{k: v for k, v in credentials.items() if v}}
        secrets = {**stored, "credentials": merged}
        fields = {}
    if access.is_team:
        # A team's account is whoever pasted the key that works now.
        fields["connected_by"] = user
    write_secrets(conn, locked, secrets, status=STATUS_CONNECTED, last_error=None, **fields)
    resume_sources(conn, str(locked["id"]))
    return locked, access, replace


def create_api_key_connection(
    conn,
    user_id: str,
    definition,
    credentials: dict,
    *,
    label: Optional[str] = None,
    server_url: Optional[str] = None,
    display_name: Optional[str] = None,
    connected_by: Optional[str] = None,
    separate: bool = False,
) -> tuple[dict, bool]:
    """Store a connection for pasted credentials, or reuse the matching one.

    The same credentials for the same service map to one connection
    ("enter secrets once"): adding a second tool or bucket reuses it.

    Args:
        conn: Open connection inside a transaction.
        user_id: The owner: the person, or a team's principal (the caller
            checked the person may connect for that team).
        definition: The catalog entry (``api_key`` or ``custom_mcp``).
        credentials: Field key to value, as the user entered them.
        label: What the account is called; defaults to a hint of the key.
        server_url: Base URL, for custom MCP servers.
        display_name: Name shown for custom connectors.
        connected_by: The person connecting a team's account; None for a
            personal one. A reused team row keeps who connected it (the same
            key changes nothing about whose it is), unless it names nobody.
        separate: Create a distinct account when adding another personal MCP
            configuration, even when the credentials match.

    Returns:
        ``(row, created)``.

    Raises:
        ConnectorDisabled: An admin turned the connector off. Checked first,
            so callers that fall back to a legacy path on the other errors
            never do so for a disabled connector. A custom MCP server at a
            preset's address is that preset (see
            :func:`catalog.connector_key_for_row`), so its switch applies.
        ValueError: A required credential field is missing.
        EncryptionKeyNotConfigured: See :func:`ensure_can_store_credentials`.
    """
    preset = catalog.preset_for_url(server_url) if definition.key == "custom_mcp" else None
    ensure_connector_allowed(conn, preset.key if preset else definition.key)
    fields = {f.key: f for f in definition.credential_fields}
    credentials = api_key_credentials(definition, credentials)
    ensure_can_store_credentials()
    secret_values = {k: v for k, v in credentials.items() if (fields.get(k).secret if fields.get(k) else True)}
    repo = ConnectorSessionsRepository(conn)
    account_label = label or credential_hint(secret_values or credentials)
    existing = None
    if not separate:
        existing, account_label = _api_key_account(
            repo, user_id, definition.key, server_url, account_label, credentials,
        )
    if existing is not None:
        named = {"connected_by": connected_by} if connected_by and not existing.get("connected_by") else {}
        write_secrets(
            conn, existing, {"credentials": credentials}, status=STATUS_CONNECTED, last_error=None, **named,
        )
        resume_sources(conn, str(existing["id"]))
        return repo.get(str(existing["id"])), False
    from docsgpt.security.encryption import encrypt_json

    create = repo.create_separate if separate else repo.create
    row = create(
        user_id,
        definition.key,
        connector_key=definition.key,
        auth_kind="api_key",
        display_name=display_name or definition.name,
        account_label=account_label,
        server_url=server_url,
        encrypted_credentials=encrypt_json({"credentials": credentials}, user_id),
        connected_by=connected_by,
    )
    if row is None:  # lost a race with an identical insert
        row = repo.find_account(user_id, definition.key, server_url=server_url, account_label=account_label)
        return row, False
    return row, True


# ---------------------------------------------------------------------------
# OAuth sign-in
# ---------------------------------------------------------------------------


def begin_oauth(
    conn,
    owner_id: str,
    provider: str,
    connection_id: Optional[str] = None,
    *,
    connected_by: Optional[str] = None,
    replace: bool = False,
) -> dict:
    """The row an OAuth sign-in writes into when it completes.

    Reconnecting passes the connection being reconnected. A new sign-in
    gets a pending row with no account label; the callback moves the tokens
    onto the existing row for that account if there is one.

    Args:
        conn: Open connection inside a transaction.
        owner_id: Who owns the connection: the person, or a team's principal
            (the caller has checked the person may connect for that team).
        provider: The OAuth connector.
        connection_id: The connection being reconnected, if any.
        connected_by: The person connecting a team's account; required for a
            principal owner (the database refuses a team row without one) and
            None for a personal connection.
        replace: The sign-in replaces the account of the team connection
            ``connection_id`` (its flow records it; :func:`complete_oauth`
            rewrites the row).

    Raises:
        ConnectionUnavailable: ``connection_id`` is not ``owner_id``'s
            connection for ``provider``.
        ValueError: ``replace`` without a connection to replace.
    """
    from sqlalchemy import text

    if replace and not connection_id:
        raise ValueError("replacing an account needs the connection it replaces")
    repo = ConnectorSessionsRepository(conn)
    if connection_id:
        row = repo.get_for_user(connection_id, owner_id)
        if row is None or row.get("provider") != provider:
            raise ConnectionUnavailable("Connection not found", connection_id=connection_id, status="missing")
        return row
    ensure_connector_allowed(conn, provider)
    definition = catalog.get_definition(provider)
    result = conn.execute(
        text(
            """
            INSERT INTO connector_sessions (
                user_id, provider, status, connector_key, auth_kind, display_name, connected_by
            )
            VALUES (:user_id, :provider, 'pending', :provider, 'oauth', :display_name, :connected_by)
            ON CONFLICT (user_id, provider, COALESCE(server_url, ''), COALESCE(account_label, ''))
            DO UPDATE SET status = CASE
                WHEN connector_sessions.status IN ('connected', 'authorized') THEN connector_sessions.status
                ELSE 'pending' END
            RETURNING *
            """
        ),
        {
            "user_id": owner_id,
            "provider": provider,
            "display_name": definition.name if definition else provider,
            "connected_by": connected_by,
        },
    )
    from docsgpt.storage.db.base_repository import row_to_dict

    return row_to_dict(result.fetchone())


def complete_oauth(
    conn,
    state_row: dict,
    provider: str,
    token_info: dict,
    account: str,
    *,
    connected_by: Optional[str] = None,
    replace: bool = False,
) -> dict:
    """Store a finished OAuth sign-in and return the connection it belongs to.

    Signing in to an account that already has a connection updates that
    connection (and drops the pending placeholder), so reconnecting from any
    entry point heals every source and tool of the account. Reconnecting a
    connection but signing in to a different account never rewrites it (its
    sources and tools would silently run as the new account): the new
    account gets its own connection and the original keeps its status.

    The one exception is ``replace``: another Admin reconnecting a team's
    connection with their own account. The row is rewritten in place (its
    id stays, so its sources and tools follow), after the old grant is
    revoked at the provider so a departed person's grant is never used again.

    On a team's connection the person who finished the sign-in becomes its
    ``connected_by``: the stored grant is theirs now.

    Args:
        conn: Open connection inside a transaction.
        state_row: The row named in the OAuth ``state``.
        provider: ``google_drive``, ``share_point`` or ``confluence``.
        token_info: Sanitised token info from the provider.
        account: The account's email or name, shown as "Connected as".
        connected_by: The person who finished a team's sign-in (the flow's
            person, re-checked as Admin by the caller); None for a personal one.
        replace: Rewrite the team connection ``state_row`` in place with the
            new account (the flow's ``replace_account``).

    Returns:
        The connection now holding the sign-in.

    Raises:
        AccountAlreadyConnected: ``replace`` into an account the team already
            has another connection for; nothing is written.
        ValueError: ``replace`` on a connection that isn't a team's, or
            without ``connected_by``.
    """
    import uuid

    if replace:
        return _replace_account(conn, state_row, provider, token_info, account, connected_by)
    repo = ConnectorSessionsRepository(conn)
    target = state_row
    definition = catalog.get_definition(provider)
    display_name = definition.name if definition else provider
    existing = repo.find_account(state_row["user_id"], provider, server_url=None, account_label=account)
    if existing is not None and str(existing["id"]) != str(state_row["id"]):
        target = existing
        if not has_credentials(state_row) and normalize_status(state_row) == STATUS_PENDING:
            repo.delete_by_id(str(state_row["id"]))
    elif existing is None and state_row.get("account_label"):
        # The row belongs to another account (a reconnect that signed in as someone else).
        target = repo.create(
            state_row["user_id"], provider, connector_key=provider, auth_kind="oauth",
            display_name=display_name, account_label=account, status=STATUS_PENDING, connected_by=connected_by,
        ) or repo.find_account(state_row["user_id"], provider, server_url=None, account_label=account)
    from docsgpt.workspaces.principal import is_principal_id

    named = {"connected_by": connected_by} if connected_by and is_principal_id(target.get("user_id")) else {}
    write_secrets(
        conn,
        target,
        {"token_info": token_info},
        status=STATUS_CONNECTED,
        # Kept for frontends from before connections; new ones use the id.
        session_token=str(uuid.uuid4()),
        user_email=account,
        account_label=account,
        connector_key=provider,
        auth_kind="oauth",
        display_name=display_name,
        last_error=None,
        **named,
    )
    resume_sources(conn, str(target["id"]))
    return repo.get(str(target["id"]))


class AccountAlreadyConnected(Exception):
    """The team already has a connection for the account a Reconnect signed in to.

    Attributes:
        connection_id: That other connection.
    """

    def __init__(self, connection_id: str) -> None:
        super().__init__("The team already has a connection for this account")
        self.connection_id = connection_id


def _replace_account(
    conn, state_row: dict, provider: str, token_info: dict, account: str, connected_by: Optional[str],
) -> dict:
    """Rewrite a team's connection with another Admin's account, in place.

    Args:
        conn: Open connection inside a transaction.
        state_row: The team connection being reconnected.
        provider: Its OAuth provider.
        token_info: The new account's sanitised token info.
        account: The new account's email or name.
        connected_by: The Admin who signed in; they connect it from now on.

    Returns:
        The rewritten connection.

    Raises:
        AccountAlreadyConnected: Another of the team's connections is that account.
        ValueError: Not a team's connection, or no ``connected_by``.
    """
    import uuid

    from docsgpt.security.encryption import CredentialDecryptionError
    from docsgpt.workspaces.principal import is_principal_id

    if not is_principal_id(state_row.get("user_id")) or not connected_by:
        raise ValueError("only a team's connection is reconnected with another account")
    repo = ConnectorSessionsRepository(conn)
    row = repo.get_for_update(str(state_row["id"])) or state_row
    other = repo.find_account(row["user_id"], provider, server_url=None, account_label=account)
    if other is not None and str(other["id"]) != str(row["id"]):
        raise AccountAlreadyConnected(str(other["id"]))
    if account_label(row) != account:
        # The same account's grant is the one just made: revoking it would end both.
        try:
            old = read_secrets(row)
        except CredentialDecryptionError:
            old = {}
        _revoke_unless_shared(conn, row, old)
    _forget_mcp_clients(row)
    write_secrets(
        conn,
        row,
        {"token_info": token_info},
        status=STATUS_CONNECTED,
        session_token=str(uuid.uuid4()),
        user_email=account,
        account_label=account,
        connector_key=provider,
        auth_kind="oauth",
        last_error=None,
        connected_by=connected_by,
    )
    resume_sources(conn, str(row["id"]))
    return repo.get(str(row["id"]))


def picker_token(connection_id: str, provider: Optional[str] = None) -> dict:
    """What a browser-side picker needs: a short-lived access token, never the refresh token.

    Args:
        connection_id: The connection the picker browses.
        provider: The connection's provider; its auth adds picker settings
            such as how Google Drive folders are read.
    """
    from docsgpt.parser.connectors.connector_creator import ConnectorCreator

    token_info = get_valid_token_info(connection_id)
    options = ConnectorCreator.create_auth(provider).picker_options(token_info) if provider else {}
    return {
        "access_token": token_info.get("access_token"),
        "expiry": token_info.get("expiry"),
        "allows_shared_content": bool(token_info.get("allows_shared_content")),
        **options,
    }


def resolve_request_connection(
    user_id: str, provider: Optional[str], data: dict, *, action: Optional[str] = None,
) -> Optional[dict]:
    """The caller's connection a request names, by ``connection_id`` or legacy ``session_token``.

    Returns None unless the caller owns the connection and it belongs to
    ``provider`` (when given). With ``action`` (``pick`` to browse the
    account), a team's connection named by ``connection_id`` is returned too
    when the caller may do that with it; a session token never names one.

    Raises:
        ConnectionDenied: With ``action``, a team connection of the caller's
            team they may not do it with (403); outside the team it is None,
            as for any connection that isn't theirs.
    """
    connection_id = data.get("connection_id")
    session_token = data.get("session_token")
    if not connection_id and not session_token:
        return None
    with db_readonly() as conn:
        repo = ConnectorSessionsRepository(conn)
        if connection_id:
            row = repo.get_for_user(str(connection_id), user_id)
            if row is None and action:
                row = _team_connection_for(conn, str(connection_id), user_id, action)
        else:
            row = repo.get_by_session_token(session_token)
            if not owns_connector_session(row, user_id, provider):
                return None
    if row is None:
        return None
    if provider and (row.get("provider") or "").lower() != provider.lower():
        return None
    return row


def _team_connection_for(conn, connection_id: str, user_id: str, action: str) -> Optional[dict]:
    """A team's connection ``user_id`` may do ``action`` with, None when it isn't their team's."""
    from docsgpt.connectors.team import CONNECTION_NOT_FOUND, ConnectionDenied, authorize_connection

    try:
        return authorize_connection(conn, connection_id, user_id, action).row
    except ConnectionDenied as denied:
        if denied.code == CONNECTION_NOT_FOUND:
            return None
        raise


def owner_sync_connection(conn, owner_id: str, provider: str, connection_id: str) -> Optional[dict]:
    """The source's own connection, when the owner can sync with it, or None.

    Used when a sync of a connector source is queued for its owner without a
    browser naming a connection (a team editor's Sync now, a Reingest): the
    sync runs with the owner's account the source names. A connection that is
    not connected (signed out, flagged for reconnect, holding no
    credentials), cannot be decrypted, or has an expired access token that
    can't be refreshed counts as missing.

    Args:
        conn: Open database connection.
        owner_id: The source owner's ``sub``.
        provider: The source's connector provider.
        connection_id: The source's own connection; a source that names none
            is refused by the caller (another of the owner's accounts would
            read its selection).

    Returns:
        Optional[dict]: The connection row, or None when the owner must reconnect.
    """
    from docsgpt.parser.connectors.connector_creator import ConnectorCreator
    from docsgpt.security.encryption import CredentialDecryptionError

    session = ConnectorSessionsRepository(conn).get_for_user(str(connection_id), owner_id)
    if not owns_connector_session(session, owner_id, provider) or normalize_status(session) != STATUS_CONNECTED:
        return None
    try:
        token_info = read_secrets(session).get("token_info") or {}
    except CredentialDecryptionError:
        return None
    if isinstance(token_info, dict) and token_info and not token_info.get("refresh_token"):
        try:
            if ConnectorCreator.create_auth(provider).is_token_expired(token_info):
                return None
        except Exception:
            # Providers without an expiry check leave the verdict to the sync.
            pass
    return session


# ---------------------------------------------------------------------------
# MCP OAuth token storage
# ---------------------------------------------------------------------------


def mcp_provider(base_url: str) -> str:
    """``provider`` value MCP OAuth connections are stored under."""
    return f"mcp:{base_url}"


def _mcp_row(conn, user_id: str, base_url: str, connection_id: Optional[str], *, lock: bool = False):
    from sqlalchemy import text

    from docsgpt.storage.db.base_repository import row_to_dict

    repo = ConnectorSessionsRepository(conn)
    if connection_id:
        row = repo.get_for_update(connection_id) if lock else repo.get(connection_id)
        # A connection's tokens only ever go to its own server. Ownership is
        # checked where the id is chosen (the tool executor); clients cannot
        # supply one (see ``_sanitize_mcp_transport``).
        if row is None or row.get("provider") != mcp_provider(base_url):
            return None
        return row
    from docsgpt.workspaces.principal import is_principal_id

    if is_principal_id(user_id):
        # A team's sign-in is only ever used by its connection's id: a tool
        # that names none (one on each person's own account) never borrows it.
        return None
    result = conn.execute(
        text(
            "SELECT * FROM connector_sessions WHERE user_id = :user_id AND provider = :provider "
            "ORDER BY updated_at DESC LIMIT 1" + (" FOR UPDATE" if lock else "")
        ),
        {"user_id": user_id, "provider": mcp_provider(base_url)},
    )
    row = result.fetchone()
    return row_to_dict(row) if row is not None else None


def read_mcp_secrets(user_id: str, base_url: str, connection_id: Optional[str] = None) -> dict:
    """The MCP OAuth ``tokens`` and ``client_info`` of a server connection.

    Raises:
        ConnectionUnavailable: The connection is a paused team account.
    """
    with db_readonly() as conn:
        row = _mcp_row(conn, user_id, base_url, connection_id)
        ensure_account_usable(conn, row)
    if row is None:
        return {}
    return load_secrets(row) or {}


def create_mcp_account(conn: Connection, user_id: str, server_url: str, secrets: dict) -> str:
    """Create the personal account inside the transaction saving its tool.

    Args:
        conn: Locked save transaction.
        user_id: Personal account owner.
        server_url: Full address of the tested server.
        secrets: This attempt's registration and tokens.

    Returns:
        The ID of the new connection, independent of earlier sign-ins.

    Raises:
        ValueError: A team owner or an incomplete sign-in.
    """
    from docsgpt.workspaces.principal import is_principal_id

    if is_principal_id(user_id) or not secrets.get("tokens"):
        raise ValueError("A completed personal sign-in is required")
    base = catalog.base_url(server_url)
    preset = catalog.preset_for_url(server_url)
    host = base.split("://")[-1]
    row = ConnectorSessionsRepository(conn).create_separate(
        user_id, mcp_provider(base), server_url=base, account_label=host,
        connector_key=preset.key if preset else "custom_mcp", auth_kind="mcp_oauth",
        display_name=preset.name if preset else host, status=STATUS_PENDING,
    )
    write_secrets(conn, row, secrets, status=STATUS_CONNECTED)
    return str(row["id"])


def update_mcp_secrets(
    user_id: str,
    base_url: str,
    patch: dict,
    *,
    connection_id: Optional[str] = None,
    status: Optional[str] = None,
    connected_by: Optional[str] = None,
    audit_reconnect: bool = False,
) -> dict:
    """Merge ``patch`` into an MCP connection's secrets (``None`` drops a key).

    Creates the connection on first use, named after the matching preset or
    the server's host. A write for a named connection never creates one: a
    client or sync still running when its connection was removed would
    otherwise bring it back, holding the tokens it just renewed.

    A team's sign-in is written by its connection's id, or, for a new one,
    by the Admin signing in for the team (``connected_by``): a team row is
    never made without them. Their finished sign-in names them as who
    connected it, also when it takes over another Admin's connection, and
    is kept only while they may connect for the team.

    Args:
        user_id: The connection's owner: a person, or a team's principal.
        base_url: The MCP server (``scheme://host``).
        patch: Secrets to merge.
        connection_id: The connection to write, when known.
        status: A status to set.
        connected_by: For a team's connection only, the person whose
            sign-in this is.
        audit_reconnect: Record a team reconnect with its first successful credential write.

    Returns:
        The connection row after the update.

    Raises:
        ConnectionUnavailable: ``connection_id`` names no connection of this
            user for this server (removed, or another server's), a team's
            row is written by neither id nor person, or the connection is a
            paused team account (also when ``connected_by`` can't connect
            for the team).
        ValueError: ``connected_by`` for a person's own connection.
    """
    from docsgpt.security.encryption import CredentialDecryptionError
    from docsgpt.workspaces.principal import is_principal_id

    team = is_principal_id(user_id)
    if connected_by is not None and not team:
        raise ValueError("Only a team's connection names who connected it")
    with db_session() as conn:
        repo = ConnectorSessionsRepository(conn)
        row = _mcp_row(conn, user_id, base_url, connection_id, lock=True)
        if (row is None and connection_id) or (
            row is not None and connected_by is not None and row.get("user_id") != user_id
        ):
            raise ConnectionUnavailable("Connection not found", connection_id=connection_id, status="missing")
        if row is None and team:
            if connected_by is None:
                # Never a team row without the person who signed in.
                raise ConnectionUnavailable("Connection not found", status="missing")
            row = repo.merge_session_data(
                user_id, mcp_provider(base_url), base_url, {}, connected_by=connected_by,
            )
        previous_actor = (row or {}).get("connected_by")
        taking_over = connected_by is not None and previous_actor != connected_by
        if taking_over:
            # The account becomes this person's: the pause check is theirs.
            row = {**row, "connected_by": connected_by}
        ensure_account_usable(conn, row)
        if taking_over:
            repo.set_connected_by(str(row["id"]), connected_by)
        if row is None:
            row = repo.merge_session_data(user_id, mcp_provider(base_url), base_url, {})
        try:
            secrets = read_secrets(row)
        except CredentialDecryptionError:
            secrets = {}
        for key, value in patch.items():
            if value is None:
                secrets.pop(key, None)
            else:
                secrets[key] = value
        fields: dict = {}
        if status:
            fields["status"] = status
            if status == STATUS_CONNECTED:
                fields["last_error"] = None
        elif not row.get("status"):
            fields["status"] = STATUS_CONNECTED if secrets.get("tokens") else STATUS_PENDING
        if not row.get("connector_key"):
            preset = catalog.preset_for_url(base_url)
            fields["connector_key"] = preset.key if preset else "custom_mcp"
            fields["auth_kind"] = "mcp_oauth"
            fields["display_name"] = preset.name if preset else base_url.split("://")[-1]
        write_secrets(conn, row, secrets, **fields)
        if audit_reconnect and connected_by and connection_id:
            # The worker commits the replacement before discovery and the later tool save.
            from docsgpt.storage.db.repositories.auth_events import AuthEventsRepository
            from docsgpt.workspaces.principal import team_of_principal

            # The worker has no Flask request. A failed insert must roll back this
            # credential replacement rather than reporting an unaudited success.
            detail = {
                "team_id": team_of_principal(user_id), "connection_id": str(row["id"]), "replaced": taking_over,
            }
            if previous_actor is not None:
                detail["previous_connected_by"] = previous_actor
            AuthEventsRepository(conn).insert(
                user_id=connected_by, actor_id=connected_by, target_id=None,
                event="team.connection_reconnected", metadata=detail,
            )
        if fields.get("status") == STATUS_CONNECTED:
            resume_sources(conn, str(row["id"]))
        return repo.get(str(row["id"]))


# ---------------------------------------------------------------------------
# Tools created from a connection
# ---------------------------------------------------------------------------


def _transform_actions(actions: list) -> list:
    """``transform_actions`` from the tools API: active, LLM-filled parameters."""
    transformed = []
    for action in actions:
        action = dict(action)
        action["active"] = True
        parameters = action.get("parameters")
        if isinstance(parameters, dict):
            for details in (parameters.get("properties") or {}).values():
                if isinstance(details, dict):
                    details["filled_by_llm"] = True
                    details["value"] = ""
        transformed.append(action)
    return transformed


def create_tool_for_connection(
    conn,
    user_id: str,
    connection: dict,
    *,
    template: Optional[str] = None,
    display_name: Optional[str] = None,
    config: Optional[dict] = None,
    actions: Optional[list] = None,
    permissions: Optional[dict] = None,
    status: bool = True,
    description: Optional[str] = None,
    created_by: Optional[str] = None,
) -> dict:
    """Create the tool a connection provides, with read / write defaults.

    Writes default to "Needs approval", reads to "Always allow"; the
    ``permissions`` map (action name to ``always`` / ``ask`` / ``off``)
    overrides them. Secrets are never copied onto the tool: the executor
    reads them from the connection at run time.

    Args:
        conn: Open connection inside a transaction.
        user_id: The owner of the connection and the new tool.
        connection: The connection row.
        template: ``user_tools`` name; defaults to the connector's first template.
        display_name: Name shown for the tool.
        config: Non-secret tool configuration (an MCP server URL, say).
        actions: Action metadata; defaults to the tool class's own.
        permissions: Per-action permission overrides.
        status: Whether the tool starts enabled.
        description: Description shown for the tool; defaults to the tool class's.
        created_by: The person adding a team's tool (a principal owner records nobody by itself).

    Returns:
        The new ``user_tools`` row.
    """
    from docsgpt.agents.tools.tool_manager import ToolManager
    from docsgpt.connectors.permissions import apply_default_permissions, apply_permission
    from docsgpt.storage.db.repositories.user_tools import UserToolsRepository

    key = catalog.connector_key_for_row(connection)
    definition = catalog.get_definition(key)
    template = template or (definition.tool_templates[0] if definition and definition.tool_templates else None)
    if not template:
        raise ValueError(f"Connector {key} provides no tool")
    tool = ToolManager(config={}).tools.get(template)
    if tool is None:
        raise ValueError(f"Unknown tool template: {template}")
    doc = (tool.__doc__ or template).strip().split("\n", 1)
    if actions is None:
        actions = tool.get_actions_metadata()
    actions = apply_default_permissions(
        template, _transform_actions(actions), definition.default_actions if definition else (),
    )
    for index, action in enumerate(actions):
        permission = (permissions or {}).get(action.get("name"))
        if permission:
            actions[index] = apply_permission(action, permission)
    name = display_name or (serialize_connection(connection)["name"] if connection else doc[0].strip())
    return UserToolsRepository(conn).create(
        user_id,
        template,
        config=dict(config or {}),
        custom_name=name,
        display_name=name,
        description=description if description is not None else (doc[1].strip() if len(doc) > 1 else ""),
        config_requirements=tool.get_config_requirements(),
        actions=actions,
        status=status,
        connection_id=str(connection["id"]),
        created_by=created_by,
    )


def split_secrets(config: dict, config_requirements: dict) -> tuple[dict, dict]:
    """``(public, secrets)``: a tool config split by its secret requirements."""
    secret_keys = {k for k, spec in (config_requirements or {}).items() if spec.get("secret")}
    public = {k: v for k, v in config.items() if k not in secret_keys}
    secrets = {k: v for k, v in config.items() if k in secret_keys and v not in (None, "")}
    return public, secrets


def builtin_mcp_config(definition: Optional[ConnectorDefinition], writes: bool = False) -> Optional[dict]:
    """Tool config of a built-in connector whose tool is its service's MCP server.

    The token is not part of it: the executor reads it from the connection
    at run time and sends it as a bearer token.

    Args:
        definition: The connector.
        writes: Use the endpoint that also offers write actions, when the
            connector has one (GitHub's full server).

    Returns:
        The config, or None when the connector has no such tool.
    """
    if (
        definition is None
        or definition.publisher != "built_in"
        or not definition.mcp_url
        or "mcp_tool" not in definition.tool_templates
    ):
        return None
    url = definition.mcp_write_url if writes and definition.mcp_write_url else definition.mcp_url
    return {"server_url": url, "auth_type": "bearer", "transport_type": "http", "timeout": 30}


def preset_mcp_config(
    definition: Optional[ConnectorDefinition], connection: Optional[dict] = None,
) -> Optional[dict]:
    """Tool config of an MCP preset, as its connect flow saves it.

    The OAuth tokens are not part of it: they stay on the connection, which
    the tool is linked to, and the executor signs in with them at run time.
    A keyless preset (``auth_kind: mcp``, such as draw.io) uses no auth. A
    preset that needs URL parameters gets the values its connection kept
    (see :func:`remember_url_parameters`).

    Args:
        definition: The connector.
        connection: The connection the tool is for.

    Returns:
        The config, or None when the connector is not an MCP preset, or
        needs URL parameters the connection has no valid values for.
    """
    if (
        definition is None
        or definition.publisher != "preset"
        or not definition.mcp_url
        or "mcp_tool" not in definition.tool_templates
    ):
        return None
    server_url = catalog.preset_url(definition, connection_url_parameters(connection))
    if server_url is None:
        return None
    config = {
        "server_url": server_url,
        "auth_type": "oauth" if definition.auth_kind == "mcp_oauth" else "none",
        "timeout": 30,
        "transport_type": "auto",
    }
    if definition.auth_kind == "mcp_oauth":
        config["oauth_scopes"] = list(definition.oauth_scopes)
    return config


def connection_mcp_config(
    definition: Optional[ConnectorDefinition], writes: bool = False, connection: Optional[dict] = None,
) -> Optional[dict]:
    """Config of the MCP tool setup can create for a connection: a built-in's or a preset's.

    Args:
        definition: The connector.
        writes: For a built-in connector, use its write endpoint (see
            :func:`builtin_mcp_config`).
        connection: The connection, for a preset that needs URL parameters.

    Returns:
        The config, or None when setup creates no MCP tool for this connector
        (a custom server's tool comes only from its save flow, and a preset
        that needs URL parameters gets one only once they are known).
    """
    return builtin_mcp_config(definition, writes=writes) or preset_mcp_config(definition, connection)


def connection_url_parameters(connection: Optional[dict]) -> dict:
    """The URL parameter values a connection kept for its preset's server.

    Args:
        connection: The connection row.

    Returns:
        Parameter key to value; empty when none were kept.
    """
    session_data = _json((connection or {}).get("session_data")) or {}
    values = session_data.get("url_parameters") if isinstance(session_data, dict) else None
    return dict(values) if isinstance(values, dict) else {}


def remember_url_parameters(conn, connection_id: Optional[str], server_url: Optional[str]) -> None:
    """Keep on a connection the URL parameters a saved server URL carries.

    A preset's tool deleted from Tools is rebuilt from its connection (see
    :func:`ensure_connection_tools`), which otherwise knows only the
    server's origin; the reconnect form also prefills them from here. They
    are not secret, so they live in ``session_data`` beside driver state.

    Args:
        conn: Open connection inside a transaction.
        connection_id: The connection the saved tool is linked to.
        server_url: The URL the tool was saved with.
    """
    values = catalog.url_parameter_values(server_url)
    if not connection_id or not values:
        return
    repo = ConnectorSessionsRepository(conn)
    row = repo.get(str(connection_id))
    if row is None:
        return
    session_data = _json(row.get("session_data")) or {}
    session_data = dict(session_data) if isinstance(session_data, dict) else {}
    if session_data.get("url_parameters") == values:
        return
    session_data["url_parameters"] = values
    repo.update(str(connection_id), {"session_data": session_data})


def mcp_tool_description(config: dict) -> str:
    """``MCP Server: <url>``: what an MCP tool's save names it."""
    return f"MCP Server: {config.get('server_url', 'Unknown')}"


def builtin_mcp_url(definition: Optional[ConnectorDefinition], stored_url: Optional[str], allowed: bool) -> str:
    """The endpoint a built-in connector's MCP tool may call, whatever its config says.

    Only the connector's own endpoints are ever used: the write endpoint when
    the tool was set up for writes and an admin allows them, the read-only
    one otherwise (another path on the same host included).

    Args:
        definition: The connector, with ``mcp_url`` set.
        stored_url: The ``server_url`` in the tool's config.
        allowed: Whether an admin allows writes through this connector.
    """
    if allowed and definition.mcp_write_url and stored_url == definition.mcp_write_url:
        return definition.mcp_write_url
    return definition.mcp_url or ""


def builtin_writes(definition: Optional[ConnectorDefinition], tool_rows: Iterable[dict]) -> Optional[bool]:
    """Whether a connection's built-in MCP tool is set up for writes.

    Returns:
        None when the connector offers no writes or the connection has no such
        tool yet; otherwise whether the tool uses the write endpoint.
    """
    if definition is None or not definition.mcp_write_url or builtin_mcp_config(definition) is None:
        return None
    for tool in tool_rows:
        if tool.get("name") == "mcp_tool":
            return (_json(tool.get("config")) or {}).get("server_url") == definition.mcp_write_url
    return None


def needs_mcp_discovery(conn, connection: dict) -> bool:
    """Whether creating this connection's tools first needs its MCP server's actions.

    True for a built-in connector whose tool is its MCP server (GitHub) and for
    an MCP preset whose tool was deleted, while the connection has no such tool.
    """
    definition = catalog.get_definition(catalog.connector_key_for_row(connection))
    if connection_mcp_config(definition, connection=connection) is None:
        return False
    have = {tool.get("name") for tool in ConnectorSessionsRepository(conn).list_tools(str(connection["id"]))}
    return "mcp_tool" not in have


def ensure_connection_tools(
    conn,
    user_id: str,
    connection: dict,
    permissions: Optional[dict] = None,
    mcp_actions: Optional[list] = None,
    mcp_writes: bool = False,
    created_by: Optional[str] = None,
) -> list[dict]:
    """Create the connector's tools once; later calls return the existing ones.

    This is what makes the setup step idempotent for tools: a retried or
    repeated setup never creates a second Telegram tool for the same bot.

    Args:
        conn: Open connection inside a transaction.
        user_id: The owner.
        connection: The connection row.
        permissions: Per-action permission overrides.
        mcp_actions: The actions of the connection's MCP server (GitHub's,
            or an MCP preset's whose tool was deleted), discovered by the
            caller outside this transaction. Without them that tool is not
            created.
        mcp_writes: Point that tool at the endpoint that also offers writes;
            the caller checked that an admin allows them.
        created_by: The person setting up a team's connection; its tools
            are the team's and name them as who added them.
    """
    repo = ConnectorSessionsRepository(conn)
    existing = repo.list_tools(str(connection["id"]))
    key = catalog.connector_key_for_row(connection)
    definition = catalog.get_definition(key)
    if not definition or not definition.tool_templates:
        return existing
    have = {tool.get("name") for tool in existing}
    mcp_config = connection_mcp_config(definition, writes=mcp_writes, connection=connection)
    created = []
    for template in definition.tool_templates:
        if template in have:
            continue
        if template == "mcp_tool" and mcp_config is not None and mcp_actions is not None:
            # A preset's tool is described as its sign-in's save describes it.
            description = mcp_tool_description(mcp_config) if definition.publisher == "preset" else None
            created.append(create_tool_for_connection(
                conn, user_id, connection, template=template, config=mcp_config,
                actions=mcp_actions, permissions=permissions, description=description, created_by=created_by,
            ))
            continue
        if template in ("mcp_tool", "api_tool"):
            # A custom server's MCP tool is created by the MCP save flow, which
            # has the discovered actions; OpenAPI tools come from an imported spec.
            continue
        created.append(
            create_tool_for_connection(
                conn, user_id, connection, template=template, permissions=permissions, created_by=created_by,
            )
        )
    return existing + created


def _forget_mcp_clients(row: dict) -> None:
    """Drop the MCP clients this process cached for a connection's tokens.

    A cached client keeps the tokens it signed in with for a few minutes, so
    after the connection is removed or disconnected it would still answer as
    signed in (and save a tool with no connection behind it).
    """
    if not str(row.get("provider") or "").startswith("mcp:") and row.get("auth_kind") != "mcp_oauth":
        return
    # Not imported here: a process that never loaded the MCP tool has no
    # clients cached, and importing it from this module would be circular.
    mcp_tool = sys.modules.get("docsgpt.agents.tools.mcp_tool")
    if mcp_tool is not None:
        mcp_tool.forget_cached_clients(str(row["id"]), str(row.get("user_id") or ""))


def remove_connection(conn, row: dict, *, sources: str = "keep", tools: str = "delete") -> list[dict]:
    """Delete a connection, choosing what happens to what it feeds.

    Args:
        conn: Open connection inside a transaction.
        row: The connection, already authorised for its owner.
        sources: ``keep`` (content stays, syncing stops) or ``delete``.
        tools: ``delete`` (the default: they cannot work without it) or ``keep``.

    Returns:
        The source rows the caller must delete with their indexes (empty
        when ``sources`` is ``keep``). Index files live outside the database,
        so the caller deletes them after this transaction commits.
    """
    from sqlalchemy import text

    from docsgpt.security.encryption import CredentialDecryptionError

    repo = ConnectorSessionsRepository(conn)
    connection_id = str(row["id"])
    _forget_mcp_clients(row)
    linked_sources = repo.list_sources(connection_id)
    try:
        _revoke_unless_shared(conn, row, read_secrets(row))
    except CredentialDecryptionError:
        pass
    if tools == "delete":
        # Team grants go with the tools (delete trigger) and chat preferences
        # by FK cascade; the owner's sharing switches have no FK.
        conn.execute(
            text(
                "WITH gone AS (DELETE FROM user_tools WHERE connection_id = CAST(:id AS uuid) "
                "AND user_id = :user_id RETURNING id) "
                "DELETE FROM resource_share_settings WHERE resource_type = 'tool' "
                "AND resource_id IN (SELECT id FROM gone)"
            ),
            {"id": connection_id, "user_id": row["user_id"]},
        )
    else:
        # The link itself goes with the row (ON DELETE SET NULL); note which
        # service the tools lost, so an agent can say why they stopped.
        conn.execute(
            text(
                "UPDATE user_tools SET status = false, "
                "config = COALESCE(config, '{}'::jsonb) || jsonb_build_object('removed_connection', "
                "CAST(:marker AS jsonb)) WHERE connection_id = CAST(:id AS uuid)"
            ),
            {"id": connection_id, "marker": json.dumps(catalog.connector_key_for_row(row) or True)},
        )
    conn.execute(
        text(
            "UPDATE sources SET sync_frequency = 'never', metadata = metadata - 'sync_state' "
            "WHERE connection_id = CAST(:id AS uuid)"
        ),
        {"id": connection_id},
    )
    repo.delete_by_id(connection_id)
    return linked_sources if sources == "delete" else []


def set_tool_permissions(
    conn, user_id: str, connection_id: str, tool_id: str, permissions: dict,
) -> Optional[dict]:
    """Apply ``{action: always | ask | off}`` to a tool the user owns.

    Args:
        conn: Open database connection.
        user_id: The caller, who must own the tool.
        connection_id: The connection the tool must belong to.
        tool_id: The tool to update.
        permissions: Action name to ``always``, ``ask`` or ``off``.

    Returns:
        The updated tool, or None (nothing written) when the tool is not the
        user's or belongs to another connection.
    """
    from docsgpt.connectors.permissions import apply_permission
    from docsgpt.storage.db.repositories.user_tools import UserToolsRepository

    tools = UserToolsRepository(conn)
    tool = tools.get_any(tool_id, user_id)
    if tool is None or tool.get("user_id") != user_id or str(tool.get("connection_id")) != connection_id:
        return None
    actions = [
        apply_permission(action, permissions[action.get("name")]) if action.get("name") in permissions else action
        for action in (_json(tool.get("actions")) or [])
    ]
    tools.update(str(tool["id"]), user_id, {"actions": actions})
    return tools.get_any(str(tool["id"]), user_id)


def set_tool_parameters(
    conn, user_id: str, connection_id: str, tool_id: str, action_name: str, pins: dict,
) -> Optional[dict]:
    """Fix or release parameters of one action of a tool the user owns.

    Args:
        conn: Open database connection.
        user_id: The caller, who must own the tool.
        connection_id: The connection the tool must belong to.
        tool_id: The tool to update.
        action_name: The action whose parameters change.
        pins: Parameter name to the value to always use, or None to let the
            model decide.

    Returns:
        The updated tool, or None (nothing written) when the tool is not the
        user's or belongs to another connection.

    Raises:
        ValueError: The action or a parameter does not exist, or a value does
            not fit its parameter.
    """
    from docsgpt.agents.tool_pins import set_pins
    from docsgpt.storage.db.repositories.user_tools import UserToolsRepository

    tools = UserToolsRepository(conn)
    tool = tools.get_any(tool_id, user_id)
    if tool is None or tool.get("user_id") != user_id or str(tool.get("connection_id")) != connection_id:
        return None
    actions = _json(tool.get("actions")) or []
    if not any(isinstance(a, dict) and a.get("name") == action_name for a in actions):
        raise ValueError(f"Unknown action: {action_name}")
    actions = [
        set_pins(action, pins) if isinstance(action, dict) and action.get("name") == action_name else action
        for action in actions
    ]
    tools.update(str(tool["id"]), user_id, {"actions": actions})
    return tools.get_any(str(tool["id"]), user_id)


def reencrypt_all(batch_size: int = 500) -> dict:
    """Rewrite every connection's credentials with the current key.

    Run after rotating ENCRYPTION_SECRET_KEY with the old value in
    ENCRYPTION_SECRET_KEY_PREVIOUS. Secrets saved on tools and custom models
    are rewritten by :func:`reencrypt_saved_secrets`; once both have run
    cleanly, the previous key can go.

    Returns:
        ``{"rewritten": n, "current": n, "failed": n}``; failed rows (neither
        key opens them) are flagged ``reconnect_needed``.
    """
    from sqlalchemy import text

    from docsgpt.security.encryption import CredentialDecryptionError, current_key_id, envelope_key_id

    key_id = current_key_id()
    counts = {"rewritten": 0, "current": 0, "failed": 0}
    failed_ids: list[str] = []
    last_id = "00000000-0000-0000-0000-000000000000"
    while True:
        with db_session() as conn:
            rows = conn.execute(
                text(
                    "SELECT * FROM connector_sessions WHERE encrypted_credentials IS NOT NULL "
                    "AND id > CAST(:last AS uuid) ORDER BY id LIMIT :batch FOR UPDATE"
                ),
                {"last": last_id, "batch": batch_size},
            ).fetchall()
            if not rows:
                break
            from docsgpt.storage.db.base_repository import row_to_dict

            for raw in rows:
                row = row_to_dict(raw)
                last_id = str(row["id"])
                if envelope_key_id(row["encrypted_credentials"]) == key_id:
                    counts["current"] += 1
                    continue
                try:
                    secrets = read_secrets(row)
                except CredentialDecryptionError:
                    counts["failed"] += 1
                    failed_ids.append(last_id)
                    continue
                write_secrets(conn, row, secrets)
                counts["rewritten"] += 1
    for connection_id in failed_ids:
        mark_reconnect_needed(connection_id, DECRYPT_ERROR)
    return counts


# The keys of ``user_tools.config`` that hold v1 secret blobs.
_TOOL_SECRET_KEYS = ("encrypted_credentials", "encrypted_action_secrets")


def reencrypt_saved_secrets(batch_size: int = 500) -> dict:
    """Rewrite the secrets saved on tools and custom models with the current key.

    Covers tool secrets (``user_tools.config`` ``encrypted_credentials``, which
    holds API keys and MCP per-tool credentials, and ``encrypted_action_secrets``,
    the API Tool's header and query secrets) and custom-model API keys
    (``user_custom_models.api_key_encrypted``). Each blob is read with
    ENCRYPTION_SECRET_KEY, then ENCRYPTION_SECRET_KEY_PREVIOUS; v2 blobs only
    the previous key opens and legacy v1 blobs are rewritten to v2, one
    neither opens is left as it is. Running it again changes nothing.

    Args:
        batch_size: Rows locked and rewritten per transaction.

    Returns:
        ``{"rewritten": n, "current": n, "failed": n}``, counted per secret.
    """
    import json

    from sqlalchemy import text

    from docsgpt.security.encryption import reseal_tool_credentials

    counts = {"rewritten": 0, "current": 0, "failed": 0}
    last_id = "00000000-0000-0000-0000-000000000000"
    while True:
        with db_session() as conn:
            rows = conn.execute(
                text(
                    "SELECT id, user_id, config FROM user_tools "
                    "WHERE (config ? 'encrypted_credentials' OR config ? 'encrypted_action_secrets') "
                    "AND id > CAST(:last AS uuid) ORDER BY id LIMIT :batch FOR UPDATE"
                ),
                {"last": last_id, "batch": batch_size},
            ).fetchall()
            if not rows:
                break
            for row in rows:
                last_id = str(row.id)
                config = row.config or {}
                patch: dict = {}
                for key in _TOOL_SECRET_KEYS:
                    blob = config.get(key)
                    if not blob or not isinstance(blob, str):
                        continue
                    status, resealed = reseal_tool_credentials(blob, row.user_id)
                    counts[status] += 1
                    if resealed:
                        patch[key] = resealed
                if patch:
                    conn.execute(
                        text("UPDATE user_tools SET config = config || CAST(:patch AS jsonb) WHERE id = :id"),
                        {"patch": json.dumps(patch), "id": row.id},
                    )

    last_id = "00000000-0000-0000-0000-000000000000"
    while True:
        with db_session() as conn:
            rows = conn.execute(
                text(
                    "SELECT id, user_id, api_key_encrypted FROM user_custom_models "
                    "WHERE id > CAST(:last AS uuid) ORDER BY id LIMIT :batch FOR UPDATE"
                ),
                {"last": last_id, "batch": batch_size},
            ).fetchall()
            if not rows:
                break
            for row in rows:
                last_id = str(row.id)
                if not row.api_key_encrypted:
                    continue
                status, resealed = reseal_tool_credentials(row.api_key_encrypted, row.user_id)
                counts[status] += 1
                if resealed:
                    conn.execute(
                        text("UPDATE user_custom_models SET api_key_encrypted = :blob WHERE id = :id"),
                        {"blob": resealed, "id": row.id},
                    )
    return counts


# ---------------------------------------------------------------------------
# Admin policy
# ---------------------------------------------------------------------------


class ConnectorDisabled(Exception):
    """An admin turned this connector (or custom MCP servers) off."""


class WritesForbidden(Exception):
    """An admin forbade write actions through this connector (GitHub's changes)."""


def custom_mcp_allowed(conn) -> bool:
    """The instance-wide "Allow custom MCP servers" switch (on unless turned off)."""
    from docsgpt.storage.db.repositories.app_metadata import AppMetadataRepository
    from docsgpt.storage.db.repositories.connector_policies import ALLOW_CUSTOM_MCP_KEY

    return AppMetadataRepository(conn).get(ALLOW_CUSTOM_MCP_KEY) != "false"


def connector_is_enabled(policies: dict, connector_key: Optional[str]) -> bool:
    """Whether a connector is switched on.

    An admin's explicit switch wins. Without one, a connector is on when it
    has the server settings it needs, so one that still needs admin setup
    starts off and members never see it.

    Args:
        policies: ``connector_key`` to policy row, from :func:`load_policies`.
        connector_key: The catalog key.
    """
    explicit = (policies.get(connector_key) or {}).get("enabled") if connector_key else None
    if explicit is not None:
        return bool(explicit)
    definition = catalog.get_definition(connector_key) if connector_key else None
    return definition is None or definition.configured


def connector_is_enabled_for_row(policies: dict, row: dict) -> bool:
    """Whether every connector switch that governs a connection row leaves it on.

    A connection's identity follows its server: a custom MCP row whose origin
    a preset now claims is reported as that preset
    (:func:`catalog.connector_key_for_row`). Its *policy* must not follow so
    freely. The row is still stored as ``custom_mcp``, and that is the
    connector an admin turning "Allow custom MCP servers" off decided about;
    a preset, needing no server settings, is on by default. Asking the
    preset's switch alone would let a preset shipping for an origin someone
    had already connected by hand silently re-enable a connection an admin
    had switched off — no sign-in, no admin action. So both switches apply,
    and the row is off while either is: shipping the preset decides nothing
    on its own. An admin turning custom MCP back on makes it usable again
    with no reconnect, as does re-establishing the connection under the
    preset, after which its stored ``connector_key`` is the preset's and
    only the preset's switch is left to ask.

    Args:
        policies: ``connector_key`` to policy row, from :func:`load_policies`.
        row: A ``connector_sessions`` row.

    Returns:
        False when the connector the row is reported as, or the one it is
        still stored as, is turned off.
    """
    key = catalog.connector_key_for_row(row)
    if not connector_is_enabled(policies, key):
        return False
    stored = row.get("connector_key")
    if stored == "custom_mcp" and key != "custom_mcp":
        return connector_is_enabled(policies, "custom_mcp")
    return True


def load_policies(conn) -> dict[str, dict]:
    """Every connector's policy, with custom MCP and write switches folded in.

    A connector that offers writes (GitHub) gets ``allow_writes``: False when
    an admin forbade them.
    """
    from docsgpt.storage.db.repositories.app_metadata import AppMetadataRepository
    from docsgpt.storage.db.repositories.connector_policies import ConnectorPoliciesRepository, allow_writes_key

    policies = dict(ConnectorPoliciesRepository(conn).all())
    if not custom_mcp_allowed(conn):
        policies["custom_mcp"] = {**policies.get("custom_mcp", {}), "enabled": False}
    metadata = AppMetadataRepository(conn)
    for definition in catalog.all_definitions():
        if definition.mcp_write_url and metadata.get(allow_writes_key(definition.key)) == "false":
            policies[definition.key] = {**policies.get(definition.key, {}), "allow_writes": False}
    return policies


def writes_allowed(policies: dict, connector_key: Optional[str]) -> bool:
    """Whether a connection to this connector may be set up for write actions.

    Args:
        policies: ``connector_key`` to policy row, from :func:`load_policies`.
        connector_key: The catalog key.

    Returns:
        False for a connector that offers no writes, or whose writes an admin
        forbade.
    """
    definition = catalog.get_definition(connector_key) if connector_key else None
    if definition is None or not definition.mcp_write_url:
        return False
    return (policies.get(connector_key) or {}).get("allow_writes") is not False


def connector_enabled(conn, row: dict) -> bool:
    """Whether an admin left on the connector a connection row belongs to.

    Args:
        conn: Open database connection.
        row: A ``connector_sessions`` row.

    Returns:
        False when the connector (or custom MCP servers) is turned off.
    """
    return connector_is_enabled_for_row(load_policies(conn), row)


def ensure_connector_allowed(conn, connector_key: Optional[str]) -> None:
    """Refuse a new connection to a connector an admin turned off.

    Raises:
        ConnectorDisabled: The connector, or custom MCP servers, are off.
    """
    if not connector_key:
        return
    if not connector_is_enabled(load_policies(conn), connector_key):
        raise ConnectorDisabled(f"{connector_key} is turned off by an admin")


def forced_credential_mode(conn, connector_key: Optional[str]) -> Optional[str]:
    """``owner`` or ``member`` when an admin forces one for this connector."""
    if not connector_key:
        return None
    mode = (load_policies(conn).get(connector_key) or {}).get("credential_mode")
    return mode if mode in ("owner", "member") else None

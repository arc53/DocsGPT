"""Tool management MCP server integration."""

from contextlib import ExitStack
from typing import NamedTuple, Optional
from urllib.parse import urlencode, urlparse

from flask import current_app, jsonify, make_response, redirect, request, Response
from flask_restx import Namespace, Resource, fields
from sqlalchemy import Connection

from docsgpt.agents.tools.mcp_tool import MCPOAuthManager, MCPTool, hint_fields
from docsgpt.api import api
from docsgpt.api.user.folders.service import FolderError, filing_folder, filing_owner
from docsgpt.api.user.resource_access import AccessDenied, require
from docsgpt.api.user.tasks import mcp_oauth_task
from docsgpt.api.user.team_sharing import visible_with_access
from docsgpt.api.user.tools.permission_audit import record_permission_changes
from docsgpt.api.user.tools.tool_audit import record_tool_event, record_tool_update, TOOL_CREATED
from docsgpt.api.user.tools.routes import (
    _CREDENTIALS_FOR_NEW_SERVER,
    _MCP_CREDENTIAL_AUTH_TYPES,
    _mcp_origin_changed,
    _STORED_SECRETS_UNREADABLE,
    check_oauth_mcp_owner_only,
    CODE_OAUTH_PERSONAL_ONLY,
    create_workspace,
    denied_response,
    keep_mcp_headers,
    personal_only_response,
    StoredCredentialsUnreadable,
    transform_actions,
)
from docsgpt.cache import get_redis_instance
from docsgpt.connectors.resolve import is_connectionless_member, own_connection, REMOVED_CONNECTION_KEY
from docsgpt.connectors.team import (
    ACCOUNT_ALREADY_CONNECTED,
    authorize_connection,
    CONNECTION_NOT_FOUND,
    ConnectionAccess,
    ConnectionDenied,
    creation_owner,
)
from docsgpt.core.url_validation import SSRFError, validate_url
from docsgpt.guardrails import tool_descriptions
from docsgpt.security.encryption import (
    CredentialDecryptionError,
    encrypt_tool_credentials,
    load_tool_credentials,
)
from docsgpt.storage.db.repositories.connector_sessions import (
    ConnectorSessionsRepository,
)
from docsgpt.storage.db.repositories.folders import FolderItemsRepository
from docsgpt.storage.db.repositories.user_tool_preferences import UserToolPreferencesRepository
from docsgpt.storage.db.repositories.user_tools import UserToolsRepository
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.utils import check_required_fields
from docsgpt.workspaces.context import current_workspace, WorkspaceError
from docsgpt.workspaces.principal import is_principal_id

tools_mcp_ns = Namespace("tools", description="Tool management operations", path="/api")

_ALLOWED_TRANSPORTS = {"auto", "sse", "http"}
# Set by the checked sign-in route on the task's config, never by a client.
_SIGN_IN_KEYS = ("oauth_connected_by", "oauth_previous_connected_by", "oauth_separate_account", "oauth_tool_revision")


def _sanitize_mcp_transport(config: dict, *, default: str | None = "auto") -> str | None:
    """Normalise and validate the transport_type field.

    Strips ``command`` / ``args`` keys that are only valid for local STDIO
    transports, ``connection_id``, which only the tool executor sets
    (it picks whose MCP tokens the tool uses), who signed in for a team,
    which only a team's sign-in sets, and the note that a
    connection was removed, which only removing one writes (a save stores
    a fresh config, so it drops that note too). Pass ``default=None`` to
    defer an omitted choice until the saved server has been authorized.
    """
    transport_type = config.pop("transport_type", None)
    if transport_type is None or transport_type == "":
        transport_type = default
    if transport_type is not None:
        if not isinstance(transport_type, str) or transport_type.lower() not in _ALLOWED_TRANSPORTS:
            raise ValueError("Unsupported transport_type")
        transport_type = config["transport_type"] = transport_type.lower()
    config.pop("command", None)
    config.pop("args", None)
    config.pop("connection_id", None)
    for key in _SIGN_IN_KEYS:
        config.pop(key, None)
    config.pop(REMOVED_CONNECTION_KEY, None)
    return transport_type


def _use_saved_transport(config: dict, tool: dict | None = None) -> None:
    """Keep a saved choice for older clients. An explicit Auto always wins."""
    saved = ((tool or {}).get("config") or {}).get("transport_type")
    choice = saved.lower() if isinstance(saved, str) else "auto"
    config.setdefault("transport_type", choice if choice in _ALLOWED_TRANSPORTS else "auto")


def _extract_auth_credentials(config):
    """Build an ``auth_credentials`` dict from the raw MCP config."""
    auth_credentials = {}
    auth_type = config.get("auth_type", "none")

    if auth_type == "api_key":
        if config.get("api_key"):
            auth_credentials["api_key"] = config["api_key"]
        if config.get("api_key_header"):
            auth_credentials["api_key_header"] = config["api_key_header"]
    elif auth_type == "bearer":
        if config.get("bearer_token"):
            auth_credentials["bearer_token"] = config["bearer_token"]
    elif auth_type == "basic":
        if config.get("username"):
            auth_credentials["username"] = config["username"]
        if config.get("password"):
            auth_credentials["password"] = config["password"]

    return auth_credentials


def _credentials_changed_by(
    config: dict, before: Optional[dict], owner_id: str, conn: Optional[Connection] = None,
) -> dict:
    """The credentials a save changes, for its audit event (which names them, never shows them).

    The save keeps them off the tool's config (sealed, or on its connection),
    so a config diff can't see them. The add form sends the typed secret
    even when it matches the tool the user chooses to update. Compare each
    submitted field with the saved one. The client derives ``redirect_uri``
    and the server never stores it.

    Args:
        config: The config the request sent.
        before: The stored tool the save updates, or None for a new one.
        owner_id: The tool's owner, whose key opens its stored credentials.
        conn: The open connection to read a stored connection's credentials
            on; None reads them on a connection of their own.

    Returns:
        The changed credentials, by key.
    """
    submitted = _extract_auth_credentials(config)
    if before is None or not submitted:
        return submitted
    stored, _unreadable = _stored_mcp_credentials(before, owner_id, conn)
    return {key: value for key, value in submitted.items() if stored.get(key) != value}


def _locked_baseline(
    conn: Connection, tool_doc: dict, owner_id: str, config: dict, *, actor: str, signed_in: str | None,
) -> tuple[Optional[dict], Optional[dict]]:
    """Lock a re-saved server's tool row and read what the save's audit diffs against.

    Called in the save's transaction before it rewrites the tool's connection,
    so the stored credentials are read as committed, not as this save wrote
    them, and on the save's own connection rather than a second one from the pool.

    Args:
        conn: Open connection inside the save's transaction.
        tool_doc: The tool row as read to check the save.
        owner_id: The tool's owner.
        config: The config the request sent.
        actor: User performing the save.
        signed_in: Previously connected account replaced by this sign-in, if any.

    Returns:
        ``(current, changed_credentials)``: the locked row and the credentials
        the save changes, or ``(None, None)`` after a conflicting sign-in.
    """
    current = _lock_mcp_for_save(
        UserToolsRepository(conn), tool_doc, owner_id, conn=conn, actor=actor, signed_in=signed_in,
    )
    if current is None:
        return None, None
    return current, _credentials_changed_by(config, current, owner_id, conn)


def _update_and_audit(
    conn: Connection,
    user: str,
    tool_doc: dict,
    owner_id: str,
    fields_out: dict,
    baseline: tuple[Optional[dict], Optional[dict]],
) -> None:
    """Write a re-saved server's tool row and record what the save changed.

    Another save may have changed the row since the initial read. Compare
    both settings and action permissions with the row locked for this write
    (see :func:`_locked_baseline`). Only a successful update records events.

    Args:
        conn: Open connection inside the save's transaction.
        user: Who saves.
        tool_doc: The tool row as read to check the save.
        owner_id: The tool's owner.
        fields_out: The fields the save writes.
        baseline: What :func:`_locked_baseline` returned for the row.
    """
    repo = UserToolsRepository(conn)
    current, changed_credentials = baseline
    written = current is not None and repo.update(str(tool_doc["id"]), owner_id, fields_out)
    if not written:
        raise _MCPToolChanged
    record_permission_changes(conn, actor=user, before=current, after=fields_out)
    record_tool_update(conn, actor=user, before=current, written=fields_out, submitted_config=changed_credentials)


class InvalidServerUrl(ValueError):
    """The MCP server URL is refused by the outbound URL check; the message is safe to show the user."""


def _validate_mcp_server_url(config: dict) -> None:
    """Validate the server_url in an MCP config to prevent SSRF.

    Raises:
        ValueError: If the URL is missing.
        InvalidServerUrl: If it points to a blocked address.
    """
    server_url = (config.get("server_url") or "").strip()
    if not server_url:
        raise ValueError("server_url is required")
    try:
        validate_url(server_url)
    except SSRFError as exc:
        raise InvalidServerUrl(f"Invalid server URL: {exc}") from exc
    config["server_url"] = server_url


def _check_server_choice(data: dict, user: str, owner_id: str, tool: Optional[dict]) -> None:
    """Check an explicit response to a personal server match.

    Args:
        data: The request, including the selected tool ID for an update.
        user: Person adding the server.
        owner_id: Owner resolved by the normal tool and workspace access checks.
        tool: The selected tool, checked again when locked for the write.

    Raises:
        ValueError: A conflicting choice or a selection no longer at this address.
    """
    choice = data.get("on_duplicate")
    if choice is None:
        return
    if user == owner_id and not is_principal_id(owner_id):
        if choice == "create" and not data.get("id"):
            return
        if choice == "update" and tool is not None:
            url = (tool.get("config") or {}).get("server_url")
            if tool["name"] == "mcp_tool" and url and url.strip() == data["config"]["server_url"]:
                return
    raise ValueError("Invalid MCP server choice")


def _needs_new_account(data: dict, tool: Optional[dict]) -> bool:
    """Whether this choice needs an independent connection and fresh credentials.

    Args:
        data: The requested configuration and personal server choice.
        tool: The selected tool, if updating one.

    Returns:
        True for a separate copy or a selected tool changing how it authenticates.
    """
    if data.get("on_duplicate") == "create":
        return True
    if data.get("on_duplicate") != "update" or tool is None:
        return False
    auth = data["config"].get("auth_type", "none")
    if auth == "oauth" and not tool.get("connection_id"):
        return True
    return (tool.get("config") or {}).get("auth_type", "none") != auth


def _server_conflict(repo: UserToolsRepository, owner_id: str, server_url: str) -> Optional[Response]:
    """Ask which personal server to save before touching any tool or connection.

    Args:
        repo: Tool repository in the current transaction.
        owner_id: Personal owner of the server.
        server_url: Full address being added.

    Returns:
        A conflict naming the matching tools, or None for a new address.
    """
    matches = repo.find_mcp_servers(owner_id, server_url)
    if not matches:
        return None
    return make_response(jsonify({"success": False, "code": "mcp_server_exists", "matches": matches}), 409)


def _invalid_server_url_response(exc: InvalidServerUrl):
    """400 naming why the URL was refused, as ``error`` and as ``message`` (what the dialog shows)."""
    return make_response(jsonify({"success": False, "error": str(exc), "message": str(exc)}), 400)


def _url_parameters_error(config: dict):
    """A 400 when the URL is at a preset's server and lacks a parameter the preset needs, else None.

    Supabase's preset needs a project ref, so no connection reaches every
    project the account can see; see :func:`catalog.check_url_parameters`.
    """
    from docsgpt.connectors import catalog

    try:
        catalog.check_url_parameters((config.get("server_url") or "").strip())
    except catalog.UrlParametersRequired as exc:
        return make_response(
            jsonify({"success": False, "error": str(exc), "message": str(exc), "code": "url_parameters"}), 400,
        )
    return None


def _mcp_connection_revision(
    user: str, config: dict, auth_type: str, existing_doc: Optional[dict] = None,
) -> dict | None:
    """Capture the no-auth connection revision before remote discovery.

    A connection can be disconnected while discovery is in flight. The save
    transaction uses this revision to avoid overwriting that newer action.
    """
    if auth_type != "none":
        return None
    from docsgpt.connectors import catalog

    base = catalog.base_url(config.get("server_url"))
    if not base:
        return None
    host = base.split("://")[-1]
    with db_readonly() as conn:
        repo = ConnectorSessionsRepository(conn)
        previous = _previous_connection(conn, existing_doc, config, user)
        row = repo.get(previous) if previous else repo.find_account(
            user,
            "custom_mcp",
            server_url=base,
            account_label=host,
        )
    if row is None:
        return None
    return {
        "id": str(row["id"]),
        "status": row.get("status"),
        "updated_at": row["updated_at"],
    }


def _mcp_connection(
    conn: Connection,
    user: str,
    config: dict,
    auth_type: str,
    auth_credentials: dict,
    display_name: str,
    no_auth_revision: dict | None = None,
    *,
    existing_doc: Optional[dict] = None,
    separate: bool = False,
) -> str | None:
    """The connection an MCP tool runs with; created on first save.

    OAuth servers already have one (the sign-in stored its tokens there).
    Key, bearer and basic auth store their secret on a connection; servers
    with no auth get a credential-less connection so they still appear on
    the Connectors page. Saving restores an existing no-auth connection
    after successful discovery, unless its captured revision changed while
    discovery was running. The caller owns the transaction so connection
    recovery and tool persistence commit or roll back together. A personal
    "Create new" (``separate``) gets a connection of its own. If encryption
    settings prevent that, the secret stays on the tool. Edits prefer the
    saved tool's matching connection.
    """
    from docsgpt.connectors import catalog, service

    base = catalog.base_url(config.get("server_url"))
    if not base:
        return None
    previous = None if separate else _previous_connection(conn, existing_doc, config, user)
    if auth_type == "oauth":
        if previous:
            return previous
        row = service._mcp_row(conn, user, base, None)
        return str(row["id"]) if row else None
    definition = catalog.get_definition("custom_mcp")
    host = base.split("://")[-1]
    repo = ConnectorSessionsRepository(conn)
    account = repo.get(previous) if previous else None
    try:
        if auth_credentials:
            if account:
                try:
                    separate = service.read_secrets(account).get("credentials") != auth_credentials
                except CredentialDecryptionError:
                    separate = True
            row, _ = service.create_api_key_connection(
                conn, user, definition, auth_credentials, server_url=base, display_name=display_name,
                label=account.get("account_label") if account and not separate else None, separate=separate,
            )
        elif separate:
            row = repo.create_separate(
                user, "custom_mcp", connector_key="custom_mcp", auth_kind="none",
                display_name=display_name, account_label=host, server_url=base,
            )
        else:
            row = account or repo.find_account(user, "custom_mcp", server_url=base, account_label=host)
            if row is None:
                row = repo.create(
                    user, "custom_mcp", connector_key="custom_mcp", auth_kind="none",
                    display_name=display_name, account_label=host, server_url=base,
                )
            elif (
                no_auth_revision
                and str(row["id"]) == str(no_auth_revision["id"])
                and no_auth_revision.get("status") != service.STATUS_CONNECTED
            ):
                repo.update_if_revision(
                    str(row["id"]),
                    no_auth_revision["updated_at"],
                    {"status": service.STATUS_CONNECTED, "last_error": None},
                )
    except service.EncryptionKeyNotConfigured:
        return None if separate else previous
    return str(row["id"]) if row else previous


def _previous_connection(
    conn: Connection,
    existing_doc: dict | None,
    config: dict,
    owner_id: str,
) -> str | None:
    """The saved tool's connection, kept only while the server is unchanged.

    An edit that cannot resolve a connection of its own (the default
    encryption key blocks storing a new secret) must not carry the old
    one over to a different server (its key would be sent there), to a
    connection the tool's owner does not own, or to one that signs in
    another way.
    """
    from docsgpt.connectors import catalog

    connection_id = (existing_doc or {}).get("connection_id")
    base = catalog.base_url(config.get("server_url"))
    if not connection_id or not base:
        return None
    row = ConnectorSessionsRepository(conn).get_for_user(str(connection_id), owner_id)
    if row is None or catalog.base_url(row.get("server_url")) != base:
        return None
    wanted = {"oauth": "mcp_oauth", "none": "none"}.get(config.get("auth_type") or "none", "api_key")
    if (row.get("auth_kind") or "") != wanted:
        return None
    return str(connection_id)


def _use_tool_sign_in(config: dict, tool: dict, owner_id: str) -> None:
    """Scope discovery and its transport cache to the saved server's verified account.

    Args:
        config: Temporary discovery config. Never persist the connection ID here.
        tool: The server being edited.
        owner_id: The owner of the saved tool.
    """
    if not tool.get("connection_id"):
        return
    with db_readonly() as conn:
        connection_id = _previous_connection(conn, tool, config, owner_id)
    if connection_id:
        config["connection_id"] = connection_id


def _mcp_policy_error(config: dict):
    """A 403 when an admin turned this MCP server's connector off, else None.

    A preset's own switch applies to its server; any other server is a
    custom connector and needs "Allow custom MCP servers".
    """
    from docsgpt.connectors import catalog, service

    preset = catalog.preset_for_url(config.get("server_url"))
    key = preset.key if preset else "custom_mcp"
    try:
        with db_readonly() as conn:
            service.ensure_connector_allowed(conn, key)
    except service.ConnectorDisabled:
        return make_response(
            jsonify({"success": False, "error": "This MCP server is turned off by an admin", "code": "disabled"}),
            403,
        )
    except Exception:
        # Fail closed: a server whose admin switch cannot be read is not contacted.
        current_app.logger.warning("Could not read connector policies", exc_info=True)
        return make_response(
            jsonify({"success": False, "error": "Could not check whether this MCP server is allowed"}),
            503,
        )
    return None


_MCP_REQUIRED_CREDENTIALS = {
    "api_key": ("api_key",),
    "bearer": ("bearer_token",),
    "basic": ("username", "password"),
}


def _stored_mcp_credentials(
    existing_doc: dict, owner_id: str, conn: Optional[Connection] = None,
) -> tuple[dict, bool]:
    """The secrets a saved MCP tool authenticates with, for reuse on an edit.

    A legacy tool keeps them encrypted in its config; a connection-backed one
    on its key-based connection, read only while that connection is the
    owner's and was stored for the tool's own server.

    Args:
        existing_doc: The stored ``user_tools`` row.
        owner_id: The tool's owner.
        conn: The open connection to read the connection row on (a save's
            transaction); None reads it on a connection of its own.

    Returns:
        ``(credentials, unreadable)``.  ``unreadable`` reports a stored blob no
        available key opens, so a save that would keep a value from it can be
        refused while a complete re-entry still replaces it.
    """
    from docsgpt.connectors import catalog, service

    existing_config = existing_doc.get("config") or {}
    if existing_config.get("encrypted_credentials"):
        try:
            return load_tool_credentials(existing_config["encrypted_credentials"], owner_id), False
        except CredentialDecryptionError:
            return {}, True
    connection_id = existing_doc.get("connection_id")
    if not connection_id:
        return {}, False
    if conn is not None:
        row = ConnectorSessionsRepository(conn).get_for_user(str(connection_id), owner_id)
    else:
        with db_readonly() as read_conn:
            row = ConnectorSessionsRepository(read_conn).get_for_user(str(connection_id), owner_id)
    if (
        row is None
        or (row.get("auth_kind") or "") != "api_key"
        or catalog.base_url(row.get("server_url")) != catalog.base_url(existing_config.get("server_url"))
    ):
        return {}, False
    try:
        return service.get_credentials(row), False
    except service.ConnectionUnavailable:
        return {}, False


def _mcp_save_conflict():
    return make_response(
        jsonify({"success": False, "error": "The MCP connection changed. Reload it and try again."}), 409,
    )


class _MCPToolChanged(Exception):
    """The selected tool disappeared or changed connections during discovery."""


class _MCPSelectionChanged(_MCPToolChanged):
    """The selected server or its account is no longer available."""


def _lock_mcp_for_save(
    repo: UserToolsRepository, previous: dict, owner_id: str, *, conn: Connection, actor: str, signed_in: str | None,
) -> dict | None:
    """Get current permissions and pins after discovery, holding the row lock through update and audit.

    Args:
        repo: Repository in the save transaction.
        previous: Tool selected by ID or by the matching connection.
        owner_id: Owner of the selected tool.
        conn: Save transaction.
        actor: User performing the save.
        signed_in: Connection for an already completed OAuth handshake, if any.

    Returns:
        The locked tool, or None to commit the approval reset and report a configuration conflict.

    Raises:
        _MCPToolChanged: The original connection can no longer be updated safely.
    """
    current = repo.get(str(previous["id"]), owner_id, for_update=True)
    if (
        current is None
        or current.get("name") != "mcp_tool"
        or current.get("connection_id") != previous.get("connection_id")
    ):
        raise _MCPSelectionChanged
    if current.get("config") == previous.get("config"):
        return current
    if not signed_in or str(current.get("connection_id")) != signed_in:
        raise _MCPToolChanged

    _reset_replaced_writes(conn, repo, current, owner_id, actor)
    return None


def _reset_replaced_writes(conn, repo: UserToolsRepository, current: dict, owner_id: str, actor: str) -> None:
    """Keep the current configuration and revoke automatic writes after a conflicting sign-in."""
    # OAuth committed the new identity before discovery. Keep the concurrent edit, but
    # never let the replacement account use a write grant from the previous identity.
    from docsgpt.connectors.permissions import apply_default_permissions, tool_actions

    reset = {"actions": apply_default_permissions("mcp_tool", tool_actions(current))}
    repo.update(str(current["id"]), owner_id, reset)
    record_permission_changes(conn, actor=actor, before=current, after=reset)


def _existing_mcp_context(tool_id, user, config):
    """Resolve the stored MCP tool a test/save refers to, and its credentials.

    With no ``tool_id`` the caller acts on a new server in the request's
    workspace: their own in Personal, the team's (owned by its principal) in a
    team, where they need Editor and can't add a server they sign in to (a
    team has no connections in v1). With one, the caller needs
    ``edit_credentials`` on that tool and everything runs as its owner.
    Stored secrets are write-only, so an empty secret field reuses the stored one (on the tool, or on its key-based connection) while the
    origin (scheme, host, port) is unchanged; a new origin never inherits them.
    A server that is or would become OAuth is the owner's alone (its tokens
    are the owner's sign-in).

    Returns:
        ``(existing_doc, owner_id, is_owner, moved, credentials)``, or a Flask
        response (404 / 400 / 403) to return as is.

    Raises:
        AccessDenied: the caller can't see the tool (404), can't change its
            credentials (403), or isn't the owner of an OAuth server (403).
        StoredCredentialsUnreadable: the stored blob cannot be opened and the
            save would have to keep a secret from it.
        WorkspaceError: a new server in a team the caller isn't in (404) or is
            only a Viewer of (403).
    """
    auth_credentials = _extract_auth_credentials(config)
    if not tool_id:
        _use_saved_transport(config)
        with db_readonly() as conn:
            workspace = create_workspace(conn)
        if workspace.is_team and (config.get("auth_type") or "none") == "oauth":
            return personal_only_response(CODE_OAUTH_PERSONAL_ONLY)
        owner_id, _created_by = workspace.owner_for_create(user)
        return None, owner_id, True, False, auth_credentials
    with db_readonly() as conn:
        ra = require(conn, "tool", tool_id, user, "edit_credentials")
        existing_doc = UserToolsRepository(conn).get_any(ra.resource_id, ra.owner_id)
    if not existing_doc or existing_doc.get("name") != "mcp_tool":
        return make_response(
            jsonify({"success": False, "message": "Tool not found or access denied"}), 404,
        )
    existing_config = existing_doc.get("config") or {}
    check_oauth_mcp_owner_only(ra, existing_config, config)
    _use_saved_transport(config, existing_doc)
    moved = _mcp_origin_changed(config, existing_config)
    auth_type = config.get("auth_type", "none")
    new_secret_keys = set(auth_credentials) - {"api_key_header"}
    if moved and auth_type in _MCP_CREDENTIAL_AUTH_TYPES and not new_secret_keys:
        return make_response(
            jsonify({"success": False, "message": _CREDENTIALS_FOR_NEW_SERVER}), 400
        )
    credentials = dict(auth_credentials)
    stored, unreadable = ({}, False) if moved else _stored_mcp_credentials(existing_doc, ra.owner_id)
    if unreadable and auth_type in _MCP_CREDENTIAL_AUTH_TYPES:
        missing = [key for key in _MCP_REQUIRED_CREDENTIALS[auth_type] if not credentials.get(key)]
        if missing:
            raise StoredCredentialsUnreadable(_STORED_SECRETS_UNREADABLE)
    if stored:
        credentials = {**stored, **auth_credentials}
    if auth_type != "oauth" or existing_doc.get("connection_id"):
        keep_mcp_headers(config, existing_config)
    return existing_doc, ra.owner_id, ra.access == "owner", moved, credentials


def _mcp_filing(data: dict, user: str, owner_id: str):
    """Where a save asks to file its MCP server, checked before the server is contacted.

    A new server is filed in the tree it lands in (the caller's own, or the
    team's); an existing one by the tool's own rule: a team's server in the
    team's tree, anyone else's in the caller's own, and only by someone who
    may move it between folders.

    Args:
        data: The request body; only a present ``folder_id`` files (``null`` unfiles an existing server).
        user: The caller.
        owner_id: The server's owner (the new server's, or the stored one's).

    Returns:
        ``(tree_owner, folder_id)``, or None when the body names no folder.

    Raises:
        FolderError: 404 ``folder_not_found`` when the folder isn't in that tree.
        AccessDenied: the caller may not move the existing server between folders.
    """
    if "folder_id" not in data:
        return None
    with db_readonly() as conn:
        if not data.get("id"):
            return owner_id, filing_folder(conn, owner_id, data["folder_id"])
        tree_owner = filing_owner(require(conn, "tool", data["id"], user, "move_folder"), user)
        return tree_owner, filing_folder(conn, tree_owner, data["folder_id"])


class TeamSignIn(NamedTuple):
    """A sign-in to an MCP server for the team the workspace header names.

    Attributes:
        owner_id: The team's principal: it owns the connection and its tokens.
        access: The Admin's access to the connection being reconnected, or None for a new one.
    """

    owner_id: str
    access: Optional[ConnectionAccess]

    @property
    def connection_id(self) -> Optional[str]:
        """The connection being reconnected, if any."""
        return str(self.access.row["id"]) if self.access is not None else None


def _team_sign_in(data: dict, user: str, config: dict):
    """Whether a test/save signs in to a server for the team, checked.

    Only a new sign-in server asks for it (``owner=team``, no stored
    ``id``); an Admin of the header's team signs in, and ``connection_id``
    names the team's connection to that server being reconnected.

    Args:
        data: The request body.
        user: The caller.
        config: The sanitised MCP config.

    Returns:
        A :class:`TeamSignIn`, None for anything else, or a 400 response
        when ``connection_id`` signs in to another server.

    Raises:
        WorkspaceError: 400 ``invalid_owner`` / ``team_workspace_required``,
            404 outside the team, 403 ``workspace_role_required`` below Admin.
        ConnectionDenied: 404 ``connection_not_found`` (not this team's
            connection), 403 ``connection_admin_required``.
    """
    from docsgpt.connectors import catalog, service

    if data.get("id") or (config.get("auth_type") or "none") != "oauth" or not data.get("owner"):
        return None
    with db_readonly() as conn:
        owner_id, connected_by = creation_owner(conn, user, data.get("owner"))
        if connected_by is None:
            return None
        connection_id = data.get("connection_id")
        if not connection_id:
            _use_saved_transport(config)
            return TeamSignIn(owner_id, None)
        access = authorize_connection(conn, str(connection_id), user, "manage")
        if not access.is_team or access.owner_id != owner_id:
            raise ConnectionDenied(404, CONNECTION_NOT_FOUND, "Connection not found")
        if access.row.get("provider") != service.mcp_provider(catalog.base_url(config.get("server_url"))):
            message = "This connection signs in to another server"
            return make_response(jsonify({"success": False, "error": message, "message": message}), 400)
        if "transport_type" not in config or "headers" not in config:
            tools = ConnectorSessionsRepository(conn).list_tools(str(connection_id))
            saved = next((t for t in tools if t.get("name") == "mcp_tool" and t.get("user_id") == owner_id), None)
            _use_saved_transport(config, saved)
            if saved:
                keep_mcp_headers(config, saved.get("config") or {})
    return TeamSignIn(owner_id, access)


def _start_team_sign_in(config: dict, user: str, team: TeamSignIn):
    """Start a fresh sign-in for the team, followed by ``user`` alone.

    A stored sign-in never answers it: reconnecting means signing in again.
    A new one is refused (409 ``account_already_connected``) while the team
    holds a sign-in for that server; it is reconnected instead.

    Args:
        config: The sanitised MCP config.
        user: The Admin signing in.
        team: The checked :class:`TeamSignIn`.

    Returns:
        The Flask response: ``{success: false, requires_oauth: true, task_id}``.
    """
    from docsgpt.connectors import catalog, service

    task_config = config.copy()
    if team.access is None:
        with db_readonly() as conn:
            existing = ConnectorSessionsRepository(conn).get_by_user_provider(
                team.owner_id, service.mcp_provider(catalog.base_url(config.get("server_url"))),
            )
        if existing is not None and service.has_credentials(existing):
            return make_response(jsonify({
                "success": False, "error": ACCOUNT_ALREADY_CONNECTED, "connection_id": str(existing["id"]),
                "message": "The team is already signed in to this server. Reconnect it instead.",
            }), 409)
    else:
        task_config["connection_id"] = team.connection_id
        task_config["oauth_previous_connected_by"] = team.access.connected_by
        with db_readonly() as conn:
            tool = UserToolsRepository(conn).mcp_by_connection(team.owner_id, team.connection_id)
        task_config["oauth_tool_revision"] = (tool or {}).get("tool_revision")
    task_id = mcp_oauth_task.delay(task_config, team.owner_id, user).id
    # Only the Admin who started it cancels it, and its events are theirs.
    MCPOAuthManager(get_redis_instance()).register_task(task_id, user)
    return make_response(jsonify({"success": False, "requires_oauth": True, "task_id": task_id}), 200)


def _team_signed_in_connection(conn: Connection, team: TeamSignIn, user: str, config: dict, result: dict):
    """The team's connection a finished sign-in wrote, when it is the one ``user`` signed in to.

    Args:
        conn: Open connection.
        team: The checked :class:`TeamSignIn`.
        user: The Admin saving.
        config: The MCP config being saved.
        result: The sign-in's ``completed`` status, read from ``user``'s stream.

    Returns:
        The ``connector_sessions`` row, or None.
    """
    from docsgpt.connectors import catalog, service

    connection_id = result.get("connection_id")
    if not connection_id or (team.connection_id and str(connection_id) != team.connection_id):
        return None
    row = ConnectorSessionsRepository(conn).get(str(connection_id))
    if (
        row is None
        or row.get("user_id") != team.owner_id
        or row.get("connected_by") != user
        or row.get("provider") != service.mcp_provider(catalog.base_url(config.get("server_url")))
    ):
        return None
    return row


def _audit_team_sign_in(conn: Connection, user: str, team: TeamSignIn, row: dict, result: dict) -> None:
    """Record a team's new or reconnected MCP sign-in on the team's audit trail."""
    from docsgpt.api.connector.connections import audit_team_connection

    if result.get("reconnect_audited"):
        # The token writer already audited this sign-in, even if a later tool save fails.
        return
    if team.access is None and not result.get("reconnected") and not result.get("previous_connected_by"):
        audit_team_connection(
            conn, user, "team.connection_added", row,
            connector_key=row.get("connector_key"), account_label=row.get("account_label"),
        )
        return
    previous = result.get("previous_connected_by")
    audit_team_connection(
        conn, user, "team.connection_reconnected", row, replaced=previous != user, previous_connected_by=previous,
    )


@tools_mcp_ns.route("/mcp_server/test")
class TestMCPServerConfig(Resource):
    @api.expect(
        api.model(
            "MCPServerTestModel",
            {
                "id": fields.String(
                    required=False,
                    description="Stored tool to test with (empty secrets reuse its stored ones)",
                ),
                "on_duplicate": fields.String(
                    enum=["create", "update"],
                    description="For a matching personal sign-in server, sign in separately or use the selected id.",
                ),
                "config": fields.Raw(
                    required=True, description="MCP server configuration to test"
                ),
                "owner": fields.String(
                    required=False,
                    description="team: sign in to a new sign-in server for the team the workspace header names "
                    "(Admins); the sign-in's events, cancel and status are the caller's",
                ),
                "connection_id": fields.String(
                    required=False, description="With owner=team: the team's connection to this server to reconnect",
                ),
            },
        )
    )
    @api.doc(
        description=(
            "Test MCP server connection with provided configuration. A matching personal OAuth server returns "
            "409 mcp_server_exists before sign-in. Send the same choice to test and save. "
            "A failed test carries `hint: try_sse_transport` when transport_type is auto and the address "
            "ends in /sse: the server may need transport_type sse. Saving returns the same hint. "
            "With owner=team on a sign-in server "
            "(Admins of the header's team), always starts a fresh sign-in for the team: "
            "{requires_oauth, task_id}; 409 account_already_connected {connection_id} when the team is "
            "already signed in to that server (reconnect it with connection_id instead)."
        )
    )
    def post(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        data = request.get_json()

        required_fields = ["config"]
        missing_fields = check_required_fields(data, required_fields)
        if missing_fields:
            return missing_fields
        try:
            config = data["config"]
            try:
                _sanitize_mcp_transport(config, default=None)
            except ValueError:
                return make_response(
                    jsonify({"success": False, "error": "Unsupported transport_type"}),
                    400,
                )

            _validate_mcp_server_url(config)
            parameters_error = _url_parameters_error(config)
            if parameters_error is not None:
                return parameters_error
            policy_error = _mcp_policy_error(config)
            if policy_error is not None:
                return policy_error

            team = _team_sign_in(data, user, config)
            if isinstance(team, TeamSignIn):
                _check_server_choice(data, user, team.owner_id, None)
                return _start_team_sign_in(config, user, team)
            if team is not None:
                return team
            ctx = _existing_mcp_context(data.get("id"), user, config)
            if not isinstance(ctx, tuple):
                return ctx
            existing_doc, owner_id, _is_owner, _moved, auth_credentials = ctx
            _check_server_choice(data, user, owner_id, existing_doc)
            separate = _needs_new_account(data, existing_doc)
            test_config = config.copy()
            test_config["auth_credentials"] = _extract_auth_credentials(config) if separate else auth_credentials
            if existing_doc is not None and not separate:
                _use_tool_sign_in(test_config, existing_doc, owner_id)
            if config.get("auth_type") == "oauth":
                if separate:
                    # Do not test, refresh or overwrite an earlier sign-in at this address.
                    test_config.pop("query_mode", None)
                    test_config["oauth_separate_account"] = True
                    task_id = mcp_oauth_task.delay(test_config, user).id
                    MCPOAuthManager(get_redis_instance()).register_task(task_id, user)
                    return make_response(jsonify({"success": False, "requires_oauth": True, "task_id": task_id}), 200)
                if existing_doc is None:
                    from docsgpt.connectors import catalog, service

                    with db_readonly() as conn:
                        conflict = _server_conflict(UserToolsRepository(conn), owner_id, config["server_url"])
                        if conflict is not None:
                            return conflict
                        # Another project at this origin may already be signed in.
                        # Only test that account. A fresh sign-in waits for Save.
                        account = service._mcp_row(conn, owner_id, catalog.base_url(config["server_url"]), None)
                    if account is not None:
                        test_config["connection_id"] = str(account["id"])
                    test_config["oauth_separate_account"] = True

            mcp_tool = MCPTool(config=test_config, user_id=owner_id)
            result = mcp_tool.test_connection()

            if result.get("requires_oauth"):
                # The caller may cancel this sign-in; nobody else can.
                MCPOAuthManager(get_redis_instance()).register_task(result.get("task_id"), user)
                safe_result = {
                    k: v
                    for k, v in result.items()
                    if k in ("success", "requires_oauth", "auth_url", "task_id")
                }
                return make_response(jsonify(safe_result), 200)

            if not result.get("success"):
                current_app.logger.error(
                    f"MCP connection test failed: {result.get('message')}"
                )
                return make_response(
                    jsonify(
                        {
                            "success": False,
                            "message": "Connection test failed",
                            "tools_count": 0,
                            **({"hint": result["hint"]} if result.get("hint") else {}),
                        }
                    ),
                    200,
                )

            safe_result = {
                "success": True,
                "message": result.get("message", "Connection successful"),
                "tools_count": result.get("tools_count", 0),
                "tools": result.get("tools", []),
            }
            return make_response(jsonify(safe_result), 200)
        except AccessDenied as e:
            return denied_response(e)
        except (WorkspaceError, ConnectionDenied) as e:
            return e.response()
        except StoredCredentialsUnreadable as e:
            return make_response(jsonify({"success": False, "error": str(e), "message": str(e)}), 400)
        except InvalidServerUrl as e:
            current_app.logger.warning(f"Invalid MCP server test request: {e}")
            return _invalid_server_url_response(e)
        except ValueError as e:
            current_app.logger.warning(f"Invalid MCP server test request: {e}")
            return make_response(
                jsonify({"success": False, "error": "Invalid MCP server configuration"}),
                400,
            )
        except Exception as e:
            current_app.logger.error(f"Error testing MCP server: {e}", exc_info=True)
            return make_response(
                jsonify({"success": False, "error": "Connection test failed"}),
                500,
            )


@tools_mcp_ns.route("/mcp_server/save")
class MCPServerSave(Resource):
    @api.expect(
        api.model(
            "MCPServerSaveModel",
            {
                "id": fields.String(
                    required=False, description="Tool ID for updates (optional)"
                ),
                "on_duplicate": fields.String(
                    enum=["create", "update"],
                    description="After a personal address match, create separately or update the selected id.",
                ),
                "displayName": fields.String(
                    required=True, description="Display name for the MCP server"
                ),
                "config": fields.Raw(
                    required=True, description="MCP server configuration"
                ),
                "status": fields.Boolean(
                    required=False, default=True, description="Tool status"
                ),
                "folder_id": fields.String(
                    required=False,
                    description="Folder to file the server in: the workspace's tree for a new server, the "
                    "tool's own tree for an existing one; null unfiles an existing server",
                ),
                "owner": fields.String(
                    required=False,
                    description="team: save a sign-in server on the team's connection the caller just signed in "
                    "to (config.oauth_task_id from /mcp_server/test with owner=team; Admins)",
                ),
                "connection_id": fields.String(
                    required=False, description="With owner=team: the team's connection that was reconnected",
                ),
            },
        )
    )
    @api.doc(
        description=(
            "Create or update MCP server with automatic tool discovery. While Admin > Guardrails warns on tool "
            "descriptions, each discovered action is scored for prompt injection and stored with "
            "`injection: {p, scorer}`; the response's `injection` is `{flagged: [names], unscored: [names]}` "
            "(null while the warnings are off). Nothing is deactivated. The response's `connection_id` is the "
            "connection the server runs on. With owner=team, the tool is the team's, on the team connection "
            "the caller's finished sign-in wrote; signing in again updates that tool. Adding an existing "
            "personal address without a choice returns 409 mcp_server_exists with matches. To continue, "
            "send on_duplicate=create without an id or on_duplicate=update with a matching id."
        )
    )
    def post(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        data = request.get_json()

        required_fields = ["displayName", "config"]
        missing_fields = check_required_fields(data, required_fields)
        if missing_fields:
            return missing_fields
        try:
            config = data["config"]
            try:
                _sanitize_mcp_transport(config, default=None)
            except ValueError:
                return make_response(
                    jsonify({"success": False, "error": "Unsupported transport_type"}),
                    400,
                )

            _validate_mcp_server_url(config)
            parameters_error = _url_parameters_error(config)
            if parameters_error is not None:
                return parameters_error
            policy_error = _mcp_policy_error(config)
            if policy_error is not None:
                return policy_error

            team = _team_sign_in(data, user, config)
            if team is not None and not isinstance(team, TeamSignIn):
                return team
            if team is not None:
                # A sign-in server for the team: the tool runs on the team's
                # connection its Admin just signed in to.
                existing_doc, owner_id, is_owner, merged_credentials = None, team.owner_id, True, {}
            else:
                # An existing id is always an update of THAT row, written as its
                # owner; it never falls through to creating a copy for the caller.
                ctx = _existing_mcp_context(data.get("id"), user, config)
                if not isinstance(ctx, tuple):
                    return ctx
                existing_doc, owner_id, is_owner, _moved, merged_credentials = ctx
            _check_server_choice(data, user, owner_id, existing_doc)
            filing = _mcp_filing(data, user, owner_id)
            # A team's server (owned by its principal) keeps a key-based secret on
            # the tool, sealed under the principal; a sign-in server is on a team connection.
            team_owned = is_principal_id(owner_id)
            auth_type = config.get("auth_type", "none")
            separate = _needs_new_account(data, existing_doc)
            if separate:
                merged_credentials = _extract_auth_credentials(config)
            mcp_config = config.copy()
            mcp_config["auth_credentials"] = merged_credentials
            personal_add = not team_owned and existing_doc is None
            if personal_add and not separate:
                with db_readonly() as conn:
                    conflict = _server_conflict(UserToolsRepository(conn), owner_id, config["server_url"])
                if conflict is not None:
                    return conflict
            connection_revision = (
                None if team_owned or separate else _mcp_connection_revision(owner_id, config, auth_type, existing_doc)
            )
            oauth_result: dict = {}

            if team is not None and not config.get("oauth_task_id"):
                return make_response(
                    jsonify({"success": False, "error": "Sign in to this server for the team first."}), 400,
                )
            if auth_type == "oauth" and not config.get("oauth_task_id"):
                if separate:
                    return make_response(jsonify({"success": False, "error": "Sign in to a new account first."}), 400)
                if existing_doc is not None:
                    _use_tool_sign_in(mcp_config, existing_doc, owner_id)
                # Only the owner reaches here for an existing server (see
                # ``_existing_mcp_context``). No new handshake: they signed in
                # to this server before, so its stored tokens answer the
                # discovery, and the save below still needs that connection.
                try:
                    mcp_tool = MCPTool(config=mcp_config, user_id=owner_id)
                    mcp_tool.discover_tools()
                    actions_metadata = mcp_tool.get_actions_metadata()
                except Exception as e:
                    return make_response(
                        jsonify(
                            {
                                "success": False,
                                "error": "Connection not authorized. Please complete the OAuth authorization first.",
                                **hint_fields(e),
                            }
                        ),
                        400,
                    )
            elif auth_type == "oauth":
                redis_client = get_redis_instance()
                manager = MCPOAuthManager(redis_client)
                # Read from the caller's own stream: a sign-in someone else started is not theirs to save.
                result = manager.get_oauth_status(
                    config["oauth_task_id"], user
                )
                oauth_result = result
                if not result.get("status") == "completed":
                    return make_response(
                        jsonify(
                            {
                                "success": False,
                                "error": "OAuth failed or not completed. Please try authorizing again.",
                            }
                        ),
                        400,
                    )
                actions_metadata = result.get("tools", [])
            elif auth_type == "none" or merged_credentials:
                if existing_doc is not None and not separate:
                    _use_tool_sign_in(mcp_config, existing_doc, owner_id)
                mcp_tool = MCPTool(config=mcp_config, user_id=owner_id)
                mcp_tool.discover_tools()
                actions_metadata = mcp_tool.get_actions_metadata()
            else:
                raise Exception(
                    "No valid credentials provided for the selected authentication type"
                )
            storage_config = config.copy()

            if merged_credentials:
                storage_config["encrypted_credentials"] = encrypt_tool_credentials(
                    merged_credentials, owner_id
                )

            for field in [
                "api_key",
                "bearer_token",
                "username",
                "password",
                "api_key_header",
                "redirect_uri",
            ]:
                storage_config.pop(field, None)
            from docsgpt.connectors import catalog, service
            from docsgpt.connectors.permissions import apply_default_permissions, mcp_actions_for_save

            # Scored as read, so a re-save of an unchanged server is a cache hit; warn only.
            description_scan = tool_descriptions.score_actions(actions_metadata)
            # A preset with more tools than a model takes at once starts with its core ones on.
            preset = catalog.preset_for_url(storage_config.get("server_url"))
            transformed_actions = apply_default_permissions(
                "mcp_tool", transform_actions(actions_metadata), preset.default_actions if preset else (),
            )

            display_name = data["displayName"]
            description = f"MCP Server: {storage_config.get('server_url', 'Unknown')}"
            status_bool = bool(data.get("status", True))
            updated_message = (
                f"MCP server updated successfully! Discovered {len(transformed_actions)} tools."
            )
            # Release a staged sign-in on rollback, including a failure at commit.
            with ExitStack() as sign_in, db_session() as conn:
                # The connection is the owner's: an editor's save stores the
                # secret on the owner's account, as the tool runs as its owner.
                # Connection recovery and tool persistence share this transaction.
                repo = UserToolsRepository(conn)
                if personal_add:
                    # Discovery runs without a lock. Another first save may have finished since the check above.
                    repo.lock_server_save(owner_id, config["server_url"])
                    if not separate:
                        conflict = _server_conflict(repo, owner_id, config["server_url"])
                        if conflict is not None:
                            return conflict
                if existing_doc is not None:
                    # A separate account stays staged until this save succeeds.
                    signed_in = None
                    if oauth_result and not separate and not oauth_result.get("separate_account"):
                        signed_in = _previous_connection(conn, existing_doc, storage_config, owner_id)
                    baseline = _locked_baseline(
                        conn, existing_doc, owner_id, config, actor=user, signed_in=signed_in,
                    )
                    if baseline[0] is None:
                        return _mcp_save_conflict()
                    _check_server_choice(data, user, owner_id, baseline[0])
                    if data.get("on_duplicate") == "update" and (
                        _needs_new_account(data, baseline[0]) != separate
                        or baseline[0].get("connection_id") != existing_doc.get("connection_id")
                    ):
                        raise ValueError("The selected server's account changed")
                team_row = None
                if team is not None:
                    team_row = _team_signed_in_connection(conn, team, user, storage_config, oauth_result)
                    connection_id = str(team_row["id"]) if team_row is not None else None
                elif oauth_result.get("separate_account") is True:
                    if not (personal_add or separate):
                        raise ValueError("Use the selected sign-in when saving")
                    # A concurrent add can finish sign-in after another tab
                    # saved this address. Claim tokens only after the locked check.
                    credentials = sign_in.enter_context(
                        manager.reserve_account(config["oauth_task_id"], user, config["server_url"])
                    )
                    connection_id = (
                        service.create_mcp_account(conn, user, config["server_url"], credentials)
                        if credentials else None
                    )
                elif auth_type == "oauth" and separate:
                    connection_id = None
                else:
                    connection_id = None if team_owned else _mcp_connection(
                        conn,
                        owner_id,
                        storage_config,
                        auth_type,
                        merged_credentials,
                        display_name,
                        connection_revision,
                        existing_doc=existing_doc,
                        separate=separate,
                    )
                if auth_type == "oauth" and not connection_id:
                    # A sign-in server's tokens live on its connection. Without one
                    # (it was removed, and a client cached before that answered the
                    # discovery) the tool would be saved unconnected.
                    return make_response(
                        jsonify({
                            "success": False,
                            "error": "Not signed in to this server. Sign in again to connect it.",
                        }),
                        400,
                    )
                if connection_id and auth_type != "oauth":
                    # The secret lives on the connection only.
                    storage_config.pop("encrypted_credentials", None)
                fields_out = {
                    "display_name": display_name,
                    "custom_name": display_name,
                    "description": description,
                    "config": storage_config,
                    "connection_id": connection_id,
                }
                if existing_doc is not None:
                    # ``status`` is the owner's own chat switch; an editor's
                    # save doesn't flip it.
                    if is_owner and (data.get("on_duplicate") != "update" or "status" in data):
                        fields_out["status"] = status_bool
                    fields_out["actions"] = mcp_actions_for_save(baseline[0], storage_config, transformed_actions)
                    _update_and_audit(conn, user, existing_doc, owner_id, fields_out, baseline)
                    saved_id = str(existing_doc["id"])
                    response_data = {
                        "success": True,
                        "id": saved_id,
                        "message": updated_message,
                        "tools_count": len(transformed_actions),
                    }
                else:
                    if not team_owned:
                        # A team server's ``status`` stays off: each member switches it
                        # into their own chats (the creator's choice is set below).
                        fields_out["status"] = status_bool
                    team_tool = None
                    if team is not None:
                        team_tool = repo.mcp_by_connection(owner_id, connection_id, for_update=True)
                        # A missing baseline during an interrupted setup is different from
                        # a tool disappearing after the Admin started this reconnect.
                        if "tool_revision" in oauth_result:
                            current_revision = (team_tool or {}).get("tool_revision")
                            if current_revision != oauth_result["tool_revision"]:
                                if team_tool is None:
                                    raise _MCPToolChanged
                                _reset_replaced_writes(conn, repo, team_tool, owner_id, user)
                                return _mcp_save_conflict()
                        elif team_tool is None and (
                            team.connection_id or oauth_result.get("reconnected") or oauth_result.get("previous_connected_by")
                        ):
                            # Older completed tasks carry no snapshot. Retry with a fresh sign-in.
                            raise _MCPToolChanged
                    if team_tool is not None:
                        baseline = (team_tool, _credentials_changed_by(config, team_tool, owner_id, conn))
                        fields_out["actions"] = mcp_actions_for_save(
                            team_tool, storage_config, transformed_actions,
                        )
                        _update_and_audit(conn, user, team_tool, owner_id, fields_out, baseline)
                        saved_id = str(team_tool["id"])
                        response_data = {
                            "success": True,
                            "id": saved_id,
                            "message": updated_message,
                            "tools_count": len(transformed_actions),
                        }
                    else:
                        created = repo.create(
                            owner_id, "mcp_tool",
                            config=storage_config,
                            custom_name=display_name,
                            display_name=display_name,
                            description=description,
                            config_requirements={},
                            actions=transformed_actions,
                            status=status_bool and not team_owned,
                            connection_id=connection_id,
                            created_by=user,
                        )
                        saved_id = str(created["id"])
                        record_tool_event(conn, TOOL_CREATED, actor=user, tool=created)
                        response_data = {
                            "success": True,
                            "id": saved_id,
                            "message": f"MCP server created successfully! Discovered {len(transformed_actions)} tools.",
                            "tools_count": len(transformed_actions),
                        }
                    if team_owned and status_bool:
                        UserToolPreferencesRepository(conn).set_in_chat(user, saved_id, True)
                # Only a successfully persisted tool may update the project used for rebuilding it.
                service.remember_url_parameters(conn, connection_id, storage_config.get("server_url"))
                if filing is not None and (existing_doc is not None or filing[1]):
                    FolderItemsRepository(conn).file(filing[0], "tool", saved_id, filing[1])
                if team_row is not None:
                    _audit_team_sign_in(conn, user, team, team_row, oauth_result)
            response_data["injection"] = description_scan
            response_data["connection_id"] = connection_id
            return make_response(jsonify(response_data), 200)
        except _MCPToolChanged as exc:
            # Preserve the duplicate chooser's invalid-selection response.
            if isinstance(exc, _MCPSelectionChanged) and data.get("on_duplicate") == "update":
                return make_response(jsonify({"success": False, "error": "Invalid MCP server configuration"}), 400)
            return _mcp_save_conflict()
        except AccessDenied as e:
            return denied_response(e)
        except (WorkspaceError, ConnectionDenied) as e:
            return e.response()
        except FolderError as e:
            return e.response()
        except StoredCredentialsUnreadable as e:
            return make_response(jsonify({"success": False, "error": str(e), "message": str(e)}), 400)
        except InvalidServerUrl as e:
            current_app.logger.warning(f"Invalid MCP server save request: {e}")
            return _invalid_server_url_response(e)
        except ValueError as e:
            current_app.logger.warning(f"Invalid MCP server save request: {e}")
            return make_response(
                jsonify({"success": False, "error": "Invalid MCP server configuration"}),
                400,
            )
        except Exception as e:
            current_app.logger.error(f"Error saving MCP server: {e}", exc_info=True)
            return make_response(
                jsonify({"success": False, "error": "Failed to save MCP server", **hint_fields(e)}),
                500,
            )


@tools_mcp_ns.route("/mcp_server/callback")
class MCPOAuthCallback(Resource):
    @api.expect(
        api.model(
            "MCPServerCallbackModel",
            {
                "code": fields.String(required=True, description="Authorization code"),
                "state": fields.String(required=True, description="State parameter"),
                "error": fields.String(
                    required=False, description="Error message (if any)"
                ),
            },
        )
    )
    @api.doc(
        description="Handle OAuth callback by providing the authorization code and state"
    )
    def get(self):
        code = request.args.get("code")
        state = request.args.get("state")
        error = request.args.get("error")

        if error:
            params = {
                "status": "error",
                "message": f"OAuth error: {error}. Please try again and make sure to grant all requested permissions, including offline access.",
                "provider": "mcp_tool",
            }
            return redirect(f"/api/connectors/callback-status?{urlencode(params)}")
        if not code or not state:
            return redirect(
                "/api/connectors/callback-status?status=error&message=Authorization+code+or+state+not+provided.+Please+complete+the+authorization+process+and+make+sure+to+grant+offline+access.&provider=mcp_tool"
            )
        try:
            redis_client = get_redis_instance()
            if not redis_client:
                return redirect(
                    "/api/connectors/callback-status?status=error&message=Internal+server+error:+Redis+not+available.&provider=mcp_tool"
                )
            manager = MCPOAuthManager(redis_client)
            success = manager.handle_oauth_callback(state, code, error, iss=request.args.get("iss"))
            if success:
                return redirect(
                    "/api/connectors/callback-status?status=success&message=Authorization+code+received+successfully.+You+can+close+this+window.&provider=mcp_tool"
                )
            else:
                return redirect(
                    "/api/connectors/callback-status?status=error&message=OAuth+callback+failed.&provider=mcp_tool"
                )
        except Exception as e:
            current_app.logger.error(
                f"Error handling MCP OAuth callback: {str(e)}", exc_info=True
            )
            return redirect(
                "/api/connectors/callback-status?status=error&message=Internal+server+error.&provider=mcp_tool"
            )


@tools_mcp_ns.route("/mcp_server/oauth_cancel")
class MCPOAuthCancel(Resource):
    @api.expect(
        api.model(
            "MCPOAuthCancelModel",
            {"task_id": fields.String(required=True, description="OAuth task to cancel")},
        )
    )
    @api.doc(
        description="Cancel an MCP OAuth sign-in the caller started, so the worker stops waiting for its callback"
    )
    def post(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        data = request.get_json(silent=True) or {}
        missing_fields = check_required_fields(data, ["task_id"])
        if missing_fields:
            return missing_fields
        try:
            cancelled = MCPOAuthManager(get_redis_instance()).cancel(str(data["task_id"]), user)
        except Exception as e:
            current_app.logger.error(f"Error cancelling MCP OAuth: {e}", exc_info=True)
            return make_response(jsonify({"success": False, "error": "Failed to cancel sign-in"}), 500)
        if not cancelled:
            return make_response(jsonify({"success": False, "error": "Sign-in not found"}), 404)
        return make_response(jsonify({"success": True}), 200)


@tools_mcp_ns.route("/mcp_server/auth_status")
class MCPAuthStatus(Resource):
    @api.doc(
        description="Batch check auth status for all MCP tools. "
        "Lightweight DB-only check — no network calls to MCP servers."
    )
    def get(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        try:
            with db_readonly() as conn:
                workspace = current_workspace(conn)
                tools_repo = UserToolsRepository(conn)
                sessions_repo = ConnectorSessionsRepository(conn)
                if workspace.is_team:
                    # The team's servers, the same list its Tools page shows.
                    all_tools = tools_repo.list_for_user(workspace.owner_id)
                else:
                    all_tools = tools_repo.list_for_user(user)
                    owned_ids = {str(t["id"]) for t in all_tools}
                    # Team-shared MCP servers the caller can see run with the
                    # owner's connection, so their status is the owner's.
                    shared_ids = [
                        tid for tid in visible_with_access(conn, user, "tool") if tid not in owned_ids
                    ]
                    all_tools = all_tools + tools_repo.list_by_ids(shared_ids)
                    # A team's server never shows in Personal.
                    all_tools = [t for t in all_tools if not is_principal_id(t.get("user_id"))]
                mcp_tools = [t for t in all_tools if t.get("name") == "mcp_tool"]
                if not mcp_tools:
                    return make_response(
                        jsonify({"success": True, "statuses": {}}), 200
                    )

                from docsgpt.connectors import service

                # Read from connection status alone: status checks never
                # decrypt credentials.
                statuses: dict = {}
                for tool in mcp_tools:
                    tool_id = str(tool["id"])
                    config = tool.get("config") or {}
                    auth_type = config.get("auth_type", "none")
                    row = None
                    if is_connectionless_member(tool):
                        # A team's tool on each person's own account: the caller's sign-in, never the team's.
                        row = own_connection(conn, user, tool)
                    elif tool.get("connection_id"):
                        row = sessions_repo.get(str(tool["connection_id"]))
                    elif auth_type == "oauth" and config.get("server_url"):
                        parsed = urlparse(config["server_url"])
                        # A team-shared server signs in as its owner.
                        row = sessions_repo.get_by_user_provider(
                            tool.get("user_id") or user,
                            service.mcp_provider(f"{parsed.scheme}://{parsed.netloc}"),
                        )
                    if row is not None:
                        connected = service.normalize_status(row) == service.STATUS_CONNECTED
                        if auth_type == "oauth" or not connected:
                            statuses[tool_id] = "connected" if connected else "needs_auth"
                        else:
                            statuses[tool_id] = "configured"
                    elif auth_type == "oauth":
                        statuses[tool_id] = "needs_auth"
                    else:
                        statuses[tool_id] = "configured"

            return make_response(jsonify({"success": True, "statuses": statuses}), 200)
        except WorkspaceError as e:
            return e.response()
        except Exception as e:
            current_app.logger.error(
                "Error checking MCP auth status: %s", e, exc_info=True
            )
            return make_response(
                jsonify({"success": False, "error": "Failed to check auth status"}),
                500,
            )

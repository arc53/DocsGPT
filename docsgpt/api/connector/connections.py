"""Connectors catalog and connections API.

``/api/connectors/catalog`` lists every service DocsGPT can connect to, with
whether the server is set up for it and the caller's connection summary.
``/api/connections`` lists and manages the caller's connections, or with
``owner=team`` the connections of the team the workspace header names.
Routes about one connection go by the row's owner, never the header: a
team's connection is seen by every member, managed by its Admins and
browsed only by the Admin who connected it (``docsgpt/connectors/team.py``).
Responses never include tokens or secrets.
"""

from __future__ import annotations

from typing import Any, Callable, Optional, Union

from flask import Response, current_app, jsonify, make_response, request
from flask_restx import Namespace, Resource

import uuid

from docsgpt.api import api
from docsgpt.api.user.authz import ROLE_ADMIN, has_role
from docsgpt.api.user.sources.access import SYNC_FREQUENCIES
from docsgpt.connectors import catalog, service
from docsgpt.connectors.postgres import InvalidPostgresConnection, connection_params
from docsgpt.connectors.team import (
    ACCOUNT_ALREADY_CONNECTED,
    CONNECTION_ACTIONS,
    CONNECTION_PAUSED,
    OWNER_PERSONAL,
    OWNER_TEAM,
    ConnectionAccess,
    ConnectionDenied,
    authorize_connection,
    creation_owner,
    is_team_connection,
)
from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.workspaces.context import WorkspaceError, current_workspace, require_workspace_role
from docsgpt.workspaces.principal import team_of_principal

connections_ns = Namespace("connections", description="Connectors and connections", path="/api")
api.add_namespace(connections_ns)


def _user_id() -> str | None:
    token = getattr(request, "decoded_token", None)
    return token.get("sub") if isinstance(token, dict) else None


def _unauthorized():
    return make_response(jsonify({"success": False, "error": "Unauthorized"}), 401)


def _not_found():
    return make_response(jsonify({"success": False, "error": "Connection not found"}), 404)


def _listed_owner(conn, user_id: str) -> str:
    """Whose connections a list shows: the caller's, or with ``owner=team`` the header team's.

    Args:
        conn: Open connection.
        user_id: The caller.

    Returns:
        The caller, or the team's principal (any member may list them).

    Raises:
        WorkspaceError: 400 ``invalid_owner`` or ``team_workspace_required``, 404 outside the team.
    """
    value = (request.args.get("owner") or "").strip().lower()
    if value in ("", OWNER_PERSONAL):
        return user_id
    if value != OWNER_TEAM:
        raise WorkspaceError(400, "invalid_owner", "owner must be personal or team")
    workspace = current_workspace(conn)
    if not workspace.is_team:
        raise WorkspaceError(400, "team_workspace_required", "Switch to the team to see its connections")
    require_workspace_role(workspace, CONNECTION_ACTIONS["view"])
    return workspace.owner_id


def _access(conn, connection_id: str, user_id: str, action: str, *, for_update: bool = False):
    """``(access, None)`` when the caller may do ``action`` with the connection, else ``(None, refusal)``.

    ``for_update`` locks the row until the transaction ends (see :func:`authorize_connection`).
    """
    try:
        return authorize_connection(conn, connection_id, user_id, action, for_update=for_update), None
    except ConnectionDenied as denied:
        return None, denied.response()


def replaces_account(access: ConnectionAccess) -> bool:
    """Whether reconnecting this connection replaces its account with the caller's own.

    True on a team's connection reconnected by an Admin other than whoever connected it: their sign-in
    (or key) takes the connection over in place, and they connect it from then on.
    """
    return access.is_team and access.user != access.connected_by


def unavailable_response(err: service.ConnectionUnavailable):
    """409 for a connection that can't be used: ``connection_paused`` (with ``paused_for``) or ``reconnect``."""
    if err.status == service.STATUS_PAUSED:
        return make_response(jsonify({
            "success": False, "error": CONNECTION_PAUSED, "message": str(err), "paused_for": err.paused_for,
        }), 409)
    return _error("Reconnect to continue", 409, code="reconnect")


def audit_team_connection(conn, actor: str, event: str, row: dict, **detail) -> None:
    """Record ``event`` on the team's audit trail when ``row`` is a team's connection (best-effort).

    Args:
        conn: Open connection inside the action's transaction.
        actor: Who did it.
        event: ``team.connection_added``, ``…_reconnected``, ``…_disconnected`` or ``…_removed``.
        row: The connection.
        **detail: More metadata; None values are dropped.
    """
    if not is_team_connection(row):
        return
    # Lazy: the teams routes import the user API, which imports this module.
    from docsgpt.api.user.teams.routes import _audit

    _audit(conn, actor, event, team_id=team_of_principal(row["user_id"]), connection_id=str(row["id"]), **detail)


def _payload(conn, row: dict, user_id: str, counts: dict | None = None) -> dict:
    return service.serialize_connection(row, counts, conn=conn, viewer=user_id)


@connections_ns.route("/connectors/catalog")
class ConnectorCatalog(Resource):
    @api.doc(
        description=(
            "Every connector with its availability and the caller's connection summary; with owner=team, "
            "the summary of the connections of the team the workspace header names (any member)"
        ),
        params={"owner": "personal (default) or team"},
    )
    def get(self):
        user_id = _user_id()
        if not user_id:
            return _unauthorized()
        try:
            with db_readonly() as conn:
                owner_id = _listed_owner(conn, user_id)
                entries = service.catalog_for_user(
                    conn, owner_id, is_admin=has_role(request.decoded_token, ROLE_ADMIN), viewer=user_id,
                )
        except WorkspaceError as err:
            return err.response()
        except Exception as err:
            current_app.logger.error(f"Error building connector catalog: {err}", exc_info=True)
            return make_response(jsonify({"success": False, "error": "Failed to load connectors"}), 500)
        return make_response(jsonify({"success": True, "connectors": entries}), 200)


def _json_body() -> dict:
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else {}


def _is_preset(row: dict) -> bool:
    """Whether a connection belongs to an MCP preset (Notion, Linear…)."""
    definition = catalog.get_definition(catalog.connector_key_for_row(row))
    return definition is not None and definition.publisher == "preset"


def _error(message: str, status: int, **extra):
    return make_response(jsonify({"success": False, "error": message, **extra}), status)


def _rate_limited(err):
    """429 for a rate-limited GitHub account: when it resets, so the UI can say so."""
    response = _error(str(err), 429, code="rate_limited", retry_at=err.reset_at.isoformat())
    response.headers["Retry-After"] = str(err.retry_after_seconds)
    return response


@connections_ns.route("/connections")
class ConnectionsList(Resource):
    @api.doc(
        description=(
            "Create a connection from pasted credentials: "
            "{connector_key, credentials, label?, owner?}. Same credentials reuse the same connection. "
            "owner=team connects it for the team the workspace header names (Admins); without it the "
            "connection is the caller's own, whatever the header."
        )
    )
    def post(self):
        user_id = _user_id()
        if not user_id:
            return _unauthorized()
        body = _json_body()
        definition = catalog.get_definition(body.get("connector_key"))
        if definition is None or definition.auth_kind != "api_key":
            return _error("This connector does not take pasted credentials", 400)
        if definition.missing_settings:
            return _error("This connector needs admin setup", 400, code="needs_setup")
        credentials = body.get("credentials")
        if not isinstance(credentials, dict):
            return _error("credentials must be an object", 400)
        label = body.get("label") or None
        if definition.key == "github":
            # Check the token now, not at the first sync, and name the
            # connection after the account rather than a hint of the token.
            from docsgpt.connectors import github

            try:
                label = label or github.token_account(credentials.get("access_token"))
            except github.TokenRejected as err:
                return _error(str(err), 400, code="invalid_credentials")
            except github.RateLimited as err:
                return _rate_limited(err)
            except service.TransientConnectionError as err:
                return _error(str(err), 502)
        try:
            if definition.key == "postgres":
                # Check access before resolving, then recheck in the write transaction.
                with db_readonly() as conn:
                    creation_owner(conn, user_id, body.get("owner"))
                    service.ensure_connector_allowed(conn, definition.key)
                connection_params(credentials.get("token"))
            with db_session() as conn:
                owner_id, connected_by = creation_owner(conn, user_id, body.get("owner"))
                row, created = service.create_api_key_connection(
                    conn, owner_id, definition, credentials, label=label, connected_by=connected_by,
                )
                if created:
                    audit_team_connection(
                        conn, user_id, "team.connection_added", row,
                        connector_key=definition.key, account_label=service.account_label(row),
                    )
                connection = _payload(conn, row, user_id)
        except WorkspaceError as err:
            return err.response()
        except service.EncryptionKeyNotConfigured as err:
            return _error(str(err), 400, code="encryption_key_default")
        except service.ConnectorDisabled as err:
            return _error(str(err), 403, code="disabled")
        except ValueError as err:
            return _error(str(err), 400)
        except Exception as err:
            current_app.logger.error(f"Error creating connection: {err}", exc_info=True)
            return _error("Failed to create connection", 500)
        return make_response(
            jsonify(
                {
                    "success": True,
                    "created": created,
                    "connection": connection,
                    "setup": dict(definition.setup),
                }
            ),
            201 if created else 200,
        )

    @api.doc(
        description=(
            "The caller's connections with status and linked resource counts; with owner=team, the "
            "connections of the team the workspace header names (any member). Each says who owns it, who "
            "connected it, why it is paused and what the caller may do (allowed_actions, can_pick)."
        ),
        params={"owner": "personal (default) or team"},
    )
    def get(self):
        user_id = _user_id()
        if not user_id:
            return _unauthorized()
        try:
            with db_readonly() as conn:
                connections = service.list_connections(conn, _listed_owner(conn, user_id), viewer=user_id)
        except WorkspaceError as err:
            return err.response()
        except Exception as err:
            current_app.logger.error(f"Error listing connections: {err}", exc_info=True)
            return make_response(jsonify({"success": False, "error": "Failed to load connections"}), 500)
        return make_response(jsonify({"success": True, "connections": connections}), 200)


@connections_ns.route("/connections/<string:connection_id>")
class ConnectionDetail(Resource):
    @api.doc(description=(
        "One connection with its sources, tools, actions and permissions. Only callers with manage access "
        "receive tool parameters and account-set values. Other callers receive an empty parameters list."
    ))
    def get(self, connection_id: str):
        user_id = _user_id()
        if not user_id:
            return _unauthorized()
        try:
            with db_readonly() as conn:
                access, refused = _access(conn, connection_id, user_id, "view")
                if refused is not None:
                    return refused
                detail = service.connection_detail(conn, dict(access.row), viewer=user_id)
        except Exception as err:
            current_app.logger.error(f"Error loading connection: {err}", exc_info=True)
            return make_response(jsonify({"success": False, "error": "Failed to load connection"}), 500)
        return make_response(jsonify({"success": True, "connection": detail}), 200)

    @api.doc(description="Name an account: {name}. An empty name clears it. Owner, or a team's Admins.")
    def patch(self, connection_id: str):
        user_id = _user_id()
        if not user_id:
            return _unauthorized()
        name = _json_body().get("name")
        if not isinstance(name, str) or len(name.strip()) > service.ACCOUNT_NAME_MAX:
            return _error(f"name must be text of at most {service.ACCOUNT_NAME_MAX} characters", 400)
        with db_session() as conn:
            access, refused = _access(conn, connection_id, user_id, "manage")
            if refused is not None:
                return refused
            service.rename_connection(conn, dict(access.row), name)
            connection = _payload(conn, ConnectorSessionsRepository(conn).get(connection_id), user_id)
        return make_response(jsonify({"success": True, "connection": connection}), 200)

    @api.doc(
        description=(
            "Remove a connection: {sources: keep | delete, tools: delete | keep}. "
            "Kept sources keep their content and stop syncing. Owner, or a team's Admins."
        )
    )
    def delete(self, connection_id: str):
        from docsgpt.api.user.sources.routes import delete_source

        user_id = _user_id()
        if not user_id:
            return _unauthorized()
        body = _json_body()
        sources_mode = body.get("sources", "keep")
        tools_mode = body.get("tools", "delete")
        if sources_mode not in ("keep", "delete") or tools_mode not in ("keep", "delete"):
            return _error("sources and tools must be keep or delete", 400)
        try:
            with db_session() as conn:
                access, refused = _access(conn, connection_id, user_id, "manage")
                if refused is not None:
                    return refused
                row = dict(access.row)
                counts = ConnectorSessionsRepository(conn).resource_counts([connection_id]).get(connection_id) or {}
                to_delete = service.remove_connection(conn, row, sources=sources_mode, tools=tools_mode)
                audit_team_connection(
                    conn, user_id, "team.connection_removed", row, sources=sources_mode, tools=tools_mode,
                    source_count=counts.get("sources", 0), tool_count=counts.get("tools", 0),
                )
            actor = user_id if access.is_team else None
            failed = [str(doc["id"]) for doc in to_delete if not delete_source(access.owner_id, doc, actor=actor)]
        except Exception as err:
            current_app.logger.error(f"Error removing connection: {err}", exc_info=True)
            return _error("Failed to remove connection", 500)
        return make_response(jsonify({"success": True, "failed_sources": failed}), 200)


@connections_ns.route("/connections/<string:connection_id>/disconnect")
class ConnectionDisconnect(Resource):
    @api.doc(description="Delete a connection's stored credentials; its sources and tools stay. Owner, or a "
                         "team's Admins.")
    def post(self, connection_id: str):
        user_id = _user_id()
        if not user_id:
            return _unauthorized()
        try:
            with db_session() as conn:
                access, refused = _access(conn, connection_id, user_id, "manage")
                if refused is not None:
                    return refused
                row = dict(access.row)
                service.disconnect(conn, row)
                audit_team_connection(conn, user_id, "team.connection_disconnected", row)
                connection = _payload(conn, ConnectorSessionsRepository(conn).get(connection_id), user_id)
        except Exception as err:
            current_app.logger.error(f"Error disconnecting connection: {err}", exc_info=True)
            return make_response(jsonify({"success": False, "error": "Failed to disconnect"}), 500)
        return make_response(jsonify({"success": True, "connection": connection}), 200)


@connections_ns.route("/connections/<string:connection_id>/setup")
class ConnectionSetup(Resource):
    @api.doc(
        description=(
            "Apply the connect wizard's choices: {create_tools, allow_writes?, tool_permissions?, "
            "sync?: {items, frequency, name?, config?, folder_id?, allow_duplicate?}}. allow_writes points GitHub's "
            "tool at its write endpoint. config is the synced source's retrieval settings, validated like an upload's; "
            "folder_id files the new source in one of the owner's source folders (404 folder_not_found). "
            "Honours an Idempotency-Key header for the sync. On a team's connection: Admins; the sync only "
            "by the Admin who connected it (403 connection_picker_owner_only); 409 connection_paused while "
            "the account is paused. The source and tools are the team's. A file or folder selection is listed "
            "before its sync is queued: one over INGEST_MAX_FILES, or estimated clearly over INGEST_MAX_TOKENS, "
            "is refused with 413 and code too_many_files or too_big_estimated (with the estimate). That check "
            "needs the listing to finish in time (INGEST_PREFLIGHT_TIMEOUT; 0 turns it off): without it the sync "
            "is queued, and the worker applies the same limits. A sync that is refused creates no tools. A selection "
            "the owner already has a source of is refused with 409, code duplicate_source and source: "
            "{id, name, type} of that source, unless sync.allow_duplicate is true; one still in its first "
            "ingest answers with that ingest's source. For a new GitHub sync, sync.items.repo_url must name a whole "
            "repository. A path after owner/name returns 400 with code github_branch_or_folder and repo (owner/name). "
            "Retrying a pending or completed sync with its unexpired key returns the original source and task IDs."
        )
    )
    def post(self, connection_id: str) -> Response:
        """Create the connection's tools and queue its first sync, as the connect wizard asks.

        The sync is checked first (``_prepare_sync``): a bad request, a copy
        of a source the owner has, or a selection over a size cap is answered
        before any tool is discovered or made. Then the tools are made, then
        the sync is queued.

        Args:
            connection_id: The connection being set up.

        Returns:
            200 ``{success, tools, sources}``; a source may be the ingest
            already running for the same selection. Otherwise the refusal:
            400 (invalid selection), 401, 403, 404, 409 (``reconnect``, ``connection_paused``,
            ``duplicate_source``), 413 (a size cap), 502 (the service's tools
            could not be read) or 500.
        """
        user_id = _user_id()
        if not user_id:
            return _unauthorized()
        body = _json_body()
        create_tools = body.get("create_tools", True)
        allow_writes = body.get("allow_writes", False)
        if not isinstance(allow_writes, bool):
            return _error("allow_writes must be true or false", 400)
        try:
            mcp_actions = None
            with db_readonly() as conn:
                # Choosing what a source syncs browses the account: only whoever connected it.
                access, refused = _access(conn, connection_id, user_id, "pick" if body.get("sync") else "manage")
                if refused is not None:
                    return refused
                row = dict(access.row)
                try:
                    service.ensure_account_usable(conn, row)
                except service.ConnectionUnavailable as err:
                    return unavailable_response(err)
                discover = create_tools and service.needs_mcp_discovery(conn, row)
                forbidden = allow_writes and not service.writes_allowed(
                    service.load_policies(conn), catalog.connector_key_for_row(row),
                )
                # An MCP preset's tool is rebuilt only while an admin leaves
                # the preset on, as its sign-in's save requires.
                disabled = discover and _is_preset(row) and not service.connector_enabled(conn, row)
            if service.normalize_status(row) != service.STATUS_CONNECTED:
                return _error("Reconnect before setting up", 409, code="reconnect")
            if forbidden:
                return _error("Changes through this connector are turned off by an admin", 403,
                              code="writes_forbidden")
            if disabled:
                return _error("This connector is turned off by an admin", 403, code="disabled")
            queue_sync = None
            if body.get("sync"):
                # Checked before any tool is made: a sync that is refused (a bad
                # request, a copy, a selection over a size cap) answers without
                # the tools, so it must not leave any behind.
                checked = _prepare_sync(access.owner_id, row, body["sync"], actor=user_id)
                if isinstance(checked, Response):
                    return checked
                if isinstance(checked, tuple):
                    message, status, *code = checked
                    return _error(message, status, **({"code": code[0]} if code else {}))
                queue_sync = checked
            if discover:
                # GitHub's tool is its MCP server, and so is an MCP preset's
                # (rebuilt after it was deleted): read its actions before the
                # write transaction, not while holding it open.
                from docsgpt.connectors.mcp import discover_connection_actions

                try:
                    mcp_actions = discover_connection_actions(access.owner_id, row, writes=allow_writes)
                except service.ConnectionUnavailable as err:
                    if err.status == service.STATUS_PAUSED:
                        return unavailable_response(err)
                    return _error("Reconnect before setting up", 409, code="reconnect")
                except Exception as err:
                    current_app.logger.warning(f"Could not list the MCP server's tools: {err}")
                    return _error("The service's tools could not be reached. Try again.", 502,
                                  code="tools_unavailable")
            with db_session() as conn:
                # Asked again, now that the listing and the discovery are done:
                # a team's account another Admin reconnected meanwhile is no
                # longer this caller's to pick from, and their sync is not queued.
                access, refused = _access(conn, connection_id, user_id, "pick" if queue_sync else "manage")
                if refused is not None:
                    return refused
                row = dict(access.row)
                tools = []
                if create_tools:
                    tools = service.ensure_connection_tools(
                        conn, access.owner_id, row, permissions=body.get("tool_permissions") or None,
                        mcp_actions=mcp_actions, mcp_writes=allow_writes,
                        created_by=user_id if access.is_team else None,
                    )
                account_parameters = service.connection_parameters(row)
                tool_payload = [service.serialize_tool(tool, account_parameters) for tool in tools]
            sources = [queue_sync()] if queue_sync is not None else []
        except Exception as err:
            current_app.logger.error(f"Error setting up connection: {err}", exc_info=True)
            return _error("Failed to set up connection", 500)
        return make_response(jsonify({"success": True, "tools": tool_payload, "sources": sources}), 200)


def _prepare_sync(
    user_id: str, row: dict, sync: dict, *, actor: str | None = None,
) -> Union[Response, tuple, Callable[[], dict]]:
    """Check the first ingest of a source synced from ``row``, and return what queues it.

    Everything that can refuse the sync runs here, before the caller makes
    the connection's tools; nothing is claimed or queued until the returned
    function is called.

    Args:
        user_id: The connection's owner, and so the new source's: the person, or a team's principal.
        row: The connection row.
        sync: ``{items, frequency, name?, config?, folder_id?, allow_duplicate?}``. ``config`` is the
            source's retrieval settings (a ``SourceConfig``), applied as an upload's are; ``folder_id``
            one of the owner's source folders to file the new source in; ``allow_duplicate`` adds a
            selection the owner already has a source of.
        actor: The person asking, when not the owner (a team's Admin): the source records them as
            who added it, they pay for it and hear its events.

    Returns:
        ``(message, status)`` or ``(message, status, code)`` on a bad request,
        a 400 response for a GitHub address outside the repository root,
        the 409 response naming the source the owner already has of this
        selection, or the 413 response for a connector selection over a size
        cap. Otherwise a function that queues the ingest and returns the
        source summary (of the ingest already in flight, when the same
        selection is still in its first one).
    """
    from docsgpt.api.user.sources import duplicates
    from docsgpt.api.user.sources.upload import (
        _claim_task_or_get_cached,
        _derive_source_id,
        _parse_source_config,
        _read_idempotency_key,
        _release_claim,
        _replay_of_taken_key,
        _scoped_idempotency_key,
        copy_after_claim,
        github_repository_for_import,
        ingest_too_large_response,
        join_in_flight_selection,
        source_copy,
        task_claimed,
    )
    from docsgpt.parser.connectors.preflight import preflight_selection
    from docsgpt.parser.ingest_limits import IngestTooLarge
    from docsgpt.api.user.tasks import ingest_connector_task, ingest_remote

    definition = catalog.get_definition(catalog.connector_key_for_row(row))
    if definition is None or not definition.sync_ingestor:
        return ("This connector does not sync content", 400)
    items = sync.get("items") or {}
    if not isinstance(items, dict):
        return ("items must be an object", 400)
    frequency = sync.get("frequency") or definition.default_sync_frequency
    if frequency not in SYNC_FREQUENCIES:
        return ("Unknown sync frequency", 400)
    name = (sync.get("name") or "").strip()
    source_config, config_error = _parse_source_config(sync.get("config"))
    if config_error is not None:
        return ("Invalid source config", 400)
    folder_id = None
    if sync.get("folder_id"):
        from docsgpt.api.user.folders.service import FolderError, ingest_folder

        try:
            with db_readonly() as conn:
                folder_id = ingest_folder(conn, user_id, sync.get("folder_id"))
        except FolderError as err:
            return (err.message, err.status, err.code)

    def _cached_source(cached: dict, label: str) -> dict:
        """Format an accepted sync's identifiers as a connection setup source."""
        return {"id": cached.get("source_id"), "task_id": cached.get("task_id"), "name": label}

    idempotency_key, _ = _read_idempotency_key()
    scoped_key = _scoped_idempotency_key(idempotency_key, actor or user_id)
    if definition.sync_ingestor == "github":
        address = items.get("repo_url")
        repo = github_repository_for_import(address)
        if isinstance(repo, Response):
            from docsgpt.parser.remote.github_loader import GitHubLoader

            # Older versions accepted paths and synced the whole repository.
            # Recover those IDs without claiming a new or failed task's key.
            previous_repo = GitHubLoader.normalize_repo(address) if isinstance(address, str) else ""
            replay = _replay_of_taken_key(scoped_key) if previous_repo else None
            if replay is None:
                return repo
            return lambda: _cached_source(replay, name or previous_repo)
        items = {**items, "repo_url": repo}
        name = name or repo
    elif definition.sync_ingestor == "linear":
        from docsgpt.connectors import linear

        try:
            items = linear.normalize_selection(items)
        except ValueError as err:
            return (str(err), 400)
        name = name or linear.selection_name(items)
    name = name or definition.name
    allow_copy = duplicates.allows_duplicate(sync.get("allow_duplicate"))
    # A repeat of a request already taken is answered from its key below.
    repeat = task_claimed(scoped_key)

    def _copy_of(selection: Any) -> Optional[Response]:
        """The 409 for a selection the owner already has a source of; None for a new one or a copy asked for."""
        if allow_copy or repeat:
            return None
        return source_copy(user_id, definition.sync_ingestor, selection, str(row["id"]))

    # Validate before claiming the idempotency key: a rejected request must
    # leave the key free for the corrected retry.
    if definition.auth_kind == "oauth":
        file_ids = [str(i) for i in items.get("file_ids") or [] if i]
        folder_ids = [str(i) for i in items.get("folder_ids") or [] if i]
        if not file_ids and not folder_ids:
            return ("Pick at least one file or folder", 400)
        selection: Any = {
            "provider": definition.sync_ingestor, "file_ids": file_ids, "folder_ids": folder_ids,
            "recursive": bool(items.get("recursive", True)),
        }
        # Before the listing: a copy is refused without reading the folder again.
        copy = _copy_of(selection)
        if copy is not None:
            return copy
        # Sized from the listing before the idempotency key is claimed or
        # anything queued: a selection over a cap is refused with the numbers.
        # A repeat of a request already taken is answered from its key below.
        if not repeat:
            try:
                preflight_selection(
                    definition.sync_ingestor, str(row["id"]),
                    {"file_ids": file_ids, "folder_ids": folder_ids, "recursive": bool(items.get("recursive", True))},
                    user_id,
                )
            except IngestTooLarge as too_large:
                return ingest_too_large_response(too_large)
        task_fn = ingest_connector_task
        kwargs = {
            "job_name": name,
            "user": user_id,
            "source_type": definition.sync_ingestor,
            "connection_id": str(row["id"]),
            "file_ids": file_ids,
            "folder_ids": folder_ids,
            "recursive": bool(items.get("recursive", True)),
            "sync_frequency": frequency,
            "config": source_config,
        }
    else:
        if definition.sync_ingestor == "linear":
            # The teams and projects picked, read with the connection's MCP sign-in.
            source_data = items
        else:
            fields = {f.key for f in definition.setup_fields}
            source_data = {k: v for k, v in items.items() if k in fields and v not in (None, "")}
            missing = [f.label for f in definition.setup_fields if f.required and f.key not in source_data]
            if missing:
                return (f"Missing: {', '.join(missing)}", 400)
        selection = source_data
        copy = _copy_of(selection)
        if copy is not None:
            return copy
        task_fn = ingest_remote
        kwargs = {
            "source_data": source_data,
            "job_name": name,
            "user": user_id,
            "loader": definition.sync_ingestor,
            "connection_id": str(row["id"]),
            "sync_frequency": frequency,
            "config": source_config,
        }
    if actor and actor != user_id:
        kwargs["actor_id"] = actor

    def _queue() -> dict:
        """Claim the request's key, join the same selection's first ingest or queue this one."""
        task_id = None
        if scoped_key:
            task_id, cached = _claim_task_or_get_cached(scoped_key, "connection_setup_sync")
            if cached is not None:
                return _cached_source(cached, name)
        source_id = str(_derive_source_id(scoped_key)) if scoped_key else str(uuid.uuid4())
        claimed_key = scoped_key
        if not allow_copy:
            # The same selection still in its first ingest has no source row to
            # be found by: that ingest is joined, not started again.
            claimed_key, task_id, joined = join_in_flight_selection(
                user_id, duplicates.selection_identity(definition.sync_ingestor, selection, str(row["id"])),
                "ingest_connector_task" if task_fn is ingest_connector_task else "ingest_remote",
                claimed_key, task_id, source_id,
            )
            if joined is not None:
                _release_claim(claimed_key)
                return {
                    "id": joined["source_id"], "task_id": joined["task_id"], "name": name, "sync_frequency": frequency,
                }
            # A first ingest that ended since the copy check above: its source
            # is answered, as an ingest in flight is. Not refused: the
            # connection's tools are already made.
            existing = copy_after_claim(claimed_key, user_id, definition.sync_ingestor, selection, str(row["id"]))
            if existing is not None:
                return {"id": existing["id"], "task_id": None, "name": existing.get("name") or name,
                        "sync_frequency": frequency}
        options = {"task_id": task_id} if task_id else {}
        if folder_id:
            kwargs["folder_id"] = folder_id
        try:
            task = task_fn.apply_async(
                kwargs={**kwargs, "idempotency_key": scoped_key, "source_id": source_id}, **options,
            )
        except Exception:
            # Nothing was queued: a claim left behind would answer a retry with
            # the same key as if this task were running, for a day.
            if claimed_key:
                _release_claim(claimed_key)
            raise
        return {"id": source_id, "task_id": task_id or task.id, "name": name, "sync_frequency": frequency}

    return _queue


@connections_ns.route("/connections/<string:connection_id>/repositories")
class ConnectionRepositories(Resource):
    @api.doc(
        description=(
            "GitHub: the repositories the connection can read, for the sync picker. "
            "install_url is where a GitHub App sign-in chooses more repositories."
        )
    )
    def get(self, connection_id: str):
        from docsgpt.connectors import github

        user_id = _user_id()
        if not user_id:
            return _unauthorized()
        with db_readonly() as conn:
            access, refused = _access(conn, connection_id, user_id, "pick")
        if refused is not None:
            return refused
        row = dict(access.row)
        if catalog.connector_key_for_row(row) != "github":
            return _not_found()
        app_sign_in = (row.get("auth_kind") or "") == "oauth"
        try:
            token = service.access_credentials(row).get("access_token")
            repositories = github.list_repositories(token or "", app=app_sign_in)
        except service.ConnectionUnavailable as err:
            return unavailable_response(err)
        except github.TokenRejected as err:
            service.mark_reconnect_needed(connection_id, str(err))
            return _error("Reconnect to continue", 409, code="reconnect")
        except github.RateLimited as err:
            return _rate_limited(err)
        except service.TransientConnectionError:
            return _error("GitHub is not responding. Try again.", 503)
        except Exception as err:
            current_app.logger.error(f"Error listing GitHub repositories: {err}", exc_info=True)
            return _error("Failed to list repositories", 502)
        install_url = None
        if app_sign_in:
            from docsgpt.core.settings import settings

            slug = settings.GITHUB_APP_SLUG
            install_url = f"https://github.com/apps/{slug}/installations/new" if slug else None
        return make_response(
            jsonify({"success": True, "repositories": repositories, "install_url": install_url}), 200,
        )


@connections_ns.route("/connections/<string:connection_id>/linear")
class LinearWorkspace(Resource):
    @api.doc(
        description=(
            "Linear: the teams and projects the connection can see, for the sync picker. "
            "Read through Linear's MCP server with the connection's sign-in."
        )
    )
    def get(self, connection_id: str):
        from docsgpt.connectors import linear, mcp

        user_id = _user_id()
        if not user_id:
            return _unauthorized()
        with db_readonly() as conn:
            access, refused = _access(conn, connection_id, user_id, "pick")
        if refused is not None:
            return refused
        row = dict(access.row)
        if catalog.connector_key_for_row(row) != linear.LINEAR_CONNECTOR:
            return _not_found()
        try:
            workspace = mcp.run_connection_session(row, linear.mcp_url(), linear.list_workspace)
        except service.ConnectionUnavailable as err:
            return unavailable_response(err)
        except service.TransientConnectionError:
            return _error("Linear is not responding. Try again.", 503)
        except Exception as err:
            current_app.logger.error(f"Error listing Linear teams: {err}", exc_info=True)
            return _error("Failed to list Linear teams", 502)
        return make_response(jsonify({"success": True, **workspace}), 200)


@connections_ns.route("/connections/<string:connection_id>/reconnect")
class ConnectionReconnect(Resource):
    @api.doc(
        description=(
            "OAuth: returns an authorization URL for the same account. "
            "API key: accepts {credentials} and replaces the stored ones. On a team's connection (Admins), "
            "an Admin other than whoever connected it (or any Admin while it is paused) reconnects with their "
            "own account: replace is true, a key must fill every required field and nothing of the old one "
            "is kept, the connection keeps its id, sources and tools, and they become who connected it "
            "(409 account_already_connected with connection_id when the team already has that account)."
        )
    )
    def post(self, connection_id: str):
        from docsgpt.api.connector.routes import OriginNotAllowed, build_authorization, origin_not_allowed_response

        user_id = _user_id()
        if not user_id:
            return _unauthorized()
        body = _json_body()
        try:
            with db_readonly() as conn:
                access, refused = _access(conn, connection_id, user_id, "manage")
            if refused is not None:
                return refused
            row = dict(access.row)
            replace = replaces_account(access)
            key = catalog.connector_key_for_row(row)
            definition = catalog.get_definition(key)
            auth_kind = row.get("auth_kind") or (definition.auth_kind if definition else None)
            if auth_kind == "oauth":
                try:
                    started = build_authorization(
                        row["provider"], user_id, connection_id,
                        owner_id=access.owner_id if access.is_team else None, replace=replace,
                    )
                except OriginNotAllowed as err:
                    return origin_not_allowed_response(err)
                return make_response(
                    jsonify({"success": True, "kind": "oauth", "replace": replace, **started}), 200,
                )
            if auth_kind == "mcp_oauth":
                # The MCP client runs the OAuth dance (dynamic registration,
                # PKCE); the frontend starts it through /api/mcp_server/test.
                return make_response(
                    jsonify({"success": True, "kind": "mcp_oauth", "server_url": row.get("server_url")}), 200,
                )
            credentials = body.get("credentials")
            if not isinstance(credentials, dict) or not credentials:
                return _error("credentials are required", 400)
            if key == "postgres":
                # The connection string is the only credential. Resolve it before taking the row lock.
                try:
                    connection_params(credentials.get("token"))
                except InvalidPostgresConnection as err:
                    return _error(str(err), 400)
                credentials = {"token": credentials["token"]}
            if not replace and access.is_team:
                from docsgpt.quotas.pause import connection_pause

                with db_readonly() as conn:
                    # A paused account is not theirs to patch: a key pasted now takes it over whole.
                    replace = connection_pause(conn, row) is not None
            # ``replace`` so far is read before the lock: it only says what to check and look up first.
            # The service decides again from the locked row, and asks for the account's name when a
            # takeover landed in between.
            label = None
            names_account = key == "github"
            prepared = False
            while True:
                if replace and not prepared:
                    prepared = True
                    try:
                        valid = service.api_key_credentials(definition, credentials)
                    except ValueError as err:
                        return _error(str(err), 400)
                    if names_account:
                        from docsgpt.connectors import github

                        try:
                            label = github.token_account(valid.get("access_token"))
                        except github.TokenRejected as err:
                            return _error(str(err), 400, code="invalid_credentials")
                        except github.RateLimited as err:
                            return _rate_limited(err)
                        except service.TransientConnectionError as err:
                            return _error(str(err), 502)
                service.ensure_can_store_credentials()
                try:
                    with db_session() as conn:
                        previous, locked, replaced = service.reconnect_api_key(
                            conn, connection_id, user_id, definition, credentials,
                            label=label, names_account=names_account,
                        )
                        audit_team_connection(
                            conn, user_id, "team.connection_reconnected", previous, replaced=replaced,
                            previous_connected_by=locked.connected_by,
                        )
                        connection = _payload(conn, ConnectorSessionsRepository(conn).get(connection_id), user_id)
                except service.ReplacementNeedsAccountName:
                    replace = True
                    continue
                except ConnectionDenied as denied:
                    return denied.response()
                except service.MissingCredentials as err:
                    return _error(str(err), 400)
                except service.AccountAlreadyConnected as err:
                    return make_response(jsonify({
                        "success": False, "error": ACCOUNT_ALREADY_CONNECTED, "message": str(err),
                        "connection_id": err.connection_id,
                    }), 409)
                break
        except service.EncryptionKeyNotConfigured as err:
            return _error(str(err), 400, code="encryption_key_default")
        except Exception as err:
            current_app.logger.error(f"Error reconnecting: {err}", exc_info=True)
            return _error("Failed to reconnect", 500)
        return make_response(jsonify({"success": True, "kind": "api_key", "connection": connection}), 200)


@connections_ns.route("/connections/<string:connection_id>/tell-admins")
class ConnectionTellAdmins(Resource):
    @api.doc(description="When a member last told a broken team connection's Admins ({told_at, told_until}, "
                         "null when they may be told; told_until is when they may be told again). Any member.")
    def get(self, connection_id: str):
        user_id = _user_id()
        if not user_id:
            return _unauthorized()
        with db_readonly() as conn:
            access, refused = _access(conn, connection_id, user_id, "view")
            if refused is not None:
                return refused
            told_at = service.admins_told_at(dict(access.row))
        return make_response(
            jsonify({"success": True, "told_at": told_at, "told_until": service.admins_told_until(told_at)}), 200,
        )

    @api.doc(
        description=(
            "Tell a broken team connection's owner and Admins it needs reconnecting (the "
            "connection.reconnect_needed notice). At most once a day per connection: a later call answers "
            "{told: false, told_at} with the earlier time; told_until is when they may be told again. Any member; "
            "400 not_a_team_connection, 409 connection_working."
        )
    )
    def post(self, connection_id: str):
        user_id = _user_id()
        if not user_id:
            return _unauthorized()
        try:
            with db_session() as conn:
                # Locked, so a reconnect that takes the lock can't fix it between the check and the tell.
                access, refused = _access(conn, connection_id, user_id, "view", for_update=True)
                if refused is not None:
                    return refused
                row = dict(access.row)
                if not access.is_team:
                    return _refusal(400, "not_a_team_connection", "Only a team's connection has Admins to tell")
                if service.broken_since(row) is None:
                    return _refusal(409, "connection_working", "This connection works; nobody needs telling")
                told, told_at = service.tell_admins(conn, row, user_id)
                if told:
                    sessions = ConnectorSessionsRepository(conn)
                    counts = sessions.resource_counts([connection_id]).get(connection_id) or {}
        except Exception as err:
            current_app.logger.error(f"Error telling a team's admins: {err}", exc_info=True)
            return _error("Failed to tell the admins", 500)
        if told:
            service.publish_reconnect_notice(row, counts, requested_by=user_id)
        return make_response(
            jsonify({"success": True, "told": told, "told_at": told_at, "told_until": service.admins_told_until(told_at)}),
            200,
        )


def _refusal(status: int, code: str, message: str):
    """``{"success": false, "error": code, "message"}``, the shape the team connection refusals answer with."""
    return make_response(jsonify({"success": False, "error": code, "message": message}), status)


@connections_ns.route("/connections/<string:connection_id>/picker-token")
class ConnectionPickerToken(Resource):
    @api.doc(
        description=(
            "A short-lived access token for a browser-side file picker; never a refresh token. Owner only; "
            "on a team's connection only the Admin who connected it (403 connection_picker_owner_only), and "
            "409 connection_paused while the account is paused."
        )
    )
    def post(self, connection_id: str):
        user_id = _user_id()
        if not user_id:
            return _unauthorized()
        with db_readonly() as conn:
            access, refused = _access(conn, connection_id, user_id, "pick")
            if refused is not None:
                return refused
            row = dict(access.row)
            try:
                service.ensure_account_usable(conn, row)
            except service.ConnectionUnavailable as err:
                return unavailable_response(err)
        if (row.get("auth_kind") or "oauth") != "oauth":
            return _not_found()
        try:
            token = service.picker_token(connection_id, row.get("provider"))
        except service.ConnectionUnavailable as err:
            return unavailable_response(err)
        except service.TransientConnectionError:
            return _error("The provider is not responding. Try again.", 503)
        return make_response(jsonify({"success": True, **token}), 200)


@connections_ns.route("/connections/<string:connection_id>/tools/<string:tool_id>/permissions")
class ConnectionToolPermissions(Resource):
    @api.doc(description="Set per-action permissions: {permissions: {action: always | ask | off}}")
    def put(self, connection_id: str, tool_id: str):
        from docsgpt.connectors.permissions import PERMISSIONS

        user_id = _user_id()
        if not user_id:
            return _unauthorized()
        permissions = _json_body().get("permissions")
        if not isinstance(permissions, dict) or any(p not in PERMISSIONS for p in permissions.values()):
            return _error("permissions must map action names to always, ask or off", 400)
        with db_session() as conn:
            access, refused = _access(conn, connection_id, user_id, "manage")
            if refused is not None:
                return refused
            from docsgpt.api.user.tools.permission_audit import record_permission_changes
            from docsgpt.storage.db.repositories.user_tools import UserToolsRepository

            row = dict(access.row)
            before = UserToolsRepository(conn).get_any(tool_id, access.owner_id)
            tool = service.set_tool_permissions(conn, access.owner_id, connection_id, tool_id, permissions)
            if tool is None:
                return _not_found()
            record_permission_changes(conn, actor=user_id, before=before or {}, after=tool)
            payload = service.serialize_tool(tool, service.connection_parameters(row))
        return make_response(jsonify({"success": True, "tool": payload}), 200)


@connections_ns.route("/connections/<string:connection_id>/tools/<string:tool_id>/parameters")
class ConnectionToolParameters(Resource):
    @api.doc(
        description=(
            "Fix or release an action's parameters: {action, parameters: {name: value | null}}. "
            "A value is sent on every call and hidden from the model; null lets the model decide. Owner, or "
            "a team's Admins."
        )
    )
    def put(self, connection_id: str, tool_id: str):
        user_id = _user_id()
        if not user_id:
            return _unauthorized()
        body = _json_body()
        action, pins = body.get("action"), body.get("parameters")
        if not isinstance(action, str) or not isinstance(pins, dict) or not pins:
            return _error("Send the action and a map of parameters to values or null", 400)
        with db_session() as conn:
            access, refused = _access(conn, connection_id, user_id, "manage")
            if refused is not None:
                return refused
            row = dict(access.row)
            try:
                tool = service.set_tool_parameters(conn, access.owner_id, connection_id, tool_id, action, pins)
            except ValueError as err:
                return _error(str(err), 400)
            if tool is None:
                return _not_found()
            payload = service.serialize_tool(tool, service.connection_parameters(row))
        return make_response(jsonify({"success": True, "tool": payload}), 200)


@connections_ns.route("/connections/<string:connection_id>/refresh-tools")
class ConnectionRefreshTools(Resource):
    @api.doc(description="MCP: re-scan the server's actions and return what was added and removed")
    def post(self, connection_id: str):
        from docsgpt.agents.tools.mcp_tool import hint_fields
        from docsgpt.connectors.mcp import refresh_mcp_tools

        user_id = _user_id()
        if not user_id:
            return _unauthorized()
        with db_readonly() as conn:
            access, refused = _access(conn, connection_id, user_id, "manage")
        if refused is not None:
            return refused
        try:
            diff = refresh_mcp_tools(access.owner_id, dict(access.row))
        except service.ConnectionUnavailable as err:
            return unavailable_response(err)
        except Exception as err:
            current_app.logger.error(f"Error refreshing MCP tools: {err}", exc_info=True)
            return _error("Failed to refresh tools", 502, **hint_fields(err))
        return make_response(jsonify({"success": True, **diff}), 200)


@connections_ns.route("/connections/<string:connection_id>/writes")
class ConnectionWrites(Resource):
    @api.doc(
        description=(
            "GitHub: let agents make changes through this connection, or only read: {allow}. "
            "Re-reads the tool's actions from the matching endpoint. Owner, or a team's Admins."
        )
    )
    def put(self, connection_id: str):
        from docsgpt.connectors.mcp import NoMcpTool, set_builtin_writes

        user_id = _user_id()
        if not user_id:
            return _unauthorized()
        allow = _json_body().get("allow")
        if not isinstance(allow, bool):
            return _error("allow must be true or false", 400)
        with db_readonly() as conn:
            access, refused = _access(conn, connection_id, user_id, "manage")
        if refused is not None:
            return refused
        try:
            result = set_builtin_writes(access.owner_id, dict(access.row), allow)
        except service.WritesForbidden as err:
            return _error(str(err), 403, code="writes_forbidden")
        except NoMcpTool as err:
            return _error(str(err), 409, code="no_tools")
        except ValueError as err:
            return _error(str(err), 400)
        except service.ConnectionUnavailable as err:
            return unavailable_response(err)
        except Exception as err:
            current_app.logger.error(f"Error switching write access: {err}", exc_info=True)
            return _error("The service's tools could not be reached. Try again.", 502, code="tools_unavailable")
        return make_response(jsonify({"success": True, **result}), 200)


@connections_ns.route("/connections/tools/<string:tool_id>/credential-mode")
class ToolCredentialMode(Resource):
    @api.doc(
        description=(
            "Whose account a shared connection-backed tool uses: {mode: owner | member}. "
            "Owner only; refused when an admin forces a mode for the connector."
        )
    )
    def put(self, tool_id: str):
        from docsgpt.connectors.resolve import MODE_MEMBER, MODE_OWNER
        from docsgpt.storage.db.repositories.user_tools import UserToolsRepository

        user_id = _user_id()
        if not user_id:
            return _unauthorized()
        mode = _json_body().get("mode")
        if mode not in (MODE_OWNER, MODE_MEMBER):
            return _error("mode must be owner or member", 400)
        with db_session() as conn:
            tools = UserToolsRepository(conn)
            tool = tools.get_any(tool_id, user_id)
            if tool is None or tool.get("user_id") != user_id or not tool.get("connection_id"):
                return _error("Tool not found", 404)
            connection = ConnectorSessionsRepository(conn).get(str(tool["connection_id"]))
            forced = service.forced_credential_mode(
                conn, catalog.connector_key_for_row(connection) if connection else None,
            )
            if forced and forced != mode:
                return _error("An admin sets this for every share", 409, code="forced", mode=forced)
            tools.update(str(tool["id"]), user_id, {"credential_mode": mode})
        return make_response(jsonify({"success": True, "mode": mode}), 200)

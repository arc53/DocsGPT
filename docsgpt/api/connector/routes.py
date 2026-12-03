import html
import json
from typing import Optional
from urllib.parse import urlencode, urlsplit


from flask import (
    Blueprint,
    Response,
    current_app,
    jsonify,
    make_response,
    request
)
from flask_restx import fields, Namespace, Resource


from docsgpt.api import api
from docsgpt.api.user.resource_access import AccessDenied
from docsgpt.api.user.sources.access import load_source
from docsgpt.api.user.sources.routes import (
    _CONNECTION_REMOVED,
    _WIKI_NO_SYNC,
    _is_wiki,
    _sync_refusal,
    connector_selection,
    connector_sync_kwargs,
    owner_connector_sync,
    resume_paused_sync,
)
from docsgpt.api.user.tasks import (
    ingest_connector_task,
)
from docsgpt.connectors import oauth_flows, service
from docsgpt.connectors.team import (
    ACCOUNT_ALREADY_CONNECTED,
    CONNECTION_ADMIN_REQUIRED,
    ConnectionDenied,
    authorize_connection,
    connection_access,
    creation_owner,
)
from docsgpt.core.settings import settings
from docsgpt.parser.connectors.connector_creator import ConnectorCreator
from docsgpt.security.origins import DEV_FRONTEND_PORT, LOOPBACK_HOSTS, normalize_origin
from docsgpt.storage.db.repositories.connector_sessions import (
    ConnectorSessionsRepository,
)
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.workspaces.context import WorkspaceError
from docsgpt.workspaces.principal import is_principal_id


connector = Blueprint("connector", __name__)
connectors_ns = Namespace("connectors", description="Connector operations", path="/")
api.add_namespace(connectors_ns)

# Fixed callback status path to prevent open redirect
CALLBACK_STATUS_PATH = "/api/connectors/callback-status"
# The API callback providers may be registered with; it forwards to the app.
API_CALLBACK_PATH = "/api/connectors/callback"
# The app page that finishes a sign-in with the user's own login.
APP_CALLBACK_PATH = "/connectors/callback"
# What the API callback passes on to that page: all it reads from the provider.
_FORWARDED_PARAMS = ("code", "state", "error", "installation_id", "setup_action")


def build_callback_redirect(params: dict) -> str:
    """Build a safe redirect URL to the callback status page.

    Uses a fixed path and properly URL-encodes all parameters
    to prevent URL injection and open redirect vulnerabilities.
    """
    return f"{CALLBACK_STATUS_PATH}?{urlencode(params)}"


def connector_allowed_origins() -> list[str]:
    """Frontend origins a connector sign-in may start from and return to.

    Built from configuration only: the request's ``Host`` is the client's to
    choose, and the API callback forwards authorization codes to these origins.
    """
    candidates = [
        settings.CONNECTOR_REDIRECT_BASE_URI,
        settings.OIDC_FRONTEND_URL,
        *(settings.CONNECTOR_ALLOWED_ORIGINS or "").split(","),
    ]
    callback_origin = normalize_origin(settings.CONNECTOR_REDIRECT_BASE_URI)
    if callback_origin:
        callback = urlsplit(callback_origin)
        if callback.hostname in LOOPBACK_HOSTS:
            callback_port = f":{callback.port}" if callback.port else ""
            for host in ("localhost", "127.0.0.1"):
                candidates += [f"http://{host}:{DEV_FRONTEND_PORT}", f"{callback.scheme}://{host}{callback_port}"]
    origins: list[str] = []
    for candidate in candidates:
        origin = normalize_origin(candidate)
        if origin and origin not in origins:
            origins.append(origin)
    return origins


def _js_literal(value) -> str:
    """Encode a value as a JavaScript literal that is safe inside an inline script."""
    return json.dumps(value).replace("</", "<\\/").replace("<!--", "<\\!--")


def _render_callback_page(status: str, message: str, provider_raw: str, user_email: str = ""):
    """Popup page that reports an OAuth failure to the opener on allowed origins only.

    Successful connector sign-ins finish on the app's own callback page; this
    page is left for errors, MCP OAuth and GitHub App installs started on GitHub.
    """
    status = status if status in ("success", "error", "cancelled") else "error"
    # The script only carries server-side values: the provider key comes from the
    # supported-connector list rather than the request, and no request text is posted.
    provider_key = next(
        (key for key in ConnectorCreator.get_auth_providers() if key == provider_raw.lower()), None,
    )
    payload = None
    if provider_key and status == "error":
        # The frontend shows its own localized failure message; cancellations are
        # reported when the popup closes.
        payload = {"type": f"{provider_key}_auth_error"}
    target_origins = connector_allowed_origins() if payload else []
    provider = html.escape(provider_raw.replace("_", " ").title())
    connected_as = (
        f"<p>Connected as: {html.escape(user_email)}</p>" if status == "success" and user_email else ""
    )
    closing_note = (
        f"Your {provider} is now connected and ready to use." if status == "success"
        else "Feel free to close this window."
    )
    html_content = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <title>{provider} Authentication</title>
        <style>
            body {{ font-family: Arial, sans-serif; text-align: center; padding: 40px; }}
            .container {{ max-width: 600px; margin: 0 auto; }}
            .success {{ color: #4CAF50; }}
            .error {{ color: #F44336; }}
            .cancelled {{ color: #FF9800; }}
        </style>
        <script>
            window.onload = function() {{
                const payload = {_js_literal(payload)};
                const targetOrigins = {_js_literal(target_origins)};

                if (payload && window.opener) {{
                    targetOrigins.forEach(function(origin) {{
                        window.opener.postMessage(payload, origin);
                    }});
                }}
                setTimeout(() => window.close(), 3000);
            }};
        </script>
    </head>
    <body>
        <div class="container">
            <h2>{provider} Authentication</h2>
            <div class="{status}">
                <p>{html.escape(message)}</p>
                {connected_as}
            </div>
            <p><small>You can close this window. {closing_note}</small></p>
        </div>
    </body>
    </html>
    """
    return make_response(
        html_content,
        200,
        {"Content-Type": "text/html", "Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )



class OriginNotAllowed(Exception):
    """A sign-in was started from an app origin that may not receive it."""

    def __init__(self, origin: str):
        super().__init__(
            f"Connector sign-in started from {origin}, which is not an allowed origin; add it to "
            "CONNECTOR_ALLOWED_ORIGINS"
        )
        self.origin = origin


def requesting_app_origin() -> str:
    """The app origin the current request came from, which the sign-in returns to.

    A same-origin ``fetch`` sends no ``Origin`` header, so the ``Referer``
    names it then; with neither, the configured callback's origin. Never the
    request's ``Host``. The origin must be allowed: the API callback forwards
    the provider's code there.

    Raises:
        OriginNotAllowed: The origin is not one of ``connector_allowed_origins``.
    """
    origin = (
        normalize_origin(request.headers.get("Origin"))
        or normalize_origin(request.headers.get("Referer"))
        or normalize_origin(settings.CONNECTOR_REDIRECT_BASE_URI)
    )
    if origin not in connector_allowed_origins():
        raise OriginNotAllowed(origin or "an unknown origin")
    return origin


def app_callback_origin(return_origin: str) -> str:
    """Origin of the page the sign-in popup ends on.

    The provider returns either to the app's own callback page (when
    ``CONNECTOR_REDIRECT_BASE_URI`` names it) or to the API callback, which
    forwards to ``return_origin``.
    """
    configured = settings.CONNECTOR_REDIRECT_BASE_URI
    if urlsplit(configured).path.rstrip("/") == API_CALLBACK_PATH:
        return return_origin
    return normalize_origin(configured) or return_origin


def build_authorization(
    provider: str,
    user_id: str,
    connection_id: Optional[str] = None,
    *,
    install: bool = False,
    owner_id: Optional[str] = None,
    replace: bool = False,
) -> dict:
    """Start an OAuth sign-in for ``provider`` and return its authorization URL.

    Must run inside the request that starts the sign-in: the app origin it
    came from is where the sign-in returns.

    Args:
        provider: The connector, e.g. ``google_drive`` or ``github``.
        user_id: The caller, who alone can finish the sign-in.
        connection_id: The connection to sign in again, if any.
        install: GitHub: send the user to install the GitHub App (where the
            repositories it can read are chosen) instead of straight to
            authorization. GitHub returns to the callback with the same
            state when the app requests authorization during installation.
        owner_id: The team principal the account is for (the caller checked
            they are its Admin); None for the caller's own connection.
        replace: The sign-in replaces the account of the team connection
            ``connection_id`` with the caller's.

    Raises:
        OriginNotAllowed: See ``requesting_app_origin``.
        service.EncryptionKeyNotConfigured: See ``ensure_can_store_credentials``.
        service.ConnectionUnavailable: ``connection_id`` is not the owner's.
        ValueError: ``install`` for a provider with no installation page.
    """
    return_origin = requesting_app_origin()
    service.ensure_can_store_credentials()
    auth = ConnectorCreator.create_auth(provider)
    if install and not hasattr(auth, "get_installation_url"):
        raise ValueError(f"{provider} has no installation page")
    team = owner_id if is_principal_id(owner_id) else None
    with db_session() as conn:
        session_row = service.begin_oauth(
            conn, team or user_id, provider, connection_id, connected_by=user_id if team else None, replace=replace,
        )
        state = oauth_flows.start(
            conn, user_id, provider, str(session_row["id"]), return_origin, owner_id=team,
            replace_account=bool(team and replace),
        )
    url = auth.get_installation_url(state=state) if install else auth.get_authorization_url(state=state)
    return {
        "authorization_url": url,
        "state": state,
        "callback_origin": app_callback_origin(return_origin),
    }


def origin_not_allowed_response(err: OriginNotAllowed):
    """The 400 for a sign-in started from an origin that may not receive it; the origin is only logged."""
    current_app.logger.warning(str(err))
    return make_response(jsonify({
        "success": False,
        "error": "This app address is not an allowed origin for connector sign-ins; add it to CONNECTOR_ALLOWED_ORIGINS.",
        "code": "origin_not_allowed",
    }), 400)


def sign_in_owner(
    conn, user_id: str, connection_id: Optional[str], owner_param: Optional[str],
) -> tuple[Optional[str], bool]:
    """Whom a new sign-in is for, and whether it replaces a team connection's account.

    A sign-in into an existing connection goes by the row's owner (the
    caller must manage it) and ignores ``owner``; a new one is personal
    unless ``owner=team`` asks for the header's team.

    Args:
        conn: Open connection.
        user_id: The caller.
        connection_id: The connection signed in again, if any.
        owner_param: The request's ``owner``.

    Returns:
        ``(team principal or None, replace)``.

    Raises:
        ConnectionDenied: The caller may not manage ``connection_id``.
        WorkspaceError: See :func:`creation_owner`.
    """
    if connection_id:
        from docsgpt.api.connector.connections import replaces_account

        access = authorize_connection(conn, connection_id, user_id, "manage")
        return (access.owner_id, replaces_account(access)) if access.is_team else (None, False)
    owner_id, connected_by = creation_owner(conn, user_id, owner_param)
    return (owner_id, False) if connected_by else (None, False)


@connectors_ns.route("/api/connectors/auth")
class ConnectorAuth(Resource):
    @api.doc(
        description=(
            "Get connector OAuth authorization URL. owner=team connects the account for the team the workspace "
            "header names (Admins); without it the connection is the caller's own, whatever the header. "
            "connection_id signs a connection in again (its owner's, or a team's for its Admins; another Admin "
            "than whoever connected it replaces the account with theirs)."
        ),
        params={
            "provider": "Connector provider (e.g., google_drive)",
            "owner": "personal (default) or team",
            "connection_id": "The connection to sign in again",
        },
    )
    def get(self):
        try:
            provider = request.args.get('provider') or request.args.get('source')
            if not provider:
                return make_response(jsonify({"success": False, "error": "Missing provider"}), 400)

            if not (ConnectorCreator.is_supported(provider) or ConnectorCreator.has_auth(provider)):
                return make_response(jsonify({"success": False, "error": f"Unsupported provider: {provider}"}), 400)

            decoded_token = request.decoded_token
            if not decoded_token:
                return make_response(jsonify({"success": False, "error": "Unauthorized"}), 401)
            user_id = decoded_token.get('sub')
            connection_id = request.args.get("connection_id") or None
            try:
                with db_readonly() as conn:
                    owner_id, replace = sign_in_owner(conn, user_id, connection_id, request.args.get("owner"))
                started = build_authorization(
                    provider, user_id, connection_id,
                    install=request.args.get("install") in ("1", "true"),
                    owner_id=owner_id, replace=replace,
                )
            except (ConnectionDenied, WorkspaceError) as err:
                return err.response()
            except OriginNotAllowed as err:
                return origin_not_allowed_response(err)
            except service.EncryptionKeyNotConfigured as err:
                return make_response(
                    jsonify({"success": False, "error": str(err), "code": "encryption_key_default"}), 400,
                )
            except service.ConnectionUnavailable:
                return make_response(jsonify({"success": False, "error": "Connection not found"}), 404)
            except service.ConnectorDisabled as err:
                return make_response(jsonify({"success": False, "error": str(err), "code": "disabled"}), 403)
            return make_response(jsonify({"success": True, **started}), 200)
        except Exception as e:
            current_app.logger.error(f"Error generating connector auth URL: {e}", exc_info=True)
            return make_response(jsonify({"success": False, "error": "Failed to generate authorization URL"}), 500)


@connectors_ns.route("/api/connectors/callback")
class ConnectorsCallback(Resource):
    @api.doc(description="OAuth redirect URI for external connectors; forwards to the app's callback page")
    def get(self):
        """Forward the provider's answer to the app page that finishes the sign-in."""
        try:
            from flask import redirect

            state = request.args.get('state')
            if not state and request.args.get('installation_id'):
                # The GitHub App was installed from GitHub itself, not from a
                # DocsGPT sign-in: there is no state to tie the code to a user,
                # so the code is ignored and the user goes back to DocsGPT.
                return _render_callback_page(
                    "success",
                    "The GitHub App is installed. Return to DocsGPT and refresh the repository list.",
                    "github",
                )

            with db_readonly() as conn:
                flow = oauth_flows.peek(conn, state)
            # ``return_origin`` was allowed when the sign-in started; check it
            # again in case the allowed origins changed since.
            if flow is None or flow["return_origin"] not in connector_allowed_origins():
                return redirect(build_callback_redirect({
                    "status": "error",
                    "message": "This sign-in has expired. Please start again."
                }))
            # This request carries no login, so it cannot tell who consented.
            # The app page posts the code with the user's own login, and only
            # the user who started the sign-in can finish it.
            params = {key: request.args[key] for key in _FORWARDED_PARAMS if key in request.args}
            target = f"{flow['return_origin']}{APP_CALLBACK_PATH}?{urlencode(params)}"
            response = redirect(target, code=302)
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
            return response

        except Exception as e:
            current_app.logger.error(f"Error handling connector callback: {e}")
            return redirect(build_callback_redirect({
                "status": "error",
                "message": "Authentication failed. Please try again and make sure to grant all requested permissions."
            }))


def _paused(err: service.ConnectionUnavailable):
    from docsgpt.api.connector.connections import unavailable_response

    return unavailable_response(err)


def _exchange_code(provider: str, code: str) -> tuple[dict, str]:
    """Exchange an authorization code; return the sanitized token info and the account's name."""
    auth = ConnectorCreator.create_auth(provider)
    token_info = auth.exchange_code_for_tokens(code)
    try:
        if provider == "google_drive":
            credentials = auth.create_credentials_from_token_info(token_info)
            drive_service = auth.build_drive_service(credentials)
            user_info = drive_service.about().get(fields="user").execute()
            account = user_info.get('user', {}).get('emailAddress', 'Connected User')
        else:
            # GitHub names the account by its login, the others by email.
            user_info = token_info.get('user_info') or {}
            account = user_info.get('email') or user_info.get('login') or 'Connected User'
    except Exception as e:
        current_app.logger.warning(f"Could not get user info: {e}")
        account = 'Connected User'
    return auth.sanitize_token_info(token_info), account


def _team_sign_in_refusal(conn, flow: dict, user_id: str, failed: dict):
    """403 unless the person finishing a team's sign-in may still manage the team's connection, else None."""
    row = ConnectorSessionsRepository(conn).get_for_user(str(flow["connection_id"]), flow["owner_id"])
    if row is None:
        return make_response(jsonify({**failed, "error": "Connection not found"}), 404)
    access = connection_access(conn, row, user_id)
    if access is None or not access.can("manage"):
        current_app.logger.warning("Team connector sign-in refused: the person is no longer an Admin of the team")
        return make_response(jsonify({
            **failed, "error": CONNECTION_ADMIN_REQUIRED, "message": "This needs the admin role in the team",
        }), 403)
    return None


def _audit_team_sign_in(conn, user_id: str, connection: dict, before: Optional[dict], replace: bool) -> None:
    """Record a finished team sign-in: a new account, or one connected again (or replaced) by ``user_id``."""
    from docsgpt.api.connector.connections import audit_team_connection

    if before is None:
        audit_team_connection(
            conn, user_id, "team.connection_added", connection,
            connector_key=connection.get("connector_key"), account_label=service.account_label(connection),
        )
        return
    audit_team_connection(
        conn, user_id, "team.connection_reconnected", connection,
        replaced=replace, previous_connected_by=before.get("connected_by"),
    )


@connectors_ns.route("/api/connectors/auth/complete")
class ConnectorAuthComplete(Resource):
    @api.expect(api.model("ConnectorAuthCompleteModel", {
        "code": fields.String(required=True, description="The provider's authorization code"),
        "state": fields.String(required=True, description="The state the provider echoed"),
    }))
    @api.doc(
        description=(
            "Finish a connector sign-in: the app's callback page posts the provider's code and state. Only "
            "whoever started it finishes it; a sign-in for a team needs them still its Admin (403 "
            "connection_admin_required, the sign-in is used up) and goes to the team the sign-in named, "
            "never the request's workspace. A replacing sign-in into an account the team already has: "
            "409 account_already_connected with connection_id."
        )
    )
    def post(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False, "error": "Unauthorized"}), 401)
        user_id = decoded_token.get("sub")
        data = request.get_json(silent=True) or {}
        code, state = data.get("code"), data.get("state")
        if not isinstance(code, str) or not code or not isinstance(state, str) or not state:
            return make_response(jsonify({"success": False, "error": "code and state are required"}), 400)
        try:
            # Used up whoever presents it, so a refused state cannot be retried.
            with db_session() as conn:
                flow = oauth_flows.take(conn, state, user_id)
            if flow is None:
                current_app.logger.warning("Connector sign-in refused: state unknown, expired or another user's")
                return make_response(
                    jsonify({"success": False, "error": "This sign-in has expired. Please start again."}), 400,
                )
            provider = flow["provider"]
            failed = {"success": False, "provider": provider, "return_origin": flow["return_origin"]}
            # The flow, never the request, says which team the account is for.
            team_owner = flow.get("owner_id") if is_principal_id(flow.get("owner_id")) else None
            if team_owner:
                # Checked before the code is spent, and again with the write.
                with db_readonly() as conn:
                    refused = _team_sign_in_refusal(conn, flow, user_id, failed)
                if refused is not None:
                    return refused
            try:
                token_info, account = _exchange_code(provider, code)
            except Exception as e:
                current_app.logger.error(f"Error exchanging code for tokens: {e}", exc_info=True)
                return make_response(jsonify({
                    **failed,
                    "error": "Authentication failed. Please try again and make sure to grant all requested permissions.",
                }), 400)
            with db_session() as conn:
                repo = ConnectorSessionsRepository(conn)
                pending = repo.get_for_user(str(flow["connection_id"]), team_owner or user_id)
                if pending is None or pending.get("provider") != provider:
                    return make_response(jsonify({**failed, "error": "Connection not found"}), 404)
                replace = bool(team_owner and flow.get("replace_account"))
                before = None
                if team_owner:
                    refused = _team_sign_in_refusal(conn, flow, user_id, failed)
                    if refused is not None:
                        return refused
                    before = pending if replace else repo.find_account(
                        team_owner, provider, server_url=None, account_label=account,
                    )
                try:
                    connection = service.complete_oauth(
                        conn, pending, provider, token_info, account,
                        connected_by=user_id if team_owner else None, replace=replace,
                    )
                except service.AccountAlreadyConnected as err:
                    return make_response(jsonify({
                        **failed, "error": ACCOUNT_ALREADY_CONNECTED, "message": str(err),
                        "connection_id": err.connection_id,
                    }), 409)
                if team_owner:
                    _audit_team_sign_in(conn, user_id, connection, before, replace)
            return make_response(jsonify({
                "success": True,
                "provider": provider,
                "connection_id": str(connection["id"]),
                "user_email": account,
                # Where the page that started the sign-in lives, for the popup's message.
                "return_origin": flow["return_origin"],
            }), 200)
        except Exception as e:
            current_app.logger.error(f"Error completing connector sign-in: {e}", exc_info=True)
            return make_response(jsonify({"success": False, "error": "Failed to complete sign-in"}), 500)


@connectors_ns.route("/api/connectors/files")
class ConnectorFiles(Resource):
    @api.expect(api.model("ConnectorFilesModel", {
        "provider": fields.String(required=True),
        "connection_id": fields.String(required=False),
        "session_token": fields.String(required=False, description="Legacy; use connection_id"),
        "folder_id": fields.String(required=False),
        "limit": fields.Integer(required=False),
        "page_token": fields.String(required=False),
        "search_query": fields.String(required=False),
    }))
    @api.doc(description="List files from a connector provider (supports pagination and search)")
    def post(self):
        try:
            data = request.get_json()
            provider = data.get('provider')
            limit = data.get('limit', 10)

            if not provider or not (data.get('connection_id') or data.get('session_token')):
                return make_response(
                    jsonify({"success": False, "error": "provider and connection_id are required"}), 400,
                )

            decoded_token = request.decoded_token
            if not decoded_token:
                return make_response(jsonify({"success": False, "error": "Unauthorized"}), 401)
            user = decoded_token.get('sub')
            # Listing files browses the account: on a team's, only whoever connected it.
            try:
                session = service.resolve_request_connection(user, provider, data, action="pick")
            except ConnectionDenied as denied:
                return denied.response()
            if session is None:
                return make_response(jsonify({"success": False, "error": "Invalid or unauthorized session"}), 401)

            try:
                service.ensure_account_usable(None, session)
                loader = ConnectorCreator.create_connector(provider, connection_id=str(session["id"]))
            except service.ConnectionUnavailable as err:
                if err.status == service.STATUS_PAUSED:
                    return _paused(err)
                return make_response(
                    jsonify({"success": False, "error": "Reconnect to continue", "reconnect": True}), 401,
                )

            generic_keys = {'provider', 'session_token', 'connection_id'}
            input_config = {
                k: v for k, v in data.items() if k not in generic_keys
            }
            input_config['list_only'] = True
                
            documents = loader.load_data(input_config)

            files = []
            for doc in documents[:limit]:
                metadata = doc.extra_info
                modified_time = metadata.get('modified_time')
                if modified_time:
                    date_part = modified_time.split('T')[0]
                    time_part = modified_time.split('T')[1].split('.')[0].split('Z')[0]
                    formatted_time = f"{date_part} {time_part}"
                else:
                    formatted_time = None

                files.append({
                    'id': doc.doc_id,
                    'name': metadata.get('file_name', 'Unknown File'),
                    'type': metadata.get('mime_type', 'unknown'),
                    'size': metadata.get('size', None),
                    'modifiedTime': formatted_time,
                    'isFolder': metadata.get('is_folder', False)
                })

            next_token = getattr(loader, 'next_page_token', None)
            has_more = bool(next_token)

            return make_response(jsonify({
                "success": True, 
                "files": files, 
                "total": len(files), 
                "next_page_token": next_token, 
                "has_more": has_more
            }), 200)
        except Exception as e:
            current_app.logger.error(f"Error loading connector files: {e}", exc_info=True)
            return make_response(jsonify({"success": False, "error": "Failed to load files"}), 500)


@connectors_ns.route("/api/connectors/validate-session")
class ConnectorValidateSession(Resource):
    @api.expect(api.model("ConnectorValidateSessionModel", {
        "provider": fields.String(required=True),
        "connection_id": fields.String(required=False),
        "session_token": fields.String(required=False, description="Legacy; use connection_id"),
    }))
    @api.doc(description="Validate a connection and return the account and a short-lived access token")
    def post(self):
        try:
            data = request.get_json() or {}
            provider = data.get('provider')
            if not provider or not (data.get('connection_id') or data.get('session_token')):
                return make_response(
                    jsonify({"success": False, "error": "provider and connection_id are required"}), 400,
                )

            decoded_token = request.decoded_token
            if not decoded_token:
                return make_response(jsonify({"success": False, "error": "Unauthorized"}), 401)
            user = decoded_token.get('sub')

            try:
                session = service.resolve_request_connection(user, provider, data, action="pick")
            except ConnectionDenied as denied:
                return denied.response()
            if session is None:
                return make_response(jsonify({"success": False, "error": "Invalid or expired session"}), 401)
            try:
                token = service.picker_token(str(session["id"]), session.get("provider"))
            except service.ConnectionUnavailable as err:
                if err.status == service.STATUS_PAUSED:
                    return _paused(err)
                return make_response(jsonify({
                    "success": False,
                    "expired": True,
                    "error": "Session token has expired. Please reconnect."
                }), 401)
            except service.TransientConnectionError:
                return make_response(
                    jsonify({"success": False, "error": "The provider is not responding. Try again."}), 503,
                )

            return make_response(jsonify({
                "success": True,
                "expired": False,
                "connection_id": str(session["id"]),
                "user_email": session.get('account_label') or session.get('user_email') or 'Connected User',
                **token,
            }), 200)
        except Exception as e:
            current_app.logger.error(f"Error validating connector session: {e}", exc_info=True)
            return make_response(jsonify({"success": False, "error": "Failed to validate session"}), 500)


@connectors_ns.route("/api/connectors/disconnect")
class ConnectorDisconnect(Resource):
    @api.expect(api.model("ConnectorDisconnectModel", {"provider": fields.String(required=True), "session_token": fields.String(required=False)}))
    @api.doc(description="Disconnect a connector session")
    def post(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False, "error": "Unauthorized"}), 401)
        try:
            data = request.get_json()
            provider = data.get('provider')
            if not provider:
                return make_response(jsonify({"success": False, "error": "provider is required"}), 400)

            session = service.resolve_request_connection(decoded_token.get('sub'), provider, data)
            if session is not None:
                with db_session() as conn:
                    service.disconnect(conn, session)

            return make_response(jsonify({"success": True}), 200)
        except Exception as e:
            current_app.logger.error(f"Error disconnecting connector session: {e}", exc_info=True)
            return make_response(jsonify({"success": False, "error": "Failed to disconnect session"}), 500)


@connectors_ns.route("/api/connectors/sync")
class ConnectorSync(Resource):
    @api.expect(
        api.model(
            "ConnectorSyncModel",
            {
                "source_id": fields.String(required=True, description="Source ID to sync"),
                "connection_id": fields.String(
                    required=False,
                    description="Connection to sync with; defaults to the source's own (ignored for "
                    "team editors, whose sync always uses the source's own connection)",
                ),
                "session_token": fields.String(required=False, description="Legacy; use connection_id")
            },
        )
    )
    @api.doc(
        description=(
            "Sync connector source to check for modifications. A 409 with code connection_missing when the "
            "source has no connection (it was removed) and none is named, as for a team editor, who can't "
            "name one; code reconnect_needed when a team editor's sync finds the source's connection signed out; "
            "code connection_paused (with paused_for) for a team's source whose team account is paused. A team's "
            "source is synced by its Editors and up, through the team's connection, and bills the caller."
        )
    )
    def post(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)

        try:
            data = request.get_json() or {}
            source_id = data.get('source_id')

            if not source_id:
                return make_response(
                    jsonify({
                        "success": False,
                        "error": "source_id is required"
                    }),
                    400
                )
            user_id = decoded_token.get('sub')
            # Owner or team editor. The sync always runs AS the owner, with the
            # owner's connector account: a grantee can't point the source at
            # their own account (that is ``reconnect``, owner-only).
            try:
                with db_readonly() as conn:
                    source, ra = load_source(conn, source_id, user_id, "edit")
            except AccessDenied as err:
                return make_response(
                    jsonify({"success": False, "error": err.message, "message": err.message}),
                    err.status,
                )
            owner_id = ra.owner_id
            # A team's source syncs through the team's own connection, never one the caller names.
            is_owner = ra.access == "owner" and not ra.is_team_item
            # A converted wiki doesn't sync: it would replace the wiki's pages,
            # and the worker skips it, so a success here would never finish.
            if _is_wiki(source):
                return _sync_refusal(_WIKI_NO_SYNC, "wiki")

            selection = connector_selection(source)
            source_type = selection.get('provider')
            if not source_type:
                return make_response(
                    jsonify({
                        "success": False,
                        "error": "Source provider not found in remote_data"
                    }),
                    400
                )

            if is_owner:
                lookup = dict(data)
                if not (lookup.get('connection_id') or lookup.get('session_token')):
                    if not source.get('connection_id'):
                        # Its connection was removed with "keep sources"
                        # (connection_id is NULL now): connecting the
                        # account again is the way back.
                        return _sync_refusal(_CONNECTION_REMOVED, "connection_missing", 409)
                    lookup['connection_id'] = str(source['connection_id'])
                session = service.resolve_request_connection(user_id, source_type, lookup)
                if session is None:
                    return make_response(
                        jsonify({"success": False, "error": "Invalid or unauthorized session"}),
                        401,
                    )
                task_kwargs = connector_sync_kwargs(source, owner_id, user_id, selection, str(session["id"]))
            else:
                # A grantee can't name a connection: theirs would read the
                # source's files with another account. A team member's sync
                # bills them, and waits while the team's account is paused.
                with db_readonly() as conn:
                    task_kwargs = owner_connector_sync(conn, source, owner_id, user_id)
                if isinstance(task_kwargs, Response):
                    return task_kwargs

            # A person asked: a pause after failed syncs is lifted, and the
            # sync pauses the source again if it fails the same way.
            resume_paused_sync(str(source["id"]), owner_id)
            # The sync runs as the owner; its events also reach the caller
            # (a team editor isn't the owner). The retriever goes as stored:
            # the worker keeps a NULL one rather than defaulting it.
            task = ingest_connector_task.delay(**{**task_kwargs, "retriever": source.get('retriever', 'classic')})

            return make_response(
                jsonify({
                    "success": True,
                    "task_id": task.id
                }), 
                200
            )

        except Exception as err:
            current_app.logger.error(
                f"Error syncing connector source: {err}",
                exc_info=True
            )
            return make_response(
                jsonify({
                    "success": False,
                    "error": "Failed to sync connector source"
                }),
                400
            )


@connectors_ns.route("/api/connectors/callback-status")
class ConnectorCallbackStatus(Resource):
    @api.doc(description="Return HTML page with connector authentication status")
    def get(self):
        """Return HTML page with connector authentication status"""
        try:
            # Query params are attacker-controllable, so this page never
            # carries a session token; the OAuth callback renders that itself.
            return _render_callback_page(
                request.args.get('status', 'error'),
                request.args.get('message', ''),
                request.args.get('provider', 'connector'),
            )
        except Exception as e:
            current_app.logger.error(f"Error rendering callback status page: {e}")
            return make_response("Authentication error occurred", 500, {'Content-Type': 'text/html'})



import logging
import platform
import uuid

import dotenv
import jwt
from flask import Flask, Response, g, jsonify, redirect, request
from werkzeug.exceptions import RequestEntityTooLarge

from docsgpt.auth import handle_auth, principal_refusal

from docsgpt.core import log_context
from docsgpt.core.paths import env_file
from docsgpt.core.logging_config import setup_logging

setup_logging()

from docsgpt.api import api  # noqa: E402
from docsgpt.api.account_state import ACCOUNT_DEACTIVATED, read_account  # noqa: E402
from docsgpt.api.admin import admin_ns  # noqa: E402
from docsgpt.api.agent_origins import enforce_agent_origin  # noqa: E402
from docsgpt.api.answer import answer  # noqa: E402
from docsgpt.api.devices import devices_bp  # noqa: E402
from docsgpt.api.file_viewer import file_viewer_bp  # noqa: E402
from docsgpt.api.internal.routes import internal  # noqa: E402
from docsgpt.api.oidc import oidc_bp  # noqa: E402
from docsgpt.api.oidc.denylist import is_denied as oidc_session_denied  # noqa: E402
from docsgpt.api.pat.routes import pat_ns  # noqa: E402
from docsgpt.api.pat.rules import authorize as authorize_pat  # noqa: E402
from docsgpt.api.pat.tokens import is_pat  # noqa: E402
from docsgpt.api.scim import scim_bp  # noqa: E402
from docsgpt.api.user.artifacts.authz import bearer_agent_key  # noqa: E402
from docsgpt.api.user.authz import ROLE_USER, resolve_roles  # noqa: E402
from docsgpt.api.user.routes import user  # noqa: E402
from docsgpt.api.connector.routes import connector  # noqa: E402
from docsgpt.api.connector import connections as _connections  # noqa: E402,F401
from docsgpt.api.v1 import v1_bp  # noqa: E402
from docsgpt.api.visual import visual_bp  # noqa: E402
from docsgpt.celery_init import celery  # noqa: E402
from docsgpt.core.secret_key import resolve_jwt_secret_key  # noqa: E402
from docsgpt.core.settings import settings  # noqa: E402
from docsgpt.core.settings.agents import WORKFLOW_MAX_VISITS  # noqa: E402
from docsgpt.storage.db import request_memo, source_store  # noqa: E402
from docsgpt.storage.db.bootstrap import (  # noqa: E402
    ensure_database_ready,
    ensure_vector_schema,
)
from docsgpt.guardrails.floor import import_env_floor  # noqa: E402
from docsgpt.storage.db.embeddings_pin import (  # noqa: E402
    resolve_embeddings_pin,
    warn_on_source_model_mismatch,
)
from docsgpt.stt.upload_limits import (  # noqa: E402
    build_stt_file_size_limit_message,
    should_reject_stt_request,
)
from docsgpt.upload_limits import (  # noqa: E402
    is_document_upload_path,
    upload_request_limit_message,
)


if platform.system() == "Windows":
    import pathlib

    pathlib.PosixPath = pathlib.WindowsPath
dotenv.load_dotenv(env_file())

# Self-bootstrap the user-data Postgres DB. Runs before any blueprint or
# repository touches the engine, so the first request can't race the
# schema being created. Gated by AUTO_CREATE_DB / AUTO_MIGRATE settings
# (default ON for dev; disable in prod if schema is managed out-of-band).
ensure_database_ready(
    settings.POSTGRES_URI,
    create_db=settings.AUTO_CREATE_DB,
    migrate=settings.AUTO_MIGRATE,
    logger=logging.getLogger("docsgpt.app"),
)

# Unmarked sources predate per-index publication markers. All API and
# worker processes agree on the first configured backend after upgrade.
if settings.POSTGRES_URI:
    source_store.record_baseline()

# Which embedding model this installation uses is a property of its index, not of
# the release. Resolve it before the vector schema hook below, which sizes the
# table from EMBEDDINGS_NAME, and before anything embeds.
resolve_embeddings_pin(logging.getLogger("docsgpt.app"))
warn_on_source_model_mismatch(logging.getLogger("docsgpt.app"))
# GUARDRAILS_FLOOR (deprecated) becomes the stored floor on the first start
# that has it and none stored; the floor is edited in Admin > Guardrails.
import_env_floor(logging.getLogger("docsgpt.app"))

# Own the vector DB's schema here too, so the retrieval hot path is pure reads
# instead of re-running DDL for every source of every request.
if settings.AUTO_VECTOR_SCHEMA:
    _vector_schema_log = logging.getLogger("docsgpt.app")
    try:
        ensure_vector_schema(logger=_vector_schema_log)
    except Exception:
        # The vector DB is often a separate cluster. This runs at import time,
        # so re-raising would stop gunicorn and every Celery worker from
        # booting -- taking auth, chat history and webhooks down over a fault
        # that only affects retrieval. PGVectorStore re-checks the schema on
        # its write path, so degrading here loses nothing.
        _vector_schema_log.exception(
            "ensure_vector_schema failed; retrieval is degraded until the "
            "vector database is reachable and its width matches EMBEDDINGS_NAME."
        )

from docsgpt.agents.default_tools import (  # noqa: E402
    validate_default_chat_tools,
)

validate_default_chat_tools()

from docsgpt.guardrails.guardrail_creator import warn_unknown_checks_enabled  # noqa: E402

# An allowlist entry that names no check (a typo, or "none" meant as "off") is
# ignored, which can leave every check disabled; say so rather than stay silent.
warn_unknown_checks_enabled()

from docsgpt.core.model_registry import check_model_setup  # noqa: E402

# Both API and worker log a missing default at startup. Explicit alternatives
# remain available and the operator can diagnose the same problem with docsgpt doctor.
check_model_setup()

app = Flask(__name__)
app.register_blueprint(user)
app.register_blueprint(answer)
app.register_blueprint(internal)
app.register_blueprint(connector)
app.register_blueprint(devices_bp)
app.register_blueprint(oidc_bp)
app.register_blueprint(scim_bp)
app.register_blueprint(v1_bp)
app.register_blueprint(visual_bp)
app.register_blueprint(file_viewer_bp)
# Register the admin namespace once. The membership guard makes this idempotent
# if docsgpt.app is re-imported (coverage tests reload the module): without
# it, re-running add_namespace would re-register routes on the already-served
# first app and raise "add_url_rule can no longer be called".
if admin_ns not in api.namespaces:
    api.add_namespace(admin_ns)
if pat_ns not in api.namespaces:
    api.add_namespace(pat_ns)
celery.config_from_object("docsgpt.celeryconfig")
api.init_app(app)


def _upload_limit_error_payload() -> dict[str, bool | str]:
    """Build a consistent 413 payload using the active route-specific limit."""
    active_limit = request.max_content_length
    if active_limit is None:
        active_limit = settings.UPLOAD_MAX_REQUEST_BYTES
    return {
        "success": False,
        "message": upload_request_limit_message(active_limit),
    }


@app.errorhandler(RequestEntityTooLarge)
def handle_request_entity_too_large(_error):
    """Return API-shaped JSON instead of Werkzeug's HTML 413 page."""
    return jsonify(_upload_limit_error_payload()), 413


@api.errorhandler(RequestEntityTooLarge)
def handle_restx_request_entity_too_large(_error):
    """Keep Flask-RESTX from replacing the configured upload-limit response."""
    return _upload_limit_error_payload(), 413


# What an upload request carries besides its file: the form fields and the
# multipart framing. Held back from the request cap in the file cap /api/config
# reports, so a file at that cap is not refused with a 413.
UPLOAD_FORM_ALLOWANCE_BYTES = 64 * 1024


@app.before_request
def enforce_document_upload_request_size_limit():
    """Bound multipart parsing for public file-upload routes only.

    Internal worker index uploads are intentionally excluded; they are trusted
    service traffic and can legitimately exceed the end-user document limit.
    """
    if request.method == "OPTIONS" or not is_document_upload_path(request.path):
        return None
    request_limit = (
        settings.PARSE_SPEC_MAX_BYTES
        if request.path == "/api/parse_spec" and request.is_json
        else settings.UPLOAD_MAX_REQUEST_BYTES
    )
    request.max_content_length = request_limit
    if (
        request.content_length is not None
        and request.content_length > request_limit
    ):
        raise RequestEntityTooLarge()
    return None

# The same stable secret also signs opaque agent-image capabilities, including
# in no-auth mode. Production replicas must receive one shared configured key;
# only local development may use the atomic filesystem fallback.
settings.JWT_SECRET_KEY = resolve_jwt_secret_key(
    settings.JWT_SECRET_KEY,
    settings.DEPLOYMENT_TYPE,
)
SIMPLE_JWT_TOKEN = None
if settings.AUTH_TYPE == "simple_jwt":
    payload = {"sub": "local"}
    SIMPLE_JWT_TOKEN = jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm="HS256")
    print(f"Generated Simple JWT Token: {SIMPLE_JWT_TOKEN}")


def _warn_default_encryption_key() -> None:
    """Say when stored credentials are sealed with the public default key."""
    from docsgpt.security.encryption import is_default_encryption_key

    if not is_default_encryption_key():
        return
    rotate = (
        "Set your own value, put `default-docsgpt-encryption-key` in ENCRYPTION_SECRET_KEY_PREVIOUS, restart, "
        "then run `docsgpt connectors reencrypt`."
    )
    if settings.AUTH_TYPE:
        logging.getLogger(__name__).warning(
            "ENCRYPTION_SECRET_KEY is the public default: new connections are refused, and tool, MCP and "
            "custom-model secrets are sealed with the public key. " + rotate
        )
    else:
        logging.getLogger(__name__).warning(
            "ENCRYPTION_SECRET_KEY is the public default. Stored credentials are only as safe as that key; "
            "change it before exposing this install. " + rotate
        )


_warn_default_encryption_key()


@app.route("/")
def home():
    if request.remote_addr in ("0.0.0.0", "127.0.0.1", "localhost", "172.18.0.1"):
        return redirect("http://localhost:5173")
    else:
        return "Welcome to DocsGPT Backend!"


@app.route("/api/health")
def health():
    return jsonify({"status": "ok"})


def _source_ocr_mode() -> str:
    """What OCR of source files is on this deployment: ``off``, ``free`` or ``paid``."""
    if not settings.OCR_ENABLED:
        return "off"
    from docsgpt.core.ocr_models import ocr_is_free

    try:
        return "free" if ocr_is_free() else "paid"
    except Exception:
        # An engine that cannot be resolved is not known to be free.
        return "paid"


@app.route("/api/config")
def get_config():
    from docsgpt import decisions
    from docsgpt.graphrag import graphrag_available
    from docsgpt.stt.stt_creator import STTCreator
    from docsgpt.tts.tts_creator import TTSCreator
    from docsgpt.vectorstore.vector_creator import VectorCreator

    decision_available = decisions.available()
    # Every file goes in one request, so the request cap, less the form's
    # allowance, bounds a file too.
    request_room = max(1, int(settings.UPLOAD_MAX_REQUEST_BYTES) - UPLOAD_FORM_ALLOWANCE_BYTES)
    upload_max_file_bytes = min(int(settings.UPLOAD_MAX_FILE_BYTES), request_room)
    # An audio file is also held to the transcription cap (0 turns it off),
    # which refuses the whole upload (stt/upload_limits.py).
    stt_max_file_bytes = max(0, int(settings.STT_MAX_FILE_SIZE_MB)) * 1024 * 1024
    upload_max_audio_bytes = (
        min(stt_max_file_bytes, upload_max_file_bytes) if stt_max_file_bytes else upload_max_file_bytes
    )
    store = str(settings.VECTOR_STORE or "").lower()
    store_capabilities = VectorCreator.capabilities(store)
    response = {
        "auth_type": settings.AUTH_TYPE,
        "requires_auth": settings.AUTH_TYPE in ["simple_jwt", "session_jwt", "oidc"],
        "graphrag_available": graphrag_available(),
        # Both kept one release for older frontends; ``vector_store`` says the same and more.
        "hybrid_available": "keyword_search" in store_capabilities,
        # The vector store, its tier and capabilities (vectorstore/base.py),
        # so the UI hides a control the store can't honour.
        "vector_store": {
            "name": store,
            "tier": VectorCreator.tier(store),
            "capabilities": sorted(store_capabilities),
        },
        # What OCR is here, for a source's "Read scanned pages and images"
        # switch: "off" (OCR_ENABLED is off: nothing to switch), "free" (a
        # local engine or the operator's own hardware) or "paid" (its pages
        # are billed to the user's usage).
        "source_ocr": _source_ocr_mode(),
        "tts_available": TTSCreator.is_enabled(settings.TTS_PROVIDER),
        "stt_available": STTCreator.is_enabled(settings.STT_PROVIDER),
        # Lets a frontend built before the Connectors page run against this
        # backend, and a new frontend hide the page against an older one.
        "connectors_enabled": True,
        # The composer offers Knowledge once its files pass this share of
        # the selected model's window.
        "attachment_budget_share": float(settings.ATTACHMENT_BUDGET_SHARE),
        # Whether the decision model can answer here; never loads it. The
        # details (status, speed, feature verdicts) are admin-only:
        # /api/admin/decisions.
        "decision_available": decision_available,
        # Whether sources may turn relevance on (DECISION_RELEVANCE_ENABLED,
        # with the model available); the source settings show its controls
        # only then. Read from settings and the client's own state, so this
        # route never loads, warms or times the model.
        "decision_relevance_enabled": bool(settings.DECISION_RELEVANCE_ENABLED and decision_available),
        # Whether the model may score text for prompt injection
        # (DECISION_INJECTION_ENABLED, with the model available).
        "decision_injection_enabled": bool(settings.DECISION_INJECTION_ENABLED and decision_available),
        # Whether the model may label stored conversations for analytics
        # (DECISION_ANALYTICS_ENABLED, with the model available).
        "decision_analytics_enabled": bool(settings.DECISION_ANALYTICS_ENABLED and decision_available),
        # The agent editor's limits for the two kinds of topic.
        "analytics_max_topics": int(settings.ANALYTICS_MAX_TOPICS),
        "analytics_max_overlapping_topics": int(settings.ANALYTICS_MAX_OVERLAPPING_TOPICS),
        # The Website source form's page limit: its default and the cap.
        "web_default_pages": int(settings.WEB_DEFAULT_PAGES),
        "web_max_pages": int(settings.WEB_MAX_PAGES),
        # A run follows one path. An agent file carries every branch.
        "workflow_max_visits": WORKFLOW_MAX_VISITS,
        "agent_import_max_workflow_nodes": int(settings.AGENT_IMPORT_MAX_WORKFLOW_NODES),
        # The upload dialog refuses a file, or an audio file, over the cap
        # the server enforces.
        "upload_max_file_bytes": upload_max_file_bytes,
        "upload_max_audio_bytes": upload_max_audio_bytes,
        # The instance's per-turn limits, which an agent's Tool rounds, Tool
        # time limit and Knowledge searches switch on at (0: none).
        "max_tool_iterations": int(settings.MAX_TOOL_ITERATIONS),
        "agent_turn_deadline_seconds": int(settings.AGENT_TURN_DEADLINE_SECONDS),
        "internal_search_max_calls": int(settings.INTERNAL_SEARCH_MAX_CALLS),
    }
    if settings.AUTH_TYPE == "oidc":
        response["oidc"] = {
            "login_path": "/api/auth/oidc/login",
            "logout_path": "/api/auth/oidc/logout",
            "provider_name": settings.OIDC_PROVIDER_NAME,
        }
    return jsonify(response)


@app.route("/api/generate_token")
def generate_token():
    if settings.AUTH_TYPE == "session_jwt":
        new_user_id = str(uuid.uuid4())
        token = jwt.encode(
            {"sub": new_user_id}, settings.JWT_SECRET_KEY, algorithm="HS256"
        )
        return jsonify({"token": token})
    return jsonify({"error": "Token generation not allowed in current auth mode"}), 400


_LOG_CTX_TOKEN_ATTR = "_log_ctx_token"


@app.before_request
def _bind_log_context():
    """Bind activity_id + endpoint for the duration of this request.

    Runs before ``authenticate_request``; ``user_id`` is overlaid in a
    follow-up handler once the JWT has been decoded.
    """
    if request.method == "OPTIONS":
        return None
    activity_id = str(uuid.uuid4())
    request.activity_id = activity_id
    token = log_context.bind(
        activity_id=activity_id,
        endpoint=request.endpoint,
    )
    setattr(request, _LOG_CTX_TOKEN_ATTR, token)
    return None


@app.teardown_request
def _reset_log_context(_exc):
    # SSE streams keep yielding after teardown fires, but a2wsgi runs each
    # request inside ``copy_context().run(...)``, so this reset doesn't
    # leak into the stream's view of the context.
    token = getattr(request, _LOG_CTX_TOKEN_ATTR, None)
    if token is not None:
        # Flask >= 3.1.2 tears a stream_with_context request down twice: once
        # when the view returns, once when the generator is finalized. Clear
        # the token first — resetting one twice raises RuntimeError.
        setattr(request, _LOG_CTX_TOKEN_ATTR, None)
        log_context.reset(token)


@app.before_request
def enforce_stt_request_size_limits():
    if request.method == "OPTIONS":
        return None
    if should_reject_stt_request(request.path, request.content_length):
        return (
            jsonify(
                {
                    "success": False,
                    "message": build_stt_file_size_limit_message(),
                }
            ),
            413,
        )
    return None


@app.before_request
def authenticate_request():
    if request.method == "OPTIONS":
        return "", 200
    # OpenAI-compatible routes authenticate via opaque agent API keys in the
    # Authorization header, which the JWT decoder below would reject. Defer
    # auth to the route handlers (see docsgpt/api/v1/routes.py).
    if request.path.startswith("/v1/"):
        request.decoded_token = None
        return None
    # Remote-device CLI endpoints carry opaque ``tok_…`` session tokens
    # (not JWTs); ``verify_device_session`` runs inside the route handler.
    # The redeem endpoint is tokenless — it authenticates via the one-time
    # ``user_code`` inside ``redeem_pairing`` — so it's exempt too. Pairing
    # create + status stay JWT-protected (UI calls).
    if (
        request.path.startswith("/api/devices/poll")
        or request.path.startswith("/api/devices/sessions/")
        or request.path == "/api/devices/me"
        or request.path == "/api/devices/pairings/redeem"
        # Monitor links: the token in the path is the credential.
        or request.path.startswith(("/api/triggers/", "/api/approvals/"))
    ):
        request.decoded_token = None
        return None
    # OIDC login/callback/token endpoints must stay reachable even when the
    # browser still carries a stale or expired Bearer token — otherwise the
    # 401 below would lock the user out of the only path to a fresh session.
    if request.path.startswith("/api/auth/oidc/"):
        request.decoded_token = None
        return None
    # SCIM provisioning authenticates with its own bearer token (SCIM_TOKEN),
    # validated inside the blueprint.
    if request.path.startswith("/scim/"):
        request.decoded_token = None
        return None
    # An agent API key sent as ``Authorization: Bearer`` to the artifact and
    # visual routes is not a session token either: the routes resolve it to the
    # agent-scoped principal (``docsgpt/api/user/artifacts/authz.py``).
    # Only a UUID-shaped value counts, so JWTs and PATs are decoded as usual.
    if (
        request.path == "/api/artifacts" or request.path.startswith(("/api/artifacts/", "/api/visuals/"))
    ) and bearer_agent_key(request.headers):
        request.decoded_token = None
        return None
    decoded_token = handle_auth(request)
    # Checked again here, whatever the decoder: nobody acts as a team principal.
    refusal = principal_refusal(decoded_token)
    if refusal is not None:
        return jsonify(refusal), 401
    if not decoded_token:
        request.decoded_token = None
    elif "error" in decoded_token:
        return jsonify(decoded_token), 401
    elif is_pat(decoded_token):
        # Scopes and resource restrictions are enforced here, centrally and
        # deny by default (docsgpt/api/pat/rules.py). A token never carries
        # admin, whatever its owner holds, and the session denylist does not
        # apply: the token lookup already excludes revoked tokens and
        # deactivated users.
        denied = authorize_pat(request, decoded_token)
        if denied is not None:
            body, status = denied
            return jsonify(body), status
        decoded_token["roles"] = [ROLE_USER]
        request.decoded_token = decoded_token
    elif settings.AUTH_TYPE == "oidc" and oidc_session_denied(decoded_token):
        # Back-channel logout / SCIM deactivation revoked this session.
        return (
            jsonify(
                {
                    "message": "Authentication error: session revoked",
                    "error": "token_revoked",
                }
            ),
            401,
        )
    else:
        # One read per request: whether the account is active, and its grants.
        account = read_account(decoded_token)
        if account.deactivated:
            return jsonify(ACCOUNT_DEACTIVATED), 403
        # Resolve roles once here, the single authenticated chokepoint. Roles
        # are computed (never read from the JWT) and overwrite any inbound
        # 'roles' claim. /v1, device, oidc, and scim paths set decoded_token
        # above and never reach here, so they stay role-less by design.
        decoded_token["roles"] = resolve_roles(decoded_token, account.granted_roles)
        request.decoded_token = decoded_token


@app.before_request
def _bind_user_id_to_log_context():
    # Registered after ``authenticate_request`` (Flask runs before_request
    # handlers in registration order), so ``request.decoded_token`` is
    # populated by the time we read it. ``teardown_request`` unwinds the
    # whole request-level bind, so no separate reset token is needed here.
    if request.method == "OPTIONS":
        return None
    decoded_token = getattr(request, "decoded_token", None)
    user_id = decoded_token.get("sub") if isinstance(decoded_token, dict) else None
    if user_id:
        log_context.bind(user_id=user_id)
    return None


# The routes that run an agent turn; their setup reads the same rows many times.
_MEMO_PATHS = frozenset({"/stream", "/api/answer", "/v1/chat/completions"})


@app.before_request
def _open_request_memo() -> None:
    """Let an answer request reuse the rows it has read (``storage.db.request_memo``)."""
    if request.method == "POST" and request.path in _MEMO_PATHS:
        g.request_memo_token = request_memo.start()


@app.teardown_request
def _close_request_memo(_exc) -> None:
    """Close the memo; a streaming body took it along (``request_memo.carry``)."""
    token = g.pop("request_memo_token", None)  # teardown runs twice for some streams
    if token is not None:
        request_memo.end(token)


# Registered after the auth and size-limit hooks: a refused key's warning
# carries the request's log context, and an oversized upload is rejected
# before its form is parsed for the key.
app.before_request(enforce_agent_origin)


@app.after_request
def after_request(response: Response) -> Response:
    """Add CORS headers for the pure Flask development entrypoint."""
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = (
        "Content-Type, Authorization, Idempotency-Key, X-DocsGPT-Workspace"
    )
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
    return response


if __name__ == "__main__":
    app.run(debug=settings.FLASK_DEBUG_MODE, port=7091)

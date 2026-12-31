"""Source document management upload functionality."""

import hashlib
import hmac
import json
import os
import posixpath
import re
import tempfile
import time
import uuid
import zipfile
from contextlib import ExitStack, contextmanager
from typing import Any, Callable, Container, Iterator, NamedTuple, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from flask import Response, current_app, jsonify, make_response, request
from flask_restx import fields, Namespace, Resource
from sqlalchemy import Connection
from sqlalchemy import text as sql_text

from docsgpt.api import api
from docsgpt.api.audit import record_event
from docsgpt.api.user.folders.service import FolderError, ingest_folder
from docsgpt.api.user.idempotency import _synthesize_guard_key
from docsgpt.api.user.sources import duplicates
from docsgpt.api.user.tasks import ingest, ingest_connector_task, ingest_remote
from docsgpt.api.user.resource_access import AccessDenied, workspace_mismatch_refusal, workspace_mismatches
from docsgpt.api.user.task_owners import TaskOwnersUnavailable, get_task_owner
from docsgpt.api.user.sources.access import (
    SOURCE_BUSY, SYNC_FREQUENCIES, denied_response, edit_lock, load_source, store_refusal,
)
from docsgpt.api.user.sources import sync_manifest
from docsgpt.api.user.utils import error_response
from docsgpt.core.settings import settings
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.source_ids import derive_source_id as _derive_source_id
from docsgpt.parser.connectors.connector_creator import ConnectorCreator
from docsgpt.parser.connectors.preflight import preflight_selection
from docsgpt.parser.file.constants import SUPPORTED_SOURCE_EXTENSIONS
from docsgpt.parser.incremental import structure_files, structure_from_files
from docsgpt.parser.ingest_limits import IngestTooLarge, refusal_body
from docsgpt.parser.remote.base import normalize_page_url
from docsgpt.parser.remote.github_loader import GitHubLoader
from docsgpt.parser.remote.website_loader import parse_website_config
from docsgpt.security.zip_archive import (
    extract_zip_safely,
    safe_zip_error_message,
    ZipExtractionBudget,
    ZipExtractionError,
    ZipExtractionLimits,
)
from docsgpt.storage.db.repositories.connector_sessions import (
    ConnectorSessionsRepository,
)
from docsgpt.storage.db.repositories.idempotency import IdempotencyRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db import source_defaults, source_store
from docsgpt.storage.db.source_config import SourceConfig, validation_message
from docsgpt.storage.db.source_record import SourceOperationalState
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.storage.storage_creator import StorageCreator
from docsgpt.stt.upload_limits import (
    AudioFileTooLargeError,
    build_stt_file_size_limit_message,
    enforce_audio_file_size_limit,
    is_audio_filename,
)
from docsgpt.upload_limits import (
    copy_upload_to_path,
    read_upload_limited,
    upload_limit_message,
    UploadTooLargeError,
)
from docsgpt.utils import check_required_fields, safe_filename
from docsgpt.vectorstore.index_lock import SourceBusy
from docsgpt.workspaces.context import (
    PERSONAL,
    Workspace,
    WorkspaceError,
    current_workspace,
    parse_workspace_ref,
    require_workspace_role,
)


sources_upload_ns = Namespace(
    "sources", description="Source document management operations", path="/api"
)


_IDEMPOTENCY_KEY_MAX_LEN = 256

#: Error code of a source that would read through a person's own connected account, asked for in a team
#: workspace: a team's source reads only through a connection the team itself holds.
CODE_CONNECTOR_PERSONAL_ONLY = "connector_personal_only"


def connector_personal_only() -> Response:
    """The 403 for a source in a team workspace that would read through a personal connection."""
    message = (
        "A team's source can only read through an account connected for the team. Connect it for the team, "
        "or add the source in your Personal workspace."
    )
    return make_response(
        jsonify({"success": False, "error": CODE_CONNECTOR_PERSONAL_ONLY, "code": CODE_CONNECTOR_PERSONAL_ONLY,
                 "message": message}),
        403,
    )


def connection_paused(err: Any) -> Response:
    """The 409 for a team's account that can't be used now, saying why.

    Args:
        err: The ``ConnectionUnavailable`` (``status="paused"``) that refused it.

    Returns:
        ``{success: false, error: "connection_paused", code, message, paused_for, connection_id}``.
    """
    from docsgpt.connectors.team import CONNECTION_PAUSED

    return make_response(
        jsonify({
            "success": False, "error": CONNECTION_PAUSED, "code": CONNECTION_PAUSED, "message": str(err),
            "paused_for": getattr(err, "paused_for", None), "connection_id": getattr(err, "connection_id", None),
        }),
        409,
    )


def team_connection_for_new_source(
    conn: Connection, user: str, owner: str, connection_id: Any, connector_key: str,
) -> tuple[Optional[dict], Optional[Response]]:
    """The team's connection a new team source will read through, when ``user`` may build one from it.

    Only the person who connected the team's account (while an Admin) picks
    what it shares, so only they create sources from it. Any other connection,
    a person's own included, is refused as before.

    Args:
        conn: Open connection.
        user: The caller.
        owner: The team's principal (the new source's owner).
        connection_id: The connection the request names.
        connector_key: The kind of source asked for (``google_drive``, ``s3``, ...).

    Returns:
        ``(row, None)``, or ``(None, refusal)``: 403 ``connector_personal_only`` for a connection that isn't
        this team's; the ``resolve_request_connection(..., action="pick")`` refusal (403 ``connection_picker_owner_only`` or
        ``connection_admin_required``); 401 for a connection of another service; 409 ``connection_paused``.
    """
    from docsgpt.connectors import catalog, service
    from docsgpt.connectors.team import ConnectionDenied

    row = None
    if connection_id and looks_like_uuid(str(connection_id)):
        try:
            row = service.resolve_request_connection(user, None, {"connection_id": str(connection_id)}, action="pick")
        except ConnectionDenied as err:
            return None, err.response()
    if row is None or str(row.get("user_id")) != str(owner):
        # None of the caller's teams', or a person's own (theirs, or another team's).
        return None, connector_personal_only()
    if catalog.connector_key_for_row(row) != connector_key:
        return None, make_response(jsonify({"success": False, "error": "Invalid or unauthorized connection"}), 401)
    try:
        service.ensure_account_usable(conn, row)
    except service.ConnectionUnavailable as err:
        return None, connection_paused(err)
    return row, None


def request_workspace(user: str, conn: Optional[Connection] = None) -> Workspace:
    """The workspace a list or create names, checked against the caller's membership.

    No header (and no ``workspace`` parameter) is Personal and reads nothing,
    so old clients, scripts and tests without a database keep working.

    Args:
        user: The caller.
        conn: An open connection; one is opened when a team is named and none is given.

    Returns:
        Workspace: Personal, or the named team with the caller's role.

    Raises:
        WorkspaceError: 404 ``workspace_not_found`` for a team the caller isn't in.
    """
    if parse_workspace_ref() is None:
        return Workspace(kind=PERSONAL, team_id=None, owner_id=user, role="owner")
    if conn is not None:
        return current_workspace(conn)
    with db_readonly() as own:
        return current_workspace(own)


def creation_workspace(user: str) -> tuple[Optional[Workspace], Optional[Response]]:
    """Where a new source goes: Personal, or a team where the caller is an Editor or above.

    Args:
        user: The caller.

    Returns:
        tuple: ``(workspace, None)``, or ``(None, refusal)``: 404 ``workspace_not_found``,
        403 ``workspace_role_required``.
    """
    try:
        workspace = request_workspace(user)
        require_workspace_role(workspace, "editor")
    except WorkspaceError as err:
        return None, err.response()
    return workspace, None


def owner_task_kwargs(owner: str, user: str) -> dict:
    """``{"actor_id": user}`` when a task runs as an owner other than the caller (a team's source), else ``{}``.

    Left out otherwise so a personal task's call shape is unchanged.
    """
    return {"actor_id": user} if owner != user else {}


def _website_config_error(err: ValueError) -> Response:
    """The 400 for a Website config ``parse_website_config`` refused, with a ``code`` the UI words.

    The parser's typed error carries its ``code`` and ``details`` (the limit
    passed, say); any other ``ValueError`` is ``invalid_config``.

    Args:
        err: The parser's error.

    Returns:
        Response: ``{"success": false, "error", "code", ...details}``.
    """
    details = getattr(err, "details", None) or {}
    details = {k: v for k, v in details.items() if k not in ("message", "status", "code", "success", "error")}
    return error_response(str(err), code=getattr(err, "code", None) or "invalid_config", **details)


def github_repository_for_import(repo_url: Any) -> str | Response:
    """Require a repository root when adding a GitHub source.

    Args:
        repo_url: The ``repo_url`` the request sent.

    Returns:
        The normalized repository name or a 400 response. For a path
        inside a repository the response includes the root to paste.
    """
    repo = GitHubLoader.normalize_repo(repo_url, for_import=True) if isinstance(repo_url, str) else ""
    if not repo:
        return error_response(
            "Enter a GitHub repository URL such as https://github.com/owner/repo.", code="invalid_config",
        )
    if not GitHubLoader.names_branch_or_path(repo_url):
        return repo
    return error_response(
        "Only whole repositories can be added. DocsGPT reads the default branch. "
        f"Paste https://github.com/{repo} instead.",
        code="github_branch_or_folder",
        repo=repo,
    )


def _github_form_refusal(raw_data: Any) -> Optional[Response]:
    """Check the repository address in a GitHub form's ``data`` field.

    Unreadable data is left to the route's usual parse, which answers it.

    Args:
        raw_data: The form's ``data`` field, a JSON object holding ``repo_url``.

    Returns:
        The refusal from ``github_repository_for_import``, or None.
    """
    try:
        config = json.loads(raw_data)
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(config, dict):
        return None
    result = github_repository_for_import(config.get("repo_url"))
    return result if isinstance(result, Response) else None


def _read_idempotency_key():
    """Return (key, error_response). Empty header → (None, None); oversized → (None, 400)."""
    key = request.headers.get("Idempotency-Key")
    if not key:
        return None, None
    if len(key) > _IDEMPOTENCY_KEY_MAX_LEN:
        return None, make_response(
            jsonify(
                {
                    "success": False,
                    "message": (
                        f"Idempotency-Key exceeds maximum length of "
                        f"{_IDEMPOTENCY_KEY_MAX_LEN} characters"
                    ),
                }
            ),
            400,
        )
    return key, None


def _scoped_idempotency_key(idempotency_key, scope):
    """``{scope}:{key}`` so different users can't collide on the same key."""
    if not idempotency_key or not scope:
        return None
    return f"{scope}:{idempotency_key}"


def reingest_idempotency_key(owner: str, source_id: str, client_key: Optional[str] = None) -> str:
    """The guard key for one reingest dispatch.

    A reingest's ``source_id`` is the same every time, so a key derived from
    it alone would make ``with_idempotency`` replay the last completed run
    for 24h instead of reading the source's new state. A client's
    ``Idempotency-Key`` still collapses its own repeats; without one each
    request gets a fresh key, and the source's index lock keeps runs apart.

    Args:
        owner: The source owner the task runs as.
        source_id: The source being reingested.
        client_key: The request's ``Idempotency-Key`` header, if any.

    Returns:
        ``reingest-source:{owner}:{source_id}:{client key or a fresh uuid}``.
    """
    return f"reingest-source:{owner}:{source_id}:{client_key or uuid.uuid4().hex}"


def _with_connector_retriever(form) -> Any:
    """The request's ``config``, with a connector upload's ``data.retriever`` in it when the config names none.

    A connector upload sends its retriever in ``data``; the worker used to store
    it in a column of its own, and ``config.retrieval.retriever`` is the only
    record now. A retriever the config names wins; a blank one names none.
    Validation then refuses a name no retriever is registered under.

    Args:
        form: The request form.

    Returns:
        The ``config`` to parse: as sent, or a dict with the retriever added.
    """
    raw = form.get("config")
    if form.get("source") not in ConnectorCreator.get_supported_connectors():
        return raw
    try:
        retriever = json.loads(form.get("data") or "{}").get("retriever")
        config = (json.loads(raw) if isinstance(raw, str) else raw) if raw else {}
    except (ValueError, AttributeError):
        return raw  # reported by the steps that read them
    if not isinstance(retriever, str) or not retriever.strip() or not isinstance(config, dict):
        return raw
    retrieval = config.get("retrieval")
    if retrieval is None:
        retrieval = {}
    elif not isinstance(retrieval, dict):
        return raw  # validation refuses it
    named = retrieval.get("retriever")
    if named is not None and not (isinstance(named, str) and not named.strip()):
        return raw
    return {**config, "retrieval": {**retrieval, "retriever": retriever.strip()}}


def _parse_source_config(raw):
    """Strict-validate an optional ``config`` JSON blob from the request.

    Returns ``(config_dict_or_None, error_response)``. Absent/empty → ``None``
    (worker uses classic defaults; the source's retrieval comes from the
    admin's defaults when it is created). A config's ``retrieval`` is overlaid
    on those defaults first. Invalid JSON or a config that fails
    ``SourceConfig`` validation → a 400 (strict-on-write, D7).

    Dedup note: ``config`` does NOT participate in the idempotency key, so a
    same-key retry with a different config is ignored — config is immutable for
    the dedup window (the first request's config wins). Changing chunking later
    requires an explicit re-ingest (D8).
    """
    if not raw:
        return None, None
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(parsed, dict):
            raise ValueError("config must be a JSON object")
    except Exception:
        return None, make_response(
            jsonify({"success": False, "message": "Invalid source config"}),
            400,
        )
    # A new source starts from the admin's default retrieval settings; the
    # fields this request sent win. Without a config the source gets them when
    # it is created (``/api/upload_index``).
    parsed = source_defaults.seed_new(parsed)
    try:
        # Validate strictly; normalize to a plain dict for the Celery payload.
        return SourceConfig.model_validate(parsed).model_dump(), None
    except Exception as err:
        return None, make_response(
            jsonify(
                {"success": False, "message": validation_message(err, "Invalid source config")}
            ),
            400,
        )


def _claim_task_or_get_cached(key, task_name):
    """Claim ``key`` for this request OR return the winner's cached payload.

    Pre-generates the celery task_id so a losing writer sees the same
    id immediately. Returns ``(task_id, cached_response)``; non-None
    cached means the caller should return without enqueuing. The
    cached payload mirrors the fresh-request response shape (including
    ``source_id``) so the frontend can correlate SSE ingest events to
    the cached upload task without an extra round-trip — but only when
    the cached row actually exists; the "deduplicated" sentinel
    deliberately omits ``source_id`` so the frontend doesn't bind to a
    phantom source.
    """
    predetermined_id = str(uuid.uuid4())
    with db_session() as conn:
        claimed = IdempotencyRepository(conn).claim_task(
            key=key, task_name=task_name, task_id=predetermined_id,
        )
    if claimed is not None:
        return claimed["task_id"], None
    with db_readonly() as conn:
        existing = IdempotencyRepository(conn).get_task(key)
    return None, _cached_task_payload(key, existing)


def _cached_task_payload(key: str, existing: Optional[dict]) -> dict:
    """The response a repeat of a taken request gets: the task its key already names.

    Args:
        key: The scoped idempotency key.
        existing: The key's ``task_dedup`` row, or None when it vanished.

    Returns:
        dict: ``{"success": true, "task_id", "source_id"}``, or the "deduplicated"
        sentinel without ``source_id`` when there is no row.
    """
    cached_id = existing.get("task_id") if existing else None
    payload: dict = {
        "success": True,
        "task_id": cached_id or "deduplicated",
    }
    # Only surface ``source_id`` when there's a real winner whose worker
    # is publishing SSE events tagged with that id. The "deduplicated"
    # branch means the lock row vanished — we have nothing to correlate.
    if cached_id is not None:
        payload["source_id"] = str(_derive_source_id(key))
    return payload


def _replay_of_taken_key(key: Optional[str]) -> Optional[dict]:
    """The cached response for a key that names a task a claim would not replace.

    A failed task's key is claimed anew by the next request, so it has no
    replay; neither has a missing or expired one.

    Args:
        key: The request's scoped idempotency key, or ``None`` when it sent none.

    Returns:
        Optional[dict]: The payload ``_claim_task_or_get_cached`` would answer, or None.
    """
    if not key:
        return None
    with db_readonly() as conn:
        existing = IdempotencyRepository(conn).get_task(key)
    if existing is None or existing.get("status") == "failed":
        return None
    return _cached_task_payload(key, existing)


def _release_claim(key):
    """Drop a pending claim so a client retry can re-claim it."""
    try:
        with db_session() as conn:
            conn.execute(
                sql_text(
                    "DELETE FROM task_dedup WHERE idempotency_key = :k "
                    "AND status = 'pending'"
                ),
                {"k": key},
            )
    except Exception:
        current_app.logger.exception(
            "Failed to release task_dedup claim for key=%s", key,
        )

# Config fields that hold credentials. A source's identity never depends on
# them, so its duplicate-submit key holds no digest of a secret.
_CREDENTIAL_FIELD = re.compile(
    r"password|passwd|secret|token|api_?key|credential|auth|session|(^|[_-])key($|[_-])", re.IGNORECASE,
)


def _without_url_credentials(value: str) -> str:
    """``value`` with a URL's user info and credential-named query parameters dropped."""
    try:
        parts = urlsplit(value)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return value
    if not parts.scheme or not host:
        return value
    netloc = f"{host}:{port}" if port else host
    query = urlencode(
        [(name, item) for name, item in parse_qsl(parts.query, keep_blank_values=True)
         if not _CREDENTIAL_FIELD.search(name)]
    )
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


def _without_credentials(value):
    """``value`` with every credential-named field, URL user info and token parameter dropped, recursively.

    Addresses in it are normalised as :func:`_normalized_address` does.
    """
    if isinstance(value, dict):
        return {
            str(key): _without_credentials(item) for key, item in value.items()
            if not _CREDENTIAL_FIELD.search(str(key))
        }
    if isinstance(value, (list, tuple)):
        return [_without_credentials(item) for item in value]
    if isinstance(value, str):
        return _normalized_address(value)
    return value


def _normalized_address(value: str) -> str:
    """A remote address as compared for duplicates: case-folded host, no fragment, sorted query, no trailing slash."""
    value = _without_url_credentials(value.strip())
    try:
        parts = urlsplit(normalize_page_url(value))
    except ValueError:
        return value
    if not parts.netloc:
        return value
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), parts.query, ""))


def _remote_source_identity(loader: str, source_data, connection_id: Optional[str]) -> Optional[str]:
    """What names a remote source for duplicate submits, with no credential in it.

    Args:
        loader: The remote loader (``github``, ``crawler``, ``website``, ...).
        source_data: What the loader is given: an address, or a config dict.
        connection_id: The connection whose credentials it reads, if any;
            it stands for those credentials.

    Returns:
        The loader, the connection id and the address, one per line; ``None`` when there is no address.
    """
    if isinstance(source_data, str):
        address = (GitHubLoader.normalize_repo(source_data).lower() if loader == "github" else "")
        address = address or _normalized_address(source_data)
    elif isinstance(source_data, (dict, list)):
        address = json.dumps(_without_credentials(source_data), sort_keys=True, default=str)
    else:
        return None
    if not address:
        return None
    return f"{loader}\n{connection_id or ''}\n{address}"


def _remote_in_flight_key(user: str, loader: str, source_data, connection_id: Optional[str]) -> Optional[str]:
    """The marker key naming ``user``'s remote source, or ``None`` when there is no address to compare.

    The identity is keyed with ``JWT_SECRET_KEY`` when there is one, so the
    stored key can't be matched against guessed addresses offline.

    Args:
        user: The submitting user.
        loader: The remote loader.
        source_data: What the loader is given.
        connection_id: The connection whose credentials it reads, if any.

    Returns:
        ``{user}:ingest-in-flight:{digest}``, or ``None``.
    """
    return _in_flight_key(user, _remote_source_identity(loader, source_data, connection_id))


def _in_flight_key(user: str, identity: Optional[str]) -> Optional[str]:
    """The marker key of ``user``'s ingest of the source ``identity`` names; ``None`` without an identity."""
    if identity is None:
        return None
    secret = settings.JWT_SECRET_KEY
    if isinstance(secret, str) and secret:
        digest = hmac.new(secret.encode("utf-8"), identity.encode("utf-8"), hashlib.sha256).hexdigest()
    else:
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return f"{user}:ingest-in-flight:{digest}"


def join_in_flight_selection(
    owner: str,
    identity: Optional[str],
    task_name: str,
    claimed_key: Optional[str],
    task_id: Optional[str],
    source_id: str,
) -> tuple[Optional[str], Optional[str], Optional[dict]]:
    """Make this the one ingest in flight of a selection, or find the one that already is.

    A new source's row exists only when its first ingest ends, hours later
    for a big folder: until then a second request for the same selection
    would start a second ingest of it. The first is found through its
    ``task_dedup`` row instead (``_join_in_flight_ingest``).

    Args:
        owner: The new source's owner.
        identity: ``duplicates.selection_identity`` of what it reads; ``None`` joins nothing.
        task_name: The ingest task, for the guard key of a request without an idempotency key.
        claimed_key: The ``task_dedup`` key the request holds a claim on, if it sent a key.
        task_id: The Celery task id that claim was made with.
        source_id: The id the new source was given.

    Returns:
        ``(claimed_key, task_id, joined)``: the key and task id the ingest
        must be queued under (made here for a request without a key), and
        ``{"task_id", "source_id"}`` of the ingest already in flight, when
        there is one: the caller then releases its claim and queues nothing.
    """
    marker = _in_flight_key(owner, identity)
    if marker is None:
        return claimed_key, task_id, None
    joined = None
    try:
        if claimed_key is None:
            # Keyless: claim the guard key the worker makes from source_id, so
            # the ingest counts as in flight while it is queued.
            claimed_key = _synthesize_guard_key(task_name, {"source_id": source_id})
            task_id = str(uuid.uuid4())
            with db_session() as conn:
                IdempotencyRepository(conn).claim_task(key=claimed_key, task_name=task_name, task_id=task_id)
        joined = _join_in_flight_ingest(marker, claimed_key, task_id, source_id)
    except Exception:  # noqa: BLE001 - a guard: without it the ingest is queued as it always was
        current_app.logger.warning("Could not look for an ingest of the same selection in flight", exc_info=True)
    return claimed_key, task_id, joined


def source_copy(owner: str, source_type: str, selection: Any, connection_id: Any = None) -> Optional[Response]:
    """The 409 for a selection the owner already has a source of.

    Args:
        owner: The new source's owner: a person, or a team's principal.
        source_type: The loader the request names.
        selection: What the new source would read.
        connection_id: The connection it would read through, if any.

    Returns:
        The refusal naming the existing source (``duplicates.duplicate_response``);
        ``None`` for a selection that is new, and when the owner's sources
        could not be read: the check never fails a request itself.
    """
    existing = _existing_copy(owner, source_type, selection, connection_id)
    return duplicates.duplicate_response(existing) if existing else None


def _existing_copy(owner: str, source_type: str, selection: Any, connection_id: Any = None) -> Optional[dict]:
    """``{"id", "name", "type"}`` of the owner's source of this selection; None for none, or when unreadable."""
    try:
        with db_readonly() as conn:
            return duplicates.find_duplicate(conn, owner, source_type, selection, connection_id)
    except Exception:  # noqa: BLE001 - not this check's to report
        current_app.logger.warning("Could not look for a copy of the selection", exc_info=True)
        return None


def copy_after_claim(
    claimed_key: Optional[str], owner: str, source_type: str, selection: Any, connection_id: Any = None,
) -> Optional[dict]:
    """The source a selection became while this request was checked, with the request's claim released.

    The copy check runs before the listing and the claim. A first ingest of
    the same selection that ends in between leaves no source to find then
    and no ingest to join after. Asked once this request holds the
    selection's in-flight marker, it closes that gap: a first ingest still
    running would have been joined, and one that ended has its source row
    written before its claim was released.

    Args:
        claimed_key: The ``task_dedup`` key this request holds, released when a source is found.
        owner: The new source's owner.
        source_type: The loader the request names.
        selection: What the new source would read.
        connection_id: The connection it would read through, if any.

    Returns:
        ``{"id", "name", "type"}`` of that source, or None to queue the ingest.
    """
    existing = _existing_copy(owner, source_type, selection, connection_id)
    if existing is not None and claimed_key:
        _release_claim(claimed_key)
    return existing


def _join_in_flight_ingest(marker_key: str, task_key: str, task_id: str, source_id: str) -> Optional[dict]:
    """Mark this ingest as its source's one in flight, or return the one already in flight.

    Args:
        marker_key: From :func:`_remote_in_flight_key`.
        task_key: The ``task_dedup`` key the new ingest runs under (claimed).
        task_id: Its predetermined Celery task id.
        source_id: Its source id.

    Returns:
        ``{"task_id", "source_id"}`` of the ingest already in flight, or
        ``None`` when the new one should be queued.
    """
    # Twice: the marked ingest can end between the claim and the read.
    for _ in range(2):
        with db_session() as conn:
            marked = IdempotencyRepository(conn).claim_in_flight_ingest(
                marker_key, task_key=task_key, task_id=task_id, source_id=source_id,
            )
        if marked is not None:
            return None
        with db_readonly() as conn:
            existing = IdempotencyRepository(conn).in_flight_ingest(marker_key)
        if existing is not None:
            return {"task_id": existing["task_id"], "source_id": existing["source_id"]}
    return None


def _enforce_audio_path_size_limit(file_path: str, filename: str) -> None:
    if not is_audio_filename(filename):
        return
    enforce_audio_file_size_limit(os.path.getsize(file_path))


def _safe_relative_upload_path(filename: str, folder_names: dict[str, str]) -> str:
    """Return the safe storage path of an uploaded file, keeping its folders.

    A folder upload sends each file with its path inside the folder
    (``docs/guide/a.md``). Keeping it gives the source the same tree a ZIP of
    that folder would. Backslashes count as separators, and empty, ``.`` and
    ``..`` parts are dropped, so the path can never leave the source
    directory. Every part is made safe by ``_safe_part``.

    Args:
        filename: The name the client sent, possibly with folders in it.
        folder_names: Safe path already chosen for each folder path in this
            upload; new folders are added as they appear. Two folders whose names clean up to
            the same name (``my docs`` and ``my_docs``) get different safe
            paths, so their files never mix.

    Returns:
        The ``/``-joined relative path, or a single name for a plain file.
    """
    parts = [
        part
        for part in filename.replace("\\", "/").split("/")
        if part not in ("", ".", "..")
    ] or [""]
    safe_folder = ""
    for depth, part in enumerate(parts[:-1], start=1):
        folder = "/".join(parts[:depth])
        if folder not in folder_names:
            folder_names[folder] = _unique_upload_path(
                posixpath.join(safe_folder, _safe_part(part)),
                folder_names.values(),
            )
        safe_folder = folder_names[folder]
    return posixpath.join(safe_folder, _safe_part(parts[-1]))


def _safe_part(part: str) -> str:
    """One folder or file name made safe for storage.

    A part ``safe_filename`` cannot keep (one written only in non-Latin
    letters) is named after its hash rather than at random, so the same
    upload lands at the same paths every time and a sync does not embed such
    files again. An empty part has nothing to hash and gets a random name.
    """
    return sync_manifest.stable_name(part) if part else safe_filename(part)


def _unique_upload_path(path: str, taken: Container[str]) -> str:
    """Return ``path``, or ``name_2.ext`` (``_3``, ...) if it is already taken.

    Used so two uploaded files, or two folders, never end up at the same
    place in the source.
    """
    if path not in taken:
        return path
    stem, ext = posixpath.splitext(path)
    count = 2
    while f"{stem}_{count}{ext}" in taken:
        count += 1
    return f"{stem}_{count}{ext}"


def _file_name_map_of(source: dict) -> dict:
    """The source's ``file_name_map`` as a dict, whatever shape it was stored in."""
    file_name_map = source.get("file_name_map") or {}
    if isinstance(file_name_map, str):
        try:
            file_name_map = json.loads(file_name_map)
        except Exception:
            file_name_map = {}
    return file_name_map if isinstance(file_name_map, dict) else {}


# Numbered names tried for one file before an add gives up, when each one
# turns out to be stored although the lookup said it was free.
_NUMBERED_WRITE_ATTEMPTS = 20

# A numbered name is kept within this many bytes, or within the length of the
# name it numbers when that is longer: a cleaned name that could be stored
# still can once it takes a suffix, and the margin is left for what storage
# adds to it, such as LocalStorage's temporary name.
_NUMBERED_NAME_MAX_BYTES = 200


def _numbered_name(stem: str, count: int, ext: str, limit: int) -> str:
    """``{stem}_{count}{ext}``, its stem cut so the name fits in ``limit`` bytes."""
    suffix = f"_{count}{ext}"
    room = max(limit - len(suffix.encode()), 1)
    stem = stem.encode()[:room].decode(errors="ignore") or stem[:1]
    return f"{stem}{suffix}"


class _StoredName(NamedTuple):
    """The name an added file is stored under."""

    name: str
    # Numbered because the cleaned name was in use, and free only by what the
    # lookups said: it is written only where nothing is stored yet.
    numbered: bool


def _pick_stored_names(
    files: list[tuple[str, str]],
    file_name_map: dict,
    parent_dir: str,
    exists: Callable[[str], bool],
    taken: Container[str] = (),
) -> list[_StoredName]:
    """Choose the stored name of each file added in one request.

    ``safe_filename`` drops non-ASCII letters, so ``تقرير 2024.pdf`` and
    ``فاتورة 2024.pdf`` both clean up to ``2024.pdf``. The name an original
    file already has in the source is reused, so adding it again replaces it.
    A different original file that cleans up to a name in use takes the next
    free ``_2``, ``_3``, ... suffix, which is neither taken in this request,
    nor mapped to another file, nor stored. A numbered name is no longer than
    the cleaned name, or ``_NUMBERED_NAME_MAX_BYTES``, whichever is longer.

    Args:
        files: ``(cleaned name, original name)`` of each added file, in order.
        file_name_map: The source's map from relative path to original name.
        parent_dir: The folder the files are added to, ``""`` for the root.
        exists: Whether a name is already stored in that folder. Asked once
            per name. A name it calls free is written only if still free.
        taken: Names already given to other files of this request.

    Returns:
        The stored name of each file, in the order given.
    """
    # As storage resolves it: ``docs/`` and ``./docs`` are the folder ``docs``,
    # for the folder and for the keys written under either spelling.
    folder = sync_manifest.normalize_path(parent_dir)
    held = {}
    for key, original in file_name_map.items():
        key_folder, _, key_name = sync_manifest.normalize_path(key).rpartition("/")
        if key_folder == folder:
            held[key_name] = original
    stored: dict[str, bool] = {}

    def is_stored(name: str) -> bool:
        # Many files cleaning up to one name would otherwise look up the
        # same _2, _3, ... in storage again for each file.
        if name not in stored:
            stored[name] = exists(name)
        return stored[name]

    claimed: set[str] = set(taken)
    names: list[_StoredName] = []
    for cleaned, original in files:
        stem, ext = posixpath.splitext(cleaned)
        limit = max(len(cleaned.encode()), _NUMBERED_NAME_MAX_BYTES)
        numbered = re.compile(rf".*_(\d+){re.escape(ext)}")

        def is_variant(held_name: str) -> bool:
            if held_name == cleaned:
                return True
            match = numbered.fullmatch(held_name)
            if not match:
                return False
            count = int(match.group(1))
            # Numbered with the whole stem too: names numbered before stems
            # were cut, and those the upload of a new source gives.
            return held_name in (
                f"{stem}_{count}{ext}",
                _numbered_name(stem, count, ext, limit),
            )

        name = next(
            (
                held_name
                for held_name, held_original in held.items()
                if held_original == original
                and held_name not in claimed
                and is_variant(held_name)
            ),
            None,
        )
        is_numbered = False
        if name is None:
            name = cleaned
            if name in claimed or held.get(name, original) != original:
                is_numbered = True
                count = 2
                while (
                    (name := _numbered_name(stem, count, ext, limit)) in claimed
                    or name in held
                    or is_stored(name)
                ):
                    count += 1
        claimed.add(name)
        names.append(_StoredName(name, is_numbered))
    return names


def _unique_file_path(path: str, taken: set[str]) -> str:
    """Like ``_unique_upload_path``, for files that must also fit a folder tree.

    A file cannot share a place with a folder, so ``docs`` clashes with an
    already staged ``docs/a.md`` and ``docs/a.md`` clashes with a staged file
    ``docs``. The part that clashes gets the ``_2`` (``_3``, ...) suffix, so
    ``docs/a.md`` next to a file ``docs`` is stored as ``docs_2/a.md``. Without
    this the local storage fails part way through writing the files.
    """
    parts = path.split("/")

    def clashes(candidate: str, is_leaf: bool) -> bool:
        if candidate in taken:
            return True
        return is_leaf and any(t.startswith(f"{candidate}/") for t in taken)

    for depth in range(1, len(parts) + 1):
        is_leaf = depth == len(parts)
        parent = parts[: depth - 1]
        if not clashes("/".join(parts[:depth]), is_leaf):
            continue
        stem, ext = posixpath.splitext(parts[depth - 1]) if is_leaf else (
            parts[depth - 1],
            "",
        )
        count = 2
        while clashes("/".join([*parent, f"{stem}_{count}{ext}"]), is_leaf):
            count += 1
        parts[depth - 1] = f"{stem}_{count}{ext}"
    return "/".join(parts)


def _source_archive_limits() -> ZipExtractionLimits:
    """Return configured limits shared by all archives in one upload."""
    return ZipExtractionLimits(
        max_uncompressed_bytes=settings.UPLOAD_MAX_ARCHIVE_BYTES,
        max_files=settings.UPLOAD_MAX_ARCHIVE_FILES,
        max_compression_ratio=settings.UPLOAD_MAX_ARCHIVE_RATIO,
        max_member_bytes=settings.UPLOAD_MAX_FILE_BYTES,
        max_depth=settings.UPLOAD_MAX_ARCHIVE_DEPTH,
    )


# ZIP-based document formats: parsed as documents, never unpacked as archives.
_OFFICE_SUFFIXES = (
    ".docx",
    ".docm",
    ".xlsx",
    ".xlsm",
    ".xlsb",
    ".pptx",
    ".pptm",
    ".ppsx",
    ".ppsm",
    ".odt",
    ".ods",
    ".odp",
    ".epub",
)


class _UploadStager:
    """Validate and stage uploaded files in a temporary directory before any storage write.

    A file keeps the folder path it was sent with (a folder upload); a ZIP is
    unpacked where it sat, keeping its folders. All ZIPs of one request share
    one expansion budget. Two files that would land on one path are kept apart
    (``name_2.ext``). Nothing reaches storage until every file has passed, so a
    later oversized file or unsafe archive leaves no partial change behind.

    Attributes:
        pending: ``(local path, path relative to the source)`` for each staged file.
        client_paths: The path each staged file was sent under (a ZIP member's path
            inside its archive, under the archive's folder), by its relative path.
        file_name_map: The name each loose file was sent with, by its relative path.
        current_name: The file being staged, for an error message.
    """

    def __init__(self, temp_dir: str) -> None:
        self.temp_dir = temp_dir
        self.pending: list[tuple[str, str]] = []
        self.client_paths: dict[str, str] = {}
        self.file_name_map: dict[str, str] = {}
        self.current_name = "uploaded archive"

    def stage(self, files) -> None:
        """Stage ``files`` (werkzeug ``FileStorage`` objects).

        Raises:
            UploadTooLargeError: A file is over ``UPLOAD_MAX_FILE_BYTES``.
            AudioFileTooLargeError: An audio file is over the transcription limit.
            ZipExtractionError: An archive failed the safety checks.
        """
        archive_budget = ZipExtractionBudget()
        archive_limits = _source_archive_limits()
        folder_names: dict[str, str] = {}
        # Paths (relative to the source) already given to a staged file. A
        # loose file and a ZIP member, or two names that clean up the same,
        # would otherwise overwrite each other.
        claimed_paths: set[str] = set()

        for index, file in enumerate(files):
            # A folder upload names each file by its path inside the folder;
            # keep that tree under the source, as a ZIP does.
            original_path = (file.filename or "").replace("\\", "/")
            original_filename = os.path.basename(original_path)
            safe_path = _safe_relative_upload_path(original_path, folder_names)
            safe_file = posixpath.basename(safe_path)
            self.current_name = safe_zip_error_message(original_filename or safe_file, max_chars=200)

            upload_dir = os.path.join(self.temp_dir, str(index))
            os.makedirs(upload_dir, exist_ok=True)
            temp_file_path = os.path.join(upload_dir, safe_file)
            copy_upload_to_path(file, temp_file_path)
            _enforce_audio_path_size_limit(temp_file_path, safe_file)

            if zipfile.is_zipfile(temp_file_path) and not safe_file.lower().endswith(_OFFICE_SUFFIXES):
                extract_dir = os.path.join(upload_dir, "extracted")
                extract_zip_safely(temp_file_path, extract_dir, archive_limits, archive_budget)
                # A ZIP inside an uploaded folder unpacks where it sat.
                archive_dir = posixpath.dirname(safe_path)
                for root, _, extracted_files in os.walk(extract_dir):
                    for extracted_file in extracted_files:
                        local_path = os.path.join(root, extracted_file)
                        _enforce_audio_path_size_limit(local_path, extracted_file)
                        rel_path = _unique_file_path(
                            posixpath.join(
                                archive_dir,
                                os.path.relpath(local_path, extract_dir).replace(os.sep, "/"),
                            ),
                            claimed_paths,
                        )
                        claimed_paths.add(rel_path)
                        self.client_paths[rel_path] = sync_manifest.normalize_path(
                            posixpath.join(
                                posixpath.dirname(sync_manifest.normalize_path(original_path)),
                                os.path.relpath(local_path, extract_dir).replace(os.sep, "/"),
                            )
                        )
                        self.pending.append((local_path, rel_path))
            else:
                rel_path = _unique_file_path(safe_path, claimed_paths)
                claimed_paths.add(rel_path)
                self.client_paths[rel_path] = sync_manifest.normalize_path(original_path)
                if original_filename:
                    self.file_name_map[rel_path] = original_filename
                self.pending.append((temp_file_path, rel_path))


class SourceFilesBusy(Exception):
    """Another request is changing this source's files and did not finish in time."""


#: First key of the advisory lock that guards a source's stored files.
_FILES_LOCK_NAMESPACE = 0x73796E63
#: How long a request waits for another one changing the same source's files.
_FILES_LOCK_WAIT_SECONDS = 30.0
#: Largest manifest a sync may send.
_MANIFEST_MAX_BYTES = 16 * 1024 * 1024


@contextmanager
def _source_files_lock(source_id: str, wait_seconds: float = _FILES_LOCK_WAIT_SECONDS) -> Iterator[None]:
    """Hold one source's files lock for the block.

    Every request that changes a source's stored files runs inside it, so two
    of them never interleave their writes and the ``sync_manifest`` record
    always describes what one whole request left. It is a transaction-scoped
    Postgres advisory lock on a connection of its own: no row is locked, so
    the block reads and writes the source row in short transactions.

    Args:
        source_id: The source's UUID.
        wait_seconds: How long to wait for the lock.

    Raises:
        SourceFilesBusy: The lock was still held after ``wait_seconds``.
    """
    deadline = time.monotonic() + wait_seconds
    with ExitStack() as held:
        while True:
            # A waiter gives its connection back between tries: a queue of
            # them must not use up the pool the holder needs for its own
            # transactions.
            with ExitStack() as attempt:
                conn = attempt.enter_context(db_session())
                locked = conn.execute(
                    sql_text("SELECT pg_try_advisory_xact_lock(:namespace, hashtext(:key))"),
                    {"namespace": _FILES_LOCK_NAMESPACE, "key": str(source_id)},
                ).scalar()
                if locked:
                    # Keep this transaction, and with it the lock, for the block.
                    held.push(attempt.pop_all())
                    break
            if time.monotonic() >= deadline:
                raise SourceFilesBusy(str(source_id))
            time.sleep(0.25)
        yield


def _files_busy_response() -> Response:
    """The 409 for a source whose files another request is changing."""
    return make_response(
        jsonify(
            {
                "success": False,
                "code": "source_files_busy",
                "message": "Another change to this source's files is still running; try again shortly",
            }
        ),
        409,
    )


def _stored_files(storage, source_file_path: str) -> dict[str, str]:
    """The files under a source's folder: path relative to the source, to its storage path."""
    stored: dict[str, str] = {}
    for storage_path in storage.list_files(source_file_path):
        # Local storage on Windows lists with backslashes. Stored names
        # never contain one (staging splits on it), so it is always a
        # separator here.
        rel_path = posixpath.relpath(storage_path.replace("\\", "/"), source_file_path)
        # A store that lists by bare prefix can name another source's files
        # (``src`` matching ``src-2/...``): those are not this source's.
        if rel_path == ".." or rel_path.startswith("../") or storage_path.endswith("/"):
            continue
        stored[rel_path] = storage_path
    return stored


def _remove_empty_folders(storage, source_file_path: str, removed: list[str]) -> None:
    """Remove the folders a sync's deletions left empty.

    Local storage keeps a folder after its last file is gone, and a later
    file of that name could then never be written there. A store without
    real folders has none to remove.

    Args:
        storage: The file storage.
        source_file_path: The source's folder in storage.
        removed: The removed files, relative to the source.
    """
    folders = set()
    for rel_path in removed:
        parts = rel_path.split("/")[:-1]
        folders.update("/".join(parts[:depth]) for depth in range(1, len(parts) + 1))
    # Deepest first, so a folder emptied by removing its subfolder goes too.
    for folder in sorted(folders, key=lambda path: path.count("/"), reverse=True):
        full_path = f"{source_file_path}/{folder}"
        if storage.is_directory(full_path) and not storage.list_files(full_path):
            storage.remove_directory(full_path)


def _file_sha256(path: str) -> str:
    """The SHA-256 of a local file, as lowercase hex."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _allocate_stored_path(client_path: str, folder_names: dict[str, str], taken: set[str]) -> str:
    """A stored path for a file new to the source, clear of the ``taken`` ones."""
    return _unique_file_path(_safe_relative_upload_path(client_path, folder_names), taken)


def _note_files_changing(source_id: str, owner: str, written: Container[str] = (), done: bool = False) -> None:
    """Record that a source's stored files are about to change outside a sync.

    Moves the ``sync_manifest`` generation, so the index counts as stale until
    a reingest reads the new files, and drops the hash of every stored path
    in ``written``, so the next sync uploads those again instead of trusting
    what it stored there before.

    Called again with ``done`` once the change is over. In between the record
    says ``writing``: a reingest that reads it then saw only part of the
    change and does not mark the index current, also when the request died
    before saying it was done.

    Args:
        source_id: The source's UUID.
        owner: The source's owner.
        written: Stored paths (relative to the source) about to be written.
        done: The change is over.
    """
    with db_session() as conn:
        repo = SourcesRepository(conn)
        row = repo.get_for_update(source_id, owner)
        if row is None:
            return
        # A source without a record gets an empty one: a new source's upload
        # record is written a moment after the source appears, and must not
        # then vouch for a file this change replaced (it is only written
        # where there is none).
        state = sync_manifest.load_state(row.get("sync_manifest"))
        repo.update(
            source_id, owner,
            {
                "sync_manifest": sync_manifest.state_touched(
                    state, written, sync_manifest.new_generation(), writing=not done,
                )
            },
        )


def _json_mapping(value: Any) -> dict:
    """A JSONB column (or its legacy JSON text) as a dict; anything else as ``{}``."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return dict(value) if isinstance(value, dict) else {}


def _forget_removed_files(source_id: str, owner: str, removed: set[str]) -> None:
    """Drop files from a paused source's list, and note their chunks for the store that still holds them.

    The rebuild refuses a listed file it can't find, so the list loses them.
    ``reingest_pending`` keeps their paths: if the previous store is restored
    instead, the next reingest there deletes their chunks. A confirmed
    rebuild clears the note.

    Args:
        source_id: The source's UUID.
        owner: The source's owner.
        removed: Stored paths, relative to the source.
    """
    with db_session() as conn:
        repo = SourcesRepository(conn)
        row = repo.get_for_update(source_id, owner)
        if row is None:
            return
        listed = structure_files(_json_mapping(row.get("directory_structure")))
        names = _json_mapping(row.get("file_name_map"))
        metadata = SourceOperationalState.parse(row.get("metadata")).as_dict()
        metadata["reingest_pending"] = sorted({*(metadata.get("reingest_pending") or []), *removed})
        repo.update(source_id, owner, {
            "directory_structure": structure_from_files(
                {path: entry for path, entry in listed.items() if path not in removed}
            ),
            "file_name_map": {path: name for path, name in names.items() if path not in removed},
            "metadata": metadata,
        })


def _remove_while_paused(source: dict, owner: str, operation: str) -> Response:
    """Remove files from an upload whose vector store changed, without touching either index.

    A file that can't be read stops every rebuild, so its editor must be
    able to remove it first. Only the stored files and their list change and
    nothing is queued: the confirmed rebuild reads both. Holding the index
    lock keeps this out of a rebuild that already took its copy of the files.

    Args:
        source: The source's row, with a ``file_path``.
        owner: The source's owner.
        operation: ``remove`` or ``remove_directory``.

    Returns:
        The response: the removed files and the store change that still waits
        for a rebuild. 409 ``last_files`` when no file would be left to rebuild from.
    """
    def refuse(message: str, status: int, **extra: Any) -> Response:
        return error_response(message, status, message=message, **extra)

    if operation == "remove":
        try:
            asked = json.loads(request.form.get("file_paths") or "")
        except ValueError:
            asked = None
        if not isinstance(asked, list) or not asked or not all(isinstance(path, str) for path in asked):
            return refuse("file_paths must be a JSON list of file paths", 400)
    else:
        asked = [request.form.get("directory_path") or ""]
    if any(path.startswith("/") or ".." in path or not sync_manifest.normalize_path(path) for path in asked):
        return refuse("Invalid path", 400)
    wanted = {sync_manifest.normalize_path(path) for path in asked}

    source_id, folder = str(source["id"]), source["file_path"]
    try:
        storage = StorageCreator.get_storage()
        with edit_lock(source_id), _source_files_lock(source_id):
            with db_readonly() as conn:
                current = SourcesRepository(conn).get(source_id, owner)
            if current is None:
                return refuse("Source not found", 404)
            change = source_store.mismatch(current)
            if change is None:
                # A rebuild finished while this waited: a retry is an ordinary removal.
                return refuse(SOURCE_BUSY, 409, code="source_busy")
            stored = _stored_files(storage, folder)
            # A listed file whose original is gone stops the rebuild too.
            known = stored.keys() | structure_files(_json_mapping(current.get("directory_structure"))).keys()
            if operation == "remove":
                removed = known & wanted
            else:
                removed = {path for path in known if any(path.startswith(f"{parent}/") for parent in wanted)}
                if not removed:
                    return refuse("Directory not found or is not a directory", 404)
            if removed and not stored.keys() - removed:
                return refuse(
                    "A rebuild needs at least one file. Keep a file, or delete the source.", 409, code="last_files",
                )
            if removed:
                _note_files_changing(source_id, owner)
                for path in sorted(removed & stored.keys()):
                    if not storage.delete_file(stored[path]):
                        # Still listed, so asking again removes the rest.
                        raise RuntimeError(f"Could not delete {stored[path]} from storage")
                _remove_empty_folders(storage, folder, sorted(removed))
                _forget_removed_files(source_id, owner, removed)
                _note_files_changing(source_id, owner, done=True)
    except SourceBusy:
        return refuse(SOURCE_BUSY, 409, code="source_busy")
    except SourceFilesBusy:
        return _files_busy_response()
    except Exception as err:
        current_app.logger.error(f"Error removing files of paused source {source_id}: {err}", exc_info=True)
        return refuse("Operation failed", 500)
    return make_response(
        jsonify({
            "success": True,
            "message": f"Removed {len(removed)} files. Rebuild the source to index the others.",
            "removed_files": sorted(removed),
            "source_id": source_id,
            "vector_store_mismatch": change,
        }),
        200,
    )


class _ManifestUpload:
    """The files of one manifest sync request, staged and checked.

    Each ``file`` part is named after the SHA-256 of its content rather than
    its path, so a path in any script, with quotes or with backslashes
    arrives intact (it travels in the manifest's JSON) and one upload serves
    every manifest file with that content.

    Attributes:
        entries: The manifest's files.
        local_paths: Staged file by content hash.
    """

    def __init__(self, temp_dir: str) -> None:
        self.temp_dir = temp_dir
        self.entries: list[sync_manifest.ManifestEntry] = []
        self.local_paths: dict[str, str] = {}

    def stage(self, raw_manifest: Any, files) -> None:
        """Read the manifest and stage ``files``.

        Raises:
            sync_manifest.ManifestError: A bad manifest, or a file that is
                not in it, repeats another, or does not match its hash.
            UploadTooLargeError: A file is over ``UPLOAD_MAX_FILE_BYTES``.
            AudioFileTooLargeError: An audio file is over the transcription limit.
        """
        self.entries = sync_manifest.parse_manifest(raw_manifest, settings.UPLOAD_MAX_ARCHIVE_FILES)
        paths_by_hash: dict[str, list[str]] = {}
        for entry in self.entries:
            paths_by_hash.setdefault(entry.sha256, []).append(entry.path)
        for index, file in enumerate(files):
            digest = (file.filename or "").strip().lower()
            if digest not in paths_by_hash:
                raise sync_manifest.ManifestError(
                    "Each uploaded file must be named after the sha256 of a manifest file"
                )
            if digest in self.local_paths:
                raise sync_manifest.ManifestError("A file was uploaded twice")
            local_path = os.path.join(self.temp_dir, str(index))
            copy_upload_to_path(file, local_path)
            if _file_sha256(local_path) != digest:
                raise sync_manifest.ManifestError(
                    "An uploaded file does not match its sha256; it may have changed while it was read"
                )
            for client_path in paths_by_hash[digest]:
                _enforce_audio_path_size_limit(local_path, posixpath.basename(client_path))
            self.local_paths[digest] = local_path

    @property
    def uploaded(self) -> set[str]:
        """The manifest paths this request brought content for."""
        return {entry.path for entry in self.entries if entry.sha256 in self.local_paths}


def _staged_records(stager: _UploadStager) -> tuple[dict[str, dict[str, Optional[str]]], dict[str, str]]:
    """What a staged upload stores, as ``sync_manifest`` file entries.

    Args:
        stager: The staged upload; its files must still be on disk.

    Returns:
        The entries by client path, and the staged file of each. A client
        path two staged files share (a loose file and a ZIP member) is kept
        for the first; the others are recorded under ``/<stored path>``, which
        no manifest can name.
    """
    records: dict[str, dict[str, Optional[str]]] = {}
    local_paths: dict[str, str] = {}
    for local_path, rel_path in stager.pending:
        client_path = stager.client_paths.get(rel_path) or f"/{rel_path}"
        if client_path in records:
            client_path = f"/{rel_path}"
        records[client_path] = {"path": rel_path, "sha256": _file_sha256(local_path)}
        local_paths[client_path] = local_path
    return records, local_paths


def _legacy_sync_plan(stager: _UploadStager, present: Container[str]) -> tuple[sync_manifest.SyncPlan, dict[str, str]]:
    """The plan of a sync whose upload is the whole file set.

    Args:
        stager: The staged upload.
        present: The stored paths the source's folder holds now.

    Returns:
        The plan, and the staged file of each of its client paths.
    """
    plan = sync_manifest.SyncPlan()
    plan.files, local_paths = _staged_records(stager)
    plan.writes = [(client_path, entry["path"]) for client_path, entry in plan.files.items()]
    synced = {rel_path for _, rel_path in stager.pending}
    plan.deletes = sorted(set(present) - synced)
    return plan, local_paths


def _apply_sync(
    *,
    storage,
    source_id: str,
    owner: str,
    source_file_path: str,
    make_plan,
    file_name_map,
) -> tuple[sync_manifest.SyncPlan, list[tuple[str, str]], bool]:
    """Run one sync request against a source's stored files.

    The order is what keeps the ``sync_manifest`` record true whatever
    interrupts the request: the record first forgets the hash of every path
    about to be written, then the files are stored, then their hashes are
    recorded, and only a request that leaves the source holding the whole
    file set removes the files it no longer has. The generation moves once
    more at the end, so a reingest that started while the files were changing
    cannot mark the index current.

    Args:
        storage: The file storage.
        source_id: The source's UUID.
        owner: The source's owner.
        source_file_path: The source's folder in storage.
        make_plan: ``(state, present) -> (plan, local file by client path)``.
        file_name_map: ``(plan) -> the source's new file_name_map``, used
            when the plan is complete.

    Returns:
        ``(plan, removed, reingest)``: ``removed`` pairs each removed stored
        path with the path it was sent under (the stored path again when
        that is not known); ``reingest`` is whether the index has to be
        brought up to date with the stored files.

    Raises:
        SourceFilesBusy: Another request held the source's files lock.
        LookupError: The source is gone.
    """
    generation = sync_manifest.new_generation()
    with _source_files_lock(source_id):
        with db_session() as conn:
            repo = SourcesRepository(conn)
            row = repo.get_for_update(source_id, owner)
            if row is None:
                raise LookupError(source_id)
            state = sync_manifest.load_state(row.get("sync_manifest"))
            present = _stored_files(storage, source_file_path)
            # The path each stored file was sent under, to name removed ones by.
            client_paths = {
                entry["path"]: client_path
                for client_path, entry in state["files"].items()
                if not client_path.startswith("/")
            }
            plan, local_paths = make_plan(state, present)
            changing = bool(plan.writes) or (plan.complete and bool(plan.deletes))
            if changing:
                repo.update(
                    source_id, owner,
                    {"sync_manifest": sync_manifest.state_before_writes(state, plan, generation)},
                )

        for client_path, stored_path in plan.writes:
            with open(local_paths[client_path], "rb") as staged_file:
                storage.save_file(staged_file, f"{source_file_path}/{stored_path}")

        with db_session() as conn:
            repo = SourcesRepository(conn)
            row = repo.get_for_update(source_id, owner)
            if row is None:
                raise LookupError(source_id)
            state = sync_manifest.load_state(row.get("sync_manifest"))
            fields: dict[str, Any] = {}
            if changing:
                state = sync_manifest.state_after_writes(state, plan, generation)
                fields["sync_manifest"] = state
            elif plan.complete and state["files"] != plan.files:
                # Nothing to store or remove, but the record still lists
                # paths an earlier, unfinished sync left: only the manifest's
                # files are the source's.
                state = {**state, "files": {path: dict(entry) for path, entry in plan.files.items()}}
                fields["sync_manifest"] = state
            if plan.complete:
                fields["file_name_map"] = file_name_map(plan)
            if fields:
                repo.update(source_id, owner, fields)

        removed: list[tuple[str, str]] = []
        if plan.complete:
            for rel_path in plan.deletes:
                # ``False`` is also what a store answers for a file already
                # gone; only a file that is still there was not removed.
                if storage.delete_file(present[rel_path]) is False and storage.file_exists(present[rel_path]):
                    raise OSError(f"Could not remove {present[rel_path]} from storage")
                removed.append((rel_path, client_paths.get(rel_path, rel_path)))
            _remove_empty_folders(storage, source_file_path, [rel_path for rel_path, _ in removed])
        if changing or state["writing"]:
            # Done; also on behalf of a request that died before saying so
            # (this one holds the lock, so nothing else is writing).
            _note_files_changing(source_id, owner, done=True)
    reingest = plan.complete and (changing or not sync_manifest.index_is_current(state))
    return plan, removed, reingest


def _requested_folder(
    user: str, raw: Any, owner: Optional[str] = None
) -> tuple[Optional[str], Optional[Response]]:
    """The source folder an ingest request asks to file its new source in.

    The folder must be in the new source's owner's tree: the caller's own in
    Personal, the team's in a team workspace.

    Args:
        user: The uploader.
        raw: The request's ``folder_id`` (empty for none).
        owner: The new source's owner (a team's principal); the uploader when None.

    Returns:
        tuple: ``(folder_id, None)``; ``(None, 400 workspace_mismatch)`` for a
        folder of another workspace on a team upload; ``(None, 404 folder_not_found)``
        when it isn't in the owner's tree.
    """
    if raw in (None, "", "null"):
        return None, None
    owner = owner or user
    try:
        with db_readonly() as conn:
            raw_id = str(raw).strip()
            if looks_like_uuid(raw_id):
                mismatched = workspace_mismatches(conn, owner, [("folder", raw_id)])
                if mismatched:
                    body, status = workspace_mismatch_refusal(conn, mismatched, user)
                    return None, make_response(jsonify(body), status)
            return ingest_folder(conn, owner, raw), None
    except FolderError as err:
        return None, err.response()


def _audit_source_created(
    *,
    source_id: str,
    user: Optional[str],
    name: Optional[str],
    source_type: str,
    task_id: Optional[str],
) -> None:
    """Record ``source.created`` for an accepted ingestion job.

    Audited at the request, not in the worker: enqueuing is the user's action.
    The ingest may still fail, which the source's own status records.

    Every path that mints a ``source_id`` and dispatches must call this --
    ``source.deleted`` is recorded for remote sources too, and a trail showing
    a deletion with no matching creation is worse than no trail.
    """
    try:
        with db_session() as conn:
            record_event(
                conn,
                "source.created",
                actor=user,
                source_id=source_id,
                name=name,
                type=source_type,
                task_id=task_id,
            )
    except Exception as err:
        current_app.logger.warning(
            "Could not audit source.created for %s: %s", source_id, err, exc_info=True
        )


@sources_upload_ns.route("/upload")
class UploadFile(Resource):
    @api.expect(
        api.model(
            "UploadModel",
            {
                "user": fields.String(required=True, description="User ID"),
                "name": fields.String(required=True, description="Job name"),
                "file": fields.Raw(required=True, description="File(s) to upload"),
                "folder_id": fields.String(
                    required=False, description="One of the caller's source folders to file the new source in",
                ),
            },
        )
    )
    @api.doc(
        description=(
            "Uploads a file to be vectorized and indexed. Honors an optional "
            "``Idempotency-Key`` header: a repeat request with the same key "
            "within 24h returns the original cached response without re-enqueuing."
        ),
    )
    def post(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        idempotency_key, key_error = _read_idempotency_key()
        if key_error is not None:
            return key_error
        source_config, config_error = _parse_source_config(
            request.form.get("config")
        )
        if config_error is not None:
            return config_error
        # In a team the source is the team's (its principal owns it) and the uploader is recorded as its creator.
        workspace, workspace_refusal = creation_workspace(user)
        if workspace_refusal is not None:
            return workspace_refusal
        owner = workspace.owner_id
        folder_id, folder_refusal = _requested_folder(user, request.form.get("folder_id"), owner)
        if folder_refusal is not None:
            return folder_refusal
        # User-scoped to avoid cross-user collisions; also feeds
        # ``_derive_source_id`` so uuid5 stays user-disjoint.
        scoped_key = _scoped_idempotency_key(idempotency_key, user)
        # Claim before enqueue; the loser returns the winner's task_id.
        predetermined_task_id = None
        if scoped_key:
            predetermined_task_id, cached = _claim_task_or_get_cached(
                scoped_key, "ingest",
            )
            if cached is not None:
                return make_response(jsonify(cached), 200)
        data = request.form
        files = request.files.getlist("file")
        required_fields = ["user", "name"]
        missing_fields = check_required_fields(data, required_fields)
        if missing_fields or not files or all(file.filename == "" for file in files):
            if scoped_key:
                _release_claim(scoped_key)
            return make_response(
                jsonify(
                    {
                        "status": "error",
                        "message": "Missing required fields or files",
                    }
                ),
                400,
            )
        job_name = request.form["name"]

        # Create safe versions for filesystem operations

        # Stored under the owner, like the rest of the owner's sources.
        safe_user = safe_filename(owner)
        safe_name = safe_filename(job_name)
        # Mint the source UUID up here so the HTTP response and the
        # worker's SSE envelopes share one id. With an idempotency
        # key we reuse the deterministic uuid5 (retried task lands on
        # the same source row); without a key we fall back to uuid4.
        # The worker is told to use this id verbatim — see
        # ``ingest_worker(source_id=...)``.
        source_uuid = _derive_source_id(scoped_key) if scoped_key else uuid.uuid4()
        # The whole id keeps sources of one name apart, also from the folders
        # older uploads named after the source alone: in one folder, each
        # would index, sync away and delete the other's files. The name is cut
        # so the folder's stays within a file system's 255 bytes.
        older_path = f"{settings.UPLOAD_FOLDER}/{safe_user}/{safe_name}"
        short_name = safe_name.encode()[:200].decode(errors="ignore")
        base_path = f"{settings.UPLOAD_FOLDER}/{safe_user}/{short_name}-{source_uuid.hex}"
        file_name_map = {}

        stager: Optional[_UploadStager] = None
        storage = None
        sent = False
        try:
            if scoped_key:
                # A repeat of the key after its claim lapsed lands on the same
                # source: one uploaded before folders had the id stays in its own.
                with db_readonly() as conn:
                    source = SourcesRepository(conn).get(str(source_uuid), owner)
                if source and source.get("file_path") == older_path:
                    base_path = older_path
            storage = StorageCreator.get_storage()

            # Stage and validate every file before the first storage write. A
            # later oversized file/archive cannot leave a partially accepted
            # source behind. All ZIPs in the request share one expansion budget.
            with tempfile.TemporaryDirectory() as temp_dir:
                stager = _UploadStager(temp_dir)
                stager.stage(files)
                file_name_map = stager.file_name_map
                # What the new source will hold, for the worker to record once
                # it has indexed these files: a sync of the same files then
                # uploads nothing.
                generation = sync_manifest.new_generation()
                stored_manifest = {
                    "version": sync_manifest.MANIFEST_VERSION,
                    "generation": generation,
                    "indexed_generation": generation,
                    "files": _staged_records(stager)[0],
                }
                for local_path, rel_path in stager.pending:
                    with open(local_path, "rb") as staged_file:
                        storage.save_file(staged_file, f"{base_path}/{rel_path}")
            ingest_kwargs = dict(
                args=(
                    settings.UPLOAD_FOLDER,
                    list(SUPPORTED_SOURCE_EXTENSIONS),
                    job_name,
                    owner,
                ),
                kwargs={
                    "file_path": base_path,
                    "filename": safe_name,
                    "file_name_map": file_name_map,
                    "sync_manifest": stored_manifest,
                    "config": source_config,
                    # Scoped so the worker dedup row matches the HTTP claim.
                    "idempotency_key": scoped_key or idempotency_key,
                    "source_id": str(source_uuid),
                    # Only when given, so the task's call shape is unchanged otherwise.
                    **({"folder_id": folder_id} if folder_id else {}),
                    **owner_task_kwargs(owner, user),
                },
            )
            if predetermined_task_id is not None:
                ingest_kwargs["task_id"] = predetermined_task_id
            sent = True
            task = ingest.apply_async(**ingest_kwargs)
        except AudioFileTooLargeError:
            if scoped_key:
                _release_claim(scoped_key)
            return make_response(
                jsonify(
                    {
                        "success": False,
                        "message": build_stt_file_size_limit_message(),
                    }
                ),
                413,
            )
        except (UploadTooLargeError, ZipExtractionError) as err:
            active_upload_name = stager.current_name if stager else "uploaded archive"
            if isinstance(err, ZipExtractionError):
                zip_error_detail = safe_zip_error_message(err)
                current_app.logger.warning(
                    "Rejected unsafe ZIP upload %s: %s",
                    active_upload_name,
                    zip_error_detail,
                )
            else:
                current_app.logger.warning(
                    "Rejected oversized upload %s", active_upload_name
                )
            if scoped_key:
                _release_claim(scoped_key)
            return make_response(
                jsonify(
                    {
                        "success": False,
                        "message": (
                            f"{active_upload_name}: "
                            "ZIP archive failed safety validation"
                            if isinstance(err, ZipExtractionError)
                            else upload_limit_message()
                        ),
                    }
                ),
                413,
            )
        except Exception as err:
            current_app.logger.error(f"Error uploading file: {err}", exc_info=True)
            if scoped_key:
                # A retry with the key stores into the same folder, which may
                # already be a source's: leave it.
                _release_claim(scoped_key)
            elif storage is not None and not sent:
                # No source will name this folder, and a retry gets another.
                # Once sent, the task may run even if queueing it raised.
                try:
                    storage.remove_directory(base_path)
                except Exception as cleanup_err:
                    current_app.logger.warning(f"Could not remove the failed upload {base_path}: {cleanup_err}")
            return make_response(jsonify({"success": False}), 400)
        # Predetermined id matches the dedup-claim row; loser GET sees same.
        response_task_id = predetermined_task_id or task.id
        _audit_source_created(
            source_id=str(source_uuid),
            user=user,
            name=job_name,
            source_type="local",
            task_id=response_task_id,
        )
        # ``source_uuid`` was minted above and passed to the worker as
        # ``source_id``; the worker uses it verbatim for every SSE event,
        # so the frontend can correlate inbound ``source.ingest.*`` to
        # this upload regardless of whether an idempotency key was set.
        response_payload: dict = {
            "success": True,
            "task_id": response_task_id,
            "source_id": str(source_uuid),
        }
        return make_response(jsonify(response_payload), 200)


def _remote_credentials(user, source, config, team_owner=None):
    """Split an S3 / Reddit request into loader config and the connection holding its keys.

    A request naming a ``connection_id`` uses that connection's stored keys.
    A request carrying keys (the form before connections) stores them on a
    connection, so they are entered once and never land in
    ``sources.remote_data``. When a multi-user install still runs on the
    public default encryption key, the keys stay with the source as before.

    ``team_owner`` (a team workspace's principal): only a connection the team
    holds may be named, by the person who connected it; pasted keys are
    refused, since they would be stored on the caller's own connection.

    Returns:
        ``(source_data, connection_id, error_response)``.
    """
    from docsgpt.connectors import catalog, service

    definition = catalog.get_definition(source)
    credential_keys = {f.key for f in definition.credential_fields}
    public = {k: v for k, v in config.items() if k not in credential_keys and k != "connection_id"}
    connection_id = config.get("connection_id")
    if team_owner:
        if any(config.get(k) not in (None, "") for k in credential_keys):
            return None, None, connector_personal_only()
        if not connection_id:
            return config, None, None
        with db_readonly() as conn:
            row, refusal = team_connection_for_new_source(conn, user, team_owner, connection_id, source)
        if refusal is not None:
            return None, None, refusal
        return public, str(row["id"]), None
    if connection_id:
        with db_readonly() as conn:
            row = ConnectorSessionsRepository(conn).get_for_user(str(connection_id), user)
        if row is None or catalog.connector_key_for_row(row) != source:
            return None, None, make_response(
                jsonify({"success": False, "error": "Invalid or unauthorized connection"}), 401,
            )
        return public, str(row["id"]), None
    provided = {k: config[k] for k in credential_keys if config.get(k) not in (None, "")}
    if not provided:
        return config, None, None
    try:
        with db_session() as conn:
            row, _ = service.create_api_key_connection(conn, user, definition, provided)
    except service.ConnectorDisabled as err:
        return None, None, make_response(jsonify({"success": False, "error": str(err)}), 403)
    except (service.EncryptionKeyNotConfigured, ValueError):
        return config, None, None
    return public, str(row["id"]), None


def task_claimed(key: Optional[str]) -> bool:
    """Whether an idempotency key already names a task: a repeat of a request that was taken.

    Args:
        key: The request's scoped idempotency key, or ``None`` when it sent none.
    """
    if not key:
        return False
    with db_readonly() as conn:
        return IdempotencyRepository(conn).get_task(key) is not None


def _new_source_connection(
    user: str, owner: str, workspace: Any, source: str, config: dict,
) -> tuple[Optional[dict], Optional[Response]]:
    """The connection a new connector source will read through.

    A team's source reads only through the team's own connection, a personal
    one never through a team's.

    Args:
        user: The caller.
        owner: The new source's owner (the caller, or the team's principal).
        workspace: The workspace the request creates in.
        source: The connector (``google_drive``...).
        config: The request's ``data``, naming a ``connection_id`` or a legacy ``session_token``.

    Returns:
        ``(row, None)``; ``(None, refusal)`` for a team connection the caller
        may not build from; ``(None, None)`` when the request names no
        connection of the owner's.
    """
    from docsgpt.connectors import service as connection_service

    if workspace.is_team:
        with db_readonly() as conn:
            return team_connection_for_new_source(conn, user, owner, config.get("connection_id"), source)
    row = connection_service.resolve_request_connection(user, source, config)
    if row is not None and str(row.get("user_id")) != owner:
        row = None
    return row, None


def _selection_ids(value: Any) -> list:
    """A request's ``file_ids`` or ``folder_ids`` as a list; a comma-separated string is split.

    Args:
        value: What the request sent; anything but a list or a string reads as none.
    """
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return value if isinstance(value, list) else []


def _oversized_connector_selection(user: str, owner: str, workspace: Any, data: Any) -> Optional[Response]:
    """Size the selection a request asks to ingest, before the request claims its idempotency key.

    Claimed first, the key would answer a duplicate request arriving while
    the selection is listed with a task that, after a refusal, never runs.
    Only a request the route would otherwise accept is listed: whatever else
    is wrong with it, the route says so itself.

    Args:
        user: The caller.
        owner: The new source's owner.
        workspace: The workspace the request creates in.
        data: The request's form.

    Returns:
        The 413 for a selection over a size cap, else ``None``.
    """
    try:
        config = json.loads(data["data"])
        if not isinstance(config, dict) or not (config.get("connection_id") or config.get("session_token")):
            return None
        connection, _ = _new_source_connection(user, owner, workspace, data["source"], config)
        if connection is None:
            return None
        preflight_selection(
            data["source"], str(connection["id"]),
            {
                "file_ids": _selection_ids(config.get("file_ids", [])),
                "folder_ids": _selection_ids(config.get("folder_ids", [])),
                "recursive": config.get("recursive", False),
            },
            owner,
        )
    except IngestTooLarge as too_large:
        return ingest_too_large_response(too_large)
    except Exception:  # noqa: BLE001 - not this check's to report
        return None
    return None


def _connector_selection(config: dict, source: str) -> dict:
    """A connector request's selection, as ``duplicates.selection_identity`` reads it."""
    return {
        "provider": source,
        "file_ids": _selection_ids(config.get("file_ids", [])),
        "folder_ids": _selection_ids(config.get("folder_ids", [])),
        "recursive": config.get("recursive", False),
    }


def _duplicate_connector_selection(user: str, owner: str, workspace: Any, data: Any) -> Optional[Response]:
    """The 409 for a connector selection the owner already has a source of, before anything is listed or claimed.

    As for the size check, only a request the route would otherwise accept
    is looked at: whatever else is wrong with it, the route says so itself.

    Args:
        user: The caller.
        owner: The new source's owner.
        workspace: The workspace the request creates in.
        data: The request's form.

    Returns:
        The 409 naming the existing source, else ``None``.
    """
    try:
        config = json.loads(data["data"])
        if not isinstance(config, dict) or not (config.get("connection_id") or config.get("session_token")):
            return None
        connection, _ = _new_source_connection(user, owner, workspace, data["source"], config)
        if connection is None:
            return None
        selection = _connector_selection(config, data["source"])
    except Exception:  # noqa: BLE001 - not this check's to report
        return None
    return source_copy(owner, data["source"], selection, str(connection["id"]))


def ingest_too_large_response(error: IngestTooLarge) -> Response:
    """The 413 a request gets when the selection it asks to ingest is over a size cap.

    Args:
        error: The cap it is over.

    Returns:
        ``{"success": false, "error", "code", "limit"}``, with the listing's
        ``estimate`` (``files``, ``bytes``, ``unknown_size_files``, ``tokens``)
        when the selection was refused on it.
    """
    return make_response(jsonify({"success": False, **refusal_body(error)}), 413)


@sources_upload_ns.route("/remote")
class UploadRemote(Resource):
    @api.expect(
        api.model(
            "RemoteUploadModel",
            {
                "user": fields.String(required=True, description="User ID"),
                "source": fields.String(
                    required=True, description="Source of the data"
                ),
                "name": fields.String(required=True, description="Job name"),
                "data": fields.String(
                    required=True,
                    description=(
                        "JSON loader config. For source=website: {entries: [{url, mode: page|site, max_pages, "
                        "path_prefix, include_subdomains, discovery: auto|sitemap|links, sitemap_url}], skip: "
                        "[url or https://host/path/*], keep_links, respect_robots}"
                    ),
                ),
                "repo_url": fields.String(description="GitHub repository URL"),
                "sync_frequency": fields.String(
                    description="How often to re-fetch: never (default), daily, weekly or monthly",
                ),
                "folder_id": fields.String(
                    description="One of the caller's source folders to file the new source in",
                ),
                "allow_duplicate": fields.Boolean(
                    description=(
                        "Add the source although the owner already has one of the same selection (409 "
                        "duplicate_source otherwise): two chunking configs of one folder, say"
                    ),
                ),
            },
        )
    )
    @api.doc(
        description=(
            "Uploads remote source for vectorization. Honors an optional "
            "``Idempotency-Key`` header: a repeat request with the same key "
            "within 24h returns the original cached response without re-enqueuing. "
            "A connector selection (Google Drive, SharePoint...) is listed first: one with more files "
            "than INGEST_MAX_FILES, or whose estimated size is clearly over INGEST_MAX_TOKENS, is "
            "refused with 413 and code too_many_files or too_big_estimated, the latter with the estimate. "
            "A selection the owner (the caller, or the team it creates in) already has a source of is "
            "refused with 409, code duplicate_source and source: {id, name, type} of that source: the same "
            "connector account, files, folders and subfolder setting; the same repository; the same bucket "
            "and prefix; the same site addresses. allow_duplicate adds a copy anyway. The same selection "
            "still in its first ingest answers 200 with that ingest's task_id and source_id and in_flight: true. "
            "GitHub sources read whole repositories at their default branch. Use owner/name or the repository "
            "URL. A query or fragment is ignored. Any path after owner/name is refused with 400, code "
            "github_branch_or_folder and repo (owner/name)."
        ),
    )
    def post(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        idempotency_key, key_error = _read_idempotency_key()
        if key_error is not None:
            return key_error
        source_config, config_error = _parse_source_config(_with_connector_retriever(request.form))
        if config_error is not None:
            return config_error
        scoped_key = _scoped_idempotency_key(idempotency_key, user)
        data = request.form
        workspace, workspace_refusal = creation_workspace(user)
        if workspace_refusal is not None:
            return workspace_refusal
        owner = workspace.owner_id
        folder_id, folder_refusal = _requested_folder(user, data.get("folder_id"), owner)
        if folder_refusal is not None:
            return folder_refusal
        required_fields = ["user", "source", "name", "data"]
        missing_fields = check_required_fields(data, required_fields)
        if missing_fields:
            return missing_fields
        sync_frequency = data.get("sync_frequency") or "never"
        if sync_frequency not in SYNC_FREQUENCIES:
            return error_response(f"Unknown sync_frequency {sync_frequency!r}", code="bad_sync_frequency")
        task_name_for_dedup = (
            "ingest_connector_task"
            if data.get("source") in ConnectorCreator.get_supported_connectors()
            else "ingest_remote"
        )
        # ``allow_duplicate`` adds a selection the owner already has a source
        # of (the same folder under another chunking config, say).
        allow_copy = duplicates.allows_duplicate(data.get("allow_duplicate"))
        # A connector selection is sized from its listing before anything is
        # queued, and before the key is claimed: one over a cap is refused
        # here, with the numbers, instead of failing hours into its download.
        # A repeat of a request already taken is answered from its key below.
        if task_name_for_dedup == "ingest_connector_task" and not task_claimed(scoped_key):
            if not allow_copy:
                # Before the listing: a copy is refused without reading the folder again.
                copy = _duplicate_connector_selection(user, owner, workspace, data)
                if copy is not None:
                    return copy
            too_large = _oversized_connector_selection(user, owner, workspace, data)
            if too_large is not None:
                return too_large
        # Refused without claiming the key, nor claiming a failed task's key
        # anew: a same-key retry racing this request would otherwise be handed
        # a task id that is never queued. A key that names a task replays it.
        if data["source"] == "github":
            refusal = _github_form_refusal(data["data"])
            if refusal is not None:
                replay = _replay_of_taken_key(scoped_key)
                if replay is not None:
                    return make_response(jsonify(replay), 200)
                return refusal
        predetermined_task_id = None
        if scoped_key:
            predetermined_task_id, cached = _claim_task_or_get_cached(
                scoped_key, task_name_for_dedup,
            )
            if cached is not None:
                return make_response(jsonify(cached), 200)
        # Mint the source UUID up here so the HTTP response and the
        # worker's SSE envelopes share one id. Same pattern as
        # ``UploadFile.post``: with an idempotency key we reuse the
        # deterministic uuid5 (retried task lands on the same source
        # row); without a key we fall back to uuid4. The worker is told
        # to use this id verbatim — see ``remote_worker`` and
        # ``ingest_connector``. Without this the no-key path would mint
        # a random uuid4 inside the worker that the frontend has no way
        # to correlate SSE events to.
        source_uuid = (
            _derive_source_id(scoped_key) if scoped_key else uuid.uuid4()
        )
        # The task_dedup key this request holds a claim on, released on failure.
        claimed_key = scoped_key
        try:
            config = json.loads(data["data"])
            source_data = None
            connection_id = None

            if data["source"] == "github":
                source_data = config.get("repo_url")
            elif data["source"] == "website":
                # Stored as remote_data and repeated by every sync, so it is
                # validated here rather than failing later in the worker.
                try:
                    source_data = parse_website_config(config)
                except ValueError as err:
                    if scoped_key:
                        _release_claim(scoped_key)
                    return _website_config_error(err)
            elif data["source"] in ["crawler", "url", "sitemap"]:
                source_data = config.get("url")
            elif data["source"] in ("reddit", "s3"):
                source_data, connection_id, error = _remote_credentials(
                    user, data["source"], config, team_owner=owner if workspace.is_team else None,
                )
                if error is not None:
                    if scoped_key:
                        _release_claim(scoped_key)
                    return error
            elif data["source"] in ConnectorCreator.get_supported_connectors():
                if not (config.get("connection_id") or config.get("session_token")):
                    if scoped_key:
                        _release_claim(scoped_key)
                    return make_response(
                        jsonify(
                            {
                                "success": False,
                                "error": f"Missing connection_id in {data['source']} configuration",
                            }
                        ),
                        400,
                    )
                connector_session, refusal = _new_source_connection(user, owner, workspace, data["source"], config)
                if refusal is not None:
                    if scoped_key:
                        _release_claim(scoped_key)
                    return refusal
                if connector_session is None:
                    if scoped_key:
                        _release_claim(scoped_key)
                    return make_response(
                        jsonify({"success": False, "error": "Invalid or unauthorized session"}),
                        401,
                    )
                file_ids = _selection_ids(config.get("file_ids", []))
                folder_ids = _selection_ids(config.get("folder_ids", []))
                config["file_ids"] = file_ids
                config["folder_ids"] = folder_ids
                if not allow_copy:
                    # The same selection still in its first ingest has no
                    # source row to be found by: it is joined, not started again.
                    claimed_key, predetermined_task_id, joined = join_in_flight_selection(
                        owner,
                        duplicates.selection_identity(
                            data["source"], _connector_selection(config, data["source"]), str(connector_session["id"]),
                        ),
                        "ingest_connector_task", claimed_key, predetermined_task_id, str(source_uuid),
                    )
                    if joined is not None:
                        _release_claim(claimed_key)
                        return make_response(jsonify({"success": True, **joined, "in_flight": True}), 200)
                    existing = copy_after_claim(
                        claimed_key, owner, data["source"], _connector_selection(config, data["source"]),
                        str(connector_session["id"]),
                    )
                    if existing is not None:
                        return duplicates.duplicate_response(existing)

                connector_kwargs = {
                    "kwargs": {
                        "job_name": data["name"],
                        "user": owner,
                        "source_type": data["source"],
                        "connection_id": str(connector_session["id"]),
                        "file_ids": file_ids,
                        "folder_ids": folder_ids,
                        "recursive": config.get("recursive", False),
                        "config": source_config,
                        "idempotency_key": scoped_key or idempotency_key,
                        "source_id": str(source_uuid),
                        # Validated above; stored on the new source so its syncs run on schedule.
                        "sync_frequency": sync_frequency,
                        **({"folder_id": folder_id} if folder_id else {}),
                        **owner_task_kwargs(owner, user),
                    },
                }
                if predetermined_task_id is not None:
                    connector_kwargs["task_id"] = predetermined_task_id
                task = ingest_connector_task.apply_async(**connector_kwargs)
                response_task_id = predetermined_task_id or task.id
                _audit_source_created(
                    source_id=str(source_uuid),
                    user=user,
                    name=data["name"],
                    source_type=data["source"],
                    task_id=response_task_id,
                )
                # ``source_uuid`` was minted above and passed to the
                # worker as ``source_id``; the worker uses it verbatim
                # for every SSE event, so the frontend can correlate
                # inbound ``source.ingest.*`` regardless of whether an
                # idempotency key was set.
                response_payload = {
                    "success": True,
                    "task_id": response_task_id,
                    "source_id": str(source_uuid),
                }
                return make_response(jsonify(response_payload), 200)
            # The same user submitting a source already being ingested (a
            # double click, a second tab) joins that ingest instead of
            # starting another.
            if not allow_copy:
                # A repository, a bucket or a site the owner already has a source of.
                copy = source_copy(owner, data["source"], source_data, connection_id)
                if copy is not None:
                    if claimed_key:
                        _release_claim(claimed_key)
                    return copy
            in_flight_key = (
                None if allow_copy else _remote_in_flight_key(owner, data["source"], source_data, connection_id)
            )
            if in_flight_key:
                if claimed_key is None:
                    # Keyless: claim the guard key the worker makes from
                    # source_id, so the ingest counts as in flight while queued.
                    claimed_key = _synthesize_guard_key("ingest_remote", {"source_id": str(source_uuid)})
                    predetermined_task_id = str(uuid.uuid4())
                    with db_session() as conn:
                        IdempotencyRepository(conn).claim_task(
                            key=claimed_key, task_name="ingest_remote", task_id=predetermined_task_id,
                        )
                joined = _join_in_flight_ingest(
                    in_flight_key, claimed_key, predetermined_task_id, str(source_uuid),
                )
                if joined is not None:
                    _release_claim(claimed_key)
                    return make_response(jsonify({"success": True, **joined, "in_flight": True}), 200)
                existing = copy_after_claim(claimed_key, owner, data["source"], source_data, connection_id)
                if existing is not None:
                    return duplicates.duplicate_response(existing)
            remote_kwargs = {
                "kwargs": {
                    "source_data": source_data,
                    "connection_id": connection_id,
                    "job_name": data["name"],
                    "user": owner,
                    "loader": data["source"],
                    "config": source_config,
                    "idempotency_key": scoped_key or idempotency_key,
                    "source_id": str(source_uuid),
                    "sync_frequency": sync_frequency,
                    **({"folder_id": folder_id} if folder_id else {}),
                    **owner_task_kwargs(owner, user),
                },
            }
            if predetermined_task_id is not None:
                remote_kwargs["task_id"] = predetermined_task_id
            task = ingest_remote.apply_async(**remote_kwargs)
        except Exception as err:
            current_app.logger.error(
                f"Error uploading remote source: {err}", exc_info=True
            )
            if claimed_key:
                _release_claim(claimed_key)
            return make_response(jsonify({"success": False}), 400)
        response_task_id = predetermined_task_id or task.id
        _audit_source_created(
            source_id=str(source_uuid),
            user=user,
            name=data["name"],
            source_type=data["source"],
            task_id=response_task_id,
        )
        response_payload = {
            "success": True,
            "task_id": response_task_id,
            "source_id": str(source_uuid),
        }
        return make_response(jsonify(response_payload), 200)


@sources_upload_ns.route("/manage_source_files")
class ManageSourceFiles(Resource):
    @api.expect(
        api.model(
            "ManageSourceFilesModel",
            {
                "source_id": fields.String(
                    required=True, description="Source ID to modify"
                ),
                "operation": fields.String(
                    required=True,
                    description=(
                        "Operation: 'add', 'remove', 'remove_directory', 'sync' (the uploaded files and ZIPs "
                        "become the source's whole file set; files not in the upload are removed), or "
                        "'sync_manifest' (the same, uploading only the files the source lacks)"
                    ),
                ),
                "manifest": fields.Raw(
                    required=False,
                    description=(
                        "For sync_manifest, as a file part: JSON "
                        "{\"version\": 1, \"files\": [{\"path\": \"guide/intro.md\", \"sha256\": \"<64 lowercase hex>\"}]} "
                        "listing the whole file set. The reply names the paths the source lacks (status "
                        "'needs_files'); only those are uploaded, each file part named after its sha256."
                    ),
                ),
                "file_paths": fields.List(
                    fields.String,
                    required=False,
                    description="File paths to remove (for remove operation)",
                ),
                "directory_path": fields.String(
                    required=False,
                    description="Directory path to remove (for remove_directory operation)",
                ),
                "file": fields.Raw(
                    required=False, description="Files to add (for add operation) or the new file set (for sync)"
                ),
                "parent_dir": fields.String(
                    required=False,
                    description="Parent directory path relative to source root",
                ),
            },
        )
    )
    @api.doc(
        description=(
            "Add files, remove files, remove directories, or replace the whole file set (sync) of an existing "
            "source. The source is then re-ingested: only added, removed and edited files are re-embedded. A source "
            "built with another embedding model has its stored chunks re-embedded first. After a vector store change, "
            "only the two removals work: they change the stored files and leave the index alone, and the answer has "
            "vector_store_mismatch and no reingest_task_id. The others answer 409 vector_store_mismatch."
        ),
    )
    def post(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(
                jsonify({"success": False, "message": "Unauthorized"}), 401
            )
        user = decoded_token.get("sub")
        idempotency_key, key_error = _read_idempotency_key()
        if key_error is not None:
            return key_error
        scoped_key = _scoped_idempotency_key(idempotency_key, user)
        source_id = request.form.get("source_id")
        operation = request.form.get("operation")

        if not source_id or not operation:
            return make_response(
                jsonify(
                    {
                        "success": False,
                        "message": "source_id and operation are required",
                    }
                ),
                400,
            )
        if operation not in ["add", "remove", "remove_directory", "sync", "sync_manifest"]:
            return make_response(
                jsonify(
                    {
                        "success": False,
                        "message": "operation must be 'add', 'remove', 'remove_directory', 'sync', or 'sync_manifest'",
                    }
                ),
                400,
            )
        # Resolve the owner to run the file mutation + reingest AS: ``user``
        # when they own the source, the real owner when ``user`` holds a team
        # ``editor`` grant (add/remove files is an editor-allowed write). The
        # storage layout and vector partition are keyed by source_id
        # (owner-agnostic), so running the ops as the owner is correct.
        try:
            with db_readonly() as conn:
                source, ra = load_source(conn, source_id, user, "edit")
            owner = ra.owner_id
        except AccessDenied as err:
            return denied_response(err)
        except Exception as err:
            current_app.logger.error(f"Error finding source: {err}", exc_info=True)
            return make_response(
                jsonify({"success": False, "message": "Database error"}), 500
            )
        refusal = store_refusal(source)
        if refusal is not None:
            # An unchecked store may be this source's own: removing files there would leave their chunks searchable.
            store_changed = not source_store.is_unchecked(source_store.mismatch(source))
            if store_changed and operation in ("remove", "remove_directory") and source.get("file_path"):
                return _remove_while_paused(source, owner, operation)
            return refusal
        resolved_source_id = str(source["id"])
        # Flips to True after each branch's ``apply_async`` returns
        # successfully — at that point the worker owns the predetermined
        # task_id. The outer ``except`` only releases the claim while
        # this is False, so a post-``apply_async`` failure (jsonify,
        # make_response, etc.) doesn't double-enqueue on the next retry.
        claim_transferred = False
        try:
            storage = StorageCreator.get_storage()
            source_file_path = source.get("file_path", "")
            parent_dir = request.form.get("parent_dir", "")
            file_name_map = _file_name_map_of(source)

            if parent_dir and (parent_dir.startswith("/") or ".." in parent_dir):
                return make_response(
                    jsonify(
                        {"success": False, "message": "Invalid parent directory path"}
                    ),
                    400,
                )
            if operation == "add":
                files = request.files.getlist("file")
                if not files or all(file.filename == "" for file in files):
                    return make_response(
                        jsonify(
                            {
                                "success": False,
                                "message": "No files provided for add operation",
                            }
                        ),
                        400,
                    )

                # Claim before any storage mutation so a duplicate request
                # short-circuits without touching the filesystem. Mirrors
                # the pattern in ``UploadFile.post`` / ``UploadRemote.post``
                # — without it ``.delay()`` would enqueue twice for two
                # racing same-key POSTs (the worker decorator only
                # deduplicates *after* completion).
                predetermined_task_id = None
                if scoped_key:
                    predetermined_task_id, cached = _claim_task_or_get_cached(
                        scoped_key, "reingest_source_task",
                    )
                    if cached is not None:
                        # Frontend keys reingest polling on
                        # ``reingest_task_id``; the shared cache helper
                        # writes ``task_id``. Alias here so a dedup
                        # response doesn't silently break FileTree's
                        # poller. Override ``source_id`` too — the
                        # helper derives it from the scoped key, which
                        # is correct for upload but wrong for reingest
                        # (the worker publishes events scoped to the
                        # actual source row id).
                        cached_task_id = cached.pop("task_id", None)
                        if cached_task_id is not None:
                            cached["reingest_task_id"] = cached_task_id
                        cached["source_id"] = resolved_source_id
                        return make_response(jsonify(cached), 200)

                # One spelling of the folder for storage and for the map:
                # ``docs/`` and ``./docs`` become ``docs``, and ``docs\sub``
                # becomes ``docs/sub``, which LocalStorage on Linux and S3
                # would otherwise keep as one name with a backslash in it.
                # A file_name_map key then names the file that was stored.
                folder = sync_manifest.normalize_path(parent_dir)
                target_dir = source_file_path
                if folder:
                    target_dir = f"{source_file_path}/{folder}"
                added_files = []
                map_updated = False
                with tempfile.TemporaryDirectory() as temp_dir:
                    # (staged path, cleaned name, original name). A staged file
                    # is named by its index alone: the stored name gets a suffix
                    # later, and a long name plus a prefix or suffix could pass
                    # the filesystem's limit.
                    staged_files: list[tuple[str, str, str]] = []
                    for index, file in enumerate(files):
                        if not file.filename:
                            continue
                        original_filename = os.path.basename(file.filename)
                        safe_filename_str = safe_filename(original_filename)
                        staged_path = os.path.join(temp_dir, str(index))
                        copy_upload_to_path(file, staged_path)
                        _enforce_audio_path_size_limit(
                            staged_path, safe_filename_str
                        )
                        staged_files.append(
                            (staged_path, safe_filename_str, original_filename)
                        )

                    # All files are bounded before the first storage mutation.
                    # A sync's record of these paths stops vouching for them
                    # first, under the lock syncs hold.
                    with _source_files_lock(resolved_source_id):
                        # The stored names are chosen here, under the lock: a
                        # request that ran before this one may have added files
                        # since the source was read at the top.
                        with db_readonly() as conn:
                            current, _ = load_source(conn, source_id, user, "edit")
                        file_name_map = _file_name_map_of(current)
                        # Names a numbered write found stored after all: a
                        # lookup can call a stored name free, as S3 does with
                        # a 403 for a key the app may write but not read, or
                        # when the lookup itself fails.
                        occupied: set[str] = set()

                        def is_stored(name: str) -> bool:
                            return name in occupied or storage.file_exists(
                                f"{target_dir}/{name}"
                            )

                        stored_names = _pick_stored_names(
                            [(name, original) for _, name, original in staged_files],
                            file_name_map,
                            folder,
                            is_stored,
                        )
                        _note_files_changing(
                            resolved_source_id, owner,
                            {posixpath.join(folder, stored.name) for stored in stored_names},
                        )
                        for index, (staged_path, cleaned_name, original_filename) in enumerate(
                            staged_files
                        ):
                            for _ in range(_NUMBERED_WRITE_ATTEMPTS):
                                safe_filename_str, numbered = stored_names[index]
                                file_path = f"{target_dir}/{safe_filename_str}"
                                try:
                                    with open(staged_path, "rb") as staged_file:
                                        storage.save_file(
                                            staged_file, file_path, if_absent=numbered
                                        )
                                    break
                                except FileExistsError:
                                    if not numbered:
                                        raise
                                occupied.add(safe_filename_str)
                                stored_names[index] = _pick_stored_names(
                                    [(cleaned_name, original_filename)],
                                    file_name_map,
                                    folder,
                                    is_stored,
                                    taken={stored.name for stored in stored_names},
                                )[0]
                                _note_files_changing(
                                    resolved_source_id, owner,
                                    {posixpath.join(folder, stored_names[index].name)},
                                )
                            else:
                                raise FileExistsError(
                                    f"No free name for {cleaned_name} in {target_dir}"
                                )
                            added_files.append(safe_filename_str)
                            if original_filename:
                                relative_key = posixpath.join(
                                    folder, safe_filename_str
                                )
                                file_name_map[relative_key] = original_filename
                                map_updated = True
                        # Saved before the lock is released: the next request
                        # reads the map under the lock, and one that read it
                        # before this write would hand the same suffix out again.
                        if map_updated:
                            with db_session() as conn:
                                SourcesRepository(conn).update(
                                    resolved_source_id, owner,
                                    {"file_name_map": dict(file_name_map)},
                                )
                        _note_files_changing(resolved_source_id, owner, done=True)
                # Trigger re-ingestion pipeline

                from docsgpt.api.user.tasks import reingest_source_task

                task = reingest_source_task.apply_async(
                    kwargs={
                        "source_id": resolved_source_id,
                        "user": owner,
                        "idempotency_key": scoped_key or reingest_idempotency_key(owner, resolved_source_id),
                        "actor_id": user,
                    },
                    task_id=predetermined_task_id,
                )
                claim_transferred = True

                return make_response(
                    jsonify(
                        {
                            "success": True,
                            "message": f"Added {len(added_files)} files",
                            "added_files": added_files,
                            "parent_dir": parent_dir,
                            "reingest_task_id": task.id,
                            # ``source_id`` lets the frontend correlate
                            # inbound ``source.ingest.*`` SSE events
                            # (emitted by ``reingest_source_worker``)
                            # back to the reingest task — matches the
                            # upload route's source-id contract.
                            "source_id": resolved_source_id,
                        }
                    ),
                    200,
                )
            elif operation in ("sync", "sync_manifest"):
                files = [file for file in request.files.getlist("file") if file.filename]
                # A sync by manifest is its own operation rather than a field
                # of ``sync``: a server without it refuses the request, where
                # a ``sync`` that ignored the manifest would take the changed
                # files it came with for the whole set and remove the rest.
                by_manifest = operation == "sync_manifest"
                manifest_part = request.files.get("manifest")
                if parent_dir:
                    return make_response(
                        jsonify(
                            {
                                "success": False,
                                "message": "parent_dir cannot be used with sync, which replaces the whole source",
                            }
                        ),
                        400,
                    )
                # Without a directory of its own (a Website or connector
                # source) there is nothing to replace, and an empty path
                # would list the whole storage.
                if not source_file_path:
                    return make_response(
                        jsonify({"success": False, "message": "This source keeps no files to sync"}),
                        400,
                    )
                if by_manifest and manifest_part is None and not request.form.get("manifest"):
                    return make_response(
                        jsonify(
                            {
                                "success": False,
                                "code": "bad_manifest",
                                "message": "sync_manifest needs a manifest file part",
                            }
                        ),
                        400,
                    )
                if not by_manifest and not files:
                    return make_response(
                        jsonify({"success": False, "message": "No files provided for sync operation"}),
                        400,
                    )

                # Claim before any storage mutation. See ``add`` branch
                # comment for rationale.
                predetermined_task_id = None
                if scoped_key:
                    predetermined_task_id, cached = _claim_task_or_get_cached(
                        scoped_key, "reingest_source_task",
                    )
                    if cached is not None:
                        cached_task_id = cached.pop("task_id", None)
                        if cached_task_id is not None:
                            cached["reingest_task_id"] = cached_task_id
                        cached["source_id"] = resolved_source_id
                        return make_response(jsonify(cached), 200)

                # Every file is validated before the first storage write, and
                # files the source no longer has are removed only once the new
                # ones are in place. The reingest re-embeds only what changed.
                with tempfile.TemporaryDirectory() as temp_dir:
                    if by_manifest:
                        # The client lists its files and uploads only the
                        # ones the source lacks; see ``sync_manifest``.
                        raw_manifest: Any = request.form.get("manifest")
                        if manifest_part is not None:
                            try:
                                raw_manifest = read_upload_limited(manifest_part, _MANIFEST_MAX_BYTES)
                            except UploadTooLargeError:
                                if scoped_key:
                                    _release_claim(scoped_key)
                                return make_response(
                                    jsonify(
                                        {
                                            "success": False,
                                            "code": "manifest_too_large",
                                            "message": upload_limit_message(_MANIFEST_MAX_BYTES).replace(
                                                "File", "Manifest", 1
                                            ),
                                        }
                                    ),
                                    413,
                                )
                        upload = _ManifestUpload(temp_dir)
                        upload.stage(raw_manifest, files)

                        def make_plan(state, present):
                            plan = sync_manifest.plan_sync(
                                state, present, upload.entries, upload.uploaded, _allocate_stored_path,
                            )
                            hashes = {entry.path: entry.sha256 for entry in upload.entries}
                            return plan, {
                                client_path: upload.local_paths[hashes[client_path]]
                                for client_path, _ in plan.writes
                            }

                        def new_file_name_map(plan):
                            return {
                                entry["path"]: posixpath.basename(client_path)
                                for client_path, entry in plan.files.items()
                            }
                    else:
                        stager = _UploadStager(temp_dir)
                        stager.stage(files)
                        if not stager.pending:
                            # An empty ZIP, or one of folders only: syncing it
                            # would remove every file of the source.
                            if scoped_key:
                                _release_claim(scoped_key)
                            return make_response(
                                jsonify({"success": False, "message": "The upload holds no files to sync"}),
                                400,
                            )

                        def make_plan(state, present):
                            return _legacy_sync_plan(stager, present)

                        def new_file_name_map(plan):
                            return dict(stager.file_name_map)

                    plan, removed, reingest = _apply_sync(
                        storage=storage,
                        source_id=resolved_source_id,
                        owner=owner,
                        source_file_path=source_file_path,
                        make_plan=make_plan,
                        file_name_map=new_file_name_map,
                    )

                result = {
                    "success": True,
                    "source_id": resolved_source_id,
                    "files": sorted(entry["path"] for entry in plan.files.values()),
                    "removed_files": [stored_path for stored_path, _ in removed],
                    # The same files, by the path the client sent each under.
                    "removed": [client_path for _, client_path in removed],
                    "uploaded": len(plan.writes),
                    "unchanged": len(plan.kept),
                }
                if not plan.complete:
                    # Nothing was removed and the index is untouched: the
                    # client uploads these and asks again.
                    if scoped_key:
                        _release_claim(scoped_key)
                    result.update(
                        status="needs_files",
                        needed=plan.needed,
                        message=f"{len(plan.needed)} files are needed",
                    )
                    return make_response(jsonify(result), 200)
                if not reingest:
                    if scoped_key:
                        _release_claim(scoped_key)
                    result.update(status="unchanged", message="The source already holds these files")
                    return make_response(jsonify(result), 200)

                from docsgpt.api.user.tasks import reingest_source_task

                task = reingest_source_task.apply_async(
                    kwargs={
                        "source_id": resolved_source_id,
                        "user": owner,
                        "idempotency_key": scoped_key or reingest_idempotency_key(owner, resolved_source_id),
                        "actor_id": user,
                    },
                    task_id=predetermined_task_id,
                )
                claim_transferred = True

                result.update(
                    status="synced",
                    message=f"Synced {len(plan.files)} files",
                    reingest_task_id=task.id,
                )
                return make_response(jsonify(result), 200)

            elif operation == "remove":
                file_paths_str = request.form.get("file_paths")
                if not file_paths_str:
                    return make_response(
                        jsonify(
                            {
                                "success": False,
                                "message": "file_paths required for remove operation",
                            }
                        ),
                        400,
                    )
                try:
                    file_paths = (
                        json.loads(file_paths_str)
                        if isinstance(file_paths_str, str)
                        else file_paths_str
                    )
                except Exception:
                    return make_response(
                        jsonify(
                            {"success": False, "message": "Invalid file_paths format"}
                        ),
                        400,
                    )
                # Path-traversal guard runs *before* the claim so a 400
                # for an invalid path doesn't leave a pending dedup row.
                for file_path in file_paths:
                    if ".." in str(file_path) or str(file_path).startswith("/"):
                        return make_response(
                            jsonify(
                                {
                                    "success": False,
                                    "message": "Invalid file path",
                                }
                            ),
                            400,
                        )

                # Claim before any storage mutation. See ``add`` branch
                # comment for rationale.
                predetermined_task_id = None
                if scoped_key:
                    predetermined_task_id, cached = _claim_task_or_get_cached(
                        scoped_key, "reingest_source_task",
                    )
                    if cached is not None:
                        cached_task_id = cached.pop("task_id", None)
                        if cached_task_id is not None:
                            cached["reingest_task_id"] = cached_task_id
                        # Override the helper's synthetic source_id (uuid5
                        # of the scoped key) with the real source row id
                        # — the reingest worker publishes SSE events
                        # scoped to ``resolved_source_id`` and FileTree
                        # correlates on it.
                        cached["source_id"] = resolved_source_id
                        return make_response(jsonify(cached), 200)

                # Remove files from storage and directory structure

                removed_files = []
                map_updated = False
                # Under the lock syncs hold: a sync must not plan to keep a
                # file this is about to remove.
                with _source_files_lock(resolved_source_id):
                    _note_files_changing(resolved_source_id, owner)
                    for file_path in file_paths:
                        full_path = f"{source_file_path}/{file_path}"

                        # Remove from storage

                        if storage.file_exists(full_path):
                            storage.delete_file(full_path)
                            removed_files.append(file_path)
                        if file_path in file_name_map:
                            file_name_map.pop(file_path, None)
                            map_updated = True
                    _note_files_changing(resolved_source_id, owner, done=True)

                if map_updated and isinstance(file_name_map, dict):
                    with db_session() as conn:
                        SourcesRepository(conn).update(
                            resolved_source_id, owner,
                            {"file_name_map": dict(file_name_map)},
                        )
                # Trigger re-ingestion pipeline

                from docsgpt.api.user.tasks import reingest_source_task

                task = reingest_source_task.apply_async(
                    kwargs={
                        "source_id": resolved_source_id,
                        "user": owner,
                        "idempotency_key": scoped_key or reingest_idempotency_key(owner, resolved_source_id),
                        "actor_id": user,
                    },
                    task_id=predetermined_task_id,
                )
                claim_transferred = True

                return make_response(
                    jsonify(
                        {
                            "success": True,
                            "message": f"Removed {len(removed_files)} files",
                            "removed_files": removed_files,
                            "reingest_task_id": task.id,
                            "source_id": resolved_source_id,
                        }
                    ),
                    200,
                )
            elif operation == "remove_directory":
                directory_path = request.form.get("directory_path")
                if not directory_path:
                    return make_response(
                        jsonify(
                            {
                                "success": False,
                                "message": "directory_path required for remove_directory operation",
                            }
                        ),
                        400,
                    )
                # Validate directory path (prevent path traversal)

                if directory_path.startswith("/") or ".." in directory_path:
                    current_app.logger.warning(
                        f"Invalid directory path attempted for removal. "
                        f"User: {user}, Source ID: {source_id}, Directory path: {directory_path}"
                    )
                    return make_response(
                        jsonify(
                            {"success": False, "message": "Invalid directory path"}
                        ),
                        400,
                    )
                full_directory_path = (
                    f"{source_file_path}/{directory_path}"
                    if directory_path
                    else source_file_path
                )

                if not storage.is_directory(full_directory_path):
                    current_app.logger.warning(
                        f"Directory not found or is not a directory for removal. "
                        f"User: {user}, Source ID: {source_id}, Directory path: {directory_path}, "
                        f"Full path: {full_directory_path}"
                    )
                    return make_response(
                        jsonify(
                            {
                                "success": False,
                                "message": "Directory not found or is not a directory",
                            }
                        ),
                        404,
                    )

                # Claim before mutation. See ``add`` branch for rationale.
                predetermined_task_id = None
                if scoped_key:
                    predetermined_task_id, cached = _claim_task_or_get_cached(
                        scoped_key, "reingest_source_task",
                    )
                    if cached is not None:
                        cached_task_id = cached.pop("task_id", None)
                        if cached_task_id is not None:
                            cached["reingest_task_id"] = cached_task_id
                        # Same source_id override as the ``remove`` /
                        # ``add`` cached branches — the helper's synthetic
                        # id doesn't match what reingest_source_worker
                        # tags its SSE events with.
                        cached["source_id"] = resolved_source_id
                        return make_response(jsonify(cached), 200)

                # Under the lock syncs hold, as ``remove`` is.
                with _source_files_lock(resolved_source_id):
                    _note_files_changing(resolved_source_id, owner)
                    success = storage.remove_directory(full_directory_path)
                    _note_files_changing(resolved_source_id, owner, done=True)

                if not success:
                    current_app.logger.error(
                        f"Failed to remove directory from storage. "
                        f"User: {user}, Source ID: {source_id}, Directory path: {directory_path}, "
                        f"Full path: {full_directory_path}"
                    )
                    # Release so a client retry can reclaim — otherwise
                    # the next request would silently 200-cache to the
                    # task_id that never enqueued.
                    if scoped_key:
                        _release_claim(scoped_key)
                    return make_response(
                        jsonify(
                            {"success": False, "message": "Failed to remove directory"}
                        ),
                        500,
                    )
                current_app.logger.info(
                    f"Successfully removed directory. "
                    f"User: {user}, Source ID: {source_id}, Directory path: {directory_path}, "
                    f"Full path: {full_directory_path}"
                )
                if directory_path and file_name_map:
                    prefix = f"{directory_path.rstrip('/')}/"
                    keys_to_remove = [
                        key
                        for key in file_name_map.keys()
                        if key == directory_path or key.startswith(prefix)
                    ]
                    if keys_to_remove:
                        for key in keys_to_remove:
                            file_name_map.pop(key, None)
                        with db_session() as conn:
                            SourcesRepository(conn).update(
                                resolved_source_id, owner,
                                {"file_name_map": dict(file_name_map)},
                            )

                # Trigger re-ingestion pipeline

                from docsgpt.api.user.tasks import reingest_source_task

                task = reingest_source_task.apply_async(
                    kwargs={
                        "source_id": resolved_source_id,
                        "user": owner,
                        "idempotency_key": scoped_key or reingest_idempotency_key(owner, resolved_source_id),
                        "actor_id": user,
                    },
                    task_id=predetermined_task_id,
                )
                claim_transferred = True

                return make_response(
                    jsonify(
                        {
                            "success": True,
                            "message": f"Successfully removed directory: {directory_path}",
                            "removed_directory": directory_path,
                            "reingest_task_id": task.id,
                            "source_id": resolved_source_id,
                        }
                    ),
                    200,
                )
        except sync_manifest.ManifestError as err:
            if scoped_key and not claim_transferred:
                _release_claim(scoped_key)
            return make_response(
                jsonify({"success": False, "code": "bad_manifest", "message": err.public_message}), 400
            )
        except SourceFilesBusy:
            if scoped_key and not claim_transferred:
                _release_claim(scoped_key)
            return _files_busy_response()
        except (UploadTooLargeError, AudioFileTooLargeError) as err:
            if scoped_key and not claim_transferred:
                _release_claim(scoped_key)
            message = (
                build_stt_file_size_limit_message()
                if isinstance(err, AudioFileTooLargeError)
                else upload_limit_message()
            )
            return make_response(
                jsonify({"success": False, "message": message}), 413
            )
        except ZipExtractionError as err:
            if scoped_key and not claim_transferred:
                _release_claim(scoped_key)
            current_app.logger.warning("Rejected unsafe ZIP in a source sync: %s", safe_zip_error_message(err))
            return make_response(
                jsonify({"success": False, "message": "ZIP archive failed safety validation"}), 413
            )
        except Exception as err:
            # Release the dedup claim only if it wasn't transferred to
            # a worker. Without this, a same-key retry within the 24h
            # TTL would 200-cache to a predetermined task_id whose
            # ``apply_async`` never ran (or ran but the response builder
            # blew up afterward — only the first case matters in
            # practice; the flag protects both).
            if scoped_key and not claim_transferred:
                _release_claim(scoped_key)
            error_context = f"operation={operation}, user={user}, source_id={source_id}"
            if operation == "remove_directory":
                directory_path = request.form.get("directory_path", "")
                error_context += f", directory_path={directory_path}"
            elif operation == "remove":
                file_paths_str = request.form.get("file_paths", "")
                error_context += f", file_paths={file_paths_str}"
            elif operation == "add":
                parent_dir = request.form.get("parent_dir", "")
                error_context += f", parent_dir={parent_dir}"
            current_app.logger.error(
                f"Error managing source files: {err} ({error_context})", exc_info=True
            )
            return make_response(
                jsonify({"success": False, "message": "Operation failed"}), 500
            )


@sources_upload_ns.route("/task_status")
class TaskStatus(Resource):
    task_status_model = api.model(
        "TaskStatusModel",
        {"task_id": fields.String(required=True, description="Task ID")},
    )

    @api.expect(task_status_model)
    @api.doc(description="Get celery job status")
    def get(self):
        task_id = request.args.get("task_id")
        if not task_id:
            return make_response(
                jsonify({"success": False, "message": "Task ID is required"}), 400
            )
        try:
            owner = get_task_owner(task_id)
        except TaskOwnersUnavailable:
            current_app.logger.error("Task owner lookup failed: Redis unavailable")
            return make_response(
                jsonify({"success": False, "message": "Service unavailable"}), 503
            )
        # An empty owner is a sessionless task (webhook, agent api_key): the id is the credential.
        decoded_token = getattr(request, "decoded_token", None)
        caller = decoded_token.get("sub") if isinstance(decoded_token, dict) else None
        if owner is None or (owner and owner != caller):
            return make_response(
                jsonify({"success": False, "message": "Task not found"}), 404
            )
        try:
            from docsgpt.celery_init import celery

            # One fetch for both: ``AsyncResult.status`` and ``.info`` each read the backend again until
            # the task is final, so a task finishing between them answered SUCCESS with no result.
            snapshot = celery.backend.get_task_meta(task_id)
            task_status = snapshot["status"]
            task_meta = snapshot.get("result")

            if task_status == "PENDING":
                inspect = celery.control.inspect()
                active_workers = inspect.ping()
                if not active_workers:
                    raise ConnectionError("Service unavailable")

            if not isinstance(
                task_meta, (dict, list, str, int, float, bool, type(None))
            ):
                task_meta = str(task_meta)  # Convert to a string representation
        except ConnectionError as err:
            current_app.logger.error(f"Connection error getting task status: {err}")
            return make_response(
                jsonify({"success": False, "message": "Service unavailable"}), 503
            )
        except Exception as err:
            current_app.logger.error(f"Error getting task status: {err}", exc_info=True)
            return make_response(jsonify({"success": False}), 400)
        return make_response(jsonify({"status": task_status, "result": task_meta}), 200)

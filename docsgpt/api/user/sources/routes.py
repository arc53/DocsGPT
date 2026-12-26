"""Source document management routes."""

import json
import math
import uuid
from contextlib import nullcontext
from typing import Any, Callable, Dict, List, NamedTuple, Optional
from urllib.parse import urlparse

from flask import Response, current_app, jsonify, make_response, redirect, request
from flask_restx import fields, Namespace, Resource
from pydantic import ValidationError

from docsgpt.agents.tools.path_utils import validate_tool_path
from docsgpt.agents.tools.wiki import MAX_WIKI_PAGE_BYTES
from docsgpt.api import api
from docsgpt.api.audit import record_event
from docsgpt.api.pat.rules import allowed_ids, filter_listing, missing_scope_response, used_by_agent_allowlist
from docsgpt.api.user.tasks import (
    convert_source_to_wiki,
    extract_graph,
    ingest_connector_task,
    reembed_wiki_page,
    reingest_source_task,
    sync_source,
)
from docsgpt.api.user.resource_access import (
    AccessDenied,
    created_by_payload,
    creator_payloads,
    delete_settings,
    people_named_to,
    ResourceAccess,
    payload_for,
    settings_many,
    workspace_allowed_actions,
)
from docsgpt.api.user.sources.access import (
    SOURCE_BUSY,
    SYNC_FREQUENCIES,
    denied_response,
    edit_lock,
    load_source,
    store_refusal,
    unchecked_refusal,
)
from docsgpt.api.user.base import get_vector_store
from docsgpt.api.user.sources.chunks import (
    ManualChunksLeft,
    allowlisted_chunk_metadata,
    manual_chunk_counts,
    manual_chunk_entries,
    remove_manual_chunks,
    write_manual_mark,
)
from docsgpt.api.user.sources.upload import (
    SourceFilesBusy,
    _claim_task_or_get_cached,
    _read_idempotency_key,
    _release_claim,
    _requested_folder,
    _source_files_lock,
    connection_paused,
    connector_personal_only,
    creation_workspace,
    reingest_idempotency_key,
    request_workspace,
)
from docsgpt.api.user.received_shares import in_request_workspace, received_into
from docsgpt.api.user.resource_usage import (
    attach_used_by,
    deletable_ids_of,
    deletable_row_ids,
    empty_usage,
    is_in_use,
    used_by_many,
)
from docsgpt.api.user.folders.service import SourceFiling, file_new_source, folder_error, subtree_ids
from docsgpt.api.user.team_sharing import visible_with_access
from docsgpt.api.user.utils import error_response
from docsgpt.core.settings import settings
from docsgpt.graphrag import graphrag_available
from docsgpt.parser import incremental
from docsgpt.parser.file.tesseract import public_warning
from docsgpt.parser.remote.remote_creator import normalize_remote_data
from docsgpt.parser.remote.website_tree import config_from_legacy, count_pages
from docsgpt.storage.db.repositories.idempotency import IdempotencyRepository
from docsgpt.storage.db.repositories.ingest_chunk_progress import (
    IngestChunkProgressRepository,
)
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.repositories.users import UsersRepository
from docsgpt.storage.db.repositories.wiki_pages import (
    WIKI_DELETED_LISTED,
    WikiDeletedCursorGone,
    WikiEdit,
    WikiPageConflict,
    WikiPageRevisionsRepository,
    WikiPagesRepository,
    iso_time,
    rebuild_wiki_directory_structure,
    wiki_reembed_key,
)
from docsgpt.storage.db import source_defaults, source_store
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.storage.db.source_config import SourceConfig, validation_message
from docsgpt.storage.db.document_identity import is_stale
from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
from docsgpt.storage.db.source_record import SourceOperationalState, record_fields
from docsgpt.storage.storage_creator import StorageCreator
from docsgpt.utils import check_required_fields
from docsgpt.vectorstore.index_lock import SourceBusy, source_index_lock
from docsgpt.vectorstore.vector_creator import VectorCreator
from docsgpt.vectorstore.staged_rebuild import discard_staged_index
from docsgpt.workspaces.context import Workspace, WorkspaceError
from docsgpt.workspaces.outside import team_policy
from docsgpt.workspaces.principal import is_principal_id


WIKI_INDEX_PATH = "/index.md"
# Longest wiki page title a page save takes, in characters: the title is copied into every chunk of the page.
MAX_WIKI_TITLE_CHARS = 512

# Longest graph-node search term forwarded to the store; longer input is truncated.
_GRAPH_SEARCH_MAX_LEN = 200


sources_ns = Namespace(
    "sources", description="Source document management operations", path="/api"
)


def _get_provider_from_remote_data(remote_data) -> Optional[str]:
    """The connector provider a source's ``remote_data`` names, or None."""
    return connector_selection({"remote_data": remote_data}).get("provider")


def _connection_id(row: dict) -> str | None:
    """The connection a source syncs from, as a string id, or None."""
    value = row.get("connection_id")
    return str(value) if value else None


def _is_wiki(doc: dict) -> bool:
    """Whether a source row is a wiki (a sync would replace its pages)."""
    return SourceConfig.parse(doc.get("config")).kind == "wiki"


_WIKI_NO_SYNC = "A wiki is edited in place and doesn't sync."


def _sync_refusal(text: str, code: str, status: int = 400) -> Response:
    """A refused sync request: ``error_response`` with the text under ``message`` too, which older callers read."""
    return error_response(text, status, message=text, code=code)


def _with_scheme(url: str) -> str:
    """``url``, with ``https://`` in front when it was written without a scheme, so its host can be read.

    Older Website sources may store an address as the user typed it
    (``docs.x.io/a``), which ``urlparse`` reads as a path with no host.
    """
    return url if "://" in url else f"https://{url}"


def _website_summary(row: dict) -> Optional[dict]:
    """Where a web source comes from, for its Knowledge card.

    Args:
        row: A ``sources`` row.

    Returns:
        ``{"hosts": [...], "pages": n}`` for a Website source (or one made by
        the url, crawler or sitemap loaders), else ``None``. Hosts come from
        the source's entries, without ``www.``; pages are its tree's leaves.
        A wiki (a web source converted to one) is edited in place, so it gets
        ``None``; so does a row whose stored config can't be read, rather
        than failing the whole listing.
    """
    try:
        if _is_wiki(row):
            return None
        config = config_from_legacy(row.get("type"), row.get("remote_data"))
        if config is None:
            return None
        hosts: list[str] = []
        for entry in config["entries"]:
            host = (urlparse(_with_scheme(entry["url"])).hostname or "").removeprefix("www.")
            if host and host not in hosts:
                hosts.append(host)
        structure = row.get("directory_structure")
        pages = count_pages(structure) if isinstance(structure, dict) else 0
        return {"hosts": hosts, "pages": pages}
    except Exception as err:  # noqa: BLE001 - one bad row must not fail the listing
        current_app.logger.warning(f"Website summary of source {row.get('id')} unavailable: {err}")
        return None


def _file_count(row: dict) -> Optional[int]:
    """How many files a source's tree holds (a synced source's card says it); ``None`` for a flat source."""
    structure = row.get("directory_structure")
    return count_pages(structure) if isinstance(structure, dict) and structure else None


def _team_connection_of(conn, doc: dict) -> Optional[dict]:
    """The connection a team's source reads through, when it names one.

    Args:
        conn: Open connection.
        doc: The source row.

    Returns:
        The ``connector_sessions`` row for a team's source that names a connection; None for a person's
        source or one that names none (or one since deleted).
    """
    from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository

    owner = doc.get("user_id")
    connection_id = _connection_id(doc)
    if not connection_id or not is_principal_id(owner):
        return None
    return ConnectorSessionsRepository(conn).get(connection_id)


def team_connection_sync_refusal(conn, doc: dict, owner: str, actor: str) -> Optional[Response]:
    """Why ``actor`` may not sync a team's source through the team's connection now, or None.

    Editors and up sync a team's connection's sources (and pay for it), but
    not while its account is paused: the person who connected it was
    deactivated, left the team or lost the Admin role. A team's source naming
    any other connection is refused as one that reads through a personal account.

    Args:
        conn: Open connection.
        doc: The source row.
        owner: Its owner.
        actor: The caller.

    Returns:
        None when the sync may run (or the source reads through no team connection); else the
        ``authorize_connection`` refusal, 403 ``connector_personal_only``, or 409 ``connection_paused``.
    """
    from docsgpt.connectors import service as connector_service
    from docsgpt.connectors.team import ConnectionDenied, authorize_connection

    if not is_principal_id(owner):
        return None
    row = _team_connection_of(conn, doc)
    if row is None:
        return None
    if str(row.get("user_id")) != str(owner):
        return connector_personal_only()
    try:
        authorize_connection(conn, row["id"], actor, "sync")
    except ConnectionDenied as err:
        return err.response()
    try:
        connector_service.ensure_account_usable(conn, row)
    except connector_service.ConnectionUnavailable as err:
        return connection_paused(err)
    return None


def connection_sync_pauses(conn, rows: list, owner_id: str) -> dict:
    """Why each listed team source reading through its team's connection won't sync, by source id.

    Derived on every read: an account pause (the person who connected it is
    deactivated, left the team or lost the Admin role, or nobody is recorded)
    holds for every source of the connection; out of allowance only for those
    that sync on a schedule, since a person's Sync now is paid by them. Only
    the workspace's own sources are given one: why a team's account is paused,
    and which connection, stay in that team when it shares a source.

    Args:
        conn: Open connection.
        rows: The listed ``sources`` rows.
        owner_id: Who owns the workspace's own sources: the caller, or the team's principal.

    Returns:
        ``{source_id: {reason, until, left_team, connection_id}}`` for the paused ones.
    """
    from docsgpt.quotas.pause import PayerChecks, connection_pause

    checks = PayerChecks()
    connections: dict = {}
    paused: dict = {}
    for row in rows:
        connection_id = _connection_id(row)
        if not connection_id or not is_principal_id(row.get("user_id")) or str(row.get("user_id")) != owner_id:
            continue
        if connection_id not in connections:
            connections[connection_id] = _team_connection_of(conn, row)
        connection = connections[connection_id]
        if connection is None or str(connection.get("user_id")) != str(row.get("user_id")):
            continue
        scheduled = (row.get("sync_frequency") or "never") != "never"
        pause = connection_pause(conn, connection, checks=checks, allowance=scheduled)
        if pause is not None:
            paused[str(row["id"])] = {
                "reason": pause.reason,
                "until": pause.until.isoformat() if pause.until else None,
                "left_team": pause.left_team,
                "connection_id": connection_id,
            }
    return paused


def _files_failed(row: dict) -> int:
    """How many files a connector source's last sync could not read (``remote_data.failed_files``).

    They are left out of its index; its next sync retries them.

    Args:
        row: A ``sources`` row.

    Returns:
        The count; 0 for a source with none, or no record of them.
    """
    remote_data = row.get("remote_data")
    if isinstance(remote_data, str):
        try:
            remote_data = json.loads(remote_data)
        except ValueError:
            return 0
    if not isinstance(remote_data, dict):
        return 0
    count = remote_data.get("files_failed")
    if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
        return count
    failed = remote_data.get("failed_files")
    return len(failed) if isinstance(failed, list) else 0


def _source_ocr(row: dict) -> Optional[dict]:
    """What a source's remote OCR was billed (``metadata.ocr``), for the listing.

    Args:
        row: A ``sources`` row.

    Returns:
        ``{pages, cost_usd, last_run_at}`` of the last ingest or sync that
        was billed OCR, and ``{period_start, period_pages, period_cost_usd}``,
        the running total of the current quota window (zero once the stored
        one is an earlier window's); ``None`` for a source never billed OCR.
    """
    from docsgpt.parser.file.ocr_usage import source_ocr_view

    metadata = row.get("metadata")
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            return None
    if not isinstance(metadata, dict):
        return None
    return source_ocr_view(metadata.get("ocr"))


def _sync_paused(row: dict) -> Optional[dict]:
    """Why a source's scheduled sync is skipped, from ``metadata.sync_paused``: ``{reason, since}``, or None.

    The sync worker sets the flag on a team source when nobody may pay for
    its scheduled sync and clears it once someone can; only those two keys
    leave the server. A sync that failed in a way that would repeat (or too
    often) sets it too (``docsgpt/parser/sync_health.py``): that pause also
    carries ``detail``, the numbers that say why (``limit``, ``tokens``,
    ``files``, ``file``, ``ocr``, ``count``, ``error``), and for a pause
    after repeated failures ``retry_at``, when the source's schedule tries
    it again. A flag of an unexpected shape still reads as paused.

    Args:
        row: A ``sources`` row.

    Returns:
        ``{"reason": str | None, "since": str | None}`` while the flag is
        set, with ``detail`` for a pause after failures; else None.
    """
    from docsgpt.parser.sync_health import pause_view

    metadata = _metadata(row)
    if metadata.get("sync_paused") is None:
        return None
    flag = metadata["sync_paused"]
    flag = flag if isinstance(flag, dict) else {}
    view = pause_view(flag, source_id=row.get("id"), frequency=row.get("sync_frequency"))
    return view or {"reason": flag.get("reason"), "since": flag.get("since")}


def _metadata(row: dict) -> dict:
    """A source row's operational state (``metadata``) as a dict (its legacy JSON text read); ``{}`` otherwise."""
    return SourceOperationalState.parse(row.get("metadata")).as_dict()


_INGEST_LIMIT_KEYS = ("state", "indexed_files", "total_files", "skipped_files", "indexed_tokens", "limit", "at")
_OCR_SKIPPED_KEYS = ("reason", "files", "since")


def _ingest_limit(row: dict) -> Optional[dict]:
    """A partly indexed source's limit state (``metadata.ingest_limit``), for the listing.

    Args:
        row: A ``sources`` row.

    Returns:
        ``{state: "partial", indexed_files, total_files, skipped_files,
        indexed_tokens, limit, at}`` while files are left out as over the
        source's token limit; None when everything fits.
    """
    stored = _metadata(row).get("ingest_limit")
    if not isinstance(stored, dict) or stored.get("state") != "partial":
        return None
    return {key: stored.get(key) for key in _INGEST_LIMIT_KEYS}


def _ocr_skipped(row: dict) -> Optional[dict]:
    """The files of a source waiting for OCR (``metadata.ocr_skipped``), for the listing.

    Args:
        row: A ``sources`` row.

    Returns:
        ``{reason: "budget" | "no_payer" | "off", files, since}`` while OCR
        was not run for some of its files; None otherwise.
    """
    stored = _metadata(row).get("ocr_skipped")
    if not isinstance(stored, dict) or not stored.get("files"):
        return None
    return {key: stored.get(key) for key in _OCR_SKIPPED_KEYS}


def _s3_skipped(row: dict) -> dict:
    """Return only the S3 skip counts. The detail route pages through the names separately."""
    if row.get("type") != "s3":
        return {}
    stored = _metadata(row).get("s3_skipped")
    if not isinstance(stored, dict) or not stored.get("files") or _is_wiki(row):
        # An open source merges a refreshed row into the previous one.
        return {"s3_skipped": None}
    return {"s3_skipped": {key: stored.get(key, 0) for key in ("files", "retained")}}


def _ocr_language_warning(row: dict) -> Optional[dict]:
    """Return the affected relative paths and language codes, without internal diagnostics."""
    stored = _metadata(row).get("ocr_language_warning")
    warning = public_warning(stored)
    if not warning or not isinstance(stored.get("files"), list):
        return None
    files = [
        name for name in stored["files"]
        if isinstance(name, str) and name and not name.startswith(("/", "\\"))
        and ".." not in name.replace("\\", "/").split("/")
    ]
    return {**warning, "files": files} if files else None


def _with_access(
    entry: dict,
    access: Optional[str],
    switches: Optional[dict],
    workspace: Optional[Workspace] = None,
    received: Optional[dict] = None,
) -> dict:
    """Add ``access`` + ``allowed_actions`` to a listed source row.

    The source's behaviour ``config`` is cut down to its ``kind`` when the
    caller's role may not ``view_config`` (a viewer when the owner turned
    ``viewers_can_see_config`` off). ``kind`` stays because the UI needs it to
    pick the wiki / graph view.

    Args:
        entry: The row as the list endpoint builds it.
        access: ``owner`` / ``editor`` / ``viewer`` (a personal row).
        switches: The source's owner switches (``settings_many`` output; a personal row).
        workspace: The team workspace a team row is listed in; its role decides, switches don't apply.
        received: For a source another team shares with that workspace, its access payload
            (``received_into``); it decides instead of the role, and the row is filed in no tree here.

    Returns:
        dict: ``entry`` with the access payload merged in.
    """
    if received is not None:
        payload = received
        entry.update({"folder_id": None, "folder_path": []})
    elif workspace is not None and workspace.is_team:
        payload = payload_for(
            "source", None, None, team_id=workspace.team_id, team_role=workspace.role,
            policy=workspace.outside_policy,
        )
    else:
        payload = payload_for("source", access, switches)
    if "view_config" not in payload["allowed_actions"]:
        config = entry.get("config")
        if config is not None:
            entry["config"] = {"kind": (config or {}).get("kind", "classic")}
    entry.update(payload)
    return entry


#: The ``kind`` filter of the paginated listing; ``all`` first.
SOURCE_KINDS = ("all", "files", "websites", "synced", "wikis", "shared")

#: The ``usage`` filter of the paginated listing.
USAGE_FILTERS = ("all", "in_use", "unused")

#: The ``origin`` filter of the paginated listing: the workspace owner's sources, others shared ones, or both.
ORIGIN_FILTERS = ("all", "own", "shared")

def source_kind(row: dict) -> str:
    """Which of the content kinds a source is: ``wikis``, ``websites``, ``synced`` or ``files``.

    Mirrors the frontend (``settings/sourceKinds.ts``) so the counts the
    listing returns match the filter the UI draws. The four kinds partition
    the sources; a source matching more than one takes the first that fits:

    1. ``wikis``: ``config.kind`` is ``wiki`` or the type is ``wiki``
       (``isWikiSource``). A wiki never syncs, whatever schedule it kept.
    2. ``websites``: a Website source, or one made by the url, crawler or
       sitemap loaders (the rows that carry a ``website`` summary). A
       website on a schedule stays a website.
    3. ``synced``: content from a connection or a schedule
       (``isSyncedSource``): a ``connection_id``, a ``connector*`` type, or a
       ``sync_frequency`` other than ``never``.
    4. ``files``: everything else: uploads, a graph source, a remote loader
       that never syncs.

    ``shared`` is not one of them: it cuts across the four (a team's file is
    both ``files`` and ``shared``), see :func:`matches_kind`.

    Args:
        row: A ``sources`` row; only ``type``, ``config``, ``remote_data``,
            ``sync_frequency`` and ``connection_id`` are read.

    Returns:
        str: The kind.
    """
    try:
        is_wiki = _is_wiki(row)
    except Exception:  # noqa: BLE001 - an unreadable config is not a wiki
        is_wiki = False
    if is_wiki or row.get("type") == "wiki":
        return "wikis"
    try:
        is_website = config_from_legacy(row.get("type"), row.get("remote_data")) is not None
    except Exception:  # noqa: BLE001 - as in _website_summary, a bad row is not a website
        is_website = False
    if is_website:
        return "websites"
    frequency = row.get("sync_frequency")
    if row.get("connection_id") or str(row.get("type") or "").startswith("connector") or (
        frequency and frequency != "never"
    ):
        return "synced"
    return "files"


def matches_kind(kind: str, content_kind: str, shared: bool) -> bool:
    """Whether a source passes the listing's ``kind`` filter.

    Args:
        kind: The filter, one of :data:`SOURCE_KINDS`.
        content_kind: The source's :func:`source_kind`.
        shared: Whether a team shares the source with the caller (they don't own it).

    Returns:
        bool: True for ``all``; for ``shared``, the team's sources of any
        kind; otherwise the sources of that content kind, own and shared.
    """
    if kind == "all":
        return True
    if kind == "shared":
        return shared
    return content_kind == kind


def matches_usage(usage: str, in_use: bool) -> bool:
    """Whether a source passes the listing's ``usage`` filter (``all``, ``in_use`` or ``unused``)."""
    return usage == "all" or (usage == "in_use") == in_use


@sources_ns.route("/sources")
class CombinedJson(Resource):
    @api.doc(description="Provide JSON file with combined available indexes")
    def get(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        # Only ingested sources are listed. There is no synthetic "Default"
        # entry: "no source" is expressed by an empty selection on the client,
        # and the answer path treats a missing source as "skip retrieval".
        data = []

        try:
            with db_readonly() as conn:
                try:
                    workspace = request_workspace(user, conn)
                except WorkspaceError as err:
                    return err.response()
                repo = SourcesRepository(conn)
                if workspace.is_team:
                    # The team's own sources, each with the caller's team role, then those other teams share
                    # with it; no grants count.
                    team_shared: dict = {}
                    received = received_into(conn, workspace, "source")
                    rows = repo.list_for_user(workspace.owner_id, received_ids=list(received))
                    indexes = [r for r in rows if str(r.get("user_id")) == workspace.owner_id]
                    shared_sources = [r for r in rows if str(r.get("user_id")) != workspace.owner_id]
                    switches: dict = {}
                else:
                    received = {}
                    # Sources shared with the caller's teams — surfaced here so they
                    # are attachable to the member's own agents (direct sharing).
                    # One query for both, so the team's rows carry ``ingest_status`` too.
                    team_shared = visible_with_access(conn, user, "source")
                    rows = repo.list_for_user(user, extra_ids=list(team_shared))
                    indexes = [r for r in rows if str(r.get("user_id")) == str(user)]
                    owned_ids = {str(i["id"]) for i in indexes}
                    shared_sources = [r for r in rows if str(r["id"]) not in owned_ids]
                    shared_ids = [str(r["id"]) for r in shared_sources]
                    switches = settings_many(conn, "source", [*owned_ids, *shared_ids])
                filing = SourceFiling(conn, workspace.owner_id)
                creators = creator_payloads(conn, user, [*indexes, *shared_sources])
                sync_pauses = connection_sync_pauses(conn, [*indexes, *shared_sources], workspace.owner_id)
            # list_for_user sorts by created_at DESC; legacy shape sorted by
            # "date" DESC. Both are monotonic on creation so the ordering is
            # equivalent for dev; re-sort defensively.
            indexes = sorted(
                indexes, key=lambda r: r.get("date") or r.get("created_at") or "",
                reverse=True,
            )

            def _source_entry(index, *, ownership="user", team_access=None):
                provider = _get_provider_from_remote_data(index.get("remote_data"))
                entry = {
                    "id": str(index["id"]),
                    "name": index.get("name"),
                    "location": "local",
                    **record_fields(index),
                    "syncFrequency": index.get("sync_frequency", ""),
                    "provider": provider,
                    "type": index.get("type", "file"),
                    # Lenient read (D7): always emit a fully-defaulted config so
                    # the frontend edit modal can pre-fill from a legacy {} row.
                    "config": SourceConfig.parse(index.get("config")).model_dump(),
                    "ownership": ownership,
                    "team_access": team_access,
                    # Which account a source syncs from stays with the workspace that owns it.
                    "connectionId": _connection_id(index) if ownership == "user" else None,
                    # As in the paginated listing: citation links fall back
                    # to this list, and a website source opens as one.
                    "website": _website_summary(index),
                    "files": _file_count(index),
                    # No files to copy: a wiki conversion enables it in place, which its editors may do.
                    "blank": _source_is_blank(index),
                    # As in the paginated listing (SourcesRepository.list_for_user).
                    "ingestStatus": index.get("ingest_status"),
                    "sync_paused": sync_pauses.get(str(index["id"])) or _sync_paused(index),
                    # Files the last sync could not read; the next sync retries them.
                    "filesFailed": _files_failed(index),
                    # What its remote OCR was billed: the last run, and this period.
                    "ocr": _source_ocr(index),
                    # Partly indexed (its token limit), and files waiting for OCR.
                    "ingest_limit": _ingest_limit(index),
                    "ocr_skipped": _ocr_skipped(index),
                    **_s3_skipped(index),
                    "ocr_language_warning": _ocr_language_warning(index),
                    # The caller's own filing: folder_id and its path, top-level folder first.
                    **filing.fields(index["id"]),
                    "created_by": created_by_payload(index, creators),
                }
                return _with_access(
                    entry,
                    "owner" if ownership == "user" else team_access,
                    switches.get(str(index["id"])),
                    workspace,
                    received.get(str(index["id"]).lower()) if ownership != "user" else None,
                )

            for index in indexes:
                data.append(_source_entry(index))
            for index in shared_sources:
                data.append(
                    _source_entry(
                        index,
                        ownership="team",
                        team_access=team_shared.get(str(index["id"])) or ("viewer" if received else None),
                    )
                )
            data = filter_listing(request, "sources", data)
            with db_readonly() as conn:
                attach_used_by(
                    conn, user, "source", data,
                    deletable_ids=deletable_ids_of(data), agent_allowlist=used_by_agent_allowlist(request),
                )
        except Exception as err:
            current_app.logger.error(f"Error retrieving sources: {err}", exc_info=True)
            return make_response(jsonify({"success": False}), 400)
        return make_response(jsonify(data), 200)


@sources_ns.route("/sources/paginated")
class PaginatedSources(Resource):
    @api.doc(
        description=(
            "Get sources with pagination, sorting and filtering. Each row carries ``used_by`` "
            "(the agents using it) and the caller's filing (``folder_id``, ``folder_path`` "
            "[{id, name}] from the top-level folder down) and ``sync_paused`` ({reason, since} while a team "
            "source's scheduled sync is skipped for want of a payer; {reason, until, left_team, connection_id} "
            "while the team connection it reads through is paused; {reason, since, detail} while its sync is "
            "paused after failing in a way that would repeat (too_many_files, too_many_tokens, "
            "too_big_estimated, nothing_fits, ocr_refused) or too often (repeated_failures, with detail.retry_at: "
            "when its schedule tries it again, at its first scheduled sync after the wait), until Sync now, a "
            "changed selection or a raised limit resumes it; else null), ``filesFailed`` (how many "
            "files a connector source's last sync could not read; its next sync retries them), ``ocr`` "
            "(what its remote OCR was billed: {pages, cost_usd, last_run_at} of the last ingest or sync, "
            "{period_start, period_pages, period_cost_usd} for the current quota window; null when none "
            "was), ``ingest_limit`` ({state: partial, indexed_files, total_files, skipped_files, "
            "indexed_tokens, limit, at} while files are left out as over the source's token limit; else null) "
            "and ``ocr_skipped`` ({reason: budget | no_payer | off, files, since} while files wait for OCR that "
            "may not run, or that the source has turned off; else null). ``ocr_language_warning`` lists the "
            "affected files and unavailable or unverified Tesseract packs. ``blank`` is true for a source with no "
            "files, which a wiki conversion enables in place (its editors may), not copies. ``kind_counts`` "
            "counts every "
            "kind with the "
            "search and usage filters applied; ``usage_counts`` counts all/in_use/unused with the search "
            "and kind filters applied. Both follow ``origin``; ``origin_counts`` counts own/shared with the "
            "search, kind and usage filters applied. With ``folder``, the counts and ``subtree_total`` cover "
            "the folder's whole subtree, while ``total``/``totalPages`` describe the listed rows."
        ),
        params={
            "page": "Page number, from 1",
            "rows": "Rows per page",
            "sort": "date (default; last_synced_at is the same), name, tokens, type, created_at or updated_at",
            "order": "asc or desc (default)",
            "search": "Substring of the name, case-insensitive",
            "kind": (
                "all (default), files, websites, synced, wikis, or shared (sources a team shares "
                "with the caller, of any kind)"
            ),
            "usage": "all (default), in_use (some agent uses it) or unused",
            "origin": (
                "all (default), own (the workspace's own sources) or shared (in Personal, sources a team shares "
                "with the caller; in a team, sources other teams share with it)"
            ),
            "folder": (
                "root, or one of the caller's source folders: counts cover that folder and every folder "
                "under it (root: everything). Omitted: no folder scoping"
            ),
            "direct": (
                "true lists only the sources filed directly in ``folder`` (root: the unfiled ones); "
                "false (default) lists its whole subtree"
            ),
        },
    )
    def get(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        sort_field = request.args.get("sort", "date")
        sort_order = request.args.get("order", "desc")
        page = max(1, int(request.args.get("page", 1)))
        rows_per_page = max(1, int(request.args.get("rows", 10)))
        search_term = request.args.get("search", "").strip() or None
        kind = request.args.get("kind", "all").strip() or "all"
        usage = request.args.get("usage", "all").strip() or "all"
        origin = request.args.get("origin", "all").strip() or "all"
        if kind not in SOURCE_KINDS or usage not in USAGE_FILTERS or origin not in ORIGIN_FILTERS:
            return error_response(
                f"kind must be one of {', '.join(SOURCE_KINDS)}; usage one of {', '.join(USAGE_FILTERS)}; "
                f"origin one of {', '.join(ORIGIN_FILTERS)}",
                400,
                code="invalid_filter",
            )
        folder_param = (request.args.get("folder") or "").strip() or None
        direct_raw = (request.args.get("direct") or "false").strip().lower()
        if direct_raw not in ("true", "false"):
            return error_response("direct must be true or false", 400, code="invalid_filter")
        direct = direct_raw == "true"

        try:
            with db_readonly() as conn:
                try:
                    workspace = request_workspace(user, conn)
                except WorkspaceError as err:
                    return err.response()
                # Whose rows are listed: the caller's in Personal, the team's principal's in a team.
                scope_owner = workspace.owner_id
                repo = SourcesRepository(conn)
                if workspace.is_team:
                    # A team's own sources, and those other teams share with it: no grant brings anything
                    # into a team list.
                    team_shared: dict = {}
                    received = received_into(conn, workspace, "source")
                    extra_ids = []
                else:
                    # Include sources shared with the caller's teams so the settings
                    # list matches the /api/sources dropdown. Unioned into the query
                    # by id so count/sort/search/pagination stay correct.
                    team_shared = visible_with_access(conn, user, "source")
                    received = {}
                    extra_ids = list(team_shared.keys())
                received_ids = list(received)
                # Kind and usage are judged in Python over every row the search
                # matches (light columns only); the window is then read in SQL,
                # narrowed to the ids that pass, so sorting and paging stay there.
                filing = SourceFiling(conn, scope_owner)
                # ``subtree``: the folders whose sources count (None: every source).
                subtree: Optional[set] = None
                if folder_param and folder_param != "root":
                    folder_key = folder_param.lower()
                    if folder_key not in filing.paths:
                        return folder_error(404, "folder_not_found", "Folder not found")
                    subtree = subtree_ids(filing.folders, folder_key)
                facets = repo.list_facets_for_user(
                    scope_owner, search_term=search_term, extra_ids=extra_ids, received_ids=received_ids
                )
                if subtree is not None:
                    facets = [row for row in facets if filing.folder_of(row["id"]) in subtree]
                ids = [str(row["id"]) for row in facets]
                if workspace.is_team:
                    actions = workspace_allowed_actions("source", workspace.role, policy=workspace.outside_policy)
                    # Never a source another team shares: the team may not delete it.
                    deletable = [i for i in ids if i.lower() not in received] if "delete" in actions else []
                else:
                    deletable = deletable_row_ids(conn, user, "source", facets, team_shared)
                used_by = used_by_many(
                    conn, user, "source", ids,
                    deletable_ids=deletable,
                    agent_allowlist=used_by_agent_allowlist(request),
                )
                kind_counts = dict.fromkeys(SOURCE_KINDS, 0)
                usage_counts = dict.fromkeys(USAGE_FILTERS, 0)
                origin_counts = {"own": 0, "shared": 0}
                matching: list[str] = []
                subtree_total = 0
                for row in facets:
                    sid = str(row["id"])
                    content_kind = source_kind(row)
                    shared = str(row.get("user_id")) != str(scope_owner)
                    in_use = is_in_use(used_by.get(sid))
                    kind_ok = matches_kind(kind, content_kind, shared)
                    usage_ok = matches_usage(usage, in_use)
                    if kind_ok and usage_ok:
                        origin_counts["shared" if shared else "own"] += 1
                    # The other counts and the rows describe the chosen origin only.
                    if origin != "all" and shared != (origin == "shared"):
                        continue
                    if usage_ok:
                        for name in SOURCE_KINDS:
                            kind_counts[name] += matches_kind(name, content_kind, shared)
                    if kind_ok:
                        for name in USAGE_FILTERS:
                            usage_counts[name] += matches_usage(name, in_use)
                    if kind_ok and usage_ok:
                        subtree_total += 1
                        if direct and folder_param:
                            # Directly in the folder; at the root, not in any folder.
                            target = None if folder_param == "root" else folder_param.lower()
                            if filing.folder_of(sid) != target:
                                continue
                        matching.append(sid)
                scoped = subtree is not None or (folder_param == "root" and direct)
                filtered = kind != "all" or usage != "all" or origin != "all" or scoped
                total_documents = len(matching)
                # Prior in-Python implementation returned ``totalPages = 1``
                # for empty result sets (``max(1, ceil(0/rows))``); we
                # preserve that contract so the frontend pager stays stable.
                total_pages = max(1, math.ceil(total_documents / rows_per_page))
                effective_page = min(page, total_pages)
                offset = (effective_page - 1) * rows_per_page
                window = repo.list_for_user(
                    scope_owner,
                    limit=rows_per_page,
                    offset=offset,
                    search_term=search_term,
                    sort_field=sort_field,
                    sort_order=sort_order,
                    extra_ids=extra_ids,
                    only_ids=matching if filtered else None,
                    received_ids=received_ids,
                )
                switches = settings_many(
                    conn, "source", [str(doc["id"]) for doc in window]
                )
                creators = creator_payloads(conn, user, window)
                sync_pauses = connection_sync_pauses(conn, window, workspace.owner_id)

            paginated_docs = []
            for doc in window:
                provider = _get_provider_from_remote_data(doc.get("remote_data"))
                # Owner vs team-shared: a row in the window is the caller's own
                # when its user_id matches; otherwise it arrived via extra_ids.
                owned = str(doc.get("user_id")) == str(scope_owner)
                entry = {
                    "id": str(doc["id"]),
                    "name": doc.get("name", ""),
                    "location": "local",
                    **record_fields(doc),
                    "syncFrequency": doc.get("sync_frequency", ""),
                    "provider": provider,
                    "type": doc.get("type", "file"),
                    # Lenient read (D7): always emit a fully-defaulted
                    # config so the edit modal can pre-fill, even for a
                    # legacy {} row.
                    "config": SourceConfig.parse(
                        doc.get("config")
                    ).model_dump(),
                    # Derived in SourcesRepository.list_for_user.
                    "ingestStatus": doc.get("ingest_status"),
                    "ownership": "user" if owned else "team",
                    "team_access": (
                        None if owned else team_shared.get(str(doc["id"])) or ("viewer" if received else None)
                    ),
                    # Which account a source syncs from stays with the workspace that owns it.
                    "connectionId": _connection_id(doc) if owned else None,
                    "website": _website_summary(doc),
                    "files": _file_count(doc),
                    # No files to copy: a wiki conversion enables it in place, which its editors may do.
                    "blank": _source_is_blank(doc),
                    # A team source's sync skipped for want of a payer: its team connection's
                    # pause, derived now, else the scheduler's flag.
                    "sync_paused": sync_pauses.get(str(doc["id"])) or _sync_paused(doc),
                    # Files the last sync could not read; the next sync retries them.
                    "filesFailed": _files_failed(doc),
                    # What its remote OCR was billed: the last run, and this period.
                    "ocr": _source_ocr(doc),
                    # Partly indexed (its token limit), and files waiting for OCR.
                    "ingest_limit": _ingest_limit(doc),
                    "ocr_skipped": _ocr_skipped(doc),
                    **_s3_skipped(doc),
                    "ocr_language_warning": _ocr_language_warning(doc),
                    "used_by": used_by.get(str(doc["id"])) or empty_usage(),
                    **filing.fields(doc["id"]),
                    "created_by": created_by_payload(doc, creators),
                }
                paginated_docs.append(
                    _with_access(
                        entry,
                        "owner" if owned else team_shared.get(str(doc["id"])),
                        switches.get(str(doc["id"])),
                        workspace,
                        None if owned else received.get(str(doc["id"]).lower()),
                    )
                )
            response = {
                "total": total_documents,
                "totalPages": total_pages,
                "currentPage": effective_page,
                "paginated": paginated_docs,
                "kind_counts": kind_counts,
                "usage_counts": usage_counts,
                "origin_counts": origin_counts,
                "workspace": workspace.payload(),
            }
            if folder_param:
                response["subtree_total"] = subtree_total
            return make_response(jsonify(response), 200)
        except Exception as err:
            current_app.logger.error(
                f"Error retrieving paginated sources: {err}", exc_info=True
            )
            return make_response(jsonify({"success": False}), 400)


def delete_source(owner: str, doc: dict, *, actor: Optional[str] = None, raise_busy: bool = False) -> bool:
    """Delete a source's index, stored files and row, holding its index lock. Returns whether it worked.

    A sync or a Website page change loads the index and saves the whole of
    it under the source's index lock; a delete made meanwhile would see its
    index saved again afterwards, and kept in storage for good. So the delete
    waits a few seconds for such a job, and the row goes before the lock is
    released, so a job queued meanwhile finds no source.

    A source with stored files is deleted holding its folder's lock as well:
    another source may keep its files there, and be deleted at the same time.

    Args:
        owner: The source's owner; the row is deleted as them.
        doc: The source row, already authorised for the caller.
        actor: Who asked for the delete (a team editor, say), when not the
            owner. Recorded on the audit event.
        raise_busy: Raise ``SourceBusy`` when another job holds the source
            past the wait, instead of returning False.

    Raises:
        SourceBusy: With ``raise_busy``, when another job holds the source; nothing was deleted.
    """
    folder = doc.get("file_path")
    try:
        with edit_lock(str(doc["id"])), _source_files_lock(folder) if folder else nullcontext():
            return _delete_source_unlocked(owner, doc, actor=actor)
    except (SourceBusy, SourceFilesBusy) as err:
        if raise_busy:
            raise SourceBusy(str(err)) from err
        current_app.logger.warning(f"Source {doc['id']} is busy; it was not deleted")
        return False
    except Exception as err:
        current_app.logger.error(f"Error locking source {doc['id']} for its delete: {err}", exc_info=True)
        return False


def _delete_stored_files(storage, file_path: str) -> None:
    """Delete a source's stored files: everything in its folder, or its one file.

    Raises:
        OSError: A file is still stored. The folder is listed again to tell:
            ``delete_file`` also answers ``False`` for a file already gone.
    """
    if storage.is_directory(file_path):
        for path in storage.list_files(file_path):
            storage.delete_file(path)
        left = len(storage.list_files(file_path))
    else:
        left = int(storage.delete_file(file_path) is False and storage.file_exists(file_path))
    if left:
        raise OSError(f"{left} files of {file_path} could not be removed from storage")


def _delete_source_unlocked(owner: str, doc: dict, *, actor: Optional[str] = None) -> bool:
    """``delete_source``'s work, run holding the source's index lock.

    Files that another source shares (see ``SourcesRepository.shares_file_path``)
    are kept, and go with the last source that uses them. The caller holds the
    folder's lock too, so of two such sources deleted at once the second sees
    the first one gone.

    Args:
        owner: The source's owner.
        doc: The source row.
        actor: Who asked for the delete, when not the owner.

    Returns:
        Whether it worked.
    """
    actor = actor or owner
    storage = StorageCreator.get_storage()
    resolved_id = str(doc["id"])
    source_id = resolved_id
    file_path = doc.get("file_path")
    files_shared = False

    try:
        # Asked first: when it can't be told, nothing is deleted.
        if file_path:
            with db_readonly() as conn:
                files_shared = SourcesRepository(conn).shares_file_path(resolved_id, file_path)
        store_class = VectorCreator.store_class(settings.VECTOR_STORE)
        if store_class.builds_index_files():
            # The stored index files that exist (FAISS: older sources have only the legacy index.pkl).
            store_class.delete_index_files(storage, resolved_id)
        else:
            vectorstore = VectorCreator.create_vectorstore(
                settings.VECTOR_STORE,
                source_id=source_id,
                embeddings_key=settings.EMBEDDINGS_KEY,
            )
            vectorstore.delete_index()
            # And what a rebuild of it left under its staging id.
            discard_staged_index(resolved_id)
        if file_path and not files_shared:
            _delete_stored_files(storage, file_path)
    except FileNotFoundError:
        pass
    except Exception as err:
        current_app.logger.error(
            f"Error deleting files and indexes: {err}", exc_info=True
        )
        return False
    try:
        from docsgpt.worker import move_waiting_agents_before_delete

        with db_session() as conn:
            # A wiki copy's agent move that still waits on this source would
            # find its agents emptied (ON DELETE SET NULL): make it first.
            move_waiting_agents_before_delete(conn, resolved_id)
            # The AFTER DELETE trigger drops the source's team grants; the
            # owner switches have no FK, so clear them here.
            SourcesRepository(conn).delete(resolved_id, owner)
            delete_settings(conn, "source", resolved_id)
            record_event(
                conn,
                "source.deleted",
                actor=actor,
                source_id=resolved_id,
                name=doc.get("name"),
                owner=owner if owner != actor else None,
            )
    except Exception as err:
        current_app.logger.error(
            f"Error deleting source row: {err}", exc_info=True
        )
        return False
    _delete_source_graph(resolved_id)
    return True


def _delete_source_graph(source_id: str) -> None:
    """Delete a deleted source's graph rows, tombstones included. Best effort.

    The graph tables have no foreign key to ``sources``; what a failure here
    leaves behind, the orphan sweep (``cleanup_orphaned_graphs``) removes.

    Args:
        source_id: The deleted source.
    """
    if not graphrag_available():
        return
    try:
        from docsgpt.graphrag.store import GraphStore

        store = GraphStore()
        try:
            store.delete_by_source(source_id, keep_tombstones=False)
        finally:
            store.close()
    except Exception as err:
        current_app.logger.warning(
            f"Could not delete the graph of deleted source {source_id}; the orphan sweep will: {err}",
        )


@sources_ns.route("/delete_old")
class DeleteOldIndexes(Resource):
    @api.doc(
        description=(
            "Deletes a source: its index, stored files and row. 409 (code source_busy) while a sync or "
            "page change on the source runs; nothing is deleted."
        ),
        params={"source_id": "The source ID to delete"},
    )
    def get(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        source_id = request.args.get("source_id")
        if not source_id:
            return make_response(
                jsonify({"success": False, "message": "Missing required fields"}), 400
            )
        # Owner-only unless the owner turned ``editors_can_delete`` on; the
        # row is deleted as the owner either way.
        try:
            with db_readonly() as conn:
                doc, ra = load_source(conn, source_id, user, "delete")
        except AccessDenied as err:
            return denied_response(err)
        except Exception as err:
            current_app.logger.error(f"Error looking up source: {err}", exc_info=True)
            return make_response(jsonify({"success": False}), 400)
        try:
            deleted = delete_source(ra.owner_id, doc, actor=user, raise_busy=True)
        except SourceBusy:
            return _sync_refusal(SOURCE_BUSY, "source_busy", 409)
        if not deleted:
            return make_response(jsonify({"success": False}), 400)
        return make_response(jsonify({"success": True}), 200)


@sources_ns.route("/combine")
class RedirectToSources(Resource):
    @api.doc(
        description="Redirects /api/combine to /api/sources for backward compatibility"
    )
    def get(self):
        return redirect("/api/sources", code=301)


def _team_connection_manage_refusal(conn, doc: dict, user: str) -> Optional[Response]:
    """The refusal when ``user`` may not change how a team's connection source syncs (Admins only), or None.

    Its schedule spends the allowance of the person who connected the
    account, so it is managed with the connection, not edited with the source.

    Args:
        conn: Open connection.
        doc: The source row.
        user: The caller.

    Returns:
        None for any other source, or an Admin; else the ``authorize_connection`` refusal.
    """
    from docsgpt.connectors.team import ConnectionDenied, authorize_connection

    row = _team_connection_of(conn, doc)
    if row is None or str(row.get("user_id")) != str(doc.get("user_id")):
        return None
    try:
        authorize_connection(conn, row["id"], user, "manage")
    except ConnectionDenied as err:
        return err.response()
    return None


@sources_ns.route("/manage_sync")
class ManageSync(Resource):
    manage_sync_model = api.model(
        "ManageSyncModel",
        {
            "source_id": fields.String(required=True, description="Source ID"),
            "sync_frequency": fields.String(
                required=True,
                description="Sync frequency (never, daily, weekly, monthly)",
            ),
        },
    )

    @api.expect(manage_sync_model)
    @api.doc(description="Manage sync frequency for sources")
    def post(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        data = request.get_json() or {}
        required_fields = ["source_id", "sync_frequency"]
        missing_fields = check_required_fields(data, required_fields)
        if missing_fields:
            return missing_fields
        source_id = data["source_id"]
        sync_frequency = data["sync_frequency"]

        if sync_frequency not in SYNC_FREQUENCIES:
            return _sync_refusal("Invalid frequency", "bad_sync_frequency")
        try:
            with db_session() as conn:
                # Owner or team editor; the write lands as the owner.
                doc, ra = load_source(conn, source_id, user, "edit")
                if sync_frequency != "never" and _is_wiki(doc):
                    return _sync_refusal(_WIKI_NO_SYNC, "wiki")
                refusal = _team_connection_manage_refusal(conn, doc, user)
                if refusal is not None:
                    return refusal
                SourcesRepository(conn).update(
                    str(doc["id"]), ra.owner_id, {"sync_frequency": sync_frequency}
                )
        except AccessDenied as err:
            return denied_response(err)
        except Exception as err:
            current_app.logger.error(
                f"Error updating sync frequency: {err}", exc_info=True
            )
            return make_response(jsonify({"success": False}), 400)
        return make_response(jsonify({"success": True}), 200)


@sources_ns.route("/sync_source")
class SyncSource(Resource):
    sync_source_model = api.model(
        "SyncSourceModel",
        {"source_id": fields.String(required=True, description="Source ID")},
    )

    @api.expect(sync_source_model)
    @api.doc(description="Trigger an immediate sync for a source")
    def post(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        data = request.get_json()
        required_fields = ["source_id"]
        missing_fields = check_required_fields(data, required_fields)
        if missing_fields:
            return missing_fields
        source_id = data["source_id"]
        # Resolve the owner to run the sync AS: ``user`` when they own the
        # source, the real owner when ``user`` holds a team ``editor`` grant
        # (re-sync is an editor-allowed write). Vector partitions are keyed by
        # source_id (owner-agnostic), so dispatching as the owner is correct.
        try:
            with db_readonly() as conn:
                doc, ra = load_source(conn, source_id, user, "edit")
                refusal = store_refusal(doc)
                if refusal is not None:
                    return refusal
                refusal = team_connection_sync_refusal(conn, doc, ra.owner_id, user)
        except AccessDenied as err:
            return denied_response(err)
        except Exception as err:
            current_app.logger.error(f"Error looking up source: {err}", exc_info=True)
            return _sync_refusal("Invalid source ID", "invalid_source")
        owner = ra.owner_id
        if _is_wiki(doc):
            return _sync_refusal(_WIKI_NO_SYNC, "wiki")
        if refusal is not None:
            return refusal
        source_type = doc.get("type", "")
        if source_type and source_type.startswith("connector"):
            return _sync_refusal("Connector sources must be synced via /api/connectors/sync", "connector_source")
        source_data = normalize_remote_data(source_type, doc.get("remote_data"))
        if not source_data:
            return _sync_refusal("Source is not syncable", "not_syncable")
        resume_paused_sync(str(doc["id"]), owner)
        try:
            task = sync_source.delay(
                source_data=source_data,
                job_name=doc.get("name", ""),
                user=owner,
                loader=source_type,
                sync_frequency=doc.get("sync_frequency", "never"),
                retriever="classic",
                doc_id=str(doc["id"]),
                # S3 and GitHub sources made from a connection read with its keys.
                connection_id=str(doc["connection_id"]) if doc.get("connection_id") else None,
                # The sync runs as the owner; its events also reach the caller.
                actor_id=user,
            )
        except Exception as err:
            current_app.logger.error(
                f"Error starting sync for source {source_id}: {err}",
                exc_info=True,
            )
            return make_response(jsonify({"success": False}), 400)
        return make_response(jsonify({"success": True, "task_id": task.id}), 200)


def resume_paused_sync(source_id: str, owner: str) -> None:
    """Lift a source's pause for failed syncs: a person asked for a sync. Never raises.

    The sync that follows runs whatever the pause was for, and pauses the
    source again if it fails the same way.

    Args:
        source_id: The source.
        owner: Its owner.
    """
    from docsgpt.parser.sync_health import clear_failure_pause

    try:
        with db_session() as conn:
            clear_failure_pause(conn, source_id, owner)
    except Exception:
        current_app.logger.warning("Could not lift the sync pause of source %s", source_id, exc_info=True)


_RECONNECT_TO_SYNC = "The owner needs to reconnect this source's account before it can be synced."
_CONNECTION_REMOVED = "This source's account connection was removed; connect the account again to sync it."
_CONNECTION_REMOVED_EDITOR = (
    "This source's account connection was removed; the owner needs to connect the account again to sync it."
)


def connector_selection(doc: dict) -> dict:
    """A connector source's stored selection (``remote_data``: provider, file and folder ids) as a dict.

    Args:
        doc: The source row.

    Returns:
        The selection; ``{}`` when it isn't a JSON object.
    """
    remote_data = doc.get("remote_data")
    if isinstance(remote_data, str):
        try:
            remote_data = json.loads(remote_data)
        except ValueError:
            return {}
    return remote_data if isinstance(remote_data, dict) else {}


def connector_sync_kwargs(doc: dict, owner: str, actor: str, selection: dict, connection_id: str) -> dict:
    """The ``ingest_connector_task`` kwargs that sync a connector source with ``connection_id``.

    Args:
        doc: The source row.
        owner: Its owner; the sync runs as them.
        actor: The caller, who also receives the sync's events (a team editor isn't the owner).
        selection: ``connector_selection(doc)``, naming its provider.
        connection_id: The connection the sync reads with.

    Returns:
        The task's kwargs.
    """
    return {
        "job_name": doc.get("name"),
        "user": owner,
        "source_type": selection["provider"],
        "connection_id": connection_id,
        "file_ids": selection.get("file_ids", []),
        "folder_ids": selection.get("folder_ids", []),
        "recursive": selection.get("recursive", True),
        "retriever": "classic",
        "operation_mode": "sync",
        "doc_id": str(doc["id"]),
        "sync_frequency": doc.get("sync_frequency") or "never",
        "actor_id": actor,
    }


def owner_connector_sync(conn, doc: dict, owner: str, actor: str) -> dict | Response:
    """A sync of a connector source with its own connection, queued without a browser naming one.

    A team editor's Sync now and a Reingest run as the owner, with the
    account the source names. A source that names none (its connection was
    removed) is refused: another of the owner's accounts would read the
    selection, and the sync would re-link the source to it. A team's source
    syncs through the team's connection for its Editors and up, and bills the
    caller (``actor``), while the account isn't paused.

    Args:
        conn: Open database connection.
        doc: The source row, whose selection names its provider.
        owner: Its owner.
        actor: The caller; the refusal's wording depends on whether it is the owner.

    Returns:
        ``connector_sync_kwargs``, or a 409: ``connection_missing``, or
        ``reconnect_needed`` when the owner must sign the connection in again,
        or ``connection_paused`` for a team's account that can't be used now;
        or a team connection refusal (``team_connection_sync_refusal``).
    """
    from docsgpt.connectors import service as connector_service

    connection_id = _connection_id(doc)
    if not connection_id:
        text = _CONNECTION_REMOVED if actor == owner else _CONNECTION_REMOVED_EDITOR
        return _sync_refusal(text, "connection_missing", 409)
    refusal = team_connection_sync_refusal(conn, doc, owner, actor)
    if refusal is not None:
        return refusal
    selection = connector_selection(doc)
    session = connector_service.owner_sync_connection(conn, owner, selection["provider"], connection_id)
    if session is None:
        return _sync_refusal(_RECONNECT_TO_SYNC, "reconnect_needed", 409)
    return connector_sync_kwargs(doc, owner, actor, selection, str(session["id"]))


class _Rebuild(NamedTuple):
    """How a source with no stored files is rebuilt: the task it queues, and a call that queues it.

    ``queue(task_id, idempotency_key)`` queues the task under ``task_id``
    (``None`` lets Celery pick one) and returns it. The key reaches a task
    that guards on one (a connector sync); ``sync_source`` takes none, so a
    repeated request is answered by the route's claim on it instead.
    """

    task_name: str
    queue: Callable[[Optional[str], str], Any]


def _remote_rebuild(
    doc: dict, owner: str, actor: str, *, store_rebuild: dict | None = None,
) -> Optional[_Rebuild] | Response:
    """How a source with no stored files is rebuilt instead of re-ingested: a sync of its stored config.

    Reingest re-reads the files a source keeps in storage; a Website,
    crawler or connector source keeps none, so its settings (a chunking
    change, say) take effect when its content is fetched again. The sync
    publishes ``source.ingest.*`` events (``operation: "sync"``) carrying its
    own ``task_id``, which the route returns as the reingest's.

    Args:
        doc: The source row, already authorised for the caller.
        owner: Its owner; the sync runs as them.
        actor: The caller, who also receives the sync's events (a team editor isn't the owner).

    Returns:
        The sync to queue (``_Rebuild``); a refusal (a connector source
        whose connection was removed, 409 ``connection_missing``, or whose
        owner must reconnect, 409 ``reconnect_needed``; a team's source whose
        team account is paused, 409 ``connection_paused``); or ``None`` when the
        source has nothing to sync, so the reingest task runs and reports that.
    """
    options = {"store_rebuild": store_rebuild} if store_rebuild else {}
    source_id = str(doc["id"])
    source_type = doc.get("type") or ""
    if source_type.startswith("connector"):
        if not connector_selection(doc).get("provider"):
            return None
        with db_readonly() as conn:
            connector_kwargs = owner_connector_sync(conn, doc, owner, actor)
        if isinstance(connector_kwargs, Response):
            return connector_kwargs
        return _Rebuild(
            "ingest_connector_task",
            lambda task_id, key: ingest_connector_task.apply_async(
                kwargs={**connector_kwargs, **options, "idempotency_key": key}, task_id=task_id,
            ),
        )
    source_data = normalize_remote_data(source_type, doc.get("remote_data"))
    if not source_data:
        return None
    with db_readonly() as conn:
        refusal = team_connection_sync_refusal(conn, doc, owner, actor)
    if refusal is not None:
        return refusal
    sync_kwargs = {
        **options,
        "source_data": source_data,
        "job_name": doc.get("name", ""),
        "user": owner,
        "loader": source_type,
        "sync_frequency": doc.get("sync_frequency") or "never",
        "retriever": "classic",
        "doc_id": source_id,
        "connection_id": _connection_id(doc),
        "actor_id": actor,
    }
    return _Rebuild("sync_source", lambda task_id, _key: sync_source.apply_async(kwargs=sync_kwargs, task_id=task_id))


class _KeyUnreadable(RuntimeError):
    """A reingest's key could not be read: whether a request with it already ran is not known."""


#: The ``idempotency_unavailable`` wording: a reingest's Idempotency-Key could not be looked up.
_KEY_UNREADABLE = "Could not check whether this request was already made; try again"


def _queued_reingest(key: str) -> Optional[str]:
    """The task a reingest queued under ``key`` runs or ran as, once the route claimed it or a worker took it.

    Args:
        key: The reingest's ``task_dedup`` key (``reingest_idempotency_key``).

    Returns:
        Its task id; None when no task took the key yet, or its run failed (a
        repeat runs it again).

    Raises:
        _KeyUnreadable: The key could not be read. Not the same as no task: a
            repeat that went on as a first request would remove the chunks
            added by hand since the first one.
    """
    try:
        with db_readonly() as conn:
            row = IdempotencyRepository(conn).get_task(key)
    except Exception as err:
        current_app.logger.warning(f"Could not read the reingest key {key}: {err}")
        raise _KeyUnreadable(key) from err
    if row is None or row.get("status") == "failed":
        return None
    return row.get("task_id")


#: Why a reingest asked to remove the chunks added by hand removed none of them. It goes out with the 200 that
#: queued the reingest as well as with the 400 and 503 that queued nothing, so it doesn't say which.
_MANUAL_NOT_REMOVED = (
    "The chunks added by hand could not be removed (the index could not be opened or listed). A reingest "
    "keeps the ones still there; remove them once it has run."
)


def _manual_left(left: int) -> str:
    """Why a reingest asked to remove the chunks added by hand left ``left`` of them (the store deleted fewer).

    Like ``_MANUAL_NOT_REMOVED`` it goes out whether or not the reingest was queued, so it doesn't say which.

    Args:
        left: How many of the chunks added by hand are still in the index.

    Returns:
        The ``manual_chunks_error`` text.
    """
    if left == 1:
        return "1 chunk added by hand could not be removed. A reingest keeps it; remove it once it has run."
    return f"{left} chunks added by hand could not be removed. A reingest keeps them; remove them once it has run."


@sources_ns.route("/sources/reingest")
class ReingestSource(Resource):
    reingest_source_model = api.model(
        "ReingestSourceModel",
        {
            "source_id": fields.String(required=True, description="Source ID"),
            "store_rebuild": fields.String(
                description="Confirm the store change offered by a chunking change in the source config response.",
            ),
            "remove_manual": fields.Boolean(
                required=False,
                description="With store_rebuild, agree to leave hand-added chunks in the previous store. "
                "Otherwise delete chunks added by hand (kept by default). 409 source_busy while "
                "a sync or an edit holds the source. They go before the reingest is queued, so the answer "
                "carries manual_chunks_removed, a failure to queue it included. When they can't be removed "
                "(the index can't be opened or listed) the reingest is queued all the same and keeps the ones "
                "still there; the answer then carries manual_chunks_error instead. When the store deletes only some, "
                "the answer carries both: how many went, and manual_chunks_error for the ones left. With an "
                "Idempotency-Key that can't be looked up, 503 idempotency_unavailable: nothing is removed or "
                "queued, and a retry with the same key is safe. One that can't be claimed once the chunks are "
                "gone answers the same 503 with manual_chunks_removed (or manual_chunks_error): nothing is queued.",
            ),
        },
    )

    @api.expect(reingest_source_model)
    @api.doc(
        description="Re-run ingestion for a source — e.g. to recover a "
        "stalled embed flagged by the reconciler, or to apply a chunking "
        "change. A source with no stored files (Website, crawler, connector) "
        "is synced from its stored config instead; either way the answer is "
        "``{success, task_id}`` and the task's source.ingest events carry that "
        "task_id. A source indexed in another store answers 409 vector_store_mismatch, and one whose store "
        "can't be checked yet 409 vector_store_unchecked. "
        "To confirm a full rebuild, pass store_rebuild from a chunking change in the source config response, "
        "and remove_manual=true if that response said has_manual_chunks. "
        "A connector source can be refused with a 409: code "
        "connection_missing when its connection was removed, reconnect_needed "
        "when the owner must sign it in again, connection_paused (with paused_for) when a team's account it "
        "reads through is paused. Honours an Idempotency-Key "
        "header: a repeat with the same key runs nothing new, and a rebuild's "
        "repeat, or the repeat of a reingest asked to remove the chunks added by hand (which removes none "
        "again), answers with the first request's task_id."
    )
    def post(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        data = request.get_json() or {}
        missing_fields = check_required_fields(data, ["source_id"])
        if missing_fields:
            return missing_fields
        source_id = data["source_id"]
        client_key, key_error = _read_idempotency_key()
        if key_error is not None:
            return key_error
        # Run the reingest AS the owner: ``user`` when they own the source,
        # the real owner when ``user`` holds a team ``editor`` grant (reingest
        # is an editor-allowed write). Vector partitions are keyed by source_id
        # (owner-agnostic), so dispatching as the owner is correct.
        try:
            with db_readonly() as conn:
                doc, ra = load_source(conn, source_id, user, "edit")
        except AccessDenied as err:
            return denied_response(err)
        except Exception as err:
            current_app.logger.error(
                f"Error looking up source: {err}", exc_info=True
            )
            return _sync_refusal("Invalid source ID", "invalid_source")
        owner = ra.owner_id
        resolved_source_id = str(doc["id"])
        # A wiki's pages are edited in place: neither a sync nor re-reading
        # the files it was converted from may replace them.
        if _is_wiki(doc):
            return _sync_refusal("A wiki is edited in place and can't be re-ingested.", "wiki")
        confirmation = None
        if "store_rebuild" in data:
            confirmation = {"token": data["store_rebuild"], "remove_manual": data.get("remove_manual") is True}
        refusal = store_refusal(doc, confirmation)
        if refusal is not None:
            return refusal
        options = {"store_rebuild": confirmation} if confirmation else {}
        rebuild = None
        if not doc.get("file_path"):
            # Nothing stored to read back: a Website, crawler or connector
            # source is rebuilt by syncing it with its stored config.
            rebuild = _remote_rebuild(doc, owner, user, **options)
            if isinstance(rebuild, Response):
                return rebuild
        # One key per request (or per client Idempotency-Key): a key per
        # source would replay the last completed reingest for 24h.
        idempotency_key = reingest_idempotency_key(owner, resolved_source_id, client_key)
        # A store change never deletes from the destination before the
        # rebuild. Its manual mark clears only when the new index is live.
        remove_manual = confirmation is None and data.get("remove_manual") is True
        # A client's repeat is answered with the first request's task, not a
        # second run: a rebuild's key is claimed here, before anything is
        # queued, and so is a reingest's that removes the hand-added chunks,
        # whose repeat must find it before a worker takes the task.
        claim = bool(client_key) and (rebuild is not None or remove_manual or confirmation is not None)
        task_name = rebuild.task_name if rebuild is not None else "reingest_source_task"
        claimed_task_id = None
        cached = None
        if claim and not remove_manual:
            claimed_task_id, cached = _claim_task_or_get_cached(idempotency_key, task_name)
            if cached is not None:
                return make_response(jsonify({"success": True, "task_id": cached["task_id"]}), 200)
        removed_manual = None
        manual_error = None
        if remove_manual:
            # D23: asked for, the chunks added by hand go first; by default a re-ingest keeps them.
            # With a client key, the key is looked up, the chunks removed and the
            # key claimed under one hold of the source's lock. Claimed only once
            # the chunks are gone: a key claimed before a removal that a busy
            # source then refuses would hand a repeat the id of a task never
            # queued. Looked up under the lock: a repeat that waited on it finds
            # the first request's claim and removes nothing, so chunks added
            # since stay. Looked up before the lock as well: the worker holds
            # it for the whole run, and a repeat sent meanwhile is answered
            # with the first request's task, not refused as busy. The task is
            # queued after the lock is released. A key that can't be read
            # answers 503 and removes nothing: a retry looks it up again. One
            # that can't be claimed once the chunks are gone answers 503 too,
            # with how many went, and queues nothing.
            try:
                queued = _queued_reingest(idempotency_key) if claim else None
            except _KeyUnreadable:
                return error_response(_KEY_UNREADABLE, 503, code="idempotency_unavailable")
            if queued:
                return make_response(jsonify({"success": True, "task_id": queued}), 200)
            try:
                with edit_lock(resolved_source_id):
                    queued = _queued_reingest(idempotency_key) if claim else None
                    if not queued:
                        try:
                            removed_manual = remove_manual_chunks(doc, lock_held=True)
                        except ManualChunksLeft as short:
                            current_app.logger.error(f"Removing the hand-added chunks of source {source_id}: {short}")
                            removed_manual, manual_error = short.removed, _manual_left(short.left)
                        except Exception as err:
                            # An index that can't be opened or listed is a reason to re-ingest: it is still queued.
                            current_app.logger.error(
                                f"Could not remove the hand-added chunks of source {source_id}: {err}", exc_info=True,
                            )
                            manual_error = _MANUAL_NOT_REMOVED
                        if claim:
                            try:
                                claimed_task_id, cached = _claim_task_or_get_cached(idempotency_key, task_name)
                            except Exception as err:
                                # The chunks are gone and nothing is queued: the answer says how many went, and a
                                # retry with the same key queues the reingest.
                                current_app.logger.error(
                                    f"Could not claim the reingest of source {source_id}: {err}", exc_info=True,
                                )
                                return error_response(
                                    _KEY_UNREADABLE, 503, code="idempotency_unavailable",
                                    **({"manual_chunks_removed": removed_manual} if removed_manual is not None else {}),
                                    **({"manual_chunks_error": manual_error} if manual_error else {}),
                                )
            except SourceBusy:
                return error_response(SOURCE_BUSY, 409, code="source_busy")
            except _KeyUnreadable:
                return error_response(_KEY_UNREADABLE, 503, code="idempotency_unavailable")
            if queued:
                return make_response(jsonify({"success": True, "task_id": queued}), 200)
            if cached is not None:
                # A request with the same key that removes nothing (it takes no lock) claimed it meanwhile: its
                # task runs.
                return make_response(jsonify({
                    "success": True, "task_id": cached["task_id"],
                    **({"manual_chunks_removed": removed_manual} if removed_manual is not None else {}),
                    **({"manual_chunks_error": manual_error} if manual_error else {}),
                }), 200)
        # Drop the stale chunk-progress row so the sources list stops
        # deriving a 'failed' status; reingest never rewrites it itself. A
        # rebuild goes through the embed loop, so an unfinished checkpoint is
        # reopened instead: the rebuild resumes it when the content chunks
        # the same way, and starts over otherwise.
        try:
            with db_session() as conn:
                progress = IngestChunkProgressRepository(conn)
                if rebuild is None or not progress.reopen(resolved_source_id):
                    progress.delete(resolved_source_id)
        except Exception as err:
            current_app.logger.warning(
                f"Could not clear ingest progress for {resolved_source_id}: "
                f"{err}",
                exc_info=True,
            )
        try:
            if rebuild is not None:
                task = rebuild.queue(claimed_task_id, idempotency_key)
            elif claimed_task_id is not None:
                # Under the claimed id: the worker's lease takes over the route's pending row.
                task = reingest_source_task.apply_async(kwargs={
                    **options,
                    "source_id": resolved_source_id,
                    "user": owner,
                    "idempotency_key": idempotency_key,
                    "actor_id": user,
                }, task_id=claimed_task_id)
            else:
                task = reingest_source_task.delay(
                    source_id=resolved_source_id,
                    user=owner,
                    idempotency_key=idempotency_key,
                    actor_id=user,
                    **options,
                )
        except Exception as err:
            current_app.logger.error(
                f"Error starting reingest for source {source_id}: {err}",
                exc_info=True,
            )
            if claimed_task_id is not None:
                # Nothing was queued: a retry with the same key runs.
                _release_claim(idempotency_key)
            # The chunks asked to go are gone already: the answer says so, and a retry only queues the reingest.
            return make_response(jsonify({
                "success": False,
                **({"manual_chunks_removed": removed_manual} if removed_manual is not None else {}),
                **({"manual_chunks_error": manual_error} if manual_error else {}),
            }), 400)
        try:
            with db_session() as conn:
                record_event(
                    conn,
                    "source.reingested",
                    actor=user,
                    source_id=resolved_source_id,
                    name=doc.get("name"),
                    # A team editor can reingest a source they do not own.
                    owner=owner if owner != user else None,
                    task_id=task.id,
                )
        except Exception as err:
            current_app.logger.warning(
                f"Could not audit reingest for {resolved_source_id}: {err}",
                exc_info=True,
            )
        return make_response(jsonify({
            "success": True, "task_id": task.id,
            **({"manual_chunks_removed": removed_manual} if removed_manual is not None else {}),
            **({"manual_chunks_error": manual_error} if manual_error else {}),
        }), 200)


def _manual_chunk_counts(doc: dict, structure: Any) -> Optional[Dict[str, int]]:
    """The source's hand-added chunk counts (:func:`manual_chunk_counts`), or None when they can't be read.

    Read from the source's ``manual_chunks`` mark: a source without it holds
    none, and a mark listing its chunks is counted without reading the
    index. A mark kept as a plain ``true`` is upgraded from the index once
    (:func:`_upgrade_manual_mark`); an index that can't be read gives None:
    unknown, not none.
    """
    state = SourceOperationalState.parse(doc.get("metadata"))
    if isinstance(state.manual_chunks, list):
        entries: Optional[List[Any]] = state.manual_chunks
    elif state.manual_chunks:
        entries = None if source_store.mismatch(doc) else _upgrade_manual_mark(doc)
    else:
        entries = []
    return manual_chunk_counts(entries, structure) if entries is not None else None


def _stored_manual_chunk_counts(doc: dict) -> Optional[Dict[str, int]]:
    """The source's hand-added chunk counts from its ``manual_chunks`` mark alone, never its index.

    For a request whose answer must not wait on the index: a mark kept as a
    plain ``true`` gives None (unknown, not none) and stays for
    :func:`_upgrade_manual_mark`, which the file tree's open runs. A mark
    that can't be counted gives None too, logged.

    Args:
        doc: The source row.

    Returns:
        ``{"total", "unattached", "unattached_tokens"}`` (:func:`manual_chunk_counts`), or None when unknown.
    """
    try:
        state = SourceOperationalState.parse(doc.get("metadata"))
        if isinstance(state.manual_chunks, list):
            return manual_chunk_counts(state.manual_chunks, doc.get("directory_structure"))
        return None if state.manual_chunks else manual_chunk_counts([], None)
    except Exception as err:  # noqa: BLE001 - the counts are extra; callers leave them out
        current_app.logger.warning(f"Could not count the hand-added chunks of source {doc.get('id')}: {err}")
        return None


def _tree_marks(doc: dict, structure: Any) -> Dict[str, Any]:
    """What the file tree marks beside the files: failing fetches (D1) and orphaned hand-added chunks (D23).

    ``fetch_failures``: ``{path: {failures, error, since, stale}}`` for each
    file whose last syncs in a row could not fetch it (from its catalog row,
    else the source's own per-path count for a file with no row); ``stale``
    from ``STALE_AFTER_FAILURES``. ``manual_chunks``: ``{"total", "unattached",
    "unattached_tokens"}``, the chunks added by hand and those whose document
    is gone (the tree's "Added by hand" group, with its tokens), looked for
    only on a source that holds some. Each key is left out when there is
    nothing to say; a failure to read is logged and leaves it out.
    """
    marks: Dict[str, Any] = {}
    source_id = str(doc["id"])
    state = SourceOperationalState.parse(doc.get("metadata"))
    failing: Dict[str, Dict[str, Any]] = {}
    try:
        with db_readonly() as conn:
            for row in SourceDocumentsRepository(conn).failing_for_source(source_id):
                if row.get("path"):
                    failing[row["path"]] = {
                        "failures": row["fetch_failures"], "error": row.get("last_fetch_error"),
                        "since": row.get("fetch_failing_since"),
                    }
    except Exception as err:  # noqa: BLE001 - the tree still shows; the marks are extra
        current_app.logger.warning(f"Could not read the failing documents of source {source_id}: {err}")
    for path, entry in (state.fetch_failures or {}).items():
        if isinstance(entry, dict) and path not in failing:
            failing[path] = {name: entry.get(name) for name in ("failures", "error", "since")}
    if failing:
        marks["fetch_failures"] = {
            path: {**entry, "stale": is_stale(entry.get("failures"))} for path, entry in failing.items()
        }
    manual = _manual_chunk_counts(doc, structure) if state.manual_chunks else None
    if manual and manual["total"]:
        marks["manual_chunks"] = manual
    return marks


def _upgrade_manual_mark(doc: dict) -> Optional[List[Dict[str, Any]]]:
    """List a source's hand-added chunks from its index, once, for a mark kept as a plain ``true``.

    A source marked before the mark listed its chunks: its index is read,
    and the list written in place of ``true`` (dropped when it holds none),
    so later opens read the list. The writing holds the source's index lock,
    as every chunk write does, without waiting: while a sync or an edit
    holds it the index is only read, and a later open writes the list.

    Args:
        doc: The source row.

    Returns:
        The mark's entries (:func:`manual_chunk_entries`); None when the index can't be read.
    """
    source_id = str(doc["id"])
    try:
        try:
            with source_index_lock(source_id, wait_seconds=0, poll_seconds=0.25):
                entries = manual_chunk_entries(incremental.manual_chunks(get_vector_store(source_id)))
                write_manual_mark(doc, entries)
        except SourceBusy:
            entries = manual_chunk_entries(incremental.manual_chunks(get_vector_store(source_id)))
    except Exception as err:  # noqa: BLE001 - callers leave the counts out
        current_app.logger.warning(f"Could not look for the hand-added chunks of source {source_id}: {err}")
        return None
    return entries


@sources_ns.route("/directory_structure")
class DirectoryStructure(Resource):
    @api.doc(
        description=(
            "Get the directory structure for a document. Also fetch_failures ({path: {failures, error, since, "
            "stale}}) for files whose last syncs could not fetch them, and manual_chunks ({total, unattached, "
            "unattached_tokens}) when the source holds chunks added by hand: unattached are those whose "
            "document is gone, with their tokens."
        ),
        params={"id": "The document ID"},
    )
    def get(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        doc_id = request.args.get("id")

        if not doc_id:
            return make_response(jsonify({"error": "Document ID is required"}), 400)
        try:
            with db_readonly() as conn:
                doc, _ra = load_source(conn, doc_id, user, "use")
            directory_structure = doc.get("directory_structure", {})
            base_path = doc.get("file_path", "")
            extra = _tree_marks(doc, directory_structure)

            provider = None
            remote_data = doc.get("remote_data")
            try:
                if isinstance(remote_data, str) and remote_data:
                    remote_data_obj = json.loads(remote_data)
                    provider = remote_data_obj.get("provider")
                elif isinstance(remote_data, dict):
                    provider = remote_data.get("provider")
            except Exception as e:
                current_app.logger.warning(
                    f"Failed to parse remote_data for doc {doc_id}: {e}"
                )
            return make_response(
                jsonify(
                    {
                        "success": True,
                        "directory_structure": directory_structure,
                        "base_path": base_path,
                        "provider": provider,
                        **extra,
                    }
                ),
                200,
            )
        except AccessDenied as err:
            return denied_response(err)
        except Exception as e:
            current_app.logger.error(
                f"Error retrieving directory structure: {e}", exc_info=True
            )
            return make_response(
                jsonify({"success": False, "error": "Failed to retrieve directory structure"}),
                500,
            )


@sources_ns.route("/sources/<string:source_id>/config")
class SourceConfigResource(Resource):
    source_config_model = api.model(
        "SourceConfigModel",
        {
            "kind": fields.String(description="Behavior selector (e.g. classic)"),
            "chunking": fields.Raw(description="Ingest-time chunking config"),
            "retrieval": fields.Raw(description="Query-time retrieval config"),
            "parsing": fields.Raw(
                description="How the source's files are read: {ocr: auto | off}. off leaves scanned pages and "
                "images out; back to auto reads only those again, on the next sync or reingest"
            ),
        },
    )

    @api.expect(source_config_model)
    @api.doc(
        description="Edit a source's behavior config. Retrieval-time fields "
        "take effect live; chunking changes require an explicit re-ingest "
        "(surfaced as requires_reingest). For a source indexed in another store, a chunking change also "
        "returns vector_store_mismatch (indexed and configured stores), has_manual_chunks and a store_rebuild "
        "value to send to POST /api/sources/reingest after confirmation. Saving alone starts no job. While the "
        "source's store can't be checked, a chunking change is refused with 409 vector_store_unchecked and "
        "nothing is saved. "
        "A section the body leaves out "
        "(chunking, retrieval, graph, parsing) keeps its saved value, so a body with "
        "only `retrieval` saves just that. `parsing.ocr` (auto | off) needs no "
        "re-ingest: off keeps the text already extracted, and auto reads the "
        "files that were left out on the source's next sync or reingest. An "
        "upload has no sync, so the answer's `reingest_for_ocr` is true when "
        "turning it back to auto left files that only a reingest "
        "(POST /api/sources/reingest) will read. When either asks for a "
        "reingest, `manual_chunks` ({total, unattached}) counts the chunks "
        "added by hand that its remove_manual would delete, from the source's "
        "record (the index is not read); it is left out when they can't be "
        "counted that way."
    )
    def patch(self, source_id):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return make_response(
                jsonify({"success": False, "message": "Invalid config body"}), 400
            )
        # Strict validation (D7 strict-on-write): reject invalid config → 400.
        # Return a static message (no exception text) so validation internals
        # aren't exposed to the caller; the client validates the same rules
        # before submitting.
        try:
            new_config = SourceConfig.model_validate(body)
        except ValidationError as err:
            message = validation_message(err, "Invalid config: one or more fields failed validation.")
            return make_response(jsonify({"success": False, "message": message}), 400)

        try:
            with db_session() as conn:
                repo = SourcesRepository(conn)
                # Owner or team editor; the write lands as the owner.
                doc, ra = load_source(conn, source_id, user, "edit")
                owner = ra.owner_id
                # Compare and save against the same publication, including
                # the pending confirmation a newer chunking change replaces.
                doc = repo.get_for_update(str(doc["id"]), owner)
                if doc is None:
                    raise AccessDenied(404, "Source not found")
                # Ingest-time fields (config.chunking) only take effect after a
                # re-ingest (D8); compare against the current config to decide.
                current_config = SourceConfig.parse(doc.get("config"))
                # kind changes route exclusively through /wiki/convert. An
                # explicit kind in the body that differs from the persisted
                # kind is rejected (either direction); otherwise the current
                # kind is preserved so a partial edit omitting it (the model
                # defaults to "classic") never demotes a wiki.
                if "kind" in body and body["kind"] != current_config.kind:
                    return make_response(
                        jsonify(
                            {
                                "success": False,
                                "message": (
                                    "Change wiki mode via "
                                    "POST /api/sources/<id>/wiki/convert, "
                                    "not the config endpoint."
                                ),
                            }
                        ),
                        400,
                    )
                new_config.kind = current_config.kind
                # A section the body leaves out keeps its saved value (the
                # retrieval test saves only ``retrieval``).
                for section in ("chunking", "retrieval", "graph", "parsing"):
                    if section not in body:
                        setattr(new_config, section, getattr(current_config, section))
                requires_reingest = (
                    new_config.chunking.model_dump()
                    != current_config.chunking.model_dump()
                )
                refusal = unchecked_refusal(doc) if requires_reingest else None
                if refusal is not None:
                    return refusal
                # OCR turned back on for an upload whose scans were left out
                # while it was off: nothing syncs an upload, so only a reingest
                # reads them (them alone: they are stored without a hash).
                waiting = _ocr_skipped(doc)
                reingest_for_ocr = bool(
                    current_config.parsing.ocr_off and not new_config.parsing.ocr_off
                    and doc.get("file_path") and waiting and waiting.get("reason") == "off"
                )
                repo.update(
                    str(doc["id"]), owner, {"config": new_config.model_dump()}
                )
                offer = source_store.offer_rebuild(repo, doc) if requires_reingest else {}
                if requires_reingest and doc.get("file_path"):
                    # A reingest of stored files re-embeds only edited ones;
                    # this makes the next one re-chunk them all.
                    repo.set_metadata_key(str(doc["id"]), owner, "rechunk_pending", True)
        except AccessDenied as err:
            return denied_response(err)
        except Exception as err:
            current_app.logger.error(
                f"Error updating source config for {source_id}: {err}", exc_info=True
            )
            return make_response(jsonify({"success": False}), 400)

        # The re-ingest prompt offers to remove the chunks added by hand, with
        # how many there are; unreadable counts are left out (unknown). The
        # config is saved by now, so they come from the source's mark alone:
        # a read of its index could fail or time out a save that went through,
        # and a retry would find nothing to save and no re-ingest to offer.
        manual = _stored_manual_chunk_counts(doc) if requires_reingest or reingest_for_ocr else None
        return make_response(
            jsonify(
                {
                    "success": True,
                    "config": new_config.model_dump(),
                    "requires_reingest": requires_reingest,
                    **offer,
                    "reingest_for_ocr": reingest_for_ocr,
                    "warnings": _unsupported_retrieval_warnings(new_config),
                    **(
                        {"manual_chunks": {"total": manual["total"], "unattached": manual["unattached"]}}
                        if manual is not None else {}
                    ),
                }
            ),
            200,
        )


@sources_ns.route("/sources/<string:source_id>/workspace")
class SourceWorkspace(Resource):
    @api.doc(
        description=(
            "The workspace a source lives in (``{kind, team_id}``), so a link to it "
            "opened from another workspace can go there first. A source another team "
            "shares with the caller's team lives in that receiving team. 404 when the "
            "caller cannot see the source."
        )
    )
    def get(self, source_id: str) -> Response:
        """Return where a source the caller can read lives.

        Args:
            source_id: The source's id.

        Returns:
            Response: ``{"success", "workspace"}``, or 404 for a source the
            caller can't read (missing, someone else's, or a team they left).
        """
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        try:
            with db_readonly() as conn:
                _, ra = load_source(conn, source_id, decoded_token.get("sub"), "use")
                # A source another team shares lives in the receiving team (the request's, when several are).
                ra = in_request_workspace(conn, ra, decoded_token.get("sub"))
        except AccessDenied as err:
            return denied_response(err)
        except Exception as err:
            current_app.logger.error(f"Error resolving source workspace: {err}", exc_info=True)
            return make_response(jsonify({"success": False}), 400)
        return make_response(jsonify({"success": True, "workspace": ra.payload()["workspace"]}), 200)


@sources_ns.route("/sources/defaults")
class SourceDefaultsResource(Resource):
    @api.doc(
        description="The retrieval settings a new source starts with (set by "
        "an admin under Admin > Defaults), for prefilling create forms: "
        "`{retrieval: {...}}`, the built-in defaults when none are set."
    )
    def get(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        with db_readonly() as conn:
            retrieval = source_defaults.load(conn)
        return make_response(jsonify({"success": True, "retrieval": retrieval}), 200)


def _unsupported_retrieval_warnings(config) -> list:
    """Flag retrieval knobs the active backend cannot honour.

    ``score_threshold`` was accepted and echoed back on every store, but only
    stores whose scores are cosine similarities can apply it — on the others it
    silently did nothing, so an operator could tune a threshold forever with no
    feedback. ``hybrid`` drops it by design (RRF ranks are not similarities).
    """
    warnings = []
    retrieval = getattr(config, "retrieval", None)
    if retrieval is None or retrieval.score_threshold is None:
        return warnings

    if (retrieval.retriever or "").lower() == "hybrid":
        warnings.append(
            "score_threshold is ignored by the 'hybrid' retriever: its scores "
            "are reciprocal-rank fusion ranks, not similarities."
        )
        return warnings

    from docsgpt.vectorstore.vector_creator import VectorCreator

    if "score_threshold" in VectorCreator.capabilities(settings.VECTOR_STORE):
        return warnings
    try:
        per_index = VectorCreator.store_class(settings.VECTOR_STORE).score_threshold_per_index
    except ValueError:
        per_index = False
    if per_index:
        warnings.append(
            f"score_threshold applies only where the configured vector store "
            f"'{settings.VECTOR_STORE}' reports cosine similarity (an index of "
            f"unit-length vectors); on another index it is ignored."
        )
    else:
        warnings.append(
            f"score_threshold is ignored by the configured vector store "
            f"'{settings.VECTOR_STORE}', which does not report cosine "
            f"similarity."
        )
    return warnings


def _wiki_page_node(page, reader: str, ra: ResourceAccess, agents=None) -> dict:
    """A page as the API shows it.

    ``updated_agent`` is the agent whose run made the last write (``{"id",
    "name"}``), so an API-key or widget edit reads as that agent's, not the
    owner's (D30); ``origin_documents`` are a converted page's originals (D31).
    ``created_by`` / ``updated_by`` go to the owning side
    (:func:`_wiki_owning_side`); anyone else gets an id only when it is their
    own, ``None`` otherwise.

    Args:
        page: The page row.
        reader: The reader's user id.
        ra: The reader's access to the wiki.
        agents: ``WikiPageRevisionsRepository.last_agents`` for the pages shown.

    Returns:
        The node.
    """
    owning_side = _wiki_owning_side(ra)

    def _person(user_id):
        return user_id if owning_side or (user_id is not None and str(user_id) == reader) else None

    return {
        "id": str(page["id"]) if page.get("id") is not None else None,
        "path": page.get("path"),
        "title": page.get("title"),
        "token_count": page.get("token_count") or 0,
        "version": page.get("version"),
        "embed_status": page.get("embed_status"),
        "created_by": _person(page.get("created_by")),
        "updated_by": _person(page.get("updated_by")),
        "updated_via": page.get("updated_via"),
        "updated_agent": (agents or {}).get(str(page.get("id"))),
        "updated_at": iso_time(page.get("updated_at")),
        "origin_documents": page.get("origin_documents") or [],
    }


def _wiki_owning_side(ra: ResourceAccess) -> bool:
    """Whether the reader is on the wiki's owning side: its person-owner (or its team's principal), or a member of
    the team that owns it, reached through that membership rather than a share with another team.

    Args:
        ra: The reader's access to the wiki.

    Returns:
        True for the owning side, False for a personal sharee or a member of a team the wiki was shared with.
    """
    return ra.access == "owner" or (ra.team_role is not None and ra.via_team_id is None)


def _wiki_actor_names(
    conn, revisions: list[dict], reader: str, doc: dict, ra: ResourceAccess
) -> dict[str, Optional[str]]:
    """The people behind ``revisions`` the reader may see, with the name the app shows for each.

    The owning side (:func:`_wiki_owning_side`) sees everyone; anyone else only the people the "Added by" rule
    names to them (:func:`people_named_to` with the wiki as the holder: themself, the wiki's owner and their
    teammates). A team principal's "Team <name>" shows to every reader.

    Args:
        conn: Open connection.
        revisions: Revision rows (their ``actor``).
        reader: The reader's user id.
        doc: The wiki's source row (its ``user_id`` is the owner).
        ra: The reader's access to the wiki.

    Returns:
        ``{actor: name}`` for each actor the reader may see, the name ``None`` when they have none (an email on
        file, a team's "Team <name>"); an actor absent from it is one the reader may not see.
    """
    actors = {str(r["actor"]) for r in revisions if r.get("actor")}
    if not actors:
        return {}
    users = UsersRepository(conn)
    teams = users.principal_labels(actors)
    shown = set(actors)
    if not _wiki_owning_side(ra):
        people = [(actor, None) for actor in sorted(actors - teams.keys())]
        shown = {actor for actor, _ in people_named_to(conn, reader, doc, people)} | teams.keys()
    emails = users.emails_for(shown - teams.keys())
    return {actor: teams.get(actor) or emails.get(actor) for actor in shown}


def _wiki_revision_node(revision: dict, names: dict[str, Optional[str]]) -> dict:
    """A page revision as the API shows it: its text only when read on its own.

    Args:
        revision: The revision row.
        names: ``_wiki_actor_names`` for the revisions shown. ``actor_name``
            is ``None`` for an actor without one (the UI then says "Edited");
            an actor missing from it is shown as nobody, ``actor`` ``None`` too.

    Returns:
        The node.
    """
    node = {
        key: revision.get(key)
        for key in (
            "id", "page_id", "path", "version", "action", "title", "content_hash", "actor", "channel",
            "conversation_id", "message_id", "restored_from",
        )
    }
    actor = str(node["actor"]) if node["actor"] else None
    if actor is not None and actor not in names:
        node["actor"] = None
    node["actor_name"] = names.get(actor) if actor is not None else None
    node["agent"] = (
        {"id": revision["agent_id"], "name": revision.get("agent_name")} if revision.get("agent_id") else None
    )
    node["origin_documents"] = revision.get("origin_documents") or []
    node["created_at"] = iso_time(revision.get("created_at"))
    if "content" in revision:
        node["content"] = revision["content"]
    return node


def _wiki_readable_revisions(conn, source_id: str, revisions: list[dict], ra: ResourceAccess) -> list[dict]:
    """The revisions the reader may read: every one for an editor, only those of pages that still exist otherwise.

    A deleted page's history (its last text included) is for the people who can restore it, like the deleted pages
    listing; a live page's whole history, from before a rename too, stays readable by a viewer.

    Args:
        conn: Open connection.
        source_id: The wiki source.
        revisions: Revision rows of this wiki (their ``page_id``).
        ra: The reader's access to the wiki.

    Returns:
        The revisions, in their order.
    """
    if ra.can("edit") or not revisions:
        return revisions
    live = WikiPagesRepository(conn).existing_ids(source_id, (r.get("page_id") for r in revisions))
    return [r for r in revisions if str(r.get("page_id")) in live]


def _wiki_content_refusal(content: Any, field: str) -> Optional[Response]:
    """The 400 for page content that isn't text, or the 413 for content over the page size cap.

    The cap is the agent's wiki tool's (``MAX_WIKI_PAGE_BYTES``), in UTF-8 bytes.

    Args:
        content: The content the request sent.
        field: The request field it came in, named in the 400.

    Returns:
        The refusal, or ``None`` for text within the cap.
    """
    if not isinstance(content, str):
        return make_response(jsonify({"success": False, "message": f"{field} must be text"}), 400)
    size = len(content.encode("utf-8"))
    if size > MAX_WIKI_PAGE_BYTES:
        return make_response(
            jsonify({
                "success": False,
                "message": f"Page too large: {size} bytes exceeds the {MAX_WIKI_PAGE_BYTES} byte limit.",
            }),
            413,
        )
    return None


_wiki_page_edit_model = sources_ns.model(
    "WikiPageEditModel",
    {
        "path": fields.String(required=True, description="Page path"),
        "content": fields.String(required=True, description="Markdown content"),
        "title": fields.String(description="Page title (512 characters at most); omitted keeps the current title"),
        "expected_version": fields.Integer(
            description="Optimistic-lock version from the last read; 0 creates the page only"
        ),
    },
)


@sources_ns.route("/sources/wiki")
class CreateWikiSource(Resource):
    create_wiki_model = api.model(
        "CreateWikiModel",
        {
            "name": fields.String(required=True, description="Wiki source name"),
            "initial_content": fields.String(
                description="Optional markdown seed for /index.md"
            ),
            "folder_id": fields.String(
                description="One of the caller's source folders (the team's in a team) to file the wiki in"
            ),
        },
    )

    @api.expect(create_wiki_model)
    @api.doc(
        description="Create an LLM-editable wiki source. No ingestion task is "
        "enqueued; pages are authored via the WikiTool. An optional "
        "initial_content seeds /index.md and triggers its per-page re-embed; "
        "one over the page size cap (1,000,000 UTF-8 bytes) returns 413."
    )
    def post(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        data = request.get_json(silent=True) or {}
        missing_fields = check_required_fields(data, ["name"])
        if missing_fields:
            return missing_fields
        name = str(data["name"]).strip()
        if not name:
            return make_response(
                jsonify({"success": False, "message": "Name is required"}), 400
            )
        initial_content = data.get("initial_content")
        if initial_content is not None:
            content_refusal = _wiki_content_refusal(initial_content, "initial_content")
            if content_refusal is not None:
                return content_refusal
        # In a team the wiki is the team's, and names who created it.
        workspace, workspace_refusal = creation_workspace(user)
        if workspace_refusal is not None:
            return workspace_refusal
        owner = workspace.owner_id
        # Filed like an upload: a folder of the new wiki's owner's tree.
        folder_id, folder_refusal = _requested_folder(user, data.get("folder_id"), owner)
        if folder_refusal is not None:
            return folder_refusal
        source_id = str(uuid.uuid4())
        try:
            with db_session() as conn:
                repo = SourcesRepository(conn)
                repo.create(
                    name,
                    source_id=source_id,
                    user_id=owner,
                    created_by=user,
                    type="wiki",
                    # Same config as a converted wiki: browsed through the
                    # tool (``agentic_tool``), not pre-fetched, starting from
                    # the admin's default retrieval settings.
                    config=SourceConfig.parse(source_defaults.seed(conn, None)).wiki_enabled(),
                    directory_structure={},
                    tokens=0,
                    # Wiki pages are embedded like any other source, so record
                    # which model did it. Left unset, the column reads as NULL,
                    # which the boot mismatch check takes to mean "pre-dates the
                    # column, therefore the legacy model" -- and reports a
                    # correctly-embedded source as stale on every startup.
                    model=settings.EMBEDDINGS_NAME,
                )
                seed_page = None
                if initial_content:
                    seed_page = WikiPagesRepository(conn).upsert(
                        source_id,
                        WIKI_INDEX_PATH,
                        initial_content,
                        edit=WikiEdit(actor=user, channel="human"),
                    )
                    rebuild_wiki_directory_structure(conn, source_id, owner)
                file_new_source(conn, owner, source_id, folder_id)
                record_event(
                    conn,
                    "source.created",
                    actor=user,
                    source_id=source_id,
                    name=name,
                    type="wiki",
                    **({"owner": owner} if owner != user else {}),
                )
        except Exception as err:
            current_app.logger.error(
                f"Error creating wiki source: {err}", exc_info=True
            )
            return make_response(jsonify({"success": False}), 400)
        if seed_page:
            try:
                reembed_wiki_page.delay(
                    source_id,
                    WIKI_INDEX_PATH,
                    seed_page.get("content_hash") or "",
                    user=owner,
                    idempotency_key=wiki_reembed_key(seed_page),
                )
            except Exception as err:
                current_app.logger.error(
                    f"Error enqueuing wiki seed re-embed for {source_id}: {err}",
                    exc_info=True,
                )
        return make_response(
            jsonify({"success": True, "source_id": source_id}), 200
        )


@sources_ns.route("/sources/<string:source_id>/wiki/pages")
class WikiPages(Resource):
    @api.doc(
        description="List a wiki source's pages (read access: owner or shared)."
    )
    def get(self, source_id):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        try:
            with db_readonly() as conn:
                try:
                    doc, ra = load_source(conn, source_id, user, "use")
                except AccessDenied as err:
                    return denied_response(err)
                pages = WikiPagesRepository(conn).list_for_source(str(doc["id"]))
                agents = WikiPageRevisionsRepository(conn).last_agents(page["id"] for page in pages)
                directory_structure = doc.get("directory_structure") or {}
        except Exception as err:
            current_app.logger.error(
                f"Error listing wiki pages for {source_id}: {err}", exc_info=True
            )
            return make_response(jsonify({"success": False}), 400)
        return make_response(
            jsonify(
                {
                    "success": True,
                    "pages": [_wiki_page_node(p, user, ra, agents) for p in pages],
                    "directory_structure": directory_structure,
                }
            ),
            200,
        )


@sources_ns.route("/sources/<string:source_id>/wiki/page")
class WikiPage(Resource):
    @api.doc(
        description="Fetch a single wiki page's content fresh from storage.",
        params={"path": "Page path (e.g. /index.md)"},
    )
    def get(self, source_id):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        raw_path = request.args.get("path")
        if not raw_path:
            return make_response(
                jsonify({"success": False, "message": "path is required"}), 400
            )
        path = validate_tool_path(raw_path)
        if not path or path == "/" or path.endswith("/"):
            return make_response(
                jsonify({"success": False, "message": "Invalid page path"}), 400
            )
        try:
            with db_readonly() as conn:
                try:
                    doc, ra = load_source(conn, source_id, user, "use")
                except AccessDenied as err:
                    return denied_response(err)
                page = WikiPagesRepository(conn).get_by_path(str(doc["id"]), path)
                agents = WikiPageRevisionsRepository(conn).last_agents([page["id"]]) if page else {}
        except Exception as err:
            current_app.logger.error(
                f"Error fetching wiki page for {source_id}: {err}", exc_info=True
            )
            return make_response(jsonify({"success": False}), 400)
        if page is None:
            return make_response(
                jsonify({"success": False, "message": "Page not found"}), 404
            )
        node = _wiki_page_node(page, user, ra, agents)
        node["content"] = page.get("content") or ""
        return make_response(jsonify({"success": True, "page": node}), 200)

    @api.expect(_wiki_page_edit_model)
    @api.doc(
        description="Create or overwrite a wiki page (human edit). Write access "
        "required; a stale expected_version, or one for a page deleted since, returns 409. "
        "expected_version 0 creates the page only, and returns 409 when the path holds one."
    )
    def put(self, source_id):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        data = request.get_json(silent=True) or {}
        missing_fields = check_required_fields(data, ["path", "content"])
        if missing_fields:
            return missing_fields
        path = validate_tool_path(data["path"])
        if not path or path == "/" or path.endswith("/"):
            return make_response(
                jsonify({"success": False, "message": "Invalid page path"}), 400
            )
        content = data["content"]
        content_refusal = _wiki_content_refusal(content, "content")
        if content_refusal is not None:
            return content_refusal
        title = data.get("title")
        if title is not None and not isinstance(title, str):
            return make_response(jsonify({"success": False, "message": "title must be text"}), 400)
        if title is not None and len(title) > MAX_WIKI_TITLE_CHARS:
            message = f"Title too long: {len(title)} characters exceeds the {MAX_WIKI_TITLE_CHARS} character limit."
            return make_response(jsonify({"success": False, "message": message}), 400)
        expected_version = data.get("expected_version")
        # 0 is create-only: the editor's save of a page deleted since it was read.
        if expected_version is not None and (
            not isinstance(expected_version, int) or isinstance(expected_version, bool) or expected_version < 0
        ):
            message = "expected_version must be a whole number, 0 to create the page only"
            return make_response(jsonify({"success": False, "message": message}), 400)
        try:
            with db_session() as conn:
                # Owner or team editor; writes and re-embeds run as the owner.
                try:
                    doc, ra = load_source(conn, source_id, user, "edit")
                except AccessDenied as err:
                    return denied_response(err)
                owner = ra.owner_id
                resolved_source_id = str(doc["id"])
                try:
                    page = WikiPagesRepository(conn).upsert(
                        resolved_source_id,
                        path,
                        content,
                        title=title,
                        expected_version=expected_version,
                        edit=WikiEdit(actor=user, channel="human"),
                    )
                except WikiPageConflict:
                    return make_response(
                        jsonify(
                            {
                                "success": False,
                                "message": (
                                    "Page changed since you loaded it. "
                                    "Reload and reapply your edit."
                                ),
                            }
                        ),
                        409,
                    )
                rebuild_wiki_directory_structure(conn, resolved_source_id, owner)
        except Exception as err:
            current_app.logger.error(
                f"Error editing wiki page for {source_id}: {err}", exc_info=True
            )
            return make_response(jsonify({"success": False}), 400)
        try:
            reembed_wiki_page.delay(
                resolved_source_id,
                path,
                page.get("content_hash") or "",
                user=owner,
                idempotency_key=wiki_reembed_key(page),
            )
        except Exception as err:
            current_app.logger.error(
                f"Error enqueuing wiki re-embed for {source_id}: {err}",
                exc_info=True,
            )
        return make_response(
            jsonify({"success": True, "page": _wiki_page_node(page, user, ra)}), 200
        )


_PAGE_CHANGED = "Page changed since you loaded it. Reload and reapply your edit."


@sources_ns.route("/sources/<string:source_id>/wiki/revisions")
class WikiRevisions(Resource):
    @api.doc(
        description="A wiki page's history, newest first, without the text (read access; a deleted page's "
        "history needs write access). Pass the page's path (every page that was at it, deleted ones included "
        "for write access) or its page_id. Each revision names its action, version, actor, channel (human, "
        "agent, api_key, widget, conversion) and agent.",
        params={"path": "Page path (e.g. /index.md)", "page_id": "Page id"},
    )
    def get(self, source_id):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        page_id = request.args.get("page_id")
        raw_path = request.args.get("path")
        path = validate_tool_path(raw_path) if raw_path else None
        if not page_id and (not path or path == "/" or path.endswith("/")):
            return make_response(
                jsonify({"success": False, "message": "A page path or page_id is required"}), 400
            )
        try:
            with db_readonly() as conn:
                try:
                    doc, ra = load_source(conn, source_id, user, "use")
                except AccessDenied as err:
                    return denied_response(err)
                revisions_repo = WikiPageRevisionsRepository(conn)
                if page_id:
                    revisions = [
                        revision for revision in revisions_repo.list_for_page(page_id, content=False)
                        if revision.get("source_id") == str(doc["id"])
                    ]
                else:
                    revisions = revisions_repo.list_for_path(str(doc["id"]), path, content=False)
                revisions = _wiki_readable_revisions(conn, str(doc["id"]), revisions, ra)
                names = _wiki_actor_names(conn, revisions, user, doc, ra)
        except Exception as err:
            current_app.logger.error(f"Error listing wiki revisions for {source_id}: {err}", exc_info=True)
            return make_response(jsonify({"success": False}), 400)
        return make_response(
            jsonify({"success": True, "revisions": [_wiki_revision_node(r, names) for r in revisions]}), 200
        )


_DELETED_CURSOR_GONE = "The deleted pages changed since you listed them. List them again from the start."


@sources_ns.route("/sources/<string:source_id>/wiki/deleted")
class WikiDeletedPages(Resource):
    @api.doc(
        description="A wiki's deleted pages, newest first (write access): each one's tombstone revision, without "
        "the text. Its id restores the page; its page_id lists the page's history. One page of them at a time: "
        "has_more says whether another follows; ask for it with after = the last id returned (a page restored "
        "meanwhile shifts an offset, never after). 409 when after names a deleted page this wiki no longer "
        "holds (restored and edited many times since): list again from the start.",
        params={
            "limit": f"Pages per response (default and most {WIKI_DELETED_LISTED}).",
            "after": "The id of the last deleted page you have: only the ones after it, newest first.",
            "offset": "Deleted pages skipped, newest first (after is safer).",
        },
    )
    def get(self, source_id):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        limit = min(max(1, _int_arg("limit", WIKI_DELETED_LISTED)), WIKI_DELETED_LISTED)
        offset = max(0, _int_arg("offset", 0))
        after = request.args.get("after") or None
        if after is not None and not looks_like_uuid(after):
            return make_response(
                jsonify({"success": False, "message": "after must be a deleted page's id"}), 400
            )
        try:
            with db_readonly() as conn:
                try:
                    doc, ra = load_source(conn, source_id, user, "edit")
                except AccessDenied as err:
                    return denied_response(err)
                # One past the page says whether another follows.
                try:
                    tombstones = WikiPageRevisionsRepository(conn).list_deleted(
                        str(doc["id"]), limit=limit + 1, offset=offset, after=after,
                    )
                except WikiDeletedCursorGone:
                    return make_response(jsonify({"success": False, "message": _DELETED_CURSOR_GONE}), 409)
                has_more = len(tombstones) > limit
                tombstones = tombstones[:limit]
                names = _wiki_actor_names(conn, tombstones, user, doc, ra)
        except Exception as err:
            current_app.logger.error(f"Error listing deleted wiki pages for {source_id}: {err}", exc_info=True)
            return make_response(jsonify({"success": False}), 400)
        return make_response(
            jsonify({
                "success": True,
                "pages": [_wiki_revision_node(r, names) for r in tombstones],
                "has_more": has_more,
            }),
            200,
        )


@sources_ns.route("/sources/<string:source_id>/wiki/revisions/<string:revision_id>")
class WikiRevision(Resource):
    @api.doc(
        description="One revision of a wiki page, with its text (read access; a deleted page's revisions need "
        "write access, 404 otherwise)."
    )
    def get(self, source_id, revision_id):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        try:
            with db_readonly() as conn:
                try:
                    doc, ra = load_source(conn, source_id, user, "use")
                except AccessDenied as err:
                    return denied_response(err)
                revision = WikiPageRevisionsRepository(conn).get(str(doc["id"]), revision_id)
                readable = _wiki_readable_revisions(conn, str(doc["id"]), [revision] if revision else [], ra)
                revision = readable[0] if readable else None
                names = _wiki_actor_names(conn, readable, user, doc, ra)
        except Exception as err:
            current_app.logger.error(f"Error reading wiki revision for {source_id}: {err}", exc_info=True)
            return make_response(jsonify({"success": False}), 400)
        if revision is None:
            return make_response(jsonify({"success": False, "message": "Revision not found"}), 404)
        return make_response(jsonify({"success": True, "revision": _wiki_revision_node(revision, names)}), 200)


@sources_ns.route("/sources/<string:source_id>/wiki/revisions/<string:revision_id>/restore")
class WikiRevisionRestore(Resource):
    @api.expect(
        sources_ns.model(
            "WikiRevisionRestoreModel",
            {
                "expected_version": fields.Integer(
                    description="The live page's version from the last read, or 0 when the page was read as "
                    "deleted; a stale one returns 409"
                ),
            },
        )
    )
    @api.doc(
        description="Restore a page to a revision's text and title: a new human write (write access). "
        "A tombstone restores the deleted page under its id and path; 409 when another page holds that "
        "path now, or expected_version is stale (0 for a deleted page: 409 once it is back)."
    )
    def post(self, source_id, revision_id):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        data = request.get_json(silent=True) or {}
        expected_version = data.get("expected_version")
        if expected_version is not None and (
            not isinstance(expected_version, int) or isinstance(expected_version, bool) or expected_version < 0
        ):
            return make_response(
                jsonify({"success": False, "message": "expected_version must be a whole number, 0 for a deleted page"}),
                400,
            )
        try:
            with db_session() as conn:
                try:
                    doc, ra = load_source(conn, source_id, user, "edit")
                except AccessDenied as err:
                    return denied_response(err)
                owner = ra.owner_id
                resolved_source_id = str(doc["id"])
                try:
                    page = WikiPagesRepository(conn).restore(
                        resolved_source_id,
                        revision_id,
                        WikiEdit(actor=user, channel="human"),
                        expected_version=expected_version,
                    )
                except LookupError:
                    return make_response(jsonify({"success": False, "message": "Revision not found"}), 404)
                except WikiPageConflict:
                    return make_response(jsonify({"success": False, "message": _PAGE_CHANGED}), 409)
                rebuild_wiki_directory_structure(conn, resolved_source_id, owner)
        except Exception as err:
            current_app.logger.error(f"Error restoring wiki revision for {source_id}: {err}", exc_info=True)
            return make_response(jsonify({"success": False}), 400)
        try:
            reembed_wiki_page.delay(
                resolved_source_id,
                page["path"],
                page.get("content_hash") or "",
                user=owner,
                idempotency_key=wiki_reembed_key(page),
            )
        except Exception as err:
            current_app.logger.error(f"Error enqueuing wiki re-embed for {source_id}: {err}", exc_info=True)
        return make_response(jsonify({"success": True, "page": _wiki_page_node(page, user, ra)}), 200)


def _wiki_settings_body(doc: dict, ra) -> dict:
    """The wiki settings response: the stored switch plus the caller's access."""
    return {
        "success": True,
        "allow_outside_edits": bool(doc.get("wiki_outside_edits")),
        **ra.payload(),
    }


@sources_ns.route("/sources/<string:source_id>/wiki/settings")
class WikiSettings(Resource):
    @api.doc(
        description="A wiki's settings. Anyone who can see the wiki may read "
        "them; returns allow_outside_edits plus the caller's access."
    )
    def get(self, source_id):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        try:
            with db_readonly() as conn:
                try:
                    doc, ra = load_source(conn, source_id, user, "use")
                except AccessDenied as err:
                    return denied_response(err)
        except Exception as err:
            current_app.logger.error(
                f"Error reading wiki settings for {source_id}: {err}", exc_info=True
            )
            return make_response(jsonify({"success": False}), 400)
        return make_response(jsonify(_wiki_settings_body(doc, ra)), 200)

    @api.doc(
        description="Change a wiki's settings (owner only, manage_settings). "
        "Body: {\"allow_outside_edits\": bool}: whether runs from an agent's "
        "API key or widget may edit the wiki."
    )
    def put(self, source_id):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        data = request.get_json(silent=True) or {}
        allowed = data.get("allow_outside_edits")
        if not isinstance(allowed, bool):
            return make_response(
                jsonify(
                    {"success": False, "message": "allow_outside_edits must be true or false"}
                ),
                400,
            )
        try:
            with db_session() as conn:
                try:
                    doc, ra = load_source(conn, source_id, user, "manage_settings")
                except AccessDenied as err:
                    return denied_response(err)
                if SourceConfig.parse(doc.get("config")).kind != "wiki":
                    return make_response(
                        jsonify({"success": False, "message": "Source is not a wiki"}), 400
                    )
                if not SourcesRepository(conn).set_wiki_outside_edits(
                    str(doc["id"]), ra.owner_id, allowed
                ):
                    return make_response(
                        jsonify({"success": False, "message": "Source not found"}), 404
                    )
                record_event(
                    conn,
                    "source.wiki_settings_updated",
                    actor=user,
                    source_id=str(doc["id"]),
                    allow_outside_edits=allowed,
                )
                doc["wiki_outside_edits"] = allowed
        except Exception as err:
            current_app.logger.error(
                f"Error updating wiki settings for {source_id}: {err}", exc_info=True
            )
            return make_response(jsonify({"success": False}), 400)
        return make_response(jsonify(_wiki_settings_body(doc, ra)), 200)


def _source_is_blank(doc):
    """True when a source has no ingested files to convert into pages."""
    structure = doc.get("directory_structure") or {}
    if isinstance(structure, str):
        try:
            structure = json.loads(structure)
        except Exception:
            structure = {}
    return not bool(structure)


def _enable_wiki_inline(conn, doc, owner):
    """Flip a blank source to wiki mode + agentic exposure with no task.

    The schedule goes too: a sync would replace the wiki's pages.
    """
    cfg = SourceConfig.parse(doc.get("config"))
    SourcesRepository(conn).update(
        str(doc["id"]), owner,
        {"config": cfg.wiki_enabled(), "sync_frequency": "never"},
    )


def _acts_for_owner(ra: ResourceAccess) -> bool:
    """Whether the caller owns the source, or holds a role in the team that owns it.

    Args:
        ra: The caller's access to the source.

    Returns:
        False for someone who reaches it through a share.
    """
    return ra.access == "owner" or bool(ra.is_team_item and ra.team_role and not ra.via_team_id)


def _move_agents_refusal(conn, ra: ResourceAccess):
    """The response refusing a conversion's ``move_agents``, or None when the caller may ask for it.

    The move repoints every agent of the source's owner (the team's, for a
    team's source), so it takes what editing those agents takes: a token
    needs ``agents:write`` and no agent allowlist (it would reach agents
    outside it), and the caller must own the source or, for a team's source,
    hold a team role that edits the team's agents. An editor of someone
    else's source has no say over that person's agents.

    Args:
        conn: Open database connection.
        ra: The caller's access to the source.

    Returns:
        The 403 response, or None.
    """
    refusal = missing_scope_response(request, "agents:write")
    if refusal is not None:
        body, status = refusal
        return make_response(jsonify(body), status)
    if allowed_ids(request, "agents") is not None:
        message = "A token limited to some agents can't move every agent that uses this source."
        return make_response(jsonify({"success": False, "message": message}), 403)
    if ra.access == "owner":
        return None
    if _acts_for_owner(ra):
        policy = team_policy(conn, ra.team_id)
        if "edit" in workspace_allowed_actions("agent", ra.team_role, policy=policy):
            return None
    message = "Only the source's owner can move its agents to the wiki."
    return make_response(jsonify({"success": False, "message": message}), 403)


def _wiki_copy_id(owner: str, user: str, source_id: str, client_key: Optional[str]) -> str:
    """The id a conversion's wiki copy is created under.

    Args:
        owner: The source's owner, whose the copy is.
        user: The caller, so another person's key never names their copy.
        source_id: The source being copied.
        client_key: The request's ``Idempotency-Key`` header, if any.

    Returns:
        ``uuid5`` of the four with a key, so a repeat names the same copy; a fresh ``uuid4`` without one.
    """
    if not client_key:
        return str(uuid.uuid4())
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"docsgpt-wiki-copy:{owner}:{user}:{source_id}:{client_key}"))


@sources_ns.route("/sources/<string:source_id>/wiki/convert")
class ConvertSourceToWiki(Resource):
    @api.doc(
        description="Convert an ingested source into a wiki. A blank source is "
        "enabled inline; a source with files is copied into a new wiki source "
        "('<name> (wiki)', at the root, same settings, graph off) by a task, and "
        "the original keeps its chunks, graph and sync (poll the task for the "
        "per-file summary; source_id names the copy). Body: move_agents (bool) "
        "points the owner's agents that use the original at the copy; it needs "
        "the source's owner (or, for a team's source, a team role that edits "
        "the team's agents) and, for a token, agents:write with no agent "
        "allowlist. Write access required (owner/editor); copying a source "
        "takes its owner, or a member of the team that owns it, and a token "
        "with no source allowlist. Honours an Idempotency-Key header: a repeat "
        "with the same key names the same copy and makes no second one."
    )
    def post(self, source_id):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        move_agents = (request.get_json(silent=True) or {}).get("move_agents") is True
        client_key, key_error = _read_idempotency_key()
        if key_error is not None:
            return key_error
        try:
            with db_session() as conn:
                # Owner or team editor; writes and re-embeds run as the owner.
                try:
                    doc, ra = load_source(conn, source_id, user, "edit")
                except AccessDenied as err:
                    return denied_response(err)
                if move_agents:
                    refusal = _move_agents_refusal(conn, ra)
                    if refusal is not None:
                        return refusal
                owner = ra.owner_id
                resolved_source_id = str(doc["id"])
                # A mid-ingest source has an incomplete directory structure, so
                # it could be mis-detected as blank and wrongly enabled inline.
                # Reject while an embed is still in flight (mirrors the
                # "processing" ingest status the sources list derives).
                progress = IngestChunkProgressRepository(conn).get_progress(
                    resolved_source_id
                )
                if (
                    progress
                    and progress.get("status") != "stalled"
                    and (progress.get("embedded_chunks") or 0)
                    < (progress.get("total_chunks") or 0)
                ):
                    return make_response(
                        jsonify(
                            {
                                "success": False,
                                "message": (
                                    "Source is still ingesting; wait for it to "
                                    "finish before converting to a wiki."
                                ),
                            }
                        ),
                        409,
                    )
                cfg = SourceConfig.parse(doc.get("config"))
                if cfg.kind == "wiki":
                    return make_response(
                        jsonify(
                            {
                                "success": True,
                                "converted": False,
                                "enabled": True,
                            }
                        ),
                        200,
                    )
                if _source_is_blank(doc):
                    _enable_wiki_inline(conn, doc, owner)
                    return make_response(
                        jsonify(
                            {
                                "success": True,
                                "converted": False,
                                "enabled": True,
                            }
                        ),
                        200,
                    )
                # The copy is a new source of the owner's, with none of the
                # original's shares: an editor of someone else's source could
                # not open it. A team's copy is the team's, as the original.
                if not _acts_for_owner(ra):
                    message = "Only the source's owner can copy it into a wiki."
                    return make_response(jsonify({"success": False, "message": message}), 403)
                # The copy is a new source no allowlist names, which a token held to
                # some sources may not create (POST /api/sources/wiki is closed to it).
                if allowed_ids(request, "sources") is not None:
                    message = "A token restricted to specific sources can't copy a source into a new wiki."
                    return make_response(jsonify({"success": False, "message": message}), 403)
        except Exception as err:
            current_app.logger.error(
                f"Error preparing wiki conversion for {source_id}: {err}",
                exc_info=True,
            )
            return make_response(jsonify({"success": False}), 400)
        # Picked here so a redelivered task finds the copy it already made, and
        # so a client's repeat (same Idempotency-Key) finds it too: the task's
        # key is the same, so it waits for the first run or answers with its
        # result, and a run after a failure finishes the same copy.
        copy_id = _wiki_copy_id(owner, user, resolved_source_id, client_key)
        try:
            task = convert_source_to_wiki.delay(
                source_id=resolved_source_id,
                user=owner,
                # The pages name the person who asked, never a team's principal.
                actor_id=user,
                copy_id=copy_id,
                move_agents=move_agents,
                idempotency_key=f"convert-wiki:{resolved_source_id}:{copy_id}",
            )
        except Exception as err:
            current_app.logger.error(
                f"Error starting wiki conversion for {source_id}: {err}",
                exc_info=True,
            )
            return make_response(jsonify({"success": False}), 400)
        return make_response(
            jsonify({"success": True, "task_id": task.id, "source_id": copy_id}), 200
        )


@sources_ns.route("/sources/<string:source_id>/graphrag/enable")
class EnableSourceGraphRAG(Resource):
    @api.doc(
        description="Enable GraphRAG on a source: flips its config to graphrag "
        "mode and enqueues graph extraction over its embedded chunks. Requires "
        "VECTOR_STORE=pgvector and GRAPHRAG_ENABLED. Write access required "
        "(owner/editor). The config kind cannot be set to graphrag via the "
        "config PATCH endpoint."
    )
    def post(self, source_id):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        if not graphrag_available():
            current_app.logger.warning(
                "GraphRAG enable rejected for %s: unavailable "
                "(VECTOR_STORE=%s, GRAPHRAG_ENABLED=%s)",
                source_id,
                settings.VECTOR_STORE,
                settings.GRAPHRAG_ENABLED,
            )
            return make_response(
                jsonify(
                    {
                        "success": False,
                        "message": "GraphRAG isn't available on this workspace.",
                    }
                ),
                400,
            )
        user = decoded_token.get("sub")
        try:
            with db_session() as conn:
                # Owner or team editor; writes and re-embeds run as the owner.
                try:
                    doc, ra = load_source(conn, source_id, user, "edit")
                except AccessDenied as err:
                    return denied_response(err)
                owner = ra.owner_id
                resolved_source_id = str(doc["id"])
                cfg = SourceConfig.parse(doc.get("config"))
                repo = SourcesRepository(conn)
                repo.update(
                    resolved_source_id, owner, {"config": cfg.graph_enabled()}
                )
                # Re-read after the config write — it bumps ``updated_at``,
                # which keys the extraction so each enable re-runs.
                updated = repo.get_any(resolved_source_id, owner)
        except Exception as err:
            current_app.logger.error(
                f"Error enabling GraphRAG for {source_id}: {err}", exc_info=True
            )
            return make_response(jsonify({"success": False}), 400)
        try:
            from docsgpt.worker import (
                _reset_graph_for_source,
                _source_updated_at,
                graph_extraction_key,
            )

            # Drop any prior graph so each enable rebuilds from scratch rather
            # than no-opping against an already-``done`` checkpoint.
            _reset_graph_for_source(resolved_source_id)
            task = extract_graph.delay(
                resolved_source_id,
                owner,
                idempotency_key=graph_extraction_key(
                    resolved_source_id, _source_updated_at(updated)
                ),
                # The extraction's model calls bill whoever turned it on, never a team.
                actor_id=user,
            )
        except Exception as err:
            current_app.logger.error(
                f"Error starting GraphRAG extraction for {source_id}: {err}",
                exc_info=True,
            )
            return make_response(jsonify({"success": False}), 400)
        return make_response(
            jsonify({"success": True, "task_id": task.id}), 200
        )


def _graph_overview_payload(source_id: str, limit: int) -> dict:
    """Return a bounded ``{nodes, edges, stats}`` overview for a graphrag source.

    An empty graph (extraction pending/capped/failed) yields empty lists rather
    than an error, mirroring the ClassicRAG degradation guarantee, and skips
    the overview query entirely. ``stats`` carries the whole graph's totals,
    not the bounded overview's.

    Args:
        source_id: The resolved source id.
        limit: Requested overview size; the store clamps it.

    Returns:
        dict: ``{"nodes": [...], "edges": [...], "stats": {"nodes": int,
        "edges": int, "not_extracted": int, "needs_evidence_rebuild": bool}}``,
        where ``not_extracted`` is how many of the source's chunks the graph
        does not cover (past the extraction cap, failed, or still to come in a
        running build), and ``needs_evidence_rebuild`` says some fact has no
        per-chunk evidence behind it (a graph built before evidence was kept):
        it keeps working, and a rebuild, the owner's choice, adds it.
    """
    from docsgpt.graphrag.store import GraphStore

    store = GraphStore()
    node_count = store.count_nodes(source_id)
    not_extracted = store.count_unextracted_chunks(source_id)
    if node_count == 0:
        return {
            "nodes": [],
            "edges": [],
            "stats": {"nodes": 0, "edges": 0, "not_extracted": not_extracted, "needs_evidence_rebuild": False},
        }
    overview = store.get_graph_overview(source_id, limit)
    return {
        "nodes": overview["nodes"],
        "edges": overview["edges"],
        "stats": {
            "nodes": node_count,
            "edges": store.count_edges(source_id),
            "not_extracted": not_extracted,
            "needs_evidence_rebuild": store.lacks_evidence(source_id),
        },
    }


def _int_arg(name: str, default: int) -> int:
    """Read an integer query arg, falling back to ``default`` when unparsable.

    Args:
        name: Query-string parameter name.
        default: Value used when the arg is missing or not an integer.

    Returns:
        int: The parsed value or ``default``.
    """
    try:
        return int(request.args.get(name, default))
    except (TypeError, ValueError):
        return default


@sources_ns.route("/sources/<string:source_id>/graph")
class SourceGraph(Resource):
    @api.doc(
        description="Bounded knowledge-graph overview for a graphrag source: "
        "top nodes by degree and the edges among them, and stats with the whole "
        "graph's node and edge counts, how many chunks are not extracted and "
        "whether a rebuild would add evidence for each fact "
        "(read access: owner or shared). Returns empty lists when no graph has "
        "been built yet."
    )
    def get(self, source_id):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        try:
            limit = int(request.args.get("limit", 0)) or None
        except (TypeError, ValueError):
            limit = None
        try:
            with db_readonly() as conn:
                try:
                    doc, _ra = load_source(conn, source_id, user, "use")
                except AccessDenied as err:
                    return denied_response(err)
                resolved_source_id = str(doc["id"])
        except Exception as err:
            current_app.logger.error(
                f"Error resolving source {source_id} for graph: {err}",
                exc_info=True,
            )
            return make_response(jsonify({"success": False}), 400)
        try:
            from docsgpt.graphrag.store import GRAPH_OVERVIEW_DEFAULT_LIMIT

            overview = _graph_overview_payload(
                resolved_source_id, limit or GRAPH_OVERVIEW_DEFAULT_LIMIT
            )
        except Exception as err:
            current_app.logger.error(
                f"Error building graph overview for {source_id}: {err}",
                exc_info=True,
            )
            return make_response(jsonify({"success": False}), 400)
        return make_response(
            jsonify(
                {
                    "success": True,
                    "nodes": overview["nodes"],
                    "edges": overview["edges"],
                    "stats": overview["stats"],
                }
            ),
            200,
        )


def _graph_node_page(
    source_id: str,
    query: str | None,
    type_key: str | None,
    page: int,
    per_page: int,
) -> tuple[dict, list]:
    """Return ``(listing, type_facets)`` for one page of a source's graph nodes.

    A graph store that is not configured, or whose tables do not exist yet
    (no graph has ever been built on this deployment), yields an empty page,
    matching :func:`_graph_overview_payload`. Every other failure propagates,
    so a broken query is never shown as an empty graph.

    Args:
        source_id: The resolved source id.
        query: Name substring filter, or ``None``.
        type_key: Type key filter, or ``None`` for no filter.
        page: 1-based page, already clamped.
        per_page: Page size, already clamped.

    Returns:
        tuple: ``({"nodes": [...], "total": int}, [{"key", "label", "count"}])``.

    Raises:
        Exception: Any store failure other than a missing store or schema.
    """
    import psycopg

    from docsgpt.graphrag.store import GraphStore

    empty = ({"nodes": [], "total": 0}, [])
    try:
        store = GraphStore()
    except (ValueError, ImportError) as err:
        current_app.logger.info("Graph store unavailable, listing no nodes: %s", err)
        return empty
    try:
        listing = store.list_nodes(
            source_id,
            query=query,
            type_key=type_key,
            offset=(page - 1) * per_page,
            limit=per_page,
        )
        types = store.node_type_facets(source_id)
    except psycopg.errors.UndefinedTable as err:
        current_app.logger.info("Graph tables missing, listing no nodes: %s", err)
        return empty
    return listing, types


@sources_ns.route("/sources/<string:source_id>/graph/nodes")
class SourceGraphNodes(Resource):
    @api.doc(
        description="Paged, searchable list of a graphrag source's nodes, "
        "highest degree first, plus type facets over all its nodes (read "
        "access: owner or shared). Query params: q (name substring), type "
        "(type key), page (1-based), per_page (1-100, default 25)."
    )
    def get(self, source_id: str):
        """List one page of a source's graph nodes with type facets.

        Args:
            source_id: The source id from the URL.

        Returns:
            Response: ``{success, nodes, total, page, per_page, types}``, or
            401/404/400 on missing auth, no read access or a failure. ``page``
            is clamped to ``1..GRAPH_NODE_LIST_MAX_PAGE`` and ``per_page`` to
            ``1..GRAPH_NODE_LIST_MAX_LIMIT``. A graph store that is not
            configured or has no tables yet reads as an empty page, like the
            overview; any other store query failure is a 400, never an empty
            200.
        """
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        from docsgpt.graphrag.store import (
            GRAPH_NODE_LIST_DEFAULT_LIMIT,
            GRAPH_NODE_LIST_MAX_LIMIT,
            GRAPH_NODE_LIST_MAX_PAGE,
        )

        page = max(1, min(_int_arg("page", 1), GRAPH_NODE_LIST_MAX_PAGE))
        per_page = max(
            1,
            min(
                _int_arg("per_page", GRAPH_NODE_LIST_DEFAULT_LIMIT),
                GRAPH_NODE_LIST_MAX_LIMIT,
            ),
        )
        query = (request.args.get("q") or "").strip()[:_GRAPH_SEARCH_MAX_LEN] or None
        type_key = request.args.get("type")
        try:
            with db_readonly() as conn:
                try:
                    doc, _ra = load_source(conn, source_id, user, "use")
                except AccessDenied as err:
                    return denied_response(err)
                resolved_source_id = str(doc["id"])
        except Exception as err:
            current_app.logger.error(
                f"Error resolving source {source_id} for graph nodes: {err}",
                exc_info=True,
            )
            return make_response(jsonify({"success": False}), 400)
        try:
            listing, types = _graph_node_page(
                resolved_source_id, query, type_key, page, per_page
            )
        except Exception as err:
            current_app.logger.error(
                f"Error listing graph nodes for {source_id}: {err}",
                exc_info=True,
            )
            return make_response(jsonify({"success": False}), 400)
        return make_response(
            jsonify(
                {
                    "success": True,
                    "nodes": listing["nodes"],
                    "total": listing["total"],
                    "page": page,
                    "per_page": per_page,
                    "types": types,
                }
            ),
            200,
        )


#: Most relationships a chunk reader lists as the chunk's facts.
GRAPH_CHUNK_FACTS = 10
#: Longest chunk id the graph chunk route looks up (pgvector's are serial numbers).
_GRAPH_CHUNK_ID_MAX = 64


def _title_by_catalog(source_id: str, items: list) -> None:
    """Name each chunk or citation by its document's catalog title, where the catalog holds it.

    ``items`` carry ``doc_id`` and ``document_title`` (``chunk_labels``); one
    whose document the catalog doesn't hold, or a failed read, keeps the
    chunk's own title.

    Args:
        source_id: The resolved source id.
        items: Chunks and citations, changed in place.
    """
    doc_ids = {item.get("doc_id") for item in items if item.get("doc_id")}
    if not doc_ids:
        return
    try:
        with db_readonly() as conn:
            titles = SourceDocumentsRepository(conn).titles(source_id, doc_ids)
    except Exception as err:
        current_app.logger.warning(f"Could not read document titles for {source_id}: {err}")
        return
    for item in items:
        title = titles.get(item.get("doc_id") or "")
        if title:
            item["document_title"] = title


@sources_ns.route("/sources/<string:source_id>/graph/node/<string:node_id>")
class SourceGraphNode(Resource):
    @api.doc(
        description="A graph node's description, its relationships with the "
        "chunks cited behind each edge (quote, document, extraction model and "
        "run), its linked chunks named by their document, how many documents "
        "they come from and how many of the source's chunks are not extracted "
        "(read access: owner or shared)."
    )
    def get(self, source_id, node_id):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        try:
            with db_readonly() as conn:
                try:
                    doc, _ra = load_source(conn, source_id, user, "use")
                except AccessDenied as err:
                    return denied_response(err)
                resolved_source_id = str(doc["id"])
        except Exception as err:
            current_app.logger.error(
                f"Error resolving source {source_id} for graph node: {err}",
                exc_info=True,
            )
            return make_response(jsonify({"success": False}), 400)
        try:
            from docsgpt.graphrag.store import GraphStore

            store = GraphStore()
            node = store.get_node_detail(resolved_source_id, node_id)
            if node is not None:
                # Source-wide: the entity may be named in chunks not read yet.
                node["not_extracted"] = store.count_unextracted_chunks(resolved_source_id)
        except Exception as err:
            current_app.logger.error(
                f"Error fetching graph node {node_id} for {source_id}: {err}",
                exc_info=True,
            )
            return make_response(jsonify({"success": False}), 400)
        if node is None:
            return make_response(
                jsonify({"success": False, "message": "Node not found"}), 404
            )
        for chunk in node.get("chunks") or []:
            # Stored metadata can hold anything a loader or the chunk API wrote.
            chunk["metadata"] = allowlisted_chunk_metadata(chunk.get("metadata"))
        _title_by_catalog(
            resolved_source_id,
            [*(node.get("chunks") or []),
             *(c for rel in node.get("relationships") or [] for c in rel.get("citations") or [])],
        )
        return make_response(jsonify({"success": True, "node": node}), 200)


@sources_ns.route("/sources/<string:source_id>/graph/chunk/<string:chunk_id>")
class SourceGraphChunk(Resource):
    @api.doc(
        description="One chunk of a graphrag source, named by its document, "
        "with the strongest relationships it supports (read access: owner or "
        "shared). 404 when the source holds no such chunk."
    )
    def get(self, source_id, chunk_id):
        """Return a chunk a graph citation opens, and its facts.

        Args:
            source_id: The source.
            chunk_id: The chunk's id in the vector store.

        Returns:
            Response: ``{"success", "chunk": {chunk_id, text, metadata
            (allowlisted, ``allowlisted_chunk_metadata``), document_title,
            location, loc, doc_id}, "facts": [{id, source, type,
            target, description, weight, source_node_id, target_node_id}]}``.
        """
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        if not chunk_id or len(chunk_id) > _GRAPH_CHUNK_ID_MAX:
            return make_response(jsonify({"success": False, "message": "Invalid chunk id"}), 400)
        try:
            with db_readonly() as conn:
                try:
                    doc, _ra = load_source(conn, source_id, user, "use")
                except AccessDenied as err:
                    return denied_response(err)
                resolved_source_id = str(doc["id"])
        except Exception as err:
            current_app.logger.error(
                f"Error resolving source {source_id} for graph chunk: {err}",
                exc_info=True,
            )
            return make_response(jsonify({"success": False}), 400)
        try:
            from docsgpt.graphrag.store import GraphStore, chunk_labels

            store = GraphStore()
            # Strict: a failed read is a failing store (400), not a missing chunk (404) or a chunk without facts.
            found = store.get_chunk_texts(resolved_source_id, [chunk_id], strict=True).get(chunk_id)
            facts = (
                store.relations_for_chunks(
                    resolved_source_id, [chunk_id], per_chunk=GRAPH_CHUNK_FACTS, strict=True
                ).get(chunk_id)
                if found else None
            )
        except Exception as err:
            current_app.logger.error(
                f"Error fetching graph chunk {chunk_id} for {source_id}: {err}",
                exc_info=True,
            )
            return make_response(jsonify({"success": False}), 400)
        if not found:
            return make_response(jsonify({"success": False, "message": "Chunk not found"}), 404)
        metadata = found.get("metadata") or {}
        chunk = {
            "chunk_id": chunk_id,
            "text": found.get("text") or "",
            "metadata": allowlisted_chunk_metadata(metadata),
            **chunk_labels(metadata),
        }
        _title_by_catalog(resolved_source_id, [chunk])
        fact_keys = ("id", "source", "type", "target", "description", "weight", "source_node_id", "target_node_id")
        return make_response(
            jsonify({
                "success": True,
                "chunk": chunk,
                "facts": [{key: fact.get(key) for key in fact_keys} for fact in facts or []],
            }),
            200,
        )

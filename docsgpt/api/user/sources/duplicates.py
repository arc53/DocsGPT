"""One source per selection: the same folder, repository, bucket or site is not added twice by one owner.

Each copy of a source costs its own ingest, sync, storage and OCR. The
routes that create a source from a remote selection (``/api/remote``, a
connection's setup) ask here first, and answer 409 with the source the
selection already is, so the UI can open or sync that one instead.

A selection's identity (:func:`selection_identity`) is what was picked, not
how it was written: a connector's provider, account and sorted file and
folder ids with whether subfolders are included; a repository's owner and
name; a bucket's endpoint, name and prefix; a site's start addresses. It
holds no credential.

It is computed from each of the owner's sources when a new one is asked for
(:func:`find_duplicate`), not stored on them: so a source from before this
check counts, whatever shape its stored selection has (a GitHub source's is
a bare address, with nowhere to keep a key), and nothing has to be
backfilled or kept in step by the syncs that rewrite a selection. One read
of the owner's sources of the same kind, only when a source is created.

Scope is the owner: a person, or a team's principal. A team's copy of a
folder one of its members also has is not a duplicate.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional

from flask import Response, jsonify, make_response
from sqlalchemy import text
from sqlalchemy.engine import Connection

logger = logging.getLogger(__name__)

#: The ``code`` of the 409 a copy is refused with.
DUPLICATE_CODE = "duplicate_source"

#: Source types whose selection is a set of web addresses (a Website config, or what became one).
WEB_TYPES = ("website", "url", "crawler", "sitemap")

#: What a sync leaves in a stored connector selection; nobody picked it.
_SYNC_KEYS = ("sync_fingerprint", "failed_files", "files_failed")


def allows_duplicate(value: Any) -> bool:
    """Whether a request asked for a copy anyway (``allow_duplicate``: true, ``"true"``, ``"1"``...)."""
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return value is True


def _kind(source_type: Any) -> Optional[str]:
    """The family a source type's selections are compared in: ``connector``, ``web`` or the type itself."""
    if not isinstance(source_type, str) or not source_type:
        return None
    name = source_type.lower()
    if name in WEB_TYPES:
        return "web"
    if name.startswith("connector"):
        return "connector"
    from docsgpt.parser.connectors.connector_creator import ConnectorCreator

    return "connector" if name in ConnectorCreator.get_supported_connectors() else name


def _loaded(selection: Any) -> Any:
    """A stored selection that is JSON text, parsed; anything else as it is."""
    if isinstance(selection, str) and selection.strip()[:1] in ("{", "["):
        try:
            return json.loads(selection)
        except ValueError:
            return selection
    return selection


def _ids(value: Any) -> List[str]:
    if isinstance(value, str):
        value = value.split(",")
    return sorted({str(item).strip() for item in value if str(item).strip()}) if isinstance(value, list) else []


def selection_identity(source_type: Any, selection: Any, connection_id: Any = None) -> Optional[str]:
    """What a source reads, written one way: two selections with the same identity are the same source.

    Args:
        source_type: The loader a request names (``google_drive``, ``github``,
            ``website``...) or a stored source's ``type`` (``connector:file``).
        selection: What it reads: a request's selection, or a stored ``remote_data``.
        connection_id: The connection it reads through, if any. It tells
            two accounts' selections apart for a connector; a repository, a
            bucket or a site is the same whichever credentials read it.

    Returns:
        The identity, or None when nothing is picked (no folder, no address):
        such a request is never a copy.
    """
    from docsgpt.api.user.sources.upload import _normalized_address, _without_credentials

    kind = _kind(source_type)
    selection = _loaded(selection)
    if kind is None or selection in (None, "", {}, []):
        return None
    if kind == "connector":
        if not isinstance(selection, dict):
            return None
        files, folders = _ids(selection.get("file_ids")), _ids(selection.get("folder_ids"))
        if not files and not folders:
            return None
        provider = str(selection.get("provider") or source_type).lower()
        # Whether subfolders are read only matters where a folder was picked.
        recursive = bool(selection.get("recursive", True)) if folders else None
        parts: List[Any] = ["connector", provider, str(connection_id or ""), files, folders, recursive]
    elif kind == "github":
        from docsgpt.parser.remote.github_loader import GitHubLoader
        from docsgpt.parser.remote.remote_creator import normalize_remote_data

        address = normalize_remote_data("github", selection)
        repo = GitHubLoader.normalize_repo(address).lower() if isinstance(address, str) else ""
        if not repo:
            return None
        parts = ["github", repo]
    elif kind == "web":
        from docsgpt.parser.remote.website_tree import config_from_legacy

        config = config_from_legacy(str(source_type).lower(), selection) or {}
        entries = sorted({
            (_normalized_address(str(entry.get("url") or "")), str(entry.get("mode") or "page"))
            for entry in config.get("entries") or [] if isinstance(entry, dict) and entry.get("url")
        })
        if not entries:
            return None
        parts = ["web", [list(entry) for entry in entries]]
    elif kind == "s3":
        if not isinstance(selection, dict) or not selection.get("bucket"):
            return None
        endpoint = _normalized_address(str(selection.get("endpoint_url") or ""))
        # The prefix as S3 matches it: ``data`` also lists ``database/...``, which
        # ``data/`` does not, so the trailing slash is part of what is read. A
        # leading one is not (no key starts with it).
        parts = ["s3", endpoint, str(selection["bucket"]), str(selection.get("prefix") or "").lstrip("/")]
    else:
        if isinstance(selection, dict):
            selection = {key: value for key, value in selection.items() if key not in _SYNC_KEYS}
        parts = [kind, str(connection_id or ""), _without_credentials(selection)]
    return json.dumps(parts, sort_keys=True, default=str)


def _types_sql(kind: str) -> str:
    if kind == "connector":
        return "type LIKE 'connector%'"
    if kind == "web":
        return "type = ANY(:types)"
    return "type = :type"


def find_duplicate(
    conn: Connection, owner: str, source_type: Any, selection: Any, connection_id: Any = None,
) -> Optional[Dict[str, str]]:
    """The owner's source that already reads this selection, if there is one.

    Args:
        conn: A read connection.
        owner: The new source's owner: a person, or a team's principal.
        source_type: The loader the request names.
        selection: What the new source would read.
        connection_id: The connection it would read through, if any.

    Returns:
        ``{"id", "name", "type"}`` of the oldest such source; None when
        there is none. A wiki is never one: its pages are its own by now.
    """
    wanted = selection_identity(source_type, selection, connection_id)
    kind = _kind(source_type)
    if wanted is None or kind is None:
        return None
    rows = conn.execute(
        text(
            "SELECT id, name, type, remote_data, connection_id, config FROM sources "
            f"WHERE user_id = :owner AND {_types_sql(kind)} ORDER BY created_at ASC, id ASC"
        ),
        {"owner": owner, "types": list(WEB_TYPES), "type": kind},
    ).fetchall()
    for row in rows:
        config = row.config if isinstance(row.config, dict) else {}
        if config.get("kind") == "wiki":
            continue
        try:
            identity = selection_identity(row.type, row.remote_data, row.connection_id)
        except Exception:  # noqa: BLE001 - a stored selection it cannot read is not a copy of anything
            logger.debug("Could not read the selection of source %s", row.id, exc_info=True)
            continue
        if identity == wanted:
            return {"id": str(row.id), "name": str(row.name or ""), "type": str(row.type or "")}
    return None


def duplicate_response(existing: Dict[str, str]) -> Response:
    """The 409 a request for a copy gets: the source its selection already is.

    Args:
        existing: The source, from :func:`find_duplicate`.

    Returns:
        ``{"success": false, "code": "duplicate_source", "error", "source":
        {"id", "name", "type"}}``; the type tells a client which sync to ask for.
    """
    name = existing.get("name") or "a source"
    return make_response(
        jsonify({
            "success": False,
            "code": DUPLICATE_CODE,
            "error": (
                f'This is already a source: "{name}". Open it, or sync it, instead of adding it again '
                "(send allow_duplicate to add a copy anyway)."
            ),
            "source": {
                "id": existing["id"], "name": existing.get("name") or "", "type": existing.get("type") or "",
            },
        }),
        409,
    )

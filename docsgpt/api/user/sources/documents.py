"""One document of a source, as its details panel shows it: ``GET /api/sources/<id>/documents?path=``."""

from __future__ import annotations

from typing import Any, Dict, Optional
from urllib.parse import urlsplit, urlunsplit

from flask import Response, current_app, jsonify, make_response, request
from flask_restx import Resource

from docsgpt.api import api
from docsgpt.api.user.base import get_vector_store
from docsgpt.api.user.resource_access import AccessDenied
from docsgpt.api.user.sources.access import denied_response, load_source
from docsgpt.api.user.sources.chunks import _named_paths
from docsgpt.api.user.sources.routes import sources_ns
from docsgpt.api.user.utils import error_response
from docsgpt.parser import incremental
from docsgpt.parser.document_stamp import UPLOAD_TYPES
from docsgpt.parser.file.tesseract import public_warning
from docsgpt.parser.parse_record import describe_warnings
from docsgpt.parser.upload_documents import recorded_original_paths, upload_original_paths
from docsgpt.storage.db.document_identity import is_manual_chunk, is_stale, upload_key
from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
from docsgpt.storage.db.session import db_readonly
from docsgpt.storage.db.source_record import SourceOperationalState
from docsgpt.vectorstore.base import BaseVectorStore

#: Longest tree path the route reads.
MAX_PATH_CHARS = 2048

#: The catalog columns a caller gets, as stored. Never ``custom``, the content hash or the fetch bookkeeping
#: (that comes as ``fetch_failure``); the source's ``remote_data`` and the chunks' ``origin`` object aren't read.
_DOCUMENT_FIELDS = (
    "id", "title", "filename", "path", "media_type", "upstream_id", "version",
    "origin_created_at", "origin_modified_at", "author", "fetched_at", "indexed_at",
)
#: The parse record's keys a caller gets (``docsgpt.parser.parse_record``); ``warnings`` comes described.
_PARSE_FIELDS = ("engine", "engine_version", "parsed_at", "duration_ms", "cached", "pages", "partial")
_OCR_FIELDS = ("pages", "pages_failed", "pages_refused")
_TRANSCRIPT_FIELDS = ("language", "duration_s")


def _scalars(record: Any, names: tuple) -> Dict[str, Any]:
    """The keys ``names`` of a mapping whose values are scalars (text, numbers, booleans)."""
    if not isinstance(record, dict):
        return {}
    return {
        name: record[name]
        for name in names
        if isinstance(record.get(name), (str, int, float, bool)) and record.get(name) != ""
    }


def public_parse(parse: Any) -> Optional[Dict[str, Any]]:
    """A stored parse record as a caller gets it: the allowlisted keys, its warnings with their codes.

    Args:
        parse: The row's ``parse``.

    Returns:
        The record, or None when the row has none.
    """
    if not isinstance(parse, dict):
        return None
    out = _scalars(parse, _PARSE_FIELDS)
    for name, fields in (("ocr", _OCR_FIELDS), ("transcript", _TRANSCRIPT_FIELDS)):
        nested = _scalars(parse.get(name), fields)
        if nested:
            out[name] = nested
    ocr = parse.get("ocr")
    if isinstance(ocr, dict) and (warning := public_warning(ocr.get("language_warning"))):
        out.setdefault("ocr", {})["language_warning"] = warning
    warnings = describe_warnings(parse.get("warnings"))
    if warnings:
        out["warnings"] = warnings
    return out


def web_link(url: Any) -> Optional[str]:
    """A document's link as a caller gets it: http(s) only, with any user name and password dropped.

    Args:
        url: The row's ``url``.

    Returns:
        The link, or None for none or another scheme.
    """
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        parts = urlsplit(url.strip())
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not host:
        return None
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    return urlunsplit((parts.scheme.lower(), netloc, parts.path, parts.query, parts.fragment))


def public_document(row: Dict[str, Any]) -> Dict[str, Any]:
    """A catalog row as a caller gets it (the allowlist above)."""
    document = {name: row.get(name) for name in _DOCUMENT_FIELDS}
    document["id"] = str(row["id"]) if row.get("id") is not None else None
    document["url"] = web_link(row.get("url"))
    document["parse"] = public_parse(row.get("parse"))
    return document


def _match_rank(metadata: Dict[str, Any], path: str) -> Optional[int]:
    """How closely a chunk names the tree file at ``path``: lower is closer, None for not at all.

    The chunk listing's own match (``chunks._named_paths``). 0: its ``source``
    is the path (an upload's chunk names the stored file, as the tree does).
    1: another field is the path, or a remote chunk's title is. 2: a field
    only ends with it (a legacy storage path, or a chunk stamped with no
    relative path), so ``inputs/u/guides/Q3_report.md`` also ends with a root
    ``Q3_report.md``.
    """
    return _named_paths(metadata).get(path)


def _upload_row(repo: SourceDocumentsRepository, source: Dict[str, Any], path: str) -> Optional[Dict[str, Any]]:
    """The row of an upload's tree file stored under another name than the one it was uploaded under.

    The tree names the stored file, the row the file as sent: the sent path is
    the one the ingest recorded on the file's entry, else (an entry saved
    before that record) recovered as the ingest recovers it
    (``upload_original_paths`` over the tree's files, the source's
    ``sync_manifest`` and ``file_name_map``), and the row is read by its key.
    A recovered path is a guess for a file whose sent name another file took
    since (the ingest keeps the earlier key), so a row whose content hash is
    not the tree file's is not taken.

    Args:
        repo: The catalog.
        source: The source row.
        path: The file's path in the source's tree.

    Returns:
        The row, or None for another kind of source, a path the tree doesn't
        hold, or a row that isn't this file's.
    """
    if str(source.get("type") or "").lower() not in UPLOAD_TYPES:
        return None
    files = incremental.structure_files(source.get("directory_structure"))
    entry = files.get(path)
    if entry is None:
        return None
    original = upload_original_paths(
        files, source.get("sync_manifest"), source.get("file_name_map"), previous=recorded_original_paths(files),
    ).get(path)
    try:
        row = repo.get_by_key(str(source["id"]), upload_key(original or path))
    except ValueError:
        return None
    if row and row.get("content_hash") and entry.get("sha256") and row["content_hash"] != entry["sha256"]:
        return None
    return row


def _rows_of_the_file(rows: list, source: Dict[str, Any], path: str) -> list:
    """The rows at a tree path, less an upload's rows whose content is another file's.

    An upload's row has the path the file was sent under, so a file sent
    under the name another file is stored under (stored itself under a
    ``-2`` name) holds that file's tree path too: a row whose content hash is
    not the tree file's is the other file's. Rows without a hash, and the
    rows of any other kind of source, are kept.

    Args:
        rows: The rows at ``path``.
        source: The source row.
        path: The file's path in the source's tree.

    Returns:
        The rows that may be this file's.
    """
    if str(source.get("type") or "").lower() not in UPLOAD_TYPES:
        return rows
    sha = (incremental.structure_files(source.get("directory_structure")).get(path) or {}).get("sha256")
    if not sha:
        return rows
    return [row for row in rows if not row.get("content_hash") or row["content_hash"] == sha]


def _document_id_from_chunks(source_id: str, path: str) -> Optional[str]:
    """The ``doc_id`` the chunks of the tree file at ``path`` carry, matched as the chunk listing matches them.

    The last resort, for a tree that names a file other than its row does and
    no rule recovers the row from (a page an old ingest keyed by its title, a
    legacy prefixed path, an upload whose sent name another file took). It
    lists every chunk of the source, so the route runs it only when the
    source's catalog holds rows at all. The closest match wins
    (:func:`_match_rank`); when the closest chunks carry more than one
    document, none is taken: a nested file that only ends with the path is
    not the file.

    Args:
        source_id: The source.
        path: The file's path in the source's tree.

    Returns:
        The id, or None when no stamped chunk names the file (a legacy
        document) or the closest ones name several documents.

    Raises:
        Exception: The store could not list its chunks. A real store is read
            with ``_scan_chunks``: its lenient ``get_chunks`` answers ``[]`` on
            an error, which would read as a legacy document.
    """
    store = get_vector_store(source_id)
    chunks = store._scan_chunks() if isinstance(store, BaseVectorStore) else store.get_chunks()
    best: Optional[int] = None
    found: set = set()
    for chunk in chunks or []:
        metadata = chunk.get("metadata") if isinstance(chunk, dict) else None
        if not isinstance(metadata, dict) or is_manual_chunk(metadata) or not metadata.get("doc_id"):
            continue
        rank = _match_rank(metadata, path)
        if rank is None or (best is not None and rank > best):
            continue
        if best is None or rank < best:
            best, found = rank, set()
        found.add(str(metadata["doc_id"]))
    return next(iter(found)) if len(found) == 1 else None


def _fetch_failure(row: Optional[Dict[str, Any]], doc: Dict[str, Any], path: str) -> Optional[Dict[str, Any]]:
    """The file's failing fetches, as the tree's ``fetch_failures`` reads them: its row's, else the source's count."""
    entry: Optional[Dict[str, Any]] = None
    if row and (row.get("fetch_failures") or 0) > 0:
        entry = {
            "failures": row.get("fetch_failures"), "error": row.get("last_fetch_error"),
            "since": row.get("fetch_failing_since"),
        }
    else:
        stored = (SourceOperationalState.parse(doc.get("metadata")).fetch_failures or {}).get(path)
        if isinstance(stored, dict):
            entry = {name: stored.get(name) for name in ("failures", "error", "since")}
    if entry is None:
        return None
    return {**entry, "stale": is_stale(entry.get("failures"))}


@sources_ns.route("/sources/<string:source_id>/documents")
class SourceDocument(Resource):
    @api.doc(
        description=(
            "One document of a source, by its path in the source's file tree (read access: owner or shared). "
            "Returns {success, path, document, unavailable, shared_path, fetch_failure}: document is its catalog "
            "row (id, "
            "title, filename, path, url, media_type, upstream_id, version, origin_created_at, origin_modified_at, "
            "author, fetched_at, indexed_at, parse {engine, engine_version, parsed_at, duration_ms, cached, pages, "
            "partial, ocr, transcript, warnings [{code, message, count}]}), or null for a document indexed before the "
            "catalog or when it could not be looked up; unavailable is true when the lookup failed (the details "
            "may exist, try again later), false otherwise; shared_path is true when several documents have this "
            "path and no doc_id picked one (document is then the first by key); fetch_failure is {failures, "
            "error, since, stale} while its last syncs could not fetch it, else null. 400 without a path."
        ),
        params={
            "path": "The file's path in the source's directory_structure",
            "doc_id": "Optional: the document id a chunk carries; its row wins over the path's",
        },
    )
    def get(self, source_id: str) -> Response:
        """Return one document's catalog row.

        Args:
            source_id: The source's id.

        Returns:
            Response: The document, or the refusal.
        """
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        path = request.args.get("path", "")
        if not path.strip() or len(path) > MAX_PATH_CHARS:
            return error_response("A path of at most 2048 characters is required", 400, code="invalid_path")
        # Not a UUID: read as absent, so the path decides.
        doc_id = request.args.get("doc_id", "").strip() or None
        try:
            with db_readonly() as conn:
                doc, _ra = load_source(conn, source_id, user, "use")
                resolved = str(doc["id"])
                repo = SourceDocumentsRepository(conn)
                # A chunk's own document (Details opened from a chunk) is the one it names, whatever shares its path.
                row = repo.get(resolved, doc_id) if doc_id else None
                at_path = [] if row else _rows_of_the_file(repo.rows_at_path(resolved, path), doc, path)
                shared_path = len(at_path) > 1
                row = row or (at_path[0] if at_path else None) or _upload_row(repo, doc, path)
                # With no row at all, no chunk's doc_id could name one: the index isn't listed.
                catalogued = row is not None or repo.has_rows(resolved)
            # A lookup that failed is not a document indexed before the catalog: the panel says so apart.
            unavailable = False
            if row is None and catalogued:
                try:
                    found = _document_id_from_chunks(resolved, path)
                except Exception as err:  # noqa: BLE001 - the panel shows what the tree knows
                    current_app.logger.warning(f"Could not read the chunks of source {resolved}: {err}")
                    found = None
                    unavailable = True
                if found:
                    with db_readonly() as conn:
                        row = SourceDocumentsRepository(conn).get(resolved, found)
        except AccessDenied as err:
            return denied_response(err)
        except Exception as err:
            current_app.logger.error(f"Error reading a document of source {source_id}: {err}", exc_info=True)
            return make_response(jsonify({"success": False}), 400)
        return make_response(
            jsonify(
                {
                    "success": True,
                    "path": path,
                    "document": public_document(row) if row else None,
                    "unavailable": unavailable,
                    "shared_path": shared_path,
                    "fetch_failure": _fetch_failure(row, doc, path),
                }
            ),
            200,
        )

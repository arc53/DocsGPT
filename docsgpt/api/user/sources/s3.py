"""Show S3 policy skips and let an editor explicitly remove a retained indexed copy."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from flask import Response, current_app, jsonify, request
from flask_restx import Resource, fields

from docsgpt.api import api
from docsgpt.api.user.base import get_vector_store
from docsgpt.api.user.resource_access import AccessDenied
from docsgpt.api.user.sources.access import SOURCE_BUSY, denied_response, edit_lock, load_source, store_refusal
from docsgpt.api.user.sources.chunks import _is_wiki_source, _resume_pending_graph_remaps
from docsgpt.api.user.sources.routes import sources_ns
from docsgpt.api.user.utils import error_response
from docsgpt.parser import incremental
from docsgpt.parser.remote import s3_sync
from docsgpt.parser.tokenization import count_tokens_windowed
from docsgpt.storage.db.document_identity import is_manual_chunk
from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.storage.db.source_config import SourceConfig
from docsgpt.storage.db.source_record import SourceOperationalState, chunk_totals
from docsgpt.vectorstore.base import legacy_path_key
from docsgpt.vectorstore.index_lock import SourceBusy


def _revision(source_id: str, skipped: incremental.SkippedFile, indexed: dict) -> str:
    """Bind a confirmation to this source and both revisions, without sending the manifest to the caller."""
    payload = json.dumps([source_id, skipped.to_dict(), indexed], sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def _details(source_id: str, manifest: dict, page: int, rows: int) -> dict:
    """Page through the skipped keys with potentially stale copies first."""
    skipped = s3_sync.reported(incremental.stored_skipped_files(manifest))
    indexed = manifest.get("files") or {}
    paths = sorted(skipped, key=lambda path: (path not in indexed, path))
    start = (page - 1) * rows
    files = []
    for path in paths[start:start + rows]:
        record = skipped[path]
        item = {"path": path, "reason": record.reason, "retained": path in indexed}
        if record.limit is not None:
            item["limit"] = record.limit
        if path in indexed:
            item["revision"] = _revision(source_id, record, indexed[path])
        files.append(item)
    return {"files": files, "total": len(paths), "retained": len(skipped.keys() & indexed.keys())}


def _remove_chunks(doc: dict, path: str) -> dict:
    """Remove only the confirmed object's chunks and graph links. Leave any hand-written chunks in place.

    Returns:
        The remaining index totals, read from the store after the delete.

    Raises:
        RuntimeError: The store did not remove every chunk of the indexed copy.
    """
    source_id = str(doc["id"])
    _resume_pending_graph_remaps(doc)
    store = get_vector_store(source_id)
    ids = incremental.chunk_ids_by_path(store, [path], key=legacy_path_key)
    if ids and SourceConfig.parse(doc.get("config")).kind == "graphrag":
        from docsgpt.graphrag.store import GraphStore

        # As in the chunk editor, keep the IDs available for retry if graph cleanup fails.
        GraphStore().delete_chunks(source_id, ids[path])
    incremental.delete_chunk_ids(store, ids, key=legacy_path_key)
    # Check the live store even when its delete reported success. A failed scan must raise.
    remaining = incremental._list_chunks(store)
    for chunk in remaining:
        metadata = incremental._metadata_of(chunk)
        if not is_manual_chunk(metadata) and legacy_path_key(metadata) == path:
            raise RuntimeError("The indexed copy still has chunks")
    return {
        **chunk_totals(remaining),
        "tokens": sum(count_tokens_windowed(chunk.get("text") or "") for chunk in remaining),
    }


def _forget_copy(source_id: str, path: str, manifest: dict, totals: dict) -> None:
    """Remove the copy from the catalog, tree and indexed files, preserving its separate skip record."""
    manifest["files"].pop(path)
    if manifest.get("kind") == incremental.REBUILD_CARRY_KIND:
        # A retry of an interrupted in-place rebuild must not restore it.
        (manifest.get("paths") or {}).pop(path, None)
    with db_session() as conn:
        repo = SourcesRepository(conn)
        row = repo.get_for_update(source_id)
        if not row:
            return
        tree = incremental.structure_files(row.get("directory_structure"))
        tree.pop(path, None)
        metadata = SourceOperationalState.parse(row.get("metadata")).as_dict()
        failures = metadata.get("fetch_failures") or {}
        failures.pop(path, None)
        if not failures:
            metadata.pop("fetch_failures", None)
        metadata["s3_skipped"] = s3_sync.manifest_report(manifest)["s3_skipped"]
        documents = SourceDocumentsRepository(conn)
        documents.delete_keys(source_id, [record["doc_key"] for record in documents.rows_at_path(source_id, path)])
        s3_sync.forget_language_warning(conn, source_id, path, manifest, metadata)
        repo.update(source_id, row["user_id"], {
            **totals, "remote_files": manifest, "metadata": metadata,
            "directory_structure": incremental.structure_from_files(tree),
        })


def _source(conn: Any, source_id: str, user: str, action: str) -> dict:
    """Check access on the canonical source and reject a source converted to a wiki."""
    doc, _ = load_source(conn, source_id, user, action)
    if doc.get("type") != "s3" or _is_wiki_source(doc):
        raise AccessDenied(409, "This source is no longer an S3 source")
    return doc


@sources_ns.route("/sources/<string:source_id>/s3-skipped")
class S3SkippedFiles(Resource):
    """S3 exclusions and the indexed copies still searchable at those paths."""

    @api.doc(
        description="List files skipped by the S3 download policy, including retained copies and their revisions.",
        params={"page": "Page number, from 1", "rows": "Files per page, up to 100"},
    )
    def get(self, source_id: str) -> Response:
        """Return a page of filenames and reasons for any user with read access."""
        if not request.decoded_token:
            return error_response("Sign in to view this source", 401)
        page = max(1, request.args.get("page", 1, type=int))
        rows = min(100, max(1, request.args.get("rows", 10, type=int)))
        try:
            with db_readonly() as conn:
                doc = _source(conn, source_id, request.decoded_token.get("sub"), "use")
                resolved = str(doc["id"])
                manifest = SourcesRepository(conn).get_remote_files(resolved) or {}
            return jsonify(success=True, **_details(resolved, manifest, page, rows))
        except AccessDenied as err:
            return denied_response(err)

    @api.expect(api.model("RemoveS3Copy", {
        "path": fields.String(required=True, description="Exact key from the skipped files list"),
        "revision": fields.String(required=True, description="Current retained copy confirmation from the list"),
    }))
    @api.doc(description="Remove one retained copy from DocsGPT. The object in S3 is untouched. Requires edit access.")
    def delete(self, source_id: str) -> Response:
        """Check the confirmed revisions under the sync lock before deleting any data."""
        if not request.decoded_token:
            return error_response("Sign in to edit this source", 401)
        user = request.decoded_token.get("sub")
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or not all(
            isinstance(body.get(k), str) and body[k] for k in ("path", "revision")
        ):
            return error_response("Supply a skipped path and its current revision", 400)
        path = body["path"]
        try:
            with db_readonly() as conn:
                resolved = str(_source(conn, source_id, user, "edit")["id"])
            with edit_lock(resolved):
                with db_readonly() as conn:
                    doc = _source(conn, resolved, user, "edit")
                    refusal = store_refusal(doc)
                    if refusal is not None:
                        return refusal
                    manifest = SourcesRepository(conn).get_remote_files(resolved) or {}
                skipped = s3_sync.reported(incremental.stored_skipped_files(manifest)).get(path)
                indexed = (manifest.get("files") or {}).get(path)
                if not skipped or indexed is None or body["revision"] != _revision(resolved, skipped, indexed):
                    return error_response(
                        "This indexed copy changed. Reload the list and try again.", 409, code="stale_copy",
                    )
                totals = _remove_chunks(doc, path)
                _forget_copy(resolved, path, manifest, totals)
            return jsonify(success=True)
        except AccessDenied as err:
            return denied_response(err)
        except SourceBusy:
            return error_response(SOURCE_BUSY, 409, code="source_busy")
        except Exception:
            current_app.logger.exception("Could not remove a retained S3 copy from source %s", source_id)
            return error_response("Could not remove the indexed copy", 503)

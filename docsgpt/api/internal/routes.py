import os
import datetime
import hmac
import json
import time
from flask import Blueprint, request, send_from_directory, jsonify
from werkzeug.utils import secure_filename
import logging
from typing import Optional

from docsgpt.api.user.folders.service import file_new_source
from docsgpt.core.paths import home_dir
from docsgpt.core.settings import settings
from docsgpt.decisions.backends.http import INTERNAL_ROUTES
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db import source_defaults, source_store
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.session import db_session
from docsgpt.storage.db.source_config import SourceConfig
from docsgpt.storage.db.source_record import SourceOperationalState
from docsgpt.storage.storage_creator import StorageCreator
from docsgpt.vectorstore.vector_creator import VectorCreator


logger = logging.getLogger(__name__)

current_dir = str(home_dir())


internal = Blueprint("internal", __name__)

# What a sync's write changes on an existing source: the content it rebuilt.
_SYNC_FIELDS = ("date", "model", "tokens", "chunk_count", "byte_size", "directory_structure")
# The index totals a worker sends besides ``tokens``; an older worker sends neither.
_TOTAL_FIELDS = ("chunk_count", "byte_size")
# What describes a rebuilt index. A staged sync's write leaves them out: its
# index is not live until the worker swaps it in, and the worker writes them then.
_INDEX_FIELDS = ("model", "tokens", "chunk_count", "byte_size", "directory_structure")


@internal.before_request
def verify_internal_key():
    """Verify INTERNAL_KEY for all internal endpoint requests.

    Deny by default: if INTERNAL_KEY is not configured, reject all requests.
    """
    if not settings.INTERNAL_KEY:
        logger.warning(
            f"Internal API request rejected from {request.remote_addr}: "
            "INTERNAL_KEY is not configured"
        )
        return jsonify({"error": "Unauthorized", "message": "Internal API is not configured"}), 401
    internal_key = request.headers.get("X-Internal-Key")
    if not internal_key or not hmac.compare_digest(internal_key.encode(), settings.INTERNAL_KEY.encode()):
        logger.warning(f"Unauthorized internal API access attempt from {request.remote_addr}")
        return jsonify({"error": "Unauthorized", "message": "Invalid or missing internal key"}), 401


@internal.route("/api/download", methods=["get"])
def download_file():
    user = secure_filename(request.args.get("user"))
    job_name = secure_filename(request.args.get("name"))
    filename = secure_filename(request.args.get("file"))
    save_dir = os.path.join(current_dir, settings.UPLOAD_FOLDER, user, job_name)
    return send_from_directory(save_dir, filename, as_attachment=True)


@internal.route("/api/upload_index", methods=["POST"])
def upload_index_files():
    """Store a worker's index and the source's fields.

    For FAISS the form carries index.faiss and index.pkl; index.json, which
    names the index.faiss it belongs to, is built here from the pickle and
    stored with them. An unreadable pickle answers 400 and stores nothing.
    A new source is filed in the ``folder_id`` its upload asked for, in the
    write that creates it; a source that exists already keeps its filing.
    A sync marked ``staged`` writes neither the model nor the index's totals
    and tree: they describe an index the worker swaps in only after this.
    """
    if "user" not in request.form:
        return {"status": "no user"}
    user = request.form["user"]
    if "name" not in request.form:
        return {"status": "no name"}
    job_name = request.form["name"]
    tokens = request.form["tokens"]
    source_id = request.form["id"]
    type = request.form["type"]
    remote_data = request.form["remote_data"] if "remote_data" in request.form else None
    sync_frequency = request.form["sync_frequency"] if "sync_frequency" in request.form else None

    file_path = request.form.get("file_path")
    directory_structure = request.form.get("directory_structure")
    file_name_map = request.form.get("file_name_map")
    config = request.form.get("config")
    folder_id = request.form.get("folder_id")

    if config:
        try:
            config = json.loads(config)
        except Exception:
            logger.error("Error parsing config")
            config = None
    else:
        config = None

    if directory_structure:
        try:
            directory_structure = json.loads(directory_structure)
        except Exception:
            logger.error("Error parsing directory_structure")
            directory_structure = {}
    else:
        directory_structure = {}
    if file_name_map:
        try:
            file_name_map = json.loads(file_name_map)
        except Exception:
            logger.error("Error parsing file_name_map")
            file_name_map = None
    else:
        file_name_map = None

    storage = StorageCreator.get_storage()
    # The worker built the index. During a rolling upgrade the API may
    # have a different store, and an older worker may send no store at all.
    worker_store = request.form.get("vector_store")
    if worker_store and worker_store not in VectorCreator.vectorstores:
        return {"status": "invalid vector store"}, 400
    store_class = VectorCreator.store_class(worker_store or settings.VECTOR_STORE)

    # A store that builds its index as files (FAISS) uploads them here; the
    # others wrote their chunks as they embedded.
    index_files = None
    if store_class.builds_index_files():
        index_files = {}
        for field in store_class.index_file_fields:
            if field not in request.files:
                logger.error(f"No {field} part")
                return {"status": "no file"}
            if request.files[field].filename == "":
                return {"status": "no file name"}
            index_files[field] = request.files[field]

    now = datetime.datetime.now(datetime.timezone.utc)
    update_fields = {
        "name": job_name,
        "type": type,
        "date": now,
        "model": settings.EMBEDDINGS_NAME,
        "tokens": tokens,
        "remote_data": remote_data,
        "sync_frequency": sync_frequency,
        "file_path": file_path,
        "directory_structure": directory_structure,
    }
    for total in _TOTAL_FIELDS:
        if request.form.get(total) is not None:
            update_fields[total] = request.form[total]
    if file_name_map is not None:
        update_fields["file_name_map"] = file_name_map

    is_sync = request.form.get("operation") == "sync"
    confirmation = None
    if request.form.get("store_rebuild"):
        try:
            confirmation = json.loads(request.form["store_rebuild"])
        except ValueError:
            return {"status": "invalid store confirmation"}, 400
        if not is_sync or not worker_store or not isinstance(confirmation, dict):
            return {"status": "invalid store confirmation"}, 400

    def refusal_for(row: dict | None) -> dict | None:
        """Check the worker's destination and confirmation again at publication."""
        if is_sync:
            refusal = _sync_refusal(source_id, row)
            if refusal is not None:
                return refusal
        if row and not source_store.can_write(row, confirmation, configured=worker_store):
            return {"status": "skipped", "reason": source_store.refusal_reason(row, configured=worker_store)}
        return None

    if index_files is not None:
        # Checked before the files are saved: a sync of a source deleted or
        # converted meanwhile must not overwrite its index. The check commits
        # straight away, so no row lock is held while the files upload.
        with db_session() as conn:
            refusal = refusal_for(_locked_source(SourcesRepository(conn), source_id, user, any_owner=is_sync))
        if refusal is not None:
            return refusal
        # Outside any transaction: a large index takes a while to store, and
        # a settings change (or the Knowledge listing's row lock) would wait
        # on it. Two jobs on one index never save at once: the workers hold
        # the source's index lock (source_index_lock) across their upload.
        # FAISS: the upload carries no index.json: one is built here, naming
        # the uploaded index.faiss, and the three files go in an order that a
        # stop part way can't leave paired wrongly (store_uploaded_index).
        try:
            store_class.store_index_files(
                storage, source_id, {field: file.read() for field, file in index_files.items()},
            )
        except ValueError as error:
            logger.error(f"Refusing the index uploaded for source {source_id}: {error}")
            return {"status": "invalid index"}, 400
    with db_session() as conn:
        repo = SourcesRepository(conn)
        # Locked until the write: a settings change waits instead of landing
        # between this read and the update, and a sync re-checks the row here.
        existing = _locked_source(repo, source_id, user, any_owner=is_sync)
        refusal = refusal_for(existing)
        if refusal is not None:
            if index_files is not None and refusal.get("reason") == "gone":
                # Deleted while the files were stored: nothing will read
                # or delete them now, so they go too.
                store_class.delete_index_files(storage, source_id)
            return refusal
        if is_sync:
            # The form carries what the source looked like when the sync was
            # queued; name, type, remote_data, schedule and config may have
            # changed since, so a sync writes only what it rebuilt.
            update_fields = {key: update_fields[key] for key in _SYNC_FIELDS if key in update_fields}
            if request.form.get("staged"):
                update_fields = {key: value for key, value in update_fields.items() if key not in _INDEX_FIELDS}
            fingerprint = None if request.form.get("staged") else request.form.get("sync_fingerprint")
            stored_remote = existing.get("remote_data")
            if fingerprint is not None and isinstance(stored_remote, dict):
                # A connector sync's fingerprint of what it read, so the next
                # one can skip an unchanged selection; empty clears it (a file
                # failed). It goes onto the row's current selection: one changed
                # meanwhile fingerprints differently, so its next sync re-reads.
                stored_remote = {k: v for k, v in stored_remote.items() if k != "sync_fingerprint"}
                if fingerprint:
                    stored_remote["sync_fingerprint"] = fingerprint
                update_fields["remote_data"] = stored_remote
        elif existing is not None and config is not None:
            # A redelivered upload can predate a chunking change or an offer
            # to rebuild in another store. Check both under the settings lock.
            state = SourceOperationalState.parse(existing.get("metadata"))
            if not state.rechunk_pending and not state.store_rebuild:
                update_fields["config"] = config
        if existing is not None:
            # The row's own owner: a sync's source may have moved to another workspace since it was queued.
            repo.update(str(existing["id"]), existing.get("user_id") or user, update_fields)
            if worker_store and not request.form.get("staged"):
                source_store.mark_published(repo, existing, worker_store, confirmation=confirmation)
        else:
            created = repo.create(
                job_name,
                source_id=source_id if looks_like_uuid(source_id) else None,
                user_id=user,
                type=type,
                # Every ingest creates its source here: it starts from the
                # admin's default retrieval settings, under any the request set.
                config=source_defaults.seed(conn, config),
                metadata={"vector_store": worker_store} if worker_store and not request.form.get("staged") else None,
                tokens=tokens,
                chunk_count=request.form.get("chunk_count"),
                byte_size=request.form.get("byte_size"),
                remote_data=remote_data,
                sync_frequency=sync_frequency,
                file_path=file_path,
                directory_structure=directory_structure,
                file_name_map=file_name_map,
                model=settings.EMBEDDINGS_NAME,
                date=now,
                legacy_mongo_id=None if looks_like_uuid(source_id) else str(source_id),
                # Who added it: a team's source (``user`` is its principal) names the person.
                created_by=request.form.get("created_by") or None,
            )
            # Stored and filed together: a retried ingest finds the source and
            # leaves its filing alone, so a move made since is kept.
            file_new_source(conn, user, str(created["id"]), folder_id)
    return {"status": "ok"}


def _locked_source(
    repo: SourcesRepository, source_id: str, user: str, *, any_owner: bool = False,
) -> Optional[dict]:
    """The source row, locked for update when its id is a uuid, else looked up by its legacy id.

    Args:
        repo: A repository on the open transaction.
        source_id: The id the worker sent.
        user: The owner.
        any_owner: Find a uuid source whoever owns it now. A sync carries the
            owner it was queued with, and a source moved to another workspace
            while it ran is still there: missing it would read as deleted and
            drop the source's vectors.

    Returns:
        The row, or ``None`` when there is none.
    """
    owner = None if any_owner else user
    existing = repo.get_for_update(source_id, owner) if looks_like_uuid(source_id) else None
    return existing if existing is not None else repo.get_by_legacy_id(source_id, user)


def _sync_refusal(source_id: str, existing: Optional[dict]) -> Optional[dict]:
    """Why a sync's upload must not be written, or ``None`` when it may be.

    Args:
        source_id: The source.
        existing: Its row as read now.

    Returns:
        ``{"status": "skipped", "reason": "gone" | "wiki"}``, or ``None``.
    """
    if existing is None:
        # Deleted while the sync ran: a sync rebuilds a source, never creates one.
        logger.info(f"Not re-creating deleted source {source_id} from a sync")
        return {"status": "skipped", "reason": "gone"}
    if SourceConfig.parse(existing.get("config")).kind == "wiki":
        # Converted while the sync ran: its pages are the content now.
        logger.info(f"Not writing a sync over wiki source {source_id}")
        return {"status": "skipped", "reason": "wiki"}
    return None


# The decision model for Celery workers in local mode: the ``docsgpt decide-server`` contract (``/v1/decide``,
# ``/v1/decide/batch``, ``/v1/models``, ``/v1/load``) over this process's own model, which workers never load.
# The calls are counted and traced by the worker that makes them, so nothing here records them again.


def _decision_service():
    """The contract over this process's model, or ``None`` when it runs none (``DECISION_MODE`` is not local)."""
    from docsgpt import decisions
    from docsgpt.decisions.server import DecideService

    backend = decisions.get_decider().served()
    return DecideService(backend) if backend is not None else None


def _no_decision_model():
    detail = "this API process runs no decision model: it does only with DECISION_MODE=local"
    return jsonify({"error": "unavailable", "detail": detail}), 503


def _decision_call(name: str):
    """Run ``DecideService.<name>`` with the lane and deadline the worker's headers ask for."""
    from docsgpt.decisions.server import RETRY_AFTER_S, deadline_of, lane_of

    service = _decision_service()
    if service is None:
        return _no_decision_model()
    lane = lane_of(request.headers.get("X-Decision-Priority"))
    deadline = deadline_of(request.headers.get("X-Decision-Deadline-Ms"), lane, time.monotonic())
    body = request.get_json(force=True, silent=True)
    if body is None:
        return jsonify({"error": "bad_request", "detail": "the body is not JSON"}), 400
    status, payload = getattr(service, name)(body, lane, deadline)
    headers = {"Retry-After": str(RETRY_AFTER_S)} if status == 429 else {}
    return jsonify(payload), status, headers


@internal.route(f"{INTERNAL_ROUTES}/v1/decide", methods=["POST"])
def decision_decide():
    return _decision_call("decide")


@internal.route(f"{INTERNAL_ROUTES}/v1/decide/batch", methods=["POST"])
def decision_batch():
    return _decision_call("batch")


@internal.route(f"{INTERNAL_ROUTES}/v1/models", methods=["GET"])
def decision_models():
    service = _decision_service()
    return jsonify(service.models()) if service is not None else _no_decision_model()


@internal.route(f"{INTERNAL_ROUTES}/v1/load", methods=["POST"])
def decision_load():
    """Start loading this process's model in the background; never blocks."""
    service = _decision_service()
    return (jsonify(service.load()), 202) if service is not None else _no_decision_model()

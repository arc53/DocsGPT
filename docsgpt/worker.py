import copy
import datetime
import hashlib
import io
import json
import logging
import mimetypes
import os
import posixpath
import re
import shutil
import string
import tempfile
import threading
import traceback
from contextlib import ExitStack, contextmanager, nullcontext
import dataclasses
from dataclasses import dataclass, replace
from functools import partial
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Tuple

import uuid
from collections import Counter
from urllib.parse import urljoin, urlsplit

import requests
from sqlalchemy import Connection

from docsgpt import tracing
from docsgpt.activity.flags import mark_ingest_running
from docsgpt.attachment_full_text import copy_full_text, store_full_text
from docsgpt.connectors.linear import IncompleteListing, LinearSyncError, UnconfirmedPicks
from docsgpt.core.settings import settings
from docsgpt.decisions import Budget
from docsgpt.decisions.features import INJECTION_ATTACHMENT_PARSE
from docsgpt.events.publisher import publish_user_event
from docsgpt.guardrails import injection_scoring
from docsgpt.parser.chunking_creator import ChunkerCreator
from docsgpt.parser import incremental, sync_health, sync_schedule
from docsgpt.parser.attachment_ocr import attachment_ocr_key, can_reuse_ocr
from docsgpt.parser.connectors.base import BaseConnectorLoader, ConnectorAuthError, FileEntry, SelectionListing
from docsgpt.parser.connectors.connector_creator import ConnectorCreator
from docsgpt.parser.connectors.listing_filter import skip_counts
from docsgpt.parser.embedding_pipeline import (
    assert_index_complete,
    embed_and_store_documents,
    sanitize_content,
)
from docsgpt.parser.file.base_parser import (
    DocumentParseError,
    NoTextLayerError,
    OcrRefusedError,
    TransientParseError,
)
from docsgpt.parser.file.bulk import SimpleDirectoryReader, get_default_file_extractor
from docsgpt.parser.file.constants import SUPPORTED_SOURCE_EXTENSIONS, is_attachment_archive
from docsgpt.parser.file.ocr_parser import OcrLanguageError
from docsgpt.parser.file.tesseract import LanguageWarning, summarize_warnings, warning_text
from docsgpt.parser.parse_record import incomplete_ocr
from docsgpt.parser.ingest_limits import (
    TokenBudget,
    budget_order,
    check_file_count,
    check_listing,
    check_token_count,
    estimate_listing,
    failure_fields,
    nothing_fits,
    token_limit_for,
    too_big_by_estimate,
)
from docsgpt.parser.file import ocr_usage
from docsgpt.parser.file.image_parser import (
    VISION_CONVERTIBLE_MIME_TYPES,
    convert_image_to_png,
)
from docsgpt.parser.remote import s3_sync
from docsgpt.parser.remote.github_loader import GitHubTokenRejected
from docsgpt.parser.remote.linear_loader import LinearLoader
from docsgpt.parser.remote.remote_creator import (
    RemoteCreator,
    normalize_remote_data,
)
from docsgpt.parser.remote.website_tree import (
    page_aliases as _page_aliases,
    stored_page_key as _web_page_key,
    tree_leaves as _tree_leaves,
)
from docsgpt.parser.connector_documents import (
    Relocation,
    connector_key,
    connector_records,
    manifest_document_keys,
    stamp_connector_chunks,
)
from docsgpt.parser.schema.base import Document
from docsgpt.parser.upload_documents import (
    UPLOAD_FACT_KEYS,
    note_original_paths,
    note_uploads,
    previous_original_paths,
    recorded_original_paths,
    stamp_upload_documents,
    upload_content_hashes,
    upload_original_paths,
)
from docsgpt.parser.tokenization import count_tokens_windowed
from docsgpt.security.zip_archive import (
    extract_zip_safely,
    safe_zip_error_message,
    validate_zip_archive,
    ZipExtractionBudget,
    ZipExtractionError,
    ZipExtractionLimits,
)

from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.artifacts import ArtifactsRepository
from docsgpt.storage.db.repositories.attachments import AttachmentsRepository
from docsgpt.storage.db.repositories.ingest_chunk_progress import (
    IngestChunkProgressRepository,
)
from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.repositories.wiki_pages import (
    WikiEdit,
    WikiPagesRepository,
    rebuild_wiki_directory_structure,
    wiki_purge_target,
    wiki_reembed_key,
    wiki_reembed_target,
    wiki_tree_path,
)
from docsgpt.quotas.payer import (
    agent_payer_and_team, billed_to, carried_agent_id, carried_billing, current_run_billing, payer_for,
)
from docsgpt.quotas.run_limits import RunLimits
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.storage.db.document_identity import (
    DocumentRecord,
    is_manual_chunk,
    legacy_chunk_count,
    manual_chunk_entry,
    records_from_chunks,
    stamp_chunk_metadata,
    url_key,
    wiki_page_key,
)
from docsgpt.storage.db import source_store
from docsgpt.storage.db.source_config import SourceConfig
from docsgpt.storage.db.source_record import (
    SourceOperationalState, chunk_totals, same_model, source_model, store_totals,
)
from docsgpt.storage.storage_creator import StorageCreator
from docsgpt.workspaces.principal import is_principal_id, team_of_principal
from docsgpt.workspaces.roles import role_at_least, team_role_for
from docsgpt.upload_limits import (
    enforce_parseable_attachment,
    UnsupportedUploadTypeError,
)
from docsgpt.vectorstore.index_lock import (
    WORKER_WAIT_SECONDS,
    SameJobRunning,
    SourceBusy,
    connection_fetch_lock,
    graph_extract_lock,
    job_finished,
    record_job_finished,
    source_index_lock,
)
from docsgpt.vectorstore.staged_rebuild import (
    begin_catalog_write,
    discard_staged_index,
    end_catalog_write,
    promote_staged_index,
    request_catalog_repair,
    staged_index_id,
)
from docsgpt.utils import (
    count_tokens_docs,
    get_encoding,
    safe_filename,
    strip_null_bytes,
    truncate_to_line_boundary,
)

# Constants


# Attachment content stored for prompting is capped in tokens — the same
# unit the gate is expressed in — so a stored row can never exceed the cap.
ATTACHMENT_MAX_TOKENS = 100_000
RECURSION_DEPTH = 2
INGEST_HEARTBEAT_INTERVAL_SECONDS = 30
# How long a task that found its source busy (another job held the lock past
# the wait) waits before it runs again.
BUSY_RETRY_COUNTDOWN_SECONDS = 60


def count_structure_files(node: dict) -> int:
    """Count leaf files in a nested ``directory_structure`` mapping.

    Directories are plain dicts of children; files are dicts carrying a
    ``token_count`` key. ``len()`` on the root only sees top-level entries,
    which undercounts any repo with subdirectories.

    The tree is walked without recursion: a web page's path follows its URL,
    which can nest deeper than Python's recursion limit.

    Args:
        node: A ``directory_structure`` mapping (or any subtree of one).

    Returns:
        Number of file leaves beneath ``node``.
    """
    if not isinstance(node, dict):
        return 0
    total = 0
    stack = [node]
    while stack:
        for value in stack.pop().values():
            if isinstance(value, dict):
                if "token_count" in value and "size_bytes" in value:
                    total += 1
                else:
                    stack.append(value)
    return total


# Remote loaders whose documents are web pages (``source`` is the page URL).
_WEB_PAGE_LOADERS = frozenset({"url", "crawler", "sitemap", "website"})


def add_file_to_structure(
    directory_structure: dict,
    file_path: str,
    file_type: str,
    *,
    size_bytes: int,
    token_count: int,
    page: Optional[dict] = None,
) -> None:
    """Insert one chunk's stats into a nested ``directory_structure``.

    Callers feed this *chunks*, so a file larger than one chunk arrives
    several times. Stats are accumulated rather than overwritten — the
    previous assignment kept only the final fragment, which made the
    per-file sizes shown in the UI wrong for every multi-chunk file
    (a 2.56M-token repo reported 733k).

    Args:
        directory_structure: Mapping mutated in place.
        file_path: Repo-relative path, e.g. ``"guides/setup.md"``.
        file_type: MIME type recorded on first insert.
        size_bytes: Byte length of this chunk.
        token_count: Token count of this chunk.
        page: For a web page, its ``url``, ``title`` and ``fetched_at``,
            recorded on first insert so the Knowledge tree can name the page
            and link it.

    Returns:
        None
    """
    path_parts = [p for p in file_path.split("/") if p]
    if not path_parts:
        return
    current_level = directory_structure
    for part in path_parts[:-1]:
        # Intermediate parts are directories
        child = current_level.get(part)
        if not isinstance(child, dict) or "token_count" in child:
            child = {}
            current_level[part] = child
        current_level = child

    leaf = path_parts[-1]
    existing = current_level.get(leaf)
    if isinstance(existing, dict) and "token_count" in existing:
        existing["size_bytes"] += size_bytes
        existing["token_count"] += token_count
    else:
        current_level[leaf] = {
            "type": file_type,
            "size_bytes": size_bytes,
            "token_count": token_count,
        }
        if page:
            current_level[leaf].update({k: v for k, v in page.items() if v})


def graph_extraction_key(source_id, updated_at) -> str:
    """Build the extract_graph idempotency key for a source's current state.

    The key embeds ``updated_at`` (the trigger-maintained column) so it
    changes whenever re-extraction is warranted — a re-ingest or re-enable
    bumps ``updated_at`` and yields a fresh key, bypassing the 24h completed
    cache so the worker re-runs. Two enqueues for the same state share a key
    and dedupe. ``updated_at`` is stringified deterministically.
    """
    return f"extract-graph:{source_id}:{updated_at}"


def _source_updated_at(source) -> str:
    """Return the source's ``updated_at`` and ``date`` (its last index build) as one string.

    ``updated_at`` no longer moves for a write to ``date`` alone (migration
    0072), so a reingest that changed no other column is told apart by ``date``.
    """
    if not source:
        return ""
    return "|".join(str(stamp) for stamp in (source.get("updated_at"), source.get("date")) if stamp)


def _reset_graph_for_source(source_id) -> None:
    """Drop a source's existing graph so a re-enable/re-ingest rebuilds from scratch.

    Clears nodes, edges, node→chunk links and the ingest checkpoint. Run at the
    enqueue site (not inside the worker) so a broker redelivery of an interrupted
    build still resumes from its checkpoint rather than restarting from zero.
    """
    from docsgpt.graphrag.store import GraphStore

    GraphStore().delete_by_source(str(source_id))


def _publish_graph_event(user, source_id, event_type, payload, actor_id=None) -> None:
    """Publish a graph-extraction SSE event, scoped to the source. Never raises.

    It reaches the source's owner and whoever started the build; for a team's
    source, that person only (``_source_event_recipients``).
    """
    if not user:
        return
    try:
        _publish_source_event(user, actor_id, event_type, payload, scope={"kind": "source", "id": str(source_id)})
    except Exception as e:
        logging.debug(f"Failed to publish graph event {event_type}: {e}")


def _actor_kwargs(actor_id: Optional[str]) -> Dict[str, str]:
    """``{"actor_id": id}`` for a task queued on someone's behalf, else ``{}`` (the call shape stays as it was)."""
    return {"actor_id": str(actor_id)} if actor_id else {}


def _maybe_enqueue_graph_extraction(cfg, source_id, user, actor_id=None):
    """Reset and re-enqueue graph extraction after embed for a graphrag source.

    The graph lights up asynchronously once chunks are embedded, so ClassicRAG
    works immediately. A no-op for non-graphrag sources or when GraphRAG is
    unavailable. The prior graph is cleared first so a re-ingest rebuilds rather
    than accumulating stale nodes. The work is isolated so a broker hiccup can
    never fail an otherwise-successful ingest. ``actor_id`` (who added the
    knowledge) pays for the extraction and hears its events.
    """
    if cfg.kind != "graphrag":
        return
    from docsgpt.graphrag import graphrag_available

    if not graphrag_available():
        return

    source_id = str(source_id)
    try:
        from docsgpt.api.user.tasks import extract_graph

        with db_readonly() as conn:
            source = SourcesRepository(conn).get_any(source_id, user)
        _reset_graph_for_source(source_id)
        key = graph_extraction_key(source_id, _source_updated_at(source))
        extract_graph.delay(source_id, user, idempotency_key=key, **_actor_kwargs(actor_id))
    except Exception as e:
        logging.warning(
            f"Failed to enqueue graph extraction for {source_id}: {e}",
            exc_info=True,
        )


def _maybe_enqueue_graph_sync(cfg, source_id, user, task_id=None, actor_id=None):
    """Queue the graph's catch-up after a sync re-embedded a graphrag source.

    A sync stores every chunk again under a new id. Rather than reset and
    re-extract the whole source, the run carries the graph over by chunk
    content (``sync_graph_to_chunks``) and extracts only new text. A no-op for
    non-graphrag sources or when GraphRAG is unavailable; never raises, so a
    broker hiccup cannot fail a sync that succeeded.
    """
    if cfg.kind != "graphrag":
        return
    from docsgpt.graphrag import graphrag_available

    if not graphrag_available():
        return

    source_id = str(source_id)
    try:
        from docsgpt.api.user.tasks import extract_graph

        key = f"extract-graph:{source_id}:sync:{task_id or uuid.uuid4().hex}"
        extract_graph.delay(source_id, user, idempotency_key=key, sync=True, **_actor_kwargs(actor_id))
    except Exception as e:
        logging.warning(f"Failed to enqueue the graph sync for {source_id}: {e}", exc_info=True)


# Re-exported here for backward-compatible imports
# (``from docsgpt.worker import _derive_source_id`` /
# ``DOCSGPT_INGEST_NAMESPACE``) from tests and any other in-tree callers.
# New code should import from ``docsgpt.storage.db.source_ids``
# directly to avoid pulling this Celery worker module into the API
# process at import time.
from docsgpt.storage.db.source_ids import (  # noqa: E402, F401
    DOCSGPT_INGEST_NAMESPACE,
    derive_source_id as _derive_source_id,
)


def _ingest_heartbeat_loop(source_id, stop_event, interval=INGEST_HEARTBEAT_INTERVAL_SECONDS):
    """Bump ``ingest_chunk_progress.last_updated`` until ``stop_event`` is set."""
    while not stop_event.wait(interval):
        try:
            with db_session() as conn:
                IngestChunkProgressRepository(conn).bump_heartbeat(source_id)
        except Exception as e:
            logging.warning(
                f"Heartbeat failed for {source_id}: {e}", exc_info=True
            )


def _start_ingest_heartbeat(source_id):
    """Spawn the heartbeat daemon and return ``(thread, stop_event)``."""
    stop_event = threading.Event()
    thread = threading.Thread(
        target=_ingest_heartbeat_loop,
        args=(str(source_id), stop_event),
        daemon=True,
        name=f"ingest-heartbeat-{source_id}",
    )
    thread.start()
    return thread, stop_event


def _celery_will_retry(task: Any, error: Optional[BaseException]) -> bool:
    """Whether Celery's autoretry runs ``task`` again after ``error``.

    Mirrors ``celery.app.autoretry``: an error in ``autoretry_for`` and not
    in ``dont_autoretry_for``, with attempts left. A durable task that
    re-issues ``TransientParseError`` itself still has attempts left at the
    same point ``_is_final_attempt`` says otherwise. Anything it can't
    read (a direct call, a test double) counts as the last attempt.

    Args:
        task: The bound Celery task (the worker's ``self``).
        error: The error the attempt failed with.

    Returns:
        True when another attempt follows.
    """
    retries = getattr(getattr(task, "request", None), "retries", None)
    max_retries = getattr(task, "max_retries", None)
    if error is None or not isinstance(retries, int) or not isinstance(max_retries, int):
        return False
    if retries >= max_retries:
        return False
    if (
        getattr(task, "_retries_transient_parse_error", False) is True
        and isinstance(error, TransientParseError)
    ):
        return True
    autoretry_for = getattr(task, "autoretry_for", ())
    dont_autoretry_for = getattr(task, "dont_autoretry_for", ())
    if not isinstance(autoretry_for, tuple) or not isinstance(dont_autoretry_for, tuple):
        return False
    return isinstance(error, autoretry_for) and not isinstance(error, dont_autoretry_for)


def close_failed_ingest_progress(
    source_id: Optional[str],
    *,
    task: Any = None,
    error: Optional[BaseException] = None,
) -> None:
    """Close a failed ingest's progress row before ``source.ingest.failed`` goes out.

    The pages refetch on that event; left ``active``, the row would show
    as in flight (Activity › Now, the sources list) until the reconciler's
    stalled sweep. A failure Celery will retry leaves the row open: the
    source is still being ingested, and a closed row reads as failed (the
    sources list, the wiki-convert guard) through the retry wait. Best
    effort: a failure here is logged, never raised over the ingest's own
    error.

    Args:
        source_id: The source whose ingest failed; ``None`` does nothing.
        task: The bound Celery task, to tell a retried attempt from the last.
        error: The error the attempt failed with.
    """
    if not source_id or _celery_will_retry(task, error):
        return
    try:
        with db_session() as conn:
            IngestChunkProgressRepository(conn).mark_failed(str(source_id))
    except Exception:
        logging.warning("Could not close the progress row of %s", source_id, exc_info=True)


def _stop_ingest_heartbeat(thread, stop_event):
    """Signal the heartbeat daemon to exit and wait briefly for it."""
    if stop_event is not None:
        stop_event.set()
    if thread is not None:
        thread.join(timeout=5)


def _make_parse_progress_callback(task, user, source_id, start_pct, end_pct, actor_id=None):
    """Build a ``load_data`` callback mapping parse progress to
    ``[start_pct, end_pct]`` via ``update_state`` + a throttled
    ``stage='parsing'`` SSE event (to the owner, or for a team's source to
    the person who started the ingest).
    """
    span = end_pct - start_pct
    source_id_str = str(source_id)
    state = {"last_pct": -1}

    def _callback(files_done, total_files):
        if not total_files:
            return
        pct = start_pct + int((files_done / total_files) * span)
        task.update_state(
            state="PROGRESS",
            meta={"current": pct, "status": "Parsing files"},
        )
        if user and pct > state["last_pct"]:
            _publish_source_event(
                user,
                actor_id,
                "source.ingest.progress",
                {
                    "current": pct,
                    "total": total_files,
                    "files_done": files_done,
                    "stage": "parsing",
                },
                scope={"kind": "source", "id": source_id_str},
            )
            state["last_pct"] = pct

    return _callback


# How many skipped files an ingest result names; the count covers them all.
_UNPARSED_FILES_LISTED = 20


def _unparsed_files_report(reader: Any, base_dir: str) -> Dict[str, Any]:
    """The files ``reader.load_data`` skipped as unparseable, for an ingest's result and completed event.

    Args:
        reader: The ``SimpleDirectoryReader`` that read the source.
        base_dir: Directory the reported paths are made relative to.

    Returns:
        ``{"files_unparsed": n, "unparsed_files": [relative paths]}``, or ``{}`` when nothing was skipped.
    """
    failed = getattr(reader, "failed_files", None)
    if not isinstance(failed, list) or not failed:
        return {}
    paths = [os.path.relpath(str(path), start=base_dir) for path, _ in failed]
    return {"files_unparsed": len(paths), "unparsed_files": paths[:_UNPARSED_FILES_LISTED]}


def _reader_language_warnings(reader: Any, paths: Optional[Dict[str, str]] = None) -> Dict[str, LanguageWarning]:
    """Return per-file pack issues, restoring the original upload paths when available."""
    warnings = getattr(reader, "ocr_language_warnings", None)
    by_file = dict(warnings) if isinstance(warnings, dict) else {}
    # A loader may keep a file's parse even when it drops page-specific metadata.
    records = getattr(reader, "parse_records", None)
    if isinstance(records, dict):
        for name, record in records.items():
            ocr = record.get("ocr") if isinstance(record, dict) else None
            if isinstance(ocr, dict) and ocr.get("language_warning"):
                by_file.setdefault(name, ocr["language_warning"])
    if paths:
        return {paths.get(name, name): value for name, value in by_file.items()}
    return by_file


def _connector_language_warning(failed: Dict[str, incremental.FailedFile]) -> LanguageWarning:
    """Include unresolved files a sync didn't read, under their current names."""
    return summarize_warnings({file.path: file.language_warning for file in failed.values() if file.language_warning})


def _ocr_language_fields(warning: Optional[LanguageWarning]) -> Dict[str, LanguageWarning]:
    """The same actionable pack warning for event-stream and polling clients."""
    return {"ocr_language_warning": warning} if warning else {}


def _source_failure_fields(error: BaseException, file_name_map: Any = None) -> Dict[str, Any]:
    """Provide language codes and original names even if no file could be indexed."""
    if isinstance(error, OcrLanguageError):
        names = _normalize_file_name_map(file_name_map)
        files = error.warning.get("files") or ([error.filename] if error.filename else [])
        warning = {**error.warning, "files": [_get_display_name(names, path) or path for path in files]}
        return {"reason": "ocr_language_packs", "ocr_language_warning": warning}
    return failure_fields(error)


def filename_metadata(name: str) -> Dict[str, str]:
    """Every reader's file callback: the file's name as ``filename``, never as ``title`` (D14).

    The parser's title (an HTML ``<title>``, a PDF's) is left to win; a file
    without one is titled by its original name or its upstream title when its
    identity is stamped (``stamp_upload_documents``, ``stamp_connector_chunks``).
    """
    return {"filename": name}


def _upload_documents(
    docs: List[Any], source_id: Any, structure: Any, sync_manifest: Any, file_name_map: Any,
    previous: dict[str, str] | None = None,
) -> Dict[str, Any]:
    """Stamp document identity on an upload source's parsed files; returns their content hashes by key.

    Args:
        docs: The parsed documents (before chunking), ``source`` each one's stored path.
        source_id: The source.
        structure: The source's ``directory_structure`` as this run built it.
        sync_manifest: The source's ``sync_manifest`` (or the one the upload built).
        previous: Each file's original document path before a full rebuild.
        file_name_map: The source's ``file_name_map``.

    Returns:
        ``{doc_key: sha256}`` of every stored file, for the documents' catalog rows.
    """
    entries = _structure_files(structure)
    sources = {
        doc.extra_info.get("source") for doc in docs if isinstance(getattr(doc, "extra_info", None), dict)
    }
    paths = upload_original_paths({*entries, *filter(None, sources)}, sync_manifest, file_name_map, previous=previous)
    stamp_upload_documents(docs, source_id, paths, entries)
    # Each entry keeps its key, which a later reingest keeps it at.
    note_original_paths(entries, paths)
    return upload_content_hashes(paths, entries)


def _previous_upload_paths(
    source_id: str, entries: Dict[str, dict], sync_manifest: Any, file_name_map: Any,
) -> Dict[str, str]:
    """The original path the last ingest keyed each of an upload source's files by (``previous_original_paths``).

    The catalog's rows are read only when an entry, saved before entries
    recorded their path, needs them; when that read fails, such an entry
    gets the path the files give it now.

    Args:
        source_id: The source.
        entries: The file entries by stored path, as the last ingest saved them.
        sync_manifest: The source's ``sync_manifest``.
        file_name_map: The source's ``file_name_map``.

    Returns:
        ``{stored path: original relative path}``.
    """
    row_hashes: Dict[str, Any] = {}
    if len(recorded_original_paths(entries)) < len(entries):
        try:
            with db_readonly() as conn:
                row_hashes = {
                    row["doc_key"]: row.get("content_hash")
                    for row in SourceDocumentsRepository(conn).list_for_source(source_id)
                }
        except Exception as err:  # noqa: BLE001 - the files' paths are guessed as before
            logging.warning(f"Could not read the catalog of source {source_id} to key its files: {err}")
    return previous_original_paths(entries, sync_manifest, file_name_map, row_hashes)


def _note_attachments(entries: Dict[str, dict], copy_files: Optional[List[dict]], file_path: str) -> None:
    """Record on each promoted attachment's file entry the attachment and conversation it came from (M04).

    Args:
        entries: The file entries by stored path relative to the source (``_structure_files``).
        copy_files: The ingest's ``copy_files``, each naming the ``attachment_id`` (and, when it was
            sent in one, the ``conversation_id``) it copies.
        file_path: The source's storage folder, which every ``to`` is under.
    """
    for planned in copy_files or []:
        attachment_id = planned.get("attachment_id") if isinstance(planned, dict) else None
        target = str(planned.get("to") or "") if attachment_id else ""
        if not target.startswith(f"{file_path}/"):
            continue
        entry = entries.get(target[len(file_path) + 1:])
        if not isinstance(entry, dict):
            continue
        entry["attachment_id"] = str(attachment_id)
        for key, name in (("conversation_id", "conversation_id"), ("media_type", "attachment_media_type")):
            if planned.get(key):
                entry[name] = str(planned[key])


def _replace_source_documents(source_id: str, records: List[DocumentRecord], legacy: Optional[int] = None) -> None:
    """Make ``records`` the source's document catalog, once its whole index is stored (decision D39).

    For an index written whole (a first ingest, or one delivered again): the
    rows follow the index, and ``legacy``, how many of its chunks carry no
    identity (``legacy_chunk_count``), goes on the source's stamp mark with
    them. A failure leaves the source marked for a catalog
    repair (``request_catalog_repair``); when the mark fails too,
    ``CatalogRepairUnrecorded`` stops the run before it records its files.
    """
    try:
        with db_session() as conn:
            SourceDocumentsRepository(conn).replace_for_source(source_id, records, legacy)
    except Exception as e:
        logging.error(f"Error recording the documents of source {source_id}: {e}", exc_info=True)
        request_catalog_repair(source_id)


def _delete_documents(source_id: str, keys: Iterable[str]) -> None:
    """Delete documents' catalog rows, after their chunks were deleted (decision D39).

    A failure marks the source for a catalog repair; ``CatalogRepairUnrecorded``
    when the mark fails too.

    A sync that then dies before storing the documents' new chunks leaves
    neither, rather than rows naming chunks the index no longer holds.
    """
    keys = set(keys)
    if not keys:
        return
    try:
        with db_session() as conn:
            SourceDocumentsRepository(conn).delete_keys(source_id, keys)
    except Exception as e:
        logging.error(f"Error removing documents of source {source_id} from its catalog: {e}", exc_info=True)
        request_catalog_repair(source_id)


def _write_document_changes(
    source_id: str,
    records: List[DocumentRecord],
    keep_keys: Iterable[str],
    moved: Iterable[DocumentRecord] = (),
    refreshed: Iterable[Relocation] = (),
) -> None:
    """Record a file-by-file change in the catalog, after its chunk writes and deletes (decision D39).

    A failure marks the source for a catalog repair (``request_catalog_repair``);
    ``CatalogRepairUnrecorded`` when the mark fails too, so the sync stores no manifest.

    Args:
        source_id: The source.
        records: The documents whose chunks this run stored.
        keep_keys: The key of every document the index still holds; any other row goes.
        moved: The documents whose chunks only took a new path, name or link
            (a metadata-only rewrite): only those fields of their rows change.
        refreshed: Connector files whose listed facts alone changed, their
            chunks left as they were: their rows take the facts (``Relocation.facts_record``).
    """
    moved = list(moved)
    refreshed = list(refreshed)
    try:
        with db_session() as conn:
            repo = SourceDocumentsRepository(conn)
            repo.upsert(source_id, records)
            if refreshed:
                rows = {row["doc_key"]: row for row in repo.list_for_source(source_id)}
                moved += [
                    record for record in (move.facts_record(rows.get(connector_key(move.entry))) for move in refreshed)
                    if record
                ]
            repo.relocate(source_id, moved)
            repo.prune(source_id, {*keep_keys, *(record.doc_key for record in [*records, *moved])})
    except Exception as e:
        # The chunks are stored and the manifest will say so: the stamp pass
        # rebuilds the rows from them, embedding nothing.
        logging.error(f"Error recording the document changes of source {source_id}: {e}", exc_info=True)
        request_catalog_repair(source_id)


def _normalize_file_name_map(file_name_map):
    if not file_name_map:
        return {}
    if isinstance(file_name_map, str):
        try:
            file_name_map = json.loads(file_name_map)
        except Exception:
            return {}
    return file_name_map if isinstance(file_name_map, dict) else {}


def _get_display_name(file_name_map, rel_path):
    if not file_name_map or not rel_path:
        return None
    if rel_path in file_name_map:
        return file_name_map[rel_path]
    base_name = os.path.basename(rel_path)
    return file_name_map.get(base_name)


def _apply_display_names_to_structure(structure, file_name_map, prefix=""):
    if not isinstance(structure, dict) or not file_name_map:
        return structure
    for name, node in structure.items():
        if isinstance(node, dict) and "type" in node and "size_bytes" in node:
            rel_path = f"{prefix}/{name}" if prefix else name
            display_name = _get_display_name(file_name_map, rel_path)
            if display_name:
                node["display_name"] = display_name
        elif isinstance(node, dict):
            next_prefix = f"{prefix}/{name}" if prefix else name
            _apply_display_names_to_structure(node, file_name_map, next_prefix)
    return structure


def _sync_generation(source: dict) -> Optional[str]:
    """The ``sync_manifest`` generation of a source row; ``None`` when no sync has run on it."""
    manifest = source.get("sync_manifest")
    if isinstance(manifest, str):
        try:
            manifest = json.loads(manifest)
        except ValueError:
            return None
    if not isinstance(manifest, dict) or manifest.get("writing"):
        # A request is changing the files right now (or died doing so): what
        # this run reads may be part of the change, and must not be vouched for.
        return None
    generation = manifest.get("generation")
    return generation if isinstance(generation, str) and generation else None


def _record_sync_manifest(source_id: str, user: str, sync_manifest: Any) -> None:
    """Store the record of the files a new source was ingested from.

    Written once the index holds those files, so the record's "index is
    current" is true. A failure only costs the source's first sync an upload
    of every file. A source that already has a record keeps it: an ingest
    that runs again (a redelivered task) after a sync changed the files must
    not bring back the hashes of the files it was first given.

    Args:
        source_id: The source's id.
        user: The source's owner.
        sync_manifest: The record the upload built, or ``None``.
    """
    if not isinstance(sync_manifest, dict) or not looks_like_uuid(str(source_id)):
        return
    try:
        with db_session() as conn:
            repo = SourcesRepository(conn)
            row = repo.get_for_update(str(source_id), user)
            if row is None or row.get("sync_manifest"):
                return
            repo.update(str(source_id), user, {"sync_manifest": sync_manifest})
    except Exception as e:
        logging.error(f"Error recording the uploaded files of source {source_id}: {e}", exc_info=True)


def _mark_sync_indexed(source_id: str, generation: Optional[str]) -> bool:
    """Mark the index current for ``generation``; a failure only costs the next sync a reingest.

    Returns:
        bool: Whether the mark was set: the index reflects the stored files as a sync left them.
    """
    if not generation:
        return False
    try:
        with db_session() as conn:
            return SourcesRepository(conn).mark_sync_indexed(source_id, generation)
    except Exception as e:
        logging.error(f"Error marking the index current for source {source_id}: {e}", exc_info=True)
        return False


def _structure_files(structure: Any, prefix: str = "") -> Dict[str, dict]:
    """Every file entry of a ``directory_structure``, keyed by its path relative to the source.

    Args:
        structure: A ``directory_structure`` mapping, or a subtree of one.
        prefix: The path of ``structure`` itself.

    Returns:
        ``{"guide/a.md": {"type": ..., "size_bytes": ..., "sha256": ...}}``.
    """
    files: Dict[str, dict] = {}
    if not isinstance(structure, dict):
        return files
    for name, node in structure.items():
        path = os.path.join(prefix, name) if prefix else name
        if isinstance(node, dict) and "type" in node and "size_bytes" in node:
            files[path] = node
        elif isinstance(node, dict):
            files.update(_structure_files(node, path))
    return files


#: ``sources.metadata`` key: the files a reingest is changing the chunks of,
#: from before the first chunk change until a clean finish.
_REINGEST_PENDING = "reingest_pending"


def _is_file_entry(node: Any) -> bool:
    """Whether a ``directory_structure`` node is a file's entry rather than a folder."""
    return isinstance(node, dict) and "type" in node and "size_bytes" in node


def _structure_with_pending(old: Any, new: Any, added: List[str], changed: List[str]) -> dict:
    """A ``directory_structure`` that says which files a reingest is about to re-chunk.

    The files a run adds are listed (as the new structure has them), and the
    ones it edits or removes stay listed, all without a ``sha256``. A file
    stored without a hash counts as edited, so if the run dies between
    changing the chunks and saving the final structure, the next run deletes
    whatever chunks those files have and, where the file is (still, or
    again) stored, embeds it again. An edited file's entry takes its upload
    facts (who uploaded it, :data:`UPLOAD_FACT_KEYS`) and its size from
    ``new``, which holds the replacing upload's: a retry has no hash to tell
    the bytes apart by.

    An added file is left out when a file or folder ``old`` lists is in its
    way (``guide`` was a file and is a folder now): the old entries are the
    only note of chunks still to remove, and the next run deletes an added
    file's chunks before it embeds them anyway.

    Args:
        old: The source's saved ``directory_structure``.
        new: The structure of the files as they are now.
        added: Paths in ``new`` only.
        changed: Paths in ``old`` whose chunks are about to be deleted:
            edited files and removed ones.

    Returns:
        A copy of ``old`` with those entries pending; ``old`` and ``new`` are not changed.
    """
    pending = copy.deepcopy(old) if isinstance(old, dict) else {}
    new_files = _structure_files(new)
    for rel_path in [*changed, *added]:
        parts = rel_path.split(os.sep)
        node = pending
        for part in parts[:-1]:
            child = node.get(part)
            if child is None:
                child = node[part] = {}
            if not isinstance(child, dict) or _is_file_entry(child):
                node = None
                break
            node = child
        if node is None:
            continue
        entry = node.get(parts[-1])
        if entry is None:
            entry = new_files.get(rel_path)
        if _is_file_entry(entry):
            entry = {key: value for key, value in entry.items() if key != "sha256"}
            replacement = new_files.get(rel_path)
            if _is_file_entry(replacement):
                # Who uploaded the bytes now stored (``note_uploads``): a retry finds no
                # hash to compare and keeps the pending entry's, so they must be the new ones;
                # so must their size, which it compares instead.
                for key in (*UPLOAD_FACT_KEYS, "size_bytes"):
                    entry.pop(key, None)
                    if key in replacement:
                        entry[key] = replacement[key]
            node[parts[-1]] = entry
    return pending


def _file_content_changed(old: dict, new: dict) -> bool:
    """Whether a file kept at the same path has new content, by its ``sha256``.

    An old entry without a hash (ingested before hashes were stored) counts as
    changed. A new entry without one cannot be compared and counts as unchanged.
    """
    new_hash = new.get("sha256")
    return bool(new_hash) and old.get("sha256") != new_hash


def _download_source_files_to_dir(storage, source_file_path, temp_dir) -> bool:
    """Mirror a source's stored files into ``temp_dir``, preserving structure.

    Returns:
        bool: Whether every stored file was copied. A file that could not be
        read is logged and left out, so what the caller then scans is not the
        whole source.
    """
    complete = True
    if not storage.is_directory(source_file_path):
        return complete
    for storage_file_path in storage.list_files(source_file_path):
        if storage.is_directory(storage_file_path):
            continue
        rel_path = os.path.relpath(storage_file_path, source_file_path)
        local_file_path = os.path.join(temp_dir, rel_path)
        os.makedirs(os.path.dirname(local_file_path), exist_ok=True)
        try:
            file_data = storage.get_file(storage_file_path)
            with open(local_file_path, "wb") as f:
                f.write(file_data.read())
        except Exception as e:
            logging.error(f"Error downloading file {storage_file_path}: {e}")
            complete = False
            continue
    return complete


# Define a function to generate a random string of a given length.


def generate_random_string(length):
    return "".join([string.ascii_letters[i % 52] for i in range(length)])


# Zip extraction security limits. Kept as module constants for backward
# compatibility with worker callers/tests; values come from operator settings.
MAX_UNCOMPRESSED_SIZE = settings.UPLOAD_MAX_ARCHIVE_BYTES
MAX_FILE_COUNT = settings.UPLOAD_MAX_ARCHIVE_FILES
MAX_COMPRESSION_RATIO = settings.UPLOAD_MAX_ARCHIVE_RATIO


def _is_path_safe(base_path: str, target_path: str) -> bool:
    """
    Check if target_path is safely within base_path (prevents zip slip attacks).

    Args:
        base_path: The base directory where extraction should occur.
        target_path: The full path where a file would be extracted.

    Returns:
        True if the path is safe, False otherwise.
    """
    # Resolve to absolute paths and check containment
    base_resolved = os.path.realpath(base_path)
    target_resolved = os.path.realpath(target_path)
    return target_resolved.startswith(base_resolved + os.sep) or target_resolved == base_resolved


def _validate_zip_safety(zip_path: str, extract_to: str) -> None:
    """
    Validate a zip file for security issues before extraction.

    Checks for:
    - Zip bombs (excessive compression ratio or uncompressed size)
    - Too many files
    - Path traversal attacks (zip slip)

    Args:
        zip_path: Path to the zip file.
        extract_to: Destination directory.

    Raises:
        ZipExtractionError: If the zip file fails security validation.
    """
    del extract_to  # Path checks are platform-independent inside the validator.
    validate_zip_archive(
        zip_path,
        ZipExtractionLimits(
            max_uncompressed_bytes=MAX_UNCOMPRESSED_SIZE,
            max_files=MAX_FILE_COUNT,
            max_compression_ratio=MAX_COMPRESSION_RATIO,
            max_member_bytes=settings.UPLOAD_MAX_FILE_BYTES,
            max_depth=RECURSION_DEPTH,
        ),
    )


def extract_zip_recursive(
    zip_path: str,
    extract_to: str,
    current_depth: int = 0,
    max_depth: int = 5,
    _budget: ZipExtractionBudget | None = None,
) -> None:
    """
    Recursively extract zip files with security protections.

    Security measures:
    - Limits recursion depth to prevent infinite loops
    - Validates uncompressed size to prevent zip bombs
    - Limits number of files to prevent resource exhaustion
    - Checks compression ratio to detect zip bombs
    - Validates paths to prevent zip slip attacks

    Args:
        zip_path (str): Path to the zip file to be extracted.
        extract_to (str): Destination path for extracted files.
        current_depth (int): Current depth of recursion.
        max_depth (int): Maximum allowed depth of recursion to prevent infinite loops.

    Raises:
        ZipExtractionError: If the archive fails safety validation, so ingestion
            fails loudly instead of indexing an empty directory.
    """
    if current_depth > max_depth:
        logging.warning(f"Reached maximum recursion depth of {max_depth}")
        return

    try:
        budget = _budget or ZipExtractionBudget()
        extract_zip_safely(
            zip_path,
            extract_to,
            ZipExtractionLimits(
                max_uncompressed_bytes=MAX_UNCOMPRESSED_SIZE,
                max_files=MAX_FILE_COUNT,
                max_compression_ratio=MAX_COMPRESSION_RATIO,
                max_member_bytes=settings.UPLOAD_MAX_FILE_BYTES,
                max_depth=max_depth - current_depth,
            ),
            budget,
        )
        os.remove(zip_path)  # Remove the zip file after extracting

    except ZipExtractionError as e:
        logging.error(
            "Zip security validation failed for %s: %s",
            safe_zip_error_message(zip_path),
            safe_zip_error_message(e),
        )
        # Remove the potentially malicious zip file
        try:
            os.remove(zip_path)
        except OSError:
            pass
        raise
    except Exception as e:
        logging.error(
            "Error extracting zip file %s: %s",
            safe_zip_error_message(zip_path),
            safe_zip_error_message(e),
            exc_info=True,
        )
        raise


def download_file(url, params, dest_path):
    try:
        response = requests.get(url, params=params, timeout=100)
        response.raise_for_status()
        with open(dest_path, "wb") as f:
            f.write(response.content)
    except requests.RequestException as e:
        logging.error(f"Error downloading file: {e}")
        raise


def _worker_api_url() -> str:
    """Where the worker reaches the API for its own calls: WORKER_API_URL, else API_URL.

    Returns:
        The base URL, without a path.
    """
    return settings.WORKER_API_URL or settings.API_URL


def upload_index(full_path: str, file_data: Dict[str, Any]) -> Dict[str, Any]:
    """Send a built index and the source's fields to the API, which stores them.

    Args:
        full_path: The local directory holding the index (FAISS files).
        file_data: The source's fields, as the form of ``/api/upload_index``.

    Returns:
        The API's JSON answer (``{}`` when the body isn't a JSON object). For a
        sync the API refuses with ``{"status": "skipped", "reason": "gone" | "wiki"}``
        when the source was deleted, or became a wiki, while the sync ran.

    Raises:
        requests.RequestException: The call failed or answered an HTTP error.
        FileNotFoundError: An index file the store builds is missing.
    """
    from docsgpt.vectorstore.vector_creator import VectorCreator

    files: Dict[str, Any] = {}
    try:
        headers = {}
        if settings.INTERNAL_KEY:
            headers["X-Internal-Key"] = settings.INTERNAL_KEY

        # A store that builds its index as local files (FAISS) sends them along;
        # the others wrote theirs as they embedded.
        for field, path in VectorCreator.store_class(settings.VECTOR_STORE).index_files(full_path).items():
            files[field] = open(path, "rb")
        response = requests.post(
            urljoin(_worker_api_url(), "/api/upload_index"),
            data={**file_data, "vector_store": settings.VECTOR_STORE},
            headers=headers,
            timeout=100,
            **({"files": files} if files else {}),
        )
        response.raise_for_status()
    except (requests.RequestException, FileNotFoundError) as e:
        logging.error(f"Error uploading index: {e}")
        raise
    finally:
        for file in files.values():
            file.close()
    try:
        answer = response.json()
    except ValueError:
        answer = None
    status = answer.get("status") if isinstance(answer, dict) else None
    if status not in ("ok", "skipped"):
        if status is not None:
            raise RuntimeError(f"The API could not store the index: {status}")
        if file_data.get("store_rebuild"):
            raise RuntimeError("The API did not confirm publication of the rebuilt index")
    return answer if isinstance(answer, dict) else {}


def _upload_refusal(answer: Any) -> Optional[str]:
    """Why the API refused a sync's upload (``gone`` or ``wiki``), or ``None`` when it stored it.

    Args:
        answer: What ``upload_index`` returned (``None`` from a stub counts as stored).

    Returns:
        The refusal's reason, or ``None``.
    """
    if isinstance(answer, dict) and answer.get("status") == "skipped":
        return str(answer.get("reason") or "gone")
    return None


def _drop_refused_sync_vectors(reason: str, source_id: str) -> None:
    """Clear what a refused sync wrote to the vector store for a source deleted while it ran.

    A sync that rebuilds in place wipes and re-fills the source's chunks before
    it uploads; on a store that writes as it embeds they are already written
    under the source's id, and the delete that ran meanwhile has already
    cleared it, so nothing else would. (A staged rebuild wrote under its
    staging id, which the sync drops itself: ``discard_staged_index``.)
    A store that builds index files (FAISS) keeps them in the sync's scratch
    directory, which the API never saved. A source that became a wiki keeps
    its chunks: they may already be the wiki's pages. Best effort: a failure
    is logged.

    Args:
        reason: The API's refusal.
        source_id: The source.
    """
    from docsgpt.vectorstore.vector_creator import VectorCreator

    if reason != "gone" or VectorCreator.store_class(settings.VECTOR_STORE).builds_index_files():
        return
    try:
        VectorCreator.create_vectorstore(
            settings.VECTOR_STORE, source_id=source_id, embeddings_key=settings.EMBEDDINGS_KEY,
        ).delete_index()
    except Exception as err:  # noqa: BLE001 - the sync's outcome is already decided
        logging.warning(f"Could not drop the vectors of deleted source {source_id}: {err}")


# Define the main function for ingesting and processing documents.


def _store_refusal_on_delivery(
    queued: dict, user: str, actor_id: str | None, store_rebuild: dict | None = None,
) -> dict | None:
    """Check a retried upload or direct remote job before downloads, paid work and shortcuts.

    An upload with a repeatable id may have published once before a
    redelivery. Jobs with a freshly minted id have no earlier index.
    """
    source_id = queued["source_id"]
    with db_readonly() as conn:
        row = SourcesRepository(conn).get_any(source_id, user)
    if (row is None and store_rebuild is None) or (row is not None and source_store.can_write(row, store_rebuild)):
        return None
    reason = source_store.refusal_reason(row)
    _publish_source_event(
        user, actor_id, "source.ingest.failed", {**queued, "reason": reason, "error": _SYNC_SKIP_MESSAGES[reason]},
        scope={"kind": "source", "id": source_id},
    )
    return {"status": "skipped", "reason": reason}


def ingest_worker(
    self,
    directory,
    formats,
    job_name,
    file_path,
    filename,
    user,
    retriever="classic",
    file_name_map=None,
    config=None,
    idempotency_key=None,
    source_id=None,
    copy_files=None,
    folder_id=None,
    actor_id=None,
    sync_manifest=None,
    *,
    rebuild_source: dict | None = None,
    store_rebuild: dict | None = None,
):
    """
    Ingest and process documents.

    Args:
        self: Reference to the instance of the task.
        directory (str): Specifies the directory for ingesting ('inputs' or 'temp').
        formats (list of str): List of file extensions to consider for ingestion (e.g., [".rst", ".md"]).
        job_name (str): Name of the job for this ingestion task (original, unsanitized).
        file_path (str): Complete file path to use consistently throughout the pipeline.
        filename (str): Original unsanitized filename provided by the user.
        user (str): Identifier for the user initiating the ingestion (original, unsanitized).
        retriever (str): Type of retriever to use for processing the documents.
        file_name_map (dict|str|None): Optional mapping of safe relative paths to original filenames.
        config (dict|None): Per-source ``SourceConfig`` dict. ``None``/``{}`` →
            classic defaults (byte-identical to prior behavior).
        idempotency_key (str|None): When provided, the ``source_id`` is derived
            deterministically from the key so a retried task reuses the same
            source row instead of duplicating it.
        source_id (str|None): UUID minted by the HTTP route and returned in
            its response. When supplied, the worker uses it verbatim so SSE
            envelopes carry the same id the frontend already has — required
            for non-idempotent uploads where the route can't predict
            ``_derive_source_id(idempotency_key)``.
        copy_files (list[dict]|None): Stored files to copy into the source
            first, ``{"from": storage path, "to": storage path}`` each (a
            Knowledge source made from chat attachments). The copy runs here
            rather than in the request; a retry copies again, harmlessly.
        folder_id (str|None): One of the uploader's source folders to file
            the new source in; the API files it in the write that stores it.
        actor_id (str|None): The uploader, when ``user`` is a team's principal:
            the new source names them as its creator, and its events reach them.

        rebuild_source: A source under the reingest lock. Rebuild all its stored files from scratch.
        store_rebuild: The chunk-setting confirmation checked by the reingest worker.

    Returns:
        dict: Information about the completed ingestion task, including input parameters and a "limited" flag.
    """
    input_files = None
    recursive = True
    limit = None
    exclude = True
    sample = False

    storage = StorageCreator.get_storage()

    logging.info(f"Ingest path: {file_path}", extra={"user": user, "job": job_name})

    # Source id resolution order:
    #   1. Caller-supplied ``source_id`` (HTTP route minted + returned to
    #      the frontend) — keeps the route response and the SSE event
    #      payloads in lockstep on the non-idempotent path.
    #   2. Deterministic uuid5 from ``idempotency_key`` — retried tasks
    #      reuse the original source row instead of duplicating it.
    #   3. Fresh uuid4 (caller has neither) — opaque, single-shot only.
    if source_id:
        source_uuid = uuid.UUID(source_id)
    else:
        source_uuid = _derive_source_id(idempotency_key)
    source_id_for_events = str(source_uuid)
    # Only emit ``queued`` on the original attempt. Celery retries re-run
    # the body, and re-publishing here would oscillate the toast through
    # ``queued`` again between ``failed`` and ``completed``.
    queued = {
        "job_name": job_name,
        "filename": filename,
        "source_id": source_id_for_events,
        "operation": "upload",
    }
    if rebuild_source is None and self.request.retries == 0:
        _publish_source_event(
            user,
            actor_id,
            "source.ingest.queued",
            queued,
            scope={"kind": "source", "id": source_id_for_events},
        )
    elif rebuild_source is None:
        # The failed attempt before cleared the Activity marker.
        _mark_ingest_running(user, actor_id, queued)
    progress_user, progress_actor = _progress_recipients(user, actor_id)

    # Wrap the entire body in try/except so a failure between the
    # ``queued`` publish above and the inner work (e.g. tempdir
    # creation, OS-level resource exhaustion) still emits a terminal
    # ``failed`` event rather than leaving the toast wedged on
    # 'training' until the polling fallback rescues it 30s later.
    try:
        if rebuild_source is None and (source_id or idempotency_key):
            refusal = _store_refusal_on_delivery(queued, user, actor_id)
            if refusal:
                return refusal
        for copy in copy_files or []:
            original = storage.get_file(copy["from"])
            try:
                storage.save_file(original, copy["to"])
            finally:
                original.close()

        # Whether every uploaded file reached the reader; see ``_record_sync_manifest``.
        read_all = True
        with tempfile.TemporaryDirectory() as temp_dir:
            os.makedirs(temp_dir, exist_ok=True)

            if storage.is_directory(file_path):
                # Handle directory case
                logging.info(f"Processing directory: {file_path}")
                files_list = storage.list_files(file_path)

                for storage_file_path in files_list:
                    if storage.is_directory(storage_file_path):
                        continue

                    # Create relative path structure in temp directory
                    rel_path = os.path.relpath(storage_file_path, file_path)
                    local_file_path = os.path.join(temp_dir, rel_path)

                    os.makedirs(os.path.dirname(local_file_path), exist_ok=True)

                    # Download file
                    try:
                        file_data = storage.get_file(storage_file_path)
                        with open(local_file_path, "wb") as f:
                            f.write(file_data.read())
                    except Exception as e:
                        logging.error(
                            f"Error downloading file {storage_file_path}: {e}"
                        )
                        read_all = False
                        continue
            else:
                # Handle single file case
                temp_filename = os.path.basename(file_path)
                temp_file_path = os.path.join(temp_dir, temp_filename)

                file_data = storage.get_file(file_path)
                with open(temp_file_path, "wb") as f:
                    f.write(file_data.read())

                # Handle zip files
                if temp_filename.lower().endswith(".zip"):
                    logging.info(f"Extracting zip file: {temp_filename}")
                    extract_zip_recursive(
                        temp_file_path,
                        temp_dir,
                        current_depth=0,
                        max_depth=RECURSION_DEPTH,
                    )

            self.update_state(state="PROGRESS", meta={"current": 1})
            if sample:
                logging.info(f"Sample mode enabled. Using {limit} documents.")
            reader = SimpleDirectoryReader(
                input_dir=temp_dir,
                input_files=input_files,
                recursive=recursive,
                required_exts=formats,
                exclude_hidden=exclude,
                file_metadata=filename_metadata,
                parse_cache_user=user,
            )
            check_file_count(len(getattr(reader, "input_files", None) or []))
            old_entries = None
            previous_paths = None
            if rebuild_source is not None:
                old_entries = _structure_files(_json_object(rebuild_source.get("directory_structure")))
                current = _structure_files(reader.scan_directory())
                if not read_all or not current or old_entries.keys() - current.keys():
                    raise _incomplete_rebuild(old_entries.keys() - current.keys(), recorded_original_paths(old_entries))
                previous_paths = _previous_upload_paths(source_id_for_events, old_entries, sync_manifest, file_name_map)
            # Parsing/OCR owns 1-50% of the bar; embedding takes 50-100%.
            # Remote OCR is billed, as it is sent, to whoever added the files.
            with _ocr_billed(user, actor_id, str(source_uuid), config=config) as ocr_tally:
                try:
                    raw_docs = reader.load_data(
                        progress_callback=_make_parse_progress_callback(
                            self, user, source_uuid, start_pct=1, end_pct=50, actor_id=actor_id,
                        )
                    )
                except OcrLanguageError:
                    # If no text survived, the reader raised before the check below.
                    if previous_paths is not None:
                        _require_complete_ocr(reader, (), previous_paths)
                    raise
                finally:
                    if rebuild_source is not None:
                        _save_source_ocr(source_id_for_events, user, ocr_tally)

            directory_structure = getattr(reader, "directory_structure", {})
            # A file that failed to parse is stored without its hash, so a
            # reingest counts it as edited and tries it again; the others it
            # leaves unparsed.
            stored_entries = _structure_files(directory_structure)
            # So is a file that needs OCR which was refused for this ingest
            # (the payer is out of allowance): left out, or indexed from its
            # text layer alone, and read again by a reingest.
            ocr_left_out, ocr_kept = _ocr_refused_files(reader, raw_docs, temp_dir)
            incomplete = {
                **_reader_failures(reader, temp_dir), **_incomplete_files(raw_docs, temp_dir),
                **ocr_left_out, **ocr_kept,
            }
            if previous_paths is not None:
                _require_complete_ocr(reader, raw_docs, previous_paths, incomplete)
                if incomplete or not raw_docs:
                    raise _incomplete_rebuild(incomplete, previous_paths)
            for rel_path in incomplete:
                stored_entries.get(rel_path, {}).pop("sha256", None)
            logging.info(f"Directory structure from reader: {directory_structure}")
            file_name_map = _normalize_file_name_map(file_name_map)
            # Who uploaded every file (the person, not a team principal); a promoted attachment's lineage.
            note_uploads(stored_entries, actor_id or user, old_entries)
            _note_attachments(stored_entries, copy_files, file_path)
            # Each file's identity, keyed by the path it was uploaded under (not its stored name).
            content_hashes = _upload_documents(
                raw_docs, source_uuid, directory_structure, sync_manifest, file_name_map,
                previous=previous_paths,
            )
            language_warning = summarize_warnings(
                _reader_language_warnings(reader, recorded_original_paths(stored_entries))
            )
            if file_name_map:
                directory_structure = _apply_display_names_to_structure(
                    directory_structure, file_name_map
                )

            cfg = SourceConfig.parse(config)
            chunker = ChunkerCreator.create_chunker(
                cfg.chunking.strategy,
                chunking_strategy=cfg.chunking.strategy,
                max_tokens=cfg.chunking.max_tokens,
                min_tokens=cfg.chunking.min_tokens,
                chunk_overlap=cfg.chunking.chunk_overlap,
                duplicate_headers=cfg.chunking.duplicate_headers,
            )
            raw_docs = chunker.chunk(documents=raw_docs)

            docs = [Document.to_vector_format(raw_doc) for raw_doc in raw_docs]
            tokens = count_tokens_docs(docs)
            check_token_count(tokens, token_limit_for(user))

            vector_store_path = os.path.join(temp_dir, "vector_store")
            os.makedirs(vector_store_path, exist_ok=True)

            staged = None
            if rebuild_source is not None:
                if not chunk_totals(docs)["chunk_count"]:
                    raise RuntimeError(_INCOMPLETE_STORE_REBUILD)
                begin_catalog_write(source_id_for_events)
                staged = staged_index_id(source_id_for_events)
            heartbeat_thread, heartbeat_stop = _start_ingest_heartbeat(source_uuid)
            try:
                embedded = embed_and_store_documents(
                    docs, vector_store_path, source_uuid, self,
                    attempt_id=getattr(self.request, "id", None),
                    user_id=progress_user,
                    **_actor_kwargs(progress_actor),
                    progress_start=50, progress_end=100,
                    **({"index_id": staged} if staged else {}),
                )
            finally:
                _stop_ingest_heartbeat(heartbeat_thread, heartbeat_stop)
            # The pipeline checks its destination before reporting completion.
            # An unfinished checkpoint must also prevent publication.
            assert_index_complete(source_uuid)

            self.update_state(state="PROGRESS", meta={"current": 100})

            if sample:
                for i in range(min(5, len(raw_docs))):
                    logging.info(f"Sample document {i}: {raw_docs[i]}")
            file_data = {
                "name": job_name,
                "file": filename,
                "user": user,
                "tokens": tokens,
                **chunk_totals(docs),
                "id": source_id_for_events,
                "type": "local",
                "file_path": file_path,
                "directory_structure": json.dumps(directory_structure),
                **_creator_field(user, actor_id),
            }
            if file_name_map:
                file_data["file_name_map"] = json.dumps(file_name_map)
            if config:
                file_data["config"] = json.dumps(config)

            if folder_id:
                file_data["folder_id"] = folder_id
            if rebuild_source is not None:
                file_data["operation"] = "sync"
                if store_rebuild:
                    file_data["store_rebuild"] = json.dumps(store_rebuild)
                if staged:
                    file_data["staged"] = "1"
            refused = _upload_refusal(upload_index(vector_store_path, file_data))
            if refused:
                if staged:
                    discard_staged_index(source_id_for_events)
                raise RuntimeError(_SYNC_SKIP_MESSAGES.get(refused, "The index was not stored"))
            documents = records_from_chunks(
                docs, content_hashes, fetched_at=datetime.datetime.now(datetime.timezone.utc),
            )
            if staged:
                _publish_staged_index(
                    source_id_for_events, staged, embedded, file_data, documents, legacy_chunk_count(docs),
                )
            else:
                _replace_source_documents(source_id_for_events, documents, legacy_chunk_count(docs))
            if rebuild_source is None:
                _save_source_ocr(source_id_for_events, user, ocr_tally)
            _save_ocr_skipped(
                source_id_for_events, user, ocr_tally.refused(), actor_id, language_warning=language_warning,
            )
            if rebuild_source is not None:
                if not store_rebuild:
                    # A missing file-based index rebuilt on the same backend.
                    with db_session() as conn:
                        source_store.finish_rechunk(SourcesRepository(conn), rebuild_source)
                end_catalog_write(source_id_for_events)
                return {
                    "status": "completed", "user": user, "source_id": source_id_for_events, "tokens": tokens,
                    "chunks_added": file_data["chunk_count"], "chunks_deleted": 0,
                    "index_current": _mark_sync_indexed(source_id_for_events, _sync_generation(rebuild_source)),
                }
            # A file that could not be read or parsed was not indexed: without
            # a record the source's first sync uploads the files and indexes
            # them all.
            if getattr(reader, "failed_files", None) or language_warning:
                read_all = False
            _record_sync_manifest(source_id_for_events, user, sync_manifest if read_all else None)
            _publish_source_event(
                user,
                actor_id,
                "source.ingest.completed",
                {
                    "source_id": source_id_for_events,
                    "filename": filename,
                    "tokens": tokens,
                    "operation": "upload",
                    **_ocr_language_fields(language_warning),
                    # Forward-looking contract: ``limited`` is always
                    # ``False`` today but is carried on the wire so a
                    # future token-cap detection path can flip it and
                    # the frontend slice / UploadToast already react.
                    "limited": False,
                },
                scope={"kind": "source", "id": source_id_for_events},
            )
            _maybe_enqueue_graph_extraction(cfg, source_id_for_events, user, actor_id)
    except Exception as e:
        if rebuild_source is not None:
            # The reingest worker owns the terminal event and retry bookkeeping.
            raise
        logging.error(f"Error in ingest_worker: {e}", exc_info=True)
        close_failed_ingest_progress(source_id_for_events, task=self, error=e)
        if not _celery_will_retry(self, e):
            _publish_source_event(
                user,
                actor_id,
                "source.ingest.failed",
                {
                    "source_id": source_id_for_events,
                    "filename": filename,
                    "operation": "upload",
                    "error": str(e)[:1024],
                    **_source_failure_fields(e, file_name_map),
                },
                scope={"kind": "source", "id": source_id_for_events},
            )
        raise
    return {
        "directory": directory,
        "formats": formats,
        "name_job": job_name,  # Use original job_name
        "filename": filename,
        "user": user,  # Use original user
        "limited": False,
        **_ocr_language_fields(language_warning),
    }


# Why a source can't be re-ingested, as its failed event says it.
_INCOMPLETE_STORE_REBUILD = (
    "The source is incomplete. Restore missing files or resolve read, OCR or size limits before rebuilding."
)
_UNRECORDED_STORE_REBUILD = "Could not record the rebuilt index. Check source settings before trying again."
_REINGEST_NO_FILES = "This source keeps no files to re-ingest; sync it to rebuild it"
_REINGEST_WIKI = "This source is a wiki now; its pages are edited in place and it isn't re-ingested"


def _partial_record(record: Any) -> bool:
    """Recognize incomplete parse records, including ones without the top-level flag."""
    if not isinstance(record, dict):
        return False
    ocr = record.get("ocr")
    return bool(record.get("partial")) or (
        isinstance(ocr, dict)
        and any(ocr.get(key) for key in ("pages_failed", "pages_refused", "refused", "language_warning"))
    )


def _partial_parse(doc: Any) -> bool:
    """Check both forms of a document's OCR diagnostics, before and after chunking."""
    return incomplete_ocr(getattr(doc, "extra_info", None) or {}) or _partial_record(getattr(doc, "parse", None))


class _RebuildLanguageError(OcrLanguageError):
    """A rebuild needs every requested language, even when some text was readable."""

    def __str__(self) -> str:
        """Name the files without claiming the parser returned no text."""
        return f"OCR is incomplete for {self.filename}. {warning_text(self.warning)}"


def _incomplete_rebuild(files: Iterable[str], paths: dict[str, str] | None = None) -> RuntimeError:
    """The refusal of an incomplete rebuild, naming the first files an upload's editor must fix or delete.

    Args:
        files: Stored paths of the files that could not be read whole; may be empty.
        paths: Original upload paths by stored name.
    """
    names = sorted((paths or {}).get(path, path) for path in files)
    if not names:
        return RuntimeError(_INCOMPLETE_STORE_REBUILD)
    more = f" and {len(names) - 5} more" if len(names) > 5 else ""
    return RuntimeError(f"{_INCOMPLETE_STORE_REBUILD} Fix or delete these files: {', '.join(names[:5])}{more}.")


def _require_complete_ocr(
    reader: Any, docs: Iterable[Any], paths: dict[str, str] | None = None, unread: Iterable[str] = (),
) -> None:
    """Check a recovery read before chunking discards file diagnostics.

    Collect pack issues from both omitted files and readable documents so a
    generic incomplete-source error cannot hide the instructions for repair.

    Args:
        reader: The directory reader or remote loader.
        docs: Parsed documents, before chunking.
        paths: Original upload paths by stored name.
        unread: Stored paths already known to be incomplete, for the error.
    """
    records = getattr(reader, "parse_records", None)
    by_file = _reader_language_warnings(reader)
    partial = _refused_any(reader) or (isinstance(records, dict) and any(map(_partial_record, records.values())))
    for doc in docs:
        if not _partial_parse(doc):
            continue
        partial = True
        meta = getattr(doc, "extra_info", None) or {}
        issue = meta.get("ocr_language_warning") or _parse_ocr(doc).get("language_warning")
        name = meta.get("key") or meta.get("file_path") or meta.get("source") or getattr(doc, "doc_id", None)
        if issue and name:
            by_file[str(name)] = issue
    warning = summarize_warnings({(paths or {}).get(name, name): issue for name, issue in by_file.items()})
    if warning:
        raise _RebuildLanguageError(warning, ", ".join(warning["files"][:5]))
    if partial:
        raise _incomplete_rebuild(unread, paths)


def _reembed_for_current_model(source: Dict[str, Any], user: str) -> Optional[int]:
    """Re-embed a source built by another embedding model with the configured one, and record the model.

    A reingest reads only the files that changed, and their chunks must not sit
    beside another model's vectors (see ``_can_edit_index_in_place``). So the
    source's stored chunks are re-embedded first, as ``docsgpt reembed`` does:
    their ids, chunk edits and graph vectors stay.

    Args:
        source: The source's row, read under its index lock.
        user: The source's owner.

    Returns:
        How many chunks were re-embedded, or ``None`` when the source already has the configured model.

    Raises:
        ReembedError: The vector store can't re-embed a source, or can't hold the model's width.
    """
    from docsgpt.scripts import reembed
    from docsgpt.storage.db.source_record import same_model, source_model
    from docsgpt.vectorstore.vector_creator import VectorCreator

    built_with = source_model(source)
    if same_model(built_with, settings.EMBEDDINGS_NAME):
        return None
    store_type = (settings.VECTOR_STORE or "").lower()
    if "ops_tooling" not in VectorCreator.capabilities(store_type):
        raise reembed.ReembedError(
            f"This source was indexed with {built_with}, and the current embedding model is "
            f"{settings.EMBEDDINGS_NAME}. The {store_type} vector store can't re-embed it. "
            f"{VectorCreator.store_class(store_type).reingest_hint}"
        )
    _seen, written = reembed.reembed_source(store_type, str(source["id"]))
    with db_session() as conn:
        repo = SourcesRepository(conn)
        repo.update(str(source["id"]), user, {"model": settings.EMBEDDINGS_NAME})
        if written:
            source_store.mark_published(repo, source, settings.VECTOR_STORE)
    logging.info("Re-embedded %d chunk(s) of source %s with %s", written, source["id"], settings.EMBEDDINGS_NAME)
    return written


def reingest_source_worker(
    self: Any, source_id: str, user: str, actor_id: str | None = None, store_rebuild: dict | None = None,
) -> dict:
    """
    Re-ingestion worker that handles incremental updates by:
    1. Adding chunks from newly added files
    2. Removing chunks from deleted files
    3. Replacing the chunks of edited files: same path, different content
       hash (``sha256`` in ``directory_structure``). A file stored without a
       hash counts as edited, so a source ingested before hashes were kept is
       re-embedded once and incremental from then on. After a chunking change
       (``metadata.rechunk_pending``) every file counts as edited, once.

    Args:
        self: Task instance
        source_id: ID of the source to re-ingest
        user: User identifier
        actor_id: The user who asked for the reingest (a team editor), who
            gets its ``source.ingest.*`` events too; ``None`` for the owner.
        store_rebuild: Confirmation from the source's chunking save for a full rebuild on the new backend.

    Returns:
        dict: Information about the re-ingestion task

    Note:
        A confirmed store change builds from the originals through the
        upload pipeline. An incremental reingest does its own ``vector_store.add_chunk`` work rather
        than going through ``embed_and_store_documents`` so it does
        *not* emit per-percent SSE progress events — only ``queued``,
        ``completed`` (carrying ``chunks_added`` / ``chunks_deleted``),
        or ``failed``. v1 limitation; revisit if reingest gains a
        progress-driven UI.

        A source built by another embedding model than the configured one
        has its stored chunks re-embedded with it first, and the model
        recorded (``_reembed_for_current_model``), so its new chunks never sit
        beside another model's vectors; a vector store that can't re-embed it
        refuses the run (``reason`` ``model``).

        A source that keeps no files (a Website, crawler or connector
        source) or is a wiki is refused with a ``failed`` event (``reason``
        ``no_files`` / ``wiki``) rather than raised, which would retry. The
        work holds the source's index lock (``source_index_lock``); a source
        busy past the wait, or deleted meanwhile, is refused the same way
        (``busy`` / ``gone``). While it changes the chunks, document filters
        read chunk metadata rather than the catalog (``begin_catalog_write``);
        a run that raises leaves them so until the stamp pass repairs the rows.
    """
    # Declared at the function scope so the outer except can include
    # ``name`` in the failed event payload when the failure happens
    # after the source lookup. Empty string until the lookup succeeds.
    source_name = ""
    file_name_map = {}
    # Tracks inner-block failures so a ``completed`` event reflects
    # partial-success accurately rather than masking it.
    inner_warnings: list[str] = []
    # Files a reingest could not read: reported with its warnings, but they
    # don't hold back its clean finish (they are retried by hash anyway).
    read_notes: list[str] = []
    language_warning: LanguageWarning = {}
    # Holds the source's index lock once taken; released on every way out.
    held = ExitStack()

    def _not_run(reason: str, error: str) -> Dict[str, Any]:
        logging.info("Not re-ingesting source %s: %s", source_id, reason)
        _publish_source_event(
            user, actor_id,
            "source.ingest.failed",
            {
                "source_id": str(source_id),
                "name": source_name,
                "filename": source_name,
                "operation": "reingest",
                "error": error,
                "reason": reason,
                **_task_id_field(self),
            },
            scope={"kind": "source", "id": str(source_id)},
        )
        return {"source_id": str(source_id), "user": user, "status": "skipped", "reason": reason}

    try:
        from docsgpt.vectorstore.vector_creator import VectorCreator

        self.update_state(
            state="PROGRESS",
            meta={"current": 10, "status": "Initializing re-ingestion scan"},
        )

        with db_readonly() as conn:
            source = SourcesRepository(conn).get_any(source_id, user)
        if not source:
            raise ValueError(f"Source {source_id} not found or access denied")
        source_id = str(source["id"])
        source_name = source.get("name") or ""
        if not source.get("file_path"):
            return _not_run("no_files", _REINGEST_NO_FILES)
        if _is_wiki_config(source.get("config")):
            return _not_run("wiki", _REINGEST_WIKI)

        # Publish ``queued`` *after* canonicalising ``source_id`` so the
        # event references the same id as the source row. Trade-off
        # documented: a Celery-backend or PG-lookup hiccup before this
        # publish means the toast may see only a ``failed`` event with
        # no preceding ``queued`` — acceptable for v1 since both
        # conditions also imply broader system trouble. Gate on first
        # attempt only so Celery retries don't re-emit ``queued`` after
        # a prior attempt already published ``failed``.
        queued = {
            "source_id": source_id,
            "name": source_name,
            # ``filename`` labels the upload toast on auto-create.
            "filename": source_name,
            "operation": "reingest",
        }
        if self.request.retries == 0:
            _publish_source_event(
                user, actor_id,
                "source.ingest.queued",
                queued,
                scope={"kind": "source", "id": source_id},
            )
        else:
            # The failed attempt before cleared the Activity marker.
            _mark_ingest_running(user, actor_id, queued)

        try:
            held.enter_context(source_index_lock(source_id))
        except SourceBusy:
            return _not_run("busy", _SYNC_SKIP_MESSAGES["busy"])
        # The id is canonical now. Materialize legacy JSON text under the
        # settings lock so a pending rechunk is visible to every write.
        with db_session() as conn:
            repo = SourcesRepository(conn)
            source = repo.get_for_update(source_id, user)
            if source and isinstance(source.get("metadata"), str) and source_store.can_write(source, store_rebuild):
                source_store.normalize_upload_metadata(repo, source)
        if not source:
            return _not_run("gone", _SYNC_SKIP_MESSAGES["gone"])
        if not source.get("file_path"):
            return _not_run("no_files", _REINGEST_NO_FILES)
        if _is_wiki_config(source.get("config")):
            # Converted while this waited: the wiki's pages are the source now.
            return _not_run("wiki", _REINGEST_WIKI)
        if not source_store.can_write(source, store_rebuild):
            reason = source_store.refusal_reason(source)
            return _not_run(reason, _SYNC_SKIP_MESSAGES[reason])
        state = SourceOperationalState.parse(source.get("metadata"))
        if store_rebuild or (
            state.rechunk_pending and VectorCreator.store_class(settings.VECTOR_STORE).index_files_missing(
                StorageCreator.get_storage(), source_id,
            )
        ):
            # A new destination may have no index to open, even after a
            # directory change under the same name. Only a full rechunk
            # from intact originals can recover an empty file-based index.
            if state.manual_chunks and not store_rebuild:
                raise RuntimeError(_INCOMPLETE_STORE_REBUILD)
            result = ingest_worker(
                self, "inputs", list(SUPPORTED_SOURCE_EXTENSIONS), source_name, source["file_path"], source_name, user,
                source_id=source_id, actor_id=actor_id, file_name_map=source.get("file_name_map"),
                sync_manifest=source.get("sync_manifest"), config=source.get("config"),
                rebuild_source=source, store_rebuild=store_rebuild,
            )
            _publish_source_event(
                user, actor_id, "source.ingest.completed",
                {**queued, "chunks_added": result["chunks_added"], "chunks_deleted": 0, "tokens": result["tokens"]},
                scope={"kind": "source", "id": source_id},
            )
            _maybe_enqueue_graph_extraction(SourceConfig.parse(source.get("config")), source_id, user, actor_id)
            return result
        from docsgpt.scripts.reembed import ReembedError

        try:
            reembedded = _reembed_for_current_model(source, user)
        except ReembedError as err:
            return _not_run("model", str(err))
        # Re-chunk with the source's persisted config (classic defaults
        # when absent/empty), keeping reingest consistent with ingest.
        cfg = SourceConfig.parse(source.get("config"))

        storage = StorageCreator.get_storage()
        source_file_path = source.get("file_path", "")
        # Full recovery above restores original paths itself, including their folders.
        file_name_map = _normalize_file_name_map(source.get("file_name_map"))
        # The generation of the stored files as a sync last left them, read
        # before the files are: a clean run marks the index current for it,
        # and a change made meanwhile (a new generation) keeps it stale.
        files_generation = _sync_generation(source)

        self.update_state(
            state="PROGRESS", meta={"current": 20, "status": "Scanning current files"}
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            # A stored file that could not be read would look removed in the
            # scan below, and its chunks would be deleted: stop before the
            # index changes, and let a later run try again.
            if not _download_source_files_to_dir(storage, source_file_path, temp_dir):
                raise RuntimeError("Could not read every stored file of the source; the index was left as it was")

            reader = SimpleDirectoryReader(
                input_dir=temp_dir,
                recursive=True,
                required_exts=list(SUPPORTED_SOURCE_EXTENSIONS),
                exclude_hidden=True,
                file_metadata=filename_metadata,
            )
            # Hash the stored files without parsing them: only the added and
            # edited ones are parsed (below), and an unchanged file keeps the
            # token count it was indexed with.
            reader.scan_directory()
            directory_structure = reader.directory_structure
            # A file that failed to parse is not in the index: the run goes
            # on, but must not mark the index current.
            scanned_all = True

            rechunk = False
            index_current = False
            # Whether the stored files were compared with the indexed ones;
            # when that failed, "no changes" says nothing about the index.
            compared = False
            try:
                old_directory_structure = source.get("directory_structure") or {}
                if isinstance(old_directory_structure, str):
                    try:
                        old_directory_structure = json.loads(old_directory_structure)
                    except Exception:
                        old_directory_structure = {}

                old_files = _structure_files(old_directory_structure)
                new_files = _structure_files(directory_structure)
                for path, entry in new_files.items():
                    old_entry = old_files.get(path)
                    if old_entry is not None and not _file_content_changed(old_entry, entry) and (
                        "token_count" in old_entry
                    ):
                        entry["token_count"] = old_entry["token_count"]
                # The new bytes are this run's uploader's; a file read again keeps whose they were.
                note_uploads(new_files, actor_id or user, old_files)

                added_files = sorted(new_files.keys() - old_files.keys())
                removed_files = sorted(old_files.keys() - new_files.keys())
                metadata = source.get("metadata")
                rechunk = isinstance(metadata, dict) and bool(metadata.get("rechunk_pending"))
                modified_files = sorted(
                    path for path in new_files.keys() & old_files.keys()
                    if rechunk or _file_content_changed(old_files[path], new_files[path])
                )
                # Files a run that never finished was changing the chunks of
                # (``_REINGEST_PENDING``): whatever the structure says of them
                # now, their chunks are deleted, and rebuilt where the file is
                # stored.
                unfinished = metadata.get(_REINGEST_PENDING) if isinstance(metadata, dict) else None
                unfinished = {p for p in unfinished if isinstance(p, str)} if isinstance(unfinished, list) else set()
                modified_files = sorted(set(modified_files) | ((unfinished & new_files.keys()) - set(added_files)))
                removed_files = sorted(set(removed_files) | (unfinished - new_files.keys()))

                if added_files:
                    logging.info(f"Files added since last ingest: {added_files}")
                else:
                    logging.info("No files added since last ingest.")

                if removed_files:
                    logging.info(f"Files removed since last ingest: {removed_files}")
                else:
                    logging.info("No files removed since last ingest.")

                if modified_files:
                    logging.info(f"Files edited since last ingest: {modified_files}")
                compared = True

            except Exception as e:
                logging.error(
                    f"Error comparing directory structures: {e}", exc_info=True
                )
                added_files = []
                removed_files = []
                modified_files = []
            try:
                if not added_files and not removed_files and not modified_files:
                    logging.info("No changes detected.")
                    index_current = compared and scanned_all and _mark_sync_indexed(source_id, files_generation)
                    _publish_source_event(
                        user, actor_id,
                        "source.ingest.completed",
                        {
                            "source_id": source_id,
                            "name": source_name,
                            "filename": source_name,
                            "operation": "reingest",
                            "no_changes": True,
                            "chunks_added": 0,
                            "chunks_deleted": 0,
                            "reembedded": reembedded or 0,
                        },
                        scope={"kind": "source", "id": source_id},
                    )
                    return {
                        "source_id": source_id,
                        "user": user,
                        "status": "no_changes",
                        "added_files": [],
                        "removed_files": [],
                        "modified_files": [],
                        # Whether the index is known to hold the files as a
                        # sync left them; a client keeps no "up to date"
                        # record of its own otherwise.
                        "index_current": index_current,
                        # Chunks re-embedded because the source had another model.
                        "reembedded": reembedded or 0,
                    }

                # Filters leave the catalog alone until the run ends cleanly: one that raises keeps the mark.
                begin_catalog_write(source_id)
                vector_store = VectorCreator.create_vectorstore(
                    settings.VECTOR_STORE,
                    source_id,
                    settings.EMBEDDINGS_KEY,
                )
                # Each stored file's original relative path: its document's key. A file
                # kept from the last run keeps the key it had there, which its chunks hold.
                original_paths = upload_original_paths(
                    _structure_files(directory_structure), source.get("sync_manifest"), file_name_map,
                    previous=_previous_upload_paths(
                        source_id, _structure_files(old_directory_structure), source.get("sync_manifest"),
                        file_name_map,
                    ),
                )
                note_original_paths(_structure_files(directory_structure), original_paths)

                self.update_state(
                    state="PROGRESS",
                    meta={"current": 40, "status": "Processing file changes"},
                )

                # Before any chunk changes, record which files are about to:
                # if this run dies part way, the next one rebuilds their
                # chunks instead of trusting hashes the index no longer matches.
                with db_session() as conn:
                    repo = SourcesRepository(conn)
                    repo.update(
                        source_id, user,
                        {
                            "directory_structure": _structure_with_pending(
                                old_directory_structure, directory_structure,
                                added_files, [*modified_files, *removed_files],
                            )
                        },
                    )
                    # The same files by path alone, for the ones the structure
                    # cannot list (a file where a folder was, or the reverse).
                    repo.set_metadata_key(
                        source_id, user, _REINGEST_PENDING,
                        sorted({*added_files, *modified_files, *removed_files}),
                    )
                    # From here until a clean finish the index is not what
                    # any sync left: a rechunk, too, starts from a current one.
                    repo.clear_sync_indexed(source_id)

                # 1) Delete chunks of removed files, and any an earlier run
                # that died left for the files being added. An edited file's
                # are deleted once it is read (``_delete_stale`` below).
                deleted = 0
                # Files whose chunks may not match their content after this run.
                # They are stored without a hash, so the next reingest counts
                # them as edited and rebuilds their chunks.
                unsynced: set = set()
                # Files with a chunk that could not be deleted.
                undeleted: set = set()
                # Files whose chunks are known gone, and files whose new chunks this run stored:
                # the catalog follows both once the chunk work is done (D39).
                cleared: set = set()
                stored_paths: set = set()
                stored_docs: list = []

                def _delete_stale(paths: set) -> None:
                    """Delete the chunks of ``paths``, counting them; a failure leaves the edited ones unsynced."""
                    nonlocal deleted
                    if not paths:
                        return
                    try:
                        count, missed = incremental.delete_chunk_ids(
                            vector_store, incremental.chunk_ids_by_path(vector_store, paths),
                        )
                        deleted += count
                        undeleted.update(missed)
                        cleared.update(set(paths) - set(missed))
                        logging.info(f"Deleted {count} chunks of {len(paths)} removed, edited or added files")
                    except Exception as e:
                        logging.error(
                            f"Error during deletion of removed file chunks: {e}",
                            exc_info=True,
                        )
                        inner_warnings.append(
                            f"deletion failed: {str(e)[:200]}"
                        )
                        # Their old chunks may remain beside the new ones.
                        unsynced.update(paths & set(modified_files))

                _delete_stale(set(removed_files) | set(added_files))
                # Edited files whose old chunks are still in the index, and
                # those of them kept there because OCR was refused for their new text.
                edited_undeleted = set(modified_files)
                kept_for_ocr: set = set()

                # 2) Add chunks from new and edited files
                added = 0
                files_to_embed = added_files + modified_files
                # Whether any file is read this run (each read records what waits for OCR).
                files_read = False
                if files_to_embed:
                    try:
                        # Build list of local files for added and edited files only
                        added_local_files = []
                        for rel_path in files_to_embed:
                            local_path = os.path.join(temp_dir, rel_path)
                            if os.path.isfile(local_path):
                                added_local_files.append(local_path)

                        if added_local_files:
                            files_read = True
                            reader_new = SimpleDirectoryReader(
                                input_files=added_local_files,
                                # Each chunk's ``source`` is its path in the source (docs/notes.md), not its name.
                                base_dir=temp_dir,
                                exclude_hidden=True,
                                errors="ignore",
                                file_metadata=filename_metadata,
                                parse_cache_user=user,
                                # The tree was built and hashed by the scan above.
                                build_structure=False,
                            )
                            try:
                                # The config as stored, not ``cfg``: parsed, a section that no
                                # longer validates resets every other to its default, OCR on among them.
                                with _ocr_billed(
                                    user, actor_id, str(source_id), config=source.get("config"),
                                ) as ocr_tally:
                                    try:
                                        raw_docs_new = reader_new.load_data()
                                    finally:
                                        # Spent whether or not every file parsed.
                                        _save_source_ocr(str(source_id), user, ocr_tally)
                            except TransientParseError:
                                # Let it out: the retry reads them again, and the
                                # edited files' old chunks stay searchable until then.
                                raise
                            except DocumentParseError:
                                # None of them could be parsed; each is listed below.
                                raw_docs_new = []
                            # Skipped as unreadable: an edited file's old
                            # chunks are already gone and it adds none.
                            unread = {
                                os.path.relpath(str(failed_path), start=temp_dir)
                                for failed_path, _ in reader_new.failed_files
                            }
                            # Read without every page (OCR left some out): indexed, and read again next time.
                            unread |= set(_incomplete_files(raw_docs_new, temp_dir))
                            # So are the files whose OCR was refused for this run: all
                            # of them are read on every reingest, so this run's count is
                            # the source's.
                            ocr_left_out, ocr_kept = _ocr_refused_files(reader_new, raw_docs_new, temp_dir)
                            unread |= set(ocr_left_out) | set(ocr_kept)
                            language_warning = summarize_warnings(_reader_language_warnings(reader_new, original_paths))
                            _save_ocr_skipped(
                                str(source_id), user, ocr_tally.refused(), actor_id, language_warning=language_warning,
                            )
                            unsynced.update(unread)
                            scanned_all = scanned_all and not unread
                            # The old chunks of an edited file go before its new ones
                            # are added, but not those of one OCR was refused for that
                            # has no text without it: until OCR runs (it has no hash, so
                            # the next reingest reads it again), they keep it searchable.
                            kept_for_ocr = edited_undeleted & set(ocr_left_out)
                            _delete_stale(edited_undeleted - kept_for_ocr)
                            edited_undeleted = set(kept_for_ocr)
                            if unread:
                                # The completed event says so. Reported only: they are
                                # stored without a hash, so the next reingest tries them again.
                                read_notes.append(f"{len(unread)} edited file(s) could not be read in full")
                            chunker_new = ChunkerCreator.create_chunker(
                                cfg.chunking.strategy,
                                chunking_strategy=cfg.chunking.strategy,
                                max_tokens=cfg.chunking.max_tokens,
                                min_tokens=cfg.chunking.min_tokens,
                                chunk_overlap=cfg.chunking.chunk_overlap,
                                duplicate_headers=cfg.chunking.duplicate_headers,
                            )
                            stamp_upload_documents(
                                raw_docs_new, source_id, original_paths, _structure_files(directory_structure),
                            )
                            chunked_new = chunker_new.chunk(documents=raw_docs_new)

                            for (
                                file_path,
                                token_count,
                            ) in reader_new.file_token_counts.items():
                                try:
                                    rel_path = os.path.relpath(
                                        file_path, start=temp_dir
                                    )
                                    path_parts = rel_path.split(os.sep)
                                    current_dir = directory_structure

                                    for part in path_parts[:-1]:
                                        if part in current_dir and isinstance(
                                            current_dir[part], dict
                                        ):
                                            current_dir = current_dir[part]
                                        else:
                                            break

                                    filename = path_parts[-1]
                                    if filename in current_dir and isinstance(
                                        current_dir[filename], dict
                                    ):
                                        current_dir[filename][
                                            "token_count"
                                        ] = token_count
                                        logging.info(
                                            f"Updated token count for {rel_path}: {token_count}"
                                        )
                                except Exception as e:
                                    logging.warning(
                                        f"Could not update token count for {file_path}: {e}"
                                    )

                            new_chunks = []
                            for d in chunked_new:
                                meta = dict(d.extra_info or {})
                                try:
                                    raw_src = meta.get("source")
                                    if isinstance(raw_src, str) and os.path.isabs(
                                        raw_src
                                    ):
                                        meta["source"] = os.path.relpath(
                                            raw_src, start=temp_dir
                                        )
                                except Exception:
                                    pass
                                new_chunks.append((d.text, meta))
                            added = incremental.add_chunks(vector_store, new_chunks, source_id=source_id)
                            stored_docs = list(chunked_new)
                            stored_paths = {meta.get("source") for _, meta in new_chunks}
                            logging.info(
                                f"Added {added} chunks from {len(files_to_embed)} new or edited files"
                            )
                    except TransientParseError:
                        raise
                    except Exception as e:
                        logging.error(
                            f"Error during ingestion of new files: {e}", exc_info=True
                        )
                        inner_warnings.append(
                            f"add failed: {str(e)[:200]}"
                        )
                        unsynced.update(files_to_embed)
                # Nothing was read (none of the files is on disk), or the read
                # failed: their old chunks go, as before; the failed are unsynced.
                _delete_stale(edited_undeleted - kept_for_ocr)
                if kept_for_ocr:
                    # Their old chunks are what the index holds of them, so their old counts are too.
                    old_entries = _structure_files(old_directory_structure)
                    kept_entries = _structure_files(directory_structure)
                    for rel_path in kept_for_ocr:
                        if rel_path in old_entries and rel_path in kept_entries:
                            kept_entries[rel_path]["token_count"] = old_entries[rel_path].get("token_count") or 0
                if not files_read:
                    # A file waiting for OCR has no hash and is read on every
                    # reingest, so a run that reads none leaves none waiting:
                    # the last was removed.
                    _save_ocr_skipped(str(source_id), user, None, actor_id, language_warning={})

                if undeleted:
                    inner_warnings.append(f"chunks of {len(undeleted)} files could not be deleted")
                    unsynced.update(undeleted)
                    # A removed file is no longer in the structure; keep it
                    # listed, without a hash, so the next run finds it removed
                    # again and deletes the chunks that are left.
                    directory_structure = _structure_with_pending(
                        directory_structure, old_directory_structure,
                        sorted(undeleted & set(removed_files)), [],
                    )
                new_entries = _structure_files(directory_structure)
                for rel_path in unsynced:
                    new_entries.get(rel_path, {}).pop("sha256", None)

                # The catalog, after the chunks: rows for the files stored this
                # run; every file whose chunks went without new ones loses its row.
                gone = cleared - stored_paths
                _write_document_changes(
                    source_id,
                    records_from_chunks(
                        stored_docs,
                        upload_content_hashes(original_paths, new_entries),
                        fetched_at=datetime.datetime.now(datetime.timezone.utc),
                    ),
                    # The keys of every file still in the index.
                    upload_content_hashes(
                        original_paths, {path: entry for path, entry in new_entries.items() if path not in gone},
                    ).keys(),
                )

                # 3) Update source directory structure timestamp
                try:
                    total_tokens = sum(
                        int(entry.get("token_count") or 0)
                        for entry in _structure_files(directory_structure).values()
                    ) + _manual_tokens(source.get("metadata"))
                    directory_structure = _apply_display_names_to_structure(
                        directory_structure, file_name_map
                    )

                    now = datetime.datetime.now(datetime.timezone.utc)
                    with db_session() as conn:
                        repo = SourcesRepository(conn)
                        repo.update(
                            source_id, user,
                            {
                                "directory_structure": directory_structure,
                                "date": now,
                                "tokens": total_tokens,
                                **store_totals(vector_store),
                            },
                        )
                        if rechunk and not inner_warnings:
                            source_store.finish_rechunk(repo, source)
                        if not inner_warnings:
                            repo.remove_metadata_key(source_id, user, _REINGEST_PENDING)
                        if not inner_warnings and scanned_all:
                            if added or deleted:
                                source_store.mark_published(repo, source, settings.VECTOR_STORE)
                            index_current = repo.mark_sync_indexed(source_id, files_generation)
                except Exception as e:
                    logging.error(
                        f"Error updating directory_structure in DB: {e}", exc_info=True
                    )

                end_catalog_write(source_id)
                self.update_state(
                    state="PROGRESS",
                    meta={"current": 100, "status": "Re-ingestion completed"},
                )

                completed_payload: dict = {
                    **_ocr_language_fields(language_warning),
                    "source_id": source_id,
                    "name": source_name,
                    "filename": source_name,
                    "operation": "reingest",
                    "chunks_added": added,
                    "chunks_deleted": deleted,
                    "reembedded": reembedded or 0,
                    "tokens": int(total_tokens) if "total_tokens" in locals() else 0,
                }
                if inner_warnings or read_notes:
                    # Surface the per-block failures so the toast can warn
                    # rather than claim a clean success.
                    completed_payload["warnings"] = [*inner_warnings, *read_notes]
                _publish_source_event(
                    user, actor_id,
                    "source.ingest.completed",
                    completed_payload,
                    scope={"kind": "source", "id": source_id},
                )
                _maybe_enqueue_graph_extraction(cfg, source_id, user, actor_id)

                return {
                    "source_id": source_id,
                    "user": user,
                    "status": "completed",
                    "added_files": added_files,
                    "removed_files": removed_files,
                    "modified_files": modified_files,
                    "chunks_added": added,
                    "chunks_deleted": deleted,
                    "reembedded": reembedded or 0,
                    "index_current": index_current,
                    **_ocr_language_fields(language_warning),
                }
            except Exception as e:
                logging.error(
                    f"Error while processing file changes: {e}", exc_info=True
                )
                raise

    except Exception as e:
        logging.error(f"Error in reingest_source_worker: {e}", exc_info=True)
        close_failed_ingest_progress(source_id, task=self, error=e)
        if not _celery_will_retry(self, e):
            _publish_source_event(
                user, actor_id,
                "source.ingest.failed",
                {
                    "source_id": str(source_id),
                    "name": source_name,
                    "filename": source_name,
                    "operation": "reingest",
                    "error": str(e)[:1024],
                    **_source_failure_fields(e, file_name_map),
                },
                scope={"kind": "source", "id": str(source_id)},
            )
        raise
    finally:
        held.close()


def _task_id_field(task: Any) -> Dict[str, str]:
    """``{"task_id": id}`` for a running Celery task, so the UI can match its events to the request.

    Args:
        task: The bound Celery task (``self``).

    Returns:
        The field, or ``{}`` when there is no string task id (a direct call).
    """
    task_id = getattr(getattr(task, "request", None), "id", None)
    return {"task_id": task_id} if isinstance(task_id, str) and task_id else {}


def _person(user_id: Optional[str]) -> Optional[str]:
    """``user_id`` as a string when it names a person, ``None`` for nobody or a team's principal."""
    return str(user_id) if user_id and not is_principal_id(user_id) else None


def _source_event_recipients(user: str, actor_id: Optional[str]) -> List[str]:
    """Who hears an event about a person's source.

    The owner, and whoever asked for the change when that is someone else (a
    team editor of a shared source). A team's source is not handled here: its
    events go through the publisher's routing (``_publish_source_event``).

    Args:
        user: The source's owner, a person.
        actor_id: The person who asked for the change, if any.

    Returns:
        The person ids to publish to, owner first.
    """
    actor = _person(actor_id)
    return ([user] if user else []) + ([actor] if actor and actor != str(user) else [])


def _progress_recipients(user: str, actor_id: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """``(user_id, actor_id)`` for the embedding pipeline's progress events.

    The pipeline sends to its ``user_id`` and to a different ``actor_id``. A
    team's source with someone who started the ingest is published once to its
    principal, naming them: the publisher sends it on to them only while they
    are still in the team. With nobody, progress goes nowhere.
    """
    if not is_principal_id(user):
        return user, actor_id
    actor = _person(actor_id)
    return (user, actor) if actor else (None, None)


def _mark_ingest_running(user: str, actor_id: Optional[str], queued: Dict[str, Any]) -> None:
    """Mark a retried ingest running in Activity: for the owner, or for a team's source, the person who started it."""
    queued = _with_workspace(user, queued)
    for recipient in (_person(actor_id),) if is_principal_id(user) else (user,):
        if recipient:
            mark_ingest_running(recipient, queued)


def _with_workspace(user: str, queued: Dict[str, Any]) -> Dict[str, Any]:
    """A ``source.ingest.queued`` payload with the workspace the ingest runs in.

    A new upload has no source row until it ends, so Activity › Now places its
    marker by this field: ``team_id`` is the team whose principal owns the
    source, None for a person's own.

    Args:
        user: The source's owner.
        queued: The payload.

    Returns:
        A copy of ``queued`` with ``team_id``.
    """
    return {**queued, "team_id": team_of_principal(user)}


def _creator_field(user: str, actor_id: Optional[str]) -> Dict[str, str]:
    """``{"created_by": person}`` for a team's new source (``fill_created_by`` names nobody for a principal).

    A person's source is left to the trigger, which names its owner.
    """
    actor = _person(actor_id)
    return {"created_by": actor} if is_principal_id(user) and actor else {}


def _team_payer(conn: Any, owner: str, created_by: Optional[str], checks: Optional[Any] = None) -> Optional[str]:
    """The person who added a team's source, while they may still add knowledge there (Editor or above).

    Args:
        conn: Open connection.
        owner: The source's owner (a team's principal).
        created_by: ``sources.created_by``.
        checks: A sync pass's ``PayerChecks``, so each person's role is read once per pass.

    Returns:
        Their id, or ``None`` when they are gone, demoted to Viewer, or unknown.
    """
    team_id = team_of_principal(owner)
    person = _person(created_by)
    if team_id is None or person is None:
        return None
    role = checks.team_role(conn, person, team_id) if checks is not None else team_role_for(conn, person, team_id)
    return person if role_at_least(role, "editor") else None


def _team_connection(
    conn: Any, owner: str, connection_id: Optional[str], rows: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """The team connection a team's source reads through, or None when it reads through none.

    Args:
        conn: Open connection.
        owner: The source's owner.
        connection_id: ``sources.connection_id``.
        rows: A sync pass's connection rows by id (missing ones read and kept), so
            sources that share a connection read it once per pass.

    Returns:
        The ``connector_sessions`` row when ``owner`` is a team's principal and the
        connection is that team's own; else None (no connection, a personal one, or
        another owner's, which the source's own rule then refuses).
    """
    from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository

    if not connection_id or not is_principal_id(owner):
        return None
    key = str(connection_id)
    if rows is not None and key in rows:
        row = rows[key]
    else:
        row = ConnectorSessionsRepository(conn).get(key)
        if rows is not None:
            rows[key] = row
    if row is None or str(row.get("user_id")) != str(owner):
        return None
    return row


def _scheduled_connection_payer(
    conn: Any, connection: Dict[str, Any], *, checks: Optional[Any] = None,
) -> Optional[str]:
    """Who a scheduled sync through a team's connection bills: the person who connected it, read now.

    Nobody while its account is paused or that person is out of allowance
    (``connection_pause(..., allowance=True)``): the sync waits for the next
    schedule. Nothing is written either way; the pause is derived on every read.

    Args:
        conn: Open connection.
        connection: The team's ``connector_sessions`` row.
        checks: The tick's ``PayerChecks``, so each person is looked up once.

    Returns:
        The payer, or None to skip the sync.
    """
    from docsgpt.quotas.pause import PayerChecks, connection_pause
    from docsgpt.quotas.payer import connection_payer

    checks = checks or PayerChecks()
    if connection_pause(conn, connection, checks=checks, allowance=True) is not None:
        return None
    return connection_payer(conn, connection, checks=checks)


def _knowledge_payer(
    conn: Any, owner: str, actor_id: Optional[str], created_by: Optional[str], connection_id: Optional[str] = None,
) -> Optional[str]:
    """Who pays for model use a source's knowledge needs (graph extraction): a person, never a team.

    The person who started it; with nobody (a scheduled sync, a task queued
    before ``actor_id`` existed), a person's source bills its owner. A team's
    source that reads through the team's connection bills the person who
    connected it, while its account isn't paused; any other team source bills
    the person who added it, while still an Editor there.

    Args:
        conn: Open connection.
        owner: The source's owner.
        actor_id: The person who started the work, if any.
        created_by: ``sources.created_by``.
        connection_id: ``sources.connection_id``.

    Returns:
        The payer, or ``None`` for a team's source nobody can pay for (never the principal).
    """
    from docsgpt.quotas.payer import connection_payer

    actor = _person(actor_id)
    if actor:
        return actor
    if not is_principal_id(owner):
        return owner
    connection = _team_connection(conn, owner, connection_id)
    if connection is not None:
        return connection_payer(conn, connection)
    return _team_payer(conn, owner, created_by)


def _ingest_payer(
    owner: str, actor_id: Optional[str], source_id: Optional[str] = None, connection_id: Optional[str] = None,
) -> Optional[str]:
    """Who pays for what reading a source's files costs (its OCR), read now.

    The same person as for its graph (:func:`_knowledge_payer`): whoever
    started the work, else a person's source bills its owner and a team's
    the person who connected or added it.

    Args:
        owner: The source's owner.
        actor_id: The person who started the ingest or sync, if any.
        source_id: The source, when it exists already (a sync, a re-ingest).
        connection_id: The connection a new connector source reads through.

    Returns:
        The payer, or ``None`` for a team's source nobody can pay for (also
        when that could not be read).
    """
    actor = _person(actor_id)
    if actor:
        return actor
    if not is_principal_id(owner):
        return owner
    # A team's source with nobody asking: its connection's or its creator's payer.
    try:
        with db_readonly() as conn:
            source = SourcesRepository(conn).get_any(str(source_id), owner) if source_id else None
            source = source or {}
            return _knowledge_payer(
                conn, owner, actor_id, source.get("created_by"), source.get("connection_id") or connection_id,
            )
    except Exception:  # noqa: BLE001 - the ingest goes on; a principal is never billed
        logging.warning("Could not read who pays for source %s", source_id, exc_info=True)
        return None


@contextmanager
def _chat_ocr_billed(
    payer: Optional[str],
    *,
    kind: str = "chat",
    team_id: Optional[str] = None,
    request_id: Optional[str] = None,
    agent_id: Optional[str] = None,
) -> Iterator[None]:
    """Bill the OCR of a document a chat (or a run) reads, and hold it to the payer's limits.

    For the parses that happen outside the run they belong to: an attachment
    parsed by its own task, a ``read_document`` parse on the parsing queue.
    The limits are the payer's own, resolved here; OCR spend has no agent, so
    it counts in the ``direct`` bucket. A run held to an agent's token limit
    holds its OCR to it too, as a request made inline in the run would be
    (``ocr_usage.ocr_refusal`` checks the run's limits as a model call does).
    With no payer the block still has billing, so a hosted OCR engine is
    refused rather than run for nobody.

    Args:
        payer: Who pays, or None when nobody can be billed.
        kind: What the run is (``chat``, ``published``...).
        team_id: The workspace the spend belongs to.
        request_id: The request the OCR counts with, when it is part of one.
        agent_id: The agent whose token limit the run is held to, if any.
    """
    if is_principal_id(payer):
        payer = None
    limits = RunLimits.start(
        payer, bucket="direct", outside=kind == "published", kind=kind,
        **({"agent_id": agent_id} if agent_id else {}),
    )
    with billed_to(payer, request_id, kind=kind, team_id=team_id, limits=limits):
        yield


#: What a ``/v1`` attachment's task payload carries about who pays for its OCR;
#: a zip hands the same to each of its members.
_ATTACHMENT_BILLING_KEYS = ("agent_id", "billing")


def _attachment_billing(
    file_info: Mapping[str, Any], user: str,
) -> Tuple[Optional[str], str, Optional[str], Optional[str]]:
    """Who pays for an attachment's OCR, as what kind of run, in which workspace.

    An attachment sent with a ``/v1`` request carries the billing that
    request's stream opens (``file_info["billing"]``): it is used as it is,
    so the file and the chat it came with count toward the same budget. One
    that carries only its agent is outside traffic on that agent, paid for by
    its published-access payer. Any other attachment is part of the
    uploader's own chat.

    Args:
        file_info: The task's payload.
        user: The uploader (on ``/v1``, the agent's owner).

    Returns:
        ``(payer, kind, team_id, request_id)``; the payer is None when nobody
        can be billed, and the request id is the carried request's, so the
        file's OCR rows can be told from that request's by it (None when none
        was carried: the block then gets an id of its own).
    """
    billing = file_info.get("billing")
    carried = carried_billing(billing)
    if carried is not None:
        request_id = billing.get("request_id") if isinstance(billing, Mapping) else None
        return (
            carried.payer, carried.kind or "chat", carried.team_id,
            carried.request_id if isinstance(request_id, str) and request_id else None,
        )
    agent_id = file_info.get("agent_id") or None
    if agent_id:
        try:
            payer, team_id = agent_payer_and_team(str(agent_id))
        except Exception:  # noqa: BLE001 - nobody is billed rather than the wrong person
            logging.warning("Could not read who pays for agent %s", agent_id, exc_info=True)
            payer, team_id = None, None
        return payer, "published", team_id, None
    return payer_for(user), "chat", None, None


def _attachment_agent(file_info: Mapping[str, Any]) -> Optional[str]:
    """The agent a ``/v1`` attachment was sent through, whose token limit its OCR is held to; else None."""
    carried = carried_agent_id(file_info.get("billing"))
    if carried:
        return carried
    agent_id = file_info.get("agent_id")
    return str(agent_id) if agent_id and looks_like_uuid(str(agent_id)) else None


@dataclass
class _OcrRun:
    """Who an ingest's OCR bills, and the limits it is held to; resolved once per ingest.

    Attributes:
        payer: The payer (:func:`_ingest_payer`), or None when nobody can be billed.
        limits: The payer's limits, checked before each OCR request; None with no payer.
    """

    payer: Optional[str]
    limits: Optional[RunLimits]


def _ocr_run(
    owner: str, actor_id: Optional[str] = None, source_id: Optional[str] = None, connection_id: Optional[str] = None,
) -> _OcrRun:
    """Resolve who an ingest's OCR bills and their limits, as graph extraction resolves its own.

    Args:
        owner: The source's owner.
        actor_id: The person who started the ingest or sync, if any.
        source_id: The source being read into.
        connection_id: The connection a new connector source reads through.
    """
    payer = _ingest_payer(owner, actor_id, source_id, connection_id)
    if is_principal_id(payer):
        # Never billed; :func:`_ingest_payer` does not return one.
        payer = None
    return _OcrRun(payer=payer, limits=RunLimits.start(payer, bucket="direct", kind="knowledge"))


@contextmanager
def _ocr_billed(
    owner: str,
    actor_id: Optional[str] = None,
    source_id: Optional[str] = None,
    connection_id: Optional[str] = None,
    run: Optional[_OcrRun] = None,
    config: Any = None,
) -> Iterator["ocr_usage.OcrTally"]:
    """Bill the OCR requests a source's parse makes, hold them to the payer's limits, and total them.

    Inside the block every billed OCR request writes a usage row for the
    source's payer (:func:`_ingest_payer`) as a ``knowledge`` run in the
    owner's workspace, as graph extraction does, and is checked first against
    the payer's limits (``ocr_usage.ocr_refusal``): once they are reached, or
    when nobody can be billed, no request is sent and the files that need OCR
    are left for a later run.

    Args:
        owner: The source's owner.
        actor_id: The person who started the ingest or sync, if any.
        source_id: The source being read into.
        connection_id: The connection a new connector source reads through.
        run: The payer and limits when the ingest resolved them already.
        config: The source's config (``SourceConfig``, or as stored). With
            ``parsing.ocr`` off the block's files are read without OCR
            (``ocr_usage.ocr_turned_off``): text layers only, scans and
            images left out, no engine built and nothing to bill.

    Yields:
        The block's OCR tally, for :func:`_save_source_ocr`.
    """
    run = run or _ocr_run(owner, actor_id, source_id, connection_id)
    with billed_to(run.payer, kind="knowledge", team_id=team_of_principal(owner), limits=run.limits):
        with ocr_usage.tallied(source_id) as tally, ocr_usage.ocr_turned_off(_ocr_off(config)):
            yield tally


def _ocr_off(config: Any) -> bool:
    """Whether a source's config turns OCR off (``parsing.ocr: "off"``); False for none.

    A stored config is read for this one field, not through
    ``SourceConfig.parse``: that falls back to the defaults when any other
    section no longer validates, and the default here is OCR on, which the
    owner turned off and would be billed for.
    """
    if isinstance(config, SourceConfig):
        return config.parsing.ocr_off
    parsing = config.get("parsing") if isinstance(config, dict) else None
    return isinstance(parsing, dict) and parsing.get("ocr") == "off"


def _ocr_refused_now(owner: str, run: _OcrRun) -> Optional["ocr_usage.OcrRefusal"]:
    """Whether OCR would be refused for this ingest right now (one limit check, no request).

    A sync asks before it reads the files an earlier one left waiting for
    OCR: while this still refuses, they are not downloaded again.

    Args:
        owner: The source's owner.
        run: The ingest's payer and limits.
    """
    with billed_to(run.payer, kind="knowledge", team_id=team_of_principal(owner), limits=run.limits):
        return ocr_usage.ocr_refusal()


def _ocr_refused_files(
    reader: Any, docs: Iterable[Any], base_dir: str,
) -> Tuple[Dict[str, str], Dict[str, str]]:
    """The files a read handled without the OCR they need, because it was refused for the run.

    Args:
        reader: The reader (its ``ocr_refused``); may be None.
        docs: The documents it returned, or their chunks (the ``ocr`` of their
            parse record; ``ocr_refused`` metadata on a parsed document).
        base_dir: The directory the files are under.

    Returns:
        ``(left out, kept)``: each ``{relative path: refusal reason}``. A
        file left out has no text without OCR; a kept one is indexed from the
        text it has (its text layer, the pages recognised before the refusal).
    """
    refused = getattr(reader, "ocr_refused", None)
    # The reader keys them by resolved path, which a temp directory's own path may not be.
    real_base = os.path.realpath(base_dir)
    left_out = {
        os.path.relpath(os.path.realpath(str(path)), real_base): str(reason)
        for path, reason in (refused.items() if isinstance(refused, dict) else ())
    }
    kept: Dict[str, str] = {}
    for doc in docs:
        meta = getattr(doc, "extra_info", None) or {}
        reason = meta.get("ocr_refused") or _parse_ocr(doc).get("refused")
        source = meta.get("source")
        if reason and source:
            path = os.path.relpath(source, start=base_dir) if os.path.isabs(str(source)) else str(source)
            kept[path] = str(reason)
    return left_out, kept


def _worst_ocr_refusal(reasons: Iterable[str]) -> Optional[str]:
    """The refusal to name among files OCR did not run on.

    ``budget``, else ``no_payer``, else ``off``; None for none.
    """
    found = set(reasons)
    for reason in (ocr_usage.REFUSED_BUDGET, ocr_usage.REFUSED_NO_PAYER, ocr_usage.REFUSED_OFF):
        if reason in found:
            return reason
    return next(iter(found), None)


def _ocr_skips(
    refused: Dict[str, str], entries: Dict[str, FileEntry],
) -> Dict[str, "incremental.SkippedFile"]:
    """The manifest's skip records for the files waiting for OCR.

    Args:
        refused: ``{file id: refusal reason}``.
        entries: The listed files by id.
    """
    return {
        file_id: incremental.SkippedFile(
            id=file_id, path=entries[file_id].path, version=entries[file_id].version,
            reason=incremental.ocr_skip_reason(reason),
        )
        for file_id, reason in refused.items()
        if file_id in entries
    }


def _ocr_skipped_state(
    skipped: Dict[str, "incremental.SkippedFile"],
) -> Optional[Dict[str, Any]]:
    """``{reason, files}`` for the files a manifest records as waiting for OCR, else None.

    The reason is the worst among them: an allowance used up (``budget``),
    else nobody to bill (``no_payer``), else OCR turned off for the source (``off``).
    """
    waiting = [skip for skip in skipped.values() if skip.reason in incremental.OCR_REASONS]
    if not waiting:
        return None
    reasons = {skip.reason for skip in waiting}
    if incremental.OCR_BUDGET in reasons:
        reason = ocr_usage.REFUSED_BUDGET
    elif incremental.NO_PAYER in reasons:
        reason = ocr_usage.REFUSED_NO_PAYER
    else:
        reason = ocr_usage.REFUSED_OFF
    return {"reason": reason, "files": len(waiting)}


def _save_ocr_skipped(
    source_id: str, owner: str, state: Optional[Dict[str, Any]], actor_id: Optional[str] = None,
    *, language_warning: Optional[LanguageWarning] = None,
) -> None:
    """Write (or, for ``None``, clear) a source's ``metadata.ocr_skipped``; best effort.

    ``{reason, files, since, period_start}``: why OCR was not run (``budget``,
    ``no_payer`` or ``off``), for how many of the source's files, since when, and
    the quota period its owner was last told in. The ``since`` of a state
    that goes on for the same reason is kept.

    The owner is told the first time OCR is skipped for a reason in a quota
    period (``sync_health.NOTICE_OCR_SKIPPED``): not on every sync that finds
    the same files still waiting, and again once a new period has begun and
    they still are. Not for ``off``: turning OCR off was their own choice.

    Args:
        source_id: The source.
        owner: Its owner.
        state: ``{reason, files}``, or None when no file waits for OCR.
        actor_id: The person who started the ingest or sync, if any.
        language_warning: Affected files and Tesseract packs. An empty mapping clears
            the warning after repair. None leaves it untouched.
    """
    notice: Optional[sync_health.SourceNotice] = None
    try:
        with db_session() as conn:
            repo = SourcesRepository(conn)
            row = repo.get_for_update(str(source_id), owner)
            if row is None:
                return
            metadata = _json_object(row.get("metadata"))
            if language_warning is not None and language_warning != (metadata.get("ocr_language_warning") or {}):
                if language_warning:
                    repo.set_metadata_key(str(row["id"]), owner, "ocr_language_warning", language_warning)
                else:
                    repo.remove_metadata_key(str(row["id"]), owner, "ocr_language_warning")
            stored = metadata.get("ocr_skipped")
            if not state:
                if stored is not None:
                    repo.remove_metadata_key(str(row["id"]), owner, "ocr_skipped")
                return
            same = isinstance(stored, dict) and stored.get("reason") == state["reason"]
            period = ocr_usage._period_start().isoformat()
            new_state = {
                "reason": state["reason"],
                "files": int(state["files"]),
                "since": (stored.get("since") if same else None)
                or datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "period_start": period,
            }
            if new_state == stored:
                # The same files still wait, told in this period: nothing to write.
                return
            repo.set_metadata_key(str(row["id"]), owner, "ocr_skipped", new_state)
            # OCR turned off is the owner's own choice: shown on the source, not announced.
            if state["reason"] != ocr_usage.REFUSED_OFF and (not same or stored.get("period_start") != period):
                notice = sync_health.SourceNotice(
                    kind=sync_health.NOTICE_OCR_SKIPPED, source_id=str(row["id"]), owner=owner,
                    name=str(row.get("name") or ""), body=sync_health.ocr_skipped_text(new_state),
                    detail=new_state, actor_id=actor_id,
                )
    except Exception:  # noqa: BLE001 - the files are marked in the manifest, or read again anyway
        logging.warning("Could not store the OCR state of source %s", source_id, exc_info=True)
        # Nothing was stored: the owner is not told of a state the source does not show.
        notice = None
    if notice is not None:
        # After the transaction: a notice must not hold the row's lock.
        sync_health.send_notice(notice)


def _ocr_skipped_fields(state: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The ``ocr_skipped`` field of a result or event for a source with files waiting for OCR; else ``{}``."""
    return {"ocr_skipped": {"reason": state["reason"], "files": int(state["files"])}} if state else {}


def _save_source_ocr(source_id: str, owner: str, tally: Optional["ocr_usage.OcrTally"]) -> None:
    """Add a run's billed OCR to its source's totals (``metadata.ocr``).

    The last run's pages and cost, and the running total of the current quota
    window (``ocr_usage.merge_source_ocr``). A run that billed nothing (no
    scans, or every parse reused from the cache) leaves the totals as they
    are. Best effort: the usage rows are already written.

    Args:
        source_id: The source.
        owner: Its owner.
        tally: The run's OCR tally, or ``None`` when it parsed nothing.
    """
    run = tally.snapshot() if tally is not None else {}
    if not run.get("requests"):
        return
    try:
        with db_session() as conn:
            repo = SourcesRepository(conn)
            # Locked from the read to the write: a sync and a re-ingest that
            # end together each add to the total the other left.
            row = repo.get_for_update(str(source_id), owner)
            if row is None:
                return
            stored = _json_object(row.get("metadata")).get("ocr")
            repo.set_metadata_key(str(row["id"]), owner, "ocr", ocr_usage.merge_source_ocr(stored, run))
    except Exception:  # noqa: BLE001 - only the displayed total is lost
        logging.warning("Could not store the OCR totals of source %s", source_id, exc_info=True)


def _publish_source_event(
    user: str, actor_id: Optional[str], event_type: str, payload: Dict[str, Any], **kwargs: Any,
) -> None:
    """Publish a source event to the source's owner, and to whoever asked for the change.

    A team editor changes a source they don't own: the job runs as the owner,
    and without a copy of its events the editor's view would never see it end.
    A team's source is published once to its principal, naming the person who
    asked: the publisher sends it to them while they are still in the team
    (someone removed mid-ingest hears nothing more; a failure then reaches the
    team's admins), and wakes the ingest monitors once under the principal.
    They match a team's source by its owner, and a person's copy wakes none.

    Args:
        user: The source's owner.
        actor_id: The user who asked for the change; ``None`` or the owner sends one event.
        event_type: The event type (``source.ingest.*``).
        payload: Its payload.
        **kwargs: Passed to ``publish_user_event`` (``scope``).
    """
    if event_type == "source.ingest.queued":
        payload = _with_workspace(user, payload)
    if is_principal_id(user):
        # The publisher wakes the monitors once under the principal (even when nobody is told, as for a
        # scheduled sync's success) and checks, event by event, that whoever started the work is still in the team.
        publish_user_event(user, event_type, payload, actor_id=_person(actor_id), **kwargs)
        return
    for recipient in _source_event_recipients(user, actor_id):
        publish_user_event(recipient, event_type, payload, **kwargs)


def _loaded_file_count(docs: Iterable[Any]) -> int:
    """How many files a remote loader returned, keyed as the source's file tree keys them.

    Args:
        docs: The loader's documents.

    Returns:
        The number of distinct file paths (a document without one counts once).
    """
    paths = set()
    unnamed = 0
    for doc in docs:
        info = getattr(doc, "extra_info", None) or {}
        path = info.get("file_path") or info.get("key") or info.get("title") or getattr(doc, "doc_id", None)
        if path:
            paths.add(path)
        else:
            unnamed += 1
    return len(paths) + unnamed


def _remote_coverage(remote_loader: Any) -> Dict[str, Any]:
    """Distinguish intentional Linear caps from individual records that could only be read in part."""
    if not isinstance(remote_loader, LinearLoader):
        return {"limited": False}
    failed = remote_loader.files_failed
    return {"limited": remote_loader.limited, **({"partial": True, "files_failed": failed} if failed else {})}


def _linear_failure_fields(error: BaseException) -> Dict[str, Any]:
    """Why a Linear listing failed, for the UI to explain, with the picks whose access is unconfirmed."""
    if not isinstance(error, LinearSyncError):
        return {}
    return {"reason": error.reason, **({"picks": error.picks} if isinstance(error, UnconfirmedPicks) else {})}


def _linear_indexed(source_id: str, user: str, *, read_store: bool = True) -> List[Dict[str, Any]]:
    """The metadata of what a Linear source has indexed, so the loader can tell which picks it came from.

    The chunks say most: they carry each issue's team and project. Without a
    readable index, or while the source moves to another store, the catalog
    rows and then the file tree still give every document's path.

    Args:
        source_id: The source.
        user: Its owner.
        read_store: Whether the configured vector store holds the source's index.

    Returns:
        One mapping per chunk or document; chunks added by hand are left out.
    """
    from docsgpt.vectorstore.vector_creator import VectorCreator

    if read_store:
        try:
            store = VectorCreator.create_vectorstore(settings.VECTOR_STORE, source_id, settings.EMBEDDINGS_KEY)
            try:
                chunks = [incremental._metadata_of(chunk) for chunk in incremental._list_chunks(store)]
            finally:
                close = getattr(store, "close", None)
                if callable(close):
                    close()
            return [metadata for metadata in chunks if not is_manual_chunk(metadata)]
        except Exception as err:  # noqa: BLE001 - the catalog answers instead
            logging.warning(f"Could not read the index of Linear source {source_id}; using its catalog: {err}")
    with db_readonly() as conn:
        rows = SourceDocumentsRepository(conn).list_for_source(source_id)
        source = SourcesRepository(conn).get_any(source_id, user) or {}
    return rows or [{"path": path} for path in incremental.structure_files(source.get("directory_structure"))]


def _linear_index_chunks(
    store: Any, row: dict, indexed: Iterable[str],
) -> Tuple[Dict[str, List[str]], List[Any]]:
    """Read the source before applying a confirmed empty Linear selection.

    A manifest can omit live chunks, and older chunks may name their file
    only in the document's path. Never delete a hand-added chunk, even one
    attached to a deleted issue. Stop before writing if the index contains
    content we cannot attribute to this source's Linear selection.

    Args:
        store: The source's current vector store.
        row: The source row read for this sync.
        indexed: Paths recorded in the previous manifest.

    Returns:
        The chunk ids to remove by path, and the manual chunks to preserve.
    """
    if row.get("type") != "linear":
        raise RuntimeError("Cannot apply a Linear deletion to a different source type.")
    known = set(indexed) | set(incremental.structure_files(row.get("directory_structure")))
    removed: Dict[str, List[str]] = {}
    manual = []
    for chunk in incremental._list_chunks(store):
        metadata = incremental._metadata_of(chunk)
        if metadata.get("source_id") and str(metadata["source_id"]) != str(row["id"]):
            raise RuntimeError("The Linear index contains chunks from another source.")
        if is_manual_chunk(metadata):
            manual.append(chunk)
            continue
        path = str(metadata.get("file_path") or metadata.get("path") or "")
        key = str(metadata.get("doc_key") or "")
        linear_id = str(metadata.get("linear_id") or "")
        if key:
            belongs = key.startswith(("linear:issue:", "linear:doc:"))
        else:
            belongs = bool(linear_id) or path in known
        chunk_id = incremental._chunk_id(chunk)
        if not belongs or not chunk_id:
            raise RuntimeError("Cannot safely identify all chunks of the empty Linear source.")
        removed.setdefault(path or key or linear_id, []).append(chunk_id)
    return removed, manual


def _verify_linear_deletion(source_id: str, manual: Iterable[Any]) -> None:
    """Check the live index after a final deletion, including a staged swap.

    A successful delete count or an empty staging index alone cannot prove
    that the source no longer serves its old issues and documents. Compare
    text and metadata, including the manual origin, since a rebuild can
    assign new chunk ids.
    """
    from docsgpt.vectorstore.vector_creator import VectorCreator

    store = VectorCreator.create_vectorstore(settings.VECTOR_STORE, source_id, settings.EMBEDDINGS_KEY)
    try:
        actual = Counter(incremental.chunk_identity(chunk) for chunk in incremental._list_chunks(store))
        if actual != Counter(incremental.chunk_identity(chunk) for chunk in manual):
            raise RuntimeError("The Linear index did not retain exactly the manual chunks. Retry the sync.")
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()


def _empty_index(source_id: str, staged: Optional[str], directory: str) -> None:
    """Prepare an index of nothing for the usual rebuild publication, without a blank embedding.

    Build fresh files in the worker's scratch directory or clear only the
    staging index where supported. The usual upload or swap publishes the
    result. No previous checkpoint can resume after a clear.
    """
    from docsgpt.vectorstore.vector_creator import VectorCreator

    backend = settings.VECTOR_STORE
    build = {"docs_init": []} if VectorCreator.store_class(backend).builds_index_files() else {}
    store = VectorCreator.create_vectorstore(backend, staged or source_id, settings.EMBEDDINGS_KEY, **build)
    try:
        with db_session() as conn:
            IngestChunkProgressRepository(conn).delete(source_id)
        if not store.builds_index_files():
            store.delete_index()
        if store._scan_chunks():
            raise RuntimeError("Could not clear the empty source's old chunks")
        if store.builds_index_files():
            store.save_local(directory, publish=False)
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()


def remote_worker(
    self,
    source_data,
    name_job,
    user,
    loader,
    directory="temp",
    retriever="classic",
    sync_frequency="never",
    operation_mode="upload",
    doc_id=None,
    config=None,
    idempotency_key=None,
    source_id=None,
    connection_id=None,
    actor_id=None,
    folder_id=None,
    store_rebuild=None,
):
    safe_user = safe_filename(user)
    full_path = os.path.join(directory, safe_user, uuid.uuid4().hex)
    os.makedirs(full_path, exist_ok=True)

    # Source id resolution order matches ``ingest_worker``:
    #   1. ``operation_mode == "sync"`` reuses the existing source's ``doc_id``.
    #   2. Caller-supplied ``source_id`` (the HTTP route minted it and
    #      already returned it to the frontend) — keeps the route
    #      response and the SSE event payloads in lockstep on the
    #      no-idempotency-key path.
    #   3. Deterministic uuid5 from ``idempotency_key`` — retried tasks
    #      reuse the original source row instead of duplicating it.
    #   4. Fresh uuid4 — opaque, single-shot only.
    if operation_mode == "sync" and doc_id:
        source_uuid = str(doc_id)
    elif source_id:
        source_uuid = uuid.UUID(source_id)
    else:
        source_uuid = _derive_source_id(idempotency_key)
    source_id_for_events = str(source_uuid)

    # Emit the queued event before any work that could fail (including
    # ``update_state``) so the toast UI always sees a queued envelope
    # before any subsequent failed event. Gated on first attempt so
    # Celery retries don't re-emit ``queued`` after a prior ``failed``.
    queued = {
        "source_id": source_id_for_events,
        "job_name": name_job,
        "loader": loader,
        "operation": operation_mode,
        **_task_id_field(self),
    }
    if self.request.retries == 0:
        _publish_source_event(
            user, actor_id,
            "source.ingest.queued",
            queued,
            scope={"kind": "source", "id": source_id_for_events},
        )
    else:
        # The failed attempt before cleared the Activity marker.
        _mark_ingest_running(user, actor_id, queued)
    progress_user, progress_actor = _progress_recipients(user, actor_id)

    # Wrap ``update_state`` plus the entire body so any pre-loader
    # failure (Celery backend down, OS resource issue) still emits a
    # terminal ``failed`` event rather than wedging the toast.
    skipped = {}
    try:
        if source_id or idempotency_key or doc_id:
            refusal = _store_refusal_on_delivery(queued, user, actor_id, store_rebuild)
            if refusal:
                return refusal
        self.update_state(state="PROGRESS", meta={"current": 1})
        logging.info("Initializing remote loader with type: %s", loader)
        remote_loader = RemoteCreator.create_loader(loader)
        if loader == "linear" and operation_mode == "sync" and doc_id:
            remote_loader.indexed = partial(_linear_indexed, source_id_for_events, user, read_store=not store_rebuild)
        loader_input = source_data
        if connection_id:
            loader_input = _with_connection_credentials(source_data, connection_id, owner=user)
            if loader_input is None:
                from docsgpt.connectors.service import ConnectionUnavailable

                raise ConnectionUnavailable("Reconnect to continue", connection_id=str(connection_id))

        # A sync fetches only what changed upstream where it can (D22): nothing
        # at all when the source's fingerprint is the last complete sync's.
        fetch_inputs = _fetch_inputs(loader, source_data, config)
        conditional = (
            _conditional_sync(
                source_id_for_events, user,
                incremental.settings_keys(config, _REMOTE_INGEST_VERSION, settings.EMBEDDINGS_NAME),
                fetch_inputs=fetch_inputs,
            )
            if operation_mode == "sync" and doc_id and not store_rebuild else None
        )
        # The source's fingerprint as this run found it before loading (a first ingest's too).
        fingerprinted: Dict[str, Optional[str]] = {"value": None}

        def _load(loader_input: Any, connection: Optional[str] = None) -> Tuple[Any, "ocr_usage.OcrTally"]:
            """Load the remote's documents, billing the OCR a loader that parses files (S3) makes.

            ``None`` for the documents when the source is unchanged since its last complete sync.
            """
            with _ocr_billed(user, actor_id, source_id_for_events, connection, config=config) as tally:
                if loader == "s3" and fetch_inputs:
                    remote_loader.read_with = fetch_inputs["parse"]
                try:
                    fingerprinted["value"] = _remote_fingerprint(
                        remote_loader, loader_input, source_data, fetch_inputs,
                    )
                    if conditional is not None:
                        conditional.current = fingerprinted["value"]
                        if conditional.unchanged():
                            return None, tally
                        remote_loader.previous = conditional.previous
                        remote_loader.held_paths = conditional.paths
                        remote_loader.held_skips = conditional.skipped
                    return remote_loader.load_data(loader_input), tally
                finally:
                    if operation_mode == "sync" and doc_id:
                        # Spent whether or not the load, or the sync, goes on to
                        # finish; a new source's row exists only after its upload.
                        _save_source_ocr(source_id_for_events, user, tally)

        try:
            if connection_id:
                # One download at a time per connection: sources added together
                # would otherwise share out its account's API rate limit.
                with connection_fetch_lock(str(connection_id)):
                    # Read the credentials again: the connection may have been
                    # removed or its token replaced while this waited.
                    loader_input = _with_connection_credentials(source_data, connection_id, owner=user)
                    if loader_input is None:
                        from docsgpt.connectors.service import ConnectionUnavailable

                        raise ConnectionUnavailable("Reconnect to continue", connection_id=str(connection_id))
                    raw_docs, ocr_tally = _load(loader_input, str(connection_id))
            else:
                raw_docs, ocr_tally = _load(loader_input)
        except GitHubTokenRejected as exc:
            # A revoked token pauses the connection's sources until the
            # owner reconnects, instead of failing on every schedule.
            from docsgpt.connectors import service as connection_service

            if not connection_id:
                raise
            connection_service.mark_reconnect_needed(str(connection_id), str(exc))
            raise connection_service.ConnectionUnavailable(
                str(exc), connection_id=str(connection_id),
            ) from exc
        # Even a refused store change must explain which indexed S3 copies could not be rebuilt.
        skipped = s3_sync.skipped_revisions(remote_loader) if loader == "s3" else {}
        report = getattr(remote_loader, "report", None)
        if store_rebuild:
            _require_complete_ocr(remote_loader, raw_docs or ())
            if (
                not raw_docs or _failed_any(remote_loader)
                or getattr(remote_loader, "listing_complete", None) is False
                or getattr(remote_loader, "limit_reached", None) is True
                or (isinstance(report, dict) and report.get("limit_reached"))
            ):
                raise RuntimeError(_INCOMPLETE_STORE_REBUILD)
        if raw_docs is None:
            return _remote_unchanged(
                self, user, actor_id, name_job, loader, source_id_for_events,
                conditional.warnings if conditional else None,
            )
        if loader == "linear" and getattr(remote_loader, "listing_complete", None) is not True:
            raise IncompleteListing("Incomplete Linear listing. Retry or choose smaller teams or projects.")
        empty_linear = loader == "linear" and not raw_docs
        # Before chunking: pages that loaded but gave no chunk are no load of nothing.
        loaded_nothing = not raw_docs
        language_warning = summarize_warnings(_reader_language_warnings(remote_loader))
        if language_warning and not raw_docs and operation_mode == "upload":
            raise OcrLanguageError(language_warning, ", ".join(language_warning["files"]))
        if operation_mode == "upload" and skipped and not raw_docs:
            raise DocumentParseError(
                f"No objects could be indexed. S3 skipped {len(skipped)} file(s), including {next(iter(skipped))}. "
                "Check that the files hold readable text, their types and INGEST_MAX_FILE_BYTES."
            )
        # The files the load found unchanged upstream and did not fetch: kept as they are.
        not_modified = (
            conditional.paths_of(getattr(remote_loader, "not_modified", None)) if conditional is not None else set()
        )
        # Stored only by a run that read the source whole: one with failures must look again next time.
        fingerprint = None if getattr(remote_loader, "listing_changed", None) is True else fingerprinted["value"]
        check_file_count(_loaded_file_count(raw_docs))
        from docsgpt.parser.remote.remote_documents import stamp_remote_documents

        # A page's tree entry keeps the title the page itself gave (none when it gave none).
        page_titles = {
            doc.extra_info.get("source"): doc.extra_info.get("title") for doc in raw_docs if doc.extra_info
        }
        # Each document's identity, before chunking copies it to every chunk;
        # the hashes of their texts go on their catalog rows.
        content_hashes = stamp_remote_documents(raw_docs, source_id_for_events)
        # Files read without every page (OCR failed for some, an S3 PDF say):
        # their text is indexed, but no validator nor fingerprint vouches for
        # it, so the next sync reads them again.
        partly_read = _partly_read_paths(raw_docs)
        if partly_read:
            fingerprint = None

        cfg = SourceConfig.parse(config)
        chunker = ChunkerCreator.create_chunker(
            cfg.chunking.strategy,
            chunking_strategy=cfg.chunking.strategy,
            max_tokens=cfg.chunking.max_tokens,
            min_tokens=cfg.chunking.min_tokens,
            chunk_overlap=cfg.chunking.chunk_overlap,
            duplicate_headers=cfg.chunking.duplicate_headers,
        )
        raw_docs = chunker.chunk(documents=raw_docs)
        if loader == "linear" and not empty_linear and not raw_docs:
            raise DocumentParseError("No text could be extracted from the listed Linear records.")
        docs = [Document.to_vector_format(raw_doc) for raw_doc in raw_docs]
        tokens = count_tokens_docs(docs)
        logging.info("Total tokens calculated: %d", tokens)
        check_token_count(tokens, token_limit_for(user))

        # Build directory structure from loaded documents
        # Format matches local file uploads: nested structure with type, size_bytes, token_count
        directory_structure = {}
        fetched = datetime.datetime.now(datetime.timezone.utc)
        fetched_at = fetched.isoformat()
        for doc in raw_docs:
            # Get the file path from extra_info
            # For crawlers: file_path is a virtual path like "guides/setup.md"
            # For other remotes: use key or title as fallback
            file_path = ""
            if doc.extra_info:
                file_path = (
                    doc.extra_info.get("file_path", "")
                    or doc.extra_info.get("key", "")
                    or doc.extra_info.get("title", "")
                )
            if not file_path:
                file_path = doc.doc_id or ""

            if file_path:
                # Calculate token count
                token_count = count_tokens_windowed(doc.text) if doc.text else 0

                # Estimate size in bytes from text content
                size_bytes = len(doc.text.encode("utf-8")) if doc.text else 0

                # Guess mime type from extension
                file_name = (
                    file_path.split("/")[-1] if "/" in file_path else file_path
                )
                ext = os.path.splitext(file_name)[1].lower()
                mime_types = {
                    ".txt": "text/plain",
                    ".md": "text/markdown",
                    ".pdf": "application/pdf",
                    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    ".doc": "application/msword",
                    ".html": "text/html",
                    ".json": "application/json",
                    ".csv": "text/csv",
                    ".xml": "application/xml",
                    ".py": "text/x-python",
                    ".js": "text/javascript",
                    ".ts": "text/typescript",
                    ".jsx": "text/jsx",
                    ".tsx": "text/tsx",
                }
                file_type = mime_types.get(ext, "application/octet-stream")

                # A web page keeps its address and title, so the Knowledge
                # tree names it and links it instead of showing "index.md".
                # After a redirect it keeps the addresses it was asked for too
                # (``requested_urls``): a page entry is listed as typed, so
                # removing the page must find every entry that leads to it.
                page = None
                if loader in _WEB_PAGE_LOADERS and doc.extra_info and doc.extra_info.get("source"):
                    # The tree is stored as JSONB, which refuses a NUL (a page title, say).
                    page = strip_null_bytes({
                        "url": doc.extra_info["source"],
                        **_alias_fields(_page_aliases(doc.extra_info["source"], doc.extra_info)),
                        "title": page_titles.get(doc.extra_info["source"]),
                        "fetched_at": fetched_at,
                    })

                # Build nested directory structure from path
                # e.g., "guides/setup.md" -> {"guides": {"setup.md": {...}}}
                add_file_to_structure(
                    directory_structure, file_path, file_type,
                    size_bytes=size_bytes, token_count=token_count, page=page,
                )

        # ``len(directory_structure)`` counts only top-level entries, so a
        # 1,474-file repo logged "44 files". Count the leaves instead — this
        # line is the operational signal that a remote ingest succeeded.
        logging.info(
            f"Built directory structure with "
            f"{count_structure_files(directory_structure)} files across "
            f"{len(directory_structure)} top-level entries: "
            f"{list(directory_structure.keys())}"
        )

        content_key, legacy_content_key = incremental.settings_keys(
            config, _REMOTE_INGEST_VERSION, settings.EMBEDDINGS_NAME,
        )
        content_files = _content_files(docs)
        for path in partly_read & set(content_files or {}):
            content_files[path]["partial"] = True
        if content_files is not None:
            # The settings this load extracted the files' text with, kept beside their validators.
            for group in content_files.values():
                group["fetch_inputs"] = fetch_inputs
        if operation_mode == "sync" and doc_id and content_files is not None and not store_rebuild:
            outcome = _sync_remote_changes(
                self,
                user=user, actor_id=actor_id, name_job=name_job, loader=loader, source_id=source_id_for_events,
                docs=docs, content_files=content_files, key=content_key, legacy_key=legacy_content_key,
                cfg=cfg, tokens=tokens,
                directory_structure=directory_structure, connection_id=connection_id,
                remote_loader=remote_loader, fetched_at=fetched_at, content_hashes=content_hashes,
                not_modified=not_modified, fingerprint=fingerprint,
                ocr_state=ocr_tally.refused() if ocr_tally is not None else None,
            )
            if outcome is not None:
                return outcome

        staged = None
        carried = _Carried()
        if operation_mode == "upload":
            embed_and_store_documents(
                docs, full_path, source_uuid, self,
                attempt_id=getattr(self.request, "id", None),
                user_id=progress_user,
                actor_id=progress_actor,
            )
            assert_index_complete(source_uuid)
        elif operation_mode == "sync":
            if not doc_id:
                logging.error("Invalid doc_id provided for sync operation: %s", doc_id)
                raise ValueError("doc_id must be provided for sync operation.")
            from docsgpt.vectorstore.base import legacy_path_key

            # What the rebuild keeps from the index it replaces, read before it
            # changes: the files it could not fetch (D1) and the chunks added by hand (D23).
            with db_readonly() as conn:
                repo = SourcesRepository(conn)
                before = repo.get_any(source_id_for_events, user)
                previous = s3_sync.previous_manifest(conn, before, remote_loader) if loader == "s3" and before else {}
            if loader == "s3":
                skipped = s3_sync.skipped_revisions(remote_loader, previous)
            keep = _kept_on_rebuild(
                remote_loader, (before or {}).get("directory_structure"),
                # The files the chunks name, when one names none (no content_files) too.
                content_files if content_files is not None else {
                    legacy_path_key(doc.metadata) for doc in docs
                    if isinstance(getattr(doc, "metadata", None), dict) and legacy_path_key(doc.metadata)
                },
                not_modified, documents=len(docs), skipped=s3_sync.keeps_copy(skipped), previous=previous,
            )
            # S3 removes its last files without a rebuild (``s3_sync.deletions_only``), or stops.
            explained_empty = loaded_nothing and loader != "s3" and _explained_empty(
                remote_loader, before or {}, keep,
            )
            if store_rebuild:
                # The previous store is not available to carry retained
                # versions. Never substitute chunks from a stale destination.
                if keep or not chunk_totals(docs)["chunk_count"]:
                    raise RuntimeError(_INCOMPLETE_STORE_REBUILD)
            else:
                carried = _carry_into_rebuild(
                    source_id_for_events, user, keep, lambda metadata: legacy_path_key(metadata) or "",
                    empty_linear=empty_linear,
                )
            if carried.docs:
                tokens += carried.tokens
                if loader == "s3":
                    if carried.record is not None and s3_sync.keeps_copy(skipped) & carried.manifest.keys():
                        raise RuntimeError("Cannot preserve indexed S3 copies during a rebuild in place.")
                    check_token_count(tokens, token_limit_for(user))
                directory_structure = incremental.structure_from_files({
                    **incremental.structure_files(directory_structure), **carried.tree,
                })
            # The index is rebuilt now: until it is stored again no manifest
            # vouches for it, so a sync that dies here leaves the next one full.
            # A rebuild in place keeps what it carries there meanwhile.
            if not store_rebuild:
                pending = carried.record
                if skipped or previous.get("skipped"):
                    # Until the replacement is live, a failed rebuild must still name earlier retained copies.
                    pending = s3_sync.interrupted_manifest(
                        {**previous, **(pending or {})}, (before or {}).get("directory_structure"), skipped,
                    )
                    pending.pop("format", None)  # A rebuild in progress must never validate an incremental sync.
                _save_source_sync_state(source_id_for_events, remote_files=pending)
            # Under a staging id where the store can swap it in at once, so
            # searches read the old index until the new one is complete.
            staged = staged_index_id(source_id_for_events)
            if (empty_linear or explained_empty) and not carried.docs:
                _empty_index(source_id_for_events, staged, full_path)
                embedded = 0
            else:
                embedded = embed_and_store_documents(
                    [*docs, *carried.docs], full_path, source_uuid, self,
                    attempt_id=getattr(self.request, "id", None),
                    user_id=progress_user,
                    actor_id=progress_actor,
                    index_id=staged,
                )
                assert_index_complete(source_uuid)
            if carried.record is not None and not empty_linear:
                # A final Linear deletion keeps its recovery copy until the
                # verified manifest replaces it, in case the notes did not land.
                _save_source_sync_state(source_id_for_events, remote_files=None)
        self.update_state(state="PROGRESS", meta={"current": 100})

        # Serialize remote_data as JSON if it's a dict (for S3, Reddit, etc.)
        remote_data_serialized = (
            json.dumps(source_data) if isinstance(source_data, dict) else source_data
        )
        file_data = {
            "name": name_job,
            "user": user,
            "tokens": tokens,
            **chunk_totals([*docs, *carried.docs]),
            "id": source_id_for_events,
            "type": loader,
            "remote_data": remote_data_serialized,
            "sync_frequency": sync_frequency,
            "directory_structure": json.dumps(directory_structure),
            **_creator_field(user, actor_id),
        }
        if operation_mode == "sync":
            # The API keeps the row's own name, type, remote_data, schedule
            # and config: they may have changed since this sync was queued,
            # and ``config`` here only chose how to chunk.
            file_data["operation"] = "sync"
        elif config:
            file_data["config"] = json.dumps(config)

        if store_rebuild:
            file_data["store_rebuild"] = json.dumps(store_rebuild)
        elif operation_mode == "sync":
            last_sync_now = datetime.datetime.now(datetime.timezone.utc)
            file_data["last_sync"] = last_sync_now

            try:
                with db_session() as conn:
                    repo = SourcesRepository(conn)
                    src = repo.get_any(source_id_for_events, user)
                    if src is not None:
                        repo.update(str(src["id"]), user, {"date": last_sync_now})
            except Exception as upd_err:
                logging.warning(
                    f"Failed to update last_sync for source {source_id_for_events}: {upd_err}"
                )
        if folder_id and operation_mode != "sync":
            file_data["folder_id"] = folder_id
        if staged:
            # The model and totals wait for the swap (_publish_swapped_index).
            file_data["staged"] = "1"
        refused = _upload_refusal(upload_index(full_path, file_data))
        if refused:
            if staged:
                discard_staged_index(source_id_for_events)
            # No website report either: nothing was stored.
            return _skip_refused_sync(self, user, source_id_for_events, name_job, loader, refused, actor_id)
        # The documents' rows follow the index (D39): swapped in with a staged
        # rebuild, written once an index built whole is stored otherwise.
        documents = [*records_from_chunks(docs, content_hashes, fetched_at=fetched), *carried.records]
        legacy = legacy_chunk_count([*docs, *carried.docs])
        verify = None
        if empty_linear and operation_mode == "sync":
            verify = partial(_verify_linear_deletion, source_id_for_events, carried.manual or [])
        if staged:
            if not _publish_staged_index(
                source_id_for_events, staged, embedded, file_data, documents, legacy, verify=verify,
            ):
                # No manifest vouches for an index the row doesn't describe: the next sync rebuilds it.
                content_files = None
        else:
            if verify is not None:
                verify()
            _replace_source_documents(source_id_for_events, documents, legacy)
        # The rebuilt index is live: the mark says which chunks added by hand it holds.
        _write_manual_mark(source_id_for_events, carried)
        if connection_id:
            _link_source_to_connection(source_id_for_events, str(connection_id))
        if operation_mode != "sync":
            # A new source's row exists only now; a sync stored its totals after loading.
            _save_source_ocr(source_id_for_events, user, ocr_tally)
        if loader == "s3" and carried.records:
            language_warning = s3_sync.language_warning(
                _reader_language_warnings(remote_loader), ((record.path, record.parse) for record in carried.records),
            )
        _save_ocr_skipped(
            source_id_for_events, user, ocr_tally.refused() if ocr_tally is not None else None, actor_id,
            language_warning=language_warning,
        )
        warnings = s3_sync.report(skipped, carried.manifest)
        if content_files is not None:
            try:
                manifest = incremental.build_manifest(
                    "content", content_key, {**_content_manifest(content_files), **carried.manifest},
                    skipped=skipped,
                    fingerprint=(
                        fingerprint
                        if not carried.failed and not _refused_any(remote_loader)
                        and not _failed_any(remote_loader)
                        and getattr(remote_loader, "listing_complete", None) is not False else None
                    ),
                )
                if loader == "s3":
                    s3_sync.record_unread_languages(manifest, remote_loader)
                _save_source_sync_state(source_id_for_events, remote_files=manifest)
            except Exception as err:  # noqa: BLE001 - the index is stored; the next sync is only a full one
                if skipped:
                    raise
                logging.warning(f"Could not record what source {source_id_for_events} indexed: {err}")
        if carried.row is not None:
            # The kept files whose fetch failed count one more failed sync; the others' counts end (D1).
            _record_fetch_failures(carried.row, carried.failed)
        website_fields = {}
        if loader == "website":
            website_fields = _record_website_report(
                source_id_for_events, user, getattr(remote_loader, "report", None) or {}, fetched_at,
            )
        _publish_source_event(
            user, actor_id,
            "source.ingest.completed",
            {
                "source_id": source_id_for_events,
                "job_name": name_job,
                "loader": loader,
                "operation": operation_mode,
                "tokens": tokens,
                **_remote_coverage(remote_loader),
                **warnings,
                **website_fields,
                **_ocr_language_fields(language_warning),
                **_task_id_field(self),
            },
            scope={"kind": "source", "id": source_id_for_events},
        )
        if operation_mode == "sync":
            _maybe_enqueue_graph_sync(cfg, source_id_for_events, user, getattr(self.request, "id", None), actor_id)
        else:
            _maybe_enqueue_graph_extraction(cfg, source_id_for_events, user, actor_id)
    except Exception as e:
        logging.error("Error in remote_worker task: %s", str(e), exc_info=True)
        if skipped and operation_mode == "sync":
            # A failed preflight leaves the old index live. Show the warning even then.
            try:
                with db_session() as conn:
                    s3_sync.record_interruption(conn, source_id_for_events, user, skipped)
            except Exception:
                logging.exception("Could not save S3 skip warnings for %s", source_id_for_events)
        close_failed_ingest_progress(source_id_for_events, task=self, error=e)
        _publish_source_event(
            user, actor_id,
            "source.ingest.failed",
            {
                "source_id": source_id_for_events,
                "job_name": name_job,
                "loader": loader,
                "operation": operation_mode,
                "error": str(e)[:1024],
                **_source_failure_fields(e),
                **_linear_failure_fields(e),
                **_task_id_field(self),
            },
            scope={"kind": "source", "id": source_id_for_events},
        )
        raise
    finally:
        if os.path.exists(full_path):
            shutil.rmtree(full_path)
    logging.info("remote_worker task completed successfully")
    return {
        "id": source_id_for_events,
        "urls": source_data,
        **_ocr_language_fields(language_warning),
        "name_job": name_job,
        "user": user,
        **_remote_coverage(remote_loader),
        **warnings,
    }


# Raised only for a real format break, so remote sources rebuild their index
# once on their next sync. A new per-chunk metadata key needs no bump: a file
# whose stable metadata alone changed has its chunks' metadata rewritten in
# place (``incremental.STABLE_METADATA_KEYS``), and any other key is in no hash.
_REMOTE_INGEST_VERSION = 1

# ``sources.metadata`` key holding, per path of a remote source, how many syncs
# in a row could not fetch it while its earlier chunks were kept.
FETCH_FAILURES_KEY = "fetch_failures"


def _page_addresses(remote_loader: Any, leaves: Mapping[str, Any]) -> Dict[str, List[str]]:
    """``{path: addresses}`` that still stand for each indexed page after a load.

    The page's own address comes first, then the recorded ones that led to it
    (``requested_urls``), less those the load found to lead elsewhere now
    (``led_to``): what becomes of such an address says nothing of the page it
    once led to. One the load got no answer for still stands for the page.

    Args:
        remote_loader: The loader, after its load.
        leaves: The leaves to read, by path; those of no page are left out.
    """
    led_to = getattr(remote_loader, "led_to", None)
    answers: Dict[str, set] = {}
    for url, targets in (led_to.items() if isinstance(led_to, Mapping) else ()):
        answers.setdefault(_web_page_key(url), set()).update(map(_web_page_key, targets))
    out = {}
    for path, leaf in leaves.items():
        if leaf.get("url"):
            own = _web_page_key(leaf["url"])
            out[path] = [leaf["url"], *(
                alias for alias in _page_aliases(leaf["url"], leaf)
                if own in answers.get(_web_page_key(alias), (own,))
            )]
    return out


def _robots_disallowed(remote_loader: Any, leaf: Any, aliases: Iterable[str]) -> bool:
    """Whether a Website load left an indexed page out because robots.txt disallows the page itself.

    Such a page is removed whatever else would keep it. The loader may have to
    fetch the robots.txt of the page's host to tell, so it is asked only about
    a page the sync is about to keep.

    Args:
        remote_loader: The loader, after its load.
        leaf: The page's leaf in the source's tree.
        aliases: The other addresses that still stand for it (``_page_addresses``).

    Returns:
        False for a loader with no such rules (``disallows``), or a file with no address.
    """
    disallows = getattr(remote_loader, "disallows", None)
    url = leaf.get("url") if isinstance(leaf, dict) else None
    return bool(url and callable(disallows) and disallows(url, aliases) is True)


def _kept_from_nothing(
    remote_loader: Any, indexed: Iterable[str], tree: Any, unfetched: Mapping[str, str],
) -> Dict[str, str]:
    """``{path: reason}`` of the indexed files a load of nothing keeps beside those whose fetch failed (D1).

    Such a load removes a file only for a reason of the file's own: its
    address answered 404 or 410 (``gone``), robots.txt disallows it, or the
    load accounts for all it was asked for and the file is no part of that.
    The last takes a listing read whole (``listing_complete``), or a load that
    says what became of its pages (some gone, failed, or leading elsewhere now) and names no address
    that could be the file's: one that failed or gave no text (``undecided``)
    may be any page whose leaf doesn't say what led to it. An address only a
    redirect led to (``redirect_targets``) is the page's own: it keeps the file
    indexed under it, and stands for no other.

    Args:
        remote_loader: The loader, after its load.
        indexed: The paths the source has indexed.
        tree: The source's ``directory_structure`` before this sync.
        unfetched: What ``_fetch_failed_paths`` found of them.

    Returns:
        The files to keep, less those OCR was refused for (kept without a failure).
    """
    def reported(name: str) -> set:
        value = getattr(remote_loader, name, None)
        return {str(item) for item in value} if isinstance(value, (dict, set, frozenset, list, tuple)) else set()

    refused, gone, undecided = reported("ocr_refused"), reported("gone"), reported("undecided")
    gone_keys = {_web_page_key(address) for address in gone}
    # Addresses only: a repository names its files by path, which is what the tree holds.
    failed = reported("fetch_failed")
    open_keys = {_web_page_key(key) for key in failed | undecided if "://" in key}
    asked_keys = {
        _web_page_key(key) for key in failed | (undecided - reported("redirect_targets")) if "://" in key
    }
    scopes = getattr(remote_loader, "incomplete_scopes", None)
    whole = getattr(remote_loader, "listing_complete", None) is True
    indexed = set(indexed)
    leaves = incremental.structure_files(tree)
    pages = {path: leaf for path, leaf in leaves.items() if path in indexed and leaf.get("url")}
    addresses = _page_addresses(remote_loader, pages)
    keys = {path: [_web_page_key(address) for address in listed] for path, listed in addresses.items()}
    # An address that leads elsewhere now is still known by the page it led to: it could be no other's.
    matched = {
        _web_page_key(address)
        for leaf in pages.values() for address in [leaf["url"], *_page_aliases(leaf["url"], leaf)]
    }
    led_away = bool(matched - {key for page_keys in keys.values() for key in page_keys})
    accounted = whole or (bool(unfetched or gone or led_away) and asked_keys <= matched)
    out = {}
    for path in indexed - refused - unfetched.keys() - gone:
        page_keys = keys.get(path)
        if page_keys:
            absent = accounted and not open_keys.intersection(page_keys)
            if (
                absent or page_keys[0] in gone_keys
                or _robots_disallowed(remote_loader, leaves[path], addresses[path][1:])
            ):
                continue
        elif accounted and path not in undecided and not open_keys and not (isinstance(scopes, list) and scopes):
            continue
        out[path] = "The load returned nothing"
    return out


def _fetch_failed_paths(remote_loader: Any, indexed: Iterable[str], tree: Any) -> Dict[str, str]:
    """``{path: reason}`` of the indexed files a remote load could not fetch.

    A loader reports a file it could not fetch by its path (GitHub) or a page
    by its address (``fetch_failed``; a 404 or 410 is no failure), and a site
    whose pages it could not all list by the site's ``accepts``
    (``incomplete_scopes``; one with a ``reason`` says why); a page whose own
    address answered 404 or 410 (``gone``) is not kept for its site, nor for an
    old address of its that failed; nor is a page robots.txt disallows
    (``_robots_disallowed``). An address is matched to its path through the source's tree, whose
    page leaves keep the address they were fetched from and the ones that led there; one of
    the latter that leads elsewhere now matches none (``_page_addresses``).

    Args:
        remote_loader: The loader, after its load.
        indexed: The paths the source has indexed.
        tree: The source's ``directory_structure`` before this sync.

    Returns:
        The failed paths among ``indexed``, with why.
    """
    failed = getattr(remote_loader, "fetch_failed", None)
    failed = failed if isinstance(failed, dict) else {}
    scopes = getattr(remote_loader, "incomplete_scopes", None)
    scopes = [scope for scope in scopes if callable(scope)] if isinstance(scopes, list) else []
    if not failed and not scopes:
        return {}
    gone = getattr(remote_loader, "gone", None)
    gone = {_web_page_key(str(address)) for address in gone} if isinstance(gone, (set, list, tuple)) else set()
    indexed = set(indexed)
    out = {str(key): str(reason) for key, reason in failed.items() if key in indexed}
    by_address: Dict[str, str] = {}
    gone_paths = set()
    leaves = incremental.structure_files(tree)
    pages = _page_addresses(remote_loader, {path: leaf for path, leaf in leaves.items() if path in indexed})
    for path, addresses in pages.items():
        keys = [_web_page_key(address) for address in addresses]
        for page_key in keys:
            by_address.setdefault(page_key, path)
        # Only the page's own address answering 404 or 410 shows it is gone; an old
        # address that once redirected to it can go while the page stays.
        if keys[0] in gone:
            gone_paths.add(path)
        if path in out or keys[0] in gone:
            continue
        scope = next((scope for scope in scopes if any(scope(address) for address in addresses)), None)
        if scope is not None and not _robots_disallowed(remote_loader, leaves[path], addresses[1:]):
            out[path] = getattr(scope, "reason", None) or "The site's pages could not all be listed"
    for key, reason in failed.items():
        path = by_address.get(_web_page_key(str(key)))
        # An old address failing doesn't bring back a page whose own address is gone or disallowed.
        if path and path not in gone_paths and not _robots_disallowed(remote_loader, leaves[path], pages[path][1:]):
            out[path] = str(reason)
    return out


def _refused_any(remote_loader: Any) -> bool:
    """Whether the load left a file out because OCR was refused for it."""
    refused = getattr(remote_loader, "ocr_refused", None)
    return isinstance(refused, dict) and bool(refused)


def _failed_any(remote_loader: Any) -> bool:
    """Whether the load could not read a file it listed, one never indexed included (``fetch_failed``).

    A run with one stores no source fingerprint, so the next sync of the same
    listing loads and tries that file again instead of skipping the source.
    """
    failed = getattr(remote_loader, "fetch_failed", None)
    return isinstance(failed, dict) and bool(failed)


def _record_fetch_failures(row: Dict[str, Any], failed: Dict[str, str]) -> None:
    """Count, per path, the syncs in a row that could not fetch it (``metadata.fetch_failures``).

    A path fetched again, or confirmed gone, loses its count. Best effort:
    the sync has already been saved.

    Args:
        row: The source's row as the sync read it.
        failed: ``{path: reason}`` of the paths this sync kept because their fetch failed.
    """
    try:
        # Legacy rows hold the metadata as JSON text.
        previous = _json_object(row.get("metadata")).get(FETCH_FAILURES_KEY)
        previous = previous if isinstance(previous, dict) else {}
        if not failed and not previous:
            return
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        current = {}
        for path, reason in failed.items():
            before = previous.get(path) if isinstance(previous.get(path), dict) else {}
            current[path] = {
                "failures": int(before.get("failures") or 0) + 1,
                "error": reason[:300],
                "since": before.get("since") or now,
            }
        with db_session() as conn:
            repo = SourcesRepository(conn)
            if current:
                repo.set_metadata_key(str(row["id"]), row.get("user_id"), FETCH_FAILURES_KEY, current)
            else:
                repo.remove_metadata_key(str(row["id"]), row.get("user_id"), FETCH_FAILURES_KEY)
            # Each failing document's own row says so too (D1, M06b); after
            # ``STALE_AFTER_FAILURES`` in a row it is shown stale, still kept.
            SourceDocumentsRepository(conn).record_fetch_failures(
                str(row["id"]),
                {path: (entry["failures"], entry["error"], entry["since"]) for path, entry in current.items()},
            )
    except Exception as err:  # noqa: BLE001 - the sync itself is saved
        logging.warning(f"Could not record the failed fetches of source {row.get('id')}: {err}")


@dataclass
class _Carried:
    """What a full rebuild of a source keeps from the index it replaces (D1, D23).

    Attributes:
        docs: The kept chunks, to embed into the new index with the loaded
            ones: the files the load could not fetch (or left out for OCR,
            or found unchanged upstream) and every chunk added by hand.
        manifest: The content records of the kept files.
        tree: Their entries in the source's file tree.
        records: Their catalog rows.
        failed: ``{path: reason}`` of the kept files whose fetch failed.
        tokens: What the kept files and the chunks added by hand hold.
        row: The source's row as the rebuild found it.
        record: What a rebuild in place keeps in ``sources.remote_files``
            until its index is stored (:data:`REBUILD_CARRY_KIND`); ``None``
            when it carries nothing or keeps the live index until a swap.
        manual: The chunks added by hand it carries, as ``_carried_chunk``
            gives them: once its index is live they are all the index holds,
            and :func:`_write_manual_mark` writes the source's mark from
            them. Empty when it could carry none (the index held none, can
            never be read, or cannot be listed); ``None`` when it did not
            read the index, which leaves the mark as it is.
    """

    docs: List[Any] = dataclasses.field(default_factory=list)
    manifest: Dict[str, Dict[str, Any]] = dataclasses.field(default_factory=dict)
    tree: Dict[str, dict] = dataclasses.field(default_factory=dict)
    records: List[DocumentRecord] = dataclasses.field(default_factory=list)
    failed: Dict[str, str] = dataclasses.field(default_factory=dict)
    tokens: int = 0
    row: Optional[Dict[str, Any]] = None
    record: Optional[Dict[str, Any]] = None
    manual: Optional[List[Dict[str, Any]]] = None


#: ``sources.remote_files`` while a rebuild in place runs: the chunks it
#: carries, which its delete takes out of the index. A rebuild that fails part
#: way leaves it, so the next one (which it forces, being no manifest) reads
#: them from here; the rebuild that stores its index clears it.
REBUILD_CARRY_KIND = incremental.REBUILD_CARRY_KIND


def _carried_chunk(chunk: Any) -> Dict[str, Any]:
    """A stored chunk as a rebuild carries it: its text and its metadata, less the store's source id."""
    metadata = incremental._metadata_of(chunk)
    return {
        "text": str((chunk.get("text") if isinstance(chunk, dict) else getattr(chunk, "text", "")) or ""),
        "metadata": {k: v for k, v in (metadata or {}).items() if k != "source_id"},
    }


def _rebuilds_in_place(source_id: str) -> bool:
    """Whether a full rebuild of the source deletes its live chunks before it embeds: Milvus, Elasticsearch, MongoDB."""
    from docsgpt.vectorstore.vector_creator import VectorCreator

    if staged_index_id(source_id) is not None:
        return False
    return not VectorCreator.store_class(settings.VECTOR_STORE).builds_index_files()


def _vector_doc(chunk: Any) -> Any:
    """A stored chunk as a document to embed again: its text and metadata, less the store's source id."""
    from docsgpt.vectorstore.document_class import Document as VectorDocument

    text = chunk.get("text") if isinstance(chunk, dict) else getattr(chunk, "text", "")
    metadata = chunk.get("metadata") if isinstance(chunk, dict) else getattr(chunk, "metadata", None)
    metadata = {k: v for k, v in (metadata or {}).items() if k != "source_id"}
    return VectorDocument(page_content=str(text or ""), metadata=metadata)


def _record_of(row: Dict[str, Any]) -> DocumentRecord:
    """A catalog row as the record a rebuild writes back, unchanged.

    Its file was not read again (``indexed`` false), so the row keeps its ``indexed_at``.
    """
    return DocumentRecord(**{
        name: row.get(name) for name in (f.name for f in dataclasses.fields(DocumentRecord)) if name != "indexed"
    }, indexed=False)


def _carry_into_rebuild(
    source_id: str, user: str, keep: Dict[str, Optional[str]], key: Callable[[dict], str],
    *, empty_linear: bool = False,
) -> _Carried:
    """Read what a full rebuild keeps from the source's current index, before the rebuild replaces it.

    A file that could not be fetched (D1) keeps its previous chunks, row,
    tree entry and record, as a file-by-file sync keeps it: the rebuild
    embeds those chunks again beside the loaded ones. Every chunk added by
    hand (D23) is carried the same way. A file with no chunks left is not
    kept. Except on a final Linear deletion, with no file to keep and no
    ``manual_chunks`` mark on the source, the index is not read at all.

    For S3, every file to keep needs a complete, verifiable read. Otherwise
    the sync stops before replacing the index.

    For other loaders an index that is not there, or that can never be read (index files out
    of step with each other, or bytes that are no index), has nothing to
    carry, and a store that cannot list its chunks carries nothing: the
    rebuild goes on from the load alone, as before (it is what repairs such
    an index). Any other failure
    to read raises, so the rebuild stops before it replaces an index whose
    hand-added chunks it could not read.

    A rebuild in place (:func:`_rebuilds_in_place`) deletes the index before
    it embeds what it carries, so what it carries is also returned as
    ``record``, for the caller to keep in ``sources.remote_files`` until the
    index is stored. When an earlier one failed part way and left that
    record, the kept files and the hand-added chunks are read from it, not
    from the half-built index (which adds only hand-added chunks it lacks),
    so the rebuild embeds the same chunks in the same order and resumes it.

    Args:
        source_id: The source.
        user: Its owner.
        keep: ``{path: reason}`` of the files to keep; a reason names a failed
            fetch, ``None`` a file kept for another reason.
        key: Reads a chunk's tree path from its metadata.
        empty_linear: Verify what the final deletion will remove and carry
            every hand-added chunk, even if its source mark is missing.

    Returns:
        What to carry; empty when nothing is kept.

    Raises:
        Exception: The source's row or its index could not be read for now.
    """
    carried = _Carried()
    with db_readonly() as conn:
        repo = SourcesRepository(conn)
        carried.row = repo.get_any(source_id, user)
        stored = incremental._manifest_object(repo.get_remote_files(source_id)) if carried.row else None
        rows = SourceDocumentsRepository(conn).list_for_source(source_id) if keep else []
    if carried.row is None:
        return carried
    left = (stored or {}) if (stored or {}).get("kind") == REBUILD_CARRY_KIND else {}
    marked = _json_object(carried.row.get("metadata")).get("manual_chunks")
    if not keep and not left and not marked and not empty_linear:
        # No file to keep, and no chunk added by hand: the chunk API marks the
        # source when it adds one. Nothing to read the index for.
        return carried
    # From here the rebuilt index holds only the hand-added chunks carried, none when nothing is.
    carried.manual = []
    strict = bool(keep) and carried.row.get("type") == "s3"
    store = _open_index_to_carry(source_id)
    if empty_linear:
        found = {}
        found_manual = []
        if store is not None:
            _, found_manual = _linear_index_chunks(store, carried.row, (stored or {}).get("files") or {})
    elif store is None:
        if strict:
            raise RuntimeError("Cannot preserve indexed S3 files. Check the source's vector store and retry.")
        return carried
    else:
        try:
            found, found_manual = incremental.carried_chunks(store, keep, key)
        except NotImplementedError as err:
            if strict:
                raise RuntimeError("Cannot read the indexed S3 files to preserve them.") from err
            logging.warning(f"The rebuild of source {source_id} keeps nothing of its index: {err}")
            return carried
    by_path = {path: [_carried_chunk(c) for c in chunks] for path, chunks in found.items()}
    manual = [_carried_chunk(c) for c in found_manual]
    if left:
        # What a rebuild in place that failed part way carried, which its delete took out of the index.
        left_paths = left.get("paths") if isinstance(left.get("paths"), dict) else {}
        by_path = {
            **{
                path: list(chunks) for path, chunks in left_paths.items()
                if path in keep and isinstance(chunks, list)
            },
            **{path: chunks for path, chunks in by_path.items() if path not in left_paths},
        }
        left_manual = [c for c in left.get("manual") or [] if isinstance(c, dict)]
        seen = {incremental.chunk_identity(c) for c in left_manual}
        manual = [*left_manual, *(c for c in manual if incremental.chunk_identity(c) not in seen)]
    if empty_linear and marked and not manual:
        raise RuntimeError("Cannot preserve manual chunks of the empty Linear source.")
    carried.manual = manual
    old_files = (stored or {}).get("files") if isinstance((stored or {}).get("files"), dict) else {}
    tree = incremental.structure_files(carried.row.get("directory_structure"))
    verified = s3_sync.verify_preserved(keep, by_path, stored, carried.row.get("directory_structure")) if strict else {}
    for path, chunks in by_path.items():
        texts = [str((c.get("text") if isinstance(c, dict) else getattr(c, "text", "")) or "") for c in chunks]
        metas = [incremental._metadata_of(c) for c in chunks]
        old = old_files.get(path) if isinstance(old_files.get(path), dict) else {}
        tokens = verified.get(path) or int(old.get("tokens") or 0) or sum(count_tokens_windowed(text) for text in texts)
        # Without its fetch validators: it was not read under this rebuild's
        # settings, so the next sync fetches it whole instead of keeping it on a 304.
        carried.manifest[path] = {**incremental.file_hashes(texts, metas), "tokens": tokens}
        carried.tokens += tokens
        carried.docs.extend(_vector_doc(chunk) for chunk in chunks)
        if path in tree:
            carried.tree[path] = tree[path]
        if keep.get(path):
            carried.failed[path] = str(keep[path])
    carried.records = [_record_of(row) for row in rows if row.get("path") in by_path]
    carried.docs.extend(_vector_doc(chunk) for chunk in manual)
    # Counted as the chunk API counted them in, so deleting one later takes out what it put in.
    carried.tokens += sum(count_tokens_windowed(chunk["text"]) for chunk in manual)
    if carried.docs and _rebuilds_in_place(source_id):
        carried.record = {"kind": REBUILD_CARRY_KIND, "paths": by_path, "manual": manual}
    if carried.docs:
        logging.info(
            f"The rebuild of source {source_id} keeps {len(by_path)} file(s) it could not fetch or left alone "
            f"and {len(manual)} chunk(s) added by hand"
        )
    return carried


def _write_manual_mark(source_id: str, carried: _Carried) -> None:
    """Write a source's ``metadata.manual_chunks`` from the chunks added by hand its rebuild carried (D23).

    Called once the rebuilt index is live. The rebuild is the one writer
    that replaces the whole index, so the mark it leaves is what the index
    holds: one entry per chunk carried, or no mark when it carried none. A
    legacy ``true`` becomes the list. A rebuild that did not read the index
    (``carried.manual`` is ``None``) leaves the mark alone, as does one that
    would write what the row already holds. Best effort, as the totals
    written beside it: a write that fails leaves the mark as it was.

    Args:
        source_id: The source.
        carried: What the rebuild carried (:func:`_carry_into_rebuild`).
    """
    if carried.manual is None or carried.row is None:
        return
    entries = [manual_chunk_entry(_json_object(chunk.get("metadata"))) for chunk in carried.manual]
    if _json_object(carried.row.get("metadata")).get("manual_chunks") == (entries or None):
        return
    try:
        with db_session() as conn:
            repo = SourcesRepository(conn)
            if entries:
                repo.set_metadata_key(source_id, carried.row.get("user_id"), "manual_chunks", entries)
            else:
                repo.remove_metadata_key(source_id, carried.row.get("user_id"), "manual_chunks")
    except Exception as err:  # noqa: BLE001 - the index is stored; only the mark lags
        logging.warning(f"Could not write the manual-chunks mark of source {source_id}: {err}")


def _open_index_to_carry(source_id: str) -> Optional[Any]:
    """The source's current index, opened to read what a rebuild keeps; ``None`` when it has none to read.

    A store that builds index files (FAISS) is opened whatever embedding
    model it was built with (its chunks are embedded again anyway, and a
    model change is what makes the rebuild) and as empty when it has no
    files. Its files missing, out of step with each other, or an
    ``index.faiss`` FAISS can't read as an index answer ``None``: they can
    never be read, and the rebuild replaces them.

    Raises:
        Exception: Any other failure to open it (a storage error): the rebuild must not go on.
    """
    from docsgpt.vectorstore.vector_creator import VectorCreator

    store_cls = VectorCreator.store_class(settings.VECTOR_STORE)
    builds_files = store_cls.builds_index_files()
    extra = {"create_if_missing": True, "skip_dimension_check": True} if builds_files else {}
    try:
        return VectorCreator.create_vectorstore(settings.VECTOR_STORE, source_id, settings.EMBEDDINGS_KEY, **extra)
    except Exception as err:
        causes = []
        cause: Optional[BaseException] = err
        while cause is not None and len(causes) < 10:
            causes.append(cause)
            cause = cause.__cause__ or cause.__context__
        if builds_files and any(isinstance(c, (FileNotFoundError, ValueError)) for c in causes):
            logging.warning(f"The index of source {source_id} can't be read; the rebuild replaces it: {err}")
            return None
        raise


def _kept_on_rebuild(
    remote_loader: Any, tree: Any, loaded: Iterable[str], not_modified: Iterable[str] = (),
    documents: Optional[int] = None, skipped: Iterable[str] = (), previous: Optional[dict] = None,
) -> Dict[str, Optional[str]]:
    """The indexed files a remote rebuild keeps as they are, as a file-by-file sync would (D1).

    Those whose fetch failed (with why), those the load left out because OCR
    was refused, and those found unchanged upstream without being fetched.
    A load of nothing also keeps every file it gives no reason to remove (``_kept_from_nothing``);
    a listing cut short (``listing_complete`` false) keeps those it did not reach.

    Args:
        remote_loader: The loader, after its load.
        tree: The source's ``directory_structure`` before the rebuild.
        loaded: The tree paths the load read.
        not_modified: Tree paths the load found unchanged and did not fetch.
        documents: How many chunks the load gave, those naming no file
            included; ``None`` counts ``loaded``. A load with any is no load of nothing.
        skipped: S3 keys skipped by policy, whose older indexed copy stays (``s3_sync.keeps_copy``).
        previous: The S3 manifest, including keys the tree cannot represent.

    Returns:
        ``{path: reason or None}``.
    """
    indexed = set(incremental.structure_files(tree)) | set((previous or {}).get("files") or {})
    loaded = set(loaded)
    refused = getattr(remote_loader, "ocr_refused", None)
    refused = set(refused) if isinstance(refused, dict) else set()
    unfetched = _fetch_failed_paths(remote_loader, indexed, tree)
    nothing = not loaded if documents is None else not documents
    if nothing and indexed and not not_modified:
        unfetched = {**_kept_from_nothing(remote_loader, indexed, tree, unfetched), **unfetched}
    if getattr(remote_loader, "listing_complete", None) is False:
        # An S3 listing whose last page says there is more: the objects it did not reach are not gone.
        unfetched = {
            **{path: "The listing was cut short" for path in indexed - refused - set(not_modified)},
            **unfetched,
        }
        # Only skips from this listing were reached. Older skips may still be beyond the cut.
        for path in getattr(remote_loader, "skipped", None) or ():
            unfetched.pop(path, None)
    keep: Dict[str, Optional[str]] = {path: None for path in (refused | set(not_modified) | set(skipped)) & indexed}
    keep.update(unfetched)
    if getattr(remote_loader, "listing_complete", None) is False:
        for path in getattr(remote_loader, "gone", None) or ():
            keep.pop(path, None)
    return {path: reason for path, reason in keep.items() if path not in loaded}


def _explained_empty(remote_loader: Any, row: Mapping[str, Any], keep: Mapping[str, Any]) -> bool:
    """Whether a rebuild whose load gave nothing may publish an empty index: the load says why, page by page.

    ``_kept_on_rebuild`` has already kept every file the tree names that the
    load does not explain (``_kept_from_nothing``), so with nothing kept each
    has a reason of its own to go. Without a tree the load must leave no
    question open at all.

    Args:
        remote_loader: The loader, after its load.
        row: The source's row before the rebuild.
        keep: What ``_kept_on_rebuild`` keeps.

    Returns:
        True too for a source an earlier sync emptied: it has nothing to lose.
        False when a file is kept (the rebuild then holds just those), when
        nothing explains the load, or when something failed or gave no text
        and the tree can't tell which page that was: the rebuild then fails,
        and the index stays as it is.
    """
    if keep or getattr(remote_loader, "not_modified", None):
        return False
    leaves = incremental.structure_files(row.get("directory_structure"))
    if not leaves and row.get("chunk_count") == 0:
        return True
    if _failed_any(remote_loader) or getattr(remote_loader, "incomplete_scopes", None):
        return bool(leaves) and all(leaf.get("url") for leaf in leaves.values())
    return bool(leaves) or not getattr(remote_loader, "undecided", None) and bool(
        getattr(remote_loader, "gone", None) or getattr(remote_loader, "listing_complete", None) is True
    )


def _partly_read_paths(raw_docs: Iterable[Any]) -> set:
    """Tree paths requiring another read because OCR missed pages or requested languages.

    A path as :func:`_content_files` names it (``legacy_path_key``).
    """
    from docsgpt.vectorstore.base import legacy_path_key

    out = set()
    for doc in raw_docs:
        if _partial_parse(doc):
            meta = getattr(doc, "extra_info", None) or {}
            path = legacy_path_key(meta) or getattr(doc, "doc_id", None)
            if path:
                out.add(str(path))
    return out


def _content_files(docs: List[Any]) -> Optional[Dict[str, Dict[str, Any]]]:
    """A remote ingest's chunks grouped by the file they came from, with each file's two hashes.

    A chunk's file is its ``file_path``, else its ``key``, else its ``title``
    (``legacy_path_key``), as the source's file tree names it.

    Args:
        docs: The chunks, in vector-store form (``page_content``, ``metadata``).

    Returns:
        ``{path: {"docs": [...], "text_sha": ..., "meta_sha": ..., "tokens": ...}}``
        (``incremental.file_hashes``), or ``None`` when a chunk names no
        file, so the sync can't tell its file apart.
    """
    from docsgpt.vectorstore.base import legacy_path_key

    files: Dict[str, Dict[str, Any]] = {}
    for doc in docs:
        metadata = getattr(doc, "metadata", None)
        path = legacy_path_key(metadata) if isinstance(metadata, dict) else None
        if not path:
            return None
        files.setdefault(path, {"docs": []})["docs"].append(doc)
    for group in files.values():
        texts = [str(getattr(doc, "page_content", "") or "") for doc in group["docs"]]
        group.update(incremental.file_hashes(texts, [dict(doc.metadata) for doc in group["docs"]]))
        group["tokens"] = sum(count_tokens_windowed(text) for text in texts)
    return files


def _content_manifest(files: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """A content manifest's files: each path's text and metadata hashes, token count and fetch validators.

    A file read without every page (``partial``) keeps no validators: its next fetch is never skipped.
    """
    out = {}
    for path, group in files.items():
        record = {"text_sha": group["text_sha"], "meta_sha": group["meta_sha"], "tokens": group["tokens"]}
        docs = group.get("docs") or []
        fetch = incremental.fetch_validators(dict(docs[0].metadata)) if docs and not group.get("partial") else None
        if fetch:
            # What the next sync's fetch of the file can be conditional on (D22).
            record["fetch"] = _with_fetch_inputs(fetch, group.get("fetch_inputs"))
        out[path] = record
    return out


def _fetch_inputs(loader: str, source_data: Any, config: Any = None) -> Optional[Dict[str, Any]]:
    """The loader settings that change the text a fetched document gives, or ``None`` when none do.

    A Website source's ``keep_links`` keeps link URLs in page text, so a page
    unchanged upstream reads differently once it is switched. An S3 object
    that is not plain text goes through a file parser, so its text follows
    the parse settings (``_parse_settings_key``). A manifest record keeps
    them beside its validators (``_with_fetch_inputs``), and a sync sends
    those validators only while the settings are the same
    (``_conditional_sync``): a switch fetches every file whole once, and the
    text hash re-embeds only the files whose text changed.

    Args:
        loader: The remote loader's name.
        source_data: The loader's input (a Website source's config, as a dict or JSON).
        config: The source's config: with OCR turned off for it the parse settings are others.
    """
    if loader == "s3":
        from docsgpt.parser.remote.s3_loader import download_policy_key

        return {"parse": _parse_settings_key(config), "policy": download_policy_key()}
    if loader != "website":
        return None
    try:
        raw = json.loads(source_data) if isinstance(source_data, str) else source_data
    except ValueError:
        raw = None
    return {"keep_links": bool(raw.get("keep_links")) if isinstance(raw, dict) else False}


def _with_fetch_inputs(fetch: Dict[str, Any], inputs: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """A manifest record's ``fetch`` with the settings its text was extracted under (``_fetch_inputs``)."""
    return {**fetch, "inputs": inputs} if inputs is not None else fetch


@dataclass
class _ConditionalSync:
    """What a remote sync knows before it loads, to fetch only what changed (D22, M06b).

    Attributes:
        previous: ``{doc_key: validators}`` for the loader (``BaseRemote.previous``).
        paths: The tree path of each of those documents, by ``doc_key``.
        fingerprint: The source fingerprint the last complete sync stored.
        clean: Whether that sync left nothing to retry: no file whose fetch
            failed, none waiting for OCR, none half-written.
        current: The fingerprint this sync computed, once it has.
        warnings: Policy skips and OCR issues still in force on an unchanged source.
        skipped: What the last sync skipped, by object key (S3).
    """

    previous: Dict[str, Dict[str, Any]]
    paths: Dict[str, str]
    fingerprint: Optional[str]
    clean: bool
    current: Optional[str] = None
    warnings: Optional[dict] = None
    skipped: Mapping[str, incremental.SkippedFile] = dataclasses.field(default_factory=dict)

    def unchanged(self) -> bool:
        """Whether the source is as the last complete sync left it: nothing to load."""
        return bool(self.clean and self.current and self.current == self.fingerprint)

    def paths_of(self, doc_keys: Any) -> set:
        """The tree paths of the documents a load found unchanged."""
        if not isinstance(doc_keys, (set, frozenset, list, tuple)):
            return set()
        return {self.paths[key] for key in doc_keys if key in self.paths}


def _conditional_sync(
    source_id: str, user: str, keys: Tuple[str, Optional[str]], fetch_inputs: Optional[Dict[str, Any]] = None,
) -> Optional[_ConditionalSync]:
    """What a sync may skip fetching, from the manifest its last sync stored; ``None`` when it must load all.

    Only a manifest a file-by-file sync can use (the current settings, the
    current stable keys, an index it may edit in place) vouches for the
    files: a sync that would rebuild the index must read every file. A file
    waiting for OCR is always read again, so is every file of a source with
    any (the OCR state counts them, it doesn't name them). Never raises.

    Args:
        source_id: The source.
        user: Its owner.
        keys: The settings key and its legacy form (``incremental.settings_keys``).
        fetch_inputs: The loader settings the load extracts text with (``_fetch_inputs``):
            a record's validators are sent only when it was fetched under the same ones.
    """
    try:
        with db_readonly() as conn:
            repo = SourcesRepository(conn)
            row = repo.get_any(source_id, user)
            raw = repo.get_remote_files(source_id) if row is not None else None
    except Exception as err:  # noqa: BLE001 - the sync then loads every file
        logging.warning(f"Could not read what source {source_id} indexed; loading it whole: {err}")
        return None
    if row is None or not _can_edit_index_in_place(row):
        return None
    key, legacy = keys
    manifest = incremental.load_manifest(raw, "content", (key, legacy) if legacy else key)
    if manifest is None or incremental.manifest_meta_keys(raw) != incremental.stable_keys_tag():
        return None
    metadata = _json_object(row.get("metadata"))
    if metadata.get("ocr_skipped"):
        return None
    previous: Dict[str, Dict[str, Any]] = {}
    paths: Dict[str, str] = {}
    pending = False
    skipped = incremental.stored_skipped_files(raw) if row.get("type") == "s3" else {}
    for path, record in manifest.items():
        if not record.get("text_sha"):
            pending = True
            continue
        if path in skipped:
            # The validators describe the indexed copy, never the skipped replacement.
            continue
        fetch = record.get("fetch")
        if not isinstance(fetch, dict) or not isinstance(fetch.get("doc_key"), str):
            continue
        if fetch.get("inputs") != fetch_inputs:
            # Its text was extracted under other settings (or before they were
            # recorded): a 304 would keep it, so it is fetched whole.
            continue
        previous[fetch["doc_key"]] = {k: v for k, v in fetch.items() if k not in ("doc_key", "inputs")}
        paths[fetch["doc_key"]] = path
    return _ConditionalSync(
        previous=previous, paths=paths, fingerprint=incremental.manifest_fingerprint(raw),
        clean=not pending and not metadata.get(FETCH_FAILURES_KEY),
        warnings={
            **s3_sync.report(skipped, manifest),
            **_ocr_language_fields(s3_sync.stored_language_warning(metadata.get("ocr_language_warning"), manifest)),
        },
        skipped=skipped,
    )


def _remote_fingerprint(
    remote_loader: Any, loader_input: Any, source_data: Any, fetch_inputs: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """A remote load's source fingerprint: the loader's, bound to its input and the release (M06b).

    ``None`` when the loader gives none or fails to (logged): the sync loads.
    Errors a load would stop on too (a rate limit, a rejected token, an S3
    endpoint that may not be connected to) are raised.

    Args:
        remote_loader: The loader.
        loader_input: What the loader reads (with a connection's credentials).
        source_data: The source's stored input.
        fetch_inputs: The settings the load extracts text with (``_fetch_inputs``):
            once they change, the source is loaded even with the same listing.
    """
    from docsgpt.parser.remote.github_loader import GitHubRateLimited
    from docsgpt.parser.remote.s3_loader import S3EndpointRefused

    try:
        found = remote_loader.sync_fingerprint(loader_input)
    except (GitHubRateLimited, GitHubTokenRejected, S3EndpointRefused):
        raise
    except Exception as err:  # noqa: BLE001 - the sync loads everything instead
        logging.warning(f"Could not fingerprint a {type(remote_loader).__name__} load: {err}")
        return None
    if not isinstance(found, str) or not found:
        return None
    from docsgpt.version import __version__

    # A new release may read upstream differently (new metadata): its first sync loads instead of
    # skipping the whole source. Files whose validators still match (an ETag, a blob sha, a 304) are
    # not read again even then; a parser fix that changes their text bumps ``_REMOTE_INGEST_VERSION``.
    payload = {"loader": found, "input": source_data, "release": __version__}
    if fetch_inputs is not None:
        payload["inputs"] = fetch_inputs
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _remote_unchanged(
    task: Any, user: str, actor_id: Optional[str], name_job: str, loader: str, source_id: str,
    warnings: Optional[dict] = None,
) -> Dict[str, Any]:
    """Close a remote sync whose fingerprint matches the last one: the index is kept, nothing was loaded."""
    _mark_source_synced(source_id, user)
    logging.info(f"Synced {loader} source {source_id}: unchanged upstream, nothing fetched")
    task.update_state(state="PROGRESS", meta={"current": 100})
    _publish_source_event(
        user, actor_id,
        "source.ingest.completed",
        {
            "source_id": source_id, "job_name": name_job, "loader": loader, "operation": "sync",
            "limited": False, "incremental": True, "no_changes": True, **(warnings or {}), **_task_id_field(task),
        },
        scope={"kind": "source", "id": source_id},
    )
    return {"id": source_id, "name_job": name_job, "user": user, "limited": False, "incremental": True,
            "no_changes": True, **(warnings or {})}


def _discard_orphan_index(source_id: str) -> None:
    """Remove the index a sync wrote for a source deleted while it ran.

    The delete cleared the source's vectors before this sync added its own;
    a store that writes as it embeds is cleared by ``_skip_refused_sync``,
    while index files the sync saved again to storage (FAISS) are removed
    here. Best effort.
    """
    from docsgpt.vectorstore.vector_creator import VectorCreator

    store_class = VectorCreator.store_class(settings.VECTOR_STORE)
    if not store_class.builds_index_files():
        return
    try:
        store_class.delete_index_files(StorageCreator.get_storage(), source_id)
    except Exception as err:  # noqa: BLE001 - the sync's outcome is already decided
        logging.warning(f"Could not remove the index of deleted source {source_id}: {err}")


def _write_remote_document_changes(
    source_id: str, records: List[DocumentRecord], loaded_keys: Iterable[str], kept_paths: Iterable[str],
    *, require_parses: bool = False,
) -> None:
    """Record a remote sync's file-by-file changes in the catalog, after its chunk writes and deletes (D39).

    Rows are written for the documents whose chunks this sync stored or
    rewrote; every other row goes unless its document was loaded again
    (unchanged) or kept while its fetch failed, found by its ``path``, which
    is the tree path the sync keeps it under. A failure marks the source for
    a catalog repair (``request_catalog_repair``); ``CatalogRepairUnrecorded``
    when the mark fails too, so the sync stores no manifest or fingerprint.

    Args:
        source_id: The source.
        records: The documents whose chunks were stored or rewritten.
        loaded_keys: The key of every document this sync loaded.
        kept_paths: The tree paths of the files kept with their earlier chunks.
        require_parses: Retry before accepting fetch validators if a file's parse could not be recorded.
    """
    kept_paths = set(kept_paths)
    try:
        with db_session() as conn:
            repo = SourceDocumentsRepository(conn)
            kept_keys = {
                row["doc_key"] for row in repo.list_for_source(source_id) if row.get("path") in kept_paths
            } if kept_paths else set()
            repo.upsert(source_id, records)
            repo.prune(source_id, {*loaded_keys, *kept_keys, *(record.doc_key for record in records)})
    except Exception as e:
        # The chunks are stored and the manifest will say so: the stamp pass
        # rebuilds the rows from them, embedding nothing.
        logging.error(f"Error recording the document changes of source {source_id}: {e}", exc_info=True)
        request_catalog_repair(source_id)
        if require_parses and any(record.parse for record in records):
            # A stamp can recover chunk metadata, but not the file-level OCR result.
            raise


def _sync_remote_changes(
    task: Any,
    *,
    user: str,
    actor_id: Optional[str],
    name_job: str,
    loader: str,
    source_id: str,
    docs: List[Any],
    content_files: Dict[str, Dict[str, Any]],
    key: str,
    cfg: Any,
    tokens: int,
    directory_structure: Dict[str, Any],
    connection_id: Optional[str],
    remote_loader: Any,
    fetched_at: str,
    legacy_key: Optional[str] = None,
    content_hashes: Optional[Dict[str, str]] = None,
    not_modified: Iterable[str] = (),
    fingerprint: Optional[str] = None,
    ocr_state: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Sync a remote source by re-embedding only the files whose text changed.

    The loader has already read every file (a remote loader has no cheaper
    listing); this compares each file's chunks with the hashes the manifest
    (``sources.remote_files``) recorded when they were indexed (D21). Files
    whose text changed, or that were added, get their chunks replaced;
    removed files lose theirs; files whose stable metadata alone changed
    (a title, a link, an upstream date) have their chunks' metadata rewritten
    in place on a store with the ``metadata_rewrite`` capability, which embeds
    nothing (on another store only their rows and records take it, and their
    chunks when they are next embedded); the rest are left alone, a change of a volatile field (a
    score, a fetch time) included. So a sync of a large repository or site
    where a few pages changed embeds only those. The source's file tree is
    written from this read either way.

    A record from before D21 holds one hash of text and metadata together;
    its file's hashes are taken from the chunks the store holds (no
    embedding), as are those of a manifest hashed under another
    ``STABLE_METADATA_KEYS``.

    A file the load found unchanged upstream without fetching it
    (``not_modified``, D22) is kept as it is, with its record. The manifest
    keeps ``fingerprint`` when nothing failed, so the next sync of an
    unchanged source loads nothing.

    Returns:
        The sync's result, or ``None`` when there is no usable manifest (a
        first sync after this change, or new chunking settings) and the
        index must be rebuilt.
    """
    from docsgpt.vectorstore.base import legacy_path_key
    from docsgpt.vectorstore.vector_creator import VectorCreator

    with db_readonly() as conn:
        repo = SourcesRepository(conn)
        row = repo.get_any(source_id, user)
        if loader == "s3" and row is not None:
            stored_manifest = s3_sync.previous_manifest(conn, row, remote_loader)
        else:
            stored_manifest = repo.get_remote_files(source_id) if row is not None else None
    if row is None or not _can_edit_index_in_place(row):
        return None
    # A manifest under the legacy key is accepted; this sync stores it again under ``key``.
    manifest = incremental.load_manifest(stored_manifest, "content", (key, legacy_key) if legacy_key else key)
    if loader == "s3" and not docs and (
        manifest is None or s3_sync.missing_records(remote_loader, row.get("directory_structure"), manifest)
    ):
        manifest = s3_sync.deletions_only(stored_manifest, row.get("directory_structure"), remote_loader)
    if manifest is None or (
        loader == "s3" and s3_sync.missing_records(remote_loader, row.get("directory_structure"), manifest)
    ):
        return None

    def path_key(metadata: dict) -> str:
        return legacy_path_key(metadata) or ""

    store = None
    # Every chunk of the source by path, listed once for the hashes and the rewrites below.
    held: Optional[Dict[str, List[Any]]] = None
    rehash = incremental.rehash_paths(
        manifest, content_files,
        same_keys=incremental.manifest_meta_keys(stored_manifest) == incremental.stable_keys_tag(),
    )
    if rehash:
        store = VectorCreator.create_vectorstore(settings.VECTOR_STORE, source_id, settings.EMBEDDINGS_KEY)
        try:
            held = incremental.chunks_by_path(store, key=path_key)
        except Exception as err:  # noqa: BLE001 - those files are only re-embedded, as before
            logging.warning(f"Could not read the chunks of source {source_id} to hash them: {err}")
        else:
            manifest = incremental.rehashed(manifest, rehash, held)
    # Files the loader left out because OCR was refused for this load (an S3
    # scan with no text without it) are still there: their chunks, record and
    # tree entry stay as they are, and the next load with OCR reads them again.
    # So are files whose fetch failed (D1): only a sync that finds one gone
    # removes it.
    refused = getattr(remote_loader, "ocr_refused", None)
    refused = refused if isinstance(refused, dict) else {}
    skipped = s3_sync.skipped_revisions(remote_loader, stored_manifest) if loader == "s3" else {}
    retained = s3_sync.keeps_copy(skipped)
    if loader == "s3":
        manifest = s3_sync.without_failed_validators(manifest, remote_loader)
    unfetched = _fetch_failed_paths(remote_loader, manifest, row.get("directory_structure"))
    not_modified = {path for path in not_modified if path in manifest and path not in content_files}
    if not content_files and manifest and not not_modified:
        # A load of nothing is no proof every file is gone: those it gives no
        # reason to remove are kept as failed.
        unexplained = _kept_from_nothing(remote_loader, manifest, row.get("directory_structure"), unfetched)
        if unexplained:
            logging.warning(
                f"The {loader} load of source {source_id} returned nothing; "
                f"keeping {len(unexplained)} indexed file(s) it does not account for"
            )
        unfetched = {**unexplained, **unfetched}
    listing_cut = getattr(remote_loader, "listing_complete", None) is False
    if listing_cut:
        # An S3 listing whose last page says there is more: the files it did
        # not reach are kept as failed, not removed.
        gone = getattr(remote_loader, "gone", None) or set()
        unfetched = {
            **{
                path: "The listing was cut short" for path in manifest
                if path not in content_files and path not in refused and path not in not_modified and path not in gone
            },
            **unfetched,
        }
        for path in getattr(remote_loader, "skipped", None) or ():
            unfetched.pop(path, None)
    # A file whose fetch failed is kept with its record as it is, a pending one
    # (no hash: a sync died part way through it) included, so a later sync
    # that reads it redoes it.
    kept = {
        path: record for path, record in manifest.items()
        if path not in content_files
        and (
            (path in refused and (record.get("text_sha") or record.get("sha256")))
            or path in unfetched or path in not_modified or path in retained
        )
    }
    fetch_failed = {path: unfetched[path] for path in kept if path in unfetched}
    language_issues = _reader_language_warnings(remote_loader)
    language_warning = summarize_warnings(language_issues)
    if loader == "s3" and kept:
        # A partial read never receives fetch validators. Most unchanged
        # objects have them and need no catalog lookup on an incremental sync.
        unverified = {path for path, record in kept.items() if not record.get("fetch")}
        if unverified:
            with db_readonly() as conn:
                language_warning = s3_sync.language_warning(
                    language_issues, s3_sync.retained_parses(conn, source_id, unverified),
                )
    plan = incremental.plan_content_sync(
        manifest,
        {
            **content_files,
            # Only those with a hash: one without counts as changed, and has no content to write.
            **{path: record for path, record in kept.items() if record.get("text_sha")},
        },
    )
    plan.removed = [path for path in plan.removed if path not in kept]
    manual_tokens = _manual_tokens(row.get("metadata"))
    linear_ids = None
    linear_manual = []
    if loader == "linear" and not docs and not kept and getattr(remote_loader, "listing_complete", None) is True:
        try:
            store = VectorCreator.create_vectorstore(settings.VECTOR_STORE, source_id, settings.EMBEDDINGS_KEY)
        except Exception:
            if not VectorCreator.store_class(settings.VECTOR_STORE).builds_index_files():
                raise
            # A missing pair of files or a width change requires fresh files.
            # The rebuild reads the old text separately before replacing it.
            return None
        linear_ids, linear_manual = _linear_index_chunks(store, row, manifest)
        plan.removed = sorted(set(plan.removed) | linear_ids.keys())
        manual_tokens = sum(count_tokens_windowed(_carried_chunk(chunk)["text"]) for chunk in linear_manual)
    if loader == "s3" and (retained & kept.keys() or listing_cut and kept):
        # A strict read before any write. Count the live text even when the manifest is old.
        if store is None:
            store = VectorCreator.create_vectorstore(settings.VECTOR_STORE, source_id, settings.EMBEDDINGS_KEY)
        held, manual = incremental.carried_chunks(store, manifest, key=path_key)
        manual_tokens = sum(count_tokens_windowed(_carried_chunk(chunk)["text"]) for chunk in manual)
        verified = s3_sync.verify_preserved(kept, held, stored_manifest, row.get("directory_structure"))
        kept = {path: {**record, "tokens": verified[path]} for path, record in kept.items()}
    updates: Dict[str, dict] = {}
    if plan.metadata_changed and not _stamp_rewrites_in_place():
        # A store without ``metadata_rewrite`` would embed every chunk of these
        # files again, one request each: the catalog and the manifest take the
        # change, the chunks when the file's text next changes or the source is rebuilt.
        logging.info(
            f"Source {source_id}: {len(plan.metadata_changed)} file(s) changed only their metadata; "
            "their chunks keep theirs until they are embedded again"
        )
    elif plan.metadata_changed:
        if store is None:
            store = VectorCreator.create_vectorstore(settings.VECTOR_STORE, source_id, settings.EMBEDDINGS_KEY)
        if held is None:
            held = incremental.chunks_by_path(store, key=path_key)
        updates, unmatched = incremental.metadata_updates(
            held,
            {
                path: [(doc.page_content, dict(doc.metadata)) for doc in content_files[path]["docs"]]
                for path in plan.metadata_changed
            },
            source_id=source_id,
        )
        # Not held one chunk per new chunk: re-embedded instead.
        plan.metadata_changed = [path for path in plan.metadata_changed if path not in unmatched]
        plan.changed += sorted(unmatched)
    now = datetime.datetime.now(datetime.timezone.utc)
    new_manifest = incremental.build_manifest(
        "content", key, {**_content_manifest(content_files), **kept}, skipped=skipped,
        fingerprint=(
            fingerprint if not fetch_failed and not refused and not _failed_any(remote_loader) and not listing_cut
            else None
        ),
    )
    if loader == "s3":
        s3_sync.record_unread_languages(new_manifest, remote_loader)
    if kept:
        # Their chunks are still indexed: the source's total counts them as recorded.
        tokens += sum(int(record.get("tokens") or 0) for record in kept.values())
        old_tree = incremental.structure_files(row.get("directory_structure"))
        directory_structure = incremental.structure_from_files({
            **incremental.structure_files(directory_structure),
            **{path: old_tree[path] for path in kept if path in old_tree},
        })
    fields = {
        "directory_structure": directory_structure, "tokens": tokens + manual_tokens, "date": now,
    }
    if loader == "s3" and kept:
        check_token_count(fields["tokens"], token_limit_for(user))
    deleted = added = 0
    if plan.reembeds:
        # Before the index changes: the files about to change lose their
        # hash, so a sync that dies part way redoes them.
        pending = {path: dict(record) for path, record in manifest.items()}
        # Added paths too: if this sync dies after writing their chunks and the
        # file is gone by the next one, that one still finds and removes them.
        for path in [*plan.changed, *plan.removed, *plan.added]:
            pending[path] = incremental.pending_content_record(pending.get(path))
        pending_manifest = incremental.build_manifest("content", key, pending, skipped=skipped)
        if loader == "s3" and stored_manifest.get("unread_ocr_languages"):
            pending_manifest["unread_ocr_languages"] = stored_manifest["unread_ocr_languages"]
        if not _save_source_sync_state(source_id, remote_files=pending_manifest):
            return _skip_refused_sync(task, user, source_id, name_job, loader, "gone", actor_id)
        task.update_state(state="PROGRESS", meta={"current": 60, "status": "Storing changed documents"})
        if store is None:
            store = VectorCreator.create_vectorstore(settings.VECTOR_STORE, source_id, settings.EMBEDDINGS_KEY)
        touched = {*plan.added, *plan.changed, *plan.removed}
        ids = linear_ids if linear_ids is not None else incremental.chunk_ids_by_path(store, touched, key=path_key)
        deleted, undeleted = incremental.delete_chunk_ids(store, ids, key=path_key)
        if undeleted:
            raise RuntimeError(f"Could not delete the old chunks of {len(undeleted)} file(s); the sync will redo them")
        if linear_ids is not None:
            _verify_linear_deletion(source_id, linear_manual)
        added = incremental.add_chunks(
            store,
            source_id=source_id,
            key=path_key,
            chunks=[
                (doc.page_content, dict(doc.metadata))
                for path in [*plan.added, *plan.changed]
                for doc in content_files[path]["docs"]
                if str(doc.page_content or "").strip()
            ],
        )
    # A file whose stable metadata alone changed: its chunks' metadata is
    # rewritten in place. A rewrite that fails leaves the manifest's old
    # ``meta_sha``, so the next sync tries again.
    incremental.rewrite_chunks_metadata(store, updates)
    refresh = list(plan.metadata_changed)
    if loader == "s3":
        # An OCR repair can return exactly the same text and stable metadata.
        # Refresh the parse of files actually read, without touching their vectors.
        written = {*plan.added, *plan.changed, *plan.metadata_changed}
        refresh.extend(
            path for path, group in content_files.items()
            if path not in written and any(getattr(doc, "parse", None) is not None for doc in group["docs"])
        )
    if not plan.empty or refresh:
        # The catalog, after the chunks: rows for the files stored or rewritten
        # (an existing source's files gain theirs here, as a metadata change).
        # A rewritten file's text was not indexed again: its row keeps its
        # ``indexed_at`` (none for a row it gains) and takes the text's hash.
        def _records(paths: List[str]) -> List[DocumentRecord]:
            return records_from_chunks(
                [doc for path in paths for doc in content_files.get(path, {}).get("docs", [])],
                content_hashes,
                fetched_at=datetime.datetime.fromisoformat(fetched_at),
            )

        refreshed = [dataclasses.replace(record, indexed=False) for record in _records(refresh)]
        if plan.empty:
            # Only file-level parses changed. Nothing to prune, and the chunks
            # cannot restore a lost parse. Retry on error before saving validators.
            with db_session() as conn:
                SourceDocumentsRepository(conn).upsert(source_id, refreshed)
        else:
            _write_remote_document_changes(
                source_id,
                [*refreshed, *_records([*plan.added, *plan.changed])],
                {doc.metadata.get("doc_key") for doc in docs if isinstance(getattr(doc, "metadata", None), dict)},
                kept,
                require_parses=loader == "s3" and bool(
                    language_warning or _json_object(row.get("metadata")).get("ocr_language_warning")
                ),
            )
            fields.update(store_totals(store))
    if plan.empty and (row.get("chunk_count") is None or row.get("byte_size") is None):
        # Nothing changed, but the totals were never counted (or were lost): count them now.
        try:
            store = VectorCreator.create_vectorstore(settings.VECTOR_STORE, source_id, settings.EMBEDDINGS_KEY)
            fields.update(store_totals(store))
        except Exception as err:  # noqa: BLE001 - the counts are a convenience; nothing else changes
            logging.warning(f"Could not count the chunks of source {source_id}: {err}")
    if not _save_source_sync_state(source_id, remote_files=new_manifest, fields=fields, published=not plan.empty):
        if not plan.empty:
            _discard_orphan_index(source_id)
        return _skip_refused_sync(task, user, source_id, name_job, loader, "gone", actor_id)
    if linear_manual and not _json_object(row.get("metadata")).get("manual_chunks"):
        _write_manual_mark(source_id, _Carried(row=row, manual=[_carried_chunk(chunk) for chunk in linear_manual]))
    _record_fetch_failures(row, fetch_failed)
    # Clients refetch the source as soon as the completion event arrives.
    _save_ocr_skipped(source_id, user, ocr_state, actor_id, language_warning=language_warning)
    if connection_id:
        _link_source_to_connection(source_id, str(connection_id))
    website_fields = {}
    if loader == "website":
        website_fields = _record_website_report(
            source_id, user, getattr(remote_loader, "report", None) or {}, fetched_at,
        )
    coverage = _remote_coverage(remote_loader)
    counts = {
        "files_added": len(plan.added),
        "files_changed": len(plan.changed),
        "files_removed": len(plan.removed),
        "chunks_added": added,
        "chunks_deleted": deleted,
        # Only their metadata changed: rewritten in place.
        **({"files_metadata_updated": len(plan.metadata_changed)} if plan.metadata_changed else {}),
        # Kept with their earlier chunks: their fetch failed (D1).
        **({"files_failed": len(fetch_failed)} if fetch_failed else {}),
        **s3_sync.report(skipped, kept),
        **_ocr_language_fields(language_warning),
    }
    logging.info(
        f"Synced {loader} source {source_id} incrementally: "
        + " ".join(f"{k}={v}" for k, v in counts.items()) + f" unchanged={plan.unchanged}"
    )
    task.update_state(state="PROGRESS", meta={"current": 100})
    _publish_source_event(
        user, actor_id,
        "source.ingest.completed",
        {
            "source_id": source_id,
            "job_name": name_job,
            "loader": loader,
            "operation": "sync",
            "tokens": tokens,
            **coverage,
            "incremental": True,
            **({"no_changes": True} if plan.empty and not coverage.get("partial") else {}),
            **counts,
            **website_fields,
            **_task_id_field(task),
        },
        scope={"kind": "source", "id": source_id},
    )
    if not plan.empty:
        _maybe_enqueue_graph_sync(cfg, source_id, user, getattr(task.request, "id", None), actor_id)
    return {"id": source_id, "name_job": name_job, "user": user, "incremental": True, **coverage, **counts}


def _record_website_report(source_id: str, user: str, report: dict, fetched_at: str) -> dict:
    """Keep a Website ingest's report on the source and summarise it for the event.

    The source's Settings show it (pages per site, whether the page limit cut a
    site short); the completed event carries the summary so the notice can
    say a limit was reached.

    Args:
        source_id: The source's id.
        user: The owner.
        report: ``WebsiteLoader.report``.
        fetched_at: When the pages were fetched (ISO 8601).

    Returns:
        ``{"pages": int, "page_limit_reached": bool}`` for the event.
    """
    sites = report.get("sites") or []
    summary = {
        "pages": int(report.get("pages") or 0),
        # The top-level flag covers page entries the page cap left out, where no site reached its own limit.
        "page_limit_reached": bool(report.get("limit_reached")) or any(site.get("limit_reached") for site in sites),
    }
    try:
        with db_session() as conn:
            SourcesRepository(conn).set_metadata_key(
                source_id, user, "website", {"pages": summary["pages"], "sites": sites, "fetched_at": fetched_at},
            )
    except Exception as err:  # noqa: BLE001 - the ingest itself succeeded
        logging.warning(f"Could not store the website report for {source_id}: {err}")
    return summary


def _is_wiki_config(config: Any) -> bool:
    """Whether a source's ``config`` (a JSONB object, so a dict) marks it as a wiki."""
    return isinstance(config, dict) and config.get("kind") == "wiki"


# Why a sync was skipped, as its failed event says it.
_SYNC_SKIP_MESSAGES = {
    "busy": "Another change to this source is still running; try again when it finishes",
    "wiki": "This source is a wiki now; it no longer syncs",
    "gone": "This source was deleted",
    "vector_store_mismatch": "Vector store changed. Open source settings and confirm a chunking change to rebuild.",
    "vector_store_unchecked": source_store.UNCHECKED_MESSAGE,
}

# A sync whose row couldn't be read doesn't run: the queued snapshot has no
# config (it would re-chunk on the defaults) and can't tell a wiki.
_SYNC_UNREADABLE = "Couldn't read this source to sync it; try again"


def _publish_sync_not_run(
    task: Any, user: str, doc_id: Optional[str], name_job: str, loader: str, error: str,
    reason: Optional[str] = None, actor_id: Optional[str] = None,
) -> None:
    """Close a sync that never ran, or never stored, with the ``source.ingest.failed`` event the UI waits for.

    Args:
        task: The bound Celery task, for its id.
        user: The source's owner.
        doc_id: The source.
        name_job: Its name.
        loader: Its loader.
        error: The message shown.
        reason: For a skip: ``busy``, ``wiki`` or ``gone``.
        actor_id: The user who asked for the sync, if not the owner; told too.
    """
    source_id = str(doc_id)
    payload = {
        "source_id": source_id,
        "job_name": name_job,
        "loader": loader,
        "operation": "sync",
        "error": error,
        **({"reason": reason} if reason else {}),
        **_task_id_field(task),
    }
    _publish_source_event(
        user, actor_id, "source.ingest.failed", payload, scope={"kind": "source", "id": source_id},
    )


def _skip_refused_sync(
    task: Any, user: str, source_id: str, name: str, loader: str, reason: str, actor_id: Optional[str],
) -> Dict[str, Any]:
    """End a sync whose upload the API refused: the source was deleted, or became a wiki, while it ran.

    Nothing was stored, so the sync neither completes nor builds a graph; a
    deleted source's vectors are dropped (``_drop_refused_sync_vectors``).

    Args:
        task: The bound Celery task.
        user: The source's owner.
        source_id: The source.
        name: Its name.
        loader: Its loader.
        reason: The API's refusal (``gone`` or ``wiki``).
        actor_id: The user who asked for the sync, if not the owner.

    Returns:
        ``{"id", "status": "skipped", "reason"}``.
    """
    logging.info(f"The API refused the sync of source {source_id}: {reason}")
    _drop_refused_sync_vectors(reason, source_id)
    _publish_sync_not_run(
        task, user, source_id, name, loader, _SYNC_SKIP_MESSAGES.get(reason, _SYNC_SKIP_MESSAGES["gone"]), reason,
        actor_id=actor_id,
    )
    return {"id": source_id, "status": "skipped", "reason": reason}


def _celery_task_id(task: Any) -> Optional[str]:
    """The running Celery task's id, or ``None`` when there is none to go by (a direct call, a test double)."""
    task_id = getattr(getattr(task, "request", None), "id", None)
    return task_id if isinstance(task_id, str) and task_id else None


def _ignore_redelivered_sync(doc_id: str, task_id: str, why: str) -> None:
    """End a redelivered copy of a sync without running it, and without recording a result.

    Celery redelivers a task that outlives the broker's visibility timeout
    under the same task id; the copy's result would overwrite the one the
    first delivery records under that id, so it raises ``Ignore``, like
    ``with_idempotency`` does for a deferred copy, and tells nobody.

    Raises:
        Ignore: Always.
    """
    from celery.exceptions import Ignore

    logging.info("Not running sync of source %s again: task %s %s", doc_id, task_id, why)
    raise Ignore()


def _sync_ocr_allowed(owner: str, source_id: str, config: Any = None) -> bool:
    """Whether OCR may run for a source's sync now: not turned off for it, and one limit check passes (no request)."""
    if _ocr_off(config):
        return False
    return _ocr_refused_now(owner, _ocr_run(owner, None, source_id)) is None


def _sync_pause_holds(row: Mapping[str, Any], metadata: Any) -> bool:
    """Whether a source's scheduled sync stays paused for its failures (``sync_health``).

    A pause that no longer holds (the selection changed, the cap it was over
    went up, OCR may run again) is lifted here, with the count of failures,
    and the sync goes ahead. A pause for repeated failures that has waited
    out its backoff is lifted for one try, its failures kept. A pause for
    want of a payer is not this function's: it answers False.

    Args:
        row: The source row (``id``, ``user_id``, ``remote_data``).
        metadata: Its parsed ``metadata``.

    Returns:
        True to skip this sync.
    """
    pause = metadata.get(sync_health.PAUSED_KEY) if isinstance(metadata, dict) else None
    if not sync_health.is_failure_pause(pause):
        return False
    owner, source_id = row.get("user_id"), str(row.get("id"))
    try:
        lifted = sync_health.pause_lifted(
            pause,
            remote_data=row.get("remote_data"),
            token_limit=int(token_limit_for(owner) or 0),
            file_limit=int(settings.INGEST_MAX_FILES or 0),
            ocr_allowed=lambda: _sync_ocr_allowed(owner, source_id, row.get("config")),
        )
        if lifted:
            with db_session() as conn:
                if pause["reason"] == sync_health.REPEATED_FAILURES and not sync_health.selection_changed(
                    pause, row.get("remote_data"),
                ):
                    # Its wait is over: one sync is tried, and a failure pauses it again for longer.
                    sync_health.lift_for_retry(conn, source_id, owner)
                else:
                    # What stopped it changed (a re-picked selection included): a fresh start.
                    sync_health.clear_failure_pause(conn, source_id, owner)
            logging.info("Resuming the sync of source %s: its pause (%s) no longer holds", source_id, pause["reason"])
        return not lifted
    except Exception:  # noqa: BLE001 - one source must not stop the tick; a pause that can't be checked stays
        logging.exception("Could not check the sync pause of source %s", source_id)
        return True


def _record_sync_failure(
    task: Any, row: Mapping[str, Any], owner: str, error: BaseException, actor_id: Optional[str], *, final: bool,
    manual: bool = False,
) -> None:
    """Count a failed sync on its source, and pause its schedule when it is not worth running again.

    Counted once per sync, on the attempt Celery will not retry. A failure
    that would repeat (a size cap, nothing but scans refused OCR) pauses at
    once; others after ``SYNC_PAUSE_AFTER_FAILURES`` in a row. A connection
    that needs signing in again is not counted: its own pause covers it.
    Never raises.

    The owner is told when the source pauses, once: not when a retry after a
    pause for repeated failures fails and the pause is renewed, and not when
    the only person the notice would reach is the one who asked for this
    sync, who has its failure on screen already.

    Args:
        task: The bound Celery task.
        row: The source row the sync ran on.
        owner: The source's owner.
        error: What the sync raised.
        actor_id: The person who started the sync, if any.
        final: The failure is final whatever the task's retry settings (a
            sync that reports its error instead of raising it).
        manual: A person asked for this sync and is waiting on it (not a schedule).
    """
    from docsgpt.connectors.service import ConnectionUnavailable

    if isinstance(error, (ConnectorAuthError, ConnectionUnavailable)):
        return
    notice: Optional[sync_health.SourceNotice] = None
    source_id = str(row.get("id"))
    try:
        if not final and not _is_final_attempt(task, error):
            return
        failure = sync_health.classify(error)
        with db_session() as conn:
            repo = SourcesRepository(conn)
            current = repo.get_for_update(source_id, owner)
            if current is None:
                return
            metadata = _json_object(current.get("metadata"))
            failures = sync_health.failures_after(metadata.get(sync_health.FAILURES_KEY), failure)
            repo.set_metadata_key(source_id, owner, sync_health.FAILURES_KEY, failures)
            stored = metadata.get(sync_health.PAUSED_KEY)
            if stored is not None:
                # Paused already (a sync queued before the pause, or one for want of a payer).
                return
            pause = sync_health.pause_after(
                failure, failures, threshold=int(settings.SYNC_PAUSE_AFTER_FAILURES or 0),
                remote_data=current.get("remote_data"),
            )
            if pause is None:
                return
            repo.set_metadata_key(source_id, owner, sync_health.PAUSED_KEY, pause)
            if not pause.get("renewed"):
                notice = sync_health.SourceNotice(
                    kind=sync_health.NOTICE_PAUSED, source_id=source_id, owner=owner,
                    name=str(current.get("name") or ""), detail=dict(pause),
                    body=sync_health.pause_text(
                        pause, retry_at=sync_health.retry_at(pause, source_id, current.get("sync_frequency")),
                    ),
                    actor_id=actor_id,
                )
        logging.warning("Paused the sync of source %s: %s", source_id, pause["reason"])
        if notice is not None and manual:
            # Whoever pressed Sync now sees it fail: a notice to them alone says nothing new.
            starter = _person(actor_id) or (None if is_principal_id(owner) else owner)
            if starter and sync_health.notice_recipients(owner, actor_id, notice.kind) == [starter]:
                notice = None
    except Exception:  # noqa: BLE001 - the sync's own error is what matters
        logging.exception("Could not record the failed sync of source %s", source_id)
        # The pause was not stored: no notice of one.
        notice = None
    if notice is not None:
        sync_health.send_notice(notice)


def _record_sync_success(row: Mapping[str, Any], owner: str, result: Any) -> None:
    """Forget a source's failures, and lift a pause for them, once a sync of it ran through.

    A sync that was skipped or could not start (``status`` ``skipped`` or
    ``error``) proves nothing and changes nothing. Costs a write only for a
    source that has failures or a failure pause recorded. Never raises.

    Args:
        row: The source row the sync ran on (its ``metadata`` as read under the lock).
        owner: The source's owner.
        result: What the sync returned.
    """
    if isinstance(result, dict) and result.get("status") in ("skipped", "error"):
        return
    metadata = _json_object(row.get("metadata"))
    if sync_health.FAILURES_KEY not in metadata and not sync_health.is_failure_pause(
        metadata.get(sync_health.PAUSED_KEY)
    ):
        return
    try:
        with db_session() as conn:
            sync_health.clear_failure_pause(conn, str(row.get("id")), owner)
    except Exception:  # noqa: BLE001 - the next success clears it
        logging.exception("Could not clear the failures of source %s", row.get("id"))


def _run_locked_sync(
    task: Any, user: str, doc_id: str, name: str, loader: str, run: Callable[[Dict[str, Any]], Dict[str, Any]],
    *, lock_wait_seconds: float = WORKER_WAIT_SECONDS, notify_skip: bool = True, actor_id: Optional[str] = None,
    failures_final: bool = False, store_rebuild: dict | None = None,
) -> Dict[str, Any]:
    """Run a sync on its source's row, read holding the source's index lock.

    The lock makes a sync take turns with a Website page change, a wiki
    conversion or another sync on the source: each rewrites the index, and a
    FAISS index is saved whole. While the sync runs, document filters read
    chunk metadata rather than the catalog (``begin_catalog_write``); one
    that raises leaves them so until the stamp pass repairs the rows. A source busy past the wait, deleted or made a
    wiki meanwhile is skipped; one whose row can't be read doesn't run.

    A redelivered copy of a sync (the same Celery task id) never runs it
    twice: while the first delivery still runs, the copy finds its own id on
    the lock and stops as soon as it sees the lock renewed; once the first
    delivery finished (``record_job_finished``), the copy stops before taking
    the lock, or right after. Either way it raises ``celery.exceptions.Ignore``
    and publishes nothing. A different sync of the same source (a manual
    "Sync now" while a scheduled one runs) still waits its turn, up to
    ``lock_wait_seconds``, and then runs.

    Args:
        task: The bound Celery task.
        user: The source's owner.
        doc_id: The source.
        name: Its name when queued, for a skip's event.
        loader: Its loader when queued, for a skip's event.
        run: The sync, given the row.
        lock_wait_seconds: How long to wait for another job on the source.
        notify_skip: Publish a ``source.ingest.failed`` event (with ``reason``)
            for a skip. Off for scheduled syncs: nobody waits on them.
        actor_id: The user who asked for the sync, if not the owner; told too.
        failures_final: A failure of ``run`` is the sync's last word (its
            caller reports the error instead of letting Celery retry), so it
            is counted on the source whatever the task's retry settings.

    The sync's outcome is recorded on the source: a failure is counted and
    may pause its schedule (:func:`_record_sync_failure`), a sync that ran
    through clears the count and any pause for failures.

    Returns:
        What ``run`` returned, ``{"status": "skipped", "reason": "busy" | "gone" | "wiki"}``,
        or ``{"status": "error", "error": ...}`` when the row couldn't be read.

    Raises:
        Ignore: This is a redelivered copy of a sync that is running or ran.
    """

    def _skipped(reason: str) -> Dict[str, Any]:
        logging.info("Skipping sync of source %s: %s", doc_id, reason)
        if notify_skip:
            _publish_sync_not_run(task, user, doc_id, name, loader, _SYNC_SKIP_MESSAGES[reason], reason, actor_id)
        return {"status": "skipped", "reason": reason}

    task_id = _celery_task_id(task)
    if task_id and job_finished(task_id):
        _ignore_redelivered_sync(str(doc_id), task_id, "already ran it")
    try:
        with source_index_lock(str(doc_id), wait_seconds=lock_wait_seconds, holder=task_id):
            if task_id and job_finished(task_id):
                # Its first delivery finished while this copy waited for the lock.
                _ignore_redelivered_sync(str(doc_id), task_id, "already ran it")
            try:
                with db_readonly() as conn:
                    row = SourcesRepository(conn).get_any(str(doc_id), user)
            except Exception as e:  # noqa: BLE001 - the sync doesn't run on the queued snapshot
                logging.warning(f"Could not read source {doc_id} for its sync; not running it: {e}")
                _publish_sync_not_run(task, user, doc_id, name, loader, _SYNC_UNREADABLE, actor_id=actor_id)
                return {"status": "error", "error": _SYNC_UNREADABLE}
            if row is None:
                return _skipped("gone")
            if _is_wiki_config(row.get("config")):
                # A sync would replace a wiki's pages with the remote content.
                return _skipped("wiki")
            if not source_store.can_write(row, store_rebuild):
                return _skipped(source_store.refusal_reason(row))
            try:
                # Filters leave the catalog alone until the sync ends cleanly: one that raises keeps the mark.
                begin_catalog_write(str(doc_id))
                result = run(row)
            except Exception as error:
                from celery.exceptions import Ignore

                if isinstance(error, LinearSyncError):
                    # The listing failed before any catalog or vector write.
                    end_catalog_write(str(doc_id))
                if not isinstance(error, Ignore):
                    # ``notify_skip`` is off only for a scheduled sync: with it on, a person is waiting.
                    _record_sync_failure(
                        task, row, user, error, actor_id, final=failures_final, manual=notify_skip,
                    )
                raise
            end_catalog_write(str(doc_id))
            _record_sync_success(row, user, result)
            record_job_finished(task_id)
            return result
    except SameJobRunning:
        _ignore_redelivered_sync(str(doc_id), str(task_id), "is still running it")
    except SourceBusy:
        return _skipped("busy")


def sync(
    self: Any,
    source_data: Any,
    name_job: str,
    user: str,
    loader: str,
    sync_frequency: str,
    retriever: str = "classic",
    doc_id: Optional[str] = None,
    directory: str = "temp",
    connection_id: Optional[str] = None,
    lock_wait_seconds: float = WORKER_WAIT_SECONDS,
    notify_skip: bool = True,
    actor_id: Optional[str] = None,
    store_rebuild: dict | None = None,
) -> Dict[str, Any]:
    """Re-read a remote source and rebuild its index, holding its index lock (``_run_locked_sync``).

    The sync crawls the row as it is under the lock (its loader, remote data,
    schedule and chunking settings), not the arguments it was queued with.

    Args:
        self: Celery task instance.
        source_data: The loader input the sync was queued with (the row's wins).
        name_job: The source's name when queued.
        user: Its owner.
        loader: The remote loader when queued.
        sync_frequency: Its schedule when queued.
        retriever: Unused (a source has none); ``sync_source`` passes it on.
        doc_id: The source.
        directory: Scratch directory for the build.
        connection_id: The connection the loader reads through, if any.
        lock_wait_seconds: How long to wait for another job on the source.
        notify_skip: Publish a ``source.ingest.failed`` event (with ``reason``)
            when the sync is skipped. Off for scheduled syncs: nobody waits on them.
        actor_id: The user who asked for the sync (a team editor), who gets its
            ``source.ingest.*`` events too; ``None`` for the owner.

    Returns:
        ``{"status": "success"}``, ``{"status": "skipped", "reason": "wiki" | "busy" | "gone"}``
        or ``{"status": "error", "error": ...}``. Linear reports ``limited`` and a
        ``partial`` status with ``files_failed`` when a selected item could not be read in full.
    """

    def _run(row: Dict[str, Any]) -> Dict[str, Any]:
        row_loader = row.get("type") or loader
        row_name = row.get("name") or name_job
        row_data = normalize_remote_data(row_loader, row.get("remote_data"))
        if not row_data:
            error = "This source has nothing left to sync"
            _publish_sync_not_run(self, user, doc_id, row_name, row_loader, error, actor_id=actor_id)
            return {"status": "error", "error": error}
        result = remote_worker(
            self,
            row_data,
            row_name,
            user,
            row_loader,
            directory,
            retriever,
            row.get("sync_frequency") or sync_frequency,
            "sync",
            doc_id,
            # Re-chunk with the source's own settings, not the defaults.
            config=row.get("config") or None,
            connection_id=str(row["connection_id"]) if row.get("connection_id") else connection_id,
            actor_id=actor_id,
            **({"store_rebuild": store_rebuild} if store_rebuild else {}),
        )
        if isinstance(result, dict) and result.get("status") == "skipped":
            # The API refused the upload; remote_worker has said why.
            return {"status": "skipped", "reason": result.get("reason")}
        if row_loader == "linear" and isinstance(result, dict):
            return {
                "status": "partial" if result.get("partial") else "success",
                **{key: result[key] for key in ("limited", "partial", "files_failed") if key in result},
            }
        return {"status": "success"}

    from celery.exceptions import Ignore

    try:
        return _run_locked_sync(
            self, user, doc_id, name_job, loader, _run,
            lock_wait_seconds=lock_wait_seconds, notify_skip=notify_skip, actor_id=actor_id,
            # The error is returned below, not raised: Celery never retries this sync.
            failures_final=True, store_rebuild=store_rebuild,
        )
    except Ignore:
        # A redelivered copy of this sync: it records no result of its own.
        raise
    except LinearSyncError as e:
        return {"status": "error", "reason": e.reason, "error": str(e)}
    except OcrLanguageError as e:
        return {"status": "error", "error": str(e), **_source_failure_fields(e)}
    except Exception as e:
        logging.error(f"Error during sync: {e}", exc_info=True)
        return {"status": "error", "error": str(e)}


# Remote loaders that can only read with a connection (no public fallback).
_CONNECTION_ONLY_LOADERS = frozenset({"linear"})


def _scheduled_sync_key(doc_id: str, slot: datetime.datetime) -> str:
    """The idempotency key of a source's scheduled sync for one of its slots.

    The same for every tick that finds the source due for that slot, so a
    tick delivered again, or one that runs beside another, maps the source
    to the key it was already queued under.
    """
    return f"scheduled-sync:{doc_id}:{int(slot.timestamp())}"


def _dispatch_scheduled_sync(key: str, **sync_kwargs: Any) -> str:
    """Queue one scheduled ``sync_source`` on the ingest queue, once per ``key``.

    A source busy with another change is skipped without a notice
    (``lock_wait_seconds=0``) and left to the next schedule.

    Returns:
        ``"dispatched"``; ``"already_queued"`` when ``key`` was already
        claimed; or ``"failed"`` when the task could not be queued, whose
        claim is then dropped so the same tick can queue it again.
    """
    from docsgpt.api.user.tasks import sync_source
    from docsgpt.storage.db.repositories.idempotency import IdempotencyRepository

    task_id = str(uuid.uuid4())
    try:
        with db_session() as conn:
            claimed = IdempotencyRepository(conn).claim_task(key=key, task_name="sync_source", task_id=task_id)
        if claimed is None:
            logging.info("Scheduled sync %s is already queued; not queuing it again", key)
            return "already_queued"
    except Exception:  # noqa: BLE001 - the task's own lease still keeps one run per key
        logging.exception("Could not claim scheduled sync %s; queuing it anyway", key)
    try:
        sync_source.apply_async(
            kwargs={**sync_kwargs, "idempotency_key": key, "lock_wait_seconds": 0, "notify_skip": False},
            task_id=task_id,
        )
    except Exception:  # noqa: BLE001 - one source the broker refused must not stop the rest
        logging.exception("Could not queue scheduled sync %s", key)
        _release_scheduled_sync_claim(key, task_id)
        return "failed"
    return "dispatched"


def _release_scheduled_sync_claim(key: str, task_id: str) -> None:
    """Best-effort delete of a scheduled sync's pending claim that never got queued."""
    from sqlalchemy import text as sql_text

    try:
        with db_session() as conn:
            conn.execute(
                sql_text(
                    "DELETE FROM task_dedup WHERE idempotency_key = :key "
                    "AND task_id = :task_id AND status = 'pending'"
                ),
                {"key": key, "task_id": task_id},
            )
    except Exception:  # noqa: BLE001 - the row expires with the TTL
        logging.exception("Could not release the claim of scheduled sync %s", key)


#: ``sources.metadata`` key of a team source's scheduled sync paused for want of a payer (step 3 shows it).
SYNC_PAUSED_KEY = "sync_paused"
SYNC_NO_PAYER = "sync_no_payer"


def _scheduled_sync_payer(doc: Dict[str, Any], metadata: Any, checks: Optional[Any] = None) -> Optional[str]:
    """Who a team source's scheduled sync bills, flagging the source when nobody can.

    The person who added the source pays while they are still an Editor or
    above in the team. Otherwise the sync is skipped and the source carries
    ``metadata.sync_paused = {"reason": "sync_no_payer", "since"}``, written
    once and cleared when someone can pay again.

    Args:
        doc: The source row (``id``, ``user_id``, ``created_by``).
        metadata: Its parsed ``metadata``.
        checks: The pass's ``PayerChecks``, so each person's role is read once.

    Returns:
        The payer, or ``None`` to skip the sync.
    """
    owner = doc.get("user_id")
    source_id = str(doc.get("id"))
    # Its own flag only: a pause for failures (``sync_health``) shares the key.
    flagged = (
        isinstance(metadata, dict) and isinstance(metadata.get(SYNC_PAUSED_KEY), dict)
        and metadata[SYNC_PAUSED_KEY].get("reason") == SYNC_NO_PAYER
    )
    with db_session() as conn:
        payer = _team_payer(conn, owner, doc.get("created_by"), checks=checks)
        repo = SourcesRepository(conn)
        if payer is None and not flagged:
            repo.set_metadata_key(
                source_id, owner, SYNC_PAUSED_KEY,
                {"reason": SYNC_NO_PAYER, "since": datetime.datetime.now(datetime.timezone.utc).isoformat()},
            )
        elif payer is not None and flagged:
            repo.remove_metadata_key(source_id, owner, SYNC_PAUSED_KEY)
    return payer


def _connection_sync_actor(
    doc: Dict[str, Any], checks: Any, connections: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, Optional[str]]:
    """Whether a team's source syncs through the team's connection, and who its scheduled sync bills.

    Never raises: a failed lookup reads as nobody to bill, so the source waits
    for the next schedule instead of stopping the tick.

    Args:
        doc: The source row (``id``, ``user_id``, ``connection_id``).
        checks: The tick's ``PayerChecks``.
        connections: The tick's connection rows by id (``_team_connection``).

    Returns:
        ``(False, None)`` when it reads through no connection of its team (the
        source's own payer rule applies); ``(True, person)`` when the person who
        connected the account pays; ``(True, None)`` while nobody can.
    """
    try:
        with db_readonly() as conn:
            connection = _team_connection(conn, doc.get("user_id"), doc.get("connection_id"), rows=connections)
            if connection is None:
                return False, None
            return True, _scheduled_connection_payer(conn, connection, checks=checks)
    except Exception:  # noqa: BLE001 - one source must not stop the tick
        logging.exception("Could not find who pays for the sync of source %s", doc.get("id"))
        return True, None


@dataclass(frozen=True)
class _DueSync:
    """A source whose scheduled sync is due.

    Attributes:
        source_id: The source.
        frequency: Its ``sync_frequency`` when it was found due.
        due_at: When it came due (``sync_schedule.next_due``).
        scheduled: Its stored ``metadata.sync_scheduled_at`` as read, for the claim.
    """

    source_id: str
    frequency: str
    due_at: datetime.datetime
    scheduled: Optional[str]


#: Full rows read at a time for the due sources: a tick stops at its cap, and reads no more than it needs.
_DUE_SYNC_BATCH = 100


def _due_syncs(now: datetime.datetime) -> List[_DueSync]:
    """The scheduled sources whose sync is due at ``now``, the longest overdue first."""
    from sqlalchemy import text as sql_text

    with db_readonly() as conn:
        rows = conn.execute(
            sql_text(
                # Written as the predicate of ``sources_scheduled_sync_idx`` (migration 0070) is, so
                # the planner can use it; a frequency this release does not know is passed over below.
                "SELECT id, sync_frequency, date, metadata->>CAST(:key AS text) AS scheduled FROM sources "
                "WHERE sync_frequency <> 'never'"
            ),
            {"key": sync_schedule.SCHEDULED_KEY},
        ).fetchall()
    due: List[_DueSync] = []
    for row in rows:
        source_id, frequency = str(row.id), row.sync_frequency
        at = sync_schedule.next_due(
            source_id, frequency, scheduled_at=sync_schedule.parse_time(row.scheduled), synced_at=row.date,
        )
        if at is not None and at <= now:
            due.append(_DueSync(source_id, frequency, at, row.scheduled))
    due.sort(key=lambda item: (item.due_at, item.source_id))
    return due


def _move_sync_slot(source_id: str, slot: Optional[str], previous: Optional[str]) -> bool:
    """Set a source's ``metadata.sync_scheduled_at`` to ``slot`` if it still is ``previous``.

    Returns:
        Whether it was set. False when another tick got there first, the
        source is gone, or the write failed: the source is then left to it,
        or to the next tick.
    """
    try:
        with db_session() as conn:
            return SourcesRepository(conn).move_sync_slot(source_id, slot, previous)
    except Exception:  # noqa: BLE001 - one source must not stop the tick
        logging.exception("Could not record the scheduled sync of source %s", source_id)
        return False


def _queue_scheduled_sync(
    doc: Dict[str, Any],
    slot: datetime.datetime,
    checks: Any,
    connections: Dict[str, Any],
) -> str:
    """Queue one due source's sync, or pass it over, with the checks every scheduled sync gets.

    Args:
        doc: The source row.
        slot: The slot it is queued for.
        checks: The tick's ``PayerChecks``, so each person is asked about once.
        connections: The tick's team connection rows by id.

    Returns:
        ``dispatched``; ``skipped`` (a wiki, a sync paused for its failures, a
        connection gone or waiting to be reconnected, nothing left to sync);
        ``no_payer`` (a team's source nobody can pay for); ``already_queued``
        (queued for this slot before); or ``failed`` (the broker refused it).
    """
    name = doc.get("name")
    user = doc.get("user_id")
    source_type = doc.get("type")
    doc_id = str(doc.get("id"))

    if source_store.mismatch(doc):
        logging.info("Skipping the scheduled sync of source %s: %s", doc_id, source_store.refusal_reason(doc))
        return "skipped"
    if _is_wiki_config(doc.get("config")):
        # A sync would replace a wiki's pages with the remote content.
        return "skipped"

    metadata = doc.get("metadata")
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            metadata = {}
    if _sync_pause_holds(doc, metadata):
        # It failed the same way before and would again: it keeps its
        # last index until someone resumes it or what stopped it changes.
        return "skipped"

    # Connector sources sync from their connection, whose token the
    # worker can refresh. Legacy ones with no connection still need the
    # browser, so they are skipped as before. A team's source waits while
    # the person who connected the team's account can't pay for it.
    if source_type and source_type.startswith("connector"):
        through_connection, payer = (
            _connection_sync_actor(doc, checks, connections) if is_principal_id(user) else (False, user)
        )
        if not doc.get("connection_id") or payer is None:
            return "no_payer" if through_connection else "skipped"
        from docsgpt.api.user.tasks import sync_connector_source as sync_task

        try:
            sync_task.delay(doc_id)
        except Exception:  # noqa: BLE001 - one source the broker refused must not stop the rest
            logging.exception("Could not queue the scheduled sync of source %s", doc_id)
            return "failed"
        return "dispatched"

    if (
        doc.get("connection_id")
        and isinstance(metadata, dict)
        and metadata.get("sync_state") == "paused_reconnect"
    ):
        # An S3 or GitHub source whose connection needs reconnecting:
        # it resumes when the owner reconnects, rather than failing (and
        # notifying) on every schedule until then.
        return "skipped"
    if source_type in _CONNECTION_ONLY_LOADERS and not doc.get("connection_id"):
        # Linear is read only with a connection's sign-in; its
        # connection was removed and the content kept.
        return "skipped"

    source_data = normalize_remote_data(source_type, doc.get("remote_data"))
    if not source_data:
        # No syncable URL/config — skip instead of dispatching a sync
        # that can only fail (and emit a spurious failed event).
        return "skipped"

    # A team's source runs as its principal, which never pays: the sync bills
    # (and tells) the person who connected the team's account it reads
    # through, else the person who added it, or doesn't run.
    actor = None
    if is_principal_id(user):
        try:
            through_connection, actor = _connection_sync_actor(doc, checks, connections)
            if not through_connection:
                actor = _scheduled_sync_payer(doc, metadata, checks)
        except Exception:  # noqa: BLE001 - one source must not stop the tick
            actor = None
            logging.exception("Could not find who pays for the sync of source %s", doc_id)
        if actor is None:
            return "no_payer"

    return _dispatch_scheduled_sync(
        _scheduled_sync_key(doc_id, slot),
        source_data=source_data,
        job_name=name,
        user=user,
        loader=source_type,
        sync_frequency=doc.get("sync_frequency"),
        retriever="classic",
        doc_id=doc_id,
        connection_id=str(doc["connection_id"]) if doc.get("connection_id") else None,
        **_actor_kwargs(actor),
    )


def sync_worker(self, now: Optional[datetime.datetime] = None) -> Dict[str, int]:
    """Queue the scheduled sources whose sync is due: one tick of ``schedule_due_syncs``.

    Each source syncs at its own slot of its period (``sync_schedule``), so a
    tick finds a few sources due, not every source of a frequency. They are
    taken the longest overdue first, and at most ``SYNC_MAX_PER_TICK`` are
    queued; the rest wait for the next tick, five minutes later.

    A source is claimed for its slot before it is queued
    (``metadata.sync_scheduled_at``, set only if no other tick has), so two
    ticks never queue one source for the same slot; a source the broker
    refused gives its claim back and is queued by the next tick. A source
    passed over (paused, a wiki, nobody to pay) keeps its claim: it is
    looked at again at its next slot, not every five minutes.

    Args:
        self: The Celery task.
        now: The time of the tick; the current time by default.

    Returns:
        Counts: ``total_sync_count`` (sources due), ``sync_dispatched``,
        ``sync_skipped``, ``sync_failure``, ``sync_no_payer`` (among the
        skipped) and ``sync_deferred`` (due, left to the next tick by the cap).
    """
    from sqlalchemy import text as sql_text

    from docsgpt.quotas.pause import PayerChecks

    current = now or datetime.datetime.now(datetime.timezone.utc)
    due = _due_syncs(current)
    cap = max(0, int(settings.SYNC_MAX_PER_TICK or 0))
    sync_counts: Counter = Counter(total_sync_count=len(due))

    # One tick asks about each person (role, account, allowance) and reads each team connection once.
    checks = PayerChecks()
    connections: Dict[str, Any] = {}
    handled = 0
    for start in range(0, len(due), _DUE_SYNC_BATCH):
        if cap and sync_counts["sync_dispatched"] >= cap:
            break
        batch = due[start:start + _DUE_SYNC_BATCH]
        with db_readonly() as conn:
            result = conn.execute(
                sql_text(
                    "SELECT id, name, user_id, type, remote_data, connection_id, metadata, config, "
                    "created_by, sync_frequency FROM sources WHERE id = ANY(CAST(:ids AS uuid[]))"
                ),
                {"ids": [item.source_id for item in batch]},
            )
            docs = {str(row._mapping["id"]): dict(row._mapping) for row in result.fetchall()}
        for item in batch:
            if cap and sync_counts["sync_dispatched"] >= cap:
                break
            handled += 1
            doc = docs.get(item.source_id)
            if doc is None or doc.get("sync_frequency") != item.frequency:
                # Deleted, or its schedule changed since it was found due: the next tick decides.
                sync_counts["sync_skipped"] += 1
                continue
            slot = sync_schedule.slot_at_or_before(item.source_id, item.frequency, current)
            if not _move_sync_slot(item.source_id, slot.isoformat(), item.scheduled):
                # Another tick took it for this slot.
                sync_counts["sync_skipped"] += 1
                continue
            try:
                outcome = _queue_scheduled_sync(doc, slot, checks, connections)
            except Exception:  # noqa: BLE001 - one source must not stop the tick
                logging.exception("Could not schedule the sync of source %s", item.source_id)
                outcome = "failed"
            if outcome == "failed":
                # Not queued: the claim goes back, and the next tick queues it.
                _move_sync_slot(item.source_id, item.scheduled, slot.isoformat())
                sync_counts["sync_failure"] += 1
            elif outcome == "dispatched":
                sync_counts["sync_dispatched"] += 1
            else:
                sync_counts["sync_skipped"] += 1
                if outcome == "no_payer":
                    sync_counts[SYNC_NO_PAYER] += 1
    sync_counts["sync_deferred"] = len(due) - handled
    if sync_counts["sync_deferred"]:
        logging.info(
            "Scheduled syncs: %d queued (SYNC_MAX_PER_TICK), %d more due and left to the next tick",
            sync_counts["sync_dispatched"], sync_counts["sync_deferred"],
        )
    return {
        key: sync_counts[key]
        for key in [
            "total_sync_count", "sync_success", "sync_failure", "sync_skipped", "sync_dispatched", SYNC_NO_PAYER,
            "sync_deferred",
        ]
    }


# Line-oriented text formats that stay parseable after a head-truncation.
# Structured/binary formats (pdf, docx, xlsx, json, html, ...) are excluded —
# cutting them mid-stream would break their parsers entirely.
_TRUNCATABLE_ATTACHMENT_SUFFIXES = {
    ".csv",
    ".tsv",
    ".txt",
    ".log",
    ".md",
    ".mdx",
    ".rst",
    ".jsonl",
}


class AttachmentRejectedError(Exception):
    """A deterministic reason an attachment must not be parsed (e.g. zip bomb).

    Raised before parsing and marked non-retryable on the Celery task so a
    poison upload fails once instead of retrying identically.

    Attributes:
        code: The ``attachment.failed`` code it maps to (a key of
            ``ATTACHMENT_FAILURE_MESSAGES``), or None for a generic rejection.
    """

    def __init__(self, message: str, code: Optional[str] = None) -> None:
        super().__init__(message)
        self.code = code


# What the browser is told when an attachment fails: a stable code (the UI
# may localize by it) and a short English message. The exception's own text
# (paths, parser internals, sometimes the file's bytes) stays in the logs.
ATTACHMENT_FAILURE_MESSAGES = {
    "unsupported_type": "This file type is not supported.",
    "too_large": "This file is too large to process.",
    "archive_unreadable": "This zip file is damaged, encrypted or not a valid zip.",
    "image_unreadable": "This image is damaged or is not a valid image.",
    "no_text": "No text could be read from this file. It may be a scanned document.",
    "timeout": "Reading this file took too long.",
    "storage": "The uploaded file could not be read from storage.",
    "parse_failed": "This file could not be read. It may be damaged.",
    "rejected": "This file cannot be processed.",
    "processing_failed": "This file could not be processed.",
    "repeated_failures": "Processing stopped after repeated failures.",
}
# Longest exception text a failure log line keeps; base64 runs are dropped.
_FAILURE_LOG_CHARS = 500
_FAILURE_TRACEBACK_CHARS = 4000
_BASE64_RUN = re.compile(r"[A-Za-z0-9+/=_-]{120,}")


def _is_storage_error(error: BaseException) -> bool:
    """Whether ``error`` came from reading the stored upload."""
    module = type(error).__module__ or ""
    return isinstance(error, FileNotFoundError) or module.startswith(("botocore", "boto3", "s3transfer"))


def attachment_failure(error: BaseException, filename: Optional[str]) -> Dict[str, str]:
    """The ``code`` and user-safe ``error`` of a failed attachment's event.

    Args:
        error: Why it failed.
        filename: The upload's filename (named in the unsupported-type
            message, as the upload route names it).

    Returns:
        ``{"code": ..., "error": ...}``; the message never carries the
        exception's text.
    """
    from celery.exceptions import SoftTimeLimitExceeded

    from docsgpt.upload_limits import UnsupportedUploadTypeError, unsupported_upload_message

    if isinstance(error, AttachmentRejectedError):
        code = error.code if error.code in ATTACHMENT_FAILURE_MESSAGES else "rejected"
    elif isinstance(error, UnsupportedUploadTypeError):
        code = "unsupported_type"
    elif isinstance(error, NoTextLayerError):
        code = "no_text"
    elif isinstance(error, (SoftTimeLimitExceeded, TimeoutError)):
        code = "timeout"
    elif isinstance(error, DocumentParseError):
        code = "parse_failed"
    elif _is_storage_error(error):
        code = "storage"
    else:
        code = "processing_failed"
    if code == "unsupported_type":
        return {"code": code, "error": unsupported_upload_message(filename)}
    return {"code": code, "error": ATTACHMENT_FAILURE_MESSAGES[code]}


def _failure_log_text(error: BaseException) -> str:
    """An exception for a log line: its text on one line, bounded, without
    base64 payloads, then the traceback's frames (which hold no message)."""
    text = " ".join(str(error).split())
    text = _BASE64_RUN.sub("[long token omitted]", text)
    frames = "".join(traceback.format_tb(error.__traceback__))[-_FAILURE_TRACEBACK_CHARS:]
    return f"{type(error).__name__}: {text[:_FAILURE_LOG_CHARS]}\n{frames}".rstrip()


def _reject_unparseable_attachment(
    local_path: str, filename: str, parser_extensions
) -> None:
    """Reject an attachment with no parser whose contents are binary.

    Defence in depth behind the route's gate, and stricter than it: this runs
    against the parser table actually loaded, so a suffix the route trusted
    (.webp with docling absent, say) is still refused rather than opened as
    plain text by ``SimpleDirectoryReader`` and stored as garbage.

    Args:
        local_path: Filesystem path of the attachment about to be parsed.
        filename: The upload's original filename, which carries the suffix.
        parser_extensions: Suffixes the live ``file_extractor`` can parse.

    Raises:
        AttachmentRejectedError: If the file has no parser and is not text.
    """
    try:
        enforce_parseable_attachment(local_path, filename, parser_extensions)
    except UnsupportedUploadTypeError as exc:
        raise AttachmentRejectedError(str(exc), code="unsupported_type") from exc


def _reject_attachment_zip_bomb(local_path: str) -> None:
    """Reject a zip-container attachment that decompresses to too much.

    Applies the shared guard (``document_reader.reject_zip_bomb_path``) on the
    attachment path, which previously had no such check.

    Args:
        local_path: Filesystem path of the attachment about to be parsed.

    Raises:
        AttachmentRejectedError: If the archive exceeds the entry-count or
            inner-uncompressed-size caps.
    """
    from docsgpt.parser.document_reader import reject_zip_bomb_path

    reason = reject_zip_bomb_path(local_path)
    if reason is not None:
        raise AttachmentRejectedError(reason, code="too_large")


# Raster formats a model is sent as the image itself; each is decoded once
# here so a damaged file fails in the worker, not at the provider (which
# rejects the whole turn, every good image with it).
_CHECKED_IMAGE_TYPES = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp", "image/x-ms-bmp", "image/tiff"}
)


def _check_attachment_image(local_path: str, filename: str) -> Optional[Dict[str, int]]:
    """Decode an image attachment fully, so a damaged one is refused here.

    ``verify`` catches a broken structure and ``load`` a truncated pixel
    stream; neither on its own catches both.

    Args:
        local_path: Filesystem path of the attachment about to be parsed.
        filename: The upload's original filename, which carries the suffix.

    Returns:
        ``{"width", "height"}`` for an image, None for anything else.

    Raises:
        AttachmentRejectedError: With code ``image_unreadable``.
    """
    mime_type = mimetypes.guess_type(filename)[0] or ""
    if mime_type not in _CHECKED_IMAGE_TYPES:
        return None
    from PIL import Image

    try:
        with Image.open(local_path) as image:
            image.verify()
        with Image.open(local_path) as image:
            image.load()
            width, height = image.size
    except Exception as exc:
        raise AttachmentRejectedError(
            f"{filename} could not be decoded as an image: {type(exc).__name__}", code="image_unreadable"
        ) from exc
    if not width or not height:
        raise AttachmentRejectedError(f"{filename} has no pixels", code="image_unreadable")
    return {"width": int(width), "height": int(height)}


def _one_document(documents: List[Document]) -> Document:
    """One attachment's parsed documents as a single document.

    Some parsers return one document per section (markdown headers, pages
    of some formats); an attachment is one file, so every section is kept,
    in order. The first document's metadata leads; later documents only add
    keys it lacks.

    Args:
        documents: What the reader returned for the one file.

    Returns:
        The joined document (empty when there were none).
    """
    if not documents:
        return Document(text="", extra_info={})
    if len(documents) == 1:
        return documents[0]
    extra: Dict[str, Any] = {}
    for document in reversed(documents):
        extra.update(document.extra_info or {})
    extra.update(documents[0].extra_info or {})
    text = "\n\n".join(d.text.strip("\n") for d in documents if d.text and d.text.strip())
    return Document(text=text, extra_info=extra)


def _readable_without_text(filename: str) -> bool:
    """Whether a model can read an attachment from its original file alone.

    PDFs and images are sent to models as the file itself (a PDF as page
    images on image-only models); every other format needs extracted text.

    Args:
        filename: The upload's original filename.

    Returns:
        bool: True for PDFs and images.
    """
    mime_type = mimetypes.guess_type(filename)[0] or ""
    return mime_type == "application/pdf" or mime_type.startswith("image/")


#: Fingerprint keys an attachment row keeps in its metadata (``size`` has a column of its own).
_FINGERPRINT_METADATA_KEYS = ("content_hash", "page_count", "image_page_count", "image")


def _attachment_fingerprint(local_path: str, filename: str) -> Dict[str, Any]:
    """Fingerprint an upload's original bytes while they are local.

    The chat budget planner dedupes re-sent files by ``content_hash`` and
    sizes native PDF parts by ``page_count`` and ``image_page_count`` (a page
    carrying a raster image is read by the provider as a page image too);
    all are only cheap here, where the bytes already sit on disk.

    Args:
        local_path: Path of the original upload.
        filename: The upload's original filename.

    Returns:
        Dict with ``content_hash`` (sha256 hex) and ``size`` (bytes), plus
        ``page_count`` and ``image_page_count`` for a PDF pypdfium2 can open.
        Empty when the file cannot be read; a fingerprint never fails the upload.
    """
    digest = hashlib.sha256()
    size = 0
    try:
        with open(local_path, "rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
                size += len(block)
    except OSError:
        return {}
    fingerprint: Dict[str, Any] = {"content_hash": digest.hexdigest(), "size": size}
    if (mimetypes.guess_type(filename)[0] or "") == "application/pdf":
        try:
            import pypdfium2 as pdfium

            pdf = pdfium.PdfDocument(local_path)
            try:
                fingerprint["page_count"] = len(pdf)
                image_pages = _count_image_pages(pdf)
                if image_pages is not None:
                    fingerprint["image_page_count"] = image_pages
            finally:
                pdf.close()
        except Exception:  # noqa: BLE001 - an unreadable PDF just has no page count
            pass
    return fingerprint


def _count_image_pages(pdf: Any) -> Optional[int]:
    """Count the pages of a PDF that carry a raster image (a scan's page, a photo, a logo).

    Providers read such a page as a page image on top of its text, so an
    OCR'd scan costs several times its text when sent natively.

    Args:
        pdf: An open ``pypdfium2.PdfDocument``.

    Returns:
        The count, or None when a page cannot be read.
    """
    import pypdfium2.raw as pdfium_c

    count = 0
    try:
        for index in range(len(pdf)):
            page = pdf[index]
            try:
                images = page.get_objects(filter=(pdfium_c.FPDF_PAGEOBJ_IMAGE,), max_depth=3)
                if next(images, None) is not None:
                    count += 1
            finally:
                page.close()
    except Exception:  # noqa: BLE001 - the planner falls back to an estimate
        return None
    return count


def _store_png_copy(storage, relative_path: str, mime_type: str) -> tuple[str, dict]:
    """Store a PNG copy, beside the original, of an image the providers reject.

    Args:
        storage: The storage backend holding the upload.
        relative_path: Storage path of the original image.
        mime_type: The original's mime type, e.g. ``image/tiff``.

    Returns:
        tuple[str, dict]: The PNG's storage path, and the conversion record
        kept in the attachment's metadata.

    Raises:
        DocumentParseError: If the image cannot be decoded.
    """
    with storage.get_file(relative_path) as source:
        png_bytes, frames = convert_image_to_png(source)
    png_path = f"{os.path.splitext(relative_path)[0]}.png"
    storage.save_file(io.BytesIO(png_bytes), png_path)
    return png_path, {"from": mime_type, "to": "image/png", "frames": frames}


def _bounded_attachment_copy(local_path: str) -> tuple[str, bool]:
    """Bound how much of a text attachment reaches the parser.

    Attachment content is capped at ~250k chars after parsing, so bytes past
    ``ATTACHMENT_TEXT_MAX_BYTES`` only cost parse time and memory. Oversized
    line-oriented text files are head-truncated on a line boundary into a
    temp copy; the stored original is never modified (local storage hands the
    canonical file path to ``process_file`` callbacks).

    Args:
        local_path: Filesystem path handed to the parse callback.

    Returns:
        Tuple of (path to parse, whether it is a temp copy the caller must
        delete).
    """
    max_bytes = settings.ATTACHMENT_TEXT_MAX_BYTES
    if max_bytes <= 0:
        return local_path, False
    suffix = os.path.splitext(local_path)[1].lower()
    if suffix not in _TRUNCATABLE_ATTACHMENT_SUFFIXES:
        return local_path, False
    try:
        if os.path.getsize(local_path) <= max_bytes:
            return local_path, False
        with open(local_path, "rb") as src:
            head = src.read(max_bytes)
    except OSError:
        return local_path, False
    head = truncate_to_line_boundary(head)
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp.write(head)
    logging.warning(
        f"Attachment {os.path.basename(local_path)} exceeds "
        f"ATTACHMENT_TEXT_MAX_BYTES ({max_bytes}); parsing first {len(head)} bytes"
    )
    return tmp.name, True


def _upsert_attachment_row(
    user,
    filename,
    relative_path,
    *,
    mime_type,
    content,
    token_count,
    metadata,
    attachment_id,
    size=None,
    content_hash=None,
):
    """Create or update the attachment row for one upload handle.

    The upload route mints a UUID-shaped ``attachment_id`` (stored in the
    storage path); the PG ``attachments.id`` is DB-generated, so the handle
    lives in ``legacy_mongo_id``. Task retries share the handle — an earlier
    attempt's failure row is updated in place, never duplicated.
    """
    with db_session() as conn:
        repo = AttachmentsRepository(conn)
        existing = repo.get_by_legacy_id(str(attachment_id), user)
        if existing:
            repo.update(
                existing["id"],
                user,
                {
                    "filename": filename,
                    "upload_path": relative_path,
                    "mime_type": mime_type,
                    "content": content,
                    "token_count": token_count,
                    "metadata": metadata,
                    **({"size": size} if size is not None else {}),
                    **({"content_hash": content_hash} if content_hash else {}),
                },
            )
        else:
            repo.create(
                user,
                filename,
                relative_path,
                mime_type=mime_type,
                size=size,
                content=content,
                token_count=token_count,
                metadata=metadata,
                legacy_mongo_id=str(attachment_id),
                content_hash=content_hash,
            )


def _find_reusable_parse(
    user: str, content_hash: Optional[str], attachment_id: Any, ocr_key: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """The user's earlier parsed upload of the same bytes, if any.

    A /v1 client re-sends every file on every turn and a user re-attaches the
    same file across conversations; parsing it again only costs time. Never
    fails the upload: a lookup error just means the file is parsed.

    Args:
        user: The uploader; only their own rows are considered.
        content_hash: sha256 hex of the upload's bytes.
        attachment_id: This upload's handle, skipped so a retry never reuses
            its own earlier attempt.
        ocr_key: The effective OCR parser key for the new upload.

    Returns:
        The earlier row (with its content), or None.
    """
    if not content_hash:
        return None
    try:
        with db_readonly() as conn:
            # Never a zip's row: it holds the zip's index, not this file's text.
            row = AttachmentsRepository(conn).find_by_hash(
                user, content_hash, exclude_legacy_id=str(attachment_id), archive=False
            )
    except Exception:
        logging.warning("Attachment content-hash lookup failed; parsing instead", exc_info=True)
        return None
    if row is not None and _lacks_full_text(row):
        # Cut at upload before side copies were kept: parse again, so this
        # upload gets the whole text and later reuses copy it.
        logging.info(f"Attachment parse {row.get('id')} kept no full text; parsing again")
        return None
    if row is not None and not can_reuse_ocr(row, ocr_key):
        logging.info("Attachment %s needs a fresh OCR parse", row.get("id"))
        return None
    return row


def _lacks_full_text(row: Dict[str, Any]) -> bool:
    """A parse that cut the text and kept no side copy, while side copies are on."""
    metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    extraction = metadata.get("extraction") if isinstance(metadata.get("extraction"), dict) else {}
    return (
        bool(extraction.get("truncated"))
        and not extraction.get("full_text_path")
        and int(settings.ATTACHMENT_FULL_TEXT_MAX_BYTES or 0) > 0
    )


def _reused_parse_metadata(row: Dict[str, Any]) -> Dict[str, Any]:
    """The parse-derived metadata of an earlier row, to copy onto a reuse.

    Upload-specific keys (storage details, archive membership) stay with the
    row they describe.

    Args:
        row: The earlier attachment row.

    Returns:
        Its extraction record, page count, transcript/OCR details and parse
        warnings, its prompt-injection score when the current scorer made it,
        plus ``reused_from`` naming the row.
    """
    metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    copied = {
        key: value
        for key, value in metadata.items()
        if key in ("extraction", "page_count", "parse_warnings") or key.startswith(("transcript_", "ocr_"))
    }
    if injection_scoring.from_metadata(metadata.get("injection")) is not None:
        copied["injection"] = metadata["injection"]
    copied["reused_from"] = str(row.get("id"))
    return copied


def _score_attachment_injection(user: str, attachment_id: Any, content: str, metadata: Dict[str, Any]):
    """Score a stored attachment's text for prompt injection and keep it as ``metadata.injection``.

    Runs once the upload is complete, so the user never waits on it; a turn
    that sends the file first scores it then, or queues it. Gated by
    ``DECISION_INJECTION_ENABLED``. A reuse that copied a score of the current
    scorer is not scored again. A text not wholly scored within the
    background budget gets no key, and the score cache answers instead.
    Never raises.

    Args:
        user: The uploader.
        attachment_id: The upload's handle.
        content: The text stored for the prompt.
        metadata: The metadata just stored.

    Returns:
        ``{p, scorer, windows_scored, windows_total}`` as stored, or None.
    """
    if not settings.DECISION_INJECTION_ENABLED or not (content or "").strip():
        return None
    if injection_scoring.from_metadata(metadata.get("injection")) is not None:
        return None
    try:
        result = injection_scoring.score(
            [content],
            feature=INJECTION_ATTACHMENT_PARSE,
            budget=Budget.BACKGROUND,
            max_windows=settings.GUARDRAILS_INJECTION_ATTACHMENT_MAX_WINDOWS,
        )
        if result[0] is None or result.reasons[0] is not None:
            return None
        stored = injection_scoring.as_metadata(result[0])
        with db_session() as conn:
            AttachmentsRepository(conn).set_metadata_key(str(attachment_id), user, "injection", stored)
        return stored
    except Exception:  # noqa: BLE001 - the upload is already complete
        logging.warning(f"Could not score attachment {attachment_id} for prompt injection", exc_info=True)
        return None


def _write_attachment_failure_row(
    repo: AttachmentsRepository, user: str, file_info: Dict[str, Any], metadata: Dict[str, Any]
) -> None:
    """Write an upload's failure metadata, never over a parsed row.

    The conditional update carries the no-clobber guard in its own WHERE
    clause: a success row committed by a concurrent duplicate execution
    (broker redelivery, the poison guard racing a live attempt) or earlier in
    the same attempt is never overwritten with a NULL-content failure.

    Args:
        repo: Repository on the caller's transaction.
        user: The uploader.
        file_info: The upload's ``attachment_id``, ``filename``, ``path``.
        metadata: The row's metadata, failed ``extraction`` included.
    """
    attachment_id = str(file_info["attachment_id"])
    filename = file_info.get("filename") or ""
    if repo.update_metadata_if_content_null(attachment_id, user, metadata):
        return
    if repo.get_by_legacy_id(attachment_id, user) is not None:
        return
    repo.create(
        user,
        filename,
        file_info.get("path") or "",
        mime_type=mimetypes.guess_type(filename)[0] or "application/octet-stream",
        content=None,
        token_count=None,
        metadata=metadata,
        legacy_mongo_id=attachment_id,
    )


def _failure_metadata(file_info: Dict[str, Any], error: Any, parser: Optional[str] = None) -> Dict[str, Any]:
    """An upload's metadata with a failed ``extraction`` record.

    A rejection's code (``image_unreadable``, say) is kept with it, so the
    planner can say why the file cannot be read.
    """
    extraction = {"status": "failed", "parser": parser, "truncated": False, "error": str(error)[:1024]}
    code = getattr(error, "code", None)
    if isinstance(error, AttachmentRejectedError) and isinstance(code, str):
        extraction["code"] = code
    return {**(file_info.get("metadata") or {}), "extraction": extraction}


def record_attachment_failure(user, file_info, error, parser=None):
    """Persist a failure row so a broken parse is visible to a DB scan.

    Called on the worker's error path and by the poison guard; never raises —
    the original exception must keep propagating, and the parser's error text
    goes into ``metadata.extraction``, never into ``content``.
    """
    attachment_id = file_info.get("attachment_id")
    if not attachment_id:
        return
    try:
        metadata = _failure_metadata(file_info, error, parser)
        with db_session() as conn:
            _write_attachment_failure_row(AttachmentsRepository(conn), user, file_info, metadata)
    except Exception:
        logging.error(
            f"Failed to record failure row for attachment {attachment_id}",
            extra={"user": user},
            exc_info=True,
        )


def attachment_worker(self, file_info, user):
    """Process and store one uploaded attachment without vectorization.

    A zip is unpacked into one attachment per member
    (``_archive_attachment_worker``); anything else is parsed as one file.

    Args:
        self: The Celery task, for progress updates.
        file_info: ``filename``, ``attachment_id`` (the upload handle),
            ``path`` (storage path) and upload ``metadata``.
        user: The uploader.

    Returns:
        The stored attachment's summary.
    """
    if is_attachment_archive(file_info.get("filename")):
        return _archive_attachment_worker(self, file_info, user)
    return _single_attachment_worker(self, file_info, user)


def _no_event(*args: Any, **kwargs: Any) -> None:
    """Stand-in for ``publish_user_event`` where nothing should reach the UI."""


class _SilentTask:
    """Stand-in Celery task for a member parsed inside a zip's own task."""

    def update_state(self, *args: Any, **kwargs: Any) -> None:
        """Progress of a member is reported by the zip, not per member."""


def _single_attachment_worker(self, file_info, user, *, emit_events: bool = True):
    """Process and store a single attachment without vectorization.

    Args:
        self: The Celery task (or a stand-in), for progress updates.
        file_info: ``filename``, ``attachment_id``, ``path``, ``metadata``.
        user: The uploader.
        emit_events: Publish the attachment SSE events; off for a zip's
            members, which the browser never uploaded and does not track.

    Returns:
        The stored attachment's summary.
    """
    publish = publish_user_event if emit_events else _no_event

    filename = file_info["filename"]
    attachment_id = file_info["attachment_id"]
    relative_path = file_info["path"]
    metadata = file_info.get("metadata", {})
    parser_name = None

    publish(
        user,
        "attachment.queued",
        {"attachment_id": str(attachment_id), "filename": filename},
        scope={"kind": "attachment", "id": str(attachment_id)},
    )

    try:
        self.update_state(state="PROGRESS", meta={"current": 10})
        storage = StorageCreator.get_storage()

        self.update_state(
            state="PROGRESS", meta={"current": 30, "status": "Processing content"}
        )
        publish(
            user,
            "attachment.progress",
            {
                "attachment_id": str(attachment_id),
                "filename": filename,
                "current": 30,
                "stage": "processing",
            },
            scope={"kind": "attachment", "id": str(attachment_id)},
        )

        # Attachments only: under the docling engine PDFs are read via their
        # text layer where one exists (``ATTACHMENT_PDF_TEXT_FAST_PATH``; a
        # no-op under anydoc, which is already that fast). Source ingestion
        # calls SimpleDirectoryReader without a ``file_extractor`` and so keeps
        # the ``DOC_PARSER_ENGINE`` default map, which retrieval quality depends on.
        file_extractor = get_default_file_extractor(
            ocr_enabled=settings.OCR_ATTACHMENTS_ENABLED,
            pdf_text_fast_path=settings.ATTACHMENT_PDF_TEXT_FAST_PATH,
        )
        _parser = file_extractor.get(os.path.splitext(filename)[1].lower())
        parser_name = type(_parser).__name__ if _parser is not None else "SimpleDirectoryReader"
        ocr_key = attachment_ocr_key(filename, _parser)

        fingerprint: Dict[str, Any] = {}
        reused: Dict[str, Any] = {}

        def _parse_local_file(local_path: str, **kwargs) -> Document:
            fingerprint.update(_attachment_fingerprint(local_path, filename))
            _reject_unparseable_attachment(local_path, filename, set(file_extractor))
            _reject_attachment_zip_bomb(local_path)
            image_size = _check_attachment_image(local_path, filename)
            if image_size:
                fingerprint["image"] = image_size
            earlier = _find_reusable_parse(user, fingerprint.get("content_hash"), attachment_id, ocr_key)
            if earlier is not None:
                reused.update(earlier)
                return Document(text=earlier.get("content") or "", extra_info={})
            parse_path, is_temp_copy = _bounded_attachment_copy(local_path)
            try:
                return _one_document(
                    SimpleDirectoryReader(
                        input_files=[parse_path],
                        exclude_hidden=True,
                        errors="ignore",
                        file_extractor=file_extractor,
                        file_metadata=filename_metadata,
                    ).load_data()
                )
            finally:
                if is_temp_copy:
                    try:
                        os.unlink(parse_path)
                    except OSError:
                        pass

        extraction_status = "ok"
        no_text_reason = None
        try:
            # OCR of a scanned attachment is part of the chat it was added to:
            # billed to whoever pays for that chat, as its model calls are
            # (:func:`_attachment_billing`), and refused once their allowance
            # is used up.
            payer, run_kind, billing_team, request_id = _attachment_billing(file_info, user)
            with _chat_ocr_billed(
                payer, kind=run_kind, team_id=billing_team, request_id=request_id,
                agent_id=_attachment_agent(file_info),
            ):
                attachment_document = storage.process_file(relative_path, _parse_local_file)
        except (NoTextLayerError, OcrRefusedError, OcrLanguageError) as exc:
            # A PDF with no text layer is still a usable attachment: models
            # that read PDFs natively, or as page images, are sent the stored
            # file rather than its text. Keep it with nothing to inline; the
            # LLM handler names it to any model that cannot read it. The same
            # goes for a scan whose OCR was refused (no allowance, no payer).
            if not _readable_without_text(filename):
                raise
            logging.info(
                f"Attachment {filename} has no text ({type(exc).__name__}); keeping it for native reading",
                extra={"user": user},
            )
            attachment_document = Document(text="", extra_info={})
            extraction_status = "no_text"
            no_text_reason = str(exc)[:1024]
            if isinstance(exc, OcrRefusedError):
                metadata = {**metadata, "ocr_refused": exc.reason}
            elif isinstance(exc, OcrLanguageError):
                metadata = {**metadata, "ocr_language_warning": exc.warning}
                no_text_reason = str(OcrLanguageError(exc.warning, os.path.basename(filename)))[:1024]
        content = attachment_document.text
        # A fast-path parser may have delegated to its fallback for this file,
        # so record the engine that actually ran rather than the one selected.
        parser_name = getattr(_parser, "last_engine", None) or parser_name
        parser_metadata = {
            key: value
            for key, value in (attachment_document.extra_info or {}).items()
            if key.startswith(("transcript_", "ocr_")) or key == "parse_warnings"
        }
        if parser_metadata:
            metadata = {**metadata, **parser_metadata}

        if reused:
            # Same bytes, already parsed for this user: copy the stored text
            # and its extraction record instead of parsing again.
            reused_metadata = _reused_parse_metadata(reused)
            if isinstance(reused_metadata.get("extraction"), dict):
                # The earlier row's side copy belongs to that row: this one
                # gets its own, beside its own original.
                reused_metadata["extraction"] = copy_full_text(
                    storage, reused_metadata["extraction"], relative_path
                )
            extraction_status = (reused_metadata.get("extraction") or {}).get("status") or "ok"
            token_count = reused.get("token_count") or 0
            metadata = {
                **metadata,
                **{k: v for k, v in fingerprint.items() if k in _FINGERPRINT_METADATA_KEYS},
                **reused_metadata,
            }
            logging.info(
                f"Attachment {filename} reuses the parse of attachment {reused.get('id')}",
                extra={"user": user},
            )
        else:
            # Gate and cut in the same unit. The old form gated on tokens but cut
            # at 250k *chars*, which for dense scripts (CJK ~1.4 tokens/char)
            # stored 300k+ tokens while looking like a clean extraction.
            encoding = get_encoding()
            tokens = encoding.encode_ordinary(content)
            original_tokens = len(tokens)
            truncated = original_tokens > ATTACHMENT_MAX_TOKENS
            full_text: Dict[str, Any] = {}
            if truncated:
                # The prompt gets the head; the attachments tool searches and
                # reads the whole text from a side copy.
                full_text = store_full_text(storage, relative_path, content, encoding, original_tokens)
                content = encoding.decode(tokens[:ATTACHMENT_MAX_TOKENS])
                token_count = ATTACHMENT_MAX_TOKENS
            else:
                token_count = original_tokens
            del tokens

            metadata = {
                **metadata,
                **{k: v for k, v in fingerprint.items() if k in _FINGERPRINT_METADATA_KEYS},
                "extraction": {
                    "status": extraction_status,
                    "parser": parser_name,
                    "truncated": truncated,
                    "original_tokens": original_tokens,
                    "stored_tokens": token_count,
                    **({"ocr_key": ocr_key} if ocr_key else {}),
                    **({"partial": True} if incomplete_ocr(metadata) else {}),
                    **full_text,
                    **({"reason": no_text_reason} if no_text_reason else {}),
                },
            }

        self.update_state(
            state="PROGRESS", meta={"current": 80, "status": "Storing in database"}
        )
        publish(
            user,
            "attachment.progress",
            {
                "attachment_id": str(attachment_id),
                "filename": filename,
                "current": 80,
                "stage": "storing",
            },
            scope={"kind": "attachment", "id": str(attachment_id)},
        )

        mime_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        if mime_type in VISION_CONVERTIBLE_MIME_TYPES:
            relative_path, conversion = _store_png_copy(storage, relative_path, mime_type)
            mime_type = conversion["to"]
            metadata = {**metadata, "image_conversion": conversion}

        _upsert_attachment_row(
            user,
            filename,
            relative_path,
            mime_type=mime_type,
            content=content,
            token_count=token_count,
            metadata=metadata,
            attachment_id=attachment_id,
            size=fingerprint.get("size"),
            content_hash=fingerprint.get("content_hash"),
        )

        logging.info(
            f"Stored attachment with ID: {attachment_id}", extra={"user": user}
        )

        self.update_state(state="PROGRESS", meta={"current": 100, "status": "Complete"})

        publish(
            user,
            "attachment.completed",
            {
                "attachment_id": str(attachment_id),
                "filename": filename,
                "token_count": token_count,
                "mime_type": mime_type,
                "extraction_status": extraction_status,
                # Why OCR was not run for its scanned pages (``budget``,
                # ``no_payer``), so the chip can say it; absent when it ran.
                **({"ocr_refused": metadata["ocr_refused"]} if metadata.get("ocr_refused") else {}),
                **_ocr_language_fields(metadata.get("ocr_language_warning")),
            },
            scope={"kind": "attachment", "id": str(attachment_id)},
        )
        injection = _score_attachment_injection(user, attachment_id, content, metadata)
        if injection is not None:
            metadata = {**metadata, "injection": injection}

        return {
            "filename": filename,
            "path": relative_path,
            "token_count": token_count,
            "attachment_id": attachment_id,
            "mime_type": mime_type,
            "metadata": metadata,
        }
    except Exception as e:
        logging.error(
            f"Error processing file {filename}: {_failure_log_text(e)}",
            extra={"user": user},
        )
        record_attachment_failure(user, file_info, e, parser=parser_name)
        if not _celery_will_retry(self, e):
            publish(
                user,
                "attachment.failed",
                {
                    "attachment_id": str(attachment_id),
                    "filename": filename,
                    **attachment_failure(e, filename),
                },
                scope={"kind": "attachment", "id": str(attachment_id)},
            )
        raise


def _archive_index_text(
    filename: str,
    member_paths: List[str],
    skipped: List[Dict[str, Any]],
    skipped_count: int,
    failed: Dict[str, str],
) -> str:
    """The text stored for a zip itself: what it held and what was left out.

    Args:
        filename: The zip's name.
        member_paths: Archive paths of the members stored as attachments.
        skipped: Recorded skips, ``{"archive_path", "reason"}`` each.
        skipped_count: All members left out, recorded or not.
        failed: Archive path to failure reason, for members whose parse failed.

    Returns:
        A short plain-text index; never the archive's bytes.
    """
    from docsgpt.parser.attachment_archive import SKIP_REASON_TEXT

    lines = [
        f"Archive {filename}: {len(member_paths)} file(s) unpacked, each attached separately; "
        f"{skipped_count} skipped."
    ]
    if member_paths:
        lines.append("Files:")
        for path in member_paths:
            if path not in failed:
                lines.append(f"- {path}")
            elif failed[path]:
                lines.append(f"- {path} (could not be parsed: {failed[path]})")
            else:
                lines.append(f"- {path} (could not be parsed)")
    if skipped:
        lines.append("Skipped:")
        lines.extend(
            f"- {item['archive_path']}: {SKIP_REASON_TEXT.get(item['reason'], item['reason'])}" for item in skipped
        )
        hidden = skipped_count - len(skipped)
        if hidden > 0:
            lines.append(f"- and {hidden} more")
    return "\n".join(lines)


def _archive_member_handle(attachment_id: Any, index: int, archive_path: str) -> str:
    """A member's upload handle, the same on every retry of the zip's task."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"docsgpt-archive:{attachment_id}:{index}:{archive_path}"))


# Progress the zip reports: unpacking fills up to the first mark, its members
# finishing move it to the second, and completing the zip takes it to 100.
_ARCHIVE_UNPACKED_PROGRESS = 30
_ARCHIVE_MEMBERS_DONE_PROGRESS = 90
# Longest member failure reason kept on the zip.
_ARCHIVE_FAILURE_REASON_CHARS = 300


def _archive_state(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The zip's in-progress member bookkeeping, or None once it completed."""
    metadata = (row or {}).get("metadata")
    archive = metadata.get("archive") if isinstance(metadata, dict) else None
    if isinstance(archive, dict) and archive.get("status") == "processing":
        return archive
    return None


def _archive_progress_event(row: Dict[str, Any], current: int, stage: str) -> Dict[str, Any]:
    """A zip's ``attachment.progress`` payload, keyed by its upload handle."""
    return {
        "attachment_id": str(row.get("legacy_mongo_id") or row["id"]),
        "filename": row.get("filename") or "",
        "current": current,
        "stage": stage,
    }


def _finish_archive(repo: AttachmentsRepository, row: Dict[str, Any], archive: Dict[str, Any]) -> Dict[str, Any]:
    """Write the zip's index once every member has an outcome.

    Called under the zip row's lock with ``archive`` holding an outcome for
    every planned member. The bookkeeping (``planned`` / ``outcomes``) is
    replaced by the summary the planner and manifest read.

    Args:
        repo: Repository on the transaction holding the lock.
        row: The zip's row.
        archive: Its bookkeeping, complete.

    Returns:
        The ``attachment.completed`` payload to publish once committed.
    """
    planned = archive.get("planned") or []
    outcomes = archive.get("outcomes") or {}
    skipped = [s for s in archive.get("skipped") or [] if isinstance(s, dict)]
    skipped_count = int(archive.get("skipped_count") or 0)
    member_paths: List[str] = []
    failed_members: List[Dict[str, str]] = []
    member_tokens = 0
    member_warnings = {}
    partial = False
    for member in planned:
        path = member["metadata"]["archive_path"]
        member_paths.append(path)
        outcome = outcomes.get(member["attachment_id"]) or {}
        if outcome.get("status") == "ok":
            member_tokens += int(outcome.get("token_count") or 0)
            if outcome.get("ocr_partial"):
                partial = True
            if warning := outcome.get("ocr_language_warning"):
                member_warnings[path] = warning
        else:
            failed_members.append({"archive_path": path, "reason": str(outcome.get("reason") or "")})
    filename = row.get("filename") or ""
    ocr_key = attachment_ocr_key(filename)
    language_warning = summarize_warnings(member_warnings)
    index_text = _archive_index_text(
        filename,
        member_paths,
        skipped,
        skipped_count,
        {item["archive_path"]: item["reason"] for item in failed_members},
    )
    index_tokens = len(get_encoding().encode_ordinary(index_text))
    summary = {
        "status": "complete",
        "members": len(planned),
        "failed": len(failed_members),
        "failed_members": failed_members,
        "skipped": skipped,
        "skipped_count": skipped_count,
        "total_bytes": int(archive.get("total_bytes") or 0),
    }
    metadata = {
        **(row.get("metadata") or {}),
        "archive": summary,
        **_ocr_language_fields(language_warning),
        "extraction": {
            "status": "ok",
            "parser": "archive",
            "truncated": False,
            "original_tokens": index_tokens,
            "stored_tokens": index_tokens,
            **({"ocr_key": ocr_key} if ocr_key else {}),
            **({"partial": True} if partial else {}),
        },
    }
    repo.update(str(row["id"]), row["user_id"], {"content": index_text, "token_count": index_tokens, "metadata": metadata})
    return {
        "attachment_id": str(row.get("legacy_mongo_id") or row["id"]),
        "filename": filename,
        "token_count": member_tokens,
        "mime_type": "application/zip",
        "extraction_status": "ok",
        **_ocr_language_fields(language_warning),
        "archive": {"members": len(planned), "skipped": skipped_count, "failed": len(failed_members)},
    }


def _archive_now() -> datetime.datetime:
    """The current time, as the zip's dispatch stamps record it."""
    return datetime.datetime.now(datetime.timezone.utc)


def _members_to_dispatch(archive: Dict[str, Any], *, resume: bool = False) -> List[Dict[str, Any]]:
    """Members to hand to the workers so at most the window is in flight.

    Members are dispatched in archive order. With ``n`` of them finished,
    the first ``n + window`` may have been dispatched; the ones among them
    not dispatched yet (no ``dispatched_at`` stamp) are due. Every outcome,
    a worker's or the reconciler's, frees a slot this way.

    Args:
        archive: The zip's bookkeeping.
        resume: Dispatch every unfinished member in the window, stamped or
            not (the zip's own task starting or resuming after a retry).

    Returns:
        The members' task payloads.
    """
    planned = archive.get("planned") or []
    outcomes = archive.get("outcomes") or {}
    stamps = archive.get("dispatched_at") or {}
    window = max(1, int(settings.ATTACHMENT_ARCHIVE_PARALLELISM))
    due = [m for m in planned[: len(outcomes) + window] if m["attachment_id"] not in outcomes]
    if resume:
        return due
    return [m for m in due if m["attachment_id"] not in stamps]


def _stamp_dispatched(archive: Dict[str, Any], members: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The bookkeeping with ``members`` stamped as dispatched now."""
    now = _archive_now().isoformat()
    stamps = {**(archive.get("dispatched_at") or {}), **{m["attachment_id"]: now for m in members}}
    return {**archive, "dispatched_at": stamps}


def _archive_member_task_key(handle: Any) -> str:
    """A member task's idempotency key, which its lease is held under."""
    return f"archive-member:{handle}"


def _dispatch_archive_member(member_info: Dict[str, Any], user: str) -> None:
    """Queue one zip member's parse as its own Celery task.

    The idempotency key is the member's handle: a duplicate dispatch (a
    retried zip resuming its window) waits for or reuses the first run, and
    a member that keeps killing its worker trips the poison guard, which
    records it as failed so the zip still completes.
    """
    from docsgpt.api.user.tasks import store_archive_member

    store_archive_member.apply_async(
        args=[member_info, user],
        kwargs={"idempotency_key": _archive_member_task_key(member_info["attachment_id"])},
    )


def _is_final_attempt(task: Any, exc: BaseException) -> bool:
    """Whether Celery will not retry ``task`` after ``exc``.

    Args:
        task: The bound task (or a stand-in without retry settings, which
            never retries).
        exc: The exception the attempt raised.

    Returns:
        True when the exception is not retried or the retries are spent.
    """
    no_retry = tuple(getattr(task, "dont_autoretry_for", None) or ())
    max_retries = getattr(task, "max_retries", None)
    max_is_int = isinstance(max_retries, int) and not isinstance(max_retries, bool)
    retries = getattr(getattr(task, "request", None), "retries", 0) or 0
    retries_is_int = isinstance(retries, int) and not isinstance(retries, bool)
    # ``_DurableTask`` re-issues a ``TransientParseError`` retry in ``__call__``,
    # out of band of ``dont_autoretry_for``, so its transient failure is only
    # final once the retries are spent (its base class is otherwise in no_retry).
    if getattr(task, "_retries_transient_parse_error", False) is True and isinstance(exc, TransientParseError):
        return not max_is_int or not retries_is_int or retries >= max_retries
    if no_retry and isinstance(exc, no_retry):
        return True
    if not max_is_int:
        # No retry settings (a stand-in, a task that retries forever is not ours): never retried.
        return True
    return not retries_is_int or retries >= max_retries


def _apply_archive_outcomes(
    repo: AttachmentsRepository, row: Dict[str, Any], new_outcomes: Dict[str, Dict[str, Any]]
) -> Tuple[List[Dict[str, Any]], List[Tuple[str, Dict[str, Any]]]]:
    """Count members' final outcomes on their zip, then move the zip on.

    The caller holds the zip row's lock, so concurrent members serialize
    and exactly one sees the last outcome land. A member already counted (a
    redelivered task) is not counted again. The members whose slots this
    freed are stamped as dispatched; the caller dispatches them, and
    publishes the events, once the transaction commits.

    Args:
        repo: Repository on the transaction holding the lock.
        row: The zip's locked row.
        new_outcomes: Member handle to ``{"status": "ok", "token_count": n}``
            or ``{"status": "failed", "reason": text}``.

    Returns:
        The members to dispatch, and the zip's events as ``(type, payload)``
        pairs: progress, or completion when the last member landed.
    """
    archive = _archive_state(row)
    if archive is None:
        return [], []
    planned = archive.get("planned") or []
    known = {m["attachment_id"] for m in planned}
    outcomes = dict(archive.get("outcomes") or {})
    for handle, outcome in new_outcomes.items():
        if handle in known:
            outcomes.setdefault(str(handle), outcome)
    archive = {**archive, "outcomes": outcomes}
    if len(outcomes) >= len(planned):
        completed = _finish_archive(repo, row, archive)
        return [], [
            ("attachment.progress", _archive_progress_event(row, _ARCHIVE_MEMBERS_DONE_PROGRESS, "storing")),
            ("attachment.completed", completed),
        ]
    to_dispatch = _members_to_dispatch(archive)
    archive = _stamp_dispatched(archive, to_dispatch)
    repo.update(str(row["id"]), row["user_id"], {"metadata": {**row["metadata"], "archive": archive}})
    span = _ARCHIVE_MEMBERS_DONE_PROGRESS - _ARCHIVE_UNPACKED_PROGRESS
    current = _ARCHIVE_UNPACKED_PROGRESS + int(span * len(outcomes) / len(planned))
    return to_dispatch, [("attachment.progress", _archive_progress_event(row, current, "processing"))]


def _count_archive_member_outcome(
    user: str, member_info: Dict[str, Any], outcome: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """Count one member's final outcome on its zip and report the zip's progress.

    Args:
        user: The uploader.
        member_info: The member's task payload.
        outcome: ``{"status": "ok", "token_count": n}`` or
            ``{"status": "failed", "reason": text}``.

    Returns:
        The members whose slots this freed, stamped as dispatched, for the
        caller to dispatch.
    """
    parent_id = (member_info.get("metadata") or {}).get("parent_attachment_id")
    with db_session() as conn:
        repo = AttachmentsRepository(conn)
        row = repo.get_for_update(str(parent_id), user) if parent_id else None
        if row is None:
            return []
        to_dispatch, events = _apply_archive_outcomes(repo, row, {str(member_info["attachment_id"]): outcome})
    _publish_archive_events(user, row, events)
    return to_dispatch


def _dispatch_archive_members(members: List[Dict[str, Any]], user: str) -> None:
    """Dispatch members already stamped as dispatched, failing any that cannot be queued.

    A member is stamped before its dispatch (the stamp commits with the
    zip's bookkeeping), so a dispatch that raises would otherwise leave it
    stamped with no task behind it until the reconciler's timeout. Each
    dispatch is tried twice; a member that still cannot be queued is
    failed with the reason, which frees its slot for the next member (also
    dispatched here) or completes the zip.

    Args:
        members: The members' task payloads.
        user: The uploader.
    """
    pending = list(members)
    while pending:
        member = pending.pop(0)
        error: Optional[Exception] = None
        for _attempt in range(2):
            try:
                _dispatch_archive_member(member, user)
                error = None
                break
            except Exception as exc:
                error = exc
        if error is None:
            continue
        logging.error(
            f"Could not queue archive member {member.get('metadata', {}).get('archive_path')}: "
            f"{_failure_log_text(error)}",
            extra={"user": user},
        )
        reason = "Could not be queued for processing."
        record_attachment_failure(user, member, reason)
        pending.extend(
            _count_archive_member_outcome(
                user, member, {"status": "failed", "reason": reason[:_ARCHIVE_FAILURE_REASON_CHARS]}
            )
        )


def _record_archive_member_outcome(user: str, member_info: Dict[str, Any], outcome: Dict[str, Any]) -> None:
    """Count one member's final outcome on its zip, then dispatch and report.

    Args:
        user: The uploader.
        member_info: The member's task payload.
        outcome: ``{"status": "ok", "token_count": n}`` or
            ``{"status": "failed", "reason": text}``.
    """
    _dispatch_archive_members(_count_archive_member_outcome(user, member_info, outcome), user)


def _archive_event_scope(row: Dict[str, Any]) -> Dict[str, str]:
    """The SSE scope of a zip's events: its upload handle, which the browser tracks."""
    return {"kind": "attachment", "id": str(row.get("legacy_mongo_id") or row["id"])}


def _publish_archive_events(user: str, row: Dict[str, Any], events: List[Tuple[str, Dict[str, Any]]]) -> None:
    """Report a zip's progress or completion to the browser."""
    scope = _archive_event_scope(row)
    for kind, payload in events:
        publish_user_event(user, kind, payload, scope=scope)


def sweep_stuck_archive_members(
    conn: Any, *, timeout_seconds: int
) -> Tuple[int, List[Tuple[Dict[str, Any], str]], List[Tuple[str, str, Dict[str, Any], Dict[str, str]]]]:
    """Fail zip members queued longer than the timeout without an outcome.

    A member whose task was lost (a broker loss, a crash between the commit
    and the dispatch) would leave its zip processing forever. Each one past
    ``timeout_seconds`` since its dispatch, whose task holds no live lease
    (a running task heartbeats its lease, however long the parse takes),
    gets a failure row and a failed
    outcome with the reason; that frees its slot for the next member, or
    completes the zip with honest counts. Runs in the reconciler's
    transaction; zips a member task holds right now are left to the next
    tick.

    Args:
        conn: The reconciler sweep's connection.
        timeout_seconds: ``ATTACHMENT_ARCHIVE_MEMBER_TIMEOUT``.

    Returns:
        The number of members failed, the members to dispatch as
        ``(member_info, user)`` and the events to publish as
        ``(user, type, payload, scope)``, both for after the commit.
    """
    repo = AttachmentsRepository(conn)
    cutoff = _archive_now() - datetime.timedelta(seconds=timeout_seconds)
    minutes = max(1, round(timeout_seconds / 60))
    reason = f"Not processed within {minutes} minutes."
    failed = 0
    dispatches: List[Tuple[Dict[str, Any], str]] = []
    events: List[Tuple[str, str, Dict[str, Any], Dict[str, str]]] = []
    for row in repo.find_and_lock_processing_archives():
        archive = _archive_state(row) or {}
        outcomes = archive.get("outcomes") or {}
        stamps = archive.get("dispatched_at") or {}
        stuck = []
        for member in archive.get("planned") or []:
            stamp = stamps.get(member["attachment_id"])
            if member["attachment_id"] in outcomes or not stamp:
                continue
            try:
                stale = datetime.datetime.fromisoformat(stamp) < cutoff
            except (TypeError, ValueError):
                stale = True
            if stale:
                stuck.append(member)
        if stuck:
            from docsgpt.storage.db.repositories.idempotency import IdempotencyRepository

            running = IdempotencyRepository(conn).live_lease_keys(
                [_archive_member_task_key(m["attachment_id"]) for m in stuck]
            )
            stuck = [m for m in stuck if _archive_member_task_key(m["attachment_id"]) not in running]
        if not stuck:
            continue
        user = row["user_id"]
        for member in stuck:
            _write_attachment_failure_row(repo, user, member, _failure_metadata(member, reason))
        to_dispatch, zip_events = _apply_archive_outcomes(
            repo, row, {m["attachment_id"]: {"status": "failed", "reason": reason} for m in stuck}
        )
        failed += len(stuck)
        dispatches.extend((member, user) for member in to_dispatch)
        scope = _archive_event_scope(row)
        events.extend((user, kind, payload, scope) for kind, payload in zip_events)
    return failed, dispatches, events


def _member_failure_reason(error: Any, filename: Optional[str] = None) -> str:
    """A member's failure reason as the zip records it: short, one line.

    The zip's index is the model's view of the archive, so an exception
    becomes the user-safe message a single failed file gets; its own text
    (paths, parser internals, sometimes the file's bytes) stays in the logs.
    A reason given as text is already curated (the poison guard's, the
    reconciler's) and is kept.

    Args:
        error: The exception, or a curated reason.
        filename: The member's filename, named in the unsupported-type message.

    Returns:
        The reason, at most ``_ARCHIVE_FAILURE_REASON_CHARS`` long.
    """
    if isinstance(error, BaseException):
        text = attachment_failure(error, filename)["error"]
    else:
        text = " ".join(str(error).split())
    return (text or ATTACHMENT_FAILURE_MESSAGES["processing_failed"])[:_ARCHIVE_FAILURE_REASON_CHARS]


def archive_member_worker(self, member_info: Dict[str, Any], user: str) -> Dict[str, Any]:
    """Parse one member of a zip attachment, then count it on the zip.

    The member is parsed like any upload but silently: the browser tracks
    only the zip. A failure is counted only once it is final (not retried,
    or out of retries), with its reason, so one bad file never holds the
    zip back and a transient one is not reported as lost.

    Args:
        self: The Celery task, for its retry state.
        member_info: ``filename``, ``attachment_id`` (the member's handle),
            ``path`` and ``metadata`` (``parent_attachment_id``,
            ``archive_path``, ``archive_index``).
        user: The uploader.

    Returns:
        The member's handle and outcome.

    Raises:
        Exception: The parse failed and Celery will retry it.
    """
    try:
        result = _single_attachment_worker(_SilentTask(), member_info, user, emit_events=False)
    except Exception as exc:
        if not _is_final_attempt(self, exc):
            raise
        logging.warning(
            f"Archive member {member_info.get('metadata', {}).get('archive_path')} could not be parsed: "
            f"{_failure_log_text(exc)}",
            extra={"user": user},
        )
        outcome = {"status": "failed", "reason": _member_failure_reason(exc, member_info.get("filename"))}
    else:
        outcome = {"status": "ok", "token_count": int(result.get("token_count") or 0)}
        metadata = result.get("metadata") or {}
        if incomplete_ocr(metadata):
            outcome["ocr_partial"] = True
        if warning := metadata.get("ocr_language_warning"):
            outcome["ocr_language_warning"] = warning
    _record_archive_member_outcome(user, member_info, outcome)
    return {"attachment_id": str(member_info["attachment_id"]), **outcome}


def record_archive_member_failure(user: str, member_info: Dict[str, Any], error: Any) -> None:
    """Fail a member whose task never got to (the poison guard), so its zip completes.

    Args:
        user: The uploader.
        member_info: The member's task payload.
        error: Why it failed.
    """
    record_attachment_failure(user, member_info, error)
    reason = _member_failure_reason(error, member_info.get("filename"))
    _record_archive_member_outcome(user, member_info, {"status": "failed", "reason": reason})


def _claim_archive_row(
    user: str,
    file_info: Dict[str, Any],
    metadata: Dict[str, Any],
    size: Optional[int],
    content_hash: Optional[str],
) -> Dict[str, Any]:
    """Create or refresh the zip's own row before its members are stored.

    A retried zip keeps the bookkeeping of the run before it, so members
    already counted stay counted.

    Args:
        user: The uploader.
        file_info: The zip's task payload.
        metadata: The zip's upload metadata (with its content hash).
        size: The zip's size in bytes.
        content_hash: sha256 of the zip's bytes.

    Returns:
        The zip's row as written.
    """
    attachment_id = str(file_info["attachment_id"])
    fields: Dict[str, Any] = {
        "filename": file_info["filename"],
        "upload_path": file_info["path"],
        "mime_type": "application/zip",
        **({"size": size} if size is not None else {}),
        **({"content_hash": content_hash} if content_hash else {}),
    }
    processing = {**metadata, "extraction": {"status": "processing", "parser": "archive"}}
    with db_session() as conn:
        repo = AttachmentsRepository(conn)
        existing = repo.get_by_legacy_id(attachment_id, user)
        if existing is None:
            return repo.create(
                user,
                fields["filename"],
                fields["upload_path"],
                mime_type="application/zip",
                size=size,
                content=None,
                token_count=None,
                metadata=processing,
                legacy_mongo_id=attachment_id,
                content_hash=content_hash,
            )
        row = repo.get_for_update(str(existing["id"]), user) or existing
        previous = (row.get("metadata") or {}).get("archive")
        if isinstance(previous, dict):
            processing["archive"] = previous
        repo.update(str(row["id"]), user, {**fields, "metadata": processing})
        return {**row, **fields, "metadata": processing}


def _start_archive_members(
    user: str,
    parent_id: str,
    planned: List[Dict[str, Any]],
    expansion: Any,
) -> None:
    """Record the zip's members and hand the first window of them to the workers.

    Members a previous run of this zip already counted keep their outcomes
    and are not dispatched again. A zip with nothing to parse (or whose
    members were all counted) completes here.

    Args:
        user: The uploader.
        parent_id: The zip row's PG id.
        planned: The members' task payloads, in archive order.
        expansion: The ``ArchiveExpansion``, for the skipped members.
    """
    handles = {m["attachment_id"] for m in planned}
    completed: Optional[Dict[str, Any]] = None
    to_dispatch: List[Dict[str, Any]] = []
    with db_session() as conn:
        repo = AttachmentsRepository(conn)
        row = repo.get_for_update(parent_id, user)
        if row is None:
            return
        previous = _archive_state(row) or {}
        outcomes = {h: o for h, o in (previous.get("outcomes") or {}).items() if h in handles}
        archive = {
            "status": "processing",
            "members": len(planned),
            "planned": planned,
            "outcomes": outcomes,
            "dispatched_at": {
                h: t for h, t in (previous.get("dispatched_at") or {}).items() if h in handles and h not in outcomes
            },
            "skipped": [{"archive_path": s.archive_path, "reason": s.reason} for s in expansion.skipped],
            "skipped_count": expansion.skipped_count,
            "total_bytes": expansion.total_bytes,
        }
        if len(outcomes) >= len(planned):
            completed = _finish_archive(repo, row, archive)
        else:
            to_dispatch = _members_to_dispatch(archive, resume=True)
            archive = _stamp_dispatched(archive, to_dispatch)
            repo.update(parent_id, user, {"metadata": {**row["metadata"], "archive": archive}})
    _dispatch_archive_members(to_dispatch, user)
    if completed is not None:
        _publish_archive_events(
            user,
            row,
            [
                ("attachment.progress", _archive_progress_event(row, _ARCHIVE_MEMBERS_DONE_PROGRESS, "storing")),
                ("attachment.completed", completed),
            ],
        )


def _record_archive_failure(user: str, file_info: Dict[str, Any], parent_id: Optional[str], error: Any) -> None:
    """Mark the zip failed without losing its members' bookkeeping.

    Before the zip has a row this is the ordinary failure row. After, only
    ``metadata.extraction`` changes, so a retry resumes the members already
    counted.
    """
    if parent_id is None:
        record_attachment_failure(user, file_info, error, parser="archive")
        return
    try:
        with db_session() as conn:
            repo = AttachmentsRepository(conn)
            row = repo.get_for_update(parent_id, user)
            if row is None:
                return
            extraction = {"status": "failed", "parser": "archive", "truncated": False, "error": str(error)[:1024]}
            repo.update(parent_id, user, {"metadata": {**(row.get("metadata") or {}), "extraction": extraction}})
    except Exception:
        logging.error(
            f"Failed to record failure for archive {file_info.get('attachment_id')}",
            extra={"user": user},
            exc_info=True,
        )


def record_archive_task_failure(user: str, file_info: Dict[str, Any], error: Any) -> None:
    """Fail a zip whose own task never got to (the poison guard), keeping its members.

    A zip that already has its row keeps ``metadata.archive``, so members
    still in flight are counted and can complete it; only
    ``metadata.extraction`` is marked failed. Never raises.

    Args:
        user: The uploader.
        file_info: The zip's task payload.
        error: Why it failed.
    """
    parent_id: Optional[str] = None
    try:
        with db_readonly() as conn:
            row = AttachmentsRepository(conn).get_by_legacy_id(str(file_info.get("attachment_id")), user)
        parent_id = str(row["id"]) if row else None
    except Exception:
        logging.error(
            f"Failed to look up archive {file_info.get('attachment_id')}", extra={"user": user}, exc_info=True
        )
    _record_archive_failure(user, file_info, parent_id, error)


def _archive_attachment_worker(self, file_info, user):
    """Unpack a zip attachment and fan its members out to their own tasks.

    The zip keeps its own row as an index (``metadata.archive`` and a short
    text listing, never the compressed bytes). Each member is stored next to
    the other uploads and parsed like one by its own ``store_archive_member``
    task, in its own row linked by ``metadata.parent_attachment_id`` /
    ``archive_path`` / ``archive_index``; members load in archive order after
    the zip wherever the zip is attached
    (``AttachmentsRepository.list_for_planning`` / ``expand_archives``).
    At most ``ATTACHMENT_ARCHIVE_PARALLELISM`` members of one zip are queued
    at a time; each one that finishes queues the next. The zip completes
    (its ``attachment.completed`` event, which the composer waits for) when
    the last member has an outcome. Members with no parser that are not
    text are skipped, like every member the limits leave out, with a reason
    recorded on the zip. Only the zip reports SSE progress: the browser
    shows the zip as one file.

    Args:
        self: The Celery task, for progress updates.
        file_info: The zip's ``filename``, ``attachment_id``, ``path``,
            ``metadata``.
        user: The uploader.

    Returns:
        The zip's summary. Its members are still being parsed unless the
        zip had none.

    Raises:
        AttachmentRejectedError: The file is not a readable zip or is a zip bomb.
    """
    from docsgpt.parser.attachment_archive import ArchiveLimits, ArchiveRejectedError, expand_archive
    from docsgpt.parser.file.constants import attachment_extension
    from docsgpt.upload_limits import UnsupportedUploadTypeError, enforce_parseable_attachment, looks_like_text

    filename = file_info["filename"]
    attachment_id = file_info["attachment_id"]
    relative_path = file_info["path"]
    metadata = file_info.get("metadata", {}) or {}
    scope = {"kind": "attachment", "id": str(attachment_id)}
    parent_id: Optional[str] = None

    with db_readonly() as conn:
        existing = AttachmentsRepository(conn).get_by_legacy_id(str(attachment_id), user)
    existing_archive = ((existing or {}).get("metadata") or {}).get("archive")
    if isinstance(existing_archive, dict) and existing_archive.get("status") == "complete":
        # A redelivery of a zip that already completed: its members are
        # parsed and counted, so there is nothing to redo.
        return {
            "filename": filename,
            "path": relative_path,
            "token_count": existing.get("token_count"),
            "attachment_id": attachment_id,
            "mime_type": "application/zip",
            "metadata": existing.get("metadata"),
        }

    publish_user_event(
        user, "attachment.queued", {"attachment_id": str(attachment_id), "filename": filename}, scope=scope
    )
    work_dir = tempfile.mkdtemp(prefix="docsgpt-archive-")
    try:
        self.update_state(state="PROGRESS", meta={"current": 10})
        storage = StorageCreator.get_storage()
        limits = ArchiveLimits.from_settings()
        fingerprint: Dict[str, Any] = {}
        file_extractor = get_default_file_extractor(
            ocr_enabled=settings.OCR_ATTACHMENTS_ENABLED,
            pdf_text_fast_path=settings.ATTACHMENT_PDF_TEXT_FAST_PATH,
        )
        parser_suffixes = set(file_extractor)

        def _accept(member_name: str, read_head) -> bool:
            # The upload rule (enforce_parseable_attachment) on the member's
            # head, before it is unpacked: unsupported members never count
            # toward the zip's file and byte limits.
            return attachment_extension(member_name) in parser_suffixes or looks_like_text(read_head())

        def _expand(local_path: str, **kwargs):
            fingerprint.update(_attachment_fingerprint(local_path, filename))
            return expand_archive(local_path, work_dir, limits, accept=_accept)

        try:
            expansion = storage.process_file(relative_path, _expand)
        except ArchiveRejectedError as exc:
            code = "too_large" if exc.reason == "zip_bomb" else "archive_unreadable"
            raise AttachmentRejectedError(str(exc), code=code) from exc

        content_hash = fingerprint.get("content_hash")
        base_metadata = {**metadata, **({"content_hash": content_hash} if content_hash else {})}
        # The zip's row first, so its members can name it.
        parent = _claim_archive_row(user, file_info, base_metadata, fingerprint.get("size"), content_hash)
        parent_id = str(parent["id"])

        attachments_dir = os.path.dirname(os.path.dirname(relative_path))
        planned: List[Dict[str, Any]] = []
        total = len(expansion.members) or 1
        for index, member in enumerate(expansion.members):
            current = 10 + int((_ARCHIVE_UNPACKED_PROGRESS - 10) * index / total)
            self.update_state(state="PROGRESS", meta={"current": current, "status": "Unpacking"})
            publish_user_event(
                user,
                "attachment.progress",
                {"attachment_id": str(attachment_id), "filename": filename, "current": current, "stage": "processing"},
                scope=scope,
            )
            try:
                enforce_parseable_attachment(member.local_path, member.filename, parser_suffixes)
            except UnsupportedUploadTypeError:
                expansion.skip(member.archive_path, "unsupported_type")
                continue
            handle = _archive_member_handle(attachment_id, index, member.archive_path)
            member_path = f"{attachments_dir}/{handle}/{safe_filename(member.filename)}"
            with open(member.local_path, "rb") as member_bytes:
                storage_metadata = storage.save_file(member_bytes, member_path) or {}
            planned.append(
                {
                    "filename": member.filename,
                    "attachment_id": handle,
                    "path": member_path,
                    "metadata": {
                        **(storage_metadata if isinstance(storage_metadata, dict) else {}),
                        "parent_attachment_id": parent_id,
                        "archive_path": member.archive_path,
                        "archive_index": index,
                    },
                    # Whoever pays for the zip's OCR pays for each member's.
                    **{key: file_info[key] for key in _ATTACHMENT_BILLING_KEYS if file_info.get(key)},
                }
            )

        self.update_state(state="PROGRESS", meta={"current": _ARCHIVE_UNPACKED_PROGRESS, "status": "Parsing files"})
        _start_archive_members(user, parent_id, planned, expansion)
        return {
            "filename": filename,
            "path": relative_path,
            "attachment_id": attachment_id,
            "mime_type": "application/zip",
            "members": len(planned),
        }
    except Exception as e:
        logging.error(f"Error unpacking archive {filename}: {_failure_log_text(e)}", extra={"user": user})
        _record_archive_failure(user, file_info, parent_id, e)
        publish_user_event(
            user,
            "attachment.failed",
            {"attachment_id": str(attachment_id), "filename": filename, **attachment_failure(e, filename)},
            scope=scope,
        )
        raise
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def parse_document_worker(self, artifact_id, parent, user_id, options):
    """Thin Celery-task wrapper; delegates to the process-agnostic ``run_parse_document``."""
    return run_parse_document(artifact_id, parent, user_id, options)


@contextmanager
def _resuming_ocr(user_id: Optional[str], data: bytes) -> Iterator[None]:
    """Let a document's OCR resume from, and add to, the pages kept for these bytes (``parse_cache.keeping_pages``).

    For ``read_document``: the record is the one an ingest of the same bytes
    by the same user reads and writes, so a scan whose OCR either of them
    left unfinished (no allowance, a rate limit) is finished by the other
    without paying for a page twice. The parse holds the file's lock
    (``ParseLock``) when it is free, as an ingest's does; when another parse
    holds it this one goes ahead at once: a chat does not wait for an ingest.

    Args:
        user_id: Whose parse cache; none, or the cache off, changes nothing.
        data: The document's bytes.
    """
    from docsgpt.parser import parse_cache

    if not user_id or not parse_cache.cache_enabled():
        yield
        return
    content_sha256 = hashlib.sha256(data).hexdigest()
    lock = parse_cache.ParseLock(str(user_id), content_sha256)
    lock.acquire()
    try:
        with parse_cache.keeping_pages(parse_cache.ParseCache(str(user_id)), content_sha256):
            yield
    finally:
        lock.release()


def run_parse_document(artifact_id, parent, user_id, options):
    """Parse an input artifact's bytes to a shaped result; runnable inline OR on the parsing queue.

    Security: the artifact is re-resolved through the run-scoped gate here (never trusting a
    raw storage path) so authz is enforced independently, in addition to the pre-enqueue check
    in the tool. ``read_document`` calls this directly (in-process) when it already runs inside a
    Celery worker; the web process dispatches ``parse_document`` to the parsing queue, which lands
    here via ``parse_document_worker``.
    """
    from docsgpt.agents.tools.artifact_ref import resolve_artifact_id
    from docsgpt.parser.document_reader import bound_parse_payload, parse_document_bytes

    options = options or {}
    parent = parent or {}
    conversation_id = parent.get("conversation_id")
    workflow_run_id = parent.get("workflow_run_id")
    if conversation_id is None and workflow_run_id is None:
        return {"status": "error", "error": "parse_document requires a conversation_id or workflow_run_id."}

    # Re-resolve through the parent-scoped gate so a forged/cross-run id is rejected
    # here too; resolve a short ref to an id within this parent only.
    try:
        with db_readonly() as conn:
            repo = ArtifactsRepository(conn)
            resolved_id = resolve_artifact_id(
                repo, artifact_id, conversation_id=conversation_id, workflow_run_id=workflow_run_id
            )
            artifact = (
                repo.get_artifact_in_parent(
                    resolved_id, conversation_id=conversation_id, workflow_run_id=workflow_run_id
                )
                if resolved_id is not None
                else None
            )
            if artifact is None:
                return {"status": "error", "error": f"input artifact {artifact_id} not found in this conversation/run."}
            version = repo.get_version(resolved_id, artifact["current_version"])
    except Exception:
        logging.error("run_parse_document: failed to resolve input artifact", exc_info=True)
        return {"status": "error", "error": f"failed to load input artifact {artifact_id}."}

    if not version or not version.get("storage_path"):
        return {"status": "error", "error": f"input artifact {artifact_id} has no stored content."}

    display_name = version.get("filename") or artifact.get("title") or str(resolved_id)
    filename = safe_filename(display_name)
    try:
        data = StorageCreator.get_storage().get_file(version["storage_path"]).read()
    except Exception:
        logging.error("run_parse_document: failed to read input artifact bytes", exc_info=True)
        return {"status": "error", "error": f"failed to read input artifact {artifact_id}."}

    # Parse returns the FULL content (no max_chars/window here) so the persisted artifact is the
    # complete parse; all view-bounding is applied by ``bound_parse_payload`` below.
    # Inline, the chat or run that called read_document already bills its OCR. On the
    # parsing queue it bills the run that queued the parse, whose billing rides in the
    # task's options (payer, kind, workspace, request); a parse queued without one
    # bills the user the tool ran for. Either way it is held to the payer's limits.
    billing = ExitStack()
    if current_run_billing() is None:
        carried = carried_billing(options.get("billing"))
        if carried is not None:
            billing.enter_context(_chat_ocr_billed(
                carried.payer, kind=carried.kind or "chat", team_id=carried.team_id, request_id=carried.request_id,
                agent_id=carried_agent_id(options.get("billing")),
            ))
        else:
            billing.enter_context(_chat_ocr_billed(payer_for(user_id)))
    if options.get("output") == "lines":
        # A workflow's numbered document text (file_passing: lines). Returned
        # whole: the caller fails the node rather than cut it, and it is
        # bounded by the parse byte cap. Never persisted as an artifact.
        from docsgpt.parser import document_lines

        with billing, _resuming_ocr(user_id, data):
            lines = document_lines.extract_document_lines(data, display_name, mime_type=version.get("mime_type"))
        if lines.get("error"):
            return {"status": "error", "error": lines["error"]}
        # Pages OCR was refused for are missing from the lines: said, so the caller does not keep them.
        skipped = {"ocr_skipped": lines["ocr_skipped"]} if lines.get("ocr_skipped") else {}
        return {"status": "ok", "lines": lines["lines"], "tables": lines["tables"], **skipped}

    with billing, _resuming_ocr(user_id, data):
        result = parse_document_bytes(
            data,
            filename,
            output=options.get("output", "markdown"),
            ocr=options.get("ocr", "auto"),
            pages=options.get("pages"),
            engine=options.get("engine", "auto"),
            include_tables=bool(options.get("include_tables", True)),
        )
    if result.get("error"):
        return {
            "status": "error", "error": result["error"],
            **({"code": result["code"]} if result.get("code") else {}),
        }

    payload = {"status": "ok", **result}
    if options.get("persist"):
        # Persist the FULL shaped result by reference (bytes live in the artifact); only the
        # bounded view computed below rides back through the Redis result backend.
        artifact_ref = _persist_parse_result(result, display_name, user_id, parent, options)
        if isinstance(artifact_ref, dict) and artifact_ref.get("error"):
            payload["artifact_error"] = artifact_ref["error"]
        elif artifact_ref is not None:
            payload["artifact"] = artifact_ref
    # Bound the Redis-backed VIEW across all shapes: content is capped by max_chars (else the
    # default head+tail window), chunks are count/length-capped, and structured (needed for
    # json_schema validation) rides back as-is. The FULL result already lives in the artifact.
    payload = bound_parse_payload(payload, max_chars=options.get("max_chars"))
    return payload


def _persist_parse_result(result, title, user_id, parent, options):
    """Persist the full shaped parse result as an owner/parent-scoped ``data`` artifact; return its ref."""
    from docsgpt.sandbox.artifacts_capture import QuotaExceeded, persist_new_artifact

    try:
        data = json.dumps(result).encode("utf-8")
    except (TypeError, ValueError):
        logging.error("parse_document_worker: parse result is not JSON-serializable", exc_info=True)
        return {"error": "parse result is not JSON-serializable."}
    base = safe_filename(title) or "document"
    filename = f"{base}.parsed.json"
    try:
        return persist_new_artifact(
            user_id=user_id,
            kind="data",
            data=data,
            filename=filename,
            mime_type="application/json",
            title=f"{title} (parsed)",
            conversation_id=parent.get("conversation_id"),
            workflow_run_id=parent.get("workflow_run_id"),
            message_id=parent.get("message_id"),
            produced_by={"tool": "read_document", "action": "read_document", "tool_id": options.get("tool_id")},
        )
    except QuotaExceeded as exc:
        return {"error": str(exc)}


def agent_webhook_worker(self, agent_id, payload):
    """Process the webhook payload for an agent.

    Raises on failure so the task ends ``FAILURE``: Celery treats a
    returned dict as success. A quota refusal and a run past
    ``WEBHOOK_RUN_TIMEOUT`` are returned, with their own ``status``; a run a
    limit stopped mid-way returns the same status, with what it did. The
    payer's allowance is ``agent_paused`` with only the paused message (the
    caller reads it by task id), the agent's own limit ``quota_exceeded``.
    A run that ended with any other error (a failed stream, a refused tool
    it needed) returns ``failed`` with its ``error_type`` and ``error``, and
    what it did under ``result``.
    """
    self.update_state(state="PROGRESS", meta={"current": 1})
    try:
        with db_readonly() as conn:
            repo = AgentsRepository(conn)
            agent_config = None
            if looks_like_uuid(str(agent_id)):
                # Access without user scoping — webhooks authenticate via
                # the incoming token, not a user context.
                from sqlalchemy import text as sql_text
                from docsgpt.storage.db.repositories.agents import agent_row_to_dict
                result = conn.execute(
                    sql_text("SELECT * FROM agents WHERE id = CAST(:id AS uuid)"),
                    {"id": str(agent_id)},
                )
                agent_config = agent_row_to_dict(result.fetchone())
            if agent_config is None:
                agent_config = repo.get_by_legacy_id(str(agent_id))
            from docsgpt.api.owner_pause import outside_access_refusal

            # Queued before the owner or payer was deactivated (or before a
            # team agent lost its payer): it is refused like key traffic.
            refusal = outside_access_refusal(conn, agent_config) if agent_config else None
        if not agent_config:
            raise ValueError(f"Agent with ID {agent_id} not found.")
        if refusal is not None:
            logging.info("Webhook skipped for agent %s: %s", agent_id, refusal.code)
            return {"status": refusal.code, "error": refusal.message}
        # Unescaped, so the model (and a prompt-injection check) reads non-ASCII text as written.
        input_data = json.dumps(payload, ensure_ascii=False)
    except Exception as e:
        logging.error(f"Error processing agent webhook: {e}", exc_info=True)
        raise
    self.update_state(state="PROGRESS", meta={"current": 50})
    from celery.exceptions import SoftTimeLimitExceeded

    # A webhook run has no row until it ends: mark it for Activity › Now.
    owner_id = agent_config.get("user_id")
    run_id = getattr(getattr(self, "request", None), "id", None)
    # Walks the whole payload, which can be tens of thousands of characters.
    retrieval_query = _webhook_retrieval_query(payload)
    _mark_webhook_run(
        owner_id, run_id, agent_config, started=True,
        summary=retrieval_query[:_WEBHOOK_SUMMARY_MAX_CHARS],
    )
    try:
        # Shared headless path with the scheduler; approval-gated tools auto-deny.
        from docsgpt.agents.headless_runner import run_agent_headless
        from docsgpt.api.owner_pause import PAUSED_CODE, PAUSED_MESSAGE
        from docsgpt.quotas.pause import PAYER_OUT_OF_ALLOWANCE
        from docsgpt.quotas.payer import published_access_payer
        from docsgpt.quotas.run_limits import RUN_LIMIT_ERROR_TYPES
        from docsgpt.quotas.service import QuotaExceeded, QuotaExceededError

        outcome = run_agent_headless(
            agent_config,
            input_data,
            retrieval_query=retrieval_query,
            tool_allowlist=_webhook_tool_allowlist(agent_config),
            endpoint="webhook",
            request_id=run_id,
            payer=published_access_payer(agent_config),
            run_kind="published",
        )
        result = {
            "answer": outcome.get("answer", ""),
            "sources": outcome.get("sources", []),
            "tool_calls": outcome.get("tool_calls", []),
            "thought": outcome.get("thought", ""),
            # What the run's model calls used, as ``/v1`` reports a chat's usage.
            "prompt_tokens": int(outcome.get("prompt_tokens") or 0),
            "generated_tokens": int(outcome.get("generated_tokens") or 0),
        }
        if outcome.get("error_type") in RUN_LIMIT_ERROR_TYPES:
            # Stopped mid-run by the payer's allowance or the agent's limit: what it did is kept.
            logging.warning(
                f"Webhook run for agent {agent_id} stopped by a limit", extra={"agent_id": agent_id}
            )
            # The payer's allowance reads as a pause, as before the run.
            status = PAUSED_CODE if outcome.get("error_type") == PAYER_OUT_OF_ALLOWANCE else "quota_exceeded"
            return {"status": status, "error": outcome.get("error"), "result": result}
        if isinstance(outcome.get("waiting"), dict):
            # The workflow stopped at an Ask a Person step and was saved waiting: the
            # task ends cleanly. The run goes on in the app once someone answers;
            # its result is then on the workflow run, not on this task.
            from docsgpt.person_requests.chat import waiting_view

            logging.info(f"Webhook run for agent {agent_id} waits for an answer", extra={"agent_id": agent_id})
            return {"status": "waiting", "result": result, "waiting": waiting_view(outcome["waiting"])}
        if outcome.get("error_type"):
            # The run returned rather than raised, but did not do its job (a failed stream, a refused
            # tool it needed): failed, as the scheduler records it, with what it did kept.
            logging.warning(
                f"Webhook run for agent {agent_id} failed: {outcome.get('error_type')}", extra={"agent_id": agent_id}
            )
            return {
                "status": "failed",
                "error_type": outcome["error_type"],
                "error": outcome.get("error"),
                "result": result,
            }
    except QuotaExceededError as e:
        # Returned, not raised: retrying cannot succeed before the quota resets.
        logging.warning(
            f"Webhook skipped for agent {agent_id}: {e}", extra={"agent_id": agent_id}
        )
        if isinstance(getattr(e, "exceeded", None), QuotaExceeded):
            # The payer's allowance: the caller reads this by task id, so it
            # learns only that the agent is paused, never whose numbers.
            return {"status": PAUSED_CODE, "error": PAUSED_MESSAGE}
        # The agent's own limit, whose message is about the agent.
        return {"status": "quota_exceeded", "error": str(e)}
    except SoftTimeLimitExceeded:
        logging.warning(
            f"Webhook run for agent {agent_id} exceeded WEBHOOK_RUN_TIMEOUT", extra={"agent_id": agent_id}
        )
        return {"status": "timeout", "error": "The run exceeded WEBHOOK_RUN_TIMEOUT and was stopped."}
    except Exception as e:
        logging.error(f"Error running agent logic: {e}", exc_info=True)
        raise
    else:
        logging.info(
            f"Webhook processed for agent {agent_id}", extra={"agent_id": agent_id}
        )
        return {"status": "success", "result": result}
    finally:
        _mark_webhook_run(owner_id, run_id, agent_config, started=False)
        self.update_state(state="PROGRESS", meta={"current": 100})


# How much of a webhook run's text its Activity marker keeps for the Logs row.
_WEBHOOK_SUMMARY_MAX_CHARS = 200


def _mark_webhook_run(
    owner_id: Any, run_id: Any, agent_config: dict, *, started: bool, summary: Optional[str] = None
) -> None:
    """Add or remove a webhook run's Activity marker and tell open pages.

    Best-effort: a failure here never touches the run.

    Args:
        owner_id: The agent's owner, whose Activity lists the run.
        run_id: The Celery task id.
        agent_config: The agent row.
        started: True when the run starts, False when it ends.
        summary: What the run is about (the payload's human-written text),
            shown on its Logs row while it runs.
    """
    if not owner_id or not run_id:
        return
    try:
        from docsgpt.activity.flags import mark_run_finished, mark_run_started
        from docsgpt.events.publisher import publish_user_event

        if started:
            mark_run_started(
                str(owner_id),
                str(run_id),
                {
                    "kind": "webhook",
                    "agent_id": str(agent_config.get("id") or ""),
                    "agent_name": agent_config.get("name"),
                    "summary": summary,
                },
                ttl_seconds=int(settings.WEBHOOK_RUN_TIMEOUT) + 60,
            )
        else:
            mark_run_finished(str(owner_id), str(run_id))
        publish_user_event(
            str(owner_id),
            "activity.updated",
            {"kind": "webhook", "run_id": str(run_id), "running": started},
        )
    except Exception:
        logging.exception("webhook: Activity marker update failed for %s", run_id)


# Fields a person writes, in the order they best say what an event is about.
# ``question`` leads: it is what the webhook docs' own examples send.
_WEBHOOK_QUERY_KEYS = (
    "question", "query", "prompt",
    "title", "subject", "summary", "name", "description", "body", "text", "message", "content",
)
_WEBHOOK_QUERY_MAX_CHARS = 2000
# How deep into the payload, and how many items of each list, to look.
_WEBHOOK_QUERY_MAX_DEPTH = 3
_WEBHOOK_QUERY_MAX_ITEMS = 5


def _webhook_retrieval_query(payload: Any) -> str:
    """What a webhook run searches its sources with: the human-written fields, bounded.

    The agent still gets the whole payload as its input; only the search is
    narrowed. Searching with the serialized payload filled the query vector
    with keys, ids, URLs and diffs, and a PR event's 20-35k characters
    OOM-killed a long-context embedder.

    Args:
        payload: The webhook's parsed body (or query arguments).

    Returns:
        str: Distinct text fields (``title``, ``body``, ``message``, ...) from
        the top three levels, one per line; the serialized payload when there
        are none. At most ``_WEBHOOK_QUERY_MAX_CHARS`` characters either way.
    """
    found: List[str] = []

    def collected() -> int:
        return sum(len(text) for text in found)

    def walk(node: Any, depth: int) -> None:
        if depth > _WEBHOOK_QUERY_MAX_DEPTH or collected() >= _WEBHOOK_QUERY_MAX_CHARS:
            return
        if isinstance(node, dict):
            for key in _WEBHOOK_QUERY_KEYS:
                value = node.get(key)
                if isinstance(value, str) and value.strip():
                    found.append(value.strip())
            for value in node.values():
                if isinstance(value, (dict, list)):
                    walk(value, depth + 1)
        elif isinstance(node, list):
            for item in node[:_WEBHOOK_QUERY_MAX_ITEMS]:
                walk(item, depth + 1)

    walk(payload, 0)
    query = "\n".join(dict.fromkeys(found)) or json.dumps(payload, ensure_ascii=False)
    return query[:_WEBHOOK_QUERY_MAX_CHARS]


def _webhook_tool_allowlist(agent_config):
    """Deny-all on approval-gated tools for webhooks (per-agent opt-in is TBD)."""
    return []


def _with_connection_credentials(source_data, connection_id: str, owner: Optional[str] = None):
    """Loader input with the connection's stored keys merged in, or None.

    S3, Reddit and GitHub sources made from a connection keep their keys on
    the connection only, never in ``sources.remote_data``. A JSON string
    stays a JSON string and a dict a dict; any other string (a GitHub
    repository URL) becomes ``{"url": ...}`` next to the keys. An MCP
    sign-in (Linear) gets its ``connection_id`` instead: its tokens stay
    with the MCP client, which renews them. Returns None when the
    connection is gone, needs reconnecting, its connector is turned off, or
    it belongs to someone other than ``owner`` (a source only ever reads
    through its own owner's connection).

    Raises:
        ConnectionUnavailable: ``status="paused"`` for a team's account the
            person who connected it can't use now.
    """
    from docsgpt.connectors import service
    from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository

    with db_readonly() as conn:
        row = ConnectorSessionsRepository(conn).get(str(connection_id))
        enabled = row is not None and service.connector_enabled(conn, row)
    if row is None or not enabled:
        return None
    if owner is not None and str(row.get("user_id")) != str(owner):
        return None
    if (row.get("auth_kind") or "") == "mcp_oauth":
        if service.normalize_status(row) != service.STATUS_CONNECTED:
            return None
        service.ensure_account_usable(None, row)
        credentials = {"connection_id": str(row["id"])}
    else:
        try:
            credentials = service.access_credentials(row)
        except service.ConnectionUnavailable as err:
            if err.status == service.STATUS_PAUSED:
                raise
            return None
    if isinstance(source_data, str):
        try:
            parsed = json.loads(source_data)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            return json.dumps({**parsed, **credentials})
        return {"url": source_data, **credentials}
    return {**dict(source_data or {}), **credentials}


def _require_own_connection(connection_id: Any, owner: str) -> None:
    """Refuse to read a source's files through a connection its owner doesn't own.

    A team's source reads only through the team's own connection and a
    person's only through their own; a task queued with any other (a personal
    connection for a team's source, say) stops before the account is touched.

    Args:
        connection_id: The connection the ingest was asked to read through.
        owner: The source's owner.

    Raises:
        ValueError: The connection is gone or belongs to someone else.
    """
    from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository

    with db_readonly() as conn:
        row = ConnectorSessionsRepository(conn).get(str(connection_id)) if connection_id else None
    if row is None or str(row.get("user_id")) != str(owner):
        raise ValueError("This source can't read through that connection")


def _link_source_to_connection(source_id: str, connection_id: str) -> None:
    """Point a source at the connection it syncs from, and lift any reconnect pause."""
    from sqlalchemy import text as sql_text

    try:
        with db_session() as conn:
            conn.execute(
                sql_text(
                    "UPDATE sources SET connection_id = CAST(:cid AS uuid), "
                    "metadata = metadata - 'sync_state' WHERE id = CAST(:sid AS uuid)"
                ),
                {"cid": str(connection_id), "sid": str(source_id)},
            )
    except Exception:
        logging.warning("Could not link source %s to connection %s", source_id, connection_id, exc_info=True)


# Raised when a connector ingest starts storing something new per file, so
# sources ingested before it re-ingest once. 2: each file's web link.
_CONNECTOR_INGEST_VERSION = 2

#: The ``reason`` on ``source.ingest.failed`` when the provider rejected the connection's sign-in.
CONNECTOR_RECONNECT_REASON = "reconnect"
_CONNECTOR_RECONNECT_MESSAGE = (
    "The connected account's sign-in was rejected, so its files could not be downloaded. "
    "Reconnect the account, then try again."
)


class ConnectorDownloadError(RuntimeError):
    """A connector download got no files because they failed, not because there was nothing to download."""


def _connector_download_losses(download_info: Dict[str, Any]) -> Tuple[int, int]:
    """The ``(files_failed, folders_failed)`` a connector's download summary reports."""
    return int(download_info.get("files_failed") or 0), int(download_info.get("folders_failed") or 0)


def _connector_sync_fingerprint(
    selection_fingerprint: Optional[str], config: Any, *, legacy: bool = False,
) -> Optional[str]:
    """Combine a connector's selection fingerprint with what the source's settings make an ingest write.

    Changing the chunking settings (``incremental.ingest_settings``) changes
    the result, so the next sync re-ingests even when no file changed. So
    does a new ``_CONNECTOR_INGEST_VERSION``. Retrieval settings don't: they
    take effect live and don't change what is ingested.

    Args:
        selection_fingerprint: The loader's fingerprint of the selected files, or ``None``.
        config: The source's ``SourceConfig`` dict (or its JSON), or ``None``.
        legacy: Compute the fingerprint stored before retrieval settings were
            left out (the whole config less ``retrieval.show_links``), which a
            sync still accepts once (``_connector_fingerprint_match``).

    Returns:
        A hex digest, or ``None`` when the loader gave no fingerprint.
    """
    if not selection_fingerprint:
        return None
    if legacy:
        if isinstance(config, str):
            try:
                config = json.loads(config)
            except ValueError:
                # Not JSON: hash the raw string, which still changes when the settings do.
                pass
        if isinstance(config, dict) and isinstance(config.get("retrieval"), dict):
            retrieval = {k: v for k, v in config["retrieval"].items() if k != "show_links"}
            config = {**config, "retrieval": retrieval}
        payload = {"selection": selection_fingerprint, "config": config or {}, "version": _CONNECTOR_INGEST_VERSION}
    else:
        payload = {
            "selection": selection_fingerprint,
            "ingest": incremental.ingest_settings(config),
            "version": _CONNECTOR_INGEST_VERSION,
        }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _connector_fingerprint_match(
    previous: Optional[str], selection_fingerprint: Optional[str], config: Any,
) -> Optional[str]:
    """Which fingerprint of this selection and config a stored one is.

    Args:
        previous: ``remote_data.sync_fingerprint`` as stored.
        selection_fingerprint: The loader's fingerprint of the selection now.
        config: The source's ``SourceConfig`` dict, or ``None``.

    Returns:
        ``"current"``, ``"legacy"`` (stored before retrieval settings were left
        out, for the config as it is now: store the current one), or ``None``
        when it matches neither, so the sync re-ingests.
    """
    current = _connector_sync_fingerprint(selection_fingerprint, config)
    if not previous or not current:
        return None
    if previous == current:
        return "current"
    if previous == _connector_sync_fingerprint(selection_fingerprint, config, legacy=True):
        return "legacy"
    return None


def _connector_selection_unchanged(
    loader: Any, source_config: Dict[str, Any], config: Any, source_id: str, user: str
) -> bool:
    """Whether a connector source's selection matches the fingerprint stored at its last ingest.

    Any doubt (no stored fingerprint, a loader without one, an error reading
    either) answers ``False``, so the sync re-ingests as before.

    Args:
        loader: The connector loader the sync would download with.
        source_config: The stored selection (``file_ids``, ``folder_ids``, ``recursive``).
        config: The source's ``SourceConfig`` dict, or ``None``.
        source_id: The source being synced.
        user: The source's owner.
    """
    try:
        with db_readonly() as conn:
            source = SourcesRepository(conn).get_any(source_id, user)
        remote_data = (source or {}).get("remote_data")
        if isinstance(remote_data, str):
            remote_data = json.loads(remote_data)
        previous = remote_data.get("sync_fingerprint") if isinstance(remote_data, dict) else None
        if not previous:
            return False
        selection_fingerprint = loader.sync_fingerprint(source_config)
        match = _connector_fingerprint_match(previous, selection_fingerprint, config)
    except Exception:
        logging.warning("Could not check source %s for changes; syncing it in full", source_id, exc_info=True)
        return False
    if match == "legacy":
        # Stored before retrieval settings were left out: store it as it is computed now.
        try:
            _save_source_sync_state(
                source_id, fingerprint=_connector_sync_fingerprint(selection_fingerprint, config),
            )
        except Exception:  # noqa: BLE001 - the legacy one still matches next time
            logging.warning("Could not store the fingerprint of source %s again", source_id, exc_info=True)
    return match is not None


def _mark_source_synced(source_id: str, user: str) -> None:
    """Record that a source was synced just now, without changing its index."""
    try:
        with db_session() as conn:
            repo = SourcesRepository(conn)
            source = repo.get_any(source_id, user)
            if source is not None:
                repo.update(str(source["id"]), user, {"date": datetime.datetime.now(datetime.timezone.utc)})
    except Exception:
        logging.warning("Failed to update last_sync for source %s", source_id, exc_info=True)


_UNSET: Any = object()


def _json_object(value: Any) -> Dict[str, Any]:
    """A JSONB column (or its legacy JSON text) as a dict; anything else as ``{}``."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return dict(value) if isinstance(value, dict) else {}


def _manual_tokens(metadata: Any) -> int:
    """The tokens of the chunks added by hand a source holds (D23), from its ``metadata.manual_chunks`` entries.

    A source total recomputed from the files adds them, as the chunk API
    added them when it stored each chunk. A mark from before the entries
    (``true``) and an entry without ``tokens`` count none.

    Args:
        metadata: The source row's ``metadata``.
    """
    entries = _json_object(metadata).get("manual_chunks")
    return sum(
        entry["tokens"] for entry in (entries if isinstance(entries, list) else [])
        if isinstance(entry, dict) and isinstance(entry.get("tokens"), int) and not isinstance(entry["tokens"], bool)
    )


def _save_source_sync_state(
    source_id: str,
    *,
    remote_files: Any = _UNSET,
    failed_files: Any = _UNSET,
    fingerprint: Any = _UNSET,
    fields: Optional[Dict[str, Any]] = None,
    published: bool = False,
    confirmation: dict | None = None,
    connection: Connection | None = None,
) -> bool:
    """Write what a sync left on a source row: its manifest, failed files, fingerprint and other fields.

    The row is locked while it is read and written, and keeps its own owner.
    Arguments left out are left as they are.

    Args:
        source_id: The source.
        remote_files: The manifest for ``sources.remote_files``; ``None`` clears it.
        failed_files: ``{id: FailedFile}`` for ``remote_data.failed_files``; empty removes the key.
        fingerprint: ``remote_data.sync_fingerprint``; ``None`` removes it.
        fields: Other columns to write (``directory_structure``, ``tokens``, ``date``).
        published: A swap or an incremental write has just made the worker's index live.
        confirmation: The store change this publication is allowed to consume.
        connection: The transaction holding the source row across a confirmed swap.

    Returns:
        Whether the row was there to write.
    """
    with db_session() if connection is None else nullcontext(connection) as conn:
        repo = SourcesRepository(conn)
        row = repo.get_for_update(str(source_id))
        if row is None:
            return False
        if published and not source_store.can_write(row, confirmation):
            raise RuntimeError(_SYNC_SKIP_MESSAGES[source_store.refusal_reason(row)])
        updates: Dict[str, Any] = dict(fields or {})
        remote = _json_object(row.get("remote_data"))
        before = dict(remote)
        if failed_files is not _UNSET:
            if failed_files:
                remote["failed_files"] = incremental.dump_failed_files(failed_files)
                remote["files_failed"] = len(failed_files)
            else:
                remote.pop("failed_files", None)
                remote.pop("files_failed", None)
            # The full list, which decides retries, goes with the manifest.
            manifest = remote_files if remote_files is not _UNSET else repo.get_remote_files(str(row["id"]))
            if isinstance(manifest, dict):
                manifest = {k: v for k, v in manifest.items() if k != "failed"}
                if failed_files:
                    manifest["failed"] = [
                        f.to_dict() for f in sorted(failed_files.values(), key=lambda f: (f.path, f.id))
                    ]
                remote_files = manifest
        if fingerprint is not _UNSET:
            if fingerprint:
                remote["sync_fingerprint"] = fingerprint
            else:
                remote.pop("sync_fingerprint", None)
        if remote != before:
            updates["remote_data"] = remote
        if remote_files is not _UNSET:
            updates["remote_files"] = remote_files
            if row.get("type") == "s3" and isinstance(remote_files, dict):
                updates.update(s3_sync.warning_fields(row, remote_files))
        if updates:
            repo.update(str(row["id"]), row.get("user_id"), updates)
        if published:
            source_store.mark_published(repo, row, settings.VECTOR_STORE, confirmation=confirmation)
        return True


def _publish_staged_index(
    source_id: str, staged: str, expected: int, file_data: dict, documents: List[DocumentRecord], legacy: int,
    *, verify: Callable[[], None] | None = None,
) -> bool:
    """Promote a completed index and record the publication for uploads, remotes and connectors.

    A confirmed store change can be superseded after the upload callback.
    Serialize just the swap and publication with settings saves on this row.
    The store's own catalog transaction would need the same row, so for a
    switch the catalog follows publication, as it does for a file upload.
    A failed swap leaves both the previous marker and its catalog intact.
    When provided, ``verify`` checks the live contents after the swap and
    before recording the new totals.

    Returns:
        Whether the model and totals were recorded. A store change must record them or fail.
    """
    if not file_data.get("store_rebuild"):
        promote_staged_index(source_id, staged, expected, documents=documents, legacy=legacy)
        if verify is not None:
            verify()
        return _publish_swapped_index(source_id, file_data)

    confirmation = json.loads(file_data["store_rebuild"])
    with db_session() as conn:
        row = SourcesRepository(conn).get_for_update(source_id)
        allowed = row is not None and source_store.can_write(row, confirmation)
        if allowed:
            promote_staged_index(source_id, staged, expected)
            if verify is not None:
                verify()
            if not _publish_swapped_index(source_id, file_data, connection=conn):
                raise RuntimeError(_UNRECORDED_STORE_REBUILD)
    if not allowed:
        discard_staged_index(source_id)
        raise RuntimeError(_SYNC_SKIP_MESSAGES[source_store.refusal_reason(row)])
    _replace_source_documents(source_id, documents, legacy)
    return True


def _publish_swapped_index(
    source_id: str, file_data: Dict[str, Any], *, connection: Connection | None = None,
) -> bool:
    """Write a staged rebuild's model, totals and tree onto its source, once the rebuild is swapped in.

    A staged sync's upload leaves them out (``staged``): written before the
    swap, a swap that failed would leave the row describing an index that
    never went live, and a page edit would then add vectors of the new model
    beside the old ones (:func:`_can_edit_index_in_place`). Best effort: the
    index is live already. A caller that gets ``False`` stores no manifest or
    fingerprint, so the next sync rebuilds and writes them again rather than
    find nothing changed and keep the old totals.

    Args:
        source_id: The source.
        file_data: The form its upload sent.
        connection: The transaction holding the row for a confirmed switch.

    Returns:
        Whether the row was written.
    """
    fields: Dict[str, Any] = {
        "model": settings.EMBEDDINGS_NAME,
        "tokens": file_data["tokens"],
        "directory_structure": json.loads(file_data["directory_structure"]),
    }
    for total in ("chunk_count", "byte_size"):
        if file_data.get(total) is not None:
            fields[total] = file_data[total]
    try:
        # A confirmed rebuild kept the old selection's fingerprint through
        # the swap. Retire it atomically with the old store's marker, even
        # if the subsequent write of the new manifest fails.
        confirmation = json.loads(file_data["store_rebuild"]) if file_data.get("store_rebuild") else None
        return _save_source_sync_state(
            source_id, fields=fields, published=True, fingerprint=None if confirmation else _UNSET,
            confirmation=confirmation, connection=connection,
        )
    except Exception as err:  # noqa: BLE001 - the swapped-in index serves; the row catches up at the next sync
        logging.warning(f"Could not record the swapped-in index of source {source_id}: {err}")
        return False


def _can_edit_index_in_place(row: Dict[str, Any]) -> bool:
    """Whether a sync may change a source's index file by file rather than rebuild it.

    Every store lists, adds and deletes single chunks; not when the index was
    embedded with another model than the one configured now: new chunks would
    sit beside vectors of another model. A row without a model was built by
    the legacy model, and an alias names its model (``source_model``,
    ``same_model``), as the chunk routes and the boot check read it.

    Args:
        row: The source's row.

    Returns:
        Whether the index may be edited file by file.
    """
    return source_store.mismatch(row) is None and same_model(source_model(row), settings.EMBEDDINGS_NAME)


def _lists_selection(loader: Any) -> bool:
    """Whether a connector loader can list its selection without downloading it."""
    method = getattr(type(loader), "list_selection", None)
    return method is not None and method is not BaseConnectorLoader.list_selection


def _connector_unchanged(
    task: Any, user: str, actor_id: Optional[str], source_id: str, job_name: str, source_type: str,
    files_failed: int = 0, listing: Optional[SelectionListing] = None,
) -> Dict[str, Any]:
    """Close a sync that found nothing to change: the source is marked synced, the index kept.

    Args:
        task: The bound Celery task.
        user: The source's owner.
        actor_id: Who asked for the sync, if not the owner.
        source_id: The source.
        job_name: The source's name.
        source_type: The connector.
        files_failed: Failed files still recorded on the source.
        listing: The selection as listed, for what its filter skipped.
    """
    logging.info(f"No changes in {source_type} source {source_id}; sync skipped")
    _mark_source_synced(source_id, user)
    skipped = _listing_skipped(listing)
    _publish_source_event(
        user, actor_id,
        "source.ingest.completed",
        {
            "source_id": source_id,
            "job_name": job_name,
            "loader": source_type,
            "operation": "sync",
            **_task_id_field(task),
            "tokens": 0,
            "no_changes": True,
            **({"files_failed": files_failed} if files_failed else {}),
            **skipped,
        },
        scope={"kind": "source", "id": source_id},
    )
    return {"user": user, "name": job_name, "type": source_type, "id": source_id, "status": "unchanged", **skipped}


def _listing_partial(listing: Optional[SelectionListing]) -> Dict[str, Any]:
    """The completed event's ``partial`` fields for a listing that couldn't read everything; ``{}`` otherwise."""
    if listing is None or listing.complete:
        return {}
    return {"partial": True, "folders_failed": max(1, int(listing.unread or 0))}


def _listing_skipped(
    listing: Optional[SelectionListing], download_info: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """The ``skipped`` field of a result or event: what the connector's listing filter left out, by reason.

    Read from the listing, else from the download summary of a loader that
    cannot list. These files are not failures and are in no manifest, so no
    sync retries them.

    Args:
        listing: The selection as listed, or ``None``.
        download_info: The download summary, when there was a download.

    Returns:
        ``{"skipped": {reason: count}}``, or ``{}`` when nothing was skipped.
    """
    counts = skip_counts(getattr(listing, "skipped", None)) if listing is not None else {}
    if not counts and isinstance(download_info, dict):
        counts = skip_counts(download_info.get("skipped"))
    return {"skipped": counts} if counts else {}


def _connector_partial_listing(
    task: Any, user: str, actor_id: Optional[str], source_id: str, job_name: str, source_type: str,
    listing: SelectionListing, files_failed: int = 0,
) -> Dict[str, Any]:
    """Close a sync that found nothing to change in the part of the selection it could read."""
    logging.warning(f"Part of {source_type} source {source_id} could not be listed; its index was kept")
    _mark_source_synced(source_id, user)
    partial = {**_listing_partial(listing), **_listing_skipped(listing)}
    _publish_source_event(
        user, actor_id,
        "source.ingest.completed",
        {
            "source_id": source_id,
            "job_name": job_name,
            "loader": source_type,
            "operation": "sync",
            **_task_id_field(task),
            "tokens": 0,
            **partial,
            **({"files_failed": files_failed} if files_failed else {}),
        },
        scope={"kind": "source", "id": source_id},
    )
    return {"user": user, "name": job_name, "type": source_type, "id": source_id, "status": "partial", **partial}


def _parse_ocr(doc: Any) -> Dict[str, Any]:
    """The ``ocr`` part of a parsed document's (or chunk's) parse record; ``{}`` when it has none.

    A chunk carries no file-level OCR numbers (D20), only its file's parse record.
    """
    parse = getattr(doc, "parse", None)
    ocr = parse.get("ocr") if isinstance(parse, dict) else None
    return ocr if isinstance(ocr, dict) else {}


def _incomplete_files(docs: Iterable[Any], base_dir: Optional[str] = None) -> Dict[str, Tuple[str, str]]:
    """Files indexed without every OCR page or language, as ``{path: (kind, error)}``.

    They count as passing failures, so a later sync reads them again. ``docs``
    may be parsed documents or their chunks (read through their parse record).
    """
    out: Dict[str, Tuple[str, str]] = {}
    for doc in docs:
        meta = getattr(doc, "extra_info", None) or {}
        ocr = _parse_ocr(doc)
        missing = meta.get("ocr_pages_failed") or ocr.get("pages_failed")
        warning = meta.get("ocr_language_warning") or ocr.get("language_warning")
        source = meta.get("source")
        if (missing or warning) and source:
            path = os.path.relpath(source, start=base_dir) if base_dir and os.path.isabs(source) else str(source)
            reason = warning_text(warning) if warning else f"{missing} page(s) could not be OCR'd"
            out[path] = (incremental.TRANSIENT, reason)
    return out


def _prune_unlisted(base_dir: str, listing: Optional[SelectionListing]) -> None:
    """Delete downloaded files the listing doesn't name (a second copy of a file picked twice).

    What a full ingest indexes is then exactly the listing its manifest records.
    """
    if listing is None:
        return
    listed = {os.path.normpath(entry.path) for entry in listing.entries}
    for root, _, names in os.walk(base_dir):
        for name in names:
            path = os.path.join(root, name)
            if os.path.normpath(os.path.relpath(path, base_dir)) not in listed:
                os.remove(path)


def _reader_failures(reader: Any, base_dir: str) -> Dict[str, Tuple[str, str]]:
    """``{relative path: (kind, error)}`` for the files a reader could not parse.

    A failure the parser marked as passing (a rate limit, an outage) is
    ``transient``; any other is ``permanent``: it only changes with the file.
    """
    transient = {
        os.path.realpath(str(path)) for path in (getattr(reader, "transient_failures", None) or ())
    }
    failures: Dict[str, Tuple[str, str]] = {}
    for failed_path, message in getattr(reader, "failed_files", None) or []:
        kind = incremental.TRANSIENT if os.path.realpath(str(failed_path)) in transient else incremental.PERMANENT
        failures[os.path.relpath(str(failed_path), start=base_dir)] = (kind, str(message))
    return failures


def _connector_chunks(
    raw_docs: List[Document],
    cfg: Any,
    base_dir: str,
    urls: Dict[str, str],
    source_id: Optional[str] = None,
    entries: Optional[Dict[str, FileEntry]] = None,
) -> List[Document]:
    """Chunk a connector's parsed files; each chunk's ``source`` is its file's path, and ``url`` its link.

    With ``source_id`` and the listed ``entries`` (by path), every chunk of a
    listed file also carries its document identity (``stamp_connector_chunks``).
    """
    chunker = ChunkerCreator.create_chunker(
        cfg.chunking.strategy,
        chunking_strategy=cfg.chunking.strategy,
        max_tokens=cfg.chunking.max_tokens,
        min_tokens=cfg.chunking.min_tokens,
        chunk_overlap=cfg.chunking.chunk_overlap,
        duplicate_headers=cfg.chunking.duplicate_headers,
    )
    chunks = chunker.chunk(documents=raw_docs)
    file_urls = {os.path.normpath(path): url for path, url in (urls or {}).items() if url}
    for doc in chunks:
        if hasattr(doc, "extra_info") and doc.extra_info:
            source = doc.extra_info.get("source")
            if source and os.path.isabs(source):
                doc.extra_info["source"] = os.path.relpath(source, start=base_dir)
            url = file_urls.get(os.path.normpath(doc.extra_info.get("source") or "."))
            if url:
                doc.extra_info["url"] = url
    if source_id and entries:
        stamp_connector_chunks(chunks, source_id, entries)
    return chunks


def _source_failed_files(source_id: str, user: str) -> Dict[str, "incremental.FailedFile"]:
    """The failed files a source recorded, for their attempt counts; ``{}`` when it can't be read."""
    try:
        with db_readonly() as conn:
            repo = SourcesRepository(conn)
            row = repo.get_any(source_id, user)
            manifest = repo.get_remote_files(source_id) if row else None
    except Exception:  # noqa: BLE001 - only costs the failed files their attempt counts
        logging.warning(f"Could not read source {source_id}", exc_info=True)
        return {}
    return incremental.stored_failed_files(_json_object((row or {}).get("remote_data")), manifest)


def _connector_failed_files(
    listing: Optional[SelectionListing],
    download_info: Dict[str, Any],
    parse_failures: Dict[str, Tuple[str, str]],
    base_dir: str,
    previous: Dict[str, "incremental.FailedFile"],
    left_out: Iterable[str] = (),
    config: Any = None,
    language_warnings: Optional[Dict[str, LanguageWarning]] = None,
) -> Dict[str, "incremental.FailedFile"]:
    """The files a full connector ingest left out: not downloaded, or not parsed.

    Each is found by its connector id: from the listing, else from the
    download's ``file_ids``. A listed file that never reached the directory
    without the download saying why counts as a passing failure.

    Args:
        listing: The selection as listed before the download, or ``None``.
        download_info: The download summary (``failures``, ``file_ids``).
        parse_failures: ``{path: (kind, error)}`` from the reader.
        base_dir: The download directory.
        previous: The failed files recorded before (a sync's), for attempt counts.
        left_out: Ids left out on purpose (over the token limit): they may
            never have been downloaded, and are not failures.
        config: The source's config, for the parse settings the failures are recorded under.
        language_warnings: Tesseract pack issues by path, retained for later incremental syncs.

    Returns:
        ``{id: FailedFile}``.
    """
    left_out = set(left_out)
    if listing is not None:
        entries = list(listing.entries)
    else:
        entries = [
            FileEntry(id=str(file_id), path=str(path))
            for path, file_id in (download_info.get("file_ids") or {}).items()
            if file_id
        ]
    by_path = {entry.path: entry for entry in entries}
    failures: Dict[str, Tuple[str, str]] = {}
    for file_id, info in (download_info.get("failures") or {}).items():
        info = info if isinstance(info, dict) else {}
        kind = info.get("kind") if info.get("kind") in (incremental.TRANSIENT, incremental.PERMANENT) else (
            incremental.TRANSIENT
        )
        failures[str(file_id)] = (kind, str(info.get("error") or "download failed"))
    for entry in entries:
        if (
            entry.id not in failures and entry.id not in left_out
            and not os.path.isfile(os.path.join(base_dir, entry.path))
        ):
            failures[entry.id] = (incremental.TRANSIENT, "not downloaded")
    for path, failure in parse_failures.items():
        entry = by_path.get(path)
        if entry is not None and entry.id not in left_out:
            failures[entry.id] = failure
    for file_id in left_out:
        failures.pop(file_id, None)
    # A full ingest tried every listed file.
    return incremental.record_failures(
        previous, entries, failures, listing, parse_key=_parse_settings_key(config),
        language_warnings=language_warnings,
    )


def _parse_settings_key(config: Any = None) -> Optional[str]:
    """The parse settings now (``parse_cache.settings_key``), recorded on failed files; ``None`` if unreadable.

    Args:
        config: The source's config: with OCR turned off for it the key is another.
    """
    try:
        from docsgpt.parser.parse_cache import settings_key

        return settings_key(ocr="off" if _ocr_off(config) else None)
    except Exception:  # noqa: BLE001 - a failure then waits for its file to change, as before
        logging.warning("Could not read the parse settings", exc_info=True)
        return None


def _chunk_tokens(docs_by_path: Dict[str, List[Any]]) -> Dict[str, int]:
    """Tokens each file's chunks hold, counted as ``count_tokens_docs`` counts an index."""
    return {
        path: sum(count_tokens_windowed(str(getattr(doc, "text", "") or "")) for doc in docs)
        for path, docs in docs_by_path.items()
    }


def _listing_of(loader: Any, selection: Dict[str, Any]) -> Optional[SelectionListing]:
    """The connector's listing of a selection, or ``None`` when it can't list one."""
    if not _lists_selection(loader):
        return None
    return loader.list_selection(selection)


#: Files fetched at a time when a token budget may end the read early: what is
#: downloaded past the file that reaches it is at most the rest of one batch.
_BUDGET_FETCH_BATCH = 20


def _reader_takes(path: str) -> bool:
    """Whether the ingest reader would read a file at this path: not hidden, and of a type it parses."""
    name = os.path.basename(path)
    return not name.startswith(".") and os.path.splitext(name)[1].lower() in SUPPORTED_SOURCE_EXTENSIONS


class _LazyFetch:
    """Downloads a connector's files a batch at a time, just before the reader opens the first of each batch.

    Given to ``SimpleDirectoryReader.load_data`` as ``before_file``: the
    reader stops calling it once its token budget is reached, so the files
    after that point are never downloaded.

    Attributes:
        info: The downloads so far, as one ``download_files`` summary
            (``files_downloaded``, ``files_failed``, ``file_ids``, ``file_urls``, ``failures``).
    """

    def __init__(self, loader: Any, base_dir: str, entries: List[FileEntry]) -> None:
        self._loader = loader
        self._base_dir = base_dir
        self._entries = entries
        self._position = {self._key(self.path_of(entry)): index for index, entry in enumerate(entries)}
        self._fetched = 0
        self.info: Dict[str, Any] = {
            "files_downloaded": 0, "files_failed": 0, "file_ids": {}, "file_urls": {}, "failures": {},
        }

    @staticmethod
    def _key(path: Any) -> str:
        return os.path.realpath(str(path))

    def path_of(self, entry: FileEntry) -> str:
        """Where an entry's file is written."""
        return os.path.join(self._base_dir, entry.path)

    def paths(self) -> List[str]:
        """Every entry's file path, in the order they are read."""
        return [self.path_of(entry) for entry in self._entries]

    def __call__(self, path: Any) -> bool:
        """Make sure the file at ``path`` is downloaded; False when it could not be."""
        index = self._position.get(self._key(path))
        if index is not None and index >= self._fetched:
            batch = self._entries[self._fetched: max(index + 1, self._fetched + _BUDGET_FETCH_BATCH)]
            self._fetched += len(batch)
            got = self._loader.download_files(self._base_dir, [entry.id for entry in batch]) or {}
            self.info["files_downloaded"] += int(got.get("files_downloaded") or 0)
            self.info["files_failed"] += int(got.get("files_failed") or 0)
            for key in ("file_ids", "file_urls", "failures"):
                self.info[key].update(got.get(key) or {})
        return os.path.isfile(str(path))


@dataclass
class _BudgetedRead:
    """What reading a connector's files against a token budget produced.

    Attributes:
        reader: The reader, for its failures and structure; ``None`` when no entry is a file it reads.
        raw_docs: The parsed documents of the files that fit.
        downloaded: The downloads made, as one ``download_files`` summary.
        unreadable: The entries the reader does not read (a hidden name, a
            type no parser reads); they were not downloaded.
        over_budget: ``{relative path: tokens}`` for the files left out
            because the budget was reached; ``None`` tokens for one that was
            never read (nor, past its batch, downloaded).
    """

    reader: Any
    raw_docs: List[Document]
    downloaded: Dict[str, Any]
    unreadable: List[FileEntry]
    over_budget: Dict[str, Optional[int]]


def _over_budget(reader: Any, base_dir: str) -> Dict[str, Optional[int]]:
    """``{relative path: tokens or None}`` for the files a reader left out for its token budget."""
    paths = getattr(reader, "over_budget", None)
    if not isinstance(paths, list):
        return {}
    tokens = getattr(reader, "over_budget_tokens", None)
    tokens = tokens if isinstance(tokens, dict) else {}
    return {
        os.path.relpath(str(path), start=base_dir): tokens.get(os.path.realpath(str(path)))
        for path in paths
    }


def _read_within_budget(
    task: Any,
    *,
    loader: Any,
    entries: List[FileEntry],
    base_dir: str,
    user: str,
    actor_id: Optional[str],
    source_id: Any,
    budget: TokenBudget,
    nothing_read_ok: bool = True,
) -> _BudgetedRead:
    """Download and parse a connector's files in order, stopping both when the token budget is reached.

    The files are fetched a batch at a time as the reader gets to them
    (:class:`_LazyFetch`), so those past the budget are neither downloaded
    nor parsed, and no OCR is sent for them.

    Args:
        task: The bound Celery task, for progress.
        loader: The connector loader; its ``download_files`` fetches by id.
        entries: The listed files to read, in the order to read them.
        base_dir: The directory to download into.
        user: The source's owner, whose stored parses are reused.
        actor_id: Who asked, for the progress events.
        source_id: The source, for the progress events.
        budget: The budget the parsed text is counted against.
        nothing_read_ok: Whether a read none of whose files could be parsed
            (or OCR'd) is a result like any other. A sync wants that: each
            file is recorded and the index stays. A full ingest has nothing
            to index, and wants the reader's error.

    Returns:
        The read.

    Raises:
        DocumentParseError: No file could be read, with ``nothing_read_ok`` off.
    """
    readable = [entry for entry in entries if _reader_takes(entry.path)]
    unreadable = [entry for entry in entries if not _reader_takes(entry.path)]
    fetch = _LazyFetch(loader, base_dir, readable)
    if not readable:
        return _BudgetedRead(reader=None, raw_docs=[], downloaded=fetch.info, unreadable=unreadable, over_budget={})
    reader = SimpleDirectoryReader(
        input_files=fetch.paths(),
        base_dir=base_dir,
        recursive=True,
        required_exts=list(SUPPORTED_SOURCE_EXTENSIONS),
        exclude_hidden=True,
        file_metadata=filename_metadata,
        parse_cache_user=user,
    )
    try:
        raw_docs = reader.load_data(
            progress_callback=_make_parse_progress_callback(
                task, user, source_id, start_pct=40, end_pct=60, actor_id=actor_id,
            ),
            budget=budget,
            before_file=fetch,
        )
    except DocumentParseError:
        if not nothing_read_ok:
            raise
        # Every file failed to parse; the caller records each.
        raw_docs = []
    return _BudgetedRead(
        reader=reader,
        raw_docs=raw_docs,
        downloaded=fetch.info,
        unreadable=unreadable,
        over_budget=_over_budget(reader, base_dir),
    )


def _over_limit_skips(
    over_limit: Dict[str, Optional[int]], entries: Dict[str, FileEntry], limit: int, indexed_tokens: int,
    held: Optional[Dict[str, "incremental.SkippedFile"]] = None,
    estimates: Optional[Dict[str, int]] = None,
) -> Dict[str, "incremental.SkippedFile"]:
    """The manifest's skip records for the files left out as over the token limit.

    Each records the room left under the limit now: a file that was never
    read is read again only once there is more than that.

    Args:
        over_limit: ``{file id: tokens when it was read, else None}`` for the
            files this read left out.
        entries: The listed files by id.
        limit: The token limit they did not fit under.
        indexed_tokens: Tokens the index holds after this sync.
        held: The skip records earlier syncs left, which this one kept.
        estimates: ``{file id: estimated tokens}`` for the files left out
            unread because their listed size alone is clearly over the limit.

    Returns:
        ``{id: SkippedFile}``: the kept records, then this read's.
    """
    room = max(0, limit - indexed_tokens)
    out: Dict[str, "incremental.SkippedFile"] = {}
    for file_id, skip in (held or {}).items():
        if skip.reason == incremental.OVER_LIMIT and skip.room is not None and room < skip.room:
            # Less room than when it was left out: it waits for more than there is now.
            skip = replace(skip, room=room)
        out[file_id] = skip
    for file_id, tokens in over_limit.items():
        if file_id in entries:
            out[file_id] = incremental.SkippedFile(
                id=file_id, path=entries[file_id].path, version=entries[file_id].version,
                reason=incremental.OVER_LIMIT, limit=limit, tokens=tokens, room=room,
                estimate=(estimates or {}).get(file_id),
            )
    return out


def _ingest_limit_state(
    skipped: Dict[str, "incremental.SkippedFile"], *, indexed_files: int, total_files: int, indexed_tokens: int,
    limit: int,
) -> Optional[Dict[str, Any]]:
    """A source's ``metadata.ingest_limit`` after a sync, or ``None`` when every file fits.

    Args:
        skipped: The skip records the sync leaves in the manifest.
        indexed_files: Files the index holds.
        total_files: Files listed.
        indexed_tokens: Tokens the index holds.
        limit: The source's token limit.

    Returns:
        ``{state: "partial", indexed_files, total_files, skipped_files, indexed_tokens, limit, at}``.
    """
    over_limit = incremental.skipped_for(skipped, incremental.OVER_LIMIT)
    if not over_limit:
        return None
    return {
        "state": "partial",
        "indexed_files": int(indexed_files),
        "total_files": int(total_files),
        "skipped_files": len(over_limit),
        "indexed_tokens": int(indexed_tokens),
        "limit": int(limit),
        "at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }


def _save_ingest_limit(
    source_id: str, user: str, state: Optional[Dict[str, Any]], actor_id: Optional[str] = None,
) -> None:
    """Write (or, for ``None``, clear) a source's ``metadata.ingest_limit``; best effort.

    The owner is told when the source first becomes partly indexed
    (``sync_health.NOTICE_PARTIAL``), not on each sync that leaves it so.

    Args:
        source_id: The source.
        user: Its owner.
        state: :func:`_ingest_limit_state`'s result.
        actor_id: The person who started the ingest or sync, if any.
    """
    notice: Optional[sync_health.SourceNotice] = None
    try:
        with db_session() as conn:
            repo = SourcesRepository(conn)
            row = repo.get_for_update(str(source_id), user)
            if row is None:
                return
            stored = _json_object(row.get("metadata")).get("ingest_limit")
            if state:
                repo.set_metadata_key(str(row["id"]), user, "ingest_limit", state)
                if not isinstance(stored, dict):
                    notice = sync_health.SourceNotice(
                        kind=sync_health.NOTICE_PARTIAL, source_id=str(row["id"]), owner=user,
                        name=str(row.get("name") or ""), body=sync_health.partial_text(state), detail=dict(state),
                        actor_id=actor_id,
                    )
            elif stored is not None:
                repo.remove_metadata_key(str(row["id"]), user, "ingest_limit")
    except Exception:  # noqa: BLE001 - the manifest already holds the skipped files
        logging.warning("Could not store the limit state of source %s", source_id, exc_info=True)
        # Nothing was stored: the owner is not told of a state the source does not show.
        notice = None
    if notice is not None:
        # After the transaction: a notice must not hold the row's lock.
        sync_health.send_notice(notice)


def _limit_fields(state: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The ``ingest_limit`` field of a result or event for a source left partial by its token limit; else ``{}``."""
    return {"ingest_limit": {k: v for k, v in state.items() if k != "at"}} if state else {}


def _indexed_within_limit(source_id: str, user: str, limit: int) -> bool:
    """Whether the index a source already has was counted at no more than ``limit`` tokens.

    A count made by parsing beats an estimate made from file sizes: a source
    that fitted when it was last indexed is rebuilt (after a change of
    embedding model or chunking, say) whatever its listing estimates to, and
    the exact count made while parsing still stops one that has outgrown the
    cap since.

    Args:
        source_id: The source.
        user: Its owner.
        limit: The owner's token cap.

    Returns:
        False for a source never indexed, one indexed over the cap, or a row
        that can't be read: the estimate then decides.
    """
    try:
        with db_readonly() as conn:
            row = SourcesRepository(conn).get_any(source_id, user)
        tokens = int((row or {}).get("tokens") or 0)
    except Exception:  # noqa: BLE001 - unreadable or not a number: the estimate decides
        return False
    return 0 < tokens <= limit


def _sync_connector_changes(
    task: Any,
    *,
    user: str,
    actor_id: Optional[str],
    job_name: str,
    source_type: str,
    source_id: str,
    loader: Any,
    selection: Dict[str, Any],
    listing: Optional[SelectionListing],
    config: Any,
    retry_failed: bool = False,
) -> Optional[Dict[str, Any]]:
    """Sync a connector source by changing only what changed, when its record of the index allows.

    Diffs the listed selection against the manifest of the files the index
    holds (``sources.remote_files``) and applies the difference
    (:func:`_apply_connector_plan`). With no usable manifest, a fingerprint
    that matches the last ingest's proves the index holds this listing, so a
    manifest is written from it instead of rebuilding. A loader that can't
    list keeps the fingerprint check alone.

    Args:
        task: The bound Celery task.
        user: The source's owner.
        actor_id: Who asked for the sync, if not the owner.
        job_name: The source's name.
        source_type: The connector.
        source_id: The source.
        loader: The connector loader.
        selection: The stored selection.
        listing: ``loader.list_selection(selection)``, or ``None``.
        config: The source's ``SourceConfig`` dict.
        retry_failed: Try every failed file again, whatever its kind and
            attempts (someone asked for this sync).

    Returns:
        The sync's result, or ``None`` when it must download the whole selection
        (no usable manifest, another embedding model, or a vector store that
        can't edit single chunks).
    """
    with db_readonly() as conn:
        repo = SourcesRepository(conn)
        row = repo.get_any(source_id, user)
        stored_manifest = repo.get_remote_files(source_id) if row is not None else None
    if row is None:
        return None
    if not _can_edit_index_in_place(row):
        # Built with another embedding model: rebuild it whole.
        return None
    remote_data = _json_object(row.get("remote_data"))
    failed = incremental.stored_failed_files(remote_data, stored_manifest)
    if listing is None:
        if _connector_selection_unchanged(loader, selection, config, source_id, user):
            return _connector_unchanged(task, user, actor_id, source_id, job_name, source_type, len(failed))
        return None
    key, legacy_key = incremental.settings_keys(config, _CONNECTOR_INGEST_VERSION, settings.EMBEDDINGS_NAME)
    manifest = incremental.load_manifest(stored_manifest, "connector", (key, legacy_key))
    # A manifest stored under the legacy key is stored again under the current one.
    record_manifest = manifest is not None and incremental.manifest_settings(stored_manifest) != key
    restored_fingerprint: Any = _UNSET
    if manifest is None:
        previous = remote_data.get("sync_fingerprint")
        try:
            selection_fingerprint = loader.sync_fingerprint(selection)
            match = _connector_fingerprint_match(previous, selection_fingerprint, config)
        except ConnectorAuthError:
            raise
        except Exception:
            logging.warning(f"Could not fingerprint source {source_id}; syncing it in full", exc_info=True)
            match = None
        if match is None:
            return None
        if match == "legacy":
            restored_fingerprint = _connector_sync_fingerprint(selection_fingerprint, config)
        # The index was built from exactly this listing, less the files that failed.
        tokens = {
            path: int(entry.get("token_count") or 0)
            for path, entry in incremental.structure_files(_json_object(row.get("directory_structure"))).items()
        }
        manifest = incremental.manifest_from_listing(listing, tokens, left_out=failed)
        record_manifest = True
    parse_key = _parse_settings_key(config)
    # Files an earlier sync left out as over the token limit are not read
    # again until they change, files are removed, or the limit goes up.
    skipped = incremental.stored_skipped_files(stored_manifest)
    token_limit = token_limit_for(user)
    # Files waiting for OCR (the payer was out of allowance, there was none,
    # or OCR was turned off for the source) are read again only once OCR may
    # run: never while it is off for the source, and otherwise after one
    # limit check, made here with the limits the whole sync is then held to.
    # Nothing is downloaded while it still refuses. So turning OCR back on
    # reads exactly the files that were left out or read from their text
    # layer alone, and turning it off reads nothing again.
    ocr_run: Optional[_OcrRun] = None
    retry_reasons: Tuple[str, ...] = ()
    if not _ocr_off(config) and any(skip.reason in incremental.OCR_REASONS for skip in skipped.values()):
        ocr_run = _ocr_run(user, actor_id, source_id)
        if _ocr_refused_now(user, ocr_run) is None:
            retry_reasons = incremental.OCR_REASONS
    plan = incremental.plan_connector_sync(
        manifest, listing, failed, parse_key=parse_key, retry_failed=retry_failed,
        skipped=skipped, token_limit=token_limit, retry_reasons=retry_reasons,
    )
    if not listing.complete and not listing.entries and manifest:
        # Nothing could be read: an outage, not a selection emptied.
        raise ConnectorDownloadError(
            f"None of the selected files could be listed from {source_type}. Try again later."
        )
    if plan.empty:
        remaining = incremental.record_failures(failed, [], {}, listing)
        # A skipped file that left the selection, or moved, changes the record.
        record_manifest = record_manifest or plan.skipped != skipped
        if record_manifest or remaining.keys() != failed.keys():
            _save_source_sync_state(
                source_id,
                remote_files=(
                    incremental.build_manifest("connector", key, manifest, skipped=plan.skipped)
                    if record_manifest else _UNSET
                ),
                failed_files=remaining,
                fingerprint=restored_fingerprint,
            )
        if plan.skipped != skipped:
            _save_ingest_limit(source_id, user, _ingest_limit_state(
                plan.skipped, indexed_files=len(manifest), total_files=len(listing.entries),
                indexed_tokens=sum(int(record.get("tokens") or 0) for record in manifest.values()),
                limit=token_limit,
            ), actor_id)
        ocr_state = _ocr_skipped_state(plan.skipped)
        if plan.skipped != skipped or ocr_state is not None or remaining != failed:
            # Also when nothing changed while files still wait: in a new quota
            # period the owner is told again (the writer tells once a period).
            _save_ocr_skipped(
                source_id, user, ocr_state, actor_id, language_warning=_connector_language_warning(remaining),
            )
        if not listing.complete:
            # Part of the selection couldn't be read: the index is kept, but
            # this sync can't say nothing changed.
            return _connector_partial_listing(task, user, actor_id, source_id, job_name, source_type, listing,
                                              len(remaining))
        return _connector_unchanged(
            task, user, actor_id, source_id, job_name, source_type, len(remaining), listing=listing,
        )
    if not _can_edit_index_in_place(row):
        # Something changed, and this index can't be edited file by file
        # (see ``_can_edit_index_in_place``): rebuild it whole. An unchanged
        # selection was kept above whatever the store.
        return None
    return _apply_connector_plan(
        task, user=user, actor_id=actor_id, job_name=job_name, source_type=source_type, source_id=source_id,
        loader=loader, selection=selection, row=row, listing=listing, manifest=manifest, failed=failed,
        plan=plan, config=config, key=key, parse_key=parse_key, skipped=skipped, token_limit=token_limit,
        ocr_run=ocr_run,
    )


def _give_back_deferred_credit(
    to_download: List[FileEntry],
    read: set,
    manifest: Dict[str, Dict[str, Any]],
    removed_ids: set,
    replaced: Dict[str, int],
    changed: List[Tuple[Dict[str, Any], FileEntry]],
    tokens_by_path: Dict[str, int],
    token_limit: int,
    held_tokens: int,
    over_limit: Dict[str, Optional[int]],
    by_path_maps: Tuple[Dict[str, Any], ...],
) -> None:
    """Leave out, for the token limit, the files admitted against the room a deferred change was credited with.

    Admission credits a changed file with what its new version gives back. A
    file deferred after that (it waits for another to give up its path) keeps
    its old chunks, so the credit is void: the files read last that add
    tokens are left out (``over_limit``), latest first, until what the index
    would hold is within the limit again, or no larger than what it holds now
    (an index over a lowered limit takes in nothing new, but is kept). The
    sync then goes on with the rest, removals and moves included.

    Args:
        to_download: The changed and added files, in the order they were admitted.
        read: The ids read and admitted; updated in place.
        manifest: The records of the indexed files.
        removed_ids: The files the sync removes.
        replaced: What each changed file's old version holds.
        changed: The plan's ``(record, entry)`` of changed files.
        tokens_by_path: What each read file adds to the index.
        token_limit: The owner's token limit.
        held_tokens: What the index holds once the removed files are gone.
        over_limit: The files left out for the limit; updated in place.
        by_path_maps: Per-path maps a file left out is dropped from (docs, tokens, tree entries).
    """
    replaced_ids = {entry.id for _, entry in changed if entry.id in read}
    total = sum(
        int(record.get("tokens") or 0)
        for file_id, record in manifest.items()
        if file_id not in removed_ids and file_id not in replaced_ids
    ) + sum(tokens_by_path.get(entry.path, 0) for entry in to_download if entry.id in read)
    for entry in reversed(to_download):
        if total <= token_limit or total <= held_tokens:
            return
        if entry.id not in read:
            continue
        tokens = tokens_by_path.get(entry.path, 0)
        adds = tokens - replaced.get(entry.id, 0)
        if adds <= 0:
            continue
        # A changed file left out keeps its old chunks, as one cut at admission does.
        read.discard(entry.id)
        over_limit[entry.id] = tokens
        for by_path in by_path_maps:
            by_path.pop(entry.path, None)
        total -= adds


def _apply_connector_plan(
    task: Any,
    *,
    user: str,
    actor_id: Optional[str],
    job_name: str,
    source_type: str,
    source_id: str,
    loader: Any,
    selection: Dict[str, Any],
    row: Dict[str, Any],
    listing: SelectionListing,
    manifest: Dict[str, Dict[str, Any]],
    failed: Dict[str, "incremental.FailedFile"],
    plan: "incremental.ConnectorPlan",
    config: Any,
    key: str,
    parse_key: Optional[str] = None,
    skipped: Optional[Dict[str, "incremental.SkippedFile"]] = None,
    token_limit: int = 0,
    ocr_run: Optional[_OcrRun] = None,
) -> Dict[str, Any]:
    """Bring a connector source's index to its listed selection by changing only the files that differ.

    Downloads and parses the added, changed and retried files first, so a
    failure there leaves the index as it was. Then, holding the source's
    index lock as every sync does: the files about to change are marked
    pending in the manifest (a sync that dies part way redoes them), the
    chunks of removed files and of the old versions of changed ones are
    deleted, moved files' chunks get their new path, and the new chunks are
    added. A changed file whose new version could not be read keeps its old
    chunks and is recorded in the failed files. Never downloads a file that
    didn't change.

    The changes are applied against the source's token limit: the changed
    and added files are read in order, and reading (and downloading) stops at
    the first that would take the index over it. That file and those after it
    are recorded in the manifest as skipped (``over_limit``), which no later
    sync reads again until they change, files are removed or the limit goes
    up; a changed one keeps its old chunks. Removals and moves always apply.

    Remote OCR is held to the payer's limits (:func:`_ocr_billed`). A file
    that needs OCR which may not run is not failed: one with a text layer is
    indexed from it, an image-only one is left out (a changed one keeps its
    old chunks), and both are recorded as skipped (``ocr_budget``,
    ``no_payer``), to be read again by the first sync for which OCR may run.

    Args:
        skipped: The skip records the manifest held before this sync.
        token_limit: The owner's token limit (``token_limit_for``); ``0`` is none.
        ocr_run: The sync's OCR payer and limits, when it resolved them already.

    Returns:
        The sync's result (``incremental: True``); its ``status`` is
        ``"partial"``, with ``ingest_limit``, when files are left out as over
        the limit, else ``"complete"``.

    Raises:
        Exception: A failure while changing the index; the manifest keeps the
            touched files pending, so the next sync redoes them.
    """
    from docsgpt.vectorstore.vector_creator import VectorCreator

    cfg = SourceConfig.parse(config)
    check_file_count(len(listing.entries))
    removed_ids = {file_id for file_id, _ in plan.removed}
    # What the index holds once the removed files are gone, and what each
    # changed file gives back when its new version replaces the old one.
    held_tokens = sum(
        int(record.get("tokens") or 0) for file_id, record in manifest.items() if file_id not in removed_ids
    )
    replaced = {entry.id: int(record.get("tokens") or 0) for record, entry in plan.changed}
    limited = token_limit > 0
    room = max(0, token_limit - held_tokens) if limited else None
    # Changed files first, so the budget keeps what is indexed current before
    # it takes in new files; smallest first when they may not all fit.
    reading_room = None if room is None else room + sum(replaced.values())
    to_download = [
        *budget_order([entry for _, entry in plan.changed], reading_room),
        *budget_order(plan.added, reading_room),
    ]
    failures: Dict[str, Tuple[str, str]] = {}
    docs_by_path: Dict[str, List[Document]] = {}
    tokens_by_path: Dict[str, int] = {}
    new_structure: Dict[str, dict] = {}
    # Files left out because reading them would take the source over its
    # token limit: id -> the tokens it came to, or None when it was never read.
    # A file whose listed size alone is clearly over the whole limit is one
    # of them from the start: it is not downloaded to learn what is known.
    by_estimate = too_big_by_estimate(to_download, token_limit)
    over_limit: Dict[str, Optional[int]] = {file_id: None for file_id in by_estimate}
    to_read = [entry for entry in to_download if entry.id not in by_estimate]
    # Files that need OCR which may not run for this sync: id -> the refusal's
    # reason. ``ocr_left_out`` have no text without it; ``ocr_kept`` are
    # indexed from the text they have.
    ocr_left_out: Dict[str, str] = {}
    ocr_kept: Dict[str, str] = {}
    with tempfile.TemporaryDirectory() as temp_dir:
        task.update_state(state="PROGRESS", meta={"current": 20, "status": "Downloading changed files"})
        downloaded: Dict[str, Any] = {}
        by_path = {entry.path: entry for entry in to_download}
        reading: Optional[_BudgetedRead] = None
        if to_read and limited and not reading_room:
            # No room at all: nothing is downloaded.
            over_limit.update({entry.id: None for entry in to_read})
        elif to_read:
            # Files are fetched as the reader gets to them and counted as they
            # are parsed: once the budget is reached none is downloaded, parsed
            # or OCR'd. That includes a changed file further on whose new
            # version is smaller than its old one: it keeps its old chunks,
            # and is read once there is more room.
            with _ocr_billed(user, actor_id, source_id, run=ocr_run, config=config) as ocr_tally:
                try:
                    reading = _read_within_budget(
                        task, loader=loader, entries=to_read, base_dir=temp_dir, user=user,
                        actor_id=actor_id, source_id=source_id,
                        budget=TokenBudget(reading_room or 0, ceiling=token_limit),
                    )
                finally:
                    # Spent whether or not every file parsed, or the sync goes on to finish.
                    _save_source_ocr(source_id, user, ocr_tally)
            downloaded = reading.downloaded
            over_limit.update({
                by_path[path].id: tokens for path, tokens in reading.over_budget.items() if path in by_path
            })
        for file_id, info in (downloaded.get("failures") or {}).items():
            info = info if isinstance(info, dict) else {}
            kind = info.get("kind") if info.get("kind") in (incremental.TRANSIENT, incremental.PERMANENT) else (
                incremental.TRANSIENT
            )
            failures[str(file_id)] = (kind, str(info.get("error") or "download failed"))
        if reading is not None:
            for entry in reading.unreadable:
                # A hidden name, a type no parser reads: not indexed, and
                # recorded rather than taken as read. It was not downloaded.
                failures.setdefault(entry.id, (incremental.PERMANENT, "not a file DocsGPT reads"))
        for entry in to_download:
            if (
                entry.id not in failures and entry.id not in over_limit
                and not os.path.isfile(os.path.join(temp_dir, entry.path))
            ):
                failures[entry.id] = (incremental.TRANSIENT, "not downloaded")
        if reading is not None and reading.reader is not None:
            reader = reading.reader
            for rel_path, failure in _reader_failures(reader, temp_dir).items():
                entry = by_path.get(rel_path)
                if entry is not None:
                    failures[entry.id] = failure
            left_out_paths, kept_paths = _ocr_refused_files(reader, reading.raw_docs, temp_dir)
            ocr_left_out = {by_path[path].id: reason for path, reason in left_out_paths.items() if path in by_path}
            ocr_kept = {by_path[path].id: reason for path, reason in kept_paths.items() if path in by_path}
            new_structure = incremental.structure_files(getattr(reader, "directory_structure", None) or {})
            urls = {entry.path: entry.url for entry in to_download if entry.url}
            urls.update(downloaded.get("file_urls") or {})
            for doc in _connector_chunks(reading.raw_docs, cfg, temp_dir, urls, source_id, by_path):
                docs_by_path.setdefault(str((doc.extra_info or {}).get("source") or ""), []).append(doc)
            # What the index holds, counted as a full sync counts it: the chunks.
            tokens_by_path = _chunk_tokens(docs_by_path)
            # The reader counts a file's text, the index its chunks, which an
            # overlap makes a little larger: admit the files in the order they
            # were read by what they add to the index, and leave out the first
            # that does not fit and every file after it. A file over the whole
            # limit on its own is left out without ending the admission: it
            # could never fit, and must not keep the files after it out.
            exact_room = room
            cut = False
            for entry in to_download:
                if entry.id in failures or entry.id in over_limit or entry.id in ocr_left_out:
                    continue
                tokens = tokens_by_path.get(entry.path, 0)
                adds = tokens - replaced.get(entry.id, 0)
                if exact_room is None:
                    continue
                if adds > 0 and tokens > token_limit:
                    over_limit[entry.id] = tokens
                elif adds > 0 and (cut or adds > exact_room):
                    cut = True
                    over_limit[entry.id] = tokens
                else:
                    # A changed file that got no larger always fits, and gives room back.
                    exact_room -= adds
            for entry in to_download:
                if entry.id in over_limit:
                    docs_by_path.pop(entry.path, None)
                    tokens_by_path.pop(entry.path, None)
                    new_structure.pop(entry.path, None)
    read = {
        entry.id for entry in to_download
        if entry.id not in failures and entry.id not in over_limit and entry.id not in ocr_left_out
    }
    # A file whose new path another file still holds, and that file was not
    # read this time (its new version failed), waits: the holder keeps its
    # chunks, and both are tried again by the next sync. Repeated, since a
    # file that waits keeps holding its own old path.
    # Every record that may own each path: after a sync that died, a pending
    # record and another file's record can both name one.
    holders: Dict[str, set] = {}
    for file_id, record in manifest.items():
        if file_id not in removed_ids:
            for path in incremental.record_paths(record):
                holders.setdefault(path, set()).add(file_id)
    # Only while the holder may still be read: a holder out of retries (or
    # failed for good, or left out for the token limit) gives its path up,
    # as the plan's contested rule then clears its chunks, so nothing waits
    # on it forever.
    provisional = incremental.record_failures(failed, to_download, failures, listing, parse_key=parse_key)

    def holds_on(file_id: str) -> bool:
        if file_id in deferred:
            return True
        outcome = provisional.get(file_id)
        return file_id not in read and outcome is not None and outcome.retryable(parse_key)

    def clears(entry: FileEntry) -> set:
        """Every path reading this file would clear: its destination and the paths its record names."""
        record = manifest.get(entry.id)
        return {entry.path} | (incremental.record_paths(record) if record else set())

    deferred: set = set()
    waiting = True
    while waiting:
        waiting = False
        for entry in to_download:
            if entry.id not in read or entry.id in deferred:
                continue
            others = {other for path in clears(entry) for other in holders.get(path, set())} - {entry.id}
            if any(holds_on(other) for other in others):
                deferred.add(entry.id)
                waiting = True
    read -= deferred
    for entry in to_download:
        if entry.id in deferred:
            # Shown with the failed files; the next sync plans it again.
            failures[entry.id] = (incremental.TRANSIENT, "waits for the file that held its path to be read")
    if limited and deferred:
        _give_back_deferred_credit(
            to_download, read, manifest, removed_ids, replaced, plan.changed, tokens_by_path, token_limit,
            held_tokens, over_limit, (docs_by_path, tokens_by_path, new_structure),
        )
    # Indexed without every page (OCR left some out): kept, and tried again.
    partly = {
        by_path[path].id: failure
        for path, failure in _incomplete_files(
            [doc for docs in docs_by_path.values() for doc in docs]
        ).items()
        if path in by_path
    }
    changed_read = [(record, entry) for record, entry in plan.changed if entry.id in read]
    replaced_ids = {entry.id for _, entry in changed_read}

    total_tokens = sum(
        int(record.get("tokens") or 0)
        for file_id, record in manifest.items()
        if file_id not in removed_ids and file_id not in replaced_ids
    ) + sum(tokens_by_path.get(entry.path, 0) for entry in to_download if entry.id in read)
    if total_tokens > held_tokens:
        # A last guard, which the budget above keeps from firing. Only growth
        # is checked: an index already over a limit that was lowered since is
        # kept as it is, it just takes in nothing new.
        check_token_count(total_tokens, token_limit)

    # Before the index changes: the files about to change are recorded as
    # pending (no version), so a sync that dies part way redoes them.
    pending = dict(manifest)
    for record, entry in [*plan.changed, *plan.moved]:
        pending[entry.id] = incremental.pending_record(record, entry)
    for file_id, record in plan.removed:
        pending[file_id] = {**record, "version": None}
    for entry in plan.added:
        if entry.id in read:
            # Its chunks are about to be written: recorded, so a sync that
            # dies before the end still finds (and, if it is gone, removes) them.
            pending[entry.id] = incremental.pending_record(None, entry)
    if not _save_source_sync_state(
        source_id, remote_files=incremental.build_manifest("connector", key, pending, failed, skipped=skipped),
    ):
        return _skip_refused_sync(task, user, source_id, job_name, source_type, "gone", actor_id)

    task.update_state(state="PROGRESS", meta={"current": 60, "status": "Storing documents"})
    store = VectorCreator.create_vectorstore(settings.VECTOR_STORE, source_id, settings.EMBEDDINGS_KEY)
    moved_from = {record["path"]: entry for record, entry in plan.moved if record.get("path")}
    stale: set = set()
    for _, record in plan.removed:
        stale |= incremental.record_paths(record)
    for record, entry in changed_read:
        stale |= incremental.record_paths(record) | {entry.path}
    # An added file's path may hold chunks a sync that died left there.
    stale.update(entry.path for entry in plan.added if entry.id in read)
    # A moved file's chunks are at its old path, which an added file may now take.
    stale = {path for path in stale if path and path not in moved_from}
    ids = incremental.chunk_ids_by_path(store, stale | set(moved_from))
    deleted, undeleted = incremental.delete_chunk_ids(store, {path: ids[path] for path in stale if path in ids})
    # The plan never lets two files share a path, so the paths cleared here
    # belonged only to the files being replaced, added or removed.
    if undeleted:
        raise RuntimeError(f"Could not delete the old chunks of {len(undeleted)} file(s); the sync will redo them")
    # Their rows follow the chunks out; the read files' rows come back once their new chunks are stored.
    listed = listing.by_id()
    _delete_documents(source_id, {
        *manifest_document_keys(dict(plan.removed), listed),
        *(connector_key(entry) for _, entry in changed_read),
        *(connector_key(entry) for entry in plan.added if entry.id in read),
    })
    # A file at a new path takes its new path and name, one with only a new
    # link (finding 5) the link; both keep a title of their own, and their
    # document identity (``Relocation``), with no embedding where the store allows.
    # A file the index holds at an older version than listed (it failed for good) keeps that version's facts.
    holds_listed = {entry.id: incremental.holds_listed_version(record, entry) for record, entry in plan.moved}
    relocations = {
        old_path: Relocation(source_id, entry, facts=holds_listed[entry.id]) for old_path, entry in moved_from.items()
    }
    # New facts alone, on a store that would embed every chunk to write them:
    # the manifest and the catalog take them, the chunks at the file's next embed.
    facts_kept = set() if _stamp_rewrites_in_place() else {
        record["path"] for record, entry in plan.moved if record.get("path") and incremental.facts_only(record, entry)
    }
    moved_chunks = incremental.rewrite_chunk_paths(
        store,
        {
            old_path: (ids[old_path], relocations[old_path])
            for old_path in moved_from if old_path in ids and old_path not in facts_kept
        },
    )
    chunks = [
        (doc.text, dict(doc.extra_info or {}))
        for entry in to_download
        if entry.id in read
        for doc in docs_by_path.get(entry.path, [])
        if str(doc.text or "").strip()
    ]
    added = incremental.add_chunks(store, chunks, source_id=source_id)

    new_manifest = {file_id: record for file_id, record in manifest.items() if file_id not in removed_ids}
    for record, entry in plan.changed:
        if entry.id not in read and incremental.record_paths(record) & stale:
            # Its old chunks went with a path another file took. It is added
            # again like a new file: by the next sync when it failed, or once
            # it fits when it was left out for the limit (it is listed as skipped).
            new_manifest.pop(entry.id, None)
    for record, entry in plan.moved:
        new_manifest[entry.id] = incremental.moved_record(record, entry)
    for entry in to_download:
        if entry.id in read:
            new_manifest[entry.id] = incremental.connector_record(entry, tokens_by_path.get(entry.path, 0))
    # The catalog follows the chunks: rows for the files stored and moved, none for those gone.
    read_entries = [entry for entry in to_download if entry.id in read]
    fetched_at = datetime.datetime.now(datetime.timezone.utc)
    _write_document_changes(
        source_id,
        connector_records(
            [doc for entry in read_entries for doc in docs_by_path.get(entry.path, [])],
            read_entries, new_structure, fetched_at=fetched_at,
        ),
        manifest_document_keys(new_manifest, listed),
        moved=[record for record in (move.record(fetched_at) for move in relocations.values()) if record],
        refreshed=[relocations[old_path] for old_path in facts_kept],
    )
    new_failed = incremental.record_failures(
        failed, to_download, {**failures, **partly}, listing, parse_key=parse_key,
        language_warnings=_reader_language_warnings(reading.reader if reading is not None else None),
    )

    files = incremental.structure_files(_json_object(row.get("directory_structure")))
    for _, record in plan.removed:
        files.pop(record.get("path"), None)
    for record, _ in changed_read:
        files.pop(record.get("path"), None)
    relocated = {entry.path: files.pop(record.get("path")) for record, entry in plan.moved if record.get("path") in files}
    files.update(relocated)
    for entry in to_download:
        if entry.id in read:
            files.pop(entry.path, None)
            if entry.path in new_structure:
                files[entry.path] = new_structure[entry.path]
    tokens = sum(int(record.get("tokens") or 0) for record in new_manifest.values())
    # The files this sync left out for the limit, with those earlier syncs
    # left out and the plan kept: none is read again until something changes.
    new_skipped = _over_limit_skips(
        over_limit, {entry.id: entry for entry in to_download}, token_limit, tokens, held=plan.skipped,
        estimates=by_estimate,
    )
    # ... and those waiting for OCR: left out, or indexed (and read) without it.
    new_skipped.update(_ocr_skips(
        {
            file_id: reason for file_id, reason in {**ocr_kept, **ocr_left_out}.items()
            if file_id not in over_limit and (file_id in read or file_id in ocr_left_out)
        },
        {entry.id: entry for entry in to_download},
    ))
    try:
        fingerprint = _connector_sync_fingerprint(loader.sync_fingerprint(selection), config)
    except ConnectorAuthError:
        raise
    except Exception:
        fingerprint = None
    if new_skipped:
        # It would vouch for an index that holds the whole selection.
        fingerprint = None
    now = datetime.datetime.now(datetime.timezone.utc)
    if not _save_source_sync_state(
        source_id,
        remote_files=incremental.build_manifest("connector", key, new_manifest, skipped=new_skipped),
        failed_files=new_failed,
        fingerprint=fingerprint,
        published=True,
        fields={
            "directory_structure": incremental.structure_from_files(files),
            "tokens": tokens + _manual_tokens(row.get("metadata")), "date": now,
            **store_totals(store),
        },
    ):
        _discard_orphan_index(source_id)
        return _skip_refused_sync(task, user, source_id, job_name, source_type, "gone", actor_id)
    limit_state = _ingest_limit_state(
        new_skipped, indexed_files=len(new_manifest), total_files=len(listing.entries), indexed_tokens=tokens,
        limit=token_limit,
    )
    _save_ingest_limit(source_id, user, limit_state, actor_id)
    ocr_state = _ocr_skipped_state(new_skipped)
    language_warning = _connector_language_warning(new_failed)
    _save_ocr_skipped(source_id, user, ocr_state, actor_id, language_warning=language_warning)

    # A file whose listed facts alone changed (or predate the facts) is a metadata update, not a move.
    refreshed = sum(1 for record, entry in plan.moved if incremental.facts_only(record, entry))
    counts = {
        "files_added": sum(1 for entry in plan.added if entry.id in read),
        "files_changed": len(changed_read),
        "files_moved": len(plan.moved) - refreshed,
        **({"files_metadata_updated": refreshed} if refreshed else {}),
        "files_removed": len(plan.removed),
        "files_failed": len(new_failed),
        "files_deferred": len(deferred) + plan.deferred,
        "chunks_added": added,
        "chunks_deleted": deleted,
    }
    logging.info(
        f"Synced {source_type} source {source_id} incrementally: "
        + " ".join(f"{k}={v}" for k, v in counts.items()) + f" chunks_moved={moved_chunks}"
    )
    task.update_state(state="PROGRESS", meta={"current": 100, "status": "Complete"})
    _publish_source_event(
        user, actor_id,
        "source.ingest.completed",
        {
            "source_id": source_id,
            "job_name": job_name,
            "loader": source_type,
            "operation": "sync",
            **_task_id_field(task),
            "tokens": tokens,
            "incremental": True,
            **counts,
            **_listing_partial(listing),
            **_listing_skipped(listing),
            **_limit_fields(limit_state),
            **_ocr_skipped_fields(ocr_state),
            **_ocr_language_fields(language_warning),
        },
        scope={"kind": "source", "id": source_id},
    )
    _maybe_enqueue_graph_sync(cfg, source_id, user, getattr(task.request, "id", None), actor_id)
    return {
        "user": user,
        "name": job_name,
        "tokens": tokens,
        "type": source_type,
        "id": source_id,
        # Partial while files are left out as over the token limit.
        "status": "partial" if limit_state else "complete",
        "incremental": True,
        **counts,
        **_listing_skipped(listing),
        **_limit_fields(limit_state),
        **_ocr_skipped_fields(ocr_state),
        **_ocr_language_fields(language_warning),
    }


def sync_connector_source(self, source_id: str) -> Dict[str, Any]:
    """Re-download and re-index a connector source from its connection.

    Runs as the connection owner with no browser: the connection service
    refreshes the token under a row lock. When the grant was revoked the
    service flags the connection and pauses its sources, and this returns
    ``paused`` rather than failing again on every schedule.

    Args:
        self: The bound Celery task.
        source_id: The source to sync.

    Returns:
        ``{"status": "success", "result": ...}`` with the ingest result,
        ``{"status": "paused" | "disabled"}``, ``{"status": "skipped", "reason": ...}``
        (``wiki``, or the sync's own ``busy`` / ``gone`` / ``wiki``; none when the
        source or its connection is missing) or the sync's ``{"status": "error", "error": ...}``.
    """
    from docsgpt.connectors.service import ConnectionUnavailable, connector_enabled, normalize_status
    from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository

    with db_readonly() as conn:
        from sqlalchemy import text as sql_text

        row = conn.execute(
            sql_text(
                "SELECT id, name, user_id, remote_data, sync_frequency, config, connection_id, metadata "
                "FROM sources WHERE id = CAST(:id AS uuid)"
            ),
            {"id": str(source_id)},
        ).fetchone()
        source = dict(row._mapping) if row else None
        if source and source_store.mismatch(source):
            return {"status": "skipped", "reason": source_store.refusal_reason(source)}
        connection = (
            ConnectorSessionsRepository(conn).get(str(source["connection_id"]))
            if source and source.get("connection_id")
            else None
        )
        if connection is not None and str(connection.get("user_id")) != str(source.get("user_id")):
            # A source only ever reads through its own owner's connection.
            connection = None
        enabled = connection is not None and connector_enabled(conn, connection)
        # A team's source bills the person who connected the team's account,
        # read now: a Reconnect by another Admin moves the bill to them.
        payer = (
            _scheduled_connection_payer(conn, connection)
            if connection is not None and is_principal_id(source.get("user_id"))
            else None
        )
    if not source or not connection:
        return {"status": "skipped"}
    if _is_wiki_config(source.get("config")):
        # A sync would replace a wiki's pages with the connector's files.
        return {"status": "skipped", "reason": "wiki"}
    if not enabled:
        return {"status": "disabled"}
    if normalize_status(connection) != "connected":
        return {"status": "paused"}
    if is_principal_id(source.get("user_id")) and payer is None:
        # Its account is paused, or whoever connected it is out of allowance.
        return {"status": "paused"}
    if _sync_pause_holds(source, _json_object(source.get("metadata"))):
        # Paused for its failures since this sync was queued.
        return {"status": "paused"}
    remote_data = source.get("remote_data") or {}
    if isinstance(remote_data, str):
        try:
            remote_data = json.loads(remote_data)
        except json.JSONDecodeError:
            remote_data = {}
    provider = remote_data.get("provider") or connection.get("provider")
    try:
        result = ingest_connector(
            self,
            source.get("name"),
            source.get("user_id"),
            provider,
            connection_id=str(connection["id"]),
            file_ids=remote_data.get("file_ids") or [],
            folder_ids=remote_data.get("folder_ids") or [],
            recursive=remote_data.get("recursive", True),
            operation_mode="sync",
            doc_id=str(source["id"]),
            sync_frequency=source.get("sync_frequency") or "never",
            config=source.get("config") or None,
            # A scheduled run: nobody waits on it, so a skip goes unannounced,
            # and a source busy with another job is left to the next schedule
            # rather than held up for (as scheduled content syncs are).
            notify_skip=False,
            lock_wait_seconds=0,
            # The payer of a team's sync hears its events and pays for its graph.
            **_actor_kwargs(payer),
        )
    except ConnectionUnavailable:
        return {"status": "paused"}
    if isinstance(result, dict) and result.get("status") in ("skipped", "error"):
        # Busy, deleted or made a wiki meanwhile (or its row couldn't be read): it didn't sync.
        return result
    return {"status": "success", "result": result}


def ingest_connector(
    self,
    job_name: str,
    user: str,
    source_type: str,
    session_token=None,
    file_ids=None,
    folder_ids=None,
    recursive=True,
    retriever: str = "classic",
    operation_mode: str = "upload",
    doc_id=None,
    sync_frequency: Optional[str] = "never",
    config=None,
    idempotency_key=None,
    source_id=None,
    connection_id=None,
    notify_skip: bool = True,
    actor_id: Optional[str] = None,
    folder_id: Optional[str] = None,
    retry_failed: bool = False,
    lock_wait_seconds: float = WORKER_WAIT_SECONDS,
    store_rebuild: dict | None = None,
) -> Dict[str, Any]:
    """
    Ingestion for internal knowledge bases (GoogleDrive, etc.).

    A sync runs on the row read holding the source's index lock
    (``_run_locked_sync``): it downloads the row's current selection and
    chunks with its current settings, and its upload is marked
    ``operation: "sync"``, so the API keeps the row's settings. A first
    ingest (``upload``) takes no lock: the upload creates its row.

    Args:
        job_name: Name of the ingestion job
        user: User identifier
        source_type: Type of remote source ("google_drive", "dropbox", etc.)
        session_token: Legacy browser session token naming the connection
        connection_id: The connection whose account the files are read with
        file_ids: List of file IDs to download
        folder_ids: List of folder IDs to download
        recursive: Whether to recursively download folders
        retriever: Type of retriever to use
        operation_mode: "upload" for initial ingestion, "sync" for incremental sync
        doc_id: Document ID for sync operations (required when operation_mode="sync")
        sync_frequency: How often to sync ("never", "daily", "weekly", "monthly"),
            stored on a new source; ``None`` is "never".
        config: Per-source ``SourceConfig`` dict. ``None``/``{}`` → classic
            defaults (byte-identical to prior behavior). A sync uses the
            row's own instead, and doesn't run if the row can't be read.
        idempotency_key: When provided, the ``source_id`` is derived
            deterministically so a retried upload reuses the same source row.
        source_id: When supplied, the worker uses it verbatim so SSE envelopes
            carry the same id the HTTP route already returned to the frontend
            — required for non-idempotent uploads where the route can't
            predict ``_derive_source_id(idempotency_key)``.
        notify_skip: Publish a ``source.ingest.failed`` event (with
            ``reason``) when a sync is skipped. Off for scheduled syncs.
        actor_id: The user who asked for the ingest or sync (a team editor),
            who gets its ``source.ingest.*`` events too; ``None`` for the owner.
        folder_id: One of the uploader's source folders to file a new source in.
        retry_failed: For a sync someone asked for: try every file the last
            sync could not read again, whatever its kind and attempts.
        lock_wait_seconds: How long a sync waits for another job on the
            source (``0`` for a scheduled one: a busy source waits for the
            next schedule).

    Returns:
        The ingest summary, ``{"status": "skipped", "reason": "busy" | "wiki" | "gone"}``
        (also when the API refused the sync's upload), or ``{"status": "error", "error": ...}``
        for a sync whose row can't be read.
    """
    logging.info(
        f"Starting remote ingestion from {source_type} for user: {user}, job: {job_name}"
    )
    sync_frequency = sync_frequency or "never"
    if operation_mode != "sync" or not doc_id:
        return _ingest_connector(
            self, job_name, user, source_type, session_token, file_ids, folder_ids, recursive, retriever,
            operation_mode, doc_id, sync_frequency, config, idempotency_key, source_id, connection_id,
            actor_id=actor_id, folder_id=folder_id,
        )

    def _run(row: Dict[str, Any]) -> Dict[str, Any]:
        selection = row.get("remote_data")
        if isinstance(selection, str):
            # A legacy row's remote_data can be JSON text.
            try:
                selection = json.loads(selection)
            except ValueError:
                selection = None
        if not isinstance(selection, dict):
            selection = {}
        return _ingest_connector(
            self, row.get("name") or job_name, user, source_type, session_token,
            selection.get("file_ids", file_ids), selection.get("folder_ids", folder_ids),
            selection.get("recursive", recursive), retriever, operation_mode, doc_id,
            row.get("sync_frequency") or sync_frequency, row.get("config") or None, idempotency_key, source_id,
            connection_id, actor_id=actor_id, retry_failed=retry_failed, store_rebuild=store_rebuild,
        )

    return _run_locked_sync(
        self, user, doc_id, job_name, source_type, _run,
        lock_wait_seconds=lock_wait_seconds, notify_skip=notify_skip, actor_id=actor_id, store_rebuild=store_rebuild,
    )


def _ingest_connector(
    self: Any,
    job_name: str,
    user: str,
    source_type: str,
    session_token: Optional[str],
    file_ids: Optional[List[str]],
    folder_ids: Optional[List[str]],
    recursive: bool,
    retriever: str,
    operation_mode: str,
    doc_id: Optional[str],
    sync_frequency: str,
    config: Any,
    idempotency_key: Optional[str],
    source_id: Optional[str],
    connection_id: Optional[str],
    actor_id: Optional[str] = None,
    folder_id: Optional[str] = None,
    retry_failed: bool = False,
    store_rebuild: dict | None = None,
) -> Dict[str, Any]:
    """The body of ``ingest_connector`` (same arguments); a sync runs it holding the source's index lock."""
    # Source id resolution mirrors ``ingest_worker`` / ``remote_worker``:
    # sync mode reuses ``doc_id``; otherwise the caller-supplied
    # ``source_id`` (minted by the HTTP route and already echoed to the
    # client) wins; fall back to ``_derive_source_id`` only when neither
    # is supplied. Without rule (2) the no-idempotency-key path would
    # mint a fresh uuid4 here that the frontend has no way to correlate
    # SSE envelopes to.
    if operation_mode == "sync" and doc_id:
        source_uuid = str(doc_id)
    elif source_id:
        source_uuid = uuid.UUID(source_id)
    else:
        source_uuid = _derive_source_id(idempotency_key)
    source_id_for_events = str(source_uuid)

    # First-attempt gate: Celery retries re-run the body, and a
    # repeated ``queued`` here would oscillate the toast through
    # ``queued`` again between ``failed`` and ``completed``.
    queued = {
        "source_id": source_id_for_events,
        "job_name": job_name,
        "loader": source_type,
        "operation": operation_mode,
        **_task_id_field(self),
    }
    if self.request.retries == 0:
        _publish_source_event(
            user, actor_id,
            "source.ingest.queued",
            queued,
            scope={"kind": "source", "id": source_id_for_events},
        )
    else:
        # The failed attempt before cleared the Activity marker.
        _mark_ingest_running(user, actor_id, queued)

    self.update_state(state="PROGRESS", meta={"current": 1})

    try:
        if operation_mode == "upload" and (source_id or idempotency_key):
            refusal = _store_refusal_on_delivery(queued, user, actor_id)
            if refusal:
                return refusal
        with tempfile.TemporaryDirectory() as temp_dir:
            # Step 1: Initialize the appropriate loader
            self.update_state(
                state="PROGRESS",
                meta={"current": 10, "status": "Initializing connector"},
            )

            if not session_token and not connection_id:
                raise ValueError(f"{source_type} connector requires a connection")
            if connection_id:
                _require_own_connection(connection_id, user)

            if not ConnectorCreator.is_supported(source_type):
                raise ValueError(
                    f"Unsupported connector type: {source_type}. Supported types: {ConnectorCreator.get_supported_connectors()}"
                )

            remote_loader = ConnectorCreator.create_connector(
                source_type, session_token, connection_id=connection_id
            )
            if remote_loader.connection_id and str(remote_loader.connection_id) != str(connection_id or ""):
                # Named by a legacy session token: checked once it is known.
                _require_own_connection(remote_loader.connection_id, user)
            connection_id = remote_loader.connection_id

            # Create a clean config for storage
            api_source_config = {
                "file_ids": file_ids or [],
                "folder_ids": folder_ids or [],
                "recursive": recursive,
            }

            # The selection as the provider lists it, before anything is
            # downloaded: a sync diffs it against what the index holds, and
            # an ingest records it so the next sync can.
            listing = _listing_of(remote_loader, api_source_config)
            # How big the selection is, from the listed sizes alone. A listing
            # that read nothing (an outage) says nothing about its size.
            estimate = (
                estimate_listing(listing.entries)
                if listing is not None and (listing.complete or listing.entries)
                else None
            )
            if store_rebuild and listing is not None and (not listing.complete or not listing.entries):
                raise RuntimeError(_INCOMPLETE_STORE_REBUILD)
            if operation_mode == "sync" and doc_id and not store_rebuild:
                outcome = _sync_connector_changes(
                    self, user=user, actor_id=actor_id, job_name=job_name, source_type=source_type,
                    source_id=source_id_for_events, loader=remote_loader, selection=api_source_config,
                    listing=listing, config=config, retry_failed=retry_failed,
                )
                if outcome is not None:
                    return outcome
                previous_failed = _source_failed_files(source_id_for_events, user)
            else:
                previous_failed = {}

            # From here every listed file is downloaded and parsed (a first
            # ingest, or a sync that rebuilds the index). A selection over the
            # file cap, or clearly over the token cap by its listed sizes,
            # stops before that work; one near the cap goes on to the exact
            # count. An incremental sync never comes here, and a rebuild of a
            # source whose index was counted within the cap is not refused on
            # an estimate.
            token_limit = token_limit_for(user)
            if listing is not None:
                check_file_count(len(listing.entries))
            if estimate is not None:
                rebuild = operation_mode == "sync" and doc_id
                if not (rebuild and _indexed_within_limit(source_id_for_events, user, token_limit)):
                    check_listing(estimate, token_limit)
            # The files are read against the owner's token limit: reading stops
            # at the first that would pass it, and what fits is indexed. Only
            # for a connector that lists its selection: the files left out are
            # recorded by id in its manifest, so no later sync reads them again.
            budget = TokenBudget(token_limit) if listing is not None else None
            # Estimated not to fit: the files are fetched as they are read,
            # smallest first, so those past the limit are never downloaded.
            # Estimated to fit, everything is downloaded in one go as before,
            # and the budget only stops the parsing should the estimate be wrong.
            reading: Optional[_BudgetedRead] = None
            ocr_tally = None
            # Files whose listed size alone is clearly over the limit: left out unread.
            by_estimate: Dict[str, int] = {}

            # Step 2: Download files to temp directory
            self.update_state(
                state="PROGRESS", meta={"current": 20, "status": "Downloading files"}
            )
            if budget is not None and budget.limit and estimate is not None and estimate.tokens > budget.limit:
                by_estimate = too_big_by_estimate(listing.entries, budget.limit)
                to_read = [
                    entry for entry in budget_order(listing.entries, budget.limit) if entry.id not in by_estimate
                ]
                if not to_read:
                    raise nothing_fits(
                        token_limit, len(listing.entries),
                        next(entry.path for entry in listing.entries if entry.id in by_estimate),
                    )
                with _ocr_billed(user, actor_id, source_id_for_events, connection_id, config=config) as ocr_tally:
                    try:
                        reading = _read_within_budget(
                            self, loader=remote_loader, entries=to_read,
                            base_dir=temp_dir, user=user, actor_id=None, source_id=source_uuid, budget=budget,
                            # With nothing read there is nothing to index: the reader's error says why.
                            nothing_read_ok=False,
                        )
                    finally:
                        if operation_mode == "sync":
                            # Spent whether or not the rebuild goes on to finish; a
                            # new source's row exists only after its upload.
                            _save_source_ocr(source_id_for_events, user, ocr_tally)
                if store_rebuild:
                    _require_complete_ocr(reading.reader, reading.raw_docs)
                try:
                    selection_fingerprint = remote_loader.sync_fingerprint(api_source_config)
                except ConnectorAuthError:
                    raise
                except Exception:  # noqa: BLE001 - the next sync is then a full one
                    selection_fingerprint = None
                download_info = {
                    **reading.downloaded,
                    "empty_result": not reading.downloaded["files_downloaded"],
                    "sync_fingerprint": selection_fingerprint,
                }
            else:
                download_info = remote_loader.download_to_directory(
                    temp_dir, api_source_config
                )
            files_downloaded = int(download_info.get("files_downloaded") or 0)
            files_failed, folders_failed = _connector_download_losses(download_info)
            # Left out on purpose before download (code folders, media, oversized
            # files): reported by reason, never as a failure.
            skipped = _listing_skipped(listing, download_info)
            counts = (
                f"downloaded={files_downloaded} failed={files_failed} folders_failed={folders_failed} "
                f"skipped={int(download_info.get('files_skipped') or 0)}"
            )
            if download_info.get("error"):
                raise ConnectorDownloadError(f"Could not download from {source_type}: {download_info['error']}")
            if store_rebuild and (
                files_failed or folders_failed or not files_downloaded or download_info.get("empty_result")
            ):
                raise RuntimeError(_INCOMPLETE_STORE_REBUILD)
            if (files_failed or folders_failed) and not files_downloaded:
                raise ConnectorDownloadError(
                    f"None of the selected files could be downloaded from {source_type} "
                    f"({files_failed} files and {folders_failed} folders failed). Try again later."
                )
            # What failed is left out of this index and recorded, and the next
            # sync retries only those files.
            partial = (
                {"partial": True, "files_failed": files_failed, "folders_failed": folders_failed}
                if files_failed or folders_failed
                else {}
            )
            if partial:
                logging.error(f"Partial download from {source_type} for source {source_id_for_events}: {counts}")
            else:
                logging.info(f"Downloaded from {source_type} for source {source_id_for_events}: {counts}")

            if download_info.get("empty_result", False) or not files_downloaded:
                logging.warning(f"No files were downloaded from {source_type}")
                # Connector returned no files — surface as a benign
                # ``completed`` event with zero tokens so the toast
                # closes out cleanly instead of waiting on polling.
                _publish_source_event(
                    user, actor_id,
                    "source.ingest.completed",
                    {
                        "source_id": source_id_for_events,
                        "job_name": job_name,
                        "loader": source_type,
                        "operation": operation_mode,
                        **_task_id_field(self),
                        "tokens": 0,
                        "no_changes": True,
                        **skipped,
                    },
                    scope={"kind": "source", "id": source_id_for_events},
                )
                # Create empty result directly instead of calling a separate method
                return {
                    "name": job_name,
                    "user": user,
                    "tokens": 0,
                    "type": source_type,
                    "source_config": api_source_config,
                    "directory_structure": "{}",
                    **skipped,
                }

            # Step 3: Use SimpleDirectoryReader to process downloaded files
            self.update_state(
                state="PROGRESS", meta={"current": 40, "status": "Processing files"}
            )
            if listing is not None and listing.complete:
                # Only a complete listing names every file: an incomplete one
                # would have files that did download pruned unreported.
                _prune_unlisted(temp_dir, listing)
            listing_partial = _listing_partial(listing)
            if listing_partial and not partial:
                partial = listing_partial
            if reading is not None:
                # Read while it was fetched, above.
                reader, raw_docs = reading.reader, reading.raw_docs
            else:
                reader = SimpleDirectoryReader(
                    input_dir=temp_dir,
                    recursive=True,
                    required_exts=list(SUPPORTED_SOURCE_EXTENSIONS),
                    exclude_hidden=True,
                    file_metadata=filename_metadata,
                    parse_cache_user=user,
                )
                check_file_count(len(getattr(reader, "input_files", None) or []))
                # Parsing/OCR fills 40-60% of the bar; embedding takes 60-100%.
                # Remote OCR is billed, as it is sent, to whoever pays for the source.
                with _ocr_billed(user, actor_id, source_id_for_events, connection_id, config=config) as ocr_tally:
                    try:
                        raw_docs = reader.load_data(
                            progress_callback=_make_parse_progress_callback(
                                self, user, source_uuid, start_pct=40, end_pct=60,
                            ),
                            **({"budget": budget} if budget is not None else {}),
                        )
                    finally:
                        if operation_mode == "sync":
                            # Spent whether or not the rebuild goes on to finish; a
                            # new source's row exists only after its upload.
                            _save_source_ocr(source_id_for_events, user, ocr_tally)
                if store_rebuild:
                    _require_complete_ocr(reader, raw_docs)
            # A file no parser could read is left out of the index (load_data
            # logs each one); the ingest fails only when every file did.
            unparsed = _unparsed_files_report(reader, temp_dir)
            if unparsed:
                logging.error(
                    f"{unparsed['files_unparsed']} file(s) from {source_type} could not be parsed for source "
                    f"{source_id_for_events}: {', '.join(unparsed['unparsed_files'])}"
                )
            directory_structure = getattr(reader, "directory_structure", {})
            # A file indexed without every page counts as failed too, so a
            # later sync reads it again; its chunks stay.
            partly = _incomplete_files(raw_docs, temp_dir)
            # A downloaded file the reader passed over (a hidden name, a type no
            # parser reads) is not indexed: recorded, so the manifest doesn't claim it.
            taken = {os.path.relpath(str(path), temp_dir) for path in getattr(reader, "input_files", None) or []}
            passed_over = {
                entry.path: (incremental.PERMANENT, "not a file DocsGPT reads")
                for entry in (listing.entries if listing is not None else [])
                if entry.path not in taken and os.path.isfile(os.path.join(temp_dir, entry.path))
            }
            if reading is not None:
                # Known from their names, so they were not downloaded either.
                passed_over.update({
                    entry.path: (incremental.PERMANENT, "not a file DocsGPT reads") for entry in reading.unreadable
                })

            # Step 4: Process documents (chunking, embedding, etc.), each
            # chunk keeping its file's path, its link in the service and its
            # document identity (by the listing, else by the id the download gave).
            cfg = SourceConfig.parse(config)
            file_urls = download_info.get("file_urls") or {}
            listed_files = {
                **{
                    path: FileEntry(id=str(file_id), path=path, url=file_urls.get(path))
                    for path, file_id in (download_info.get("file_ids") or {}).items()
                    if file_id
                },
                **(listing.by_path() if listing is not None else {}),
            }
            raw_docs = _connector_chunks(raw_docs, cfg, temp_dir, file_urls, source_id_for_events, listed_files)
            chunks_by_path: Dict[str, List[Any]] = {}
            for doc in raw_docs:
                chunks_by_path.setdefault(str((doc.extra_info or {}).get("source") or ""), []).append(doc)

            # The files left out for the token limit: those over the whole
            # limit on their own (by their listed size, unread, or as parsed),
            # those the reader stopped before, and those whose chunks (which an
            # overlap makes a little larger than the text the reader counted)
            # no longer fit, in the order the files were read. They are
            # recorded as skipped, not failed, and nothing of them is indexed.
            over_paths: Dict[str, Optional[int]] = _over_budget(reader, temp_dir) if budget is not None else {}
            if by_estimate:
                over_paths.update({entry.path: None for entry in listing.entries if entry.id in by_estimate})
            if budget is not None and budget.limit:
                fits = TokenBudget(budget.limit)
                chunk_tokens = _chunk_tokens(chunks_by_path)
                for input_file in getattr(reader, "input_files", None) or []:
                    rel_path = os.path.relpath(str(input_file), temp_dir)
                    if rel_path in chunks_by_path and rel_path not in over_paths:
                        if not fits.admit(chunk_tokens[rel_path]):
                            over_paths[rel_path] = chunk_tokens[rel_path]
            listed_by_path = listing.by_path() if listing is not None else {}
            over_limit = {
                listed_by_path[path].id: over_tokens
                for path, over_tokens in over_paths.items() if path in listed_by_path
            }
            # The files that need OCR which may not run for this ingest (the
            # payer is out of allowance, or there is none). Not failures: one
            # with no text without OCR is left out, one with a text layer is
            # indexed from it, and both are recorded so the first sync for
            # which OCR may run reads them again.
            ocr_left_out_paths, ocr_kept_paths = _ocr_refused_files(reader, raw_docs, temp_dir)
            ocr_left_out = {
                listed_by_path[path].id: reason
                for path, reason in ocr_left_out_paths.items() if path in listed_by_path
            }
            if ocr_left_out_paths:
                left_files = {
                    path: entry for path, entry in incremental.structure_files(directory_structure).items()
                    if path not in ocr_left_out_paths
                }
                directory_structure = incremental.structure_from_files(left_files)
            if over_paths:
                if not set(chunks_by_path) - set(over_paths):
                    # Nothing was admitted. A file over the limit on its own
                    # does not stop the read, so every file that was read is
                    # one (but for a first file within a chunk overlap of the
                    # whole limit, which the reader's count lets in and the
                    # chunk count does not).
                    in_the_way = next(
                        (path for path, read in over_paths.items() if read is not None), next(iter(over_paths)),
                    )
                    # Scans OCR may not read are not over the limit: the error says why they are out.
                    waiting = [path for path in ocr_left_out_paths if path not in over_paths]
                    raise nothing_fits(
                        token_limit, len(listing.entries), in_the_way,
                        ocr=_worst_ocr_refusal(ocr_left_out_paths[path] for path in waiting),
                        ocr_files=len(waiting),
                    )
                for path in over_paths:
                    chunks_by_path.pop(path, None)
                    partly.pop(path, None)
                raw_docs = [
                    doc for doc in raw_docs if str((doc.extra_info or {}).get("source") or "") in chunks_by_path
                ]
                kept_files = {
                    path: entry for path, entry in incremental.structure_files(directory_structure).items()
                    if path not in over_paths
                }
                directory_structure = incremental.structure_from_files(kept_files)
            # In the listing, and not in the index on purpose.
            not_indexed = set(over_limit) | set(ocr_left_out)
            failed_files = _connector_failed_files(
                listing, download_info, {**passed_over, **_reader_failures(reader, temp_dir), **partly}, temp_dir,
                previous_failed, left_out=not_indexed, config=config,
                language_warnings=_reader_language_warnings(reader),
            )
            language_warning = (
                _connector_language_warning(failed_files) if listing is not None
                else summarize_warnings(_reader_language_warnings(reader))
            )
            indexed_anyway = {listed_by_path[p].id for p in partly if p in listed_by_path}
            docs = [Document.to_vector_format(raw_doc) for raw_doc in raw_docs]
            # The rows of the documents the index will hold, kept until it is stored (decision D39).
            document_records = connector_records(
                docs, listed_files.values(), incremental.structure_files(directory_structure),
                fetched_at=datetime.datetime.now(datetime.timezone.utc),
            )
            tokens = count_tokens_docs(docs)
            skipped_files = _over_limit_skips(
                over_limit, listing.by_id() if listing is not None else {}, token_limit, tokens,
                estimates=by_estimate,
            )
            skipped_files.update(_ocr_skips(
                {
                    **{
                        listed_by_path[path].id: reason
                        for path, reason in ocr_kept_paths.items()
                        if path in listed_by_path and path in chunks_by_path
                    },
                    **{file_id: reason for file_id, reason in ocr_left_out.items() if file_id not in over_limit},
                },
                listing.by_id() if listing is not None else {},
            ))
            if store_rebuild and (
                unparsed or partly or failed_files or skipped_files or passed_over
                or ocr_left_out_paths or ocr_kept_paths or over_paths or not chunk_totals(docs)["chunk_count"]
                or (listing is not None and set(listed_by_path) - set(chunks_by_path))
            ):
                raise RuntimeError(_INCOMPLETE_STORE_REBUILD)
            # A last guard: the budget above keeps a connector that lists from reaching it.
            check_token_count(tokens, token_limit if budget is not None else None)

            # Validate operation_mode here too (the source_uuid path
            # at the top of the function only branches on the
            # sync+doc_id combination; surfacing the wrong-mode error
            # this far in matches the legacy behaviour).
            if operation_mode == "sync" and not doc_id:
                logging.error(
                    "Invalid doc_id provided for sync operation: %s", doc_id
                )
                raise ValueError("doc_id must be provided for sync operation.")
            if operation_mode not in ("upload", "sync"):
                raise ValueError(f"Invalid operation_mode: {operation_mode}")

            vector_store_path = os.path.join(temp_dir, "vector_store")
            os.makedirs(vector_store_path, exist_ok=True)

            # A sync rebuilds the index under a staging id where the store can
            # swap it in at once, so searches read the old index until the new
            # one is complete (``docsgpt.vectorstore.staged_rebuild``).
            staged = staged_index_id(source_id_for_events) if operation_mode == "sync" else None
            # The chunks added by hand (D23) are carried into the rebuilt index.
            hand_added: List[Any] = []
            carry_record: Optional[Dict[str, Any]] = None
            hand_tokens = 0
            carried = _Carried()
            if operation_mode == "sync" and not store_rebuild:
                carried = _carry_into_rebuild(source_id_for_events, user, {}, incremental.source_path_key)
                hand_added, carry_record, hand_tokens = carried.docs, carried.record, carried.tokens
                # The index is rebuilt now: until it is stored again, neither a
                # manifest nor a fingerprint vouches for it, so a sync that dies
                # here leaves the next one a full sync. A rebuild in place keeps
                # what it carries there meanwhile.
                _save_source_sync_state(source_id_for_events, remote_files=carry_record, fingerprint=None)
            self.update_state(
                state="PROGRESS", meta={"current": 60, "status": "Storing documents"}
            )
            embedded = embed_and_store_documents(
                [*docs, *hand_added], vector_store_path, source_uuid, self,
                attempt_id=getattr(self.request, "id", None),
                user_id=user,
                actor_id=actor_id,
                progress_start=60, progress_end=100,
                index_id=staged,
            )
            assert_index_complete(source_uuid)
            if carry_record is not None:
                # The index holds what it carried now.
                _save_source_sync_state(source_id_for_events, remote_files=None)

            # The fingerprint lets the next sync skip an unchanged selection,
            # and the manifest change only what changed. Both are kept when a
            # file failed: the failed files are recorded beside them, and the
            # next sync retries only those (a new ingest version, for a
            # parser added since, makes it a full sync).
            remote_data = {"provider": source_type, **api_source_config}
            sync_fingerprint = _connector_sync_fingerprint(download_info.get("sync_fingerprint"), config)
            if listing is None and (partial or unparsed or partly):
                # A loader that can't list names no failed file by id, so none
                # could be retried alone: the next sync downloads everything.
                sync_fingerprint = None
            # With a manifest, the fingerprint is stored with it and the failed
            # files, in one write after the upload: a fingerprint stored without
            # them would vouch for files the index lacks.
            if (listing is not None and not listing.complete) or skipped_files:
                # It would vouch for an index built from part of the selection.
                sync_fingerprint = None
            # A staged rebuild stores it only once the new index is swapped in:
            # stored with the upload, it would vouch for a swap that may fail.
            upload_fingerprint = sync_fingerprint if listing is None and not staged else None
            if upload_fingerprint:
                remote_data["sync_fingerprint"] = upload_fingerprint
            if failed_files:
                remote_data["failed_files"] = incremental.dump_failed_files(failed_files)
            remote_files = None
            # From a complete listing only: files an incomplete one missed are
            # in the index too, and a manifest without them would never remove
            # them; the next sync is then a full one again.
            if listing is not None and listing.complete:
                remote_files = incremental.build_manifest(
                    "connector",
                    incremental.settings_key(config, _CONNECTOR_INGEST_VERSION, settings.EMBEDDINGS_NAME),
                    incremental.manifest_from_listing(
                        listing, _chunk_tokens(chunks_by_path),
                        left_out=(set(failed_files) - indexed_anyway) | not_indexed,
                    ),
                    skipped=skipped_files,
                )
            limit_state = (
                _ingest_limit_state(
                    skipped_files,
                    indexed_files=len(listing.entries) - len((set(failed_files) - indexed_anyway) | not_indexed),
                    total_files=len(listing.entries), indexed_tokens=tokens, limit=token_limit,
                )
                if listing is not None else None
            )
            # The files waiting for OCR: by the manifest when there is one,
            # else by what this read counted.
            ocr_state = (
                _ocr_skipped_state(skipped_files) if listing is not None
                else (ocr_tally.refused() if ocr_tally is not None else None)
            )

            # Step 6: Upload index files
            file_data = {
                "user": user,
                "name": job_name,
                "tokens": tokens + hand_tokens,
                **chunk_totals([*docs, *hand_added]),
                "id": source_id_for_events,
                "type": "connector:file",
                "remote_data": json.dumps(remote_data),
                "directory_structure": json.dumps(directory_structure),
                "sync_frequency": sync_frequency,
            }
            if operation_mode == "sync":
                # The API keeps the row's own settings (a wiki conversion or a
                # schedule change may have landed since the row was read) and
                # stores only the fingerprint; an empty one clears it.
                file_data["operation"] = "sync"
                file_data["sync_fingerprint"] = upload_fingerprint or ""
            elif config:
                file_data["config"] = json.dumps(config)

            file_data["last_sync"] = datetime.datetime.now(datetime.timezone.utc)

            if store_rebuild:
                file_data["store_rebuild"] = json.dumps(store_rebuild)
            elif operation_mode == "sync":
                try:
                    with db_session() as conn:
                        repo = SourcesRepository(conn)
                        src = repo.get_any(source_id_for_events, user)
                        if src is not None:
                            repo.update(
                                str(src["id"]), user,
                                {"date": file_data["last_sync"]},
                            )
                except Exception as upd_err:
                    logging.warning(
                        "Failed to update last_sync for source %s: %s",
                        source_id_for_events,
                        upd_err,
                    )

            if folder_id and operation_mode != "sync":
                file_data["folder_id"] = folder_id
            if staged:
                # The model and totals wait for the swap, as the fingerprint does.
                file_data["staged"] = "1"
            refused = _upload_refusal(upload_index(vector_store_path, file_data))
            if refused:
                if staged:
                    discard_staged_index(source_id_for_events)
                return _skip_refused_sync(self, user, source_id_for_events, job_name, source_type, refused, actor_id)
            recorded = True
            if staged:
                recorded = _publish_staged_index(
                    source_id_for_events, staged, embedded, file_data, document_records,
                    legacy_chunk_count([*docs, *hand_added]),
                )
            else:
                # Stored whole (a first ingest, or a rebuild in place): the rows follow it now.
                _replace_source_documents(
                    source_id_for_events, document_records, legacy_chunk_count([*docs, *hand_added]),
                )
            # The rebuilt index is live: the mark says which chunks added by hand it holds.
            _write_manual_mark(source_id_for_events, carried)
            if connection_id:
                _link_source_to_connection(source_id_for_events, connection_id)
            if operation_mode != "sync":
                # A new source's row exists only now; a sync stored its totals earlier.
                _save_source_ocr(source_id_for_events, user, ocr_tally)
            if listing is not None:
                # Partial while files are left out as over the limit; cleared when everything fits.
                _save_ingest_limit(source_id_for_events, user, limit_state, actor_id)
            _save_ocr_skipped(
                source_id_for_events, user, ocr_state, actor_id, language_warning=language_warning,
            )
            try:
                # Neither manifest nor fingerprint for an index the row doesn't describe: the next sync rebuilds.
                if recorded:
                    _save_source_sync_state(
                        source_id_for_events, remote_files=remote_files, failed_files=failed_files,
                        **({"fingerprint": sync_fingerprint} if listing is not None or staged else {}),
                    )
            except Exception as err:  # noqa: BLE001 - the index is stored; the next sync is only a full one
                logging.warning(f"Could not record what source {source_id_for_events} indexed: {err}")

            # Ensure we mark the task as complete
            self.update_state(
                state="PROGRESS", meta={"current": 100, "status": "Complete"}
            )

            logging.info(f"Remote ingestion completed: {job_name}")

            _publish_source_event(
                user, actor_id,
                "source.ingest.completed",
                {
                    "source_id": source_id_for_events,
                    "job_name": job_name,
                    "loader": source_type,
                    "operation": operation_mode,
                    **_task_id_field(self),
                    "tokens": tokens,
                    **partial,
                    **unparsed,
                    **({"files_failed": len(failed_files)} if failed_files else {}),
                    **skipped,
                    **_limit_fields(limit_state),
                    **_ocr_skipped_fields(ocr_state),
                    **_ocr_language_fields(language_warning),
                },
                scope={"kind": "source", "id": source_id_for_events},
            )
            if operation_mode == "sync":
                _maybe_enqueue_graph_sync(
                    cfg, source_id_for_events, user, getattr(self.request, "id", None), actor_id,
                )
            else:
                _maybe_enqueue_graph_extraction(cfg, source_id_for_events, user, actor_id)

            return {
                "user": user,
                "name": job_name,
                "tokens": tokens,
                "type": source_type,
                "id": source_id_for_events,
                # Partial while files are left out as over the token limit.
                "status": "partial" if limit_state else "complete",
                **partial,
                **unparsed,
                **({"files_failed": len(failed_files)} if failed_files else {}),
                **skipped,
                **_limit_fields(limit_state),
                **_ocr_skipped_fields(ocr_state),
                **_ocr_language_fields(language_warning),
            }
    except Exception as e:
        logging.error(f"Error during remote ingestion: {e}", exc_info=True)
        close_failed_ingest_progress(source_id_for_events, task=self, error=e)
        auth_rejected = isinstance(e, ConnectorAuthError)
        _publish_source_event(
            user, actor_id,
            "source.ingest.failed",
            {
                "source_id": source_id_for_events,
                "job_name": job_name,
                "loader": source_type,
                "operation": operation_mode,
                **_task_id_field(self),
                "error": _CONNECTOR_RECONNECT_MESSAGE if auth_rejected else str(e)[:1024],
                **({"reason": CONNECTOR_RECONNECT_REASON} if auth_rejected else _source_failure_fields(e)),
            },
            scope={"kind": "source", "id": source_id_for_events},
        )
        if auth_rejected:
            raise ConnectorAuthError(_CONNECTOR_RECONNECT_MESSAGE) from e
        raise


def mcp_oauth(
    self, config: Dict[str, Any], user_id: str = None, actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Worker to handle MCP OAuth flow asynchronously.

    Publishes SSE events at each phase boundary so the frontend can
    drive the OAuth popup directly from the push channel. The
    ``mcp.oauth.awaiting_redirect`` envelope carries the
    ``authorization_url`` once the upstream OAuth client surfaces it,
    eliminating the prior polling-only path for that URL.

    A team's sign-in is owned by the team (``user_id`` is its principal)
    and run for the Admin signing in (``actor_id``): its events go to that
    Admin's stream only, its tokens are written naming them, and the
    ``completed`` event names the team's connection the save picks up.
    A team's sign-in without an Admin never runs.

    Args:
        self: The bound Celery task.
        config: The MCP server config.
        user_id: Who owns the sign-in: the person, or a team's principal.
        actor_id: For a team's sign-in, the Admin signing in.

    Returns:
        ``{success, tools, tools_count}`` or ``{success: False, error}``.
    """

    # Bind ``task_id`` and the publish helpers OUTSIDE the outer try so
    # the ``except`` handler at the bottom can reach them even when an
    # early statement raises. Without this, ``publish_oauth`` would
    # UnboundLocalError on top of the original failure.
    task_id = self.request.id if getattr(self, "request", None) else None
    team = is_principal_id(user_id)
    actor_id = actor_id if team and actor_id and not is_principal_id(actor_id) else None
    if team and actor_id is None:
        logging.error("MCP OAuth for a team without the person signing in; not started")
        return {"success": False, "error": "OAuth init failed: nobody is signing in for the team"}
    # Events go to whoever is signing in, never to a team's own stream.
    recipient = actor_id or user_id

    def publish_oauth(event_type: str, payload: Dict[str, Any]) -> None:
        # MCP OAuth can be invoked without a route-bound user_id by
        # legacy paths. Skip the SSE publish in that case \u2014 the caller
        # has no per-user channel to subscribe to, and the status is
        # surfaced via the task's return value.
        if not recipient or task_id is None:
            return
        publish_user_event(
            recipient,
            event_type,
            {"task_id": task_id, **payload},
            scope={"kind": "mcp_oauth", "id": task_id},
        )

    def publish_awaiting_redirect(authorization_url: str) -> None:
        """Callback invoked by ``DocsGPTOAuth.redirect_handler`` once
        the OAuth client has minted the authorization URL.

        Carrying the URL on the SSE envelope lets the frontend open the
        popup directly from the event \u2014 the prior polling-only path
        for the URL is gone.
        """
        publish_oauth(
            "mcp.oauth.awaiting_redirect",
            {
                "message": "Awaiting OAuth redirect...",
                "authorization_url": authorization_url,
            },
        )

    try:
        import asyncio

        from docsgpt.agents.tools.mcp_tool import MCPTool

        publish_oauth("mcp.oauth.in_progress", {"message": "Starting OAuth..."})

        tool_config = config.copy()
        tool_config["oauth_task_id"] = task_id
        # Inject the awaiting-redirect publish callback. ``MCPTool`` pops
        # it out of the config and threads it into ``DocsGPTOAuth`` so
        # the publish fires synchronously from inside
        # ``redirect_handler`` \u2014 the only point where the URL is known.
        tool_config["oauth_redirect_publish"] = publish_awaiting_redirect
        # Who connected a team's account comes from the route, never the client's config.
        tool_config.pop("oauth_connected_by", None)
        previous_connected_by = tool_config.pop("oauth_previous_connected_by", None)
        if actor_id:
            tool_config["oauth_connected_by"] = actor_id
        mcp_tool = MCPTool(tool_config, user_id)

        async def run_oauth_discovery():
            if not mcp_tool._client:
                mcp_tool._setup_client()
            return await mcp_tool._execute_with_client("list_tools")

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        try:
            loop.run_until_complete(run_oauth_discovery())
            tools = mcp_tool.get_actions_metadata()
            # Teams write by connection ID. A new personal sign-in stays
            # private to this task until the user saves the server.
            written = {}
            if actor_id:
                written = {
                    "connection_id": mcp_tool.oauth_connection_id, "previous_connected_by": previous_connected_by,
                }
            elif config.get("oauth_separate_account"):
                written = {"separate_account": True}

            publish_oauth(
                "mcp.oauth.completed",
                {"tools": tools, "tools_count": len(tools), **written},
            )

            return {"success": True, "tools": tools, "tools_count": len(tools)}
        except Exception as e:
            error_msg = f"OAuth failed: {str(e)}"
            hint = mcp_tool.connection_hint
            logging.error("MCP OAuth discovery failed: %s", error_msg, exc_info=True)
            publish_oauth("mcp.oauth.failed", {"error": error_msg[:1024], **({"hint": hint} if hint else {})})
            return {"success": False, "error": error_msg}
        finally:
            loop.close()
    except Exception as e:
        error_msg = f"OAuth init failed: {str(e)}"
        logging.error("MCP OAuth init failed: %s", error_msg, exc_info=True)
        publish_oauth("mcp.oauth.failed", {"error": error_msg[:1024]})
        return {"success": False, "error": error_msg}


def reembed_wiki_page_worker(self, source_id, path, content_hash, user, idempotency_key=None):
    """Re-embed one wiki page after an edit, or purge its chunks on delete.

    Targeted delete of the page's existing chunks runs first, so a deleted
    page becomes a pure purge and an edited page is re-embedded cleanly. The
    chunk metadata shape matches the reingest path (``source``/``title``/
    ``filename``/``file_path``, each the page's tree path without the leading
    slash, as ``directory_structure`` keys it) so path lookups line up, and names
    the page revision embedded (``page_id``/``version``/``content_hash``).
    The page is marked ``embedded`` only while it is still at that version.

    The work holds the source's index lock (``source_index_lock``): pages
    re-embedded at once (a wiki conversion queues one task per page) would
    each save the whole FAISS index and drop the others' chunks. A source
    busy past the wait retries the task later; once the retries run out the
    page is marked ``failed``.

    Args:
        self: Celery task instance.
        source_id: Source the page belongs to.
        path: Page path; doubles as the chunk ``source`` metadata key.
        content_hash: The edit's content hash (idempotency anchor); empty for a purge.
        user: Owner identifier used to load the source row.
        idempotency_key: The task's key: the page id and version a re-embed
            was sent for (``wiki_reembed_key``), the only page a failure before
            the page is read marks ``failed``.

    Returns:
        A status dict: ``{"status", "added", "deleted"}`` on re-embed, or
        ``{"status": "deleted", "deleted": n}`` when the page is gone.

    Raises:
        celery.exceptions.Retry: The source was busy; the task runs again later.
        SourceBusy: Still busy after the last retry.
    """
    source_id = str(source_id)

    with db_readonly() as conn:
        source = SourcesRepository(conn).get_any(source_id, user)
    if not source:
        raise ValueError(f"Source {source_id} not found or access denied")
    source_id = str(source["id"])
    sent_for = _wiki_failure_mark(content_hash, idempotency_key)

    def _out_of_retries(_busy: SourceBusy) -> None:
        # The page it was sent for is not embedded, and says so.
        if sent_for is not None:
            with db_session() as conn:
                WikiPagesRepository(conn).set_embed_status(source_id, path, "failed", **sent_for)

    return _locked_or_retry(
        self, source_index_lock, source_id, lambda: _reembed_wiki_page(source, path, user, sent_for),
        _out_of_retries,
    )


def _wiki_failure_mark(content_hash: Any, idempotency_key: Optional[str]) -> Optional[Dict[str, Any]]:
    """Which page a wiki task that fails before it reads the page at its path marks ``failed``.

    A re-embed marks the page id and version its key names, never another
    page at the path. A purge (its key, or no key and no content hash) has no
    page of its own: a page made at the path since keeps its status. A
    re-embed sent with no key (before keys named the page) marks the page at
    the path.

    Args:
        content_hash: The hash the task was sent with; empty for a purge.
        idempotency_key: The task's key.

    Returns:
        ``set_embed_status``'s ``version``/``page_id`` arguments (empty for
        whatever page is at the path), or ``None`` to mark nothing.
    """
    target = wiki_reembed_target(idempotency_key)
    if target is not None:
        return {"page_id": target[0], "version": target[1]}
    if (idempotency_key and wiki_purge_target(idempotency_key)) or not content_hash:
        return None
    return {}


def _locked_or_retry(
    task: Any, lock: Callable[[str], Any], source_id: str, run: Callable[[], Dict[str, Any]],
    on_exhausted: Callable[[SourceBusy], None],
) -> Dict[str, Any]:
    """Run ``run`` holding ``lock`` on the source; a source busy past the wait retries the task later.

    Args:
        task: The bound Celery task.
        lock: ``source_index_lock`` or ``graph_extract_lock``.
        source_id: The source.
        run: The work.
        on_exhausted: Called with the error once the retries have run out.

    Returns:
        What ``run`` returned.

    Raises:
        celery.exceptions.Retry: The source was busy; the task runs again later.
        SourceBusy: Still busy after the last retry.
    """
    try:
        with lock(source_id):
            return run()
    except SourceBusy as busy:
        try:
            raise task.retry(exc=busy, countdown=BUSY_RETRY_COUNTDOWN_SECONDS)
        except SourceBusy as error:
            on_exhausted(error)
            raise


def _open_wiki_store(source_id: str) -> Any:
    """Open a wiki source's vector store, creating a FAISS index the source doesn't have yet.

    A wiki made from nothing (not converted from an ingested source) has no
    index files until its first page is embedded (FAISS), and opening an index
    that isn't stored raises.

    Args:
        source_id: The wiki source.

    Returns:
        The source's vector store.
    """
    from docsgpt.vectorstore.vector_creator import VectorCreator

    store_cls = VectorCreator.store_class(settings.VECTOR_STORE)
    extra = {"create_if_missing": True} if store_cls.builds_index_files() else {}
    return VectorCreator.create_vectorstore(settings.VECTOR_STORE, source_id, settings.EMBEDDINGS_KEY, **extra)


def _purge_wiki_page_chunks(store: Any, path: str) -> int:
    """Delete the chunks of the page at ``path``, under either path form; returns how many went.

    Chunks embedded before they named the page by its tree path carry the
    leading slash, so both forms go. A delete the store logs and doesn't
    count (MongoDB, Qdrant, Milvus, Elasticsearch) raises rather than leave
    the old text searchable: the page is then not re-embedded, and the task
    runs again.

    Args:
        store: The wiki's vector store.
        path: The page path.

    Returns:
        The number of chunks deleted.

    Raises:
        RuntimeError: Some of the page's chunks are still stored.
    """
    tree_path = wiki_tree_path(path)
    paths = [tree_path, f"/{tree_path}"]
    stale = store.chunk_ids_by_source_paths(paths)
    if not stale:
        return 0
    _delete_chunks_checked(store, stale, lambda: store.chunk_ids_by_source_paths(paths))
    return len(stale)


def _wiki_page_document_key(page: Dict[str, Any]) -> Optional[str]:
    """A page's document key (``wiki_page_key`` of its id), or None for a row without a page id."""
    try:
        return wiki_page_key(page.get("id")) if page.get("id") is not None and page.get("source_id") else None
    except ValueError:
        return None


def _row_time(value: Any) -> Optional[datetime.datetime]:
    """A page row's timestamp (a datetime, or ISO text as rows read back) as a datetime."""
    if isinstance(value, datetime.datetime):
        return value
    try:
        return datetime.datetime.fromisoformat(value) if isinstance(value, str) and value else None
    except ValueError:
        return None


def _wiki_page_record(page: Dict[str, Any], tree_path: str) -> Optional[DocumentRecord]:
    """A wiki page's catalog row: its key, path, file name, title, hash, version and the page's own times.

    Args:
        page: The page row embedded.
        tree_path: Its path without the leading slash.

    Returns:
        The record, or None for a row without a page id.
    """
    key = _wiki_page_document_key(page)
    if key is None:
        return None
    filename = posixpath.basename(tree_path) or tree_path
    return DocumentRecord(
        doc_key=key,
        path=tree_path,
        filename=filename,
        title=page.get("title") or filename,
        content_hash=page.get("content_hash"),
        version=str(page["version"]) if page.get("version") is not None else None,
        origin_created_at=_row_time(page.get("created_at")),
        origin_modified_at=_row_time(page.get("updated_at")),
    )


def _add_wiki_page_chunks(store: Any, cfg: SourceConfig, path: str, page: Dict[str, Any]) -> int:
    """Chunk a page and add its chunks to the store in one call; returns how many were added.

    Each chunk carries the page's document identity (``doc_id`` of
    ``wiki_page_key(page id)``, ``path`` = tree path, ``filename`` = its last
    segment, ``title`` = the page title, else that file name) beside the
    tree-path ``source``/``file_path`` the wiki's path lookups use.

    Args:
        store: The wiki's vector store.
        cfg: The source's config (its chunking settings).
        path: The page path.
        page: The page row.

    Returns:
        The number of chunks added.
    """
    tree_path = wiki_tree_path(path)
    filename = posixpath.basename(tree_path) or tree_path
    title = page.get("title") or filename
    doc_key = _wiki_page_document_key(page)
    chunker = ChunkerCreator.create_chunker(
        cfg.chunking.strategy,
        chunking_strategy=cfg.chunking.strategy,
        max_tokens=cfg.chunking.max_tokens,
        min_tokens=cfg.chunking.min_tokens,
        chunk_overlap=cfg.chunking.chunk_overlap,
        duplicate_headers=cfg.chunking.duplicate_headers,
    )
    chunks = chunker.chunk(
        documents=[
            Document(
                text=page["content"],
                extra_info={
                    "source": tree_path,
                    "title": title,
                    "filename": filename,
                    "file_path": tree_path,
                },
            )
        ]
    )

    texts, metadatas = [], []
    for chunk in chunks:
        # Start from what the chunker produced -- ``token_count`` above
        # all, which the source viewer reads per chunk -- and let the
        # page's own identity win over anything stale it inherited.
        metadata = dict(chunk.extra_info or {})
        metadata.update({"source": tree_path, "title": title, "filename": filename, "file_path": tree_path})
        if doc_key is not None:
            stamp_chunk_metadata(
                metadata, page["source_id"], doc_key, path=tree_path, filename=filename, title=title,
            )
        # Which page and revision the chunk was cut from.
        metadata.update(
            {
                "page_id": str(page["id"]) if page.get("id") is not None else None,
                "version": page.get("version"),
                "content_hash": page.get("content_hash"),
            }
        )
        texts.append(chunk.text)
        metadatas.append(metadata)
    # One call for the page: FAISS saves the whole index on every add.
    if texts:
        store.add_chunks(texts, metadatas)
    return len(texts)


def _write_wiki_page_document(source_id: str, page: Optional[Dict[str, Any]], path: str, added: int) -> None:
    """Keep the catalog in step with a page's chunks once they are stored or purged (D39).

    The page's row is written when its chunks were added; any other row at
    the page's path goes (a page deleted there, or one moved away and since
    embedded at its new path keeps its row, which names the new path).

    Args:
        source_id: The wiki source.
        page: The page embedded, or None when only its path was purged.
        path: The page path the task ran for.
        added: How many chunks were added.

    Raises:
        CatalogRepairUnrecorded: The write failed and the source could not be
            marked for a repair either; the page's task fails, so its retries
            write the row again.
    """
    tree_path = wiki_tree_path(path)
    record = _wiki_page_record(page, tree_path) if page is not None and added else None
    _write_page_documents(source_id, [record] if record is not None else [], [tree_path])


def _replace_wiki_page_chunks(store: Any, cfg: SourceConfig, source_id: str, path: str, page: Dict[str, Any]) -> int:
    """Add a page's new chunks after its old ones were purged, then write its catalog row (D39).

    A failed add drops the page's row before raising: its old chunks are
    gone, and a row never outlives its chunks.

    Args:
        store: The wiki's vector store.
        cfg: The source's config.
        source_id: The wiki source.
        path: The page path.
        page: The page row.

    Returns:
        The number of chunks added.
    """
    try:
        added = _add_wiki_page_chunks(store, cfg, path, page)
    except Exception:
        _write_wiki_page_document(source_id, None, path, 0)
        raise
    _write_wiki_page_document(source_id, page, path, added)
    return added


def _reembed_other_wiki_pages(
    store: Any, cfg: SourceConfig, source_id: str, done_path: str,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Re-embed every page of a wiki but ``done_path``, each marked at the version it embedded.

    A failed page is marked ``failed`` and the rest still run. A page whose
    old chunks were deleted before it failed holds no chunks; one that failed
    while its old chunks were being deleted may still hold the old model's.

    Args:
        store: The wiki's vector store.
        cfg: The source's config.
        source_id: The wiki source.
        done_path: The page this run already embedded.

    Returns:
        ``(the rows of the pages that failed, the paths of those whose old chunks may still be stored)``.
    """
    with db_readonly() as conn:
        pages = WikiPagesRepository(conn).list_for_source(source_id)
    failed: List[Dict[str, Any]] = []
    stale: List[str] = []
    for page in pages:
        if page["path"] == done_path:
            continue
        status = "embedded"
        purged = False
        try:
            _purge_wiki_page_chunks(store, page["path"])
            purged = True
            _replace_wiki_page_chunks(store, cfg, source_id, page["path"], page)
        except Exception:
            logging.exception("Re-embedding wiki page %s of %s failed", page["path"], source_id)
            failed.append(page)
            if not purged:
                stale.append(page["path"])
            status = "failed"
        with db_session() as conn:
            WikiPagesRepository(conn).set_embed_status(
                source_id, page["path"], status, version=page.get("version"), page_id=page.get("id"),
            )
    return failed, stale


def _queue_failed_wiki_pages(source_id: str, user: str, pages: List[Dict[str, Any]]) -> None:
    """Queue one re-embed per page that failed during a model rebuild, so a passing failure heals itself.

    The key is the page's own re-embed key plus the model, so it is not
    answered from the cached result of the page's earlier re-embed, and a
    later rebuild for another model gets a key of its own. The task runs
    after the model is stamped, so it re-embeds its page only: a page that
    fails every time ends ``failed`` once the task's retries run out, and
    queues nothing more.

    Args:
        source_id: The wiki source.
        user: Its owner.
        pages: The rows of the pages that failed.
    """
    from docsgpt.api.user.tasks import reembed_wiki_page

    for page in pages:
        reembed_wiki_page.delay(
            source_id,
            page["path"],
            page.get("content_hash") or "",
            user=user,
            idempotency_key=f"{wiki_reembed_key(page)}:rebuild:{settings.EMBEDDINGS_NAME}",
        )


def _reembed_wiki_page(
    source: Dict[str, Any], path: str, user: str, sent_for: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """The body of ``reembed_wiki_page_worker``, run holding the source's index lock.

    Everything from opening the store on runs inside the ``try``, so any
    failure leaves the page ``failed`` rather than ``pending`` (a page that no
    longer exists has no row to mark).

    A wiki whose stored ``model`` is not the configured one re-embeds every
    page here (D8): the pages are the source of truth, so nothing needs
    re-ingesting, and the source names the new model once no page holds the
    old model's chunks. A page that failed after its old chunks were deleted
    stays ``failed`` and gets a re-embed task of its own; one whose old
    chunks are still stored fails the task, so its retry rebuilds again.

    Args:
        source: The source row.
        path: The page path.
        user: The source owner.
        sent_for: What a failure before the page is read marks
            (``_wiki_failure_mark``); a failure after marks the page read,
            whose chunks were purged.

    Returns:
        The status dict ``reembed_wiki_page_worker`` returns, with
        ``failed_pages`` when other pages of a rebuild failed and were queued.

    Raises:
        RuntimeError: A page's old chunks could not be deleted, this page's
            or, in a rebuild, another's.
    """
    source_id = str(source["id"])
    cfg = SourceConfig.parse(source.get("config"))
    # The page and version embedded: the status is written only while the page
    # is still that row at that version, so an edit made meanwhile stays pending
    # for its own re-embed, and a page made again at the path is left alone.
    version = None
    page_id = None
    page: Optional[Dict[str, Any]] = None
    read = False

    try:
        store = _open_wiki_store(source_id)
        deleted = _purge_wiki_page_chunks(store, path)

        with db_readonly() as conn:
            page = WikiPagesRepository(conn).get_by_path(source_id, path)
        read = True

        if page is None:
            # The page's chunks are gone: so is its row (and any other row at the path).
            _write_wiki_page_document(source_id, None, path, 0)
            _record_index_totals(store, source_id, user)
        else:
            version = page.get("version")
            page_id = page.get("id")

            added = _replace_wiki_page_chunks(store, cfg, source_id, path, page)

            with db_session() as conn:
                marked = WikiPagesRepository(conn).set_embed_status(
                    source_id, path, "embedded", version=version, page_id=page_id,
                )
                if not marked:
                    logging.info(
                        "Wiki page %s of %s changed while it embedded; its own re-embed follows", path, source_id,
                    )
    except Exception:
        # Before the read, only the page the task was sent for; after it, the page read (none for a purge).
        mark = ({"version": version, "page_id": page_id} if page is not None else None) if read else sent_for
        if mark is not None:
            with db_session() as conn:
                WikiPagesRepository(conn).set_embed_status(source_id, path, "failed", **mark)
        raise

    if page is None:
        # The page a converted wiki's agent move waited for may be the one deleted.
        _finish_wiki_agent_move(source_id, user)
        return {"status": "deleted", "deleted": deleted}

    # Read now, under the lock: an earlier task may have re-embedded the wiki already.
    with db_readonly() as conn:
        current = SourcesRepository(conn).get_any(source_id, user) or {}
    from docsgpt.storage.db.source_record import same_model
    from docsgpt.vectorstore.model_registry import DEFAULT_LEGACY

    stored_model = current.get("model")
    # A wiki created before the model was recorded carries NULL: its vectors
    # are the legacy model's, as the boot mismatch check reads it. An alias
    # names the same model, so it needs no rebuild.
    rebuild = not same_model(stored_model or DEFAULT_LEGACY, settings.EMBEDDINGS_NAME)
    failed, stale = _reembed_other_wiki_pages(store, cfg, source_id, path) if rebuild else ([], [])
    if not stale and (rebuild or stored_model is None):
        # No chunk of the old model is left; stamping a NULL also heals it. A
        # page that failed after its old chunks went holds none until its
        # own re-embed, queued below, succeeds.
        with db_session() as conn:
            SourcesRepository(conn).update(source_id, user, {"model": settings.EMBEDDINGS_NAME})

    _record_index_totals(store, source_id, user)
    if stale:
        # The old model's chunks of these pages are still searchable, so the
        # source keeps the old model and the task's retry rebuilds the wiki again.
        raise RuntimeError(
            f"Wiki {source_id} keeps model {stored_model}: {len(stale)} page(s) kept chunks of the old model "
            f"and {len(failed)} failed to re-embed with {settings.EMBEDDINGS_NAME}"
        )
    _queue_failed_wiki_pages(source_id, user, failed)
    # A converted wiki's agents move once its last page has embedded.
    _finish_wiki_agent_move(source_id, user)
    result: Dict[str, Any] = {"status": "embedded", "added": added, "deleted": deleted}
    if failed:
        result["failed_pages"] = [page["path"] for page in failed]
    return result


def _alias_fields(aliases: List[str]) -> Dict[str, Any]:
    """A page leaf's ``requested_urls`` field, or ``{}`` for a page nothing redirected to."""
    return {"requested_urls": list(aliases)} if aliases else {}


def _tree_of(row: Dict[str, Any]) -> Dict[str, Any]:
    """A source row's ``directory_structure``, or ``{}`` when it holds none."""
    structure = row.get("directory_structure")
    return structure if isinstance(structure, dict) else {}


def _listed_page_keys(config: Dict[str, Any]) -> set:
    """The ``page_key`` of every page entry in a Website config."""
    return {_web_page_key(e["url"]) for e in config.get("entries") or [] if e.get("mode") == "page"}


def _unique_page_path(path: str, taken: set) -> str:
    """``path``, or the first ``stem-N.md`` (N from 2) not in ``taken``, as ``dedupe_virtual_paths`` names them."""
    if path not in taken:
        return path
    stem = path[: -len(".md")] if path.endswith(".md") else path
    suffix = 2
    while f"{stem}-{suffix}.md" in taken:
        suffix += 1
    return f"{stem}-{suffix}.md"


def _delete_chunks_checked(store: Any, chunk_ids: List[str], relist: Callable[[], Iterable[str]]) -> None:
    """Delete chunks, raising unless every one of them is gone.

    ``delete_chunks`` returns a count, and MongoDB, Qdrant and Milvus report a
    failed delete only by not counting it. FAISS and pgvector also leave out
    ids they don't hold, so a short count alone can't tell a failure from a
    chunk that was already gone: the chunks are listed again, and only an id
    still listed is a failure.

    Args:
        store: The source's vector store.
        chunk_ids: The ids to delete.
        relist: Lists the ids the deleted chunks were found by (their pages' chunks now).

    Raises:
        RuntimeError: Some of the chunks are still stored.
        Exception: Whatever the delete or the listing raised.
    """
    ids = list(dict.fromkeys(str(chunk_id) for chunk_id in chunk_ids))
    if not ids:
        return
    deleted = store.delete_chunks(ids)
    if isinstance(deleted, int) and deleted >= len(ids):
        return
    left = set(ids) & {str(chunk_id) for chunk_id in relist()}
    if left:
        raise RuntimeError(f"{len(left)} of {len(ids)} chunks could not be deleted; the change was not saved")


def _website_page_targets(
    operation: str, pages: List[Tuple[str, str]], urls: Optional[List[str]], file_path: Optional[str],
    taken_paths: Iterable[str] = (), url: Optional[str] = None, requested: Optional[Dict[str, List[str]]] = None,
) -> Tuple[List[str], Dict[str, Dict[str, Any]], bool]:
    """What a ``website_pages`` run fetches, and where each page goes in the tree.

    A page already in the tree (matched by ``page_key``, so ``/docs/`` and
    ``/docs#a`` are one page, or by an address that redirected to it) keeps
    its path and has its stored copy replaced. A new page takes its virtual
    path, or a free ``-N`` variant of it when another leaf has that path.

    A refreshed page is found by its address in the tree as it is now (a sync
    may have moved it), and is fetched from the first address it was asked
    for, as a sync fetches its entry.

    Args:
        operation: ``add`` or ``refresh``.
        pages: ``(path, url)`` of the pages in the tree.
        urls: For ``add``: the addresses to fetch.
        file_path: For ``refresh``: the path the route saw, preferred when two leaves hold the page.
        taken_paths: Every leaf path in the tree, pages or not.
        url: For ``refresh``: the page's address.
        requested: ``{path: aliases}`` of the pages stored after a redirect (``_page_aliases``).

    Returns:
        ``(urls to fetch, {page key: {"path", "old_url"}}, include_host)``;
        ``old_url`` is the stored address of the page being replaced, or ``None``.

    Raises:
        ValueError: An unknown operation, or the page to refresh is no longer in the tree.
    """
    from docsgpt.parser.remote.base import url_to_virtual_path

    requested = requested or {}
    if operation == "refresh":
        key = _web_page_key(url or "")
        matches = [
            (path, page_url) for path, page_url in pages
            if key in {_web_page_key(u) for u in (page_url, *requested.get(path, ())) if u}
        ]
        if not matches:
            raise ValueError(f"The page {url} is no longer in this source")
        path, stored_url = next((m for m in matches if m[0] == file_path), matches[0])
        fetch_url = (requested.get(path) or [stored_url])[0]
        return [fetch_url], {_web_page_key(stored_url): {"path": path, "old_url": stored_url}}, False
    if operation != "add":
        raise ValueError(f"Unknown operation {operation!r}")
    stored = {}
    for path, url in pages:
        stored.setdefault(_web_page_key(url), (path, url))
    for path, url in pages:
        # An address that redirects to a stored page is that page.
        for alias in requested.get(path, ()):
            stored.setdefault(_web_page_key(alias), (path, url))
    include_host = len({urlsplit(u).netloc for _, u in pages} | {urlsplit(u).netloc for u in urls or []}) > 1
    taken = {path for path, _ in pages} | set(taken_paths)
    fetch: List[str] = []
    targets: Dict[str, Dict[str, Any]] = {}
    for url in urls or []:
        key = _web_page_key(url)
        if key in targets:
            continue
        fetch.append(url)
        if key in stored:
            targets[key] = {"path": stored[key][0], "old_url": stored[key][1]}
        else:
            path = _unique_page_path(url_to_virtual_path(url, include_host), taken)
            taken.add(path)
            targets[key] = {"path": path, "old_url": None}
    return fetch, targets, include_host


class PageOutOfScope(ValueError):
    """A refreshed page now leads where the source's sites and skip rules don't reach; it was removed."""

    #: The ``reason`` on the ``source.ingest.failed`` event, for the UI's wording.
    reason = "out_of_scope"


def _refresh_in_scope(config: Dict[str, Any], addresses: Iterable[Optional[str]], final_url: str) -> bool:
    """Whether a sync would still keep a refreshed page fetched as ``final_url``.

    A page entry is fetched wherever it leads, so a page any of whose
    addresses an entry lists is kept. A page found by a site's crawl is kept
    only when some site entry's scope, skip rules included, accepts the
    address it was stored under now (a crawl drops a page that redirects out
    of scope). A config with no entries (an old source whose address didn't
    parse) can't say, and keeps it.

    Args:
        config: The source's Website config (an old url, crawler or sitemap
            source's converted one, which its syncs load too).
        addresses: The page's stored address, the one it was asked for, and
            the ones the fetch reported.
        final_url: The address the fetch answered from.

    Returns:
        False when a sync would drop the page.
    """
    from docsgpt.parser.remote.website_loader import SiteScope

    entries = config.get("entries") or []
    if not entries:
        return True
    listed = _listed_page_keys(config)
    if any(_web_page_key(address) in listed for address in addresses if address):
        return True
    skip = config.get("skip") or []
    return any(
        SiteScope(e["url"], e.get("path_prefix") or "", bool(e.get("include_subdomains")), skip).accepts(final_url)
        for e in entries
        if e.get("mode") == "site"
    )


def _update_page_graph(
    cfg: SourceConfig, source_id: str, user: str, task_id: Optional[str], old_chunk_ids: List[str],
    new_chunk_ids: Iterable[str] = (), actor_id: Optional[str] = None,
) -> None:
    """Bring a graphrag source's graph up to date after a page change, chunk by chunk.

    The deleted chunks' entities and relationships come out first (no LLM
    call); then ``extract_graph`` is queued, without a reset, for the new
    chunks only, keyed by the page task so each change gets its own run.

    A no-op for any other source, or when GraphRAG is unavailable. Never
    raises: a failure is logged and leaves the graph as it was, and the page
    change stands.

    Args:
        cfg: The source's config.
        source_id: The source.
        user: Its owner.
        task_id: The page task's id, for the extraction's idempotency key.
        old_chunk_ids: Ids of the chunks the change deleted.
        new_chunk_ids: Ids of the chunks the change stored, to extract.
        actor_id: Who asked for the change; the extraction bills them.
    """
    if cfg.kind != "graphrag":
        return
    from docsgpt.graphrag import graphrag_available

    if not graphrag_available():
        return
    new_ids = [str(chunk_id) for chunk_id in new_chunk_ids]
    try:
        if old_chunk_ids:
            from docsgpt.graphrag.store import GraphStore

            GraphStore().delete_chunks(source_id, old_chunk_ids)
        if new_ids:
            from docsgpt.api.user.tasks import extract_graph

            key = f"extract-graph:{source_id}:pages:{task_id or uuid.uuid4().hex}"
            extract_graph.delay(source_id, user, idempotency_key=key, chunk_ids=new_ids, **_actor_kwargs(actor_id))
    except Exception as e:  # noqa: BLE001 - the page change is done; the graph catches up at the next build
        logging.warning(f"Could not update the graph of {source_id} after a page change: {e}", exc_info=True)


def _replace_web_page(store: Any, chunker: Any, doc: Document, path: str, old_url: Optional[str],
                      fetched_at: str, source_id: str,
                      fetch_inputs: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Store a fetched page's new chunks, in one batch; its previous copy stays until the tree is written.

    ``add_chunks`` stores all of them or none, so a page is never left with
    partial content. The old chunks are listed before anything is added, so
    only they are deleted once the tree lists the new copy (``_save_page_changes``).

    Args:
        store: The source's vector store.
        chunker: The source's chunker.
        doc: The fetched page; ``extra_info["source"]`` is its URL and
            ``extra_info["requested_urls"]`` the addresses that redirected to it.
        path: Its tree path.
        old_url: The stored address of the copy it replaces, if any.
        fetched_at: When it was fetched (ISO 8601).
        source_id: The source, whose identity the page's chunks are stamped with.
        fetch_inputs: The settings the page was extracted with (``_fetch_inputs``),
            kept with its validators.

    Returns:
        ``{"key", "path", "leaf", "old_url", "requested_urls", "old_ids",
        "new_ids", "documents", "record"}``: the tree change for the page, the
        chunks it replaces and the ones it added, its catalog row, and its
        sync manifest record (``None`` when it stored no chunk).

    Raises:
        Exception: Whatever adding the chunks raised; none of them stay.
    """
    url = doc.extra_info["source"]
    aliases = _page_aliases(url, doc.extra_info)
    doc.extra_info["file_path"] = path
    # pgvector refuses a NUL in a chunk's text, and JSONB one in its metadata
    # or the tree's leaf; the full ingest strips them too.
    title = strip_null_bytes(doc.extra_info.get("title"))
    from docsgpt.parser.remote.remote_documents import stamp_remote_documents

    # Its identity, now that its tree path is final.
    content_hashes = stamp_remote_documents([doc], source_id)
    # A copy stored under an asked-for address (before it redirected) is this page too.
    # A chunk added by hand under one of them stays (D23).
    old_ids = store.chunk_ids_by_source_paths([u for u in dict.fromkeys([old_url, url, *aliases]) if u], manual=False)
    texts: List[str] = []
    metadatas: List[Dict[str, Any]] = []
    token_count = 0
    size_bytes = 0
    for chunk in chunker.chunk(documents=[doc]):
        metadata = strip_null_bytes(dict(chunk.extra_info or {}))
        metadata.update({"source": url, "file_path": path})
        if title:
            metadata["title"] = title
        text = sanitize_content(chunk.text)
        texts.append(text)
        metadatas.append(metadata)
        token_count += count_tokens_windowed(text)
        size_bytes += len(text.encode("utf-8"))
    # One batch per page: FAISS saves the whole index once, not once per chunk.
    added = store.add_chunks(texts, metadatas) if texts else []
    documents = records_from_chunks(
        [{"text": text, "metadata": metadata} for text, metadata in zip(texts, metadatas)],
        content_hashes, fetched_at=datetime.datetime.fromisoformat(fetched_at),
    )
    new_ids = [chunk_id for chunk_id in added if chunk_id is not None]
    # What the next sync compares the page with (D21) and asks for it by (D22):
    # this copy's, never the one it replaced.
    record = None
    if texts:
        record = {**incremental.file_hashes(texts, metadatas), "tokens": token_count}
        fetch = incremental.fetch_validators(metadatas[0])
        if fetch:
            record["fetch"] = _with_fetch_inputs(fetch, fetch_inputs)
    leaf = {
        "type": "text/markdown",
        "size_bytes": size_bytes,
        "token_count": token_count,
        "url": url,
        "title": title,
        "fetched_at": fetched_at,
        **_alias_fields(aliases),
    }
    return {
        "key": _web_page_key(url),
        "path": path,
        "old_url": old_url,
        "requested_urls": aliases,
        "old_ids": old_ids,
        "new_ids": new_ids,
        "leaf": leaf,
        "documents": documents,
        "record": record,
    }


def _change_keys(change: Dict[str, Any]) -> set:
    """The ``page_key``s a page change covers: its address, the one it replaced and the ones that led to it."""
    keys = {change["key"]}
    for url in (change.get("old_url"), *change.get("requested_urls", ())):
        if url:
            keys.add(_web_page_key(url))
    return keys


def _apply_page_changes(structure: Dict[str, Any], changes: List[Dict[str, Any]]) -> List[str]:
    """Put replaced and added pages into a tree, in place.

    Any entry for the same page (by ``page_key``, the replaced address
    included) is removed first, so an address variant or a page that now
    redirects doesn't leave a second entry behind. A removed entry for the
    same fetched page hands its ``requested_urls`` on to the new one: a page
    two entries redirect to, added one entry at a time, keeps both. Each
    change gets ``stale_urls``, the addresses of the entries it removed that
    ``_replace_web_page`` did not list, whose chunks go with its old copy
    (``_save_page_changes``), and ``stale_paths``, the paths of the entries it
    removed other than its own, where those chunks are stored.

    Args:
        structure: ``directory_structure``.
        changes: ``_replace_web_page`` results.

    Returns:
        The tree paths written or removed.
    """
    from docsgpt.parser.remote.website_tree import remove_pages, set_page

    touched: List[str] = []
    for change in changes:
        keys = _change_keys(change)
        stale = [
            (path, leaf) for path, leaf in _tree_leaves(structure)
            if leaf.get("url") and _web_page_key(leaf["url"]) in keys
        ]
        url = change["leaf"]["url"]
        kept_aliases = [
            alias for _path, leaf in stale if _web_page_key(leaf["url"]) == change["key"]
            for alias in _page_aliases(leaf["url"], leaf)
        ]
        aliases = _page_aliases(url, {"requested_urls": [*kept_aliases, *change.get("requested_urls", ())]})
        leaf = {k: v for k, v in change["leaf"].items() if k != "requested_urls"}
        stale_paths = [path for path, _leaf in stale]
        listed = {url, change.get("old_url"), *change.get("requested_urls", ())}
        change["stale_urls"] = [leaf["url"] for _path, leaf in stale if leaf["url"] not in listed]
        change["stale_paths"] = [path for path in stale_paths if path != change["path"]]
        remove_pages(structure, stale_paths)
        set_page(structure, change["path"], {**leaf, **_alias_fields(aliases)})
        touched += [*stale_paths, change["path"]]
    return list(dict.fromkeys(touched))


def _tree_fields(row: Dict[str, Any], structure: Dict[str, Any]) -> Dict[str, Any]:
    """The fields a page change writes with a source's new tree.

    ``tokens`` follows the tree (and the chunks added by hand), and so does the page count of the source's
    Website report (``metadata.website.pages``), when it has one.

    Args:
        row: The source row the tree was read from.
        structure: Its new ``directory_structure``.

    Returns:
        The fields for ``SourcesRepository.update``.
    """
    from docsgpt.parser.remote.website_tree import count_pages, total_tokens

    fields: Dict[str, Any] = {
        "directory_structure": structure, "tokens": str(total_tokens(structure) + _manual_tokens(row.get("metadata"))),
    }
    metadata = row.get("metadata")
    if isinstance(metadata, dict) and isinstance(metadata.get("website"), dict):
        fields["metadata"] = {**metadata, "website": {**metadata["website"], "pages": count_pages(structure)}}
    return fields


def _record_index_totals(store: Any, source_id: str, user: str) -> None:
    """Store the chunk totals of the index as it is now, best effort (a page change is already written).

    An index that can't be listed stores unknown (NULL) totals, as :func:`store_totals` returns them: the
    totals from before the change no longer hold.

    Args:
        store: The source's vector store.
        source_id: The source.
        user: Its owner.
    """
    totals = store_totals(store)
    try:
        with db_session() as conn:
            SourcesRepository(conn).update(source_id, user, totals)
    except Exception:  # noqa: BLE001 - only the totals lag; the next change or sync counts again
        logging.warning("Could not store the chunk totals of source %s", source_id, exc_info=True)


def _delete_change_chunks(store: Any, change: Dict[str, Any], which: str) -> bool:
    """Delete a page change's old or new chunks, logging rather than raising.

    On a failure, ``change[which]`` keeps only the ids no longer stored (none
    when the store can't be listed), so a graph drops only the chunks that went.

    Args:
        store: The source's vector store.
        change: A ``_replace_web_page`` result.
        which: ``"old_ids"`` or ``"new_ids"``.

    Returns:
        False when some of them may still be stored.
    """
    ids = change[which]
    if not ids:
        return True
    urls = [change["leaf"]["url"]] + [
        u for u in (change.get("old_url"), *change.get("requested_urls", ()), *change.get("stale_urls", ())) if u
    ]

    def _listed() -> List[str]:
        return store.chunk_ids_by_source_paths(urls)

    try:
        _delete_chunks_checked(store, ids, _listed)
    except Exception:  # noqa: BLE001 - the tree is settled; the caller reports the rest
        logging.error(
            "Could not delete the %s chunks of %s; they stay stored: %s",
            "previous" if which == "old_ids" else "new", change["leaf"]["url"], ids, exc_info=True,
        )
        try:
            still = {str(chunk_id) for chunk_id in _listed()}
        except Exception:  # noqa: BLE001 - can't tell which went; the next full build settles the graph
            still = None
        change[which] = [] if still is None else [chunk_id for chunk_id in ids if str(chunk_id) not in still]
        return False
    return True


def _take_stale_copies(store: Any, change: Dict[str, Any], added: set) -> bool:
    """Add to a page change's ``old_ids`` the chunks of the tree entries it removed, in place.

    An entry for the same page under an address variant (``/b`` for a page
    now fetched as ``/b/``, after a redirect) holds chunks stored under that
    address, which ``_replace_web_page`` did not list: they go with the old
    copy. A failed listing is logged, as a failed delete is: the tree is settled.

    Args:
        store: The source's vector store.
        change: A ``_replace_web_page`` result, with its ``stale_urls`` (``_apply_page_changes``).
        added: The ids of every chunk the run stored, which never go.

    Returns:
        False when the listing failed, so those chunks may stay stored.
    """
    urls = [url for url in change.get("stale_urls", ()) if url]
    if not urls:
        return True
    try:
        found = store.chunk_ids_by_source_paths(urls, manual=False)
    except Exception:  # noqa: BLE001 - the tree is settled; those chunks stay stored
        logging.error("Could not list the chunks of %s's previous entries: %s", change["leaf"]["url"], urls,
                      exc_info=True)
        return False
    stale = [chunk_id for chunk_id in found if str(chunk_id) not in added]
    change["old_ids"] = list(dict.fromkeys([*change["old_ids"], *stale]))
    return True


def _mark_pages_pending(source_id: str, user: str, records: Dict[str, Optional[Dict[str, Any]]]) -> None:
    """Store the records of pages whose previous copy may still be stored as pending, best effort.

    The tree and the manifest already name the new copy; a pending record
    (no text hash) makes the next sync fetch the page whole and replace every
    chunk at its path, the old copy's included, rather than keep it by its hash.

    Args:
        source_id: The source.
        user: Its owner.
        records: ``{path: the record the page change stored}``.
    """
    try:
        with db_session() as conn:
            repo = SourcesRepository(conn)
            if repo.get_for_update(source_id, user) is None:
                return
            manifest = _manifest_with_pages(
                repo.get_remote_files(source_id),
                {path: incremental.pending_content_record(record) for path, record in records.items()},
            )
            if manifest is not None:
                repo.update(source_id, user, {"remote_files": manifest})
    except Exception:  # noqa: BLE001 - the change stands; the old copy stays until the page next changes
        logging.error("Could not mark pages of source %s for the next sync: %s", source_id, list(records),
                      exc_info=True)


def _manifest_with_pages(raw: Any, records: Dict[str, Optional[Dict[str, Any]]]) -> Optional[Dict[str, Any]]:
    """A Website source's sync manifest with the records of the pages a page change wrote or removed.

    A refreshed page's record holds its new copy's hashes and validators, so
    the next sync never takes the replaced copy's for the page as indexed: a
    ``304`` to the old ETag, or the old text back upstream, would otherwise
    keep the refreshed copy (D21, D22). A removed page's record goes.

    Args:
        raw: ``sources.remote_files`` as stored.
        records: ``{path: record}``; ``None`` drops the path's record.

    Returns:
        The manifest to store, or ``None`` when the source has no content
        manifest to change (the next sync then reads every page anyway).
    """
    manifest = incremental._manifest_object(raw)
    if manifest is None or manifest.get("kind") != "content" or not isinstance(manifest.get("files"), dict):
        return None
    files = dict(manifest["files"])
    for path, record in records.items():
        if record is None:
            files.pop(path, None)
        else:
            files[path] = record
    return {**manifest, "files": files}


def _write_page_documents(source_id: str, records: List[DocumentRecord], paths: Iterable[str]) -> None:
    """Record a Website or wiki page change in the catalog once its new chunks are stored and old ones deleted (D39).

    A failure marks the source for a catalog repair (``request_catalog_repair``);
    ``CatalogRepairUnrecorded`` when the mark fails too.

    Args:
        source_id: The source.
        records: The rows of the pages stored.
        paths: The tree paths the change wrote or removed; any other row at
            one of them (a page that now has another address, or none) goes.
    """
    paths = set(paths)
    try:
        with db_session() as conn:
            repo = SourceDocumentsRepository(conn)
            repo.upsert(source_id, records)
            written = {record.doc_key for record in records}
            stale = [
                row["doc_key"] for row in repo.list_for_source(source_id)
                if row.get("path") in paths and row["doc_key"] not in written
            ]
            if stale:
                repo.delete_keys(source_id, stale)
    except Exception as e:
        # The pages' chunks are stored: the stamp pass rebuilds the rows from them, embedding nothing.
        logging.error(f"Error recording the page changes of source {source_id}: {e}", exc_info=True)
        request_catalog_repair(source_id)


def _save_page_changes(
    store: Any, source_id: str, user: str, changes: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Write a ``website_pages`` run's page changes onto the source's current tree, then drop the old chunks.

    The order is new chunks (already stored), then the tree, then the old
    chunks, so no page is ever without content and no chunk is left that no
    tree entry lists. A failed tree write deletes the new chunks and raises,
    leaving every page its old copy; a failed delete of an old copy leaves it
    beside the new one under the same address (logged), and the page's
    manifest record pending, so the next sync redoes the page; so is the
    record of each entry the change removed at another path, so that sync
    deletes the chunks stored there too.

    The row is re-read under a row lock, so a change made while the pages
    were fetched is kept. A replaced page that has left the tree meanwhile
    is not brought back (both copies' chunks go); a source deleted or made a
    wiki meanwhile is not touched (only the new chunks go).

    Args:
        store: The source's vector store.
        source_id: The source.
        user: Its owner.
        changes: ``_replace_web_page`` results.

    Returns:
        The changes written, and the tree paths they wrote or removed.

    Raises:
        ValueError: The source is gone or became a wiki; the new chunks were deleted.
        Exception: The tree write failed; the new chunks were deleted.
    """
    from docsgpt.parser.remote.website_tree import web_pages

    kept: List[Dict[str, Any]] = []
    paths: List[str] = []
    written: Dict[str, Optional[Dict[str, Any]]] = {}
    try:
        with db_session() as conn:
            repo = SourcesRepository(conn)
            row = repo.get_for_update(source_id, user)
            gone = row is None or _is_wiki_config(row.get("config"))
            if not gone:
                structure = _tree_of(row)
                present = {_web_page_key(url) for _, url in web_pages(structure)}
                kept = [change for change in changes if change["old_url"] is None or _change_keys(change) & present]
                paths = _apply_page_changes(structure, kept)
                written = {change["path"]: change.get("record") for change in kept}
                leaves = {path for path, _leaf in _tree_leaves(structure)}
                manifest = _manifest_with_pages(
                    repo.get_remote_files(source_id),
                    {path: written.get(path) if path in leaves else None for path in paths},
                )
                repo.update(
                    source_id, user,
                    {**_tree_fields(row, structure), **({"remote_files": manifest} if manifest is not None else {})},
                )
    except Exception:
        # No entry lists the new chunks: take them out, and the old copies stay as they were.
        for change in changes:
            _delete_change_chunks(store, change, "new_ids")
        raise
    added = {str(chunk_id) for change in changes for chunk_id in change["new_ids"]}
    # The kept pages whose old copy may still be stored beside the new one.
    undeleted: Dict[str, Optional[Dict[str, Any]]] = {}
    for change in changes:
        if gone:
            _delete_change_chunks(store, change, "new_ids")
            continue
        listed = _take_stale_copies(store, change, added)
        deleted = _delete_change_chunks(store, change, "old_ids")
        if change in kept and not (listed and deleted):
            undeleted[change["path"]] = change.get("record")
            # An entry it removed may still hold chunks at its own path, which
            # the next sync deletes by: a pending record there makes that sync
            # find the path removed (or changed, when another page took it).
            for path in change.get("stale_paths", ()):
                undeleted.setdefault(path, written.get(path))
        if change not in kept:
            _delete_change_chunks(store, change, "new_ids")
    if gone:
        raise ValueError("The source was deleted or became a wiki while its pages were fetched; nothing was changed")
    if undeleted:
        _mark_pages_pending(source_id, user, undeleted)
    # A page left out lost both copies' chunks: no row stays at its path
    # either, nor at the path of an entry the tree dropped for a page.
    _write_page_documents(
        source_id,
        [record for change in kept for record in change.get("documents", [])],
        {*paths, *(change["path"] for change in changes)},
    )
    _record_index_totals(store, source_id, user)
    return kept, paths


def _pages_to_remove(
    structure: Dict[str, Any], pages: Optional[List[Dict[str, str]]],
) -> List[Tuple[str, Optional[str]]]:
    """Resolve a removal's pages against the tree as it is now.

    A page is the leaf any of whose addresses (its ``url`` and
    ``requested_urls``) has the ``page_key`` of one of the page's, wherever a
    sync moved it, so a path the route saw can't take another page. A leaf
    without an address (an older crawler tree) is matched by its path, also
    when the route resolved an address for it from its chunks.

    Args:
        structure: ``directory_structure``, as it is now.
        pages: ``{"path", "url", "requested_urls"?}`` per page.

    Returns:
        ``(path, url)`` per leaf to remove; ``url`` is ``None`` for a leaf
        without one. A page no longer in the tree is left out.
    """
    leaves = _tree_leaves(structure)
    by_key: Dict[str, List[Tuple[str, Optional[str]]]] = {}
    for path, leaf in leaves:
        if leaf.get("url"):
            for address in (leaf["url"], *_page_aliases(leaf["url"], leaf)):
                by_key.setdefault(_web_page_key(address), []).append((path, leaf["url"]))
    by_path = {path: leaf.get("url") or None for path, leaf in leaves}
    found: List[Tuple[str, Optional[str]]] = []
    for page in pages or []:
        if not isinstance(page, dict):
            continue
        addresses = [u for u in (page.get("url"), *_page_aliases(page.get("url"), page)) if u]
        matched = [match for address in addresses for match in by_key.get(_web_page_key(address), [])]
        if matched:
            found.extend(matched)
        elif page.get("path") in by_path and (not addresses or by_path[page["path"]] is None):
            found.append((page["path"], by_path[page["path"]]))
    return list(dict.fromkeys(found))


def _not_listed_again(
    source: Dict[str, Any], structure: Dict[str, Any], found: List[Tuple[str, Optional[str]]],
    pages: Optional[List[Dict[str, str]]],
) -> List[Tuple[str, Optional[str]]]:
    """The pages to remove, less those the source's config lists as page entries now.

    The route unlists a page before it queues the removal; a page added back
    before the removal got the lock is stored again, and must stay.

    Args:
        source: The source row, read under the index lock.
        structure: Its ``directory_structure``.
        found: ``_pages_to_remove`` results.
        pages: The removal's pages, for the address the route resolved for a leaf without one.

    Returns:
        ``found`` without the pages any of whose addresses an entry lists.
    """
    from docsgpt.parser.remote.website_tree import config_from_legacy

    listed = _listed_page_keys(config_from_legacy(source.get("type"), source.get("remote_data")) or {})
    if not listed:
        return found
    leaves = dict(_tree_leaves(structure))
    resolved = {
        page["path"]: page["url"] for page in pages or []
        if isinstance(page, dict) and page.get("url") and page.get("path")
    }
    kept: List[Tuple[str, Optional[str]]] = []
    for path, url in found:
        if url:
            addresses = [url, *_page_aliases(url, leaves.get(path))]
        else:
            addresses = [resolved[path]] if path in resolved else []
        if any(_web_page_key(address) in listed for address in addresses):
            logging.info("Not removing %s from %s: the config lists it again", url or path, source.get("id"))
            continue
        kept.append((path, url))
    return kept


def _remove_web_pages(
    source: Dict[str, Any], user: str, task_id: Optional[str], pages: Optional[List[Dict[str, str]]],
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Delete pages from a Website source: their chunks first, then their tree entries.

    Run holding the source's index lock, on the row read under it. The pages
    are looked up in the tree as it is now (``_pages_to_remove``), less any
    the config lists as a page entry again (``_not_listed_again``). Their
    chunks go in one batched delete and are checked gone; if any is still
    stored the tree is not written, so every page still listed keeps its
    chunks and the removal can be tried again. The tree is written on the row
    re-read under a row lock. A graphrag source's graph drops the deleted
    chunks before the tree is written: a retry would no longer find them.

    Args:
        source: The source row.
        user: Its owner.
        task_id: The page task's id.
        pages: ``{"path", "url", "requested_urls"?}`` of the pages to remove;
            for a leaf without an address, ``url`` is the one the route
            resolved from its chunks, or ``""``.

    Returns:
        ``{"pages": n, "paths": [...]}`` of the pages removed.

    Raises:
        ValueError: The source was deleted meanwhile.
        Exception: Whatever deleting the chunks raised, or some are still
            stored; nothing was written.
    """
    from docsgpt.parser.remote.website_tree import remove_pages
    from docsgpt.vectorstore.vector_creator import VectorCreator

    source_id = str(source["id"])
    structure = _tree_of(source)
    found = _not_listed_again(source, structure, _pages_to_remove(structure, pages), pages)
    if not found:
        return {"pages": 0, "paths": []}

    store = VectorCreator.create_vectorstore(settings.VECTOR_STORE, source_id, settings.EMBEDDINGS_KEY)
    urls = list(dict.fromkeys(url for _path, url in found if url))
    # A leaf without an address has its chunks found by the path they were
    # stored under, and by the address the route resolved for it, if any (a
    # chunk from an older ingest may carry no path).
    legacy_paths = [path for path, url in found if not url]
    legacy_urls = list(dict.fromkeys(
        page["url"] for page in pages or []
        if isinstance(page, dict) and page.get("url") and page.get("path") in legacy_paths
    ))

    # A chunk added by hand to one of the pages stays, as a sync keeps it (D23): the file tree lists it under
    # "Added by hand" once its page is gone.
    def _listed() -> List[str]:
        ids = store.chunk_ids_by_source_paths(urls, manual=False) if urls else []
        ids += store.chunk_ids_by_file_paths(legacy_paths, manual=False) if legacy_paths else []
        return ids + (store.chunk_ids_by_source_paths(legacy_urls, manual=False) if legacy_urls else [])

    chunk_ids = list(dict.fromkeys(_listed()))
    cfg = SourceConfig.parse(source.get("config"))
    try:
        _delete_chunks_checked(store, chunk_ids, _listed)
    except Exception:
        # Some chunks may be gone already, and a retry lists only the rest:
        # the graph drops the deleted ones now or never. The listing reads
        # what the store holds (a FAISS delete whose save failed has put its
        # chunks back in the loaded index).
        try:
            still = {str(chunk_id) for chunk_id in _listed()}
        except Exception:  # noqa: BLE001 - can't tell which went; the next full build settles the graph
            still = None
        if still is not None:
            gone = [chunk_id for chunk_id in chunk_ids if str(chunk_id) not in still]
            if gone:
                _update_page_graph(cfg, source_id, user, task_id, gone, actor_id=actor_id)
        raise
    _update_page_graph(cfg, source_id, user, task_id, chunk_ids, actor_id=actor_id)

    removed_keys = {_web_page_key(url) for url in urls}
    # Read before the row lock: it scans every chunk, and the index lock already keeps the index still.
    totals = store_totals(store)
    with db_session() as conn:
        repo = SourcesRepository(conn)
        row = repo.get_for_update(source_id, user)
        if row is None:
            raise ValueError(f"Source {source_id} was deleted while its pages were removed")
        tree = _tree_of(row)
        # Only the entries still holding a page whose chunks were deleted.
        stale = [
            path for path, leaf in _tree_leaves(tree)
            if (_web_page_key(leaf["url"]) in removed_keys if leaf.get("url") else path in legacy_paths)
        ]
        remove_pages(tree, stale)
        manifest = _manifest_with_pages(repo.get_remote_files(source_id), dict.fromkeys(stale))
        repo.update(
            source_id, user,
            {
                **_tree_fields(row, tree), **totals,
                **({"remote_files": manifest} if manifest is not None else {}),
            },
        )
    # Their rows go after their chunks.
    _write_page_documents(source_id, [], {*stale, *(path for path, _url in found)})
    return {"pages": len(found), "paths": [path for path, _url in found]}


def _sync_instead_of_overfilling(
    source: Dict[str, Any], config: Dict[str, Any], structure: Dict[str, Any], urls: List[str], user: str,
    actor_id: Optional[str],
) -> Optional[str]:
    """Queue a sync of the source when appending ``urls`` would take it past ``WEB_MAX_PAGES``.

    A sync that held the lock meanwhile may have filled the tree past what
    the route counted. A sync fetches page entries first and gives the sites
    what is left, so it makes room for them instead. Pages are counted as the
    route counts them (``held_pages``).

    Args:
        source: The source row, read under the index lock.
        config: Its Website config, which lists ``urls`` as page entries.
        structure: Its ``directory_structure``.
        urls: The addresses the add would fetch.
        user: Its owner.
        actor_id: The user who asked for the add, told about the sync too.

    Returns:
        The queued sync's task id, or ``None`` when the pages fit (or add none).
    """
    from docsgpt.parser.remote.website_tree import held_pages

    cap = int(settings.WEB_MAX_PAGES)
    held = held_pages(config, structure)
    tree_held = held_pages({}, structure)["keys"]
    adds_pages = any(_web_page_key(page_url) not in tree_held for page_url in urls)
    if not adds_pages or held["count"] <= cap:
        return None
    logging.info(
        "website_pages add on %s: %s pages held past the cap of %s; syncing instead", source["id"], held["count"], cap,
    )
    return _queue_website_sync(source, config, user, actor_id)


def _queue_website_sync(source: Dict[str, Any], config: Dict[str, Any], user: str, actor_id: Optional[str]) -> str:
    """Queue a sync of a Website source in place of a page change.

    Args:
        source: The source row, read under the index lock.
        config: Its Website config.
        user: Its owner.
        actor_id: The user who asked for the change, told about the sync too.

    Returns:
        The queued sync's task id.
    """
    from docsgpt.api.user.tasks import sync_source

    source_id = str(source["id"])
    task = sync_source.delay(
        source_data=config,
        job_name=source.get("name", ""),
        user=user,
        loader="website",
        sync_frequency=source.get("sync_frequency") or "never",
        retriever="classic",
        doc_id=source_id,
        **({"actor_id": actor_id} if actor_id else {}),
    )
    return str(task.id)


def _website_to_change(source_id: str, user: str) -> Dict[str, Any]:
    """Read a Website source under its index lock, refusing a page change it can't take.

    Raises:
        ValueError: The source is gone or a wiki.
    """
    with db_readonly() as conn:
        source = SourcesRepository(conn).get_any(source_id, user)
    if not source:
        raise ValueError(f"Source {source_id} not found or access denied")
    if _is_wiki_config(source.get("config")):
        raise ValueError("This source is a wiki now; its pages are edited in place")
    return source


def website_pages_worker(
    self: Any,
    source_id: str,
    user: str,
    operation: str,
    urls: Optional[List[str]] = None,
    file_path: Optional[str] = None,
    pages: Optional[List[Dict[str, str]]] = None,
    url: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Add pages to a Website source, refresh one or remove some, without re-fetching the rest.

    A sync wipes the index and rebuilds it; this changes only the pages named.
    Each page is fetched first, so one that can't be fetched leaves the source
    as it was, and a fetched page is stored whole or not at all. Pages
    finished before a failure stay; the failing page and the ones after it
    are left as they were, and the task fails. The route sends whole-site
    additions and pages on a new host to a sync instead: those rename the tree.

    A refreshed page found by a site's crawl that now leads outside the
    site's scope or skip rules is removed, as the next sync would drop it, and
    the task fails with ``PageOutOfScope`` (``reason: out_of_scope``). A
    removal deletes the pages' chunks, then their tree entries. On a graphrag
    source the graph follows each change without a full rebuild.

    The run holds the source's index lock (``source_index_lock``), so it takes
    turns with a sync or another page change, and reads the source under it.

    Args:
        self: Celery task instance.
        source_id: The Website source.
        user: Its owner (the route resolves it).
        operation: ``add`` (fetch ``urls``), ``refresh`` (re-fetch the page
            ``url``) or ``remove`` (delete ``pages``).
        urls: For ``add``: page URLs the route listed in the config; only
            those it still lists when the run starts are fetched.
        file_path: For ``refresh``: the page's tree path when the route
            checked it, preferred when two leaves hold the page.
        pages: For ``remove``: ``{"path", "url", "requested_urls"?}`` of the
            pages, matched by address (by path for a leaf without one).
        url: For ``refresh``: the page's address, matched in the tree as it is
            when the run starts.
        actor_id: The user who asked for the change (a team editor), who gets
            its ``source.ingest.*`` events too; ``None`` for the owner.

    Returns:
        ``{"status": "ok", "pages": n, "paths": [...]}`` (``paths``: the tree
        paths written or removed), plus ``failed_pages`` (the addresses that
        gave no page) when an add fetched only some; or ``{"status": "ok",
        "pages": 0, "mode": "sync", "sync_task_id": ...}`` when a sync was
        queued instead: the added pages no longer fit within ``WEB_MAX_PAGES``,
        or the index was embedded with another model than the one configured
        now (new chunks would sit beside its vectors).
        The completed event carries the same fields.

    Raises:
        ValueError: The source or page is unknown, the source is a wiki or
            its store can't change single pages, or no page could be fetched.
    """
    source_id = str(source_id)
    event_operation = {"add": "add_pages", "remove": "remove_pages"}.get(operation, "refresh_page")
    envelope = {
        "source_id": source_id,
        "job_name": "",
        "loader": "website",
        "operation": event_operation,
        **_task_id_field(self),
    }
    task_id = envelope.get("task_id")
    try:
        with db_readonly() as conn:
            source = SourcesRepository(conn).get_any(source_id, user)
        if not source:
            raise ValueError(f"Source {source_id} not found or access denied")
        source_id = str(source["id"])
        envelope.update({"source_id": source_id, "job_name": source.get("name", "")})
        _publish_source_event(
            user, actor_id, "source.ingest.queued", envelope, scope={"kind": "source", "id": source_id},
        )
        with source_index_lock(source_id):
            source = _website_to_change(source_id, user)
            if source_store.mismatch(source):
                raise ValueError(_SYNC_SKIP_MESSAGES[source_store.refusal_reason(source)])
            # Filters leave the catalog alone until the change ends cleanly: one that raises keeps the mark.
            begin_catalog_write(source_id)
            if operation == "remove":
                outcome = _remove_web_pages(source, user, task_id, pages, actor_id)
            else:
                outcome = _run_website_pages(source, user, operation, urls, file_path, task_id, url, actor_id)
            end_catalog_write(source_id)
    except Exception as e:
        # The UI waits on this task's id: every way out ends it.
        logging.error("website_pages_worker %s failed: %s", event_operation, e, exc_info=True)
        failed = {**envelope, "error": str(e)[:1024]}
        if isinstance(e, SourceBusy):
            failed["reason"] = "busy"
        elif isinstance(e, PageOutOfScope):
            failed["reason"] = e.reason
        _publish_source_event(user, actor_id, "source.ingest.failed", failed, scope={"kind": "source", "id": source_id})
        raise
    _publish_source_event(
        user, actor_id, "source.ingest.completed", {**envelope, "limited": False, **outcome},
        scope={"kind": "source", "id": source_id},
    )
    return {"status": "ok", **outcome}


def _run_website_pages(
    source: Dict[str, Any], user: str, operation: str, urls: Optional[List[str]], file_path: Optional[str],
    task_id: Optional[str], url: Optional[str], actor_id: Optional[str],
) -> Dict[str, Any]:
    """Add or refresh pages, holding the source's index lock, on the row read under it.

    An address that gave no page (a 404, a timeout, a refused or empty page)
    is reported in ``failed_pages`` when another gave one. Once the pages are
    saved, a graphrag source's graph follows (``_update_page_graph``), failure
    or not: the pages finished before a failure are in the source.

    Args:
        source: The source row.
        user: Its owner.
        operation: ``add`` or ``refresh``.
        urls: For ``add``: the addresses to fetch.
        file_path: For ``refresh``: the path the route saw.
        task_id: The page task's id.
        url: For ``refresh``: the page's address.
        actor_id: The user who asked for the change, passed to a sync queued instead.

    Returns:
        The completed event's fields: ``{"pages", "paths", "failed_pages"?}``,
        or ``{"pages": 0, "mode": "sync", "sync_task_id"}`` when a sync was
        queued instead: the pages no longer fit, or the index was embedded
        with another model than the one configured now.

    Raises:
        ValueError: As ``website_pages_worker``.
        Exception: Whatever storing a page raised, once the pages before it are saved.
    """
    from docsgpt.parser.remote.base import url_to_virtual_path
    from docsgpt.parser.remote.web_loader import WebLoader
    from docsgpt.parser.remote.website_tree import config_from_legacy, web_pages
    from docsgpt.vectorstore.vector_creator import VectorCreator

    source_id = str(source["id"])
    structure = _tree_of(source)
    config = config_from_legacy(source.get("type"), source.get("remote_data")) or {}
    if operation == "add":
        # A removal that got the lock first may have unlisted an address the
        # route listed: only addresses the config still lists are fetched.
        listed = _listed_page_keys(config)
        urls = [page_url for page_url in urls or [] if _web_page_key(page_url) in listed]
        if not urls:
            logging.info("website_pages add on %s: every page left the config before the run", source_id)
            return {"pages": 0, "paths": []}
    if not _can_edit_index_in_place(source):
        # Embedded with another model than the one configured now: new chunks
        # would sit beside its vectors, so a sync re-embeds the whole source.
        logging.info("website_pages %s on %s: the index has another embedding model; syncing instead",
                     operation, source_id)
        return {"pages": 0, "mode": "sync", "sync_task_id": _queue_website_sync(source, config, user, actor_id)}
    if operation == "add":
        sync_task_id = _sync_instead_of_overfilling(source, config, structure, urls, user, actor_id)
        if sync_task_id is not None:
            return {"pages": 0, "mode": "sync", "sync_task_id": sync_task_id}
    # Every leaf's path is taken, a leaf without an address's too.
    leaves = _tree_leaves(structure)
    leaf_paths = {path for path, _leaf in leaves}
    requested = {
        path: aliases for path, leaf in leaves
        if leaf.get("url") and (aliases := _page_aliases(leaf["url"], leaf))
    }
    fetch, targets, include_host = _website_page_targets(
        operation, web_pages(structure), urls, file_path, taken_paths=leaf_paths, url=url, requested=requested,
    )

    docs = WebLoader(keep_links=bool(config.get("keep_links"))).load_data(fetch)
    if not docs:
        raise ValueError("None of the pages could be fetched; the source is unchanged")
    fetched = {
        _web_page_key(address) for doc in docs
        for address in (doc.extra_info["source"], *_page_aliases(doc.extra_info["source"], doc.extra_info))
    }
    failed_pages = [page_url for page_url in fetch if _web_page_key(page_url) not in fetched]

    cfg = SourceConfig.parse(source.get("config"))
    chunker = ChunkerCreator.create_chunker(
        cfg.chunking.strategy,
        chunking_strategy=cfg.chunking.strategy,
        max_tokens=cfg.chunking.max_tokens,
        min_tokens=cfg.chunking.min_tokens,
        chunk_overlap=cfg.chunking.chunk_overlap,
        duplicate_headers=cfg.chunking.duplicate_headers,
    )
    store = VectorCreator.create_vectorstore(settings.VECTOR_STORE, source_id, settings.EMBEDDINGS_KEY)
    fetched_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
    taken = leaf_paths | {t["path"] for t in targets.values()}
    in_tree: Dict[str, Dict[str, Any]] = {}
    for path, page_url in web_pages(structure):
        in_tree.setdefault(_web_page_key(page_url), {"path": path, "old_url": page_url})
    legacy_paths = {path for path, leaf in leaves if not leaf.get("url")}
    legacy_by_key: Optional[Dict[str, str]] = None

    def _legacy_leaf(addresses: Iterable[str]) -> Optional[str]:
        """The path of a leaf without an address whose chunks are this page's, read from the chunks once."""
        nonlocal legacy_by_key
        if not legacy_paths:
            return None
        if legacy_by_key is None:
            legacy_by_key = {}
            for chunk in store.get_chunks() or []:
                metadata = chunk.get("metadata") or {}
                if metadata.get("file_path") in legacy_paths and metadata.get("source"):
                    legacy_by_key.setdefault(_web_page_key(metadata["source"]), metadata["file_path"])
        return next((legacy_by_key[k] for k in map(_web_page_key, addresses) if k in legacy_by_key), None)

    changes: List[Dict[str, Any]] = []
    failure: Optional[BaseException] = None
    for doc in docs:
        doc_url = doc.extra_info["source"]
        key = _web_page_key(doc_url)
        if any(change["key"] == key for change in changes):
            continue
        target = targets.get(key)
        asked = _page_aliases(doc_url, doc.extra_info)
        if target is None:
            # An address asked for is a stored page (by its requested_urls): replaced in place.
            target = next(
                (targets[k] for k in map(_web_page_key, asked) if (targets.get(k) or {}).get("old_url")), None,
            )
        if target is None and operation == "refresh":
            # A refreshed page that now redirects replaces itself, in place.
            target = next(iter(targets.values()))
        elif target is None and key in in_tree:
            # An added address that redirects to a page already in the source.
            target = in_tree[key]
        elif target is None:
            # The loader normalised the address past recognition.
            target = {"path": _unique_page_path(url_to_virtual_path(doc_url, include_host), taken), "old_url": None}
            taken.add(target["path"])
        if target["old_url"] is None:
            # A page a leaf without an address holds goes back on that leaf's
            # path: a new path would leave the old leaf listing no chunks.
            legacy_path = _legacy_leaf([doc_url, *asked])
            if legacy_path:
                target = {"path": legacy_path, "old_url": None}
        if operation == "refresh" and not _refresh_in_scope(
            config, (target["old_url"], *requested.get(target["path"], ()), doc_url, *asked), doc_url,
        ):
            # The next sync drops a crawled page that now leads out of scope,
            # so the refresh does too rather than store it.
            _remove_web_pages(
                source, user, task_id, [{"path": target["path"], "url": target["old_url"]}], actor_id,
            )
            moved = f"{target['old_url']} now leads to {doc_url}, which is" if doc_url != target["old_url"] else (
                f"{doc_url} is"
            )
            raise PageOutOfScope(
                f"{moved} outside this source's sites or skip rules, so the page was removed, as a sync would"
            )
        try:
            changes.append(
                _replace_web_page(
                    store, chunker, doc, target["path"], target["old_url"], fetched_at, source_id,
                    fetch_inputs=_fetch_inputs("website", config),
                )
            )
        except Exception as err:  # noqa: BLE001 - re-raised once the finished pages are saved
            failure = err
            break

    kept, paths = _save_page_changes(store, source_id, user, changes) if changes else ([], [])
    if changes:
        # Every replaced copy's deleted chunks leave the graph, kept or not; only kept pages add any.
        old_ids = [chunk_id for change in changes for chunk_id in change["old_ids"]]
        new_ids = [chunk_id for change in kept for chunk_id in change["new_ids"]]
        _update_page_graph(cfg, source_id, user, task_id, old_ids, new_ids, actor_id=actor_id)
    if failure is not None:
        raise failure
    return {"pages": len(kept), "paths": paths, **({"failed_pages": failed_pages} if failed_pages else {})}


def _wiki_page_path_from_rel(rel_path):
    """Build a validated leading-slash wiki page path, or None if invalid.

    Runs the derived path through ``validate_tool_path`` so a stored filename
    carrying traversal (``..``) never lands as a ``wiki_pages.path``.
    """
    from docsgpt.agents.tools.path_utils import validate_tool_path

    raw = "/" + rel_path.replace(os.sep, "/").lstrip("/")
    return validate_tool_path(raw)


def _chunk_text(chunk) -> str:
    if isinstance(chunk, dict):
        return chunk.get("text") or chunk.get("page_content") or ""
    return getattr(chunk, "text", None) or getattr(chunk, "page_content", "") or ""


def _chunk_metadata(chunk) -> dict:
    if isinstance(chunk, dict):
        meta = chunk.get("metadata")
    else:
        meta = getattr(chunk, "metadata", None)
    return meta if isinstance(meta, dict) else {}


def _url_to_virtual_path(value: str) -> str:
    parts = urlsplit(value)
    path = parts.path.strip("/")
    if path:
        return path
    if parts.netloc:
        return parts.netloc
    return value.replace("://", "/")


def _chunk_page_path(metadata) -> str:
    """Where a chunk's page goes in a wiki copy: a stamped document's ``path``, else the first legacy field set.

    Only the page's place: which chunks make one page is
    :func:`_chunk_page_key`'s, so two documents that land on one path get two
    pages (:func:`_unique_page_paths`).
    """
    stamped = metadata.get("path") if metadata.get("doc_id") else None
    if isinstance(stamped, str) and stamped.strip():
        return stamped
    for key in ("file_path", "file_name", "filename", "title", "source"):
        value = metadata.get(key)
        if value:
            value = str(value)
            if "://" in value:
                value = _url_to_virtual_path(value)
            return value
    return ""


def _url_identity(value: Any) -> Optional[str]:
    """An address's document key (``url_key``: host and query kept, fragment dropped); None for anything else."""
    if not isinstance(value, str) or "://" not in value:
        return None
    try:
        return url_key(value)
    except ValueError:
        return None


#: The legacy fields one document's chunks all share (a loader sets them per document).
_LEGACY_IDENTITY_FIELDS = ("source", "file_path", "file_name", "filename", "url")


def _chunk_page_key(metadata: Dict[str, Any], position: int) -> str:
    """Which page of a wiki copy a chunk belongs to: one per original document, never one per title.

    A stamped chunk goes by its ``doc_id``. A legacy one goes by every field
    its document's chunks share (an address as its ``url_key``, so two hosts
    or two queries are two documents); a chunk with none of them, only a
    title, is a page of its own.

    Args:
        metadata: The chunk's metadata.
        position: The chunk's place in the listing, which keys a chunk with nothing else.

    Returns:
        The group key.
    """
    doc_id = metadata.get("doc_id")
    if isinstance(doc_id, str) and doc_id:
        return f"doc:{doc_id}"
    shared = []
    for field in _LEGACY_IDENTITY_FIELDS:
        value = metadata.get(field)
        shared.append(_url_identity(value) or (str(value) if value else ""))
    if not any(shared):
        return f"chunk:{position}"
    return "legacy:" + json.dumps(shared, ensure_ascii=False)


def _unique_page_paths(paths: Dict[str, str]) -> Dict[str, str]:
    """Give each page of a wiki copy its own path: of two on one, the later (by key) gets ``-2`` before its extension.

    Args:
        paths: ``{page key: relative path}``, each path valid (``_wiki_page_path_from_rel``).

    Returns:
        ``{page key: relative path}``, no two of them one wiki page path.
    """
    taken: set = set()
    unique: Dict[str, str] = {}
    for key in sorted(paths, key=lambda k: (paths[k], k)):
        rel_path = candidate = paths[key]
        count = 1
        while _wiki_page_path_from_rel(candidate) in taken:
            count += 1
            stem, ext = posixpath.splitext(rel_path)
            candidate = f"{stem}-{count}{ext}"
        taken.add(_wiki_page_path_from_rel(candidate))
        unique[key] = candidate
    return unique


def _chunk_order_hint(metadata):
    """Where a chunk sits in its document, for putting a page's text back in order.

    ``ordinal`` is what a chunker writes now (``chunk_locators``); the other
    keys are what older or outside chunks may carry. None when a chunk has none.
    """
    for key in ("ordinal", "chunk", "chunk_index", "index", "start", "start_index", "offset"):
        value = metadata.get(key)
        if isinstance(value, (int, float)):
            return value
        if isinstance(value, str):
            try:
                return float(value)
            except ValueError:
                continue
    return None


def _origin_document(source_id: str, metadata: Dict[str, Any], rows: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Where a wiki copy's page came from (D31): the original document as its first chunk and catalog row name it.

    A stamped chunk gives its ``doc_id``, ``doc_key``, ``path``, ``title`` and
    ``url``; the source's catalog row adds what the chunk lacks (``upstream_id``
    above all). A legacy chunk gives its path and its address, when it has one.
    Unknown fields are left out.

    Args:
        source_id: The original source.
        metadata: The page's first chunk's metadata.
        rows: The original's catalog rows by id (``source_documents``).

    Returns:
        One ``origin_documents`` entry.
    """
    origin: Dict[str, Any] = {"source_id": source_id}
    doc_id = metadata.get("doc_id")
    row = rows.get(str(doc_id)) if doc_id else None
    if doc_id:
        for field in ("doc_id", "doc_key", "path", "title", "url", "upstream_id"):
            origin[field] = metadata.get(field) or (row or {}).get(field)
    else:
        origin["path"] = metadata.get("file_path") or metadata.get("path") or metadata.get("filename")
        address = next(
            (value for value in (metadata.get("url"), metadata.get("source")) if _url_identity(value)), None,
        )
        origin["url"] = address
    return {key: str(value) for key, value in origin.items() if value}


MIN_CHUNK_OVERLAP_TRIM = 32


def _join_chunk_texts(texts: list[str]) -> str:
    """Concatenate chunk texts, trimming an exact overlapping boundary.

    Only an exact suffix/prefix overlap of at least ``MIN_CHUNK_OVERLAP_TRIM``
    characters between consecutive chunks is removed (the common
    ``chunk_overlap`` case); shorter, possibly legitimate repeats are kept.
    """
    return "\n\n".join(_trimmed_chunk_texts(texts))


def _trimmed_chunk_texts(texts: list[str]) -> list[str]:
    """Chunk texts with the overlap each shares with the one before it trimmed (``_join_chunk_texts``).

    Args:
        texts: The chunk texts, in page order.

    Returns:
        The trimmed texts, empty ones left out.
    """
    parts: list[str] = []
    for text in texts:
        if parts:
            prev = parts[-1]
            limit = min(len(prev), len(text))
            overlap = 0
            for size in range(limit, MIN_CHUNK_OVERLAP_TRIM - 1, -1):
                if prev.endswith(text[:size]):
                    overlap = size
                    break
            if overlap:
                text = text[overlap:]
        if text:
            parts.append(text)
    return parts


#: The most UTF-8 bytes a page a conversion writes holds: nine tenths of the
#: save cap (``MAX_WIKI_PAGE_BYTES``, 1,000,000), so a split page can still be
#: edited and saved.
WIKI_COPY_PAGE_MAX_BYTES = 900_000


def _cut_text(text: str, limit: int) -> list[str]:
    """Cut a text into pieces of at most ``limit`` UTF-8 bytes, joined back by ``""``.

    A piece ends after a line break when one falls in the second half of
    the room it has, else at the last whole character that fits.

    Args:
        text: The text.
        limit: The most bytes a piece may hold (at least 4).

    Returns:
        The pieces, in order; ``[text]`` when it fits.
    """
    data = text.encode("utf-8")
    if len(data) <= limit:
        return [text]
    pieces: list[str] = []
    start = 0
    while len(data) - start > limit:
        cut = start + limit
        # Never inside a character: a UTF-8 continuation byte is 10xxxxxx.
        while cut > start and (data[cut] & 0xC0) == 0x80:
            cut -= 1
        newline = data.rfind(b"\n", start, cut)
        if newline >= start + limit // 2:
            cut = newline + 1
        pieces.append(data[start:cut].decode("utf-8"))
        start = cut
    pieces.append(data[start:].decode("utf-8"))
    return pieces


def _wiki_copy_page_contents(parts: list[str], limit: int) -> list[str]:
    """Pack a page's chunk texts into pages of at most ``limit`` UTF-8 bytes.

    Chunks are joined by a blank line as on one page (``_join_chunk_texts``)
    and a page ends between two chunks, so the pages joined by a blank line
    are the one page's text. Only a chunk too big for a page by itself is cut
    (``_cut_text``), and its pieces join back with nothing between them.

    Args:
        parts: The trimmed chunk texts, in page order (``_trimmed_chunk_texts``).
        limit: The most bytes a page may hold.

    Returns:
        The pages' contents, in order; one when everything fits.
    """
    pages: list[str] = []
    current: list[str] = []
    size = 0
    for part in parts:
        for index, piece in enumerate(_cut_text(part, limit)):
            separator = "\n\n" if current and index == 0 else ""
            grown = size + len(separator) + len(piece.encode("utf-8"))
            if current and grown > limit:
                pages.append("".join(current))
                current, separator = [], ""
                grown = len(piece.encode("utf-8"))
            current.append(separator + piece)
            size = grown
    if current or not pages:
        pages.append("".join(current))
    return pages


#: Appended to a source's name for the wiki a conversion copies it into.
WIKI_COPY_SUFFIX = " (wiki)"

#: The ``sources.metadata`` key of a wiki copy whose agents move once its pages embedded.
AGENTS_MOVE_PENDING = "agents_move_pending"


def convert_source_to_wiki_worker(
    self, source_id, user, actor_id=None, copy_id=None, move_agents=False,
):
    """Copy an ingested source into a new wiki source, reassembling pages from its chunks.

    Groups the source's existing vector-store chunks by original document
    (``doc_id``, else the legacy fields its chunks share, never the title
    alone: ``_chunk_page_key``), concatenating each group into one wiki page
    of a new wiki source: ``"<name> (wiki)"``, filed at the root (an agent fed
    by the original's folder would otherwise read the copy before its agents
    move), with the original's settings and the graph off
    (``SourceConfig.wiki_enabled``). A page over ``WIKI_COPY_PAGE_MAX_BYTES``
    goes on as ``page-2.md``, ``page-3.md``, ..., split between chunks.
    This works uniformly for every source type, including crawler/remote/
    connector sources that hold no stored originals. Chunks with a missing or
    invalid path are skipped and reported. Embedding is enqueued per page
    (async).

    The original is left as it was: its chunks, graph and sync schedule stay,
    and the owner deletes it when ready. A source with no usable chunks gets
    no copy.

    Args:
        self: Celery task instance.
        source_id: ID of the source to convert.
        user: Owner identifier used to load the source row; the copy is theirs.
        actor_id: The person who asked for the conversion. A team's source is
            owned by the team's principal, which is never a person, so its
            pages name this person (or, with none, whoever added the source).
        copy_id: The id the copy is created under. The route picks it, so a
            redelivered task finds the copy it already made rather than making
            a second one, and leaves its pages as they are (a page edited,
            renamed or deleted meanwhile stays so), queueing only those still
            waiting to embed. ``None`` picks a fresh one.
        move_agents: Point the owner's agents that use the original at the
            copy (``AgentsRepository.move_source``), those ``actor_id`` may
            edit only (``_move_agents_to_copy``), once every page of the copy
            has embedded (``_move_wiki_agents_if_embedded``); a page that
            fails keeps them on the original until it embeds or is deleted.
            Shares and team access stay on the original.

    Returns:
        A summary dict ``{"status": "converted", "source_id", "pages_created",
        "skipped", "agents_moved", "agents_move_pending"}`` (the move waits
        for the pages while ``agents_move_pending``), ``{"status": "no_pages", ...}`` when
        nothing was reassembled, or ``{"status": "already_wiki"}`` when the
        source is already a wiki.
    """
    # It reads every chunk: a sync or a Website page change on the source
    # meanwhile would leave the copy half one version and half the other.
    with source_index_lock(str(source_id)):
        return _convert_source_to_wiki(
            self, source_id, user, actor_id, copy_id=copy_id, move_agents=move_agents,
        )


def _convert_source_to_wiki(
    self: Any, source_id: str, user: str, actor_id: Optional[str] = None,
    copy_id: Optional[str] = None, move_agents: bool = False,
) -> Dict[str, Any]:
    """The body of ``convert_source_to_wiki_worker``, run holding the source's index lock."""
    from docsgpt.api.audit import record_event
    from docsgpt.vectorstore.vector_creator import VectorCreator

    source_id = str(source_id)

    if copy_id:
        # A redelivered task finishes the copy it already made (below) without
        # reading the original, which may have lost its chunks or been deleted since.
        with db_readonly() as conn:
            made = SourcesRepository(conn).get_any(str(copy_id), user) is not None
            kept = WikiPagesRepository(conn).list_for_source(str(copy_id)) if made else []
        if made:
            return _queue_wiki_copy_pages(str(copy_id), user, [], kept, [])

    with db_readonly() as conn:
        source = SourcesRepository(conn).get_any(source_id, user)
    if not source:
        raise ValueError(f"Source {source_id} not found or access denied")
    source_id = str(source["id"])
    # A page names a person: a team's principal never edits anything itself.
    author = (_person(actor_id) or _person(source.get("created_by"))) if is_principal_id(user) else user

    cfg = SourceConfig.parse(source.get("config"))
    if cfg.kind == "wiki":
        return {"status": "already_wiki", "pages_created": 0, "skipped": []}

    file_name_map = _normalize_file_name_map(source.get("file_name_map"))

    created_pages: list[dict] = []
    # Pages a redelivered task found already in the copy, kept as they are.
    kept_pages: list[dict] = []
    skipped: list[dict] = []

    store = VectorCreator.create_vectorstore(
        settings.VECTOR_STORE, source_id, settings.EMBEDDINGS_KEY
    )

    # One page per original document (``_chunk_page_key``), at the path of its first chunk.
    grouped: dict[str, list[tuple[object, str]]] = {}
    page_paths: dict[str, str] = {}
    # Each page's first chunk's metadata: where the page came from (D31).
    page_origins: dict[str, Dict[str, Any]] = {}
    for position, chunk in enumerate(store.get_chunks() or []):
        metadata = _chunk_metadata(chunk)
        rel_path = _chunk_page_path(metadata)
        text = _chunk_text(chunk)
        if not text.strip():
            continue
        if not rel_path:
            skipped.append({"file": "", "reason": "missing path"})
            continue
        if _wiki_page_path_from_rel(rel_path) is None:
            skipped.append({"file": rel_path, "reason": "invalid path"})
            continue
        key = _chunk_page_key(metadata, position)
        page_paths.setdefault(key, rel_path)
        page_origins.setdefault(key, metadata)
        grouped.setdefault(key, []).append((_chunk_order_hint(metadata), text))

    if not grouped:
        return {
            "status": "no_pages",
            "pages_created": 0,
            "skipped": skipped,
            "agents_moved": 0,
        }

    copy_id = str(copy_id or uuid.uuid4())
    with db_session() as conn:
        sources_repo = SourcesRepository(conn)
        repo = WikiPagesRepository(conn)
        # The copy and its pages commit together, so a redelivered task that
        # finds the copy finds every page the first run wrote, as its owner
        # has kept them since: it writes none (a page edited, renamed or
        # deleted meanwhile stays so) and queues only those still waiting to
        # embed.
        if sources_repo.get_any(copy_id, user) is not None:
            kept_pages = repo.list_for_source(copy_id)
        else:
            catalog = {str(row["id"]): row for row in SourceDocumentsRepository(conn).list_for_source(source_id)}
            # The pages are the conversion's (D31), naming who asked for it.
            conversion = WikiEdit(actor=author, channel="conversion")
            copy_name = f"{source.get('name') or 'Source'}{WIKI_COPY_SUFFIX}"
            sources_repo.create(
                copy_name,
                source_id=copy_id,
                user_id=user,
                created_by=author,
                type="wiki",
                # A wiki is edited in place, so it never syncs: a sync would
                # replace its pages with the remote content.
                sync_frequency="never",
                config=cfg.wiki_enabled(),
                directory_structure={},
                tokens=0,
                model=settings.EMBEDDINGS_NAME,
                # The agents move once the copy can answer for them: when
                # its last page has embedded (_finish_wiki_agent_move).
                metadata=(
                    {AGENTS_MOVE_PENDING: {"from": source_id, "actor": actor_id}} if move_agents else None
                ),
            )
            # Filed at the root, not in the original's folder: an agent fed by
            # that folder would read the copy as soon as it commits, whatever
            # ``move_agents`` says.
            record_event(
                conn,
                "source.created",
                actor=author or user,
                source_id=copy_id,
                name=copy_name,
                type="wiki",
                copied_from=source_id,
                **({"owner": user} if author and author != user else {}),
            )
            unique_paths = _unique_page_paths(page_paths)
            # Every page's own path first: a split page must not take one and be overwritten by it.
            taken = {_wiki_page_path_from_rel(rel_path) for rel_path in unique_paths.values()}
            for key, rel_path in sorted(unique_paths.items(), key=lambda item: item[1]):
                page_path = _wiki_page_path_from_rel(rel_path)
                entries = grouped[key]
                if any(hint is not None for hint, _ in entries):
                    entries = sorted(
                        enumerate(entries),
                        key=lambda item: (
                            item[1][0] if item[1][0] is not None else float("inf"),
                            item[0],
                        ),
                    )
                    entries = [entry for _, entry in entries]
                title = _get_display_name(file_name_map, rel_path) or os.path.basename(
                    rel_path
                )
                # A page over the save cap could never be saved again: it goes
                # on as page-2.md, page-3.md, ..., split between chunks.
                contents = _wiki_copy_page_contents(
                    _trimmed_chunk_texts([text for _, text in entries]), WIKI_COPY_PAGE_MAX_BYTES,
                )
                origin = _origin_document(source_id, page_origins[key], catalog)
                for number, content in enumerate(contents, start=1):
                    path = page_path if number == 1 else _unique_page_path(page_path, taken)
                    taken.add(path)
                    created_pages.append(
                        repo.upsert(
                            copy_id,
                            path,
                            content,
                            title=title if number == 1 else f"{title} ({number})",
                            edit=conversion,
                            origin_documents=[origin],
                        )
                    )
            rebuild_wiki_directory_structure(conn, copy_id, user)

    return _queue_wiki_copy_pages(copy_id, user, created_pages, kept_pages, skipped)


def _queue_wiki_copy_pages(
    copy_id: str, user: str, created_pages: List[Dict[str, Any]], kept_pages: List[Dict[str, Any]],
    skipped: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Queue a wiki copy's pages to embed, and move its agents if every page has embedded already.

    Args:
        copy_id: The wiki copy.
        user: Its owner.
        created_pages: The pages this run wrote; each is queued.
        kept_pages: The pages a redelivered task found in the copy; those still pending are queued.
        skipped: The chunks left out, and why.

    Returns:
        ``convert_source_to_wiki_worker``'s ``converted`` summary.
    """
    from docsgpt.api.user.tasks import reembed_wiki_page

    for page in created_pages + [page for page in kept_pages if page.get("embed_status") == "pending"]:
        reembed_wiki_page.delay(
            copy_id,
            page["path"],
            page.get("content_hash") or "",
            user=user,
            idempotency_key=wiki_reembed_key(page),
        )
    # A redelivered task may find every page embedded already.
    agents_moved, move_pending = _finish_wiki_agent_move(copy_id, user)

    return {
        "status": "converted",
        "source_id": copy_id,
        # A redelivered task counts the copy's pages as it found them.
        "pages_created": len(created_pages) + len(kept_pages),
        "skipped": skipped,
        "agents_moved": agents_moved,
        "agents_move_pending": move_pending,
    }


def _move_agents_to_copy(conn: Any, owner: str, actor_id: Optional[str], old_source_id: str, copy_id: str) -> int:
    """Point the owner's agents that use the original at the wiki copy, those the actor may edit only.

    The route lets only the source's owner, or a team member who edits the
    team's agents, ask for the move; this checks each agent again as the
    person who asked, so an agent they can't edit keeps the original.

    Args:
        conn: Open database connection (the copy's write transaction).
        owner: The agents' owner (the team's principal for a team's source).
        actor_id: The person who asked; None or the owner moves every agent.
        old_source_id: The original source.
        copy_id: The wiki copy.

    Returns:
        How many agents moved.
    """
    from docsgpt.api.user.resource_access import resolve

    agents = AgentsRepository(conn)
    if not actor_id or actor_id == owner:
        return agents.move_source(owner, old_source_id, copy_id)
    editable = []
    for agent_id in agents.ids_using_source(owner, old_source_id):
        access = resolve(conn, "agent", agent_id, actor_id)
        if access is not None and access.can("edit"):
            editable.append(agent_id)
    return agents.move_source(owner, old_source_id, copy_id, agent_ids=editable)


def move_waiting_agents_before_delete(conn: Any, source_id: str) -> int:
    """Make the agent moves that wiki copies of a source still wait on, before the source is deleted.

    ``agents.source_id`` is ``ON DELETE SET NULL``: a move that waits for the
    copy's pages would find no agent once the original is gone, and leave
    them with no source. So the delete makes it now, pages embedded or not,
    as the deferred move would have: as the person who asked for it (the
    recorded ``actor``, not whoever deletes), each agent checked again
    (``_move_agents_to_copy``). Each copy's move runs in its own savepoint
    under the copy's row lock; one that fails is logged and rolled back, and
    never fails the delete.

    Args:
        conn: The delete's open transaction; the moves commit with it.
        source_id: The source about to be deleted.

    Returns:
        How many agents moved.
    """
    sources = SourcesRepository(conn)
    moved = 0
    for copy_id, copy_owner in sources.wiki_copies_awaiting_agents(source_id):
        try:
            with conn.begin_nested():
                row = sources.get_for_update(copy_id, copy_owner)
                pending = SourceOperationalState.parse(row.get("metadata")).agents_move_pending if row else None
                # A page embed may have made the move meanwhile.
                if not isinstance(pending, dict) or str(pending.get("from") or "") != str(source_id):
                    continue
                moved += _move_agents_to_copy(conn, copy_owner, pending.get("actor"), str(source_id), copy_id)
                sources.remove_metadata_key(copy_id, copy_owner, AGENTS_MOVE_PENDING)
        except Exception:
            logging.exception("Moving the agents of deleted source %s to wiki copy %s failed", source_id, copy_id)
    return moved


def _move_wiki_agents_if_embedded(copy_id: str, user: str) -> Tuple[int, bool]:
    """Move the agents a conversion asked to move, once every page of the wiki copy has embedded.

    The conversion records the move on the copy (``agents_move_pending``)
    instead of making it, since the copy's pages embed after it. Until every
    page is ``embedded`` the agents stay on the original, which still answers
    for them; a page that failed holds the move until it embeds or is
    deleted, and a copy left with no pages holds it until one embeds. So
    does a model rebuild of the copy, until it names the configured model. The
    record goes in the same transaction as the move, under the copy's row
    lock, so the move happens once.

    Args:
        copy_id: The wiki copy.
        user: Its owner.

    Returns:
        ``(agents moved, whether a move still waits)``.

    Raises:
        Exception: The move's transaction failed; the record stays.
    """
    from docsgpt.storage.db.source_record import same_model
    from docsgpt.vectorstore.model_registry import DEFAULT_LEGACY

    with db_session() as conn:
        sources = SourcesRepository(conn)
        row = sources.get_for_update(copy_id, user)
        pending = SourceOperationalState.parse(row.get("metadata")).agents_move_pending if row else None
        if not isinstance(pending, dict):
            return 0, False
        pages, unembedded = WikiPagesRepository(conn).embed_counts(copy_id)
        # A rebuild keeps each page embedded with the old model's chunks until
        # every page has embedded with the configured one, and names it then.
        rebuilding = not same_model(row.get("model") or DEFAULT_LEGACY, settings.EMBEDDINGS_NAME)
        if unembedded or not pages or rebuilding:
            return 0, True
        moved = _move_agents_to_copy(conn, user, pending.get("actor"), str(pending.get("from") or ""), copy_id)
        sources.remove_metadata_key(copy_id, user, AGENTS_MOVE_PENDING)
    return moved, False


def _finish_wiki_agent_move(copy_id: str, user: str) -> Tuple[int, bool]:
    """Move a wiki copy's agents if its pages have embedded (``_move_wiki_agents_if_embedded``).

    Each page embed or purge of the copy, and the conversion, calls this. A
    failed move is logged and queued as ``finish_wiki_agent_move``, which
    retries it, so it doesn't wait for another page to change.

    Args:
        copy_id: The wiki copy.
        user: Its owner.

    Returns:
        ``(agents moved, whether a move still waits)``.
    """
    try:
        return _move_wiki_agents_if_embedded(copy_id, user)
    except Exception:
        logging.exception("Moving the agents to wiki copy %s failed; a task tries again", copy_id)
    from docsgpt.api.user.tasks import finish_wiki_agent_move

    finish_wiki_agent_move.delay(copy_id, user)
    return 0, True


def finish_wiki_agent_move_worker(copy_id: str, user: str) -> Dict[str, Any]:
    """The body of ``finish_wiki_agent_move``: retry a wiki copy's agent move that failed.

    A move already made, or one no longer recorded, is a no-op, so a
    redelivered task does nothing.

    Args:
        copy_id: The wiki copy.
        user: Its owner.

    Returns:
        ``{"agents_moved", "agents_move_pending"}``.

    Raises:
        Exception: The move failed again; the task's autoretry runs it later.
    """
    moved, pending = _move_wiki_agents_if_embedded(str(copy_id), user)
    return {"agents_moved": moved, "agents_move_pending": pending}


def extract_graph_worker(self, source_id, user, chunk_ids=None, sync=False, actor_id=None):
    """Build a graphrag source's knowledge graph from its embedded chunks.

    Loads the source, fetches its chunks from the vector store, and runs the
    per-chunk LLM extraction pipeline. The chunks carry ``doc_id`` + ``text``,
    matching the retrievable ids the extraction pipeline links against. No-ops
    cleanly when GraphRAG is unavailable or the source has no chunks yet.

    Streams ``graph.extract.progress`` SSE events as chunks are processed and a
    terminal ``graph.extract.completed``/``graph.extract.failed`` on exit.

    The run holds the source's graph extraction lock (``graph_extract_lock``,
    not the index lock): each extraction spends what is left of the source's
    chunk cap, and two at once would each spend all of it. The chunks are
    read under the lock, as they are when the extraction starts.

    Args:
        self: Celery task instance.
        source_id: Source whose graph is being built.
        user: Owner identifier used to load the source and attribute token usage.
        chunk_ids: For a page change, the chunks it stored: only they are
            extracted (``extract_graph_for_source``). ``None`` for a build.
        sync: After a sync re-embedded the source: the graph is carried over
            to the new chunk ids by content first (``sync_graph_to_chunks``)
            and only new text is extracted.
        actor_id: Who added the knowledge; the extraction's model calls bill
            them and its events reach them; a team never pays.

    Returns:
        ``{"status": "unavailable"}`` when GraphRAG is off;
        ``{"status": "skipped", "reason": "sync_no_payer"}`` for a team's
        source nobody can pay for (nobody asked, and whoever added it is no
        longer an Editor there); otherwise the extraction summary
        ``{nodes, edges, chunks_processed, ...}``.

    Raises:
        celery.exceptions.Retry: Another extraction held the source; this
            one runs again later.
        SourceBusy: Still held after the last retry (``graph.extract.failed``
            is published).
    """
    from docsgpt.graphrag import graphrag_available

    source_id = str(source_id)

    if not graphrag_available():
        return {"status": "unavailable"}

    with db_readonly() as conn:
        source = SourcesRepository(conn).get_any(source_id, user)
        payer = (
            _knowledge_payer(conn, user, actor_id, source.get("created_by"), source.get("connection_id"))
            if source else None
        )
    if not source:
        raise ValueError(f"Source {source_id} not found or access denied")
    source_id = str(source["id"])
    if payer is None:
        # Never the team's principal: nobody asked, and whoever added it can't add knowledge there now.
        logging.info("Not extracting the graph of team source %s: nobody to bill", source_id)
        _publish_graph_event(
            user, source_id, "graph.extract.failed",
            {"source_id": source_id, "error": "Nobody in the team can pay for this build", "reason": "sync_no_payer"},
            actor_id=actor_id,
        )
        return {"status": "skipped", "reason": "sync_no_payer"}

    def _out_of_retries(error: SourceBusy) -> None:
        _publish_graph_event(
            user, source_id, "graph.extract.failed", {"source_id": source_id, "error": str(error)[:1024]},
            actor_id=actor_id,
        )

    return _locked_or_retry(
        self, graph_extract_lock, source_id,
        lambda: _extract_graph(self, source, user, chunk_ids, sync, actor_id=actor_id, payer=payer),
        _out_of_retries,
    )


def _extract_graph(
    self: Any, source: Dict[str, Any], user: str, chunk_ids: Optional[List[str]], sync: bool = False,
    actor_id: Optional[str] = None, payer: Optional[str] = None,
) -> Dict[str, Any]:
    """The body of ``extract_graph_worker``, run holding the source's graph extraction lock.

    ``payer`` is billed for every model call (``extract_graph_for_source``); ``actor_id`` hears the events.
    """
    from docsgpt.graphrag.extraction import extract_graph_for_source, sync_graph_to_chunks
    from docsgpt.vectorstore.vector_creator import VectorCreator

    source_id = str(source["id"])
    cfg = SourceConfig.parse(source.get("config"))

    store = VectorCreator.create_vectorstore(
        settings.VECTOR_STORE, source_id, settings.EMBEDDINGS_KEY
    )
    if sync:
        # ``get_chunks`` answers [] on a database error, which a sync would
        # read as every chunk gone and delete the graph; this read raises.
        scan = getattr(store, "_scan_chunks", None)
        chunks = scan() if callable(scan) else store.get_chunks() or []
        # None: the graph was reset, so the whole source is extracted.
        chunk_ids = sync_graph_to_chunks(source_id, chunks, config=cfg)
    else:
        chunks = store.get_chunks() or []

    total = len(chunks)
    # Throttle: at most ~20 progress events regardless of chunk count.
    step = max(1, total // 20)

    def _progress(info):
        current = int(info.get("current", 0))
        if current and current % step != 0 and current != info.get("total"):
            return
        _publish_graph_event(
            user,
            source_id,
            "graph.extract.progress",
            {
                "source_id": source_id,
                "current": current,
                "total": int(info.get("total", total)),
                "nodes": int(info.get("nodes", 0)),
                "edges": int(info.get("edges", 0)),
            },
            actor_id=actor_id,
        )

    _publish_graph_event(
        user,
        source_id,
        "graph.extract.progress",
        {
            "source_id": source_id,
            "current": 0,
            "total": total,
            "nodes": 0,
            "edges": 0,
        },
        actor_id=actor_id,
    )

    trace = tracing.start_trace(
        source="graph_extraction",
        name=f"graph_extraction {source.get('name') or source_id}",
        request_id=getattr(self.request, "id", None),
        user_id=user,
    )
    try:
        with tracing.activate(trace), tracing.span(
            tracing.KIND_STEP,
            "graph_extraction",
            attributes={"docsgpt.source_id": source_id, "docsgpt.chunk_count": total},
        ) as span:
            summary = extract_graph_for_source(
                source_id,
                user,
                chunks,
                config=cfg,
                request_id=getattr(self.request, "id", None),
                progress_cb=_progress,
                chunk_ids=chunk_ids,
                payer=payer,
            )
            if isinstance(summary, dict):
                span.set(
                    **{
                        "docsgpt.graph.nodes": summary.get("nodes"),
                        "docsgpt.graph.edges": summary.get("edges"),
                        "docsgpt.graph.chunks_processed": summary.get("chunks_processed"),
                    }
                )
    except Exception as e:
        tracing.flush(trace, tracing.STATUS_ERROR)
        _publish_graph_event(
            user,
            source_id,
            "graph.extract.failed",
            {"source_id": source_id, "error": str(e)[:1024]},
            actor_id=actor_id,
        )
        raise

    tracing.flush(trace)
    _publish_graph_event(
        user,
        source_id,
        "graph.extract.completed",
        {"source_id": source_id, **summary},
        actor_id=actor_id,
    )
    return summary


#: ``sources.metadata`` key: the stamp pass's last visit, ``{"version", "done", "at", "legacy"}`` (decision D12);
#: ``legacy`` counts the chunks it left without document identity (a document filter reads it).
DOCUMENTS_STAMPED = "documents_stamped"
#: Sources the beat's stamp pass visits per tick (``stamp_pending_sources``).
STAMP_SOURCES_PER_TICK = 5
#: How far down its queue a tick looks past busy sources, per source it may visit.
STAMP_CANDIDATES_PER_SOURCE = 4
#: Visits of a source at the current stamp version that may begin and never report (a worker killed
#: mid-scan) before the beat leaves the source alone; ``docsgpt stamp-documents --source`` still visits it.
STAMP_MAX_ATTEMPTS = 3


def _stamp_rewrites_in_place() -> bool:
    """Whether the configured store rewrites chunk metadata without embedding (``metadata_rewrite``)."""
    from docsgpt.vectorstore.vector_creator import VectorCreator

    return "metadata_rewrite" in VectorCreator.capabilities(settings.VECTOR_STORE)


def _mark_stamped(row: Dict[str, Any], done: bool, legacy: Optional[int] = None) -> None:
    """Record the stamp pass's visit on the source (``DOCUMENTS_STAMPED``), in place of its start.

    The whole mark is written again, so the count of visits begun
    (``_begin_stamp_visit``) goes. Never raises: without the mark the beat
    only visits the source again.

    Args:
        row: The source row.
        done: Whether the pass finished.
        legacy: How many chunks it left without document identity (hand-added
            ones not counted); ``None`` when it did not finish.
    """
    from docsgpt.parser.document_stamp import STAMP_VERSION

    value = {
        "version": STAMP_VERSION, "done": done, "at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    if legacy is not None:
        value["legacy"] = legacy
    if not done and _repair_requested(row):
        # A visit that failed leaves the repair a failed catalog write asked for pending.
        value["repair"] = True
    try:
        with db_session() as conn:
            SourcesRepository(conn).set_metadata_key(str(row["id"]), row["user_id"], DOCUMENTS_STAMPED, value)
    except Exception:  # noqa: BLE001 - the pass is done; the next one finds nothing to write
        logging.warning("Could not record the stamp pass on source %s", row.get("id"), exc_info=True)


def _begin_stamp_visit(source_id: str) -> None:
    """Record a visit's start before its scan (``SourcesRepository.begin_stamp_visit``). Never raises.

    A visit killed before it reports (an OOM on a very large source) then
    still moves the source behind the others, and counts toward
    ``STAMP_MAX_ATTEMPTS``.
    """
    from docsgpt.parser.document_stamp import STAMP_VERSION

    try:
        with db_session() as conn:
            SourcesRepository(conn).begin_stamp_visit(source_id, STAMP_VERSION)
    except Exception:  # noqa: BLE001 - the visit still runs; only a killed one goes unrecorded
        logging.warning("Could not record the start of the stamp pass on source %s", source_id, exc_info=True)


def _repair_pending(source_id: str) -> bool:
    """Whether a source's catalog waits for a repair, read without its lock (``request_catalog_repair``)."""
    if not looks_like_uuid(source_id):
        return False
    with db_readonly() as conn:
        row = SourcesRepository(conn).get_by_id(source_id)
    return row is not None and _repair_requested(row)


def _repair_requested(row: Dict[str, Any]) -> bool:
    """Whether the source's rows wait for a repair from its chunks.

    Asked for by a failed catalog write (``request_catalog_repair``), or left
    by a job that changed the chunks and failed (``begin_catalog_write``):
    read holding the source's lock, no such job is still running.
    """
    mark = SourceOperationalState.parse(row.get("metadata")).documents_stamped
    return isinstance(mark, dict) and (mark.get("repair") is True or mark.get("writing") is True)


def _repair_catalog(catalog: SourceDocumentsRepository, source_id: str, plan: Any, chunks: List[Any]) -> int:
    """Rebuild a source's rows from its chunks after a catalog write failed (``request_catalog_repair``).

    Each document whose chunks carry identity gets where it is, what it is
    called, its listed facts and the content hash its plan knows from them
    (``relocate``: fetch times and the facts the chunks leave out stay); a
    row whose document no chunk names goes.

    Returns:
        How many rows were written or removed.
    """
    keep = {record.doc_key for record in plan.records}
    for chunk in chunks:
        metadata = chunk.get("metadata") if isinstance(chunk, dict) else getattr(chunk, "metadata", None)
        if isinstance(metadata, dict) and isinstance(metadata.get("doc_key"), str):
            # A chunk added by hand to a document keeps that document's row.
            keep.add(metadata["doc_key"])
    return catalog.relocate(source_id, plan.records, refresh_hash=True) + catalog.prune(source_id, keep)


def _stamp_source(row: Dict[str, Any], remote_files: Any, dry_run: bool) -> Dict[str, Any]:
    """The body of ``stamp_source_documents``, run holding the source's index lock."""
    from docsgpt.parser.document_stamp import plan_stamp
    from docsgpt.vectorstore.vector_creator import VectorCreator

    source_id = str(row["id"])
    store = VectorCreator.create_vectorstore(settings.VECTOR_STORE, source_id, settings.EMBEDDINGS_KEY)
    # The raising listing: a store error must not read as "no chunks".
    chunks = store._scan_chunks()
    plan = plan_stamp(
        source_id, row, chunks, remote_files, _structure_files(_json_object(row.get("directory_structure"))),
    )
    counts = {
        "origin": plan.origin,
        "chunks_stamped": len(plan.updates),
        "chunks_already_stamped": plan.stamped,
        "chunks_left_legacy": plan.legacy,
    }
    if dry_run:
        return {"status": "dry_run", **counts, "documents": len(plan.records)}
    # Chunks first, then rows (decision D39): a failure between leaves
    # chunks without a row, read as legacy, never a row without chunks.
    incremental.rewrite_chunks_metadata(store, plan.updates)
    repaired = None
    with db_session() as conn:
        catalog = SourceDocumentsRepository(conn)
        have = {doc["doc_key"] for doc in catalog.list_for_source(source_id)}
        missing = [record for record in plan.records if record.doc_key not in have]
        if _repair_requested(row):
            repaired = _repair_catalog(catalog, source_id, plan, chunks)
            added = len(missing)
        else:
            added = catalog.upsert(source_id, missing) if missing else 0
    _mark_stamped(row, done=True, legacy=plan.legacy)
    report = {"status": "stamped", **counts, "documents_added": added}
    if repaired is not None:
        report["documents_repaired"] = repaired
    return report


def _repair_rows_only(row: Dict[str, Any], remote_files: Any, dry_run: bool) -> Dict[str, Any]:
    """A pending catalog repair on a store whose metadata rewrite embeds: the rows alone, from the chunks.

    Run holding the source's index lock. The chunks are read, never written:
    a chunk without identity stays legacy (stamping it would embed), and only
    documents whose chunks already carry identity keep or gain a row.
    """
    from docsgpt.parser.document_stamp import plan_stamp
    from docsgpt.vectorstore.vector_creator import VectorCreator

    source_id = str(row["id"])
    store = VectorCreator.create_vectorstore(settings.VECTOR_STORE, source_id, settings.EMBEDDINGS_KEY)
    chunks = store._scan_chunks()
    plan = plan_stamp(
        source_id, row, chunks, remote_files, _structure_files(_json_object(row.get("directory_structure"))),
    )
    # Not written here: those chunks keep no identity, so their documents get no row.
    legacy = plan.legacy + len(plan.updates)
    carried = {
        metadata.get("doc_key")
        for metadata in (chunk.get("metadata") if isinstance(chunk, dict) else None for chunk in chunks)
        if isinstance(metadata, dict) and metadata.get("doc_id")
    }
    plan.records = [record for record in plan.records if record.doc_key in carried]
    plan.updates = {}
    counts = {"origin": plan.origin, "chunks_left_legacy": legacy, "documents": len(plan.records)}
    if dry_run:
        return {"status": "dry_run", **counts}
    with db_session() as conn:
        repaired = _repair_catalog(SourceDocumentsRepository(conn), source_id, plan, chunks)
    _mark_stamped(row, done=True, legacy=legacy)
    return {"status": "repaired", **counts, "documents_repaired": repaired}


def stamp_source_documents(
    source_id: str, *, dry_run: bool = False, wait_seconds: float = WORKER_WAIT_SECONDS,
) -> Dict[str, Any]:
    """Stamp document identity on a source's legacy chunks and write their catalog rows (decision D12).

    Each chunk without ``doc_id`` gets the identity its origin's rule
    recovers from what the source stores (``docsgpt.parser.document_stamp``),
    written with ``update_chunks_metadata``: no embedding, so it runs only
    where the store rewrites metadata in place (``metadata_rewrite``: pgvector,
    FAISS, Qdrant). On another store the source is skipped and its chunks keep
    the legacy fallbacks until a sync or re-ingest writes them, unless a failed
    catalog write marked it for a repair: its rows are then rebuilt from the
    chunks that carry identity, writing no chunk (``_repair_rows_only``). Then
    each document whose chunks carry identity and that has no row gets one. A
    second run writes nothing. A wiki's page chunks are keyed by their page id.

    Args:
        source_id: The source.
        dry_run: Report what would be written, writing nothing.
        wait_seconds: How long to wait for the source's index lock (a sync or
            re-ingest holding it); the source is skipped after that.

    Returns:
        ``{"source_id", "status", ...}``: ``status`` is ``stamped`` (with the
        chunk and document counts), ``repaired`` (rows only), ``dry_run``, ``skipped`` (with a
        ``reason``: ``store_reembeds``, ``vector_store_mismatch``, ``not_found``, ``busy``) or
        ``failed`` (with the ``error``; the source is marked so the beat tries
        the others first).
    """
    report: Dict[str, Any] = {"source_id": str(source_id)}
    rewrites = _stamp_rewrites_in_place()
    if not rewrites and not _repair_pending(str(source_id)):
        return {**report, "status": "skipped", "reason": "store_reembeds"}
    if not looks_like_uuid(str(source_id)):
        return {**report, "status": "skipped", "reason": "not_found"}
    try:
        # The lock first, then the row and manifest: read before it, they may
        # predate a sync that finished meanwhile and wrote the chunks scanned.
        with source_index_lock(str(uuid.UUID(str(source_id))), wait_seconds=wait_seconds):
            with db_readonly() as conn:
                sources = SourcesRepository(conn)
                row = sources.get_by_id(str(source_id))
                if row is None:
                    return {**report, "status": "skipped", "reason": "not_found"}
                # A failed rebuild can leave a write mark on the previous
                # store's catalog. An empty destination would prune every row.
                if source_store.mismatch(row, connection=conn):
                    return {**report, "status": "skipped", "reason": "vector_store_mismatch"}
                remote_files = sources.get_remote_files(str(source_id))
            if not rewrites and not _repair_requested(row):
                # Repaired by another run while this one waited.
                return {**report, "status": "skipped", "reason": "store_reembeds"}
            if not dry_run:
                _begin_stamp_visit(str(row["id"]))
            try:
                if not rewrites:
                    return {**report, **_repair_rows_only(row, remote_files, dry_run)}
                return {**report, **_stamp_source(row, remote_files, dry_run)}
            except Exception as err:  # noqa: BLE001 - one source's failure is reported, the rest still run
                logging.exception("The stamp pass failed on source %s", source_id)
                if not dry_run:
                    _mark_stamped(row, done=False)
                return {**report, "status": "failed", "error": str(err)[:1024]}
    except SourceBusy:
        return {**report, "status": "skipped", "reason": "busy"}


def stamp_pending_sources(limit: Optional[int] = STAMP_SOURCES_PER_TICK, dry_run: bool = False) -> Dict[str, Any]:
    """Run the stamp pass on the sources it has not finished, never-visited ones first (the beat's tick).

    Sources published elsewhere go to the back of the queue. Neither they nor
    sources busy with a sync count toward ``limit``. The pass goes on down the queue (at most
    ``STAMP_CANDIDATES_PER_SOURCE`` times ``limit`` sources deep), so sources
    that keep being busy at its head can't hold back the ones behind them.

    Args:
        limit: At most this many sources stamped or failed; None for all of them.
        dry_run: Report what would be written, writing nothing.

    On a store whose metadata rewrite would embed, only sources a failed
    catalog write marked for a repair are visited, for their rows alone.

    Returns:
        ``{"sources": [per-source reports], "stamped", "repaired", "skipped", "failed"}``, or
        ``{"sources": [], "skipped": "store_reembeds"}`` on a store that would embed and no repair waiting.
    """
    from docsgpt.parser.document_stamp import STAMP_VERSION

    rewrites = _stamp_rewrites_in_place()
    candidates = limit * STAMP_CANDIDATES_PER_SOURCE if limit is not None else 2**31 - 1
    with db_readonly() as conn:
        sources = SourcesRepository(conn)
        baseline = source_store.baseline(conn)
        if rewrites:
            ids = sources.list_to_stamp(
                DOCUMENTS_STAMPED, STAMP_VERSION, candidates, max_attempts=STAMP_MAX_ATTEMPTS,
                store=settings.VECTOR_STORE, baseline=baseline,
            )
        else:
            ids = sources.list_documents_repairs(
                candidates, STAMP_VERSION, STAMP_MAX_ATTEMPTS, store=settings.VECTOR_STORE, baseline=baseline,
            )
    if not rewrites and not ids:
        return {"sources": [], "skipped": "store_reembeds"}
    reports: List[Dict[str, Any]] = []
    worked = 0
    for source_id in ids:
        if limit is not None and worked >= limit:
            break
        report = stamp_source_documents(source_id, dry_run=dry_run, wait_seconds=0)
        reports.append(report)
        if report.get("reason") not in {"busy", "vector_store_mismatch"}:
            worked += 1
    statuses = Counter(report["status"] for report in reports)
    return {
        "sources": reports,
        "stamped": statuses["stamped"],
        "repaired": statuses["repaired"],
        "skipped": statuses["skipped"],
        "failed": statuses["failed"],
    }

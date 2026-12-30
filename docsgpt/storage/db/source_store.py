"""The vector store that last published a source's index, and the upgrade default for older rows."""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from typing import TYPE_CHECKING

from sqlalchemy import text

from docsgpt.core.settings import settings
from docsgpt.storage.db.repositories.app_metadata import AppMetadataRepository
from docsgpt.storage.db.session import db_session
from docsgpt.storage.db.source_config import SourceConfig
from docsgpt.storage.db.source_record import SourceOperationalState

if TYPE_CHECKING:
    from sqlalchemy import Connection

    from docsgpt.storage.db.repositories.sources import SourcesRepository

#: The ``app_metadata`` key of the store unmarked sources are assumed to use.
BASELINE_KEY = "vector_store_baseline"
#: The baseline while the database could not be read: unmarked sources stay paused.
UNKNOWN = "unknown"
#: What a refused write says meanwhile. A rebuild could replace an index that never moved.
UNCHECKED_MESSAGE = "Couldn't check which vector store holds this source's index. Try again in a moment."
#: The least time between two tries to read an unknown baseline again.
RETRY_SECONDS = 5.0

_baseline: str | None = None
_next_retry = 0.0
_retry_lock = threading.Lock()


def record_baseline() -> None:
    """Remember the first upgraded boot's store for unmarked sources, once per installation.

    Every process reads the same winning value, including when API and worker
    start concurrently. If the database isn't ready, leave unmarked sources
    paused until :func:`baseline` can read it, instead of guessing they're
    safe to write.
    """
    global _baseline, _next_retry
    try:
        with db_session() as conn:
            baseline = AppMetadataRepository(conn).setdefault(BASELINE_KEY, settings.VECTOR_STORE)
        _baseline = baseline
    except Exception:
        _baseline = UNKNOWN
        _next_retry = time.monotonic() + RETRY_SECONDS
        logging.getLogger(__name__).exception(
            "Could not read the vector store baseline. Unmarked sources stay paused until a later try succeeds."
        )


def _retry_unknown() -> None:
    """Try a failed boot's read again, one thread at a time and at most once every ``RETRY_SECONDS``."""
    global _next_retry
    with _retry_lock:
        now = time.monotonic()
        if _baseline != UNKNOWN or now < _next_retry:
            return
        _next_retry = now + RETRY_SECONDS
    record_baseline()


def baseline(connection: Connection | None = None) -> str | None:
    """Return the boot-time store, reading it without a write for standalone maintenance.

    A known store is kept for the life of the process. ``UNKNOWN`` (the
    database didn't answer at boot) is tried again, so it heals without a
    restart.
    """
    if _baseline == UNKNOWN:
        _retry_unknown()
    if _baseline is None and connection is not None:
        return AppMetadataRepository(connection).get(BASELINE_KEY)
    return _baseline


def mismatch(
    row: dict, *, configured: str | None = None, connection: Connection | None = None,
) -> dict[str, str] | None:
    """Return the two store names when a classic source needs an operator's decision.

    Wiki pages own their text and re-embed individually. Only a published
    index supersedes the installation baseline. No endpoint or credential
    belongs in the source record or its public warning.

    Standalone maintenance commands can pass their read connection to use
    the saved baseline without running the application's boot-time write.
    """
    indexed = _recorded_store(row) or baseline(connection)
    current = configured or settings.VECTOR_STORE
    if not indexed or indexed == current or _is_wiki(row):
        return None
    return {"indexed": indexed, "configured": current}


def _recorded_store(row: dict) -> str | None:
    """The store the source's last publication recorded, or None for an unmarked source."""
    recorded = SourceOperationalState.parse(row.get("metadata")).vector_store
    return recorded if isinstance(recorded, str) and recorded else None


def _is_wiki(row: dict) -> bool:
    """Whether the source is a wiki, which no store change pauses."""
    return row.get("type") == "wiki" or SourceConfig.parse(row.get("config")).kind == "wiki"


def count_unmarked(connection: Connection) -> int:
    """How many sources follow the baseline: not a wiki, and no store on record."""
    # The rest of an object's metadata can be large (hand-added chunks) and isn't needed.
    rows = connection.execute(text(
        "SELECT type, config, CASE WHEN jsonb_typeof(metadata) = 'object' "
        "THEN jsonb_build_object('vector_store', metadata -> 'vector_store') ELSE metadata END AS metadata FROM sources"
    )).mappings()
    return sum(1 for row in rows if not _recorded_store(row) and not _is_wiki(row))


def is_unchecked(change: dict[str, str] | None) -> bool:
    """Whether a :func:`mismatch` only means that the saved baseline could not be read."""
    return change is not None and change["indexed"] == UNKNOWN


def refusal_reason(row: dict | None, *, configured: str | None = None) -> str:
    """The code for a write :func:`can_write` refused: ``vector_store_unchecked`` or ``vector_store_mismatch``."""
    unchecked = row is not None and is_unchecked(mismatch(row, configured=configured))
    return "vector_store_unchecked" if unchecked else "vector_store_mismatch"


def normalize_upload_metadata(repo: SourcesRepository, row: dict) -> None:
    """Make a locked upload's legacy JSON text writable by the per-key ingest and catalog updates."""
    if not isinstance(row.get("metadata"), str):
        return
    try:
        metadata = json.loads(row["metadata"])
    except ValueError:
        return
    if not isinstance(metadata, dict):
        return
    repo.update(str(row["id"]), row["user_id"], {"metadata": metadata})
    row["metadata"] = metadata


def offer_rebuild(repo: SourcesRepository, row: dict) -> dict:
    """Bind the chunk-setting confirmation to this save and to both store names.

    Called while the config write holds the row lock. Saving settings alone
    never authorizes a job. A newer save invalidates an older dialog.
    Nothing is offered while the source's store can't be checked.
    """
    change = mismatch(row)
    state = SourceOperationalState.parse(row.get("metadata"))
    source_id, owner = str(row["id"]), row["user_id"]
    if not change or is_unchecked(change):
        if row.get("file_path") or state.store_rebuild:
            normalize_upload_metadata(repo, row)
        if state.store_rebuild:
            repo.remove_metadata_key(source_id, owner, "store_rebuild")
        return {}

    token = uuid.uuid4().hex
    metadata = {**state.as_dict(), "store_rebuild": {**change, "token": token}}
    repo.update(source_id, owner, {"metadata": metadata})
    return {
        "vector_store_mismatch": change,
        "store_rebuild": token,
        "has_manual_chunks": bool(state.manual_chunks),
    }


def can_write(row: dict, confirmation: dict | None = None, *, configured: str | None = None) -> bool:
    """Allow ordinary work on the published backend, or one explicitly confirmed full rebuild.

    A queued confirmation cannot follow a deployment to another destination,
    lose newly added manual chunks or run again after publication. No
    confirmation counts while the source's store can't be checked.
    """
    change = mismatch(row, configured=configured)
    if not change:
        return confirmation is None
    if is_unchecked(change):
        return False
    if not isinstance(confirmation, dict) or not confirmation.get("token"):
        return False
    state = SourceOperationalState.parse(row.get("metadata"))
    return state.store_rebuild == {**change, "token": confirmation["token"]} and (
        not state.manual_chunks or confirmation.get("remove_manual") is True
    )


def finish_rechunk(repo: SourcesRepository, row: dict) -> None:
    """Clear the pending upload change only if this run applied the settings still on the source.

    A boolean mark alone cannot distinguish two saves. Compare the chunking
    settings and the store confirmation under the same lock as a settings
    save. Retrieval and other live edits do not call for another reingest.
    """
    source_id, owner = str(row["id"]), row["user_id"]
    current = repo.get_for_update(source_id, owner)
    if current is None or mismatch(current):
        return
    applied = SourceConfig.parse(row.get("config")).chunking
    if SourceConfig.parse(current.get("config")).chunking != applied:
        return
    state = SourceOperationalState.parse(current.get("metadata"))
    if state.store_rebuild == SourceOperationalState.parse(row.get("metadata")).store_rebuild:
        repo.remove_metadata_key(source_id, owner, "rechunk_pending")


def mark_published(repo: SourcesRepository, row: dict, store: str, *, confirmation: dict | None = None) -> None:
    """Record the worker's backend. Only the matching confirmation retires a pending rebuild.

    Raises:
        ValueError: The current publication or confirmation superseded this run.
    """
    state = SourceOperationalState.parse(row.get("metadata"))
    if state.vector_store == store and confirmation is None:
        return
    source_id, owner = str(row["id"]), row["user_id"]
    # An ordinary reingest may have started from an unmarked snapshot.
    # Recheck before replacing any marker and preserve concurrent OCR charges.
    current = repo.get_for_update(source_id, owner)
    if current is None:
        return
    if not can_write(current, confirmation, configured=store):
        raise ValueError("The vector store or its rebuild confirmation changed before publication")
    if confirmation is None and not isinstance(current.get("metadata"), str):
        repo.set_metadata_key(source_id, owner, "vector_store", store)
        return

    # Legacy JSON text cannot take jsonb_set.
    metadata = SourceOperationalState.parse(current.get("metadata")).as_dict()
    metadata["vector_store"] = store
    updates = {"metadata": metadata}
    if confirmation is not None:
        # Only the confirmed publication retires the previous store's
        # manifest and marks. An interrupted attempt leaves them intact.
        for key in ("store_rebuild", "manual_chunks", "rechunk_pending", "reingest_pending"):
            metadata.pop(key, None)
        updates["remote_files"] = None
    repo.update(source_id, owner, updates)

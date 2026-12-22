"""The vector store that last published a source's index, and the upgrade default for older rows."""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING

from docsgpt.core.settings import settings
from docsgpt.storage.db.repositories.app_metadata import AppMetadataRepository
from docsgpt.storage.db.session import db_session
from docsgpt.storage.db.source_config import SourceConfig
from docsgpt.storage.db.source_record import SourceOperationalState

if TYPE_CHECKING:
    from docsgpt.storage.db.repositories.sources import SourcesRepository

_baseline: str | None = None


def record_baseline() -> None:
    """Remember the first upgraded boot's store for unmarked sources, once per installation.

    Every process reads the same winning value, including when API and worker
    start concurrently. If the database isn't ready, leave unmarked sources
    paused until a successful boot instead of guessing they're safe to write.
    """
    global _baseline
    try:
        with db_session() as conn:
            baseline = AppMetadataRepository(conn).setdefault("vector_store_baseline", settings.VECTOR_STORE)
        _baseline = baseline
    except Exception:
        _baseline = "unknown"
        logging.getLogger(__name__).exception(
            "Could not read the vector store baseline. Restart after database recovery to resume unmarked sources."
        )


def mismatch(row: dict, *, configured: str | None = None) -> dict[str, str] | None:
    """Return the two store names when a classic source needs an operator's decision.

    Wiki pages own their text and re-embed individually. Only a published
    index supersedes the installation baseline. No endpoint or credential
    belongs in the source record or its public warning.
    """
    recorded = SourceOperationalState.parse(row.get("metadata")).vector_store
    indexed = recorded if isinstance(recorded, str) and recorded else _baseline
    current = configured or settings.VECTOR_STORE
    if not indexed or indexed == current or row.get("type") == "wiki":
        return None
    if SourceConfig.parse(row.get("config")).kind == "wiki":
        return None
    return {"indexed": indexed, "configured": current}


def offer_rebuild(repo: SourcesRepository, row: dict) -> dict:
    """Bind the chunk-setting confirmation to this save and to both store names.

    Called while the config write holds the row lock. Saving settings alone
    never authorizes a job. A newer save invalidates an older dialog.
    """
    change = mismatch(row)
    state = SourceOperationalState.parse(row.get("metadata"))
    source_id, owner = str(row["id"]), row["user_id"]
    if not change:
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
    lose newly added manual chunks or run again after publication.
    """
    change = mismatch(row, configured=configured)
    if not change:
        return confirmation is None
    if not isinstance(confirmation, dict) or not confirmation.get("token"):
        return False
    state = SourceOperationalState.parse(row.get("metadata"))
    return state.store_rebuild == {**change, "token": confirmation["token"]} and (
        not state.manual_chunks or confirmation.get("remove_manual") is True
    )


def mark_published(repo: SourcesRepository, row: dict, store: str) -> None:
    """Record the publishing worker's backend in the transaction describing its live index."""
    state = SourceOperationalState.parse(row.get("metadata"))
    if state.vector_store == store and not state.store_rebuild:
        return
    source_id, owner = str(row["id"]), row["user_id"]
    if not state.store_rebuild and not isinstance(row.get("metadata"), str):
        repo.set_metadata_key(source_id, owner, "vector_store", store)
        return

    # Legacy JSON text cannot take jsonb_set. Preserve every other writer's
    # current keys, including any OCR charges recorded during the rebuild.
    current = repo.get_for_update(source_id, owner)
    if current is None:
        return
    metadata = SourceOperationalState.parse(current.get("metadata")).as_dict()
    metadata.pop("store_rebuild", None)
    metadata["vector_store"] = store
    updates = {"metadata": metadata}
    if mismatch(current, configured=store):
        # Only the confirmed publication retires the previous store's
        # manifest and marks. An interrupted attempt leaves them intact.
        for key in ("manual_chunks", "rechunk_pending", "reingest_pending"):
            metadata.pop(key, None)
        updates["remote_files"] = None
    repo.update(source_id, owner, updates)

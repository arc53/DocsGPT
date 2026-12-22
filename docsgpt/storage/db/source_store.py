"""The vector store that last published a source's index, and the upgrade default for older rows."""

from __future__ import annotations

import logging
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
    indexed = SourceOperationalState.parse(row.get("metadata")).vector_store or _baseline
    current = configured or settings.VECTOR_STORE
    if not indexed or indexed == current or row.get("type") == "wiki":
        return None
    if SourceConfig.parse(row.get("config")).kind == "wiki":
        return None
    return {"indexed": indexed, "configured": current}


def mark_published(repo: SourcesRepository, row: dict, store: str) -> None:
    """Record the publishing worker's backend in the transaction describing its live index."""
    if SourceOperationalState.parse(row.get("metadata")).vector_store == store:
        return
    source_id, owner = str(row["id"]), row["user_id"]
    if isinstance(row.get("metadata"), str):
        # Legacy JSON text cannot take jsonb_set. Preserve every other
        # writer's current keys when normalising it under the row lock.
        current = repo.get_for_update(source_id, owner)
        if current:
            metadata = SourceOperationalState.parse(current.get("metadata")).as_dict()
            repo.update(source_id, owner, {"metadata": {**metadata, "vector_store": store}})
    else:
        repo.set_metadata_key(source_id, owner, "vector_store", store)

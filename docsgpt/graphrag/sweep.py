"""Removing graph rows no source owns, and old chunk tombstones.

The graph tables live in the pgvector database. Where that is the app
database, every graph table has a cascading foreign key to ``sources``
(``docsgpt/graphrag/schema.py``), so a source delete takes its graph and there
are no orphans to look for. In another cluster there is no such key: a source
delete removes its graph (``delete_source``), but a delete whose graph step
failed, a build still writing after the delete, or a source deleted before
that step existed leaves rows behind; this sweep, run by beat, removes them.
Either way it prunes old ``deleted`` chunk tombstones, which a live source
keeps collecting.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List

from sqlalchemy import text

from docsgpt.graphrag import graphrag_available

logger = logging.getLogger(__name__)

# How long a ``deleted`` chunk tombstone is kept: far longer than any build
# that listed the chunk before it was deleted can still be running.
TOMBSTONE_RETENTION_DAYS = 30


def _existing_source_ids(ids: List[str]) -> set:
    """The ids among ``ids`` that still have a ``sources`` row.

    Args:
        ids: Source ids found in the graph tables.

    Returns:
        The ids that exist, as strings.
    """
    from docsgpt.storage.db.engine import get_engine

    if not ids:
        return set()
    with get_engine().connect() as conn:
        result = conn.execute(
            text("SELECT id::text FROM sources WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": ids},
        )
        return {row[0] for row in result.fetchall()}


def sweep_orphaned_graphs() -> Dict[str, Any]:
    """Delete the graph rows of sources that no longer exist, then prune old tombstones.

    A graph whose tables carry the source FK is not scanned for orphans. Each
    orphaned source is deleted on its own; a failure is logged and
    counted, and the source is tried again on the next run.

    Returns:
        Counts of orphaned sources removed, tombstones pruned and failures,
        or why the sweep was skipped.
    """
    summary: Dict[str, Any] = {"sources_deleted": 0, "tombstones_pruned": 0, "failed": 0}
    if not graphrag_available():
        return {**summary, "skipped": "GraphRAG unavailable"}

    from docsgpt.graphrag.store import GraphStore

    store = GraphStore()
    try:
        graph_ids = [] if store.sources_linked() else store.source_ids()
        existing = _existing_source_ids(graph_ids)
        for source_id in graph_ids:
            if source_id in existing:
                continue
            try:
                store.delete_by_source(source_id, keep_tombstones=False)
            except Exception:
                summary["failed"] += 1
                logger.exception("Could not delete the graph of deleted source %s", source_id)
                continue
            summary["sources_deleted"] += 1
        summary["tombstones_pruned"] = store.prune_tombstones(TOMBSTONE_RETENTION_DAYS)
    finally:
        store.close()
    return summary

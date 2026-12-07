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

A separate vector database may hold another instance's graphs too, whose
sources this instance's table doesn't list. There the sweep removes only the
graphs of sources this instance recorded deleting (a ``source.deleted`` audit
event); a source removed without one keeps its graph.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import text

from docsgpt.core.settings import settings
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


def _database_of(dsn: Optional[str]) -> Optional[Tuple[str, str, str, str]]:
    """The server and database a connection string names, or ``None`` when that can't be told for sure.

    Accepts the URI forms either setting takes (the SQLAlchemy dialect prefix
    included) and libpq ``key=value`` strings. An unset port is libpq's
    default; an unset database or a ``service`` lookup reads as unknown.
    Host names are compared as written: ``localhost`` is not ``127.0.0.1``.

    Args:
        dsn: ``POSTGRES_URI`` or ``PGVECTOR_CONNECTION_STRING``.

    Returns:
        ``(host, hostaddr, port, dbname)``, or ``None``.
    """
    from psycopg.conninfo import conninfo_to_dict

    from docsgpt.core.db_uri import normalize_pgvector_connection_string

    dsn = normalize_pgvector_connection_string(dsn)
    if not dsn:
        return None
    try:
        params = conninfo_to_dict(dsn)
    except Exception:  # noqa: BLE001 - unparseable reads as unknown
        return None
    if params.get("service") or not params.get("dbname"):
        return None
    host = str(params.get("host") or os.environ.get("PGHOST") or "").lower()
    port = str(params.get("port") or os.environ.get("PGPORT") or "5432")
    return host, str(params.get("hostaddr") or ""), port, str(params["dbname"])


def vector_db_is_app_db() -> bool:
    """Whether the graph tables live in the app database, which holds every source of this instance.

    True when ``PGVECTOR_CONNECTION_STRING`` is unset (the graph store then
    uses ``POSTGRES_URI``) or names the same host, port and database.
    Anything else, or anything that can't be read, counts as separate.

    Returns:
        True for the app database.
    """
    if not settings.PGVECTOR_CONNECTION_STRING:
        return True
    app = _database_of(settings.POSTGRES_URI)
    return app is not None and app == _database_of(settings.PGVECTOR_CONNECTION_STRING)


def _recorded_deleted_ids(ids: List[str]) -> set:
    """The ids among ``ids`` this instance recorded deleting (a ``source.deleted`` audit event).

    Args:
        ids: Source ids with a graph and no ``sources`` row.

    Returns:
        The ids with the event, as strings.
    """
    from docsgpt.storage.db.engine import get_engine

    if not ids:
        return set()
    with get_engine().connect() as conn:
        result = conn.execute(
            text(
                "SELECT DISTINCT metadata ->> 'source_id' FROM auth_events "
                "WHERE event = 'source.deleted' AND metadata ->> 'source_id' = ANY(:ids)"
            ),
            {"ids": list(ids)},
        )
        return {row[0] for row in result.fetchall()}


def sweep_orphaned_graphs() -> Dict[str, Any]:
    """Delete the graph rows of sources that no longer exist, then prune old tombstones.

    A graph whose tables carry the source FK is not scanned for orphans. Each
    orphaned source is deleted on its own; a failure is logged and
    counted, and the source is tried again on the next run. On a separate
    vector database (:func:`vector_db_is_app_db`) only the sources this
    instance recorded deleting count as orphaned; the rest are kept and
    counted under ``kept_unrecorded``.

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
        orphans = [source_id for source_id in graph_ids if source_id not in existing]
        if orphans and not vector_db_is_app_db():
            # Another instance's graphs may sit here too: only deletes recorded here count.
            recorded = _recorded_deleted_ids(orphans)
            summary["kept_unrecorded"] = len(orphans) - len(recorded)
            orphans = [source_id for source_id in orphans if source_id in recorded]
        for source_id in orphans:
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

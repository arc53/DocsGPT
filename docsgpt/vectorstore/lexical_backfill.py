"""Writing the word-rarity index of chunks written before it (``docsgpt.vectorstore.lexical``).

A chunk written since the index exists is indexed with it. Every older chunk,
and every chunk of a source whose index rows are from an older tokenizer
version, is indexed here: by the ``index-lexical`` beat task a few sources a
tick (:func:`index_pending_sources`), or at once for one source by
``docsgpt lexical-index --source`` (:func:`index_source`). Until a source's
index holds every chunk, the hybrid retriever searches it as before.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, Optional, Tuple

from docsgpt.core.settings import settings

logger = logging.getLogger(__name__)

#: Sources one beat tick visits, and most chunks it indexes across them.
SOURCES_PER_TICK = 5
CHUNKS_PER_TICK = 50_000

#: Chunks indexed per transaction.
BATCH_SIZE = 1000

#: Most layout and half-precision rows one beat tick writes, across sources.
SIDE_ROWS_PER_TICK = 100_000

#: The store capability this needs.
LEXICAL_INDEX = "lexical_index"

#: How long a source whose visit failed waits behind the others, in seconds.
FAILED_BACKOFF_SECONDS = 6 * 3600
_FAILED_KEY = "docsgpt:lexical:failed:"


def _failed_recently(source_ids) -> set:
    """The sources whose last visit failed within ``FAILED_BACKOFF_SECONDS`` (none without Redis)."""
    try:
        from docsgpt.cache import get_redis_instance

        client = get_redis_instance()
        if client is None or not source_ids:
            return set()
        values = client.mget([_FAILED_KEY + source_id for source_id in source_ids])
    except Exception:
        return set()
    return {source_id for source_id, value in zip(source_ids, values) if value}


def _mark_failed(source_id: str) -> None:
    """Remember for ``FAILED_BACKOFF_SECONDS`` that a source's visit failed; a Redis failure is ignored."""
    try:
        from docsgpt.cache import get_redis_instance

        client = get_redis_instance()
        if client is not None:
            client.set(_FAILED_KEY + source_id, "1", ex=FAILED_BACKOFF_SECONDS)
    except Exception:
        logger.debug("could not record the failed keyword index visit of %s", source_id, exc_info=True)


def store_has_index() -> bool:
    """Whether the configured vector store keeps a word-rarity index."""
    from docsgpt.vectorstore.vector_creator import VectorCreator

    try:
        return LEXICAL_INDEX in VectorCreator.capabilities(settings.VECTOR_STORE)
    except Exception:
        return False


def ensure_lookup_index() -> Optional[str]:
    """Build the index that reads a document's chunks by key, when it is missing (pgvector only).

    Run at the start of the ``index-lexical`` sweep and of ``docsgpt
    lexical-index``; one catalog lookup when the index exists already. A
    failure is logged, never raised: reads work without the index, slower.

    Returns:
        str | None: The outcome of ``pgvector.ensure_document_key_index``,
        ``"error"`` when it failed, None on a store without the keyword index.
    """
    if not store_has_index():
        return None
    try:
        from docsgpt.vectorstore.pgvector import ensure_document_key_index

        return ensure_document_key_index()
    except Exception:
        logger.warning("Building the document-key index of the vectors table failed", exc_info=True)
        return "error"


def index_source(source_id: str, max_chunks: Optional[int] = None, batch_size: int = BATCH_SIZE) -> Dict[str, Any]:
    """Index the chunks of one source that have no current index row.

    Args:
        source_id: The source.
        max_chunks: Stop after about this many chunks; None indexes them all.
        batch_size: Chunks per transaction.

    Returns:
        dict: ``source_id``, ``indexed`` (chunks written), ``done`` (none left)
        and ``seconds``; ``locked`` when the chunks left are held by an edit,
        ``error`` when a batch failed (the batches before it stay).
    """
    from docsgpt.vectorstore.vector_creator import VectorCreator

    started = time.monotonic()
    report: Dict[str, Any] = {"source_id": str(source_id), "indexed": 0, "done": False}
    store = VectorCreator.create_vectorstore(settings.VECTOR_STORE, str(source_id), settings.EMBEDDINGS_KEY)
    after = 0
    try:
        while max_chunks is None or report["indexed"] < max_chunks:
            size = batch_size if max_chunks is None else max(1, min(batch_size, max_chunks - report["indexed"]))
            written, last = store.index_lexical_batch(after_id=after, limit=size)
            report["indexed"] += written
            if last is None:
                report["done"] = True
                break
            if not written:
                # Chunks are left but an edit holds them; the next visit takes them.
                report["locked"] = True
                break
            after = last
    except Exception as exc:
        logger.warning("Indexing source %s for keyword search failed", source_id, exc_info=True)
        report["error"] = type(exc).__name__
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()
    report["seconds"] = round(time.monotonic() - started, 2)
    return report


def index_pending_sources(
    limit: Optional[int] = SOURCES_PER_TICK, chunk_budget: Optional[int] = CHUNKS_PER_TICK,
    chunk_counts: Optional[Dict[str, int]] = None,
) -> Dict[str, Any]:
    """Index the sources whose chunks are not all in the index, fewest missing first.

    A source whose visit failed in the last ``FAILED_BACKOFF_SECONDS`` comes
    after every other one, so a few failing sources can't hold every visit.

    Args:
        limit: Most sources visited; None visits every one.
        chunk_budget: Most chunks indexed across them; None has no limit.
        chunk_counts: The vectors table's chunk counts, when the sweep has read them already.

    Returns:
        dict: ``sources`` (one :func:`index_source` report each) and
        ``pending`` (sources left with missing chunks before this run);
        ``skipped`` with the reason when the store keeps no index.
    """
    if not store_has_index():
        return {"sources": [], "skipped": "store has no lexical index"}
    from docsgpt.vectorstore.pgvector import lexical_pending_sources

    pending = lexical_pending_sources(chunk_counts=chunk_counts) if chunk_counts is not None \
        else lexical_pending_sources()
    # A source whose last visit failed goes behind the others for a while, so it can't take every slot.
    failed = _failed_recently(list(pending))
    order = sorted(pending, key=lambda source_id: (source_id in failed, pending[source_id], source_id))
    if limit is not None:
        order = order[:max(0, int(limit))]
    reports = []
    left = chunk_budget
    for source_id in order:
        if left is not None and left <= 0:
            break
        report = index_source(source_id, max_chunks=left)
        reports.append(report)
        if report.get("error"):
            _mark_failed(source_id)
        if left is not None:
            left -= report["indexed"]
    if reports:
        logger.info(
            "index-lexical: %d chunks indexed across %d sources (%d sources were pending)",
            sum(report["indexed"] for report in reports), len(reports), len(pending),
        )
    return {"sources": reports, "pending": len(pending)}


def backfill_side_tables(row_budget: int = SIDE_ROWS_PER_TICK) -> Optional[Dict[str, Any]]:
    """Write the layout and half-precision rows of index rows that lack them, fewest missing first.

    For index rows written before the side tables existed. A source reads
    through its side tables once every one of its chunks has its rows; until
    then it reads as before. The tables are vacuumed after a tick that wrote
    rows, so their rows read by index-only scan, and once nothing is left
    their indexes are rebuilt, once (``pgvector.compact_side_indexes``).

    Args:
        row_budget: Most rows written across sources.

    Returns:
        dict | None: ``sources`` (``{"source_id", "layout", "dense"}``, or
        ``error``) and ``pending``, with ``skipped: "privileges"`` when this
        role may not write them; None on a store without the keyword index.
    """
    if not store_has_index():
        return None
    from docsgpt.vectorstore.pgvector import (
        compact_side_indexes,
        repair_side_schema,
        side_backfill_allowed,
        side_rows_pending,
        vacuum_side_tables,
    )
    from docsgpt.vectorstore.vector_creator import VectorCreator

    # Whatever a boot could not make (a lock not granted in time, a role that may not): made now.
    try:
        repair_side_schema()
    except Exception:
        logger.warning("Making the side tables failed; searches read without them", exc_info=True)
    pending = side_rows_pending()
    # A role that may not write them (not the tables' owner, no grants) skips it, logged once.
    if pending and not side_backfill_allowed():
        return {"sources": [], "pending": len(pending), "skipped": "privileges"}
    order = sorted(pending, key=lambda source_id: (sum(pending[source_id]), source_id))
    reports = []
    left = max(0, int(row_budget))
    for source_id in order:
        if left <= 0:
            break
        report: Dict[str, Any] = {"source_id": source_id}
        store = None
        try:
            store = VectorCreator.create_vectorstore(settings.VECTOR_STORE, source_id, settings.EMBEDDINGS_KEY)
            report.update(store.backfill_side_rows(limit=left))
        except Exception as exc:
            logger.warning("Writing the side rows of source %s failed", source_id, exc_info=True)
            report["error"] = type(exc).__name__
        finally:
            close = getattr(store, "close", None)
            if callable(close):
                close()
        reports.append(report)
        left -= report.get("layout", 0) + report.get("dense", 0)
    if any(report.get("layout") or report.get("dense") for report in reports):
        vacuum_side_tables()
        logger.info(
            "index-lexical: side rows written for %d sources (%d sources were pending)", len(reports), len(pending),
        )
    result: Dict[str, Any] = {"sources": reports, "pending": len(pending)}
    if not pending:
        # Nothing left to backfill: rebuild the indexes the backfill left half full, once per database.
        compacted = compact_side_indexes()
        if compacted:
            result["compacted"] = compacted
    return result


def source_indexes_on() -> bool:
    """Whether the sweep keeps per-source vector indexes (pgvector, ``PGVECTOR_SOURCE_INDEX_MIN_ROWS`` above 0)."""
    threshold = settings.PGVECTOR_SOURCE_INDEX_MIN_ROWS
    return isinstance(threshold, int) and threshold > 0 and store_has_index()


def chunk_counts_for_sweep() -> Optional[Dict[str, Tuple[int, int]]]:
    """Every source's chunks and chunks with a vector, read once for the sweep's phases; None when not needed.

    The keyword index phase counts on its own otherwise; the per-source index
    phase needs the vectors too, so with it on both are read in one pass.
    """
    if not source_indexes_on():
        return None
    from docsgpt.vectorstore.pgvector import chunk_and_vector_counts

    return chunk_and_vector_counts()


def reconcile_vector_indexes(chunk_counts: Optional[Dict[str, int]] = None) -> Optional[Dict[str, Any]]:
    """Build or drop the per-source vector indexes (``source_index.reconcile_source_indexes``), pgvector only.

    Args:
        chunk_counts: Each source's chunks with a vector, when the sweep has read them already.

    Returns:
        dict | None: Its report; None on another store or with the threshold at 0 (the default).
    """
    if not source_indexes_on():
        return None
    from docsgpt.vectorstore.source_index import reconcile_source_indexes

    return reconcile_source_indexes(chunk_counts=chunk_counts)

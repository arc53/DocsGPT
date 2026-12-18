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
#: Most chunk ids the side tables' check goes through a tick, across sources: a source's pass goes through its ids
#: once, in windows, and goes on at the next tick where it stopped.
SIDE_CHECKS_PER_TICK = 2_000_000
#: Most seconds the side-table phase runs a tick: well under the 900 s beat interval (``LEXICAL_TICK_SECONDS``), so
#: a first fill of many sources holds an ingest slot for part of each tick, never into the next. A source's pass
#: stops between slices and goes on from its recorded place at the next tick.
SIDE_SECONDS_PER_TICK = 480

#: The store capability this needs.
LEXICAL_INDEX = "lexical_index"

#: How long a source whose visit failed waits behind the others, in seconds.
FAILED_BACKOFF_SECONDS = 6 * 3600
_FAILED_KEY = "docsgpt:lexical:failed:"
#: The same for the side tables' pass: a source whose pass failed or met a held row goes behind the others, so a
#: few blocked sources can't spend every tick's time budget ahead of the healthy ones.
_SIDE_FAILED_KEY = "docsgpt:lexical:side_failed:"


def _failed_recently(source_ids, prefix: str = _FAILED_KEY) -> set:
    """The sources whose last visit failed within ``FAILED_BACKOFF_SECONDS`` (none without Redis)."""
    try:
        from docsgpt.cache import get_redis_instance

        client = get_redis_instance()
        if client is None or not source_ids:
            return set()
        values = client.mget([prefix + source_id for source_id in source_ids])
    except Exception:
        return set()
    return {source_id for source_id, value in zip(source_ids, values) if value}


def _mark_failed(source_id: str, prefix: str = _FAILED_KEY) -> None:
    """Remember for ``FAILED_BACKOFF_SECONDS`` that a source's visit failed; a Redis failure is ignored."""
    try:
        from docsgpt.cache import get_redis_instance

        client = get_redis_instance()
        if client is not None:
            client.set(prefix + source_id, "1", ex=FAILED_BACKOFF_SECONDS)
    except Exception:
        logger.debug("could not record the failed visit of %s", source_id, exc_info=True)


def _clear_failed(source_id: str, prefix: str) -> None:
    """Forget a source's failed visit once one goes through cleanly; a Redis failure is ignored."""
    try:
        from docsgpt.cache import get_redis_instance

        client = get_redis_instance()
        if client is not None:
            client.delete(prefix + source_id)
    except Exception:
        logger.debug("could not clear the failed visit of %s", source_id, exc_info=True)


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


def backfill_side_tables(
    row_budget: int = SIDE_ROWS_PER_TICK,
    chunk_counts: Optional[Dict[str, int]] = None,
    check_budget: int = SIDE_CHECKS_PER_TICK,
    time_budget: Optional[float] = SIDE_SECONDS_PER_TICK,
) -> Optional[Dict[str, Any]]:
    """Check the side rows of the sources not marked ready, write those missing or wrong, smallest source first.

    A source reads through its side tables only once a check of all its
    rows has marked it ready under the side tables' generation then
    (``PGVectorStore.mark_side_ready``); until then, or once that generation
    has passed (a side table made again or emptied, a trigger dropped), it
    reads as before. The tables are vacuumed after a tick that wrote rows, so
    their rows read by index-only scan, and once every source is ready their
    indexes are rebuilt, once per generation (``pgvector.compact_side_indexes``).

    Args:
        row_budget: Most rows written across sources.
        chunk_counts: Every source's chunks, when the sweep has counted them already.
        check_budget: Most chunk ids gone through across sources (each source's pass goes on at the next tick).
        time_budget: Most seconds, counted from the call; no source (or slice of one) is begun after it.
            None has no time limit.

    Returns:
        dict | None: ``sources`` (``{"source_id", "layout", "dense", "ready"}``,
        or ``error``) and ``pending`` (sources not ready at the start), with
        ``skipped: "privileges"`` when this role may not write them, or
        ``skipped: "source order index ..."`` while that index is not there,
        or ``skipped: "side schema not repaired"`` while the upkeep has not
        completed (:func:`repair_side_schema`), and
        ``compacted`` when the indexes were rebuilt; None on a store without
        the keyword index. ``out_of_time`` is set when the time budget ended
        the tick before every pending source was gone through.
    """
    deadline = None if time_budget is None else time.monotonic() + max(0.0, float(time_budget))
    if not store_has_index():
        return None
    from docsgpt.vectorstore.pgvector import (
        chunk_counts_by_source,
        compact_side_indexes,
        ensure_source_order_index,
        repair_side_schema,
        side_backfill_allowed,
        side_sources_pending,
        vacuum_side_tables,
    )
    from docsgpt.vectorstore.vector_creator import VectorCreator

    # Whatever a boot could not make (a lock not granted in time, a role that may not): made now. Its check of a
    # schema already right writes nothing; until it has passed, no source is gone through (nor marked ready under
    # a trigger function another build replaced, say).
    repaired = False
    try:
        repaired = repair_side_schema() is True
    except Exception:
        logger.warning("Making the side tables failed; searches read without them", exc_info=True)
    counts = dict(chunk_counts) if chunk_counts is not None else chunk_counts_by_source()
    # A role that may not write them (not the tables' owner, no grants) skips it, logged once; one that may write
    # the layout's but not the half-precision rows keeps the layout alone.
    layout_ok, dense_ok = side_backfill_allowed()
    pending = side_sources_pending(list(counts), dense=dense_ok)
    if pending is None:
        return {"sources": [], "pending": 0}
    if pending and not layout_ok:
        return {"sources": [], "pending": len(pending), "skipped": "privileges"}
    if pending and not repaired:
        logger.info("The side tables' upkeep did not complete (another process holds it, or it failed); "
                    "no source is gone through this tick")
        return {"sources": [], "pending": len(pending), "skipped": "side schema not repaired"}
    # The index a pass goes through a source's chunks by, so it costs the source's own rows (built concurrently,
    # once). Without it a slice would read the whole source, or walk the table: no pass until it is there.
    if pending:
        order_index = _source_order_index(ensure_source_order_index)
        if order_index not in ("present", "built", "rebuilt"):
            return {"sources": [], "pending": len(pending), "skipped": f"source order index {order_index}"}
    # A source whose last pass failed or met a held row goes behind the others (smallest first within each).
    held_back = _failed_recently(list(pending), _SIDE_FAILED_KEY)
    order = sorted(pending, key=lambda source_id: (source_id in held_back, counts.get(source_id, 0), source_id))
    reports = []
    left, checks = max(0, int(row_budget)), max(0, int(check_budget))
    out_of_time = False
    for source_id in order:
        if left <= 0 or checks <= 0:
            break
        if deadline is not None and time.monotonic() >= deadline:
            out_of_time = True
            break
        report: Dict[str, Any] = {"source_id": source_id}
        store = None
        try:
            store = VectorCreator.create_vectorstore(settings.VECTOR_STORE, source_id, settings.EMBEDDINGS_KEY)
            report.update(store.backfill_side_rows(limit=left, budget=checks, dense=dense_ok, deadline=deadline))
        except Exception as exc:
            logger.warning("Writing the side rows of source %s failed", source_id, exc_info=True)
            report["error"] = type(exc).__name__
        finally:
            close = getattr(store, "close", None)
            if callable(close):
                close()
        reports.append(report)
        if report.get("error") or report.get("busy"):
            _mark_failed(source_id, _SIDE_FAILED_KEY)
        elif source_id in held_back:
            _clear_failed(source_id, _SIDE_FAILED_KEY)
        left -= report.get("layout", 0) + report.get("dense", 0)
        checks -= report.get("scanned", 0)
    if any(report.get("layout") or report.get("dense") for report in reports):
        vacuum_side_tables()
        logger.info(
            "index-lexical: side rows written for %d sources (%d sources were pending)", len(reports), len(pending),
        )
    # Or within the last source's pass: it stopped between slices, to go on at the next tick.
    if deadline is not None and reports and not reports[-1].get("ready") and time.monotonic() >= deadline:
        out_of_time = True
    result: Dict[str, Any] = {"sources": reports, "pending": len(pending)}
    if out_of_time:
        result["out_of_time"] = True
        logger.info("index-lexical: the side-table phase used its %s s; %d of %d pending sources gone through",
                    time_budget, len(reports), len(pending))
    if len(reports) == len(pending) and all(report.get("ready") for report in reports):
        # Every source ready: rebuild the indexes the backfill left half full, once per generation. The claim
        # checks again, in its own statement, that every source is ready under the generation it is for.
        compacted = compact_side_indexes(list(counts), dense=dense_ok)
        if compacted:
            result["compacted"] = compacted
    return result


#: How long a failed build of the source-order index waits before the next try, in seconds.
ORDER_INDEX_BACKOFF_SECONDS = 3600
_ORDER_INDEX_FAILED_KEY = "docsgpt:lexical:order_index_failed"


def _source_order_index(ensure: Any) -> str:
    """Build the source-order index if it is missing (``ensure``), unless a build failed within the backoff.

    A failed build is logged once and not tried again for
    :data:`ORDER_INDEX_BACKOFF_SECONDS` (with Redis; without, at the next tick).

    Returns:
        str: ``ensure``'s outcome, ``"backing off"``, or ``"failed"``.
    """
    try:
        from docsgpt.cache import get_redis_instance

        client = get_redis_instance()
    except Exception:
        client = None
    try:
        if client is not None and client.get(_ORDER_INDEX_FAILED_KEY):
            return "backing off"
    except Exception:
        logger.debug("could not read the source-order index's backoff", exc_info=True)
    try:
        return ensure()
    except Exception:
        logger.warning("Building the source-order index of the vectors table failed; tried again in %d s",
                       ORDER_INDEX_BACKOFF_SECONDS, exc_info=True)
        try:
            if client is not None:
                client.set(_ORDER_INDEX_FAILED_KEY, "1", ex=ORDER_INDEX_BACKOFF_SECONDS)
        except Exception:
            logger.debug("could not record the source-order index's backoff", exc_info=True)
        return "failed"


def source_indexes_on() -> bool:
    """Whether the sweep keeps per-source vector indexes (pgvector, ``PGVECTOR_SOURCE_INDEX_MIN_ROWS`` above 0)."""
    threshold = settings.PGVECTOR_SOURCE_INDEX_MIN_ROWS
    return isinstance(threshold, int) and threshold > 0 and store_has_index()


def chunk_counts_for_sweep() -> Optional[Dict[str, Tuple[int, Optional[int]]]]:
    """Every source's chunks, and with the per-source index phase on its chunks with a vector, read once a tick.

    The keyword index and side-table phases need the chunk counts; the
    per-source index phase needs the vectors too, so with it on both are read
    in one pass. None on a store without the keyword index.
    """
    if not store_has_index():
        return None
    from docsgpt.vectorstore.pgvector import chunk_and_vector_counts, chunk_counts_by_source

    if source_indexes_on():
        return dict(chunk_and_vector_counts())
    return {source_id: (count, None) for source_id, count in chunk_counts_by_source().items()}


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

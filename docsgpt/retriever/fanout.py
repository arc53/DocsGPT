"""Shared helpers for fanning one query out across several vector stores.

Attaching N sources used to cost N query embeddings and N serial round trips.
The pieces here collapse that to one embedding plus one bounded, order-
preserving thread pool, and are reused by :mod:`docsgpt.retriever.classic_rag`
and :mod:`docsgpt.services.search_service` so both paths behave the same.
"""

from __future__ import annotations

import contextvars
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple, TypeVar

from docsgpt import tracing
from docsgpt.core import log_context
from docsgpt.core.settings import settings
from docsgpt.tracing.retrieval import mark_retrieval_degraded, start_embedding_span

logger = logging.getLogger(__name__)

# Fallback fan-out width when ``RETRIEVAL_MAX_PARALLEL_SOURCES`` is unset.
DEFAULT_MAX_PARALLEL_SOURCES = 4

# Attributes the vector stores keep their embeddings object on, in the order
# they are probed. Stores that build embeddings inline (elasticsearch)
# expose none of them and are handled by the ``_get_embeddings`` fallback.
EMBEDDING_ATTRS = ("_embedding", "_embeddings", "embeddings")

Job = TypeVar("Job")
Result = TypeVar("Result")


def max_parallel_sources(n_sources: int, settings_obj: Any = None) -> int:
    """Worker count for the per-source fan-out, bounded by the source count.

    Args:
        n_sources: Number of sources about to be searched.
        settings_obj: Settings to read ``RETRIEVAL_MAX_PARALLEL_SOURCES`` from;
            defaults to the global settings.

    Returns:
        int: Worker count, at least 1 and never above ``n_sources``.
    """
    config = settings if settings_obj is None else settings_obj
    configured = getattr(
        config, "RETRIEVAL_MAX_PARALLEL_SOURCES", DEFAULT_MAX_PARALLEL_SOURCES
    )
    try:
        configured = int(configured)
    except (TypeError, ValueError):
        configured = DEFAULT_MAX_PARALLEL_SOURCES
    return max(1, min(configured, n_sources))


def store_embeddings(docsearch) -> Optional[Any]:
    """Return the embeddings object a vector store searches with, if any."""
    for attr in EMBEDDING_ATTRS:
        embedder = getattr(docsearch, attr, None)
        if embedder is not None and hasattr(embedder, "embed_query"):
            return embedder
    getter = getattr(docsearch, "_get_embeddings", None)
    if callable(getter):
        try:
            return getter(settings.EMBEDDINGS_NAME, settings.EMBEDDINGS_KEY)
        except Exception as e:
            logger.debug("Could not resolve store embeddings: %s", e)
    return None


def embed_questions(docsearch, questions: Iterable[str]) -> Dict[str, List[float]]:
    """Embed each distinct query once for the whole retrieval.

    See :func:`_embed_questions`, which also reports why embedding failed.

    Args:
        docsearch: Any store of the retrieval; only its embedder is used.
        questions: Queries to embed (duplicates are embedded once).

    Returns:
        dict: ``{question: vector}``, or ``{}`` when no embedder is reachable
        or embedding fails.
    """
    return _embed_questions(docsearch, questions)[0]


def _embed_questions(
    docsearch, questions: Iterable[str]
) -> Tuple[Dict[str, List[float]], Optional[BaseException]]:
    """Embed each distinct query once for the whole retrieval.

    Every source of one retrieval shares a single embeddings config
    (``settings.EMBEDDINGS_NAME`` is global — nothing per-source overrides it),
    so a vector computed with one store's embedder is valid for all of them.
    That turns N sources from N query embeddings into one.

    Args:
        docsearch: Any store of the retrieval; only its embedder is used.
        questions: Queries to embed (duplicates are embedded once).

    Returns:
        tuple: ``({question: vector}, None)``; or ``({}, None)`` when no
        embedder is reachable and ``({}, error)`` when embedding fails. Either
        way every store then embeds its own query, exactly as before.
    """
    embedder = store_embeddings(docsearch)
    if embedder is None:
        return {}, None
    distinct = list(dict.fromkeys(questions))
    span = start_embedding_span(
        settings.EMBEDDINGS_NAME,
        inputs=len(distinct),
        **{"docsgpt.embeddings_backend": type(embedder).__name__},
    )
    try:
        vectors = {question: embedder.embed_query(question) for question in distinct}
    except Exception as e:
        span.end(error=e)
        if _same_text_would_fail_again(e):
            logger.warning(
                "Query embedding failed (%s); not re-sending it once per store.", e
            )
        else:
            logger.warning(
                "Query embedding failed (%s); each store will embed its own.", e
            )
        return {}, e
    span.end()
    return vectors, None


def _error_chain(error: BaseException) -> Iterator[BaseException]:
    """``error`` and everything it wraps, each once."""
    seen = set()
    current: Optional[BaseException] = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _same_text_would_fail_again(error: BaseException) -> bool:
    """True when the embedder itself failed, not one store.

    Every store of a retrieval embeds with the same embedder, so after a 5xx,
    a timeout or a connection error the same text fails again -- and sending
    it once per store multiplies the load that likely caused the failure: an
    oversized query that OOM-killed the embedder was re-sent N more times, in
    parallel. Anything else (a 4xx, a malformed response) keeps the per-store
    fallback.
    """
    import requests

    for exc in _error_chain(error):
        if isinstance(exc, (requests.Timeout, requests.ConnectionError, TimeoutError, ConnectionError)):
            return True
        if type(exc).__name__ in ("APITimeoutError", "APIConnectionError"):
            # The OpenAI client's own transport errors.
            return True
    status = _status_code(error)
    return status is not None and status >= 500


def _status_code(error: BaseException) -> Optional[int]:
    """The HTTP status behind ``error`` or anything it wraps, if there is one."""
    for exc in _error_chain(error):
        for holder in (exc, getattr(exc, "response", None)):
            status = getattr(holder, "status_code", None)
            if isinstance(status, int):
                return status
    return None


def _report_degraded(error: BaseException, source_count: int, *, searched: bool = True) -> None:
    """Log and trace a retrieval that will answer from no context at all.

    The query embed failed and either every source search failed after it or,
    when the embedder itself failed, no search ran. Either way the turn goes
    on with nothing retrieved. Each piece alone is a WARNING or a per-source
    ERROR; this is the one event that says the retrieval as a whole came back
    empty because of it.

    Args:
        error: Why the query embed failed.
        source_count: Sources the retrieval covered.
        searched: Whether the per-source searches ran (and all failed).
    """
    status_code = _status_code(error)
    ctx = log_context.snapshot()
    logger.error(
        "retrieval_degraded status_code=%s source_count=%d activity_id=%s user_id=%s: "
        "query embedding failed (%s) and %s; answering without retrieved context",
        status_code,
        source_count,
        ctx.get("activity_id"),
        ctx.get("user_id"),
        error,
        "every source search failed" if searched else "no source was searched",
        extra={
            "event": "retrieval_degraded",
            "status_code": status_code,
            "source_count": source_count,
        },
    )
    mark_retrieval_degraded(status_code=status_code)


def run_source_jobs(
    fn: Callable[[Job], Result],
    jobs: Iterable[Job],
    workers: Optional[int] = None,
) -> List[Result]:
    """Run one job per source, concurrently when there are several.

    Args:
        fn: Per-source callable; it must swallow its own errors, since a raise
            here aborts the whole fan-out.
        jobs: Job payloads, in source order.
        workers: Pool size; defaults to :func:`max_parallel_sources`.

    Returns:
        list: ``fn`` results in the original job order, so the caller's merge
        stays deterministic no matter which source finishes first.
    """
    jobs = list(jobs)
    if not jobs:
        return []
    if workers is None:
        workers = max_parallel_sources(len(jobs))
    if workers == 1:
        return [fn(job) for job in jobs]
    # Pool threads don't inherit context: carry the trace and its current
    # retrieval span in so per-source spans nest under it.
    traced_fn = tracing.wrap(fn)
    # Nor the caller's context variables -- the log ids and the OTel context
    # -- without which per-source log lines carry trace id 0. Each job gets
    # its own copy: one Context cannot be entered by two threads at once.
    contexts = [contextvars.copy_context() for _ in jobs]
    with ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="rag-source"
    ) as pool:
        return list(pool.map(lambda ctx, job: ctx.run(traced_fn, job), contexts, jobs))


def fetch_per_source(
    items: List[Job],
    build_store: Callable[[Job], Any],
    search: Callable[[Job, Optional[Any], Optional[List[float]]], Result],
    question_of: Callable[[Job], str],
    label_of: Callable[[Job], Any] = str,
    workers_for: Optional[Callable[[int], int]] = None,
    on_degraded: Optional[Callable[[BaseException], None]] = None,
) -> List[Optional[Result]]:
    """Search every source: one store built up front, one embedding, one fan-out.

    The first store is built on the calling thread because its embeddings
    object supplies the shared query vector — and priming the embeddings
    singleton there keeps the workers off a concurrent model load. The searches
    then run on a bounded pool, and results come back in the original source
    order so the caller's merge stays deterministic.

    Args:
        items: One entry per source, in the order results must come back.
        build_store: Builds the vector store for an item; may raise.
        search: ``(item, store_or_None, query_vector_or_None) -> result``. It
            must swallow its own errors and report failure as ``None``, since a
            raise here aborts the whole fan-out.
        question_of: The query for an item, used to look up its shared vector.
        label_of: Item identifier for the store-construction error log.
        workers_for: Pool size from the job count; defaults to
            :func:`max_parallel_sources`.
        on_degraded: Called with the query embed's error when every source
            came back ``None`` because of it (the retrieval is degraded, see
            :func:`_report_degraded`); never for a source that fails on its own,
            such as one with no index yet. When given, a first store that can't
            be built hands the shared embed to the next one that can, so a
            failed embed still reaches it; without it (the answer path) the
            other sources then run store-less, each embedding its own query.

    Returns:
        list: One entry per item, in ``items`` order. ``None`` marks a source
        whose store could not be built or whose search reported failure --
        or every source, unsearched, when the shared query embed failed in the
        embedder itself (5xx, timeout, connection), since each store would
        only re-send the same text to it.
    """
    items = list(items)
    if not items:
        return []

    def _dispatch(jobs: List[Any]) -> List[Optional[Result]]:
        if not jobs:
            return []
        workers = workers_for(len(jobs)) if workers_for is not None else None
        return run_source_jobs(lambda job: search(*job), jobs, workers=workers)

    def _build(item: Job) -> Optional[Any]:
        try:
            return build_store(item)
        except Exception as e:
            logger.error("Error searching vectorstore %s: %s", label_of(item), e, exc_info=True)
            return None

    first_store = _build(items[0])
    if first_store is None and on_degraded is None:
        # The first source is already a logged failure; the rest still run,
        # each embedding its own query (there is no store to borrow one from).
        return [None] + _dispatch([(item, None, None) for item in items[1:]])

    # With ``on_degraded`` the caller must hear of a failed embed, which a
    # store-less fan-out would hide (each source fails alone, swallowed): the
    # next store that builds embeds for the rest. The sources before it are
    # logged failures, such as ones with no index yet.
    skipped = 0
    while first_store is None and skipped + 1 < len(items):
        skipped += 1
        first_store = _build(items[skipped])
    if first_store is None:
        return [None] * len(items)
    rest = items[skipped:]

    vectors, embed_error = _embed_questions(
        first_store, [question_of(item) for item in rest]
    )
    if embed_error is not None and _same_text_would_fail_again(embed_error):
        # Each store would re-send the same text to the same failing embedder.
        # No search runs, so no per-source error is logged: say it per source.
        for item in rest:
            logger.warning("Source %s was not searched: the query embedding failed", label_of(item))
        _report_degraded(embed_error, len(items), searched=False)
        if on_degraded is not None:
            on_degraded(embed_error)
        return [None] * len(items)
    results = [None] * skipped + _dispatch(
        [
            (item, first_store if idx == 0 else None, vectors.get(question_of(item)))
            for idx, item in enumerate(rest)
        ]
    )
    if embed_error is not None and all(result is None for result in results):
        _report_degraded(embed_error, len(items))
        if on_degraded is not None:
            on_degraded(embed_error)
    return results

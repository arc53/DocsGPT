"""Shared retrieval service used by the HTTP search route and the MCP tool.

Flask-free. Raises domain exceptions (``InvalidAPIKey``, ``SearchFailed``)
that callers translate into their own wire protocol (HTTP status codes,
MCP error responses, etc.).
"""

from __future__ import annotations

import logging
from contextlib import nullcontext
from typing import Any, ContextManager, Dict, List, Optional, Tuple

from docsgpt import tracing
from docsgpt.api.owner_pause import AgentPausedError, refuse_if_owner_deactivated
from docsgpt.connectors.attribution import ConnectorLabelCache, chunk_link
from docsgpt.core.settings import settings
from docsgpt.retriever.fanout import fetch_per_source
from docsgpt.retriever.filters import FILTERED_SEARCH, store_capabilities
from docsgpt.retriever.labels import display_title
from docsgpt.retriever.name_lookup import lead_with_name_hits, search_named_documents
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.session import db_readonly
from docsgpt.tracing.retrieval import describe_documents, start_retrieval_span
from docsgpt.vectorstore.vector_creator import VectorCreator

logger = logging.getLogger(__name__)

# The most hits one search returns (the chat path allows 500), and what a ``chunks`` that is no number reads as.
SEARCH_MAX_CHUNKS = 50
SEARCH_DEFAULT_CHUNKS = 5


class InvalidAPIKey(Exception):
    """The supplied ``api_key`` does not resolve to an agent."""


class SearchFailed(Exception):
    """Unexpected error during retrieval (e.g. DB outage). Caller maps to 5xx."""


def _collect_source_ids(agent: Dict[str, Any]) -> List[str]:
    """Extract the ordered list of source UUIDs to search.

    Prefers ``extra_source_ids`` (PG ARRAY(UUID) of multi-source agents);
    falls back to the legacy single ``source_id`` field.
    """
    source_ids: List[str] = []
    extra = agent.get("extra_source_ids") or []
    for src in extra:
        if src:
            source_ids.append(str(src))
    if not source_ids:
        single = agent.get("source_id")
        if single:
            source_ids.append(str(single))
    return source_ids


def _authorized_source_ids(conn, agent: Dict[str, Any], source_ids: List[str]) -> List[str]:
    """Drop source ids the agent may not read.

    ``_collect_source_ids`` trusts whatever the agent row carries, and this
    service searches those ids directly. That made it the second half of a
    real disclosure: ``/api/share`` resolved a client-supplied source with no
    ownership predicate and baked it into the agent it created, after which
    this path returned another tenant's documents. The share route is fixed,
    but a row written before that — or by any future write path with the same
    gap — is still live here, so re-resolve against the owner rather than
    trusting the stored value.

    Args:
        conn: Open read connection.
        agent: The agent row resolved from the API key.
        source_ids: Ids extracted from that row.

    A source the owner can't read still searches while the editor who
    attached it (its sponsor) can edit the agent and still owns or edits
    the source.

    Returns:
        list: The subset the agent's owner (or a live sponsor) may read.
    """
    owner = agent.get("user_id")
    if not owner:
        logger.warning("Agent %s has no owner; refusing to search its sources.", agent.get("id"))
        return []

    from docsgpt.api.user.resource_access import ref_principal

    allowed = []
    for sid in source_ids:
        try:
            permitted = ref_principal(conn, "agent", agent, "source", str(sid)) is not None
        except Exception:
            # Fail closed, matching the answer path.
            logger.warning("Access check failed for source %s; dropping it.", sid)
            continue
        if permitted:
            allowed.append(sid)
        else:
            logger.warning(
                "Agent %s references source %s its owner %s cannot read; dropping it.",
                agent.get("id"), sid, owner,
            )
    return allowed


def _search_one(
    source_id: str,
    docsearch: Any,
    query: str,
    k: int,
    query_vector: Optional[List[float]],
) -> Optional[List[Any]]:
    """Search one source, returning its hits or ``None`` when it fails.

    Builds the vector store when not supplied, so each worker thread owns its
    own store instance (and therefore its own DB connection). Errors are logged
    and reported as ``None`` so one broken index cannot take the rest down.

    The automatic name lookup runs as it does for an answer: passages of the
    source's documents that the query names by a code lead its hits, at most
    half of the source's share of the results (``k`` is twice that share).
    """
    try:
        if docsearch is None:
            docsearch = VectorCreator.create_vectorstore(
                settings.VECTOR_STORE, source_id, settings.EMBEDDINGS_KEY
            )
        search_kwargs: Dict[str, Any] = {"k": k}
        if query_vector is not None:
            search_kwargs["query_vector"] = query_vector
        hits = docsearch.search(query, **search_kwargs)
        if FILTERED_SEARCH not in store_capabilities(docsearch):
            return hits
        name_hits = search_named_documents(
            source_id, (query,), lambda ids: docsearch.search(query, **search_kwargs, doc_ids=ids)
        )
        return lead_with_name_hits(name_hits, hits, k // 2)[0]
    except Exception as e:
        logger.error(
            f"Error searching vectorstore {source_id}: {e}",
            exc_info=True,
        )
        return None


def _fetch_sources(
    query: str, source_ids: List[str], k: int
) -> List[Optional[List[Any]]]:
    """Fetch every source's hits: one query embedding, one bounded fan-out.

    Shares :func:`~docsgpt.retriever.fanout.fetch_per_source` with
    ``ClassicRAG`` so the search route and the answer path order, embed and
    degrade identically. A source that fails on its own (one with no index
    yet, say) comes back ``None`` and is skipped; but when the query could not
    be embedded and so no source answered, as with no worker consuming
    ``EMBEDDINGS_QUEUE``, the search fails rather than reading as "no results".

    Args:
        query: The query.
        source_ids: The sources, in order.
        k: Hits to ask each source for.

    Returns:
        list: Each source's hits, in ``source_ids`` order; ``None`` for a
        source whose search failed.

    Raises:
        SearchFailed: The query embed failed and no source answered.
    """
    degraded: List[BaseException] = []
    fetched = fetch_per_source(
        source_ids,
        lambda source_id: VectorCreator.create_vectorstore(
            settings.VECTOR_STORE, source_id, settings.EMBEDDINGS_KEY
        ),
        lambda source_id, docsearch, query_vector: _search_one(
            source_id, docsearch, query, k, query_vector
        ),
        lambda _source_id: query,
        on_degraded=degraded.append,
    )
    if degraded:
        raise SearchFailed("the query could not be embedded") from degraded[0]
    return fetched


def _search_sources(
    query: str, source_ids: List[str], chunks: int, origins: Optional[List[str]] = None
) -> List[Dict[str, Any]]:
    """Search across each source's vectorstore and return up to ``chunks`` hits.

    Per-source errors are logged and skipped so one broken index doesn't
    take down the whole search; a query that can't be embedded fails it
    (:func:`_fetch_sources`). Results are de-duplicated by content hash.
    A hit's link follows its source's "Link to the original files" as a
    chat citation's does (:func:`_apply_links`).

    Args:
        query: The query.
        source_ids: The sources, in order.
        chunks: Max number of hits.
        origins: When given, filled with each hit's source id, in the hits' order.

    Raises:
        SearchFailed: The query could not be embedded, so no source answered.
    """
    if chunks <= 0 or not source_ids:
        return []

    results: List[Dict[str, Any]] = []
    # ``(result, source_id, metadata)`` of each hit whose chunk has a link.
    linked: List[Tuple[Dict[str, Any], str, Dict[str, Any]]] = []
    # Blank ids build no store but still count here, so the per-source budget
    # matches what the serial implementation handed each real source.
    chunks_per_source = max(1, chunks // len(source_ids))
    seen_texts: set[int] = set()

    active_ids = [sid for sid in source_ids if sid and sid.strip()]
    if not active_ids:
        return []

    # Fetch every source up front, then merge serially in source order so the
    # dedupe / cap semantics are exactly what they were.
    fetched = _fetch_sources(query, active_ids, chunks_per_source * 2)

    for source_id, docs in zip(active_ids, fetched):
        if docs is None:
            continue

        try:
            for doc in docs:
                if len(results) >= chunks:
                    break

                if hasattr(doc, "page_content") and hasattr(doc, "metadata"):
                    page_content = doc.page_content
                    metadata = doc.metadata
                else:
                    page_content = doc.get("text", doc.get("page_content", ""))
                    metadata = doc.get("metadata", {})

                text_hash = hash(page_content[:200])
                if text_hash in seen_texts:
                    continue
                seen_texts.add(text_hash)

                # The document's title, whole; else its file name, else "Untitled".
                title = display_title(metadata)
                source = (metadata or {}).get("source", source_id)

                result = {
                    "text": page_content,
                    "title": title,
                    "source": source,
                }
                results.append(result)
                if origins is not None:
                    origins.append(source_id)
                if chunk_link(metadata) is not None:
                    linked.append((result, source_id, metadata))

            if len(results) >= chunks:
                break

        except Exception as e:
            logger.error(
                f"Error searching vectorstore {source_id}: {e}",
                exc_info=True,
            )
            continue

    _apply_links(linked)
    return results[:chunks]


def _guard_hits(agent: Dict[str, Any], results: List[Dict[str, Any]], origins: List[str]) -> List[Dict[str, Any]]:
    """The hits the agent's ``retrieval`` guardrails let a caller read.

    The engine is the one a chat turn of the agent runs with (its own
    controls merged with the instance floor, the same mode), built only when
    the stage has a control. Each hit is scored by the item-level controls
    with its source owner's allowances, read by the local controls on its own,
    text and title, and the policy judge reads the response once
    (``hits.screen_hits``). The caller reads every hit, so a hit a control
    withholds, or whose title or ``source`` a control blocks, is left out; a
    judge block leaves none. A redaction masks a hit's text and its title
    (``REDACTED_FIELDS``; the screening copy's ``path``, which holds the
    ``source``, is never copied back); its ``source`` is returned as stored, as the link the
    caller follows. Labels are read whole, as the caller gets them.
    ``monitor_only`` records and changes nothing. The decisions are recorded
    against the agent with no message. A scan that fails lets the hits
    through, as the stage does; an engine that cannot be built fails the
    search, as it fails a chat turn. The judge's model call runs under the
    billing and limits of the agent's outside traffic (:func:`_judge_run`).

    Args:
        agent: The agent row the key resolved to.
        results: The hits ``_search_sources`` returned.
        origins: Each hit's source id, aligned with ``results`` (missing ones read as unknown).

    Returns:
        ``results`` itself when no control applies, else the hits left, in order.

    Raises:
        SearchFailed: The engine could not be built.
        AgentNoPayerError: A judge would run and nobody pays for the agent's outside traffic.
        RunLimitReached: A judge would run, or ran, past the payer's allowance or the agent's limit.
    """
    from docsgpt.guardrails.runtime import resolve_config
    from docsgpt.guardrails.types import Stage

    config = resolve_config(agent.get("config"))
    if not config.controls_for(Stage.RETRIEVAL):
        return results
    if not results:
        # A search over its limits is refused whether or not it matched: the answer must not tell.
        _judge_run(agent, config)
        return results

    from docsgpt.background.guard import engine_for_row
    from docsgpt.guardrails import hits
    from docsgpt.quotas.run_limits import limits_stop
    from docsgpt.retriever.labels import REDACTED_FIELDS, WITHHELD_FIELDS_KEY

    agent_id = str(agent["id"]) if agent.get("id") else None
    try:
        engine = engine_for_row(agent, config, user_id=agent.get("user_id"), agent_id=agent_id)
    except Exception as e:
        raise SearchFailed("the agent's guardrails could not be built") from e
    if engine is None:
        return results
    docs = [
        _screening_doc(result, origins[index] if index < len(origins) else "")
        for index, result in enumerate(results)
    ]
    try:
        with _judge_run(agent, config):
            screened = hits.screen_hits(engine, {}, docs, items=True, whole_labels=True)
            # The judge's own call may have been refused and swallowed as "not evaluated".
            stop = limits_stop()
    finally:
        recorder = getattr(engine, "recorder", None)
        if recorder is not None:
            recorder.flush(None)
    if stop is not None:
        raise stop
    kept = []
    for result, doc in zip(results, screened):
        if doc.get("withheld") or doc.get(WITHHELD_FIELDS_KEY):
            continue
        masked = {
            key: doc[key] for key in ("text", *REDACTED_FIELDS)
            if key in result and key in doc and doc[key] != result[key]
        }
        kept.append({**result, **masked} if masked else result)
    return kept


def _judge_run(agent: Dict[str, Any], config: Any) -> ContextManager[Any]:
    """The billing the policy judge's model call runs under, as for a chat turn through the agent's key.

    It bills the agent's published-access payer, as outside traffic, against
    the limits that traffic meets (the payer's allowance, the agent's own
    token limit), checked before the call: a used-up limit refuses the search
    as it refuses an answer. Only a remote whole-text control (the judge)
    calls a model this path pays for; without one, nothing is read or checked.

    Args:
        agent: The agent row.
        config: Its resolved guardrails.

    Returns:
        The billing context, or a no-op one when no judge runs.

    Raises:
        AgentNoPayerError: Nobody pays for the agent's outside traffic.
        RunLimitReached: A limit is used up.
    """
    from docsgpt.guardrails.hits import remote_controls

    if not remote_controls(config):
        return nullcontext()
    from docsgpt.api.owner_pause import AgentNoPayerError
    from docsgpt.quotas.payer import billed_to, published_access_payer
    from docsgpt.quotas.run_limits import RunLimits
    from docsgpt.quotas.service import NoPayerError
    from docsgpt.workspaces.principal import team_of_principal

    payer = published_access_payer(agent)
    if not payer:
        raise AgentNoPayerError()
    try:
        # The check below runs before the billing context opens, so the run's kind is given here.
        limits = RunLimits.start(
            payer, bucket="agent", agent=agent, agent_id=str(agent["id"]) if agent.get("id") else None,
            api_key=agent.get("key"), outside=True, kind="published",
        )
    except NoPayerError as e:
        raise AgentNoPayerError() from e
    if limits is not None:
        limits.check_call()
    return billed_to(payer, kind="published", team_id=team_of_principal(agent.get("user_id")), limits=limits)


def _screening_doc(result: Dict[str, Any], source_id: str) -> Dict[str, Any]:
    """A search hit as the retrieval guardrails read a retrieved document.

    Its ``url`` is the hit's link (:func:`_apply_links`), else its
    ``source`` when that is an address. Any other ``source``, a path or an
    address that differs from the ``url``, goes in ``path``, so a control
    reads every address the caller gets.

    Args:
        result: The hit (``text``, ``title``, ``source``, and ``url`` when it has one).
        source_id: The source it came from, or ``""`` when not known.

    Returns:
        A new dict; ``result`` is left alone.
    """
    from docsgpt.retriever.labels import chunk_key

    doc = {
        "text": result.get("text"),
        "title": result.get("title"),
        "source_id": source_id,
        "chunk_key": chunk_key(result.get("text")),
    }
    url = result.get("url")
    if isinstance(url, str) and url:
        doc["url"] = url
    source = result.get("source")
    if isinstance(source, str) and source:
        if "://" in source and doc.get("url", source) == source:
            doc["url"] = source
        else:
            # A path, or an address beside a different ``url``: both are read.
            doc["path"] = source
    return doc


def _apply_links(linked: List[Tuple[Dict[str, Any], str, Dict[str, Any]]]) -> None:
    """Give each hit its link, or take its address away, as its source's "Link to the original files" says, in place.

    The same rule as a chat citation's (``ConnectorLabelCache.for_source``):
    while the switch is on, a hit carries its document's link in ``url`` (a
    synced file's in its service, a web page's address); while it is off, or
    for a source that could not be looked up, it carries none, and a
    ``source`` that is the document's address becomes its path, else its
    title. One lookup covers every source with such a hit; none is made
    without one.

    Args:
        linked: ``(hit, source_id, chunk metadata)`` of the hits whose chunk has a link (``chunk_link``).
    """
    if not linked:
        return
    links = ConnectorLabelCache()
    links.prefetch([source_id for _, source_id, _ in linked])
    for result, source_id, metadata in linked:
        labels = links.for_source(source_id, metadata)
        for key in ("url", "source"):
            if labels.get(key):
                result[key] = labels[key]


def search(
    api_key: str, query: str, chunks: int = 5, *, source: str = "search"
) -> List[Dict[str, Any]]:
    """Resolve an agent by API key and search its sources.

    Every search that reaches the sources is recorded as an execution trace
    owned by the agent's owner, under ``source``.

    Args:
        api_key: Agent API key (the opaque string stored on
            ``agents.key`` in Postgres).
        query: Free-text search query.
        chunks: Max number of hits to return, clamped to ``SEARCH_MAX_CHUNKS``;
            one that is no finite number reads as ``SEARCH_DEFAULT_CHUNKS``.
        source: Trace source name: ``search`` for ``/api/search``, ``mcp``
            for the MCP ``search_docs`` tool.

    Returns:
        List of hit dicts with ``text``, ``title``, ``source`` keys, and
        ``url`` (the document's link) while its source shows links.
        Empty list if the agent has no sources configured.

    Raises:
        InvalidAPIKey: if ``api_key`` does not resolve to an agent.
        AgentPausedError: if the agent's owner is deactivated.
        SearchFailed: on unexpected DB / infrastructure errors.
    """
    # The chat path's clamp, with the search's smaller cap: a key holder sets ``chunks``.
    from docsgpt.api.answer.services.stream_processor import _clamp_chunks

    try:
        chunks = _clamp_chunks(chunks, cap=SEARCH_MAX_CHUNKS)
    except (ValueError, TypeError, OverflowError):
        logger.warning("Invalid search chunks value %r, using %d", chunks, SEARCH_DEFAULT_CHUNKS)
        chunks = SEARCH_DEFAULT_CHUNKS
    if chunks <= 0:
        return []

    try:
        with db_readonly() as conn:
            agent = AgentsRepository(conn).find_by_key(api_key)
            if not agent:
                raise InvalidAPIKey()
            # The key pauses while its owner is deactivated.
            refuse_if_owner_deactivated(conn, agent)
            from docsgpt.api.user.folder_knowledge import folder_source_ids
            from docsgpt.api.user.resource_access import reader_sources, run_reader

            # A key holder is nobody signed in: a team's source reaches them
            # only through an agent of that team.
            with run_reader(""):
                # Authorize inside the same connection the agent was read on.
                source_ids = _authorized_source_ids(
                    conn, agent, _collect_source_ids(agent)
                )
                # Its knowledge folders read as their owner's filing.
                seen = {str(sid).lower() for sid in source_ids}
                folder_ids = folder_source_ids(conn, agent.get("knowledge_folder_ids"), "agent", agent)
                source_ids += [
                    sid for sid in reader_sources(conn, "agent", agent, folder_ids) if sid not in seen
                ]
    except (InvalidAPIKey, AgentPausedError):
        raise
    except Exception as e:
        raise SearchFailed("agent lookup failed") from e

    if not source_ids:
        # Nothing to search, but a search over its limits is refused as one with sources is.
        return _guard_hits(agent, [], [])

    trace = tracing.start_trace(
        source=source,
        user_id=agent.get("user_id"),
        agent_id=str(agent.get("id")) if agent.get("id") else None,
    )
    with tracing.activate(trace):
        try:
            with start_retrieval_span(
                f"retrieval {source}",
                sources=source_ids,
                **{"docsgpt.top_k": chunks},
            ) as span:
                origins: List[str] = []
                results = _search_sources(query, source_ids, chunks, origins=origins)
                describe_documents(span, results, query=query)
            return _guard_hits(agent, results, origins)
        finally:
            tracing.flush(trace)

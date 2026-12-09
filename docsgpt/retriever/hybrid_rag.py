"""Hybrid retriever fusing vector and keyword search via RRF.

Subclasses :class:`ClassicRAG` so the Dispatcher builds it with identical
ctor kwargs and it inherits rephrase + token-budgeting. Only the per-source
ranking is overridden.

A store with the word-rarity index (``lexical_index``, pgvector) whose index
holds every chunk of the source is ranked by
:func:`~docsgpt.retriever.lexical_rank.rank_source`: keyword search over the
chunks' text and their documents' names with word rarity, documents then
passages, fused with dense search, a soft cap per document. The selected
chunks are then followed by excerpt windows of the top documents
(``retrieval.excerpts``) and, for a question asking for a list, the list of
matching files (``retrieval.catalogue``), within the remaining budget.

Any other source, and one whose index is not complete yet, is ranked as
before: vector hits and keyword hits (``keyword_search``) fused with
Reciprocal Rank Fusion, led by the documents the question names (D48).
Stores without keyword support (``keyword_search`` returns ``[]``) reduce to
exact vector-only behaviour.
"""

import logging
import threading
from typing import Any, Dict, List, Optional

from docsgpt.core.settings import settings
from docsgpt.retriever.base import budget_text
from docsgpt.retriever.catalogue import catalogue_text
from docsgpt.retriever.classic_rag import ClassicRAG
from docsgpt.retriever.excerpts import excerpts_for_source, sent_check
from docsgpt.retriever.filters import POST_FILTER_MAX, POST_FILTER_WIDEN, FilterScope, hit_key, keep_hits
from docsgpt.retriever.labels import chunk_key, labels_from_metadata
from docsgpt.retriever.lexical_rank import CANDIDATES, rank_source, soft_cap
from docsgpt.utils import num_tokens_from_string
from docsgpt.vectorstore.vector_creator import VectorCreator

logger = logging.getLogger(__name__)

RRF_K = 60

#: The store capability the word-rarity ranking needs.
LEXICAL_INDEX = "lexical_index"

#: Kinds of the entries added after the selected chunks; the stages after retrieval pass them through.
EXCERPT, CATALOGUE = "excerpt", "catalogue"

# Sources already logged as searched without their word-rarity index, so a
# source waiting for the backfill is named once per process, not per search.
_UNINDEXED_LOGGED: set = set()
_UNINDEXED_LOCK = threading.Lock()


def _log_unindexed(source_id: str) -> None:
    """Say once per process that a source is searched without its word-rarity index."""
    with _UNINDEXED_LOCK:
        if source_id in _UNINDEXED_LOGGED:
            return
        _UNINDEXED_LOGGED.add(source_id)
    logger.info(
        "Hybrid search of source %s uses the plain keyword search: its word-rarity index is not complete yet "
        "(the index-lexical sweep or `docsgpt lexical-index --source` writes it)",
        source_id,
    )


def _doc_key(doc):
    """Stable identity for a hit so the same chunk fuses across both lists (``filters.hit_key``)."""
    return hit_key(doc)


def fuse_with_scores(vector_hits, keyword_hits, k=RRF_K):
    """Fuse two ranked hit lists by RRF, keeping each hit's fused score.

    Each list contributes ``1 / (k + rank)`` per document (rank 0-based);
    documents are returned as ``(doc, fused_score)`` ordered by score, highest
    first. A document present in only one list is ranked solely on that list's
    contribution, so an empty ``keyword_hits`` yields exactly the vector
    ordering.
    """
    scores = {}
    docs = {}
    for hits in (vector_hits, keyword_hits):
        for rank, doc in enumerate(hits):
            key = _doc_key(doc)
            scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank)
            if key not in docs:
                docs[key] = doc
    ordered = sorted(docs.keys(), key=lambda key: scores[key], reverse=True)
    return [(docs[key], scores[key]) for key in ordered]


class HybridRetriever(ClassicRAG):
    """ClassicRAG variant that fuses vector + keyword search with RRF (see the module docstring)."""

    def _source_candidates(
        self,
        docsearch: Any,
        plan: Dict[str, Any],
        query_vector: Optional[List[float]],
        pool: Dict[str, Any],
        capabilities: Any,
    ) -> Any:
        """Rank the source with its word-rarity index when it is complete, else as before.

        A document filter the store applies in its search narrows every list
        of the ranking; one applied after the search (a store without
        ``filtered_search``, a source with legacy chunks) ranks as before.
        What the ranking found is left in ``plan["lexical"]`` for the excerpts.
        """
        scope = pool.get("scope")
        if LEXICAL_INDEX in capabilities and (scope is None or scope.in_store):
            ranked = None
            try:
                ranked = rank_source(
                    docsearch,
                    plan["question"],
                    query_vector,
                    doc_ids=sorted(scope.doc_ids) if scope is not None else None,
                    k=max(CANDIDATES, plan["src_k"] * 2, plan.get("candidate_k") or 0),
                )
            except Exception:
                logger.warning("Word-rarity ranking of %s failed; ranking as before", plan["id"], exc_info=True)
            if ranked is not None:
                hits, report = ranked
                plan["lexical"] = report
                ordered = soft_cap(hits, plan["src_k"])
                return ordered if self.include_scores else [doc for doc, _ in ordered]
            _log_unindexed(plan["id"])
        return super()._source_candidates(docsearch, plan, query_vector, pool, capabilities)

    def _source_options(self, source_id: str) -> Any:
        """The source's retrieval config, for its excerpt and file-list options; the defaults when unknown."""
        from docsgpt.storage.db.source_config import RetrievalConfig

        config = self.source_retrievals.get(source_id) or self.per_source_retrieval.get(source_id)
        return config if config is not None else RetrievalConfig()

    def _extra_entries(
        self, plans: List[Dict[str, Any]], docs: List[Dict[str, Any]], token_room: int,
    ) -> List[Dict[str, Any]]:
        """Excerpt windows of the sources ranked with their index, then the file lists of list questions.

        Each entry is counted against ``token_room`` as a chunk is; an entry
        that doesn't fit is left out. Excerpts come first, in source order,
        each with its parent chunk's labels so a citation of it opens that
        chunk; the file lists follow (``kind: catalogue``), which the prompt
        shows without a citation number.
        """
        extras: List[Dict[str, Any]] = []
        room = token_room
        for plan in plans:
            report = plan.get("lexical")
            options = self._source_options(plan["id"])
            if report is None or not getattr(options, "excerpts", True):
                continue
            # A parent window sent whole (``parent_child``) holds its children, so containment decides. A chunk
            # only a rerank pool holds (``_base`` false) may still be dropped, so it doesn't count as sent.
            is_sent = sent_check(doc.get("text") for doc in [*docs, *extras] if doc.get("_base", True))
            try:
                store = VectorCreator.create_vectorstore(settings.VECTOR_STORE, plan["id"], settings.EMBEDDINGS_KEY)
                found = excerpts_for_source(store, report, plan["question"], is_sent)
            except Exception:
                logger.warning("Excerpt windows of %s failed; sending the chunks alone", plan["id"], exc_info=True)
                continue
            for excerpt in found:
                entry = self._entry(plan["id"], excerpt.chunk, excerpt.text, EXCERPT)
                cost = num_tokens_from_string(budget_text(entry["filename"], entry["text"], entry.get("source_name")))
                if cost >= room:
                    continue
                room -= cost
                extras.append(entry)
        # A search narrowed to some documents lists none outside them: no file list then.
        document_filter = getattr(self, "document_filter", None)
        narrowed = document_filter is not None and getattr(document_filter, "active", True)
        for plan in plans:
            options = self._source_options(plan["id"])
            if narrowed or not getattr(options, "catalogue", True):
                continue
            try:
                listing = catalogue_text(plan["id"], plan["question"], getattr(options, "name_pattern", None))
            except Exception:
                logger.warning("File list of %s failed; leaving it out", plan["id"], exc_info=True)
                continue
            if not listing:
                continue
            entry = {
                "text": listing,
                "title": "Files matching the question",
                "filename": "Files matching the question",
                "source": plan["id"],
                "source_id": plan["id"],
                "chunk_key": chunk_key(listing),
                "kind": CATALOGUE,
                **self._connector_labels.for_source(plan["id"], {}),
            }
            cost = num_tokens_from_string(budget_text(entry["filename"], listing, entry.get("source_name")))
            if cost >= room:
                continue
            room -= cost
            extras.append(entry)
        return extras

    def _entry(self, source_id: str, chunk: Dict[str, Any], text: str, kind: str) -> Dict[str, Any]:
        """A retrieved entry for ``text`` taken from ``chunk``: the chunk's labels, the window's text."""
        metadata = chunk.get("metadata") or {}
        labels = labels_from_metadata(metadata, chunk.get("text") or "", source_id)
        entry = {"text": text, **labels, **self._connector_labels.for_source(source_id, metadata), "kind": kind}
        if self.include_scores:
            entry["score"] = None
            entry["score_kind"] = "rrf"
        return entry

    def _score_kind(self, docsearch: Any) -> str:
        """RRF scores rank hits against each other, not against a similarity
        cutoff — they are not comparable to the store's cosine scores, so they
        carry their own label."""
        return "rrf"

    def _fetch_candidates(
        self,
        docsearch: Any,
        question: str,
        src_k: int,
        score_threshold: Optional[float],
        query_vector: Optional[List[float]] = None,
        candidate_k: Optional[int] = None,
        scope: Optional[FilterScope] = None,
    ) -> List[Any]:
        """Return RRF-fused vector+keyword hits for one vector store.

        Inherits the per-source resolution and budgeting from
        :meth:`ClassicRAG._get_data`; only candidate sourcing differs.
        RRF scores are not cosine similarities, so ``score_threshold`` is
        intentionally not applied to the fused list. ``query_vector`` is the
        retrieval's single query embedding — the keyword half never needs one.

        A rerank pool larger than the usual fetch (``candidate_k``) fetches
        more of both lists, but a longer list changes every fused score, so the
        usual fetch's fusion comes first, unchanged, and the extra hits follow.

        A document filter (``scope``, D28) narrows both halves in the store
        where it can; elsewhere each half is fetched wider and filtered after.
        """
        usual_k = min(max(src_k * 2, 20), 500)
        fetch_k = min(max(usual_k, candidate_k or 0), 500)
        vector_kwargs = {"k": fetch_k}
        if query_vector is not None:
            vector_kwargs["query_vector"] = query_vector
        post_filter = self._apply_scope(scope, vector_kwargs)
        vector_hits = docsearch.search(question, **vector_kwargs)
        usual_lists = None
        if scope is None:
            keyword_hits = docsearch.keyword_search(question, k=fetch_k)
        elif scope.in_store:
            keyword_hits = docsearch.keyword_search(question, k=fetch_k, doc_ids=scope.doc_ids)
        else:
            keyword_hits = docsearch.keyword_search(question, k=min(fetch_k * POST_FILTER_WIDEN, POST_FILTER_MAX))
            # The usual fetch filters its own wider fetch, so its lists are the
            # first usual_k * POST_FILTER_WIDEN raw hits filtered, not a cut of these.
            usual_wide = min(usual_k * POST_FILTER_WIDEN, POST_FILTER_MAX)
            usual_lists = (keep_hits(vector_hits[:usual_wide], scope), keep_hits(keyword_hits[:usual_wide], scope))
            vector_hits = keep_hits(vector_hits, scope) if post_filter else vector_hits
            keyword_hits = keep_hits(keyword_hits, scope)
        fused = fuse_with_scores(vector_hits, keyword_hits)
        if fetch_k > usual_k:
            usual = fuse_with_scores(*(usual_lists or (vector_hits[:usual_k], keyword_hits[:usual_k])))
            seen = {_doc_key(doc) for doc, _ in usual}
            fused = usual + [(doc, score) for doc, score in fused if _doc_key(doc) not in seen]
        if self.include_scores:
            return fused
        return [doc for doc, _ in fused]

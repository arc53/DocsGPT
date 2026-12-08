"""Hybrid retriever fusing vector and keyword search via RRF.

Subclasses :class:`ClassicRAG` so the Dispatcher builds it with identical
ctor kwargs and it inherits rephrase + token-budgeting. Only the per-source
fetch is overridden: for each vector store it pulls vector hits and keyword
hits, then fuses them with Reciprocal Rank Fusion. Stores without keyword
support (``keyword_search`` returns ``[]``) reduce to exact vector-only
behaviour.
"""

from typing import Any, List, Optional

from docsgpt.retriever.classic_rag import ClassicRAG
from docsgpt.retriever.filters import POST_FILTER_MAX, POST_FILTER_WIDEN, FilterScope, keep_hits

RRF_K = 60


def _doc_key(doc):
    """Stable identity for a hit so the same chunk fuses across both lists."""
    if hasattr(doc, "page_content") and hasattr(doc, "metadata"):
        content = doc.page_content
        metadata = doc.metadata or {}
    else:
        content = doc.get("text", doc.get("page_content", ""))
        metadata = doc.get("metadata") or {}
    source = metadata.get("source", "")
    return (source, content)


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
    """ClassicRAG variant that fuses vector + keyword search with RRF."""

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

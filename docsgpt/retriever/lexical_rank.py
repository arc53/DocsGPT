"""The hybrid retriever's ranking with the word-rarity index (``lexical_index`` stores).

Dense search finds passages about a topic but not ones that name an exact
code, and a code is often only in a file name. The plain keyword search
(``keyword_search``) needs every word of the question in one chunk and ranks
without word rarity, so "satatya" and "test" outweigh "ik10". This ranking
uses the index of ``docsgpt.vectorstore.lexical`` instead, which holds each
chunk's text and its document's names:

1. **Query terms** (:func:`analyse_query`): the question's terms, each with
   its document frequency in the source and its IDF. Rows are picked by an
   OR of the rarest terms, while their frequencies add up to at most
   :data:`SELECT_DF_BUDGET`; a term in more than :data:`COMMON_SHARE` of the
   source still scores but never picks a row.
2. **Keyword ranking** (B): the best :data:`CANDIDATES` chunks by BM25.
3. **Documents, then passages** (TS): the documents are ranked by their best
   chunk and the first :data:`STAGE_DOCUMENTS` kept. A query term found in the
   names of most of them names the documents (an entity term, such as the
   product code); the rest say what is asked about them (topic terms). Inside
   those documents, chunks are ranked by the topic terms, by the vector and by
   their document's rank.
4. **Fusion**: TS, dense (D) and B by reciprocal rank,
   ``rrf(TS, rrf(D, B))``.
5. **Soft per-document cap** (:func:`soft_cap`): at most
   :func:`per_document_cap` chunks of one document lead the list, the rest
   follow in rank order, so a few documents can't take every slot.

A source whose index is not complete yet ranks as before (the retriever falls
back); see ``HybridRetriever``.

With a store that has a second, helper pool (``try_sibling``), reads that
don't depend on each other run side by side: the dense search beside the
keyword ranking, the second stage's vector ranking beside its keyword
ranking, and, once the documents are ranked, the excerpt read
(``retrieval.excerpts``). A read that finds no helper connection free runs
on the calling thread, after the others.
"""

from __future__ import annotations

import contextvars
import logging
import math
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from docsgpt.vectorstore.lexical import (
    LexicalStatus,
    chunk_names,
    document_key,
    is_identifier,
    name_tokens,
    query_terms,
)

logger = logging.getLogger(__name__)

#: Reciprocal rank fusion's constant.
RRF_K = 60

#: Chunks each ranked list holds.
CANDIDATES = 80

#: Documents the second stage ranks inside, and most chunks it reads.
STAGE_DOCUMENTS = 8
STAGE_CHUNKS = 2000

#: The rarest terms pick rows while their frequencies add up to at most this.
SELECT_DF_BUDGET = 5000

#: A term in more than this share of the source's chunks scores but picks no row,
#: unless it is in at most ``RARE_DF`` chunks: in a small source one occurrence is
#: already a large share, and a code in one file name must still pick its rows.
COMMON_SHARE = 0.25
RARE_DF = 5

#: The rank a chunk missing from one of the second stage's lists counts as.
MISSING_RANK = 500

#: Most question terms ranked with.
MAX_QUERY_TERMS = 24

#: The second stage's weights: topic-term rank, dense rank and document rank (scaled by 10).
TOPIC_WEIGHT, DENSE_WEIGHT, DOCUMENT_RANK_SCALE = 2.0, 1.0, 10

Hit = Tuple[Any, float]


@dataclass
class QueryAnalysis:
    """The question's terms as the source's index sees them.

    Attributes:
        terms: The question's terms the source holds, in question order.
        df: How many chunks hold each term (0 for one it lacks).
        idf: Each held term's IDF.
        selective: The terms that pick rows, rarest first.
        identifiers: The question's code-like terms (``lexical.is_identifier``), held or not.
        chunks: The source's chunk count.
    """

    terms: List[str]
    df: Dict[str, int]
    idf: Dict[str, float]
    selective: List[str]
    identifiers: List[str]
    chunks: int


@dataclass
class LexicalReport:
    """What the ranking of one source found, for the excerpt windows that follow it.

    Attributes:
        analysis: The query terms.
        documents: The documents the second stage ranked inside, best first (``document_key``).
        entity_terms: Terms found in the names of most of those documents.
        topic_terms: The other terms.
        stage_scores: Second-stage score by chunk row id.
        ranked_documents: The documents of the fused ranking, in order.
        avg_length: The source's mean index row length.
        doc_ids: The document filter the ranking ran under, if any.
        excerpt_prefetch: The excerpt read started beside the rest of the
            retrieval (a :class:`Beside`), if any; the excerpts take it.
    """

    analysis: QueryAnalysis
    documents: List[str] = field(default_factory=list)
    entity_terms: List[str] = field(default_factory=list)
    topic_terms: List[str] = field(default_factory=list)
    stage_scores: Dict[str, float] = field(default_factory=dict)
    ranked_documents: List[str] = field(default_factory=list)
    avg_length: float = 0.0
    doc_ids: Optional[List[str]] = None
    excerpt_prefetch: Any = field(default=None, repr=False, compare=False)


class Beside:
    """One store read running on a helper connection beside the calling thread's own reads.

    Started with :meth:`start` on a store that has ``try_sibling``. The read
    holds its own connection, taken from the helper pool before it is queued,
    on a thread pool as large as that pool, so it never waits for a thread or
    for a connection. :meth:`close` waits for it and hands the connection back.
    """

    def __init__(self, sibling: Any, future: Any) -> None:
        """Hold the running read (``future``) and the store whose connection it uses (``sibling``)."""
        self._sibling = sibling
        self._future = future

    @classmethod
    def start(cls, store: Any, read: Callable[[Any], Any]) -> Optional["Beside"]:
        """Run ``read(sibling)`` beside the caller, or None when no helper connection is free.

        Args:
            store: The source's store.
            read: The read, given a store of the same source with a connection of its own.

        Returns:
            Beside | None: The running read; None when the store has no helper pool or none is free.
        """
        try_sibling = getattr(store, "try_sibling", None)
        if not callable(try_sibling):
            return None
        sibling = try_sibling()
        if sibling is None:
            return None
        try:
            from docsgpt import tracing

            context = contextvars.copy_context()
            future = sibling.helper_executor().submit(context.run, tracing.wrap(read), sibling)
        except Exception:
            logger.debug("could not start a read beside the search", exc_info=True)
            sibling.close()
            return None
        return cls(sibling, future)

    def result_or(self, fallback: Callable[[], Any]) -> Any:
        """The read's result; when it failed, ``fallback()`` run on the calling thread instead."""
        try:
            return self._future.result()
        except Exception:
            logger.debug("a read beside the search failed; running it again in line", exc_info=True)
            return fallback()

    def close(self) -> None:
        """Wait for the read, then hand its connection back. Safe to call more than once."""
        sibling, self._sibling = self._sibling, None
        if sibling is None:
            return
        try:
            self._future.exception()
        finally:
            sibling.close()


def idf(chunks: int, df: int) -> float:
    """BM25's IDF: ``ln(1 + (N - df + 0.5) / (df + 0.5))``, never negative."""
    return math.log(1.0 + (max(chunks - df, 0) + 0.5) / (df + 0.5))


def analyse_query(
    question: str, status: LexicalStatus, frequencies: Callable[[Sequence[str], int], Dict[str, int]],
) -> QueryAnalysis:
    """The question's terms with their frequencies, IDFs and the terms that pick rows.

    Args:
        question: The query the source is searched with.
        status: The source's index status.
        frequencies: ``(terms, chunks) -> {term: df}`` (the store's ``lexical_df``).

    Returns:
        QueryAnalysis: The analysis; no ``selective`` term means the keyword side finds nothing.
    """
    asked = query_terms(question)[:MAX_QUERY_TERMS]
    identifiers = [term for term in asked if is_identifier(term)]
    df = frequencies(asked, status.chunks) if asked else {}
    held = [term for term in asked if df.get(term, 0) > 0]
    weights = {term: idf(status.chunks, df[term]) for term in held}
    selective: List[str] = []
    budget = 0
    for term in sorted(held, key=lambda term: (df[term], held.index(term))):
        if df[term] > max(COMMON_SHARE * status.chunks, RARE_DF) or budget + df[term] > SELECT_DF_BUDGET:
            break
        selective.append(term)
        budget += df[term]
    return QueryAnalysis(held, {term: df.get(term, 0) for term in asked}, weights, selective, identifiers,
                         status.chunks)


def hit_id(hit: Any) -> str:
    """A ranked hit's chunk identity: the store's row id when it has one, else its key and text."""
    doc = hit[0] if isinstance(hit, tuple) else hit
    row_id = getattr(doc, "doc_id", None)
    if row_id:
        return str(row_id)
    metadata = getattr(doc, "metadata", None) or {}
    return f"{metadata.get('source', '')}\x00{getattr(doc, 'page_content', '')}"


def hit_document(hit: Any) -> str:
    """The document a ranked hit belongs to (``lexical.document_key``)."""
    doc = hit[0] if isinstance(hit, tuple) else hit
    return document_key(getattr(doc, "metadata", None) or {})


def rrf(*lists: Sequence[Hit], k: int = RRF_K) -> List[Hit]:
    """Fuse ranked ``(doc, score)`` lists by reciprocal rank; each hit keeps its first doc and gets the fused score.

    Args:
        *lists: Ranked lists, best first.
        k: The fusion constant.

    Returns:
        list: ``(doc, fused score)``, best first; ties keep first-seen order.
    """
    scores: Dict[str, float] = {}
    docs: Dict[str, Any] = {}
    for ranked in lists:
        for rank, hit in enumerate(ranked):
            key = hit_id(hit)
            scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank)
            docs.setdefault(key, hit[0] if isinstance(hit, tuple) else hit)
    ordered = sorted(scores, key=lambda key: -scores[key])
    return [(docs[key], scores[key]) for key in ordered]


def per_document_cap(src_k: int) -> int:
    """How many chunks of one document may lead a list of ``src_k``: half, between 2 and 4."""
    return min(4, max(2, math.ceil(src_k / 2)))


def soft_cap(hits: Sequence[Hit], src_k: int) -> List[Hit]:
    """``hits`` with at most :func:`per_document_cap` chunks per document among the first ``src_k``.

    The hits a cap holds back follow in rank order, so a source with fewer
    documents than slots still fills them.

    Args:
        hits: Ranked ``(doc, score)`` hits.
        src_k: The source's top k.

    Returns:
        list: The same hits, reordered.
    """
    cap = per_document_cap(src_k)
    counts: Dict[str, int] = {}
    lead: List[Hit] = []
    rest: List[Hit] = []
    for hit in hits:
        key = hit_document(hit)
        if len(lead) < src_k and (not key or counts.get(key, 0) < cap):
            lead.append(hit)
            if key:
                counts[key] = counts.get(key, 0) + 1
        else:
            rest.append(hit)
    return lead + rest


def _entity_terms(analysis: QueryAnalysis, documents: List[str], names: Dict[str, set]) -> List[str]:
    """The query terms found in the names of at least half (and at least two) of the documents."""
    if not documents:
        return []
    needed = max(2, math.ceil(len(documents) / 2))
    return [
        term for term in analysis.terms
        if sum(1 for key in documents if term in names.get(key, ())) >= needed
    ]


def _query_vector(store: Any, question: str, query_vector: Optional[List[float]]) -> Optional[List[float]]:
    """The query's embedding: the one the retrieval shares, else the store's own."""
    if query_vector is not None:
        return query_vector
    embedding = getattr(store, "_embedding", None)
    return embedding.embed_query(question) if embedding is not None else None


def _second_stage(
    store: Any,
    analysis: QueryAnalysis,
    report: LexicalReport,
    vector: Optional[List[float]],
    doc_ids: Optional[Sequence[str]],
    k: int,
    lean: bool = False,
) -> List[Hit]:
    """The chunks of the stage's documents ranked by topic terms, the vector and their document's rank.

    The vector ranking runs beside the topic-term ranking when a helper
    connection is free. With ``lean`` both return row ids and document keys only.
    """
    weights = {term: analysis.idf[term] for term in report.topic_terms}
    extra: Dict[str, Any] = {"lean": True} if lean else {}

    def nearest_of(reader: Any) -> List[Hit]:
        return reader.lexical_dense(vector, k, report.documents, doc_ids=doc_ids, **extra)

    beside = Beside.start(store, nearest_of) if vector is not None and weights else None
    try:
        topical = (
            store.lexical_rank(weights, list(weights), STAGE_CHUNKS, report.avg_length, doc_keys=report.documents,
                               doc_ids=doc_ids, **({"lean": "key"} if lean else {}))
            if weights else []
        )
        if beside is not None:
            nearest = beside.result_or(lambda: nearest_of(store))
        else:
            nearest = nearest_of(store) if vector is not None else []
    finally:
        if beside is not None:
            beside.close()
    trank = {hit_id(hit): rank for rank, hit in enumerate(topical)}
    drank = {hit_id(hit): rank for rank, hit in enumerate(nearest)}
    docrank = {key: rank for rank, key in enumerate(report.documents)}
    members: Dict[str, Any] = {}
    for hit in [*topical, *nearest]:
        members.setdefault(hit_id(hit), hit[0])
    scored = []
    for key, doc in members.items():
        document = hit_document(doc)
        if document not in docrank:
            continue
        score = (
            TOPIC_WEIGHT / (RRF_K + trank.get(key, MISSING_RANK))
            + DENSE_WEIGHT / (RRF_K + drank.get(key, MISSING_RANK))
            + 1.0 / (RRF_K + DOCUMENT_RANK_SCALE * docrank[document])
        )
        scored.append((doc, score))
        report.stage_scores[key] = score
    scored.sort(key=lambda pair: -pair[1])
    return scored[:k]


def _dense_kwargs(
    k: int, vector: Optional[List[float]], doc_ids: Optional[Sequence[str]], lean: bool,
) -> Dict[str, Any]:
    """The keyword arguments of the dense search (``search_with_scores``)."""
    search_kwargs: Dict[str, Any] = {"k": k}
    if vector is not None:
        search_kwargs["query_vector"] = vector
    if doc_ids is not None:
        search_kwargs["doc_ids"] = list(doc_ids)
    if lean:
        search_kwargs["lean"] = True
    return search_kwargs


def rank_source(
    store: Any,
    question: str,
    query_vector: Optional[List[float]] = None,
    *,
    doc_ids: Optional[Sequence[str]] = None,
    k: int = CANDIDATES,
    lean: bool = False,
    prefetch_excerpts: bool = False,
) -> Optional[Tuple[List[Hit], LexicalReport]]:
    """Rank one source's chunks for ``question`` with its word-rarity index (see the module docstring).

    Args:
        store: The source's store; it declares ``lexical_index``.
        question: The query the source is searched with.
        query_vector: The retrieval's shared query embedding, if any.
        doc_ids: Search only these catalog documents (a document filter the store applies).
        k: How many chunks each list holds (at least :data:`CANDIDATES`).
        lean: Rank with hits that carry no text (``LeanDocument``), on a store
            that reads them in full afterwards (``chunks_by_ids``); the caller
            then reads the hits it keeps. Without it every hit is read in full.
        prefetch_excerpts: Start the excerpt read (``excerpts.excerpt_candidate_chunks``)
            once the documents are ranked, beside whatever the caller does next;
            it is left in ``report.excerpt_prefetch``, which the caller closes.

    Returns:
        tuple | None: ``(hits, report)``, hits as ``(doc, fused score)`` best
        first and not yet capped (:func:`soft_cap`); None when the source's
        index is not complete, so the caller ranks as it did before.
    """
    status = store.lexical_status()
    if not status.ready:
        return None
    lean = lean and callable(getattr(store, "chunks_by_ids", None))
    k = max(int(k), CANDIDATES)
    vector = _query_vector(store, question, query_vector)

    def dense_of(reader: Any) -> List[Hit]:
        return list(reader.search_with_scores(question, **_dense_kwargs(k, vector, doc_ids, lean)))

    # The dense search needs only the vector: it runs beside the whole keyword side.
    dense_search = Beside.start(store, dense_of)
    try:
        analysis = analyse_query(question, status, store.lexical_df)
        report = LexicalReport(
            analysis=analysis, avg_length=status.avg_length, doc_ids=list(doc_ids) if doc_ids is not None else None,
        )
        keyword: List[Hit] = []
        if analysis.selective:
            keyword = store.lexical_rank(analysis.idf, analysis.selective, k, status.avg_length, doc_ids=doc_ids,
                                         **({"lean": "meta"} if lean else {}))

        # Stage 1: documents by their best chunk; the names of each decide its entity terms.
        names: Dict[str, set] = {}
        for doc, _ in keyword:
            key = hit_document(doc)
            if key and key not in names:
                names[key] = set(name_tokens(*chunk_names(getattr(doc, "metadata", None) or {})))
                if len(names) == STAGE_DOCUMENTS:
                    break
        report.documents = list(names)
        report.entity_terms = _entity_terms(analysis, report.documents, names)
        report.topic_terms = [term for term in analysis.terms if term not in report.entity_terms]
        staged = _second_stage(store, analysis, report, vector, doc_ids, k, lean) if report.documents else []
        dense = dense_search.result_or(lambda: dense_of(store)) if dense_search is not None else dense_of(store)
    finally:
        if dense_search is not None:
            dense_search.close()
    hits = rrf(staged, rrf(dense, keyword))
    report.ranked_documents = list(dict.fromkeys(key for key in (hit_document(hit) for hit in hits) if key))
    if prefetch_excerpts and report.ranked_documents:
        from docsgpt.retriever.excerpts import excerpt_candidate_chunks

        report.excerpt_prefetch = Beside.start(store, lambda reader: excerpt_candidate_chunks(reader, report))
    logger.debug(
        "lexical ranking: %d terms (%d selective), %d keyword, %d staged, %d dense hits",
        len(analysis.terms), len(analysis.selective), len(keyword), len(staged), len(dense),
    )
    return hits, report

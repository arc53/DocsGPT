"""Automatic name lookup (D48): a question that names a document by its code searches that document too.

A product code is often only in a manual's title, file name or folder, never
in its text, so a plain search for "How do I set up X1241241?" cannot find the
manual. Before a source is searched with no document filter, the retriever
reads the code-like terms of the question (:func:`code_terms`), asks the
source's catalog which documents carry one of them as a whole code
(:func:`named_documents`), searches those documents too and puts their best
passages first (:func:`lead_with_name_hits`). :func:`search_named_documents`
runs the lookup for one source, for the retrievers and the search API alike.

A term is code-like when it has a digit and at least ``MIN_TERM_LENGTH``
characters, so a year or a voltage is one too; the whole-code check and the
``MAX_TERM_DOCUMENTS`` limit keep such a term from picking anything in a source
where it names many documents or none.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Callable, Dict, FrozenSet, List, Sequence, Tuple

from docsgpt.core.settings import settings
from docsgpt.retriever.filters import NAME_SEPARATORS, hit_key, name_candidates, normalize_name

logger = logging.getLogger(__name__)

#: Shortest term read as a code, after its separators are removed.
MIN_TERM_LENGTH = 3

#: Most distinct terms read from a question.
MAX_LOOKUP_TERMS = 5

#: Most documents read per term; a term found in more names is too common to pick a document and is dropped.
TERM_CANDIDATES = 50

#: Most documents a term may name as a whole code; one that names more picks none.
MAX_TERM_DOCUMENTS = 5

_DROP_SEPARATORS = str.maketrans("", "", NAME_SEPARATORS)

#: A run of letters and digits (``\w`` without ``_``).
_RUN = re.compile(r"[^\W_]+")


def _strip_punctuation(word: str) -> str:
    """``word`` without the characters that are neither a letter nor a digit at its two ends."""
    start, end = 0, len(word)
    while start < end and not word[start].isalnum():
        start += 1
    while end > start and not word[end - 1].isalnum():
        end -= 1
    return word[start:end]


def code_terms(*texts: Any) -> Tuple[str, ...]:
    """The code-like terms of ``texts``, with the name separators removed and the case kept.

    Each text is split on whitespace; a word loses its punctuation at both ends
    and the name separators (``filters.NAME_SEPARATORS``) inside, and is kept
    when it has a digit and at least ``MIN_TERM_LENGTH`` characters. The case
    is kept for the catalog's match (``filters.name_clause``), which also
    lowers a term as the database does; two terms that differ only in case
    are one term, as first written.

    Args:
        *texts: The query a source is searched with, then the question as asked.
            Anything but a string is skipped.

    Returns:
        tuple: The first ``MAX_LOOKUP_TERMS`` distinct terms, in order; empty
        when no word looks like a code.
    """
    terms: Dict[str, str] = {}
    for text in texts:
        if not isinstance(text, str):
            continue
        for word in text.split():
            term = _strip_punctuation(word).translate(_DROP_SEPARATORS)
            if len(term) >= MIN_TERM_LENGTH and any(char.isdigit() for char in term):
                terms.setdefault(normalize_name(term), term)
                if len(terms) == MAX_LOOKUP_TERMS:
                    return tuple(terms.values())
    return tuple(terms.values())


def is_whole_code(term: str, *fields: Any) -> bool:
    """Whether ``term`` is a whole code in one of ``fields``.

    A field is split into runs of letters and digits; the term matches when it
    equals one run, or several runs in a row joined together. So ``x1241241``
    is a whole code in ``X1241241.pdf``, ``X1241241 Manual`` and ``X-1241241``,
    and not in ``X12412410`` or ``X1241241v2``.

    Args:
        term: A term of :func:`code_terms`, in any case.
        *fields: A document's names (title, file name, path); ``None`` is empty.

    Returns:
        bool: True when one field holds the term as a whole code.
    """
    if not term:
        return False
    term = term.lower()
    for field in fields:
        runs = _RUN.findall(field.lower()) if isinstance(field, str) else []
        for start in range(len(runs)):
            joined = ""
            for run in runs[start:]:
                joined += run
                if not term.startswith(joined):
                    break
                if joined == term:
                    return True
    return False


def named_documents(source_id: str, terms: Sequence[str]) -> FrozenSet[str]:
    """The source's documents named by one of ``terms`` as a whole code, from its catalog.

    One catalog query reads up to ``TERM_CANDIDATES + 1`` documents per term
    whose names contain it; a term with more than ``TERM_CANDIDATES`` is too
    common and dropped. The rest are kept when :func:`is_whole_code`, and a
    term left naming more than ``MAX_TERM_DOCUMENTS`` documents is dropped too.

    Args:
        source_id: The source.
        terms: Terms of :func:`code_terms`.

    Returns:
        frozenset: The documents' ids; empty when no term names a document, and
        when the source's catalog may not cover every chunk or the lookup
        failed (logged by :func:`~docsgpt.retriever.filters.name_candidates`).
    """
    if not terms:
        return frozenset()
    found = name_candidates(source_id, terms, TERM_CANDIDATES + 1)
    named: set = set()
    for term, rows in (found or {}).items():
        if len(rows) > TERM_CANDIDATES:
            continue
        ids = {row.id for row in rows if is_whole_code(term, row.title, row.filename, row.path)}
        if len(ids) <= MAX_TERM_DOCUMENTS:
            named |= ids
    return frozenset(named)


def search_named_documents(
    source_id: str, texts: Sequence[Any], fetch: Callable[[FrozenSet[str]], Sequence[Any]],
) -> List[Any]:
    """The hits of the documents of ``source_id`` that ``texts`` name by a code: the lookup for one source search.

    Runs when ``RETRIEVAL_NAME_LOOKUP_ENABLED`` is on and ``texts`` hold a
    code-like term; the caller has checked that the search has no document
    filter and that the store filters in its search (``filters.FILTERED_SEARCH``).
    Only ``source_id``'s catalog is read and ``fetch`` searches only that
    source, so the lookup never reaches a document outside a source the
    caller already searches. Text without a code-like term reads no catalog.
    Any failure is logged and gives no hits, so the search is what it would
    have been without the lookup.

    Args:
        source_id: The source searched.
        texts: What the terms are read from (:func:`code_terms`).
        fetch: Searches the source's store for passages of the given
            documents only, best first.

    Returns:
        list: The named documents' hits, best first, as ``fetch`` returns
        them; empty when the lookup does not apply or names nothing.
    """
    if not settings.RETRIEVAL_NAME_LOOKUP_ENABLED:
        return []
    terms = code_terms(*texts)
    if not terms:
        return []
    try:
        ids = named_documents(source_id, terms)
        if not ids:
            return []
        hits = fetch(ids)
    except Exception:
        logger.warning("Name lookup failed for %s; searching without it", source_id, exc_info=True)
        return []
    logger.info("Name lookup for %s: %d documents named, %d hits", source_id, len(ids), len(hits))
    return list(hits)


def name_hit_share(src_k: int) -> int:
    """How many name hits may lead a source's results of ``src_k``: half, at least one."""
    return max(1, src_k // 2)


def lead_with_name_hits(name_hits: Sequence[Any], hits: Sequence[Any], src_k: int) -> Tuple[Sequence[Any], int]:
    """The name hits first, at most :func:`name_hit_share` of them, then the usual hits that are not among them.

    Args:
        name_hits: The search of the named documents, best first.
        hits: The source's usual search, best first.
        src_k: The source's top k.

    Returns:
        tuple: ``(hits, lead)``: the combined list and how many name hits lead
        it. ``hits`` itself, unchanged, when there is no name hit.
    """
    if not name_hits:
        return hits, 0
    lead = list(name_hits[: name_hit_share(src_k)])
    seen = {hit_key(hit) for hit in lead}
    return lead + [hit for hit in hits if hit_key(hit) not in seen], len(lead)

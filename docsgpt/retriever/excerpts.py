"""Excerpt windows: the few lines of a long report that hold the item a question asks about.

A long test report is chunked into passages of ~1,000 tokens; a question
about one clause, table row or component often matches the report as a whole
but not the one chunk that holds the row, so the right document is found and
the answer still misses. After the hybrid retriever has ranked a source with
its word-rarity index (``docsgpt.retriever.lexical_rank``), this module reads
the top documents again in small windows and adds the best few:

1. **Documents**: the first :data:`CANDIDATE_FILES` of the ranking; when the
   question names a code, those whose names (else text) hold it; then the
   first :data:`EXCERPT_FILES`.
2. **Text**: each document's chunks in document order (their ``ordinal`` and
   character range, so the small children of ``parent_child`` chunking join
   back into the text they were cut from), a long one's limited to its best
   chunks of the ranking and their neighbours.
3. **Windows** of about :data:`WINDOW_CHARS` characters on line boundaries,
   overlapping by half.
4. **Terms**: the question's words, without codes, the documents' own name
   words, words with digits and framing words ("details", "result").
5. **Rank**: BM25 with the word rarity of these windows, so a page header that
   every window repeats weighs nothing, plus a prior for a document whose name
   holds the question's words, minus a little per document rank.
6. Windows that hold none of those words, overlap a better excerpt, or come
   only from chunks already sent are dropped; the best :data:`MAX_EXCERPTS` are returned with a
   few lines of context.

Everything is computed in process from the chunks; there is no index of its own.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from docsgpt.vectorstore.lexical import chunk_names, document_key, is_identifier, name_tokens, query_terms, tokenize

#: Size and step of a window, in characters.
WINDOW_CHARS = 600
WINDOW_STEP = 300

#: Lines of context shown before and after a window, and the longest line shown. A line cut with no break
#: between words in reach is cut twice over this many characters, so a word at the cut is whole in one piece.
CONTEXT_BEFORE, CONTEXT_AFTER = 4, 8
LINE_MAX_CHARS = 1200
HARD_CUT_OVERLAP = 64

#: Documents of the ranking looked at, and read.
CANDIDATE_FILES = 8
EXCERPT_FILES = 4

#: Excerpts returned per source.
MAX_EXCERPTS = 4

#: A document of more characters is read only around its best chunks of the ranking, up to the
#: second number of characters. In characters, not chunks: a source chunked ``parent_child`` has
#: children of a few hundred characters, another one chunks of a few thousand.
LONG_DOCUMENT_CHARS = 300_000
LONG_DOCUMENT_KEEP_CHARS = 150_000

#: Weight of a document whose name holds the question's words, and the cost of each rank down.
FILE_PRIOR_WEIGHT = 4.0
FILE_RANK_PENALTY = 0.1

#: BM25's saturation and length normalisation for windows.
K1, B = 1.2, 0.75

#: Words that frame a question rather than name what it is about.
FRAMING_WORDS = frozenset(
    """
    detail details available information info perform performed performing done result results mention mentioned
    given show tell explain describe value values status used use using carried carry find found document documents
    report reports file files say says said state states stated
    """.split()
)


@dataclass
class Excerpt:
    """One window, ready to send.

    Attributes:
        text: The window with its context lines.
        chunk: The chunk its first line comes from, whose labels it takes.
        document: Its document's key.
        score: Its rank score.
    """

    text: str
    chunk: Dict[str, Any]
    document: str
    score: float


@dataclass
class _Window:
    document: str
    rank: int
    start: int
    end: int
    terms: List[str] = field(default_factory=list)


def _location(chunk: Dict[str, Any]) -> Tuple[int, int, int, int]:
    """A sort key putting a document's chunks in document order: by ordinal and offset, else by row id."""
    metadata = chunk.get("metadata") or {}
    ordinal, start = metadata.get("ordinal"), metadata.get("char_start")
    try:
        row_id = int(chunk.get("doc_id") or 0)
    except (TypeError, ValueError):
        row_id = 0
    placed = isinstance(ordinal, int) and not isinstance(ordinal, bool)
    offset = start if isinstance(start, int) and not isinstance(start, bool) else 0
    return (0 if placed else 1, ordinal if placed else 0, offset, row_id)


def _span(chunk: Dict[str, Any]) -> Optional[Tuple[int, int]]:
    """The chunk's ``(char_start, char_end)`` when it is its own text's range in the document."""
    metadata = chunk.get("metadata") or {}
    start, end = metadata.get("char_start"), metadata.get("char_end")
    text = chunk.get("text") or ""
    if all(isinstance(n, int) and not isinstance(n, bool) for n in (start, end)) and end - start == len(text):
        return start, end
    return None


def document_lines(
    chunks: Sequence[Dict[str, Any]], line_max: Optional[int] = LINE_MAX_CHARS,
) -> List[Tuple[str, int]]:
    """A document's non-blank lines in document order, each with the index of the chunk its line starts in.

    Chunks are laid in order (``ordinal`` and ``char_start``, else row id). A
    chunk whose character range starts where the one before ends continues
    its text, so a line that chunking cut in two (``parent_child`` children
    are cut at token counts, not line breaks) is one line again; where one
    overlaps the end of the one before (a chunk overlap), the repeated start
    is skipped. Any other chunk starts on a line of its own.

    Args:
        chunks: The document's ``{"doc_id", "text", "metadata"}`` rows, in that order.
        line_max: Longest line; a longer one is split into pieces of at most
            this many characters, none of its text lost. None keeps lines whole.

    Returns:
        list: ``(line, chunk index)``.
    """
    return [(line, owner) for line, owner, _ in _document_lines(chunks, line_max)]


def _document_lines(
    chunks: Sequence[Dict[str, Any]], line_max: Optional[int] = LINE_MAX_CHARS,
) -> List[Tuple[str, int, Tuple[int, ...]]]:
    """:func:`document_lines` with, for each line, every chunk its text comes from."""
    text = ""
    starts: List[int] = []
    reached: Optional[int] = None
    for chunk in chunks:
        piece = chunk.get("text") or ""
        span = _span(chunk)
        continues = span is not None and reached is not None and span[0] <= reached < span[1]
        if continues:
            piece = piece[reached - span[0]:]
        elif text:
            text += "\n"
        reached = span[1] if span is not None else None
        starts.append(len(text))
        text += piece
    lines: List[Tuple[str, int, Tuple[int, ...]]] = []
    position = 0
    for raw in text.split("\n"):
        line = raw.strip()
        begin = position + len(raw) - len(raw.lstrip())
        offset = 0
        while offset < len(line):
            # A line past ``line_max`` is split between words where it can be, so nothing of it is dropped;
            # with no break in reach, the next piece starts a little before the cut, so no word is lost.
            cut = len(line) if not line_max or len(line) - offset <= line_max else offset + line_max
            following = cut
            if cut < len(line):
                gap = max((line.rfind(char, offset + line_max // 2, cut) for char in " ,;|\t"), default=-1)
                if gap > offset:
                    cut = following = gap + 1
                else:
                    following = max(offset + 1, cut - HARD_CUT_OVERLAP)
            piece = line[offset:cut].strip()
            first = max(bisect_right(starts, begin + offset) - 1, 0)
            last = max(bisect_right(starts, begin + cut - 1) - 1, first)
            if piece:
                lines.append((piece, first, tuple(range(first, last + 1))))
            offset = following
        position += len(raw) + 1
    return lines


def windows(
    lines: Sequence[Tuple[str, int]], size: int = WINDOW_CHARS, step: int = WINDOW_STEP,
) -> List[Tuple[int, int]]:
    """Line ranges of about ``size`` characters, each starting about ``step`` characters after the last.

    Args:
        lines: A document's lines (:func:`document_lines`).
        size: Characters per window.
        step: Characters between window starts.

    Returns:
        list: ``(start, end)`` line ranges, end exclusive.
    """
    out: List[Tuple[int, int]] = []
    start = 0
    while start < len(lines):
        length, end = 0, start
        while end < len(lines) and length < size:
            length += len(lines[end][0]) + 1
            end += 1
        out.append((start, end))
        if end >= len(lines):
            break
        moved, nxt = 0, start
        while nxt < end - 1 and moved < step:
            moved += len(lines[nxt][0]) + 1
            nxt += 1
        start = max(nxt, start + 1)
    return out


def topic_terms(question: str, name_terms: Iterable[str], keep_codes: bool = False) -> List[str]:
    """The question's words that say what is asked: no codes, no names of the documents, no digits, no framing.

    Args:
        question: The query.
        name_terms: The chosen documents' name terms.
        keep_codes: Keep codes and words with digits (a component or part
            number asked for inside a document already chosen); the
            document's own names still go.

    Returns:
        list: The terms, in question order.
    """
    names = set(name_terms)
    asked = query_terms(question)
    if keep_codes:
        return [term for term in asked if term not in names and term not in FRAMING_WORDS]
    # A code's parts (``ik`` and ``10`` of ``IK10``) name it, not the topic.
    code_parts = set(tokenize(" ".join(term for term in asked if is_identifier(term))))
    return [
        term for term in asked
        if term not in names and term not in code_parts and term not in FRAMING_WORDS
        and not any(char.isdigit() for char in term)
    ]


def _document_names(chunks: Sequence[Dict[str, Any]]) -> Set[str]:
    """The name terms of a document, read from its first chunk."""
    if not chunks:
        return set()
    return set(name_tokens(*chunk_names(chunks[0].get("metadata") or {})))


def choose_documents(
    ranked: Sequence[str], chunks_by_document: Dict[str, List[Dict[str, Any]]], identifiers: Sequence[str],
) -> List[str]:
    """The documents to read: of the first :data:`CANDIDATE_FILES` ranked, those naming the question's codes.

    A document names a code by its names, else by its text. Without a code in
    the question, or with none of them naming it, the ranking's order stands.

    Args:
        ranked: Document keys in ranking order.
        chunks_by_document: The candidates' chunks.
        identifiers: The question's codes.

    Returns:
        list: At most :data:`EXCERPT_FILES` document keys.
    """
    candidates = [key for key in ranked[:CANDIDATE_FILES] if chunks_by_document.get(key)]
    if identifiers:
        codes = set(identifiers)
        by_name = [key for key in candidates if codes & _document_names(chunks_by_document[key])]
        by_text = [
            key for key in candidates
            if any(code in (chunk.get("text") or "").casefold() for code in codes for chunk in chunks_by_document[key])
        ]
        candidates = by_name or by_text or candidates
    return candidates[:EXCERPT_FILES]


def _limit_long(chunks: List[Dict[str, Any]], stage_scores: Dict[str, float]) -> List[Dict[str, Any]]:
    """A long document's best chunks of the ranking, each with the chunk on either side, in order.

    A document of at most :data:`LONG_DOCUMENT_CHARS` characters is read whole;
    a longer one keeps its best-ranked chunks and their neighbours until
    :data:`LONG_DOCUMENT_KEEP_CHARS` characters.
    """
    sizes = [len(chunk.get("text") or "") for chunk in chunks]
    if sum(sizes) <= LONG_DOCUMENT_CHARS:
        return chunks
    order = sorted(range(len(chunks)), key=lambda i: -stage_scores.get(str(chunks[i].get("doc_id")), 0.0))
    keep: Set[int] = set()
    kept_chars = 0
    for index in order:
        if kept_chars >= LONG_DOCUMENT_KEEP_CHARS:
            break
        for i in (index - 1, index, index + 1):
            if 0 <= i < len(chunks) and i not in keep:
                keep.add(i)
                kept_chars += sizes[i]
    return [chunks[i] for i in sorted(keep)]


def _bm25(terms: Sequence[str], windows_terms: Sequence[List[str]]) -> List[float]:
    """BM25 of each window for ``terms``, with IDF over the windows themselves."""
    count = len(windows_terms)
    if not count or not terms:
        return [0.0] * count
    average = sum(len(window) for window in windows_terms) / count or 1.0
    df = Counter(term for window in windows_terms for term in set(window))
    scores = []
    for window in windows_terms:
        held = Counter(window)
        score = 0.0
        for term in terms:
            tf = held.get(term, 0)
            if tf:
                weight = math.log(1 + (count - df[term] + 0.5) / (df[term] + 0.5))
                score += weight * tf * (K1 + 1) / (tf + K1 * (1 - B + B * len(window) / average))
        scores.append(score)
    return scores


def best_excerpts(
    question: str,
    documents: Sequence[Tuple[str, List[Dict[str, Any]]]],
    is_sent: Callable[[Dict[str, Any]], bool] = lambda chunk: False,
    limit: int = MAX_EXCERPTS,
    keep_codes: bool = False,
) -> List[Excerpt]:
    """The best windows of ``documents`` for ``question`` (steps 3 to 6 of the module docstring).

    Args:
        question: The query.
        documents: ``(document key, chunks in order)``, best document first.
        is_sent: Whether a chunk's text was already sent; a window only from such chunks is dropped.
        limit: Most excerpts.
        keep_codes: Rank by the question's codes too (:func:`topic_terms`).

    Returns:
        list: The excerpts, best first.
    """
    names = {key: _document_names(chunks) for key, chunks in documents}
    terms = list(dict.fromkeys(
        topic_terms(question, set().union(*names.values()) if names else (), keep_codes=keep_codes)
    ))
    if not terms or not documents:
        return []
    asked = set(query_terms(question))
    name_df = Counter(term for terms_ in names.values() for term in terms_)
    prior = {
        key: sum(math.log(len(documents) / name_df[term]) for term in names[key] if term in asked)
        for key, _ in documents
    }
    parsed = {key: _document_lines(chunks) for key, chunks in documents}
    lines_of = {key: [(line, owner) for line, owner, _ in rows] for key, rows in parsed.items()}
    found: List[_Window] = []
    for rank, (key, _) in enumerate(documents):
        lines = lines_of[key]
        for start, end in windows(lines):
            found.append(_Window(key, rank, start, end, tokenize(" ".join(line for line, _ in lines[start:end]))))
    relevance = _bm25(terms, [window.terms for window in found])
    order = sorted(
        range(len(found)),
        key=lambda i: -(relevance[i] + FILE_PRIOR_WEIGHT * prior[found[i].document]
                        - FILE_RANK_PENALTY * found[i].rank),
    )
    chunks_of = dict(documents)
    kept: List[_Window] = []
    out: List[Excerpt] = []
    for i in order:
        if len(out) >= limit:
            break
        window = found[i]
        # A window ranked up by its document's name alone holds none of the words asked about.
        if relevance[i] <= 0:
            continue
        if any(other.document == window.document and window.start < other.end and other.start < window.end
               for other in kept):
            continue
        lines = lines_of[window.document]
        # Every chunk the window's text comes from: one that ran on from a sent chunk may be unsent.
        parents = {index for n in range(window.start, window.end) for index in parsed[window.document][n][2]}
        chunks = chunks_of[window.document]
        if all(is_sent(chunks[n]) for n in parents):
            continue
        kept.append(window)
        context = lines[max(0, window.start - CONTEXT_BEFORE):min(len(lines), window.end + CONTEXT_AFTER)]
        score = relevance[i] + FILE_PRIOR_WEIGHT * prior[window.document] - FILE_RANK_PENALTY * window.rank
        out.append(Excerpt(
            "\n".join(line for line, _ in context), chunks[lines[window.start][1]], window.document, round(score, 4),
        ))
    return out


def sent_check(sent_texts: Iterable[Any]) -> Callable[[Dict[str, Any]], bool]:
    """``chunk -> bool``: whether a chunk's text is inside one of the texts already sent.

    A sent entry may be a ``parent_child`` parent window holding many
    children, so a chunk counts as sent when its text is part of one.

    Args:
        sent_texts: The texts of the entries already selected.

    Returns:
        The check.
    """
    texts = [text for text in sent_texts if isinstance(text, str) and text]

    def is_sent(chunk: Dict[str, Any]) -> bool:
        text = (chunk.get("text") or "").strip()
        return bool(text) and any(text in sent for sent in texts)

    return is_sent


@dataclass
class ExcerptCandidates:
    """The chunks :func:`excerpts_for_source` chooses from.

    Attributes:
        chunks: ``{"doc_id", "text", "metadata"}`` rows in document order.
        chosen: The documents :func:`choose_documents` picks, when they were
            picked before the read (only their chunks were read); None when
            every candidate's chunks were.
    """

    chunks: List[Dict[str, Any]]
    chosen: Optional[List[str]] = None


def excerpt_candidate_chunks(store: Any, report: Any) -> ExcerptCandidates:
    """Read the chunks the excerpts of a ranked source choose from (the documents of step 1).

    On a store with the narrow reads (``excerpt_chunks``, pgvector), only the
    documents :func:`choose_documents` can pick are read: the first
    :data:`EXCERPT_FILES` when the question names no code, else those whose
    names (their first chunk's) hold one. The rows are those the full read
    returns for them, without ``parent_text``. Choosing by text needs every
    candidate's text, and a candidate without a chunk inside the read's limit
    changes the pick, so either reads every candidate, as does a document
    filter or another store.

    Args:
        store: The source's store.
        report: The source's ``lexical_rank.LexicalReport``.

    Returns:
        ExcerptCandidates: The chunks, and the documents picked when they were.
    """
    ranked = list(report.ranked_documents[:CANDIDATE_FILES])
    if not ranked:
        return ExcerptCandidates([])
    if getattr(report, "doc_ids", None) is not None or not callable(getattr(store, "excerpt_chunks", None)):
        return ExcerptCandidates(store.chunks_of_documents(ranked))
    identifiers = report.analysis.identifiers
    if identifiers:
        firsts = store.document_first_chunks(ranked)
        codes = set(identifiers)
        keep = [key for key in ranked if key in firsts and codes & _document_names([firsts[key]])][:EXCERPT_FILES]
        if not keep:
            return ExcerptCandidates(store.chunks_of_documents(ranked))
    else:
        keep = ranked[:EXCERPT_FILES]
    chunks = store.excerpt_chunks(ranked, keep)
    if {document_key(chunk.get("metadata") or {}) for chunk in chunks} != set(keep):
        return ExcerptCandidates(store.chunks_of_documents(ranked))
    return ExcerptCandidates(chunks, keep)


#: The offsets a lean row was read with, together with its text: they stay those of that read, as
#: the excerpt assembly joins overlapping chunks by them.
_POSITION_FIELDS = ("char_start", "char_end")


def _read_metadata(store: Any, chunks: Sequence[Dict[str, Any]]) -> None:
    """Give the lean rows among ``chunks`` (``"_lean"``, text and position only) their metadata, in one read.

    The metadata is read after the text, so a chunk edited in between would
    pair its old text with its new offsets (an edit of the text clears
    them); the offsets stay those read with the text, and only the rest
    (names, labels) comes from the later read.
    """
    lean = [chunk for chunk in chunks if chunk.get("_lean")]
    if not lean:
        return
    found = store.metadata_by_ids(chunk["doc_id"] for chunk in lean)
    for chunk in lean:
        metadata = found.get(str(chunk["doc_id"]))
        if metadata is None:
            continue
        if isinstance(metadata, dict):
            read_with_text = chunk.get("metadata") or {}
            metadata = {key: value for key, value in metadata.items() if key not in _POSITION_FIELDS}
            metadata.update({key: read_with_text[key] for key in _POSITION_FIELDS if key in read_with_text})
        chunk["metadata"] = metadata
        chunk.pop("_lean", None)


def excerpts_for_source(
    store: Any,
    report: Any,
    question: str,
    is_sent: Callable[[Dict[str, Any]], bool] = lambda chunk: False,
    limit: int = MAX_EXCERPTS,
) -> List[Excerpt]:
    """The excerpt windows of one source ranked with its word-rarity index.

    The chunks are those of :func:`excerpt_candidate_chunks`, read beside the
    rest of the retrieval when the ranking started it
    (``report.excerpt_prefetch``). Rows read with their position only get
    their metadata where it is used: each chosen document's first chunk (its
    names) and each excerpt's chunk (its labels).

    Args:
        store: The source's store (``chunks_of_documents``).
        report: The source's ``lexical_rank.LexicalReport``.
        question: The query the source was searched with.
        is_sent: Whether a chunk was already sent (:func:`sent_check`).
        limit: Most excerpts.

    Returns:
        list: The excerpts, best first; empty when nothing beyond what was sent matches.
    """
    prefetch = getattr(report, "excerpt_prefetch", None)
    if prefetch is not None:
        report.excerpt_prefetch = None
        try:
            candidates = prefetch.result_or(lambda: excerpt_candidate_chunks(store, report))
        finally:
            prefetch.close()
    else:
        candidates = excerpt_candidate_chunks(store, report)
    ranked = list(report.ranked_documents[:CANDIDATE_FILES])
    if not ranked:
        return []
    chunks_by_document: Dict[str, List[Dict[str, Any]]] = {}
    allowed = set(report.doc_ids) if getattr(report, "doc_ids", None) is not None else None
    for chunk in candidates.chunks:
        metadata = chunk.get("metadata") or {}
        # Under a document filter, only chunks of the filtered documents (by their own doc_id).
        if allowed is not None and metadata.get("doc_id") not in allowed:
            continue
        chunks_by_document.setdefault(document_key(metadata), []).append(chunk)
    chosen = candidates.chosen
    if chosen is None:
        chosen = choose_documents(ranked, chunks_by_document, report.analysis.identifiers)
    documents = [
        (key, _limit_long(sorted(chunks_by_document[key], key=_location), report.stage_scores))
        for key in chosen if chunks_by_document.get(key)
    ]
    _read_metadata(store, [chunks[0] for _, chunks in documents if chunks])
    found = best_excerpts(question, documents, is_sent, limit=limit)
    _read_metadata(store, [excerpt.chunk for excerpt in found])
    return found


#: Characters a search tool's hit is cut to; a passage up to :data:`HIT_SLACK` longer is shown whole.
HIT_CHARS = 1300
HIT_SLACK = 300


def _snap(text: str, start: int, end: int) -> Tuple[int, int]:
    """``start``/``end`` moved out to the line breaks around them."""
    begin = text.rfind("\n", 0, start) + 1 if start > 0 else 0
    stop = text.find("\n", end)
    return begin, (len(text) if stop < 0 else stop)


def excerpt_of(text: str, question: str, focus: Optional[str] = None, size: int = HIT_CHARS) -> str:
    """The part of a passage a search hit shows: about ``size`` characters around what matched.

    Around ``focus`` when the passage holds it (the small chunk that matched,
    inside the larger parent window sent for it), else the run of lines that
    best matches the question's words (BM25 over the passage's own windows).
    A cut end is marked ``[...]``.

    Args:
        text: The passage.
        question: The search query.
        focus: The text that matched, if the passage is a wider window around it.
        size: Characters to keep.

    Returns:
        str: The excerpt; the passage itself when it is short.
    """
    text = text or ""
    if len(text) <= size + HIT_SLACK:
        return text
    start = text.find(focus) if focus and focus.strip() else -1
    anchor = start
    if start >= 0:
        middle = start + len(focus) // 2
        begin, end = _snap(text, max(0, middle - size // 2), min(len(text), middle + size // 2))
    else:
        lines = [(line, 0) for line in text.splitlines()]
        spans = windows(lines, size=size, step=size // 2)
        terms = query_terms(question)
        scores = _bm25(terms, [tokenize(" ".join(line for line, _ in lines[a:b])) for a, b in spans])
        best = max(range(len(spans)), key=lambda i: (scores[i], -i)) if spans else 0
        a, b = spans[best] if spans else (0, len(lines))
        begin = sum(len(line) + 1 for line, _ in lines[:a])
        end = min(len(text), begin + sum(len(line) + 1 for line, _ in lines[a:b]))
        begin, end = _snap(text, begin, max(begin, end - 1))
        lowered = text[begin:end].casefold()
        found = [lowered.find(term) for term in terms if term in lowered]
        anchor = begin + min(found) if found else -1
    if end - begin > size + HIT_SLACK:
        # One long line: keep the part around what matched rather than its start.
        if anchor >= 0:
            begin = max(begin, min(anchor - size // 2, end - size - HIT_SLACK))
        end = begin + size + HIT_SLACK
    piece = text[begin:end].strip()
    return ("[...]\n" if begin > 0 else "") + piece + ("\n[...]" if end < len(text) else "")


def ordered_chunks(chunks: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """A document's chunks in document order (ordinal and character range, else row id)."""
    return sorted(chunks, key=_location)


def document_start(chunks: Sequence[Dict[str, Any]], size: int = 5000) -> Tuple[str, Optional[Dict[str, Any]]]:
    """The first ``size`` characters of a document's text, and the chunk they start in.

    Args:
        chunks: The document's chunks, in order.
        size: Characters to return.

    Returns:
        tuple: ``(text, first chunk)``; ``("", None)`` for an empty document.
    """
    lines = document_lines(chunks, line_max=None)
    if not lines:
        return "", None
    out, used = [], 0
    for line, _ in lines:
        if used >= size:
            break
        out.append(line)
        used += len(line) + 1
    return "\n".join(out)[:size], chunks[lines[0][1]]

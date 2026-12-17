"""Word-rarity keyword search: the tokenizer and the index rows the hybrid retriever ranks by.

A store that declares the ``lexical_index`` capability (pgvector) keeps one row
per chunk beside its vectors: the chunk's terms, written by :func:`index_terms`
when the chunk is written. The terms are the chunk's text and its document's
names (title, file name, path), so a product code that is only in a file name
is found. Postgres' own text search configurations can't serve here: the
``english`` one stems and splits codes (``RIDR20FL28CWP``), and none of them
indexes names. So the app tokenizes, and the database only stores and matches
the terms.

The rules (:func:`tokenize`):

- Text is casefolded and split into runs of letters and digits.
- Common English words are dropped (:data:`STOPWORDS`).
- A short run mixing letters and digits (at most :data:`SPLIT_MAX` characters)
  also gives its parts of two characters or more: ``IK10`` is ``ik10``, ``ik``
  and ``10``. A longer one stays whole, as a model code does.
- A word of letters over four characters ending in ``s`` (not ``ss``) also
  gives the form without it, a cheap plural.
- Two runs joined by ``-`` or ``.`` also give their join when it is 5 to 24
  characters with letters and digits: ``X-1241241`` is ``x``, ``1241241`` and
  ``x1241241``.

Nothing here touches a database; ``docsgpt.vectorstore.pgvector`` writes the
rows and ``docsgpt.retriever.lexical_rank`` ranks with them.
"""

from __future__ import annotations

import re
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

#: The tokenizer's version, stored on every index row. Changing the rules
#: below means bumping it: rows of an older version count as not indexed, so
#: a source falls back to the plain keyword search until the backfill has
#: written them again.
LEXICAL_VERSION = 1

#: Longest run of letters and digits split into its parts (``IK10``).
SPLIT_MAX = 6

#: Shortest and longest join of two runs around ``-`` or ``.``.
JOIN_MIN, JOIN_MAX = 5, 24

#: Longest term kept; a longer run (a hash, a base64 blob) is no word anyone searches for.
TERM_MAX = 64

#: Most distinct terms, and positions per term, one chunk's row holds.
#: Together with :data:`TEXT_MAX_CHARS` they keep a row far below Postgres'
#: 1 MB ``tsvector`` limit, which a long chunk would otherwise reach.
MAX_TERMS = 4000
MAX_POSITIONS = 8

#: Characters of a chunk's text that are indexed.
TEXT_MAX_CHARS = 200_000

#: The highest position a ``tsvector`` stores.
_POSITION_MAX = 16383

#: Generic English words that carry no topic: articles, pronouns, auxiliaries and question framing.
STOPWORDS = frozenset(
    """
    a an the of in on at for to from by with as per about into onto over under than then
    is are was were be been being am do does did done doing have has had having
    i me my we our us you your he him his she her it its they them their this that these those
    and or but nor not no so if else also too very just only
    what which who whom whose when where why how
    any all each every some many much more most other such own same
    can could shall should will would may might must
    list out provide give tell show please there here
    """.split()
)

_RUN = re.compile(r"[^\W_]+")
_PARTS = re.compile(r"[^\W\d_]+|\d+")


@dataclass(frozen=True)
class LexicalStatus:
    """How far one source's index is written.

    Attributes:
        chunks: The source's chunks.
        indexed: Its index rows at :data:`LEXICAL_VERSION`.
        avg_length: The rows' mean length in terms.
        layout_missing: Index rows without their current layout row (a store's
            side table of each chunk's document and position); -1 when the
            store keeps none or did not count.
        dense_missing: Index rows without their current half-precision vector
            row; -1 when the store keeps none or did not count.
    """

    chunks: int
    indexed: int
    avg_length: float
    layout_missing: int = -1
    dense_missing: int = -1

    @property
    def ready(self) -> bool:
        """Whether every chunk has a row of the current version, so ranking by it misses nothing."""
        return self.chunks > 0 and self.indexed >= self.chunks


def lexical_table_name(table_name: str) -> str:
    """The index table that sits beside a vectors table: ``documents`` → ``documents_lexical``."""
    return f"{table_name}_lexical"


def _has_letter_and_digit(term: str) -> bool:
    """Whether ``term`` holds at least one letter and one digit."""
    return any(char.isdigit() for char in term) and any(char.isalpha() for char in term)


def is_identifier(term: str) -> bool:
    """Whether a term reads as a code: a letter and a digit and at least 4 characters, or 5 digits or more.

    Args:
        term: A term of :func:`tokenize`.

    Returns:
        bool: True for ``ik10``, ``x1241241``, ``12345``; False for ``10``, ``2024``, ``ik``.
    """
    if term.isdigit():
        return len(term) >= 5
    return len(term) >= 4 and _has_letter_and_digit(term)


def _expand(run: str) -> List[str]:
    """The terms one run gives: itself, its parts when short and mixed, its singular when plural."""
    if run in STOPWORDS or len(run) > TERM_MAX:
        return []
    terms = [run]
    if len(run) <= SPLIT_MAX and _has_letter_and_digit(run):
        terms += [part for part in _PARTS.findall(run) if len(part) >= 2]
    if len(run) > 4 and run.isalpha() and run.endswith("s") and not run.endswith("ss"):
        terms.append(run[:-1])
    return terms


def tokenize(text: Any, max_chars: Optional[int] = TEXT_MAX_CHARS) -> List[str]:
    """The terms of ``text``, in order, a term once per occurrence.

    Args:
        text: Any text; anything but a string gives no terms.
        max_chars: Characters of ``text`` read; None reads it all.

    Returns:
        list: The terms (see the module docstring for the rules).
    """
    if not isinstance(text, str) or not text:
        return []
    if max_chars is not None:
        text = text[:max_chars]
    text = text.casefold()
    terms: List[str] = []
    previous = None
    for match in _RUN.finditer(text):
        run = match.group()
        terms += _expand(run)
        # A join follows its second run, so a question's code keeps its place among its terms.
        if previous is not None and match.start() - previous.end() == 1 and text[previous.end()] in "-.":
            joined = previous.group() + run
            if JOIN_MIN <= len(joined) <= JOIN_MAX and _has_letter_and_digit(joined):
                terms.append(joined)
        previous = match
    return terms


def query_terms(text: Any) -> List[str]:
    """The distinct terms of a question, in the order they first appear."""
    return list(dict.fromkeys(tokenize(text, max_chars=None)))


def name_tokens(*names: Any) -> List[str]:
    """The terms of a document's names (title, file name, path), each name tokenized on its own."""
    terms: List[str] = []
    for name in names:
        terms += tokenize(name)
    return terms


def chunk_names(metadata: Dict[str, Any]) -> Tuple[str, str, str]:
    """A chunk's title, file name and path, as the citation labels read them.

    Args:
        metadata: The chunk's metadata.

    Returns:
        tuple: ``(title, file name, path)``, ``""`` for one it lacks.
    """
    from docsgpt.retriever.labels import UNTITLED, display_title, document_path, file_label

    metadata = metadata if isinstance(metadata, dict) else {}
    title = display_title(metadata)
    return ("" if title == UNTITLED else title), file_label(metadata), document_path(metadata) or ""


def document_key(metadata: Dict[str, Any]) -> str:
    """The key that groups a chunk with its document's other chunks: its ``doc_id``, else its ``source``.

    Args:
        metadata: The chunk's metadata.

    Returns:
        str: The key; ``""`` for a chunk that names neither.
    """
    metadata = metadata if isinstance(metadata, dict) else {}
    for field in ("doc_id", "source"):
        value = metadata.get(field)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _literal(positions: "OrderedDict[str, List[str]]") -> str:
    """A ``tsvector`` literal from ``{term: ["3A", "7", ...]}``.

    Terms are runs of letters and digits, so none needs quoting beyond the
    single quotes around it.
    """
    return " ".join(f"'{term}':{','.join(marks)}" for term, marks in positions.items())


def index_terms(text: Any, metadata: Dict[str, Any]) -> Tuple[str, int]:
    """The index row of one chunk: its terms as a ``tsvector`` literal and its length in terms.

    The document's name terms come first, with weight ``A`` (ranking weighs
    every class the same; the weight only marks them), then the text's.

    Args:
        text: The chunk's text.
        metadata: The chunk's metadata, for its names.

    Returns:
        tuple: ``(literal, length)``; ``("", 0)`` for a chunk with no term.
    """
    marks: "OrderedDict[str, List[str]]" = OrderedDict()
    position = 0
    length = 0
    for weight, terms in (("A", name_tokens(*chunk_names(metadata))), ("", tokenize(text))):
        for term in terms:
            position = min(position + 1, _POSITION_MAX)
            length += 1
            held = marks.get(term)
            if held is None:
                if len(marks) >= MAX_TERMS:
                    continue
                held = marks[term] = []
            if len(held) < MAX_POSITIONS:
                held.append(f"{position}{weight}")
    return _literal(marks), length


def tsquery_literal(terms: Sequence[str], operator: str = "|") -> str:
    """A ``tsquery`` literal matching ``terms`` joined by ``operator`` (``|`` any, ``&`` all).

    Args:
        terms: Terms of :func:`tokenize`.
        operator: ``|`` or ``&``.

    Returns:
        str: The literal; ``""`` without terms.
    """
    if operator not in ("|", "&"):
        raise ValueError("operator must be '|' or '&'")
    return f" {operator} ".join(f"'{term}'" for term in dict.fromkeys(terms) if term and _RUN.fullmatch(term))


def term_rows(rows: Iterable[Tuple[Any, str, Dict[str, Any]]]) -> List[Tuple[int, str, str, int]]:
    """Index rows for ``(id, text, metadata)`` chunks: ``(id, doc_key, tsvector literal, length)``.

    Args:
        rows: The chunks.

    Returns:
        list: One row per chunk, in order.
    """
    out = []
    for row_id, text, metadata in rows:
        literal, length = index_terms(text, metadata or {})
        out.append((int(row_id), document_key(metadata or {}), literal, length))
    return out

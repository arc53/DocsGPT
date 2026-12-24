"""Document filters for retrieval (D28): by document, by name (D41), by path prefix, by origin date.

A filter names documents, so it is resolved against the source's document
catalog (``source_documents``, M03) into a set of document ids, and the search
asks the store for chunks of those documents only. A store that declares the
``filtered_search`` capability applies that set in its query (pgvector and
Qdrant) or exactly in process (FAISS), so the top k are the best matches inside
the filter. Any other store, and a source with no catalog yet (chunks written
before document identity), is searched with a wider pool and the hits are
filtered afterwards; the retriever reports those sources
(``last_filter_after``) so the caller can say the filter ran after the search.

A name (``name_contains``, D41) is matched by one rule in two places that must
agree: :func:`name_clause` on the catalog and :func:`name_has_words` on chunk
metadata, both through :func:`normalize_name` and :data:`NAME_SEPARATORS`. A
name that matches more than ``MAX_NAME_DOCUMENTS`` documents of a source picks
none (D46): that source is not searched and the retriever reports it
(``last_filter_too_broad``).
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from typing import Any, Callable, Dict, FrozenSet, Iterable, NamedTuple, Optional, Sequence, Tuple

from docsgpt.retriever.labels import UNTITLED, display_title, document_id_of, file_label, origin_day
from docsgpt.storage.db.document_identity import is_manual_chunk, normalize_relative_path

logger = logging.getLogger(__name__)

#: The capability a store declares when ``search``/``search_with_scores``
#: apply ``doc_ids=`` exactly, in the query or in process.
FILTERED_SEARCH = "filtered_search"

#: How much wider the pool is when a filter runs after the search, and its ceiling.
POST_FILTER_WIDEN = 5
POST_FILTER_MAX = 1000

#: Most document ids one filter may name.
MAX_DOC_IDS = 200

#: The characters a name match ignores on both sides (D41), so ``X-1241241``
#: finds ``X1241241.pdf``. The one list for the Python match and the SQL
#: clause, which writes it as a constant (:func:`name_text_sql`). Migration
#: 0074 indexes that expression with the list written out, so changing it
#: needs a migration that rebuilds the index.
NAME_SEPARATORS = " -_./\\"
_DROP_SEPARATORS = str.maketrans("", "", NAME_SEPARATORS)

#: The longest ``name_contains`` and the most words it may hold.
MAX_NAME_LENGTH = 200
MAX_NAME_WORDS = 8

#: Most documents of one source a name may match (D46). A name that matches
#: more picks no document: the source is not searched and the caller is told.
MAX_NAME_DOCUMENTS = 200

#: The catalog columns a name is looked for in, in the order of
#: :func:`chunk_name_fields`.
NAME_COLUMNS = ("title", "filename", "path")

#: Keys a chunk's path is read from, best first: its document's path (M03),
#: then what older chunks carried (a page's tree path, an S3 key, an upload's
#: stored path).
_PATH_KEYS = ("path", "file_path", "key", "source")


def _as_day(value: Any, name: str) -> Optional[date]:
    """``value`` (``YYYY-MM-DD`` or an ISO date-time) as a date; ``None`` when blank.

    Raises:
        ValueError: It is not a date.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        raw = value.strip()
        try:
            parts = re.split(r"[Tt ]", raw, maxsplit=1)
            # Some Python versions accept trailing characters on compact dates.
            if not re.fullmatch(r"[0-9]{4}(?:-[0-9]{2}-[0-9]{2}|[0-9]{4}|-W[0-9]{2}(?:-[0-9])?|W[0-9]{2}[0-9]?)",
                                parts[0]):
                raise ValueError
            if len(parts) == 1:
                return date.fromisoformat(raw)
            # fromisoformat normalizes out-of-range offset minutes and seconds.
            offset = re.search(r"[+-](\d{2})(?::?(\d{2}))?(?::?(\d{2}))?(?:[.,]\d+)?$", parts[1])
            if offset and any(int(part) >= 60 for part in offset.groups()[1:] if part):
                raise ValueError
            return datetime.fromisoformat(raw).date()
        except ValueError:
            pass
    raise ValueError(f"{name} must be a date written YYYY-MM-DD")


def chunk_path(metadata: Dict[str, Any]) -> str:
    """The relative path a chunk's document has in its source, for a path filter on chunk metadata.

    Args:
        metadata: The chunk's metadata.

    Returns:
        str: The normalised path, or ``""`` (a web address is no path).
    """
    for key in _PATH_KEYS:
        value = metadata.get(key) if isinstance(metadata, dict) else None
        if isinstance(value, str) and value.strip() and "://" not in value:
            return normalize_relative_path(value)
    return ""


def normalize_name(text: Any) -> str:
    """``text`` as a name match compares it (D41): lowercased, :data:`NAME_SEPARATORS` removed.

    Args:
        text: A title, a file name, a path or one word of a name filter.

    Returns:
        str: The normalised text; ``""`` for anything but a string.
    """
    return text.lower().translate(_DROP_SEPARATORS) if isinstance(text, str) else ""


def name_terms(value: Any) -> Tuple[str, ...]:
    """The words a name filter looks for as typed: ``value`` split on whitespace, :data:`NAME_SEPARATORS` removed.

    The case is kept, for :func:`name_clause`. A word with no letter or digit
    (``--``, ``%``) is dropped, and a word given twice, in any case, is
    looked for once, as first written.

    Args:
        value: What the caller typed, e.g. ``"X-1241241 manual"``.

    Returns:
        tuple: The words, in order; empty when none is left.
    """
    if not isinstance(value, str):
        return ()
    terms: Dict[str, str] = {}
    for word in value.split():
        term = word.translate(_DROP_SEPARATORS)
        if any(char.isalnum() for char in term):
            terms.setdefault(term.lower(), term)
    return tuple(terms.values())


def name_words(value: Any) -> Tuple[str, ...]:
    """The words a name filter looks for: :func:`name_terms`, each one normalised.

    Args:
        value: What the caller typed, e.g. ``"X-1241241 manual"``.

    Returns:
        tuple: The words, in order; empty when none is left.
    """
    return tuple(normalize_name(term) for term in name_terms(value))


def name_text(*fields: Any) -> str:
    """Name fields as the one text a name is looked for in: each normalised, a line break between them.

    The line break is no separator, so a word is never found across two fields.

    Args:
        *fields: The fields (a title, a file name, a path); ``None`` counts as empty.

    Returns:
        str: The text.
    """
    return "\n".join(normalize_name(value) for value in fields)


def name_has_words(words: Sequence[str], *fields: Any) -> bool:
    """Whether every word is in one of ``fields`` (D41): the Python side of :func:`name_clause`.

    Args:
        words: Normalised words (:func:`name_words`).
        *fields: The name fields to look in.

    Returns:
        bool: True when each word is a substring of the fields' text. No word
        matches nothing, never everything.
    """
    text = name_text(*fields)
    return bool(words) and all(word in text for word in words)


def _sql_string(value: str) -> str:
    """``value`` as an ``E''`` string constant, which reads the same whatever ``standard_conforming_strings`` is.

    Only for trusted constants such as :data:`NAME_SEPARATORS`, never for input.
    """
    return "E'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def name_text_sql(columns: Sequence[str] = NAME_COLUMNS) -> str:
    """The SQL expression of a row's name text, as :func:`name_text` builds it in Python.

    The fields joined by a line break, lowercased, with :data:`NAME_SEPARATORS`
    removed. The separators are a constant, so with the default columns this is
    the expression the catalog's trigram index (migration 0074,
    ``source_documents_name_trgm_idx``) is built on, letter for letter.

    Args:
        columns: The text columns, as trusted SQL. Other columns than
            :data:`NAME_COLUMNS` give a correct expression that no index has.

    Returns:
        str: The expression.
    """
    fields = " || chr(10) || ".join(f"coalesce({column}, '')" for column in columns)
    return f"translate(lower({fields}), {_sql_string(NAME_SEPARATORS)}, '')"


def _like_pattern(word: str) -> str:
    """``%word%`` with ``\\``, ``%`` and ``_`` escaped, so ``LIKE`` finds ``word`` as it is written."""
    escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def name_clause(
    words: Sequence[str],
    params: Dict[str, Any],
    *,
    columns: Sequence[str] = NAME_COLUMNS,
    prefix: str = "name",
) -> str:
    """The SQL condition "this row's name fields hold every word" (D41): the SQL side of :func:`name_has_words`.

    One ``LIKE`` per word over :func:`name_text_sql`, so the catalog's
    trigram index serves it (D44); without the index (pg_trgm missing) the
    same condition is a scan. Each pattern is a bind parameter with ``\\``,
    ``%`` and ``_`` escaped under ``LIKE``'s default escape character, so
    ``%`` is the character itself. A word of one or two characters gives the
    index no trigram to look up; it is still answered right, by a scan.

    The row's text is lowered by the database, which lowers only ASCII
    letters under the ``C`` locale, so ``ÉCOLE`` is stored as ``École``. A
    word with capitals is therefore also looked for as the database lowers
    it, ``LIKE lower(word)``: an ``OR`` that the same index serves.

    Args:
        words: The words (:func:`name_terms`, or :func:`name_words` when no
            case is left). No word matches no row.
        params: The statement's parameters; the clause's own are added to it.
        columns: The text columns to look in, as trusted SQL.
        prefix: What the clause's parameter names start with, so a statement
            may hold more than one clause.

    Returns:
        str: The condition, one ``LIKE`` (or two joined with ``OR``) per word joined with ``AND``.
    """
    if not words:
        return "FALSE"
    expression = name_text_sql(columns)
    clauses = []
    for index, word in enumerate(words):
        lowered = word.lower()
        params[f"{prefix}_pattern_{index}"] = _like_pattern(lowered)
        clause = f"{expression} LIKE CAST(:{prefix}_pattern_{index} AS text)"
        if word != lowered:
            params[f"{prefix}_raw_{index}"] = _like_pattern(word)
            clause = f"({clause} OR {expression} LIKE lower(CAST(:{prefix}_raw_{index} AS text)))"
        clauses.append(clause)
    return " AND ".join(clauses)


def chunk_name_fields(metadata: Dict[str, Any]) -> Tuple[str, str, str]:
    """A chunk's title, file name and path, for a name filter on chunk metadata.

    Args:
        metadata: The chunk's metadata.

    Returns:
        tuple: ``(title, file name, path)``, each ``""`` when the chunk has none.
    """
    metadata = metadata if isinstance(metadata, dict) else {}
    title, filename = display_title(metadata), file_label(metadata)
    # ``display_title`` answers "Untitled" for a chunk that names nothing: that is no name to match.
    if title == UNTITLED and not filename:
        title = ""
    return title, filename, chunk_path(metadata)


@dataclass(frozen=True)
class DocumentFilter:
    """What a search is narrowed to; an empty filter narrows nothing.

    Attributes:
        doc_ids: Documents by id (the ``doc_id`` a search result shows).
        name_contains: Documents whose title, file name or path holds every
            word of this, in any order; case and :data:`NAME_SEPARATORS` are
            ignored (D41). The trimmed value as given.
        path_prefix: Documents whose path in the source starts with this,
            case-insensitive; ending in ``/`` it names a folder exactly.
        date_from: Documents whose origin date (modified, else created) is on
            or after this day. A document with no known date never matches a
            date range.
        date_to: On or before this day.
    """

    doc_ids: FrozenSet[str] = field(default_factory=frozenset)
    path_prefix: str = ""
    date_from: Optional[date] = None
    date_to: Optional[date] = None
    name_contains: str = ""

    @classmethod
    def parse(
        cls,
        doc_ids: Any = None,
        path_prefix: Any = None,
        date_from: Any = None,
        date_to: Any = None,
        name_contains: Any = None,
    ) -> "DocumentFilter":
        """Build a filter from tool or API arguments.

        Args:
            doc_ids: A list of document ids (one id as a string is accepted).
            path_prefix: A path in the source; ``\\`` and a leading ``/`` are
                normalised, a trailing ``/`` keeps its folder meaning.
            date_from: First origin day, ``YYYY-MM-DD``.
            date_to: Last origin day, ``YYYY-MM-DD``.
            name_contains: Words of a document's title, file name or path; at
                most ``MAX_NAME_LENGTH`` characters and ``MAX_NAME_WORDS``
                words. A value with no letter or digit is an error, not a
                match-all.

        Returns:
            DocumentFilter: The filter.

        Raises:
            ValueError: An argument is malformed; the message says which.
        """
        if isinstance(doc_ids, str):
            doc_ids = [doc_ids]
        ids = set()
        for value in doc_ids or ():
            try:
                ids.add(str(uuid.UUID(str(value).strip())))
            except ValueError:
                raise ValueError("doc_ids must be document ids from search results") from None
        if len(ids) > MAX_DOC_IDS:
            raise ValueError(f"doc_ids may name at most {MAX_DOC_IDS} documents")
        prefix = ""
        if path_prefix is not None and not isinstance(path_prefix, str):
            raise ValueError("path_prefix must be a path")
        if path_prefix and path_prefix.strip():
            prefix = normalize_relative_path(path_prefix.strip())
            if prefix and path_prefix.strip().endswith(("/", "\\")):
                prefix += "/"
        start, end = _as_day(date_from, "date_from"), _as_day(date_to, "date_to")
        if start and end and start > end:
            raise ValueError("date_from must not be after date_to")
        return cls(frozenset(ids), prefix, start, end, cls._parse_name(name_contains))

    @staticmethod
    def _parse_name(value: Any) -> str:
        """``name_contains`` trimmed; ``""`` when blank.

        Raises:
            ValueError: It is not text, is too long, has too many words or none.
        """
        if value is None:
            return ""
        if not isinstance(value, str) or "\x00" in value:
            raise ValueError("name_contains must be text")
        name = value.strip()
        if not name:
            return ""
        if len(name) > MAX_NAME_LENGTH:
            raise ValueError(f"name_contains may be at most {MAX_NAME_LENGTH} characters")
        words = name_words(name)
        if not words:
            raise ValueError("name_contains needs a letter or a digit")
        if len(words) > MAX_NAME_WORDS:
            raise ValueError(f"name_contains may have at most {MAX_NAME_WORDS} words")
        return name

    @property
    def active(self) -> bool:
        """Whether the filter narrows anything."""
        return bool(self.doc_ids or self.name_contains or self.path_prefix or self.date_from or self.date_to)

    @property
    def needs_catalog(self) -> bool:
        """Whether resolving it reads the document catalog (a name, a path or a date)."""
        return bool(self.name_contains or self.path_prefix or self.date_from or self.date_to)

    @property
    def name_words(self) -> Tuple[str, ...]:
        """The normalised words ``name_contains`` looks for (:func:`name_words`); empty without a name."""
        return name_words(self.name_contains)

    @property
    def name_terms(self) -> Tuple[str, ...]:
        """The words ``name_contains`` looks for as typed (:func:`name_terms`), for :func:`name_clause`."""
        return name_terms(self.name_contains)

    def describe(self) -> str:
        """The filter in words for a tool result, e.g. ``named 'X1241241' in path 'src/' dated 2026-01-01 or later``."""
        parts = []
        if self.doc_ids:
            parts.append(f"in the {len(self.doc_ids)} given document{'s' if len(self.doc_ids) != 1 else ''}")
        if self.name_contains:
            parts.append(f"named '{self.name_contains}'")
        if self.path_prefix:
            parts.append(f"in path '{self.path_prefix}'")
        if self.date_from and self.date_to:
            parts.append(f"dated {self.date_from.isoformat()} to {self.date_to.isoformat()}")
        elif self.date_from:
            parts.append(f"dated {self.date_from.isoformat()} or later")
        elif self.date_to:
            parts.append(f"dated {self.date_to.isoformat()} or earlier")
        return " ".join(parts)

    def _path_matches(self, path: str) -> bool:
        return bool(path) and path.lower().startswith(self.path_prefix.lower())

    def _day_matches(self, day: Optional[date]) -> bool:
        if not (self.date_from or self.date_to):
            return True
        if day is None:
            return False
        return (not self.date_from or day >= self.date_from) and (not self.date_to or day <= self.date_to)

    def matches(self, metadata: Dict[str, Any]) -> bool:
        """Whether a chunk is inside the filter, read from its own metadata (no catalog).

        The reference for a source without a document catalog: its names from
        :func:`chunk_name_fields`, its path from :func:`chunk_path`, its date
        as the citation reads it.

        Args:
            metadata: The chunk's metadata.

        Returns:
            bool: True when every part of the filter holds.
        """
        metadata = metadata if isinstance(metadata, dict) else {}
        if self.doc_ids and document_id_of(metadata) not in self.doc_ids:
            return False
        if self.name_contains and not name_has_words(self.name_words, *chunk_name_fields(metadata)):
            return False
        if self.path_prefix and not self._path_matches(chunk_path(metadata)):
            return False
        return self._day_matches(origin_day(metadata))


@dataclass(frozen=True)
class FilterScope:
    """How one source's search applies a filter.

    Attributes:
        doc_ids: The documents to search, or ``None`` when the filter is read
            from chunk metadata (no catalog). Empty: no cataloged document matches.
        in_store: The store applies ``doc_ids`` in its search.
        keep: The post-filter on a hit's metadata, when not ``in_store``.
        legacy: The source may still hold chunks without document identity,
            which ``keep`` matches by their metadata (never in the store).
        complete: ``doc_ids`` were read from a catalog that covers every
            chunk of the source, so their number is how many documents the
            filter resolved to (:attr:`documents`).
        too_broad: The filter's name matches more than ``MAX_NAME_DOCUMENTS``
            documents of the source (D46): the source is not searched, and
            ``doc_ids`` is empty rather than a part of the list.
    """

    doc_ids: Optional[FrozenSet[str]]
    in_store: bool
    keep: Callable[[Dict[str, Any]], bool]
    legacy: bool = False
    complete: bool = False
    too_broad: bool = False

    @property
    def empty(self) -> bool:
        """Whether nothing of the source can be inside the filter: no cataloged document and no legacy chunk."""
        return self.doc_ids is not None and not self.doc_ids and not self.legacy

    @property
    def documents(self) -> Optional[int]:
        """How many documents of the source the filter resolved to; ``None`` when that is not known.

        Known only from a catalog that covers every chunk (``complete``), and
        not for a name that was too broad.
        """
        return len(self.doc_ids) if self.complete and not self.too_broad and self.doc_ids is not None else None


def store_capabilities(store: Any) -> FrozenSet[str]:
    """What ``store`` declares it can do; empty when it declares nothing readable."""
    try:
        caps = store.capabilities()
    except Exception:
        return frozenset()
    return frozenset(caps) if isinstance(caps, (set, frozenset)) else frozenset()


def _catalog_complete(mark: Any) -> bool:
    """Whether the stamp pass's mark (``documents_stamped``) says every chunk of the source has document identity.

    Chunks added by hand don't count (they never match a path or date filter).
    A source the pass has not finished, or whose mark predates the count,
    may still hold legacy chunks.
    """
    if not isinstance(mark, dict) or mark.get("done") is not True:
        return False
    legacy = mark.get("legacy")
    return isinstance(legacy, int) and not isinstance(legacy, bool) and legacy == 0


def _repair_pending(mark: Any) -> bool:
    """Whether the source's rows may be out of step with its chunks.

    A failed catalog write marked them for a repair (``repair``), or a job
    changing the chunks is running or failed before it ended (``writing``).
    """
    return isinstance(mark, dict) and (mark.get("repair") is True or mark.get("writing") is True)


class DocumentLookup(NamedTuple):
    """What a source's catalog answers for a filter (:func:`lookup_documents`).

    Attributes:
        ids: The documents inside the filter; empty when ``too_broad``.
        complete: The source is known to hold no legacy chunk (its stamp pass
            finished leaving none), so the catalog covers every chunk.
        too_broad: The filter's name matches more than ``MAX_NAME_DOCUMENTS``
            documents (D46).
    """

    ids: FrozenSet[str]
    complete: bool
    too_broad: bool = False


def lookup_documents(source_id: str, flt: DocumentFilter) -> Optional[DocumentLookup]:
    """The source's documents inside ``flt`` from its catalog, and whether the catalog covers every chunk.

    A filter with a name reads at most ``MAX_NAME_DOCUMENTS + 1`` ids: one
    more than the limit means the name is too broad (D46), and then no id is
    returned, never a part of the list. The filter's other parts (ids, path,
    dates) count before that limit.

    Args:
        source_id: The source.
        flt: The filter.

    Returns:
        DocumentLookup | None: ``(ids, complete, too_broad)``; ``None`` when
        the source has no catalog rows (chunks written before document
        identity) or the lookup failed, so the caller filters on chunk
        metadata instead. ``None`` too while a failed catalog write waits for
        its repair, or while a sync or re-ingest that changes the chunks has
        not ended cleanly: the rows may then name paths and dates the chunks
        no longer have.
    """
    from sqlalchemy import text

    from docsgpt.storage.db.session import db_readonly

    try:
        source_uuid = str(uuid.UUID(str(source_id)))
    except ValueError:
        return None
    where = ["source_id = CAST(:sid AS uuid)"]
    params: Dict[str, Any] = {"sid": source_uuid}
    if flt.doc_ids:
        where.append("id = ANY(CAST(:doc_ids AS uuid[]))")
        params["doc_ids"] = sorted(flt.doc_ids)
    limit = ""
    if flt.name_contains:
        where.append(name_clause(flt.name_terms, params))
        limit = f" LIMIT {MAX_NAME_DOCUMENTS + 1}"
    if flt.path_prefix:
        escaped = flt.path_prefix.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where.append("lower(path) LIKE :pattern ESCAPE '\\'")
        params["pattern"] = f"{escaped}%"
    where += _date_conditions(flt, params)
    try:
        with db_readonly() as conn:
            row = conn.execute(
                text(
                    "SELECT EXISTS (SELECT 1 FROM source_documents WHERE source_id = CAST(:sid AS uuid)) AS cataloged, "
                    f"ARRAY(SELECT id::text FROM source_documents WHERE {' AND '.join(where)}{limit}) AS ids, "
                    "(SELECT metadata -> 'documents_stamped' FROM sources WHERE id = CAST(:sid AS uuid)) AS stamped"
                ),
                params,
            ).one()
    except Exception:
        logger.warning("document filter lookup failed for %s; filtering on chunk metadata", source_id, exc_info=True)
        return None
    if not row.cataloged or _repair_pending(row.stamped):
        return None
    ids = frozenset(row.ids or ())
    complete = _catalog_complete(row.stamped)
    if limit and len(ids) > MAX_NAME_DOCUMENTS:
        return DocumentLookup(frozenset(), complete, True)
    return DocumentLookup(ids, complete)


def _date_conditions(flt: DocumentFilter, params: Dict[str, Any]) -> list[str]:
    """The SQL conditions of ``flt``'s date range on a catalog row, its origin day in UTC; parameters go in ``params``."""
    day = "(COALESCE(origin_modified_at, origin_created_at) AT TIME ZONE 'UTC')::date"
    conditions = []
    if flt.date_from:
        conditions.append(f"{day} >= CAST(:date_from AS date)")
        params["date_from"] = flt.date_from.isoformat()
    if flt.date_to:
        conditions.append(f"{day} <= CAST(:date_to AS date)")
        params["date_to"] = flt.date_to.isoformat()
    return conditions


def _dated_while_pending(source_id: str, flt: DocumentFilter) -> FrozenSet[str]:
    """While a repair or a write is pending, the source's documents whose catalog row is dated inside ``flt``'s range.

    A date that only the document's file carries (an Office or EPUB property
    date) is on its row, never on its chunks, so a filter on chunk metadata
    alone (what :func:`lookup_documents` leaves while the rows may be out of
    step) would drop every chunk of such a document. The rows' dates may be
    a sync behind then, which is closer than no date.

    Args:
        source_id: The source.
        flt: The filter.

    Returns:
        frozenset: The ids; empty when the filter has no date, no repair or
        write is pending, the source has no catalog rows, or the read failed.
    """
    from sqlalchemy import text

    from docsgpt.storage.db.session import db_readonly

    params: Dict[str, Any] = {}
    dates = _date_conditions(flt, params)
    if not dates:
        return frozenset()
    try:
        params["sid"] = str(uuid.UUID(str(source_id)))
        with db_readonly() as conn:
            row = conn.execute(
                text(
                    "SELECT (SELECT metadata -> 'documents_stamped' FROM sources WHERE id = CAST(:sid AS uuid)) "
                    "AS stamped, ARRAY(SELECT id::text FROM source_documents "
                    f"WHERE source_id = CAST(:sid AS uuid) AND {' AND '.join(dates)}) AS ids"
                ),
                params,
            ).one()
    except Exception:
        logger.debug("dated document lookup failed for %s", source_id, exc_info=True)
        return frozenset()
    return frozenset(row.ids or ()) if _repair_pending(row.stamped) else frozenset()


class NameRow(NamedTuple):
    """A cataloged document's names, as the automatic name lookup checks them (D48)."""

    id: str
    title: Optional[str]
    filename: Optional[str]
    path: Optional[str]


def name_candidates(
    source_id: str, terms: Sequence[str], limit: int,
) -> Optional[Dict[str, Tuple[NameRow, ...]]]:
    """For each term, the source's documents whose names contain it (D41), in one round trip.

    The automatic name lookup (D48) reads this; only a catalog that covers
    every chunk answers, since a document missing from it could not be
    searched by id.

    Args:
        source_id: The source.
        terms: Terms with the name separators removed, in any case, each
            matched as one word (:func:`name_clause`).
        limit: Most documents read per term; reading ``limit`` tells the
            caller the term may match more.

    Returns:
        dict | None: ``{lowercased term: rows}``, at most ``limit`` rows per
        term in no set order; ``None`` when the source's catalog may not
        cover every chunk (stamp pass not finished, legacy chunks, a repair
        or a write pending), when it is not a source id, or when the query
        failed.
    """
    from sqlalchemy import text

    from docsgpt.storage.db.session import db_readonly

    unique: Dict[str, str] = {}
    for term in terms:
        if term:
            unique.setdefault(term.lower(), term)
    terms = list(unique.values())
    try:
        source_uuid = str(uuid.UUID(str(source_id)))
    except ValueError:
        return None
    if not terms:
        return {}
    params: Dict[str, Any] = {"sid": source_uuid}
    columns = []
    for index, term in enumerate(terms):
        clause = name_clause((term,), params, prefix=f"term{index}")
        columns.append(
            "(SELECT coalesce(jsonb_agg(jsonb_build_array(id::text, title, filename, path)), '[]'::jsonb) "
            "FROM (SELECT id, title, filename, path FROM source_documents "
            f"WHERE source_id = CAST(:sid AS uuid) AND {clause} LIMIT {int(limit)}) AS found) AS term_{index}"
        )
    try:
        with db_readonly() as conn:
            row = conn.execute(
                text(
                    "SELECT (SELECT metadata -> 'documents_stamped' FROM sources WHERE id = CAST(:sid AS uuid)) "
                    f"AS stamped, {', '.join(columns)}"
                ),
                params,
            ).one()
    except Exception:
        logger.warning("name lookup failed for %s; searching without it", source_id, exc_info=True)
        return None
    # A source with no rows has nothing to find; the stamp mark alone decides whether the catalog is whole.
    if _repair_pending(row.stamped) or not _catalog_complete(row.stamped):
        return None
    return {
        term.lower(): tuple(NameRow(*found) for found in (getattr(row, f"term_{index}") or ()))
        for index, term in enumerate(terms)
    }


def resolve_document_ids(source_id: str, flt: DocumentFilter) -> Optional[FrozenSet[str]]:
    """The ids of the source's documents inside ``flt``, from its document catalog.

    Args:
        source_id: The source.
        flt: The filter.

    Returns:
        frozenset | None: The ids, or ``None`` when the source has no catalog
        rows or the lookup failed (:func:`lookup_documents`). Empty for a
        name that is too broad, which only :func:`lookup_documents` tells
        from a name no document has.
    """
    found = lookup_documents(source_id, flt)
    return found.ids if found is not None else None


def _dated_by_row(flt: DocumentFilter, dated: FrozenSet[str]) -> Callable[[Dict[str, Any]], bool]:
    """``flt`` on chunk metadata, where a chunk with no date of its own takes its document's row's date.

    Args:
        flt: The filter, with a date.
        dated: The documents whose row's date is inside the filter's range.

    Returns:
        callable: The post-filter on a hit's metadata.
    """
    undated = replace(flt, date_from=None, date_to=None)

    def keep(metadata: Dict[str, Any]) -> bool:
        if flt.matches(metadata):
            return True
        return origin_day(metadata) is None and document_id_of(metadata) in dated and undated.matches(metadata)

    return keep


def filter_scope(
    flt: Optional[DocumentFilter], source_id: str, capabilities: FrozenSet[str],
) -> Optional[FilterScope]:
    """How the search of ``source_id`` applies ``flt``; ``None`` without a filter.

    A name, path or date resolves to documents in the catalog. The store
    applies them only when the source holds no legacy chunk; otherwise the
    search is fetched wider and filtered after, keeping the cataloged
    documents and the legacy chunks whose own metadata matches (a chunk added
    by hand matches only through its document). A name that matches too many
    documents (D46) gives a scope that is ``too_broad`` and keeps nothing.
    While a catalog write is pending the filter reads chunk metadata, and a
    chunk with no date of its own is dated by its document's row.

    Args:
        flt: The search's filter.
        source_id: The source searched.
        capabilities: What its store declares (:func:`store_capabilities`).

    Returns:
        FilterScope | None: The scope.
    """
    if flt is None or not flt.active:
        return None
    if not flt.needs_catalog:
        doc_ids = flt.doc_ids
        return FilterScope(
            doc_ids, FILTERED_SEARCH in capabilities, lambda metadata: document_id_of(metadata) in doc_ids,
        )
    found = lookup_documents(source_id, flt)
    if found is None:
        dated = _dated_while_pending(source_id, flt)
        return FilterScope(None, False, _dated_by_row(flt, dated) if dated else flt.matches)
    ids, complete, too_broad = found
    if too_broad:
        return FilterScope(ids, False, lambda metadata: False, legacy=not complete, complete=complete, too_broad=True)
    if complete:
        return FilterScope(
            ids, FILTERED_SEARCH in capabilities, lambda metadata: document_id_of(metadata) in ids, complete=True,
        )

    def keep(metadata: Dict[str, Any]) -> bool:
        doc_id = document_id_of(metadata)
        if doc_id is not None:
            return doc_id in ids
        return not is_manual_chunk(metadata) and flt.matches(metadata)

    return FilterScope(ids, False, keep, legacy=True)


def hit_metadata(hit: Any) -> Dict[str, Any]:
    """A search hit's metadata, whatever its shape (``Document``, ``(doc, score)``, dict)."""
    if isinstance(hit, tuple) and hit:
        hit = hit[0]
    metadata = getattr(hit, "metadata", None)
    if metadata is None and isinstance(hit, dict):
        metadata = hit.get("metadata")
    return metadata if isinstance(metadata, dict) else {}


def hit_key(hit: Any) -> Tuple[Any, Any, Any]:
    """A search hit's chunk identity, whatever its shape: its metadata's ``source``, document id and text.

    The same chunk found by two searches of one source has the same key, so
    hybrid fusion and the name lookup (D48) see it once. The document id
    keeps apart two documents with the same text and no ``source`` (a chunk
    added through the API may have none); a legacy chunk without an id keys
    on ``source`` and text as before.

    Args:
        hit: A ``Document``, a ``(doc, score)`` pair or a dict.

    Returns:
        tuple: ``(source, document id or "", text)``.
    """
    if isinstance(hit, tuple) and hit:
        hit = hit[0]
    if hasattr(hit, "page_content") and hasattr(hit, "metadata"):
        content = hit.page_content
        metadata = hit.metadata or {}
    else:
        content = hit.get("text", hit.get("page_content", ""))
        metadata = hit.get("metadata") or {}
    return (metadata.get("source", ""), document_id_of(metadata) or "", content)


def keep_hits(hits: Iterable[Any], scope: FilterScope) -> list:
    """The hits inside ``scope``'s post-filter, in order."""
    return [hit for hit in hits if scope.keep(hit_metadata(hit))]

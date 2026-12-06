"""Document filters for retrieval (D28): by document, by path prefix, by origin date.

A filter names documents, so it is resolved against the source's document
catalog (``source_documents``, M03) into a set of document ids, and the search
asks the store for chunks of those documents only. A store that declares the
``filtered_search`` capability applies that set in its query (pgvector and
Qdrant) or exactly in process (FAISS), so the top k are the best matches inside
the filter. Any other store, and a source with no catalog yet (chunks written
before document identity), is searched with a wider pool and the hits are
filtered afterwards; the retriever reports those sources
(``last_filter_after``) so the caller can say the filter ran after the search.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Callable, Dict, FrozenSet, Iterable, Optional

from docsgpt.retriever.labels import document_id_of, origin_day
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
            return date.fromisoformat(raw[:10]) if len(raw) >= 10 else date.fromisoformat(raw)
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


@dataclass(frozen=True)
class DocumentFilter:
    """What a search is narrowed to; an empty filter narrows nothing.

    Attributes:
        doc_ids: Documents by id (the ``doc_id`` a search result shows).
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

    @classmethod
    def parse(
        cls,
        doc_ids: Any = None,
        path_prefix: Any = None,
        date_from: Any = None,
        date_to: Any = None,
    ) -> "DocumentFilter":
        """Build a filter from tool or API arguments.

        Args:
            doc_ids: A list of document ids (one id as a string is accepted).
            path_prefix: A path in the source; ``\\`` and a leading ``/`` are
                normalised, a trailing ``/`` keeps its folder meaning.
            date_from: First origin day, ``YYYY-MM-DD``.
            date_to: Last origin day, ``YYYY-MM-DD``.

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
        return cls(frozenset(ids), prefix, start, end)

    @property
    def active(self) -> bool:
        """Whether the filter narrows anything."""
        return bool(self.doc_ids or self.path_prefix or self.date_from or self.date_to)

    @property
    def needs_catalog(self) -> bool:
        """Whether resolving it reads the document catalog (a path or a date)."""
        return bool(self.path_prefix or self.date_from or self.date_to)

    def describe(self) -> str:
        """The filter in words for a tool result, e.g. ``in path 'src/' dated 2026-01-01 to 2026-03-31``."""
        parts = []
        if self.doc_ids:
            parts.append(f"in the {len(self.doc_ids)} given document{'s' if len(self.doc_ids) != 1 else ''}")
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

        The reference for a source without a document catalog: its path from
        :func:`chunk_path`, its date as the citation reads it.

        Args:
            metadata: The chunk's metadata.

        Returns:
            bool: True when every part of the filter holds.
        """
        metadata = metadata if isinstance(metadata, dict) else {}
        if self.doc_ids and document_id_of(metadata) not in self.doc_ids:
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
    """

    doc_ids: Optional[FrozenSet[str]]
    in_store: bool
    keep: Callable[[Dict[str, Any]], bool]
    legacy: bool = False

    @property
    def empty(self) -> bool:
        """Whether nothing of the source can be inside the filter: no cataloged document and no legacy chunk."""
        return self.doc_ids is not None and not self.doc_ids and not self.legacy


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


def lookup_documents(source_id: str, flt: DocumentFilter) -> Optional[tuple]:
    """The source's documents inside ``flt`` from its catalog, and whether the catalog covers every chunk.

    Args:
        source_id: The source.
        flt: The filter; only its path and dates are read here.

    Returns:
        tuple | None: ``(ids, complete)``: the ids (∩ ``flt.doc_ids``) and
        whether the source is known to hold no legacy chunk (its stamp pass
        finished leaving none); ``None`` when the source has no catalog rows
        (chunks written before document identity) or the lookup failed, so
        the caller filters on chunk metadata instead. ``None`` too while a
        failed catalog write waits for its repair, or while a sync or
        re-ingest that changes the chunks has not ended cleanly: the rows may
        then name paths and dates the chunks no longer have.
    """
    from sqlalchemy import text

    from docsgpt.storage.db.session import db_readonly

    try:
        source_uuid = str(uuid.UUID(str(source_id)))
    except ValueError:
        return None
    where = ["source_id = CAST(:sid AS uuid)"]
    params: Dict[str, Any] = {"sid": source_uuid}
    if flt.path_prefix:
        escaped = flt.path_prefix.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where.append("lower(path) LIKE :pattern ESCAPE '\\'")
        params["pattern"] = f"{escaped}%"
    day = "(COALESCE(origin_modified_at, origin_created_at) AT TIME ZONE 'UTC')::date"
    if flt.date_from:
        where.append(f"{day} >= CAST(:date_from AS date)")
        params["date_from"] = flt.date_from.isoformat()
    if flt.date_to:
        where.append(f"{day} <= CAST(:date_to AS date)")
        params["date_to"] = flt.date_to.isoformat()
    try:
        with db_readonly() as conn:
            row = conn.execute(
                text(
                    "SELECT EXISTS (SELECT 1 FROM source_documents WHERE source_id = CAST(:sid AS uuid)) AS cataloged, "
                    f"ARRAY(SELECT id::text FROM source_documents WHERE {' AND '.join(where)}) AS ids, "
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
    return (ids & flt.doc_ids if flt.doc_ids else ids), _catalog_complete(row.stamped)


def resolve_document_ids(source_id: str, flt: DocumentFilter) -> Optional[FrozenSet[str]]:
    """The ids of the source's documents inside ``flt``, from its document catalog.

    Args:
        source_id: The source.
        flt: The filter; only its path and dates are read here.

    Returns:
        frozenset | None: The ids, or ``None`` when the source has no catalog
        rows or the lookup failed (:func:`lookup_documents`).
    """
    found = lookup_documents(source_id, flt)
    return found[0] if found is not None else None


def filter_scope(
    flt: Optional[DocumentFilter], source_id: str, capabilities: FrozenSet[str],
) -> Optional[FilterScope]:
    """How the search of ``source_id`` applies ``flt``; ``None`` without a filter.

    A path or date resolves to documents in the catalog. The store applies
    them only when the source holds no legacy chunk; otherwise the search is
    fetched wider and filtered after, keeping the cataloged documents and the
    legacy chunks whose own metadata matches (a chunk added by hand matches
    only through its document).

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
        return FilterScope(None, False, flt.matches)
    ids, complete = found
    if complete:
        return FilterScope(ids, FILTERED_SEARCH in capabilities, lambda metadata: document_id_of(metadata) in ids)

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


def keep_hits(hits: Iterable[Any], scope: FilterScope) -> list:
    """The hits inside ``scope``'s post-filter, in order."""
    return [hit for hit in hits if scope.keep(hit_metadata(hit))]

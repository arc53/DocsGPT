"""Shared chunk-label derivation for retrievers.

A retrieved chunk reaches the model, the citation and the retrieval test
through the labels made here, so every path shows the same title and the same
allowlisted facts (D27): the document's title, its origin date, its author and
where in it the chunk sits. Its link is added by the source's attribution
(``connectors.attribution``), only while the source shows links.
"""

from __future__ import annotations

import email.utils
import math
import os
import uuid
from datetime import date, datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

#: The title of a chunk whose document has neither a title nor a file name.
UNTITLED = "Untitled"

#: The upstream dates older loaders stored on chunks, best first, each with
#: the catalog column it stands for. A document whose chunks carry no origin
#: date of their own gets the first readable one in its catalog row
#: (``document_identity.records_from_chunks``), so a date filter on the
#: catalog and one on chunk metadata match what the label shows.
LEGACY_DATE_KEYS: Tuple[Tuple[str, str], ...] = (
    ("last_modified", "origin_modified_at"),
    ("updated_at", "origin_modified_at"),
    ("published_at", "origin_created_at"),
    ("created_at", "origin_created_at"),
)

#: Chunk keys an origin date is read from, best first: the document's own
#: (M04), then the upstream dates older loaders stored on chunks.
DATE_KEYS = (
    "origin_modified_at",
    "origin_created_at",
    *(key for key, _ in LEGACY_DATE_KEYS),
)

#: Longest author label kept; a longer one is cut.
_AUTHOR_MAX = 200


def labels_from_metadata(
    metadata: Dict[str, Any], text: str, fallback_source: str
) -> Dict[str, str]:
    """Derive a chunk's citation labels from its metadata.

    Used by every retriever and the search tools so citation labels stay
    identical across them. The title is the document's own (``title``), never
    split on ``/``; without one it is the file name, else ``"Untitled"``,
    never the chunk text (findings 10 and 25). ``source`` falls back to
    ``fallback_source`` (the vectorstore/source id) when metadata carries none.

    Besides ``title``/``source``/``filename`` the result carries the chunk's
    identity, so a citation can find the chunk again: ``source_id`` (the source
    it belongs to: the store it was retrieved from, the metadata's only when no
    store id is given), ``doc_id`` (its document, D26; absent on a chunk
    stamped before document identity) and ``chunk_key`` (see :func:`chunk_key`).
    The allowlisted facts the model and the citation see (D27) follow when the
    chunk knows them: ``date`` (origin date, ``YYYY-MM-DD``), ``author`` and
    ``location`` (``p. 3``, ``§ Setup › Install``, ``12:04–12:51``). Retrieval
    drops the raw metadata after this point, so anything a citation needs has
    to be handed on here.

    Args:
        metadata: The stored chunk's metadata.
        text: The chunk's text.
        fallback_source: The id of the store the chunk was retrieved from.

    Returns:
        dict: ``title``, ``source``, ``filename``, ``source_id``, ``chunk_key``,
        and ``doc_id``, ``date``, ``author``, ``location`` when known.
    """
    metadata = metadata if isinstance(metadata, dict) else {}

    title = display_title(metadata)
    source = metadata.get("source") or fallback_source
    labels = {
        "title": title,
        "source": source,
        "filename": file_label(metadata) or title,
        # The store's id, not the chunk's own: chunk metadata can be written through the chunk API, and a
        # ``source_id`` in it would hand the citation (and the analytics keyed on it) another user's source.
        "source_id": normalize_source_id(fallback_source or metadata.get("source_id")),
        "chunk_key": chunk_key(text),
    }
    doc_id = document_id_of(metadata)
    if doc_id:
        labels["doc_id"] = doc_id
    for key, value in (
        ("date", origin_date(metadata)),
        ("author", author_of(metadata)),
        ("location", location_of(metadata)),
    ):
        if value:
            labels[key] = value
    return labels


def document_id_of(metadata: Dict[str, Any]) -> Optional[str]:
    """The chunk's document id (M03) as a canonical UUID, or ``None`` for a legacy chunk.

    Chunk metadata can be written through the chunk API, so anything but a
    UUID is ignored: the id is shown to the model and sent back by citations.

    Args:
        metadata: The chunk's metadata.

    Returns:
        str | None: The id.
    """
    value = metadata.get("doc_id") if isinstance(metadata, dict) else None
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return str(uuid.UUID(value.strip()))
    except ValueError:
        return None


def _clean(value: Any) -> str:
    """``value`` as one trimmed line; ``""`` for ``None``, a blank, or anything but a string or number."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ""
    return " ".join(str(value).split())


def file_label(metadata: Dict[str, Any]) -> str:
    """The chunk's file name: the last part of its ``filename``, ``file_name``, ``path`` or ``source``.

    Args:
        metadata: The chunk's metadata.

    Returns:
        str: The name, or ``""`` when the chunk names no file.
    """
    for key in ("filename", "file_name", "path", "source"):
        value = metadata.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        name = os.path.basename(value.rstrip("/")) or value
        if name.strip():
            return name
    return ""


def display_title(metadata: Dict[str, Any]) -> str:
    """The title a citation shows: the document's title, else its file name, else ``"Untitled"``.

    A title is a name, not a path: ``API / Authentication`` stays whole. A
    stored ``null`` or blank title counts as none.

    Args:
        metadata: The chunk's metadata.

    Returns:
        str: The title; never empty, never ``"None"``.
    """
    metadata = metadata if isinstance(metadata, dict) else {}
    for key in ("title", "post_title"):
        value = metadata.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            value = str(value)
        if isinstance(value, str) and value.strip():
            return value
    return file_label(metadata) or UNTITLED


def _as_date(value: Any) -> Optional[date]:
    """``value`` read as a calendar date (UTC), or ``None`` when it isn't one.

    Accepts a ``datetime``/``date``, an ISO 8601 string (``Z`` allowed) and an
    HTTP date (``Last-Modified``).
    """
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, date):
        return value
    elif isinstance(value, str) and value.strip():
        raw = value.strip()
        try:
            moment = datetime.fromisoformat(raw.replace("Z", "+00:00").replace("z", "+00:00"))
        except ValueError:
            try:
                moment = email.utils.parsedate_to_datetime(raw)
            except (TypeError, ValueError, IndexError):
                return None
            if moment is None:
                return None
    else:
        return None
    if moment.tzinfo is not None:
        try:
            moment = moment.astimezone(timezone.utc)
        except OverflowError:
            # A moment at the edge of the range (year 1 or 9999) whose UTC day isn't one.
            return None
    return moment.date()


def origin_date(metadata: Dict[str, Any]) -> Optional[str]:
    """The document's origin date as ``YYYY-MM-DD``: modified, else created, else an older loader's date.

    Args:
        metadata: The chunk's metadata.

    Returns:
        str | None: The date, or ``None`` when no key holds a readable one.
    """
    found = origin_day(metadata)
    return found.isoformat() if found else None


def origin_day(metadata: Dict[str, Any]) -> Optional[date]:
    """The first readable date of :data:`DATE_KEYS` in ``metadata``."""
    if not isinstance(metadata, dict):
        return None
    for key in DATE_KEYS:
        found = _as_date(metadata.get(key))
        if found is not None:
            return found
    return None


def author_of(metadata: Dict[str, Any]) -> Optional[str]:
    """The document's author (several joined by ``, ``), on one line and capped, or ``None``.

    Args:
        metadata: The chunk's metadata.

    Returns:
        str | None: The author label.
    """
    value = metadata.get("author") if isinstance(metadata, dict) else None
    if isinstance(value, (list, tuple)):
        value = ", ".join(name for name in (_clean(item) for item in value) if name)
    author = _clean(value)
    return author[:_AUTHOR_MAX] or None


def _number(value: Any) -> Optional[float]:
    """``value`` as a finite, non-negative number, or ``None``.

    ``loc`` is writable through the chunk API, so ``"inf"`` or ``"nan"`` can
    reach here; formatting one would raise and stop the source's retrieval.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except OverflowError:
            return None
        if math.isfinite(number) and number >= 0:
            return number
    return None


def _span(start: Any, end: Any, fmt) -> Tuple[Optional[str], bool]:
    """``(text, is_range)`` for a ``start``/``end`` pair formatted by ``fmt``; ``(None, False)`` without a start."""
    first, last = _number(start), _number(end)
    if first is None:
        return None, False
    if last is None or fmt(last) == fmt(first):
        return fmt(first), False
    return f"{fmt(first)}–{fmt(last)}", True


def _clock(seconds: float) -> str:
    """``m:ss``, or ``h:mm:ss`` from an hour on."""
    total = int(seconds)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def _whole(number: float) -> str:
    return str(int(number))


def _s3_key(metadata: Dict[str, Any]) -> Optional[str]:
    """An S3 object's key, for an S3 chunk (its document key or ``source`` is ``s3://…``); else ``None``."""
    for field in ("doc_key", "source"):
        value = metadata.get(field)
        if isinstance(value, str) and value.startswith("s3://"):
            path = metadata.get("path") or metadata.get("key")
            if isinstance(path, str) and path.strip():
                return path
            bucket_and_key = value[len("s3://"):]
            return bucket_and_key.partition("/")[2] or None
    return None


def location_of(metadata: Dict[str, Any]) -> Optional[str]:
    """Where in its document the chunk sits, from its ``loc`` (M05): pages, headings, a time range, a sheet.

    ``loc`` is read defensively: a missing or malformed one gives no location.
    An S3 object has no link, so its key leads the location.

    Args:
        metadata: The chunk's metadata.

    Returns:
        str | None: e.g. ``p. 3``, ``pp. 3–5``, ``§ Setup › Install``,
        ``12:04–12:51``, ``Q1, rows 2–40``; ``None`` when nothing is known.
    """
    if not isinstance(metadata, dict):
        return None
    parts: List[str] = []
    key = _s3_key(metadata)
    if key:
        parts.append(key)
    loc = metadata.get("loc")
    if isinstance(loc, dict):
        pages, many = _span(loc.get("page_start"), loc.get("page_end"), _whole)
        if pages:
            parts.append(f"pp. {pages}" if many else f"p. {pages}")
        headings = loc.get("heading_path")
        if isinstance(headings, (list, tuple)):
            names = [name for name in (_clean(item) for item in headings) if name]
            if names:
                parts.append("§ " + " › ".join(names))
        times, _ = _span(loc.get("t_start"), loc.get("t_end"), _clock)
        if times:
            parts.append(times)
        sheet = _clean(loc.get("sheet"))
        rows, many = _span(loc.get("row_start"), loc.get("row_end"), _whole)
        if sheet:
            parts.append(sheet)
        if rows:
            parts.append(f"rows {rows}" if many else f"row {rows}")
    return ", ".join(parts) or None


def chunk_key(text: Any) -> str:
    """Content key of a chunk: the MD5 of its UTF-8 text, as Postgres ``md5(text)``.

    The store's row id changes on every re-ingest, so a citation saved with a
    conversation would go stale the first time the source is rebuilt. The text
    does not, and Postgres can match the key with its own ``md5()`` without a
    schema change. A citation pairs it with the chunk's ``doc_id`` (D26), so
    identical text in two documents of one source opens the one cited.

    Args:
        text: The chunk's text; ``None`` hashes as the empty string.

    Returns:
        str: 32 lowercase hex characters.
    """
    from docsgpt.utils import get_hash

    return get_hash(str(text or ""))


def normalize_source_id(source_id: Any) -> str:
    """Strip the legacy index prefix a vectorstore id may still carry.

    Args:
        source_id: A source id, possibly ``docsgpt/indexes/<id>/``.

    Returns:
        str: The bare id, or ``""``.
    """
    return str(source_id or "").replace("docsgpt/indexes/", "").rstrip("/")


#: What the model is told about each retrieved chunk besides its text and
#: knowledge (D27), in order: ``(document key, prompt name)``. ``title`` is
#: rendered as ``<source>`` (the name a model cites by); ``url`` is on a
#: document only while its source shows links. Nothing else of a chunk's
#: metadata reaches a prompt.
PROMPT_FIELDS: Tuple[Tuple[str, str], ...] = (
    ("title", "source"),
    ("url", "url"),
    ("date", "date"),
    ("author", "author"),
    ("location", "location"),
)

#: The upstream-written fields the injection screen scores, as it scores chunk
#: text: a page's ``<meta>`` or a post's author sets them, not the owner, and a
#: location's ancestor headings, sheet name or object key are not in the
#: chunk's own text.
SCREENED_FIELDS = ("title", "author", "location")

#: Prompt-only key listing the fields a retrieval control withheld from the
#: prompt (the client keeps them; ``client_sources`` drops this key).
WITHHELD_FIELDS_KEY = "prompt_withheld"

#: Longest field value a prompt gets; a longer one is cut.
_PROMPT_FIELD_MAX = 300


def prompt_fields(doc: Dict[str, Any]) -> List[Tuple[str, str]]:
    """The allowlisted facts of a retrieved document the model sees, as ``(name, one-line value)`` pairs.

    The same list on the pre-fetch path (``format_docs_for_prompt``) and the
    search tool (D27). The title falls back to the file name; a field a
    retrieval control withheld (:data:`WITHHELD_FIELDS_KEY`) is left out, as
    is anything not on :data:`PROMPT_FIELDS`. Values are not quoted here:
    each renderer escapes them for its format.

    Args:
        doc: A retrieved document (the dict a retriever returns).

    Returns:
        list: ``(name, value)`` per known field, in :data:`PROMPT_FIELDS` order.
    """
    withheld = set(doc.get(WITHHELD_FIELDS_KEY) or ())
    fields: List[Tuple[str, str]] = []
    for key, name in PROMPT_FIELDS:
        if key in withheld:
            continue
        value = (doc.get("title") or doc.get("filename")) if key == "title" else doc.get(key)
        value = _clean(value)[:_PROMPT_FIELD_MAX]
        if value:
            fields.append((name, value))
    return fields


def title_withheld(doc: Dict[str, Any]) -> bool:
    """Whether a retrieval control withheld the document's title from the prompt (:data:`WITHHELD_FIELDS_KEY`).

    The ``filename`` label repeats the title when the chunk names no file, so
    a renderer that falls back to it must check this first.

    Args:
        doc: A retrieved document.

    Returns:
        bool: True when the title is withheld.
    """
    return "title" in set(doc.get(WITHHELD_FIELDS_KEY) or ())


def prompt_title(doc: Dict[str, Any]) -> str:
    """The name the model sees for a retrieved document: its screened title (else file name), else ``"Untitled"``.

    The ``source`` value of :func:`prompt_fields`, so a withheld title is left
    out together with its file-name fallback. The document keeps its labels for
    the client's citation.

    Args:
        doc: A retrieved document.

    Returns:
        str: The name, on one line.
    """
    return next((value for name, value in prompt_fields(doc) if name == "source"), "") or UNTITLED


def screened_values(doc: Dict[str, Any]) -> Iterable[Tuple[str, str]]:
    """``(field, one-line value)`` for each of :data:`SCREENED_FIELDS` the document carries.

    Args:
        doc: A retrieved document.

    Returns:
        The fields to score.
    """
    for key in SCREENED_FIELDS:
        value = _clean(doc.get(key))
        if value:
            yield key, value

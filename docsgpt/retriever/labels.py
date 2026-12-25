"""Shared chunk-label derivation for retrievers.

A retrieved chunk reaches the model, the citation and the retrieval test
through the labels made here, so every path shows the same title and the same
allowlisted facts (D27): the document's title, its path in its source (D54),
its origin date, its author and where in it the chunk sits. Its link is added
by the source's attribution (``connectors.attribution``), only while the
source shows links.
"""

from __future__ import annotations

import email.utils
import json
import math
import os
import re
import uuid
from datetime import date, datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

from docsgpt.security.encryption import keyed_digest
from docsgpt.storage.db.document_identity import normalize_relative_path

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


def source_label(metadata: Dict[str, Any], fallback_source: str) -> str:
    """Take only a string source, since a browser can coerce an array into a web address.

    Args:
        metadata: The chunk's original metadata.
        fallback_source: The id of the store the chunk was retrieved from.

    Returns:
        The chunk's source when it is a nonempty string, otherwise the store id.
    """
    value = metadata.get("source") if isinstance(metadata, dict) else None
    return value if isinstance(value, str) and value else fallback_source


def web_link(value: Any) -> Optional[str]:
    """Recognize HTTP(S) addresses regardless of scheme case, like the app and widget.

    Args:
        value: A chunk metadata field.

    Returns:
        The address with its original case, or None for a non-web value.
    """
    if isinstance(value, str):
        # NULs disappear from the wire and from persisted messages.
        address = value.replace("\x00", "").strip()
        if address.lower().startswith(("https://", "http://")):
            return address
    return None


def legacy_document_key(metadata: Dict[str, Any], source_id: str) -> Optional[str]:
    """Identify a legacy document before its address can be hidden by attribution.

    The key goes out with the citation even while the source hides its links,
    so it is made under the deployment's own key: a plain hash would let a
    reader confirm a guessed address.

    Args:
        metadata: Original chunk metadata or an older citation that kept its address.
        source_id: The normalized id of the source searched.

    Returns:
        An opaque key for an address-bearing document, or None for ordinary labels.
    """
    source = source_label(metadata, source_id)
    title = display_title(metadata)
    address = web_link(metadata.get("url")) or web_link(source) or web_link(metadata.get("link"))
    if not address and not web_link(title):
        return None
    identity = (source_id, source, title, address)
    return keyed_digest("docsgpt-legacy-document-v1", json.dumps(identity).encode())


def labels_from_metadata(
    metadata: Dict[str, Any], text: str, fallback_source: str
) -> Dict[str, Any]:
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
    A legacy document with an address also gets a ``legacy_doc_key`` before
    attribution can replace its labels. A pause preserves this opaque key
    even when the original address must stay out of the saved citation.
    The allowlisted facts the model and the citation see (D27) follow when the
    chunk knows them: ``date`` (origin date, ``YYYY-MM-DD``), ``author`` and
    ``location`` (``p. 3``, ``§ Setup › Install``, ``12:04–12:51``), with
    ``loc`` beside it: the parts the English location is worded from
    (:func:`locator_of`), for a client to word in its own language; the model
    never sees it (:data:`PROMPT_FIELDS`). So does
    ``path``, the document's path in its source (:func:`document_path`), which
    only the model sees (D54; ``connectors.attribution.PROMPT_ONLY_KEYS``).
    Retrieval drops the raw metadata after this point, so anything a citation
    or the prompt needs has to be handed on here.

    Args:
        metadata: The stored chunk's metadata.
        text: The chunk's text.
        fallback_source: The id of the store the chunk was retrieved from.

    Returns:
        dict: ``title``, ``source``, ``filename``, ``source_id``, ``chunk_key``,
        and ``doc_id`` or ``legacy_doc_key``, ``path``, ``date``, ``author``, ``location`` and ``loc`` when known.
    """
    metadata = metadata if isinstance(metadata, dict) else {}

    title = display_title(metadata)
    labels = {
        "title": title,
        "source": source_label(metadata, fallback_source),
        "filename": file_label(metadata) or title,
        # The store's id, not the chunk's own: chunk metadata can be written through the chunk API, and a
        # ``source_id`` in it would hand the citation (and the analytics keyed on it) another user's source.
        "source_id": normalize_source_id(fallback_source or metadata.get("source_id")),
        "chunk_key": chunk_key(text),
    }
    doc_id = document_id_of(metadata)
    if doc_id:
        labels["doc_id"] = doc_id
    elif legacy_key := legacy_document_key(metadata, labels["source_id"]):
        labels["legacy_doc_key"] = legacy_key
    locator = locator_of(metadata)
    for key, value in (
        ("path", document_path(metadata)),
        ("date", origin_date(metadata)),
        ("author", author_of(metadata)),
        ("location", location_text(locator)),
        ("loc", locator),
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


#: Where an upload's chunks used to say their file was stored: the upload
#: folder (and the indexes beside it) of the oldest installs, relative to the
#: app (``inputs/<user>/<job>/<file>``), or the same under ``application/``.
_STORAGE_ROOTS = ("inputs", "indexes")

#: The first folder of an absolute path that is a machine's, not a source's: a
#: worker's temp directory (``/tmp``, macOS ``/var/folders``) or an install's
#: data directory. A wiki's older chunks name a page ``/guide/setup.md``, which
#: is no machine path, so an absolute path alone is not enough.
_SYSTEM_ROOTS = frozenset({
    "app", "data", "home", "mnt", "opt", "private", "root", "srv", "temp", "tmp", "users", "usr", "var", "volumes",
})

#: A Windows path that starts with its drive (``C:`` and a slash or backslash).
_DRIVE = re.compile(r"^[A-Za-z]:[\\/]")


def _legacy_upload_path(parts: List[str]) -> bool:
    """Whether a relative path's parts have the old upload folder's layout (:data:`_STORAGE_ROOTS`).

    The folder, then at least a user and a job folder above the file
    (``inputs/<user>/<job>/<file>``), at the top or under ``application/``. A
    shorter path under a folder of that name is an upload's own folder.

    Args:
        parts: The normalised path, split on ``/``.

    Returns:
        bool: True for the old storage layout.
    """
    if parts[0] in _STORAGE_ROOTS:
        return len(parts) >= 4
    return parts[0] == "application" and len(parts) >= 5 and parts[1] in _STORAGE_ROOTS


def _stored_folder(source: Any) -> str:
    """The folder ``source`` names, when it is where a worker stored the file rather than a path in the source.

    A path on a drive, under a machine's folder (:data:`_SYSTEM_ROOTS`), or
    in the old upload folder's layout (:func:`_legacy_upload_path`) is a
    storage location. Any other path is the file's place in its source, and
    an address or ``s3://`` key is no folder. A wiki page's ``source`` is its
    tree path, which this cannot tell from a machine path (``/data/…``): a
    caller with the chunk's metadata skips wiki pages first.

    Args:
        source: A chunk's ``source``.

    Returns:
        str: The folder, normalised as :func:`normalize_relative_path` does; ``""`` otherwise.
    """
    if not isinstance(source, str) or "://" in source:
        return ""
    raw = source.strip()
    stored = normalize_relative_path(raw)
    parts = stored.split("/")
    absolute = raw.startswith(("/", "\\"))
    if not (_DRIVE.match(raw) or (absolute and parts[0].lower() in _SYSTEM_ROOTS) or _legacy_upload_path(parts)):
        return ""
    return stored.rpartition("/")[0]


def document_path(metadata: Dict[str, Any]) -> Optional[str]:
    """The document's path in its source, for the prompt (D54); ``None`` when the chunk has no such path.

    Read only from the identity the document contract stamps (``path``, the
    path its catalog row holds): an upload's original relative path, a web
    page's virtual path, a repository path, a connector's listing path, an S3
    key (never with its bucket), a wiki page's tree path. A web address is no
    path, and neither is a path stamped from where an old upload was stored (a
    worker's temp directory, the upload folder with its user and job ids):
    those are left out, never for a wiki page. A legacy chunk, stamped before
    identity, has none.

    Args:
        metadata: The chunk's metadata.

    Returns:
        str | None: The path on one line, with ``/`` separators and no ``.``/``..`` parts.
    """
    value = metadata.get("path") if isinstance(metadata, dict) else None
    if not isinstance(value, str) or "://" in value:
        return None
    path = _clean(normalize_relative_path(value))
    if not path:
        return None
    if metadata.get("page_id") is not None:
        # A wiki page: its ``source`` is the page's tree path, never where a file was stored.
        return path
    stored = _stored_folder(metadata.get("source"))
    if stored and (path == stored or path.startswith(stored + "/")):
        return None
    return path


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


#: The numeric parts of a chunk's ``loc`` its location is worded from.
_LOC_NUMBERS = ("page_start", "page_end", "t_start", "t_end", "row_start", "row_end")


def locator_of(metadata: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The parts :func:`location_of` words a chunk's location from, as data, for a client to word in its language.

    Only what the location shows, each read as :func:`location_of` reads it:
    the pages, time range and rows as finite, non-negative numbers, the
    heading trail and the sheet name as one-line text, and an S3 object's
    ``key``. Nothing else of the stored ``loc`` (writable through the chunk
    API) is kept, so the client words exactly the location the server would.

    Args:
        metadata: The chunk's metadata.

    Returns:
        dict | None: e.g. ``{"key": "reports/q1.pdf", "page_start": 2}``;
        ``None`` when the chunk has no location.
    """
    if not isinstance(metadata, dict):
        return None
    locator: Dict[str, Any] = {}
    key = _s3_key(metadata)
    if key:
        locator["key"] = key
    loc = metadata.get("loc")
    if isinstance(loc, dict):
        for name in _LOC_NUMBERS:
            number = _number(loc.get(name))
            if number is not None:
                locator[name] = int(number) if number.is_integer() else number
        headings = loc.get("heading_path")
        if isinstance(headings, (list, tuple)):
            names = [name for name in (_clean(item) for item in headings) if name]
            if names:
                locator["heading_path"] = names
        sheet = _clean(loc.get("sheet"))
        if sheet:
            locator["sheet"] = sheet
    return locator or None


def location_text(locator: Any) -> Optional[str]:
    """The English location a :func:`locator_of` locator words: the S3 key, pages, headings, a time range, a sheet.

    Args:
        locator: A locator; anything but a dict words nothing.

    Returns:
        str | None: e.g. ``p. 3``, ``pp. 3–5``, ``§ Setup › Install``,
        ``12:04–12:51``, ``Q1, rows 2–40``; ``None`` when nothing is known.
    """
    if not isinstance(locator, dict):
        return None
    parts: List[str] = []
    key = locator.get("key")
    if isinstance(key, str) and key:
        parts.append(key)
    pages, many = _span(locator.get("page_start"), locator.get("page_end"), _whole)
    if pages:
        parts.append(f"pp. {pages}" if many else f"p. {pages}")
    headings = locator.get("heading_path")
    if isinstance(headings, (list, tuple)):
        names = [name for name in (_clean(item) for item in headings) if name]
        if names:
            parts.append("§ " + " › ".join(names))
    times, _ = _span(locator.get("t_start"), locator.get("t_end"), _clock)
    if times:
        parts.append(times)
    sheet = _clean(locator.get("sheet"))
    if sheet:
        parts.append(sheet)
    rows, many = _span(locator.get("row_start"), locator.get("row_end"), _whole)
    if rows:
        parts.append(f"rows {rows}" if many else f"row {rows}")
    return ", ".join(parts) or None


def location_of(metadata: Dict[str, Any]) -> Optional[str]:
    """Where in its document the chunk sits, from its ``loc`` (M05): pages, headings, a time range, a sheet.

    ``loc`` is read defensively: a missing or malformed one gives no location.
    An S3 object has no link, so its key leads the location. The words are
    English, for the model; a client words the same parts in its own language
    from :func:`locator_of`.

    Args:
        metadata: The chunk's metadata.

    Returns:
        str | None: e.g. ``p. 3``, ``pp. 3–5``, ``§ Setup › Install``,
        ``12:04–12:51``, ``Q1, rows 2–40``; ``None`` when nothing is known.
    """
    return location_text(locator_of(metadata))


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
#: rendered as ``<source>`` (the name a model cites by); ``path`` is the
#: document's path in its source (D54), shown when it says more than the title
#: and file name; ``url`` is on a document only while its source shows links.
#: Nothing else of a chunk's metadata reaches a prompt.
PROMPT_FIELDS: Tuple[Tuple[str, str], ...] = (
    ("title", "source"),
    ("path", "path"),
    ("url", "url"),
    ("date", "date"),
    ("author", "author"),
    ("location", "location"),
)

#: The upstream-written fields the injection screen scores, as it scores chunk
#: text: a page's ``<meta>`` or a post's author sets them, not the owner, a
#: folder or file name is the uploader's or upstream's, and a location's
#: ancestor headings, sheet name or object key are not in the chunk's own text.
SCREENED_FIELDS = ("title", "path", "author", "location")

#: The labels a retrieval ``redact`` control masks on the document, for every
#: reader: the document's names, the screened ones that are no location, and
#: ``filename``, which repeats the title when the chunk names no file. Its
#: location (``source``, ``url``, ``location``, ``loc``) is how a reader opens
#: it and stays. ``path`` is prompt-only (``client_sources`` drops it) but is
#: masked with the names: the prompt hides a path that repeats the title or file
#: name (:func:`_prompt_path`), and masked alike it still does, where a raw path
#: beside a masked title would come back into the header.
REDACTED_FIELDS = (*(f for f in SCREENED_FIELDS if f != "location"), "filename")

#: Prompt-only key listing the fields a retrieval control withheld from the
#: prompt (the client keeps them; ``client_sources`` drops this key).
WITHHELD_FIELDS_KEY = "prompt_withheld"

#: Longest field value a prompt gets; a longer one is cut.
_PROMPT_FIELD_MAX = 300


def _prompt_path(doc: Dict[str, Any]) -> str:
    """The document's path as the prompt would show it, or ``""`` when it adds nothing to the other fields.

    A path that is the title or the file name (a file at the top of its
    source) says nothing new, and neither does an S3 key the location already
    leads with. Whether a field is withheld plays no part, so the path the
    screen scores (:func:`screened_values`) is the one the prompt can show.
    """
    path = _clean(doc.get("path"))
    if not path or "://" in path:
        return ""
    location = _clean(doc.get("location"))
    if path in (_clean(doc.get("title")), _clean(doc.get("filename"))) or (
        location == path or location.startswith(path + ", ")
    ):
        return ""
    return path


def prompt_fields(doc: Dict[str, Any]) -> List[Tuple[str, str]]:
    """The allowlisted facts of a retrieved document the model sees, as ``(name, one-line value)`` pairs.

    The same list on the pre-fetch path (``format_docs_for_prompt``) and the
    search tool (D27). The title falls back to the file name. The path (D54)
    is shown when it adds something (:func:`_prompt_path`) and never without
    the title: it names the file, so a withheld title takes it along. A field
    a retrieval control withheld (:data:`WITHHELD_FIELDS_KEY`) is left out, as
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
        if key in withheld or (key == "path" and "title" in withheld):
            continue
        if key == "title":
            value = doc.get("title") or doc.get("filename")
        elif key == "path":
            value = _prompt_path(doc)
        else:
            value = doc.get(key)
        value = _clean(value)[:_PROMPT_FIELD_MAX]
        if value:
            fields.append((name, value))
    return fields


def title_withheld(doc: Dict[str, Any]) -> bool:
    """Whether a retrieval control withheld the document's title from the prompt (:data:`WITHHELD_FIELDS_KEY`).

    The ``filename`` label repeats the title when the chunk names no file, so
    a renderer that falls back to it must check this first; the ``path``
    names the file too, and :func:`prompt_fields` leaves it out with the title.

    Args:
        doc: A retrieved document.

    Returns:
        bool: True when the title is withheld.
    """
    return "title" in set(doc.get(WITHHELD_FIELDS_KEY) or ())


def without_withheld_fields(doc: Dict[str, Any]) -> Dict[str, Any]:
    """The document without the labels a retrieval control withheld (:data:`WITHHELD_FIELDS_KEY`).

    For a document a workflow step's template prints: a template can read any
    key. Every label but the date and the author names the file or a place in
    it, so one withheld takes the file's other names and ``loc`` along.

    Args:
        doc: A retrieved document.

    Returns:
        dict: ``doc`` itself when nothing is withheld, else a copy without the withheld labels.
    """
    withheld = set(doc.get(WITHHELD_FIELDS_KEY) or ())
    if withheld - {"date", "author"}:
        withheld |= {"path", "filename", "source", "loc"}
    return {key: value for key, value in doc.items() if key not in withheld} if withheld else doc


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

    The path is scored only when the prompt would show it (:func:`_prompt_path`):
    one that is the title or the file name adds no text to score.

    Args:
        doc: A retrieved document.

    Returns:
        The fields to score.
    """
    for key in SCREENED_FIELDS:
        value = _prompt_path(doc) if key == "path" else _clean(doc.get(key))
        if value:
            yield key, value


#: The ``kind`` of a retrieved entry that lists files rather than quotes a passage (the hybrid
#: retriever's answer to a list question, ``docsgpt.retriever.catalogue``).
FILE_LIST_KIND = "catalogue"


def is_file_list(doc: Any) -> bool:
    """Whether a retrieved entry is a list of files: shown to the model without a citation number, never a source.

    Args:
        doc: A retrieved entry.

    Returns:
        bool: True for a file list.
    """
    return isinstance(doc, dict) and doc.get("kind") == FILE_LIST_KIND

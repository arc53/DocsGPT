"""Document identity: what one original document of a source is, wherever its chunks are stored.

A source is a collection; a *document* is one thing in it as its origin
knows it (an uploaded file, a web page, a GitHub file, a Reddit post, a
Linear issue, a connector item, a wiki page). Each document has:

* a ``doc_key``, the origin's identity key for it (one normaliser per origin
  below), unique within its source;
* a ``doc_id``, ``uuid5(DOCUMENT_ID_NAMESPACE, "<source id>:<doc_key>")``.
  Derived, so a writer never looks it up and a retry, a rebuild or a
  re-ingest writes the same id. A document whose key changes (an upload
  renamed on disk) is a new document.

Every chunk of a document carries ``doc_id``, ``doc_key``, ``path``,
``filename``, ``title`` and, when there is one, ``url`` (:data:`CHUNK_FIELDS`),
each with one meaning. ``source`` keeps the value it always had (the stored
path or address) for readers that predate these fields; it is deprecated
for anything new. The document's catalog row is in ``source_documents``
(``docsgpt/storage/db/repositories/source_documents.py``), built here from
the stamped chunks (:func:`records_from_chunks`).

Everything here is pure: no database, no storage.
"""

from __future__ import annotations

import datetime
import math
import unicodedata
import uuid
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional
from urllib.parse import urlsplit

# DO NOT CHANGE: every stored doc_id is derived from it.
DOCUMENT_ID_NAMESPACE = uuid.UUID("9f574fc1-b76c-451b-9e1c-7e4d82a113fa")

#: The identity fields every chunk of a document carries (``url`` only when the document has one).
CHUNK_FIELDS = ("doc_id", "doc_key", "path", "filename", "title", "url")

#: ``linear_key`` kinds.
LINEAR_KINDS = ("issue", "doc")


def document_id(source_id: Any, doc_key: str) -> uuid.UUID:
    """The id of the document ``doc_key`` of ``source_id``.

    Args:
        source_id: The source's id, as a UUID or in any spelling of one.
        doc_key: The document's key (one of the ``*_key`` functions below).

    Returns:
        ``uuid5(DOCUMENT_ID_NAMESPACE, "<canonical source id>:<doc_key>")``.

    Raises:
        ValueError: ``source_id`` is no UUID, or ``doc_key`` is empty.
    """
    source = uuid.UUID(str(source_id))
    if not isinstance(doc_key, str) or not doc_key:
        raise ValueError("A document needs a key")
    return uuid.uuid5(DOCUMENT_ID_NAMESPACE, f"{source}:{doc_key}")


def _required(value: Any, what: str) -> str:
    """``value`` as a stripped string; ValueError when that is empty."""
    text = str(value).strip() if value is not None else ""
    if not text:
        raise ValueError(f"A document key needs {what}")
    return text


def _path_parts(path: str) -> List[str]:
    """A relative path's parts: ``\\`` counts as ``/``; empty, ``.`` and ``..`` parts are dropped."""
    return [part for part in path.replace("\\", "/").split("/") if part not in ("", ".", "..")]


def normalize_relative_path(path: Any) -> str:
    """A relative path as the ``/``-joined parts :func:`_path_parts` keeps (``""`` when none)."""
    return "/".join(_path_parts(path)) if isinstance(path, str) else ""


def upload_key(path: Any) -> str:
    """The key of an uploaded file, archive member or promoted attachment: its original relative path.

    The path the client sent (or the member's path in its archive), never the
    hashed name it is stored under. Normalised to Unicode NFC, so one file
    keys the same whichever system uploaded it (macOS sends names decomposed).

    Raises:
        ValueError: No path is left once empty, ``.`` and ``..`` parts are dropped.
    """
    key = unicodedata.normalize("NFC", normalize_relative_path(path))
    if not key:
        raise ValueError("A document key needs a path")
    return key


def url_key(url: Any) -> str:
    """The key of a web page: scheme, host, path and sorted query; fragment and credentials dropped.

    The scheme and host are lower-cased (the host in its ASCII form), a port
    is kept unless it is the scheme's own, the path is percent-encoded one
    way with dot segments resolved (``/`` when empty), and the query's
    ``&``-separated pairs are sorted. Two hosts serving one path are two
    documents; so are ``http`` and ``https``. A trailing slash is the path's.

    Raises:
        ValueError: The address has no host, or a bad port.
    """
    from docsgpt.parser.remote.page_content import (
        ascii_host,
        host_with_port,
        normalize_percent_encoding,
        normalized_path,
    )

    parts = urlsplit(_required(url, "an address"))
    if not parts.scheme or not parts.hostname:
        raise ValueError("A web document's key needs an address with a host")
    host = host_with_port(parts, ascii_host(parts.hostname).rstrip("."))
    key = f"{parts.scheme.lower()}://{host}{normalized_path(parts.path) or '/'}"
    pairs = sorted(normalize_percent_encoding(pair) for pair in parts.query.split("&") if pair)
    return f"{key}?{'&'.join(pairs)}" if pairs else key


def github_key(owner: Any, repo: Any, path: Any) -> str:
    """The key of a file in a GitHub repository: ``owner/repo:path`` (owner and repo lower-cased, as GitHub
    treats them; the path as git stores it).

    Only empty, ``.`` and ``..`` parts, which git never stores, are dropped: a
    name's spaces and backslashes are its own (``" notes.md"`` and ``notes.md``
    are two files).
    """
    parts = path.split("/") if isinstance(path, str) else []
    file_path = "/".join(part for part in parts if part not in ("", ".", ".."))
    if not file_path:
        raise ValueError("A document key needs a path")
    return f"{_required(owner, 'an owner').lower()}/{_required(repo, 'a repository').lower()}:{file_path}"


def s3_key(bucket: Any, key: Any) -> str:
    """The key of an S3 object: ``s3://bucket/key``, the object key exactly as S3 stores it.

    A leading ``/`` and surrounding spaces are part of an object's key
    (``/a.txt``, `` a.txt`` and ``a.txt`` are three objects), so none is dropped.
    """
    if not isinstance(key, str) or not key:
        raise ValueError("A document key needs an object key")
    return f"s3://{_required(bucket, 'a bucket')}/{key}"


def reddit_key(post_id: Any) -> str:
    """The key of a Reddit post: ``reddit:<post id>`` (the base-36 id, without the ``t3_`` kind prefix)."""
    post = _required(post_id, "a post id").lower()
    post = post[3:] if post.startswith("t3_") else post
    if not post:
        raise ValueError("A document key needs a post id")
    return f"reddit:{post}"


def linear_key(kind: str, item_id: Any) -> str:
    """The key of a Linear item: ``linear:issue:<id>`` or ``linear:doc:<id>``."""
    if kind not in LINEAR_KINDS:
        raise ValueError(f"A Linear document is one of {', '.join(LINEAR_KINDS)}")
    return f"linear:{kind}:{_required(item_id, 'an id')}"


def provider_item_key(item_id: Any) -> str:
    """The key of a connector item (Google Drive, SharePoint): the provider's item id, which survives moves."""
    return _required(item_id, "an item id")


def confluence_key(cloud_id: Any, space_key: Any, page_id: Any, attachment_id: Any = None) -> str:
    """The key of a Confluence page, ``cloud:space:page``, or of one of its attachments, ``…/attachment``."""
    key = f"{_required(cloud_id, 'a site')}:{_required(space_key, 'a space')}:{_required(page_id, 'a page')}"
    if attachment_id is not None:
        key = f"{key}/{_required(attachment_id, 'an attachment id')}"
    return key


def wiki_page_key(page_id: Any) -> str:
    """The key of a wiki page: its page UUID (canonical form).

    Raises:
        ValueError: ``page_id`` is no UUID.
    """
    return str(uuid.UUID(str(page_id)))


def stamp_chunk_metadata(
    metadata: Dict[str, Any],
    source_id: Any,
    doc_key: str,
    *,
    path: Optional[str],
    filename: Optional[str],
    title: Optional[str],
    url: Optional[str] = None,
) -> Dict[str, Any]:
    """Write a document's identity fields onto one chunk's (or parsed document's) metadata, in place.

    Args:
        metadata: The metadata to stamp; ``source`` and every other key are left as they are.
        source_id: The source the document belongs to (never a staging id).
        doc_key: The document's key.
        path: Its path as the user or upstream knows it (not a hashed storage name).
        filename: Its file name.
        title: Its title: the parser's or upstream's when there is one, else the file name.
        url: Its back-link, when it has one; the key is left unset otherwise.

    Returns:
        ``metadata``.
    """
    metadata["doc_id"] = str(document_id(source_id, doc_key))
    metadata["doc_key"] = doc_key
    metadata["path"] = path
    metadata["filename"] = filename
    metadata["title"] = title
    if url:
        metadata["url"] = url
    return metadata


@dataclass(frozen=True)
class DocumentRecord:
    """One document's catalog row as a writer gives it (``source_documents``, current revision).

    The row's ``id`` is derived (:func:`document_id`), ``indexed_at`` is the
    time its current revision (``content_hash``, ``version``) was first
    written, and ``custom`` is reserved: no writer sets it.
    """

    doc_key: str
    path: Optional[str] = None
    filename: Optional[str] = None
    title: Optional[str] = None
    url: Optional[str] = None
    upstream_id: Optional[str] = None
    media_type: Optional[str] = None
    content_hash: Optional[str] = None
    version: Optional[str] = None
    origin_created_at: Optional[datetime.datetime] = None
    origin_modified_at: Optional[datetime.datetime] = None
    author: Optional[str] = None
    fetched_at: Optional[datetime.datetime] = None
    parse: Optional[Dict[str, Any]] = None
    #: Not a column: whether this write indexed the document's text. ``False`` for a row written without
    #: that (the stamp pass, a metadata-only rewrite, a file a full rebuild carries unread): the row keeps
    #: its ``indexed_at``, and a row it creates has none.
    indexed: bool = True


#: The upstream facts (M04) a document's chunks carry beside its identity, each named as its catalog column.
FACT_FIELDS = ("upstream_id", "media_type", "version", "origin_created_at", "origin_modified_at", "author")
#: The chunk key of a document's origin-specific facts: an object no catalog column holds (a Linear issue's
#: state and labels, a Drive file's parents, a GitHub file's commit). Stable facts only: a value that moves on
#: its own (a score, a comment count) goes in a key of its own, outside it.
ORIGIN_FIELD = "origin"
_DATE_FIELDS = ("origin_created_at", "origin_modified_at")
#: The chunk key of the upstream revision a document's links are pinned to (a GitHub commit), when the
#: revision moves without the document changing. Volatile, and the change hash reads every stable value
#: with the revision taken out (``incremental.stable_metadata``): a new commit that leaves a file alone
#: rewrites nothing, and the file keeps its older permalink, which shows the same content.
REVISION_FIELD = "revision"


#: The chunk key that marks a chunk someone added by hand (the chunk API), and its value (D23). Not
#: ``origin``, which holds a document's upstream facts. A sync or a re-ingest never deletes a manual chunk
#: with its document's chunks, a full rebuild carries it over, and it never makes a catalog row: it keeps
#: the ``doc_id`` of the document it was added to, if any, and is shown under "Added by hand" once that
#: document is gone. Only a re-ingest asked to remove them deletes manual chunks.
CHUNK_ORIGIN_FIELD = "chunk_origin"
MANUAL_ORIGIN = "manual"
#: After this many failed syncs in a row a document is shown as stale (D1); it is still never deleted
#: until a sync confirms it gone upstream.
STALE_AFTER_FAILURES = 5


def is_manual_chunk(metadata: Any) -> bool:
    """Whether a chunk's metadata marks it as added by hand (:data:`CHUNK_ORIGIN_FIELD`)."""
    return isinstance(metadata, Mapping) and metadata.get(CHUNK_ORIGIN_FIELD) == MANUAL_ORIGIN


#: The chunk metadata fields that name the tree file a chunk belongs to (``path`` is the document's, D23).
_FILE_FIELDS = ("path", "source", "file_path")


def _keyed_by_title(metadata: Mapping) -> bool:
    """Whether the tree can only know a chunk by its title: a remote ingest's, with no ``file_path`` or ``key``."""
    source = metadata.get("source") or ""
    return isinstance(source, str) and "://" in source and not metadata.get("file_path") and not metadata.get("key")


def manual_chunk_entry(metadata: Mapping) -> Dict[str, Any]:
    """What the file tree needs of a chunk added by hand to tell whether its file is still there.

    One entry of a source's ``metadata.manual_chunks``: the file fields the
    chunk has, its title when the tree can only know it by that, and its
    ``tokens`` when its ``token_count`` is usable, for the "Added by hand"
    group's tokens. The file tree (``chunks._attached``) answers the same for
    the entry as for the chunk.
    """
    entry: Dict[str, Any] = {
        name: metadata[name] for name in _FILE_FIELDS if isinstance(metadata.get(name), str) and metadata[name]
    }
    if _keyed_by_title(metadata) and isinstance(metadata.get("title"), str):
        entry["title"] = metadata["title"]
    try:
        # Through float: a store may hand the count back as text such as "12.0".
        tokens = float(metadata.get("token_count"))
    except (TypeError, ValueError):
        tokens = 0.0
    if math.isfinite(tokens) and tokens > 0:
        entry["tokens"] = int(tokens)
    return entry


def is_stale(failures: Any) -> bool:
    """Whether a document whose fetch failed ``failures`` syncs in a row is shown as stale (D1)."""
    return isinstance(failures, int) and failures >= STALE_AFTER_FAILURES


def _clean_text(value: Any) -> Optional[str]:
    """A fact as stripped text without NUL characters; ``None`` when that is empty or the value is no scalar."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    text = str(value).replace("\x00", "").strip()
    return text or None


def upstream_time(value: Any) -> Optional[datetime.datetime]:
    """An upstream date as an aware UTC datetime, whichever way upstream spells it.

    Reads a datetime, ISO 8601 (``Z`` and fractions included; a date or a time
    without a zone is UTC), an HTTP date (``Tue, 02 Jan 2024 03:04:05 GMT``)
    and seconds since the epoch.

    Returns:
        The time, or ``None`` for anything else (a boolean, an unreadable
        string, a date with no UTC time a datetime can hold, such as
        ``0001-01-01T00:00:00+01:00``).
    """
    from email.utils import parsedate_to_datetime

    when: Optional[datetime.datetime] = None
    if isinstance(value, datetime.datetime):
        when = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            when = datetime.datetime.fromtimestamp(value, datetime.timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            when = datetime.datetime.fromisoformat(text)
        except ValueError:
            try:
                when = parsedate_to_datetime(text)
            except (TypeError, ValueError, IndexError):
                return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    try:
        return when.astimezone(datetime.timezone.utc)
    except OverflowError:
        return None


def _clean_origin(value: Any) -> Any:
    """``value`` as JSON the stores keep as given: NUL dropped from text, empty values and floats' noise left out."""
    if isinstance(value, Mapping):
        cleaned = {str(k): _clean_origin(v) for k, v in value.items()}
        return {k: v for k, v in cleaned.items() if v not in (None, "", [], {})}
    if isinstance(value, (list, tuple)):
        return [item for item in (_clean_origin(v) for v in value) if item not in (None, "", [], {})]
    if isinstance(value, str):
        return value.replace("\x00", "").strip()
    if isinstance(value, (bool, int)) or value is None:
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else value
    return str(value)


def document_facts(
    *,
    upstream_id: Any = None,
    media_type: Any = None,
    version: Any = None,
    origin_created_at: Any = None,
    origin_modified_at: Any = None,
    author: Any = None,
    origin: Optional[Mapping[str, Any]] = None,
    revision: Any = None,
) -> Dict[str, Any]:
    """What upstream says about a document, as the chunk metadata that carries it (M04).

    Every loader gives its facts in this one shape; a remote loader puts the
    result in a document's ``extra_info`` beside ``remote_identity``, the
    connector adapter writes it from the listed ``FileEntry``. The chunker
    copies it to every chunk, and :func:`records_from_chunks` reads the row's
    columns back from it. The origin dates are what upstream says (when the
    document was made and last changed there); ``fetched_at`` is ours and is
    never filled from them, nor they from it. Unknown facts are left out.

    Args:
        upstream_id: The provider's id for the item, when it has one.
        media_type: The original's MIME type as upstream gives it (not guessed
            from an extension; an exported copy's type is the local tree's).
        version: Upstream's version marker (a blob sha, an ETag, a version number).
        origin_created_at: When upstream says it was made (any :func:`upstream_time` spelling).
        origin_modified_at: When upstream says it last changed.
        author: Its author's name, as upstream gives it.
        origin: Origin-specific stable facts (:data:`ORIGIN_FIELD`), JSON values.
        revision: The upstream revision the document's links pin (:data:`REVISION_FIELD`).

    Returns:
        ``{field: value}`` for each known fact; dates as ISO 8601 UTC strings.
    """
    facts: Dict[str, Any] = {}
    for name, value in (("upstream_id", upstream_id), ("version", version), ("author", author)):
        text = _clean_text(value)
        if text:
            facts[name] = text
    kind = _clean_text(media_type)
    if kind:
        kind = kind.split(";", 1)[0].strip().lower()
        if kind:
            facts["media_type"] = kind
    for name, value in (("origin_created_at", origin_created_at), ("origin_modified_at", origin_modified_at)):
        when = upstream_time(value)
        if when is not None:
            facts[name] = when.isoformat()
    extras = _clean_origin(origin) if isinstance(origin, Mapping) else None
    if extras:
        facts[ORIGIN_FIELD] = extras
    pinned = _clean_text(revision)
    if pinned:
        facts[REVISION_FIELD] = pinned
    return facts


def _facts_of(metadata: Mapping[str, Any]) -> Dict[str, Any]:
    """The catalog columns of the facts a chunk carries (:func:`document_facts`); a fact it lacks is ``None``.

    A chunk with no readable origin date of its own (one an older loader
    wrote) is dated by the first readable date that loader stored, in the
    column it stands for (``labels.LEGACY_DATE_KEYS``): the order the date
    label reads them, so a date filter on the row matches what the label shows.
    """
    from docsgpt.retriever.labels import LEGACY_DATE_KEYS

    facts: Dict[str, Any] = {name: _clean_text(metadata.get(name)) for name in FACT_FIELDS if name not in _DATE_FIELDS}
    for name in _DATE_FIELDS:
        facts[name] = upstream_time(metadata.get(name)) if isinstance(metadata.get(name), str) else None
    if facts["origin_created_at"] is None and facts["origin_modified_at"] is None:
        for key, column in LEGACY_DATE_KEYS:
            when = upstream_time(metadata.get(key)) if isinstance(metadata.get(key), str) else None
            if when is not None:
                facts[column] = when
                break
    return facts


def _text_and_metadata(chunk: Any) -> tuple:
    """A chunk's text and metadata, from a vector-store document or a ``{"text", "metadata"}`` dict."""
    if isinstance(chunk, Mapping):
        text = chunk.get("text", chunk.get("page_content"))
        metadata = chunk.get("metadata")
    else:
        text = getattr(chunk, "page_content", getattr(chunk, "text", None))
        metadata = getattr(chunk, "metadata", getattr(chunk, "extra_info", None))
    return str(text or ""), metadata if isinstance(metadata, Mapping) else {}


def _iso_time(value: Any) -> Optional[datetime.datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=datetime.timezone.utc)


def _parse_of(chunk: Any) -> tuple:
    """A chunk's parse record as a row keeps it, and the document properties it carries (in memory only)."""
    parse = None if isinstance(chunk, Mapping) else getattr(chunk, "parse", None)
    if not isinstance(parse, Mapping):
        return None, {}
    properties = parse.get("properties")
    stored = {key: value for key, value in parse.items() if key != "properties"}
    return stored, dict(properties) if isinstance(properties, Mapping) else {}


def records_from_chunks(
    chunks: Iterable[Any],
    content_hashes: Optional[Mapping[str, Optional[str]]] = None,
    fetched_at: Optional[datetime.datetime] = None,
) -> List[DocumentRecord]:
    """The catalog rows of the documents some stamped chunks belong to, in order of first appearance.

    A chunk with no identity (a legacy chunk) or no text (the embedding
    pipeline drops it, so the index never holds it) makes no row: a row is
    written only for a document whose chunks are stored.

    A chunk cut from a parsed file carries its file's parse record in memory
    (``parse``, see ``docsgpt.parser.parse_record``): it becomes the row's
    ``parse``, and the document properties in it (EPUB and Office author and
    dates) its ``author`` / ``origin_created_at`` / ``origin_modified_at``
    where the chunk carries no upstream fact for them (:func:`document_facts`:
    the loader's facts win).

    Args:
        chunks: Stamped chunks (:func:`stamp_chunk_metadata`).
        content_hashes: Each document's content hash, by ``doc_key``.
        fetched_at: When the documents' content was fetched (or uploaded).

    Returns:
        One record per document, its fields (identity and upstream facts,
        :func:`document_facts`) from its first chunk.
    """
    hashes = content_hashes or {}
    records: Dict[str, DocumentRecord] = {}
    for chunk in chunks:
        text, metadata = _text_and_metadata(chunk)
        doc_key = metadata.get("doc_key")
        if not text.strip() or not metadata.get("doc_id") or not isinstance(doc_key, str) or doc_key in records:
            continue
        if is_manual_chunk(metadata):
            # Added by hand: it describes no document of its own.
            continue
        parse, properties = _parse_of(chunk)
        # Upstream's facts (the loader's) win; the file's own properties fill only what upstream left empty.
        facts = _facts_of(metadata)
        author = properties.get("author")
        if facts["author"] is None and isinstance(author, str) and author:
            facts["author"] = author
        for name, prop in (("origin_created_at", "created"), ("origin_modified_at", "modified")):
            if facts[name] is None:
                facts[name] = _iso_time(properties.get(prop))
        records[doc_key] = DocumentRecord(
            doc_key=doc_key,
            path=metadata.get("path"),
            filename=metadata.get("filename"),
            title=metadata.get("title"),
            url=metadata.get("url"),
            content_hash=hashes.get(doc_key),
            fetched_at=fetched_at,
            parse=parse,
            **facts,
        )
    return list(records.values())


def legacy_chunk_count(chunks: Iterable[Any]) -> int:
    """How many of an index's chunks carry no document identity: what its catalog rows can't name.

    A chunk added by hand doesn't count (it never matches a path or date
    filter), nor does one without text (the index never holds it).

    Args:
        chunks: Every chunk of an index written whole, as embedded or carried into it.

    Returns:
        The count, for the stamp mark's ``legacy``.
    """
    count = 0
    for chunk in chunks:
        text, metadata = _text_and_metadata(chunk)
        if not text.strip() or is_manual_chunk(metadata):
            continue
        if not (metadata.get("doc_id") and isinstance(metadata.get("doc_key"), str)):
            count += 1
    return count

"""The stamp pass (decision D12): document identity for chunks indexed before it existed, from what is stored.

A source indexed before the document contract (``docsgpt/storage/db/document_identity.py``)
holds chunks without ``doc_id``. Their keys can be recovered without fetching
or embedding anything:

* upload: the original relative path, from the source's ``sync_manifest`` and
  ``file_name_map`` (``upload_original_paths``), by each chunk's stored ``source``;
* website, url, crawler, sitemap: the page address in the chunk's ``source``;
* GitHub: owner and repository from the chunk's ``source`` link, the path from its ``file_path`` or ``title``;
* S3: the chunk's ``bucket`` and ``key`` (else its ``s3://`` ``source``);
* Reddit: the chunk's ``post_id``;
* Linear: the chunk's ``linear_id``, an issue or a document by its link (else its ``file_path``);
* Google Drive, SharePoint, Confluence: the key the connector manifest
  (``sources.remote_files``) records for the chunk's ``source`` path, else
  (Drive, SharePoint) the provider id it records it under.

* wiki: the page id each page chunk carries (``page_id``), its tree path from
  ``file_path`` (else ``source``, leading slash dropped), its version and hash.

A Confluence record written before manifests kept keys has no ``key`` (its
site and space are stored nowhere else): its chunks stay legacy until a sync
reads the file again. A chunk whose key can't be recovered stays legacy (no
row, fallbacks apply).

Everything here is pure: :func:`plan_stamp` says what to write, the worker
(``stamp_source_documents``) writes it.
"""

from __future__ import annotations

import json
import os
import posixpath
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional
from urllib.parse import urlsplit

from docsgpt.parser.upload_documents import recorded_original_paths, upload_content_hashes, upload_original_paths
from docsgpt.storage.db.document_identity import (
    DocumentRecord,
    github_key,
    is_manual_chunk,
    linear_key,
    normalize_relative_path,
    provider_item_key,
    records_from_chunks,
    reddit_key,
    s3_key,
    stamp_chunk_metadata,
    upload_key,
    url_key,
    wiki_page_key,
)

#: The stamp pass's rules' version. A source is stamped once per version
#: (``sources.metadata.documents_stamped``); bump it when a rule here starts
#: recovering keys it could not before, so the beat visits every source again.
STAMP_VERSION = 2

#: Source types by how their keys are recovered.
UPLOAD_TYPES = ("local",)
WEB_TYPES = ("website", "url", "crawler", "sitemap")
CONNECTOR_TYPE = "connector:file"
#: Connector providers whose manifest key is the document key (``provider_item_key``).
ITEM_ID_PROVIDERS = ("google_drive", "share_point")
#: Connector providers whose manifest records keep the document key (``key``) when it isn't the id.
KEYED_PROVIDERS = ("confluence",)


@dataclass(frozen=True)
class Identity:
    """One document's identity, as recovered for a legacy chunk, and the row facts known with it."""

    doc_key: str
    path: Optional[str]
    filename: Optional[str]
    title: Optional[str]
    url: Optional[str] = None
    upstream_id: Optional[str] = None
    version: Optional[str] = None
    content_hash: Optional[str] = None


@dataclass
class StampPlan:
    """What the stamp pass writes for one source.

    Attributes:
        origin: How the source's keys are recovered (``upload``, ``web``, ...), or None when they can't be.
        updates: ``{chunk id: complete new metadata}`` for the chunks to stamp.
        records: The catalog row of every document whose chunks carry identity once ``updates`` are written.
        stamped: Chunks that already carried identity.
        legacy: Chunks whose key could not be recovered; they stay as they are.
    """

    origin: Optional[str]
    updates: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    records: List[DocumentRecord] = field(default_factory=list)
    stamped: int = 0
    legacy: int = 0


Resolver = Callable[[Mapping[str, Any]], Optional[Identity]]


def _as_dict(value: Any) -> Dict[str, Any]:
    """A JSON object column as a dict (``{}`` when it is anything else)."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> Optional[str]:
    """A non-blank string, stripped; None for anything else."""
    return value.strip() if isinstance(value, str) and value.strip() else None


def _verbatim(value: Any) -> Optional[str]:
    """A non-blank string as it is (an upstream name whose spaces are its own); None for anything else."""
    return value if isinstance(value, str) and value.strip() else None


def _title(metadata: Mapping[str, Any], filename: Optional[str]) -> Optional[str]:
    """The chunk's own title when it has one, else the file name."""
    return _text(metadata.get("title")) or filename


def _basename(path: Optional[str]) -> Optional[str]:
    return posixpath.basename(path) or None if path else None


def _http(value: Any) -> Optional[str]:
    """``value`` when it is an ``http(s)`` address (a back-link), else None."""
    text = _text(value)
    return text if text and urlsplit(text).scheme in ("http", "https") else None


def _upload_resolver(chunks: List[Mapping[str, Any]], source: Mapping[str, Any], structure_files: Mapping[str, Any]):
    """Keys of an upload source's files: their original relative paths, by stored path (``source``)."""
    stored = set(structure_files) | {
        meta["source"] for meta in chunks if isinstance(meta.get("source"), str) and meta["source"]
    }
    # A file keeps the key the last ingest recorded on its entry, which its chunks hold.
    originals = upload_original_paths(
        stored, source.get("sync_manifest"), source.get("file_name_map"),
        previous=recorded_original_paths(structure_files),
    )
    hashes = upload_content_hashes(originals, structure_files)

    def resolve(metadata: Mapping[str, Any]) -> Optional[Identity]:
        stored_path = metadata.get("source")
        if not isinstance(stored_path, str) or not stored_path:
            return None
        original = originals.get(stored_path) or normalize_relative_path(stored_path)
        try:
            doc_key = upload_key(original)
        except ValueError:
            return None
        filename = posixpath.basename(original)
        title = _text(metadata.get("title"))
        # The filename callback titled every legacy chunk by its stored name (finding 6).
        if title is None or title == posixpath.basename(normalize_relative_path(stored_path)):
            title = filename
        return Identity(doc_key, original, filename, title, content_hash=hashes.get(doc_key))

    return resolve


def _web(metadata: Mapping[str, Any]) -> Optional[Identity]:
    """A web page's key: its address (``source``, else ``url``)."""
    for address in (metadata.get("source"), metadata.get("url")):
        if not isinstance(address, str) or "://" not in address:
            continue
        try:
            doc_key = url_key(address)
        except ValueError:
            continue
        path = _text(metadata.get("file_path"))
        filename = _basename(path)
        return Identity(doc_key, path, filename, _title(metadata, filename), url=address)
    return None


def _github(metadata: Mapping[str, Any]) -> Optional[Identity]:
    """A GitHub file's key: owner and repository from its ``blob`` link, its path from ``file_path`` or ``title``.

    The link's branch may hold ``/``, so the path is the one the loader also
    put in the chunk (``title``), checked to end the link.
    """
    link = _verbatim(metadata.get("source"))
    parts = urlsplit(link) if link else None
    segments = parts.path.strip("/").split("/") if parts else []
    if not parts or len(segments) < 4 or segments[2] != "blob":
        return None
    # As git stores it: a name's own spaces count (``github_key``).
    file_path = _verbatim(metadata.get("file_path")) or _verbatim(metadata.get("title"))
    if not file_path or not parts.path.endswith("/" + file_path.lstrip("/")):
        return None
    try:
        doc_key = github_key(segments[0], segments[1], file_path)
    except ValueError:
        return None
    path = doc_key.split(":", 1)[1]
    filename = posixpath.basename(path)
    return Identity(doc_key, path, filename, _title(metadata, filename), url=link)


def _s3(metadata: Mapping[str, Any]) -> Optional[Identity]:
    """An S3 object's key: the chunk's ``bucket`` and ``key``, else its ``s3://bucket/key`` source."""
    bucket, key = metadata.get("bucket"), metadata.get("key")
    if not (_text(bucket) and isinstance(key, str) and key):
        # The loader writes ``s3://{bucket}/{key}`` with the key as it is: everything after the
        # one ``/`` that ends the bucket, a leading ``/``, a ``?`` or a ``#`` of the key's own included.
        source = metadata.get("source")
        if not isinstance(source, str) or not source.startswith("s3://"):
            return None
        bucket, _, key = source[len("s3://"):].partition("/")
        if not bucket:
            return None
    try:
        doc_key = s3_key(bucket, key)
    except ValueError:
        return None
    path = doc_key.split("/", 3)[3]
    filename = posixpath.basename(path) or None
    return Identity(doc_key, path, filename, _title(metadata, filename))


def _reddit(metadata: Mapping[str, Any]) -> Optional[Identity]:
    """A Reddit post's key: its ``post_id`` (a title never keys a post, finding 18)."""
    try:
        doc_key = reddit_key(metadata.get("post_id"))
    except ValueError:
        return None
    return Identity(
        doc_key, None, None, _text(metadata.get("title")),
        url=_http(metadata.get("source")), upstream_id=str(metadata.get("post_id")).strip(),
    )


def _linear_kind(metadata: Mapping[str, Any]) -> Optional[str]:
    """``issue`` or ``doc``: by the item's link, else by where the loader filed it (``<project>/Documents/…``)."""
    link = urlsplit(_text(metadata.get("source")) or "").path.split("/")
    if "issue" in link:
        return "issue"
    if "document" in link or "docs" in link:
        return "doc"
    parts = (_text(metadata.get("file_path")) or "").split("/")
    if len(parts) == 3 and parts[1] == "Documents":
        return "doc"
    if len(parts) == 2:
        return "issue"
    return None


def _linear(metadata: Mapping[str, Any]) -> Optional[Identity]:
    """A Linear issue's or document's key: its ``linear_id``, of the kind :func:`_linear_kind` reads."""
    kind, item = _linear_kind(metadata), _text(metadata.get("linear_id"))
    if kind is None or item is None:
        return None
    path = _text(metadata.get("file_path"))
    filename = _basename(path)
    return Identity(
        linear_key(kind, item), path, filename, _title(metadata, filename),
        url=_http(metadata.get("source")), upstream_id=item,
    )


def _wiki(metadata: Mapping[str, Any]) -> Optional[Identity]:
    """A wiki page chunk's identity: its page id; ``None`` for a chunk that names no page."""
    try:
        key = wiki_page_key(metadata.get("page_id"))
    except (TypeError, ValueError):
        return None
    path = normalize_relative_path(metadata.get("file_path") or metadata.get("source") or "") or None
    filename = _basename(path)
    title = _text(metadata.get("title"))
    if title is None or path is not None and title.lstrip("/") == path:
        # An untitled page was titled by its tree path.
        title = filename
    version = metadata.get("version")
    return Identity(
        doc_key=key,
        path=path,
        filename=filename,
        title=title,
        version=str(version) if version not in (None, "") else None,
        content_hash=_text(metadata.get("content_hash")),
    )


def _connector_resolver(remote_files: Any, by_item_id: bool = True) -> Resolver:
    """Keys of a connector source's files, from the manifest record for each path.

    A record's own ``key`` (``incremental.connector_record``: Confluence's
    ``cloud:space:page[/attachment]``) is the key; without one, the provider id
    it is recorded under, when ``by_item_id`` (Drive, SharePoint), else none.
    A record a sync left pending (its chunks may be at either of two paths)
    and a path two records share give no key.
    """
    manifest = _as_dict(remote_files)
    files = manifest.get("files") if manifest.get("kind") == "connector" else None
    by_path: Dict[str, Optional[tuple]] = {}
    for item_id, record in (files if isinstance(files, dict) else {}).items():
        if not isinstance(record, dict) or record.get("pending_paths") or not _text(record.get("path")):
            continue
        path = os.path.normpath(record["path"])
        by_path[path] = None if path in by_path else (str(item_id), record)

    def resolve(metadata: Mapping[str, Any]) -> Optional[Identity]:
        source = _text(metadata.get("source"))
        found = by_path.get(os.path.normpath(source)) if source else None
        if found is None:
            return None
        item_id, record = found
        doc_key = _text(record.get("key"))
        if doc_key is None and by_item_id:
            try:
                doc_key = provider_item_key(item_id)
            except ValueError:
                return None
        if doc_key is None:
            return None
        path = normalize_relative_path(record["path"]) or None
        filename = _basename(path)
        url = _text(metadata.get("url")) or _text(record.get("url"))
        version = record.get("version")
        return Identity(
            doc_key, path, filename, _title(metadata, filename), url=url,
            upstream_id=item_id, version=str(version) if version is not None else None,
        )

    return resolve


def resolver_for(
    source: Mapping[str, Any],
    chunks: List[Mapping[str, Any]],
    remote_files: Any = None,
    structure_files: Optional[Mapping[str, Any]] = None,
) -> tuple:
    """How a source's legacy chunks get their keys, by its type (and a connector's provider).

    Args:
        source: The source row.
        chunks: Its chunks' metadata (an upload's stored paths come from them too).
        remote_files: Its manifest (``sources.remote_files``).
        structure_files: Its ``directory_structure`` file entries by stored path.

    Returns:
        ``(origin, resolver)``; ``(None, None)`` when the source's keys can't be recovered.
    """
    kind = str(source.get("type") or "").lower()
    if kind == "wiki" or _as_dict(source.get("config")).get("kind") == "wiki":
        return "wiki", _wiki
    if kind in UPLOAD_TYPES:
        return "upload", _upload_resolver(chunks, source, structure_files or {})
    if kind in WEB_TYPES:
        return "web", _web
    if kind == CONNECTOR_TYPE:
        provider = _as_dict(source.get("remote_data")).get("provider")
        if provider in ITEM_ID_PROVIDERS or provider in KEYED_PROVIDERS:
            return str(provider), _connector_resolver(remote_files, by_item_id=provider in ITEM_ID_PROVIDERS)
        return None, None
    resolvers = {"github": _github, "s3": _s3, "reddit": _reddit, "linear": _linear}
    if kind in resolvers:
        return kind, resolvers[kind]
    return None, None


def _chunk_parts(chunk: Any) -> tuple:
    """A listed chunk's ``(id, text, metadata)`` (``{"doc_id", "text", "metadata"}``)."""
    if isinstance(chunk, Mapping):
        cid, text, metadata = chunk.get("doc_id"), chunk.get("text"), chunk.get("metadata")
    else:
        cid = getattr(chunk, "doc_id", None)
        text, metadata = getattr(chunk, "text", None), getattr(chunk, "metadata", None)
    return (
        str(cid) if cid is not None else None,
        str(text or ""),
        dict(metadata) if isinstance(metadata, Mapping) else {},
    )


def plan_stamp(
    source_id: Any,
    source: Mapping[str, Any],
    chunks: Iterable[Any],
    remote_files: Any = None,
    structure_files: Optional[Mapping[str, Any]] = None,
) -> StampPlan:
    """What stamping a source writes: identity onto its legacy chunks, and its documents' rows.

    A chunk that carries ``doc_id``, or was added by hand, is left alone (the row of a chunk that
    carries it still gains the facts its origin's rule recovers for the same key). Every other chunk gets the
    identity its origin's rule recovers (``stamp_chunk_metadata``; ``source``
    and every other key kept) or, without one, stays legacy.

    Args:
        source_id: The source.
        source: Its row (``type``, ``remote_data``, ``sync_manifest``, ``file_name_map``).
        chunks: Its chunks as the store lists them.
        remote_files: Its manifest (``sources.remote_files``), which the row reads leave out.
        structure_files: Its ``directory_structure`` file entries by stored path (uploads' content hashes).

    Returns:
        The plan; ``records`` covers the documents stamped before as well.
    """
    listed = [_chunk_parts(chunk) for chunk in chunks]
    origin_meta = [meta for _, _, meta in listed if not is_manual_chunk(meta)]
    origin, resolve = resolver_for(source, origin_meta, remote_files, structure_files)
    plan = StampPlan(origin=origin)
    identities: Dict[str, Identity] = {}
    with_identity: List[Dict[str, Any]] = []
    for chunk_id, text, metadata in listed:
        if is_manual_chunk(metadata):
            # Added by hand (D23): attached by the chunk API, or not at all.
            continue
        if metadata.get("doc_id") and isinstance(metadata.get("doc_key"), str):
            plan.stamped += 1
            with_identity.append({"text": text, "metadata": metadata})
            # Its identity stays; the facts its rule knows beside it (an upload's
            # hash, a listed id and version) still reach the row, when the rule
            # gives the same key (a visit after one whose row write failed).
            known = resolve(metadata) if resolve and chunk_id else None
            if known is not None and known.doc_key == metadata["doc_key"]:
                identities.setdefault(known.doc_key, known)
            continue
        identity = resolve(metadata) if resolve and chunk_id else None
        if identity is None:
            plan.legacy += 1
            continue
        stamped = stamp_chunk_metadata(
            dict(metadata), source_id, identity.doc_key,
            path=identity.path, filename=identity.filename, title=identity.title, url=identity.url,
        )
        plan.updates[chunk_id] = stamped
        identities.setdefault(identity.doc_key, identity)
        with_identity.append({"text": text, "metadata": stamped})
    # Nothing is indexed: a row the pass creates has no ``indexed_at``, so an answer given before it
    # never reads as given before its document was indexed.
    records = [replace(record, indexed=False) for record in records_from_chunks(with_identity)]
    plan.records = [
        replace(record, **{
            name: getattr(identities[record.doc_key], name) or getattr(record, name)
            for name in ("upstream_id", "version", "content_hash")
        }) if record.doc_key in identities else record
        for record in records
    ]
    return plan

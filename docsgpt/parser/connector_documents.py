"""Document identity for connector sources (Google Drive, SharePoint, Confluence).

The connector adapter of the contract in ``docsgpt/storage/db/document_identity.py``.
A connector file is keyed by its provider item id, which survives renames and
moves (``provider_item_key``), or by the key its listing gives it
(``FileEntry.key``: Confluence's ``cloud:space:page[/attachment]``). Its
``path`` is where the listing puts it (``FileEntry.path``, the path its chunks'
``source`` also holds), its ``filename`` that path's last part, its ``title``
the parser's, else the provider's (``FileEntry.title``), else the file name,
and its ``url`` the link the download or the listing gave. What the listing
says about it (MIME type, size, dates, owner, parents and ids; D17) is
written beside its identity (:func:`connector_facts`), so it stays on the
document even when the connection is gone (G10).

Everything here is pure: no database, no storage, no provider calls.
"""

from __future__ import annotations

import datetime
import os
import posixpath
from dataclasses import replace
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set

from docsgpt.parser.connectors.base import FileEntry
from docsgpt.storage.db.document_identity import (
    DocumentRecord,
    document_facts,
    normalize_relative_path,
    provider_item_key,
    records_from_chunks,
    stamp_chunk_metadata,
)


def connector_key(entry: FileEntry) -> str:
    """A listed connector file's document key: the key its listing gives, else its provider item id."""
    return entry.key or provider_item_key(entry.id)


def connector_facts(entry: FileEntry) -> Dict[str, Any]:
    """What a connector file's listing says about it, as document facts (M04, D17).

    ``upstream_id`` is the provider id, ``version`` the marker the sync keys
    changes on (Drive ``modifiedTime``, SharePoint ``cTag``, a Confluence
    version number), ``media_type`` the original's MIME type; ``origin``
    holds the listing's own facts and the provider's ``size`` of the
    original. Nothing here is requested from the provider.
    """
    return document_facts(
        upstream_id=entry.id,
        media_type=entry.mime_type,
        version=entry.version,
        origin_created_at=entry.created_at,
        origin_modified_at=entry.modified_at,
        author=entry.author,
        origin={**(entry.origin or {}), "size": entry.size},
    )


def _metadata(chunk: Any) -> Optional[Dict[str, Any]]:
    """A parsed document's or chunk's metadata dict, to stamp in place; ``None`` when it has none."""
    meta = chunk.get("metadata") if isinstance(chunk, dict) else getattr(chunk, "extra_info", None)
    return meta if isinstance(meta, dict) else None


def _own_title(title: Any, *names: str) -> bool:
    """Whether a chunk's title is one of its own (a parser's or provider's), not just one of its file names."""
    return isinstance(title, str) and bool(title.strip()) and title not in names


def stamp_connector_chunks(chunks: Iterable[Any], source_id: Any, entries: Mapping[str, FileEntry]) -> None:
    """Write each chunk's document identity onto it, in place, from the listed file its ``source`` names.

    A title the parser gave (an HTML ``<title>``) wins; a chunk titled only
    by its file name (the reader's default) takes the provider's title, else
    the file name. A link already on the chunk (the download's) wins over the
    listed one. The listing's facts (:func:`connector_facts`) go beside the
    identity. A chunk of a file no entry names is left as it is.

    Args:
        chunks: Parsed documents or chunks, ``source`` each one's path in the download directory.
        source_id: The source (never a staging id).
        entries: The listed files by path.
    """
    by_path = {os.path.normpath(path): entry for path, entry in entries.items()}
    for chunk in chunks:
        meta = _metadata(chunk)
        source = meta.get("source") if meta is not None else None
        entry = by_path.get(os.path.normpath(source)) if isinstance(source, str) and source else None
        if entry is None:
            continue
        path = normalize_relative_path(entry.path)
        filename = posixpath.basename(path)
        title = meta.get("title")
        if not _own_title(title, filename, os.path.basename(entry.path)):
            title = entry.title or filename
        stamp_chunk_metadata(
            meta, source_id, connector_key(entry), path=path, filename=filename, title=title,
            url=meta.get("url") or entry.url,
        )
        meta.update(connector_facts(entry))


def connector_records(
    chunks: Iterable[Any],
    entries: Iterable[FileEntry],
    structure: Mapping[str, Any],
    fetched_at: Optional[datetime.datetime] = None,
) -> List[DocumentRecord]:
    """The catalog rows of the connector files some stamped chunks hold.

    Args:
        chunks: Stamped chunks (:func:`stamp_connector_chunks`).
        entries: The listed files they may belong to; each row's ``upstream_id`` is its entry's id.
        structure: The read files by path (``incremental.structure_files``); a file's ``sha256`` is its row's hash.
        fetched_at: When the files were downloaded.

    Returns:
        One record per document whose chunks hold text.
    """
    files = {os.path.normpath(path): node for path, node in structure.items()}
    by_key: Dict[str, FileEntry] = {connector_key(entry): entry for entry in entries}
    hashes = {
        key: (files.get(os.path.normpath(entry.path)) or {}).get("sha256") for key, entry in by_key.items()
    }
    return [
        replace(record, upstream_id=by_key[record.doc_key].id) if record.doc_key in by_key else record
        for record in records_from_chunks(chunks, hashes, fetched_at=fetched_at)
    ]


def manifest_document_keys(manifest: Mapping[str, Mapping[str, Any]], listed: Mapping[str, FileEntry]) -> Set[str]:
    """The document key of every file a connector manifest holds.

    From the file's listed entry when it is listed, else the ``key`` its
    record keeps (``incremental.connector_record``), else its provider id.

    Args:
        manifest: ``{file id: record}``.
        listed: The listing's entries by id.
    """
    keys = set()
    for file_id, record in manifest.items():
        entry = listed.get(file_id)
        if entry is not None:
            keys.add(connector_key(entry))
        elif isinstance(record, Mapping) and isinstance(record.get("key"), str) and record["key"]:
            keys.add(record["key"])
        else:
            keys.add(provider_item_key(file_id))
    return keys


class Relocation:
    """The metadata a moved connector file's chunks take: its new path, name and link, and its identity.

    Called with each chunk's metadata, it returns the changes for
    ``incremental.rewrite_chunk_paths`` (``None`` removes a key). The title
    is kept unless it is only the file's old name (then it is the provider's
    title, else the new name), so a parser's title survives a move and a
    legacy chunk titled by its name takes the new one. The document id does
    not change for a key that survives moves; a legacy chunk gains it.
    """

    def __init__(self, source_id: Any, entry: FileEntry, facts: bool = True):
        """Args:
            source_id: The source.
            entry: The file as listed now.
            facts: Write the listing's facts (version, dates, author, ...) too.
                Off for a file the index holds at an older version than the
                listed one (it failed for good): those facts describe the
                version not stored, and the chunks and row keep their own.
        """
        self.source_id = source_id
        self.entry = entry
        self.facts = facts
        self.changes: Optional[Dict[str, Any]] = None

    def __call__(self, metadata: Mapping[str, Any]) -> Dict[str, Any]:
        path = normalize_relative_path(self.entry.path)
        filename = posixpath.basename(path)
        old_path = normalize_relative_path(metadata.get("source"))
        title = metadata.get("title")
        if not _own_title(title, str(metadata.get("filename") or ""), posixpath.basename(old_path)):
            title = self.entry.title or filename
        changes = stamp_chunk_metadata(
            {"source": self.entry.path}, self.source_id, connector_key(self.entry),
            path=path, filename=filename, title=title,
        )
        changes["url"] = self.entry.url
        if self.facts:
            # A move changes the listing's facts too (its parents); a legacy chunk gains them.
            changes.update(connector_facts(self.entry))
        if self.changes is None:
            self.changes = changes
        return changes

    def record(self, fetched_at: Optional[datetime.datetime] = None) -> Optional[DocumentRecord]:
        """The file's catalog row as the move leaves it; ``None`` when no chunk of it was rewritten."""
        if self.changes is None:
            return None
        # Left out, the row keeps the facts it has (``SourceDocumentsRepository.relocate``).
        facts = connector_facts(self.entry) if self.facts else {}
        return DocumentRecord(
            doc_key=self.changes["doc_key"],
            path=self.changes["path"],
            filename=self.changes["filename"],
            title=self.changes["title"],
            url=self.changes["url"],
            upstream_id=self.entry.id,
            fetched_at=fetched_at,
            # What the listing says about it now (a row from before its facts gains them, M06b).
            **{name: facts.get(name) for name in
               ("media_type", "version", "origin_created_at", "origin_modified_at", "author")},
        )

    def facts_record(self, row: Optional[Mapping[str, Any]]) -> Optional[DocumentRecord]:
        """The file's catalog row when only its listed facts changed and its chunks were left as they were.

        A store that would embed every chunk to rewrite them keeps the facts
        for the file's next embed, so the row keeps its own place, name and
        link (what its chunks still carry) and takes the listing's facts.

        Args:
            row: The file's current catalog row (``connector_key`` of the entry).

        Returns:
            The record for ``SourceDocumentsRepository.relocate``; ``None``
            without a row (the stamp pass writes it from the chunks) or when
            the index holds an older version than the listed one.
        """
        if not row or not self.facts:
            return None
        facts = connector_facts(self.entry)
        return DocumentRecord(
            doc_key=row["doc_key"],
            path=row.get("path"),
            filename=row.get("filename"),
            title=row.get("title"),
            url=row.get("url"),
            upstream_id=self.entry.id,
            **{name: facts.get(name) for name in
               ("media_type", "version", "origin_created_at", "origin_modified_at", "author")},
        )

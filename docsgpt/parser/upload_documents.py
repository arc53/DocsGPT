"""The upload adapter of the document contract (``docsgpt/storage/db/document_identity.py``).

An uploaded file, folder file, archive member or promoted attachment is
stored under a safe name (a part written only in non-Latin letters becomes a
hash), and its chunks' ``source`` is that stored path. Its document key is
the path the user knows instead: the one the client sent, which the
source's ``sync_manifest`` records (client path -> stored path), else the
name ``file_name_map`` kept for a file (loose files only), else the stored path.

Who uploaded a file, and for a promoted chat attachment which attachment and
conversation it came from, are kept on its ``directory_structure`` entry
(:func:`note_uploads`) and written onto its document as facts (M04,
:func:`upload_facts`): the client sends no file times, so an upload has no
origin dates.
"""

from __future__ import annotations

import json
import posixpath
from typing import Any, Dict, Iterable, Mapping, Optional

from docsgpt.storage.db.document_identity import (
    document_facts,
    normalize_relative_path,
    stamp_chunk_metadata,
    upload_key,
)

#: What a ``directory_structure`` file entry keeps about where its bytes came from
#: (flat strings, so no tree walker takes one for a folder): who uploaded them and,
#: for a promoted chat attachment, the attachment, its conversation and its MIME type.
UPLOAD_FACT_KEYS = ("uploaded_by", "attachment_id", "conversation_id", "attachment_media_type")
#: The ``directory_structure`` file entry key holding the original path the file's document is keyed by
#: (:func:`upload_original_paths` as the last ingest resolved it), a flat string like the facts above.
ORIGINAL_PATH_KEY = "original_path"


def note_uploads(
    entries: Mapping[str, Any], uploaded_by: Optional[str], previous: Optional[Mapping[str, Any]] = None,
) -> None:
    """Record on each file entry who uploaded its bytes, in place.

    A file this run stored new bytes for (one ``previous`` lacks, or whose
    ``sha256`` or, without a hash on one side, ``size_bytes`` changed) was
    uploaded by ``uploaded_by``; any other keeps what its previous entry
    recorded (:data:`UPLOAD_FACT_KEYS`), so a reingest that reads it again (a
    chunking change) does not claim it. A file whose bytes can't be told
    apart (no hash on one side, the same size) keeps what it had.

    Args:
        entries: The file entries by stored path, as this run built them.
        uploaded_by: Who uploaded this run's files (the person, not a team principal).
        previous: The entries before this run; ``None`` for a first ingest (every file is new).
    """
    for path, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        old = previous.get(path) if previous is not None else None
        old = old if isinstance(old, Mapping) else None
        new_bytes = old is None or (
            old.get("sha256") != entry.get("sha256")
            if old.get("sha256") and entry.get("sha256")
            # No hash to compare (an incomplete read kept none): bytes of another size are still new ones.
            else _known_size(old) and _known_size(entry) and old["size_bytes"] != entry["size_bytes"]
        )
        if new_bytes:
            if uploaded_by:
                entry["uploaded_by"] = str(uploaded_by)
            continue
        for key in UPLOAD_FACT_KEYS:
            if key in old and key not in entry:
                entry[key] = old[key]


def _known_size(entry: Mapping[str, Any]) -> bool:
    """Whether a file entry records its size in bytes."""
    size = entry.get("size_bytes")
    return isinstance(size, int) and not isinstance(size, bool)


def upload_facts(entry: Any) -> Dict[str, Any]:
    """An uploaded file's document facts from its ``directory_structure`` entry (:func:`note_uploads`).

    ``origin`` holds the uploader and, for a promoted attachment, its
    attachment and conversation ids as structured lineage; the attachment's
    recorded MIME type is the document's media type. The entry's own ``type``
    is guessed from the file's extension, so it is not one.
    """
    entry = entry if isinstance(entry, Mapping) else {}
    return document_facts(
        media_type=entry.get("attachment_media_type"),
        origin={key: entry.get(key) for key in ("uploaded_by", "attachment_id", "conversation_id")},
    )


def _as_dict(value: Any) -> dict:
    """A JSON object column as a dict (``{}`` when it is anything else)."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _manifest_paths(sync_manifest: Any) -> Dict[str, str]:
    """``{stored path: client path}`` from a ``sync_manifest``, for the files it names by their client path.

    Read here rather than through the API's ``sync_manifest.load_state``, so the
    worker does not import the API's routes; the format is that module's.
    A client path two staged files shared is recorded for the second under
    ``/<stored path>``, which is no client path: such entries are skipped.
    """
    files = _as_dict(sync_manifest).get("files")
    by_stored: Dict[str, str] = {}
    for client, entry in (files if isinstance(files, dict) else {}).items():
        if not isinstance(client, str) or client.startswith("/") or not isinstance(entry, dict):
            continue
        if not isinstance(entry.get("path"), str):
            continue
        stored, original = normalize_relative_path(entry["path"]), normalize_relative_path(client)
        if stored and original:
            by_stored.setdefault(stored, original)
    return by_stored


def _folder_names(by_stored: Mapping[str, str]) -> Dict[str, str]:
    """``{stored folder: client folder}``, from manifest entries whose two paths have as many parts."""
    folders: Dict[str, str] = {}
    for stored, original in by_stored.items():
        stored_parts, original_parts = stored.split("/"), original.split("/")
        if len(stored_parts) != len(original_parts):
            continue
        for depth in range(1, len(stored_parts)):
            folders.setdefault("/".join(stored_parts[:depth]), "/".join(original_parts[:depth]))
    return folders


def _original_folder(folder: str, folders: Mapping[str, str]) -> str:
    """A stored folder's client path: its deepest folder the manifest names, plus the rest as stored."""
    parts = folder.split("/") if folder else []
    for depth in range(len(parts), 0, -1):
        known = folders.get("/".join(parts[:depth]))
        if known:
            return "/".join([known, *parts[depth:]])
    return folder


def upload_original_paths(
    stored_paths: Iterable[str],
    sync_manifest: Any = None,
    file_name_map: Any = None,
    previous: Optional[Mapping[str, str]] = None,
) -> Dict[str, str]:
    """The original relative path of each stored file of an upload source.

    A file the manifest names gets the path it was sent under. Another (one
    added later to an existing folder, or a source from before manifests)
    gets its folder as the manifest names it and its name from the map, as
    far as either knows them, and the stored path otherwise. No two files get
    one path (one key): a file whose path is taken keeps its stored path.

    A file still stored keeps the path ``previous`` gave it before any other
    file is placed, so its key never moves to free a name another file gave
    up: ``notes-2.md``, sent as ``notes.md``, stays ``notes-2.md`` once the
    ``notes.md`` stored beside it is removed, as its chunks and row are keyed.

    Args:
        stored_paths: The files' paths relative to the source, as stored (each chunk's ``source``).
        sync_manifest: The source's ``sync_manifest`` (or the one the upload built), as a dict or JSON.
        file_name_map: The source's ``file_name_map`` (stored path -> name the file was sent with).
        previous: What this function gave the source's files on its last ingest (stored path ->
            original path), for a reingest; ``None`` otherwise.

    Returns:
        ``{stored path as given: original relative path}``.
    """
    by_stored = _manifest_paths(sync_manifest)
    folders = _folder_names(by_stored)
    names = {normalize_relative_path(key): value for key, value in _as_dict(file_name_map).items()
             if isinstance(value, str)}
    stored = {path: normalize_relative_path(path) for path in stored_paths if isinstance(path, str)}

    originals: Dict[str, str] = {}
    for given, norm in stored.items():
        original = by_stored.get(norm)
        if original is None:
            folder, _, name = norm.rpartition("/")
            sent_name = posixpath.basename(names.get(norm, "").replace("\\", "/")) or name
            folder = _original_folder(folder, folders)
            original = f"{folder}/{sent_name}" if folder else sent_name
        originals[given] = original

    before = {normalize_relative_path(key): value for key, value in (previous or {}).items()
              if isinstance(key, str) and isinstance(value, str) and value}
    out: Dict[str, str] = {}
    taken: set = set()
    # The paths files already had first, so a kept file keeps its key; then paths the manifest gives,
    # so a guess never takes a path a file was really sent under; then files stored under their own
    # name, so another file sent with that name never takes it from them.
    for given in sorted(stored, key=lambda path: (
        stored[path] not in before, stored[path] not in by_stored, originals[path] != stored[path], stored[path],
    )):
        norm, original = stored[given], originals[given]
        candidates = [original, norm] if original != norm else [norm]
        if norm in before:
            candidates.insert(0, before[norm])
        chosen = next((path for path in candidates if path and _key_or_none(path) not in taken), None)
        count = 2
        while chosen is None:
            candidate = f"{norm}~{count}"
            chosen = candidate if _key_or_none(candidate) not in taken else None
            count += 1
        taken.add(_key_or_none(chosen))
        out[given] = chosen
    return out


def note_original_paths(entries: Mapping[str, Any], original_paths: Mapping[str, str]) -> None:
    """Record on each file entry the original path its document is keyed by, in place (:data:`ORIGINAL_PATH_KEY`).

    The next reingest reads it back (:func:`recorded_original_paths`) as the
    ``previous`` of :func:`upload_original_paths`, so a file keeps its key on
    every later run, not only on the one right after the name it lost to was freed.

    Args:
        entries: The file entries by stored path, as this run built them.
        original_paths: :func:`upload_original_paths` of the files.
    """
    for path, entry in entries.items():
        original = original_paths.get(path)
        if isinstance(entry, dict) and isinstance(original, str) and original:
            entry[ORIGINAL_PATH_KEY] = original


def recorded_original_paths(entries: Mapping[str, Any]) -> Dict[str, str]:
    """``{stored path: original path}`` the file entries recorded (:func:`note_original_paths`).

    An entry written before the record holds none and is left out.
    """
    return {
        path: entry[ORIGINAL_PATH_KEY] for path, entry in entries.items()
        if isinstance(entry, Mapping) and isinstance(entry.get(ORIGINAL_PATH_KEY), str) and entry[ORIGINAL_PATH_KEY]
    }


def previous_original_paths(
    entries: Mapping[str, Any],
    sync_manifest: Any = None,
    file_name_map: Any = None,
    row_hashes: Optional[Mapping[str, Any]] = None,
) -> Dict[str, str]:
    """What the last ingest keyed each of an upload source's files by: a reingest's ``previous``.

    The original path each entry recorded (:func:`recorded_original_paths`).
    An entry written before the record gets the path
    :func:`upload_original_paths` gives it among the others, unless the
    catalog holds a row keyed by its stored path with its content: an
    earlier reingest kept it there after the name it was sent under was freed.

    Args:
        entries: The file entries by stored path, as the last ingest saved them.
        sync_manifest: The source's ``sync_manifest``.
        file_name_map: The source's ``file_name_map``.
        row_hashes: ``{doc_key: content_hash}`` of the source's catalog rows,
            read only when an entry recorded no path.

    Returns:
        ``{stored path as given: original relative path}``.
    """
    recorded = recorded_original_paths(entries)
    out = upload_original_paths(entries, sync_manifest, file_name_map, previous=recorded)
    for path, entry in entries.items():
        stored = normalize_relative_path(path)
        if path in recorded or out.get(path) == stored or not isinstance(entry, Mapping) or not entry.get("sha256"):
            continue
        key = _key_or_none(stored)
        if key is not None and (row_hashes or {}).get(key) == entry["sha256"]:
            out[path] = stored
    return out


def _key_or_none(path: str):
    try:
        return upload_key(path)
    except ValueError:
        return None


def stamp_upload_documents(
    documents: Iterable[Any],
    source_id: Any,
    original_paths: Mapping[str, str],
    entries: Optional[Mapping[str, Any]] = None,
) -> None:
    """Stamp the identity of an upload's files on their parsed documents, before they are chunked.

    The key and ``path`` are the file's original relative path, ``filename``
    its last part. ``title`` is the parser's (an HTML ``<title>``, a PDF's
    title) when it gave one, else the original file name: a title that is
    only the stored name is replaced. ``source`` keeps the stored path.

    Args:
        documents: Parsed documents whose ``extra_info["source"]`` is their file's stored path.
        source_id: The source.
        original_paths: :func:`upload_original_paths` of the files.
        entries: The ``directory_structure`` file entries by stored path, whose
            upload facts (:func:`upload_facts`) go beside the identity.
    """
    for document in documents:
        metadata = getattr(document, "extra_info", None)
        stored = metadata.get("source") if isinstance(metadata, dict) else None
        if not isinstance(stored, str) or not stored:
            continue
        stored_path = normalize_relative_path(stored)
        original = original_paths.get(stored) or stored_path
        try:
            doc_key = upload_key(original)
        except ValueError:
            continue
        filename = posixpath.basename(original)
        title = metadata.get("title")
        if not isinstance(title, str) or not title.strip() or title == posixpath.basename(stored_path):
            title = filename
        stamp_chunk_metadata(metadata, source_id, doc_key, path=original, filename=filename, title=title)
        if entries is not None:
            metadata.update(upload_facts(entries.get(stored, entries.get(stored_path))))


def upload_content_hashes(original_paths: Mapping[str, str], entries: Mapping[str, Any]) -> Dict[str, Any]:
    """Each upload document's content hash, by key: the SHA-256 its ``directory_structure`` entry holds.

    A file stored without one (it failed to parse, or waits for OCR) has none.

    Args:
        original_paths: :func:`upload_original_paths` of the files.
        entries: ``directory_structure`` file entries by stored path.

    Returns:
        ``{doc_key: sha256 or None}``.
    """
    hashes: Dict[str, Any] = {}
    for stored, entry in entries.items():
        key = _key_or_none(original_paths.get(stored) or normalize_relative_path(stored))
        if key is not None and isinstance(entry, Mapping):
            hashes[key] = entry.get("sha256")
    return hashes

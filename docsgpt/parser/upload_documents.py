"""The upload adapter of the document contract (``docsgpt/storage/db/document_identity.py``).

An uploaded file, folder file, archive member or promoted attachment is
stored under a safe name (a part written only in non-Latin letters becomes a
hash), and its chunks' ``source`` is that stored path. Its document key is
the path the user knows instead: the one the client sent, which the
source's ``sync_manifest`` records (client path -> stored path), else the
name ``file_name_map`` kept for a file (loose files only), else the stored path.
"""

from __future__ import annotations

import json
import posixpath
from typing import Any, Dict, Iterable, Mapping

from docsgpt.storage.db.document_identity import normalize_relative_path, stamp_chunk_metadata, upload_key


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
    stored_paths: Iterable[str], sync_manifest: Any = None, file_name_map: Any = None,
) -> Dict[str, str]:
    """The original relative path of each stored file of an upload source.

    A file the manifest names gets the path it was sent under. Another (one
    added later to an existing folder, or a source from before manifests)
    gets its folder as the manifest names it and its name from the map, as
    far as either knows them, and the stored path otherwise. No two files get
    one path (one key): a file whose path is taken keeps its stored path.

    Args:
        stored_paths: The files' paths relative to the source, as stored (each chunk's ``source``).
        sync_manifest: The source's ``sync_manifest`` (or the one the upload built), as a dict or JSON.
        file_name_map: The source's ``file_name_map`` (stored path -> name the file was sent with).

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

    out: Dict[str, str] = {}
    taken: set = set()
    # Paths the manifest gives first, so a guess never takes a path a file was really sent under; then
    # files stored under their own name, so another file sent with that name never takes it from them.
    for given in sorted(stored, key=lambda path: (
        stored[path] not in by_stored, originals[path] != stored[path], stored[path],
    )):
        norm, original = stored[given], originals[given]
        candidates = [original, norm] if original != norm else [norm]
        chosen = next((path for path in candidates if path and _key_or_none(path) not in taken), None)
        count = 2
        while chosen is None:
            candidate = f"{norm}~{count}"
            chosen = candidate if _key_or_none(candidate) not in taken else None
            count += 1
        taken.add(_key_or_none(chosen))
        out[given] = chosen
    return out


def _key_or_none(path: str):
    try:
        return upload_key(path)
    except ValueError:
        return None


def stamp_upload_documents(documents: Iterable[Any], source_id: Any, original_paths: Mapping[str, str]) -> None:
    """Stamp the identity of an upload's files on their parsed documents, before they are chunked.

    The key and ``path`` are the file's original relative path, ``filename``
    its last part. ``title`` is the parser's (an HTML ``<title>``, a PDF's
    title) when it gave one, else the original file name: a title that is
    only the stored name is replaced. ``source`` keeps the stored path.

    Args:
        documents: Parsed documents whose ``extra_info["source"]`` is their file's stored path.
        source_id: The source.
        original_paths: :func:`upload_original_paths` of the files.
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

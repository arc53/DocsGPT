"""Source document management chunk management."""

import math
import re
import uuid
from contextlib import nullcontext
from typing import Any, Dict, List, Mapping, Optional

from flask import current_app, jsonify, make_response, request
from flask_restx import fields, Namespace, Resource

from docsgpt.api import api
from docsgpt.api.user.base import get_vector_store
from docsgpt.api.user.resource_access import AccessDenied
from docsgpt.api.user.sources.access import SOURCE_BUSY, denied_response, edit_lock, load_source, store_refusal
from docsgpt.api.user.utils import error_response
from docsgpt.core.settings import settings
from docsgpt.guardrails import injection_scoring
from docsgpt.guardrails.checks.model_injection import FLAG_THRESHOLD, THRESHOLD
from docsgpt.parser import incremental
from docsgpt.retriever.labels import (
    DATE_KEYS,
    _stored_folder,
    author_of,
    chunk_key,
    document_id_of,
    location_text,
    locator_of,
    origin_date,
)
from docsgpt.storage.db.document_identity import (
    _FILE_FIELDS,
    CHUNK_ORIGIN_FIELD,
    MANUAL_ORIGIN,
    _keyed_by_title,
    is_manual_chunk,
    manual_chunk_entry,
    normalize_relative_path,
)
from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
from docsgpt.storage.db.repositories.sources import AllowlistFull, SourcesRepository
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.storage.db.source_config import SourceConfig
from docsgpt.storage.db.source_record import same_model, source_model
from docsgpt.utils import check_required_fields, num_tokens_from_string
from docsgpt.vectorstore.base import InvalidChunkMetadataError, ParentClearError
from docsgpt.vectorstore.index_lock import SourceBusy

sources_chunks_ns = Namespace(
    "sources", description="Source document management operations", path="/api"
)

#: Chunk texts one source's owner may mark safe from prompt-injection screening.
INJECTION_REVIEW_MAX = 1000
_CONTENT_HASH = re.compile(r"[0-9a-f]{64}")

_BUSY_NOTE = " 409 (code source_busy) while a sync or page change on the source runs."
_MODEL_NOTE = (
    " 409 (code embedding_model_mismatch, with source_model and current_model) when the source was indexed "
    "with another embedding model: re-ingest it to edit its chunks."
)


def _resolve_source(doc_id: str, user: str, action: str = "use") -> dict:
    """Resolve a source (UUID or legacy ObjectId) the caller may ``action`` on.

    ``use`` (browse chunks) is open to every role; ``edit`` (add / delete /
    update chunks) needs owner or team editor. The vector partition is keyed
    by source id, so a team editor's write needs no owner id.

    Args:
        doc_id: Source id from the request.
        user: The caller's ``sub``.
        action: ``use`` for reads, ``edit`` for chunk writes.

    Returns:
        dict: The source row (PG UUID in ``id``).

    Raises:
        AccessDenied: 404 when not visible, 403 when the role can't do it.
    """
    with db_readonly() as conn:
        doc, _ra = load_source(conn, doc_id, user, action)
    return doc


#: The code of a chunk write refused because the source's index was built by another embedding model.
MODEL_MISMATCH = "embedding_model_mismatch"
#: The code of a chunk add refused because the source is a wiki, as a sync of one is refused.
WIKI_SOURCE = "wiki"


def _is_wiki_source(doc: dict) -> bool:
    """Whether a source row is a wiki: made as one, or converted into one (its config's ``kind``)."""
    return doc.get("type") == "wiki" or SourceConfig.parse(doc.get("config")).kind == "wiki"


def _wiki_add_refusal(doc: dict):
    """The 409 for a chunk added by hand to a wiki source, or ``None`` for any other source.

    A wiki's chunks are cut from its pages: a page's change purges the
    chunks at its path and embeds the page again, and a model rebuild
    re-embeds the pages only. A chunk added by hand would answer success
    and then be deleted, or be left out of the rebuild in the old model's
    space. Its text belongs in a page, which the wiki page route writes.

    Args:
        doc: The source row.

    Returns:
        Optional[Response]: The refusal (code ``wiki``), or ``None``.
    """
    if not _is_wiki_source(doc):
        return None
    return error_response(
        "A wiki's chunks are made from its pages and are replaced when a page changes, so chunks can't be added "
        "to a wiki by hand. Add the text to a wiki page instead (PUT /api/sources/<source_id>/wiki/page).",
        409,
        code=WIKI_SOURCE,
    )


def _model_refusal(doc: dict):
    """The 409 for a chunk add or edit on a source built by another embedding model, or ``None``.

    A chunk embedded with the current model in an index built by another
    would mix two vector spaces in one index, and the source's model can't
    be assumed loadable after a switch: the source has to be re-ingested.
    A wiki can't be: its first page edit re-embeds every page, as
    ``docsgpt reembed`` does. A delete embeds nothing and is not refused; a
    wiki page edit takes its own route, and an add to a wiki is refused
    before this (:func:`_wiki_add_refusal`).

    Args:
        doc: The source row.

    Returns:
        Optional[Response]: The refusal (code ``embedding_model_mismatch``), or ``None``.
    """
    built_with = source_model(doc)
    if same_model(built_with, settings.EMBEDDINGS_NAME):
        return None
    if _is_wiki_source(doc):
        remedy = "To re-embed it with the current model, edit one of its pages or run docsgpt reembed."
    else:
        remedy = "Re-ingest it to edit its chunks."
    return error_response(
        f"This source was indexed with {built_with}, and the current embedding model is "
        f"{settings.EMBEDDINGS_NAME}. {remedy}",
        409,
        code=MODEL_MISMATCH,
        source_model=built_with,
        current_model=settings.EMBEDDINGS_NAME,
    )


#: The metadata a chunk added by hand takes from the caller: its title and the file it was added under.
#: Its place in a document, its ordinal, its document's identity, dates, author and link are the
#: ingest's and the catalog's; ``source_id`` is the source's own.
MANUAL_CHUNK_FIELDS = ("title", "source", "path", "filename", "file_path", "file_name")


def _manual_chunk_fields(metadata: dict) -> Optional[Dict[str, Any]]:
    """The fields of :data:`MANUAL_CHUNK_FIELDS` the caller sent; ``None`` when one is neither text nor null."""
    fields = {key: metadata[key] for key in MANUAL_CHUNK_FIELDS if key in metadata}
    if any(value is not None and not isinstance(value, str) for value in fields.values()):
        return None
    return fields


def _manual_chunk_metadata(source_id: str, metadata: dict) -> dict:
    """A hand-added chunk's metadata: marked manual and tied to the document it was added to (D23).

    Only :data:`MANUAL_CHUNK_FIELDS` are taken from the caller; ``source_id``
    is set to the source. The document is the one the caller names by
    ``doc_id`` when it is this source's, else the one at the path the chunk
    was added under (``path``, else ``source``). The chunk takes that
    document's identity (``doc_id``, ``doc_key``, ``path``, ``filename``,
    ``url``) and its title when the caller gave none. Without one it is
    unattached: an identity the caller sent is dropped, never trusted. A
    lookup that fails leaves it unattached.

    Args:
        source_id: The source.
        metadata: The metadata the caller sent, its fields already checked
            (:func:`_manual_chunk_fields`).

    Returns:
        The metadata to store, without ``token_count``.
    """
    meta = {key: metadata[key] for key in MANUAL_CHUNK_FIELDS if key in metadata}
    meta["source_id"] = source_id
    meta[CHUNK_ORIGIN_FIELD] = MANUAL_ORIGIN
    row = None
    try:
        with db_readonly() as conn:
            repo = SourceDocumentsRepository(conn)
            if metadata.get("doc_id"):
                row = repo.get(source_id, metadata["doc_id"])
            if row is None:
                path = metadata.get("path") or metadata.get("source")
                row = repo.get_by_path(source_id, path) if isinstance(path, str) else None
    except Exception as err:  # noqa: BLE001 - the chunk is still added, unattached
        current_app.logger.warning(f"Could not find the document of a chunk added to source {source_id}: {err}")
    if row is None:
        return meta
    meta.update({"doc_id": str(row["id"]), "doc_key": row["doc_key"]})
    for name in ("path", "filename", "url"):
        if row.get(name):
            meta[name] = row[name]
    if not str(meta.get("title") or "").strip() and row.get("title"):
        meta["title"] = row["title"]
    return meta


def _note_manual_chunks(doc: dict, metadata: dict) -> None:
    """Add a chunk added by hand to the source's ``metadata.manual_chunks``, before the chunk is stored.

    A full rebuild reads the index for chunks added by hand only when the
    mark is set, so a chunk stored without it would be lost at the next one:
    the mark goes first, and a mark that can't be written stops the add.
    Called holding the source's edit lock, and appended in the database, not
    from the row the caller read before taking the lock: a removal may have
    cleared the mark since.

    Args:
        doc: The source row.
        metadata: The chunk's metadata, as it will be stored.

    Raises:
        Exception: The mark was not written (the database failed, or the row is gone).
    """
    with db_session() as conn:
        if not SourcesRepository(conn).add_manual_chunk_entry(
            str(doc["id"]), doc.get("user_id"), manual_chunk_entry(metadata),
        ):
            raise RuntimeError(f"Source {doc.get('id')} is gone: no chunk added by hand can be marked on it")


def _unnote_manual_chunk(doc: dict, store: Any) -> None:
    """Rewrite the mark from the index after a chunk noted by ``_note_manual_chunks`` failed to store; best effort.

    From a listing that raises when it fails: a lenient one reads a failure
    as "no chunks", and clearing the mark wrongly would lose them at the next
    rebuild. When the index can't be listed the extra entry stays: the tree
    counts one chunk too many until the next rebuild or delete writes the mark.

    Args:
        doc: The source row.
        store: The source's vector store.
    """
    try:
        entries = manual_chunk_entries(incremental.manual_chunks(store))
    except Exception as err:  # noqa: BLE001 - the add answers its own error
        current_app.logger.warning(f"Could not list source {doc.get('id')} to tidy its manual-chunks mark: {err}")
        return
    write_manual_mark(doc, entries)


def tree_file_paths(structure: Any, prefix: str = "") -> set:
    """The file paths of a source's ``directory_structure``: every node with a ``type``, as the file tree reads it."""
    paths: set = set()
    if not isinstance(structure, dict):
        return paths
    for name, node in structure.items():
        path = f"{prefix}/{name}" if prefix else str(name)
        if isinstance(node, dict) and node.get("type"):
            paths.add(path)
        elif isinstance(node, dict):
            paths |= tree_file_paths(node, path)
    return paths


def _attached(metadata: dict, tree_paths: set) -> bool:
    """Whether a chunk names a file the tree still holds, matched as ``_chunk_matches_path`` matches one."""
    return any(path in tree_paths for path in _named_paths(metadata))


def unattached_manual_chunks(chunks: List[dict], structure: Any) -> List[dict]:
    """The chunks added by hand whose document the source's tree no longer holds, or that never had one (D23).

    The file tree lists them under "Added by hand"; a hand-added chunk whose
    file is still there is listed with that file's chunks.
    """
    tree_paths = tree_file_paths(structure)
    return [
        chunk for chunk in chunks
        if is_manual_chunk(chunk.get("metadata")) and not _attached(chunk.get("metadata") or {}, tree_paths)
    ]


def _chunk_tokens(chunk: dict) -> int:
    """A chunk's token count: its stored ``token_count``, else counted from its text (a display figure)."""
    metadata = chunk.get("metadata") or {}
    if _has_usable_token_count(metadata):
        # Through float: a store may hand the count back as text such as "12.0", which ``int`` refuses.
        return int(float(metadata["token_count"]))
    return num_tokens_from_string(chunk.get("text") or "")


def manual_chunk_entries(chunks: List[dict]) -> List[dict]:
    """The ``manual_chunks`` entries of a listing: one per chunk added by hand, in listing order."""
    return [
        manual_chunk_entry({**(chunk.get("metadata") or {}), "token_count": _chunk_tokens(chunk)})
        for chunk in chunks
        if is_manual_chunk(chunk.get("metadata"))
    ]


def manual_chunk_counts(entries: List[Any], structure: Any) -> Dict[str, int]:
    """How many chunks were added by hand, how many of them have no file in the tree, and those ones' tokens (D23).

    Read from the source's ``manual_chunks`` mark, not its index. The file
    tree's "Added by hand" group shows the unattached count and tokens; the
    re-ingest prompt says how many chunks its "Also remove chunks added by
    hand" would delete.

    Args:
        entries: The mark's entries (``manual_chunk_entry``).
        structure: The source's ``directory_structure``.

    Returns:
        ``{"total": n, "unattached": u, "unattached_tokens": t}``.
    """
    tree_paths = tree_file_paths(structure)
    total = unattached = tokens = 0
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        total += 1
        if not _attached(entry, tree_paths):
            unattached += 1
            count = entry.get("tokens")
            tokens += count if isinstance(count, int) and not isinstance(count, bool) else 0
    return {"total": total, "unattached": unattached, "unattached_tokens": tokens}


def write_manual_mark(doc: dict, entries: List[dict]) -> None:
    """Replace the source's ``metadata.manual_chunks`` with ``entries``, dropping it when there are none.

    Written from a listing of the whole index, holding the source's edit
    lock. Best effort: a write that fails leaves the mark as it was, still
    set, so the file tree's "Added by hand" count is only off until the next
    delete or edit of a chunk added by hand writes it again.

    Args:
        doc: The source row.
        entries: One per chunk added by hand (``manual_chunk_entry``).
    """
    try:
        with db_session() as conn:
            repo = SourcesRepository(conn)
            if entries:
                repo.set_metadata_key(str(doc["id"]), doc.get("user_id"), "manual_chunks", entries)
            else:
                repo.remove_metadata_key(str(doc["id"]), doc.get("user_id"), "manual_chunks")
    except Exception as err:  # noqa: BLE001 - the chunks are written; only the tree's count lags
        current_app.logger.warning(f"Could not update the manual-chunks mark of source {doc.get('id')}: {err}")


class ManualChunksLeft(Exception):
    """A removal of the chunks added by hand that deleted fewer than it listed: the rest stay, in the mark.

    Attributes:
        removed: How many went, counted as :func:`remove_manual_chunks` counts them.
        left: How many the index still holds.
    """

    def __init__(self, removed: int, left: int):
        super().__init__(f"{left} chunk(s) added by hand could not be removed ({removed} were)")
        self.removed = removed
        self.left = left


def remove_manual_chunks(doc: dict, lock_held: bool = False) -> int:
    """Delete every chunk added by hand to a source (D23: a re-ingest asked to), under its index lock.

    They go in one ``delete_chunks`` call; when it deletes fewer than
    listed, the store is listed again to know which went. Their graph links
    go with them and the source's totals drop; the source's
    ``manual_chunks`` mark is written from what is left (dropped when
    nothing is) before the lock is released. Before the delete, they are
    taken out of what a rebuild in place that failed part way carries
    (``_forget_carried_manual_chunks``), which its half-built index mostly lacks.

    Args:
        doc: The source row.
        lock_held: The caller holds the source's edit lock already (the
            reingest route, which looks up and claims its key under the same hold).

    Returns:
        How many chunks were deleted: those of the index, and those only
        such a rebuild carried, each counted once.

    Raises:
        SourceBusy: A sync or another edit holds the source (not raised with ``lock_held``).
        ManualChunksLeft: The store deleted fewer than listed; raised once
            the counts, graph links and mark are written for those that went.
        Exception: Whatever listing, deleting or writing that record raised.
    """
    with nullcontext() if lock_held else edit_lock(str(doc["id"])):
        store = get_vector_store(str(doc["id"]))
        # A listing that fails raises: read as "no chunks", it would remove none and clear the mark.
        manual = incremental.manual_chunks(store)
        # Before the delete, and raising: a failed rebuild in place would otherwise embed them again.
        in_index = {incremental.chunk_identity(chunk) for chunk in manual}
        only_carried = {incremental.chunk_identity(chunk) for chunk in _forget_carried_manual_chunks(doc)} - in_index
        # One call: a store that saves per write (FAISS) saves the index once, not once per chunk.
        removed = store.delete_chunks([str(chunk["doc_id"]) for chunk in manual]) if manual else 0
        left = incremental.manual_chunks(store) if removed != len(manual) else []
        left_ids = {str(chunk["doc_id"]) for chunk in left}
        gone = [chunk for chunk in manual if str(chunk["doc_id"]) not in left_ids]
        for chunk in gone:
            _adjust_counts(doc, text_removed=chunk.get("text") or "", chunks=-1)
            _delete_graph_chunk(doc, str(chunk["doc_id"]))
        # Still under the lock: a chunk added right after it releases sets the mark again.
        write_manual_mark(doc, manual_chunk_entries(left))
    if left:
        raise ManualChunksLeft(len(gone) + len(only_carried), len(left))
    return len(gone) + len(only_carried)


def _forget_carried_manual_chunks(doc: dict, chunks: Optional[List[Any]] = None) -> List[dict]:
    """Take chunks added by hand out of what a rebuild in place that failed part way carries.

    Such a rebuild (Milvus, Elasticsearch, MongoDB) leaves the chunks it
    carries in ``sources.remote_files`` (``incremental.REBUILD_CARRY_KIND``),
    and its retry embeds them again. A chunk removed, deleted or edited since
    must go from there too, or the retry brings it (or its old text) back.
    The caller holds the source's edit lock, which the rebuild also takes.
    The record's kept files and the record itself stay: its kind is what
    makes the next sync a full rebuild.

    Args:
        doc: The source row.
        chunks: The chunks to take out, as the store lists them (matched by
            ``incremental.chunk_identity``); ``None`` takes out every one.

    Returns:
        The record's entries taken out; none when the source has no such record.

    Raises:
        Exception: The record could not be read or written.
    """
    from docsgpt.vectorstore.vector_creator import VectorCreator

    store_class = VectorCreator.store_class(settings.VECTOR_STORE)
    if store_class.builds_index_files() or store_class.supports_staged_rebuild():
        # Its rebuild never deletes the live index first, so it leaves no such record.
        return []
    source_id = str(doc["id"])
    with db_session() as conn:
        repo = SourcesRepository(conn)
        # The kind alone: a manifest of a large selection runs to megabytes.
        if repo.get_remote_files_kind(source_id) != incremental.REBUILD_CARRY_KIND:
            return []
        # Read again under the row lock, as the worker writes it.
        row = repo.get_for_update(source_id)
        record = incremental._manifest_object(repo.get_remote_files(source_id)) if row else None
        if record is None or record.get("kind") != incremental.REBUILD_CARRY_KIND:
            return []
        names = None if chunks is None else {incremental.chunk_identity(chunk) for chunk in chunks}
        gone: List[dict] = []
        kept: List[dict] = []
        for chunk in (c for c in record.get("manual") or [] if isinstance(c, dict)):
            (gone if names is None or incremental.chunk_identity(chunk) in names else kept).append(chunk)
        if gone:
            repo.update(source_id, row.get("user_id"), {"remote_files": {**record, "manual": kept}})
    return gone


def _carry_manual_chunks_back(doc: dict, chunks: List[dict]) -> None:
    """Put entries :func:`_forget_carried_manual_chunks` took out back in the record, for an edit that failed.

    Best effort, never raises: the edit answers 500 either way. The caller
    still holds the source's edit lock, so the rebuild cannot have finished
    since; a record of another kind is left alone all the same.

    Args:
        doc: The source row.
        chunks: The record's entries taken out, as that helper returned them.
    """
    source_id = str(doc["id"])
    try:
        with db_session() as conn:
            repo = SourcesRepository(conn)
            row = repo.get_for_update(source_id)
            record = incremental._manifest_object(repo.get_remote_files(source_id)) if row else None
            if record is None or record.get("kind") != incremental.REBUILD_CARRY_KIND:
                return
            kept = [c for c in record.get("manual") or [] if isinstance(c, dict)]
            repo.update(source_id, row.get("user_id"), {"remote_files": {**record, "manual": [*kept, *chunks]}})
    except Exception as err:  # noqa: BLE001 - the edit has failed already
        current_app.logger.error(
            f"Could not put {len(chunks)} chunk(s) added by hand back in what a failed rebuild of source "
            f"{source_id} carries, which loses them if the edit lost them from the index: {err}"
        )


def _adjust_counts(doc: dict, text_added: str = "", text_removed: str = "", chunks: int = 0) -> None:
    """Move the source's index totals by one chunk write, best effort.

    Args:
        doc: The source row.
        text_added: Text the write put in the index.
        text_removed: Text it took out.
        chunks: Chunks added (negative: removed).
    """
    try:
        with db_session() as conn:
            SourcesRepository(conn).adjust_counts(
                str(doc["id"]),
                tokens=num_tokens_from_string(text_added) - num_tokens_from_string(text_removed),
                chunks=chunks,
                byte_size=len(text_added.encode("utf-8")) - len(text_removed.encode("utf-8")),
            )
    except Exception as err:  # noqa: BLE001 - the chunk is written; only its totals lag
        current_app.logger.warning(f"Could not update the counts of source {doc.get('id')}: {err}")


def _remap_graph_chunk(doc: dict, old_chunk_id: str, new_chunk_id: str) -> None:
    """Move a graphrag source's links from an edited chunk's old id to its new one.

    Only needed when the store's ``update_chunk`` fell back to re-adding the
    chunk under a new id (stores that update in place keep the id). A failure
    propagates so the caller can report incomplete graph maintenance.

    Args:
        doc: The resolved source row.
        old_chunk_id: The edited chunk's previous id.
        new_chunk_id: The id the edit was saved under.
    """
    from docsgpt.storage.db.source_config import SourceConfig

    if SourceConfig.parse(doc.get("config")).kind != "graphrag":
        return
    from docsgpt.graphrag.store import GraphStore

    graph_store = GraphStore()
    source_id = str(doc["id"])
    graph_store.record_pending_chunk_remaps(source_id, {old_chunk_id: new_chunk_id})
    graph_store.apply_pending_chunk_remaps(source_id)


def _has_usable_token_count(metadata: dict) -> bool:
    """Whether ``metadata`` already carries a count worth showing.

    Stores round-trip metadata differently -- pgvector keeps JSON types, the
    Mongo backend can hand back strings -- so a numeric string counts as
    recorded. Anything else (missing, empty, non-numeric, zero, negative, or
    non-finite) does not: ``float("inf")`` is greater than zero but is not a
    number of tokens, and it reaches ``toLocaleString`` in the UI as "∞".

    Args:
        metadata: A chunk's metadata mapping.

    Returns:
        True when ``token_count`` holds a finite positive number.
    """
    raw = metadata.get("token_count")
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return False
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return False
    return math.isfinite(value) and value > 0


#: The chunk metadata a chunk route returns: the document a chunk belongs to (its id, path, file name, title,
#: link, the older ``source`` / ``file_path`` / ``file_name`` and an S3 object's ``key``), where in it the chunk sits (``loc``,
#: ``ordinal``), the document's dates and author (the facts answers cite it by, D27), whether it was added by
#: hand, and its token count. Anything else a store holds (offsets, parent windows, upstream ``origin`` facts,
#: whatever a loader or the chunk API wrote) stays in the store.
CHUNK_METADATA_ALLOWLIST: tuple = (
    "doc_id", "path", "filename", "title", "url", "source", "file_path", "file_name", "key",
    "loc", "ordinal",
    *DATE_KEYS,
    "author",
    CHUNK_ORIGIN_FIELD,
    "token_count",
)


def allowlisted_chunk_metadata(metadata: Any) -> Dict[str, Any]:
    """The part of a chunk's stored metadata a chunk route may return (:data:`CHUNK_METADATA_ALLOWLIST`).

    Args:
        metadata: The chunk's stored metadata; anything but a dict reads as empty.

    Returns:
        dict: The allowlisted keys the metadata holds, values unchanged.
    """
    if not isinstance(metadata, dict):
        return {}
    return {key: metadata[key] for key in CHUNK_METADATA_ALLOWLIST if key in metadata}


def _ordinal(metadata: dict) -> Optional[float]:
    """The chunk's place in its document (``ordinal``, M05) as a number; ``None`` when it has no readable one."""
    value = metadata.get("ordinal")
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return None
    if isinstance(value, (int, float)) and math.isfinite(value):
        return float(value)
    return None


def in_document_order(chunks: List[dict]) -> List[dict]:
    """``chunks`` with each document's chunks in ``ordinal`` order, so "chunk n" is the n-th of its document.

    Documents (by ``metadata.doc_id``) keep the order the store first lists them in. Within one, chunks with an
    ordinal come first, by it; those without one (added by hand, or stored before ordinals) follow in store
    order. Chunks with no document id are one group, in store order, so a legacy source lists as it always did.

    Args:
        chunks: The store's chunks, in its order.

    Returns:
        list: The same chunks, reordered; the sort is stable.
    """
    groups: Dict[Any, int] = {}
    keyed = []
    for index, chunk in enumerate(chunks):
        metadata = chunk.get("metadata") if isinstance(chunk.get("metadata"), dict) else {}
        document = metadata.get("doc_id") if isinstance(metadata.get("doc_id"), str) else None
        group = groups.setdefault(document, len(groups))
        # Ordinals restart per document: in the no-document group they would interleave documents.
        ordinal = _ordinal(metadata) if document is not None else None
        keyed.append(((group, ordinal is None, ordinal or 0.0, index), chunk))
    keyed.sort(key=lambda pair: pair[0])
    return [chunk for _, chunk in keyed]


def _with_token_counts(chunks: list) -> list:
    """Fill in ``metadata.token_count`` for chunks that were stored without one.

    Ingestion records a per-chunk count in the embedding model's tokenizer,
    but chunks indexed before that was written -- and any path that rebuilt a
    chunk's metadata from scratch -- reach the UI without the key, which then
    renders a bare "-". The count recomputed here is cl100k rather than the
    embedding model's tokenizer: it is a display fallback, and loading the
    model's tokenizer would put a Hugging Face download in the request path.

    Only the page being returned is counted, so the cost is bounded by
    ``per_page`` rather than by the size of the index.

    Args:
        chunks: The chunk dicts about to be serialised.

    Returns:
        The same list, with each chunk's metadata normalised to a dict that
        carries a ``token_count``.
    """
    for chunk in chunks:
        metadata = chunk.get("metadata") or {}
        if not _has_usable_token_count(metadata):
            metadata["token_count"] = num_tokens_from_string(chunk.get("text") or "")
        chunk["metadata"] = metadata
    return chunks


def _named_paths(metadata: Mapping) -> Dict[str, int]:
    """The tree paths a chunk names, each with how closely: lower is closer.

    0: its ``source`` is the path (an upload's chunk names the stored file, as
    the tree does). 1: another file field (``path``, ``file_path``) is the
    path, or a field is once normalised (an older wiki chunk's ``/guide/a.md``),
    or its ``key`` is, or a remote chunk's title is. 2: a field only ends with
    it at a ``/`` boundary, which is taken only from a value that cannot be a
    path in the source:

    - where a worker stored the file (``retriever.labels._stored_folder``):
      the old upload folder's layout, a temp or data directory; never for a
      wiki page, whose tree path can look like one;
    - the ``source`` of a chunk with no relative ``path`` or ``file_path``
      (stamped before document identity);
    - a link ``source`` of a chunk with no ``path``, ``file_path`` or ``key``.

    A file with a relative path is that file only: a root ``README.md`` never
    claims ``docs/README.md`` through its GitHub address, nor an S3 root
    ``a.pdf`` the key ``docs/a.pdf``.

    Args:
        metadata: The chunk's stored metadata, or a ``manual_chunks`` entry.

    Returns:
        dict: Each path the chunk names, with its closeness.
    """
    named: Dict[str, int] = {}

    def note(path: Any, rank: int) -> None:
        if isinstance(path, str) and path and rank < named.get(path, 3):
            named[path] = rank

    relative = any(
        isinstance(metadata.get(name), str) and metadata[name] and "://" not in metadata[name]
        for name in ("path", "file_path")
    )
    wiki_page = metadata.get("page_id") is not None
    for name in _FILE_FIELDS:
        value = metadata.get(name)
        if not isinstance(value, str) or not value:
            continue
        note(value, 0 if name == "source" else 1)
        if "://" in value:
            ends = name == "source" and not (relative or metadata.get("key"))
        else:
            note(normalize_relative_path(value), 1)
            stored = not wiki_page and bool(_stored_folder(value))
            ends = stored or (name == "source" and not relative)
        if ends:
            parts = value.split("/")
            for start in range(1, len(parts)):
                note("/".join(parts[start:]), 2)
    note(metadata.get("key"), 1)
    if _keyed_by_title(metadata):
        note(metadata.get("title"), 1)
    return named


def _chunk_matches_path(metadata: dict, path: str) -> bool:
    """Return whether a chunk belongs to the tree file at ``path``, as :func:`_named_paths` names files.

    Args:
        metadata: The chunk's stored metadata.
        path: The file's key path in the source's ``directory_structure``.

    Returns:
        True when the chunk's document ``path``, ``source``, ``file_path`` or
        ``key`` names that file, or when the worker could only have keyed it
        by title: a remote ingest (web page, Reddit post) whose chunks carry
        no ``file_path`` or ``key`` (see ``remote_worker``). Sources ingested
        that way stay browsable without a re-ingest.
    """
    return path in _named_paths(metadata)


def _injection_level(p) -> str | None:
    """``high`` from the threshold a blocking control acts at, ``suspected`` from the flag threshold."""
    if p is None:
        return None
    if p >= THRESHOLD:
        return "high"
    return "suspected" if p >= FLAG_THRESHOLD else None


def _with_injection(chunks: list, doc: dict) -> list:
    """Attach each chunk's prompt-injection score as ``injection``, from the score cache in one query.

    ``{content_hash, p, level, allowed}``: the sha256 of the text (what
    ``injection_review`` takes), the cached probability (``None`` before the
    chunk was scored), ``high`` or ``suspected`` or ``None``, and whether the
    owner marked it safe. ``None`` instead while the operator has not enabled
    the model (``DECISION_INJECTION_ENABLED``).

    Args:
        chunks: The chunk dicts.
        doc: The source row, for its owner allowlist.

    Returns:
        The same list.
    """
    if not settings.DECISION_INJECTION_ENABLED:
        for chunk in chunks:
            chunk["injection"] = None
        return chunks
    review = ((doc.get("metadata") or {}).get("injection_review") or {})
    allowed = set(review.get("allowed") or []) if isinstance(review, dict) else set()
    texts = [chunk.get("text") or "" for chunk in chunks]
    for chunk, text, score in zip(chunks, texts, injection_scoring.lookup(texts)):
        p = round(score.p, 4) if score is not None else None
        digest = injection_scoring.content_hash(text)
        chunk["injection"] = {
            "content_hash": digest, "p": p, "level": _injection_level(p), "allowed": digest in allowed,
        }
    return chunks


@sources_chunks_ns.route("/get_chunks")
class GetChunks(Resource):
    @api.doc(
        description=(
            "Retrieves chunks from a document, optionally filtered by file path and search term. Each document's "
            "chunks come in their order in it (``ordinal``); chunks without one follow in the store's order. A "
            "chunk's ``metadata`` holds only its document's identity (``doc_id``, ``path``, ``filename``, "
            "``title``, ``url``, the older ``source``), its place (``loc``, ``ordinal``), the document's dates and "
            "``author``, ``chunk_origin`` and ``token_count``"
        ),
        params={
            "id": "The document ID",
            "page": "Page number for pagination",
            "per_page": "Number of chunks per page",
            "path": "Optional: Filter chunks by relative file path",
            "search": "Optional: Search term to filter chunks by title or content",
            "injection": (
                "Optional: `flagged` keeps the chunks whose cached prompt-injection score is suspected or high "
                "(marked safe ones included)"
            ),
            "manual": (
                "Optional: `unattached` lists only the chunks added by hand whose document the source no longer "
                "holds (the file tree's Added by hand group)"
            ),
            "locate": (
                "Optional: a chunk id. The page returned is the one that holds it (``page`` is then ignored) and "
                "``position`` is its 1-based place in the list; ``position`` is null when the list doesn't hold it "
                "(the page asked for is returned) or no id was sent"
            ),
        },
    )
    def get(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        doc_id = request.args.get("id")
        page = int(request.args.get("page", 1))
        per_page = int(request.args.get("per_page", 10))
        path = request.args.get("path")
        search_term = request.args.get("search", "").strip().lower()
        flagged_only = request.args.get("injection") == "flagged"
        unattached_only = request.args.get("manual") == "unattached"
        locate = request.args.get("locate")

        if not doc_id:
            return make_response(jsonify({"error": "Invalid doc_id"}), 400)
        try:
            doc = _resolve_source(doc_id, user)
        except AccessDenied as err:
            return denied_response(err)
        except Exception as e:
            current_app.logger.error(f"Error resolving source: {e}", exc_info=True)
            return make_response(jsonify({"error": "Invalid doc_id"}), 400)
        resolved_id = str(doc["id"])
        try:
            store = get_vector_store(resolved_id)
            chunks = store.get_chunks()
            if unattached_only:
                chunks = unattached_manual_chunks(chunks or [], doc.get("directory_structure"))

            filtered_chunks = []
            for chunk in chunks:
                # A stored null (metadata, title or text) reads as empty.
                metadata = chunk.get("metadata") or {}

                if path and not _chunk_matches_path(metadata, path):
                    continue
                if search_term:
                    text_match = search_term in str(chunk.get("text") or "").lower()
                    title_match = search_term in str(metadata.get("title") or "").lower()

                    if not (text_match or title_match):
                        continue
                filtered_chunks.append(chunk)
            chunks = filtered_chunks
            if flagged_only:
                # Every chunk is scored up front so the page and the total
                # count only the flagged ones.
                chunks = [
                    c for c in _with_injection(chunks, doc)
                    if c["injection"] is not None and c["injection"]["level"] is not None
                ]

            chunks = in_document_order(chunks)
            total_chunks = len(chunks)
            # A store that edits by re-adding (Milvus) moves the chunk under a new id: the reader follows it here.
            position = next(
                (index + 1 for index, chunk in enumerate(chunks) if locate and str(chunk.get("doc_id")) == locate),
                None,
            )
            if position is not None and per_page > 0:
                page = (position - 1) // per_page + 1
            start = (page - 1) * per_page
            end = start + per_page
            paginated_chunks = _with_token_counts(
                [{**chunk, "metadata": allowlisted_chunk_metadata(chunk.get("metadata"))}
                 for chunk in chunks[start:end]]
            )
            if not flagged_only:
                _with_injection(paginated_chunks, doc)

            return make_response(
                jsonify(
                    {
                        "page": page,
                        "per_page": per_page,
                        "total": total_chunks,
                        "position": position,
                        "chunks": paginated_chunks,
                        "path": path if path else None,
                        "search": search_term if search_term else None,
                        "injection": "flagged" if flagged_only else None,
                    }
                ),
                200,
            )
        except Exception as e:
            current_app.logger.error(f"Error getting chunks: {e}", exc_info=True)
            return make_response(jsonify({"success": False}), 500)


_CHUNK_KEY = re.compile(r"[0-9a-f]{32}")
# The start of a passage is enough to find it; a cap keeps the scan's needle small.
_EXCERPT_MAX = 200


def _document_id(raw: Optional[str]) -> Any:
    """A citation's ``doc_id`` parameter as a canonical UUID; ``None`` when absent, ``False`` when malformed."""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return str(uuid.UUID(raw))
    except ValueError:
        return False


def _citation_source(doc: dict, access: dict) -> dict:
    """What a citation reader needs about the chunk's source.

    Enough to name it, pick its view in Knowledge (``kind``, ``isNested``)
    and gate its actions, without the behaviour config a viewer may not see.

    Args:
        doc: The source row.
        access: ``ResourceAccess.payload()`` for the caller.

    Returns:
        dict: ``id``, ``name``, ``type``, ``kind``, ``last_synced_at`` (``date``, its old name), ``retriever``,
        ``isNested``, ``access`` and ``allowed_actions``.
    """
    kind = "wiki" if doc.get("type") == "wiki" else SourceConfig.parse(doc.get("config")).kind
    return {
        "id": str(doc["id"]),
        "name": doc.get("name", ""),
        "type": doc.get("type") or "file",
        "kind": kind,
        "date": doc.get("date", ""),
        "last_synced_at": doc.get("date"),
        "retriever": SourceConfig.parse(doc.get("config")).retrieval.retriever,
        "isNested": bool(doc.get("directory_structure")),
        **access,
    }


def _citation_labels(metadata: dict) -> dict:
    """The current chunk's provenance, as retrieval labels it: ``location`` and its ``loc``, ``date`` and ``author``.

    Derived with the retriever's own label functions, so the reader shows what a
    citation made today would carry, and allowlisted: nothing else of the stored
    metadata is read here. ``loc`` holds the parts the English ``location`` is
    worded from (``retriever.labels.locator_of``), which the reader words in
    the UI language.

    Args:
        metadata: The chunk's stored metadata.

    Returns:
        dict: The labels the chunk knows; an unknown one is left out.
    """
    locator = locator_of(metadata)
    labels = {
        "location": location_text(locator),
        "loc": locator,
        "date": origin_date(metadata),
        "author": author_of(metadata),
    }
    return {name: value for name, value in labels.items() if value}


def _document_indexed_at(source_id: str, metadata: dict) -> Optional[str]:
    """When the chunk's document's current revision was indexed, from the source's catalog.

    Read by the chunk's own document id and the source it was found in, so an id
    written into chunk metadata never reads another source's row.

    Args:
        source_id: The source the chunk was found in.
        metadata: The chunk's stored metadata.

    Returns:
        str | None: The ISO time, or ``None`` for a legacy chunk or a document the catalog lacks.
    """
    doc_id = document_id_of(metadata)
    if not doc_id:
        return None
    try:
        with db_readonly() as conn:
            row = SourceDocumentsRepository(conn).get(source_id, doc_id)
    except Exception as e:
        current_app.logger.warning(f"Error reading document {doc_id} of {source_id}: {e}", exc_info=True)
        return None
    return (row or {}).get("indexed_at") or None


def _cited_text_intact(store: Any, key: str, excerpt: Optional[str], chunk: dict) -> bool:
    """Whether the cited text is still in the found chunk's document word for word, only cut differently.

    A lookup that can't tell (no excerpt, a store that can't list its chunks,
    a failed read) says no, so the reader keeps its "changed" warning rather
    than vouching for text it did not check.

    Args:
        store: The source's vector store.
        key: The citation's chunk key.
        excerpt: The start of the cited text, as the answer saved it.
        chunk: The chunk the excerpt was found in.

    Returns:
        bool: ``True`` when the store confirmed the whole text.
    """
    if not excerpt:
        return False
    try:
        return store.cited_text_intact(key, excerpt, chunk) is True
    except NotImplementedError:
        return False
    except Exception as e:
        current_app.logger.warning(f"Error checking cited text {key}: {e}", exc_info=True)
        return False


@sources_chunks_ns.route("/sources/<string:source_id>/chunk")
class ChunkByKey(Resource):
    @api.doc(
        description=(
            "The chunk behind a citation, found by its content key (its document's "
            "copy first, when the citation names its document), else by its "
            "excerpt (the cited document's chunks before any other document's), "
            "with what the reader needs about its source. 404 when the "
            "caller cannot see the source, or with reason chunk_missing when "
            "neither finds the chunk (the source was edited); 501 with reason "
            "unsupported when the vector store cannot look chunks up. ``matched`` "
            "says how it was found: ``key`` (the very chunk the answer read), "
            "``recut`` (found by the excerpt, and the whole cited text is still in "
            "its document word for word: the document was only cut into chunks "
            "differently) or ``excerpt`` (only its opening words were found: its "
            "text changed). ``other_document`` is true when the citation names a "
            "document and the chunk is another document's (the cited one holds "
            "neither the key nor the excerpt): the chunk's facts are then not the "
            "cited passage's. ``indexed_at`` is when the chunk's "
            "document's current revision was indexed (null for a chunk without a "
            "document), and ``labels`` the chunk's current location (``location``, "
            "in English, and ``loc``, the parts it is worded from), origin date "
            "and author."
        ),
        params={
            "chunk_key": "The citation's ``chunk_key``: the MD5 of the chunk text",
            "doc_id": "Optional: the citation's ``doc_id``, its document, so text other documents share "
            "reopens the one cited. Citations saved before documents had ids have none",
            "excerpt": "Optional: the start of the cited passage, searched when the key misses",
        },
    )
    def get(self, source_id: str):
        """Return the cited chunk and its source.

        Args:
            source_id: The source the citation names.

        Returns:
            Response: ``{"success", "chunk", "source", "page_path", "matched",
            "other_document", "indexed_at", "labels"}``, or an
            error with ``reason`` ``chunk_missing`` (404) or ``unsupported``
            (501) the reader tells apart from a source out of reach.
        """
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        key = (request.args.get("chunk_key") or "").strip().lower()
        if not _CHUNK_KEY.fullmatch(key):
            return make_response(
                jsonify({"success": False, "message": "chunk_key must be 32 hex characters"}), 400
            )
        doc_id = _document_id(request.args.get("doc_id"))
        if doc_id is False:
            return make_response(jsonify({"success": False, "message": "doc_id must be a UUID"}), 400)
        excerpt = (request.args.get("excerpt") or "").strip()[:_EXCERPT_MAX] or None
        try:
            with db_readonly() as conn:
                doc, ra = load_source(conn, source_id, user, "use")
        except AccessDenied as err:
            return denied_response(err)
        except Exception as e:
            current_app.logger.error(f"Error resolving source: {e}", exc_info=True)
            return make_response(jsonify({"success": False}), 400)
        try:
            store = get_vector_store(str(doc["id"]))
            chunk = store.get_chunk_by_key(key, excerpt=excerpt, doc_id=doc_id)
        except NotImplementedError:
            return make_response(
                jsonify({"success": False, "message": "Chunk lookup not supported", "reason": "unsupported"}),
                501,
            )
        except Exception as e:
            current_app.logger.error(f"Error finding chunk {key} in {doc['id']}: {e}", exc_info=True)
            return make_response(jsonify({"success": False}), 500)
        if chunk is None:
            return make_response(
                jsonify({"success": False, "message": "Chunk not found", "reason": "chunk_missing"}), 404
            )
        source = _citation_source(doc, ra.payload())
        metadata = chunk.get("metadata") or {}
        # The store prefers the cited document's excerpt to the key in another
        # document, so a chunk of another document means the cited one has neither.
        other_document = bool(doc_id) and document_id_of(metadata) != doc_id
        matched = "key" if chunk_key(chunk.get("text") or "") == key else "excerpt"
        if matched == "excerpt" and not other_document and _cited_text_intact(store, key, excerpt, chunk):
            matched = "recut"
        chunk = {**chunk, "metadata": allowlisted_chunk_metadata(metadata)}
        return make_response(
            jsonify(
                {
                    "success": True,
                    "chunk": _with_token_counts([chunk])[0],
                    "source": source,
                    # A wiki chunk is cut from a page, and its ``source`` is that
                    # page's path, which the wiki viewer opens directly.
                    "page_path": metadata.get("source") if source["kind"] == "wiki" else None,
                    "matched": matched,
                    "other_document": other_document,
                    "indexed_at": _document_indexed_at(str(doc["id"]), metadata),
                    "labels": _citation_labels(metadata),
                }
            ),
            200,
        )


@sources_chunks_ns.route("/add_chunk")
class AddChunk(Resource):
    @api.expect(
        api.model(
            "AddChunkModel",
            {
                "id": fields.String(required=True, description="Document ID"),
                "text": fields.String(required=True, description="Text of the chunk"),
                "metadata": fields.Raw(
                    required=False,
                    description="Only ``title`` and the file it is added under (``path``, ``source``, "
                    "``filename``, ``file_path``, ``file_name``), each text or null, and ``doc_id`` to name its "
                    "document are read; other keys are ignored",
                ),
            },
        )
    )
    @api.doc(
        description="Adds a new chunk to the document. 400 when ``metadata`` is not an object or its title or "
        "file fields are not text. 409 (code wiki) on a wiki source, whose chunks are made from its pages: "
        "write the text to a page with PUT /api/sources/{source_id}/wiki/page." + _BUSY_NOTE + _MODEL_NOTE,
    )
    def post(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        data = request.get_json()
        required_fields = ["id", "text"]
        missing_fields = check_required_fields(data, required_fields)
        if missing_fields:
            return missing_fields
        doc_id = data.get("id")
        text = data.get("text")
        # ``"metadata": null`` reads as none given.
        metadata = data.get("metadata") or {}
        if not isinstance(metadata, dict):
            return make_response(jsonify({"success": False, "message": "metadata must be an object"}), 400)
        if _manual_chunk_fields(metadata) is None:
            return make_response(
                jsonify({"success": False, "message": "title and file fields must be text"}), 400
            )

        try:
            doc = _resolve_source(doc_id, user, "edit")
        except AccessDenied as err:
            return denied_response(err)
        except Exception as e:
            current_app.logger.error(f"Error resolving source: {e}", exc_info=True)
            return make_response(jsonify({"error": "Invalid doc_id"}), 400)
        refusal = _wiki_add_refusal(doc)
        if refusal is None:
            refusal = store_refusal(doc) or _model_refusal(doc)
        if refusal is not None:
            return refusal
        try:
            with edit_lock(str(doc["id"])):
                # Read holding the lock: a sync that replaced the document while
                # this waited for it would leave the chunk a pruned ``doc_id``.
                metadata = {
                    **_manual_chunk_metadata(str(doc["id"]), metadata), "token_count": num_tokens_from_string(text),
                }
                store = get_vector_store(str(doc["id"]))
                _note_manual_chunks(doc, metadata)
                try:
                    chunk_id = store.add_chunk(text, metadata)
                except Exception:
                    _unnote_manual_chunk(doc, store)
                    raise
                _adjust_counts(doc, text_added=text, chunks=1)
                _reextract_graph_chunk(doc, str(chunk_id), text, user, reset=False)
            return make_response(
                jsonify({"message": "Chunk added successfully", "chunk_id": chunk_id}),
                201,
            )
        except SourceBusy:
            return error_response(SOURCE_BUSY, 409, code="source_busy")
        except InvalidChunkMetadataError as meta_error:
            current_app.logger.warning("Rejected metadata for a new chunk: %s", meta_error)
            return make_response(jsonify({"error": "Invalid metadata"}), 400)
        except Exception as e:
            current_app.logger.error(f"Error adding chunk: {e}", exc_info=True)
            return make_response(jsonify({"success": False}), 500)


@sources_chunks_ns.route("/delete_chunk")
class DeleteChunk(Resource):
    @api.doc(
        description="Deletes a specific chunk from the document." + _BUSY_NOTE,
        params={"id": "The document ID", "chunk_id": "The ID of the chunk to delete"},
    )
    def delete(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        doc_id = request.args.get("id")
        chunk_id = request.args.get("chunk_id")

        try:
            doc = _resolve_source(doc_id, user, "edit")
        except AccessDenied as err:
            return denied_response(err)
        except Exception as e:
            current_app.logger.error(f"Error resolving source: {e}", exc_info=True)
            return make_response(jsonify({"error": "Invalid doc_id"}), 400)
        refusal = store_refusal(doc)
        if refusal is not None:
            return refusal
        try:
            with edit_lock(str(doc["id"])):
                remapped_ids = _resume_pending_graph_remaps(doc)
                chunk_id = _resolve_remapped_id(chunk_id, remapped_ids)
                store = get_vector_store(str(doc["id"]))
                # Only a chunk this source lists is deleted, as an update
                # checks: a store whose delete isn't scoped to the source
                # would otherwise remove another source's chunk by its id.
                if SourceConfig.parse(doc.get("config")).kind == "graphrag":
                    # A lenient get_chunks() can turn a read failure into an
                    # empty list. On GraphRAG that would look like a stale
                    # vector id and tombstone still-live graph links.
                    scan_chunks = getattr(store, "_scan_chunks", None)
                    chunks = scan_chunks() if callable(scan_chunks) else store.get_chunks() or []
                else:
                    chunks = store.get_chunks() or []
                target = next((c for c in chunks if c.get("doc_id") == chunk_id), None)
                if target is not None:
                    manual = is_manual_chunk(target.get("metadata"))
                    if manual:
                        # First, and raising: deleted while a failed rebuild in place still carries it, the
                        # rebuild's retry would embed it again. Until the delete, the index still holds it.
                        _forget_carried_manual_chunks(doc, [target])
                    # Clear siblings before deleting the source of their parent
                    # window. If clearing fails, the original chunk still
                    # exists and the parent remains valid wherever it remains.
                    _drop_sibling_parent_text(store, chunks, target, doc)
                    deleted = store.delete_chunk(chunk_id)
                    # Vector deletion is the commit point: a failed delete must
                    # leave GraphRAG's links and tombstone untouched. If graph
                    # cleanup fails after this point, a retry sees no vector
                    # row and retries the idempotent graph cleanup below.
                    if deleted:
                        _adjust_counts(doc, text_removed=target.get("text") or "", chunks=-1)
                        if manual:
                            # The listing is the whole index: the mark is written from it, dropped with the last.
                            write_manual_mark(doc, manual_chunk_entries([c for c in chunks if c is not target]))
                        _delete_graph_chunk(doc, chunk_id)
                else:
                    deleted = False
                    # Recover graph cleanup if the vector delete succeeded but
                    # GraphStore.delete_chunks failed on the previous request.
                    _delete_graph_chunk(doc, chunk_id)
            if deleted:
                return make_response(
                    jsonify({"message": "Chunk deleted successfully"}), 200
                )
            else:
                return make_response(
                    jsonify({"message": "Chunk not found or could not be deleted"}),
                    404,
                )
        except SourceBusy:
            return error_response(SOURCE_BUSY, 409, code="source_busy")
        except Exception as e:
            current_app.logger.error(f"Error deleting chunk: {e}", exc_info=True)
            return make_response(jsonify({"success": False}), 500)


@sources_chunks_ns.route("/update_chunk")
class UpdateChunk(Resource):
    @api.expect(
        api.model(
            "UpdateChunkModel",
            {
                "id": fields.String(required=True, description="Document ID"),
                "chunk_id": fields.String(
                    required=True, description="Chunk ID to update"
                ),
                "text": fields.String(
                    required=False, description="New text of the chunk"
                ),
                "metadata": fields.Raw(
                    required=False,
                    description="Metadata to change: only ``title`` (text or null) is applied, other keys are "
                    "ignored",
                ),
            },
        )
    )
    @api.doc(
        description="Updates an existing chunk in the document. A changed text drops the chunk's location in the "
        "old text (``loc``, ``char_start``, ``char_end``); its ``ordinal`` stays. 400 when ``metadata`` is not an "
        "object or its ``title`` is not text." + _BUSY_NOTE + _MODEL_NOTE,
    )
    def put(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        data = request.get_json()
        required_fields = ["id", "chunk_id"]
        missing_fields = check_required_fields(data, required_fields)
        if missing_fields:
            return missing_fields
        doc_id = data.get("id")
        chunk_id = data.get("chunk_id")
        text = data.get("text")
        metadata = data.get("metadata")

        try:
            doc = _resolve_source(doc_id, user, "edit")
        except AccessDenied as err:
            return denied_response(err)
        except Exception as e:
            current_app.logger.error(f"Error resolving source: {e}", exc_info=True)
            return make_response(jsonify({"error": "Invalid doc_id"}), 400)
        refusal = store_refusal(doc) or _model_refusal(doc)
        if refusal is not None:
            return refusal
        try:
            with edit_lock(str(doc["id"])):
                return _update_chunk(doc, chunk_id, text, metadata, actor_id=user)
        except SourceBusy:
            return error_response(SOURCE_BUSY, 409, code="source_busy")
        except Exception as e:
            current_app.logger.error(f"Error updating chunk: {e}", exc_info=True)
            return make_response(jsonify({"success": False}), 500)


#: The metadata an edit may change: the chunk's title, the name answers cite it by. Everything else is the
#: ingest's (its document's identity and facts, its place in the document) or the add route's (whether it
#: was added by hand, D23); other keys an edit sends are ignored.
EDITABLE_CHUNK_METADATA = frozenset({"title"})
#: The chunk's place in the text it was cut from (M05). A text edit drops them: they would point into the old
#: text. ``ordinal`` stays, so the chunk keeps its place in its document.
_TEXT_POSITION_FIELDS = ("loc", "char_start", "char_end")


def _metadata_edit(metadata: Any) -> Optional[Dict[str, Any]]:
    """The part of an edit's ``metadata`` that is applied (:data:`EDITABLE_CHUNK_METADATA`).

    Args:
        metadata: What the caller sent; ``None`` for none.

    Returns:
        dict | None: The fields to merge, or ``None`` when the edit can't be applied: metadata that is not an
        object, or a title that is neither text nor null.
    """
    if metadata is None:
        return {}
    if not isinstance(metadata, dict):
        return None
    edit = {key: value for key, value in metadata.items() if key in EDITABLE_CHUNK_METADATA}
    title = edit.get("title")
    if title is not None and not isinstance(title, str):
        return None
    return edit


def _touch_document_indexed_at(doc: dict, metadata: dict) -> None:
    """Move the ``indexed_at`` of the document an edited chunk belongs to, once its new text is stored.

    The citation reader says a passage whose text changed "changed after this
    answer"; its document's "Indexed" date then says so too. Only an edit of
    the text: a title edit leaves what the index holds as it was. A chunk
    without a document of this source changes no row. Best effort: the chunk
    is updated either way.

    Args:
        doc: The source row.
        metadata: The edited chunk's metadata.
    """
    doc_id = document_id_of(metadata)
    if not doc_id:
        return
    try:
        with db_session() as conn:
            SourceDocumentsRepository(conn).touch_indexed_at(str(doc["id"]), doc_id)
    except Exception as err:  # noqa: BLE001 - the chunk is updated
        current_app.logger.warning(
            f"Could not record when document {doc_id} of source {doc.get('id')} was edited: {err}"
        )


def _update_chunk(
    doc: dict, chunk_id: str, text: Optional[str], metadata: Optional[dict], actor_id: Optional[str] = None,
):
    """Change one chunk's text and metadata; the caller holds the source's index lock.

    A changed text on a graph source has the chunk's graph extracted again
    (``_reextract_graph_chunk``).

    Only :data:`EDITABLE_CHUNK_METADATA` is merged from ``metadata``. A
    changed text drops the chunk's place in the old text
    (``loc``, ``char_start``, ``char_end``).

    A chunk added by hand is first taken out of what a failed rebuild in
    place carries (``_forget_carried_manual_chunks``); when the store's
    update then fails, it is put back (``_carry_manual_chunks_back``).

    Args:
        doc: The source row.
        chunk_id: The chunk.
        text: Its new text, or ``None`` to keep it.
        metadata: Fields to merge into its metadata, or ``None``.
        actor_id: Who made the edit; the re-extraction bills them.

    Returns:
        Response: 200 with the chunk's (possibly new) id, 404 when it is
        gone, 400 for metadata that can't be applied or the store refuses,
        500 when the store fails.

    Raises:
        Exception: The record of a failed rebuild could not be read or
            written; nothing was changed.
    """
    edit = _metadata_edit(metadata)
    if edit is None:
        return make_response(jsonify({"error": "Invalid metadata"}), 400)
    original_chunk_id = chunk_id
    pending_remaps = _resume_pending_graph_remaps(doc)
    chunk_id = _resolve_remapped_id(chunk_id, pending_remaps)
    store = get_vector_store(str(doc["id"]))

    chunks = store.get_chunks()
    existing_chunk = next((c for c in chunks if c["doc_id"] == chunk_id), None)
    if not existing_chunk:
        return make_response(jsonify({"error": "Chunk not found"}), 404)
    new_text = text if text is not None else existing_chunk["text"]

    new_metadata = {**(existing_chunk.get("metadata") or {}), **edit}
    text_changed = text is not None and text != existing_chunk.get("text")
    if text is not None:
        new_metadata["token_count"] = num_tokens_from_string(new_text)
    if text_changed:
        for field in _TEXT_POSITION_FIELDS:
            new_metadata.pop(field, None)
        # Invalidate the original parent group even if this edit also changes
        # or removes parent_text in the supplied metadata.
        parent_text = (existing_chunk.get("metadata") or {}).get("parent_text")
        new_metadata.pop("parent_text", None)
    else:
        parent_text = None
    manual = is_manual_chunk(existing_chunk.get("metadata"))
    # First, and raising (the caller answers 500, nothing changed): the edited chunk is in the index, where a
    # failed rebuild in place's retry finds it, so the old self that rebuild carries must go or come back.
    forgotten = _forget_carried_manual_chunks(doc, [existing_chunk]) if manual else []
    updated = False
    try:
        # In place where the store supports it (same id, same list
        # position); the base fallback re-adds under a new id.
        if parent_text:
            # Invalidate siblings first. If a sibling update fails, leave the
            # edited chunk unchanged so no stale parent can expose removed text.
            _drop_sibling_parent_text(store, chunks, existing_chunk, doc, exclude_id=chunk_id)
        new_chunk_id = store.update_chunk(chunk_id, new_text, new_metadata)
        updated = True
        if manual:
            # Its entry follows the edit: the tokens of a new text, the title a chunk known by its title has.
            write_manual_mark(doc, manual_chunk_entries([
                {"text": new_text, "metadata": new_metadata} if c is existing_chunk else c for c in chunks
            ]))
        if text_changed:
            _adjust_counts(doc, text_added=new_text, text_removed=existing_chunk.get("text") or "")
            _touch_document_indexed_at(doc, new_metadata)
        if new_chunk_id != chunk_id:
            _remap_graph_chunk(doc, chunk_id, new_chunk_id)
        if text_changed:
            _reextract_graph_chunk(doc, str(new_chunk_id), new_text, actor_id)
        return make_response(
            jsonify(
                {
                    "message": "Chunk updated successfully",
                    "chunk_id": new_chunk_id,
                    "original_chunk_id": original_chunk_id,
                }
            ),
            200,
        )
    except InvalidChunkMetadataError as meta_error:
        current_app.logger.warning(
            f"Rejected metadata for chunk {chunk_id}: {meta_error}"
        )
        return make_response(jsonify({"error": "Invalid metadata"}), 400)
    except ParentClearError as clear_error:
        if isinstance(clear_error.__cause__, InvalidChunkMetadataError):
            current_app.logger.warning("Rejected sibling metadata: %s", clear_error.__cause__)
            return make_response(jsonify({"error": "Invalid metadata"}), 400)
        current_app.logger.error("Failed to clear sibling parent metadata: %s", clear_error)
        return make_response(jsonify({"error": "Failed to invalidate sibling parent metadata"}), 500)
    except Exception as add_error:
        current_app.logger.error(f"Failed to update chunk {chunk_id}: {add_error}")
        return make_response(
            jsonify({"error": "Failed to update chunk - addition failed"}), 500
        )
    finally:
        if forgotten and not updated:
            # A store that edits by deleting and adding again may have lost the chunk: the record keeps it.
            _carry_manual_chunks_back(doc, forgotten)


def _drop_sibling_parent_text(
    store: Any,
    chunks: List[Dict],
    changed_chunk: Dict,
    doc: Dict,
    exclude_id: Optional[str] = None,
) -> None:
    """Clear a stale parent window from siblings after its child changes or disappears."""
    metadata = changed_chunk.get("metadata") or {}
    parent = metadata.get("parent_text")
    if not isinstance(parent, str) or not parent:
        return
    changed_id = str(exclude_id or changed_chunk.get("doc_id"))
    sibling_ids = [
        str(chunk.get("doc_id"))
        for chunk in chunks
        if chunk.get("doc_id")
        and str(chunk.get("doc_id")) != changed_id
        and (chunk.get("metadata") or {}).get("parent_text") == parent
    ]
    try:
        remaps = store.clear_parent_text(sibling_ids)
    except ParentClearError as err:
        _apply_graph_remaps(doc, err.remapped_ids)
        raise
    _apply_graph_remaps(doc, remaps)


def _apply_graph_remaps(doc: Dict, remaps: List[tuple]) -> None:
    """Apply every completed vector ID change before reporting remap failures."""
    errors = []
    for old_id, new_id in remaps:
        if new_id == old_id:
            continue
        try:
            _remap_graph_chunk(doc, old_id, new_id)
        except Exception as err:
            errors.append(err)
    if errors:
        raise RuntimeError(f"Failed to remap {len(errors)} GraphRAG chunk link(s)") from errors[0]


def _resume_pending_graph_remaps(doc: Dict) -> Dict[str, str]:
    """Finish durable GraphRAG ID remaps before a chunk route reads vector rows."""
    if SourceConfig.parse(doc.get("config")).kind != "graphrag":
        return {}
    from docsgpt.graphrag.store import GraphStore

    return GraphStore().apply_pending_chunk_remaps(str(doc["id"]))


def _resolve_remapped_id(chunk_id: str, remaps: Dict[str, str]) -> str:
    """Resolve an old request ID through completed pending remaps."""
    seen = set()
    while chunk_id in remaps and chunk_id not in seen:
        seen.add(chunk_id)
        chunk_id = remaps[chunk_id]
    return chunk_id


def _reextract_graph_chunk(
    doc: Dict, chunk_id: str, text: str, actor_id: Optional[str], reset: bool = True,
) -> None:
    """Have a graph source's changed or added chunk extracted again, on its own.

    An edited chunk's entities and relationships come out of the graph first
    and its checkpoint is cleared (``GraphStore.reset_chunks``), so the chunk
    is pending again; then ``extract_graph`` is queued for that chunk only. A
    merged node's description keeps the old text until a rebuild, as with any
    chunk deletion. The run is queued even when the reset fails: the chunk is
    then still ``done`` from its old text, which that run resets and extracts
    again (``extraction._reset_stale_chunks``). A no-op for any other source,
    or when GraphRAG is unavailable. Never raises: the chunk change stands and
    the graph catches up at the next build.

    Args:
        doc: The source row.
        chunk_id: The chunk's id as the store now holds it.
        text: Its text (unused: the run reads the chunk from the store).
        actor_id: Who changed it; the extraction bills them.
        reset: Clear the chunk's graph first (an edit); ``False`` for a new chunk.
    """
    if SourceConfig.parse(doc.get("config")).kind != "graphrag":
        return
    from docsgpt.graphrag import graphrag_available

    if not graphrag_available():
        return
    source_id = str(doc["id"])
    if reset:
        try:
            from docsgpt.graphrag.store import GraphStore

            GraphStore().reset_chunks(source_id, [chunk_id])
        except Exception as err:  # noqa: BLE001 - the chunk's own run resets it when it finds it stale
            current_app.logger.warning(f"Could not reset the graph of chunk {chunk_id} of {source_id}: {err}")
    try:
        from docsgpt.api.user.tasks import extract_graph

        # One key per change, carried in the message so a redelivery keeps it.
        # Keyed by the text, an edit back to earlier text would reuse a cached
        # completed run (24 h) after the reset above cleared that chunk's graph.
        extract_graph.delay(
            source_id,
            str(doc["user_id"]),
            idempotency_key=f"extract-graph:{source_id}:chunk:{chunk_id}:{uuid.uuid4().hex}",
            chunk_ids=[chunk_id],
            **({"actor_id": str(actor_id)} if actor_id else {}),
        )
    except Exception as err:  # noqa: BLE001 - the chunk change is saved; the graph catches up later
        current_app.logger.warning(f"Could not re-extract the graph of chunk {chunk_id} of {source_id}: {err}")


def _delete_graph_chunk(doc: Dict, chunk_id: str) -> None:
    """Remove graph references before deleting a GraphRAG vector chunk."""
    if SourceConfig.parse(doc.get("config")).kind != "graphrag":
        return
    from docsgpt.graphrag.store import GraphStore

    GraphStore().delete_chunks(str(doc["id"]), [str(chunk_id)])


@sources_chunks_ns.route("/sources/<string:source_id>/injection_review")
class InjectionReview(Resource):
    @api.expect(
        api.model(
            "InjectionReviewModel",
            {
                "content_hash": fields.String(
                    required=True, description="The chunk's `injection.content_hash` (sha256 of its text)"
                ),
                "decision": fields.String(
                    required=True, enum=["allow", "clear"],
                    description="`allow` marks the chunk safe from prompt-injection screening; `clear` undoes it",
                ),
            },
        )
    )
    @api.doc(
        description=(
            "Mark a flagged chunk safe from prompt-injection screening for agents using this source, or undo "
            "that. Needs chunk-edit access. Keyed by the chunk text, so editing the chunk drops the mark. At most "
            f"{INJECTION_REVIEW_MAX} chunks per source. Returns `{{success, content_hash, allowed, count}}`."
        )
    )
    def post(self, source_id: str):
        """Add a chunk text's hash to the source's owner allowlist, or remove it.

        Args:
            source_id: The source.

        Returns:
            Response: ``{"success", "content_hash", "allowed", "count"}``, a
            400 for a bad body or a full allowlist, or the access error.
        """
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        data = request.get_json(silent=True) or {}
        digest = data.get("content_hash")
        decision = data.get("decision")
        if not isinstance(digest, str) or not _CONTENT_HASH.fullmatch(digest):
            return make_response(
                jsonify({"success": False, "message": "content_hash must be 64 lowercase hex characters"}), 400
            )
        if decision not in ("allow", "clear"):
            return make_response(jsonify({"success": False, "message": "decision must be allow or clear"}), 400)
        try:
            with db_session() as conn:
                doc, _ra = load_source(conn, source_id, user, "edit")
                allowed = SourcesRepository(conn).review_injection(
                    str(doc["id"]), digest, decision == "allow", INJECTION_REVIEW_MAX
                )
        except AccessDenied as err:
            return denied_response(err)
        except AllowlistFull:
            return make_response(
                jsonify(
                    {
                        "success": False,
                        "message": f"At most {INJECTION_REVIEW_MAX} chunks of a source can be marked safe",
                    }
                ),
                400,
            )
        except Exception as e:
            current_app.logger.error(f"Error reviewing a chunk of source {source_id}: {e}", exc_info=True)
            return make_response(jsonify({"success": False}), 500)
        return make_response(
            jsonify(
                {
                    "success": True,
                    "content_hash": digest,
                    "allowed": decision == "allow",
                    "count": len(allowed or []),
                }
            ),
            200,
        )

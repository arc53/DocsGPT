"""Full rebuilds that never leave a source's index empty or half-built.

A sync that can't edit a source's index file by file rebuilds it whole. In
place, that deletes the source's chunks first and embeds the new ones under
the same id, so for the hours a large source takes, a search finds part of it
or nothing. Where the vector store can swap one id's chunks for another's in
one step (``BaseVectorStore.supports_staged_rebuild``: pgvector in one
transaction, Qdrant in two calls that show both sets for a moment), the rebuild
embeds under a staging id instead (:func:`staging_id`), and the source's
chunks are replaced only once every new one is stored
(:func:`promote_staged_index`). Until then searches read the old index; a
rebuild that fails leaves it as it was. The exception is a Qdrant promote
whose delete of the old points keeps failing: both sets stay searchable
until the source's next rebuild, whose promote replaces them.

The staged chunks of a rebuild that failed stay under the staging id: the
next rebuild of the same chunks resumes from them (``ingest_chunk_progress``),
and a rebuild of other chunks clears them first. Deleting the source clears
them too (:func:`discard_staged_index`).

Other stores keep the in-place rebuild: FAISS needs nothing more (a rebuild
writes a new index file, stored whole when it is done), while MongoDB,
Milvus and Elasticsearch (the basic tier) rebuild in place.
"""

from __future__ import annotations

import logging
from typing import Any, Optional, Sequence

from docsgpt.core.settings import settings
from docsgpt.storage.db.document_identity import DocumentRecord
from docsgpt.storage.db.session import db_session
from docsgpt.vectorstore.base import StagedIndexIncomplete
from docsgpt.vectorstore.vector_creator import VectorCreator

logger = logging.getLogger(__name__)


_STAGING_SUFFIX = ":staging"


class CatalogRepairUnrecorded(RuntimeError):
    """A catalog write failed after its chunks were stored, and so did the mark asking for its repair.

    Nothing then tells a document filter or the stamp pass that the rows are
    stale, so the sync stops here: it stores no manifest or fingerprint, and
    the next one redoes the files.
    """


def staging_id(source_id: str) -> str:
    """The id a full rebuild of ``source_id`` embeds under until it is swapped in."""
    return f"{source_id}{_STAGING_SUFFIX}"


def owner_of(index_id: str) -> str:
    """The source an id in the vector store belongs to: itself, or the source a staging id rebuilds."""
    index_id = str(index_id)
    return index_id[: -len(_STAGING_SUFFIX)] if index_id.endswith(_STAGING_SUFFIX) else index_id


def staged_index_id(source_id: str) -> Optional[str]:
    """The staging id a full rebuild of ``source_id`` should embed under, or ``None`` to rebuild in place.

    Args:
        source_id: The source being rebuilt.

    Returns:
        :func:`staging_id` when the configured store can swap a staged index
        in (``VectorCreator.supports_staged_rebuild``), else ``None``.
    """
    if not VectorCreator.supports_staged_rebuild(settings.VECTOR_STORE):
        return None
    return staging_id(str(source_id))


def _close(store: object) -> None:
    close = getattr(store, "close", None)
    if callable(close):
        close()


def promote_staged_index(
    source_id: str, staged_id: str, expected: int, documents: Optional[Sequence[DocumentRecord]] = None,
    legacy: Optional[int] = None,
) -> int:
    """Replace a source's chunks with the ones its rebuild embedded under ``staged_id``.

    With ``documents``, the rebuild's document rows (decision D39) become the
    source's catalog with the index: inside the swap transaction when the
    store shares the catalog's database (pgvector on the app's database),
    right after a successful swap otherwise. A swap that fails leaves the
    previous rows, as it leaves the previous index.

    Args:
        source_id: The source.
        staged_id: Its staging id (:func:`staged_index_id`).
        expected: How many chunks the rebuild embedded.
        documents: The rebuild's documents, kept pending until now; ``None``
            leaves the catalog alone.
        legacy: How many of the rebuilt index's chunks carry no document
            identity, recorded on the source's stamp mark with its catalog
            (``source_documents.replace_statements``).

    Returns:
        The number of chunks moved in.

    Raises:
        StagedIndexIncomplete: The staging id holds another number of chunks;
            the live index is kept, and the staged chunks and the source's
            checkpoint are dropped so the next rebuild starts afresh rather
            than resume from them.
        CatalogRepairUnrecorded: The swap went through, but the catalog
            write after it and the mark asking for its repair both failed.
        Exception: Whatever the store raised. The live index is kept, except
            on Qdrant when deleting the old points kept failing after the new
            ones moved in: both sets then stay searchable until the source's
            next promote replaces them (``QdrantStore.promote_staged``).
    """
    store = VectorCreator.create_vectorstore(
        settings.VECTOR_STORE, source_id=str(source_id), embeddings_key=settings.EMBEDDINGS_KEY,
    )
    joined = documents is not None and store.shares_catalog_transaction() is True
    try:
        if joined:
            moved = store.promote_staged(
                staged_id, expected=expected, in_swap=_catalog_writer(source_id, documents, legacy),
            )
        else:
            moved = store.promote_staged(staged_id, expected=expected)
    except StagedIndexIncomplete:
        logger.error("Not swapping in the rebuilt index of source %s: it is incomplete", source_id, exc_info=True)
        discard_staged_index(str(source_id))
        _forget_checkpoint(str(source_id))
        raise
    finally:
        _close(store)
    logger.info("Swapped the rebuilt index of source %s in: %s chunks", source_id, moved)
    if documents is not None and not joined:
        _replace_catalog(source_id, documents, legacy)
    return moved


def _catalog_writer(source_id: str, documents: Sequence[DocumentRecord], legacy: Optional[int] = None):
    """A swap's ``in_swap``: run the statements that make ``documents`` the source's catalog on its cursor."""
    from docsgpt.storage.db.repositories.source_documents import replace_statements

    statements = replace_statements(source_id, documents, legacy)

    def _write(cursor: Any) -> None:
        for sql, params in statements:
            cursor.execute(sql, params)

    return _write


def _replace_catalog(source_id: str, documents: Sequence[DocumentRecord], legacy: Optional[int] = None) -> None:
    """Make ``documents`` the source's catalog, after a swap that could not include it.

    A failure leaves the previous rows beside the new index, so the source
    is marked for a catalog repair (:func:`request_catalog_repair`).

    Raises:
        CatalogRepairUnrecorded: The mark could not be written either.
    """
    from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository

    try:
        with db_session() as conn:
            SourceDocumentsRepository(conn).replace_for_source(source_id, documents, legacy)
    except Exception as err:  # noqa: BLE001 - the index is swapped; the catalog is repaired from it
        logger.error(f"Could not record the documents of the rebuilt source {source_id}: {err}", exc_info=True)
        request_catalog_repair(source_id)


def request_catalog_repair(source_id: str) -> bool:
    """Mark a source whose catalog write failed after its chunks were stored for a repair.

    Its rows may then name paths, dates or documents its index no longer
    holds: until the stamp pass rebuilds them from the chunks (or a write of
    the whole catalog lands), a document filter reads chunk metadata instead
    (``SourcesRepository.request_documents_repair``). The repair embeds
    nothing, so the manifest and fingerprint the sync stores stay valid.

    Args:
        source_id: The source (never a staging id).

    Returns:
        Whether a row was marked; ``False`` when the source is gone.

    Raises:
        CatalogRepairUnrecorded: The mark could not be written. Nothing would
            then say the rows are stale, so the sync must stop before it
            stores the manifest and fingerprint that vouch for its index.
    """
    from docsgpt.storage.db.repositories.sources import SourcesRepository

    try:
        with db_session() as conn:
            return SourcesRepository(conn).request_documents_repair(str(source_id))
    except Exception as err:
        logger.error(f"Could not mark the catalog of source {source_id} for a repair: {err}", exc_info=True)
        raise CatalogRepairUnrecorded(f"Could not record that the catalog of source {source_id} is stale") from err


def begin_catalog_write(source_id: str) -> None:
    """Mark a source whose chunks a job is about to change, before it changes any.

    Until :func:`end_catalog_write`, a document filter reads chunk metadata,
    not the catalog (``SourcesRepository.mark_documents_writing``). So a
    catalog write that fails, with the repair mark after it, never leaves
    rows a filter trusts: a job that raises keeps the mark, and the stamp
    pass rebuilds the rows from the chunks.

    Args:
        source_id: The source (never a staging id).

    Raises:
        Exception: The mark could not be written; the job must not start.
    """
    from docsgpt.storage.db.repositories.sources import SourcesRepository

    with db_session() as conn:
        SourcesRepository(conn).mark_documents_writing(str(source_id))


def end_catalog_write(source_id: str) -> None:
    """Clear a :func:`begin_catalog_write`, once the job ended without raising. Never raises.

    A job that ends cleanly has written its catalog, or marked it for a
    repair (``CatalogRepairUnrecorded`` raises when it could do neither). A
    mark left by a failed clear only sends filters to chunk metadata until
    the stamp pass visits the source.
    """
    from docsgpt.storage.db.repositories.sources import SourcesRepository

    try:
        with db_session() as conn:
            SourcesRepository(conn).clear_documents_writing(str(source_id))
    except Exception as err:  # noqa: BLE001 - the stamp pass clears it on its visit
        logger.warning(f"Could not clear the catalog write mark of source {source_id}: {err}")


def _forget_checkpoint(source_id: str) -> None:
    """Delete a source's ``ingest_chunk_progress`` row, so no rebuild resumes chunks that are gone. Never raises."""
    from docsgpt.storage.db.repositories.ingest_chunk_progress import IngestChunkProgressRepository

    try:
        with db_session() as conn:
            IngestChunkProgressRepository(conn).delete(source_id)
    except Exception as err:  # noqa: BLE001 - a resume then fails the same check again
        logger.warning(f"Could not delete the checkpoint of source {source_id}: {err}")


def discard_staged_index(source_id: str) -> None:
    """Delete the chunks a rebuild of ``source_id`` left under its staging id. Best effort: never raises.

    Args:
        source_id: The source (not its staging id).
    """
    staged = staged_index_id(str(source_id))
    if staged is None:
        return
    try:
        store = VectorCreator.create_vectorstore(
            settings.VECTOR_STORE, source_id=staged, embeddings_key=settings.EMBEDDINGS_KEY,
        )
        try:
            store.purge_index()
        finally:
            _close(store)
    except Exception as err:  # noqa: BLE001 - the next rebuild of the source clears them anyway
        logger.warning(f"Could not delete the staged chunks {staged}: {err}")

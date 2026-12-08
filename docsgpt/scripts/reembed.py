"""Re-embed an existing index with the currently configured embedding model.

Changing ``EMBEDDINGS_NAME`` does not change vectors already stored. Because
several models share a width -- granite-311m and all-mpnet-base-v2 are both
768-dimensional -- a swapped model does not fail any dimension check. It simply
retrieves against vectors that mean something else, which shows up as bad
answers rather than as an error.

This script rebuilds the vectors from the chunk text already held in the store,
so it never re-downloads, re-parses or re-chunks anything: no source files, no
crawl, no docling. It works against pgvector, FAISS and Qdrant. With ``GRAPHRAG_ENABLED``
it also rewrites ``graph_nodes.name_embedding``, which seeds graph traversal,
and ``graph_edges.fact_embedding``, which relationship seeding matches against;
both would otherwise be left behind in the previous model's space.

Usage::

    python -m docsgpt.scripts.reembed --dry-run     # report, change nothing
    python -m docsgpt.scripts.reembed               # re-embed everything
    python -m docsgpt.scripts.reembed --sources a,b # only these sources
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from psycopg import sql

from docsgpt.core.settings import settings
from docsgpt.parser.limits import MAX_CHUNK_TOKENS
from docsgpt.parser.tokenization import get_token_counter, split_to_token_limit
from docsgpt.vectorstore.model_registry import resolve
from docsgpt.vectorstore.vector_creator import VectorCreator

logger = logging.getLogger("reembed")

#: Chunks embedded (and, for pgvector, written) per transaction.
DEFAULT_BATCH_SIZE = 64


@dataclass
class _RebuildDoc:
    """Minimal document shape ``FaissStore(docs_init=...)`` accepts."""

    page_content: str
    metadata: Dict[str, Any]


class ReembedError(RuntimeError):
    """Raised for a misconfiguration the user needs to fix before running."""


def _log_setup(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )


def _batched(items: Sequence[Any], size: int) -> Iterable[Sequence[Any]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _bounded_embedding_texts(texts: Sequence[Optional[str]]) -> Tuple[List[str], int]:
    """Clip oversized stored chunks for embedding without changing stored text.

    Args:
        texts: Legacy chunk text values to prepare.

    Returns:
        The bounded embedding inputs and the number that were clipped.
    """
    counter = get_token_counter()
    bounded: List[str] = []
    clipped = 0
    for value in texts:
        text = value or ""
        if counter.count(text) > MAX_CHUNK_TOKENS:
            pieces = split_to_token_limit(counter, text, MAX_CHUNK_TOKENS)
            text = pieces[0] if pieces else ""
            clipped += 1
        bounded.append(text)
    return bounded, clipped


def _log_clipped_chunks(source_id: str, clipped: int) -> None:
    """Report legacy chunks whose embedding input needed clipping."""
    if clipped:
        logger.warning(
            "  %s: clipped %d oversized chunk(s) to %d tokens for embedding",
            source_id,
            clipped,
            MAX_CHUNK_TOKENS,
        )


def _routines(store_type: str) -> Tuple[Callable[[], List[str]], Callable[..., Tuple[int, int]]]:
    """This script's two routines for a store: list its source ids, and re-embed one source.

    Args:
        store_type: A ``VECTOR_STORE`` with the ``ops_tooling`` capability.

    Returns:
        ``(list source ids, re-embed one source)``.

    Raises:
        ReembedError: The script has no routine for the store.
    """
    routines = {
        "pgvector": (_pgvector_source_ids, reembed_pgvector),
        "faiss": (_faiss_source_ids, reembed_faiss),
        "qdrant": (_qdrant_source_ids, reembed_qdrant),
    }.get(store_type)
    if routines is None:
        raise ReembedError(f"This script can't re-embed the {store_type} vector store yet.")
    return routines


def reembed_source(store_type: str, source_id: str, batch_size: int = DEFAULT_BATCH_SIZE) -> Tuple[int, int]:
    """Re-embed one source's stored chunks with the configured model, as a run of this script does.

    It leaves ``sources.model`` alone: the caller records it.

    Args:
        store_type: A ``VECTOR_STORE`` with the ``ops_tooling`` capability.
        source_id: The source whose chunks to re-embed.
        batch_size: Chunks per embed call.

    Returns:
        ``(chunks_seen, chunks_written)``.

    Raises:
        ReembedError: The store has no routine here, or can't hold the model's width.
    """
    return _routines(store_type)[1](source_id, batch_size, False)


def list_source_ids(store_type: str) -> List[str]:
    """Every source id that has vectors in the configured store.

    Args:
        store_type: A store this script re-embeds (``_routines``).

    Returns:
        Source ids, sorted for a stable and resumable ordering.
    """
    return _routines(store_type)[0]()


def _pgvector_source_ids() -> List[str]:
    store = VectorCreator.create_vectorstore(
        "pgvector", source_id="", embeddings_key=settings.EMBEDDINGS_KEY
    )
    # ``_get_connection`` hands back a pooled connection, not a context
    # manager: closing it via ``with`` would cost the pool a slot.
    conn = store._get_connection()
    cursor = conn.cursor()
    try:
        # Table and column names cannot be bound as parameters, so they go
        # through ``sql.Identifier``, which quotes them. They are internal
        # constants rather than user input, but composing SQL by f-string is
        # the habit worth not having.
        cursor.execute(
            sql.SQL(
                "SELECT DISTINCT source_id FROM {table} "
                "WHERE source_id IS NOT NULL ORDER BY source_id"
            ).format(table=sql.Identifier(store._table_name))
        )
        return [row[0] for row in cursor.fetchall()]
    finally:
        cursor.close()
        store.close()


def _faiss_source_ids() -> List[str]:
    """Directories under the FAISS root that hold an index."""
    from docsgpt.storage.storage_creator import StorageCreator

    storage = StorageCreator.get_storage()
    root = "indexes"
    ids: List[str] = []
    try:
        for path in storage.list_files(root):
            # ``indexes/<source_id>/index.faiss``
            parts = str(path).split("/")
            if parts and parts[-1].endswith(".faiss") and len(parts) >= 2:
                ids.append(parts[-2])
    except Exception as exc:  # noqa: BLE001 -- surfaced to the user below
        raise ReembedError(
            f"Could not list FAISS indexes under {root!r}: {exc}"
        ) from exc
    return sorted(set(ids))


def _qdrant_source_ids() -> List[str]:
    """Every source id with points in the Qdrant collection (staging ids included, as on pgvector).

    Raises:
        ReembedError: The server is too old to list them (no facet API before 1.12).
    """
    from docsgpt.vectorstore.qdrant import QdrantServerTooOld

    try:
        counts = VectorCreator.store_class("qdrant").chunk_counts_by_source() or {}
    except QdrantServerTooOld as exc:
        raise ReembedError(f"{exc}. Or pass --sources with the source ids to re-embed.") from exc
    return sorted(counts)


def _graph_nodes_exist(conn) -> bool:
    """True when the GraphRAG node table is present in this database."""
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT to_regclass('public.graph_nodes')")
        row = cursor.fetchone()
        return bool(row and row[0])
    finally:
        cursor.close()


def _require_one_vector_each(vectors: Sequence[Any], count: int, noun: str) -> None:
    """Refuse an embedding response that does not hold one vector per input.

    The writers zip vectors with rows, so a short response would silently
    skip the tail of a batch, commit the rest, and let ``run`` stamp the
    source with the new model.

    Args:
        vectors: The embedding response.
        count: How many texts were sent.
        noun: What the texts are, for the message.

    Raises:
        RuntimeError: The response holds another number of vectors.
    """
    if len(vectors) != count:
        raise RuntimeError(f"Got {len(vectors)} embeddings for {count} {noun}")


def _rewrite_vectors(
    store, conn, rows: List[Tuple[Any, str]], statement: str, batch_size: int,
) -> int:
    """Embed ``(id, text)`` rows in batches and write each vector with ``statement``.

    Each batch commits on its own, so an interrupted run keeps what it wrote.
    Texts are clipped for embedding as chunks are: a merged node's description
    grows with every chunk it was merged from, past what a provider accepts.

    Returns:
        Number of rows rewritten.
    """
    written = 0
    for batch in _batched(rows, batch_size):
        texts, _clipped = _bounded_embedding_texts([text for _, text in batch])
        vectors = store._embedding.embed_documents(texts)
        _require_one_vector_each(vectors, len(batch), "rows")
        cursor = conn.cursor()
        try:
            cursor.executemany(
                statement,
                [(str(list(vector)), row_id) for vector, (row_id, _) in zip(vectors, batch)],
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cursor.close()
        written += len(batch)
    return written


def reembed_graph_nodes(store, conn, source_id: str, batch_size: int, dry_run: bool) -> int:
    """Rewrite one source's GraphRAG node vectors.

    ``graph_nodes.name_embedding`` is what every graph traversal starts from:
    the retriever embeds the query and takes the nearest nodes as seeds.
    It is written once at extraction time and never revisited, so re-embedding
    only the chunk table leaves the graph seeding against the previous model.
    Nothing errors -- mpnet and granite-311m are both 768-dimensional, so the
    column accepts the mismatch -- the graph just walks from the wrong nodes.

    The embedded text is the one extraction embeds, ``name (type):
    description`` (``extraction._seed_text``), built from the stored row, so
    this needs no LLM re-extraction. A merged node's description holds every
    chunk's text it was merged from, where extraction embedded the first.

    Args:
        store: The pgvector store, for its embeddings client.
        conn: Open connection to the same database.
        source_id: Source whose nodes to re-embed.
        batch_size: Nodes per embed call and per transaction.
        dry_run: When true, count the work and change nothing.

    Returns:
        Number of node rows seen (dry run) or rewritten.
    """
    if not _graph_nodes_exist(conn):
        return 0
    from docsgpt.graphrag.extraction import _seed_text

    cursor = conn.cursor()
    try:
        cursor.execute(
            "SELECT id, name, type, description FROM graph_nodes "
            "WHERE source_id = %s AND name_embedding IS NOT NULL ORDER BY id",
            (source_id,),
        )
        rows = cursor.fetchall()
    finally:
        cursor.close()

    if dry_run or not rows:
        return len(rows)
    texts = [
        (row[0], _seed_text({"name": row[1], "type": row[2], "description": row[3]}) or "")
        for row in rows
    ]
    return _rewrite_vectors(
        store, conn, texts, "UPDATE graph_nodes SET name_embedding = %s::vector WHERE id = %s", batch_size,
    )


def reembed_graph_facts(store, conn, source_id: str, batch_size: int, dry_run: bool) -> int:
    """Rewrite one source's GraphRAG relationship (fact) vectors.

    ``graph_edges.fact_embedding`` is what relationship seeding matches a
    question against, so it goes stale with a model change exactly as node
    vectors do. The embedded text is the sentence extraction embeds,
    ``source relation target: description`` (``extraction._fact_text``),
    with the endpoint nodes' names.

    Args:
        store: The pgvector store, for its embeddings client.
        conn: Open connection to the same database.
        source_id: Source whose facts to re-embed.
        batch_size: Facts per embed call and per transaction.
        dry_run: When true, count the work and change nothing.

    Returns:
        Number of edge rows seen (dry run) or rewritten.
    """
    if not _graph_nodes_exist(conn):
        return 0
    from docsgpt.graphrag.extraction import _fact_text

    cursor = conn.cursor()
    try:
        cursor.execute(
            "SELECT e.id, s.name, d.name, e.type, e.description FROM graph_edges e "
            "JOIN graph_nodes s ON s.id = e.src_node_id "
            "JOIN graph_nodes d ON d.id = e.dst_node_id "
            "WHERE e.source_id = %s AND e.fact_embedding IS NOT NULL ORDER BY e.id",
            (source_id,),
        )
        rows = cursor.fetchall()
    finally:
        cursor.close()

    texts = [
        (row[0], _fact_text({"source": row[1], "target": row[2], "type": row[3], "description": row[4]}))
        for row in rows
    ]
    texts = [(row_id, text) for row_id, text in texts if text]
    if dry_run or not texts:
        return len(texts)
    return _rewrite_vectors(
        store, conn, texts, "UPDATE graph_edges SET fact_embedding = %s::vector WHERE id = %s", batch_size,
    )


def _count_source_chunks(conn, table: str, source_id: str) -> int:
    """How many chunk rows one source holds."""
    cursor = conn.cursor()
    try:
        cursor.execute(
            sql.SQL("SELECT count(*) FROM {table} WHERE source_id = %s").format(
                table=sql.Identifier(table)
            ),
            (source_id,),
        )
        return int(cursor.fetchone()[0])
    finally:
        cursor.close()


def _fetch_chunk_page(
    conn, table: str, source_id: str, after_id: Optional[Any], limit: int
) -> List[Tuple[Any, str]]:
    """One page of ``(id, text)`` ordered by id, starting after ``after_id``.

    Keyed off ``id`` rather than ``OFFSET`` so each page costs an index seek,
    and the page boundaries stay stable across the updates the caller makes
    between pages -- only the vector column changes, never ``id``.
    """
    cursor = conn.cursor()
    try:
        if after_id is None:
            cursor.execute(
                sql.SQL(
                    "SELECT id, text FROM {table} WHERE source_id = %s "
                    "ORDER BY id LIMIT %s"
                ).format(table=sql.Identifier(table)),
                (source_id, limit),
            )
        else:
            cursor.execute(
                sql.SQL(
                    "SELECT id, text FROM {table} WHERE source_id = %s AND id > %s "
                    "ORDER BY id LIMIT %s"
                ).format(table=sql.Identifier(table)),
                (source_id, after_id, limit),
            )
        return cursor.fetchall()
    finally:
        cursor.close()


def _write_chunk_page(conn, table: str, vector_column: str, store, page) -> int:
    """Embed one bounded page, commit its vectors, and return clips made."""
    texts, clipped = _bounded_embedding_texts([row[1] for row in page])
    vectors = store._embedding.embed_documents(texts)
    _require_one_vector_each(vectors, len(page), "chunks")
    cursor = conn.cursor()
    try:
        cursor.executemany(
            sql.SQL("UPDATE {table} SET {column} = %s::vector WHERE id = %s").format(
                table=sql.Identifier(table),
                column=sql.Identifier(vector_column),
            ),
            [(str(list(vector)), row[0]) for vector, row in zip(vectors, page)],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cursor.close()
    return clipped


def reembed_pgvector(source_id: str, batch_size: int, dry_run: bool) -> Tuple[int, int]:
    """Rewrite one source's vectors in place.

    Rows are updated, never deleted and re-inserted, so an interrupted run
    leaves every chunk present and simply re-does its batch next time.

    Chunks are read a page at a time rather than all at once. A source's text is
    the whole corpus: at the default chunk size 200k chunks materialise to about
    1.6 GB of Python strings, several times that for non-Latin scripts, and the
    result set is held alongside them until the cursor closes. That is enough to
    be OOM-killed inside a 4 GiB container while also holding the model -- and a
    kill here is what a torn index costs the most.

    Args:
        source_id: Source whose chunks to re-embed.
        batch_size: Chunks per page, per embed call and per transaction.
        dry_run: When true, count the work and change nothing.

    Returns:
        ``(chunks_seen, chunks_written)``.
    """
    store = VectorCreator.create_vectorstore(
        "pgvector", source_id=source_id, embeddings_key=settings.EMBEDDINGS_KEY
    )
    table, vector_column = store._table_name, store._vector_column
    conn = store._get_connection()

    seen = written = clipped = 0
    try:
        if dry_run:
            seen = _count_source_chunks(conn, table, source_id)
        else:
            after_id: Optional[Any] = None
            while True:
                page = _fetch_chunk_page(
                    conn, table, source_id, after_id, batch_size
                )
                if not page:
                    break
                clipped += _write_chunk_page(
                    conn, table, vector_column, store, page
                )
                after_id = page[-1][0]
                seen += len(page)
                written += len(page)

            _log_clipped_chunks(source_id, clipped)

        # The graph seeds every traversal from its own vectors, so leaving them
        # in the old model's space is the same silent mismatch this script
        # exists to remove -- and at equal widths nothing would report it.
        if settings.GRAPHRAG_ENABLED:
            nodes = reembed_graph_nodes(store, conn, source_id, batch_size, dry_run)
            facts = reembed_graph_facts(store, conn, source_id, batch_size, dry_run)
            if nodes or facts:
                logger.info(
                    "  %s: %d graph node(s), %d fact(s)%s",
                    source_id,
                    nodes,
                    facts,
                    "" if dry_run else " re-embedded",
                )
    finally:
        store.close()
    return seen, written


def reembed_faiss(source_id: str, batch_size: int, dry_run: bool) -> Tuple[int, int]:
    """Rebuild one FAISS index from the chunk text in its sidecar.

    A FAISS index is a flat array, so this rebuilds rather than updates. Every
    new vector is computed *before* the old index is touched, so an interrupt
    during embedding leaves the existing index intact -- and ``save_local``
    writes each file to a temporary path and moves it into place, so an
    interrupt during the write does too.

    Args:
        source_id: Source whose index to rebuild.
        batch_size: Chunks per embed call.
        dry_run: When true, count the work and change nothing.

    Returns:
        ``(chunks_seen, chunks_written)``.
    """
    # A width change is the main reason to run this, and it is exactly what
    # ``assert_embedding_dimensions`` refuses to open. The chunk text lives in
    # the sidecar rather than the index, so reading it needs no matching width,
    # and the index this reads is replaced below.
    store = VectorCreator.create_vectorstore(
        "faiss",
        source_id=source_id,
        embeddings_key=settings.EMBEDDINGS_KEY,
        skip_dimension_check=True,
    )
    chunks: List[Dict[str, Any]] = store.get_chunks() or []
    if dry_run or not chunks:
        return len(chunks), 0

    docs = [
        _RebuildDoc(chunk.get("text") or "", chunk.get("metadata") or {})
        for chunk in chunks
    ]
    embedding_texts, clipped = _bounded_embedding_texts(
        [doc.page_content for doc in docs]
    )

    # Constructing with ``docs_init`` embeds everything into a fresh in-memory
    # index and touches nothing on disk. The existing index is only replaced by
    # ``save_local`` below, so a failure while embedding leaves it intact.
    # Keep the existing ids: GraphRAG's ``graph_node_chunks`` rows and any id a
    # client already holds point at them.
    ids = [chunk.get("doc_id") for chunk in chunks]
    rebuilt = VectorCreator.create_vectorstore(
        "faiss",
        source_id=source_id,
        embeddings_key=settings.EMBEDDINGS_KEY,
        docs_init=docs,
        embedding_texts=embedding_texts,
        ids=ids if all(ids) else None,
        batch_size=batch_size,
    )
    rebuilt.save_local()
    _log_clipped_chunks(source_id, clipped)
    return len(chunks), len(docs)


def _count_qdrant_points(source_id: str) -> int:
    """How many points one source holds, read through a bare client (the dry run).

    ``QdrantStore`` creates a missing collection when it is built and loads the
    embedding model, and a dry run -- one given a mistyped ``--sources`` id
    above all -- must do neither.

    Args:
        source_id: Source whose points to count.

    Returns:
        The exact count; 0 when the collection does not exist.
    """
    from qdrant_client import models

    client = VectorCreator.store_class("qdrant")._new_client()
    try:
        collection = settings.QDRANT_COLLECTION_NAME
        if not client.collection_exists(collection):
            return 0
        source_filter = models.Filter(
            must=[models.FieldCondition(key="metadata.source_id", match=models.MatchValue(value=source_id))]
        )
        return int(client.count(collection, count_filter=source_filter, exact=True).count)
    finally:
        client.close()


def reembed_qdrant(source_id: str, batch_size: int, dry_run: bool) -> Tuple[int, int]:
    """Rewrite one source's Qdrant vectors in place from the text in each point's payload.

    Points are updated, never deleted and re-added, so their ids, payloads
    and chunk keys stay, and an interrupted run leaves every chunk present.
    The collection holds every source at one width, so a model of another
    width can't be written into it: that is refused before anything changes.

    Args:
        source_id: Source whose points to re-embed.
        batch_size: Points per page and per embed call.
        dry_run: When true, count the work and change nothing.

    Returns:
        ``(chunks_seen, chunks_written)``.

    Raises:
        ReembedError: The model's width differs from the collection's.
    """
    if dry_run:
        return _count_qdrant_points(source_id), 0
    store = VectorCreator.create_vectorstore("qdrant", source_id=source_id, embeddings_key=settings.EMBEDDINGS_KEY)
    width = store.collection_dimension()
    seen = written = clipped = 0
    for page in store.chunk_text_pages(batch_size):
        texts, page_clipped = _bounded_embedding_texts([text for _, text in page])
        vectors = store._embeddings.embed_documents(texts)
        if len(vectors) != len(page):
            raise RuntimeError(f"Got {len(vectors)} embeddings for {len(page)} chunks")
        if width and vectors and len(vectors[0]) != width:
            raise ReembedError(
                f"The Qdrant collection holds {width}-dim vectors and {settings.EMBEDDINGS_NAME} makes "
                f"{len(vectors[0])}-dim ones, so they can't be rewritten in place. Point "
                "QDRANT_COLLECTION_NAME at a new collection and re-ingest the sources, or set "
                "EMBEDDINGS_NAME back to the model the collection was built with."
            )
        store.replace_vectors([(point_id, vector) for (point_id, _), vector in zip(page, vectors)])
        clipped += page_clipped
        seen += len(page)
        written += len(page)
    _log_clipped_chunks(source_id, clipped)
    return seen, written


def record_source_model(source_id: str) -> None:
    """Stamp ``sources.model`` with the model these vectors were just built by.

    ``sources`` lives in the user-data database while the vectors may not, so
    this takes its own session. Left unwritten, the column keeps naming the old
    model and every consumer that trusts it -- the boot mismatch check above
    all -- reports a source as stale immediately after it was migrated.
    """
    from sqlalchemy import text

    from docsgpt.storage.db.session import db_session

    try:
        with db_session() as conn:
            conn.execute(
                text("UPDATE sources SET model = :model WHERE id = :id"),
                {"model": settings.EMBEDDINGS_NAME, "id": source_id},
            )
    except Exception as exc:  # noqa: BLE001 — the vectors are already rewritten
        logger.warning(
            "  %s: re-embedded, but could not update sources.model (%s). Retrieval "
            "is correct; the mismatch warning may persist until it is.",
            source_id,
            exc,
        )


def run(
    store_type: str,
    source_ids: Optional[Sequence[str]],
    batch_size: int,
    dry_run: bool,
) -> int:
    """Re-embed the requested sources. Returns a process exit code."""
    model = settings.EMBEDDINGS_NAME
    spec = resolve(model)
    logger.info(
        "Re-embedding %s with %s (%s)",
        store_type,
        model,
        f"{spec.dimension} dims" if spec else "width determined at runtime",
    )
    if dry_run:
        logger.info("Dry run: nothing will be written.")

    ids = list(source_ids) if source_ids else list_source_ids(store_type)
    if not ids:
        logger.warning("No sources found; nothing to do.")
        return 0
    logger.info("%d source(s) to process", len(ids))

    handler = _routines(store_type)[1]
    total_seen = total_written = 0
    failures: List[str] = []
    started = time.monotonic()

    for position, source_id in enumerate(ids, start=1):
        try:
            seen, written = handler(source_id, batch_size, dry_run)
            if written and not dry_run:
                record_source_model(source_id)
            total_seen += seen
            total_written += written
            logger.info(
                "[%d/%d] %s: %d chunk(s)%s",
                position,
                len(ids),
                source_id,
                seen,
                "" if dry_run else f", {written} re-embedded",
            )
        except Exception as exc:  # noqa: BLE001 -- one bad source must not stop the run
            failures.append(source_id)
            logger.error("[%d/%d] %s FAILED: %s", position, len(ids), source_id, exc)

    elapsed = time.monotonic() - started
    logger.info(
        "Done in %.1fs: %d chunk(s) seen, %d re-embedded, %d source(s) failed",
        elapsed,
        total_seen,
        total_written,
        len(failures),
    )
    if failures:
        logger.error("Failed sources: %s", ", ".join(failures))
        logger.error("Re-run with --sources %s to retry just those.", ",".join(failures))
        return 1
    if dry_run:
        logger.info("Re-run without --dry-run to apply.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m docsgpt.scripts.reembed",
        description=__doc__.split("\n\n")[0],
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="report what would change, write nothing"
    )
    parser.add_argument(
        "--sources", help="comma-separated source ids; default is every source"
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help=f"chunks per embed call (default {DEFAULT_BATCH_SIZE})",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    _log_setup(args.verbose)

    # Which model this installation uses may live in ``app_metadata`` rather
    # than the environment -- ``docsgpt.app`` resolves it at boot, and this
    # script never imports that. Without this, an install pinned to granite
    # with no EMBEDDINGS_NAME set (every stock Kubernetes deployment: the
    # manifests carry no embedding config at all) would re-embed its whole
    # index with the *legacy* code default and stamp ``sources.model`` to
    # match -- the silent cross-model index this script exists to repair.
    from docsgpt.storage.db.embeddings_pin import resolve_embeddings_pin

    resolve_embeddings_pin(logger)

    # Embed in this process. ``EMBEDDINGS_DELEGATE_TO_WORKER`` exists to keep a
    # model out of the API, which serves one query at a time and holds the
    # model for nothing in between. This is the opposite case: a batch job that
    # embeds every chunk in the index, where a broker round trip per batch adds
    # latency and a dependency on a worker running. Loading the model here also
    # means the script reports a real failure for a model it cannot load,
    # instead of timing out against an empty queue.
    if settings.EMBEDDINGS_DELEGATE_TO_WORKER:
        logger.info("Embedding in-process; worker delegation does not apply here.")
        settings.EMBEDDINGS_DELEGATE_TO_WORKER = False

    store_type = (settings.VECTOR_STORE or "").lower()
    if "ops_tooling" not in VectorCreator.capabilities(store_type):
        logger.error(
            "VECTOR_STORE is %r, which this script can't re-embed. For this store, "
            "delete and re-ingest the affected sources.",
            settings.VECTOR_STORE,
        )
        return 2

    sources = (
        [s.strip() for s in args.sources.split(",") if s.strip()]
        if args.sources
        else None
    )
    try:
        return run(store_type, sources, max(1, args.batch_size), args.dry_run)
    except ReembedError as exc:
        logger.error("%s", exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())

"""What a source row says about itself: its counts, its dates and its model, read one way everywhere."""

from __future__ import annotations

import json
import logging
import math
from typing import Any, Dict, Iterable, List, Optional, Union

from pydantic import BaseModel, ConfigDict, ValidationError

from docsgpt.core.settings import settings
from docsgpt.storage.db.source_config import SourceConfig
from docsgpt.vectorstore.model_registry import DEFAULT_LEGACY, resolve

logger = logging.getLogger(__name__)


def coerce_count(value: Any) -> Optional[int]:
    """A stored count (``tokens``, ``chunk_count``, ``byte_size``) as an int, or ``None`` when unknown.

    Workers send counts as form text and older rows held text, so a numeric
    string counts; a decimal is rounded. Anything else (``None``, empty or
    non-numeric text, a bool, a negative or non-finite number) is not a
    count and reads as unknown rather than zero.

    Args:
        value: The value to store.

    Returns:
        The count, or ``None``.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return int(round(number))


def source_model(row: dict) -> str:
    """The embedding model that built a source's index.

    A row without one pre-dates the column, so it was built by the legacy
    model (as the boot mismatch check reads it), not by an unknown one.

    Args:
        row: A ``sources`` row.

    Returns:
        The model's name.
    """
    return row.get("model") or DEFAULT_LEGACY


def same_model(a: Optional[str], b: Optional[str]) -> bool:
    """Whether two embedding model names are the same model, an alias read as its model.

    An unregistered name matches only the same string.

    Args:
        a: A model name.
        b: Another.

    Returns:
        True for the same model.
    """
    return (resolve(a) or a) == (resolve(b) or b)


def _text_of(item: Any) -> str:
    """The text of a chunk, a parser Document or a plain string."""
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        return str(item.get("text") or "")
    return str(getattr(item, "page_content", None) or getattr(item, "text", None) or "")


def chunk_totals(chunks: Iterable[Any]) -> dict:
    """How many chunks an index built from ``chunks`` holds, and the UTF-8 bytes of their text.

    Counted as the embed counts them: a chunk with no text but whitespace is
    never stored (``embed_and_store_documents``).

    Args:
        chunks: The documents about to be embedded (``page_content``), chunk
            dicts (``text``) or strings.

    Returns:
        ``{"chunk_count", "byte_size"}``.
    """
    count = size = 0
    for item in chunks:
        text = _text_of(item)
        if text.strip():
            count += 1
            size += len(text.encode("utf-8"))
    return {"chunk_count": count, "byte_size": size}


def store_totals(store: Any) -> dict:
    """``chunk_count`` and ``byte_size`` of what a source's vector store holds now, from one listing.

    For a path that changed part of an index (a reingest, an incremental
    sync) and so can't count from the documents it embedded. Every chunk the
    store lists counts, hand-added ones included.

    A store is read through :meth:`~docsgpt.vectorstore.base.BaseVectorStore.index_totals`,
    which raises when the store can't list: several stores' ``get_chunks`` read
    an error as "no chunks", which would save zero totals for a full index.

    Args:
        store: The source's vector store.

    Returns:
        ``{"chunk_count", "byte_size"}``, both None (unknown, so a later sync
        counts again) when the store can't list its chunks: the change was just
        written, so the stored totals no longer hold either.
    """
    from docsgpt.vectorstore.base import BaseVectorStore

    try:
        if isinstance(store, BaseVectorStore):
            count, size = store.index_totals()
        else:
            chunks = store.get_chunks() or []
            count, size = len(chunks), sum(len(_text_of(chunk).encode("utf-8")) for chunk in chunks)
    except Exception:  # noqa: BLE001 - the counts are a convenience; the index is already written
        logger.warning("Could not count the chunks of a source's index", exc_info=True)
        return {"chunk_count": None, "byte_size": None}
    return {"chunk_count": count, "byte_size": size}


def record_fields(row: dict) -> dict:
    """The fields both source listings return about the row itself.

    One builder so the two listings (``/api/sources`` and
    ``/api/sources/paginated``) can't drift apart.

    Args:
        row: A ``sources`` row.

    Returns:
        ``tokens``, ``chunk_count`` and ``byte_size`` (ints, or None when
        not counted yet); ``retriever``, the one ``config.retrieval`` names
        (the only record of it); and the dates: ``created_at``,
        ``updated_at`` (the last change to the source's settings or content,
        not an operational write) and ``last_synced_at`` (the last ingest,
        sync or reingest), with ``date``, its old name, kept one release for
        widget and extension callers. None of them is a document's date.
        ``description`` is the owner's note (or None). ``model`` is the one that built the index (``source_model``), not
        the current setting; ``model_current`` says whether that is the current ``EMBEDDINGS_NAME`` (an older
        model's index can't take chunk edits until a re-ingest), so callers never need the setting itself.
    """
    from docsgpt.storage.db import source_store

    mismatch = source_store.mismatch(row)
    return {
        **({"vector_store_mismatch": mismatch} if mismatch else {}),
        "description": row.get("description"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "last_synced_at": row.get("date"),
        "date": row.get("date"),
        "model": source_model(row),
        "model_current": same_model(source_model(row), settings.EMBEDDINGS_NAME),
        # Whether its files form a tree, spelled as the frontend reads it.
        "isNested": bool(row.get("directory_structure")),
        "tokens": coerce_count(row.get("tokens")),
        "chunk_count": coerce_count(row.get("chunk_count")),
        "byte_size": coerce_count(row.get("byte_size")),
        "retriever": SourceConfig.parse(row.get("config")).retrieval.retriever,
    }


def configured_retriever(config: Any) -> Optional[str]:
    """The retriever a source's stored config names, or ``None`` when it names none.

    ``config.retrieval.retriever`` is the only record of a source's retriever
    (GraphRAG enable writes it there). A config that leaves it out (a legacy
    ``{}``) names none, so an agent's own retriever still applies.

    Args:
        config: The row's ``config`` as stored.

    Returns:
        The retriever key, or ``None``.
    """
    retrieval = config.get("retrieval") if isinstance(config, dict) else None
    if not isinstance(retrieval, dict) or not retrieval.get("retriever"):
        return None
    return SourceConfig.parse(config).retrieval.retriever


class SourceOperationalState(BaseModel):
    """The keys of ``sources.metadata``: a source's operational state, not display or provenance.

    What the workers and routes keep about running a source, each key owned
    by its writer: ``vector_store`` (the last published index's backend),
    ``store_rebuild`` (a pending chunk-setting confirmation for a store change),
    ``ocr`` (remote OCR billed: last run and period totals,
    ``parser/file/ocr_usage.py``), ``ocr_skipped`` (files waiting for OCR:
    reason, files, since), ``ocr_language_warning`` (affected files and packs),
    ``s3_skipped`` (policy skips and retained copies),
    ``ingest_limit`` (partly indexed under the token
    limit), ``website`` (the last crawl report: pages, sites, fetched_at),
    ``sync_failures`` and ``sync_paused`` (``parser/sync_health.py``),
    ``fetch_failures`` (per path, the syncs in a row that could not fetch
    it: failures, error, since), ``sync_scheduled_at`` (the scheduler's
    claim on a slot), ``reingest_pending`` (paths a reingest is changing),
    ``rechunk_pending`` (the next reingest re-chunks every file),
    ``injection_review`` (``{allowed: [sha256, ...]}``, the owner's
    prompt-injection allowlist) and ``agents_move_pending`` (on a wiki
    copy: ``{from, actor}``, the agents of the source it was copied from
    move to it once every page embedded) and ``documents_stamped`` (the
    stamp pass's last visit: ``{version, done, at}``, ``worker.stamp_source_documents``) and
    ``manual_chunks`` (set while the source holds chunks added by hand, D23: one entry per chunk,
    the fields the file tree reads to find the ones whose document is gone, ``chunks.manual_chunk_entry``;
    the chunk routes keep it and drop it with the last one. A plain ``true`` is a source marked before
    the entries were kept: the tree reads the index once and writes them).

    Unknown keys stay readable (an older row, or a key a newer writer
    added), and a row whose known keys don't fit their types is still read
    as stored: this describes the data, it never refuses it.
    """

    model_config = ConfigDict(extra="allow")

    vector_store: Optional[str] = None
    store_rebuild: Optional[Dict[str, str]] = None
    ocr: Optional[Dict[str, Any]] = None
    ocr_skipped: Optional[Dict[str, Any]] = None
    ocr_language_warning: Optional[Dict[str, Any]] = None
    s3_skipped: Optional[Dict[str, int]] = None
    ingest_limit: Optional[Dict[str, Any]] = None
    website: Optional[Dict[str, Any]] = None
    sync_failures: Optional[Dict[str, Any]] = None
    sync_paused: Optional[Dict[str, Any]] = None
    fetch_failures: Optional[Dict[str, Dict[str, Any]]] = None
    sync_scheduled_at: Optional[str] = None
    reingest_pending: Optional[List[str]] = None
    rechunk_pending: Optional[bool] = None
    injection_review: Optional[Dict[str, Any]] = None
    agents_move_pending: Optional[Dict[str, Any]] = None
    documents_stamped: Optional[Dict[str, Any]] = None
    manual_chunks: Optional[Union[List[Dict[str, Any]], bool]] = None

    @classmethod
    def parse(cls, raw: Any) -> "SourceOperationalState":
        """Read a row's ``metadata`` (a dict, or the JSON text a legacy row holds), never raising.

        Args:
            raw: The stored value.

        Returns:
            The state; ``{}`` for anything that isn't an object.
        """
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                raw = None
        if not isinstance(raw, dict):
            return cls()
        try:
            return cls.model_validate(raw)
        except ValidationError:
            return cls.model_construct(**raw)

    def as_dict(self) -> dict:
        """The keys as stored, set ones only (unknown keys included), values untouched."""
        known = {key: getattr(self, key) for key in self.model_fields_set if key in type(self).model_fields}
        return {**known, **(self.__pydantic_extra__ or {})}

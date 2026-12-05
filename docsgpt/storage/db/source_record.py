"""What a source row says about itself: its counts, its dates and its model, read one way everywhere."""

from __future__ import annotations

import logging
import math
from typing import Any, Iterable, Optional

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

    Args:
        store: The source's vector store.

    Returns:
        ``{"chunk_count", "byte_size"}``, or ``{}`` when the store can't list
        its chunks (the stored totals are then left as they were).
    """
    try:
        chunks = store.get_chunks() or []
    except Exception:  # noqa: BLE001 - the counts are a convenience; the index is already written
        logger.warning("Could not count the chunks of a source's index", exc_info=True)
        return {}
    size = sum(len(_text_of(chunk).encode("utf-8")) for chunk in chunks)
    return {"chunk_count": len(chunks), "byte_size": size}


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
        the current setting.
    """
    return {
        "description": row.get("description"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "last_synced_at": row.get("date"),
        "date": row.get("date"),
        "model": source_model(row),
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

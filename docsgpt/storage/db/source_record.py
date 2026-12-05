"""What a source row says about itself: its counts, its dates and its model, read one way everywhere."""

from __future__ import annotations

import math
from typing import Any, Optional

from docsgpt.storage.db.source_config import SourceConfig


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


def record_fields(row: dict) -> dict:
    """The fields both source listings return about the row itself.

    One builder so the two listings (``/api/sources`` and
    ``/api/sources/paginated``) can't drift apart.

    Args:
        row: A ``sources`` row.

    Returns:
        ``tokens`` (an int, or None when not counted) and ``retriever``,
        the one ``config.retrieval`` names (the only record of it).
    """
    return {
        "tokens": coerce_count(row.get("tokens")),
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

"""One numbering for every source an answer cites.

Pre-fetched chunks reach the model as ``<document index="n">`` and the client
shows the answer's sources in that order, so a ``[n]`` the model writes opens
the n-th source. The search tools number their hits from the same list: the
agent seeds a registry with its pre-fetched documents (``ToolExecutor``
holds it, never ``tools_dict``, which is saved with a paused turn), a tool
appends each new hit and labels it with its position, and the agent lists its
sources in registry order.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from docsgpt.retriever.labels import chunk_key, normalize_source_id


def citation_key(doc: Any) -> Tuple[Any, ...]:
    """Identity of a retrieved chunk across retrievers and tools.

    The same chunk reached through the vector store and through the graph
    carries different extras (score, connector labels), so whole-dict
    equality would give one passage two numbers. The text is compared by its
    ``chunk_key``, taken at retrieval, because a copy's text may have changed
    since: a retrieval guardrail redacts it, and a paused turn's sources come
    back trimmed. A document without a key (saved before keys) hashes its text.

    Every retriever and tool labels a chunk with ``labels_from_metadata``, so
    the source it came from (``source_id``) and its document (``doc_id``, D26)
    are part of the identity: the same passage in two documents, or in two
    sources, is two citations even when title and ``source`` agree, and each
    opens its own document. A legacy chunk has no ``doc_id`` and is told apart
    by the rest.

    Args:
        doc: A retrieved document dict.

    Returns:
        tuple: ``(source_id, doc_id, source, title, chunk_key)``, a missing id
        as ``None``; ``(None, None, None, None, id(doc))`` for anything but a dict.
    """
    if isinstance(doc, dict):
        return (
            normalize_source_id(doc.get("source_id")) or None,
            doc.get("doc_id") or None,
            doc.get("source"),
            doc.get("title"),
            doc.get("chunk_key") or chunk_key(doc.get("text")),
        )
    return (None, None, None, None, id(doc))


def same_citation(key: Tuple[Any, ...], other: Tuple[Any, ...]) -> bool:
    """Whether two :func:`citation_key` values name one citation.

    Equal keys do. So do two that differ only in that one has a ``doc_id``
    and the other none: a source stored before documents had ids (a turn
    paused before the upgrade and resumed after it) is the passage a search
    now finds with its id, and keeps its number. And two of one document
    (the same ``doc_id``) that differ only in ``source``: a page's
    ``source`` is its address while its source shows links and its path
    while it hides them (``connectors.attribution.linkless_source``), so a
    turn paused on one side of the switch and resumed on the other keeps
    the page's number.

    Args:
        key: A citation key.
        other: Another.

    Returns:
        bool: True when they are one citation.
    """
    if key == other:
        return True
    if key[1] is not None and key[1] == other[1]:
        return key[:2] + key[3:] == other[:2] + other[3:]
    return (key[1] is None) != (other[1] is None) and key[:1] + key[2:] == other[:1] + other[2:]


def _withheld(doc: Any) -> bool:
    """Whether a retrieval control withheld this chunk's text (``"withheld": "policy"``)."""
    return isinstance(doc, dict) and bool(doc.get("withheld"))


def register_citation(registry: Optional[List[Dict]], doc: Dict) -> Optional[int]:
    """Add ``doc`` to the registry if new and return its 1-based number.

    A chunk a retrieval control withheld in one search (``withheld``) and
    returned as is by a later one takes the later copy's place in the
    registry, under the same number; a withheld copy never replaces one
    returned as is. Only the registry changes: a prefetched document keeps its
    own copy in the answer's sources (``_collect_internal_sources`` lists the
    turn's documents first), and a ``tool_result`` control that withholds the
    later search's result from the model leaves this copy in place.

    Args:
        registry: The answer's shared source list, or ``None`` when the tool
            runs outside an agent (it then keeps its per-call labels).
        doc: The retrieved document to number.

    Returns:
        int | None: The document's citation number, or ``None`` without a
        registry.
    """
    if registry is None:
        return None
    key = citation_key(doc)
    for index, existing in enumerate(registry):
        if same_citation(citation_key(existing), key):
            if _withheld(existing) and isinstance(doc, dict) and not _withheld(doc):
                registry[index] = doc
            return index + 1
    registry.append(doc)
    return len(registry)

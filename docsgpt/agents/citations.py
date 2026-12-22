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

from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from docsgpt.retriever.labels import chunk_key, legacy_document_key, normalize_source_id


class DocumentKey(NamedTuple):
    """The document a citation belongs to, including the labels older pauses kept."""

    source_id: str
    doc_id: Optional[str]
    legacy_doc_key: Optional[str]
    source: Optional[str]
    title: Optional[str]

    def matches(self, other: DocumentKey) -> bool:
        """Match within one source using the strongest identity both copies carry.

        A link toggle can change both display labels. Only fall back to those
        labels when the copies have no common identifier, as when a pause
        predates document ids and the next search finds the passage with one.
        """
        if self.source_id != other.source_id:
            return False
        if self.doc_id and other.doc_id:
            return self.doc_id == other.doc_id
        if self.legacy_doc_key and other.legacy_doc_key:
            return self.legacy_doc_key == other.legacy_doc_key
        return self.source == other.source and self.title == other.title


def document_key(doc: Dict) -> DocumentKey:
    """Get the document identity shared by all its passages, independent of their text."""
    source_id = normalize_source_id(doc.get("source_id"))
    doc_id = doc.get("doc_id")
    legacy_key = doc.get("legacy_doc_key")
    if not doc_id and not legacy_key:
        # An older pause can still carry the original labels. Leave the saved copy untouched.
        legacy_key = legacy_document_key(doc, source_id)
    return DocumentKey(source_id, doc_id, legacy_key, doc.get("source"), doc.get("title"))


CitationKey = Tuple[DocumentKey, str | int]


def citation_key(doc: Any) -> CitationKey:
    """Identity of a retrieved chunk across retrievers and tools.

    The same chunk reached through the vector store and through the graph
    carries different extras (score, connector labels), so whole-dict
    equality would give one passage two numbers. The text is compared by its
    ``chunk_key``, taken at retrieval, because a copy's text may have changed
    since: a retrieval guardrail redacts it, and a paused turn's sources come
    back trimmed. A document without a key (saved before keys) hashes its text.

    Args:
        doc: A retrieved document dict.

    Returns:
        The document and passage keys. A non-dict is matched by object identity.
    """
    if isinstance(doc, dict):
        return document_key(doc), doc.get("chunk_key") or chunk_key(doc.get("text"))
    return document_key({}), id(doc)


def same_citation(key: CitationKey, other: CitationKey) -> bool:
    """Whether two citation keys name the same passage of the same document."""
    return key[1] == other[1] and key[0].matches(other[0])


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

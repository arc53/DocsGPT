"""The graph relationships GraphRAG pre-fetch shows beside the chunks it returns.

A chunk the graph retrieved carries the strongest relationships it supports
under :data:`GRAPH_RELATIONS_KEY`; the prompt renders them inside that chunk's
``<document>``, so a ``[n]`` citing the document cites them too. They are
prompt-only (``connectors.attribution.PROMPT_ONLY_KEYS``) and go with the
chunk's text when a retrieval control withholds it; each is also scored on
its own, and one a control blocks is left out while the chunk stays.
"""

from __future__ import annotations

from typing import Any, Dict, List

from docsgpt.retriever.base import quote_source_name

GRAPH_RELATIONS_KEY = "graph_relations"

#: Most relationships shown beside one chunk.
RELATIONS_PER_CHUNK = 3
#: Longest relationship description shown; a longer one is cut.
MAX_RELATION_DESCRIPTION_CHARS = 200


def relation_entry(edge: Dict[str, Any]) -> Dict[str, Any]:
    """The part of a graph edge shown with a chunk.

    Args:
        edge: A row of ``GraphStore.relations_for_chunks``.

    Returns:
        dict: ``{id, source, type, target, description}``, the description cut
        to ``MAX_RELATION_DESCRIPTION_CHARS``.
    """
    return {
        "id": edge.get("id"),
        "source": edge.get("source"),
        "type": edge.get("type"),
        "target": edge.get("target"),
        "description": str(edge.get("description") or "")[:MAX_RELATION_DESCRIPTION_CHARS] or None,
    }


def format_graph_relation(relation: Any) -> str:
    """One relationship as the prompt line :func:`format_graph_relations` writes for it.

    It is also what the retrieval injection screen scores for that
    relationship (``BaseAgent._screen_docs``), so it scores what the model
    would read, whichever chunk the description came from.

    Args:
        relation: An entry of a chunk's :data:`GRAPH_RELATIONS_KEY` value.

    Returns:
        str: ``"source" --"type"--> "target": "description"``; ``""`` when it
        is not a relationship with both ends.
    """
    if not isinstance(relation, dict):
        return ""
    source = quote_source_name(relation.get("source"))
    target = quote_source_name(relation.get("target"))
    if not source or not target:
        return ""
    kind = quote_source_name(relation.get("type")) or quote_source_name("related to")
    line = f"{source} --{kind}--> {target}"
    description = quote_source_name(relation.get("description"))
    return f"{line}: {description}" if description else line


def format_graph_relations(relations: Any) -> str:
    """Relationships as prompt lines, every field quoted as inert data.

    Entity names, relation types and descriptions are what an extraction model
    read out of documents anyone may have written, so each is quoted the way a
    source name is (``quote_source_name``): on one line, with ``<`` and ``>``
    escaped, it cannot close the tag it sits in or pose as an instruction.

    Args:
        relations: The chunk's :data:`GRAPH_RELATIONS_KEY` value.

    Returns:
        str: One ``"source" --"type"--> "target": "description"`` line per
        relationship; ``""`` when there are none.
    """
    if not isinstance(relations, list):
        return ""
    lines: List[str] = [line for line in map(format_graph_relation, relations) if line]
    return "\n".join(lines)

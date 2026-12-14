"""Let the model search the knowledge graph itself, one edge at a time.

Graph retrieval normally runs as a ranker: seed a walk from the question,
diffuse mass over a subgraph, hand back the highest-scoring chunks. Measured
across five corpora that never beat plain vector search, because a question
whose answer lives two documents away has nothing in it for the seeding step to
match — the bridging entity is named in the *first* document, not the question.

Exposing the graph as tools removes the guess. The model can look up the
service, read which store it names, then fetch that store's page: the chain
followed deliberately rather than approximated by a diffusion. On a corpus built
so that vector search cannot shortcut the chain, this took two-hop answers from
1/8 to 8/8, against 0.40 for vector and 0.47 for one-shot graph retrieval.

It is not a general win, and is deliberately not a default. On ordinary prose
documentation it *lost* to plain vector search (0.50 against 0.90): it answers
well when a question names an entity and wanders when the question is a task
description. It also costs several model round-trips per answer instead of one.
So it is offered only where a source owner has already chosen search over
prefetch — the per-source exposure setting, or an agentic/research agent — and
suits content that is genuinely chain-structured: runbooks, service catalogues,
infrastructure inventories.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional

from docsgpt.agents.citations import register_citation
from docsgpt.agents.tools.action_contracts import contract, scalar
from docsgpt.agents.tools.base import Tool
from docsgpt.connectors.attribution import ConnectorLabelCache
from docsgpt.core.run_budget import is_budget_exhausted
from docsgpt.graphrag import graphrag_available
from docsgpt.retriever.labels import labels_from_metadata, prompt_title

logger = logging.getLogger(__name__)

GRAPH_TOOL_ID = "graph_search"
MAX_PAGE_CHARS = 1500
# Chunks cited behind each entity or relationship.
CITATIONS_PER_FACT = 2

_WHITESPACE = re.compile(r"\s+")


def _folded(text: Any) -> str:
    """``text`` with case and runs of whitespace folded, for finding a quote in a chunk."""
    return _WHITESPACE.sub(" ", str(text or "")).strip().casefold()


def _distance(row: Dict[str, Any]) -> float:
    """A matched node's distance to the query; an unknown one ranks last."""
    try:
        return float(row.get("distance"))
    except (TypeError, ValueError):
        return float("inf")


def citation_doc(
    source_id: str, chunk: Dict[str, Any], links: Optional[ConnectorLabelCache] = None
) -> Dict[str, Any]:
    """A graph chunk as the citation an answer can number and open.

    Labelled exactly as the retrievers label a chunk (``labels_from_metadata``:
    its ``source_id`` and the citation key the chunk lookup takes, ``doc_id``
    + ``chunk_key`` (D26)), so a chunk the graph cites and the same chunk
    retrieved by search are one document with one number, and a passage two
    documents share reopens the one the graph cited. Its source's labels are
    merged as the retrievers merge them (``ConnectorLabelCache.for_source``):
    while the source shows links the chunk's address is its ``url``, and
    while it hides them a ``source`` that is the address is replaced.

    Args:
        source_id: The source the chunk belongs to.
        chunk: ``{"text", "metadata"}`` as the store reads it.
        links: The caller's per-run lookup of its sources' link switches; a new one when not given.

    Returns:
        dict: The labels plus the chunk's full ``text``.
    """
    text = chunk.get("text") or ""
    metadata = chunk.get("metadata")
    return {
        **labels_from_metadata(metadata, text, source_id),
        "text": text,
        **(links or ConnectorLabelCache()).for_source(source_id, metadata),
    }


class GraphSearchTool(Tool):
    """Entity lookup, relationship traversal and page reads over a source's graph."""

    internal = True

    def __init__(self, config: Dict):
        self.config = config or {}
        self._store = None
        self.retrieved_docs: List[Dict] = []
        # Each source's link switch, looked up once per run.
        self._links = ConnectorLabelCache()

    # -- plumbing ------------------------------------------------------------
    def _sources(self) -> List[str]:
        source = self.config.get("source") or {}
        active = source.get("active_docs") or []
        if isinstance(active, str):
            active = [active]
        return [str(s) for s in active if s]

    def _get_store(self):
        if self._store is None:
            from docsgpt.graphrag.store import GraphStore

            self._store = GraphStore()
        return self._store

    def _release_store(self) -> None:
        """Hand the pooled connection back at the end of an action.

        The executor caches this tool for the whole agent run, so a store kept
        between actions pins one connection of the shared pgvector pool across
        every LLM round trip of that run -- minutes at a time, and enough
        concurrent runs exhaust the pool. ``GraphRAGRetriever`` releases its
        store before falling back for the same reason. Checking one back out
        costs a pool acquire.
        """
        store, self._store = self._store, None
        if store is None:
            return
        try:
            store.close()
        except Exception as exc:  # noqa: BLE001 -- releasing must not fail an action
            logger.debug(f"Graph tool could not release its store: {exc}")

    def _embed(self, text: str) -> Optional[List[float]]:
        try:
            from docsgpt.vectorstore.base import get_embeddings

            return get_embeddings().embed_query(text)
        except Exception as e:  # noqa: BLE001
            logger.error(f"Graph tool could not embed the query: {e}")
            return None

    # -- actions -------------------------------------------------------------
    def execute_action(self, action_name: str, **kwargs):
        # The graph lives in the pgvector store, so the flag alone is not
        # enough: under another vector store there is no graph to read.
        if not graphrag_available():
            return "The knowledge graph is not enabled for this deployment."
        if not self._sources():
            return "No graph-backed sources are configured."
        try:
            if action_name == "search_entities":
                return self._search_entities(**kwargs)
            if action_name == "get_relationships":
                return self._get_relationships(**kwargs)
            if action_name == "read_entity_pages":
                return self._read_entity_pages(**kwargs)
        except Exception as e:  # noqa: BLE001
            if is_budget_exhausted(e):
                raise
            logger.error(f"Graph tool action {action_name} failed: {e}", exc_info=True)
            return "The graph lookup failed."
        finally:
            self._release_store()
        return f"Unknown action: {action_name}"

    def _search_entities(self, **kwargs) -> str:
        query = str(kwargs.get("query") or "").strip()
        if not query:
            return "Error: 'query' parameter is required."
        limit = max(1, min(int(kwargs.get("k") or 8), 25))

        embedding = self._embed(query)
        if embedding is None:
            return "Entity search is unavailable."

        store = self._get_store()
        # Each source returns its own nearest; ranked together before the cut, so a
        # close match in a later source is not crowded out by weak ones in the first.
        found = sorted(
            (
                (source_id, row)
                for source_id in self._sources()
                for row in store.search_nodes_by_embedding(source_id, embedding, k=limit)
            ),
            key=lambda match: _distance(match[1]),
        )[:limit]
        if not found:
            return f"No entities found for {query!r}."
        citations: Dict[str, Dict[str, List[str]]] = {}
        aliases: Dict[str, Dict[str, List[str]]] = {}
        for source_id in dict.fromkeys(source_id for source_id, _ in found):
            node_ids = [row["id"] for sid, row in found if sid == source_id and row.get("id")]
            if node_ids:
                citations[source_id] = self._cite(
                    source_id, store.evidence_for(source_id, node_ids=node_ids, per_item=CITATIONS_PER_FACT)
                )
                aliases[source_id] = store.node_aliases(source_id, node_ids)
        lines: List[str] = []
        for source_id, row in found:
            similarity = 1.0 - float(row.get("distance") or 0.0)
            kind = f"{row['type']}, " if row.get("type") else ""
            description = (row.get("description") or "").strip()
            suffix = f" — {description[:160]}" if description else ""
            lines.append(f"- {row['name']} ({kind}match {similarity:.2f}){suffix}")
            node_id = row.get("id")
            if node_id:
                lines.append(f"  ids: source={source_id} node={node_id}")
                other_names = aliases.get(source_id, {}).get(node_id)
                if other_names:
                    lines.append(f"  also: {', '.join(other_names)}")
                cited = citations.get(source_id, {}).get(node_id)
                if cited:
                    lines.append(f"  evidence: {'; '.join(cited)}")
        return "Entities:\n" + "\n".join(lines)

    def _get_relationships(self, **kwargs) -> str:
        entity = str(kwargs.get("entity") or "").strip()
        if not entity:
            return "Error: 'entity' parameter is required."

        store = self._get_store()
        lines: List[str] = []
        for source_id in self._sources():
            edges = store.entity_relationships(source_id, entity)
            edge_ids = [edge["id"] for edge in edges if edge.get("id")]
            cited = (
                self._cite(source_id, store.evidence_for(source_id, edge_ids=edge_ids, per_item=CITATIONS_PER_FACT))
                if edge_ids else {}
            )
            for edge in edges:
                relation = edge.get("type") or "related to"
                description = (edge.get("description") or "").strip()
                suffix = f" — {description[:160]}" if description else ""
                lines.append(f"- {edge['source']} --{relation}--> {edge['target']}{suffix}")
                if edge.get("id"):
                    lines.append(
                        f"  ids: source={source_id} edge={edge['id']} "
                        f"from={edge.get('source_node_id')} to={edge.get('target_node_id')}"
                    )
                if cited.get(edge.get("id")):
                    lines.append(f"  evidence: {'; '.join(cited[edge['id']])}")
        if not lines:
            return (
                f"No relationships found for {entity!r}. Try search_entities first "
                "to get the exact name used in the graph."
            )
        return f"Relationships for {entity!r}:\n" + "\n".join(lines)

    def _read_entity_pages(self, **kwargs) -> str:
        entity = str(kwargs.get("entity") or "").strip()
        if not entity:
            return "Error: 'entity' parameter is required."

        store = self._get_store()
        docs: List[Dict[str, Any]] = []
        for source_id in self._sources():
            for page in store.entity_pages(source_id, entity):
                # The retrievers' own labelling: a page read here and the same
                # chunk retrieved by internal_search are one document, and
                # citations key on (source, title). Labelling it differently
                # gives that document two citation numbers.
                docs.append(citation_doc(source_id, page, self._links))
        # Inside an agent each page is screened as a retrieved document first,
        # so a page a retrieval control withholds is replaced on its own.
        screen = self.config.get("retrieval_screen")
        if callable(screen):
            docs = screen(docs)
        parts: List[str] = []
        for doc in docs:
            if doc not in self.retrieved_docs:
                self.retrieved_docs.append(doc)
            header = prompt_title(doc)
            # Numbered from the answer's registry so a ``[n]`` the model
            # writes for this page opens it.
            number = register_citation(self.config.get("citation_registry"), doc)
            label = f"[{number}] {header}" if number else header
            parts.append(f"--- {label} ---\n{doc['text'][:MAX_PAGE_CHARS]}")
        if not parts:
            return f"No documents mention {entity!r}."
        return "\n\n".join(parts)

    def _cite(self, source_id: str, evidence: Dict[str, List[Dict[str, Any]]]) -> Dict[str, List[str]]:
        """Turn the chunks behind entities or relationships into numbered citations (D38).

        Each chunk becomes a citation document (``citation_doc``), screened
        like a page this tool reads, numbered from the answer's registry so a
        ``[n]`` the model writes opens it, and kept as a retrieved document.
        A fact's quote is shown only while the screened chunk still contains
        it: a withheld chunk shows its label alone. The label names the
        document by its screened title (``prompt_title``).

        Args:
            source_id: The source.
            evidence: ``{node or edge id: [{chunk_id, evidence}]}`` from
                ``GraphStore.evidence_for``.

        Returns:
            ``{node or edge id: ['[n] title: "quote"' or '[n] title']}``; without
            a registry the label is the title alone.
        """
        chunk_ids = list(dict.fromkeys(row["chunk_id"] for rows in evidence.values() for row in rows))
        if not chunk_ids:
            return {}
        chunks = self._get_store().get_chunk_texts(source_id, chunk_ids)
        found = [chunk_id for chunk_id in chunk_ids if chunk_id in chunks]
        docs = [citation_doc(source_id, chunks[chunk_id], self._links) for chunk_id in found]
        screen = self.config.get("retrieval_screen")
        if callable(screen) and docs:
            docs = screen(docs)
        labels: Dict[str, tuple] = {}
        for chunk_id, doc in zip(found, docs):
            if doc not in self.retrieved_docs:
                self.retrieved_docs.append(doc)
            header = prompt_title(doc)
            number = register_citation(self.config.get("citation_registry"), doc)
            labels[chunk_id] = (f"[{number}] {header}" if number else header, doc)
        cited: Dict[str, List[str]] = {}
        for item, rows in evidence.items():
            for row in rows:
                if row["chunk_id"] not in labels:
                    continue
                label, doc = labels[row["chunk_id"]]
                quote = row.get("evidence")
                if quote and not doc.get("withheld") and _folded(quote) in _folded(doc.get("text")):
                    label = f'{label}: "{quote}"'
                cited.setdefault(item, []).append(label)
        return cited

    # -- metadata ------------------------------------------------------------
    action_contracts = {
        "search_entities": contract(
            scalar(
                "string",
                "Matching entities, one per line, each with its source and node ids and the [n] citations "
                "behind it, or why none were found.",
            ),
            read_only=True,
        ),
        "get_relationships": contract(
            scalar(
                "string",
                "The entity's relationships, one per line, each with its source, edge and endpoint ids and "
                "the [n] citations behind it, or why none were found.",
            ),
            read_only=True,
        ),
        "read_entity_pages": contract(
            scalar("string", "The pages that mention the entity, each under a [n] header."),
            read_only=True,
        ),
    }

    def get_actions_metadata(self):
        return [
            {
                "name": "search_entities",
                "description": (
                    "Find named things in the knowledge graph — services, components, "
                    "settings, people — whose names resemble a query. Use this first to "
                    "learn the exact name the graph uses before asking for its "
                    "relationships."
                ),
                "parameters": {
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "What to look for, e.g. a service or component name.",
                            "filled_by_llm": True,
                            "required": True,
                        },
                        "k": {
                            "type": "integer",
                            "description": "How many entities to return (default 8).",
                            "filled_by_llm": True,
                            "required": False,
                        },
                    }
                },
            },
            {
                "name": "get_relationships",
                "description": (
                    "List what an entity is connected to, as 'source --relation--> target'. "
                    "This is how you answer a question about something the question does not "
                    "name: look up what it points at, then read that thing's pages."
                ),
                "parameters": {
                    "properties": {
                        "entity": {
                            "type": "string",
                            "description": "Exact entity name, as returned by search_entities.",
                            "filled_by_llm": True,
                            "required": True,
                        }
                    }
                },
            },
            {
                "name": "read_entity_pages",
                "description": (
                    "Read the documentation an entity appears in, the page it is about "
                    "first. Use this once you know which entity holds the answer."
                ),
                "parameters": {
                    "properties": {
                        "entity": {
                            "type": "string",
                            "description": "Exact entity name, as returned by search_entities.",
                            "filled_by_llm": True,
                            "required": True,
                        }
                    }
                },
            },
        ]

    def get_config_requirements(self):
        return {}


def build_graph_tool_entry() -> Dict:
    """The synthetic ``tools_dict`` entry for the graph tool."""
    tool = GraphSearchTool({})
    actions = []
    for action in tool.get_actions_metadata():
        entry = dict(action)
        entry["active"] = True
        actions.append(entry)
    return {"name": "graph_search", "actions": actions}


def sources_have_graph(source: Dict) -> bool:
    """Whether any active source actually has a graph to search."""
    active = source.get("active_docs") or []
    if isinstance(active, str):
        active = [active]
    if not active:
        return False
    try:
        from docsgpt.graphrag.store import GraphStore

        counts = GraphStore().count_nodes_many([str(a) for a in active])
        return any(count > 0 for count in counts.values())
    except Exception as e:  # noqa: BLE001
        logger.debug(f"Could not check for graphs: {e}")
        return False


def _graph_source_scope(retriever_config: Dict) -> Dict:
    """The run's search ``source`` narrowed to the sources set to graph retrieval.

    ``retriever_config["sources"]`` carries each source's retrieval config;
    one whose retriever is not ``graphrag`` (a wiki copied from a graph
    source, a source switched back to classic) is left out even if graph rows
    of it remain. A source the list does not describe is kept, so a run
    without per-source detail is scoped as before.
    """
    source = retriever_config.get("source") or {}
    active = source.get("active_docs") or []
    if isinstance(active, str):
        active = [active]
    retrievers = {}
    for entry in retriever_config.get("sources") or []:
        retrieval = entry.get("retrieval") if isinstance(entry, dict) else None
        name = retrieval.get("retriever") if isinstance(retrieval, dict) else getattr(retrieval, "retriever", None)
        if entry.get("id"):
            retrievers[str(entry["id"])] = name
    if not retrievers:
        return source
    kept = [a for a in active if retrievers.get(str(a), "graphrag") == "graphrag"]
    return {**source, "active_docs": kept}


def add_graph_search_tool(tools_dict: Dict, retriever_config: Dict) -> None:
    """Add the graph tool when the agent's search-tool sources include a graph.

    No setting of its own: ``retriever_config`` already carries exactly the
    sources the agent may *search* — the ones a source owner exposed as a
    search tool, or every source for an agentic/research agent — so the graph
    tool follows that same per-source exposure choice (``agentic_tool`` or
    ``prefetch_and_tool``). A graph source left at ``prefetch`` in a classic
    agent is used for ranking only. Only sources set
    to graph retrieval count (``_graph_source_scope``), and of those only
    ones with nodes.
    """
    if not graphrag_available():
        return
    source = _graph_source_scope(retriever_config)
    if not source.get("active_docs") or not sources_have_graph(source):
        return

    entry = build_graph_tool_entry()
    # The executor resolves tools by ``id``; this one is synthetic (no DB row).
    entry["id"] = GRAPH_TOOL_ID
    entry["config"] = {"source": source}
    tools_dict[GRAPH_TOOL_ID] = entry

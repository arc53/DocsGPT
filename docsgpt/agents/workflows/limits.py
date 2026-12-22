"""Path checks shared by builder previews and runnable workflow saves."""

from collections import defaultdict
from dataclasses import dataclass

from docsgpt.agents.workflows.schemas import parent_id_of
from docsgpt.core.settings.agents import WORKFLOW_MAX_VISITS


@dataclass(frozen=True)
class OverlongPath:
    """A path that already exceeds the visit budget without following a cycle."""

    visits: int
    loop: str | None = None

    def message(self) -> str:
        """Explain which path to shorten and how visits are counted."""
        if self.loop:
            return (
                f'An item in Loop "{self.loop}" can take {self.visits} node visits. '
                f"Shorten the path to at most {WORKFLOW_MAX_VISITS} node visits per item."
            )
        return (
            f"A workflow path can take {self.visits} node visits. Shorten it to at most "
            f"{WORKFLOW_MAX_VISITS} node visits, including Start, End and repeat visits."
        )


def _path_lengths(entry: str, outgoing: dict[str, list[str]]) -> dict[str, int]:
    """Count visits from each reachable node, sharing the tails where branches join.

    An iterative depth-first walk finishes a node after its successors. An
    edge back to an active ancestor has no length yet and contributes zero.
    Only the engine knows how often a cycle runs. Each node and edge is
    processed once, even for a chain of branches that split and rejoin.

    Args:
        entry: Start or the first node of a Loop body.
        outgoing: The edges the engine can follow, grouped by source.

    Returns:
        Visit counts including each node itself, keyed by reachable node id.
    """
    lengths: dict[str, int] = {}
    active: set[str] = set()
    stack = [(entry, False)]
    while stack:
        node_id, finishing = stack.pop()
        targets = outgoing.get(node_id, [])
        if finishing:
            active.remove(node_id)
            lengths[node_id] = 1 + max((lengths.get(target, 0) for target in targets), default=0)
        elif node_id not in active and node_id not in lengths:
            active.add(node_id)
            stack.append((node_id, True))
            stack.extend((target, False) for target in reversed(targets))
    return lengths


def overlong_path(nodes: list[dict], edges: list[dict], *, embedded: bool = False) -> OverlongPath | None:
    """Check reachable paths, with a fresh budget for each Loop body.

    Args:
        nodes: Nodes in the builder's graph format.
        edges: Edges in the same format.
        embedded: Preview runs take edges in request order. Stored workflows
            read them in edge-id order.

    Returns:
        The first known violation, if any. Repeats are always counted at runtime.
    """
    if len(nodes) <= WORKFLOW_MAX_VISITS:
        return None
    start = next((node["id"] for node in nodes if node.get("type") == "start"), None)
    if not start:
        return None

    by_id = {node["id"]: node for node in nodes}
    parents = {key: parent_id_of(node.get("data")) for key, node in by_id.items()}
    entries: dict[str, set[str]] = defaultdict(set)
    for key, parent in parents.items():
        if parent and by_id[key].get("type") != "note":
            entries[parent].add(key)

    outgoing: dict[str, list[str]] = defaultdict(list)
    if not embedded:
        edges = sorted(edges, key=lambda edge: edge.get("id", ""))
    for edge in edges:
        source = edge.get("source") or edge.get("source_id")
        target = edge.get("target") or edge.get("target_id")
        if source not in by_id or target not in by_id or parents[source] != parents[target]:
            continue
        kind = by_id[source].get("type")
        parent = parents[source]
        if parent and kind != "note":
            entries[parent].discard(target)
        # As in WorkflowEngine, only a decision or an answer chooses a way out.
        if kind != "end" and (kind in ("condition", "ask_person") or not outgoing[source]):
            outgoing[source].append(target)

    lengths = _path_lengths(start, outgoing)
    if lengths[start] > WORKFLOW_MAX_VISITS:
        return OverlongPath(lengths[start])
    for loop, candidates in entries.items():
        if loop not in lengths or len(candidates) != 1:
            continue
        entry = next(iter(candidates))
        visits = _path_lengths(entry, outgoing)[entry]
        if visits > WORKFLOW_MAX_VISITS:
            return OverlongPath(visits, by_id[loop].get("title") or loop)
    return None

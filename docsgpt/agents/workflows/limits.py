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


@dataclass
class _CycleBudget:
    """Bound extra edge and ancestor checks across the whole graph, including Loop bodies.

    Finding a longest simple path through arbitrary cycles can take exponential
    work. If the search runs out of checks, the engine still counts every visit.
    """

    remaining: int = 50_000


def _branch_fits(
    entry: str,
    outgoing: dict[str, list[str]],
    tails: dict[str, int],
    active: set[str],
    blocked: set[str],
    budget: _CycleBudget,
) -> bool:
    """Bound the branch by its reachable cyclic region plus one acyclic tail.

    A run can only leave the region once. Ignore exits back to the current
    path and remember them for reuse. Stop when the bound no longer proves
    the branch fits.
    """
    seen = {entry}
    pending = [entry]
    longest_tail = 0
    while pending:
        for target in outgoing.get(pending.pop(), ()):
            budget.remaining -= 1
            if budget.remaining <= 0:
                return False
            if target in active:
                blocked.add(target)
            elif target in tails:
                longest_tail = max(longest_tail, tails[target])
            elif target not in seen:
                seen.add(target)
                pending.append(target)
            if len(active) + len(seen) + longest_tail > WORKFLOW_MAX_VISITS:
                return False
    return True


def _check_cycles(
    entry: str,
    outgoing: dict[str, list[str]],
    tails: dict[str, int],
    budget: _CycleBudget,
) -> int | None:
    """Check alternate entries to cycles without counting a repeat.

    A suffix that fit at a greater depth still fits if every exit we had to
    skip is still blocked by an ancestor. An extra blocked exit can only
    shorten that suffix. Record those ancestors as each branch finishes.

    Args:
        entry: Start or the entry of a Loop body.
        outgoing: The edges the engine can follow.
        tails: Exact lengths from nodes that cannot reach a cycle.
        budget: Remaining work for all cycles in this graph.

    Returns:
        A witnessed overrun, or None if none was found within the work budget.
    """
    active = {entry}
    checked: dict[str, tuple[int, set[str]]] = {}
    stack = [(entry, iter(outgoing[entry]), set[str]())]
    while stack and budget.remaining > 0:
        node, targets, blocked = stack[-1]
        target = next(targets, None)
        if target is None:
            blocked.discard(node)
            checked[node] = len(stack), blocked
            stack.pop()
            active.remove(node)
            if stack:
                budget.remaining -= len(blocked)
                stack[-1][2].update(blocked)
            continue

        budget.remaining -= 1
        if target in active:
            blocked.add(target)
        elif target in tails:
            visits = len(stack) + tails[target]
            if visits > WORKFLOW_MAX_VISITS:
                return visits
        elif len(stack) == WORKFLOW_MAX_VISITS:
            return len(stack) + 1
        else:
            if target in checked:
                depth, skipped = checked[target]
                budget.remaining -= len(skipped)
                if depth >= len(stack) + 1 and skipped <= active:
                    blocked.update(skipped)
                    continue
            if len(outgoing[node]) > 1 and _branch_fits(target, outgoing, tails, active, blocked, budget):
                continue
            active.add(target)
            stack.append((target, iter(outgoing[target]), set()))
    return None


def _path_lengths(entry: str, outgoing: dict[str, list[str]], budget: _CycleBudget) -> dict[str, int]:
    """Find a reachable overrun, sharing the tails where branches join.

    Ignoring back edges gives a real path and exact lengths from any node
    that cannot reach a cycle. Only try alternate entries if they could
    change whether the run fits.

    Args:
        entry: Start or the first node of a Loop body.
        outgoing: The edges the engine can follow, grouped by source.
        budget: Remaining work for the bounded second pass.

    Returns:
        Known visit counts, keyed by reachable node id.
    """
    lengths: dict[str, int] = {}
    tails: dict[str, int] = {}
    active: set[str] = set()
    stack = [(entry, False)]
    while stack:
        node_id, finishing = stack.pop()
        targets = outgoing.get(node_id, [])
        if finishing:
            active.remove(node_id)
            lengths[node_id] = 1 + max((lengths.get(target, 0) for target in targets), default=0)
            if all(target in tails for target in targets):
                tails[node_id] = lengths[node_id]
        elif node_id not in active and node_id not in lengths:
            active.add(node_id)
            stack.append((node_id, True))
            stack.extend((target, False) for target in reversed(targets))
    if entry not in tails and lengths[entry] <= WORKFLOW_MAX_VISITS < len(lengths):
        visits = _check_cycles(entry, outgoing, tails, budget)
        if visits:
            lengths[entry] = visits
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

    # Decision exit order has no bearing on reachability. Give the bounded
    # search the same choices in preview and publication.
    for source, targets in outgoing.items():
        if len(targets) > 1:
            outgoing[source] = sorted(set(targets))

    budget = _CycleBudget()
    lengths = _path_lengths(start, outgoing, budget)
    if lengths[start] > WORKFLOW_MAX_VISITS:
        return OverlongPath(lengths[start])
    for loop, candidates in entries.items():
        if loop not in lengths or len(candidates) != 1:
            continue
        entry = next(iter(candidates))
        visits = _path_lengths(entry, outgoing, budget)[entry]
        if visits > WORKFLOW_MAX_VISITS:
            return OverlongPath(visits, by_id[loop].get("title") or loop)
    return None


def _path_inputs(nodes: list[dict], edges: list[dict]) -> tuple[dict, dict]:
    """What ``overlong_path`` reads of a graph: each node's type and Loop, and each edge's ends, by id."""
    return (
        {node["id"]: (node.get("type"), parent_id_of(node.get("data"))) for node in nodes},
        {
            edge["id"]: (edge.get("source") or edge.get("source_id"), edge.get("target") or edge.get("target_id"))
            for edge in edges
        },
    )


def same_path_inputs(
    stored_nodes: list[dict], stored_edges: list[dict], nodes: list[dict], edges: list[dict]
) -> bool:
    """Whether an edit leaves everything the path check reads as it was stored.

    Edge ids count, because stored edges are followed in id order. Titles,
    positions, prompts, conditions and Loop caps don't. The visit counts of two
    graphs can't be compared instead: ``overlong_path`` stops at the first
    violation, and its count is a lower bound when the path has a cycle.

    Args:
        stored_nodes: The stored graph's nodes in builder shape.
        stored_edges: The stored graph's edges.
        nodes: The submitted nodes, each with a unique id.
        edges: The submitted edges, each with a unique id.

    Returns:
        True when both graphs have the same paths.
    """
    return _path_inputs(stored_nodes, stored_edges) == _path_inputs(nodes, edges)

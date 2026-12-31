"""A portable file includes the whole graph. A run follows one path, as does each Loop item."""

import copy
from types import SimpleNamespace
from typing import Callable

import pytest

from docsgpt.agents.workflows.limits import OverlongPath, overlong_path, same_path_inputs
from docsgpt.agents.workflows.workflow_engine import WorkflowEngine
from docsgpt.api.user.workflows.routes import workflow_graph_errors
from tests.agents.test_workflow_preview_flag import _agent

pytestmark = pytest.mark.unit


def _edges(*ids: str) -> list[dict]:
    """Connect consecutive node ids."""
    return [{"id": f"{a}-{b}", "source": a, "target": b} for a, b in zip(ids, ids[1:])]


def _chain(count: int) -> dict:
    """Make a straight path of exactly count visits, including Start and End."""
    nodes = [{"id": f"n{i}", "type": "state"} for i in range(count)]
    nodes[0]["type"] = "start"
    nodes[-1]["type"] = "end"
    return {"nodes": nodes, "edges": _edges(*(n["id"] for n in nodes))}


def _engine(graph: dict) -> WorkflowEngine:
    """Run the engine directly, as for an existing stored graph."""
    parsed = _agent(workflow=graph)._parse_embedded_workflow()
    assert parsed is not None
    return WorkflowEngine(parsed, SimpleNamespace(chat_history=[]))


def _publish_errors(graph: dict) -> list[str]:
    """Validate a graph as for a runnable workflow."""
    return workflow_graph_errors(graph, draft=False, user_id=None)


@pytest.mark.parametrize("count", [49, 50, 51])
def test_every_visit_counts_even_when_progress_hides_the_endpoints(count: int) -> None:
    graph = _chain(count)
    assert workflow_graph_errors(graph, draft=True, user_id=None) == []
    errors = _publish_errors(graph)
    engine = _engine(graph)
    events = list(engine.execute({}, "q"))
    assert len(engine.execution_log) == min(count, 50)
    assert events[0]["step_total"] == count - 2
    if count <= 50:
        assert errors == []
        assert not engine.step_limit_reached
        assert engine.execution_log[-1]["node_type"] == "end"
    else:
        assert len(errors) == 1 and "51" in errors[0] and "50 node visits" in errors[0]
        assert engine.step_limit_reached
        assert events[-1]["type"] == "error" and events[-1]["user_facing"] is True
        assert "50 node visits" in events[-1]["error"]


def test_oversized_embedded_preview_stops_before_running_any_node() -> None:
    graph = _chain(51)
    for edge in graph["edges"]:
        edge["source_id"] = edge.pop("source")
        edge["target_id"] = edge.pop("target")
    agent = _agent(workflow=graph, show_prompt_detail=True)
    events = list(agent._gen_inner("q", log_context=None))
    assert len(events) == 1 and events[0]["type"] == "error"
    assert "51" in events[0]["error"] and "50 node visits" in events[0]["error"]
    assert events[0]["user_facing"] is True
    assert agent._engine is None


@pytest.mark.parametrize("count", [3, 51])
def test_embedded_preview_rejects_a_duplicate_id_before_execution(count: int) -> None:
    graph = _chain(count)
    # A last-wins lookup would see End here. The engine would run the original state node.
    graph["nodes"].append({"id": "n1", "type": "end"})
    assert _publish_errors(graph) == ["Duplicate node id: n1"]
    agent = _agent(workflow=graph, show_prompt_detail=True)
    events = list(agent._gen_inner("q", log_context=None))
    assert agent._engine is None
    assert len(events) == 1 and events[0]["type"] == "error"


@pytest.mark.parametrize("branch_type", ["condition", "ask_person"])
def test_paths_that_share_an_end_are_checked_separately(branch_type: str) -> None:
    graph = _chain(50)
    node = graph["nodes"][1]
    if branch_type == "condition":
        node.update(type=branch_type, data={"cases": [{"sourceHandle": "yes", "expression": "true"}]})
        fallback = "else"
    else:
        node.update(type=branch_type, data={"message": "OK?", "answers": [{"label": "OK", "sourceHandle": "yes"}]})
        fallback = "no_answer"
    graph["edges"][1]["sourceHandle"] = "yes"
    branch = [f"b{i}" for i in range(47)]
    graph["nodes"].extend({"id": node_id, "type": "state"} for node_id in branch)
    extra = _edges("n1", *branch, "n49")
    extra[0]["sourceHandle"] = fallback
    graph["edges"].extend(extra)
    assert _publish_errors(graph) == []  # 97 nodes, 50 visits on either path.

    # Only the second branch needs another visit.
    graph["nodes"].append({"id": "last", "type": "state"})
    graph["edges"][-1:] = _edges(branch[-1], "last", "n49")
    errors = _publish_errors(graph)
    assert len(errors) == 1 and "51" in errors[0] and "50 node visits" in errors[0]


def test_unreachable_nodes_do_not_fund_repeats_or_count_against_a_short_path() -> None:
    graph = _chain(201)
    graph["edges"][1]["target"] = "n200"
    assert _publish_errors(graph) == []
    engine = _engine(graph)
    list(engine.execute({}, "q"))
    assert len(engine.execution_log) == 3

    graph["edges"][1]["target"] = "n1"
    assert _publish_errors(graph) == []  # Repetition is a runtime check.
    engine = _engine(graph)
    events = list(engine.execute({}, "q"))
    assert engine.step_limit_reached and len(engine.execution_log) == 50
    assert "50 node visits" in events[-1]["error"]


def _cyclic_chain(count: int, shortcut_first: bool = True) -> dict:
    """A can skip the chain to B, and B can go back to the chain. Both take Else."""
    chain = [f"n{i}" for i in range(count - 4)]
    ids = ["start", "A", *chain, "B", "end"]
    nodes = [{"id": key, "type": "state"} for key in ids]
    nodes[0]["type"], nodes[-1]["type"] = "start", "end"
    for decision in (nodes[1], nodes[-2]):
        decision.update(type="condition", data={"cases": [{"sourceHandle": "yes", "expression": "false"}]})
    edges = _edges(*ids)
    edges[1]["sourceHandle"] = edges[-1]["sourceHandle"] = "else"
    shortcut = {"id": "0" if shortcut_first else "z", "source": "A", "target": "B", "sourceHandle": "yes"}
    edges.insert(1 if shortcut_first else 2, shortcut)
    edges.insert(-1, {"id": "back", "source": "B", "target": chain[0], "sourceHandle": "yes"})
    return {"nodes": nodes, "edges": edges}


@pytest.mark.parametrize("shortcut_first", [True, False])
@pytest.mark.parametrize("count", [50, 51])
def test_two_entries_to_a_cycle_count_the_full_path_in_either_order(count: int, shortcut_first: bool) -> None:
    graph = _cyclic_chain(count, shortcut_first)
    graph["nodes"].append({"id": "unreachable", "type": "note"})

    engine = _engine(graph)
    list(engine.execute({}, "q"))
    assert engine.step_limit_reached == (count > 50)
    errors = _publish_errors(graph)
    if count == 50:
        assert errors == []
    else:
        assert len(errors) == 1 and "51 node visits" in errors[0]
        agent = _agent(workflow=graph, show_prompt_detail=True)
        events = list(agent._gen_inner("q", log_context=None))
        assert agent._engine is None
        assert len(events) == 1 and "51 node visits" in events[0]["error"]


@pytest.mark.parametrize("count", [50, 51])
def test_dense_short_cycles_do_not_hide_an_independent_branch(count: int) -> None:
    graph = _cyclic_chain(count)
    # Every permutation is possible, but a run can take only one exit.
    group = [f"a{i}" for i in range(15)]
    exits = [f"end{i}" for i in range(50)]
    graph["nodes"].extend({"id": key, "type": "condition"} for key in group)
    graph["nodes"].extend({"id": key, "type": "end"} for key in exits)
    graph["edges"].extend(_edges("A", group[0]))
    for source in group:
        for target in [*group, "A", *exits]:
            if source != target:
                graph["edges"].extend(_edges(source, target))
    assert overlong_path(**graph) == (OverlongPath(51) if count == 51 else None)


def test_search_exhaustion_does_not_turn_a_short_cycle_into_a_limit_error() -> None:
    # Many exits defeat a distinct-node bound. Trying all permutations of the
    # decisions would be prohibitive, but even the longest simple path fits.
    decisions = [f"d{i}" for i in range(15)]
    exits = [f"end{i}" for i in range(50)]
    nodes = [{"id": "start", "type": "start"}]
    nodes.extend({"id": key, "type": "condition"} for key in decisions)
    nodes.extend({"id": key, "type": "condition"} for key in exits)
    nodes.append({"id": "end", "type": "end"})
    edges = _edges("start", decisions[0])
    for key in exits:
        edges.extend(_edges(key, key, "end"))
    for source in decisions:
        for target in decisions + exits:
            if source != target:
                edges.extend(_edges(source, target))
    assert overlong_path(nodes, edges) is None


@pytest.mark.parametrize("count", [50, 51])
def test_rejoining_branches_inside_a_cycle_share_only_compatible_checks(count: int) -> None:
    graph = _cyclic_chain(count)
    # Each pair of chain nodes now splits and rejoins. There are 2**23 paths
    # through the cycle, all the same length before the first repeat.
    for i in range(0, 46, 2):
        graph["nodes"][i + 2]["type"] = "condition"
        other = f"other{i}"
        graph["nodes"].append({"id": other, "type": "state"})
        graph["edges"].extend(_edges(f"n{i}", other, graph["nodes"][i + 4]["id"]))
    assert overlong_path(**graph) == (OverlongPath(51) if count == 51 else None)


@pytest.mark.parametrize("count", [50, 51])
def test_loop_item_cycle_uses_its_own_visit_limit(count: int) -> None:
    body = _cyclic_chain(count)
    body["nodes"][0]["type"] = body["nodes"][-1]["type"] = "state"
    for node in body["nodes"]:
        node.setdefault("data", {})["parent_id"] = "each"
    nodes = [
        {"id": "begin", "type": "start"},
        {"id": "each", "type": "loop", "title": "Orders", "data": {"items": "orders"}},
        {"id": "done", "type": "end"},
        *body["nodes"],
    ]
    edges = _edges("begin", "each", "done") + body["edges"]
    assert overlong_path(nodes, edges) == (OverlongPath(51, "Orders") if count == 51 else None)
    errors = _publish_errors({"nodes": nodes, "edges": edges})
    assert errors == ([OverlongPath(51, "Orders").message()] if count == 51 else [])


def test_very_long_branches_give_a_limit_error_without_recursive_validation() -> None:
    graph = _chain(1500)
    graph["nodes"][1].update(type="condition", data={"cases": [{"sourceHandle": "yes", "expression": "true"}]})
    graph["edges"][1]["sourceHandle"] = "yes"
    graph["edges"].append({"id": "short", "source": "n1", "target": "n1499", "sourceHandle": "else"})
    assert "1500 node visits" in _publish_errors(graph)[0]


def test_an_edge_leaving_end_or_a_second_edge_from_an_ordinary_node_is_not_a_path() -> None:
    graph = _chain(55)
    graph["nodes"][2]["type"] = "end"
    # The store returns the edge to n2 first. A preview takes request order.
    graph["edges"].insert(0, {"id": "z", "source": "n1", "target": "n3"})
    assert _publish_errors(graph) == []
    agent = _agent(workflow=graph, show_prompt_detail=True)
    assert "54 node visits" in next(agent._gen_inner("q", log_context=None))["error"]


@pytest.mark.parametrize("count", [50, 51])
def test_loop_items_get_their_own_path_count(count: int) -> None:
    graph = _chain(3)
    graph["nodes"][1].update(type="loop", title="Orders", data={"items": "orders", "concurrency": 2})
    body = [f"b{i}" for i in range(count)]
    graph["nodes"].extend({"id": key, "type": "state", "data": {"parent_id": "n1"}} for key in body)
    graph["edges"].extend(_edges(*body))
    errors = _publish_errors(graph)
    engine = _engine(graph)
    events = list(engine.execute({"orders": ["a", "b"]}, "q"))
    if count == 50:
        assert errors == []
        assert not [event for event in events if event.get("type") == "error"]
        assert [len(item["steps"]) for item in engine.execution_log[1]["items"]] == [50, 50]
        assert len(engine.execution_log) == 3
    else:
        assert len(errors) == 1 and "Orders" in errors[0] and "51" in errors[0] and "50 node visits" in errors[0]
        assert "50 node visits" in events[-1]["error"]
        assert engine.execution_log[1]["status"] == "failed"


def _loop_graph() -> dict:
    """A small graph with a decision and a node inside a Loop."""
    nodes = [
        {"id": "start", "type": "start"},
        {"id": "if", "type": "condition", "data": {"cases": [{"name": "a", "expression": "true"}]}},
        {"id": "loop", "type": "loop", "data": {"items": "rows", "max_items": 5}},
        {"id": "body", "type": "agent", "title": "Read", "data": {"parent_id": "loop", "prompt_template": "Hi"}},
        {"id": "end", "type": "end"},
    ]
    return {"nodes": nodes, "edges": _edges("start", "if", "loop", "end")}


@pytest.mark.parametrize(
    "change",
    [
        lambda g: g["nodes"][3].update(title="Renamed", description="d", position={"x": 1, "y": 2}),
        lambda g: g["nodes"][3]["data"].update(prompt_template="Other"),
        lambda g: g["nodes"][1]["data"].update(cases=[]),
        lambda g: g["nodes"][2]["data"].update(max_items=500, concurrency=9),
        lambda g: g["edges"][1].update(sourceHandle="else"),
        lambda g: (g["nodes"].reverse(), g["edges"].reverse()),
        lambda g: g["edges"][0].update(source_id=g["edges"][0].pop("source")),
    ],
    ids=["title and position", "prompt", "condition", "loop caps", "handle", "order", "stored edge keys"],
)
def test_what_the_path_check_does_not_read_is_no_change(change: Callable[[dict], object]) -> None:
    stored, edited = _loop_graph(), copy.deepcopy(_loop_graph())
    change(edited)
    assert same_path_inputs(stored["nodes"], stored["edges"], **edited)


@pytest.mark.parametrize(
    "change",
    [
        lambda g: g["nodes"][1].update(type="state"),
        lambda g: g["nodes"][3]["data"].pop("parent_id"),
        lambda g: g["nodes"][3].update(id="other"),
        lambda g: g["edges"][0].update(source="loop"),
        lambda g: g["edges"][0].update(target="end"),
        lambda g: g["edges"][0].update(id="z"),
        lambda g: g["nodes"].append({"id": "note", "type": "note"}),
        lambda g: g["edges"].pop(),
    ],
    ids=["type", "parent", "node id", "source", "target", "edge id", "added node", "removed edge"],
)
def test_what_the_path_check_reads_is_a_change(change: Callable[[dict], object]) -> None:
    stored, edited = _loop_graph(), copy.deepcopy(_loop_graph())
    change(edited)
    assert not same_path_inputs(stored["nodes"], stored["edges"], **edited)

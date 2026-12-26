import threading
import time
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest

from docsgpt.agents.workflows.node_agent import WorkflowNodeAgentFactory
from docsgpt.agents.workflows.schemas import (
    NodeType,
    Workflow,
    WorkflowEdge,
    WorkflowGraph,
    WorkflowNode,
)
from docsgpt.agents.workflows.workflow_engine import WorkflowEngine, _failed_item_line
from docsgpt.api.user.workflows.routes import validate_workflow_structure
from tests.agents.stand_ins import StandInNodeAgent, StandInRunAgent


class PromptAgent(StandInNodeAgent):
    """A node agent whose answer is ``reply(prompt)``; raising fails the node.

    Any other iterable plays its entries in turn: a text is one chunk, a dict is an event as is, an exception is raised.
    """

    def __init__(self, reply):
        self.reply = reply

    def gen(self, prompt):
        reply = self.reply(prompt)
        for part in [reply] if isinstance(reply, str) else reply:
            if isinstance(part, Exception):
                raise part
            yield part if isinstance(part, dict) else {"answer": part}


@pytest.fixture
def node_agent(monkeypatch):
    """Route every agent node to ``holder['reply']``; record what each node was created with."""
    holder: Dict[str, Any] = {"reply": lambda prompt: prompt.upper(), "created": []}

    def create(**kwargs):
        holder["created"].append(kwargs)
        return PromptAgent(holder["reply"])

    monkeypatch.setattr(WorkflowNodeAgentFactory, "create", staticmethod(create))
    monkeypatch.setattr("docsgpt.core.model_utils.get_api_key_for_provider", lambda _provider: None)
    return holder


def _node(node_id: str, node_type: NodeType, parent: Optional[str] = None, **config) -> WorkflowNode:
    if parent:
        config["parent_id"] = parent
    return WorkflowNode(
        id=node_id, workflow_id="wf", type=node_type, title=node_id, position={"x": 0, "y": 0}, config=config
    )


def _agent(node_id: str, parent: Optional[str] = None, **config) -> WorkflowNode:
    defaults = {"agent_type": "classic", "prompt_template": "{{ item.name }}", "stream_to_user": False}
    return _node(node_id, NodeType.AGENT, parent, **{**defaults, **config})


def _edge(source: str, target: str) -> WorkflowEdge:
    return WorkflowEdge(id=f"{source}-{target}", workflow_id="wf", source=source, target=target)


def _engine(loop_config: Dict[str, Any], body: List[WorkflowNode], body_edges=(), state=None) -> WorkflowEngine:
    nodes = [
        _node("start", NodeType.START),
        _node("each", NodeType.LOOP, **loop_config),
        _node("end", NodeType.END),
        *body,
    ]
    edges = [_edge("start", "each"), _edge("each", "end"), *body_edges]
    graph = WorkflowGraph(workflow=Workflow(name="Loop"), nodes=nodes, edges=edges)
    agent = StandInRunAgent(
        endpoint="stream",
        llm_name="openai",
        model_id="gpt-4o-mini",
        api_key="key",
        chat_history=[],
        decoded_token={"sub": "user-1"},
    )
    engine = WorkflowEngine(graph, agent)
    engine._initial = state or {}
    return engine


def _run(engine: WorkflowEngine) -> List[Dict[str, Any]]:
    return list(engine.execute(engine._initial, "q"))


ITEMS = [{"name": "a"}, {"name": "b"}, {"name": "c"}]


def test_three_items_give_three_results_in_input_order(node_agent):
    # Earlier items finish last, so completion order is the reverse of input order.
    delays = {"a": 0.15, "b": 0.08, "c": 0.0}

    def reply(prompt):
        time.sleep(delays[prompt])
        return prompt.upper()

    node_agent["reply"] = reply
    engine = _engine(
        {"items": "extracted.items", "concurrency": 3, "output_variable": "results"},
        [_agent("summarize", parent="each")],
        state={"extracted": {"items": ITEMS}},
    )

    events = _run(engine)

    assert engine.state["results"] == ["A", "B", "C"]
    assert engine.state["node_each_output"] == ["A", "B", "C"]
    assert "item" not in engine.state
    assert "node_summarize_output" not in engine.state
    assert not [e for e in events if e.get("type") == "error"]


def test_item_variable_and_body_writes_stay_out_of_parent_state(node_agent):
    engine = _engine(
        {"items": "names", "item_variable": "person", "output_variable": "results"},
        [_agent("greet", parent="each", prompt_template="{{ person }}", output_variable="greeting")],
        state={"names": ["ann", "bo"]},
    )

    _run(engine)

    assert engine.state["results"] == ["ANN", "BO"]
    assert "person" not in engine.state
    assert "greeting" not in engine.state


def test_collect_puts_the_error_in_the_failed_items_slot(node_agent):
    def reply(prompt):
        if prompt == "b":
            raise ValueError("bad item")
        return prompt.upper()

    node_agent["reply"] = reply
    engine = _engine(
        {"items": "items", "on_item_error": "collect", "output_variable": "results"},
        [_agent("summarize", parent="each")],
        state={"items": ITEMS},
    )

    events = _run(engine)

    assert engine.state["results"] == ["A", {"error": "bad item"}, "C"]
    assert not [e for e in events if e.get("type") == "error"]


def test_skip_leaves_failed_items_out(node_agent):
    def reply(prompt):
        if prompt == "a":
            raise ValueError("bad item")
        return prompt.upper()

    node_agent["reply"] = reply
    engine = _engine(
        {"items": "items", "on_item_error": "skip", "output_variable": "results"},
        [_agent("summarize", parent="each")],
        state={"items": ITEMS},
    )

    _run(engine)

    assert engine.state["results"] == ["B", "C"]


def test_fail_is_the_default_and_writes_nothing(node_agent):
    def reply(prompt):
        if prompt == "b":
            raise ValueError("bad item")
        return prompt.upper()

    node_agent["reply"] = reply
    engine = _engine(
        {"items": "items", "concurrency": 1, "output_variable": "results"},
        [_agent("summarize", parent="each")],
        state={"items": ITEMS},
    )

    events = _run(engine)

    assert "results" not in engine.state
    assert "node_each_output" not in engine.state
    errors = [e for e in events if e.get("type") == "error"]
    assert len(errors) == 1
    assert "item 2 of 3 failed: bad item" in errors[0]["error"]
    assert errors[0]["user_facing"] is True
    loop_log = next(log for log in engine.execution_log if log["node_id"] == "each")
    assert loop_log["status"] == "failed"
    # Sequential: the item after the failure never started.
    assert [item["status"] for item in loop_log["items"]] == ["completed", "failed", "pending"]
    assert all(e.get("node_id") != "end" for e in events if e.get("type") == "workflow_step")


def test_more_than_max_items_fails_before_running_any(node_agent):
    engine = _engine(
        {"items": "items", "max_items": 2, "output_variable": "results"},
        [_agent("summarize", parent="each")],
        state={"items": ITEMS},
    )

    events = _run(engine)

    assert node_agent["created"] == []
    assert "results" not in engine.state
    error = next(e for e in events if e.get("type") == "error")
    assert "got 3 items; it accepts at most 2" in error["error"]


def test_instance_cap_on_items_overrides_the_node(node_agent, monkeypatch):
    from docsgpt.core.settings import settings

    monkeypatch.setattr(settings, "WORKFLOW_LOOP_MAX_ITEMS", 2)
    engine = _engine({"items": "items", "max_items": 50}, [_agent("summarize", parent="each")], state={"items": ITEMS})

    events = _run(engine)

    assert node_agent["created"] == []
    assert any("accepts at most 2" in e.get("error", "") for e in events if e.get("type") == "error")


def test_items_that_are_not_a_list_fail_the_node(node_agent):
    engine = _engine({"items": "items"}, [_agent("summarize", parent="each")], state={"items": {"a": 1}})

    events = _run(engine)

    error = next(e for e in events if e.get("type") == "error")
    assert '"items" is dict, not a list' in error["error"]


def test_items_read_a_json_array_string_and_the_agent_prefix(node_agent):
    engine = _engine(
        {"items": "agent.raw", "item_variable": "word", "output_variable": "results"},
        [_agent("summarize", parent="each", prompt_template="{{ word }}")],
        state={"raw": '["x", "y"]'},
    )

    _run(engine)

    assert engine.state["results"] == ["X", "Y"]


def test_body_steps_carry_the_loop_and_item_and_never_stream(node_agent):
    engine = _engine(
        {"items": "items", "concurrency": 2},
        [_agent("summarize", parent="each", stream_to_user=True)],
        state={"items": ITEMS},
    )

    events = _run(engine)

    assert not [e for e in events if "answer" in e]
    body_steps = [e for e in events if e.get("type") == "workflow_step" and e["node_id"] == "summarize"]
    assert len(body_steps) == 6
    assert {e["parent_node_id"] for e in body_steps} == {"each"}
    assert sorted({e["item_index"] for e in body_steps}) == [0, 1, 2]
    assert {e["item_count"] for e in body_steps} == {3}
    top_steps = [e for e in events if e.get("type") == "workflow_step" and e["node_id"] != "summarize"]
    assert all("parent_node_id" not in e for e in top_steps)
    item_events = [e for e in events if e.get("type") == "workflow_loop_item"]
    assert sorted((e["item_index"], e["status"]) for e in item_events) == [
        (0, "completed"), (0, "running"), (1, "completed"), (1, "running"), (2, "completed"), (2, "running"),
    ]


def test_concurrency_is_bounded_by_the_instance_cap(node_agent, monkeypatch):
    from docsgpt.core.settings import settings

    monkeypatch.setattr(settings, "WORKFLOW_LOOP_MAX_CONCURRENCY", 2)
    lock = threading.Lock()
    running = {"now": 0, "peak": 0}

    def reply(prompt):
        with lock:
            running["now"] += 1
            running["peak"] = max(running["peak"], running["now"])
        time.sleep(0.05)
        with lock:
            running["now"] -= 1
        return prompt

    node_agent["reply"] = reply
    engine = _engine(
        {"items": "items", "concurrency": 10},
        [_agent("summarize", parent="each")],
        state={"items": [{"name": str(i)} for i in range(6)]},
    )

    _run(engine)

    assert running["peak"] == 2


def test_execution_log_nests_item_steps_under_the_loop(node_agent):
    engine = _engine({"items": "items"}, [_agent("summarize", parent="each")], state={"items": ITEMS[:2]})

    _run(engine)

    assert [log["node_id"] for log in engine.execution_log] == ["start", "each", "end"]
    summary = {log.node_id: log for log in engine.get_execution_summary()}
    items = summary["each"].items
    assert [item.item_index for item in items] == [0, 1]
    assert all(item.status.value == "completed" for item in items)
    assert [step.node_id for step in items[0].steps] == ["summarize"]
    assert items[0].steps[0].state_delta["node_summarize_output"] == "A"
    # The run record serializes the nested logs.
    dumped = summary["each"].model_dump(mode="json")
    assert dumped["items"][1]["steps"][0]["node_id"] == "summarize"


def test_sub_graph_body_runs_its_nodes_in_order(node_agent):
    body = [
        _node(
            "label",
            NodeType.STATE,
            parent="each",
            operations=[{"expression": "item.name + '!'", "target_variable": "label"}],
        ),
        _agent("shout", parent="each", prompt_template="{{ label }}"),
        _node("note", NodeType.NOTE, parent="each"),
    ]
    engine = _engine(
        {"items": "items", "output_variable": "results"},
        body,
        body_edges=[_edge("label", "shout")],
        state={"items": ITEMS[:2]},
    )

    _run(engine)

    assert engine.state["results"] == ["A!", "B!"]
    assert "label" not in engine.state


def test_result_variable_picks_the_item_result(node_agent):
    body = [
        _agent("shout", parent="each"),
        _node(
            "score",
            NodeType.STATE,
            parent="each",
            operations=[{"expression": "size(item.name)", "target_variable": "score"}],
        ),
    ]
    engine = _engine(
        {"items": "items", "output_variable": "results", "result_variable": "score"},
        body,
        body_edges=[_edge("shout", "score")],
        state={"items": [{"name": "ab"}, {"name": "c"}]},
    )

    _run(engine)

    assert engine.state["results"] == [2, 1]


def test_condition_in_the_body_ends_the_item_on_a_branch(node_agent):
    body = [
        _node(
            "check",
            NodeType.CONDITION,
            parent="each",
            cases=[{"expression": "item.name == 'b'", "sourceHandle": "is_b"}],
        ),
        _agent("shout", parent="each"),
        _agent("whisper", parent="each", prompt_template="quiet {{ item.name }}"),
    ]
    edges = [
        WorkflowEdge(id="e1", workflow_id="wf", source="check", target="shout", sourceHandle="is_b"),
        WorkflowEdge(id="e2", workflow_id="wf", source="check", target="whisper", sourceHandle="else"),
    ]
    node_agent["reply"] = lambda prompt: prompt
    engine = _engine(
        {"items": "items", "output_variable": "results"},
        body,
        body_edges=edges,
        state={"items": ITEMS},
    )

    _run(engine)

    assert engine.state["results"] == ["quiet a", "b", "quiet c"]


def test_a_condition_case_error_does_not_become_the_item_result(node_agent):
    """A condition that ends the item keeps the last agent's output as the result, even when a case failed."""
    body = [
        _agent("shout", parent="each"),
        _node(
            "check",
            NodeType.CONDITION,
            parent="each",
            cases=[{"name": "Has tier", "expression": "item.tier == 'gold'", "sourceHandle": "gold"}],
        ),
    ]
    edges = [_edge("shout", "check")]
    engine = _engine(
        {"items": "items", "output_variable": "results"},
        body,
        body_edges=edges,
        state={"items": [{"name": "a"}, {"name": "b"}]},
    )

    _run(engine)

    assert engine.state["results"] == ["A", "B"]


def test_empty_list_gives_empty_results(node_agent):
    engine = _engine(
        {"items": "items", "output_variable": "results"}, [_agent("summarize", parent="each")], state={"items": []}
    )

    _run(engine)

    assert engine.state["results"] == []


def test_reserved_item_variable_fails_the_node(node_agent):
    engine = _engine(
        {"items": "items", "item_variable": "query"}, [_agent("summarize", parent="each")], state={"items": ITEMS}
    )

    events = _run(engine)

    assert any('cannot use "query"' in e.get("error", "") for e in events if e.get("type") == "error")


def test_a_body_node_reached_from_outside_its_loop_fails(node_agent):
    engine = _engine({"items": "items"}, [_agent("summarize", parent="each")], state={"items": ITEMS})
    engine.graph.edges = [_edge("start", "summarize")]

    events = _run(engine)

    assert node_agent["created"] == []
    assert any("across a loop's boundary" in e.get("error", "") for e in events if e.get("type") == "error")


def _never_ending_body() -> Dict[str, Any]:
    """A body whose last two nodes route back to each other, so no item ever finishes."""
    return {
        "body": [_agent(name, parent="each") for name in ("first", "again", "back")],
        "body_edges": [_edge("first", "again"), _edge("again", "back"), _edge("back", "again")],
    }


def test_an_item_that_hits_the_step_limit_fails_the_loop(node_agent):
    engine = _engine(
        {"items": "items", "concurrency": 1, "output_variable": "results"},
        state={"items": ITEMS},
        **_never_ending_body(),
    )

    events = _run(engine)

    errors = [e for e in events if e.get("type") == "error"]
    assert len(errors) == 1
    assert "item 1 of 3 failed" in errors[0]["error"]
    assert f"stopped after {engine.MAX_EXECUTION_STEPS} node visits" in errors[0]["error"]
    assert errors[0]["user_facing"] is True
    assert "results" not in engine.state
    loop_log = next(log for log in engine.execution_log if log["node_id"] == "each")
    assert loop_log["status"] == "failed"
    assert [item["status"] for item in loop_log["items"]] == ["failed", "pending", "pending"]


def test_collect_records_an_item_that_hits_the_step_limit_as_failed(node_agent):
    engine = _engine(
        {"items": "items", "on_item_error": "collect", "output_variable": "results"},
        state={"items": ITEMS[:2]},
        **_never_ending_body(),
    )

    events = _run(engine)

    assert len(engine.state["results"]) == 2
    assert all(set(result) == {"error"} for result in engine.state["results"])
    assert all("stopped after 50 node visits" in result["error"] for result in engine.state["results"])
    # Each item's cut-off belongs to the item, so no run-level error is raised for it.
    assert not [e for e in events if e.get("type") == "error"]
    assert engine.step_limit_reached is False


def test_failed_items_stop_running_items_at_their_next_node(node_agent):
    first_started = threading.Event()

    def reply(prompt):
        if prompt == "a":
            first_started.set()
            return "A"
        if prompt == "b":
            first_started.wait(1)
            raise ValueError("bad item")
        if prompt == "second a":
            time.sleep(0.2)
        return prompt

    node_agent["reply"] = reply
    body = [_agent("one", parent="each"), _agent("two", parent="each", prompt_template="second {{ item.name }}")]
    engine = _engine(
        {"items": "items", "concurrency": 2},
        body,
        body_edges=[_edge("one", "two")],
        state={"items": ITEMS[:2]},
    )

    _run(engine)

    loop_log = next(log for log in engine.execution_log if log["node_id"] == "each")
    assert loop_log["status"] == "failed"
    assert loop_log["items"][1]["error"] == "bad item"


def test_a_template_mutating_nested_state_stays_inside_its_item(node_agent):
    engine = _engine(
        {"items": "items", "concurrency": 1, "output_variable": "results"},
        [
            _agent(
                "touch",
                parent="each",
                prompt_template=(
                    "{% set _ = seen.append(item.name) %}{% set _ = item.update({'name': 'x'}) %}{{ seen | length }}"
                ),
            )
        ],
        state={"items": ITEMS[:2], "seen": []},
    )

    _run(engine)

    assert engine.state["results"] == ["1", "1"]
    assert engine.state["seen"] == []
    assert engine.state["items"] == [{"name": "a"}, {"name": "b"}]


def test_fail_names_the_item_that_failed_not_one_it_stopped(node_agent):
    failed = threading.Event()

    def reply(prompt):
        if prompt == "c":
            failed.set()
            raise ValueError("bad item")
        if prompt in ("a", "b"):
            # Finish the first node only after the failure has stopped the loop.
            failed.wait(1)
            time.sleep(0.2)
        return prompt

    node_agent["reply"] = reply
    body = [_agent("one", parent="each"), _agent("two", parent="each", prompt_template="again")]
    engine = _engine(
        {"items": "items", "concurrency": 3},
        body,
        body_edges=[_edge("one", "two")],
        state={"items": ITEMS},
    )

    events = _run(engine)

    error = next(e for e in events if e.get("type") == "error")
    assert "item 3 of 3 failed: bad item" in error["error"]
    loop_log = next(log for log in engine.execution_log if log["node_id"] == "each")
    assert loop_log["items"][0]["error"] == "Stopped because another item failed."


def test_a_failure_stops_new_items_before_the_relay_reaches_it(node_agent):
    """An item failing while the relay hands out a success's slot starts nothing new."""
    first_seen = threading.Event()
    prompts = []

    def reply(prompt):
        prompts.append(prompt)
        if prompt == "b":
            # Fail while the consumer is holding the relay on item 0's event.
            first_seen.wait(1)
            raise ValueError("bad item")
        return prompt

    node_agent["reply"] = reply
    engine = _engine(
        {"items": "items", "concurrency": 2},
        [_agent("summarize", parent="each")],
        state={"items": ITEMS},
    )

    for event in engine.execute(engine._initial, "q"):
        if event.get("type") == "workflow_loop_item" and event["item_index"] == 0 and event["status"] == "completed":
            first_seen.set()
            time.sleep(0.3)

    loop_log = next(log for log in engine.execution_log if log["node_id"] == "each")
    assert loop_log["items"][2]["status"] == "pending"
    assert "c" not in prompts


def test_each_item_reads_its_own_retrieved_documents(node_agent, monkeypatch):
    """Concurrent items with sources never format a prompt with another item's documents."""
    from docsgpt.retriever.retriever_creator import RetrieverCreator

    both_searched = threading.Barrier(2, timeout=2)
    counter = {"n": 0}
    lock = threading.Lock()

    class Retriever:
        def search(self, _query):
            with lock:
                counter["n"] += 1
                text = f"doc{counter['n']}"
            both_searched.wait()
            return [{"text": text}]

    monkeypatch.setattr(RetrieverCreator, "create_retriever", staticmethod(lambda *a, **k: Retriever()))
    monkeypatch.setattr(WorkflowEngine, "_authorized_node_sources", lambda self, sources: list(sources))
    monkeypatch.setattr(WorkflowEngine, "_node_rerankers", staticmethod(lambda sources: {}))
    seen = []
    node_agent["reply"] = lambda prompt: seen.append(prompt) or prompt
    engine = _engine(
        {"items": "items", "concurrency": 2, "output_variable": "results"},
        [_agent("read", parent="each", sources=["s1"], prompt_template="{{ item.name }}:{{ source.content }}")],
        state={"items": ITEMS[:2]},
    )
    engine.agent.retrieved_docs = []

    _run(engine)

    assert sorted(doc.split(":")[1] for doc in seen) == ["doc1", "doc2"]
    # After the loop, templates read every item's documents in item order.
    assert sorted(d["text"] for d in engine.agent.retrieved_docs) == ["doc1", "doc2"]


def test_an_explicit_null_limit_means_the_default(node_agent):
    """A loop saved with ``concurrency: null`` runs with the default."""
    engine = _engine(
        {"items": "items", "concurrency": None, "max_items": None, "output_variable": "results"},
        [_agent("summarize", parent="each")],
        state={"items": ITEMS},
    )

    _run(engine)

    assert engine.state["results"] == ["A", "B", "C"]


def test_closing_the_stream_mid_loop_waits_for_running_items(node_agent):
    """A closed stream returns only after the running items stopped, before the session closes."""
    started = threading.Event()
    finished = []

    def reply(prompt):
        started.set()
        time.sleep(0.2)
        finished.append(prompt)
        return prompt

    node_agent["reply"] = reply
    body = [_agent("one", parent="each"), _agent("two", parent="each", prompt_template="again")]
    engine = _engine(
        {"items": "items", "concurrency": 2},
        body,
        body_edges=[_edge("one", "two")],
        state={"items": ITEMS},
    )
    stream = engine.execute(engine._initial, "q")
    for event in stream:
        if event.get("type") == "workflow_loop_item":
            break
    started.wait(1)

    stream.close()

    # Both running items finished their first node and stopped before the
    # second; the third item never started.
    assert sorted(finished) == ["a", "b"]


def test_progress_skips_steps_inside_a_loop():
    from docsgpt.agents.workflow_agent import WorkflowAgent

    agent = WorkflowAgent.__new__(WorkflowAgent)
    agent._run_persisted = True
    agent.workflow_id = "wf"
    agent._engine = SimpleNamespace(graph=SimpleNamespace(linear_step_count=lambda: 3), workflow_run_id="run")
    recorded = []
    agent._record_progress = lambda user, progress: recorded.append(progress["current"]["node_id"])
    events = [
        {"type": "workflow_step", "node_id": "each", "node_type": "loop", "status": "running"},
        {
            "type": "workflow_step",
            "node_id": "summarize",
            "node_type": "agent",
            "status": "running",
            "parent_node_id": "each",
            "item_index": 0,
        },
    ]

    list(agent._with_progress(iter(events), "user-1"))

    assert recorded == ["each"]


# --- streaming from a loop that runs one item at a time --------------------


def _streaming_loop(items=None, body=None, body_edges=(), **loop_config) -> WorkflowEngine:
    """An engine whose loop runs one item at a time around a step that streams, unless told otherwise."""
    return _engine(
        {"items": "items", "concurrency": 1, "output_variable": "results", **loop_config},
        body or [_agent("summarize", parent="each", stream_to_user=True)],
        body_edges=body_edges,
        state={"items": ITEMS if items is None else items},
    )


def _answers(events) -> List[str]:
    return [e["answer"] for e in events if "answer" in e]


def test_sequential_loop_streams_items_in_order(node_agent):
    node_agent["reply"] = lambda prompt: [f"{prompt} is", " low risk."]

    events = _run(_streaming_loop(ITEMS[:2]))

    assert _answers(events) == ["a is", " low risk.", "\n\n", "b is", " low risk."]


def test_sequential_loop_text_arrives_before_the_item_ends(node_agent):
    """Each chunk reaches the chat while the model is still writing, not when the item ends."""
    read = threading.Event()
    in_time = []

    def reply(prompt):
        yield "one"
        in_time.append(read.wait(2))
        yield "two"

    node_agent["reply"] = reply
    engine = _streaming_loop(ITEMS[:1])
    events = []
    for event in engine.execute(engine._initial, "q"):
        events.append(event)
        if event.get("answer") == "one":
            read.set()

    assert in_time == [True]
    assert _answers(events) == ["one", "two"]
    done = next(i for i, e in enumerate(events) if e.get("status") == "completed" and e.get("item_index") == 0)
    assert max(i for i, e in enumerate(events) if "answer" in e) < done


def test_one_item_list_at_concurrency_four_does_not_stream(node_agent):
    assert _answers(_run(_streaming_loop(ITEMS[:1], concurrency=4))) == []


@pytest.mark.parametrize("concurrency", [4, None])
def test_an_instance_capped_at_one_does_not_make_a_loop_stream(node_agent, monkeypatch, concurrency):
    from docsgpt.core.settings import settings

    monkeypatch.setattr(settings, "WORKFLOW_LOOP_MAX_CONCURRENCY", 1)

    assert _answers(_run(_streaming_loop(concurrency=concurrency))) == []


def test_sequential_loop_step_with_switch_off_does_not_stream(node_agent):
    body = [_agent("summarize", parent="each", stream_to_user=False)]

    events = _run(_streaming_loop(body=body))

    assert _answers(events) == []


def test_one_break_between_the_steps_of_an_item_and_between_items(node_agent):
    body = [
        _agent("one", parent="each", stream_to_user=True),
        _agent("quiet", parent="each", prompt_template="quiet"),
        # A step with nothing to say leaves no gap behind.
        _agent("empty", parent="each", stream_to_user=True, prompt_template="empty"),
        _agent("two", parent="each", stream_to_user=True, prompt_template="more {{ item.name }}"),
    ]
    node_agent["reply"] = lambda prompt: "" if prompt == "empty" else prompt
    edges = [_edge("one", "quiet"), _edge("quiet", "empty"), _edge("empty", "two")]

    events = _run(_streaming_loop(ITEMS[:2], body=body, body_edges=edges))

    assert "".join(_answers(events)) == "a\n\nmore a\n\nb\n\nmore b"


def test_an_item_that_says_nothing_adds_no_break(node_agent):
    node_agent["reply"] = lambda prompt: "" if prompt in ("a", "b") else prompt

    events = _run(_streaming_loop([{"name": name} for name in "abcad"]))

    assert "".join(_answers(events)) == "c\n\nd"


def test_text_before_and_after_the_loop_is_set_apart_from_its_items(node_agent):
    node_agent["reply"] = lambda prompt: [prompt, "."]
    engine = _streaming_loop(ITEMS[:2])
    for node_id in ("intro", "outro"):
        node = _agent(node_id, stream_to_user=True, prompt_template=node_id)
        engine.graph.nodes.append(node)
    engine.graph = WorkflowGraph(
        workflow=engine.graph.workflow,
        nodes=engine.graph.nodes,
        edges=[_edge("start", "intro"), _edge("intro", "each"), _edge("each", "outro"), _edge("outro", "end")],
    )

    events = _run(engine)

    assert "".join(_answers(events)) == "intro.\n\na.\n\nb.\n\noutro."


def test_end_template_is_appended_once_after_streamed_items(node_agent):
    engine = _streaming_loop(ITEMS[:2])
    engine.graph.get_node_by_id("end").config["output_template"] = "{{ results | join(', ') }}"

    events = _run(engine)

    assert _answers(events) == ["A", "\n\n", "B", "\n\n", "A, B"]


def test_a_loop_in_a_sequential_loop_is_refused_and_streams_nothing(node_agent):
    """Loops can't be nested, so a step only ever has one loop whose setting counts."""
    body = [
        _node("inner", NodeType.LOOP, parent="each", items="items", concurrency=1),
        _agent("summarize", parent="inner", stream_to_user=True),
    ]

    events = _run(_streaming_loop(body=body))

    assert _answers(events) == []
    assert any("loops cannot be nested" in e.get("error", "") for e in events if e.get("type") == "error")


def test_held_structured_reply_in_sequential_loop_arrives_whole(node_agent):
    """A reply that may be retried as invalid output is held, and shown only once it validates."""
    replies = {"a": [["oops"], ['{"ok"', ": true}"]], "b": [['{"ok"', ": false}"]]}
    seen = []

    def reply(prompt):
        name = prompt[0]
        seen.append(name)
        return [{"answer": part, "structured": True} for part in replies[name].pop(0)]

    node_agent["reply"] = reply
    body = [
        _agent(
            "summarize",
            parent="each",
            stream_to_user=True,
            json_schema={"type": "object"},
            retry={"max_attempts": 2, "backoff_seconds": [0]},
        )
    ]
    engine = _streaming_loop(ITEMS[:2], body=body)

    events = _run(engine)

    assert seen == ["a", "a", "b"]
    assert "".join(_answers(events)) == '{"ok": true}\n\n{"ok": false}'
    assert engine.state["results"] == [{"ok": True}, {"ok": False}]


def test_failure_after_first_chunk_fail_keeps_text_and_does_not_retry(node_agent):
    prompts = []

    def reply(prompt):
        prompts.append(prompt)
        return ["b is", TimeoutError("timed out")] if prompt == "b" else prompt

    node_agent["reply"] = reply
    body = [_agent("summarize", parent="each", stream_to_user=True, retry={"max_attempts": 3})]

    events = _run(_streaming_loop(body=body))

    # One attempt, and the item after the failure never starts.
    assert prompts == ["a", "b"]
    assert _answers(events) == ["a", "\n\n", "b is"]
    errors = [e for e in events if e.get("type") == "error"]
    assert len(errors) == 1
    assert "item 2 of 3 failed: The request timed out. Please try again." in errors[0]["error"]


@pytest.mark.parametrize("empty", [[""], [" ", "\n"], ["", TimeoutError("timed out")]])
def test_an_item_whose_attempt_showed_no_text_is_retried(node_agent, empty):
    attempts = []

    def reply(prompt):
        attempts.append(prompt)
        return empty if attempts.count("b") == 1 and prompt == "b" else prompt

    node_agent["reply"] = reply
    retry = {"max_attempts": 2, "backoff_seconds": [0]}
    body = [_agent("summarize", parent="each", stream_to_user=True, retry=retry)]
    engine = _streaming_loop(body=body)

    events = _run(engine)

    assert attempts == ["a", "b", "b", "c"]
    assert _answers(events) == ["a", "\n\n", "b", "\n\n", "c"]
    assert engine.state["results"] == ["a", "b", "c"]


@pytest.mark.parametrize(
    "on_item_error, results", [("skip", ["A", "C"]), ("collect", ["A", {"error": "bad item"}, "C"])]
)
def test_failure_after_first_chunk_writes_the_line_and_goes_on(node_agent, on_item_error, results):
    prompts = []

    def reply(prompt):
        prompts.append(prompt)
        return ["b is", " medium", ValueError("bad item")] if prompt == "b" else prompt.upper()

    node_agent["reply"] = reply
    body = [_agent("summarize", parent="each", stream_to_user=True, retry={"max_attempts": 3})]
    engine = _streaming_loop(body=body, on_item_error=on_item_error)

    events = _run(engine)

    # One attempt: text on the screen can't be taken back.
    assert prompts == ["a", "b", "c"]
    line = "*Item 2 of 3 failed: bad item*"
    assert _answers(events) == ["A", "\n\n", "b is", " medium", "\n\n", line, "\n\n", "C"]
    # The line is there by the time the item is reported failed.
    ends = [e for e in events if e.get("type") == "workflow_loop_item" and e["status"] == "failed"]
    assert [e["item_index"] for e in ends] == [1]
    assert _answers(events[: events.index(ends[0])])[-1] == line
    assert engine.state["results"] == results
    assert not [e for e in events if e.get("type") == "error"]


@pytest.mark.parametrize("on_item_error", ["skip", "collect"])
def test_an_item_that_fails_before_any_text_writes_no_line(node_agent, on_item_error):
    node_agent["reply"] = lambda prompt: ["", ValueError("bad item")] if prompt in ("a", "c") else prompt

    events = _run(_streaming_loop(on_item_error=on_item_error))

    assert "".join(_answers(events)) == "b"


def test_only_the_last_attempt_of_a_held_reply_is_shown_and_marked(node_agent):
    """An attempt that can still be retried stays hidden; the last one is shown as it is written."""
    node_agent["reply"] = lambda prompt: "{}" if prompt.startswith("b") else "oops"
    body = [
        _agent(
            "summarize",
            parent="each",
            stream_to_user=True,
            json_schema={"type": "object"},
            retry={"max_attempts": 2, "backoff_seconds": [0]},
        ),
    ]

    events = _run(_streaming_loop(ITEMS[:2], body=body, on_item_error="skip"))

    assert "".join(_answers(events)) == (
        "oops\n\n*Item 1 of 2 failed: Structured output was expected but response was not valid JSON*\n\n{}"
    )


def test_a_later_step_failing_marks_the_item_whose_text_is_shown(node_agent):
    node_agent["reply"] = lambda prompt: [ValueError("bad item")] if prompt == "check a" else prompt
    body = [
        _agent("one", parent="each", stream_to_user=True),
        _agent("check", parent="each", prompt_template="check {{ item.name }}"),
    ]

    events = _run(
        _streaming_loop(ITEMS[:2], body=body, body_edges=[_edge("one", "check")], on_item_error="skip")
    )

    assert "".join(_answers(events)) == "a\n\n*Item 1 of 2 failed: bad item*\n\nb"


def test_a_failed_item_of_a_parallel_loop_writes_no_line(node_agent):
    node_agent["reply"] = lambda prompt: ["b is", ValueError("bad item")] if prompt == "b" else prompt

    assert _answers(_run(_streaming_loop(concurrency=2, on_item_error="skip"))) == []


def test_the_line_and_the_breaks_are_plain_text_beside_a_structured_reply(node_agent):
    """The engine writes them, not the model, so neither carries the schema."""
    marks = {"structured": True, "schema": {"type": "object"}}
    node_agent["reply"] = lambda prompt: (
        [{"answer": '{"a":', **marks}, ValueError("bad item")] if prompt == "a" else [{"answer": "{}", **marks}]
    )

    events = _run(_streaming_loop(ITEMS[:2], on_item_error="skip"))

    assert [e for e in events if "answer" in e] == [
        {"answer": '{"a":', **marks},
        {"answer": "\n\n"},
        {"answer": "*Item 1 of 2 failed: bad item*"},
        {"answer": "\n\n"},
        {"answer": "{}", **marks},
    ]


SCHEMA = {"type": "object"}
_LINE = "*Item {} of {} failed: bad item*"


@pytest.mark.parametrize(
    "replies, setup, shown, is_document",
    [
        pytest.param([["{", "}"]], {}, "{}", True, id="one item"),
        pytest.param([["{}"]], {"in_loop": False}, "{}", True, id="outside a loop"),
        pytest.param([["{}"], [None]], {}, "{}", True, id="a failure without text"),
        pytest.param([["{}"], ["{}"]], {}, "{}\n\n{}", False, id="two items"),
        pytest.param([['{"a":', None]], {}, '{"a":\n\n' + _LINE.format(1, 1), False, id="cut"),
        pytest.param([["{}"], ["{", None]], {}, "{}\n\n{\n\n" + _LINE.format(2, 2), False, id="last item cut"),
        pytest.param([["{", None], ["{}"]], {}, "{\n\n" + _LINE.format(1, 2) + "\n\n{}", False, id="first item cut"),
        pytest.param([["{}"]], {"template": "Done"}, "{}\n\nDone", False, id="End template"),
        pytest.param(
            [["{}"]], {"in_loop": False, "template": "Done"}, "{}\n\nDone", False, id="End template outside a loop"
        ),
        pytest.param([["{", None]], {"prior": "Before. "}, "{\n\n" + _LINE.format(1, 1), False, id="cut after a pause"),
    ],
)
@pytest.mark.parametrize("on_item_error", ["skip", "collect"])
def test_only_one_whole_json_reply_is_sent_as_structured(
    node_agent, flask_app, replies, setup, shown, is_document, on_item_error
):
    """What the stream, the non-streaming response, /v1 and the saved turn say, for one step in and out of a loop."""
    import json

    from docsgpt.api.answer.routes.base import BaseAnswerResource
    from docsgpt.api.v1.translator import translate_stream_event

    left = [list(reply) for reply in replies]
    node_agent["reply"] = lambda prompt: [
        ValueError("bad item") if part is None else {"answer": part, "structured": True, "schema": SCHEMA}
        for part in left.pop(0)
    ]
    in_loop, prior = setup.get("in_loop", True), setup.get("prior")
    step = _agent("summarize", parent="each" if in_loop else None, stream_to_user=True, prompt_template="go")
    engine = _streaming_loop(ITEMS[:len(replies)], body=[step], on_item_error=on_item_error)
    if not in_loop:
        engine.graph.edges = [_edge("start", "summarize"), _edge("summarize", "end")]
    engine.graph.get_node_by_id("end").config["output_template"] = setup.get("template", "")
    agent = MagicMock()
    agent.gen.return_value = agent.gen_continuation.return_value = engine.execute(engine._initial, "q")
    continuation = {
        "messages": [], "tools_dict": {}, "pending_tool_calls": [], "tool_actions": [],
        "reserved_message_id": "msg1", "prior_turn": {"response": prior},
    } if prior else None
    with flask_app.app_context():
        resource = BaseAnswerResource()
        with patch.object(resource, "_persist_turn_log") as saved:
            stream = list(
                resource.complete_stream(
                    question="q", agent=agent, conversation_id=None, user_api_key=None,
                    decoded_token={"sub": "user-1"}, should_persist=False, _continuation=continuation,
                )
            )
        whole = resource.process_response_stream(iter(stream))
    events = [json.loads(line[len("data: "):]) for chunk in stream for line in chunk.splitlines() if "data: {" in line]
    v1 = [json.loads(chunk[len("data: "):]) for e in events for chunk in translate_stream_event(e, "id", "m")
          if chunk.startswith("data: {")]

    # A client appends the text of every event, whichever type it has.
    assert "".join(e["answer"] for e in events if "answer" in e) == whole["answer"] == shown
    assert "".join(c["choices"][0]["delta"].get("content", "") for c in v1 if c.get("choices")) == shown
    assert saved.call_args.kwargs["response"] == (prior or "") + shown
    assert [e for e in events if e["type"] == "structured_answer"] == (
        [{"type": "structured_answer", "answer": shown, "structured": True, "schema": SCHEMA}] if is_document else []
    )
    assert whole.get("extra") == ({"structured": True, "schema": SCHEMA} if is_document else None)
    assert bool(saved.call_args.kwargs["extra"]) is is_document


@pytest.mark.parametrize(
    "reason, shown",
    [
        ("The request timed out. Please try again.", "The request timed out. Please try again."),
        ("line one\n\n# two\r\n  three", "line one # two three"),
        ("a* **b** _c_ `d` ~~e~~", r"a\* \*\*b\*\* \_c\_ \`d\` \~\~e\~\~"),
        ("![x](https://e.co/p.png) <img src=x>", r"!\[x](https\://e.co/p.png) \<img src=x>"),
        (r"end\\", r"end\\\\"),
        ("$$x$$", r"\$\$x\$\$"),
        (" \n ", "An error occurred."),
    ],
)
def test_the_reason_in_the_line_stays_plain_text(reason, shown):
    assert _failed_item_line(1, 3, reason) == f"*Item 2 of 3 failed: {shown}*"


def test_a_long_reason_is_cut_before_it_is_escaped():
    line = _failed_item_line(0, 1, "*" * 1000)

    assert line == "*Item 1 of 1 failed: " + r"\*" * 299 + "…*"


@pytest.mark.parametrize("on_item_error", ["skip", "fail"])
def test_saved_answer_equals_what_streamed(node_agent, flask_app, on_item_error):
    import json

    from docsgpt.api.answer.routes.base import BaseAnswerResource

    node_agent["reply"] = lambda prompt: ["b is", ValueError("bad item")] if prompt == "b" else [prompt, "."]
    engine = _streaming_loop(on_item_error=on_item_error)
    agent = MagicMock()
    agent.gen.return_value = engine.execute(engine._initial, "q")
    with flask_app.app_context():
        resource = BaseAnswerResource()
        with patch.object(resource, "_persist_turn_log") as saved:
            stream = list(
                resource.complete_stream(
                    question="q",
                    agent=agent,
                    conversation_id=None,
                    user_api_key=None,
                    decoded_token={"sub": "user-1"},
                    should_persist=False,
                )
            )
    events = [json.loads(line[len("data: "):]) for chunk in stream for line in chunk.splitlines() if "data: {" in line]
    streamed = "".join(e["answer"] for e in events if e["type"] == "answer")

    assert streamed.startswith("a.\n\nb is")
    assert ("*Item 2 of 3 failed: bad item*" in streamed) is (on_item_error == "skip")
    assert saved.call_args.kwargs["response"] == streamed
    assert any(e["type"] == "error" for e in events) is (on_item_error == "fail")


@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize("in_loop", [False, True])
def test_a_structured_reply_after_other_text_reaches_the_chat_once(node_agent, flask_app, in_loop, held):
    """The same step, inside a sequential loop and outside one: a client appends all the text it is sent."""
    import json

    from docsgpt.api.answer.routes.base import BaseAnswerResource

    schema = {"type": "object"}
    node_agent["reply"] = lambda prompt: "Intro" if prompt == "intro" else [
        {"answer": part, "structured": True, "schema": schema} for part in ("{", "}")
    ]
    intro = _agent("intro", prompt_template="intro", stream_to_user=True)
    step = _agent(
        "summarize", parent="each" if in_loop else None, stream_to_user=True, json_schema=schema,
        prompt_template="summarize", **({"retry": {"max_attempts": 2, "backoff_seconds": [0]}} if held else {}),
    )
    engine = _streaming_loop(ITEMS[:1], body=[intro, step])
    if in_loop:
        engine.graph.edges = [_edge("start", "intro"), _edge("intro", "each"), _edge("each", "end")]
    else:
        engine.graph.edges = [_edge("start", "intro"), _edge("intro", "summarize"), _edge("summarize", "end")]
    agent = MagicMock()
    agent.gen.return_value = engine.execute(engine._initial, "q")
    with flask_app.app_context():
        stream = list(
            BaseAnswerResource().complete_stream(
                question="q",
                agent=agent,
                conversation_id=None,
                user_api_key=None,
                decoded_token={"sub": "user-1"},
                should_persist=False,
            )
        )
    events = [json.loads(line[len("data: "):]) for chunk in stream for line in chunk.splitlines() if "data: {" in line]

    assert "".join(e["answer"] for e in events if "answer" in e) == "Intro\n\n{}"
    assert engine.state["results" if in_loop else "node_summarize_output"] == ([{}] if in_loop else {})


# --- save-time validation ---------------------------------------------------


def _graph(loop_data=None, body=None, extra_edges=()):
    loop = {"id": "each", "type": "loop", "title": "Each", "data": {"items": "extracted.items", **(loop_data or {})}}
    nodes = [
        {"id": "start", "type": "start", "data": {}},
        {"id": "first", "type": "agent", "title": "First", "data": {}},
        loop,
        {"id": "end", "type": "end", "data": {}},
        *(
            body
            if body is not None
            else [{"id": "summarize", "type": "agent", "title": "Summarize", "data": {"parent_id": "each"}}]
        ),
    ]
    edges = [
        {"id": "e1", "source": "start", "target": "first"},
        {"id": "e2", "source": "first", "target": "each"},
        {"id": "e3", "source": "each", "target": "end"},
        *extra_edges,
    ]
    return nodes, edges


def test_validation_accepts_a_loop_with_a_body():
    assert validate_workflow_structure(*_graph()) == []


def test_validation_accepts_a_condition_in_the_body_without_an_end():
    body = [
        {
            "id": "check",
            "type": "condition",
            "title": "Check",
            "data": {"parent_id": "each", "cases": [{"expression": "item.x > 1", "sourceHandle": "big"}]},
        },
        {"id": "a", "type": "agent", "title": "A", "data": {"parent_id": "each"}},
        {"id": "b", "type": "agent", "title": "B", "data": {"parent_id": "each"}},
    ]
    edges = [
        {"id": "b1", "source": "check", "target": "a", "sourceHandle": "big"},
        {"id": "b2", "source": "check", "target": "b", "sourceHandle": "else"},
    ]
    assert validate_workflow_structure(*_graph(body=body, extra_edges=edges)) == []


@pytest.mark.parametrize(
    "loop_data, expected",
    [
        ({"items": ""}, "must name the state list"),
        ({"items": "a b"}, "must be a state path"),
        ({"item_variable": "query"}, "cannot use 'query'"),
        ({"item_variable": "1x"}, "cannot use '1x'"),
        ({"concurrency": 0}, "concurrency must be a whole number"),
        ({"max_items": "10"}, "max_items must be a whole number"),
        ({"max_items": None}, "max_items must be a whole number"),
        ({"on_item_error": "retry"}, "on_item_error must be"),
    ],
)
def test_validation_rejects_bad_loop_config(loop_data, expected):
    errors = validate_workflow_structure(*_graph(loop_data=loop_data))
    assert any(expected in error for error in errors), errors


def test_validation_rejects_an_empty_body():
    errors = validate_workflow_structure(*_graph(body=[]))
    assert any("needs at least one node inside it" in error for error in errors)


def test_validation_rejects_a_body_with_two_first_nodes():
    body = [
        {"id": "a", "type": "agent", "title": "A", "data": {"parent_id": "each"}},
        {"id": "b", "type": "agent", "title": "B", "data": {"parent_id": "each"}},
    ]
    errors = validate_workflow_structure(*_graph(body=body))
    assert any("must start at exactly one node" in error for error in errors)


def test_validation_rejects_edges_across_the_boundary():
    errors = validate_workflow_structure(
        *_graph(extra_edges=[{"id": "x", "source": "first", "target": "summarize"}])
    )
    assert any("crosses a loop's boundary" in error for error in errors)


def test_validation_rejects_nested_loops_and_end_nodes_in_a_body():
    body = [
        {"id": "summarize", "type": "agent", "title": "Summarize", "data": {"parent_id": "each"}},
        {"id": "inner", "type": "loop", "title": "Inner", "data": {"parent_id": "each", "items": "x"}},
        {"id": "stop", "type": "end", "title": "Stop", "data": {"parent_id": "each"}},
    ]
    errors = validate_workflow_structure(*_graph(body=body))
    assert any("cannot contain loop nodes" in error for error in errors)
    assert any("cannot contain end nodes" in error for error in errors)


def test_validation_rejects_a_parent_that_is_not_a_loop():
    body = [{"id": "summarize", "type": "agent", "title": "Summarize", "data": {"parent_id": "first"}}]
    errors = validate_workflow_structure(*_graph(body=body))
    assert any("which is not a loop" in error for error in errors)

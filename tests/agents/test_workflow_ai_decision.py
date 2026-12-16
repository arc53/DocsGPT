from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from docsgpt.agents.workflows.retry import TRANSIENT, DecisionUnavailableError, classify_failure
from docsgpt.agents.workflows.schemas import (
    ConditionNodeConfig,
    NodeType,
    Workflow,
    WorkflowEdge,
    WorkflowGraph,
    WorkflowNode,
    branch_key,
)
from docsgpt.agents.workflows.workflow_engine import WorkflowDecisionError, WorkflowEngine
from docsgpt.api.user.workflows.routes import validate_workflow_structure, workflow_graph_errors
from docsgpt.decisions.features import WORKFLOW_DECISION
from docsgpt.decisions.models import V03
from docsgpt.decisions.types import BatchResult
from docsgpt.decisions.testing import FakeDecider, installed


def _decision_config(**overrides) -> Dict[str, Any]:
    config = {
        "mode": "ai",
        "cases": [
            {"name": "Billing", "description": "Invoices and payments", "expression": "", "sourceHandle": "case_0"},
            {"name": "Support", "expression": "", "sourceHandle": "case_1"},
        ],
    }
    config.update(overrides)
    return config


def _decision_node(config: Dict[str, Any]) -> WorkflowNode:
    return WorkflowNode(id="decide", workflow_id="workflow-1", type=NodeType.CONDITION, title="Route", config=config)


def _engine(node: WorkflowNode, endpoint: str = "stream", retry_defaults=None) -> WorkflowEngine:
    graph = WorkflowGraph(
        workflow=Workflow(name="Decision Test", retry_defaults=retry_defaults),
        nodes=[node],
        edges=[
            WorkflowEdge(id="e0", workflow_id="workflow-1", source="decide", target="billing", sourceHandle="case_0"),
            WorkflowEdge(id="e1", workflow_id="workflow-1", source="decide", target="support", sourceHandle="case_1"),
            WorkflowEdge(id="e2", workflow_id="workflow-1", source="decide", target="fallback", sourceHandle="else"),
        ],
    )
    agent = SimpleNamespace(
        endpoint=endpoint,
        llm_name="openai",
        model_id="gpt-4o-mini",
        api_key="test-key",
        chat_history=[],
        decoded_token={"sub": "user-1"},
    )
    engine = WorkflowEngine(graph, agent)
    engine.state["query"] = "Where is my invoice?"
    return engine


def _decide(config: Dict[str, Any], fake: FakeDecider, endpoint: str = "stream") -> WorkflowEngine:
    node = _decision_node(config)
    engine = _engine(node, endpoint=endpoint)
    with installed(fake):
        assert list(engine._execute_condition_node(node)) == []
    return engine


def test_routes_to_the_branch_the_model_picks():
    fake = FakeDecider({"branch": {"Billing": 0.9, "Support": 0.06, "other": 0.04}})

    engine = _decide(_decision_config(output_variable="route"), fake)

    assert engine._get_next_node_id("decide") == "billing"
    output = engine.state["node_decide_output"]
    assert output["branch"] == "Billing"
    assert output["confidence"] == pytest.approx(0.9)
    assert set(output["probabilities"]) == {"Billing", "Support", "other"}
    assert engine.state["route"] == output
    call = fake.calls[0]
    assert call.feature == WORKFLOW_DECISION
    assert call.budget.lane == "hot"
    assert call.requests[0].state == {"text": "Where is my invoice?"}
    question = call.requests[0].questions["branch"]
    assert question["type"] == "choice"
    assert question["criteria"] == {
        "Billing": "Invoices and payments",
        "Support": "Support",
        "other": "None of the above.",
    }


def test_asks_the_nodes_own_question_about_the_rendered_input():
    fake = FakeDecider({"branch": "Support"})

    engine = _decide(
        _decision_config(prompt_template="Ticket: {{ agent.query }}", instructions="Who should handle this ticket?"),
        fake,
    )

    request = fake.calls[0].requests[0]
    assert request.state == {"text": "Ticket: Where is my invoice?"}
    assert request.questions["branch"]["instructions"] == "Who should handle this ticket?"
    assert engine._get_next_node_id("decide") == "support"


def test_no_matching_branch_takes_else():
    engine = _decide(_decision_config(), FakeDecider({"branch": "other"}))

    assert engine._get_next_node_id("decide") == "fallback"
    assert engine.state["node_decide_output"]["branch"] is None


def test_an_unsure_answer_takes_else_below_the_minimum_confidence():
    fake = FakeDecider({"branch": {"Billing": 0.55, "Support": 0.45}})

    engine = _decide(_decision_config(min_confidence=0.7), fake)

    assert engine._get_next_node_id("decide") == "fallback"
    assert engine.state["node_decide_output"]["branch"] is None


def _fits_answer(probabilities: Dict[str, float], fits: Dict[str, float]) -> Dict[str, Any]:
    """A wire answer from a model that reads each option on its own pass (v0.3)."""
    best = max(probabilities, key=probabilities.__getitem__)
    return {"type": "choice", "choice": best, "confidence": probabilities[best], "probabilities": probabilities,
            "fits": fits}


def test_a_model_with_fits_is_asked_about_the_branches_alone():
    fake = FakeDecider({"branch": _fits_answer({"Billing": 0.8, "Support": 0.2}, {"Billing": 0.9, "Support": 0.1})},
                       model=V03)

    engine = _decide(_decision_config(), fake)

    question = fake.calls[0].requests[0].questions["branch"]
    assert question["criteria"] == {"Billing": "Invoices and payments", "Support": "Support"}
    assert engine._get_next_node_id("decide") == "billing"
    output = engine.state["node_decide_output"]
    assert output["branch"] == "Billing" and output["confidence"] == pytest.approx(0.8)
    assert output["fits"] == {"Billing": 0.9, "Support": 0.1}
    assert set(output["probabilities"]) == {"Billing", "Support"}


def test_by_default_a_low_fit_still_takes_the_top_branch():
    fake = FakeDecider({"branch": _fits_answer({"Billing": 0.9, "Support": 0.1}, {"Billing": 0.3, "Support": 0.05})},
                       model=V03)

    engine = _decide(_decision_config(min_confidence=0.5), fake)

    assert engine._get_next_node_id("decide") == "billing"
    assert engine.state["node_decide_output"]["fits"] == {"Billing": 0.3, "Support": 0.05}


@pytest.mark.parametrize(("threshold", "taken"), [(None, "fallback"), (0.5, "fallback"), (0.25, "billing")])
def test_the_opt_in_takes_else_when_the_chosen_branch_does_not_fit(threshold, taken):
    fake = FakeDecider({"branch": _fits_answer({"Billing": 0.9, "Support": 0.1}, {"Billing": 0.3, "Support": 0.05})},
                       model=V03)

    engine = _decide(_decision_config(else_when_no_fit=True, fit_threshold=threshold), fake)

    assert engine._get_next_node_id("decide") == taken
    assert engine.state["node_decide_output"]["fits"]["Billing"] == 0.3


def test_the_opt_in_has_no_effect_without_fits():
    fake = FakeDecider({"branch": {"Billing": 0.8, "Support": 0.1, "other": 0.1}})

    engine = _decide(_decision_config(else_when_no_fit=True, fit_threshold=0.99), fake)

    assert engine._get_next_node_id("decide") == "billing"


def test_a_fitting_branch_still_needs_the_minimum_confidence():
    fake = FakeDecider({"branch": _fits_answer({"Billing": 0.55, "Support": 0.45}, {"Billing": 0.8, "Support": 0.7})},
                       model=V03)

    engine = _decide(_decision_config(min_confidence=0.6), fake)

    assert engine._get_next_node_id("decide") == "fallback"


def test_a_single_branch_keeps_other_since_a_choice_needs_two_options():
    fake = FakeDecider({"branch": _fits_answer({"Billing": 0.7, "other": 0.3}, {"Billing": 0.8, "other": 0.4})},
                       model=V03)
    config = _decision_config()
    config["cases"] = config["cases"][:1]

    engine = _decide(config, fake)

    assert set(fake.calls[0].requests[0].questions["branch"]["criteria"]) == {"Billing", "other"}
    assert engine._get_next_node_id("decide") == "billing"


def test_a_server_without_fits_is_asked_again_with_other():
    """``gives_fits`` assumes the default model before a decide server's first probe; one that answers without
    ``fits`` runs another model, which reads ``other``."""

    def no_fits(state, question):
        names = list(question["criteria"])
        probs = {name: (0.8 if name == "other" else 0.2 / (len(names) - 1)) for name in names}
        return {"type": "choice", "choice": "other", "confidence": 0.8, "probabilities": probs}

    fake = FakeDecider({"branch": no_fits}, model=V03)

    engine = _decide(_decision_config(), fake)

    asked = [set(call.requests[0].questions["branch"]["criteria"]) for call in fake.calls]
    assert asked == [{"Billing", "Support"}, {"Billing", "Support", "other"}]
    assert engine._get_next_node_id("decide") == "fallback"


def test_a_model_without_fits_keeps_other():
    fake = FakeDecider({"branch": {"Billing": 0.2, "Support": 0.1, "other": 0.7}})

    engine = _decide(_decision_config(), fake)

    assert "other" in fake.calls[0].requests[0].questions["branch"]["criteria"]
    assert engine._get_next_node_id("decide") == "fallback"
    assert "fits" not in engine.state["node_decide_output"]


def test_a_scheduled_run_asks_in_the_background_lane():
    fake = FakeDecider({"branch": "Billing"})

    _decide(_decision_config(), fake, endpoint="schedule")

    assert fake.calls[0].budget.lane == "background"


def test_a_model_still_loading_is_waited_for_in_the_background_lane():
    class LoadingOnce(FakeDecider):
        def decide_batch(self, requests, *, feature, budget=None):
            if not self.calls:
                self.calls.append(None)
                return BatchResult([None], ["loading"])
            return super().decide_batch(requests, feature=feature, budget=budget)

    fake = LoadingOnce({"branch": "Support"})

    engine = _decide(_decision_config(), fake)

    assert engine._get_next_node_id("decide") == "support"
    assert fake.calls[1].budget.lane == "background"
    assert fake.calls[1].budget.seconds <= 30.0


def test_an_unanswered_call_is_a_transient_failure():
    node = _decision_node(_decision_config())
    engine = _engine(node)

    with installed(FakeDecider(reasons={WORKFLOW_DECISION: "loading"})):
        with pytest.raises(DecisionUnavailableError, match="loading") as caught:
            list(engine._execute_condition_node(node))

    assert classify_failure(caught.value, "condition") == TRANSIENT


def test_the_model_turned_off_fails_the_node_plainly():
    node = _decision_node(_decision_config())
    engine = _engine(node)

    with pytest.raises(WorkflowDecisionError, match="decision model, which is off"):
        list(engine._execute_condition_node(node))


@pytest.mark.parametrize(
    ("cases", "message"),
    [
        ([{"name": " ", "expression": "", "sourceHandle": "case_0"}], "needs at least one branch with a name"),
        ([{"name": "Other", "expression": "", "sourceHandle": "case_0"}], "twice or"),
        (
            [{"name": f"b{i}", "expression": "", "sourceHandle": f"case_{i}"} for i in range(16)],
            "more than 15 branches",
        ),
        (
            [
                {"name": "Billing", "expression": "", "sourceHandle": "case_0"},
                {"name": "billing", "expression": "", "sourceHandle": "case_1"},
            ],
            'named "billing" twice',
        ),
    ],
)
def test_rejects_branches_the_model_cannot_take(cases: List[Dict[str, Any]], message: str):
    node = _decision_node(_decision_config(cases=cases))
    engine = _engine(node)

    with installed(FakeDecider()):
        with pytest.raises(WorkflowDecisionError, match=message):
            list(engine._execute_condition_node(node))


def test_retries_with_the_workflows_policy():
    node = _decision_node(_decision_config())
    engine = _engine(node, retry_defaults={"max_attempts": 3})

    assert engine._retry_policy(node).max_attempts == 3
    assert engine._retry_policy(_decision_node({"mode": "simple", "cases": []})).max_attempts == 1


def test_rule_modes_still_evaluate_cel():
    node = _decision_node(
        {"mode": "advanced", "cases": [{"expression": "query.contains('invoice')", "sourceHandle": "case_1"}]}
    )
    engine = _engine(node)

    list(engine._execute_condition_node(node))

    assert engine._get_next_node_id("decide") == "support"


def _decision_graph(cases: List[Dict[str, Any]], **config: Any):
    nodes = [
        {"id": "start", "type": "start", "title": "Start", "data": {}},
        {"id": "decide", "type": "condition", "title": "Route", "data": {"mode": "ai", "cases": cases, **config}},
        {"id": "end_a", "type": "end", "title": "A", "data": {}},
        {"id": "end_b", "type": "end", "title": "B", "data": {}},
    ]
    edges = [{"id": "e0", "source": "start", "target": "decide"}]
    edges += [
        {"id": f"e_{case['sourceHandle']}", "source": "decide", "target": "end_a", "sourceHandle": case["sourceHandle"]}
        for case in cases
    ]
    edges.append({"id": "e_else", "source": "decide", "target": "end_b", "sourceHandle": "else"})
    return nodes, edges


def test_validation_accepts_named_branches_without_expressions():
    nodes, edges = _decision_graph([{"name": "Billing", "description": "Invoices", "sourceHandle": "case_0"}])

    assert validate_workflow_structure(nodes, edges) == []


def test_validation_needs_a_name_for_a_connected_branch():
    nodes, edges = _decision_graph([{"name": "", "expression": "true", "sourceHandle": "case_0"}])

    errors = validate_workflow_structure(nodes, edges)

    assert any("at least one case with a name" in err for err in errors), errors
    assert any("has an outgoing edge but no name" in err for err in errors), errors


def test_validation_rejects_reserved_and_duplicate_names():
    nodes, edges = _decision_graph(
        [
            {"name": "other", "sourceHandle": "case_0"},
            {"name": "Billing", "sourceHandle": "case_1"},
            {"name": "billing ", "sourceHandle": "case_2"},
        ]
    )

    errors = validate_workflow_structure(nodes, edges)

    assert any("can't name a branch 'other'" in err for err in errors), errors
    assert any("more than one branch named 'billing'" in err for err in errors), errors


def test_validation_limits_branches_and_confidence():
    cases = [{"name": f"b{i}", "sourceHandle": f"case_{i}"} for i in range(16)]
    nodes, edges = _decision_graph(cases, min_confidence=1.5, else_when_no_fit="yes", fit_threshold=-0.1)

    errors = validate_workflow_structure(nodes, edges)

    assert "AI decision 'Route' can have at most 15 branches" in errors
    assert "AI decision 'Route' minimum confidence must be a number from 0 to 1" in errors
    assert "AI decision 'Route' 'go to Else when no branch fits' must be on or off" in errors
    assert "AI decision 'Route' fit threshold must be a number from 0 to 1" in errors


def test_min_confidence_binds_only_an_ai_decision():
    assert ConditionNodeConfig(mode="simple", min_confidence=2).min_confidence == 2
    assert ConditionNodeConfig(mode="ai", min_confidence=None).min_confidence == 0.0
    with pytest.raises(ValueError, match="min_confidence"):
        ConditionNodeConfig(mode="ai", min_confidence=2)


def test_the_fit_option_is_off_at_one_half_by_default():
    config = ConditionNodeConfig(mode="ai", else_when_no_fit=None, fit_threshold=None)
    assert (config.else_when_no_fit, config.fit_threshold) == (False, 0.5)
    assert ConditionNodeConfig(mode="simple", fit_threshold=3).fit_threshold == 3
    with pytest.raises(ValueError, match="fit_threshold"):
        ConditionNodeConfig(mode="ai", fit_threshold=1.5)


@pytest.mark.parametrize(
    ("first", "second", "repeated"),
    [("ẞ", "ß", True), ("ΟΔΟΣ", "οδοσ", True), ("ı", "i", False), ("Straße", "STRASSE", False)],
)
def test_validation_folds_branch_names_as_the_builder_does(first: str, second: str, repeated: bool):
    nodes, edges = _decision_graph([{"name": first, "sourceHandle": "case_0"}, {"name": second, "sourceHandle": "case_1"}])

    errors = validate_workflow_structure(nodes, edges)

    assert any("more than one branch named" in err for err in errors) is repeated, errors


def test_branch_key_lowercases_with_final_sigma_as_sigma():
    assert branch_key("ΟΔΟΣ") == branch_key("οδος") == "οδοσ"
    assert branch_key("İ") == "i\u0307"


def test_validation_checks_retry_settings():
    nodes, edges = _decision_graph([{"name": "Billing", "sourceHandle": "case_0"}], retry={"max_attempts": "lots"})

    errors = validate_workflow_structure(nodes, edges)

    assert any(err.startswith("AI decision 'Route' retry") for err in errors), errors


def test_saving_a_graph_with_an_ai_decision_warms_the_model():
    nodes, edges = _decision_graph([{"name": "Billing", "sourceHandle": "case_0"}])
    fake = FakeDecider()

    with installed(fake):
        assert workflow_graph_errors({"nodes": nodes, "edges": edges}, draft=False, user_id="u1") == []

    assert fake.warmed == 1

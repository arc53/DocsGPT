"""Saving a graph with an Ask a Person step: the structure rules, and who it may ask in which workspace."""

from __future__ import annotations

import copy
import uuid
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from docsgpt.api.user.workflows.routes import (
    GRAPH_NODE_TYPES,
    ask_person_scope_errors,
    validate_workflow_structure,
    workflow_graph_shape_errors,
)
from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
from docsgpt.storage.db.repositories.teams import TeamsRepository

TEAM_ID = "6f1c2b8e-8a8f-4c55-9d8e-0c5a1f6f2a11"
TEAM_OWNER = f"__team__{TEAM_ID}"


def _config(**overrides) -> dict:
    config = {
        "message": "Refund {{ agent.amount }} to {{ agent.customer }}.",
        "answers": [
            {"label": "Approve", "sourceHandle": "approve"},
            {"label": "Reject", "sourceHandle": "reject"},
        ],
        "fields": [
            {"key": "refund_amount", "label": "Refund amount", "type": "number", "default": "{{ agent.amount }}",
             "options": []},
        ],
        "ask": {"mode": "starter", "role": "admin", "people": []},
        "wait": "3d",
        "output_variable": "review",
    }
    config.update(overrides)
    return config


def _graph(config: dict | None = None, *, nested: bool = True, extra_edges=(), handles=("approve", "reject")):
    data = {"config": config or _config()} if nested else dict(config or _config())
    nodes = [
        {"id": "start", "type": "start"},
        {"id": "ask", "type": "ask_person", "title": "Approve refund", "data": data},
        {"id": "yes", "type": "end"},
        {"id": "no", "type": "end"},
    ]
    targets = {"approve": "yes", "reject": "no", "no_answer": "no"}
    edges = [{"id": "e0", "source": "start", "target": "ask"}]
    for handle in handles:
        edges.append({"id": f"e-{handle}", "source": "ask", "target": targets.get(handle, "no"),
                      "sourceHandle": handle})
    edges.extend(extra_edges)
    return nodes, edges


def _errors(config=None, *, owner="alice", **kwargs) -> list:
    nodes, edges = _graph(config, **kwargs)
    return validate_workflow_structure(nodes, edges, user_id=owner)


@pytest.mark.unit
class TestStructure:
    def test_the_node_type_is_known_to_the_store(self):
        assert "ask_person" in GRAPH_NODE_TYPES
        nodes, edges = _graph()
        assert workflow_graph_shape_errors(nodes, edges) == []

    def test_a_personal_starter_step_is_valid_nested_or_flat(self):
        assert _errors() == []
        assert _errors(nested=False) == []

    def test_no_answer_may_be_connected(self):
        assert _errors(handles=("approve", "reject", "no_answer")) == []

    def test_one_to_four_answers(self):
        assert any("1 to 4 answers" in e for e in _errors(_config(answers=[]), handles=()))
        five = [{"label": f"A{i}", "sourceHandle": f"a{i}"} for i in range(5)]
        assert any("1 to 4 answers" in e for e in _errors(_config(answers=five), handles=()))

    def test_handles_are_unique_and_no_answer_is_reserved(self):
        twice = [{"label": "A", "sourceHandle": "approve"}, {"label": "B", "sourceHandle": "approve"}]
        assert any("duplicate answer 'approve'" in e for e in _errors(_config(answers=twice), handles=("approve",)))
        reserved = [{"label": "Later", "sourceHandle": "no_answer"}]
        assert any("reserved" in e for e in _errors(_config(answers=reserved), handles=("no_answer",)))
        blank = [{"label": "A", "sourceHandle": " "}]
        assert any("without a handle" in e for e in _errors(_config(answers=blank), handles=()))

    def test_labels_are_not_empty(self):
        answers = [{"label": " ", "sourceHandle": "approve"}, {"label": "Reject", "sourceHandle": "reject"}]
        assert any("answer without a label" in e for e in _errors(_config(answers=answers)))

    def test_a_message_is_required(self):
        assert any("message" in e for e in _errors(_config(message="  ")))

    def test_fields(self):
        def field(**f):
            return {"key": "note", "label": "Note", "type": "text", "default": "", "options": [], **f}

        cases = {
            "duplicate field 'note'": [field(), field()],
            "field without a label": [field(label="")],
            "field key 'my note'": [field(key="my note")],
            "field key 'comment'": [field(key="comment")],
            "needs options": [field(type="choice", options=[])],
            "unknown type": [field(type="date")],
        }
        for expected, fields in cases.items():
            errors = _errors(_config(fields=fields))
            assert any(expected in e for e in errors), (expected, errors)
        assert _errors(_config(fields=[field(type="choice", options=["Card", "Bank"])])) == []

    def test_fields_and_ask_take_the_shape_the_engine_parses(self):
        from docsgpt.agents.workflows.schemas import AskPersonNodeConfig

        for bad in ({"fields": {}}, {"fields": "x"}, {"fields": None}, {"ask": "people"}, {"ask": None}):
            errors = _errors(_config(**bad))
            assert any("must be a list" in e or "must be an object" in e for e in errors), (bad, errors)
        config = _config()
        del config["fields"], config["ask"]
        assert _errors(config) == []
        AskPersonNodeConfig(**config)

    def test_wait_and_mode_must_be_known(self):
        assert any("wait" in e for e in _errors(_config(wait="2d")))
        assert any("who is asked" in e for e in _errors(_config(ask={"mode": "group"})))
        assert any("role" in e for e in _errors(_config(ask={"mode": "roles", "role": "viewer"}), owner=TEAM_OWNER))

    def test_edges_only_on_declared_handles_once_each_and_every_answer_connected(self):
        stray = {"id": "x", "source": "ask", "target": "no", "sourceHandle": "maybe"}
        assert any("unknown answer 'maybe'" in e for e in _errors(extra_edges=[stray]))
        bare = {"id": "x", "source": "ask", "target": "no"}
        assert any("without an answer" in e for e in _errors(extra_edges=[bare]))
        twice = {"id": "x", "source": "ask", "target": "yes", "sourceHandle": "approve"}
        assert any("more than one connection from 'approve'" in e for e in _errors(extra_edges=[twice]))
        assert any("answer 'reject' is not connected" in e for e in _errors(handles=("approve",)))

    def test_every_way_out_reaches_an_end(self):
        nodes, edges = _graph()
        nodes.append({"id": "dead", "type": "agent", "data": {}})
        edges = [e for e in edges if e.get("sourceHandle") != "reject"]
        edges.append({"id": "e-r", "source": "ask", "target": "dead", "sourceHandle": "reject"})
        errors = validate_workflow_structure(nodes, edges, user_id="alice")
        assert any("'reject' of 'Approve refund' must eventually reach an end node" in e for e in errors)

    def test_not_allowed_in_a_loop_body(self):
        nodes, edges = _graph()
        nodes.append({"id": "loop", "type": "loop", "data": {"items": "rows"}})
        nodes[1]["data"]["parent_id"] = "loop"
        errors = validate_workflow_structure(nodes, edges, user_id="alice")
        assert any("cannot contain ask_person nodes" in e for e in errors)


@pytest.mark.unit
class TestScope:
    def test_personal_asks_only_the_starter(self):
        for ask in ({"mode": "roles", "role": "admin"}, {"mode": "people", "people": ["bob"]}):
            errors = _errors(_config(ask=ask))
            assert any("Personal" in e for e in errors), ask

    def test_an_unknown_owner_skips_the_workspace_check(self):
        nodes, edges = _graph(_config(ask={"mode": "roles", "role": "admin"}))
        assert validate_workflow_structure(nodes, edges) == []

    def test_a_team_may_ask_roles(self):
        assert _errors(_config(ask={"mode": "roles", "role": "editor"}), owner=TEAM_OWNER) == []

    def test_people_mode_names_someone(self):
        errors = _errors(_config(ask={"mode": "people", "people": []}), owner=TEAM_OWNER)
        assert any("names nobody" in e for e in errors)

    def test_the_check_can_be_left_for_later(self):
        nodes, edges = _graph(_config(ask={"mode": "roles", "role": "admin"}))
        assert validate_workflow_structure(nodes, edges, user_id="alice", ask_scope=False) == []
        assert ask_person_scope_errors(nodes, "alice")


class TestPeopleAreMembers:
    def test_named_people_must_be_in_the_team(self, pg_conn):
        team = TeamsRepository(pg_conn).create(name="Refunds", slug=f"r-{uuid.uuid4().hex[:6]}", owner_id="olga")
        TeamMembersRepository(pg_conn).add_member(team["id"], "lena", role="team_viewer")
        owner = f"__team__{team['id']}"

        @contextmanager
        def _conn():
            yield pg_conn

        nodes, edges = _graph(_config(ask={"mode": "people", "people": ["lena", "olga"]}))
        with patch("docsgpt.person_requests.asked.db_readonly", _conn):
            assert validate_workflow_structure(nodes, edges, user_id=owner) == []
            bad_nodes = copy.deepcopy(nodes)
            bad_nodes[1]["data"]["config"]["ask"]["people"] = ["lena", "stranger"]
            errors = validate_workflow_structure(bad_nodes, edges, user_id=owner)
        assert any("not in the team" in e for e in errors)

    @staticmethod
    def _team_with_lena(pg_conn) -> str:
        team = TeamsRepository(pg_conn).create(name="Refunds", slug=f"r-{uuid.uuid4().hex[:6]}", owner_id="olga")
        TeamMembersRepository(pg_conn).add_member(team["id"], "lena", role="team_viewer")
        return f"__team__{team['id']}"

    def test_newly_named_people_are_refused_when_the_team_cannot_be_read(self, pg_conn):
        # A draft save stores the names it checks, and publishing does not check them again, so a name that
        # could not be checked is not stored.
        owner = self._team_with_lena(pg_conn)
        nodes, _edges = _graph(_config(ask={"mode": "people", "people": ["lena"]}))
        with patch("docsgpt.person_requests.asked.TeamsRepository.ids_at_least", side_effect=RuntimeError("down")):
            for named_only in (False, True):
                errors = ask_person_scope_errors(nodes, owner, pg_conn, named_only=named_only)
                assert len(errors) == 1 and "could not be checked" in errors[0]
            assert ask_person_scope_errors(nodes, owner, pg_conn, stored=nodes) == []

    def test_someone_named_before_who_has_left_does_not_block_a_save(self, pg_conn):
        owner = self._team_with_lena(pg_conn)
        stored, _edges = _graph(_config(ask={"mode": "people", "people": ["lena", "bob"]}))
        nodes = copy.deepcopy(stored)
        nodes[1]["data"]["config"]["message"] = "Changed wording."
        assert ask_person_scope_errors(nodes, owner, pg_conn, stored=stored) == []

    def test_a_newly_named_stranger_is_refused_next_to_someone_who_left(self, pg_conn):
        owner = self._team_with_lena(pg_conn)
        stored, _edges = _graph(_config(ask={"mode": "people", "people": ["lena", "bob"]}))
        nodes = copy.deepcopy(stored)
        nodes[1]["data"]["config"]["ask"]["people"] = ["lena", "bob", "stranger"]
        errors = ask_person_scope_errors(nodes, owner, pg_conn, stored=stored)
        assert len(errors) == 1
        assert "stranger" in errors[0] and "bob" not in errors[0]

    def test_the_exemption_is_per_step(self, pg_conn):
        owner = self._team_with_lena(pg_conn)
        stored, _edges = _graph(_config(ask={"mode": "people", "people": ["bob"]}))
        nodes = copy.deepcopy(stored)
        copied = copy.deepcopy(nodes[1])
        copied["id"] = "ask2"
        nodes.append(copied)
        errors = ask_person_scope_errors(nodes, owner, pg_conn, stored=stored)
        assert len(errors) == 1 and "bob" in errors[0]

    def test_the_structure_check_passes_the_stored_graph_on(self, pg_conn):
        owner = self._team_with_lena(pg_conn)
        stored, edges = _graph(_config(ask={"mode": "people", "people": ["bob"]}))

        @contextmanager
        def _conn():
            yield pg_conn

        with patch("docsgpt.person_requests.asked.db_readonly", _conn):
            assert validate_workflow_structure(stored, edges, user_id=owner, stored_nodes=stored) == []
            assert validate_workflow_structure(stored, edges, user_id=owner)

    def test_a_draft_save_checks_the_people_it_names_and_nothing_unfinished(self, pg_conn):
        from docsgpt.api.user.workflows.routes import workflow_graph_errors

        owner = self._team_with_lena(pg_conn)

        @contextmanager
        def _conn():
            yield pg_conn

        def draft_errors(ask, owner_id=owner, stored=None):
            nodes, edges = _graph(_config(ask=ask))
            return workflow_graph_errors(
                {"nodes": nodes, "edges": edges}, draft=True, user_id=owner_id, stored_nodes=stored,
            )

        with patch("docsgpt.person_requests.asked.db_readonly", _conn):
            errors = draft_errors({"mode": "people", "people": ["lena", "stranger"]})
            assert len(errors) == 1 and "stranger" in errors[0] and "lena" not in errors[0]
            assert draft_errors({"mode": "people", "people": ["lena"]}) == []
            # Unfinished is fine in a draft: nobody named yet, or Personal asking others.
            assert draft_errors({"mode": "people", "people": []}) == []
            assert draft_errors({"mode": "people", "people": ["stranger"]}, owner_id="alice") == []
            # Someone checked when named who has left since still saves.
            stored, _edges = _graph(_config(ask={"mode": "people", "people": ["bob"]}))
            assert draft_errors({"mode": "people", "people": ["bob"]}, stored=stored) == []

    def test_a_name_stored_under_another_mode_was_never_checked(self, pg_conn):
        owner = self._team_with_lena(pg_conn)
        stored, _edges = _graph(_config(ask={"mode": "starter", "people": ["outsider"]}))
        nodes = copy.deepcopy(stored)
        nodes[1]["data"]["config"]["ask"]["mode"] = "people"
        errors = ask_person_scope_errors(nodes, owner, pg_conn, stored=stored)
        assert len(errors) == 1 and "outsider" in errors[0]
        stored[1]["data"]["config"]["ask"]["mode"] = "roles"
        assert ask_person_scope_errors(nodes, owner, pg_conn, stored=stored)

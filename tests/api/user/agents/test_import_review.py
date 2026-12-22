"""A dry run previews losses. The locked apply decides what the caller must confirm."""

from __future__ import annotations

import copy
import json
import uuid

import pytest
from flask import Flask
from sqlalchemy import Connection

import docsgpt.api.user  # noqa: F401
from docsgpt.api.user.agents.portability import (
    ImportAgent,
    ImportAgentPlan,
    ImportRefused,
    agent_to_yaml,
    apply_import,
    plan_import,
    serialize_agent,
)
from docsgpt.api.user.agents.import_review import ImportTarget
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.prompts import PromptsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.repositories.team_item_shares import TeamItemSharesRepository
from docsgpt.storage.db.repositories.workflow_nodes import WorkflowNodesRepository
from docsgpt.storage.db.repositories.workflows import WorkflowsRepository
from tests.api.user.agents.test_export_access import _resources
from tests.api.user.test_workspace_portability import (
    ADMIN, EDITOR, _doc, _folder, _node_config, _post, _team, _team_ws, _workflow_agent,
)

pytestmark = pytest.mark.integration


def _team_agent(conn: Connection, graph: bool) -> tuple[str, str, dict, dict]:
    """A published agent with one local and three borrowed references plus a folder."""
    tid, owner = _team(conn)
    sending, other = _team(conn, "dan", "Data")
    shared = _resources(conn, other)
    for kind, rid in shared.items():
        TeamItemSharesRepository(conn).share(sending, tid, kind, rid, "dan")
    src = str(SourcesRepository(conn).create("Local", user_id=owner, type="file")["id"])
    folder = _folder(conn, owner, "Rates")
    if graph:
        agent = _workflow_agent(conn, owner, {"config": {
            "tools": [shared["tool"]], "sources": [src, shared["source"]], "agent_type": "classic",
            "folders": [folder], "prompt_id": shared["prompt"], "system_prompt": "Answer.",
        }})
    else:
        agent = AgentsRepository(conn).create(
            owner, "Bot", "published", created_by=ADMIN, source_id=src, extra_source_ids=[shared["source"]],
            tools=[shared["tool"]], prompt_id=shared["prompt"], knowledge_folder_ids=[folder],
        )
    repo = AgentsRepository(conn)
    repo.update(str(agent["id"]), owner, {"slug": "imported", "status": "published"})
    return tid, owner, repo.get(str(agent["id"]), owner), shared


def _omitted(agent: dict) -> dict:
    """An old export preserved the local source but silently lost the rest."""
    spec = {"sources": [{"name": "Local", "type": "file"}], "prompt": "default"}
    if agent["agent_type"] == "workflow":
        spec.update(agent_type="workflow", workflow={
            "nodes": [
                {"id": "s", "type": "start"},
                {"id": "agent-1", "type": "agent", "title": "Answer",
                 "config": {"config": {"sources": ["Local"], "agent_type": "classic", "system_prompt": "Answer."}}},
                {"id": "e", "type": "end"},
            ],
            "edges": [
                {"id": "e1", "source": "s", "target": "agent-1"},
                {"id": "e2", "source": "agent-1", "target": "e"},
            ],
        })
    return _doc(_metadata={"id": str(agent["id"]), "slug": "imported"}, **spec)


@pytest.mark.parametrize("graph", [False, True])
def test_old_file_and_direct_apply_need_the_same_review(pg_conn: Connection, graph: bool) -> None:
    """An old file with no omission marker cannot erase a live mixed list."""
    team, owner, agent, refs = _team_agent(pg_conn, graph)
    app = Flask(__name__)
    body = {"yaml": agent_to_yaml(_omitted(agent))}
    plan = _post(app, pg_conn, ImportAgentPlan, EDITOR, body, team=team).get_json()["plan"]
    review = plan["review"]
    assert {r["kind"] for r in review["removals"]} == {"source", "tool", "folder", "prompt"}
    assert all(r["count"] == 1 for r in review["removals"])
    if graph:
        assert all(r["step_id"] == "agent-1" for r in review["removals"])
    assert all(rid not in json.dumps(review) for rid in refs.values())
    assert "Private" not in json.dumps(review)
    for resolution in ({}, {"confirm_removals": True}, {"confirm_removals": "yes"}, {"review_token": review["token"]}):
        response = _post(app, pg_conn, ImportAgent, EDITOR, {**body, "resolution": resolution}, team=team)
        assert response.status_code == 409
        assert response.get_json()["error"] == "import_confirmation_required"
        assert response.get_json()["review"] == review
        assert AgentsRepository(pg_conn).get(str(agent["id"]), owner) == agent
        if graph:
            assert WorkflowsRepository(pg_conn).get(str(agent["workflow_id"]), owner)["current_graph_version"] == 1
            assert _node_config(pg_conn, agent["workflow_id"], owner)["config"]["tools"] == [refs["tool"]]

    body["resolution"] = {"confirm_removals": review["token"]}
    response = _post(app, pg_conn, ImportAgent, EDITOR, body, team=team)
    assert response.status_code == 200, response.get_json()
    updated = AgentsRepository(pg_conn).get(str(agent["id"]), owner)
    assert updated["status"] == "published" and updated["name"] == "Imported"
    if graph:
        config = _node_config(pg_conn, agent["workflow_id"], owner)["config"]
        assert config["tools"] == [] and len(config["sources"]) == 1 and not config.get("folders")
    else:
        assert not updated["tools"] and not updated["prompt_id"] and not updated["knowledge_folder_ids"]
        assert str(updated["source_id"]) == str(agent["source_id"])


@pytest.mark.parametrize("change", ["file", "actor", "workspace", "revision", "description", "slug_target", "graph"])
def test_a_confirmation_is_bound_to_exactly_what_was_reviewed(pg_conn: Connection, change: str) -> None:
    """No replay across files, users, workspaces, targets or graph/agent revisions."""
    tid, owner, agent, _ = _team_agent(pg_conn, change == "graph")
    app = Flask(__name__)
    actor = EDITOR
    doc = _omitted(agent)
    doc["metadata"] = {"slug": "imported"}
    body = {"yaml": agent_to_yaml(doc)}
    plan = _post(app, pg_conn, ImportAgentPlan, actor, body, team=tid).get_json()["plan"]
    body["resolution"] = {"confirm_removals": plan["review"]["token"]}
    repo = AgentsRepository(pg_conn)
    if change == "file":
        body["yaml"] += "\n# Other file\n"
    if change == "actor":
        actor = ADMIN
    if change == "workspace":
        tid, _ = _team(pg_conn, "kate", "Another")
    if change == "revision":
        repo.update(str(agent["id"]), owner, {"name": "After planning"})
    if change == "description":
        repo.update(str(agent["id"]), owner, {"description": "Changed during review"})
    if change == "slug_target":
        repo.update(str(agent["id"]), owner, {"slug": "moved"})
        repo.create(owner, "Other", "published", slug="imported", created_by=ADMIN)
    if change == "graph":
        WorkflowsRepository(pg_conn).increment_graph_version(str(agent["workflow_id"]), owner)
    response = _post(app, pg_conn, ImportAgent, actor, body, team=tid)
    assert response.status_code == 409
    assert response.get_json()["error"] == "import_review_stale"
    assert repo.get(str(agent["id"]), owner)["name"] != "Imported"


def test_a_different_agent_with_the_same_slug_requires_confirmation_even_without_refs(pg_conn: Connection) -> None:
    """An id from Personal and an unrelated team agent's slug must never act like an exact match."""
    tid, owner = _team(pg_conn)
    ws = _team_ws(tid, owner)
    target = AgentsRepository(pg_conn).create(owner, "Team helper", "published", slug="helper", created_by=EDITOR)
    doc = _doc(_metadata={"id": str(uuid.uuid4()), "slug": "helper"})
    review = plan_import(pg_conn, EDITOR, doc, workspace=ws)["review"]
    assert review["slug_collision"] and review["target_name"] == "Team helper"
    with pytest.raises(ImportRefused) as refused:
        apply_import(pg_conn, EDITOR, doc, workspace=ws)
    assert refused.value.status == 409
    result = apply_import(pg_conn, EDITOR, doc, {"confirm_removals": review["token"]}, workspace=ws)
    assert result["agent_id"] == str(target["id"])


def test_a_slug_in_another_letter_case_updates_the_agent(pg_conn: Connection) -> None:
    """The slug lookup ignores case, so neither the plan nor the locked re-check may call it stale."""
    target = AgentsRepository(pg_conn).create(EDITOR, "Support", "published", slug="support-bot")
    app = Flask(__name__)
    body = {"yaml": agent_to_yaml(_doc(_metadata={"slug": "Support-Bot"}))}
    response = _post(app, pg_conn, ImportAgentPlan, EDITOR, body)
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["plan"]["target"]["action"] == "update"

    response = _post(app, pg_conn, ImportAgent, EDITOR, body)
    assert response.status_code == 200, response.get_json()
    updated = AgentsRepository(pg_conn).get(str(target["id"]), EDITOR)
    assert (updated["name"], updated["slug"]) == ("Imported", "support-bot")
    assert len(AgentsRepository(pg_conn).list_for_user(EDITOR)) == 1


@pytest.mark.parametrize("lock", [False, True])
def test_a_slug_that_moved_after_the_match_is_stale(pg_conn: Connection, lock: bool) -> None:
    """A rename between the lookup and the read must never update an agent the file doesn't name."""
    agent = AgentsRepository(pg_conn).create(EDITOR, "Support", "published", slug="moved")
    match = {"action": "update", "agent_id": str(agent["id"]), "matched_by": "slug", "status": "published"}
    with pytest.raises(ImportRefused) as refused:
        ImportTarget.read(pg_conn, EDITOR, match, {"slug": "Support-Bot"}, lock=lock)
    assert refused.value.body["error"] == "import_review_stale"


def test_removing_the_primary_source_is_reviewed_and_can_be_explicitly_confirmed(pg_conn: Connection) -> None:
    """An intentionally empty source list must not leave the old primary attached."""
    sid = str(SourcesRepository(pg_conn).create("Primary", user_id=EDITOR)["id"])
    agent = AgentsRepository(pg_conn).create(EDITOR, "Bot", "published", source_id=sid)
    doc = _doc(_metadata={"id": str(agent["id"])}, sources=[])
    review = plan_import(pg_conn, EDITOR, doc)["review"]
    assert review["removals"] == [{"kind": "source", "count": 1}]
    with pytest.raises(ImportRefused):
        apply_import(pg_conn, EDITOR, doc)
    apply_import(pg_conn, EDITOR, doc, {"confirm_removals": review["token"]})
    assert not AgentsRepository(pg_conn).get(str(agent["id"]), EDITOR).get("source_id")


def test_hand_mapping_resolves_loss_or_exposes_a_new_one(pg_conn: Connection) -> None:
    """Evaluate actual picks under lock. A benign plan does not authorize an unexpected drop."""
    sid = str(SourcesRepository(pg_conn).create("Primary", user_id=EDITOR)["id"])
    agent = AgentsRepository(pg_conn).create(EDITOR, "Bot", "published", extra_source_ids=[sid])
    doc = _doc(_metadata={"id": str(agent["id"])}, sources=[{"name": "Primary"}])
    review = plan_import(pg_conn, EDITOR, doc)["review"]
    assert not review["removals"]
    with pytest.raises(ImportRefused):
        apply_import(pg_conn, EDITOR, doc, {"sources": {"Primary": str(uuid.uuid4())}})
    doc["spec"]["sources"][0]["name"] = "Elsewhere"
    assert plan_import(pg_conn, EDITOR, doc)["review"]["removals"]
    assert apply_import(pg_conn, EDITOR, doc, {"sources": {"Elsewhere": sid}})["action"] == "updated"


def test_losing_one_step_reference_cannot_be_hidden_by_another_step(pg_conn: Connection) -> None:
    """Changing the step id is a loss on the original step even when the agent-wide set is identical."""
    src = str(SourcesRepository(pg_conn).create("KB", user_id=EDITOR)["id"])
    agent = _workflow_agent(pg_conn, EDITOR, {"sources": [src]})
    doc = serialize_agent(pg_conn, agent, EDITOR)
    node = next(n for n in doc["spec"]["workflow"]["nodes"] if n["type"] == "agent")
    node["id"] = "new"
    graph = doc["spec"]["workflow"]
    graph["edges"] = []
    graph["nodes"].append({"id": "agent-1", "type": "agent", "config": {}})
    assert plan_import(pg_conn, EDITOR, doc)["review"]["removals"] == [
        {"kind": "source", "count": 1, "step_id": "agent-1", "step_title": "Answer"},
    ]
    with pytest.raises(ImportRefused):
        apply_import(pg_conn, EDITOR, doc)
    assert WorkflowsRepository(pg_conn).get(str(agent["workflow_id"]), EDITOR)["current_graph_version"] == 1


@pytest.mark.parametrize("legacy", [False, True])
def test_named_approvers_never_travel_or_disappear_without_review(pg_conn: Connection, legacy: bool) -> None:
    """The file can't name people, nor silently switch a live target to different recipients."""
    tid, owner = _team(pg_conn)
    ws = _team_ws(tid, owner)
    ask = {"mode": "people", "people": ["private-person"], "role": "admin"}
    workflow = WorkflowsRepository(pg_conn).create(owner, "Flow", created_by=EDITOR)
    wid = str(workflow["id"])
    WorkflowNodesRepository(pg_conn).bulk_create(wid, 1, [
        {"node_id": "ask", "node_type": "ask_person", "title": "Decide",
         "config": {"config": {"ask": ask}, "ask": copy.deepcopy(ask)}},
    ])
    agent = AgentsRepository(pg_conn).create(
        owner, "Bot", "draft", agent_type="workflow", workflow_id=wid, created_by=EDITOR,
        config={"unattended_approvals": {"mode": "ask", "ask": ask, "wait": "1d"}},
    )
    doc = serialize_agent(pg_conn, agent, owner, exporter=EDITOR)
    assert "private-person" not in agent_to_yaml(doc)
    if legacy:
        del doc["spec"]["approvers_omitted"]
        del doc["spec"]["workflow"]["nodes"][0]["approvers_omitted"]
    review = plan_import(pg_conn, EDITOR, doc, workspace=ws)["review"]
    assert "private-person" not in json.dumps(review)
    assert {r.get("step_id") for r in review["removals"] if r["kind"] == "approver"} == {None, "ask"}
    with pytest.raises(ImportRefused):
        apply_import(pg_conn, EDITOR, doc, workspace=ws)
    assert "private-person" in json.dumps(AgentsRepository(pg_conn).get(str(agent["id"]), owner)["config"])
    apply_import(pg_conn, EDITOR, doc, {"confirm_removals": review["token"]}, workspace=ws)
    assert "private-person" not in json.dumps(AgentsRepository(pg_conn).get(str(agent["id"]), owner)["config"])


def test_json_encoded_import_config_also_reports_omitted_people(pg_conn: Connection) -> None:
    """The API accepts a JSON string for config as well as a mapping. Both forget and report recipients."""
    config = {"unattended_approvals": {
        "mode": "ask", "ask": {"mode": "people", "people": ["private-person"]}, "wait": "1d",
    }}
    doc = _doc(config=json.dumps(config))
    plan = plan_import(pg_conn, EDITOR, doc)
    assert plan["approvers_omitted"] is True
    assert "private-person" not in json.dumps(plan)
    result = apply_import(pg_conn, EDITOR, doc)
    assert result["approvers_omitted"] is True
    saved = AgentsRepository(pg_conn).get(result["agent_id"], EDITOR)
    assert saved["config"]["unattended_approvals"]["ask"]["mode"] == "starter"
    assert "private-person" not in json.dumps(saved["config"])


def test_refusal_rolls_back_new_resources_and_prompt_edits_in_direct_calls(pg_conn: Connection) -> None:
    """The public Python helper also leaves the transaction usable and untouched after refusal."""
    tid, owner, agent, _ = _team_agent(pg_conn, False)
    doc = _omitted(agent)
    doc["spec"]["prompt"] = {"name": "New", "content": "New"}
    with pytest.raises(ImportRefused):
        apply_import(pg_conn, EDITOR, doc, workspace=_team_ws(tid, owner))
    assert not PromptsRepository(pg_conn).find(owner, "New", "New")


@pytest.mark.parametrize("graph", [False, True])
def test_complete_export_round_trips_editable_shared_refs_on_the_same_agent(pg_conn: Connection, graph: bool) -> None:
    """An exact round trip keeps mixed lists and shared tools without cloning prompts or asking for credentials."""
    tid, owner, agent, shared = _team_agent(pg_conn, graph)
    ws = _team_ws(tid, owner)
    doc = serialize_agent(pg_conn, agent, owner, exporter=EDITOR)
    plan = plan_import(pg_conn, EDITOR, doc, workspace=ws)
    assert plan["review"]["removals"] == []
    assert all(src["status"] == "matched" for src in plan["sources"])
    assert plan["tools"][0]["status"] == "reuse"
    assert (plan["prompts"][0] if graph else plan["prompt"])["status"] == "reuse"
    result = apply_import(pg_conn, EDITOR, doc, {"review_token": plan["review"]["token"]}, workspace=ws)
    assert not result["warnings"]
    updated = AgentsRepository(pg_conn).get(result["agent_id"], owner)
    row = _node_config(pg_conn, updated["workflow_id"], owner)["config"] if graph else updated
    sources = row["sources" if graph else "extra_source_ids"]
    assert len(set(sources)) == 2 and shared["source"] in sources
    assert row["tools"] == [shared["tool"]]
    assert str(row["prompt_id"]) == shared["prompt"]
    assert not PromptsRepository(pg_conn).find(owner, "Private instructions", "private body")


@pytest.mark.parametrize("graph", [False, True])
def test_removing_a_share_after_a_plan_prevents_reusing_its_ref(pg_conn: Connection, graph: bool) -> None:
    """Even with ongoing Editor access in the sending team, the recipient cannot keep a withdrawn share."""
    tid, owner, agent, shared = _team_agent(pg_conn, graph)
    ws = _team_ws(tid, owner)
    doc = serialize_agent(pg_conn, agent, owner, exporter=EDITOR)
    review = plan_import(pg_conn, EDITOR, doc, workspace=ws)["review"]
    assert not review["removals"]
    assert TeamItemSharesRepository(pg_conn).revoke(tid, "source", shared["source"])
    with pytest.raises(ImportRefused) as refused:
        apply_import(pg_conn, EDITOR, doc, {"review_token": review["token"]}, workspace=ws)
    assert refused.value.body["error"] == "import_review_stale"
    plan = plan_import(pg_conn, EDITOR, doc, workspace=ws)
    assert [r["kind"] for r in plan["review"]["removals"]] == ["source"]
    assert shared["source"] not in json.dumps(plan)
    with pytest.raises(ImportRefused):
        apply_import(pg_conn, EDITOR, doc, workspace=ws)


@pytest.mark.parametrize("change", ["agent", "step", "additional_step", "create"])
def test_a_file_ref_is_never_a_grant_for_another_agent_or_step(pg_conn: Connection, change: str) -> None:
    """The matching step id is part of the right to retain a shared item, even when a key has several uses."""
    tid, owner, agent, shared = _team_agent(pg_conn, True)
    ws = _team_ws(tid, owner)
    doc = serialize_agent(pg_conn, agent, owner, exporter=EDITOR)
    if change == "create":
        doc["metadata"] = {}
    elif change == "agent":
        doc["metadata"]["id"] = str(uuid.uuid4())
    else:
        graph = doc["spec"]["workflow"]
        node = next(n for n in graph["nodes"] if n["type"] == "agent")
        if change == "additional_step":
            graph["nodes"].append(copy.deepcopy(node))
        node["id"] = "other"
    plan = plan_import(pg_conn, EDITOR, doc, workspace=ws)
    assert all(rid not in json.dumps(plan) for rid in shared.values())
    assert plan["tools"][0]["status"] != "reuse"
    assert plan["prompts"][0]["status"] == "create"
    if change != "create":
        assert {r["kind"] for r in plan["review"]["removals"]} >= {"source", "tool", "prompt"}
    else:
        result = apply_import(pg_conn, EDITOR, doc, workspace=ws)
        new_agent = AgentsRepository(pg_conn).get(result["agent_id"], owner)
        config = _node_config(pg_conn, new_agent["workflow_id"], owner)
        assert all(rid not in json.dumps(config) for rid in shared.values())


def test_unlink_consent_cannot_delete_a_workflow_after_its_last_other_user_leaves(pg_conn: Connection) -> None:
    """A review of unlinking from a shared graph must not subsequently authorize deleting its history."""
    agent = _workflow_agent(pg_conn, EDITOR, {})
    repo = AgentsRepository(pg_conn)
    wid = str(agent["workflow_id"])
    sibling = repo.create(EDITOR, "Sibling", "draft", agent_type="workflow", workflow_id=wid)
    doc = serialize_agent(pg_conn, agent, EDITOR)
    doc["spec"]["workflow"] = None
    plan = plan_import(pg_conn, EDITOR, doc)
    assert plan["workflow"] is None
    repo.update(str(sibling["id"]), EDITOR, {"workflow_id": None})
    with pytest.raises(ImportRefused) as refused:
        apply_import(pg_conn, EDITOR, doc, {"confirm_removals": plan["review"]["token"]})
    assert refused.value.body["error"] == "import_review_stale"
    assert WorkflowsRepository(pg_conn).get(wid, EDITOR)
    assert str(repo.get(str(agent["id"]), EDITOR)["workflow_id"]) == wid
    assert plan_import(pg_conn, EDITOR, doc)["review"]["deletes_workflow"] is True


@pytest.mark.parametrize("token", [True, "broken", "wrong" * 13])
def test_malformed_review_guards_never_turn_into_unguarded_updates(pg_conn: Connection, token: object) -> None:
    """A caller supplying a stale-write guard must get a conflict even when nothing is removed."""
    agent = AgentsRepository(pg_conn).create(EDITOR, "Live", "published")
    doc = _doc(_metadata={"id": str(agent["id"])})
    with pytest.raises(ImportRefused) as refused:
        apply_import(pg_conn, EDITOR, doc, {"review_token": token})
    assert refused.value.body["error"] == "import_review_stale"
    assert AgentsRepository(pg_conn).get(str(agent["id"]), EDITOR)["name"] == "Live"

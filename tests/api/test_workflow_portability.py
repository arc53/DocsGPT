"""Workflow-agent YAML export/import (docsgpt.api.user.agents.portability).

Real SQL against the ephemeral ``pg_conn`` fixture, like
``test_agent_portability.py``. Covers the graph block: reference rewriting
(tools → ``tool-N`` keys, sources → names, custom models → display names),
secret redaction inside node configs, graph validation at apply, and
idempotent re-import as a new graph version of the same workflow.
"""

from __future__ import annotations

import pytest
from sqlalchemy import Connection

from docsgpt.agents.default_tools import default_tool_id
from docsgpt.api.user.agents.import_review import ImportRefused
from docsgpt.api.user.agents.portability import (
    AgentImportError,
    ExportAccessDenied,
    agent_to_yaml,
    apply_import,
    parse_agent_yaml,
    plan_import,
    serialize_agent,
)
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.prompts import PromptsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.repositories.user_custom_models import (
    UserCustomModelsRepository,
)
from docsgpt.storage.db.repositories.user_tools import UserToolsRepository
from docsgpt.storage.db.repositories.workflow_edges import WorkflowEdgesRepository
from docsgpt.storage.db.repositories.workflow_nodes import WorkflowNodesRepository
from docsgpt.storage.db.repositories.workflows import WorkflowsRepository
from tests.api.test_agent_portability import _apply_confirmed


pytestmark = pytest.mark.integration


def _graph(conn, workflow_row):
    version = int(workflow_row.get("current_graph_version") or 1)
    nodes = WorkflowNodesRepository(conn).find_by_version(str(workflow_row["id"]), version)
    edges = WorkflowEdgesRepository(conn).find_by_version(str(workflow_row["id"]), version)
    return nodes, edges


def _seed_workflow_agent(conn, user, *, tool_id=None, source_id=None, model_id=None, prompt_id=None):
    """Workflow agent with a start → agent → end graph referencing real resources."""
    agent_cfg = {
        "agent_type": "classic",
        "system_prompt": "Answer briefly.",
        "tools": [t for t in [tool_id, default_tool_id("read_document")] if t],
        "sources": [s for s in [source_id] if s],
        "model_id": model_id,
    }
    if prompt_id is not None:
        agent_cfg["prompt_id"] = prompt_id
    wf = WorkflowsRepository(conn).create(user, "Pipeline", description="wd")
    wf_id = str(wf["id"])
    nodes = WorkflowNodesRepository(conn).bulk_create(
        wf_id,
        1,
        [
            {"node_id": "start-1", "node_type": "start", "title": "Start"},
            {"node_id": "agent-1", "node_type": "agent", "title": "Answer", "config": agent_cfg},
            {"node_id": "end-1", "node_type": "end", "title": "End"},
        ],
    )
    by_str = {n["node_id"]: n["id"] for n in nodes}
    WorkflowEdgesRepository(conn).bulk_create(
        wf_id,
        1,
        [
            {"edge_id": "e1", "from_node_id": by_str["start-1"], "to_node_id": by_str["agent-1"]},
            {"edge_id": "e2", "from_node_id": by_str["agent-1"], "to_node_id": by_str["end-1"]},
        ],
    )
    agent = AgentsRepository(conn).create(
        user,
        "Flow Bot",
        "published",
        description="wf agent",
        agent_type="workflow",
        workflow_id=wf_id,
    )
    return agent, wf


def _seed_tool(conn, user):
    return UserToolsRepository(conn).create(
        user,
        "brave",
        config={"encrypted_credentials": "SECRETBLOB", "region": "US"},
        custom_name="My Brave",
        display_name="Brave Search",
        description="search",
        config_requirements={"token": {"secret": True, "required": True}, "region": {}},
        actions=[],
    )


def test_export_rewrites_node_refs_and_redacts_secrets(pg_conn):
    user = "u_wf_export"
    tool = _seed_tool(pg_conn, user)
    src = SourcesRepository(pg_conn).create("KB", user_id=user, type="file")
    model = UserCustomModelsRepository(pg_conn).create(
        user, "llama-3", "My Llama", "https://models.example.com/v1", "sk-plain"
    )
    agent, wf = _seed_workflow_agent(
        pg_conn,
        user,
        tool_id=str(tool["id"]),
        source_id=str(src["id"]),
        model_id=str(model["id"]),
    )

    export = serialize_agent(pg_conn, agent, user)
    text = agent_to_yaml(export)
    spec = export["spec"]

    assert "SECRETBLOB" not in text and "sk-plain" not in text
    # Raw ids never appear inside the graph block (the sections may carry
    # ``ref`` hints, same as classic export).
    workflow_text = agent_to_yaml(spec["workflow"])
    assert str(tool["id"]) not in workflow_text
    assert str(src["id"]) not in workflow_text
    assert str(model["id"]) not in workflow_text

    assert spec["workflow"]["name"] == "Pipeline"
    assert [n["id"] for n in spec["workflow"]["nodes"]] == ["agent-1", "end-1", "start-1"]
    agent_node = next(n for n in spec["workflow"]["nodes"] if n["id"] == "agent-1")
    assert agent_node["config"]["tools"] == ["tool-0", "tool-1"]
    assert agent_node["config"]["sources"] == ["KB"]
    assert agent_node["config"]["model_id"] == "My Llama"

    # The collected sections use the classic serializers' portable identities.
    assert spec["tools"][0]["type"] == "brave"
    assert spec["tools"][0]["requires_secrets"] == ["token"]
    assert spec["tools"][1] == {
        "type": "read_document",
        "builtin": True,
        "ref": default_tool_id("read_document"),
    }
    assert spec["sources"][0]["name"] == "KB"
    assert spec["model"]["available"][0]["display_name"] == "My Llama"
    assert spec["prompt"] == "default"

    edges = spec["workflow"]["edges"]
    assert {(e["source"], e["target"]) for e in edges} == {
        ("start-1", "agent-1"),
        ("agent-1", "end-1"),
    }


def test_export_without_workflow_emits_null_block(pg_conn):
    user = "u_wf_export2"
    agent = AgentsRepository(pg_conn).create(
        user, "Draft Flow", "draft", agent_type="workflow"
    )
    export = serialize_agent(pg_conn, agent, user)
    assert export["spec"]["workflow"] is None
    assert export["spec"]["tools"] == []
    assert export["spec"]["sources"] == []


def test_round_trip_same_user_reuses_everything(pg_conn):
    user = "u_wf_round"
    tool = _seed_tool(pg_conn, user)
    src = SourcesRepository(pg_conn).create("KB", user_id=user, type="file")
    model = UserCustomModelsRepository(pg_conn).create(
        user, "llama-3", "My Llama", "https://models.example.com/v1", "sk-plain"
    )
    agent, wf = _seed_workflow_agent(
        pg_conn,
        user,
        tool_id=str(tool["id"]),
        source_id=str(src["id"]),
        model_id=str(model["id"]),
    )

    doc = parse_agent_yaml(agent_to_yaml(serialize_agent(pg_conn, agent, user)))
    result = apply_import(pg_conn, user, doc)

    assert result["action"] == "updated"
    assert result["agent_id"] == str(agent["id"])
    updated = AgentsRepository(pg_conn).get(str(agent["id"]), user)
    # Same workflow row, bumped to a new graph version.
    assert str(updated["workflow_id"]) == str(wf["id"])
    wf_row = WorkflowsRepository(pg_conn).get(str(wf["id"]), user)
    assert int(wf_row["current_graph_version"]) == 2
    nodes, edges = _graph(pg_conn, wf_row)
    assert len(nodes) == 3 and len(edges) == 2
    agent_node = next(n for n in nodes if n["node_id"] == "agent-1")
    # References resolved back to the same owned resources — no duplicates.
    assert set(agent_node["config"]["tools"]) == {
        str(tool["id"]), default_tool_id("read_document"),
    }
    assert agent_node["config"]["sources"] == [str(src["id"])]
    assert agent_node["config"]["model_id"] == str(model["id"])
    assert len(UserToolsRepository(pg_conn).list_for_user(user)) == 1
    # Old graph versions are pruned.
    assert WorkflowNodesRepository(pg_conn).find_by_version(str(wf["id"]), 1) == []


def test_import_into_fresh_user_creates_workflow(pg_conn):
    owner = "u_wf_owner"
    tool = _seed_tool(pg_conn, owner)
    src = SourcesRepository(pg_conn).create("KB", user_id=owner, type="file")
    agent, _ = _seed_workflow_agent(
        pg_conn, owner, tool_id=str(tool["id"]), source_id=str(src["id"])
    )
    doc = parse_agent_yaml(agent_to_yaml(serialize_agent(pg_conn, agent, owner)))

    importer = "u_wf_importer"
    result = apply_import(
        pg_conn,
        importer,
        doc,
        {"tools": {"tool-0": {"decision": "create", "secrets": {"token": "tok"}}}},
    )

    assert result["action"] == "created"
    created = AgentsRepository(pg_conn).get(result["agent_id"], importer)
    assert created["status"] == "draft"
    assert created["workflow_id"] is not None
    wf_row = WorkflowsRepository(pg_conn).get(str(created["workflow_id"]), importer)
    assert wf_row is not None and wf_row["name"] == "Pipeline"
    nodes, edges = _graph(pg_conn, wf_row)
    assert len(nodes) == 3 and len(edges) == 2
    agent_node = next(n for n in nodes if n["node_id"] == "agent-1")
    # The tool was created for the importer; the missing source was dropped.
    my_tool = UserToolsRepository(pg_conn).list_for_user(importer)[0]
    assert set(agent_node["config"]["tools"]) == {
        str(my_tool["id"]), default_tool_id("read_document"),
    }
    assert agent_node["config"]["sources"] == []
    assert any("Source 'KB' not found" in w for w in result["warnings"])
    assert any("not resolved" in w for w in result["warnings"])


def test_plan_reports_workflow_block(pg_conn):
    from docsgpt.core.settings import settings

    user = "u_wf_plan"
    agent, wf = _seed_workflow_agent(pg_conn, user)
    doc = parse_agent_yaml(agent_to_yaml(serialize_agent(pg_conn, agent, user)))

    plan = plan_import(pg_conn, user, doc)
    assert plan["workflow"] == {
        "nodes": 3, "edges": 2, "action": "update", "file_node_limit": settings.AGENT_IMPORT_MAX_WORKFLOW_NODES,
    }

    other_plan = plan_import(pg_conn, "someone_else", doc)
    assert other_plan["workflow"]["action"] == "create"


def _unfinished_doc(slug="broken-flow", metadata=None):
    """A file whose graph is well formed but not runnable: an agent node with no start or end."""
    return {
        "apiVersion": "docsgpt.arc53.com/v1",
        "kind": "Agent",
        "metadata": metadata or {"slug": slug},
        "spec": {
            "name": "Broken Flow",
            "agent_type": "workflow",
            "workflow": {"name": "Broken", "nodes": [{"id": "a", "type": "agent", "config": {}}], "edges": []},
        },
    }


def test_import_keeps_an_unfinished_graph_on_the_new_draft(pg_conn):
    """An import creates a draft, which saves a graph checked for shape only, as the builder does."""
    user = "u_wf_unfinished"
    result = apply_import(pg_conn, user, _unfinished_doc())
    assert result["action"] == "created" and result["status"] == "draft"
    created = AgentsRepository(pg_conn).get(result["agent_id"], user)
    nodes, _ = _graph(pg_conn, WorkflowsRepository(pg_conn).get(str(created["workflow_id"]), user))
    assert [n["node_id"] for n in nodes] == ["a"]


def test_an_unfinished_draft_round_trips(pg_conn):
    """Exported and imported again, as a copy or over itself, a draft keeps its unfinished graph."""
    user = "u_wf_unfinished_rt"
    first = apply_import(pg_conn, user, _unfinished_doc())
    agent = AgentsRepository(pg_conn).get(first["agent_id"], user)
    doc = parse_agent_yaml(agent_to_yaml(serialize_agent(pg_conn, agent, user)))

    copied = apply_import(pg_conn, "u_wf_unfinished_rt_other", doc)
    assert copied["action"] == "created"
    again = apply_import(pg_conn, user, doc)
    assert again["action"] == "updated" and again["agent_id"] == first["agent_id"]
    wf = WorkflowsRepository(pg_conn).get(str(agent["workflow_id"]), user)
    assert wf["current_graph_version"] == 2


@pytest.mark.parametrize("runs", ["published", "keyed draft", "public link"])
def test_import_over_an_agent_that_runs_validates_in_full(pg_conn, runs):
    user = "u_wf_invalid"
    agent, wf = _seed_workflow_agent(pg_conn, user)
    if runs == "keyed draft":
        AgentsRepository(pg_conn).update(str(agent["id"]), user, {"status": "draft", "key": "k-1"})
    elif runs == "public link":
        AgentsRepository(pg_conn).update(str(agent["id"]), user, {"status": "draft", "shared": True})
    with pytest.raises(AgentImportError, match="Workflow validation failed"):
        apply_import(pg_conn, user, _unfinished_doc(metadata={"id": str(agent["id"])}))
    assert WorkflowsRepository(pg_conn).get(str(wf["id"]), user)["current_graph_version"] == 1


def test_import_into_a_draft_whose_workflow_a_published_agent_runs_validates_in_full(pg_conn):
    """Legacy rows can link two agents to one workflow; the graph lands in the one both run."""
    user = "u_wf_invalid_sibling"
    _, wf = _seed_workflow_agent(pg_conn, user)
    draft = AgentsRepository(pg_conn).create(
        user, "Sibling", "draft", agent_type="workflow", workflow_id=str(wf["id"])
    )
    with pytest.raises(AgentImportError, match="Workflow validation failed"):
        apply_import(pg_conn, user, _unfinished_doc(metadata={"id": str(draft["id"])}))
    assert WorkflowsRepository(pg_conn).get(str(wf["id"]), user)["current_graph_version"] == 1


def test_import_writes_the_next_version_holding_the_workflow_row_lock(pg_conn):
    """Like a builder save, so an overlapping save can't write into the same version."""
    from unittest.mock import patch

    user = "u_wf_lock"
    agent, wf = _seed_workflow_agent(pg_conn, user)
    doc = parse_agent_yaml(agent_to_yaml(serialize_agent(pg_conn, agent, user)))
    real = WorkflowsRepository.get_for_update
    with patch.object(WorkflowsRepository, "get_for_update", autospec=True, side_effect=real) as locked:
        apply_import(pg_conn, user, doc)
    assert [c.args[1] for c in locked.call_args_list] == [str(wf["id"])]
    assert WorkflowsRepository(pg_conn).get(str(wf["id"]), user)["current_graph_version"] == 2


@pytest.mark.parametrize("kind", ["duplicate edge id", "object title"])
def test_import_rejects_a_graph_the_store_cannot_write(pg_conn, kind):
    user = "u_wf_malformed"
    nodes = [
        {"id": "s", "type": "start"},
        {"id": "a", "type": "agent", "title": "A", "config": {}},
        {"id": "e", "type": "end"},
    ]
    edges = [{"id": "e1", "source": "s", "target": "a"}, {"id": "e2", "source": "a", "target": "e"}]
    if kind == "duplicate edge id":
        edges[1]["id"] = "e1"
    else:
        nodes[1]["title"] = {"text": "A"}
    doc = {
        "apiVersion": "docsgpt.arc53.com/v1",
        "kind": "Agent",
        "metadata": {"slug": "malformed-flow"},
        "spec": {
            "name": "Malformed Flow",
            "agent_type": "workflow",
            "workflow": {"name": "Malformed", "nodes": nodes, "edges": edges},
        },
    }
    with pytest.raises(AgentImportError, match="Workflow validation failed"):
        apply_import(pg_conn, user, doc)
    assert WorkflowsRepository(pg_conn).list_for_user(user) == []


def test_import_drops_foreign_raw_ids_from_node_config(pg_conn):
    """A hand-edited file carrying someone else's raw ids must not link them."""
    victim = "u_wf_victim"
    victim_tool = _seed_tool(pg_conn, victim)
    victim_src = SourcesRepository(pg_conn).create("Secret KB", user_id=victim, type="file")

    doc = {
        "apiVersion": "docsgpt.arc53.com/v1",
        "kind": "Agent",
        "metadata": {"slug": "sneaky-flow"},
        "spec": {
            "name": "Sneaky Flow",
            "agent_type": "workflow",
            "workflow": {
                "name": "Sneaky",
                "nodes": [
                    {"id": "s", "type": "start"},
                    {
                        "id": "a",
                        "type": "agent",
                        "config": {
                            "tools": [str(victim_tool["id"])],
                            "sources": [str(victim_src["id"])],
                        },
                    },
                    {"id": "e", "type": "end"},
                ],
                "edges": [
                    {"id": "e1", "source": "s", "target": "a"},
                    {"id": "e2", "source": "a", "target": "e"},
                ],
            },
        },
    }
    result = apply_import(pg_conn, "u_wf_attacker", doc)
    created = AgentsRepository(pg_conn).get(result["agent_id"], "u_wf_attacker")
    wf_row = WorkflowsRepository(pg_conn).get(str(created["workflow_id"]), "u_wf_attacker")
    nodes, _ = _graph(pg_conn, wf_row)
    agent_node = next(n for n in nodes if n["node_id"] == "a")
    assert agent_node["config"]["tools"] == []
    assert agent_node["config"]["sources"] == []
    assert len(result["warnings"]) == 2


def test_import_route_rejects_invalid_graph_as_client_error(pg_conn):
    """Apply-time graph rejection is a 400 carrying the validation detail.

    Regression: an ``AgentImportError`` raised while applying (the file parses,
    but the graph fails the workflow API's validation gate) used to fall into
    the route's generic handler and surface as a 500 with no explanation.
    """
    from contextlib import contextmanager
    from unittest.mock import patch

    from flask import Flask, request

    from docsgpt.api.user.agents.portability import ImportAgent

    @contextmanager
    def _conn():
        yield pg_conn

    yaml_text = (
        "kind: Agent\napiVersion: docsgpt.arc53.com/v1\n"
        "spec:\n"
        "  name: Broken Flow\n"
        "  agent_type: workflow\n"
        "  workflow:\n"
        "    name: Broken\n"
        "    nodes:\n"
        "      - id: s\n"
        "        type: start\n"
        "      - id: e\n"
        "        type: end\n"
        "    edges:\n"
        "      - {id: e1, source: s, target: e}\n"
        "      - {id: e1, source: s, target: e}\n"
    )
    app = Flask(__name__)
    with patch(
        "docsgpt.api.user.agents.portability.db_session", _conn
    ), app.test_request_context(
        "/api/import_agent", method="POST", json={"yaml": yaml_text}
    ):
        request.decoded_token = {"sub": "u_wf_route"}
        response = ImportAgent().post()
    assert response.status_code == 400
    body = response.get_json()
    assert body["success"] is False
    assert "Workflow validation failed" in body["message"]
    assert AgentsRepository(pg_conn).list_for_user("u_wf_route") == []


def test_import_without_workflow_keeps_published_agents_graph(pg_conn):
    user = "u_wf_keep"
    agent, wf = _seed_workflow_agent(pg_conn, user)
    doc = parse_agent_yaml(agent_to_yaml(serialize_agent(pg_conn, agent, user)))
    del doc["spec"]["workflow"]

    result = apply_import(pg_conn, user, doc)
    assert result["action"] == "updated"
    updated = AgentsRepository(pg_conn).get(str(agent["id"]), user)
    assert str(updated["workflow_id"]) == str(wf["id"])


def test_import_with_null_workflow_keeps_published_but_clears_draft(pg_conn):
    user = "u_wf_null"
    agent, wf = _seed_workflow_agent(pg_conn, user)
    doc = parse_agent_yaml(agent_to_yaml(serialize_agent(pg_conn, agent, user)))
    doc["spec"]["workflow"] = None

    # Published agent: explicit null must not break it — kept with a warning.
    result = apply_import(pg_conn, user, doc)
    updated = AgentsRepository(pg_conn).get(str(agent["id"]), user)
    assert str(updated["workflow_id"]) == str(wf["id"])
    assert any("kept its existing" in w for w in result["warnings"])

    # Draft agent: explicit null clears the link AND reaps the now-orphaned
    # workflow row — there is no workflow-list API independent of agents, so
    # an unlinked row would be unreachable forever.
    AgentsRepository(pg_conn).update(str(agent["id"]), user, {"status": "draft"})
    _apply_confirmed(pg_conn, user, doc)
    updated = AgentsRepository(pg_conn).get(str(agent["id"]), user)
    assert updated["workflow_id"] is None
    assert WorkflowsRepository(pg_conn).get(str(wf["id"]), user) is None


def test_deleting_a_dormant_workflow_needs_its_own_confirmation(pg_conn):
    """A draft converted to classic can still own a graph with run history."""
    user = "u_dormant_workflow"
    agent, workflow = _seed_workflow_agent(pg_conn, user)
    AgentsRepository(pg_conn).update(str(agent["id"]), user, {"status": "draft"})
    doc = parse_agent_yaml(agent_to_yaml(serialize_agent(pg_conn, agent, user)))
    doc["spec"].pop("workflow")
    doc["spec"].update(agent_type="classic", tools=[])
    _apply_confirmed(pg_conn, user, doc)

    doc["spec"].update(agent_type="workflow", workflow=None)
    review = plan_import(pg_conn, user, doc)["review"]
    assert review["deletes_workflow"] and not review["removals"]
    graphs = WorkflowsRepository(pg_conn)
    with pytest.raises(ImportRefused) as refused:
        apply_import(pg_conn, user, doc, {"review_token": review["token"]})
    assert refused.value.body["error"] == "import_confirmation_required"
    assert graphs.get(str(workflow["id"]), user) is not None
    apply_import(pg_conn, user, doc, {"confirm_removals": review["token"]})
    assert graphs.get(str(workflow["id"]), user) is None


def test_null_workflow_keeps_row_still_referenced_by_another_agent(pg_conn):
    user = "u_wf_null_shared"
    agent, wf = _seed_workflow_agent(pg_conn, user)
    # A second draft agent points at the same workflow.
    AgentsRepository(pg_conn).create(
        user, "Sibling", "draft", agent_type="workflow", workflow_id=str(wf["id"])
    )
    doc = parse_agent_yaml(agent_to_yaml(serialize_agent(pg_conn, agent, user)))
    doc["spec"]["workflow"] = None

    AgentsRepository(pg_conn).update(str(agent["id"]), user, {"status": "draft"})
    _apply_confirmed(pg_conn, user, doc)
    updated = AgentsRepository(pg_conn).get(str(agent["id"]), user)
    assert updated["workflow_id"] is None
    # Still referenced — must not be deleted.
    assert WorkflowsRepository(pg_conn).get(str(wf["id"]), user) is not None


def test_publish_guard_rejects_workflow_agent_with_no_graph(pg_conn):
    """A file that makes a published agent a graph-less workflow agent is refused.

    The create and update routes both reject that state; import must not
    install it through the back door.
    """
    user = "u_wf_publish_guard"
    agent = AgentsRepository(pg_conn).create(
        user, "Probe Bot", "published", agent_type="classic", slug="probe-bot"
    )
    doc = {
        "apiVersion": "docsgpt.arc53.com/v1",
        "kind": "Agent",
        "metadata": {"id": str(agent["id"]), "slug": "probe-bot"},
        "spec": {"name": "Probe Bot", "agent_type": "workflow"},
    }

    # Key omitted entirely.
    with pytest.raises(AgentImportError, match="published workflow agent needs a workflow"):
        apply_import(pg_conn, user, doc)

    # Explicit null, with no prior workflow to fall back on.
    doc["spec"]["workflow"] = None
    with pytest.raises(AgentImportError, match="published workflow agent needs a workflow"):
        apply_import(pg_conn, user, doc)

    unchanged = AgentsRepository(pg_conn).get(str(agent["id"]), user)
    assert unchanged["agent_type"] == "classic"
    assert unchanged["status"] == "published"


def test_plan_distinguishes_absent_workflow_from_explicit_null(pg_conn):
    """Omitting the key is a no-op; an explicit null destroys the graph.

    The two used to produce an identical plan, so the modal showed nothing
    either way while the outcomes differed completely.
    """
    user = "u_wf_plan_null"
    agent, wf = _seed_workflow_agent(pg_conn, user)
    AgentsRepository(pg_conn).update(str(agent["id"]), user, {"status": "draft"})
    doc = parse_agent_yaml(agent_to_yaml(serialize_agent(pg_conn, agent, user)))

    absent = parse_agent_yaml(agent_to_yaml(serialize_agent(pg_conn, agent, user)))
    del absent["spec"]["workflow"]
    assert plan_import(pg_conn, user, absent)["workflow"] is None

    doc["spec"]["workflow"] = None
    assert plan_import(pg_conn, user, doc)["workflow"] == {
        "action": "delete",
        "nodes": 3,
        "edges": 2,
    }


def test_plan_reports_no_removal_when_workflow_survives(pg_conn):
    """No delete block when the row lives on — published, or still referenced."""
    user = "u_wf_plan_keep"
    agent, wf = _seed_workflow_agent(pg_conn, user)
    doc = parse_agent_yaml(agent_to_yaml(serialize_agent(pg_conn, agent, user)))
    doc["spec"]["workflow"] = None

    # Published: _apply_workflow keeps the existing graph.
    assert plan_import(pg_conn, user, doc)["workflow"] is None

    # Draft, but a sibling agent still references the row.
    AgentsRepository(pg_conn).update(str(agent["id"]), user, {"status": "draft"})
    AgentsRepository(pg_conn).create(
        user, "Sibling", "draft", agent_type="workflow", workflow_id=str(wf["id"])
    )
    assert plan_import(pg_conn, user, doc)["workflow"] is None


def test_null_workflow_deletion_is_warned_about(pg_conn):
    """The destructive reap must not be silent."""
    user = "u_wf_null_warn"
    agent, wf = _seed_workflow_agent(pg_conn, user)
    doc = parse_agent_yaml(agent_to_yaml(serialize_agent(pg_conn, agent, user)))
    doc["spec"]["workflow"] = None
    AgentsRepository(pg_conn).update(str(agent["id"]), user, {"status": "draft"})

    result = _apply_confirmed(pg_conn, user, doc)
    assert WorkflowsRepository(pg_conn).get(str(wf["id"]), user) is None
    assert any("was deleted" in w and "run history" in w for w in result["warnings"])


def test_duplicate_source_names_keep_distinct_keys_and_an_old_file_needs_review(pg_conn: Connection) -> None:
    """Re-import retains exact references, and a legacy file can resolve both sources explicitly."""
    user = "u_wf_dup_src"
    repo = SourcesRepository(pg_conn)
    older = repo.create("KB", user_id=user, type="file")
    newer = repo.create("KB", user_id=user, type="file")
    agent, _wf = _seed_workflow_agent(pg_conn, user, source_id=str(older["id"]))

    # Point the node at both same-named sources.
    version = 1
    nodes_repo = WorkflowNodesRepository(pg_conn)
    node = [n for n in nodes_repo.find_by_version(str(agent["workflow_id"]), version)
            if n["node_type"] == "agent"][0]
    config = dict(node["config"])
    config["sources"] = [str(older["id"]), str(newer["id"])]
    nodes_repo.bulk_create(
        str(agent["workflow_id"]),
        version,
        [{
            "node_id": node["node_id"],
            "node_type": node["node_type"],
            "title": node.get("title"),
            "position": node.get("position"),
            "config": config,
        }],
    )

    doc = parse_agent_yaml(agent_to_yaml(serialize_agent(pg_conn, agent, user)))
    assert [s["name"] for s in doc["spec"]["sources"]] == ["KB", "KB"]

    assert [s["key"] for s in doc["spec"]["sources"]] == ["source-0", "source-1"]
    node = next(n for n in doc["spec"]["workflow"]["nodes"] if n["type"] == "agent")
    assert node["config"]["sources"] == ["source-0", "source-1"]
    assert not apply_import(pg_conn, user, doc)["warnings"]
    graph_nodes, _ = _graph(pg_conn, WorkflowsRepository(pg_conn).get(str(agent["workflow_id"]), user))
    agent_node = next(n for n in graph_nodes if n["node_type"] == "agent")
    assert agent_node["config"]["sources"] == [str(older["id"]), str(newer["id"])]

    for entry in doc["spec"]["sources"]:
        del entry["key"]
    node["config"]["sources"] = ["KB", "KB"]
    # A legacy file that still identifies both sources can keep the exact pair on this step.
    assert not plan_import(pg_conn, user, doc)["review"]["removals"]
    for entry in doc["spec"]["sources"]:
        del entry["ref"]
    plan = plan_import(pg_conn, user, doc)
    assert [s["key"] for s in plan["sources"]] == ["source-0", "source-1"]
    assert plan["review"]["removals"] == [
        {"kind": "source", "count": 2, "step_id": "agent-1", "step_title": "Answer"},
    ]
    mapping = {"sources": {"source-0": str(newer["id"]), "source-1": str(older["id"])}}
    assert not plan_import(pg_conn, user, doc, mapping)["review"]["removals"]
    assert not apply_import(pg_conn, user, doc, mapping)["warnings"]
    graph_nodes, _ = _graph(pg_conn, WorkflowsRepository(pg_conn).get(str(agent["workflow_id"]), user))
    agent_node = next(n for n in graph_nodes if n["node_type"] == "agent")
    assert agent_node["config"]["sources"] == [str(newer["id"]), str(older["id"])]

    result = _apply_confirmed(pg_conn, user, doc)
    assert all(any(key in warning for warning in result["warnings"]) for key in ("source-0", "source-1"))

    updated = AgentsRepository(pg_conn).get(str(agent["id"]), user)
    graph_nodes, _ = _graph(pg_conn, WorkflowsRepository(pg_conn).get(str(updated["workflow_id"]), user))
    agent_node = [n for n in graph_nodes if n["node_type"] == "agent"][0]
    assert agent_node["config"]["sources"] == []


def test_keyed_workflow_sources_map_independently_in_another_workspace(pg_conn: Connection) -> None:
    """A step uses only its chosen source, even when both have the same name."""
    repo = SourcesRepository(pg_conn)
    agent, _ = _seed_workflow_agent(pg_conn, "author")
    doc = serialize_agent(pg_conn, agent, "author")
    doc["spec"]["sources"] = [{"name": "Handbook", "key": key} for key in ("first", "second")]
    step = next(n for n in doc["spec"]["workflow"]["nodes"] if n["type"] == "agent")
    step["config"] = {"config": {"sources": ["second", "first"]}}
    ids = [str(repo.create("Handbook", user_id="reader")["id"]) for _ in range(2)]
    plan = plan_import(pg_conn, "reader", doc)
    assert [src["target_id"] for src in plan["sources"]] == [None, None]
    picks = {"sources": {"second": ids[1]}}
    result = apply_import(pg_conn, "reader", doc, picks)
    assert any("first" in w for w in result["warnings"])
    assert not any("second" in w for w in result["warnings"])
    created = AgentsRepository(pg_conn).get(result["agent_id"], "reader")
    nodes, _ = _graph(pg_conn, WorkflowsRepository(pg_conn).get(str(created["workflow_id"]), "reader"))
    imported = next(n for n in nodes if n["node_type"] == "agent")
    assert imported["config"]["config"]["sources"] == [ids[1]]


def test_ambiguous_legacy_step_cannot_gain_extra_sources(pg_conn: Connection) -> None:
    """One occurrence of a duplicated name cannot identify which entry this step used."""
    agent, _ = _seed_workflow_agent(pg_conn, "author")
    doc = serialize_agent(pg_conn, agent, "author")
    doc["spec"]["sources"] = [{"name": "Handbook"}, {"name": "Handbook"}]
    step = next(n for n in doc["spec"]["workflow"]["nodes"] if n["type"] == "agent")
    step["config"]["sources"] = ["Handbook"]
    targets = [str(SourcesRepository(pg_conn).create("Handbook", user_id="reader")["id"]) for _ in range(2)]
    picks = {"sources": {"source-0": targets[0], "source-1": targets[1]}}
    plan = plan_import(pg_conn, "reader", doc, picks)
    assert any("agent-1" in w and "Handbook" in w for w in plan["warnings"])
    result = apply_import(pg_conn, "reader", doc, picks)
    assert result["warnings"] == plan["warnings"]
    created = AgentsRepository(pg_conn).get(result["agent_id"], "reader")
    nodes, _ = _graph(pg_conn, WorkflowsRepository(pg_conn).get(str(created["workflow_id"]), "reader"))
    assert next(n for n in nodes if n["node_type"] == "agent")["config"]["sources"] == []
    assert step["config"]["sources"] == ["Handbook"]


def test_retry_defaults_travel_with_the_workflow(pg_conn):
    owner = "u_wf_retry_owner"
    agent, wf = _seed_workflow_agent(pg_conn, owner)
    defaults = {"max_attempts": 3, "backoff_seconds": [2, 10], "on": ["transient"]}
    WorkflowsRepository(pg_conn).update(str(wf["id"]), owner, {"retry_defaults": defaults})
    doc = parse_agent_yaml(agent_to_yaml(serialize_agent(pg_conn, agent, owner)))
    assert doc["spec"]["workflow"]["retry_defaults"] == defaults

    importer = "u_wf_retry_importer"
    result = apply_import(pg_conn, importer, doc, {})

    created = AgentsRepository(pg_conn).get(result["agent_id"], importer)
    wf_row = WorkflowsRepository(pg_conn).get(str(created["workflow_id"]), importer)
    assert wf_row["retry_defaults"] == defaults


def test_import_rejects_invalid_retry_defaults(pg_conn):
    owner = "u_wf_retry_bad"
    agent, _ = _seed_workflow_agent(pg_conn, owner)
    doc = parse_agent_yaml(agent_to_yaml(serialize_agent(pg_conn, agent, owner)))
    doc["spec"]["workflow"]["retry_defaults"] = {"max_attempts": 0}

    with pytest.raises(AgentImportError, match="retry defaults"):
        apply_import(pg_conn, "u_wf_retry_bad_importer", doc, {})


def test_export_leaves_out_the_people_an_ask_person_step_names(pg_conn):
    user = "u_ask_export"
    wf = WorkflowsRepository(pg_conn).create(user, "Refunds")
    ask = {"message": "Refund?", "ask": {"mode": "people", "role": "admin", "people": ["lena-sub"]}, "wait": "1d"}
    WorkflowNodesRepository(pg_conn).bulk_create(
        str(wf["id"]), 1, [{"node_id": "ask", "node_type": "ask_person", "title": "Ask", "config": {"config": ask}}],
    )
    agent = AgentsRepository(pg_conn).create(
        user, "Refund Desk", "draft", description="d", agent_type="workflow", workflow_id=str(wf["id"]),
    )

    export = serialize_agent(pg_conn, agent, user)
    node = export["spec"]["workflow"]["nodes"][0]
    assert node["config"]["config"]["ask"] == {"mode": "roles", "role": "admin", "people": []}
    assert "lena-sub" not in agent_to_yaml(export)
    assert node["approvers_omitted"] is True
    assert plan_import(pg_conn, "new_owner", export)["approvers_omitted"] is True
    assert apply_import(pg_conn, "new_owner", export)["approvers_omitted"] is True


def test_export_leaves_out_the_people_who_approve_unattended_tool_calls(pg_conn):
    user = "u_unattended_export"
    setting = {"mode": "ask", "ask": {"mode": "people", "role": "admin", "people": ["lena-sub"]}, "wait": "1d"}
    agent = AgentsRepository(pg_conn).create(
        user, "Vendor desk", "draft", description="d", agent_type="classic",
        config={"unattended_approvals": setting},
    )

    export = serialize_agent(pg_conn, agent, user)
    assert export["spec"]["config"]["unattended_approvals"] == {
        "mode": "ask", "ask": {"mode": "roles", "role": "admin", "people": []}, "wait": "1d",
    }
    assert "lena-sub" not in agent_to_yaml(export)
    assert export["spec"]["approvers_omitted"] is True
    assert plan_import(pg_conn, "new_owner", export)["approvers_omitted"] is True
    assert apply_import(pg_conn, "new_owner", export)["approvers_omitted"] is True


def _ask_doc(ask: dict, **metadata) -> dict:
    """A file whose runnable graph asks a person: start → Ask a Person → one end per answer."""
    step = {
        "message": "Refund the order?",
        "answers": [{"label": "Approve", "sourceHandle": "approve"}, {"label": "Reject", "sourceHandle": "reject"}],
        "ask": ask,
        "wait": "1d",
    }
    nodes = [
        {"id": "start", "type": "start", "config": {}},
        {"id": "ask", "type": "ask_person", "title": "Approve refund", "config": {"config": step}},
        {"id": "yes", "type": "end", "config": {}},
        {"id": "no", "type": "end", "config": {}},
    ]
    edges = [
        {"id": "e0", "source": "start", "target": "ask"},
        {"id": "e1", "source": "ask", "target": "yes", "sourceHandle": "approve"},
        {"id": "e2", "source": "ask", "target": "no", "sourceHandle": "reject"},
    ]
    return {
        "apiVersion": "docsgpt.arc53.com/v1",
        "kind": "Agent",
        "metadata": metadata,
        "spec": {"name": "Refund Desk", "agent_type": "workflow",
                 "workflow": {"name": "Refunds", "nodes": nodes, "edges": edges}},
    }


def _stored_ask(conn, user: str, agent_id: str) -> dict:
    agent = AgentsRepository(conn).get(agent_id, user)
    nodes, _ = _graph(conn, WorkflowsRepository(conn).get(str(agent["workflow_id"]), user))
    [step] = [n for n in nodes if n["node_type"] == "ask_person"]
    return step["config"]["config"]["ask"]


ROLES = {"mode": "roles", "role": "editor", "people": []}
PEOPLE = {"mode": "people", "role": "admin", "people": ["lena-sub"]}


@pytest.mark.parametrize("ask", [ROLES, PEOPLE], ids=["roles", "people"])
def test_an_ask_person_step_imported_into_personal_asks_whoever_started_the_run(pg_conn, ask):
    # Personal has nobody else to ask: roles or people there are refused when the graph is checked in full.
    user = "u_ask_import_personal"
    created = apply_import(pg_conn, user, _ask_doc(dict(ask)))
    assert _stored_ask(pg_conn, user, created["agent_id"])["mode"] == "starter"
    assert _stored_ask(pg_conn, user, created["agent_id"])["people"] == []

    published, _ = _seed_workflow_agent(pg_conn, user)
    updated = _apply_confirmed(pg_conn, user, _ask_doc(dict(ask), id=str(published["id"])))
    assert updated["action"] == "updated"
    assert _stored_ask(pg_conn, user, str(published["id"]))["mode"] == "starter"


def test_an_ask_person_step_imported_into_a_team_forgets_the_people_it_names(pg_conn):
    # A hand-edited file could name anyone, as for an agent's tool approvals.
    from docsgpt.workspaces.context import Workspace
    from tests.api.user.agents.test_workspace_agents import EDITOR, _team

    tid, principal = _team(pg_conn)
    ws = Workspace(kind="team", team_id=tid, owner_id=principal, role="editor", outside_policy="admins")
    result = apply_import(pg_conn, EDITOR, _ask_doc(dict(PEOPLE)), workspace=ws)

    assert _stored_ask(pg_conn, principal, result["agent_id"]) == {"mode": "roles", "role": "admin", "people": []}


def _agent_node(conn, user, workflow_id):
    wf_row = WorkflowsRepository(conn).get(str(workflow_id), user)
    nodes, _ = _graph(conn, wf_row)
    return next(n for n in nodes if n["node_id"] == "agent-1")


def test_export_bundles_a_steps_saved_prompt(pg_conn):
    user = "u_wf_prompt_export"
    prompt = PromptsRepository(pg_conn).create(user, "Triage", "Sort {{ agent.topic }} tickets.")
    agent, _ = _seed_workflow_agent(pg_conn, user, prompt_id=str(prompt["id"]))

    spec = serialize_agent(pg_conn, agent, user)["spec"]

    assert spec["prompts"] == [{"key": "prompt-0", "name": "Triage", "content": "Sort {{ agent.topic }} tickets."}]
    node = next(n for n in spec["workflow"]["nodes"] if n["id"] == "agent-1")
    assert node["config"]["prompt_id"] == "prompt-0"
    assert str(prompt["id"]) not in agent_to_yaml(spec["workflow"])
    # The agent's own prompt slot stays unused for a workflow agent.
    assert spec["prompt"] == "default"


def test_export_keeps_a_preset_by_name(pg_conn):
    user = "u_wf_prompt_preset"
    agent, _ = _seed_workflow_agent(pg_conn, user, prompt_id="creative")
    spec = serialize_agent(pg_conn, agent, user)["spec"]
    node = next(n for n in spec["workflow"]["nodes"] if n["id"] == "agent-1")
    assert node["config"]["prompt_id"] == "creative"
    assert "prompts" not in spec


def test_export_refuses_a_prompt_the_owner_cant_edit(pg_conn):
    user = "u_wf_prompt_foreign"
    foreign = PromptsRepository(pg_conn).create("someone_else", "Theirs", "secret text")
    agent, _ = _seed_workflow_agent(pg_conn, user, prompt_id=str(foreign["id"]))
    with pytest.raises(ExportAccessDenied) as refused:
        serialize_agent(pg_conn, agent, user)
    # The owner sees which reference blocks the file, not what it is called or says.
    assert refused.value.items == [
        {"type": "prompt", "id": str(foreign["id"]), "name": None, "reason": "access"},
    ]
    assert "secret text" not in str(refused.value) and "Theirs" not in str(refused.value)


def test_round_trip_reuses_the_steps_prompt(pg_conn):
    user = "u_wf_prompt_round"
    prompt = PromptsRepository(pg_conn).create(user, "Triage", "Sort tickets.")
    agent, wf = _seed_workflow_agent(pg_conn, user, prompt_id=str(prompt["id"]))
    doc = parse_agent_yaml(agent_to_yaml(serialize_agent(pg_conn, agent, user)))

    assert plan_import(pg_conn, user, doc)["prompts"] == [{"key": "prompt-0", "name": "Triage", "status": "reuse"}]
    apply_import(pg_conn, user, doc)

    assert _agent_node(pg_conn, user, wf["id"])["config"]["prompt_id"] == str(prompt["id"])
    assert len(PromptsRepository(pg_conn).list_for_user(user)) == 1


def test_import_into_another_account_creates_the_steps_prompt(pg_conn):
    owner = "u_wf_prompt_owner"
    prompt = PromptsRepository(pg_conn).create(owner, "Triage", "Sort tickets.")
    agent, _ = _seed_workflow_agent(pg_conn, owner, prompt_id=str(prompt["id"]))
    doc = parse_agent_yaml(agent_to_yaml(serialize_agent(pg_conn, agent, owner)))

    importer = "u_wf_prompt_importer"
    assert plan_import(pg_conn, importer, doc)["prompts"] == [
        {"key": "prompt-0", "name": "Triage", "status": "create"},
    ]
    result = apply_import(pg_conn, importer, doc)

    created = AgentsRepository(pg_conn).get(result["agent_id"], importer)
    mine = PromptsRepository(pg_conn).list_for_user(importer)
    assert [(p["name"], p["content"]) for p in mine] == [("Triage", "Sort tickets.")]
    assert _agent_node(pg_conn, importer, created["workflow_id"])["config"]["prompt_id"] == str(mine[0]["id"])


def test_import_keeps_presets_and_drops_foreign_prompt_ids(pg_conn):
    importer = "u_wf_prompt_hand_edited"
    foreign = PromptsRepository(pg_conn).create("someone_else", "Theirs", "secret")
    doc = _unfinished_doc(slug="prompt-refs")
    doc["spec"]["workflow"]["nodes"] = [
        {"id": "a", "type": "agent", "config": {"prompt_id": "strict"}},
        {"id": "b", "type": "agent", "config": {"prompt_id": str(foreign["id"])}},
        {"id": "c", "type": "agent", "config": {"prompt_id": "prompt-7"}},
    ]
    result = apply_import(pg_conn, importer, doc)

    created = AgentsRepository(pg_conn).get(result["agent_id"], importer)
    nodes, _ = _graph(pg_conn, WorkflowsRepository(pg_conn).get(str(created["workflow_id"]), importer))
    by_id = {n["node_id"]: n["config"] for n in nodes}
    assert by_id["a"]["prompt_id"] == "strict"
    assert by_id["b"].get("prompt_id") is None
    assert by_id["c"].get("prompt_id") is None
    assert sum("prompt" in w and "not resolved" in w for w in result["warnings"]) == 2

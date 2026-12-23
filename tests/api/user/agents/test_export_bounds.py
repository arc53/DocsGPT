"""An agent exports only a file its own import accepts (docsgpt.api.user.agents.portability).

Export checks every bound import enforces, measured as import measures it: the document in UTF-8 bytes,
the references, the workflow's nodes and edges, and an API tool's actions. The document and the request
body have separate bounds, so a document just under its bound imports both raw and inside the web app's
JSON body, whose escaping and ``resolution`` make the body larger than the document.
"""

from __future__ import annotations

import json
from contextlib import contextmanager, nullcontext
from unittest.mock import Mock, patch

import pytest
from flask import Flask
from sqlalchemy import Connection

from docsgpt.agents.workflows.workflow_engine import WorkflowEngine
from docsgpt.api.user.agents.portability import (
    AgentExportError,
    AgentImportError,
    ExportAgent,
    ImportAgent,
    ImportAgentPlan,
    _read_import_payload,
    agent_to_yaml,
    apply_import,
    ensure_agent_slug,
    parse_agent_yaml,
    plan_import,
    serialize_agent,
)
from docsgpt.core.settings import settings
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.prompts import PromptsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.repositories.user_tools import UserToolsRepository
from docsgpt.storage.db.repositories.workflow_edges import WorkflowEdgesRepository
from docsgpt.storage.db.repositories.workflow_nodes import WorkflowNodesRepository
from docsgpt.storage.db.repositories.workflows import WorkflowsRepository

PORT = "docsgpt.api.user.agents.portability"
OWNER = "u_bounds_owner"
DOC_BOUND = 512 * 1024
# What the web app sends besides the YAML (ImportAgentModal.tsx builds every map, empty or not).
APP_RESOLUTION = {"sources": {}, "tools": {}, "models": {}, "folders": {}}


@pytest.fixture
def app():
    return Flask(__name__)


@contextmanager
def _patch_db(conn):
    @contextmanager
    def _session():
        with conn.begin_nested():
            yield conn

    @contextmanager
    def _readonly():
        yield conn

    with patch(f"{PORT}.db_session", _session), patch(f"{PORT}.db_readonly", _readonly), patch(
        "docsgpt.workspaces.context.db_readonly", _readonly
    ):
        yield


def _export(app, conn, agent_id):
    with _patch_db(conn), app.test_request_context(f"/api/export_agent?id={agent_id}", method="GET"):
        from flask import request

        request.decoded_token = {"sub": OWNER}
        return ExportAgent().get()


def _import(app, conn, user, **request_kwargs):
    with _patch_db(conn), app.test_request_context("/api/import_agent", method="POST", **request_kwargs):
        from flask import request

        request.decoded_token = {"sub": user}
        return ImportAgent().post()


def _yaml_bytes(text: str) -> int:
    return len(text.encode("utf-8"))


def _prompt_agent(conn, content: str) -> dict:
    prompt = PromptsRepository(conn).create(OWNER, "Long prompt", content)
    agent = AgentsRepository(conn).create(OWNER, "Big Bot", "published", prompt_id=str(prompt["id"]))
    # The export route gives the agent a slug first; the file carries it.
    agent["slug"] = ensure_agent_slug(conn, agent, OWNER)
    return agent


def _set_prompt(conn, agent: dict, content: str) -> None:
    PromptsRepository(conn).update(str(agent["prompt_id"]), OWNER, "Long prompt", content)


def _agent_of_size(conn, target: int, line: str = 'Say "hello" to the customer.') -> dict:
    """A classic agent whose exported YAML is exactly ``target`` UTF-8 bytes.

    The prompt is many short lines (a block scalar the JSON body escapes line by line) and a last
    line padded to the byte.
    """
    lines = [line] * 12000
    agent = _prompt_agent(conn, "\n".join(lines) + "\nend")
    size = _yaml_bytes(agent_to_yaml(serialize_agent(conn, agent, OWNER)))
    while size > target:
        del lines[-1000:]
        _set_prompt(conn, agent, "\n".join(lines) + "\nend")
        size = _yaml_bytes(agent_to_yaml(serialize_agent(conn, agent, OWNER)))
    # Each pad character is one byte in the document: the last line grows by what is missing.
    _set_prompt(conn, agent, "\n".join(lines) + "\nend" + "x" * (target - size))
    assert _yaml_bytes(agent_to_yaml(serialize_agent(conn, agent, OWNER))) == target
    return agent


@pytest.mark.unit
class TestDefaults:
    def test_file_bounds(self) -> None:
        """Execution and portability start at 50. The other import limits are unchanged."""
        assert settings.AGENT_IMPORT_MAX_BYTES == DOC_BOUND
        assert settings.AGENT_IMPORT_MAX_REFERENCES == 100
        assert settings.AGENT_IMPORT_MAX_API_ACTIONS == 100
        assert settings.AGENT_IMPORT_MAX_WORKFLOW_NODES == WorkflowEngine.MAX_EXECUTION_STEPS == 50
        assert settings.AGENT_IMPORT_MAX_WORKFLOW_EDGES == 400

    def test_the_request_body_bound_leaves_room_for_the_apps_json(self):
        """JSON escaping at most doubles a YAML document; the rest is room for the resolution."""
        assert settings.AGENT_IMPORT_MAX_REQUEST_BYTES == 2 * 1024 * 1024
        assert settings.AGENT_IMPORT_MAX_REQUEST_BYTES >= 2 * settings.AGENT_IMPORT_MAX_BYTES


@pytest.mark.unit
class TestImportMeasuresBytes:
    def test_multibyte_document_under_the_bound_in_characters_is_refused(self):
        head = "apiVersion: docsgpt.arc53.com/v1\nkind: Agent\nspec:\n  name: Bot\n  description: "
        text = head + "é" * (DOC_BOUND - len(head) - 10) + "\n"
        assert len(text) <= DOC_BOUND < _yaml_bytes(text)
        with pytest.raises(AgentImportError, match="512 KB"):
            parse_agent_yaml(text)

    def test_document_at_the_bound_parses(self):
        head = "apiVersion: docsgpt.arc53.com/v1\nkind: Agent\nspec:\n  name: Bot\n  description: "
        text = head + "a" * (DOC_BOUND - len(head) - 1) + "\n"
        assert _yaml_bytes(text) == DOC_BOUND
        assert parse_agent_yaml(text)["spec"]["name"] == "Bot"


def _read(app, **kwargs):
    with app.test_request_context("/api/import_agent", method="POST", **kwargs):
        from flask import request

        return _read_import_payload(request)


@pytest.mark.unit
class TestRequestBodyBound:
    def test_json_body_over_the_document_bound_is_read(self, app):
        text = "a" * (DOC_BOUND - 1)
        body = json.dumps({"yaml": text, "resolution": {"sources": {"x" * 300: "y"}}})
        assert len(body) > DOC_BOUND
        assert _read(app, data=body, content_type="application/json")[0] == text

    def test_body_over_the_request_bound_is_refused_naming_it(self, app):
        body = json.dumps({"yaml": "a" * (2 * 1024 * 1024)})
        with pytest.raises(AgentImportError, match="2 MB"):
            _read(app, data=body, content_type="application/json")

    def test_raw_body_over_the_document_bound_is_refused_naming_it(self, app):
        with pytest.raises(AgentImportError, match="512 KB"):
            _read(app, data=b"a" * (DOC_BOUND + 1), content_type="application/x-yaml")

    def test_uploaded_file_over_the_document_bound_is_refused_naming_it(self, app):
        import io

        data = {"file": (io.BytesIO(b"a" * (DOC_BOUND + 1)), "bot.agent.yaml")}
        with pytest.raises(AgentImportError, match="512 KB"):
            _read(app, data=data, content_type="multipart/form-data")

    def test_a_lowered_body_bound_never_refuses_a_raw_document_import_accepts(self, app, monkeypatch):
        monkeypatch.setattr(settings, "AGENT_IMPORT_MAX_REQUEST_BYTES", 1024)
        text = "a" * (DOC_BOUND - 1)
        assert _read(app, data=text, content_type="application/x-yaml")[0] == text


@pytest.mark.integration
class TestRoundTrip:
    def test_document_just_under_the_bound_imports_raw_and_from_the_app(self, app, pg_conn):
        agent = _agent_of_size(pg_conn, DOC_BOUND - 1)
        resp = _export(app, pg_conn, str(agent["id"]))
        assert resp.status_code == 200
        text = resp.get_data(as_text=True)
        assert _yaml_bytes(text) == DOC_BOUND - 1

        raw = _import(app, pg_conn, "u_bounds_raw", data=text.encode("utf-8"), content_type="application/x-yaml")
        assert raw.status_code == 200, raw.get_json()
        assert raw.get_json()["action"] == "created"

        body = json.dumps({"yaml": text, "resolution": APP_RESOLUTION}, ensure_ascii=False).encode("utf-8")
        assert len(body) > DOC_BOUND  # the app's body is over the document bound
        app_resp = _import(app, pg_conn, "u_bounds_app", data=body, content_type="application/json")
        assert app_resp.status_code == 200, app_resp.get_json()
        assert app_resp.get_json()["action"] == "created"


@pytest.mark.integration
class TestExportRefusesWhatImportRefuses:
    def test_document_just_over_the_bound(self, app, pg_conn):
        agent = _agent_of_size(pg_conn, DOC_BOUND + 1)
        resp = _export(app, pg_conn, str(agent["id"]))
        assert resp.status_code == 400
        message = resp.get_json()["message"]
        assert "512 KB" in message and "524,289 bytes" in message

    def test_multibyte_document_measured_in_bytes(self, app, pg_conn):
        agent = _prompt_agent(pg_conn, "é" * (DOC_BOUND // 2 + 1000))
        text = agent_to_yaml(serialize_agent(pg_conn, agent, OWNER))
        assert len(text) < DOC_BOUND < _yaml_bytes(text)
        resp = _export(app, pg_conn, str(agent["id"]))
        assert resp.status_code == 400
        assert "512 KB" in resp.get_json()["message"]


def _sources(conn, n):
    return [str(SourcesRepository(conn).create(f"S{i}", user_id=OWNER, type="file")["id"]) for i in range(n)]


def _tools(conn, n):
    return [
        str(UserToolsRepository(conn).create(OWNER, "read_webpage", config={}, custom_name=f"T{i}")["id"])
        for i in range(n)
    ]


def _classic(conn, **fields):
    return AgentsRepository(conn).create(OWNER, "Classic", "published", **fields)


def _api_tool_agent(conn, n_actions):
    actions = {
        f"a{i}": {"name": f"a{i}", "url": f"https://api.example.com/{i}", "method": "GET", "active": True}
        for i in range(n_actions)
    }
    tool = UserToolsRepository(conn).create(
        OWNER, "api_tool", config={"actions": actions}, custom_name="Api", config_requirements={}, actions=[]
    )
    return _classic(conn, tools=[str(tool["id"])])


def _workflow(conn, n_agent_nodes=1, prompts=False):
    """A start → agent × n → end chain; each agent node names its own saved prompt when ``prompts``."""
    wf = WorkflowsRepository(conn).create(OWNER, "Pipeline")
    wf_id = str(wf["id"])
    specs = [{"node_id": "start-1", "node_type": "start", "title": "Start"}]
    for i in range(n_agent_nodes):
        config = {"agent_type": "classic", "system_prompt": "s"}
        if prompts:
            config["prompt_id"] = str(PromptsRepository(conn).create(OWNER, f"P{i}", f"text {i}")["id"])
        specs.append({"node_id": f"agent-{i}", "node_type": "agent", "title": f"A{i}", "config": config})
    specs.append({"node_id": "end-1", "node_type": "end", "title": "End"})
    nodes = WorkflowNodesRepository(conn).bulk_create(wf_id, 1, specs)
    ids = [n["id"] for n in nodes]
    WorkflowEdgesRepository(conn).bulk_create(
        wf_id, 1,
        [{"edge_id": f"e{i}", "from_node_id": a, "to_node_id": b} for i, (a, b) in enumerate(zip(ids, ids[1:]))],
    )
    return AgentsRepository(conn).create(OWNER, "Flow", "draft", agent_type="workflow", workflow_id=wf_id)


# (setting, how many the agent has, what the refusal names, how to build the agent)
CASES = [
    ("AGENT_IMPORT_MAX_REFERENCES", 3, "sources", lambda c: _classic(c, extra_source_ids=_sources(c, 3))),
    ("AGENT_IMPORT_MAX_REFERENCES", 3, "tools", lambda c: _classic(c, tools=_tools(c, 3))),
    ("AGENT_IMPORT_MAX_REFERENCES", 3, "models", lambda c: _classic(c, models=["gpt-a", "gpt-b", "gpt-c"])),
    ("AGENT_IMPORT_MAX_REFERENCES", 2, "prompts", lambda c: _workflow(c, n_agent_nodes=2, prompts=True)),
    ("AGENT_IMPORT_MAX_API_ACTIONS", 3, "actions", lambda c: _api_tool_agent(c, 3)),
    ("AGENT_IMPORT_MAX_WORKFLOW_NODES", 3, "workflow nodes", lambda c: _workflow(c, n_agent_nodes=1)),
    ("AGENT_IMPORT_MAX_WORKFLOW_EDGES", 2, "workflow edges", lambda c: _workflow(c, n_agent_nodes=1)),
]


@pytest.mark.integration
class TestExportCountBounds:
    def test_export_preflight_counts_only_the_current_graph_and_requires_access(
        self, app: Flask, pg_conn: Connection, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A count reads the same version as export without sending the graph."""
        from flask import request

        from docsgpt.api.user.workflows.routes import WorkflowDetail

        monkeypatch.setattr(settings, "AGENT_IMPORT_MAX_WORKFLOW_NODES", 200)
        wf_id = str(_workflow(pg_conn, n_agent_nodes=49)["workflow_id"])
        WorkflowNodesRepository(pg_conn).create(wf_id, 2, "other-version", "note")
        with (
            patch("docsgpt.api.user.workflows.routes.db_readonly", return_value=nullcontext(pg_conn)),
            app.test_request_context(f"/api/workflows/{wf_id}?node_count_only=true"),
        ):
            request.decoded_token = {"sub": OWNER}
            response = WorkflowDetail().get(wf_id)
            assert response.status_code == 200
            assert response.get_json()["data"] == {"node_count": 51, "file_node_limit": 200}
            request.decoded_token = {"sub": "other_user"}
            denied = WorkflowDetail().get(wf_id)
            assert denied.status_code in (403, 404)
            assert "node_count" not in denied.get_json().get("data", {})

    def test_raising_the_file_bound_cannot_install_a_longer_path_on_a_published_agent(
        self, app: Flask, pg_conn: Connection, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A direct YAML update must leave the published graph intact on refusal."""
        monkeypatch.setattr(settings, "AGENT_IMPORT_MAX_WORKFLOW_NODES", 200)
        target = _workflow(pg_conn)
        agent_id = str(target["id"])
        AgentsRepository(pg_conn).update(agent_id, OWNER, {"status": "published"})
        doc = serialize_agent(pg_conn, _workflow(pg_conn, n_agent_nodes=49), OWNER)
        doc["metadata"] = {"id": agent_id}
        update = plan_import(pg_conn, OWNER, doc)["workflow"]
        assert update["file_node_limit"] == 200
        assert update["overlong_path"] == {"visits": 51, "limit": 50}
        assert "overlong_path" not in plan_import(pg_conn, "recipient", doc)["workflow"]
        refused = _import(app, pg_conn, OWNER, json={"yaml": agent_to_yaml(doc)})
        assert refused.status_code == 400, refused.get_json()
        assert "50 node visits" in refused.get_json()["message"]
        assert WorkflowsRepository(pg_conn).get(str(target["workflow_id"]), OWNER)["current_graph_version"] == 1
        assert AgentsRepository(pg_conn).get(agent_id, OWNER)["status"] == "published"

    def test_a_large_branched_file_can_update_a_published_agent(
        self, app: Flask, pg_conn: Connection, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The 96-node file fits the old limit and each possible path takes exactly 50 visits."""
        monkeypatch.setattr(settings, "AGENT_IMPORT_MAX_WORKFLOW_NODES", 200)
        target = _workflow(pg_conn)
        agent_id = str(target["id"])
        AgentsRepository(pg_conn).update(agent_id, OWNER, {"status": "published"})
        doc = serialize_agent(pg_conn, target, OWNER)
        graph = doc["spec"]["workflow"]
        graph["nodes"].append({
            "id": "split", "type": "condition",
            "config": {"cases": [{"sourceHandle": "yes", "expression": "true"}]},
        })
        graph["edges"] = [
            {"id": "first", "source": "start-1", "target": "agent-0"},
            {"id": "second", "source": "agent-0", "target": "split"},
        ]
        for handle in ("yes", "else"):
            ids = [f"{handle}-{i}" for i in range(46)]
            graph["nodes"].extend({"id": key, "type": "state"} for key in ids)
            graph["edges"].append({"id": handle, "source": "split", "target": ids[0], "sourceHandle": handle})
            graph["edges"].extend(
                {"id": a, "source": a, "target": b} for a, b in zip(ids, [*ids[1:], "end-1"])
            )
        plan = plan_import(pg_conn, OWNER, doc)["workflow"]
        assert plan["nodes"] == 96 and "overlong_path" not in plan
        response = _import(app, pg_conn, OWNER, json={"yaml": agent_to_yaml(doc)})
        assert response.status_code == 200, response.get_json()
        assert response.get_json()["agent_id"] == agent_id
        assert AgentsRepository(pg_conn).get(agent_id, OWNER)["status"] == "published"
        exported = _export(app, pg_conn, agent_id)
        assert exported.status_code == 200
        assert len(parse_agent_yaml(exported.get_data(as_text=True))["spec"]["workflow"]["nodes"]) == 96
        monkeypatch.setattr(settings, "AGENT_IMPORT_MAX_WORKFLOW_NODES", 50)
        assert _export(app, pg_conn, agent_id).get_json()["nodes"] == 96

    def test_a_loop_limit_applies_if_another_agent_runs_the_target_graph(
        self, app: Flask, pg_conn: Connection, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review and apply both protect a runnable graph shared by legacy agents."""
        monkeypatch.setattr(settings, "AGENT_IMPORT_MAX_WORKFLOW_NODES", 200)
        target = _workflow(pg_conn)
        doc = serialize_agent(pg_conn, target, OWNER)
        graph = doc["spec"]["workflow"]
        loop = next(node for node in graph["nodes"] if node["id"] == "agent-0")
        loop.update(type="loop", title="Invoices", config={"items": "invoices"})
        body = [f"b{i}" for i in range(51)]
        graph["nodes"].extend(
            {"id": key, "type": "state", "config": {"parent_id": loop["id"]}} for key in body
        )
        graph["edges"].extend(
            {"id": a, "source": a, "target": b} for a, b in zip(body, body[1:])
        )
        assert "overlong_path" not in plan_import(pg_conn, OWNER, doc)["workflow"]
        AgentsRepository(pg_conn).create(
            OWNER, "Other", "published", agent_type="workflow", workflow_id=str(target["workflow_id"])
        )
        hint = plan_import(pg_conn, OWNER, doc)["workflow"]["overlong_path"]
        assert hint == {"visits": 51, "limit": 50, "loop": "Invoices"}
        refused = _import(app, pg_conn, OWNER, json={"yaml": agent_to_yaml(doc)})
        assert refused.status_code == 400
        assert "Invoices" in refused.get_json()["message"] and "50 node visits" in refused.get_json()["message"]

    @pytest.mark.parametrize("count", [50, 51, 125, 200])
    def test_workflow_files_from_the_previous_release(
        self, app: Flask, pg_conn: Connection, monkeypatch: pytest.MonkeyPatch, count: int
    ) -> None:
        """The old file limit restores round trips without rewriting the graph or its YAML."""
        agent = _workflow(pg_conn, n_agent_nodes=count - 2)
        agent_id = str(agent["id"])
        with monkeypatch.context() as previous:
            previous.setattr(settings, "AGENT_IMPORT_MAX_WORKFLOW_NODES", 200)
            old_export = _export(app, pg_conn, agent_id)
            assert old_export.status_code == 200
            document = old_export.get_data(as_text=True)
            parsed = parse_agent_yaml(document)
            assert len(parsed["spec"]["workflow"]["nodes"]) == count

        if count > 50:
            refused = _export(app, pg_conn, agent_id)
            assert refused.status_code == 400
            assert f"{count} workflow nodes" in refused.get_json()["message"]
            incoming = _import(app, pg_conn, "recipient", json={"yaml": document})
            assert incoming.status_code == 400
            message = incoming.get_json()["message"]
            assert "workflow nodes" in message and str(count) in message and "50" in message
            with app.test_request_context("/api/import_agent/plan", method="POST", json={"yaml": document}):
                from flask import request

                request.decoded_token = {"sub": "recipient"}
                plan = ImportAgentPlan().post()
            assert plan.status_code == 400 and plan.get_json()["message"] == message
            for response in (refused, incoming, plan):
                details = response.get_json()
                assert details["code"] == "workflow_file_node_limit"
                assert details["nodes"] == count and details["limit"] == 50
            with pytest.raises(AgentImportError, match="workflow nodes"):
                apply_import(pg_conn, "recipient", parsed)
            assert AgentsRepository(pg_conn).list_for_user("recipient") == []
            monkeypatch.setattr(settings, "AGENT_IMPORT_MAX_WORKFLOW_NODES", 200)

        assert _export(app, pg_conn, agent_id).status_code == 200
        imported = _import(app, pg_conn, "recipient", json={"yaml": document})
        assert imported.status_code == 200, imported.get_json()
        row = AgentsRepository(pg_conn).get(imported.get_json()["agent_id"], "recipient")
        assert row["status"] == "draft"
        saved = serialize_agent(pg_conn, row, "recipient")["spec"]["workflow"]
        assert len(saved["nodes"]) == count and len(saved["edges"]) == count - 1

    @pytest.mark.parametrize(("setting", "count", "what", "build"), CASES, ids=[c[2] for c in CASES])
    def test_refused_just_over_the_bound(self, pg_conn, monkeypatch, setting, count, what, build):
        monkeypatch.setattr(f"{PORT}.validate_url", lambda url: url)
        agent = build(pg_conn)
        monkeypatch.setattr(settings, setting, count)
        serialize_agent(pg_conn, agent, OWNER)  # at the bound: exported
        monkeypatch.setattr(settings, setting, count - 1)
        with pytest.raises(AgentExportError) as refused:
            serialize_agent(pg_conn, agent, OWNER)
        assert what in str(refused.value) and f"at most {count - 1}" in str(refused.value)

    def test_the_route_answers_400_with_the_message(self, app, pg_conn, monkeypatch):
        agent = _classic(pg_conn, models=["gpt-a", "gpt-b"])
        monkeypatch.setattr(settings, "AGENT_IMPORT_MAX_REFERENCES", 1)
        resp = _export(app, pg_conn, str(agent["id"]))
        assert resp.status_code == 400
        assert "2 models" in resp.get_json()["message"]

    def test_lowered_import_bound_refuses_the_same_counts(self, monkeypatch):
        """Import reads the same settings, so the two can't drift apart."""
        monkeypatch.setattr(settings, "AGENT_IMPORT_MAX_REFERENCES", 1)
        text = "apiVersion: docsgpt.arc53.com/v1\nkind: Agent\nspec:\n  name: Bot\n  sources: [a, b]\n"
        with pytest.raises(AgentImportError, match=r"Too many sources \(max 1\)"):
            parse_agent_yaml(text)


@pytest.mark.integration
def test_import_refuses_an_api_tool_over_the_action_bound(pg_conn, monkeypatch):
    """The action bound the export check mirrors is the one import enforces when it creates the tool."""
    fake = Mock()
    fake.get_config_requirements.return_value = {}
    fake.get_actions_metadata.return_value = []
    monkeypatch.setattr(f"{PORT}._tool_instance", lambda tool_type: fake)
    monkeypatch.setattr(f"{PORT}.validate_url", lambda url: url)
    agent = _api_tool_agent(pg_conn, 3)
    doc = serialize_agent(pg_conn, agent, OWNER)
    monkeypatch.setattr(settings, "AGENT_IMPORT_MAX_API_ACTIONS", 2)
    with pytest.raises(AgentImportError, match=r"max 2"):
        apply_import(pg_conn, "u_bounds_actions", parse_agent_yaml(agent_to_yaml(doc)), {})

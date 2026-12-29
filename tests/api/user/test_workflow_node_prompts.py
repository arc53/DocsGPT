"""A workflow AI Agent step that names a saved prompt (``config.prompt_id``).

The prompt is a node reference like a tool or a source: attaching one needs
the caller's own access, a prompt the owner can't use runs as the editor who
attached it (its sponsor), and the edit page names it. Presets belong to no
one: no access check and no sponsor. Uses real repositories on ``pg_conn``.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from docsgpt.api.user.resource_access import sponsor_key
from docsgpt.storage.db.repositories.prompts import PromptsRepository
from docsgpt.storage.db.repositories.team_resource_grants import (
    TeamResourceGrantsRepository,
)
from docsgpt.storage.db.repositories.workflows import WorkflowsRepository

from tests.api.user.test_resource_sponsors import (
    EDITOR,
    OWNER,
    _agent,
    _call,
    _confirm,
    _patch_db,
    _status,
    _wf_body,
)


@pytest.fixture
def app():
    from flask import Flask

    return Flask(__name__)


def _setup(conn):
    wf = WorkflowsRepository(conn).create(OWNER, "wf")
    _, team_id = _agent(conn, agent_type="workflow", workflow_id=str(wf["id"]))
    return str(wf["id"]), team_id


def _put(app, conn, wid, user, body):
    from docsgpt.api.user.workflows.routes import WorkflowDetail

    return _call(app, conn, WorkflowDetail, "put", f"/api/workflows/{wid}", user, json=body, args=(wid,))


def _get(app, conn, wid, user):
    from docsgpt.api.user.workflows.routes import WorkflowDetail

    return _call(app, conn, WorkflowDetail, "get", f"/api/workflows/{wid}", user, args=(wid,))


def _prompt(conn, owner, name="p", content="Prompt text"):
    return str(PromptsRepository(conn).create(owner, name, content)["id"])


class TestNodeRefs:
    def test_a_node_prompt_is_a_ref_and_a_preset_too(self):
        from docsgpt.api.user.workflows.routes import _node_refs

        nodes = [
            {"id": "a", "type": "agent", "data": {"config": {"prompt_id": "P-1", "tools": ["t"]}}},
            {"id": "b", "type": "agent", "data": {"prompt_id": "creative"}},
            {"id": "c", "type": "agent", "data": {"config": {"prompt_id": None}}},
            {"id": "d", "type": "agent", "data": {"config": {"prompt_id": ""}}},
            {"id": "e", "type": "start", "data": {"prompt_id": "x"}},
        ]
        assert _node_refs(nodes) == [("tool", "t"), ("prompt", "P-1"), ("prompt", "creative")]


class TestAttach:
    def test_editor_cannot_attach_the_owners_private_prompt(self, app, pg_conn):
        wid, _ = _setup(pg_conn)
        prompt = _prompt(pg_conn, OWNER)
        resp = _put(app, pg_conn, wid, EDITOR, _wf_body(prompt=prompt))
        assert _status(resp) == 403
        assert resp.get_json()["error"] == "Prompt not accessible"

    def test_a_prompt_already_on_a_node_stays(self, app, pg_conn):
        wid, _ = _setup(pg_conn)
        prompt = _prompt(pg_conn, OWNER)
        assert _status(_put(app, pg_conn, wid, OWNER, _wf_body(prompt=prompt))) == 200
        resp = _put(app, pg_conn, wid, EDITOR, _wf_body(prompt=prompt))
        assert _status(resp) == 200, resp.get_json()

    def test_an_editors_own_prompt_is_confirmed_then_sponsored(self, app, pg_conn):
        wid, _ = _setup(pg_conn)
        prompt = _prompt(pg_conn, EDITOR, "mine", "Editor prompt")

        resp = _put(app, pg_conn, wid, EDITOR, _wf_body(prompt=prompt))
        assert _status(resp) == 409
        assert [r["key"] for r in resp.get_json()["resources"]] == [sponsor_key("prompt", prompt)]

        resp = _put(app, pg_conn, wid, EDITOR, _wf_body(prompt=prompt, confirm=_confirm(("prompt", prompt))))
        assert _status(resp) == 200, resp.get_json()
        assert WorkflowsRepository(pg_conn).get_by_id(wid)["resource_sponsors"] == {
            sponsor_key("prompt", prompt): EDITOR,
        }
        # Taking the prompt off the node drops its sponsor.
        assert _status(_put(app, pg_conn, wid, EDITOR, _wf_body())) == 200
        assert WorkflowsRepository(pg_conn).get_by_id(wid)["resource_sponsors"] == {}

    @pytest.mark.parametrize("preset", ["default", "creative", "strict"])
    def test_presets_need_no_access_and_no_sponsor(self, app, pg_conn, preset):
        wid, _ = _setup(pg_conn)
        resp = _put(app, pg_conn, wid, EDITOR, _wf_body(prompt=preset))
        assert _status(resp) == 200, resp.get_json()
        assert WorkflowsRepository(pg_conn).get_by_id(wid)["resource_sponsors"] in (None, {})

    def test_an_unknown_preset_name_is_refused(self, app, pg_conn):
        wid, _ = _setup(pg_conn)
        assert _status(_put(app, pg_conn, wid, OWNER, _wf_body(prompt="not-a-preset"))) == 403

    def test_prompt_id_must_be_text(self, app, pg_conn):
        wid, _ = _setup(pg_conn)
        resp = _put(app, pg_conn, wid, OWNER, _wf_body(prompt=["a"]))
        assert _status(resp) == 400
        assert any("prompt_id" in e for e in resp.get_json()["errors"])


class TestRead:
    def test_the_edit_page_names_node_prompts(self, app, pg_conn):
        wid, _ = _setup(pg_conn)
        prompt = _prompt(pg_conn, OWNER, "Triage rules")
        body = _wf_body(prompt=prompt)
        second = dict(body["nodes"][1], id="a2", data={"config": {"system_prompt": "s", "prompt_id": "creative"}})
        body["nodes"].insert(2, second)
        body["edges"] = [
            {"id": "e1", "source": "start1", "target": "a1"},
            {"id": "e2", "source": "a1", "target": "a2"},
            {"id": "e3", "source": "a2", "target": "end1"},
        ]
        assert _status(_put(app, pg_conn, wid, OWNER, body)) == 200

        data = _get(app, pg_conn, wid, OWNER).get_json()["data"]

        assert data["ref_details"]["prompts"] == [
            {"id": prompt, "name": "Triage rules"},
            {"id": "creative", "name": "Creative"},
        ]
        states = [s for s in data["resource_states"] if s["type"] == "prompt"]
        assert [(s["id"], s["state"]) for s in states] == [(prompt, "active")]
        node = next(n for n in data["nodes"] if n["id"] == "a1")
        assert node["data"]["config"]["prompt_id"] == prompt

    def test_a_sponsored_prompt_names_its_sponsor(self, app, pg_conn):
        wid, _ = _setup(pg_conn)
        prompt = _prompt(pg_conn, EDITOR, "mine")
        body = _wf_body(prompt=prompt, confirm=_confirm(("prompt", prompt)))
        assert _status(_put(app, pg_conn, wid, EDITOR, body)) == 200

        data = _get(app, pg_conn, wid, EDITOR).get_json()["data"]

        assert data["ref_details"]["prompts"] == [{"id": prompt, "name": "mine"}]
        sponsored = [s for s in data["resource_sponsors"] if s["type"] == "prompt"]
        assert [(s["id"], s["user_id"], s["active"]) for s in sponsored] == [(prompt, EDITOR, True)]

    def test_a_deleted_prompt_reads_as_stopped(self, app, pg_conn):
        wid, _ = _setup(pg_conn)
        prompt = _prompt(pg_conn, OWNER)
        assert _status(_put(app, pg_conn, wid, OWNER, _wf_body(prompt=prompt))) == 200
        PromptsRepository(pg_conn).delete(prompt, OWNER)

        data = _get(app, pg_conn, wid, OWNER).get_json()["data"]

        states = [s for s in data["resource_states"] if s["type"] == "prompt"]
        assert [(s["id"], s["state"], s["reason"]) for s in states] == [(prompt, "stopped", "deleted")]
        # Its name is gone with it.
        assert data["ref_details"]["prompts"] == []

    def test_someone_elses_prompt_is_not_named(self, app, pg_conn):
        # A node naming a prompt nobody on the page may see (written behind the gate) never shows its name.
        from docsgpt.storage.db.repositories.workflow_nodes import WorkflowNodesRepository

        wid, _ = _setup(pg_conn)
        theirs = _prompt(pg_conn, "stranger", "Their secret name")
        WorkflowNodesRepository(pg_conn).create(wid, 1, "a1", "agent", config={"prompt_id": theirs})

        data = _get(app, pg_conn, wid, OWNER).get_json()["data"]

        assert data["ref_details"]["prompts"] == []
        assert [s["name"] for s in data["resource_states"] if s["type"] == "prompt"] == [None]


class TestRun:
    def _engine(self, conn, wid):
        from docsgpt.agents.workflows.workflow_engine import WorkflowEngine

        engine = WorkflowEngine.__new__(WorkflowEngine)
        engine.agent = SimpleNamespace(
            workflow_row=WorkflowsRepository(conn).get_by_id(wid),
            _resolve_owner_id=lambda: OWNER,
            user=OWNER,
            decoded_token={"sub": OWNER},
        )
        return engine

    def test_a_sponsored_node_prompt_runs_until_its_sponsor_goes(self, app, pg_conn):
        from docsgpt.agents.workflows.schemas import AgentNodeConfig
        from docsgpt.prompts.composer import compose_preset

        wid, team_id = _setup(pg_conn)
        prompt = _prompt(pg_conn, EDITOR, "mine", "Editor prompt")
        body = _wf_body(prompt=prompt, confirm=_confirm(("prompt", prompt)))
        assert _status(_put(app, pg_conn, wid, EDITOR, body)) == 200
        config = AgentNodeConfig(prompt_id=prompt, system_prompt="inline")

        with _patch_db(pg_conn):
            # The step names the saved prompt it ran, whose text its owner may not read.
            assert self._engine(pg_conn, wid)._node_system_prompt(config) == ("Editor prompt", prompt)
            agent_id = str(pg_conn.exec_driver_sql(f"SELECT id FROM agents WHERE workflow_id = '{wid}'").scalar())
            TeamResourceGrantsRepository(pg_conn).revoke(team_id, "agent", agent_id, target_user_id=EDITOR)
            # Like an agent's prompt: one nobody may run any more falls back to the default preset.
            assert self._engine(pg_conn, wid)._node_system_prompt(config) == (compose_preset("default"), None)

    def test_the_owners_own_prompt_runs(self, pg_conn):
        from docsgpt.agents.workflows.schemas import AgentNodeConfig

        wid, _ = _setup(pg_conn)
        prompt = _prompt(pg_conn, OWNER, "own", "Owner text")
        with _patch_db(pg_conn):
            engine = self._engine(pg_conn, wid)
            assert engine._node_system_prompt(AgentNodeConfig(prompt_id=prompt)) == ("Owner text", prompt)

"""A missing workflow selection never silently becomes the run's model on import."""

from __future__ import annotations

import json
import uuid
from unittest.mock import patch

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
    parse_agent_yaml,
    plan_import,
    serialize_agent,
)
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.user_custom_models import UserCustomModelsRepository
from docsgpt.storage.db.repositories.workflows import WorkflowsRepository
from tests.api.user.agents.test_team_models_portability import _model
from tests.api.user.test_workspace_portability import (
    ADMIN, EDITOR, _node_config, _post, _team, _team_ws, _workflow_agent,
)

pytestmark = pytest.mark.integration

MISSING = "f76a401d-429e-4781-90ad-8f41a503c782"
STEP = "agent-1"
CHOICES = [{"step_id": STEP, "step_title": "Answer"}]
INHERIT = {"workflow_models": {STEP: {"decision": "inherit"}}}


def _published(conn: Connection, owner: str, model_id: str | None = MISSING, *, nested: bool = False) -> dict:
    """An explicit choice uses its own provider. Neither should survive choosing to inherit."""
    config = {"model_id": model_id, "llm_name": "openai_compatible", "agent_type": "classic", "system_prompt": "Ask"}
    agent = _workflow_agent(conn, owner, {"config": config} if nested else config)
    repo = AgentsRepository(conn)
    repo.update(str(agent["id"]), owner, {"status": "published"})
    return repo.get(str(agent["id"]), owner)


def _config(doc: dict) -> dict:
    """The portable agent step, flat or nested."""
    config = next(n for n in doc["spec"]["workflow"]["nodes"] if n["id"] == STEP)["config"]
    return config.get("config", config)


def _replace(model_id: str) -> dict:
    """An explicit replacement for the affected step."""
    return {"workflow_models": {STEP: {"decision": "replace", "model_id": model_id}}}


@pytest.mark.parametrize("nested", [False, True])
def test_a_deleted_selection_round_trips_as_unresolved_without_exporting_the_id(
    pg_conn: Connection, nested: bool,
) -> None:
    """No raw id, automatic fallback, generic consent or graph version change before a real choice."""
    agent = _published(pg_conn, EDITOR, nested=nested)
    app = Flask(__name__)
    body = {"yaml": agent_to_yaml(serialize_agent(pg_conn, agent, EDITOR))}
    assert MISSING not in body["yaml"]
    assert _config(parse_agent_yaml(body["yaml"]))["model_id"] == {"unresolved": True}
    plan = _post(app, pg_conn, ImportAgentPlan, EDITOR, body).get_json()["plan"]
    assert plan["model_choices"] == CHOICES
    assert MISSING not in json.dumps(plan)
    for resolution in ({}, {"confirm_removals": plan["review"]["token"]}, {"workflow_models": {STEP: None}},
                       {"workflow_models": {"another": {"decision": "inherit"}}}, _replace(MISSING)):
        resp = _post(app, pg_conn, ImportAgent, EDITOR, {**body, "resolution": resolution})
        assert resp.status_code == 409, resp.get_json()
        assert resp.get_json()["error"] == "import_model_resolution_required"
        assert resp.get_json()["model_choices"] == CHOICES
        assert MISSING not in resp.get_data(as_text=True)
        assert WorkflowsRepository(pg_conn).get(str(agent["workflow_id"]), EDITOR)["current_graph_version"] == 1

    body["resolution"] = {**INHERIT, "review_token": plan["review"]["token"]}
    response = _post(app, pg_conn, ImportAgent, EDITOR, body)
    assert response.status_code == 200, response.get_json()
    saved = _node_config(pg_conn, agent["workflow_id"], EDITOR)
    settings = saved.get("config", saved)
    # The builder distinguishes explicit inheritance (null) from a picker that has no selection yet.
    assert settings["model_id"] is None and not settings.get("llm_name")
    assert response.get_json()["status"] == "published"


@pytest.mark.parametrize("value", [None, "", "omitted", "unknown-model", {"unresolved": False}])
def test_an_older_or_edited_file_cannot_remove_the_live_selection(
    pg_conn: Connection, value: object,
) -> None:
    """Model selection is checked against the live step even with no omission marker."""
    agent = _published(pg_conn, EDITOR, _model(pg_conn, EDITOR))
    doc = serialize_agent(pg_conn, agent, EDITOR)
    config = _config(doc)
    if value == "omitted":
        del config["model_id"]
    else:
        config["model_id"] = value
    assert plan_import(pg_conn, EDITOR, doc)["model_choices"] == CHOICES
    with pytest.raises(ImportRefused) as exc:
        apply_import(pg_conn, EDITOR, doc)
    assert exc.value.body["error"] == "import_model_resolution_required"
    apply_import(pg_conn, EDITOR, doc, INHERIT)
    assert _node_config(pg_conn, agent["workflow_id"], EDITOR)["model_id"] is None


def test_an_intentionally_inherited_step_needs_no_decision(pg_conn: Connection) -> None:
    """Distinguish no selection from an unavailable selection on both create and update."""
    agent = _published(pg_conn, EDITOR, None)
    doc = serialize_agent(pg_conn, agent, EDITOR)
    assert _config(doc)["model_id"] is None
    assert plan_import(pg_conn, EDITOR, doc)["model_choices"] == []
    assert apply_import(pg_conn, EDITOR, doc)["action"] == "updated"
    doc["metadata"] = {}
    assert apply_import(pg_conn, EDITOR, doc)["action"] == "created"


def test_only_enabled_destination_models_are_offered_or_accepted(pg_conn: Connection) -> None:
    """A personal, disabled or deleted model cannot be selected, even with a stale registry."""
    tid, owner = _team(pg_conn)
    ws = _team_ws(tid, owner)
    agent = _published(pg_conn, owner)
    doc = serialize_agent(pg_conn, agent, owner, exporter=EDITOR)
    mine = _model(pg_conn, EDITOR, "Private name")
    disabled = str(UserCustomModelsRepository(pg_conn).create(
        owner, "off", "Off", "https://disabled.example/v1", "sk-off", enabled=False, created_by=ADMIN,
    )["id"])
    available = _model(pg_conn, owner)
    plan = plan_import(pg_conn, EDITOR, doc, workspace=ws)
    assert {"id": available, "name": "Team Llama"} in plan["replacement_models"]
    assert all(value not in json.dumps(plan) for value in (mine, disabled, "sk-test", "models.example", "Private name"))
    with patch("docsgpt.api.user.agents.portability.validate_model_id", return_value=True):
        for mid in (mine, disabled, MISSING, str(uuid.uuid4())):
            with pytest.raises(ImportRefused) as exc:
                apply_import(pg_conn, EDITOR, doc, _replace(mid), workspace=ws)
            assert exc.value.body["error"] == "import_model_resolution_required"
    result = apply_import(pg_conn, EDITOR, doc, _replace(available), workspace=ws)
    assert result["status"] == "published"
    config = _node_config(pg_conn, agent["workflow_id"], owner)
    assert config["model_id"] == available and not config.get("llm_name")


def test_a_catalog_replacement_is_explicit_and_never_chosen_by_a_display_name_collision(pg_conn: Connection) -> None:
    """An unavailable custom model named like a built-in must not silently bind the built-in."""
    agent = _published(pg_conn, EDITOR)
    doc = serialize_agent(pg_conn, agent, EDITOR)
    _config(doc)["model_id"] = "catalog-choice"
    doc["spec"]["model"]["available"] = [{
        "display_name": "catalog-choice", "type": "custom", "upstream_model_id": "old", "ref": MISSING,
    }]
    with patch("docsgpt.core.model_registry.ModelRegistry.get_instance") as registry:
        registry.return_value.get_model.return_value.enabled = True
        registry.return_value.model_exists.return_value = True
        registry.return_value.get_enabled_models.return_value = []
        assert plan_import(pg_conn, EDITOR, doc)["model_choices"] == CHOICES
        with pytest.raises(ImportRefused):
            apply_import(pg_conn, EDITOR, doc)
        apply_import(pg_conn, EDITOR, doc, _replace("catalog-choice"))
    config = _node_config(pg_conn, agent["workflow_id"], EDITOR)
    assert config["model_id"] == "catalog-choice" and not config.get("llm_name")


def test_creating_a_custom_model_from_a_key_resolves_the_step(pg_conn: Connection) -> None:
    """Creating the described model is also an explicit resolution. No second unrelated choice is needed."""
    source = _published(pg_conn, ADMIN, _model(pg_conn, ADMIN, name="Portable"))
    doc = serialize_agent(pg_conn, source, ADMIN)
    plan = plan_import(pg_conn, EDITOR, doc)
    assert plan["model_choices"] == [{**CHOICES[0], "create_model": "Portable"}]
    with pytest.raises(ImportRefused):
        apply_import(pg_conn, EDITOR, doc)
    assert not AgentsRepository(pg_conn).list_for_user(EDITOR)
    with patch("docsgpt.api.user.agents.portability.validate_user_base_url"):
        result = apply_import(pg_conn, EDITOR, doc, {"models": {"Portable": {"api_key": "test-key"}}})
    created = AgentsRepository(pg_conn).get(result["agent_id"], EDITOR)
    model_id = _node_config(pg_conn, created["workflow_id"], EDITOR)["model_id"]
    assert UserCustomModelsRepository(pg_conn).get(model_id, EDITOR)["display_name"] == "Portable"


def test_removing_the_step_is_a_reviewed_loss(pg_conn: Connection) -> None:
    """Renaming a step id cannot turn the original model into inheritance without review."""
    agent = _published(pg_conn, EDITOR)
    doc = serialize_agent(pg_conn, agent, EDITOR)
    _config(doc)["model_id"] = None
    graph = doc["spec"]["workflow"]
    next(n for n in graph["nodes"] if n["id"] == STEP)["id"] = "new"
    for edge in graph["edges"]:
        for key in ("source", "target"):
            if edge.get(key) == STEP:
                edge[key] = "new"
    plan = plan_import(pg_conn, EDITOR, doc)
    assert plan["review"]["removals"] == [{"step_id": STEP, "step_title": "Answer", "kind": "model", "count": 1}]
    with pytest.raises(ImportRefused):
        apply_import(pg_conn, EDITOR, doc, {"confirm_removals": plan["review"]["token"]})
    assert plan["model_choices"] == [{"step_id": "new", "step_title": "Answer"}]


def test_a_replacement_removed_after_preview_is_rechecked_on_apply(pg_conn: Connection) -> None:
    """The dry run cannot authorize a removed model, including one still in a registry cache."""
    agent = _published(pg_conn, EDITOR)
    replacement = _model(pg_conn, EDITOR)
    doc = serialize_agent(pg_conn, agent, EDITOR)
    choice = _replace(replacement)
    plan = plan_import(pg_conn, EDITOR, doc, choice)
    assert plan["model_choices"] == []
    assert UserCustomModelsRepository(pg_conn).delete(replacement, EDITOR)
    with pytest.raises(ImportRefused) as exc:
        apply_import(pg_conn, EDITOR, doc, {**choice, "review_token": plan["review"]["token"]})
    assert exc.value.body["error"] == "import_model_resolution_required"
    assert _node_config(pg_conn, agent["workflow_id"], EDITOR)["model_id"] == MISSING


def test_a_custom_model_the_registry_cannot_unlock_is_never_an_offered_replacement(pg_conn: Connection) -> None:
    """Match the registry's treatment of credentials after an encryption key rotation."""
    agent = _published(pg_conn, EDITOR)
    mid = _model(pg_conn, EDITOR)
    doc = serialize_agent(pg_conn, agent, EDITOR)
    with patch.object(UserCustomModelsRepository, "_decrypt_api_key", return_value=None):
        plan = plan_import(pg_conn, EDITOR, doc)
        assert mid not in json.dumps(plan["replacement_models"])
        with pytest.raises(ImportRefused):
            apply_import(pg_conn, EDITOR, doc, _replace(mid))


def test_a_default_only_custom_model_travels_without_narrowing_the_allowed_models(pg_conn: Connection) -> None:
    """A classic agent can select a default without setting a model allowlist."""
    mid = _model(pg_conn, EDITOR, "Default only")
    agent = AgentsRepository(pg_conn).create(EDITOR, "Classic", "published", default_model_id=mid)
    doc = serialize_agent(pg_conn, agent, EDITOR)
    model = doc["spec"]["model"]
    assert model["default"] == "Default only"
    assert [m["ref"] for m in model["available"]] == [mid]
    assert model["available"][0]["default_only"] is True
    assert "sk-test" not in agent_to_yaml(doc)
    result = apply_import(pg_conn, EDITOR, doc)
    updated = AgentsRepository(pg_conn).get(result["agent_id"], EDITOR)
    assert updated["default_model_id"] == mid
    assert not updated.get("models")
    assert plan_import(pg_conn, ADMIN, doc)["models"][0]["status"] == "create"


def test_same_display_names_do_not_change_the_default_or_collapse_steps(pg_conn: Connection) -> None:
    """A model's display name alone is not a safe key, even for an unchanged file."""
    mid = _model(pg_conn, EDITOR, "Portable", upstream="first")
    other = _model(pg_conn, EDITOR, "Portable", upstream="second")
    agent = AgentsRepository(pg_conn).create(
        EDITOR, "Classic", "published", models=[mid, other], default_model_id=mid,
    )
    doc = serialize_agent(pg_conn, agent, EDITOR)
    model = doc["spec"]["model"]
    assert model["default"] == "custom-model-0"
    assert [m["key"] for m in model["available"]] == ["custom-model-0", "custom-model-1"]
    result = apply_import(pg_conn, EDITOR, doc)
    updated = AgentsRepository(pg_conn).get(result["agent_id"], EDITOR)
    assert updated["default_model_id"] == mid and updated["models"] == [mid, other]

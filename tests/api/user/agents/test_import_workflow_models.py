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
from docsgpt.core.model_registry import ModelRegistry
from docsgpt.core.model_settings import AvailableModel, ModelProvider
from docsgpt.core.settings import settings
from docsgpt.llm.credential_scope import DOCSGPT_BASE_URL
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.user_custom_models import UserCustomModelsRepository
from docsgpt.storage.db.repositories.workflows import WorkflowsRepository
from tests.api.user.agents.test_team_models_portability import BASE, _model
from tests.api.user.test_workspace_portability import (
    ADMIN, EDITOR, _node_config, _post, _team, _team_ws, _workflow_agent,
)

pytestmark = pytest.mark.integration

MISSING = "f76a401d-429e-4781-90ad-8f41a503c782"
STEP = "agent-1"
CHOICES = [{"step_id": STEP, "step_title": "Answer"}]
INHERIT = {"workflow_models": {STEP: {"decision": "inherit"}}}
RUN_CHOICE = {"workflow_default": True}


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


def _with_default(conn: Connection, owner: str, default: str, step: str | None = None) -> dict:
    """Set the workflow agent's run default independently of the saved step selection."""
    aid = str(_published(conn, owner, step)["id"])
    repo = AgentsRepository(conn)
    repo.update(aid, owner, {"default_model_id": default})
    return repo.get(aid, owner)


@pytest.mark.parametrize("selection", ["inherit", "same", "override"])
def test_run_default_and_step_model_round_trip_independently(pg_conn: Connection, selection: str) -> None:
    """Keep inherited steps empty and distinguish an override with the same display name."""
    default = _model(pg_conn, EDITOR, "Local", upstream="run")
    step = default if selection == "same" else None
    if selection == "override":
        step = _model(pg_conn, EDITOR, "Local", upstream="step")
    agent = _with_default(pg_conn, EDITOR, default, step)
    doc = parse_agent_yaml(agent_to_yaml(serialize_agent(pg_conn, agent, EDITOR)))
    model = doc["spec"]["model"]
    assert model["default"] == ("custom-model-1" if selection == "override" else "Local")
    assert _config(doc)["model_id"] == ("custom-model-0" if selection == "override" else "Local" if step else None)
    assert [m["ref"] for m in model["available"]] == ([step, default] if selection == "override" else [default])
    assert bool(model["available"][-1].get("default_only")) == (selection != "same")
    for action in ("updated", "created"):
        plan = plan_import(pg_conn, EDITOR, doc)
        assert plan["review"]["removals"] == [] and plan["model_choices"] == []
        result = apply_import(pg_conn, EDITOR, doc, {"review_token": plan["review"]["token"]})
        assert result["action"] == action
        saved = AgentsRepository(pg_conn).get(result["agent_id"], EDITOR)
        assert saved["default_model_id"] == default and not saved.get("models")
        assert _node_config(pg_conn, saved["workflow_id"], EDITOR)["model_id"] == step
        doc["metadata"] = {}


def test_a_catalog_run_default_stays_distinct_from_a_custom_step_name(pg_conn: Connection) -> None:
    """An explicit catalog default must not bind a custom model named like it."""
    step = _model(pg_conn, EDITOR, "catalog-model")
    agent = _with_default(pg_conn, EDITOR, "catalog-model", step)
    doc = serialize_agent(pg_conn, agent, EDITOR)
    assert doc["spec"]["model"]["default"] == "catalog-model"
    assert _config(doc)["model_id"] == "custom-model-0"
    with patch("docsgpt.api.user.agents.import_models.model_is_usable", return_value=True):
        result = apply_import(pg_conn, EDITOR, doc)
    saved = AgentsRepository(pg_conn).get(result["agent_id"], EDITOR)
    assert saved["default_model_id"] == "catalog-model"
    assert _node_config(pg_conn, saved["workflow_id"], EDITOR)["model_id"] == step


def test_a_draft_without_a_graph_keeps_its_team_default_and_hides_the_endpoint(pg_conn: Connection) -> None:
    """The run default is attached to the agent, even before a graph exists."""
    tid, owner = _team(pg_conn)
    mid = _model(pg_conn, owner)
    agent = AgentsRepository(pg_conn).create(
        owner, "Draft", "draft", agent_type="workflow", default_model_id=mid, created_by=ADMIN,
    )
    doc = serialize_agent(pg_conn, agent, owner, exporter=EDITOR)
    assert doc["spec"]["workflow"] is None
    assert doc["spec"]["model"]["default"] == "Team Llama"
    assert BASE not in agent_to_yaml(doc)
    assert BASE in agent_to_yaml(serialize_agent(pg_conn, agent, owner, exporter=ADMIN))
    result = apply_import(pg_conn, EDITOR, doc, workspace=_team_ws(tid, owner))
    assert AgentsRepository(pg_conn).get(result["agent_id"], owner)["default_model_id"] == mid


def test_a_deleted_default_and_step_need_separate_decisions(pg_conn: Connection) -> None:
    """Neither a removal token nor resolving only one selection can turn both into inheritance."""
    agent = _with_default(pg_conn, EDITOR, MISSING, MISSING)
    body = agent_to_yaml(serialize_agent(pg_conn, agent, EDITOR))
    assert MISSING not in body
    doc = parse_agent_yaml(body)
    assert doc["spec"]["model"]["default"] == {"unresolved": True}
    assert _config(doc)["model_id"] == {"unresolved": True}
    replacement = _model(pg_conn, EDITOR)
    app = Flask(__name__)
    plan = _post(app, pg_conn, ImportAgentPlan, EDITOR, {"yaml": body}).get_json()["plan"]
    assert plan["model_choices"] == [RUN_CHOICE, *CHOICES]
    assert MISSING not in json.dumps(plan)
    choose = {"workflow_default": {"decision": "replace", "model_id": replacement}}
    for pick in (choose, INHERIT, {"confirm_removals": plan["review"]["token"]}):
        response = _post(app, pg_conn, ImportAgent, EDITOR, {"yaml": body, "resolution": pick})
        assert response.status_code == 409 and response.get_json()["error"] == "import_model_resolution_required"
        assert MISSING not in response.get_data(as_text=True)
    resolution = {**choose, **INHERIT, "review_token": plan["review"]["token"]}
    response = _post(app, pg_conn, ImportAgent, EDITOR, {"yaml": body, "resolution": resolution})
    assert response.status_code == 200, response.get_json()
    saved = AgentsRepository(pg_conn).get(response.get_json()["agent_id"], EDITOR)
    assert saved["default_model_id"] == replacement
    assert not _node_config(pg_conn, saved["workflow_id"], EDITOR).get("model_id")


@pytest.mark.parametrize("change", ["deleted", "disabled"])
def test_losing_the_selected_team_model_after_review_cannot_switch_credentials(
    pg_conn: Connection, change: str,
) -> None:
    """Another account at the same endpoint remains available only as an explicit replacement."""
    tid, owner = _team(pg_conn)
    ws = _team_ws(tid, owner, "admin")
    alternate = _model(pg_conn, owner, "Other account")
    selected = _model(pg_conn, owner, "Selected account")
    repo = UserCustomModelsRepository(pg_conn)
    assert repo.update(alternate, owner, {"api_key_plaintext": "sk-other-account"})
    agent = _with_default(pg_conn, owner, selected, selected)
    doc = serialize_agent(pg_conn, agent, owner, exporter=ADMIN)
    plan = plan_import(pg_conn, ADMIN, doc, workspace=ws)
    assert plan["model_choices"] == []
    if change == "deleted":
        assert repo.delete(selected, owner)
    else:
        assert repo.update(selected, owner, {"enabled": False})
    with pytest.raises(ImportRefused) as exc:
        apply_import(pg_conn, ADMIN, doc, {"review_token": plan["review"]["token"]}, workspace=ws)
    assert exc.value.body["model_choices"] == [RUN_CHOICE, *CHOICES]
    assert _node_config(pg_conn, agent["workflow_id"], owner)["model_id"] == selected
    assert AgentsRepository(pg_conn).get(str(agent["id"]), owner)["default_model_id"] == selected
    choice = {"workflow_default": {"decision": "replace", "model_id": alternate}, **INHERIT}
    apply_import(pg_conn, ADMIN, doc, choice, workspace=ws)
    assert AgentsRepository(pg_conn).get(str(agent["id"]), owner)["default_model_id"] == alternate


@pytest.mark.parametrize("legacy", ["empty", "omitted", "unavailable"])
def test_changing_the_run_default_cannot_silently_redirect_inherited_steps(
    pg_conn: Connection, legacy: str,
) -> None:
    """A legacy or edited file needs a real decision even when the workflow block is omitted."""
    mid = _model(pg_conn, EDITOR)
    agent = _with_default(pg_conn, EDITOR, mid)
    doc = serialize_agent(pg_conn, agent, EDITOR)
    del doc["spec"]["workflow"]
    doc["spec"]["model"] = {} if legacy == "omitted" else {"default": "" if legacy == "empty" else MISSING}
    plan = plan_import(pg_conn, EDITOR, doc)
    assert plan["model_choices"] == [RUN_CHOICE]
    foreign = _model(pg_conn, ADMIN)
    for choice in ({}, {"decision": "replace", "model_id": foreign}, {"decision": "replace", "model_id": MISSING}):
        with pytest.raises(ImportRefused) as exc:
            apply_import(pg_conn, EDITOR, doc, {
                "workflow_default": choice, "confirm_removals": plan["review"]["token"],
            })
        assert exc.value.body["error"] == "import_model_resolution_required"
    assert AgentsRepository(pg_conn).get(str(agent["id"]), EDITOR)["default_model_id"] == mid
    result = apply_import(pg_conn, EDITOR, doc, {
        "workflow_default": {"decision": "inherit"}, "review_token": plan["review"]["token"],
    })
    saved = AgentsRepository(pg_conn).get(result["agent_id"], EDITOR)
    assert not saved.get("default_model_id") and saved["workflow_id"] == agent["workflow_id"]


def test_importing_a_run_default_into_another_workspace_requires_its_key_or_a_choice(pg_conn: Connection) -> None:
    """Adding a model with a key resolves the run default without pinning an inherited step."""
    agent = _with_default(pg_conn, ADMIN, _model(pg_conn, ADMIN, "Portable"))
    doc = serialize_agent(pg_conn, agent, ADMIN)
    plan = plan_import(pg_conn, EDITOR, doc)
    assert plan["model_choices"] == [{**RUN_CHOICE, "create_model": "Portable"}]
    with pytest.raises(ImportRefused):
        apply_import(pg_conn, EDITOR, doc)
    with patch("docsgpt.api.user.agents.portability.validate_user_base_url"):
        result = apply_import(pg_conn, EDITOR, doc, {"models": {"Portable": {"api_key": "sk-new"}}})
    created = AgentsRepository(pg_conn).get(result["agent_id"], EDITOR)
    assert UserCustomModelsRepository(pg_conn).get(created["default_model_id"], EDITOR)["display_name"] == "Portable"
    assert not _node_config(pg_conn, created["workflow_id"], EDITOR).get("model_id")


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


def test_replacing_a_step_with_a_hosted_alias_needs_opt_in_at_plan_and_apply(
    pg_conn: Connection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Apply the same hosted destination rule to an imported choice as to the workspace picker."""
    monkeypatch.setattr(settings, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(settings, "ENABLE_HOSTED_DOCSGPT", True)
    agent = _published(pg_conn, EDITOR)
    doc = serialize_agent(pg_conn, agent, EDITOR)
    alias = _model(pg_conn, EDITOR, "Analysis", base_url=DOCSGPT_BASE_URL + "/v1")
    offered = plan_import(pg_conn, EDITOR, doc)["replacement_models"]
    assert {"id": alias, "name": "Analysis", "hosted_docsgpt": True} in offered
    assert DOCSGPT_BASE_URL not in json.dumps(offered)
    monkeypatch.setattr(settings, "ENABLE_HOSTED_DOCSGPT", False)
    plan = plan_import(pg_conn, EDITOR, doc)
    assert alias not in {choice["id"] for choice in plan["replacement_models"]}
    with pytest.raises(ImportRefused) as exc:
        apply_import(pg_conn, EDITOR, doc, _replace(alias))
    assert exc.value.body["error"] == "import_model_resolution_required"
    assert _node_config(pg_conn, agent["workflow_id"], EDITOR)["model_id"] == MISSING


def test_a_file_cannot_add_a_disabled_hosted_model_by_supplying_a_key(
    pg_conn: Connection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A portable custom model cannot opt its destination workspace in to hosted requests."""
    monkeypatch.setattr(settings, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(settings, "ENABLE_HOSTED_DOCSGPT", True)
    source = _published(pg_conn, ADMIN, _model(pg_conn, ADMIN, "Portable", base_url=DOCSGPT_BASE_URL))
    doc = serialize_agent(pg_conn, source, ADMIN)
    plan = plan_import(pg_conn, EDITOR, doc)
    assert plan["models"][0]["status"] == "create"
    assert plan["models"][0]["hosted_docsgpt"] is True
    monkeypatch.setattr(settings, "ENABLE_HOSTED_DOCSGPT", False)
    plan = plan_import(pg_conn, EDITOR, doc)
    assert plan["models"][0]["status"] == "unavailable"
    assert plan["model_choices"] == CHOICES
    with patch("docsgpt.api.user.agents.portability.validate_user_base_url"), pytest.raises(ImportRefused):
        apply_import(pg_conn, EDITOR, doc, {"models": {"Portable": {"api_key": "test-key"}}})
    assert not UserCustomModelsRepository(pg_conn).list_for_user(EDITOR)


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


def test_a_file_naming_a_hidden_model_imports_cleanly(pg_conn: Connection) -> None:
    """A hidden model still runs, so a file that names one needs no decision; it is no suggested replacement."""
    hidden = AvailableModel("acme-1", ModelProvider.OPENAI, "Acme 1", hidden=True)
    offered = AvailableModel("acme-2", ModelProvider.OPENAI, "Acme 2")
    registry = ModelRegistry.get_instance()
    with patch.object(registry, "models", {m.id: m for m in (hidden, offered)}), \
            patch.object(registry, "default_model_id", "acme-2"):
        doc = serialize_agent(pg_conn, _published(pg_conn, EDITOR, "acme-1"), EDITOR)
        plan = plan_import(pg_conn, EDITOR, doc)
        assert plan["model_choices"] == []
        # A step that needs another model is offered the visible ones alone.
        _config(doc)["model_id"] = "gone"
        plan = plan_import(pg_conn, EDITOR, doc)
        assert plan["model_choices"] == CHOICES
        assert [m["id"] for m in plan["replacement_models"]] == ["acme-2"]
        _config(doc)["model_id"] = "acme-1"
        doc["metadata"] = {}
        assert apply_import(pg_conn, EDITOR, doc)["action"] == "created"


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


@pytest.mark.parametrize(("upstream", "key"), [("  ", "test-key"), ("llama", "  "), ("llama", 123)])
def test_an_incomplete_model_cannot_resolve_an_imported_step(
    pg_conn: Connection, upstream: str, key: object,
) -> None:
    """Require the same nonblank model id and key as a custom model created in Settings."""
    source = _published(pg_conn, ADMIN, _model(pg_conn, ADMIN, name="Portable"))
    doc = serialize_agent(pg_conn, source, ADMIN)
    doc["spec"]["model"]["available"][0]["upstream_model_id"] = upstream
    if not upstream.strip():
        plan = plan_import(pg_conn, EDITOR, doc)
        assert plan["models"][0]["status"] == "unavailable"
        assert plan["model_choices"] == CHOICES
    with patch("docsgpt.api.user.agents.portability.validate_user_base_url"), pytest.raises(ImportRefused) as exc:
        apply_import(pg_conn, EDITOR, doc, {"models": {"Portable": {"api_key": key}}})
    assert exc.value.body["error"] == "import_model_resolution_required"
    assert not UserCustomModelsRepository(pg_conn).list_for_user(EDITOR)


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


@pytest.mark.parametrize(("upstream", "key"), [("llama", None), ("llama", "   "), ("  ", "test-key")])
def test_an_unusable_custom_model_is_never_an_offered_replacement(
    pg_conn: Connection, upstream: str, key: str | None,
) -> None:
    """Reject incomplete legacy rows and credentials lost during key rotation."""
    agent = _published(pg_conn, EDITOR)
    mid = _model(pg_conn, EDITOR, upstream=upstream)
    doc = serialize_agent(pg_conn, agent, EDITOR)
    with patch.object(UserCustomModelsRepository, "_decrypt_api_key", return_value=key):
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

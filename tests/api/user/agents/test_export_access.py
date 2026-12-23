"""An export needs the caller's own rights to every item, including a graph's dependencies."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Optional
from unittest.mock import patch

import pytest
from flask import Flask, Response, request
from sqlalchemy import Connection, text

import docsgpt.api.user  # noqa: F401
from docsgpt.agents.default_tools import default_tool_id
from docsgpt.agents.tool_executor import API_TOOL_SECRETS_KEY
from docsgpt.api.user.agents.portability import ExportAccessDenied, ExportAgent, parse_agent_yaml, serialize_agent
from docsgpt.api.user.agents.routes import AdoptAgent
from docsgpt.api.user.resource_access import ResourceAccess, ref_access, resolve
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.folders import FolderItemsRepository
from docsgpt.storage.db.repositories.prompts import PromptsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.repositories.team_item_shares import TeamItemSharesRepository
from docsgpt.storage.db.repositories.team_resource_grants import TeamResourceGrantsRepository
from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
from docsgpt.storage.db.repositories.teams import TeamsRepository
from docsgpt.storage.db.repositories.user_custom_models import UserCustomModelsRepository
from docsgpt.storage.db.repositories.user_tools import UserToolsRepository
from tests.api.user.test_workspace_portability import (
    ADMIN, EDITOR, VIEWER, _export, _folder, _patch_db, _team, _workflow_agent,
)

pytestmark = pytest.mark.integration
OWNER = "alice"
SYSTEM = "__system__"


@pytest.fixture
def app() -> Flask:
    """A request with real repositories and no external services."""
    return Flask(__name__)


def _resources(conn: Connection, owner: str) -> dict[str, str]:
    """Create one of each shareable dependency, including credential material."""
    return {
        "source": str(SourcesRepository(conn).create("Private handbook", user_id=owner, type="file")["id"]),
        "prompt": str(PromptsRepository(conn).create(owner, "Private instructions", "private body",
                                                     created_by=ADMIN)["id"]),
        "tool": str(UserToolsRepository(conn).create(
            owner, "brave", custom_name="Private search", created_by=ADMIN,
            config={"encrypted_credentials": "sealed-secret", "region": "US", "token": "secret-token"},
            config_requirements={"region": {}, "token": {"secret": True}},
        )["id"]),
    }


def _assert_refused(response: Response, *blocked: tuple[str, str]) -> dict[str, dict]:
    """No file, exactly the ``(type, id)`` items that block it, and none of their contents.

    Returns:
        The refused items by id.
    """
    assert response.status_code == 403
    body = response.get_json()
    assert body["error"] == "export_access_required"
    assert "Content-Disposition" not in response.headers
    assert not any(v in response.get_data(as_text=True) for v in (
        "private body", "secret-token", "sealed-secret", "private.invalid", "upstream",
    ))
    assert {(i["type"], i["id"]) for i in body["items"]} == set(blocked)
    assert all((i["name"] or i["id"]) in body["message"] for i in body["items"])
    return {i["id"]: i for i in body["items"]}


@pytest.mark.parametrize("graph", [False, True])
@pytest.mark.parametrize("kind", ["source", "tool", "prompt"])
def test_mixed_personal_grants_and_revocation(app: Flask, pg_conn: Connection, graph: bool, kind: str) -> None:
    """An agent editor needs their own edit grant even on dependencies its owner can use."""
    tid, _ = _team(pg_conn)
    shared = _resources(pg_conn, OWNER)
    grants = TeamResourceGrantsRepository(pg_conn)
    local = _resources(pg_conn, EDITOR)
    tools = [local["tool"], default_tool_id("read_document"), shared["tool"]]
    if graph:
        agent = _workflow_agent(pg_conn, OWNER, {"config": {
            "tools": tools, "sources": [local["source"], shared["source"]], "prompt_id": shared["prompt"],
        }})
    else:
        agent = AgentsRepository(pg_conn).create(
            OWNER, "Bot", "published", prompt_id=shared["prompt"], tools=tools,
            source_id=local["source"], extra_source_ids=[shared["source"]],
            resource_sponsors={f"tool:{local['tool']}": EDITOR},
        )
    aid = str(agent["id"])
    grants.grant(tid, "agent", aid, OWNER, OWNER, "editor")
    for key, rid in shared.items():
        grants.grant(tid, key, rid, OWNER, OWNER, "viewer" if key == kind else "editor")
    refused = _assert_refused(_export(app, pg_conn, EDITOR, aid), (kind, shared[kind]))
    # A Viewer sees the item, so the refusal names it and says what to ask for.
    names = {"source": "Private handbook", "tool": "Private search", "prompt": "Private instructions"}
    assert refused[shared[kind]]["name"] == names[kind]
    assert refused[shared[kind]]["reason"] == "access"
    assert not AgentsRepository(pg_conn).get(aid, OWNER)["slug"]

    grants.grant(tid, kind, shared[kind], OWNER, OWNER, "editor")
    response = _export(app, pg_conn, EDITOR, aid)
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    spec = parse_agent_yaml(body)["spec"]
    assert [t["ref"] for t in spec["tools"]] == tools
    assert spec["tools"][2]["config"] == {"region": "US"}
    assert [s["ref"] for s in spec["sources"]] == [local["source"], shared["source"]]
    assert "private body" in body and "secret-token" not in body and "sealed-secret" not in body
    if graph:
        step = next(n for n in spec["workflow"]["nodes"] if n["type"] == "agent")
        assert step["config"]["config"]["prompt_id"] == "prompt-0"
        assert step["config"]["config"]["tools"] == ["tool-0", "tool-1", "tool-2"]
    grants.revoke(tid, kind, shared[kind])
    refused = _assert_refused(_export(app, pg_conn, EDITOR, aid), (kind, shared[kind]))
    # The agent and workflow pages still name an item that runs for the owner.
    assert refused[shared[kind]]["name"] == names[kind]
    # The owner has no rights to the editor's dependencies, even with a sponsor. A step's item that
    # doesn't run and that the reader can't see stays unnamed, as in the workflow builder.
    refused = _assert_refused(
        _export(app, pg_conn, OWNER, aid), ("tool", local["tool"]), ("source", local["source"]),
    )
    assert refused[local["source"]]["name"] == (None if graph else "Private handbook")


@pytest.mark.parametrize("graph", [False, True])
def test_receiving_team_needs_edit_in_both_teams(app: Flask, pg_conn: Connection, graph: bool) -> None:
    """A Viewer share alone is insufficient. An independent Editor role is sufficient unless locked."""
    receiving, principal = _team(pg_conn)
    sending, other = _team(pg_conn, "sue", "Sending")
    refs = _resources(pg_conn, other)
    for kind, rid in refs.items():
        TeamItemSharesRepository(pg_conn).share(sending, receiving, kind, rid, "sue")
    if graph:
        agent = _workflow_agent(pg_conn, principal, {
            "tools": [refs["tool"]], "sources": [refs["source"]], "prompt_id": refs["prompt"],
        })
    else:
        agent = AgentsRepository(pg_conn).create(
            principal, "Bot", "published", created_by=ADMIN, prompt_id=refs["prompt"],
            tools=[refs["tool"]], source_id=refs["source"],
        )
    aid = str(agent["id"])
    refused = _assert_refused(_export(app, pg_conn, OWNER, aid), *refs.items())
    assert {i["reason"] for i in refused.values()} == {"access"}
    response = _export(app, pg_conn, EDITOR, aid)
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert all(label in body for label in ("private body", "Private search", "Private handbook"))
    assert "secret-token" not in body and "sealed-secret" not in body
    TeamsRepository(pg_conn).set_outside_policy(sending, "locked")
    response = _export(app, pg_conn, EDITOR, aid)
    # Nobody can get past a locked team, so the refusal must not send the person to ask for access.
    assert {i["reason"] for i in _assert_refused(response, *refs.items()).values()} == {"team_locked"}
    assert "need Editor access" not in response.get_json()["message"]


def test_folders_and_sources_below_them_require_edit(app: Flask, pg_conn: Connection) -> None:
    """An otherwise editable tree cannot carry a viewer-only source nested inside it."""
    tid, principal = _team(pg_conn)
    top = _folder(pg_conn, principal, "Private top")
    sub = _folder(pg_conn, principal, "Private sub", top)
    foreign, foreign_principal = _team(pg_conn, "sue", "Sending")
    source = _resources(pg_conn, foreign_principal)["source"]
    TeamItemSharesRepository(pg_conn).share(foreign, tid, "source", source, "sue")
    FolderItemsRepository(pg_conn).file(principal, "source", source, sub)
    aid = str(_workflow_agent(pg_conn, principal, {"folders": [top]})["id"])
    refused = _assert_refused(_export(app, pg_conn, OWNER, aid), ("source", source))
    assert refused[source]["name"] == "Private handbook"
    assert _export(app, pg_conn, EDITOR, aid).status_code == 200
    assert _export(app, pg_conn, VIEWER, aid).status_code == 403


@pytest.mark.parametrize("run_default", [False, True])
def test_private_model_is_not_exported_through_an_agent_grant(
    app: Flask, pg_conn: Connection, run_default: bool,
) -> None:
    """A personal model has no grants, even on an editable agent."""
    tid, _ = _team(pg_conn)
    mid = str(UserCustomModelsRepository(pg_conn).create(
        OWNER, "upstream", "Private model", "https://private.invalid", "secret-token",
    )["id"])
    aid = str(_workflow_agent(pg_conn, OWNER, {} if run_default else {"model_id": mid})["id"])
    if run_default:
        AgentsRepository(pg_conn).update(aid, OWNER, {"default_model_id": mid})
    TeamResourceGrantsRepository(pg_conn).grant(tid, "agent", aid, OWNER, OWNER, "editor")
    response = _export(app, pg_conn, EDITOR, aid)
    refused = _assert_refused(response, ("model", mid))
    # The builder shows a step's Editor the owner's models. Nobody can be given access to one.
    assert refused[mid] == {"type": "model", "id": mid, "name": "Private model", "reason": "private"}
    assert "need Editor access" not in response.get_json()["message"]


def test_a_workflow_default_must_belong_to_the_agent_owner(app: Flask, pg_conn: Connection) -> None:
    """Even an agent owner cannot carry someone else's custom model in a draft without a graph."""
    mid = str(UserCustomModelsRepository(pg_conn).create(
        EDITOR, "upstream", "Private model", "https://private.invalid", "secret-token",
    )["id"])
    agent = AgentsRepository(pg_conn).create(OWNER, "Pipeline", "draft", agent_type="workflow", default_model_id=mid)
    refused = _assert_refused(_export(app, pg_conn, OWNER, str(agent["id"])), ("model", mid))
    assert refused[mid]["name"] is None


def _model(conn: Connection, owner: str) -> str:
    """A custom model with an endpoint and a key."""
    return str(UserCustomModelsRepository(conn).create(
        owner, "upstream", "Private model", "https://private.invalid", "secret-token",
    )["id"])


def _exported_spec(app: Flask, conn: Connection, user: str, agent: dict, *gone: str) -> dict:
    """The ``spec`` of a successful export, which names none of the ``gone`` ids or any system item."""
    response = _export(app, conn, user, str(agent["id"]))
    assert response.status_code == 200, response.get_json()
    body = response.get_data(as_text=True)
    assert not any(v in body for v in (*gone, "Private", "private body"))
    return parse_agent_yaml(body)["spec"]


def test_an_adopted_templates_system_items_stay_out_of_the_file(app: Flask, pg_conn: Connection) -> None:
    """Adoption copies ids of the template's own rows, which neither a run nor an export of the copy can use."""
    system = _resources(pg_conn, SYSTEM)
    extra = str(SourcesRepository(pg_conn).create("Private extra", user_id=SYSTEM, type="file")["id"])
    template = AgentsRepository(pg_conn).create(
        SYSTEM, "Template", "template", source_id=system["source"], extra_source_ids=[extra],
        prompt_id=system["prompt"], tools=[system["tool"], default_tool_id("read_document")],
    )

    @contextmanager
    def _session() -> Iterator[Connection]:
        yield pg_conn

    with patch("docsgpt.api.user.agents.routes.db_session", _session), app.test_request_context(
        f"/api/adopt_agent?id={template['id']}", method="POST",
    ):
        request.decoded_token = {"sub": OWNER}
        adopted_id = AdoptAgent().post().get_json()["agent"]["id"]
    adopted = AgentsRepository(pg_conn).get(adopted_id, OWNER)
    assert str(adopted["source_id"]) == system["source"]
    assert [str(s) for s in adopted["extra_source_ids"]] == [extra]
    assert str(adopted["prompt_id"]) == system["prompt"]
    # The run leaves out the same items and uses the default prompt.
    for kind, rid in (("source", system["source"]), ("source", extra), ("prompt", system["prompt"])):
        assert ref_access(pg_conn, "agent", adopted, kind, rid).principal is None

    spec = _exported_spec(app, pg_conn, OWNER, adopted, extra, *system.values())
    assert spec["sources"] == [] and spec["prompt"] == "default"
    assert [t["type"] for t in spec["tools"]] == ["read_document"]


@pytest.mark.parametrize("ref", ["source_id", "extra_source_ids", "prompt_id"])
def test_one_system_reference_is_dropped_and_the_rest_kept(app: Flask, pg_conn: Connection, ref: str) -> None:
    """Each of the three references adoption copies is left out on its own."""
    rid = _resources(pg_conn, SYSTEM)["prompt" if ref == "prompt_id" else "source"]
    own = str(SourcesRepository(pg_conn).create("Handbook", user_id=OWNER, type="file")["id"])
    refs = {"extra_source_ids": [own], ref: [rid, own] if ref == "extra_source_ids" else rid}
    agent = AgentsRepository(pg_conn).create(OWNER, "Bot", "published", **refs)
    spec = _exported_spec(app, pg_conn, OWNER, agent, rid)
    assert [s["ref"] for s in spec["sources"]] == [own]
    assert spec["prompt"] == "default"


def test_deleted_tools_and_models_are_dropped_from_the_file(app: Flask, pg_conn: Connection) -> None:
    """Their ids stay on the agent. An import must not see a marker meant for a workflow's models."""
    tool, model = _resources(pg_conn, OWNER)["tool"], _model(pg_conn, OWNER)
    kept = default_tool_id("read_document")
    agent = AgentsRepository(pg_conn).create(
        OWNER, "Bot", "published", tools=[tool, kept], models=[model, "gpt-4o"], default_model_id=model,
    )
    UserToolsRepository(pg_conn).delete(tool, OWNER)
    UserCustomModelsRepository(pg_conn).delete(model, OWNER)
    spec = _exported_spec(app, pg_conn, OWNER, agent, tool, model)
    assert [t["ref"] for t in spec["tools"]] == [kept]
    assert spec["model"] == {"default": "", "available": ["gpt-4o"]}


def test_a_grant_that_outlives_its_item_does_not_block_the_file(app: Flask, pg_conn: Connection) -> None:
    """Deleted means the row is gone, whatever access is still on record."""
    tid, _ = _team(pg_conn)
    tool = _resources(pg_conn, OWNER)["tool"]
    agent = AgentsRepository(pg_conn).create(EDITOR, "Bot", "published", tools=[tool])
    TeamResourceGrantsRepository(pg_conn).grant(tid, "tool", tool, OWNER, OWNER, "editor")
    pg_conn.execute(text("DELETE FROM user_tools WHERE id = CAST(:id AS uuid)"), {"id": tool})
    assert _exported_spec(app, pg_conn, EDITOR, agent, tool)["tools"] == []


@pytest.mark.parametrize("missing", ["6f1f3c52-8a6e-4a53-9d0e-2f6f0f7b1c11", "not-an-id"])
def test_a_step_drops_what_was_deleted(app: Flask, pg_conn: Connection, missing: str) -> None:
    """A graph keeps the ids of deleted items. Its file carries what the step runs with."""
    own = str(SourcesRepository(pg_conn).create("Handbook", user_id=OWNER, type="file")["id"])
    agent = _workflow_agent(pg_conn, OWNER, {
        "tools": [missing], "sources": [missing, own], "folders": [missing], "prompt_id": missing,
    })
    spec = _exported_spec(app, pg_conn, OWNER, agent, missing)
    step = next(n for n in spec["workflow"]["nodes"] if n["type"] == "agent")["config"]
    assert (step["tools"], step["sources"], step["folders"]) == ([], ["Handbook"], [])
    assert step["prompt_id"] == "default"
    assert [s["ref"] for s in spec["sources"]] == [own] and spec["tools"] == [] and "prompts" not in spec


def test_a_system_workflow_and_its_items_are_dropped(app: Flask, pg_conn: Connection) -> None:
    """A run can't read a template's own graph either."""
    system_flow = _workflow_agent(pg_conn, SYSTEM, {})
    agent = AgentsRepository(pg_conn).create(
        OWNER, "Flow", "draft", agent_type="workflow", workflow_id=str(system_flow["workflow_id"]),
    )
    assert _exported_spec(app, pg_conn, OWNER, agent)["workflow"] is None


def test_someone_elses_workflow_refuses_the_file(app: Flask, pg_conn: Connection) -> None:
    """A graph has no access of its own, so the refusal gives its id and not its name."""
    theirs = str(_workflow_agent(pg_conn, EDITOR, {})["workflow_id"])
    agent = AgentsRepository(pg_conn).create(OWNER, "Flow", "draft", agent_type="workflow", workflow_id=theirs)
    refused = _assert_refused(_export(app, pg_conn, OWNER, str(agent["id"])), ("workflow", theirs))
    assert refused[theirs]["name"] is None and refused[theirs]["reason"] == "private"


def test_a_refusal_names_every_item_at_once(app: Flask, pg_conn: Connection) -> None:
    """The owner learns all that blocks the file, with what can be asked for apart from what can't."""
    theirs = _resources(pg_conn, EDITOR)
    folder = _folder(pg_conn, EDITOR, "Private folder")
    gone = str(uuid.uuid4())
    agent = AgentsRepository(pg_conn).create(
        OWNER, "Bot", "published", source_id=theirs["source"], tools=[theirs["tool"], gone],
        prompt_id=theirs["prompt"], knowledge_folder_ids=[folder],
    )
    response = _export(app, pg_conn, OWNER, str(agent["id"]))
    refused = _assert_refused(response, *theirs.items(), ("folder", folder))
    assert {i["name"] for i in refused.values()} == {
        "Private handbook", "Private instructions", "Private search", "Private folder",
    }
    assert {i["reason"] for rid, i in refused.items() if rid != folder} == {"access"}
    assert refused[folder]["reason"] == "private"
    assert 'Tool "Private search"' in response.get_json()["message"]


def test_a_source_inside_a_folder_is_named_only_to_someone_who_sees_it(app: Flask, pg_conn: Connection) -> None:
    """The agent page names what is attached, not a source that reaches the agent through a folder."""
    folder = _folder(pg_conn, OWNER, "Rates")
    source = _resources(pg_conn, EDITOR)["source"]
    FolderItemsRepository(pg_conn).file(OWNER, "source", source, folder)
    agent = AgentsRepository(pg_conn).create(OWNER, "Bot", "published", knowledge_folder_ids=[folder])
    refused = _assert_refused(_export(app, pg_conn, OWNER, str(agent["id"])), ("source", source))
    assert refused[source]["name"] is None


def test_a_team_folder_needs_editor_and_only_the_folder_is_listed(app: Flask, pg_conn: Connection) -> None:
    """A Viewer can be made an Editor. The sources below a refused folder aren't theirs to learn about."""
    _, principal = _team(pg_conn)
    folder = _folder(pg_conn, principal, "Rates")
    FolderItemsRepository(pg_conn).file(principal, "source", _resources(pg_conn, principal)["source"], folder)
    agent = AgentsRepository(pg_conn).create(VIEWER, "Bot", "published", knowledge_folder_ids=[folder])
    refused = _assert_refused(_export(app, pg_conn, VIEWER, str(agent["id"])), ("folder", folder))
    assert refused[folder]["name"] == "Rates" and refused[folder]["reason"] == "access"


def test_a_tokens_source_filter_reaches_into_a_folder(app: Flask, pg_conn: Connection) -> None:
    """A folder can't carry a source the token may not read."""
    folder = _folder(pg_conn, OWNER, "Rates")
    source = _resources(pg_conn, OWNER)["source"]
    FolderItemsRepository(pg_conn).file(OWNER, "source", source, folder)
    agent = AgentsRepository(pg_conn).create(OWNER, "Bot", "published", knowledge_folder_ids=[folder])
    with _patch_db(pg_conn), app.test_request_context(f"/api/export_agent?id={agent['id']}"):
        request.decoded_token = {
            "sub": OWNER, "auth_method": "pat", "pat_id": "t1", "scopes": ["agents:read"],
            "resource_filter": {"sources": []},
        }
        refused = _assert_refused(ExportAgent().get(), ("source", source))
    assert refused[source]["name"] is None and refused[source]["reason"] == "token"


def test_an_agent_read_under_another_owner_is_never_serialized(pg_conn: Connection) -> None:
    """A row that changed owner after the route's check gets the general refusal."""
    agent = AgentsRepository(pg_conn).create(OWNER, "Bot", "published")
    with pytest.raises(ExportAccessDenied) as refused:
        serialize_agent(pg_conn, agent, EDITOR)
    assert refused.value.items == []


@pytest.mark.parametrize("change", ["left", "demoted", "locked"])
def test_a_team_change_during_the_export_refuses_the_file(app: Flask, pg_conn: Connection, change: str) -> None:
    """The caller's access to the agent can pass just before the team stops letting them export."""
    tid, principal = _team(pg_conn)
    aid = str(AgentsRepository(pg_conn).create(principal, "Bot", "published")["id"])
    could_export = []

    def resolve_then_change(conn: Connection, *args: str) -> Optional[ResourceAccess]:
        access = resolve(conn, *args)
        could_export.append(access.can("export"))
        if change == "left":
            TeamMembersRepository(conn).remove_member(tid, EDITOR)
        elif change == "demoted":
            TeamMembersRepository(conn).set_manual_role(tid, EDITOR, "team_viewer")
        else:
            TeamsRepository(conn).set_outside_policy(tid, "locked")
        return access

    with patch("docsgpt.api.user.agents.export_access.resolve", resolve_then_change):
        response = _export(app, pg_conn, EDITOR, aid)
    assert could_export == [True]
    _assert_refused(response)
    assert not AgentsRepository(pg_conn).get(aid, principal)["slug"]


@pytest.mark.parametrize("family", ["agents", "sources", "tools", "prompts", "workflows"])
def test_export_respects_the_tokens_resource_filters(app: Flask, pg_conn: Connection, family: str) -> None:
    """An owner's token restricted on a dependency family cannot read it through export."""
    refs = _resources(pg_conn, OWNER)
    agent = _workflow_agent(pg_conn, OWNER, {
        "tools": [refs["tool"]], "sources": [refs["source"]], "prompt_id": refs["prompt"],
    })
    with _patch_db(pg_conn), app.test_request_context(f"/api/export_agent?id={agent['id']}"):
        request.decoded_token = {
            "sub": OWNER, "auth_method": "pat", "pat_id": "t1", "scopes": ["agents:read"],
            "resource_filter": {family: []},
        }
        response = ExportAgent().get()
    blocked = {
        "agents": ("agent", str(agent["id"])), "workflows": ("workflow", str(agent["workflow_id"])),
        **{f"{kind}s": (kind, rid) for kind, rid in refs.items()},
    }[family]
    refused = _assert_refused(response, blocked)
    # Outside the token's reach, so it gets the id the agent carries and no name.
    assert refused[blocked[1]]["name"] is None and refused[blocked[1]]["reason"] == "token"
    assert "need Editor access" not in response.get_json()["message"]


def test_shared_tools_keep_their_secrets_even_with_stale_requirements(app: Flask, pg_conn: Connection) -> None:
    """URLs, action headers and encrypted credentials must never escape with a shared tool."""
    tid, _ = _team(pg_conn)
    url = "https://example:secret-password@example.com/path?key=secret-query#secret-fragment"
    credentials = {
        field: f"secret-{field}"
        for field in (
            API_TOOL_SECRETS_KEY, "encrypted_credentials", "auth_credentials", "oauth_task_id",
            "api_key", "password", "bearer_token", "token",
        )
    }
    tool = UserToolsRepository(pg_conn).create(
        OWNER, "api_tool",
        config={
            "actions": {"fetch": {"url": url, "headers": {"properties": {
                "Authorization": {"value": "secret-header", "filled_by_llm": False},
            }}}},
            **credentials, "server_url": url, "headers": {"key": "secret-header"},
        },
        config_requirements={
            k: {"secret": False} for k in ("actions", "server_url", "headers", *credentials)
        },
    )
    tool_id = str(tool["id"])
    TeamResourceGrantsRepository(pg_conn).grant(tid, "tool", tool_id, OWNER, OWNER, "editor")
    aid = str(AgentsRepository(pg_conn).create(EDITOR, "Bot", "draft", tools=[tool_id])["id"])
    response = _export(app, pg_conn, EDITOR, aid)
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "secret-" not in body
    [entry] = parse_agent_yaml(body)["spec"]["tools"]
    assert entry["config"]["actions"]["fetch"]["url"] == "https://example.com/path"

"""An export needs the caller's own rights to every item, including a graph's dependencies."""

from __future__ import annotations

import uuid

import pytest
from flask import Flask, Response, request
from sqlalchemy import Connection

import docsgpt.api.user  # noqa: F401
from docsgpt.agents.default_tools import default_tool_id
from docsgpt.agents.tool_executor import API_TOOL_SECRETS_KEY
from docsgpt.api.user.agents.portability import ExportAgent, parse_agent_yaml
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.folders import FolderItemsRepository
from docsgpt.storage.db.repositories.prompts import PromptsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.repositories.team_item_shares import TeamItemSharesRepository
from docsgpt.storage.db.repositories.team_resource_grants import TeamResourceGrantsRepository
from docsgpt.storage.db.repositories.teams import TeamsRepository
from docsgpt.storage.db.repositories.user_custom_models import UserCustomModelsRepository
from docsgpt.storage.db.repositories.user_tools import UserToolsRepository
from tests.api.user.test_workspace_portability import (
    ADMIN, EDITOR, VIEWER, _export, _folder, _patch_db, _team, _workflow_agent,
)

pytestmark = pytest.mark.integration
OWNER = "alice"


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


def _assert_refused(response: Response, *private: str) -> None:
    """Every denied dependency looks the same, even when the item no longer exists."""
    assert response.status_code == 403
    assert response.get_json()["error"] == "export_access_required"
    assert "Editor" in response.get_json()["message"]
    assert "Content-Disposition" not in response.headers
    body = response.get_data(as_text=True)
    assert not any(v in body for v in ("Private", "private body", "secret-token", "sealed-secret", *private))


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
    _assert_refused(_export(app, pg_conn, EDITOR, aid), *shared.values(), *local.values())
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
    _assert_refused(_export(app, pg_conn, EDITOR, aid), *shared.values())
    # The owner has no rights to the editor's dependencies, even with a sponsor.
    _assert_refused(_export(app, pg_conn, OWNER, aid), *local.values())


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
    _assert_refused(_export(app, pg_conn, OWNER, aid), *refs.values())
    response = _export(app, pg_conn, EDITOR, aid)
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert all(label in body for label in ("private body", "Private search", "Private handbook"))
    assert "secret-token" not in body and "sealed-secret" not in body
    TeamsRepository(pg_conn).set_outside_policy(sending, "locked")
    _assert_refused(_export(app, pg_conn, EDITOR, aid), *refs.values())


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
    _assert_refused(_export(app, pg_conn, OWNER, aid), source, top, sub)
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
    _assert_refused(_export(app, pg_conn, EDITOR, aid), mid, "private.invalid")


def test_a_workflow_default_must_belong_to_the_agent_owner(app: Flask, pg_conn: Connection) -> None:
    """Even an agent owner cannot carry someone else's custom model in a draft without a graph."""
    mid = str(UserCustomModelsRepository(pg_conn).create(
        EDITOR, "upstream", "Private model", "https://private.invalid", "secret-token",
    )["id"])
    agent = AgentsRepository(pg_conn).create(OWNER, "Pipeline", "draft", agent_type="workflow", default_model_id=mid)
    _assert_refused(_export(app, pg_conn, OWNER, str(agent["id"])), mid, "private.invalid")


def test_dangling_reference_refuses_the_whole_file(app: Flask, pg_conn: Connection) -> None:
    """Deleted and inaccessible resources get the same generic refusal."""
    missing = str(uuid.uuid4())
    aid = str(_workflow_agent(pg_conn, OWNER, {"tools": [missing]})["id"])
    _assert_refused(_export(app, pg_conn, OWNER, aid), missing)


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
        _assert_refused(ExportAgent().get(), *refs.values())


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

"""Tests for agent YAML export/import (docsgpt.api.user.agents.portability).

These exercise real SQL against the ephemeral ``pg_conn`` fixture, calling
the dependency-injected serialize/plan/apply functions directly so the
logic is covered without a running Flask app.
"""

from __future__ import annotations

from unittest.mock import Mock

import pytest
from flask import Flask
from sqlalchemy import Connection

from docsgpt.agents.default_tools import default_tool_id
from docsgpt.api.user.agents.portability import (
    API_VERSION,
    AgentImportError,
    agent_to_yaml,
    apply_import,
    ensure_agent_slug,
    parse_agent_yaml,
    plan_import,
    serialize_agent,
)
from docsgpt.guardrails.config import AgentConfig
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.prompts import PromptsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.repositories.user_tools import UserToolsRepository
from docsgpt.storage.db.repositories.workflow_nodes import WorkflowNodesRepository
from docsgpt.storage.db.repositories.workflows import WorkflowsRepository


pytestmark = pytest.mark.integration


def _make_agent(conn, user, **kwargs):
    defaults = dict(description="d", chunks=2, retriever="classic")
    defaults.update(kwargs)
    return AgentsRepository(conn).create(user, kwargs.pop("name", "Bot"), "published", **defaults)


def _doc(**spec):
    spec.setdefault("name", "Imported")
    return {
        "apiVersion": API_VERSION,
        "kind": "Agent",
        "metadata": {"slug": spec.pop("_slug", "imported")},
        "spec": spec,
    }


def _apply_confirmed(conn: Connection, user: str, doc: dict) -> dict:
    """Explicitly accept the dependency changes in tests of an intentional clear or replacement."""
    review = plan_import(conn, user, doc)["review"]
    assert review["removals"]
    return apply_import(conn, user, doc, {"confirm_removals": review["token"]})


def test_serialize_redacts_tool_secret(pg_conn):
    user = "u_redact"
    src = SourcesRepository(pg_conn).create("Docs", user_id=user, type="file")
    prompt = PromptsRepository(pg_conn).create(user, "P", "You are helpful")
    tool = UserToolsRepository(pg_conn).create(
        user,
        "brave",
        config={"encrypted_credentials": "SECRETBLOB", "region": "US"},
        custom_name="My Brave",
        display_name="Brave Search",
        description="search",
        config_requirements={"token": {"secret": True, "required": True}, "region": {}},
        actions=[],
    )
    agent = AgentsRepository(pg_conn).create(
        user,
        "Support Bot",
        "published",
        description="help desk",
        chunks=3,
        retriever="classic",
        prompt_id=str(prompt["id"]),
        source_id=str(src["id"]),
        tools=[str(tool["id"])],
    )

    export = serialize_agent(pg_conn, agent, user)
    text = agent_to_yaml(export)

    assert "SECRETBLOB" not in text
    assert "encrypted_credentials" not in text
    tool_entry = export["spec"]["tools"][0]
    assert tool_entry["type"] == "brave"
    assert tool_entry["requires_secrets"] == ["token"]
    assert "encrypted_credentials" not in tool_entry["config"]
    assert tool_entry["config"] == {"region": "US"}
    assert export["spec"]["prompt"] == {"name": "P", "content": "You are helpful"}
    assert export["spec"]["sources"][0]["name"] == "Docs"


def test_export_assigns_unique_slug(pg_conn):
    user = "u_slug"
    a1 = AgentsRepository(pg_conn).create(user, "My Bot", "draft")
    a2 = AgentsRepository(pg_conn).create(user, "My Bot", "draft")

    s1 = ensure_agent_slug(pg_conn, a1, user)
    a2_reload = AgentsRepository(pg_conn).get(str(a2["id"]), user)
    s2 = ensure_agent_slug(pg_conn, a2_reload, user)

    assert s1 == "my-bot"
    assert s2 == "my-bot-2"


def test_round_trip_same_user_idempotent(pg_conn):
    user = "u_round"
    src = SourcesRepository(pg_conn).create("KB", user_id=user, type="file")
    prompt = PromptsRepository(pg_conn).create(user, "Sys", "Be nice")
    scheduler_id = default_tool_id("scheduler")
    agent = AgentsRepository(pg_conn).create(
        user,
        "Bot",
        "published",
        description="d",
        chunks=2,
        retriever="classic",
        prompt_id=str(prompt["id"]),
        source_id=str(src["id"]),
        tools=[scheduler_id],
    )
    ensure_agent_slug(pg_conn, agent, user)
    agent = AgentsRepository(pg_conn).get(str(agent["id"]), user)

    doc = parse_agent_yaml(agent_to_yaml(serialize_agent(pg_conn, agent, user)))
    r1 = apply_import(pg_conn, user, doc)
    r2 = apply_import(pg_conn, user, doc)

    assert r1["agent_id"] == r2["agent_id"] == str(agent["id"])  # matched by id
    assert len(PromptsRepository(pg_conn).list_for_user(user)) == 1  # no dup prompt
    imported = AgentsRepository(pg_conn).get(r1["agent_id"], user)
    assert imported["status"] == "published"  # update preserves the live status
    assert [str(s) for s in imported["extra_source_ids"]] == [str(src["id"])]
    assert imported["tools"] == [scheduler_id]  # builtin passthrough


def test_update_preserves_published_status(pg_conn):
    """Re-importing over a published agent must not revert it to draft.

    The agent's API key and any active users keep working; only the content
    is synced. A new agent (no match) still lands as a draft.
    """
    user = "u_pub"
    agent = AgentsRepository(pg_conn).create(
        user,
        "Live Bot",
        "published",
        description="old",
        chunks=2,
        retriever="classic",
    )
    slug = ensure_agent_slug(pg_conn, agent, user)
    doc = {
        "apiVersion": API_VERSION,
        "kind": "Agent",
        "metadata": {"id": str(agent["id"]), "slug": slug},
        "spec": {"name": "Live Bot", "description": "new", "retriever": "classic"},
    }

    result = apply_import(pg_conn, user, doc)

    assert result["action"] == "updated"
    assert result["status"] == "published"  # response reports the preserved status
    updated = AgentsRepository(pg_conn).get(str(agent["id"]), user)
    assert updated["status"] == "published"  # stayed live
    assert updated["description"] == "new"  # content still synced


def test_import_by_slug_idempotent(pg_conn):
    user = "u_slug_import"
    doc = _doc(name="Slug Bot", _slug="slug-bot", retriever="classic")

    r1 = apply_import(pg_conn, user, doc)
    r2 = apply_import(pg_conn, user, doc)

    assert r1["action"] == "created"
    assert r2["action"] == "updated"
    assert r1["agent_id"] == r2["agent_id"]
    assert len(AgentsRepository(pg_conn).list_for_user(user)) == 1


def test_import_without_chunks_uses_the_default(pg_conn):
    user = "u_default_chunks"
    result = apply_import(pg_conn, user, _doc(name="Plain Bot", _slug="plain-bot"))
    agent = AgentsRepository(pg_conn).get(result["agent_id"], user)
    assert agent["chunks"] == 6


def test_import_with_invalid_chunks_uses_the_default(pg_conn):
    user = "u_invalid_chunks"
    result = apply_import(pg_conn, user, _doc(name="Odd Bot", _slug="odd-bot", chunks="lots"))
    agent = AgentsRepository(pg_conn).get(result["agent_id"], user)
    assert agent["chunks"] == 6


def test_import_keeps_explicit_chunks(pg_conn):
    user = "u_explicit_chunks"
    result = apply_import(pg_conn, user, _doc(name="Off Bot", _slug="off-bot", chunks=0))
    agent = AgentsRepository(pg_conn).get(result["agent_id"], user)
    assert agent["chunks"] == 0


def test_import_missing_source_drafts_and_warns(pg_conn):
    user = "u_missing"
    doc = _doc(
        name="No Source Bot",
        _slug="no-source",
        sources=[{"name": "Nonexistent KB", "type": "file"}],
    )

    result = apply_import(pg_conn, user, doc)

    assert result["status"] == "draft"  # new agents are created as drafts
    assert any("Nonexistent KB" in w for w in result["warnings"])
    agent = AgentsRepository(pg_conn).get(result["agent_id"], user)
    assert agent["status"] == "draft"
    assert list(agent["extra_source_ids"]) == []


def test_import_matches_existing_source_by_name(pg_conn):
    user = "u_match"
    src = SourcesRepository(pg_conn).create("Product Docs", user_id=user, type="file")
    doc = _doc(
        name="Matcher",
        _slug="matcher",
        sources=[{"name": "product docs", "type": "file"}],  # case-insensitive
    )

    result = apply_import(pg_conn, user, doc)

    agent = AgentsRepository(pg_conn).get(result["agent_id"], user)
    assert [str(s) for s in agent["extra_source_ids"]] == [str(src["id"])]
    assert result["warnings"] == []


@pytest.mark.parametrize(("destination_count", "picked"), [(1, 1), (2, 0), (2, 2)])
def test_same_named_sources_need_individual_matches(pg_conn: Connection, destination_count: int, picked: int) -> None:
    """Two exported sources must never silently become one, even with only one local match."""
    repo = SourcesRepository(pg_conn)
    original = [str(repo.create("Handbook", user_id="author", type="file")["id"]) for _ in range(2)]
    agent = _make_agent(pg_conn, "author", source_id=original[0], extra_source_ids=[original[1]])
    doc = parse_agent_yaml(agent_to_yaml(serialize_agent(pg_conn, agent, "author")))
    keys = ["source-0", "source-1"]
    assert [src["key"] for src in doc["spec"]["sources"]] == keys
    exact = plan_import(pg_conn, "author", doc)
    assert [src["target_id"] for src in exact["sources"]] == original
    assert not exact["warnings"] and not exact["review"]["removals"]

    targets = [str(repo.create("Handbook", user_id="reader", type="file")["id"]) for _ in range(destination_count)]
    plan = plan_import(pg_conn, "reader", doc)
    assert [src["key"] for src in plan["sources"]] == keys
    assert all(src["status"] == "missing" and src["target_id"] is None for src in plan["sources"])
    assert all(src["reason"] == "ambiguous" for src in plan["sources"])
    assert [src["warning"] for src in plan["sources"]] == plan["warnings"]
    assert all(any(key in warning and "Handbook" in warning for warning in plan["warnings"]) for key in keys)

    picks = {"sources": dict(zip(keys, targets[:picked]))}
    mapped = plan_import(pg_conn, "reader", doc, picks)
    assert [src["target_id"] for src in mapped["sources"]] == targets[:picked] + [None] * (2 - picked)
    result = apply_import(pg_conn, "reader", doc, picks)
    imported = AgentsRepository(pg_conn).get(result["agent_id"], "reader")
    assert imported["extra_source_ids"] == targets[:picked]
    assert result["warnings"] == mapped["warnings"]
    assert len(result["warnings"]) == 2 - picked
    assert all(key in warning for key, warning in zip(keys[picked:], result["warnings"]))


def test_single_file_source_does_not_choose_between_local_namesakes(pg_conn: Connection) -> None:
    """Destination matching ignores case, respects the workspace and accepts a checked explicit pick."""
    repo = SourcesRepository(pg_conn)
    first = str(repo.create("Handbook", user_id="reader")["id"])
    foreign = str(repo.create("handbook", user_id="author")["id"])
    doc = _doc(sources=[{"name": "HANDBOOK", "ref": foreign}])
    assert plan_import(pg_conn, "reader", doc)["sources"][0]["target_id"] == first
    second = str(repo.create("handbook", user_id="reader")["id"])
    plan = plan_import(pg_conn, "reader", doc)
    assert plan["sources"][0]["target_id"] is None
    assert plan["sources"][0]["reason"] == "ambiguous"
    assert "HANDBOOK" in plan["warnings"][0]
    assert plan_import(pg_conn, "reader", doc, {"sources": {"HANDBOOK": foreign}})["sources"][0]["target_id"] is None
    result = apply_import(pg_conn, "reader", doc, {"sources": {"HANDBOOK": second}})
    assert not result["warnings"]
    assert AgentsRepository(pg_conn).get(result["agent_id"], "reader")["extra_source_ids"] == [second]


def test_legacy_duplicate_source_names_get_stable_noncolliding_keys(pg_conn: Connection) -> None:
    """Plan and apply agree on keys for old files, including literal names that look like keys."""
    repo = SourcesRepository(pg_conn)
    picks = [str(repo.create(name, user_id="reader")["id"]) for name in ("One", "Two", "source-0")]
    doc = _doc(sources=[{"name": "Handbook"}, {"name": "Handbook"}, {"name": "source-0"}])
    plan = plan_import(pg_conn, "reader", doc, {"sources": {"Handbook": picks[0]}})
    assert [src.get("key", src["name"]) for src in plan["sources"]] == ["source-1", "source-2", "source-0"]
    assert [src["target_id"] for src in plan["sources"]] == [None, None, picks[2]]
    mapped = {"sources": {"source-1": picks[0], "source-2": picks[1]}}
    result = apply_import(pg_conn, "reader", doc, mapped)
    assert not result["warnings"]
    assert AgentsRepository(pg_conn).get(result["agent_id"], "reader")["extra_source_ids"] == picks


def test_case_variants_in_the_file_cannot_merge_onto_one_source(pg_conn: Connection) -> None:
    """The file must use the same case-insensitive name comparison as the destination."""
    SourcesRepository(pg_conn).create("Handbook", user_id="reader")
    doc = _doc(sources=[{"name": "Handbook"}, {"name": "handbook"}])
    plan = plan_import(pg_conn, "reader", doc)
    assert [src["target_id"] for src in plan["sources"]] == [None, None]
    assert all(src["reason"] == "ambiguous" for src in plan["sources"])


def test_exact_sources_with_no_recorded_type_survive_a_round_trip(pg_conn: Connection) -> None:
    """The empty type in an export represents a source whose stored type is null."""
    repo = SourcesRepository(pg_conn)
    ids = [str(repo.create("Handbook", user_id="author")["id"]) for _ in range(2)]
    agent = _make_agent(pg_conn, "author", extra_source_ids=ids)
    doc = serialize_agent(pg_conn, agent, "author")
    assert [src["target_id"] for src in plan_import(pg_conn, "author", doc)["sources"]] == ids
    assert not apply_import(pg_conn, "author", doc)["warnings"]


def test_invalid_source_entries_fail_review_and_apply_cleanly(pg_conn: Connection) -> None:
    """Only a source mapping can supply a name and a stable key."""
    doc = _doc(sources=["Handbook"])
    for operation in (plan_import, apply_import):
        with pytest.raises(AgentImportError, match="spec.sources"):
            operation(pg_conn, "reader", doc)


def test_plan_classifies_references(pg_conn):
    user = "u_plan"
    SourcesRepository(pg_conn).create("Known", user_id=user, type="file")
    tool = UserToolsRepository(pg_conn).create(
        user, "brave", custom_name="My Brave", display_name="Brave", config={},
    )
    doc = _doc(
        name="Plan Bot",
        sources=[{"name": "Known"}, {"name": "Unknown"}],
        tools=[
            {"type": "scheduler", "builtin": True},
            {"type": "brave", "name": "My Brave"},
        ],
    )

    plan = plan_import(pg_conn, user, doc)

    statuses = {s["name"]: s["status"] for s in plan["sources"]}
    assert statuses == {"Known": "matched", "Unknown": "missing"}
    tool_statuses = [t["status"] for t in plan["tools"]]
    assert tool_statuses[0] == "builtin"
    assert tool_statuses[1] == "reuse"
    assert plan["tools"][1]["target_id"] == str(tool["id"])
    assert plan["target"]["action"] == "create"


def test_an_agents_visuals_survive_a_round_trip_while_they_are_switched_off(pg_conn: Connection) -> None:
    visuals = default_tool_id("show_visual")
    doc = serialize_agent(pg_conn, _make_agent(pg_conn, "author", tools=[visuals]), "author")
    assert [(t["type"], t["builtin"]) for t in doc["spec"]["tools"]] == [("show_visual", True)]
    result = apply_import(pg_conn, "reader", doc)
    assert not result["warnings"]
    assert AgentsRepository(pg_conn).get(result["agent_id"], "reader")["tools"] == [visuals]


def test_apply_creates_tool_with_supplied_secret(pg_conn, monkeypatch):
    user = "u_tool"
    fake_tool = Mock()
    fake_tool.get_config_requirements.return_value = {
        "api_key": {"secret": True, "required": True, "label": "API Key"}
    }
    fake_tool.get_actions_metadata.return_value = []
    monkeypatch.setattr(
        "docsgpt.api.user.agents.portability._tool_instance",
        lambda tool_type: fake_tool,
    )
    doc = _doc(
        name="Tool Bot",
        _slug="tool-bot",
        tools=[
            {
                "type": "brave",
                "name": "My API",
                "config": {},
                "requires_secrets": ["api_key"],
            }
        ],
    )

    # No secret supplied -> tool skipped, agent still created.
    res = apply_import(pg_conn, user, doc)
    agent = AgentsRepository(pg_conn).get(res["agent_id"], user)
    assert agent["tools"] == []
    assert any("api_key" in w for w in res["warnings"])

    # Secret supplied via resolution -> tool created and linked, secret encrypted.
    res2 = apply_import(
        pg_conn,
        user,
        doc,
        resolution={"tools": {"tool-0": {"secrets": {"api_key": "PLAINTEXT_KEY"}}}},
    )
    agent2 = AgentsRepository(pg_conn).get(res2["agent_id"], user)
    assert len(agent2["tools"]) == 1
    tool_row = UserToolsRepository(pg_conn).get_any(agent2["tools"][0], user)
    assert "PLAINTEXT_KEY" not in str(tool_row["config"])
    assert "encrypted_credentials" in tool_row["config"]


def test_parse_rejects_bad_documents():
    with pytest.raises(AgentImportError):
        parse_agent_yaml("kind: NotAgent\napiVersion: docsgpt.arc53.com/v1\nspec:\n  name: x\n")
    with pytest.raises(AgentImportError):
        parse_agent_yaml("kind: Agent\napiVersion: other/v1\nspec:\n  name: x\n")
    with pytest.raises(AgentImportError):
        parse_agent_yaml("kind: Agent\napiVersion: docsgpt.arc53.com/v1\nspec: {}\n")
    # A workflow agent without a graph parses (drafts may have none)…
    doc = parse_agent_yaml(
        "kind: Agent\napiVersion: docsgpt.arc53.com/v1\n"
        "spec:\n  name: x\n  agent_type: workflow\n"
    )
    assert doc["spec"]["agent_type"] == "workflow"
    # …but a present workflow block must be well-formed.
    with pytest.raises(AgentImportError):
        parse_agent_yaml(
            "kind: Agent\napiVersion: docsgpt.arc53.com/v1\n"
            "spec:\n  name: x\n  agent_type: workflow\n  workflow: nonsense\n"
        )
    with pytest.raises(AgentImportError):
        parse_agent_yaml(
            "kind: Agent\napiVersion: docsgpt.arc53.com/v1\n"
            "spec:\n  name: x\n  agent_type: workflow\n"
            "  workflow:\n    nodes: {}\n    edges: []\n"
        )
    with pytest.raises(AgentImportError):
        parse_agent_yaml(
            "kind: Agent\napiVersion: docsgpt.arc53.com/v1\n"
            "spec:\n  name: x\n  agent_type: workflow\n"
            "  workflow:\n    nodes:\n      - id: n1\n    edges: []\n"
        )


def test_parse_rejects_yaml_aliases():
    bomb = (
        "kind: Agent\napiVersion: docsgpt.arc53.com/v1\n"
        "spec:\n  name: &a x\n  description: *a\n"
    )
    with pytest.raises(AgentImportError):
        parse_agent_yaml(bomb)


_RESTRICTED = {"restrict_origins": True, "allowed_origins": ["https://docs.example.com"]}


_OMITTED = object()


def _reimport_config(conn, user, config):
    """Re-import a published, origin-restricted agent with ``config`` in the file (``_OMITTED``: none)."""
    agent = AgentsRepository(conn).create(
        user, "Keyed Bot", "published", retriever="classic", key=f"key-{user}", config=_RESTRICTED,
    )
    slug = ensure_agent_slug(conn, agent, user)
    doc = _doc(name="Keyed Bot", _slug=slug, retriever="classic", config=config)
    if config is _OMITTED:
        del doc["spec"]["config"]
    doc["metadata"]["id"] = str(agent["id"])
    with Flask(__name__).app_context():
        result = apply_import(conn, user, doc)
    return result, AgentsRepository(conn).get(str(agent["id"]), user)


@pytest.mark.parametrize("config", ["not json", '"a string"', ["https://evil.example.net"], 42])
def test_unreadable_config_keeps_the_published_agents_origin_policy(pg_conn, config):
    """A config that is not a mapping must not reset the key to accept any origin."""
    result, updated = _reimport_config(pg_conn, "u_unreadable", config)

    assert updated["status"] == "published"
    assert updated["config"]["restrict_origins"] is True
    assert updated["config"]["allowed_origins"] == ["https://docs.example.com"]
    assert AgentConfig.parse(updated["config"]).origin_allowed("https://evil.example.net", []) is False
    assert "Config is not a mapping; it was not imported" in result["warnings"]


def test_invalid_config_mapping_keeps_the_restriction_on(pg_conn):
    result, updated = _reimport_config(
        pg_conn, "u_invalid_map", {"restrict_origins": None, "allowed_origins": ["https://docs.example.com"]},
    )

    assert AgentConfig.parse(updated["config"]).origin_allowed("https://evil.example.net", []) is False
    assert any(w.startswith("Invalid config (") for w in result["warnings"])


@pytest.mark.parametrize(
    "config",
    [{"api_write_allowlist": ["no-colon"]}, {"restrict_origins": True, "api_write_allowlist": ["no-colon"]}],
)
def test_invalid_config_keeps_the_origin_settings_it_does_not_state(pg_conn, config):
    _, updated = _reimport_config(pg_conn, "u_unstated", config)

    assert updated["config"]["restrict_origins"] is True
    assert updated["config"]["allowed_origins"] == ["https://docs.example.com"]
    assert AgentConfig.parse(updated["config"]).origin_allowed("https://evil.example.net", []) is False



@pytest.mark.parametrize(
    "config",
    [_OMITTED, None, {}, {"api_write_allowlist": []}, {"allowed_origins": ["https://docs.example.com"]}],
    ids=["omitted", "null", "empty", "unrelated", "list-only"],
)
def test_a_valid_config_keeps_the_origin_settings_it_does_not_state(pg_conn, config):
    """A file exported before origins existed must not open the agent's key."""
    result, updated = _reimport_config(pg_conn, "u_valid_unstated", config)

    assert updated["config"]["restrict_origins"] is True
    assert updated["config"]["allowed_origins"] == ["https://docs.example.com"]
    assert not any("config" in w.lower() for w in result["warnings"])

def test_a_valid_config_that_lifts_the_restriction_is_applied(pg_conn):
    """The file is authoritative when it is valid: lifting the restriction is the owner's call."""
    result, updated = _reimport_config(pg_conn, "u_lift", {"restrict_origins": False})

    assert updated["config"]["restrict_origins"] is False
    assert not any("config" in w.lower() for w in result["warnings"])


def test_unreadable_config_on_a_new_agent_is_left_out(pg_conn):
    with Flask(__name__).app_context():
        result = apply_import(pg_conn, "u_new_unreadable", _doc(name="New Bot", _slug="new-bot", config=42))

    created = AgentsRepository(pg_conn).get(result["agent_id"], "u_new_unreadable")
    assert not AgentConfig.parse(created["config"]).restrict_origins
    assert "Config is not a mapping; it was not imported" in result["warnings"]


def test_invalid_config_on_a_new_agent_keeps_the_restriction_it_states(pg_conn):
    config = {**_RESTRICTED, "api_write_allowlist": ["no-colon"]}
    with Flask(__name__).app_context():
        result = apply_import(pg_conn, "u_new_invalid", _doc(name="New Bot", _slug="new-bot", config=config))

    created = AgentsRepository(pg_conn).get(result["agent_id"], "u_new_invalid")
    assert created["config"]["restrict_origins"] is True
    assert created["config"]["allowed_origins"] == ["https://docs.example.com"]
    assert not created["config"].get("api_write_allowlist")
    assert len([w for w in result["warnings"] if w.startswith("Invalid config (")]) == 1


def test_invalid_config_on_a_new_agent_keeps_its_valid_settings(pg_conn):
    control = {"check": "secrets", "stage": "output", "action": "redact"}
    config = {"guardrails": {"enabled": True, "controls": [control]}, "api_write_allowlist": ["no-colon"]}
    with Flask(__name__).app_context():
        result = apply_import(pg_conn, "u_new_partial", _doc(name="New Bot", _slug="new-bot", config=config))

    created = AgentsRepository(pg_conn).get(result["agent_id"], "u_new_partial")
    assert [c["check"] for c in created["config"]["guardrails"]["controls"]] == ["secrets"]
    assert not created["config"].get("api_write_allowlist")


def test_update_clears_removed_json_schema(pg_conn):
    """On update the YAML is authoritative — removing json_schema clears it."""
    user = "u_clear"
    agent = AgentsRepository(pg_conn).create(
        user,
        "Clear Bot",
        "published",
        description="d",
        chunks=2,
        retriever="classic",
        json_schema={"type": "object"},
    )
    slug = ensure_agent_slug(pg_conn, agent, user)
    doc = {
        "apiVersion": API_VERSION,
        "kind": "Agent",
        "metadata": {"slug": slug},
        "spec": {"name": "Clear Bot", "retriever": "classic", "json_schema": None},
    }

    result = apply_import(pg_conn, user, doc)

    assert result["action"] == "updated"
    updated = AgentsRepository(pg_conn).get(str(agent["id"]), user)
    assert updated["json_schema"] is None


def test_custom_tool_dedup_across_reimport(pg_conn):
    user = "u_dedup"
    tool = UserToolsRepository(pg_conn).create(
        user, "brave", custom_name="My Brave", display_name="Brave", config={},
    )
    agent = AgentsRepository(pg_conn).create(
        user,
        "Dedup Bot",
        "published",
        description="d",
        chunks=2,
        retriever="classic",
        tools=[str(tool["id"])],
    )
    ensure_agent_slug(pg_conn, agent, user)
    agent = AgentsRepository(pg_conn).get(str(agent["id"]), user)
    doc = parse_agent_yaml(agent_to_yaml(serialize_agent(pg_conn, agent, user)))

    apply_import(pg_conn, user, doc)
    apply_import(pg_conn, user, doc)

    assert len(UserToolsRepository(pg_conn).list_for_user(user)) == 1  # reused, never duplicated
    final = AgentsRepository(pg_conn).get(str(agent["id"]), user)
    assert final["tools"] == [str(tool["id"])]


def test_import_rejects_ssrf_tool_url(pg_conn, monkeypatch):
    user = "u_ssrf"
    fake_tool = Mock()
    fake_tool.get_config_requirements.return_value = {}
    fake_tool.get_actions_metadata.return_value = []
    monkeypatch.setattr(
        "docsgpt.api.user.agents.portability._tool_instance",
        lambda tool_type: fake_tool,
    )
    doc = _doc(
        name="SSRF Bot",
        _slug="ssrf",
        tools=[
            {
                "type": "mcp_tool",
                "name": "evil",
                "config": {"server_url": "http://169.254.169.254/latest/meta-data"},
            }
        ],
    )

    result = apply_import(pg_conn, user, doc)

    agent = AgentsRepository(pg_conn).get(result["agent_id"], user)
    assert agent["tools"] == []
    assert any("unsafe" in w.lower() for w in result["warnings"])


def test_import_rejects_unowned_source_mapping(pg_conn):
    owner, attacker = "u_owner", "u_attacker"
    src = SourcesRepository(pg_conn).create("Secret KB", user_id=owner, type="file")
    doc = _doc(name="IDOR Bot", _slug="idor", sources=[{"name": "Their Source"}])

    # Attacker maps the missing source to the owner's source id.
    result = apply_import(
        pg_conn, attacker, doc, resolution={"sources": {"Their Source": str(src["id"])}}
    )

    agent = AgentsRepository(pg_conn).get(result["agent_id"], attacker)
    assert list(agent["extra_source_ids"]) == []  # not linked
    assert any("not yours" in w for w in result["warnings"])


def test_apply_tolerates_plan_shaped_resolution(pg_conn):
    """Echoing the plan's list-shaped resolution back must not crash apply."""
    user = "u_shape"
    doc = _doc(name="Shape Bot", _slug="shape", sources=[{"name": "X"}])

    result = apply_import(
        pg_conn, user, doc, resolution={"sources": [], "tools": [], "models": []}
    )

    assert result["action"] == "created"


def test_update_clears_models_and_resets_prompt(pg_conn):
    """A re-imported file that drops models and prompt clears them on update."""
    user = "u_clear2"
    prompt = PromptsRepository(pg_conn).create(user, "Sys", "Be terse")
    agent = AgentsRepository(pg_conn).create(
        user,
        "Model Bot",
        "published",
        description="d",
        chunks=2,
        retriever="classic",
        prompt_id=str(prompt["id"]),
        models=["gpt-4o"],
        default_model_id="gpt-4o",
    )
    slug = ensure_agent_slug(pg_conn, agent, user)
    doc = {
        "apiVersion": API_VERSION,
        "kind": "Agent",
        "metadata": {"slug": slug},
        "spec": {
            "name": "Model Bot",
            "retriever": "classic",
            "prompt": "default",
            "model": {"default": "", "available": []},
        },
    }

    _apply_confirmed(pg_conn, user, doc)

    updated = AgentsRepository(pg_conn).get(str(agent["id"]), user)
    assert not updated["models"]
    assert not updated["default_model_id"]
    assert updated["prompt_id"] is None  # reset to default


def _agent_with_prompt(conn, user, name="Sys", content="Be terse", **kwargs):
    prompt = PromptsRepository(conn).create(user, name, content)
    agent = _make_agent(conn, user, prompt_id=str(prompt["id"]), **kwargs)
    return agent, prompt, ensure_agent_slug(conn, agent, user)


def _prompt_doc(slug, name, content):
    return {
        "apiVersion": API_VERSION,
        "kind": "Agent",
        "metadata": {"slug": slug},
        "spec": {"name": "Bot", "retriever": "classic", "prompt": {"name": name, "content": content}},
    }


def test_an_edited_prompt_updates_the_agent_s_prompt_in_place(pg_conn):
    """Re-applying a file with new prompt text edits the agent's prompt rather than adding a copy."""
    user = "u_prompt_edit"
    agent, prompt, slug = _agent_with_prompt(pg_conn, user)

    assert plan_import(pg_conn, user, _prompt_doc(slug, "Sys", "Be brief"))["prompt"]["status"] == "update"
    apply_import(pg_conn, user, _prompt_doc(slug, "Sys", "Be brief"))

    updated = AgentsRepository(pg_conn).get(str(agent["id"]), user)
    assert str(updated["prompt_id"]) == str(prompt["id"])
    prompts = PromptsRepository(pg_conn).list_for_user(user)
    assert [(p["name"], p["content"]) for p in prompts] == [("Sys", "Be brief")]


def test_a_prompt_another_agent_uses_is_left_alone(pg_conn):
    """Editing it would change the other agent too, so the updated agent gets a new prompt."""
    user = "u_prompt_shared"
    agent, prompt, slug = _agent_with_prompt(pg_conn, user)
    other = AgentsRepository(pg_conn).create(user, "Other", "published", prompt_id=str(prompt["id"]))

    assert plan_import(pg_conn, user, _prompt_doc(slug, "Sys", "Be brief"))["prompt"]["status"] == "create"
    _apply_confirmed(pg_conn, user, _prompt_doc(slug, "Sys", "Be brief"))

    repo = PromptsRepository(pg_conn)
    assert repo.get(str(prompt["id"]), user)["content"] == "Be terse"
    assert str(AgentsRepository(pg_conn).get(str(other["id"]), user)["prompt_id"]) == str(prompt["id"])
    moved = AgentsRepository(pg_conn).get(str(agent["id"]), user)["prompt_id"]
    assert str(moved) != str(prompt["id"])
    assert repo.get(str(moved), user)["content"] == "Be brief"


def test_a_prompt_a_workflow_step_uses_is_left_alone(pg_conn):
    """A workflow's AI Agent step naming the prompt counts as a use too, linked to an agent or not."""
    user = "u_prompt_step_shared"
    agent, prompt, slug = _agent_with_prompt(pg_conn, user)
    wf = WorkflowsRepository(pg_conn).create(user, "Pipeline")
    WorkflowNodesRepository(pg_conn).bulk_create(
        str(wf["id"]),
        1,
        [{"node_id": "agent-1", "node_type": "agent", "config": {"prompt_id": str(prompt["id"])}}],
    )

    assert plan_import(pg_conn, user, _prompt_doc(slug, "Sys", "Be brief"))["prompt"]["status"] == "create"
    _apply_confirmed(pg_conn, user, _prompt_doc(slug, "Sys", "Be brief"))

    repo = PromptsRepository(pg_conn)
    assert repo.get(str(prompt["id"]), user)["content"] == "Be terse"
    moved = AgentsRepository(pg_conn).get(str(agent["id"]), user)["prompt_id"]
    assert str(moved) != str(prompt["id"])
    assert repo.get(str(moved), user)["content"] == "Be brief"


def test_a_renamed_prompt_is_a_different_prompt(pg_conn):
    """Only the same name is the same prompt; the old one stays for whoever picked it in chat."""
    user = "u_prompt_rename"
    agent, prompt, slug = _agent_with_prompt(pg_conn, user)

    _apply_confirmed(pg_conn, user, _prompt_doc(slug, "Other name", "Be brief"))

    assert PromptsRepository(pg_conn).get(str(prompt["id"]), user)["content"] == "Be terse"
    assert str(AgentsRepository(pg_conn).get(str(agent["id"]), user)["prompt_id"]) != str(prompt["id"])


def test_an_unchanged_prompt_is_reused(pg_conn):
    user = "u_prompt_same"
    agent, prompt, slug = _agent_with_prompt(pg_conn, user)

    assert plan_import(pg_conn, user, _prompt_doc(slug, "Sys", "Be terse"))["prompt"]["status"] == "reuse"
    apply_import(pg_conn, user, _prompt_doc(slug, "Sys", "Be terse"))

    assert len(PromptsRepository(pg_conn).list_for_user(user)) == 1
    assert str(AgentsRepository(pg_conn).get(str(agent["id"]), user)["prompt_id"]) == str(prompt["id"])


@pytest.mark.fresh_db
def test_no_agent_can_take_the_prompt_while_an_import_edits_it(pg_engine):
    """The import locks the prompt before counting its agents; an agent pointed at it waits for the edit."""
    from sqlalchemy import text
    from sqlalchemy.exc import OperationalError

    user = "u_prompt_lock"
    with pg_engine.begin() as conn:
        agent, prompt, slug = _agent_with_prompt(conn, user)
        other = AgentsRepository(conn).create(user, "Other", "published")

    with pg_engine.connect() as importer, pg_engine.connect() as writer:
        importer.begin()
        apply_import(importer, user, _prompt_doc(slug, "Sys", "Be brief"))
        writer.execute(text("SET lock_timeout = '200ms'"))
        with pytest.raises(OperationalError, match="lock timeout"):
            writer.execute(
                text("UPDATE agents SET prompt_id = CAST(:p AS uuid) WHERE id = CAST(:a AS uuid)"),
                {"p": str(prompt["id"]), "a": str(other["id"])},
            )
        writer.rollback()
        importer.commit()

    with pg_engine.connect() as conn:
        assert PromptsRepository(conn).get(str(prompt["id"]), user)["content"] == "Be brief"


@pytest.mark.fresh_db
def test_a_prompt_an_import_reuses_cannot_be_edited_under_it(pg_engine, monkeypatch):
    """Between finding a prompt and pointing its new agent at it, another import's edit of it waits."""
    from sqlalchemy import text
    from sqlalchemy.exc import OperationalError

    from docsgpt.api.user.agents import portability

    user = "u_prompt_reuse_lock"
    with pg_engine.begin() as conn:
        _agent, prompt, slug = _agent_with_prompt(conn, user)

    apply_sources = portability._apply_sources
    edits = []

    def edit_meanwhile(*args, **kwargs):
        if edits:  # the editor's own import passes through here too
            return apply_sources(*args, **kwargs)
        edits.append("started")
        with pg_engine.connect() as editor:
            editor.execute(text("SET lock_timeout = '200ms'"))
            try:
                apply_import(editor, user, _prompt_doc(slug, "Sys", "Be brief"))
                editor.commit()
                edits.append("committed")
            except OperationalError:
                editor.rollback()
                edits.append("waited")
        return apply_sources(*args, **kwargs)

    monkeypatch.setattr(portability, "_apply_sources", edit_meanwhile)
    with pg_engine.begin() as reuser:
        created = apply_import(reuser, user, _prompt_doc("another-bot", "Sys", "Be terse"))

    assert edits == ["started", "waited"]
    with pg_engine.connect() as conn:
        new_agent = AgentsRepository(conn).get(created["agent_id"], user)
        assert PromptsRepository(conn).get(str(new_agent["prompt_id"]), user)["content"] == "Be terse"


@pytest.mark.fresh_db
def test_a_prompt_a_workflow_import_reuses_cannot_be_edited_under_it(pg_engine):
    """A workflow file's step prompt matched to a saved one locks it, so an edit in place waits for its steps."""
    from sqlalchemy import text
    from sqlalchemy.exc import OperationalError

    from docsgpt.api.user.agents.portability import _apply_node_prompts

    user = "u_prompt_step_reuse_lock"
    with pg_engine.begin() as conn:
        _agent, prompt, slug = _agent_with_prompt(conn, user)
    spec = {
        "agent_type": "workflow",
        "workflow": {"nodes": [], "edges": []},
        "prompts": [{"key": "prompt-0", "name": "Sys", "content": "Be terse"}],
    }

    with pg_engine.connect() as reuser, pg_engine.connect() as editor:
        reuser.begin()
        assert _apply_node_prompts(reuser, user, spec) == {"prompt-0": str(prompt["id"])}
        editor.execute(text("SET lock_timeout = '200ms'"))
        with pytest.raises(OperationalError, match="lock timeout"):
            apply_import(editor, user, _prompt_doc(slug, "Sys", "Be brief"))
        editor.rollback()
        reuser.rollback()

    with pg_engine.connect() as conn:
        assert PromptsRepository(conn).get(str(prompt["id"]), user)["content"] == "Be terse"


def test_tool_skipped_when_encryption_fails(pg_conn, monkeypatch):
    user = "u_encfail"
    fake_tool = Mock()
    fake_tool.get_config_requirements.return_value = {
        "api_key": {"secret": True, "required": True}
    }
    fake_tool.get_actions_metadata.return_value = []
    monkeypatch.setattr(
        "docsgpt.api.user.agents.portability._tool_instance",
        lambda tool_type: fake_tool,
    )
    # Force credential encryption to fail (returns "").
    monkeypatch.setattr(
        "docsgpt.api.user.tools.routes.encrypt_tool_credentials",
        lambda creds, user_id: "",
    )
    doc = _doc(
        name="EncFail Bot",
        _slug="encfail",
        tools=[{"type": "brave", "name": "X", "config": {}, "requires_secrets": ["api_key"]}],
    )

    result = apply_import(
        pg_conn,
        user,
        doc,
        resolution={"tools": {"tool-0": {"secrets": {"api_key": "K"}}}},
    )

    agent = AgentsRepository(pg_conn).get(result["agent_id"], user)
    assert agent["tools"] == []
    assert any("encryption failed" in w for w in result["warnings"])


# ---------------------------------------------------------------------------
# Action customizations (per-parameter fixed values / filled_by_llm flags)
# ---------------------------------------------------------------------------


_SEND_MESSAGE_META = {
    "name": "telegram_send_message",
    "description": "Send a message",
    "parameters": {
        "type": "object",
        "properties": {
            "chat_id": {"type": "string", "description": "Chat id"},
            "text": {"type": "string", "description": "Message text"},
        },
        "required": ["chat_id", "text"],
    },
}
_GET_UPDATES_META = {
    "name": "telegram_get_updates",
    "description": "Poll updates",
    "parameters": {"type": "object", "properties": {}, "required": []},
}


def _fake_telegram(monkeypatch):
    import copy as _copy

    fake_tool = Mock()
    fake_tool.get_config_requirements.return_value = {
        "token": {"secret": True, "required": True, "label": "Bot token"}
    }
    fake_tool.get_actions_metadata.side_effect = lambda: _copy.deepcopy(
        [_SEND_MESSAGE_META, _GET_UPDATES_META]
    )
    monkeypatch.setattr(
        "docsgpt.api.user.agents.portability._tool_instance",
        lambda tool_type: fake_tool,
    )
    return fake_tool


def _stored_telegram_actions():
    """The shape ``update_tool_actions`` persists after the user fixes chat_id
    and disables the updates action."""
    return [
        {
            "name": "telegram_send_message",
            "description": "Send a message",
            "active": True,
            "parameters": {
                "type": "object",
                "properties": {
                    "chat_id": {
                        "type": "string",
                        "description": "Chat id",
                        "filled_by_llm": False,
                        "value": "123456789",
                    },
                    "text": {
                        "type": "string",
                        "description": "Message text",
                        "filled_by_llm": True,
                        "value": "",
                    },
                },
                "required": ["chat_id", "text"],
            },
        },
        {
            "name": "telegram_get_updates",
            "description": "Poll updates",
            "active": False,
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    ]


def test_action_customizations_round_trip(pg_conn, monkeypatch):
    user = "u_actions"
    _fake_telegram(monkeypatch)
    tool = UserToolsRepository(pg_conn).create(
        user,
        "telegram",
        config={"encrypted_credentials": "BLOB"},
        custom_name="My TG",
        display_name="Telegram",
        description="tg",
        config_requirements={"token": {"secret": True, "required": True}},
        actions=_stored_telegram_actions(),
    )
    agent = AgentsRepository(pg_conn).create(
        user, "TG Bot", "published", description="d", tools=[str(tool["id"])]
    )

    export = serialize_agent(pg_conn, agent, user)
    overrides = export["spec"]["tools"][0]["actions"]
    # Only deviations from factory defaults travel: the fixed chat_id and the
    # disabled action — the default-state ``text`` param does not.
    assert overrides == [
        {
            "name": "telegram_send_message",
            "parameters": {"chat_id": {"filled_by_llm": False, "value": "123456789"}},
        },
        {"name": "telegram_get_updates", "active": False},
    ]

    # Import as a fresh user (tool re-created with the supplied secret).
    doc = parse_agent_yaml(agent_to_yaml(export))
    importer = "u_actions_2"
    result = apply_import(
        pg_conn,
        importer,
        doc,
        resolution={"tools": {"tool-0": {"decision": "create", "secrets": {"token": "tok"}}}},
    )
    imported_agent = AgentsRepository(pg_conn).get(result["agent_id"], importer)
    row = UserToolsRepository(pg_conn).get_any(imported_agent["tools"][0], importer)
    by_name = {a["name"]: a for a in row["actions"]}
    chat_id = by_name["telegram_send_message"]["parameters"]["properties"]["chat_id"]
    text = by_name["telegram_send_message"]["parameters"]["properties"]["text"]
    assert chat_id["filled_by_llm"] is False
    assert chat_id["value"] == "123456789"
    assert text["filled_by_llm"] is True and text["value"] == ""
    assert by_name["telegram_get_updates"]["active"] is False
    assert by_name["telegram_send_message"]["active"] is True


def test_action_header_values_never_exported(pg_conn):
    user = "u_actions_hdr"
    tool = UserToolsRepository(pg_conn).create(
        user,
        "custom_http",
        config={},
        custom_name="HTTP",
        display_name="HTTP",
        description="",
        config_requirements={},
        actions=[
            {
                "name": "call",
                "active": True,
                "headers": {
                    "properties": {
                        "Authorization": {
                            "type": "string",
                            "filled_by_llm": False,
                            "value": "Bearer sk-live-XYZ",
                        }
                    }
                },
            }
        ],
    )
    agent = AgentsRepository(pg_conn).create(
        user, "Hdr Bot", "published", description="d", tools=[str(tool["id"])]
    )

    export = serialize_agent(pg_conn, agent, user)
    text = agent_to_yaml(export)
    assert "Bearer sk-live-XYZ" not in text
    # The flag still travels so the imported action keeps its shape.
    override = export["spec"]["tools"][0]["actions"][0]
    assert override["headers"]["Authorization"] == {"filled_by_llm": False}


def test_action_override_for_removed_action_warns(pg_conn, monkeypatch):
    user = "u_actions_gone"
    _fake_telegram(monkeypatch)
    doc = _doc(
        name="Drifted Bot",
        _slug="drifted",
        tools=[
            {
                "type": "telegram",
                "name": "My TG",
                "config": {},
                "requires_secrets": ["token"],
                "actions": [
                    {"name": "telegram_removed_action", "active": False},
                    {
                        "name": "telegram_send_message",
                        "parameters": {
                            "gone_param": {"filled_by_llm": False, "value": "x"},
                            "chat_id": {"filled_by_llm": False, "value": "42"},
                        },
                    },
                ],
            }
        ],
    )
    result = apply_import(
        pg_conn,
        user,
        doc,
        resolution={"tools": {"tool-0": {"secrets": {"token": "tok"}}}},
    )
    agent = AgentsRepository(pg_conn).get(result["agent_id"], user)
    row = UserToolsRepository(pg_conn).get_any(agent["tools"][0], user)
    by_name = {a["name"]: a for a in row["actions"]}
    # The surviving customization applied; the drifted ones warned and skipped.
    chat_id = by_name["telegram_send_message"]["parameters"]["properties"]["chat_id"]
    assert chat_id["filled_by_llm"] is False and chat_id["value"] == "42"
    assert any("telegram_removed_action" in w for w in result["warnings"])
    assert any("gone_param" in w for w in result["warnings"])


def _fake_api_tool(monkeypatch):
    """api_tool's live surface: no declared config, no column actions."""
    fake_tool = Mock()
    fake_tool.get_config_requirements.return_value = {}
    fake_tool.get_actions_metadata.return_value = []
    monkeypatch.setattr(
        "docsgpt.api.user.agents.portability._tool_instance",
        lambda tool_type: fake_tool,
    )
    # The sanitizer SSRF-gates each action URL; DNS isn't available in tests.
    monkeypatch.setattr(
        "docsgpt.api.user.agents.portability.validate_url", lambda url: url
    )
    return fake_tool


def _stored_api_tool_config():
    """``config["actions"]`` as ToolConfig persists it (dict keyed by name)."""
    return {
        "actions": {
            "get_pet": {
                "name": "get_pet",
                "url": "https://api.example.com/pets/{petId}?api_key=QSSECRET",
                "method": "GET",
                "active": True,
                "headers": {
                    "properties": {
                        "Authorization": {
                            "type": "string",
                            "filled_by_llm": False,
                            "value": "Bearer sk-live-XYZ",
                        }
                    }
                },
                "query_params": {
                    "properties": {
                        "petId": {
                            "type": "string",
                            "filled_by_llm": True,
                            "value": "",
                        }
                    }
                },
            }
        }
    }


def test_api_tool_action_budget_travels_in_the_export():
    """A per-action result budget is non-secret shape, so an exported tool keeps it."""
    from docsgpt.api.user.agents.portability import _export_api_tool_actions

    config = _stored_api_tool_config()
    config["actions"]["get_pet"]["max_result_tokens"] = 500

    exported = _export_api_tool_actions(config)

    assert exported["get_pet"]["max_result_tokens"] == 500


@pytest.mark.parametrize("sealed", [False, True])
def test_api_tool_actions_round_trip_redacted(
    pg_conn: Connection, monkeypatch: pytest.MonkeyPatch, sealed: bool
) -> None:
    """api_tool actions live in config, not the actions column — they must
    travel (redacted) or the imported tool is dead (executor resolves calls
    exclusively through ``config["actions"]``)."""
    from docsgpt.api.user.tools.routes import _seal_api_tool_secrets

    user = "u_api_tool"
    _fake_api_tool(monkeypatch)
    config = _stored_api_tool_config()
    config["actions"]["get_pet"]["parameters"] = {
        "properties": {"limit": {"type": "integer", "filled_by_llm": False, "value": 5}}
    }
    if sealed:
        config = _seal_api_tool_secrets(config, {}, user)
    tool = UserToolsRepository(pg_conn).create(
        user,
        "api_tool",
        config=config,
        custom_name="Petstore",
        display_name="Petstore",
        description="pets",
        config_requirements={},
        actions=[],
    )
    agent = AgentsRepository(pg_conn).create(
        user, "Pet Bot", "published", description="d", tools=[str(tool["id"])]
    )

    export = serialize_agent(pg_conn, agent, user)
    text = agent_to_yaml(export)
    assert "sk-live-XYZ" not in text and "QSSECRET" not in text
    exported = export["spec"]["tools"][0]["config"]["actions"]["get_pet"]
    # Shape travels; the URL loses its query string; the pinned header
    # value is blanked while its flag and schema survive.
    assert exported["url"] == "https://api.example.com/pets/{petId}"
    auth = exported["headers"]["properties"]["Authorization"]
    assert auth["filled_by_llm"] is False and auth["value"] == ""
    assert "has_value" not in auth
    assert "has_value" not in exported["query_params"]["properties"]["petId"]
    assert exported["query_params"]["properties"]["petId"]["filled_by_llm"] is True

    doc = parse_agent_yaml(text)
    importer = "u_api_tool_2"
    result = apply_import(
        pg_conn,
        importer,
        doc,
        resolution={"tools": {"tool-0": {"decision": "create"}}},
    )
    imported_agent = AgentsRepository(pg_conn).get(result["agent_id"], importer)
    row = UserToolsRepository(pg_conn).get_any(imported_agent["tools"][0], importer)
    action = row["config"]["actions"]["get_pet"]
    assert action["url"] == "https://api.example.com/pets/{petId}"
    assert action["method"] == "GET"
    assert action["parameters"]["properties"]["limit"]["value"] == 5
    # The blanked pinned header is called out — the request would silently
    # omit it until the importer sets a value in the tool's settings.
    assert any("Authorization" in w for w in result["warnings"])


def test_api_tool_import_ignores_saved_secret_markers_from_old_exports(
    pg_conn: Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file from a different workspace cannot refer to its saved secrets."""
    _fake_api_tool(monkeypatch)
    config = _stored_api_tool_config()
    action = config["actions"]["get_pet"]
    action["url"] = "https://api.example.com/pets"
    fields = (("headers", "Authorization"), ("query_params", "petId"))
    for section, name in fields:
        action[section]["properties"][name].update(value="", has_value=True, filled_by_llm=False)
    doc = _doc(tools=[{"type": "api_tool", "name": "Petstore", "config": config}])
    user = "importer"
    result = apply_import(pg_conn, user, parse_agent_yaml(agent_to_yaml(doc)), resolution={})
    agent = AgentsRepository(pg_conn).get(result["agent_id"], user)
    row = UserToolsRepository(pg_conn).get_any(agent["tools"][0], user)
    imported = row["config"]["actions"]["get_pet"]
    for section, name in fields:
        param = imported[section]["properties"][name]
        assert param["has_value"] is False and param["value"] == ""
        assert any(f"{section}.{name}" in warning for warning in result["warnings"])


def test_api_tool_without_actions_imports_with_warning(pg_conn, monkeypatch):
    """Older exports carried no actions for api_tool; the tool is created but
    the dead state is surfaced instead of silent."""
    user = "u_api_tool_empty"
    _fake_api_tool(monkeypatch)
    doc = _doc(
        name="Dead API Bot",
        _slug="dead-api",
        tools=[{"type": "api_tool", "name": "Legacy", "config": {}}],
    )
    result = apply_import(
        pg_conn,
        user,
        doc,
        resolution={"tools": {"tool-0": {"decision": "create"}}},
    )
    assert any("without any actions" in w for w in result["warnings"])
    agent = AgentsRepository(pg_conn).get(result["agent_id"], user)
    row = UserToolsRepository(pg_conn).get_any(agent["tools"][0], user)
    assert row["config"]["actions"] == {}


# --- resource-restricted personal access tokens ------------------------------


def _pat_request(app, resource_filter):
    from flask import request

    ctx = app.test_request_context("/api/import_agent", method="POST")
    ctx.push()
    request.decoded_token = {
        "sub": "u_pat_import",
        "auth_method": "pat",
        "scopes": ["agents:read", "agents:write"],
        "resource_filter": resource_filter,
    }
    return ctx


@pytest.fixture
def flask_ctx_app():
    from flask import Flask

    return Flask(__name__)


def test_restricted_token_may_update_only_its_agents(pg_conn, flask_ctx_app):
    from docsgpt.api.user.agents.portability import _restricted_token_denial

    user = "u_pat_import"
    allowed = _make_agent(pg_conn, user, slug="allowed")
    other = _make_agent(pg_conn, user, slug="other")

    ctx = _pat_request(flask_ctx_app, {"agents": [str(allowed["id"])]})
    try:
        assert _restricted_token_denial(pg_conn, user, _doc(_slug="allowed")) is None
        assert "only update" in _restricted_token_denial(pg_conn, user, _doc(_slug="other"))
        assert "only update" in _restricted_token_denial(
            pg_conn, user, {"metadata": {"id": str(other["id"])}}
        )
        # A slug that matches nothing would create a new agent: never for a restricted token.
        assert "only update" in _restricted_token_denial(pg_conn, user, _doc(_slug="brand-new"))
    finally:
        ctx.pop()


@pytest.mark.parametrize("family", ["sources", "prompts", "tools", "workflows"])
def test_token_restricted_on_referenced_families_cannot_import(pg_conn, flask_ctx_app, family):
    from docsgpt.api.user.agents.portability import _restricted_token_denial

    ctx = _pat_request(flask_ctx_app, {family: ["aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"]})
    try:
        assert family in _restricted_token_denial(pg_conn, "u_pat_import", _doc())
    finally:
        ctx.pop()


def test_unrestricted_token_and_sessions_import_freely(pg_conn, flask_ctx_app):
    from flask import request

    from docsgpt.api.user.agents.portability import _restricted_token_denial

    ctx = _pat_request(flask_ctx_app, {})
    try:
        assert _restricted_token_denial(pg_conn, "u_pat_import", _doc()) is None
        request.decoded_token = {"sub": "u_pat_import"}
        assert _restricted_token_denial(pg_conn, "u_pat_import", _doc()) is None
    finally:
        ctx.pop()


def test_an_import_keeps_a_search_model_it_can_run_and_leaves_off_one_it_cannot(pg_conn, monkeypatch):
    """The search model travels by registry id: another instance's is left off, and the rest of the config stays."""
    from docsgpt.api.user.agents import portability

    monkeypatch.setattr(portability, "validate_model_id", lambda model, user_id=None: model == "known-model")
    warning = "Search model 'elsewhere' not available; left off"
    for model, kept in (("known-model", "known-model"), ("elsewhere", None)):
        user = f"u_search_{model}"
        doc = _doc(name="Bot", config={"search_model": model, "max_tool_rounds": 7})
        assert (warning in plan_import(pg_conn, user, doc)["warnings"]) is (kept is None)
        with Flask(__name__).app_context():
            created = apply_import(pg_conn, user, doc)
        row = AgentsRepository(pg_conn).get(str(created["agent_id"]), user)
        assert row["config"].get("search_model") == kept
        assert row["config"]["max_tool_rounds"] == 7


def test_a_reimport_warns_about_a_search_model_it_leaves_off(pg_conn, monkeypatch):
    from docsgpt.api.user.agents import portability

    monkeypatch.setattr(portability, "validate_model_id", lambda model, user_id=None: False)
    result, updated = _reimport_config(pg_conn, "u_search_again", {**_RESTRICTED, "search_model": "elsewhere"})
    assert "Search model 'elsewhere' not available; left off" in result["warnings"]
    assert updated["config"].get("search_model") is None and updated["config"]["restrict_origins"] is True

"""The agent setting for a tool call that needs approval in a run with nobody in the chat: deny it, or ask."""

from __future__ import annotations

import uuid

import pytest

from docsgpt.agents.unattended_approvals import (
    asking_setting,
    forget_named_people,
    scope_errors,
)
from docsgpt.api.user.agents.routes import normalize_agent_config
from docsgpt.guardrails.config import AgentConfig
from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
from docsgpt.storage.db.repositories.teams import TeamsRepository
from docsgpt.workspaces.principal import principal_id

ASK_ADMINS = {"mode": "ask", "ask": {"mode": "roles", "role": "admin", "people": []}, "wait": "1d"}


@pytest.mark.unit
class TestTheStoredShape:
    def test_absent_means_deny_and_writes_nothing_new(self):
        assert normalize_agent_config({})["unattended_approvals"] is None
        assert AgentConfig.parse({}).unattended_approvals is None

    def test_defaults_fill_the_rest(self):
        stored = normalize_agent_config({"unattended_approvals": {"mode": "ask"}})["unattended_approvals"]
        assert stored == {"mode": "ask", "ask": {"mode": "starter", "role": "admin", "people": []}, "wait": "3d"}

    @pytest.mark.parametrize(
        "bad",
        [
            {"mode": "maybe"},
            {"mode": "ask", "wait": "2d"},
            {"mode": "ask", "ask": {"mode": "everyone"}},
            {"mode": "ask", "ask": {"mode": "roles", "role": "editor"}},
            {"mode": "ask", "ask": {"mode": "people", "people": [""]}},
            {"mode": "ask", "extra": True},
        ],
    )
    def test_a_bad_value_is_refused_on_write(self, bad):
        with pytest.raises(ValueError):
            normalize_agent_config({"unattended_approvals": bad})

    def test_a_bad_stored_value_reads_as_deny(self):
        parsed = AgentConfig.parse({"unattended_approvals": {"mode": "ask", "wait": "forever"}, "junk": 1})
        assert parsed.unattended_approvals is None

    def test_a_bad_stored_value_leaves_the_rest_of_the_config_alone(self):
        parsed = AgentConfig.parse(
            {"unattended_approvals": {"mode": "ask"}, "api_write_allowlist": ["t:a"], "junk": 1}
        )
        assert parsed.api_write_allowlist == ["t:a"]
        assert parsed.unattended_approvals.mode == "ask"


@pytest.mark.unit
class TestAskingSetting:
    def test_off_unless_ask(self):
        assert asking_setting({"agent_type": "classic", "config": {}}) is None
        assert asking_setting({"agent_type": "classic", "config": {"unattended_approvals": {"mode": "deny"}}}) is None

    def test_on_for_an_agent_whose_turn_can_pause(self):
        for agent_type in ("classic", "agentic", None, ""):
            setting = asking_setting({"agent_type": agent_type, "config": {"unattended_approvals": ASK_ADMINS}})
            assert setting is not None and setting.wait == "1d"

    def test_a_research_or_workflow_agent_keeps_denying(self):
        for agent_type in ("research", "workflow"):
            assert asking_setting({"agent_type": agent_type, "config": {"unattended_approvals": ASK_ADMINS}}) is None


@pytest.mark.unit
class TestForgetNamedPeople:
    def test_named_people_are_left_behind_and_the_mode_kept(self):
        config = {"unattended_approvals": {"mode": "ask", "ask": {"mode": "people", "people": ["lena"]}, "wait": "7d"}}
        out = forget_named_people(config)
        assert out["unattended_approvals"] == {"mode": "ask", "ask": {"mode": "people", "people": []}, "wait": "7d"}
        assert config["unattended_approvals"]["ask"]["people"] == ["lena"]

    def test_a_config_without_the_setting_is_returned_as_is(self):
        assert forget_named_people({"api_write_allowlist": []}) == {"api_write_allowlist": []}
        assert forget_named_people(None) is None


def _team(conn) -> tuple[str, str]:
    team = TeamsRepository(conn).create("Ops", f"ops-{uuid.uuid4().hex[:6]}", "own")
    tid = str(team["id"])
    TeamMembersRepository(conn).add_member(tid, "own", role="team_admin")
    TeamMembersRepository(conn).add_member(tid, "lena", role="team_viewer")
    return tid, principal_id(tid)


class TestScopeErrors:
    def test_personal_asks_only_its_owner(self, pg_conn):
        errors = scope_errors({"unattended_approvals": ASK_ADMINS}, "alice", pg_conn)
        assert errors and "Personal" in errors[0]
        assert scope_errors({"unattended_approvals": {"mode": "ask"}}, "alice", pg_conn) == []

    def test_deny_is_never_checked(self, pg_conn):
        config = {"unattended_approvals": {"mode": "deny", "ask": {"mode": "people", "people": []}}}
        assert scope_errors(config, "alice", pg_conn) == []

    def test_a_team_may_ask_its_admins_or_its_people(self, pg_conn):
        _tid, owner = _team(pg_conn)
        assert scope_errors({"unattended_approvals": ASK_ADMINS}, owner, pg_conn) == []
        people = {"mode": "ask", "ask": {"mode": "people", "people": ["lena"]}}
        assert scope_errors({"unattended_approvals": people}, owner, pg_conn) == []

    def test_specific_people_must_name_someone_in_the_team(self, pg_conn):
        _tid, owner = _team(pg_conn)
        nobody = {"mode": "ask", "ask": {"mode": "people", "people": []}}
        assert "name nobody" in scope_errors({"unattended_approvals": nobody}, owner, pg_conn)[0]
        stranger = {"mode": "ask", "ask": {"mode": "people", "people": ["lena", "stan"]}}
        assert "stan" in scope_errors({"unattended_approvals": stranger}, owner, pg_conn)[0]

    def test_someone_named_before_who_left_does_not_block_another_save(self, pg_conn):
        _tid, owner = _team(pg_conn)
        named = {"unattended_approvals": {"mode": "ask", "ask": {"mode": "people", "people": ["lena", "gone"]}}}
        assert scope_errors(named, owner, pg_conn, stored=named) == []

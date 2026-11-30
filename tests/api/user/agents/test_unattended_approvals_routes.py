"""The unattended tool-approval setting through the agent API: saved, read, checked against the workspace."""

from __future__ import annotations

import pytest
from flask import Flask

from tests.api.user.agents.test_workspace_agents import (
    ADMIN,
    EDITOR,
    STRANGER,
    VIEWER,
    _agent,
    _create,
    _json,
    _row,
    _status,
    _team,
    _update,
)


@pytest.fixture
def app():
    return Flask(__name__)


ASK_ADMINS = {"mode": "ask", "ask": {"mode": "roles", "role": "admin", "people": []}, "wait": "1d"}


def _people(*ids: str) -> dict:
    return {"config": {"unattended_approvals": {"mode": "ask", "ask": {"mode": "people", "people": list(ids)}}}}


class TestCreate:
    def test_a_team_agent_saves_the_setting(self, app, pg_conn):
        tid, _ = _team(pg_conn)
        resp = _create(app, pg_conn, EDITOR, tid, config={"unattended_approvals": ASK_ADMINS})
        assert _status(resp) == 201, _json(resp)
        stored = _row(pg_conn, _json(resp)["id"])["config"]["unattended_approvals"]
        assert stored == ASK_ADMINS

    def test_a_personal_agent_may_not_ask_anyone_but_its_owner(self, app, pg_conn):
        resp = _create(app, pg_conn, EDITOR, None, config={"unattended_approvals": ASK_ADMINS})
        assert _status(resp) == 400, _json(resp)
        assert "Personal" in _json(resp)["message"]

    def test_named_people_must_be_in_the_team(self, app, pg_conn):
        tid, _ = _team(pg_conn)
        resp = _create(app, pg_conn, EDITOR, tid, **_people(VIEWER, STRANGER))
        assert _status(resp) == 400
        assert STRANGER in _json(resp)["message"]

    def test_a_bad_value_is_refused(self, app, pg_conn):
        tid, _ = _team(pg_conn)
        resp = _create(app, pg_conn, EDITOR, tid, config={"unattended_approvals": {"mode": "always"}})
        assert _status(resp) == 400


class TestUpdate:
    def test_an_editor_turns_it_on_and_names_people(self, app, pg_conn):
        tid, principal = _team(pg_conn)
        agent_id = _agent(pg_conn, principal, created_by=EDITOR)
        resp = _update(app, pg_conn, EDITOR, agent_id, **_people(VIEWER, ADMIN))
        assert _status(resp) == 200, _json(resp)
        stored = _row(pg_conn, agent_id)["config"]["unattended_approvals"]
        assert stored["mode"] == "ask" and stored["ask"]["people"] == [VIEWER, ADMIN]

    def test_someone_outside_the_team_is_refused(self, app, pg_conn):
        tid, principal = _team(pg_conn)
        agent_id = _agent(pg_conn, principal, created_by=EDITOR)
        resp = _update(app, pg_conn, EDITOR, agent_id, **_people(STRANGER))
        assert _status(resp) == 400
        assert STRANGER in _json(resp)["message"]

    def test_a_personal_agent_keeps_asking_its_owner(self, app, pg_conn):
        agent_id = _agent(pg_conn, EDITOR)
        ok = _update(app, pg_conn, EDITOR, agent_id, config={"unattended_approvals": {"mode": "ask", "wait": "7d"}})
        assert _status(ok) == 200, _json(ok)
        refused = _update(app, pg_conn, EDITOR, agent_id, config={"unattended_approvals": ASK_ADMINS})
        assert _status(refused) == 400
        assert _row(pg_conn, agent_id)["config"]["unattended_approvals"]["wait"] == "7d"


class TestImport:
    """A file's setting lands as its workspace allows: Personal asks the owner, nobody named is carried over."""

    @staticmethod
    def _doc(setting: dict, **metadata) -> dict:
        from docsgpt.api.user.agents.portability import API_VERSION

        return {"apiVersion": API_VERSION, "kind": "Agent", "metadata": metadata,
                "spec": {"name": "Imported", "config": {"unattended_approvals": setting}}}

    def test_a_team_agent_imported_into_personal_asks_its_owner_and_still_saves(self, app, pg_conn):
        from docsgpt.api.user.agents.portability import apply_import

        result = apply_import(pg_conn, EDITOR, self._doc(ASK_ADMINS))
        stored = _row(pg_conn, result["agent_id"])["config"]["unattended_approvals"]
        assert stored["mode"] == "ask" and stored["ask"]["mode"] == "starter" and stored["wait"] == "1d"
        resp = _update(app, pg_conn, EDITOR, result["agent_id"], config={"unattended_approvals": stored})
        assert _status(resp) == 200, _json(resp)

    def test_an_update_in_personal_asks_its_owner(self, pg_conn):
        from docsgpt.api.user.agents.portability import apply_import

        agent_id = _agent(pg_conn, EDITOR)
        result = apply_import(pg_conn, EDITOR, self._doc(ASK_ADMINS, id=agent_id))
        assert result["action"] == "updated"
        assert _row(pg_conn, agent_id)["config"]["unattended_approvals"]["ask"]["mode"] == "starter"

    def test_a_team_keeps_the_mode_and_forgets_the_people(self, pg_conn):
        from docsgpt.api.user.agents.portability import apply_import
        from docsgpt.workspaces.context import Workspace

        tid, principal = _team(pg_conn)
        ws = Workspace(kind="team", team_id=tid, owner_id=principal, role="editor", outside_policy="admins")
        setting = {"mode": "ask", "ask": {"mode": "people", "people": [STRANGER]}, "wait": "1d"}
        result = apply_import(pg_conn, EDITOR, self._doc(setting), workspace=ws)
        stored = _row(pg_conn, result["agent_id"])["config"]["unattended_approvals"]
        assert stored["ask"]["mode"] == "people" and stored["ask"]["people"] == []

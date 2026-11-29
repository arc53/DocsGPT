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

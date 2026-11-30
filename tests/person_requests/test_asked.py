"""Who a request asks, and who may still answer or read it, against a real team in Postgres."""

from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import text

from docsgpt.person_requests.asked import (
    forget_ask_people,
    may_answer,
    may_view,
    people_outside_team,
    resolve_asked,
)
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.person_requests import may_answer_sql
from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
from docsgpt.storage.db.repositories.team_resource_grants import TeamResourceGrantsRepository
from docsgpt.storage.db.repositories.teams import TeamsRepository


@pytest.fixture
def team(pg_conn) -> dict:
    """Owner olga; Admin ann; Editors ed and julia; Viewer vic."""
    row = TeamsRepository(pg_conn).create(name="Refunds", slug=f"r-{uuid.uuid4().hex[:6]}", owner_id="olga")
    members = TeamMembersRepository(pg_conn)
    for user, role in (("olga", "team_admin"), ("ann", "team_admin"), ("ed", "team_editor"),
                       ("julia", "team_editor"), ("vic", "team_viewer")):
        members.add_member(row["id"], user, role=role)
    tid = str(row["id"])
    return {"id": tid, "owner": f"__team__{tid}"}


def _resolve(conn, ask, team=None, *, starter="julia", trigger="app", owner="alice"):
    return resolve_asked(
        conn, ask, team_id=team["id"] if team else None, owner_id=team["owner"] if team else owner,
        starter_id=starter, trigger=trigger,
    )


class TestPersonal:
    def test_asks_whoever_started_the_run(self, pg_conn):
        asked = _resolve(pg_conn, {"mode": "starter"}, starter="bob")
        assert asked.user_ids == ["bob"]
        assert asked.ask == {"mode": "starter", "configured_mode": "starter"}

    def test_roles_and_people_read_as_the_starter(self, pg_conn):
        assert _resolve(pg_conn, {"mode": "roles", "role": "admin"}, starter="alice").user_ids == ["alice"]
        assert _resolve(pg_conn, {"mode": "people", "people": ["x"]}, starter="alice").user_ids == ["alice"]

    def test_a_schedule_asks_who_set_it_and_outside_access_asks_the_owner(self, pg_conn):
        assert _resolve(pg_conn, {"mode": "starter"}, starter="setter", trigger="schedule").user_ids == ["setter"]
        assert _resolve(pg_conn, {"mode": "starter"}, starter=None, trigger="webhook").user_ids == ["alice"]
        assert _resolve(pg_conn, {"mode": "starter"}, starter="caller", trigger="api").user_ids == ["alice"]


class TestTeam:
    def test_starter_in_the_team(self, pg_conn, team):
        assert _resolve(pg_conn, {"mode": "starter"}, team).user_ids == ["julia"]

    def test_starter_who_left_or_outside_access_asks_the_admins(self, pg_conn, team):
        left = _resolve(pg_conn, {"mode": "starter"}, team, starter="gone")
        assert left.user_ids == ["ann", "olga"]
        assert left.ask == {"mode": "roles", "role": "admin", "configured_mode": "starter"}
        assert _resolve(pg_conn, {"mode": "starter"}, team, starter=None, trigger="webhook").user_ids == ["ann", "olga"]

    def test_roles(self, pg_conn, team):
        admins = _resolve(pg_conn, {"mode": "roles", "role": "admin"}, team)
        assert admins.user_ids == ["ann", "olga"]
        assert admins.ask == {"mode": "roles", "role": "admin", "configured_mode": "roles"}
        # An Editor who starts a run that asks Editors and Admins is asked too.
        assert _resolve(pg_conn, {"mode": "roles", "role": "editor"}, team).user_ids == ["ann", "ed", "julia", "olga"]

    def test_people_still_in_the_team(self, pg_conn, team):
        asked = _resolve(pg_conn, {"mode": "people", "people": ["vic", "gone", "__team__x"]}, team)
        assert asked.user_ids == ["vic"]
        assert asked.ask == {"mode": "people", "people": ["vic"], "configured_mode": "people"}

    def test_nobody_found_asks_the_admins(self, pg_conn, team):
        asked = _resolve(pg_conn, {"mode": "people", "people": ["gone"]}, team)
        assert asked.user_ids == ["ann", "olga"]
        assert asked.ask["mode"] == "roles"

    def test_reads_a_config_model_too(self, pg_conn, team):
        from docsgpt.agents.workflows.schemas import AskPersonAsk

        assert _resolve(pg_conn, AskPersonAsk(mode="roles", role="admin"), team).user_ids == ["ann", "olga"]


class TestMayAnswer:
    def test_personal_needs_only_to_be_asked(self, pg_conn):
        request = {"team_id": None, "asked_user_ids": ["alice"], "ask": {"mode": "starter"}}
        assert may_answer(pg_conn, request, "alice")
        assert not may_answer(pg_conn, request, "bob")
        assert not may_answer(pg_conn, request, None)

    def test_a_team_rechecks_membership_and_role(self, pg_conn, team):
        roles = {
            "team_id": team["id"], "asked_user_ids": ["ann", "ed", "gone"], "ask": {"mode": "roles", "role": "admin"},
        }
        assert may_answer(pg_conn, roles, "ann")
        assert not may_answer(pg_conn, roles, "gone")
        # ed was an Admin when asked and is an Editor now.
        assert not may_answer(pg_conn, roles, "ed")
        named = {"team_id": team["id"], "asked_user_ids": ["vic"], "ask": {"mode": "people", "people": ["vic"]}}
        assert may_answer(pg_conn, named, "vic")

    def test_may_view_is_asked_or_starter_still_in_the_team(self, pg_conn, team):
        request = {"team_id": team["id"], "asked_user_ids": ["ann"], "starter_id": "julia",
                   "ask": {"mode": "roles", "role": "admin"}}
        assert may_view(pg_conn, request, "ann")
        assert may_view(pg_conn, request, "julia")
        assert not may_view(pg_conn, request, "ed")
        gone = {**request, "starter_id": "gone"}
        assert not may_view(pg_conn, gone, "gone")


class TestSharedPersonalAgent:
    """A Personal agent shared with a teammate asks them when they start a run; answering re-checks the share.

    Each case is checked with ``may_answer`` and with ``may_answer_sql`` (the lists' and counts' copy of the rule).
    """

    @pytest.fixture
    def shared(self, pg_conn) -> dict:
        """Alice's Personal agent, shared with her team Ops, where Bob is a Viewer."""
        team = TeamsRepository(pg_conn).create(name="Ops", slug=f"o-{uuid.uuid4().hex[:6]}", owner_id="alice")
        tid = str(team["id"])
        TeamMembersRepository(pg_conn).add_member(tid, "bob", role="team_viewer")
        agent = str(AgentsRepository(pg_conn).create("alice", "Refund Desk", "published", agent_type="workflow")["id"])
        TeamResourceGrantsRepository(pg_conn).grant(tid, "agent", agent, "alice", "alice")
        return {"team": tid, "agent": agent}

    @staticmethod
    def _request(agent: str | None, *, starter: str | None = "bob", asked=("bob",)) -> dict:
        return {
            "team_id": None, "owner_id": "alice", "asked_user_ids": list(asked), "starter_id": starter,
            "agent_id": agent, "ask": {"mode": "starter", "configured_mode": "starter"},
        }

    @staticmethod
    def _sql(conn, request: dict, user: str) -> bool:
        return bool(
            conn.execute(
                text(
                    f"SELECT {may_answer_sql('pr', ':user_id')} FROM (SELECT CAST(:team AS uuid) AS team_id, "
                    "CAST(:asked AS text[]) AS asked_user_ids, CAST(:starter AS text) AS starter_id, "
                    "CAST(:owner AS text) AS owner_id, CAST(:agent AS uuid) AS agent_id, "
                    "CAST(:ask AS jsonb) AS ask) pr"
                ),
                {
                    "user_id": user, "team": request["team_id"], "asked": request["asked_user_ids"],
                    "starter": request["starter_id"], "owner": request["owner_id"], "agent": request["agent_id"],
                    "ask": json.dumps(request["ask"]),
                },
            ).scalar()
        )

    def _both(self, conn, request: dict, user: str) -> tuple[bool, bool]:
        return may_answer(conn, request, user), self._sql(conn, request, user)

    def test_the_starter_answers_while_the_agent_is_shared_with_them(self, pg_conn, shared):
        assert self._both(pg_conn, self._request(shared["agent"]), "bob") == (True, True)

    def test_not_once_the_agent_is_unshared_from_them(self, pg_conn, shared):
        TeamResourceGrantsRepository(pg_conn).revoke(shared["team"], "agent", shared["agent"])
        assert self._both(pg_conn, self._request(shared["agent"]), "bob") == (False, False)

    def test_not_once_they_left_the_team_it_is_shared_with(self, pg_conn, shared):
        pg_conn.execute(
            text("DELETE FROM team_members WHERE team_id = CAST(:t AS uuid) AND user_id = 'bob'"), {"t": shared["team"]}
        )
        assert self._both(pg_conn, self._request(shared["agent"]), "bob") == (False, False)

    def test_not_once_the_agent_moved_to_a_team_they_are_not_in(self, pg_conn, shared):
        other = str(TeamsRepository(pg_conn).create(name="Sales", slug=f"s-{uuid.uuid4().hex[:6]}", owner_id="olga")["id"])
        pg_conn.execute(
            text("UPDATE agents SET user_id = :p WHERE id = CAST(:a AS uuid)"),
            {"p": f"__team__{other}", "a": shared["agent"]},
        )
        assert self._both(pg_conn, self._request(shared["agent"]), "bob") == (False, False)
        TeamMembersRepository(pg_conn).add_member(other, "bob", role="team_viewer")
        assert self._both(pg_conn, self._request(shared["agent"]), "bob") == (True, True)

    def test_the_owner_and_a_request_with_no_agent_or_no_starter_are_not_rechecked(self, pg_conn, shared):
        TeamResourceGrantsRepository(pg_conn).revoke(shared["team"], "agent", shared["agent"])
        owner = self._request(shared["agent"], starter="alice", asked=("alice",))
        assert self._both(pg_conn, owner, "alice") == (True, True)
        # Nobody started it in the app: the owner is asked.
        outside = self._request(shared["agent"], starter=None, asked=("alice",))
        assert self._both(pg_conn, outside, "alice") == (True, True)
        # The agent was deleted (``agent_id`` set to NULL): the resume ends the run, as for anyone.
        assert self._both(pg_conn, self._request(None), "bob") == (True, True)


class TestPeopleOutsideTeam:
    """The people a save names who are not in the team, read once for both validators."""

    def test_lists_the_outsiders_sorted_and_once(self, pg_conn, team):
        assert people_outside_team(team["id"], ["zed", "vic", "olga", "abe", "zed"], pg_conn) == ["abe", "zed"]
        assert people_outside_team(team["id"], ["vic", "ann"], pg_conn) == []

    def test_opens_a_read_connection_when_none_is_given(self, pg_conn, team, monkeypatch):
        from contextlib import nullcontext

        monkeypatch.setattr("docsgpt.person_requests.asked.db_readonly", lambda: nullcontext(pg_conn))
        assert people_outside_team(team["id"], ["stan"]) == ["stan"]

    def test_a_team_that_cannot_be_read_is_none(self, monkeypatch):
        def _broken():
            raise RuntimeError("db down")

        monkeypatch.setattr("docsgpt.person_requests.asked.db_readonly", _broken)
        assert people_outside_team("11111111-1111-1111-1111-111111111111", ["stan"]) is None


class TestForgetAskPeople:
    """An ask forgets the people it names when it leaves their workspace, in place."""

    def test_in_a_team_specific_people_become_the_admins(self):
        # What the run asks anyway when nobody named is left, and what a later save accepts.
        ask = {"mode": "people", "role": "editor", "people": ["lena"]}
        assert forget_ask_people(ask) is True
        assert ask == {"mode": "roles", "role": "admin", "people": []}

        nobody = {"mode": "people", "people": []}
        assert forget_ask_people(nobody) is True
        assert nobody == {"mode": "roles", "role": "admin", "people": []}

    def test_asks_the_starter_in_personal(self):
        for mode in ("roles", "people"):
            ask = {"mode": mode, "role": "admin", "people": []}
            assert forget_ask_people(ask, personal=True) is True
            assert ask["mode"] == "starter"

    def test_reports_no_change(self):
        ask = {"mode": "starter", "people": []}
        assert forget_ask_people(ask, personal=True) is False
        assert forget_ask_people({"mode": "roles"}) is False
        assert forget_ask_people(None) is False
        assert forget_ask_people("people") is False

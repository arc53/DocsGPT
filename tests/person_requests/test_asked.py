"""Who a request asks, and who may still answer or read it, against a real team in Postgres."""

from __future__ import annotations

import uuid

import pytest

from docsgpt.person_requests.asked import may_answer, may_view, resolve_asked
from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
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

"""Tests for the schedules REST API."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from flask import Flask
from sqlalchemy import text

from docsgpt.storage.db.repositories.schedules import SchedulesRepository


@pytest.fixture
def app():
    return Flask(__name__)


@contextmanager
def _patch_db(conn):
    @contextmanager
    def _yield():
        yield conn

    with patch(
        "docsgpt.api.user.schedules.routes.db_session", _yield,
    ), patch(
        "docsgpt.api.user.schedules.routes.db_readonly", _yield,
    ):
        yield


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _make_agent(conn, user_id: str = "u1") -> str:
    row = conn.execute(
        text(
            "INSERT INTO agents (user_id, name, status) "
            "VALUES (:u, 'a', 'draft') RETURNING id"
        ),
        {"u": user_id},
    ).fetchone()
    return str(row[0])


class TestCreateRecurring:
    def test_unauthorized(self, app):
        from docsgpt.api.user.schedules.routes import AgentSchedules

        with app.test_request_context(
            "/api/agents/x/schedules", method="POST", json={},
        ):
            from flask import request
            request.decoded_token = None
            resp = AgentSchedules().post("x")
        assert resp.status_code == 401

    def test_agent_not_found(self, app, pg_conn):
        from docsgpt.api.user.schedules.routes import AgentSchedules

        with _patch_db(pg_conn), app.test_request_context(
            "/api/agents/00000000-0000-0000-0000-000000000000/schedules",
            method="POST", json={"instruction": "x", "cron": "* * * * *"},
        ):
            from flask import request
            request.decoded_token = {"sub": "u1"}
            resp = AgentSchedules().post(
                "00000000-0000-0000-0000-000000000000",
            )
        assert resp.status_code == 404

    def test_invalid_cron(self, app, pg_conn):
        from docsgpt.api.user.schedules.routes import AgentSchedules

        agent_id = _make_agent(pg_conn)
        with _patch_db(pg_conn), app.test_request_context(
            f"/api/agents/{agent_id}/schedules",
            method="POST",
            json={"instruction": "x", "cron": "not a cron"},
        ):
            from flask import request
            request.decoded_token = {"sub": "u1"}
            resp = AgentSchedules().post(agent_id)
        assert resp.status_code == 400

    def test_create_success(self, app, pg_conn):
        from docsgpt.api.user.schedules.routes import AgentSchedules

        agent_id = _make_agent(pg_conn)
        with _patch_db(pg_conn), app.test_request_context(
            f"/api/agents/{agent_id}/schedules",
            method="POST",
            json={
                "instruction": "weekly digest",
                "cron": "0 9 * * 1",
                "timezone": "Europe/Warsaw",
                "tool_allowlist": [],
            },
        ):
            from flask import request
            request.decoded_token = {"sub": "u1"}
            resp = AgentSchedules().post(agent_id)
        assert resp.status_code == 201
        body = resp.get_json()
        assert body["schedule"]["cron"] == "0 9 * * 1"
        assert body["schedule"]["timezone"] == "Europe/Warsaw"


class TestCreateOnce:
    def test_creates_once_with_run_at(self, app, pg_conn):
        from docsgpt.api.user.schedules.routes import AgentSchedules

        agent_id = _make_agent(pg_conn)
        run_at = (_now() + timedelta(hours=2)).isoformat().replace(
            "+00:00", "Z",
        )
        with _patch_db(pg_conn), app.test_request_context(
            f"/api/agents/{agent_id}/schedules",
            method="POST",
            json={
                "instruction": "remind me",
                "trigger_type": "once",
                "run_at": run_at,
                "timezone": "UTC",
                "tool_allowlist": [],
            },
        ):
            from flask import request
            request.decoded_token = {"sub": "u1"}
            resp = AgentSchedules().post(agent_id)
        assert resp.status_code == 201
        body = resp.get_json()
        assert body["schedule"]["trigger_type"] == "once"
        assert body["schedule"]["run_at"] is not None

    def test_once_requires_run_at(self, app, pg_conn):
        from docsgpt.api.user.schedules.routes import AgentSchedules

        agent_id = _make_agent(pg_conn)
        with _patch_db(pg_conn), app.test_request_context(
            f"/api/agents/{agent_id}/schedules",
            method="POST",
            json={
                "instruction": "remind me",
                "trigger_type": "once",
            },
        ):
            from flask import request
            request.decoded_token = {"sub": "u1"}
            resp = AgentSchedules().post(agent_id)
        assert resp.status_code == 400

    def test_once_rejects_past_run_at(self, app, pg_conn):
        from docsgpt.api.user.schedules.routes import AgentSchedules

        agent_id = _make_agent(pg_conn)
        past = (_now() - timedelta(hours=1)).isoformat().replace(
            "+00:00", "Z",
        )
        with _patch_db(pg_conn), app.test_request_context(
            f"/api/agents/{agent_id}/schedules",
            method="POST",
            json={
                "instruction": "x",
                "trigger_type": "once",
                "run_at": past,
            },
        ):
            from flask import request
            request.decoded_token = {"sub": "u1"}
            resp = AgentSchedules().post(agent_id)
        assert resp.status_code == 400

    def test_recurring_default_when_trigger_type_omitted(self, app, pg_conn):
        """Backwards compat: a payload with cron but no trigger_type still works."""
        from docsgpt.api.user.schedules.routes import AgentSchedules

        agent_id = _make_agent(pg_conn)
        with _patch_db(pg_conn), app.test_request_context(
            f"/api/agents/{agent_id}/schedules",
            method="POST",
            json={
                "instruction": "hourly",
                "cron": "0 * * * *",
                "timezone": "UTC",
            },
        ):
            from flask import request
            request.decoded_token = {"sub": "u1"}
            resp = AgentSchedules().post(agent_id)
        assert resp.status_code == 201
        assert resp.get_json()["schedule"]["trigger_type"] == "recurring"


class TestListForAgent:
    def test_list(self, app, pg_conn):
        from docsgpt.api.user.schedules.routes import AgentSchedules

        agent_id = _make_agent(pg_conn)
        SchedulesRepository(pg_conn).create(
            user_id="u1", agent_id=agent_id, trigger_type="recurring",
            instruction="i", cron="* * * * *",
            next_run_at=_now() + timedelta(hours=1),
        )
        with _patch_db(pg_conn), app.test_request_context(
            f"/api/agents/{agent_id}/schedules", method="GET",
        ):
            from flask import request
            request.decoded_token = {"sub": "u1"}
            resp = AgentSchedules().get(agent_id)
        assert resp.status_code == 200
        assert len(resp.get_json()["schedules"]) == 1


class TestListForUser:
    def test_unauthorized(self, app):
        from docsgpt.api.user.schedules.routes import UserSchedules

        with app.test_request_context("/api/schedules", method="GET"):
            from flask import request
            request.decoded_token = None
            resp = UserSchedules().get()
        assert resp.status_code == 401

    def test_lists_own_schedules_across_agents_and_agentless(self, app, pg_conn):
        from docsgpt.api.user.schedules.routes import UserSchedules
        from docsgpt.storage.db.repositories.conversations import ConversationsRepository

        repo = SchedulesRepository(pg_conn)
        agent_id = _make_agent(pg_conn)
        conv = str(ConversationsRepository(pg_conn).create("u1", "QBR prep")["id"])
        repo.create(
            user_id="u1", agent_id=agent_id, trigger_type="recurring",
            instruction="digest", cron="0 15 * * 1-5",
            next_run_at=_now() + timedelta(hours=1),
        )
        repo.create(
            user_id="u1", agent_id=None, trigger_type="once", instruction="remind me",
            run_at=_now() + timedelta(hours=2), next_run_at=_now() + timedelta(hours=2),
            origin_conversation_id=conv, created_via="chat",
        )
        repo.create(
            user_id="u2", agent_id=_make_agent(pg_conn, "u2"), trigger_type="recurring",
            instruction="not mine", cron="* * * * *",
        )
        with _patch_db(pg_conn), app.test_request_context("/api/schedules", method="GET"):
            from flask import request
            request.decoded_token = {"sub": "u1"}
            resp = UserSchedules().get()
        assert resp.status_code == 200
        rows = resp.get_json()["schedules"]
        assert {r["instruction"] for r in rows} == {"digest", "remind me"}
        agentless = next(r for r in rows if r["agent_id"] is None)
        assert agentless["origin_conversation_id"] == conv
        assert agentless["origin_conversation_name"] == "QBR prep"
        with_agent = next(r for r in rows if r["agent_id"])
        assert with_agent["agent_id"] == agent_id
        assert with_agent["agent_name"] == "a"


class TestOwnerInactiveFlag:
    """A schedule says it is paused while its agent's owner is deactivated."""

    def _get(self, app, pg_conn, resource, url, *args):
        with _patch_db(pg_conn), app.test_request_context(url, method="GET"):
            from flask import request
            request.decoded_token = {"sub": "member"}
            return resource().get(*args)

    def test_the_list_and_the_detail_flag_it(self, app, pg_conn):
        from docsgpt.api.user.schedules.routes import ScheduleResource, UserSchedules
        from docsgpt.storage.db.repositories.users import UsersRepository

        repo = SchedulesRepository(pg_conn)
        paused = repo.create(
            user_id="member", agent_id=_make_agent(pg_conn, "owner"), trigger_type="recurring",
            instruction="on the owner's agent", cron="* * * * *",
        )
        repo.create(
            user_id="member", agent_id=_make_agent(pg_conn, "member"), trigger_type="recurring",
            instruction="on my agent", cron="* * * * *",
        )
        UsersRepository(pg_conn).upsert("owner")
        pg_conn.execute(text("UPDATE users SET active = false WHERE user_id = 'owner'"))

        rows = self._get(app, pg_conn, UserSchedules, "/api/schedules").get_json()["schedules"]
        flags = {r["instruction"]: r["owner_inactive"] for r in rows}
        assert flags == {"on the owner's agent": True, "on my agent": False}
        detail = self._get(
            app, pg_conn, ScheduleResource, f"/api/schedules/{paused['id']}", str(paused["id"]),
        ).get_json()["schedule"]
        assert detail["owner_inactive"] is True


class TestAutopausedFlag:
    """Every schedule payload says whether the scheduler paused it after repeated failures."""

    def _get(self, app, pg_conn, resource, url, *args):
        with _patch_db(pg_conn), app.test_request_context(url, method="GET"):
            from flask import request
            request.decoded_token = {"sub": "u1"}
            return resource().get(*args)

    def test_the_lists_and_the_detail_carry_it(self, app, pg_conn, monkeypatch):
        from docsgpt.api.user.schedules.routes import AgentSchedules, ScheduleResource, UserSchedules
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "SCHEDULE_AUTOPAUSE_FAILURES", 3)
        repo = SchedulesRepository(pg_conn)
        agent_id = _make_agent(pg_conn)
        made = {}
        for name, status, failures in (
            ("failing", "paused", 3),
            ("by hand", "paused", 1),
            ("running", "active", 5),
        ):
            row = repo.create(
                user_id="u1", agent_id=agent_id, trigger_type="recurring",
                instruction=name, cron="0 9 * * *", next_run_at=_now() + timedelta(hours=1),
            )
            pg_conn.execute(
                text("UPDATE schedules SET status = :s, consecutive_failure_count = :n WHERE id = CAST(:id AS uuid)"),
                {"s": status, "n": failures, "id": str(row["id"])},
            )
            made[name] = str(row["id"])
        expected = {"failing": True, "by hand": False, "running": False}

        rows = self._get(app, pg_conn, UserSchedules, "/api/schedules").get_json()["schedules"]
        assert {r["instruction"]: r["autopaused"] for r in rows} == expected
        rows = self._get(
            app, pg_conn, AgentSchedules, f"/api/agents/{agent_id}/schedules", agent_id,
        ).get_json()["schedules"]
        assert {r["instruction"]: r["autopaused"] for r in rows} == expected
        for name, schedule_id in made.items():
            detail = self._get(
                app, pg_conn, ScheduleResource, f"/api/schedules/{schedule_id}", schedule_id,
            ).get_json()["schedule"]
            assert detail["autopaused"] is expected[name]

    def test_a_resume_clears_it(self, app, pg_conn, monkeypatch):
        from docsgpt.api.user.schedules.routes import ScheduleResource
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "SCHEDULE_AUTOPAUSE_FAILURES", 3)
        row = SchedulesRepository(pg_conn).create(
            user_id="u1", agent_id=_make_agent(pg_conn), trigger_type="recurring",
            instruction="i", cron="0 9 * * *", next_run_at=_now() + timedelta(hours=1),
        )
        pg_conn.execute(
            text("UPDATE schedules SET status = 'paused', consecutive_failure_count = 3 WHERE id = CAST(:id AS uuid)"),
            {"id": str(row["id"])},
        )
        with _patch_db(pg_conn), app.test_request_context(
            f"/api/schedules/{row['id']}", method="PATCH", json={"action": "resume"},
        ):
            from flask import request
            request.decoded_token = {"sub": "u1"}
            resp = ScheduleResource().patch(str(row["id"]))
        assert resp.status_code == 200
        assert resp.get_json()["schedule"]["autopaused"] is False
        assert resp.get_json()["schedule"]["consecutive_failure_count"] == 0
        # The streak ends with the resume: a later failure starts counting from one.
        assert SchedulesRepository(pg_conn).get_internal(str(row["id"]))["consecutive_failure_count"] == 0


class TestListForUserImages:
    def test_never_returns_a_storage_path_for_the_agent_image(self, app, pg_conn):
        from docsgpt.api.user.schedules.routes import UserSchedules

        agent_id = _make_agent(pg_conn)
        pg_conn.execute(
            text("UPDATE agents SET image = :img WHERE id = CAST(:id AS uuid)"),
            {"img": "inputs/u1/attachments/avatar.png", "id": agent_id},
        )
        SchedulesRepository(pg_conn).create(
            user_id="u1", agent_id=agent_id, trigger_type="recurring",
            instruction="digest", cron="0 15 * * 1-5",
        )
        with _patch_db(pg_conn), app.test_request_context("/api/schedules", method="GET"), patch(
            "docsgpt.api.user.schedules.routes.generate_image_url",
            return_value="https://api.example/api/images/x/cap",
        ) as signer:
            from flask import request
            request.decoded_token = {"sub": "u1"}
            resp = UserSchedules().get()
        row = resp.get_json()["schedules"][0]
        assert row["agent_image"] == "https://api.example/api/images/x/cap"
        assert "agent_user_id" not in row
        signer.assert_called_once_with("inputs/u1/attachments/avatar.png", agent_id, "u1")


class TestListForUserTeamAgents:
    def _share(self, conn, agent_id: str, access: str):
        import uuid

        from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
        from docsgpt.storage.db.repositories.team_resource_grants import TeamResourceGrantsRepository
        from docsgpt.storage.db.repositories.teams import TeamsRepository

        team = TeamsRepository(conn).create("Ops", f"ops-{uuid.uuid4().hex[:8]}", "owner1")
        TeamMembersRepository(conn).add_member(team["id"], "u1", role="team_member")
        TeamResourceGrantsRepository(conn).grant(
            team["id"], "agent", agent_id, owner_id="owner1", granted_by="owner1", access_level=access,
        )

    def _list(self, app, pg_conn):
        from docsgpt.api.user.schedules.routes import UserSchedules

        with _patch_db(pg_conn), app.test_request_context("/api/schedules", method="GET"):
            from flask import request
            request.decoded_token = {"sub": "u1"}
            return UserSchedules().get().get_json()["schedules"]

    def test_lists_schedules_of_agents_the_caller_edits_on_a_team(self, app, pg_conn):
        agent_id = _make_agent(pg_conn, "owner1")
        self._share(pg_conn, agent_id, "editor")
        repo = SchedulesRepository(pg_conn)
        repo.create(user_id="owner1", agent_id=agent_id, trigger_type="recurring",
                    instruction="team digest", cron="0 9 * * 1")
        # A teammate's own chat task on the agent stays private to them.
        repo.create(user_id="u3", agent_id=agent_id, trigger_type="once",
                    instruction="their task", run_at=_now() + timedelta(hours=1))
        rows = self._list(app, pg_conn)
        assert [r["instruction"] for r in rows] == ["team digest"]
        assert rows[0]["team"] is True

    def test_the_owners_chat_name_stays_with_the_owner(self, app, pg_conn):
        from docsgpt.storage.db.repositories.conversations import ConversationsRepository

        agent_id = _make_agent(pg_conn, "owner1")
        self._share(pg_conn, agent_id, "editor")
        conv = ConversationsRepository(pg_conn).create("owner1", "Confidential deal")
        SchedulesRepository(pg_conn).create(
            user_id="owner1", agent_id=agent_id, trigger_type="recurring",
            instruction="weekly check", cron="0 9 * * 1",
            origin_conversation_id=str(conv["id"]), created_via="chat",
        )
        [row] = self._list(app, pg_conn)
        assert row["team"] is True
        assert row["origin_conversation_name"] is None

    def test_a_team_runs_chat_is_not_linked_for_a_teammate(self, app, pg_conn):
        # The run's chat is the agent owner's: the teammate can't open it.
        from docsgpt.api.user.schedules.routes import ScheduleRunDetail, ScheduleRunList
        from docsgpt.storage.db.repositories.conversations import ConversationsRepository
        from docsgpt.storage.db.repositories.schedule_runs import ScheduleRunsRepository

        agent_id = _make_agent(pg_conn, "owner1")
        self._share(pg_conn, agent_id, "editor")
        schedule = SchedulesRepository(pg_conn).create(
            user_id="owner1", agent_id=agent_id, trigger_type="recurring",
            instruction="team digest", cron="0 9 * * 1",
        )
        sid = str(schedule["id"])
        conv = str(ConversationsRepository(pg_conn).create("owner1", "Digest")["id"])
        runs = ScheduleRunsRepository(pg_conn)
        run = runs.record_pending(sid, "owner1", agent_id, _now())
        runs.update(str(run["id"]), {"status": "success", "conversation_id": conv})

        def _as(user):
            with _patch_db(pg_conn), app.test_request_context("/", method="GET"):
                from flask import request
                request.decoded_token = {"sub": user}
                detail = ScheduleRunDetail().get(sid, str(run["id"])).get_json()["run"]
                listed = ScheduleRunList().get(sid).get_json()["runs"][0]
            return detail["conversation_id"], listed["conversation_id"]

        assert _as("u1") == (None, None)
        assert _as("owner1") == (conv, conv)

    def test_a_viewer_does_not_see_them(self, app, pg_conn):
        agent_id = _make_agent(pg_conn, "owner1")
        self._share(pg_conn, agent_id, "viewer")
        SchedulesRepository(pg_conn).create(
            user_id="owner1", agent_id=agent_id, trigger_type="recurring",
            instruction="team digest", cron="0 9 * * 1",
        )
        assert self._list(app, pg_conn) == []

    def test_own_schedules_are_not_marked_team(self, app, pg_conn):
        agent_id = _make_agent(pg_conn)
        SchedulesRepository(pg_conn).create(
            user_id="u1", agent_id=agent_id, trigger_type="recurring", instruction="mine", cron="0 9 * * 1",
        )
        assert self._list(app, pg_conn)[0]["team"] is False


class TestGetEditPatchDelete:
    def _make(self, conn, **kwargs):
        return SchedulesRepository(conn).create(**kwargs)

    def test_get_owner_scoped(self, app, pg_conn):
        from docsgpt.api.user.schedules.routes import ScheduleResource

        agent_id = _make_agent(pg_conn)
        s = self._make(
            pg_conn,
            user_id="u1", agent_id=agent_id, trigger_type="recurring",
            instruction="i", cron="* * * * *",
            next_run_at=_now() + timedelta(hours=1),
        )
        with _patch_db(pg_conn), app.test_request_context(
            f"/api/schedules/{s['id']}", method="GET",
        ):
            from flask import request
            request.decoded_token = {"sub": "u2"}
            resp = ScheduleResource().get(str(s["id"]))
        assert resp.status_code == 404

    def test_pause_then_resume(self, app, pg_conn):
        from docsgpt.api.user.schedules.routes import ScheduleResource

        agent_id = _make_agent(pg_conn)
        s = self._make(
            pg_conn,
            user_id="u1", agent_id=agent_id, trigger_type="recurring",
            instruction="i", cron="* * * * *",
            next_run_at=_now() + timedelta(hours=1),
        )
        with _patch_db(pg_conn), app.test_request_context(
            f"/api/schedules/{s['id']}",
            method="PATCH",
            json={"action": "pause"},
        ):
            from flask import request
            request.decoded_token = {"sub": "u1"}
            resp = ScheduleResource().patch(str(s["id"]))
        assert resp.status_code == 200
        assert resp.get_json()["schedule"]["status"] == "paused"
        with _patch_db(pg_conn), app.test_request_context(
            f"/api/schedules/{s['id']}",
            method="PATCH",
            json={"action": "resume"},
        ):
            from flask import request
            request.decoded_token = {"sub": "u1"}
            resp = ScheduleResource().patch(str(s["id"]))
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["schedule"]["status"] == "active"
        assert body["schedule"]["next_run_at"] is not None

    def test_delete_owner_scoped(self, app, pg_conn):
        from docsgpt.api.user.schedules.routes import ScheduleResource

        agent_id = _make_agent(pg_conn)
        s = self._make(
            pg_conn,
            user_id="u1", agent_id=agent_id, trigger_type="recurring",
            instruction="i", cron="* * * * *",
            next_run_at=_now() + timedelta(hours=1),
        )
        with _patch_db(pg_conn), app.test_request_context(
            f"/api/schedules/{s['id']}", method="DELETE",
        ):
            from flask import request
            request.decoded_token = {"sub": "u2"}
            resp = ScheduleResource().delete(str(s["id"]))
        assert resp.status_code == 404
        with _patch_db(pg_conn), app.test_request_context(
            f"/api/schedules/{s['id']}", method="DELETE",
        ):
            from flask import request
            request.decoded_token = {"sub": "u1"}
            resp = ScheduleResource().delete(str(s["id"]))
        assert resp.status_code == 200

    def test_put_invalid_cron(self, app, pg_conn):
        from docsgpt.api.user.schedules.routes import ScheduleResource

        agent_id = _make_agent(pg_conn)
        s = self._make(
            pg_conn,
            user_id="u1", agent_id=agent_id, trigger_type="recurring",
            instruction="i", cron="* * * * *",
            next_run_at=_now() + timedelta(hours=1),
        )
        with _patch_db(pg_conn), app.test_request_context(
            f"/api/schedules/{s['id']}",
            method="PUT", json={"cron": "bad"},
        ):
            from flask import request
            request.decoded_token = {"sub": "u1"}
            resp = ScheduleResource().put(str(s["id"]))
        assert resp.status_code == 400


class TestRunNow:
    def test_runs_returns_202(self, app, pg_conn):
        from docsgpt.api.user.schedules.routes import ScheduleRunNow

        agent_id = _make_agent(pg_conn)
        s = SchedulesRepository(pg_conn).create(
            user_id="u1", agent_id=agent_id, trigger_type="recurring",
            instruction="i", cron="* * * * *",
            next_run_at=_now() + timedelta(hours=1),
        )
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.tasks.execute_scheduled_run",
            type("T", (), {"apply_async": staticmethod(lambda **k: None)}),
        ), app.test_request_context(
            f"/api/schedules/{s['id']}/run", method="POST",
        ):
            from flask import request
            request.decoded_token = {"sub": "u1"}
            resp = ScheduleRunNow().post(str(s["id"]))
        assert resp.status_code == 202

    def test_second_run_blocked_by_active(self, app, pg_conn):
        """Run-Now serializes via FOR UPDATE + has_active_run; second 409s."""
        from docsgpt.api.user.schedules.routes import ScheduleRunNow

        agent_id = _make_agent(pg_conn)
        s = SchedulesRepository(pg_conn).create(
            user_id="u1", agent_id=agent_id, trigger_type="recurring",
            instruction="i", cron="0 9 * * 1",
            next_run_at=_now() + timedelta(hours=1),
        )
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.tasks.execute_scheduled_run",
            type("T", (), {"apply_async": staticmethod(lambda **k: None)}),
        ), app.test_request_context(
            f"/api/schedules/{s['id']}/run", method="POST",
        ):
            from flask import request
            request.decoded_token = {"sub": "u1"}
            first = ScheduleRunNow().post(str(s["id"]))
            assert first.status_code == 202
            second = ScheduleRunNow().post(str(s["id"]))
            assert second.status_code == 409


class TestMinInterval:
    def test_create_rejects_below_min_interval(self, app, pg_conn, monkeypatch):
        from docsgpt.api.user.schedules.routes import AgentSchedules
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "SCHEDULE_MIN_INTERVAL", 7200)

        agent_id = _make_agent(pg_conn)
        with _patch_db(pg_conn), app.test_request_context(
            f"/api/agents/{agent_id}/schedules",
            method="POST",
            json={"instruction": "x", "cron": "* * * * *"},
        ):
            from flask import request
            request.decoded_token = {"sub": "u1"}
            resp = AgentSchedules().post(agent_id)
        assert resp.status_code == 400
        body = resp.get_json()
        assert "minimum interval" in body["message"]
        # A code and the minimum, so the app can word the refusal itself.
        assert body["error"] == "schedule_too_frequent"
        assert body["min_interval_seconds"] == 7200

    def test_put_rejects_below_min_interval(self, app, pg_conn, monkeypatch):
        from docsgpt.api.user.schedules.routes import ScheduleResource
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "SCHEDULE_MIN_INTERVAL", 7200)

        agent_id = _make_agent(pg_conn)
        s = SchedulesRepository(pg_conn).create(
            user_id="u1", agent_id=agent_id, trigger_type="recurring",
            instruction="i", cron="0 9 * * 1",
            next_run_at=_now() + timedelta(hours=1),
        )
        with _patch_db(pg_conn), app.test_request_context(
            f"/api/schedules/{s['id']}", method="PUT",
            json={"cron": "*/5 * * * *"},
        ):
            from flask import request
            request.decoded_token = {"sub": "u1"}
            resp = ScheduleResource().put(str(s["id"]))
        assert resp.status_code == 400
        body = resp.get_json()
        assert "minimum interval" in body["message"]
        assert body["error"] == "schedule_too_frequent"
        assert body["min_interval_seconds"] == 7200


class TestResumeOnceStale:
    def test_stale_run_at_returns_clear_409(self, app, pg_conn):
        from docsgpt.api.user.schedules.routes import ScheduleResource

        agent_id = _make_agent(pg_conn)
        s = SchedulesRepository(pg_conn).create(
            user_id="u1", agent_id=agent_id, trigger_type="once",
            instruction="i", run_at=_now() + timedelta(hours=1),
            next_run_at=_now() + timedelta(hours=1),
            status="paused",
        )
        pg_conn.execute(
            text(
                "UPDATE schedules SET run_at = now() - interval '1 day' "
                "WHERE id = CAST(:id AS uuid)"
            ),
            {"id": str(s["id"])},
        )
        with _patch_db(pg_conn), app.test_request_context(
            f"/api/schedules/{s['id']}", method="PATCH",
            json={"action": "resume"},
        ):
            from flask import request
            request.decoded_token = {"sub": "u1"}
            resp = ScheduleResource().patch(str(s["id"]))
        assert resp.status_code == 409
        assert "elapsed" in resp.get_json()["message"]

    def test_resume_accepts_new_run_at(self, app, pg_conn):
        from docsgpt.api.user.schedules.routes import ScheduleResource

        agent_id = _make_agent(pg_conn)
        s = SchedulesRepository(pg_conn).create(
            user_id="u1", agent_id=agent_id, trigger_type="once",
            instruction="i", run_at=_now() + timedelta(hours=1),
            next_run_at=_now() + timedelta(hours=1),
            status="paused",
        )
        pg_conn.execute(
            text(
                "UPDATE schedules SET run_at = now() - interval '1 day' "
                "WHERE id = CAST(:id AS uuid)"
            ),
            {"id": str(s["id"])},
        )
        new_run_at = (_now() + timedelta(hours=3)).isoformat()
        with _patch_db(pg_conn), app.test_request_context(
            f"/api/schedules/{s['id']}", method="PATCH",
            json={"action": "resume", "run_at": new_run_at},
        ):
            from flask import request
            request.decoded_token = {"sub": "u1"}
            resp = ScheduleResource().patch(str(s["id"]))
        assert resp.status_code == 200
        body = resp.get_json()["schedule"]
        assert body["status"] == "active"


def _as_dt(value) -> datetime:
    """Read a timestamp the repository returns as a datetime or ISO string."""
    return value if isinstance(value, datetime) else datetime.fromisoformat(value)


class TestPutRunAt:
    """PUT reschedules a one-time task through ``run_at``."""

    def _once(self, conn, *, status="active", hours=1, tz="UTC"):
        agent_id = _make_agent(conn)
        fire = _now() + timedelta(hours=hours)
        return SchedulesRepository(conn).create(
            user_id="u1", agent_id=agent_id, trigger_type="once",
            instruction="i", run_at=fire,
            next_run_at=fire if status == "active" else None,
            timezone=tz, status=status,
        )

    def _put(self, app, conn, schedule_id, body):
        from docsgpt.api.user.schedules.routes import ScheduleResource

        with _patch_db(conn), app.test_request_context(
            f"/api/schedules/{schedule_id}", method="PUT", json=body,
        ):
            from flask import request
            request.decoded_token = {"sub": "u1"}
            return ScheduleResource().put(schedule_id)

    def test_moves_run_at_and_next_run_at(self, app, pg_conn):
        s = self._once(pg_conn)
        new_fire = (_now() + timedelta(hours=5)).replace(microsecond=0)
        resp = self._put(
            app, pg_conn, str(s["id"]), {"run_at": new_fire.isoformat()},
        )
        assert resp.status_code == 200
        row = SchedulesRepository(pg_conn).get(str(s["id"]), "u1")
        assert _as_dt(row["run_at"]) == new_fire
        assert _as_dt(row["next_run_at"]) == new_fire

    def test_naive_run_at_uses_the_effective_timezone(self, app, pg_conn):
        s = self._once(pg_conn, tz="UTC")
        # Noon is never ambiguous or skipped: a run two days out can land on a
        # DST transition, where the 1-3am wall clock reads as two UTC instants.
        local = (_now() + timedelta(days=2)).astimezone(
            __import__("zoneinfo").ZoneInfo("America/New_York"),
        ).replace(hour=12, minute=0, second=0, microsecond=0, tzinfo=None)
        resp = self._put(
            app, pg_conn, str(s["id"]),
            {"run_at": local.isoformat(), "timezone": "America/New_York"},
        )
        assert resp.status_code == 200
        row = SchedulesRepository(pg_conn).get(str(s["id"]), "u1")
        expected = local.replace(
            tzinfo=__import__("zoneinfo").ZoneInfo("America/New_York"),
        ).astimezone(timezone.utc)
        assert _as_dt(row["run_at"]) == expected
        assert row["timezone"] == "America/New_York"

    def test_rejects_past_run_at(self, app, pg_conn):
        s = self._once(pg_conn)
        past = (_now() - timedelta(minutes=5)).isoformat()
        resp = self._put(app, pg_conn, str(s["id"]), {"run_at": past})
        assert resp.status_code == 400
        assert "past" in resp.get_json()["message"]

    def test_rejects_beyond_horizon(self, app, pg_conn):
        s = self._once(pg_conn)
        far = (_now() + timedelta(days=4000)).isoformat()
        resp = self._put(app, pg_conn, str(s["id"]), {"run_at": far})
        assert resp.status_code == 400
        assert "horizon" in resp.get_json()["message"]

    def test_rejects_invalid_run_at(self, app, pg_conn):
        s = self._once(pg_conn)
        resp = self._put(app, pg_conn, str(s["id"]), {"run_at": "tomorrow"})
        assert resp.status_code == 400

    def test_rejects_run_at_on_recurring(self, app, pg_conn):
        agent_id = _make_agent(pg_conn)
        s = SchedulesRepository(pg_conn).create(
            user_id="u1", agent_id=agent_id, trigger_type="recurring",
            instruction="i", cron="0 9 * * *",
            next_run_at=_now() + timedelta(hours=1),
        )
        resp = self._put(
            app, pg_conn, str(s["id"]),
            {"run_at": (_now() + timedelta(hours=5)).isoformat()},
        )
        assert resp.status_code == 400
        assert "one-time" in resp.get_json()["message"]

    def test_rejects_cron_on_one_time(self, app, pg_conn):
        # A one-time task fires at run_at only: a cron would be saved and never used.
        s = self._once(pg_conn)
        resp = self._put(app, pg_conn, str(s["id"]), {"cron": "0 9 * * *", "name": "renamed"})
        assert resp.status_code == 400
        assert "recurring" in resp.get_json()["message"]
        row = SchedulesRepository(pg_conn).get(str(s["id"]), "u1")
        assert row["cron"] is None
        assert row["name"] != "renamed"

    def test_cron_on_recurring_is_still_saved(self, app, pg_conn):
        agent_id = _make_agent(pg_conn)
        s = SchedulesRepository(pg_conn).create(
            user_id="u1", agent_id=agent_id, trigger_type="recurring",
            instruction="i", cron="0 9 * * *",
            next_run_at=_now() + timedelta(hours=1),
        )
        resp = self._put(app, pg_conn, str(s["id"]), {"cron": "0 10 * * *"})
        assert resp.status_code == 200
        assert SchedulesRepository(pg_conn).get(str(s["id"]), "u1")["cron"] == "0 10 * * *"

    def test_paused_task_keeps_next_run_at_empty(self, app, pg_conn):
        s = self._once(pg_conn, status="paused")
        new_fire = (_now() + timedelta(hours=5)).replace(microsecond=0)
        resp = self._put(
            app, pg_conn, str(s["id"]), {"run_at": new_fire.isoformat()},
        )
        assert resp.status_code == 200
        row = SchedulesRepository(pg_conn).get(str(s["id"]), "u1")
        assert _as_dt(row["run_at"]) == new_fire
        assert row["next_run_at"] is None

    @pytest.mark.parametrize("status", ["completed", "cancelled"])
    def test_finished_task_cannot_be_rescheduled(self, app, pg_conn, status):
        s = self._once(pg_conn, status=status)
        resp = self._put(
            app, pg_conn, str(s["id"]),
            {"run_at": (_now() + timedelta(hours=5)).isoformat()},
        )
        assert resp.status_code == 409

    def test_task_already_dispatched_cannot_be_rescheduled(self, app, pg_conn):
        s = self._once(pg_conn)
        pg_conn.execute(
            text("UPDATE schedules SET next_run_at = NULL WHERE id = CAST(:id AS uuid)"),
            {"id": str(s["id"])},
        )
        resp = self._put(
            app, pg_conn, str(s["id"]),
            {"run_at": (_now() + timedelta(hours=5)).isoformat()},
        )
        assert resp.status_code == 409
        row = SchedulesRepository(pg_conn).get(str(s["id"]), "u1")
        assert row["next_run_at"] is None

    def test_dispatch_between_read_and_write_returns_409(self, app, pg_conn):
        """The dispatcher claims the task after the PUT read it as pending."""
        from docsgpt.api.user.schedules import routes

        s = self._once(pg_conn)
        original_run_at = SchedulesRepository(pg_conn).get(str(s["id"]), "u1")["run_at"]
        real_schedule_for = routes._schedule_for

        def read_then_dispatch(conn, schedule_id, user_id):
            row, acting = real_schedule_for(conn, schedule_id, user_id)
            conn.execute(
                text(
                    "UPDATE schedules SET next_run_at = NULL, last_run_at = now() "
                    "WHERE id = CAST(:id AS uuid)"
                ),
                {"id": schedule_id},
            )
            return row, acting

        with patch.object(routes, "_schedule_for", read_then_dispatch):
            resp = self._put(
                app, pg_conn, str(s["id"]),
                {"run_at": (_now() + timedelta(hours=5)).isoformat(), "name": "moved"},
            )
        assert resp.status_code == 409
        row = SchedulesRepository(pg_conn).get(str(s["id"]), "u1")
        assert row["next_run_at"] is None
        assert row["run_at"] == original_run_at
        assert row["name"] is None

    def test_pause_between_read_and_write_keeps_next_run_at_empty(self, app, pg_conn):
        """A pause after the read must not be re-armed by the reschedule."""
        from docsgpt.api.user.schedules import routes

        s = self._once(pg_conn)
        real_schedule_for = routes._schedule_for

        def read_then_pause(conn, schedule_id, user_id):
            row, acting = real_schedule_for(conn, schedule_id, user_id)
            conn.execute(
                text(
                    "UPDATE schedules SET status = 'paused', next_run_at = NULL "
                    "WHERE id = CAST(:id AS uuid)"
                ),
                {"id": schedule_id},
            )
            return row, acting

        with patch.object(routes, "_schedule_for", read_then_pause):
            resp = self._put(
                app, pg_conn, str(s["id"]),
                {"run_at": (_now() + timedelta(hours=5)).isoformat()},
            )
        assert resp.status_code == 409
        row = SchedulesRepository(pg_conn).get(str(s["id"]), "u1")
        assert row["status"] == "paused"
        assert row["next_run_at"] is None


class TestRunList:
    def test_list_owner_scoped(self, app, pg_conn):
        from docsgpt.api.user.schedules.routes import ScheduleRunList

        agent_id = _make_agent(pg_conn)
        s = SchedulesRepository(pg_conn).create(
            user_id="u1", agent_id=agent_id, trigger_type="recurring",
            instruction="i", cron="* * * * *",
            next_run_at=_now() + timedelta(hours=1),
        )
        with _patch_db(pg_conn), app.test_request_context(
            f"/api/schedules/{s['id']}/runs", method="GET",
        ):
            from flask import request
            request.decoded_token = {"sub": "u2"}
            resp = ScheduleRunList().get(str(s["id"]))
        assert resp.status_code == 404


class TestUnexpectedExceptionMasked:
    """Unexpected exceptions log full trace + return generic 500 (no leak)."""

    def test_unexpected_repo_error_returns_generic_500(self, app, pg_conn):
        from docsgpt.api.user.schedules.routes import ScheduleResource

        agent_id = _make_agent(pg_conn)
        s = SchedulesRepository(pg_conn).create(
            user_id="u1", agent_id=agent_id, trigger_type="recurring",
            instruction="i", cron="* * * * *",
            next_run_at=_now() + timedelta(hours=1),
        )

        # Mock the repo's ``get`` to raise an unexpected RuntimeError carrying
        # internal-sounding detail; the response must NOT echo that string.
        def _boom(*args, **kwargs):
            raise RuntimeError("internal detail: secret connection string")

        with _patch_db(pg_conn), patch.object(
            SchedulesRepository, "get_internal", side_effect=_boom,
        ), app.test_request_context(
            f"/api/schedules/{s['id']}", method="GET",
        ):
            from flask import request
            request.decoded_token = {"sub": "u1"}
            resp = ScheduleResource().get(str(s["id"]))
        assert resp.status_code == 500
        body = resp.get_json()
        assert body["success"] is False
        assert body["message"] == "internal error"
        # Defensive: the internal-sounding detail must not leak through.
        assert "secret connection string" not in resp.get_data(as_text=True)


class TestAgentScheduleStats:
    def _get(self, app, pg_conn, agent_id: str, *, user="u1", query=""):
        from docsgpt.api.user.schedules.routes import AgentScheduleStats

        with _patch_db(pg_conn), app.test_request_context(
            f"/api/agents/{agent_id}/schedules/stats{query}", method="GET",
        ):
            from flask import request
            request.decoded_token = {"sub": user} if user else None
            return AgentScheduleStats().get(agent_id)

    def _run(self, conn, schedule_id, user_id, agent_id, *, ago, **fields):
        from docsgpt.storage.db.repositories.schedule_runs import (
            ScheduleRunsRepository,
        )

        repo = ScheduleRunsRepository(conn)
        run = repo.record_pending(schedule_id, user_id, agent_id, _now() - ago)
        return repo.update(str(run["id"]), fields)

    def test_unauthorized(self, app):
        resp = self._get(app, None, "x", user=None)
        assert resp.status_code == 401

    def test_agent_not_found(self, app, pg_conn):
        resp = self._get(
            app, pg_conn, "00000000-0000-0000-0000-000000000000",
        )
        assert resp.status_code == 404
        assert resp.get_json()["message"] == "agent not found"

    def test_other_users_agent_not_found(self, app, pg_conn):
        agent_id = _make_agent(pg_conn, user_id="u2")
        resp = self._get(app, pg_conn, agent_id)
        assert resp.status_code == 404

    def test_empty_window(self, app, pg_conn):
        agent_id = _make_agent(pg_conn)
        resp = self._get(app, pg_conn, agent_id)
        assert resp.status_code == 200
        assert resp.get_json() == {
            "days": 30, "runs": 0, "failed": 0, "tokens": 0,
            "latest_failure": None,
        }

    def test_counts_and_latest_failure(self, app, pg_conn):
        agent_id = _make_agent(pg_conn)
        s = SchedulesRepository(pg_conn).create(
            user_id="u1", agent_id=agent_id, trigger_type="recurring",
            instruction="i", cron="* * * * *",
            next_run_at=_now() + timedelta(hours=1),
        )
        sid = str(s["id"])
        self._run(
            pg_conn, sid, "u1", agent_id, ago=timedelta(days=1),
            status="success", prompt_tokens=100, generated_tokens=50,
        )
        self._run(
            pg_conn, sid, "u1", agent_id, ago=timedelta(days=5),
            status="failed", prompt_tokens=10, generated_tokens=5,
            error_type="agent_error",
        )
        latest = self._run(
            pg_conn, sid, "u1", agent_id, ago=timedelta(days=2),
            status="timeout", prompt_tokens=1, generated_tokens=2,
            error_type="timeout",
        )
        self._run(
            pg_conn, sid, "u1", agent_id, ago=timedelta(days=45),
            status="failed", prompt_tokens=999, generated_tokens=999,
        )
        other = SchedulesRepository(pg_conn).create(
            user_id="u2", agent_id=agent_id, trigger_type="recurring",
            instruction="i", cron="* * * * *",
            next_run_at=_now() + timedelta(hours=1),
        )
        self._run(
            pg_conn, str(other["id"]), "u2", agent_id, ago=timedelta(hours=1),
            status="failed", prompt_tokens=7, generated_tokens=7,
        )

        resp = self._get(app, pg_conn, agent_id)
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["days"] == 30
        assert body["runs"] == 3
        assert body["failed"] == 2
        assert body["tokens"] == 168
        assert body["latest_failure"] == {
            "scheduled_for": latest["scheduled_for"],
            "status": "timeout",
            "error_type": "timeout",
        }

    @pytest.mark.parametrize(
        "query, expected",
        [("?days=0", 1), ("?days=-5", 1), ("?days=9999", 365),
         ("?days=7", 7), ("?days=abc", 30), ("", 30)],
    )
    def test_days_clamped(self, app, pg_conn, query, expected):
        agent_id = _make_agent(pg_conn)
        resp = self._get(app, pg_conn, agent_id, query=query)
        assert resp.status_code == 200
        assert resp.get_json()["days"] == expected

    def test_db_error_returns_500(self, app, pg_conn):
        from docsgpt.storage.db.repositories.schedule_runs import (
            ScheduleRunsRepository,
        )

        agent_id = _make_agent(pg_conn)
        with patch.object(
            ScheduleRunsRepository, "stats_for_agent",
            side_effect=RuntimeError("secret detail"), create=True,
        ):
            resp = self._get(app, pg_conn, agent_id)
        assert resp.status_code == 500
        assert "secret detail" not in resp.get_data(as_text=True)

    def test_route_registered_without_collision(self):
        from docsgpt.api.user.schedules.routes import (
            AgentScheduleStats,
            schedules_ns,
        )

        paths = {
            r.urls[0]: r.resource for r in schedules_ns.resources
        }
        assert paths["/agents/<string:agent_id>/schedules/stats"] is (
            AgentScheduleStats
        )

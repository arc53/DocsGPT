"""Saving a workflow that already runs and whose stored path is over 50 node visits.

Such graphs were stored before saves checked the path. A save may leave the
path as it is or bring it within the limit, but not change it to another
overlong one. Nothing new may start running it. Real repositories on ``pg_conn``.
"""

from __future__ import annotations

import copy
from unittest.mock import patch

import pytest
from flask import Flask
from sqlalchemy import Connection

from docsgpt.api.user.agents.portability import agent_to_yaml, serialize_agent
from docsgpt.api.user.workflows.routes import _write_graph, stored_graph
from docsgpt.core.settings import settings
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.schedules import SchedulesRepository
from docsgpt.storage.db.repositories.workflows import WorkflowsRepository

from tests.agents.test_workflow_visit_limit import _chain
from tests.api.user.agents.test_export_bounds import _import
from tests.api.user.agents.test_workflow_draft_triggers import _call, _schedule, _share, _webhook
from tests.api.user.agents.test_workflow_inline_graph import _create, _invalid_graph, _json, _update
from tests.api.user.test_resource_sponsors import OWNER, _row, _status

SAVES = pytest.mark.parametrize("save", ["agent", "workflow"])


@pytest.fixture
def app() -> Flask:
    return Flask(__name__)


def _store(conn: Connection, wid: str, graph: dict) -> None:
    """Write a graph as the next version, with no checks, as an older release did."""
    version = WorkflowsRepository(conn).get_by_id(wid)["current_graph_version"] + 1
    _write_graph(conn, wid, version, graph["nodes"], graph["edges"])
    WorkflowsRepository(conn).update(wid, OWNER, {"current_graph_version": version})


def _agent(app: Flask, conn: Connection, count: int = 60, *, status: str = "published") -> tuple[str, str]:
    resp = _create(app, conn, {
        "name": "Flow", "agent_type": "workflow", "status": status, "workflow_graph": _chain(3),
    })
    assert _status(resp) == 201, _json(resp)
    _store(conn, _json(resp)["workflow_id"], _chain(count))
    return _json(resp)["id"], _json(resp)["workflow_id"]


def _save(app: Flask, conn: Connection, save: str, agent_id: str, wid: str, graph: dict):
    if save == "agent":
        return _update(app, conn, agent_id, {"workflow_graph": graph})
    from docsgpt.api.user.workflows.routes import WorkflowDetail

    return _call(
        app, conn, WorkflowDetail, "put", f"/api/workflows/{wid}", json={"name": "Flow", **graph}, args=(wid,),
    )


def _warnings(save: str, resp) -> list:
    body = _json(resp)
    return (body if save == "agent" else body.get("data") or {}).get("warnings") or []


def _count(conn: Connection, wid: str) -> int:
    return len(stored_graph(conn, WorkflowsRepository(conn).get_by_id(wid))[0])


def _cosmetic(graph: dict) -> dict:
    graph = copy.deepcopy(graph)
    graph["nodes"][1].update({"title": "Renamed", "position": {"x": 9, "y": 9}, "data": {"note": "new"}})
    graph["nodes"].reverse()
    graph["edges"].reverse()
    return graph


def _assert_refused(resp, visits: int) -> None:
    assert _status(resp) == 400, _json(resp)
    assert len(_json(resp)["errors"]) == 1
    assert f"{visits} node visits" in _json(resp)["errors"][0]


class TestALiveAgent:
    @SAVES
    def test_an_unchanged_path_saves_with_a_warning(self, app: Flask, pg_conn: Connection, save: str) -> None:
        agent_id, wid = _agent(app, pg_conn)
        resp = _save(app, pg_conn, save, agent_id, wid, _cosmetic(_chain(60)))
        assert _status(resp) == 200, _json(resp)
        assert len(_warnings(save, resp)) == 1 and "60 node visits" in _warnings(save, resp)[0]
        nodes, _ = stored_graph(pg_conn, WorkflowsRepository(pg_conn).get_by_id(wid))
        assert {n["title"] for n in nodes if n["id"] == "n1"} == {"Renamed"}

    @SAVES
    def test_a_path_that_now_fits_saves_without_one(self, app: Flask, pg_conn: Connection, save: str) -> None:
        agent_id, wid = _agent(app, pg_conn)
        resp = _save(app, pg_conn, save, agent_id, wid, _chain(50))
        assert _status(resp) == 200, _json(resp)
        assert _warnings(save, resp) == []
        assert _count(pg_conn, wid) == 50
        # The allowance is gone with the path.
        _assert_refused(_save(app, pg_conn, save, agent_id, wid, _chain(60)), 60)

    @SAVES
    @pytest.mark.parametrize("count", [55, 100])
    def test_a_changed_path_still_too_long_is_refused(
        self, app: Flask, pg_conn: Connection, save: str, count: int
    ) -> None:
        agent_id, wid = _agent(app, pg_conn)
        _assert_refused(_save(app, pg_conn, save, agent_id, wid, _chain(count)), count)
        assert _count(pg_conn, wid) == 60

    @SAVES
    def test_the_other_rules_still_apply(self, app: Flask, pg_conn: Connection, save: str) -> None:
        agent_id, wid = _agent(app, pg_conn)
        graph = _chain(60)
        graph["nodes"][1]["data"] = {"operations": [{"expression": "1"}]}
        resp = _save(app, pg_conn, save, agent_id, wid, graph)
        assert _status(resp) == 400 and "no target variable" in _json(resp)["errors"][0]

    @SAVES
    def test_a_save_that_shortened_the_path_meanwhile_wins(
        self, app: Flask, pg_conn: Connection, save: str
    ) -> None:
        """The stored graph is read after the wait for the other save, so the old path can't come back."""
        agent_id, wid = _agent(app, pg_conn)
        # The agent save first takes the lock for the agent's own checks.
        module = "docsgpt.api.user.agents.routes" if save == "agent" else "docsgpt.api.user.workflows.routes"
        with patch(f"{module}.lock_owner_items", side_effect=lambda *_: _store(pg_conn, wid, _chain(50))):
            resp = _save(app, pg_conn, save, agent_id, wid, _chain(60))
        _assert_refused(resp, 60)
        assert _count(pg_conn, wid) == 50

    def test_a_workflow_deleted_during_the_wait_is_not_found(self, app: Flask, pg_conn: Connection) -> None:
        agent_id, wid = _agent(app, pg_conn)
        with patch(
            "docsgpt.api.user.workflows.routes.lock_owner_items",
            side_effect=lambda *_: WorkflowsRepository(pg_conn).delete(wid, OWNER),
        ):
            resp = _save(app, pg_conn, "workflow", agent_id, wid, _chain(60))
        assert _status(resp) == 404, _json(resp)

    def test_an_import_is_refused_even_with_the_same_path(
        self, app: Flask, pg_conn: Connection, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "AGENT_IMPORT_MAX_WORKFLOW_NODES", 200)
        agent_id, wid = _agent(app, pg_conn)
        doc = serialize_agent(pg_conn, _row(pg_conn, agent_id), OWNER)
        doc["metadata"] = {"id": agent_id}
        resp = _import(app, pg_conn, OWNER, json={"yaml": agent_to_yaml(doc)})
        assert _status(resp) == 400 and "60 node visits" in _json(resp)["message"]
        assert WorkflowsRepository(pg_conn).get_by_id(wid)["current_graph_version"] == 2

    @pytest.mark.parametrize("path", ["key", "webhook", "schedule", "link"])
    def test_a_draft_that_something_runs_counts(self, app: Flask, pg_conn: Connection, path: str) -> None:
        agent_id, wid = _agent(app, pg_conn, status="draft")
        if path == "schedule":
            SchedulesRepository(pg_conn).create(OWNER, agent_id, "recurring", "Run", cron="0 9 * * *")
        else:
            field = {"key": {"key": "k-1"}, "webhook": {"incoming_webhook_token": "t-1"}, "link": {"shared": True}}
            AgentsRepository(pg_conn).update(agent_id, OWNER, field[path])
        kept = _update(app, pg_conn, agent_id, {"workflow_graph": _cosmetic(_chain(60))})
        assert _status(kept) == 200 and _json(kept)["warnings"], _json(kept)
        _assert_refused(_update(app, pg_conn, agent_id, {"workflow_graph": _chain(55)}), 55)
        # Publishing it is a first publish of this path.
        published = _update(app, pg_conn, agent_id, {"status": "published", "workflow_graph": _chain(60)})
        _assert_refused(published, 60)

    def test_a_draft_on_a_workflow_another_live_agent_runs(self, app: Flask, pg_conn: Connection) -> None:
        _, wid = _agent(app, pg_conn)
        draft = _json(_create(app, pg_conn, {"name": "Copy", "agent_type": "workflow", "status": "draft"}))["id"]
        AgentsRepository(pg_conn).update_by_id(draft, {"workflow_id": wid})
        assert _status(_update(app, pg_conn, draft, {"workflow_graph": _chain(60)})) == 200
        _assert_refused(_update(app, pg_conn, draft, {"workflow_graph": _chain(55)}), 55)
        _assert_refused(_update(app, pg_conn, draft, {"status": "published", "workflow_graph": _chain(60)}), 60)


class TestADraftNothingRuns:
    @SAVES
    def test_any_path_saves(self, app: Flask, pg_conn: Connection, save: str) -> None:
        agent_id, wid = _agent(app, pg_conn, status="draft")
        assert _status(_save(app, pg_conn, save, agent_id, wid, _chain(100))) == 200
        assert _count(pg_conn, wid) == 100

    def test_the_workflow_endpoint_keeps_its_other_rules(self, app: Flask, pg_conn: Connection) -> None:
        agent_id, wid = _agent(app, pg_conn, status="draft")
        assert _status(_save(app, pg_conn, "workflow", agent_id, wid, _invalid_graph())) == 400

    @pytest.mark.parametrize("inline", [True, False])
    def test_a_first_publish_is_refused(self, app: Flask, pg_conn: Connection, inline: bool) -> None:
        agent_id, _ = _agent(app, pg_conn, status="draft")
        body = {"status": "published", **({"workflow_graph": _chain(60)} if inline else {})}
        _assert_refused(_update(app, pg_conn, agent_id, body), 60)
        assert _row(pg_conn, agent_id)["status"] == "draft"


class TestNewWaysToRunIt:
    """Refused on a live agent too, with a message that says to shorten the path."""

    @staticmethod
    def _assert_says_shorten(resp) -> None:
        _assert_refused(resp, 60)
        for key in ("message", "error"):
            assert "Shorten it to at most 50 node visits" in _json(resp)[key]

    def test_webhook_schedule_and_link(self, app: Flask, pg_conn: Connection) -> None:
        agent_id, _ = _agent(app, pg_conn)
        self._assert_says_shorten(_webhook(app, pg_conn, agent_id))
        self._assert_says_shorten(_schedule(app, pg_conn, agent_id))
        self._assert_says_shorten(_share(app, pg_conn, agent_id))
        row = _row(pg_conn, agent_id)
        assert not row["incoming_webhook_token"] and not row["shared"]
        assert SchedulesRepository(pg_conn).list_for_agent(agent_id, OWNER) == []

    def test_resuming_a_schedule(self, app: Flask, pg_conn: Connection) -> None:
        from docsgpt.api.user.schedules.routes import ScheduleResource

        agent_id, _ = _agent(app, pg_conn)
        sid = str(SchedulesRepository(pg_conn).create(
            OWNER, agent_id, "recurring", "Run", cron="0 9 * * *", status="paused",
        )["id"])
        self._assert_says_shorten(_call(
            app, pg_conn, ScheduleResource, "patch", f"/api/schedules/{sid}", json={"action": "resume"}, args=(sid,),
        ))

    @pytest.mark.parametrize("live", [True, False])
    def test_run_now_is_a_run_not_a_new_way(self, app: Flask, pg_conn: Connection, live: bool) -> None:
        """Run now on a schedule the agent has goes ahead; a finished task on a draft doesn't make it live."""
        from docsgpt.api.user.schedules.routes import ScheduleRunNow

        agent_id, _ = _agent(app, pg_conn, status="draft")
        sid = str(SchedulesRepository(pg_conn).create(
            OWNER, agent_id, "recurring", "Run", cron="0 9 * * *", status="active" if live else "completed",
        )["id"])
        with patch("docsgpt.api.user.tasks.execute_scheduled_run") as task:
            resp = _call(app, pg_conn, ScheduleRunNow, "post", f"/api/schedules/{sid}/run", args=(sid,))
        if live:
            assert _status(resp) == 202, _json(resp)
        else:
            self._assert_says_shorten(resp)
        assert task.apply_async.called is live

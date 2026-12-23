"""Running an agent that something can run and whose stored workflow path is over 50 node visits.

Such a path was stored before saves checked it. No entry point refuses the run
for it: the real engine stops the run at 50 visits. Only a draft that nothing
can run is still told its workflow isn't finished.
"""

from __future__ import annotations

from typing import Any, Optional
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask
from sqlalchemy import Engine

from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.schedule_runs import ScheduleRunsRepository
from docsgpt.storage.db.repositories.schedules import SchedulesRepository
from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
from docsgpt.storage.db.repositories.teams import TeamsRepository
from docsgpt.storage.db.repositories.workflows import WorkflowsRepository
from docsgpt.workspaces.principal import principal_id

from tests.agents.test_workflow_visit_limit import _chain
from tests.api.answer.test_draft_agent_runs import AGENT_MODEL, OWNER

pytestmark = [pytest.mark.unit, pytest.mark.fresh_db]

STOPPED = "The workflow stopped after 50 node visits."
UNFINISHED = "workflow_unfinished"


@pytest.fixture
def engine(pg_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Engine:
    """The test database behind every entry point, with the model lookups patched and nothing else."""
    from docsgpt.api.answer.services import stream_processor as sp

    monkeypatch.setattr("docsgpt.storage.db.session.get_engine", lambda: pg_engine)
    monkeypatch.setattr("docsgpt.api.user.scheduler_worker.get_engine", lambda: pg_engine)
    monkeypatch.setattr("docsgpt.notifications.notify.notify_user", lambda **kw: None)
    monkeypatch.setattr("docsgpt.llm.llm_creator.LLMCreator.create_llm", lambda *a, **kw: MagicMock())
    monkeypatch.setattr(sp, "calculate_doc_token_budget", lambda **kw: 1000)
    for module in (sp, "docsgpt.core.model_utils"):
        prefix = module if isinstance(module, str) else module.__name__
        monkeypatch.setattr(f"{prefix}.get_default_model_id", lambda: AGENT_MODEL)
        monkeypatch.setattr(f"{prefix}.get_provider_from_model_id", lambda *a, **kw: "openai")
        monkeypatch.setattr(f"{prefix}.get_api_key_for_provider", lambda *a, **kw: "k")
    monkeypatch.setattr(sp, "model_is_usable", lambda *a, **kw: True)
    monkeypatch.setattr("docsgpt.core.model_utils.validate_model_id", lambda *a, **kw: True)
    return pg_engine


def _seed(
    engine: Engine, graph: dict, *, schedule: bool = False, owner: str = OWNER, **fields: Any
) -> tuple[str, Optional[str]]:
    """A workflow agent on ``graph``, stored unchecked; returns its id and its schedule's."""
    from docsgpt.api.user.workflows.routes import _write_graph

    fields = {"status": "draft", **fields}
    with engine.begin() as conn:
        wid = str(WorkflowsRepository(conn).create(owner, "flow", created_by=OWNER)["id"])
        _write_graph(conn, wid, 1, graph["nodes"], graph["edges"])
        agent = AgentsRepository(conn).create(
            user_id=owner, created_by=OWNER, name="flow", agent_type="workflow", workflow_id=wid,
            default_model_id=AGENT_MODEL, tools=[], **fields,
        )
        agent_id, sid = str(agent["id"]), None
        if schedule:
            sid = str(SchedulesRepository(conn).create(owner, agent_id, "recurring", "Run", cron="0 9 * * *")["id"])
    return agent_id, sid


def _ask(user: Optional[str], **body: Any) -> tuple[int, str]:
    from flask import request

    from docsgpt.api.answer.routes.stream import StreamResource

    with Flask(__name__).test_request_context(
        "/stream", method="POST", json={"question": "hi", "isNoneDoc": True, **body}
    ), patch("docsgpt.api.answer.routes.base.QuotaService.check", return_value=None):
        request.decoded_token = {"sub": user} if user else None
        response = StreamResource().post()
        return response.status_code, response.get_data(as_text=True)


class TestChat:
    @pytest.mark.parametrize(
        "live",
        [
            {"status": "published"},
            {"incoming_webhook_token": "t-1"},
            {"schedule": True},
            {"shared": True, "shared_token": "s-1"},
            {"key": "k-1"},
        ],
        ids=["published without a key", "webhook", "schedule", "public link", "key"],
    )
    def test_a_live_agent_runs_and_stops_at_the_limit(self, engine: Engine, live: dict) -> None:
        agent_id, _ = _seed(engine, _chain(60), **live)
        status, body = _ask(OWNER, agent_id=agent_id)
        assert status == 200 and STOPPED in body, body

    def test_a_published_team_agent_without_a_key(self, engine: Engine) -> None:
        """An Editor publishes a team's agent keyless, so its members' chats read it from its row."""
        with engine.begin() as conn:
            team_id = str(TeamsRepository(conn).create("Ops", "ops", OWNER)["id"])
            TeamMembersRepository(conn).add_member(team_id, "member", "team_member")
        agent_id, _ = _seed(engine, _chain(60), owner=principal_id(team_id), status="published")
        status, body = _ask("member", agent_id=agent_id)
        assert status == 200 and STOPPED in body, body

    def test_a_public_link_visitor(self, engine: Engine) -> None:
        agent_id, _ = _seed(engine, _chain(60), shared=True, shared_token="s-1")
        status, body = _ask("visitor", agent_id=agent_id, shared_token="s-1")
        assert status == 200 and STOPPED in body, body

    def test_an_api_key_caller(self, engine: Engine) -> None:
        _seed(engine, _chain(60), status="published", key="k-1")
        status, body = _ask(None, api_key="k-1")
        assert status == 200 and STOPPED in body, body

    def test_a_draft_nothing_runs_is_still_unfinished(self, engine: Engine) -> None:
        agent_id, _ = _seed(engine, _chain(60))
        status, body = _ask(OWNER, agent_id=agent_id)
        assert status == 400 and UNFINISHED in body, body

    def test_any_other_broken_rule_still_refuses_a_live_agent(self, engine: Engine) -> None:
        graph = _chain(60)
        graph["nodes"][-1]["type"] = "state"
        agent_id, _ = _seed(engine, graph, status="published")
        status, body = _ask(OWNER, agent_id=agent_id)
        assert status == 400 and UNFINISHED in body, body


class TestHeadless:
    def test_a_webhook_delivery(self, engine: Engine) -> None:
        from docsgpt import worker

        agent_id, _ = _seed(engine, _chain(60), incoming_webhook_token="t-1")
        result = worker.agent_webhook_worker(MagicMock(), agent_id, {"event": "ping"})
        assert result["status"] == "failed" and STOPPED in result["error"], result

    @pytest.mark.parametrize("trigger", ["cron", "manual"])
    def test_a_scheduled_run(self, engine: Engine, trigger: str) -> None:
        from datetime import datetime, timezone

        from docsgpt.api.user.scheduler_worker import execute_scheduled_run_body

        agent_id, sid = _seed(engine, _chain(60), schedule=True)
        with engine.begin() as conn:
            run = ScheduleRunsRepository(conn).record_pending(
                sid, OWNER, agent_id, datetime.now(timezone.utc), trigger_source=trigger,
            )
        result = execute_scheduled_run_body(str(run["id"]), None)
        with engine.connect() as conn:
            row = ScheduleRunsRepository(conn).get_internal(str(run["id"]))
        assert result["status"] == "failed" and STOPPED in row["error"], row

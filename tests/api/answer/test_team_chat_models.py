"""Which custom models a chat may run on, and in whose account they resolve.

A team chat without an agent offers the instance's models and the team's own: a model asked for there resolves
in the team's account (``model_user_id`` is the team's principal). A person's own model is not offered in a
team chat: 400 ``custom_model_personal_only``. A Personal chat is unchanged. An agent always runs on its
owner's models, so a team agent shared into another team runs on the owning team's model, and a headless run of
a team agent does too. Real repositories and the real model registry on ``pg_conn``.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask, request
from sqlalchemy import Connection

from docsgpt.person_requests.resume import resume_run
from docsgpt.quotas.payer import billed_to
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.person_requests import PersonRequestsRepository
from docsgpt.storage.db.repositories.team_item_shares import TeamItemSharesRepository
from docsgpt.storage.db.repositories.user_custom_models import UserCustomModelsRepository
from docsgpt.storage.db.repositories.workflow_runs import WorkflowRunsRepository
from docsgpt.workspaces.context import WORKSPACE_HEADER
from tests.person_requests.flow import graph, routed, run, saved_workflow
from tests.workspaces.move_support import agent, grant, team


@pytest.fixture(autouse=True)
def _registry():
    from docsgpt.core.model_registry import ModelRegistry

    ModelRegistry.reset()
    yield
    ModelRegistry.reset()


@pytest.fixture
def use_conn(monkeypatch, pg_conn):
    @contextmanager
    def _yield():
        yield pg_conn

    for module in (
        "docsgpt.api.answer.services.stream_processor",
        "docsgpt.api.answer.services.conversation_service",
        "docsgpt.agents.tool_executor",
        "docsgpt.agents.headless_runner",
        # The model registry loads each account's custom models through the session module.
        "docsgpt.storage.db.session",
    ):
        monkeypatch.setattr(f"{module}.db_readonly", _yield, raising=False)
        monkeypatch.setattr(f"{module}.db_session", _yield, raising=False)
    return pg_conn


def _model(conn, owner: str, name: str) -> str:
    return str(UserCustomModelsRepository(conn).create(
        owner, "llama-3", name, "https://m.example/v1", f"sk-{name}", created_by="adam" if owner.startswith(
            "__team__") else None,
    )["id"])


@pytest.fixture
def world(use_conn):
    """Ops (alice owner, adam admin, eddie editor, vera viewer) with a team model, Dev (dora, rita) with its own;
    vera has a model of her own."""
    conn = use_conn
    ops, ops_p = team(conn)
    dev, dev_p = team(conn, owner="dora", name="Dev", members=(("rita", "team_viewer"),))
    return {
        "ops": ops, "ops_p": ops_p, "dev": dev, "dev_p": dev_p,
        "ops_model": _model(conn, ops_p, "Ops Llama"),
        "dev_model": _model(conn, dev_p, "Dev Llama"),
        "vera_model": _model(conn, "vera", "Vera Llama"),
    }


@contextmanager
def _request(workspace=None, caller="vera"):
    headers = {WORKSPACE_HEADER: workspace} if workspace is not None else {}
    with Flask(__name__).test_request_context("/stream", method="POST", headers=headers):
        request.decoded_token = {"sub": caller}
        yield


def _chat(caller="vera", workspace=None, **data):
    from docsgpt.api.answer.services.stream_processor import StreamProcessor

    with _request(workspace, caller):
        proc = StreamProcessor({"question": "q", **data}, {"sub": caller})
        proc._configure_agent()
        proc._validate_and_set_model()
    return proc


class TestTeamChatWithoutAnAgent:
    def test_runs_on_the_teams_model_in_the_teams_account(self, world):
        proc = _chat(workspace=world["ops"], model_id=world["ops_model"])
        assert proc.workspace_team_id == world["ops"]
        assert proc.model_id == world["ops_model"]
        assert proc.model_user_id == world["ops_p"]

    def test_an_instance_model_resolves_in_the_teams_account_too(self, world):
        proc = _chat(workspace=world["ops"], model_id="docsgpt-local")
        assert proc.model_id == "docsgpt-local"
        assert proc.model_user_id == world["ops_p"]

    def test_the_callers_own_model_is_refused(self, world):
        from docsgpt.api.answer.services.stream_processor import ChatWorkspaceError

        with pytest.raises(ChatWorkspaceError, match="can't be used in a team chat") as refused:
            _chat(workspace=world["ops"], model_id=world["vera_model"])
        assert (refused.value.status, refused.value.code) == (400, "custom_model_personal_only")

    def test_another_teams_model_is_refused(self, world):
        with pytest.raises(ValueError, match="Invalid model_id"):
            _chat(workspace=world["ops"], model_id=world["dev_model"])

    def test_an_inherited_default_keeps_the_team_account(self, world: dict) -> None:
        """Inherited and explicit defaults must resolve backups and screening in the same workspace."""
        from docsgpt.core.model_utils import get_default_model_id

        proc = _chat(workspace=world["ops"])
        assert proc.model_id == get_default_model_id()
        assert proc.model_user_id == world["ops_p"]


class TestPersonalChat:
    def test_runs_on_the_callers_own_model_in_their_account(self, world):
        proc = _chat(model_id=world["vera_model"])
        assert proc.workspace_team_id is None
        assert proc.model_id == world["vera_model"]
        assert proc.model_user_id == "vera"

    def test_a_teams_model_is_refused(self, world):
        with pytest.raises(ValueError, match="Invalid model_id"):
            _chat(model_id=world["ops_model"])


class TestAgentChats:
    def test_a_team_agent_shared_into_another_team_runs_on_the_owning_teams_model(self, use_conn, world):
        agent = str(AgentsRepository(use_conn).create(
            world["ops_p"], "Ops helper", "published", key="ops-model-key", default_model_id=world["ops_model"],
            created_by="alice",
        )["id"])
        TeamItemSharesRepository(use_conn).share(world["ops"], world["dev"], "agent", agent, "adam")

        proc = _chat(caller="rita", workspace=world["dev"], agent_id=agent, model_id=world["dev_model"])

        assert proc.workspace_team_id == world["dev"]
        assert proc.model_id == world["ops_model"]
        assert proc.model_user_id == world["ops_p"]

    @pytest.mark.parametrize("model_key", ["ops_model", "vera_model"])
    def test_a_headless_run_of_a_team_agent_runs_on_the_teams_model_only(self, monkeypatch, world, model_key):
        from docsgpt.agents import headless_runner as hr

        created: dict = {}
        agent = MagicMock(name="agent")
        agent.gen.return_value = iter([{"answer": "ok"}])
        agent.llm.token_usage = {}

        def _create_agent(cls, type_, *args, **kwargs):
            created.update(kwargs)
            return agent

        monkeypatch.setattr(hr, "get_prompt", lambda _pid: "system prompt")
        monkeypatch.setattr(hr.RetrieverCreator, "create_retriever",
                            classmethod(lambda cls, *a, **kw: MagicMock(search=MagicMock(return_value=[]))))
        monkeypatch.setattr(hr, "ToolExecutor", lambda *a, **kw: MagicMock(headless_denials=[]))
        monkeypatch.setattr(hr.AgentCreator, "create_agent", classmethod(_create_agent))
        monkeypatch.setattr(hr.QuotaService, "check", lambda *a, **kw: None)
        config = {"user_id": world["ops_p"], "id": "agent-1", "default_model_id": world[model_key],
                  "agent_type": "classic"}
        with patch("docsgpt.core.model_utils.get_api_key_for_provider", return_value="k"), \
                patch("docsgpt.core.model_utils.get_default_model_id", return_value="docsgpt-local"), \
                patch("docsgpt.utils.calculate_doc_token_budget", return_value=1000):
            if model_key == "vera_model":
                from docsgpt.llm.llm_creator import ModelNotAvailableError

                with pytest.raises(ModelNotAvailableError):
                    hr.run_agent_headless(config, "do the thing", payer="eddie")
                assert not created
                return
            hr.run_agent_headless(config, "do the thing", payer="eddie")

        assert created["model_id"] == world[model_key]
        assert created["model_user_id"] == world["ops_p"]
        assert created["decoded_token"] == {"sub": world["ops_p"]}


class TestWorkflowPreviewResume:
    """An editor previews Alice's graph with their own or their workspace's run model."""

    @pytest.fixture
    def clients(self, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
        """Exercise real model resolution and client construction without calling a provider."""
        clients = MagicMock()
        monkeypatch.setattr("docsgpt.security.safe_url.validate_user_base_url", lambda url: None)
        monkeypatch.setattr("docsgpt.security.safe_url.pinned_httpx_client", lambda url: None)
        monkeypatch.setattr("docsgpt.llm.openai.OpenAI", clients)
        monkeypatch.setattr("docsgpt.quotas.service.QuotaService.check", lambda *args, **kwargs: None)
        return clients

    @staticmethod
    def _preview(conn: Connection, world: dict, *, in_team: bool) -> str:
        """Pause an authorized editor's preview before an inherited and a pinned model step."""
        workflow_id = saved_workflow(conn, "alice")
        agent_id = agent(conn, "alice", agent_type="workflow", workflow_id=workflow_id)
        grant(conn, world["ops"], "agent", agent_id, "alice", level="editor")
        pinned = _model(conn, "alice", "Alice")
        model = world["ops_model"] if in_team else _model(conn, "eddie", "Eddie")
        built = graph(second_ask=True)
        next(edge for edge in built["edges"] if edge["target"] == "ok")["target"] = "inherit"
        built["nodes"].extend(
            [
                {"id": "inherit", "type": "agent", "data": {"model_user_id": "vera"}},
                {"id": "pinned", "type": "agent", "data": {"model_id": pinned, "model_user_id": "vera"}},
            ]
        )
        built["edges"].extend(
            [
                {"id": "a", "source": "inherit", "target": "pinned"},
                {"id": "b", "source": "pinned", "target": "ok"},
            ]
        )
        processor = _chat(
            caller="eddie",
            workspace=world["ops"] if in_team else None,
            workflow_id=workflow_id,
            workflow=built,
            model_id=model,
            model_user_id="vera",
            passthrough={"model_user_id": "vera"},
        )
        assert processor.builder_preview
        preview = processor.create_agent()
        with billed_to("eddie", kind="chat", team_id=processor.workspace_team_id):
            run(preview)
        return preview._engine.workflow_run_id

    @staticmethod
    def _approve(conn: Connection, run_id: str) -> dict:
        """Settle the current request and run the real headless continuation."""
        requests = PersonRequestsRepository(conn)
        request_id = str(requests.open_for_run(run_id)["id"])
        assert requests.claim_answer(request_id, "eddie", answer="approve").won
        return resume_run(run_id, request_id)

    @pytest.mark.parametrize("in_team", [False, True], ids=["personal", "team"])
    def test_editor_and_author_models_survive_two_pauses(
        self, use_conn: Connection, world: dict, clients: MagicMock, in_team: bool
    ) -> None:
        """Only inherited steps use the preview model. Explicit steps and tools keep the graph owner."""
        from docsgpt.agents.workflows.node_agent import WorkflowNodeClassicAgent

        conn = use_conn
        runs = WorkflowRunsRepository(conn)
        model_owner = world["ops_p"] if in_team else "eddie"
        seen = []

        def reply(step: WorkflowNodeClassicAgent, query: str) -> Iterator[dict]:
            """Record the step's real dispatch and tool accounts before standing in for the provider."""
            seen.append((step.llm.model_user_id, step.llm.api_key, step.tool_executor.tool_owner))
            yield {"answer": "ok"}

        with routed(conn), patch.object(WorkflowNodeClassicAgent, "gen", reply):
            run_id = self._preview(conn, world, in_team=in_team)
            first = runs.get(run_id)["checkpoint"]
            assert first["model_user_id"] == model_owner
            assert self._approve(conn, run_id)["status"] == "waiting"
            checkpoint = runs.get(run_id)["checkpoint"]
            assert checkpoint["model_user_id"] == model_owner
            assert checkpoint["workflow_owner_id"] == "alice"
            assert checkpoint["run_user_id"] == checkpoint["payer"] == "eddie"
            assert checkpoint["step_count"] == 4
            # A worker can still have the old key cached when someone edits the model during a pause.
            assert UserCustomModelsRepository(conn).update(
                first["model_id"],
                model_owner,
                {"api_key_plaintext": "sk-current", "base_url": "https://new.example/v1"},
            )
            clients.reset_mock()
            assert self._approve(conn, run_id)["status"] == "completed"

        assert clients.call_args_list[0].kwargs == {"api_key": "sk-current", "base_url": "https://new.example/v1"}
        assert seen == [(model_owner, "sk-current", "alice"), ("alice", "sk-Alice", "alice")]

    @pytest.mark.parametrize("change", ["deleted", "disabled"])
    def test_unavailable_preview_model_stops_before_dispatch_and_keeps_the_answer(
        self, use_conn: Connection, world: dict, clients: MagicMock, change: str
    ) -> None:
        """A cached preview model that went away must not be replaced by a default."""
        conn = use_conn
        runs = WorkflowRunsRepository(conn)
        models = UserCustomModelsRepository(conn)
        with routed(conn):
            run_id = self._preview(conn, world, in_team=False)
            model_id = runs.get(run_id)["checkpoint"]["model_id"]
            if change == "deleted":
                assert models.delete(model_id, "eddie")
            else:
                assert models.update(model_id, "eddie", {"enabled": False})
            clients.reset_mock()
            assert self._approve(conn, run_id)["ended"] == "resume_failed"

        clients.assert_not_called()
        row = runs.get(run_id)
        assert row["status"] == "failed"
        assert row["result"]["error_code"] == "model_unavailable"
        assert row["result"]["review"]["answer_id"] == "approve"
        assert row["steps"][-1]["error"] == row["result"]["error"]
        assert "choose" in row["result"]["error"].lower()
        assert model_id not in row["result"]["error"]

    def test_leaving_the_team_blocks_its_model_on_resume(
        self, use_conn: Connection, world: dict, clients: MagicMock
    ) -> None:
        """A saved team model account grants no access after the editor leaves the workspace."""
        from docsgpt.storage.db.repositories.team_members import TeamMembersRepository

        with routed(use_conn):
            run_id = self._preview(use_conn, world, in_team=True)
            assert TeamMembersRepository(use_conn).remove_member(world["ops"], "eddie")
            clients.reset_mock()
            assert self._approve(use_conn, run_id)["ended"] == "payer_left"
        clients.assert_not_called()

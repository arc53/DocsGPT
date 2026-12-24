"""The tool-result guardrail on background work: job results and wake data, before they are stored."""

from __future__ import annotations

import json
import threading
import uuid
from unittest.mock import Mock

import pytest
from sqlalchemy import Engine, text

from docsgpt.agents.tool_executor import ToolExecutor
from docsgpt.background import guard, jobs, sandbox_runner, wake
from docsgpt.background.context import BackgroundContext, bind_turn
from docsgpt.guardrails.config import GuardrailsConfig
from docsgpt.guardrails.types import TOOL_RESULT_BLOCKED_NOTE
from docsgpt.sandbox.base import DetachedState, ExecResult
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.background_jobs import BackgroundJobsRepository
from docsgpt.storage.db.repositories.conversations import ConversationsRepository

from .test_executor_handoff import _TOOLS, _call, _drain, _executor, _job_for, _SlowTool, _wait_for
from .test_sandbox_runner import _Backend, _sandbox_job


pytestmark = pytest.mark.fresh_db

SECRET = "AKIAIOSFODNN7EXAMPLE"

_BLOCK_RAVEN = {"check": "denylist", "stage": "tool_result", "action": "block", "settings": {"terms": ["raven"]}}
_REDACT_SECRETS = {"check": "secrets", "stage": "tool_result", "action": "redact"}


def _guardrails(*controls):
    return {"enabled": True, "mode": "scan_all", "controls": list(controls)}


def _floor(monkeypatch, *controls):
    monkeypatch.setattr("docsgpt.guardrails.floor._floor", GuardrailsConfig.model_validate(_guardrails(*controls)))


@pytest.fixture()
def block_floor(monkeypatch):
    """An instance floor that withholds any tool result naming "raven"."""
    _floor(monkeypatch, _BLOCK_RAVEN)


@pytest.fixture()
def redact_floor(monkeypatch):
    """An instance floor that masks credentials in tool results."""
    _floor(monkeypatch, _REDACT_SECRETS)


@pytest.fixture()
def no_delivery(monkeypatch):
    delivered = []
    monkeypatch.setattr(jobs, "_deliver", delivered.append)
    return delivered


@pytest.fixture()
def scheduled(monkeypatch):
    calls = []
    monkeypatch.setattr(wake, "schedule_continuation", lambda cid, countdown=2.0, attempt=0: calls.append(cid))
    return calls


def _context(conversation_id, message_id, agent_id=None):
    context = BackgroundContext(
        user_id="u1", conversation_id=conversation_id, origin_message_id=message_id, agent_id=agent_id
    )
    context._auto_resume = True
    return context


def _new_job(conversation_id, message_id, *, agent_id=None, tool_name="read_webpage", action_name="read"):
    row, _ = jobs.create_job(
        _context(conversation_id, message_id, agent_id),
        tool_name=tool_name,
        action_name=action_name,
        journal_key=f"{message_id}:c1",
        arguments={},
    )
    return row


def _get(engine, job_id):
    with engine.connect() as conn:
        return BackgroundJobsRepository(conn).get(job_id)


def _events(engine):
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT message_id, stage, check_name FROM guardrail_events")).fetchall()
    return [dict(r._mapping) for r in rows]


def _wakes(engine, conversation_id):
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT * FROM conversation_wakes WHERE conversation_id = CAST(:c AS uuid) ORDER BY created_at"),
            {"c": conversation_id},
        ).fetchall()
    return [dict(r._mapping) for r in rows]


def _agent(engine, guardrails, default_model_id=None):
    with engine.begin() as conn:
        row = AgentsRepository(conn).create(
            "u1", "a", "published", config={"guardrails": guardrails}, default_model_id=default_model_id
        )
    return str(row["id"])


@pytest.fixture
def policy_judge(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Record the model and owner selected by an actual tool-result policy check."""
    _floor(monkeypatch, {"check": "policy", "stage": "tool_result", "settings": {"policy": "Check the content."}})
    monkeypatch.setattr(guard.settings, "GUARDRAILS_JUDGE_MODEL", None)
    create = Mock()
    create.return_value.gen.return_value = '{"violation":false}'
    monkeypatch.setattr("docsgpt.llm.llm_creator.LLMCreator.create_llm", create)
    return create


@pytest.mark.parametrize("shared_agent", [False, True])
def test_job_and_wake_resolve_the_model_as_the_workspace_or_agent_owner(
    bg_db: Engine, policy_judge: Mock, shared_agent: bool,
) -> None:
    """A shared agent owns its model even when used in a different team's conversation."""
    from docsgpt.storage.db.repositories.team_item_shares import TeamItemSharesRepository
    from docsgpt.storage.db.repositories.teams import TeamsRepository
    from docsgpt.workspaces.principal import principal_id

    with bg_db.begin() as conn:
        team = TeamsRepository(conn).create("Ops", "ops", "u1")
        owner = principal_id(team["id"])
        agent_id = None
        if shared_agent:
            sales = TeamsRepository(conn).create("Sales", "sales", "u2")
            owner = principal_id(sales["id"])
            agent = AgentsRepository(conn).create(owner, "shared", "published", default_model_id="new-default")
            agent_id = str(agent["id"])
            TeamItemSharesRepository(conn).share(sales["id"], team["id"], "agent", agent_id, "u2")
        repo = ConversationsRepository(conn)
        cid = str(repo.create("u1", "chat", team_id=team["id"], agent_id=agent_id)["id"])
        model = str(uuid.uuid4())
        mid = str(repo.append_message(cid, {"prompt": "p", "response": "r", "model_id": model})["id"])
    job = _new_job(cid, mid, agent_id=agent_id)
    guard.guard_job_texts(job, "result", "tail")
    guard.guard_payload(user_id="u1", conversation_id=cid, source="monitor", payload={"text": "data"})
    assert policy_judge.call_count == 3
    for call in policy_judge.call_args_list:
        assert call.kwargs["model_id"] == model
        assert call.kwargs["model_user_id"] == owner
        assert call.kwargs["decoded_token"] == {"sub": "u1"}


def test_a_removed_member_cannot_send_results_to_the_team_model(bg_db: Engine, policy_judge: Mock) -> None:
    """A job can finish after the caller loses access to its workspace."""
    from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
    from docsgpt.storage.db.repositories.teams import TeamsRepository

    with bg_db.begin() as conn:
        team_id = TeamsRepository(conn).create("Ops", "ops", "owner")["id"]
        TeamMembersRepository(conn).add_member(team_id, "u1")
        repo = ConversationsRepository(conn)
        cid = str(repo.create("u1", "chat", team_id=team_id)["id"])
        mid = str(repo.append_message(cid, {"prompt": "p", "response": "r", "model_id": "team-model"})["id"])
    job = _new_job(cid, mid)
    with bg_db.begin() as conn:
        TeamMembersRepository(conn).remove_member(team_id, "u1")
    guard.guard_job_texts(job, "result")
    guard.guard_payload(user_id="u1", conversation_id=cid, source="monitor", payload={"text": "data"})
    policy_judge.assert_not_called()


def test_a_turn_with_no_message_keeps_its_model_on_the_job(
    bg_db: Engine, conversation: tuple[str, str], policy_judge: Mock,
) -> None:
    """A poll-only resume may have no message, and a silent continuation discards its own."""
    cid, _ = conversation
    executor = ToolExecutor(user="u1")
    executor.model_id = "turn-model"
    context = bind_turn(executor, conversation_id=cid, message_id=None, decoded_token={"sub": "u1"}, api_route=True)
    job, _ = jobs.create_job(context, tool_name="read_webpage", action_name="read", journal_key="k", arguments={})
    jobs.finalize(job["id"], status="completed", result={"text": "result"}, deliver=False)
    policy_judge.assert_called_once()
    assert policy_judge.call_args.kwargs["model_id"] == "turn-model"


@pytest.mark.parametrize("control_model", [None, "control-judge"])
def test_explicit_judges_override_the_turn_model(
    bg_db: Engine, policy_judge: Mock, monkeypatch: pytest.MonkeyPatch, control_model: str | None,
) -> None:
    """The policy's model wins over the instance judge, and both override the chat model."""
    monkeypatch.setattr(guard.settings, "GUARDRAILS_JUDGE_MODEL", "instance-judge")
    _floor(monkeypatch, {
        "check": "policy", "stage": "tool_result", "settings": {"policy": "Check the content.", "model": control_model},
    })
    with bg_db.begin() as conn:
        repo = ConversationsRepository(conn)
        cid = str(repo.create("u1", "chat")["id"])
        mid = str(repo.append_message(cid, {"prompt": "p", "response": "r", "model_id": "removed"})["id"])
    guard.guard_job_texts(_new_job(cid, mid), "result")
    guard.guard_payload(user_id="u1", conversation_id=cid, source="monitor", payload={"text": "data"})
    assert [call.kwargs["model_id"] for call in policy_judge.call_args_list] == [control_model or "instance-judge"] * 2


class TestJobResults:
    def test_the_continuing_thread_stores_the_withheld_note(
        self, bg_db, conversation, monkeypatch, block_floor, no_delivery
    ):
        monkeypatch.setattr("docsgpt.core.settings.settings.BACKGROUND_YIELD_SECONDS", 1)
        conversation_id, message_id = conversation
        gate = threading.Event()
        tool = _SlowTool(0, gate)
        executor = _executor(conversation_id, message_id, tool, monkeypatch)
        result, _ = _drain(executor.execute(_TOOLS, _call({"url": "raven"}), "OpenAILLM"))[1]
        assert result["status"] == "running"
        gate.set()
        finished = _wait_for(lambda: (j := _job_for(bg_db, conversation_id)) and j["status"] != "working" and j)
        assert finished["status"] == "completed"
        assert finished["result"]["text"] == TOOL_RESULT_BLOCKED_NOTE
        with bg_db.connect() as conn:
            journal = conn.execute(
                text("SELECT result FROM tool_call_attempts WHERE call_id = :k"), {"k": f"{message_id}:c1"}
            ).scalar()
        assert "raven" not in json.dumps(journal)
        # Recorded against the turn that started the job, as a foreground scan is.
        assert {(str(e["message_id"]), e["stage"], e["check_name"]) for e in _events(bg_db)} == {
            (message_id, "tool_result", "denylist")
        }

    def test_the_celery_runner_stores_the_withheld_note(
        self, bg_db, conversation, monkeypatch, block_floor, no_delivery
    ):
        from docsgpt.background import celery_runner

        conversation_id, message_id = conversation
        queued = []
        monkeypatch.setattr(celery_runner, "enqueue", lambda job_id, payload: queued.append((job_id, payload)) or True)
        tool = _SlowTool(0)
        executor = _executor(conversation_id, message_id, tool, monkeypatch)
        _drain(executor.execute(_TOOLS, _call({"url": "raven", "background": True}), "OpenAILLM"))
        job_id, payload = queued[0]
        monkeypatch.setattr(ToolExecutor, "get_tools", lambda self: _TOOLS)
        monkeypatch.setattr(ToolExecutor, "_get_or_load_tool", lambda self, *a, **k: tool)
        assert celery_runner.run_job(job_id, payload)["state"] == "finished"
        assert _get(bg_db, job_id)["result"]["text"] == TOOL_RESULT_BLOCKED_NOTE

    def test_the_sandbox_poller_guards_the_result_and_the_output(
        self, bg_db, conversation, monkeypatch, block_floor, no_delivery
    ):
        monkeypatch.setattr(sandbox_runner, "enqueue_poll", lambda job_id, countdown: None)
        job_id = _sandbox_job(*conversation)
        backend = _Backend([DetachedState(done=True, result=ExecResult(stdout="the raven\n"), output="the raven\n")])
        monkeypatch.setattr(sandbox_runner, "_poll_backend", lambda: backend)
        assert sandbox_runner.poll_job(job_id)["state"] == "finished"
        row = _get(bg_db, job_id)
        assert row["result"]["text"] == TOOL_RESULT_BLOCKED_NOTE
        assert row["output_tail"] == TOOL_RESULT_BLOCKED_NOTE
        # The continuation reads the stored result: the note, never the output.
        assert "raven" not in json.dumps(wake.job_event(row))

    def test_a_redaction_keeps_the_rest_of_the_result(self, bg_db, conversation, redact_floor, no_delivery):
        row = _new_job(*conversation)
        done = jobs.complete_from_tool(
            row["id"], tool=object(), action_name="read", parameters={}, value=f"key {SECRET} works"
        )
        assert SECRET not in done["result"]["text"]
        assert done["result"]["text"].endswith("works")
        assert done["status"] == "completed"

    def test_the_jobs_agent_brings_its_own_guardrails(self, bg_db, conversation, no_delivery):
        from docsgpt.core.model_utils import get_default_model_id

        # A judge check would run on the agent's own model.
        agent_id = _agent(bg_db, _guardrails(_BLOCK_RAVEN), default_model_id=get_default_model_id())
        row = _new_job(*conversation, agent_id=agent_id)
        done = jobs.complete_from_tool(row["id"], tool=object(), action_name="read", parameters={}, value="raven")
        assert done["result"]["text"] == TOOL_RESULT_BLOCKED_NOTE

    @pytest.mark.parametrize("tool_name, action_name, masked", [
        ("graph_search", "search_entities", True),
        ("internal_search", "search", True),
        ("internal_search", "list_files", False),
        ("read_webpage", "read", False),
    ])
    def test_a_search_tools_result_gets_the_retrieval_redaction(
        self, bg_db, conversation, monkeypatch, no_delivery, tool_name, action_name, masked
    ):
        # A search call that outlives the yield window finishes as a job; its entities and headers are
        # read out of retrieved documents, as in the foreground.
        _floor(monkeypatch, {"check": "pii", "stage": "retrieval", "action": "redact",
                             "settings": {"entities": ["EMAIL"]}})
        row = _new_job(*conversation, tool_name=tool_name, action_name=action_name)
        done = jobs.complete_from_tool(
            row["id"], tool=object(), action_name=action_name, parameters={}, value="- ada@example.com (person)"
        )
        assert ("ada@example.com" not in done["result"]["text"]) is masked

    @pytest.mark.parametrize("tool_name, action_name, withheld", [
        ("graph_search", "search_entities", True),
        ("internal_search", "search", True),
        ("internal_search", "list_files", False),
        ("read_webpage", "read", False),
    ])
    def test_a_search_tools_result_a_retrieval_block_matches_is_withheld(
        self, bg_db, conversation, monkeypatch, no_delivery, tool_name, action_name, withheld
    ):
        _floor(monkeypatch, {"check": "denylist", "stage": "retrieval", "action": "block",
                             "settings": {"terms": ["raven"]}})
        row = _new_job(*conversation, tool_name=tool_name, action_name=action_name)
        done = jobs.complete_from_tool(
            row["id"], tool=object(), action_name=action_name, parameters={}, value="- raven (bird)"
        )
        assert (done["result"]["text"] == TOOL_RESULT_BLOCKED_NOTE) is withheld

    def test_a_search_tools_result_a_retrieval_flag_matches_is_recorded_and_kept(
        self, bg_db, conversation, monkeypatch, no_delivery
    ):
        _floor(monkeypatch, {"check": "denylist", "stage": "retrieval", "action": "flag",
                             "settings": {"terms": ["raven"]}})
        recorded = []
        monkeypatch.setattr("docsgpt.guardrails.runtime.GuardrailRecorder.flush",
                            lambda self, mid=None: recorded.extend((r["check_name"], r["action"]) for r in self._rows))
        row = _new_job(*conversation, tool_name="graph_search", action_name="search_entities")
        done = jobs.complete_from_tool(
            row["id"], tool=object(), action_name="search_entities", parameters={}, value="- raven (bird)"
        )
        assert done["result"]["text"] == "- raven (bird)"
        assert recorded == [("denylist", "flag")]

    def test_no_active_guardrails_leave_the_result_alone(self, bg_db, conversation, no_delivery):
        row = _new_job(*conversation)
        done = jobs.complete_from_tool(row["id"], tool=object(), action_name="read", parameters={}, value="raven")
        assert done["result"]["text"] == "raven"

    def test_a_failing_guardrail_lets_the_result_through(
        self, bg_db, conversation, monkeypatch, block_floor, no_delivery
    ):
        def boom(self, value, stage, controls=None):
            raise RuntimeError("scanner down")

        monkeypatch.setattr("docsgpt.guardrails.engine.GuardrailEngine.evaluate", boom)
        row = _new_job(*conversation)
        done = jobs.complete_from_tool(row["id"], tool=object(), action_name="read", parameters={}, value="raven")
        assert done["result"]["text"] == "raven"

    def test_a_job_that_already_ended_is_not_scanned(self, bg_db, conversation, monkeypatch, block_floor, no_delivery):
        row = _new_job(*conversation)
        jobs.finalize(row["id"], status="cancelled")
        scanned = []
        monkeypatch.setattr(guard, "guard_job_texts", lambda *a: scanned.append(a) or a[1:])
        assert jobs.finalize(row["id"], status="completed", result={"text": "raven", "status": "completed"}) is None
        assert scanned == []

    def test_an_unreadable_job_withholds_its_result(self, bg_db, conversation, monkeypatch, block_floor):
        # Without the job row there is no telling which agent's controls apply.
        attempts = []

        def broken():
            attempts.append(1)
            raise RuntimeError("db down")

        monkeypatch.setattr(jobs, "db_readonly", broken)
        monkeypatch.setattr(guard.time, "sleep", lambda s: None)
        result, tail = jobs._guard_final(
            "00000000-0000-0000-0000-000000000000",
            {"text": "raven", "status": "failed", "script_error": "raven"},
            "the raven",
        )
        assert result == {"text": TOOL_RESULT_BLOCKED_NOTE, "status": "failed"}
        assert tail == TOOL_RESULT_BLOCKED_NOTE
        assert len(attempts) == guard.READ_ATTEMPTS

    def test_a_job_read_hiccup_keeps_the_result(self, bg_db, conversation, monkeypatch, no_delivery):
        # The agent has no controls: a read that fails once must not cost the job its result.
        row = _new_job(*conversation)
        real = jobs.db_readonly
        failures = [RuntimeError("db hiccup")]

        def flaky():
            if failures:
                raise failures.pop()
            return real()

        monkeypatch.setattr(jobs, "db_readonly", flaky)
        monkeypatch.setattr(guard.time, "sleep", lambda s: None)
        done = jobs.finalize(row["id"], status="completed", result={"text": "raven", "status": "completed"},
                             output_tail="the raven")
        assert done["result"]["text"] == "raven"
        assert done["output_tail"] == "the raven"

    def test_guardrails_switched_off_read_nothing_without_a_whole_result(self, monkeypatch, block_floor):
        monkeypatch.setattr(jobs.settings, "GUARDRAILS_ENABLED", False)
        monkeypatch.setattr(jobs, "db_readonly", lambda: pytest.fail("read the job"))
        assert jobs._guard_final("j", {"text": "raven", "status": "completed"}, "the raven") == (
            {"text": "raven", "status": "completed"},
            "the raven",
        )

    def test_guardrails_switched_off_keep_the_result_of_an_unreadable_job(self, monkeypatch, block_floor):
        def broken():
            raise RuntimeError("db down")

        monkeypatch.setattr(jobs.settings, "GUARDRAILS_ENABLED", False)
        monkeypatch.setattr(jobs, "db_readonly", broken)
        monkeypatch.setattr(guard.time, "sleep", lambda s: None)
        # A whole result could be stored behind a ref, so the row is read; it fails and the texts stay.
        assert jobs._guard_final("j", {"text": "raven", "status": "completed"}, "the raven", whole="raven") == (
            {"text": "raven", "status": "completed"},
            "the raven",
        )

    def test_an_unreadable_job_with_nothing_to_scan_keeps_its_result(self, monkeypatch):
        monkeypatch.setattr(jobs, "db_readonly", lambda: pytest.fail("read the job"))
        assert jobs._guard_final("j", {"text": "", "status": "completed"}, None) == (
            {"text": "", "status": "completed"},
            None,
        )

    def test_a_failing_engine_build_stores_the_withheld_note(self, bg_db, conversation, monkeypatch, no_delivery):
        def broken(**kw):
            raise RuntimeError("no config")

        monkeypatch.setattr(guard, "engine_for", broken)
        row = _new_job(*conversation, tool_name="graph_search", action_name="search_entities")
        done = jobs.finalize(
            row["id"], status="completed", result={"text": "- raven (bird)", "status": "completed"},
            output_tail="the raven",
        )
        assert done["status"] == "completed"
        assert done["result"]["text"] == TOOL_RESULT_BLOCKED_NOTE
        assert done["output_tail"] == TOOL_RESULT_BLOCKED_NOTE
        assert "raven" not in json.dumps(wake.job_event(done))


class TestWakePayloads:
    def test_a_monitor_payload_that_trips_a_block_is_withheld(self, bg_db, conversation, block_floor, scheduled):
        conversation_id, _ = conversation
        wake.wake_conversation(
            user_id="u1",
            conversation_id=conversation_id,
            source="monitor",
            ref_id="m1",
            title="Page changed",
            body="b",
            payload={"excerpt": "a raven appeared"},
            dedupe_key="monitor:m1:1",
        )
        [row] = _wakes(bg_db, conversation_id)
        assert row["payload"] == {"withheld": TOOL_RESULT_BLOCKED_NOTE}
        assert "raven" not in wake.render_events([row])

    def test_a_redacted_payload_keeps_its_shape(self, bg_db, conversation, redact_floor, scheduled):
        conversation_id, _ = conversation
        wake.wake_conversation(
            user_id="u1",
            conversation_id=conversation_id,
            source="trigger",
            ref_id="l1",
            title="Webhook received",
            body="b",
            payload={"body": {"token": SECRET, "status": "ok"}},
            dedupe_key="trigger:l1:1",
        )
        [row] = _wakes(bg_db, conversation_id)
        assert row["payload"]["body"]["status"] == "ok"
        assert SECRET not in json.dumps(row["payload"])

    def test_a_watch_wake_is_scanned_but_a_stored_result_is_not_rescanned(
        self, bg_db, conversation, block_floor, scheduled
    ):
        conversation_id, _ = conversation
        common = {"user_id": "u1", "conversation_id": conversation_id, "source": "job", "ref_id": "j1", "body": "b"}
        wake.wake_conversation(**common, title="output matched", payload={"line": "raven"}, dedupe_key="job:j1:w")
        wake.wake_conversation(
            **common, title="finished", payload={"result": "raven"}, dedupe_key="job:j1:final", guarded=True
        )
        watch_row, final_row = _wakes(bg_db, conversation_id)
        assert watch_row["payload"] == {"withheld": TOOL_RESULT_BLOCKED_NOTE}
        assert final_row["payload"] == {"result": "raven"}

    def test_the_conversations_agent_decides(self, bg_db, scheduled):
        agent_id = _agent(bg_db, _guardrails(_BLOCK_RAVEN))
        with bg_db.begin() as conn:
            conversation_id = str(ConversationsRepository(conn).create("u1", "chat", agent_id=agent_id)["id"])
        wake.wake_conversation(
            user_id="u1",
            conversation_id=conversation_id,
            source="approval",
            ref_id="l1",
            title="Approval received",
            body="b",
            payload={"decision": "approve", "comment": "raven"},
            dedupe_key="approval:l1",
        )
        assert _wakes(bg_db, conversation_id)[0]["payload"] == {"withheld": TOOL_RESULT_BLOCKED_NOTE}

    def test_a_clean_payload_is_queued_as_it_came(self, bg_db, conversation, block_floor, scheduled):
        conversation_id, _ = conversation
        wake.wake_conversation(
            user_id="u1",
            conversation_id=conversation_id,
            source="monitor",
            ref_id="m1",
            title="t",
            body="b",
            payload={"excerpt": "a crow"},
            dedupe_key="monitor:m1:3",
        )
        assert _wakes(bg_db, conversation_id)[0]["payload"] == {"excerpt": "a crow"}

    def test_no_active_guardrails_leave_the_payload_alone(self, bg_db, conversation, scheduled):
        conversation_id, _ = conversation
        wake.wake_conversation(
            user_id="u1",
            conversation_id=conversation_id,
            source="monitor",
            ref_id="m1",
            title="t",
            body="b",
            payload={"excerpt": "raven"},
            dedupe_key="monitor:m1:2",
        )
        assert _wakes(bg_db, conversation_id)[0]["payload"] == {"excerpt": "raven"}


class TestGuardHelpers:
    def test_scrubbed_text_that_is_no_longer_json_is_kept_as_data(self, monkeypatch):
        monkeypatch.setattr(guard, "conversation_agent", lambda cid: None)
        monkeypatch.setattr(guard, "engine_for", lambda **kw: object())
        monkeypatch.setattr(guard, "scan", lambda engine, value, **kw: "not json [REDACTED]")
        out = guard.guard_payload(user_id="u1", conversation_id="c", source="monitor", payload={"a": "b"})
        assert out == {"data": "not json [REDACTED]"}

    def test_scrubbed_json_that_is_not_an_object_is_kept_as_data(self, monkeypatch):
        monkeypatch.setattr(guard, "conversation_agent", lambda cid: None)
        monkeypatch.setattr(guard, "engine_for", lambda **kw: object())
        monkeypatch.setattr(guard, "scan", lambda engine, value, **kw: "[1]")
        out = guard.guard_payload(user_id="u1", conversation_id="c", source="monitor", payload={"a": "b"})
        assert out == {"data": "[1]"}

    def test_a_failing_lookup_withholds_the_payload(self, monkeypatch, caplog):
        # A failed lookup cannot tell whether the agent has controls at all, so the data is not queued raw.
        def broken(cid):
            raise RuntimeError("db down")

        monkeypatch.setattr(guard, "conversation_agent", broken)
        monkeypatch.setattr(guard.time, "sleep", lambda s: None)
        out = guard.guard_payload(user_id="u1", conversation_id="c", source="monitor", payload={"a": 1})
        assert out == {"withheld": TOOL_RESULT_BLOCKED_NOTE}
        assert "preparing the guardrail scan failed" in caplog.text

    def test_guardrails_switched_off_pass_the_payload_without_a_lookup(self, monkeypatch):
        reads = []

        def broken(cid):
            reads.append(cid)
            raise RuntimeError("db down")

        monkeypatch.setattr(guard.settings, "GUARDRAILS_ENABLED", False)
        monkeypatch.setattr(guard, "conversation_agent", broken)
        monkeypatch.setattr(guard.time, "sleep", lambda s: None)
        out = guard.guard_payload(user_id="u1", conversation_id="c", source="monitor", payload={"a": 1})
        assert out == {"a": 1}
        assert reads == []

    def test_a_failing_engine_build_withholds_the_payload(self, monkeypatch):
        def broken(**kw):
            raise RuntimeError("no config")

        monkeypatch.setattr(guard, "conversation_agent", lambda cid: "a1")
        monkeypatch.setattr(guard, "engine_for", broken)
        out = guard.guard_payload(user_id="u1", conversation_id="c", source="monitor", payload={"a": 1})
        assert out == {"withheld": TOOL_RESULT_BLOCKED_NOTE}

    def test_a_conversation_lookup_hiccup_is_read_again(self, monkeypatch):
        reads = []

        def flaky(cid):
            reads.append(cid)
            if len(reads) == 1:
                raise RuntimeError("db hiccup")
            return None

        monkeypatch.setattr(guard, "conversation_agent", flaky)
        monkeypatch.setattr(guard, "engine_for", lambda **kw: None)
        monkeypatch.setattr(guard.time, "sleep", lambda s: None)
        out = guard.guard_payload(user_id="u1", conversation_id="c", source="monitor", payload={"a": 1})
        assert out == {"a": 1}
        assert reads == ["c", "c"]

    def test_an_empty_payload_is_not_scanned(self):
        assert guard.guard_payload(user_id="u1", conversation_id="c", source="monitor", payload=None) is None

    def test_a_failing_engine_build_withholds_job_texts(self, monkeypatch, caplog):
        # A failed build cannot tell whether the agent has controls at all, so nothing is kept raw.
        def broken(**kw):
            raise RuntimeError("no config")

        monkeypatch.setattr(guard, "engine_for", broken)
        assert guard.guard_job_texts({"id": "j"}, "raven", None, "") == (TOOL_RESULT_BLOCKED_NOTE, None, "")
        assert "building the guardrail engine failed" in caplog.text

    def test_an_agent_row_hiccup_is_read_again(self, monkeypatch):
        reads = []

        def flaky(agent_id):
            reads.append(agent_id)
            if len(reads) == 1:
                raise RuntimeError("db hiccup")
            return {"config": {}}

        monkeypatch.setattr(guard, "_agent_row", flaky)
        monkeypatch.setattr(guard.time, "sleep", lambda s: None)
        assert guard.guard_job_texts({"id": "j", "agent_id": "a1"}, "raven", "the raven") == ("raven", "the raven")
        assert reads == ["a1", "a1"]

    def test_an_agent_row_that_stays_unreadable_withholds_job_texts(self, monkeypatch):
        reads = []

        def broken(agent_id):
            reads.append(agent_id)
            raise RuntimeError("db down")

        monkeypatch.setattr(guard, "_agent_row", broken)
        monkeypatch.setattr(guard.time, "sleep", lambda s: None)
        assert guard.guard_job_texts({"id": "j", "agent_id": "a1"}, "raven") == (TOOL_RESULT_BLOCKED_NOTE,)
        assert len(reads) == guard.READ_ATTEMPTS

    def test_guardrails_switched_off_build_no_engine(self, monkeypatch):
        monkeypatch.setattr(guard.settings, "GUARDRAILS_ENABLED", False)
        monkeypatch.setattr(guard, "_agent_row", lambda agent_id: pytest.fail("read the agent"))
        assert guard.engine_for(user_id="u1", agent_id="a1") is None

    def test_no_engine_lets_job_texts_through(self, monkeypatch):
        monkeypatch.setattr(guard, "engine_for", lambda **kw: None)
        assert guard.guard_job_texts({"id": "j"}, "raven", "the raven") == ("raven", "the raven")

    def test_an_agent_with_no_controls_builds_no_engine_without_raising(self):
        assert guard.engine_for(user_id="u1", agent_id=None, tool_name="graph_search",
                                action_name="search_entities") is None

    def test_nothing_to_scan_builds_no_engine(self, monkeypatch):
        monkeypatch.setattr(guard, "engine_for", lambda **kw: pytest.fail("built an engine"))
        assert guard.guard_job_texts({"id": "j"}, None, "") == (None, "")

    def test_a_failing_audit_write_keeps_the_verdict(self, monkeypatch):
        class _Recorder:
            def flush(self, message_id=None):
                raise RuntimeError("db down")

        class _Decision:
            blocked = True
            redacted = False

        class _Engine:
            context = type("C", (), {})()
            recorder = _Recorder()

            def evaluate(self, value, stage):
                return _Decision()

        assert guard.scan(_Engine(), "raven", tool_name="t", action_name="a") == TOOL_RESULT_BLOCKED_NOTE

    def test_ids_are_looked_up_only_when_given(self):
        assert guard.conversation_agent(None) is None
        assert guard._agent_row(None) is None

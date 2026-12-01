"""Who approved or denied a tool call, and when: journaled on the call and written to the audit trail."""

from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from sqlalchemy import text

from docsgpt.agents.tool_decisions import (
    TOOL_CALL_APPROVED_EVENT,
    TOOL_CALL_DENIED_EVENT,
    ToolDecider,
    record_tool_decision,
)
from docsgpt.audit_events import category_for
from docsgpt.storage.db.repositories.auth_events import SYSTEM_ACTOR_API_KEY
from docsgpt.storage.db.repositories.tool_call_attempts import (
    DECIDED_BY_API_KEY,
    DECIDED_BY_USER,
    ToolCallAttemptsRepository,
)

AT = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
AGENT = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
CONV = "cccccccc-cccc-cccc-cccc-cccccccccccc"


def _pending(call_id="c1", pause_type="awaiting_approval"):
    return {
        "call_id": call_id,
        "name": "create_issue_0",
        "llm_name": "create_issue",
        "tool_name": "github",
        "tool_id": "0",
        "action_name": "create_issue",
        "arguments": {"title": "Bug"},
        "pause_type": pause_type,
    }


def _executor(decider):
    return SimpleNamespace(
        tool_decider=decider,
        message_id=None,
        user="owner",
        agent_id=AGENT,
        conversation_id=CONV,
        workspace_team_id=None,
    )


def _attempt(conn, call_id):
    row = conn.execute(
        text(
            "SELECT status, error, decision, decided_by, decided_by_kind, decided_at "
            "FROM tool_call_attempts WHERE call_id = :id"
        ),
        {"id": call_id},
    ).fetchone()
    return dict(row._mapping) if row is not None else None


def _audit(conn, event):
    rows = conn.execute(
        text("SELECT user_id, actor_id, target_id, metadata FROM auth_events WHERE event = :e"),
        {"e": event},
    ).fetchall()
    return [dict(r._mapping) for r in rows]


@pytest.fixture()
def db(pg_conn):
    with patch("docsgpt.agents.tool_decisions.db_session", lambda: nullcontext(pg_conn)):
        yield pg_conn


@pytest.mark.unit
class TestToolDecider:
    def test_a_person_is_named(self):
        decider = ToolDecider.for_resume(by_api_key=False, user_id="alice", at=AT)
        assert (decider.kind, decider.user_id, decider.at, decider.actor) == (DECIDED_BY_USER, "alice", AT, "alice")

    def test_an_api_key_is_nobody_not_the_agent_owner(self):
        decider = ToolDecider.for_resume(by_api_key=True, user_id="owner", at=AT)
        assert (decider.kind, decider.user_id, decider.actor) == (DECIDED_BY_API_KEY, None, SYSTEM_ACTOR_API_KEY)

    def test_a_token_is_kept_for_a_person_only(self):
        assert ToolDecider.for_resume(by_api_key=False, user_id="alice", token_id="tok-1").token_id == "tok-1"
        assert ToolDecider.for_resume(by_api_key=False, user_id="alice").token_id is None
        assert ToolDecider.for_resume(by_api_key=True, user_id="owner", token_id="tok-1").token_id is None

    def test_the_time_defaults_to_now(self):
        before = datetime.now(timezone.utc)
        decider = ToolDecider.for_resume(by_api_key=False, user_id="alice")
        assert before <= decider.at <= datetime.now(timezone.utc)

    def test_the_audit_events_have_a_category(self):
        assert category_for(TOOL_CALL_APPROVED_EVENT) == "safety"
        assert category_for(TOOL_CALL_DENIED_EVENT) == "safety"


class TestRecordToolDecision:
    def test_an_approval_is_stamped_on_the_call_and_audited(self, db):
        ToolCallAttemptsRepository(db).record_proposed("c1", "github", "create_issue", {}, user_id="owner")
        decider = ToolDecider.for_resume(by_api_key=False, user_id="alice", at=AT)

        record_tool_decision(_executor(decider), _pending(), "approved")

        assert _attempt(db, "c1") == {
            "status": "proposed",
            "error": None,
            "decision": "approved",
            "decided_by": "alice",
            "decided_by_kind": "user",
            "decided_at": AT,
        }
        [event] = _audit(db, TOOL_CALL_APPROVED_EVENT)
        assert event["actor_id"] == "alice" and event["target_id"] is None
        assert event["metadata"] == {
            "call_id": "c1",
            "tool_name": "github",
            "action_name": "create_issue",
            "agent_id": AGENT,
            "conversation_id": CONV,
            "decided_by_kind": "user",
        }

    def test_a_decision_sent_with_a_personal_access_token_says_so_in_the_audit(self, db):
        # The journal row's ``decided_by_kind`` can only be user or api_key (its CHECK), so the
        # token is recorded on the audit event: the person's decision, made through that token.
        ToolCallAttemptsRepository(db).record_proposed("c3", "github", "create_issue", {}, user_id="owner")
        decider = ToolDecider.for_resume(by_api_key=False, user_id="alice", at=AT, token_id="tok-1")

        record_tool_decision(_executor(decider), _pending("c3"), "approved")

        assert _attempt(db, "c3")["decided_by_kind"] == "user"
        [event] = _audit(db, TOOL_CALL_APPROVED_EVENT)
        assert event["actor_id"] == "alice"
        assert event["metadata"]["via"] == "personal_access_token"
        assert event["metadata"]["token_id"] == "tok-1"

    def test_a_denial_by_api_key_is_journaled_and_audited_as_the_key(self, db):
        decider = ToolDecider.for_resume(by_api_key=True, user_id="owner", at=AT)

        record_tool_decision(_executor(decider), _pending("c2"), "denied", error="Tool execution denied by user.")

        assert _attempt(db, "c2") == {
            "status": "failed",
            "error": "Tool execution denied by user.",
            "decision": "denied",
            "decided_by": None,
            "decided_by_kind": "api_key",
            "decided_at": AT,
        }
        [event] = _audit(db, TOOL_CALL_DENIED_EVENT)
        assert event["actor_id"] == SYSTEM_ACTOR_API_KEY
        assert event["metadata"]["decided_by_kind"] == "api_key"

    def test_the_journal_key_is_scoped_by_the_turn(self, db):
        mid = "dddddddd-dddd-dddd-dddd-dddddddddddd"
        executor = _executor(ToolDecider.for_resume(by_api_key=False, user_id="alice", at=AT))
        executor.message_id = mid
        # The message is not written in this throwaway database: the row may not reference it yet.
        with patch("docsgpt.agents.tool_decisions._parent_column", return_value=None):
            record_tool_decision(executor, _pending("c3"), "denied", error="no")

        assert _attempt(db, f"{mid}:c3")["decision"] == "denied"
        assert _attempt(db, "c3") is None

    def test_a_resumed_run_with_no_message_is_scoped_by_its_pause(self, db):
        # A provider that reuses call ids: an older run journaled "c8" raw and nobody decided it.
        scope = "ffffffff-ffff-ffff-ffff-ffffffffffff"
        repo = ToolCallAttemptsRepository(db)
        repo.record_proposed("c8", "github", "create_issue", {}, user_id="owner")
        repo.record_proposed(f"{scope}:c8", "github", "create_issue", {}, user_id="owner")
        executor = _executor(ToolDecider.for_resume(by_api_key=False, user_id="alice", at=AT))
        executor.journal_scope = scope

        record_tool_decision(executor, _pending("c8"), "approved")

        assert _attempt(db, f"{scope}:c8")["decided_by"] == "alice"
        assert _attempt(db, "c8")["decision"] is None

    def test_a_resumed_runs_denial_is_journaled_beside_an_older_call_with_its_id(self, db):
        scope = "ffffffff-ffff-ffff-ffff-ffffffffffff"
        ToolCallAttemptsRepository(db).record_proposed("c9", "github", "create_issue", {}, user_id="owner")
        executor = _executor(ToolDecider.for_resume(by_api_key=False, user_id="alice", at=AT))
        executor.journal_scope = scope

        record_tool_decision(executor, _pending("c9"), "denied", error="no")

        assert _attempt(db, f"{scope}:c9")["decision"] == "denied"
        assert _attempt(db, "c9")["decision"] is None

    def test_the_audit_event_survives_a_journal_write_that_fails(self, db):
        executor = _executor(ToolDecider.for_resume(by_api_key=False, user_id="alice", at=AT))
        # A message that is not there: the row's reference to it is refused.
        executor.message_id = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"

        record_tool_decision(executor, _pending("c7"), "denied", error="no")

        assert _attempt(db, f"{executor.message_id}:c7") is None
        assert [e["metadata"]["call_id"] for e in _audit(db, TOOL_CALL_DENIED_EVENT)] == ["c7"]

    @pytest.mark.parametrize("pause_type",["requires_client_execution", "awaiting_answer", None])
    def test_only_a_call_waiting_for_approval_is_a_decision(self, db, pause_type):
        decider = ToolDecider.for_resume(by_api_key=False, user_id="alice", at=AT)

        record_tool_decision(_executor(decider), _pending("c4", pause_type), "denied", error="no")

        assert _attempt(db, "c4") is None
        assert _audit(db, TOOL_CALL_DENIED_EVENT) == []

    def test_nothing_is_recorded_when_nobody_is_known_to_have_decided(self, db):
        record_tool_decision(_executor(None), _pending("c5"), "denied", error="no")
        record_tool_decision(Mock(), _pending("c6"), "denied", error="no")

        assert _attempt(db, "c5") is None and _attempt(db, "c6") is None

    def test_a_failing_write_never_fails_the_turn(self):
        decider = ToolDecider.for_resume(by_api_key=False, user_id="alice", at=AT)
        with patch("docsgpt.agents.tool_decisions.db_session", side_effect=RuntimeError("db down")):
            record_tool_decision(_executor(decider), _pending(), "approved")


def _agent():
    """A classic agent whose executor runs nothing, as in ``test_continuation_tool_errors``."""
    from docsgpt.agents.classic_agent import ClassicAgent

    llm = Mock()
    llm._supports_tools = True
    llm._supports_structured_output = Mock(return_value=False)
    llm.__class__.__name__ = "MockLLM"
    llm.gen_stream = Mock(side_effect=lambda *_a, **_k: iter(["Answer"]))
    llm.gen = Mock(side_effect=lambda *_a, **_k: iter(["Answer"]))
    handler = Mock()
    handler.process_message_flow = Mock(return_value=iter([]))
    handler.create_tool_message = Mock(
        side_effect=lambda call, content: {"role": "tool", "tool_call_id": call.id, "content": content}
    )
    executor = Mock()
    executor.tool_calls = []
    executor.prepare_tools_for_llm = Mock(return_value=[])
    executor.get_truncated_tool_calls = Mock(return_value=[])

    def _execute(_tools, _call, _llm_class):
        yield {"type": "tool_call", "data": {"status": "completed"}}
        return "ok", _call.id

    executor.execute = Mock(side_effect=_execute)
    return ClassicAgent(
        endpoint="stream",
        llm_name="openai",
        model_id="gpt-4",
        api_key="test",
        agent_id=AGENT,
        decoded_token={"sub": "owner"},
        llm=llm,
        llm_handler=handler,
        tool_executor=executor,
    )


@pytest.mark.unit
class TestContinuationRecordsDecisions:
    def test_each_decided_call_is_recorded_after_it_is_applied(self):
        agent = _agent()
        pending = [_pending("c1"), _pending("c2"), _pending("c3")]
        actions = [
            {"call_id": "c1", "decision": "approved"},
            {"call_id": "c2", "decision": "denied", "comment": "not now"},
            # c3 is left unanswered: the resume denies it.
        ]
        with patch("docsgpt.agents.base.record_tool_decision") as recorded:
            list(agent.gen_continuation([{"role": "system", "content": "s"}], {"0": {"name": "github"}}, pending,
                                        actions))

        assert [(c.args[0], c.args[1]["call_id"], c.args[2], c.kwargs) for c in recorded.call_args_list] == [
            (agent.tool_executor, "c1", "approved", {}),
            (agent.tool_executor, "c2", "denied", {"error": "Tool execution denied by user. Reason: not now"}),
            (
                agent.tool_executor,
                "c3",
                "denied",
                {"error": "Tool execution denied by user. Reason: No response provided"},
            ),
        ]
        agent.tool_executor.execute.assert_called_once()

    def test_an_approval_is_recorded_even_when_its_tool_fails(self):
        agent = _agent()

        def _fail(_tools, _call, _llm_class):
            raise RuntimeError("boom")
            yield  # pragma: no cover

        agent.tool_executor.execute = Mock(side_effect=_fail)
        with patch("docsgpt.agents.base.record_tool_decision") as recorded:
            list(agent.gen_continuation([{"role": "system", "content": "s"}], {"0": {"name": "github"}},
                                        [_pending("c1")], [{"call_id": "c1", "decision": "approved"}]))

        assert [c.args[2] for c in recorded.call_args_list] == ["approved"]


@pytest.mark.unit
class TestApprovedButNotRun:
    def test_the_approval_is_stamped_on_the_refused_row_and_audited_with_why(self, db):
        from docsgpt.agents.tool_executor import journal_refused_call

        decider = ToolDecider.for_resume(by_api_key=False, user_id="alice", at=AT)
        executor = _executor(decider)
        pending = _pending("c8")
        reason = "This tool was switched off before the call was approved."
        with patch("docsgpt.agents.tool_executor.db_session", lambda: nullcontext(db)):
            journal_refused_call(executor, pending, f"denied: {reason}")
        record_tool_decision(executor, pending, "approved", not_run=reason)

        row = _attempt(db, "c8")
        assert (row["status"], row["decision"], row["decided_by"]) == ("failed", "approved", "alice")
        assert row["error"] == f"denied: {reason}"
        [event] = _audit(db, TOOL_CALL_APPROVED_EVENT)
        assert event["metadata"]["not_run"] == reason


class TestDecidersPerCall:
    """The calls of one paused turn decided by different people, one tool request each."""

    def test_each_call_is_recorded_as_decided_by_its_own_person(self, db):
        executor = _executor(ToolDecider.for_resume(by_api_key=False, user_id="fallback", at=AT))
        executor.tool_deciders = {"c2": ToolDecider.for_resume(by_api_key=False, user_id="dana", at=AT)}
        record_tool_decision(executor, _pending("c1"), "denied", error="no")
        record_tool_decision(executor, _pending("c2"), "denied", error="no")
        assert _attempt(db, "c1")["decided_by"] == "fallback"
        assert _attempt(db, "c2")["decided_by"] == "dana"

    def test_a_call_nobody_decided_records_nothing(self, db):
        executor = _executor(None)
        executor.tool_deciders = {"c2": ToolDecider.for_resume(by_api_key=False, user_id="dana", at=AT)}
        record_tool_decision(executor, _pending("c1"), "denied", error="Not run: nobody approved it in time.")
        assert _attempt(db, "c1") is None

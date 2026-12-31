"""A run with nobody in the chat stops at a gated tool call, asks in Activity, and goes on with the answer.

``pause_for_approval`` saves the paused turn and makes the ``tool`` request;
the answer side settles it and ``resume_tool_run`` applies the decision and
carries the run on through ``run_agent_headless`` (faked here: what it is
handed is the contract). Real repositories on ``pg_conn``.
"""

from __future__ import annotations

import importlib
import json
import uuid
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import Connection, text

from docsgpt.person_requests import resume, service, tool_pause, tool_resume
from docsgpt.storage.db.repositories.agent_run_pauses import AgentRunPausesRepository
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.person_requests import PersonRequestsRepository
from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
from docsgpt.storage.db.repositories.teams import TeamsRepository
from docsgpt.workspaces.principal import principal_id

OWNER, ADMIN, SETTER = "t-owner", "t-admin", "t-setter"
_DB_READONLY = "docsgpt.storage.db.session.db_readonly"
_LIST_EXPOSED = "docsgpt.storage.db.repositories.trigger_links.TriggerLinksRepository.list_exposed"

_ROUTED = (
    "docsgpt.person_requests.tool_pause.db_session",
    "docsgpt.person_requests.tool_resume.db_session",
    "docsgpt.person_requests.tool_resume.db_readonly",
    "docsgpt.person_requests.service.db_session",
    "docsgpt.person_requests.service.db_readonly",
    "docsgpt.person_requests.notices.db_readonly",
    "docsgpt.person_requests.chat.db_readonly",
    "docsgpt.person_requests.resume.db_readonly",
    "docsgpt.person_requests.resume.db_session",
    "docsgpt.agents.workflow_agent.db_readonly",
)


@contextmanager
def routed(conn, *, resume_now: bool = True):
    """Every transaction on ``conn``; events and notices recorded; a settled request resumes in-process."""
    sent: dict = {"events": [], "notes": [], "enqueued": []}

    @contextmanager
    def _conn():
        yield conn

    def _resume_now(request_id):
        sent["enqueued"].append(request_id)
        if resume_now:
            sent.setdefault("results", []).append(tool_resume.resume_tool_run(request_id))

    with ExitStack() as stack:
        for target in _ROUTED:
            stack.enter_context(patch(target, _conn))
        stack.enter_context(
            patch("docsgpt.person_requests.notices.publish_user_event", lambda *a, **k: sent["events"].append(a))
        )
        stack.enter_context(patch("docsgpt.person_requests.notices.notify_user", lambda **k: sent["notes"].append(k)))
        stack.enter_context(
            patch("docsgpt.api.user.tasks.resume_tool_request.apply_async", lambda args, **kw: _resume_now(*args))
        )
        yield sent


class FakeHeadless:
    """Stands in for ``run_agent_headless``: records what the resume hands it and returns an outcome."""

    def __init__(self, outcome=None):
        self.calls: list = []
        self.outcome = outcome or {"answer": "Sent the digest.", "tool_calls": [], "sources": [], "thought": "",
                                   "error": None, "error_type": None, "waiting": None}

    def __call__(self, agent_config, query, **kw):
        self.calls.append({"agent_config": agent_config, "query": query, **kw})
        return dict(self.outcome)


@pytest.fixture
def headless():
    fake = FakeHeadless()
    with patch("docsgpt.agents.headless_runner.run_agent_headless", fake):
        yield fake


def _team(conn) -> str:
    team = TeamsRepository(conn).create("Procurement", f"proc-{uuid.uuid4().hex[:6]}", OWNER)
    tid = str(team["id"])
    members = TeamMembersRepository(conn)
    members.add_member(tid, OWNER, role="team_admin")
    members.add_member(tid, ADMIN, role="team_admin")
    members.add_member(tid, SETTER, role="team_editor")
    return tid


def _agent(conn, owner: str, ask=None) -> dict:
    setting = {"mode": "ask", "ask": ask or {"mode": "starter"}, "wait": "1d"}
    return AgentsRepository(conn).create(
        owner, "Vendor Due Diligence", "published", agent_type="classic",
        config={"unattended_approvals": setting},
    )


def _call(call_id="call-1", action="send_message", **extra) -> dict:
    return {
        "call_id": call_id,
        "name": f"{action}_t1",
        "llm_name": f"{action}_t1",
        "tool_name": "gmail",
        "tool_id": "t1",
        "action_name": action,
        "arguments": {"to": "procurement@meridianfreight.com", "body": "Digest"},
        "pause_type": "awaiting_approval",
        **extra,
    }


def _paused_agent():
    llm = SimpleNamespace(export_responses_state=lambda: {"chain_key": "k", "items": []})
    return SimpleNamespace(llm=llm, retrieved_docs=[{"title": "Filing", "text": "x", "source": "s"}])


def _continuation(*calls) -> dict:
    return {
        "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "Check filings"}],
        "pending_tool_calls": list(calls or [_call()]),
        "tools_dict": {"t1": {"id": "t1", "name": "gmail", "display_name": "Gmail", "actions": []}},
        "reasoning_content": "",
    }


def _fixed(agent: dict, *, trigger="schedule", payer=SETTER, request_id=None) -> dict:
    from docsgpt.guardrails.config import unattended_approvals_of

    return tool_pause.run_context(
        agent, trigger=trigger, endpoint=trigger, setting=unattended_approvals_of(agent["config"]),
        payer=payer, run_kind="schedule" if trigger == "schedule" else "published",
        team_id=agent.get("team_id"), query="Check this week's vendor filings", model_id="gpt-4o-mini",
        request_id=request_id, run_scope_id="agent-run-paused",
    )


def _pause(conn, agent, *calls, **fixed):
    with routed(conn):
        view = tool_pause.pause_for_approval(_fixed(agent, **fixed), agent=_paused_agent(),
                                             continuation=_continuation(*calls))
    return view


@contextmanager
def _spied(*names):
    """Record, in order, the calls to these ``PersonRequestsRepository`` methods; each still runs."""
    order: list = []

    def _spy(name):
        original = getattr(PersonRequestsRepository, name)

        def _wrapper(self, *args, **kwargs):
            order.append(name)
            return original(self, *args, **kwargs)

        return patch.object(PersonRequestsRepository, name, _wrapper)

    with ExitStack() as stack:
        for name in names:
            stack.enter_context(_spy(name))
        yield order


def _open_tool_requests(conn) -> list:
    rows = conn.execute(text("SELECT * FROM person_requests WHERE kind = 'tool' AND status = 'open'")).fetchall()
    return [dict(r._mapping) for r in rows]


def _pauses(conn) -> list:
    return [dict(r._mapping) for r in conn.execute(text("SELECT * FROM agent_run_pauses")).fetchall()]


class TestTheDetails:
    def test_long_values_are_cut_visibly(self):
        # The approver must see that something was left out: approving runs the full saved arguments.
        call = {"call_id": "c1", "arguments": {"ids": list(range(150)), "body": "x" * 2500, "few": [1, 2]}}

        shown = tool_pause.request_details(call, tool="GitHub", action="create_issue", pause_id="p", owner="")

        args = shown["arguments"]
        assert args["ids"] == [*range(100), "… +50"]
        assert args["body"] == "x" * 2000 + "…"
        assert args["few"] == [1, 2]


    def test_the_arguments_are_withheld_when_the_owners_shown_secrets_cannot_be_read(self):
        # A failed lookup is not "nothing shown": a raw secret in the call must not reach the request.
        secret = "whsec_" + "r" * 32
        call = {"call_id": "c1", "arguments": {"token": secret, "title": "Bug"}}

        with patch(_DB_READONLY, lambda: nullcontext(None)), patch(_LIST_EXPOSED, side_effect=RuntimeError("db down")):
            shown = tool_pause.request_details(call, tool="GitHub", action="create_issue", pause_id="p", owner="alice")

        assert secret not in json.dumps(shown)
        assert shown["arguments"] == {} and shown["arguments_withheld"] is True
        assert shown["tool"] == "GitHub" and shown["action"] == "create_issue" and shown["call_id"] == "c1"

    def test_arguments_read_with_the_lookup_working_are_not_marked_withheld(self):
        # The control for the case above: the same owner's lookup ran and found nothing shown.
        call = {"call_id": "c1", "arguments": {"title": "Bug"}}

        with patch(_DB_READONLY, lambda: nullcontext(None)), patch(_LIST_EXPOSED, return_value=[]) as listed:
            shown = tool_pause.request_details(call, tool="GitHub", action="create_issue", pause_id="p", owner="alice")

        listed.assert_called_once_with("alice")
        assert shown["arguments"] == {"title": "Bug"} and "arguments_withheld" not in shown


class TestTheCap:
    def test_a_run_that_finds_the_cap_full_when_asking_asks_nobody(self, pg_conn):
        # Runs that all read "not full" at their call still stop at the cap: the count is
        # read again under a lock in the transaction that makes the request.
        from docsgpt.agents.unattended_approvals import OPEN_TOOL_REQUESTS_CAP

        agent = _agent(pg_conn, principal_id(_team(pg_conn)))
        for i in range(OPEN_TOOL_REQUESTS_CAP):
            assert _pause(pg_conn, agent, _call(call_id=f"call-{i}")) is not None

        assert _pause(pg_conn, agent, _call(call_id="one-too-many")) is None

        assert len(_open_tool_requests(pg_conn)) == OPEN_TOOL_REQUESTS_CAP
        assert len(_pauses(pg_conn)) == OPEN_TOOL_REQUESTS_CAP

    def test_the_count_and_the_insert_share_a_lock_on_the_agent(self, pg_conn):
        agent = _agent(pg_conn, principal_id(_team(pg_conn)))
        with _spied("lock_tool_requests_of", "count_open_tool_for_agent", "create") as order:
            _pause(pg_conn, agent)

        assert order == ["lock_tool_requests_of", "count_open_tool_for_agent", "create"]

        # The agent's own lock; the owner's items lock (held against a workspace move) is another.
        held = pg_conn.execute(
            text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid() "
                 "AND objid::bigint = (hashtext(:key)::bigint & 4294967295)"),
            {"key": f"person_requests:tool:{str(agent['id']).lower()}"},
        ).scalar()
        assert held == 1


    def test_a_settled_request_keeps_its_place_for_the_next_call_of_its_turn(self, pg_conn, headless):
        # Between the answer and the resume asking about the next call, no other run takes the place.
        agent = _agent(pg_conn, principal_id(_team(pg_conn)))
        with patch("docsgpt.agents.unattended_approvals.OPEN_TOOL_REQUESTS_CAP", 2):
            _pause(pg_conn, agent, _call("a-1"), _call("a-2", action="delete_message"))
            _pause(pg_conn, agent, _call("b-1"))
            first = next(r for r in _open_tool_requests(pg_conn) if r["details"]["call_id"] == "a-1")
            with routed(pg_conn, resume_now=False):
                assert service.answer_request(str(first["id"]), SETTER, answer="approve").error is None

            assert _pause(pg_conn, agent, _call("c-1")) is None

            with routed(pg_conn):
                result = tool_resume.resume_tool_run(str(first["id"]))

        waiting = {r["details"]["call_id"]: str(r["id"]) for r in _open_tool_requests(pg_conn)}
        assert sorted(waiting) == ["a-2", "b-1"]
        assert result == {"resumed": False, "waiting": waiting["a-2"]}

    def test_the_next_call_is_asked_about_at_a_full_cap_its_own_request_took(self, pg_conn, headless):
        agent = _agent(pg_conn, principal_id(_team(pg_conn)))
        with patch("docsgpt.agents.unattended_approvals.OPEN_TOOL_REQUESTS_CAP", 1):
            _pause(pg_conn, agent, _call("a-1"), _call("a-2", action="delete_message"))
            [first] = _open_tool_requests(pg_conn)
            with _spied("lock_tool_requests_of", "count_open_tool_for_agent", "create") as order:
                _answer(pg_conn, first["id"], SETTER)

        [second] = _open_tool_requests(pg_conn)
        assert second["details"]["call_id"] == "a-2"
        # The next call's request is counted under the agent's lock, as a new run's is.
        assert order == ["lock_tool_requests_of", "count_open_tool_for_agent", "create"]
        assert str(_pauses(pg_conn)[0]["request_id"]) == str(second["id"])

    def test_a_turn_with_no_more_calls_to_ask_about_holds_no_place(self, pg_conn):
        agent = _agent(pg_conn, principal_id(_team(pg_conn)))
        with patch("docsgpt.agents.unattended_approvals.OPEN_TOOL_REQUESTS_CAP", 1):
            _pause(pg_conn, agent, _call("a-1"))
            [first] = _open_tool_requests(pg_conn)
            with routed(pg_conn, resume_now=False):
                assert service.answer_request(str(first["id"]), SETTER, answer="approve").error is None

            assert _pause(pg_conn, agent, _call("b-1")) is not None

    def test_a_next_call_refused_at_the_cap_is_denied_and_the_run_goes_on(self, pg_conn, headless):
        from docsgpt.agents.unattended_approvals import TOO_MANY_WAITING

        agent = _agent(pg_conn, principal_id(_team(pg_conn)))
        _pause(pg_conn, agent, _call("a-1"), _call("a-2", action="delete_message"))
        [first] = _open_tool_requests(pg_conn)
        with patch.object(PersonRequestsRepository, "count_open_tool_for_agent", lambda self, a, limit: limit):
            sent = _answer(pg_conn, first["id"], SETTER)

        assert sent["results"] == [{"resumed": True, "status": "completed"}]
        assert _open_tool_requests(pg_conn) == []
        resumed = headless.calls[0]["tool_resume"]
        assert resumed["actions"] == [
            {"call_id": "a-1", "decision": "approved"}, {"call_id": "a-2", "decision": "denied"},
        ]
        assert resumed["denials"] == {"a-2": TOO_MANY_WAITING}


class TestThePause:
    def test_a_team_schedule_asks_whoever_set_it_with_the_call_in_details(self, pg_conn):
        agent = _agent(pg_conn, principal_id(_team(pg_conn)))
        view = _pause(pg_conn, agent)

        [request] = _open_tool_requests(pg_conn)
        assert view == {"id": str(request["id"]), "status": "open", "title": "Approve Gmail · send_message",
                        "deadline": view["deadline"]}
        assert request["title"] == "Approve Gmail · send_message"
        assert "Vendor Due Diligence wants to run send_message on Gmail in a scheduled run" in request["message"]
        assert request["answers"] == [{"label": "Approve", "sourceHandle": "approve"},
                                      {"label": "Deny", "sourceHandle": "deny"}]
        assert request["asked_user_ids"] == [SETTER] and request["starter_id"] == SETTER
        assert request["trigger"] == "schedule" and str(request["agent_id"]) == str(agent["id"])
        [pause] = _pauses(pg_conn)
        details = request["details"]
        assert details["tool"] == "Gmail" and details["action"] == "send_message"
        assert details["arguments"] == {"to": "procurement@meridianfreight.com", "body": "Digest"}
        assert details["call_id"] == "call-1" and details["pause_id"] == str(pause["id"])
        assert str(pause["request_id"]) == str(request["id"]) and pause["status"] == "waiting"
        waited = request["deadline"] - request["created_at"]
        assert timedelta(hours=23, minutes=59) < waited < timedelta(days=1, minutes=1)
        state = pause["state"]
        assert state["messages"][1]["content"] == "Check filings"
        assert state["responses_state"] == {"chain_key": "k", "items": []}
        assert state["payer"] == SETTER and state["trigger"] == "schedule"

    def test_a_webhook_run_asks_the_teams_admins(self, pg_conn):
        agent = _agent(pg_conn, principal_id(_team(pg_conn)))
        _pause(pg_conn, agent, trigger="webhook", payer=OWNER)
        [request] = _open_tool_requests(pg_conn)
        assert request["asked_user_ids"] == sorted([OWNER, ADMIN]) and request["starter_id"] is None

    def test_personal_asks_the_owner_even_on_someone_elses_schedule(self, pg_conn):
        agent = _agent(pg_conn, OWNER)
        _pause(pg_conn, agent, payer="someone-else")
        [request] = _open_tool_requests(pg_conn)
        assert request["asked_user_ids"] == [OWNER] and request["starter_id"] is None

    def test_what_the_card_masks_stays_masked(self, pg_conn):
        agent = _agent(pg_conn, OWNER)
        _pause(pg_conn, agent, _call(sent_arguments={"to": "a@b.c", "api_key": "••••"}, connector_name="Gmail",
                                     connector_key="gmail", access="write"))
        [request] = _open_tool_requests(pg_conn)
        assert request["details"]["arguments"] == {"to": "a@b.c", "api_key": "••••"}
        assert request["details"]["connector_key"] == "gmail" and request["details"]["access"] == "write"

    def test_a_request_that_cannot_be_made_saves_nothing(self, pg_conn):
        agent = _agent(pg_conn, OWNER)
        with patch("docsgpt.person_requests.service.create_request", side_effect=RuntimeError("down")):
            assert _pause(pg_conn, agent) is None
        assert _pauses(pg_conn) == [] and _open_tool_requests(pg_conn) == []

    def test_a_run_whose_agent_moved_meanwhile_saves_nothing_and_asks_nobody(self, pg_conn):
        team_id = _team(pg_conn)
        agent = _agent(pg_conn, OWNER)
        # The move commits after the run started: the run still holds the old owner.
        pg_conn.execute(text("UPDATE agents SET user_id = :p WHERE id = CAST(:id AS uuid)"),
                        {"p": principal_id(team_id), "id": str(agent["id"])})
        with pytest.raises(service.RequestOwnerMoved):
            _pause(pg_conn, agent)
        assert _pauses(pg_conn) == [] and _open_tool_requests(pg_conn) == []

    def test_a_pause_that_is_not_an_approval_is_not_saved(self, pg_conn):
        agent = _agent(pg_conn, OWNER)
        assert _pause(pg_conn, agent, _call(pause_type="requires_client_execution")) is None
        assert _pauses(pg_conn) == []


def _answer(conn, request_id, user, answer="approve", comment=None):
    with routed(conn) as sent:
        outcome = service.answer_request(str(request_id), user, answer=answer, comment=comment)
    assert outcome.error is None, outcome
    return sent


class TestTheAnswer:
    def test_approve_runs_the_call_as_decided_by_who_answered(self, pg_conn, headless):
        agent = _agent(pg_conn, principal_id(_team(pg_conn)))
        _pause(pg_conn, agent)
        [request] = _open_tool_requests(pg_conn)

        sent = _answer(pg_conn, request["id"], SETTER)

        assert sent["results"] == [{"resumed": True, "status": "completed"}]
        [call] = headless.calls
        resumed = call["tool_resume"]
        assert resumed["actions"] == [{"call_id": "call-1", "decision": "approved"}]
        assert resumed["deciders"]["call-1"].user_id == SETTER and resumed["denials"] == {}
        assert resumed["state"]["messages"][1]["content"] == "Check filings"
        assert call["endpoint"] == "schedule" and call["payer"] == SETTER and call["run_kind"] == "schedule"
        assert call["query"] == "Check this week's vendor filings" and call["model_id_override"] == "gpt-4o-mini"
        # The rest runs in the sandbox the run used before it paused.
        assert call["run_scope_id"] == "agent-run-paused"
        assert str(call["agent_config"]["id"]) == str(agent["id"])
        assert _pauses(pg_conn) == []

    def test_deny_denies_it_with_the_comment(self, pg_conn, headless):
        agent = _agent(pg_conn, principal_id(_team(pg_conn)))
        _pause(pg_conn, agent)
        [request] = _open_tool_requests(pg_conn)
        _answer(pg_conn, request["id"], SETTER, answer="deny", comment="Wrong vendor list")
        resumed = headless.calls[0]["tool_resume"]
        assert resumed["actions"] == [{"call_id": "call-1", "decision": "denied", "comment": "Wrong vendor list"}]
        assert resumed["deciders"]["call-1"].user_id == SETTER

    @pytest.mark.parametrize("ending", ["expired", "cancelled"])
    def test_no_answer_in_time_or_a_cancel_denies_it_and_the_run_goes_on(self, pg_conn, headless, ending):
        agent = _agent(pg_conn, principal_id(_team(pg_conn)))
        _pause(pg_conn, agent)
        [request] = _open_tool_requests(pg_conn)
        with routed(pg_conn):
            if ending == "expired":
                service.expire_overdue_requests(now=datetime.now(timezone.utc) + timedelta(days=2))
            else:
                assert service.cancel_request(str(request["id"]), SETTER).error is None
        resumed = headless.calls[0]["tool_resume"]
        assert resumed["actions"] == [{"call_id": "call-1", "decision": "denied"}]
        assert resumed["deciders"] == {}
        expected = tool_resume.NOT_ANSWERED if ending == "expired" else tool_resume.CANCELLED
        assert resumed["denials"] == {"call-1": expected}

    def test_two_gated_calls_of_one_turn_are_asked_one_after_the_other(self, pg_conn, headless):
        agent = _agent(pg_conn, principal_id(_team(pg_conn)))
        _pause(pg_conn, agent, _call("call-1"), _call("call-2", action="delete_message"))
        [first] = _open_tool_requests(pg_conn)
        assert first["details"]["call_id"] == "call-1"

        sent = _answer(pg_conn, first["id"], SETTER)
        assert headless.calls == []
        [second] = _open_tool_requests(pg_conn)
        assert second["details"]["call_id"] == "call-2" and second["title"] == "Approve Gmail · delete_message"
        assert sent["results"] == [{"resumed": False, "waiting": str(second["id"])}]
        assert str(_pauses(pg_conn)[0]["request_id"]) == str(second["id"])

        _answer(pg_conn, second["id"], SETTER, answer="deny")
        resumed = headless.calls[0]["tool_resume"]
        assert resumed["actions"] == [
            {"call_id": "call-1", "decision": "approved"}, {"call_id": "call-2", "decision": "denied"},
        ]

    def test_a_late_link_does_not_point_the_pause_back_at_a_settled_request(self, pg_conn, headless):
        agent = _agent(pg_conn, principal_id(_team(pg_conn)))
        stalled: list = []
        real_link = tool_pause.link

        def stalls_first(*args):
            if not stalled:
                stalled.append(args)  # the worker that made the first request stalls before linking it
                return
            real_link(*args)

        with patch.object(tool_pause, "link", stalls_first):
            _pause(pg_conn, agent, _call("call-1"), _call("call-2", action="delete_message"))
            [first] = _open_tool_requests(pg_conn)
            _answer(pg_conn, first["id"], SETTER)  # the resume asks about call-2 and links that request
        [second] = _open_tool_requests(pg_conn)
        with patch("docsgpt.person_requests.tool_pause.db_session", lambda: _ctx(pg_conn)):
            real_link(*stalled[0])
        [pause] = _pauses(pg_conn)
        assert (str(pause["request_id"]), pause["current_call_id"]) == (str(second["id"]), "call-2")
        taken = PersonRequestsRepository(pg_conn).count_open_tool_for_agent(str(agent["id"]), limit=10)
        assert taken == 1

    def test_a_next_call_after_the_agent_moved_asks_nobody_and_ends_the_run(self, pg_conn, headless):
        from docsgpt.person_requests.resume import AGENT_MOVED_BEFORE_ASKING

        team_id = _team(pg_conn)
        agent = _agent(pg_conn, OWNER)
        _pause(pg_conn, agent, _call("call-1"), _call("call-2", action="delete_message"), request_id=str(uuid.uuid4()))
        [first] = _open_tool_requests(pg_conn)
        # Answered as the move commits: the move finds no open request, and the next call must not ask.
        pg_conn.execute(text("UPDATE agents SET user_id = :p WHERE id = CAST(:id AS uuid)"),
                        {"p": principal_id(team_id), "id": str(agent["id"])})
        with patch("docsgpt.api.user.scheduler_worker.finish_resumed_scheduled_run") as finish:
            sent = _answer(pg_conn, first["id"], OWNER)
        assert sent["results"] == [{"resumed": False, "ended": "request_cancelled"}]
        assert _open_tool_requests(pg_conn) == [] and _pauses(pg_conn) == []
        assert headless.calls == []
        assert finish.call_args.kwargs["error_type"] == "request_cancelled"
        assert finish.call_args.kwargs["error_text"] == AGENT_MOVED_BEFORE_ASKING

    def test_a_double_enqueue_resumes_once(self, pg_conn, headless):
        agent = _agent(pg_conn, principal_id(_team(pg_conn)))
        _pause(pg_conn, agent)
        [request] = _open_tool_requests(pg_conn)
        _answer(pg_conn, request["id"], SETTER)
        with routed(pg_conn):
            assert tool_resume.resume_tool_run(str(request["id"])) == {"resumed": False, "reason": "already_resumed"}
        assert len(headless.calls) == 1

    def test_a_step_request_or_an_open_one_is_not_resumed_here(self, pg_conn, headless):
        agent = _agent(pg_conn, OWNER)
        _pause(pg_conn, agent)
        [request] = _open_tool_requests(pg_conn)
        with routed(pg_conn):
            assert tool_resume.resume_tool_run(str(request["id"]))["reason"] == "request_open"
            assert tool_resume.resume_tool_run("nope")["reason"] == "not_found"

    def test_a_scheduled_runs_rest_finishes_its_row(self, pg_conn, headless):
        agent = _agent(pg_conn, principal_id(_team(pg_conn)))
        schedule_run_id = str(uuid.uuid4())
        _pause(pg_conn, agent, request_id=schedule_run_id)
        [request] = _open_tool_requests(pg_conn)
        with patch("docsgpt.api.user.scheduler_worker.finish_resumed_scheduled_run") as finish:
            _answer(pg_conn, request["id"], SETTER)
        run_id, outcome = finish.call_args.args
        assert run_id == schedule_run_id and outcome["answer"] == "Sent the digest."
        assert headless.calls[0]["request_id"] == schedule_run_id

    def test_a_rest_that_runs_out_of_time_ends_its_scheduled_row_once(self, pg_conn):
        from celery.exceptions import SoftTimeLimitExceeded

        agent = _agent(pg_conn, OWNER)
        _pause(pg_conn, agent, request_id=str(uuid.uuid4()))
        [request] = _open_tool_requests(pg_conn)
        with patch(
            "docsgpt.agents.headless_runner.run_agent_headless", side_effect=SoftTimeLimitExceeded()
        ), patch("docsgpt.api.user.scheduler_worker.finish_resumed_scheduled_run") as finish:
            sent = _answer(pg_conn, request["id"], OWNER)
        assert sent["results"] == [{"resumed": False, "ended": "timeout"}]
        assert finish.call_count == 1
        assert finish.call_args.kwargs["timed_out"] is True
        assert _pauses(pg_conn) == []

    def test_a_rest_whose_pause_the_sweep_took_meanwhile_is_not_recorded_again(self, pg_conn):
        agent = _agent(pg_conn, OWNER)
        _pause(pg_conn, agent, request_id=str(uuid.uuid4()))
        [request] = _open_tool_requests(pg_conn)
        fake = FakeHeadless()

        def reaped_while_running(agent_config, query, **kw):
            tool_resume.reap_pauses(now=datetime.now(timezone.utc) + timedelta(hours=2))
            return fake(agent_config, query, **kw)

        with patch("docsgpt.agents.headless_runner.run_agent_headless", reaped_while_running), patch(
            "docsgpt.api.user.scheduler_worker.finish_resumed_scheduled_run"
        ) as finish:
            _answer(pg_conn, request["id"], OWNER)
        assert finish.call_count == 1
        assert finish.call_args.kwargs["error_type"] == "agent_error"

    def test_a_rest_whose_delivery_fails_keeps_its_outcome_and_the_sweep_delivers_it(
        self, pg_conn: Connection, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A delivery retry neither reruns the tool nor turns its successful trace into a failure."""
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "TRACES_ENABLED", True)
        headless = FakeHeadless()
        agent = _agent(pg_conn, OWNER)
        run_id = str(uuid.uuid4())
        _pause(pg_conn, agent, request_id=run_id)
        [request] = _open_tool_requests(pg_conn)
        with (
            patch("docsgpt.agents.headless_runner._run_agent_headless", headless),
            patch("docsgpt.tracing.sink._write") as write,
            patch("docsgpt.api.user.scheduler_worker.finish_resumed_scheduled_run", side_effect=RuntimeError("db blip")),
        ):
            sent = _answer(pg_conn, request["id"], OWNER)
        assert sent["results"] == [{"resumed": True, "status": "completed"}]
        write.assert_called_once()
        assert write.call_args.args[0].status == "ok"
        [kept] = _pauses(pg_conn)
        assert kept["status"] == "resuming" and kept["state"]["outcome"]["answer"] == "Sent the digest."

        with routed(pg_conn), patch("docsgpt.api.user.scheduler_worker.finish_resumed_scheduled_run") as finish:
            # Not yet: the resume may still be delivering it.
            assert tool_resume.reap_pauses(now=datetime.now(timezone.utc)) == []
            assert finish.call_count == 0
            gone = tool_resume.reap_pauses(now=datetime.now(timezone.utc) + timedelta(minutes=20))
        assert [str(g["id"]) for g in gone] == [str(kept["id"])]
        [call] = finish.call_args_list
        assert call.args[0] == run_id and call.args[1]["answer"] == "Sent the digest."
        assert list(call.kwargs) == ["on_record"], "the rest, not an end"
        assert _pauses(pg_conn) == []
        # The tool ran once: the sweep delivers, it does not run the rest again.
        assert len(headless.calls) == 1

    def test_an_outcome_nobody_could_deliver_for_a_day_is_dropped(self, pg_conn, headless):
        agent = _agent(pg_conn, OWNER)
        _pause(pg_conn, agent, request_id=str(uuid.uuid4()))
        [request] = _open_tool_requests(pg_conn)
        with patch(
            "docsgpt.api.user.scheduler_worker.finish_resumed_scheduled_run", side_effect=RuntimeError("db blip")
        ):
            _answer(pg_conn, request["id"], OWNER)
            with routed(pg_conn):
                assert tool_resume.reap_pauses(now=datetime.now(timezone.utc) + timedelta(minutes=20)) == []
                assert len(_pauses(pg_conn)) == 1
                gone = tool_resume.reap_pauses(now=datetime.now(timezone.utc) + timedelta(days=2))
        assert len(gone) == 1 and _pauses(pg_conn) == []

    def test_a_delivered_rest_whose_pause_delete_failed_is_not_ended_again_by_the_sweep(self, pg_conn, headless):
        agent = _agent(pg_conn, OWNER)
        _pause(pg_conn, agent, request_id=str(uuid.uuid4()))
        [request] = _open_tool_requests(pg_conn)
        with patch.object(AgentRunPausesRepository, "release", side_effect=RuntimeError("db blip")), patch(
            "docsgpt.api.user.scheduler_worker.finish_resumed_scheduled_run"
        ) as finish:
            _answer(pg_conn, request["id"], OWNER)
            assert len(_pauses(pg_conn)) == 1
            with routed(pg_conn):
                tool_resume.reap_pauses(now=datetime.now(timezone.utc) + timedelta(minutes=20))
                gone = tool_resume.reap_pauses(now=datetime.now(timezone.utc) + timedelta(hours=2))
        assert len(gone) == 1 and _pauses(pg_conn) == []
        # Delivered once, and never ended as failed afterwards.
        assert [c.kwargs.get("error_type") for c in finish.call_args_list] == [None]

    def test_an_ended_run_whose_pause_delete_failed_is_not_ended_again_by_the_sweep(self, pg_conn, headless):
        agent = _agent(pg_conn, OWNER)
        _pause(pg_conn, agent, request_id=str(uuid.uuid4()))
        [request] = _open_tool_requests(pg_conn)
        with patch.object(AgentRunPausesRepository, "release", side_effect=RuntimeError("db blip")), patch(
            "docsgpt.person_requests.tool_resume.payer_stop", return_value="payer_left"
        ), patch("docsgpt.api.user.scheduler_worker.finish_resumed_scheduled_run") as finish:
            _answer(pg_conn, request["id"], OWNER)
            with routed(pg_conn):
                tool_resume.reap_pauses(now=datetime.now(timezone.utc) + timedelta(hours=2))
        assert [c.kwargs.get("error_type") for c in finish.call_args_list] == ["payer_left"]
        assert _pauses(pg_conn) == []

    def test_an_end_whose_record_fails_stays_on_the_pause_for_the_sweep(self, pg_conn, headless):
        agent = _agent(pg_conn, OWNER)
        run_id = str(uuid.uuid4())
        _pause(pg_conn, agent, request_id=run_id)
        [request] = _open_tool_requests(pg_conn)
        with patch("docsgpt.person_requests.tool_resume.payer_stop", return_value="payer_left"), patch(
            "docsgpt.api.user.scheduler_worker.finish_resumed_scheduled_run", side_effect=RuntimeError("db blip")
        ):
            sent = _answer(pg_conn, request["id"], OWNER)
        assert sent["results"] == [{"resumed": False, "ended": "payer_left"}]
        [kept] = _pauses(pg_conn)
        assert kept["state"]["outcome"]["ended"]["reason"] == "payer_left"

        with routed(pg_conn), patch("docsgpt.api.user.scheduler_worker.finish_resumed_scheduled_run") as finish:
            tool_resume.reap_pauses(now=datetime.now(timezone.utc) + timedelta(minutes=20))
        [call] = finish.call_args_list
        assert call.args[0] == run_id and call.kwargs["error_type"] == "payer_left"
        assert _pauses(pg_conn) == []
        assert headless.calls == []

    def test_a_scheduled_run_already_over_its_budget_is_not_resumed(self, pg_conn, headless):
        agent = _agent(pg_conn, OWNER)
        run_id = str(uuid.uuid4())
        _pause(pg_conn, agent, request_id=run_id)
        [request] = _open_tool_requests(pg_conn)
        with patch(
            "docsgpt.api.user.scheduler_worker.budget_spent", return_value="used 15 tokens exceeds budget 10"
        ) as spent, patch("docsgpt.api.user.scheduler_worker.finish_resumed_scheduled_run") as finish:
            sent = _answer(pg_conn, request["id"], OWNER)
        assert spent.call_args.args == (run_id,)
        assert sent["results"] == [{"resumed": False, "ended": "budget_exceeded"}]
        assert headless.calls == []
        assert finish.call_args.kwargs["error_type"] == "budget_exceeded"
        assert finish.call_args.kwargs["error_text"] == "used 15 tokens exceeds budget 10"
        assert _pauses(pg_conn) == []

    @pytest.mark.parametrize("over", ["budget", "payer"])
    def test_a_run_that_may_not_go_on_asks_nobody_about_its_next_call(self, pg_conn, headless, over):
        agent = _agent(pg_conn, OWNER)
        run_id = str(uuid.uuid4())
        _pause(pg_conn, agent, _call("call-1"), _call("call-2", action="delete_message"), request_id=run_id)
        [first] = _open_tool_requests(pg_conn)
        spent = "used 15 tokens exceeds budget 10" if over == "budget" else None
        with patch("docsgpt.api.user.scheduler_worker.budget_spent", return_value=spent), patch(
            "docsgpt.person_requests.tool_resume.payer_stop", return_value="payer_left" if over == "payer" else None
        ), patch("docsgpt.api.user.scheduler_worker.finish_resumed_scheduled_run") as finish:
            sent = _answer(pg_conn, first["id"], OWNER)
        ended = "budget_exceeded" if over == "budget" else "payer_left"
        assert sent["results"] == [{"resumed": False, "ended": ended}]
        assert _open_tool_requests(pg_conn) == [] and _pauses(pg_conn) == []
        assert headless.calls == []
        [call] = finish.call_args_list
        assert call.args[0] == run_id and call.kwargs["error_type"] == ended

    def test_a_payer_who_left_ends_the_run_and_its_scheduled_row(self, pg_conn, headless):
        agent = _agent(pg_conn, principal_id(_team(pg_conn)))
        _pause(pg_conn, agent, request_id=str(uuid.uuid4()))
        [request] = _open_tool_requests(pg_conn)
        with patch("docsgpt.person_requests.tool_resume.payer_stop", return_value="payer_left"), patch(
            "docsgpt.api.user.scheduler_worker.finish_resumed_scheduled_run"
        ) as finish:
            sent = _answer(pg_conn, request["id"], SETTER)
        assert sent["results"] == [{"resumed": False, "ended": "payer_left"}]
        assert headless.calls == []
        assert finish.call_args.kwargs["error_type"] == "payer_left"
        assert _pauses(pg_conn) == []

    def test_an_agent_at_its_request_limit_ends_the_run_and_its_scheduled_row_saying_so(self, pg_conn):
        from docsgpt.quotas.agent_limits import AgentLimitExceeded, AgentLimitExceededError

        agent = _agent(pg_conn, OWNER)
        _pause(pg_conn, agent, request_id=str(uuid.uuid4()))
        [request] = _open_tool_requests(pg_conn)
        hit = AgentLimitExceeded(agent_id=agent, dimension="requests", usage=50, limit=50)
        with patch(
            "docsgpt.agents.headless_runner.run_agent_headless", side_effect=AgentLimitExceededError(hit)
        ), patch("docsgpt.api.user.scheduler_worker.finish_resumed_scheduled_run") as finish:
            sent = _answer(pg_conn, request["id"], OWNER)
        assert sent["results"] == [{"resumed": False, "ended": "resume_failed"}]
        assert finish.call_args.kwargs["error_type"] == "agent_error"
        assert finish.call_args.kwargs["error_text"] == (
            "This agent's request limit is reached (50 of 50 requests in the last 24 hours), "
            "so the run stopped after the answer."
        )
        assert _pauses(pg_conn) == []

    @staticmethod
    def _of_schedule(conn, schedule_id: str) -> None:
        conn.execute(
            text("UPDATE agent_run_pauses SET state = (state::jsonb || jsonb_build_object('schedule_id', CAST(:s AS text)))::json"),
            {"s": schedule_id},
        )

    def test_a_deleted_schedule_ends_its_paused_run_as_cancelled(self, pg_conn, headless):
        agent = _agent(pg_conn, OWNER)
        _pause(pg_conn, agent, request_id=str(uuid.uuid4()))
        self._of_schedule(pg_conn, str(uuid.uuid4()))
        [request] = _open_tool_requests(pg_conn)
        with patch("docsgpt.api.user.scheduler_worker.finish_resumed_scheduled_run") as finish:
            sent = _answer(pg_conn, request["id"], OWNER)
        assert sent["results"] == [{"resumed": False, "ended": "request_cancelled"}]
        assert headless.calls == []
        assert finish.call_args.kwargs["error_type"] == "request_cancelled"
        assert _pauses(pg_conn) == []

    def test_a_paused_schedule_lets_its_paused_run_finish(self, pg_conn, headless):
        from docsgpt.storage.db.repositories.schedules import SchedulesRepository

        agent = _agent(pg_conn, OWNER)
        schedule = SchedulesRepository(pg_conn).create(
            OWNER, str(agent["id"]), "recurring", "i", cron="0 9 * * *", status="paused"
        )
        _pause(pg_conn, agent, request_id=str(uuid.uuid4()))
        self._of_schedule(pg_conn, str(schedule["id"]))
        [request] = _open_tool_requests(pg_conn)
        with patch("docsgpt.api.user.scheduler_worker.finish_resumed_scheduled_run"):
            sent = _answer(pg_conn, request["id"], OWNER)
        assert sent["results"][0]["resumed"] is True
        assert len(headless.calls) == 1

    def test_a_deleted_agent_ends_the_run(self, pg_conn, headless):
        agent = _agent(pg_conn, OWNER)
        _pause(pg_conn, agent)
        [request] = _open_tool_requests(pg_conn)
        with patch("docsgpt.person_requests.tool_resume._agent_config", return_value=None):
            sent = _answer(pg_conn, request["id"], OWNER)
        assert sent["results"] == [{"resumed": False, "ended": "resume_failed"}]
        assert _pauses(pg_conn) == []



class TestStopWaiting:
    def test_a_paused_run_over_its_budget_is_dropped_and_its_request_cancelled(self, pg_conn):
        from docsgpt.person_requests import resume

        agent = _agent(pg_conn, OWNER)
        _pause(pg_conn, agent)
        [request] = _open_tool_requests(pg_conn)
        with routed(pg_conn) as sent:
            assert resume.stop_waiting(str(request["id"]), "budget_exceeded", "over") is True
        assert _pauses(pg_conn) == []
        assert _open_tool_requests(pg_conn) == []
        assert sent["enqueued"] == []

    def test_a_stop_whose_cancel_fails_keeps_the_pause_for_its_answer(self, pg_conn, headless):
        from docsgpt.person_requests import resume

        @contextmanager
        def _session():
            with pg_conn.begin_nested():
                yield pg_conn

        agent = _agent(pg_conn, OWNER)
        _pause(pg_conn, agent)
        [request] = _open_tool_requests(pg_conn)
        with routed(pg_conn), patch("docsgpt.person_requests.resume.db_session", _session), patch(
            "docsgpt.person_requests.service.db_session", _session
        ), patch.object(PersonRequestsRepository, "cancel", side_effect=RuntimeError("db blip")):
            with pytest.raises(RuntimeError):
                resume.stop_waiting(str(request["id"]), "budget_exceeded", "over")
        # Nothing committed: the pause still waits on its open request, and its answer carries the run on.
        assert [p["status"] for p in _pauses(pg_conn)] == ["waiting"]
        assert _answer(pg_conn, request["id"], OWNER)["results"] == [{"resumed": True, "status": "completed"}]


class TestADeletedAgent:
    def _delete(self, conn, agent, user):
        from flask import Flask

        from docsgpt.api.user.agents.routes import DeleteAgent

        @contextmanager
        def _conn():
            yield conn

        with routed(conn) as sent, patch("docsgpt.api.user.agents.routes.db_session", _conn), patch(
            "docsgpt.api.user.agents.routes.db_readonly", _conn
        ), Flask(__name__).test_request_context(f"/api/delete_agent?id={agent['id']}", method="DELETE"):
            from flask import request

            request.decoded_token = {"sub": user}
            response = DeleteAgent().delete()
        assert response.status_code == 200
        return sent

    def test_its_waiting_runs_are_dropped_and_their_requests_cancelled(self, pg_conn):
        agent = _agent(pg_conn, OWNER)
        other = _agent(pg_conn, OWNER)
        _pause(pg_conn, agent)
        _pause(pg_conn, other)
        [request, _other_request] = sorted(
            _open_tool_requests(pg_conn), key=lambda r: str(r["agent_id"]) != str(agent["id"])
        )

        sent = self._delete(pg_conn, agent, OWNER)

        row = PersonRequestsRepository(pg_conn).get(str(request["id"]))
        assert row["status"] == "cancelled"
        assert [str(r["agent_id"]) for r in _open_tool_requests(pg_conn)] == [str(other["id"])]
        assert len(_pauses(pg_conn)) == 1
        # Those asked hear of it; nothing resumes a run whose agent is gone.
        assert any(e[1] == "request.cancelled" for e in sent["events"])
        assert sent["enqueued"] == []

    def test_a_failure_to_settle_them_does_not_fail_the_delete(self, pg_conn):
        agent = _agent(pg_conn, OWNER)
        _pause(pg_conn, agent)
        with patch("docsgpt.person_requests.resume.stop_waiting", side_effect=RuntimeError("down")):
            self._delete(pg_conn, agent, OWNER)
        assert AgentsRepository(pg_conn).get_by_id(str(agent["id"])) is None


def move_agent(conn, mover: str, team_id: str, agent_id: str) -> tuple[int, dict]:
    """Plan and apply a move of one agent into a team through the Move routes, as ``mover``."""
    from flask import Flask

    from docsgpt.api.user.workspaces.routes import WorkspaceMovePlan, WorkspaceMoves
    from tests.workspaces.move_support import body

    @contextmanager
    def _conn():
        yield conn

    def _post(resource, payload):
        with patch("docsgpt.api.user.workspaces.routes.db_session", _conn), patch(
            "docsgpt.api.user.workspaces.routes.db_readonly", _conn
        ), patch("docsgpt.workspaces.context.db_readonly", _conn), Flask(__name__).test_request_context(
            "/api/x", method="POST", json=payload
        ):
            from flask import request

            request.decoded_token = {"sub": mover}
            response = resource().post()
        return response.status_code, response.get_json()

    _status, planned = _post(WorkspaceMovePlan, body(team_id, [("agent", agent_id)]))
    return _post(WorkspaceMoves, body(team_id, [("agent", agent_id)], fingerprint=planned["plan"]["fingerprint"]))


class TestAMovedAgent:
    def test_its_waiting_runs_are_dropped_and_their_requests_cancelled(self, pg_conn):
        from tests.workspaces.move_support import team

        team_id, principal = team(pg_conn)
        agent = _agent(pg_conn, "eddie")
        other = _agent(pg_conn, "eddie")
        schedule_run_id = str(uuid.uuid4())
        _pause(pg_conn, agent, payer="eddie", request_id=schedule_run_id)
        _pause(pg_conn, other, payer="eddie")
        [request, _other_request] = sorted(
            _open_tool_requests(pg_conn), key=lambda r: str(r["agent_id"]) != str(agent["id"])
        )

        with routed(pg_conn) as sent, patch(
            "docsgpt.api.user.scheduler_worker.finish_resumed_scheduled_run"
        ) as finish:
            status, _out = move_agent(pg_conn, "eddie", team_id, str(agent["id"]))

        assert status == 200
        assert AgentsRepository(pg_conn).get_by_id(str(agent["id"]))["user_id"] == principal
        assert PersonRequestsRepository(pg_conn).get(str(request["id"]))["status"] == "cancelled"
        assert [str(r["agent_id"]) for r in _open_tool_requests(pg_conn)] == [str(other["id"])]
        assert len(_pauses(pg_conn)) == 1
        assert any(e[1] == "request.cancelled" for e in sent["events"])
        assert sent["enqueued"] == []
        # The scheduled run's row ends as cancelled, saying why.
        assert finish.call_args.args[0] == schedule_run_id
        assert finish.call_args.kwargs["error_type"] == "request_cancelled"
        assert finish.call_args.kwargs["error_text"] == resume.AGENT_MOVED

    def test_a_move_that_fails_leaves_its_requests_open(self, pg_conn):
        from tests.workspaces.move_support import team

        team_id, _principal = team(pg_conn)
        agent = _agent(pg_conn, "eddie")
        _pause(pg_conn, agent, payer="eddie")
        with routed(pg_conn), patch("docsgpt.workspaces.move._Executor.run", side_effect=RuntimeError("down")):
            status, _out = move_agent(pg_conn, "eddie", team_id, str(agent["id"]))
        assert status == 500
        assert len(_open_tool_requests(pg_conn)) == 1


class TestHousekeeping:
    def test_a_resume_that_died_leaves_a_pause_the_sweep_deletes(self, pg_conn):
        agent = _agent(pg_conn, OWNER)
        _pause(pg_conn, agent)
        [pause] = _pauses(pg_conn)
        [request] = _open_tool_requests(pg_conn)
        with routed(pg_conn):
            AgentRunPausesRepository(pg_conn).claim(str(pause["id"]), "call-1")
            assert tool_resume.reap_pauses(now=datetime.now(timezone.utc)) == []
            gone = tool_resume.reap_pauses(now=datetime.now(timezone.utc) + timedelta(hours=2))
        assert [str(g["id"]) for g in gone] == [str(pause["id"])]
        assert _pauses(pg_conn) == []
        assert str(request["id"])

    def test_a_pause_whose_link_write_failed_is_kept_while_its_request_is_open(self, pg_conn):
        agent = _agent(pg_conn, OWNER)
        with patch.object(AgentRunPausesRepository, "set_request", side_effect=RuntimeError("db blip")):
            _pause(pg_conn, agent)
        [pause] = _pauses(pg_conn)
        [request] = _open_tool_requests(pg_conn)
        assert pause["request_id"] is None
        with routed(pg_conn):
            assert tool_resume.reap_pauses(now=datetime.now(timezone.utc) + timedelta(hours=2)) == []
        assert len(_pauses(pg_conn)) == 1
        # The answer still finds it, through the request's details.
        with patch("docsgpt.agents.headless_runner.run_agent_headless", FakeHeadless()):
            sent = _answer(pg_conn, request["id"], OWNER)
        assert sent["results"][0]["resumed"] is True

    def test_a_pause_whose_request_was_never_made_is_reaped(self, pg_conn):
        agent = _agent(pg_conn, OWNER)
        with patch.object(tool_pause, "ask_about_call", side_effect=RuntimeError("down")), patch.object(
            tool_pause, "_forget", lambda pause_id: None
        ):
            _pause(pg_conn, agent)
        [pause] = _pauses(pg_conn)
        with routed(pg_conn):
            gone = tool_resume.reap_pauses(now=datetime.now(timezone.utc) + timedelta(hours=2))
        assert [str(g["id"]) for g in gone] == [str(pause["id"])]

    def test_a_dead_resume_ends_its_scheduled_row_unless_the_run_paused_again(self, pg_conn):
        agent = _agent(pg_conn, OWNER)
        run_id, other_run = str(uuid.uuid4()), str(uuid.uuid4())
        _pause(pg_conn, agent, request_id=run_id)
        _pause(pg_conn, agent, request_id=other_run)
        stuck = list(_pauses(pg_conn))
        # A newer pause of the first run, waiting on its own request: its rest stopped again at a later call.
        _pause(pg_conn, agent, request_id=run_id)
        with routed(pg_conn), patch("docsgpt.api.user.scheduler_worker.finish_resumed_scheduled_run") as finish:
            for pause in stuck:
                AgentRunPausesRepository(pg_conn).claim(str(pause["id"]), "call-1")
            gone = tool_resume.reap_pauses(now=datetime.now(timezone.utc) + timedelta(hours=2))
        assert sorted(str(g["id"]) for g in gone) == sorted(str(p["id"]) for p in stuck)
        assert [c.args[0] for c in finish.call_args_list] == [other_run]
        assert finish.call_args.kwargs["error_type"] == "agent_error"
        assert len(_pauses(pg_conn)) == 1

    def test_a_dead_resumes_end_that_fails_to_record_is_recorded_by_a_later_sweep(self, pg_conn):
        agent = _agent(pg_conn, OWNER)
        run_id = str(uuid.uuid4())
        _pause(pg_conn, agent, request_id=run_id)
        [pause] = _pauses(pg_conn)
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        with routed(pg_conn), patch(
            "docsgpt.api.user.scheduler_worker.finish_resumed_scheduled_run", side_effect=RuntimeError("db blip")
        ):
            AgentRunPausesRepository(pg_conn).claim(str(pause["id"]), "call-1")
            tool_resume.reap_pauses(now=later)
        [kept] = _pauses(pg_conn)
        assert kept["state"]["outcome"]["ended"]["reason"] == "resume_failed"
        with routed(pg_conn), patch("docsgpt.api.user.scheduler_worker.finish_resumed_scheduled_run") as finish:
            tool_resume.reap_pauses(now=later + timedelta(minutes=20))
        [call] = finish.call_args_list
        assert call.args[0] == run_id and call.kwargs["error_type"] == "agent_error"
        assert _pauses(pg_conn) == []

    def test_a_resume_is_stuck_only_past_the_longest_time_limit_a_resume_runs_under(self, monkeypatch):
        from docsgpt.core.settings import settings

        # At the defaults (all well under an hour) the hour stands.
        assert tool_resume.stuck_resume_seconds() == 3600
        monkeypatch.setattr(settings, "SCHEDULE_RUN_TIMEOUT", 7200)
        # The hard limit (soft + 60) and a margin past it: a resume still running is never taken for dead.
        assert tool_resume.stuck_resume_seconds() == 7200 + 60 + tool_resume.STUCK_RESUME_MARGIN_SECONDS
        monkeypatch.setattr(settings, "CONTINUATION_RUN_TIMEOUT", 10800)
        assert tool_resume.stuck_resume_seconds() == 10800 + 60 + tool_resume.STUCK_RESUME_MARGIN_SECONDS

    def test_a_resuming_pause_within_its_time_limit_is_not_reaped(self, pg_conn, monkeypatch):
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "WEBHOOK_RUN_TIMEOUT", 3 * 3600)
        agent = _agent(pg_conn, OWNER)
        _pause(pg_conn, agent)
        [pause] = _pauses(pg_conn)
        with routed(pg_conn), patch("docsgpt.api.user.scheduler_worker.finish_resumed_scheduled_run"):
            AgentRunPausesRepository(pg_conn).claim(str(pause["id"]), "call-1")
            assert tool_resume.reap_pauses(now=datetime.now(timezone.utc) + timedelta(hours=2)) == []
            gone = tool_resume.reap_pauses(now=datetime.now(timezone.utc) + timedelta(hours=4))
        assert [str(g["id"]) for g in gone] == [str(pause["id"])]

    def test_a_missed_resume_is_enqueued_again(self, pg_conn):
        agent = _agent(pg_conn, OWNER)
        _pause(pg_conn, agent)
        [request] = _open_tool_requests(pg_conn)
        with routed(pg_conn, resume_now=False) as sent:
            PersonRequestsRepository(pg_conn).claim_answer(
                str(request["id"]), OWNER, answer="approve", now=datetime.now(timezone.utc) - timedelta(minutes=5)
            )
            missed = service.reenqueue_missed_resumes()
        assert [str(m["id"]) for m in missed] == [str(request["id"])]
        assert sent["enqueued"] == [str(request["id"])]


@pytest.mark.unit
def test_the_resume_task_is_registered_on_the_default_queue():
    from docsgpt.api.user.tasks import resume_tool_request
    from docsgpt.celeryconfig import task_routes

    assert resume_tool_request.name == "docsgpt.api.user.tasks.resume_tool_request"
    assert resume_tool_request.name not in task_routes
    assert resume_tool_request.max_retries == 0
    assert importlib.import_module("docsgpt.person_requests.tool_resume")


class TestATeamKeysTurn:
    """A team agent's key: its gated call asks the team's Admins (or the named people), never the key holder."""

    def _agent_obj(self, agent):
        # The turn ran as the agent's owner then (``BaseAgent.user``: the team's principal on a team key).
        executor = SimpleNamespace(external_caller=True, public_link_caller=False)
        return SimpleNamespace(
            agent_id=str(agent["id"]), user=agent["user_id"], tool_executor=executor, **vars(_paused_agent())
        )

    def test_it_asks_the_admins_and_its_rest_runs_as_the_keys_traffic(self, pg_conn, headless):
        agent = _agent(pg_conn, principal_id(_team(pg_conn)))
        with routed(pg_conn), patch("docsgpt.quotas.payer.published_access_payer", return_value=ADMIN), patch(
            "docsgpt.storage.db.session.db_readonly", lambda: _ctx(pg_conn)
        ):
            view = tool_pause.pause_key_turn(self._agent_obj(agent), _continuation(), conversation_id=None,
                                             query="send the digest", model_id="gpt-4o-mini")
        [request] = _open_tool_requests(pg_conn)
        assert view["id"] == str(request["id"]) and set(view) == {"id", "status", "title", "deadline"}
        assert request["trigger"] == "api" and request["starter_id"] is None
        assert request["asked_user_ids"] == sorted([OWNER, ADMIN])
        assert "a call through its API key" in request["message"]
        [pause] = _pauses(pg_conn)
        assert pause["trigger"] == "api"
        assert (pause["state"]["payer"], pause["state"]["run_kind"]) == (ADMIN, "published")

        _answer(pg_conn, request["id"], ADMIN)
        [call] = headless.calls
        assert call["endpoint"] == "tool_resume" and call["external_caller"] is True
        assert call["payer"] == ADMIN and call["run_kind"] == "published"

    @pytest.mark.parametrize("to", ["personal", "another_team"])
    def test_an_agent_moved_during_the_turn_asks_nobody(self, pg_conn, headless, to):
        # The turn ran under team A; a request saved now would ask, and bill, the agent's new workspace.
        agent = _agent(pg_conn, principal_id(_team(pg_conn)))
        turn = self._agent_obj(agent)
        moved_to = OWNER if to == "personal" else principal_id(_team(pg_conn))
        pg_conn.execute(
            text("UPDATE agents SET user_id = :owner WHERE id = CAST(:id AS uuid)"),
            {"owner": moved_to, "id": str(agent["id"])},
        )
        with routed(pg_conn), patch("docsgpt.quotas.payer.published_access_payer", return_value=OWNER) as payer, patch(
            "docsgpt.storage.db.session.db_readonly", lambda: _ctx(pg_conn)
        ):
            view = tool_pause.pause_key_turn(turn, _continuation(), conversation_id=None,
                                             query="send the digest", model_id="gpt-4o-mini")
        assert view is None
        assert _open_tool_requests(pg_conn) == [] and _pauses(pg_conn) == []
        payer.assert_not_called()
        assert headless.calls == []

    def test_with_the_setting_off_nothing_is_saved(self, pg_conn):
        agent = AgentsRepository(pg_conn).create(principal_id(_team(pg_conn)), "Desk", "published")
        with routed(pg_conn), patch("docsgpt.storage.db.session.db_readonly", lambda: _ctx(pg_conn)):
            assert tool_pause.pause_key_turn(self._agent_obj(agent), _continuation(), conversation_id=None,
                                             query="q", model_id=None) is None
        assert _pauses(pg_conn) == []

    def test_api_outcome_is_not_delivered_twice_after_worker_crash(self, pg_conn, headless):
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        team_id = _team(pg_conn)
        agent = _agent(pg_conn, principal_id(team_id))

        conversations = ConversationsRepository(pg_conn)
        conversation = conversations.create(
            user_id=agent["user_id"],
            agent_id=str(agent["id"]),
            team_id=team_id,
        )
        conversation_id = str(conversation["id"])

        with (
            routed(pg_conn),
            patch(
                "docsgpt.quotas.payer.published_access_payer",
                return_value=ADMIN,
            ),
            patch(
                "docsgpt.storage.db.session.db_readonly",
                lambda: _ctx(pg_conn),
            ),
        ):
            view = tool_pause.pause_key_turn(
                self._agent_obj(agent),
                _continuation(),
                conversation_id=conversation_id,
                query="send the digest",
                model_id="gpt-4o-mini",
            )

        [request] = _open_tool_requests(pg_conn)
        assert view["id"] == str(request["id"])

        # Simulate interruption after delivery but before pause cleanup.
        with patch.object(tool_resume, "_release", return_value=True):
            _answer(pg_conn, request["id"], ADMIN)

        messages = conversations.get_messages(conversation_id)
        assert len(messages) == 1
        assert messages[0]["response"] == "Sent the digest."

        [kept] = _pauses(pg_conn)
        assert kept["status"] == "resuming"
        assert kept["state"]["outcome"]["answer"] == "Sent the digest."

        # A later reconciliation sweep retries the saved outcome.
        with routed(pg_conn):
            tool_resume.reap_pauses(now=datetime.now(timezone.utc) + timedelta(minutes=20))

        assert _pauses(pg_conn) == []
        assert len(headless.calls) == 1

        messages = conversations.get_messages(conversation_id)
        assert len(messages) == 1


class TestApiOutcomeDelivery:
    def _setup_delivery(self, pg_engine):
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        with pg_engine.begin() as conn:
            conversation = ConversationsRepository(conn).create(
                user_id=OWNER,
            )
            conversation_id = str(conversation["id"])

            state = {
                "trigger": "api",
                "conversation_id": conversation_id,
                "pending_tool_calls": [],
                "decisions": {},
            }

            pauses = AgentRunPausesRepository(conn)
            pause = pauses.create(
                trigger="api",
                current_call_id="call-1",
                state=state,
            )
            pause_id = str(pause["id"])

            assert pauses.claim(pause_id, "call-1") is not None

        outcome = {
            "answer": "Sent the digest.",
            "thought": "",
            "sources": [],
            "tool_calls": [],
        }

        return pause_id, conversation_id, state, outcome

    @pytest.mark.fresh_db
    def test_api_delivery_failure_rolls_back_recorded_flag(self, pg_engine):
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        pause_id, conversation_id, state, outcome = self._setup_delivery(pg_engine)

        append_message = ConversationsRepository.append_message

        def append_then_fail(repository, *args, **kwargs):
            append_message(repository, *args, **kwargs)
            raise RuntimeError("delivery interrupted before commit")

        with patch.object(tool_resume, "db_session", pg_engine.begin):
            with patch.object(
                ConversationsRepository,
                "append_message",
                append_then_fail,
            ):
                assert tool_resume._deliver(pause_id, state, outcome) is False

            with pg_engine.connect() as conn:
                pause = AgentRunPausesRepository(conn).get(pause_id)
                assert pause["state"].get("recorded") is None

                messages = ConversationsRepository(conn).get_messages(conversation_id)
                assert messages == []

            # A subsequent delivery must still succeed.
            assert tool_resume._deliver(pause_id, state, outcome) is True

        with pg_engine.connect() as conn:
            pause = AgentRunPausesRepository(conn).get(pause_id)
            assert pause["state"]["recorded"] == {"chat": False}

            messages = ConversationsRepository(conn).get_messages(conversation_id)
            assert len(messages) == 1
            assert messages[0]["response"] == outcome["answer"]

    @pytest.mark.fresh_db
    def test_stale_api_delivery_cannot_append_twice(self, pg_engine):
        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        pause_id, conversation_id, state, outcome = self._setup_delivery(pg_engine)

        with patch.object(tool_resume, "db_session", pg_engine.begin):
            assert tool_resume._deliver(pause_id, state, outcome) is True

            # A second worker still holds the original, unrecorded state.
            assert "recorded" not in state
            assert tool_resume._deliver(pause_id, state, outcome) is False

        with pg_engine.connect() as conn:
            pause = AgentRunPausesRepository(conn).get(pause_id)
            assert pause["state"]["recorded"] == {"chat": False}

            messages = ConversationsRepository(conn).get_messages(conversation_id)
            assert len(messages) == 1
            assert messages[0]["response"] == outcome["answer"]

    @pytest.mark.fresh_db
    def test_concurrent_api_deliveries_append_once(self, pg_engine):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        from docsgpt.storage.db.repositories.conversations import (
            ConversationsRepository,
        )

        pause_id, conversation_id, state, outcome = self._setup_delivery(pg_engine)

        barrier = Barrier(2)

        def deliver():
            barrier.wait(timeout=10)
            return tool_resume._deliver(pause_id, state, outcome)

        with patch.object(tool_resume, "db_session", pg_engine.begin):
            with ThreadPoolExecutor(max_workers=2) as executor:
                first = executor.submit(deliver)
                second = executor.submit(deliver)

                results = [
                    first.result(timeout=30),
                    second.result(timeout=30),
                ]

        assert sorted(results) == [False, True]

        with pg_engine.connect() as conn:
            pause = AgentRunPausesRepository(conn).get(pause_id)
            assert pause["state"]["recorded"] == {"chat": False}

            messages = ConversationsRepository(conn).get_messages(conversation_id)
            assert len(messages) == 1
            assert messages[0]["response"] == outcome["answer"]


def _ctx(conn):
    @contextmanager
    def _conn():
        yield conn

    return _conn()


class TestADeletedSchedule:
    """Deleting a schedule cancels the requests its waiting runs wait on and ends those runs."""

    def _schedule(self, conn, agent_id=None) -> dict:
        from docsgpt.storage.db.repositories.schedules import SchedulesRepository

        return SchedulesRepository(conn).create(OWNER, agent_id, "recurring", "Check filings", cron="0 9 * * *")

    def _delete(self, conn, schedule_id: str, user: str = OWNER):
        from flask import Flask

        from docsgpt.api.user.schedules.routes import ScheduleResource

        @contextmanager
        def _conn():
            yield conn

        with routed(conn) as sent, patch("docsgpt.api.user.schedules.routes.db_session", _conn), patch(
            "docsgpt.api.user.schedules.routes.db_readonly", _conn
        ), patch("docsgpt.api.user.schedules.routes._publish_schedule_event"), Flask(
            __name__
        ).test_request_context(f"/api/schedules/{schedule_id}", method="DELETE"):
            from flask import request

            request.decoded_token = {"sub": user}
            response = ScheduleResource().delete(schedule_id)
        assert response.status_code == 200
        return sent

    def _of_schedule(self, conn, schedule_id: str) -> None:
        conn.execute(
            text(
                "UPDATE agent_run_pauses SET state = (state::jsonb || jsonb_build_object("
                "'schedule_id', CAST(:s AS text)))::json"
            ),
            {"s": schedule_id},
        )

    def test_a_run_waiting_on_a_tool_approval_is_dropped_and_its_request_cancelled(self, pg_conn):
        agent = _agent(pg_conn, OWNER)
        schedule = self._schedule(pg_conn, str(agent["id"]))
        _pause(pg_conn, agent, request_id=str(uuid.uuid4()))
        self._of_schedule(pg_conn, str(schedule["id"]))
        [request] = _open_tool_requests(pg_conn)

        sent = self._delete(pg_conn, str(schedule["id"]))

        assert PersonRequestsRepository(pg_conn).get(str(request["id"]))["status"] == "cancelled"
        assert _pauses(pg_conn) == []
        assert any(e[1] == "request.cancelled" for e in sent["events"])
        assert sent["enqueued"] == [], "nothing goes on: the run ended with its schedule"

    def test_a_workflow_run_waiting_at_a_step_ends_cancelled_and_its_request_too(self, pg_conn):
        from docsgpt.storage.db.repositories.workflow_runs import WorkflowRunsRepository
        from tests.person_requests import flow

        schedule = self._schedule(pg_conn)
        built = flow.make_agent(flow.graph(), flow.saved_workflow(pg_conn, OWNER), owner=OWNER)
        with flow.routed(pg_conn):
            flow.run(built)
        run_id = built._engine.workflow_run_id
        pg_conn.execute(
            text(
                "UPDATE workflow_runs SET checkpoint = checkpoint || jsonb_build_object("
                "'trigger', 'schedule', 'schedule_id', CAST(:s AS text)) WHERE id = CAST(:id AS uuid)"
            ),
            {"s": str(schedule["id"]), "id": run_id},
        )
        request = PersonRequestsRepository(pg_conn).open_for_run(run_id)

        self._delete(pg_conn, str(self._schedule(pg_conn)["id"]))
        assert PersonRequestsRepository(pg_conn).get(str(request["id"]))["status"] == "open", "another schedule's"

        sent = self._delete(pg_conn, str(schedule["id"]))

        assert PersonRequestsRepository(pg_conn).get(str(request["id"]))["status"] == "cancelled"
        assert any(e[1] == "request.cancelled" for e in sent["events"])
        row = WorkflowRunsRepository(pg_conn).get(run_id)
        assert row["status"] == "failed"
        assert row["result"]["failed_reason"] == "request_cancelled"

    def test_a_failure_to_settle_them_does_not_fail_the_delete(self, pg_conn):
        from docsgpt.storage.db.repositories.schedules import SchedulesRepository

        agent = _agent(pg_conn, OWNER)
        schedule = self._schedule(pg_conn, str(agent["id"]))
        _pause(pg_conn, agent, request_id=str(uuid.uuid4()))
        self._of_schedule(pg_conn, str(schedule["id"]))
        with patch("docsgpt.person_requests.resume.stop_waiting", side_effect=RuntimeError("down")):
            self._delete(pg_conn, str(schedule["id"]))
        assert SchedulesRepository(pg_conn).get_internal(str(schedule["id"])) is None

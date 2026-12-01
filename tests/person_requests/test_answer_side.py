"""The answer side: answering, cancelling and expiring a request, then the events, audit and resume.

Each settles the row in one transaction and only after it commits tells
people (``request.*`` events, a few notifications) and enqueues the run's
resume (``resume_workflow_run``, for a ``step`` request only).
"""

from __future__ import annotations

import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import text

from docsgpt.person_requests import notices, service
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.person_requests import PersonRequestsRepository
from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
from docsgpt.storage.db.repositories.teams import TeamsRepository
from docsgpt.storage.db.repositories.workflow_runs import WorkflowRunsRepository
from docsgpt.storage.db.repositories.workflows import WorkflowsRepository

ANSWERS = [{"label": "Approve", "sourceHandle": "approve"}, {"label": "Reject", "sourceHandle": "reject"}]
FIELDS = [
    {"key": "amount", "label": "Amount", "type": "number", "default": "600", "options": []},
    {"key": "note", "label": "Note", "type": "text", "default": "", "options": []},
]


@pytest.fixture
def world(pg_conn):
    """Route the service's transactions to ``pg_conn``; record events, notifications and enqueues.

    ``open`` counts the write transactions in progress, so a test can tell whether something happened
    before or after the commit.
    """
    state: dict = {"events": [], "notes": [], "enqueued": [], "tool_resumed": [], "open": 0}

    @contextmanager
    def _session():
        state["open"] += 1
        try:
            yield pg_conn
        finally:
            state["open"] -= 1

    @contextmanager
    def _readonly():
        yield pg_conn

    def _event(user, kind, payload, scope=None):
        state["events"].append({"user": user, "kind": kind, "payload": payload, "open": state["open"]})

    def _note(**kw):
        state["notes"].append({**kw, "open": state["open"]})

    def _delay(run_id, request_id):
        state["enqueued"].append({"run_id": run_id, "request_id": request_id, "open": state["open"]})

    def _tool_delay(request_id):
        state["tool_resumed"].append({"request_id": request_id, "open": state["open"]})

    with patch.object(service, "db_session", _session), patch.object(service, "db_readonly", _readonly), \
            patch.object(notices, "db_readonly", _readonly), patch.object(notices, "publish_user_event", _event), \
            patch.object(notices, "notify_user", _note), \
            patch("docsgpt.api.user.tasks.resume_workflow_run.apply_async", lambda args, **kw: _delay(*args)), \
            patch("docsgpt.api.user.tasks.resume_tool_request.apply_async", lambda args, **kw: _tool_delay(*args)):
        yield state


def _seed_team(conn) -> dict:
    row = TeamsRepository(conn).create(name="Refunds", slug=f"r-{uuid.uuid4().hex[:6]}", owner_id="olga")
    members = TeamMembersRepository(conn)
    for user, role in (("olga", "team_admin"), ("ann", "team_admin"), ("julia", "team_editor")):
        members.add_member(row["id"], user, role=role)
    conn.execute(
        text(
            "INSERT INTO users (user_id, email) VALUES ('ann', 'ann@example.com') "
            "ON CONFLICT (user_id) DO UPDATE SET email = EXCLUDED.email"
        )
    )
    tid = str(row["id"])
    return {"id": tid, "owner": f"__team__{tid}"}


@pytest.fixture
def team(pg_conn) -> dict:
    return _seed_team(pg_conn)


def _run(conn, team, *, chat: bool = True) -> dict:
    workflow = WorkflowsRepository(conn).create(team["owner"], "Refund flow", created_by="julia")
    agent = AgentsRepository(conn).create(
        team["owner"], "Refund Desk", "published", agent_type="workflow", workflow_id=str(workflow["id"])
    )
    run = WorkflowRunsRepository(conn).create(str(workflow["id"]), "julia", "running")
    conversation = None
    if chat:
        conversation = conn.execute(
            text("INSERT INTO conversations (user_id, team_id) VALUES ('julia', CAST(:t AS uuid)) RETURNING id"),
            {"t": team["id"]},
        ).scalar()
    return {"run_id": str(run["id"]), "agent_id": str(agent["id"]),
            "conversation_id": str(conversation) if conversation else None}


def _ask(team, run, **overrides) -> dict:
    values = {
        "kind": "step",
        "owner_id": team["owner"],
        "title": "Approve refund over 500",
        "message": "Refund 600 to Ada.",
        "answers": ANSWERS,
        "fields": FIELDS,
        "ask": {"mode": "roles", "role": "admin"},
        "wait": "1d",
        "trigger": "app",
        "starter_id": "julia",
        "workflow_run_id": run["run_id"],
        "node_id": "ask",
        "conversation_id": run["conversation_id"],
        "agent_id": run["agent_id"],
        **overrides,
    }
    return service.create_request(**values)


def _audit(conn, event: str) -> list[dict]:
    rows = conn.execute(
        text("SELECT actor_id, metadata FROM auth_events WHERE event = :e ORDER BY created_at"), {"e": event}
    ).fetchall()
    return [{"actor": r[0], "metadata": r[1]} for r in rows]


def _fresh(world, request):
    """Forget what creating the request sent."""
    world["events"].clear()
    world["notes"].clear()
    world["enqueued"].clear()
    world["tool_resumed"].clear()
    return request


@pytest.mark.unit
def test_request_events_are_in_the_safety_category():
    from docsgpt.audit_events import category_for

    for event in ("request.created", "request.answered", "request.expired", "request.cancelled"):
        assert category_for(event) == "safety"


class TestCreatedAudit:
    def test_creation_is_audited_without_the_message(self, pg_conn, team, world):
        request = _ask(team, _run(pg_conn, team))
        (row,) = _audit(pg_conn, "request.created")
        assert row["actor"] == "julia"
        meta = row["metadata"]
        assert meta["request_id"] == request["id"]
        assert meta["kind"] == "step" and meta["team_id"] == team["id"]
        assert meta["asked_user_ids"] == ["ann", "olga"]
        assert meta["source"]["name"] == "Refund Desk"
        assert "message" not in meta and "Refund 600" not in str(meta)

    def test_a_run_nobody_started_is_created_by_the_system(self, pg_conn, team, world):
        _ask(team, _run(pg_conn, team, chat=False), starter_id=None, trigger="webhook")
        (row,) = _audit(pg_conn, "request.created")
        assert row["actor"] == "system:webhook"


class TestAnswer:
    def test_the_first_answer_is_recorded_then_told_and_the_run_resumed_after_the_commit(self, pg_conn, team, world):
        run = _run(pg_conn, team)
        request = _fresh(world, _ask(team, run))

        outcome = service.answer_request(
            request["id"], "ann", answer="approve", comment="  Duplicate confirmed. ", field_values={"amount": "550"}
        )

        assert outcome.error is None
        assert outcome.request["status"] == "answered"
        assert outcome.request["answer"] == {"id": "approve", "label": "Approve", "is_first": True}
        assert outcome.request["answered_by"] == {"user_id": "ann", "label": "ann@example.com"}
        assert outcome.request["field_values"] == {"amount": 550, "note": None}
        assert outcome.request["comment"] == "Duplicate confirmed."
        assert outcome.request["ask"] == {"mode": "roles", "role": "admin"}
        assert world["enqueued"] == [{"run_id": run["run_id"], "request_id": request["id"], "open": 0}]
        answered = [e for e in world["events"] if e["kind"] == "request.answered"]
        assert {e["user"] for e in answered} == {"ann", "olga", "julia"}
        assert all(e["open"] == 0 for e in answered)
        assert answered[0]["payload"]["answered_by"]["user_id"] == "ann"

    def test_the_audit_names_the_answer_but_never_the_comment(self, pg_conn, team, world):
        request = _fresh(world, _ask(team, _run(pg_conn, team)))
        service.answer_request(request["id"], "ann", answer="reject", comment="Not a duplicate, secret-ish")
        (row,) = _audit(pg_conn, "request.answered")
        assert row["actor"] == "ann"
        assert row["metadata"]["answer"] == "reject"
        assert row["metadata"]["request_id"] == request["id"]
        assert "secret-ish" not in str(row["metadata"])

    def test_the_second_answer_loses_and_sees_who_answered(self, pg_conn, team, world):
        request = _fresh(world, _ask(team, _run(pg_conn, team)))
        service.answer_request(request["id"], "ann", answer="approve")
        world["enqueued"].clear()

        outcome = service.answer_request(request["id"], "olga", answer="reject")

        assert outcome.error == "already_answered"
        assert outcome.request["answered_by"]["user_id"] == "ann"
        assert outcome.request["answer"]["id"] == "approve"
        assert world["enqueued"] == []

    def test_a_person_who_lost_the_role_may_not_answer(self, pg_conn, team, world):
        request = _fresh(world, _ask(team, _run(pg_conn, team)))
        pg_conn.execute(
            text("UPDATE team_members SET role = 'team_editor' WHERE user_id = 'ann' AND team_id = CAST(:t AS uuid)"),
            {"t": team["id"]},
        )
        outcome = service.answer_request(request["id"], "ann", answer="approve")
        assert outcome.error == "not_allowed"
        assert outcome.request["you"]["can_answer"] is False
        assert PersonRequestsRepository(pg_conn).get(request["id"])["status"] == "open"
        assert world["enqueued"] == [] and world["events"] == []

    def test_someone_who_left_the_team_does_not_see_it(self, pg_conn, team, world):
        request = _fresh(world, _ask(team, _run(pg_conn, team)))
        pg_conn.execute(
            text("DELETE FROM team_members WHERE user_id = 'ann' AND team_id = CAST(:t AS uuid)"), {"t": team["id"]}
        )
        assert service.answer_request(request["id"], "ann", answer="approve").error == "not_found"

    def test_someone_removed_while_answering_does_not_see_it(self, pg_conn, team, world):
        """A removal that commits after the first read but before the lock hides the request, as before it."""
        request = _fresh(world, _ask(team, _run(pg_conn, team)))
        real_lock = service.lock_answer_rights

        def removed_then_lock(conn, req, user_id):
            pg_conn.execute(
                text("DELETE FROM team_members WHERE user_id = 'ann' AND team_id = CAST(:t AS uuid)"),
                {"t": team["id"]},
            )
            return real_lock(conn, req, user_id)

        with patch.object(service, "lock_answer_rights", removed_then_lock):
            outcome = service.answer_request(request["id"], "ann", answer="approve")

        assert (outcome.error, outcome.request) == ("not_found", None)
        assert PersonRequestsRepository(pg_conn).get(request["id"])["status"] == "open"
        assert world["enqueued"] == [] and world["events"] == []

    def test_the_starter_of_a_shared_personal_agent_may_not_answer_once_it_is_unshared(self, pg_conn, world):
        from docsgpt.storage.db.repositories.team_resource_grants import TeamResourceGrantsRepository

        ops = str(TeamsRepository(pg_conn).create(name="Ops", slug=f"o-{uuid.uuid4().hex[:6]}", owner_id="alice")["id"])
        TeamMembersRepository(pg_conn).add_member(ops, "bob", role="team_viewer")
        workflow = WorkflowsRepository(pg_conn).create("alice", "Refund flow")
        agent = str(
            AgentsRepository(pg_conn).create(
                "alice", "Refund Desk", "published", agent_type="workflow", workflow_id=str(workflow["id"])
            )["id"]
        )
        TeamResourceGrantsRepository(pg_conn).grant(ops, "agent", agent, "alice", "alice")
        run = {"run_id": str(WorkflowRunsRepository(pg_conn).create(str(workflow["id"]), "alice", "running")["id"]),
               "agent_id": agent, "conversation_id": None}
        request = _fresh(world, _ask({"owner": "alice"}, run, ask={"mode": "starter"}, starter_id="bob"))
        assert request["asked_user_ids"] == ["bob"]
        TeamResourceGrantsRepository(pg_conn).revoke(ops, "agent", agent)

        outcome = service.answer_request(request["id"], "bob", answer="approve")

        assert outcome.error == "not_allowed"
        assert outcome.request["you"]["can_answer"] is False
        assert PersonRequestsRepository(pg_conn).get(request["id"])["status"] == "open"
        assert world["enqueued"] == [] and world["events"] == []

    def test_the_starter_who_is_not_asked_may_not_answer(self, pg_conn, team, world):
        request = _fresh(world, _ask(team, _run(pg_conn, team)))
        assert service.answer_request(request["id"], "julia", answer="approve").error == "not_allowed"

    def test_an_outsider_and_an_unknown_id_read_as_not_found(self, pg_conn, team, world):
        request = _fresh(world, _ask(team, _run(pg_conn, team)))
        assert service.answer_request(request["id"], "zed", answer="approve").error == "not_found"
        assert service.answer_request(str(uuid.uuid4()), "ann", answer="approve").error == "not_found"
        assert service.answer_request("nope", "ann", answer="approve").error == "not_found"

    def test_an_answer_after_the_deadline_is_refused_as_expired(self, pg_conn, team, world):
        past = datetime.now(timezone.utc) - timedelta(days=2)
        request = _fresh(world, _ask(team, _run(pg_conn, team), now=past))
        outcome = service.answer_request(request["id"], "ann", answer="approve")
        assert outcome.error == "expired"
        # The sweep settles it; the answer left it alone.
        assert PersonRequestsRepository(pg_conn).get(request["id"])["status"] == "open"
        assert world["enqueued"] == []

    def test_an_unknown_answer_id_is_refused(self, pg_conn, team, world):
        request = _fresh(world, _ask(team, _run(pg_conn, team)))
        for bad in ("maybe", "no_answer", "", None, 3):
            assert service.answer_request(request["id"], "ann", answer=bad).error == "bad_answer"
        assert PersonRequestsRepository(pg_conn).get(request["id"])["status"] == "open"

    def test_bad_field_values_are_refused_with_each_problem(self, pg_conn, team, world):
        request = _fresh(world, _ask(team, _run(pg_conn, team)))
        outcome = service.answer_request(
            request["id"], "ann", answer="approve", field_values={"amount": "lots", "colour": "red"}
        )
        assert outcome.error == "bad_field_values"
        assert "Unknown field: colour" in outcome.field_errors
        assert "Amount must be a number" in outcome.field_errors
        outcome = service.answer_request(request["id"], "ann", answer="approve", field_values=["x"])
        assert outcome.error == "bad_field_values"
        assert PersonRequestsRepository(pg_conn).get(request["id"])["status"] == "open"

    def test_a_long_comment_is_refused(self, pg_conn, team, world):
        request = _fresh(world, _ask(team, _run(pg_conn, team)))
        outcome = service.answer_request(request["id"], "ann", answer="approve", comment="x" * 4001)
        assert outcome.error == "comment_too_long"
        assert service.answer_request(request["id"], "ann", answer="approve", comment=5).error == "bad_request"

    def test_a_tool_request_resumes_its_paused_run_not_a_workflow_run(self, pg_conn, world):
        request = _fresh(world, service.create_request(
            kind="tool", owner_id="alice", title="Send email", message="", answers=ANSWERS,
            ask={"mode": "starter"}, wait=None, trigger="schedule", starter_id="alice",
            details={"tool": "gmail", "action": "send", "call_id": "c1"},
        ))
        outcome = service.answer_request(request["id"], "alice", answer="approve")
        assert outcome.error is None
        assert world["enqueued"] == []
        assert world["tool_resumed"] == [{"request_id": request["id"], "open": 0}]
        assert [e["kind"] for e in world["events"]] == ["request.answered"]


class TestAnswerNotifications:
    def test_a_chat_run_notifies_nobody_the_new_message_does(self, pg_conn, team, world):
        request = _fresh(world, _ask(team, _run(pg_conn, team)))
        service.answer_request(request["id"], "ann", answer="approve")
        assert world["notes"] == []

    def test_a_run_without_a_chat_tells_the_starter_who_was_not_the_one_answering(self, pg_conn, team, world):
        request = _fresh(world, _ask(team, _run(pg_conn, team, chat=False)))
        service.answer_request(request["id"], "ann", answer="approve")
        (note,) = world["notes"]
        assert note["user_id"] == "julia"
        assert note["kind"] == "request_answered"
        assert note["title"] == "Approve refund over 500"
        assert note["body"] == "Approve · ann@example.com"
        assert note["url"] == f"/activity?request={request['id']}"
        assert note["request_id"] == request["id"]
        assert note["conversation_id"] is None
        assert note["open"] == 0

    def test_a_starter_who_answers_is_not_told_their_own_answer(self, pg_conn, team, world):
        request = _fresh(world, _ask(team, _run(pg_conn, team, chat=False), ask={"mode": "starter"}))
        service.answer_request(request["id"], "julia", answer="approve")
        assert world["notes"] == []


class TestCancel:
    def test_the_starter_cancels_an_open_request(self, pg_conn, team, world):
        run = _run(pg_conn, team)
        request = _fresh(world, _ask(team, run))
        outcome = service.cancel_request(request["id"], "julia")
        assert outcome.error is None
        assert outcome.request["status"] == "cancelled"
        assert world["enqueued"] == [{"run_id": run["run_id"], "request_id": request["id"], "open": 0}]
        cancelled = [e for e in world["events"] if e["kind"] == "request.cancelled"]
        assert {e["user"] for e in cancelled} == {"ann", "olga", "julia"}
        assert all(e["open"] == 0 for e in cancelled)
        assert world["notes"] == []
        (row,) = _audit(pg_conn, "request.cancelled")
        assert row["actor"] == "julia" and row["metadata"]["request_id"] == request["id"]

    def test_only_the_starter_may_cancel(self, pg_conn, team, world):
        request = _fresh(world, _ask(team, _run(pg_conn, team)))
        assert service.cancel_request(request["id"], "ann").error == "not_starter"
        assert service.cancel_request(request["id"], "zed").error == "not_found"
        assert PersonRequestsRepository(pg_conn).get(request["id"])["status"] == "open"
        assert world["enqueued"] == []

    def test_only_while_open(self, pg_conn, team, world):
        request = _fresh(world, _ask(team, _run(pg_conn, team)))
        service.answer_request(request["id"], "ann", answer="approve")
        world["enqueued"].clear()
        outcome = service.cancel_request(request["id"], "julia")
        assert outcome.error == "already_answered"
        assert outcome.request["status"] == "answered"
        assert world["enqueued"] == []

    def test_not_after_the_deadline(self, pg_conn, team, world):
        past = datetime.now(timezone.utc) - timedelta(days=2)
        request = _fresh(world, _ask(team, _run(pg_conn, team), now=past))
        outcome = service.cancel_request(request["id"], "julia")
        assert outcome.error == "expired"
        assert outcome.request["you"]["can_cancel"] is False


class TestExpire:
    def test_overdue_requests_expire_then_are_told_and_resumed(self, pg_conn, team, world):
        past = datetime.now(timezone.utc) - timedelta(days=2)
        overdue_run = _run(pg_conn, team, chat=False)
        overdue = _ask(team, overdue_run, now=past)
        current = _ask(team, _run(pg_conn, team))
        tool = service.create_request(
            kind="tool", owner_id="alice", title="Send email", message="", answers=ANSWERS,
            ask={"mode": "starter"}, wait="1h", trigger="schedule", starter_id="alice", now=past,
        )
        _fresh(world, None)

        expired = service.expire_overdue_requests()

        assert sorted(r["id"] for r in expired) == sorted([overdue["id"], tool["id"]])
        assert PersonRequestsRepository(pg_conn).get(current["id"])["status"] == "open"
        # Only the step request resumes a run, after the commit.
        assert world["enqueued"] == [{"run_id": overdue_run["run_id"], "request_id": overdue["id"], "open": 0}]
        events = [e for e in world["events"] if e["kind"] == "request.expired"]
        assert {e["user"] for e in events} == {"ann", "olga", "julia", "alice"}
        assert all(e["open"] == 0 for e in events)
        audited = _audit(pg_conn, "request.expired")
        assert {r["metadata"]["request_id"] for r in audited} == {overdue["id"], tool["id"]}
        assert {r["actor"] for r in audited} == {"system:expiry"}

    def test_the_starter_of_a_run_without_a_chat_is_told(self, pg_conn, team, world):
        past = datetime.now(timezone.utc) - timedelta(days=2)
        request = _ask(team, _run(pg_conn, team, chat=False), now=past)
        chat = _ask(team, _run(pg_conn, team), now=past)
        _fresh(world, None)
        service.expire_overdue_requests()
        assert [(n["user_id"], n["kind"]) for n in world["notes"]] == [("julia", "request_expired")]
        assert world["notes"][0]["url"] == f"/activity?request={request['id']}"
        assert world["notes"][0]["request_id"] == request["id"]
        assert chat["id"] not in world["notes"][0]["url"]

    def test_one_notice_that_cannot_be_read_leaves_the_rest_of_the_batch_told(self, pg_conn, team, world):
        past = datetime.now(timezone.utc) - timedelta(days=2)
        broken = _ask(team, _run(pg_conn, team), now=past)
        fine = _ask(team, _run(pg_conn, team), now=past)
        _fresh(world, None)
        read = service.event_payload

        def _payload(conn, request):
            if str(request["id"]) == broken["id"]:
                raise RuntimeError("names unreadable")
            return read(conn, request)

        with patch.object(service, "event_payload", _payload):
            expired = service.expire_overdue_requests()

        assert sorted(r["id"] for r in expired) == sorted([broken["id"], fine["id"]])
        told = {e["payload"]["request_id"] for e in world["events"] if e["kind"] == "request.expired"}
        assert told == {fine["id"]}
        assert {r["metadata"]["request_id"] for r in _audit(pg_conn, "request.expired")} == {broken["id"], fine["id"]}
        assert sorted(e["request_id"] for e in world["enqueued"]) == sorted([broken["id"], fine["id"]])

    def test_a_bounded_batch(self, pg_conn, team, world):
        past = datetime.now(timezone.utc) - timedelta(days=2)
        for _ in range(3):
            _ask(team, _run(pg_conn, team), now=past)
        assert len(service.expire_overdue_requests(limit=2)) == 2
        assert len(service.expire_overdue_requests(limit=2)) == 1
        assert service.expire_overdue_requests(limit=2) == []


# --- Races, on real transactions --------------------------------------------------------------------------


#: The app engine's statement timeout in the race tests: shorter than ``_race``'s join, so a statement stuck on a
#: lock fails the test with an error instead of leaving its thread running past it.
_RACE_STATEMENT_TIMEOUT_MS = 10_000
_RACE_JOIN_SECONDS = 30


@pytest.fixture
def committed(pg_engine):
    """Real transactions (``db_session`` commits), with events, notifications and enqueues recorded.

    Each enqueue reads the request on a connection of its own: a resume enqueued before the settling
    transaction committed would find it still open. Those are failed at teardown (``_resume`` swallows
    anything raised inside the enqueue).
    """
    from docsgpt.storage.db import engine as engine_module

    state: dict = {"events": [], "notes": [], "enqueued": [], "tool_resumed": [], "unsettled_at_enqueue": []}
    lock = threading.Lock()

    def _event(user, kind, payload, scope=None):
        with lock:
            state["events"].append((user, kind))

    def _settled(request_id):
        with pg_engine.connect() as conn:
            status = PersonRequestsRepository(conn).get(request_id)["status"]
        if status == "open":
            with lock:
                state["unsettled_at_enqueue"].append(request_id)

    def _delay(run_id, request_id):
        _settled(request_id)
        with lock:
            state["enqueued"].append((run_id, request_id))

    def _tool_delay(request_id):
        _settled(request_id)
        with lock:
            state["tool_resumed"].append(request_id)

    with patch.object(engine_module, "STATEMENT_TIMEOUT_MS", _RACE_STATEMENT_TIMEOUT_MS), \
            patch.object(notices, "publish_user_event", _event), \
            patch.object(notices, "notify_user", lambda **kw: state["notes"].append(kw)), \
            patch("docsgpt.api.user.tasks.resume_workflow_run.apply_async", lambda args, **kw: _delay(*args)), \
            patch("docsgpt.api.user.tasks.resume_tool_request.apply_async", lambda args, **kw: _tool_delay(*args)):
        engine_module.get_engine()  # bind the app engine before any thread does
        yield state
    assert state["unsettled_at_enqueue"] == [], "a resume was enqueued before its request was settled"


def _race(*calls):
    """Run the calls at the same moment, each on its own thread; return their results in order."""
    barrier = threading.Barrier(len(calls))
    results: list = [None] * len(calls)
    errors: list = []

    def _go(i, fn):
        try:
            barrier.wait(timeout=10)
            results[i] = fn()
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=_go, args=(i, fn)) for i, fn in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=_RACE_JOIN_SECONDS)
    assert not any(t.is_alive() for t in threads), "a racing call is still running"
    assert not errors, errors
    return results


@pytest.mark.fresh_db
class TestRaces:
    def test_two_people_answer_at_once_one_wins(self, pg_engine, committed):
        with pg_engine.begin() as conn:
            team = _seed_team(conn)
            run = _run(conn, team)
        request = _ask(team, run)

        first, second = _race(
            lambda: service.answer_request(request["id"], "ann", answer="approve"),
            lambda: service.answer_request(request["id"], "olga", answer="reject"),
        )

        outcomes = sorted([first, second], key=lambda o: o.error or "")
        won, lost = outcomes
        assert won.error is None and lost.error == "already_answered"
        assert lost.request["answered_by"]["user_id"] == won.request["answered_by"]["user_id"]
        assert committed["enqueued"] == [(run["run_id"], request["id"])]
        with pg_engine.connect() as conn:
            assert len(_audit(conn, "request.answered")) == 1

    def test_two_sweeps_expire_each_request_once(self, pg_engine, committed):
        past = datetime.now(timezone.utc) - timedelta(days=2)
        with pg_engine.begin() as conn:
            team = _seed_team(conn)
            runs = [_run(conn, team) for _ in range(6)]
        requests = [_ask(team, run, now=past) for run in runs]

        first, second = _race(service.expire_overdue_requests, service.expire_overdue_requests)

        ids = [r["id"] for r in first] + [r["id"] for r in second]
        assert sorted(ids) == sorted(r["id"] for r in requests)
        assert sorted(committed["enqueued"]) == sorted((run["run_id"], r["id"]) for run, r in zip(runs, requests))
        with pg_engine.connect() as conn:
            assert len(_audit(conn, "request.expired")) == 6

    def test_an_answer_and_the_sweep_at_the_deadline_settle_once(self, pg_engine, committed):
        with pg_engine.begin() as conn:
            team = _seed_team(conn)
            run = _run(conn, team)
        request = _ask(team, run)
        deadline = datetime.fromisoformat(request["deadline"])

        answered, expired = _race(
            lambda: service.answer_request(request["id"], "ann", answer="approve",
                                           now=deadline - timedelta(seconds=1)),
            lambda: service.expire_overdue_requests(now=deadline),
        )

        settled = (answered.error is None) + len(expired)
        assert settled == 1
        assert committed["enqueued"] == [(run["run_id"], request["id"])]

    def _answer_while(self, pg_engine, change: str, params: dict, request_id: str, user_id: str):
        """Answer while ``change`` is written but not yet committed; return the outcome once it commits."""
        result: dict = {}
        with pg_engine.connect() as writer, pg_engine.connect() as watcher:
            tx = writer.begin()
            writer.execute(text(change), params)
            thread = threading.Thread(
                target=lambda: result.update(outcome=service.answer_request(request_id, user_id, answer="approve"))
            )
            thread.start()
            # Until the answer waits on the change's lock (or, unlocked, has already finished).
            for _ in range(500):
                if not thread.is_alive() or watcher.execute(
                    text("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                         "AND datname = current_database()")
                ).scalar():
                    break
                time.sleep(0.01)
            tx.commit()
            thread.join(timeout=10)
        assert not thread.is_alive()
        return result["outcome"]

    @pytest.mark.parametrize(
        "change, error",
        [
            (
                "UPDATE team_members SET role = 'team_viewer' WHERE user_id = 'ann' AND team_id = CAST(:t AS uuid)",
                "not_allowed",
            ),
            # Removed, they may no longer read it either: it reads as not found, with no detail.
            ("DELETE FROM team_members WHERE user_id = 'ann' AND team_id = CAST(:t AS uuid)", "not_found"),
        ],
        ids=["demoted", "removed"],
    )
    def test_a_demotion_or_removal_in_flight_is_not_outrun_by_the_answer(self, pg_engine, committed, change, error):
        with pg_engine.begin() as conn:
            team = _seed_team(conn)
            run = _run(conn, team)
        request = _ask(team, run)

        outcome = self._answer_while(pg_engine, change, {"t": team["id"]}, request["id"], "ann")

        assert outcome.error == error
        with pg_engine.connect() as conn:
            assert PersonRequestsRepository(conn).get(request["id"])["status"] == "open"
        assert committed["enqueued"] == []

    def test_an_unshare_in_flight_is_not_outrun_by_the_starters_answer(self, pg_engine, committed):
        from docsgpt.storage.db.repositories.team_resource_grants import TeamResourceGrantsRepository

        with pg_engine.begin() as conn:
            ops = str(TeamsRepository(conn).create(name="Ops", slug=f"o-{uuid.uuid4().hex[:6]}", owner_id="alice")["id"])
            TeamMembersRepository(conn).add_member(ops, "bob", role="team_viewer")
            workflow = WorkflowsRepository(conn).create("alice", "Refund flow")
            agent = str(
                AgentsRepository(conn).create(
                    "alice", "Refund Desk", "published", agent_type="workflow", workflow_id=str(workflow["id"])
                )["id"]
            )
            TeamResourceGrantsRepository(conn).grant(ops, "agent", agent, "alice", "alice")
            run = {"run_id": str(WorkflowRunsRepository(conn).create(str(workflow["id"]), "alice", "running")["id"]),
                   "agent_id": agent, "conversation_id": None}
        request = _ask({"owner": "alice"}, run, ask={"mode": "starter"}, starter_id="bob")

        outcome = self._answer_while(
            pg_engine,
            "DELETE FROM team_resource_grants WHERE team_id = CAST(:t AS uuid) AND resource_id = CAST(:a AS uuid)",
            {"t": ops, "a": agent},
            request["id"],
            "bob",
        )

        assert outcome.error == "not_allowed"
        with pg_engine.connect() as conn:
            assert PersonRequestsRepository(conn).get(request["id"])["status"] == "open"

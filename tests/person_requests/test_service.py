"""Making a request end to end: resolve, insert, events and notifications; then the detail each person sees."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from docsgpt.person_requests import notices, service
from docsgpt.person_requests.serialize import serialize_request
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.person_requests import PersonRequestsRepository
from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
from docsgpt.storage.db.repositories.teams import TeamsRepository
from docsgpt.storage.db.repositories.workflow_runs import WorkflowRunsRepository
from docsgpt.storage.db.repositories.workflows import WorkflowsRepository

NOW = datetime.now(timezone.utc).replace(microsecond=0)
ANSWERS = [{"label": "Approve", "sourceHandle": "approve"}, {"label": "Reject", "sourceHandle": "reject"}]


@pytest.fixture
def sent(pg_conn):
    """Route the module's transactions to ``pg_conn`` and record events and notifications."""
    events: list = []
    notes: list = []

    @contextmanager
    def _conn():
        yield pg_conn

    with patch.object(service, "db_session", _conn), patch.object(notices, "db_readonly", _conn), patch.object(
        notices,
        "publish_user_event",
        lambda user, kind, payload, scope=None: events.append((user, kind, payload, scope)),
    ), patch.object(notices, "notify_user", lambda **kw: notes.append(kw)):
        yield {"events": events, "notes": notes}


@pytest.fixture
def team(pg_conn) -> dict:
    row = TeamsRepository(pg_conn).create(name="Refunds", slug=f"r-{uuid.uuid4().hex[:6]}", owner_id="olga")
    members = TeamMembersRepository(pg_conn)
    for user, role in (("olga", "team_admin"), ("ann", "team_admin"), ("julia", "team_editor")):
        members.add_member(row["id"], user, role=role)
    pg_conn.execute(
        text(
            "INSERT INTO users (user_id, email) VALUES ('ann', 'ann@example.com') "
            "ON CONFLICT (user_id) DO UPDATE SET email = EXCLUDED.email"
        )
    )
    tid = str(row["id"])
    return {"id": tid, "owner": f"__team__{tid}"}


def _team_run(conn, team) -> tuple[str, str, str]:
    workflow = WorkflowsRepository(conn).create(team["owner"], "Refund flow", created_by="julia")
    agent = AgentsRepository(conn).create(
        team["owner"], "Refund Desk", "published", agent_type="workflow", workflow_id=str(workflow["id"])
    )
    run = WorkflowRunsRepository(conn).create(str(workflow["id"]), "julia", "running")
    conversation = conn.execute(
        text("INSERT INTO conversations (user_id, team_id) VALUES ('julia', CAST(:t AS uuid)) RETURNING id"),
        {"t": team["id"]},
    ).scalar()
    return str(run["id"]), str(agent["id"]), str(conversation)


def _step(team, run_id, agent_id, conversation_id, **overrides) -> dict:
    values = {
        "kind": "step",
        "owner_id": team["owner"],
        "title": "Approve refund over 500",
        "message": "Refund 600 to Ada.",
        "answers": ANSWERS,
        "fields": [{"key": "amount", "label": "Amount", "type": "number", "default": "600", "options": []}],
        "ask": {"mode": "roles", "role": "admin", "people": []},
        "wait": "1d",
        "trigger": "app",
        "starter_id": "julia",
        "workflow_run_id": run_id,
        "node_id": "ask",
        "conversation_id": conversation_id,
        "agent_id": agent_id,
        "now": NOW,
        **overrides,
    }
    return service.create_request(**values)


class TestCreateRequest:
    def test_inserts_the_resolved_request_with_its_deadline(self, pg_conn, team, sent):
        run_id, agent_id, conversation_id = _team_run(pg_conn, team)
        request = _step(team, run_id, agent_id, conversation_id)
        assert request["status"] == "open"
        assert request["team_id"] == team["id"]
        assert request["asked_user_ids"] == ["ann", "olga"]
        assert request["ask"] == {"mode": "roles", "role": "admin", "configured_mode": "roles"}
        assert datetime.fromisoformat(request["deadline"]) == NOW + timedelta(days=1)
        assert request["fields"][0] == {"key": "amount", "label": "Amount", "type": "number", "default": "600",
                                        "options": []}
        assert PersonRequestsRepository(pg_conn).open_for_run(run_id)["id"] == request["id"]

    def test_tells_the_asked_and_the_starter_and_notifies_only_the_asked(self, pg_conn, team, sent):
        run_id, agent_id, conversation_id = _team_run(pg_conn, team)
        request = _step(team, run_id, agent_id, conversation_id)

        by_person = {user: payload for user, kind, payload, _ in sent["events"] if kind == "request.created"}
        assert set(by_person) == {"ann", "olga", "julia"}
        payload = by_person["ann"]
        assert payload["request_id"] == request["id"]
        assert payload["you_are_asked"] is True
        assert payload["workspace"] == {"id": team["id"], "name": "Refunds"}
        assert payload["source"]["kind"] == "workflow" and payload["source"]["name"] == "Refund Desk"
        assert payload["starter"] == {"user_id": "julia", "label": "julia"}
        assert payload["status"] == "open" and payload["deadline"] == request["deadline"]
        # Run and chat ids reach the starter only.
        assert "workflow_run_id" not in payload and "conversation_id" not in payload
        assert by_person["julia"]["you_are_asked"] is False
        assert by_person["julia"]["workflow_run_id"] == run_id
        assert all(scope == {"kind": "person_request", "id": request["id"]} for *_, scope in sent["events"])

        assert sorted(n["user_id"] for n in sent["notes"]) == ["ann", "olga"]
        note = sent["notes"][0]
        assert note["kind"] == "request"
        assert note["conversation_id"] is None
        assert note["url"] == f"/activity?request={request['id']}"
        assert note["body"] == "Refunds · Refund Desk"
        assert all(n["request_id"] == request["id"] for n in sent["notes"])

    def test_a_starter_who_is_asked_is_pointed_at_their_chat(self, pg_conn, team, sent):
        run_id, agent_id, conversation_id = _team_run(pg_conn, team)
        _step(team, run_id, agent_id, conversation_id, ask={"mode": "starter"})
        assert [n["user_id"] for n in sent["notes"]] == ["julia"]
        assert sent["notes"][0]["conversation_id"] == conversation_id
        assert sent["notes"][0]["url"] == f"/c/{conversation_id}"

    def test_never_addresses_the_team_principal(self, pg_conn, team, sent):
        run_id, agent_id, _ = _team_run(pg_conn, team)
        _step(team, run_id, agent_id, None, starter_id=None, trigger="webhook")
        recipients = {user for user, *_ in sent["events"]} | {n["user_id"] for n in sent["notes"]}
        assert recipients == {"ann", "olga"}

    def test_a_run_waits_on_one_request_at_a_time(self, pg_conn, team, sent):
        run_id, agent_id, conversation_id = _team_run(pg_conn, team)
        _step(team, run_id, agent_id, conversation_id)
        with pytest.raises(IntegrityError):
            with pg_conn.begin_nested():
                _step(team, run_id, agent_id, conversation_id)

    def test_an_unknown_wait_is_refused_before_anything_is_written(self, pg_conn, team, sent):
        run_id, agent_id, conversation_id = _team_run(pg_conn, team)
        with pytest.raises(ValueError):
            _step(team, run_id, agent_id, conversation_id, wait="2d")
        assert sent["events"] == []

    def test_a_committed_request_is_returned_though_announcing_it_fails(self, pg_conn, team, sent):
        """The caller must not treat a committed request as never made (a run would stop waiting on it)."""
        run_id, agent_id, conversation_id = _team_run(pg_conn, team)
        with patch.object(service, "announce_created", side_effect=RuntimeError("redis down")):
            request = _step(team, run_id, agent_id, conversation_id)
        assert PersonRequestsRepository(pg_conn).open_for_run(run_id)["id"] == request["id"]

    def test_a_request_answered_before_it_is_announced_is_not_announced(self, pg_conn, team, sent):
        run_id, agent_id, conversation_id = _team_run(pg_conn, team)
        with patch.object(service, "announce_created"):
            request = _step(team, run_id, agent_id, conversation_id)
        payload = notices.event_payload(pg_conn, request)
        assert PersonRequestsRepository(pg_conn).claim_answer(request["id"], "ann", answer="approve", now=NOW).won

        notices.announce_created(request, payload)

        assert sent["events"] == [] and sent["notes"] == []

    def test_nobody_is_notified_once_the_request_was_answered(self, pg_conn, team, sent):
        run_id, agent_id, conversation_id = _team_run(pg_conn, team)
        notes: list = []

        def _notify(**kw):
            # The first person notified answers at once; the second is not told about an open request.
            notes.append(kw)
            PersonRequestsRepository(pg_conn).claim_answer(kw["request_id"], kw["user_id"], answer="approve", now=NOW)

        with patch.object(notices, "notify_user", _notify):
            _step(team, run_id, agent_id, conversation_id)
        assert len(notes) == 1

    def test_personal_tool_request(self, pg_conn, sent):
        request = service.create_request(
            kind="tool", owner_id="alice", title="Send email", message="", answers=ANSWERS,
            ask={"mode": "starter"}, wait=None, trigger="schedule", starter_id="alice",
            details={"tool": "gmail", "action": "send", "arguments": {"to": "x@example.com"}, "call_id": "c1"},
        )
        assert request["team_id"] is None and request["owner_id"] == "alice"
        assert request["details"]["call_id"] == "c1"
        assert sent["events"][0][2]["workspace"] == {"id": None, "name": "Personal"}
        assert sent["events"][0][2]["source"]["kind"] == "agent"


class TestOwnerMovedMeanwhile:
    """A run started before its agent moved workspace makes no request after the move: it asks nobody."""

    @staticmethod
    def _move(conn, table: str, row_id: str, owner: str) -> None:
        conn.execute(text(f"UPDATE {table} SET user_id = :o WHERE id = CAST(:id AS uuid)"), {"o": owner, "id": row_id})

    def test_a_step_request_of_a_moved_agent_or_workflow_is_refused(self, pg_conn, team, sent):
        run_id, agent_id, conversation_id = _team_run(pg_conn, team)
        self._move(pg_conn, "agents", agent_id, "julia")
        with pytest.raises(service.RequestOwnerMoved):
            _step(team, run_id, agent_id, conversation_id)
        # The builder's Preview names no agent: the run's workflow tells.
        workflow_id = pg_conn.execute(
            text("SELECT workflow_id FROM workflow_runs WHERE id = CAST(:id AS uuid)"), {"id": run_id}
        ).scalar()
        self._move(pg_conn, "workflows", str(workflow_id), "julia")
        with pytest.raises(service.RequestOwnerMoved):
            _step(team, run_id, None, conversation_id)
        assert PersonRequestsRepository(pg_conn).open_for_run(run_id) is None
        assert sent["events"] == [] and sent["notes"] == []

    def test_a_tool_request_of_a_moved_agent_is_refused(self, pg_conn, team, sent):
        agent = AgentsRepository(pg_conn).create("alice", "Mailer", "published")
        self._move(pg_conn, "agents", str(agent["id"]), team["owner"])
        with pytest.raises(service.RequestOwnerMoved):
            service.create_request(
                kind="tool", owner_id="alice", title="Send email", message="", answers=ANSWERS,
                ask={"mode": "starter"}, wait=None, trigger="schedule", starter_id="alice",
                details={"tool": "gmail", "action": "send", "call_id": "c1"}, agent_id=str(agent["id"]),
            )
        assert sent["events"] == []

    def test_an_unmoved_owner_is_asked(self, pg_conn, team, sent):
        run_id, agent_id, conversation_id = _team_run(pg_conn, team)
        assert _step(team, run_id, agent_id, conversation_id)["status"] == "open"


class TestSerialize:
    def test_what_someone_asked_sees_and_what_only_the_starter_sees(self, pg_conn, team, sent):
        run_id, agent_id, conversation_id = _team_run(pg_conn, team)
        request = _step(team, run_id, agent_id, conversation_id, now=None)

        seen = serialize_request(pg_conn, request, "ann")
        assert seen["message"] == "Refund 600 to Ada."
        assert seen["answers"] == ANSWERS
        assert [p["label"] for p in seen["asked"]] == ["ann@example.com", "olga"]
        assert seen["starter"] == {"user_id": "julia", "label": "julia"}
        assert seen["source"]["name"] == "Refund Desk"
        assert seen["you"] == {"asked": True, "is_starter": False, "can_answer": True, "can_cancel": False}
        assert "workflow_run_id" not in seen and "conversation_id" not in seen

        starter = serialize_request(pg_conn, request, "julia")
        assert starter["you"] == {"asked": False, "is_starter": True, "can_answer": False, "can_cancel": True}
        assert starter["workflow_run_id"] == run_id and starter["conversation_id"] == conversation_id

    def test_the_answered_state(self, pg_conn, team, sent):
        run_id, agent_id, conversation_id = _team_run(pg_conn, team)
        request = _step(team, run_id, agent_id, conversation_id, now=None)
        claim = PersonRequestsRepository(pg_conn).claim_answer(
            request["id"], "ann", answer="approve", comment="Duplicate confirmed.", field_values={"amount": 550},
        )
        seen = serialize_request(pg_conn, claim.request, "olga")
        assert seen["status"] == "answered"
        assert seen["answer"] == {"id": "approve", "label": "Approve", "is_first": True}
        assert seen["answered_by"] == {"user_id": "ann", "label": "ann@example.com"}
        assert seen["comment"] == "Duplicate confirmed."
        assert seen["field_values"] == {"amount": 550}
        assert seen["you"]["can_answer"] is False


def _leave(conn, team_id: str, *users: str) -> None:
    conn.execute(
        text("DELETE FROM team_members WHERE team_id = CAST(:t AS uuid) AND user_id = ANY(:u)"),
        {"t": team_id, "u": list(users)},
    )


class TestPeopleWhoLeft:
    """A team request's events and notifications reach only people still in the team."""

    @pytest.mark.parametrize(
        "announce, event",
        [
            (notices.announce_answered, "request.answered"),
            (notices.announce_expired, "request.expired"),
            (notices.announce_cancelled, "request.cancelled"),
        ],
    )
    def test_a_settled_request_skips_the_asked_and_the_starter_who_left(
        self, pg_conn, team, sent, announce, event
    ):
        run_id, agent_id, _ = _team_run(pg_conn, team)
        request = _step(team, run_id, agent_id, None)
        _leave(pg_conn, team["id"], "ann", "julia")
        sent["events"].clear()
        sent["notes"].clear()

        settled = {**request, "status": event.split(".")[1], "answered_by": "olga", "answer": "approve"}
        announce(settled, notices.event_payload(pg_conn, settled))

        assert {user for user, kind, *_ in sent["events"] if kind == event} == {"olga"}
        assert sent["notes"] == []

    def test_a_new_request_skips_a_starter_who_left(self, pg_conn, team, sent):
        run_id, agent_id, conversation_id = _team_run(pg_conn, team)
        _leave(pg_conn, team["id"], "julia")
        _step(team, run_id, agent_id, conversation_id)
        assert {user for user, *_ in sent["events"]} == {"ann", "olga"}

    def test_a_starter_still_in_the_team_is_told(self, pg_conn, team, sent):
        run_id, agent_id, _ = _team_run(pg_conn, team)
        request = _step(team, run_id, agent_id, None)
        sent["notes"].clear()
        expired = {**request, "status": "expired"}
        notices.announce_expired(expired, notices.event_payload(pg_conn, expired))
        assert [n["user_id"] for n in sent["notes"]] == ["julia"]

    def test_nobody_is_told_when_the_team_cannot_be_read(self, pg_conn, team, sent):
        run_id, agent_id, _ = _team_run(pg_conn, team)
        request = _step(team, run_id, agent_id, None)
        sent["events"].clear()
        sent["notes"].clear()
        expired = {**request, "status": "expired"}
        payload = notices.event_payload(pg_conn, expired)
        with patch.object(notices.TeamsRepository, "ids_at_least", side_effect=RuntimeError("db down")):
            notices.announce_expired(expired, payload)
        assert sent["events"] == [] and sent["notes"] == []

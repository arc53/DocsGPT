"""Ask a Person requests in Activity: Now's Needs you and Running rows, the counts across workspaces, History.

The demo team: Dana owns Customer Support, Lena is an Admin, Julia an Editor,
Vera a Viewer. Julia runs the team's Refund Desk workflow; its step asks Lena.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import Connection, text

from docsgpt.activity import history
from docsgpt.activity import now as activity_now
from docsgpt.activity.common import approval_tools
from docsgpt.activity.waiting import waiting_for_you
from docsgpt.storage.db.repositories.conversations import ConversationsRepository
from docsgpt.storage.db.repositories.pending_tool_state import PendingToolStateRepository
from docsgpt.storage.db.repositories.person_requests import PersonRequestsRepository
from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
from docsgpt.storage.db.repositories.teams import TeamsRepository
from docsgpt.workspaces.context import Workspace
from docsgpt.workspaces.principal import principal_id

ANSWERS = [{"label": "Approve", "sourceHandle": "approve"}, {"label": "Reject", "sourceHandle": "reject"}]


@pytest.fixture(autouse=True)
def _no_markers(monkeypatch):
    monkeypatch.setattr(activity_now, "list_runs", lambda user_id: [])


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _emails(conn) -> None:
    for user in ("dana", "lena", "julia", "vera"):
        conn.execute(
            text("INSERT INTO users (user_id, email) VALUES (:u, :e) ON CONFLICT (user_id) DO UPDATE SET email = :e"),
            {"u": user, "e": f"{user}@meridian.test"},
        )


def _team(conn, name: str = "Customer Support", members=(("lena", "team_admin"), ("julia", "team_editor"),
                                                         ("vera", "team_viewer"))) -> str:
    team = TeamsRepository(conn).create(name, f"t-{uuid.uuid4().hex[:8]}", "dana")
    tid = str(team["id"])
    repo = TeamMembersRepository(conn)
    for user, role in members:
        repo.add_member(tid, user, role=role)
    return tid


def _set_role(conn, tid: str, user: str, role: str | None) -> None:
    if role is None:
        conn.execute(
            text("DELETE FROM team_members WHERE team_id = CAST(:t AS uuid) AND user_id = :u"), {"t": tid, "u": user}
        )
    else:
        conn.execute(
            text("UPDATE team_members SET role = :r WHERE team_id = CAST(:t AS uuid) AND user_id = :u"),
            {"t": tid, "u": user, "r": role},
        )


def _ws(tid: str, role: str = "editor") -> Workspace:
    return Workspace(kind="team", team_id=tid, owner_id=principal_id(tid), role=role, outside_policy="admins")


def _workflow(conn, owner: str, name: str = "Refund Desk flow", agent: str | None = "Refund Desk") -> tuple[str, str]:
    workflow = str(
        conn.execute(
            text("INSERT INTO workflows (user_id, name) VALUES (:u, :n) RETURNING id"), {"u": owner, "n": name}
        ).scalar()
    )
    agent_id = None
    if agent:
        agent_id = str(
            conn.execute(
                text(
                    "INSERT INTO agents (user_id, name, status, workflow_id) "
                    "VALUES (:u, :n, 'published', CAST(:w AS uuid)) RETURNING id"
                ),
                {"u": owner, "n": agent, "w": workflow},
            ).scalar()
        )
    return workflow, agent_id


def _run(conn, workflow: str, runner: str, status: str = "waiting", *, started_ago=timedelta(hours=1),
         ended_ago=None, result=None, agent_id=None) -> str:
    import json

    inputs = {"agent_id": agent_id} if agent_id else None
    return str(
        conn.execute(
            text(
                "INSERT INTO workflow_runs (workflow_id, user_id, status, started_at, ended_at, result, inputs) "
                "VALUES (CAST(:w AS uuid), :u, :s, :st, :en, CAST(:r AS jsonb), CAST(:i AS jsonb)) RETURNING id"
            ),
            {
                "w": workflow, "u": runner, "s": status, "st": _now() - started_ago,
                "en": (_now() - ended_ago) if ended_ago is not None else None,
                "r": json.dumps(result) if result is not None else None,
                "i": json.dumps(inputs) if inputs else None,
            },
        ).scalar()
    )


def _request(conn, *, team_id: str | None, run_id: str | None = None, kind: str = "step",
             asked=("lena",), starter: str | None = "julia", ask=None, deadline_in=timedelta(days=3),
             created_ago=timedelta(minutes=40), title: str = "Approve refund over €500", **kw) -> dict:
    owner = principal_id(team_id) if team_id else (starter or "dana")
    return PersonRequestsRepository(conn).create(
        kind=kind, team_id=team_id, owner_id=owner, title=title, answers=ANSWERS, asked_user_ids=list(asked),
        starter_id=starter, ask=ask or {"mode": "people", "people": list(asked), "configured_mode": "people"},
        deadline=_now() + deadline_in, created_at=_now() - created_ago,
        workflow_run_id=run_id, node_id="ask" if kind == "step" else None, **kw,
    )


def _requests(snapshot) -> list[dict]:
    return [item for item in snapshot["needs_you"] if item["kind"] == "request"]


@pytest.fixture
def desk(pg_conn):
    """The team, its Refund Desk workflow and agent, and Julia's run waiting on Lena."""
    _emails(pg_conn)
    tid = _team(pg_conn)
    workflow, agent = _workflow(pg_conn, principal_id(tid))
    run = _run(pg_conn, workflow, "julia", agent_id=agent)
    request = _request(pg_conn, team_id=tid, run_id=run, agent_id=agent)
    return {"tid": tid, "workflow": workflow, "agent": agent, "run": run, "request": request}


class TestNeedsYou:
    def test_lists_an_open_request_to_the_person_asked_in_its_workspace(self, pg_conn, desk):
        snap = activity_now.build_now(pg_conn, "lena", workspace=_ws(desk["tid"], "admin"))
        [item] = _requests(snap)
        rid = desk["request"]["id"]
        assert item["id"] == f"request:{rid}"
        assert item["request_id"] == rid
        assert item["request_kind"] == "step"
        assert item["title"] == "Approve refund over €500"
        assert item["trigger"] == "app"
        assert item["source"] == {
            "kind": "workflow", "name": "Refund Desk", "agent_id": desk["agent"], "workflow_id": desk["workflow"],
        }
        assert item["starter"] == {"user_id": "julia", "label": "julia@meridian.test"}
        assert item["deadline"] and item["created_at"]
        # Lena did not start it: neither the run nor a chat.
        assert item["conversation_id"] is None
        assert "workflow_run_id" not in item and "run_id" not in item
        # Personal shows nothing of the team.
        assert _requests(activity_now.build_now(pg_conn, "lena")) == []

    def test_someone_not_asked_does_not_see_it(self, pg_conn, desk):
        for user, role in (("julia", "editor"), ("dana", "owner"), ("vera", "viewer")):
            assert _requests(activity_now.build_now(pg_conn, user, workspace=_ws(desk["tid"], role))) == []

    def test_someone_who_lost_the_role_asked_or_left_drops_out(self, pg_conn):
        _emails(pg_conn)
        tid = _team(pg_conn)
        workflow, agent = _workflow(pg_conn, principal_id(tid))
        run = _run(pg_conn, workflow, "julia")
        _request(pg_conn, team_id=tid, run_id=run, asked=("dana", "lena", "vera"),
                 ask={"mode": "roles", "role": "admin", "configured_mode": "roles"})
        ws = _ws(tid)
        assert len(_requests(activity_now.build_now(pg_conn, "lena", workspace=ws))) == 1
        _set_role(pg_conn, tid, "lena", "team_editor")
        assert _requests(activity_now.build_now(pg_conn, "lena", workspace=ws)) == []
        # The owner always holds the role.
        assert len(_requests(activity_now.build_now(pg_conn, "dana", workspace=ws))) == 1
        # Vera was asked, then left.
        _set_role(pg_conn, tid, "vera", None)
        assert _requests(activity_now.build_now(pg_conn, "vera", workspace=ws)) == []

    def test_soonest_deadline_first_and_an_overdue_one_left_out(self, pg_conn):
        _emails(pg_conn)
        tid = _team(pg_conn)
        workflow, _ = _workflow(pg_conn, principal_id(tid))
        later = _request(pg_conn, team_id=tid, run_id=_run(pg_conn, workflow, "julia"), deadline_in=timedelta(days=3))
        sooner = _request(pg_conn, team_id=tid, run_id=_run(pg_conn, workflow, "julia"), deadline_in=timedelta(hours=1))
        # Past its deadline, before the sweep expires it: nobody can answer it any more.
        _request(pg_conn, team_id=tid, run_id=_run(pg_conn, workflow, "julia"), deadline_in=timedelta(minutes=-1))
        closed = _request(pg_conn, team_id=tid, run_id=_run(pg_conn, workflow, "julia"))
        PersonRequestsRepository(pg_conn).cancel(closed["id"], "julia")
        snap = activity_now.build_now(pg_conn, "lena", workspace=_ws(tid, "admin"))
        assert [item["request_id"] for item in _requests(snap)] == [sooner["id"], later["id"]]
        assert snap["stats"]["soonest_deadline"] == {
            "kind": "request", "id": f"request:{sooner['id']}", "at": sooner["deadline"],
        }

    def test_the_soonest_deadline_is_of_any_kind(self, pg_conn, desk):
        conv = str(ConversationsRepository(pg_conn).create("lena", "Halvorsen reply", team_id=desk["tid"])["id"])
        PendingToolStateRepository(pg_conn).save_state(
            conv, "lena", messages=[], tools_dict={}, tool_schemas=[], agent_config={},
            pending_tool_calls=[{"call_id": "c1", "tool_name": "gmail", "pause_type": "awaiting_approval"}],
        )
        snap = activity_now.build_now(pg_conn, "lena", workspace=_ws(desk["tid"], "admin"))
        soonest = snap["stats"]["soonest_deadline"]
        assert soonest["kind"] == "approval"
        assert soonest["id"] == f"approval:{conv}"
        # Requests first, as H3 draws them, then the chat turns.
        assert [item["kind"] for item in snap["needs_you"]] == ["request", "approval"]
        assert activity_now.build_now(pg_conn, "julia")["stats"]["soonest_deadline"] is None

    def test_the_starter_who_is_asked_gets_the_chat_and_its_mark(self, pg_conn):
        _emails(pg_conn)
        tid = _team(pg_conn)
        workflow, agent = _workflow(pg_conn, principal_id(tid))
        conv = str(ConversationsRepository(pg_conn).create("lena", "Refunds", team_id=tid)["id"])
        run = _run(pg_conn, workflow, "lena")
        request = _request(pg_conn, team_id=tid, run_id=run, starter="lena", asked=("dana", "lena"),
                           ask={"mode": "roles", "role": "admin", "configured_mode": "roles"},
                           conversation_id=conv, agent_id=agent)
        mine = activity_now.build_now(pg_conn, "lena", workspace=_ws(tid, "admin"))
        [item] = _requests(mine)
        assert item["conversation_id"] == conv
        assert mine["approval_conversations"] == [conv]
        # Dana is asked too, but the chat is Lena's.
        theirs = activity_now.build_now(pg_conn, "dana", workspace=_ws(tid, "owner"))
        [item] = _requests(theirs)
        assert item["request_id"] == request["id"]
        assert item["conversation_id"] is None
        assert theirs["approval_conversations"] == []

    def test_a_scheduled_tool_request_names_who_set_the_schedule(self, pg_conn):
        _emails(pg_conn)
        tid = _team(pg_conn)
        agent = str(
            pg_conn.execute(
                text("INSERT INTO agents (user_id, name, status) VALUES (:u, 'Vendor Due Diligence', 'published') "
                     "RETURNING id"),
                {"u": principal_id(tid)},
            ).scalar()
        )
        _request(pg_conn, team_id=tid, kind="tool", starter="lena", asked=("dana",), trigger="schedule",
                 agent_id=agent, title="Approve Gmail · send_message",
                 details={"tool": "gmail", "action": "send_message"})
        [item] = _requests(activity_now.build_now(pg_conn, "dana", workspace=_ws(tid, "owner")))
        assert item["request_kind"] == "tool"
        assert item["trigger"] == "schedule"
        assert item["starter"]["label"] == "lena@meridian.test"
        assert item["source"] == {"kind": "agent", "name": "Vendor Due Diligence", "agent_id": agent,
                                  "workflow_id": None}


class TestWaitingRuns:
    def test_my_run_says_who_it_waits_for(self, pg_conn, desk):
        snap = activity_now.build_now(pg_conn, "julia", workspace=_ws(desk["tid"]))
        [row] = [item for item in snap["running"] if item["kind"] == "workflow"]
        assert row["status"] == "waiting"
        assert row["waiting_for"] == {
            "request_id": desk["request"]["id"],
            "request_kind": "step",
            "title": "Approve refund over €500",
            "mode": "people",
            "role": None,
            "asked": [{"user_id": "lena", "label": "lena@meridian.test"}],
            "count": 1,
            "deadline": desk["request"]["deadline"],
            "you_can_answer": False,
            "you_can_view": True,
        }
        assert snap["stats"]["waiting_runs"] == 1
        # Nothing waits for Julia herself.
        assert _requests(snap) == []
        assert snap["stats"]["soonest_deadline"] is None

    def test_a_run_asking_a_role_the_starter_holds_says_they_can_answer(self, pg_conn):
        _emails(pg_conn)
        tid = _team(pg_conn)
        workflow, _ = _workflow(pg_conn, principal_id(tid))
        run = _run(pg_conn, workflow, "lena")
        request = _request(pg_conn, team_id=tid, run_id=run, starter="lena", asked=("dana", "lena"),
                           ask={"mode": "roles", "role": "admin", "configured_mode": "roles"})
        snap = activity_now.build_now(pg_conn, "lena", workspace=_ws(tid, "admin"))
        [row] = [item for item in snap["running"] if item["kind"] == "workflow"]
        waiting = row["waiting_for"]
        assert (waiting["mode"], waiting["role"], waiting["count"]) == ("roles", "admin", 2)
        assert [p["user_id"] for p in waiting["asked"]] == ["dana", "lena"]
        assert waiting["you_can_answer"] is True
        assert [item["request_id"] for item in _requests(snap)] == [request["id"]]

    def test_a_running_run_has_no_waiting_for(self, pg_conn, desk):
        _run(pg_conn, desk["workflow"], "julia", status="running")
        snap = activity_now.build_now(pg_conn, "julia", workspace=_ws(desk["tid"]))
        rows = {item["status"]: item for item in snap["running"] if item["kind"] == "workflow"}
        assert rows["running"]["waiting_for"] is None
        assert rows["waiting"]["waiting_for"]["request_id"] == desk["request"]["id"]
        assert snap["stats"]["waiting_runs"] == 1


def _webhook_run(conn, tid: str, *, status: str = "waiting", trigger: str = "webhook", asked=("dana", "lena"),
                 ask=None, started_ago=timedelta(hours=1)) -> dict:
    """A run of the team's Refund Desk a webhook started: the team's principal owns it, nobody started it."""
    workflow, agent = _workflow(conn, principal_id(tid))
    run = _run(conn, workflow, principal_id(tid), status=status, agent_id=agent, started_ago=started_ago)
    conn.execute(
        text(
            "UPDATE workflow_runs SET checkpoint = CAST(:c AS jsonb), "
            "inputs = inputs || jsonb_build_object('started_by', 'task-1') WHERE id = CAST(:r AS uuid)"
        ),
        {"c": f'{{"trigger": "{trigger}", "request_id": "x"}}', "r": run},
    )
    request = None
    if status == "waiting":
        request = _request(conn, team_id=tid, run_id=run, starter=None, asked=asked, trigger=trigger, agent_id=agent,
                           ask=ask or {"mode": "roles", "role": "admin", "configured_mode": "starter"})
    return {"run": run, "agent": agent, "request": request}


class TestTeamWebhookRuns:
    """A team's webhook-started run that waits is the team principal's; its Admins see it under Running."""

    def test_the_teams_admins_and_owner_see_it_waiting(self, pg_conn):
        _emails(pg_conn)
        tid = _team(pg_conn)
        hook = _webhook_run(pg_conn, tid)
        for user, role in (("lena", "admin"), ("dana", "owner")):
            snap = activity_now.build_now(pg_conn, user, workspace=_ws(tid, role))
            [row] = [item for item in snap["running"] if item["kind"] == "workflow"]
            assert (row["run_id"], row["status"], row["agent_id"]) == (hook["run"], "waiting", hook["agent"])
            assert row["title"] == "Refund Desk"
            assert row["waiting_for"]["request_id"] == hook["request"]["id"]
            assert (row["waiting_for"]["mode"], row["waiting_for"]["role"]) == ("roles", "admin")
            assert row["waiting_for"]["you_can_answer"] is True
            assert row["waiting_for"]["you_can_view"] is True
            assert snap["stats"]["waiting_runs"] == 1

    def test_an_admin_not_asked_sees_it_but_may_not_open_the_request(self, pg_conn):
        _emails(pg_conn)
        tid = _team(pg_conn)
        _webhook_run(pg_conn, tid, asked=("julia",), ask={"mode": "people", "people": ["julia"]})
        snap = activity_now.build_now(pg_conn, "lena", workspace=_ws(tid, "admin"))
        [row] = [item for item in snap["running"] if item["kind"] == "workflow"]
        assert row["waiting_for"]["you_can_answer"] is False
        assert row["waiting_for"]["you_can_view"] is False

    def test_editors_viewers_other_teams_and_personal_do_not(self, pg_conn):
        _emails(pg_conn)
        tid = _team(pg_conn)
        other = _team(pg_conn, "Billing", members=(("lena", "team_admin"),))
        _webhook_run(pg_conn, tid)
        for user, ws in (
            ("julia", _ws(tid, "editor")),
            ("vera", _ws(tid, "viewer")),
            ("lena", _ws(other, "admin")),
            ("lena", None),
        ):
            snap = activity_now.build_now(pg_conn, user, workspace=ws)
            assert [item for item in snap["running"] if item["kind"] == "workflow"] == []

    def test_only_a_webhooks_run_that_waits(self, pg_conn):
        """The principal's other runs (an API answer's, one going on) stay out: only a webhook's wait is nobody's."""
        _emails(pg_conn)
        tid = _team(pg_conn)
        _webhook_run(pg_conn, tid, trigger="api")
        _webhook_run(pg_conn, tid, status="running")
        snap = activity_now.build_now(pg_conn, "lena", workspace=_ws(tid, "admin"))
        assert [item for item in snap["running"] if item["kind"] == "workflow"] == []

    def test_listed_after_runs_going_on_and_within_the_limit(self, pg_conn, monkeypatch):
        """Mine runs (a builder preview: it names no starter), the webhook's waits: mine first, as the query orders."""
        _emails(pg_conn)
        tid = _team(pg_conn)
        hook = _webhook_run(pg_conn, tid, started_ago=timedelta(days=2))
        workflow, triage = _workflow(pg_conn, principal_id(tid), name="Triage flow", agent="Triage")
        mine = _run(pg_conn, workflow, "lena", status="running", started_ago=timedelta(minutes=5), agent_id=triage)
        snap = activity_now.build_now(pg_conn, "lena", workspace=_ws(tid, "admin"))
        assert [item["run_id"] for item in snap["running"] if item["kind"] == "workflow"] == [mine, hook["run"]]
        monkeypatch.setattr(activity_now, "PER_KIND_LIMIT", 1)
        snap = activity_now.build_now(pg_conn, "lena", workspace=_ws(tid, "admin"))
        assert [item["run_id"] for item in snap["running"] if item["kind"] == "workflow"] == [mine]


class TestPausedChatTurns:
    """Needs you, the chat mark and workspace counts read the same saved pause."""

    def test_only_valid_approval_lists_supply_tool_names(self) -> None:
        """Ignore malformed saved calls and show each approval once in its original order."""
        mail = {"pause_type": "awaiting_approval", "tool_name": "mail"}
        files = {"pause_type": "awaiting_approval", "name": "files"}
        assert approval_tools(mail) == []
        assert approval_tools([None, mail, files, mail]) == ["mail", "files"]

    @pytest.mark.parametrize("team", [False, True], ids=["personal", "team"])
    @pytest.mark.parametrize(
        ("calls", "kind", "tools"),
        [
            (["connect"], "approval", ["drive"]),
            (["connect", "question"], "question", None),
            (["connect", "question", "approve", "client"], "approval", ["mail"]),
            (["client"], None, None),
        ],
    )
    def test_one_action_per_turn(
        self, pg_conn: Connection, team: bool, calls: list[str], kind: str | None, tools: list[str] | None
    ) -> None:
        """Real approvals take priority over questions, then Connect. Client work needs no person."""
        tid = _team(pg_conn) if team else None
        chat = str(ConversationsRepository(pg_conn).create("lena", "Renewal", team_id=tid)["id"])
        actions = {
            "connect": {
                "pause_type": "awaiting_approval",
                "tool_name": "drive",
                "connection_required": {"connector_name": "Drive"},
            },
            "question": {"pause_type": "awaiting_answer", "tool_name": "ask_user"},
            "approve": {"pause_type": "awaiting_approval", "tool_name": "mail"},
            "client": {"pause_type": "requires_client_execution", "tool_name": "lookup"},
        }
        state = PendingToolStateRepository(pg_conn).save_state(
            chat, "lena", messages=[], tools_dict={}, tool_schemas=[], agent_config={},
            pending_tool_calls=[{"call_id": name, **actions[name]} for name in calls],
            ttl_seconds=72 * 3600 if "question" in calls else 1800,
        )
        snapshot = activity_now.build_now(pg_conn, "lena", workspace=_ws(tid) if tid else None)
        waiting = waiting_for_you(pg_conn, "lena")
        if kind is None:
            assert snapshot["needs_you"] == snapshot["approval_conversations"] == waiting["items"] == []
            assert waiting["counts"]["total"] == 0
            return

        for rows in (snapshot["needs_you"], waiting["items"]):
            (row,) = rows
            assert row["id"] == f"{kind}:{chat}"
            assert row.get("tools") == tools
            assert row["expires_at"] == state["expires_at"]
        assert snapshot["approval_conversations"] == [chat]
        assert waiting["counts"] == {
            "workspaces": {tid or "personal": {"requests": 0, "turns": 1, "total": 1}},
            "total": 1,
        }

    @pytest.mark.parametrize("team", [False, True], ids=["personal", "team"])
    @pytest.mark.parametrize(("kind", "pause"), [("approval", "awaiting_approval"), ("question", "awaiting_answer")])
    @pytest.mark.parametrize(
        ("age", "ttl", "outcome"),
        [
            (timedelta(minutes=31), 72 * 3600, "claimed"),
            (timedelta(hours=24), 72 * 3600, "new_turn"),
            (timedelta(hours=72) - timedelta(minutes=1), 72 * 3600, "claimed"),
            (timedelta(hours=72), 72 * 3600, "expired"),
            (timedelta(minutes=30), 1800, "expired"),
        ],
    )
    def test_row_and_marks_follow_the_saved_deadline(
        self, pg_conn: Connection, team: bool, kind: str, pause: str, age: timedelta, ttl: int, outcome: str
    ) -> None:
        """Reopening, settling and expiring a pause keep Now and the switcher in agreement."""
        tid = _team(pg_conn) if team else None
        workspace = _ws(tid) if tid else None
        chat = str(ConversationsRepository(pg_conn).create("lena", "Renewal", team_id=tid)["id"])
        repo = PendingToolStateRepository(pg_conn)
        from docsgpt.api.answer.services.continuation_service import ContinuationService
        from tests.api.answer.services.test_continuation_service_pg import _patch_db

        calls = [{"call_id": "call", "pause_type": pause}]
        if ttl == 1800:
            # A pre-upgrade row, with its existing short deadline.
            repo.save_state(chat, "lena", messages=[], tools_dict={}, tool_schemas=[], agent_config={},
                            pending_tool_calls=calls, ttl_seconds=ttl)
        else:
            with _patch_db(pg_conn):
                ContinuationService().save_state(chat, "lena", [], calls, {}, [], {})
        # Move the stored round relative to the database clock, retaining its actual duration.
        pg_conn.execute(text("""
            UPDATE pending_tool_state SET created_at = now() - CAST(:age AS interval),
                expires_at = now() - CAST(:age AS interval) + (expires_at - created_at)
            WHERE conversation_id = :chat
        """), {"age": age, "chat": chat})
        state = repo.load_state_any(chat, "lena")
        if outcome == "expired":
            # The cleanup sweep hasn't run.
            assert repo.claim_state(chat, "lena") is None
        else:
            snapshot = activity_now.build_now(pg_conn, "lena", workspace=workspace)
            (row,) = snapshot["needs_you"]
            assert row["expires_at"] == state["expires_at"]
            assert snapshot["stats"]["soonest_deadline"] == {
                "kind": kind, "id": f"{kind}:{chat}", "at": state["expires_at"],
            }
            assert snapshot["approval_conversations"] == [chat]
            assert waiting_for_you(pg_conn, "lena")["counts"]["workspaces"][tid or "personal"]["turns"] == 1
            assert activity_now.build_now(pg_conn, "julia", workspace=workspace)["needs_you"] == []
            if team:
                assert activity_now.build_now(pg_conn, "lena")["needs_you"] == []
            if outcome == "new_turn":
                assert repo.abandon(chat, "lena") is not None
            else:
                assert repo.claim_state(chat, "lena", ["call"]) is not None
                assert repo.claim_state(chat, "lena", ["call"]) is None

        settled = activity_now.build_now(pg_conn, "lena", workspace=workspace)
        assert settled["needs_you"] == settled["approval_conversations"] == []
        assert settled["stats"]["soonest_deadline"] is None
        assert waiting_for_you(pg_conn, "lena") == {"items": [], "counts": {"workspaces": {}, "total": 0}, "more": 0}


class TestCountsAcrossWorkspaces:
    def test_counts_requests_and_paused_turns_per_workspace(self, pg_conn):
        _emails(pg_conn)
        support = _team(pg_conn)
        ops = _team(pg_conn, "Operations", members=(("lena", "team_viewer"),))
        left = _team(pg_conn, "Old team", members=(("lena", "team_admin"),))
        quiet = _team(pg_conn, "Quiet", members=(("lena", "team_editor"),))
        flows = {tid: _workflow(pg_conn, principal_id(tid))[0] for tid in (support, ops, left, quiet)}

        def run(tid: str) -> str:
            return _run(pg_conn, flows[tid], "julia")

        # Personal: a request of Lena's own run, and a chat approval.
        personal_flow, _ = _workflow(pg_conn, "lena", agent=None)
        _request(pg_conn, team_id=None, run_id=_run(pg_conn, personal_flow, "lena"), starter="lena", asked=("lena",),
                 ask={"mode": "starter", "configured_mode": "starter"})
        repo = PendingToolStateRepository(pg_conn)
        convs = ConversationsRepository(pg_conn)
        own = str(convs.create("lena", "Own chat")["id"])
        repo.save_state(own, "lena", messages=[], tools_dict={}, tool_schemas=[], agent_config={},
                        pending_tool_calls=[{"call_id": "c", "tool_name": "x", "pause_type": "awaiting_approval"}])
        # Customer Support: two requests and a question in a team chat, plus what does not count.
        _request(pg_conn, team_id=support, run_id=run(support))
        _request(pg_conn, team_id=support, run_id=run(support), asked=("dana", "lena"),
                 ask={"mode": "roles", "role": "admin", "configured_mode": "roles"})
        _request(pg_conn, team_id=support, run_id=run(support), deadline_in=timedelta(minutes=-5))
        cancelled = _request(pg_conn, team_id=support, run_id=run(support))
        PersonRequestsRepository(pg_conn).cancel(cancelled["id"], None)
        _request(pg_conn, team_id=support, run_id=run(support), asked=("julia",))
        team_chat = str(convs.create("lena", "Team chat", team_id=support)["id"])
        repo.save_state(team_chat, "lena", messages=[], tools_dict={}, tool_schemas=[], agent_config={},
                        pending_tool_calls=[
                            {"call_id": "c1", "tool_name": "x", "pause_type": "awaiting_approval"},
                            {"call_id": "c2", "tool_name": "ask_user", "pause_type": "awaiting_answer"},
                        ])
        # A client-tool pause waits for the client, not for Lena.
        client = str(convs.create("lena", "Client tool", team_id=support)["id"])
        repo.save_state(client, "lena", messages=[], tools_dict={}, tool_schemas=[], agent_config={},
                        pending_tool_calls=[{"call_id": "c", "tool_name": "x", "pause_type": "client_tool"}])
        # Operations: Lena by name counts; a role she does not hold does not.
        _request(pg_conn, team_id=ops, run_id=run(ops))
        _request(pg_conn, team_id=ops, run_id=run(ops), asked=("dana", "lena"),
                 ask={"mode": "roles", "role": "admin", "configured_mode": "roles"})
        # Old team: she was asked, then left, along with her chat there.
        _request(pg_conn, team_id=left, run_id=run(left))
        old_chat = str(convs.create("lena", "Old chat", team_id=left)["id"])
        repo.save_state(old_chat, "lena", messages=[], tools_dict={}, tool_schemas=[], agent_config={},
                        pending_tool_calls=[{"call_id": "c", "tool_name": "x", "pause_type": "awaiting_approval"}])
        _set_role(pg_conn, left, "lena", None)

        counts = waiting_for_you(pg_conn, "lena")["counts"]
        assert counts == {
            "workspaces": {
                "personal": {"requests": 1, "turns": 1, "total": 2},
                support: {"requests": 2, "turns": 1, "total": 3},
                ops: {"requests": 1, "turns": 0, "total": 1},
            },
            "total": 6,
        }
        assert waiting_for_you(pg_conn, "nobody")["counts"] == {"workspaces": {}, "total": 0}

    def test_the_counts_stay_exact_past_the_rows_listed(self, pg_conn):
        """The rows stop at ``limit`` of each kind; the switcher's counts do not."""
        _emails(pg_conn)
        support = _team(pg_conn)
        workflow, _ = _workflow(pg_conn, principal_id(support))
        for _ in range(3):
            _request(pg_conn, team_id=support, run_id=_run(pg_conn, workflow, "julia"))
        waiting = waiting_for_you(pg_conn, "lena", limit=1)
        assert len(waiting["items"]) == 1
        assert waiting["counts"] == {"workspaces": {support: {"requests": 3, "turns": 0, "total": 3}}, "total": 3}
        # The toast says how many more wait than it lists.
        assert waiting["more"] == 2
        assert waiting_for_you(pg_conn, "lena")["more"] == 0


class TestWaitingForYou:
    """The "Waiting for you" toast's first load: the same things the counts count, as rows."""

    def test_lists_requests_and_paused_turns_of_every_workspace_with_their_names(self, pg_conn):
        _emails(pg_conn)
        support = _team(pg_conn)
        left = _team(pg_conn, "Old team", members=(("lena", "team_admin"),))
        workflow, agent = _workflow(pg_conn, principal_id(support))
        request = _request(pg_conn, team_id=support, run_id=_run(pg_conn, workflow, "julia"), agent_id=agent)
        # Not hers to answer, overdue, or settled: left out, as in the counts.
        _request(pg_conn, team_id=support, run_id=_run(pg_conn, workflow, "julia"), asked=("julia",))
        _request(pg_conn, team_id=support, run_id=_run(pg_conn, workflow, "julia"), deadline_in=timedelta(minutes=-5))
        cancelled = _request(pg_conn, team_id=support, run_id=_run(pg_conn, workflow, "julia"))
        PersonRequestsRepository(pg_conn).cancel(cancelled["id"], None)
        # Personal: her own run asks her, started from her chat.
        personal_flow, _ = _workflow(pg_conn, "lena", name="Expenses", agent=None)
        convs = ConversationsRepository(pg_conn)
        own_run_chat = str(convs.create("lena", "Expense check")["id"])
        mine = _request(pg_conn, team_id=None, run_id=_run(pg_conn, personal_flow, "lena"), starter="lena",
                        asked=("lena",), ask={"mode": "starter", "configured_mode": "starter"},
                        conversation_id=own_run_chat, title="Approve the expense report")
        repo = PendingToolStateRepository(pg_conn)
        own = str(convs.create("lena", "Q4 carrier rates")["id"])
        repo.save_state(own, "lena", messages=[], tools_dict={}, tool_schemas=[], agent_config={},
                        pending_tool_calls=[{"call_id": "c", "tool_name": "gmail", "pause_type": "awaiting_approval"}])
        # A team chat paused on an approval and questions: one row, its approval.
        team_chat = str(convs.create("lena", "Halvorsen reply", team_id=support)["id"])
        repo.save_state(team_chat, "lena", messages=[], tools_dict={}, tool_schemas=[], agent_config={},
                        pending_tool_calls=[
                            {"call_id": "c1", "tool_name": "gmail", "pause_type": "awaiting_approval"},
                            {"call_id": "c2", "tool_name": "crm", "pause_type": "awaiting_approval"},
                            {"call_id": "c3", "tool_name": "ask_user", "pause_type": "awaiting_answer"},
                        ])
        asking = str(convs.create("lena", "Renewal terms", team_id=support)["id"])
        repo.save_state(asking, "lena", messages=[], tools_dict={}, tool_schemas=[], agent_config={},
                        pending_tool_calls=[{"call_id": "c", "tool_name": "ask_user", "pause_type": "awaiting_answer"}])
        client = str(convs.create("lena", "Client tool", team_id=support)["id"])
        repo.save_state(client, "lena", messages=[], tools_dict={}, tool_schemas=[], agent_config={},
                        pending_tool_calls=[{"call_id": "c", "tool_name": "x", "pause_type": "client_tool"}])
        # She left the old team: its chat and its request no longer wait for her.
        _request(pg_conn, team_id=left, run_id=_run(pg_conn, _workflow(pg_conn, principal_id(left))[0], "julia"))
        old_chat = str(convs.create("lena", "Old chat", team_id=left)["id"])
        repo.save_state(old_chat, "lena", messages=[], tools_dict={}, tool_schemas=[], agent_config={},
                        pending_tool_calls=[{"call_id": "c", "tool_name": "x", "pause_type": "awaiting_approval"}])
        _set_role(pg_conn, left, "lena", None)

        items = {item["id"]: item for item in waiting_for_you(pg_conn, "lena")["items"]}
        assert set(items) == {
            f"request:{request['id']}", f"request:{mine['id']}",
            f"approval:{own}", f"approval:{team_chat}", f"question:{asking}",
        }
        team_request = items[f"request:{request['id']}"]
        assert team_request == {
            "kind": "request",
            "id": f"request:{request['id']}",
            "request_id": request["id"],
            "request_kind": "step",
            "title": "Approve refund over €500",
            "trigger": "app",
            "workspace": {"id": support, "name": "Customer Support"},
            "source": {"kind": "workflow", "name": "Refund Desk", "agent_id": agent, "workflow_id": workflow},
            # Lena did not start the run: no chat of hers holds it.
            "conversation_id": None,
            "created_at": team_request["created_at"],
            "deadline": team_request["deadline"],
        }
        assert team_request["created_at"] and team_request["deadline"]
        own_request = items[f"request:{mine['id']}"]
        assert own_request["workspace"] == {"id": None, "name": "Personal"}
        assert own_request["source"]["name"] == "Expenses"
        assert own_request["conversation_id"] == own_run_chat
        approval = items[f"approval:{team_chat}"]
        assert approval["kind"] == "approval"
        assert approval["conversation_id"] == team_chat
        assert approval["conversation_name"] == "Halvorsen reply"
        assert approval["tools"] == ["gmail", "crm"]
        assert approval["workspace"] == {"id": support, "name": "Customer Support"}
        assert approval["created_at"] and approval["expires_at"]
        assert items[f"approval:{own}"]["workspace"] == {"id": None, "name": "Personal"}
        question = items[f"question:{asking}"]
        assert question["conversation_name"] == "Renewal terms"
        assert "tools" not in question

        # The switcher's counts say the same, workspace by workspace.
        per_workspace: dict = {}
        for item in items.values():
            ws = item["workspace"]["id"] or "personal"
            per_workspace[ws] = per_workspace.get(ws, 0) + 1
        counts = waiting_for_you(pg_conn, "lena")["counts"]
        assert per_workspace == {ws: entry["total"] for ws, entry in counts["workspaces"].items()}
        assert waiting_for_you(pg_conn, "nobody") == {"items": [], "counts": {"workspaces": {}, "total": 0}, "more": 0}


    def test_a_visitors_question_waits_for_the_visitor_not_the_owner(self, pg_conn):
        # A widget or agent-key turn is saved under the agent's owner; its questions are the visitor's to answer.
        repo = PendingToolStateRepository(pg_conn)
        convs = ConversationsRepository(pg_conn)
        outside = {"external_api_caller": True, "user_api_key": "agent-key"}
        asked = str(convs.create("lena", "Widget visitor")["id"])
        repo.save_state(asked, "lena", messages=[], tools_dict={}, tool_schemas=[], agent_config=outside,
                        pending_tool_calls=[{"call_id": "c", "tool_name": "ask_user", "pause_type": "awaiting_answer"}])
        # An approval of such a turn still waits for the owner, as its notice does.
        approve = str(convs.create("lena", "Widget approval")["id"])
        repo.save_state(approve, "lena", messages=[], tools_dict={}, tool_schemas=[], agent_config=outside,
                        pending_tool_calls=[
                            {"call_id": "c1", "tool_name": "gmail", "pause_type": "awaiting_approval"},
                            {"call_id": "c2", "tool_name": "ask_user", "pause_type": "awaiting_answer"},
                        ])
        own = str(convs.create("lena", "Own question")["id"])
        repo.save_state(own, "lena", messages=[], tools_dict={}, tool_schemas=[],
                        agent_config={"external_api_caller": False},
                        pending_tool_calls=[{"call_id": "c", "tool_name": "ask_user", "pause_type": "awaiting_answer"}])

        items = {item["id"] for item in waiting_for_you(pg_conn, "lena")["items"]}
        assert items == {f"approval:{approve}", f"question:{own}"}
        assert waiting_for_you(pg_conn, "lena")["counts"] == {
            "workspaces": {"personal": {"requests": 0, "turns": 2, "total": 2}},
            "total": 2,
        }


class TestHistory:
    def _answered(self, pg_conn, desk, *, by="lena", minutes=30, comment="Duplicate confirmed.", answer="approve"):
        request = _request(pg_conn, team_id=desk["tid"], run_id=_run(pg_conn, desk["workflow"], "julia"),
                           agent_id=desk["agent"], created_ago=timedelta(minutes=minutes + 5))
        claim = PersonRequestsRepository(pg_conn).claim_answer(
            request["id"], by, answer=answer, comment=comment, now=_now() - timedelta(minutes=5),
        )
        assert claim.won
        return claim.request

    def test_an_answered_request_is_a_row_for_the_person_asked(self, pg_conn, desk):
        request = self._answered(pg_conn, desk)
        [row] = history.list_history(pg_conn, "lena", team_id=desk["tid"])["runs"]
        assert row["kind"] == "request"
        assert row["id"] == request["id"]
        assert row["title"] == "Approve refund over €500"
        assert row["status"] == "answered"
        assert row["trigger"] == "step"
        assert row["agent_name"] == "Refund Desk"
        # Asked 35 minutes ago, answered 5 minutes ago.
        assert abs(row["duration_ms"] - 30 * 60 * 1000) < 1000
        assert row["tokens"] is None
        # Lena was only asked: no run and no chat of Julia's.
        assert row["workflow_run_id"] is None and row["conversation_id"] is None
        assert row["waited_ms"] is None
        assert row["request"] == {
            "id": request["id"],
            "kind": "step",
            "trigger": "app",
            "answer": {"id": "approve", "label": "Approve", "is_first": True},
            "answered_by": {"user_id": "lena", "label": "lena@meridian.test"},
            "comment": "Duplicate confirmed.",
            "source": {"kind": "workflow", "name": "Refund Desk", "agent_id": desk["agent"],
                       "workflow_id": desk["workflow"]},
            "starter": {"user_id": "julia", "label": "julia@meridian.test"},
            "deadline": request["deadline"],
            "created_at": request["created_at"],
            "you": {"asked": True, "is_starter": False},
        }
        # Personal shows nothing of the team.
        assert history.list_history(pg_conn, "lena")["runs"] == []

    def test_the_starter_gets_the_row_with_their_run(self, pg_conn, desk):
        request = self._answered(pg_conn, desk)
        rows = history.list_history(pg_conn, "julia", team_id=desk["tid"], kind="request")["runs"]
        [row] = rows
        assert row["workflow_run_id"] == request["workflow_run_id"]
        assert row["request"]["comment"] == "Duplicate confirmed."
        assert row["request"]["you"] == {"asked": False, "is_starter": True}

    def test_an_answer_other_than_the_first_says_so(self, pg_conn, desk):
        self._answered(pg_conn, desk, answer="reject")
        [row] = history.list_history(pg_conn, "lena", team_id=desk["tid"])["runs"]
        assert row["request"]["answer"] == {"id": "reject", "label": "Reject", "is_first": False}

    def test_nobody_else_gets_it_and_someone_who_left_loses_it(self, pg_conn, desk):
        self._answered(pg_conn, desk)
        assert history.list_history(pg_conn, "dana", team_id=desk["tid"])["runs"] == []
        assert history.list_history(pg_conn, "vera", team_id=desk["tid"])["runs"] == []
        # A role lost since: she may still read what she was asked.
        _set_role(pg_conn, desk["tid"], "lena", "team_viewer")
        assert len(history.list_history(pg_conn, "lena", team_id=desk["tid"])["runs"]) == 1
        _set_role(pg_conn, desk["tid"], "lena", None)
        assert history.list_history(pg_conn, "lena", team_id=desk["tid"])["runs"] == []

    def test_open_requests_are_not_history(self, pg_conn, desk):
        assert history.list_history(pg_conn, "lena", team_id=desk["tid"])["runs"] == []

    def test_expired_and_cancelled_and_the_status_filter(self, pg_conn, desk):
        repo = PersonRequestsRepository(pg_conn)
        answered = self._answered(pg_conn, desk)
        expired = _request(pg_conn, team_id=desk["tid"], run_id=_run(pg_conn, desk["workflow"], "julia"),
                           created_ago=timedelta(hours=2), deadline_in=timedelta(minutes=-60))
        repo.expire_overdue()
        cancelled = _request(pg_conn, team_id=desk["tid"], run_id=_run(pg_conn, desk["workflow"], "julia"))
        repo.cancel(cancelled["id"], "julia")

        def ids(**kw) -> list[str]:
            return [r["id"] for r in history.list_history(pg_conn, "lena", team_id=desk["tid"], **kw)["runs"]]

        assert ids(status="answered") == [answered["id"]]
        assert ids(status="expired") == [expired["id"]]
        assert ids(status="cancelled") == [cancelled["id"]]
        assert set(ids(kind="request")) == {answered["id"], expired["id"], cancelled["id"]}
        assert ids(status="failed") == []
        rows = {r["id"]: r for r in history.list_history(pg_conn, "lena", team_id=desk["tid"])["runs"]}
        assert rows[expired["id"]]["request"]["answer"] is None
        assert rows[expired["id"]]["request"]["answered_by"] is None
        # Created two hours ago, expired by the sweep just now.
        assert abs(rows[expired["id"]]["duration_ms"] - 2 * 60 * 60 * 1000) < 60_000

    def test_text_search_finds_a_request_by_its_title(self, pg_conn, desk):
        self._answered(pg_conn, desk)
        assert len(history.list_history(pg_conn, "lena", team_id=desk["tid"], query="REFUND OVER")["runs"]) == 1
        assert history.list_history(pg_conn, "lena", team_id=desk["tid"], query="invoice")["runs"] == []

    def test_pages_with_requests_mixed_in(self, pg_conn, desk):
        repo = PersonRequestsRepository(pg_conn)
        # Julia's own finished runs and the requests she started, closed in between.
        expected = []
        for i in range(3):
            run = _run(pg_conn, desk["workflow"], "julia", status="completed",
                       started_ago=timedelta(minutes=10 * i + 9), ended_ago=timedelta(minutes=10 * i + 2))
            request = _request(pg_conn, team_id=desk["tid"], run_id=_run(pg_conn, desk["workflow"], "julia"),
                               created_ago=timedelta(minutes=10 * i + 8))
            repo.claim_answer(request["id"], "lena", answer="reject", now=_now() - timedelta(minutes=10 * i + 6))
            expected += [run, request["id"]]
        first = history.list_history(pg_conn, "julia", team_id=desk["tid"], limit=4)
        second = history.list_history(pg_conn, "julia", team_id=desk["tid"], limit=4, offset=4)
        assert [r["id"] for r in first["runs"]] == expected[:4]
        assert first["has_more"] is True
        assert [r["id"] for r in second["runs"]] == expected[4:]
        assert second["has_more"] is False
        kinds = [r["kind"] for r in first["runs"] + second["runs"]]
        assert kinds == ["workflow", "request"] * 3

    def test_a_run_row_says_how_long_it_waited(self, pg_conn, desk):
        repo = PersonRequestsRepository(pg_conn)
        run = _run(pg_conn, desk["workflow"], "julia", status="completed",
                   started_ago=timedelta(hours=2), ended_ago=timedelta(minutes=1), agent_id=desk["agent"])
        first = _request(pg_conn, team_id=desk["tid"], run_id=run, created_ago=timedelta(minutes=100))
        repo.claim_answer(first["id"], "lena", answer="approve", now=_now() - timedelta(minutes=70))
        second = _request(pg_conn, team_id=desk["tid"], run_id=run, created_ago=timedelta(minutes=60))
        repo.claim_answer(second["id"], "lena", answer="approve", now=_now() - timedelta(minutes=50))
        rows = history.list_history(pg_conn, "julia", team_id=desk["tid"], kind="workflow")["runs"]
        [row] = rows
        assert row["id"] == run
        assert row["status"] == "success"
        assert abs(row["waited_ms"] - 40 * 60 * 1000) < 1000
        assert row["request"] is None

    @pytest.mark.parametrize(
        "reason, status",
        [("request_expired", "expired"), ("request_cancelled", "cancelled"), (None, "failed")],
    )
    def test_a_run_ended_by_its_request_is_told_apart(self, pg_conn, desk, reason, status):
        result = {"error": "Nobody answered in time.", "failed_reason": reason} if reason else {"error": "boom"}
        run = _run(pg_conn, desk["workflow"], "julia", status="failed",
                   started_ago=timedelta(hours=1), ended_ago=timedelta(minutes=1), result=result)
        [row] = history.list_history(pg_conn, "julia", team_id=desk["tid"], kind="workflow")["runs"]
        assert row["id"] == run
        assert row["status"] == status
        assert row["error_type"] == reason
        # The status filter finds it under the status it shows, and under no other.
        for wanted in ("failed", "expired", "cancelled"):
            found = history.list_history(pg_conn, "julia", team_id=desk["tid"], status=wanted)["runs"]
            assert [r["id"] for r in found] == ([run] if wanted == status else [])


def _paused_tool_run(conn, tid: str, *, starter="julia", asked=("lena",), schedule_run_id=None) -> dict:
    """A scheduled agent run waiting on a tool request, as ``tool_pause`` saves it."""
    import json

    agent = str(
        conn.execute(
            text("INSERT INTO agents (user_id, name, status) VALUES (:u, 'Vendor Due Diligence', 'published') "
                 "RETURNING id"),
            {"u": principal_id(tid)},
        ).scalar()
    )
    run = schedule_run_id or str(uuid.uuid4())
    pause = str(
        conn.execute(
            text("INSERT INTO agent_run_pauses (trigger, current_call_id, state) "
                 "VALUES ('schedule', 'call-1', CAST(:s AS json)) RETURNING id"),
            {"s": json.dumps({"schedule_run_id": run, "schedule_id": "sched-1", "messages": []})},
        ).scalar()
    )
    request = _request(
        conn, team_id=tid, kind="tool", asked=asked, starter=starter, title="Approve Gmail · send_message",
        agent_id=agent, trigger="schedule", details={"pause_id": pause, "call_id": "call-1", "tool": "Gmail"},
        ask={"mode": "roles", "role": "admin", "configured_mode": "roles"},
    )
    conn.execute(text("UPDATE agent_run_pauses SET request_id = CAST(:r AS uuid) WHERE id = CAST(:p AS uuid)"),
                 {"r": request["id"], "p": pause})
    return {"agent": agent, "run": run, "pause": pause, "request": request}


class TestWaitingToolRuns:
    """A scheduled agent run that stopped at a gated tool call shows under Running for whoever set it."""

    def test_the_setter_sees_the_run_waiting_and_who_it_waits_for(self, pg_conn):
        _emails(pg_conn)
        tid = _team(pg_conn)
        paused = _paused_tool_run(pg_conn, tid)
        snap = activity_now.build_now(pg_conn, "julia", workspace=_ws(tid))
        [row] = [item for item in snap["running"] if item.get("status") == "waiting"]
        assert row["kind"] == "schedule" and row["id"] == paused["run"] and row["run_id"] == paused["run"]
        assert row["schedule_id"] == "sched-1"
        assert row["title"] == "Vendor Due Diligence" and row["agent_id"] == paused["agent"]
        assert row["waiting_for"]["request_id"] == paused["request"]["id"]
        assert row["waiting_for"]["request_kind"] == "tool"
        assert row["waiting_for"]["title"] == "Approve Gmail · send_message"
        assert (row["waiting_for"]["mode"], row["waiting_for"]["role"]) == ("roles", "admin")
        assert row["waiting_for"]["asked"] == [{"user_id": "lena", "label": "lena@meridian.test"}]
        assert row["waiting_for"]["you_can_answer"] is False
        assert snap["stats"]["waiting_runs"] == 1

    def test_only_the_setter_and_only_in_that_workspace(self, pg_conn):
        _emails(pg_conn)
        tid = _team(pg_conn)
        _paused_tool_run(pg_conn, tid)
        for user, ws in (("lena", _ws(tid, "admin")), ("julia", None)):
            snap = activity_now.build_now(pg_conn, user, workspace=ws)
            assert [i for i in snap["running"] if i.get("status") == "waiting"] == []

    def test_a_setter_who_left_the_team_no_longer_sees_it(self, pg_conn):
        _emails(pg_conn)
        tid = _team(pg_conn)
        _paused_tool_run(pg_conn, tid)
        _set_role(pg_conn, tid, "julia", None)
        snap = activity_now.build_now(pg_conn, "julia", workspace=_ws(tid))
        assert [i for i in snap["running"] if i.get("status") == "waiting"] == []

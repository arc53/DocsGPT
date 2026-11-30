"""PersonRequestsRepository against a real Postgres: create, the reads Activity makes, the claims."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from docsgpt.storage.db.repositories.person_requests import PersonRequestsRepository
from docsgpt.storage.db.repositories.workflow_runs import WorkflowRunsRepository
from docsgpt.storage.db.repositories.workflows import WorkflowsRepository

NOW = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
ANSWERS = [{"label": "Approve", "sourceHandle": "approve"}, {"label": "Reject", "sourceHandle": "reject"}]


def _team(conn, owner: str = "olga", slug: str = "refunds") -> str:
    team_id = str(
        conn.execute(
            text("INSERT INTO teams (name, slug, owner_id) VALUES ('Refunds', :s, :o) RETURNING id"),
            {"s": slug, "o": owner},
        ).scalar()
    )
    return team_id


def _member(conn, team_id: str, user_id: str, role: str) -> None:
    conn.execute(
        text("INSERT INTO team_members (team_id, user_id, role) VALUES (CAST(:t AS uuid), :u, :r)"),
        {"t": team_id, "u": user_id, "r": role},
    )


def _run(conn, owner: str = "alice", runner: str = "alice") -> str:
    workflow = WorkflowsRepository(conn).create(owner, "Refund Desk")
    return str(WorkflowRunsRepository(conn).create(str(workflow["id"]), runner, "waiting")["id"])


def _create(repo: PersonRequestsRepository, **overrides) -> dict:
    values = {
        "kind": "tool",
        "team_id": None,
        "owner_id": "alice",
        "title": "Approve refund over 500",
        "message": "Refund 600 to Ada.",
        "answers": ANSWERS,
        "asked_user_ids": ["alice"],
        "starter_id": "alice",
        "deadline": NOW + timedelta(days=3),
        "created_at": NOW,
        **overrides,
    }
    return repo.create(**values)


def _in_team(team_id: str, **overrides) -> dict:
    return {"team_id": team_id, "owner_id": f"__team__{team_id}", **overrides}


@pytest.fixture
def repo(pg_conn) -> PersonRequestsRepository:
    return PersonRequestsRepository(pg_conn)


class TestCreate:
    def test_create_returns_the_open_row(self, pg_conn, repo):
        run_id = _run(pg_conn)
        row = _create(
            repo, kind="step", workflow_run_id=run_id, node_id="ask", ask={"mode": "starter"},
            fields=[{"key": "amount", "label": "Amount", "type": "number", "default": "600", "options": []}],
        )
        assert row["status"] == "open"
        assert row["workflow_run_id"] == run_id
        assert row["asked_user_ids"] == ["alice"]
        assert row["answers"] == ANSWERS
        assert row["fields"][0]["key"] == "amount"
        assert row["details"] == {}
        assert row["trigger"] == "app"
        assert repo.get(row["id"])["id"] == row["id"]

    def test_asked_ids_are_deduplicated_and_never_empty(self, repo):
        row = _create(repo, asked_user_ids=["bob", "alice", "bob"])
        assert row["asked_user_ids"] == ["alice", "bob"]
        with pytest.raises(ValueError):
            _create(repo, asked_user_ids=[])

    def test_get_of_an_unknown_or_malformed_id_is_none(self, repo):
        assert repo.get("not-a-uuid") is None
        assert repo.get("00000000-0000-0000-0000-000000000000") is None


class TestOpenForPerson:
    def test_lists_open_requests_that_ask_the_person_in_the_workspace(self, pg_conn, repo):
        team_id = _team(pg_conn)
        _member(pg_conn, team_id, "bob", "team_admin")
        personal = _create(repo)
        team = _create(
            repo, **_in_team(team_id, asked_user_ids=["bob", "olga"], ask={"mode": "roles", "role": "admin"})
        )
        _create(repo, asked_user_ids=["carol"], owner_id="carol", starter_id="carol")

        assert [r["id"] for r in repo.list_open_for_person("alice", None)] == [personal["id"]]
        assert [r["id"] for r in repo.list_open_for_person("bob", team_id)] == [team["id"]]
        assert repo.list_open_for_person("bob", None) == []
        assert [r["id"] for r in repo.list_open_for_person("olga", team_id)] == [team["id"]]

    def test_soonest_deadline_first_and_closed_rows_left_out(self, pg_conn, repo):
        later = _create(repo, deadline=NOW + timedelta(days=7))
        sooner = _create(repo, deadline=NOW + timedelta(hours=1))
        done = _create(repo)
        repo.cancel(done["id"], "alice", now=NOW)
        assert [r["id"] for r in repo.list_open_for_person("alice", None)] == [sooner["id"], later["id"]]

    def test_someone_who_left_the_team_or_lost_the_role_no_longer_sees_it(self, pg_conn, repo):
        team_id = _team(pg_conn)
        _member(pg_conn, team_id, "bob", "team_editor")
        _member(pg_conn, team_id, "dan", "team_viewer")
        admins = _create(
            repo, **_in_team(team_id, asked_user_ids=["bob", "gone"], ask={"mode": "roles", "role": "admin"})
        )
        editors = _create(repo, **_in_team(team_id, asked_user_ids=["bob"], ask={"mode": "roles", "role": "editor"}))
        named = _create(
            repo, **_in_team(team_id, asked_user_ids=["dan", "gone"], ask={"mode": "people", "people": ["dan"]})
        )
        # bob was an admin when asked and is an editor now.
        assert [r["id"] for r in repo.list_open_for_person("bob", team_id)] == [editors["id"]]
        assert repo.list_open_for_person("gone", team_id) == []
        assert [r["id"] for r in repo.list_open_for_person("dan", team_id)] == [named["id"]]
        assert admins["id"]

    def test_open_counts_across_workspaces_in_one_query(self, pg_conn, repo):
        team_a = _team(pg_conn, slug="a")
        team_b = _team(pg_conn, slug="b")
        _member(pg_conn, team_a, "alice", "team_admin")
        _create(repo)
        _create(repo)
        _create(repo, **_in_team(team_a, asked_user_ids=["alice"]))
        # Not a member of team b (any more): not counted.
        _create(repo, **_in_team(team_b, asked_user_ids=["alice"]))
        assert repo.open_counts_for_person("alice") == {None: 2, team_a: 1}
        assert repo.open_counts_for_person("nobody") == {}


class TestStartedBy:
    def test_lists_a_starters_open_requests_in_the_workspace(self, pg_conn, repo):
        team_id = _team(pg_conn)
        _member(pg_conn, team_id, "julia", "team_editor")
        waiting = _create(repo, **_in_team(team_id, starter_id="julia", asked_user_ids=["olga"]))
        _create(repo, **_in_team(team_id, starter_id="olga", asked_user_ids=["olga"]))
        assert [r["id"] for r in repo.list_open_started_by("julia", team_id)] == [waiting["id"]]
        assert repo.list_open_started_by("julia", None) == []


class TestHistory:
    def test_lists_closed_requests_the_person_was_asked_or_started_newest_first(self, pg_conn, repo):
        team_id = _team(pg_conn)
        _member(pg_conn, team_id, "julia", "team_editor")
        _member(pg_conn, team_id, "dana", "team_admin")
        first = _create(repo, **_in_team(team_id, starter_id="julia", asked_user_ids=["dana"]))
        second = _create(repo, **_in_team(team_id, starter_id="julia", asked_user_ids=["dana"]))
        _create(  # still open
            repo, **_in_team(team_id, starter_id="julia", asked_user_ids=["dana"]), deadline=NOW + timedelta(days=7)
        )
        repo.claim_answer(first["id"], "dana", answer="approve", comment="Duplicate confirmed.", now=NOW)
        repo.expire_overdue(now=NOW + timedelta(days=4))

        for person in ("julia", "dana"):
            rows = repo.list_history(person, team_id)
            assert [r["status"] for r in rows] == ["expired", "answered"], person
        assert repo.list_history("julia", team_id, statuses=["answered"])[0]["id"] == first["id"]
        assert repo.list_history("julia", team_id, since=NOW + timedelta(days=1))[0]["id"] == second["id"]
        assert repo.list_history("olga", team_id) == []
        assert repo.list_history("julia", None) == []


class TestClaimAnswer:
    def test_first_answer_wins_and_the_second_reads_who_answered(self, pg_conn, repo):
        row = _create(repo, asked_user_ids=["alice", "bob"])
        first = repo.claim_answer(
            row["id"], "bob", answer="approve", comment="ok", field_values={"amount": 600}, now=NOW,
        )
        assert first.won
        assert first.request["status"] == "answered"
        assert first.request["answered_by"] == "bob"
        assert first.request["field_values"] == {"amount": 600}
        assert first.request["closed_at"] is not None

        second = repo.claim_answer(row["id"], "alice", answer="reject", now=NOW)
        assert not second.won
        assert second.request["answered_by"] == "bob"
        assert second.request["answer"] == "approve"

    def test_refuses_someone_not_asked_an_unknown_answer_and_a_late_one(self, repo):
        row = _create(repo, asked_user_ids=["alice"])
        assert not repo.claim_answer(row["id"], "mallory", answer="approve", now=NOW).won
        assert not repo.claim_answer(row["id"], "alice", answer="maybe", now=NOW).won
        late = repo.claim_answer(row["id"], "alice", answer="approve", now=NOW + timedelta(days=3))
        assert not late.won
        assert late.request["status"] == "open"
        assert repo.claim_answer("00000000-0000-0000-0000-000000000000", "alice", answer="approve").request is None


class TestCancel:
    def test_only_the_starter_cancels_and_only_while_open(self, repo):
        row = _create(repo, starter_id="julia", asked_user_ids=["olga"], owner_id="julia")
        assert repo.cancel(row["id"], "olga", now=NOW) is None
        cancelled = repo.cancel(row["id"], "julia", now=NOW)
        assert cancelled["status"] == "cancelled"
        assert cancelled["closed_at"] is not None
        assert repo.cancel(row["id"], "julia", now=NOW) is None
        assert not repo.claim_answer(row["id"], "olga", answer="approve", now=NOW).won

    def test_the_system_cancels_without_a_starter(self, repo):
        row = _create(repo, starter_id=None, trigger="webhook")
        assert repo.cancel(row["id"], None, now=NOW)["status"] == "cancelled"


class TestExpireOverdue:
    def test_expires_overdue_open_requests_once(self, repo):
        overdue = _create(repo, deadline=NOW + timedelta(hours=1))
        _create(repo, deadline=NOW + timedelta(days=3))
        answered = _create(repo, deadline=NOW + timedelta(hours=1))
        repo.claim_answer(answered["id"], "alice", answer="approve", now=NOW)

        expired = repo.expire_overdue(now=NOW + timedelta(hours=2))
        assert [r["id"] for r in expired] == [overdue["id"]]
        assert expired[0]["status"] == "expired"
        # A second sweep (or one racing the first) finds nothing left to expire.
        assert repo.expire_overdue(now=NOW + timedelta(hours=2)) == []

    def test_limit_bounds_one_sweep(self, repo):
        for _ in range(3):
            _create(repo, deadline=NOW + timedelta(hours=1))
        assert len(repo.expire_overdue(now=NOW + timedelta(hours=2), limit=2)) == 2
        assert len(repo.expire_overdue(now=NOW + timedelta(hours=2), limit=2)) == 1


class TestLookups:
    def test_by_run_and_by_conversation(self, pg_conn, repo):
        run_id = _run(pg_conn)
        conversation_id = str(
            pg_conn.execute(text("INSERT INTO conversations (user_id) VALUES ('alice') RETURNING id")).scalar()
        )
        step = {"kind": "step", "workflow_run_id": run_id, "node_id": "ask", "conversation_id": conversation_id}
        old = _create(repo, **step)
        repo.expire_overdue(now=NOW + timedelta(days=4))
        current = _create(repo, **step, created_at=NOW + timedelta(days=5), deadline=NOW + timedelta(days=8))

        assert [r["id"] for r in repo.list_for_run(run_id)] == [old["id"], current["id"]]
        assert repo.open_for_run(run_id)["id"] == current["id"]
        assert [r["id"] for r in repo.list_for_conversation(conversation_id)] == [old["id"], current["id"]]
        assert repo.list_for_conversation(conversation_id, open_only=True)[0]["id"] == current["id"]
        assert repo.open_for_run("00000000-0000-0000-0000-000000000000") is None

    def test_open_requests_a_chats_turns_wait_on_from_a_position(self, pg_conn, repo):
        from docsgpt.storage.db.repositories.conversations import ConversationsRepository

        conversation_id = str(
            pg_conn.execute(text("INSERT INTO conversations (user_id) VALUES ('alice') RETURNING id")).scalar()
        )
        step = {"kind": "step", "node_id": "ask", "conversation_id": conversation_id}
        settled = _create(repo, **step, workflow_run_id=_run(pg_conn))
        repo.cancel(settled["id"], "alice")
        waiting = _create(repo, **step, workflow_run_id=_run(pg_conn))
        chat = ConversationsRepository(pg_conn)
        chat.append_message(conversation_id, {"prompt": "hi", "response": "hello"})
        chat.append_message(conversation_id, {"prompt": "a", "metadata": {"person_request": {"id": settled["id"]}}})
        chat.append_message(conversation_id, {"prompt": "b", "metadata": {"person_request": {"id": waiting["id"]}}})
        chat.append_message(conversation_id, {"prompt": "later", "response": "ok"})

        assert repo.open_in_conversation_from(conversation_id, 0) == [waiting["id"]]
        assert repo.open_in_conversation_from(conversation_id, 2) == [waiting["id"]]
        assert repo.open_in_conversation_from(conversation_id, 3) == []
        assert repo.open_in_conversation_from("not-a-uuid", 0) == []


class TestOpenToolCount:
    def test_counts_an_agents_open_tool_requests_up_to_a_limit(self, pg_conn, repo):
        agent_id = str(
            pg_conn.execute(
                text("INSERT INTO agents (user_id, name, status) VALUES ('alice', 'A', 'published') RETURNING id")
            ).scalar()
        )
        other = str(
            pg_conn.execute(
                text("INSERT INTO agents (user_id, name, status) VALUES ('alice', 'B', 'published') RETURNING id")
            ).scalar()
        )
        for _ in range(3):
            _create(repo, agent_id=agent_id)
        _create(repo, agent_id=other)
        answered = _create(repo, agent_id=agent_id)
        repo.claim_answer(answered["id"], "alice", answer="approve", now=NOW)

        assert repo.count_open_tool_for_agent(agent_id, limit=10) == 3
        assert repo.count_open_tool_for_agent(agent_id, limit=2) == 2
        assert repo.count_open_tool_for_agent(other, limit=10) == 1
        assert repo.count_open_tool_for_agent("not-a-uuid", limit=10) == 0


class TestSettledBehindWaiting:
    """The reconcile's read: a tool request finds its paused run by the pause's primary key."""

    def _pause(self, conn) -> str:
        return str(
            conn.execute(
                text(
                    "INSERT INTO agent_run_pauses (current_call_id, trigger, state) "
                    "VALUES ('call-1', 'schedule', '{}') RETURNING id"
                )
            ).scalar()
        )

    def _settled_tool_request(self, repo, pause_id: str) -> dict:
        row = _create(repo, details={"pause_id": pause_id, "call_id": "call-1"})
        repo.cancel(str(row["id"]), None, now=NOW + timedelta(minutes=1))
        return row

    def _find(self, repo) -> list:
        return repo.settled_behind_waiting(before=NOW + timedelta(hours=1))

    def test_a_settled_tool_request_finds_its_waiting_pause(self, pg_conn, repo):
        row = self._settled_tool_request(repo, self._pause(pg_conn))
        assert [r["id"] for r in self._find(repo)] == [row["id"]]

    def test_a_malformed_pause_id_finds_nothing_and_raises_nothing(self, pg_conn, repo):
        self._pause(pg_conn)
        self._settled_tool_request(repo, "not-a-uuid")
        assert self._find(repo) == []

    def test_it_starts_from_what_waits_and_never_scans_the_settled_requests(self, pg_conn, repo):
        # Settled requests pile up forever; waiting runs and pauses are few and indexed on their status.
        self._settled_tool_request(repo, self._pause(pg_conn))
        pg_conn.execute(text("SET LOCAL enable_seqscan = off"))
        plan = "\n".join(
            r[0]
            for r in pg_conn.execute(
                text(f"EXPLAIN {repo.SETTLED_BEHIND_WAITING_SQL}"), {"before": NOW + timedelta(hours=1), "limit": 50}
            )
        )
        assert "Seq Scan" not in plan
        assert "person_requests_closed_idx" not in plan

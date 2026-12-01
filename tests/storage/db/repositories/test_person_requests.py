"""PersonRequestsRepository against a real Postgres: create, the lookups, the claims."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from docsgpt.storage.db.repositories.person_requests import PersonRequestsRepository
from docsgpt.storage.db.repositories.workflow_runs import WorkflowRunsRepository
from docsgpt.storage.db.repositories.workflows import WorkflowsRepository

NOW = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
ANSWERS = [{"label": "Approve", "sourceHandle": "approve"}, {"label": "Reject", "sourceHandle": "reject"}]
# Copies of a settled tool request, each about a pause that no longer waits.
_SETTLED_ELSEWHERE = """
    INSERT INTO person_requests (owner_id, kind, status, title, details, asked_user_ids, deadline, closed_at, created_at)
    SELECT owner_id, kind, status, title, jsonb_build_object('pause_id', gen_random_uuid()::text, 'call_id', 'call-1'),
           asked_user_ids, deadline, closed_at - make_interval(mins => g), created_at - make_interval(mins => g)
    FROM person_requests, generate_series(1, :n) g WHERE id = :id
"""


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
    def test_the_open_request_of_a_run(self, pg_conn, repo):
        run_id = _run(pg_conn)
        step = {"kind": "step", "workflow_run_id": run_id, "node_id": "ask"}
        old = _create(repo, **step)
        repo.expire_overdue(now=NOW + timedelta(days=4))
        current = _create(repo, **step, created_at=NOW + timedelta(days=5), deadline=NOW + timedelta(days=8))

        assert repo.get(old["id"])["status"] == "expired"
        assert repo.open_for_run(run_id)["id"] == current["id"]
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
        # Settled requests pile up forever; waiting runs and pauses are few and indexed on their status. The plan
        # follows the statistics, so seed that shape and analyze it rather than plan on what earlier tests left.
        row = self._settled_tool_request(repo, self._pause(pg_conn))
        pg_conn.execute(text(_SETTLED_ELSEWHERE), {"n": 200, "id": row["id"]})
        pg_conn.execute(text("ANALYZE person_requests, agent_run_pauses, workflow_runs"))
        pg_conn.execute(text("SET LOCAL enable_seqscan = off"))
        plan = "\n".join(
            r[0]
            for r in pg_conn.execute(
                text(f"EXPLAIN {repo.SETTLED_BEHIND_WAITING_SQL}"), {"before": NOW + timedelta(hours=1), "limit": 50}
            )
        )
        assert "Seq Scan" not in plan
        assert "person_requests_closed_idx" not in plan

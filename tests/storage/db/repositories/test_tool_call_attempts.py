"""Tests for ToolCallAttemptsRepository against a real Postgres instance."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import text

from docsgpt.storage.db.repositories.tool_call_attempts import (
    ToolCallAttemptsRepository,
)


def _repo(conn) -> ToolCallAttemptsRepository:
    return ToolCallAttemptsRepository(conn)


class TestNulSafety:
    """Postgres jsonb rejects \\u0000; a NUL-laden tool result must not
    lose the attempt row (07-17 PDF incident)."""

    def test_record_proposed_strips_nul_from_arguments(self, pg_conn):
        repo = _repo(pg_conn)
        assert repo.record_proposed(
            "call-nul-1", "read_webpage", "read_webpage",
            {"url": "https://x\x00.example"},
            user_id="u1",
        )
        row = pg_conn.execute(
            text(
                "SELECT arguments FROM tool_call_attempts "
                "WHERE call_id = 'call-nul-1'"
            )
        ).fetchone()
        assert dict(row._mapping)["arguments"] == {"url": "https://x.example"}

    def test_mark_executed_strips_nul_from_result(self, pg_conn):
        repo = _repo(pg_conn)
        assert repo.record_proposed(
            "call-nul-2", "read_webpage", "read_webpage", {}, user_id="u1",
        )
        assert repo.mark_executed(
            "call-nul-2", "pdf\x00garbage\x00text", user_id="u1",
        )
        row = pg_conn.execute(
            text(
                "SELECT status, result FROM tool_call_attempts "
                "WHERE call_id = 'call-nul-2'"
            )
        ).fetchone()
        mapping = dict(row._mapping)
        assert mapping["status"] == "confirmed"  # no message_id → confirmed
        assert mapping["result"]["result"] == "pdfgarbagetext"

    def test_upsert_executed_strips_nul_from_result(self, pg_conn):
        repo = _repo(pg_conn)
        repo.upsert_executed(
            "call-nul-3", "read_webpage", "read_webpage",
            {"q": "a\x00b"}, "res\x00ult",
            user_id="u1",
        )
        row = pg_conn.execute(
            text(
                "SELECT arguments, result FROM tool_call_attempts "
                "WHERE call_id = 'call-nul-3'"
            )
        ).fetchone()
        mapping = dict(row._mapping)
        assert mapping["arguments"] == {"q": "ab"}
        assert mapping["result"]["result"] == "result"


def _message(conn) -> str:
    from docsgpt.storage.db.repositories.conversations import ConversationsRepository

    repo = ConversationsRepository(conn)
    conv = repo.create("u1", "c")
    return str(repo.append_message(str(conv["id"]), {"prompt": "p", "response": "r"})["id"])


class TestAppResult:
    RESULT = {"content": [], "structuredContent": {"elements": []}, "isError": False}

    def test_round_trip(self, pg_conn):
        repo = _repo(pg_conn)
        mid = _message(pg_conn)
        assert repo.record_proposed(f"{mid}:c1", "mcp_tool", "create_view", {}, message_id=mid, user_id="u1")
        assert repo.mark_executed(f"{mid}:c1", "ok", message_id=mid, user_id="u1", app_result=self.RESULT)

        assert repo.get_app_result(mid, "c1") == self.RESULT

    def test_upsert_keeps_it_too(self, pg_conn):
        repo = _repo(pg_conn)
        mid = _message(pg_conn)
        repo.upsert_executed(
            f"{mid}:c1", "mcp_tool", "create_view", {}, "ok", message_id=mid, user_id="u1", app_result=self.RESULT
        )

        assert repo.get_app_result(mid, "c1") == self.RESULT

    def test_wrong_ids_or_no_view_find_nothing(self, pg_conn):
        repo = _repo(pg_conn)
        mid, other = _message(pg_conn), _message(pg_conn)
        repo.record_proposed(f"{mid}:c1", "mcp_tool", "create_view", {}, message_id=mid, user_id="u1")
        repo.mark_executed(f"{mid}:c1", "ok", message_id=mid, user_id="u1", app_result=self.RESULT)
        repo.record_proposed(f"{mid}:c2", "mcp_tool", "read_me", {}, message_id=mid, user_id="u1")
        repo.mark_executed(f"{mid}:c2", "ok", message_id=mid, user_id="u1")

        assert repo.get_app_result(mid, "c9") is None
        assert repo.get_app_result(other, "c1") is None
        assert repo.get_app_result(mid, "c2") is None


class TestDecisions:
    """Who approved or denied a call that waited for approval, and when."""

    AT = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)

    @staticmethod
    def _row(conn, call_id: str) -> dict:
        row = conn.execute(
            text(
                "SELECT status, error, user_id, decision, decided_by, decided_by_kind, decided_at "
                "FROM tool_call_attempts WHERE call_id = :id"
            ),
            {"id": call_id},
        ).fetchone()
        return dict(row._mapping)

    def test_an_approval_is_stamped_on_the_row_the_call_ran_under(self, pg_conn):
        repo = _repo(pg_conn)
        repo.record_proposed("m:c1", "github", "create_issue", {}, user_id="u1")
        repo.mark_executed("m:c1", "ok", user_id="u1")

        assert repo.stamp_decision(
            "m:c1", "approved", decided_by="alice", decided_by_kind="user", decided_at=self.AT, user_id="u1"
        )

        row = self._row(pg_conn, "m:c1")
        assert row["status"] == "confirmed"
        assert (row["decision"], row["decided_by"], row["decided_by_kind"], row["decided_at"]) == (
            "approved", "alice", "user", self.AT,
        )

    def test_a_stamp_is_scoped_to_the_owner_and_never_rewrites_a_decision(self, pg_conn):
        repo = _repo(pg_conn)
        repo.record_proposed("m:c2", "github", "create_issue", {}, user_id="u1")

        assert not repo.stamp_decision(
            "m:c2", "approved", decided_by="mallory", decided_by_kind="user", decided_at=self.AT, user_id="u2"
        )
        assert repo.stamp_decision(
            "m:c2", "approved", decided_by=None, decided_by_kind="api_key", decided_at=self.AT, user_id="u1"
        )
        assert not repo.stamp_decision(
            "m:c2", "approved", decided_by="alice", decided_by_kind="user", decided_at=self.AT, user_id="u1"
        )

        row = self._row(pg_conn, "m:c2")
        assert (row["decided_by"], row["decided_by_kind"]) == (None, "api_key")

    def test_a_denial_is_journaled_as_a_call_that_never_ran(self, pg_conn):
        repo = _repo(pg_conn)

        assert repo.record_denied(
            "m:c3", "github", "delete_repo", {"name": "x"}, "Tool execution denied by user.",
            decided_by=None, decided_by_kind="api_key", decided_at=self.AT, user_id="u1",
        )

        row = self._row(pg_conn, "m:c3")
        assert row == {
            "status": "failed",
            "error": "Tool execution denied by user.",
            "user_id": "u1",
            "decision": "denied",
            "decided_by": None,
            "decided_by_kind": "api_key",
            "decided_at": self.AT,
        }

    def test_a_denial_leaves_a_row_already_under_its_key_alone(self, pg_conn):
        repo = _repo(pg_conn)
        repo.record_proposed("m:c4", "github", "create_issue", {}, user_id="other")

        assert not repo.record_denied(
            "m:c4", "github", "create_issue", {}, "denied",
            decided_by="alice", decided_by_kind="user", decided_at=self.AT, user_id="u1",
        )

        row = self._row(pg_conn, "m:c4")
        assert (row["status"], row["user_id"], row["decision"]) == ("proposed", "other", None)

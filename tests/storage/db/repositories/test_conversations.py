"""Tests for ConversationsRepository against a real Postgres instance."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import text

from docsgpt.storage.db.repositories.conversations import (
    ConversationsRepository,
    MessageUpdateOutcome,
)


def _repo(conn) -> ConversationsRepository:
    return ConversationsRepository(conn)


# ------------------------------------------------------------------
# Conversation CRUD
# ------------------------------------------------------------------


class TestCreate:
    def test_creates_conversation(self, pg_conn):
        repo = _repo(pg_conn)
        doc = repo.create("user-1", "My Chat")
        assert doc["user_id"] == "user-1"
        assert doc["name"] == "My Chat"
        assert doc["id"] is not None
        assert doc["_id"] == doc["id"]

    def test_create_with_agent(self, pg_conn):
        from docsgpt.storage.db.repositories.agents import AgentsRepository

        agent_repo = AgentsRepository(pg_conn)
        agent = agent_repo.create("user-1", "a", "active")
        repo = _repo(pg_conn)
        doc = repo.create(
            "user-1", "Chat",
            agent_id=agent["id"],
            api_key="ak-123",
            is_shared_usage=True,
            shared_token="tok-abc",
        )
        assert str(doc["agent_id"]) == agent["id"]
        assert doc["api_key"] == "ak-123"
        assert doc["is_shared_usage"] is True
        assert doc["shared_token"] == "tok-abc"


class TestGet:
    def test_get_owned(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("user-1", "c")
        fetched = repo.get(created["id"], "user-1")
        assert fetched["id"] == created["id"]

    def test_get_nonexistent(self, pg_conn):
        repo = _repo(pg_conn)
        assert repo.get("00000000-0000-0000-0000-000000000000", "u") is None

    def test_get_wrong_user(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("user-1", "c")
        assert repo.get(created["id"], "user-other") is None


class TestListForUser:
    def test_lists_own_conversations(self, pg_conn):
        repo = _repo(pg_conn)
        repo.create("alice", "c1")
        repo.create("alice", "c2")
        repo.create("bob", "c3")
        results = repo.list_for_user("alice")
        assert len(results) == 2
        assert all(r["user_id"] == "alice" for r in results)

    def test_excludes_hidden_conversations(self, pg_conn):
        repo = _repo(pg_conn)
        repo.create("alice", "normal")
        repo.create("alice", "hidden-one", visibility="hidden")
        results = repo.list_for_user("alice")
        assert len(results) == 1
        assert results[0]["name"] == "normal"

    def test_lists_api_key_conversation_when_listed(self, pg_conn):
        # Visibility is explicit now: an api_key conversation created as
        # ``listed`` surfaces (the old api_key/agent_id heuristic is gone).
        repo = _repo(pg_conn)
        repo.create("alice", "api-listed", api_key="key-1", visibility="listed")
        results = repo.list_for_user("alice")
        assert len(results) == 1
        assert results[0]["name"] == "api-listed"

    def test_create_defaults_to_listed(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("alice", "default-vis")
        assert conv["visibility"] == "listed"


def _set_date(conn, conv_id: str, when: datetime) -> None:
    conn.execute(
        text("UPDATE conversations SET date = :d WHERE id = CAST(:id AS uuid)"),
        {"d": when, "id": conv_id},
    )


class TestSearchForUser:
    def test_matches_text_literally(self, pg_conn):
        # A search box takes a substring: "_" and "%" are not wildcards.
        repo = _repo(pg_conn)
        repo.create("u1", "q4_report")
        repo.create("u1", "q4-report")
        assert [c["name"] for c in repo.search_for_user("u1", "q4_report")] == ["q4_report"]
        assert repo.search_for_user("u1", "%") == []


class TestListForUserKeyset:
    def test_orders_by_date_then_id_desc(self, pg_conn):
        repo = _repo(pg_conn)
        same = datetime(2026, 1, 1, tzinfo=timezone.utc)
        ids = [repo.create("alice", f"c{i}")["id"] for i in range(4)]
        for cid in ids:
            _set_date(pg_conn, cid, same)
        results = repo.list_for_user("alice")
        assert [r["id"] for r in results] == sorted(ids, reverse=True)

    def test_before_cursor_is_strict_with_id_tiebreak(self, pg_conn):
        repo = _repo(pg_conn)
        same = datetime(2026, 1, 1, tzinfo=timezone.utc)
        older = datetime(2025, 1, 1, tzinfo=timezone.utc)
        ids = sorted((repo.create("alice", f"c{i}")["id"] for i in range(3)), reverse=True)
        for cid in ids:
            _set_date(pg_conn, cid, same)
        old_id = repo.create("alice", "old")["id"]
        _set_date(pg_conn, old_id, older)

        page = repo.list_for_user("alice", before=same, before_id=ids[0])
        assert [r["id"] for r in page] == [ids[1], ids[2], old_id]

    def test_before_cursor_keeps_visibility_filter(self, pg_conn):
        repo = _repo(pg_conn)
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        hidden = repo.create("alice", "hidden", visibility="hidden")["id"]
        _set_date(pg_conn, hidden, datetime(2025, 1, 1, tzinfo=timezone.utc))
        repo.create("bob", "other-user")
        page = repo.list_for_user(
            "alice", before=now, before_id="ffffffff-ffff-ffff-ffff-ffffffffffff"
        )
        assert page == []


class TestRename:
    def test_renames(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("user-1", "old")
        assert repo.rename(created["id"], "user-1", "new") is True
        fetched = repo.get(created["id"], "user-1")
        assert fetched["name"] == "new"

    def test_rename_wrong_user(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("user-1", "old")
        assert repo.rename(created["id"], "user-other", "new") is False


class TestDelete:
    def test_deletes(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("user-1", "c")
        assert repo.delete(created["id"], "user-1") is True
        assert repo.get(created["id"], "user-1") is None

    def test_delete_wrong_user(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("user-1", "c")
        assert repo.delete(created["id"], "user-other") is False

    def test_delete_cascades_messages(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "c")
        repo.append_message(conv["id"], {"prompt": "hi", "response": "hello"})
        repo.delete(conv["id"], "user-1")
        assert repo.get_messages(conv["id"]) == []

    def test_delete_all_for_user(self, pg_conn):
        repo = _repo(pg_conn)
        repo.create("user-1", "c1")
        repo.create("user-1", "c2")
        repo.create("user-2", "c3")
        count = repo.delete_all_for_user("user-1")
        assert count == 2
        assert repo.list_for_user("user-1") == []
        assert len(repo.list_for_user("user-2")) == 1

    def test_delete_all_for_user_keeps_unlisted_chats_with_their_traces_and_artifacts(self, pg_conn):
        """An agent's API, widget or share chats are stored under its owner's id, unlisted: they stay."""
        from unittest.mock import patch

        from docsgpt.storage.db.repositories.artifacts import ArtifactsRepository
        from docsgpt.storage.db.repositories.request_traces import RequestTracesRepository

        repo = _repo(pg_conn)
        listed = str(repo.create("user-1", "mine")["id"])
        hidden = str(repo.create("user-1", "via the agent's key", visibility="hidden")["id"])
        traces, artifacts = RequestTracesRepository(pg_conn), ArtifactsRepository(pg_conn)
        for cid in (listed, hidden):
            traces.insert({
                "id": str(uuid.uuid4()), "request_id": f"req-{cid}", "message_id": None, "conversation_id": cid,
                "activity_id": None, "workflow_run_id": None, "user_id": "user-1", "agent_id": None,
                "source": "stream", "name": "stream", "status": "ok", "started_at_ns": 1, "duration_ms": 1,
                "span_count": 0, "dropped_spans": 0, "summary": {}, "spans": [], "otel_trace_id": None,
            })
            artifacts.create_artifact(
                "user-1", "document", conversation_id=cid, filename="a.txt", storage_path=f"artifacts/{cid}/a.txt",
            )

        with patch.object(ConversationsRepository, "_reap_artifact_storage") as reap:
            assert repo.delete_all_for_user("user-1") == 1

        def _count(table: str, cid: str) -> int:
            return pg_conn.execute(
                text(f"SELECT count(*) FROM {table} WHERE conversation_id = CAST(:cid AS uuid)"), {"cid": cid}
            ).scalar()

        assert repo.get_any(listed, "user-1") is None
        assert repo.get_any(hidden, "user-1") is not None
        assert (_count("request_traces", listed), _count("artifacts", listed)) == (0, 0)
        assert (_count("request_traces", hidden), _count("artifacts", hidden)) == (1, 1)
        reap.assert_called_once_with([f"artifacts/{listed}/a.txt"])


# ------------------------------------------------------------------
# Messages
# ------------------------------------------------------------------


class TestAppendMessage:
    def test_append_first_message(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "c")
        msg = repo.append_message(conv["id"], {
            "prompt": "hello",
            "response": "hi there",
            "model_id": "gpt-4",
        })
        assert msg["position"] == 0
        assert msg["prompt"] == "hello"
        assert msg["response"] == "hi there"
        assert msg["model_id"] == "gpt-4"

    def test_append_increments_position(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "c")
        m0 = repo.append_message(conv["id"], {"prompt": "q1", "response": "a1"})
        m1 = repo.append_message(conv["id"], {"prompt": "q2", "response": "a2"})
        assert m0["position"] == 0
        assert m1["position"] == 1

    def test_append_with_sources_and_tools(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "c")
        msg = repo.append_message(conv["id"], {
            "prompt": "q",
            "response": "a",
            "sources": [{"title": "doc1"}],
            "tool_calls": [{"name": "search", "args": {}}],
            "metadata": {"search_query": "rewritten"},
        })
        assert msg["sources"] == [{"title": "doc1"}]
        assert msg["tool_calls"] == [{"name": "search", "args": {}}]
        assert msg["metadata"] == {"search_query": "rewritten"}

    def test_append_preserves_explicit_timestamp(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "c")
        ts = datetime.now(timezone.utc)
        msg = repo.append_message(conv["id"], {
            "prompt": "q",
            "response": "a",
            "timestamp": ts,
        })
        # ``row_to_dict`` coerces datetimes to ISO strings at the SELECT
        # boundary; round-trip via ``fromisoformat`` to compare values.
        assert datetime.fromisoformat(msg["timestamp"]) == ts


class TestGetMessages:
    def test_returns_ordered_messages(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "c")
        repo.append_message(conv["id"], {"prompt": "q1", "response": "a1"})
        repo.append_message(conv["id"], {"prompt": "q2", "response": "a2"})
        msgs = repo.get_messages(conv["id"])
        assert len(msgs) == 2
        assert msgs[0]["position"] == 0
        assert msgs[1]["position"] == 1

    def test_get_message_at(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "c")
        repo.append_message(conv["id"], {"prompt": "q1", "response": "a1"})
        repo.append_message(conv["id"], {"prompt": "q2", "response": "a2"})
        msg = repo.get_message_at(conv["id"], 1)
        assert msg["prompt"] == "q2"

    def test_get_message_at_nonexistent(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "c")
        assert repo.get_message_at(conv["id"], 99) is None


class TestFirstNSnapshot:
    """``message_in_first_n`` / ``first_n_message_ids`` scope a share snapshot
    to the first ``first_n`` messages by position (matches ``messages[:first_n]``)."""

    def test_message_in_first_n_membership_by_position(self, pg_conn):
        repo = _repo(pg_conn)
        cid = repo.create("user-1", "c")["id"]
        m0 = repo.append_message(cid, {"prompt": "q0", "response": "a0"})
        m1 = repo.append_message(cid, {"prompt": "q1", "response": "a1"})
        m2 = repo.append_message(cid, {"prompt": "q2", "response": "a2"})
        assert repo.message_in_first_n(cid, m0["id"], 2) is True
        assert repo.message_in_first_n(cid, m1["id"], 2) is True
        assert repo.message_in_first_n(cid, m2["id"], 2) is False

    def test_message_in_first_n_zero_is_empty(self, pg_conn):
        repo = _repo(pg_conn)
        cid = repo.create("user-1", "c")["id"]
        m0 = repo.append_message(cid, {"prompt": "q", "response": "a"})
        assert repo.message_in_first_n(cid, m0["id"], 0) is False

    def test_message_in_first_n_unknown_and_null_ids(self, pg_conn):
        repo = _repo(pg_conn)
        cid = repo.create("user-1", "c")["id"]
        repo.append_message(cid, {"prompt": "q", "response": "a"})
        assert repo.message_in_first_n(cid, str(uuid.uuid4()), 5) is False
        assert repo.message_in_first_n(cid, None, 5) is False
        # A non-UUID id is shape-gated, never poisoning the enclosing txn.
        assert repo.message_in_first_n(cid, "not-a-uuid", 5) is False
        assert pg_conn.execute(text("SELECT 1")).scalar() == 1

    def test_first_n_message_ids_returns_snapshot_set(self, pg_conn):
        repo = _repo(pg_conn)
        cid = repo.create("user-1", "c")["id"]
        m0 = repo.append_message(cid, {"prompt": "q0", "response": "a0"})
        m1 = repo.append_message(cid, {"prompt": "q1", "response": "a1"})
        m2 = repo.append_message(cid, {"prompt": "q2", "response": "a2"})
        assert repo.first_n_message_ids(cid, 2) == {str(m0["id"]), str(m1["id"])}
        assert str(m2["id"]) not in repo.first_n_message_ids(cid, 2)
        assert repo.first_n_message_ids(cid, 0) == set()

    def test_first_n_message_ids_rejects_non_uuid(self, pg_conn):
        repo = _repo(pg_conn)
        assert repo.first_n_message_ids("not-a-uuid", 5) == set()
        assert pg_conn.execute(text("SELECT 1")).scalar() == 1


class TestUpdateMessageAt:
    def test_updates_response(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "c")
        repo.append_message(conv["id"], {"prompt": "q", "response": "old"})
        assert repo.update_message_at(conv["id"], 0, {"response": "new"}) is True
        msg = repo.get_message_at(conv["id"], 0)
        assert msg["response"] == "new"

    def test_update_disallowed_field(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "c")
        repo.append_message(conv["id"], {"prompt": "q", "response": "a"})
        assert repo.update_message_at(conv["id"], 0, {"id": "bad"}) is False

    def test_updates_explicit_timestamp(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "c")
        repo.append_message(conv["id"], {"prompt": "q", "response": "old"})
        ts = datetime.now(timezone.utc)
        assert repo.update_message_at(
            conv["id"], 0, {"response": "new", "timestamp": ts},
        ) is True
        msg = repo.get_message_at(conv["id"], 0)
        assert msg["response"] == "new"
        assert datetime.fromisoformat(msg["timestamp"]) == ts


class TestTruncateAfter:
    def test_truncates_messages(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "c")
        for i in range(5):
            repo.append_message(conv["id"], {"prompt": f"q{i}", "response": f"a{i}"})
        deleted = repo.truncate_after(conv["id"], 2)
        assert deleted == 2
        msgs = repo.get_messages(conv["id"])
        assert len(msgs) == 3
        assert [m["position"] for m in msgs] == [0, 1, 2]


class TestSetFeedback:
    def test_set_feedback(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "c")
        repo.append_message(conv["id"], {"prompt": "q", "response": "a"})
        assert repo.set_feedback(conv["id"], 0, {"text": "thumbs_up"}) is True
        msg = repo.get_message_at(conv["id"], 0)
        assert msg["feedback"] == {"text": "thumbs_up"}

    def test_unset_feedback(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "c")
        repo.append_message(conv["id"], {"prompt": "q", "response": "a"})
        repo.set_feedback(conv["id"], 0, {"text": "thumbs_up"})
        assert repo.set_feedback(conv["id"], 0, None) is True
        msg = repo.get_message_at(conv["id"], 0)
        assert msg["feedback"] is None

    def test_set_feedback_nonexistent_position(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "c")
        assert repo.set_feedback(conv["id"], 99, {"text": "x"}) is False


class TestMessageCount:
    def test_counts_messages(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "c")
        assert repo.message_count(conv["id"]) == 0
        repo.append_message(conv["id"], {"prompt": "q", "response": "a"})
        assert repo.message_count(conv["id"]) == 1


class TestCompressionMetadata:
    def test_set_compression_metadata(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "c")
        meta = {"is_compressed": True, "last_compression_at": "2026-01-01T00:00:00Z"}
        assert repo.update_compression_metadata(conv["id"], "user-1", meta) is True
        fetched = repo.get(conv["id"], "user-1")
        assert fetched["compression_metadata"]["is_compressed"] is True

    def test_set_compression_flags_preserves_points(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "c")
        repo.update_compression_metadata(conv["id"], "user-1", {
            "is_compressed": False,
            "compression_points": [{"summary": "earlier"}],
        })
        assert repo.set_compression_flags(
            conv["id"], is_compressed=True, last_compression_at="2026-01-02",
        ) is True
        fetched = repo.get(conv["id"], "user-1")
        assert fetched["compression_metadata"]["is_compressed"] is True
        assert fetched["compression_metadata"]["last_compression_at"] == "2026-01-02"
        assert fetched["compression_metadata"]["compression_points"] == [
            {"summary": "earlier"}
        ]

    def test_append_compression_point_slices_to_max(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "c")
        for i in range(5):
            assert repo.append_compression_point(
                conv["id"], {"summary": f"p{i}"}, max_points=3,
            ) is True
        fetched = repo.get(conv["id"], "user-1")
        points = fetched["compression_metadata"]["compression_points"]
        assert [p["summary"] for p in points] == ["p2", "p3", "p4"]

    def test_append_compression_point_keeps_the_same_words_about_another_snapshot(self, pg_conn):
        """The saved point is ignored where the new one is used, so it can't stand in for it."""
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "test")
        point = {"query_index": 1, "compressed_summary": "s"}
        for snapshot in (None, "a", "a", "b"):
            repo.append_compression_point(conv["id"], {**point, "history_snapshot": snapshot}, max_points=5)
        points = repo.get(conv["id"], "user-1")["compression_metadata"]["compression_points"]
        assert [p["history_snapshot"] for p in points] == [None, "a", "b"]

    def test_append_compression_point_ignores_an_identical_point(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "c")
        point = {"query_index": 3, "compressed_summary": "S", "original_token_count": 90}
        assert repo.append_compression_point(conv["id"], point, max_points=3) is True
        # Two persist paths used to append the same point twice.
        assert repo.append_compression_point(conv["id"], dict(point), max_points=3) is True
        later = {"query_index": 5, "compressed_summary": "S2", "original_token_count": 40}
        assert repo.append_compression_point(conv["id"], later, max_points=3) is True
        points = repo.get(conv["id"], "user-1")["compression_metadata"]["compression_points"]
        assert [p["query_index"] for p in points] == [3, 5]

    @pytest.mark.fresh_db
    def test_append_compression_point_dedupes_across_concurrent_sessions(self, pg_engine):
        """The duplicate check runs inside the UPDATE, under the row lock, so
        two sessions racing to persist the same point store it once."""
        import threading
        import time

        with pg_engine.connect() as setup:
            with setup.begin():
                conv = _repo(setup).create("user-1", "c")
        point = {"query_index": 3, "compressed_summary": "S", "original_token_count": 90}
        results, errors = [], []

        def append(hold_before_commit):
            try:
                with pg_engine.connect() as conn:
                    with conn.begin():
                        results.append(
                            _repo(conn).append_compression_point(
                                conv["id"], dict(point), max_points=3
                            )
                        )
                        time.sleep(hold_before_commit)
            except Exception as exc:  # pragma: no cover - surfaced by the assertion
                errors.append(exc)

        first = threading.Thread(target=append, args=(0.5,))
        second = threading.Thread(target=append, args=(0.0,))
        first.start()
        time.sleep(0.1)  # second blocks on the row lock until first commits
        second.start()
        first.join()
        second.join()

        assert not errors
        assert results == [True, True]
        with pg_engine.connect() as conn:
            fetched = _repo(conn).get(conv["id"], "user-1")
        points = fetched["compression_metadata"]["compression_points"]
        assert [p["query_index"] for p in points] == [3]


class TestResolveAgentRef:
    """The repo must translate Mongo ObjectId-shaped ``agent_id`` values
    to Postgres UUIDs on ``create`` so that dual-write from the
    ObjectId-era conversation service doesn't silently lose rows."""

    def test_create_translates_objectid_agent_id(self, pg_conn):
        from docsgpt.storage.db.repositories.agents import AgentsRepository

        agent_repo = AgentsRepository(pg_conn)
        legacy_oid = "507f1f77bcf86cd799439099"
        agent = agent_repo.create(
            "user-1", "a", "active", legacy_mongo_id=legacy_oid,
        )
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "chat", agent_id=legacy_oid)
        assert str(conv["agent_id"]) == agent["id"]

    def test_create_passes_through_uuid_agent_id(self, pg_conn):
        from docsgpt.storage.db.repositories.agents import AgentsRepository

        agent_repo = AgentsRepository(pg_conn)
        agent = agent_repo.create("user-1", "a", "active")
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "chat", agent_id=agent["id"])
        assert str(conv["agent_id"]) == agent["id"]

    def test_create_drops_unknown_objectid_agent_id(self, pg_conn):
        # Unknown legacy id resolves to None — the conversation row still
        # inserts (dual_write stays quiet) but without an agent FK.
        repo = _repo(pg_conn)
        conv = repo.create(
            "user-1", "chat", agent_id="507f1f77bcf86cd7994390aa",
        )
        assert conv["agent_id"] is None


class TestResolveAttachmentRefs:
    """``append_message`` and ``update_message_at`` must translate Mongo
    ObjectId attachment ids to PG UUIDs via ``attachments.legacy_mongo_id``.
    Without this, the ``uuid[]`` cast raises and dual_write drops the
    whole message."""

    def _create_attachment(self, pg_conn, legacy: str) -> str:
        from docsgpt.storage.db.repositories.attachments import (
            AttachmentsRepository,
        )

        att = AttachmentsRepository(pg_conn).create(
            "user-1", "a.txt", "/tmp/a.txt", legacy_mongo_id=legacy,
        )
        return att["id"]

    def test_append_translates_objectid_attachments(self, pg_conn):
        att_uuid = self._create_attachment(
            pg_conn, "507f1f77bcf86cd799439011",
        )
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "c")
        msg = repo.append_message(conv["id"], {
            "prompt": "q", "response": "a",
            "attachments": ["507f1f77bcf86cd799439011"],
        })
        assert [str(a) for a in msg["attachments"]] == [att_uuid]

    def test_append_passes_through_uuid_attachments(self, pg_conn):
        att_uuid = self._create_attachment(
            pg_conn, "507f1f77bcf86cd799439022",
        )
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "c")
        msg = repo.append_message(conv["id"], {
            "prompt": "q", "response": "a",
            "attachments": [att_uuid],
        })
        assert [str(a) for a in msg["attachments"]] == [att_uuid]

    def test_append_drops_unknown_objectid_attachments(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "c")
        # Unknown legacy id is silently dropped; message still inserts.
        msg = repo.append_message(conv["id"], {
            "prompt": "q", "response": "a",
            "attachments": ["507f1f77bcf86cd7994390bb"],
        })
        assert list(msg["attachments"] or []) == []

    def test_update_translates_objectid_attachments(self, pg_conn):
        att_uuid = self._create_attachment(
            pg_conn, "507f1f77bcf86cd799439033",
        )
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "c")
        repo.append_message(conv["id"], {"prompt": "q", "response": "a"})
        assert repo.update_message_at(
            conv["id"], 0,
            {"attachments": ["507f1f77bcf86cd799439033"]},
        ) is True
        msg = repo.get_message_at(conv["id"], 0)
        assert [str(a) for a in msg["attachments"]] == [att_uuid]


class TestUpdateMessageFeedback:
    """``feedback`` / ``feedback_timestamp`` must be in the update whitelist
    so continuation-flow re-appends don't silently strip them."""

    def test_update_sets_feedback(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "c")
        repo.append_message(conv["id"], {"prompt": "q", "response": "a"})
        assert repo.update_message_at(
            conv["id"], 0, {"feedback": {"text": "thumbs_up"}},
        ) is True
        msg = repo.get_message_at(conv["id"], 0)
        assert msg["feedback"] == {"text": "thumbs_up"}

    def test_update_clears_feedback(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "c")
        repo.append_message(conv["id"], {"prompt": "q", "response": "a"})
        repo.set_feedback(conv["id"], 0, {"text": "thumbs_up"})
        assert repo.update_message_at(
            conv["id"], 0, {"feedback": None},
        ) is True
        msg = repo.get_message_at(conv["id"], 0)
        assert msg["feedback"] is None


class TestReserveAndFinalizeMessage:
    """Pre-persist (WAL) + finalisation primitives used by save_user_question /
    finalize_message in the answer-streaming path."""

    def test_reserve_message_inserts_pending_row(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-r", "c")
        msg = repo.reserve_message(
            conv["id"],
            prompt="q1",
            placeholder_response="placeholder",
            request_id="req-1",
        )
        assert msg["position"] == 0
        assert msg["status"] == "pending"
        assert msg["request_id"] == "req-1"
        assert msg["prompt"] == "q1"
        assert msg["response"] == "placeholder"

    def test_reserve_message_allocates_next_position(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-r", "c")
        repo.append_message(conv["id"], {"prompt": "q0", "response": "a0"})
        msg = repo.reserve_message(
            conv["id"], prompt="q1", placeholder_response="ph",
        )
        assert msg["position"] == 1

    def test_update_message_by_id_updates_response_and_status(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-r", "c")
        msg = repo.reserve_message(
            conv["id"], prompt="q", placeholder_response="ph",
        )
        outcome = repo.update_message_by_id(
            msg["id"], {"response": "real answer", "status": "complete"},
        )
        assert outcome is MessageUpdateOutcome.UPDATED
        refreshed = repo.get_message_at(conv["id"], 0)
        assert refreshed["response"] == "real answer"
        assert refreshed["status"] == "complete"

    def test_update_message_by_id_writes_metadata_error(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-r", "c")
        msg = repo.reserve_message(
            conv["id"], prompt="q", placeholder_response="ph",
        )
        repo.update_message_by_id(
            msg["id"],
            {"status": "failed", "metadata": {"error": "RuntimeError: boom"}},
        )
        refreshed = repo.get_message_at(conv["id"], 0)
        assert refreshed["status"] == "failed"
        assert refreshed["metadata"]["error"] == "RuntimeError: boom"

    def test_update_message_by_id_rejects_non_uuid(self, pg_conn):
        repo = _repo(pg_conn)
        assert (
            repo.update_message_by_id("not-a-uuid", {"status": "complete"})
            is MessageUpdateOutcome.INVALID
        )

    def test_update_message_by_id_distinguishes_already_complete(self, pg_conn):
        """When the row is already ``complete``, a subsequent
        ``only_if_non_terminal=True`` finalize must report
        ``ALREADY_COMPLETE`` — not ``UPDATED`` and not the generic
        not-found case. The SSE abort handler relies on this to
        journal ``end`` instead of a spurious ``error`` when the
        normal-path finalize wins the race against a client
        disconnect.
        """
        repo = _repo(pg_conn)
        conv = repo.create("user-r", "c")
        msg = repo.reserve_message(
            conv["id"], prompt="q", placeholder_response="ph",
        )
        first = repo.update_message_by_id(
            msg["id"], {"response": "ok", "status": "complete"},
            only_if_non_terminal=True,
        )
        assert first is MessageUpdateOutcome.UPDATED
        second = repo.update_message_by_id(
            msg["id"], {"response": "ok again", "status": "complete"},
            only_if_non_terminal=True,
        )
        assert second is MessageUpdateOutcome.ALREADY_COMPLETE
        # The second attempt must NOT have overwritten anything.
        refreshed = repo.get_message_at(conv["id"], 0)
        assert refreshed["response"] == "ok"

    def test_update_message_by_id_distinguishes_already_failed(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-r", "c")
        msg = repo.reserve_message(
            conv["id"], prompt="q", placeholder_response="ph",
        )
        assert repo.update_message_by_id(
            msg["id"], {"response": "boom", "status": "failed"},
            only_if_non_terminal=True,
        ) is MessageUpdateOutcome.UPDATED
        assert repo.update_message_by_id(
            msg["id"], {"response": "late", "status": "complete"},
            only_if_non_terminal=True,
        ) is MessageUpdateOutcome.ALREADY_FAILED

    def test_update_message_by_id_unknown_uuid_is_not_found(self, pg_conn):
        repo = _repo(pg_conn)
        assert repo.update_message_by_id(
            "00000000-0000-0000-0000-000000000000",
            {"status": "complete"},
            only_if_non_terminal=True,
        ) is MessageUpdateOutcome.NOT_FOUND

    def test_update_message_status_only(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-r", "c")
        msg = repo.reserve_message(
            conv["id"], prompt="q", placeholder_response="ph",
        )
        assert repo.update_message_status(msg["id"], "streaming") is True
        refreshed = repo.get_message_at(conv["id"], 0)
        assert refreshed["status"] == "streaming"

    def test_confirm_executed_tool_calls_flips_status(self, pg_conn):
        from sqlalchemy import text as sql_text
        repo = _repo(pg_conn)
        conv = repo.create("user-r", "c")
        msg = repo.reserve_message(
            conv["id"], prompt="q", placeholder_response="ph",
        )
        # Insert two rows: one 'executed' (should flip), one 'proposed' (no-op).
        pg_conn.execute(
            sql_text(
                "INSERT INTO tool_call_attempts "
                "(call_id, message_id, tool_name, action_name, arguments, status) "
                "VALUES (:cid, CAST(:mid AS uuid), 't', 'a', '{}'::jsonb, :status)"
            ),
            [
                {"cid": "c-exec", "mid": msg["id"], "status": "executed"},
                {"cid": "c-prop", "mid": msg["id"], "status": "proposed"},
            ],
        )
        flipped = repo.confirm_executed_tool_calls(msg["id"])
        assert flipped == 1
        rows = pg_conn.execute(
            sql_text(
                "SELECT call_id, status FROM tool_call_attempts "
                "WHERE message_id = CAST(:mid AS uuid) ORDER BY call_id"
            ),
            {"mid": msg["id"]},
        ).fetchall()
        as_dict = {r[0]: r[1] for r in rows}
        assert as_dict == {"c-exec": "confirmed", "c-prop": "proposed"}

    def test_confirm_executed_tool_calls_no_rows_is_zero(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-r", "c")
        msg = repo.reserve_message(
            conv["id"], prompt="q", placeholder_response="ph",
        )
        # No tool_call_attempts inserted — no-op
        assert repo.confirm_executed_tool_calls(msg["id"]) == 0


class TestConcurrentAppend:
    """Two threads appending to the same conversation must not race on
    ``position``. The migration plan explicitly calls this out as the
    single trickiest invariant, so we exercise it directly with two
    parallel connections."""

    @pytest.mark.fresh_db
    def test_concurrent_appends_get_distinct_positions(self, pg_engine, pg_conn):
        import threading

        # Arrange — one conversation, created inside the outer test txn so
        # it disappears on teardown even if the workers somehow commit.
        # We commit it explicitly so the workers' separate sessions see it.
        repo_setup = _repo(pg_conn)
        conv = repo_setup.create("user-concurrent", "c")
        pg_conn.commit()

        try:
            errors: list[BaseException] = []

            def worker() -> None:
                try:
                    with pg_engine.begin() as worker_conn:
                        ConversationsRepository(worker_conn).append_message(
                            conv["id"], {"prompt": "q", "response": "a"},
                        )
                except BaseException as e:  # noqa: BLE001
                    errors.append(e)

            threads = [threading.Thread(target=worker) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            assert errors == [], f"worker threads errored: {errors}"

            # Assert — the parent row-lock in append_message must have
            # serialised the two inserts so they land at positions {0, 1}.
            with pg_engine.connect() as verify_conn:
                msgs = ConversationsRepository(verify_conn).get_messages(conv["id"])
            positions = sorted(m["position"] for m in msgs)
            assert positions == [0, 1], (
                f"concurrent appends raced; got positions {positions}"
            )
        finally:
            # Clean up — the conversation was committed, so the transaction
            # rollback won't drop it.
            with pg_engine.begin() as cleanup_conn:
                ConversationsRepository(cleanup_conn).delete(
                    conv["id"], "user-concurrent"
                )
                ConversationsRepository(cleanup_conn).delete(
                    conv["id"], "user-concurrent"
                )


class TestSharedWith:
    def test_add_shared_user_by_uuid(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("owner", "c")
        assert repo.add_shared_user(conv["id"], "bob") is True
        fetched = repo.get(conv["id"], "bob")
        assert fetched is not None
        assert "bob" in fetched["shared_with"]

    def test_add_shared_user_is_idempotent(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("owner", "c")
        assert repo.add_shared_user(conv["id"], "bob") is True
        # Second call is a no-op (mirrors Mongo $addToSet semantics).
        assert repo.add_shared_user(conv["id"], "bob") is False
        fetched = repo.get(conv["id"], "bob")
        assert fetched["shared_with"].count("bob") == 1

    def test_add_shared_user_by_legacy_id(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create(
            "owner", "c", legacy_mongo_id="507f1f77bcf86cd799439abc"
        )
        assert repo.add_shared_user("507f1f77bcf86cd799439abc", "bob") is True
        fetched = repo.get(conv["id"], "bob")
        assert "bob" in fetched["shared_with"]

    def test_add_shared_user_empty_user_returns_false(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("owner", "c")
        assert repo.add_shared_user(conv["id"], "") is False

    def test_remove_shared_user(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("owner", "c")
        repo.add_shared_user(conv["id"], "bob")
        repo.add_shared_user(conv["id"], "carol")
        assert repo.remove_shared_user(conv["id"], "bob") is True
        fetched = repo.get(conv["id"], "carol")
        assert fetched["shared_with"] == ["carol"]

    def test_remove_missing_user_returns_false(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("owner", "c")
        assert repo.remove_shared_user(conv["id"], "bob") is False

    def test_remove_shared_user_by_legacy_id(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create(
            "owner", "c", legacy_mongo_id="507f1f77bcf86cd799439def"
        )
        repo.add_shared_user("507f1f77bcf86cd799439def", "bob")
        assert repo.remove_shared_user("507f1f77bcf86cd799439def", "bob") is True
        fetched = repo.get(conv["id"], "owner")
        assert fetched["shared_with"] == []


class TestUuidShapeGate:
    """Regression: a non-UUID conversation id (e.g. a legacy Mongo
    ObjectId still embedded in old client-side state) must never reach
    ``CAST(:id AS uuid)``. The cast raises ``InvalidTextRepresentation``
    on the server and **aborts the enclosing Postgres transaction**,
    making every subsequent query on the same connection fail. These
    tests pin the conservative behaviour: return False/None/0 for
    non-UUID input and leave the transaction usable."""

    @staticmethod
    def _assert_txn_alive(conn) -> None:
        """Subsequent trivial query must succeed — proves the txn wasn't
        poisoned. This is the load-bearing assertion; "returns False"
        alone is insufficient since the old code did exactly that while
        leaving the txn dead."""
        from sqlalchemy import text as _text

        assert conn.execute(_text("SELECT 1")).scalar() == 1

    def test_rename_rejects_legacy_id(self, pg_conn):
        repo = _repo(pg_conn)
        assert repo.rename("507f1f77bcf86cd799439011", "user-1", "new") is False
        self._assert_txn_alive(pg_conn)

    def test_rename_uuid_path_still_works(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("user-1", "old")
        assert repo.rename(created["id"], "user-1", "new") is True

    def test_delete_rejects_legacy_id(self, pg_conn):
        repo = _repo(pg_conn)
        assert repo.delete("507f1f77bcf86cd799439011", "user-1") is False
        self._assert_txn_alive(pg_conn)

    def test_delete_uuid_path_still_works(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("user-1", "c")
        assert repo.delete(created["id"], "user-1") is True

    def test_set_feedback_rejects_legacy_id(self, pg_conn):
        repo = _repo(pg_conn)
        assert repo.set_feedback(
            "507f1f77bcf86cd799439011", 0, {"text": "x"},
        ) is False
        self._assert_txn_alive(pg_conn)

    def test_truncate_after_rejects_legacy_id(self, pg_conn):
        repo = _repo(pg_conn)
        assert repo.truncate_after("507f1f77bcf86cd799439011", 0) == 0
        self._assert_txn_alive(pg_conn)

    def test_set_shared_token_rejects_legacy_id(self, pg_conn):
        repo = _repo(pg_conn)
        assert repo.set_shared_token(
            "507f1f77bcf86cd799439011", "user-1", "tok",
        ) is False
        self._assert_txn_alive(pg_conn)

    def test_update_compression_metadata_rejects_legacy_id(self, pg_conn):
        repo = _repo(pg_conn)
        assert repo.update_compression_metadata(
            "507f1f77bcf86cd799439011", "user-1", {"is_compressed": True},
        ) is False
        self._assert_txn_alive(pg_conn)

    def test_set_compression_flags_rejects_legacy_id(self, pg_conn):
        repo = _repo(pg_conn)
        assert repo.set_compression_flags(
            "507f1f77bcf86cd799439011",
            is_compressed=True,
            last_compression_at="2026-01-01",
        ) is False
        self._assert_txn_alive(pg_conn)

    def test_append_compression_point_rejects_legacy_id(self, pg_conn):
        repo = _repo(pg_conn)
        assert repo.append_compression_point(
            "507f1f77bcf86cd799439011", {"summary": "x"}, max_points=3,
        ) is False
        self._assert_txn_alive(pg_conn)

    def test_get_message_at_rejects_legacy_id(self, pg_conn):
        repo = _repo(pg_conn)
        assert repo.get_message_at("507f1f77bcf86cd799439011", 0) is None
        self._assert_txn_alive(pg_conn)

    def test_rename_rejects_garbage(self, pg_conn):
        repo = _repo(pg_conn)
        assert repo.rename("not-an-id", "user-1", "new") is False
        self._assert_txn_alive(pg_conn)

    def test_get_message_at_uuid_path_still_works(self, pg_conn):
        repo = _repo(pg_conn)
        conv = repo.create("user-1", "c")
        repo.append_message(conv["id"], {"prompt": "q", "response": "a"})
        msg = repo.get_message_at(conv["id"], 0)
        assert msg is not None
        assert msg["prompt"] == "q"


class TestReassignApiKey:
    def test_rewrites_matching_rows_including_null_agent(self, pg_conn):
        # A conversation created from api-key traffic can have api_key set and
        # agent_id NULL; on key rotation it must follow the key so per-agent
        # analytics (api_key OR agent_id) don't orphan it.
        repo = _repo(pg_conn)
        repo.create("owner", "c1", api_key="conv-old")
        repo.create("caller", "c2", api_key="conv-old")
        repo.create("owner", "c3", api_key="conv-other")

        moved = repo.reassign_api_key(old_key="conv-old", new_key="conv-new")
        assert moved == 2

        assert pg_conn.execute(
            text("SELECT COUNT(*) FROM conversations WHERE api_key = 'conv-old'")
        ).scalar() == 0
        assert pg_conn.execute(
            text("SELECT COUNT(*) FROM conversations WHERE api_key = 'conv-new'")
        ).scalar() == 2
        assert pg_conn.execute(
            text("SELECT COUNT(*) FROM conversations WHERE api_key = 'conv-other'")
        ).scalar() == 1

    def test_noop_on_blank_keys(self, pg_conn):
        repo = _repo(pg_conn)
        assert repo.reassign_api_key(old_key="", new_key="x") == 0
        assert repo.reassign_api_key(old_key="x", new_key="") == 0


class TestPatchToolCall:
    def _message(self, conn, tool_calls):
        repo = _repo(conn)
        conv = repo.create("u1", "c")
        msg = repo.append_message(str(conv["id"]), {"prompt": "p", "response": "r", "tool_calls": tool_calls})
        return repo, str(msg["id"])

    def test_merges_into_the_job_entry_only(self, pg_conn):
        repo, message_id = self._message(
            pg_conn,
            [
                {"call_id": "c1", "status": "completed", "result": "a"},
                {"call_id": "c1", "job_id": "j1", "status": "pending", "result": "running"},
                {"call_id": "c2", "status": "completed"},
            ],
        )
        assert repo.patch_tool_call(message_id, "j1", {"status": "completed", "job_status": "completed"}) is True
        row = pg_conn.execute(
            text("SELECT tool_calls FROM conversation_messages WHERE id = CAST(:id AS uuid)"), {"id": message_id}
        ).fetchone()[0]
        assert row[0] == {"call_id": "c1", "status": "completed", "result": "a"}
        assert row[1] == {
            "call_id": "c1", "job_id": "j1", "status": "completed", "result": "running", "job_status": "completed",
        }
        assert row[2] == {"call_id": "c2", "status": "completed"}

    def test_no_matching_entry_leaves_the_row(self, pg_conn):
        repo, message_id = self._message(pg_conn, [{"call_id": "c1"}])
        assert repo.patch_tool_call(message_id, "j9", {"status": "error"}) is False
        assert repo.patch_tool_call("not-a-uuid", "j9", {"status": "error"}) is False


def test_regenerate_sets_cross_process_cancel_flag(pg_conn, monkeypatch):
    from unittest.mock import Mock
    from docsgpt.activity import flags

    client = Mock()
    monkeypatch.setattr(flags, "_stop_redis", lambda: client)
    repo = ConversationsRepository(pg_conn)
    conv = repo.create("u", "chat")
    old = repo.append_message(str(conv["id"]), {"prompt": "q", "response": "", "status": "streaming"})
    repo.truncate_after(str(conv["id"]), -1)
    client.setex.assert_not_called()
    flags.cancel_streams(repo.retired_message_ids)
    client.setex.assert_called_once_with(f"stream_cancel:{old['id']}", 3600, "1")

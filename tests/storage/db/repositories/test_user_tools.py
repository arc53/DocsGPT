"""Tests for UserToolsRepository against a real Postgres instance."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from docsgpt.storage.db.repositories.user_tools import UserToolsRepository


def _repo(conn) -> UserToolsRepository:
    return UserToolsRepository(conn)


def _age(conn, row: dict, days: int) -> None:
    """Make ``row`` ``days`` older: rows created in one transaction share ``created_at``."""
    conn.execute(text("UPDATE user_tools SET created_at = now() - make_interval(days => :d) WHERE id = :id"),
                 {"d": days, "id": row["id"]})


class TestCreate:
    def test_creates_tool(self, pg_conn):
        repo = _repo(pg_conn)
        doc = repo.create("user-1", "my_tool", config={"key": "val"})
        assert doc["user_id"] == "user-1"
        assert doc["name"] == "my_tool"
        assert doc["config"] == {"key": "val"}
        assert doc["id"] is not None

    def test_create_defaults(self, pg_conn):
        """Unspecified metadata fields fall back to safe defaults."""
        repo = _repo(pg_conn)
        doc = repo.create("user-1", "t")
        assert doc["description"] is None
        assert doc["config_requirements"] == {}
        assert doc["actions"] == []
        assert doc["status"] is True

    def test_create_with_display_names(self, pg_conn):
        repo = _repo(pg_conn)
        doc = repo.create("user-1", "t", custom_name="Custom", display_name="Display")
        assert doc["custom_name"] == "Custom"
        assert doc["display_name"] == "Display"

    def test_create_with_metadata_fields(self, pg_conn):
        repo = _repo(pg_conn)
        actions = [{"name": "search", "active": True}]
        requirements = {"api_key": {"required": True, "secret": True}}
        doc = repo.create(
            "user-1", "web",
            description="Search the web",
            actions=actions,
            config_requirements=requirements,
            status=False,
        )
        assert doc["description"] == "Search the web"
        assert doc["actions"] == actions
        assert doc["config_requirements"] == requirements
        assert doc["status"] is False

    def test_create_writes_created_by_and_connector_key(self, pg_conn):
        """A member-mode tool records who added it and which service it signs in to."""
        repo = _repo(pg_conn)
        doc = repo.create(
            "user-1", "mcp_tool", credential_mode="member",
            created_by="user-2", connector_key="github",
        )
        assert doc["created_by"] == "user-2"
        assert doc["connector_key"] == "github"
        assert doc["connection_id"] is None

    def test_create_leaves_connector_key_empty_by_default(self, pg_conn):
        doc = _repo(pg_conn).create("user-1", "t")
        assert doc["connector_key"] is None

    def test_update_never_writes_connector_key(self, pg_conn):
        """Only server code that creates a tool sets its service; update ignores the field."""
        repo = _repo(pg_conn)
        doc = repo.create("user-1", "t", connector_key="github")
        repo.update(doc["id"], "user-1", {"connector_key": "linear"})
        assert repo.get(doc["id"], "user-1")["connector_key"] == "github"


class TestGet:
    def test_get_existing(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("user-1", "t")
        fetched = repo.get(created["id"], "user-1")
        assert fetched["id"] == created["id"]

    def test_get_nonexistent(self, pg_conn):
        repo = _repo(pg_conn)
        assert repo.get("00000000-0000-0000-0000-000000000000", "user-1") is None

    def test_get_wrong_user_returns_none(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("user-1", "t")
        assert repo.get(created["id"], "user-other") is None


def _row_locks(conn) -> int:
    """The ``RowShareLock`` this connection holds on ``user_tools``: taken by ``FOR UPDATE``, not a plain read."""
    return conn.execute(
        text(
            "SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
            "WHERE c.relname = 'user_tools' AND l.mode = 'RowShareLock' AND l.pid = pg_backend_pid()"
        )
    ).scalar()


class TestGetForUpdate:
    def test_a_plain_read_takes_no_row_lock(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("user-1", "t")
        assert repo.get(str(created["id"]), "user-1")["id"] == created["id"]
        assert _row_locks(pg_conn) == 0

    def test_get_locks_the_row(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("user-1", "t")
        assert repo.get(str(created["id"]), "user-1", for_update=True)["id"] == created["id"]
        assert _row_locks(pg_conn) >= 1

    @pytest.mark.parametrize("by_legacy_id", [False, True])
    def test_get_any_locks_the_row_by_either_id(self, pg_conn, by_legacy_id):
        repo = _repo(pg_conn)
        created = repo.create("user-1", "t", legacy_mongo_id="507f1f77bcf86cd799439011")
        tool_id = "507f1f77bcf86cd799439011" if by_legacy_id else str(created["id"])
        assert repo.get_any(tool_id, "user-1", for_update=True)["id"] == created["id"]
        assert _row_locks(pg_conn) >= 1

    def test_another_users_row_is_not_returned(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("user-1", "t")
        assert repo.get_any(str(created["id"]), "user-other", for_update=True) is None

    @pytest.mark.fresh_db
    def test_another_save_waits_for_the_locked_row(self, pg_engine):
        from sqlalchemy.exc import OperationalError

        with pg_engine.connect() as setup, setup.begin():
            tool_id = str(_repo(setup).create("user-1", "t")["id"])
        lock = "SELECT 1 FROM user_tools WHERE id = CAST(:id AS uuid) FOR NO KEY UPDATE NOWAIT"
        with pg_engine.connect() as saving, saving.begin():
            assert str(_repo(saving).get(tool_id, "user-1", for_update=True)["id"]) == tool_id
            with pg_engine.connect() as other, other.begin():
                with pytest.raises(OperationalError):
                    other.execute(text(lock), {"id": tool_id})


class TestListForUser:
    def test_lists_only_own_tools(self, pg_conn):
        repo = _repo(pg_conn)
        repo.create("alice", "t1")
        repo.create("alice", "t2")
        repo.create("bob", "t3")
        results = repo.list_for_user("alice")
        assert len(results) == 2


class TestUpdate:
    def test_updates_name(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("user-1", "old_name")
        repo.update(created["id"], "user-1", {"name": "new_name"})
        fetched = repo.get(created["id"], "user-1")
        assert fetched["name"] == "new_name"

    def test_updates_config(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("user-1", "t", config={"a": 1})
        repo.update(created["id"], "user-1", {"config": {"a": 2, "b": 3}})
        fetched = repo.get(created["id"], "user-1")
        assert fetched["config"] == {"a": 2, "b": 3}

    def test_update_wrong_user_is_noop(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("user-1", "old")
        repo.update(created["id"], "user-other", {"name": "new"})
        fetched = repo.get(created["id"], "user-1")
        assert fetched["name"] == "old"

    def test_ignores_disallowed_fields(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("user-1", "t")
        repo.update(created["id"], "user-1", {"id": "00000000-0000-0000-0000-000000000000"})
        fetched = repo.get(created["id"], "user-1")
        assert fetched["id"] == created["id"]

    def test_updates_metadata_fields(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("user-1", "t", status=True)
        updated_actions = [{"name": "new_action", "active": True}]
        result = repo.update(
            created["id"], "user-1",
            {
                "description": "updated",
                "actions": updated_actions,
                "config_requirements": {"token": {"secret": True}},
                "status": False,
            },
        )
        assert result is True
        fetched = repo.get(created["id"], "user-1")
        assert fetched["description"] == "updated"
        assert fetched["actions"] == updated_actions
        assert fetched["config_requirements"] == {"token": {"secret": True}}
        assert fetched["status"] is False

    def test_update_returns_false_when_no_row_matched(self, pg_conn):
        repo = _repo(pg_conn)
        result = repo.update(
            "00000000-0000-0000-0000-000000000000", "user-1", {"name": "x"}
        )
        assert result is False


class TestListActive:
    def test_filters_to_status_true(self, pg_conn):
        repo = _repo(pg_conn)
        repo.create("u", "on_a", status=True)
        repo.create("u", "off", status=False)
        repo.create("u", "on_b", status=True)
        active = repo.list_active_for_user("u")
        assert {t["name"] for t in active} == {"on_a", "on_b"}

    def test_empty_when_all_inactive(self, pg_conn):
        repo = _repo(pg_conn)
        repo.create("u", "t", status=False)
        assert repo.list_active_for_user("u") == []


class TestLegacyMongoId:
    def test_legacy_id_unique_index_blocks_dupes(self, pg_conn):
        """The partial unique index lets multiple NULLs coexist
        (it's `WHERE legacy_mongo_id IS NOT NULL`) but rejects collisions
        between two real IDs."""
        import sqlalchemy.exc
        from sqlalchemy import text

        # Two NULLs are fine
        pg_conn.execute(
            text(
                "INSERT INTO user_tools (user_id, name) VALUES "
                "('u', 'a'), ('u', 'b')"
            )
        )
        # Same legacy_mongo_id twice is not
        pg_conn.execute(
            text(
                "INSERT INTO user_tools (user_id, name, legacy_mongo_id) "
                "VALUES ('u', 'c', 'oid-1')"
            )
        )
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            pg_conn.execute(
                text(
                    "INSERT INTO user_tools (user_id, name, legacy_mongo_id) "
                    "VALUES ('u', 'd', 'oid-1')"
                )
            )


class TestFindByUserAndName:
    def test_returns_match(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("u", "unique_name")
        found = repo.find_by_user_and_name("u", "unique_name")
        assert found["id"] == created["id"]

    def test_returns_none_when_missing(self, pg_conn):
        repo = _repo(pg_conn)
        assert repo.find_by_user_and_name("u", "does-not-exist") is None

    def test_respects_user_scope(self, pg_conn):
        repo = _repo(pg_conn)
        repo.create("alice", "shared_name")
        assert repo.find_by_user_and_name("bob", "shared_name") is None


class TestLockServerSave:
    @staticmethod
    def _try_lock(conn, user_id, server_url) -> bool:
        return conn.execute(
            text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"user_tools:mcp_server:{user_id}:{server_url}"},
        ).scalar()

    def test_is_reentrant_within_a_transaction(self, pg_conn):
        repo = _repo(pg_conn)
        repo.lock_server_save("u", "https://mcp.example.com/mcp")
        repo.lock_server_save("u", "https://mcp.example.com/mcp")

    @pytest.mark.fresh_db
    def test_holds_one_owners_server_until_the_transaction_ends(self, pg_engine):
        url = "https://mcp.example.com/mcp"
        with pg_engine.connect() as saving:
            with saving.begin():
                _repo(saving).lock_server_save("u", url)
                with pg_engine.connect() as other, other.begin():
                    assert self._try_lock(other, "u", url) is False
                    assert self._try_lock(other, "u", "https://other.example.com/mcp") is True
                    assert self._try_lock(other, "someone-else", url) is True
            with pg_engine.connect() as other, other.begin():
                assert self._try_lock(other, "u", url) is True


class TestDelete:
    def test_deletes_tool(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("user-1", "t")
        deleted = repo.delete(created["id"], "user-1")
        assert deleted is True
        assert repo.get(created["id"], "user-1") is None

    def test_delete_wrong_user_returns_false(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("user-1", "t")
        deleted = repo.delete(created["id"], "user-other")
        assert deleted is False
        assert repo.get(created["id"], "user-1") is not None


class TestBriefListing:
    def test_ids_cover_own_and_extra_rows_newest_first_with_the_tool_type(self, pg_conn):
        repo = _repo(pg_conn)
        own = [repo.create("u", "api_tool", config={"key": "val"}) for _ in range(2)]
        _age(pg_conn, own[0], 1)
        shared = repo.create("other", "mcp_tool")
        repo.create("other", "hidden")
        rows = repo.list_ids_for_user("u", extra_ids=[str(shared["id"]), "not-a-uuid"])
        assert {r["id"] for r in rows} == {str(own[0]["id"]), str(own[1]["id"]), str(shared["id"])}
        assert all(set(r) == {"id", "user_id", "name"} for r in rows)
        assert [r["id"] for r in rows if r["user_id"] == "u"] == [str(own[1]["id"]), str(own[0]["id"])]
        assert next(r for r in rows if r["id"] == str(shared["id"]))["name"] == "mcp_tool"

    def test_brief_rows_carry_names_and_description_and_never_config_or_actions(self, pg_conn):
        repo = _repo(pg_conn)
        first = repo.create("u", "api_tool", custom_name="Users API", display_name="API Tool",
                            description="Lists users", config={"token": "sk-secret"},
                            actions=[{"name": "get_users"}])
        second = repo.create("u", "mcp_tool")
        _age(pg_conn, first, 1)
        rows = repo.list_brief([str(first["id"]), str(second["id"]), "nope"])
        assert rows == [
            {"id": str(second["id"]), "user_id": "u", "name": "mcp_tool", "custom_name": None,
             "display_name": None, "description": None},
            {"id": str(first["id"]), "user_id": "u", "name": "api_tool", "custom_name": "Users API",
             "display_name": "API Tool", "description": "Lists users"},
        ]
        assert repo.list_brief([]) == []

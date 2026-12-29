"""Tests for SourcesRepository against a real Postgres instance."""

from __future__ import annotations

import pytest

from docsgpt.storage.db.repositories.sources import SourcesRepository


def _repo(conn) -> SourcesRepository:
    return SourcesRepository(conn)


class TestCreate:
    def test_creates_source_with_user(self, pg_conn):
        repo = _repo(pg_conn)
        doc = repo.create("my-source", user_id="user-1", type="url")
        assert doc["user_id"] == "user-1"
        assert doc["name"] == "my-source"
        assert doc["type"] == "url"
        assert doc["id"] is not None

    def test_creates_source_with_metadata(self, pg_conn):
        repo = _repo(pg_conn)
        doc = repo.create("src", user_id="u", metadata={"url": "https://example.com"})
        assert doc["metadata"] == {"url": "https://example.com"}

    def test_create_returns_id_and_underscore_id(self, pg_conn):
        repo = _repo(pg_conn)
        doc = repo.create("s", user_id="u")
        assert doc["_id"] == doc["id"]


class TestCreateConnectorFields:
    def test_persists_sync_fields(self, pg_conn):
        repo = _repo(pg_conn)
        doc = repo.create(
            "connector-src",
            user_id="u",
            sync_frequency="daily",
            tokens="1234",
            file_path="/var/lib/docsgpt/u/src",
        )
        # The retriever lives in config.retrieval only.
        assert "retriever" not in doc and "credential_mode" not in doc
        assert doc["sync_frequency"] == "daily"
        # A count sent as text (a worker's form field) is stored as a number.
        assert doc["tokens"] == 1234
        assert doc["file_path"] == "/var/lib/docsgpt/u/src"

    def test_a_count_that_is_not_a_number_is_stored_as_unknown(self, pg_conn):
        repo = _repo(pg_conn)
        doc = repo.create("s", user_id="u", tokens="about 5k")
        assert doc["tokens"] is None
        repo.update(str(doc["id"]), "u", {"tokens": "77.4"})
        assert repo.get(str(doc["id"]), "u")["tokens"] == 77
        repo.update(str(doc["id"]), "u", {"tokens": -3})
        assert repo.get(str(doc["id"]), "u")["tokens"] is None

    def test_remote_data_accepts_dict(self, pg_conn):
        repo = _repo(pg_conn)
        doc = repo.create(
            "s", user_id="u",
            remote_data={"provider": "google_drive", "folder_id": "abc"},
        )
        assert doc["remote_data"] == {"provider": "google_drive", "folder_id": "abc"}

    def test_remote_data_accepts_json_string(self, pg_conn):
        """Legacy Mongo docs store remote_data as a JSON-encoded string."""
        repo = _repo(pg_conn)
        doc = repo.create("s", user_id="u", remote_data='{"provider": "github"}')
        assert doc["remote_data"] == {"provider": "github"}

    def test_remote_data_non_json_string_wrapped(self, pg_conn):
        repo = _repo(pg_conn)
        doc = repo.create("s", user_id="u", remote_data="not-json")
        assert doc["remote_data"] == {"raw": "not-json"}

    def test_persists_language_and_model(self, pg_conn):
        repo = _repo(pg_conn)
        doc = repo.create(
            "src", user_id="u",
            language="english", model="text-embedding-3-small",
        )
        assert doc["language"] == "english"
        assert doc["model"] == "text-embedding-3-small"

    def test_persists_explicit_date(self, pg_conn):
        import datetime

        repo = _repo(pg_conn)
        when = datetime.datetime(2025, 1, 1, 0, 0, 0, tzinfo=datetime.timezone.utc)
        doc = repo.create("src", user_id="u", date=when)
        # ``row_to_dict`` coerces datetimes to ISO strings at the SELECT
        # boundary; round-trip via ``fromisoformat`` to compare values.
        assert datetime.datetime.fromisoformat(doc["date"]) == when

    def test_persists_legacy_mongo_id(self, pg_conn):
        repo = _repo(pg_conn)
        doc = repo.create("src", user_id="u", legacy_mongo_id="oid_xyz")
        assert doc["legacy_mongo_id"] == "oid_xyz"

    def test_directory_structure_and_file_name_map(self, pg_conn):
        repo = _repo(pg_conn)
        dir_struct = {"docs": {"readme.md": {}}}
        name_map = {"abc123_readme.md": "readme.md"}
        doc = repo.create(
            "s", user_id="u",
            directory_structure=dir_struct,
            file_name_map=name_map,
        )
        assert doc["directory_structure"] == dir_struct
        assert doc["file_name_map"] == name_map


class TestCreateConfig:
    def test_default_config_is_empty_when_omitted(self, pg_conn):
        # Empty config == today's behavior: server default + None param → {}.
        doc = _repo(pg_conn).create("s", user_id="u")
        assert doc["config"] == {}

    def test_explicit_config_is_validated_and_persisted(self, pg_conn):
        # Strict-on-write normalizes through SourceConfig, filling defaults.
        doc = _repo(pg_conn).create(
            "s", user_id="u", config={"retrieval": {"chunks": 5}},
        )
        assert doc["config"]["retrieval"]["chunks"] == 5
        assert doc["config"]["chunking"]["max_tokens"] == 1250
        assert doc["config"]["kind"] == "classic"

    def test_invalid_config_rejected_on_create(self, pg_conn):
        import pytest as _pytest

        with _pytest.raises(Exception):
            _repo(pg_conn).create(
                "s", user_id="u", config={"retrieval": {"chunks": "lots"}},
            )


class TestGet:
    def test_get_existing(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("s", user_id="user-1")
        fetched = repo.get(created["id"], "user-1")
        assert fetched["id"] == created["id"]

    def test_get_nonexistent_returns_none(self, pg_conn):
        repo = _repo(pg_conn)
        assert repo.get("00000000-0000-0000-0000-000000000000", "user-1") is None

    def test_get_wrong_user_returns_none(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("s", user_id="user-1")
        assert repo.get(created["id"], "user-other") is None

    def test_no_read_carries_a_retriever(self, pg_conn):
        """The rows a sync, a rebuild or a Website change is queued from have no ``retriever`` key to read."""
        repo = _repo(pg_conn)
        created = repo.create(
            "s", user_id="user-1", legacy_mongo_id="507f1f77bcf86cd799439011",
            config={"retrieval": {"retriever": "hybrid"}},
        )
        repo.update(created["id"], "user-1", {"retriever": "graphrag"})
        sid = str(created["id"])

        rows = [
            repo.get(sid, "user-1"), repo.get_any(sid, "user-1"), repo.get_by_id(sid),
            repo.get_for_update(sid), repo.get_by_legacy_id("507f1f77bcf86cd799439011", "user-1"),
            *repo.list_by_ids([sid]),
        ]

        assert len(rows) == 6
        assert all(row is not None and "retriever" not in row for row in rows)


class TestListForUser:
    def test_lists_only_own_sources(self, pg_conn):
        repo = _repo(pg_conn)
        repo.create("s1", user_id="alice")
        repo.create("s2", user_id="alice")
        repo.create("s3", user_id="bob")
        results = repo.list_for_user("alice")
        assert len(results) == 2
        assert all(r["user_id"] == "alice" for r in results)

    def test_limit_and_offset_paginate_at_sql_level(self, pg_conn):
        repo = _repo(pg_conn)
        for i in range(5):
            repo.create(f"s{i}", user_id="u")
        first = repo.list_for_user("u", limit=2, offset=0)
        second = repo.list_for_user("u", limit=2, offset=2)
        third = repo.list_for_user("u", limit=2, offset=4)
        assert len(first) == 2
        assert len(second) == 2
        assert len(third) == 1
        # All ids should be distinct across the three windows (stable order).
        seen = {r["id"] for r in (first + second + third)}
        assert len(seen) == 5

    def test_search_filter_pushed_into_sql(self, pg_conn):
        repo = _repo(pg_conn)
        repo.create("Alpha doc", user_id="u")
        repo.create("Beta doc", user_id="u")
        repo.create("Gamma alpha", user_id="u")
        # Case-insensitive substring on name.
        results = repo.list_for_user("u", search_term="alpha")
        names = sorted(r["name"] for r in results)
        assert names == ["Alpha doc", "Gamma alpha"]

    def test_search_filter_escapes_like_wildcards(self, pg_conn):
        repo = _repo(pg_conn)
        repo.create("100% coverage", user_id="u")
        repo.create("anything else", user_id="u")
        # ``%`` in input must not match everything.
        results = repo.list_for_user("u", search_term="100%")
        assert len(results) == 1
        assert results[0]["name"] == "100% coverage"

    def test_search_filter_escapes_underscore(self, pg_conn):
        repo = _repo(pg_conn)
        repo.create("foo_bar", user_id="u")
        repo.create("fooXbar", user_id="u")
        results = repo.list_for_user("u", search_term="foo_bar")
        assert len(results) == 1
        assert results[0]["name"] == "foo_bar"

    def test_unknown_sort_field_falls_back_safely(self, pg_conn):
        repo = _repo(pg_conn)
        repo.create("a", user_id="u")
        repo.create("b", user_id="u")
        # Passing a non-whitelisted column must not raise or execute as SQL.
        results = repo.list_for_user(
            "u", sort_field="nonexistent; DROP TABLE sources--",
        )
        assert len(results) == 2

    def test_sort_by_name_asc(self, pg_conn):
        repo = _repo(pg_conn)
        repo.create("charlie", user_id="u")
        repo.create("alpha", user_id="u")
        repo.create("bravo", user_id="u")
        results = repo.list_for_user("u", sort_field="name", sort_order="asc")
        assert [r["name"] for r in results] == ["alpha", "bravo", "charlie"]

    def test_sort_by_tokens_is_numeric_with_uncounted_last(self, pg_conn):
        repo = _repo(pg_conn)
        repo.create("big", user_id="u", tokens=1200)
        repo.create("small", user_id="u", tokens="999")
        repo.create("uncounted", user_id="u")
        repo.create("tiny", user_id="u", tokens=5)
        desc = repo.list_for_user("u", sort_field="tokens", sort_order="desc")
        asc = repo.list_for_user("u", sort_field="tokens", sort_order="asc")
        assert [r["name"] for r in desc] == ["big", "small", "tiny", "uncounted"]
        assert [r["name"] for r in asc] == ["tiny", "small", "big", "uncounted"]

    def test_stable_order_with_id_tiebreaker(self, pg_conn):
        """Rows with identical sort keys still paginate deterministically."""
        repo = _repo(pg_conn)
        import datetime
        same_date = datetime.datetime(2025, 1, 1, tzinfo=datetime.timezone.utc)
        for i in range(6):
            repo.create(f"dup-{i}", user_id="u", date=same_date)

        # Union of two adjacent windows must be distinct (no row overlap,
        # no row missed) — this fails without an id tiebreaker.
        first = repo.list_for_user("u", limit=3, offset=0)
        second = repo.list_for_user("u", limit=3, offset=3)
        ids = {r["id"] for r in first} | {r["id"] for r in second}
        assert len(ids) == 6


class TestBriefListing:
    def test_ids_cover_own_and_extra_rows_newest_first_without_blobs(self, pg_conn):
        repo = _repo(pg_conn)
        own = [repo.create(f"s{i}", user_id="u", directory_structure={"a.md": {}}) for i in range(2)]
        shared = repo.create("theirs", user_id="other")
        repo.create("hidden", user_id="other")
        rows = repo.list_ids_for_user("u", extra_ids=[str(shared["id"]), "not-a-uuid"])
        assert {r["id"] for r in rows} == {str(own[0]["id"]), str(own[1]["id"]), str(shared["id"])}
        assert all(set(r) == {"id", "user_id"} for r in rows)
        assert rows == repo.list_ids_for_user("u", extra_ids=[str(shared["id"])])
        listed = [r["id"] for r in repo.list_for_user("u", extra_ids=[str(shared["id"])])]
        assert [r["id"] for r in rows] == listed

    def test_brief_rows_carry_scalars_and_ingest_status_in_listing_order(self, pg_conn):
        from sqlalchemy import text

        repo = _repo(pg_conn)
        done = repo.create("done", user_id="u", type="local", tokens="1200", directory_structure={"a.md": {}})
        busy = repo.create("busy", user_id="u", type="url")
        pg_conn.execute(
            text(
                "INSERT INTO ingest_chunk_progress (source_id, total_chunks, embedded_chunks, last_index) "
                "VALUES (CAST(:sid AS uuid), 10, 2, 1)"
            ),
            {"sid": str(busy["id"])},
        )
        rows = repo.list_brief([str(done["id"]), str(busy["id"]), "nope"])
        assert [r["id"] for r in rows] == [r["id"] for r in repo.list_for_user("u")]
        by_id = {r["id"]: r for r in rows}
        assert set(by_id[str(done["id"])]) == {"id", "user_id", "name", "type", "tokens", "ingest_status"}
        assert by_id[str(done["id"])]["ingest_status"] is None and by_id[str(done["id"])]["tokens"] == 1200
        assert by_id[str(busy["id"])] == {"id": str(busy["id"]), "user_id": "u", "name": "busy", "type": "url",
                                          "tokens": None, "ingest_status": "processing"}
        assert repo.list_brief([]) == []

    def test_directory_structure_of_one_source(self, pg_conn):
        repo = _repo(pg_conn)
        src = repo.create("s", user_id="u", directory_structure={"a.md": {"token_count": 1}})
        bare = repo.create("bare", user_id="u")
        assert repo.get_directory_structure(str(src["id"])) == {"a.md": {"token_count": 1}}
        assert repo.get_directory_structure(str(bare["id"])) is None
        assert repo.get_directory_structure("not-a-uuid") is None


class TestCountForUser:
    def test_returns_zero_for_no_rows(self, pg_conn):
        repo = _repo(pg_conn)
        assert repo.count_for_user("nobody") == 0

    def test_counts_only_own_rows(self, pg_conn):
        repo = _repo(pg_conn)
        repo.create("x", user_id="alice")
        repo.create("y", user_id="alice")
        repo.create("z", user_id="bob")
        assert repo.count_for_user("alice") == 2
        assert repo.count_for_user("bob") == 1

    def test_count_matches_filtered_list(self, pg_conn):
        repo = _repo(pg_conn)
        for name in ("alpha-1", "alpha-2", "beta-3"):
            repo.create(name, user_id="u")
        listed = repo.list_for_user("u", search_term="alpha")
        count = repo.count_for_user("u", search_term="alpha")
        assert count == len(listed) == 2


class TestSharesFilePath:
    def test_another_owners_source_of_the_folder_counts(self, pg_conn):
        repo = _repo(pg_conn)
        mine = str(repo.create("docs", user_id="u", file_path="inputs/u/docs")["id"])
        repo.create("docs", user_id="someone-else", file_path="inputs/u/docs")
        assert repo.shares_file_path(mine, "inputs/u/docs") is True

    def test_a_source_does_not_share_with_itself_or_other_folders(self, pg_conn):
        repo = _repo(pg_conn)
        mine = str(repo.create("docs", user_id="u", file_path="inputs/u/docs")["id"])
        repo.create("docs2", user_id="u", file_path="inputs/u/docs-2")
        repo.create("site", user_id="u")
        assert repo.shares_file_path(mine, "inputs/u/docs") is False


class TestMarkSyncIndexed:
    def _source(self, pg_conn, generation="g1"):
        repo = _repo(pg_conn)
        src = repo.create("docs", user_id="u")
        repo.update(str(src["id"]), "u", {"sync_manifest": {
            "version": 1, "generation": generation, "indexed_generation": None,
            "files": {"a.md": {"path": "a.md", "sha256": "0" * 64}},
        }})
        return repo, str(src["id"])

    def test_sets_the_indexed_generation_and_keeps_the_rest(self, pg_conn):
        repo, sid = self._source(pg_conn)

        assert repo.mark_sync_indexed(sid, "g1") is True

        manifest = repo.get(sid, "u")["sync_manifest"]
        assert manifest["indexed_generation"] == "g1"
        assert manifest["files"] == {"a.md": {"path": "a.md", "sha256": "0" * 64}}

    def test_another_generation_is_left_alone(self, pg_conn):
        repo, sid = self._source(pg_conn, generation="g2")

        assert repo.mark_sync_indexed(sid, "g1") is False
        assert repo.get(sid, "u")["sync_manifest"]["indexed_generation"] is None

    def test_a_record_being_written_is_left_alone(self, pg_conn):
        repo, sid = self._source(pg_conn)
        manifest = repo.get(sid, "u")["sync_manifest"]
        repo.update(sid, "u", {"sync_manifest": {**manifest, "writing": True}})

        assert repo.mark_sync_indexed(sid, "g1") is False
        assert repo.get(sid, "u")["sync_manifest"]["indexed_generation"] is None

        repo.update(sid, "u", {"sync_manifest": {**manifest, "writing": False}})
        assert repo.mark_sync_indexed(sid, "g1") is True

    def test_no_manifest_or_generation_does_nothing(self, pg_conn):
        repo = _repo(pg_conn)
        src = repo.create("docs", user_id="u")

        assert repo.mark_sync_indexed(str(src["id"]), "g1") is False
        assert repo.mark_sync_indexed(str(src["id"]), None) is False
        assert repo.mark_sync_indexed("not-a-uuid", "g1") is False
        assert repo.get(str(src["id"]), "u")["sync_manifest"] is None


class TestUpdate:
    def test_updates_name(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("old", user_id="u")
        repo.update(created["id"], "u", {"name": "new"})
        fetched = repo.get(created["id"], "u")
        assert fetched["name"] == "new"

    def test_updates_metadata(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("s", user_id="u", metadata={"a": 1})
        repo.update(created["id"], "u", {"metadata": {"a": 2, "b": 3}})
        fetched = repo.get(created["id"], "u")
        assert fetched["metadata"] == {"a": 2, "b": 3}

    def test_updates_sync_frequency_and_ignores_a_retriever_field(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("s", user_id="u", sync_frequency="never")
        # A worker's form still names a retriever; the config is its only record.
        repo.update(created["id"], "u", {"retriever": "hybrid", "sync_frequency": "weekly"})
        fetched = repo.get(created["id"], "u")
        assert "retriever" not in fetched
        assert fetched["sync_frequency"] == "weekly"

    def test_updates_remote_data_from_string(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("s", user_id="u")
        repo.update(created["id"], "u", {"remote_data": '{"provider": "notion"}'})
        fetched = repo.get(created["id"], "u")
        assert fetched["remote_data"] == {"provider": "notion"}

    def test_update_disallowed_field_is_noop(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("s", user_id="u")
        repo.update(created["id"], "u", {"id": "00000000-0000-0000-0000-000000000000"})
        fetched = repo.get(created["id"], "u")
        assert fetched["id"] == created["id"]

    def test_update_wrong_user_is_noop(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("old", user_id="u")
        repo.update(created["id"], "other-user", {"name": "new"})
        fetched = repo.get(created["id"], "u")
        assert fetched["name"] == "old"


class TestRemoveMetadataKey:
    def test_drops_one_key_and_keeps_the_others(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("s", user_id="u", metadata={"sync_state": "ok", "rechunk_pending": True})

        assert repo.remove_metadata_key(created["id"], "u", "rechunk_pending") is True

        assert repo.get(created["id"], "u")["metadata"] == {"sync_state": "ok"}

    def test_wrong_user_is_a_noop(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("s", user_id="u", metadata={"rechunk_pending": True})

        assert repo.remove_metadata_key(created["id"], "other", "rechunk_pending") is False
        assert repo.get(created["id"], "u")["metadata"] == {"rechunk_pending": True}


class TestSetMetadataKey:
    def test_sets_one_key_and_keeps_the_others(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("s", user_id="u", metadata={"sync_state": "paused_reconnect"})

        assert repo.set_metadata_key(created["id"], "u", "website", {"pages": 9}) is True

        fetched = repo.get(created["id"], "u")
        assert fetched["metadata"] == {"sync_state": "paused_reconnect", "website": {"pages": 9}}

    def test_replaces_the_key_on_a_second_write(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("s", user_id="u")
        repo.set_metadata_key(created["id"], "u", "website", {"pages": 9})
        repo.set_metadata_key(created["id"], "u", "website", {"pages": 3})

        assert repo.get(created["id"], "u")["metadata"] == {"website": {"pages": 3}}

    def test_wrong_user_is_a_noop(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("s", user_id="u")

        assert repo.set_metadata_key(created["id"], "other", "website", {"pages": 9}) is False
        assert repo.get(created["id"], "u")["metadata"] == {}


class TestDelete:
    def test_deletes_source(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("s", user_id="u")
        deleted = repo.delete(created["id"], "u")
        assert deleted is True
        assert repo.get(created["id"], "u") is None

    def test_delete_nonexistent_returns_false(self, pg_conn):
        repo = _repo(pg_conn)
        deleted = repo.delete("00000000-0000-0000-0000-000000000000", "u")
        assert deleted is False

    def test_delete_wrong_user_returns_false(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("s", user_id="u")
        deleted = repo.delete(created["id"], "other-user")
        assert deleted is False
        assert repo.get(created["id"], "u") is not None


class TestGetForUpdate:
    def test_reads_and_locks_the_row(self, pg_conn):
        from sqlalchemy import text

        repo = _repo(pg_conn)
        created = repo.create("s", user_id="u", directory_structure={"a.md": {"token_count": 1}})
        row = repo.get_for_update(str(created["id"]), "u")
        assert row["directory_structure"] == {"a.md": {"token_count": 1}}
        # The row stays locked until this transaction ends.
        locked = pg_conn.execute(
            text(
                "SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
                "WHERE c.relname = 'sources' AND l.mode = 'RowShareLock' AND l.pid = pg_backend_pid()"
            )
        ).scalar()
        assert locked >= 1

    def test_scoped_to_the_owner_when_given(self, pg_conn):
        repo = _repo(pg_conn)
        created = repo.create("s", user_id="u")
        assert repo.get_for_update(str(created["id"]), "other") is None
        # Unscoped: the caller has already checked access (a team member).
        assert repo.get_for_update(str(created["id"]))["id"] == created["id"]

    def test_a_non_uuid_is_none(self, pg_conn):
        assert _repo(pg_conn).get_for_update("not-a-uuid", "u") is None


class TestClearSyncIndexed:
    def test_forgets_the_indexed_generation_and_keeps_the_rest(self, pg_conn):
        repo = _repo(pg_conn)
        src = repo.create("docs", user_id="u")
        sid = str(src["id"])
        repo.update(sid, "u", {"sync_manifest": {
            "version": 1, "generation": "g1", "indexed_generation": "g1", "files": {"a.md": {"path": "a.md"}},
        }})

        repo.clear_sync_indexed(sid)

        manifest = repo.get(sid, "u")["sync_manifest"]
        assert manifest["indexed_generation"] is None
        assert manifest["generation"] == "g1" and manifest["files"] == {"a.md": {"path": "a.md"}}

    def test_a_source_without_a_manifest_is_left_alone(self, pg_conn):
        repo = _repo(pg_conn)
        src = repo.create("docs", user_id="u")

        repo.clear_sync_indexed(str(src["id"]))
        repo.clear_sync_indexed("not-a-uuid")

        assert repo.get(str(src["id"]), "u")["sync_manifest"] is None


class TestCounts:
    def test_update_stores_the_index_totals(self, pg_conn):
        repo = _repo(pg_conn)
        src = repo.create("s", user_id="u")
        repo.update(str(src["id"]), "u", {"tokens": 30, "chunk_count": "3", "byte_size": 120})
        row = repo.get(str(src["id"]), "u")
        assert (row["tokens"], row["chunk_count"], row["byte_size"]) == (30, 3, 120)

    def test_adjust_moves_counted_totals_and_never_below_zero(self, pg_conn):
        repo = _repo(pg_conn)
        src = repo.create("s", user_id="u", tokens=30)
        repo.update(str(src["id"]), "u", {"chunk_count": 3, "byte_size": 120})
        assert repo.adjust_counts(str(src["id"]), tokens=5, chunks=1, byte_size=20)
        row = repo.get(str(src["id"]), "u")
        assert (row["tokens"], row["chunk_count"], row["byte_size"]) == (35, 4, 140)
        repo.adjust_counts(str(src["id"]), tokens=-100, chunks=-1, byte_size=-20)
        row = repo.get(str(src["id"]), "u")
        assert (row["tokens"], row["chunk_count"], row["byte_size"]) == (0, 3, 120)

    def test_adjust_leaves_an_uncounted_total_unknown(self, pg_conn):
        repo = _repo(pg_conn)
        src = repo.create("s", user_id="u", tokens=10)
        repo.adjust_counts(str(src["id"]), tokens=2, chunks=1, byte_size=4)
        row = repo.get(str(src["id"]), "u")
        # One chunk more than an unknown number is still unknown.
        assert (row["tokens"], row["chunk_count"], row["byte_size"]) == (12, None, None)
        assert repo.adjust_counts("not-a-uuid", chunks=1) is False


class TestUpdatedAt:
    """``updated_at`` moves for a change to the source, not for operational writes."""

    _OLD = "2020-01-01T00:00:00+00:00"

    def _aged(self, pg_conn) -> tuple:
        from sqlalchemy import text

        repo = _repo(pg_conn)
        src = repo.create("s", user_id="u")
        pg_conn.execute(
            text("UPDATE sources SET updated_at = CAST(:old AS timestamptz) WHERE id = CAST(:id AS uuid)"),
            {"old": self._OLD, "id": str(src["id"])},
        )
        return repo, str(src["id"])

    def _year(self, repo, source_id) -> int:
        return int(str(repo.get(source_id, "u")["updated_at"])[:4])

    def test_operational_writes_keep_it(self, pg_conn):
        import datetime

        repo, sid = self._aged(pg_conn)
        repo.set_metadata_key(sid, "u", "sync_failures", {"count": 1})
        repo.remove_metadata_key(sid, "u", "sync_failures")
        repo.move_sync_slot(sid, "2026-01-01T00:00:00Z", None)
        repo.review_injection(sid, "a" * 64, True, 10)
        repo.update(sid, "u", {"date": datetime.datetime.now(datetime.timezone.utc), "metadata": {"ocr": {}}})
        assert self._year(repo, sid) == 2020

    def test_a_change_to_the_source_moves_it(self, pg_conn):
        repo, sid = self._aged(pg_conn)
        repo.update(sid, "u", {"name": "renamed"})
        assert self._year(repo, sid) > 2020

    @pytest.mark.parametrize("totals, delta", [
        ("tokens = NULL, chunk_count = NULL, byte_size = NULL", (5, 1, 20)),  # uncounted: NULL stays NULL
        ("chunk_count = 3, byte_size = 100", (0, 0, 0)),  # an edit to text of the same size
    ])
    def test_a_chunk_write_moves_it_whatever_the_totals_do(self, pg_conn, totals, delta):
        """A chunk added, edited or deleted by hand changes the content even when no total changes."""
        from sqlalchemy import text

        repo = _repo(pg_conn)
        sid = str(repo.create("s", user_id="u")["id"])
        pg_conn.execute(text(f"UPDATE sources SET {totals} WHERE id = CAST(:id AS uuid)"), {"id": sid})
        pg_conn.execute(
            text("UPDATE sources SET updated_at = CAST(:old AS timestamptz) WHERE id = CAST(:id AS uuid)"),
            {"old": self._OLD, "id": sid},
        )
        tokens, chunks, size = delta
        assert repo.adjust_counts(sid, tokens=tokens, chunks=chunks, byte_size=size)
        assert self._year(repo, sid) > 2020
        if delta[1]:
            row = repo.get(sid, "u")
            assert (row["tokens"], row["chunk_count"], row["byte_size"]) == (None, None, None)

    def test_a_settings_write_moves_it_even_when_nothing_differs(self, pg_conn):
        # Re-enabling GraphRAG writes the same config; the extraction key needs a new date.
        repo, sid = self._aged(pg_conn)
        config = repo.get(sid, "u")["config"]
        repo.update(sid, "u", {"config": config})
        assert self._year(repo, sid) > 2020

    def test_last_synced_at_sorts_like_date(self, pg_conn):
        import datetime

        repo = _repo(pg_conn)
        repo.create("older", user_id="u", date=datetime.datetime(2024, 1, 1, tzinfo=datetime.timezone.utc))
        repo.create("newer", user_id="u", date=datetime.datetime(2025, 1, 1, tzinfo=datetime.timezone.utc))
        rows = repo.list_for_user("u", sort_field="last_synced_at", sort_order="asc")
        assert [r["name"] for r in rows] == ["older", "newer"]

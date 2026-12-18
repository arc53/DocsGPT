"""pgvector's keyword index on a mocked connection: failures, the Redis cache and the empty answers."""

import hashlib
from unittest.mock import MagicMock, patch

import pytest

from docsgpt.vectorstore import pgvector as pgvector_module
from docsgpt.vectorstore.lexical import LexicalStatus
from tests.vectorstore.test_index_lock import LockRedis, _Down
from tests.vectorstore.test_pgvector import _make_store

pytestmark = pytest.mark.unit


class _Redis:
    """The few Redis calls the cache makes, in memory."""

    def __init__(self, fail=False):
        self.data = {}
        self.fail = fail

    def mget(self, keys):
        if self.fail:
            raise ConnectionError("down")
        return [self.data.get(key) for key in keys]

    def pipeline(self):
        redis = self

        class _Pipe:
            def set(self, key, value, ex=None):
                redis.data[key] = value.encode() if isinstance(value, str) else value

            def execute(self):
                if redis.fail:
                    raise ConnectionError("down")

        return _Pipe()

    def incr(self, key):
        if self.fail:
            raise ConnectionError("down")
        self.data[key] = str(int(self.data.get(key, 0)) + 1).encode()
        return int(self.data[key])  # as Redis gives it


@pytest.fixture
def redis(monkeypatch):
    client = _Redis()
    monkeypatch.setattr(pgvector_module, "_redis", lambda: client)
    return client


class TestCache:
    def test_status_is_read_once_then_cached_until_a_committed_write(self, redis):
        store, _, cursor, _ = _make_store(source_id="s")
        cursor.fetchall.return_value = [(4, 4, 3.5)]
        assert store.lexical_status() == LexicalStatus(4, 4, 3.5)
        cursor.fetchall.return_value = [(9, 0, 0.0)]
        assert store.lexical_status() == LexicalStatus(4, 4, 3.5)
        store._write_lexical(MagicMock(), [(1, "text", {})])
        # Not yet committed: a status read now is from before the write.
        assert store.lexical_status() == LexicalStatus(4, 4, 3.5)
        store._bump_generation()
        assert store.lexical_status() == LexicalStatus(9, 0, 0.0)
        store._bump_generation()  # nothing written since: the generation stays
        assert redis.data[store._generation_key()] == b"1"

    def test_a_garbled_cached_status_is_read_again(self, redis):
        store, _, cursor, _ = _make_store(source_id="s")
        redis.data[store._status_cache_key()] = b"{not json"
        cursor.fetchall.return_value = [(2, 2, 1.0)]
        assert store.lexical_status().ready

    def test_frequencies_are_cached_per_term_under_the_chunk_count(self, redis):
        store, _, cursor, _ = _make_store(source_id="s")
        cursor.fetchall.return_value = [(3, 0)]
        assert store.lexical_df(["ik10", "zz9", "it's"], 10) == {"ik10": 3, "zz9": 0}
        cursor.execute.reset_mock()
        assert store.lexical_df(["ik10", "zz9"], 10) == {"ik10": 3, "zz9": 0}
        cursor.execute.assert_not_called()
        assert store.lexical_df(["it's"], 10) == {}

    def test_a_redis_outage_only_costs_the_cache(self, monkeypatch):
        monkeypatch.setattr(pgvector_module, "_redis", lambda: _Redis(fail=True))
        store, _, cursor, _ = _make_store(source_id="s")
        cursor.fetchall.return_value = [(1, 1, 2.0)]
        assert store.lexical_status().ready
        store._write_lexical(MagicMock(), [(1, "x", {})])
        store._bump_generation()

    def test_no_redis_at_all(self, monkeypatch):
        monkeypatch.setattr("docsgpt.cache.get_redis_instance", MagicMock(side_effect=RuntimeError("no redis")))
        assert pgvector_module._redis() is None
        assert pgvector_module._cache_get(["a"]) == [None]
        pgvector_module._cache_set({"a": "1"}, 10)
        pgvector_module._cache_incr("a")


class TestWrites:
    def test_a_failed_index_write_rolls_back_and_drops_the_old_row(self, redis):
        store, _, _, _ = _make_store(source_id="s")
        cursor = MagicMock()
        cursor.executemany.side_effect = RuntimeError("no table")
        assert store._write_lexical(cursor, [(1, "text", {})]) is False
        statements = [call.args[0] for call in cursor.execute.call_args_list]
        assert statements == [
            "SAVEPOINT docsgpt_lexical;",
            "ROLLBACK TO SAVEPOINT docsgpt_lexical;",
            "SAVEPOINT docsgpt_lexical;",
            "DELETE FROM documents_lexical WHERE id = ANY(%s);",
            "RELEASE SAVEPOINT docsgpt_lexical;",
        ]
        assert cursor.execute.call_args_list[3].args[1] == ([1],)

    def test_a_rollback_that_fails_too_fails_the_write(self, redis):
        store, _, _, _ = _make_store(source_id="s")
        cursor = MagicMock()
        cursor.execute.side_effect = [None, RuntimeError("aborted")]
        cursor.executemany.side_effect = RuntimeError("no table")
        with pytest.raises(RuntimeError, match="aborted"):
            store._write_lexical(cursor, [(1, "text", {})])

    def test_a_savepoint_that_cannot_open_fails_the_write(self, redis):
        store, _, _, _ = _make_store(source_id="s")
        cursor = MagicMock()
        cursor.execute.side_effect = RuntimeError("canceling statement due to statement timeout")
        with pytest.raises(RuntimeError, match="statement timeout"):
            store._lexical_statement(cursor, "UPDATE x", ())
        cursor.executemany.assert_not_called()

    def test_a_chunk_write_whose_savepoint_cannot_open_is_rolled_back(self, redis):
        store, conn, cursor, emb = _make_store(source_id="s")
        cursor.fetchone.return_value = (1,)
        cursor.execute.side_effect = lambda sql, *a: (_ for _ in ()).throw(RuntimeError("cancel")) \
            if sql.startswith("SAVEPOINT") else None
        with pytest.raises(RuntimeError, match="cancel"):
            store.add_texts(["text"], [{}])
        conn.commit.assert_not_called()
        conn.rollback.assert_called_once()

    def test_nothing_to_write_or_reindex(self, redis):
        store, _, _, _ = _make_store(source_id="s")
        cursor = MagicMock()
        assert store._write_lexical(cursor, []) is True
        store._reindex_lexical(cursor, [])
        cursor.execute.assert_not_called()

    def test_a_backfill_batch_that_cannot_write_raises_and_rolls_back(self, redis):
        store, conn, cursor, _ = _make_store(source_id="s")
        cursor.fetchall.return_value = [(1, "text", {})]
        with patch.object(store, "_write_lexical", return_value=False):
            with pytest.raises(RuntimeError, match="could not write"):
                store.index_lexical_batch()
        conn.rollback.assert_called_once()

    def test_a_backfill_batch_reports_where_to_resume(self, redis):
        store, conn, cursor, _ = _make_store(source_id="s")
        cursor.fetchall.return_value = [(4, "a", {}), (9, "b", {})]
        cursor.fetchone.return_value = (False,)
        with patch.object(store, "_write_lexical", return_value=True):
            assert store.index_lexical_batch(limit=2) == (2, 9)
            assert store.index_lexical_batch(limit=5) == (2, None)
        conn.rollback.side_effect = RuntimeError("gone")
        cursor.execute.side_effect = RuntimeError("down")
        with pytest.raises(RuntimeError, match="down"):
            store.index_lexical_batch()


class TestEmptyAnswers:
    def test_ranking_without_terms_or_documents_reads_nothing(self):
        store, _, cursor, _ = _make_store(source_id="s")
        assert store.lexical_rank({}, [], 5, 1.0) == []
        assert store.lexical_rank({"a1": 1.0}, ["zz"], 5, 1.0) == []
        assert store.lexical_rank({"a1": 1.0}, ["a1"], 0, 1.0) == []
        assert store.lexical_rank({"a1": 1.0}, ["a1"], 5, 1.0, doc_keys=[]) == []
        assert store.lexical_rank({"a1": 1.0}, ["a1"], 5, 1.0, doc_ids=[]) == []
        assert store.lexical_dense([0.1], 5, []) == []
        assert store.chunks_of_documents(["", None]) == []
        cursor.execute.assert_not_called()

    def test_documents_are_read_by_their_metadata(self):
        store, _, cursor, _ = _make_store(source_id="s")
        cursor.fetchall.return_value = [(7, "text", {"source": "a.md"}), (8, "other", {"source": "b.md"})]
        rows = store.chunks_of_documents(["a.md"])
        assert rows == [{"doc_id": "7", "text": "text", "metadata": {"source": "a.md"}}]
        sql = cursor.execute.call_args_list[-1].args[0]
        # Not layout-ready (no side tables here): matched by the key in the metadata, read once per row.
        assert "btrim(x.m->>'doc_id') <> ''" in sql and "documents_layout_v1" not in sql


def test_pending_sources_need_a_database(monkeypatch):
    monkeypatch.setattr(pgvector_module.settings, "PGVECTOR_CONNECTION_STRING", None)
    monkeypatch.setattr(pgvector_module.settings, "POSTGRES_URI", None)
    with pytest.raises(ValueError, match="PGVECTOR_CONNECTION_STRING"):
        pgvector_module.lexical_pending_sources()


def test_pending_sources_fall_back_to_the_app_database(monkeypatch):
    monkeypatch.setattr(pgvector_module.settings, "PGVECTOR_CONNECTION_STRING", None)
    monkeypatch.setattr(pgvector_module.settings, "POSTGRES_URI", "postgresql+psycopg://u:p@h/db")
    psycopg = MagicMock()
    cursor = psycopg.connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
    cursor.fetchall.side_effect = [[("a", 5), ("b", 2)], [("a", 5), ("b", 1)]]
    with patch.dict("sys.modules", {"psycopg": psycopg}):
        assert pgvector_module.lexical_pending_sources() == {"b": 1}
    assert psycopg.connect.call_args.args[0].startswith("postgresql://")



class TestSecondReview:
    def test_deletes_move_the_generation_on(self, redis):
        store, _, cursor, _ = _make_store(source_id="s")
        cursor.rowcount = 2
        store.delete_chunk("1")
        store.delete_chunks(["1", "2"])
        store.delete_chunks_by_source_path("a.md")
        store.delete_index()
        assert redis.data[store._generation_key()] == b"4"

    def test_nothing_deleted_moves_nothing(self, redis):
        store, _, cursor, _ = _make_store(source_id="s")
        cursor.rowcount = 0
        store.delete_chunk("1")
        assert store._generation_key() not in redis.data

    def test_a_batch_short_of_its_limit_with_locked_chunks_left_is_not_done(self, redis):
        store, _, cursor, _ = _make_store(source_id="s")
        cursor.fetchall.return_value = []
        cursor.fetchone.return_value = (True,)
        assert store.index_lexical_batch(after_id=7, limit=10) == (0, 7)
        cursor.fetchone.return_value = (False,)
        assert store.index_lexical_batch(after_id=7, limit=10) == (0, None)

    def test_chunk_counts_need_no_index_table(self, monkeypatch):
        psycopg = MagicMock()
        cursor = psycopg.connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
        cursor.fetchall.return_value = [("a", 3)]
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.chunk_counts_by_source(connection_string="postgresql://x/y") == {"a": 3}
        assert all("to_regclass" not in str(call) for call in cursor.execute.call_args_list)

    def test_documents_are_read_in_document_order(self):
        store, _, cursor, _ = _make_store(source_id="s")
        cursor.fetchall.return_value = []
        store.chunks_of_documents(["d"])
        sql = cursor.execute.call_args.args[0]
        assert "CASE WHEN jsonb_typeof(x.m->'ordinal') = 'number' THEN (x.m->>'ordinal')::numeric END AS o" in sql
        assert "ORDER BY o NULLS LAST, d.id LIMIT %s) " in sql
        assert sql.endswith("ORDER BY c.o NULLS LAST, c.id;")


def _md5(key):
    return hashlib.md5(key.encode("utf-8")).hexdigest()


class TestDocumentKeyIndex:
    """Reading a document's chunks through ``(source_id, md5(document key))``."""

    def test_documents_are_read_by_the_key_hash_with_the_key_as_the_exact_check(self):
        store, _, cursor, _ = _make_store(source_id="s")
        cursor.fetchall.return_value = []
        store.chunks_of_documents(["b.md", "café.md", "b.md", ""])
        sql, params = cursor.execute.call_args.args
        # The md5 on the column (where the index matches it), the exact key on the copy read once per row.
        column, copy = pgvector_module.document_key_sql("d.metadata"), pgvector_module.document_key_sql("x.m")
        assert f"WHERE d.source_id = %s AND md5({column}) = ANY(%s) AND {copy} = ANY(%s) " in sql
        assert "CROSS JOIN LATERAL (SELECT jsonb_path_query_first(d.metadata, '$') AS m OFFSET 0) x" in sql
        assert params == ("s", sorted([_md5("b.md"), _md5("café.md")]), ["b.md", "café.md"], 5000)

    def test_the_query_and_the_index_share_one_expression(self):
        key = pgvector_module.document_key_sql("meta")
        assert key == (
            "CASE WHEN jsonb_typeof(meta->'doc_id') = 'string' AND btrim(meta->>'doc_id') <> '' "
            "THEN meta->>'doc_id' ELSE meta->>'source' END"
        )
        assert pgvector_module.document_key_index_sql("chunks", "meta") == (
            f"CREATE INDEX IF NOT EXISTS chunks_source_doc_key_idx ON chunks (source_id, md5({key}));"
        )
        assert pgvector_module.document_key_index_sql("chunks", "meta", concurrently=True).startswith(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS chunks_source_doc_key_idx "
        )

    @pytest.mark.parametrize("empty", [True, False])
    def test_create_schema_builds_the_source_order_index_on_an_empty_table_only(self, empty):
        from docsgpt.vectorstore.pgvector import PGVectorStore

        conn, cursor = MagicMock(), MagicMock()
        conn.cursor.return_value = cursor
        cursor.fetchall.return_value = [("documents_source_order_idx",)]
        cursor.fetchone.return_value = (empty,)
        PGVectorStore.create_schema(conn, dimension=8)
        built = [call.args[0] for call in cursor.execute.call_args_list if call.args[0].startswith("CREATE INDEX")]
        assert built == ([pgvector_module.source_order_index_sql("documents")] if empty else [])
        assert pgvector_module.source_order_index_sql("documents", concurrently=True) == (
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS documents_source_order_idx ON documents (source_id, id);"
        )

    @pytest.mark.parametrize("empty", [True, False])
    def test_create_schema_builds_it_on_an_empty_table_only(self, empty):
        from docsgpt.vectorstore.pgvector import PGVectorStore

        conn, cursor = MagicMock(), MagicMock()
        conn.cursor.return_value = cursor
        cursor.fetchall.return_value = [("documents_source_doc_key_idx",)]
        cursor.fetchone.return_value = (empty,)
        PGVectorStore.create_schema(conn, dimension=8)
        statements = [call.args[0] for call in cursor.execute.call_args_list]
        assert "SELECT NOT EXISTS (SELECT 1 FROM documents);" in statements
        built = [sql for sql in statements if sql.startswith("CREATE INDEX")]
        assert built == ([pgvector_module.document_key_index_sql("documents", "metadata")] if empty else [])
        conn.commit.assert_not_called()

    def test_create_schema_runs_no_index_ddl_on_an_existing_schema(self):
        """``CREATE INDEX IF NOT EXISTS`` locks its table first, so it would wait out a concurrent build."""
        from docsgpt.vectorstore.pgvector import PGVectorStore

        conn, cursor = MagicMock(), MagicMock()
        conn.cursor.return_value = cursor
        cursor.fetchall.return_value = []
        PGVectorStore.create_schema(conn, dimension=8)
        statements = [call.args[0] for call in cursor.execute.call_args_list]
        assert not any("CREATE INDEX" in sql for sql in statements)
        assert "SELECT NOT EXISTS (SELECT 1 FROM documents);" not in statements
        (lookup, *_) = [call for call in cursor.execute.call_args_list if "unnest" in call.args[0]]
        assert lookup.args[1] == ([
            "documents_source_id_idx", "documents_text_fts_idx", "documents_lexical_terms_idx",
            "documents_lexical_source_doc_idx", "documents_source_doc_key_idx", "documents_source_order_idx",
        ],)


class _RecordingLockRedis(LockRedis):
    """A ``LockRedis`` that records each ``set`` of the build lock."""

    def __init__(self):
        super().__init__()
        self.sets = []

    def set(self, key, value, nx=False, xx=False, ex=None):
        self.sets.append({"key": key, "nx": nx, "ex": ex})
        return super().set(key, value, nx=nx, xx=xx, ex=ex)


_LOCK = "docsgpt:vectors:doc_key_index_lock:documents"
_TABLE = ("documents",)
_CREATE = pgvector_module.document_key_index_sql("documents", "metadata", concurrently=True)
_DROP = "DROP INDEX CONCURRENTLY IF EXISTS documents_source_doc_key_idx;"
_PROGRESS = "pg_stat_progress_create_index"


_OID = 4242


def _row(index, oid=_OID):
    return None if index is None else (oid, index)


def _state(index, building=False, then=..., then_oid=_OID):
    """The ``fetchone`` answers of one ``_document_key_index_state``.

    ``index`` is None (missing), True (valid) or False (invalid); ``then`` is
    what the second read of it, after the progress check, finds (``index`` by
    default), with the index's oid ``then_oid``.
    """
    if index is True:
        return [_TABLE, _row(True)]
    if building:
        return [_TABLE, _row(index), (True,)]
    return [_TABLE, _row(index), (False,), _row(index if then is ... else then, then_oid)]


def _build(fetches, redis="fake", fail_on=None):
    """Run ``ensure_document_key_index`` on a mocked connection; ``(outcome, statements, psycopg, redis)``."""
    psycopg = MagicMock()
    cursor = psycopg.connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
    cursor.fetchone.side_effect = fetches
    statements = []
    if redis == "fake":
        redis = _RecordingLockRedis()
    held_during = []

    def execute(sql, params=None):
        statements.append(sql)
        if "CREATE INDEX" in sql and isinstance(redis, LockRedis):
            held_during.append(redis.get(_LOCK) is not None)
        if fail_on and fail_on in sql:
            raise RuntimeError("build failed")

    cursor.execute.side_effect = execute
    with patch.dict("sys.modules", {"psycopg": psycopg}), patch(
        "docsgpt.vectorstore.index_lock.get_redis_instance", return_value=redis
    ), patch("docsgpt.vectorstore.index_lock._RENEW_SECONDS", 3600):
        try:
            outcome = pgvector_module.ensure_document_key_index(connection_string="postgresql://x/y")
        except RuntimeError as exc:
            outcome = exc
    if isinstance(redis, LockRedis):
        redis.held_during_build = held_during
    return outcome, statements, psycopg, redis


def _ddl(statements):
    return [sql for sql in statements if "CREATE INDEX" in sql or "DROP INDEX" in sql]


class TestConcurrentBuild:
    def test_runs_on_an_autocommit_connection_without_a_session_lock(self):
        _, statements, psycopg, _ = _build(_state(None) + _state(None))
        assert psycopg.connect.call_args.args == ("postgresql://x/y",)
        assert psycopg.connect.call_args.kwargs == {"autocommit": True}
        # Behind a transaction pooler a session advisory lock leaks onto a pooled server connection.
        assert not any("advisory" in sql for sql in statements)

    def test_a_valid_index_is_left_alone_without_taking_the_lock(self):
        outcome, statements, _, redis = _build(_state(True))
        assert outcome == "present"
        assert not _ddl(statements) and redis.sets == []

    def test_a_missing_index_is_built_concurrently_under_the_lock(self):
        outcome, statements, _, redis = _build(_state(None) + _state(None))
        assert outcome == "built"
        assert _ddl(statements) == [_CREATE]
        assert redis.held_during_build == [True]
        # Taken once, only if free, with an expiry; released after the build.
        assert redis.sets == [{"key": _LOCK, "nx": True, "ex": 600}]
        assert redis.get(_LOCK) is None

    def test_an_invalid_index_is_dropped_concurrently_and_built_again(self):
        outcome, statements, _, redis = _build(_state(False) + _state(False))
        assert outcome == "rebuilt"
        assert _ddl(statements) == [_DROP, _CREATE]
        assert redis.held_during_build == [True]

    def test_a_lock_another_process_holds_skips_the_build_and_is_left_held(self):
        redis = _RecordingLockRedis()
        redis.set(_LOCK, "another-build", nx=True, ex=600)
        outcome, statements, _, _ = _build(_state(None), redis=redis)
        assert outcome == "locked"
        assert not _ddl(statements)
        assert redis.get(_LOCK) == b"another-build"

    def test_an_invalid_index_another_backend_is_building_is_not_dropped(self):
        # A concurrent build's index is invalid until it ends; with no lock (no
        # Redis, or another install's Redis) it must not be taken for a failed one.
        outcome, statements, _, redis = _build(_state(False, building=True))
        assert outcome == "locked"
        assert not _ddl(statements) and redis.sets == []
        assert any(_PROGRESS in sql for sql in statements)

    def test_a_build_begun_while_the_lock_was_taken_is_left_alone(self):
        outcome, statements, _, redis = _build(_state(False) + _state(False, building=True))
        assert outcome == "locked"
        assert not _ddl(statements)
        assert redis.get(_LOCK) is None

    def test_an_index_built_while_the_lock_was_taken_is_left_alone(self):
        outcome, statements, _, _ = _build(_state(None) + _state(True))
        assert outcome == "present"
        assert not _ddl(statements)

    def test_an_index_a_build_finished_between_the_reads_is_left_alone(self):
        # Invalid at the first read, the build ended before the progress check: the valid index stays.
        outcome, statements, _, redis = _build(_state(False, then=True))
        assert outcome == "present"
        assert not _ddl(statements) and redis.sets == []

    def test_the_same_holds_under_the_lock(self):
        outcome, statements, _, _ = _build(_state(False) + _state(False, then=True))
        assert outcome == "present"
        assert not _ddl(statements)

    @pytest.mark.parametrize(
        "first, then_oid", [(None, _OID), (False, _OID + 1)], ids=["appeared", "replaced"]
    )
    def test_an_invalid_index_begun_between_the_reads_is_left_to_its_build(self, first, then_oid):
        # No build seen, but by the second read an invalid index is there that was not
        # at the first: a build begun since, not a failed one.
        outcome, statements, _, redis = _build(_state(first, then=False, then_oid=then_oid))
        assert outcome == "locked"
        assert not _ddl(statements) and redis.sets == []

    def test_no_table_builds_nothing(self):
        outcome, statements, _, redis = _build([(None,)])
        assert outcome == "no_table"
        assert not _ddl(statements) and redis.sets == []

    def test_a_failed_build_raises_and_releases_the_lock(self):
        outcome, _, _, redis = _build(_state(None) + _state(None), fail_on="CREATE INDEX CONCURRENTLY")
        assert isinstance(outcome, RuntimeError)
        assert redis.get(_LOCK) is None

    @pytest.mark.parametrize("redis", [None, _Down()], ids=["no-redis", "redis-down"])
    def test_without_a_working_redis_it_builds_unlocked(self, redis):
        outcome, statements, _, _ = _build(_state(None) + _state(None), redis=redis)
        assert outcome == "built"
        assert _ddl(statements) == [_CREATE]

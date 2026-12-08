"""pgvector's keyword index on a mocked connection: failures, the Redis cache and the empty answers."""

from unittest.mock import MagicMock, patch

import pytest

from docsgpt.vectorstore import pgvector as pgvector_module
from docsgpt.vectorstore.lexical import LexicalStatus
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
        assert "btrim(metadata->>'doc_id') <> ''" in sql and "documents_lexical" not in sql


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
        assert "ORDER BY CASE WHEN jsonb_typeof(metadata->'ordinal') = 'number'" in cursor.execute.call_args.args[0]

"""pgvector's latency work on a mocked connection: the SQL it sends, its parameters and its fallbacks.

The live tests (``test_pgvector_side_tables_live``) run the same paths against
a real pgvector; these pin the statements where CI has none.
"""

import time
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import UUID

import pytest

from docsgpt.vectorstore import pgconn
from docsgpt.vectorstore import pgvector as pgvector_module
from docsgpt.vectorstore.document_class import Document, LeanDocument
from docsgpt.vectorstore.lexical import LEXICAL_VERSION, LexicalStatus
from tests.vectorstore.test_pgvector import _make_store

pytestmark = pytest.mark.unit


def _md5(key):
    return pgvector_module._md5(key)


def _uuid(key):
    return UUID(_md5(key))


class _Redis:
    """The Redis calls the lexical caches make, in memory."""

    def __init__(self):
        self.data = {}
        self.ttl = {}

    def mget(self, keys):
        return [self.data.get(key) for key in keys]

    def get(self, key):
        return self.data.get(key)

    def delete(self, *keys):
        for key in keys:
            self.data.pop(key, None)

    def incr(self, key):
        self.data[key] = str(int(self.data.get(key, 0)) + 1).encode()
        return int(self.data[key])  # as Redis gives it

    def pipeline(self):
        redis = self

        class _Pipe:
            def set(self, key, value, ex=None):
                redis.data[key] = value.encode() if isinstance(value, str) else value

            def incr(self, key):
                redis.incr(key)

            def expire(self, key, seconds):
                redis.ttl[key] = seconds

            def execute(self):
                return None

        return _Pipe()


@pytest.fixture
def redis(monkeypatch):
    client = _Redis()
    monkeypatch.setattr(pgvector_module, "_redis", lambda: client)
    return client


#: The side tables' generation (their OIDs and their triggers') the mocked catalog answers with.
GENERATION = "16401.16410.16420.16421"
#: Markers made at epoch 0, over those side tables, at the source's generation 0.
DENSE_MARK = f"0:dense:{GENERATION}:0".encode()
LAYOUT_MARK = f"0:layout:{GENERATION}:0".encode()


def _usable(store, layout=True, dense=True):
    """As if the store had looked its side tables up and found them usable by its role."""
    pgvector_module._SIDE_TABLES[(store._connection_string, store._table_name)] = (
        time.monotonic(), (layout, dense), GENERATION,
    )


def _with_side_tables(conn, layout=True, dense=True, generation=GENERATION):
    conn.execute.return_value.fetchone.return_value = (layout, dense, generation)


def _sql(cursor):
    return [str(call.args[0]) for call in cursor.execute.call_args_list]


class TestDenseSearch:
    def test_the_hnsw_ordered_query_has_no_tie_break(self):
        """A column after the distance would stop an HNSW index from returning rows in its own order."""
        store, _, _, _ = _make_store()
        for lean in (False, True):
            assert store._nearest_sql(None, lean).endswith("ORDER BY embedding <=> %s::vector LIMIT %s;")

    def test_it_is_never_prepared_and_a_lean_search_reads_no_text(self):
        store, _, cursor, _ = _make_store()
        cursor.fetchall.return_value = [(7, "", {"doc_id": "a"}, 0.25)]
        hits = store.search_with_scores("q", k=1, query_vector=[0.1], lean=True)
        sql = cursor.execute.call_args.args[0]
        assert cursor.execute.call_args.kwargs == {"prepare": False}
        assert "SELECT id, '' AS text, CASE WHEN jsonb_typeof(metadata) = 'object' THEN metadata - 'parent_text' " \
               "ELSE metadata END, (embedding <=> %s::vector)" in sql
        assert isinstance(hits[0][0], LeanDocument) and hits[0][0].doc_id == "7" and hits[0][1] == 0.75

    def test_a_short_answer_counts_no_further_than_k(self):
        store, _, cursor, _ = _make_store(source_id="s")
        cursor.fetchall.side_effect = [[], [(7, "t", {}, 0.1)]]
        cursor.fetchone.return_value = (1,)
        hits = store.search_with_scores("q", k=80, query_vector=[0.1], lean=True)
        count = next(call for call in cursor.execute.call_args_list if "count(*)" in call.args[0])
        assert count.args == (
            "SELECT count(*) FROM (SELECT 1 FROM documents WHERE source_id = %s LIMIT %s) available;", ("s", 80),
        )
        exact = [call.args[0] for call in cursor.execute.call_args_list if call.args[0].startswith("SELECT id, ''")]
        assert len(exact) == 2, "the exact rerun reads lean rows too"
        assert isinstance(hits[0][0], LeanDocument)


class TestAutocommitReads:
    @staticmethod
    def _conn(status="IDLE"):
        conn = SimpleNamespace(autocommit=False, info=SimpleNamespace(transaction_status=SimpleNamespace(name=status)))
        return conn

    def test_a_read_alone_runs_in_autocommit_and_sets_it_back(self):
        conn = self._conn()
        seen = []
        with pgvector_module.PGVectorStore._autocommit_read(conn):
            seen.append(conn.autocommit)
        assert seen == [True] and conn.autocommit is False

    def test_a_failing_read_sets_autocommit_back(self):
        conn = self._conn()

        def read():
            with pgvector_module.PGVectorStore._autocommit_read(conn):
                raise RuntimeError("relation does not exist")

        with pytest.raises(RuntimeError):
            read()
        assert conn.autocommit is False

    def test_a_connection_in_a_transaction_is_left_alone(self):
        conn = self._conn("INTRANS")
        with pgvector_module.PGVectorStore._autocommit_read(conn):
            assert conn.autocommit is False

    def test_a_connection_already_in_autocommit_is_left_alone(self):
        conn = self._conn()
        conn.autocommit = True
        with pgvector_module.PGVectorStore._autocommit_read(conn):
            pass
        assert conn.autocommit is True

    def test_writes_still_commit(self):
        store, conn, cursor, _ = _make_store()
        cursor.rowcount = 3
        assert store._run_statement("DELETE FROM documents WHERE id = %s;", (1,)) == 3
        conn.commit.assert_called_once()


class TestSideTableLookup:
    def test_it_is_asked_once_when_both_exist_with_their_triggers(self):
        store, conn, _, _ = _make_store()
        _with_side_tables(conn)
        assert store._side_tables() == (True, True)
        assert store._side_tables() == (True, True)
        assert conn.execute.call_count == 1
        sql, params = conn.execute.call_args.args
        assert "indisvalid" in sql and "pg_trigger" in sql and "tgenabled <> 'D'" in sql
        # This role must be allowed to read them too, else it reads the old way; and the table its path finds
        # must be the one beside the vectors table, which the triggers keep.
        assert sql.count("has_table_privilege(to_regclass(%s), 'SELECT')") == 2
        assert sql.count("relnamespace") == 4
        generation, generation_params = pgvector_module.side_generation_sql("documents")
        assert sql.endswith(f", {generation};")
        # Both triggers for the layout too: the chunk trigger keeps its rows' documents and positions.
        assert params == (
            "documents_layout_order_idx", "documents_lexical", "documents_lexical_side_rows",
            "documents", "documents_side_rows", "documents_layout", "documents_layout", "documents",
            "documents_dense_doc_idx", "documents_lexical", "documents_lexical_side_rows",
            "documents", "documents_side_rows", "documents_dense", "documents_dense", "documents",
            *generation_params,
        )
        assert store._side_generation() == GENERATION

    def test_a_missing_one_is_asked_for_again_after_a_while(self, monkeypatch):
        store, conn, _, _ = _make_store()
        _with_side_tables(conn, dense=False)
        assert store._side_tables() == (True, False)
        assert store._side_tables() == (True, False)
        assert conn.execute.call_count == 1
        later = time.monotonic() + pgvector_module.SIDE_TABLE_RECHECK_SECONDS + 1
        monkeypatch.setattr(pgvector_module.time, "monotonic", lambda: later)
        _with_side_tables(conn)
        assert store._side_tables() == (True, True)

    def test_found_both_it_looks_again_after_a_while_for_tables_made_again(self, monkeypatch):
        store, conn, _, _ = _make_store()
        _with_side_tables(conn)
        assert store._side_generation() == GENERATION
        later = time.monotonic() + pgvector_module.SIDE_TABLE_RECHECK_SECONDS + 1
        monkeypatch.setattr(pgvector_module.time, "monotonic", lambda: later)
        _with_side_tables(conn, generation="16401.17000.16420.17001")
        assert store._side_tables() == (True, True) and conn.execute.call_count == 2
        assert store._side_generation() == "16401.17000.16420.17001"

    def test_a_failed_lookup_reads_the_old_way(self):
        store, conn, _, _ = _make_store()
        conn.execute.side_effect = RuntimeError("down")
        assert store._side_tables() == (False, False)
        assert pgvector_module._SIDE_TABLES == {}

    def test_inside_a_transaction_it_runs_under_a_savepoint(self):
        store, conn, cursor, _ = _make_store()
        conn.info.transaction_status.name = "INTRANS"
        conn.cursor.return_value.__enter__.return_value = cursor
        cursor.fetchone.return_value = (True, False, GENERATION)
        assert store._side_tables() == (True, False)
        statements = _sql(cursor)
        assert statements[0] == "SAVEPOINT docsgpt_probe;" and statements[-1] == "RELEASE SAVEPOINT docsgpt_probe;"
        conn.execute.assert_not_called()

    def test_a_failure_inside_a_transaction_returns_to_its_savepoint(self):
        """The caller's transaction stays usable, so its COMMIT still keeps its writes."""
        store, conn, cursor, _ = _make_store()
        conn.info.transaction_status.name = "INTRANS"
        conn.cursor.return_value.__enter__.return_value = cursor

        def execute(sql, *args):
            if "pg_index" in str(sql):
                raise RuntimeError("improper qualified name")

        cursor.execute.side_effect = execute
        assert store._side_tables() == (False, False)
        statements = _sql(cursor)
        assert len(statements) == 3 and "pg_index" in statements[1]
        assert (statements[0], statements[2]) == ("SAVEPOINT docsgpt_probe;", "ROLLBACK TO SAVEPOINT docsgpt_probe;")


def _known_identity(store, identity="abcdefabcdef"):
    """As if the store had read its database's identity from the meta table."""
    pgvector_module._DB_IDENTITIES[store._connection_string] = identity


class TestStatus:
    @pytest.fixture(autouse=True)
    def _identity(self):
        pgvector_module._DB_IDENTITIES["postgresql://user:pass@localhost/db"] = "abcdefabcdef"

    def test_without_the_databases_identity_no_marker_is_set_or_trusted(self, redis):
        """A stand-in name is out of the sweep's reach: the status is counted every time, as before."""
        pgvector_module._DB_IDENTITIES.clear()
        store, conn, cursor, _ = _make_store(source_id="s")
        _with_side_tables(conn)
        cursor.fetchall.return_value = [(5, 5, 2.0, 0, 0)]
        assert store.lexical_status().ready
        assert not any(key.startswith("docsgpt:lexical:ready:") for key in redis.data)
        redis.data[store._ready_key()] = DENSE_MARK
        redis.incr(store._generation_key())
        store.lexical_status()
        assert "SELECT (SELECT count(*) FROM documents" in cursor.execute.call_args.args[0]

    def test_with_the_side_tables_it_counts_their_missing_rows(self, redis):
        store, conn, cursor, _ = _make_store(source_id="s")
        _with_side_tables(conn)
        cursor.fetchall.return_value = [(5, 5, 2.0, 1, 2)]
        assert store.lexical_status() == LexicalStatus(5, 5, 2.0, 1, 2)
        sql, params = cursor.execute.call_args.args
        assert "LEFT JOIN documents_layout y ON y.id = l.id LEFT JOIN documents_dense x ON x.id = l.id" in sql
        assert "count(*) FILTER (WHERE y.id IS NULL), count(*) FILTER (WHERE x.id IS NULL)" in sql
        assert params == ("s", "s", LEXICAL_VERSION)
        assert store._ready_key() not in redis.data, "not complete: no marker"

    def test_a_complete_source_is_marked_and_then_counted_by_its_layout_rows(self, redis):
        store, conn, cursor, _ = _make_store(source_id="s")
        _with_side_tables(conn)
        cursor.fetchall.return_value = [(5, 5, 2.0, 0, 0)]
        assert store.lexical_status().ready
        assert redis.data[store._ready_key()] == DENSE_MARK
        # A write of this version moves the generation on and carries the marker with it: the next status
        # reads the layout rows alone.
        store._lexical_written = True
        store._bump_generation()
        assert redis.data[store._ready_key()] == DENSE_MARK[:-1] + b"1"
        cursor.fetchall.return_value = [(6, 3.0)]
        status = store.lexical_status()
        assert status == LexicalStatus(6, 6, 3.0, 0, 0)
        sql, params = cursor.execute.call_args.args
        assert sql == ("SELECT count(*), COALESCE(avg(length), 0) FROM documents_layout "
                       "WHERE source_id = %s AND version = %s;")
        assert params == ("s", LEXICAL_VERSION)
        assert store.dense_ready() and store.layout_ready()

    def test_a_marker_of_an_older_epoch_is_ignored(self, redis):
        """A write that left the source incomplete moved the epoch on after its commit."""
        store, conn, cursor, _ = _make_store(source_id="s")
        _with_side_tables(conn)
        cursor.fetchall.return_value = [(5, 5, 2.0, 0, 0)]
        store.lexical_status()
        store._invalidate_ready()
        assert redis.data[store._epoch_key()] == b"1"
        assert redis.ttl[store._epoch_key()] == pgvector_module.READY_EPOCH_TTL
        redis.incr(store._generation_key())
        cursor.fetchall.return_value = [(6, 5, 2.0, 0, 0)]
        assert store.lexical_status() == LexicalStatus(6, 5, 2.0, 0, 0), "counted in full"
        assert "SELECT (SELECT count(*) FROM documents" in cursor.execute.call_args.args[0]

    def test_a_marker_over_side_tables_made_again_is_ignored(self, redis):
        """Dropped and made again (a new vector width), they hold none of the rows the marker vouched for."""
        store, conn, cursor, _ = _make_store(source_id="s")
        _with_side_tables(conn)
        cursor.fetchall.return_value = [(5, 5, 2.0, 0, 0)]
        store.lexical_status()
        assert redis.data[store._ready_key()] == DENSE_MARK
        pgvector_module._SIDE_TABLES.clear()  # a process started after
        _with_side_tables(conn, generation="16401.17000.16420.17001")
        redis.incr(store._generation_key())
        cursor.fetchall.return_value = [(5, 5, 2.0, 0, 5)]
        assert store.lexical_status() == LexicalStatus(5, 5, 2.0, 0, 5), "counted in full"
        assert not store.dense_ready()

    def test_a_writer_that_knows_nothing_of_the_marker_voids_it(self, redis):
        """An older version during a rolling deploy: its failed index write moves the generation, not the epoch."""
        store, conn, cursor, _ = _make_store(source_id="s")
        _with_side_tables(conn)
        cursor.fetchall.return_value = [(5, 5, 2.0, 0, 0)]
        store.lexical_status()
        redis.incr(store._generation_key())  # all such a writer does
        cursor.fetchall.return_value = [(6, 5, 2.0, 0, 0)]
        assert store.lexical_status() == LexicalStatus(6, 5, 2.0, 0, 0), "counted in full"

    def test_a_failed_write_of_this_version_carries_no_marker(self, redis):
        store, conn, cursor, _ = _make_store(source_id="s")
        _with_side_tables(conn)
        cursor.fetchall.return_value = [(5, 5, 2.0, 0, 0)]
        store.lexical_status()
        store._lexical_written = store._index_incomplete = True
        store._bump_generation()
        assert redis.data[store._ready_key()] == DENSE_MARK, "left at its generation"
        assert "_last_status" not in store.__dict__, "its own status is read again"

    def test_a_status_cached_before_the_sweep_moved_the_epoch_is_counted_again(self, redis):
        store, conn, cursor, _ = _make_store(source_id="s")
        _with_side_tables(conn)
        cursor.fetchall.return_value = [(5, 5, 2.0, 0, 0)]
        store.lexical_status()
        pgvector_module.invalidate_ready("documents", ["s"])  # the sweep found it incomplete
        cursor.fetchall.return_value = [(6, 5, 2.0, 0, 0)]
        again = pgvector_module.PGVectorStore.__new__(pgvector_module.PGVectorStore)
        again.__dict__.update({k: v for k, v in store.__dict__.items() if k != "_last_status"})
        assert again.lexical_status() == LexicalStatus(6, 5, 2.0, 0, 0)

    def test_a_role_that_may_not_read_them_is_not_ready_on_another_roles_cached_status(self, redis):
        store, conn, cursor, _ = _make_store(source_id="s")
        store._last_status = LexicalStatus(5, 5, 2.0, 0, 0)  # as another role cached it
        _usable(store, layout=False, dense=False)
        assert not store.layout_ready() and not store.dense_ready()

    def test_a_writer_that_could_not_read_the_identity_still_voids_the_marker(self, redis):
        """It reached the database by another DSN, or could not read the meta table: one epoch for all."""
        store, conn, cursor, _ = _make_store(source_id="s")
        _with_side_tables(conn)
        cursor.fetchall.return_value = [(5, 5, 2.0, 0, 0)]
        store.lexical_status()
        writer, _, _, _ = _make_store(source_id="s", connection_string="postgresql://writer@pooler:6432/db")
        assert not pgvector_module.identity_known(writer._connection_string)
        writer._index_incomplete = True
        writer._bump_generation()
        assert writer._epoch_key() == store._epoch_key() == "docsgpt:lexical:epoch:documents:s"
        redis.incr(store._generation_key())
        cursor.fetchall.return_value = [(6, 5, 2.0, 0, 0)]
        assert store.lexical_status() == LexicalStatus(6, 5, 2.0, 0, 0), "counted in full"

    def test_the_epoch_is_read_before_the_count(self, redis):
        """A count that saw the source before a failed write's commit is marked with the epoch before its move."""
        store, conn, cursor, _ = _make_store(source_id="s")
        _with_side_tables(conn)

        def count_then_a_failed_write_commits():
            store._invalidate_ready()
            return [(5, 5, 2.0, 0, 0)]

        cursor.fetchall.side_effect = count_then_a_failed_write_commits
        store.lexical_status()
        assert redis.data[store._ready_key()] == DENSE_MARK and redis.data[store._epoch_key()] == b"1"

    def test_a_failed_index_write_moves_the_epoch_after_the_commit(self, redis):
        store, _, _, _ = _make_store(source_id="s")
        cursor = MagicMock()
        cursor.executemany.side_effect = RuntimeError("no table")
        store._write_lexical(cursor, [(1, "text", {})])
        assert store._epoch_key() not in redis.data, "not before the commit"
        store._bump_generation()
        assert redis.data[store._epoch_key()] == b"1"

    def test_a_source_marked_before_its_vectors_were_copied_is_not_dense_ready(self, redis):
        store, conn, cursor, _ = _make_store(source_id="s")
        _with_side_tables(conn)
        cursor.fetchall.return_value = [(5, 5, 2.0, 0, 3)]
        store.lexical_status()
        assert redis.data[store._ready_key()] == LAYOUT_MARK
        store._lexical_written = True
        store._bump_generation()
        cursor.fetchall.return_value = [(5, 2.0)]
        assert store.lexical_status() == LexicalStatus(5, 5, 2.0, 0, -1)
        assert store.layout_ready() and not store.dense_ready()

    def test_without_a_layout_table_a_marker_is_ignored(self, redis):
        store, conn, cursor, _ = _make_store(source_id="s")
        _with_side_tables(conn, layout=False, dense=False)
        redis.data[store._ready_key()] = DENSE_MARK
        cursor.fetchall.return_value = [(4, 4, 1.0)]
        assert store.lexical_status() == LexicalStatus(4, 4, 1.0)
        assert "documents_layout" not in cursor.execute.call_args.args[0]

    def test_the_cached_status_keeps_the_side_counts(self, redis):
        store, conn, cursor, _ = _make_store(source_id="s")
        _with_side_tables(conn)
        cursor.fetchall.return_value = [(5, 5, 2.0, 1, 0)]
        first = store.lexical_status()
        cursor.execute.reset_mock()
        again = pgvector_module.PGVectorStore.__new__(pgvector_module.PGVectorStore)
        again.__dict__.update({k: v for k, v in store.__dict__.items() if k != "_last_status"})
        assert again.lexical_status() == first
        cursor.execute.assert_not_called()

    def test_the_dense_switch_turns_the_half_precision_read_off(self, redis, monkeypatch):
        store, conn, cursor, _ = _make_store(source_id="s")
        _with_side_tables(conn)
        cursor.fetchall.return_value = [(5, 5, 2.0, 0, 0)]
        store.lexical_status()
        assert store.dense_ready()
        monkeypatch.setattr(pgvector_module.settings, "PGVECTOR_DENSE_SIDE_TABLE", False)
        assert not store.dense_ready()

    def test_no_status_means_no_layout_read(self):
        store, _, cursor, _ = _make_store(source_id="s")
        cursor.execute.side_effect = RuntimeError("no table")
        assert store.layout_ready() is False and store.dense_ready() is False


class TestRedisKeys:
    def test_keys_name_the_database(self):
        a = pgvector_module.database_identity("postgresql://u:p@db1:5432/vectors")
        assert a == pgvector_module.database_identity("postgresql://u:rotated@db1:5432/vectors")
        assert a != pgvector_module.database_identity("postgresql://u:p@db2:5432/vectors")
        assert a != pgvector_module.database_identity("postgresql://u:p@db1:5432/other")
        assert len(a) == 12

    def test_two_databases_sharing_one_redis_keep_their_keys_apart(self):
        one, conn, _, _ = _make_store(source_id="s", connection_string="postgresql://u:p@db1/v")
        two, other, _, _ = _make_store(source_id="s", connection_string="postgresql://u:p@db2/v")
        _with_side_tables(conn)
        _with_side_tables(other)
        assert one._status_cache_key("0") != two._status_cache_key("0")
        assert one._ready_key() != two._ready_key()
        identity = pgvector_module.database_identity("postgresql://u:p@db1/v")
        # The side tables' generation too: a status counted over side tables since made again is never read.
        assert one._status_cache_key("3") == f"docsgpt:lexical:status:{identity}:documents:s:3:{GENERATION}"
        assert one._ready_key() == f"docsgpt:lexical:ready:{identity}:documents:s:v{LEXICAL_VERSION}"

    def test_an_unparseable_dsn_still_gets_a_name(self):
        assert len(pgvector_module.database_identity("not a dsn ===")) == 12

    def test_the_databases_own_identity_once_read_whatever_the_path_to_it(self):
        """The API through a pooler and a worker connecting directly then share their keys."""
        answers = {pgvector_module._META_EXISTS_SQL: (True,), pgvector_module._IDENTITY_SQL: ("0123456789abcdef",)}
        reads = []

        def read(sql):
            reads.append(sql)
            return answers[sql]

        for dsn in ("postgresql://u:p@pooler:6432/v", "postgresql://u:p@direct:5432/v"):
            assert pgvector_module.load_database_identity(dsn, read) == "0123456789ab"
            assert pgvector_module.database_identity(dsn) == "0123456789ab"
        reads.clear()
        pgvector_module.load_database_identity("postgresql://u:p@pooler:6432/v", read)
        assert reads == [], "read once per process"

    def test_without_the_meta_table_the_dsn_stands_in_and_is_asked_again_later(self, monkeypatch):
        dsn = "postgresql://u:p@h:5432/v"
        assert pgvector_module.load_database_identity(dsn, lambda sql: (False,)) == pgvector_module._dsn_identity(dsn)
        assert not pgvector_module.identity_needs_loading(dsn)
        later = time.monotonic() + pgvector_module.DB_IDENTITY_RETRY_SECONDS + 1
        monkeypatch.setattr(pgvector_module.time, "monotonic", lambda: later)
        assert pgvector_module.identity_needs_loading(dsn)

    @pytest.mark.parametrize("answer", [RuntimeError("down"), (None,), ("not hex!",), (7,)])
    def test_an_unreadable_identity_falls_back(self, answer):
        def read(sql):
            if isinstance(answer, Exception):
                raise answer
            return (True,) if sql == pgvector_module._META_EXISTS_SQL else answer

        dsn = "postgresql://u:p@h:5432/v"
        assert pgvector_module.load_database_identity(dsn, read) == pgvector_module._dsn_identity(dsn)

    def test_a_store_reads_it_on_its_own_connection_before_its_first_key(self):
        store, conn, _, _ = _make_store(source_id="s", connection_string="postgresql://u:p@h:5432/v")
        conn.execute.return_value.fetchone.side_effect = [(True,), ("feedbeeffeedbeef",)]
        assert store._ready_key().startswith("docsgpt:lexical:ready:")
        store._status_cache_key("0")
        assert ":feedbeeffeed:" in store._status_cache_key("0")


class TestWrites:
    def test_a_chunk_write_writes_its_index_row_alone(self):
        """Its side rows follow from the triggers, in the same statement; the app writes none of them."""
        store, conn, _, _ = _make_store(source_id="s")
        _with_side_tables(conn)
        cursor = MagicMock()
        assert store._write_lexical(cursor, [(1, "text", {"doc_id": "d", "ordinal": 2})])
        assert [call.args[0].split(" (")[0] for call in cursor.executemany.call_args_list] == [
            "INSERT INTO documents_lexical",
        ]
        conn.execute.assert_not_called()  # no catalog lookup inside the write

    def test_a_staged_rebuild_moves_the_epoch_after_its_commit(self, redis):
        store, conn, cursor, _ = _make_store(source_id="live")
        redis.data[store._ready_key()] = DENSE_MARK
        cursor.rowcount = 3
        store.promote_staged("staging")
        updates = [call.args[0] for call in cursor.execute.call_args_list if str(call.args[0]).startswith("UPDATE")]
        assert not any("documents_layout" in sql or "documents_dense" in sql for sql in updates)
        assert redis.data[store._epoch_key()] == b"1"

    def test_a_deleted_source_moves_its_epoch(self, redis):
        store, _, cursor, _ = _make_store(source_id="s")
        store.delete_index()
        assert redis.data[store._epoch_key()] == b"1"
        cursor.rowcount = 0
        store.purge_index()
        assert redis.data[store._epoch_key()] == b"2"


class TestTriggers:
    def test_the_index_rows_trigger_writes_both_side_rows(self):
        lexical_fn, vectors_fn = pgvector_module.side_trigger_bodies(
            "documents", "metadata", "embedding", True, "app", "extensions",
        )
        ordinal, start, end = pgvector_module.layout_exprs("m")
        # One read of the chunk, only of what a missing side row needs.
        assert "SELECT CASE WHEN has_layout THEN NULL ELSE jsonb_path_query_first(d.metadata, '$') END, " \
               'CASE WHEN has_dense THEN NULL ELSE d.embedding END\n    INTO m, v FROM "app".documents d' in lexical_fn
        assert f"VALUES (NEW.id, NEW.source_id, md5(NEW.doc_key)::uuid, {ordinal}, {start}, {end}, NEW.length," \
               in lexical_fn
        assert 'VALUES (NEW.id, NEW.source_id, md5(NEW.doc_key)::uuid, "app".documents_dense_copy(v))' in lexical_fn
        # An updated index row brings each side row there up to date, without reading the chunk, writing only
        # one that differs; the refresh comes before the early return, so one side row missing doesn't stop it.
        assert 'UPDATE "app".documents_layout SET source_id = NEW.source_id, doc_hash = md5(NEW.doc_key)::uuid, ' \
               "length = NEW.length,\n        version = NEW.version\n      WHERE id = NEW.id AND " \
               "(source_id, doc_hash, length, version)\n        IS DISTINCT FROM (NEW.source_id, " \
               "md5(NEW.doc_key)::uuid, NEW.length, NEW.version);" in lexical_fn
        assert 'UPDATE "app".documents_dense SET source_id = NEW.source_id, doc_hash = md5(NEW.doc_key)::uuid\n' \
               "      WHERE id = NEW.id AND (source_id, doc_hash) IS DISTINCT FROM" in lexical_fn
        assert lexical_fn.index('UPDATE "app".documents_dense SET source_id') < lexical_fn.index(
            "IF has_layout AND has_dense THEN\n      RETURN NULL;")
        assert "IF NEW.metadata IS DISTINCT FROM OLD.metadata THEN" in vectors_fn
        # A chunk's own document key moves its layout row, unchanged rows are not written.
        assert 'UPDATE "app".documents_layout SET doc_hash = ' \
               f"md5({pgvector_module.document_key_exact_sql('m')})::uuid" in vectors_fn
        assert "WHERE id = NEW.id AND (doc_hash, ordinal, char_start, char_end)\n      IS DISTINCT FROM" in vectors_fn
        assert 'OR NOT (NEW.embedding OPERATOR("extensions".=) OLD.embedding) THEN' in vectors_fn
        assert 'UPDATE "app".documents_dense SET embedding = "app".documents_dense_copy(NEW.embedding)' in vectors_fn
        # pgvector's names are its own schema's, so no look-alike elsewhere is called as the owner.
        assert 'v "extensions".vector;' in lexical_fn

    def test_without_the_half_precision_table_only_the_layout(self):
        lexical_fn, vectors_fn = pgvector_module.side_trigger_bodies("documents", "metadata", "embedding", dense=False)
        assert "documents_dense" not in lexical_fn + vectors_fn
        assert "INSERT INTO documents_layout" in lexical_fn and "has_dense boolean := TRUE;" in lexical_fn

    def test_the_functions_run_as_their_owner_on_a_path_no_one_else_writes(self):
        functions = pgvector_module.side_trigger_sql("documents", "metadata", "embedding", True, "app", "extensions")
        assert [name for name, _, _ in functions] == [
            '"app"."documents_lexical_side_rows"', '"app"."documents_side_rows"',
        ]
        for name, body, create in functions:
            assert create == (
                f"CREATE OR REPLACE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER "
                f"SET search_path = pg_catalog, pg_temp AS $fn${body}$fn$;"
            )

    def test_a_copy_names_pgvectors_functions_with_its_schema(self):
        assert pgvector_module.dense_copy_sql(8, "extensions") == (
            'CASE WHEN "extensions".vector_dims(v) = 8 AND "extensions".vector_norm(v) <= 65504.0 '
            f'AND "extensions".vector_norm(v) >= {2.0 ** -14 * 8 ** 0.5!r} THEN v::"extensions".halfvec END'
        )

    def test_a_copy_is_null_out_of_half_precisions_range(self):
        body = pgvector_module.dense_copy_sql(768)
        assert body.startswith("CASE WHEN vector_dims(v) = 768 AND vector_norm(v) <= 65504.0 AND vector_norm(v) >= ")
        assert body.endswith(" THEN v::halfvec END")
        floor = float(body.split("vector_norm(v) >= ")[1].split(" ")[0])
        assert floor == pytest.approx(2 ** -14 * 768 ** 0.5)

    @pytest.mark.parametrize("vector, kept", [
        ([0.1] * 8, True), ([1e5] + [0.0] * 7, False), ([1e-9] * 8, False), ([0.0] * 8, False), (["x"], False),
    ])
    def test_a_query_out_of_range_reads_the_full_vectors(self, vector, kept):
        assert pgvector_module.query_has_dense_copy(vector) is kept


class TestLeanReads:
    def test_keyword_ranking_on_the_index_alone(self):
        store, _, cursor, _ = _make_store(source_id="s")
        cursor.fetchall.return_value = [(3, "", {"doc_id": "d"}, 1.5)]
        hits = store.lexical_rank({"ik10": 2.0}, ["ik10"], 10, 5.0, doc_keys=["d"], lean="key")
        sql = cursor.execute.call_args.args[0]
        assert sql.startswith("WITH ranked AS (SELECT l.id, l.doc_key, ")
        assert "ORDER BY score DESC, l.id LIMIT %s) SELECT ranked.id, '' AS text, " \
               "jsonb_build_object('doc_id', ranked.doc_key), ranked.score FROM ranked" in sql
        assert " documents d" not in sql
        assert isinstance(hits[0][0], LeanDocument) and hits[0][0].metadata == {"doc_id": "d"}

    def test_keyword_ranking_with_names_reads_the_top_k_metadata(self):
        store, _, cursor, _ = _make_store(source_id="s")
        cursor.fetchall.return_value = []
        store.lexical_rank({"ik10": 2.0}, ["ik10"], 10, 5.0, lean="meta")
        sql = cursor.execute.call_args.args[0]
        assert "SELECT ranked.id, '' AS text, CASE WHEN jsonb_typeof(d.metadata) = 'object' THEN " \
               "d.metadata - 'parent_text' ELSE d.metadata END, ranked.score FROM ranked " \
               "JOIN documents d ON d.id = ranked.id ORDER BY ranked.score DESC, ranked.id;" in sql

    @pytest.mark.parametrize("lean, columns", [
        ("key", "d.id, '' AS text, jsonb_build_object('doc_id', l.doc_key)"),
        ("meta", "d.id, '' AS text, CASE WHEN jsonb_typeof(d.metadata) = 'object' THEN d.metadata - 'parent_text' "
                 "ELSE d.metadata END"),
    ])
    def test_under_a_document_filter_the_join_stays(self, lean, columns):
        store, _, cursor, _ = _make_store(source_id="s")
        cursor.fetchall.return_value = []
        store.lexical_rank({"ik10": 2.0}, ["ik10"], 10, 5.0, doc_ids=["x"], lean=lean)
        sql = cursor.execute.call_args.args[0]
        assert sql.startswith(f"SELECT {columns}, ") and "d.metadata->>'doc_id' = ANY(%s)" in sql

    def test_the_vector_ranking_breaks_ties_by_row_id(self):
        store, _, cursor, _ = _make_store(source_id="s")
        cursor.fetchall.return_value = [(4, "", {"doc_id": "d"}, None)]
        for lean in (False, True):
            hits = store.lexical_dense([0.1], 5, ["d"], lean=lean)
            assert cursor.execute.call_args.args[0].endswith("ORDER BY d.embedding <=> %s::vector, d.id LIMIT %s;")
        assert isinstance(hits[0][0], LeanDocument) and hits[0][1] == 0.0

    def test_reads_by_id(self):
        store, _, cursor, _ = _make_store(source_id="s")
        cursor.fetchall.return_value = [(2, "two", {"doc_id": "d", "parent_text": "p"})]
        docs = store.chunks_by_ids(["2", 2, "1"])
        assert cursor.execute.call_args.args == (
            "SELECT id, text, metadata FROM documents WHERE source_id = %s AND id = ANY(%s);", ("s", [1, 2]),
        )
        assert isinstance(docs["2"], Document) and not isinstance(docs["2"], LeanDocument)
        assert docs["2"].metadata["parent_text"] == "p"
        cursor.fetchall.return_value = [(2, {"doc_id": "d"})]
        assert store.metadata_by_ids([2]) == {"2": {"doc_id": "d"}}
        assert "metadata - 'parent_text'" in cursor.execute.call_args.args[0]
        cursor.execute.reset_mock()
        assert store.chunks_by_ids([]) == {} and store.metadata_by_ids([]) == {}
        cursor.execute.assert_not_called()


class TestHalfPrecisionRead:
    def _dense_ready_store(self):
        store, _, cursor, _ = _make_store(source_id="s")
        store._last_status = LexicalStatus(10, 10, 1.0, 0, 0)
        _usable(store)
        return store, cursor

    def test_the_band_is_measured_again_in_full_precision(self):
        store, cursor = self._dense_ready_store()
        cursor.fetchall.return_value = [(5, _uuid("b"), 0.25), (9, _uuid("a"), None)]
        hits = store.lexical_dense([0.1, 0.2], 80, ["b", "a"], lean=True)
        sql, params = cursor.execute.call_args.args
        assert "FROM documents_dense WHERE source_id = %s AND doc_hash = ANY(%s::uuid[])" in sql
        assert "embedding <=> %s::vector::halfvec AS d16" in sql
        assert "t AS (SELECT d16 FROM c ORDER BY d16 OFFSET %s LIMIT 1)" in sql
        # No copy (NULL) or no distance (NaN): always measured in full precision.
        assert "WHERE d16 IS NULL OR d16 = 'NaN'::float8 OR d16 <= COALESCE((SELECT d16 FROM t), " \
               "'Infinity'::float8) + %s" in sql
        assert "(d.embedding <=> %s::vector) AS distance FROM documents d WHERE d.id = b.id OFFSET 0) x" in sql
        assert sql.endswith("ORDER BY x.distance, b.id LIMIT %s;")
        assert params == ([0.1, 0.2], "s", sorted([_md5("a"), _md5("b")]), 79, pgvector_module.DENSE_BAND,
                          [0.1, 0.2], 80)
        assert [(hit.doc_id, hit.metadata, score) for hit, score in hits] == [
            ("5", {"doc_id": "b"}, 0.75), ("9", {"doc_id": "a"}, 0.0),
        ]
        assert all(isinstance(hit, LeanDocument) for hit, _ in hits)

    def test_the_band_holds_every_row_of_the_exact_top_k(self):
        """Worst case on a cosine: 8u (u = 2**-11) for a kept copy; the band must be twice that."""
        assert pgvector_module.DENSE_BAND >= 2 * 8 * 2 ** -11

    def test_a_query_out_of_half_precisions_range_reads_the_full_vectors(self):
        store, cursor = self._dense_ready_store()
        cursor.fetchall.return_value = []
        store.lexical_dense([1e6, 0.0], 5, ["a"], lean=True)
        assert "documents_dense" not in cursor.execute.call_args.args[0]

    @pytest.mark.parametrize("status, kwargs", [
        (LexicalStatus(10, 10, 1.0, 0, 2), {"lean": True}),
        (LexicalStatus(10, 10, 1.0, 0, 0), {"lean": False}),
        (LexicalStatus(10, 10, 1.0, 0, 0), {"lean": True, "doc_ids": ["x"]}),
    ])
    def test_otherwise_the_full_vectors_are_read(self, status, kwargs):
        store, _, cursor, _ = _make_store(source_id="s")
        store._last_status = status
        cursor.fetchall.return_value = []
        store.lexical_dense([0.1], 5, ["a"], **kwargs)
        assert "documents_dense" not in cursor.execute.call_args.args[0]

    def test_a_failed_half_precision_read_reads_the_full_vectors(self):
        store, cursor = self._dense_ready_store()
        cursor.fetchall.side_effect = [RuntimeError("halfvec out of range"), [(4, "", {"doc_id": "a"}, 0.5)]]
        hits = store.lexical_dense([0.1], 5, ["a"], lean=True)
        assert [hit.doc_id for hit, _ in hits] == ["4"]
        assert "documents_lexical l JOIN documents d" in cursor.execute.call_args.args[0]


class TestLayoutReads:
    def _layout_ready_store(self):
        store, _, cursor, _ = _make_store(source_id="s")
        store._last_status = LexicalStatus(10, 10, 1.0, 0, -1)
        _usable(store)
        return store, cursor

    def test_a_documents_chunks_are_found_through_the_layout(self):
        store, cursor = self._layout_ready_store()
        cursor.fetchall.return_value = [(3, "t", {"doc_id": "a"}), (4, "u", {"doc_id": "zz"})]
        rows = store.chunks_of_documents(["a", "b", "a"], limit=7)
        sql, params = cursor.execute.call_args.args
        assert sql.startswith(
            "WITH c AS MATERIALIZED (SELECT y.id, y.doc_hash, y.ordinal, y.char_start, y.char_end FROM "
            "documents_layout y WHERE y.source_id = %s AND y.doc_hash = ANY(%s::uuid[]) "
            "ORDER BY y.ordinal NULLS LAST, y.id LIMIT %s) "
        )
        assert sql.endswith("SELECT d.id, d.text, d.metadata FROM c JOIN documents d ON d.id = c.id "
                            "ORDER BY c.ordinal NULLS LAST, c.id;")
        assert params == ("s", sorted([_md5("a"), _md5("b")]), 7)
        # The key is checked again on each chunk's metadata.
        assert rows == [{"doc_id": "3", "text": "t", "metadata": {"doc_id": "a"}}]

    def test_the_excerpt_rows_carry_text_and_position_only(self):
        store, cursor = self._layout_ready_store()
        cursor.fetchall.return_value = [
            (3, "t", _uuid("a"), Decimal("2"), 0, 5),
            (4, "u", _uuid("a"), Decimal("2.5"), None, None),
            (5, "v", _uuid("zz"), None, None, None),
        ]
        rows = store.excerpt_chunks(["a", "b"], ["a"])
        sql, params = cursor.execute.call_args.args
        assert "SELECT c.id, d.text, c.doc_hash, c.ordinal, c.char_start, c.char_end FROM c JOIN documents d " \
               "ON d.id = c.id WHERE c.doc_hash = ANY(%s::uuid[])" in sql
        assert params == ("s", sorted([_md5("a"), _md5("b")]), 5000, [_md5("a")])
        assert rows == [
            {"doc_id": "3", "text": "t", "_lean": True,
             "metadata": {"doc_id": "a", "ordinal": 2, "char_start": 0, "char_end": 5}},
            {"doc_id": "4", "text": "u", "_lean": True, "metadata": {"doc_id": "a"}},
        ]

    def test_each_documents_first_chunk(self):
        store, cursor = self._layout_ready_store()
        cursor.fetchall.return_value = [(_uuid("a"), {"doc_id": "a", "title": "A"}), (_uuid("b"), {"doc_id": "x"})]
        found = store.document_first_chunks(["a", "b"])
        sql = cursor.execute.call_args.args[0]
        assert ", f AS (SELECT DISTINCT ON (doc_hash) id, doc_hash FROM c ORDER BY doc_hash, ordinal NULLS LAST, " \
               "id) SELECT f.doc_hash, CASE WHEN jsonb_typeof(d.metadata) = 'object' THEN d.metadata - " \
               "'parent_text' ELSE d.metadata END FROM f JOIN documents d ON d.id = f.id;" in sql
        # A chunk whose own key is another document's (a hash collision) is not taken.
        assert found == {"a": {"metadata": {"doc_id": "a", "title": "A"}}}

    def test_without_the_layout_the_metadata_is_read_once_a_row(self):
        store, _, cursor, _ = _make_store(source_id="s")
        store._last_status = LexicalStatus(10, 10, 1.0, 3, -1)
        cursor.fetchall.return_value = [(3, "t", {"doc_id": "a"})]
        assert store.excerpt_chunks(["a", "b"], ["a"]) == [{"doc_id": "3", "text": "t", "metadata": {"doc_id": "a"}}]
        sql, params = cursor.execute.call_args.args
        # Read once, whole, whatever its JSON type (``|| '{}'`` would turn a scalar into an array).
        assert "CROSS JOIN LATERAL (SELECT jsonb_path_query_first(d.metadata, '$') AS m OFFSET 0) x" in sql
        assert ", d.text AS t, CASE WHEN jsonb_typeof(x.m) = 'object' THEN x.m - 'parent_text' ELSE x.m END AS mm " \
               "FROM" in sql
        assert sql.endswith("SELECT c.id, c.t, c.mm FROM c WHERE c.k = ANY(%s) ORDER BY c.o NULLS LAST, c.id;")
        assert params == ("s", sorted([_md5("a"), _md5("b")]), ["a", "b"], 5000, ["a"])
        cursor.fetchall.return_value = [("a", {"doc_id": "a"})]
        assert store.document_first_chunks(["a"]) == {"a": {"metadata": {"doc_id": "a"}}}
        # Only a row the full read keeps (its key by Python's rule) may be a document's first.
        key = pgvector_module.document_key_exact_sql("c.mm")
        assert f"SELECT DISTINCT ON (c.k) c.k, c.mm FROM c WHERE {key} = c.k ORDER BY c.k, c.o NULLS LAST, c.id;" \
            in cursor.execute.call_args.args[0]

    def test_nothing_to_read(self):
        store, cursor = self._layout_ready_store()
        assert store.excerpt_chunks([], ["a"]) == [] and store.excerpt_chunks(["a"], []) == []
        assert store.document_first_chunks([""]) == {}
        cursor.execute.assert_not_called()

    def test_lean_metadata_is_typed_as_the_stored_json(self):
        lean = pgvector_module._lean_metadata
        assert lean("k", Decimal("3"), 1, 9) == {"doc_id": "k", "ordinal": 3, "char_start": 1, "char_end": 9}
        assert lean("k", Decimal("3.0"), None, None) == {"doc_id": "k"}
        assert lean("k", 4, None, None) == {"doc_id": "k", "ordinal": 4}


class TestSiblings:
    def test_none_without_a_pool_or_a_free_connection(self, monkeypatch):
        store, _, _, _ = _make_store()
        assert store.try_sibling() is None, "a store without a pool has no helpers"
        store._pool_max_size = 4
        monkeypatch.setattr(pgconn, "helper_pool_for", lambda dsn: None)
        assert store.try_sibling() is None
        pool = MagicMock()
        pool.getconn.side_effect = TimeoutError("none free")
        monkeypatch.setattr(pgconn, "helper_pool_for", lambda dsn: pool)
        assert store.try_sibling() is None
        assert pool.getconn.call_args.kwargs == {"timeout": pgconn.HELPER_CHECKOUT_TIMEOUT}

    def test_a_sibling_holds_a_helper_connection_and_never_takes_another(self, monkeypatch):
        store, conn, _, _ = _make_store(source_id="s")
        store._pool_max_size = 4
        store._last_status = LexicalStatus(1, 1, 1.0)
        helper = MagicMock(closed=False)
        pool = MagicMock()
        pool.getconn.return_value = helper
        monkeypatch.setattr(pgconn, "helper_pool_for", lambda dsn: pool)
        released = []

        def release(dsn, c, pooled, helper=False):
            # Only this test's helper connection: stores of earlier tests may be collected meanwhile.
            if c is helper_conn:
                released.append((c, helper))

        helper_conn = helper
        monkeypatch.setattr(pgconn, "release", release)
        sibling = store.try_sibling()
        assert sibling is not store and sibling._get_connection() is helper
        assert (sibling._source_id, sibling._embedding, sibling._last_status) == (
            "s", store._embedding, store._last_status,
        )
        assert store._get_connection() is conn
        sibling.close()
        assert released == [(helper, True)]
        with pytest.raises(RuntimeError, match="helper connection"):
            sibling._get_connection()

    def test_a_siblings_failed_search_is_raised_for_its_caller_to_run_again(self):
        """A plain store logs and returns no hits; a helper's caller reads again on its own connection."""
        store, conn, cursor, _ = _make_store(source_id="s")
        cursor.execute.side_effect = RuntimeError("server closed the connection")
        assert store.search_with_scores("q", k=1, query_vector=[0.1]) == []
        store._helper = True
        with pytest.raises(RuntimeError, match="server closed"):
            store.search_with_scores("q", k=1, query_vector=[0.1])

    def test_a_sibling_whose_session_setup_fails_is_handed_back(self, monkeypatch):
        store, _, _, _ = _make_store()
        store._pool_max_size = 4
        pool = MagicMock()
        monkeypatch.setattr(pgconn, "helper_pool_for", lambda dsn: pool)
        released = []
        # Only this test's helper connection: stores of earlier tests may be collected meanwhile.
        monkeypatch.setattr(pgconn, "release", lambda dsn, c, pooled, helper=False: released.append(helper)
                            if c is pool.getconn.return_value else None)
        with patch.object(pgvector_module.PGVectorStore, "_apply_probes_once", side_effect=RuntimeError("x")):
            assert store.try_sibling() is None
        assert released == [True]


class TestHelperPool:
    @pytest.fixture(autouse=True)
    def _clean(self):
        yield
        for executor in pgconn._HELPER_EXECUTORS.values():
            executor.shutdown(wait=False)
        pgconn._HELPER_POOLS.clear()
        pgconn._HELPER_EXECUTORS.clear()

    def test_its_size_comes_from_the_setting(self, monkeypatch):
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "PGVECTOR_HELPER_POOL_MAX_SIZE", 3)
        assert pgconn.resolve_helper_pool_size() == 3
        monkeypatch.setattr(settings, "PGVECTOR_HELPER_POOL_MAX_SIZE", True)
        assert pgconn.resolve_helper_pool_size() == 0

    def test_off_at_zero(self, monkeypatch):
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "PGVECTOR_HELPER_POOL_MAX_SIZE", 0)
        assert pgconn.helper_pool_for("postgresql://x/y") is None

    def test_a_small_pool_with_as_many_threads_as_connections(self, monkeypatch):
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "PGVECTOR_HELPER_POOL_MAX_SIZE", 6)
        with patch("psycopg_pool.ConnectionPool") as pool_class:
            pool = pgconn.helper_pool_for("postgresql://x/y")
            assert pgconn.helper_pool_for("postgresql://x/y") is pool
        kwargs = pool_class.call_args.kwargs
        # Opened full where searches are served (here: no Celery worker), no round trip to check a checkout.
        assert (kwargs["min_size"], kwargs["max_size"], kwargs["name"]) == (6, 6, "docsgpt-pgvector-helpers")
        assert "check" not in kwargs
        assert pgconn.helper_executor("postgresql://x/y")._max_workers == 6

    def test_a_celery_worker_opens_none_until_a_search_needs_them(self, monkeypatch):
        from docsgpt import celery_init
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "PGVECTOR_HELPER_POOL_MIN_SIZE", None)
        monkeypatch.setattr(celery_init, "_IS_WORKER_PROCESS", True)
        assert pgconn.resolve_helper_pool_min_size(4) == 0
        monkeypatch.setattr(celery_init, "_IS_WORKER_PROCESS", False)
        assert pgconn.resolve_helper_pool_min_size(4) == 4

    def test_the_setting_decides_when_set(self, monkeypatch):
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "PGVECTOR_HELPER_POOL_MIN_SIZE", 2)
        assert pgconn.resolve_helper_pool_min_size(4) == 2
        assert pgconn.resolve_helper_pool_min_size(1) == 1

    def test_a_helper_connection_goes_back_to_the_helper_pool(self):
        helper_pool, main_pool = MagicMock(), MagicMock()
        pgconn._HELPER_POOLS["dsn"] = helper_pool
        conn = MagicMock(closed=False)
        conn.info.transaction_status.name = "INTRANS"
        with patch.dict(pgconn._POOLS, {"dsn": main_pool}):
            pgconn.release("dsn", conn, pooled=True, helper=True)
        conn.rollback.assert_called_once()
        helper_pool.putconn.assert_called_once_with(conn)
        main_pool.putconn.assert_not_called()


class TestBackfill:
    def test_layout_then_half_precision_rows_in_document_order(self, redis):
        store, conn, cursor, _ = _make_store(source_id="s")
        _with_side_tables(conn)
        redis.data[store._ready_key()] = LAYOUT_MARK
        # The layout ids, a lock per batch of two, then the half-precision ids and their one batch's lock.
        cursor.fetchall.side_effect = [[(1,), (2,), (3,)], [(1,), (2,)], [(3,)], [(2,), (3,)], [(2,), (3,)]]
        cursor.rowcount = 2
        done = store.backfill_side_rows(limit=10, batch_size=2)
        statements = _sql(cursor)
        assert statements[0].startswith("SELECT l.id FROM documents_lexical l LEFT JOIN documents_layout y")
        assert "AND y.id IS NULL ORDER BY md5(l.doc_key), l.id LIMIT %s;" in statements[0]
        # The index rows and their chunks are locked, so no write interleaves with a batch.
        locks = [sql for sql in statements if "SKIP LOCKED" in sql]
        assert len(locks) == 3 and all(sql.endswith(
            "FOR UPDATE OF l SKIP LOCKED FOR SHARE OF d SKIP LOCKED;") for sql in locks)
        layout_insert = next(sql for sql in statements if sql.startswith("INSERT INTO documents_layout"))
        assert layout_insert.endswith("ORDER BY md5(l.doc_key), 4 NULLS LAST, l.id ON CONFLICT (id) DO NOTHING;")
        dense_select = next(sql for sql in statements if "LEFT JOIN documents_dense x" in sql)
        assert "x.id IS NULL ORDER BY md5(l.doc_key), y.ordinal NULLS LAST, l.id LIMIT %s;" in dense_select
        dense_insert = next(sql for sql in statements if sql.startswith("INSERT INTO documents_dense"))
        assert "documents_dense_copy(d.embedding)" in dense_insert and "DO NOTHING" in dense_insert
        assert done == {"layout": 4, "dense": 2}
        assert redis.data[store._epoch_key()] == b"1", "its status is counted again"
        assert redis.data[store._generation_key()] == b"1"

    def test_a_later_batch_that_fails_leaves_the_committed_ones_counted(self, redis):
        """So the sweep charges them to its budget, and the source's status is counted again."""
        store, conn, cursor, _ = _make_store(source_id="s")
        _with_side_tables(conn, dense=False)
        cursor.fetchall.side_effect = [[(1,), (2,), (3,)], [(1,), (2,)], RuntimeError("connection lost")]
        cursor.rowcount = 2
        done = store.backfill_side_rows(limit=10, batch_size=2)
        assert done == {"layout": 2, "dense": 0, "error": "RuntimeError"}
        assert conn.rollback.call_count == 1, "the failed batch alone"
        assert redis.data[store._epoch_key()] == b"1" and redis.data[store._generation_key()] == b"1"

    def test_a_failed_batch_rolls_back_and_raises(self):
        store, conn, cursor, _ = _make_store(source_id="s")
        cursor.execute.side_effect = RuntimeError("lock timeout")
        with pytest.raises(RuntimeError):
            store._backfill_batches("INSERT ...", [1, 2], 10)
        conn.rollback.assert_called_once()

    def test_nothing_without_side_tables(self):
        store, conn, cursor, _ = _make_store(source_id="s")
        _with_side_tables(conn, layout=False, dense=False)
        assert store.backfill_side_rows() == {"layout": 0, "dense": 0}
        cursor.execute.assert_not_called()


def _psycopg(fetchone=(), fetchall=()):
    psycopg = MagicMock()
    conn = psycopg.connect.return_value.__enter__.return_value
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.fetchone.side_effect = list(fetchone)
    cursor.fetchall.side_effect = list(fetchall)
    return psycopg, conn, cursor


class TestSweepHelpers:
    @pytest.fixture(autouse=True)
    def _dsn(self, monkeypatch):
        monkeypatch.setattr(pgvector_module.settings, "PGVECTOR_CONNECTION_STRING", "postgresql://u:p@h/db")

    def test_pending_side_rows_move_their_sources_epoch(self, redis):
        psycopg, _, cursor = _psycopg(fetchone=[(True, True, GENERATION)],
                                      fetchall=[[("a", 0, 2), ("b", 0, 0), ("c", 1, 0)]])
        epoch = pgvector_module.ready_epoch_key("documents", "a")
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.side_rows_pending() == {"a": (0, 2), "c": (1, 0)}
        sql = cursor.execute.call_args.args[0]
        assert "LEFT JOIN documents_layout y ON y.id = l.id LEFT JOIN documents_dense x ON x.id = l.id" in sql
        assert "count(*) FILTER (WHERE y.id IS NULL), count(*) FILTER (WHERE x.id IS NULL)" in sql
        assert sql.endswith("WHERE l.version = %s GROUP BY l.source_id;")
        assert redis.data[epoch] == b"1"
        assert not any(key.startswith("docsgpt:lexical:side_complete:") for key in redis.data)

    def test_once_none_is_missing_the_next_looks_are_skipped(self, redis):
        """Every write since the side tables exist keeps them, so one clean look holds for a day."""
        psycopg, _, cursor = _psycopg(fetchone=[(True, True, GENERATION)] * 2, fetchall=[[("a", 0, 0)]])
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.side_rows_pending() == {}
            assert pgvector_module.side_rows_pending() == {}
        counts = [call for call in cursor.execute.call_args_list if "GROUP BY" in str(call.args[0])]
        assert len(counts) == 1, "the second look reads the generation alone"
        (key,) = [key for key in redis.data if key.startswith("docsgpt:lexical:side_complete:")]
        assert key.endswith(pgvector_module.database_identity("postgresql://u:p@h/db"))
        assert redis.data[key] == GENERATION.encode()

    def test_side_tables_made_again_are_looked_at_again(self, redis):
        """A "nothing missing" of the tables before says nothing of the empty ones made since."""
        psycopg, _, cursor = _psycopg(fetchone=[(True, True, GENERATION), (True, True, "16401.17000.16420.17001")],
                                      fetchall=[[("a", 0, 0)], [("a", 0, 5)]])
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.side_rows_pending() == {}
            assert pgvector_module.side_rows_pending() == {"a": (0, 5)}

    def test_no_side_tables_nothing_pending(self):
        psycopg, _, cursor = _psycopg(fetchone=[(False, False, "-.-.-.-")])
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.side_rows_pending() == {}

    def test_only_the_layout_table(self):
        psycopg, _, cursor = _psycopg(fetchone=[(True, False, GENERATION)], fetchall=[[("a", 3, 0)]])
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.side_rows_pending() == {"a": (3, 0)}
        sql = cursor.execute.call_args.args[0]
        assert "documents_dense" not in sql and ", 0 FROM documents_lexical l" in sql

    def test_an_incomplete_source_moves_its_epoch(self, redis):
        psycopg, _, cursor = _psycopg(fetchone=[("documents_lexical",)], fetchall=[[("a", 5), ("b", 2)],
                                                                                   [("a", 5), ("b", 1)]])
        keys = {sid: pgvector_module.ready_epoch_key("documents", sid) for sid in "ab"}
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.lexical_pending_sources() == {"b": 1}
        assert keys["a"] not in redis.data and redis.data[keys["b"]] == b"1"

    def test_counts_already_read_are_not_read_again(self):
        psycopg, _, cursor = _psycopg(fetchone=[("documents_lexical",)], fetchall=[[("a", 5)]])
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.lexical_pending_sources(chunk_counts={"a": 6, "b": 1}) == {"a": 1, "b": 1}
        assert not any("FROM documents GROUP BY" in str(call.args[0]) for call in cursor.execute.call_args_list)

    def test_the_side_tables_are_vacuumed(self):
        psycopg, conn, _ = _psycopg()
        conn.execute.return_value.fetchone.side_effect = [(True,), (False,)]
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            pgvector_module.vacuum_side_tables()
        assert psycopg.connect.call_args.kwargs == {"autocommit": True}
        statements = [call.args[0] for call in conn.execute.call_args_list]
        assert "VACUUM (ANALYZE) documents_layout;" in statements
        assert "VACUUM (ANALYZE) documents_dense;" not in statements

    @staticmethod
    def _meta_conn(state=None, claimed=True, version=170000, fail=False, indexes=((True, True), (True, True)),
                   leftovers=(), owner=True, tables="16401.16410", settled=1):
        conn = MagicMock()
        executed = []
        index_states = list(indexes)

        def execute(sql, params=None):
            executed.append(sql)
            result = MagicMock()
            if "|| '.' ||" in sql:
                result.fetchone.return_value = (tables,)
            elif sql == pgvector_module._META_EXISTS_SQL:
                result.fetchone.return_value = (True,)
            elif sql.startswith("SELECT value FROM docsgpt_vector_meta"):
                result.fetchone.return_value = (state,) if state else None
            elif "pg_has_role(c.relowner, 'USAGE')" in sql:
                result.fetchone.return_value = (owner,)
            elif "to_regclass(%s) IS NOT NULL, coalesce" in sql:
                result.fetchone.return_value = index_states.pop(0)
            elif sql.startswith("INSERT INTO docsgpt_vector_meta"):
                result.fetchone.return_value = ("claimed:2026-12-17 10:00:00+00|token",) if claimed else None
            elif sql.startswith("UPDATE docsgpt_vector_meta"):
                result.rowcount = settled
            elif sql.startswith("SHOW server_version_num"):
                result.fetchone.return_value = (str(version),)
            elif "_cc(new|old)" in sql:
                result.fetchall.return_value = [(name,) for name in leftovers]
            elif sql.startswith("SELECT to_regclass(%s) IS NOT NULL;"):
                result.fetchone.return_value = (True,)
            elif sql.startswith("REINDEX") and fail:
                raise RuntimeError("deadlock detected")
            return result

        conn.execute.side_effect = execute
        psycopg = MagicMock()
        psycopg.connect.return_value.__enter__.return_value = conn
        return psycopg, executed

    def test_the_side_indexes_are_rebuilt_once_concurrently(self):
        psycopg, executed = self._meta_conn()
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.compact_side_indexes() == "rebuilt"
            assert executed[-1].startswith("UPDATE docsgpt_vector_meta SET value = 'done:' || now()::text")
            assert pgvector_module.compact_side_indexes() is None, "once per process"
        assert [sql for sql in executed if sql.startswith("REINDEX")] == [
            "REINDEX INDEX CONCURRENTLY documents_layout_order_idx;",
            "REINDEX INDEX CONCURRENTLY documents_dense_doc_idx;",
        ]
        assert pgvector_module._COMPACTED == {"postgresql://u:p@h/db": "side_indexes_compacted:16401.16410"}

    def test_side_tables_made_again_are_rebuilt_once_more(self):
        """A new vector width: the dense table, made again and refilled, has its index half full again."""
        psycopg, executed = self._meta_conn()
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.compact_side_indexes() == "rebuilt"
        psycopg, executed = self._meta_conn(tables="16401.17000")
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.compact_side_indexes() == "rebuilt"
        assert sum(sql.startswith("REINDEX") for sql in executed) == 2

    def test_a_claim_is_a_lease_taken_over_once_it_runs_out(self):
        """A process killed mid-rebuild leaves its claim; another takes it over after the lease."""
        psycopg, executed = self._meta_conn(state="claimed:2026-12-17 10:00:00+00")
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            pgvector_module.compact_side_indexes()
        claim = next(sql for sql in executed if sql.startswith("INSERT INTO docsgpt_vector_meta"))
        assert "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value WHERE meta.value LIKE 'claimed:%%' AND " \
               "split_part(substr(meta.value, 9), '|', 1)::timestamptz < now() - make_interval(secs => %s)" in claim
        assert "'claimed:' || now()::text || '|' || %s" in claim, "with a token of its own"

    def test_a_process_whose_claim_was_taken_over_settles_nothing(self):
        psycopg, executed = self._meta_conn(settled=0)
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.compact_side_indexes() is None
        assert executed[-1].startswith("UPDATE docsgpt_vector_meta SET value = 'done:' || now()::text "
                                       "WHERE key = %s AND value = %s;")
        assert pgvector_module._COMPACTED == {}

    def test_nothing_is_marked_done_without_a_layout_table(self):
        psycopg, executed = self._meta_conn(tables="-.-")
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.compact_side_indexes() is None
        assert not any(sql.startswith(("INSERT", "REINDEX", "UPDATE")) for sql in executed)

    def test_a_failed_rebuilds_leftovers_are_dropped_first(self):
        psycopg, executed = self._meta_conn(leftovers=("documents_layout_order_idx_ccnew", "x_ccold1"))
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            pgvector_module.compact_side_indexes()
        drops = [sql for sql in executed if sql.startswith("DROP INDEX")]
        assert drops == ['DROP INDEX CONCURRENTLY IF EXISTS "documents_layout_order_idx_ccnew";',
                         'DROP INDEX CONCURRENTLY IF EXISTS "x_ccold1";']
        assert executed.index(drops[-1]) < next(i for i, sql in enumerate(executed) if sql.startswith("REINDEX"))

    @pytest.mark.parametrize("indexes", [((True, False),), ((True, True), (True, False))])
    def test_nothing_is_claimed_while_an_index_is_missing(self, indexes):
        psycopg, executed = self._meta_conn(indexes=indexes)
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.compact_side_indexes() is None
        assert not any(sql.startswith(("INSERT", "REINDEX")) for sql in executed)
        assert pgvector_module._COMPACTED == {}, "asked again next time"

    @pytest.mark.parametrize("state", [{"state": "done:2026-12-17"}, {"claimed": False}])
    def test_done_before_or_claimed_by_another_process(self, state):
        psycopg, executed = self._meta_conn(**state)
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.compact_side_indexes() is None
        assert not any(sql.startswith("REINDEX") for sql in executed)

    def test_a_role_that_does_not_own_the_tables_leaves_it_to_the_owner(self, caplog, monkeypatch):
        """Rather than fail at every idle tick; it says so once."""
        monkeypatch.setattr(pgvector_module, "_SWEEP_SKIP_LOGGED", {})
        caplog.set_level("INFO")
        psycopg, executed = self._meta_conn(owner=False)
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.compact_side_indexes() is None
            assert pgvector_module.compact_side_indexes() is None
        assert not any(sql.startswith(("INSERT", "REINDEX", "DROP")) for sql in executed)
        assert caplog.text.count("left to the tables' owner") == 1

    @pytest.mark.parametrize("granted, missing", [
        ((True, True, True, True, True), None),
        ((False, True, True, True, True), "INSERT on documents_layout"),
        ((True, True, False, True, True), "EXECUTE on documents_dense_copy"),
        ((True, True, True, True, False), "UPDATE on documents"),
    ])
    def test_the_backfill_needs_its_privileges(self, granted, missing, caplog, monkeypatch):
        monkeypatch.setattr(pgvector_module, "_SWEEP_SKIP_LOGGED", {})
        caplog.set_level("INFO")
        psycopg, conn, _ = _psycopg()
        conn.execute.return_value.fetchone.return_value = granted
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.side_backfill_allowed() is (missing is None)
            pgvector_module.side_backfill_allowed()
        assert caplog.text.count("backfill is skipped") == (0 if missing is None else 1)
        assert missing is None or missing in caplog.text

    def test_a_failed_rebuild_gives_its_claim_back(self):
        psycopg, executed = self._meta_conn(fail=True)
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.compact_side_indexes() == "error"
        assert executed[-1].startswith("DELETE FROM docsgpt_vector_meta WHERE key = %s AND value = %s;")
        assert pgvector_module._COMPACTED == {}

    def test_a_server_that_cant_rebuild_concurrently_is_left_alone(self):
        psycopg, executed = self._meta_conn(version=110000)
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.compact_side_indexes() == "skipped"
        assert not any(sql.startswith("REINDEX") for sql in executed)

    def test_a_failed_vacuum_is_only_logged(self, caplog):
        psycopg = MagicMock()
        psycopg.connect.side_effect = ConnectionError("down")
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            pgvector_module.vacuum_side_tables()
        assert "Vacuuming the side tables" in caplog.text

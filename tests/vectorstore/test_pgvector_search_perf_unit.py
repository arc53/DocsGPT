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


#: What a read asks before reading through a side table: the source's flag, under today's generation.
LAYOUT_READY = pgvector_module.side_ready_sql("documents", "layout")
DENSE_READY = pgvector_module.side_ready_sql("documents", "dense")


def _usable(store, layout=True, dense=True):
    """As if the store had looked its side tables up and found them there for its role."""
    pgvector_module._SIDE_TABLES[(store._connection_string, store._table_name)] = (time.monotonic(), (layout, dense))


def _with_side_tables(conn, layout=True, dense=True):
    conn.execute.return_value.fetchone.return_value = (layout, dense)


def _sql(cursor):
    return [str(call.args[0]) for call in cursor.execute.call_args_list]


class TestDenseSearch:
    def test_the_hnsw_ordered_query_has_no_tie_break(self):
        """A column after the distance would stop an HNSW index from returning rows in its own order."""
        store, _, _, _ = _make_store()
        for lean in (False, True):
            assert store._nearest_sql(lean).endswith("ORDER BY embedding <=> %s::vector LIMIT %s;")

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
        exact = cursor.execute.call_args_list[-1]
        assert exact.args[0].startswith("WITH scoped AS MATERIALIZED (SELECT id, embedding <=> %s::vector AS distance "
                                        "FROM documents WHERE source_id = %s), ")
        assert "SELECT '' AS t, CASE WHEN jsonb_typeof(d.metadata) = 'object'" in exact.args[0], \
            "the exact rerun reads lean rows too"
        assert exact.args[1] == ([0.1], "s", 80) and exact.kwargs == {"prepare": False}
        assert isinstance(hits[0][0], LeanDocument)


KEY = pgvector_module.document_key_sql("metadata")


class TestFilteredSearch:
    """A search filtered to documents reads their chunks exactly, found through the document-key index."""

    def test_it_reads_the_documents_chunks_exactly_by_their_key_and_never_counts(self):
        store, _, cursor, _ = _make_store(source_id="s")
        cursor.fetchall.return_value = [(7, "t", {"doc_id": "b"}, 0.25), (9, "u", {"doc_id": "a"}, None)]
        hits = store.search_with_scores("q", k=3, query_vector=[0.1], doc_ids={"b", "a", "a"})
        assert cursor.execute.call_count == 1, "exact already: no count, no second read"
        call = cursor.execute.call_args
        assert call.args[0] == (
            "WITH scoped AS MATERIALIZED (SELECT id, embedding <=> %s::vector AS distance FROM documents "
            f"WHERE source_id = %s AND md5({KEY}) = ANY(%s) AND metadata->>'doc_id' = ANY(%s)), "
            "nearest AS (SELECT id, distance FROM scoped ORDER BY distance, id LIMIT %s) "
            "SELECT n.id, x.t, x.m, n.distance FROM nearest n CROSS JOIN LATERAL (SELECT d.text AS t, d.metadata AS m "
            "FROM documents d WHERE d.id = n.id OFFSET 0) x ORDER BY n.distance, n.id;"
        )
        assert call.args[1] == ([0.1], "s", sorted([_md5("a"), _md5("b")]), ["a", "b"], 3)
        assert call.kwargs == {"prepare": False}
        assert [(doc.doc_id, score) for doc, score in hits] == [("7", 0.75), ("9", None)]

    def test_a_short_answer_is_final(self):
        store, _, cursor, _ = _make_store(source_id="s")
        cursor.fetchall.return_value = [(7, "t", {"doc_id": "a"}, 0.5)]
        assert len(store.search_with_scores("q", k=20, query_vector=[0.1], doc_ids=["a"])) == 1
        assert cursor.execute.call_count == 1
        assert not any("count(*)" in call.args[0] for call in cursor.execute.call_args_list)

    @pytest.mark.parametrize("doc_id", ["", " ", "   ", "123", "-1.5", "true", "false", "null", "[1]", '{"a": 1}',
                                        "[" * 100000, "9" * 5000, "-" + "9" * 5000, "1e999", "NaN", "Infinity"])
    def test_an_id_its_chunks_are_not_keyed_by_is_found_among_the_sources_chunks(self, doc_id):
        store, _, cursor, _ = _make_store(source_id="s")
        cursor.fetchall.return_value = []
        store.search_with_scores("q", k=3, query_vector=[0.1], doc_ids=[doc_id, "a"])
        sql, params = cursor.execute.call_args.args
        assert (
            f"WHERE source_id = %s AND md5({KEY}) = ANY(%s) AND metadata->>'doc_id' = ANY(%s) UNION ALL "
            "SELECT id, embedding <=> %s::vector AS distance FROM documents "
            "WHERE source_id = %s AND metadata->>'doc_id' = ANY(%s)), "
        ) in sql
        assert params == ([0.1], "s", [_md5("a")], ["a"], [0.1], "s", [doc_id], 3)

    @pytest.mark.parametrize("doc_id", ["a", "\t", "\u3000", " x ", '"quoted"', "1a", "abc-123", "0x1F", "NaN1"])
    def test_an_id_that_is_its_chunks_key_goes_through_the_index(self, doc_id):
        assert pgvector_module.doc_id_is_its_key(doc_id)

    def test_only_ids_its_chunks_are_not_keyed_by(self):
        store, _, cursor, _ = _make_store(source_id="s")
        cursor.fetchall.return_value = []
        store.search_with_scores("q", k=3, query_vector=[0.1], doc_ids=[42], lean=True)
        sql, params = cursor.execute.call_args.args
        assert "md5(" not in sql and "WHERE source_id = %s AND metadata->>'doc_id' = ANY(%s)), " in sql
        assert "(SELECT '' AS t, CASE WHEN jsonb_typeof(d.metadata) = 'object' THEN d.metadata - " \
               "'parent_text' ELSE d.metadata END AS m FROM documents d WHERE d.id = n.id OFFSET 0)" in sql
        assert params == ([0.1], "s", ["42"], 3)

    def test_the_threshold_drops_far_rows_and_keeps_rows_without_a_vector(self):
        store, _, cursor, _ = _make_store(source_id="s")
        cursor.fetchall.return_value = [(1, "t", {}, 0.1), (2, "t", {}, 0.6), (3, "t", None, None)]
        hits = store.search_with_scores("q", k=3, query_vector=[0.1], doc_ids=["a"], score_threshold=0.5)
        assert [(doc.doc_id, score) for doc, score in hits] == [("1", 0.9), ("3", None)]

    def test_the_fallback_counts_the_documents_by_their_key(self):
        store, _, cursor, _ = _make_store(source_id="s")
        cursor.fetchone.return_value = (1,)
        assert store._exact_search(cursor, [0.1], 5, [("x",)], doc_ids=["a", " "]) == [("x",)]
        assert cursor.execute.call_args.args == (
            f"SELECT count(*) FROM (SELECT 1 FROM documents WHERE source_id = %s AND md5({KEY}) = ANY(%s) "
            "AND metadata->>'doc_id' = ANY(%s) UNION ALL SELECT 1 FROM documents WHERE source_id = %s "
            "AND metadata->>'doc_id' = ANY(%s) LIMIT %s) available;",
            ("s", [_md5("a")], ["a"], "s", [" "], 5),
        )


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
    def test_it_is_asked_once_a_while(self, monkeypatch):
        store, conn, _, _ = _make_store()
        _with_side_tables(conn)
        assert store._side_tables() == (True, True)
        assert store._side_tables() == (True, True)
        assert conn.execute.call_count == 1
        sql, params = conn.execute.call_args.args
        # This role must be allowed to read each table and the ready table, found beside the vectors table.
        assert sql.count("has_table_privilege(to_regclass(%s), 'SELECT')") == 4 and sql.count("relnamespace") == 8
        assert params == (
            "documents_side_ready_v1", "documents_side_ready_v1", "documents", "documents_layout_v1", "documents_layout_v1",
            "documents", "documents_side_ready_v1", "documents_side_ready_v1", "documents", "documents_dense_v1",
            "documents_dense_v1", "documents",
        )
        later = time.monotonic() + pgvector_module.SIDE_TABLE_RECHECK_SECONDS + 1
        monkeypatch.setattr(pgvector_module.time, "monotonic", lambda: later)
        _with_side_tables(conn, dense=False)
        assert store._side_tables() == (True, False) and conn.execute.call_count == 2

    def test_a_failed_lookup_reads_the_old_way(self):
        store, conn, _, _ = _make_store()
        conn.execute.side_effect = RuntimeError("down")
        assert store._side_tables() == (False, False)
        assert pgvector_module._SIDE_TABLES == {}

    def test_inside_a_transaction_it_runs_under_a_savepoint(self):
        store, conn, cursor, _ = _make_store()
        conn.info.transaction_status.name = "INTRANS"
        conn.cursor.return_value.__enter__.return_value = cursor
        cursor.fetchone.return_value = (True, False)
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
            if "has_table_privilege" in str(sql):
                raise RuntimeError("improper qualified name")

        cursor.execute.side_effect = execute
        assert store._side_tables() == (False, False)
        statements = _sql(cursor)
        assert len(statements) == 3 and "has_table_privilege" in statements[1]
        assert (statements[0], statements[2]) == ("SAVEPOINT docsgpt_probe;", "ROLLBACK TO SAVEPOINT docsgpt_probe;")


class TestReadiness:
    def test_the_generation_is_the_side_tables_file_nodes_their_triggers_and_functions(self):
        sql = pgvector_module.side_generation_sql("documents")
        assert sql.startswith("concat_ws('.', coalesce(pg_relation_filenode(to_regclass('documents_layout_v1'))::text")
        assert "pg_relation_filenode(to_regclass('documents_dense_v1'))" in sql
        # Each trigger only while on for ordinary writers and unconditional (no WHEN), with its catalog row's
        # transaction and its function's.
        assert "SELECT t.oid::text || ':' || t.xmin::text || ':' || p.xmin::text FROM pg_trigger t JOIN pg_proc p " \
               "ON p.oid = t.tgfoid WHERE t.tgrelid = to_regclass('documents_lexical') AND " \
               "t.tgname = 'documents_lexical_side_rows_v1' AND t.tgenabled IN ('O', 'A') AND t.tgqual IS NULL" in sql
        assert "t.tgrelid = to_regclass('documents') AND t.tgname = 'documents_side_rows_v1' AND " \
               "t.tgenabled IN ('O', 'A') AND t.tgqual IS NULL" in sql
        assert "WHERE p.proname = 'documents_dense_copy_v1' AND p.pronamespace = (SELECT relnamespace FROM pg_class " \
               "WHERE oid = to_regclass('documents_dense_v1'))" in sql

    def test_a_source_reads_through_a_table_only_under_the_generation_it_was_checked_under(self):
        assert LAYOUT_READY == (
            "coalesce((SELECT r.layout AND r.generation = " + pgvector_module.side_generation_sql("documents")
            + " FROM documents_side_ready_v1 r WHERE r.source_id = %s), false)"
        )
        assert "r.dense AND" in DENSE_READY

    def test_the_status_is_origins(self, redis):
        """Chunks against index rows, cached under the source's generation: nothing of the side tables."""
        store, _, cursor, _ = _make_store(source_id="s")
        cursor.fetchall.return_value = [(5, 4, 2.0)]
        assert store.lexical_status() == LexicalStatus(5, 4, 2.0)
        assert cursor.execute.call_args.args == (
            "SELECT (SELECT count(*) FROM documents WHERE source_id = %s), count(*), COALESCE(avg(length), 0) "
            "FROM documents_lexical WHERE source_id = %s AND version = %s;", ("s", "s", LEXICAL_VERSION),
        )
        assert list(redis.data) == ["docsgpt:lexical:status:documents:s:0"]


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


class TestTriggers:
    def test_the_chunk_trigger_writes_its_layout_row_from_its_metadata(self):
        _, on_chunk = pgvector_module.side_trigger_bodies(
            "documents", "metadata", "embedding", True, "app", "extensions",
        )
        values = pgvector_module.layout_values("m")
        assert len(values) == 5
        doc_hash, key_hash = values[:2]
        ordinal, start, end = pgvector_module.layout_exprs("m")
        assert values[2:] == (ordinal, start, end)
        # The document by the SQL rule the reads match on, and by Python's they keep by.
        assert doc_hash == f"md5(coalesce({pgvector_module.document_key_sql('m')}, ''))::uuid"
        assert key_hash == f"md5({pgvector_module.document_key_exact_sql('m')})::uuid"
        # On every insert, and on a rewrite of its source or metadata, while its table is there; only what differs.
        # The metadata compared as text: jsonb's ``=`` takes 3 and 3.0 (or a source 17 and 17.0) for one value.
        assert "IF (TG_OP = 'INSERT' OR NEW.source_id IS DISTINCT FROM OLD.source_id\n" \
               "      OR NEW.metadata::text IS DISTINCT FROM OLD.metadata::text) AND to_regclass('\"app\".documents_layout_v1') " \
               "IS NOT NULL THEN" in on_chunk
        assert 'INSERT INTO "app".documents_layout_v1 AS y (id, source_id, doc_hash, key_hash, ordinal, char_start, ' \
               f"char_end)\n    VALUES (NEW.id, NEW.source_id, {doc_hash}, {key_hash}, {ordinal}, {start}, {end})" \
               in on_chunk
        # The ordinal as text: 3.0 is not 3 to the excerpt code.
        assert "WHERE (y.source_id, y.doc_hash, y.key_hash, y.ordinal::text, y.char_start, y.char_end) IS DISTINCT " \
               "FROM (EXCLUDED.source_id, EXCLUDED.doc_hash, EXCLUDED.key_hash, (EXCLUDED.ordinal)::text" in on_chunk
        # A new vector: its copy, keyed by the chunk's index row; pgvector's own ``=``, named.
        assert 'OR NOT (NEW.embedding OPERATOR("extensions".=) OLD.embedding)) AND ' \
               "to_regclass('\"app\".documents_dense_v1') IS NOT NULL THEN" in on_chunk
        assert 'SELECT l.id, l.source_id, md5(l.doc_key)::uuid, "app".documents_dense_copy_v1(NEW.embedding) ' \
               'FROM "app".documents_lexical l WHERE l.id = NEW.id' in on_chunk

    def test_the_index_trigger_writes_the_half_precision_row(self):
        on_lexical, _ = pgvector_module.side_trigger_bodies(
            "documents", "metadata", "embedding", True, "app", "extensions",
        )
        # Nothing while the table is not there (dropped for a new width): the index row is written all the same.
        assert "IF NOT to_regclass('\"app\".documents_dense_v1') IS NOT NULL THEN\n    RETURN NULL;" in on_lexical
        # A rewrite that keeps its source and key, with the row there, writes nothing; else one upsert.
        assert "IF TG_OP = 'UPDATE' AND NEW.source_id IS NOT DISTINCT FROM OLD.source_id\n" \
               "     AND NEW.doc_key IS NOT DISTINCT FROM OLD.doc_key\n" \
               '     AND EXISTS (SELECT 1 FROM "app".documents_dense_v1 WHERE id = NEW.id) THEN' in on_lexical
        # The chunk's vector read under a share lock: a rewrite of it at the same time is waited for.
        assert 'SELECT "app".documents_dense_copy_v1(d.embedding) INTO v FROM "app".documents d WHERE d.id = NEW.id ' \
               "FOR SHARE;" in on_lexical
        # The vector too: a row the chunk trigger could not keep is put right when its index row moves.
        assert "ON CONFLICT (id) DO UPDATE SET source_id = EXCLUDED.source_id, doc_hash = EXCLUDED.doc_hash,\n" \
               "    embedding = EXCLUDED.embedding;" in on_lexical

    def test_without_the_half_precision_table_only_the_layout(self):
        on_lexical, on_chunk = pgvector_module.side_trigger_bodies(
            "documents", "metadata", "embedding", dense=False,
        )
        assert "documents_dense_v1" not in on_lexical + on_chunk
        assert on_lexical.strip() == "BEGIN\n  RETURN NULL;\nEND" and "INSERT INTO documents_layout_v1" in on_chunk

    def test_the_functions_run_as_their_owner_on_a_path_no_one_else_writes(self):
        functions = pgvector_module.side_trigger_sql("documents", "metadata", "embedding", True, "app", "extensions")
        assert [name for name, _, _ in functions] == [
            '"app"."documents_lexical_side_rows_v1"', '"app"."documents_side_rows_v1"',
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
        # Ranked on the index rows alone, picked by their key; each of the top k returns its chunk's key now.
        assert sql.startswith("WITH ranked AS (SELECT l.id, ") and "AND md5(l.doc_key) = ANY(%s)" in sql
        assert "ORDER BY score DESC, l.id LIMIT %s) SELECT ranked.id, '' AS text, " \
               f"jsonb_build_object('doc_id', {pgvector_module.document_key_exact_sql('d.metadata')}), " \
               "ranked.score FROM ranked JOIN documents d ON d.id = ranked.id " in sql
        assert "ranked.doc_key" not in sql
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
        ("key", f"d.id, '' AS text, jsonb_build_object('doc_id', "
                f"{pgvector_module.document_key_exact_sql('d.metadata')})"),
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
        # The lean hit's document is its chunk's key now; the index row's key only picks the candidates.
        sql = cursor.execute.call_args.args[0]
        assert sql.startswith(f"SELECT d.id, '' AS text, jsonb_build_object('doc_id', "
                              f"{pgvector_module.document_key_exact_sql('d.metadata')}), ")
        assert "AND md5(l.doc_key) = ANY(%s)" in sql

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
    def _store(self, dense=True):
        store, _, cursor, _ = _make_store(source_id="s")
        _usable(store, dense=dense)
        return store, cursor

    def test_the_band_is_measured_again_in_full_precision_after_the_statement_asks_for_the_flag(self):
        store, cursor = self._store()
        cursor.fetchall.return_value = [(True, 5, _uuid("b"), 0.25, "b"), (True, 9, _uuid("a"), None, "a2")]
        hits = store.lexical_dense([0.1, 0.2], 80, ["b", "a"], lean=True)
        sql, params = cursor.execute.call_args.args
        assert sql.startswith(f"WITH ok AS MATERIALIZED (SELECT {DENSE_READY} AS ok), ")
        assert "FROM documents_dense_v1 WHERE (SELECT ok FROM ok) AND source_id = %s AND doc_hash = ANY(%s::uuid[])" \
               in sql
        assert "embedding <=> %s::vector::halfvec AS d16" in sql
        assert "t AS (SELECT d16 FROM c ORDER BY d16 OFFSET %s LIMIT 1)" in sql
        # No copy (NULL) or no distance (NaN): always measured in full precision.
        assert "WHERE d16 IS NULL OR d16 = 'NaN'::float8 OR d16 <= COALESCE((SELECT d16 FROM t), " \
               "'Infinity'::float8) + %s" in sql
        # Each band row read by its key, its index row the source's (a guard).
        assert "SELECT ok.ok, b.id, b.doc_hash, x.distance, x.doc_key FROM ok LEFT JOIN (b CROSS JOIN LATERAL " \
               "(SELECT (d.embedding <=> %s::vector) AS distance, " \
               f"{pgvector_module.document_key_exact_sql('d.metadata')} AS doc_key FROM documents d " \
               "JOIN documents_lexical l ON l.id = d.id WHERE d.id = b.id AND l.source_id = %s OFFSET 0) x) ON ok.ok" \
               in sql
        assert sql.endswith("ORDER BY x.distance, b.id LIMIT %s;")
        assert params == ("s", [0.1, 0.2], "s", sorted([_md5("a"), _md5("b")]), 79, pgvector_module.DENSE_BAND,
                          [0.1, 0.2], "s", 80)
        # Picked by the index key's hash; each hit's document is its chunk's key now ("a2" after a rewrite).
        assert [(hit.doc_id, hit.metadata, score) for hit, score in hits] == [
            ("5", {"doc_id": "b"}, 0.75), ("9", {"doc_id": "a2"}, 0.0),
        ]
        assert all(isinstance(hit, LeanDocument) for hit, _ in hits)

    def test_ready_with_no_rows_is_no_rows(self):
        store, cursor = self._store()
        cursor.fetchall.return_value = [(True, None, None, None, None)]
        assert store.lexical_dense([0.1], 5, ["a"], lean=True) == []
        assert cursor.execute.call_count == 1

    def test_not_ready_reads_the_full_vectors_in_the_same_call(self):
        store, cursor = self._store()
        cursor.fetchall.side_effect = [[(False, None, None, None, None)], [(4, "", {"doc_id": "a"}, 0.5)]]
        hits = store.lexical_dense([0.1], 5, ["a"], lean=True)
        first, second = _sql(cursor)
        assert "documents_dense_v1" in first and "documents_dense_v1" not in second
        assert [hit.doc_id for hit, _ in hits] == ["4"]

    def test_the_band_holds_every_row_of_the_exact_top_k(self):
        """Worst case on a cosine: 8u (u = 2**-11) for a kept copy; the band must be twice that."""
        assert pgvector_module.DENSE_BAND >= 2 * 8 * 2 ** -11

    @pytest.mark.parametrize("vector, kwargs, dense, switch", [
        ([1e6, 0.0], {"lean": True}, True, True),  # a query out of half precision's range
        ([0.1], {"lean": False}, True, True),
        ([0.1], {"lean": True, "doc_ids": ["x"]}, True, True),
        ([0.1], {"lean": True}, False, True),  # the table isn't there for this role
        ([0.1], {"lean": True}, True, False),  # turned off
    ])
    def test_otherwise_the_full_vectors_are_read(self, vector, kwargs, dense, switch, monkeypatch):
        monkeypatch.setattr(pgvector_module.settings, "PGVECTOR_DENSE_SIDE_TABLE", switch)
        store, cursor = self._store(dense=dense)
        cursor.fetchall.return_value = []
        store.lexical_dense(vector, 5, ["a"], **kwargs)
        assert not any("documents_dense_v1" in sql for sql in _sql(cursor))

    def test_a_failed_half_precision_read_reads_the_full_vectors(self):
        store, cursor = self._store()

        def execute(sql, *args, **kwargs):
            if "documents_dense_v1" in sql:
                raise RuntimeError("relation documents_dense_v1 does not exist")

        cursor.execute.side_effect = execute
        # Only the full read's statement gets this far: the half-precision one raised first.
        cursor.fetchall.return_value = [(7, "", {"doc_id": "a"}, 0.25)]
        hits = store.lexical_dense([0.1, 0.2], 5, ["a"], lean=True)
        statements = _sql(cursor)
        assert "documents_dense_v1" in statements[0], "the half-precision read was tried first"
        assert not any("documents_dense_v1" in sql for sql in statements[1:])
        assert statements[-1].endswith("ORDER BY d.embedding <=> %s::vector, d.id LIMIT %s;")
        assert [(hit.doc_id, hit.metadata, score) for hit, score in hits] == [("7", {"doc_id": "a"}, 0.75)]


class TestLayoutReads:
    def _store(self, layout=True):
        store, _, cursor, _ = _make_store(source_id="s")
        _usable(store, layout=layout)
        return store, cursor

    def test_a_documents_chunks_are_found_through_the_layout(self):
        store, cursor = self._store()
        cursor.fetchall.return_value = [(True, 3, "t", {"doc_id": "a"}), (True, 4, "u", {"doc_id": "zz"})]
        rows = store.chunks_of_documents(["a", "b", "a"], limit=7)
        sql, params = cursor.execute.call_args.args
        assert sql.startswith(
            f"WITH ok AS MATERIALIZED (SELECT {LAYOUT_READY} AS ok), c AS MATERIALIZED (SELECT y.id, y.doc_hash, "
            "y.key_hash, y.ordinal, y.char_start, y.char_end FROM documents_layout_v1 y WHERE (SELECT ok FROM ok) "
            "AND y.source_id = %s AND y.doc_hash = ANY(%s::uuid[]) ORDER BY y.ordinal NULLS LAST, y.id LIMIT %s) "
        )
        # Its chunks checked to be the source's (a guard).
        assert sql.endswith("SELECT ok.ok, d.id, d.text, d.metadata FROM ok LEFT JOIN (c JOIN documents d "
                            "ON d.id = c.id AND d.source_id = %s) ON ok.ok ORDER BY c.ordinal NULLS LAST, c.id;")
        assert params == ("s", "s", sorted([_md5("a"), _md5("b")]), 7, "s")
        # The key is checked again on each chunk's metadata.
        assert rows == [{"doc_id": "3", "text": "t", "metadata": {"doc_id": "a"}}]

    def test_not_ready_reads_the_metadata_in_the_same_call(self):
        store, cursor = self._store()
        cursor.fetchall.side_effect = [[(False, None, None, None)], [(3, "t", {"doc_id": "a"})]]
        assert store.chunks_of_documents(["a"]) == [{"doc_id": "3", "text": "t", "metadata": {"doc_id": "a"}}]
        first, second = _sql(cursor)
        assert "documents_layout_v1" in first and "documents_layout_v1" not in second

    def test_ready_with_no_rows_is_no_rows(self):
        store, cursor = self._store()
        cursor.fetchall.return_value = [(True, None, None, None)]
        assert store.chunks_of_documents(["a"]) == [] and cursor.execute.call_count == 1

    def test_a_table_not_there_for_this_role_is_not_tried(self):
        store, cursor = self._store(layout=False)
        cursor.fetchall.return_value = []
        store.chunks_of_documents(["a"])
        assert not any("documents_layout_v1" in sql for sql in _sql(cursor))

    def test_the_excerpt_rows_carry_text_and_position_only(self):
        store, cursor = self._store()
        cursor.fetchall.return_value = [
            (True, 3, "t", _uuid("a"), Decimal("2"), 0, 5), (True, 4, "u", _uuid("a"), Decimal("2.5"), None, None),
        ]
        rows = store.excerpt_chunks(["a", "b"], ["a"], limit=9)
        sql, params = cursor.execute.call_args.args
        # Of the full read's rows (by the SQL key), those whose key by Python's rule is kept.
        assert sql.endswith("SELECT ok.ok, c.id, d.text, c.key_hash, c.ordinal, c.char_start, c.char_end FROM ok "
                            "LEFT JOIN (c JOIN documents d ON d.id = c.id AND d.source_id = %s) ON ok.ok AND "
                            "c.key_hash = ANY(%s::uuid[]) ORDER BY c.ordinal NULLS LAST, c.id;")
        assert params == ("s", "s", sorted([_md5("a"), _md5("b")]), 9, "s", [_md5("a")])
        assert rows == [
            {"doc_id": "3", "text": "t", "_lean": True,
             "metadata": {"doc_id": "a", "ordinal": 2, "char_start": 0, "char_end": 5}},
            {"doc_id": "4", "text": "u", "_lean": True, "metadata": {"doc_id": "a"}},
        ]

    def test_each_documents_first_chunk(self):
        store, cursor = self._store()
        cursor.fetchall.return_value = [(True, _uuid("a"), {"doc_id": "a"}), (True, _uuid("b"), {"doc_id": "x"})]
        assert store.document_first_chunks(["a", "b"]) == {"a": {"metadata": {"doc_id": "a"}}}
        sql, params = cursor.execute.call_args.args
        assert ", f AS (SELECT DISTINCT ON (key_hash) id, key_hash FROM c WHERE key_hash = ANY(%s::uuid[]) " \
               "ORDER BY key_hash, ordinal NULLS LAST, id) SELECT ok.ok, f.key_hash, CASE WHEN " \
               "jsonb_typeof(d.metadata) = 'object' THEN d.metadata - 'parent_text' ELSE d.metadata END FROM ok " \
               "LEFT JOIN (f JOIN documents d ON d.id = f.id AND d.source_id = %s) ON ok.ok;" in sql
        keys = sorted([_md5("a"), _md5("b")])
        assert params == ("s", "s", keys, 5000, keys, "s")

    def test_without_the_layout_the_metadata_is_read_once_a_row(self):
        store, cursor = self._store(layout=False)
        cursor.fetchall.return_value = [(3, "t", {"doc_id": "a"})]
        assert store.excerpt_chunks(["a", "b"], ["a"]) == [{"doc_id": "3", "text": "t", "metadata": {"doc_id": "a"}}]
        sql, params = cursor.execute.call_args.args
        # Read once, whole, whatever its JSON type (``|| '{}'`` would turn a scalar into an array).
        assert "CROSS JOIN LATERAL (SELECT jsonb_path_query_first(d.metadata, '$') AS m OFFSET 0) x" in sql
        assert ", d.text AS t, CASE WHEN jsonb_typeof(x.m) = 'object' THEN x.m - 'parent_text' ELSE x.m END AS mm " \
               "FROM" in sql
        key = pgvector_module.document_key_exact_sql("c.mm")
        assert sql.endswith(f"SELECT c.id, c.t, c.mm FROM c WHERE {key} = ANY(%s) ORDER BY c.o NULLS LAST, c.id;")
        assert params == ("s", sorted([_md5("a"), _md5("b")]), ["a", "b"], 5000, ["a"])
        cursor.fetchall.return_value = [("a", {"doc_id": "a"})]
        assert store.document_first_chunks(["a"]) == {"a": {"metadata": {"doc_id": "a"}}}
        # Each document's first row by the key the full read keeps rows by (Python's rule).
        assert f"SELECT DISTINCT ON ({key}) {key}, c.mm FROM c WHERE {key} = ANY(%s) ORDER BY {key}, c.o NULLS " \
               "LAST, c.id;" in cursor.execute.call_args.args[0]

    def test_nothing_to_read(self):
        store, cursor = self._store()
        assert store.excerpt_chunks([], ["a"]) == [] and store.excerpt_chunks(["a"], []) == []
        assert store.document_first_chunks([""]) == {}
        cursor.execute.assert_not_called()

    def test_lean_metadata_is_typed_as_the_stored_json(self):
        assert pgvector_module._lean_metadata("k", Decimal("3"), 1, 2) == {
            "doc_id": "k", "ordinal": 3, "char_start": 1, "char_end": 2,
        }
        assert pgvector_module._lean_metadata("k", Decimal("3.5"), None, None) == {"doc_id": "k"}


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
        assert (sibling._source_id, sibling._embedding) == (
            "s", store._embedding,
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


class _Pass:
    """A scripted pass of the sweep through a source: what each of its statements answers."""

    GEN = "1.2.3:4:5.6:7:8.9"

    def __init__(self, store, conn, cursor, state=None, chunks=(1, 2, 3), layout=((1,), (2,)), dense=((2,),),
                 marked=True, strays=(), busy=False):
        import psycopg

        self.statements = []
        chunk_ids = list(chunks)

        def fetchall():
            sql, params = self.statements[-1]
            if sql.startswith("SELECT concat_ws"):
                return [(self.GEN,)]
            if sql.startswith("SELECT scan_generation"):
                return [state] if state else []
            if sql.startswith("SELECT id FROM documents WHERE source_id = %s AND id > %s"):
                after, size = params[1], params[2]
                return [(i,) for i in chunk_ids if i > after][:size]
            if sql.startswith("SELECT id FROM documents WHERE source_id = %s ORDER BY id"):
                return [(i,) for i in chunk_ids][:params[1]]
            if sql.startswith("SELECT d.id FROM documents d CROSS JOIN LATERAL"):
                return [row for row in layout if row[0] in params[0]]
            if sql.startswith("SELECT l.id FROM documents_lexical l JOIN documents d ON d.id = l.id LEFT JOIN"):
                return [row for row in dense if row[0] in params[0]]
            if "FOR SHARE" in sql:
                return [(i,) for i in params[0]]
            if sql.startswith(("SELECT y.id FROM documents_layout_v1", "SELECT x.id FROM documents_dense_v1")):
                return list(strays)
            if sql.startswith("UPDATE documents_side_ready_v1 SET layout = true"):
                return [(True,)] if marked else []
            return []

        def execute(sql, params=None, **kwargs):
            self.statements.append((str(sql), params))
            if busy and "FOR SHARE" in str(sql):
                raise psycopg.errors.LockNotAvailable("canceling statement due to lock timeout")

        cursor.execute.side_effect = execute
        cursor.fetchall.side_effect = fetchall
        cursor.rowcount = 1

    @property
    def sql(self):
        return [sql for sql, _ in self.statements]


class TestBackfill:
    def test_a_pass_goes_through_the_sources_own_chunks_a_slice_at_a_time_and_marks_at_its_end(self, monkeypatch):
        monkeypatch.setattr(pgvector_module, "SIDE_SCAN_WINDOW", 2)
        store, conn, cursor, _ = _make_store(source_id="s")
        _with_side_tables(conn)
        run = _Pass(store, conn, cursor)
        done = store.backfill_side_rows(limit=10, batch_size=5)
        statements = run.sql
        # Recorded with the generation and whether it keeps the half-precision rows.
        begun = next(params for sql, params in run.statements if sql.startswith(
            "INSERT INTO documents_side_ready_v1 AS r (source_id, scan_generation, scan_next)"))
        assert begun == ("s", f"{_Pass.GEN}|dense")
        # The source's own chunks, by its (source_id, id) index: wherever they are, the pass costs them alone.
        slices = [params for sql, params in run.statements if sql.startswith("SELECT id FROM documents WHERE")]
        # The first from the source's first chunk, whatever its id (no lower bound), then after the last one read.
        assert slices == [("s", 2), ("s", 2, 2)]
        assert any(sql.startswith("SELECT id FROM documents WHERE source_id = %s ORDER BY id LIMIT %s")
                   for sql in statements)
        windows = [sql for sql in statements if sql.startswith("SELECT d.id FROM documents d CROSS JOIN LATERAL")]
        assert len(windows) == 2 and all("WHERE d.id = ANY(%s) AND (y.id IS NULL OR" in sql for sql in windows)
        dense_windows = [sql for sql in statements if sql.startswith(
            "SELECT l.id FROM documents_lexical l JOIN documents d ON d.id = l.id LEFT JOIN documents_dense_v1 x")]
        assert len(dense_windows) == 2 and "ORDER BY md5(l.doc_key), y.ordinal NULLS LAST, l.id;" in dense_windows[0]
        assert sum(sql.startswith("UPDATE documents_side_ready_v1 SET scan_next = %s") for sql in statements) == 2
        # No row skipped: each batch waits for a write holding one, a short while.
        locks = [sql for sql in statements if "FOR SHARE" in sql]
        chunk_lock = "SELECT d.id FROM documents d WHERE d.id = ANY(%s) ORDER BY d.id FOR SHARE;"
        index_lock = "SELECT l.id FROM documents_lexical l WHERE l.id = ANY(%s) ORDER BY l.id FOR SHARE;"
        assert locks == [chunk_lock, chunk_lock, index_lock], "the layout batch, then the dense one's chunks first"
        assert not any("SKIP LOCKED" in sql or "FOR SHARE OF" in sql for sql in statements)
        # One short lock wait per batch, set before its first locking read.
        assert statements.count(f"SET LOCAL lock_timeout = '{pgvector_module.SIDE_LOCK_TIMEOUT}';") == 2
        assert statements[statements.index(index_lock) - 1] == chunk_lock
        # At its end: the strays, through the side tables' own indexes, then marked under what it began under.
        assert any(sql.startswith("SELECT y.id FROM documents_layout_v1 y JOIN documents d ON d.id = y.id WHERE "
                                  "y.source_id = %s AND d.source_id <> %s") for sql in statements)
        assert any("UNION SELECT l.id FROM documents_lexical l JOIN documents d ON d.id = l.id WHERE l.source_id = %s "
                   "AND d.source_id <> %s" in sql for sql in statements)
        mark, params = run.statements[-1]
        assert mark.startswith("UPDATE documents_side_ready_v1 SET layout = true, dense = %s, generation = "
                               "split_part(scan_generation, '|', 1)")
        assert f"split_part(scan_generation, '|', 1) = {pgvector_module.side_generation_sql('documents')}" in mark
        assert params == (True, "s", f"{_Pass.GEN}|dense")
        assert done == {"layout": 1, "dense": 1, "scanned": 3, "ready": True}  # one batch: its row count, 1

    def test_a_pass_goes_on_from_where_it_stopped_under_the_same_generation_and_mode(self, monkeypatch):
        monkeypatch.setattr(pgvector_module, "SIDE_SCAN_WINDOW", 2)
        store, conn, cursor, _ = _make_store(source_id="s")
        _with_side_tables(conn, dense=False)
        run = _Pass(store, conn, cursor, state=(f"{_Pass.GEN}|layout", 1))
        done = store.backfill_side_rows(budget=3)
        assert [params for sql, params in run.statements if sql.startswith("SELECT id FROM documents WHERE")] == [
            ("s", 1, 2), ("s", 3, 2),
        ]
        assert done["scanned"] == 2 and done["ready"] is True, "a slice that comes back empty ends it"

    @pytest.mark.parametrize("state", [("another|layout", 1), (f"{_Pass.GEN}|dense", 1)])
    def test_a_pass_begun_under_another_generation_or_mode_begins_again(self, state):
        store, conn, cursor, _ = _make_store(source_id="s")
        _with_side_tables(conn, dense=False)
        run = _Pass(store, conn, cursor, state=state)
        store.backfill_side_rows()
        assert [params for sql, params in run.statements if sql.startswith("SELECT id FROM documents WHERE")][0] \
            == ("s", pgvector_module.SIDE_SCAN_WINDOW), "from the first chunk"

    def test_a_budget_spent_marks_nothing(self, monkeypatch):
        monkeypatch.setattr(pgvector_module, "SIDE_SCAN_WINDOW", 1)
        store, conn, cursor, _ = _make_store(source_id="s")
        _with_side_tables(conn, dense=False)
        run = _Pass(store, conn, cursor, chunks=(1, 2, 3, 4, 5))
        done = store.backfill_side_rows(budget=2)
        assert done["scanned"] == 2 and done["ready"] is False
        assert not any(sql.startswith("UPDATE documents_side_ready_v1 SET layout = true") for sql in run.sql)

    def test_a_deadline_passed_stops_the_pass_between_slices_and_marks_nothing(self, monkeypatch):
        """The tick's time budget: the slice under way ends, its place is recorded, and the rest waits."""
        monkeypatch.setattr(pgvector_module, "SIDE_SCAN_WINDOW", 1)
        clock = [100.0]
        monkeypatch.setattr(pgvector_module.time, "monotonic", lambda: clock[0])
        store, conn, cursor, _ = _make_store(source_id="s")
        _with_side_tables(conn, dense=False)
        run = _Pass(store, conn, cursor, chunks=(1, 2, 3, 4, 5))
        scripted = cursor.execute.side_effect

        def execute(sql, params=None, **kwargs):
            scripted(sql, params, **kwargs)
            if str(sql).startswith("UPDATE documents_side_ready_v1 SET scan_next"):
                clock[0] += 1.0  # each slice takes a second

        cursor.execute.side_effect = execute
        done = store.backfill_side_rows(deadline=102.0)
        assert done["scanned"] == 2 and done["ready"] is False and done["out_of_time"] is True
        recorded = [params[0] for sql, params in run.statements
                    if sql.startswith("UPDATE documents_side_ready_v1 SET scan_next")]
        assert recorded == [1, 2], "goes on after chunk 2 at the next tick"
        assert not any(sql.startswith("UPDATE documents_side_ready_v1 SET layout = true") for sql in run.sql)

    def test_a_deadline_already_passed_begins_no_slice(self, monkeypatch):
        monkeypatch.setattr(pgvector_module.time, "monotonic", lambda: 500.0)
        store, conn, cursor, _ = _make_store(source_id="s")
        _with_side_tables(conn, dense=False)
        run = _Pass(store, conn, cursor)
        done = store.backfill_side_rows(deadline=499.0)
        assert done["scanned"] == 0 and done["ready"] is False
        assert not any(sql.startswith("SELECT id FROM documents WHERE") for sql in run.sql)

    def test_a_row_held_by_a_write_stops_the_pass_without_going_past_it(self):
        store, conn, cursor, _ = _make_store(source_id="s")
        _with_side_tables(conn, dense=False)
        run = _Pass(store, conn, cursor, busy=True)
        done = store.backfill_side_rows()
        assert done["busy"] is True and done["ready"] is False
        assert not any(sql.startswith("UPDATE documents_side_ready_v1 SET scan_next") for sql in run.sql)
        conn.rollback.assert_called()

    def test_a_later_batch_that_fails_leaves_the_committed_ones_counted(self):
        """So the sweep charges them to its budget: the second batch reports rows, then its commit fails."""
        store, conn, cursor, _ = _make_store(source_id="s")
        cursor.fetchall.side_effect = [[(1,), (2,)], [(3,)]]
        cursor.rowcount = 2
        conn.commit.side_effect = [None, RuntimeError("connection lost")]
        done = {"layout": 0}
        with pytest.raises(RuntimeError):
            store._backfill_batches("SELECT ...", "INSERT ...", [1, 2, 3], 2, done, "layout")
        assert done == {"layout": 2}, "the first batch's rows alone"
        assert conn.rollback.call_count == 1

    def test_a_failed_batch_rolls_back_and_raises(self):
        store, conn, cursor, _ = _make_store(source_id="s")
        cursor.execute.side_effect = RuntimeError("lock timeout")
        with pytest.raises(RuntimeError):
            store._backfill_batches("SELECT ...", "INSERT ...", [1, 2], 10)
        conn.rollback.assert_called_once()

    def test_nothing_without_side_tables(self):
        store, conn, cursor, _ = _make_store(source_id="s")
        _with_side_tables(conn, layout=False, dense=False)
        assert store.backfill_side_rows() == {"layout": 0, "dense": 0, "scanned": 0, "ready": False}
        cursor.execute.assert_not_called()
        assert conn.execute.call_count == 1, "the side tables looked up afresh, once"

    def test_the_one_statement_check_looks_both_ways(self):
        """No row of its chunks wrong, and no row tagged with it that is another source's chunk's."""
        store, _, cursor, _ = _make_store(source_id="s")
        cursor.fetchall.return_value = [(True, True)]
        assert store.mark_side_ready() is True
        sql, params = cursor.execute.call_args.args
        assert "AND NOT EXISTS (SELECT y.id FROM documents_layout_v1 y JOIN documents d ON d.id = y.id " \
               "WHERE y.source_id = %s AND d.source_id <> %s)" in sql
        assert "AND NOT EXISTS (SELECT x.id FROM documents_dense_v1 x JOIN documents_lexical l ON l.id = x.id " \
               "WHERE x.source_id = %s AND l.source_id <> %s)" in sql
        assert params == ("s",) * 7

    def test_a_source_with_rows_left_is_not_marked(self):
        store, _, cursor, _ = _make_store(source_id="s")
        cursor.fetchall.return_value = [(False, True)]
        assert store.mark_side_ready() is False
        cursor.fetchall.return_value = []  # a trigger missing: nothing written
        assert store.mark_side_ready() is False
        cursor.fetchall.return_value = [(True, False)]
        assert store.mark_side_ready(dense=False) is True and store.mark_side_ready() is False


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

    def test_the_sources_not_ready_under_todays_generation(self):
        psycopg, conn, cursor = _psycopg(fetchone=[(True, True, True)], fetchall=[[("b",)]])
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.side_sources_pending(["a", "b"]) == ["b"]
        statements = _sql(cursor)
        assert "LEFT JOIN documents_side_ready_v1 r ON r.source_id = s.id WHERE NOT coalesce(r.layout AND r.dense " \
               f"AND r.generation = {pgvector_module.side_generation_sql('documents')}, false) ORDER BY s.n;" \
               in statements[1]
        assert statements[2] == "DELETE FROM documents_side_ready_v1 WHERE source_id <> ALL(%s::text[]);"
        conn.commit.assert_called_once()

    def test_without_the_dense_table_the_layout_alone_and_a_role_that_may_not_deletes_nothing(self):
        psycopg, _, cursor = _psycopg(fetchone=[(True, False, False)], fetchall=[[]])
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.side_sources_pending(["a"]) == []
        statements = _sql(cursor)
        assert "coalesce(r.layout AND r.generation" in statements[1] and len(statements) == 2

    def test_a_role_that_keeps_the_layout_alone_asks_for_it_alone(self):
        psycopg, _, cursor = _psycopg(fetchone=[(True, True, False)], fetchall=[[]])
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.side_sources_pending(["a"], dense=False) == []
        assert "coalesce(r.layout AND r.generation" in _sql(cursor)[1]

    def test_no_side_tables_nothing_to_do(self):
        psycopg, _, _ = _psycopg(fetchone=[(False, False, False)])
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.side_sources_pending(["a"]) is None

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
        assert "VACUUM (ANALYZE) documents_layout_v1;" in statements
        assert "VACUUM (ANALYZE) documents_dense_v1;" not in statements

    @staticmethod
    def _meta_conn(state=None, claimed=True, version=170000, fail=False, indexes=((True, True), (True, True)),
                   leftovers=(), owner=True, generation="16401.16410.16420.16421", settled=1, tables=(True, True)):
        conn = MagicMock()
        executed = []
        index_states = list(indexes)

        def execute(sql, params=None):
            executed.append(sql)
            result = MagicMock()
            if sql.startswith("SELECT to_regclass(%s) IS NOT NULL, to_regclass(%s) IS NOT NULL, to_regclass(%s) "
                              "IS NOT NULL, to_regclass(%s) IS NOT NULL;"):
                result.fetchone.return_value = (tables[0], tables[1], True, True)
            elif sql.startswith("SELECT concat_ws"):
                result.fetchone.return_value = (generation,)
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
            assert pgvector_module.compact_side_indexes(["a"]) == "rebuilt"
            assert executed[-1].startswith("UPDATE docsgpt_vector_meta SET value = 'done:' || now()::text")
            assert pgvector_module.compact_side_indexes(["a"]) is None, "once per process"
        assert [sql for sql in executed if sql.startswith("REINDEX")] == [
            "REINDEX INDEX CONCURRENTLY documents_layout_v1_order_idx;",
            "REINDEX INDEX CONCURRENTLY documents_dense_v1_doc_idx;",
        ]
        assert pgvector_module._COMPACTED == {"postgresql://u:p@h/db": "side_indexes_compacted:16401.16410.16420.16421"}

    def test_the_claim_is_made_only_under_its_generation_with_every_source_ready(self):
        """The sweep looked, then the tables were emptied: the claim's own statement asks again."""
        psycopg, executed = self._meta_conn()
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            pgvector_module.compact_side_indexes(["a", "b"])
        claim = next(sql for sql in executed if sql.startswith("INSERT INTO docsgpt_vector_meta"))
        generation = pgvector_module.side_generation_sql("documents")
        assert f"WHERE %s = {generation} AND NOT EXISTS (SELECT 1 FROM unnest(%s::text[]) s(id) " \
               "LEFT JOIN documents_side_ready_v1 r ON r.source_id = s.id WHERE NOT coalesce(r.layout AND r.dense " \
               f"AND r.generation = {generation}, false))" in claim

    def test_side_tables_of_another_generation_are_rebuilt_once_more(self):
        psycopg, executed = self._meta_conn()
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.compact_side_indexes(["a"]) == "rebuilt"
        psycopg, executed = self._meta_conn(generation="16401.17000.16420.16421")
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.compact_side_indexes(["a"]) == "rebuilt"
        assert sum(sql.startswith("REINDEX") for sql in executed) == 2

    def test_a_claim_is_a_lease_taken_over_once_it_runs_out(self):
        """A process killed mid-rebuild leaves its claim; another takes it over after the lease."""
        psycopg, executed = self._meta_conn(state="claimed:2026-12-17 10:00:00+00|token")
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            pgvector_module.compact_side_indexes(["a"])
        claim = next(sql for sql in executed if sql.startswith("INSERT INTO docsgpt_vector_meta"))
        assert "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value WHERE meta.value LIKE 'claimed:%%' AND " \
               "split_part(substr(meta.value, 9), '|', 1)::timestamptz < now() - make_interval(secs => %s)" in claim
        assert "'claimed:' || now()::text || '|' || %s" in claim, "with a token of its own"

    def test_a_process_whose_claim_was_taken_over_settles_nothing(self):
        psycopg, executed = self._meta_conn(settled=0)
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.compact_side_indexes(["a"]) is None
        assert executed[-1].startswith("UPDATE docsgpt_vector_meta SET value = 'done:' || now()::text "
                                       "WHERE key = %s AND value = %s;")
        assert pgvector_module._COMPACTED == {}

    def test_nothing_without_a_layout_table(self):
        psycopg, executed = self._meta_conn(tables=(False, False))
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.compact_side_indexes(["a"]) is None
        assert not any(sql.startswith(("INSERT", "REINDEX", "UPDATE")) for sql in executed)

    def test_a_failed_rebuilds_leftovers_are_dropped_first(self):
        psycopg, executed = self._meta_conn(leftovers=("documents_layout_v1_order_idx_ccnew", "x_ccold1"))
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            pgvector_module.compact_side_indexes(["a"])
        drops = [sql for sql in executed if sql.startswith("DROP INDEX")]
        assert drops == ['DROP INDEX CONCURRENTLY IF EXISTS "documents_layout_v1_order_idx_ccnew";',
                         'DROP INDEX CONCURRENTLY IF EXISTS "x_ccold1";']
        assert executed.index(drops[-1]) < next(i for i, sql in enumerate(executed) if sql.startswith("REINDEX"))

    @pytest.mark.parametrize("indexes", [((True, False),), ((True, True), (True, False))])
    def test_nothing_is_claimed_while_an_index_is_missing(self, indexes):
        psycopg, executed = self._meta_conn(indexes=indexes)
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.compact_side_indexes(["a"]) is None
        assert not any(sql.startswith(("INSERT", "REINDEX")) for sql in executed)
        assert pgvector_module._COMPACTED == {}, "asked again next time"

    @pytest.mark.parametrize("state", [{"state": "done:2026-12-17"}, {"claimed": False}])
    def test_done_before_or_claimed_by_another_process(self, state):
        psycopg, executed = self._meta_conn(**state)
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.compact_side_indexes(["a"]) is None
        assert not any(sql.startswith("REINDEX") for sql in executed)

    def test_a_role_that_does_not_own_the_tables_leaves_it_to_the_owner(self, caplog, monkeypatch):
        """Rather than fail at every idle tick; it says so once."""
        monkeypatch.setattr(pgvector_module, "_SWEEP_SKIP_LOGGED", {})
        caplog.set_level("INFO")
        psycopg, executed = self._meta_conn(owner=False)
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.compact_side_indexes(["a"]) is None
            assert pgvector_module.compact_side_indexes(["a"]) is None
        assert not any(sql.startswith(("INSERT", "REINDEX", "DROP")) for sql in executed)
        assert caplog.text.count("left to the tables' owner") == 1

    @pytest.mark.parametrize("granted, allowed, missing", [
        ((True, True, True, True, True, True, True), (True, True), None),
        ((False, True, True, True, True, True, True), (False, False), "INSERT, UPDATE on documents_layout_v1"),
        ((True, False, True, True, True, True, True), (False, False), "INSERT, UPDATE on documents_side_ready_v1"),
        ((True, True, False, True, True, True, True), (False, False), "UPDATE on documents"),
        # The half-precision rows' alone missing: the layout is kept, the sources read through it only.
        ((True, True, True, True, True, False, True), (True, False), "EXECUTE on documents_dense_copy_v1"),
        ((True, True, True, True, False, True, True), (True, False), "INSERT, UPDATE on documents_dense_v1"),
        ((True, True, True, False, False, False, False), (True, False), None),  # no half-precision table
    ])
    def test_the_backfill_needs_its_privileges(self, granted, allowed, missing, caplog, monkeypatch):
        monkeypatch.setattr(pgvector_module, "_SWEEP_SKIP_LOGGED", {})
        caplog.set_level("INFO")
        psycopg, conn, _ = _psycopg()
        conn.execute.return_value.fetchone.return_value = granted
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.side_backfill_allowed() == allowed
            pgvector_module.side_backfill_allowed()
        assert caplog.text.count("backfill is skipped") == (0 if missing is None else 1), "once a process"
        assert missing is None or missing in caplog.text
        sql = conn.execute.call_args.args[0]
        assert sql.count("has_table_privilege(to_regclass(%s), 'INSERT') AND has_table_privilege(to_regclass(%s), "
                         "'UPDATE')") == 3, "both: a list of privileges is true when any one is held"

    def test_a_failed_rebuild_gives_its_claim_back(self):
        psycopg, executed = self._meta_conn(fail=True)
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.compact_side_indexes(["a"]) == "error"
        assert executed[-1].startswith("DELETE FROM docsgpt_vector_meta WHERE key = %s AND value = %s;")
        assert pgvector_module._COMPACTED == {}

    def test_a_server_that_cant_rebuild_concurrently_is_left_alone(self):
        psycopg, executed = self._meta_conn(version=110000)
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            assert pgvector_module.compact_side_indexes(["a"]) == "skipped"
        assert not any(sql.startswith("REINDEX") for sql in executed)

    def test_a_failed_vacuum_is_only_logged(self, caplog):
        psycopg = MagicMock()
        psycopg.connect.side_effect = ConnectionError("down")
        with patch.dict("sys.modules", {"psycopg": psycopg}):
            pgvector_module.vacuum_side_tables()
        assert "Vacuuming the side tables" in caplog.text

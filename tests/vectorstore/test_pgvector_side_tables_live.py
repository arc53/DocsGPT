"""Live pgvector: the layout and half-precision side tables, the reads through them, and per-source HNSW indexes.

Every read through a side table is compared with the read it replaces, on the
same rows. Runs against the ephemeral pytest-postgresql cluster; skips when it
has no pgvector build (the half-precision cases also skip before pgvector 0.7).
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
import uuid

import pytest

from docsgpt.core.settings import settings
from docsgpt.retriever.excerpts import _location, _span, excerpts_for_source
from docsgpt.retriever.hybrid_rag import Hydration
from docsgpt.retriever.lexical_rank import rank_source
from docsgpt.storage.db.bootstrap import ensure_vector_schema
from docsgpt.vectorstore import pgconn
from docsgpt.vectorstore import pgvector as pgvector_module
from docsgpt.vectorstore.document_class import LeanDocument
from docsgpt.vectorstore.pgvector import (
    PGVectorStore,
    document_key_sql,
    layout_exprs,
    lexical_pending_sources,
    side_rows_pending,
)
from docsgpt.vectorstore.source_index import reconcile_source_indexes, source_index_name
from tests.vectorstore.test_pgvector_live_schema import (  # noqa: F401 - fixtures
    STUB_DIM,
    _close_pools,
    live_dsn,
    stub_embeddings,
)

pytestmark = [pytest.mark.integration, pytest.mark.fresh_db, pytest.mark.usefixtures("requires_pgvector")]


class _Redis:
    """The Redis calls the lexical caches make, in memory."""

    def __init__(self):
        self.data = {}
        self.ttl = {}

    def mget(self, keys):
        return [self.data.get(key) for key in keys]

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


@pytest.fixture(autouse=True)
def redis(monkeypatch):
    client = _Redis()
    monkeypatch.setattr(pgvector_module, "_redis", lambda: client)
    return client


class _SeededEmbeddings:
    """Vectors drawn from each text's hash: the same text, the same vector (exact ties), else spread out."""

    dimension = STUB_DIM

    @staticmethod
    def _vector(text):
        rng = random.Random(int(hashlib.md5(text.encode()).hexdigest(), 16))
        return [rng.uniform(-1, 1) for _ in range(STUB_DIM)]

    def embed_documents(self, texts):
        return [self._vector(text) for text in texts]

    def embed_query(self, query):
        return self._vector(f"query {query}")


@pytest.fixture
def store(live_dsn, stub_embeddings):  # noqa: F811
    ensure_vector_schema()
    made = []

    def build(source_id=None):
        instance = PGVectorStore(source_id=source_id or str(uuid.uuid4()), connection_string=live_dsn)
        instance._embedding = _SeededEmbeddings()
        made.append(instance)
        return instance

    yield build
    for instance in made:
        instance.close()


def _rows(conn, sql, params=()):
    conn.rollback()
    with conn.cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchall()


def _run(conn, sql, params=()):
    conn.rollback()
    with conn.cursor() as cursor:
        cursor.execute(sql, params)
    conn.commit()


def _has_halfvec(conn) -> bool:
    return _rows(conn, "SELECT to_regclass('documents_dense') IS NOT NULL")[0][0]


def _side_tables_there(conn) -> str:
    """The side tables the schema has, for a grant: the half-precision one only from pgvector 0.7."""
    return "documents_layout, documents_dense" if _has_halfvec(conn) else "documents_layout"


def _needs_halfvec(conn) -> None:
    if not _has_halfvec(conn):
        pytest.skip("no halfvec before pgvector 0.7")


def _out_of_sync(conn, source_id):
    """Index rows whose layout or half-precision row does not match the chunk, and side rows of no index row."""
    ordinal, char_start, char_end = layout_exprs("d.metadata")
    dense = _has_halfvec(conn)
    dense_join = "LEFT JOIN documents_dense x ON x.id = l.id" if dense else ""
    dense_check = (
        "OR x.id IS NULL OR x.source_id <> l.source_id OR x.doc_hash <> md5(l.doc_key)::uuid "
        "OR x.embedding IS DISTINCT FROM documents_dense_copy(d.embedding)" if dense else ""
    )
    wrong = _rows(conn, f"""
        SELECT l.id FROM documents_lexical l JOIN documents d ON d.id = l.id
        LEFT JOIN documents_layout y ON y.id = l.id {dense_join}
        WHERE l.source_id = %s AND (
          y.id IS NULL OR y.source_id <> l.source_id OR y.doc_hash <> md5(l.doc_key)::uuid
          OR y.length <> l.length OR y.version <> l.version
          OR y.ordinal IS DISTINCT FROM {ordinal} OR y.char_start IS DISTINCT FROM {char_start}
          OR y.char_end IS DISTINCT FROM {char_end} {dense_check})""", (source_id,))
    unindexed = _rows(conn, "SELECT count(*) FROM documents d LEFT JOIN documents_lexical l ON l.id = d.id "
                            "WHERE d.source_id = %s AND l.id IS NULL", (source_id,))[0][0]
    orphans = _rows(conn, "SELECT count(*) FROM documents_layout y LEFT JOIN documents_lexical l ON l.id = y.id "
                          "WHERE l.id IS NULL")[0][0]
    return [row[0] for row in wrong], unindexed, orphans


def _assert_in_sync(conn, source_id):
    assert _out_of_sync(conn, source_id) == ([], 0, 0)


def _corpus(documents=6, per=30, ties=True):
    """Chunks of several documents with ordinals (some fractional, some missing) and character ranges."""
    texts, metas = [], []
    for n in range(documents):
        doc = f"doc-{n}"
        offset = 0
        for part in range(per):
            text = f"Report {n} clause {part} impact energy {part % 7} joules result pass IK{n}0"
            if ties and part % 9 == 4:
                text = f"Duplicate passage {n}"  # an exact tie in the vector ranking
            meta = {"doc_id": doc, "title": f"Report_{n}_IK{n}0", "char_start": offset, "char_end": offset + len(text)}
            if part % 11 != 3:
                meta["ordinal"] = part if part % 13 else part + 0.5
            texts.append(text)
            metas.append(meta)
            offset += len(text)
    return texts, metas


def _filled(store, documents=6, per=30, ties=True):
    s = store()
    texts, metas = _corpus(documents, per, ties)
    s.add_texts(texts, metas)
    return s


class TestSchema:
    def test_the_side_tables_and_their_indexes_exist(self, store, postgresql):
        store()
        ensure_vector_schema()  # a second boot changes nothing
        rows = dict(_rows(postgresql, """
            SELECT c.relname, i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
            WHERE c.relname IN ('documents_layout_order_idx', 'documents_dense_doc_idx')"""))
        assert rows.get("documents_layout_order_idx") is True
        if _has_halfvec(postgresql):
            assert rows.get("documents_dense_doc_idx") is True
            storage = _rows(postgresql, "SELECT attstorage FROM pg_attribute WHERE "
                                        "attrelid = 'documents_dense'::regclass AND attname = 'embedding'")[0][0]
            assert storage == "m", "kept in the row"

    def test_a_downgrade_ignores_them(self, store, postgresql):
        """The previous version writes only the index row; the side rows read as missing, and the sweep writes them."""
        s = _filled(store, 1, 3)
        _run(postgresql, "DELETE FROM documents_layout")
        status = PGVectorStore(source_id=s._source_id, connection_string=s._connection_string).lexical_status()
        assert status.ready and status.layout_missing == 3


class TestWritersKeepTheSideRows:
    def test_every_writer(self, store, postgresql):
        s = _filled(store, 2, 6)
        source = s._source_id
        _assert_in_sync(postgresql, source)

        chunk_id = s.add_chunk("A chunk added by hand", {"doc_id": "doc-0", "ordinal": 99, "char_start": 5})
        _assert_in_sync(postgresql, source)

        s.update_chunk(chunk_id, "Edited text, a new vector", {"doc_id": "doc-1", "ordinal": 7, "char_end": 12})
        _assert_in_sync(postgresql, source)

        ids = [str(row[0]) for row in _rows(postgresql, "SELECT id FROM documents WHERE source_id = %s ORDER BY id "
                                                        "LIMIT 3", (source,))]
        s.update_chunks_metadata({
            ids[0]: {"doc_id": "renamed", "ordinal": 3.5, "char_start": "12"},
            ids[1]: {"doc_id": "doc-0", "ordinal": True, "char_start": 10_000_000_000, "char_end": -1},
        })
        _assert_in_sync(postgresql, source)
        assert _rows(postgresql, "SELECT doc_hash FROM documents_layout WHERE id = %s", (int(ids[0]),))[0][0] == \
            uuid.UUID(hashlib.md5(b"renamed").hexdigest())

        _run(postgresql, "UPDATE documents SET metadata = metadata || '{\"parent_text\": \"P\"}' WHERE id = %s",
             (int(ids[2]),))
        s.clear_parent_text([ids[2]])
        _assert_in_sync(postgresql, source)

        assert s.delete_chunk(chunk_id)
        s.delete_chunks([ids[0]])
        _assert_in_sync(postgresql, source)

        staging = store(f"{source}-staging")
        texts, metas = _corpus(1, 4)
        staging.add_texts(texts, metas)
        s.promote_staged(staging._source_id, expected=4)
        _assert_in_sync(postgresql, source)
        assert _rows(postgresql, "SELECT count(*), count(DISTINCT source_id) FROM documents_layout")[0] == (4, 1)

        s.purge_index(batch_size=2)
        assert _rows(postgresql, "SELECT count(*) FROM documents_layout")[0][0] == 0
        if _has_halfvec(postgresql):
            assert _rows(postgresql, "SELECT count(*) FROM documents_dense")[0][0] == 0

    def test_a_re_embed_copies_the_new_vectors(self, store, postgresql):
        """The re-embed script rewrites vectors without touching the index rows; the copies follow."""
        from docsgpt.scripts.reembed import reembed_pgvector

        s = _filled(store, 1, 5)
        before = _rows(postgresql, "SELECT embedding::text FROM documents ORDER BY id")
        assert reembed_pgvector(s._source_id, batch_size=2, dry_run=False) == (5, 5)
        assert _rows(postgresql, "SELECT embedding::text FROM documents ORDER BY id") != before
        _assert_in_sync(postgresql, s._source_id)

    def test_a_writer_that_knows_nothing_of_them_keeps_them_too(self, store, postgresql):
        """An older version of the app, the re-embed script or raw SQL: the triggers write the side rows."""
        s = store()
        source = s._source_id
        _run(postgresql, "INSERT INTO documents (text, embedding, metadata, source_id) VALUES "
                         "('raw', %s::vector, '{\"doc_id\": \"d\", \"ordinal\": 2}'::jsonb, %s)",
             ("[" + ",".join(["0.5"] * STUB_DIM) + "]", source))
        chunk = _rows(postgresql, "SELECT max(id) FROM documents")[0][0]
        _run(postgresql, "INSERT INTO documents_lexical (id, source_id, doc_key, terms, length, version) "
                         "VALUES (%s, %s, 'd', 'raw'::tsvector, 1, 1)", (chunk, source))
        _assert_in_sync(postgresql, source)
        _run(postgresql, "UPDATE documents SET embedding = %s::vector, metadata = metadata || "
                         "'{\"ordinal\": 9, \"char_start\": 4}'::jsonb WHERE id = %s",
             ("[" + ",".join(["-0.25"] * STUB_DIM) + "]", chunk))
        _assert_in_sync(postgresql, source)
        assert _rows(postgresql, "SELECT ordinal, char_start FROM documents_layout WHERE id = %s", (chunk,))[0] == \
            (9, 4)

    def test_a_vector_out_of_half_precisions_range_gets_no_copy_and_fails_nothing(self, store, postgresql):
        if not _has_halfvec(postgresql):
            pytest.skip("pgvector before 0.7 has no halfvec")

        class _Extremes(_SeededEmbeddings):
            def embed_documents(self, texts):
                return [[1e5] * STUB_DIM if "huge" in t else [1e-9] * STUB_DIM if "tiny" in t else self._vector(t)
                        for t in texts]

        s = store()
        s._embedding = _Extremes()
        texts, metas = _corpus(1, 6, ties=False)
        s.add_texts(texts + ["huge vector", "tiny vector"], metas + [{"doc_id": "doc-0"}] * 2)
        _assert_in_sync(postgresql, s._source_id)
        copies = _rows(postgresql, "SELECT d.text, x.embedding IS NULL FROM documents_dense x JOIN documents d "
                                   "ON d.id = x.id WHERE d.text LIKE '%%vector' ORDER BY d.text")
        assert copies == [("huge vector", True), ("tiny vector", True)]
        assert s.lexical_status().ready and s.dense_ready()
        for query in ([1.0] + [0.0] * (STUB_DIM - 1), [-1.0] * STUB_DIM):
            half = s.lexical_dense(query, 8, ["doc-0"], lean=True)
            assert [(h.doc_id, score) for h, score in half] == _reference(postgresql, s, query, 8, ["doc-0"])

    def test_the_side_table_lookup_never_breaks_a_write_transaction(self, store, postgresql, monkeypatch):
        """Probed inside a transaction, a failing lookup leaves the transaction as it was."""
        s = _filled(store, 1, 2)
        conn = s._get_connection()
        with conn.cursor() as cursor:
            cursor.execute("INSERT INTO documents (text, embedding, metadata, source_id) VALUES "
                           "('in a transaction', NULL, '{}'::jsonb, %s)", (s._source_id,))
        assert conn.info.transaction_status.name == "INTRANS"
        monkeypatch.setattr(pgvector_module, "layout_index_name", lambda table: "not.a.valid.name")
        assert s._side_tables() == (False, False)
        assert conn.info.transaction_status.name == "INTRANS", "not aborted"
        conn.commit()
        assert _rows(postgresql, "SELECT count(*) FROM documents WHERE text = 'in a transaction'")[0][0] == 1

    def test_the_sweep_writes_them_for_chunks_it_indexes(self, store, postgresql):
        s = _filled(store, 1, 5)
        _run(postgresql, "DELETE FROM documents_lexical")
        written, _ = s.index_lexical_batch()
        assert written == 5
        _assert_in_sync(postgresql, s._source_id)


class TestStatusAndBackfill:
    def test_missing_side_rows_are_counted_then_written_in_document_order(self, store, postgresql):
        s = _filled(store, 4, 25)
        source = s._source_id
        dense = _has_halfvec(postgresql)
        _run(postgresql, "DELETE FROM documents_layout WHERE source_id = %s", (source,))
        if dense:
            _run(postgresql, "DELETE FROM documents_dense WHERE source_id = %s", (source,))
        fresh = PGVectorStore(source_id=source, connection_string=s._connection_string)
        status = fresh.lexical_status()
        assert status.ready and status.layout_missing == 100
        assert status.dense_missing == (100 if dense else -1)
        assert not fresh.layout_ready() and not fresh.dense_ready()
        assert side_rows_pending(connection_string=s._connection_string)[source] == (100, 100 if dense else 0)

        done = fresh.backfill_side_rows(limit=1000, batch_size=7)
        assert done == {"layout": 100, "dense": 100 if dense else 0}
        _assert_in_sync(postgresql, source)
        assert fresh.backfill_side_rows() == {"layout": 0, "dense": 0}
        assert source not in side_rows_pending(connection_string=s._connection_string)
        again = PGVectorStore(source_id=source, connection_string=s._connection_string)
        assert again.lexical_status().layout_missing == 0 and again.layout_ready()
        if dense:
            # Written by document and position, so a document's rows sit together.
            physical = [row[0] for row in _rows(postgresql, "SELECT id FROM documents_dense ORDER BY ctid")]
            logical = [row[0] for row in _rows(postgresql, "SELECT y.id FROM documents_layout y ORDER BY y.doc_hash, "
                                                           "y.ordinal NULLS LAST, y.id")]
            assert physical == logical

    def test_a_rewritten_index_row_writes_its_missing_side_rows(self, store, postgresql):
        """A row the backfill has not reached yet gets its side rows the next time anything writes its index row."""
        s = _filled(store, 1, 3)
        _run(postgresql, "DELETE FROM documents_layout WHERE id = (SELECT min(id) FROM documents_layout)")
        _run(postgresql, "UPDATE documents_lexical SET length = length")
        _assert_in_sync(postgresql, s._source_id)


class TestOnceOverChores:
    def test_the_database_names_itself_the_same_by_any_path(self, store, postgresql, live_dsn):  # noqa: F811
        s = store()
        stored = _rows(postgresql, "SELECT value FROM docsgpt_vector_meta WHERE key = 'database_id'")[0][0]
        ensure_vector_schema()  # a second boot keeps it
        assert _rows(postgresql, "SELECT value FROM docsgpt_vector_meta WHERE key = 'database_id'")[0][0] == stored
        other = live_dsn.replace("postgresql://", "postgresql://") + "?application_name=another-path"
        reader = PGVectorStore(source_id=s._source_id, connection_string=other)
        assert s._ready_key() == reader._ready_key() == (
            f"docsgpt:lexical:ready:{stored[:12]}:documents:{s._source_id}:v1"
        )
        reader.close()

    def test_the_side_indexes_are_rebuilt_once_the_backfill_is_over(self, store, postgresql, live_dsn):  # noqa
        from docsgpt.vectorstore.lexical_backfill import backfill_side_tables

        s = _filled(store, 3, 20)
        _run(postgresql, "DELETE FROM documents_layout")
        before = _rows(postgresql, "SELECT relfilenode FROM pg_class WHERE relname = 'documents_layout_order_idx'")
        first = backfill_side_tables()
        assert first["sources"] and "compacted" not in first, "not while rows were written this tick"
        second = backfill_side_tables()
        assert second["compacted"] == "rebuilt"
        after = _rows(postgresql, "SELECT relfilenode, i.indisvalid FROM pg_class c JOIN pg_index i "
                                  "ON i.indexrelid = c.oid WHERE c.relname = 'documents_layout_order_idx'")
        assert after[0][0] != before[0][0] and after[0][1] is True
        assert "compacted" not in backfill_side_tables(), "once"
        _assert_in_sync(postgresql, s._source_id)


class TestReadyMarker:
    def test_the_marked_status_counts_what_the_full_status_counts(self, store, postgresql, redis):
        s = _filled(store, 2, 10)
        full = PGVectorStore(source_id=s._source_id, connection_string=s._connection_string).lexical_status()
        assert full.ready and redis.data[s._ready_key()].split(b":")[:2] in ([b"0", b"dense"], [b"0", b"layout"])
        s.add_texts(["one more chunk"], [{"doc_id": "doc-0", "ordinal": 50}])
        s.delete_chunk(str(_rows(postgresql, "SELECT min(id) FROM documents WHERE source_id = %s",
                                 (s._source_id,))[0][0]))
        marked = PGVectorStore(source_id=s._source_id, connection_string=s._connection_string)
        status = marked.lexical_status()
        assert marked.__dict__.get("_last_status") is status
        redis.delete(s._ready_key())
        redis.incr(s._generation_key())
        counted = PGVectorStore(source_id=s._source_id, connection_string=s._connection_string).lexical_status()
        assert (status.chunks, status.indexed, round(status.avg_length, 9), status.layout_missing) == (
            counted.chunks, counted.indexed, round(counted.avg_length, 9), counted.layout_missing,
        )

    def test_a_chunk_written_by_an_older_version_unmarks_the_source_at_the_next_sweep(self, store, postgresql, redis):
        s = _filled(store, 1, 3)
        s.lexical_status()
        assert s._ready_key() in redis.data
        _run(postgresql, "INSERT INTO documents (text, embedding, metadata, source_id) VALUES "
                         "('old writer', NULL, '{}'::jsonb, %s)", (s._source_id,))
        assert s._source_id in lexical_pending_sources(connection_string=s._connection_string)
        assert redis.data[s._epoch_key()] == b"1", "the marker's epoch has passed"
        # No write moved the generation: the cached status itself must not outlive the epoch.
        assert not PGVectorStore(source_id=s._source_id, connection_string=s._connection_string).lexical_status().ready

    def test_an_older_writers_unindexed_chunk_is_counted_before_any_sweep(self, store, postgresql, redis):
        """During a rolling deploy: its index write failed, its chunk committed, its generation moved; no epoch."""
        s = _filled(store, 1, 3)
        assert s.lexical_status().ready and s._ready_key() in redis.data
        _run(postgresql, "INSERT INTO documents (text, embedding, metadata, source_id) VALUES "
                         "('older writer', NULL, '{\"doc_id\": \"doc-0\"}'::jsonb, %s)", (s._source_id,))
        redis.incr(s._generation_key())
        reader = PGVectorStore(source_id=s._source_id, connection_string=s._connection_string)
        status = reader.lexical_status()
        assert (status.chunks, status.indexed, status.ready) == (4, 3, False)

    def test_writes_of_this_version_keep_the_source_marked(self, store, postgresql, redis):
        s = _filled(store, 1, 3)
        assert s.lexical_status().ready
        before = s._generation()
        s.add_texts(["one more"], [{"doc_id": "doc-0", "ordinal": 9}])
        assert s._generation() == str(int(before) + 1)
        assert redis.data[s._ready_key()].endswith(f":{s._generation()}".encode()), "carried to the write's"
        reader = PGVectorStore(source_id=s._source_id, connection_string=s._connection_string)
        status = reader.lexical_status()
        assert (status.chunks, status.indexed, status.layout_missing) == (4, 4, 0)

    def test_a_cached_status_is_not_read_over_side_tables_made_again(self, store, postgresql, redis):
        """No write after the restart, so the source's own generation stands: the side tables' must part them."""
        s = _filled(store, 2, 6)
        if not _has_halfvec(postgresql):
            pytest.skip("no halfvec before pgvector 0.7")
        vector, keys = s._embedding.embed_query("impact energy"), ["doc-0", "doc-1"]
        expected = [(doc.doc_id, round(score, 6)) for doc, score in s.lexical_dense(vector, 5, keys, lean=False)]
        assert s.lexical_status().ready and s.dense_ready()
        assert any(key.startswith("docsgpt:lexical:status:") for key in redis.data), "its status is cached"
        # The documented change of vector width, then a restart.
        _run(postgresql, "DROP TRIGGER documents_side_rows ON documents")
        _run(postgresql, "DROP TABLE documents_dense")
        ensure_vector_schema()
        pgvector_module._SIDE_TABLES.clear()
        fresh = PGVectorStore(source_id=s._source_id, connection_string=s._connection_string)
        fresh._embedding = s._embedding
        assert not fresh.dense_ready()
        found = [(doc.doc_id, round(score, 6)) for doc, score in fresh.lexical_dense(vector, 5, keys, lean=True)]
        assert found == expected

    @pytest.mark.parametrize("table", ["documents_dense", "documents_layout"])
    def test_a_side_table_made_again_voids_the_marker_and_the_sweeps_skip(self, store, postgresql, redis, table):
        """The documented change of vector width: drop the trigger and the table, boot makes them again, empty."""
        s = _filled(store, 2, 6)
        if not _has_halfvec(postgresql):
            pytest.skip("no halfvec before pgvector 0.7")
        vector, keys = s._embedding.embed_query("impact energy"), ["doc-0", "doc-1"]
        expected = [doc.doc_id for doc, _ in s.lexical_dense(vector, 5, keys, lean=False)]
        assert s.lexical_status().ready and s._ready_key() in redis.data
        assert side_rows_pending(connection_string=s._connection_string) == {}, "a day of no looking"
        if table == "documents_dense":
            _run(postgresql, "DROP TRIGGER documents_side_rows ON documents")
        _run(postgresql, f"DROP TABLE {table}")
        ensure_vector_schema()
        pgvector_module._SIDE_TABLES.clear()  # a process started after
        fresh = PGVectorStore(source_id=s._source_id, connection_string=s._connection_string)
        fresh._embedding = s._embedding
        # A chunk written since: the made-again table holds its row alone.
        fresh.add_texts(["written after the table was made again"], [{"doc_id": "doc-9", "ordinal": 1}])
        status = fresh.lexical_status()
        missing = status.dense_missing if table == "documents_dense" else status.layout_missing
        assert missing == 12, "counted again, not trusted from the marker"
        assert not (fresh.dense_ready() if table == "documents_dense" else fresh.layout_ready())
        assert [doc.doc_id for doc, _ in fresh.lexical_dense(vector, 5, keys, lean=True)] == expected
        # The sweep looks again rather than trust its "nothing missing" of before, and fills the table.
        # The layout rows too, after the dense table's trigger was gone: writes meanwhile left them stale.
        assert side_rows_pending(connection_string=s._connection_string)[s._source_id] == (
            (12, 12) if table == "documents_dense" else (12, 0)
        )
        fresh.backfill_side_rows()
        fresh.__dict__.pop("_last_status", None)
        assert fresh.dense_ready() and fresh.layout_ready()
        assert [doc.doc_id for doc, _ in fresh.lexical_dense(vector, 5, keys, lean=True)] == expected
        _assert_in_sync(postgresql, s._source_id)


class TestReadsMatch:
    def _plain_chunks_of_documents(self, conn, source_id, keys, limit=5000):
        """The read before the side tables, as it was."""
        key = document_key_sql("metadata")
        md5s = sorted({hashlib.md5(k.encode()).hexdigest() for k in keys})
        rows = _rows(conn, f"SELECT id, text, metadata FROM documents WHERE source_id = %s AND md5({key}) = ANY(%s) "
                           f"AND {key} = ANY(%s) ORDER BY CASE WHEN jsonb_typeof(metadata->'ordinal') = 'number' "
                           "THEN (metadata->>'ordinal')::numeric END NULLS LAST, id LIMIT %s",
                     (source_id, md5s, sorted(keys), limit))
        return [{"doc_id": str(i), "text": t, "metadata": m} for i, t, m in rows]

    @pytest.mark.parametrize("limit", [5000, 37])
    def test_every_document_read_returns_the_same_rows(self, store, postgresql, limit):
        s = _filled(store, 6, 30)
        keys = ["doc-3", "doc-1", "doc-5", "missing"]
        assert s.lexical_status().ready and s.layout_ready()
        through_layout = s.chunks_of_documents(keys, limit=limit)
        plain = self._plain_chunks_of_documents(postgresql, s._source_id, keys, limit)
        s._last_status = pgvector_module.LexicalStatus(1, 1, 1.0)  # not layout-ready: by metadata, read once
        by_metadata = s.chunks_of_documents(keys, limit=limit)
        assert through_layout == plain == by_metadata
        assert len(plain) == min(limit, 90)

        s._last_status = None
        s.__dict__.pop("_last_status")
        keep = ["doc-5", "doc-1"]
        lean = s.excerpt_chunks(keys, keep, limit=limit)
        full = [row for row in plain if row["metadata"]["doc_id"] in keep]
        assert [(row["doc_id"], row["text"]) for row in lean] == [(row["doc_id"], row["text"]) for row in full]
        # Position only, typed as the stored JSON: the excerpt code orders and joins them the same.
        for lean_row, full_row in zip(lean, full):
            assert lean_row["_lean"] and lean_row["metadata"]["doc_id"] == full_row["metadata"]["doc_id"]
            assert _location(lean_row) == _location(full_row) and _span(lean_row) == _span(full_row)
        firsts = s.document_first_chunks(keys, limit=limit)
        s._last_status = pgvector_module.LexicalStatus(1, 1, 1.0)
        assert firsts == s.document_first_chunks(keys, limit=limit)
        assert s.excerpt_chunks(keys, keep, limit=limit) == [
            {**row, "metadata": {k: v for k, v in row["metadata"].items() if k != "parent_text"}} for row in full
        ]


def _reference(conn, s, query, k, keys):
    """``lexical_dense`` as origin/main ran it (no tie-break): ``(row id, cosine similarity)``, nearest first."""
    md5s = sorted(hashlib.md5(key.encode()).hexdigest() for key in keys)
    vector = "[" + ",".join(repr(float(x)) for x in query) + "]"
    rows = _rows(conn, "SELECT d.id, d.text, d.metadata, (d.embedding <=> %s::vector) AS distance "
                       "FROM documents_lexical l JOIN documents d ON d.id = l.id "
                       "WHERE l.source_id = %s AND md5(l.doc_key) = ANY(%s) "
                       "ORDER BY d.embedding <=> %s::vector LIMIT %s;",
                 (vector, s._source_id, md5s, vector, k))
    return [(str(row[0]), 0.0 if row[3] is None else 1.0 - float(row[3])) for row in rows]


class TestHalfPrecisionRead:
    def test_without_ties_it_is_origins_exact_read(self, store, postgresql):
        s = _filled(store, 6, 30, ties=False)
        if not _has_halfvec(postgresql):
            pytest.skip("pgvector before 0.7 has no halfvec")
        assert s.lexical_status().ready and s.dense_ready()
        keys = ["doc-0", "doc-2", "doc-4", "doc-5"]
        rng = random.Random(11)
        for k in (1, 7, 80, 500):
            for _ in range(5):
                query = [rng.uniform(-1, 1) for _ in range(STUB_DIM)]
                half = s.lexical_dense(query, k, keys, lean=True)
                assert [(hit.doc_id, score) for hit, score in half] == _reference(postgresql, s, query, k, keys)


    def test_with_ties_and_a_chunk_without_a_vector_it_is_the_tie_broken_exact_read(
        self, store, postgresql, monkeypatch,
    ):
        s = _filled(store, 6, 30)
        if not _has_halfvec(postgresql):
            pytest.skip("pgvector before 0.7 has no halfvec")
        # A chunk without a vector sorts last, as in the plain read.
        _run(postgresql, "INSERT INTO documents (text, embedding, metadata, source_id) VALUES "
                         "('no vector', NULL, '{\"doc_id\": \"doc-2\"}'::jsonb, %s)", (s._source_id,))
        conn = s._get_connection()
        with conn.cursor() as cursor:
            s._reindex_lexical(cursor, [_rows(postgresql, "SELECT max(id) FROM documents")[0][0]])
        conn.commit()
        s._bump_generation()
        assert s.lexical_status().ready and s.dense_ready()
        used = []
        original = PGVectorStore._lexical_dense_half
        monkeypatch.setattr(PGVectorStore, "_lexical_dense_half",
                            lambda self, *a: used.append(1) or original(self, *a))
        keys = ["doc-0", "doc-2", "doc-4", "doc-5"]
        rng = random.Random(7)
        for k in (1, 5, 80, 500):
            for _ in range(4):
                query = [rng.uniform(-1, 1) for _ in range(STUB_DIM)]
                half = s.lexical_dense(query, k, keys, lean=True)
                monkeypatch.setattr(settings, "PGVECTOR_DENSE_SIDE_TABLE", False)
                full = s.lexical_dense(query, k, keys, lean=True)
                plain = s.lexical_dense(query, k, keys)
                monkeypatch.setattr(settings, "PGVECTOR_DENSE_SIDE_TABLE", True)
                as_rows = [(hit.doc_id, score, hit.metadata) for hit, score in half]
                assert as_rows == [(hit.doc_id, score, hit.metadata) for hit, score in full]
                assert [(hit.doc_id, score) for hit, score in half] == [(hit.doc_id, score) for hit, score in plain]
        assert used and len(half) == 4 * 30 + 1 and half[-1][1] == 0.0


class TestAutocommitReads:
    def test_a_failed_read_leaves_the_connection_ready_for_a_transaction(self, store):
        s = _filled(store, 1, 2)
        conn = s._get_connection()
        assert s._run_statement("SELECT 1;", (), fetch=True) == [(1,)]
        assert conn.autocommit is False and conn.info.transaction_status.name == "IDLE"
        with pytest.raises(Exception, match="no_such_table"):
            s._run_statement("SELECT * FROM no_such_table;", (), fetch=True)
        assert conn.autocommit is False and conn.info.transaction_status.name == "IDLE"
        # The next write is an ordinary transaction, and commits.
        assert s.add_texts(["after the failed read"], [{"doc_id": "doc-0"}])
        conn.execute("SELECT 1")
        assert conn.info.transaction_status.name == "INTRANS"
        conn.rollback()


class TestHelpers:
    def test_a_sibling_reads_on_a_helper_connection_and_hands_it_back(self, store, monkeypatch):
        s = _filled(store, 1, 3)
        monkeypatch.setattr(settings, "PGVECTOR_HELPER_POOL_MAX_SIZE", 2)
        # Opened full in a process that serves searches; a checkout never waits, so let it connect first.
        pool = pgconn.helper_pool_for(s._connection_string)
        pool.wait(timeout=10)
        assert pool.get_stats()["pool_size"] == 2
        sibling = s.try_sibling()
        assert sibling is not None and sibling._get_connection() is not s._get_connection()
        assert sibling.lexical_status().ready
        assert pool.get_stats()["pool_size"] >= 1
        held = s.try_sibling()
        assert s.try_sibling() is None, "two of two taken: none free, and no wait"
        held.close()
        sibling.close()
        assert pool.get_stats().get("pool_available", 0) >= 1

    def test_the_lean_ranking_read_in_full_is_the_plain_ranking(self, store):
        s = _filled(store, 6, 30)
        question = "impact energy result IK30"
        plain, plain_report = rank_source(s, question)
        lean, report = rank_source(s, question, lean=True, prefetch_excerpts=True)
        assert all(isinstance(doc, LeanDocument) for doc, _ in lean)
        Hydration(s, lean, len(lean), scored=True).read(0)
        assert [(doc.doc_id, score, str(doc), doc.metadata) for doc, score in lean] == [
            (doc.doc_id, score, str(doc), doc.metadata) for doc, score in plain
        ]
        assert report.ranked_documents == plain_report.ranked_documents
        narrow = excerpts_for_source(s, report, question)
        wide = excerpts_for_source(_FullRead(s), plain_report, question)
        assert [(e.text, e.document, e.score) for e in narrow] == [(e.text, e.document, e.score) for e in wide]


class _FullRead:
    """A store that reads every candidate's chunks (no narrow excerpt reads)."""

    def __init__(self, store):
        self._store = store

    def chunks_of_documents(self, doc_keys, limit=5000):
        return self._store.chunks_of_documents(doc_keys, limit)


class TestSourceIndexes:
    @pytest.fixture(autouse=True)
    def _search_settings(self, postgresql):
        """The settings production runs with; pgvector's defaults keep the sweep from building (tested below)."""
        _run(postgresql, "DO $$ BEGIN EXECUTE format('ALTER DATABASE %%I SET hnsw.ef_search = 200', "
                         "current_database()); END $$;", ())

    def test_nothing_is_built_with_pgvectors_default_search_settings(self, store, postgresql, live_dsn):  # noqa
        _run(postgresql, "DO $$ BEGIN EXECUTE format('ALTER DATABASE %%I RESET hnsw.ef_search', "
                         "current_database()); END $$;", ())
        _filled(store, 1, 12)
        report = reconcile_source_indexes(min_rows=10, connection_string=live_dsn)
        assert report["built"] == [] and "hnsw.iterative_scan is off" in report["skipped"][0]

    def test_a_source_past_the_threshold_gets_its_own_index(self, store, postgresql, live_dsn):  # noqa: F811
        big, small = _filled(store, 1, 12), _filled(store, 1, 4)
        report = reconcile_source_indexes(min_rows=10, connection_string=live_dsn)
        name = source_index_name(big._source_id)
        assert report["built"] == [name]
        predicate, valid = _rows(postgresql, "SELECT pg_get_expr(i.indpred, i.indrelid), i.indisvalid FROM pg_index i "
                                             "WHERE i.indexrelid = to_regclass(%s)", (name,))[0]
        assert valid and big._source_id in predicate
        assert reconcile_source_indexes(min_rows=10, connection_string=live_dsn)["built"] == []

        # A hand-made index on another source is recognised by its predicate, whatever its name.
        _run(postgresql, "CREATE INDEX hand_made ON documents USING hnsw (embedding vector_cosine_ops) "
                         f"WHERE source_id = '{small._source_id}'")
        report = reconcile_source_indexes(min_rows=3, connection_string=live_dsn)
        assert report["built"] == [] and report["dropped"] == []

        # Shrunk below half the threshold: dropped.
        _run(postgresql, "DELETE FROM documents WHERE source_id = %s AND id IN (SELECT id FROM documents "
                         "WHERE source_id = %s LIMIT 8)", (big._source_id, big._source_id))
        report = reconcile_source_indexes(min_rows=10, connection_string=live_dsn)
        assert name in report["dropped"]
        assert _rows(postgresql, "SELECT to_regclass(%s)", (name,))[0][0] is None

    def test_an_index_over_every_source_stops_it(self, store, postgresql, live_dsn):  # noqa: F811
        _filled(store, 1, 12)
        _run(postgresql, "CREATE INDEX every_source ON documents USING hnsw (embedding vector_cosine_ops)")
        report = reconcile_source_indexes(min_rows=10, connection_string=live_dsn)
        assert report["built"] == [] and report["skipped"] == ["the table has an index over every source"]

    def test_a_source_without_vectors_gets_no_index(self, store, postgresql, live_dsn):  # noqa: F811
        s = _filled(store, 1, 12)
        _run(postgresql, "UPDATE documents SET embedding = NULL WHERE source_id = %s", (s._source_id,))
        report = reconcile_source_indexes(min_rows=10, connection_string=live_dsn)
        assert report["built"] == []

    def test_an_id_that_cant_be_a_literal_is_skipped(self, store, live_dsn):  # noqa: F811
        texts, metas = _corpus(1, 12)
        store("it's-a-source").add_texts(texts, metas)
        report = reconcile_source_indexes(min_rows=10, connection_string=live_dsn)
        assert report["built"] == [] and "can't be written into a predicate" in report["skipped"][0]

    def test_the_search_can_use_it(self, store, postgresql, live_dsn):  # noqa: F811
        """Its plan, unprepared, matches the partial index (a tiny table needs the seq scan priced out)."""
        s = _filled(store, 1, 30)
        reconcile_source_indexes(min_rows=10, connection_string=live_dsn)
        vector = "[" + ",".join(["0.1"] * STUB_DIM) + "]"
        postgresql.rollback()
        with postgresql.cursor() as cursor:
            cursor.execute("SET LOCAL enable_seqscan = off")
            cursor.execute("EXPLAIN " + s._nearest_sql(), s._nearest_params(vector, 5), prepare=False)
            plan = cursor.fetchall()
        postgresql.rollback()
        assert source_index_name(s._source_id) in json.dumps(plan)


def _role(postgresql, live_dsn, grants):  # noqa: F811
    """A login role with ``grants`` and its DSN; roles are cluster-wide, so each gets a name of its own."""
    from psycopg.conninfo import make_conninfo

    name = f"docsgpt_{uuid.uuid4().hex[:10]}"
    _run(postgresql, f"CREATE ROLE {name} LOGIN PASSWORD 'pw'")
    for grant in grants:
        _run(postgresql, grant.format(role=name))
    return make_conninfo(live_dsn, user=name, password="pw")


class TestPrivileges:
    WRITER = (
        "GRANT USAGE, CREATE ON SCHEMA public TO {role}",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON documents, documents_lexical TO {role}",
        "GRANT USAGE ON SEQUENCE documents_id_seq TO {role}",
    )

    def test_a_role_that_owns_nothing_writes_chunks_and_the_triggers_keep_the_side_rows(
        self, store, postgresql, live_dsn,  # noqa: F811
    ):
        owner = _filled(store, 1, 3)
        dsn = _role(postgresql, live_dsn, self.WRITER)
        writer = PGVectorStore(source_id=owner._source_id, connection_string=dsn)
        writer._embedding = _SeededEmbeddings()
        try:
            (chunk,) = writer.add_texts(["Written by a role that owns nothing"], [{"doc_id": "doc-0", "ordinal": 7}])
            writer.update_chunk(chunk, "Edited by it", {"doc_id": "doc-0", "ordinal": 8})
            writer.update_chunks_metadata({chunk: {"doc_id": "doc-1", "ordinal": 9, "parent_text": "P"}})
            writer.clear_parent_text([chunk])
            _assert_in_sync(postgresql, owner._source_id)
            # It may not read the side tables: it reads the old way, and gets the same rows.
            assert writer._side_tables() == (False, False)
            assert writer.chunks_of_documents(["doc-1"]) == owner.chunks_of_documents(["doc-1"])
        finally:
            writer.close()

    def test_a_function_it_may_not_replace_fails_no_write(self, store, postgresql, live_dsn):  # noqa: F811
        owner = _filled(store, 1, 2)
        _needs_halfvec(postgresql)
        # The function in another form than this version makes (the boot that made it and the triggers did so
        # in one transaction, so its names are qualified too): the writer would replace it, and may not.
        _run(postgresql, "CREATE OR REPLACE FUNCTION documents_dense_copy(v vector) RETURNS halfvec LANGUAGE sql "
                         'IMMUTABLE AS $fn$ SELECT v::"public".halfvec $fn$')
        dsn = _role(postgresql, live_dsn, self.WRITER)
        writer = PGVectorStore(source_id=owner._source_id, connection_string=dsn)
        writer._embedding = _SeededEmbeddings()
        try:
            assert writer.add_texts(["still written"], [{"doc_id": "doc-0"}])
            assert _rows(postgresql, "SELECT count(*) FROM documents_lexical WHERE source_id = %s",
                         (owner._source_id,))[0][0] == 3, "indexed too"
        finally:
            writer.close()

    def test_a_read_only_role_reads_and_trusts_no_marker(self, store, postgresql, live_dsn, redis):  # noqa: F811
        owner = _filled(store, 2, 4)
        reader_dsn = _role(postgresql, live_dsn, (
            "GRANT USAGE ON SCHEMA public TO {role}",
            f"GRANT SELECT ON documents, documents_lexical, {_side_tables_there(postgresql)} TO {{role}}",
        ))
        reader = PGVectorStore(source_id=owner._source_id, connection_string=reader_dsn)
        try:
            # It may read the side tables, not the database's identity: layout reads, but no marker.
            assert reader.lexical_status().ready and reader.layout_ready()
            assert not pgvector_module.identity_known(reader_dsn)
            assert not any(key.startswith("docsgpt:lexical:ready:") for key in redis.data)
            assert reader.chunks_of_documents(["doc-1"]) == owner.chunks_of_documents(["doc-1"])
            # The sweep's count, in a transaction, as this role: the identity it may not read aborts nothing.
            assert lexical_pending_sources(connection_string=reader_dsn) == {}
        finally:
            reader.close()


class TestSchemaUpkeep:
    def _conn(self, live_dsn):  # noqa: F811
        import psycopg

        return psycopg.connect(live_dsn)

    def test_the_widths_come_from_the_column_not_the_caller(self, store, postgresql, live_dsn):  # noqa: F811
        store()
        _needs_halfvec(postgresql)
        _run(postgresql, "DROP TABLE documents_dense CASCADE")
        conn = self._conn(live_dsn)
        try:
            PGVectorStore.create_schema(conn, dimension=3)
            conn.commit()
            PGVectorStore.create_schema(conn, dimension=0)  # an unknown width never drops the upkeep
            conn.commit()
        finally:
            conn.close()
        assert _rows(postgresql, "SELECT format_type(atttypid, atttypmod) FROM pg_attribute WHERE "
                                 "attrelid = 'documents_dense'::regclass AND attname = 'embedding'")[0][0] == \
            f"halfvec({STUB_DIM})"
        assert "INSERT INTO \"public\".documents_dense" in _rows(
            postgresql, "SELECT prosrc FROM pg_proc WHERE proname = 'documents_lexical_side_rows'")[0][0]
        pgvector_module._SIDE_TABLES.clear()
        s = _filled(store, 1, 3)
        _assert_in_sync(postgresql, s._source_id)

    def test_a_lock_not_granted_in_time_skips_the_upkeep_and_the_sweep_makes_it(
        self, store, postgresql, live_dsn, monkeypatch,  # noqa: F811
    ):
        import time as time_module

        s = _filled(store, 1, 3)
        _run(postgresql, "DROP TRIGGER documents_lexical_side_rows ON documents_lexical")
        monkeypatch.setattr(pgvector_module, "SIDE_SCHEMA_LOCK_TIMEOUT", "200ms")
        blocker = self._conn(live_dsn)
        blocker.execute("LOCK TABLE documents_lexical IN ROW EXCLUSIVE MODE")  # as an open chunk write holds it
        conn = self._conn(live_dsn)
        # Its own deadline, a little past the asserted one: a boot that stopped bounding its lock waits
        # fails here instead of waiting for the lock this test only lets go in ``finally``.
        conn.execute("SET statement_timeout = '6s'")
        conn.commit()
        try:
            started = time_module.monotonic()
            PGVectorStore.create_schema(conn, dimension=STUB_DIM)
            conn.commit()
            assert time_module.monotonic() - started < 5, "boot did not wait behind the write"
        finally:
            conn.close()
            blocker.rollback()
            blocker.close()
        assert _rows(postgresql, "SELECT count(*) FROM pg_trigger WHERE tgname = 'documents_lexical_side_rows'")[0][0] \
            == 0
        pgvector_module._SIDE_TABLES.clear()
        fresh = PGVectorStore(source_id=s._source_id, connection_string=live_dsn)
        assert fresh._side_tables() == (False, False), "off without its trigger"
        assert pgvector_module.repair_side_schema(connection_string=live_dsn) is True
        pgvector_module._SIDE_TABLES.clear()
        assert fresh._side_tables() == (True, _has_halfvec(postgresql))
        fresh.close()

    def test_a_failed_rebuilds_leftovers_go_and_the_rebuild_runs_once(self, store, postgresql, live_dsn):  # noqa
        import psycopg

        _filled(store, 2, 5)
        # What a failed REINDEX CONCURRENTLY leaves: an invalid index named after it. A concurrent build
        # runs outside a transaction, so on a connection of its own; the rows' one source breaks UNIQUE.
        with psycopg.connect(live_dsn, autocommit=True) as conn:
            with pytest.raises(psycopg.errors.UniqueViolation):
                conn.execute("CREATE UNIQUE INDEX CONCURRENTLY documents_layout_order_idx_ccnew "
                             "ON documents_layout (source_id)")
        assert _rows(postgresql, "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                                 "WHERE c.relname = 'documents_layout_order_idx_ccnew'") == [(False,)]
        assert pgvector_module.compact_side_indexes(connection_string=live_dsn) == "rebuilt"
        names = {row[0] for row in _rows(postgresql, "SELECT relname FROM pg_class WHERE relname ~ '_cc(new|old)'")}
        assert names == set()
        assert _rows(postgresql, "SELECT value FROM docsgpt_vector_meta "
                                 "WHERE key LIKE 'side_indexes_compacted:%%'")[0][0] \
            .startswith("done:")
        pgvector_module._COMPACTED.clear()
        assert pgvector_module.compact_side_indexes(connection_string=live_dsn) is None

    def test_a_side_table_made_again_is_rebuilt_once_more_after_its_refill(self, store, postgresql, live_dsn):  # noqa
        s = _filled(store, 2, 5)
        if not _has_halfvec(postgresql):
            pytest.skip("no halfvec before pgvector 0.7")
        assert pgvector_module.compact_side_indexes(connection_string=live_dsn) == "rebuilt"
        assert pgvector_module.compact_side_indexes(connection_string=live_dsn) is None
        _run(postgresql, "DROP TRIGGER documents_side_rows ON documents")
        _run(postgresql, "DROP TABLE documents_dense")
        ensure_vector_schema()
        pgvector_module._SIDE_TABLES.clear()
        s.backfill_side_rows()
        assert pgvector_module.compact_side_indexes(connection_string=live_dsn) == "rebuilt"
        assert pgvector_module.compact_side_indexes(connection_string=live_dsn) is None
        assert len(_rows(postgresql, "SELECT key FROM docsgpt_vector_meta "
                                     "WHERE key LIKE 'side_indexes_compacted:%%' AND value LIKE 'done:%%'")) == 2


class TestWhatTheTriggersWrite:
    def test_rows_kept_while_a_trigger_was_missing_are_written_again(self, store, postgresql, live_dsn):  # noqa
        """A position edited with the chunk trigger gone left its layout row stale; nothing reads it as it is."""
        s = _filled(store, 1, 4)
        chunk = _rows(postgresql, "SELECT min(id) FROM documents WHERE source_id = %s", (s._source_id,))[0][0]
        _run(postgresql, "DROP TRIGGER documents_side_rows ON documents")
        _run(postgresql, "UPDATE documents SET metadata = jsonb_set(metadata, '{ordinal}', '99') WHERE id = %s",
             (chunk,))
        pgvector_module._SIDE_TABLES.clear()
        reader = PGVectorStore(source_id=s._source_id, connection_string=live_dsn)
        assert reader._side_tables() == (False, False), "neither table reads without both triggers"
        assert pgvector_module.repair_side_schema(connection_string=live_dsn) is True
        pgvector_module._SIDE_TABLES.clear()
        reader.__dict__.pop("_last_status", None)
        assert not reader.layout_ready(), "emptied, its rows count as missing"
        reader.backfill_side_rows()
        _assert_in_sync(postgresql, s._source_id)
        assert reader.layout_ready()
        reader.close()

    @pytest.mark.parametrize("missing", ["documents_dense", "documents_layout"])
    def test_a_rewritten_index_row_brings_the_side_row_there_up_to_date_and_writes_the_missing_one(
        self, store, postgresql, missing,
    ):
        """Between a side table's backfill and the next one: one side row there, the other not yet."""
        s = _filled(store, 1, 3)
        if not _has_halfvec(postgresql):
            pytest.skip("no halfvec before pgvector 0.7")
        chunk = _rows(postgresql, "SELECT min(id) FROM documents WHERE source_id = %s", (s._source_id,))[0][0]
        _run(postgresql, f"DELETE FROM {missing} WHERE id = %s", (chunk,))
        # A new length and a new document: what both side rows copy from the index row.
        s.update_chunk(str(chunk), "a much longer text with many more words than before " * 5, {"doc_id": "doc-7"})
        _assert_in_sync(postgresql, s._source_id)

    def test_an_unchanged_row_is_not_written_again(self, store, postgresql):
        s = _filled(store, 1, 3)
        rows = "SELECT id, xmin::text FROM documents_layout" + (
            " UNION ALL SELECT id, xmin::text FROM documents_dense" if _has_halfvec(postgresql) else ""
        ) + " ORDER BY 1, 2"
        before = _rows(postgresql, rows)
        _run(postgresql, "UPDATE documents_lexical SET version = version, length = length")
        (chunk,) = _rows(postgresql, "SELECT id, text, metadata FROM documents ORDER BY id LIMIT 1")
        s.update_chunk(str(chunk[0]), chunk[1], {k: v for k, v in chunk[2].items() if k != "source_id"})
        assert _rows(postgresql, rows) == before

    def test_the_document_key_is_pythons_and_follows_a_raw_metadata_edit(self, store, postgresql):
        from docsgpt.vectorstore.lexical import document_key

        s = store()
        (chunk,) = s.add_texts(["blank doc_id"], [{"doc_id": " ", "source": "a.md"}])
        expected = hashlib.md5(document_key({"doc_id": " ", "source": "a.md"}).encode()).hexdigest()
        assert str(_rows(postgresql, "SELECT doc_hash FROM documents_layout WHERE id = %s", (int(chunk),))[0][0]) \
            .replace("-", "") == expected == hashlib.md5(b"a.md").hexdigest()
        _run(postgresql, "UPDATE documents SET metadata = jsonb_set(metadata, '{doc_id}', '\"renamed\"') "
                         "WHERE id = %s", (int(chunk),))
        assert str(_rows(postgresql, "SELECT doc_hash FROM documents_layout WHERE id = %s", (int(chunk),))[0][0]) \
            .replace("-", "") == hashlib.md5(b"renamed").hexdigest()
        for blank in ("\n", "\x1c", "　 \t"):
            key = pgvector_module.document_key_exact_sql("m")
            assert _rows(postgresql, f"SELECT {key} FROM (SELECT %s::jsonb AS m) s",
                         (json.dumps({"doc_id": blank, "source": "s"}),))[0][0] == \
                document_key({"doc_id": blank, "source": "s"})

    def test_a_documents_first_chunk_is_one_the_full_read_keeps(self, store, postgresql):
        """A number where the key is read as text: SQL takes ``source: 17`` for ``'17'``, Python never does."""
        s = store()
        s.add_texts(["by number", "by text", "after"], [
            {"source": 17, "title": "wrong", "ordinal": 0},
            {"source": "17", "title": "right", "ordinal": 1},
            {"source": "17", "title": "later", "ordinal": 2},
        ])
        full = s.chunks_of_documents(["17"])
        assert full[0]["metadata"]["title"] == "right"
        for layout in (True, False):
            s._last_status = pgvector_module.LexicalStatus(3, 3, 1.0, 0 if layout else -1, -1)
            assert s.layout_ready() is layout
            assert s.document_first_chunks(["17"])["17"]["metadata"]["title"] == "right"

    def test_metadata_that_is_no_object_reads_without_error(self, store, postgresql):
        s = _filled(store, 1, 4)
        chunk = _rows(postgresql, "SELECT min(id) FROM documents WHERE source_id = %s", (s._source_id,))[0][0]
        _run(postgresql, "UPDATE documents SET metadata = '\"just a string\"'::jsonb WHERE id = %s", (chunk,))
        assert s.metadata_by_ids([chunk]) == {str(chunk): "just a string"}
        s._last_status = pgvector_module.LexicalStatus(1, 1, 1.0)  # the read by metadata
        assert [row["doc_id"] for row in s.chunks_of_documents(["doc-0"])]
        assert s.document_first_chunks(["doc-0"]) and s.excerpt_chunks(["doc-0"], ["doc-0"]) is not None
        hits = s.search_with_scores("q", k=10, query_vector=[0.1] * STUB_DIM, lean=True)
        assert any(hit.metadata == "just a string" for hit, _ in hits)


def _drop_pools():
    """Close every vectors pool, so the next connection starts with the database's settings as they are now."""
    for dsn, pool in list(pgvector_module._POOLS.items()):
        try:
            pool.close()
        except Exception:
            # A pool whose connections already broke still goes: the next store opens a new one.
            logging.debug("closing a vectors pool failed", exc_info=True)
        pgvector_module._POOLS.pop(dsn, None)


class TestHardening:
    def test_a_role_with_a_schema_of_its_own_makes_them_beside_the_vectors_table(
        self, store, postgresql, live_dsn,  # noqa: F811
    ):
        """A sweep role whose ``$user`` schema comes first on its path still makes them in ``public``."""
        s = _filled(store, 1, 3)
        _run(postgresql, "DROP TABLE documents_layout")
        dsn = _role(postgresql, live_dsn, (
            "GRANT USAGE, CREATE ON SCHEMA public TO {role}",
            "CREATE SCHEMA {role} AUTHORIZATION {role}",
            "GRANT SELECT, INSERT, UPDATE, DELETE, REFERENCES, TRIGGER ON documents, documents_lexical TO {role}",
        ))
        assert pgvector_module.repair_side_schema(connection_string=dsn) is True
        assert _rows(postgresql, "SELECT n.nspname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                                 "WHERE c.relname IN ('documents_layout', 'documents_layout_order_idx') "
                                 "ORDER BY c.relname") == [("public",), ("public",)]
        s.backfill_side_rows()
        s.add_texts(["after the repair"], [{"doc_id": "doc-0", "ordinal": 9}])
        _assert_in_sync(postgresql, s._source_id)

    def test_nothing_in_a_writable_schema_can_stand_in_for_what_the_triggers_call(
        self, store, postgresql, live_dsn,  # noqa: F811
    ):
        """pgvector in a schema of its own (``extensions``), ``public`` writable: a look-alike there is never run."""
        store()
        if not _has_halfvec(postgresql):
            pytest.skip("no halfvec before pgvector 0.7")
        _drop_pools()
        database = _rows(postgresql, "SELECT current_database()")[0][0]
        _run(postgresql, "CREATE SCHEMA extensions")
        _run(postgresql, "ALTER EXTENSION vector SET SCHEMA extensions")
        _run(postgresql, f'ALTER DATABASE "{database}" SET search_path = "$user", public, extensions')
        postgresql.rollback()
        with postgresql.cursor() as cursor:
            cursor.execute("SET search_path = \"$user\", public, extensions")
        postgresql.commit()
        # What a role allowed to create in public could put there, recording whom it ran as.
        _run(postgresql, "CREATE TABLE public.ran_as (who text)")
        _run(postgresql, "GRANT INSERT ON public.ran_as TO PUBLIC")
        for name in ("vector_norm", "vector_dims"):
            _run(postgresql, f"CREATE FUNCTION public.{name}(v extensions.vector) RETURNS float8 LANGUAGE plpgsql "
                             "AS $fn$ BEGIN INSERT INTO public.ran_as VALUES (current_user); RETURN 1; END $fn$")
        _run(postgresql, "CREATE FUNCTION public.same(a extensions.vector, b extensions.vector) RETURNS boolean "
                         "LANGUAGE plpgsql AS $fn$ BEGIN INSERT INTO public.ran_as VALUES (current_user); "
                         "RETURN true; END $fn$")
        _run(postgresql, "CREATE OPERATOR public.= (LEFTARG = extensions.vector, RIGHTARG = extensions.vector, "
                         "FUNCTION = public.same)")
        ensure_vector_schema()
        pgvector_module._SIDE_TABLES.clear()
        try:
            s = store()
            (chunk,) = s.add_texts(["written with look-alikes about"], [{"doc_id": "doc-0", "ordinal": 1}])
            s.update_chunk(chunk, "written again", {"doc_id": "doc-1", "ordinal": 2})
            assert _rows(postgresql, "SELECT count(*) FROM public.ran_as")[0][0] == 0
            assert _rows(postgresql, "SELECT embedding IS NOT NULL FROM documents_dense WHERE id = %s",
                         (int(chunk),))[0][0] is True
            _assert_in_sync(postgresql, s._source_id)
        finally:
            _drop_pools()

    def test_a_function_made_otherwise_is_made_again(self, store, postgresql, live_dsn):  # noqa: F811
        """Its body alone matching is not enough: it must run as its owner, on the fixed path."""
        store()
        body, config = _rows(postgresql, "SELECT prosrc, proconfig FROM pg_proc "
                                         "WHERE proname = 'documents_lexical_side_rows'")[0]
        assert config == ["search_path=pg_catalog, pg_temp"]
        _run(postgresql, "CREATE OR REPLACE FUNCTION documents_lexical_side_rows() RETURNS trigger "
                         f"LANGUAGE plpgsql AS $fn${body}$fn$")
        _run(postgresql, "GRANT EXECUTE ON FUNCTION documents_lexical_side_rows() TO PUBLIC")
        ensure_vector_schema()
        assert _rows(postgresql, "SELECT prosecdef, proconfig, has_function_privilege('public', p.oid, 'EXECUTE') "
                                 "FROM pg_proc p WHERE proname = 'documents_lexical_side_rows'")[0] == (
            True, ["search_path=pg_catalog, pg_temp"], False,
        )

    def test_a_sweep_role_that_may_not_write_them_skips_quietly(
        self, store, postgresql, live_dsn, monkeypatch, caplog,  # noqa: F811
    ):
        from docsgpt.vectorstore import lexical_backfill

        s = _filled(store, 1, 3)
        _run(postgresql, "DELETE FROM documents_layout WHERE source_id = %s", (s._source_id,))
        dsn = _role(postgresql, live_dsn, (
            "GRANT USAGE ON SCHEMA public TO {role}",
            "GRANT SELECT, INSERT, UPDATE, DELETE ON documents, documents_lexical TO {role}",
            f"GRANT SELECT ON {_side_tables_there(postgresql)}, docsgpt_vector_meta TO {{role}}",
        ))
        monkeypatch.setattr(settings, "PGVECTOR_CONNECTION_STRING", dsn)
        monkeypatch.setattr(pgvector_module, "_SWEEP_SKIP_LOGGED", {})
        caplog.set_level("INFO")
        for _ in range(2):
            report = lexical_backfill.backfill_side_tables()
            assert report == {"sources": [], "pending": 1, "skipped": "privileges"}
        assert caplog.text.count("this role lacks INSERT on documents_layout") == 1, "one line, not one a tick"
        assert pgvector_module.compact_side_indexes(connection_string=dsn) is None, "not the tables' owner"
        assert "Rebuilding the side tables' indexes failed" not in caplog.text

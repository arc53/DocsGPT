"""Live pgvector: the layout and half-precision side tables, their ready flags, the reads, per-source HNSW indexes.

Every read through a side table is compared with the read it replaces, on the
same rows. A source reads through its side tables only once the sweep has
checked them and marked it ready under the side tables' generation then; the
read asks that itself. Runs against the ephemeral pytest-postgresql cluster;
skips when it has no pgvector build (the half-precision cases also skip before
pgvector 0.7).
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
import uuid

import pytest

from docsgpt.core.settings import settings
from docsgpt.vectorstore.lexical import document_key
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
    layout_differs_sql,
    layout_values,
    side_ready_sql,
    side_sources_pending,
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
    """A read in a transaction of its own, ended: an idle transaction would hold its locks (and stall a
    ``REINDEX CONCURRENTLY``, which waits for every transaction that has the table open)."""
    conn.rollback()
    with conn.cursor() as cursor:
        cursor.execute(sql, params)
        rows = cursor.fetchall()
    conn.rollback()
    return rows


def _run(conn, sql, params=()):
    conn.rollback()
    with conn.cursor() as cursor:
        cursor.execute(sql, params)
    conn.commit()



def _has_halfvec(conn) -> bool:
    return _rows(conn, "SELECT to_regclass('documents_dense_v1') IS NOT NULL")[0][0]


def _side_tables_there(conn) -> str:
    """The side tables the schema has, for a grant: the half-precision one only from pgvector 0.7."""
    return "documents_layout_v1, documents_dense_v1" if _has_halfvec(conn) else "documents_layout_v1"


def _needs_halfvec(conn) -> None:
    if not _has_halfvec(conn):
        pytest.skip("no halfvec before pgvector 0.7")


def _out_of_sync(conn, source_id):
    """The source's chunks whose layout row, and index rows whose half-precision row, is missing or wrong."""
    differs = layout_differs_sql("y", ["d.source_id", *layout_values("d.metadata")])
    layout = _rows(conn, f"""
        SELECT d.id FROM documents d LEFT JOIN documents_layout_v1 y ON y.id = d.id
        WHERE d.source_id = %s AND (y.id IS NULL OR {differs})
        UNION SELECT y.id FROM documents_layout_v1 y JOIN documents d ON d.id = y.id
        WHERE y.source_id = %s AND d.source_id <> %s ORDER BY 1""", (source_id, source_id, source_id))
    dense = []
    if _has_halfvec(conn):
        dense = _rows(conn, """
            SELECT l.id FROM documents_lexical l JOIN documents d ON d.id = l.id
            LEFT JOIN documents_dense_v1 x ON x.id = l.id
            WHERE l.source_id = %s AND (x.id IS NULL OR x.source_id <> l.source_id
              OR x.doc_hash <> md5(l.doc_key)::uuid OR x.embedding IS DISTINCT FROM documents_dense_copy_v1(d.embedding))
            UNION SELECT x.id FROM documents_dense_v1 x JOIN documents_lexical l ON l.id = x.id
            WHERE x.source_id = %s AND l.source_id <> %s ORDER BY 1""", (source_id, source_id, source_id))
    return [row[0] for row in layout], [row[0] for row in dense]


def _assert_in_sync(conn, source_id):
    assert _out_of_sync(conn, source_id) == ([], [])


def _reads_through(s, kind="layout") -> bool:
    """What a read of the source asks itself before reading through a side table (``side_ready_sql``)."""
    return s._run_statement(f"SELECT {side_ready_sql('documents', kind)};", (s._source_id,), fetch=True)[0][0]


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


def _filled(store, documents=6, per=30, ties=True, ready=True):
    """A source of chunks, marked ready by the sweep's check (``ready``)."""
    s = store()
    texts, metas = _corpus(documents, per, ties)
    s.add_texts(texts, metas)
    if ready:
        assert s.mark_side_ready(dense=_has_halfvec_store(s))
    return s


def _has_halfvec_store(s) -> bool:
    return bool(s._run_statement("SELECT to_regclass('documents_dense_v1') IS NOT NULL;", (), fetch=True)[0][0])


def _plain_chunks_of_documents(conn, source_id, keys, limit=5000):
    """``chunks_of_documents`` as origin/main read it, from the chunks' metadata."""
    key = document_key_sql("metadata")
    md5s = sorted({hashlib.md5(k.encode()).hexdigest() for k in keys})
    rows = _rows(conn, f"SELECT id, text, metadata FROM documents WHERE source_id = %s AND md5({key}) = ANY(%s) "
                       f"AND {key} = ANY(%s) ORDER BY CASE WHEN jsonb_typeof(metadata->'ordinal') = 'number' "
                       "THEN (metadata->>'ordinal')::numeric END NULLS LAST, id LIMIT %s",
                 (source_id, md5s, sorted(keys), limit))
    return [{"doc_id": str(i), "text": t, "metadata": m} for i, t, m in rows]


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


def _same_reads(conn, s, keys=("doc-0", "doc-1", "missing"), limit=5000):
    """Every layout read of ``s`` gives what origin/main's read gives (whichever way it reads now).

    Origin's read: rows by the SQL key rule within the limit, kept by Python's
    (``document_key``); the excerpt rows as the excerpt code orders and joins
    them (position and offsets).
    """
    keys = list(keys)
    plain = [row for row in _plain_chunks_of_documents(conn, s._source_id, keys, limit)
             if document_key(row["metadata"] or {}) in keys]
    assert s.chunks_of_documents(keys, limit=limit) == plain
    keep = keys[:1]
    lean = s.excerpt_chunks(keys, keep, limit=limit)
    full = [row for row in plain if document_key(row["metadata"]) in keep]
    assert [(row["doc_id"], row["text"], _location(row), _span(row)) for row in lean] == [
        (row["doc_id"], row["text"], _location(row), _span(row)) for row in full
    ]
    assert [row["metadata"]["doc_id"] if row.get("_lean") else document_key(row["metadata"]) for row in lean] == [
        document_key(row["metadata"]) for row in full
    ]
    firsts = s.document_first_chunks(keys, limit=limit)
    expected = {}
    for row in plain:
        expected.setdefault(document_key(row["metadata"]), {"metadata": {
            k: v for k, v in row["metadata"].items() if k != "parent_text"}})
    assert firsts == expected


def _same_dense(conn, s, keys=("doc-0", "doc-1"), k=7):
    if not _has_halfvec(conn):
        return
    query = s._embedding.embed_query("impact energy")
    half = s.lexical_dense(query, k, list(keys), lean=True)
    assert [(hit.doc_id, score) for hit, score in half] == _reference(conn, s, query, k, list(keys))


class TestSchema:
    def test_the_side_tables_and_their_indexes_exist(self, store, postgresql):
        store()
        ensure_vector_schema()  # a second boot changes nothing
        rows = dict(_rows(postgresql, """
            SELECT c.relname, i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
            WHERE c.relname IN ('documents_layout_v1_order_idx', 'documents_dense_v1_doc_idx')"""))
        assert rows.get("documents_layout_v1_order_idx") is True
        assert _rows(postgresql, "SELECT to_regclass('documents_side_ready_v1') IS NOT NULL")[0][0]
        # The layout is the chunks' own, not the index rows'.
        assert _rows(postgresql, "SELECT confrelid::regclass::text FROM pg_constraint "
                                 "WHERE conrelid = 'documents_layout_v1'::regclass AND contype = 'f'") == [("documents",)]
        if _has_halfvec(postgresql):
            assert rows.get("documents_dense_v1_doc_idx") is True
            storage = _rows(postgresql, "SELECT attstorage FROM pg_attribute WHERE "
                                        "attrelid = 'documents_dense_v1'::regclass AND attname = 'embedding'")[0][0]
            assert storage == "m", "kept in the row"

    def test_an_earlier_versions_tables_triggers_and_functions_are_dropped(self, store, postgresql):
        """The unversioned names of the builds before versioning, where a database still has them."""
        s = store()
        _run(postgresql, "CREATE TABLE documents_layout (id INTEGER PRIMARY KEY REFERENCES documents_lexical(id) "
                         "ON DELETE CASCADE, source_id TEXT NOT NULL, doc_hash UUID NOT NULL, ordinal NUMERIC, "
                         "char_start BIGINT, char_end BIGINT, length INTEGER NOT NULL, version SMALLINT NOT NULL)")
        _run(postgresql, "CREATE TABLE documents_side_ready (source_id TEXT PRIMARY KEY)")
        _run(postgresql, "CREATE FUNCTION documents_side_rows() RETURNS trigger LANGUAGE plpgsql "
                         "AS $f$BEGIN RETURN NULL; END$f$")
        _run(postgresql, "CREATE TRIGGER documents_side_rows AFTER UPDATE OF metadata, embedding ON documents "
                         "FOR EACH ROW EXECUTE FUNCTION documents_side_rows()")
        ensure_vector_schema()
        assert _rows(postgresql, "SELECT to_regclass('documents_layout') IS NULL AND "
                                 "to_regclass('documents_side_ready') IS NULL")[0][0]
        assert _rows(postgresql, "SELECT tgname FROM pg_trigger WHERE NOT tgisinternal AND tgname LIKE '%%side_rows%%' "
                                 "ORDER BY 1") == [("documents_lexical_side_rows_v1",), ("documents_side_rows_v1",)]
        assert _rows(postgresql, "SELECT to_regprocedure('documents_side_rows()') IS NULL")[0][0]
        s.add_texts(*_corpus(1, 3))
        _assert_in_sync(postgresql, s._source_id)

class TestWritersKeepTheSideRows:
    def test_every_writer_keeps_them_and_the_source_ready(self, store, postgresql):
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
        assert _rows(postgresql, "SELECT doc_hash FROM documents_layout_v1 WHERE id = %s", (int(ids[0]),))[0][0] == \
            uuid.UUID(hashlib.md5(b"renamed").hexdigest())

        _run(postgresql, "UPDATE documents SET metadata = metadata || '{\"parent_text\": \"P\"}' WHERE id = %s",
             (int(ids[2]),))
        s.clear_parent_text([ids[2]])
        _assert_in_sync(postgresql, source)

        assert s.delete_chunk(chunk_id)
        s.delete_chunks([ids[0]])
        _assert_in_sync(postgresql, source)
        # Every write kept the rows right, so the source is still ready, and reads through them as before.
        assert _reads_through(s)
        _same_reads(postgresql, s)
        _same_dense(postgresql, s)

        staging = store(f"{source}-staging")
        texts, metas = _corpus(1, 4)
        staging.add_texts(texts, metas)
        s.promote_staged(staging._source_id, expected=4)
        _assert_in_sync(postgresql, source)
        assert _rows(postgresql, "SELECT count(*), count(DISTINCT source_id) FROM documents_layout_v1")[0] == (4, 1)
        assert _reads_through(s), "the rows moved in got theirs on the way"
        _same_reads(postgresql, s)

        s.purge_index(batch_size=2)
        assert _rows(postgresql, "SELECT count(*) FROM documents_layout_v1")[0][0] == 0
        if _has_halfvec(postgresql):
            assert _rows(postgresql, "SELECT count(*) FROM documents_dense_v1")[0][0] == 0

    def test_a_re_embed_copies_the_new_vectors(self, store, postgresql):
        """The re-embed script rewrites vectors without touching the index rows; the copies follow."""
        from docsgpt.scripts.reembed import reembed_pgvector

        s = _filled(store, 1, 5)
        before = _rows(postgresql, "SELECT embedding::text FROM documents ORDER BY id")
        assert reembed_pgvector(s._source_id, batch_size=2, dry_run=False) == (5, 5)
        assert _rows(postgresql, "SELECT embedding::text FROM documents ORDER BY id") != before
        _assert_in_sync(postgresql, s._source_id)
        assert _reads_through(s, "dense") is _has_halfvec(postgresql)

    def test_a_writer_that_knows_nothing_of_them_keeps_them_too(self, store, postgresql):
        """An older version of the app, the re-embed script or raw SQL: the triggers write the side rows."""
        s = _filled(store, 1, 2)
        source = s._source_id
        _run(postgresql, "INSERT INTO documents (text, embedding, metadata, source_id) VALUES "
                         "('raw', %s::vector, '{\"doc_id\": \"d\", \"ordinal\": 2}'::jsonb, %s)",
             ("[" + ",".join(["0.5"] * STUB_DIM) + "]", source))
        chunk = _rows(postgresql, "SELECT max(id) FROM documents")[0][0]
        _assert_in_sync(postgresql, source)
        _run(postgresql, "INSERT INTO documents_lexical (id, source_id, doc_key, terms, length, version) "
                         "VALUES (%s, %s, 'd', 'raw'::tsvector, 1, 1)", (chunk, source))
        _assert_in_sync(postgresql, source)
        _run(postgresql, "UPDATE documents SET embedding = %s::vector, metadata = metadata || "
                         "'{\"ordinal\": 9, \"char_start\": 4}'::jsonb WHERE id = %s",
             ("[" + ",".join(["-0.25"] * STUB_DIM) + "]", chunk))
        _assert_in_sync(postgresql, source)
        assert _rows(postgresql, "SELECT ordinal, char_start FROM documents_layout_v1 WHERE id = %s", (chunk,))[0] == \
            (9, 4)
        assert _reads_through(s)
        _same_reads(postgresql, s, ("d", "doc-0"))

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
        copies = _rows(postgresql, "SELECT d.text, x.embedding IS NULL FROM documents_dense_v1 x JOIN documents d "
                                   "ON d.id = x.id WHERE d.text LIKE '%%vector' ORDER BY d.text")
        assert copies == [("huge vector", True), ("tiny vector", True)]
        assert s.mark_side_ready() and _reads_through(s, "dense")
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
        monkeypatch.setattr(pgvector_module, "side_ready_table_name", lambda table: "not.a.valid.name")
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


class TestReadyFlags:
    """Whether a source reads through its side tables: the sweep's flag, checked in each read under today's tables."""

    def test_a_source_reads_through_them_once_the_sweep_has_checked_it(self, store, postgresql):
        from docsgpt.vectorstore.lexical_backfill import backfill_side_tables

        s = _filled(store, 2, 6, ready=False)
        assert not _reads_through(s) and not _reads_through(s, "dense")
        _same_reads(postgresql, s)
        _same_dense(postgresql, s)
        report = backfill_side_tables()
        assert report["pending"] == 1 and report["sources"][0]["ready"] is True
        assert _reads_through(s) and _reads_through(s, "dense") is _has_halfvec(postgresql)
        _same_reads(postgresql, s)
        _same_dense(postgresql, s)
        assert side_sources_pending([s._source_id], connection_string=s._connection_string) == []

    def test_no_source_is_certified_while_the_upkeep_cannot_run(self, store, postgresql):
        """A trigger function replaced by a no-op while another process holds the schema lock: nothing marked."""
        from docsgpt.vectorstore.lexical_backfill import backfill_side_tables

        s = _filled(store, 2, 6, ready=False)
        _run(postgresql, "CREATE OR REPLACE FUNCTION public.documents_side_rows_v1() RETURNS trigger LANGUAGE plpgsql "
                         "SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$BEGIN RETURN NULL; END$f$")
        _run(postgresql, "SELECT pg_advisory_lock(hashtext(%s))", (pgvector_module.SCHEMA_LOCK_KEY,))
        try:
            report = backfill_side_tables()
            assert report["skipped"] == "side schema not repaired" and report["pending"] == 1
            assert not _reads_through(s)
        finally:
            _run(postgresql, "SELECT pg_advisory_unlock(hashtext(%s))", (pgvector_module.SCHEMA_LOCK_KEY,))
        report = backfill_side_tables()
        assert report["sources"][0]["ready"] is True and _reads_through(s)
        s.add_texts(["late chunk impact"], [{"doc_id": "doc-0", "ordinal": -1}])
        _assert_in_sync(postgresql, s._source_id)
        _same_reads(postgresql, s)

    def test_missing_and_wrong_rows_are_written_in_document_order_then_marked(self, store, postgresql):
        """What an install from before the side tables (or a missing trigger) left: rows absent, or stale."""
        s = _filled(store, 4, 25, ready=False)
        source = s._source_id
        dense = _has_halfvec(postgresql)
        _run(postgresql, "DELETE FROM documents_layout_v1 WHERE source_id = %s", (source,))
        if dense:
            _run(postgresql, "DELETE FROM documents_dense_v1 WHERE source_id = %s", (source,))
        _run(postgresql, "INSERT INTO documents_layout_v1 (id, source_id, doc_hash, key_hash, ordinal) SELECT id, "
                         "source_id, md5('stale')::uuid, md5('stale')::uuid, 999 FROM documents WHERE source_id = %s "
                         "ORDER BY id LIMIT 1", (source,))
        assert len(_out_of_sync(postgresql, source)[0]) == 100
        assert not s.mark_side_ready(dense=dense) and not _reads_through(s), "a check finds them"
        done = s.backfill_side_rows(limit=1000, batch_size=7)
        assert {k: done[k] for k in ("layout", "dense", "ready")} == {
            "layout": 100, "dense": 100 if dense else 0, "ready": True,
        }
        _assert_in_sync(postgresql, source)
        again = s.backfill_side_rows()
        assert (again["layout"], again["dense"], again["ready"]) == (0, 0, True)
        assert _reads_through(s)
        if dense:
            # Written by document and position, so a document's rows sit together.
            physical = [row[0] for row in _rows(postgresql, "SELECT id FROM documents_dense_v1 ORDER BY ctid")]
            logical = [row[0] for row in _rows(postgresql, "SELECT y.id FROM documents_layout_v1 y ORDER BY y.doc_hash, "
                                                           "y.ordinal NULLS LAST, y.id")]
            assert physical == logical

    def test_a_pass_cut_short_goes_on_where_it_stopped_and_marks_at_its_end(self, store, postgresql, monkeypatch):
        """A large source's first check: a window of ids at a time, never the whole source again a tick."""
        monkeypatch.setattr(pgvector_module, "SIDE_SCAN_WINDOW", 4)
        s = _filled(store, 1, 10, ready=False)
        _run(postgresql, "DELETE FROM documents_layout_v1 WHERE source_id = %s", (s._source_id,))
        first = s.backfill_side_rows(limit=4)
        assert (first["layout"], first["scanned"], first["ready"]) == (4, 4, False)
        assert not _reads_through(s)
        second = s.backfill_side_rows(budget=4)
        assert (second["layout"], second["scanned"], second["ready"]) == (4, 4, False), "from where it stopped"
        third = s.backfill_side_rows()
        assert (third["layout"], third["scanned"], third["ready"]) == (2, 2, True)
        assert _reads_through(s)
        _assert_in_sync(postgresql, s._source_id)
        _same_reads(postgresql, s)

    def test_a_pass_begun_under_another_generation_begins_again(self, store, postgresql, monkeypatch, live_dsn):  # noqa
        monkeypatch.setattr(pgvector_module, "SIDE_SCAN_WINDOW", 4)
        s = _filled(store, 1, 10, ready=False)
        _run(postgresql, "DELETE FROM documents_layout_v1 WHERE source_id = %s", (s._source_id,))
        assert s.backfill_side_rows(limit=4)["ready"] is False
        _run(postgresql, "DROP TRIGGER documents_side_rows_v1 ON documents")
        assert pgvector_module.repair_side_schema(connection_string=live_dsn) is True
        done = s.backfill_side_rows()
        assert done["scanned"] == 10 and done["ready"] is True, "the whole source again"

    def test_a_writer_that_stops_right_after_its_commit_leaves_nothing_behind(self, store, postgresql, redis):
        """Its chunk and index row committed, then nothing: no generation moved, no Redis written."""
        s = _filled(store, 2, 6)
        cached = dict(redis.data)
        _run(postgresql, "INSERT INTO documents (text, embedding, metadata, source_id) VALUES "
                         "('crashed after commit', %s::vector, '{\"doc_id\": \"doc-0\", \"ordinal\": 0}'::jsonb, %s)",
             ("[" + ",".join(["0.3"] * STUB_DIM) + "]", s._source_id))
        chunk = _rows(postgresql, "SELECT max(id) FROM documents")[0][0]
        _run(postgresql, "INSERT INTO documents_lexical (id, source_id, doc_key, terms, length, version) "
                         "VALUES (%s, %s, 'doc-0', 'crashed'::tsvector, 1, 1)", (chunk, s._source_id))
        assert redis.data == cached
        assert _reads_through(s), "its side rows were written with it"
        reads = s.chunks_of_documents(["doc-0"])
        assert reads[0]["doc_id"] == str(chunk)
        _same_reads(postgresql, s)
        _same_dense(postgresql, s)
        # One whose index write failed, chunk committed: the layout follows the chunk, not the index.
        _run(postgresql, "INSERT INTO documents (text, embedding, metadata, source_id) VALUES "
                         "('unindexed', NULL, '{\"doc_id\": \"doc-1\", \"ordinal\": 0}'::jsonb, %s)", (s._source_id,))
        assert _reads_through(s)
        _same_reads(postgresql, s)

    @pytest.mark.parametrize("name, relation, function", [
        ("documents_side_rows_v1", "documents", "documents_side_rows_v1"),
        ("documents_lexical_side_rows_v1", "documents_lexical", "documents_lexical_side_rows_v1"),
    ])
    def test_a_trigger_with_a_when_condition_counts_as_gone_and_is_made_again(
        self, store, postgresql, live_dsn, name, relation, function,  # noqa: F811
    ):
        """Same events, columns and function, but a condition that skips every write."""
        s = _filled(store, 2, 6)
        events = "INSERT OR UPDATE OF source_id, metadata, embedding" if relation == "documents" else \
            "INSERT OR UPDATE"
        _run(postgresql, f"DROP TRIGGER {name} ON {relation}")
        _run(postgresql, f"CREATE TRIGGER {name} AFTER {events} ON {relation} FOR EACH ROW WHEN (false) "
                         f"EXECUTE FUNCTION {function}()")
        assert not _reads_through(s) and not s.mark_side_ready(dense=_has_halfvec(postgresql))
        assert pgvector_module.repair_side_schema(connection_string=live_dsn) is True
        assert _rows(postgresql, "SELECT tgqual IS NULL FROM pg_trigger WHERE tgname = %s", (name,)) == [(True,)]
        assert s.backfill_side_rows()["ready"] is True
        s.add_texts(["late chunk impact"], [{"doc_id": "doc-0", "ordinal": -1}])
        _assert_in_sync(postgresql, s._source_id)
        _same_reads(postgresql, s)

    def test_a_trigger_dropped_stops_the_side_reads_at_once_even_in_a_warm_process(
        self, store, postgresql, live_dsn,  # noqa: F811
    ):
        """No cache to clear: the next read asks the catalog itself."""
        s = _filled(store, 2, 6)
        assert _reads_through(s) and s._side_tables()[0]
        chunk = _rows(postgresql, "SELECT min(id) FROM documents WHERE source_id = %s", (s._source_id,))[0][0]
        _run(postgresql, "DROP TRIGGER documents_side_rows_v1 ON documents")
        assert not _reads_through(s)
        # A write while it is gone leaves its layout row stale; the reads go the old way and see the write.
        _run(postgresql, "UPDATE documents SET metadata = jsonb_set(jsonb_set(metadata, '{ordinal}', '99'), "
                         "'{doc_id}', '\"doc-1\"') WHERE id = %s", (chunk,))
        _same_reads(postgresql, s)
        # Boot (or the sweep) makes it again: a new trigger, a new generation; still not before the check.
        assert pgvector_module.repair_side_schema(connection_string=live_dsn) is True
        assert not _reads_through(s)
        _same_reads(postgresql, s)
        assert len(_out_of_sync(postgresql, s._source_id)[0]) == 1
        done = s.backfill_side_rows()
        assert done["layout"] == 1 and done["ready"] is True
        _assert_in_sync(postgresql, s._source_id)
        assert _reads_through(s)
        _same_reads(postgresql, s)

    def test_a_trigger_disabled_then_enabled_again_leaves_the_source_unready_till_the_sweep(
        self, store, postgresql, live_dsn,  # noqa: F811
    ):
        """Its OID is the same after; what it missed meanwhile is not: the catalog row's transaction tells."""
        s = _filled(store, 2, 6)
        chunk = _rows(postgresql, "SELECT min(id) FROM documents WHERE source_id = %s", (s._source_id,))[0][0]
        _run(postgresql, "ALTER TABLE documents DISABLE TRIGGER documents_side_rows_v1")
        assert not _reads_through(s)
        assert not s.mark_side_ready(dense=_has_halfvec(postgresql)), "nothing is marked ready while it is off"
        _run(postgresql, "UPDATE documents SET metadata = jsonb_set(metadata, '{doc_id}', '\"doc-1\"') WHERE id = %s",
             (chunk,))
        _run(postgresql, "ALTER TABLE documents ENABLE TRIGGER documents_side_rows_v1")
        assert not _reads_through(s)
        _same_reads(postgresql, s)
        assert s.backfill_side_rows()["ready"] is True
        assert _reads_through(s)
        _same_reads(postgresql, s)

    @pytest.mark.parametrize("mode", ["DISABLE TRIGGER", "ENABLE REPLICA TRIGGER"])
    def test_a_trigger_that_fires_in_one_replication_mode_only_counts_as_gone(
        self, store, postgresql, live_dsn, mode,  # noqa: F811
    ):
        s = _filled(store, 2, 6)
        _run(postgresql, f"ALTER TABLE documents {mode} documents_side_rows_v1")
        assert not _reads_through(s)
        # Nor is a source marked ready while it is so (its catalog row unchanged after: still not ready).
        assert not s.mark_side_ready(dense=_has_halfvec(postgresql)) and not _reads_through(s)
        s.add_texts(["late chunk"], [{"doc_id": "doc-0", "ordinal": -1}])
        _same_reads(postgresql, s)
        # Upkeep makes it ordinary again; the sweep checks and writes what it missed.
        assert pgvector_module.repair_side_schema(connection_string=live_dsn) is True
        assert _rows(postgresql, "SELECT tgenabled FROM pg_trigger WHERE tgname = 'documents_side_rows_v1'") == [("O",)]
        assert s.backfill_side_rows()["ready"] is True
        _same_reads(postgresql, s)

    def test_the_triggers_are_ordinary_so_a_subscriber_applying_changes_fires_none(
        self, store, postgresql, live_dsn,  # noqa: F811
    ):
        """``ALWAYS`` would fire in a logical-replication apply worker too, on rows the publisher already sent."""
        store()
        ordinary = [("documents_lexical_side_rows_v1", "O"), ("documents_side_rows_v1", "O")]
        assert _rows(postgresql, "SELECT tgname, tgenabled FROM pg_trigger WHERE tgname LIKE '%%side_rows_v1' "
                                 "ORDER BY 1") == ordinary
        # One an operator set to ALWAYS is made ordinary again by upkeep.
        _run(postgresql, "ALTER TABLE documents ENABLE ALWAYS TRIGGER documents_side_rows_v1")
        assert pgvector_module.repair_side_schema(connection_string=live_dsn) is True
        assert _rows(postgresql, "SELECT tgname, tgenabled FROM pg_trigger WHERE tgname LIKE '%%side_rows_v1' "
                                 "ORDER BY 1") == ordinary

    def test_a_trigger_function_replaced_counts_as_gone(self, store, postgresql, live_dsn):  # noqa: F811
        """As an older build's boot would: same name, same OID, a body that writes no layout row."""
        s = _filled(store, 2, 6)
        _run(postgresql, "CREATE OR REPLACE FUNCTION public.documents_side_rows_v1() RETURNS trigger LANGUAGE plpgsql "
                         "SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$BEGIN RETURN NULL; END$f$")
        assert not _reads_through(s)
        s.add_texts(["late chunk"], [{"doc_id": "doc-0", "ordinal": -1}])
        _same_reads(postgresql, s)
        assert pgvector_module.repair_side_schema(connection_string=live_dsn) is True
        assert s.backfill_side_rows()["ready"] is True
        _same_reads(postgresql, s)

    @pytest.mark.parametrize("statement", [
        "TRUNCATE documents_lexical CASCADE", "TRUNCATE documents_layout_v1", "VACUUM FULL documents_layout_v1",
    ])
    def test_an_emptied_side_table_stops_the_side_reads(self, store, postgresql, live_dsn, statement):  # noqa: F811
        import psycopg

        s = _filled(store, 2, 6)
        assert _reads_through(s)
        with psycopg.connect(live_dsn, autocommit=True) as conn:
            conn.execute(statement)
        assert not _reads_through(s) and not _reads_through(s, "dense")
        _same_reads(postgresql, s)
        # The sweep indexes the chunks again (their half-precision rows with them), then checks and marks.
        s.index_lexical_batch()
        assert s.backfill_side_rows()["ready"] is True
        _assert_in_sync(postgresql, s._source_id)
        _same_reads(postgresql, s)
        _same_dense(postgresql, s)

    @pytest.mark.parametrize("table", ["documents_dense_v1", "documents_layout_v1"])
    def test_a_side_table_made_again_reads_the_old_way_until_its_refill(self, store, postgresql, table):
        """The documented change of vector width, in a process that kept running (its lookups warm)."""
        s = _filled(store, 2, 6)
        if not _has_halfvec(postgresql):
            pytest.skip("no halfvec before pgvector 0.7")
        vector, keys = s._embedding.embed_query("impact energy"), ["doc-0", "doc-1"]
        expected = [(doc.doc_id, round(score, 6)) for doc, score in s.lexical_dense(vector, 5, keys, lean=False)]
        assert s._side_tables() == (True, True) and _reads_through(s, "dense")
        if table == "documents_dense_v1":
            _run(postgresql, "DROP TRIGGER documents_side_rows_v1 ON documents")
        _run(postgresql, f"DROP TABLE {table}")
        ensure_vector_schema()
        assert not _reads_through(s) and not _reads_through(s, "dense")
        found = [(doc.doc_id, round(score, 6)) for doc, score in s.lexical_dense(vector, 5, keys, lean=True)]
        assert found == expected
        _same_reads(postgresql, s)
        assert s._source_id in side_sources_pending([s._source_id], connection_string=s._connection_string)
        assert s.backfill_side_rows()["ready"] is True
        assert _reads_through(s, "dense")
        found = [(doc.doc_id, round(score, 6)) for doc, score in s.lexical_dense(vector, 5, keys, lean=True)]
        assert found == expected
        _assert_in_sync(postgresql, s._source_id)

    def test_flags_of_sources_gone_are_deleted(self, store, postgresql):
        s = _filled(store, 1, 2)
        assert side_sources_pending([], connection_string=s._connection_string) == []
        assert _rows(postgresql, "SELECT count(*) FROM documents_side_ready_v1")[0][0] == 0


class TestCompaction:
    def test_the_side_indexes_are_rebuilt_once_every_source_is_ready(self, store, postgresql, live_dsn):  # noqa
        from docsgpt.vectorstore.lexical_backfill import backfill_side_tables

        s = _filled(store, 3, 20, ready=False)
        before = _rows(postgresql, "SELECT relfilenode FROM pg_class WHERE relname = 'documents_layout_v1_order_idx'")
        first = backfill_side_tables()
        assert first["sources"][0]["ready"] is True and first["compacted"] == "rebuilt"
        after = _rows(postgresql, "SELECT relfilenode, i.indisvalid FROM pg_class c JOIN pg_index i "
                                  "ON i.indexrelid = c.oid WHERE c.relname = 'documents_layout_v1_order_idx'")
        assert after[0][0] != before[0][0] and after[0][1] is True
        assert "compacted" not in backfill_side_tables(), "once"
        assert _reads_through(s), "a rebuilt index leaves the generation as it was"

    def test_nothing_is_claimed_while_a_source_is_not_ready(self, store, postgresql, live_dsn):  # noqa: F811
        """The sweep looked, then the tables were emptied: the claim checks again, in its own statement."""
        ready, waiting = _filled(store, 1, 3), _filled(store, 1, 3, ready=False)
        sources = [ready._source_id, waiting._source_id]
        assert pgvector_module.compact_side_indexes(sources, connection_string=live_dsn) is None
        assert _rows(postgresql, "SELECT count(*) FROM docsgpt_vector_meta")[0][0] == 0
        assert waiting.mark_side_ready(dense=_has_halfvec(postgresql))
        _run(postgresql, "TRUNCATE documents_layout_v1")  # between the sweep's look and the claim
        assert pgvector_module.compact_side_indexes(sources, connection_string=live_dsn) is None

    def test_a_failed_rebuilds_leftovers_go_and_the_rebuild_runs_once(self, store, postgresql, live_dsn):  # noqa
        import psycopg

        s = _filled(store, 2, 5)
        # What a failed REINDEX CONCURRENTLY leaves: an invalid index named after it. A concurrent build
        # runs outside a transaction, so on a connection of its own; the rows' one source breaks UNIQUE.
        with psycopg.connect(live_dsn, autocommit=True) as conn:
            with pytest.raises(psycopg.errors.UniqueViolation):
                conn.execute("CREATE UNIQUE INDEX CONCURRENTLY documents_layout_v1_order_idx_ccnew "
                             "ON documents_layout_v1 (source_id)")
        assert _rows(postgresql, "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                                 "WHERE c.relname = 'documents_layout_v1_order_idx_ccnew'") == [(False,)]
        sources = [s._source_id]
        assert pgvector_module.compact_side_indexes(sources, connection_string=live_dsn) == "rebuilt"
        names = {row[0] for row in _rows(postgresql, "SELECT relname FROM pg_class WHERE relname ~ '_cc(new|old)'")}
        assert names == set()
        assert _rows(postgresql, "SELECT value FROM docsgpt_vector_meta "
                                 "WHERE key LIKE 'side_indexes_compacted:%%'")[0][0].startswith("done:")
        pgvector_module._COMPACTED.clear()
        assert pgvector_module.compact_side_indexes(sources, connection_string=live_dsn) is None

    def test_a_side_table_made_again_is_rebuilt_once_more_after_its_refill(self, store, postgresql, live_dsn):  # noqa
        s = _filled(store, 2, 5)
        _needs_halfvec(postgresql)
        sources = [s._source_id]
        assert pgvector_module.compact_side_indexes(sources, connection_string=live_dsn) == "rebuilt"
        assert pgvector_module.compact_side_indexes(sources, connection_string=live_dsn) is None
        _run(postgresql, "DROP TRIGGER documents_side_rows_v1 ON documents")
        _run(postgresql, "DROP TABLE documents_dense_v1")
        ensure_vector_schema()
        assert pgvector_module.compact_side_indexes(sources, connection_string=live_dsn) is None, "not before refill"
        assert s.backfill_side_rows()["ready"] is True
        assert pgvector_module.compact_side_indexes(sources, connection_string=live_dsn) == "rebuilt"
        assert pgvector_module.compact_side_indexes(sources, connection_string=live_dsn) is None
        assert len(_rows(postgresql, "SELECT key FROM docsgpt_vector_meta "
                                     "WHERE key LIKE 'side_indexes_compacted:%%' AND value LIKE 'done:%%'")) == 2


class TestReadsMatch:
    @pytest.mark.parametrize("limit", [5000, 37])
    def test_every_document_read_returns_the_same_rows(self, store, postgresql, limit):
        s = _filled(store, 6, 30)
        keys = ["doc-3", "doc-1", "doc-5", "missing"]
        assert _reads_through(s)
        through_layout = s.chunks_of_documents(keys, limit=limit)
        plain = _plain_chunks_of_documents(postgresql, s._source_id, keys, limit)
        assert through_layout == plain
        assert len(plain) == min(limit, 90)
        keep = ["doc-5", "doc-1"]
        lean = s.excerpt_chunks(keys, keep, limit=limit)
        full = [row for row in plain if row["metadata"]["doc_id"] in keep]
        assert [(row["doc_id"], row["text"]) for row in lean] == [(row["doc_id"], row["text"]) for row in full]
        # Position only, typed as the stored JSON: the excerpt code orders and joins them the same.
        for lean_row, full_row in zip(lean, full):
            assert lean_row["_lean"] and lean_row["metadata"]["doc_id"] == full_row["metadata"]["doc_id"]
            assert _location(lean_row) == _location(full_row) and _span(lean_row) == _span(full_row)
        firsts = s.document_first_chunks(keys, limit=limit)
        # The same source not ready: every read goes the old way, and gives the same.
        _run(postgresql, "DELETE FROM documents_side_ready_v1")
        assert not _reads_through(s)
        assert s.chunks_of_documents(keys, limit=limit) == plain
        assert firsts == s.document_first_chunks(keys, limit=limit)
        assert s.excerpt_chunks(keys, keep, limit=limit) == [
            {**row, "metadata": {k: v for k, v in row["metadata"].items() if k != "parent_text"}} for row in full
        ]


class TestHalfPrecisionRead:
    def test_without_ties_it_is_origins_exact_read(self, store, postgresql):
        s = _filled(store, 6, 30, ties=False)
        if not _has_halfvec(postgresql):
            pytest.skip("pgvector before 0.7 has no halfvec")
        assert _reads_through(s, "dense")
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
        assert _reads_through(s, "dense")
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
        assert sibling.lexical_status().ready and _reads_through(sibling)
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

    def test_a_sweep_holding_the_database_lock_keeps_another_out_and_its_own_build_runs(
        self, store, postgresql, live_dsn,  # noqa: F811
    ):
        """Redis or not: the second sweep skips at once; the holder's idle transaction keeps no snapshot, which
        the concurrent build would wait for to its end."""
        import psycopg

        from docsgpt.vectorstore import source_index as source_index_module

        big = _filled(store, 1, 12)
        _run(postgresql, "DO $$BEGIN EXECUTE format('ALTER DATABASE %%I SET idle_in_transaction_session_timeout = "
                         "%%L', current_database(), '1s'); END$$")
        # And a default isolation that keeps a transaction's snapshot: the holder still keeps none.
        _run(postgresql, "DO $$BEGIN EXECUTE format('ALTER DATABASE %%I SET default_transaction_isolation = "
                         "%%L', current_database(), 'repeatable read'); END$$")
        holder = source_index_module._database_lock(live_dsn, "documents")
        try:
            assert holder is not None
            assert _rows(postgresql, "SELECT backend_xmin IS NULL, state FROM pg_stat_activity WHERE pid = %s",
                         (holder.info.backend_pid,)) == [(True, "idle in transaction")]
            # The database's idle-transaction timeout is off for its transaction: a long build keeps the lock.
            assert holder.execute("SHOW idle_in_transaction_session_timeout").fetchone() == ("0",)
            report = reconcile_source_indexes(min_rows=10, connection_string=live_dsn)
            assert report == {"built": [], "dropped": [], "skipped": ["another process is building one"]}
            # A build while it is held (as the holder's own sweep runs it) does not wait for it.
            with psycopg.connect(live_dsn, autocommit=True) as conn:
                conn.execute("SET statement_timeout = '20s'")
                conn.execute("CREATE INDEX CONCURRENTLY probe_idx ON documents USING hnsw (embedding vector_cosine_ops) "
                             f"WHERE source_id = '{big._source_id}'")
                conn.execute("DROP INDEX CONCURRENTLY probe_idx")
        finally:
            if holder is not None:
                holder.close()
        assert reconcile_source_indexes(min_rows=10, connection_string=live_dsn)["built"] == [
            source_index_name(big._source_id)
        ]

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
            assert _reads_through(owner), "still ready: its writes kept the rows"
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
        _run(postgresql, "CREATE OR REPLACE FUNCTION documents_dense_copy_v1(v vector) RETURNS halfvec LANGUAGE sql "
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

    def test_a_read_only_role_reads_through_them_or_the_old_way(self, store, postgresql, live_dsn):  # noqa: F811
        owner = _filled(store, 2, 4)
        reader_dsn = _role(postgresql, live_dsn, (
            "GRANT USAGE ON SCHEMA public TO {role}",
            f"GRANT SELECT ON documents, documents_lexical, documents_side_ready_v1, {_side_tables_there(postgresql)} "
            "TO {role}",
        ))
        blind_dsn = _role(postgresql, live_dsn, (
            "GRANT USAGE ON SCHEMA public TO {role}",
            "GRANT SELECT ON documents, documents_lexical TO {role}",
        ))
        reader = PGVectorStore(source_id=owner._source_id, connection_string=reader_dsn)
        blind = PGVectorStore(source_id=owner._source_id, connection_string=blind_dsn)
        try:
            assert reader._side_tables()[0] and _reads_through(reader)
            assert blind._side_tables() == (False, False)
            expected = owner.chunks_of_documents(["doc-1"])
            assert reader.chunks_of_documents(["doc-1"]) == expected == blind.chunks_of_documents(["doc-1"])
            vector = owner._embedding.embed_query("impact")
            for other in (reader, blind):
                other._embedding = owner._embedding
                assert [(d.doc_id, s) for d, s in other.lexical_dense(vector, 4, ["doc-1"], lean=True)] == \
                    [(d.doc_id, s) for d, s in owner.lexical_dense(vector, 4, ["doc-1"], lean=False)]
        finally:
            reader.close()
            blind.close()


class TestSchemaUpkeep:
    def _conn(self, live_dsn):  # noqa: F811
        import psycopg

        return psycopg.connect(live_dsn)

    def test_the_widths_come_from_the_column_not_the_caller(self, store, postgresql, live_dsn):  # noqa: F811
        store()
        _needs_halfvec(postgresql)
        _run(postgresql, "DROP TABLE documents_dense_v1 CASCADE")
        conn = self._conn(live_dsn)
        try:
            PGVectorStore.create_schema(conn, dimension=3)
            conn.commit()
            PGVectorStore.create_schema(conn, dimension=0)  # an unknown width never drops the upkeep
            conn.commit()
        finally:
            conn.close()
        assert _rows(postgresql, "SELECT format_type(atttypid, atttypmod) FROM pg_attribute WHERE "
                                 "attrelid = 'documents_dense_v1'::regclass AND attname = 'embedding'")[0][0] == \
            f"halfvec({STUB_DIM})"
        assert "INSERT INTO \"public\".documents_dense_v1" in _rows(
            postgresql, "SELECT prosrc FROM pg_proc WHERE proname = 'documents_lexical_side_rows_v1'")[0][0]
        s = _filled(store, 1, 3)
        _assert_in_sync(postgresql, s._source_id)

    def test_a_lock_not_granted_in_time_skips_the_upkeep_and_the_sweep_makes_it(
        self, store, postgresql, live_dsn, monkeypatch,  # noqa: F811
    ):
        import time as time_module

        s = _filled(store, 1, 3)
        _run(postgresql, "DROP TRIGGER documents_lexical_side_rows_v1 ON documents_lexical")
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
        assert _rows(postgresql, "SELECT count(*) FROM pg_trigger WHERE tgname = 'documents_lexical_side_rows_v1'")[0][0] \
            == 0
        assert not _reads_through(s), "not without its trigger"
        assert pgvector_module.repair_side_schema(connection_string=live_dsn) is True
        assert not _reads_through(s), "nor before the sweep has checked its rows again"
        assert s.backfill_side_rows()["ready"] is True and _reads_through(s)


class TestWhatTheTriggersWrite:
    @pytest.mark.parametrize("missing", ["documents_dense_v1", "documents_layout_v1"])
    def test_a_rewritten_chunk_brings_the_side_row_there_up_to_date_and_writes_the_missing_one(
        self, store, postgresql, missing,
    ):
        """Before the sweep has written a side row: the chunk's next write does."""
        s = _filled(store, 1, 3, ready=False)
        if not _has_halfvec(postgresql):
            pytest.skip("no halfvec before pgvector 0.7")
        chunk = _rows(postgresql, "SELECT min(id) FROM documents WHERE source_id = %s", (s._source_id,))[0][0]
        _run(postgresql, f"DELETE FROM {missing} WHERE id = %s", (chunk,))
        # A new text, vector and document: what both side rows copy.
        s.update_chunk(str(chunk), "a much longer text with many more words than before " * 5, {"doc_id": "doc-7"})
        _assert_in_sync(postgresql, s._source_id)

    def test_an_unchanged_row_is_not_written_again(self, store, postgresql):
        s = _filled(store, 1, 3)
        rows = "SELECT id, xmin::text FROM documents_layout_v1" + (
            " UNION ALL SELECT id, xmin::text FROM documents_dense_v1" if _has_halfvec(postgresql) else ""
        ) + " ORDER BY 1, 2"
        before = _rows(postgresql, rows)
        _run(postgresql, "UPDATE documents_lexical SET version = version, length = length")
        (chunk,) = _rows(postgresql, "SELECT id, text, metadata FROM documents ORDER BY id LIMIT 1")
        s.update_chunk(str(chunk[0]), chunk[1], {k: v for k, v in chunk[2].items() if k != "source_id"})
        _run(postgresql, "UPDATE documents SET metadata = metadata")
        assert _rows(postgresql, rows) == before

    def test_the_document_keys_are_origins_and_follow_a_raw_metadata_edit(self, store, postgresql):
        s = store()
        (chunk,) = s.add_texts(["blank doc_id"], [{"doc_id": " ", "source": "a.md"}])
        # Matched by the SQL rule (the reads' limit counts it), kept by Python's: both kept.
        assert [str(v).replace("-", "") for v in _rows(
            postgresql, "SELECT doc_hash, key_hash FROM documents_layout_v1 WHERE id = %s", (int(chunk),))[0]] == [
            hashlib.md5(b"a.md").hexdigest()] * 2
        _run(postgresql, "UPDATE documents SET metadata = jsonb_set(metadata, '{doc_id}', '\"renamed\"') "
                         "WHERE id = %s", (int(chunk),))
        assert str(_rows(postgresql, "SELECT doc_hash FROM documents_layout_v1 WHERE id = %s", (int(chunk),))[0][0]) \
            .replace("-", "") == hashlib.md5(b"renamed").hexdigest()
        for blank in ("\n", "\x1c", "　 \t"):
            key = pgvector_module.document_key_exact_sql("m")
            assert _rows(postgresql, f"SELECT {key} FROM (SELECT %s::jsonb AS m) s",
                         (json.dumps({"doc_id": blank, "source": "s"}),))[0][0] == \
                document_key({"doc_id": blank, "source": "s"})

    def test_the_refill_keys_a_chunk_by_its_metadata_not_its_index_row(self, store, postgresql):
        """Renamed by hand with the chunk trigger gone: its index row still has the old key."""
        s = _filled(store, 1, 3)
        chunk = _rows(postgresql, "SELECT min(id) FROM documents WHERE source_id = %s", (s._source_id,))[0][0]
        _run(postgresql, "DROP TRIGGER documents_side_rows_v1 ON documents")
        _run(postgresql, "UPDATE documents SET metadata = jsonb_set(metadata, '{doc_id}', '\"new\"') WHERE id = %s",
             (chunk,))
        ensure_vector_schema()
        assert s.backfill_side_rows()["ready"] is True
        assert [row["doc_id"] for row in s.chunks_of_documents(["new"])] == [str(chunk)]
        _same_reads(postgresql, s, ("new", "doc-0"))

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
        assert s.document_first_chunks(["17"])["17"]["metadata"]["title"] == "right"  # the old way
        assert s.mark_side_ready(dense=_has_halfvec(postgresql)) and _reads_through(s)
        assert s.document_first_chunks(["17"])["17"]["metadata"]["title"] == "right"  # through the layout

    def test_metadata_that_is_no_object_reads_without_error(self, store, postgresql):
        s = _filled(store, 1, 4)
        chunk = _rows(postgresql, "SELECT min(id) FROM documents WHERE source_id = %s", (s._source_id,))[0][0]
        _run(postgresql, "UPDATE documents SET metadata = '\"just a string\"'::jsonb WHERE id = %s", (chunk,))
        assert s.metadata_by_ids([chunk]) == {str(chunk): "just a string"}
        for ready in (True, False):
            if not ready:
                _run(postgresql, "DELETE FROM documents_side_ready_v1")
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
        _run(postgresql, "DROP TABLE documents_layout_v1")
        dsn = _role(postgresql, live_dsn, (
            "GRANT USAGE, CREATE ON SCHEMA public TO {role}",
            "CREATE SCHEMA {role} AUTHORIZATION {role}",
            "GRANT SELECT, INSERT, UPDATE, DELETE, REFERENCES, TRIGGER ON documents, documents_lexical TO {role}",
        ))
        assert pgvector_module.repair_side_schema(connection_string=dsn) is True
        assert _rows(postgresql, "SELECT n.nspname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                                 "WHERE c.relname IN ('documents_layout_v1', 'documents_layout_v1_order_idx') "
                                 "ORDER BY c.relname") == [("public",), ("public",)]
        assert s.backfill_side_rows()["ready"] is True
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
        try:
            s = store()
            (chunk,) = s.add_texts(["written with look-alikes about"], [{"doc_id": "doc-0", "ordinal": 1}])
            s.update_chunk(chunk, "written again", {"doc_id": "doc-1", "ordinal": 2})
            assert _rows(postgresql, "SELECT count(*) FROM public.ran_as")[0][0] == 0
            assert _rows(postgresql, "SELECT embedding IS NOT NULL FROM documents_dense_v1 WHERE id = %s",
                         (int(chunk),))[0][0] is True
        finally:
            _drop_pools()

    def test_a_function_made_otherwise_is_made_again(self, store, postgresql, live_dsn):  # noqa: F811
        """Its body alone matching is not enough: it must run as its owner, on the fixed path."""
        store()
        body, config = _rows(postgresql, "SELECT prosrc, proconfig FROM pg_proc "
                                         "WHERE proname = 'documents_lexical_side_rows_v1'")[0]
        assert config == ["search_path=pg_catalog, pg_temp"]
        _run(postgresql, "CREATE OR REPLACE FUNCTION documents_lexical_side_rows_v1() RETURNS trigger "
                         f"LANGUAGE plpgsql AS $fn${body}$fn$")
        _run(postgresql, "GRANT EXECUTE ON FUNCTION documents_lexical_side_rows_v1() TO PUBLIC")
        ensure_vector_schema()
        assert _rows(postgresql, "SELECT prosecdef, proconfig, has_function_privilege('public', p.oid, 'EXECUTE') "
                                 "FROM pg_proc p WHERE proname = 'documents_lexical_side_rows_v1'")[0] == (
            True, ["search_path=pg_catalog, pg_temp"], False,
        )

    def test_a_sweep_role_that_may_not_write_them_skips_quietly(
        self, store, postgresql, live_dsn, monkeypatch, caplog,  # noqa: F811
    ):
        from docsgpt.vectorstore import lexical_backfill

        s = _filled(store, 1, 3, ready=False)
        dsn = _role(postgresql, live_dsn, (
            "GRANT USAGE ON SCHEMA public TO {role}",
            "GRANT SELECT, INSERT, UPDATE, DELETE ON documents, documents_lexical TO {role}",
            f"GRANT SELECT ON {_side_tables_there(postgresql)}, documents_side_ready_v1, docsgpt_vector_meta "
            "TO {role}",
        ))
        monkeypatch.setattr(settings, "PGVECTOR_CONNECTION_STRING", dsn)
        monkeypatch.setattr(pgvector_module, "_SWEEP_SKIP_LOGGED", {})
        caplog.set_level("INFO")
        for _ in range(2):
            report = lexical_backfill.backfill_side_tables()
            assert report == {"sources": [], "pending": 1, "skipped": "privileges"}
        assert caplog.text.count("this role lacks INSERT, UPDATE on documents_layout_v1") == 1, "one line a process"
        assert s.mark_side_ready(dense=_has_halfvec(postgresql))
        assert pgvector_module.compact_side_indexes([s._source_id], connection_string=dsn) is None, "not the owner"
        assert "Rebuilding the side tables' indexes failed" not in caplog.text


class TestDroppedSideTables:
    @pytest.mark.parametrize("table", ["documents_dense_v1", "documents_layout_v1"])
    def test_writes_go_on_while_a_side_table_is_gone_and_its_keyword_index_too(self, store, postgresql, table):
        """Dropped to change the vector width, before the next boot: no chunk or index write fails meanwhile."""
        s = _filled(store, 1, 3)
        if table == "documents_dense_v1":
            _needs_halfvec(postgresql)
        _run(postgresql, f"DROP TABLE {table}")
        assert not _reads_through(s) and not _reads_through(s, "dense")
        (chunk,) = s.add_texts(["written while it is gone"], [{"doc_id": "doc-0", "ordinal": 9}])
        s.update_chunk(chunk, "and edited", {"doc_id": "doc-1", "ordinal": 10})
        assert _rows(postgresql, "SELECT count(*) FROM documents_lexical WHERE source_id = %s",
                     (s._source_id,))[0][0] == 4, "its keyword index row written too"
        assert s.lexical_status().ready
        _same_reads(postgresql, s)
        ensure_vector_schema()
        assert s.backfill_side_rows()["ready"] is True
        _assert_in_sync(postgresql, s._source_id)
        _same_reads(postgresql, s)


class TestRaces:
    def test_an_index_row_written_while_its_vector_is_rewritten_copies_the_new_one(
        self, store, postgresql, live_dsn,  # noqa: F811
    ):
        """Raw SQL, two writers: the index-row trigger waits for the vector's rewrite and copies what it ends as."""
        import threading
        import time as time_module

        import psycopg

        s = _filled(store, 1, 2)
        _needs_halfvec(postgresql)
        chunk = _rows(postgresql, "SELECT min(id) FROM documents WHERE source_id = %s", (s._source_id,))[0][0]
        _run(postgresql, "DELETE FROM documents_lexical WHERE id = %s", (chunk,))
        rewrite = psycopg.connect(live_dsn)
        rewrite.execute("UPDATE documents SET embedding = %s::vector WHERE id = %s",
                        ("[" + ",".join(["-0.5"] * STUB_DIM) + "]", chunk))
        errors = []

        def index_it():
            try:
                with psycopg.connect(live_dsn) as conn:
                    conn.execute("INSERT INTO documents_lexical (id, source_id, doc_key, terms, length, version) "
                                 "VALUES (%s, %s, 'doc-0', 'x'::tsvector, 1, 1)", (chunk, s._source_id))
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(exc)

        writer = threading.Thread(target=index_it)
        writer.start()
        time_module.sleep(0.5)  # it waits on the rewrite's row lock
        rewrite.commit()
        rewrite.close()
        writer.join(timeout=10)
        assert not errors and not writer.is_alive()
        _assert_in_sync(postgresql, s._source_id)


class TestPassesThatMeetWrites:
    """A pass never goes past a row it could not write, and never marks a mode it did not check (review repros)."""

    @pytest.mark.parametrize("holder", [
        "UPDATE documents SET text = text || ' edited' WHERE id = %s",  # a text-only edit: no trigger fires
        "SELECT 1 FROM documents WHERE id = %s FOR UPDATE",  # index_lexical_batch's lock
    ])
    def test_a_row_held_by_a_write_stops_the_pass_there_and_it_goes_on_later(
        self, store, postgresql, live_dsn, monkeypatch, holder,  # noqa: F811
    ):
        import psycopg

        monkeypatch.setattr(pgvector_module, "SIDE_LOCK_TIMEOUT", "200ms")
        s = _filled(store, 2, 6, ready=False)
        _run(postgresql, "DELETE FROM documents_layout_v1 WHERE source_id = %s", (s._source_id,))
        held = _rows(postgresql, "SELECT min(id) FROM documents WHERE source_id = %s", (s._source_id,))[0][0]
        other = psycopg.connect(live_dsn)
        try:
            other.execute(holder, (held,))
            done = s.backfill_side_rows()
            assert done["busy"] is True and done["ready"] is False
            assert not _reads_through(s)
            _same_reads(postgresql, s)
        finally:
            other.rollback()
            other.close()
        assert s.backfill_side_rows()["ready"] is True
        _assert_in_sync(postgresql, s._source_id)
        _same_reads(postgresql, s)

    def test_a_dense_row_left_stale_is_put_right_when_its_chunk_moves_in(self, store, postgresql, monkeypatch):
        """Another source's chunk, its vector rewritten while the chunk trigger was off, moved in mid-pass."""
        _needs_halfvec(postgresql)
        monkeypatch.setattr(pgvector_module, "SIDE_SCAN_WINDOW", 4)
        s = _filled(store, 2, 6, ready=False)
        t = store()
        (moved,) = t.add_texts(["moved chunk"], [{"doc_id": "doc-0", "ordinal": 0}])
        query = s._embedding.embed_query("impact energy")
        vector = "[" + ",".join(repr(float(x)) for x in query) + "]"
        _run(postgresql, "ALTER TABLE documents DISABLE TRIGGER documents_side_rows_v1")
        _run(postgresql, "UPDATE documents SET embedding = %s::vector WHERE id = %s", (vector, int(moved)))
        _run(postgresql, "ALTER TABLE documents ENABLE TRIGGER documents_side_rows_v1")
        assert s.backfill_side_rows(budget=4)["ready"] is False
        _run(postgresql, "UPDATE documents SET source_id = %s WHERE id = %s", (s._source_id, int(moved)))
        _run(postgresql, "UPDATE documents_lexical SET source_id = %s WHERE id = %s", (s._source_id, int(moved)))
        # The index-row trigger, moving the row, wrote the vector it read too: right before any pass gets to it.
        assert int(moved) not in _out_of_sync(postgresql, s._source_id)[1]
        assert s.backfill_side_rows()["ready"] is True
        _assert_in_sync(postgresql, s._source_id)
        half = s.lexical_dense(query, 1, ["doc-0", "doc-1"], lean=True)
        assert [(h.doc_id, score) for h, score in half] == _reference(postgresql, s, query, 1, ["doc-0", "doc-1"])

    @pytest.mark.parametrize("chunk_id", [-1, -5, -2147483648])
    def test_a_chunk_of_a_negative_id_is_gone_through_too(self, store, postgresql, monkeypatch, chunk_id):
        """A serial key takes an explicit id below zero; the plain reads see it, so the pass does."""
        monkeypatch.setattr(pgvector_module, "SIDE_SCAN_WINDOW", 4)
        s = _filled(store, 1, 6, ready=False)
        _run(postgresql, "ALTER TABLE documents DISABLE TRIGGER documents_side_rows_v1")
        _run(postgresql, "INSERT INTO documents (id, source_id, text, metadata, embedding) SELECT %s, source_id, "
                         "'early chunk', metadata || '{\"ordinal\": -1}', embedding FROM documents "
                         "WHERE source_id = %s ORDER BY id LIMIT 1", (chunk_id, s._source_id))
        _run(postgresql, "ALTER TABLE documents ENABLE TRIGGER documents_side_rows_v1")
        assert _rows(postgresql, "SELECT count(*) FROM documents_layout_v1 WHERE id = %s", (chunk_id,))[0][0] == 0
        done = s.backfill_side_rows()
        assert done["ready"] is True and done["scanned"] == 7
        assert _rows(postgresql, "SELECT count(*) FROM documents_layout_v1 WHERE id = %s", (chunk_id,))[0][0] == 1
        _assert_in_sync(postgresql, s._source_id)
        _same_reads(postgresql, s, ["doc-0"])

    def test_a_pass_begun_without_the_half_precision_rows_begins_again_with_them(
        self, store, postgresql, monkeypatch,
    ):
        """Begun by a role that may not keep them, ended by one that may (a grant in between)."""
        _needs_halfvec(postgresql)
        monkeypatch.setattr(pgvector_module, "SIDE_SCAN_WINDOW", 4)
        s = _filled(store, 1, 10, ready=False)
        _run(postgresql, "DELETE FROM documents_dense_v1 WHERE source_id = %s", (s._source_id,))
        assert s.backfill_side_rows(budget=4, dense=False)["ready"] is False
        done = s.backfill_side_rows(dense=True)
        assert done["scanned"] == 10 and done["dense"] == 10 and done["ready"] is True, "the whole source again"
        assert _reads_through(s, "dense")
        _assert_in_sync(postgresql, s._source_id)

    def test_a_pass_costs_the_sources_own_chunks_wherever_they_are(self, store, postgresql, monkeypatch):
        """Chunks added a few at a time between other sources' (an incremental sync): ids spread over the table."""
        monkeypatch.setattr(pgvector_module, "SIDE_SCAN_WINDOW", 4)
        spread, others = store(), store()
        for n in range(5):
            spread.add_texts([f"spread {n}"], [{"doc_id": "doc-0", "ordinal": n}])
            others.add_texts([f"other {n}"] * 20, [{"doc_id": "doc-0", "ordinal": n}] * 20)
        _run(postgresql, "DELETE FROM documents_layout_v1 WHERE source_id = %s", (spread._source_id,))
        done = spread.backfill_side_rows()
        assert done["scanned"] == 5 and done["layout"] == 5 and done["ready"] is True
        _same_reads(postgresql, spread, ["doc-0"])


class TestSameAsOriginOnAReadySource:
    """What origin/main's read gives, through the side tables of a source marked ready (review repros)."""

    def test_a_whitespace_doc_id_is_matched_and_kept_as_origin_does(self, store, postgresql):
        s = store()
        s.add_texts(["a", "b", "c", "d"], [
            {"doc_id": "\n", "source": "doc-0", "ordinal": 0},
            {"doc_id": "doc-0", "ordinal": 1},
            {"doc_id": "doc-0", "ordinal": 2},
            {"doc_id": "\t", "source": "doc-1", "ordinal": 3},
        ])
        before = s.chunks_of_documents(["doc-0", "\n", "doc-1"])
        assert s.mark_side_ready(dense=_has_halfvec(postgresql)) and _reads_through(s)
        assert s.chunks_of_documents(["doc-0", "\n", "doc-1"]) == before
        for keys in (["doc-0"], ["doc-0", "\n"], ["\t", "doc-1"], ["doc-1"]):
            for limit in (5000, 1, 2):
                _same_reads(postgresql, s, keys, limit)

    def test_a_numeric_source_counts_toward_the_limit_as_origin_counts_it(self, store, postgresql):
        s = store()
        s.add_texts(["by number", "by text", "after"], [
            {"source": 17, "ordinal": 0}, {"source": "17", "ordinal": 1}, {"source": "17", "ordinal": 2},
        ])
        before = s.chunks_of_documents(["17"], limit=2)
        assert s.mark_side_ready(dense=_has_halfvec(postgresql)) and _reads_through(s)
        assert s.chunks_of_documents(["17"], limit=2) == before
        for limit in (1, 2, 3):
            _same_reads(postgresql, s, ["17"], limit)

    def test_an_ordinal_rewritten_from_3_0_to_3_is_written(self, store, postgresql):
        """Equal numbers, not the same ordinal to the excerpt code, which places only a JSON integer.

        The metadata is rewritten with nothing else changed: jsonb's ``=``
        takes the two for one value, so only the text comparison writes it.
        """
        s = store()
        a, _ = s.add_texts(["first", "second"], [{"doc_id": "d", "ordinal": 3.0}, {"doc_id": "d", "ordinal": 1}])
        assert s.mark_side_ready(dense=_has_halfvec(postgresql)) and _reads_through(s)
        before = _rows(postgresql, "SELECT metadata FROM documents WHERE id = %s", (int(a),))[0][0]
        _run(postgresql, "UPDATE documents SET metadata = jsonb_set(metadata, '{ordinal}', '3') WHERE id = %s",
             (int(a),))
        after = _rows(postgresql, "SELECT metadata, metadata = %s::jsonb FROM documents WHERE id = %s",
                      (json.dumps(before), int(a)))[0]
        assert after[0] == {**before, "ordinal": 3} and after[1] is True  # jsonb calls them equal
        assert _rows(postgresql, "SELECT ordinal::text FROM documents_layout_v1 WHERE id = %s", (int(a),)) == [("3",)]
        _assert_in_sync(postgresql, s._source_id)
        assert _reads_through(s)
        _same_reads(postgresql, s, ["d"])
        # The sweep's check tells them apart too.
        _run(postgresql, "UPDATE documents_layout_v1 SET ordinal = 3.0 WHERE id = %s", (int(a),))
        assert not s.mark_side_ready(dense=_has_halfvec(postgresql))
        assert s.backfill_side_rows()["layout"] == 1
        _same_reads(postgresql, s, ["d"])

    @pytest.mark.parametrize("rewrite", [
        "jsonb_set(metadata, '{doc_id}', '\"doc-9\"')",  # renamed: a key no index row has
        "jsonb_set(metadata, '{doc_id}', '\"doc-1\"')",  # moved into another document
        "jsonb_set(metadata, '{doc_id}', '\" \"')",  # blank: falls back to its source, or ''
    ])
    def test_a_lean_read_gives_a_raw_rewrites_document_key_as_the_full_read_does(self, store, postgresql, rewrite):
        """The index row keeps the key it was written with; the hit's key is the chunk's now, as origin's."""
        s = _filled(store, 2, 6)
        moved = _rows(postgresql, "SELECT id FROM documents WHERE source_id = %s AND metadata->>'doc_id' = 'doc-0' "
                                  "ORDER BY id LIMIT 2", (s._source_id,))
        for (row_id,) in moved:
            _run(postgresql, f"UPDATE documents SET metadata = {rewrite} WHERE id = %s", (row_id,))
        assert _rows(postgresql, "SELECT count(*) FROM documents_lexical WHERE doc_key = 'doc-0' AND id = ANY(%s)",
                     ([row_id for (row_id,) in moved],))[0][0] == 2, "the index rows keep the old key"
        keys = ["doc-0", "doc-1"]

        def hits(found):
            return [(doc.doc_id, document_key(doc.metadata), round(score, 6)) for doc, score in found]

        full = hits(s.lexical_rank({"impact": 1.0}, ["impact"], 50, 5.0, doc_keys=keys))
        assert any(doc_id == str(row_id) for (row_id,) in moved for doc_id, _, _ in full)
        for lean in ("key", "meta"):
            assert hits(s.lexical_rank({"impact": 1.0}, ["impact"], 50, 5.0, doc_keys=keys, lean=lean)) == full
            assert hits(s.lexical_rank({"impact": 1.0}, ["impact"], 50, 5.0, lean=lean)) == \
                hits(s.lexical_rank({"impact": 1.0}, ["impact"], 50, 5.0))
        vector = s._embedding.embed_query("impact energy")
        full = hits(s.lexical_dense(vector, 50, keys, lean=False))
        assert _reads_through(s, "dense") is _has_halfvec(postgresql)
        assert hits(s.lexical_dense(vector, 50, keys, lean=True)) == full
        _run(postgresql, "UPDATE documents_side_ready_v1 SET dense = false WHERE source_id = %s", (s._source_id,))
        assert hits(s.lexical_dense(vector, 50, keys, lean=True)) == full, "and through the full vectors"

    def test_a_raw_rewrite_of_equal_numbers_as_floats_is_written(self, store, postgresql):
        """The review's repro: ordinal and offsets rewritten as ``3.0``/``0.0``, by a writer that knows nothing."""
        s = store()
        a, _ = s.add_texts(["first chunk text", "second chunk text"],
                           [{"doc_id": "d", "ordinal": 3, "char_start": 0, "char_end": 16},
                            {"doc_id": "d", "ordinal": 1, "char_start": 16, "char_end": 33}])
        assert s.mark_side_ready(dense=_has_halfvec(postgresql)) and _reads_through(s)
        _run(postgresql, "UPDATE documents SET metadata = metadata || '{\"ordinal\": 3.0, \"char_start\": 0.0}'::jsonb "
                         "WHERE id = %s", (int(a),))
        assert _rows(postgresql, "SELECT ordinal::text FROM documents_layout_v1 WHERE id = %s",
                     (int(a),)) == [("3.0",)]
        _assert_in_sync(postgresql, s._source_id)
        assert _reads_through(s)
        _same_reads(postgresql, s, ["d"])

    def test_a_numeric_source_rewritten_from_17_to_17_0_moves_the_document_key(self, store, postgresql):
        """``"source": 17`` and ``17.0`` are one jsonb value but two document keys (``"17"``, ``"17.0"``)."""
        s = store()
        a, _ = s.add_texts(["first chunk text", "second chunk text"],
                           [{"source": 17, "ordinal": 0}, {"source": 17, "ordinal": 1}])
        assert s.mark_side_ready(dense=_has_halfvec(postgresql)) and _reads_through(s)
        _run(postgresql, "UPDATE documents SET metadata = jsonb_set(metadata, '{source}', '17.0') WHERE id = %s",
             (int(a),))
        _assert_in_sync(postgresql, s._source_id)
        assert _reads_through(s)
        assert _rows(postgresql, "SELECT doc_hash = md5('17.0')::uuid FROM documents_layout_v1 WHERE id = %s",
                     (int(a),)) == [(True,)]
        _same_reads(postgresql, s, ["17", "17.0"])

    def test_a_side_row_of_a_chunk_moved_to_another_source_keeps_the_first_unready(
        self, store, postgresql, live_dsn,  # noqa: F811
    ):
        """Moved while the trigger was gone: the row still says the first source, wherever it was checked from."""
        s1, s2 = _filled(store, 2, 6), _filled(store, 2, 6)
        chunk = _rows(postgresql, "SELECT min(id) FROM documents WHERE source_id = %s", (s1._source_id,))[0][0]
        _run(postgresql, "DROP TRIGGER documents_side_rows_v1 ON documents")
        _run(postgresql, "UPDATE documents SET source_id = %s WHERE id = %s", (s2._source_id, chunk))
        assert pgvector_module.repair_side_schema(connection_string=live_dsn) is True
        assert not s1.mark_side_ready(dense=_has_halfvec(postgresql)), "a row tagged with it is another's chunk"
        assert s1.backfill_side_rows()["ready"] is True  # its pass rewrites that row from its chunk
        assert _rows(postgresql, "SELECT source_id FROM documents_layout_v1 WHERE id = %s", (chunk,))[0][0] == \
            s2._source_id
        _same_reads(postgresql, s1)
        assert s2.backfill_side_rows()["ready"] is True
        _same_reads(postgresql, s2)

    def test_the_reads_keep_only_the_sources_own_chunks(self, store, postgresql):
        """A guard: a layout row the check would never pass, put in by hand, is not read as the source's."""
        s1, s2 = _filled(store, 1, 4), _filled(store, 1, 4)
        chunk = _rows(postgresql, "SELECT min(id) FROM documents WHERE source_id = %s", (s2._source_id,))[0][0]
        _run(postgresql, "UPDATE documents_layout_v1 SET source_id = %s WHERE id = %s", (s1._source_id, chunk))
        assert _reads_through(s1)
        assert str(chunk) not in [row["doc_id"] for row in s1.chunks_of_documents(["doc-0"])]

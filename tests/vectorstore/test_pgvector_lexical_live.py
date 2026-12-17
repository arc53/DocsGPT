"""Live pgvector: the word-rarity index beside the vectors, kept in step by every write path.

Runs against the ephemeral pytest-postgresql cluster with the 8-dimension stub
embeddings of ``test_pgvector_live_schema``; skips when the cluster has no
pgvector build.
"""

from __future__ import annotations

import time
import uuid

import pytest

from docsgpt.retriever.lexical_rank import analyse_query, rank_source
from docsgpt.storage.db.bootstrap import ensure_vector_schema
from docsgpt.vectorstore import pgvector as pgvector_module
from docsgpt.vectorstore.lexical import LEXICAL_VERSION
from docsgpt.vectorstore.lexical_backfill import index_source
from docsgpt.vectorstore.pgvector import PGVectorStore, lexical_pending_sources
from tests.retriever import lexical_fakes
from tests.vectorstore.test_pgvector_live_schema import (  # noqa: F401 - fixtures
    _close_pools,
    live_dsn,
    stub_embeddings,
)

pytestmark = [pytest.mark.integration, pytest.mark.fresh_db, pytest.mark.usefixtures("requires_pgvector")]


@pytest.fixture(autouse=True)
def _no_cache(monkeypatch):
    """Read the index status and frequencies from the database every time."""
    monkeypatch.setattr(pgvector_module, "_redis", lambda: None)


@pytest.fixture
def store(live_dsn, stub_embeddings):  # noqa: F811
    ensure_vector_schema()
    made = []

    def build(source_id=None):
        instance = PGVectorStore(source_id=source_id or str(uuid.uuid4()), connection_string=live_dsn)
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


def _corpus(products=12):
    """Reports per product: the code in the file name only, the facts in the text."""
    texts, metas = [], []
    for n in range(products):
        code = f"RIDR{n}0FL28CWP"
        doc = str(uuid.uuid5(uuid.NAMESPACE_URL, code))
        for part, text in enumerate([
            "Overview of the camera housing, installation and general test conditions.",
            f"Clause 4.2 impact energy {n + 5} joules, IK10 result pass, sample {n}.",
            "Ingress protection: water jets, dust chamber, result pass.",
            f"MTBF prediction {1000 * (n + 1)} hours, failure rate per million hours.",
        ]):
            texts.append(text)
            metas.append({"doc_id": doc, "title": f"Matrix_{code}_IK10_Report", "ordinal": part})
    return texts, metas


class TestSchema:
    def test_the_index_table_and_its_indexes_exist_and_are_valid(self, store, postgresql):
        store()
        rows = _rows(
            postgresql,
            "SELECT c.relname, i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE i.indrelid = 'documents_lexical'::regclass",
        )
        assert {name for name, _ in rows} >= {
            "documents_lexical_pkey", "documents_lexical_terms_idx", "documents_lexical_source_doc_idx",
        }
        assert all(valid for _, valid in rows)


class TestWritePaths:
    def test_add_texts_indexes_every_chunk_with_its_names(self, store, postgresql):
        s = store()
        ids = s.add_texts(["Impact test IK10 pass"], [{"doc_id": "d", "title": "RIDR20FL28CWP Report"}])
        (row,) = _rows(postgresql, "SELECT id, source_id, doc_key, terms::text, version FROM documents_lexical")
        assert row[0] == int(ids[0]) and row[1] == s._source_id and row[2] == "d" and row[4] == LEXICAL_VERSION
        assert "'ridr20fl28cwp':1A" in row[3] and "'impact'" in row[3]
        assert s.lexical_status().ready

    def test_add_chunk_update_chunk_and_metadata_rewrites_stay_in_step(self, store, postgresql):
        s = store()
        chunk_id = s.add_chunk("alpha text", {"doc_id": "d", "title": "First"})
        s.update_chunk(chunk_id, "beta text", {"doc_id": "d", "title": "First"})
        assert "'beta'" in _rows(postgresql, "SELECT terms::text FROM documents_lexical")[0][0]
        s.update_chunks_metadata({chunk_id: {"doc_id": "d2", "title": "Renamed"}})
        terms, key = _rows(postgresql, "SELECT terms::text, doc_key FROM documents_lexical")[0]
        assert "'renamed':1A" in terms and key == "d2"

    def test_deletes_cascade(self, store, postgresql):
        s = store()
        ids = s.add_texts(["one", "two", "three"], [{"source": "a"}, {"source": "a"}, {"source": "b"}])
        s.delete_chunk(ids[0])
        s.delete_chunks_by_source_path("b")
        assert _rows(postgresql, "SELECT count(*) FROM documents_lexical")[0][0] == 1
        s.delete_index()
        assert _rows(postgresql, "SELECT count(*) FROM documents_lexical")[0][0] == 0

    def test_a_staged_rebuild_moves_its_rows(self, store, postgresql):
        live_id = str(uuid.uuid4())
        live, staged = store(live_id), store(f"{live_id}:staging")
        live.add_texts(["old chunk"], [{"source": "a"}])
        staged.add_texts(["new chunk one", "new chunk two"], [{"source": "a"}, {"source": "a"}])
        assert live.promote_staged(f"{live_id}:staging", expected=2) == 2
        rows = _rows(postgresql, "SELECT source_id, count(*) FROM documents_lexical GROUP BY source_id")
        assert rows == [(live_id, 2)]
        assert live.lexical_status().ready

    def test_an_oversized_chunk_is_indexed(self, store, postgresql):
        s = store()
        text = " ".join(f"term{n}x" for n in range(60_000))
        s.add_texts([text], [{"source": "big"}])
        size, length = _rows(postgresql, "SELECT pg_column_size(terms), length FROM documents_lexical")[0]
        assert size < 1_000_000 and length > 0

    def test_a_missing_index_table_never_fails_a_chunk_write(self, store, postgresql):
        s = store()
        s._ensure_schema_once()  # so the write below doesn't create the table again
        postgresql.rollback()
        with postgresql.cursor() as cursor:
            # Its side tables reference it; they lose only that constraint.
            cursor.execute("DROP TABLE documents_lexical CASCADE")
        postgresql.commit()
        assert s.add_texts(["still written"], [{"source": "a"}])
        assert _rows(postgresql, "SELECT count(*) FROM documents")[0][0] == 1
        assert _rows(postgresql, "SELECT to_regclass('documents_lexical')")[0][0] is None
        # A document is still read whole, by its metadata.
        assert [chunk["text"] for chunk in s.chunks_of_documents(["a"])] == ["still written"]
        with pytest.raises(RuntimeError, match="does not exist yet"):
            lexical_pending_sources(connection_string=s._connection_string)


class TestBackfill:
    def test_unindexed_chunks_are_indexed_once(self, store, postgresql):
        s = store()
        texts, metas = _corpus(3)
        s.add_texts(texts, metas)
        postgresql.rollback()
        with postgresql.cursor() as cursor:
            cursor.execute("DELETE FROM documents_lexical WHERE id IN (SELECT id FROM documents_lexical LIMIT 5)")
            cursor.execute(
                "UPDATE documents_lexical SET version = 0 WHERE id IN (SELECT id FROM documents_lexical LIMIT 2)"
            )
        postgresql.commit()
        assert not s.lexical_status().ready
        assert lexical_pending_sources(connection_string=s._connection_string) == {s._source_id: 7}

        with pytest.MonkeyPatch.context() as patcher:
            patcher.setattr(
                "docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore",
                lambda *args, **kwargs: PGVectorStore(source_id=s._source_id, connection_string=s._connection_string),
            )
            first = index_source(s._source_id, batch_size=3)
            second = index_source(s._source_id, batch_size=3)
        assert first["indexed"] == 7 and first["done"]
        assert second["indexed"] == 0 and second["done"]
        assert s.lexical_status().ready
        assert lexical_pending_sources(connection_string=s._connection_string) == {}


class TestRanking:
    def test_frequencies_and_status(self, store):
        s = store()
        texts, metas = _corpus(4)
        s.add_texts(texts, metas)
        status = s.lexical_status()
        assert status.chunks == status.indexed == 16 and status.avg_length > 0
        assert s.lexical_df(["ridr20fl28cwp", "impact", "nothing"], status.chunks) == {
            "ridr20fl28cwp": 4, "impact": 4, "nothing": 0,
        }

    def test_the_sql_ranking_agrees_with_reference_bm25(self, store):
        s = store()
        texts, metas = _corpus(12)
        s.add_texts(texts, metas)
        reference = lexical_fakes.FakeLexicalStore(list(zip(texts, metas)))
        question = "impact energy joules RIDR50FL28CWP result"
        status = s.lexical_status()
        analysis = analyse_query(question, status, s.lexical_df)
        live = s.lexical_rank(analysis.idf, analysis.selective, 8, status.avg_length)
        ref = reference.lexical_rank(analysis.idf, analysis.selective, 8, reference.lexical_status().avg_length)
        assert live[0][0].page_content == ref[0][0].page_content
        overlap = {doc.page_content for doc, _ in live} & {doc.page_content for doc, _ in ref}
        assert len(overlap) >= 7

    def test_rank_source_on_pgvector_finds_the_named_report(self, store, stub_embeddings, monkeypatch):  # noqa: F811
        # The schema stub gives every chunk the same cosine similarity. Give
        # the dense part of hybrid ranking a signal independent of row order.
        monkeypatch.setattr(lexical_fakes, "DIM", stub_embeddings.dimension)
        monkeypatch.setattr(stub_embeddings, "embed_query", lexical_fakes.embed)
        monkeypatch.setattr(stub_embeddings, "embed_documents", lambda texts: [lexical_fakes.embed(t) for t in texts])
        s = store()
        texts, metas = _corpus(12)
        s.add_texts(texts, metas)
        hits, report = rank_source(s, "What is the impact energy of RIDR70FL28CWP?")
        assert hits[0][0].metadata["title"] == "Matrix_RIDR70FL28CWP_IK10_Report"
        assert "joules" in hits[0][0].page_content
        assert report.documents[0] == metas[28]["doc_id"]

    def test_scoped_lists_and_document_reads(self, store):
        s = store()
        texts, metas = _corpus(3)
        s.add_texts(texts, metas)
        doc = metas[4]["doc_id"]
        scoped = s.lexical_rank({"impact": 1.0}, ["impact"], 10, 5.0, doc_ids=[doc])
        assert [hit.metadata["doc_id"] for hit, _ in scoped] == [doc]
        assert s.lexical_rank({"impact": 1.0}, ["impact"], 10, 5.0, doc_keys=[]) == []
        nearest = s.lexical_dense([1.0] + [0.0] * 7, 10, [doc])
        assert len(nearest) == 4 and {hit.metadata["doc_id"] for hit, _ in nearest} == {doc}
        chunks = s.chunks_of_documents([doc])
        assert [chunk["metadata"]["ordinal"] for chunk in chunks] == [0, 1, 2, 3]


def test_index_write_cost_per_thousand_chunks(store, capsys):
    """The index rides on every chunk write; print its cost per 1,000 chunks (shown with ``-s``)."""
    texts = [
        "Clause 4.2 impact energy 20 joules, IK10 result pass. " * 6 + f"Sample {n}." for n in range(1000)
    ]
    metas = [{"doc_id": f"d{n // 50}", "title": f"Matrix_RIDR{n // 50}0FL28CWP_IK10_Report"} for n in range(1000)]
    with_index = store()
    started = time.perf_counter()
    with_index.add_texts(texts, metas)
    indexed = time.perf_counter() - started

    without_index = store()
    without_index._write_lexical = lambda cursor, rows: True
    started = time.perf_counter()
    without_index.add_texts(texts, metas)
    plain = time.perf_counter() - started
    with capsys.disabled():
        print(f"\nlexical index write cost: {1000 * (indexed - plain):.0f} ms per 1,000 chunks "
              f"({1000 * indexed:.0f} ms with, {1000 * plain:.0f} ms without)")
    assert with_index.lexical_status().ready


def test_a_partly_indexed_document_is_read_whole(store, postgresql):
    s = store()
    s.add_texts(["first part", "second part"], [{"doc_id": "d", "title": "T"}, {"doc_id": "d", "title": "T"}])
    s.add_texts(["blank id"], [{"doc_id": " ", "source": "x.md"}])
    postgresql.rollback()
    with postgresql.cursor() as cursor:
        cursor.execute("DELETE FROM documents_lexical WHERE id = (SELECT max(id) FROM documents_lexical)")
    postgresql.commit()
    assert [chunk["text"] for chunk in s.chunks_of_documents(["d"])] == ["first part", "second part"]
    assert [chunk["text"] for chunk in s.chunks_of_documents(["x.md"])] == ["blank id"]


def test_a_failed_index_rewrite_drops_the_old_row(store, postgresql):
    s = store()
    (chunk_id,) = s.add_texts(["alpha"], [{"doc_id": "d"}])
    original = s._lexical_statement

    def refuse_the_upsert(cursor, sql, params, many=False):
        # The upsert (run per row) fails as a refused statement does; the cleanup runs for real.
        return False if many else original(cursor, sql, params, many)

    s._lexical_statement = refuse_the_upsert
    s.update_chunk(chunk_id, "beta", {"doc_id": "d"})
    assert _rows(postgresql, "SELECT count(*) FROM documents_lexical")[0][0] == 0
    assert not s.lexical_status().ready


def test_the_status_cache_follows_committed_writes(store, monkeypatch):
    class _Redis(dict):
        def mget(self, keys):
            return [self.get(key) for key in keys]

        def pipeline(self):
            redis = self

            class _Pipe:
                def set(self, key, value, ex=None):
                    redis[key] = value

                def execute(self):
                    pass

            return _Pipe()

        def incr(self, key):
            self[key] = str(int(self.get(key, 0)) + 1)

    redis = _Redis()
    monkeypatch.setattr(pgvector_module, "_redis", lambda: redis)
    s = store()
    s.add_texts(["one"], [{"source": "a"}])
    assert s.lexical_status().chunks == 1
    s.add_texts(["two"], [{"source": "a"}])
    assert s.lexical_status().chunks == 2
    assert s.lexical_df(["two"], 2) == {"two": 1}
    s.update_chunks_metadata({s.get_chunks()[1]["doc_id"]: {"source": "a", "title": "Renamed two"}})
    assert s.lexical_df(["renamed"], 2) == {"renamed": 1}


def test_the_document_key_index_is_built_concurrently_and_reads_the_same_rows(store, postgresql, live_dsn):  # noqa: F811
    index = "documents_source_doc_key_idx"
    valid = f"SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass('{index}')"
    # The boot hook built it on the empty table.
    s = store()
    assert _rows(postgresql, valid) == [(True,)]
    s.add_texts(
        ["one", "two", "three", "four", "other"],
        [
            {"doc_id": "d", "ordinal": 1}, {"doc_id": "d", "ordinal": 0}, {"doc_id": " ", "source": "x.md"},
            {"source": "https://example.com/" + "long/" * 200 + "page"}, {"doc_id": "e"},
        ],
    )
    keys = ["d", "x.md", "https://example.com/" + "long/" * 200 + "page"]
    # A table filled before the index, as on an install from before it.
    postgresql.rollback()
    with postgresql.cursor() as cursor:
        cursor.execute(f"DROP INDEX {index}")
    postgresql.commit()
    without = s.chunks_of_documents(keys)
    assert [chunk["text"] for chunk in without] == ["two", "one", "three", "four"]

    assert pgvector_module.ensure_document_key_index(connection_string=live_dsn) == "built"
    assert _rows(postgresql, valid) == [(True,)]
    assert s.chunks_of_documents(keys) == without
    assert pgvector_module.ensure_document_key_index(connection_string=live_dsn) == "present"

    key = pgvector_module.document_key_sql("metadata")
    postgresql.rollback()
    with postgresql.cursor() as cursor:
        cursor.execute("SET enable_seqscan = off")
        cursor.execute(
            f"EXPLAIN SELECT id FROM documents WHERE source_id = %s AND md5({key}) = ANY(%s) AND {key} = ANY(%s)",
            (s._source_id, pgvector_module._md5_keys(["d"]), ["d"]),
        )
        plan = "\n".join(row[0] for row in cursor.fetchall())
    postgresql.rollback()
    assert index in plan


def test_schema_setup_does_not_wait_for_a_concurrent_index_build(store, live_dsn):  # noqa: F811
    import psycopg

    store().add_texts(["one"], [{"doc_id": "d"}])
    with psycopg.connect(live_dsn) as holder, psycopg.connect(live_dsn) as conn:
        # The lock CREATE INDEX CONCURRENTLY holds on the table for its whole build.
        holder.execute("LOCK TABLE documents IN SHARE UPDATE EXCLUSIVE MODE")
        conn.execute("SET lock_timeout = '2s'")
        PGVectorStore.create_schema(conn, dimension=8)
        conn.commit()
        holder.rollback()


def _drop_document_key_index(conn):
    conn.rollback()
    with conn.cursor() as cursor:
        cursor.execute("DROP INDEX documents_source_doc_key_idx")
    conn.commit()


_VALID = "SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass('documents_source_doc_key_idx')"


def test_an_invalid_document_key_index_is_rebuilt(store, postgresql, live_dsn):  # noqa: F811
    store().add_texts(["one"], [{"doc_id": "d"}])
    postgresql.rollback()
    with postgresql.cursor() as cursor:
        # What a concurrent build that failed leaves behind.
        cursor.execute(
            "UPDATE pg_index SET indisvalid = false WHERE indexrelid = 'documents_source_doc_key_idx'::regclass"
        )
    postgresql.commit()
    assert pgvector_module.ensure_document_key_index(connection_string=live_dsn) == "rebuilt"
    assert _rows(postgresql, _VALID) == [(True,)]
    # No session state left behind: nothing a transaction pooler could strand on a server connection.
    assert _rows(postgresql, "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'") == [(0,)]


def test_a_build_in_progress_on_another_connection_is_left_to_finish(store, postgresql, live_dsn):  # noqa: F811
    import threading

    import psycopg

    store().add_texts(["one", "two"], [{"doc_id": "d"}, {"doc_id": "e"}])
    _drop_document_key_index(postgresql)
    sql = pgvector_module.document_key_index_sql("documents", "metadata", concurrently=True)
    errors = []
    with psycopg.connect(live_dsn) as writer, psycopg.connect(live_dsn, autocommit=True) as watcher:
        # An open write holds the other build in its "waiting for writers" phase, its index invalid.
        writer.execute("UPDATE documents SET text = text WHERE id = (SELECT min(id) FROM documents)")

        def build():
            try:
                with psycopg.connect(live_dsn, autocommit=True) as conn:
                    conn.execute(sql)
            except Exception as exc:  # noqa: BLE001 - reported below
                errors.append(exc)

        other = threading.Thread(target=build)
        other.start()
        deadline = time.monotonic() + 10
        while not watcher.execute(_VALID).fetchall() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert watcher.execute(_VALID).fetchall() == [(False,)]

        # Without a Redis lock, the other build's invalid index is not taken for a failed one.
        assert pgvector_module.ensure_document_key_index(connection_string=live_dsn) == "locked"
        writer.rollback()
        other.join(timeout=30)
        assert not other.is_alive() and errors == []
        assert watcher.execute(_VALID).fetchall() == [(True,)]
    assert pgvector_module.ensure_document_key_index(connection_string=live_dsn) == "present"

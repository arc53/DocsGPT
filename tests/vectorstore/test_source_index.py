"""Per-source HNSW indexes and the sweep phases that keep the side tables, on mocked connections."""

from unittest.mock import MagicMock, patch

import pytest

from docsgpt.vectorstore import lexical_backfill, source_index
from docsgpt.vectorstore.index_lock import SourceBusy

pytestmark = pytest.mark.unit

DSN = "postgresql://u:p@h/db"


def _render(statement) -> str:
    """A statement as text: a ``psycopg.sql`` composition rendered without a connection."""
    from psycopg import sql

    if isinstance(statement, sql.Composed):
        return "".join(_render(part) for part in statement)
    if isinstance(statement, sql.SQL):
        return statement._obj
    if isinstance(statement, sql.Identifier):
        return ".".join(f'"{name}"' for name in statement._obj)
    if isinstance(statement, sql.Literal):
        value = statement._obj
        return f"'{value}'" if isinstance(value, str) else str(value)
    return str(statement)


class _Cursor:
    """Answers each statement by the first rule whose text it contains, and records what ran."""

    def __init__(self, rules):
        self.rules = rules
        self.executed = []
        self._last = None

    def execute(self, sql, params=None):
        text = _render(sql)
        self.executed.append(text)
        self._last = next((answer for needle, answer in self.rules if needle in text), None)

    def fetchone(self):
        return self._last[0] if self._last else None

    def fetchall(self):
        return list(self._last or [])

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _connect(rules):
    cursor = _Cursor(rules)
    conn = MagicMock()
    conn.cursor.return_value = cursor
    psycopg = MagicMock()
    psycopg.connect.return_value.__enter__.return_value = conn
    return psycopg, conn, cursor


def _rules(indexes=(), counts=(), building=False, memory_mb=64.0, search=("200", "strict_order")):
    return [
        ("current_setting('hnsw.ef_search', true)", [search]),
        ("to_regclass(%s) IS NOT NULL, EXISTS", [(True, True)]),
        ("FROM pg_index i JOIN pg_class c", list(indexes)),
        ("GROUP BY source_id", list(counts)),
        ("pg_stat_progress_create_index", [(building,)]),
        ("pg_size_bytes", [(memory_mb,)]),
    ]


@pytest.fixture
def run(monkeypatch):
    from docsgpt.vectorstore import pgvector

    monkeypatch.setattr(pgvector.settings, "PGVECTOR_CONNECTION_STRING", DSN)
    monkeypatch.setattr(source_index.settings, "PGVECTOR_SOURCE_INDEX_BUILD_MEMORY_MB", 512)

    def _run(rules, min_rows=10, dimension=8, chunk_counts=None, builder_fails=False):
        psycopg, conn, cursor = _connect(rules)
        from psycopg import sql as real_sql

        psycopg.sql = real_sql
        builder = MagicMock()
        builder.execute.side_effect = lambda statement: cursor.executed.append(f"[builder] {_render(statement)}")

        def connect(*args, **kwargs):
            if args and "maintenance_work_mem" in str(args[0]):
                if builder_fails:
                    raise ConnectionError("unsupported startup parameter: options")
                builder.dsn = args[0]
                return builder
            return psycopg.connect.return_value

        psycopg.connect.side_effect = connect
        with patch.dict("sys.modules", {"psycopg": psycopg, "psycopg.sql": real_sql}), patch(
            "docsgpt.vectorstore.pgvector.PGVectorStore.table_dimension", return_value=dimension,
        ):
            report = source_index.reconcile_source_indexes(min_rows=min_rows, chunk_counts=chunk_counts)
        _run.builder = builder
        return report, cursor.executed

    return _run


class TestNamesAndPredicates:
    def test_a_one_source_predicate_names_its_source(self):
        assert source_index.predicate_source("(source_id = 'abc-1'::text)") == "abc-1"
        assert source_index.predicate_source("source_id = 'it''s'") == "it's"

    @pytest.mark.parametrize("predicate", [
        None, "", "(source_id = ANY (ARRAY['a'::text, 'b'::text]))", "((source_id = 'a'::text) AND (id > 3))",
        "(other_id = 'a'::text)",
    ])
    def test_any_other_predicate_names_none(self, predicate):
        assert source_index.predicate_source(predicate) is None

    def test_the_name_is_the_tables_and_a_hash_of_the_source(self):
        name = source_index.source_index_name("9d50539c-ab81-5be2-bcfc-b67e589c6555")
        prefix = "documents_embedding_hnsw_src_"
        assert name.startswith(prefix) and len(name) == len(prefix) + 12


class TestSearchSettings:
    @pytest.mark.parametrize("ef, iterative, problem", [
        ("200", "strict_order", None), ("40", "strict_order", None), ("80", "off", None), ("200", None, None),
        ("40", "off", "is off"), (None, None, "is off"), ("abc", "", "is off"),
        ("500", "relaxed_order", "relaxed_order"),
    ])
    def test_only_strict_order_or_enough_ef_search(self, ef, iterative, problem):
        found = source_index.search_settings_problem(ef, iterative)
        assert (found is None) if problem is None else (problem in found)


class TestBuildMemory:
    def test_what_the_rows_need_up_to_the_ceiling(self):
        # 32k rows of 768 dimensions outgrew 68 MB at about 18.8k rows: about 3.6 KB a row.
        needed = source_index.build_memory_mb(32_000, 768, 1024, 68)
        assert 120 <= needed <= 140
        assert source_index.build_memory_mb(1_000_000, 768, 512, 68) == 512

    def test_the_servers_own_setting_when_it_is_enough_or_the_ceiling_is_zero(self):
        assert source_index.build_memory_mb(10_000, 768, 512, 1024) is None
        assert source_index.build_memory_mb(32_000, 768, 0, 68) is None


class TestReconcile:
    def test_off_at_zero(self, monkeypatch):
        monkeypatch.setattr(source_index.settings, "PGVECTOR_SOURCE_INDEX_MIN_ROWS", 0)
        assert source_index.reconcile_source_indexes() is None

    def test_the_biggest_missing_source_is_built_one_a_call_with_more_memory(self, run):
        report, executed = run(_rules(counts=[("small", 12), ("big", 40_000), ("tiny", 3)]), dimension=768)
        name = source_index.source_index_name("big")
        assert report == {"built": [name], "dropped": [], "skipped": []}
        # On a connection of its own that starts with the memory raised: never a SET, which a transaction
        # pooler would leave on a server connection for other clients.
        assert executed[-1] == (
            f'[builder] CREATE INDEX CONCURRENTLY IF NOT EXISTS "{name}" ON "documents" USING hnsw ("embedding" '
            "vector_cosine_ops) WITH (m = 16, ef_construction = 128) WHERE source_id = 'big';"
        )
        assert "maintenance_work_mem=165MB" in run.builder.dsn and run.builder.close.called
        assert not any("SET maintenance_work_mem" in sql for sql in executed)

    def test_existing_connection_options_are_kept(self, run, monkeypatch):
        from docsgpt.vectorstore import pgvector

        monkeypatch.setattr(
            pgvector.settings, "PGVECTOR_CONNECTION_STRING", DSN + "?options=-c%20statement_timeout%3D0",
        )
        run(_rules(counts=[("big", 40_000)]), dimension=768)
        assert "statement_timeout=0" in run.builder.dsn and "maintenance_work_mem=165MB" in run.builder.dsn

    def test_a_pooler_refusing_the_option_builds_with_the_servers_setting(self, run):
        report, executed = run(_rules(counts=[("big", 40_000)]), dimension=768, builder_fails=True)
        assert report["built"] and executed[-1].startswith("CREATE INDEX CONCURRENTLY")

    def test_enough_memory_already_needs_no_connection_of_its_own(self, run):
        _, executed = run(_rules(counts=[("big", 40)], memory_mb=4096))
        assert executed[-1].startswith("CREATE INDEX CONCURRENTLY")

    def test_rows_without_a_vector_do_not_count(self, run):
        """A source whose rows have no vector would get an empty index."""
        _, executed = run(_rules(counts=[("big", 40)]))
        assert 'SELECT source_id, count("embedding") FROM "documents" GROUP BY source_id;' in executed

    def test_counts_the_sweep_read_are_not_read_again(self, run):
        report, executed = run(_rules(), chunk_counts={"big": 40})
        assert report["built"] == [source_index.source_index_name("big")]
        assert not any("GROUP BY source_id" in sql for sql in executed)

    def test_an_index_over_every_source_stops_it(self, run):
        report, executed = run(_rules(indexes=[("all", "hnsw", None, True)], counts=[("big", 40)]))
        assert report["skipped"] == ["the table has an index over every source"]
        assert not any("CREATE INDEX" in sql for sql in executed)

    def test_an_existing_index_counts_whatever_its_name(self, run):
        indexes = [("hand_made", "hnsw", "(source_id = 'big'::text)", True)]
        report, executed = run(_rules(indexes=indexes, counts=[("big", 40)]))
        assert report == {"built": [], "dropped": [], "skipped": []}

    def test_its_own_index_of_a_shrunk_or_deleted_source_is_dropped(self, run):
        own = source_index.source_index_name
        indexes = [
            (own("shrunk"), "hnsw", "(source_id = 'shrunk'::text)", True),
            (own("gone"), "hnsw", "(source_id = 'gone'::text)", True),
            (own("near"), "hnsw", "(source_id = 'near'::text)", True),
        ]
        report, executed = run(_rules(indexes=indexes, counts=[("shrunk", 4), ("near", 6)]))
        assert report["dropped"] == [own("gone"), own("shrunk")]
        assert f'DROP INDEX CONCURRENTLY IF EXISTS "{own("shrunk")}";' in executed
        # Above half the threshold it stays: no build and drop by turns.
        assert not any(own("near") in sql for sql in executed if sql.startswith("DROP"))

    def test_an_index_it_did_not_make_is_never_dropped(self, run):
        """A hand-made one (prod's ``documents_embedding_hnsw_src_9d50539c``), or one of another method."""
        indexes = [
            ("documents_embedding_hnsw_src_9d50539c", "hnsw", "(source_id = 'gone'::text)", True),
            ("hand_made_invalid", "hnsw", "(source_id = 'shrunk'::text)", False),
            ("ivf_one", "ivfflat", "(source_id = 'ivf'::text)", True),
        ]
        report, executed = run(_rules(indexes=indexes, counts=[("shrunk", 4), ("ivf", 1)]))
        assert report["dropped"] == [] and not any(sql.startswith("DROP") for sql in executed)

    def test_a_failed_build_is_dropped_unless_one_is_running(self, run):
        name = source_index.source_index_name("big")
        indexes = [(name, "hnsw", "(source_id = 'big'::text)", False)]
        report, _ = run(_rules(indexes=indexes, counts=[("big", 40)]))
        assert report["dropped"] == [name] and report["built"] == [name]
        report, _ = run(_rules(indexes=indexes, counts=[("big", 40)], building=True))
        assert report["dropped"] == [] and report["built"] == []

    def test_an_id_that_cant_be_a_literal_is_never_built(self, run):
        report, executed = run(_rules(counts=[("it's", 40)]))
        assert report["built"] == [] and "1 source ids" in report["skipped"][0]
        assert not any("CREATE INDEX" in sql for sql in executed)

    @pytest.mark.parametrize("search, built, why", [
        ((None, None), False, "is off"), (("40", "off"), False, "is off"), (("200", None), True, ""),
        (("40", "strict_order"), True, ""), (("80", "off"), True, ""),
        (("200", "relaxed_order"), False, "out of order"),
    ])
    def test_nothing_is_built_while_the_index_would_return_too_few_rows_or_out_of_order(
        self, run, search, built, why,
    ):
        report, _ = run(_rules(counts=[("big", 40)], search=search))
        assert bool(report["built"]) is built
        if not built:
            assert why in report["skipped"][0] and "docsgpt doctor" in report["skipped"][0]

    def test_the_rows_asked_for_are_the_hybrid_searchs(self):
        from docsgpt.retriever.lexical_rank import CANDIDATES

        assert source_index.SEARCH_ROWS == CANDIDATES

    def test_another_build_on_the_table_waits_its_turn(self, run):
        report, _ = run(_rules(counts=[("big", 40)], building=True))
        assert report["skipped"] == ["another index of the table is being built"]

    def test_another_process_holding_the_lock_waits_its_turn(self, run):
        """Before it reads the indexes: an index it read as a failed build may be the other's, finished since."""
        name = source_index.source_index_name("big")
        indexes = [(name, "hnsw", "(source_id = 'big'::text)", False)]
        with patch("docsgpt.vectorstore.index_lock._redis_lock", side_effect=SourceBusy("busy")):
            report, executed = run(_rules(indexes=indexes, counts=[("big", 40)]))
        assert report == {"built": [], "dropped": [], "skipped": ["another process is building one"]}
        assert not any(sql.startswith("DROP") or "pg_index" in sql for sql in executed)

    def test_no_table_or_no_hnsw(self, run):
        rules = _rules(counts=[("big", 40)])
        rules[1] = ("to_regclass(%s) IS NOT NULL, EXISTS", [(True, False)])
        assert run(rules)[0]["skipped"] == ["pgvector has no HNSW"]
        rules[1] = ("to_regclass(%s) IS NOT NULL, EXISTS", [(False, True)])
        assert run(rules)[0]["skipped"] == ["no vectors table"]


class TestSweepPhases:
    @pytest.fixture(autouse=True)
    def _may_write(self):
        with patch("docsgpt.vectorstore.pgvector.repair_side_schema", return_value=True), \
                patch("docsgpt.vectorstore.pgvector.side_backfill_allowed", return_value=True) as allowed:
            yield allowed

    def test_a_role_that_may_not_write_them_skips_the_backfill(self, _may_write):
        _may_write.return_value = False
        with patch.object(lexical_backfill, "store_has_index", return_value=True), \
                patch("docsgpt.vectorstore.pgvector.side_rows_pending", return_value={"a": (1, 0)}), \
                patch("docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore") as create, \
                patch("docsgpt.vectorstore.pgvector.compact_side_indexes") as compact:
            assert lexical_backfill.backfill_side_tables() == {"sources": [], "pending": 1, "skipped": "privileges"}
        create.assert_not_called()
        compact.assert_not_called()

    def test_nothing_on_a_store_without_the_keyword_index(self):
        with patch.object(lexical_backfill, "store_has_index", return_value=False):
            assert lexical_backfill.backfill_side_tables() is None
            assert lexical_backfill.reconcile_vector_indexes() is None

    def test_the_side_rows_fewest_missing_first_within_the_budget(self):
        stores = {}

        def create(store_name, source_id, key):
            store = MagicMock()
            store.backfill_side_rows.side_effect = lambda limit: {"layout": min(limit, 3), "dense": 0}
            stores[source_id] = store
            return store

        pending = {"a": (5, 5), "b": (1, 0), "c": (2, 2)}
        with patch.object(lexical_backfill, "store_has_index", return_value=True), \
                patch("docsgpt.vectorstore.pgvector.side_rows_pending", return_value=pending), \
                patch("docsgpt.vectorstore.pgvector.vacuum_side_tables") as vacuum, \
                patch("docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", side_effect=create):
            report = lexical_backfill.backfill_side_tables(row_budget=5)
        assert [entry["source_id"] for entry in report["sources"]] == ["b", "c"]
        assert stores["b"].backfill_side_rows.call_args.kwargs == {"limit": 5}
        assert stores["c"].backfill_side_rows.call_args.kwargs == {"limit": 2}
        assert all(store.close.called for store in stores.values())
        vacuum.assert_called_once_with()
        assert report["pending"] == 3

    def test_with_nothing_left_to_write_the_indexes_are_rebuilt_once(self):
        with patch.object(lexical_backfill, "store_has_index", return_value=True), \
                patch("docsgpt.vectorstore.pgvector.side_rows_pending", return_value={}), \
                patch("docsgpt.vectorstore.pgvector.compact_side_indexes", return_value="rebuilt") as compact:
            assert lexical_backfill.backfill_side_tables() == {"sources": [], "pending": 0, "compacted": "rebuilt"}
        compact.assert_called_once_with()
        with patch.object(lexical_backfill, "store_has_index", return_value=True), \
                patch("docsgpt.vectorstore.pgvector.side_rows_pending", return_value={"a": (1, 0)}), \
                patch("docsgpt.vectorstore.pgvector.vacuum_side_tables"), \
                patch("docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore"), \
                patch("docsgpt.vectorstore.pgvector.compact_side_indexes") as compact:
            lexical_backfill.backfill_side_tables()
        compact.assert_not_called()

    def test_a_failed_source_is_reported_and_the_next_one_runs(self):
        failing, working = MagicMock(), MagicMock()
        failing.backfill_side_rows.side_effect = RuntimeError("lock timeout")
        working.backfill_side_rows.return_value = {"layout": 0, "dense": 0}
        with patch.object(lexical_backfill, "store_has_index", return_value=True), \
                patch("docsgpt.vectorstore.pgvector.side_rows_pending", return_value={"a": (1, 0), "b": (2, 0)}), \
                patch("docsgpt.vectorstore.pgvector.vacuum_side_tables") as vacuum, \
                patch("docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore",
                      side_effect=[failing, working]):
            report = lexical_backfill.backfill_side_tables()
        assert report["sources"][0] == {"source_id": "a", "error": "RuntimeError"}
        assert report["sources"][1]["source_id"] == "b"
        vacuum.assert_not_called()

    def test_the_index_phase_runs_the_reconciler_only_when_it_is_on(self, monkeypatch):
        monkeypatch.setattr(lexical_backfill.settings, "PGVECTOR_SOURCE_INDEX_MIN_ROWS", 0)
        with patch.object(lexical_backfill, "store_has_index", return_value=True), \
                patch("docsgpt.vectorstore.source_index.reconcile_source_indexes") as run, \
                patch("docsgpt.vectorstore.pgvector.chunk_and_vector_counts") as counts:
            assert lexical_backfill.reconcile_vector_indexes() is None
            assert lexical_backfill.chunk_counts_for_sweep() is None
        run.assert_not_called()
        counts.assert_not_called()
        monkeypatch.setattr(lexical_backfill.settings, "PGVECTOR_SOURCE_INDEX_MIN_ROWS", 10)
        with patch.object(lexical_backfill, "store_has_index", return_value=True), \
                patch("docsgpt.vectorstore.source_index.reconcile_source_indexes", return_value={"built": []}) as run, \
                patch("docsgpt.vectorstore.pgvector.chunk_and_vector_counts", return_value={"a": (2, 1)}):
            assert lexical_backfill.chunk_counts_for_sweep() == {"a": (2, 1)}
            assert lexical_backfill.reconcile_vector_indexes(chunk_counts={"a": 1}) == {"built": []}
        run.assert_called_once_with(chunk_counts={"a": 1})

    def test_off_by_default(self):
        from docsgpt.core.settings import Settings

        assert Settings.model_fields["PGVECTOR_SOURCE_INDEX_MIN_ROWS"].default == 0
        assert "approximate" in Settings.model_fields["PGVECTOR_SOURCE_INDEX_MIN_ROWS"].description

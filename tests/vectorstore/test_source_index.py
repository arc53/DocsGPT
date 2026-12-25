"""Per-source HNSW indexes and the sweep phases that keep the side tables, on mocked connections."""

import re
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
        ("SELECT NOT indisvalid FROM pg_index", [(True,)]),
        ("pg_size_bytes", [(memory_mb,)]),
    ]


@pytest.fixture
def run(monkeypatch):
    from docsgpt.vectorstore import pgvector

    monkeypatch.setattr(pgvector.settings, "PGVECTOR_CONNECTION_STRING", DSN)
    monkeypatch.setattr(source_index.settings, "PGVECTOR_SOURCE_INDEX_BUILD_MEMORY_MB", 512)

    def _run(rules, min_rows=10, dimension=8, chunk_counts=None, builder_fails=False, now=None, db_lock=True,
             collide=False):
        """``now``: each source's vector count at the recount (the sweep's otherwise); ``db_lock``: whether the
        database lock is granted; ``collide``: another relation has the built index's name (nothing is made)."""
        psycopg, conn, cursor = _connect(rules)
        from psycopg import IsolationLevel
        from psycopg import sql as real_sql

        psycopg.sql = real_sql
        psycopg.IsolationLevel = IsolationLevel
        # The catalog as the statements change it: a drop takes an index away, a build adds one.
        catalog = list(next((answer for needle, answer in rules if needle == "FROM pg_index i JOIN pg_class c"), []))
        counted = {**dict(next((a for needle, a in rules if needle == "GROUP BY source_id"), [])),
                   **(chunk_counts or {}), **(now or {})}
        _run.recounted = []

        def changed(text):
            dropped = re.match(r'DROP INDEX CONCURRENTLY IF EXISTS "([^"]+)";', text)
            if dropped:
                catalog[:] = [index for index in catalog if index[0] != dropped.group(1)]
            built = re.match(r'(?:\[builder\] )?CREATE INDEX CONCURRENTLY IF NOT EXISTS "([^"]+)" .* '
                             r"WHERE source_id = '([^']*)';", text)
            if built and not collide:
                catalog.append((built.group(1), "hnsw", f"(source_id = '{built.group(2)}'::text)", True))

        original = cursor.execute

        def execute(sql, params=None):
            text = _render(sql)
            if text.startswith('SELECT count("embedding") FROM "documents" WHERE source_id = %s'):
                cursor.executed.append(text)
                _run.recounted.append(params[0])
                cursor._last = [(counted.get(params[0], 0),)]
                return
            if "FROM pg_index i JOIN pg_class c" in text:
                cursor.executed.append(text)
                cursor._last = list(catalog)
                return
            original(sql, params)
            changed(text)

        cursor.execute = execute
        builder = MagicMock()

        def build(statement):
            cursor.executed.append(f"[builder] {_render(statement)}")
            changed(cursor.executed[-1])

        builder.execute.side_effect = build
        holder = MagicMock()

        def hold(statement, params=None):
            assert params is None, "sent without parameters: no snapshot kept while it holds the lock"
            cursor.executed.append(f"[holder] {_render(statement)}")
            return MagicMock(fetchone=MagicMock(return_value=(db_lock,)))

        holder.execute.side_effect = hold
        holder.isolation_level = None
        _run.holder = holder

        def connect(*args, **kwargs):
            if args and "maintenance_work_mem" in str(args[0]):
                if builder_fails:
                    raise ConnectionError("unsupported startup parameter: options")
                builder.dsn = args[0]
                return builder
            if not kwargs.get("autocommit"):
                return holder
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
        assert executed[-2] == (
            f'[builder] CREATE INDEX CONCURRENTLY IF NOT EXISTS "{name}" ON "documents" USING hnsw ("embedding" '
            "vector_cosine_ops) WITH (m = 16, ef_construction = 128) WHERE source_id = 'big';"
        )
        # Then read back: this source's valid index under that name, or the build failed.
        assert "FROM pg_index i JOIN pg_class c" in executed[-1]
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
        assert report["built"] and executed[-2].startswith("CREATE INDEX CONCURRENTLY")

    def test_enough_memory_already_needs_no_connection_of_its_own(self, run):
        _, executed = run(_rules(counts=[("big", 40)], memory_mb=4096))
        assert executed[-2].startswith("CREATE INDEX CONCURRENTLY")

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

    def test_an_invalid_index_over_every_source_stops_nothing(self, run):
        """A failed build over the whole table covers no source: the sources still get their own."""
        report, executed = run(_rules(indexes=[("all", "hnsw", None, False)], counts=[("big", 40)]))
        assert report["built"] == [source_index.source_index_name("big")] and report["skipped"] == []
        assert not any(sql.startswith("DROP") for sql in executed)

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

    def test_a_failed_build_that_finished_since_the_catalog_read_is_kept(self, run):
        """Read invalid, then valid by the time no build runs: another sweep's build had just ended."""
        name = source_index.source_index_name("big")
        indexes = [(name, "hnsw", "(source_id = 'big'::text)", False)]
        rules = _rules(indexes=indexes, counts=[("big", 40)])
        rules.insert(0, ("SELECT NOT indisvalid FROM pg_index", [(False,)]))
        report, executed = run(rules)
        assert report["dropped"] == [] and not any(sql.startswith("DROP") for sql in executed)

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

    def test_without_the_database_lock_it_waits_its_turn_redis_or_not(self, run, monkeypatch):
        """Held by another sweep (Redis down, say): nothing read, dropped or built; the lock never waited for."""
        name = source_index.source_index_name("big")
        indexes = [(name, "hnsw", "(source_id = 'big'::text)", False)]
        report, executed = run(_rules(indexes=indexes, counts=[("big", 40)]), db_lock=False)
        assert report == {"built": [], "dropped": [], "skipped": ["another process is building one"]}
        assert not any(sql.startswith("DROP") or "pg_index" in sql or "CREATE INDEX" in sql for sql in executed)
        assert "[holder] SELECT pg_try_advisory_xact_lock(hashtext('docsgpt:source_index:documents'));" in executed
        # The idle-transaction timeouts are off for its transaction alone (set_config's is_local).
        assert "[holder] SELECT set_config(name, '0', true) FROM pg_settings WHERE name IN " \
               "('idle_in_transaction_session_timeout', 'transaction_timeout');" in executed
        run.holder.close.assert_called()

    def test_the_database_lock_is_held_from_the_catalog_read_through_the_build(self, run):
        name = source_index.source_index_name("big")
        indexes = [(name, "hnsw", "(source_id = 'big'::text)", False)]
        report, executed = run(_rules(indexes=indexes, counts=[("big", 40)]))
        assert report["dropped"] == [name] and report["built"] == [name]
        # READ COMMITTED whatever the default: no snapshot kept for the build to wait for.
        from psycopg import IsolationLevel

        assert run.holder.isolation_level == IsolationLevel.READ_COMMITTED
        lock = executed.index("[holder] SELECT pg_try_advisory_xact_lock(hashtext('docsgpt:source_index:documents'));")
        assert lock < min(i for i, sql in enumerate(executed) if "pg_index" in sql)
        run.holder.close.assert_called_once()

    def test_a_source_purged_since_the_sweeps_count_is_not_built_the_next_is(self, run):
        """Counted at the tick's start, emptied during the side-table phase: an empty index would take the slot."""
        report, _ = run(_rules(counts=[("purged", 150), ("next", 120)]), min_rows=100, now={"purged": 0})
        assert report["built"] == [source_index.source_index_name("next")]
        assert run.recounted == ["purged", "next"]

    def test_none_left_after_the_recount_builds_nothing(self, run):
        report, executed = run(_rules(counts=[("purged", 150)]), min_rows=100, now={"purged": 3})
        assert report == {"built": [], "dropped": [], "skipped": []}
        assert not any("CREATE INDEX" in sql for sql in executed)

    def test_an_index_whose_source_grew_back_since_the_count_is_kept(self, run):
        own = source_index.source_index_name("refilled")
        indexes = [(own, "hnsw", "(source_id = 'refilled'::text)", True)]
        report, executed = run(_rules(indexes=indexes, counts=[("refilled", 1)]), now={"refilled": 40})
        assert report["dropped"] == [] and not any(sql.startswith("DROP") for sql in executed)
        assert run.recounted == ["refilled"]

    def test_an_invalid_index_made_by_hand_is_no_index_of_its_source(self, run):
        """A failed manual build no search can use: kept (not this sweep's), and the source gets its own."""
        indexes = [("hand_made_failed", "hnsw", "(source_id = 'big'::text)", False)]
        report, executed = run(_rules(indexes=indexes, counts=[("big", 40)]))
        assert report["built"] == [source_index.source_index_name("big")] and report["dropped"] == []
        assert not any(sql.startswith("DROP") for sql in executed)

    def test_a_valid_index_made_by_hand_counts_over_its_own_failed_one(self, run):
        own = source_index.source_index_name("big")
        indexes = [(own, "hnsw", "(source_id = 'big'::text)", False),
                   ("hand_made", "hnsw", "(source_id = 'big'::text)", True)]
        report, executed = run(_rules(indexes=indexes, counts=[("big", 40)]))
        assert report["built"] == [] and not any("CREATE INDEX" in sql for sql in executed)
        # Its own failed leftover is still dropped: the hand-made index covering the source doesn't hide it.
        assert report["dropped"] == [own]

    def test_its_own_index_is_dropped_when_its_source_is_gone_even_beside_one_made_by_hand(self, run):
        own = source_index.source_index_name("gone")
        indexes = [(own, "hnsw", "(source_id = 'gone'::text)", True),
                   ("a_hand_made", "hnsw", "(source_id = 'gone'::text)", True)]
        report, executed = run(_rules(indexes=indexes, counts=[]))
        assert report["dropped"] == [own]
        assert not any("a_hand_made" in sql for sql in executed if sql.startswith("DROP"))

    def test_a_name_taken_by_another_relation_is_a_failed_build(self, run, caplog):
        """``IF NOT EXISTS`` then makes nothing: reported failed (and backed off), not built."""
        caplog.set_level("WARNING")
        report, _ = run(_rules(counts=[("big", 40), ("next", 30)]), collide=True)
        name = source_index.source_index_name("big")
        assert report["built"] == [] and report["failed"] == [name]
        assert "the build failed (RuntimeError" in caplog.text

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
                patch("docsgpt.vectorstore.pgvector.ensure_source_order_index", return_value="present"), \
                patch("docsgpt.vectorstore.pgvector.side_backfill_allowed", return_value=(True, True)) as allowed:
            yield allowed

    @pytest.mark.parametrize("repaired", [False, RuntimeError("permission denied for table documents")])
    def test_no_pass_while_the_side_schema_upkeep_has_not_completed(self, repaired):
        """Held by another process, or failed: a trigger function another build replaced is not certified."""
        with patch.object(lexical_backfill, "store_has_index", return_value=True), \
                patch("docsgpt.vectorstore.pgvector.repair_side_schema",
                      **({"side_effect": repaired} if isinstance(repaired, Exception) else {"return_value": repaired})), \
                patch("docsgpt.vectorstore.pgvector.side_sources_pending", return_value=["a", "b"]), \
                patch("docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore") as create:
            assert lexical_backfill.backfill_side_tables(chunk_counts={"a": 3, "b": 4}) == {
                "sources": [], "pending": 2, "skipped": "side schema not repaired",
            }
        create.assert_not_called()

    def test_a_schema_already_right_passes_and_the_pass_runs(self):
        """The upkeep's check writes nothing then, and returns True: the gate opens."""
        with patch.object(lexical_backfill, "store_has_index", return_value=True), \
                patch("docsgpt.vectorstore.pgvector.side_sources_pending", return_value=["a"]), \
                patch("docsgpt.vectorstore.pgvector.compact_side_indexes", return_value={}), \
                patch("docsgpt.vectorstore.pgvector.vacuum_side_tables"), \
                patch("docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore") as create:
            create.return_value.backfill_side_rows.return_value = {"layout": 0, "dense": 0, "ready": True}
            report = lexical_backfill.backfill_side_tables(chunk_counts={"a": 3})
        assert "skipped" not in report and create.called

    @pytest.mark.parametrize("outcome", ["locked", "no_table"])
    def test_no_pass_while_the_source_order_index_is_not_there(self, outcome):
        """Without it a slice would walk the table: the pass waits for the next tick."""
        with patch.object(lexical_backfill, "store_has_index", return_value=True), \
                patch("docsgpt.vectorstore.pgvector.ensure_source_order_index", return_value=outcome), \
                patch("docsgpt.vectorstore.pgvector.side_sources_pending", return_value=["a"]), \
                patch("docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore") as create:
            assert lexical_backfill.backfill_side_tables(chunk_counts={"a": 3}) == {
                "sources": [], "pending": 1, "skipped": f"source order index {outcome}",
            }
        create.assert_not_called()

    def test_a_failed_source_order_index_build_waits_before_the_next_try(self, monkeypatch, caplog):
        """Not dropped and built again every tick: logged once, then left for the backoff (Redis's expiry)."""
        caplog.set_level("WARNING")
        client = _Redis()
        monkeypatch.setattr("docsgpt.cache.get_redis_instance", lambda: client)
        with patch.object(lexical_backfill, "store_has_index", return_value=True), \
                patch("docsgpt.vectorstore.pgvector.ensure_source_order_index",
                      side_effect=RuntimeError("could not create unique index")) as ensure, \
                patch("docsgpt.vectorstore.pgvector.side_sources_pending", return_value=["a"]), \
                patch("docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore") as create:
            assert lexical_backfill.backfill_side_tables(chunk_counts={"a": 3})["skipped"] == \
                "source order index failed"
            assert lexical_backfill.backfill_side_tables(chunk_counts={"a": 3})["skipped"] == \
                "source order index backing off"
        assert ensure.call_count == 1 and caplog.text.count("source-order index") == 1
        assert list(client.ttl.values()) == [lexical_backfill.ORDER_INDEX_BACKOFF_SECONDS]
        create.assert_not_called()
        client.data.clear()  # the backoff expired
        with patch.object(lexical_backfill, "store_has_index", return_value=True), \
                patch("docsgpt.vectorstore.pgvector.side_sources_pending", return_value=["a"]), \
                patch("docsgpt.vectorstore.pgvector.compact_side_indexes", return_value={}), \
                patch("docsgpt.vectorstore.pgvector.vacuum_side_tables"), \
                patch("docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore") as create:
            create.return_value.backfill_side_rows.return_value = {"layout": 0, "dense": 0, "ready": True}
            report = lexical_backfill.backfill_side_tables(chunk_counts={"a": 3})
        assert "skipped" not in report and create.called

    def test_nothing_pending_builds_no_index(self):
        with patch.object(lexical_backfill, "store_has_index", return_value=True), \
                patch("docsgpt.vectorstore.pgvector.ensure_source_order_index") as ensure, \
                patch("docsgpt.vectorstore.pgvector.side_sources_pending", return_value=[]), \
                patch("docsgpt.vectorstore.pgvector.compact_side_indexes", return_value={}), \
                patch("docsgpt.vectorstore.pgvector.vacuum_side_tables"):
            lexical_backfill.backfill_side_tables(chunk_counts={"a": 3})
        ensure.assert_not_called()

    def test_a_role_that_may_not_write_them_skips_the_backfill(self, _may_write):
        _may_write.return_value = (False, False)
        with patch.object(lexical_backfill, "store_has_index", return_value=True), \
                patch("docsgpt.vectorstore.pgvector.side_sources_pending", return_value=["a"]), \
                patch("docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore") as create, \
                patch("docsgpt.vectorstore.pgvector.compact_side_indexes") as compact:
            assert lexical_backfill.backfill_side_tables(chunk_counts={"a": 3}) == {
                "sources": [], "pending": 1, "skipped": "privileges",
            }
        create.assert_not_called()
        compact.assert_not_called()

    def test_nothing_on_a_store_without_the_keyword_index(self):
        with patch.object(lexical_backfill, "store_has_index", return_value=False):
            assert lexical_backfill.backfill_side_tables() is None
            assert lexical_backfill.reconcile_vector_indexes() is None
            assert lexical_backfill.chunk_counts_for_sweep() is None

    def test_a_role_that_may_not_write_the_half_precision_rows_keeps_the_layout(self, _may_write):
        """And its sources, ready through their layout, are not gone through again every tick."""
        _may_write.return_value = (True, False)
        store = MagicMock()
        store.backfill_side_rows.return_value = {"layout": 1, "dense": 0, "scanned": 1, "ready": True}
        with patch.object(lexical_backfill, "store_has_index", return_value=True), \
                patch("docsgpt.vectorstore.pgvector.side_sources_pending", return_value=["a"]) as pending, \
                patch("docsgpt.vectorstore.pgvector.vacuum_side_tables"), \
                patch("docsgpt.vectorstore.pgvector.compact_side_indexes", return_value=None) as compact, \
                patch("docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", return_value=store):
            lexical_backfill.backfill_side_tables(chunk_counts={"a": 1})
        pending.assert_called_once_with(["a"], dense=False)
        assert store.backfill_side_rows.call_args.kwargs["dense"] is False
        compact.assert_called_once_with(["a"], dense=False)

    def test_nothing_without_the_side_tables(self):
        with patch.object(lexical_backfill, "store_has_index", return_value=True), \
                patch("docsgpt.vectorstore.pgvector.side_sources_pending", return_value=None), \
                patch("docsgpt.vectorstore.pgvector.compact_side_indexes") as compact:
            assert lexical_backfill.backfill_side_tables(chunk_counts={"a": 3}) == {"sources": [], "pending": 0}
        compact.assert_not_called()

    def test_the_sources_not_ready_smallest_first_within_the_budgets(self):
        stores = {}

        def create(store_name, source_id, key):
            store = MagicMock()
            store.backfill_side_rows.side_effect = lambda limit, budget, dense, deadline: {
                "layout": min(limit, 3), "dense": 0, "scanned": min(budget, counts[source_id]), "ready": True,
            }
            stores[source_id] = store
            return store

        counts = {"a": 50, "b": 1, "c": 2, "ready": 9}
        with patch.object(lexical_backfill, "store_has_index", return_value=True), \
                patch("docsgpt.vectorstore.pgvector.side_sources_pending", return_value=["a", "b", "c"]) as pending, \
                patch("docsgpt.vectorstore.pgvector.vacuum_side_tables") as vacuum, \
                patch("docsgpt.vectorstore.pgvector.compact_side_indexes") as compact, \
                patch("docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", side_effect=create):
            report = lexical_backfill.backfill_side_tables(row_budget=5, chunk_counts=counts)
            pending.assert_called_once_with(["a", "b", "c", "ready"], dense=True)
            assert [entry["source_id"] for entry in report["sources"]] == ["b", "c"]
            kwargs = dict(stores["b"].backfill_side_rows.call_args.kwargs)
            # The tick's deadline goes down to the pass, which stops between slices once it is past.
            deadline = kwargs.pop("deadline")
            assert deadline > 0
            assert kwargs == {"limit": 5, "budget": lexical_backfill.SIDE_CHECKS_PER_TICK, "dense": True}
            assert stores["c"].backfill_side_rows.call_args.kwargs["limit"] == 2
            # The ids a pass goes through are charged as it goes: past the budget, the rest waits for the next tick.
            report = lexical_backfill.backfill_side_tables(row_budget=100, chunk_counts=counts, check_budget=3)
            assert [entry["source_id"] for entry in report["sources"]] == ["b", "c"]
            assert stores["c"].backfill_side_rows.call_args.kwargs["budget"] == 2
        assert all(store.close.called for store in stores.values())
        assert vacuum.call_count == 2 and report["pending"] == 3
        compact.assert_not_called()  # "a" left behind

    def test_the_phase_stops_at_its_time_budget_and_the_rest_waits_for_the_next_tick(self, monkeypatch):
        """Many small sources (a first fill): the tick ends after its time budget, wherever its budgets stand."""
        clock = [1000.0]
        monkeypatch.setattr(lexical_backfill.time, "monotonic", lambda: clock[0])
        visited, deadlines = [], []

        def create(store_name, source_id, key):
            store = MagicMock()

            def backfill(limit, budget, dense, deadline):
                visited.append(source_id)
                deadlines.append(deadline)
                clock[0] += 4.0  # each source takes 4 s
                return {"layout": 1, "dense": 1, "scanned": 1, "ready": True}

            store.backfill_side_rows.side_effect = backfill
            return store

        counts = {f"s{index}": 1 for index in range(10)}
        with patch.object(lexical_backfill, "store_has_index", return_value=True), \
                patch("docsgpt.vectorstore.pgvector.side_sources_pending", return_value=sorted(counts)), \
                patch("docsgpt.vectorstore.pgvector.vacuum_side_tables"), \
                patch("docsgpt.vectorstore.pgvector.compact_side_indexes") as compact, \
                patch("docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", side_effect=create):
            report = lexical_backfill.backfill_side_tables(chunk_counts=counts, time_budget=10)
        # Begun at 1000 s: sources at 1000, 1004 and 1008 s; none begun at 1012 s, past the 1010 s deadline.
        assert visited == ["s0", "s1", "s2"] and set(deadlines) == {1010.0}
        assert report["out_of_time"] is True and report["pending"] == 10 and len(report["sources"]) == 3
        compact.assert_not_called()

    def test_a_pass_cut_by_the_deadline_is_reported_out_of_time(self, monkeypatch):
        clock = [0.0]
        monkeypatch.setattr(lexical_backfill.time, "monotonic", lambda: clock[0])
        big = MagicMock()

        def backfill(limit, budget, dense, deadline):
            clock[0] = deadline  # stopped between slices at the deadline: not marked, goes on next tick
            return {"layout": 10_000, "dense": 0, "scanned": 10_000, "ready": False, "out_of_time": True}

        big.backfill_side_rows.side_effect = backfill
        with patch.object(lexical_backfill, "store_has_index", return_value=True), \
                patch("docsgpt.vectorstore.pgvector.side_sources_pending", return_value=["big"]), \
                patch("docsgpt.vectorstore.pgvector.vacuum_side_tables"), \
                patch("docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", return_value=big):
            report = lexical_backfill.backfill_side_tables(chunk_counts={"big": 50_000}, time_budget=60)
        assert report["out_of_time"] is True and report["sources"][0]["ready"] is False

    def test_a_pass_stopped_by_its_row_budget_is_not_reported_out_of_time(self, monkeypatch):
        """Even when the tick's vacuum then runs past the deadline: the reason is the pass's own."""
        clock = [0.0]
        monkeypatch.setattr(lexical_backfill.time, "monotonic", lambda: clock[0])
        big = MagicMock()
        big.backfill_side_rows.return_value = {"layout": 5, "dense": 0, "scanned": 5, "ready": False}
        with patch.object(lexical_backfill, "store_has_index", return_value=True), \
                patch("docsgpt.vectorstore.pgvector.side_sources_pending", return_value=["big"]), \
                patch("docsgpt.vectorstore.pgvector.vacuum_side_tables",
                      side_effect=lambda: clock.__setitem__(0, 1000.0)), \
                patch("docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", return_value=big):
            report = lexical_backfill.backfill_side_tables(row_budget=5, chunk_counts={"big": 50}, time_budget=60)
        assert "out_of_time" not in report

    def test_a_source_whose_pass_failed_or_met_a_held_row_goes_behind_the_others(self, monkeypatch):
        """Under a time budget, blocked small sources must not hold the head of every tick's order."""
        class _Redis(dict):
            def mget(self, keys):
                return [self.get(key) for key in keys]

            def set(self, key, value, ex=None):
                self[key] = value

            def delete(self, key):
                self.pop(key, None)

        redis = _Redis()
        monkeypatch.setattr("docsgpt.cache.get_redis_instance", lambda: redis)
        outcome = {"busy": {"layout": 0, "dense": 0, "scanned": 0, "ready": False, "busy": True},
                   "broken": RuntimeError("lock timeout"),
                   "healthy": {"layout": 1, "dense": 0, "scanned": 1, "ready": True}}
        visited = []

        def create(store_name, source_id, key):
            store = MagicMock()

            def backfill(**_):
                visited.append(source_id)
                result = outcome[source_id]
                if isinstance(result, Exception):
                    raise result
                return dict(result)

            store.backfill_side_rows.side_effect = backfill
            return store

        counts = {"busy": 1, "broken": 2, "healthy": 3}
        with patch.object(lexical_backfill, "store_has_index", return_value=True), \
                patch("docsgpt.vectorstore.pgvector.side_sources_pending",
                      side_effect=lambda *a, **k: [s for s in ("busy", "broken", "healthy") if s not in done]), \
                patch("docsgpt.vectorstore.pgvector.vacuum_side_tables"), \
                patch("docsgpt.vectorstore.pgvector.compact_side_indexes"), \
                patch("docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", side_effect=create):
            done = set()
            lexical_backfill.backfill_side_tables(chunk_counts=counts)
            assert visited == ["busy", "broken", "healthy"], "smallest first while none is held back"
            done.add("healthy")
            visited.clear()
            # Both held back now: a healthy newcomer would come first; here they keep their own order behind.
            counts["fresh"] = 9
            outcome["fresh"] = {"layout": 1, "dense": 0, "scanned": 1, "ready": True}
            with patch("docsgpt.vectorstore.pgvector.side_sources_pending",
                       return_value=["busy", "broken", "fresh"]):
                lexical_backfill.backfill_side_tables(chunk_counts=counts)
            assert visited == ["fresh", "busy", "broken"]
            # One not finished yet (stopped at the deadline, say) stays held back; one marked ready no longer is.
            outcome["busy"] = {"layout": 1, "dense": 0, "scanned": 1, "ready": False, "out_of_time": True}
            with patch("docsgpt.vectorstore.pgvector.side_sources_pending", return_value=["busy", "broken"]):
                lexical_backfill.backfill_side_tables(chunk_counts=counts)
            assert "docsgpt:lexical:side_failed:busy" in redis
            outcome["busy"] = {"layout": 1, "dense": 0, "scanned": 1, "ready": True}
            with patch("docsgpt.vectorstore.pgvector.side_sources_pending", return_value=["busy", "broken"]):
                lexical_backfill.backfill_side_tables(chunk_counts=counts)
        assert "docsgpt:lexical:side_failed:busy" not in redis and "docsgpt:lexical:side_failed:broken" in redis

    def test_the_default_time_budget_is_well_under_the_beat_interval(self):
        from docsgpt.periodic_tasks import LEXICAL_TICK_SECONDS

        assert 0 < lexical_backfill.SIDE_SECONDS_PER_TICK <= LEXICAL_TICK_SECONDS * 0.6

    def test_with_every_source_ready_the_indexes_are_rebuilt_once(self):
        with patch.object(lexical_backfill, "store_has_index", return_value=True), \
                patch("docsgpt.vectorstore.pgvector.side_sources_pending", return_value=[]), \
                patch("docsgpt.vectorstore.pgvector.compact_side_indexes", return_value="rebuilt") as compact:
            assert lexical_backfill.backfill_side_tables(chunk_counts={"a": 1}) == {
                "sources": [], "pending": 0, "compacted": "rebuilt",
            }
        compact.assert_called_once_with(["a"], dense=True)
        # The last pending source made ready this tick: rebuilt this tick too.
        ready = MagicMock()
        ready.backfill_side_rows.return_value = {"layout": 1, "dense": 1, "ready": True}
        with patch.object(lexical_backfill, "store_has_index", return_value=True), \
                patch("docsgpt.vectorstore.pgvector.side_sources_pending", return_value=["a"]), \
                patch("docsgpt.vectorstore.pgvector.vacuum_side_tables"), \
                patch("docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", return_value=ready), \
                patch("docsgpt.vectorstore.pgvector.compact_side_indexes", return_value="rebuilt") as compact:
            assert lexical_backfill.backfill_side_tables(chunk_counts={"a": 1})["compacted"] == "rebuilt"
        # One not made ready: not rebuilt.
        ready.backfill_side_rows.return_value = {"layout": 1, "dense": 1, "ready": False}
        with patch.object(lexical_backfill, "store_has_index", return_value=True), \
                patch("docsgpt.vectorstore.pgvector.side_sources_pending", return_value=["a"]), \
                patch("docsgpt.vectorstore.pgvector.vacuum_side_tables"), \
                patch("docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", return_value=ready), \
                patch("docsgpt.vectorstore.pgvector.compact_side_indexes") as compact:
            lexical_backfill.backfill_side_tables(chunk_counts={"a": 1})
        compact.assert_not_called()

    def test_the_counts_are_read_when_the_sweep_has_none(self):
        with patch.object(lexical_backfill, "store_has_index", return_value=True), \
                patch("docsgpt.vectorstore.pgvector.chunk_counts_by_source", return_value={"a": 2}) as counts, \
                patch("docsgpt.vectorstore.pgvector.side_sources_pending", return_value=[]) as pending, \
                patch("docsgpt.vectorstore.pgvector.compact_side_indexes", return_value=None):
            lexical_backfill.backfill_side_tables()
        counts.assert_called_once_with()
        pending.assert_called_once_with(["a"], dense=True)

    def test_a_failed_source_is_reported_and_the_next_one_runs(self):
        failing, working = MagicMock(), MagicMock()
        failing.backfill_side_rows.side_effect = RuntimeError("lock timeout")
        working.backfill_side_rows.return_value = {"layout": 0, "dense": 0, "ready": True}
        with patch.object(lexical_backfill, "store_has_index", return_value=True), \
                patch("docsgpt.vectorstore.pgvector.side_sources_pending", return_value=["a", "b"]), \
                patch("docsgpt.vectorstore.pgvector.vacuum_side_tables") as vacuum, \
                patch("docsgpt.vectorstore.pgvector.compact_side_indexes") as compact, \
                patch("docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore",
                      side_effect=[failing, working]):
            report = lexical_backfill.backfill_side_tables(chunk_counts={"a": 1, "b": 2})
        assert report["sources"][0] == {"source_id": "a", "error": "RuntimeError"}
        assert report["sources"][1]["source_id"] == "b"
        vacuum.assert_not_called()
        compact.assert_not_called()

    def test_the_index_phase_runs_the_reconciler_only_when_it_is_on(self, monkeypatch):
        monkeypatch.setattr(lexical_backfill.settings, "PGVECTOR_SOURCE_INDEX_MIN_ROWS", 0)
        with patch.object(lexical_backfill, "store_has_index", return_value=True), \
                patch("docsgpt.vectorstore.source_index.reconcile_source_indexes") as run, \
                patch("docsgpt.vectorstore.pgvector.chunk_and_vector_counts") as counts, \
                patch("docsgpt.vectorstore.pgvector.chunk_counts_by_source", return_value={"a": 2}):
            assert lexical_backfill.reconcile_vector_indexes() is None
            # The chunks alone, for the other phases.
            assert lexical_backfill.chunk_counts_for_sweep() == {"a": (2, None)}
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


class _Redis:
    def __init__(self):
        self.data, self.ttl = {}, {}

    def mget(self, keys):
        return [self.data.get(key) for key in keys]

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value, ex=None):
        self.data[key], self.ttl[key] = value.encode(), ex

    def delete(self, key):
        self.data.pop(key, None)


class TestFailedBuildBackoff:
    @pytest.fixture
    def redis(self, monkeypatch):
        client = _Redis()
        monkeypatch.setattr(source_index, "_redis", lambda: client)
        return client

    def test_a_failed_build_waits_longer_each_time_and_a_success_clears_it(self, run, redis, monkeypatch, caplog):
        caplog.set_level("WARNING")
        clock = [1_000_000.0]
        monkeypatch.setattr(source_index.time, "time", lambda: clock[0])
        name = source_index.source_index_name("big")
        with patch.object(source_index, "_build", side_effect=RuntimeError("could not resize shared memory")) as build:
            report, _ = run(_rules(counts=[("big", 40)]))
            assert report["failed"] == [name] and build.call_count == 1
            assert caplog.text.count("the build failed") == 1
            # The next ticks within the hour: left out, tried (and logged) no more.
            report, _ = run(_rules(counts=[("big", 40)]))
            assert report["skipped"] == ["1 sources waiting after a failed build"] and build.call_count == 1
            assert caplog.text.count("the build failed") == 1
            clock[0] += 3601
            report, _ = run(_rules(counts=[("big", 40)]))
            assert build.call_count == 2 and report["failed"] == [name]
            (value,) = redis.data.values()
            assert value.decode().startswith("2|") and float(value.decode().split("|")[1]) == clock[0] + 6 * 3600
            clock[0] += 6 * 3600 + 1
            run(_rules(counts=[("big", 40)]))
            assert float(next(iter(redis.data.values())).decode().split("|")[1]) == clock[0] + 24 * 3600
        assert list(redis.ttl.values()) == [source_index.FAILED_BUILD_MEMORY_SECONDS]
        clock[0] += 24 * 3600 + 1
        report, _ = run(_rules(counts=[("big", 40)]))
        assert report["built"] == [name] and redis.data == {}, "a build that succeeds clears it"

    def test_other_settings_end_the_wait(self, run, redis, monkeypatch):
        with patch.object(source_index, "_build", side_effect=RuntimeError("out of memory")):
            run(_rules(counts=[("big", 40)]), min_rows=10)
        report, _ = run(_rules(counts=[("big", 40)]), min_rows=20)
        assert report["built"] == [source_index.source_index_name("big")], "a new threshold tries it again"
        with patch.object(source_index, "_build", side_effect=RuntimeError("out of memory")):
            run(_rules(counts=[("big", 40)]))
        monkeypatch.setattr(source_index.settings, "PGVECTOR_SOURCE_INDEX_BUILD_MEMORY_MB", 2048)
        report, _ = run(_rules(counts=[("big", 40)]))
        assert report["built"], "so does more build memory"

    def test_another_source_is_built_while_one_waits(self, run, redis):
        with patch.object(source_index, "_build", side_effect=RuntimeError("out of memory")):
            run(_rules(counts=[("big", 40), ("next", 30)]))
        report, _ = run(_rules(counts=[("big", 40), ("next", 30)]))
        assert report["built"] == [source_index.source_index_name("next")]
        assert report["skipped"] == ["1 sources waiting after a failed build"]

    def test_a_recorded_value_of_another_shape_is_not_waiting(self, run, redis):
        """A value that does not parse (a number that is not one, a key of another use) ends nothing."""
        name = source_index.source_index_name("big")
        for value in (b"1|soon|x", b"junk", b"1|nan|" + source_index._build_settings(10).encode()):
            redis.data = {source_index._failed_key("documents", "big"): value}
            assert source_index._backed_off("documents", ["big"], 10) == set()
        report, _ = run(_rules(counts=[("big", 40)]))
        assert report["built"] == [name]

    @pytest.mark.parametrize("value", [
        b"junk", b"x|y|z", b"2|soon",
        # Its count and settings readable, its deadline not (so it never held the source back): counted afresh.
        b"2|soon|" + source_index._build_settings(10).encode(),
    ])
    def test_a_record_that_does_not_parse_is_replaced_at_the_next_failure(self, run, redis, monkeypatch, value):
        """Not left as it is (which would let every tick try again): counted from this failure."""
        clock = [1_000_000.0]
        monkeypatch.setattr(source_index.time, "time", lambda: clock[0])
        key = source_index._failed_key("documents", "big")
        redis.data = {key: value}
        with patch.object(source_index, "_build", side_effect=RuntimeError("out of memory")) as build:
            run(_rules(counts=[("big", 40)]))
            assert redis.data[key].decode().startswith(f"1|{clock[0] + 3600}|")
            report, _ = run(_rules(counts=[("big", 40)]))
        assert build.call_count == 1 and report["skipped"] == ["1 sources waiting after a failed build"]

    def test_without_redis_it_is_tried_again(self, run, monkeypatch):
        monkeypatch.setattr(source_index, "_redis", lambda: None)
        with patch.object(source_index, "_build", side_effect=RuntimeError("out of memory")) as build:
            run(_rules(counts=[("big", 40)]))
            run(_rules(counts=[("big", 40)]))
        assert build.call_count == 2

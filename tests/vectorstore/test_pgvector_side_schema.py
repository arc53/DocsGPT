"""The side tables' upkeep on a scripted connection: what it writes, when, and that it never fails its caller."""

from unittest.mock import MagicMock

import pytest

from docsgpt.vectorstore import pgvector as pgvector_module

pytestmark = pytest.mark.unit


class _Cursor:
    """Answers each statement by the first rule whose text it holds; raises for a rule whose answer is one."""

    def __init__(self, rules):
        self.rules = list(rules) + [("SELECT current_setting('lock_timeout')", [("0",)])]
        self.executed = []
        self._last = None

    def execute(self, sql, params=None):
        self.executed.append(str(sql))
        for needle, answer in self.rules:
            if needle in str(sql):
                if isinstance(answer, Exception):
                    raise answer
                self._last = answer
                return
        self._last = None

    def fetchone(self):
        return self._last[0] if self._last else None

    def fetchall(self):
        return list(self._last or [])


_INDEXES = ('"public".documents_layout_v1_order_idx', '"public".documents_dense_v1_doc_idx')
_PATH = ["search_path=pg_catalog, pg_temp"]


#: ``pg_trigger`` rows of the two triggers as this version makes them: name, type, same function, columns.
_TRIGGERS = (
    ("documents_lexical_side_rows_v1", 21, True, "O", []),
    ("documents_side_rows_v1", 21, True, "O", ["embedding", "metadata", "source_id"]),
)


def _state(lexical=True, layout=False, dense=False, halfvec=True, column="vector(8)", dense_column="halfvec(8)",
           missing_indexes=_INDEXES, prosrc=None, triggers=(), fail_on=None, vector_schema="public", ready=False,
           meta=False):
    rules = []
    if fail_on:
        rules.append(fail_on)
    rules += [
        ("SELECT current_setting('lock_timeout')", [("0",)]),
        ("'.halfvec'", [("public", vector_schema, halfvec)]),
        ("SELECT to_regclass(%s) IS NOT NULL, to_regclass(%s) IS NOT NULL, to_regclass(%s) IS NOT NULL, ",
         [(lexical, layout, dense, ready, meta)]),
        ("a.attrelid = to_regclass", None),  # filled per column below
        ("AS name WHERE to_regclass(name) IS NULL", [(name,) for name in missing_indexes]),
        ("SELECT prosrc, prosecdef, proconfig FROM pg_proc", [prosrc] if prosrc else []),
        ("SELECT t.tgname, t.tgtype", list(triggers)),
    ]
    cursor = _Cursor(rules)
    original = cursor.execute

    def execute(sql, params=None):
        if "a.attrelid = to_regclass" in str(sql):
            cursor.executed.append(str(sql))
            width = dense_column if params and params[0] == '"public"."documents_dense_v1"' else column
            cursor._last = [(width,)]
            return
        if "SELECT prosrc, prosecdef, proconfig FROM pg_proc" in str(sql) and callable(prosrc):
            cursor.executed.append(str(sql))
            cursor._last = [prosrc(params[0])]
            return
        original(sql, params)

    cursor.execute = execute
    return cursor


def _functions(dense=True, definer=True, config=_PATH):
    """The current functions by signature, ``(body, SECURITY DEFINER, proconfig)``, as an up-to-date schema holds them."""
    functions = pgvector_module.side_trigger_sql("documents", "metadata", "embedding", dense, "public", "public")
    found = {f"{name}()": (body, definer, config) for name, body, _ in functions}
    found['"public"."documents_dense_copy_v1"("public".vector)'] = (
        f" SELECT {pgvector_module.dense_copy_sql(8, 'public')} ", False, None,
    )
    return found.get


class TestEnsureSideSchema:
    def test_a_new_install_gets_everything_under_a_lock_timeout(self):
        cursor = _state()
        assert pgvector_module.ensure_side_schema(cursor) is True
        sql = " ".join(cursor.executed)
        assert cursor.executed[0] == "SAVEPOINT docsgpt_side_schema;"
        assert "SET LOCAL lock_timeout = '3s';" in cursor.executed
        # Everything in the vectors table's schema, whatever schema this role would create in first.
        assert 'CREATE TABLE IF NOT EXISTS "public"."documents_layout_v1"' in sql
        # The layout is the chunks' own; the half-precision rows are the index rows'.
        assert 'id INTEGER PRIMARY KEY REFERENCES "public"."documents"(id) ON DELETE CASCADE,\n            ' \
               "source_id TEXT NOT NULL,\n            doc_hash UUID NOT NULL,\n            key_hash UUID NOT NULL,\n" \
               "            ordinal NUMERIC" in sql
        assert 'REFERENCES "public"."documents_lexical"(id)' in sql
        assert 'CREATE TABLE IF NOT EXISTS "public"."documents_side_ready_v1"' in sql
        assert 'CREATE TABLE IF NOT EXISTS "public"."docsgpt_vector_meta"' in sql
        assert 'embedding "public".halfvec(8)' in sql and "SET STORAGE MAIN" in sql
        assert 'ON "public"."documents_layout_v1" (source_id, doc_hash, ordinal, id) ' \
               "INCLUDE (key_hash, char_start, char_end);" in sql
        assert 'ON "public"."documents_dense_v1" (source_id, doc_hash)' in sql
        assert 'CREATE OR REPLACE FUNCTION "public"."documents_dense_copy_v1"(v "public".vector) ' \
               'RETURNS "public".halfvec' in sql
        assert 'FUNCTION "public"."documents_lexical_side_rows_v1"() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER ' \
               "SET search_path = pg_catalog, pg_temp" in sql
        assert 'REVOKE ALL ON FUNCTION "public"."documents_side_rows_v1"() FROM PUBLIC;' in sql
        assert 'CREATE TRIGGER "documents_lexical_side_rows_v1" AFTER INSERT OR UPDATE ON "public"."documents_lexical" ' \
               'FOR EACH ROW EXECUTE FUNCTION "public"."documents_lexical_side_rows_v1"();' in sql
        assert 'CREATE TRIGGER "documents_side_rows_v1" AFTER INSERT OR UPDATE OF source_id, metadata, embedding ON ' \
               '"public"."documents" FOR EACH ROW EXECUTE FUNCTION "public"."documents_side_rows_v1"();' in sql
        # Ordinary triggers (origin mode): a logical-replication subscriber's apply worker fires none.
        assert "ENABLE ALWAYS" not in sql and "ENABLE TRIGGER" not in sql
        assert cursor.executed[-2:] == [
            "SELECT set_config('lock_timeout', %s, true);", "RELEASE SAVEPOINT docsgpt_side_schema;",
        ]

    def test_an_up_to_date_schema_is_only_read(self):
        """So a role that does not own the objects (and could not replace them) writes nothing."""
        cursor = _state(layout=True, dense=True, missing_indexes=(), prosrc=_functions(),
                        triggers=_TRIGGERS, ready=True, meta=True)
        assert pgvector_module.ensure_side_schema(cursor) is True
        written = [sql for sql in cursor.executed if sql.split()[0] in ("CREATE", "ALTER", "REVOKE", "INSERT", "DROP")]
        assert written == []

    @pytest.mark.parametrize("found", [
        {"definer": False}, {"config": None}, {"config": ['search_path="public", pg_temp']},
    ])
    def test_a_trigger_function_that_runs_otherwise_is_made_again(self, found):
        """The same body is not enough: it must run as its owner, on the fixed path, and not for PUBLIC."""
        cursor = _state(layout=True, dense=True, missing_indexes=(), prosrc=_functions(**found),
                        triggers=_TRIGGERS, ready=True, meta=True)
        assert pgvector_module.ensure_side_schema(cursor) is True
        written = [sql for sql in cursor.executed if sql.split()[0] in ("CREATE", "REVOKE")]
        assert [sql.split("(")[0] for sql in written] == [
            'CREATE OR REPLACE FUNCTION "public"."documents_lexical_side_rows_v1"',
            'REVOKE ALL ON FUNCTION "public"."documents_lexical_side_rows_v1"',
            'CREATE OR REPLACE FUNCTION "public"."documents_side_rows_v1"',
            'REVOKE ALL ON FUNCTION "public"."documents_side_rows_v1"',
        ]

    def test_pgvector_in_a_schema_of_its_own_is_named_with_it(self):
        cursor = _state(vector_schema="extensions")
        pgvector_module.ensure_side_schema(cursor)
        sql = " ".join(cursor.executed)
        assert 'embedding "extensions".halfvec(8)' in sql
        assert '"public"."documents_dense_copy_v1"(v "extensions".vector) RETURNS "extensions".halfvec' in sql
        assert '"extensions".vector_norm(v)' in sql and 'v::"extensions".halfvec' in sql
        assert 'OPERATOR("extensions".=)' in sql

    def test_the_widths_come_from_the_columns_not_the_caller(self):
        cursor = _state(column="vector(4)")
        pgvector_module.ensure_side_schema(cursor)
        assert 'embedding "public".halfvec(4)' in " ".join(cursor.executed)
        cursor = _state(layout=True, dense=True, column="vector(4)", dense_column="halfvec(4)")
        pgvector_module.ensure_side_schema(cursor)
        assert '"public".vector_dims(v) = 4 AND' in " ".join(cursor.executed)

    def test_an_unknown_width_never_drops_the_half_precision_upkeep(self):
        cursor = _state(layout=True, dense=True, column=None)
        pgvector_module.ensure_side_schema(cursor)
        lexical_fn = next(sql for sql in cursor.executed if '"documents_lexical_side_rows_v1"() RETURNS' in sql)
        assert 'INSERT INTO "public".documents_dense_v1' in lexical_fn

    @pytest.mark.parametrize("halfvec, column", [(False, "vector(8)"), (True, "vector(4096)"), (True, None)])
    def test_no_half_precision_table_without_halfvec_a_width_or_past_4000(self, halfvec, column):
        cursor = _state(halfvec=halfvec, column=column)
        assert pgvector_module.ensure_side_schema(cursor) is True
        sql = " ".join(cursor.executed)
        assert '"documents_dense_v1"' not in sql and "documents_dense_copy_v1" not in sql
        assert 'CREATE TABLE IF NOT EXISTS "public"."documents_layout_v1"' in sql

    @pytest.mark.parametrize("error", [
        RuntimeError("permission denied for table documents_lexical"),
        RuntimeError("canceling statement due to lock timeout"),
        RuntimeError("must be owner of function documents_dense_copy_v1"),
    ])
    def test_a_failure_returns_to_the_savepoint_and_never_raises(self, error):
        cursor = _state(fail_on=("CREATE TRIGGER", error))
        assert pgvector_module.ensure_side_schema(cursor) is False
        assert cursor.executed[-2:] == [
            "ROLLBACK TO SAVEPOINT docsgpt_side_schema;", "RELEASE SAVEPOINT docsgpt_side_schema;",
        ]

    def test_without_the_index_table_nothing_is_made(self):
        cursor = _state(lexical=False)
        assert pgvector_module.ensure_side_schema(cursor) is True
        assert not any(sql.startswith(("CREATE", "\n")) for sql in cursor.executed)


class TestUpgradesAndFailures:
    def test_the_side_tables_are_named_with_the_schema_version(self):
        """A new shape bumps the version, so a name never stands for two shapes."""
        version = pgvector_module.SIDE_SCHEMA_VERSION
        assert pgvector_module.layout_table_name("documents") == f"documents_layout_v{version}"
        assert pgvector_module.dense_table_name("documents") == f"documents_dense_v{version}"
        assert pgvector_module.side_ready_table_name("documents") == f"documents_side_ready_v{version}"
        assert pgvector_module.dense_copy_function("documents") == f"documents_dense_copy_v{version}"
        assert pgvector_module.layout_table_name("documents", 0) == "documents_layout"
        cursor = _state()
        assert pgvector_module.ensure_side_schema(cursor) is True
        sql = " ".join(cursor.executed)
        for table in ("documents_layout", "documents_dense", "documents_side_ready"):
            assert f'CREATE TABLE IF NOT EXISTS "public"."{table}_v{version}"' in sql

    @pytest.mark.parametrize("found", [
        ("documents_side_rows_v1", 21, True, "O", ["embedding", "metadata"]),  # no source_id
        ("documents_side_rows_v1", 17, True, "O", ["embedding", "metadata", "source_id"]),
        # Another function, or a WHEN condition (``tgqual``): the query's third column is false for either.
        ("documents_side_rows_v1", 21, False, "O", ["embedding", "metadata", "source_id"]),
    ])
    def test_a_trigger_made_otherwise_is_made_again(self, found):
        """Its catalog row read with its function and condition: ``tgfoid = ... AND tgqual IS NULL``."""
        cursor = _state(layout=True, dense=True, missing_indexes=(), prosrc=_functions(), ready=True, meta=True,
                        triggers=(_TRIGGERS[0], found))
        assert pgvector_module.ensure_side_schema(cursor) is True
        assert any("t.tgfoid = to_regprocedure(CASE t.tgname WHEN %s THEN %s ELSE %s END) AND t.tgqual IS NULL"
                   in sql for sql in cursor.executed)
        written = [sql for sql in cursor.executed if sql.split()[0] in ("CREATE", "DROP")]
        create = ('CREATE TRIGGER "documents_side_rows_v1" AFTER INSERT OR UPDATE OF source_id, metadata, embedding '
                  'ON "public"."documents" FOR EACH ROW EXECUTE FUNCTION "public"."documents_side_rows_v1"();')
        assert written == ['DROP TRIGGER "documents_side_rows_v1" ON "public"."documents";', create]

    @pytest.mark.parametrize("enabled, enabled_again", [("D", True), ("R", True), ("A", True), ("O", False)])
    def test_a_trigger_off_for_ordinary_writers_is_enabled_again(self, enabled, enabled_again):
        """Disabled, firing in replica mode only, or ALWAYS (a subscriber's apply worker too): made ordinary."""
        cursor = _state(layout=True, dense=True, missing_indexes=(), prosrc=_functions(), ready=True, meta=True,
                        triggers=(_TRIGGERS[0], _TRIGGERS[1][:3] + (enabled,) + _TRIGGERS[1][4:]))
        assert pgvector_module.ensure_side_schema(cursor) is True
        written = [sql for sql in cursor.executed if sql.split()[0] in ("CREATE", "DROP", "ALTER")]
        assert written == (['ALTER TABLE "public"."documents" ENABLE TRIGGER "documents_side_rows_v1";']
                           if enabled_again else [])

    def test_an_earlier_versions_triggers_and_functions_are_dropped(self):
        """So a process of that version replaces only functions no trigger of this version calls."""
        cursor = _state(layout=True, dense=True, missing_indexes=(), prosrc=_functions(), ready=True, meta=True,
                        triggers=_TRIGGERS)
        cursor.rules.insert(0, ("SELECT t.tgname FROM pg_trigger t", [("documents_side_rows",)]))
        cursor.rules.insert(0, ("AS s WHERE to_regprocedure(s) IS NOT NULL", [
            ('"public"."documents_side_rows"()',), ('"public"."documents_dense_copy"("public".vector)',),
        ]))
        cursor.rules.insert(0, ("AS t WHERE to_regclass(t) IS NOT NULL", [
            ('"public"."documents_layout"',), ('"public"."documents_side_ready"',),
        ]))
        assert pgvector_module.ensure_side_schema(cursor) is True
        written = [sql for sql in cursor.executed if sql.split()[0] in ("CREATE", "DROP", "ALTER")]
        assert written == [
            'DROP TRIGGER "documents_side_rows" ON "public"."documents";',
            'DROP FUNCTION "public"."documents_side_rows"();',
            'DROP FUNCTION "public"."documents_dense_copy"("public".vector);',
            'DROP TABLE "public"."documents_layout";',
            'DROP TABLE "public"."documents_side_ready";',
        ]
        # Looked up by their unversioned names only: this version's tables are never among them.
        lookup = next(sql for sql in cursor.executed if "AS t WHERE to_regclass(t)" in sql)
        assert lookup.startswith("SELECT t FROM unnest(%s::text[])")

    def test_nothing_of_an_earlier_version_takes_no_lock(self):
        cursor = _state(layout=True, dense=True, missing_indexes=(), prosrc=_functions(), ready=True, meta=True,
                        triggers=_TRIGGERS)
        assert pgvector_module.ensure_side_schema(cursor) is True
        assert not any(sql.startswith("DROP") for sql in cursor.executed)

    def test_create_schema_survives_the_upkeep_failing(self):
        """A store's first write runs the schema; side upkeep that fails can't fail the write."""
        conn, cursor = MagicMock(), MagicMock()
        conn.cursor.return_value = cursor
        cursor.fetchall.return_value = []

        def execute(sql, *args):
            if "'.halfvec'" in str(sql):
                raise RuntimeError("permission denied")

        cursor.execute.side_effect = execute
        pgvector_module.PGVectorStore.create_schema(conn, dimension=8)
        statements = [str(c.args[0]) for c in cursor.execute.call_args_list]
        assert "ROLLBACK TO SAVEPOINT docsgpt_side_schema;" in statements


class TestDocumentKeys:
    def test_the_exact_key_is_pythons(self):
        sql = pgvector_module.document_key_exact_sql("m")
        assert "btrim" not in sql and "\\\\u2000-\\\\u200a" in sql and "\\\\u0009-\\\\u000d" in sql
        assert sql.endswith("ELSE '' END")

    def test_metadata_that_is_no_object_keeps_its_value(self):
        assert pgvector_module.without_parent_text("m") == (
            "CASE WHEN jsonb_typeof(m) = 'object' THEN m - 'parent_text' ELSE m END"
        )

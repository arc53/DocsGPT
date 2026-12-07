"""Rebuilding text indexes once when the Postgres server's C library changes.

Alpine's Postgres (musl) and Debian's (glibc) sort text differently, and neither tells the other: a data
directory moved between them keeps indexes ordered the old way, so lookups miss rows and unique indexes
let duplicates in. The boot hook records the server's libc in ``app_metadata`` and, when it differs from
the one recorded, rebuilds every index whose order depends on a libc collation.
"""

from __future__ import annotations

import logging
import uuid
from unittest.mock import MagicMock, patch

import psycopg
import pytest
from psycopg import sql
from sqlalchemy.engine import make_url

from docsgpt.storage.db import bootstrap
from docsgpt.storage.db.bootstrap import SERVER_LIBC_KEY, LibcCheck, reindex_if_server_libc_changed, server_libc

MUSL = "PostgreSQL 16.16 on aarch64-unknown-linux-musl, compiled by gcc (Alpine 15.2.0) 15.2.0, 64-bit"
GNU = (
    "PostgreSQL 16.15 (Debian 16.15-1.pgdg12+2) on x86_64-pc-linux-gnu, "
    "compiled by gcc (Debian 12.2.0-14+deb12u1) 12.2.0, 64-bit"
)
LOG = logging.getLogger("test.bootstrap.libc")


@pytest.mark.unit
class TestServerLibc:
    @pytest.mark.parametrize(
        ("version", "expected"),
        [
            (MUSL, "musl"),
            ("PostgreSQL 16.16 on x86_64-pc-linux-musl, compiled by gcc (Alpine 14.2.0) 14.2.0, 64-bit", "musl"),
            (GNU, "gnu"),
            ("PostgreSQL 16.4 on aarch64-unknown-linux-gnu, compiled by gcc 12, 64-bit", "gnu"),
            ("PostgreSQL 16.4 on arm-unknown-linux-gnueabihf, compiled by gcc 12, 32-bit", "gnu"),
            ("PostgreSQL 14.13 (Homebrew) on aarch64-apple-darwin23.4.0, compiled by Apple clang 15", None),
            ("PostgreSQL 16.2, compiled by Visual C++ build 1937, 64-bit", None),
            ("", None),
        ],
    )
    def test_reads_the_libc_from_the_platform_in_version(self, version, expected):
        assert server_libc(version) == expected


def _scalars(*values):
    """A connection whose successive ``execute(...).scalar()`` calls return ``values``."""
    conn = MagicMock()
    conn.execute.return_value.scalar.side_effect = list(values)
    return conn


@pytest.mark.unit
class TestWrittenUnderAnotherLibc:
    """With nothing recorded yet, whether the data on an Alpine server was written by a glibc one."""

    def test_a_gnu_server_is_never_assumed_to_follow_another(self):
        conn = _scalars()
        assert bootstrap._written_under_another_libc(conn, "gnu") is False
        conn.execute.assert_not_called()

    def test_a_glibc_collation_version_on_a_musl_server_means_glibc_created_it(self):
        """musl reports no collation version, so a recorded one was written by glibc."""
        assert bootstrap._written_under_another_libc(_scalars(160016, True, False), "musl") is True

    def test_pgvector_already_installed_on_a_musl_server_means_the_debian_image_ran_it(self):
        """The bundled Postgres had no pgvector before this image; Kubernetes ran the Debian one."""
        assert bootstrap._written_under_another_libc(_scalars(160016, False, True), "musl") is True

    def test_neither_sign_means_it_has_always_been_alpine(self):
        assert bootstrap._written_under_another_libc(_scalars(160016, False, False), "musl") is False

    def test_a_server_before_15_has_no_collation_version_to_read(self):
        assert bootstrap._written_under_another_libc(_scalars(140013, False), "musl") is False


@pytest.mark.unit
class TestLibcCollatedIndexesQuery:
    """Each server version gets the one privilege clause it knows (the real-server tests run the local one)."""

    def test_postgres_17_and_later_ask_for_the_maintain_privilege(self):
        query = bootstrap._libc_collated_indexes_query(170002)
        assert "has_table_privilege(i.indrelid, 'MAINTAIN') AS may_rebuild" in query
        assert "pg_has_role" not in query
        assert "d.datlocprovider = 'c'" in query

    @pytest.mark.parametrize("version_num", [160004, 150008, 140013])
    def test_earlier_servers_ask_for_the_table_owners_privileges(self, version_num):
        query = bootstrap._libc_collated_indexes_query(version_num)
        assert "pg_has_role(t.relowner, 'USAGE') AS may_rebuild" in query
        assert "MAINTAIN" not in query

    def test_before_15_every_database_default_is_libc(self):
        assert "datlocprovider" not in bootstrap._libc_collated_indexes_query(140013)


@pytest.mark.unit
class TestForgetGlibcCollationVersion:
    """On musl, the glibc collation version a database carries is cleared, templates included."""

    @staticmethod
    def _statement(conn) -> str:
        return " ".join(str(conn.execute.call_args_list[1].args[0]).split())

    def test_clears_this_database_and_the_two_createdb_reads(self):
        """``CREATE DATABASE`` copies ``template1`` and fails while it carries a version musl can't check."""
        conn = _scalars(160016)

        bootstrap._forget_glibc_collation_version(conn, LOG)

        statement = self._statement(conn)
        assert "datname IN (current_database(), 'template1', 'postgres')" in statement
        assert "datcollversion IS NOT NULL" in statement
        assert "pg_database_collation_actual_version(oid) IS NULL" in statement

    def test_a_refusal_is_logged_with_the_statement_to_run(self, caplog):
        conn = MagicMock()
        conn.execute.side_effect = [MagicMock(scalar=MagicMock(return_value=160016)), Exception("permission denied")]

        with caplog.at_level(logging.INFO):
            bootstrap._forget_glibc_collation_version(conn, LOG)

        message = " ".join(caplog.text.split())
        assert "permission denied" in message
        assert "UPDATE pg_database SET datcollversion = NULL" in message
        assert "'template1', 'postgres'" in message

    def test_a_server_before_15_has_nothing_to_clear(self):
        conn = _scalars(140013)
        bootstrap._forget_glibc_collation_version(conn, LOG)
        assert conn.execute.call_count == 1


@pytest.mark.unit
class TestEnsureDatabaseReady:
    """The check runs with the migrations: before them, so they read sound indexes, and after on a new DB."""

    def _run(self, *, migrate=True, checked_before=bootstrap.LibcCheck.DONE):
        calls = []
        check = MagicMock(side_effect=lambda *a, **k: calls.append("libc") or checked_before)
        with (
            patch.object(bootstrap, "reindex_if_server_libc_changed", check),
            patch.object(bootstrap, "_run_migrations", side_effect=lambda *a, **k: calls.append("migrate")),
        ):
            bootstrap.ensure_database_ready("postgresql+psycopg://u:p@h/db", create_db=False, migrate=migrate)
        return calls

    def test_an_existing_database_is_checked_before_it_is_migrated(self):
        assert self._run() == ["libc", "migrate"]

    def test_a_database_without_app_metadata_is_recorded_after_the_migrations(self):
        assert self._run(checked_before=bootstrap.LibcCheck.NOT_MIGRATED) == ["libc", "migrate", "libc"]

    def test_nothing_runs_when_migrations_are_managed_elsewhere(self):
        assert self._run(migrate=False) == []

    def test_a_failed_rebuild_lets_the_app_boot_and_migrate(self):
        """The app's own boot never blocks on it: the indexes are retried at the next start."""
        assert self._run(checked_before=bootstrap.LibcCheck.FAILED) == ["libc", "migrate"]

    def test_a_failed_rebuild_stops_a_strict_caller_before_the_migrations(self):
        """``docsgpt migrate`` (the Kubernetes postgres-init Job) fails, so the schema stays put."""
        calls = []
        check = MagicMock(side_effect=lambda *a, **k: calls.append("libc") or bootstrap.LibcCheck.FAILED)
        with (
            patch.object(bootstrap, "reindex_if_server_libc_changed", check),
            patch.object(bootstrap, "_run_migrations", side_effect=lambda *a, **k: calls.append("migrate")),
            pytest.raises(bootstrap.TextIndexRebuildError),
        ):
            bootstrap.ensure_database_ready(
                "postgresql+psycopg://u:p@h/db", create_db=False, migrate=True, require_sound_indexes=True
            )
        assert calls == ["libc"]


# --- Against a real server -------------------------------------------------------------------------


@pytest.fixture
def scratch_db(postgresql_proc):
    """A database of its own with ``app_metadata`` and a table indexed under a libc collation.

    Yields the SQLAlchemy URI, a maintenance connection factory for it, and the collated index's name.
    The writes here commit, so they never share the per-worker test database.
    """
    proc = postgresql_proc
    name = f"docsgpt_libc_{uuid.uuid4().hex[:12]}"

    def connect(dbname: str) -> psycopg.Connection:
        return psycopg.connect(
            host=proc.host, port=proc.port, user=proc.user, password=proc.password, dbname=dbname, autocommit=True
        )

    with connect("postgres") as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        with connect(name) as conn:
            # An explicit libc collation, or the database default when that is one (musl clusters
            # import no named locales, but initdb still gives the database en_US.utf8).
            collation = conn.execute(
                "SELECT collname FROM pg_collation WHERE collprovider = 'c' "
                "AND collcollate NOT IN ('C', 'POSIX') ORDER BY collname LIMIT 1"
            ).fetchone() or conn.execute(
                "SELECT 'default' FROM pg_database WHERE datname = current_database() "
                "AND datcollate NOT IN ('C', 'POSIX')"
            ).fetchone()
            if collation is None:
                pytest.skip("the test cluster has no libc collation other than C")
            conn.execute("CREATE TABLE app_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            conn.execute(
                sql.SQL("CREATE TABLE words (word TEXT COLLATE {}, n INT)").format(sql.Identifier(collation[0]))
            )
            conn.execute("CREATE INDEX words_word ON words (word)")
            conn.execute("CREATE INDEX words_n ON words (n)")
            conn.execute("CREATE INDEX words_word_c ON words (word COLLATE \"C\")")
        uri = make_url(
            f"postgresql+psycopg://{proc.user}:{proc.password or ''}@{proc.host}:{proc.port}/{name}"
        ).render_as_string(hide_password=False)
        yield uri, (lambda: connect(name))
    finally:
        with connect("postgres") as conn:
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def _filenodes(connect) -> dict[str, int]:
    """Each index's file: REINDEX gives it a new one."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT relname, pg_relation_filenode(oid) FROM pg_class "
            "WHERE relname IN ('words_word', 'words_n', 'words_word_c', 'app_metadata_pkey', 'theirs_word')"
        ).fetchall()
    return dict(rows)


def _recorded(connect):
    with connect() as conn:
        row = conn.execute("SELECT value FROM app_metadata WHERE key = %s", (SERVER_LIBC_KEY,)).fetchone()
    return row[0] if row else None


def _record(connect, value: str) -> None:
    with connect() as conn:
        conn.execute("INSERT INTO app_metadata (key, value) VALUES (%s, %s)", (SERVER_LIBC_KEY, value))


def _plant_duplicate(connect) -> None:
    """A unique index holding a duplicate, as one the old sort order let a duplicate into would."""
    with connect() as conn:
        conn.execute("INSERT INTO words VALUES ('a', 1), ('a', 2)")
        # Built while the duplicate is hidden by its predicate, then the predicate is widened.
        conn.execute("CREATE UNIQUE INDEX words_unique ON words (word) WHERE n = 1")
        conn.execute("UPDATE pg_index SET indpred = NULL WHERE indexrelid = 'words_unique'::regclass")


@pytest.fixture
def server(monkeypatch):
    """Pretend the server reports ``version()`` as the test sets it.

    The test cluster is no Alpine server, and on Linux its databases carry a glibc collation version, so
    the first-boot heuristic (unit-tested above) is pinned to "always this libc" unless a test says otherwise.
    """
    reported = {"version": MUSL}
    monkeypatch.setattr(bootstrap, "_server_version", lambda conn: reported["version"])
    monkeypatch.setattr(bootstrap, "_written_under_another_libc", lambda conn, libc: False)
    return reported


@pytest.fixture
def shared_db(scratch_db, postgresql_proc):
    """The scratch database shared by two LOGIN roles, as a Supabase or shared database is.

    DocsGPT's role owns ``app_metadata`` and ``words``; another role owns ``theirs``, a table with a text
    index under the same libc collation. Yields DocsGPT's URI and the maintenance connection factory.
    """
    uri, connect = scratch_db
    suffix = uuid.uuid4().hex[:8]
    ours, theirs = f"docsgpt_libc_ours_{suffix}", f"docsgpt_libc_theirs_{suffix}"
    with connect() as conn:
        for role in (ours, theirs):
            conn.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(role)))
        conn.execute(sql.SQL("ALTER TABLE app_metadata OWNER TO {}").format(sql.Identifier(ours)))
        conn.execute(sql.SQL("ALTER TABLE words OWNER TO {}").format(sql.Identifier(ours)))
        conn.execute("CREATE TABLE theirs (LIKE words)")
        conn.execute("CREATE INDEX theirs_word ON theirs (word)")
        conn.execute(sql.SQL("ALTER TABLE theirs OWNER TO {}").format(sql.Identifier(theirs)))
    try:
        yield make_url(uri).set(username=ours, password=None).render_as_string(hide_password=False), connect
    finally:
        with connect() as conn:
            roles = sql.SQL(", ").join(sql.Identifier(role) for role in (ours, theirs))
            conn.execute(sql.SQL("REASSIGN OWNED BY {} TO CURRENT_USER").format(roles))
            conn.execute(sql.SQL("DROP OWNED BY {}").format(roles))
            conn.execute(sql.SQL("DROP ROLE {}").format(roles))


class TestAgainstARealServer:
    def test_the_first_check_records_the_libc_and_rebuilds_nothing(self, scratch_db, server):
        uri, connect = scratch_db
        before = _filenodes(connect)

        assert reindex_if_server_libc_changed(uri, LOG) is LibcCheck.DONE

        assert _recorded(connect) == "musl"
        assert _filenodes(connect) == before

    def test_the_same_libc_rebuilds_nothing(self, scratch_db, server):
        uri, connect = scratch_db
        _record(connect, "musl")
        before = _filenodes(connect)

        reindex_if_server_libc_changed(uri, LOG)

        assert _filenodes(connect) == before

    @pytest.mark.parametrize(("recorded", "now"), [("gnu", MUSL), ("musl", GNU)])
    def test_a_changed_libc_rebuilds_only_the_libc_collated_indexes_in_either_direction(
        self, scratch_db, server, recorded, now, caplog
    ):
        uri, connect = scratch_db
        _record(connect, recorded)
        server["version"] = now
        before = _filenodes(connect)

        with caplog.at_level(logging.INFO):
            reindex_if_server_libc_changed(uri, LOG)

        after = _filenodes(connect)
        assert after["words_word"] != before["words_word"]
        assert after["words_n"] == before["words_n"], "an integer index does not depend on the libc"
        assert after["words_word_c"] == before["words_word_c"], "the C collation sorts by bytes everywhere"
        assert _recorded(connect) == server_libc(now)
        assert "words_word" in caplog.text

    def test_with_nothing_recorded_data_written_under_glibc_is_rebuilt(self, scratch_db, server, monkeypatch):
        uri, connect = scratch_db
        monkeypatch.setattr(bootstrap, "_written_under_another_libc", lambda conn, libc: True)
        before = _filenodes(connect)

        reindex_if_server_libc_changed(uri, LOG)

        assert _filenodes(connect)["words_word"] != before["words_word"]
        assert _recorded(connect) == "musl"

    def test_an_index_that_fails_to_rebuild_leaves_the_rebuild_marked_unfinished_for_the_next_boot(
        self, scratch_db, server, caplog
    ):
        """A unique index the old order let a duplicate into cannot be rebuilt until the duplicate goes."""
        uri, connect = scratch_db
        _record(connect, "gnu")
        _plant_duplicate(connect)

        with caplog.at_level(logging.INFO):
            assert reindex_if_server_libc_changed(uri, LOG) is LibcCheck.FAILED

        assert _recorded(connect) == bootstrap.LIBC_REBUILDING
        assert "words_unique" in caplog.text and "REINDEX" in caplog.text
        assert "postgres-init" in caplog.text, "the advice covers Kubernetes, where nothing restarts the Job"

    def test_an_index_another_role_owns_is_skipped_not_failed(self, shared_db, server, caplog):
        """One ``must be owner`` would leave the marker unfinished and fail every ``docsgpt migrate``."""
        uri, connect = shared_db
        _record(connect, "gnu")
        before = _filenodes(connect)

        with caplog.at_level(logging.INFO):
            assert reindex_if_server_libc_changed(uri, LOG) is LibcCheck.DONE

        after = _filenodes(connect)
        assert after["words_word"] != before["words_word"]
        assert after["theirs_word"] == before["theirs_word"]
        assert _recorded(connect) == "musl"
        skipped = [r for r in caplog.records if r.levelno == logging.WARNING and "theirs_word" in r.getMessage()]
        assert len(skipped) == 1
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    @pytest.mark.parametrize("now", [MUSL, GNU])
    def test_an_unfinished_rebuild_is_redone_on_any_libc(self, scratch_db, server, now):
        """Rolling the image back after a partial rebuild leaves indexes in the other order: rebuild them."""
        uri, connect = scratch_db
        _record(connect, bootstrap.LIBC_REBUILDING)
        server["version"] = now
        before = _filenodes(connect)

        assert reindex_if_server_libc_changed(uri, LOG) is LibcCheck.DONE

        assert _filenodes(connect)["words_word"] != before["words_word"]
        assert _recorded(connect) == server_libc(now)

    def test_a_partial_rebuild_rolled_back_to_glibc_is_rebuilt_there(self, scratch_db, server):
        uri, connect = scratch_db
        _record(connect, "gnu")
        _plant_duplicate(connect)
        reindex_if_server_libc_changed(uri, LOG)  # musl: words_word rebuilt, words_unique fails
        mid = _filenodes(connect)

        server["version"] = GNU
        reindex_if_server_libc_changed(uri, LOG)

        assert _filenodes(connect)["words_word"] != mid["words_word"], "rebuilt back in glibc order"

    def test_a_database_not_migrated_yet_is_left_for_after_the_migrations(self, scratch_db, server):
        uri, connect = scratch_db
        with connect() as conn:
            conn.execute("DROP TABLE app_metadata")

        assert reindex_if_server_libc_changed(uri, LOG) is LibcCheck.NOT_MIGRATED

    def test_app_metadata_is_found_through_the_search_path(self, scratch_db, server):
        """As Alembic and AppMetadataRepository find it, in whichever schema the URI's search_path names."""
        uri, connect = scratch_db
        with connect() as conn:
            conn.execute("CREATE SCHEMA app")
            conn.execute("ALTER TABLE public.app_metadata SET SCHEMA app")
        app_uri = make_url(uri).update_query_dict({"options": "-csearch_path=app"}).render_as_string(
            hide_password=False
        )

        assert reindex_if_server_libc_changed(app_uri, LOG) is LibcCheck.DONE

        with connect() as conn:
            assert conn.execute("SELECT value FROM app.app_metadata WHERE key = %s", (SERVER_LIBC_KEY,)).fetchone()

    def test_an_unknown_platform_is_neither_recorded_nor_rebuilt(self, scratch_db, server):
        uri, connect = scratch_db
        server["version"] = "PostgreSQL 16.2 on aarch64-apple-darwin23.4.0, compiled by Apple clang 15"
        before = _filenodes(connect)

        assert reindex_if_server_libc_changed(uri, LOG) is LibcCheck.DONE

        assert _recorded(connect) is None
        assert _filenodes(connect) == before

    def test_a_check_that_breaks_off_after_reaching_the_database_counts_as_failed(
        self, scratch_db, server, monkeypatch
    ):
        """A dropped connection mid-rebuild leaves stale indexes, so a strict caller must not migrate past it."""
        from sqlalchemy.exc import OperationalError

        uri, connect = scratch_db
        _record(connect, "gnu")
        before = _filenodes(connect)

        def dropped(conn, log):
            raise OperationalError("SELECT ...", {}, Exception("server closed the connection unexpectedly"))

        monkeypatch.setattr(bootstrap, "_reindex_libc_collated", dropped)

        assert reindex_if_server_libc_changed(uri, LOG) is LibcCheck.FAILED
        assert _recorded(connect) == bootstrap.LIBC_REBUILDING
        assert _filenodes(connect) == before

        migrations = MagicMock()
        with (
            patch.object(bootstrap, "_run_migrations", migrations),
            pytest.raises(bootstrap.TextIndexRebuildError),
        ):
            bootstrap.ensure_database_ready(uri, create_db=False, migrate=True, require_sound_indexes=True)
        migrations.assert_not_called()

    def test_an_unreachable_server_never_stops_the_boot(self, caplog):
        with caplog.at_level(logging.WARNING):
            assert reindex_if_server_libc_changed("postgresql+psycopg://u:p@127.0.0.1:1/none", LOG) is LibcCheck.DONE
        assert "libc" in caplog.text

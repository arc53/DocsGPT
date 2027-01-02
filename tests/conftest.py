"""Root pytest fixtures for the DocsGPT backend suite.

Postgres fixture strategy
-------------------------

Regular unit tests get a Postgres connection from the ``pg_conn`` fixture
below, which is backed by ``pytest-postgresql``. That plugin spins up an
ephemeral ``pg_ctl``-managed cluster in a temp directory and tears it
down at the end of the session, so CI only needs Postgres *binaries*
installed, not a running service.

Alembic migrations run ONCE per session (per xdist worker) into the
cluster's template database via the ``load=`` hook on ``postgresql_proc``.
Each worker then clones that template once (``CREATE DATABASE .. TEMPLATE``)
and every test shares the clone: ``pg_conn`` wraps the test in a
transaction that rolls back, which is all the isolation most tests need.
Cloning per test cost far more than the tests themselves.

Tests that commit — background work on other threads, code that opens its
own engine, migrations running DDL — are marked ``fresh_db`` and get a
database cloned for them alone, as every test used to. A test that commits
without the marker fails at teardown, naming the tables it left rows in,
and the shared database is cloned again for the tests after it.

No mongomock. The ``mock_mongo_db`` fixture that used to live here was
removed as part of the Mongo→Postgres cutover. Tests that still
reference it will fail with "fixture not found" until the corresponding
route handler is migrated to a repository read.
"""

from __future__ import annotations

import os

# Disable the app's self-bootstrap (AUTO_CREATE_DB / AUTO_MIGRATE) before
# any ``application.*`` module is imported. ``docsgpt/app.py`` runs
# ``ensure_database_ready`` at import time using whatever ``POSTGRES_URI``
# is set in the environment — which in dev is the operator's local DB, not
# the ephemeral ``pytest-postgresql`` cluster that the fixtures below spin
# up. Tests manage their own schema via the ``pg_engine`` fixture
# (subprocess ``alembic upgrade head`` against the per-test URI), so the
# import-time bootstrap would at best be redundant and at worst would
# mutate the operator's dev DB. ``setdefault`` so a test run can still
# opt back in by setting the env var explicitly.
os.environ.setdefault("AUTO_MIGRATE", "false")
os.environ.setdefault("AUTO_CREATE_DB", "false")
os.environ.setdefault("AUTO_VECTOR_SCHEMA", "false")
# Execution traces write to ``request_traces`` through their own DB session
# when a request finishes. Off by default so unrelated tests never touch a
# database through that path; tracing tests switch it on explicitly.
os.environ.setdefault("TRACES_ENABLED", "false")
# A dev .env often turns conversation insights on; tests that need them say so.
os.environ.setdefault("DECISION_ANALYTICS_ENABLED", "false")
# The parse cache reads and writes ``parsed_files`` through its own DB session,
# which would reach the operator's dev database from any test that parses a
# file. Off by default; the parse-cache tests switch it on against pg_conn.
os.environ.setdefault("PARSE_CACHE_ENABLED", "false")
# Importing ``docsgpt.app`` pins the embedding model in whatever database
# ``POSTGRES_URI`` names, unless the environment names the model. Name the
# settings default, so importing the app from a test writes to no database
# and every worker embeds with the same model whichever test imported it first.
os.environ.setdefault("EMBEDDINGS_NAME", "huggingface_sentence-transformers/all-mpnet-base-v2")

import atexit
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock

import psycopg
import pytest
from pytest_postgresql import factories
from pytest_postgresql.executors import NoopExecutor, PostgreSQLExecutor
from pytest_postgresql.janitor import DatabaseJanitor
from sqlalchemy import create_engine


# Settings and ``docsgpt/app.py``'s ``load_dotenv`` read ``.env`` from the
# checkout, so a developer's (pgvector, GraphRAG, VAPID keys, a provider key)
# would leak into every test, which CI, having none, never sees. Point both at
# an empty file of this process's own, before anything imports ``docsgpt``
# (this file imports it only inside fixtures). ``tests/integration`` puts the
# developer's file back, since those tests run against the database it names.
DEVELOPER_ENV_FILE = os.environ.get("DOCSGPT_ENV_FILE")
_fd, _EMPTY_ENV_FILE = tempfile.mkstemp(prefix="docsgpt-tests-", suffix=".env")
os.close(_fd)
atexit.register(lambda: os.path.exists(_EMPTY_ENV_FILE) and os.remove(_EMPTY_ENV_FILE))
os.environ["DOCSGPT_ENV_FILE"] = _EMPTY_ENV_FILE


# ---------------------------------------------------------------------------
# Postgres fixtures (ephemeral cluster via pytest-postgresql)
# ---------------------------------------------------------------------------

_ALEMBIC_INI = Path(__file__).resolve().parent.parent / "docsgpt" / "alembic.ini"


def _migrate_template_db(host, port, user, dbname, password, **kwargs) -> None:
    """Run alembic ``upgrade head`` into the session's template database.

    Called once per session by pytest-postgresql's ``load=`` hook (against
    the template DB, before any test runs). Runs in a subprocess so the
    parent process never imports application settings with this URI cached.

    ``**kwargs`` swallows keywords newer plugin releases hand to loaders --
    9.0.0 added ``autocommit``, which broke every DB test on a plugin bump
    alone. They describe the connection the caller already gave us, so
    ignoring them keeps one signature working across versions instead of
    pinning the plugin back.
    """
    url = (
        f"postgresql+psycopg://{user}:{password or ''}@{host}:{port}/{dbname}"
    )
    subprocess.check_call(
        [sys.executable, "-m", "alembic", "-c", str(_ALEMBIC_INI), "upgrade", "head"],
        timeout=120,
        env={**os.environ, "POSTGRES_URI": url},
    )


# ``postgresql_proc`` starts a fresh ``pg_ctl`` cluster once per session and
# migrates its template database (see ``_migrate_template_db``). ``postgresql``
# hands out the worker's shared clone of that template, or a clone of its own
# for a ``fresh_db`` test. We layer our own SQLAlchemy engine + rolled-back
# transaction on top for test isolation.
postgresql_proc = factories.postgresql_proc(load=[_migrate_template_db])

_TABLES_SQL = """
    SELECT format('%I.%I', schemaname, tablename) FROM pg_tables
    WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
    ORDER BY 1
"""

# What DDL could change and leave behind: the objects, and every column's
# place, type, nullability and default.
_SCHEMA_SQL = """
    SELECT
        (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname NOT LIKE 'pg\\_%' AND n.nspname <> 'information_schema'),
        (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
         WHERE n.nspname NOT LIKE 'pg\\_%' AND n.nspname <> 'information_schema'),
        (SELECT count(*) FROM pg_trigger WHERE NOT tgisinternal),
        (SELECT count(*) FROM pg_constraint co JOIN pg_namespace n ON n.oid = co.connamespace
         WHERE n.nspname NOT LIKE 'pg\\_%' AND n.nspname <> 'information_schema'),
        (SELECT count(*) FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
         WHERE n.nspname NOT LIKE 'pg\\_%' AND n.nspname <> 'information_schema'),
        (SELECT md5(string_agg(
             format('%s.%s:%s:%s:%s:%s', c.relname, a.attname, a.attnum,
                    format_type(a.atttypid, a.atttypmod), a.attnotnull, pg_get_expr(d.adbin, d.adrelid)),
             ',' ORDER BY c.relname, a.attnum))
         FROM pg_attribute a
         JOIN pg_class c ON c.oid = a.attrelid AND c.relkind IN ('r', 'p')
         JOIN pg_namespace n ON n.oid = c.relnamespace
         LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
         WHERE a.attnum > 0 AND NOT a.attisdropped
           AND n.nspname NOT LIKE 'pg\\_%' AND n.nspname <> 'information_schema')
"""


def _janitor(
    proc: PostgreSQLExecutor | NoopExecutor, dbname: str, *, empty: bool = False
) -> DatabaseJanitor:
    """Clone the migrated template unless a test needs to bootstrap an empty database."""
    return DatabaseJanitor(
        user=proc.user,
        host=proc.host,
        port=proc.port,
        dbname=dbname,
        template_dbname="template0" if empty else proc.template_dbname,
        maintenance_dbname=proc.maintenance_dbname,
        password=proc.password,
    )


def _connect(proc, dbname: str, options: str = "", **kwargs) -> psycopg.Connection:
    return psycopg.connect(
        dbname=dbname,
        user=proc.user,
        password=proc.password,
        host=proc.host,
        port=proc.port,
        options=f"{proc.options} {options}".strip(),
        **kwargs,
    )


class _SharedDatabase:
    """The worker's clone of the template, shared by every test without ``fresh_db``.

    ``fingerprint`` is what a test must leave as it found: the row count of
    every table, the content of the tables the migrations seed, and the shape
    of the schema (see ``_SCHEMA_SQL``). Counting is cheap here because the
    tables are empty between tests.
    """

    def __init__(self, proc) -> None:
        self.proc = proc
        self.dbname = proc.dbname
        self.janitor = _janitor(proc, self.dbname)
        self.janitor.init()
        with self.connect() as conn:
            tables = [row[0] for row in conn.execute(_TABLES_SQL)]
            counts = self._counts(conn, tables)
            self.seeded = [table for table in tables if counts[table]]
            self.baseline = self.fingerprint(conn)

    def connect(self, **kwargs) -> psycopg.Connection:
        return _connect(self.proc, self.dbname, autocommit=True, **kwargs)

    @staticmethod
    def _counts(conn, tables) -> dict:
        union = " UNION ALL ".join(f"SELECT '{table}', count(*) FROM {table}" for table in tables)
        return dict(conn.execute(union).fetchall())

    def fingerprint(self, conn) -> dict:
        tables = [row[0] for row in conn.execute(_TABLES_SQL)]
        state = {
            "tables": tuple(tables),
            "rows": self._counts(conn, tables),
            "schema": conn.execute(_SCHEMA_SQL).fetchone(),
        }
        for table in self.seeded:
            if table in state["rows"]:
                state[table] = conn.execute(
                    f"SELECT md5(coalesce(string_agg(t::text, ',' ORDER BY t::text), '')) FROM {table} t"
                ).fetchone()[0]
        return state

    def leaks(self) -> list:
        """What the last test left behind; empty when the database is as it started.

        Also ends any connection the test left open, as dropping its database
        used to, so they can't pile up across tests.
        """
        with self.connect(options="-c statement_timeout=10000") as conn:
            conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid()"
            )
            state = self.fingerprint(conn)
        if state == self.baseline:
            return []
        if state["tables"] != self.baseline["tables"] or state["schema"] != self.baseline["schema"]:
            return ["the schema"]
        return sorted(
            {table for table, n in state["rows"].items() if n != self.baseline["rows"].get(table)}
            | {table for table in self.seeded if state.get(table) != self.baseline.get(table)}
        )

    def reclone(self) -> None:
        from docsgpt.vectorstore import pgconn

        self.janitor.drop()
        self.janitor.init()
        # Pools opened on the dropped database hold dead connections.
        pgconn._POOLS.clear()


def pytest_addoption(parser):
    """``--shard INDEX/TOTAL`` runs one slice of the suite; CI runs the slices as parallel jobs."""
    parser.addoption(
        "--shard",
        default=None,
        metavar="INDEX/TOTAL",
        help="run only this slice of the suite, such as 2/3 (test files are dealt out by test count)",
    )


def _keep_shard(config, items) -> None:
    """Deselect the tests whose file belongs to another shard."""
    value = config.getoption("--shard")
    if not value:
        return
    from tests.sharding import assign_shards, parse_shard

    try:
        index, total = parse_shard(value)
    except ValueError as error:
        raise pytest.UsageError(str(error)) from None
    files = [item.nodeid.split("::", 1)[0] for item in items]
    shards = assign_shards(files, total)
    kept = [item for item, file in zip(items, files) if shards[file] == index]
    dropped = [item for item, file in zip(items, files) if shards[file] != index]
    if dropped:
        config.hook.pytest_deselected(items=dropped)
        items[:] = kept


def pytest_collection_modifyitems(config, items):
    """Keep this job's shard, and give every migration test a database of its own.

    Migration tests run DDL and commit through Alembic, so each gets ``fresh_db``.
    """
    _keep_shard(config, items)
    for item in items:
        if item.path.name.startswith("test_migration_"):
            item.add_marker(pytest.mark.fresh_db)


@pytest.fixture(scope="session")
def _shared_database(postgresql_proc):
    database = _SharedDatabase(postgresql_proc)
    yield database
    database.janitor.drop()


@pytest.fixture()
def postgresql(
    request: pytest.FixtureRequest,
    postgresql_proc: PostgreSQLExecutor | NoopExecutor,
    _shared_database: _SharedDatabase,
) -> Iterator[psycopg.Connection]:
    """Use the worker's database or an isolated clone for tests marked ``fresh_db``."""
    fresh = request.node.get_closest_marker("fresh_db")
    if fresh:
        name = f"{postgresql_proc.dbname}_fresh"
        with _janitor(postgresql_proc, name, empty=fresh.kwargs.get("empty", False)):
            conn = _connect(postgresql_proc, name)
            yield conn
            conn.close()
        return

    conn = _connect(postgresql_proc, _shared_database.dbname)
    yield conn
    conn.close()
    try:
        leaks = _shared_database.leaks()
    except psycopg.Error as exc:
        leaks = [f"a database the guard could not read ({exc.__class__.__name__})"]
    if leaks:
        _shared_database.reclone()
        pytest.fail(
            f"The test committed to the shared test database ({', '.join(leaks)}). "
            "Mark it `@pytest.mark.fresh_db` to give it a database of its own.",
            pytrace=False,
        )


@pytest.fixture(scope="session")
def _cluster_has_pgvector(postgresql_proc) -> bool:
    """Whether the test cluster's Postgres has the pgvector extension to install (CI adds it)."""
    with _connect(postgresql_proc, "postgres") as conn:
        row = conn.execute("SELECT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'vector')").fetchone()
        return bool(row[0])


@pytest.fixture()
def requires_pgvector(_cluster_has_pgvector) -> None:
    """Skip a test that needs pgvector before a database is cloned for it, when the cluster has none.

    Use it as ``@pytest.mark.usefixtures("requires_pgvector")``, which runs it ahead of ``postgresql``.
    """
    if not _cluster_has_pgvector:
        pytest.skip("pgvector extension unavailable on the test cluster")


@pytest.fixture(scope="session")
def _cluster_has_pg_trgm(postgresql_proc) -> bool:
    """Whether the test cluster's Postgres ships the pg_trgm extension (contrib), which migration 0074 indexes with."""
    with _connect(postgresql_proc, "postgres") as conn:
        row = conn.execute("SELECT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'pg_trgm')").fetchone()
        return bool(row[0])


@pytest.fixture()
def requires_pg_trgm(_cluster_has_pg_trgm) -> None:
    """Skip a test that needs pg_trgm (the catalog's name index) when the cluster has none.

    Without it migration 0074 leaves the index out, as it does for a role that may not create the extension.
    Use it as ``@pytest.mark.usefixtures("requires_pg_trgm")``.
    """
    if not _cluster_has_pg_trgm:
        pytest.skip("pg_trgm extension unavailable on the test cluster")


def _sqlalchemy_url(pg_conn_info) -> str:
    return (
        "postgresql+psycopg://"
        f"{pg_conn_info.user}:{pg_conn_info.password or ''}"
        f"@{pg_conn_info.host}:{pg_conn_info.port}/{pg_conn_info.dbname}"
    )


@pytest.fixture(scope="session")
def _alembic_ini_path() -> Path:
    return Path(__file__).resolve().parent.parent / "docsgpt" / "alembic.ini"


@pytest.fixture()
def pg_engine(postgresql, monkeypatch):
    """Per-test SQLAlchemy engine against a fresh ephemeral Postgres DB.

    The database is a clone of the session's already-migrated template
    (see ``_migrate_template_db``), so the full schema is present without
    running alembic here. ``POSTGRES_URI`` is patched in the environment
    for the duration of the test so any code that reads it via
    ``docsgpt.core.settings`` sees the ephemeral DB.
    """
    url = _sqlalchemy_url(postgresql.info)
    monkeypatch.setenv("POSTGRES_URI", url)

    # Reset the settings cache so the new POSTGRES_URI is picked up if the
    # settings module is already imported.
    from docsgpt.core import settings as settings_module

    monkeypatch.setattr(settings_module.settings, "POSTGRES_URI", url, raising=False)

    engine = create_engine(url)
    yield engine
    engine.dispose()


@pytest.fixture()
def pg_conn(pg_engine):
    """Per-test connection wrapped in a transaction that always rolls back."""
    conn = pg_engine.connect()
    txn = conn.begin()
    yield conn
    txn.rollback()
    conn.close()


# ---------------------------------------------------------------------------
# Generic unit-test fixtures (no DB, no Mongo)
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_real_redis(monkeypatch):
    """Force the Redis-absent baseline CI has.

    CI runs without a Redis service, so ``get_redis_instance()`` /
    ``get_pubsub_redis_instance()`` return None there. A dev machine with
    a live localhost Redis diverges: code under test silently reads and
    writes real keys, leaking state between tests and between runs (seen
    with the ``openai_inline_file:*`` upload cache). Flipping the
    creation-failed flags makes the real accessors return None everywhere
    regardless of import style — consumers that did ``from
    docsgpt.cache import get_redis_instance`` still hit these module
    globals at call time. Tests that want Redis behavior keep injecting
    fakes by patching the accessor at the consumer module, which bypasses
    this guard. A test targeting the accessor's own construction path
    must reset the two flags first.
    """
    monkeypatch.setattr("docsgpt.cache._redis_instance", None)
    monkeypatch.setattr("docsgpt.cache._redis_creation_failed", True)


class _InlineExecutor:
    """A ``ThreadPoolExecutor`` that runs each call where it is submitted."""

    def __init__(self, *args, **kwargs) -> None:
        pass

    def submit(self, fn, /, *args, **kwargs):
        from concurrent.futures import Future

        future = Future()
        try:
            future.set_result(fn(*args, **kwargs))
        except Exception as error:
            future.set_exception(error)
        return future

    def shutdown(self, wait=True, **kwargs) -> None:
        pass


@pytest.fixture(autouse=True)
def _no_background_writes(monkeypatch):
    """Run a stream's background writes (its journal, its log rows) on the test's own thread.

    A test hands the code one database connection, which two threads can't
    share, and undoes its patches when it ends, which a write still queued would
    miss. The tests of the threads themselves bring the real executor back.
    """
    monkeypatch.setattr("docsgpt.streaming.message_journal.ThreadPoolExecutor", _InlineExecutor)
    monkeypatch.setattr("docsgpt.storage.db.deferred._inline", True)


@pytest.fixture(autouse=True)
def _no_cached_vector_side_tables():
    """Start every test without pgvector's per-process answers ("which side tables exist", what was compacted).

    The answer is cached per DSN and table, and unit tests share a fake DSN, so
    one test's mocked connection would otherwise decide what the next one sees.
    """
    module = sys.modules.get("docsgpt.vectorstore.pgvector")
    if module is not None:
        for cache in (module._SIDE_TABLES, module._COMPACTED):
            cache.clear()
    yield
    # A live test's helper pool is keyed by its DSN, which the next live test on the worker can share
    # (same host, port and database name): close it, so no test inherits another's pool and its size.
    pgconn = sys.modules.get("docsgpt.vectorstore.pgconn")
    if pgconn is not None and (pgconn._HELPER_POOLS or pgconn._HELPER_EXECUTORS):
        for pool in list(pgconn._HELPER_POOLS.values()):
            try:
                pool.close()
            except Exception:
                # Its database may already be dropped with the test; the pool is discarded either way.
                pass
        for executor in list(pgconn._HELPER_EXECUTORS.values()):
            executor.shutdown(wait=False)
        pgconn._HELPER_POOLS.clear()
        pgconn._HELPER_EXECUTORS.clear()


@pytest.fixture(autouse=True)
def _no_cached_app_engine(monkeypatch):
    """Start every test without the app's process-wide engine, and dispose the one it made.

    ``get_engine()`` binds to ``POSTGRES_URI`` as it stood on first use and
    keeps that engine for the process, so where a test's unpatched writes
    (activity logs, audit events) landed used to depend on which test ran
    first on the worker. Now a database test's writes reach its own database
    every time, and the shared one's guard names the test.
    """
    from docsgpt.storage.db import engine as engine_module
    from docsgpt.storage.db import source_store

    # Importing the app in a pg_conn test must not commit an installation
    # baseline to the shared database or bind later tests to that store.
    # Boot tests call the real record_baseline on their own transaction.
    monkeypatch.setattr(source_store, "record_baseline", lambda: None)
    monkeypatch.setattr(source_store, "_baseline", None)
    monkeypatch.setattr(source_store, "_next_retry", 0.0)
    monkeypatch.setattr(engine_module, "_engine", None)
    yield
    if engine_module._engine is not None:
        engine_module._engine.dispose()


@pytest.fixture(autouse=True)
def _no_worker_delegation(monkeypatch):
    """Embed in-process during tests, the way CI has no worker to embed on.

    ``EMBEDDINGS_DELEGATE_TO_WORKER`` ships on, so an unmocked embed would
    publish to a broker nobody is consuming and block for
    ``EMBEDDINGS_DELEGATE_TIMEOUT`` before failing -- a minute per call, and a
    pass/fail that depends on whether the developer happens to have a worker
    running. Tests covering delegation patch the setting back on themselves.
    """
    from docsgpt.core.settings import settings

    monkeypatch.setattr(settings, "EMBEDDINGS_DELEGATE_TO_WORKER", False, raising=False)
    monkeypatch.setattr("docsgpt.cache._pubsub_redis_instance", None)
    monkeypatch.setattr("docsgpt.cache._pubsub_redis_creation_failed", True)


@pytest.fixture(autouse=True)
def _no_request_preflight(monkeypatch):
    """Create connector sources without listing their selection first.

    A request that creates one lists the selection through the real connector
    to size it (``INGEST_PREFLIGHT_TIMEOUT``), which no route test has a
    provider for: the listing would try the network and wait out the client's
    retries. Tests of the check turn it back on with a stand-in loader.
    """
    from docsgpt.core.settings import settings

    monkeypatch.setattr(settings, "INGEST_PREFLIGHT_TIMEOUT", 0, raising=False)


@pytest.fixture(autouse=True)
def _decisions_off(monkeypatch):
    """Run with the decision model off (``DECISION_MODE=none``), a fresh client and unwritten usage counts.

    Unset, the mode is ``local``, where the first call downloads and loads the
    model, or ``api`` when a developer's ``.env`` sets ``DECISION_BASE_URL``. No
    test may do either: the decision tests switch the mode back on themselves,
    with fake engines or a mock transport, or install ``FakeDecider``.
    """
    from docsgpt.core.settings import settings

    monkeypatch.setattr(settings, "DECISION_MODE", "none", raising=False)
    monkeypatch.setattr(settings, "DECISION_BASE_URL", None, raising=False)
    monkeypatch.setattr("docsgpt.decisions._client", None)
    # Usage counts stay in memory: a flush timer would write them to whatever
    # database a later test, or the developer's .env, points at.
    monkeypatch.setattr("docsgpt.decisions.usage.FLUSH_SECONDS", 0)
    monkeypatch.setattr("docsgpt.decisions.usage._counts", {})


@pytest.fixture(autouse=True)
def _no_active_decision_record():
    """Start every test with no decision record active.

    A stream generator a test leaves half-consumed keeps the record it
    activated set in this thread until it is collected, which a later test on
    the same worker would otherwise see.
    """
    from docsgpt.decisions import record

    token = record._current.set(None)
    yield
    try:
        record._current.reset(token)
    except ValueError:
        record._current.set(None)


@pytest.fixture(autouse=True)
def _no_stored_floor(monkeypatch):
    """Run with no guardrails floor, and without reading one from a database.

    Every agent turn reads the floor through a per-process cache, so an unset
    cache would read whatever database the developer's ``.env`` points at.
    Here it holds "no floor" until a test sets ``_floor`` itself or calls
    ``floor.invalidate()`` to read the floor it stored.
    """
    monkeypatch.setattr("docsgpt.guardrails.floor._floor", None)
    monkeypatch.setattr("docsgpt.guardrails.floor._expires", float("inf"))


@pytest.fixture(autouse=True)
def _no_stored_visuals_mode(monkeypatch):
    """Run with ``INLINE_VISUALS`` deciding, and without reading an admin's choice from a database.

    Like ``_no_stored_floor``; ``docsgpt.visuals.mode.invalidate()`` brings the read back.
    """
    monkeypatch.setattr("docsgpt.visuals.mode._mode", None)
    monkeypatch.setattr("docsgpt.visuals.mode._expires", float("inf"))


@pytest.fixture(autouse=True)
def _no_content_score_store(monkeypatch):
    """Keep prompt-injection scoring off any database and broker.

    The scorer caches scores in ``content_scores``, reads the sources' owner
    allowlists and queues background scoring; here the cache is empty, writes
    and queued texts go nowhere and no text is allowed. Tests of those paths
    patch them back themselves.
    """
    monkeypatch.setattr("docsgpt.guardrails.injection_scoring._load", lambda hashes, scorer: {})
    monkeypatch.setattr("docsgpt.guardrails.injection_scoring._store", lambda rows: None)
    monkeypatch.setattr("docsgpt.guardrails.injection_scoring._touch", lambda hashes, scorer: None)
    monkeypatch.setattr("docsgpt.guardrails.injection_scoring._touch_later", lambda hashes, scorer: None)
    monkeypatch.setattr("docsgpt.guardrails.injection_scoring._queue", lambda texts, max_windows=None: None)
    monkeypatch.setattr("docsgpt.guardrails.injection_scoring.allowed_hashes", lambda source_ids: {})


# Hosts a test may reach: the model files the tokenizer tests load on purpose
# (and skip without). Their downloads redirect to the ``hf.co`` CDN.
_NETWORK_ALLOWED = ("huggingface.co", "hf.co", "openaipublic.blob.core.windows.net")


def _is_loopback(host) -> bool:
    host = str(host or "")
    return host in ("", "localhost", "::1", "0.0.0.0") or host.startswith("127.") or host.endswith(".localhost")


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """Refuse any connection or DNS lookup that leaves the machine, and fail the test that tried.

    A test that called a real provider passed for months because the code
    under test swallowed the error, until the hosted model ran out of credit
    and a 402 broke it. Every lookup and connection now stays local or goes
    to ``_NETWORK_ALLOWED`` (by the addresses those names resolve to), and an
    attempt that code under test caught still fails the test at teardown,
    naming the host. Mock the call instead: ``mock_llm_creator`` for a model,
    ``public_dns`` for the SSRF check on a user's base URL.
    """
    import socket

    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    allowed_addresses: set = set()
    attempts: list = []

    def getaddrinfo(host, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        if _is_loopback(name):
            return real_getaddrinfo(host, *args, **kwargs)
        if isinstance(name, str):
            # A name DNS can't carry fails here, as in the real resolver, before any lookup.
            name.encode("idna")
            if name.rstrip(".").endswith(_NETWORK_ALLOWED):
                results = real_getaddrinfo(host, *args, **kwargs)
                allowed_addresses.update(info[4][0] for info in results)
                return results
        attempts.append(f"DNS lookup of {name}")
        raise socket.gaierror(socket.EAI_NONAME, f"tests may not reach {name}")

    def _refused(sock, address) -> bool:
        if sock.family not in (socket.AF_INET, socket.AF_INET6):
            return False
        host = address[0]
        if _is_loopback(host) or host in allowed_addresses:
            return False
        attempts.append(f"connection to {host}:{address[1]}")
        return True

    def connect(sock, address, *args):
        if _refused(sock, address):
            raise ConnectionRefusedError(f"tests may not reach {address[0]}")
        return real_connect(sock, address, *args)

    def connect_ex(sock, address, *args):
        if _refused(sock, address):
            return 111  # ECONNREFUSED
        return real_connect_ex(sock, address, *args)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    yield
    if attempts:
        pytest.fail("The test tried to reach the network: " + "; ".join(dict.fromkeys(attempts)), pytrace=False)


@pytest.fixture(autouse=True)
def _graphrag_off_by_default(monkeypatch):
    """Run with GraphRAG at its shipped default (off), as CI does.

    Every agent that gets a search tool checks its sources for a graph, and
    that check reads the configured vector database. A dev ``.env`` enabling
    GraphRAG sent unrelated agent tests to the developer's real database and
    left a pool to it in ``pgconn._POOLS``, failing a live test that asserts it
    owns the only pool. Tests that exercise GraphRAG turn it on themselves.
    """
    from docsgpt.core.settings import settings

    monkeypatch.setattr(settings, "GRAPHRAG_ENABLED", False, raising=False)


@pytest.fixture
def syncs_due(monkeypatch):
    """A scheduled source the scheduler has not handled yet is due now.

    ``sync_worker`` queues a source at its own slot, at the earliest a full
    period after its last sync, so a source a test has just made is not due
    for a day or more. For the tests of what a tick does with a source
    (who pays, what is skipped, how it is queued), this makes the first tick
    after the source is made find it due. Once handled it is on its real
    schedule again: a second tick does not queue it twice.
    """
    from docsgpt.parser import sync_schedule

    real = sync_schedule.next_due

    def _due(source_id, frequency, *, scheduled_at, synced_at):
        return real(source_id, frequency, scheduled_at=scheduled_at, synced_at=synced_at if scheduled_at else None)

    monkeypatch.setattr(sync_schedule, "next_due", _due)


@pytest.fixture
def mock_llm():
    llm = Mock()
    llm.gen_stream = Mock()
    llm._supports_tools = True
    llm._supports_structured_output = Mock(return_value=False)
    llm.__class__.__name__ = "MockLLM"
    # Mirror BaseLLM.__init__: real LLMCreator stores the resolved
    # upstream model name on self.model_id. Tests that build agents via
    # ``mock_llm_creator`` rely on the agent's ``upstream_model_id``
    # falling through to this attribute.
    llm.model_id = "gpt-4"
    return llm


@pytest.fixture
def mock_llm_handler():
    handler = Mock()
    handler.process_message_flow = Mock()
    return handler


@pytest.fixture
def mock_retriever():
    retriever = Mock()
    retriever.search = Mock(
        return_value=[
            {"text": "Test document 1", "filename": "doc1.txt", "source": "test"},
            {"text": "Test document 2", "title": "doc2.txt", "source": "test"},
        ]
    )
    return retriever


@pytest.fixture
def sample_chat_history():
    return [
        {"prompt": "What is Python?", "response": "Python is a programming language."},
        {"prompt": "Tell me more.", "response": "Python is known for simplicity."},
    ]


@pytest.fixture
def sample_tool_call():
    return {
        "tool_name": "test_tool",
        "call_id": "123",
        "action_name": "test_action",
        "arguments": {"arg1": "value1"},
        "result": "Tool executed successfully",
    }


@pytest.fixture
def decoded_token():
    return {"sub": "test_user", "email": "test@example.com"}


@pytest.fixture
def log_context():
    from docsgpt.logging import LogContext

    context = LogContext(
        endpoint="test_endpoint",
        activity_id="test_activity",
        user="test_user",
        api_key="test_key",
        query="test query",
    )
    return context


@pytest.fixture
def mock_llm_creator(mock_llm, monkeypatch):
    monkeypatch.setattr(
        "docsgpt.llm.llm_creator.LLMCreator.create_llm", Mock(return_value=mock_llm)
    )
    return mock_llm


@pytest.fixture
def public_dns(monkeypatch):
    """Resolve every host to one public address, for code that runs the SSRF check on a user's base URL."""
    monkeypatch.setattr(
        "docsgpt.security.safe_url.socket.getaddrinfo",
        Mock(return_value=[(None, None, None, None, ("104.18.0.1", 0))]),
    )


@pytest.fixture
def mock_llm_handler_creator(mock_llm_handler, monkeypatch):
    monkeypatch.setattr(
        "docsgpt.llm.handlers.handler_creator.LLMHandlerCreator.create_handler",
        Mock(return_value=mock_llm_handler),
    )
    return mock_llm_handler


@pytest.fixture
def agent_base_params(decoded_token):
    return {
        "endpoint": "https://api.example.com",
        "llm_name": "openai",
        "model_id": "gpt-4",
        "api_key": "test_api_key",
        "user_api_key": None,
        "prompt": "You are a helpful assistant.",
        "chat_history": [],
        "decoded_token": decoded_token,
        "attachments": [],
        "json_schema": None,
    }


@pytest.fixture
def mock_tool():
    tool = Mock()
    tool.execute_action = Mock(return_value="Tool result")
    # Skip artifact-id capture in default mock so the recorded JSONB matches
    # what tests expect; per-tool tests can override.
    tool.get_artifact_id = None
    tool.get_actions_metadata = Mock(
        return_value=[
            {
                "name": "test_action",
                "description": "A test action",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "param1": {"type": "string", "description": "Test parameter"}
                    },
                    "required": ["param1"],
                },
            }
        ]
    )
    return tool


@pytest.fixture
def mock_tool_manager(mock_tool, monkeypatch):
    manager = Mock()
    manager.load_tool = Mock(return_value=mock_tool)
    monkeypatch.setattr(
        "docsgpt.agents.tool_executor.ToolManager", Mock(return_value=manager)
    )
    return manager


@pytest.fixture
def flask_app():
    from flask import Flask

    app = Flask(__name__)
    return app


@pytest.fixture(autouse=True)
def _fresh_ocr_limiters():
    """Start every test with no OCR request limiter, so a 429 one test halved never slows another."""
    from docsgpt.parser.file.ocr_limiter import reset_limiters

    reset_limiters()
    yield
    reset_limiters()

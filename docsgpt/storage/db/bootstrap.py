"""Self-bootstrapping database setup for the DocsGPT user-data Postgres DB.

On app startup the Flask factory (and Celery worker init) can call
:func:`ensure_database_ready` to:

1. Create the target database if it's missing (dev-friendly; requires the
   configured role to have ``CREATEDB`` privilege).
2. Rebuild its text indexes once if the server's C library changed since the
   last boot (:func:`reindex_if_server_libc_changed`).
3. Apply every pending Alembic migration up to ``head``.

:func:`ensure_vector_schema` does the same job for the *vector* database
(``pgvector``): it owns the ``documents`` table and, when GraphRAG is on,
the graph tables, so the retrieval hot path never runs DDL. That database
may be a separate cluster, which is why it has no Alembic migration.

Every step is gated by a setting that defaults ON for dev convenience and
can be turned off in prod (``AUTO_CREATE_DB`` / ``AUTO_MIGRATE`` /
``AUTO_VECTOR_SCHEMA``) where schema is managed out-of-band by a deploy
pipeline.

All heavy imports (alembic, psycopg, sqlalchemy.exc sub-symbols) are
deferred to inside the function so merely importing this module has no
side effects and is cheap for test collection.
"""

from __future__ import annotations

import enum
import logging
import re
import time
from typing import Any, Optional

#: ``app_metadata`` key holding the C library (``musl`` or ``gnu``) of the server
#: that last booted against this database.
SERVER_LIBC_KEY = "postgres_server_libc"
#: Stored under :data:`SERVER_LIBC_KEY` while a rebuild runs and after one fails:
#: some indexes may be in one libc's order and some in the other's, so the next
#: check rebuilds them whatever the server's libc.
LIBC_REBUILDING = "rebuilding"
#: Advisory lock serialising the libc check between processes that boot together.
LIBC_LOCK_KEY = "docsgpt:server-libc-reindex"
#: Seconds between attempts to take that lock.
LIBC_LOCK_POLL = 0.5


class LibcCheck(enum.Enum):
    """What :func:`reindex_if_server_libc_changed` found."""

    #: No ``app_metadata`` table yet: check again after migrating.
    NOT_MIGRATED = "not_migrated"
    #: Recorded, unchanged, rebuilt, or nothing to check (or the server could not be reached).
    DONE = "done"
    #: Some text index could not be rebuilt, or the check broke off once it had reached the
    #: database; lookups through an index left unrebuilt can miss rows.
    FAILED = "failed"


class TextIndexRebuildError(RuntimeError):
    """Text indexes the server's new C library needs rebuilt could not be rebuilt.

    Raised by :func:`ensure_database_ready` only for a caller that asks for sound
    indexes (``docsgpt migrate``): before the migrations run, or right after them
    on a database that had no ``app_metadata`` table yet, as the check needs it.
    """


def ensure_database_ready(
    uri: Optional[str],
    *,
    create_db: bool,
    migrate: bool,
    logger: Optional[logging.Logger] = None,
    require_sound_indexes: bool = False,
) -> None:
    """Make sure the target Postgres DB exists and is migrated to ``head``.

    This is idempotent and safe to call once per process. Each step is
    independently gated so prod deployments that manage schema externally
    can disable the migrate step while still allowing the process to boot
    against an already-provisioned database.

    Args:
        uri: SQLAlchemy URI for the user-data Postgres database. If
            ``None`` or empty, the function logs and returns — the app
            supports running without a configured URI for certain dev
            flows that don't touch user data.
        create_db: If ``True``, auto-create the database when it's
            missing. Requires the configured role to have ``CREATEDB``.
        migrate: If ``True``, run ``alembic upgrade head`` after the
            database is reachable, and rebuild the text indexes when the
            server's C library changed (see
            :func:`reindex_if_server_libc_changed`): first, or after the
            migrations on a database that has no ``app_metadata`` table yet.
        logger: Optional logger to use. Defaults to this module's logger.
        require_sound_indexes: If ``True``, a text index the libc check could
            not rebuild raises :class:`TextIndexRebuildError`, so a migration
            Job fails. On a database with ``app_metadata`` that is before the
            migrations run, and the schema stays where the pods waiting for it
            expect; on one without it (before migration 0002) the check can
            only run, and so raise, after the migrations. Off for the app's own
            boot, which goes on and retries the rebuild at the next start.

    Raises:
        Exception: Any failure in an explicitly-enabled step is re-raised
            so the app fails fast rather than booting into a broken state.
            Missing-role / auth errors surface cleanly without a
            mis-directed auto-create attempt.
        TextIndexRebuildError: ``require_sound_indexes`` is set and a text
            index could not be rebuilt.
    """
    log = logger or logging.getLogger(__name__)

    if not uri:
        log.info(
            "ensure_database_ready: POSTGRES_URI is not set; "
            "skipping database bootstrap."
        )
        return

    if create_db:
        _ensure_database_exists(uri, log)

    if migrate:
        # Before the migrations, so they read sound indexes. A database without
        # app_metadata (new, or from before 0002) can't be checked until the
        # migrations create it: it is checked, and rebuilt if need be, after them.
        checked = reindex_if_server_libc_changed(uri, log)
        _check_indexes_rebuilt(checked, require_sound_indexes)
        _run_migrations(log)
        if checked is LibcCheck.NOT_MIGRATED:
            _check_indexes_rebuilt(reindex_if_server_libc_changed(uri, log), require_sound_indexes)


def _check_indexes_rebuilt(checked: LibcCheck, required: bool) -> None:
    """Raise when the libc check failed and the caller needs sound indexes.

    Args:
        checked: What :func:`reindex_if_server_libc_changed` returned.
        required: Whether the caller asked for sound indexes.

    Raises:
        TextIndexRebuildError: ``required`` and the check failed.
    """
    if required and checked is LibcCheck.FAILED:
        raise TextIndexRebuildError(
            "some text indexes could not be rebuilt for the Postgres server's C library; "
            "see the errors logged above"
        )


def server_libc(version: str) -> Optional[str]:
    """The C library a Postgres server was built against, from ``SELECT version()``.

    Args:
        version: The server's ``version()`` string, e.g. ``PostgreSQL 16.16 on
            aarch64-unknown-linux-musl, compiled by gcc ...``.

    Returns:
        ``"musl"`` (Alpine), ``"gnu"`` (glibc: Debian, Ubuntu, most managed
        services), or ``None`` for any other platform.
    """
    match = re.search(r"-linux-(musl|gnu)", version or "")
    return match.group(1) if match else None


def _server_version(conn) -> str:
    """The server's ``version()`` string."""
    from sqlalchemy import text

    return conn.execute(text("SELECT version()")).scalar() or ""


def _written_under_another_libc(conn, libc: str) -> bool:
    """Whether data on a server with nothing recorded was written by a server on another libc.

    Only an Alpine (musl) server can tell. musl reports no collation version, so a
    database carrying one (Postgres 15 and later record it at ``CREATE DATABASE``)
    was created by a glibc server. And the bundled Postgres had no pgvector until
    it ran this Alpine image: up to 1.2.0 the Kubernetes manifests ran the Debian
    ``pgvector/pgvector`` image, so a database that already has the extension was
    most likely served by it. A guess that is wrong costs one rebuild of the text
    indexes. A glibc server with nothing recorded is taken at its word.

    Args:
        conn: An autocommit SQLAlchemy connection to the database.
        libc: The server's libc, from :func:`server_libc`.

    Returns:
        True when the text indexes should be rebuilt before the libc is recorded.
    """
    from sqlalchemy import text

    if libc != "musl":
        return False
    if int(conn.execute(text("SELECT current_setting('server_version_num')")).scalar()) >= 150000:
        recorded_version = conn.execute(
            text("SELECT datcollversion IS NOT NULL FROM pg_database WHERE datname = current_database()")
        ).scalar()
        if recorded_version:
            return True
    return bool(conn.execute(text("SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector')")).scalar())


#: Indexes outside the system schemas with a key whose order comes from a libc
#: collation: the database default when the database uses the libc provider, or
#: an explicit libc collation. "C" and "POSIX" compare bytes on every libc, and
#: ICU collations do not use the libc at all. Vector indexes have no collation, so
#: the slow-to-build HNSW and IVFFlat indexes are left alone. ``may_rebuild`` says
#: whether the connected role may ``REINDEX`` it: a shared database (Supabase's
#: ``auth`` and ``storage`` schemas) holds indexes another role owns.
_LIBC_COLLATED_INDEXES = """
SELECT DISTINCT format('%I.%I', n.nspname, ic.relname) AS name, {may_rebuild} AS may_rebuild
FROM pg_index i
JOIN pg_class ic ON ic.oid = i.indexrelid
JOIN pg_class t ON t.oid = i.indrelid
JOIN pg_namespace n ON n.oid = ic.relnamespace
JOIN pg_collation c ON c.oid = ANY (i.indcollation::oid[])
JOIN pg_database d ON d.datname = current_database()
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND n.nspname NOT LIKE 'pg\\_toast%'
  AND n.nspname NOT LIKE 'pg\\_temp%'
  AND (
    (c.collprovider = 'c' AND c.collcollate NOT IN ('C', 'POSIX'))
    OR (c.collprovider = 'd' AND d.datcollate NOT IN ('C', 'POSIX')
        AND {default_is_libc})
  )
ORDER BY name
"""


def _libc_collated_indexes_query(server_version_num: int) -> str:
    """Build :data:`_LIBC_COLLATED_INDEXES` for a server version.

    Each clause is picked here rather than combined in SQL: older servers reject
    the newer one when the statement runs, and SQL ``OR`` doesn't promise to skip it.

    Args:
        server_version_num: The server's ``server_version_num``, e.g. ``160004``.

    Returns:
        The query listing each libc-collated index and whether the role may rebuild it.
    """
    # datlocprovider arrived in Postgres 15; before it every database default was libc.
    default_is_libc = "d.datlocprovider = 'c'" if server_version_num >= 150000 else "true"
    # REINDEX takes the MAINTAIN privilege from Postgres 17 (unknown before it); earlier, the table's owner.
    if server_version_num >= 170000:
        may_rebuild = "has_table_privilege(i.indrelid, 'MAINTAIN')"
    else:
        may_rebuild = "pg_has_role(t.relowner, 'USAGE')"
    return _LIBC_COLLATED_INDEXES.format(default_is_libc=default_is_libc, may_rebuild=may_rebuild)


def _reindex_libc_collated(conn, log: logging.Logger) -> list[str]:
    """Rebuild every index whose order depends on the libc, one at a time.

    An index the connected role may not rebuild (another role's table in a shared
    database) is left alone and named in one warning; it is not a failure.

    Args:
        conn: An autocommit SQLAlchemy connection; each ``REINDEX`` commits on
            its own, so a failure leaves the others rebuilt.
        log: Logger for the progress and the failures.

    Returns:
        The indexes that could not be rebuilt, e.g. a unique index the old sort
        order let a duplicate into.
    """
    from sqlalchemy import text

    version_num = int(conn.execute(text("SELECT current_setting('server_version_num')")).scalar())
    rows = conn.execute(text(_libc_collated_indexes_query(version_num))).fetchall()
    names = [name for name, may_rebuild in rows if may_rebuild]
    skipped = [name for name, may_rebuild in rows if not may_rebuild]
    if skipped:
        log.warning(
            "ensure_database_ready: left %d index(es) on text that another role owns (%s); this role may not "
            "rebuild them. If their order matters after the C library change, have their owner run REINDEX.",
            len(skipped),
            ", ".join(skipped),
        )
    failed: list[str] = []
    for name in names:
        started = time.monotonic()
        try:
            # Already quoted by format('%I.%I'); passed as is, with no bind-parameter parsing.
            conn.exec_driver_sql(f"REINDEX INDEX {name}")
        except Exception as exc:  # noqa: BLE001 — report every index, then let the caller decide
            log.error("ensure_database_ready: could not rebuild index %s: %s", name, exc)
            failed.append(name)
            continue
        log.info(
            "ensure_database_ready: rebuilt index %s in %d ms.", name, int((time.monotonic() - started) * 1000)
        )
    return failed


#: Clears the glibc collation version musl can't check, on this database and on the
#: two ``CREATE DATABASE`` reads (``template1`` is copied, ``postgres`` is where
#: ``createdb`` connects). Other databases on the server keep theirs: they are not
#: rebuilt here, and Postgres's warning is the only sign their indexes are stale.
_FORGET_GLIBC_COLLATION_VERSION = (
    "UPDATE pg_database SET datcollversion = NULL "
    "WHERE datname IN (current_database(), 'template1', 'postgres') AND datcollversion IS NOT NULL "
    "AND pg_database_collation_actual_version(oid) IS NULL"
)


def _forget_glibc_collation_version(conn, log: logging.Logger) -> None:
    """Drop the glibc collation version that databases created under glibc carry on musl.

    Postgres compares it with the server's at every connection, finds none on
    musl, and logs a warning each time; on ``template1`` it also makes ``CREATE
    DATABASE`` fail. ``ALTER DATABASE ... REFRESH COLLATION VERSION`` refuses to
    clear it, so :data:`_FORGET_GLIBC_COLLATION_VERSION` clears it on this
    database, ``template1`` and ``postgres``. Needs a superuser, which the bundled
    Postgres role is; for any other role the statement is logged for a superuser
    to run, and nothing fails.

    Args:
        conn: An autocommit SQLAlchemy connection to the database.
        log: Logger for a refusal.
    """
    from sqlalchemy import text

    if int(conn.execute(text("SELECT current_setting('server_version_num')")).scalar()) < 150000:
        return
    try:
        conn.execute(text(_FORGET_GLIBC_COLLATION_VERSION))
    except Exception as exc:  # noqa: BLE001 — never block boot on it
        log.info(
            "ensure_database_ready: left the glibc collation version on this database, template1 and postgres "
            "in place (%s); Postgres warns about it at each connection, and CREATE DATABASE fails while "
            "template1 carries it, until a superuser runs: %s;",
            exc,
            _FORGET_GLIBC_COLLATION_VERSION,
        )


def reindex_if_server_libc_changed(uri: str, log: logging.Logger) -> LibcCheck:
    """Rebuild the text indexes once when the Postgres server's C library changes.

    Alpine's Postgres (musl) and Debian's (glibc) sort text differently and record
    nothing Postgres can compare, so a data directory moved between them keeps
    indexes in the old order without a warning: lookups miss rows and unique
    indexes let duplicates in until the indexes are rebuilt. The libc of the server
    is recorded in ``app_metadata``; when the next boot finds another one, every
    index whose order depends on a libc collation is rebuilt and the new libc is
    recorded. With nothing recorded (the first boot of this check) the libc is only
    recorded, unless :func:`_written_under_another_libc` says the data came from a
    glibc server.

    :data:`LIBC_REBUILDING` is recorded before the first ``REINDEX`` and replaced
    by the libc only once every index is rebuilt, so a rebuild that failed or was
    cut short is redone at the next check on whichever libc the server then has
    (rolling the image back included).

    Never raises: an index that fails to rebuild, or an error once the database
    has been reached (a dropped connection mid-rebuild), is logged, the rebuild
    stays marked unfinished so the next boot tries again, and the caller decides
    whether to go on.

    Args:
        uri: SQLAlchemy URI of the user-data database.
        log: Logger for the outcome.

    Returns:
        ``NOT_MIGRATED`` when the database has no ``app_metadata`` table yet, so
        the caller checks again after migrating; ``FAILED`` when an index could
        not be rebuilt or the check broke off after reaching ``app_metadata``;
        ``DONE`` otherwise, including when the server could not be reached.
    """
    from sqlalchemy import create_engine, text
    from sqlalchemy.pool import NullPool

    from docsgpt.storage.db.repositories.app_metadata import AppMetadataRepository

    engine = create_engine(uri, isolation_level="AUTOCOMMIT", poolclass=NullPool, pool_pre_ping=False)
    reached = False
    try:
        with engine.connect() as conn:
            if conn.execute(text("SELECT to_regclass('app_metadata')")).scalar() is None:
                return LibcCheck.NOT_MIGRATED
            reached = True
            libc = server_libc(_server_version(conn))
            if libc is None:
                log.debug("ensure_database_ready: the server is not on Linux; no libc to record.")
                return LibcCheck.DONE
            _hold_libc_lock(conn, log)
            repo = AppMetadataRepository(conn)
            recorded = repo.get(SERVER_LIBC_KEY)
            if recorded == libc:
                return LibcCheck.DONE
            if recorded is None and not _written_under_another_libc(conn, libc):
                repo.set(SERVER_LIBC_KEY, libc)
                log.info("ensure_database_ready: recorded the Postgres server's C library (%s).", libc)
                return LibcCheck.DONE
            if recorded == LIBC_REBUILDING:
                log.warning(
                    "ensure_database_ready: an earlier rebuild of the indexes on text did not finish; "
                    "rebuilding them for the %s C library.",
                    libc,
                )
            else:
                log.warning(
                    "ensure_database_ready: the Postgres server's C library is %s, the data was written under %s; "
                    "rebuilding the indexes on text, which the two sort differently.",
                    libc,
                    recorded or "another one",
                )
            repo.set(SERVER_LIBC_KEY, LIBC_REBUILDING)
            failed = _reindex_libc_collated(conn, log)
            if failed:
                log.error(
                    "ensure_database_ready: %d index(es) could not be rebuilt (%s). Fix the cause logged above "
                    "(a unique index usually holds a duplicate the old sort order let in), then restart the "
                    "API and worker (on Kubernetes, delete and re-run the postgres-init Job), or run REINDEX "
                    "DATABASE yourself. Until then lookups through them can miss rows.",
                    len(failed),
                    ", ".join(failed),
                )
                return LibcCheck.FAILED
            if libc == "musl":
                _forget_glibc_collation_version(conn, log)
            repo.set(SERVER_LIBC_KEY, libc)
            log.info("ensure_database_ready: text indexes rebuilt for the %s C library.", libc)
            return LibcCheck.DONE
    except Exception as exc:  # noqa: BLE001 — a repair step; the migrations surface real faults
        if reached:
            # Past the probe the indexes may need rebuilding and may be half done: not sound.
            log.error(
                "ensure_database_ready: the check of the Postgres server's C library (libc) broke off: %s. "
                "The indexes on text may still need rebuilding; the next check tries again.",
                exc,
            )
            return LibcCheck.FAILED
        log.warning("ensure_database_ready: could not check the Postgres server's C library (libc): %s", exc)
        return LibcCheck.DONE
    finally:
        engine.dispose()


def _hold_libc_lock(conn, log: logging.Logger) -> None:
    """Take the session-level libc lock, waiting while another process holds it.

    Polled rather than waited for, as the migration lock is (``alembic/env.py``):
    a blocked ``pg_advisory_lock`` holds a snapshot that a concurrent
    ``CREATE INDEX CONCURRENTLY`` would wait on. The lock goes with the session.
    """
    from sqlalchemy import text

    waiting = False
    while not conn.execute(text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": LIBC_LOCK_KEY}).scalar():
        if not waiting:
            log.info("ensure_database_ready: another process is checking the indexes; waiting for it.")
            waiting = True
        time.sleep(LIBC_LOCK_POLL)


def _release_boot_only_embeddings(log: logging.Logger) -> None:
    """Drop a model this hook loaded that the process will never use again.

    ``ensure_vector_schema`` has to run the model to learn the width of a model
    the registry does not describe. ``EmbeddingsSingleton`` then caches it for
    the life of the process -- correct when this process embeds, pure waste in
    an API that delegates every embed to the worker, where it costs ~400 MB for
    a small model and ~800 MB for a granite-sized one that is never called.

    Only the local-ONNX case is dropped. A ``RemoteEmbeddings`` is cheap and is
    exactly what the process goes on to use, and with delegation off the model
    would only be rebuilt on the first query.

    Bounds retention, not the transient peak: the load still happens, and the
    ONNX Runtime arena may not return every page to the OS.
    """
    from docsgpt.core.settings import settings

    if settings.EMBEDDINGS_BASE_URL:
        return
    if settings.EMBEDDINGS_DELEGATE_TO_WORKER is not True:
        return

    import gc

    from docsgpt.vectorstore.base import EmbeddingsSingleton

    if EmbeddingsSingleton._instances.pop(settings.EMBEDDINGS_NAME, None) is None:
        return
    gc.collect()
    log.info(
        "ensure_vector_schema: released the embeddings model loaded to read its "
        "width; this process delegates embedding to the worker and would never "
        "have used it."
    )


def _probe_model_dimension(log: logging.Logger) -> Optional[int]:
    """The configured model's width, by building it in-process (and calling it once if it won't say).

    For a model the registry doesn't describe. Built in-process rather than
    through ``get_embeddings``: at boot there is no Celery task in flight, so a
    delegating client would dispatch to a worker that may not be up yet. The
    width must come from the model and not from the existing index -- reading
    the index would compare a value against itself, which is how a model of a
    different width silently inherits an index it does not fit.

    Args:
        log: Logger for releasing a model loaded only for this.

    Returns:
        The width, or None when the model reports none.

    Raises:
        Exception: The model can't be built or called.
    """
    try:
        from docsgpt.vectorstore.base import build_local_embeddings

        embedding = build_local_embeddings()
        dim = getattr(embedding, "dimension", None)
        if not dim:
            # A remote client knows nothing about its server until it
            # has called it, so ask once. Without this the table is
            # sized at the default and the check is skipped --
            # which is how a remote model of any other width silently
            # got a vector(768) column, the exact failure this hook
            # exists to catch. Milvus and Qdrant probe the same way.
            dim = len(embedding.embed_query("dimension probe"))
        return dim or None
    finally:
        _release_boot_only_embeddings(log)


def _check_shared_index_dimension(store_class: Any, log: logging.Logger) -> None:
    """Compare the width of a store's shared index (a Qdrant collection) with the model's, as for ``documents``.

    A store that can't be reached, or a model whose width can't be learned,
    only logs: boot never waits on either. A store without a shared index
    (``index_dimension`` None) has nothing to check.

    Args:
        store_class: The configured store's class.
        log: Logger for the outcome.

    Raises:
        RuntimeError: The index was built for another width than the model produces.
    """
    from docsgpt.core.settings import settings
    from docsgpt.vectorstore.model_registry import dimension_for

    try:
        width = store_class.index_dimension()
    except Exception as exc:  # noqa: BLE001 — never block boot on the vector store
        log.warning(
            "ensure_vector_schema: could not read the %s index's vector width (%s); skipping the dimension check.",
            settings.VECTOR_STORE, exc,
        )
        return
    if not width:
        return
    dim: Optional[int] = dimension_for(settings.EMBEDDINGS_NAME)
    if dim is None:
        try:
            dim = _probe_model_dimension(log)
        except Exception as exc:  # noqa: BLE001 — never block boot on the model
            log.warning("ensure_vector_schema: could not determine the embedding width (%s); "
                        "skipping the dimension check.", exc)
            return
    if dim and dim != width:
        raise RuntimeError(
            f"The {settings.VECTOR_STORE} index holds {width}-dim vectors but "
            f"EMBEDDINGS_NAME={settings.EMBEDDINGS_NAME} produces {dim}-dim vectors; "
            "point EMBEDDINGS_NAME back at the model the index was built with, or "
            "re-ingest into a new collection."
        )
    log.info("ensure_vector_schema: the %s index's vector width (%s) matches the model.", settings.VECTOR_STORE, width)


def ensure_vector_schema(*, logger: Optional[logging.Logger] = None) -> None:
    """Create the pgvector schema once at boot and verify its dimension.

    Owning the DDL here is what lets ``PGVectorStore`` construction stay free:
    the retriever builds one store per source per request, and each used to run
    ``CREATE EXTENSION`` / ``CREATE TABLE`` / two ``CREATE INDEX`` statements
    before its first SELECT. A dimension mismatch between the table and the
    configured embeddings model is fatal here rather than silent garbage
    retrieval at query time.

    Args:
        logger: Optional logger. Defaults to this module's logger.

    Raises:
        RuntimeError: The existing ``documents`` table (or, with GraphRAG on,
            ``graph_nodes`` / ``graph_edges``) was built for a different
            embedding width than the configured model produces.
        Exception: Any connection or DDL failure is re-raised so the app fails
            fast, matching :func:`ensure_database_ready`.
    """
    log = logger or logging.getLogger(__name__)

    from docsgpt.core.settings import settings

    from docsgpt.vectorstore.vector_creator import VectorCreator

    try:
        store_class = VectorCreator.store_class(settings.VECTOR_STORE)
    except ValueError:
        store_class = None
    if store_class is not None and not store_class.creates_schema_at_boot:
        _check_shared_index_dimension(store_class, log)
        return
    if store_class is None:
        log.debug(
            "ensure_vector_schema: VECTOR_STORE is %r, which keeps no schema here; nothing to do.",
            settings.VECTOR_STORE,
        )
        return

    dsn = settings.PGVECTOR_CONNECTION_STRING
    if not dsn and settings.POSTGRES_URI:
        from docsgpt.core.db_uri import normalize_pgvector_connection_string

        dsn = normalize_pgvector_connection_string(settings.POSTGRES_URI)
    if not dsn:
        log.info(
            "ensure_vector_schema: no pgvector connection string configured "
            "(PGVECTOR_CONNECTION_STRING / POSTGRES_URI); skipping."
        )
        return

    import psycopg

    from docsgpt.vectorstore.pgvector import (
        DEFAULT_EMBEDDING_DIM,
        SCHEMA_LOCK_KEY,
        PGVectorStore,
    )

    # All this needs is an integer, and for a model the registry describes that
    # is a lookup. It used to construct the embeddings instance, which loaded
    # ~800 MB of ONNX into every API and worker process at import purely to
    # read ``.dimension`` off it.
    from docsgpt.vectorstore.model_registry import dimension_for

    dim: Optional[int] = dimension_for(settings.EMBEDDINGS_NAME)

    graph_enabled = bool(settings.GRAPHRAG_ENABLED)
    started = time.monotonic()
    # A plain connection, never the store's pool: this can run pre-fork under
    # ``gunicorn --preload``, and an inherited pooled socket is a broken one.
    # Bounded: a suspended/unreachable vector cluster must fail this hook
    # rather than hang boot until a liveness probe kills the process.
    conn = psycopg.connect(dsn, connect_timeout=10)
    try:
        cursor = conn.cursor()
        try:
            # Serialize concurrent workers; released when this transaction ends.
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s));", (SCHEMA_LOCK_KEY,)
            )
        finally:
            cursor.close()

        if dim is None:
            # An unregistered model only reports its width once something has
            # run it. Build it in-process rather than through
            # ``get_embeddings``: at boot there is no Celery task in flight, so
            # a delegating client would dispatch to a worker that may not be up
            # yet. The width must come from the model and not from the existing
            # table -- reading the table would make the check below compare a
            # value against itself, which is how a model of a different width
            # silently inherits a table it does not fit.
            try:
                dim = _probe_model_dimension(log)
            except Exception as exc:  # noqa: BLE001 — never block boot on the model
                log.warning(
                    "ensure_vector_schema: could not determine the embedding width "
                    "(%s); creating the table with %d dimensions and skipping the "
                    "dimension check.",
                    exc,
                    DEFAULT_EMBEDDING_DIM,
                )

        if dim is None:
            log.warning(
                "ensure_vector_schema: the embeddings model exposes no dimension; "
                "using %d and skipping the dimension check.",
                DEFAULT_EMBEDDING_DIM,
            )

        PGVectorStore.create_schema(conn, dimension=dim or DEFAULT_EMBEDDING_DIM)
        if graph_enabled:
            from docsgpt.graphrag.store import (
                DEFAULT_NAME_EMBEDDING_DIM,
                GraphStore,
            )

            from docsgpt.core.db_uri import normalize_pgvector_connection_string

            # In the app database the graph follows ``sources`` by FK (its
            # orphans deleted first); in another cluster there is none to follow.
            app_dsn = normalize_pgvector_connection_string(settings.POSTGRES_URI) if settings.POSTGRES_URI else None
            GraphStore.create_schema(
                conn, dimension=dim or DEFAULT_NAME_EMBEDDING_DIM, link_sources=bool(app_dsn) and app_dsn == dsn
            )
        conn.commit()

        actual = PGVectorStore.table_dimension(conn)
        if dim and actual and actual != dim:
            raise RuntimeError(
                f"pgvector table 'documents' has vector({actual}) but "
                f"EMBEDDINGS_NAME={settings.EMBEDDINGS_NAME} produces {dim}-dim "
                "vectors; re-ingest into a fresh table or point "
                "PGVECTOR_CONNECTION_STRING at the matching database."
            )
        if graph_enabled and dim:
            # Node and fact vectors come from the same model; a graph table
            # left at another width would seed every graph walk from vectors
            # the query is not comparable with.
            for table, column in (("graph_nodes", "name_embedding"), ("graph_edges", "fact_embedding")):
                width = PGVectorStore.table_dimension(conn, table, column)
                if width and width != dim:
                    raise RuntimeError(
                        f"pgvector table '{table}' has {column} vector({width}) but "
                        f"EMBEDDINGS_NAME={settings.EMBEDDINGS_NAME} produces {dim}-dim "
                        "vectors; rebuild the graphs into a fresh table or point "
                        "PGVECTOR_CONNECTION_STRING at the matching database."
                    )

        log.info(
            "ensure_vector_schema: table 'documents' ready "
            "(dimension=%s, graph tables=%s) in %d ms.",
            actual or dim or DEFAULT_EMBEDDING_DIM,
            "yes" if graph_enabled else "no",
            int((time.monotonic() - started) * 1000),
        )
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            # Connection already gone; nothing left to roll back.
            pass
        log.error("ensure_vector_schema: %s", exc)
        raise
    finally:
        conn.close()


def _ensure_database_exists(uri: str, log: logging.Logger) -> None:
    """Create the target database if a connection reveals it's missing.

    We probe with a lightweight ``connect().close()``. If Postgres
    reports ``InvalidCatalogName`` (SQLSTATE ``3D000``), we reconnect to
    the server's ``postgres`` maintenance DB and issue ``CREATE DATABASE``
    in AUTOCOMMIT mode (required — CREATE DATABASE can't run in a
    transaction). Any other connection failure (bad host, auth failure,
    missing role) is re-raised untouched so the operator sees the true
    cause instead of a mis-directed auto-create attempt.
    """
    # Lazy imports keep module import side-effect free.
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import OperationalError

    url = make_url(uri)
    target_db = url.database
    if not target_db:
        raise RuntimeError(
            f"POSTGRES_URI is missing a database name: {uri!r}. "
            "Expected something like "
            "'postgresql+psycopg://user:pass@host:5432/docsgpt'."
        )

    probe_engine = create_engine(uri, pool_pre_ping=False)
    try:
        try:
            conn = probe_engine.connect()
        except OperationalError as exc:
            if _is_missing_database(exc):
                log.info(
                    "ensure_database_ready: database %r is missing; "
                    "creating it...",
                    target_db,
                )
                _create_database(url, target_db, log)
                log.info("ensure_database_ready: database %r ready.", target_db)
                return
            # Not a missing-DB error — surface it as-is. This is the path
            # for bad host/auth/role-missing, and auto-creating would be
            # actively wrong there.
            log.error(
                "ensure_database_ready: cannot connect to Postgres for "
                "database %r: %s",
                target_db,
                exc,
            )
            raise
        else:
            conn.close()
            log.info("ensure_database_ready: database %r ready.", target_db)
    finally:
        probe_engine.dispose()


def _create_database(url, target_db: str, log: logging.Logger) -> None:
    """Issue ``CREATE DATABASE`` against the server's ``postgres`` DB.

    Uses AUTOCOMMIT (required by Postgres — ``CREATE DATABASE`` cannot run
    inside a transaction). The database identifier is quoted via
    ``psycopg.sql.Identifier`` so unusual names (hyphens, reserved words)
    are handled correctly.

    Args:
        url: Parsed SQLAlchemy URL for the target DB; we reuse
            host/port/credentials and swap the database to ``postgres``.
        target_db: The target database name to create.
        log: Logger for INFO/ERROR breadcrumbs.
    """
    from sqlalchemy import create_engine
    from sqlalchemy.exc import OperationalError, ProgrammingError

    # psycopg is imported lazily — its error classes are the canonical
    # cause markers Postgres hands us back.
    import psycopg
    from psycopg import sql as pg_sql

    maintenance_url = url.set(database="postgres")
    maintenance_engine = create_engine(
        maintenance_url,
        isolation_level="AUTOCOMMIT",
        pool_pre_ping=False,
    )
    try:
        with maintenance_engine.connect() as conn:
            # Use psycopg's Identifier to quote the DB name safely. The
            # SQL object renders as a literal ``CREATE DATABASE "<name>"``
            # which SQLAlchemy passes through to psycopg verbatim.
            stmt = pg_sql.SQL("CREATE DATABASE {}").format(
                pg_sql.Identifier(target_db)
            )
            raw = conn.connection.dbapi_connection  # psycopg connection
            with raw.cursor() as cur:
                try:
                    cur.execute(stmt)
                except (psycopg.errors.DuplicateDatabase, psycopg.errors.UniqueViolation) as exc:
                    if not _created_concurrently(exc):
                        raise
                    # Another worker won the race — benign.
                    log.info(
                        "ensure_database_ready: database %r already "
                        "created by a concurrent worker; continuing.",
                        target_db,
                    )
                except psycopg.errors.InsufficientPrivilege as exc:
                    log.error(
                        "ensure_database_ready: role lacks CREATEDB "
                        "privilege to create %r. Either GRANT CREATEDB "
                        "to the role, create the database manually, or "
                        "set AUTO_CREATE_DB=False and provision it "
                        "out-of-band. See docs/Deploying/Postgres-"
                        "Migration for guidance. Underlying error: %s",
                        target_db,
                        exc,
                    )
                    raise
    except (OperationalError, ProgrammingError) as exc:
        log.error(
            "ensure_database_ready: failed to create database %r: %s. "
            "See docs/Deploying/Postgres-Migration for manual setup.",
            target_db,
            exc,
        )
        raise
    finally:
        maintenance_engine.dispose()


#: The catalog's unique index on database names.
_DATABASE_NAME_INDEX = "pg_database_datname_index"


def _created_concurrently(exc: Exception) -> bool:
    """Whether a failed ``CREATE DATABASE`` means another process created the database first.

    Postgres has two answers for the loser. ``DuplicateDatabase`` when the other ``CREATE DATABASE`` had
    committed before this one looked. When both looked before either committed (the API and the worker
    starting together on a first run), the loser's catalog row breaks the unique index on the name instead:
    a ``UniqueViolation`` on ``pg_database_datname_index``. It is raised once the winner has committed, so
    the database exists by then. A unique violation on anything else is a real error.

    Args:
        exc: The error ``CREATE DATABASE`` raised.

    Returns:
        True when the database now exists because another process created it.
    """
    import psycopg

    if isinstance(exc, psycopg.errors.DuplicateDatabase):
        return True
    if isinstance(exc, psycopg.errors.UniqueViolation):
        return exc.diag.constraint_name == _DATABASE_NAME_INDEX
    return False


def _is_missing_database(exc: Exception) -> bool:
    """Return True if ``exc`` indicates the target database doesn't exist.

    We check three signals in the cause chain:

    1. ``psycopg.errors.InvalidCatalogName`` — the canonical class for
       SQLSTATE ``3D000`` when raised during a query.
    2. ``pgcode`` / ``diag.sqlstate`` equal to ``3D000`` — defensive, for
       driver versions that surface the code on a generic class.
    3. The canonical server message phrasing ``database "..." does not
       exist`` — **required** for connection-time failures, because
       psycopg 3's ``OperationalError`` raised by ``connect()`` does NOT
       populate ``sqlstate`` (the connection never completed the protocol
       handshake, so the attributes stay ``None``). The server's error
       message itself is stable across Postgres versions, so this is a
       reliable fallback for the only case that matters: DB missing at
       boot.
    """
    try:
        import psycopg

        invalid_catalog = psycopg.errors.InvalidCatalogName
    except Exception:  # noqa: BLE001 — defensive; never break on import
        invalid_catalog = None

    seen: set[int] = set()
    cursor: Optional[BaseException] = exc
    while cursor is not None and id(cursor) not in seen:
        seen.add(id(cursor))
        if invalid_catalog is not None and isinstance(cursor, invalid_catalog):
            return True
        pgcode = getattr(cursor, "pgcode", None) or getattr(
            getattr(cursor, "diag", None), "sqlstate", None
        )
        if pgcode == "3D000":
            return True
        msg = str(cursor)
        if 'database "' in msg and "does not exist" in msg:
            return True
        cursor = cursor.__cause__ or cursor.__context__
    return False


def _run_migrations(log: logging.Logger) -> None:
    """Run ``alembic upgrade head`` against ``POSTGRES_URI``.

    Processes that boot together are serialised by an advisory lock in
    ``alembic/env.py``; the ones that wait find the schema at head. Failures
    are logged and re-raised so the app fails fast.
    """
    from pathlib import Path

    # Lazy imports — alembic pulls in a fair amount of code.
    from alembic import command
    from alembic.config import Config
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine

    # Mirror the discovery path used by scripts/db/init_postgres.py so
    # both entry points resolve the same alembic.ini regardless of cwd.
    alembic_ini = Path(__file__).resolve().parents[2] / "alembic.ini"
    if not alembic_ini.exists():
        raise RuntimeError(f"alembic.ini not found at {alembic_ini}")

    cfg = Config(str(alembic_ini))
    cfg.set_main_option("script_location", str(alembic_ini.parent / "alembic"))
    # We migrate in-process, after setup_logging() has configured the root
    # logger. env.py honours this by skipping fileConfig, which would
    # otherwise replace root's handlers and level for the rest of the process.
    cfg.attributes["configure_logger"] = False

    # Cheap pre-check: if we're already at head, say so explicitly.
    try:
        script = ScriptDirectory.from_config(cfg)
        head_rev = script.get_current_head()
        url = cfg.get_main_option("sqlalchemy.url")
        # env.py populates sqlalchemy.url from settings.POSTGRES_URI when
        # it's imported, but our Config instance hasn't loaded env.py
        # yet. Fall back to reading settings directly for the precheck.
        if not url:
            from docsgpt.core.settings import settings as _settings

            url = _settings.POSTGRES_URI
        current_rev: Optional[str] = None
        if url:
            precheck_engine = create_engine(url, pool_pre_ping=False)
            try:
                with precheck_engine.connect() as conn:
                    ctx = MigrationContext.configure(conn)
                    current_rev = ctx.get_current_revision()
            finally:
                precheck_engine.dispose()
        if current_rev is not None and current_rev == head_rev:
            log.info(
                "ensure_database_ready: migrations already at head (%s); "
                "nothing to do.",
                head_rev,
            )
            return
        log.info(
            "ensure_database_ready: applying Alembic migrations "
            "(current=%s, target=%s)...",
            current_rev,
            head_rev,
        )
    except Exception as exc:  # noqa: BLE001 — precheck is best-effort
        # If the precheck itself fails we still want to try the upgrade;
        # alembic will give a more actionable error if something's off.
        log.info(
            "ensure_database_ready: revision precheck failed (%s); "
            "proceeding with upgrade anyway.",
            exc,
        )

    try:
        command.upgrade(cfg, "head")
    except Exception as exc:  # noqa: BLE001 — surface everything
        log.error(
            "ensure_database_ready: alembic upgrade failed: %s. "
            "Check migration logs and DB connectivity; the app will not "
            "boot until this is resolved (or AUTO_MIGRATE is disabled).",
            exc,
        )
        raise
    log.info("ensure_database_ready: migrations applied.")

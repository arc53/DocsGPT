"""Process-wide psycopg connection pools keyed by DSN.

Every component that talks to the pgvector database — the vector store and the
GraphRAG graph store — checks out of the *same* pool for a given DSN, so a
request that touches N sources costs pooled checkouts instead of N fresh TCP +
TLS + auth handshakes. Keeping the registry in its own module (rather than in
``pgvector``) is what lets ``docsgpt.graphrag.store`` join it without
importing the vector store.

The boot-time schema hook deliberately does not use this: pools are built
lazily on first checkout, i.e. after the fork in a Celery/gunicorn worker, so a
preloading parent never hands a live socket to a child.
"""

from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Optional

# Seconds a caller waits for a free pooled connection before giving up.
POOL_TIMEOUT_SECONDS = 30.0

# Physical connections one process may hold per DSN. Lives here, not in either
# store: ``pool_for`` keys its registry by DSN and applies ``max_size`` only on
# creation, so two stores disagreeing about the default would make the
# effective pool size depend on which of them touched the DSN first.
DEFAULT_POOL_MAX_SIZE = 8

# dsn -> psycopg_pool.ConnectionPool, one per process.
_POOLS: Dict[str, Any] = {}
_POOLS_LOCK = threading.Lock()

#: Physical connections a Celery worker's helper pool keeps open while idle (see
#: :func:`resolve_helper_pool_min_size`): none. A worker searches seldom, and
#: every worker process would otherwise hold them; it grows on demand, and a
#: search that finds no connection ready runs its reads in line.
WORKER_HELPER_POOL_MIN_SIZE = 0

#: Seconds a search waits for a free helper connection. Next to nothing: a search
#: that finds none runs the work itself, one read after another, rather than wait
#: on a pool while it holds a connection of its own.
HELPER_CHECKOUT_TIMEOUT = 0.005

# dsn -> the helper pool and the threads its connections run on, one of each per process.
_HELPER_POOLS: Dict[str, Any] = {}
_HELPER_EXECUTORS: Dict[str, ThreadPoolExecutor] = {}


def configure_pooled_connection(conn) -> None:
    """Register pgvector's type adapters once per physical pooled connection.

    Tolerates a database where ``CREATE EXTENSION vector`` has not run yet:
    ``register_vector`` looks the type up in the catalog and raises when it is
    absent, which would leave the pool unable to open the very connection the
    schema bootstrap needs. The write path re-registers once the type exists.
    """
    from pgvector.psycopg import register_vector

    try:
        register_vector(conn)
    except Exception as e:
        logging.debug("pgvector types not registered yet: %s", e)


def resolve_pool_max_size() -> int:
    """Pool size from settings, defensively — 0 means one direct connection.

    Returns:
        int: ``PGVECTOR_POOL_MAX_SIZE`` when it is a non-negative, non-bool
        int, else :data:`DEFAULT_POOL_MAX_SIZE`. The unit suite replaces
        ``settings`` with a MagicMock, whose attributes must never become
        a pool size.
    """
    from docsgpt.core.settings import settings

    value = settings.PGVECTOR_POOL_MAX_SIZE
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return DEFAULT_POOL_MAX_SIZE


def pool_for(dsn: str, max_size: int):
    """Return this process's connection pool for ``dsn``, creating it lazily.

    The pool is keyed by DSN alone and is built on first checkout — i.e. after
    the fork in a Celery/gunicorn worker, so a preloading parent never hands a
    live socket to a child. The boot-time schema hook must therefore use a
    direct connection rather than this pool.

    Args:
        dsn: libpq connection string; the pool's only identity.
        max_size: Upper bound on physical connections, used on creation only.

    Returns:
        psycopg_pool.ConnectionPool: The shared pool for ``dsn``.
    """
    pool = _POOLS.get(dsn)
    if pool is not None:
        return pool
    with _POOLS_LOCK:
        pool = _POOLS.get(dsn)
        if pool is None:
            from psycopg_pool import ConnectionPool

            pool = ConnectionPool(
                conninfo=dsn,
                min_size=1,
                max_size=max_size,
                open=True,
                timeout=POOL_TIMEOUT_SECONDS,
                name="docsgpt-pgvector",
                configure=configure_pooled_connection,
                check=ConnectionPool.check_connection,
            )
            _POOLS[dsn] = pool
    return pool


def resolve_helper_pool_size() -> int:
    """Helper connections per process from settings, defensively; 0 turns the side-by-side reads off.

    Returns:
        int: ``PGVECTOR_HELPER_POOL_MAX_SIZE`` when it is a non-negative,
        non-bool int, else 0 (the unit suite's MagicMock settings).
    """
    from docsgpt.core.settings import settings

    value = getattr(settings, "PGVECTOR_HELPER_POOL_MAX_SIZE", 0)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return 0


def _in_worker() -> bool:
    """Whether this is a Celery worker process (one that never imported the Celery app is not)."""
    import sys

    celery_init = sys.modules.get("docsgpt.celery_init")
    try:
        return celery_init is not None and bool(celery_init.in_worker())
    except Exception:
        return False


def resolve_helper_pool_min_size(max_size: int) -> int:
    """Connections the helper pool keeps open: ``PGVECTOR_HELPER_POOL_MIN_SIZE``, else by the process.

    A process that serves searches (the API) opens it full, so its searches
    find a helper connection ready under concurrency; one opened on demand
    leaves a search waiting for it to run its reads in line. A Celery worker
    keeps none open (:data:`WORKER_HELPER_POOL_MIN_SIZE`).

    Args:
        max_size: The pool's size.

    Returns:
        int: Between 0 and ``max_size``.
    """
    from docsgpt.core.settings import settings

    value = getattr(settings, "PGVECTOR_HELPER_POOL_MIN_SIZE", None)
    if not (isinstance(value, int) and not isinstance(value, bool) and value >= 0):
        value = WORKER_HELPER_POOL_MIN_SIZE if _in_worker() else max_size
    return min(value, max_size)


def helper_pool_for(dsn: str) -> Optional[Any]:
    """This process's pool of helper connections for ``dsn``, beside its main pool; None when turned off.

    A search's parallel reads (``PGVectorStore.try_sibling``) take their
    connections here, never from the main pool, and never wait for one: a
    read that waited on the main pool while its search held a connection of
    that pool could wait for a connection only a finished search frees. Built
    lazily, after the fork, like :func:`pool_for`.

    A checkout is not checked with a round trip, as the main pool's is: a
    helper read is never the only way to its result. One that fails on a
    dead connection is run again on the search's own connection, and the
    pool drops the dead one when it comes back; ``max_lifetime`` and
    ``max_idle`` retire old ones.

    Args:
        dsn: libpq connection string; the pool's only identity.

    Returns:
        psycopg_pool.ConnectionPool | None: The pool, or None while
        ``PGVECTOR_HELPER_POOL_MAX_SIZE`` is 0.
    """
    pool = _HELPER_POOLS.get(dsn)
    if pool is not None:
        return pool
    size = resolve_helper_pool_size()
    if size <= 0:
        return None
    with _POOLS_LOCK:
        pool = _HELPER_POOLS.get(dsn)
        if pool is None:
            from psycopg_pool import ConnectionPool

            pool = ConnectionPool(
                conninfo=dsn,
                min_size=resolve_helper_pool_min_size(size),
                max_size=size,
                open=True,
                timeout=POOL_TIMEOUT_SECONDS,
                name="docsgpt-pgvector-helpers",
                configure=configure_pooled_connection,
            )
            # As many threads as connections: a read holds its helper connection
            # from before it is queued, so it never waits for a thread.
            _HELPER_EXECUTORS[dsn] = ThreadPoolExecutor(max_workers=size, thread_name_prefix="pgvector-helper")
            _HELPER_POOLS[dsn] = pool
    return pool


def helper_executor(dsn: str) -> ThreadPoolExecutor:
    """The threads the helper connections of ``dsn`` run their reads on (:func:`helper_pool_for`).

    Args:
        dsn: The helper pool's connection string.

    Returns:
        ThreadPoolExecutor: Sized to the pool.

    Raises:
        KeyError: The helper pool was never opened.
    """
    return _HELPER_EXECUTORS[dsn]


def release(dsn: str, conn, pooled: bool, helper: bool = False) -> None:
    """Hand ``conn`` back: to ``dsn``'s pool when pooled (its helper pool with ``helper``), else close it.

    A pooled connection is rolled back first when it is still in a transaction,
    so the next borrower gets a clean session. Never raises — releasing is
    always best-effort cleanup on a path that is often a destructor.

    Args:
        dsn: Connection string the connection was opened for.
        conn: The psycopg connection being released; ``None`` is a no-op.
        pooled: Whether the connection came from :func:`pool_for`.
        helper: Whether it came from :func:`helper_pool_for` instead.
    """
    if conn is None:
        return
    try:
        if pooled:
            try:
                if conn.info.transaction_status.name != "IDLE":
                    conn.rollback()
            except Exception:
                # Connection already broken; the pool discards it.
                pass
            pool = (_HELPER_POOLS if helper else _POOLS).get(dsn)
            if pool is not None:
                pool.putconn(conn)
            elif not conn.closed:
                conn.close()
        elif not conn.closed:
            conn.close()
    except Exception as e:
        logging.debug("Error releasing pooled connection: %s", e)

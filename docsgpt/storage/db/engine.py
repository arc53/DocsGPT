"""SQLAlchemy Core engine factory for the user-data Postgres database.

The engine is lazily constructed on first use and cached as a module-level
singleton. Repositories and the Alembic env module both obtain connections
through this factory, so pool tuning lives in one place.

``POSTGRES_URI`` can be written in any of the common Postgres URI forms::

    postgres://user:pass@host:5432/docsgpt
    postgresql://user:pass@host:5432/docsgpt

Both are accepted and normalized internally to the psycopg3 dialect
(``postgresql+psycopg://``) by ``docsgpt.core.settings``. Operators
don't need to know about SQLAlchemy dialect prefixes.
"""

import select
import time
from typing import Any, Optional

import psycopg
from psycopg import pq
from sqlalchemy import Engine, create_engine, event, exc

from docsgpt.core.settings import settings

_engine: Optional[Engine] = None


def _resolve_uri() -> str:
    """Return the Postgres URI for user-data tables.

    Raises:
        RuntimeError: If ``settings.POSTGRES_URI`` is unset. Callers that
            reach this path without a configured URI have a setup bug — the
            error message points them at the right setting.
    """
    if not settings.POSTGRES_URI:
        raise RuntimeError(
            "POSTGRES_URI is not configured. Set it in your .env to a "
            "psycopg3 URI such as "
            "'postgresql+psycopg://user:pass@host:5432/docsgpt'."
        )
    return settings.POSTGRES_URI


#: Per-statement wall-clock cap applied to every transaction the engine opens.
#: 30s is generous for interactive hot paths (reads under a few hundred ms are
#: normal) but still catches a runaway query before it stacks up on PgBouncer
#: or holds locks indefinitely.
STATEMENT_TIMEOUT_MS = 30_000

#: A pooled connection unused for longer than this is pinged before it is
#: handed out. A more recent one (the previous session of the same request,
#: usually) only has its socket checked, which costs no round trip.
PING_AFTER_IDLE_S = 10.0


def _begin_with_timeout(dbapi_conn: psycopg.Connection) -> None:
    """Open the transaction and set its ``statement_timeout`` in one round trip.

    psycopg sends ``BEGIN`` as a message of its own, just before a transaction's
    first statement. This sends ``BEGIN; SET LOCAL statement_timeout`` in its
    place; psycopg then finds the transaction open and sends no other.

    ``SET LOCAL`` rather than a ``SET`` when connecting: a transaction-pooling
    proxy (PgBouncer, Neon's ``-pooler`` endpoint) hands each transaction any of
    its server connections, so a session setting misses the later ones and
    stays behind on a connection other clients use. And not a libpq
    ``options=-c`` parameter, which those poolers reject.

    Does nothing in autocommit mode or inside an open transaction.
    """
    if dbapi_conn.autocommit or dbapi_conn.pgconn.transaction_status != pq.TransactionStatus.IDLE:
        return
    begin = "BEGIN"
    if dbapi_conn.isolation_level is not None:
        begin += f" ISOLATION LEVEL {dbapi_conn.isolation_level.name.replace('_', ' ')}"
    if dbapi_conn.read_only is not None:
        begin += " READ ONLY" if dbapi_conn.read_only else " READ WRITE"
    if dbapi_conn.deferrable is not None:
        begin += " DEFERRABLE" if dbapi_conn.deferrable else " NOT DEFERRABLE"
    sql = f"{begin}; SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}"
    result = dbapi_conn.pgconn.exec_(sql.encode())
    if dbapi_conn.pgconn.status == pq.ConnStatus.BAD:
        # What psycopg raises for a lost connection; the result carries no SQLSTATE to tell.
        raise psycopg.OperationalError(result.error_message.decode(errors="replace").strip())
    if result.status != pq.ExecStatus.COMMAND_OK:
        raise psycopg.errors.error_from_result(result, encoding=dbapi_conn.info.encoding)


def _may_be_closed(dbapi_conn: psycopg.Connection) -> bool:
    """Whether an idle connection has something to read, which it has when the server closed it.

    An idle Postgres connection is silent. A restart, a failover or a pooler's
    idle timeout sends a last message or an end-of-file, and both make the socket
    readable. True where sockets can't be polled (Windows).
    """
    if dbapi_conn.closed:
        return True
    if not hasattr(select, "poll"):
        return True
    poller = select.poll()
    poller.register(dbapi_conn.fileno(), select.POLLIN)
    return bool(poller.poll(0))


def get_engine() -> Engine:
    """Return the process-wide SQLAlchemy Engine, creating it if needed.

    Requests open many short sessions, so the engine spends no round trip on
    one beyond its statements and the ``COMMIT`` or ``ROLLBACK``:

    * The transaction's ``BEGIN`` and its ``statement_timeout`` go out together
      before the first statement (:func:`_begin_with_timeout`). A session that
      runs no statement sends nothing.
    * A connection is pinged on checkout only when it may have died
      (:data:`PING_AFTER_IDLE_S`, :func:`_may_be_closed`), not every time as
      ``pool_pre_ping`` does.

    Returns:
        A SQLAlchemy ``Engine`` configured with a pooled connection to
        Postgres via psycopg3.
    """
    global _engine
    if _engine is None:
        engine = create_engine(
            _resolve_uri(),
            pool_size=10,
            max_overflow=20,
            pool_pre_ping=False,    # ``_ping_if_stale`` below does it when needed
            pool_recycle=1800,
            future=True,
        )

        # The ``do_execute`` events run inside SQLAlchemy's error handling: a
        # dead connection found here is reported and invalidated like one found
        # by the statement itself. Returning None lets the statement run.
        @event.listens_for(engine, "do_execute")
        @event.listens_for(engine, "do_executemany")
        def _begin(cursor: Any, statement: str, parameters: Any, context: Any) -> None:
            _begin_with_timeout(cursor.connection)

        @event.listens_for(engine, "do_execute_no_params")
        def _begin_no_params(cursor: Any, statement: str, context: Any) -> None:
            _begin_with_timeout(cursor.connection)

        @event.listens_for(engine, "checkin")
        def _note_last_use(dbapi_conn: Any, record: Any) -> None:
            record.info["last_used"] = time.monotonic()

        @event.listens_for(engine, "checkout")
        def _ping_if_stale(dbapi_conn: Any, record: Any, proxy: Any) -> None:
            last_used = record.info.get("last_used")
            if last_used is None:  # just connected
                return
            if time.monotonic() - last_used < PING_AFTER_IDLE_S and not _may_be_closed(dbapi_conn):
                return
            try:
                engine.dialect.do_ping(dbapi_conn)
            except psycopg.Error as error:
                # As ``pool_pre_ping`` does: the pool drops this connection and
                # the ones as old, and retries the checkout on a new one.
                raise exc.InvalidatePoolError() from error

        _engine = engine
    return _engine


def dispose_engine() -> None:
    """Dispose the pooled connections and reset the singleton.

    Called from the Celery ``worker_process_init`` signal so each forked
    worker gets a fresh pool instead of sharing file descriptors with the
    parent process (which corrupts the pool on fork).
    """
    global _engine
    if _engine is not None:
        _engine.dispose()
        _engine = None

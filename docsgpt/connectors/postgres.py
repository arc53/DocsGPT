"""Connection settings for the PostgreSQL connector."""

import os
import re

import psycopg
from psycopg.conninfo import conninfo_to_dict

from docsgpt.core.settings import settings
from docsgpt.security.safe_url import UnsafeUserUrlError, resolve_outbound_addresses

_FIELDS = {
    "host", "port", "dbname", "user", "password", "sslmode", "connect_timeout", "channel_binding", "application_name",
}
_SSL_MODES = ("disable", "allow", "prefer", "require", "verify-ca", "verify-full")
_AUTH_METHODS = ("none", "password", "md5", "scram-sha-256")


class InvalidPostgresConnection(ValueError):
    """A connection settings error safe to show to the person editing the tool."""


def _ssl_mode(requested: str | None) -> str:
    """Keep stronger TLS settings when the connector turns off GSS encryption."""
    server = os.getenv("PGSSLMODE") or ("require" if os.getenv("PGREQUIRESSL") == "1" else "prefer")
    mode = requested if requested is not None else server
    if mode not in _SSL_MODES or server not in _SSL_MODES:
        raise InvalidPostgresConnection("Check the PostgreSQL SSL mode.")
    if os.getenv("PGSSLROOTCERT") == "system":
        server = "verify-full"
    minimum = server if server in {"require", "verify-ca", "verify-full"} else "disable"
    if settings.POSTGRES_TOOL_REQUIRE_TLS and minimum == "disable":
        minimum = "require"
    if mode == "disable" and minimum != "disable":
        raise InvalidPostgresConnection("This PostgreSQL connection requires TLS.")
    return max(mode, minimum, key=_SSL_MODES.index)


def _client_auth_methods() -> str:
    """Keep only sign-in methods permitted by both the deployment and the connector.

    libpq accepts either a list of required methods or a list of exclusions
    with a ``!`` on every entry. Reject mixed, unknown or incompatible settings.
    """
    if os.getenv("PGGSSENCMODE", "prefer") not in {"disable", "prefer"} or os.getenv(
        "PGSSLCERTMODE", "allow"
    ) not in {"disable", "allow"}:
        raise InvalidPostgresConnection("The server requires an unsupported PostgreSQL sign-in method.")
    policy = os.getenv("PGREQUIREAUTH")
    if not policy:
        return ",".join(_AUTH_METHODS)
    excluded = policy.startswith("!")
    entries = policy.split(",")
    methods = {entry.removeprefix("!") if excluded else entry for entry in entries}
    allowed = [method for method in _AUTH_METHODS if (method in methods) != excluded]
    if (
        not allowed or len(methods) != len(entries) or methods - {*_AUTH_METHODS, "gss", "sspi"}
        or any(entry.startswith("!") != excluded for entry in entries)
    ):
        raise InvalidPostgresConnection("The server's PostgreSQL sign-in policy is incompatible with the connector.")
    return ",".join(allowed)


def connection_params(token: object) -> dict[str, str]:
    """Build driver arguments for one PostgreSQL server, resolving it on every call.

    Args:
        token: The connection string from the connector or a saved tool.

    Returns:
        Checked addresses for the connection and the original hostname for TLS.

    Raises:
        InvalidPostgresConnection: The connection or its destination is unsupported.
    """
    if psycopg.pq.version() < 160000:
        raise InvalidPostgresConnection("The PostgreSQL connector needs libpq 16 or newer.")
    invalid = "Enter a PostgreSQL connection string with a user and one TCP host."
    if not isinstance(token, str) or "\x00" in token:
        raise InvalidPostgresConnection(invalid)
    try:
        # Use the driver's interpretation of quoting, URI escapes and query parameters.
        params = {key: str(value) for key, value in conninfo_to_dict(token).items()}
    except (psycopg.Error, UnicodeError, ValueError):
        raise InvalidPostgresConnection(invalid) from None
    if params.keys() - _FIELDS:
        raise InvalidPostgresConnection("The PostgreSQL connection includes unsupported options.")
    host = params.get("host", "")
    if not params.get("user") or not re.fullmatch(r"[\w.:-]+", host):
        raise InvalidPostgresConnection(invalid)
    # A saved string may have relied on the worker's defaults. Never silently
    # switch databases or ports, or copy server settings into a user's connection.
    if os.environ.get("PGSERVICE") or os.environ.get("PGHOSTADDR"):
        raise InvalidPostgresConnection("The PostgreSQL connector requires a server without PGSERVICE or PGHOSTADDR.")
    auth_methods = _client_auth_methods()
    if not params.get("dbname"):
        if os.environ.get("PGDATABASE"):
            raise InvalidPostgresConnection("Specify the database name in the PostgreSQL connection string.")
        params["dbname"] = params["user"]
    if "port" not in params and os.environ.get("PGPORT"):
        raise InvalidPostgresConnection("Specify the port in the PostgreSQL connection string.")
    port = params.setdefault("port", "5432")
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
        raise InvalidPostgresConnection("Enter a PostgreSQL port between 1 and 65535.")
    timeout = params.setdefault("connect_timeout", "10")
    if not re.fullmatch(r"[0-9]{1,2}", timeout) or not 1 <= int(timeout) <= 60:
        raise InvalidPostgresConnection("Use a PostgreSQL connection timeout between 1 and 60 seconds.")
    params["sslmode"] = _ssl_mode(params.get("sslmode"))
    if params.get("channel_binding", "prefer") not in {"disable", "prefer", "require"}:
        raise InvalidPostgresConnection("Check the PostgreSQL channel binding mode.")
    try:
        addresses = resolve_outbound_addresses(host, allowed_hosts=settings.POSTGRES_TOOL_ALLOWED_HOSTS or [])
    except (UnsafeUserUrlError, OSError):
        raise InvalidPostgresConnection("The PostgreSQL host is unavailable or not allowed.") from None

    # libpq pairs each address with its TLS name and handles failover before any query runs.
    params["host"] = ",".join([host] * len(addresses))
    params["hostaddr"] = ",".join(map(str, addresses))

    # Keep the connector independent of the worker's login files.
    params.setdefault("password", "")
    params.update(
        passfile=os.devnull, sslcertmode="disable", gssencmode="disable",
        require_auth=auth_methods,
    )
    return params

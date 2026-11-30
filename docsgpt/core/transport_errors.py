"""Shared retryable HTTP transport exception types."""

import httpx
import httpx2


_TRANSPORT_ERROR_NAMES = (
    "RemoteProtocolError",
    "ReadError",
    "ReadTimeout",
    "WriteError",
    "WriteTimeout",
    "ConnectError",
    "ConnectTimeout",
    "PoolTimeout",
)

RETRYABLE_TRANSPORT_ERRORS = tuple(
    getattr(module, name) for module in (httpx2, httpx) for name in _TRANSPORT_ERROR_NAMES
)

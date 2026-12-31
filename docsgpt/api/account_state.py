"""The account behind a signed-in request: is it active, and which roles was it granted.

Both request gates call :func:`read_account` once a session token is verified
(``authenticate_request`` in ``docsgpt/app.py`` and ``docsgpt/api/asgi_auth.py``),
so a deactivated account (``users.active = false``, set by an admin or over SCIM)
is refused on every request, and served again as soon as it is reactivated.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from docsgpt.core.settings import settings
from docsgpt.storage.db.repositories.users import UsersRepository
from docsgpt.storage.db.session import db_readonly

logger = logging.getLogger(__name__)

# The 403 body for a signed-in request of a deactivated account. Not a 401: the
# web app answers those by getting a new token, which would be refused as well.
ACCOUNT_DEACTIVATED = {
    "success": False,
    "message": "This account is deactivated. Contact your administrator.",
    "error": "account_deactivated",
}


@dataclass(frozen=True)
class AccountState:
    """What the database says about the account behind a signed-in request."""

    deactivated: bool = False
    granted_roles: tuple[str, ...] = ()


def read_account(token: dict | None) -> AccountState:
    """Read whether the caller's account is deactivated and which roles it was granted.

    Runs once per signed-in request, whatever the ``AUTH_TYPE``; with it unset
    there is a single ``local`` user and nothing is read. An account with no
    ``users`` row is active. A database error is logged and reads as an active
    account without elevated roles, so an outage never locks everybody out.

    Args:
        token: The verified claims of a session, not of a personal access token
            (its own lookup covers a deactivated owner).

    Returns:
        The account's state.
    """
    sub = (token or {}).get("sub")
    if not settings.AUTH_TYPE or not sub:
        return AccountState()
    try:
        with db_readonly() as conn:
            active, roles = UsersRepository(conn).account_state(sub)
    except Exception:
        logger.error("read_account: account read failed for sub=%s", sub, exc_info=True)
        return AccountState()
    return AccountState(deactivated=not active, granted_roles=tuple(roles))

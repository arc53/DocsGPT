"""Whether visuals are ``on``, ``no_scripts`` (shown, their scripts never run) or ``off`` on this instance.

An admin's choice is stored in ``app_metadata`` and wins; ``INLINE_VISUALS``
decides until one is stored. Chat turns read it through a small per-process
cache, so every process follows a change within ``TTL_SECONDS``. A read that
fails keeps the last choice read.
"""

from __future__ import annotations

import logging
import time
from typing import Optional

from sqlalchemy import Connection

from docsgpt.core.settings import settings
from docsgpt.storage.db.repositories.app_metadata import AppMetadataRepository
from docsgpt.storage.db.session import db_readonly

logger = logging.getLogger(__name__)

ON, NO_SCRIPTS, OFF = MODES = ("on", "no_scripts", "off")

#: ``app_metadata`` key of the admin's choice.
KEY = "visuals.mode"
#: Seconds a process trusts the choice it read before reading it again.
TTL_SECONDS = 30.0

_mode: Optional[str] = None
_expires = 0.0


def read(conn: Connection) -> str:
    """The mode at this moment.

    Args:
        conn: Database connection.
    """
    stored = AppMetadataRepository(conn).get(KEY)
    return stored if stored in MODES else settings.INLINE_VISUALS


def save(conn: Connection, mode: str) -> None:
    """Store an admin's choice. The caller calls ``invalidate`` once the transaction commits.

    Args:
        conn: Database connection.
        mode: One of ``MODES``.
    """
    AppMetadataRepository(conn).set(KEY, mode)


def invalidate() -> None:
    """Make the next ``current()`` in this process read the choice again."""
    global _expires
    _expires = 0.0


def current() -> str:
    """The mode, at most ``TTL_SECONDS`` old."""
    global _mode, _expires
    now = time.monotonic()
    if now >= _expires:
        try:
            with db_readonly() as conn:
                _mode = read(conn)
        except Exception:
            logger.warning("Could not read whether visuals are on; the last choice read stays", exc_info=True)
        _expires = now + TTL_SECONDS
    return _mode or settings.INLINE_VISUALS

"""Role checks and shared refusals for the source routes (sources, chunks, upload, search, website).

Thin wrappers over :mod:`docsgpt.api.user.resource_access` so every source
endpoint resolves the row the same way and answers denials with the same
JSON shape: 404 when the caller can't see the source, 403 when they can but
their role may not perform the action.
"""

from __future__ import annotations

from typing import ContextManager, Optional

from flask import Response, jsonify, make_response
from sqlalchemy import Connection

from docsgpt.api.user.resource_access import AccessDenied, ResourceAccess, require
from docsgpt.api.user.utils import error_response
from docsgpt.storage.db import source_store
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.vectorstore.index_lock import source_index_lock

#: The sync schedules a source can have.
SYNC_FREQUENCIES = ("never", "daily", "weekly", "monthly")

#: The ``source_busy`` wording: a request found a sync or page change holding the source's index lock.
SOURCE_BUSY = "Another change to this source is still running; try again when it finishes"

#: How long a request (a source delete, a chunk edit) waits for a sync or page change on the source before a 409.
EDIT_LOCK_WAIT_SECONDS = 3.0


def edit_lock(source_id: str) -> ContextManager[None]:
    """The source's index lock, as a request takes it: a few seconds' wait, then ``SourceBusy``.

    A sync or a Website page change loads a FAISS index once and saves the
    whole of it, so a chunk edit made meanwhile would be lost, and a delete
    would see the index saved again afterwards.

    Args:
        source_id: The source.

    Returns:
        The lock's context manager.
    """
    return source_index_lock(source_id, wait_seconds=EDIT_LOCK_WAIT_SECONDS, poll_seconds=0.25)


def load_source(
    conn: Connection, source_id: Optional[str], user: str, action: str
) -> tuple[dict, ResourceAccess]:
    """Check ``action`` on a source and return its row with the caller's access.

    The row is fetched by the canonical id only after the check passes, so a
    team member gets the owner's row without ownership scoping.

    Args:
        conn: Open database connection.
        source_id: Source id from the request (UUID or legacy id).
        user: The caller's ``sub``.
        action: A ``source`` action from ``resource_access.ACTIONS``.

    Returns:
        tuple: ``(source_row, ResourceAccess)``; write as ``ra.owner_id``.

    Raises:
        AccessDenied: 404 when not visible, 403 when the role can't do it.
    """
    if not source_id:
        raise AccessDenied(404, "Source not found")
    ra = require(conn, "source", str(source_id), user, action)
    doc = SourcesRepository(conn).get_by_id(ra.resource_id)
    if doc is None:
        raise AccessDenied(404, "Source not found")
    return doc, ra


def store_refusal(row: dict, confirmation: dict | None = None) -> Response | None:
    """Refuse a mismatched destination before any source changes, uploads or billing."""
    change = source_store.mismatch(row)
    if source_store.can_write(row, confirmation):
        return None
    if source_store.is_unchecked(change):
        return _unchecked_response(change)
    message = (
        f"This source was indexed in {change['indexed']}. The configured store is {change['configured']}. "
        "Change a chunking setting in source settings, save and confirm reingestion to rebuild the index."
        if change else "The vector store changed since confirmation. Reopen source settings."
    )
    return error_response(
        message, 409, code="vector_store_mismatch", message=message, vector_store_mismatch=change,
    )


def unchecked_refusal(row: dict) -> Response | None:
    """Refuse a chunking save while the source's store can't be checked, so no rebuild is offered on a guess."""
    change = source_store.mismatch(row)
    return _unchecked_response(change) if source_store.is_unchecked(change) else None


def _unchecked_response(change: dict[str, str]) -> Response:
    """The 409 for a source whose store can't be checked."""
    message = source_store.UNCHECKED_MESSAGE
    return error_response(
        message, 409, code="vector_store_unchecked", message=message, vector_store_mismatch=change,
    )


def denied_response(err: AccessDenied):
    """The JSON error response for an :class:`AccessDenied`."""
    return make_response(
        jsonify({"success": False, "message": err.message}), err.status
    )

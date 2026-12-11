"""A queued ``sync_source`` message must bind on this release's worker and on one not upgraded yet."""

from __future__ import annotations

import inspect
from typing import Any


def previous_sync_source(
    self,
    source_data,
    job_name,
    user,
    loader,
    sync_frequency,
    retriever,
    doc_id,
    connection_id=None,
    actor_id=None,
    idempotency_key=None,
    lock_wait_seconds=None,
    notify_skip=True,
):
    """``sync_source`` as the previous release takes it: ``retriever`` and ``doc_id`` are required."""


def assert_sync_binds_on_both_releases(args: tuple = (), kwargs: dict | None = None) -> None:
    """Bind a published ``sync_source`` message on the previous release's signature and on this one's.

    Args:
        args: The message's positional arguments.
        kwargs: Its keyword arguments.
    """
    from docsgpt.api.user.tasks import sync_source

    kwargs: dict[str, Any] = dict(kwargs or {})
    inspect.signature(previous_sync_source).bind(None, *args, **kwargs)
    inspect.signature(sync_source.run).bind(*args, **kwargs)

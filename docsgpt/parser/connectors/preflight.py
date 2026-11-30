"""Check a connector selection's size from its listing, before an ingest of it is queued.

A request that creates a connector source lists the selection (metadata
only) and refuses one over the file cap, or clearly over the token cap, with
the estimate in hand. The check is best effort: a listing that fails, cannot
be made, or takes longer than ``INGEST_PREFLIGHT_TIMEOUT`` is not held
against the request, because the worker makes the same check after its own
listing, before it downloads anything.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, Optional

from docsgpt.core.settings import settings
from docsgpt.parser.connectors.base import BaseConnectorLoader, ListingDeadlineExceeded
from docsgpt.parser.connectors.connector_creator import ConnectorCreator
from docsgpt.parser.ingest_limits import (
    ListingEstimate,
    check_file_count,
    check_listing,
    estimate_listing,
    token_limit_for,
)

logger = logging.getLogger(__name__)


def preflight_selection(
    source_type: str, connection_id: str, selection: Dict[str, Any], owner: Optional[str],
) -> Optional[ListingEstimate]:
    """List a selection and refuse it when it is too large to ingest.

    Args:
        source_type: The connector (``google_drive``, ``share_point``...).
        connection_id: The connection whose account lists the files.
        selection: ``file_ids``, ``folder_ids`` and ``recursive``, as the ingest will get them.
        owner: The new source's owner, whose token limit applies.

    Returns:
        The selection's estimate, or ``None`` when it could not be listed
        here (the worker then checks it).

    Raises:
        IngestTooLarge: The listing has more files than ``INGEST_MAX_FILES``
            (``too_many_files``), or its estimated tokens are clearly over the
            owner's limit (``too_big_estimated``).
    """
    timeout = int(settings.INGEST_PREFLIGHT_TIMEOUT)
    if timeout <= 0:
        return None
    try:
        loader = ConnectorCreator.create_connector(source_type, None, connection_id=connection_id)
        if getattr(type(loader), "list_selection", None) in (None, BaseConnectorLoader.list_selection):
            return None
        loader.listing_deadline = time.monotonic() + timeout
        listing = loader.list_selection(selection)
    except ListingDeadlineExceeded:
        logger.info("Listing a %s selection took over %ss; its size is checked by the worker", source_type, timeout)
        return None
    except Exception:  # noqa: BLE001 - the worker lists again and reports what is wrong
        logger.warning("Could not list a %s selection before queueing its ingest", source_type, exc_info=True)
        return None
    if listing is None:
        return None
    check_file_count(len(listing.entries))
    estimate = estimate_listing(listing.entries)
    check_listing(estimate, token_limit_for(owner))
    return estimate

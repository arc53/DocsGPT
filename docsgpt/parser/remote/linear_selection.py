"""Select the most recently updated Linear records across all picks, before indexing any of them."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Awaitable, Callable

from docsgpt.connectors import linear
from docsgpt.connectors.mcp import MCPToolError
from docsgpt.storage.db.document_identity import upstream_time

_LATEST = datetime.max.replace(tzinfo=timezone.utc)


@dataclass
class Candidate:
    """A listed record and the pick it came from, ranked by its original listing time."""

    key: str
    record: dict
    pick: dict
    updated: datetime | None

    def rank(self) -> tuple:
        """Newest first, undated last, with ascending stable IDs breaking ties in either group."""
        return self.updated is None, _LATEST - (self.updated or _LATEST), self.key


@dataclass
class _Listing:
    """A pick's unread pages, bounded above by its last update time only while descending."""

    pick: dict
    pages: AsyncIterator[linear.Page]
    bound: datetime | None = None


def _add(
    pool: dict[str, Candidate], aliases: dict[str, str], record: dict, pick: dict, updated: datetime | None,
) -> None:
    """Coalesce overlapping records by UUID, including copies with only the human-readable identifier."""
    item_id = record["id"].strip() if isinstance(record.get("id"), str) else ""
    identifier = record["identifier"].strip() if isinstance(record.get("identifier"), str) else ""
    if not (item_id or identifier):
        raise linear.IncompleteListing("Incomplete Linear listing (missing record ID). Retry the sync.")
    if item_id and identifier and item_id != identifier:
        aliases[identifier] = item_id
        fallback = pool.pop(identifier, None)
        if fallback:
            fallback.key = item_id
            fallback.record = {**fallback.record, "id": item_id, "identifier": identifier}
            if item_id not in pool or fallback.rank() < pool[item_id].rank():
                pool[item_id] = fallback
    key = aliases.get(item_id or identifier, item_id or identifier)
    record = {**record, "id": key}
    if identifier or key != item_id:
        record["identifier"] = identifier or item_id
    candidate = Candidate(key, record, pick, updated)
    previous = pool.get(key)
    if previous is None or candidate.rank() < previous.rank():
        pool[key] = candidate
    elif previous.updated == updated:
        # A team and a project can show different previews of the same revision.
        for field in ("description", "content"):
            if linear.has_body(record, field) and not linear.has_body(previous.record, field):
                previous.record[field] = record[field]
                previous.record.pop(f"{field}Truncated", None)


async def newest(
    session: Any,
    kind: str,
    picks: list[tuple[tuple[str, ...], dict]],
    limit: int,
    *,
    readable: Callable[[Candidate], Awaitable[bool]] | None = None,
) -> tuple[list[Candidate], bool]:
    """Find the top distinct records across picks, and whether the cap excluded more.

    Read each head before following ordered inputs with the newest possible
    remaining update. Equal timestamps can still change the winners by ID.
    If the tool lacks ordering, dates are missing or an inversion is observed,
    scan to the end within each listing's page budget.

    Only a cap and a page of candidates need survive between reads. For
    project documents, check readability in rank order before discarding
    alternatives, so a failed detail read never spends a slot.
    """
    extra = {"orderBy": "updatedAt", "includeArchived": False}
    pending = [
        _Listing(pick, linear.pages(session, f"list_{kind}", kind, {names: pick["id"]}, extra=extra))
        for names, pick in sorted(picks, key=lambda pair: (pair[0][0] != "team", pair[1]["id"]))
    ]
    pool: dict[str, Candidate] = {}
    # A later page may use only the display ID of a discarded preview.
    # Retain its ID mapping without keeping the preview or its body.
    aliases: dict[str, str] = {}
    limited = False
    ordered = True

    async def trim(bound: datetime | None = None) -> bool:
        """Keep the best readable records. Stop checking if an unread page could still win."""
        nonlocal limited
        kept = {}
        for item in sorted(pool.values(), key=Candidate.rank):
            if len(kept) == limit:
                limited = True
                break
            if bound is not None and (item.updated is None or item.updated <= bound):
                return False
            if readable is not None and not await readable(item):
                del pool[item.key]
                continue
            kept[item.key] = item
        pool.clear()
        pool.update(kept)
        return len(pool) == limit

    while pending:
        listing = max(pending, key=lambda stream: stream.bound or _LATEST)
        if ordered and listing.bound and len(pool) >= limit and await trim(listing.bound):
            limited = True
            break
        pending.remove(listing)
        try:
            page = await anext(listing.pages)
        except MCPToolError as exc:
            raise linear.IncompleteListing(
                f"Incomplete Linear listing (list_{kind} failed). Check the selection and retry."
            ) from exc
        ordered = ordered and page.ordered_by_update
        for record in page.records:
            updated = upstream_time(record.get("updatedAt"))
            if updated is None or (listing.bound and updated > listing.bound):
                ordered = False
            listing.bound = updated
            _add(pool, aliases, record, listing.pick, updated)
            if len(pool) > limit + linear.PAGE_SIZE:
                await trim()
        if page.has_more:
            pending.append(listing)
    await trim()
    return list(pool.values()), limited

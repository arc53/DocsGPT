"""Select the most recently updated Linear records across all picks, before indexing any of them."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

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

    Linear's MCP tools can accept orderBy without guaranteeing descending
    order across pages. Exhaust each listing within its page budget before
    treating the selected records as a complete replacement.

    Only a cap and a page of candidates need survive between reads. For
    project documents, check readability in rank order before discarding
    alternatives, so a failed detail read never spends a slot.
    """
    extra = {"orderBy": "updatedAt", "includeArchived": False}
    pool: dict[str, Candidate] = {}
    # A later page may use only the display ID of a discarded preview.
    # Retain its ID mapping without keeping the preview or its body.
    aliases: dict[str, str] = {}
    limited = False

    async def trim() -> None:
        """Keep the best readable records seen so far."""
        nonlocal limited
        kept = {}
        for item in sorted(pool.values(), key=Candidate.rank):
            if len(kept) == limit:
                limited = True
                break
            if readable is not None and not await readable(item):
                continue
            kept[item.key] = item
        pool.clear()
        pool.update(kept)

    for names, pick in sorted(picks, key=lambda pair: (pair[0][0] != "team", pair[1]["id"])):
        try:
            async for page in linear.pages(session, f"list_{kind}", kind, {names: pick["id"]}, extra=extra):
                for record in page.records:
                    _add(pool, aliases, record, pick, upstream_time(record.get("updatedAt")))
                    if len(pool) > limit + linear.PAGE_SIZE:
                        await trim()
        except MCPToolError as exc:
            raise linear.IncompleteListing(
                f"Incomplete Linear listing (list_{kind} failed). Check the selection and retry."
            ) from exc
    await trim()
    return list(pool.values()), limited

"""Select the most recently updated Linear records across all picks, before indexing any of them."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from docsgpt.connectors import linear
from docsgpt.connectors.mcp import MCPToolError
from docsgpt.storage.db.document_identity import upstream_time

_LATEST = datetime.max.replace(tzinfo=timezone.utc)
_RANK_FIELDS = {"id", "identifier", "updatedAt"}


@dataclass
class Candidate:
    """A selected record, its stable listing key and the pick it came from."""

    key: str
    record: dict
    pick: dict
    aliases: frozenset[str]


def _identity(record: dict) -> tuple[str, str]:
    """Read the listing key and any separate display identifier."""
    item_id = record["id"].strip() if isinstance(record.get("id"), str) else ""
    identifier = record["identifier"].strip() if isinstance(record.get("identifier"), str) else ""
    if not (item_id or identifier):
        raise linear.IncompleteListing("Incomplete Linear listing (missing record ID). Retry the sync.")
    return item_id or identifier, identifier


@dataclass(slots=True)
class _Preview:
    """Only identity, rank and a page reference survive eviction of the full record."""

    key: str
    identifier: str
    updated: datetime | None
    timestamp: str | int | float | None
    pick: dict
    complete: bool
    reread: linear.PageReader | None

    def rank(self, key: str) -> tuple:
        """Newest first, undated last, then the resolved ID and a complete copy of the same revision."""
        return self.updated is None, _LATEST - (self.updated or _LATEST), key, not self.complete

    def candidate(self, key: str, aliases: frozenset[str], record: dict | None) -> Candidate:
        """Use the final UUID, retaining the display name from an identifier-only preview."""
        record = {**(record or {"updatedAt": self.timestamp}), "id": key}
        if self.identifier or self.key != key:
            record["identifier"] = self.identifier or self.key
        return Candidate(key, record, self.pick, aliases)


@dataclass
class _Recovery:
    """Share the most recent recovery read across winners without retaining every page."""

    source: linear.PageReader | None = None
    records: tuple[dict, ...] = ()

    async def restore(self, preview: _Preview, field: str) -> dict:
        """Only recover the same revision and identity that participated in ranking."""
        assert preview.reread is not None
        if self.source is not preview.reread:
            self.records = tuple(await preview.reread())
            self.source = preview.reread
        for record in self.records:
            if (
                _identity(record) == (preview.key, preview.identifier)
                and upstream_time(record.get("updatedAt")) == preview.updated
                and linear.has_body(record, field) == preview.complete
            ):
                return record
        raise linear.IncompleteListing("Incomplete Linear listing (record changed during selection). Retry the sync.")


async def newest(
    session: Any,
    kind: str,
    picks: list[tuple[tuple[str, ...], dict]],
    limit: int,
    *,
    readable: Callable[[Candidate], Awaitable[bool]] | None = None,
    empty: list[dict] | None = None,
) -> tuple[list[Candidate], bool]:
    """Find the top distinct records across picks, and whether the cap excluded more.

    Linear's MCP tools can accept orderBy without guaranteeing descending
    order across pages. Exhaust each listing within its page budget. An
    older copy can still resolve a display ID, changing both the number of
    distinct records and their order at a timestamp tie.

    Keep compact ranks for each listing key. Cache up to two previews per
    slot plus a page, with the second slot reserved for overlap or document
    backfill. Recover evicted records only if they become winners.

    Picks whose complete listing held no record at all are added to ``empty``.
    """
    extra = {"orderBy": "updatedAt", "includeArchived": False}
    field = "description" if kind == "issues" else "content"
    previews: dict[str, _Preview] = {}
    records: dict[str, dict] = {}
    owners: dict[str, str | None] = {}

    def add(record: dict, pick: dict, page: linear.Page) -> None:
        """Remember every ID association, including ones supplied by older copies."""
        key, identifier = _identity(record)
        if identifier and identifier != key:
            owners[identifier] = key if owners.get(identifier, key) == key else None
        stamp = record.get("updatedAt")
        preview = _Preview(
            key, identifier, upstream_time(stamp), stamp if isinstance(stamp, (str, int, float)) else None,
            pick, linear.has_body(record, field), None if record.keys() <= _RANK_FIELDS else page.reread,
        )
        previous = previews.get(key)
        if previous and previous.rank(key) <= preview.rank(key):
            return
        if previous and previous.updated == preview.updated and key in records:
            # Another pick supplied the missing body of this same revision.
            record = {**records[key], **record, f"{field}Truncated": False}
        previews[key] = preview
        if preview.reread is None:
            records.pop(key, None)
        else:
            records[key] = record
        if len(records) > 2 * limit + linear.PAGE_SIZE:
            ranked = sorted(records, key=lambda k: previews[k].rank(k))
            if readable is not None:
                # Even if every leading document fails, the best complete bodies can fill the cap.
                ranked[limit:] = sorted(ranked[limit:], key=lambda k: not previews[k].complete)
            for discarded in ranked[2 * limit:]:
                del records[discarded]

    try:
        for names, pick in sorted(picks, key=lambda pair: (pair[0][0] != "team", pair[1]["id"])):
            listed = False
            async for page in linear.pages(session, f"list_{kind}", kind, {names: pick["id"]}, extra=extra):
                for record in page.records:
                    listed = True
                    add(record, pick, page)
            if empty is not None and not listed:
                empty.append(pick)

        aliases: dict[str, set[str]] = {}
        for identifier, owner in owners.items():
            if owner is not None:
                aliases.setdefault(owner, set()).add(identifier)
        distinct: dict[str, _Preview] = {}
        for preview in previews.values():
            key = owners.get(preview.key, preview.key)
            if key is None or (key != preview.key and preview.key in aliases):
                raise linear.IncompleteListing("Incomplete Linear listing (ambiguous identifier). Retry the sync.")
            if key not in distinct or preview.rank(key) < distinct[key].rank(key):
                distinct[key] = preview

        selected = []
        recovery = _Recovery()
        for key in sorted(distinct, key=lambda k: distinct[k].rank(k)):
            if len(selected) == limit:
                return selected, True
            preview = distinct[key]
            record = records.get(preview.key)
            evicted = record is None and preview.reread is not None
            if evicted and (readable is None or preview.complete):
                record = await recovery.restore(preview, field)
            item = preview.candidate(key, frozenset(aliases.get(key, ())), record)
            if readable is not None and not await readable(item):
                continue
            if evicted and record is None:
                # Only recover the listing metadata once the detail tool has supplied a body.
                item.record = {**await recovery.restore(preview, field), **item.record}
            selected.append(item)
        return selected, False
    except MCPToolError as exc:
        raise linear.IncompleteListing(
            f"Incomplete Linear listing (list_{kind} failed). Check the selection and retry."
        ) from exc

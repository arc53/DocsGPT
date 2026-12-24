"""Linear through its MCP server: what a sync can pick, and reading issues and documents.

Linear's hosted MCP server (``mcp.linear.app``) is its own OAuth issuer, and
the tokens it grants are for that server. Knowledge sync therefore reads
Linear through the same MCP tools the agents use (``list_issues``,
``get_issue``, ``list_comments``, ``list_documents``...), signed in with the
Linear connection, so one sign-in powers both and nobody registers an OAuth
app. Linear publishes no output schema for these tools, so records are read
defensively: a value may be a string or an object with a ``name``.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from functools import partial
from typing import Any, AsyncIterator, Awaitable, Callable, Iterator, Optional

from docsgpt.connectors import catalog
from docsgpt.core.settings import settings

logger = logging.getLogger(__name__)

LINEAR_CONNECTOR = "mcp:linear"
LINEAR_MCP_URL = "https://mcp.linear.app/mcp"
# What one sync indexes is capped by LINEAR_MAX_ISSUES, LINEAR_MAX_DOCUMENTS and LINEAR_MAX_COMMENTS.
# Teams and projects offered in the picker.
MAX_PICKER_ITEMS = 250
# LINEAR_MAX_PAGES bounds how many of these pages one listing may read.
PAGE_SIZE = 100

_IDENTIFIER = re.compile(r"^[A-Za-z][A-Za-z0-9_]*-\d+$")
_TRUNCATED = re.compile(r"\(truncated\b", re.IGNORECASE)
_LIST_KEYS = ("nodes", "items", "results", "data")
_PRIORITIES = {0: "No priority", 1: "Urgent", 2: "High", 3: "Medium", 4: "Low"}


class LinearSyncError(ValueError):
    """Linear's MCP server cannot do what the sync needs (a tool or filter is gone)."""

    # Tells the UI which explanation to show.
    reason = "linear_incomplete"


class IncompleteListing(LinearSyncError):
    """The records returned so far cannot establish which items belong in the index."""


class PageLimitReached(IncompleteListing):
    """A listing needs more pages than ``LINEAR_MAX_PAGES`` allows."""

    reason = "linear_page_limit"


class UnconfirmedPicks(LinearSyncError):
    """Picks with indexed records list empty, and the account could not be seen to reach them."""

    reason = "linear_unconfirmed"

    def __init__(self, picks: list[tuple[str, dict]]) -> None:
        """Name the picks in the error.

        Args:
            picks: ``("team" | "project", pick)`` for each unconfirmed pick.
        """
        names = [(kind, pick.get("name") or pick.get("key") or pick["id"]) for kind, pick in picks]
        self.picks = [name for _, name in names]
        super().__init__(
            f"Linear returned no items for {', '.join(f'{kind} {name}' for kind, name in names)}, and DocsGPT could "
            "not confirm the connected account's access. The index is unchanged. Check the access in Linear and sync "
            "again. If a team or project was deleted in Linear, remove this source and add it again without it."
        )


def _incomplete(tool: str, reason: str) -> IncompleteListing:
    """Describe a broken listing without exposing cursor values or records."""
    return IncompleteListing(
        f"Incomplete Linear listing ({tool}, {reason}). Retry or choose smaller teams or projects."
    )


def mcp_url() -> str:
    """The Linear preset's MCP endpoint."""
    definition = catalog.get_definition(LINEAR_CONNECTOR)
    return (definition.mcp_url if definition and definition.mcp_url else None) or LINEAR_MCP_URL


# ---------------------------------------------------------------------------
# What a source syncs
# ---------------------------------------------------------------------------


def _truthy(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off")
    return bool(value)


def _picked(values: Any, fields: tuple[str, ...]) -> list[dict]:
    picked: dict[str, dict] = {}
    for value in values if isinstance(values, list) else []:
        record = value if isinstance(value, dict) else {"id": value}
        item_id = str(record.get("id") or "").strip()
        if not item_id:
            continue
        current = picked.setdefault(item_id, {"id": item_id, **{f: "" for f in fields}})
        for field in fields:
            current[field] = current[field] or str(record.get(field) or "").strip()
    return list(picked.values())


def normalize_selection(items: Any) -> dict:
    """What a Linear source syncs, as it is stored in ``sources.remote_data``.

    Args:
        items: The wizard's choice (or a stored ``remote_data``, possibly as
            JSON): ``teams`` and ``projects`` as ids or ``{id, key, name}``
            records, ``include_comments`` (on unless turned off) and
            ``include_documents`` (the picked projects' documents).

    Returns:
        ``{teams: [{id, key, name}], projects: [{id, name}],
        include_comments, include_documents}``.

    Raises:
        ValueError: Nothing to sync was picked.
    """
    if isinstance(items, str):
        try:
            items = json.loads(items)
        except ValueError:
            items = {}
    items = items if isinstance(items, dict) else {}
    selection = {
        "teams": _picked(items.get("teams"), ("key", "name")),
        "projects": _picked(items.get("projects"), ("name",)),
        "include_comments": _truthy(items.get("include_comments"), True),
        "include_documents": _truthy(items.get("include_documents"), False),
    }
    if not selection["teams"] and not selection["projects"]:
        raise ValueError("Pick at least one Linear team or project")
    return selection


def selection_name(selection: dict) -> str:
    """``Linear · Engineering, Acme``: a source's default name, from what it syncs."""
    names = [item.get("name") for item in (*selection["teams"], *selection["projects"]) if item.get("name")]
    return f"Linear · {', '.join(names)}" if names else "Linear"


# ---------------------------------------------------------------------------
# Reading tool answers
# ---------------------------------------------------------------------------


def _has_error(envelope: dict) -> bool:
    """Check both MCP and GraphQL error fields, including responses with partial data."""
    return bool(envelope.get("errors") or envelope.get("error") or envelope.get("isError"))


def _pagination(envelopes: list[dict], tool: str) -> tuple[bool, Optional[str]]:
    """Combine pagination signals from the connection, its wrappers and their pageInfo objects."""
    more: bool | None = None
    cursor: str | None = None
    continuation = False
    for envelope in envelopes:
        for info in (envelope, envelope.get("pageInfo", {})):
            if not isinstance(info, dict):
                raise _incomplete(tool, "invalid page info")
            if _has_error(info):
                raise _incomplete(tool, "listing error")
            for field in ("hasNextPage", "hasMore"):
                if field not in info:
                    continue
                flag = info[field]
                if not isinstance(flag, bool) or (more is not None and more != flag):
                    raise _incomplete(tool, "invalid or conflicting page info")
                more = flag
            for field in ("nextCursor", "endCursor", "cursor"):
                value = info.get(field)
                if value is None:
                    continue
                if not isinstance(value, str) or not value.strip() or (cursor is not None and cursor != value):
                    raise _incomplete(tool, "invalid or conflicting cursor")
                cursor = value
                # A GraphQL endCursor can identify the last item even on a terminal page.
                continuation |= field != "endCursor"
    if more is False and continuation:
        raise _incomplete(tool, "conflicting page info and cursor")
    return more if more is not None else cursor is not None, cursor


def _read_page(payload: Any, key: str, tool: str) -> tuple[Iterator[dict], bool, Optional[str]]:
    """Read a bare list, a named list or a GraphQL connection, including its own page info.

    A missing or malformed list must never count as an empty one. A missing
    cursor with more to come matters only if the caller needs the next page.
    """
    envelopes = []
    if isinstance(payload, list):
        records = payload
    elif isinstance(payload, dict):
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        group = data.get(key, data)
        envelopes = [item for item in (group, data, payload) if isinstance(item, dict)]
        records = group
        if isinstance(group, dict):
            records = next((group[k] for k in _LIST_KEYS if isinstance(group.get(k), list)), None)
    else:
        raise _incomplete(tool, "invalid response")
    if not isinstance(records, list) or not all(isinstance(item, dict) for item in records):
        raise _incomplete(tool, "invalid records")
    more, cursor = _pagination(envelopes, tool)
    return iter(records), more, cursor


def unwrap(payload: Any, key: str, *, identities: frozenset[str]) -> dict:
    """Read a detail only if every explicit identity agrees with the selected record.

    Some tools return only a body, while others use an identifier in place
    of the UUID. An error or conflicting ID on any wrapper invalidates the
    whole detail, even if the nested body looks complete.
    """
    if not isinstance(payload, dict):
        return {}
    data = payload.get("data", payload)
    if not isinstance(data, dict):
        return {}
    record = data.get(key, data)
    for envelope in (payload, data, record):
        if not isinstance(envelope, dict) or _has_error(envelope):
            return {}
        for field in ("id", "identifier", "uuid", f"{key}Id"):
            if field in envelope:
                value = envelope[field]
                if not isinstance(value, str) or value.strip() not in identities:
                    return {}
    return record


def name_of(value: Any) -> str:
    """A person's, state's or label's name, whether Linear sent a string or an object."""
    if isinstance(value, dict):
        value = value.get("name") or value.get("displayName") or value.get("title") or value.get("key")
    return str(value).strip() if value not in (None, "") else ""


def names_of(values: Any) -> list[str]:
    """Label names from a list of strings or objects (or a ``{nodes: [...]}``)."""
    if isinstance(values, dict):
        values = values.get("nodes")
    return [name for name in (name_of(value) for value in values or []) if name] if isinstance(values, list) else []


def priority_of(value: Any) -> str:
    """``High``: a priority given as a label, an object or Linear's 0-4 number."""
    if isinstance(value, dict):
        return str(value.get("name") or _PRIORITIES.get(value.get("value"), "")).strip()
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return _PRIORITIES.get(value, "") if value else ""
    return str(value or "").strip()


def issue_identifier(issue: dict) -> str:
    """``ENG-123``: the identifier people use, which list tools may send as the ``id``."""
    identifier = issue.get("identifier")
    if identifier:
        return str(identifier)
    item_id = str(issue.get("id") or "")
    return item_id if _IDENTIFIER.match(item_id) else ""


def is_truncated(text: Any) -> bool:
    """Whether Linear clipped a description in a list (it marks it ``(truncated…)``)."""
    return isinstance(text, str) and bool(_TRUNCATED.search(text))


def has_body(record: dict, field: str) -> bool:
    """Whether the field contains readable text rather than an empty or clipped preview."""
    value = record.get(field)
    return (
        isinstance(value, str) and bool(value.strip()) and not is_truncated(value)
        and not record.get(f"{field}Truncated")
    )


# ---------------------------------------------------------------------------
# Calling the tools
# ---------------------------------------------------------------------------


async def _schema(session: Any, tool: str) -> dict:
    schema = await session.input_schema(tool)
    if schema is None:
        raise LinearSyncError(f"Linear's MCP server no longer offers {tool}")
    return schema


def argument(schema: dict, *names: str) -> Optional[str]:
    """The first of ``names`` the tool takes; the first name when the schema lists no properties."""
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(properties, dict) or not properties:
        return names[0]
    return next((name for name in names if name in properties), None)


def _page_size(schema: dict, name: str) -> int:
    spec = (schema.get("properties") or {}).get(name) if isinstance(schema, dict) else None
    maximum = spec.get("maximum") if isinstance(spec, dict) else None
    return min(PAGE_SIZE, int(maximum)) if isinstance(maximum, (int, float)) and maximum > 0 else PAGE_SIZE


def _accepts_option(spec: Any, value: str | bool) -> bool:
    """Allow nullable boolean filters while requiring a simple schema for sort options."""
    if not isinstance(spec, dict) or "$ref" in spec:
        return False
    choices = spec.get("enum", [value])
    # JSON booleans are distinct from 0 and 1, unlike Python's False and True.
    if not isinstance(choices, list) or not any(type(v) is type(value) and v == value for v in choices):
        return False
    if "const" in spec and (type(spec["const"]) is not type(value) or spec["const"] != value):
        return False
    for keyword in ("anyOf", "oneOf", "allOf"):
        if keyword not in spec:
            continue
        branches = spec[keyword]
        if not isinstance(value, bool) or not isinstance(branches, list) or not branches:
            return False
        matches = sum(_accepts_option(branch, value) for branch in branches)
        if not matches or (keyword == "oneOf" and matches != 1) or (keyword == "allOf" and matches != len(branches)):
            return False
    expected = "string" if isinstance(value, str) else "boolean"
    allowed = spec.get("type", expected)
    return expected in allowed if isinstance(allowed, list) else allowed == expected


PageReader = Callable[[], Awaitable[Iterator[dict]]]


@dataclass(frozen=True)
class Page:
    """One page, with a way to recover a discarded preview within the same listing budget."""

    records: Iterator[dict]
    has_more: bool
    reread: PageReader


async def pages(
    session: Any, tool: str, key: str, filters: dict, *, extra: Optional[dict] = None,
) -> AsyncIterator[Page]:
    """Yield whole pages, raising if a required page cannot be read.

    Required filters are never dropped. Optional arguments such as
    ``orderBy`` are sent only when advertised. A consumer with enough
    evidence to stop may do so before requesting a broken next page.
    """
    schema = await _schema(session, tool)
    arguments: dict = {}
    for names, value in filters.items():
        name = argument(schema, *names)
        if name is None:
            raise LinearSyncError(f"Linear's {tool} can no longer filter by {names[0]}")
        arguments[name] = value
    size_name = argument(schema, "limit", "first")
    if size_name:
        arguments[size_name] = _page_size(schema, size_name)
    properties = schema.get("properties") if isinstance(schema, dict) else None
    for name, value in (extra or {}).items():
        if isinstance(properties, dict) and _accepts_option(properties.get(name), value):
            arguments[name] = value
    cursor_name = argument(schema, "cursor", "after")
    cursor: Optional[str] = None
    seen: set[str] = set()
    budget = remaining = int(settings.LINEAR_MAX_PAGES)

    async def read(params: dict) -> tuple[Iterator[dict], bool, Optional[str]]:
        """Charge both pagination and any later recovery to this pick."""
        nonlocal remaining
        if not remaining:
            raise PageLimitReached(
                f"Incomplete Linear listing ({tool}, more results after {budget} pages). "
                "Raise LINEAR_MAX_PAGES or choose smaller teams or projects."
            )
        remaining -= 1
        return _read_page(await session.call(tool, params), key, tool)

    async def reread(params: dict) -> Iterator[dict]:
        """Keep just the request, never a reference to the original page of bodies."""
        records, _, _ = await read(params)
        return records

    while True:
        params = {**arguments, **({cursor_name: cursor} if cursor else {})}
        records, more, cursor = await read(params)
        yield Page(records, more, partial(reread, params))
        if not more:
            return
        if not cursor or not cursor_name:
            raise _incomplete(tool, "missing or unsupported cursor")
        if cursor in seen:
            raise _incomplete(tool, "repeated cursor")
        seen.add(cursor)


async def paged(
    session: Any,
    tool: str,
    key: str,
    filters: dict,
    *,
    limit: Optional[int],
    extra: Optional[dict] = None,
) -> AsyncIterator[dict]:
    """Yield up to ``limit`` picker records, warning if pagination stops early."""
    yielded = 0
    try:
        async for page in pages(session, tool, key, filters, extra=extra):
            for record in page.records:
                yield record
                yielded += 1
                if limit is not None and yielded >= limit:
                    return
    except IncompleteListing as exc:
        logger.warning("%s", exc)


async def list_workspace(session: Any) -> dict:
    """The teams and projects a Linear account can see, for the sync picker.

    Returns:
        ``{teams: [{id, key, name}], projects: [{id, name, state, teams}]}``,
        each sorted by name.
    """
    teams = []
    async for team in paged(session, "list_teams", "teams", {}, limit=MAX_PICKER_ITEMS):
        if team.get("id"):
            teams.append({"id": str(team["id"]), "key": str(team.get("key") or ""),
                          "name": name_of(team.get("name")) or str(team.get("key") or team["id"])})
    projects = []
    async for project in paged(session, "list_projects", "projects", {}, limit=MAX_PICKER_ITEMS,
                               extra={"includeArchived": False}):
        if project.get("id"):
            project_teams = project.get("teams") or ([project["team"]] if project.get("team") else [])
            projects.append({
                "id": str(project["id"]),
                "name": name_of(project.get("name")) or str(project["id"]),
                "state": name_of(project.get("state") or project.get("status")),
                "teams": names_of(project_teams),
            })
    return {
        "teams": sorted(teams, key=lambda t: t["name"].lower()),
        "projects": sorted(projects, key=lambda p: p["name"].lower()),
    }

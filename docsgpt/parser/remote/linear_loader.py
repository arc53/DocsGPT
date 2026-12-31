"""Load Linear issues and documents as Knowledge, through Linear's MCP server.

A Linear source names teams and projects (see
``docsgpt.connectors.linear.normalize_selection``). Each issue becomes one
document: its identifier and title, state, assignee, priority, labels,
description and, optionally, its comments. With ``include_documents`` the
picked projects' Linear documents come too. Every document carries its
Linear URL as ``source``, so answers cite the issue.

Each sync selects the newest issues and project documents independently
across the source's picks. Only a proven selection can replace indexed
content, whether the worker applies a diff or rebuilds the whole index.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from docsgpt.connectors import linear
from docsgpt.connectors.mcp import MCPToolError, run_connection_session
from docsgpt.core.settings import settings
from docsgpt.parser.remote.base import BaseRemote, tree_segment
from docsgpt.parser.remote.linear_selection import Candidate, newest
from docsgpt.parser.remote.remote_documents import remote_identity
from docsgpt.parser.schema.base import Document
from docsgpt.storage.db.document_identity import document_facts, linear_key

logger = logging.getLogger(__name__)


def _connection(connection_id: str) -> Optional[dict]:
    from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository
    from docsgpt.storage.db.session import db_readonly

    with db_readonly() as conn:
        return ConnectorSessionsRepository(conn).get(str(connection_id))


def _day(value: Any) -> str:
    return str(value)[:10] if value else ""


def _creator(record: dict) -> str:
    """Who made an issue or document, whichever field Linear's tool names them in."""
    return linear.name_of(record.get("creator") or record.get("createdBy") or record.get("author"))


def _id_of(value: Any) -> Optional[str]:
    """The id of a team or project Linear sent as an object; ``None`` when it sent only a name."""
    item = value.get("id") if isinstance(value, dict) else None
    return str(item) if item else None


def issue_facts(issue: dict) -> dict:
    """An issue's fields as structured facts (D16), beside their rendering in its body.

    State, assignee, priority, labels, project, team and due date go in
    ``origin`` (so a chunk split never separates text from its state, and
    they can be filtered on); its created and updated times are its origin
    dates, in full rather than cut to days as the body shows them.
    """
    return document_facts(
        upstream_id=issue.get("id"),
        author=_creator(issue),
        origin_created_at=issue.get("createdAt"),
        origin_modified_at=issue.get("updatedAt"),
        origin={
            "identifier": linear.issue_identifier(issue),
            "state": linear.name_of(issue.get("status") or issue.get("state")),
            "assignee": linear.name_of(issue.get("assignee")),
            "priority": linear.priority_of(issue.get("priority")),
            "labels": sorted(linear.names_of(issue.get("labels"))),
            "project": linear.name_of(issue.get("project")),
            "project_id": _id_of(issue.get("project")),
            "team": linear.name_of(issue.get("team")),
            "team_id": _id_of(issue.get("team")),
            "due_date": str(issue.get("dueDate") or ""),
        },
    )


def _distinct_paths(documents: list[Document]) -> None:
    """Keep different UUIDs in separate files even when their names or short IDs coincide."""
    paths: set[str] = set()
    for document in documents:
        info = document.extra_info
        path = info["file_path"]
        if path in paths:
            stem = f"{path[:-3]} ({tree_segment(info['linear_id'][:8], 'item')})"
            path = f"{stem}.md"
            number = 2
            while path in paths:
                path = f"{stem}-{number}.md"
                number += 1
            info["file_path"] = path
        paths.add(path)


def _is_document(metadata: dict) -> bool:
    """Whether indexed metadata is a project document's; one without a key is told by its path."""
    key = str(metadata.get("doc_key") or "")
    if key:
        return key.startswith("linear:doc:")
    return str(metadata.get("file_path") or metadata.get("path") or "").split("/")[1:2] == ["Documents"]


def _came_from(metadata: dict, kind: str, pick: dict) -> bool:
    """Whether an indexed record names the pick in its facts, or in its path when it was indexed without them."""
    origin = metadata.get("origin") if isinstance(metadata.get("origin"), dict) else {}
    folder = str(metadata.get("file_path") or metadata.get("path") or "").split("/")[0]
    named = {origin.get(f"{kind}_id"), origin.get(kind)}
    if kind == "team":
        named |= {folder, str(origin.get("identifier") or "").rpartition("-")[0]}
    elif _is_document(metadata):
        named.add(folder)
    names = {pick["id"], pick.get("key"), pick.get("name")}
    names |= {tree_segment(name, "") for name in names if name}
    return bool((named & names) - {None, ""})


class LinearLoader(BaseRemote):
    """Read a Linear source's issues and documents with its connection's sign-in."""

    # Set by a sync: reads the metadata of what the source has indexed. Unset for a new source.
    indexed: Optional[Callable[[], list[dict]]] = None
    listing_complete = False
    limited = False
    files_failed = 0

    def load_data(self, inputs: dict) -> list[Document]:
        """Read what ``inputs`` picks, signed in with its ``connection_id``.

        Args:
            inputs: The source's selection plus ``connection_id``, merged in
                by the worker from the source's connection.

        Raises:
            ValueError: No connection, or nothing picked.
            docsgpt.connectors.service.ConnectionUnavailable: The connection
                needs reconnecting.
        """
        inputs = inputs if isinstance(inputs, dict) else {}
        connection_id = inputs.get("connection_id")
        connection = _connection(connection_id) if connection_id else None
        if connection is None:
            raise ValueError("A Linear source needs its Linear connection")
        selection = linear.normalize_selection(inputs)
        return run_connection_session(
            connection, linear.mcp_url(), lambda session: self.collect(session, selection),
        )

    async def collect(self, session: Any, selection: dict) -> list[Document]:
        """Select across all picks before fetching any issue details or comments.

        An incomplete listing raises before the worker can apply even a
        partial diff. A complete selection, by contrast, authorizes removing
        everything it leaves out, once ``_confirm_empty`` accepts the picks
        that listed empty.
        """
        self.listing_complete = False
        self.limited = False
        self.files_failed = 0
        filters = [(("team", "teamId"), team) for team in selection["teams"]]
        filters += [(("project", "projectId"), project) for project in selection["projects"]]
        no_issues: list[dict] = []
        no_documents: list[dict] = []
        issues, self.limited = await newest(
            session, "issues", filters, int(settings.LINEAR_MAX_ISSUES), empty=no_issues,
        )
        project_docs = []
        if selection["include_documents"] and selection["projects"]:
            project_docs = await self._project_documents(session, selection["projects"], no_documents)
        await self._confirm_empty(session, selection, no_issues, no_documents)
        documents = []
        for item in issues:
            issue, key = item.record, item.key
            partial = False
            if linear.is_truncated(issue.get("description")) or issue.get("descriptionTruncated"):
                full = await self._detail(session, "issue", item)
                if linear.has_body(full, "description"):
                    issue = {**issue, **full}
                else:
                    partial = True
            comments = []
            if selection["include_comments"]:
                comments, incomplete = await self._comments(session, key)
                partial |= incomplete
            if partial:
                self.files_failed += 1
            documents.append(self._issue_document(issue, comments, selection))
        documents.extend(project_docs)
        if not documents and self.files_failed:
            raise linear.IncompleteListing(
                "Incomplete Linear sync. No project documents could be read. Retry the sync."
            )
        _distinct_paths(documents)
        self.listing_complete = True
        return documents

    async def _confirm_empty(
        self, session: Any, selection: dict, no_issues: list[dict], no_documents: list[dict],
    ) -> None:
        """Fail the sync unless the account still sees every pick that went from indexed records to none.

        An empty listing can mean that everything was archived or deleted, or
        that the account lost access. Linear's team and project lists,
        archived ones included, are what tells them apart. This proves only
        that the account can see the pick: whether Linear can list a team
        whose issues it hides from the same account is unverified.

        A record that names none of the source's picks (a renamed team, say)
        may belong to any of them, so it counts for each empty one.

        Args:
            session: The open MCP session.
            selection: What the source syncs.
            no_issues: The picks whose issue listing was empty.
            no_documents: The picked projects whose document listing was empty.

        Raises:
            linear.UnconfirmedPicks: A lookup did not list the pick, failed or was cut short.
        """
        if self.indexed is None or not (no_issues or no_documents):
            return
        picks = {kind: selection[f"{kind}s"] for kind in ("team", "project")}
        records = self.indexed()
        unconfirmed = []
        for kind, group in picks.items():
            doubtful: dict[str, dict] = {}
            for metadata in records:
                document = _is_document(metadata)
                if document and kind == "team":
                    continue
                empty = [pick for pick in group if pick in (no_documents if document else no_issues)]
                sources = picks if not document else {"project": picks["project"]}
                known = any(_came_from(metadata, name, pick) for name, items in sources.items() for pick in items)
                doubtful.update(
                    {pick["id"]: pick for pick in empty if not known or _came_from(metadata, kind, pick)}
                )
            if doubtful:
                unconfirmed += [(kind, pick) for pick in await self._not_visible(session, kind, doubtful)]
        if unconfirmed:
            raise linear.UnconfirmedPicks(unconfirmed)

    @staticmethod
    async def _not_visible(session: Any, kind: str, picks: dict[str, dict]) -> list[dict]:
        """The picks Linear's list of teams or projects does not show, read until all are found or it breaks off."""
        missing = dict(picks)
        try:
            async for page in linear.pages(
                session, f"list_{kind}s", f"{kind}s", {}, extra={"includeArchived": True},
            ):
                for record in page.records:
                    # A pick made through the API can be a key or a name, which Linear filters by too.
                    for field in ("id", "key", "name"):
                        missing.pop(linear.name_of(record.get(field)), None)
                if not missing:
                    break
        except (MCPToolError, linear.LinearSyncError) as exc:
            logger.warning("Linear sync could not look up its %ss: %s", kind, exc)
        return list(missing.values())

    @staticmethod
    async def _detail(session: Any, kind: str, item: Candidate) -> dict:
        """Read one selected record without letting a detail response change its identity."""
        tool = f"get_{kind}"
        schema = await session.input_schema(tool)
        name = linear.argument(schema, "id", f"{kind}Id") if schema is not None else None
        if not name:
            return {}
        try:
            payload = await session.call(tool, {name: item.key})
        except MCPToolError:
            logger.warning("Linear sync could not read %s %s", kind, item.key)
            return {}
        full = linear.unwrap(payload, kind, identities=item.aliases | {item.key})
        return {k: v for k, v in full.items() if k not in ("id", "identifier") and v not in (None, "")}

    async def _comments(self, session: Any, key: str) -> tuple[list[dict], bool]:
        """Keep the comments read so far if the issue's remaining comments are unavailable."""
        schema = await session.input_schema("list_comments")
        names = ("issueId", "id", "issue")
        if schema is None or linear.argument(schema, *names) is None:
            return [], True
        comments = []
        limit = int(settings.LINEAR_MAX_COMMENTS)
        try:
            async for page in linear.pages(session, "list_comments", "comments", {names: key}):
                comments.extend(page.records)
                if len(comments) >= limit:
                    self.limited |= len(comments) > limit or page.has_more
                    return comments[:limit], False
        except (MCPToolError, linear.IncompleteListing):
            logger.warning("Linear sync could not read all comments of %s", key)
            return comments, True
        return comments, False

    def _issue_document(self, issue: dict, comments: list[dict], selection: dict) -> Document:
        identifier = linear.issue_identifier(issue) or str(issue.get("id") or "")
        title = str(issue.get("title") or "").strip() or identifier
        heading = f"{identifier}: {title}" if identifier else title
        facts = [
            ("State", linear.name_of(issue.get("status") or issue.get("state"))),
            ("Assignee", linear.name_of(issue.get("assignee"))),
            ("Priority", linear.priority_of(issue.get("priority"))),
            ("Labels", ", ".join(linear.names_of(issue.get("labels")))),
            ("Project", linear.name_of(issue.get("project"))),
            ("Team", linear.name_of(issue.get("team"))),
            ("Due", _day(issue.get("dueDate"))),
            ("Created", _day(issue.get("createdAt"))),
            ("Updated", _day(issue.get("updatedAt"))),
            ("Link", str(issue.get("url") or "")),
        ]
        lines = [f"# {heading}", ""]
        lines += [f"- {label}: {value}" for label, value in facts if value]
        description = str(issue.get("description") or "").strip()
        if description:
            lines += ["", "## Description", "", description]
        written = [c for c in comments if str(c.get("body") or "").strip()]
        if written:
            lines += ["", "## Comments"]
            for comment in written:
                author = linear.name_of(comment.get("user") or comment.get("author")) or "Someone"
                when = _day(comment.get("createdAt"))
                lines += ["", f"**{author}**" + (f" · {when}" if when else ""), str(comment["body"]).strip()]
        folder = self._team_folder(issue, identifier, selection)
        return Document(
            text="\n".join(lines).strip() + "\n",
            extra_info={
                "title": heading,
                "source": str(issue.get("url") or ""),
                "file_path": f"{folder}/{tree_segment(identifier, 'issue')}.md",
                "linear_id": str(issue.get("id") or identifier),
                "updated_at": str(issue.get("updatedAt") or ""),
                **remote_identity(linear_key, "issue", issue.get("id") or identifier, url=issue.get("url")),
                **issue_facts(issue),
            },
        )

    @staticmethod
    def _team_folder(issue: dict, identifier: str, selection: dict) -> str:
        """The folder an issue is filed under: its team's key (``ENG``), else its team's name."""
        team = issue.get("team")
        key = team.get("key") if isinstance(team, dict) else None
        if not key and "-" in identifier:
            key = identifier.rsplit("-", 1)[0]
        return tree_segment(str(key or linear.name_of(team) or ""), "Issues")

    async def _project_documents(self, session: Any, projects: list[dict], empty: list[dict]) -> list[Document]:
        """Fill the document cap with the newest readable project documents, adding projects without any to ``empty``."""
        async def readable(item: Candidate) -> bool:
            """Check each distinct document once, skipping bodies Linear cannot read in full."""
            if linear.has_body(item.record, "content"):
                return True
            full = await self._detail(session, "document", item)
            if not linear.has_body(full, "content"):
                self.files_failed += 1
                return False
            item.record = {**item.record, "contentTruncated": False, **full}
            return True

        picks = [(("projectId", "project"), project) for project in projects]
        selected, limited = await newest(
            session, "documents", picks, int(settings.LINEAR_MAX_DOCUMENTS), readable=readable, empty=empty,
        )
        self.limited |= limited
        return [self._linear_document(item.record, item.pick) for item in selected]

    @staticmethod
    def _linear_document(record: dict, project: dict) -> Document:
        title = str(record.get("title") or "").strip() or "Untitled document"
        content = str(record.get("content") or "").strip()
        project_name = project.get("name") or linear.name_of(record.get("project"))
        lines = [f"# {title}", ""]
        if project_name:
            lines.append(f"- Project: {project_name}")
        if record.get("url"):
            lines.append(f"- Link: {record['url']}")
        if content:
            lines += ["", content]
        folder = tree_segment(project_name or "", "Documents")
        return Document(
            text="\n".join(lines).strip() + "\n",
            extra_info={
                "title": title,
                "source": str(record.get("url") or ""),
                "file_path": f"{folder}/Documents/{tree_segment(title, 'Document')}.md",
                "linear_id": str(record.get("id") or ""),
                "updated_at": str(record.get("updatedAt") or ""),
                **remote_identity(linear_key, "doc", record.get("id"), url=record.get("url")),
                **document_facts(
                    upstream_id=record.get("id"),
                    author=_creator(record),
                    origin_created_at=record.get("createdAt"),
                    origin_modified_at=record.get("updatedAt"),
                    origin={"project": project_name, "project_id": project.get("id") or _id_of(record.get("project"))},
                ),
            },
        )

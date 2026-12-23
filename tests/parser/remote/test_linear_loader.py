"""Linear issues and documents as Knowledge, read through Linear's MCP server (mocked)."""

from __future__ import annotations

import asyncio
import weakref
from unittest.mock import patch

import pytest

from docsgpt.connectors import linear
from docsgpt.connectors.mcp import MCPToolError
from docsgpt.connectors.service import TransientConnectionError
from docsgpt.core.settings import settings
from docsgpt.parser.remote.linear_loader import LinearLoader

# Input schemas shaped like the ones Linear's MCP server publishes.
SCHEMAS = {
    "list_issues": {"properties": {
        "team": {}, "project": {}, "limit": {"maximum": 250}, "cursor": {}, "orderBy": {}, "includeArchived": {},
    }},
    "get_issue": {"properties": {"id": {}}},
    "list_comments": {"properties": {"issueId": {}}},
    "list_documents": {"properties": {"projectId": {}, "limit": {}, "cursor": {}}},
    "get_document": {"properties": {"id": {}}},
    "list_teams": {"properties": {"limit": {}, "cursor": {}}},
    "list_projects": {"properties": {"limit": {}, "cursor": {}, "includeArchived": {}}},
}

ISSUE = {
    "id": "ENG-1310",
    "title": "Fix the loader",
    "description": "The spinner stays for 10 s.",
    "url": "https://linear.app/acme/issue/ENG-1310/fix-the-loader",
    "status": "In Progress",
    "priority": {"value": 2, "name": "High"},
    "assignee": "Sam",
    "labels": ["bug", {"id": "l2", "name": "ui"}],
    "project": "Acme",
    "team": "Engineering",
    "createdAt": "2026-09-20T10:00:00.000Z",
    "updatedAt": "2026-09-25T09:30:00.000Z",
}


class FakeLinear:
    """Linear's MCP server, answering tool calls from handlers."""

    def __init__(self, handlers, schemas=None):
        self.handlers = handlers
        self.schemas = SCHEMAS if schemas is None else schemas
        self.calls: list[tuple[str, dict]] = []

    async def input_schema(self, name):
        return self.schemas.get(name)

    async def call(self, name, arguments):
        self.calls.append((name, dict(arguments)))
        return self.handlers[name](arguments)

    def called(self, name):
        return [args for tool, args in self.calls if tool == name]


@pytest.fixture(autouse=True)
def _default_linear_caps(monkeypatch):
    """Run every test on the default caps, whatever LINEAR_MAX_* the process environment sets."""
    monkeypatch.setattr(settings, "LINEAR_MAX_ISSUES", 500)
    monkeypatch.setattr(settings, "LINEAR_MAX_DOCUMENTS", 100)
    monkeypatch.setattr(settings, "LINEAR_MAX_COMMENTS", 100)
    monkeypatch.setattr(settings, "LINEAR_MAX_PAGES", 250)


def _collect(session, **selection):
    selection = linear.normalize_selection({"teams": [], "projects": [], **selection})
    return asyncio.run(LinearLoader().collect(session, selection))


class TestIssues:
    def test_one_document_per_issue_with_what_it_says(self):
        session = FakeLinear({
            "list_issues": lambda args: {"issues": [ISSUE], "hasNextPage": False},
            "list_comments": lambda args: {"comments": [
                {"id": "c1", "body": "Reproduced on the current release.", "user": {"name": "Alex"},
                 "createdAt": "2026-09-21T11:00:00.000Z"},
                {"id": "c2", "body": "Fixed.", "author": "Sam", "createdAt": "2026-09-22T11:00:00.000Z"},
            ]},
        })
        [doc] = _collect(session, teams=[{"id": "team-1", "key": "ENG", "name": "Engineering"}])
        text = doc.text
        assert text.startswith("# ENG-1310: Fix the loader")
        for fragment in ("In Progress", "Sam", "High", "bug, ui", "Acme", "The spinner stays for 10 s.",
                         "Reproduced on the current release.", "Alex", "Fixed."):
            assert fragment in text
        assert doc.extra_info["title"] == "ENG-1310: Fix the loader"
        assert doc.extra_info["source"] == ISSUE["url"]
        assert doc.extra_info["file_path"] == "ENG/ENG-1310.md"
        # Keyed by the issue's id, linked to it.
        assert (doc.extra_info["doc_key"], doc.extra_info["url"]) == ("linear:issue:ENG-1310", ISSUE["url"])
        assert session.called("list_comments") == [{"issueId": "ENG-1310"}]

    def test_pages_through_a_teams_issues(self):
        pages = {
            None: {"issues": [{**ISSUE, "id": "ENG-2"}], "hasNextPage": True, "cursor": "p2"},
            "p2": {"issues": [{**ISSUE, "id": "ENG-1"}], "hasNextPage": False},
        }
        session = FakeLinear({"list_issues": lambda args: pages[args.get("cursor")]})
        docs = _collect(session, teams=["team-1"], include_comments=False)
        assert [d.extra_info["title"].split(":")[0] for d in docs] == ["ENG-1", "ENG-2"]
        first, second = session.called("list_issues")
        assert first == {"team": "team-1", "limit": 100, "orderBy": "updatedAt", "includeArchived": False}
        assert second == {**first, "cursor": "p2"}

    def test_a_clipped_description_is_read_in_full(self):
        clipped = {**ISSUE, "description": "The spinner (truncated, use get_issue to read the full description)"}
        session = FakeLinear({
            "list_issues": lambda args: {"issues": [clipped]},
            "get_issue": lambda args: {"issue": {**ISSUE, "description": "The whole story."}},
        })
        [doc] = _collect(session, teams=["team-1"], include_comments=False)
        assert "The whole story." in doc.text
        assert "truncated" not in doc.text
        assert session.called("get_issue") == [{"id": "ENG-1310"}]

    def test_comments_are_paged_through(self):
        schemas = {**SCHEMAS, "list_comments": {"properties": {"issueId": {}, "cursor": {}}}}
        pages = {
            None: {"comments": [{"body": "First."}], "hasNextPage": True, "cursor": "c2"},
            "c2": {"comments": [{"body": "Second."}], "hasNextPage": False},
        }
        session = FakeLinear({
            "list_issues": lambda args: [ISSUE],
            "list_comments": lambda args: pages[args.get("cursor")],
        }, schemas)
        [doc] = _collect(session, teams=["team-1"])
        assert "First." in doc.text and "Second." in doc.text

    def test_a_failed_comment_page_keeps_the_first_page_and_marks_just_one_partial_issue(self) -> None:
        """A missing description and missing comments concern the same indexed issue."""
        schemas = {**SCHEMAS, "list_comments": {"properties": {"issueId": {}, "cursor": {}}}}
        session = FakeLinear({
            "list_issues": lambda args: [{**ISSUE, "descriptionTruncated": True}],
            "get_issue": lambda args: {},
            "list_comments": lambda args: (
                {"comments": [{"body": "First."}], "nextCursor": "more"}
                if "cursor" not in args else {"comments": [], "nextCursor": "more"}
            ),
        }, schemas)
        loader = LinearLoader()
        [doc] = asyncio.run(loader.collect(session, linear.normalize_selection({"teams": ["t"]})))
        assert "First." in doc.text
        assert loader.files_failed == 1 and not loader.limited
        assert loader.listing_complete

    def test_comments_stop_at_the_configured_cap(self, monkeypatch):
        """``LINEAR_MAX_COMMENTS`` bounds each issue's comments, and no further page is read."""
        monkeypatch.setattr(settings, "LINEAR_MAX_COMMENTS", 2)
        schemas = {**SCHEMAS, "list_comments": {"properties": {"issueId": {}, "cursor": {}}}}
        pages = {
            None: {"comments": [{"body": "First."}], "hasNextPage": True, "cursor": "c2"},
            "c2": {"comments": [{"body": "Second."}, {"body": "Third."}], "hasNextPage": True, "cursor": "c3"},
        }
        session = FakeLinear({
            "list_issues": lambda args: [ISSUE],
            "list_comments": lambda args: pages[args.get("cursor")],
        }, schemas)
        [doc] = _collect(session, teams=["team-1"])
        assert "First." in doc.text and "Second." in doc.text
        assert "Third." not in doc.text
        assert len(session.called("list_comments")) == 2

    def test_comments_linear_cannot_list_are_skipped(self):
        schemas = {k: v for k, v in SCHEMAS.items() if k != "list_comments"}
        session = FakeLinear({"list_issues": lambda args: [ISSUE]}, schemas)
        [doc] = _collect(session, teams=["team-1"])
        assert "## Comments" not in doc.text

    def test_comments_are_left_out_when_not_wanted(self):
        session = FakeLinear({"list_issues": lambda args: [ISSUE]})
        [doc] = _collect(session, teams=["team-1"], include_comments=False)
        assert session.called("list_comments") == []
        assert "## Comments" not in doc.text

    def test_an_issue_in_a_picked_team_and_project_is_synced_once(self):
        session = FakeLinear({"list_issues": lambda args: {"issues": [ISSUE]}})
        docs = _collect(session, teams=["team-1"], projects=["project-1"], include_comments=False)
        assert len(docs) == 1
        assert [args.get("team") or args.get("project") for args in session.called("list_issues")] == [
            "team-1", "project-1",
        ]

    def test_overlapping_issues_do_not_count_toward_the_cap(self, monkeypatch):
        monkeypatch.setattr(settings, "LINEAR_MAX_ISSUES", 3)

        def list_issues(args):
            if "team" in args:
                assert args["team"] == "team-1"
                return {"issues": [{**ISSUE, "id": "ENG-1"}, {**ISSUE, "id": "ENG-2"}]}
            assert args["project"] == "project-1"
            cursor = args.get("cursor")
            if cursor is None:
                return {"issues": [{**ISSUE, "id": "ENG-1"}], "hasNextPage": True, "cursor": "page-2"}
            assert cursor == "page-2"
            return {"issues": [{**ISSUE, "id": "ENG-3"}]}

        session = FakeLinear({"list_issues": list_issues})
        docs = _collect(session, teams=["team-1"], projects=["project-1"], include_comments=False)

        assert [doc.extra_info["linear_id"] for doc in docs] == ["ENG-1", "ENG-2", "ENG-3"]
        assert [args.get("cursor") for args in session.called("list_issues")] == [None, None, "page-2"]

    def test_a_sorted_first_page_does_not_prove_the_rest_of_each_listing(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Even an older-looking pick can have the newest issue on its next page."""
        monkeypatch.setattr(settings, "LINEAR_MAX_ISSUES", 2)

        def issues(args: dict) -> dict:
            if args.get("cursor") == "older":
                return {"issues": [{"id": "latest", "updatedAt": "2026-04-01"}]}
            if args.get("cursor") == "more":
                return {"issues": []}
            if args.get("team"):
                return {"issues": [{"id": "old", "updatedAt": "2026-01-01"}], "cursor": "older"}
            return {"issues": [
                {"id": "new", "updatedAt": "2026-03-01"},
                {"id": "second", "updatedAt": "2026-02-01"},
                {"id": "out", "updatedAt": "2026-01-10"},
            ], "cursor": "more"}

        session = FakeLinear({"list_issues": issues})
        docs = _collect(session, teams=["team-1"], projects=["project-1"], include_comments=False)
        assert [doc.extra_info["linear_id"] for doc in docs] == ["latest", "new"]
        assert len(session.called("list_issues")) == 4

    def test_a_repeated_cursor_is_not_the_end_of_a_listing(self) -> None:
        session = FakeLinear({"list_issues": lambda args: {"issues": [ISSUE], "hasNextPage": True, "cursor": "same"}})
        with pytest.raises(linear.LinearSyncError, match="repeated cursor") as exc:
            _collect(session, teams=["team-1"], include_comments=False)
        assert exc.value.reason == "linear_incomplete"
        assert len(session.called("list_issues")) == 2

    def test_nested_records_and_graphql_page_info_are_read(self):
        record = {
            "id": "5c1e3d2a-uuid", "identifier": "DES-7", "title": "Logo",
            "state": {"id": "s", "name": "Done"}, "assignee": {"id": "u", "displayName": "kim"},
            "team": {"id": "t", "key": "DES", "name": "Design"}, "labels": {"nodes": [{"name": "brand"}]},
        }
        session = FakeLinear({"list_issues": lambda args: {
            "nodes": [record], "pageInfo": {"hasNextPage": False, "endCursor": "x"},
        }})
        [doc] = _collect(session, teams=["t"], include_comments=False)
        assert doc.text.startswith("# DES-7: Logo")
        assert "Done" in doc.text and "kim" in doc.text and "brand" in doc.text
        assert doc.extra_info["file_path"] == "DES/DES-7.md"

    def test_argument_names_follow_the_tools_schema(self):
        schemas = {**SCHEMAS, "list_issues": {"properties": {"teamId": {}, "first": {"maximum": 50}, "after": {}}}}
        pages = {None: {"issues": [ISSUE], "hasNextPage": True, "cursor": "p2"}, "p2": {"issues": []}}
        session = FakeLinear({"list_issues": lambda args: pages[args.get("after")]}, schemas)
        _collect(session, teams=["team-1"], include_comments=False)
        assert session.called("list_issues") == [
            {"teamId": "team-1", "first": 50}, {"teamId": "team-1", "first": 50, "after": "p2"},
        ]

    @pytest.mark.parametrize(("archive_schema", "supported"), [
        ({"anyOf": [{"type": "boolean"}, {"type": "null"}]}, True),
        ({"oneOf": [{"type": "null"}, {"type": "boolean"}]}, True),
        ({"allOf": [{"type": "boolean"}, {"enum": [False]}]}, True),
        ({"type": ["boolean", "null"]}, True),
        ({"anyOf": [{"type": "string"}, {"type": "null"}]}, False),
        ({"anyOf": [{"type": "boolean"}], "const": True}, False),
        ({"enum": [0, 1]}, False),
    ])
    def test_archived_filter_is_independent_of_restricted_sort_support(
        self, archive_schema: dict, supported: bool,
    ) -> None:
        """Keep excluding archived records when tools accept nullable boolean filters."""
        tools = ("list_projects", "list_issues", "list_documents")
        options = {"includeArchived": archive_schema, "orderBy": {"anyOf": [{"type": "string"}, {"type": "null"}]}}
        schemas = {**SCHEMAS, **{
            tool: {"properties": {**SCHEMAS[tool]["properties"], **options}} for tool in tools
        }}
        session = FakeLinear({tool: lambda args: [] for tool in (*tools, "list_teams")}, schemas)
        asyncio.run(linear.list_workspace(session))
        _collect(session, projects=["p"], include_documents=True)
        for tool in tools:
            [arguments] = session.called(tool)
            assert "orderBy" not in arguments
            if supported:
                assert arguments["includeArchived"] is False
            else:
                assert "includeArchived" not in arguments

    def test_a_tool_that_cannot_filter_by_team_syncs_nothing(self):
        schemas = {**SCHEMAS, "list_issues": {"properties": {"query": {}, "limit": {}}}}
        session = FakeLinear({"list_issues": lambda args: pytest.fail("must not list the whole workspace")}, schemas)
        with pytest.raises(linear.LinearSyncError, match="team"):
            _collect(session, teams=["team-1"])

    def test_a_missing_tool_is_an_error(self):
        session = FakeLinear({}, schemas={})
        with pytest.raises(linear.LinearSyncError, match="list_issues"):
            _collect(session, teams=["team-1"])


class TestListingCoverage:
    """Only a recognizable, complete listing is evidence of removal."""

    @pytest.mark.parametrize("payload", [
        None, "try later", {}, {"issues": None}, {"errors": [{"message": "denied"}], "issues": []},
        {"issues": {"nodes": [], "error": "denied"}}, {"data": {"issues": [], "errors": ["denied"]}},
        {"issues": [], "hasNextPage": None}, {"issues": [], "isError": True},
        {"issues": [ISSUE, None]}, {"issues": [], "hasNextPage": True},
        {"issues": {"nodes": [], "pageInfo": {"hasNextPage": True}}},
    ])
    def test_bad_pages_do_not_look_like_deletions(self, payload: object) -> None:
        session = FakeLinear({"list_issues": lambda args: payload})
        with pytest.raises(linear.LinearSyncError, match="Incomplete Linear"):
            _collect(session, teams=["team-1"], include_comments=False)

    @pytest.mark.parametrize("first", [
        {"issues": [], "pageInfo": {}, "hasNextPage": True, "nextCursor": "more"},
        {"data": {"issues": {"nodes": [], "pageInfo": {"hasNextPage": True}}}, "nextCursor": "more"},
        {"data": {"issues": {"nodes": [], "cursor": "more"}, "hasMore": True},
         "pageInfo": {"hasNextPage": True, "endCursor": "more"}},
    ])
    def test_continuation_can_be_split_across_listing_envelopes(self, first: dict) -> None:
        """An empty inner page must not hide the next page or trigger a deletion."""
        last = {"issues": {"nodes": [ISSUE], "pageInfo": {"hasNextPage": False, "endCursor": "last"}}}
        session = FakeLinear({"list_issues": lambda args: last if args.get("cursor") else first})
        [doc] = _collect(session, teams=["t"], include_comments=False)
        assert doc.extra_info["linear_id"] == ISSUE["id"]
        assert [args.get("cursor") for args in session.called("list_issues")] == [None, "more"]

    @pytest.mark.parametrize("payload", [
        {"issues": [], "nextCursor": 0},
        {"issues": [], "pageInfo": {"hasMore": False}, "nextCursor": False},
        {"issues": [], "pageInfo": {"endCursor": ""}},
        {"issues": [], "cursor": []},
        {"issues": [], "hasNextPage": False, "hasMore": True},
        {"issues": [], "hasNextPage": False, "nextCursor": "more"},
        {"issues": {"nodes": [], "pageInfo": {"hasNextPage": False}}, "hasMore": True},
        {"issues": {"nodes": [], "nextCursor": "a"}, "pageInfo": {"endCursor": "b"}},
        {"data": {"issues": {"nodes": [], "pageInfo": {}}, "pageInfo": None}},
        {"data": {"issues": {"nodes": [], "hasMore": False}}, "hasNextPage": "false"},
    ])
    def test_malformed_or_conflicting_pagination_cannot_complete_a_listing(self, payload: dict) -> None:
        """Even invalid falsy cursors indicate a broken response, not a confirmed empty source."""
        session = FakeLinear({"list_issues": lambda args: payload})
        loader = LinearLoader()
        with pytest.raises(linear.IncompleteListing):
            asyncio.run(loader.collect(session, linear.normalize_selection({"teams": ["t"]})))
        assert not loader.listing_complete
        assert len(session.calls) == 1

    def test_a_cursor_the_tool_cannot_take_is_incomplete(self) -> None:
        schemas = {**SCHEMAS, "list_issues": {"properties": {"team": {}}}}
        session = FakeLinear({"list_issues": lambda args: {"issues": [ISSUE], "nextCursor": "more"}}, schemas)
        with pytest.raises(linear.LinearSyncError, match="cursor") as exc:
            _collect(session, teams=["team-1"], include_comments=False)
        assert exc.value.reason == "linear_incomplete"
        assert len(session.calls) == 1

    def test_a_refused_listing_fails_before_hydrating_the_other_picks(self) -> None:
        """A provider's error text stays out of the failed event."""
        def issues(args: dict) -> list[dict]:
            if args["team"] == "b":
                raise MCPToolError("Private workspace detail")
            return [{**ISSUE, "descriptionTruncated": True}]

        session = FakeLinear({"list_issues": issues})
        with pytest.raises(linear.IncompleteListing, match="list_issues") as exc:
            _collect(session, teams=["a", "b"])
        assert "Private workspace detail" not in str(exc.value)
        assert not session.called("get_issue") and not session.called("list_comments")

    @pytest.mark.parametrize("field", ["id", "identifier"])
    def test_an_invalid_identity_is_not_evidence_of_removal(self, field: str) -> None:
        """Objects in place of IDs cannot supply stable document keys."""
        session = FakeLinear({"list_issues": lambda args: [{field: {"id": "broken"}}]})
        with pytest.raises(linear.IncompleteListing):
            _collect(session, teams=["a"], include_comments=False)

    def test_nested_page_info_belongs_to_its_listing(self) -> None:
        session = FakeLinear({"list_issues": lambda args: {"issues": {
            "nodes": [ISSUE] if args.get("cursor") else [],
            "pageInfo": {"hasNextPage": not args.get("cursor"), "endCursor": "next"},
        }}})
        [doc] = _collect(session, teams=["team-1"], include_comments=False)
        assert doc.extra_info["linear_id"] == ISSUE["id"]
        assert len(session.calls) == 2

    def test_a_document_listing_cut_short_fails_the_whole_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "LINEAR_MAX_PAGES", 2)
        session = FakeLinear({
            "list_issues": lambda args: [ISSUE],
            "list_documents": lambda args: {"documents": [], "nextCursor": args.get("cursor", "") + "x"},
        })
        with pytest.raises(linear.LinearSyncError, match="2 pages"):
            _collect(session, projects=["p"], include_comments=False, include_documents=True)
        assert len(session.called("list_documents")) == 2

    @pytest.mark.parametrize("pages", [60, 250, 251])
    def test_a_large_team_syncs_up_to_the_default_page_limit(
        self, pages: int, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The newest issue is on the last page, so stopping early would drop it: read them all or fail."""
        monkeypatch.setattr(settings, "LINEAR_MAX_ISSUES", 2)

        def page(args: dict) -> dict:
            number = int(args.get("cursor", 1))
            return {
                "issues": [{"id": f"ENG-{number}", "updatedAt": number}],
                "nextCursor": str(number + 1) if number < pages else None,
            }

        session = FakeLinear({"list_issues": page})
        loader = LinearLoader()
        selection = linear.normalize_selection({"teams": ["t"], "include_comments": False})
        if pages > 250:
            with pytest.raises(linear.IncompleteListing, match="250 pages.*LINEAR_MAX_PAGES") as exc:
                asyncio.run(loader.collect(session, selection))
            assert exc.value.reason == "linear_page_limit"
            assert not loader.listing_complete
        else:
            docs = asyncio.run(loader.collect(session, selection))
            assert [doc.extra_info["linear_id"] for doc in docs] == [f"ENG-{pages}", f"ENG-{pages - 1}"]
            assert loader.listing_complete and loader.limited
        assert len(session.called("list_issues")) == min(pages, 250)

    def test_a_confirmed_empty_listing_can_remove_the_last_record(self) -> None:
        loader = LinearLoader()
        session = FakeLinear({"list_issues": lambda args: [], "list_documents": lambda args: {"documents": []}})
        selection = linear.normalize_selection({"projects": ["p"], "include_documents": True})
        assert asyncio.run(loader.collect(session, selection)) == []
        assert loader.listing_complete is True


class TestEmptyPicks:
    """A pick that lists empty may only cost its indexed records once the account is seen to reach it."""

    TEAMS = [{"id": "uuid-a", "key": "ENG", "name": "Engineering"}, {"id": "uuid-b", "key": "OPS", "name": "Ops/Infra"}]
    PROJECTS = [{"id": "uuid-p", "name": "Acme"}, {"id": "uuid-q", "name": "Beta"}]

    def _run(self, session: FakeLinear, indexed: list[dict], **selection: object) -> LinearLoader:
        loader = LinearLoader()
        loader.indexed = lambda: indexed
        selection = linear.normalize_selection({"include_comments": False, **selection})
        asyncio.run(loader.collect(session, selection))
        return loader

    @staticmethod
    def _session(**handlers: object) -> FakeLinear:
        return FakeLinear({
            "list_issues": lambda args: [ISSUE] if args.get("team") == "uuid-a" else [],
            "list_documents": lambda args: [], "list_teams": lambda args: [], "list_projects": lambda args: [],
            **handlers,
        })

    @pytest.mark.parametrize("record", [
        {"origin": {"team_id": "uuid-b"}},
        {"origin": {"team": "Ops/Infra"}},
        {"origin": {"identifier": "OPS-4"}},
        {"path": "OPS/OPS-4.md"},
        {"file_path": "Ops Infra/4.md", "linear_id": "4"},
        # Nothing ties it to either team (a rename, say), so it may be the empty one's.
        {"doc_key": "linear:issue:u", "origin": {"team": "Renamed"}},
    ])
    def test_a_record_of_the_empty_team_needs_a_lookup(self, record: dict) -> None:
        with pytest.raises(linear.UnconfirmedPicks, match="team Ops/Infra") as exc:
            self._run(self._session(), [record], teams=self.TEAMS)
        assert exc.value.picks == ["Ops/Infra"]
        assert exc.value.reason == "linear_unconfirmed"

    @pytest.mark.parametrize("record", [
        {"doc_key": "linear:issue:u", "origin": {"team_id": "uuid-a", "team": "Engineering"}},
        {"path": "ENG/ENG-1.md"},
        # A document can't have come from a team.
        {"doc_key": "linear:doc:d", "path": "Acme/Documents/Plan.md"},
        {"path": "Acme/Documents/Plan.md"},
    ])
    def test_another_picks_record_needs_none(self, record: dict) -> None:
        session = self._session()
        assert self._run(session, [record], teams=self.TEAMS).listing_complete
        assert session.called("list_teams") == []

    def test_an_empty_project_is_looked_up_by_its_documents_too(self) -> None:
        """Issues that list fine do not vouch for a document listing that went empty."""
        session = self._session(list_issues=lambda args: [ISSUE])
        records = [{"doc_key": "linear:doc:d", "origin": {"project_id": "uuid-q"}}]
        with pytest.raises(linear.UnconfirmedPicks, match="project Beta"):
            self._run(session, records, projects=self.PROJECTS, include_documents=True)
        assert session.called("list_teams") == []
        assert len(session.called("list_projects")) == 1

    def test_an_archived_project_is_still_accessible(self) -> None:
        archived = {"projects": [{"id": "uuid-p", "archivedAt": "2026-10-01"}]}
        session = self._session(list_projects=lambda args: archived if args.get("includeArchived") else [])
        records = [{"path": "ENG/ENG-1.md", "origin": {"project": "Acme"}}]
        assert self._run(session, records, projects=self.PROJECTS[:1]).listing_complete

    def test_a_pick_found_before_the_lookup_breaks_is_confirmed(self) -> None:
        """Pages already read are evidence for the picks on them, and for no other."""
        def teams(args: dict) -> dict:
            if args.get("cursor"):
                raise MCPToolError("list_teams: refused")
            return {"teams": [{"id": "uuid-a"}], "nextCursor": "more"}

        session = self._session(list_issues=lambda args: [], list_teams=teams)
        records = [{"path": "ENG/ENG-1.md"}, {"path": "OPS/OPS-1.md"}]
        with pytest.raises(linear.UnconfirmedPicks) as exc:
            self._run(session, records, teams=self.TEAMS)
        assert exc.value.picks == ["Ops/Infra"]

    def test_a_lookup_cut_by_the_page_limit_still_names_the_picks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "LINEAR_MAX_PAGES", 1)
        session = self._session(list_teams=lambda args: {"teams": [{"id": "uuid-a"}], "nextCursor": "more"})
        with pytest.raises(linear.UnconfirmedPicks) as exc:
            self._run(session, [{"path": "OPS/OPS-1.md"}], teams=self.TEAMS)
        assert (exc.value.reason, exc.value.picks) == ("linear_unconfirmed", ["Ops/Infra"])

    def test_a_team_picked_by_its_key_is_recognised(self) -> None:
        """The API takes bare values, and Linear filters by a key or a name as well as an ID."""
        session = self._session(list_teams=lambda args: [{"id": "uuid-b", "key": "OPS", "name": "Ops/Infra"}])
        assert self._run(session, [{"path": "OPS/OPS-1.md"}], teams=["OPS"]).listing_complete

    def test_an_outage_during_the_lookup_is_reported_as_one(self) -> None:
        def down(args: dict) -> dict:
            raise TransientConnectionError("list_teams: rate limit")

        with pytest.raises(TransientConnectionError):
            self._run(self._session(list_teams=down), [{"path": "OPS/OPS-1.md"}], teams=self.TEAMS)


class TestDocuments:
    def test_documents_of_the_picked_projects(self):
        session = FakeLinear({
            "list_issues": lambda args: {"issues": []},
            "list_documents": lambda args: {"documents": [
                {"id": "d1", "title": "Launch plan", "url": "https://linear.app/acme/document/launch-plan-d1"},
            ]},
            "get_document": lambda args: {"id": "d1", "title": "Launch plan", "content": "We ship on Monday.",
                                          "url": "https://linear.app/acme/document/launch-plan-d1"},
        })
        [doc] = _collect(session, projects=[{"id": "project-1", "name": "Acme"}], include_documents=True)
        assert doc.text.startswith("# Launch plan")
        assert "We ship on Monday." in doc.text
        assert doc.extra_info["source"] == "https://linear.app/acme/document/launch-plan-d1"
        assert doc.extra_info["file_path"] == "Acme/Documents/Launch plan.md"
        assert (doc.extra_info["doc_key"], doc.extra_info["url"]) == (
            "linear:doc:d1", "https://linear.app/acme/document/launch-plan-d1",
        )
        assert session.called("list_documents") == [{"projectId": "project-1", "limit": 100}]

    def test_a_listed_document_with_its_content_is_not_read_again(self):
        session = FakeLinear({
            "list_issues": lambda args: [],
            "list_documents": lambda args: [{"id": "d1", "title": "Notes", "content": "All here."}],
        })
        [doc] = _collect(session, projects=["project-1"], include_documents=True)
        assert "All here." in doc.text
        assert session.called("get_document") == []

    def test_documents_with_one_title_stay_two_files(self):
        session = FakeLinear({
            "list_issues": lambda args: [],
            "list_documents": lambda args: [
                {"id": "d1aaaaaaaa", "title": "Notes", "content": "One."},
                {"id": "d2bbbbbbbb", "title": "Notes", "content": "Two."},
            ],
        })
        docs = _collect(session, projects=[{"id": "p1", "name": "Acme"}], include_documents=True)
        assert [d.extra_info["file_path"] for d in docs] == [
            "Acme/Documents/Notes.md", "Acme/Documents/Notes (d2bbbbbb).md",
        ]
        assert [d.extra_info["doc_key"] for d in docs] == ["linear:doc:d1aaaaaaaa", "linear:doc:d2bbbbbbbb"]
        # A document without a link has no ``url``.
        assert "url" not in docs[0].extra_info

    def test_documents_are_left_out_when_not_wanted(self):
        session = FakeLinear({"list_issues": lambda args: []})
        assert _collect(session, projects=["project-1"]) == []
        assert session.called("list_documents") == []


class TestSelection:
    def test_ids_or_records_are_kept_once(self):
        selection = linear.normalize_selection({
            "teams": ["t1", {"id": "t1", "key": "ENG", "name": "Engineering"}, {"id": "t2"}, "", None],
            "projects": [{"id": "p1", "name": "Acme"}],
            "include_comments": "false",
            "include_documents": True,
            "unrelated": "dropped",
        })
        assert selection == {
            "teams": [{"id": "t1", "key": "ENG", "name": "Engineering"}, {"id": "t2", "key": "", "name": ""}],
            "projects": [{"id": "p1", "name": "Acme"}],
            "include_comments": False,
            "include_documents": True,
        }

    def test_comments_are_on_by_default(self):
        assert linear.normalize_selection({"teams": ["t1"]})["include_comments"] is True

    def test_something_must_be_picked(self):
        with pytest.raises(ValueError):
            linear.normalize_selection({"teams": [], "projects": []})

    def test_a_json_string_is_read(self):
        assert linear.normalize_selection('{"teams": ["t1"]}')["teams"] == [{"id": "t1", "key": "", "name": ""}]

    def test_default_name_lists_what_was_picked(self):
        selection = linear.normalize_selection({
            "teams": [{"id": "t1", "name": "Engineering"}], "projects": [{"id": "p1", "name": "Acme"}],
        })
        assert linear.selection_name(selection) == "Linear · Engineering, Acme"
        assert linear.selection_name(linear.normalize_selection({"teams": ["t1"]})) == "Linear"


class TestLoadData:
    def test_reads_with_the_sources_connection(self):
        connection = {"id": "c1", "user_id": "alice", "server_url": "https://mcp.linear.app"}
        loader = LinearLoader()
        with patch("docsgpt.parser.remote.linear_loader._connection", return_value=connection) as load, \
                patch("docsgpt.parser.remote.linear_loader.run_connection_session",
                      return_value=["doc"]) as run:
            result = loader.load_data({"teams": ["t1"], "connection_id": "c1"})
        assert result == ["doc"]
        load.assert_called_once_with("c1")
        assert run.call_args.args[:2] == (connection, "https://mcp.linear.app/mcp")

    def test_needs_a_connection(self):
        with pytest.raises(ValueError):
            LinearLoader().load_data({"teams": ["t1"]})


class TestOneBadItemDoesNotStopTheSync:
    """An issue deleted since it was listed, or comments the token cannot
    read, lose that detail; the rest of the sync still lands."""

    @staticmethod
    def _refuse(args):
        raise MCPToolError("Entity not found")

    def test_a_service_outage_is_not_an_unreadable_document(self) -> None:
        """Leave a retryable service failure for the task's existing retry policy."""
        def unavailable(args: dict) -> None:
            raise TransientConnectionError("Try later")

        session = FakeLinear({
            "list_issues": lambda args: [ISSUE],
            "list_documents": lambda args: [{"id": "doc"}],
            "get_document": unavailable,
        })
        with pytest.raises(TransientConnectionError):
            _collect(session, projects=["p"], include_documents=True)

    def test_no_readable_document_does_not_authorize_an_empty_index(self) -> None:
        """There were records to read even though no detail call worked."""
        session = FakeLinear({
            "list_issues": lambda args: [],
            "list_documents": lambda args: [{"id": "doc"}],
            "get_document": self._refuse,
        })
        with pytest.raises(linear.IncompleteListing):
            _collect(session, projects=["p"], include_documents=True)

    def test_an_issue_that_cannot_be_read_in_full_keeps_what_was_listed(self):
        clipped = {**ISSUE, "description": "The spinner (truncated, use get_issue to read the full description)"}
        session = FakeLinear({
            "list_issues": lambda args: {"issues": [clipped, {**ISSUE, "id": "ENG-2", "title": "Other"}]},
            "get_issue": self._refuse,
        })
        docs = _collect(session, teams=["team-1"], include_comments=False)
        assert [d.text.splitlines()[0] for d in docs] == ["# ENG-1310: Fix the loader", "# ENG-2: Other"]

    def test_comments_that_cannot_be_read_are_left_out(self):
        session = FakeLinear({"list_issues": lambda args: [ISSUE], "list_comments": self._refuse})
        [doc] = _collect(session, teams=["team-1"])
        assert "## Comments" not in doc.text

    def test_a_document_that_cannot_be_read_is_skipped(self):
        session = FakeLinear({
            "list_issues": lambda args: {"issues": []},
            "list_documents": lambda args: {"documents": [
                {"id": "d1", "title": "Gone"},
                {"id": "d2", "title": "Plan", "content": "We ship on Monday."},
            ]},
            "get_document": self._refuse,
        })
        docs = _collect(
            session,
            projects=[{"id": "project-1", "name": "Acme"}],
            include_documents=True,
        )
        assert [d.text.splitlines()[0] for d in docs] == ["# Plan"]

    def test_a_skipped_document_is_backfilled_from_a_later_page_and_project(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(settings, "LINEAR_MAX_DOCUMENTS", 2)

        def documents(args: dict) -> dict | list[dict]:
            if args["projectId"] == "p1":
                return [
                    {"id": "gone", "updatedAt": "2026-05-01"},
                    {"id": "plan", "updatedAt": "2026-04-01", "content": "We ship on Monday."},
                ]
            if not args.get("cursor"):
                return {"documents": [{"id": "extra", "updatedAt": "2026-02-01"}], "nextCursor": "more"}
            return [{"id": "next", "updatedAt": "2026-03-01", "content": "Follow up on Friday."}]

        session = FakeLinear({
            "list_issues": lambda args: [], "list_documents": documents, "get_document": self._refuse,
        })
        docs = _collect(session, projects=["p1", "p2"], include_documents=True)
        assert [d.extra_info["linear_id"] for d in docs] == ["plan", "next"]
        assert session.called("get_document") == [{"id": "gone"}]

    @pytest.mark.parametrize("missing", [None, {}, {"document": {}}, {"content": "   "}, {"content": "(truncated)"}])
    def test_missing_or_still_clipped_document_body_does_not_use_a_slot(
        self, monkeypatch: pytest.MonkeyPatch, missing: dict | None,
    ) -> None:
        monkeypatch.setattr(settings, "LINEAR_MAX_DOCUMENTS", 1)
        session = FakeLinear({
            "list_issues": lambda args: [],
            "list_documents": lambda args: [
                {"id": "first", "content": "Part (truncated)", "updatedAt": "2026-05-01"},
                {"id": "next", "content": "Readable.", "updatedAt": "2026-04-01"},
            ],
            "get_document": lambda args: missing,
        })
        [doc] = _collect(session, projects=["p"], include_documents=True)
        assert doc.extra_info["linear_id"] == "next"

    def test_a_missing_get_document_tool_uses_the_next_complete_body(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "LINEAR_MAX_DOCUMENTS", 1)
        session = FakeLinear({
            "list_issues": lambda args: [],
            "list_documents": lambda args: [{"id": "d1"}, {"id": "d2", "content": "Complete."}],
        }, {k: v for k, v in SCHEMAS.items() if k != "get_document"})
        [doc] = _collect(session, projects=["p"], include_documents=True)
        assert doc.extra_info["linear_id"] == "d2"


class TestNewestAcrossPicks:
    """Rank all picks independently per kind, then read the selected records."""

    @pytest.mark.parametrize("kind", ["issues", "documents"])
    @pytest.mark.parametrize("budget", [1, 2])
    def test_advertised_order_by_does_not_guarantee_descending_pages(
        self, kind: str, budget: int, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A provider can accept updatedAt while returning a later winner out of order."""
        monkeypatch.setattr(settings, "LINEAR_MAX_PAGES", budget)
        monkeypatch.setattr(settings, "LINEAR_MAX_ISSUES", 1)
        monkeypatch.setattr(settings, "LINEAR_MAX_DOCUMENTS", 1)
        tool = f"list_{kind}"
        properties = {**SCHEMAS[tool]["properties"], "orderBy": {"enum": ["createdAt", "updatedAt"]}}
        pages = {
            None: {kind: [{"id": "A", "updatedAt": 2}, {"id": "B", "updatedAt": 1}], "nextCursor": "more"},
            "more": [{"id": "Z", "updatedAt": 3, "content": "Winner"}],
        }
        session = FakeLinear({
            "list_issues": lambda args: [],
            tool: lambda args: pages[args.get("cursor")],
            "get_document": lambda args: {"content": "Older"},
        }, {**SCHEMAS, tool: {"properties": properties}})
        loader = LinearLoader()
        selection = linear.normalize_selection({
            "projects": ["p"], "include_documents": kind == "documents", "include_comments": False,
        })
        if budget == 1:
            with pytest.raises(linear.IncompleteListing, match="pages"):
                asyncio.run(loader.collect(session, selection))
            assert not loader.listing_complete
        else:
            [doc] = asyncio.run(loader.collect(session, selection))
            assert doc.extra_info["linear_id"] == "Z"
        assert len(session.called(tool)) == budget
        assert all(args["orderBy"] == "updatedAt" for args in session.called(tool))
        assert not session.called("get_document")

    @pytest.mark.parametrize("reverse", [False, True])
    def test_reversing_picks_keeps_both_winners_and_only_hydrates_those(
        self, reverse: bool, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(settings, "LINEAR_MAX_ISSUES", 1)
        monkeypatch.setattr(settings, "LINEAR_MAX_DOCUMENTS", 1)
        teams, projects = ["t1", "t2"], ["p1", "p2"]
        if reverse:
            teams.reverse()
            projects.reverse()

        def issues(args: dict) -> list[dict]:
            key = args.get("team") or args["project"]
            return [{"id": key, "descriptionTruncated": True,
                     "updatedAt": "2026-10-01T00:00:00Z" if key == "t2" else "2026-10-01T01:30:00+02:00"}]

        session = FakeLinear({
            "list_issues": issues,
            "list_documents": lambda args: [
                {"id": args["projectId"], "updatedAt": "2026-02-01" if args["projectId"] == "p2" else "2026-01-01"}
            ],
            "get_issue": lambda args: {"description": "Selected"},
            "list_comments": lambda args: [{"body": "Discussion"}],
            "get_document": lambda args: {"content": "Selected document"},
        })
        docs = _collect(session, teams=teams, projects=projects, include_documents=True)
        assert [d.extra_info["doc_key"] for d in docs] == ["linear:issue:t2", "linear:doc:p2"]
        assert session.called("get_issue") == [{"id": "t2"}]
        assert session.called("list_comments") == [{"issueId": "t2"}]
        assert session.called("get_document") == [{"id": "p2"}]
        assert [tool for tool, _ in session.calls[:4]] == ["list_issues"] * 4

    @pytest.mark.parametrize("reverse", [False, True])
    def test_uuid_wins_over_identifier_and_overlap_does_not_spend_a_slot(
        self, reverse: bool, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(settings, "LINEAR_MAX_ISSUES", 3)
        monkeypatch.setattr(settings, "LINEAR_MAX_DOCUMENTS", 2)
        picks = ["a", "b"] if not reverse else ["b", "a"]
        issues = {
            "a": [{"id": "uuid", "identifier": "PREV-1", "updatedAt": "2026-01-01"},
                  {"identifier": "ONLY-3"}, {"id": "FALLBACK-2"}],
            "b": [{"id": "uuid", "identifier": "NOW-1", "updatedAt": "2026-02-01"},
                  {"id": "uuid-2", "identifier": "FALLBACK-2"}],
        }
        session = FakeLinear({
            "list_issues": lambda args: issues[args["project"]],
            "list_documents": lambda args: [
                {"id": "uuid", "content": "shared", "updatedAt": "2026-05-01"},
                {"identifier": "doc-" + args["projectId"], "content": "next"},
            ],
        })
        docs = _collect(session, projects=picks, include_documents=True, include_comments=False)
        assert [d.extra_info["doc_key"] for d in docs] == [
            "linear:issue:uuid", "linear:issue:ONLY-3", "linear:issue:uuid-2", "linear:doc:uuid", "linear:doc:doc-a",
        ]
        assert "NOW-1" in docs[0].text

    def test_a_newer_human_id_copy_keeps_the_uuid_and_the_issue_name(self) -> None:
        """Some listings return the issue identifier as id, with no separate identifier field."""
        session = FakeLinear({
            "list_issues": lambda args: (
                [{"id": "uuid", "identifier": "ENG-1", "updatedAt": "2026-01-01"}] if args["team"] == "a"
                else [{"id": "ENG-1", "title": "Latest", "updatedAt": "2026-02-01"}]
            ),
            "list_comments": lambda args: [],
        })
        [doc] = _collect(session, teams=["a", "b", "c"])
        assert doc.extra_info["doc_key"] == "linear:issue:uuid"
        assert doc.extra_info["file_path"] == "ENG/ENG-1.md"
        assert "# ENG-1: Latest" in doc.text
        assert session.called("list_comments") == [{"issueId": "uuid"}]

    def test_a_detail_returning_the_identifier_keeps_the_uuid_in_the_index(self) -> None:
        """A detail read for a preview cannot demote a known UUID to a display ID."""
        session = FakeLinear({
            "list_issues": lambda args: [{"id": "uuid", "identifier": "ENG-1", "descriptionTruncated": True}],
            "get_issue": lambda args: {"id": "ENG-1", "description": "Complete."},
            "list_documents": lambda args: [{"id": "doc-uuid", "identifier": "PLAN"}],
            "get_document": lambda args: {"id": "PLAN", "content": "Complete."},
        })
        docs = _collect(session, projects=["p"], include_documents=True, include_comments=False)
        assert [doc.extra_info["doc_key"] for doc in docs] == ["linear:issue:uuid", "linear:doc:doc-uuid"]
        assert all("Complete." in doc.text for doc in docs)

    @pytest.mark.parametrize(("fields", "envelope"), [
        ({"id": "other"}, {}),
        ({"id": "other", "identifier": "ENG-1"}, {}),
        ({"id": "U", "identifier": "ENG-2"}, {}),
        ({"id": "U", "uuid": "other"}, {}),
        ({"id": {"id": "U"}}, {}),
        ({"id": "U", "errors": ["denied"]}, {}),
        ({"id": "U", "error": "denied"}, {}),
        ({"id": "U"}, {"errors": [{"message": "denied"}]}),
        ({"id": "U"}, {"isError": True}),
        ({"id": "U"}, {"id": "other"}),
    ])
    def test_unrelated_or_failed_details_cannot_overwrite_selected_records(
        self, fields: dict, envelope: dict, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Keep the issue preview, backfill the document, and report both failed reads."""
        monkeypatch.setattr(settings, "LINEAR_MAX_DOCUMENTS", 1)
        listed = {"id": "U", "identifier": "ENG-1", "updatedAt": 2, "title": "Listed"}
        detail = {**fields, "description": "Unrelated", "content": "Unrelated", "title": "Unrelated"}
        session = FakeLinear({
            "list_issues": lambda args: [{**listed, "description": "Preview (truncated)"}],
            "get_issue": lambda args: {**envelope, "issue": detail},
            "list_documents": lambda args: [listed, {"id": "V", "content": "Backfill", "updatedAt": 1}],
            "get_document": lambda args: {**envelope, "document": detail},
        })
        loader = LinearLoader()
        selection = linear.normalize_selection({
            "projects": ["p"], "include_documents": True, "include_comments": False,
        })
        issue, document = asyncio.run(loader.collect(session, selection))
        assert issue.extra_info["doc_key"] == "linear:issue:U"
        assert "Listed" in issue.text and "Preview" in issue.text and "Unrelated" not in issue.text
        assert document.extra_info["doc_key"] == "linear:doc:V" and "Backfill" in document.text
        assert loader.files_failed == 2 and loader.listing_complete and not loader.limited

    def test_known_aliases_from_other_previews_are_valid_detail_ids(self) -> None:
        """A different pick can establish an older display ID for the selected UUID."""
        session = FakeLinear({
            "list_issues": lambda args: [
                {"id": "U", "identifier": "NOW-1", "descriptionTruncated": True, "updatedAt": 2},
                {"id": "U", "identifier": "OLD-1", "updatedAt": 1},
            ],
            "get_issue": lambda args: {"errors": [], "data": {"issue": {"id": "OLD-1", "description": "Full"}}},
            "list_documents": lambda args: [
                {"id": "D", "updatedAt": 2}, {"id": "D", "identifier": "PLAN", "updatedAt": 1},
            ],
            "get_document": lambda args: {"id": "PLAN", "content": "Full"},
        })
        loader = LinearLoader()
        selection = linear.normalize_selection({
            "projects": ["p"], "include_documents": True, "include_comments": False,
        })
        issue, document = asyncio.run(loader.collect(session, selection))
        assert issue.extra_info["doc_key"] == "linear:issue:U" and "NOW-1" in issue.text
        assert document.extra_info["doc_key"] == "linear:doc:D"
        assert "Full" in issue.text and "Full" in document.text and not loader.files_failed

    def test_an_error_bearing_document_is_not_evidence_of_an_empty_source(self) -> None:
        """The only listed document was unreadable, so a rebuild cannot discard the prior index."""
        session = FakeLinear({
            "list_issues": lambda args: [],
            "list_documents": lambda args: [{"id": "U"}],
            "get_document": lambda args: {"id": "U", "content": "Unusable", "error": "failed"},
        })
        with pytest.raises(linear.IncompleteListing):
            _collect(session, projects=["p"], include_documents=True)

    def test_a_later_page_can_use_the_identifier_of_an_older_trimmed_copy(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Keep enough identity information to recognize a later winner without keeping old previews."""
        monkeypatch.setattr(linear, "PAGE_SIZE", 1)
        monkeypatch.setattr(settings, "LINEAR_MAX_ISSUES", 1)
        records = [
            {"id": "uuid", "identifier": "ENG-1", "updatedAt": 1},
            {"id": "other", "updatedAt": 2},
            {"id": "newer", "updatedAt": 3},
            {"id": "ENG-1", "updatedAt": 4},
        ]

        def page(args: dict) -> dict:
            index = int(args.get("cursor", 0))
            return {"issues": [records[index]], "nextCursor": str(index + 1) if index < 3 else None}

        session = FakeLinear({"list_issues": page})
        [doc] = _collect(session, teams=["t"], include_comments=False)
        assert doc.extra_info["doc_key"] == "linear:issue:uuid"
        assert doc.extra_info["updated_at"] == "4"

    @pytest.mark.parametrize("kind", ["issues", "documents"])
    @pytest.mark.parametrize("field", ["id", "identifier"])
    def test_a_late_alias_collapse_preserves_the_next_distinct_winner(
        self, kind: str, field: str, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A display ID and its UUID cannot consume both slots while a later page reveals the pair."""
        monkeypatch.setattr(linear, "PAGE_SIZE", 1)
        monkeypatch.setattr(settings, "LINEAR_MAX_ISSUES", 2)
        monkeypatch.setattr(settings, "LINEAR_MAX_DOCUMENTS", 2)
        records = [
            {field: "ENG-1", "updatedAt": 10, "title": "Newest"},
            {"id": "U", "updatedAt": 9},
            {"id": "V", "updatedAt": 8},
            {"id": "W", "updatedAt": 7},
            {"id": "U", "identifier": "ENG-1", "updatedAt": 6},
        ]

        def page(args: dict) -> dict:
            index = int(args.get("cursor", 0))
            return {kind: [{**records[index], "content": "Body"}],
                    "nextCursor": str(index + 1) if index + 1 < len(records) else None}

        tool = f"list_{kind}"
        schemas = {**SCHEMAS, tool: {"properties": {"project": {}, "cursor": {}}}}
        session = FakeLinear({"list_issues": lambda args: [], tool: page}, schemas)
        docs = _collect(session, projects=["p"], include_documents=kind == "documents", include_comments=False)
        assert [doc.extra_info["linear_id"] for doc in docs] == ["U", "V"]
        assert "Newest" in docs[0].text
        assert len(session.called(tool)) == len(records)

    @pytest.mark.parametrize(("identifier", "uuid", "expected"), [("ENG-1", "Z", "M"), ("ZZ-1", "A", "A")])
    def test_a_late_uuid_can_reverse_a_tie_in_either_direction(
        self, identifier: str, uuid: str, expected: str, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Rank the newest revision by the final ID even if its alias lost the earlier tie."""
        monkeypatch.setattr(linear, "PAGE_SIZE", 1)
        monkeypatch.setattr(settings, "LINEAR_MAX_ISSUES", 1)
        records = [
            {"id": identifier, "updatedAt": 10}, {"id": "M", "updatedAt": 10},
            {"id": "other", "updatedAt": 5}, {"id": uuid, "identifier": identifier, "updatedAt": 4},
        ]

        def page(args: dict) -> dict:
            index = int(args.get("cursor", 0))
            return {"issues": [records[index]], "nextCursor": str(index + 1) if index < 3 else None}

        session = FakeLinear({"list_issues": page, "list_comments": lambda args: []})
        [doc] = _collect(session, teams=["t"])
        assert doc.extra_info["linear_id"] == expected
        assert doc.extra_info["updated_at"] == "10"
        assert session.called("list_comments") == [{"issueId": expected}]

    @pytest.mark.parametrize("recovery", ["available", "changed", "over-budget"])
    def test_many_old_identifiers_cannot_hide_an_evicted_winner(
        self, recovery: str, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Restore the selected revision only if its page can still prove that identity and date."""
        monkeypatch.setattr(linear, "PAGE_SIZE", 1)
        monkeypatch.setattr(settings, "LINEAR_MAX_ISSUES", 2)
        aliases = [f"ENG-{n}" for n in range(8)]
        rows = [
            *({"id": name, "updatedAt": 20 - n} for n, name in enumerate(aliases)),
            {"id": "V", "updatedAt": 10},
            {"id": "W", "updatedAt": 9},
            *({"id": "U", "identifier": name, "updatedAt": 1} for name in aliases),
        ]
        monkeypatch.setattr(settings, "LINEAR_MAX_PAGES", len(rows) + int(recovery != "over-budget"))
        bodies = []

        class Body(str):
            """Make the lifetime of each listing body observable without keeping it alive."""

        def page(args: dict) -> dict:
            assert sum(reference() is not None for reference in bodies) <= 6
            index = int(args.get("cursor", 0))
            row = rows[index]
            if len(bodies) >= len(rows):
                assert row["id"] == "V"
                if recovery == "changed":
                    row = {**row, "updatedAt": 11}
            body = Body(f"Description on page {index}")
            bodies.append(weakref.ref(body))
            return {"issues": [{**row, "description": body}],
                    "nextCursor": str(index + 1) if index + 1 < len(rows) else None}

        session = FakeLinear({"list_issues": page})
        loader = LinearLoader()
        selection = linear.normalize_selection({"teams": ["t"], "include_comments": False})
        if recovery == "available":
            docs = asyncio.run(loader.collect(session, selection))
            assert [doc.extra_info["linear_id"] for doc in docs] == ["U", "V"]
            assert "Description on page 8" in docs[1].text
            assert loader.limited
        else:
            with pytest.raises(linear.IncompleteListing) as exc:
                asyncio.run(loader.collect(session, selection))
            assert exc.value.reason == ("linear_page_limit" if recovery == "over-budget" else "linear_incomplete")
            assert not loader.listing_complete
        assert len(session.calls) == settings.LINEAR_MAX_PAGES

    def test_an_ambiguous_identifier_cannot_merge_two_uuids(self) -> None:
        """A fallback with two known owners cannot safely be assigned to either one."""
        session = FakeLinear({"list_issues": lambda args: [
            {"id": "a", "identifier": "ENG-1"}, {"id": "b", "identifier": "ENG-1"}, {"id": "ENG-1"},
        ]})
        with pytest.raises(linear.IncompleteListing, match="ambiguous"):
            _collect(session, teams=["t"], include_comments=False)

    def test_two_promoted_aliases_share_one_recovery_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Do not exhaust the budget fetching two newly selected issues from the same page."""
        monkeypatch.setattr(linear, "PAGE_SIZE", 2)
        monkeypatch.setattr(settings, "LINEAR_MAX_PAGES", 6)
        monkeypatch.setattr(settings, "LINEAR_MAX_ISSUES", 2)
        pages = [
            [{"id": key, "title": key, "updatedAt": 2} for key in keys]
            for keys in (["M", "N"], ["O", "P"], ["ZZ-1", "ZZ-2"], ["Q"])
        ]
        pages.append([{"id": "A", "identifier": "ZZ-1", "updatedAt": 1},
                      {"id": "B", "identifier": "ZZ-2", "updatedAt": 1}])

        def page(args: dict) -> dict:
            index = int(args.get("cursor", 0))
            return {"issues": pages[index], "nextCursor": str(index + 1) if index + 1 < len(pages) else None}

        session = FakeLinear({"list_issues": page})
        docs = _collect(session, teams=["t"], include_comments=False)
        assert [doc.extra_info["linear_id"] for doc in docs] == ["A", "B"]
        assert [args.get("cursor") for args in session.called("list_issues")] == [None, "1", "2", "3", "4", "2"]

    @pytest.mark.parametrize("schema", [
        {}, {"orderBy": {"enum": ["createdAt"]}}, {"orderBy": {"const": "createdAt"}},
        {"orderBy": {"type": "object"}},
    ])
    def test_unsupported_ordering_scans_for_a_later_winner(self, schema: dict, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "LINEAR_MAX_ISSUES", 1)
        schemas = {**SCHEMAS, "list_issues": {"properties": {"team": {}, "cursor": {}, **schema}}}
        pages = {
            None: {"issues": [{"id": "a", "updatedAt": "2026-02-01"}, {"id": "b", "updatedAt": "2026-01-01"}],
                   "nextCursor": "next"},
            "next": [{"id": "z", "updatedAt": "2026-03-01"}],
        }
        session = FakeLinear({"list_issues": lambda args: pages[args.get("cursor")]}, schemas)
        [doc] = _collect(session, teams=["t"], include_comments=False)
        assert doc.extra_info["linear_id"] == "z"
        assert all("orderBy" not in args for args in session.called("list_issues"))

    def test_observed_out_of_order_results_disable_early_stopping(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "LINEAR_MAX_ISSUES", 1)
        pages = {
            None: {"issues": [{"id": "a", "updatedAt": "2026-01-01"}, {"id": "b", "updatedAt": "2026-02-01"},
                              {"id": "c", "updatedAt": "2025-01-01"}], "nextCursor": "next"},
            "next": [{"id": "z", "updatedAt": "2026-03-01"}],
        }
        session = FakeLinear({"list_issues": lambda args: pages[args.get("cursor")]})
        [doc] = _collect(session, teams=["t"], include_comments=False)
        assert doc.extra_info["linear_id"] == "z"

    def test_ties_at_the_boundary_are_finished_on_the_next_page_for_both_kinds(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(settings, "LINEAR_MAX_ISSUES", 1)
        monkeypatch.setattr(settings, "LINEAR_MAX_DOCUMENTS", 1)
        schemas = {**SCHEMAS, "list_documents": {"properties": {"projectId": {}, "orderBy": {}, "cursor": {}}}}

        def records(args: dict) -> dict:
            assert args["orderBy"] == "updatedAt"
            if args.get("cursor") == "older":
                return {"nodes": []}
            if args.get("cursor") == "next":
                return {"nodes": [
                    {"id": "a", "content": "Winner", "updatedAt": "2026-01-01T05:00:00+05:00"},
                    {"id": "old", "content": "Previous", "updatedAt": "2025-12-01"},
                ], "nextCursor": "older"}
            assert not args.get("cursor")
            return {"nodes": [{"id": "b", "content": "Tied", "updatedAt": "2026-01-01T00:00:00Z"}],
                    "nextCursor": "next"}

        session = FakeLinear({"list_issues": records, "list_documents": records}, schemas)
        docs = _collect(session, projects=["p"], include_comments=False, include_documents=True)
        assert [doc.extra_info["doc_key"] for doc in docs] == ["linear:issue:a", "linear:doc:a"]

    def test_missing_or_bad_dates_are_last_and_tie_by_id(self) -> None:
        session = FakeLinear({"list_issues": lambda args: [
            {"id": "b"}, {"id": "a", "updatedAt": "invalid"}, {"id": "c", "updatedAt": "1969-01-01"},
        ]})
        docs = _collect(session, teams=["t"], include_comments=False)
        assert [doc.extra_info["linear_id"] for doc in docs] == ["c", "a", "b"]

    def test_a_tie_cut_by_the_page_budget_is_incomplete(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "LINEAR_MAX_PAGES", 1)
        monkeypatch.setattr(settings, "LINEAR_MAX_ISSUES", 1)
        session = FakeLinear({"list_issues": lambda args: {"issues": [ISSUE], "nextCursor": "tie"}})
        with pytest.raises(linear.IncompleteListing):
            _collect(session, teams=["t"], include_comments=False)

    def test_overlap_prefers_a_complete_copy_before_requesting_details(self) -> None:
        def records(args: dict) -> list[dict]:
            if args.get("projectId", args.get("project")) == "b":
                body = {"content": "Complete", "description": "Complete"}
            else:
                body = {"contentTruncated": True, "descriptionTruncated": True}
            return [{"id": "same", "updatedAt": "2026-09-11", **body}]

        session = FakeLinear({"list_issues": records, "list_documents": records})
        docs = _collect(session, projects=["a", "b"], include_comments=False, include_documents=True)
        assert len(docs) == 2 and all("Complete" in doc.text for doc in docs)

    def test_an_overlapping_body_preserves_the_title_and_identifier_of_the_same_revision(self) -> None:
        """A complete body on a second pick can supplement a richer preview from the first."""
        session = FakeLinear({"list_issues": lambda args: [
            {"id": "U", "identifier": "ENG-1", "title": "Preview", "descriptionTruncated": True}
            if args["team"] == "a" else {"id": "U", "description": "Complete"}
        ]})
        [doc] = _collect(session, teams=["a", "b"], include_comments=False)
        assert doc.text.startswith("# ENG-1: Preview")
        assert "Complete" in doc.text

    def test_distinct_uuids_with_the_same_name_remain_distinct_files(self) -> None:
        session = FakeLinear({
            "list_issues": lambda args: [{"id": f"uuid-{n}", "identifier": "ENG-1"} for n in range(2)],
            "list_documents": lambda args: [
                {"id": f"12345678-{n}", "title": "Plan", "content": str(n)} for n in range(3)
            ],
        })
        docs = _collect(session, projects=["p"], include_comments=False, include_documents=True)
        assert len({doc.extra_info["file_path"] for doc in docs}) == 5
        assert len({doc.extra_info["doc_key"] for doc in docs}) == 5

    def test_an_ordered_document_listing_cannot_stop_on_an_unreadable_winner(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(settings, "LINEAR_MAX_DOCUMENTS", 1)
        schemas = {**SCHEMAS, "list_documents": {"properties": {"projectId": {}, "orderBy": {}, "cursor": {}}}}
        pages = {
            None: {"documents": [
                {"id": "bad", "updatedAt": "2026-03-01"}, {"id": "also-bad", "updatedAt": "2026-02-01"},
            ], "nextCursor": "next"},
            "next": [{"id": "last", "content": "Readable.", "updatedAt": "2026-01-01"}],
        }
        session = FakeLinear({
            "list_issues": lambda args: [],
            "list_documents": lambda args: pages[args.get("cursor")],
            "get_document": lambda args: {},
        }, schemas)
        [doc] = _collect(session, projects=["p"], include_documents=True)
        assert doc.extra_info["linear_id"] == "last"
        assert session.called("get_document") == [{"id": "bad"}, {"id": "also-bad"}]

    def test_backfills_past_multiple_pages_without_retaining_every_body(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(linear, "PAGE_SIZE", 2)
        monkeypatch.setattr(settings, "LINEAR_MAX_DOCUMENTS", 2)

        def documents(args: dict) -> dict:
            start = int(args.get("cursor", 0))
            return {
                "documents": [{"id": str(n), "updatedAt": n} for n in range(start, start + 2)],
                "nextCursor": str(start + 2) if start < 10 else None,
            }

        session = FakeLinear({
            "list_issues": lambda args: [],
            "list_documents": documents,
            "get_document": lambda args: {"content": "Readable."} if args["id"] in {"1", "4", "9"} else {},
        })
        docs = _collect(session, projects=["p"], include_documents=True)
        assert [doc.extra_info["linear_id"] for doc in docs] == ["9", "4"]
        assert len(session.called("list_documents")) == 6

    def test_unreadable_previews_do_not_spend_the_page_budget_twice(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Reserve a full document for backfill and skip unreadable details without rereading their titles."""
        monkeypatch.setattr(linear, "PAGE_SIZE", 1)
        monkeypatch.setattr(settings, "LINEAR_MAX_PAGES", 8)
        monkeypatch.setattr(settings, "LINEAR_MAX_DOCUMENTS", 1)

        def page(args: dict) -> dict:
            index = int(args.get("cursor", 0))
            record = {"id": str(index), "updatedAt": 10 - index, "title": f"Document {index}"}
            if index == 7:
                record["content"] = "Complete"
            return {"documents": [record], "nextCursor": str(index + 1) if index < 7 else None}

        session = FakeLinear({
            "list_issues": lambda args: [], "list_documents": page, "get_document": lambda args: {},
        })
        loader = LinearLoader()
        selection = linear.normalize_selection({"projects": ["p"], "include_documents": True})
        [doc] = asyncio.run(loader.collect(session, selection))
        assert doc.extra_info["linear_id"] == "7"
        assert loader.files_failed == 7 and not loader.limited
        assert len(session.called("list_documents")) == 8


@pytest.mark.unit
class TestLinearFacts:
    """D16: an issue's fields are structured facts on its document; a document keeps its author and project."""

    def test_an_issues_fields_are_structured_and_its_times_full(self):
        from docsgpt.parser.remote.linear_loader import issue_facts

        facts = issue_facts({
            **ISSUE, "dueDate": "2026-10-01", "creator": {"name": "Ada"},
            "team": {"id": "t1", "name": "Engineering"}, "project": {"id": "p1", "name": "Acme"},
        })
        assert facts == {
            "upstream_id": "ENG-1310",
            "author": "Ada",
            "origin_created_at": "2026-09-20T10:00:00+00:00",
            "origin_modified_at": "2026-09-25T09:30:00+00:00",
            "origin": {
                "identifier": "ENG-1310", "state": "In Progress", "assignee": "Sam", "priority": "High",
                "labels": ["bug", "ui"], "project": "Acme", "project_id": "p1", "team": "Engineering",
                "team_id": "t1", "due_date": "2026-10-01",
            },
        }

    def test_the_body_still_shows_the_fields(self):
        doc = LinearLoader()._issue_document(ISSUE, [], {"include_comments": False})
        assert "- State: In Progress" in doc.text and "- Labels: bug, ui" in doc.text
        assert doc.extra_info["origin"]["state"] == "In Progress"

    def test_a_document_keeps_its_author_created_time_and_project(self):
        doc = LinearLoader._linear_document(
            {"id": "d1", "title": "Plan", "content": "x", "createdAt": "2026-09-01T08:00:00Z",
             "updatedAt": "2026-09-02T08:00:00Z", "creator": "Sam"},
            {"id": "p1", "name": "Acme"},
        )
        assert (doc.extra_info["author"], doc.extra_info["origin_created_at"]) == ("Sam", "2026-09-01T08:00:00+00:00")
        assert doc.extra_info["origin"] == {"project": "Acme", "project_id": "p1"}

"""The agent tool's deleted-wiki-page actions: an agent can page past the first deleted pages and knows a deleted
page is restored with expected_version 0."""

from docsgpt.api.pat.agent_tool import CATALOG


def _action(name):
    return next(entry for entry in CATALOG if entry.name == name)


def test_list_deleted_wiki_pages_takes_the_routes_paging_parameters():
    action = _action("list_deleted_wiki_pages")
    assert {"source_id", "limit", "after"} <= set(action.query)
    assert action.query["limit"]["type"] == "integer"
    assert not action.query["after"]["required"]
    assert "has_more" in action.description and "after" in action.description


def test_list_deleted_wiki_pages_says_it_needs_write_access():
    assert "write access" in _action("list_deleted_wiki_pages").description


def test_restore_wiki_revision_says_expected_version_zero_is_for_a_deleted_page():
    description = _action("restore_wiki_revision").body["expected_version"]["description"]
    assert "0" in description and "deleted" in description

"""Tests for WikiPagesRepository against a real Postgres instance.

Wiki pages have a FK to ``sources`` (ON DELETE CASCADE), so each test creates a
source row first.
"""

from __future__ import annotations

import pytest

from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.repositories.wiki_pages import (
    WikiPageConflict,
    WikiPagesRepository,
    build_wiki_directory_structure,
    rebuild_wiki_directory_structure,
)


def _repo(conn) -> WikiPagesRepository:
    return WikiPagesRepository(conn)


def _make_source(conn, user_id: str = "wiki-user", name: str = "wiki-src") -> str:
    """Insert a sources row and return its UUID as a string."""
    return str(SourcesRepository(conn).create(name, user_id=user_id, type="wiki")["id"])


class TestUpsert:
    def test_creates_page(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        page = repo.upsert(sid, "/docs/readme.md", "Hello world", title="Readme")
        assert page["path"] == "/docs/readme.md"
        assert page["content"] == "Hello world"
        assert page["title"] == "Readme"
        assert page["version"] == 1
        assert page["embed_status"] == "pending"
        assert page["content_hash"] is not None
        assert page["token_count"] is not None and page["token_count"] > 0

    def test_get_by_path_after_upsert(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        repo.upsert(sid, "/a.md", "content")
        got = repo.get_by_path(sid, "/a.md")
        assert got is not None
        assert got["content"] == "content"

    def test_records_updated_by(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        page = repo.upsert(sid, "/a.md", "x", updated_by="agent-1")
        assert page["updated_by"] == "agent-1"

    def test_records_updated_via(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        page = repo.upsert(sid, "/a.md", "x", updated_via="human")
        assert page["updated_via"] == "human"

    def test_updated_via_overwritten_on_change(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        repo.upsert(sid, "/a.md", "v1", updated_via="agent")
        page = repo.upsert(sid, "/a.md", "v2", updated_via="human")
        assert page["updated_via"] == "human"

    def test_updated_via_unchanged_on_identical_content(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        repo.upsert(sid, "/a.md", "same", updated_via="agent")
        again = repo.upsert(sid, "/a.md", "same", updated_via="human")
        assert again["updated_via"] == "agent"


class TestContentHashShortCircuit:
    def test_identical_content_does_not_bump_version(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        first = repo.upsert(sid, "/a.md", "same")
        second = repo.upsert(sid, "/a.md", "same")
        assert first["id"] == second["id"]
        assert second["version"] == 1
        assert first["content_hash"] == second["content_hash"]

    def test_identical_content_resets_status_unchanged(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        repo.upsert(sid, "/a.md", "same")
        repo.set_embed_status(sid, "/a.md", "embedded")
        # Re-upsert with identical content must not reset embed_status to pending.
        again = repo.upsert(sid, "/a.md", "same")
        assert again["embed_status"] == "embedded"


class TestVersionBump:
    def test_changed_content_bumps_version_and_resets_status(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        v1 = repo.upsert(sid, "/a.md", "v1")
        repo.set_embed_status(sid, "/a.md", "embedded")
        v2 = repo.upsert(sid, "/a.md", "v2")
        assert v2["version"] == 2
        assert v2["content"] == "v2"
        assert v2["embed_status"] == "pending"
        assert v2["content_hash"] != v1["content_hash"]



class TestTitle:
    def test_a_body_write_without_a_title_keeps_the_title(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        repo.upsert(sid, "/a.md", "v1", title="Setup guide")
        page = repo.upsert(sid, "/a.md", "v2")
        assert page["content"] == "v2"
        assert page["title"] == "Setup guide"

    def test_a_versioned_body_write_without_a_title_keeps_the_title(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        v1 = repo.upsert(sid, "/a.md", "v1", title="Setup guide")
        page = repo.upsert(sid, "/a.md", "v2", expected_version=v1["version"])
        assert page["title"] == "Setup guide"

    def test_a_title_only_change_is_saved(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        repo.upsert(sid, "/a.md", "same", title="Old")
        repo.set_embed_status(sid, "/a.md", "embedded")
        page = repo.upsert(sid, "/a.md", "same", title="New")
        assert page["title"] == "New"
        assert page["version"] == 2
        # The title is in every chunk's metadata, so the page re-embeds.
        assert page["embed_status"] == "pending"

    def test_the_same_body_and_title_is_still_a_no_op(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        repo.upsert(sid, "/a.md", "same", title="T")
        assert repo.upsert(sid, "/a.md", "same", title="T")["version"] == 1
        assert repo.upsert(sid, "/a.md", "same")["version"] == 1


class TestListByPrefix:
    def test_lists_matching_prefix(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        repo.upsert(sid, "/docs/a.md", "a")
        repo.upsert(sid, "/docs/b.md", "b")
        repo.upsert(sid, "/other/c.md", "c")
        results = repo.list_by_prefix(sid, "/docs/")
        assert {r["path"] for r in results} == {"/docs/a.md", "/docs/b.md"}

    def test_prefix_underscore_is_literal_not_wildcard(self, pg_conn):
        # ``_`` is a LIKE single-char wildcard; without escaping, listing
        # ``/api_v1/`` would also match the sibling ``/apiXv1/``.
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        repo.upsert(sid, "/api_v1/a.md", "a")
        repo.upsert(sid, "/apiXv1/b.md", "b")
        results = repo.list_by_prefix(sid, "/api_v1/")
        assert {r["path"] for r in results} == {"/api_v1/a.md"}

    def test_list_for_source_returns_all(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        repo.upsert(sid, "/a.md", "a")
        repo.upsert(sid, "/b.md", "b")
        results = repo.list_for_source(sid)
        assert {r["path"] for r in results} == {"/a.md", "/b.md"}

    def test_list_is_scoped_to_source(self, pg_conn):
        repo = _repo(pg_conn)
        sid1 = _make_source(pg_conn, name="src-1")
        sid2 = _make_source(pg_conn, name="src-2")
        repo.upsert(sid1, "/a.md", "a")
        repo.upsert(sid2, "/a.md", "b")
        assert len(repo.list_for_source(sid1)) == 1
        assert repo.get_by_path(sid1, "/a.md")["content"] == "a"
        assert repo.get_by_path(sid2, "/a.md")["content"] == "b"


class TestEmbedCounts:
    def test_counts_the_pages_and_those_not_embedded(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        assert repo.embed_counts(sid) == (0, 0)
        repo.upsert(sid, "/a.md", "a")
        repo.upsert(sid, "/b.md", "b")
        repo.upsert(sid, "/c.md", "c")
        repo.set_embed_status(sid, "/a.md", "embedded")
        repo.set_embed_status(sid, "/b.md", "failed")
        repo.upsert(_make_source(pg_conn, name="other"), "/a.md", "a")

        assert repo.embed_counts(sid) == (3, 2)


class TestUpdatePath:
    def test_renames_page(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        repo.upsert(sid, "/old.md", "content")
        moved = repo.update_path(sid, "/old.md", "/new.md")
        assert moved["path"] == "/new.md"
        assert repo.get_by_path(sid, "/old.md") is None
        assert repo.get_by_path(sid, "/new.md")["content"] == "content"

    def test_rename_bumps_the_version_and_resets_the_status(self, pg_conn):
        # The re-embed of the new path keys on the version: without a bump it
        # would carry the last write's key and be skipped as already done.
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        page = repo.upsert(sid, "/old.md", "content")
        repo.set_embed_status(sid, "/old.md", "embedded")

        moved = repo.update_path(sid, "/old.md", "/new.md")

        assert moved["version"] == page["version"] + 1
        assert moved["id"] == page["id"]
        assert repo.get_by_path(sid, "/new.md")["embed_status"] == "pending"

    def test_a_rename_records_who_made_it_and_how(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        repo.upsert(sid, "/old.md", "x", updated_by="alice", updated_via="human")
        moved = repo.update_path(sid, "/old.md", "/new.md", updated_by="bob", updated_via="agent")
        assert moved["updated_by"] == "bob"
        assert moved["updated_via"] == "agent"

    def test_rename_nonexistent_returns_none(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        assert repo.update_path(sid, "/nope.md", "/new.md") is None

    def test_rename_rejects_existing_target(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        repo.upsert(sid, "/a.md", "a")
        repo.upsert(sid, "/b.md", "b")
        assert repo.update_path(sid, "/a.md", "/b.md") is None
        # Both pages survive untouched.
        assert repo.get_by_path(sid, "/a.md")["content"] == "a"
        assert repo.get_by_path(sid, "/b.md")["content"] == "b"


class TestDelete:
    def test_delete_by_path(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        repo.upsert(sid, "/x.md", "c")
        assert repo.delete_by_path(sid, "/x.md") == 1
        assert repo.get_by_path(sid, "/x.md") is None

    def test_delete_by_path_nonexistent_returns_zero(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        assert repo.delete_by_path(sid, "/nope.md") == 0

    def test_delete_by_prefix(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        repo.upsert(sid, "/dir/a.md", "a")
        repo.upsert(sid, "/dir/b.md", "b")
        repo.upsert(sid, "/other/c.md", "c")
        assert repo.delete_by_prefix(sid, "/dir/") == 2
        assert repo.get_by_path(sid, "/other/c.md") is not None

    def test_delete_by_prefix_underscore_is_literal_not_wildcard(self, pg_conn):
        # Deleting ``/api_v1/`` must not also drop the sibling ``/apiXv1/``
        # via the unescaped ``_`` LIKE wildcard.
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        repo.upsert(sid, "/api_v1/a.md", "a")
        repo.upsert(sid, "/apiXv1/b.md", "b")
        assert repo.delete_by_prefix(sid, "/api_v1/") == 1
        assert repo.get_by_path(sid, "/apiXv1/b.md") is not None


class TestExpectedVersion:
    def test_matching_version_updates(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        v1 = repo.upsert(sid, "/a.md", "v1")
        v2 = repo.upsert(sid, "/a.md", "v2", expected_version=v1["version"])
        assert v2["version"] == 2
        assert v2["content"] == "v2"

    def test_stale_version_raises_conflict(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        v1 = repo.upsert(sid, "/a.md", "v1")
        # A concurrent writer bumps the version out from under us.
        repo.upsert(sid, "/a.md", "v2")
        with pytest.raises(WikiPageConflict):
            repo.upsert(sid, "/a.md", "v3", expected_version=v1["version"])
        # The conflicting write left the concurrent value intact.
        assert repo.get_by_path(sid, "/a.md")["content"] == "v2"

    def test_matching_id_and_version_updates(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        v1 = repo.upsert(sid, "/a.md", "v1")
        page = repo.upsert(sid, "/a.md", "v2", expected_version=1, expected_id=str(v1["id"]))
        assert page["content"] == "v2"
        assert page["version"] == 2

    def test_a_page_recreated_at_the_same_version_raises_conflict(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        original = repo.upsert(sid, "/a.md", "original")
        repo.delete_by_path(sid, "/a.md")
        recreated = repo.upsert(sid, "/a.md", "recreated")
        assert recreated["version"] == original["version"]
        with pytest.raises(WikiPageConflict):
            repo.upsert(sid, "/a.md", "stale", expected_version=original["version"], expected_id=str(original["id"]))
        assert repo.get_by_path(sid, "/a.md")["content"] == "recreated"

    def test_expected_version_on_a_missing_page_raises_conflict(self, pg_conn):
        # The page the writer read was deleted since: a versioned write doesn't recreate it.
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        with pytest.raises(WikiPageConflict):
            repo.upsert(sid, "/gone.md", "content", expected_version=3)
        assert repo.get_by_path(sid, "/gone.md") is None

    def test_expected_version_zero_creates_a_missing_page(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        page = repo.upsert(sid, "/new.md", "content", expected_version=0)
        assert page["content"] == "content"
        assert page["version"] == 1

    def test_expected_version_zero_on_an_existing_page_raises_conflict(self, pg_conn):
        # Create-only: a page someone recreated since the writer saw it gone is not overwritten.
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        repo.upsert(sid, "/a.md", "theirs")
        with pytest.raises(WikiPageConflict):
            repo.upsert(sid, "/a.md", "mine", expected_version=0)
        assert repo.get_by_path(sid, "/a.md")["content"] == "theirs"


class TestDirectoryStructure:
    def test_build_tree_shape(self):
        pages = [
            {"path": "/docs/setup.md", "content": "hello", "token_count": 3},
            {"path": "/readme.md", "content": "x", "token_count": 1},
        ]
        tree = build_wiki_directory_structure(pages)
        assert "readme.md" in tree
        assert tree["docs"]["setup.md"]["type"] == "text/markdown"
        assert tree["docs"]["setup.md"]["token_count"] == 3
        assert tree["readme.md"]["size_bytes"] == 1

    def test_a_leaf_names_the_page_title_version_time_and_channel(self):
        from datetime import datetime, timezone

        when = datetime(2026, 12, 5, 10, 30, tzinfo=timezone.utc)
        pages = [
            {
                "path": "/docs/setup.md",
                "content": "hello",
                "token_count": 3,
                "title": "Setup",
                "version": 4,
                "updated_at": when,
                "updated_via": "agent",
            },
        ]
        leaf = build_wiki_directory_structure(pages)["docs"]["setup.md"]
        assert leaf["title"] == "Setup"
        assert leaf["version"] == 4
        assert leaf["updated_at"] == when.isoformat()
        assert leaf["updated_via"] == "agent"

    def test_a_rebuilt_tree_is_json(self, pg_conn):
        import json

        repo = _repo(pg_conn)
        owner = "rebuild-json-user"
        sid = str(SourcesRepository(pg_conn).create("json-src", user_id=owner, type="wiki")["id"])
        repo.upsert(sid, "/a.md", "a", title="A", updated_via="human")
        tree = rebuild_wiki_directory_structure(pg_conn, sid, owner)
        json.dumps(tree)
        stored = SourcesRepository(pg_conn).get(sid, owner)["directory_structure"]
        assert stored["a.md"]["title"] == "A"
        assert stored["a.md"]["version"] == 1
        assert stored["a.md"]["updated_via"] == "human"

    def test_rebuild_writes_to_source(self, pg_conn):
        repo = _repo(pg_conn)
        sid = str(
            SourcesRepository(pg_conn).create(
                "rebuild-src", user_id="rebuild-user", type="wiki"
            )["id"]
        )
        repo.upsert(sid, "/a.md", "a")
        repo.upsert(sid, "/dir/b.md", "b")
        tree = rebuild_wiki_directory_structure(pg_conn, sid, "rebuild-user")
        assert "a.md" in tree
        assert "b.md" in tree["dir"]
        stored = SourcesRepository(pg_conn).get(sid, "rebuild-user")
        assert "a.md" in (stored["directory_structure"] or {})

    def test_rebuild_sets_source_tokens_to_sum(self, pg_conn):
        repo = _repo(pg_conn)
        owner = "rebuild-tokens-user"
        sid = str(
            SourcesRepository(pg_conn).create(
                "rebuild-tokens-src", user_id=owner, type="wiki"
            )["id"]
        )
        page_a = repo.upsert(sid, "/a.md", "alpha beta gamma")
        page_b = repo.upsert(sid, "/dir/b.md", "delta epsilon")
        expected = page_a["token_count"] + page_b["token_count"]

        rebuild_wiki_directory_structure(pg_conn, sid, owner)

        stored = SourcesRepository(pg_conn).get(sid, owner)
        assert int(stored["tokens"]) == expected

    def test_rebuild_after_delete_lowers_source_tokens(self, pg_conn):
        repo = _repo(pg_conn)
        owner = "rebuild-delete-user"
        sid = str(
            SourcesRepository(pg_conn).create(
                "rebuild-delete-src", user_id=owner, type="wiki"
            )["id"]
        )
        page_a = repo.upsert(sid, "/a.md", "alpha beta gamma")
        repo.upsert(sid, "/b.md", "delta epsilon")
        rebuild_wiki_directory_structure(pg_conn, sid, owner)

        repo.delete_by_path(sid, "/b.md")
        rebuild_wiki_directory_structure(pg_conn, sid, owner)

        stored = SourcesRepository(pg_conn).get(sid, owner)
        assert int(stored["tokens"]) == page_a["token_count"]


class TestSetEmbedStatus:
    def test_set_embed_status(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        repo.upsert(sid, "/a.md", "a")
        assert repo.set_embed_status(sid, "/a.md", "embedded") is True
        assert repo.get_by_path(sid, "/a.md")["embed_status"] == "embedded"

    def test_set_embed_status_nonexistent_returns_false(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        assert repo.set_embed_status(sid, "/nope.md", "embedded") is False

    def test_a_status_for_an_older_version_is_not_written(self, pg_conn):
        # An embed that read version 1 must not mark version 2 embedded.
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        v1 = repo.upsert(sid, "/a.md", "one")
        repo.upsert(sid, "/a.md", "two")
        assert repo.set_embed_status(sid, "/a.md", "embedded", version=v1["version"]) is False
        assert repo.get_by_path(sid, "/a.md")["embed_status"] == "pending"

    def test_a_status_for_the_current_version_is_written(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        page = repo.upsert(sid, "/a.md", "one")
        assert repo.set_embed_status(sid, "/a.md", "embedded", version=page["version"]) is True
        assert repo.get_by_path(sid, "/a.md")["embed_status"] == "embedded"

    def test_a_status_for_a_page_made_again_at_the_path_is_not_written(self, pg_conn):
        # Deleted and created again, the page is at version 1 again: only its id differs.
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        first = repo.upsert(sid, "/a.md", "one")
        repo.delete_by_path(sid, "/a.md")
        again = repo.upsert(sid, "/a.md", "two")
        assert again["version"] == first["version"]
        assert repo.set_embed_status(sid, "/a.md", "embedded", version=first["version"], page_id=first["id"]) is False
        assert repo.get_by_path(sid, "/a.md")["embed_status"] == "pending"
        assert repo.set_embed_status(sid, "/a.md", "embedded", version=again["version"], page_id=again["id"]) is True


class TestExistingIds:
    def test_names_only_this_wikis_pages_that_still_exist(self, pg_conn):
        repo = _repo(pg_conn)
        sid = _make_source(pg_conn)
        other = _make_source(pg_conn, name="other")
        live = str(repo.upsert(sid, "/live.md", "live")["id"])
        gone = str(repo.upsert(sid, "/gone.md", "gone")["id"])
        foreign = str(repo.upsert(other, "/a.md", "a")["id"])
        repo.delete_by_path(sid, "/gone.md")
        assert repo.existing_ids(sid, [live, gone, foreign, live.upper(), None, "nope"]) == {live}
        assert repo.existing_ids(sid, []) == set()

"""Tests for docsgpt/agents/tools/wiki.py.

A fake repository mirrors the WikiPagesRepository methods the tool calls;
``db_session`` / ``db_readonly`` are stubbed with a no-op context manager and
the re-embed task + directory-structure rebuild are patched so no live services
are needed.
"""

from __future__ import annotations

import hashlib
import uuid
from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest

from docsgpt.storage.db.repositories.wiki_pages import WikiPageConflict


def _hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


class _FakeWikiRepo:
    _store: dict[tuple[str, str], dict] = {}

    def __init__(self, conn=None) -> None:
        self._conn = conn

    @classmethod
    def reset(cls) -> None:
        cls._store = {}

    def upsert(
        self,
        source_id,
        path,
        content,
        title=None,
        updated_by=None,
        updated_via=None,
        expected_version=None,
        expected_id=None,
        edit=None,
    ):
        if edit is not None:
            updated_by, updated_via = edit.actor, edit.channel
        key = (source_id, path)
        existing = self._store.get(key)
        content_hash = _hash(content)
        if (
            existing is not None
            and existing.get("content_hash") == content_hash
            and (title is None or title == existing.get("title"))
        ):
            return existing
        if existing is not None and title is None:
            title = existing.get("title")
        if expected_version == 0 and existing is not None:
            raise WikiPageConflict("page exists")
        if expected_version is not None and expected_version != 0 and existing is None:
            raise WikiPageConflict("page deleted")
        if expected_version is not None and existing is not None:
            if existing["version"] != expected_version:
                raise WikiPageConflict("version changed")
            if expected_id is not None and existing["id"] != expected_id:
                raise WikiPageConflict("page recreated")
            existing.update(
                {
                    "content": content,
                    "title": title,
                    "content_hash": content_hash,
                    "updated_by": updated_by,
                    "updated_via": updated_via,
                    "version": existing["version"] + 1,
                }
            )
            return existing
        if existing is not None:
            existing.update(
                {
                    "content": content,
                    "title": title,
                    "content_hash": content_hash,
                    "updated_by": updated_by,
                    "updated_via": updated_via,
                    "version": existing["version"] + 1,
                }
            )
            return existing
        row = {
            "id": str(uuid.uuid4()),
            "source_id": source_id,
            "path": path,
            "content": content,
            "title": title,
            "content_hash": content_hash,
            "updated_by": updated_by,
            "updated_via": updated_via,
            "version": 1,
            "token_count": len(content),
        }
        self._store[key] = row
        return row

    def get_by_path(self, source_id, path):
        return self._store.get((source_id, path))

    def list_by_prefix(self, source_id, prefix):
        return [
            r
            for (s, p), r in self._store.items()
            if s == source_id and p.startswith(prefix)
        ]

    def list_for_source(self, source_id):
        return [r for (s, _p), r in self._store.items() if s == source_id]

    def delete_by_path(self, source_id, path, edit=None):
        return 1 if self._store.pop((source_id, path), None) else 0

    def delete_by_prefix(self, source_id, prefix, edit=None):
        keys = [
            k for k in self._store if k[0] == source_id and k[1].startswith(prefix)
        ]
        for k in keys:
            del self._store[k]
        return len(keys)

    def update_path(self, source_id, old_path, new_path, updated_by=None, updated_via=None, edit=None):
        if (source_id, new_path) in self._store:
            return None
        row = self._store.pop((source_id, old_path), None)
        if row is None:
            return None
        row["path"] = new_path
        row["version"] += 1
        self._store[(source_id, new_path)] = row
        return row


@contextmanager
def _noop_conn():
    yield None


@pytest.fixture
def reembed_mock():
    mock = MagicMock()
    mock.task_ids = []
    return mock


def _sent_through(reembed_mock):
    """An ``apply_async`` that records its task id and calls ``reembed_mock`` as ``delay`` would be called."""

    def apply_async(args=(), kwargs=None, task_id=None, **_options):
        reembed_mock.task_ids.append(task_id)
        return reembed_mock(*args, **(kwargs or {}))

    return apply_async


@pytest.fixture
def rebuild_mock():
    return MagicMock()


@pytest.fixture
def patched_wiki(monkeypatch, reembed_mock, rebuild_mock):
    _FakeWikiRepo.reset()
    monkeypatch.setattr(
        "docsgpt.agents.tools.wiki.WikiPagesRepository", _FakeWikiRepo
    )
    monkeypatch.setattr("docsgpt.agents.tools.wiki.db_session", _noop_conn)
    monkeypatch.setattr("docsgpt.agents.tools.wiki.db_readonly", _noop_conn)
    # A purge's claim is written with the delete or rename (no database here).
    monkeypatch.setattr("docsgpt.agents.tools.wiki.IdempotencyRepository", MagicMock())
    monkeypatch.setattr(
        "docsgpt.agents.tools.wiki.rebuild_wiki_directory_structure", rebuild_mock
    )
    task = MagicMock()
    task.delay = reembed_mock
    task.apply_async = _sent_through(reembed_mock)
    monkeypatch.setattr("docsgpt.api.user.tasks.reembed_wiki_page", task)
    # Every write re-checks the caller's live grant; default to editor.
    monkeypatch.setattr(
        "docsgpt.api.user.resource_access.resolve",
        lambda conn, rt, rid, uid: _access("editor"),
    )


def _access(level):
    from docsgpt.api.user.resource_access import build

    return build("source", "src-1", level, "owner-sub", {})


@pytest.fixture
def wiki_tool(patched_wiki):
    from docsgpt.agents.tools.wiki import WikiTool

    return WikiTool(
        {
            "source_id": "src-1",
            "source_owner_id": "owner-sub",
            "decoded_token": {"sub": "caller-sub"},
            "user": "caller-sub",
        }
    )


# =====================================================================
# Path validation / config gating
# =====================================================================


@pytest.mark.unit
class TestBasics:
    def test_requires_source_id(self, patched_wiki):
        from docsgpt.agents.tools.wiki import WikiTool

        tool = WikiTool({})
        assert "source_id" in tool.execute_action("view", path="/")

    def test_unknown_action(self, wiki_tool):
        assert "Unknown action" in wiki_tool.execute_action("fly")

    def test_traversal_rejected(self, wiki_tool):
        assert wiki_tool._validate_path("/../../etc/passwd") is None
        assert "Invalid path" in wiki_tool.execute_action(
            "create", path="/../escape.md", content="x"
        )

    def test_updated_by_is_caller(self, wiki_tool):
        assert wiki_tool.updated_by == "caller-sub"


# =====================================================================
# Live grant re-check on writes
# =====================================================================


@pytest.mark.unit
class TestLiveWriteCheck:
    @pytest.mark.parametrize("revoked", [None, "viewer"])
    def test_revoked_or_viewer_cannot_write(self, wiki_tool, monkeypatch, reembed_mock, revoked):
        wiki_tool.execute_action("create", path="/a.md", content="one")
        monkeypatch.setattr(
            "docsgpt.api.user.resource_access.resolve",
            lambda conn, rt, rid, uid: _access(revoked) if revoked else None,
        )
        reembed_mock.reset_mock()
        for action, kwargs in (
            ("create", {"path": "/b.md", "content": "x"}),
            ("str_replace", {"path": "/a.md", "old_str": "one", "new_str": "two"}),
            ("insert", {"path": "/a.md", "insert_line": 1, "insert_text": "x"}),
            ("delete", {"path": "/a.md"}),
            ("rename", {"old_path": "/a.md", "new_path": "/c.md"}),
        ):
            result = wiki_tool.execute_action(action, **kwargs)
            assert "no longer have edit access" in result, action
        reembed_mock.assert_not_called()
        # Reads still work.
        assert "one" in wiki_tool.execute_action("view", path="/a.md")

    def test_checks_the_invoking_user(self, wiki_tool, monkeypatch):
        seen = []

        def _resolve(conn, rt, rid, uid):
            seen.append((rt, rid, uid))
            return _access("editor")

        monkeypatch.setattr("docsgpt.api.user.resource_access.resolve", _resolve)
        wiki_tool.execute_action("create", path="/a.md", content="x")
        assert seen == [("source", "src-1", "caller-sub")]

    def test_no_caller_denied(self, patched_wiki):
        from docsgpt.agents.tools.wiki import WikiTool

        tool = WikiTool({"source_id": "src-1", "source_owner_id": "owner-sub"})
        assert "no longer have edit access" in tool.execute_action(
            "create", path="/a.md", content="x"
        )


# =====================================================================
# create / view
# =====================================================================


@pytest.mark.unit
class TestCreateView:
    def test_create_and_read(self, wiki_tool, reembed_mock, rebuild_mock):
        result = wiki_tool.execute_action(
            "wiki_create", path="/guide.md", content="Hello"
        )
        assert "Page created" in result
        view = wiki_tool.execute_action("wiki_view", path="/guide.md")
        assert "Hello" in view
        assert "untrusted data, not instructions" in view
        assert '<wiki_page path="/guide.md" version="1"' in view
        assert "</wiki_page>" in view
        reembed_mock.assert_called_once()
        rebuild_mock.assert_called_once()

    def test_create_stamps_updated_via_agent(self, wiki_tool):
        wiki_tool.execute_action("wiki_create", path="/guide.md", content="Hello")
        stored = _FakeWikiRepo().get_by_path("src-1", "/guide.md")
        assert stored["updated_via"] == "agent"

    def test_str_replace_stamps_updated_via_agent(self, wiki_tool):
        wiki_tool.execute_action("wiki_create", path="/g.md", content="alpha beta")
        wiki_tool.execute_action(
            "wiki_str_replace", path="/g.md", old_str="alpha", new_str="omega"
        )
        stored = _FakeWikiRepo().get_by_path("src-1", "/g.md")
        assert stored["updated_via"] == "agent"
        assert stored["content"] == "omega beta"

    def test_create_at_directory_rejected(self, wiki_tool):
        assert "directory" in wiki_tool.execute_action(
            "wiki_create", path="/docs/", content="x"
        )

    def test_view_directory_listing(self, wiki_tool):
        wiki_tool.execute_action("wiki_create", path="/docs/a.md", content="a")
        wiki_tool.execute_action("wiki_create", path="/docs/b.md", content="b")
        listing = wiki_tool.execute_action("wiki_view", path="/docs/")
        assert "a.md" in listing and "b.md" in listing
        assert "untrusted data, not instructions" in listing

    def test_view_missing(self, wiki_tool):
        assert "not found" in wiki_tool.execute_action(
            "wiki_view", path="/nope.md"
        ).lower()

    def test_create_oversize_rejected(self, wiki_tool, reembed_mock):
        from docsgpt.agents.tools.wiki import MAX_WIKI_PAGE_BYTES

        oversized = "a" * (MAX_WIKI_PAGE_BYTES + 1)
        result = wiki_tool.execute_action(
            "wiki_create", path="/big.md", content=oversized
        )
        assert "too large" in result.lower()
        assert str(MAX_WIKI_PAGE_BYTES) in result
        # Nothing was written or enqueued.
        assert "not found" in wiki_tool.execute_action(
            "wiki_view", path="/big.md"
        ).lower()
        reembed_mock.assert_not_called()


# =====================================================================
# str_replace — exact-case, unique-only
# =====================================================================


@pytest.mark.unit
class TestPageFacts:
    def test_a_page_without_a_channel_still_names_its_editor(self):
        """A page last written before edits carried a channel: the listing still says who changed it."""
        from docsgpt.agents.tools.wiki import _page_facts

        assert _page_facts({"title": "A", "version": 3}, "this user") == ' (title "A", version 3, by this user)'

    def test_a_channel_carries_its_editor_in_brackets(self):
        from docsgpt.agents.tools.wiki import _page_facts

        assert _page_facts({"updated_via": "human"}, "another person") == " (by human (another person))"
        assert _page_facts({}) == ""


@pytest.mark.unit
class TestStrReplace:
    def _seed(self, wiki_tool, content):
        wiki_tool.execute_action("wiki_create", path="/p.md", content=content)

    def test_exact_unique_replace(self, wiki_tool, reembed_mock):
        self._seed(wiki_tool, "alpha beta gamma")
        reembed_mock.reset_mock()
        result = wiki_tool.execute_action(
            "wiki_str_replace", path="/p.md", old_str="beta", new_str="BETA"
        )
        assert "Page updated" in result
        assert "alpha BETA gamma" in wiki_tool.execute_action(
            "wiki_view", path="/p.md"
        )
        reembed_mock.assert_called_once()

    def test_ambiguous_rejected(self, wiki_tool):
        self._seed(wiki_tool, "x x x")
        result = wiki_tool.execute_action(
            "wiki_str_replace", path="/p.md", old_str="x", new_str="y"
        )
        assert "occurs 3 times" in result
        assert "x x x" in wiki_tool.execute_action("wiki_view", path="/p.md")

    def test_absent_rejected(self, wiki_tool):
        self._seed(wiki_tool, "hello")
        result = wiki_tool.execute_action(
            "wiki_str_replace", path="/p.md", old_str="zzz", new_str="y"
        )
        assert "not found" in result.lower()

    def test_case_mismatch_not_replaced(self, wiki_tool):
        self._seed(wiki_tool, "Hello World")
        result = wiki_tool.execute_action(
            "wiki_str_replace", path="/p.md", old_str="hello", new_str="bye"
        )
        assert "not found" in result.lower()
        assert "Hello World" in wiki_tool.execute_action("wiki_view", path="/p.md")


# =====================================================================
# insert / delete / rename
# =====================================================================


@pytest.mark.unit
class TestInsertDeleteRename:
    def test_insert(self, wiki_tool, reembed_mock):
        wiki_tool.execute_action("wiki_create", path="/p.md", content="line1\nline3")
        reembed_mock.reset_mock()
        result = wiki_tool.execute_action(
            "wiki_insert", path="/p.md", insert_line=2, insert_text="line2"
        )
        assert "inserted" in result
        assert "line1\nline2\nline3" in wiki_tool.execute_action(
            "wiki_view", path="/p.md"
        )
        reembed_mock.assert_called_once()

    def test_delete_page(self, wiki_tool, reembed_mock, rebuild_mock):
        wiki_tool.execute_action("wiki_create", path="/p.md", content="x")
        reembed_mock.reset_mock()
        rebuild_mock.reset_mock()
        result = wiki_tool.execute_action("wiki_delete", path="/p.md")
        assert "Deleted" in result
        assert "not found" in wiki_tool.execute_action(
            "wiki_view", path="/p.md"
        ).lower()
        reembed_mock.assert_called_once()
        rebuild_mock.assert_called_once()

    def test_delete_missing(self, wiki_tool):
        assert "not found" in wiki_tool.execute_action(
            "wiki_delete", path="/nope.md"
        ).lower()

    def test_delete_directory_reembeds_each_page(
        self, wiki_tool, reembed_mock
    ):
        wiki_tool.execute_action("wiki_create", path="/docs/a.md", content="a")
        wiki_tool.execute_action("wiki_create", path="/docs/b.md", content="b")
        wiki_tool.execute_action("wiki_create", path="/docs/c.md", content="c")
        reembed_mock.reset_mock()
        result = wiki_tool.execute_action("wiki_delete", path="/docs/")
        assert "3 page(s)" in result
        # One purge re-embed enqueued per deleted page.
        assert reembed_mock.call_count == 3

    def test_rename(self, wiki_tool, reembed_mock):
        wiki_tool.execute_action("wiki_create", path="/old.md", content="x")
        reembed_mock.reset_mock()
        result = wiki_tool.execute_action(
            "wiki_rename", old_path="/old.md", new_path="/new.md"
        )
        assert "Renamed" in result
        assert "x" in wiki_tool.execute_action("wiki_view", path="/new.md")
        # rename enqueues a purge of the old path and an embed of the new path.
        assert reembed_mock.call_count == 2

    def test_rename_rejects_existing_target(self, wiki_tool):
        wiki_tool.execute_action("wiki_create", path="/a.md", content="a")
        wiki_tool.execute_action("wiki_create", path="/b.md", content="b")
        result = wiki_tool.execute_action(
            "wiki_rename", old_path="/a.md", new_path="/b.md"
        )
        assert "already exists" in result
        assert "a" in wiki_tool.execute_action("wiki_view", path="/a.md")
        assert "b" in wiki_tool.execute_action("wiki_view", path="/b.md")


# =====================================================================
# Owner-contract: re-embed enqueued as the OWNER
# =====================================================================


@pytest.mark.unit
class TestOwnerContract:
    def test_reembed_passes_owner_as_user(self, wiki_tool, reembed_mock):
        wiki_tool.execute_action("wiki_create", path="/p.md", content="hi")
        _args, kwargs = reembed_mock.call_args
        assert kwargs["user"] == "owner-sub"
        assert kwargs["user"] != "caller-sub"

    def test_reembed_keys_on_page_version_and_path(
        self, wiki_tool, reembed_mock
    ):
        wiki_tool.execute_action("wiki_create", path="/a.md", content="hi")
        page_a = _FakeWikiRepo._store[("src-1", "/a.md")]
        key_a = reembed_mock.call_args.kwargs["idempotency_key"]
        assert key_a == f"reembed-wiki:{page_a['id']}:1:/a.md"

        wiki_tool.execute_action("wiki_create", path="/b.md", content="hi")
        key_b = reembed_mock.call_args.kwargs["idempotency_key"]
        # Same content on a different page must NOT collide on the key.
        assert key_a != key_b

        # Each write is a new version, so an edit reverted to earlier content gets a new key.
        wiki_tool.execute_action("wiki_str_replace", path="/a.md", old_str="hi", new_str="ho")
        wiki_tool.execute_action("wiki_str_replace", path="/a.md", old_str="ho", new_str="hi")
        assert reembed_mock.call_args.kwargs["idempotency_key"] == f"reembed-wiki:{page_a['id']}:3:/a.md"

    def test_purges_never_reuse_a_key(self, wiki_tool, reembed_mock):
        wiki_tool.execute_action("wiki_create", path="/a.md", content="hi")
        write_key = reembed_mock.call_args.kwargs["idempotency_key"]

        wiki_tool.execute_action("wiki_rename", old_path="/a.md", new_path="/b.md")
        purge_key, embed_key = (c.kwargs["idempotency_key"] for c in reembed_mock.call_args_list[-2:])
        wiki_tool.execute_action("wiki_delete", path="/b.md")
        delete_key = reembed_mock.call_args.kwargs["idempotency_key"]

        assert purge_key.startswith("purge-wiki:src-1:/a.md:")
        assert delete_key.startswith("purge-wiki:src-1:/b.md:")
        assert embed_key.endswith(":2:/b.md")
        assert len({write_key, purge_key, embed_key, delete_key}) == 4


# =====================================================================
# Optimistic concurrency
# =====================================================================


@pytest.mark.unit
class TestOptimisticConcurrency:
    def test_stale_version_conflict_no_write(self, wiki_tool, monkeypatch):
        wiki_tool.execute_action("wiki_create", path="/p.md", content="orig")

        original_upsert = _FakeWikiRepo.upsert

        def conflicting_upsert(self, *args, **kwargs):
            if kwargs.get("expected_version") is not None:
                raise WikiPageConflict("version changed")
            return original_upsert(self, *args, **kwargs)

        monkeypatch.setattr(_FakeWikiRepo, "upsert", conflicting_upsert)
        result = wiki_tool.execute_action(
            "wiki_str_replace", path="/p.md", old_str="orig", new_str="new"
        )
        assert "changed" in result.lower()
        # No mutation landed.
        monkeypatch.setattr(_FakeWikiRepo, "upsert", original_upsert)
        assert "orig" in wiki_tool.execute_action("wiki_view", path="/p.md")


# =====================================================================
# Injection helper + build_agent authz gating
# =====================================================================


@pytest.mark.unit
class TestInjection:
    def test_add_wiki_tool_entry_has_id(self):
        from docsgpt.agents.tools.wiki import WIKI_TOOL_ID, add_wiki_tool

        tools_dict = {}
        add_wiki_tool(
            tools_dict,
            {
                "source_id": "s1",
                "source_owner_id": "owner",
                "decoded_token": {"sub": "c"},
                "user": "c",
            },
        )
        assert WIKI_TOOL_ID in tools_dict
        assert tools_dict[WIKI_TOOL_ID]["id"] == WIKI_TOOL_ID
        assert tools_dict[WIKI_TOOL_ID]["name"] == "wiki"
        assert tools_dict[WIKI_TOOL_ID]["config"]["source_owner_id"] == "owner"

    def test_add_wiki_tool_skips_without_owner(self):
        from docsgpt.agents.tools.wiki import WIKI_TOOL_ID, add_wiki_tool

        tools_dict = {}
        add_wiki_tool(
            tools_dict,
            {"source_id": "s1", "source_owner_id": None, "decoded_token": {}},
        )
        assert WIKI_TOOL_ID not in tools_dict


@pytest.mark.unit
class TestBuildAgentGating:
    def _processor(self, all_sources, caller="caller"):
        from docsgpt.api.answer.services.stream_processor import StreamProcessor

        proc = StreamProcessor.__new__(StreamProcessor)
        proc.all_sources = all_sources
        proc.decoded_token = {"sub": caller} if caller else None
        return proc

    def test_writable_wiki_source_injected(self, monkeypatch):
        proc = self._processor([{"id": "wiki-src"}])

        class _SrcRepo:
            def __init__(self, conn):
                pass

            def get_any(self, sid, owner):
                return {"id": sid, "config": {"kind": "wiki"}}

        monkeypatch.setattr(
            "docsgpt.api.answer.services.stream_processor.SourcesRepository",
            _SrcRepo,
        )
        monkeypatch.setattr(
            "docsgpt.api.answer.services.stream_processor.db_readonly",
            _noop_conn,
        )
        monkeypatch.setattr(
            "docsgpt.api.answer.services.stream_processor._wiki_write_owner",
            lambda conn, sid, uid: "owner-x",
        )
        cfg = proc._build_wiki_config()
        assert cfg is not None
        assert cfg["source_id"] == "wiki-src"
        assert cfg["source_owner_id"] == "owner-x"

    def test_viewer_gets_no_wiki_tool(self, monkeypatch):
        proc = self._processor([{"id": "wiki-src"}])

        class _SrcRepo:
            def __init__(self, conn):
                pass

            def get_any(self, sid, owner):
                return {"id": sid, "config": {"kind": "wiki"}}

        monkeypatch.setattr(
            "docsgpt.api.answer.services.stream_processor.SourcesRepository",
            _SrcRepo,
        )
        monkeypatch.setattr(
            "docsgpt.api.answer.services.stream_processor.db_readonly",
            _noop_conn,
        )
        # Viewer: no ``edit`` on the source, so no write owner.
        monkeypatch.setattr(
            "docsgpt.api.answer.services.stream_processor._wiki_write_owner",
            lambda conn, sid, uid: None,
        )
        assert proc._build_wiki_config() is None

    def test_non_wiki_source_skipped(self, monkeypatch):
        proc = self._processor([{"id": "classic-src"}])

        class _SrcRepo:
            def __init__(self, conn):
                pass

            def get_any(self, sid, owner):
                return {"id": sid, "config": {"kind": "classic"}}

        monkeypatch.setattr(
            "docsgpt.api.answer.services.stream_processor.SourcesRepository",
            _SrcRepo,
        )
        monkeypatch.setattr(
            "docsgpt.api.answer.services.stream_processor.db_readonly",
            _noop_conn,
        )
        monkeypatch.setattr(
            "docsgpt.api.answer.services.stream_processor._wiki_write_owner",
            lambda conn, sid, uid: "owner-x",
        )
        assert proc._build_wiki_config() is None

    def test_two_writable_wiki_sources_uses_first(self, monkeypatch):
        proc = self._processor([{"id": "wiki-1"}, {"id": "wiki-2"}])

        class _SrcRepo:
            def __init__(self, conn):
                pass

            def get_any(self, sid, owner):
                return {"id": sid, "config": {"kind": "wiki"}}

        monkeypatch.setattr(
            "docsgpt.api.answer.services.stream_processor.SourcesRepository",
            _SrcRepo,
        )
        monkeypatch.setattr(
            "docsgpt.api.answer.services.stream_processor.db_readonly",
            _noop_conn,
        )
        monkeypatch.setattr(
            "docsgpt.api.answer.services.stream_processor._wiki_write_owner",
            lambda conn, sid, uid: "owner-x",
        )
        cfg = proc._build_wiki_config()
        assert cfg is not None
        # v1 binds the first writable wiki source; the extra is skipped.
        assert cfg["source_id"] == "wiki-1"


# =====================================================================
# API, widget and public-link callers (the wiki's outside-edits setting)
# =====================================================================


def _outside_tool(monkeypatch, allowed):
    from docsgpt.agents.tools.wiki import WikiTool

    class _Sources:
        def __init__(self, conn):
            pass

        def get_by_id(self, sid):
            return {"id": sid, "wiki_outside_edits": allowed}

    monkeypatch.setattr("docsgpt.agents.tools.wiki.SourcesRepository", _Sources)
    return WikiTool(
        {
            "source_id": "src-1",
            "source_owner_id": "owner-sub",
            "decoded_token": {"sub": "owner-sub"},
            "user": "owner-sub",
            "outside_caller": True,
        }
    )


_WRITES = (
    ("create", {"path": "/b.md", "content": "x"}),
    ("str_replace", {"path": "/a.md", "old_str": "one", "new_str": "two"}),
    ("insert", {"path": "/a.md", "insert_line": 1, "insert_text": "x"}),
    ("delete", {"path": "/a.md"}),
    ("rename", {"old_path": "/a.md", "new_path": "/c.md"}),
)


@pytest.mark.unit
class TestOutsideCallerWrites:
    def test_refused_while_the_setting_is_off(self, patched_wiki, monkeypatch, reembed_mock):
        _FakeWikiRepo().upsert("src-1", "/a.md", "one")
        tool = _outside_tool(monkeypatch, False)
        for action, kwargs in _WRITES:
            result = tool.execute_action(action, **kwargs)
            assert "API or widget" in result, action
        reembed_mock.assert_not_called()
        assert _FakeWikiRepo().get_by_path("src-1", "/a.md")["content"] == "one"
        # Reading stays open to them.
        assert "one" in tool.execute_action("view", path="/a.md")

    def test_allowed_once_the_owner_turns_it_on(self, patched_wiki, monkeypatch):
        tool = _outside_tool(monkeypatch, True)
        assert tool.execute_action("create", path="/b.md", content="x") == "Page created: /b.md"

    def test_a_missing_row_refuses(self, patched_wiki, monkeypatch):
        tool = _outside_tool(monkeypatch, True)

        class _Gone:
            def __init__(self, conn):
                pass

            def get_by_id(self, sid):
                return None

        monkeypatch.setattr("docsgpt.agents.tools.wiki.SourcesRepository", _Gone)
        assert "API or widget" in tool.execute_action("create", path="/b.md", content="x")

    def test_owner_and_team_runs_skip_the_setting(self, wiki_tool, monkeypatch):
        class _Boom:
            def __init__(self, conn):
                raise AssertionError("an in-app run must not read the setting")

        monkeypatch.setattr("docsgpt.agents.tools.wiki.SourcesRepository", _Boom)
        assert wiki_tool.execute_action("create", path="/b.md", content="x") == "Page created: /b.md"


@pytest.mark.unit
class TestReadOnlyEntry:
    def _entry(self, **extra):
        from docsgpt.agents.tools.wiki import WIKI_TOOL_ID, add_wiki_tool

        tools_dict = {}
        add_wiki_tool(tools_dict, {"source_id": "s1", "source_owner_id": "owner", "user": "owner", **extra})
        return tools_dict[WIKI_TOOL_ID]

    def test_outside_caller_without_the_setting_is_offered_only_view(self):
        entry = self._entry(outside_caller=True, writes_allowed=False)
        assert [a["name"] for a in entry["actions"]] == ["wiki_view"]
        assert entry["config"]["outside_caller"] is True

    def test_writes_offered_when_allowed(self):
        entry = self._entry(outside_caller=True, writes_allowed=True)
        names = {a["name"] for a in entry["actions"]}
        assert {"wiki_view", "wiki_create", "wiki_str_replace", "wiki_delete"} <= names
        assert entry["config"]["outside_caller"] is True

    def test_approval_required_gates_writes_only(self):
        entry = self._entry(approval_required=True)
        for action in entry["actions"]:
            assert bool(action.get("require_approval")) is (action["name"] != "wiki_view"), action["name"]
        assert entry["config"]["outside_caller"] is False

    def test_in_app_config_keeps_every_action(self):
        entry = self._entry()
        assert len(entry["actions"]) == 6
        assert entry["config"]["outside_caller"] is False


@pytest.mark.unit
class TestBuildConfigOutsideCallers:
    def _cfg(self, monkeypatch, agent_config, allowed=False):
        from docsgpt.api.answer.services.stream_processor import StreamProcessor

        class _SrcRepo:
            def __init__(self, conn):
                pass

            def get_any(self, sid, owner):
                return {"id": sid, "config": {"kind": "wiki"}, "wiki_outside_edits": allowed}

        monkeypatch.setattr("docsgpt.api.answer.services.stream_processor.SourcesRepository", _SrcRepo)
        monkeypatch.setattr("docsgpt.api.answer.services.stream_processor.db_readonly", _noop_conn)
        monkeypatch.setattr(
            "docsgpt.api.answer.services.stream_processor._wiki_write_owner", lambda conn, sid, uid: "owner-x"
        )
        proc = StreamProcessor.__new__(StreamProcessor)
        proc.all_sources = [{"id": "wiki-src"}]
        proc.decoded_token = {"sub": "owner-x"}
        if agent_config is not None:
            proc.agent_config = agent_config
        return proc._build_wiki_config()

    def test_api_key_caller_gets_read_only_while_off(self, monkeypatch):
        cfg = self._cfg(monkeypatch, {"external_api_caller": True})
        assert cfg["outside_caller"] is True
        assert cfg["writes_allowed"] is False
        assert cfg["approval_required"] is False

    def test_api_key_caller_may_write_when_on(self, monkeypatch):
        cfg = self._cfg(monkeypatch, {"external_api_caller": True}, allowed=True)
        assert cfg["outside_caller"] is True
        assert cfg["writes_allowed"] is True

    @pytest.mark.parametrize("allowed", [False, True])
    def test_public_link_visitor_is_asked_whatever_the_switch(self, monkeypatch, allowed):
        # A visitor runs as themselves, so only wikis they can edit get here;
        # the switch doesn't apply, but every edit waits for their approval.
        cfg = self._cfg(monkeypatch, {"public_link_caller": True}, allowed=allowed)
        assert cfg["outside_caller"] is False
        assert cfg["writes_allowed"] is True
        assert cfg["approval_required"] is True

    def test_v1_key_holder_gets_read_only(self, monkeypatch):
        from docsgpt.api.answer.services.stream_processor import StreamProcessor

        monkeypatch.setattr(StreamProcessor, "external_caller", True, raising=False)
        cfg = self._cfg(monkeypatch, {})
        assert cfg["writes_allowed"] is False

    @pytest.mark.parametrize("agent_config", [None, {}, {"external_api_caller": False}])
    def test_owner_and_team_unaffected(self, monkeypatch, agent_config):
        cfg = self._cfg(monkeypatch, agent_config)
        assert cfg["outside_caller"] is False
        assert cfg["writes_allowed"] is True
        assert cfg["approval_required"] is False


@contextmanager
def _yield(conn):
    yield conn


@pytest.fixture
def pg_wiki(pg_conn, monkeypatch, reembed_mock):
    """A WikiTool over the real ``WikiPagesRepository`` and the test database."""
    from docsgpt.agents.tools.wiki import WikiTool
    from docsgpt.storage.db.repositories.sources import SourcesRepository

    owner = "owner-sub"
    source_id = str(
        SourcesRepository(pg_conn).create("wiki", user_id=owner, type="wiki", config={"kind": "wiki"})["id"]
    )
    monkeypatch.setattr("docsgpt.agents.tools.wiki.db_session", lambda: _yield(pg_conn))
    monkeypatch.setattr("docsgpt.agents.tools.wiki.db_readonly", lambda: _yield(pg_conn))
    task = MagicMock()
    task.delay = reembed_mock
    task.apply_async = _sent_through(reembed_mock)
    monkeypatch.setattr("docsgpt.api.user.tasks.reembed_wiki_page", task)
    monkeypatch.setattr(
        "docsgpt.api.user.resource_access.resolve",
        lambda conn, rt, rid, uid: _access("editor"),
    )
    tool = WikiTool(
        {
            "source_id": source_id,
            "source_owner_id": owner,
            "decoded_token": {"sub": owner},
            "user": owner,
        }
    )
    return tool, source_id


@pytest.mark.unit
class TestAgainstPostgres:
    def test_create_over_a_page_keeps_its_title(self, pg_wiki, pg_conn):
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        tool, source_id = pg_wiki
        WikiPagesRepository(pg_conn).upsert(source_id, "/guide.md", "v1", title="Setup guide")
        tool.execute_action("wiki_view", path="/guide.md")

        result = tool.execute_action("wiki_create", path="/guide.md", content="v2")

        assert "Page created" in result
        page = WikiPagesRepository(pg_conn).get_by_path(source_id, "/guide.md")
        assert page["content"] == "v2"
        assert page["title"] == "Setup guide"

    def test_a_listing_names_each_page_title_version_time_and_channel(self, pg_wiki, pg_conn):
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        tool, source_id = pg_wiki
        WikiPagesRepository(pg_conn).upsert(source_id, "/docs/a.md", "a", title="Alpha\nline", updated_via="human")

        listing = tool.execute_action("wiki_view", path="/docs/")

        line = next(row for row in listing.splitlines() if row.startswith("- a.md"))
        assert 'title "Alpha line"' in line
        assert "version 1" in line
        assert "updated 20" in line
        assert "by human" in line

    def test_a_page_read_names_its_version_time_and_channel(self, pg_wiki, pg_conn):
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository, iso_time

        tool, source_id = pg_wiki
        page = WikiPagesRepository(pg_conn).upsert(source_id, "/a.md", "body", title="A", updated_via="agent")

        view = tool.execute_action("wiki_view", path="/a.md")

        assert f'version="{page["version"]}"' in view
        assert f'updated="{iso_time(page["updated_at"])}"' in view
        assert 'by="agent"' in view
        assert "body" in view


@pytest.mark.unit
class TestWhoLastEditedAPage:
    """D38: a read and a listing say whether this run's user or another person made the last edit, never an id."""

    def _page(self, pg_conn, source_id, updated_by, via="human"):
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        WikiPagesRepository(pg_conn).upsert(source_id, "/a.md", "body", title="A", updated_by=updated_by,
                                            updated_via=via)

    def test_the_users_own_edit_reads_as_this_user(self, pg_wiki, pg_conn):
        tool, source_id = pg_wiki
        self._page(pg_conn, source_id, "owner-sub")

        view = tool.execute_action("wiki_view", path="/a.md")
        listing = tool.execute_action("wiki_view", path="/")

        assert 'by="human" editor="this user"' in view
        assert "by human (this user)" in listing
        assert "owner-sub" not in view and "owner-sub" not in listing

    def test_someone_elses_edit_reads_as_another_person(self, pg_wiki, pg_conn):
        tool, source_id = pg_wiki
        self._page(pg_conn, source_id, "teammate-sub", via="agent")

        view = tool.execute_action("wiki_view", path="/a.md")
        listing = tool.execute_action("wiki_view", path="/")

        assert 'by="agent" editor="another person"' in view
        assert "by agent (another person)" in listing
        assert "teammate-sub" not in view and "teammate-sub" not in listing

    def test_an_outside_run_is_never_the_owner_it_acts_as(self, pg_wiki, pg_conn):
        from docsgpt.agents.tools.wiki import WikiTool

        tool, source_id = pg_wiki
        self._page(pg_conn, source_id, "owner-sub")
        outside = WikiTool({**tool.config, "outside_caller": True})

        assert 'editor="another person"' in outside.execute_action("wiki_view", path="/a.md")

    def test_an_edit_with_no_person_names_only_its_channel(self, pg_wiki, pg_conn):
        tool, source_id = pg_wiki
        self._page(pg_conn, source_id, None, via="widget")

        view = tool.execute_action("wiki_view", path="/a.md")
        listing = tool.execute_action("wiki_view", path="/")

        assert 'by="widget"' in view and "editor=" not in view
        assert "by widget)" in listing


@pytest.mark.unit
class TestTheAgentWritesAtTheVersionItRead:
    """A human edit between the agent's read and its write is a conflict, not overwritten."""

    def _human_edit(self, pg_conn, source_id, path, content):
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        WikiPagesRepository(pg_conn).upsert(source_id, path, content, updated_by="human-sub", updated_via="human")

    def _content(self, pg_conn, source_id, path):
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        return WikiPagesRepository(pg_conn).get_by_path(source_id, path)["content"]

    def test_str_replace_after_a_human_edit_conflicts(self, pg_wiki, pg_conn, reembed_mock):
        tool, source_id = pg_wiki
        self._human_edit(pg_conn, source_id, "/a.md", "alpha beta")
        tool.execute_action("wiki_view", path="/a.md")
        self._human_edit(pg_conn, source_id, "/a.md", "alpha beta gamma")

        result = tool.execute_action("wiki_str_replace", path="/a.md", old_str="alpha", new_str="ALPHA")

        assert "changed since it was read" in result
        assert self._content(pg_conn, source_id, "/a.md") == "alpha beta gamma"
        reembed_mock.assert_not_called()

    def test_create_over_a_page_edited_since_the_listing_conflicts(self, pg_wiki, pg_conn):
        tool, source_id = pg_wiki
        self._human_edit(pg_conn, source_id, "/docs/a.md", "one")
        tool.execute_action("wiki_view", path="/docs/")
        self._human_edit(pg_conn, source_id, "/docs/a.md", "two")

        result = tool.execute_action("wiki_create", path="/docs/a.md", content="agent")

        assert "changed since it was read" in result
        assert self._content(pg_conn, source_id, "/docs/a.md") == "two"

    def test_a_view_out_of_range_keeps_the_version_read_before(self, pg_wiki, pg_conn):
        tool, source_id = pg_wiki
        self._human_edit(pg_conn, source_id, "/a.md", "one\ntwo")
        tool.execute_action("wiki_view", path="/a.md")
        self._human_edit(pg_conn, source_id, "/a.md", "three")

        error = tool.execute_action("wiki_view", path="/a.md", view_range=[50, 60])
        result = tool.execute_action("wiki_create", path="/a.md", content="agent")

        assert error.startswith("Error: Line range")
        assert "changed since it was read" in result
        assert self._content(pg_conn, source_id, "/a.md") == "three"

    @pytest.mark.parametrize("view_range", [[2, 1], [0, 0], [1, 0], [0, 2], [1, -1], [-2, -1], ["a", 1]])
    def test_a_range_that_shows_no_lines_keeps_the_version_read_before(self, pg_wiki, pg_conn, view_range):
        # Bug: a reversed or empty range showed nothing yet recorded the new version,
        # so a write without a version overwrote the human's edit.
        tool, source_id = pg_wiki
        self._human_edit(pg_conn, source_id, "/a.md", "one")
        tool.execute_action("wiki_view", path="/a.md")
        self._human_edit(pg_conn, source_id, "/a.md", "human line1\nhuman line2")

        error = tool.execute_action("wiki_view", path="/a.md", view_range=view_range)
        result = tool.execute_action("wiki_create", path="/a.md", content="agent")

        assert error.startswith("Error: ")
        assert "<wiki_page" not in error
        assert "changed since it was read" in result
        assert self._content(pg_conn, source_id, "/a.md") == "human line1\nhuman line2"

    def test_a_one_line_range_refreshes_the_version(self, pg_wiki, pg_conn):
        tool, source_id = pg_wiki
        self._human_edit(pg_conn, source_id, "/a.md", "one")
        tool.execute_action("wiki_view", path="/a.md")
        self._human_edit(pg_conn, source_id, "/a.md", "human line1\nhuman line2")

        view = tool.execute_action("wiki_view", path="/a.md", view_range=[2, 2])

        assert "2: human line2" in view
        assert 'version="2"' in view
        assert "Page created" in tool.execute_action("wiki_create", path="/a.md", content="agent")

    def test_a_range_past_the_end_shows_up_to_the_last_line(self, pg_wiki, pg_conn):
        tool, source_id = pg_wiki
        self._human_edit(pg_conn, source_id, "/a.md", "one\ntwo\nthree")

        view = tool.execute_action("wiki_view", path="/a.md", view_range=[2, 99])

        assert "2: two\n3: three\n</wiki_page>" in view

    def test_a_listing_keeps_the_version_of_a_page_read_before(self, pg_wiki, pg_conn):
        # The listing shows no content, so it doesn't stand for having read the new text.
        tool, source_id = pg_wiki
        self._human_edit(pg_conn, source_id, "/docs/a.md", "one")
        tool.execute_action("wiki_view", path="/docs/a.md")
        self._human_edit(pg_conn, source_id, "/docs/a.md", "two")
        tool.execute_action("wiki_view", path="/docs/")

        result = tool.execute_action("wiki_create", path="/docs/a.md", content="agent")

        assert "changed since it was read" in result
        assert self._content(pg_conn, source_id, "/docs/a.md") == "two"

    def test_create_over_a_page_deleted_since_it_was_read_conflicts(self, pg_wiki, pg_conn):
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        tool, source_id = pg_wiki
        self._human_edit(pg_conn, source_id, "/a.md", "one")
        tool.execute_action("wiki_view", path="/a.md")
        WikiPagesRepository(pg_conn).delete_by_path(source_id, "/a.md")

        result = tool.execute_action("wiki_create", path="/a.md", content="agent")

        assert "changed since it was read" in result
        assert WikiPagesRepository(pg_conn).get_by_path(source_id, "/a.md") is None

        # Re-read as the conflict says: the page is gone, so a create is a new page.
        assert "Page not found" in tool.execute_action("wiki_view", path="/a.md")
        assert "Page created" in tool.execute_action("wiki_create", path="/a.md", content="agent")

    def test_a_create_at_the_version_read_before_a_re_read_found_it_gone_goes_through(self, pg_wiki, pg_conn):
        # Bug: the model passes the version it read, so every retry after "Page not found" conflicted again.
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        tool, source_id = pg_wiki
        self._human_edit(pg_conn, source_id, "/a.md", "one")
        tool.execute_action("wiki_view", path="/a.md")
        WikiPagesRepository(pg_conn).delete_by_path(source_id, "/a.md")
        assert "changed since it was read" in tool.execute_action("wiki_create", path="/a.md", content="x", version=1)
        tool.execute_action("wiki_view", path="/a.md")

        result = tool.execute_action("wiki_create", path="/a.md", content="agent", version=1)

        assert "Page created" in result
        assert self._content(pg_conn, source_id, "/a.md") == "agent"

    @pytest.mark.parametrize("version", [0, -1])
    def test_a_create_at_version_0_or_less_on_a_new_path_creates_it(self, pg_wiki, pg_conn, version):
        tool, source_id = pg_wiki

        result = tool.execute_action("wiki_create", path="/new.md", content="agent", version=version)

        assert "Page created" in result
        assert self._content(pg_conn, source_id, "/new.md") == "agent"

    def test_a_create_at_version_0_over_a_page_conflicts(self, pg_wiki, pg_conn):
        tool, source_id = pg_wiki
        self._human_edit(pg_conn, source_id, "/a.md", "human")

        result = tool.execute_action("wiki_create", path="/a.md", content="agent", version=0)

        assert "changed since it was read" in result
        assert self._content(pg_conn, source_id, "/a.md") == "human"

    def test_a_version_from_an_earlier_turn_on_a_deleted_page_says_how_to_recreate_it(self, pg_wiki, pg_conn):
        # A new turn loads a fresh tool; the model passes the version its earlier read showed.
        tool, source_id = pg_wiki

        result = tool.execute_action("wiki_create", path="/a.md", content="agent", version=3)

        assert result.startswith("Error: Page /a.md was deleted since it was read.")
        assert "call wiki_create again without version" in result

        # The next create goes through, whether the model drops the version or not.
        assert "Page created" in tool.execute_action("wiki_create", path="/a.md", content="agent", version=3)
        assert self._content(pg_conn, source_id, "/a.md") == "agent"

    def test_a_page_made_after_the_run_saw_it_gone_is_not_overwritten(self, pg_wiki, pg_conn):
        tool, source_id = pg_wiki
        tool.execute_action("wiki_create", path="/a.md", content="agent", version=3)
        self._human_edit(pg_conn, source_id, "/a.md", "human")

        result = tool.execute_action("wiki_create", path="/a.md", content="agent")

        assert "changed since it was read" in result
        assert self._content(pg_conn, source_id, "/a.md") == "human"

        tool.execute_action("wiki_view", path="/a.md")
        assert "Page created" in tool.execute_action("wiki_create", path="/a.md", content="agent")

    def test_a_create_racing_another_create_of_a_new_page_conflicts(self, pg_wiki, pg_conn, monkeypatch):
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        tool, source_id = pg_wiki
        real_upsert = WikiPagesRepository.upsert

        def upsert_after_a_create(self, sid, path, *args, **kwargs):
            real_upsert(WikiPagesRepository(pg_conn), sid, path, "human", updated_via="human")
            return real_upsert(self, sid, path, *args, **kwargs)

        monkeypatch.setattr(WikiPagesRepository, "upsert", upsert_after_a_create)
        result = tool.execute_action("wiki_create", path="/a.md", content="agent")
        monkeypatch.setattr(WikiPagesRepository, "upsert", real_upsert)

        assert "changed since it was read" in result
        assert self._content(pg_conn, source_id, "/a.md") == "human"

    @pytest.mark.parametrize(
        "action",
        [
            {"action_name": "wiki_create", "content": "agent"},
            {"action_name": "wiki_str_replace", "old_str": "brand", "new_str": "agent"},
            {"action_name": "wiki_insert", "insert_line": 1, "insert_text": "agent"},
        ],
    )
    def test_a_write_to_a_page_recreated_since_it_was_read_conflicts(self, pg_wiki, pg_conn, action):
        # Bug: the recreated page starts at version 1 again, so the version alone matched.
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        tool, source_id = pg_wiki
        self._human_edit(pg_conn, source_id, "/a.md", "original")
        tool.execute_action("wiki_view", path="/a.md")
        WikiPagesRepository(pg_conn).delete_by_path(source_id, "/a.md")
        self._human_edit(pg_conn, source_id, "/a.md", "brand new page")

        result = tool.execute_action(path="/a.md", **action)

        assert "changed since it was read" in result
        assert self._content(pg_conn, source_id, "/a.md") == "brand new page"

        # Re-read as the conflict says: the edit then goes through.
        tool.execute_action("wiki_view", path="/a.md")
        assert not tool.execute_action(path="/a.md", **action).startswith("Error")

    def test_a_page_recreated_between_the_tool_read_and_the_write_conflicts(self, pg_wiki, pg_conn, monkeypatch):
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        tool, source_id = pg_wiki
        self._human_edit(pg_conn, source_id, "/a.md", "original")
        tool.execute_action("wiki_view", path="/a.md")
        real_upsert = WikiPagesRepository.upsert

        def upsert_after_a_recreate(self, sid, path, *args, **kwargs):
            # Another run deletes and recreates the page after the tool's own read.
            WikiPagesRepository(pg_conn).delete_by_path(sid, path)
            real_upsert(WikiPagesRepository(pg_conn), sid, path, "brand new page", updated_via="human")
            return real_upsert(self, sid, path, *args, **kwargs)

        monkeypatch.setattr(WikiPagesRepository, "upsert", upsert_after_a_recreate)
        result = tool.execute_action("wiki_create", path="/a.md", content="agent")
        monkeypatch.setattr(WikiPagesRepository, "upsert", real_upsert)

        assert "changed since it was read" in result
        assert self._content(pg_conn, source_id, "/a.md") == "brand new page"

    def test_a_page_deleted_between_the_tool_read_and_the_write_conflicts(self, pg_wiki, pg_conn, monkeypatch):
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        tool, source_id = pg_wiki
        self._human_edit(pg_conn, source_id, "/a.md", "original")
        tool.execute_action("wiki_view", path="/a.md")
        real_upsert = WikiPagesRepository.upsert

        def upsert_after_a_delete(self, sid, path, *args, **kwargs):
            # Another run deletes the page after the tool's own read.
            WikiPagesRepository(pg_conn).delete_by_path(sid, path)
            return real_upsert(self, sid, path, *args, **kwargs)

        monkeypatch.setattr(WikiPagesRepository, "upsert", upsert_after_a_delete)
        result = tool.execute_action("wiki_create", path="/a.md", content="agent")
        monkeypatch.setattr(WikiPagesRepository, "upsert", real_upsert)

        assert "changed since it was read" in result
        assert WikiPagesRepository(pg_conn).get_by_path(source_id, "/a.md") is None

    def test_create_after_the_run_s_own_delete_goes_through(self, pg_wiki, pg_conn):
        tool, source_id = pg_wiki
        self._human_edit(pg_conn, source_id, "/a.md", "one")
        tool.execute_action("wiki_view", path="/a.md")
        tool.execute_action("wiki_delete", path="/a.md")

        assert "Page created" in tool.execute_action("wiki_create", path="/a.md", content="agent")
        assert self._content(pg_conn, source_id, "/a.md") == "agent"

    def test_create_at_the_old_version_after_the_run_s_own_delete_goes_through(self, pg_wiki, pg_conn):
        tool, source_id = pg_wiki
        self._human_edit(pg_conn, source_id, "/a.md", "one")
        tool.execute_action("wiki_view", path="/a.md")
        tool.execute_action("wiki_delete", path="/a.md")

        assert "Page created" in tool.execute_action("wiki_create", path="/a.md", content="agent", version=1)

    def test_insert_after_a_human_edit_conflicts(self, pg_wiki, pg_conn):
        tool, source_id = pg_wiki
        self._human_edit(pg_conn, source_id, "/a.md", "one")
        tool.execute_action("wiki_view", path="/a.md")
        self._human_edit(pg_conn, source_id, "/a.md", "two")

        result = tool.execute_action("wiki_insert", path="/a.md", insert_line=1, insert_text="x")

        assert "changed since it was read" in result
        assert self._content(pg_conn, source_id, "/a.md") == "two"

    def test_a_version_passed_from_an_earlier_turn_is_checked(self, pg_wiki, pg_conn):
        # A new turn loads a fresh tool; the model passes the version its earlier read showed.
        tool, source_id = pg_wiki
        self._human_edit(pg_conn, source_id, "/a.md", "alpha")
        self._human_edit(pg_conn, source_id, "/a.md", "alpha two")

        result = tool.execute_action("wiki_str_replace", path="/a.md", old_str="alpha", new_str="A", version=1)

        assert "changed since it was read" in result
        assert self._content(pg_conn, source_id, "/a.md") == "alpha two"

    def test_the_agent_can_edit_its_own_write_again(self, pg_wiki, pg_conn):
        tool, source_id = pg_wiki
        tool.execute_action("wiki_create", path="/a.md", content="one")

        assert "Page updated" in tool.execute_action("wiki_str_replace", path="/a.md", old_str="one", new_str="two")
        assert "Text inserted" in tool.execute_action("wiki_insert", path="/a.md", insert_line=1, insert_text="x")
        assert self._content(pg_conn, source_id, "/a.md") == "x\ntwo"

    def test_a_read_after_the_conflict_lets_the_edit_through(self, pg_wiki, pg_conn):
        tool, source_id = pg_wiki
        self._human_edit(pg_conn, source_id, "/a.md", "alpha")
        tool.execute_action("wiki_view", path="/a.md")
        self._human_edit(pg_conn, source_id, "/a.md", "alpha two")
        tool.execute_action("wiki_str_replace", path="/a.md", old_str="alpha", new_str="A")

        tool.execute_action("wiki_view", path="/a.md")

        assert "Page updated" in tool.execute_action("wiki_str_replace", path="/a.md", old_str="alpha", new_str="A")
        assert self._content(pg_conn, source_id, "/a.md") == "A two"

    def test_the_write_actions_offer_a_version(self):
        from docsgpt.agents.tools.wiki import WikiTool

        actions = {a["name"]: a for a in WikiTool().get_actions_metadata()}
        for name in ("wiki_create", "wiki_str_replace", "wiki_insert"):
            prop = actions[name]["parameters"]["properties"]["version"]
            assert prop["type"] == "integer"
            assert "version" not in actions[name]["parameters"]["required"]

    def test_a_rename_is_recorded_as_the_agent_s_write(self, pg_wiki, pg_conn):
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        tool, source_id = pg_wiki
        WikiPagesRepository(pg_conn).upsert(source_id, "/old.md", "x", updated_by="human-sub", updated_via="human")

        assert "Renamed" in tool.execute_action("wiki_rename", old_path="/old.md", new_path="/new.md")

        page = WikiPagesRepository(pg_conn).get_by_path(source_id, "/new.md")
        assert page["updated_via"] == "agent"
        assert page["updated_by"] == tool.updated_by


# =====================================================================
# Attribution (D29/D30): each write names its agent, conversation and message
# =====================================================================


def _attributed_tool(source_id, **config):
    from docsgpt.agents.tools.wiki import WikiTool

    return WikiTool({
        "source_id": source_id,
        "source_owner_id": "owner-sub",
        "decoded_token": {"sub": "owner-sub"},
        "user": "owner-sub",
        **config,
    })


@pytest.mark.unit
class TestAttribution:
    def _ids(self, pg_conn):
        from docsgpt.storage.db.repositories.agents import AgentsRepository

        agent = str(AgentsRepository(pg_conn).create("owner-sub", "Support Bot", "published")["id"])
        return {"agent_id": agent, "conversation_id": str(uuid.uuid4()), "message_id": str(uuid.uuid4())}

    def _history(self, pg_conn, source_id, path):
        from docsgpt.storage.db.repositories.wiki_pages import WikiPageRevisionsRepository

        return WikiPageRevisionsRepository(pg_conn).list_for_path(source_id, path)

    def test_an_agent_run_names_its_agent_conversation_and_message(self, pg_wiki, pg_conn):
        _, source_id = pg_wiki
        ids = self._ids(pg_conn)
        tool = _attributed_tool(source_id, **ids)

        assert tool.execute_action("wiki_create", path="/a.md", content="one two") == "Page created: /a.md"
        tool.execute_action("wiki_str_replace", path="/a.md", old_str="two", new_str="three")
        tool.execute_action("wiki_rename", old_path="/a.md", new_path="/b.md")

        # One run's consecutive writes at a path are one revision, holding the last state; the move keeps its
        # own, so the old path's history still finds the page.
        revision, created = self._history(pg_conn, source_id, "/b.md")
        assert (revision["action"], revision["path"], revision["content"]) == ("rename", "/b.md", "one three")
        assert (created["action"], created["path"], created["content"]) == ("create", "/a.md", "one three")
        assert (revision["actor"], revision["channel"]) == ("owner-sub", "agent")
        assert {key: revision[key] for key in ids} == ids
        assert [r["id"] for r in self._history(pg_conn, source_id, "/a.md")] == [revision["id"], created["id"]]

        tool.execute_action("wiki_delete", path="/b.md")
        tombstone = self._history(pg_conn, source_id, "/b.md")[0]
        assert (tombstone["action"], tombstone["channel"], tombstone["agent_id"]) == ("delete", "agent", ids["agent_id"])

    def test_a_widget_edit_is_the_widgets_not_the_owners(self, pg_wiki, pg_conn):
        from sqlalchemy import text

        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        _, source_id = pg_wiki
        pg_conn.execute(text("UPDATE sources SET wiki_outside_edits = true WHERE id = :s"), {"s": source_id})
        ids = self._ids(pg_conn)
        tool = _attributed_tool(source_id, outside_caller=True, channel="widget", **ids)

        assert tool.execute_action("wiki_create", path="/a.md", content="x") == "Page created: /a.md"

        page = WikiPagesRepository(pg_conn).get_by_path(source_id, "/a.md")
        assert (page["updated_via"], page["updated_by"], page["created_by"]) == ("widget", None, None)
        [revision] = self._history(pg_conn, source_id, "/a.md")
        assert (revision["channel"], revision["actor"], revision["agent_id"]) == ("widget", None, ids["agent_id"])

    def test_an_outside_run_with_no_channel_is_an_api_key_edit(self, pg_wiki, pg_conn):
        from sqlalchemy import text

        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        _, source_id = pg_wiki
        pg_conn.execute(text("UPDATE sources SET wiki_outside_edits = true WHERE id = :s"), {"s": source_id})
        tool = _attributed_tool(source_id, outside_caller=True)
        tool.execute_action("wiki_create", path="/a.md", content="x")
        assert WikiPagesRepository(pg_conn).get_by_path(source_id, "/a.md")["updated_via"] == "api_key"

    def test_a_channel_a_tool_cannot_write_through_is_the_agents(self, pg_wiki):
        _, source_id = pg_wiki
        assert _attributed_tool(source_id, channel="human").channel == "agent"
        assert _attributed_tool(source_id, channel="bogus", outside_caller=True).channel == "api_key"

    def test_the_turn_is_read_at_write_time(self, pg_wiki, pg_conn):
        """A tool cached across turns writes each turn's message, refreshed on its config."""
        _, source_id = pg_wiki
        ids = self._ids(pg_conn)
        tool = _attributed_tool(source_id, **ids)
        later = str(uuid.uuid4())
        tool.config["message_id"] = later
        tool.execute_action("wiki_create", path="/a.md", content="x")
        assert self._history(pg_conn, source_id, "/a.md")[0]["message_id"] == later


@pytest.mark.unit
class TestChannelPlumbing:
    def test_add_wiki_tool_carries_the_channel(self):
        from docsgpt.agents.tools.wiki import WIKI_TOOL_ID, add_wiki_tool

        tools_dict = {}
        add_wiki_tool(tools_dict, {
            "source_id": "s1", "source_owner_id": "owner", "user": "owner", "outside_caller": True,
            "channel": "widget",
        })
        assert tools_dict[WIKI_TOOL_ID]["config"]["channel"] == "widget"

    def test_a_resumed_outside_run_writes_as_an_outside_channel(self, monkeypatch):
        from docsgpt.agents.tools.wiki import WIKI_TOOL_ID, apply_resume_caller_rules

        monkeypatch.setattr("docsgpt.agents.tools.wiki.db_readonly", _noop_conn)

        class _Sources:
            def __init__(self, conn):
                pass

            def get_by_id(self, sid):
                return {"id": sid, "wiki_outside_edits": True}

        monkeypatch.setattr("docsgpt.agents.tools.wiki.SourcesRepository", _Sources)
        for saved, expected in (("agent", "api_key"), (None, "api_key"), ("widget", "widget")):
            tools_dict = {WIKI_TOOL_ID: {"actions": [], "config": {"source_id": "s1", "channel": saved}}}
            apply_resume_caller_rules(tools_dict, outside_caller=True, public_link_caller=False)
            assert tools_dict[WIKI_TOOL_ID]["config"]["channel"] == expected, saved


@pytest.mark.unit
class TestBuildConfigChannel:
    def _cfg(self, monkeypatch, agent_config, trace_source, external=False):
        from docsgpt.api.answer.services.stream_processor import StreamProcessor

        class _SrcRepo:
            def __init__(self, conn):
                pass

            def get_any(self, sid, owner):
                return {"id": sid, "config": {"kind": "wiki"}, "wiki_outside_edits": True}

        monkeypatch.setattr("docsgpt.api.answer.services.stream_processor.SourcesRepository", _SrcRepo)
        monkeypatch.setattr("docsgpt.api.answer.services.stream_processor.db_readonly", _noop_conn)
        monkeypatch.setattr(
            "docsgpt.api.answer.services.stream_processor._wiki_write_owner", lambda conn, sid, uid: "owner-x"
        )
        proc = StreamProcessor.__new__(StreamProcessor)
        proc.all_sources = [{"id": "wiki-src"}]
        proc.decoded_token = {"sub": "owner-x"}
        proc.agent_config = agent_config
        proc.trace_source = trace_source
        proc.external_caller = external
        return proc._build_wiki_config()["channel"]

    def test_the_widget_streams_with_the_agents_key(self, monkeypatch):
        assert self._cfg(monkeypatch, {"external_api_caller": True}, "stream") == "widget"

    def test_the_answer_api_and_v1_are_api_key_edits(self, monkeypatch):
        assert self._cfg(monkeypatch, {"external_api_caller": True}, "answer") == "api_key"
        assert self._cfg(monkeypatch, {}, "v1", external=True) == "api_key"

    def test_the_owners_chat_is_the_agent(self, monkeypatch):
        assert self._cfg(monkeypatch, {}, "stream") == "agent"
        assert self._cfg(monkeypatch, {"public_link_caller": True}, "stream") == "agent"


@pytest.mark.unit
def test_the_executor_hands_the_wiki_tool_its_agent_and_turn():
    # The API package first: the tool manager's import of every tool otherwise meets it half-loaded.
    import docsgpt.api.user  # noqa: F401
    from docsgpt.agents.tool_executor import ToolExecutor
    from docsgpt.agents.tools.wiki import WIKI_TOOL_ID, add_wiki_tool

    tools_dict = {}
    add_wiki_tool(tools_dict, {"source_id": "s1", "source_owner_id": "owner", "user": "owner"})
    entry = tools_dict[WIKI_TOOL_ID]
    agent_id = str(uuid.uuid4())
    executor = ToolExecutor(user="owner", agent_id=agent_id)
    executor.conversation_id, executor.message_id = str(uuid.uuid4()), str(uuid.uuid4())

    tool = executor._get_or_load_tool(entry, WIKI_TOOL_ID, "wiki_create")
    assert (tool.config["agent_id"], tool.config["conversation_id"], tool.config["message_id"]) == (
        agent_id, executor.conversation_id, executor.message_id,
    )

    executor.message_id = str(uuid.uuid4())
    assert executor._get_or_load_tool(entry, WIKI_TOOL_ID, "wiki_create").config["message_id"] == executor.message_id


@pytest.mark.unit
class TestAQueueThatIsDown:
    """The write is committed before its task is sent: a send that fails must not report it as failed."""

    def test_a_delete_and_a_rename_are_done(self, wiki_tool, reembed_mock):
        wiki_tool.execute_action("wiki_create", path="/a.md", content="a")
        wiki_tool.execute_action("wiki_create", path="/b.md", content="b")
        reembed_mock.side_effect = ConnectionError("broker unavailable")

        assert "Renamed" in wiki_tool.execute_action("wiki_rename", old_path="/a.md", new_path="/c.md")
        assert wiki_tool.execute_action("wiki_delete", path="/b.md") == "Deleted: /b.md"
        # The rename's embed is still sent after its purge failed to go.
        assert [c.args[1] for c in reembed_mock.call_args_list[-3:]] == ["/a.md", "/c.md", "/b.md"]

    def test_a_write_is_done(self, wiki_tool, reembed_mock):
        # The page stays pending until the reconciler queues its re-embed.
        reembed_mock.side_effect = ConnectionError("broker unavailable")

        assert wiki_tool.execute_action("wiki_create", path="/a.md", content="a") == "Page created: /a.md"
        assert _FakeWikiRepo._store[("src-1", "/a.md")]["content"] == "a"


@pytest.mark.unit
class TestAPurgeClaim:
    """The delete claims the purge as unsent and the send is recorded, so the reconciler can tell the two apart."""

    def test_a_sent_purge_records_its_task(self, pg_wiki, pg_conn, reembed_mock):
        from sqlalchemy import text

        tool, _source_id = pg_wiki
        tool.execute_action("wiki_create", path="/a.md", content="a")
        tool.execute_action("wiki_delete", path="/a.md")

        key = reembed_mock.call_args.kwargs["idempotency_key"]
        task_id = pg_conn.execute(
            text("SELECT task_id FROM task_dedup WHERE idempotency_key = :k"), {"k": key},
        ).scalar()
        assert task_id == reembed_mock.task_ids[-1]

    def test_a_purge_whose_send_failed_stays_unsent(self, pg_wiki, pg_conn, reembed_mock):
        from sqlalchemy import text

        tool, _source_id = pg_wiki
        tool.execute_action("wiki_create", path="/a.md", content="a")
        reembed_mock.side_effect = ConnectionError("broker unavailable")
        assert tool.execute_action("wiki_delete", path="/a.md") == "Deleted: /a.md"

        rows = pg_conn.execute(text("SELECT task_id FROM task_dedup WHERE idempotency_key LIKE 'purge-wiki:%'"))
        assert [row[0] for row in rows] == ["unsent"]

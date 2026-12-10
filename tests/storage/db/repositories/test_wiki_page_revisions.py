"""Wiki page revisions (decisions D29-D31): every write keeps a revision, attributed to who made it and how."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.repositories.wiki_pages import (
    WIKI_REVISIONS_KEPT,
    WikiEdit,
    WikiDeletedCursorGone,
    WikiPageConflict,
    WikiPageRevisionsRepository,
    WikiPagesRepository,
)

HUMAN = WikiEdit(actor="alice", channel="human")


def _source(conn) -> str:
    return str(SourcesRepository(conn).create("wiki", user_id="owner", type="wiki")["id"])


def _agent(conn, name: str = "Support Bot") -> str:
    return str(AgentsRepository(conn).create("owner", name, "published")["id"])


def _history(conn, page_id) -> list[dict]:
    return WikiPageRevisionsRepository(conn).list_for_page(str(page_id))


def _events(conn, event: str) -> list[dict]:
    rows = conn.execute(
        text("SELECT actor_id, metadata FROM auth_events WHERE event = :e ORDER BY id"), {"e": event}
    ).all()
    return [{"actor": row[0], **(row[1] or {})} for row in rows]


class TestEveryWriteKeepsARevision:
    def test_create_then_edit(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        sid = _source(pg_conn)
        page = repo.upsert(sid, "/a.md", "one", title="A", edit=HUMAN)
        repo.upsert(sid, "/a.md", "two", edit=WikiEdit(actor="bob", channel="human"))

        history = _history(pg_conn, page["id"])
        assert [(r["version"], r["action"], r["content"], r["actor"]) for r in history] == [
            (2, "edit", "two", "bob"),
            (1, "create", "one", "alice"),
        ]
        assert history[0]["title"] == "A"
        assert history[0]["channel"] == "human"

    def test_the_page_names_its_creator_and_keeps_it(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        sid = _source(pg_conn)
        repo.upsert(sid, "/a.md", "one", edit=HUMAN)
        page = repo.upsert(sid, "/a.md", "two", edit=WikiEdit(actor="bob", channel="human"))
        assert page["created_by"] == "alice"
        assert page["updated_by"] == "bob"

    def test_an_unchanged_write_keeps_no_revision(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        sid = _source(pg_conn)
        page = repo.upsert(sid, "/a.md", "one", edit=HUMAN)
        repo.upsert(sid, "/a.md", "one", edit=HUMAN)
        assert len(_history(pg_conn, page["id"])) == 1

    def test_the_old_arguments_still_attribute_the_write(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        sid = _source(pg_conn)
        page = repo.upsert(sid, "/a.md", "one", updated_by="alice", updated_via="human")
        [revision] = _history(pg_conn, page["id"])
        assert (revision["actor"], revision["channel"]) == ("alice", "human")

    def test_a_rename_is_a_revision_at_the_new_path(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        sid = _source(pg_conn)
        page = repo.upsert(sid, "/a.md", "one", edit=HUMAN)
        moved = repo.update_path(sid, "/a.md", "/b.md", edit=HUMAN)
        latest = _history(pg_conn, page["id"])[0]
        assert (latest["action"], latest["path"], latest["version"]) == ("rename", "/b.md", moved["version"])

    def test_a_write_is_audited(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        sid = _source(pg_conn)
        page = repo.upsert(sid, "/a.md", "one", edit=HUMAN)
        repo.upsert(sid, "/a.md", "two", edit=HUMAN)
        repo.delete_by_path(sid, "/a.md", edit=HUMAN)
        created = _events(pg_conn, "source.wiki_page_created")
        assert created == [{
            "actor": "alice", "source_id": sid, "page_id": str(page["id"]), "path": "/a.md", "version": 1,
            "channel": "human",
        }]
        assert len(_events(pg_conn, "source.wiki_page_edited")) == 1
        assert _events(pg_conn, "source.wiki_page_deleted")[0]["version"] == 3


class TestTombstones:
    def test_delete_then_restore_from_the_tombstone(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        revisions = WikiPageRevisionsRepository(pg_conn)
        sid = _source(pg_conn)
        page = repo.upsert(sid, "/a.md", "body", title="A", edit=HUMAN)
        repo.upsert(sid, "/a.md", "body v2", edit=HUMAN)

        assert repo.delete_by_path(sid, "/a.md", edit=WikiEdit(actor="bob", channel="human")) == 1
        assert repo.get_by_path(sid, "/a.md") is None
        tombstone = _history(pg_conn, page["id"])[0]
        assert (tombstone["action"], tombstone["version"], tombstone["content"], tombstone["actor"]) == (
            "delete", 3, "body v2", "bob",
        )

        restored = repo.restore(sid, tombstone["id"], HUMAN)
        assert restored["id"] == page["id"]
        assert (restored["path"], restored["content"], restored["title"]) == ("/a.md", "body v2", "A")
        assert restored["version"] == 4
        assert (restored["updated_by"], restored["updated_via"]) == ("alice", "human")
        assert restored["embed_status"] == "pending"
        latest = revisions.list_for_page(str(page["id"]))[0]
        assert (latest["action"], latest["restored_from"], latest["channel"]) == ("restore", tombstone["id"], "human")

    def test_restore_an_older_revision_of_a_live_page(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        sid = _source(pg_conn)
        page = repo.upsert(sid, "/a.md", "one", title="A", edit=HUMAN)
        repo.upsert(sid, "/a.md", "two", title="B", edit=HUMAN)
        second, first = _history(pg_conn, page["id"])

        restored = repo.restore(sid, first["id"], WikiEdit(actor="bob", channel="human"), expected_version=2)
        assert (restored["content"], restored["title"], restored["version"]) == ("one", "A", 3)
        # Restoring what the page already holds writes nothing; a stale version is a conflict.
        assert repo.restore(sid, first["id"], HUMAN)["version"] == 3
        with pytest.raises(WikiPageConflict):
            repo.restore(sid, second["id"], HUMAN, expected_version=2)

    def test_a_deleted_page_whose_path_was_taken_is_not_restored_over_the_new_one(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        sid = _source(pg_conn)
        page = repo.upsert(sid, "/a.md", "old", edit=HUMAN)
        repo.delete_by_path(sid, "/a.md", edit=HUMAN)
        repo.upsert(sid, "/a.md", "new", edit=HUMAN)
        tombstone = _history(pg_conn, page["id"])[0]
        with pytest.raises(WikiPageConflict):
            repo.restore(sid, tombstone["id"], HUMAN)
        assert repo.get_by_path(sid, "/a.md")["content"] == "new"

    def test_a_stale_deleted_view_restore_does_not_overwrite_a_page_brought_back_and_edited(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        sid = _source(pg_conn)
        page = repo.upsert(sid, "/a.md", "old", edit=HUMAN)
        repo.delete_by_path(sid, "/a.md", edit=HUMAN)
        tombstone = _history(pg_conn, page["id"])[0]
        # Someone else restores the page and edits it; this reader still sees it deleted.
        repo.restore(sid, tombstone["id"], HUMAN)
        repo.upsert(sid, "/a.md", "later edit", edit=HUMAN)
        with pytest.raises(WikiPageConflict):
            repo.restore(sid, tombstone["id"], HUMAN, expected_version=0)
        assert repo.get_by_path(sid, "/a.md")["content"] == "later edit"

    def test_a_deleted_page_restores_with_expected_version_zero(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        sid = _source(pg_conn)
        page = repo.upsert(sid, "/a.md", "old", edit=HUMAN)
        repo.delete_by_path(sid, "/a.md", edit=HUMAN)
        tombstone = _history(pg_conn, page["id"])[0]
        restored = repo.restore(sid, tombstone["id"], HUMAN, expected_version=0)
        assert (restored["id"], restored["content"]) == (page["id"], "old")

    def test_the_deleted_pages_list_pages_with_an_offset(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        revisions = WikiPageRevisionsRepository(pg_conn)
        sid = _source(pg_conn)
        for n in range(3):
            repo.upsert(sid, f"/p{n}.md", str(n), edit=HUMAN)
            repo.delete_by_path(sid, f"/p{n}.md", edit=HUMAN)
        first = revisions.list_deleted(sid, limit=2)
        rest = revisions.list_deleted(sid, limit=2, offset=2)
        assert len(first) == 2 and len(rest) == 1
        assert {r["path"] for r in first + rest} == {"/p0.md", "/p1.md", "/p2.md"}

    def test_the_deleted_pages_list_pages_after_a_tombstone(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        revisions = WikiPageRevisionsRepository(pg_conn)
        sid = _source(pg_conn)
        for n in range(3):
            repo.upsert(sid, f"/p{n}.md", str(n), edit=HUMAN)
            repo.delete_by_path(sid, f"/p{n}.md", edit=HUMAN)
        everything = revisions.list_deleted(sid)
        first = revisions.list_deleted(sid, limit=2)
        rest = revisions.list_deleted(sid, limit=2, after=first[-1]["id"])
        assert [r["id"] for r in first + rest] == [r["id"] for r in everything]
        assert len(everything) == 3

    def test_a_cursor_whose_tombstone_was_pruned_is_an_error_not_the_end_of_the_list(self, pg_conn, monkeypatch):
        import docsgpt.storage.db.repositories.wiki_pages as wiki_pages

        monkeypatch.setattr(wiki_pages, "WIKI_REVISIONS_KEPT", 2)
        repo = WikiPagesRepository(pg_conn)
        revisions = WikiPageRevisionsRepository(pg_conn)
        sid = _source(pg_conn)
        for n in range(3):
            repo.upsert(sid, f"/p{n}.md", str(n), edit=HUMAN)
            repo.delete_by_path(sid, f"/p{n}.md", edit=HUMAN)
        [cursor] = revisions.list_deleted(sid, limit=1)
        # The page is brought back and edited until its tombstone is pruned from its history.
        restored = repo.restore(sid, cursor["id"], HUMAN, expected_version=0)
        for n in range(2):
            repo.upsert(sid, restored["path"], f"edit {n}", edit=HUMAN)
        assert revisions.get(sid, cursor["id"]) is None

        with pytest.raises(WikiDeletedCursorGone):
            revisions.list_deleted(sid, limit=1, after=cursor["id"])

    def test_the_deleted_pages_list_pages_one_at_a_time_through_tombstones_made_at_one_instant(self, pg_conn):
        """Three tombstones share ``created_at`` (one transaction) and ``version``, so the id alone orders them;
        two others are older, one of them a version further on."""
        repo = WikiPagesRepository(pg_conn)
        revisions = WikiPageRevisionsRepository(pg_conn)
        sid = _source(pg_conn)
        for n in range(5):
            repo.upsert(sid, f"/p{n}.md", str(n), edit=HUMAN)
            if n == 0:
                repo.upsert(sid, "/p0.md", "0 again", edit=HUMAN)
            repo.delete_by_path(sid, f"/p{n}.md", edit=HUMAN)
        pg_conn.execute(text(
            "UPDATE wiki_page_revisions SET created_at = created_at - CASE path WHEN '/p0.md' THEN interval '10 min' "
            "ELSE interval '5 min' END WHERE source_id = CAST(:sid AS uuid) AND path IN ('/p0.md', '/p1.md')"
        ), {"sid": sid})
        everything = revisions.list_deleted(sid)
        assert [r["path"] for r in everything[3:]] == ["/p1.md", "/p0.md"]
        assert len({(r["created_at"], r["version"]) for r in everything[:3]}) == 1
        paged = revisions.list_deleted(sid, limit=1)
        while True:
            more = revisions.list_deleted(sid, limit=1, after=paged[-1]["id"])
            if not more:
                break
            paged += more
        assert [r["id"] for r in paged] == [r["id"] for r in everything]
        assert len(everything) == 5

    def test_a_cursor_pruned_after_it_is_checked_still_lists_the_tombstones_after_it(self, pg_conn):
        """The cursor is read once: a prune committed between the check and the listing does not empty the list."""
        repo = WikiPagesRepository(pg_conn)
        revisions = WikiPageRevisionsRepository(pg_conn)
        sid = _source(pg_conn)
        for n in range(3):
            repo.upsert(sid, f"/p{n}.md", str(n), edit=HUMAN)
            repo.delete_by_path(sid, f"/p{n}.md", edit=HUMAN)
        everything = revisions.list_deleted(sid)
        cursor = everything[0]

        class _PrunedAfterTheFirstStatement:
            def __init__(self, conn):
                self._conn, self._statements = conn, 0

            def execute(self, *args, **kwargs):
                result = self._conn.execute(*args, **kwargs)
                self._statements += 1
                if self._statements == 1:
                    self._conn.execute(
                        text("DELETE FROM wiki_page_revisions WHERE id = CAST(:id AS uuid)"), {"id": cursor["id"]},
                    )
                return result

        revisions._conn = _PrunedAfterTheFirstStatement(pg_conn)
        rest = revisions.list_deleted(sid, limit=10, after=cursor["id"])

        assert [r["id"] for r in rest] == [r["id"] for r in everything[1:]]

    def test_a_cursor_of_another_wiki_or_no_revision_is_an_error(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        revisions = WikiPageRevisionsRepository(pg_conn)
        sid, other = _source(pg_conn), _source(pg_conn)
        repo.upsert(other, "/a.md", "theirs", edit=HUMAN)
        repo.delete_by_path(other, "/a.md", edit=HUMAN)
        [theirs] = revisions.list_deleted(other)
        for after in (theirs["id"], str(uuid.uuid4()), "not-an-id"):
            with pytest.raises(WikiDeletedCursorGone):
                revisions.list_deleted(sid, after=after)

    def test_another_wikis_revision_is_not_restored(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        sid, other = _source(pg_conn), _source(pg_conn)
        page = repo.upsert(other, "/a.md", "theirs", edit=HUMAN)
        [revision] = _history(pg_conn, page["id"])
        assert WikiPageRevisionsRepository(pg_conn).get(sid, revision["id"]) is None
        with pytest.raises(LookupError):
            repo.restore(sid, revision["id"], HUMAN)

    def test_a_folder_delete_leaves_a_tombstone_per_page(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        sid = _source(pg_conn)
        a = repo.upsert(sid, "/docs/a.md", "a", edit=HUMAN)
        b = repo.upsert(sid, "/docs/b.md", "b", edit=HUMAN)
        assert repo.delete_by_prefix(sid, "/docs/", edit=HUMAN) == 2
        for page in (a, b):
            assert _history(pg_conn, page["id"])[0]["action"] == "delete"

    def test_the_deleted_pages_history_is_found_by_its_path(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        sid = _source(pg_conn)
        page = repo.upsert(sid, "/a.md", "a", edit=HUMAN)
        repo.delete_by_path(sid, "/a.md", edit=HUMAN)
        listed = WikiPageRevisionsRepository(pg_conn).list_for_path(sid, "/a.md")
        assert {r["page_id"] for r in listed} == {str(page["id"])}
        assert [r["action"] for r in listed] == ["delete", "create"]


class TestAttribution:
    def test_a_widget_edit_names_the_agent_and_the_widget_not_the_owner(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        sid = _source(pg_conn)
        agent = _agent(pg_conn)
        conversation, message = str(uuid.uuid4()), str(uuid.uuid4())
        page = repo.upsert(sid, "/a.md", "one", edit=WikiEdit(
            actor=None, channel="widget", agent_id=agent, conversation_id=conversation, message_id=message,
        ))
        assert (page["updated_by"], page["updated_via"], page["created_by"]) == (None, "widget", None)
        [revision] = _history(pg_conn, page["id"])
        assert (revision["channel"], revision["agent_id"], revision["conversation_id"], revision["message_id"]) == (
            "widget", agent, conversation, message,
        )
        assert WikiPageRevisionsRepository(pg_conn).last_agents([str(page["id"])]) == {
            str(page["id"]): {"id": agent, "name": "Support Bot"},
        }
        assert _events(pg_conn, "source.wiki_page_created")[0]["actor"] == "system:api_key"

    def test_an_agent_id_that_is_no_uuid_is_dropped(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        sid = _source(pg_conn)
        page = repo.upsert(sid, "/a.md", "one", edit=WikiEdit(actor="alice", channel="agent", agent_id="legacy-id"))
        assert _history(pg_conn, page["id"])[0]["agent_id"] is None

    def test_origin_documents_are_kept_on_the_page(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        sid = _source(pg_conn)
        origin = [{"source_id": sid, "doc_id": str(uuid.uuid4()), "url": "https://x.test/a"}]
        page = repo.upsert(
            sid, "/a.md", "one", edit=WikiEdit(actor="alice", channel="conversion"), origin_documents=origin,
        )
        assert page["origin_documents"] == origin
        assert page["updated_via"] == "conversion"


class TestCollapse:
    def _agent_edit(self, conversation: str, message: str = "", actor: str = "alice", agent=None) -> WikiEdit:
        return WikiEdit(
            actor=actor, channel="agent", agent_id=agent, conversation_id=conversation,
            message_id=message or str(uuid.uuid4()),
        )

    def test_one_conversations_consecutive_agent_edits_are_one_revision(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        sid = _source(pg_conn)
        page = repo.upsert(sid, "/a.md", "human text", edit=HUMAN)
        run = str(uuid.uuid4())
        last_message = str(uuid.uuid4())
        for n in range(5):
            repo.upsert(sid, "/a.md", f"agent text {n}", edit=self._agent_edit(run))
        repo.upsert(sid, "/a.md", "agent text final", edit=self._agent_edit(run, last_message))

        history = _history(pg_conn, page["id"])
        assert [(r["action"], r["content"]) for r in history] == [
            ("edit", "agent text final"),
            ("create", "human text"),
        ]
        assert history[0]["version"] == 7
        assert history[0]["message_id"] == last_message

    def test_another_conversation_or_writer_starts_a_new_revision(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        sid = _source(pg_conn)
        page = repo.upsert(sid, "/a.md", "0", edit=HUMAN)
        run, other_run = str(uuid.uuid4()), str(uuid.uuid4())
        repo.upsert(sid, "/a.md", "1", edit=self._agent_edit(run))
        repo.upsert(sid, "/a.md", "2", edit=self._agent_edit(other_run))
        repo.upsert(sid, "/a.md", "3", edit=self._agent_edit(other_run, actor="bob"))
        repo.upsert(sid, "/a.md", "4", edit=HUMAN)
        repo.upsert(sid, "/a.md", "5", edit=self._agent_edit(other_run, actor="bob"))
        assert [r["content"] for r in _history(pg_conn, page["id"])] == ["5", "4", "3", "2", "1", "0"]

    def test_human_edits_never_collapse(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        sid = _source(pg_conn)
        page = repo.upsert(sid, "/a.md", "0", edit=HUMAN)
        repo.upsert(sid, "/a.md", "1", edit=HUMAN)
        assert len(_history(pg_conn, page["id"])) == 2

    def test_a_delete_is_never_folded_into_the_edits_before_it(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        sid = _source(pg_conn)
        run = str(uuid.uuid4())
        page = repo.upsert(sid, "/a.md", "0", edit=self._agent_edit(run))
        repo.upsert(sid, "/a.md", "1", edit=self._agent_edit(run))
        repo.delete_by_path(sid, "/a.md", edit=self._agent_edit(run))
        assert [r["action"] for r in _history(pg_conn, page["id"])] == ["delete", "create"]

    def test_a_run_that_renames_a_page_keeps_its_old_path_in_the_history(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        sid = _source(pg_conn)
        run = str(uuid.uuid4())
        page = repo.upsert(sid, "/draft.md", "0", edit=self._agent_edit(run))
        repo.update_path(sid, "/draft.md", "/final.md", edit=self._agent_edit(run))
        repo.upsert(sid, "/final.md", "1", edit=self._agent_edit(run))
        repo.upsert(sid, "/final.md", "2", edit=self._agent_edit(run))

        revisions = WikiPageRevisionsRepository(pg_conn)
        assert [r["page_id"] for r in revisions.list_for_path(sid, "/draft.md")] != []
        # The run's edits after the move still fold into one revision at the new path.
        assert [(r["path"], r["action"], r["content"]) for r in _history(pg_conn, page["id"])] == [
            ("/final.md", "rename", "2"),
            ("/draft.md", "create", "0"),
        ]


def test_a_page_keeps_its_last_50_revisions(pg_conn):
    repo = WikiPagesRepository(pg_conn)
    sid = _source(pg_conn)
    page = repo.upsert(sid, "/a.md", "0", edit=HUMAN)
    for n in range(1, WIKI_REVISIONS_KEPT + 5):
        repo.upsert(sid, "/a.md", str(n), edit=HUMAN)
    history = _history(pg_conn, page["id"])
    assert WIKI_REVISIONS_KEPT == 50
    assert len(history) == 50
    assert history[0]["content"] == str(WIKI_REVISIONS_KEPT + 4)
    assert history[-1]["content"] == "5"


class TestRestoreKeepsThePage:
    def test_restoring_a_deleted_page_keeps_its_creator_and_origin_documents(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        sid = _source(pg_conn)
        origin = [{"source_id": sid, "doc_id": str(uuid.uuid4()), "path": "a.md"}]
        page = repo.upsert(
            sid, "/a.md", "body", edit=WikiEdit(actor="alice", channel="conversion"), origin_documents=origin,
        )
        repo.delete_by_path(sid, "/a.md", edit=WikiEdit(actor="bob", channel="human"))
        tombstone = _history(pg_conn, page["id"])[0]

        restored = repo.restore(sid, tombstone["id"], WikiEdit(actor="bob", channel="human"))

        assert (restored["created_by"], restored["origin_documents"]) == ("alice", origin)
        assert (restored["updated_by"], _history(pg_conn, page["id"])[0]["actor"]) == ("bob", "bob")

    def test_a_restore_writes_the_page_it_read_not_the_one_now_at_its_old_path(self, pg_conn, monkeypatch):
        repo = WikiPagesRepository(pg_conn)
        sid = _source(pg_conn)
        page = repo.upsert(sid, "/a.md", "p one", edit=HUMAN)
        repo.upsert(sid, "/a.md", "p two", edit=HUMAN)
        first = _history(pg_conn, page["id"])[-1]
        stale = repo.get_by_id(sid, str(page["id"]))
        # Between the restore's read and its write, P moves to /b.md and Q takes /a.md.
        repo.update_path(sid, "/a.md", "/b.md", edit=HUMAN)
        other = repo.upsert(sid, "/a.md", "q body", edit=HUMAN)
        monkeypatch.setattr(WikiPagesRepository, "get_by_id", lambda self, source_id, page_id, **kwargs: dict(stale))

        with pytest.raises(WikiPageConflict):
            repo.restore(sid, first["id"], WikiEdit(actor="bob", channel="human"))
        monkeypatch.undo()

        assert repo.get_by_id(sid, str(other["id"]))["content"] == "q body"
        assert repo.get_by_id(sid, str(page["id"]))["content"] == "p two"

    def test_a_restore_without_a_version_writes_the_page_where_it_is_now(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        sid = _source(pg_conn)
        page = repo.upsert(sid, "/a.md", "p one", edit=HUMAN)
        repo.upsert(sid, "/a.md", "p two", edit=HUMAN)
        first = _history(pg_conn, page["id"])[-1]
        repo.update_path(sid, "/a.md", "/b.md", edit=HUMAN)
        other = repo.upsert(sid, "/a.md", "q body", edit=HUMAN)

        restored = repo.restore(sid, first["id"], WikiEdit(actor="bob", channel="human"))

        assert (restored["id"], restored["path"], restored["content"]) == (page["id"], "/b.md", "p one")
        assert repo.get_by_id(sid, str(other["id"]))["content"] == "q body"

    def test_a_stale_restore_is_a_conflict_even_when_the_page_already_reads_as_the_revision(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        sid = _source(pg_conn)
        page = repo.upsert(sid, "/a.md", "one", edit=HUMAN)
        repo.upsert(sid, "/a.md", "two", edit=HUMAN)
        repo.upsert(sid, "/a.md", "three", edit=HUMAN)
        repo.upsert(sid, "/a.md", "one", edit=HUMAN)
        first = _history(pg_conn, page["id"])[-1]

        with pytest.raises(WikiPageConflict):
            repo.restore(sid, first["id"], WikiEdit(actor="bob", channel="human"), expected_version=2)

        # At the version read, the same restore changes nothing and keeps no revision.
        unchanged = repo.restore(sid, first["id"], WikiEdit(actor="bob", channel="human"), expected_version=4)
        assert (unchanged["version"], len(_history(pg_conn, page["id"]))) == (4, 4)

    def test_a_stale_versioned_write_of_the_same_text_is_a_conflict(self, pg_conn):
        repo = WikiPagesRepository(pg_conn)
        sid = _source(pg_conn)
        page = repo.upsert(sid, "/a.md", "one", edit=HUMAN)
        repo.upsert(sid, "/a.md", "one more", edit=HUMAN)

        with pytest.raises(WikiPageConflict):
            repo.upsert(sid, "/a.md", "one more", expected_version=1, edit=HUMAN)
        with pytest.raises(WikiPageConflict):
            repo.upsert(sid, "/a.md", "one more", expected_version=2, expected_id=str(uuid.uuid4()), edit=HUMAN)
        assert repo.upsert(sid, "/a.md", "one more", expected_version=2, edit=HUMAN)["version"] == 2
        assert repo.get_by_id(sid, str(page["id"]))["version"] == 2

    def test_a_restore_that_races_another_for_the_next_version_is_a_conflict(self, pg_conn, monkeypatch):
        """Another restore and a delete took the version this one read: a conflict, not a database error."""
        repo = WikiPagesRepository(pg_conn)
        sid = _source(pg_conn)
        page = repo.upsert(sid, "/a.md", "body", edit=HUMAN)
        repo.delete_by_path(sid, "/a.md", edit=HUMAN)
        tombstone = _history(pg_conn, page["id"])[0]
        restored = repo.restore(sid, tombstone["id"], HUMAN)
        repo.delete_by_path(sid, "/a.md", edit=HUMAN)
        # This restore read the history before the other restore and the delete were written.
        monkeypatch.setattr(WikiPageRevisionsRepository, "last_version", lambda self, page_id: tombstone["version"])

        with pytest.raises(WikiPageConflict):
            repo.restore(sid, tombstone["id"], WikiEdit(actor="bob", channel="human"))
        monkeypatch.undo()

        # The transaction is still usable, the page still deleted, and each stored version unique.
        assert repo.get_by_id(sid, str(page["id"])) is None
        versions = [r["version"] for r in _history(pg_conn, page["id"])]
        assert len(versions) == len(set(versions)) and restored["version"] in versions

    def test_a_restore_that_read_the_history_before_later_writes_is_a_conflict(self, pg_conn, monkeypatch):
        """A restore that read the history before another restore, folded agent edits and a delete is a conflict.

        The folded edits leave the version after the one read free, so without a second look the page
        would be made at a version below its newest tombstone and its next edit would collide.
        """
        repo = WikiPagesRepository(pg_conn)
        sid = _source(pg_conn)
        page = repo.upsert(sid, "/a.md", "body", edit=HUMAN)
        repo.delete_by_path(sid, "/a.md", edit=HUMAN)
        tombstone = _history(pg_conn, page["id"])[0]
        repo.restore(sid, tombstone["id"], HUMAN)
        run = str(uuid.uuid4())
        for n in range(2):
            agent = WikiEdit(actor="alice", channel="agent", conversation_id=run, message_id=str(uuid.uuid4()))
            repo.upsert(sid, "/a.md", f"agent {n}", edit=agent)
        repo.delete_by_path(sid, "/a.md", edit=HUMAN)
        real = WikiPageRevisionsRepository.last_version
        reads = []

        def stale_first_read(self, page_id):
            reads.append(page_id)
            return 3 if len(reads) == 1 else real(self, page_id)

        monkeypatch.setattr(WikiPageRevisionsRepository, "last_version", stale_first_read)
        with pytest.raises(WikiPageConflict):
            repo.restore(sid, tombstone["id"], WikiEdit(actor="bob", channel="human"))
        monkeypatch.undo()

        assert repo.get_by_id(sid, str(page["id"])) is None
        restored = repo.restore(sid, tombstone["id"], HUMAN)
        assert restored["version"] == 7
        assert repo.upsert(sid, "/a.md", "next", edit=HUMAN)["version"] == 8

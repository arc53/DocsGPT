"""Tests for ``docsgpt.worker.convert_source_to_wiki_worker``.

The worker reassembles wiki pages from a source's existing vector-store
chunks (grouped by ``metadata.source``) into a new wiki source, a copy beside
the original, and enqueues a per-page re-embed. The original keeps its chunks,
graph and sync.
``VectorCreator.create_vectorstore`` and the re-embed task are mocked so no
real store access or embeddings run; the ``sources`` / ``wiki_pages`` rows
are real so the assertions read them back.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository, wiki_reembed_key


def _seed_source(pg_conn, config=None, file_path=""):
    src = SourcesRepository(pg_conn).create(
        "doc-set",
        user_id="alice",
        type="crawler",
        file_path=file_path,
        config=config or {},
        directory_structure={"a.md": {"type": "text/markdown", "size_bytes": 1}},
    )
    return str(src["id"])


def _chunk(text, source=None, doc_id="d", **extra_meta):
    metadata = dict(extra_meta)
    if source is not None:
        metadata["source"] = source
    return {"doc_id": doc_id, "text": text, "metadata": metadata}


def _patch_store(monkeypatch, chunks):
    store = MagicMock(name="vectorstore")
    store.get_chunks.return_value = chunks
    monkeypatch.setattr(
        "docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore",
        lambda *a, **kw: store,
    )
    return store


def _patch_reembed(monkeypatch):
    delay = MagicMock(name="reembed_delay")
    monkeypatch.setattr("docsgpt.api.user.tasks.reembed_wiki_page.delay", delay)
    return delay


def _embed_copy(monkeypatch, task_self, pg_conn, copy_id, owner="alice", fail=()):
    """Run the copy's queued page re-embeds, the pages in ``fail`` raising; the agents move on the last one."""
    from docsgpt import worker
    from docsgpt.parser.schema.base import Document

    chunker = MagicMock(name="chunker")
    chunker.chunk.return_value = [Document(text="c1")]
    monkeypatch.setattr(
        "docsgpt.worker.ChunkerCreator.create_chunker", staticmethod(lambda *a, **kw: chunker),
    )
    for page in WikiPagesRepository(pg_conn).list_for_source(copy_id):
        if page["path"] in fail:
            with monkeypatch.context() as failing, pytest.raises(RuntimeError):
                failing.setattr("docsgpt.worker._add_wiki_page_chunks", MagicMock(side_effect=RuntimeError("down")))
                worker.reembed_wiki_page_worker(task_self, copy_id, page["path"], page["content_hash"], owner)
            continue
        worker.reembed_wiki_page_worker(task_self, copy_id, page["path"], page["content_hash"], owner)


def _pages(pg_conn, result):
    """The copy's pages, by path."""
    return {p["path"]: p for p in WikiPagesRepository(pg_conn).list_for_source(result["source_id"])}


def _move_pending(pg_conn, copy_id, owner="alice"):
    """The copy's pending agent move, or ``None`` once it is made."""
    from docsgpt.storage.db.source_record import SourceOperationalState

    copy = SourcesRepository(pg_conn).get_any(copy_id, owner)
    return SourceOperationalState.parse(copy["metadata"]).agents_move_pending


@pytest.mark.unit
class TestConvertSourceToWikiWorker:
    def test_two_pages_reassembled_from_chunks(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker

        source_id = _seed_source(pg_conn)
        _patch_store(
            monkeypatch,
            [
                _chunk("guide part one.", source="guide.md", doc_id="g1"),
                _chunk("guide part two.", source="guide.md", doc_id="g2"),
                _chunk("intro body.", source="notes/intro.md", doc_id="i1"),
            ],
        )
        delay = _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice")

        assert result["status"] == "converted"
        assert result["pages_created"] == 2
        copy_id = result["source_id"]
        assert copy_id != source_id

        by_path = _pages(pg_conn, result)
        assert set(by_path) == {"/guide.md", "/notes/intro.md"}
        assert by_path["/guide.md"]["content"] == "guide part one.\n\nguide part two."
        assert by_path["/guide.md"]["title"] == "guide.md"
        assert by_path["/notes/intro.md"]["content"] == "intro body."
        assert by_path["/notes/intro.md"]["title"] == "intro.md"
        # The original holds no pages: it stays the source it was.
        assert WikiPagesRepository(pg_conn).list_for_source(source_id) == []

        assert delay.call_count == 2
        paths = {c.args[1] for c in delay.call_args_list}
        assert paths == {"/guide.md", "/notes/intro.md"}
        for call in delay.call_args_list:
            assert call.args[0] == copy_id
            assert call.kwargs["user"] == "alice"
            page = by_path[call.args[1]]
            assert call.kwargs["idempotency_key"] == (
                f"reembed-wiki:{page['id']}:{page['version']}:{page['path']}"
            )

    def test_original_keeps_its_chunks_config_and_sync(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker

        repo = SourcesRepository(pg_conn)
        source_id = _seed_source(pg_conn, config={"retrieval": {"chunks": 4}})
        repo.update(source_id, "alice", {"sync_frequency": "weekly"})
        before = repo.get_any(source_id, "alice")
        store = _patch_store(
            monkeypatch,
            [
                _chunk("guide part one.", source="guide.md", doc_id="g1"),
                _chunk("bad", source="../evil.md", doc_id="evil"),
            ],
        )
        _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice")

        assert result["status"] == "converted"
        store.delete_chunks.assert_not_called()
        store.delete_chunk.assert_not_called()
        after = repo.get_any(source_id, "alice")
        assert after["config"] == before["config"]
        assert after["sync_frequency"] == "weekly"
        assert after["directory_structure"] == before["directory_structure"]

    def test_copy_is_a_wiki_filed_at_the_root(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker
        from docsgpt.storage.db.repositories.folders import FolderItemsRepository, FoldersRepository
        from docsgpt.storage.db.source_config import SourceConfig

        source_id = _seed_source(
            pg_conn, config={"retrieval": {"chunks": 4, "score_threshold": 0.4}},
        )
        folder = FoldersRepository(pg_conn).create("alice", "Docs", resource_type="source")
        FolderItemsRepository(pg_conn).file("alice", "source", source_id, str(folder["id"]))
        _patch_store(monkeypatch, [_chunk("body.", source="guide.md", doc_id="g1")])
        _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice", actor_id="alice")

        copy = SourcesRepository(pg_conn).get_any(result["source_id"], "alice")
        assert copy["name"] == "doc-set (wiki)"
        assert copy["type"] == "wiki"
        assert copy["sync_frequency"] == "never"
        cfg = SourceConfig.parse(copy["config"])
        assert cfg.kind == "wiki"
        assert cfg.retrieval.exposure == "agentic_tool"
        # The original's settings carry over.
        assert cfg.retrieval.chunks == 4
        assert cfg.retrieval.score_threshold == 0.4
        # The tree keys a page by its path without the leading slash.
        assert set(copy["directory_structure"]) == {"guide.md"}
        assert copy["directory_structure"]["guide.md"]["type"] == "text/markdown"
        # Filed at the root: an agent fed by the original's folder would read the copy as soon as it commits.
        assert FolderItemsRepository(pg_conn).filing("alice", "source", result["source_id"]) is None
        assert FolderItemsRepository(pg_conn).filing("alice", "source", source_id) == str(folder["id"])

    def test_copy_of_a_graph_source_has_graph_off(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker
        from docsgpt.storage.db.source_config import SourceConfig

        graph_config = SourceConfig().graph_enabled()
        source_id = _seed_source(pg_conn, config=graph_config)
        _patch_store(monkeypatch, [_chunk("body.", source="guide.md", doc_id="g1")])
        _patch_reembed(monkeypatch)
        reset = MagicMock(name="delete_by_source")
        monkeypatch.setattr("docsgpt.graphrag.store.GraphStore.delete_by_source", reset)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice")

        copy = SourcesRepository(pg_conn).get_any(result["source_id"], "alice")
        cfg = SourceConfig.parse(copy["config"])
        assert cfg.kind == "wiki"
        assert cfg.retrieval.retriever == "classic"
        original = SourcesRepository(pg_conn).get_any(source_id, "alice")
        assert SourceConfig.parse(original["config"]).kind == "graphrag"
        reset.assert_not_called()

    def test_retry_reuses_the_copy(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        # A redelivered task carries the same copy id: one copy, not two.
        from docsgpt import worker

        source_id = _seed_source(pg_conn)
        _patch_store(monkeypatch, [_chunk("body.", source="guide.md", doc_id="g1")])
        _patch_reembed(monkeypatch)
        copy_id = "11111111-2222-3333-4444-555555555555"

        first = worker.convert_source_to_wiki_worker(task_self, source_id, "alice", copy_id=copy_id)
        second = worker.convert_source_to_wiki_worker(task_self, source_id, "alice", copy_id=copy_id)

        assert first["source_id"] == second["source_id"] == copy_id
        names = [s["name"] for s in SourcesRepository(pg_conn).list_for_user("alice")]
        assert names.count("doc-set (wiki)") == 1

    def test_retry_keeps_edits_made_to_the_copy(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        # The copy and its pages commit together, so a redelivered task that
        # finds the copy adds nothing: a page deleted meanwhile stays deleted.
        # It queues only the pages still waiting to embed.
        from docsgpt import worker

        source_id = _seed_source(pg_conn)
        _patch_store(
            monkeypatch,
            [_chunk("one.", source="a.md", doc_id="a1"), _chunk("two.", source="b.md", doc_id="b1")],
        )
        delay = _patch_reembed(monkeypatch)
        copy_id = "11111111-2222-3333-4444-666666666666"
        worker.convert_source_to_wiki_worker(task_self, source_id, "alice", copy_id=copy_id)
        pages = WikiPagesRepository(pg_conn)
        pages.upsert(copy_id, "/a.md", "USER EDIT", updated_by="alice", updated_via="human")
        pages.set_embed_status(copy_id, "/a.md", "embedded")
        pages.delete_by_path(copy_id, "/b.md")
        delay.reset_mock()

        second = worker.convert_source_to_wiki_worker(task_self, source_id, "alice", copy_id=copy_id)

        assert pages.get_by_path(copy_id, "/a.md")["content"] == "USER EDIT"
        assert pages.get_by_path(copy_id, "/b.md") is None
        delay.assert_not_called()
        assert second["pages_created"] == 1

    def test_retry_keeps_a_page_renamed_in_the_copy(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        # A page renamed meanwhile is not made again at its old path.
        from docsgpt import worker

        source_id = _seed_source(pg_conn)
        _patch_store(
            monkeypatch,
            [_chunk("one.", source="a.md", doc_id="a1"), _chunk("two.", source="b.md", doc_id="b1")],
        )
        delay = _patch_reembed(monkeypatch)
        copy_id = "11111111-2222-3333-4444-888888888888"
        worker.convert_source_to_wiki_worker(task_self, source_id, "alice", copy_id=copy_id)
        pages = WikiPagesRepository(pg_conn)
        pages.set_embed_status(copy_id, "/a.md", "embedded")
        renamed = pages.update_path(copy_id, "/b.md", "/c.md", updated_by="alice", updated_via="agent")
        delay.reset_mock()

        worker.convert_source_to_wiki_worker(task_self, source_id, "alice", copy_id=copy_id)

        assert set(_pages(pg_conn, {"source_id": copy_id})) == {"/a.md", "/c.md"}
        # The renamed page still waits to embed: it is queued at its new path.
        assert [c.args[1] for c in delay.call_args_list] == ["/c.md"]
        assert delay.call_args.kwargs["idempotency_key"] == wiki_reembed_key(renamed)

    def test_retry_queues_the_pages_still_pending(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker

        source_id = _seed_source(pg_conn)
        _patch_store(monkeypatch, [_chunk("one.", source="a.md", doc_id="a1")])
        delay = _patch_reembed(monkeypatch)
        copy_id = "11111111-2222-3333-4444-777777777777"
        worker.convert_source_to_wiki_worker(task_self, source_id, "alice", copy_id=copy_id)
        page = WikiPagesRepository(pg_conn).get_by_path(copy_id, "/a.md")
        delay.reset_mock()

        worker.convert_source_to_wiki_worker(task_self, source_id, "alice", copy_id=copy_id)

        assert [c.args[1] for c in delay.call_args_list] == ["/a.md"]
        assert delay.call_args.kwargs["idempotency_key"] == wiki_reembed_key(page)
        assert WikiPagesRepository(pg_conn).get_by_path(copy_id, "/a.md")["version"] == page["version"]

    @staticmethod
    def _copy_left_pending(pg_conn, task_self, monkeypatch, copy_id):
        """A first run that commits the copy, then fails to queue its pages; returns the source, store and delay."""
        from docsgpt import worker

        source_id = _seed_source(pg_conn)
        store = _patch_store(monkeypatch, [_chunk("one.", source="a.md", doc_id="a1")])
        delay = _patch_reembed(monkeypatch)
        delay.side_effect = RuntimeError("broker down")
        with pytest.raises(RuntimeError):
            worker.convert_source_to_wiki_worker(task_self, source_id, "alice", copy_id=copy_id)
        assert WikiPagesRepository(pg_conn).get_by_path(copy_id, "/a.md")["embed_status"] == "pending"
        delay.side_effect = None
        delay.reset_mock()
        return source_id, store, delay

    def test_retry_queues_the_copy_s_pages_after_the_original_lost_its_chunks(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker

        copy_id = "11111111-2222-3333-4444-888888888888"
        source_id, store, delay = self._copy_left_pending(pg_conn, task_self, monkeypatch, copy_id)
        store.get_chunks.return_value = []

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice", copy_id=copy_id)

        assert (result["status"], result["source_id"], result["pages_created"]) == ("converted", copy_id, 1)
        assert [c.args[1] for c in delay.call_args_list] == ["/a.md"]

    def test_retry_queues_the_copy_s_pages_after_the_original_was_deleted(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker

        copy_id = "11111111-2222-3333-4444-999999999999"
        source_id, _store, delay = self._copy_left_pending(pg_conn, task_self, monkeypatch, copy_id)
        SourcesRepository(pg_conn).delete(source_id, "alice")

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice", copy_id=copy_id)

        assert (result["status"], result["source_id"]) == ("converted", copy_id)
        assert [c.args[1] for c in delay.call_args_list] == ["/a.md"]

    def test_moves_the_owners_agents_when_asked(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker
        from docsgpt.storage.db.repositories.agents import AgentsRepository

        agents = AgentsRepository(pg_conn)
        other = _seed_source(pg_conn)
        source_id = _seed_source(pg_conn)
        primary = agents.create("alice", "primary", "published", source_id=source_id)
        extra = agents.create("alice", "extra", "published", source_id=other, extra_source_ids=[source_id])
        unrelated = agents.create("alice", "unrelated", "published", source_id=other)
        # Another person's agent reaches the source through a share: it stays.
        shared = agents.create("bob", "shared", "published", source_id=source_id)
        _patch_store(monkeypatch, [_chunk("body.", source="guide.md", doc_id="g1")])
        _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice", move_agents=True)

        copy_id = result["source_id"]
        # The copy's pages embed after the task: the agents wait for them.
        assert result["agents_moved"] == 0 and result["agents_move_pending"] is True
        assert str(agents.get_any(str(primary["id"]), "alice")["source_id"]) == source_id
        _embed_copy(monkeypatch, task_self, pg_conn, copy_id)
        assert str(agents.get_any(str(primary["id"]), "alice")["source_id"]) == copy_id
        moved_extra = agents.get_any(str(extra["id"]), "alice")
        assert str(moved_extra["source_id"]) == other
        assert [str(s) for s in moved_extra["extra_source_ids"]] == [copy_id]
        assert str(agents.get_any(str(unrelated["id"]), "alice")["source_id"]) == other
        assert str(agents.get_any(str(shared["id"]), "bob")["source_id"]) == source_id

    def test_moves_only_the_agents_the_actor_may_edit(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        # An editor of alice's source who can't edit her agent moves nothing of hers.
        from docsgpt import worker
        from docsgpt.storage.db.repositories.agents import AgentsRepository

        agents = AgentsRepository(pg_conn)
        source_id = _seed_source(pg_conn)
        private = agents.create("alice", "private", "published", source_id=source_id)
        _patch_store(monkeypatch, [_chunk("body.", source="guide.md", doc_id="g1")])
        _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(
            task_self, source_id, "alice", actor_id="bob", move_agents=True,
        )
        _embed_copy(monkeypatch, task_self, pg_conn, result["source_id"])

        assert str(agents.get_any(str(private["id"]), "alice")["source_id"]) == source_id

    def test_team_editor_moves_the_teams_agents(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker
        from docsgpt.storage.db.repositories.agents import AgentsRepository
        from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
        from docsgpt.storage.db.repositories.teams import TeamsRepository
        from docsgpt.workspaces.principal import principal_id

        tid = str(TeamsRepository(pg_conn).create("Ops", "ops-convert-move", "alice")["id"])
        TeamMembersRepository(pg_conn).add_member(tid, "bob", role="team_editor")
        TeamMembersRepository(pg_conn).add_member(tid, "vera", role="team_viewer")
        team = principal_id(tid)
        src = SourcesRepository(pg_conn).create(
            "team-docs", user_id=team, type="crawler", created_by="alice",
            directory_structure={"a.md": {"type": "text/markdown", "size_bytes": 1}},
        )
        source_id = str(src["id"])
        agents = AgentsRepository(pg_conn)
        agent = agents.create(team, "team agent", "published", source_id=source_id)
        _patch_store(monkeypatch, [_chunk("body.", source="guide.md", doc_id="g1")])
        _patch_reembed(monkeypatch)

        by_viewer = worker.convert_source_to_wiki_worker(
            task_self, source_id, team, actor_id="vera", move_agents=True,
        )
        _embed_copy(monkeypatch, task_self, pg_conn, by_viewer["source_id"], owner=team)
        assert str(agents.get_any(str(agent["id"]), team)["source_id"]) == source_id
        by_editor = worker.convert_source_to_wiki_worker(
            task_self, source_id, team, actor_id="bob", move_agents=True,
        )
        _embed_copy(monkeypatch, task_self, pg_conn, by_editor["source_id"], owner=team)

        assert str(agents.get_any(str(agent["id"]), team)["source_id"]) == by_editor["source_id"]

    def test_agents_move_once_the_last_page_of_the_copy_embeds(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker
        from docsgpt.storage.db.repositories.agents import AgentsRepository
        from docsgpt.storage.db.source_record import SourceOperationalState

        agents = AgentsRepository(pg_conn)
        source_id = _seed_source(pg_conn)
        agent = agents.create("alice", "primary", "published", source_id=source_id)
        _patch_store(
            monkeypatch,
            [_chunk("one.", source="a.md", doc_id="a1"), _chunk("two.", source="b.md", doc_id="b1")],
        )
        _patch_reembed(monkeypatch)
        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice", move_agents=True)
        copy_id = result["source_id"]

        # One page embedded, one failed: the copy can't answer for it yet.
        _embed_copy(monkeypatch, task_self, pg_conn, copy_id, fail=("/b.md",))
        assert str(agents.get_any(str(agent["id"]), "alice")["source_id"]) == source_id
        copy = SourcesRepository(pg_conn).get_any(copy_id, "alice")
        assert SourceOperationalState.parse(copy["metadata"]).agents_move_pending["from"] == source_id

        # The failed page embeds on a later run: now the agents move, once.
        _embed_copy(monkeypatch, task_self, pg_conn, copy_id)
        assert str(agents.get_any(str(agent["id"]), "alice")["source_id"]) == copy_id
        copy = SourcesRepository(pg_conn).get_any(copy_id, "alice")
        assert SourceOperationalState.parse(copy["metadata"]).agents_move_pending is None

    def test_a_copy_that_fails_to_embed_keeps_the_agents_on_the_original(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker
        from docsgpt.storage.db.repositories.agents import AgentsRepository

        agents = AgentsRepository(pg_conn)
        source_id = _seed_source(pg_conn)
        agent = agents.create("alice", "primary", "published", source_id=source_id)
        _patch_store(monkeypatch, [_chunk("one.", source="a.md", doc_id="a1")])
        _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice", move_agents=True)
        _embed_copy(monkeypatch, task_self, pg_conn, result["source_id"], fail=("/a.md",))

        assert str(agents.get_any(str(agent["id"]), "alice")["source_id"]) == source_id
        assert WikiPagesRepository(pg_conn).get_by_path(result["source_id"], "/a.md")["embed_status"] == "failed"

    def test_deleting_the_page_that_failed_lets_the_agents_move(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        # The deleted page's purge finds every page left embedded: the move goes ahead.
        from docsgpt import worker
        from docsgpt.storage.db.repositories.agents import AgentsRepository

        agents = AgentsRepository(pg_conn)
        source_id = _seed_source(pg_conn)
        agent = agents.create("alice", "primary", "published", source_id=source_id)
        _patch_store(
            monkeypatch,
            [_chunk("one.", source="a.md", doc_id="a1"), _chunk("two.", source="b.md", doc_id="b1")],
        )
        _patch_reembed(monkeypatch)
        copy_id = worker.convert_source_to_wiki_worker(task_self, source_id, "alice", move_agents=True)["source_id"]
        _embed_copy(monkeypatch, task_self, pg_conn, copy_id, fail=("/b.md",))
        assert str(agents.get_any(str(agent["id"]), "alice")["source_id"]) == source_id

        WikiPagesRepository(pg_conn).delete_by_path(copy_id, "/b.md")
        purged = worker.reembed_wiki_page_worker(task_self, copy_id, "/b.md", "", "alice")

        assert purged["status"] == "deleted"
        assert str(agents.get_any(str(agent["id"]), "alice")["source_id"]) == copy_id
        assert _move_pending(pg_conn, copy_id) is None

    def test_a_copy_left_with_no_pages_keeps_the_agents_on_the_original(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        # An empty wiki answers nothing: the move waits for a page to embed.
        from docsgpt import worker
        from docsgpt.storage.db.repositories.agents import AgentsRepository

        agents = AgentsRepository(pg_conn)
        source_id = _seed_source(pg_conn)
        agent = agents.create("alice", "primary", "published", source_id=source_id)
        _patch_store(monkeypatch, [_chunk("one.", source="a.md", doc_id="a1")])
        _patch_reembed(monkeypatch)
        copy_id = worker.convert_source_to_wiki_worker(task_self, source_id, "alice", move_agents=True)["source_id"]
        _embed_copy(monkeypatch, task_self, pg_conn, copy_id, fail=("/a.md",))

        WikiPagesRepository(pg_conn).delete_by_path(copy_id, "/a.md")
        worker.reembed_wiki_page_worker(task_self, copy_id, "/a.md", "", "alice")

        assert str(agents.get_any(str(agent["id"]), "alice")["source_id"]) == source_id
        assert _move_pending(pg_conn, copy_id)["from"] == source_id

    def test_a_move_waits_while_a_model_rebuild_of_the_copy_runs(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        # The rebuild keeps each page embedded with the old model's chunks, and
        # names the new model only once every page has embedded with it.
        from docsgpt import worker
        from docsgpt.storage.db.repositories.agents import AgentsRepository

        agents = AgentsRepository(pg_conn)
        source_id = _seed_source(pg_conn)
        agent = agents.create("alice", "primary", "published", source_id=source_id)
        _patch_store(monkeypatch, [_chunk("one.", source="a.md", doc_id="a1")])
        _patch_reembed(monkeypatch)
        copy_id = worker.convert_source_to_wiki_worker(task_self, source_id, "alice", move_agents=True)["source_id"]
        _embed_copy(monkeypatch, task_self, pg_conn, copy_id, fail=("/a.md",))
        monkeypatch.setattr(worker.settings, "EMBEDDINGS_NAME", "new-model")
        WikiPagesRepository(pg_conn).set_embed_status(copy_id, "/a.md", "embedded")

        assert worker.finish_wiki_agent_move_worker(copy_id, "alice") == {
            "agents_moved": 0, "agents_move_pending": True,
        }
        assert str(agents.get_any(str(agent["id"]), "alice")["source_id"]) == source_id

        SourcesRepository(pg_conn).update(copy_id, "alice", {"model": "new-model"})
        assert worker.finish_wiki_agent_move_worker(copy_id, "alice")["agents_moved"] == 1
        assert str(agents.get_any(str(agent["id"]), "alice")["source_id"]) == copy_id

    def test_a_move_that_fails_after_the_last_page_embeds_is_queued_to_retry(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker
        from docsgpt.storage.db.repositories.agents import AgentsRepository

        agents = AgentsRepository(pg_conn)
        source_id = _seed_source(pg_conn)
        agent = agents.create("alice", "primary", "published", source_id=source_id)
        _patch_store(monkeypatch, [_chunk("one.", source="a.md", doc_id="a1")])
        _patch_reembed(monkeypatch)
        retry = MagicMock(name="finish_wiki_agent_move_delay")
        monkeypatch.setattr("docsgpt.api.user.tasks.finish_wiki_agent_move.delay", retry)
        copy_id = worker.convert_source_to_wiki_worker(task_self, source_id, "alice", move_agents=True)["source_id"]

        with monkeypatch.context() as down:
            down.setattr("docsgpt.worker._move_agents_to_copy", MagicMock(side_effect=RuntimeError("db down")))
            _embed_copy(monkeypatch, task_self, pg_conn, copy_id)

        # The page embedded; the move waits for the queued task.
        assert WikiPagesRepository(pg_conn).get_by_path(copy_id, "/a.md")["embed_status"] == "embedded"
        retry.assert_called_once_with(copy_id, "alice")
        assert str(agents.get_any(str(agent["id"]), "alice")["source_id"]) == source_id
        assert _move_pending(pg_conn, copy_id)["from"] == source_id

        result = worker.finish_wiki_agent_move_worker(copy_id, "alice")

        assert result == {"agents_moved": 1, "agents_move_pending": False}
        assert str(agents.get_any(str(agent["id"]), "alice")["source_id"]) == copy_id
        assert _move_pending(pg_conn, copy_id) is None
        # A redelivered task finds the move made: it does nothing.
        assert worker.finish_wiki_agent_move_worker(copy_id, "alice") == {
            "agents_moved": 0, "agents_move_pending": False,
        }

    def test_the_move_task_raises_on_a_failed_move_so_it_retries(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker

        source_id = _seed_source(pg_conn)
        _patch_store(monkeypatch, [_chunk("one.", source="a.md", doc_id="a1")])
        _patch_reembed(monkeypatch)
        copy_id = worker.convert_source_to_wiki_worker(task_self, source_id, "alice", move_agents=True)["source_id"]
        WikiPagesRepository(pg_conn).set_embed_status(copy_id, "/a.md", "embedded")
        monkeypatch.setattr("docsgpt.worker._move_agents_to_copy", MagicMock(side_effect=RuntimeError("db down")))

        with pytest.raises(RuntimeError):
            worker.finish_wiki_agent_move_worker(copy_id, "alice")

        assert _move_pending(pg_conn, copy_id)["from"] == source_id

    def test_leaves_agents_alone_by_default(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker
        from docsgpt.storage.db.repositories.agents import AgentsRepository

        agents = AgentsRepository(pg_conn)
        source_id = _seed_source(pg_conn)
        agent = agents.create("alice", "primary", "published", source_id=source_id)
        _patch_store(monkeypatch, [_chunk("body.", source="guide.md", doc_id="g1")])
        _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice")

        assert result["agents_moved"] == 0
        assert str(agents.get_any(str(agent["id"]), "alice")["source_id"]) == source_id

    def test_no_pages_path_makes_no_copy(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker

        source_id = _seed_source(pg_conn)
        store = _patch_store(monkeypatch, [])
        _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice")

        assert result["status"] == "no_pages"
        store.delete_chunks.assert_not_called()
        names = [s["name"] for s in SourcesRepository(pg_conn).list_for_user("alice")]
        assert names == ["doc-set"]

    def test_preserves_non_default_exposure(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker
        from docsgpt.storage.db.source_config import SourceConfig

        source_id = _seed_source(
            pg_conn, config={"retrieval": {"exposure": "agentic_tool"}}
        )
        _patch_store(monkeypatch, [_chunk("body", source="a.md")])
        _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice")

        copy = SourcesRepository(pg_conn).get_any(result["source_id"], "alice")
        cfg = SourceConfig.parse(copy.get("config"))
        assert cfg.kind == "wiki"
        assert cfg.retrieval.exposure == "agentic_tool"

    def test_chunk_order_hint_respected(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker

        source_id = _seed_source(pg_conn)
        _patch_store(
            monkeypatch,
            [
                _chunk("second", source="a.md", doc_id="a2", chunk_index=1),
                _chunk("first", source="a.md", doc_id="a1", chunk_index=0),
            ],
        )
        _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice")

        by_path = _pages(pg_conn, result)
        assert by_path["/a.md"]["content"] == "first\n\nsecond"

    def test_chunk_ordinals_put_a_pages_text_in_document_order(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker

        source_id = _seed_source(pg_conn)
        _patch_store(
            monkeypatch,
            [
                _chunk("third", source="a.md", doc_id="a3", ordinal=2),
                _chunk("first", source="a.md", doc_id="a1", ordinal=0),
                _chunk("second", source="a.md", doc_id="a2", ordinal=1),
            ],
        )
        _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice")

        by_path = _pages(pg_conn, result)
        assert by_path["/a.md"]["content"] == "first\n\nsecond\n\nthird"

    def test_short_overlap_not_trimmed(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker

        source_id = _seed_source(pg_conn)
        _patch_store(
            monkeypatch,
            [
                _chunk("The end.", source="a.md", doc_id="a1"),
                _chunk("The end. More", source="a.md", doc_id="a2"),
            ],
        )
        _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice")

        by_path = _pages(pg_conn, result)
        assert by_path["/a.md"]["content"] == "The end.\n\nThe end. More"

    def test_long_overlap_trimmed_between_chunks(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker

        overlap = "x" * 40
        source_id = _seed_source(pg_conn)
        _patch_store(
            monkeypatch,
            [
                _chunk("head " + overlap, source="a.md", doc_id="a1"),
                _chunk(overlap + " tail", source="a.md", doc_id="a2"),
            ],
        )
        _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice")

        by_path = _pages(pg_conn, result)
        assert by_path["/a.md"]["content"] == "head " + overlap + "\n\n tail"

    def test_a_file_over_the_page_cap_is_split_into_pages_within_it(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        # A page over the 1 MB save cap could never be saved again: it is split at chunk boundaries.
        from docsgpt import worker
        from docsgpt.agents.tools.wiki import MAX_WIKI_PAGE_BYTES

        texts = [f"chunk {i:05d} " + "é" * 600 for i in range(1000)]
        source_id = _seed_source(pg_conn)
        _patch_store(
            monkeypatch,
            [_chunk(text, source="big.md", doc_id=f"b{i}", chunk_index=i) for i, text in enumerate(texts)]
            + [_chunk("small.", source="small.md", doc_id="s1")],
        )
        reembed = _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice")

        by_path = _pages(pg_conn, result)
        split = [by_path["/big.md"]] + [by_path[f"/big-{n}.md"] for n in range(2, 2 + len(by_path) - 2)]
        assert len(split) >= 2
        assert set(by_path) == {p["path"] for p in split} | {"/small.md"}
        for page in split:
            # Under the save cap, with room left to edit it.
            assert len(page["content"].encode("utf-8")) <= worker.WIKI_COPY_PAGE_MAX_BYTES < MAX_WIKI_PAGE_BYTES
        # Cut between chunks only: nothing lost, nothing repeated, in order.
        assert "\n\n".join(page["content"] for page in split) == "\n\n".join(texts)
        assert [page["title"] for page in split] == ["big.md"] + [f"big.md ({n})" for n in range(2, len(split) + 1)]
        assert result["pages_created"] == len(split) + 1
        assert reembed.call_count == len(split) + 1

    def test_split_pages_take_paths_no_other_page_has(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        # "guide.txt-2.md" sorts after "guide.txt": the split must not take its path and be overwritten.
        from docsgpt import worker

        monkeypatch.setattr(worker, "WIKI_COPY_PAGE_MAX_BYTES", 40)
        source_id = _seed_source(pg_conn)
        _patch_store(
            monkeypatch,
            [
                _chunk("first part of the guide.", source="guide.txt", doc_id="g1", chunk_index=0),
                _chunk("second part of the guide.", source="guide.txt", doc_id="g2", chunk_index=1),
                _chunk("its own page.", source="guide.txt-2.md", doc_id="o1"),
            ],
        )
        _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice")

        by_path = _pages(pg_conn, result)
        assert {path: page["content"] for path, page in by_path.items()} == {
            "/guide.txt": "first part of the guide.",
            "/guide.txt-3.md": "second part of the guide.",
            "/guide.txt-2.md": "its own page.",
        }

    def test_a_chunk_over_the_page_cap_is_cut_after_a_line_or_a_whole_character(self):
        from docsgpt import worker

        lines = "".join(f"line {i} ééé\n" for i in range(20))
        unbroken = "ü" * 60
        for text in (lines, unbroken):
            pages = worker._wiki_copy_page_contents([text], 50)
            assert len(pages) >= 2
            assert "".join(pages) == text
            assert all(len(page.encode("utf-8")) <= 50 for page in pages)
        assert all(page.endswith("\n") for page in worker._wiki_copy_page_contents([lines], 50)[:-1])

    def test_no_chunks_leaves_kind_and_structure(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker
        from docsgpt.storage.db.source_config import SourceConfig

        original_structure = {"a.md": {"type": "text/markdown", "size_bytes": 1}}
        source_id = _seed_source(pg_conn)
        _patch_store(monkeypatch, [])
        rebuild = MagicMock(name="rebuild")
        monkeypatch.setattr(worker, "rebuild_wiki_directory_structure", rebuild)
        delay = _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice")

        assert result["status"] == "no_pages"
        assert result["pages_created"] == 0
        rebuild.assert_not_called()
        delay.assert_not_called()

        refreshed = SourcesRepository(pg_conn).get_any(source_id, "alice")
        assert SourceConfig.parse(refreshed.get("config")).kind != "wiki"
        assert refreshed.get("directory_structure") == original_structure

    def test_missing_path_chunk_skipped(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker

        source_id = _seed_source(pg_conn)
        _patch_store(
            monkeypatch,
            [
                _chunk("good", source="ok.md"),
                _chunk("orphan", source=None),
            ],
        )
        _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice")

        assert result["pages_created"] == 1
        assert set(_pages(pg_conn, result)) == {"/ok.md"}
        assert any(s["reason"] == "missing path" for s in result["skipped"])

    def test_invalid_path_chunk_skipped(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker

        source_id = _seed_source(pg_conn)
        _patch_store(
            monkeypatch,
            [
                _chunk("good", source="ok.md"),
                _chunk("bad", source="../evil.md"),
            ],
        )
        _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice")

        assert result["pages_created"] == 1
        assert set(_pages(pg_conn, result)) == {"/ok.md"}
        skipped = {(s["file"], s["reason"]) for s in result["skipped"]}
        assert ("../evil.md", "invalid path") in skipped

    def test_path_falls_back_to_filename_then_title(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker

        source_id = _seed_source(pg_conn)
        _patch_store(
            monkeypatch,
            [
                _chunk("from filename", source=None, filename="byname.md"),
                _chunk("from title", source=None, title="bytitle.md"),
            ],
        )
        _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice")

        assert result["pages_created"] == 2
        assert set(_pages(pg_conn, result)) == {"/byname.md", "/bytitle.md"}

    def test_crawler_chunk_uses_file_path_not_url(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker

        source_id = _seed_source(pg_conn)
        _patch_store(
            monkeypatch,
            [
                _chunk(
                    "setup body",
                    source="https://docs.x.com/guides/setup",
                    file_path="guides/setup.md",
                ),
            ],
        )
        _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice")

        assert result["status"] == "converted"
        assert result["skipped"] == []
        assert set(_pages(pg_conn, result)) == {"/guides/setup.md"}

    def test_connector_chunks_kept_separate_by_file_name(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker

        source_id = _seed_source(pg_conn)
        _patch_store(
            monkeypatch,
            [
                _chunk("page a", source="confluence", file_name="Page A", doc_id="a"),
                _chunk("page b", source="confluence", file_name="Page B", doc_id="b"),
            ],
        )
        _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice")

        assert result["pages_created"] == 2
        assert set(_pages(pg_conn, result)) == {"/Page A", "/Page B"}

    def test_url_only_chunk_normalized_not_skipped(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker

        source_id = _seed_source(pg_conn)
        _patch_store(
            monkeypatch,
            [_chunk("body", source="https://x.com/a/b")],
        )
        _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice")

        assert result["status"] == "converted"
        assert result["skipped"] == []
        assert set(_pages(pg_conn, result)) == {"/a/b"}

    def test_two_hosts_with_one_path_convert_to_two_pages(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        # Finding 1: the URL fallback dropped the host, so both became docs/setup.
        from docsgpt import worker

        source_id = _seed_source(pg_conn)
        _patch_store(
            monkeypatch,
            [
                _chunk("site a", source="https://a.example/docs/setup", chunk_index=0),
                _chunk("site b", source="https://b.example/docs/setup"),
                # One page reached with its host in another case is the same page.
                _chunk("site a again", source="https://A.example/docs/setup", chunk_index=1),
            ],
        )
        _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice")

        pages = _pages(pg_conn, result)
        assert result["pages_created"] == 2
        assert set(pages) == {"/docs/setup", "/docs/setup-2"}
        assert sorted(page["content"] for page in pages.values()) == ["site a\n\nsite a again", "site b"]

    def test_two_hosts_with_one_file_path_convert_to_two_pages(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker

        source_id = _seed_source(pg_conn)
        _patch_store(
            monkeypatch,
            [
                _chunk("site a", source="https://a.example/docs/setup", file_path="docs/setup.md"),
                _chunk("site b", source="https://b.example/docs/setup", file_path="docs/setup.md"),
            ],
        )
        _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice")

        assert set(_pages(pg_conn, result)) == {"/docs/setup.md", "/docs/setup-2.md"}

    def test_two_urls_titled_alike_convert_to_two_pages(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        # Finding 1: grouping fell back to the title, so both became "Overview".
        from docsgpt import worker

        source_id = _seed_source(pg_conn)
        _patch_store(
            monkeypatch,
            [
                _chunk("first", source="https://x.example/one", title="Overview", filename="Overview"),
                _chunk("second", source="https://x.example/two", title="Overview", filename="Overview"),
            ],
        )
        _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice")

        pages = _pages(pg_conn, result)
        assert set(pages) == {"/Overview", "/Overview-2"}
        assert {page["content"] for page in pages.values()} == {"first", "second"}

    def test_urls_differing_in_query_convert_to_two_pages(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker

        source_id = _seed_source(pg_conn)
        _patch_store(
            monkeypatch,
            [
                _chunk("one", source="https://x.example/item?id=1&lang=en", chunk_index=0),
                _chunk("two", source="https://x.example/item?id=2&lang=en"),
                # The query's pairs in another order, and a fragment: the same page.
                _chunk("one more", source="https://x.example/item?lang=en&id=1#part", chunk_index=1),
            ],
        )
        _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice")

        assert result["pages_created"] == 2
        assert sorted(page["content"] for page in _pages(pg_conn, result).values()) == ["one\n\none more", "two"]

    def test_title_alone_never_groups_chunks(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker

        source_id = _seed_source(pg_conn)
        _patch_store(
            monkeypatch,
            [_chunk("one", title="Notes"), _chunk("two", title="Notes")],
        )
        _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice")

        assert set(_pages(pg_conn, result)) == {"/Notes", "/Notes-2"}

    def test_a_stamped_source_converts_by_document_id(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker
        from docsgpt.storage.db.document_identity import stamp_chunk_metadata

        source_id = _seed_source(pg_conn)

        def stamped(text, doc_key, path, **legacy):
            meta = stamp_chunk_metadata(
                dict(legacy), source_id, doc_key, path=path, filename=path.rsplit("/", 1)[-1], title="Guide",
            )
            return {"doc_id": f"chunk-{text}", "text": text, "metadata": meta}

        _patch_store(
            monkeypatch,
            [
                # One document whose chunks carry two stored names (a legacy
                # field that drifted): still one page, at its path as the user knows it.
                stamped("part one", "Справка/guide.md", "Справка/guide.md", source="abc123/guide.md", chunk_index=0),
                stamped("part two", "Справка/guide.md", "Справка/guide.md", source="abc124/guide.md", chunk_index=1),
                # Another document with the same title: its own page.
                stamped("other", "notes.md", "notes.md", source="notes.md"),
            ],
        )
        _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice")

        pages = _pages(pg_conn, result)
        assert set(pages) == {"/Справка/guide.md", "/notes.md"}
        assert pages["/Справка/guide.md"]["content"] == "part one\n\npart two"

    def test_already_wiki_returns_early(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker

        source_id = _seed_source(pg_conn, config={"kind": "wiki"})
        store = _patch_store(monkeypatch, [_chunk("body", source="a.md")])
        delay = _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice")

        assert result["status"] == "already_wiki"
        store.get_chunks.assert_not_called()
        delay.assert_not_called()


@pytest.mark.unit
class TestConvertTakesTurns:
    def test_converts_holding_the_source_index_lock(
        self, pg_conn, patch_worker_db, task_self, monkeypatch, held_lock,
    ):
        # A sync or a Website page change on the source rewrites the chunks
        # this reads and deletes; they take turns.
        from docsgpt import worker

        source_id = _seed_source(pg_conn)
        store = _patch_store(monkeypatch, [_chunk("body.", source="a.md", doc_id="a1")])
        _patch_reembed(monkeypatch)
        store.get_chunks.side_effect = (
            lambda: held_lock.append("reading") or [_chunk("body.", source="a.md", doc_id="a1")]
        )

        assert worker.convert_source_to_wiki_worker(task_self, source_id, "alice")["status"] == "converted"
        assert held_lock == [source_id, "reading", "released"]


@pytest.mark.unit
class TestConversionProvenance:
    """D31: a converted page is the conversion's, and keeps the documents it was made from."""

    def test_a_converted_page_lists_its_origin_documents_and_keeps_chunk_order(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from sqlalchemy import text

        from docsgpt import worker
        from docsgpt.storage.db.document_identity import DocumentRecord, document_id, stamp_chunk_metadata
        from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
        from docsgpt.storage.db.repositories.wiki_pages import WikiPageRevisionsRepository

        source_id = _seed_source(pg_conn)
        key = "https://docs.example.com/guide"
        SourceDocumentsRepository(pg_conn).upsert(source_id, [
            DocumentRecord(doc_key=key, path="guide.md", url=key, upstream_id="page-42"),
        ])

        def stamped(text, ordinal):
            meta = stamp_chunk_metadata(
                {"ordinal": ordinal}, source_id, key, path="guide.md", filename="guide.md", title="Guide", url=key,
            )
            return {"doc_id": f"c{ordinal}", "text": text, "metadata": meta}

        _patch_store(monkeypatch, [
            stamped("second", 1), stamped("first", 0), stamped("third", 2),
            # A legacy chunk: what its fields say of where it came from.
            _chunk("legacy body", source="https://old.example.com/notes", file_path="notes.md"),
        ])
        _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice", actor_id="alice")

        pages = _pages(pg_conn, result)
        guide = pages["/guide.md"]
        assert guide["content"] == "first\n\nsecond\n\nthird"
        assert guide["origin_documents"] == [{
            "source_id": source_id,
            "doc_id": str(document_id(source_id, key)),
            "doc_key": key,
            "path": "guide.md",
            "title": "Guide",
            "url": key,
            "upstream_id": "page-42",
        }]
        assert pages["/notes.md"]["origin_documents"] == [{
            "source_id": source_id, "path": "notes.md", "url": "https://old.example.com/notes",
        }]
        assert (guide["updated_via"], guide["updated_by"], guide["created_by"]) == ("conversion", "alice", "alice")
        [revision] = WikiPageRevisionsRepository(pg_conn).list_for_page(str(guide["id"]))
        assert (revision["action"], revision["channel"]) == ("create", "conversion")
        # The copy's source.created event covers the pages: none per page.
        assert pg_conn.execute(
            text("SELECT count(*) FROM auth_events WHERE event LIKE 'source.wiki_page_%'")
        ).scalar() == 0

    def test_each_page_of_a_split_document_lists_its_origin_and_takes_a_free_path(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        # Two documents at one path get a page each, and the one split over the cap takes a path neither has.
        from docsgpt import worker

        monkeypatch.setattr(worker, "WIKI_COPY_PAGE_MAX_BYTES", 40)
        source_id = _seed_source(pg_conn)
        _patch_store(monkeypatch, [
            _chunk("first part of site a.", source="https://a.example/docs/setup", file_path="docs/setup.md",
                   chunk_index=0),
            _chunk("second part of site a.", source="https://a.example/docs/setup", file_path="docs/setup.md",
                   chunk_index=1),
            _chunk("site b.", source="https://b.example/docs/setup", file_path="docs/setup.md"),
        ])
        _patch_reembed(monkeypatch)

        result = worker.convert_source_to_wiki_worker(task_self, source_id, "alice", actor_id="alice")

        pages = _pages(pg_conn, result)
        assert set(pages) == {"/docs/setup.md", "/docs/setup-2.md", "/docs/setup-3.md"}
        site_a = sorted(
            (page for page in pages.values() if page["origin_documents"][0]["url"] == "https://a.example/docs/setup"),
            key=lambda page: page["title"],
        )
        assert [page["content"] for page in site_a] == ["first part of site a.", "second part of site a."]
        assert [page["title"] for page in site_a] == ["setup.md", "setup.md (2)"]
        assert all(page["updated_via"] == "conversion" for page in pages.values())

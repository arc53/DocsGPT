"""Wiki edits, deletes and renames end with the vector store matching the page table.

Runs the real wiki tool, page repository, idempotency guard (``task_dedup``)
and re-embed worker against the ephemeral database; only the vector store is
an in-memory fake and the chunker passes each page through whole. Every
dispatched re-embed runs at once, in order, as a worker would run it.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Dict, List, Optional, Tuple

import pytest

from docsgpt.parser.schema.base import Document
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository


class _MemoryStore:
    """The chunk calls the re-embed worker makes, over a dict."""

    def __init__(self) -> None:
        self.chunks: Dict[int, Tuple[str, dict]] = {}
        self._next = 0

    def chunk_ids_by_source_paths(self, paths: List[str]) -> List[str]:
        wanted = set(paths)
        return [str(cid) for cid, (_text, meta) in self.chunks.items() if meta.get("source") in wanted]

    def delete_chunks(self, chunk_ids: List[str]) -> int:
        gone = [int(cid) for cid in chunk_ids if int(cid) in self.chunks]
        for cid in gone:
            del self.chunks[cid]
        return len(gone)

    def add_chunks(self, texts: List[str], metadatas: Optional[List[dict]] = None) -> List[str]:
        ids = []
        for text, meta in zip(texts, metadatas or [{} for _ in texts]):
            self._next += 1
            self.chunks[self._next] = (text, dict(meta))
            ids.append(str(self._next))
        return ids

    def indexed(self) -> set:
        """``(page path, text)`` of every chunk; a chunk names its page by its tree path (no leading slash)."""
        assert not any(meta["source"].startswith("/") for _text, meta in self.chunks.values())
        return {("/" + meta["source"], text) for text, meta in self.chunks.values()}


class _WholePageChunker:
    def chunk(self, documents):
        return [Document(text=doc.text, extra_info=dict(doc.extra_info or {})) for doc in documents]


@pytest.fixture
def wiki(pg_conn, patch_worker_db, held_lock, monkeypatch):
    """A wiki tool on a real source whose re-embeds run synchronously into an in-memory store."""
    from docsgpt.agents.tools.wiki import WikiTool
    from docsgpt.api.user import tasks

    @contextmanager
    def _use_pg_conn():
        yield pg_conn

    for module in ("docsgpt.api.user.idempotency", "docsgpt.agents.tools.wiki"):
        monkeypatch.setattr(f"{module}.db_session", _use_pg_conn)
        monkeypatch.setattr(f"{module}.db_readonly", _use_pg_conn)
    monkeypatch.setattr(WikiTool, "_write_denied", lambda self: None)

    store = _MemoryStore()
    monkeypatch.setattr(
        "docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", lambda *a, **kw: store,
    )
    monkeypatch.setattr(
        "docsgpt.worker.ChunkerCreator.create_chunker", staticmethod(lambda *a, **kw: _WholePageChunker()),
    )
    monkeypatch.setattr(tasks.reembed_wiki_page, "delay", lambda *a, **kw: tasks.reembed_wiki_page(*a, **kw))
    # A send with a task id goes through whatever ``delay`` a test put in place.
    monkeypatch.setattr(
        tasks.reembed_wiki_page, "apply_async",
        lambda args=(), kwargs=None, task_id=None, **_options: tasks.reembed_wiki_page.delay(*args, **(kwargs or {})),
    )

    source_id = str(
        SourcesRepository(pg_conn).create("wiki", user_id="alice", type="wiki", config={"kind": "wiki"})["id"]
    )
    tool = WikiTool(
        {"source_id": source_id, "source_owner_id": "alice", "decoded_token": {"sub": "alice"}, "user": "alice"}
    )

    def pages() -> set:
        return {(row["path"], row["content"]) for row in WikiPagesRepository(pg_conn).list_for_source(source_id)}

    def statuses() -> set:
        return {row["embed_status"] for row in WikiPagesRepository(pg_conn).list_for_source(source_id)}

    tool.store, tool.pages, tool.statuses = store, pages, statuses
    return tool


@pytest.mark.unit
class TestTheStoreFollowsThePages:
    def test_a_deleted_page_leaves_search(self, wiki):
        wiki.execute_action("wiki_create", path="/a.md", content="alpha")
        assert wiki.store.indexed() == {("/a.md", "alpha")}

        assert "Deleted" in wiki.execute_action("wiki_delete", path="/a.md")

        assert wiki.pages() == set()
        assert wiki.store.indexed() == set()

    def test_a_deleted_directory_leaves_search(self, wiki):
        wiki.execute_action("wiki_create", path="/docs/a.md", content="alpha")
        wiki.execute_action("wiki_create", path="/docs/b.md", content="beta")

        wiki.execute_action("wiki_delete", path="/docs/")

        assert wiki.store.indexed() == set()

    def test_a_renamed_page_is_found_under_its_new_path_only(self, wiki):
        wiki.execute_action("wiki_create", path="/old.md", content="alpha")

        assert "Renamed" in wiki.execute_action("wiki_rename", old_path="/old.md", new_path="/new.md")

        assert wiki.store.indexed() == {("/new.md", "alpha")} == wiki.pages()
        assert wiki.statuses() == {"embedded"}

    def test_a_page_renamed_and_renamed_back_stays_indexed(self, wiki):
        wiki.execute_action("wiki_create", path="/a.md", content="alpha")
        wiki.execute_action("wiki_rename", old_path="/a.md", new_path="/b.md")
        wiki.execute_action("wiki_rename", old_path="/b.md", new_path="/a.md")

        assert wiki.store.indexed() == {("/a.md", "alpha")} == wiki.pages()
        assert wiki.statuses() == {"embedded"}

    def test_an_edit_reverted_within_the_day_is_indexed_and_embedded(self, wiki):
        wiki.execute_action("wiki_create", path="/a.md", content="first")
        wiki.execute_action("wiki_str_replace", path="/a.md", old_str="first", new_str="second")
        wiki.execute_action("wiki_str_replace", path="/a.md", old_str="second", new_str="first")

        assert wiki.store.indexed() == {("/a.md", "first")} == wiki.pages()
        assert wiki.statuses() == {"embedded"}

    def test_a_page_deleted_and_recreated_is_indexed(self, wiki):
        wiki.execute_action("wiki_create", path="/a.md", content="alpha")
        wiki.execute_action("wiki_delete", path="/a.md")
        wiki.execute_action("wiki_create", path="/a.md", content="alpha")

        assert wiki.store.indexed() == {("/a.md", "alpha")} == wiki.pages()


class _FakeRedis:
    """``SET NX EX`` and ``DELETE`` over a dict; nothing expires."""

    def __init__(self) -> None:
        self.keys: dict = {}

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.keys:
            return None
        self.keys[key] = value
        return True

    def delete(self, *keys):
        return sum(1 for key in keys if self.keys.pop(key, None) is not None)


@pytest.fixture
def reconcile(pg_conn, monkeypatch):
    """Run one reconciler tick on the test connection, with a Redis for its guards."""
    from unittest.mock import MagicMock

    from docsgpt.api.user.reconciliation import run_reconciliation

    @contextmanager
    def _begin():
        yield pg_conn

    engine = MagicMock()
    engine.begin = _begin
    monkeypatch.setattr("docsgpt.api.user.reconciliation.get_engine", lambda: engine)
    monkeypatch.setattr("docsgpt.cache._redis_instance", _FakeRedis())
    monkeypatch.setattr("docsgpt.cache._redis_creation_failed", False)
    return run_reconciliation


def _age_purge_claims(pg_conn, minutes: int = 16) -> None:
    """Make the page purges' ``task_dedup`` rows as old as a purge the reconciler looks for."""
    from sqlalchemy import text

    pg_conn.execute(
        text(
            "UPDATE task_dedup SET created_at = created_at - make_interval(mins => :m) "
            "WHERE idempotency_key LIKE 'purge-wiki:%'"
        ),
        {"m": minutes},
    )


@pytest.mark.unit
class TestAPurgeThatNeverRan:
    """The page row is gone before its purge is queued: nothing else knows its chunks are owed a purge."""

    def test_a_page_deleted_while_the_queue_is_down_leaves_search_once_the_reconciler_sends_its_purge(
        self, wiki, reconcile, pg_conn, monkeypatch,
    ):
        from docsgpt.api.user import tasks

        wiki.execute_action("wiki_create", path="/a.md", content="alpha")
        run_now = tasks.reembed_wiki_page.delay

        def broker_down(*args, **kwargs):
            raise ConnectionError("broker unavailable")

        monkeypatch.setattr(tasks.reembed_wiki_page, "delay", broker_down)

        # The delete is done: only its purge could not be sent.
        assert "Deleted" in wiki.execute_action("wiki_delete", path="/a.md")
        assert wiki.pages() == set()
        assert wiki.store.indexed() == {("/a.md", "alpha")}

        monkeypatch.setattr(tasks.reembed_wiki_page, "delay", run_now)
        _age_purge_claims(pg_conn)
        summary = reconcile()

        assert summary["wiki_purges_requeued"] == 1
        assert wiki.store.indexed() == set()

    def test_a_purge_that_spent_its_retries_is_sent_again(self, wiki, reconcile, pg_conn, monkeypatch):
        from docsgpt.api.user import tasks

        wiki.execute_action("wiki_create", path="/a.md", content="alpha")
        run_now = tasks.reembed_wiki_page.delay
        store = wiki.store
        delete = store.delete_chunks
        store.delete_chunks = lambda chunk_ids: 0

        def worker_runs_and_fails(*args, **kwargs):
            # The first run and its three retries, each failing; the sender never hears of it.
            for _ in range(4):
                with pytest.raises(RuntimeError):
                    tasks.reembed_wiki_page(*args, **kwargs)

        monkeypatch.setattr(tasks.reembed_wiki_page, "delay", worker_runs_and_fails)
        wiki.execute_action("wiki_delete", path="/a.md")
        assert store.indexed() == {("/a.md", "alpha")}

        store.delete_chunks = delete
        monkeypatch.setattr(tasks.reembed_wiki_page, "delay", run_now)
        _age_purge_claims(pg_conn)
        assert reconcile()["wiki_purges_requeued"] == 1

        assert store.indexed() == set()

    def test_a_rename_whose_purge_was_not_sent_leaves_the_old_path_once_the_reconciler_sends_it(
        self, wiki, reconcile, pg_conn, monkeypatch,
    ):
        from docsgpt.api.user import tasks

        wiki.execute_action("wiki_create", path="/old.md", content="alpha")
        run_now = tasks.reembed_wiki_page.delay

        def purge_lost(*args, **kwargs):
            if str(kwargs.get("idempotency_key", "")).startswith("purge-wiki:"):
                raise ConnectionError("broker unavailable")
            return run_now(*args, **kwargs)

        monkeypatch.setattr(tasks.reembed_wiki_page, "delay", purge_lost)
        assert "Renamed" in wiki.execute_action("wiki_rename", old_path="/old.md", new_path="/new.md")
        assert wiki.store.indexed() == {("/old.md", "alpha"), ("/new.md", "alpha")}

        monkeypatch.setattr(tasks.reembed_wiki_page, "delay", run_now)
        _age_purge_claims(pg_conn)
        reconcile()

        assert wiki.store.indexed() == {("/new.md", "alpha")} == wiki.pages()
        assert wiki.statuses() == {"embedded"}

    def test_a_purge_sent_late_keeps_a_page_made_at_the_path_since(self, wiki, reconcile, pg_conn, monkeypatch):
        """The purge re-embeds whatever page holds its path when it runs: a live page is never left out."""
        from docsgpt.api.user import tasks

        wiki.execute_action("wiki_create", path="/a.md", content="alpha")
        run_now = tasks.reembed_wiki_page.delay

        def purge_lost(*args, **kwargs):
            if str(kwargs.get("idempotency_key", "")).startswith("purge-wiki:"):
                raise ConnectionError("broker unavailable")
            return run_now(*args, **kwargs)

        monkeypatch.setattr(tasks.reembed_wiki_page, "delay", purge_lost)
        wiki.execute_action("wiki_delete", path="/a.md")
        monkeypatch.setattr(tasks.reembed_wiki_page, "delay", run_now)
        wiki.execute_action("wiki_create", path="/a.md", content="beta")

        _age_purge_claims(pg_conn)
        reconcile()

        assert wiki.store.indexed() == {("/a.md", "beta")} == wiki.pages()
        assert wiki.statuses() == {"embedded"}


def _claim_row(pg_conn, key: str) -> tuple:
    from sqlalchemy import text

    return tuple(pg_conn.execute(
        text("SELECT status, attempt_count FROM task_dedup WHERE idempotency_key = :k"), {"k": key},
    ).fetchone())


@pytest.mark.unit
class TestAPurgeInALongQueue:
    """A queue backed up past 15 minutes is the normal case (a wiki conversion ahead): the purge waits its turn."""

    def test_a_purge_waiting_its_turn_is_not_sent_twice_and_one_that_ran_out_is_sent_in_a_chain_of_its_own(
        self, wiki, reconcile, pg_conn, monkeypatch,
    ):
        import docsgpt.cache as cache
        from docsgpt.api.user import tasks

        wiki.execute_action("wiki_create", path="/a.md", content="alpha")
        run_now = tasks.reembed_wiki_page.delay
        queued = []
        monkeypatch.setattr(tasks.reembed_wiki_page, "delay", lambda *a, **kw: queued.append((a, kw)))
        wiki.execute_action("wiki_delete", path="/a.md")
        _age_purge_claims(pg_conn)

        # Sent and not started: a second message would share the first's attempt budget.
        assert reconcile()["wiki_purges_requeued"] == 0
        assert len(queued) == 1

        # Its turn comes during a store outage: the first run and its three retries fail.
        store = wiki.store
        delete = store.delete_chunks
        store.delete_chunks = lambda chunk_ids: 0
        (args, kwargs), = queued
        for _ in range(4):
            with pytest.raises(RuntimeError):
                tasks.reembed_wiki_page(*args, **kwargs)
        assert _claim_row(pg_conn, kwargs["idempotency_key"]) == ("pending", 4)

        store.delete_chunks = delete
        monkeypatch.setattr(tasks.reembed_wiki_page, "delay", run_now)
        cache._redis_instance.keys.clear()
        assert reconcile()["wiki_purges_requeued"] == 1
        assert wiki.store.indexed() == set()
        # A late copy of the first message finds its chain ended.
        assert tasks.reembed_wiki_page(*args, **kwargs) == {"superseded_by": f"{kwargs['idempotency_key']}.1"}

    def test_a_purge_whose_row_failed_is_sent_again(self, wiki, reconcile, pg_conn, monkeypatch):
        """Two copies of one message, both failing, can still poison a row: the purge is not lost with it."""
        from sqlalchemy import text

        from docsgpt.api.user import tasks

        wiki.execute_action("wiki_create", path="/a.md", content="alpha")
        run_now = tasks.reembed_wiki_page.delay
        monkeypatch.setattr(tasks.reembed_wiki_page, "delay", lambda *a, **kw: None)
        wiki.execute_action("wiki_delete", path="/a.md")
        pg_conn.execute(text(
            "UPDATE task_dedup SET status = 'failed', attempt_count = 7 WHERE idempotency_key LIKE 'purge-wiki:%'"
        ))
        assert wiki.store.indexed() == {("/a.md", "alpha")}

        monkeypatch.setattr(tasks.reembed_wiki_page, "delay", run_now)
        assert reconcile()["wiki_purges_requeued"] == 1
        assert wiki.store.indexed() == set()


@pytest.mark.unit
class TestAFailingLatePurge:
    def test_a_purge_that_fails_before_it_reads_the_page_leaves_the_page_now_at_its_path_alone(
        self, wiki, reconcile, pg_conn, monkeypatch,
    ):
        """The page made at the path since is embedded and keeps its chunks: it must not read failed."""
        from docsgpt.api.user import tasks

        wiki.execute_action("wiki_create", path="/a.md", content="alpha")
        run_now = tasks.reembed_wiki_page.delay

        def purge_lost(*args, **kwargs):
            if str(kwargs.get("idempotency_key", "")).startswith("purge-wiki:"):
                raise ConnectionError("broker unavailable")
            return run_now(*args, **kwargs)

        monkeypatch.setattr(tasks.reembed_wiki_page, "delay", purge_lost)
        wiki.execute_action("wiki_delete", path="/a.md")
        monkeypatch.setattr(tasks.reembed_wiki_page, "delay", run_now)
        wiki.execute_action("wiki_create", path="/a.md", content="beta")
        assert wiki.statuses() == {"embedded"}

        # The resent purge's delete fails (the task runs here as the sweep sends it).
        wiki.store.delete_chunks = lambda chunk_ids: 0
        _age_purge_claims(pg_conn)
        reconcile()

        assert wiki.store.indexed() == {("/a.md", "beta")}
        assert wiki.statuses() == {"embedded"}


@pytest.mark.unit
class TestOverlappingReconcilerRuns:
    """A run that starts while another sends (its window key lost) must not send the same claim again."""

    def test_a_purge_whose_send_failed_is_sent_once_by_two_overlapping_runs(self, wiki, reconcile, pg_conn, monkeypatch):
        from docsgpt.api.user import reconciliation
        from docsgpt.api.user import tasks

        wiki.execute_action("wiki_create", path="/a.md", content="alpha")

        def broker_down(*args, **kwargs):
            raise ConnectionError("broker unavailable")

        monkeypatch.setattr(tasks.reembed_wiki_page, "delay", broker_down)
        wiki.execute_action("wiki_delete", path="/a.md")
        _age_purge_claims(pg_conn)
        sent = []

        def send_while_another_run_starts(*args, **kwargs):
            sent.append(kwargs["idempotency_key"])
            if len(sent) == 1:
                reconciliation._requeue_lost_wiki_purges(reconciliation.get_engine(), [], reconciliation.zero_summary())

        monkeypatch.setattr(tasks.reembed_wiki_page, "delay", send_while_another_run_starts)
        reconcile()

        assert len(sent) == 1


def _age_pages(pg_conn, minutes: int = 20) -> None:
    """Make every page as old as a page the reconciler looks for (the set_updated_at trigger is held off)."""
    from sqlalchemy import text

    pg_conn.execute(text("ALTER TABLE wiki_pages DISABLE TRIGGER USER"))
    try:
        pg_conn.execute(
            text("UPDATE wiki_pages SET updated_at = clock_timestamp() - make_interval(mins => :m)"), {"m": minutes},
        )
    finally:
        pg_conn.execute(text("ALTER TABLE wiki_pages ENABLE TRIGGER USER"))


@pytest.mark.unit
class TestAPageWaitingInALongQueue:
    """The routes, the tool and a conversion claim no row: a page still queued after 15 minutes is sent again
    under its own key, and the two messages embed it once between them."""

    @pytest.mark.parametrize("order", ["first_message_first", "resend_first", "first_message_lost"])
    def test_the_page_is_embedded_once(self, wiki, reconcile, pg_conn, monkeypatch, order):
        from docsgpt.api.user import tasks

        queued = []
        monkeypatch.setattr(tasks.reembed_wiki_page, "delay", lambda *a, **kw: queued.append((a, kw)))
        wiki.execute_action("wiki_create", path="/a.md", content="alpha")
        _age_pages(pg_conn)

        assert reconcile()["wiki_pages_requeued"] == 1
        (_, first), (_, resend) = queued
        assert resend["idempotency_key"] == first["idempotency_key"]
        # The claim holds the page: the next window sends nothing more.
        import docsgpt.cache as cache

        cache._redis_instance.keys.clear()
        assert reconcile()["wiki_pages_requeued"] == 0

        adds = []
        add = wiki.store.add_chunks
        wiki.store.add_chunks = lambda texts, metadatas=None: adds.append(len(texts)) or add(texts, metadatas)
        runs = {"first_message_first": queued, "resend_first": queued[::-1], "first_message_lost": queued[1:]}[order]
        for args, kwargs in runs:
            tasks.reembed_wiki_page(*args, **kwargs)

        assert len(adds) == 1
        assert wiki.store.indexed() == {("/a.md", "alpha")}
        assert wiki.statuses() == {"embedded"}


@pytest.mark.unit
class TestAPurgeTheBrokerLost:
    def test_a_purge_whose_retry_message_was_lost_is_sent_again_once_idle_too_long(
        self, wiki, reconcile, pg_conn, monkeypatch,
    ):
        """Sent, one run failed, its lease released, and its retry message lost: nothing would ever run it."""
        import docsgpt.cache as cache
        from sqlalchemy import text

        from docsgpt.api.user import tasks
        from docsgpt.api.user.reconciliation import WIKI_CHAIN_IDLE_HOURS

        wiki.execute_action("wiki_create", path="/a.md", content="alpha")
        run_now = tasks.reembed_wiki_page.delay
        monkeypatch.setattr(tasks.reembed_wiki_page, "delay", lambda *a, **kw: None)
        wiki.execute_action("wiki_delete", path="/a.md")
        pg_conn.execute(text("UPDATE task_dedup SET attempt_count = 1 WHERE idempotency_key LIKE 'purge-wiki:%'"))
        monkeypatch.setattr(tasks.reembed_wiki_page, "delay", run_now)

        sent = []
        for hours in (2, WIKI_CHAIN_IDLE_HOURS + 1):
            pg_conn.execute(
                text("UPDATE task_dedup SET created_at = clock_timestamp() - make_interval(hours => :h) "
                     "WHERE idempotency_key LIKE 'purge-wiki:%' AND status = 'pending'"),
                {"h": hours},
            )
            cache._redis_instance.keys.clear()
            sent.append(reconcile()["wiki_purges_requeued"])

        # Still possibly queued at two hours; over once idle past the limit.
        assert sent == [0, 1]
        assert wiki.store.indexed() == set()


def _set_claims_age(pg_conn, prefix: str, *, minutes: int) -> None:
    """Make the ``task_dedup`` rows whose key starts with ``prefix`` claimed ``minutes`` ago."""
    from sqlalchemy import text

    pg_conn.execute(
        text("UPDATE task_dedup SET created_at = clock_timestamp() - make_interval(mins => :m) "
             "WHERE idempotency_key LIKE :prefix || '%'"),
        {"m": minutes, "prefix": prefix},
    )


def _shift_claims(pg_conn, prefix: str, *, minutes: int) -> None:
    """Move the ``task_dedup`` rows whose key starts with ``prefix`` ``minutes`` into the past."""
    from sqlalchemy import text

    pg_conn.execute(
        text("UPDATE task_dedup SET created_at = created_at - make_interval(mins => :m) "
             "WHERE idempotency_key LIKE :prefix || '%'"),
        {"m": minutes, "prefix": prefix},
    )


def _claim_keys(pg_conn, prefix: str) -> list:
    from sqlalchemy import text

    return [tuple(row) for row in pg_conn.execute(
        text("SELECT idempotency_key, status, task_id FROM task_dedup WHERE idempotency_key LIKE :prefix || '%' "
             "ORDER BY idempotency_key"),
        {"prefix": prefix},
    ).fetchall()]


@pytest.mark.unit
class TestAClaimSentAgainAfterItsSendFailed:
    """The reconciler's resend of an unsent claim restarts the claim's clock: the chain it starts is judged
    from the resend, not from a claim the broker never took."""

    @staticmethod
    def _broker_down(*args, **kwargs):
        raise ConnectionError("broker unavailable")

    def test_a_purge_unsent_past_the_idle_limit_is_sent_once_while_its_message_waits(
        self, wiki, reconcile, pg_conn, monkeypatch,
    ):
        import docsgpt.cache as cache
        from docsgpt.api.user import tasks
        from docsgpt.api.user.reconciliation import WIKI_CHAIN_IDLE_HOURS

        wiki.execute_action("wiki_create", path="/a.md", content="alpha")
        monkeypatch.setattr(tasks.reembed_wiki_page, "delay", self._broker_down)
        wiki.execute_action("wiki_delete", path="/a.md")
        _set_claims_age(pg_conn, "purge-wiki:", minutes=(WIKI_CHAIN_IDLE_HOURS + 1) * 60)

        queued = []
        monkeypatch.setattr(tasks.reembed_wiki_page, "delay", lambda *a, **kw: queued.append(kw["idempotency_key"]))
        assert reconcile()["wiki_purges_requeued"] == 1
        # Five minutes on, the message still waits in the queue.
        cache._redis_instance.keys.clear()
        assert reconcile()["wiki_purges_requeued"] == 0

        assert len(queued) == 1
        [(key, status, task_id)] = _claim_keys(pg_conn, "purge-wiki:")
        assert (key, status) == (queued[0], "pending") and task_id != "unsent"

    def test_a_page_whose_resend_stayed_unsent_past_the_idle_limit_is_sent_once_while_its_message_waits(
        self, wiki, reconcile, pg_conn, monkeypatch,
    ):
        import docsgpt.cache as cache
        from docsgpt.api.user import tasks
        from docsgpt.api.user.reconciliation import WIKI_CHAIN_IDLE_HOURS

        monkeypatch.setattr(tasks.reembed_wiki_page, "delay", self._broker_down)
        wiki.execute_action("wiki_create", path="/a.md", content="alpha")
        _age_pages(pg_conn)
        # The sweep claims the page's re-embed, and its send fails too.
        assert reconcile()["wiki_pages_requeued"] == 0
        [(_key, _status, task_id)] = _claim_keys(pg_conn, "reembed-wiki:")
        assert task_id == "unsent"
        _set_claims_age(pg_conn, "reembed-wiki:", minutes=(WIKI_CHAIN_IDLE_HOURS + 1) * 60)

        queued = []
        monkeypatch.setattr(tasks.reembed_wiki_page, "delay", lambda *a, **kw: queued.append(kw["idempotency_key"]))
        cache._redis_instance.keys.clear()
        assert reconcile()["wiki_pages_requeued"] == 1
        cache._redis_instance.keys.clear()
        assert reconcile()["wiki_pages_requeued"] == 0

        assert len(queued) == 1
        assert [row[0] for row in _claim_keys(pg_conn, "reembed-wiki:")] == queued

    def test_a_purge_unsent_through_a_day_long_broker_outage_is_kept_and_sent_once_the_broker_is_back(
        self, wiki, reconcile, pg_conn, monkeypatch,
    ):
        import docsgpt.cache as cache
        from docsgpt.api.user import tasks
        from docsgpt.storage.db.repositories.idempotency import IdempotencyRepository

        wiki.execute_action("wiki_create", path="/a.md", content="alpha")
        tries = []

        def broker_down(*args, **kwargs):
            tries.append(kwargs["idempotency_key"])
            raise ConnectionError("broker unavailable")

        run_now = tasks.reembed_wiki_page.delay
        monkeypatch.setattr(tasks.reembed_wiki_page, "delay", broker_down)
        wiki.execute_action("wiki_delete", path="/a.md")
        assert len(tries) == 1

        # Five hours between sweeps, 25 hours in all: each sweep tries once, and the one right after waits.
        for _ in range(5):
            _shift_claims(pg_conn, "purge-wiki:", minutes=5 * 60)
            cache._redis_instance.keys.clear()
            assert reconcile()["wiki_purges_requeued"] == 0
            cache._redis_instance.keys.clear()
            assert reconcile()["wiki_purges_requeued"] == 0
            IdempotencyRepository(pg_conn).cleanup_expired()
        assert len(tries) == 6
        [(key, status, task_id)] = _claim_keys(pg_conn, "purge-wiki:")
        assert (status, task_id) == ("pending", "unsent")

        monkeypatch.setattr(tasks.reembed_wiki_page, "delay", run_now)
        _shift_claims(pg_conn, "purge-wiki:", minutes=16)
        cache._redis_instance.keys.clear()
        assert reconcile()["wiki_purges_requeued"] == 1
        assert wiki.store.indexed() == set() == wiki.pages()
        assert _claim_keys(pg_conn, "purge-wiki:")[0][:2] == (key, "completed")

    def test_a_claim_no_sweep_takes_is_still_cleaned_up_after_the_dedup_window(self, wiki, pg_conn, monkeypatch):
        from docsgpt.api.user import tasks
        from docsgpt.storage.db.repositories.idempotency import IdempotencyRepository

        wiki.execute_action("wiki_create", path="/a.md", content="alpha")
        monkeypatch.setattr(tasks.reembed_wiki_page, "delay", self._broker_down)
        wiki.execute_action("wiki_delete", path="/a.md")
        _set_claims_age(pg_conn, "purge-wiki:", minutes=23 * 60)
        IdempotencyRepository(pg_conn).cleanup_expired()
        assert len(_claim_keys(pg_conn, "purge-wiki:")) == 1

        _set_claims_age(pg_conn, "purge-wiki:", minutes=24 * 60 + 1)
        IdempotencyRepository(pg_conn).cleanup_expired()
        assert _claim_keys(pg_conn, "purge-wiki:") == []

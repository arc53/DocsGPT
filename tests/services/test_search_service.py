"""Unit tests for docsgpt/services/search_service.py.

Tests exercise the service function in isolation — AgentsRepository is
stubbed via a patched ``db_readonly`` context manager, and
``VectorCreator.create_vectorstore`` is patched to return a fake
vectorstore. No Flask app context, no real DB, no real embeddings.
"""

import importlib.util
import os
import subprocess
import sys
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

from docsgpt.services.search_service import (
    InvalidAPIKey,
    SearchFailed,
    _authorized_source_ids,
    _collect_source_ids,
    search,
)


@contextmanager
def _fake_db_readonly(agent_data):
    """Patch ``db_readonly`` so ``AgentsRepository.find_by_key`` returns ``agent_data``."""
    agents_repo = MagicMock()
    agents_repo.find_by_key.return_value = agent_data

    @contextmanager
    def _yield_conn():
        yield MagicMock()

    with patch(
        "docsgpt.api.user.resource_access.ref_principal", return_value="owner"
    ), patch(
        "docsgpt.services.search_service.db_readonly", _yield_conn
    ), patch(
        "docsgpt.services.search_service.AgentsRepository",
        return_value=agents_repo,
    ):
        yield


@pytest.mark.unit
class TestCollectSourceIds:
    def test_empty_when_no_sources(self):
        assert _collect_source_ids({}) == []

    def test_returns_extra_source_ids(self):
        agent = {"extra_source_ids": ["s1", "s2"], "source_id": "legacy"}
        assert _collect_source_ids(agent) == ["s1", "s2"]

    def test_falls_back_to_single_source_id(self):
        agent = {"extra_source_ids": [], "source_id": "s1"}
        assert _collect_source_ids(agent) == ["s1"]

    def test_skips_empty_entries_in_extra(self):
        agent = {"extra_source_ids": ["", None, "s1"], "source_id": "fallback"}
        assert _collect_source_ids(agent) == ["s1"]


@pytest.mark.unit
class TestSearchInvalidAPIKey:
    def test_raises_when_key_unknown(self):
        with _fake_db_readonly(None):
            with pytest.raises(InvalidAPIKey):
                search("does-not-exist", "hello", 5)

    def test_a_deactivated_owners_key_is_paused(self):
        from docsgpt.api.owner_pause import AgentPausedError

        agent = {"id": "a1", "user_id": "owner", "source_id": "s1"}
        with _fake_db_readonly(agent), patch(
            "docsgpt.api.owner_pause.any_deactivated", return_value=True
        ):
            with pytest.raises(AgentPausedError):
                search("k", "hello", 5)

    def test_raises_search_failed_on_db_error(self):
        @contextmanager
        def _yield_conn():
            yield MagicMock()

        agents_repo = MagicMock()
        agents_repo.find_by_key.side_effect = RuntimeError("db down")

        with patch(
            "docsgpt.services.search_service.db_readonly", _yield_conn
        ), patch(
            "docsgpt.services.search_service.AgentsRepository",
            return_value=agents_repo,
        ):
            with pytest.raises(SearchFailed):
                search("any-key", "hello", 5)


@pytest.mark.unit
class TestSearchEmptyWhenNoSources:
    def test_returns_empty_when_agent_has_no_sources(self):
        with _fake_db_readonly(
            {"extra_source_ids": [], "source_id": None, "user_id": "owner"}
        ):
            assert search("k", "q", 5) == []

    def test_returns_empty_for_zero_chunks_without_db_lookup(self):
        with patch("docsgpt.services.search_service.db_readonly") as mock_db:
            assert search("k", "q", 0) == []
        mock_db.assert_not_called()

    def test_returns_empty_for_negative_chunks_without_db_lookup(self):
        with patch("docsgpt.services.search_service.db_readonly") as mock_db:
            assert search("k", "q", -1) == []
        mock_db.assert_not_called()


@pytest.mark.unit
class TestSearchChunksBound:
    """``chunks`` comes from a key holder: bounded before any source is asked."""

    @staticmethod
    def _asked(chunks):
        """The ``chunks`` ``search`` hands ``_search_sources`` for ``chunks``."""
        agent = {"source_id": "src-1", "extra_source_ids": [], "user_id": "owner"}
        with _fake_db_readonly(agent), patch(
            "docsgpt.services.search_service._search_sources", return_value=[]
        ) as searched:
            search("k", "q", chunks)
        return searched.call_args.args[2]

    def test_a_huge_chunks_is_capped(self):
        from docsgpt.services.search_service import SEARCH_MAX_CHUNKS

        assert SEARCH_MAX_CHUNKS == 50
        assert self._asked(1_000_000) == SEARCH_MAX_CHUNKS

    def test_a_chunks_within_the_cap_is_kept(self):
        assert self._asked(50) == 50
        assert self._asked(7) == 7

    def test_a_numeric_string_is_read_as_a_number(self):
        assert self._asked("7") == 7

    @pytest.mark.parametrize("value", ["many", None, [3]])
    def test_a_chunks_that_is_no_number_falls_back_to_the_default(self, value):
        assert self._asked(value) == 5

    @pytest.mark.parametrize("value", [float("inf"), float("-inf")])
    def test_an_infinite_chunks_falls_back_to_the_default(self, value):
        # JSON ``1e309`` reads as inf, which ``int()`` refuses with OverflowError.
        assert self._asked(value) == 5

    def test_the_chat_path_keeps_its_own_cap(self):
        from docsgpt.api.answer.services.stream_processor import _clamp_chunks

        assert _clamp_chunks(1_000_000) == 500
        assert _clamp_chunks(1_000_000, cap=50) == 50
        assert _clamp_chunks(-3, cap=50) == 0


@pytest.mark.unit
class TestSearchResults:
    @pytest.mark.parametrize("document_format", ["dict", "document", "langchain"])
    def test_distinct_passages_with_shared_prefix_are_retained(self, document_format):
        if document_format == "langchain" and not os.environ.get("DOCSGPT_TEST_LANGCHAIN_CHILD"):
            if importlib.util.find_spec("langchain_core") is None:
                pytest.skip("langchain_core is not installed")
            # Import LangChain only in a child process so its modules cannot leak into other tests.
            node = f"{__file__}::TestSearchResults::test_distinct_passages_with_shared_prefix_are_retained[langchain]"
            result = subprocess.run(
                [sys.executable, "-m", "pytest", node, "-q", "--tb=short"],
                env={**os.environ, "DOCSGPT_TEST_LANGCHAIN_CHILD": "1"},
                capture_output=True,
                text=True,
                timeout=120,
            )
            assert result.returncode == 0, result.stdout + result.stderr
            return

        from docsgpt.services import search_service

        prefix = "P" * 200
        texts = [prefix + suffix for suffix in (" 30 days", " 60 days", " 90 days", " extra")]
        metadata = [
            {"title": "Manual", "source": "manual.pdf", "doc_id": "doc-1"},
            {"title": "Manual", "source": "manual.pdf", "doc_id": "doc-1"},
            {"title": "Other", "source": "other.pdf", "url": "https://example.com/other", "doc_id": "doc-2"},
            {"title": "Extra", "source": "extra.pdf"},
        ]

        def hit(text, meta):
            if document_format == "langchain":
                document = pytest.importorskip("langchain_core.documents").Document
                return document(page_content=text, metadata=meta)
            if document_format == "document":
                from docsgpt.vectorstore.document_class import Document

                return Document(page_content=text, metadata=meta)
            return {"text": text, "metadata": meta}

        hits = [hit(text, meta) for text, meta in zip(texts, metadata)]
        duplicate = hit(texts[0], {"title": "Duplicate", "source": "duplicate.pdf"})
        origins = []
        with patch.object(search_service, "_fetch_sources", return_value=[hits[:2], [duplicate, *hits[2:]]]), patch.object(
            search_service, "_apply_links"
        ) as apply_links:
            results = search_service._search_sources("refund", ["a", "b"], 3, origins=origins)

        assert [result["text"] for result in results] == texts[:3]
        assert [result["title"] for result in results] == ["Manual", "Manual", "Other"]
        assert [result["source"] for result in results] == ["manual.pdf", "manual.pdf", "other.pdf"]
        assert origins == ["a", "a", "b"]
        assert apply_links.call_args.args[0] == [(results[2], "b", metadata[2])]

    def test_returns_hit_shape(self):
        agent = {"source_id": "src-1", "extra_source_ids": [], "user_id": "owner"}
        fake_vs = MagicMock()
        fake_vs.search.return_value = [
            {
                "text": "Test content",
                "metadata": {"title": "Test Title", "source": "/path/to/doc"},
            }
        ]
        with _fake_db_readonly(agent), patch(
            "docsgpt.services.search_service.VectorCreator.create_vectorstore",
            return_value=fake_vs,
        ):
            results = search("k", "q", 5)
        assert results == [
            {"text": "Test content", "title": "Test Title", "source": "/path/to/doc"}
        ]

    def test_handles_langchain_document_format(self):
        agent = {"source_id": "src-1", "extra_source_ids": [], "user_id": "owner"}
        lc_doc = MagicMock()
        lc_doc.page_content = "Langchain content"
        lc_doc.metadata = {"title": "LC Title", "source": "/lc/path"}

        fake_vs = MagicMock()
        fake_vs.search.return_value = [lc_doc]

        with _fake_db_readonly(agent), patch(
            "docsgpt.services.search_service.VectorCreator.create_vectorstore",
            return_value=fake_vs,
        ):
            results = search("k", "q", 5)
        assert len(results) == 1
        assert results[0]["text"] == "Langchain content"
        assert results[0]["title"] == "LC Title"

    def test_respects_chunks_cap(self):
        agent = {"source_id": "src-1", "extra_source_ids": [], "user_id": "owner"}
        docs = [
            {"text": f"Content {i}", "metadata": {"title": f"T{i}"}}
            for i in range(10)
        ]
        fake_vs = MagicMock()
        fake_vs.search.return_value = docs

        with _fake_db_readonly(agent), patch(
            "docsgpt.services.search_service.VectorCreator.create_vectorstore",
            return_value=fake_vs,
        ):
            results = search("k", "q", 3)
        assert len(results) == 3

    def test_deduplicates_results_by_exact_content(self):
        agent = {"source_id": "src-1", "extra_source_ids": [], "user_id": "owner"}
        dup_text = "Duplicate content " * 20
        docs = [
            {"text": dup_text, "metadata": {"title": "T1"}},
            {"text": dup_text, "metadata": {"title": "T2"}},
            {"text": "Unique content", "metadata": {"title": "T3"}},
        ]
        fake_vs = MagicMock()
        fake_vs.search.return_value = docs

        with _fake_db_readonly(agent), patch(
            "docsgpt.services.search_service.VectorCreator.create_vectorstore",
            return_value=fake_vs,
        ):
            results = search("k", "q", 5)
        assert len(results) == 2

    def test_skips_broken_source_and_returns_from_healthy_ones(self):
        # Two sources — the first raises, the second returns a doc. The
        # caller should still get the healthy source's result.
        agent = {
            "extra_source_ids": ["broken", "ok"],
            "source_id": None,
            "user_id": "owner",
        }
        healthy_vs = MagicMock()
        healthy_vs.search.return_value = [
            {"text": "ok content", "metadata": {"title": "Ok"}}
        ]

        def create_vs(store, source_id, key):
            if source_id == "broken":
                raise RuntimeError("vector index missing")
            return healthy_vs

        with _fake_db_readonly(agent), patch(
            "docsgpt.services.search_service.VectorCreator.create_vectorstore",
            side_effect=create_vs,
        ):
            results = search("k", "q", 5)
        assert len(results) == 1
        assert results[0]["text"] == "ok content"

    def test_uses_filename_when_title_missing(self):
        agent = {"source_id": "src-1", "extra_source_ids": [], "user_id": "owner"}
        fake_vs = MagicMock()
        fake_vs.search.return_value = [
            {"text": "body", "metadata": {"filename": "document.pdf"}}
        ]
        with _fake_db_readonly(agent), patch(
            "docsgpt.services.search_service.VectorCreator.create_vectorstore",
            return_value=fake_vs,
        ):
            results = search("k", "q", 5)
        assert results[0]["title"] == "document.pdf"

    def test_untitled_never_the_text_as_last_resort(self):
        agent = {"source_id": "src-1", "extra_source_ids": [], "user_id": "owner"}
        fake_vs = MagicMock()
        fake_vs.search.return_value = [
            {"text": "Content without any title metadata at all", "metadata": {}}
        ]
        with _fake_db_readonly(agent), patch(
            "docsgpt.services.search_service.VectorCreator.create_vectorstore",
            return_value=fake_vs,
        ):
            results = search("k", "q", 5)
        assert results[0]["title"] == "Untitled"

    def test_a_title_with_a_slash_stays_whole(self):
        agent = {"source_id": "src-1", "extra_source_ids": [], "user_id": "owner"}
        fake_vs = MagicMock()
        fake_vs.search.return_value = [{"text": "body", "metadata": {"title": "API / Authentication"}}]
        with _fake_db_readonly(agent), patch(
            "docsgpt.services.search_service.VectorCreator.create_vectorstore",
            return_value=fake_vs,
        ):
            results = search("k", "q", 5)
        assert results[0]["title"] == "API / Authentication"

    def test_skips_empty_source_ids(self):
        # ``source_id=" "`` only — after strip() this leaves no real source.
        agent = {"extra_source_ids": ["  ", ""], "source_id": None}
        with _fake_db_readonly(agent), patch(
            "docsgpt.services.search_service.VectorCreator.create_vectorstore"
        ) as mock_create:
            results = search("k", "q", 5)
        mock_create.assert_not_called()
        assert results == []


@pytest.mark.unit
class TestSourceAuthorization:
    """Source ids stored on an agent row are re-resolved, not trusted.

    ``/api/share`` used to resolve a client-supplied source with no ownership
    predicate and bake it into the agent it created; this service then searched
    it and returned another tenant's documents. The share route is fixed, but a
    row written before that — or by any future write path with the same gap —
    would still be live here.
    """

    def _agent(self, **kw):
        return {"id": "agent-1", "user_id": "owner", "extra_source_ids": [], **kw}

    def test_readable_sources_pass_through(self, monkeypatch):
        import docsgpt.api.user.resource_access as ra

        monkeypatch.setattr(ra, "ref_principal", lambda *a, **k: "owner")
        agent = self._agent(extra_source_ids=["s1", "s2"])
        assert _authorized_source_ids(None, agent, ["s1", "s2"]) == ["s1", "s2"]

    def test_foreign_source_is_dropped(self, monkeypatch):
        import docsgpt.api.user.resource_access as ra

        monkeypatch.setattr(ra, "ref_principal", lambda conn, h, agent, k, sid: "owner" if sid == "mine" else None)
        agent = self._agent()
        assert _authorized_source_ids(None, agent, ["mine", "theirs"]) == ["mine"]

    def test_team_shared_source_is_kept(self, monkeypatch):
        """A grant is legitimate access; only unreadable ids are dropped."""
        import docsgpt.api.user.resource_access as ra

        monkeypatch.setattr(ra, "ref_principal", lambda *a, **k: "owner")
        agent = self._agent(user_id="grantee")
        assert _authorized_source_ids(None, agent, ["shared"]) == ["shared"]

    def test_agent_without_owner_searches_nothing(self):
        agent = {"id": "agent-1", "extra_source_ids": ["s1"]}
        assert _authorized_source_ids(None, agent, ["s1"]) == []

    def test_check_failure_fails_closed(self, monkeypatch):
        import docsgpt.api.user.resource_access as ra

        def _boom(*a, **k):
            raise RuntimeError("db down")

        monkeypatch.setattr(ra, "ref_principal", _boom)
        assert _authorized_source_ids(None, self._agent(), ["s1"]) == []


def _serial_search_sources(query, source_ids, chunks):
    """The pre-fan-out ``_search_sources``, kept as a parity oracle."""
    from docsgpt.services.search_service import VectorCreator, settings

    if chunks <= 0 or not source_ids:
        return []

    results = []
    chunks_per_source = max(1, chunks // len(source_ids))
    seen_texts = set()

    for source_id in source_ids:
        if not source_id or not source_id.strip():
            continue
        try:
            docsearch = VectorCreator.create_vectorstore(
                settings.VECTOR_STORE, source_id, settings.EMBEDDINGS_KEY
            )
            docs = docsearch.search(query, k=chunks_per_source * 2)
            for doc in docs:
                if len(results) >= chunks:
                    break
                if hasattr(doc, "page_content") and hasattr(doc, "metadata"):
                    page_content = doc.page_content
                    metadata = doc.metadata
                else:
                    page_content = doc.get("text", doc.get("page_content", ""))
                    metadata = doc.get("metadata", {})
                if page_content in seen_texts:
                    continue
                seen_texts.add(page_content)
                from docsgpt.retriever.labels import display_title

                title = display_title(metadata)
                source = metadata.get("source", source_id)
                results.append(
                    {"text": page_content, "title": title, "source": source}
                )
            if len(results) >= chunks:
                break
        except Exception:
            continue

    return results[:chunks]


def _make_embedder(vector=(0.1, 0.2, 0.3)):
    embedder = MagicMock()
    embedder.embed_query = MagicMock(return_value=list(vector))
    return embedder


def _make_store(embedder, docs=None):
    store = MagicMock()
    store._embedding = embedder
    store.search.return_value = list(docs or [])
    return store


def _no_embedder_store(docs=None):
    """A store exposing no reachable embeddings object."""
    store = MagicMock()
    store._embedding = None
    store._embeddings = None
    store.embeddings = None
    store._get_embeddings = MagicMock(side_effect=AttributeError("nope"))
    store.search.return_value = list(docs or [])
    return store


def _run_search_sources(query, source_ids, chunks, stores, serial=False):
    """Run ``_search_sources`` (or its serial oracle) against ``stores``."""
    from docsgpt.services import search_service

    impl = _serial_search_sources if serial else search_service._search_sources
    with patch(
        "docsgpt.services.search_service.VectorCreator.create_vectorstore",
        side_effect=lambda _type, source_id, _key: stores[source_id],
    ):
        return impl(query, source_ids, chunks)


@pytest.mark.unit
class TestSearchSourcesFanOut:
    """Multi-source search: one query embedding, one bounded fan-out."""

    def test_query_is_embedded_once_across_three_sources(self):
        embedder = _make_embedder()
        stores = {
            src: _make_store(embedder, [{"text": f"hit {src}", "metadata": {}}])
            for src in ("a", "b", "c")
        }

        results = _run_search_sources("q", ["a", "b", "c"], 5, stores)

        assert len(results) == 3
        embedder.embed_query.assert_called_once_with("q")

    def test_every_store_receives_the_same_vector(self):
        embedder = _make_embedder()
        stores = {
            src: _make_store(embedder, [{"text": f"hit {src}", "metadata": {}}])
            for src in ("a", "b", "c")
        }

        _run_search_sources("q", ["a", "b", "c"], 5, stores)

        vectors = [
            store.search.call_args.kwargs["query_vector"] for store in stores.values()
        ]
        assert vectors == [[0.1, 0.2, 0.3]] * 3

    def test_k_per_source_is_unchanged(self):
        embedder = _make_embedder()
        stores = {src: _make_store(embedder) for src in ("a", "b", "c")}

        _run_search_sources("q", ["a", "b", "c"], 6, stores)

        for store in stores.values():
            assert store.search.call_args.kwargs["k"] == 4

    def test_output_matches_the_serial_implementation(self):
        """Parity: order, dedupe and the ``chunks`` cap are byte-identical."""
        duplicate = "shared chunk " * 30

        def _stores():
            embedder = _make_embedder()
            return {
                "a": _make_store(
                    embedder,
                    [
                        {"text": "a-0", "metadata": {"title": "A0", "source": "/a0"}},
                        {"text": duplicate, "metadata": {"title": "dup"}},
                        {"text": "a-2", "metadata": {"filename": "a2.pdf"}},
                    ],
                ),
                "b": _make_store(
                    embedder,
                    [
                        {"text": duplicate, "metadata": {"title": "dup again"}},
                        {"text": duplicate + " distinct suffix", "metadata": {"title": "distinct"}},
                        {"text": "b-1", "metadata": {}},
                    ],
                ),
                "c": _make_store(
                    embedder,
                    [
                        {"text": "c-0", "metadata": {"post_title": "x/y/C0"}},
                        {"text": "c-1", "metadata": {"title": 42}},
                    ],
                ),
            }

        for chunks in (1, 3, 5, 6, 12):
            serial = _run_search_sources("q", ["a", "b", "c"], chunks, _stores(), serial=True)
            parallel = _run_search_sources("q", ["a", "b", "c"], chunks, _stores())
            assert parallel == serial, f"mismatch at chunks={chunks}"

    def test_langchain_documents_match_the_serial_implementation(self):
        def _stores():
            embedder = _make_embedder()
            stores = {}
            for src in ("a", "b"):
                doc = MagicMock()
                doc.page_content = f"content {src}"
                doc.metadata = {"title": f"path/to/{src}", "source": f"/{src}"}
                stores[src] = _make_store(embedder, [doc])
            return stores

        serial = _run_search_sources("q", ["a", "b"], 4, _stores(), serial=True)
        parallel = _run_search_sources("q", ["a", "b"], 4, _stores())
        assert parallel == serial
        # A title is a name, not a path: it stays whole (finding 10).
        assert [r["title"] for r in parallel] == ["path/to/a", "path/to/b"]

    def test_results_keep_source_order_when_a_slow_source_is_first(self):
        import time

        embedder = _make_embedder()
        delays = {"a": 0.06, "b": 0.0, "c": 0.0}

        def _factory(src):
            def _search(*_args, **_kwargs):
                time.sleep(delays[src])
                return [{"text": f"hit {src}", "metadata": {}}]

            return _search

        stores = {}
        for src in ("a", "b", "c"):
            store = _make_store(embedder)
            store.search.side_effect = _factory(src)
            stores[src] = store

        results = _run_search_sources("q", ["a", "b", "c"], 6, stores)

        assert [r["text"] for r in results] == ["hit a", "hit b", "hit c"]

    def test_sources_are_searched_concurrently(self):
        """The barrier only clears if three searches overlap."""
        import threading

        barrier = threading.Barrier(3, timeout=10)
        embedder = _make_embedder()

        def _factory(src):
            def _search(*_args, **_kwargs):
                barrier.wait()
                return [{"text": f"hit {src}", "metadata": {}}]

            return _search

        stores = {}
        for src in ("a", "b", "c"):
            store = _make_store(embedder)
            store.search.side_effect = _factory(src)
            stores[src] = store

        results = _run_search_sources("q", ["a", "b", "c"], 6, stores)

        assert [r["text"] for r in results] == ["hit a", "hit b", "hit c"]

    def test_single_source_skips_the_pool(self):
        import threading

        main_thread = threading.current_thread().name
        seen = []
        embedder = _make_embedder()
        store = _make_store(embedder)
        store.search.side_effect = lambda *_a, **_k: (
            seen.append(threading.current_thread().name),
            [{"text": "only", "metadata": {}}],
        )[1]

        results = _run_search_sources("q", ["a"], 5, {"a": store})

        assert [r["text"] for r in results] == ["only"]
        assert seen == [main_thread]

    def test_one_failing_search_does_not_kill_the_others(self):
        embedder = _make_embedder()
        stores = {
            src: _make_store(embedder, [{"text": f"hit {src}", "metadata": {}}])
            for src in ("a", "b", "c")
        }
        stores["b"].search.side_effect = RuntimeError("index missing")

        results = _run_search_sources("q", ["a", "b", "c"], 6, stores)

        assert [r["text"] for r in results] == ["hit a", "hit c"]

    def test_failing_first_store_does_not_kill_the_others(self):
        embedder = _make_embedder()
        stores = {
            src: _make_store(embedder, [{"text": f"hit {src}", "metadata": {}}])
            for src in ("a", "b", "c")
        }

        def _create(_type, source_id, _key):
            if source_id == "a":
                raise RuntimeError("connection failed")
            return stores[source_id]

        from docsgpt.services import search_service

        with patch(
            "docsgpt.services.search_service.VectorCreator.create_vectorstore",
            side_effect=_create,
        ):
            results = search_service._search_sources("q", ["a", "b", "c"], 6)

        assert [r["text"] for r in results] == ["hit b", "hit c"]

    def test_no_embedder_means_no_query_vector_kwarg(self):
        stores = {
            src: _no_embedder_store([{"text": f"hit {src}", "metadata": {}}])
            for src in ("a", "b")
        }

        results = _run_search_sources("q", ["a", "b"], 6, stores)

        assert [r["text"] for r in results] == ["hit a", "hit b"]
        for store in stores.values():
            assert "query_vector" not in store.search.call_args.kwargs

    def test_embedding_failure_falls_back_to_per_store_embedding(self):
        embedder = MagicMock()
        embedder.embed_query = MagicMock(side_effect=RuntimeError("model down"))
        stores = {
            src: _make_store(embedder, [{"text": f"hit {src}", "metadata": {}}])
            for src in ("a", "b")
        }

        results = _run_search_sources("q", ["a", "b"], 6, stores)

        assert [r["text"] for r in results] == ["hit a", "hit b"]
        for store in stores.values():
            assert "query_vector" not in store.search.call_args.kwargs

    def test_blank_source_ids_are_skipped_but_still_split_the_budget(self):
        """Blank ids build no store, yet ``chunks_per_source`` counts them."""
        embedder = _make_embedder()
        stores = {"a": _make_store(embedder, [{"text": "hit a", "metadata": {}}])}

        from docsgpt.services import search_service

        with patch(
            "docsgpt.services.search_service.VectorCreator.create_vectorstore",
            side_effect=lambda _t, source_id, _k: stores[source_id],
        ):
            results = search_service._search_sources("q", ["  ", "a", ""], 6)

        assert [r["text"] for r in results] == ["hit a"]
        assert stores["a"].search.call_args.kwargs["k"] == 4

    def test_all_blank_source_ids_build_no_store(self):
        from docsgpt.services import search_service

        with patch(
            "docsgpt.services.search_service.VectorCreator.create_vectorstore"
        ) as mock_create:
            assert search_service._search_sources("q", ["  ", ""], 5) == []
        mock_create.assert_not_called()

    def test_zero_chunks_short_circuits(self):
        from docsgpt.services import search_service

        with patch(
            "docsgpt.services.search_service.VectorCreator.create_vectorstore"
        ) as mock_create:
            assert search_service._search_sources("q", ["a"], 0) == []
        mock_create.assert_not_called()


def _no_worker_error():
    """What the delegated embedder raises when no worker answers (``embeddings_delegated._send``)."""
    try:
        raise RuntimeError("Embedding request to the Celery worker timed out or failed") from TimeoutError()
    except RuntimeError as wrapped:
        return wrapped


@pytest.mark.unit
class TestSearchWhenTheQueryCannotBeEmbedded:
    """A failed query embed is an error, not "no results"; a source with no index is not."""

    def test_no_worker_raises_search_failed(self):
        embedder = MagicMock()
        embedder.embed_query = MagicMock(side_effect=_no_worker_error())
        stores = {src: _make_store(embedder, [{"text": f"hit {src}", "metadata": {}}]) for src in ("a", "b")}

        with pytest.raises(SearchFailed):
            _run_search_sources("q", ["a", "b"], 6, stores)
        for store in stores.values():
            store.search.assert_not_called()

    def test_a_failed_embed_with_every_store_failing_after_it_raises(self):
        embedder = MagicMock()
        embedder.embed_query = MagicMock(side_effect=ValueError("bad embedding response"))
        stores = {src: _make_store(embedder) for src in ("a", "b")}
        for store in stores.values():
            store.search.side_effect = ValueError("bad embedding response")

        with pytest.raises(SearchFailed):
            _run_search_sources("q", ["a", "b"], 6, stores)

    def test_a_failed_embed_with_a_store_that_still_answers_returns_its_hits(self):
        embedder = MagicMock()
        embedder.embed_query = MagicMock(side_effect=ValueError("bad embedding response"))
        stores = {src: _make_store(embedder, [{"text": f"hit {src}", "metadata": {}}]) for src in ("a", "b")}
        stores["a"].search.side_effect = ValueError("bad embedding response")

        results = _run_search_sources("q", ["a", "b"], 6, stores)

        assert [r["text"] for r in results] == ["hit b"]

    def test_a_source_with_no_index_yet_still_returns_an_empty_list(self):
        agent = {"source_id": "src-1", "extra_source_ids": [], "user_id": "owner"}
        with _fake_db_readonly(agent), patch(
            "docsgpt.services.search_service.VectorCreator.create_vectorstore",
            side_effect=FileNotFoundError("Index files not found in storage at indexes/src-1"),
        ):
            assert search("k", "q", 5) == []

    def test_a_first_source_with_no_index_does_not_hide_a_failed_embed(self):
        embedder = MagicMock()
        embedder.embed_query = MagicMock(side_effect=_no_worker_error())
        indexed = _make_store(embedder, [{"text": "hit", "metadata": {}}])

        def _create(_type, source_id, _key):
            if source_id == "no-index":
                raise FileNotFoundError("Index files not found in storage at indexes/no-index")
            return indexed

        from docsgpt.services import search_service

        with patch(
            "docsgpt.services.search_service.VectorCreator.create_vectorstore", side_effect=_create
        ), pytest.raises(SearchFailed):
            search_service._search_sources("q", ["no-index", "indexed"], 6)
        indexed.search.assert_not_called()
        assert embedder.embed_query.call_count == 1

    def test_a_first_source_with_no_index_still_searches_the_next_with_one_embed(self):
        embedder = _make_embedder()
        stores = {src: _make_store(embedder, [{"text": f"hit {src}", "metadata": {}}]) for src in ("b", "c")}

        def _create(_type, source_id, _key):
            if source_id == "no-index":
                raise FileNotFoundError("Index files not found in storage at indexes/no-index")
            return stores[source_id]

        from docsgpt.services import search_service

        with patch("docsgpt.services.search_service.VectorCreator.create_vectorstore", side_effect=_create):
            results = search_service._search_sources("q", ["no-index", "b", "c"], 6)

        assert sorted(r["text"] for r in results) == ["hit b", "hit c"]
        assert embedder.embed_query.call_count == 1

    def test_only_sources_with_no_index_still_return_an_empty_list(self):
        from docsgpt.services import search_service

        with patch(
            "docsgpt.services.search_service.VectorCreator.create_vectorstore",
            side_effect=FileNotFoundError("Index files not found"),
        ):
            assert search_service._search_sources("q", ["a", "b"], 6) == []

    def test_search_raises_search_failed_when_no_worker_embeds_the_query(self):
        agent = {"source_id": "src-1", "extra_source_ids": [], "user_id": "owner"}
        embedder = MagicMock()
        embedder.embed_query = MagicMock(side_effect=_no_worker_error())
        with _fake_db_readonly(agent), patch(
            "docsgpt.services.search_service.VectorCreator.create_vectorstore",
            return_value=_make_store(embedder, [{"text": "hit", "metadata": {}}]),
        ), pytest.raises(SearchFailed):
            search("k", "q", 5)


NAMED_ID = "11111111-1111-1111-1111-111111111111"
CODE_QUERY = "How do I set up X1241241?"


def _named_store(usual=6, named=4, capabilities=frozenset({"filtered_search"})):
    """A store that filters in its search: the named document's passages when asked for ids, else the usual ones."""
    store = _make_store(_make_embedder())
    store.capabilities.return_value = set(capabilities)
    usual_hits = [{"text": f"usual {i}", "metadata": {"title": "Guide", "source": "guide.md"}} for i in range(usual)]
    named_hits = [
        {"text": f"named {i}", "metadata": {"title": "X1241241 Manual", "source": "x.md", "doc_id": NAMED_ID}}
        for i in range(named)
    ]
    store.search.side_effect = lambda q, **kw: list(named_hits if kw.get("doc_ids") else usual_hits)
    return store


@contextmanager
def _named(named=frozenset({NAMED_ID})):
    with patch("docsgpt.retriever.name_lookup.named_documents", return_value=named) as lookup:
        yield lookup


@pytest.mark.unit
class TestNameLookup:
    """The automatic name lookup runs for the search API too: a code in the query leads with the named document."""

    def test_the_named_documents_passages_lead_each_source(self):
        stores = {"a": _named_store()}
        with _named() as lookup:
            results = _run_search_sources(CODE_QUERY, ["a"], 5, stores)

        lookup.assert_called_once_with("a", ("X1241241",))
        # At most half of the source's share leads (5 // 2), then the usual hits without duplicates.
        assert [r["text"] for r in results] == ["named 0", "named 1", "usual 0", "usual 1", "usual 2"]
        assert results[0] == {"text": "named 0", "title": "X1241241 Manual", "source": "x.md"}
        named_call = stores["a"].search.call_args_list[1]
        assert named_call.kwargs["doc_ids"] == {NAMED_ID}
        assert named_call.kwargs["query_vector"] == stores["a"].search.call_args_list[0].kwargs["query_vector"]

    def test_the_lead_is_cut_to_each_sources_share(self):
        stores = {"a": _named_store(), "b": _named_store()}
        with _named():
            results = _run_search_sources(CODE_QUERY, ["a", "b"], 4, stores)
        # Two sources of 4 results: each source's share is 2, so one named passage leads it.
        assert [r["text"] for r in results] == ["named 0", "usual 0", "usual 1", "usual 2"]

    def _unchanged(self, stores, ids, query=CODE_QUERY, *, looked_up):
        with _named() as lookup:
            results = _run_search_sources(query, ids, 4, stores)
        assert lookup.called is looked_up
        assert [r["text"] for r in results] == [f"usual {i}" for i in range(4)]
        for store in stores.values():
            assert all("doc_ids" not in call.kwargs for call in store.search.call_args_list)

    def test_the_switch_turns_it_off(self, monkeypatch):
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "RETRIEVAL_NAME_LOOKUP_ENABLED", False)
        self._unchanged({"a": _named_store()}, ["a"], looked_up=False)

    def test_a_store_without_filtered_search_is_left_alone(self):
        self._unchanged({"a": _named_store(capabilities=frozenset())}, ["a"], looked_up=False)

    def test_a_query_without_a_code_is_left_alone(self):
        self._unchanged({"a": _named_store()}, ["a"], "How do I reset the pump?", looked_up=False)

    def test_a_failed_name_search_keeps_the_usual_hits(self):
        store = _named_store()
        usual = store.search.side_effect

        def search(q, **kw):
            if kw.get("doc_ids"):
                raise RuntimeError("store down")
            return usual(q, **kw)

        store.search.side_effect = search
        with _named():
            results = _run_search_sources(CODE_QUERY, ["a"], 4, {"a": store})
        assert [r["text"] for r in results] == [f"usual {i}" for i in range(4)]

    def test_the_lookup_reads_only_the_sources_the_key_may_search(self):
        """The lookup runs per searched source, on its own catalog and store: it never widens what a key reads."""
        agent = {"id": "agent-1", "user_id": "owner", "extra_source_ids": ["mine", "theirs"]}
        stores = {"mine": _named_store(), "theirs": _named_store()}
        with _fake_db_readonly(agent), patch(
            "docsgpt.api.user.resource_access.ref_principal",
            side_effect=lambda conn, h, agent, k, sid: "owner" if sid == "mine" else None,
        ), patch(
            "docsgpt.services.search_service.VectorCreator.create_vectorstore",
            side_effect=lambda _t, source_id, _k: stores[source_id],
        ), _named() as lookup:
            results = search("k", CODE_QUERY, 4)

        lookup.assert_called_once_with("mine", ("X1241241",))
        stores["theirs"].search.assert_not_called()
        assert [r["text"] for r in results][:2] == ["named 0", "named 1"]
        assert [call.kwargs.get("doc_ids") for call in stores["mine"].search.call_args_list] == [None, {NAMED_ID}]


#: A hit of each source type whose ``source`` is its address: ``(type, metadata)``.
LINKED_HITS = [
    (source_type, {
        "source": "https://docs.example.com/guide/install", "url": "https://docs.example.com/guide/install",
        "path": "guide/install.md", "title": "Install guide",
    })
    for source_type in ("website", "url", "crawler", "sitemap")
] + [
    ("github", {
        "source": "https://github.com/acme/app/blob/main/docs/setup.md",
        "url": "https://github.com/acme/app/blob/main/docs/setup.md", "path": "docs/setup.md", "title": "setup.md",
    }),
    ("reddit", {
        "source": "https://www.reddit.com/r/acme/comments/abc123/how_to/",
        "url": "https://www.reddit.com/r/acme/comments/abc123/how_to/", "path": "How to (abc123).md", "title": "How to",
    }),
    ("linear", {
        "source": "https://linear.app/acme/issue/ENG-1/login-fails",
        "url": "https://linear.app/acme/issue/ENG-1/login-fails", "path": "ENG/ENG-1.md", "title": "ENG-1 Login fails",
    }),
]


@contextmanager
def _links(found):
    """Patch the sources' link switch lookup to answer ``found`` (``{source_id: {"show_links": ...}}``)."""
    with patch("docsgpt.connectors.attribution.connector_labels_and_names", return_value=(found, {})) as lookup:
        yield lookup


@pytest.mark.unit
class TestSearchHonoursTheLinkSwitch:
    """``/api/search`` (the search widget, MCP ``search_docs``) follows a source's "Link to the original files"."""

    @pytest.mark.parametrize("source_type, metadata", LINKED_HITS, ids=[case[0] for case in LINKED_HITS])
    @pytest.mark.parametrize("show_links", [True, False])
    def test_off_means_the_path_in_place_of_the_address(self, source_type, metadata, show_links):
        stores = {"a": _make_store(_make_embedder(), [{"text": "The passage.", "metadata": dict(metadata)}])}
        with _links({"a": {"show_links": show_links}}):
            [hit] = _run_search_sources("q", ["a"], 5, stores)
        if show_links:
            expected = {"source": metadata["source"], "url": metadata["url"]}
        else:
            expected = {"source": metadata["path"]}
        assert hit == {"text": "The passage.", "title": metadata["title"], **expected}

    @pytest.mark.parametrize("show_links", [True, False])
    def test_a_synced_files_link_is_its_url_while_on(self, show_links):
        # A connector file's ``source`` is its path; its link in its service is in ``url``.
        doc = {
            "source": "Reports/plan.pdf", "url": "https://files.example.com/d/abc123/view",
            "path": "Reports/plan.pdf", "title": "plan.pdf",
        }
        stores = {"a": _make_store(_make_embedder(), [{"text": "The passage.", "metadata": doc}])}
        with _links({"a": {"show_links": show_links}}):
            [hit] = _run_search_sources("q", ["a"], 5, stores)
        expected = {"url": doc["url"]} if show_links else {}
        assert hit == {"text": "The passage.", "title": "plan.pdf", "source": "Reports/plan.pdf", **expected}

    def test_a_source_that_cannot_be_looked_up_gives_no_link(self):
        doc = {"source": "Reports/plan.pdf", "url": "https://files.example.com/d/abc123/view"}
        stores = {"a": _make_store(_make_embedder(), [{"text": "The passage.", "metadata": doc}])}
        with _links({}):
            [hit] = _run_search_sources("q", ["a"], 5, stores)
        assert "url" not in hit and hit["source"] == "Reports/plan.pdf"

    def test_a_link_that_is_no_web_address_is_left_out(self):
        doc = {"source": "Reports/plan.pdf", "url": "javascript:alert(1)"}
        stores = {"a": _make_store(_make_embedder(), [{"text": "The passage.", "metadata": doc}])}
        with _links({"a": {"show_links": True}}) as lookup:
            [hit] = _run_search_sources("q", ["a"], 5, stores)
        assert "url" not in hit
        lookup.assert_not_called()

    def test_a_page_without_a_path_is_named_by_its_title(self):
        page = {"source": "https://docs.example.com/install", "title": "Install guide"}
        stores = {"a": _make_store(_make_embedder(), [{"text": "The passage.", "metadata": page}])}
        with _links({"a": {"show_links": False}}):
            [hit] = _run_search_sources("q", ["a"], 5, stores)
        assert hit["source"] == "Install guide"

    @pytest.mark.parametrize("source", [
        "HTTPS://docs.example.com/Install", "https://docs.example.com/Install", "Install",
    ])
    def test_hidden_web_address_is_not_restored_from_a_url_title(self, source: str) -> None:
        """A title or legacy link must never become a clickable search result while links are off."""
        page = {"source": source, "title": "hTtPs://docs.example.com/Install", "link": "https://legacy.example.com"}
        stores = {"a": _make_store(_make_embedder(), [{"text": "The passage.", "metadata": page}])}
        with _links({"a": {"show_links": False}}):
            [hit] = _run_search_sources("q", ["a"], 5, stores)
        assert hit == {"text": "The passage.", "title": "Install", "source": "Install"}

    def test_non_string_source_cannot_be_coerced_to_a_url(self) -> None:
        """The widget must never receive an array that stringifies to a URL."""
        page = {"source": ["https://docs.example.com/Install"], "title": "Install"}
        stores = {"a": _make_store(_make_embedder(), [{"text": "The passage.", "metadata": page}])}
        with _links({"a": {"show_links": False}}):
            [hit] = _run_search_sources("q", ["a"], 5, stores)
        assert hit == {"text": "The passage.", "title": "Install", "source": "a"}

    def test_each_source_keeps_its_own_switch(self):
        page = {"source": "https://docs.example.com/install", "path": "install.md", "title": "Install"}
        stores = {
            "on": _make_store(_make_embedder(), [{"text": "on", "metadata": page}]),
            "off": _make_store(_make_embedder(), [{"text": "off", "metadata": page}]),
        }
        with _links({"on": {"show_links": True}, "off": {"show_links": False}}) as lookup:
            results = _run_search_sources("q", ["on", "off"], 4, stores)
        assert [(r["text"], r["source"], r.get("url")) for r in results] == [
            ("on", "https://docs.example.com/install", "https://docs.example.com/install"),
            ("off", "install.md", None),
        ]
        # One lookup for the whole search.
        assert lookup.call_count == 1

    def test_hits_without_an_address_need_no_lookup(self):
        stores = {"a": _make_store(_make_embedder(), [{"text": "t", "metadata": {"source": "/docs/a.md"}}])}
        with _links({}) as lookup:
            [hit] = _run_search_sources("q", ["a"], 5, stores)
        assert hit["source"] == "/docs/a.md"
        lookup.assert_not_called()

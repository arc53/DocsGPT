"""The vector store contract (M07): each store does what its tier and declared capabilities promise.

Every test runs once per store (``backend`` in this folder's conftest). The
basic contract runs on all of them; a capability's test runs only on a store
that declares it, so a store can't claim what it fails. The tier test checks
that each store declares what its tier promises (M00).
"""

from __future__ import annotations

import pytest

from docsgpt.retriever.labels import chunk_key
from docsgpt.vectorstore.base import CAPABILITIES
from tests.vectorstore.contract.conftest import THRESHOLD_FIXTURE, THRESHOLD_QUERY

pytestmark = pytest.mark.unit

#: Metadata every store must give back as it was given: nested objects, an ISO
#: date (dates travel as strings in the contract), unicode, quotes, backslashes.
METADATA = {
    "source": "docs/guide.md",
    "title": 'He said "hi" and \'bye\'',
    "nested": {"pages": [1, {"from": "p. 3", "to": None}], "flag": True, "ratio": 0.5},
    "origin_date": "2026-12-05T10:30:00+00:00",
    "unicode": "Grüße — 你好 🚀 Ωμέγα",
    "path": "C:\\Users\\docs\\a\\b.md",
    "pattern": "\\d+\\.\\w+",
}

#: Text two documents of one source share (a footer), and their document ids.
BOILERPLATE = "Copyright 2026 Meridian Freight Group. All rights reserved."
DOC_A = "0c6f7d4e-6b1e-5b8e-9a51-6a3e0f1d2c3a"
DOC_B = "8d2b1a90-3c4d-5e6f-8a9b-0c1d2e3f4a5b"

EDITED = {**METADATA, "title": "Ünïcode \"edited\" \\ title", "nested": {"pages": [], "deep": {"a": {"b": "c"}}}}

#: What the standard tier promises (M00): everything but keyword search and GraphRAG.
STANDARD = {"metadata_rewrite", "stable_chunk_ids", "staged_rebuild", "keyed_lookup", "ops_tooling", "filtered_search"}


def _caps(backend) -> frozenset:
    return backend.cls.capabilities()


def _requires(backend, capability: str) -> None:
    if capability not in _caps(backend):
        pytest.skip(f"{backend.name} does not declare {capability}")


def _carries(metadata: dict, expected: dict) -> bool:
    """Whether ``metadata`` holds every key of ``expected`` with the same value (a store may add its own)."""
    return all(metadata.get(key) == value for key, value in expected.items())


def _chunks(store) -> dict:
    return {str(chunk["doc_id"]): chunk for chunk in store.get_chunks()}


def _thresholded(backend):
    """The threshold fixture in a source of its own."""
    store = backend.make("threshold")
    store.add_chunks(list(THRESHOLD_FIXTURE), [{"source": f"{i}.txt"} for i in range(len(THRESHOLD_FIXTURE))])
    return backend.make("threshold")


class TestTierPromise:
    def test_the_declared_capabilities_are_what_the_tier_promises(self, backend):
        caps, tier = _caps(backend), backend.cls.tier
        assert caps <= CAPABILITIES
        if tier == "full":
            assert caps == CAPABILITIES
        elif tier == "standard":
            assert STANDARD <= caps
            assert not caps & {"keyword_search", "graphrag"}
            assert "score_threshold" in caps or backend.cls.score_threshold_per_index
        else:
            assert tier == "basic"
            assert not caps & {"staged_rebuild", "keyword_search", "graphrag", "ops_tooling", "filtered_search"}


class TestBasicContract:
    """Every store: metadata round trip, single chunks, deleting a source."""

    def test_metadata_survives_add_search_list_and_update(self, backend):
        store = backend.make("src")
        [chunk_id] = store.add_chunks(["Round trip of awkward metadata."], [METADATA])
        store = backend.make("src")

        hits = store.search("Round trip of awkward metadata.", k=1)
        assert hits[0].page_content == "Round trip of awkward metadata."
        assert _carries(hits[0].metadata, METADATA)

        listed = _chunks(store)
        assert _carries(listed[str(chunk_id)]["metadata"], METADATA)

        new_id = str(store.update_chunk(str(chunk_id), "Round trip, edited.", EDITED))
        listed = _chunks(backend.make("src"))
        assert listed[new_id]["text"] == "Round trip, edited."
        assert _carries(listed[new_id]["metadata"], EDITED)
        assert [c["text"] for c in listed.values()] == ["Round trip, edited."]

    def test_single_chunks_are_added_and_deleted(self, backend):
        store = backend.make("src")
        first = str(store.add_chunk("First single chunk.", {"source": "a.txt"}))
        second = str(store.add_chunk("Second single chunk.", {"source": "b.txt"}))
        assert set(_chunks(backend.make("src"))) == {first, second}

        assert backend.make("src").delete_chunk(first) is True
        assert set(_chunks(backend.make("src"))) == {second}
        assert backend.make("src").delete_chunks([second]) == 1
        assert _chunks(backend.make("src")) == {}

    def test_clearing_a_parent_window_embeds_nothing_and_keeps_the_ids(self, backend, embeddings):
        """A chunk delete clears its siblings' parent window; doing it by embedding again would mix models."""
        parent = {"parent_text": "The shared parent window."}
        ids = [str(i) for i in backend.make("src").add_chunks(
            ["First child.", "Second child.", "No parent."],
            [{**METADATA, **parent}, {"source": "b.md", **parent}, {"source": "c.md"}],
        )]
        [foreign] = [str(i) for i in backend.make("other").add_chunks(["Another source's child."], [parent])]
        before = embeddings.documents_embedded

        remaps = backend.make("src").clear_parent_text(ids + [foreign])

        assert embeddings.documents_embedded == before
        assert all(old == new for old, new in remaps)
        listed = _chunks(backend.make("src"))
        assert set(listed) == set(ids)
        assert not any("parent_text" in chunk["metadata"] for chunk in listed.values())
        assert listed[ids[0]]["text"] == "First child."
        assert _carries(listed[ids[0]]["metadata"], METADATA)
        assert backend.make("src").search("First child.", k=1)[0].page_content == "First child."
        assert _chunks(backend.make("other"))[foreign]["metadata"]["parent_text"] == "The shared parent window."

    def test_identical_text_in_two_documents_reopens_the_cited_one(self, backend):
        """D26: boilerplate shared by two files: each citation's ``doc_id`` reopens its own file."""
        store = backend.make("src")
        store.add_chunks([BOILERPLATE, BOILERPLATE], [{"source": "a.md", "doc_id": DOC_A},
                                                      {"source": "b.md", "doc_id": DOC_B}])
        store = backend.make("src")

        for doc_id, source in ((DOC_A, "a.md"), (DOC_B, "b.md")):
            found = store.get_chunk_by_key(chunk_key(BOILERPLATE), doc_id=doc_id)
            assert (found["text"], found["metadata"]["source"]) == (BOILERPLATE, source)

    def test_a_citation_without_its_document_still_opens_by_text(self, backend):
        """An old citation (MD5 key only) and one whose document is gone fall back to the text key."""
        store = backend.make("src")
        store.add_chunks([BOILERPLATE, "Other text."], [{"source": "legacy.md"}, {"source": "o.md"}])
        store = backend.make("src")

        assert store.get_chunk_by_key(chunk_key(BOILERPLATE))["metadata"]["source"] == "legacy.md"
        assert store.get_chunk_by_key(chunk_key(BOILERPLATE), doc_id=DOC_A)["metadata"]["source"] == "legacy.md"
        excerpt = store.get_chunk_by_key("0" * 32, excerpt="other TEXT", doc_id=DOC_A)
        assert excerpt["text"] == "Other text."

    def test_index_totals_count_this_source_only(self, backend):
        """The source record's chunk count and size after a change, read where the chunks live."""
        backend.make("counted").add_chunks(["Counted one.", "Grüße zwei."], [{}, {}])
        backend.make("other").add_chunks(["Not counted."], [{}])

        assert backend.make("counted").index_totals() == (2, len("Counted one.Grüße zwei.".encode("utf-8")))

    def test_deleting_a_source_leaves_the_others(self, backend):
        backend.make("doomed").add_chunks(["Doomed one.", "Doomed two."], [{}, {}])
        backend.make("kept").add_chunks(["Kept one."], [{}])

        # As the app deletes a source: its index files where the store builds them, else through the store.
        if backend.cls.builds_index_files():
            from docsgpt.storage.storage_creator import StorageCreator

            backend.cls.delete_index_files(StorageCreator.get_storage(), "doomed")
        else:
            backend.make("doomed").delete_index()

        assert _chunks(backend.make("doomed")) == {}
        assert [c["text"] for c in _chunks(backend.make("kept")).values()] == ["Kept one."]
        assert backend.make("doomed").search("Doomed one.", k=2) == []


class TestStandardAndFull:
    """What a standard or full store promises beyond the basic contract, each behind its capability."""

    def test_a_threshold_of_0_8_filters_the_fixture_identically(self, backend):
        store = _thresholded(backend)
        if "score_threshold" not in _caps(backend) and not backend.cls.score_threshold_per_index:
            pytest.skip(f"{backend.name} does not declare score_threshold")
        assert store.score_kind == "cosine_similarity"

        hits = store.search_with_scores(THRESHOLD_QUERY, k=4, score_threshold=0.8)

        assert [doc.page_content for doc, _ in hits] == ["alpha one", "alpha near"]
        assert [score for _, score in hits] == pytest.approx([1.0, 0.9], abs=1e-4)

    def test_without_a_threshold_every_hit_comes_back(self, backend):
        store = _thresholded(backend)
        assert len(store.search_with_scores(THRESHOLD_QUERY, k=4)) == 4

    def test_a_metadata_rewrite_embeds_nothing(self, backend, embeddings):
        _requires(backend, "metadata_rewrite")
        store = backend.make("src")
        ids = [str(i) for i in store.add_chunks(["Rewrite me.", "And me."], [METADATA, METADATA])]
        store = backend.make("src")
        before = embeddings.documents_embedded

        assert store.update_chunks_metadata({ids[0]: EDITED, ids[1]: {"source": "moved.txt"}}) == 2

        assert embeddings.documents_embedded == before
        listed = _chunks(backend.make("src"))
        assert _carries(listed[ids[0]]["metadata"], EDITED)
        assert _carries(listed[ids[1]]["metadata"], {"source": "moved.txt"})
        assert listed[ids[0]]["text"] == "Rewrite me."

    def test_the_stamp_pass_embeds_nothing(self, backend, embeddings):
        """D12: identity stamped onto an existing upload's chunks costs no embedding where the store rewrites."""
        from docsgpt.parser import incremental
        from docsgpt.parser.document_stamp import plan_stamp
        from docsgpt.storage.db.document_identity import document_id

        _requires(backend, "metadata_rewrite")
        source_id = "0b6c1f0e-5a51-4a3e-9d55-7f0f3c9a1a11"
        backend.make(source_id).add_chunks(
            ["Guide one.", "Guide two.", "Notes."],
            [{"source": "f3/guide.md", "title": "guide.md"}] * 2 + [{"source": "notes.md"}],
        )
        store = backend.make(source_id)
        before = embeddings.documents_embedded
        source = {"type": "local", "sync_manifest": {"files": {"Справка/guide.md": {"path": "f3/guide.md"}}}}

        plan = plan_stamp(source_id, source, store._scan_chunks())
        assert incremental.rewrite_chunks_metadata(store, plan.updates) == 3

        assert embeddings.documents_embedded == before
        listed = {chunk["text"]: chunk["metadata"] for chunk in _chunks(backend.make(source_id)).values()}
        assert listed["Guide two."]["doc_id"] == str(document_id(source_id, "Справка/guide.md"))
        assert listed["Notes."]["path"] == "notes.md"
        assert {record.doc_key for record in plan.records} == {"Справка/guide.md", "notes.md"}
        assert plan_stamp(source_id, source, backend.make(source_id)._scan_chunks()).updates == {}

    def test_an_edit_keeps_the_chunk_id(self, backend):
        _requires(backend, "stable_chunk_ids")
        store = backend.make("src")
        [chunk_id] = [str(i) for i in store.add_chunks(["Before the edit."], [METADATA])]

        assert str(backend.make("src").update_chunk(chunk_id, "After the edit.", EDITED)) == chunk_id

        assert _chunks(backend.make("src"))[chunk_id]["text"] == "After the edit."

    def test_a_failed_rebuild_leaves_the_previous_index_searchable(self, backend):
        _requires(backend, "staged_rebuild")
        backend.make("src").add_chunks(["The old index answers."], [{"source": "old.txt"}])

        backend.fail_rebuild("src", ["The new index, never swapped in."])

        live = backend.make("src")
        assert [doc.page_content for doc in live.search("The old index answers.", k=5)] == ["The old index answers."]
        assert [c["text"] for c in _chunks(live).values()] == ["The old index answers."]

    def test_a_keyed_lookup_does_not_list_the_source(self, backend):
        _requires(backend, "keyed_lookup")
        store = backend.make("src")
        store.add_chunks(["Cited passage one.", "Cited passage two."], [METADATA, {}])
        store = backend.make("src")
        wanted = next(c for c in _chunks(store).values() if c["text"] == "Cited passage one.")

        with backend.no_listing(store):
            found = store.get_chunk_by_key(chunk_key("Cited passage one."))
            missing = store.get_chunk_by_key("0" * 32)

        assert found["doc_id"] == str(wanted["doc_id"])
        assert found["text"] == "Cited passage one."
        assert _carries(found["metadata"], METADATA)
        assert missing is None

    def test_a_keyed_lookup_by_document_does_not_list_the_source(self, backend):
        _requires(backend, "keyed_lookup")
        store = backend.make("src")
        store.add_chunks([BOILERPLATE, BOILERPLATE], [{"source": "a.md", "doc_id": DOC_A},
                                                      {"source": "b.md", "doc_id": DOC_B}])
        store = backend.make("src")

        with backend.no_listing(store):
            found = {doc_id: store.get_chunk_by_key(chunk_key(BOILERPLATE), doc_id=doc_id) for doc_id in (DOC_A, DOC_B)}

        assert {doc_id: chunk["metadata"]["source"] for doc_id, chunk in found.items()} == {DOC_A: "a.md", DOC_B: "b.md"}

    def test_search_hits_carry_the_chunk_id(self, backend):
        if backend.cls.tier not in ("full", "standard"):
            pytest.skip(f"{backend.name} is {backend.cls.tier}: hits carry no id")
        store = _thresholded(backend)
        ids = {c["text"]: str(c["doc_id"]) for c in _chunks(store).values()}

        for doc, _ in store.search_with_scores(THRESHOLD_QUERY, k=4):
            assert doc.doc_id == ids[doc.page_content]


class TestDocumentFilters:
    """D28: a store with ``filtered_search`` searches only the given documents, exactly."""

    def _two_documents(self, backend, source="src"):
        texts = list(THRESHOLD_FIXTURE)  # alpha one, alpha near, middle ground, beta far
        metadatas = [{"source": "a.md", "doc_id": DOC_A}] * 2 + [{"source": "b.md", "doc_id": DOC_B}] * 2
        backend.make(source).add_chunks(texts, metadatas)
        return backend.make(source)

    def test_a_document_filter_finds_what_top_k_then_filter_misses(self, backend):
        _requires(backend, "filtered_search")
        store = self._two_documents(backend)

        top = [doc.page_content for doc in store.search(THRESHOLD_QUERY, k=2)]
        assert top == ["alpha one", "alpha near"], "B's chunks rank below A's"

        hits = store.search_with_scores(THRESHOLD_QUERY, k=2, doc_ids=frozenset({DOC_B}))
        assert [doc.page_content for doc, _ in hits] == ["middle ground", "beta far"]
        assert all(doc.metadata["doc_id"] == DOC_B for doc, _ in hits)
        assert [doc.page_content for doc in store.search(THRESHOLD_QUERY, k=5, doc_ids=frozenset({DOC_A}))] == [
            "alpha one", "alpha near",
        ]

    def test_no_document_and_an_unknown_one_find_nothing(self, backend):
        _requires(backend, "filtered_search")
        store = self._two_documents(backend)
        assert store.search(THRESHOLD_QUERY, k=4, doc_ids=frozenset()) == []
        assert store.search(THRESHOLD_QUERY, k=4, doc_ids=frozenset({"9" * 8 + "-0000-5000-8000-" + "0" * 12})) == []

    def test_the_filter_stays_inside_the_source(self, backend):
        _requires(backend, "filtered_search")
        self._two_documents(backend, "other")
        store = backend.make("src")
        store.add_chunks(["middle ground"], [{"source": "b.md", "doc_id": DOC_B}])
        store = backend.make("src")
        hits = store.search(THRESHOLD_QUERY, k=4, doc_ids=frozenset({DOC_B}))
        assert [doc.page_content for doc in hits] == ["middle ground"]


    def test_a_malformed_stored_document_id_does_not_break_the_search(self, backend):
        """A list or object left in ``metadata.doc_id`` (an old chunk edit) reads as unattached."""
        _requires(backend, "filtered_search")
        texts = list(THRESHOLD_FIXTURE)
        metadatas = [
            {"source": "a.md", "doc_id": [DOC_A]},
            {"source": "a.md", "doc_id": {"id": DOC_A}},
            {"source": "b.md", "doc_id": DOC_B},
            {"source": "b.md", "doc_id": DOC_B},
        ]
        backend.make("src").add_chunks(texts, metadatas)
        store = backend.make("src")
        hits = store.search(THRESHOLD_QUERY, k=4, doc_ids=frozenset({DOC_B}))
        assert [doc.page_content for doc in hits] == ["middle ground", "beta far"]


#: The title of the document a name filter looks for (D41): its number is in no passage and no path.
NAMED_TITLE = "X1241241 Installation Manual"


class TestPathPrefixThroughTheCatalog:
    """D28 end to end: a path filter resolves to documents in the catalog and the store searches only those.

    A store without ``filtered_search`` gets the same answer here from a wider pool filtered afterwards.
    """

    def _world(self, backend, pg_conn, monkeypatch, *, legacy_src: bool = False):
        """Thirty guide chunks close to the query outrank two src chunks; returns ``(source_id, search, src id)``.

        With ``legacy_src`` the src chunks carry no document identity (written
        before it) and the stamp pass has not finished; otherwise the source
        is marked as holding no legacy chunk. Only the src document's title
        holds the product number ``X1241241``, never a passage.
        """
        import math
        import uuid
        from contextlib import contextmanager
        from unittest.mock import MagicMock, patch

        from docsgpt.retriever.classic_rag import ClassicRAG
        from docsgpt.storage.db.document_identity import DocumentRecord, document_id
        from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        from tests.vectorstore.contract import conftest as contract

        # More guide chunks than a fetch's 20.
        guide = [f"guide passage {i}" for i in range(30)]
        src = ["src passage 0", "src passage 1"]
        for i, text in enumerate(guide):
            angle = 0.05 + i * 0.01
            monkeypatch.setitem(contract.THRESHOLD_FIXTURE, text, [math.cos(angle), math.sin(angle), 0.0, 0.0])
        for i, text in enumerate(src):
            angle = 1.0 + i * 0.1
            monkeypatch.setitem(contract.THRESHOLD_FIXTURE, text, [math.cos(angle), math.sin(angle), 0.0, 0.0])

        source_id = str(uuid.uuid4())
        sources = SourcesRepository(pg_conn)
        sources.create("Docs", source_id=source_id, user_id="u-filter", type="local")
        records = [DocumentRecord("guide/a.md", path="guide/a.md", title="Fleet Guide")]
        if not legacy_src:
            records.append(DocumentRecord("src/b.md", path="src/b.md", title=NAMED_TITLE))
            sources.set_metadata_key(source_id, "u-filter", "documents_stamped", {"done": True, "legacy": 0})
        SourceDocumentsRepository(pg_conn).upsert(source_id, records)
        a, b = (str(document_id(source_id, key)) for key in ("guide/a.md", "src/b.md"))
        src_meta = {"source": "src/b.md"} if legacy_src else {"path": "src/b.md", "doc_id": b}
        src_meta["title"] = NAMED_TITLE
        guide_meta = {"path": "guide/a.md", "doc_id": a, "title": "Fleet Guide"}
        backend.make(source_id).add_chunks(guide + src, [guide_meta] * 30 + [src_meta] * 2)

        @contextmanager
        def _conn():
            yield pg_conn

        def search(document_filter, question=THRESHOLD_QUERY):
            with patch("docsgpt.retriever.classic_rag.VectorCreator") as vc, patch(
                "docsgpt.retriever.classic_rag.LLMCreator.create_llm", return_value=MagicMock(),
            ), patch("docsgpt.storage.db.session.db_readonly", _conn), patch(
                "docsgpt.connectors.attribution.db_readonly", _conn,
            ):
                vc.create_vectorstore.side_effect = lambda _name, sid, *a, **k: backend.make(sid)
                rag = ClassicRAG(source={"question": question, "active_docs": [source_id]}, chunks=2)
                rag.document_filter = document_filter
                return rag, rag.search()

        return source_id, search, b

    def test_path_prefix_finds_what_top_k_then_filter_misses(self, backend, pg_conn, monkeypatch):
        from docsgpt.retriever.filters import DocumentFilter

        source_id, search, b = self._world(backend, pg_conn, monkeypatch)
        _, unfiltered = search(None)
        assert not any(doc["text"].startswith("src") for doc in unfiltered)

        rag, docs = search(DocumentFilter.parse(path_prefix="src/"))
        assert [doc["text"] for doc in docs] == ["src passage 0", "src passage 1"]
        assert {doc["doc_id"] for doc in docs} == {b}
        if "filtered_search" in _caps(backend):
            assert rag.last_filter_after == (), "the store applied the filter in its search"
        else:
            # A basic store searched a wider pool and the filter ran after it, which the caller is told.
            assert rag.last_filter_after == (source_id,)

    def test_a_partly_cataloged_source_still_finds_its_legacy_chunks(self, backend, pg_conn, monkeypatch):
        """One catalog row doesn't mean every chunk has a document: legacy chunks match by their own path."""
        from docsgpt.retriever.filters import DocumentFilter

        source_id, search, _ = self._world(backend, pg_conn, monkeypatch, legacy_src=True)

        rag, docs = search(DocumentFilter.parse(path_prefix="src/"))
        assert [doc["text"] for doc in docs] == ["src passage 0", "src passage 1"]
        # Filtered after a wider fetch, on every store, and the caller is told.
        assert rag.last_filter_after == (source_id,)
        rag, docs = search(DocumentFilter.parse(path_prefix="guide/"))
        assert docs and all(doc["text"].startswith("guide") for doc in docs)


class TestNameThroughTheCatalog:
    """D41 end to end: a name resolves to documents in the catalog and the store searches only those.

    The named document's passages rank below a full fetch of the guide's, so
    a search without the name misses them whatever the passages say.
    """

    _world = TestPathPrefixThroughTheCatalog._world

    def test_a_name_finds_what_top_k_then_filter_misses(self, backend, pg_conn, monkeypatch):
        from docsgpt.retriever.filters import DocumentFilter

        source_id, search, b = self._world(backend, pg_conn, monkeypatch)
        _, unfiltered = search(None)
        assert unfiltered and not any(doc["text"].startswith("src") for doc in unfiltered)

        rag, docs = search(DocumentFilter.parse(name_contains="x-1241241 manual"))
        assert [doc["text"] for doc in docs] == ["src passage 0", "src passage 1"]
        assert {doc["doc_id"] for doc in docs} == {b}
        # The catalog covers every chunk, so how many documents have the name is known on every store.
        assert rag.last_filter_documents == {source_id: 1} and rag.last_filter_too_broad == ()
        assert rag.last_filter_after == (() if "filtered_search" in _caps(backend) else (source_id,))

    def test_a_name_no_document_has_finds_nothing_and_says_so(self, backend, pg_conn, monkeypatch):
        from docsgpt.retriever.filters import DocumentFilter

        source_id, search, _ = self._world(backend, pg_conn, monkeypatch)

        rag, docs = search(DocumentFilter.parse(name_contains="X1241242"))
        assert docs == []
        assert rag.last_filter_documents == {source_id: 0} and rag.last_filter_too_broad == ()

    def test_a_name_too_broad_is_not_searched(self, backend, pg_conn, monkeypatch):
        """D46: more than 200 documents with the name pick none; a longer name finds the one."""
        from docsgpt.retriever.filters import MAX_NAME_DOCUMENTS, DocumentFilter
        from docsgpt.storage.db.document_identity import DocumentRecord
        from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository

        source_id, search, b = self._world(backend, pg_conn, monkeypatch)
        SourceDocumentsRepository(pg_conn).upsert(source_id, [
            DocumentRecord(f"rev/{i}.md", path=f"rev/{i}.md", title=f"X1241241 Revision {i}")
            for i in range(MAX_NAME_DOCUMENTS)
        ])

        rag, docs = search(DocumentFilter.parse(name_contains="X1241241"))
        assert docs == []
        assert rag.last_filter_too_broad == (source_id,)
        assert (rag.last_filter_documents, rag.last_filter_after) == ({}, ())

        rag, docs = search(DocumentFilter.parse(name_contains="X1241241 installation"))
        assert [doc["text"] for doc in docs] == ["src passage 0", "src passage 1"]
        assert rag.last_filter_documents == {source_id: 1} and rag.last_filter_too_broad == ()

    def test_a_name_reads_chunk_metadata_in_a_partly_cataloged_source(self, backend, pg_conn, monkeypatch):
        """The named document's chunks were written before document identity: they match by their own title."""
        from docsgpt.retriever.filters import DocumentFilter

        source_id, search, _ = self._world(backend, pg_conn, monkeypatch, legacy_src=True)

        rag, docs = search(DocumentFilter.parse(name_contains="X-1241241"))
        assert [doc["text"] for doc in docs] == ["src passage 0", "src passage 1"]
        # Filtered after a wider fetch on every store, and how many documents have the name is not known.
        assert rag.last_filter_after == (source_id,)
        assert (rag.last_filter_documents, rag.last_filter_too_broad) == ({}, ())


class TestAutomaticNameLookup:
    """D48 end to end: a question that names the document by its code finds it with no filter.

    Only a store that filters in its search gets the lookup; on the others the
    search is what it was.
    """

    _world = TestPathPrefixThroughTheCatalog._world

    def _ask(self, backend, pg_conn, monkeypatch, question):
        from tests.vectorstore.contract import conftest as contract

        # The question points where the plain query does, so only the lookup can change what comes back.
        monkeypatch.setitem(contract.THRESHOLD_FIXTURE, question, [1.0, 0.0, 0.0, 0.0])
        source_id, search, b = self._world(backend, pg_conn, monkeypatch)
        _, docs = search(None, question=question)
        return [(doc["text"], doc.get("name_match", False)) for doc in docs], b, docs

    def test_a_question_with_the_code_finds_the_named_document(self, backend, pg_conn, monkeypatch):
        found, b, docs = self._ask(backend, pg_conn, monkeypatch, "alpha for X-1241241?")
        if "filtered_search" not in _caps(backend):
            assert found == [("guide passage 0", False), ("guide passage 1", False)]
            return
        # Half of the top k for the named document, then the usual hits.
        assert found == [("src passage 0", True), ("guide passage 0", False)]
        assert docs[0]["doc_id"] == b

    def test_a_near_miss_code_names_nothing(self, backend, pg_conn, monkeypatch):
        found, _, _ = self._ask(backend, pg_conn, monkeypatch, "alpha for X12412410?")
        assert found == [("guide passage 0", False), ("guide passage 1", False)]

    def test_the_switch_turns_it_off(self, backend, pg_conn, monkeypatch):
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "RETRIEVAL_NAME_LOOKUP_ENABLED", False)
        found, _, _ = self._ask(backend, pg_conn, monkeypatch, "alpha for X1241241?")
        assert found == [("guide passage 0", False), ("guide passage 1", False)]


class TestRemoteChangeHashes:
    """M06a (D21): a remote sync tells a file's text from its stable metadata through any store."""

    PATH = "guide/a.md"
    TEXTS = ["Synced chunk one.", "Synced chunk two, Grüße."]
    META = {"file_path": PATH, "title": "Guide A", "source": "https://x/guide/a", "post_score": 3}

    def _synced(self, backend):
        from docsgpt.parser import incremental

        incremental.add_chunks(backend.make("src"), [(t, self.META) for t in self.TEXTS], source_id="src")
        return incremental.chunks_by_path(backend.make("src"), key=lambda meta: meta.get("file_path") or "")

    def test_the_stored_chunks_hash_as_the_loaded_ones(self, backend):
        """An old single-hash manifest takes its hashes from the store: they must match, or the switch re-embeds."""
        from docsgpt.parser import incremental

        held = self._synced(backend)

        record = incremental.rehashed({self.PATH: {"sha256": "combined"}}, [self.PATH], held)[self.PATH]
        assert record == incremental.file_hashes(self.TEXTS, [self.META] * 2)

    def test_a_new_stable_key_is_written_in_place(self, backend, embeddings):
        """No embedding on a store with ``metadata_rewrite``; the basic stores' fallback may embed that file."""
        from docsgpt.parser import incremental

        held = self._synced(backend)
        before = embeddings.documents_embedded
        new = {**self.META, "updated_at": "2026-12-01T00:00:00+00:00", "post_score": 4}
        assert incremental.file_hashes(self.TEXTS, [new] * 2)["text_sha"] == incremental.file_hashes(
            self.TEXTS, [self.META] * 2,
        )["text_sha"]

        updates, unmatched = incremental.metadata_updates(
            held, {self.PATH: [(t, new) for t in self.TEXTS]}, source_id="src",
        )
        assert unmatched == set() and len(updates) == 2
        assert incremental.rewrite_chunks_metadata(backend.make("src"), updates) == 2

        if "metadata_rewrite" in _caps(backend):
            assert embeddings.documents_embedded == before
        listed = list(_chunks(backend.make("src")).values())
        assert sorted(c["text"] for c in listed) == sorted(self.TEXTS)
        assert all(_carries(c["metadata"], {**new, "source_id": "src"}) for c in listed)


class TestFullOnly:
    def test_keyword_search_ranks_an_exact_term_first(self, backend):
        _requires(backend, "keyword_search")
        store = backend.make("src")
        store.add_chunks(
            ["Ships carry freight across oceans.", "The zeppelin manifest lists cargo.", "Trains carry freight."],
            [{}, {}, {}],
        )

        hits = backend.make("src").keyword_search("zeppelin", k=3)

        assert hits[0].page_content == "The zeppelin manifest lists cargo."

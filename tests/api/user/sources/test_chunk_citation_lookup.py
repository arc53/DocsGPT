"""The citation reader's lookup (``GET /api/sources/<id>/chunk``): what ``matched`` and ``other_document`` back.

The store behind these tests is the base class's scan (FAISS, Milvus, Elasticsearch and MongoDB look chunks up
this way), over a fixed listing.
"""

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask

from docsgpt.parser.chunking import Chunker
from docsgpt.parser.schema.base import Document
from docsgpt.retriever.labels import chunk_key
from docsgpt.vectorstore.base import BaseVectorStore

DOC_A = "0c6f7d4e-6b1e-5b8e-9a51-6a3e0f1d2c3a"
DOC_B = "8d2b1a90-3c4d-5e6f-8a9b-0c1d2e3f4a5b"

BODY = " ".join(
    f"Clause {i}: the carrier shall deliver goods number {i} on time and in good order." for i in range(40)
)


@pytest.fixture
def app():
    return Flask(__name__)


@contextmanager
def _patch_db(conn):
    @contextmanager
    def _yield():
        yield conn

    with patch("docsgpt.api.user.sources.chunks.db_readonly", _yield), patch(
        "docsgpt.api.user.sources.chunks.db_session", _yield
    ):
        yield


class _ScanStore:
    """The base class's lookup over a fixed listing."""

    get_chunk_by_key = BaseVectorStore.get_chunk_by_key
    cited_text_intact = BaseVectorStore.cited_text_intact
    _document_chunks = BaseVectorStore._document_chunks

    def __init__(self, chunks):
        self._chunks = chunks

    def _scan_chunks(self):
        return self._chunks


def _source(pg_conn, user):
    from docsgpt.storage.db.repositories.sources import SourcesRepository

    return SourcesRepository(pg_conn).create("src", user_id=user)


def _lookup(app, pg_conn, src, user, store, **query):
    from docsgpt.api.user.sources.chunks import ChunkByKey

    with _patch_db(pg_conn), patch(
        "docsgpt.api.user.sources.chunks.get_vector_store", return_value=store,
    ), app.test_request_context(f"/api/sources/{src['id']}/chunk", query_string=query):
        from flask import request

        request.decoded_token = {"sub": user}
        return ChunkByKey().get(str(src["id"]))


def _cut(text, doc_id=DOC_A, max_tokens=60):
    """``text`` chunked as an ingest stores it: ``{"doc_id", "text", "metadata"}`` rows with their ranges."""
    pieces = Chunker(max_tokens=max_tokens, min_tokens=0).chunk(
        [Document(text=text, extra_info={"source": "a.md", "doc_id": doc_id})]
    )
    return [
        {"doc_id": str(i), "text": piece.text, "metadata": dict(piece.extra_info)} for i, piece in enumerate(pieces)
    ]


def _excerpt(text):
    """The excerpt the reader sends: the saved 100-character preview's first 80 characters."""
    return text[:100].strip()[:80].strip()


class TestRecutPassage:
    """Finding 3: a passage whose words are unchanged but whose chunk was cut differently."""

    def test_an_edit_earlier_in_the_document_reads_as_recut_not_changed(self, app, pg_conn):
        user = "u-cite-recut"
        src = _source(pg_conn, user)
        cited = _cut(BODY)[5]["text"]
        current = _cut("Preamble added later by the editor. " + BODY)
        assert chunk_key(cited) not in {chunk_key(c["text"]) for c in current}

        response = _lookup(app, pg_conn, src, user, _ScanStore(current),
                           chunk_key=chunk_key(cited), doc_id=DOC_A, excerpt=_excerpt(cited))

        assert response.status_code == 200
        assert response.json["matched"] == "recut"
        assert response.json["other_document"] is False
        assert _excerpt(cited).lower() in response.json["chunk"]["text"].lower()

    def test_a_smaller_chunk_size_reads_as_recut(self, app, pg_conn):
        user = "u-cite-resize"
        src = _source(pg_conn, user)
        cited = _cut(BODY, max_tokens=120)[3]["text"]

        response = _lookup(app, pg_conn, src, user, _ScanStore(_cut(BODY, max_tokens=50)),
                           chunk_key=chunk_key(cited), doc_id=DOC_A, excerpt=_excerpt(cited))

        assert response.json["matched"] == "recut"

    def test_words_changed_past_the_excerpt_still_read_as_changed(self, app, pg_conn):
        user = "u-cite-edit"
        src = _source(pg_conn, user)
        cited = _cut(BODY)[5]["text"]
        # The opening words stay; a later word in the cited passage changes.
        tail_word = cited.split()[-3]
        edited = BODY.replace(cited, cited[:120] + cited[120:].replace(tail_word, tail_word + "X", 1))
        assert edited != BODY

        response = _lookup(app, pg_conn, src, user, _ScanStore(_cut(edited)),
                           chunk_key=chunk_key(cited), doc_id=DOC_A, excerpt=_excerpt(cited))

        assert response.json["matched"] == "excerpt"

    def test_a_store_that_cannot_check_keeps_the_changed_mark(self, app, pg_conn):
        user = "u-cite-nocheck"
        src = _source(pg_conn, user)
        store = MagicMock()
        store.get_chunk_by_key.return_value = {"doc_id": "7", "text": "7.2 ... 10 SDR", "metadata": {}}
        store.cited_text_intact.side_effect = RuntimeError("down")

        response = _lookup(app, pg_conn, src, user, store, chunk_key="0" * 32, excerpt="7.2")

        assert response.status_code == 200
        assert response.json["matched"] == "excerpt"


class TestCitedDocumentFirst:
    """Finding 6: the cited document's own matches come first, and another document's copy says so."""

    def _seeded(self, pg_conn, user):
        from docsgpt.storage.db.document_identity import DocumentRecord
        from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository

        src = _source(pg_conn, user)
        repo = SourceDocumentsRepository(pg_conn)
        repo.upsert(str(src["id"]), [
            DocumentRecord(doc_key="file:a.pdf", path="a.pdf", content_hash="ha"),
            DocumentRecord(doc_key="file:b.pdf", path="b.pdf", content_hash="hb"),
        ])
        a = str(repo.get_by_key(str(src["id"]), "file:a.pdf")["id"])
        b = str(repo.get_by_key(str(src["id"]), "file:b.pdf")["id"])
        return src, a, b

    def test_the_cited_documents_excerpt_outranks_the_key_in_another_document(self, app, pg_conn):
        user = "u-cite-own-first"
        src, doc_a, doc_b = self._seeded(pg_conn, user)
        old = "Clause 9: liability is capped at 8.33 SDR per kilogram."
        store = _ScanStore([
            {"doc_id": "1", "text": "Clause 9: liability is capped at 10 SDR per kilogram.",
             "metadata": {"doc_id": doc_a, "path": "a.pdf", "loc": {"page_start": 3}}},
            {"doc_id": "2", "text": old, "metadata": {"doc_id": doc_b, "path": "b.pdf", "loc": {"page_start": 7}}},
        ])

        response = _lookup(app, pg_conn, src, user, store, chunk_key=chunk_key(old), doc_id=doc_a,
                           excerpt="Clause 9: liability is capped at")

        body = response.json
        assert body["chunk"]["metadata"]["doc_id"] == doc_a
        assert body["matched"] == "excerpt"
        assert body["other_document"] is False
        assert body["labels"]["location"] == "p. 3"
        # Beside it, the parts the reader words in the UI language.
        assert body["labels"]["loc"] == {"page_start": 3}

    def test_the_key_in_another_document_is_flagged_as_another_documents(self, app, pg_conn):
        user = "u-cite-other-key"
        src, doc_a, doc_b = self._seeded(pg_conn, user)
        old = "Clause 9: liability is capped at 8.33 SDR per kilogram."
        store = _ScanStore([
            {"doc_id": "1", "text": "Nothing like it.", "metadata": {"doc_id": doc_a, "path": "a.pdf"}},
            {"doc_id": "2", "text": old, "metadata": {"doc_id": doc_b, "path": "b.pdf"}},
        ])

        response = _lookup(app, pg_conn, src, user, store, chunk_key=chunk_key(old), doc_id=doc_a,
                           excerpt="Clause 9: liability is capped at")

        body = response.json
        assert body["chunk"]["metadata"]["doc_id"] == doc_b
        assert body["matched"] == "key"
        assert body["other_document"] is True

    def test_an_excerpt_in_another_document_is_flagged_and_never_recut(self, app, pg_conn):
        user = "u-cite-other-excerpt"
        src, doc_a, doc_b = self._seeded(pg_conn, user)
        cited = _cut(BODY, doc_id=doc_a)[5]["text"]
        store = _ScanStore(_cut("Preamble. " + BODY, doc_id=doc_b))

        response = _lookup(app, pg_conn, src, user, store, chunk_key=chunk_key(cited), doc_id=doc_a,
                           excerpt=_excerpt(cited))

        body = response.json
        assert body["chunk"]["metadata"]["doc_id"] == doc_b
        assert body["matched"] == "excerpt"
        assert body["other_document"] is True

    def test_the_overlapping_previous_chunk_gives_way_to_the_one_the_passage_starts(self, app, pg_conn):
        user = "u-cite-overlap"
        src, doc_a, _ = self._seeded(pg_conn, user)
        cited = "The carrier shall notify the shipper within 48 hours. Claims must be filed in writing."
        store = _ScanStore([
            {"doc_id": "1", "text": "Section 4 covers delays. The carrier shall notify the shipper within 48 hours.",
             "metadata": {"doc_id": doc_a, "path": "a.pdf", "ordinal": 3, "loc": {"page_start": 2}}},
            {"doc_id": "2", "text": "The carrier shall notify the shipper within 72 hours. Claims must be filed.",
             "metadata": {"doc_id": doc_a, "path": "a.pdf", "ordinal": 4}},
        ])

        response = _lookup(app, pg_conn, src, user, store, chunk_key=chunk_key(cited), doc_id=doc_a,
                           excerpt="The carrier shall notify the shipper within")

        assert response.json["chunk"]["doc_id"] == "2"
        assert response.json["matched"] == "excerpt"
        assert "location" not in response.json["labels"] and "loc" not in response.json["labels"]

    def test_a_citation_without_a_document_is_never_another_documents(self, app, pg_conn):
        user = "u-cite-legacy"
        src, _, doc_b = self._seeded(pg_conn, user)
        store = _ScanStore([{"doc_id": "2", "text": "Footer text.", "metadata": {"doc_id": doc_b}}])

        response = _lookup(app, pg_conn, src, user, store, chunk_key=chunk_key("Footer text."))

        assert response.json["matched"] == "key"
        assert response.json["other_document"] is False

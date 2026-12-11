"""``source_documents.indexed_at`` under writes that index nothing (``DocumentRecord.indexed`` false)."""

import datetime
import secrets

import pytest
from sqlalchemy import text

from docsgpt.storage.db.document_identity import DocumentRecord
from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository

WHEN = datetime.datetime(2026, 12, 1, 9, 30, tzinfo=datetime.timezone.utc)


@pytest.fixture
def source(pg_conn):
    return SourcesRepository(pg_conn).create(f"docs-{secrets.token_hex(4)}", user_id="u")


@pytest.fixture
def repo(pg_conn):
    return SourceDocumentsRepository(pg_conn)


def _indexed_at(repo, source, key="a.md"):
    value = repo.get_by_key(source["id"], key)["indexed_at"]
    return datetime.datetime.fromisoformat(value) if value else None


@pytest.mark.unit
class TestWritesThatIndexNothing:
    def test_a_row_they_create_has_no_index_date(self, repo, source):
        repo.upsert(source["id"], [DocumentRecord(doc_key="a.md", indexed=False)])
        assert _indexed_at(repo, source) is None

    def test_they_fill_the_hash_and_keep_the_date(self, repo, source, pg_conn):
        """A metadata-only rewrite of a stamped row (no hash, no version) is not a new revision."""
        repo.upsert(source["id"], [DocumentRecord(doc_key="a.md")])
        pg_conn.execute(text("UPDATE source_documents SET indexed_at = :t"), {"t": WHEN})

        repo.upsert(source["id"], [DocumentRecord(doc_key="a.md", content_hash="h1", indexed=False)])
        assert (repo.get_by_key(source["id"], "a.md")["content_hash"], _indexed_at(repo, source)) == ("h1", WHEN)

        repo.upsert(source["id"], [DocumentRecord(doc_key="a.md", content_hash="h2", indexed=False)])
        assert _indexed_at(repo, source) == WHEN

    def test_they_keep_a_missing_date_missing_and_an_indexed_write_sets_it(self, repo, source):
        repo.upsert(source["id"], [DocumentRecord(doc_key="a.md", indexed=False)])
        repo.upsert(source["id"], [DocumentRecord(doc_key="a.md", content_hash="h1", indexed=False)])
        assert _indexed_at(repo, source) is None

        repo.upsert(source["id"], [DocumentRecord(doc_key="a.md", content_hash="h1")])
        assert _indexed_at(repo, source) is not None

    def test_a_relocate_creates_a_row_without_an_index_date(self, repo, source):
        repo.relocate(source["id"], [DocumentRecord(doc_key="f2", path="b.md", filename="b.md")])
        assert _indexed_at(repo, source, "f2") is None

    def test_a_rebuild_keeps_the_date_of_a_row_it_writes_back_unread(self, repo, source, pg_conn):
        repo.upsert(source["id"], [DocumentRecord(doc_key="a.md"), DocumentRecord(doc_key="b.md")])
        pg_conn.execute(text("UPDATE source_documents SET indexed_at = :t"), {"t": WHEN})

        repo.replace_for_source(source["id"], [
            DocumentRecord(doc_key="a.md", indexed=False), DocumentRecord(doc_key="b.md"),
        ])

        assert _indexed_at(repo, source, "a.md") == WHEN
        assert _indexed_at(repo, source, "b.md") > WHEN


@pytest.mark.unit
class TestTouchIndexed:
    """Finding 17: a chunk's text edited through the chunk API is its document's text indexed again."""

    def test_it_moves_the_documents_date_to_now(self, repo, source, pg_conn):
        repo.upsert(source["id"], [DocumentRecord(doc_key="a.md", content_hash="h1")])
        pg_conn.execute(text("UPDATE source_documents SET indexed_at = :t"), {"t": WHEN})
        row = repo.get_by_key(source["id"], "a.md")

        assert repo.touch_indexed_at(source["id"], row["id"]) == 1

        after = repo.get_by_key(source["id"], "a.md")
        assert _indexed_at(repo, source) > WHEN and after["content_hash"] == "h1"

    def test_it_reads_no_other_sources_row(self, repo, source, pg_conn):
        other = SourcesRepository(pg_conn).create(f"other-{secrets.token_hex(4)}", user_id="u")
        repo.upsert(other["id"], [DocumentRecord(doc_key="a.md")])
        pg_conn.execute(text("UPDATE source_documents SET indexed_at = :t"), {"t": WHEN})
        row = repo.get_by_key(other["id"], "a.md")

        assert repo.touch_indexed_at(source["id"], row["id"]) == 0
        assert repo.touch_indexed_at(source["id"], "not-a-uuid") == 0
        assert _indexed_at(repo, other) == WHEN

"""``SourceDocumentsRepository``: the document catalog of a source, written by id derived from its key."""

import datetime
import secrets

import pytest
from sqlalchemy import text

from docsgpt.storage.db.document_identity import DocumentRecord, document_id
from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository, replace_statements
from docsgpt.storage.db.repositories.sources import SourcesRepository

WHEN = datetime.datetime(2026, 12, 1, 9, 30, tzinfo=datetime.timezone.utc)


@pytest.fixture
def source(pg_conn):
    return SourcesRepository(pg_conn).create("docs", user_id="u")


@pytest.fixture
def repo(pg_conn):
    return SourceDocumentsRepository(pg_conn)


def _at(value) -> datetime.datetime:
    """A timestamp column as read (ISO text)."""
    return datetime.datetime.fromisoformat(value)


def _keys(repo, source):
    return [row["doc_key"] for row in repo.list_for_source(source["id"])]


@pytest.mark.unit
class TestUpsert:
    def test_a_record_is_written_with_its_fields_and_derived_id(self, repo, source):
        record = DocumentRecord(
            doc_key="guide/введение.md", path="guide/введение.md", filename="введение.md", title="Intro",
            url=None, upstream_id="up-1", media_type="text/markdown", content_hash="h1", version="v1",
            origin_created_at=WHEN, origin_modified_at=WHEN, author="Ann", fetched_at=WHEN,
            parse={"engine": "markdown", "pages": 1},
        )
        assert repo.upsert(source["id"], [record]) == 1

        row = repo.get(source["id"], document_id(source["id"], "guide/введение.md"))
        assert row["id"] == str(document_id(source["id"], "guide/введение.md"))
        assert row["source_id"] == str(source["id"])
        assert {key: row[key] for key in ("doc_key", "path", "filename", "title", "url", "upstream_id",
                                          "media_type", "content_hash", "version", "author")} == {
            "doc_key": "guide/введение.md", "path": "guide/введение.md", "filename": "введение.md",
            "title": "Intro", "url": None, "upstream_id": "up-1", "media_type": "text/markdown",
            "content_hash": "h1", "version": "v1", "author": "Ann",
        }
        assert row["parse"] == {"engine": "markdown", "pages": 1}
        assert row["custom"] == {}
        assert row["fetched_at"] is not None and row["indexed_at"] is not None
        assert row["origin_modified_at"] is not None

    def test_a_second_write_of_the_key_updates_the_same_row(self, repo, source):
        repo.upsert(source["id"], [DocumentRecord(doc_key="a.md", title="Old", content_hash="h1")])
        repo.upsert(source["id"], [DocumentRecord(doc_key="a.md", title="New", content_hash="h2")])
        rows = repo.list_for_source(source["id"])
        assert [(row["doc_key"], row["title"], row["content_hash"]) for row in rows] == [("a.md", "New", "h2")]

    def test_a_write_clears_the_fetch_failures_of_the_document(self, repo, source, pg_conn):
        repo.upsert(source["id"], [DocumentRecord(doc_key="a.md")])
        pg_conn.execute(text(
            "UPDATE source_documents SET fetch_failures = 3, last_fetch_error = 'timeout', "
            "fetch_failing_since = now()"
        ))
        repo.upsert(source["id"], [DocumentRecord(doc_key="a.md")])
        row = repo.get_by_key(source["id"], "a.md")
        assert (row["fetch_failures"], row["last_fetch_error"], row["fetch_failing_since"]) == (0, None, None)

    def test_a_new_revision_moves_indexed_at_and_the_same_one_keeps_it(self, repo, source, pg_conn):
        """D13/M06b: ``indexed_at`` is when the current revision (hash, version) was indexed; the id stays."""
        repo.upsert(source["id"], [DocumentRecord(doc_key="a.md", content_hash="h1", version="v1")])
        pg_conn.execute(text("UPDATE source_documents SET indexed_at = :t"), {"t": WHEN})
        first = repo.get_by_key(source["id"], "a.md")

        # A metadata-only write (a new title, refreshed facts) is the same revision.
        repo.upsert(source["id"], [DocumentRecord(doc_key="a.md", title="Renamed", content_hash="h1", version="v1")])
        assert repo.get_by_key(source["id"], "a.md")["indexed_at"] == first["indexed_at"]

        repo.upsert(source["id"], [DocumentRecord(doc_key="a.md", content_hash="h2", version="v1")])
        by_hash = repo.get_by_key(source["id"], "a.md")
        assert _at(by_hash["indexed_at"]) > WHEN and by_hash["id"] == first["id"]

        pg_conn.execute(text("UPDATE source_documents SET indexed_at = :t"), {"t": WHEN})
        repo.upsert(source["id"], [DocumentRecord(doc_key="a.md", content_hash="h2", version="v2")])
        assert _at(repo.get_by_key(source["id"], "a.md")["indexed_at"]) > WHEN

    def test_a_row_with_no_revision_counts_every_write_as_new(self, repo, source, pg_conn):
        repo.upsert(source["id"], [DocumentRecord(doc_key="a.md")])
        pg_conn.execute(text("UPDATE source_documents SET indexed_at = :t"), {"t": WHEN})
        repo.upsert(source["id"], [DocumentRecord(doc_key="a.md")])
        assert _at(repo.get_by_key(source["id"], "a.md")["indexed_at"]) > WHEN

    def test_custom_is_never_written_by_a_writer(self, repo, source, pg_conn):
        repo.upsert(source["id"], [DocumentRecord(doc_key="a.md")])
        pg_conn.execute(text("UPDATE source_documents SET custom = '{\"acme\": {\"owner\": \"Ann\"}}'"))
        repo.upsert(source["id"], [DocumentRecord(doc_key="a.md", title="Again")])
        assert repo.get_by_key(source["id"], "a.md")["custom"] == {"acme": {"owner": "Ann"}}

    def test_one_key_twice_in_a_write_is_written_once_last_wins(self, repo, source):
        assert repo.upsert(source["id"], [DocumentRecord(doc_key="a.md", title="1"),
                                          DocumentRecord(doc_key="a.md", title="2")]) == 1
        assert repo.get_by_key(source["id"], "a.md")["title"] == "2"

    def test_nothing_to_write(self, repo, source):
        assert repo.upsert(source["id"], []) == 0

    def test_a_deleted_source_gets_no_rows(self, repo, source, pg_conn):
        SourcesRepository(pg_conn).delete(str(source["id"]), "u")
        assert repo.upsert(source["id"], [DocumentRecord(doc_key="a.md")]) == 0
        assert repo.list_for_source(source["id"]) == []


@pytest.mark.unit
class TestRelocate:
    """A move or a new link changes where a document is and what it is called, not what it holds."""

    def test_only_the_location_fields_change(self, repo, source, pg_conn):
        repo.upsert(source["id"], [DocumentRecord(
            doc_key="f1", path="Old/a.md", filename="a.md", title="a.md", url="https://old", upstream_id="f1",
            content_hash="h1", version="v1", fetched_at=WHEN, media_type="text/markdown",
        )])
        pg_conn.execute(text("UPDATE source_documents SET fetch_failures = 2, indexed_at = :t"), {"t": WHEN})
        before = repo.get_by_key(source["id"], "f1")
        assert repo.relocate(source["id"], [DocumentRecord(
            doc_key="f1", path="New/b.md", filename="b.md", title="b.md", url="https://new", upstream_id="f1",
        )]) == 1
        row = repo.get_by_key(source["id"], "f1")
        assert (row["path"], row["filename"], row["title"], row["url"]) == ("New/b.md", "b.md", "b.md", "https://new")
        assert (row["content_hash"], row["version"], row["media_type"], row["fetch_failures"]) == (
            "h1", "v1", "text/markdown", 2,
        )
        assert (row["fetched_at"], row["indexed_at"]) == (before["fetched_at"], before["indexed_at"])

    def test_facts_the_listing_gives_are_written_and_missing_ones_kept(self, repo, source, pg_conn):
        """A listing-driven refresh (M06b): the facts it names replace the row's, the rest stay."""
        repo.upsert(source["id"], [DocumentRecord(doc_key="f1", path="a.md", content_hash="h1", version="v1",
                                                  media_type="text/plain")])
        pg_conn.execute(text("UPDATE source_documents SET indexed_at = :t"), {"t": WHEN})
        repo.relocate(source["id"], [DocumentRecord(
            doc_key="f1", path="a.md", filename="a.md", author="Ann", origin_modified_at=WHEN,
        )])
        row = repo.get_by_key(source["id"], "f1")
        assert (row["author"], _at(row["origin_modified_at"]), row["media_type"], row["version"]) == (
            "Ann", WHEN, "text/plain", "v1",
        )
        assert _at(row["indexed_at"]) == WHEN

    def test_a_document_without_a_row_gains_one(self, repo, source):
        assert repo.relocate(source["id"], [DocumentRecord(doc_key="f2", path="b.md", filename="b.md")]) == 1
        assert repo.get_by_key(source["id"], "f2")["id"] == str(document_id(source["id"], "f2"))

    def test_a_deleted_source_gets_no_rows(self, repo, source, pg_conn):
        SourcesRepository(pg_conn).delete(str(source["id"]), "u")
        assert repo.relocate(source["id"], [DocumentRecord(doc_key="a.md")]) == 0
        assert repo.relocate(source["id"], []) == 0


@pytest.mark.unit
class TestReplace:
    def test_the_rows_become_exactly_the_given_set(self, repo, source):
        repo.upsert(source["id"], [DocumentRecord(doc_key="a.md", title="A"), DocumentRecord(doc_key="gone.md")])
        written, removed = repo.replace_for_source(
            source["id"], [DocumentRecord(doc_key="a.md", title="A2"), DocumentRecord(doc_key="b.md")],
        )
        assert (written, removed) == (2, 1)
        assert _keys(repo, source) == ["a.md", "b.md"]
        assert repo.get_by_key(source["id"], "a.md")["title"] == "A2"

    def test_an_empty_set_removes_every_row(self, repo, source):
        repo.upsert(source["id"], [DocumentRecord(doc_key="a.md")])
        assert repo.replace_for_source(source["id"], []) == (0, 1)
        assert _keys(repo, source) == []

    def test_other_sources_are_left_alone(self, repo, source, pg_conn):
        other = SourcesRepository(pg_conn).create("other", user_id="u")
        repo.upsert(other["id"], [DocumentRecord(doc_key="a.md")])
        repo.replace_for_source(source["id"], [DocumentRecord(doc_key="b.md")])
        assert _keys(repo, other) == ["a.md"]

    def test_a_key_too_long_for_an_index_entry_is_catalogued_with_the_rest(self, repo, source):
        """A long upload or repository path whose names don't compress: past a btree entry's 2,704 bytes."""
        long_key = "/".join(secrets.token_hex(100) for _ in range(15)) + "/notes.md"
        records = [DocumentRecord(doc_key=f"https://example.com/p{i}") for i in range(20)]
        written, _ = repo.replace_for_source(source["id"], [*records, DocumentRecord(doc_key=long_key, title="N")])
        assert written == 21
        assert repo.get_by_key(source["id"], long_key)["id"] == str(document_id(source["id"], long_key))
        repo.upsert(source["id"], [DocumentRecord(doc_key=long_key, title="N2")])
        assert repo.get_by_key(source["id"], long_key)["title"] == "N2"
        assert repo.count_for_source(source["id"]) == 21
        assert repo.delete_keys(source["id"], [long_key]) == 1
        assert repo.get_by_key(source["id"], long_key) is None

    def test_the_statements_run_on_a_raw_driver_cursor(self, repo, source, pg_conn):
        """The swap of a staged pgvector rebuild runs them on the store's own psycopg connection."""
        repo.upsert(source["id"], [DocumentRecord(doc_key="old.md")])
        cursor = pg_conn.connection.dbapi_connection.cursor()
        try:
            for statement, params in replace_statements(source["id"], [DocumentRecord(doc_key="new.md")]):
                cursor.execute(statement, params)
        finally:
            cursor.close()
        assert _keys(repo, source) == ["new.md"]


def _stamp_mark(pg_conn, source):
    return pg_conn.execute(
        text("SELECT metadata -> 'documents_stamped' FROM sources WHERE id = CAST(:sid AS uuid)"),
        {"sid": str(source["id"])},
    ).scalar()


@pytest.mark.unit
class TestReplaceMarksTheSource:
    """A whole catalog written with its index says how many of the index's chunks it leaves without identity."""

    def test_an_index_without_legacy_chunks_is_marked_finished_keeping_the_rest_of_the_mark(
        self, repo, source, pg_conn,
    ):
        from docsgpt.parser.document_stamp import STAMP_VERSION

        SourcesRepository(pg_conn).mark_documents_writing(str(source["id"]))
        repo.replace_for_source(source["id"], [DocumentRecord(doc_key="a.md")], legacy=0)
        mark = _stamp_mark(pg_conn, source)
        assert (mark["version"], mark["done"], mark["legacy"], mark["writing"]) == (STAMP_VERSION, True, 0, True)
        assert mark["at"]
        # The job's own clean end then leaves the finished mark, not nothing.
        SourcesRepository(pg_conn).clear_documents_writing(str(source["id"]))
        assert "writing" not in _stamp_mark(pg_conn, source)

    def test_legacy_chunks_are_counted_and_leave_the_pass_its_visit(self, repo, source, pg_conn):
        repo.replace_for_source(source["id"], [DocumentRecord(doc_key="a.md")], legacy=3)
        assert _stamp_mark(pg_conn, source) == {"legacy": 3}
        # A source the pass finished keeps its visit but no longer reads as complete.
        SourcesRepository(pg_conn).set_metadata_key(
            source["id"], "u", "documents_stamped", {"version": 2, "done": True, "legacy": 0, "at": "x"},
        )
        repo.replace_for_source(source["id"], [DocumentRecord(doc_key="a.md")], legacy=1)
        assert _stamp_mark(pg_conn, source) == {"version": 2, "done": True, "legacy": 1, "at": "x"}

    def test_the_mark_ends_a_repair_and_runs_on_a_raw_driver_cursor(self, repo, source, pg_conn):
        SourcesRepository(pg_conn).request_documents_repair(str(source["id"]))
        cursor = pg_conn.connection.dbapi_connection.cursor()
        try:
            for statement, params in replace_statements(source["id"], [DocumentRecord(doc_key="a.md")], legacy=0):
                cursor.execute(statement, params)
        finally:
            cursor.close()
        mark = _stamp_mark(pg_conn, source)
        assert "repair" not in mark and (mark["done"], mark["legacy"]) == (True, 0)

    def test_a_count_not_given_leaves_the_mark_alone(self, repo, source, pg_conn):
        repo.replace_for_source(source["id"], [DocumentRecord(doc_key="a.md")])
        assert _stamp_mark(pg_conn, source) is None


@pytest.mark.unit
class TestDeleteAndRead:
    def test_delete_by_key(self, repo, source):
        repo.upsert(source["id"], [DocumentRecord(doc_key=key) for key in ("a.md", "b.md", "c.md")])
        assert repo.delete_keys(source["id"], ["a.md", "c.md", "never.md"]) == 2
        assert _keys(repo, source) == ["b.md"]
        assert repo.delete_keys(source["id"], []) == 0

    def test_prune_keeps_only_the_given_keys(self, repo, source, pg_conn):
        other = SourcesRepository(pg_conn).create("other", user_id="u")
        repo.upsert(other["id"], [DocumentRecord(doc_key="a.md")])
        repo.upsert(source["id"], [DocumentRecord(doc_key=key) for key in ("a.md", "b.md", "c.md")])
        assert repo.prune(source["id"], ["b.md", "new.md"]) == 2
        assert _keys(repo, source) == ["b.md"]
        assert repo.prune(source["id"], []) == 1
        assert _keys(repo, other) == ["a.md"]

    def test_delete_by_id(self, repo, source):
        repo.upsert(source["id"], [DocumentRecord(doc_key=key) for key in ("a.md", "b.md")])
        assert repo.delete_ids(source["id"], [document_id(source["id"], "a.md"), "not-a-uuid"]) == 1
        assert _keys(repo, source) == ["b.md"]

    def test_delete_for_source(self, repo, source):
        repo.upsert(source["id"], [DocumentRecord(doc_key=key) for key in ("a.md", "b.md")])
        assert repo.delete_for_source(source["id"]) == 2
        assert repo.count_for_source(source["id"]) == 0

    def test_listing_is_by_key_and_counted(self, repo, source):
        repo.upsert(source["id"], [DocumentRecord(doc_key=key) for key in ("b/z.md", "a.md", "b/a.md")])
        assert _keys(repo, source) == ["a.md", "b/a.md", "b/z.md"]
        assert repo.count_for_source(source["id"]) == 3

    def test_a_read_of_another_sources_document_finds_nothing(self, repo, source, pg_conn):
        other = SourcesRepository(pg_conn).create("other", user_id="u")
        repo.upsert(other["id"], [DocumentRecord(doc_key="a.md")])
        assert repo.get(source["id"], document_id(other["id"], "a.md")) is None
        assert repo.get_by_key(source["id"], "a.md") is None
        assert repo.get(source["id"], "not-a-uuid") is None


@pytest.mark.unit
class TestTitles:
    def test_each_document_is_named_by_its_title_else_its_file_name(self, repo, source):
        other = SourcesRepository(repo._conn).create("other", user_id="u")
        repo.upsert(source["id"], [
            DocumentRecord(doc_key="a.md", filename="a.md", title="Alpha"),
            DocumentRecord(doc_key="b.md", filename="b.md", title="  "),
            DocumentRecord(doc_key="c.md"),
        ])
        repo.upsert(other["id"], [DocumentRecord(doc_key="d.md", title="Delta")])
        a, b, c = (str(document_id(source["id"], key)) for key in ("a.md", "b.md", "c.md"))
        d = str(document_id(other["id"], "d.md"))

        titles = repo.titles(source["id"], [a, b.upper(), c, d, "not-a-uuid"])

        # Another source's document and one with no name are left out.
        assert titles == {a: "Alpha", b: "b.md"}
        assert repo.titles(source["id"], []) == {}


@pytest.mark.unit
class TestFetchFailures:
    """D1 (M06b): each document's failed syncs in a row, mirrored from the sync's per-path count."""

    def test_failing_paths_are_counted_and_the_others_cleared(self, repo, source, pg_conn):
        repo.upsert(source["id"], [DocumentRecord(doc_key="k1", path="a.md"), DocumentRecord(doc_key="k2", path="b.md"),
                                   DocumentRecord(doc_key="k3", path="c.md")])
        pg_conn.execute(text(
            "UPDATE source_documents SET fetch_failures = 1, last_fetch_error = 'old' WHERE doc_key = 'k3'"
        ))

        assert repo.record_fetch_failures(source["id"], {"a.md": (5, "timeout", WHEN)}) == 2

        rows = {row["doc_key"]: row for row in repo.list_for_source(source["id"])}
        assert (rows["k1"]["fetch_failures"], rows["k1"]["last_fetch_error"]) == (5, "timeout")
        assert _at(rows["k1"]["fetch_failing_since"]) == WHEN
        assert (rows["k3"]["fetch_failures"], rows["k3"]["last_fetch_error"]) == (0, None)
        assert rows["k2"]["fetch_failures"] == 0

    def test_nothing_failing_clears_every_row_and_writes_nothing_else(self, repo, source, pg_conn):
        repo.upsert(source["id"], [DocumentRecord(doc_key="k1", path="a.md", title="A")])
        pg_conn.execute(text("UPDATE source_documents SET fetch_failures = 2, indexed_at = :t"), {"t": WHEN})
        assert repo.record_fetch_failures(source["id"], {}) == 1
        row = repo.get_by_key(source["id"], "k1")
        assert (row["fetch_failures"], row["title"], _at(row["indexed_at"])) == (0, "A", WHEN)
        assert repo.record_fetch_failures(source["id"], {}) == 0

    def test_failing_documents_are_read_by_path(self, repo, source, pg_conn):
        repo.upsert(source["id"], [
            DocumentRecord(doc_key="k1", path="a.md"), DocumentRecord(doc_key="k2", path="b.md"),
        ])
        repo.record_fetch_failures(source["id"], {"a.md": (2, "timeout", WHEN)})
        failing = repo.failing_for_source(source["id"])
        assert [(row["path"], row["fetch_failures"]) for row in failing] == [("a.md", 2)]

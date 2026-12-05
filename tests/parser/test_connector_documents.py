"""The connector adapter of the document-identity contract: keys, stamped chunks, catalog rows and moves."""

import datetime
import os

import pytest

from docsgpt.parser.connector_documents import (
    Relocation,
    connector_key,
    connector_records,
    manifest_document_keys,
    stamp_connector_chunks,
)
from docsgpt.parser.connectors.base import FileEntry
from docsgpt.parser.schema.base import Document
from docsgpt.storage.db.document_identity import document_id

SOURCE = "5d1c2b3a-4f5e-4a6b-8c7d-9e0f1a2b3c4d"


def _chunk(source, title=None, text="body", **extra):
    meta = {"source": source, "title": title if title is not None else os.path.basename(source), **extra}
    return Document(text=text, extra_info=meta)


@pytest.mark.unit
class TestConnectorKey:
    def test_a_provider_item_is_keyed_by_its_id(self):
        assert connector_key(FileEntry(id=" f1 ", path="a.md")) == "f1"

    def test_an_entry_with_a_key_of_its_own_keeps_it(self):
        assert connector_key(FileEntry(id="page:1", path="a.html", key="c:S:1")) == "c:S:1"


@pytest.mark.unit
class TestStamp:
    def test_every_chunk_of_a_listed_file_carries_its_identity(self):
        entry = FileEntry(id="f1", path=os.path.join("Team", "notes.md"), url="https://drive/f1")
        chunks = [_chunk(entry.path), _chunk(entry.path, text="more")]
        stamp_connector_chunks(chunks, SOURCE, {entry.path: entry})
        for chunk in chunks:
            meta = chunk.extra_info
            assert meta["doc_id"] == str(document_id(SOURCE, "f1"))
            assert (meta["doc_key"], meta["path"], meta["filename"], meta["title"], meta["url"]) == (
                "f1", "Team/notes.md", "notes.md", "notes.md", "https://drive/f1",
            )
            assert meta["source"] == entry.path

    def test_the_parsers_title_wins_then_the_upstream_title_then_the_file_name(self):
        html = FileEntry(id="f1", path="page.html")
        page = FileEntry(id="page:1", path="Guide_Setup.html", key="c:S:1", title="Guide/Setup")
        plain = FileEntry(id="f2", path="plain.md")
        chunks = [_chunk("page.html", title="Getting started"), _chunk("Guide_Setup.html"), _chunk("plain.md")]
        stamp_connector_chunks(chunks, SOURCE, {e.path: e for e in (html, page, plain)})
        assert [c.extra_info["title"] for c in chunks] == ["Getting started", "Guide/Setup", "plain.md"]

    def test_a_link_the_download_gave_wins_over_the_listed_one(self):
        entry = FileEntry(id="f1", path="a.md", url="https://listed")
        chunk = _chunk("a.md", url="https://downloaded")
        stamp_connector_chunks([chunk], SOURCE, {"a.md": entry})
        assert chunk.extra_info["url"] == "https://downloaded"

    def test_a_chunk_of_no_listed_file_is_left_as_it_is(self):
        chunk = _chunk("stray.md")
        stamp_connector_chunks([chunk], SOURCE, {})
        assert "doc_id" not in chunk.extra_info


@pytest.mark.unit
class TestRecords:
    def test_one_row_per_document_with_its_provider_id_and_hash(self):
        a = FileEntry(id="f1", path=os.path.join("T", "a.md"), url="https://drive/f1")
        page = FileEntry(id="page:9", path="P.html", key="c:S:9", title="P")
        chunks = [_chunk(a.path), _chunk(a.path, text="two"), _chunk("P.html")]
        stamp_connector_chunks(chunks, SOURCE, {a.path: a, page.path: page})
        when = datetime.datetime(2026, 12, 6, tzinfo=datetime.timezone.utc)
        records = connector_records(
            chunks, [a, page], {"T/a.md": {"sha256": "aa"}, "P.html": {"sha256": "pp"}}, fetched_at=when,
        )
        assert [(r.doc_key, r.path, r.title, r.url, r.upstream_id, r.content_hash, r.fetched_at) for r in records] == [
            ("f1", "T/a.md", "a.md", "https://drive/f1", "f1", "aa", when),
            ("c:S:9", "P.html", "P", None, "page:9", "pp", when),
        ]


@pytest.mark.unit
class TestManifestKeys:
    def test_keys_come_from_the_listing_then_the_record_then_the_id(self):
        listed = {"f1": FileEntry(id="f1", path="a.md"), "page:1": FileEntry(id="page:1", path="P", key="c:S:1")}
        manifest = {"f1": {"path": "a.md"}, "page:1": {"path": "P"}, "page:2": {"path": "Q", "key": "c:S:2"},
                    "f9": {"path": "z.md"}}
        assert manifest_document_keys(manifest, listed) == {"f1", "c:S:1", "c:S:2", "f9"}


@pytest.mark.unit
class TestRelocation:
    def test_a_moved_file_takes_its_new_path_name_and_link_and_keeps_its_id(self):
        entry = FileEntry(id="f1", path=os.path.join("New", "b.md"), url="https://drive/f1?v=2")
        move = Relocation(SOURCE, entry)
        old = {"source": "Old/a.md", "title": "a.md", "filename": "a.md", "url": "https://old", "doc_id": "x"}
        changes = move(old)
        assert changes == {
            "source": entry.path, "doc_id": str(document_id(SOURCE, "f1")), "doc_key": "f1", "path": "New/b.md",
            "filename": "b.md", "title": "b.md", "url": "https://drive/f1?v=2",
        }
        record = move.record()
        assert (record.doc_key, record.path, record.filename, record.title, record.url, record.upstream_id) == (
            "f1", "New/b.md", "b.md", "b.md", "https://drive/f1?v=2", "f1",
        )

    def test_a_title_of_its_own_survives_the_move(self):
        changes = Relocation(SOURCE, FileEntry(id="f1", path="b.html"))(
            {"source": "a.html", "title": "Getting started", "filename": "a.html"},
        )
        assert changes["title"] == "Getting started"

    def test_a_legacy_chunk_titled_by_its_old_name_is_retitled(self):
        changes = Relocation(SOURCE, FileEntry(id="page:1", path="New.html", key="c:S:1", title="New"))(
            {"source": "Old.html", "title": "Old.html"},
        )
        assert (changes["title"], changes["doc_key"]) == ("New", "c:S:1")

    def test_a_link_gone_upstream_is_removed(self):
        changes = Relocation(SOURCE, FileEntry(id="f1", path="a.md"))({"source": "a.md", "url": "https://old"})
        assert changes["url"] is None

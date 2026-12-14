"""The upload adapter of the document contract: original paths, and identity stamped on parsed files."""

import pytest

from docsgpt.parser.schema.base import Document
from docsgpt.parser.upload_documents import (
    note_original_paths,
    note_uploads,
    previous_original_paths,
    recorded_original_paths,
    stamp_upload_documents,
    upload_facts,
    upload_original_paths,
)
from docsgpt.storage.db.document_identity import document_id

SOURCE = "6a1f2c3e-0b4d-4e5f-8a9b-0c1d2e3f4a5b"


def _manifest(files):
    return {"version": 1, "generation": "g", "files": {client: {"path": stored, "sha256": None}
                                                       for client, stored in files.items()}}


@pytest.mark.unit
class TestOriginalPaths:
    def test_a_manifest_entry_names_the_original_path(self):
        manifest = _manifest({"гайд/введение.md": "6a0f/1b2c.md", "notes.txt": "notes.txt"})
        assert upload_original_paths(["6a0f/1b2c.md", "notes.txt"], manifest) == {
            "6a0f/1b2c.md": "гайд/введение.md",
            "notes.txt": "notes.txt",
        }

    def test_an_archive_member_keeps_its_folders(self):
        manifest = _manifest({"docs/архив/глава 1.md": "docs/9f3e/glava_1.md"})
        assert upload_original_paths(["docs/9f3e/glava_1.md"], manifest) == {
            "docs/9f3e/glava_1.md": "docs/архив/глава 1.md",
        }

    def test_a_file_added_later_takes_its_name_from_the_map_and_its_folder_from_the_manifest(self):
        """``add`` stores a file in an existing folder and maps only its name; the manifest knows the folder."""
        manifest = _manifest({"гайд/введение.md": "6a0f/1b2c.md"})
        names = {"6a0f/report.pdf": "Отчёт.pdf"}
        assert upload_original_paths(["6a0f/report.pdf"], manifest, names) == {"6a0f/report.pdf": "гайд/Отчёт.pdf"}

    def test_without_a_manifest_the_map_names_top_level_files(self):
        """A source uploaded before manifests were kept: its map is its only record."""
        names = '{"a1b2.pdf": "Résumé.pdf"}'
        assert upload_original_paths(["a1b2.pdf", "sub/x.md"], None, names) == {
            "a1b2.pdf": "Résumé.pdf",
            "sub/x.md": "sub/x.md",
        }

    def test_a_duplicate_recorded_under_its_stored_path_keeps_that_path(self):
        """Two staged files with one client path: the manifest names the second ``/<stored path>``."""
        manifest = _manifest({"a.md": "a.md", "/a_2.md": "a_2.md"})
        assert upload_original_paths(["a.md", "a_2.md"], manifest) == {"a.md": "a.md", "a_2.md": "a_2.md"}

    def test_two_stored_files_never_share_an_original_path(self):
        """``b.md`` names itself; the file the map also calls ``b.md`` falls back to where it is stored."""
        manifest = _manifest({"b.md": "b.md"})
        names = {"x7.md": "b.md"}
        assert upload_original_paths(["b.md", "x7.md"], manifest, names) == {"b.md": "b.md", "x7.md": "x7.md"}

    def test_a_file_stored_under_its_own_name_keeps_it_from_a_namesake(self):
        # Two attachments both sent as notes.md: the copy is stored as notes-2.md, and must not take notes.md.
        names = {"notes.md": "notes.md", "notes-2.md": "notes.md"}
        paths = upload_original_paths(["notes.md", "notes-2.md"], None, names)
        assert paths == {"notes.md": "notes.md", "notes-2.md": "notes-2.md"}

    def test_a_kept_file_keeps_its_path_when_the_name_it_lost_to_is_freed(self):
        """Removing ``notes.md`` must not hand its name to ``notes-2.md``, whose chunks keep their key."""
        names = {"notes.md": "notes.md", "notes-2.md": "notes.md"}
        before = upload_original_paths(["notes.md", "notes-2.md"], None, names)
        assert upload_original_paths(["notes-2.md"], None, names) == {"notes-2.md": "notes.md"}
        assert upload_original_paths(["notes-2.md"], None, names, previous=before) == {"notes-2.md": "notes-2.md"}

    def test_a_kept_path_wins_over_a_new_files_manifest_path(self):
        manifest = _manifest({"a.md": "a-new.md"})
        paths = upload_original_paths(["a-old.md", "a-new.md"], manifest, previous={"a-old.md": "a.md"})
        assert paths == {"a-old.md": "a.md", "a-new.md": "a-new.md"}

    def test_unreadable_records_are_ignored(self):
        assert upload_original_paths(["a.md"], "not json", ["not", "a", "map"]) == {"a.md": "a.md"}


@pytest.mark.unit
class TestRecordedOriginalPaths:
    """Each entry records its key, so a file keeps it on every later reingest, not only the next one."""

    NAMES = {"notes.md": "notes.md", "notes-2.md": "notes.md"}

    def test_an_entry_records_its_key_and_gives_it_back(self):
        entries = {"notes.md": {"type": "text/markdown"}, "notes-2.md": {"type": "text/markdown"}, "x": "folder?"}
        note_original_paths(entries, upload_original_paths(["notes.md", "notes-2.md"], None, self.NAMES))
        assert entries["notes-2.md"]["original_path"] == "notes-2.md"
        assert recorded_original_paths(entries) == {"notes.md": "notes.md", "notes-2.md": "notes-2.md"}

    def test_a_recorded_key_survives_the_tree_losing_the_file_it_lost_its_name_to(self):
        entries = {"notes-2.md": {"sha256": "b", "original_path": "notes-2.md"}}
        assert previous_original_paths(entries, None, self.NAMES) == {"notes-2.md": "notes-2.md"}

    def test_an_entry_without_a_record_is_guessed(self):
        entries = {"notes-2.md": {"sha256": "b"}}
        assert previous_original_paths(entries, None, self.NAMES) == {"notes-2.md": "notes.md"}

    def test_an_entry_without_a_record_takes_its_stored_path_when_the_catalog_holds_its_content_there(self):
        entries = {"notes-2.md": {"sha256": "b"}}
        assert previous_original_paths(entries, None, self.NAMES, {"notes-2.md": "b"}) == {"notes-2.md": "notes-2.md"}
        # Another file's content at that key: still the guess.
        assert previous_original_paths(entries, None, self.NAMES, {"notes-2.md": "a"}) == {"notes-2.md": "notes.md"}


def _doc(text, **meta):
    return Document(text=text, extra_info=meta)


@pytest.mark.unit
class TestStamp:
    def test_each_file_gets_its_identity_and_the_parser_title_wins(self):
        docs = [
            _doc("one", source="6a0f/1b2c.html", title="Getting started", token_count=3),
            _doc("two", source="6a0f/1b2c.html", title="Getting started"),
            _doc("three", source="notes.txt", title="notes.txt"),
        ]
        paths = {"6a0f/1b2c.html": "гайд/введение.html", "notes.txt": "notes.txt"}

        stamp_upload_documents(docs, SOURCE, paths)

        first = docs[0].extra_info
        assert first == {
            "source": "6a0f/1b2c.html",
            "token_count": 3,
            "doc_id": str(document_id(SOURCE, "гайд/введение.html")),
            "doc_key": "гайд/введение.html",
            "path": "гайд/введение.html",
            "filename": "введение.html",
            "title": "Getting started",
        }
        assert docs[1].extra_info["doc_id"] == first["doc_id"]
        assert docs[2].extra_info["title"] == "notes.txt"

    def test_a_title_that_is_only_the_stored_name_becomes_the_original_name(self):
        docs = [_doc("x", source="a1b2.pdf", title="a1b2.pdf", filename="a1b2.pdf")]
        stamp_upload_documents(docs, SOURCE, {"a1b2.pdf": "Résumé.pdf"})
        assert (docs[0].extra_info["title"], docs[0].extra_info["filename"]) == ("Résumé.pdf", "Résumé.pdf")

    def test_an_untitled_file_is_titled_by_its_name(self):
        docs = [_doc("x", source="dir/a.md")]
        stamp_upload_documents(docs, SOURCE, {})
        assert docs[0].extra_info["title"] == "a.md"
        assert docs[0].extra_info["doc_key"] == "dir/a.md"

    def test_a_document_without_a_source_path_is_left_alone(self):
        docs = [_doc("x", title="t"), Document(text="y")]
        stamp_upload_documents(docs, SOURCE, {})
        assert docs[0].extra_info == {"title": "t"}
        assert not docs[1].extra_info


@pytest.mark.unit
def test_content_hashes_are_keyed_by_document():
    from docsgpt.parser.upload_documents import upload_content_hashes

    entries = {"6a0f/1b2c.md": {"sha256": "h1", "size_bytes": 3}, "b.md": {"size_bytes": 1}}
    assert upload_content_hashes({"6a0f/1b2c.md": "гайд/введение.md"}, entries) == {
        "гайд/введение.md": "h1",
        "b.md": None,
    }


@pytest.mark.unit
class TestUploadFacts:
    """M04: who uploaded a file, and a promoted attachment's lineage, kept per file across reingests."""

    def test_a_first_ingest_names_its_uploader_on_every_file(self):
        entries = {"a.md": {"sha256": "1"}, "b.md": {}}
        note_uploads(entries, "ada")
        assert {path: entry["uploaded_by"] for path, entry in entries.items()} == {"a.md": "ada", "b.md": "ada"}

    def test_a_reingest_names_its_uploader_only_on_new_bytes(self):
        previous = {
            "kept.md": {"sha256": "1", "uploaded_by": "ada", "attachment_id": "att-1"},
            "edited.md": {"sha256": "1", "uploaded_by": "ada"},
            "unhashed.md": {"uploaded_by": "ada"},
        }
        entries = {"kept.md": {"sha256": "1"}, "edited.md": {"sha256": "2"}, "unhashed.md": {"sha256": "3"},
                   "added.md": {"sha256": "4"}}
        note_uploads(entries, "sam", previous)
        assert {path: entry.get("uploaded_by") for path, entry in entries.items()} == {
            "kept.md": "ada", "edited.md": "sam", "unhashed.md": "ada", "added.md": "sam",
        }
        # New bytes are not the attachment's any more; kept bytes keep their lineage.
        assert entries["kept.md"]["attachment_id"] == "att-1"
        assert "attachment_id" not in entries["edited.md"]

    def test_a_file_stored_without_a_hash_and_replaced_by_one_of_another_size_is_the_new_uploaders(self):
        """The previous entry kept no hash (its read was incomplete), but bytes of another size are new bytes."""
        previous = {
            "replaced.md": {"size_bytes": 10, "uploaded_by": "ada", "attachment_id": "att-1"},
            "reread.md": {"size_bytes": 10, "uploaded_by": "ada"},
        }
        entries = {"replaced.md": {"sha256": "2", "size_bytes": 12}, "reread.md": {"sha256": "3", "size_bytes": 10}}

        note_uploads(entries, "sam", previous)

        assert {path: entry.get("uploaded_by") for path, entry in entries.items()} == {
            "replaced.md": "sam", "reread.md": "ada",
        }
        assert "attachment_id" not in entries["replaced.md"]

    def test_the_facts_are_the_uploader_and_the_attachment_lineage(self):
        entry = {"type": "text/markdown", "uploaded_by": "ada", "attachment_id": "att-1",
                 "conversation_id": "conv-1", "attachment_media_type": "application/pdf"}
        assert upload_facts(entry) == {
            "media_type": "application/pdf",
            "origin": {"uploaded_by": "ada", "attachment_id": "att-1", "conversation_id": "conv-1"},
        }
        # The tree's own type is guessed from the extension: no media type of the document.
        assert upload_facts({"type": "text/markdown"}) == {}

    def test_stamping_writes_the_facts_beside_the_identity(self):
        doc = _doc("x", source="a.md", title="a.md")
        stamp_upload_documents([doc], SOURCE, {"a.md": "a.md"}, {"a.md": {"uploaded_by": "ada"}})
        assert doc.extra_info["origin"] == {"uploaded_by": "ada"}

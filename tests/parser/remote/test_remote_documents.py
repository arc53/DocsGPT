"""The remote adapter of the document contract: a loader names the key, the worker stamps the rest."""

from __future__ import annotations

import hashlib

import pytest

from docsgpt.parser.remote.remote_documents import remote_identity, stamp_remote_documents
from docsgpt.parser.schema.base import Document
from docsgpt.storage.db.document_identity import document_id, github_key, s3_key, url_key

SOURCE = "6a1f2c3e-0b4d-4e5f-8a9b-0c1d2e3f4a5b"


@pytest.mark.unit
class TestRemoteIdentity:
    def test_a_key_and_its_back_link(self):
        assert remote_identity(url_key, "https://Docs.Example.com/a#top", url="https://docs.example.com/a") == {
            "doc_key": "https://docs.example.com/a", "url": "https://docs.example.com/a",
        }

    def test_no_link_leaves_url_out(self):
        assert remote_identity(s3_key, "bucket", "a/b.txt") == {"doc_key": "s3://bucket/a/b.txt"}

    def test_a_key_that_cannot_be_made_leaves_the_document_without_identity(self):
        assert remote_identity(url_key, "not an address", url="x") == {}


@pytest.mark.unit
class TestStampRemoteDocuments:
    def test_path_is_the_tree_path_and_the_title_falls_back_to_the_file_name(self):
        doc = Document(text="body", extra_info={
            "file_path": "docs/readme.md", "source": "https://github.com/o/r/blob/main/docs/readme.md",
            **remote_identity(github_key, "o", "r", "docs/readme.md", url="https://github.com/o/r/blob/main/docs/readme.md"),
        })

        hashes = stamp_remote_documents([doc], SOURCE)

        info = doc.extra_info
        assert info["doc_id"] == str(document_id(SOURCE, "o/r:docs/readme.md"))
        assert (info["doc_key"], info["path"], info["filename"], info["title"]) == (
            "o/r:docs/readme.md", "docs/readme.md", "readme.md", "readme.md",
        )
        assert info["url"] == "https://github.com/o/r/blob/main/docs/readme.md"
        # ``source`` keeps its legacy value.
        assert info["source"] == "https://github.com/o/r/blob/main/docs/readme.md"
        assert hashes == {"o/r:docs/readme.md": hashlib.sha256(b"body").hexdigest()}

    def test_an_upstream_title_wins_and_an_s3_key_is_the_path(self):
        doc = Document(text="t", extra_info={
            "title": "Quarterly report", "key": "reports/q1.txt", **remote_identity(s3_key, "b", "reports/q1.txt"),
        })

        stamp_remote_documents([doc], SOURCE)

        info = doc.extra_info
        assert (info["path"], info["filename"], info["title"]) == ("reports/q1.txt", "q1.txt", "Quarterly report")
        assert "url" not in info

    def test_a_document_without_a_key_stays_legacy(self):
        doc = Document(text="t", extra_info={"file_path": "a.md", "title": "A"})

        assert stamp_remote_documents([doc], SOURCE) == {}
        assert doc.extra_info == {"file_path": "a.md", "title": "A"}

    def test_documents_sharing_a_key_hash_as_one(self):
        docs = [
            Document(text=text, extra_info={"file_path": "a.md", "doc_key": "k"}) for text in ("one", "two")
        ]

        hashes = stamp_remote_documents(docs, SOURCE)

        assert hashes == {"k": hashlib.sha256(b"one\ntwo").hexdigest()}
        assert docs[0].extra_info["doc_id"] == docs[1].extra_info["doc_id"]
